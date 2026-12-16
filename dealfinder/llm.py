"""One entry point for every LLM call, two backends.

DEALFINDER_LLM=cli (default): headless Claude Code (`claude -p`). It runs on the Claude
    subscription locally or inside a Claude Code cloud session, with no API key.
DEALFINDER_LLM=api: Anthropic Messages API with server-side web_search (no web_fetch) and
    structured output. Use it for scheduled jobs on plain compute (needs ANTHROPIC_API_KEY or an
    `ant auth login` profile). Metered, so budgets are enforced by the caller.

Model aliases: haiku | sonnet | opus | fable (resolved per backend).
"""
import json, os, subprocess, tempfile, time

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
DENIED_TOOLS = "Bash,Read,Write,Edit,NotebookEdit,Glob,Grep,WebFetch"


def _cli_cmd(schema: dict, model: str, web: bool, effort: str | None = None) -> list[str]:
    tools = "WebSearch" if web else ""
    cmd = ["claude", "-p", "--model", model, "--tools", tools, "--disallowedTools", DENIED_TOOLS,
           "--setting-sources", "", "--no-session-persistence", "--strict-mcp-config",
           "--output-format", "json", "--json-schema", json.dumps(schema)]
    if web:
        cmd += ["--allowedTools", tools]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def _cli_env() -> dict:
    """The server's environment minus ATLAS_TOKEN, with auto-memory off: without it every run gets a memory section in
    its system prompt and leaves an empty ~/.claude/projects/<temp dir>/memory behind (checked 2026-11-17)."""
    env = {k: v for k, v in os.environ.items() if k != "ATLAS_TOKEN"}
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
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
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                               env=_cli_env())
    except subprocess.TimeoutExpired as e:
        raise LLMError("timeout") from e
    wall = time.monotonic() - t0
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError as e:
        raise LLMError(f"bad CLI output: {p.stdout[:200]} {p.stderr[:200]}") from e
    if meta is not None:  # wall vs the CLI's own timer: wall - duration_ms is process start-up/teardown overhead
        for k in USAGE_KEYS:  # (review of the model A/B) a retried call keeps no tokens of an earlier attempt
            meta.pop(k, None)
        dur = (out.get("duration_ms") or 0) / 1000
        meta.update({"backend": "cli", "wall_s": round(wall, 3), "cli_duration_s": dur,
                     "api_s": (out.get("duration_api_ms") or 0) / 1000, "cli_overhead_s": round(wall - dur, 3),
                     "cost_usd": out.get("total_cost_usd"), **usage_of(out)})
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
    """The usage-limit message while the latch holds (USAGE_LATCH_S since it last answered), else None: what a job's
    stop checks read, so a long-lived process starts again after the reset."""
    return _usage_latched()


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
        effort: str | None = None, meta: dict | None = None, offpath: bool = False) -> dict:
    """offpath=True: a background / prewarm read, never a request. Public mode refuses every call except those, and
    those only when DEALFINDER_LLM_BACKGROUND=1 (Atlas discovery passes offpath=True; docs/ATLAS.md)."""
    if os.environ.get("DEALFINDER_PUBLIC") == "1" and not (offpath and os.environ.get("DEALFINDER_LLM_BACKGROUND") == "1"):
        raise LLMError("LLM calls are disabled in public mode")
    from .atlas import netguard           # (2026-11-27) a store-only job (atlas/netguard.py) makes no model call
    if not netguard.llm_allowed():
        raise LLMError(f"LLM calls are disabled inside the store-only job `{netguard.active()}`")
    _refuse_in_test_mode()              # (review of #81) never in a test run
    latched = _usage_latched()
    if latched:                         # (2026-12-06) the limit answered already: no call that is sure to fail
        raise LLMError(f"usage_limit: {latched} (met earlier in this run; no call made)")
    return _call_with_backoff(lambda: _run_once(prompt, schema, model, web, timeout, effort, meta))


def _run_once(prompt, schema, model, web, timeout, effort, meta) -> dict:
    if backend() == "api":
        t0 = time.monotonic()
        out = _api(prompt, schema, model, web, timeout, effort)
        if meta is not None:
            meta.update({"backend": "api", "wall_s": round(time.monotonic() - t0, 3), "cli_overhead_s": 0.0})
        return out
    return _cli(prompt, schema, model, web, timeout, meta, effort)


def extract(prompt: str, schema: dict, *, model: str = MODEL, timeout: int = 180, meta: dict | None = None,
            offpath: bool = False) -> dict:
    """No-tools structured extraction. `meta`, when given, gets timings (wall, CLI duration, CLI start-up overhead)."""
    return run(prompt, schema, model=model, web=False, timeout=timeout, meta=meta, offpath=offpath)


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
