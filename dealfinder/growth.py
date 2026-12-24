"""Usage attribution for the PUBLIC server: who uses the API, through which surface and channel (2026-12-21;
docs/DECISIONS.md "Usage attribution and the growth report"). Operational analytics only: never sold, licensed or
shared, never part of the market-data bank or its statistics (dealfinder/atlas/market.py), never joined with it.

Off unless ATLAS_GROWTH_DIR names a folder (ops/atlas-public-server.sh sets "$DATA/growth"; local and test servers write
nothing) AND policy.USAGE_LOG_EFFECTIVE has come. The client code (cid, fd, ret) also needs CLIENT_CODE_EFFECTIVE.
serve.Harden calls begin() / finish() around every HTTP request; atlas/search.py `_log` calls note_ask() per search.

One HIT line per request (hits-YYYY-MM-DD.jsonl, UTC day), each field from a closed list or a bounded token:
  d     UTC day. No time of day: the store's request log holds a time and a rounded position, and a finer time here
        would let the two be matched, tying a client code to the places it asked about
  s     surface: api | mcp | site-tool | web          (site-tool: our own search page at /app and its API calls)
  p     path class: deals | tools | mcp | app | static | docs | wellknown | other
  m     MCP JSON-RPC method, from a closed list, else "other"
  tool  the tool called, when it is one of ours (dealfinder/tools.py), else "other"
  mc    MCP client name from initialize's clientInfo (claude-ai, cursor ...), sanitised. The server is stateless, so
        later calls get the name their IP + user agent gave at initialize: apps that share both share the last name
  mv    that client's version, sanitised
  ua    User-Agent FAMILY (ua_family()); the user agent itself is never written
  ref   channel tag from ?ref= / ?src= / /mcp/<tag>: a tag of dealfinder/channels.json, else "other"
  int   1 for our own checks (the X-Dealsapi-Internal secret, atlas/market.py is_internal)
  st    HTTP status
  cid   daily client code: first 16 hex of HMAC-SHA256(day key, ip + "\\n" + user agent). A new random key each UTC day
  fd    1 on the client's first hit of the day
  ret   (with fd) 1 when the same IP + user agent was seen on one of the previous RETURN_DAYS - 1 days. This needs those
        days' keys, so they are kept RETURN_DAYS days (salts.json, readable by the server's account only) and then
        deleted. While a key exists its codes can be recomputed from a known IP + user agent: pseudonymous, not
        anonymous, until then

One COUNT file per day (asks-YYYY-MM-DD.json): searches by search cell (1.67 km), surface and internal flag. Totals, not
rows, written once a minute (flush_asks), so there is no order or time to line up with the hits. The store's `requests` table cannot serve for this: the
public snapshot that holds it is replaced every few hours.

TOTALS files (totals-FIRSTDAY_LASTDAY.json, the running one totals-open.json; note_words()), off until 30 days after their
notice (policy.ASK_TOTALS_NOTICE): how many searches used each fixed-list word, how many of those found nothing, how many were
for a group, a family, a size. Each on its own; a period is a day, or as many days as it takes to hold TOTALS_MIN counted
searches; no place, time, typed word or client. Only our own page and direct HTTP. Never pruned. Not sold today; /privacy
promises a notice before that changes.

Retention: hit, ask and feedback files are deleted KEEP_DAYS after their day by the server itself (only its account can
delete in its folder).
`jobs growth` (atlas/growth_report.py) keeps aggregate counts only.
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

from . import nolink, policy

KEEP_DAYS = 35                   # hit / ask files: five weeks (week-over-week needs two)
TOTALS_MIN = 10                  # counted searches a stored period of totals holds at least (/privacy prints it)
RETURN_DAYS = 7                  # day salts kept this long, so "returning" means "seen in the 6 days before"
BODY_PEEK = 16 * 1024            # bytes of an MCP request body read for its method / clientInfo
CHANNELS_PATH = Path(__file__).with_name("channels.json")
MCP_METHODS = {"initialize", "notifications/initialized", "tools/list", "tools/call", "resources/list",
               "resources/read", "resources/templates/list", "prompts/list", "prompts/get", "ping",
               "completion/complete", "logging/setLevel", "notifications/cancelled"}
_TOKEN = re.compile(r"[^a-z0-9._-]+")
_FILE_RX = re.compile(r"^(hits|asks|feedback)-(\d{4}-\d{2}-\d{2})\.jsonl?$")

# set by begin() for one HTTP request: the surface, so note_ask() (called from the search) can say where it came from
SURFACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("growth_surface", default=None)

FOLLOW_UP = "site-more"          # ?ref= of our own page's repeat of an ask (wider circle, next page): answered, counted nowhere

_lock = threading.Lock()
# key: (day, folder, code on); salts: day -> key; seen / prev: client code -> its MCP app (name, version) or None
_state: dict = {"key": None, "salts": {}, "seen": {}, "prev": {}}
_SEEN_MAX = 200_000


def reset() -> None:
    """Forget what is held in memory, as a restart does (tests)."""
    flush_asks()
    _state.update(key=None, salts={}, seen={}, prev={})


def _on(date_: str, now: datetime | None = None) -> bool:
    d = str(date_ or "").strip()
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)) and _today(now) >= d


def log_on(now: datetime | None = None) -> bool:
    return _on(policy.USAGE_LOG_EFFECTIVE, now)


def code_on(now: datetime | None = None) -> bool:
    return log_on(now) and _on(policy.CLIENT_CODE_EFFECTIVE, now)


def growth_dir() -> str | None:
    d = (os.environ.get("ATLAS_GROWTH_DIR") or "").strip()
    return d or None


# ------------------------------------------------------------------------------------------------ classification
_UA_FAMILIES = [          # (family, regex on the lower-cased user agent); first match wins. Order matters
    ("claudebot", r"claudebot|claude-searchbot|anthropic-ai"),
    ("claude", r"claude-user|claude|anthropic"),
    ("gptbot", r"gptbot"),
    ("oai-searchbot", r"oai-searchbot"),
    ("codex", r"codex"),
    ("chatgpt", r"chatgpt|openai"),
    ("perplexitybot", r"perplexitybot"),
    ("perplexity", r"perplexity"),
    ("gemini", r"gemini|google-extended|googleother"),
    ("googlebot", r"googlebot|google-inspectiontool"),
    ("bingbot", r"bingbot|bingpreview"),
    ("cursor", r"cursor"),
    ("vscode", r"vscode|visual studio code|copilot"),
    ("windsurf", r"windsurf|codeium"),
    ("smithery", r"smithery"),
    ("glama", r"glama"),
    ("mcp-inspector", r"inspector"),
    ("mistral", r"mistralai"),
    ("meta", r"meta-external|meta-webindexer|facebookexternalhit|facebot"),
    ("applebot", r"applebot"),
    ("duckassist", r"duckassist"),
    ("duckduckgo", r"duckduck"),
    ("yandex", r"yandex"),
    ("ai-other", r"amzn-user|youbot|cohere-ai|deepseek|\bgrok|manus-user|\bgoose/|\bcline\b|opencode"),
    ("bot-other", r"bot\b|crawler|spider|scrapy|ahrefs|semrush|mj12|petal|bytespider|ccbot|amazonbot"),
    ("curl", r"^curl/"),
    ("wget", r"^wget"),
    ("python", r"python|httpx|aiohttp|urllib"),
    ("node", r"^node|undici|axios|node-fetch|got\b"),
    ("go", r"^go-http-client"),
    ("java", r"java|okhttp"),
    ("browser", r"mozilla/"),
]
_UA_RX = [(f, re.compile(rx)) for f, rx in _UA_FAMILIES]


# crawler families (indexing / training bots, not a person's agent at work): their hits are not counted as clients
CRAWLERS = frozenset({"claudebot", "gptbot", "oai-searchbot", "perplexitybot", "googlebot", "bingbot", "applebot",
                      "duckduckgo", "yandex", "meta", "bot-other"})
# THE list of AI assistants and coding agents, {user-agent family: the name /privacy prints}, crawlers of the same companies
# included: never banked as demand, whatever route they take (via_assistant; serve.Harden sets market.VIA_MCP). A new one needs
# a family above and a name here. User agents as their makers publish them, read 2026-12-22:
#   https://docs.mistral.ai/robots  https://duckduckgo.com/duckduckgo-help-pages/results/duckassistbot
#   https://developers.facebook.com/docs/sharing/webmasters/web-crawlers  https://developers.openai.com/api/docs/bots
#   https://github.com/openai/codex/blob/main/codex-rs/login/src/auth/default_client.rs (codex_cli_rs)
# ai-other: names from general knowledge, not checked against a maker's page
ASSISTANT_NAMES = {"claude": "Claude", "claudebot": "Claude", "chatgpt": "ChatGPT", "gptbot": "ChatGPT",
                   "oai-searchbot": "ChatGPT", "codex": "Codex", "perplexity": "Perplexity", "perplexitybot": "Perplexity",
                   "gemini": "Gemini", "mistral": "Mistral", "meta": "Meta AI", "duckassist": "DuckAssist",
                   "cursor": "Cursor", "vscode": "VS Code and Copilot", "windsurf": "Windsurf",
                   "mcp-inspector": "MCP Inspector", "smithery": "Smithery", "glama": "Glama",
                   "ai-other": "some smaller ones"}
ASSISTANTS = frozenset(ASSISTANT_NAMES)
AI_CRAWLERS = frozenset({"claudebot", "gptbot", "oai-searchbot", "perplexitybot", "gemini", "meta"})


def ua_family(ua: str | None) -> str:
    """A closed-list family of the User-Agent ("none" when absent, "other" when unknown)."""
    u = (ua or "").strip().lower()[:400]
    if not u:
        return "none"
    for fam, rx in _UA_RX:
        if rx.search(u):
            return fam
    return "other"


def token(s, n: int = 40) -> str:
    """A bounded lower-case token of [a-z0-9._-] ("" when nothing is left)."""
    return _TOKEN.sub("-", str(s or "").strip().lower())[:n].strip("-.")


_CH: dict = {"mtime": None, "tags": frozenset(), "assistants": frozenset()}


def channel_tags() -> frozenset:
    """The tags of dealfinder/channels.json (re-read when the file changes)."""
    try:
        m = CHANNELS_PATH.stat().st_mtime
        if _CH["mtime"] != m:
            doc = json.loads(CHANNELS_PATH.read_text())
            _CH.update(mtime=m, tags=frozenset(token(c.get("tag"), 32) for c in doc.get("channels") or []
                                               if token(c.get("tag"), 32)),
                       assistants=frozenset(token(c.get("tag"), 32) for c in doc.get("channels") or []
                                            if token(c.get("tag"), 32) and c.get("people") is not True))
    except (OSError, ValueError):
        pass
    return _CH["tags"]


def channel(raw: str | None) -> str | None:
    """A registered tag, "other" for an unregistered one (never stored as typed), None when absent."""
    t = token(raw, 32)
    if not t:
        return None
    return t if t in channel_tags() else "other"


def via_assistant(headers: dict, query: str = "") -> bool:
    """Did an AI assistant make this request, as far as we can tell: its user agent is on ASSISTANT_NAMES, or it came by a
    link that carries one of our assistant tags (channels.json, every tag but those marked "people"; such as ref=llms-txt)?"""
    if ua_family(headers.get("user-agent")) in ASSISTANTS:
        return True
    return carried_ref(query) in _CH["assistants"]


def carried_ref(query: str) -> str | None:
    """The registered tag of a query string, for the link to its next page: an assistant tag before any other."""
    tags = channel_tags()                # reads channels.json when it changed
    got = [t for k, v in parse_qsl(query or "") if k in ("ref", "src") and (t := token(v, 32)) in tags]
    return next((t for t in got if t in _CH["assistants"]), got[-1] if got else None)


def follow_up(scope: dict) -> bool:
    return ("ref", FOLLOW_UP) in parse_qsl((scope.get("query_string") or b"").decode("latin-1"))


def path_class(path: str) -> str:
    p = path or "/"
    if p == "/mcp" or p.startswith("/mcp/"):
        return "mcp"
    if p.startswith("/v2/tools/"):
        return "tools"
    if p.startswith("/v2/deals"):
        return "deals"
    if p == "/app":
        return "app"
    if p.startswith("/app/static/") or p.endswith((".css", ".js", ".png", ".svg", ".ico", ".webp")):
        return "static"
    if p.startswith("/.well-known/"):
        return "wellknown"
    if p in ("/", "/llms.txt", "/openapi.json", "/tools.json", "/robots.txt", "/sitemap.xml") \
            or p.startswith("/v2/ontology") or p.startswith("/v2/object/"):
        return "docs"
    return "other"


def surface(path: str, headers: dict) -> str:
    """api | mcp | site-tool | web. site-tool: our own search page (/app) and the API calls its script makes (a
    same-origin browser fetch whose Referer is /app)."""
    pc = path_class(path)
    if pc == "mcp":
        return "mcp"
    if pc in ("app",):
        return "site-tool"
    if pc in ("deals", "tools"):
        ref = headers.get("referer") or ""
        same = headers.get("sec-fetch-site") == "same-origin"
        if same and re.match(r"^https?://[^/]+/app(?:[/?#]|$)", ref):
            return "site-tool"
        return "api"
    if pc == "static" and (path or "").startswith("/app/"):
        return "site-tool"
    return "web"


def mcp_path_tag(path: str) -> str | None:
    """/mcp/<tag> -> <tag> (the per-channel MCP URL a listing can carry); None for /mcp itself."""
    if not path.startswith("/mcp/"):
        return None
    t = token(path[5:].strip("/"), 32)
    return t or None


def parse_mcp(body: bytes) -> dict:
    """{m, tool, mc, mv} from an MCP JSON-RPC request body (a message or a batch); {} when unreadable."""
    try:
        doc = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return {}
    msgs = doc if isinstance(doc, list) else [doc]
    out: dict = {}
    for msg in msgs[:20]:
        if not isinstance(msg, dict):
            continue
        meth = str(msg.get("method") or "")
        if not meth:
            continue
        m = meth if meth in MCP_METHODS else "other"
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if "m" not in out or m in ("initialize", "tools/call"):
            out["m"] = m
        if m == "initialize":
            ci = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            name, ver = token(ci.get("name"), 40), token(ci.get("version"), 20)
            if name:
                out["mc"] = name
            if ver:
                out["mv"] = ver
        elif m == "tools/call":
            out["tool"] = _tool_name(params.get("name"))
    return out


def _tool_name(raw) -> str:
    """One of our tool names (dealfinder/tools.py), else "other"."""
    from .tools import BY_NAME
    t = str(raw or "")[:60]
    return t if t in BY_NAME else "other"


# ------------------------------------------------------------------------------------------------ files and salts
def _today(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()


def _open_append(path: str, line: str) -> None:
    from .atlas import market
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o755, exist_ok=True)
    market._prepare(d, 0o755)                     # mode set, inherited ACLs removed (as the bank's folder)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        market._prepare(path, 0o644)
        if os.fstat(fd).st_size + len(line) <= nolink.MAX_BYTES:
            os.write(fd, line.encode())
    finally:
        os.close(fd)


@contextlib.contextmanager
def _folder_lock(d: str):
    """Exclusive across processes (flock on the folder itself): during a switch two servers write here for a few
    seconds (ops/public_supervisor.py), and the salts and the day's totals are read, changed and written back."""
    os.makedirs(d, mode=0o755, exist_ok=True)
    fd = os.open(d, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _load_salts(d: str) -> dict:
    try:
        doc = json.loads(Path(d, "salts.json").read_text())
        return {k: v for k, v in doc.items() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", k)
                and re.fullmatch(r"[0-9a-f]{64}", str(v))}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_salts(d: str, salts: dict) -> None:
    os.makedirs(d, mode=0o755, exist_ok=True)
    p = os.path.join(d, "salts.json")
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(salts, sort_keys=True).encode())
    finally:
        os.close(fd)
    from .atlas import market
    market._strip_acl(tmp)
    os.chmod(tmp, 0o600)                          # the salts: the server's account only
    os.replace(tmp, p)


