"""One entry point for every LLM call, two backends.

DEALFINDER_LLM=cli (default): headless Claude Code (`claude -p`). It runs on the Claude
    subscription locally or inside a Claude Code cloud session, with no API key.
DEALFINDER_LLM=api: Anthropic Messages API with server-side web_search (no web_fetch) and
    structured output. Use it for scheduled jobs on plain compute (needs ANTHROPIC_API_KEY or an
    `ant auth login` profile). Metered, so budgets are enforced by the caller.

Model aliases: haiku | sonnet | opus | fable (resolved per backend).

Optional local first pass (2026-12-20, docs/DECISIONS.md "Local model for the first pass", OFF by default):
ATLAS_LLM_BACKEND=ollama sends the no-web calls of the aliases in ATLAS_OLLAMA_ALIASES (default: haiku) to a local
Ollama server (ATLAS_OLLAMA_URL, default http://127.0.0.1:11434) running ATLAS_OLLAMA_MODEL, with the schema as
Ollama's structured `format`. Web-search runs and every other alias (the Sonnet checkers) stay on the backend above.
A local call is never refused by the subscription's usage latch (it uses none of it). See docs/eval/LOCAL-MODEL-*.md.
"""
import json, os, re, subprocess, sys, tempfile, time

MODEL = "haiku"
# ids checked against the claude-api skill's model table (cached 2026-11-03) on 2026-11-09
API_MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5", "fable": "claude-fable-5-2"}


class LLMError(Exception):
    pass


def backend() -> str:
    return os.environ.get("DEALFINDER_LLM", "cli")


def model_blocked() -> str | None:
    """(review of #81) Test mode: why no model call may be made in this process, or None. A test run must never reach
    the real model: the page-set read (atlas/page_set.py) made the morning refresh's default path call it, and a full
    test run of PR #81 reached the real `claude -p` from six older test files. Every test file imports tests/_nomodel
    first, which sets ATLAS_NO_MODEL=1 (and refuses a `claude` subprocess); DEALFINDER_ATLAS_DB=/dev/null, the
    documented way to run the tests, refuses too. tests/atlas/test_no_model.py fails if any test file can reach the
    model. Pure."""
    if os.environ.get("ATLAS_NO_MODEL", "").strip() == "1":
        return "ATLAS_NO_MODEL=1 (test mode)"
    if os.environ.get("DEALFINDER_ATLAS_DB", "").strip() == "/dev/null":
        return "DEALFINDER_ATLAS_DB=/dev/null (test mode)"
    return None


def _refuse_in_test_mode() -> None:
    why = model_blocked()
    if why:
        raise LLMError(f"model calls are disabled: {why}")


# ---------------- cli backend ----------------
# The agent reads untrusted web pages, so it gets nothing of the owner's Claude Code setup to leak or trigger: it runs
# in an empty temp directory (no repo CLAUDE.md, no project memory) with no user/project/local settings (no hooks, no
# plugins, no permission rules), no MCP servers, and file/shell tools denied on top of the --tools allowlist.
# Search only (WebFetch denied too): pages are read by our fetcher alone (docs/ATLAS.md "Agents search, we read").
# Flags checked against `claude --help` (Claude Code 2.1.322) on 2026-11-17. Not --bare: it skips OAuth/keychain,
# i.e. the subscription login this backend runs on.
# (2026-12-23) Text only: --restricted and CLAUDE_CODE_DISABLE_ATTACHMENTS each keep the CLI from expanding an "@path"
# in the prompt, and text_only() breaks the form itself, so neither depends on the other or on the CLI's version
# (checked on Claude Code 2.1.355).
_AT_PATH = re.compile(r"""@(?=["'`“”‘’]|~|\.{0,2}[/\\]|file:)""", re.I)
_AT_WORD = re.compile(r"@\S+")
DENIED_TOOLS = "Bash,Read,Write,Edit,NotebookEdit,Glob,Grep,WebFetch"


