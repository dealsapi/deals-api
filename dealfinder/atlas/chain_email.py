"""Chains' marketing emails as a chain-offer source (2026-12-15; docs/DECISIONS.md "2026-12-15: Chain promos from
their marketing emails").

A business address, promos@dealsapi.dev, is subscribed by hand-equivalent browser use to chains' public email-only
newsletters (any chain in data/seed/chain_seed.json or brand_pages.json; first those whose sites we cannot read), and
to a few sports teams' newsletters. Each sign-up, skip and terms check is a line in a private log outside the repo
(signup_log()). Cloudflare Email Routing hands the address to the promos-inbox Email Worker (workers/promos-inbox),
which keeps only mail from the subscribed senders' own domains (allow_domains below, built at deploy time from the
seeds and that log) in a Durable Object. This module is the Mac side:

    python -m dealfinder.atlas.chain_email allow-domains   # the Worker's sender allowlist (ops/promos-inbox-deploy.sh)
    python -m dealfinder.atlas.chain_email pull            # new messages -> the private inbox folder; then deleted remotely
    python -m dealfinder.atlas.chain_email ingest          # stored messages -> proposals to the chain offer table
    python -m dealfinder.atlas.chain_email morning         # pull, then ingest (ops/atlas-morning.sh; ATLAS_CHAIN_EMAIL=0 skips)
    python -m dealfinder.atlas.chain_email status          # what is stored and ingested
    python -m dealfinder.atlas.chain_email withdraw <chain> [--note ...]   # stop the chain and print its unsubscribe link

Rules:
- The raw messages stay in a private folder outside the repo (ATLAS_PROMOS_INBOX_DIR, default
  ~/Library/Application Support/deals-api-data/promos-inbox/YYYY-MM-DD/). The store keeps the email's visible text
  (links and addresses removed) in chain_page under the source id, for the reviewer, as it keeps a chain page's text;
  a served row carries facts and a quote of at most 160 characters.
- Source id: `email:<chain key>/<YYYY-MM-DD>/<sha12 of the raw message>` with kind `email`. Never fetched (not http:
  search's `sources` lists only http links, chain_offers._fetched skips it); the reviewer reads the stored text. The
  served label says "From <Chain>'s marketing email of <date>; check the chain's app or site before you go" and the
  stated end date (chain_offers.email_label).
- Through the same path as every chain reader (chain_offers.propose): first sight is stored `uncertain` and queued
  for the reviewer; sign-up, new-customer and paid-membership offers are excluded by its rules.
- Not proposed, by rule: offers exclusive to email subscribers or to club / rewards members (gate loyalty included),
  personalised offers (birthday, "just for you", "we miss you", our own address in the offer), single-use or personal
  codes, and offers tied to one store. Bar-drink-only offers are stored like any chain's and the ranker keeps them out
  unless the ask names drinks (rank: drinks_only), the existing rule.
- Every chain's mail is read under the same rules, whatever else the seeds say about the chain. A team's newsletter
  (kind "team" in the log) is kept and marked read, but nothing from it is proposed: a team is not a chain.
- Read policy (atlas/brand_policy.py): a chain set to `stop` gets nothing from its emails (not ingested, and
  discover.withdraw_stopped_brands ends its served offers, these included). `read` and `consented` ingest. The global
  ATLAS_BRAND_READ_POLICY switch governs automated reading of a chain's SITE; mail the chain sends us is not a site read,
  so the switch does not stop it (stop does).
- An email offer with no stated end lapses EMAIL_FRESH_DAYS after the newest email that carried it (expire_stale).
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from functools import lru_cache
from pathlib import Path

from ..switches import switch as _switch

SEED = Path(__file__).resolve().parents[2] / "data" / "seed"
INBOX_URL = os.environ.get("ATLAS_PROMOS_INBOX_URL", "https://promos-inbox.dealsapi.dev")
KEYCHAIN = ("deals-api", "promos-inbox-token")
UA = "dealsapi-promos-pull/1 (+https://dealsapi.dev/bot)"
KIND = "email"
SCHEME = "email:"
QUOTE_MAX = 160
EMAIL_FRESH_DAYS = 30          # an email offer with no stated end lapses this long after its newest email
TEXT_MAX = 60_000              # the email text given to the extractor and kept in chain_page
ON = _switch("ATLAS_CHAIN_EMAIL")
# shared parent-company domains in the seeds that are not one chain's own sending address, and shared email / SMS
# services a sign-up may name (their mail could come from anyone's account): never on the allowlist
SHARED = {"inspirebrands.com", "attn.tv", "attentivemobile.com", "sendgrid.net", "mailchimp.com", "mcsv.net",
          "klaviyomail.com", "exacttarget.com", "salesforce.com", "braze.com", "iterable.com", "sparkpostmail.com",
          "amazonses.com", "mailgun.org", "constantcontact.com", "rsgsv.net", "hubspotemail.net"}


def _host(u: str) -> str:
    u = str(u or "").lower().strip()
    u = u.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return u[4:] if u.startswith("www.") else u


def _data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "deals-api-data"


def inbox_dir() -> Path:
    p = os.environ.get("ATLAS_PROMOS_INBOX_DIR")
    return Path(p) if p else _data_dir() / "promos-inbox"


def _extra_domains() -> dict[str, list[str]]:
    """A chain's sending domains beside its seed domains (a separate brand domain it mails from), kept privately:
    {chain key: [domain, ...]} in ATLAS_PROMOS_EXTRA_DOMAINS (default deals-api-data/promos_extra_domains.json). Only a
    chain's own domains, never a shared email service's (its subdomains of the brand domain need no entry). A key
    listed here is allowlisted even before the sign-up log has it (an empty list: the seed domains)."""
    p = Path(os.environ.get("ATLAS_PROMOS_EXTRA_DOMAINS") or _data_dir() / "promos_extra_domains.json")
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return {str(k): [_host(x) for x in v if x] for k, v in d.items() if isinstance(v, list)} if isinstance(d, dict) else {}


def signup_log() -> Path:
    """The private sign-up log (one JSON object a line: chain, result, kind, domains, form_url, notes, ...), kept
    outside the repo: ATLAS_PROMOS_SIGNUP_LOG, default deals-api-data/outreach/email-promos.jsonl."""
    p = os.environ.get("ATLAS_PROMOS_SIGNUP_LOG")
    return Path(p) if p else _data_dir() / "outreach" / "email-promos.jsonl"


# a log result that means mail is (or is about to be) sent to us: the allowlist keeps it
SUBSCRIBED = {"signed_up", "confirmed", "pending_confirm"}


def _signups() -> dict[str, dict]:
    """{log key: {"kind", "domains", "result"}}: the newest result per chain or team in the sign-up log (a later
    `unsubscribed` or `withdrawn` line replaces an earlier `signed_up`). Unreadable lines are skipped."""
    out: dict[str, dict] = {}
    try:
        lines = signup_log().read_text().splitlines()
    except OSError:
        return {}
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("chain") or not d.get("result"):
            continue
        out[str(d["chain"])] = {"kind": "team" if d.get("kind") == "team" else "chain", "result": str(d["result"]),
                                "domains": [_host(x) for x in d.get("domains") or [] if x],
                                "name": d.get("name")}
    return out


@lru_cache(maxsize=1)
def seed_chains() -> dict[str, dict]:
    """{brand key: {"name", "domains"}} for every chain in the two seeds (data/seed/brand_pages.json, chain_seed.json):
    whichever chain a mail comes from, it is read under the same rules."""
    out: dict[str, dict] = {}
    for k, v in json.loads((SEED / "brand_pages.json").read_text())["brands"].items():
        if isinstance(v, dict):
            out[k] = {"name": v.get("brand") or k,
                      "domains": sorted({_host(d) for d in v.get("domains") or [] if d and _host(d) not in SHARED})}
    for c in json.loads((SEED / "chain_seed.json").read_text())["chains"]:
        if not isinstance(c, dict):
            continue
        k = c.get("key") or c.get("brand_key") or str(c.get("name") or "").lower()
        doms = {_host(x) for x in [c.get("domain"), c.get("website"), *(c.get("domains") or [])] if x}
        doms = {d for d in doms if d and d not in SHARED}
        if k in out:
            out[k]["domains"] = sorted(set(out[k]["domains"]) | doms)
        else:
            out[k] = {"name": c.get("name") or k, "domains": sorted(doms)}
    return out


def _seed_key(key: str) -> str | None:
    from . import verify
    want = verify.alias_key(key)
    seeds = seed_chains()
    if key in seeds:
        return key
    return next((k for k in seeds if verify.alias_key(k) == want), None)


@lru_cache(maxsize=1)
def email_chains() -> dict[str, dict]:
    """{key: {"name", "domains", "kind"}} for every sender we subscribed to: each chain or team the sign-up log
    records as subscribed (SUBSCRIBED), with the chain's seed domains plus the domains the log line names, and every
    key in the private extra-domains file (the operator adds a chain there BEFORE signing up, so its confirmation
    mail is kept). A team (kind "team") is not a seed chain: its mail is kept, its offers are not proposed to the
    chain table. Any chain in the seeds may be here; no other flag decides it."""
    out: dict[str, dict] = {}
    extra = _extra_domains()
    subs = {k: v for k, v in _signups().items() if v["result"] in SUBSCRIBED}
    for k in sorted(set(subs) | set(extra)):
        v = subs.get(k) or {"kind": "chain" if _seed_key(k) else "team", "domains": [], "name": None}
        sk = _seed_key(k) if v["kind"] == "chain" else None
        seed = seed_chains().get(sk) or {} if sk else {}
        doms = set(seed.get("domains") or []) | set(v["domains"]) | set(extra.get(k) or [])
        key = sk or k
        cur = out.setdefault(key, {"name": seed.get("name") or v.get("name") or k, "domains": [],
                                   "kind": "chain" if sk else v["kind"]})
        cur["domains"] = sorted(set(cur["domains"]) | {d for d in doms if d and d not in SHARED})
    return out


def allow_domains() -> list[str]:
    return sorted({d for v in email_chains().values() for d in v["domains"] if d})


def chain_of(domain: str | None) -> str | None:
    """The chain (or team) key whose own domain (or a subdomain of it) sent the mail; the longest matching domain
    wins. The subscribed senders first, then any seed chain (a withdrawn chain's late mail still finds its chain, and
    its `stop` policy)."""
    d = _host(domain or "")
    if not d:
        return None
    for chains in (email_chains(), seed_chains()):
        best = None
        for k, v in chains.items():
            for x in v["domains"]:
                if x and (d == x or d.endswith("." + x)) and (best is None or len(x) > best[1]):
                    best = (k, len(x))
        if best:
            return best[0]
    return None


def is_team(key: str | None) -> bool:
    return bool(key) and (email_chains().get(key) or {}).get("kind") == "team"


def chain_name(key: str) -> str:
    return (email_chains().get(key) or seed_chains().get(key) or {}).get("name") or str(key).title()


# ------------------------------------------------------------------------------------------------------- pull
def _token() -> str:
    """The pull token from the login Keychain (never printed or logged)."""
    r = subprocess.run(["security", "find-generic-password", "-a", KEYCHAIN[0], "-s", KEYCHAIN[1], "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"no {KEYCHAIN[1]} in the Keychain (account {KEYCHAIN[0]})")
    return r.stdout.strip()


def _http(method: str, url: str, headers: dict) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, headers={**headers, "User-Agent": UA},
                                 data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def pull(fetch=None, token: str | None = None, limit: int = 200) -> dict:
    """New messages from the Worker -> inbox_dir()/YYYY-MM-DD/<key tail>.eml (written atomically); each is deleted
    remotely only after it is on disk. fetch(method, url, headers) -> (status, bytes) is injectable (tests)."""
    fetch = fetch or _http
    h = {"Authorization": f"Bearer {token or _token()}"}
    from urllib.parse import quote
    st, body = fetch("GET", f"{INBOX_URL}/v1/list?limit={int(limit)}", h)
    if st != 200:
        return {"listed": 0, "saved": 0, "deleted": 0, "errors": [f"list: HTTP {st}"]}
    msgs = json.loads(body or b"{}").get("messages") or []
    res = {"listed": len(msgs), "saved": 0, "deleted": 0, "errors": []}
    for m in msgs:
        key = str(m.get("key") or "")
        mk = re.fullmatch(r"inbox/(\d{4}-\d{2}-\d{2})/([A-Za-z0-9-]+)", key)
        if not mk:
            res["errors"].append("bad key")
            continue
        path = inbox_dir() / mk.group(1) / f"{mk.group(2)}.eml"
        if not path.exists():
            st, raw = fetch("GET", f"{INBOX_URL}/v1/raw?key={quote(key, safe='')}", h)
            if st != 200 or not raw:
                res["errors"].append(f"raw {mk.group(2)}: HTTP {st}")
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
            tmp.write_bytes(raw)
            os.replace(tmp, path)
            res["saved"] += 1
        st, _ = fetch("POST", f"{INBOX_URL}/v1/delete?key={quote(key, safe='')}", h)
        if st == 200:
            res["deleted"] += 1
        else:
            res["errors"].append(f"delete {mk.group(2)}: HTTP {st}")
    return res


# ------------------------------------------------------------------------------------------------------ parse
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _clean(text: str) -> str:
    """Visible text with every link and email address removed (tracking tokens, our address)."""
    t = _ADDR.sub("[address]", _URL.sub("", text or ""))
    # (2026-12-16, first real email) preheader padding: zero-width and soft-hyphen characters between spaces
    t = re.sub(r"[\u200b-\u200f\u00ad\u034f\u2060\ufeff]", "", t)
    t = re.sub(r"(?: [ \t]*){3,}", " ", t)
    return re.sub(r"[ \t ]+", " ", re.sub(r"\n\s*\n+", "\n", t)).strip()


def parse(raw: bytes, day: str | None = None) -> dict:
    """{sender, domain, chain, subject, date, text, unsubscribe, sha12} of one raw message."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(str(msg.get("From") or ""))[1].lower()
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    try:
        date = parsedate_to_datetime(str(msg.get("Date"))).astimezone(timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        date = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    html = plain = None
    for part in msg.walk():
        ct = part.get_content_type()
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        try:
            body = part.get_content()
        except (LookupError, ValueError, AssertionError):
            continue
        if not isinstance(body, str):
            continue
        if ct == "text/html" and html is None:
            html = body
        elif ct == "text/plain" and plain is None:
            plain = body
    if html:
        from . import verify
        text = verify.page_text(html)
    else:
        text = plain or ""
    unsub = str(msg.get("List-Unsubscribe") or "")
    return {"sender": sender, "domain": domain, "chain": chain_of(domain), "subject": str(msg.get("Subject") or ""),
            "date": date, "text": _clean(text)[:TEXT_MAX], "unsubscribe": re.findall(r"<([^>]+)>", unsub),
            "sha12": hashlib.sha256(raw).hexdigest()[:12]}


def source_id(chain: str, date: str, sha12: str) -> str:
    from . import verify
    return f"{SCHEME}{verify._squash(chain)}/{date}/{sha12}"


_ADMIN = re.compile(r"\b(?:confirm|verify|activate)\b.{0,40}\b(?:subscription|e-?mail|sign[- ]?up|address)\b|"
                    r"\bwelcome\b|\bthanks? (?:you )?for (?:signing|subscribing|joining)\b|\byou(?:'re| are) (?:in|"
                    r"subscribed|on the list)\b|\bunsubscribed?\b.{0,30}\b(?:confirm|success)|\bpreferences? (?:updated|"
                    r"saved)\b", re.I)
_OFFERISH = re.compile(r"\$\s?\d|\d+\s?%\s*off|\bfree\b|\bbogo\b|\bbuy one\b|\b\d+ for \$|\bdeal\b", re.I)


def admin_only(m: dict) -> bool:
    """A confirmation / welcome / preferences mail: nothing to read for offers (a welcome reward for joining is a
    sign-up offer, never served either)."""
    return bool(_ADMIN.search(m.get("subject") or "")) or not _OFFERISH.search(m.get("text") or "")


# ---------------------------------------------------------------------------------------------------- filters
_EXCLUSIVE = re.compile(
    r"\bexclusive(?:ly)?\b.{0,30}\b(?:subscribers?|members?|insiders?|club|e-?mail|list|fans?|vips?)\b|"
    r"\b(?:subscribers?|members?|insiders?|e-?club|vips?)[- ]only\b|\bonly for (?:our )?(?:e-?mail )?"
    r"(?:subscribers?|members?|insiders?)\b|\bfor (?:our )?(?:e-?mail |text |newsletter )?subscribers\b|"
    r"\b(?:rewards?|loyalty|club|perks|insiders?|e-?club)\s+members?\b|\bmembers? (?:get|save|receive|exclusive)\b|"
    r"\be-?mail[- ]exclusive\b|\bexclusive (?:e-?mail )?(?:offer|deal|reward)\b", re.I)
_PERSONAL = re.compile(
    r"\bjust for you\b|\bonly for you\b|\byour (?:personal|exclusive|special|unique|own) (?:offer|reward|deal|code|"
    r"coupon)\b|\bwe miss you\b|\byour birthday\b|\bbirthday (?:reward|treat|offer|gift)\b|\bhappy birthday\b|"
    r"\bpromos@|\bdealsapi\b|\bpicked for you\b|\boffer (?:is )?tied to your\b", re.I)
# (not "limit one per customer": a mass coupon says that too)
_SINGLE_USE = re.compile(r"\b(?:single|one)[- ](?:use|time[- ]use)\b|\bunique (?:code|coupon)\b|\byour (?:promo |"
                         r"coupon |offer |personal )?code\b|\bcode (?:is )?(?:valid )?for (?:one|1) use\b|"
                         r"\bnot (?:to )?be shared\b|\bdo not (?:share|forward)\b", re.I)


def personal_code(code: str | None) -> bool:
    """A code that looks issued to one person: long and mixed letters and digits (A7K2-9XQ4), or very long."""
    c = re.sub(r"[\s-]", "", str(code or ""))
    if not c:
        return False
    return len(c) >= 16 or (len(c) >= 8 and len(re.findall(r"\d", c)) >= 2 and len(re.findall(r"[A-Za-z]", c)) >= 2
                            and not re.fullmatch(r"[A-Za-z]+\d{1,3}", c))


def drink_only(o: dict) -> bool:
    """Every priced item a bar drink and no food (chain_offers.happy_hour_parts, the rule serving reads): stored like
    any chain offer, the ranker serves it only to an ask for drinks."""
    from . import chain_offers
    p = chain_offers.happy_hour_parts(o)
    return bool(p["drinks"]) and not p["food"] and not p["unknown"]


def reject_reason(d: dict) -> str | None:
    """Why an extracted email offer is not proposed (None: it is)."""
    words = " ".join(str(d.get(k) or "") for k in ("title", "summary", "price_note", "condition"))
    quotes = " ".join(str(e.get("quote") or "") for e in d.get("evidence") or [] if isinstance(e, dict))
    allw = f"{words} {quotes}"
    gates = set(d.get("gates") or [])
    if d.get("code") and (personal_code(d["code"]) or _SINGLE_USE.search(allw)):
        return "personal_code"
    if _PERSONAL.search(allw):
        return "personalised"
    if _SINGLE_USE.search(allw):
        return "single_use"
    if _EXCLUSIVE.search(allw) or "loyalty" in gates:
        return "members_or_subscribers_only"
    if gates & {"new_customer", "signup", "membership"}:
        return "signup_offer"
    from . import discover
    if discover.one_location({"title": d.get("title"), "summary": d.get("summary")}):
        return "one_location"
    if d.get("ended_or_uncertain"):
        return "ended_or_uncertain"
    return None


# --------------------------------------------------------------------------------------------------- extract
def _prompt() -> str:
    from . import discover
    rest = discover.BRAND_EXTRACT_PROMPT[discover.BRAND_EXTRACT_PROMPT.index("List every offer"):]
    head = ("Today is {weekday}, {today}. Below is the text of a marketing email {brand} sent to our business address "
            "(links removed), under a header with its URL and date. ")
    extra = ("\nThis is an email, not a web page: also leave out offers the email says are exclusive to email or text "
             "subscribers, to club, rewards or loyalty members, or 'just for you'; birthday and 'we miss you' "
             "offers; single-use, unique or personal codes; and offers for one store. Keep only offers any customer "
             "can get at the chain's US restaurants.\n\n")
    return head + rest.replace("{pages}", extra.lstrip("\n") + "{pages}")


def llm_extract(m: dict, url: str, now: datetime) -> list[dict]:
    """One no-web extraction call over one email (the brand job's schema and model)."""
    from .. import llm
    from . import discover
    block = f"=== URL: {url} | kind: {KIND} | page: email | page date: {m['date']}\nSubject: {m['subject']}\n{m['text']}"
    got = llm.extract(_prompt().format(weekday=now.strftime("%A"), today=now.strftime("%Y-%m-%d"),
                                       brand=chain_name(m["chain"]), pages=block),
                      discover.BRAND_EXTRACT_SCHEMA, model=discover.MODEL_EXTRACT, timeout=discover.EXTRACT_TIMEOUT_S,
                      offpath=True)
    return [d for d in (got or {}).get("deals") or [] if isinstance(d, dict)]


def proposal(d: dict, chain: str, url: str, date: str, text: str) -> dict:
    """One extracted offer as a proposal in the chain table's shape, citing the email."""
    items = [i for i in d.get("items") or [] if isinstance(i, dict)]
    prices = [float(i["price"]) for i in items if isinstance(i.get("price"), (int, float))]
    q = next((str(e.get("quote") or "") for e in d.get("evidence") or [] if isinstance(e, dict) and e.get("quote")), "")
    q = q[:QUOTE_MAX]
    terms = " ".join(x for x in (str(d.get("summary") or "").strip(), str(d.get("price_note") or "").strip()) if x)
    wins = d.get("windows") or [{"days": d.get("days"), "start_time": d.get("start_time"), "end_time": d.get("end_time")}]
    from . import discover
    part = bool(discover._CAVEATS[1][1].search(f"{terms} {q}"))
    return {"title": str(d.get("title") or "")[:110], "terms": terms or None, "price": min(prices) if prices else None,
            "items": items, "windows": wins, "dayparts": d.get("dayparts") or [], "categories": d.get("categories") or [],
            "deal_type": d.get("deal_type"), "code": d.get("code") or None, "valid_from": d.get("valid_from"),
            "valid_to": d.get("valid_to"), "gates": sorted(set(d.get("gates") or [])),
            "channel": d.get("channel") if d.get("channel") not in (None, "any") else None,
            "participating": int(part), "regions": json.dumps(d["regions"]) if d.get("regions") else None,
            "sources": [{"url": url, "kind": KIND, "quote": q or None, "source_date": date,
                         "checked_at": _now(), "page_confirmed": 1 if q and q.lower() in text.lower() else 0}],
            "proposed_by": KIND}


def _now() -> str:
    from . import store
    return store.now_iso()


# ---------------------------------------------------------------------------------------------------- ingest
def _files() -> list[Path]:
    d = inbox_dir()
    return sorted(d.glob("*/*.eml")) if d.exists() else []


def ingest(con=None, extract=None, now: datetime | None = None, files: list[Path] | None = None) -> dict:
    """Every stored message not ingested before -> filtered proposals to chain_offers.propose (per chain). A message
    is marked done (meta chain_email:<sha12>) once read, whatever it held; a failed extraction leaves it for the next
    run. extract(message, source id, now) -> [extracted offers] is injectable (tests; default llm_extract)."""
    from . import brand_policy, chain_offers, store
    con = con or store.connect()
    now = now or datetime.now(timezone.utc)
    extract = extract or llm_extract
    res = {"messages": 0, "new": 0, "admin": 0, "unknown_sender": 0, "team": 0, "stopped": 0, "offers": 0, "proposed": 0,
           "rejected": {}, "drink_only": 0, "errors": [], "propose": {}}
    for f in files if files is not None else _files():
        res["messages"] += 1
        try:
            raw = f.read_bytes()
        except OSError as e:
            res["errors"].append(f"{f.name}: {e}")
            continue
        m = parse(raw, f.parent.name)
        mk = f"chain_email:{m['sha12']}"
        if con.execute("SELECT 1 FROM meta WHERE k=?", (mk,)).fetchone():
            continue
        res["new"] += 1
        done = {"file": f.name, "chain": m["chain"], "date": m["date"], "at": _now()}
        if not m["chain"]:
            res["unknown_sender"] += 1
            done["result"] = "unknown_sender"
        elif is_team(m["chain"]):
            res["team"] += 1
            done["result"] = "team_newsletter"
        elif brand_policy.policy(m["chain"]) == "stop":
            res["stopped"] += 1
            done["result"] = "chain_stopped"
        elif admin_only(m):
            res["admin"] += 1
            done["result"] = "no_offer"
        else:
            url = source_id(m["chain"], m["date"], m["sha12"])
            try:
                got = extract(m, url, now)
            except Exception as e:  # noqa: BLE001 - one failed call leaves the message for the next run
                res["errors"].append(f"{f.name}: extract {type(e).__name__}: {str(e)[:100]}")
                continue
            props = []
            for d in got:
                res["offers"] += 1
                why = reject_reason(d)
                if why:
                    res["rejected"][why] = res["rejected"].get(why, 0) + 1
                    continue
                p = proposal(d, m["chain"], url, m["date"], m["text"])
                if drink_only(p):
                    res["drink_only"] += 1      # stored; served only to an ask for drinks (rank: drinks_only)
                props.append(p)
            if props:
                chain_offers.store_pages(con, {url: m["text"]}, m["chain"], "chain_email")
                out = chain_offers.propose(con, m["chain"], props, {url: m["text"]}, KIND)
                res["proposed"] += len(props)
                for k, v in out.items():
                    if isinstance(v, int):
                        res["propose"][k] = res["propose"].get(k, 0) + v
            done["result"] = f"{len(props)} proposed of {len(got)}"
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (mk, json.dumps(done)))
        con.commit()
    res["expired"] = expire_stale(con, now)
    return res