def _codes_of(d: str, day: str) -> dict:
    """client code -> its MCP app (name, version) or None, from one day's hit file."""
    out: dict = {}
    try:
        with open(os.path.join(d, f"hits-{day}.jsonl"), encoding="utf-8") as fh:
            for raw in fh:
                try:
                    r = json.loads(raw)
                    c = r.get("cid")
                except (ValueError, AttributeError):
                    continue
                if isinstance(c, str):
                    out[c] = (r["mc"], r.get("mv", "")) if r.get("mc") else out.get(c)
    except OSError:
        pass
    return out


def prune(d: str, now: datetime | None = None) -> list[str]:
    """Delete hit / ask files KEEP_DAYS or more days old. Never raises."""
    cut = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date() - timedelta(days=KEEP_DAYS)
    gone = []
    try:
        names = os.listdir(d)
    except OSError:
        return []
    for name in names:
        m = _FILE_RX.match(name)
        if m and m.group(2) <= cut.isoformat():
            try:
                os.unlink(os.path.join(d, name))
                gone.append(name)
            except OSError:
                pass
    return sorted(gone)


def _roll(d: str, now: datetime | None = None) -> str:
    """Today (UTC). On the first request of a day, or after a start: today's key made if new, keys RETURN_DAYS old
    dropped, the earlier days' codes loaded, old files pruned. With the client code off, the keys and codes live in
    memory only (they name the MCP app of a later call) and nothing derived from an IP is written."""
    day, code = _today(now), code_on(now)
    if _state["key"] == (day, d, code):
        return day
    with _folder_lock(d) if code else contextlib.nullcontext():
        return _new_day(d, day, code, now)