def text_only(prompt: str) -> str:
    """The prompt with "@/path", "@~", "@../path" and '@"path"' written "@ ...": plain words to the CLI. An address, a
    handle, a price and a link stay as they are. Pure."""
    def climbs(m):                       # "@a/../x": every "@" before the last "../" of its word; one pass, any length
        w = m.group(0)
        i = max(w.rfind("../"), w.rfind("..\\"))
        return w if i < 0 else w[:i].replace("@", "@ ") + w[i:]
    return _AT_PATH.sub("@ ", _AT_WORD.sub(climbs, prompt))


def _cli_cmd(schema: dict, model: str, web: bool, effort: str | None = None) -> list[str]:
    tools = "WebSearch" if web else ""
    cmd = ["claude", "-p", "--model", model, "--tools", tools, "--disallowedTools", DENIED_TOOLS,
           "--setting-sources", "", "--no-session-persistence", "--strict-mcp-config", "--restricted",
           *_output_format(), "--json-schema", json.dumps(schema)]
    if web:
        cmd += ["--allowedTools", tools]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def _output_format() -> list[str]:
    """(2026-12-21, dealfinder/usage.py) stream-json (with --verbose, which -p needs for it): the same result object on
    the last line, plus a rate_limit_event line with the seven-day window's utilization and reset time (checked on
    Claude Code 2.1.345). ATLAS_CLI_STREAM=0: the plain json result (no reading)."""
    from .switches import switch
    return ["--output-format", "stream-json", "--verbose"] if switch("ATLAS_CLI_STREAM", default=True) else \
        ["--output-format", "json"]


def _cli_env() -> dict:
    """The server's environment minus ATLAS_TOKEN, with auto-memory off: without it every run gets a memory section in
    its system prompt and leaves an empty ~/.claude/projects/<temp dir>/memory behind (checked 2026-11-17)."""
    env = {k: v for k, v in os.environ.items() if k != "ATLAS_TOKEN"}
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] = "1"
    # (2026-12-21) one-off calls never read the 1-hour prompt cache they paid to write; an operator's own value wins
    env.setdefault("FORCE_PROMPT_CACHING_5M", "1")
    return env


USAGE_KEYS = ("in_tok", "cache_write_tok", "cache_read_tok", "out_tok", "model_ids")


def usage_of(out: dict) -> dict:
    """(2026-12-04, docs/DECISIONS.md "Model A/B for page reads") tokens and the model that answered, from the CLI's
    `--output-format json` result: `usage` (input, cache write, cache read, output tokens) and `modelUsage` (keyed by
    the resolved model id, e.g. claude-sonnet-5-5 for the alias `sonnet`, checked with Claude Code 2.1.337). {} when
    the CLI gave neither. Pure."""
    u = out.get("usage") if isinstance(out.get("usage"), dict) else {}
    mu = out.get("modelUsage") if isinstance(out.get("modelUsage"), dict) else {}
    got = {}
    for k, name in (("input_tokens", "in_tok"), ("cache_creation_input_tokens", "cache_write_tok"),
                    ("cache_read_input_tokens", "cache_read_tok"), ("output_tokens", "out_tok")):
        if isinstance(u.get(k), int) and not isinstance(u.get(k), bool):
            got[name] = u[k]
    if mu:
        got["model_ids"] = sorted(mu)
    return got