def expire_stale(con, now: datetime | None = None) -> int:
    """End servable offers whose only own sources are emails, with no stated end, whose newest email is older than
    EMAIL_FRESH_DAYS (logged as a rules change)."""
    from . import chain_offers
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(days=EMAIL_FRESH_DAYS)).strftime("%Y-%m-%d")
    n = 0
    for r in [dict(r) for r in con.execute("SELECT offer_id, brand_key, status, valid_to, sources FROM chain_offer "
                                           "WHERE status IN ('active','uncertain')")]:
        src = [s for s in chain_offers._jl(r["sources"]) if isinstance(s, dict)]
        if r["valid_to"] or not src or any(s.get("kind") in ("brand_site", "press") for s in src):
            continue
        em = [str(s.get("source_date") or "") for s in src if s.get("kind") == KIND]
        if not em or max(em) >= cut:
            continue
        con.execute("UPDATE chain_offer SET status='ended', updated_at=? WHERE offer_id=?", (_now(), r["offer_id"]))
        chain_offers.log_change(con, r["offer_id"], r["brand_key"], "end", {"status": r["status"]}, {"status": "ended"},
                                KIND, None, f"no stated end; newest email {max(em)} older than {EMAIL_FRESH_DAYS} days",
                                "auto_applied", "rules")
        n += 1
    if n:
        con.commit()
    return n