def _new_day(d: str, day: str, code: bool, now: datetime | None) -> str:
    was = _state["key"]
    if code:
        salts = _load_salts(d)
    else:
        salts = dict(_state["salts"]) if was and was[1:] == (d, False) else {}
        try:                                      # switched off again: keys on disk go at once
            os.unlink(os.path.join(d, "salts.json"))
        except OSError:
            pass
    salts.setdefault(day, secrets.token_hex(32))
    first = (datetime.fromisoformat(day) - timedelta(days=RETURN_DAYS)).date().isoformat()
    salts = {k: v for k, v in salts.items() if first < k <= day}
    if code:
        _save_salts(d, salts)
        prev = {k: _codes_of(d, k) for k in salts if k < day}
        seen = _codes_of(d, day)
    else:
        kept = {**_state["prev"], **({was[0]: _state["seen"]} if was else {})}
        prev = {k: v for k, v in kept.items() if k in salts and k < day}
        seen = {}
    _state.update(key=(day, d, code), salts=salts, seen=seen, prev=prev)
    prune(d, now)
    return day


def _cid(salt_hex: str, ip: str, ua: str) -> str:
    return hmac.new(bytes.fromhex(salt_hex), f"{ip}\n{ua}".encode(), hashlib.sha256).hexdigest()[:16]