def _cli(prompt: str, schema: dict, model: str, web: bool, timeout: int, meta: dict | None = None,
         effort: str | None = None) -> dict:
    _refuse_in_test_mode()
    cmd = _cli_cmd(schema, model, web, effort)
    t0 = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="dealfinder-agent-") as cwd:
            p = subprocess.run(cmd, input=text_only(prompt), capture_output=True, text=True, timeout=timeout, cwd=cwd,
                               env=_cli_env())
    except subprocess.TimeoutExpired as e:
        raise LLMError("timeout") from e
    wall = time.monotonic() - t0
    from . import usage
    try:
        out, info = usage.parse_cli_stdout(p.stdout)
    except ValueError as e:
        usage.record({"backend": "cli", "wall_s": round(wall, 3)}, model, web, ok=False, err="bad CLI output")
        # the tail: in a stream-json transcript the error (a usage-limit wording) is on the last lines
        raise LLMError(f"bad CLI output: {p.stdout[-300:]} {p.stderr[-200:]}") from e
    meta = meta if meta is not None else {}
    # wall vs the CLI's own timer: wall - duration_ms is process start-up/teardown overhead
    for k in USAGE_KEYS:  # (review of the model A/B) a retried call keeps no tokens of an earlier attempt
        meta.pop(k, None)
    dur = (out.get("duration_ms") or 0) / 1000
    meta.update({"backend": "cli", "wall_s": round(wall, 3), "cli_duration_s": dur,
                 "api_s": (out.get("duration_api_ms") or 0) / 1000, "cli_overhead_s": round(wall - dur, 3),
                 "cost_usd": out.get("total_cost_usd"), **usage_of(out)})
    rate = usage.rate_reading(info)
    if rate:
        meta["weekly"] = rate
    # (2026-12-21, dealfinder/usage.py) one ledger line a call, outside the repo
    usage.record(meta, model, web, ok=not out.get("is_error") and out.get("structured_output") is not None,
                 err=str(out.get("result"))[:160] if out.get("is_error") else None, rate=rate)
    if out.get("is_error"):
        raise LLMError(f"{out.get('subtype')}: {str(out.get('result'))[:300]}")
    if out.get("structured_output") is None:      # (review of #84) answered off-schema: the model's own words
        raise AnswerError(f"{out.get('subtype')}: {str(out.get('result'))[:300]}")
    return out["structured_output"]


# ---------------- api backend ----------------
def _strictify(s):
    """Structured outputs want closed objects."""
    if isinstance(s, dict):
        s = {k: _strictify(v) for k, v in s.items()}
        if s.get("type") == "object" or (isinstance(s.get("type"), list) and "object" in s["type"]):
            s.setdefault("additionalProperties", False)
        return s
    if isinstance(s, list):
        return [_strictify(x) for x in s]
    return s