# -------------------------------------------------------------------------------------------------- withdraw
def newest_unsubscribe(chain: str) -> list[str]:
    """The List-Unsubscribe targets (https and mailto) of the newest stored email from this chain."""
    best = None
    for f in _files():
        try:
            m = parse(f.read_bytes(), f.parent.name)
        except OSError:
            continue
        if m["chain"] == chain and m["unsubscribe"] and (best is None or m["date"] >= best["date"]):
            best = m
    return best["unsubscribe"] if best else []


def withdraw(chain: str, note: str | None = None) -> dict:
    """The chain asked us to stop: read policy `stop` (nothing more ingested, its served offers withdrawn at the next
    morning refresh) and its unsubscribe targets for the operator to use once (a mailto: is sent from the inbox's
    address; an https link is opened in the browser). Nothing is clicked here."""
    from . import brand_policy
    entry = brand_policy.set_policy(chain, "stop", note=note or f"withdrawn from email promos {_now()[:10]}")
    unsub = newest_unsubscribe(chain)
    log_signup({"chain": chain, "result": "withdrawn", "notes": note or "chain asked us to stop"})
    return {"chain": chain, "policy": entry, "unsubscribe": unsub}


def log_signup(entry: dict) -> None:
    """Append one line to the private sign-up log (a `withdrawn` or `unsubscribed` line takes the sender off the
    allowlist at the next deploy)."""
    p = signup_log()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps({"at": _now(), **entry}) + "\n")
    email_chains.cache_clear()