# ------------------------------------------------------------------------------------------------ the request hooks
def begin(scope: dict, headers: dict, ip: str | None) -> dict | None:
    """A hit for one request (None when attribution is off). Holds the client key material in memory only; finish()
    writes the line. Never raises."""
    d = growth_dir()
    if not d or not log_on():
        return None
    try:
        path = scope.get("path") or "/"
        q = dict(parse_qsl((scope.get("query_string") or b"").decode("latin-1")))
        ref = channel(q.get("ref") or q.get("src") or mcp_path_tag(path))
        s = FOLLOW_UP if follow_up(scope) else surface(path, headers)
        hit = {"s": s, "p": path_class(path), "ua": ua_family(headers.get("user-agent")),
               "_ip": ip or "", "_ua": (headers.get("user-agent") or "")[:400], "_body": bytearray(), "_dir": d}
        if ref:
            hit["ref"] = ref
        if hit["p"] == "tools":
            hit["tool"] = _tool_name(path[len("/v2/tools/"):].strip("/"))
        hit["_stok"] = SURFACE.set(s)
        return hit
    except Exception:  # noqa: BLE001 - attribution never fails a request
        return None


def peek(hit: dict | None, chunk: bytes) -> None:
    """Keep the first BODY_PEEK bytes of an MCP request body."""
    if hit is None or hit.get("p") != "mcp" or not chunk:
        return
    b = hit["_body"]
    if len(b) < BODY_PEEK:
        b.extend(chunk[:BODY_PEEK - len(b)])