def _api(prompt: str, schema: dict, model: str, web: bool, timeout: int, effort: str | None) -> dict:
    _refuse_in_test_mode()
    import anthropic
    client = anthropic.Anthropic(timeout=timeout)
    mid = API_MODELS.get(model, model)
    tools = []
    if web:
        new = not mid.startswith("claude-haiku")  # dynamic-filtering variants need Sonnet/Opus/Fable-class models
        tools = [{"type": "web_search_20260209" if new else "web_search_20250305", "name": "web_search", "max_uses": 8}]
    kw = dict(model=mid, max_tokens=16000, tools=tools or anthropic.NOT_GIVEN,
              output_config={"format": {"type": "json_schema", "schema": _strictify(schema)},
                             **({"effort": effort} if effort and mid != "claude-haiku-4-5" else {})})
    messages = [{"role": "user", "content": prompt}]
    for _ in range(5):  # resume server-tool loops that pause
        if mid in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"):
            resp = client.beta.messages.create(messages=messages, betas=["server-side-fallback-2026-07-01"],
                                               fallbacks="default", **kw)
        else:
            resp = client.messages.create(messages=messages, **kw)
        if resp.stop_reason != "pause_turn":
            break
        messages = [messages[0], {"role": "assistant", "content": resp.content}]
    if resp.stop_reason == "refusal":
        raise LLMError("refusal")
    text = "".join(b.text for b in resp.content if b.type == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise AnswerError(f"non-JSON output ({resp.stop_reason}): {text[:200]}") from e


# (2026-11-27, docs/DECISIONS.md "Pacing limits removed") jobs now keep many model calls in flight
# (atlas/modelpool.py) instead of a fixed low number under a dollar cap. A rate-limited or overloaded answer is waited
# out here, for every caller: exponential back-off from BACKOFF_S (doubling, at most BACKOFF_MAX_S, RATE_RETRIES
# retries), and every thread of the process pauses until the latest back-off ends, so the service sees fewer calls,
# not the same number retried at once. The subscription's usage limit is not waited out: it raises
# "usage_limit: ..." at once, which atlas/modelpool.Guard turns into a stop.
import re as _re
import threading as _threading

RATE_RX = _re.compile(r"rate[ _-]?limit|\b429\b|overloaded|\b529\b|too many requests|rate_limit_error", _re.I)
# (review of #84) what the `claude` CLI prints when the subscription's allowance is used up. No saved log of this
# machine holds one (the 2026-11-27 bulk re-read counted 0 rate-limit and 0 quota events in 3,828 calls), so this
# covers the CLI's known wordings: "Claude AI usage limit reached|<epoch>" (older), "5-hour limit reached ∙ resets
# 3pm", "Weekly limit reached · resets Mon 9am", "You've hit your limit · resets 5pm (America/New_York)", "Session
# limit reached", "out of extra usage". A plain "rate limit reached" (an API 429) stays a rate limit, waited out.
USAGE_RX = _re.compile(r"usage limit|hit your (?!rate)(?:\w+ )?limit|(?:5-hour|five-hour|session|weekly|daily|monthly|"
                       r"opus|sonnet) limit|limit (?:will )?resets?\b|limit reached\W+resets?\b|"
                       r"reached your (?!rate)(?:\w+ )?limit|out of (?:extra )?usage", _re.I)


class AnswerError(LLMError):
    """(review of #84) The model answered, but not in the schema: its own text is in the message (a page's words may
    say "rate limit" or "resets at 5pm"), so it is never read as a rate or usage limit."""
RATE_RETRIES = int(os.environ.get("ATLAS_MODEL_RATE_RETRIES") or 6)
BACKOFF_S = float(os.environ.get("ATLAS_MODEL_BACKOFF_S") or 15.0)
BACKOFF_MAX_S = 300.0
_pause = {"until": 0.0}
_pause_lock = _threading.Lock()


def _rate_kind(e: BaseException) -> str | None:
    """'usage' (the subscription's limit: stop), 'rate' (slow down: retry later) or None. Pure."""
    if isinstance(e, AnswerError):
        return None
    s = f"{type(e).__name__}: {e}"
    if USAGE_RX.search(s):
        return "usage"
    if RATE_RX.search(s) or type(e).__name__ in ("RateLimitError", "OverloadedError"):
        return "rate"
    return None


# (2026-12-06, docs/DECISIONS.md "A model failure is never a verdict") once the subscription's usage limit has answered
# in this process, every later call fails the same way until it resets (hours), so `run` refuses at once for
# USAGE_LATCH_S instead of starting another `claude -p` child (on 2026-12-04 a queue of onboardings made ~3,700 calls
# after the weekly limit, each failing). usage_limited() says whether the limit was met at all in this process: the
# `jobs` command exits non-zero (3) with a message when it was. reset_usage_limit() clears it (tests, a long-lived
# server after the reset).
USAGE_LATCH_S = float(os.environ.get("ATLAS_USAGE_LATCH_S") or 1800.0)
_usage = {"msg": None, "at": 0.0}
_usage_lock = _threading.Lock()


def usage_limited() -> str | None:
    """The usage-limit message this process met, or None."""
    with _usage_lock:
        return _usage["msg"]


def reset_usage_limit() -> None:
    with _usage_lock:
        _usage["msg"], _usage["at"] = None, 0.0


def _note_usage(msg: str) -> None:
    with _usage_lock:
        _usage["msg"] = _usage["msg"] or msg
        _usage["at"] = time.monotonic()


def usage_latched() -> str | None:
    """The usage-limit message while the latch holds (USAGE_LATCH_S since it last answered), or the weekly-share pause
    (pause_claude), else None: what a job's stop checks read, so a long-lived process starts again after the reset.
    (2026-12-21) None while the local fallback can take this process's first-pass calls (local_fallback_ready): the
    screens go on with Haiku's reads on the local model; every Claude call is still refused at once in run()."""
    msg = _usage_latched() or claude_paused()
    if msg and local_fallback_ready():
        return None
    return msg


def _usage_latched() -> str | None:
    with _usage_lock:
        if _usage["msg"] and time.monotonic() - _usage["at"] < USAGE_LATCH_S:
            return _usage["msg"]
    return None


def _call_with_backoff(call, sleep=time.sleep):
    """call() with the back-off above. Returns call()'s result or raises its last error."""
    tries = 0
    while True:
        with _pause_lock:
            wait = _pause["until"] - time.monotonic()
        if wait > 0:
            sleep(wait)
        try:
            return call()
        except Exception as e:  # noqa: BLE001 - classified below, re-raised unless it is a rate limit
            kind = _rate_kind(e)
            if kind == "usage":
                _note_usage(str(e)[:240])
                raise LLMError(f"usage_limit: {str(e)[:240]}") from e
            if kind != "rate" or tries >= RATE_RETRIES:
                raise
            delay = min(BACKOFF_MAX_S, BACKOFF_S * (2 ** tries))
            tries += 1
            with _pause_lock:
                _pause["until"] = max(_pause["until"], time.monotonic() + delay)


def run(prompt: str, schema: dict, *, model: str = MODEL, web: bool = False, timeout: int = 600,
        effort: str | None = None, meta: dict | None = None, offpath: bool = False, local_ok: bool = False) -> dict:
    """offpath=True: a background / prewarm read, never a request. Public mode refuses every call except those, and
    those only when DEALFINDER_LLM_BACKGROUND=1 (Atlas discovery passes offpath=True; docs/ATLAS.md).
    local_ok=True: a first-pass read whose rows carry the backend that answered (discover._extract_rows): with
    ATLAS_LOCAL_FALLBACK=1 it goes to the local model once the usage limit answered or the weekly share is passed."""
    if os.environ.get("DEALFINDER_PUBLIC") == "1" and not (offpath and os.environ.get("DEALFINDER_LLM_BACKGROUND") == "1"):
        raise LLMError("LLM calls are disabled in public mode")
    from .atlas import netguard           # (2026-11-27) a store-only job (atlas/netguard.py) makes no model call
    if not netguard.llm_allowed():
        raise LLMError(f"LLM calls are disabled inside the store-only job `{netguard.active()}`")
    _refuse_in_test_mode()              # (review of #81) never in a test run
    if ollama_routes(model, web):       # (2026-12-20) local: no subscription limit to latch on, no back-off needed
        return _local_call(prompt, schema, timeout, meta, ollama_model())
    latched = _usage_latched() or claude_paused()
    if latched:                         # (2026-12-06) the limit answered already: no call that is sure to fail
        if fallback_routes(model, web, local_ok):
            return _local_call(prompt, schema, timeout, meta, fallback_model())
        raise LLMError(f"usage_limit: {latched} (met earlier in this run; no call made)")
    try:
        return _call_with_backoff(lambda: _run_once(prompt, schema, model, web, timeout, effort, meta))
    except LLMError as e:               # (2026-12-21) the limit answered this call: the fallback reads it instead
        if str(e).startswith("usage_limit") and fallback_routes(model, web, local_ok):
            return _local_call(prompt, schema, timeout, meta, fallback_model())
        raise


# ---------------- weekly-share pause and local fallback (2026-12-21) ----------------
# docs/DECISIONS.md "Usage meter, weekly share and local fallback". pause_claude(why): the national loop passed its
# weekly share (dealfinder/usage.py), so this process makes no more Claude calls; each is refused as "usage_limit: ..."
# (no verdict, like the real limit). With ATLAS_LOCAL_FALLBACK=1, the no-web first-pass calls that opted in
# (local_ok=True, aliases ATLAS_LOCAL_FALLBACK_ALIASES, default haiku) go to the local Ollama model instead, during
# the pause or once the real limit answered. Sonnet / Opus calls (the checkers) never go local: they wait.
# One heavy local job at a time: the first local call takes an exclusive lock file for the life of the process
# (LOCAL_LOCK; a second process gets "local model busy" and falls back to waiting), and the process runs at most
# ATLAS_LOCAL_PARALLEL local calls at once (default 1: the 2026-12-20 eval saw no gain from parallel requests). A
# thread waits at most ATLAS_LOCAL_WAIT_S for its turn, and a process spends at most ATLAS_LOCAL_FALLBACK_WALL_S of
# local call time (default 4 h) before the fallback turns off for it (about 33 pages an hour: a morning refresh's
# thousands of calls must not run for days).
LOCAL_FALLBACK_MODEL = "qwen3.8:27b-q4_K_M"
_claude_pause = {"msg": None}
_local = {"fd": None, "busy_by": None, "spent_s": 0.0, "off": None}
_local_lock = _threading.Lock()
_flock_lock = _threading.Lock()     # flock is per open file: two threads probing at once refused each other (12-21)
_local_sem: dict = {"sem": None, "n": 0}


def pause_claude(msg: str) -> None:
    _claude_pause["msg"] = str(msg)[:240]


def resume_claude() -> None:
    _claude_pause["msg"] = None


def claude_paused() -> str | None:
    return _claude_pause["msg"]


def fallback_on() -> bool:
    from .switches import switch
    return switch("ATLAS_LOCAL_FALLBACK", default=False)


def fallback_model() -> str:
    return (os.environ.get("ATLAS_LOCAL_FALLBACK_MODEL") or os.environ.get("ATLAS_OLLAMA_MODEL") or
            LOCAL_FALLBACK_MODEL).strip()


def fallback_routes(model: str, web: bool, local_ok: bool) -> bool:
    """This Claude call goes to the local model instead of waiting: the caller opted in, no web search, the alias is
    one of ATLAS_LOCAL_FALLBACK_ALIASES (default haiku), the fallback is on and not spent for this process. Never a
    Sonnet / Opus alias unless an operator lists it."""
    if not local_ok or web or not fallback_on() or _local["off"]:
        return False
    aliases = {a.strip() for a in (os.environ.get("ATLAS_LOCAL_FALLBACK_ALIASES") or "haiku").split(",") if a.strip()}
    return model in aliases


def local_fallback_ready() -> bool:
    """The fallback is on, not spent and no other process holds the local model (this one may). Takes nothing."""
    if not fallback_on() or _local["off"]:
        return False
    if _local["fd"] is not None:
        return True
    return _try_local_lock(keep=False)


def _local_lock_path() -> str:
    from . import usage
    d = usage.usage_dir()
    base = str(d) if d is not None else tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "local-model.lock")