def status(con=None) -> dict:
    from . import store
    con = con or store.connect()
    files = _files()
    done = [json.loads(v) for (v,) in con.execute("SELECT v FROM meta WHERE k LIKE 'chain_email:%'")]
    by_chain: dict[str, int] = {}
    for d in done:
        by_chain[d.get("chain") or "?"] = by_chain.get(d.get("chain") or "?", 0) + 1
    offers = con.execute("SELECT status, COUNT(*) FROM chain_offer WHERE sources LIKE ? GROUP BY status",
                         (f'%"kind": "{KIND}"%',)).fetchall()
    subs = email_chains()
    return {"subscribed": {"chains": sum(1 for v in subs.values() if v["kind"] == "chain"),
                           "teams": sum(1 for v in subs.values() if v["kind"] == "team")},
            "allow_domains": len(allow_domains()), "stored_files": len(files), "ingested": len(done), "by_chain": by_chain,
            "email_offers": {s: n for s, n in offers}}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else ""
    if cmd == "allow-domains":
        print(",".join(allow_domains()))
        return 0
    if cmd in ("pull", "ingest", "morning") and not ON:
        print(json.dumps({"skipped": "ATLAS_CHAIN_EMAIL=0"}))
        return 0
    if cmd == "pull":
        print(json.dumps(pull()))
        return 0
    if cmd == "ingest":
        print(json.dumps(ingest()))
        return 0
    if cmd == "morning":
        rc, out = 0, {}
        try:
            out["pull"] = pull()
        except Exception as e:  # noqa: BLE001 - a failed pull still ingests what is on disk
            out["pull"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
            rc = 1
        try:
            out["ingest"] = ingest()
        except Exception as e:  # noqa: BLE001
            out["ingest"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
            rc = 1
        print(json.dumps(out))
        return rc
    if cmd == "status":
        print(json.dumps(status(), indent=1))
        return 0
    if cmd == "withdraw" and len(argv) >= 2:
        note = argv[argv.index("--note") + 1] if "--note" in argv[:-1] else None
        print(json.dumps(withdraw(argv[1], note), indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