def finish(hit: dict | None, status: int | None, internal: bool, now: datetime | None = None) -> dict | None:
    """Write the hit line; returns it (tests). Never raises."""
    if hit is None:
        return None
    try:
        SURFACE.reset(hit.pop("_stok"))
    except Exception:  # noqa: BLE001
        pass
    try:
        if hit["s"] == FOLLOW_UP or status in (429, 503):      # a refused request: a flood must not grow the log
            return None
        d = hit.pop("_dir")
        ip, ua, body = hit.pop("_ip"), hit.pop("_ua"), bytes(hit.pop("_body"))
        row = {**hit, "st": int(status or 0), "int": 1 if internal else 0}
        if row["p"] == "mcp" and body:
            row.update(parse_mcp(body))
        with _lock:
            day = _roll(d, now)
            row["d"] = day
            salts, seen, prev = _state["salts"], _state["seen"], _state["prev"]
            cid = _cid(salts[day], ip, ua)
            first = cid not in seen
            before = [prev[k][c] for k in sorted(prev) for c in [_cid(salts[k], ip, ua)] if c in prev[k]] if first else []
            app = (row["mc"], row.get("mv", "")) if row.get("mc") else \
                seen.get(cid) or next((a for a in reversed(before) if a), None)
            if not first or len(seen) < _SEEN_MAX:
                seen[cid] = app
            if row["p"] == "mcp" and app and not row.get("mc"):
                row["mc"] = app[0]
                if app[1]:
                    row["mv"] = app[1]
            if code_on(now):
                row["cid"] = cid
                if first:
                    row.update(fd=1, ret=int(bool(before)))
            _open_append(os.path.join(d, f"hits-{day}.jsonl"),
                         json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
        return row
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return None


ASK_FLUSH_S = 60.0          # how long counts wait in memory; one write takes them all, so a file never shows the order of asks
ASK_KEYS_MAX = 20_000       # distinct keys a file; past it a new cell counts under "other", so the totals stay right
_asks: dict[tuple[str, str], Counter] = {}
_asks_lock = threading.Lock()       # not _lock: finish() never waits for this file
_asks_timer: list = []


def _count(d: str, name: str, keys) -> None:
    """Add one to each key of the day's totals file `name`, within ASK_FLUSH_S."""
    with _asks_lock:
        _asks.setdefault((d, name), Counter()).update(keys)
        if not _asks_timer:
            t = threading.Timer(ASK_FLUSH_S, flush_asks)
            t.daemon = True
            _asks_timer.append(t)
            t.start()


def flush_asks() -> None:
    """Write the waiting counts: once a minute, and at an orderly stop (serve.Harden). Never raises."""
    from .atlas import market
    with _asks_lock:
        batch = dict(_asks)
        _asks.clear()
        while _asks_timer:
            _asks_timer.pop().cancel()
    for (d, name), counts in batch.items():
        try:
            path = os.path.join(d, name)
            os.makedirs(d, mode=0o755, exist_ok=True)
            with _folder_lock(d):                       # two servers write here for a moment during a switch
                try:
                    doc = json.loads(Path(path).read_text())
                except (OSError, ValueError):
                    doc = {}
                for key, n in counts.items():
                    if key not in doc and len(doc) >= ASK_KEYS_MAX:
                        key = "other|" + key.partition("|")[2]
                    doc[key] = int(doc.get(key) or 0) + n
                tmp = path + ".tmp"
                Path(tmp).write_text(json.dumps(doc, sort_keys=True))
                market._strip_acl(tmp)
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)
        except Exception:  # noqa: BLE001 - attribution is best-effort
            pass