def _try_local_lock(keep: bool = True) -> bool:
    """Take (keep) or only test the one-job lock file. One thread of this process at a time: on 12-21 the national
    job's four areas tested it together, refused each other, and the run ended with nothing read."""
    with _flock_lock:
        return True if _local["fd"] is not None else _flock_once(keep)


def _flock_once(keep: bool) -> bool:
    import fcntl
    try:
        fd = os.open(_local_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            _local["busy_by"] = os.pread(fd, 64, 0).decode(errors="replace").strip() or "another process"
        except OSError:
            pass
        os.close(fd)
        return False
    if not keep:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        return True
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"pid {os.getpid()} {' '.join(sys.argv[1:3])}".encode(), 0)
    _local["fd"] = fd               # held until the process ends (the OS releases it)
    return True


def _local_call(prompt: str, schema: dict, timeout: int, meta: dict | None, model: str | None) -> dict:
    """One local call under the one-job lock and the per-process slot (see above)."""
    with _local_lock:
        if _local["fd"] is None and not _try_local_lock():
            raise LLMError(f"usage_limit: local model busy ({_local['busy_by']} holds it); no call made")
        if _local_sem["sem"] is None:
            n = max(1, int(os.environ.get("ATLAS_LOCAL_PARALLEL") or 1))
            _local_sem.update(sem=_threading.BoundedSemaphore(n), n=n)
    wait_s = float(os.environ.get("ATLAS_LOCAL_WAIT_S") or 900)
    if not _local_sem["sem"].acquire(timeout=wait_s):
        raise LLMError(f"usage_limit: local model queue longer than {wait_s:.0f} s; no call made")
    t0 = time.monotonic()
    try:
        return _ollama(prompt, schema, timeout, meta, model=model)
    finally:
        _local_sem["sem"].release()
        with _local_lock:
            _local["spent_s"] += time.monotonic() - t0
            cap = float(os.environ.get("ATLAS_LOCAL_FALLBACK_WALL_S") or 4 * 3600)
            if _local["spent_s"] >= cap and not _local["off"]:
                _local["off"] = f"local fallback spent its {cap:.0f} s for this process"
                print(f"  ! {_local['off']}", flush=True)


# ---------------- optional local backend (ollama) ----------------
# (2026-12-20, docs/DECISIONS.md "Local model for the first pass") off unless ATLAS_LLM_BACKEND=ollama. Only no-web
# calls of the aliases in ATLAS_OLLAMA_ALIASES go local; the page text stays on this machine either way.
OLLAMA_URL = "http://127.0.0.1:11434"


def ollama_on() -> bool:
    return os.environ.get("ATLAS_LLM_BACKEND", "").strip().lower() == "ollama"


def ollama_model() -> str | None:
    return (os.environ.get("ATLAS_OLLAMA_MODEL") or "").strip() or None


def ollama_routes(model: str, web: bool) -> bool:
    """This call goes to the local model: the backend is on, a model is named, the call needs no web search and its
    alias is one of ATLAS_OLLAMA_ALIASES (default haiku). Pure (reads the environment)."""
    if web or not ollama_on() or not ollama_model():
        return False
    aliases = {a.strip() for a in (os.environ.get("ATLAS_OLLAMA_ALIASES") or "haiku").split(",") if a.strip()}
    return model in aliases


def model_label(model: str, web: bool = False) -> str:
    """What answers calls for this alias, for lineage ids such as discover.EXTRACTOR_ID: the alias itself, or
    local_label() when the local backend takes it. With the backend off this is `model`, unchanged."""
    return local_label(ollama_model()) if ollama_routes(model, web) else model