def note_ask(cell: str | None, now: datetime | None = None) -> bool:
    """Count one search in the day's totals (cell, surface, internal flag). Never raises."""
    d = growth_dir()
    if not d or not cell or not log_on(now):
        return False
    try:
        from .atlas import market
        s = SURFACE.get() or ("mcp" if market.VIA_MCP.get() else "other")
        _count(d, f"asks-{_today(now)}.json", [f"{str(cell)[:24]}|{s}|{int(bool(market.INTERNAL.get()))}"])
        return True
    except Exception:  # noqa: BLE001
        return False


def note_words(intent: dict, n: int, now: datetime | None = None) -> bool:
    """Count one search's fixed-list words, group, family and size band. The running count is closed on the first counted
    search of a later day, and only once it holds TOTALS_MIN searches: a quieter day joins the days after it. Never raises."""
    d = growth_dir()
    try:
        from . import who
        from .atlas import intent as _intent, market
        if not d or not _on(policy.ask_totals_start(), now) or SURFACE.get() not in ("api", "site-tool") \
                or market.VIA_MCP.get() or market.INTERNAL.get():
            return False
        words = _intent.words(intent)
        keys = [f"word|{w}" for w in words] + ([] if n else [f"nothing|{w}" for w in words]) + who.counted(intent)
        if not keys:
            return False
        day, path = _today(now), os.path.join(d, "totals-open.json")
        with _folder_lock(d):
            try:
                doc = json.loads(Path(path).read_text()) if os.path.exists(path) else {}
            except ValueError:                  # unreadable: set aside, or nothing would be counted again
                os.replace(path, os.path.join(d, f"totals-bad-{day}.json"))
                doc = {}
            if doc and day > doc["last"] and doc["searches"] >= TOTALS_MIN:
                os.replace(path, os.path.join(d, f"totals-{doc['first']}_{doc['last']}.json"))
                doc = {}
            doc = doc or {"first": day, "last": day, "searches": 0, "counts": {}}
            doc["last"] = max(day, doc["last"])
            doc["searches"] += 1
            for k in keys:
                doc["counts"][k] = doc["counts"].get(k, 0) + 1
            tmp = path + ".tmp"
            Path(tmp).write_text(json.dumps(doc, sort_keys=True))
            market._strip_acl(tmp)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001
        return False