def local_label(model: str | None) -> str:
    """(2026-12-21) the marker of a local model's read in lineage ids: 'local:<model>' (was 'ollama/<model>')."""
    return f"local:{model}"


def answered_locally(meta: dict | None) -> str | None:
    """local_label of the model that answered a call, from its meta, or None when Claude answered."""
    if isinstance(meta, dict) and meta.get("backend") == "ollama":
        return local_label(meta.get("local_model") or (meta.get("model_ids") or [None])[0])
    return None


def schema_notes(schema: dict, prefix: str = "") -> list[str]:
    """The schema's field rules as short lines ("deals[].days: Mon=0..Sun=6, ..."; a short enum's values). Claude's
    structured output shows the model the schema's descriptions; Ollama's `format` only constrains the grammar, so a
    local model never sees them (the eval of 2026-12-20: without them both local models wrote Sunday=0 days and
    guessed `channel`). Long enums (the ontology lists) are left to the grammar. Pure."""
    out: list[str] = []
    if not isinstance(schema, dict):
        return out
    for k, v in (schema.get("properties") or {}).items():
        if not isinstance(v, dict):
            continue
        path = f"{prefix}{k}"
        enum = v.get("enum") or ((v.get("items") or {}).get("enum") if isinstance(v.get("items"), dict) else None)
        bits = [str(v["description"])] if v.get("description") else []
        if enum and len(enum) <= 8:
            bits.append("one of " + ", ".join(map(str, enum)))
        if bits:
            out.append(f"{path}: " + "; ".join(bits))
        items = v.get("items") if isinstance(v.get("items"), dict) else None
        if items and items.get("properties"):
            out += schema_notes(items, path + "[].")
        elif v.get("properties"):
            out += schema_notes(v, path + ".")
    return out


def _ollama_body(prompt: str, schema: dict, model: str | None = None) -> dict:
    """The /api/chat request. think false: the first pass wants the answer, not a reasoning trace (a thinking model
    takes ATLAS_OLLAMA_THINK=1). temperature 0: the same page reads the same way. The schema's field rules
    (schema_notes) follow the prompt unless ATLAS_OLLAMA_SCHEMA_NOTES=0. Pure."""
    from .switches import switch
    think = switch("ATLAS_OLLAMA_THINK", default=False)
    notes = schema_notes(schema) if switch("ATLAS_OLLAMA_SCHEMA_NOTES", default=True) else []
    if notes:
        prompt = prompt + "\n\nAnswer as JSON. Field rules:\n" + "\n".join(f"- {n}" for n in notes)
    return {"model": model or ollama_model(), "stream": False, "think": think, "format": schema,
            "keep_alive": os.environ.get("ATLAS_OLLAMA_KEEP_ALIVE") or "30m",
            "messages": [{"role": "user", "content": prompt}],
            "options": {"temperature": 0, "num_ctx": int(os.environ.get("ATLAS_OLLAMA_NUM_CTX") or 16384),
                        "num_predict": int(os.environ.get("ATLAS_OLLAMA_NUM_PREDICT") or 6144)}}


def _ollama_post(url: str, body: dict, timeout: int) -> dict:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise LLMError(f"ollama HTTP {e.code}: {e.read()[:200]!r}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LLMError(f"ollama unreachable: {str(e)[:200]}") from e
    except json.JSONDecodeError as e:
        raise LLMError(f"ollama bad response: {e}") from e


def _ollama(prompt: str, schema: dict, timeout: int, meta: dict | None = None, post=None,
            model: str | None = None) -> dict:
    """One local structured call (model: default ATLAS_OLLAMA_MODEL). meta gets backend, wall_s, in_tok, out_tok,
    tok_s (generation), model_ids, cost_usd 0. An unreachable server or an HTTP error is an LLMError (no verdict); text
    that is not the schema's JSON object is an AnswerError, like the other backends."""
    _refuse_in_test_mode()
    from . import usage
    model = model or ollama_model()
    base = (os.environ.get("ATLAS_OLLAMA_URL") or OLLAMA_URL).rstrip("/")
    t0 = time.monotonic()
    try:
        out = (post or _ollama_post)(base + "/api/chat", _ollama_body(prompt, schema, model), timeout)
    except LLMError as e:
        usage.record({"backend": "ollama", "wall_s": round(time.monotonic() - t0, 3), "cost_usd": 0.0},
                     f"local:{model}", ok=False, err=str(e))
        raise
    wall = time.monotonic() - t0
    meta = meta if meta is not None else {}
    for k in USAGE_KEYS:
        meta.pop(k, None)
    ev_n, ev_ns = out.get("eval_count") or 0, out.get("eval_duration") or 0
    meta.update({"backend": "ollama", "wall_s": round(wall, 3), "cli_overhead_s": 0.0, "cost_usd": 0.0,
                 "in_tok": out.get("prompt_eval_count") or 0, "out_tok": ev_n,
                 "tok_s": round(ev_n / (ev_ns / 1e9), 1) if ev_ns else None,
                 "model_ids": [str(out.get("model") or model)], "local_model": model})
    usage.record(meta, f"local:{model}", ok=not out.get("error"), err=out.get("error"))
    if out.get("error"):
        raise LLMError(f"ollama: {str(out['error'])[:300]}")
    text = str((out.get("message") or {}).get("content") or "")
    if out.get("done_reason") == "length":
        raise AnswerError(f"ollama: answer cut at num_predict ({len(text)} chars)")
    try:
        got = json.loads(text)
    except json.JSONDecodeError as e:
        raise AnswerError(f"ollama non-JSON output: {text[:200]}") from e
    if not isinstance(got, dict):
        raise AnswerError(f"ollama answer is not an object: {text[:200]}")
    return got


def _run_once(prompt, schema, model, web, timeout, effort, meta) -> dict:
    if backend() == "api":
        t0 = time.monotonic()
        out = _api(prompt, schema, model, web, timeout, effort)
        if meta is not None:
            meta.update({"backend": "api", "wall_s": round(time.monotonic() - t0, 3), "cli_overhead_s": 0.0})
        return out
    return _cli(prompt, schema, model, web, timeout, meta, effort)


def extract(prompt: str, schema: dict, *, model: str = MODEL, timeout: int = 180, meta: dict | None = None,
            offpath: bool = False, local_ok: bool = False) -> dict:
    """No-tools structured extraction. `meta`, when given, gets timings (wall, CLI duration, CLI start-up overhead).
    local_ok: see run (meta['backend'] == 'ollama' says the local model answered)."""
    return run(prompt, schema, model=model, web=False, timeout=timeout, meta=meta, offpath=offpath, local_ok=local_ok)


def agent(prompt: str, schema: dict, *, model: str = MODEL, timeout: int = 600, effort: str | None = None,
          meta: dict | None = None, offpath: bool = False) -> dict | None:
    """Web-search agent run (search only, no page fetches); returns None on failure (callers treat as 'no verdict').
    `meta`, when given, gets timings and cost, and `error` on failure. offpath=True marks a background job (see run)."""
    try:
        return run(prompt, schema, model=model, web=True, timeout=timeout, effort=effort, meta=meta, offpath=offpath)
    except LLMError as e:
        if meta is not None:
            meta["error"] = str(e)[:300]
        print(f"  ! agent {model}: {str(e)[:160]}", flush=True)
        return None
