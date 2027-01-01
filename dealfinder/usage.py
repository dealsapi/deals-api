"""Subscription usage: a per-call ledger, the weekly meter, run estimates and the national loop's weekly share
(2026-12-21; docs/DECISIONS.md "Usage meter, weekly share and local fallback").

Every model call (dealfinder.llm) appends one line to a private JSONL ledger OUTSIDE the repo
(~/Library/Application Support/deals-api-data/usage/ledger-YYYY-MM.jsonl; ATLAS_USAGE_DIR moves it): ts, job, step,
model alias and resolved ids, backend, tokens, cost_usd (the CLI's total_cost_usd: the API-list-price equivalent, not
money; the calls run on the flat-rate subscription), wall_s, ok/err, and the weekly-limit reading when the CLI gave one.

The weekly-limit reading is REAL, not estimated. Checked on Claude Code 2.1.345 (2026-12-21): with
`--output-format stream-json --verbose`, `claude -p` emits a `rate_limit_event` line before its result:
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1798304400,
     "rateLimitType": "seven_day", "unifiedWindows": {"seven_day": {"utilization": 0.51, "resetsAt": ...}}, ...}}
utilization is the share of the seven-day window used (0.51 = 51%, two decimals) and resetsAt the epoch second it
resets (2026-12-26 17:00Z = Saturday 9am PT, the "resets Dec 19 at 9am (America/Los_Angeles)" of the limit message a
week earlier). The plain `--output-format json` result carries no such field. dealfinder.llm now runs the CLI with
stream-json and keeps that reading on each ledger line; `probe()` makes one tiny Haiku call for a fresh reading.

What the reading does not say is WHO used it: interactive Claude Code sessions (the owner's, the build agents') share
the same weekly budget and never pass through dealfinder.llm. So the meter splits the real total into the pipeline's
jobs and steps (their ledger cost converted to percent points with K, below) and "interactive/other" (the rest).

K, percent points of the week per ledger dollar, is an ESTIMATE: the limit is not documented as proportional to the
API-equivalent cost. Between two readings, Delta(utilization) = K x pipeline cost + interactive use, so
Delta(util) / pipeline cost is an upper bound on K; the meter takes the smallest such bound over the ledger's spans
(at least K_MIN_USD of pipeline cost and K_MIN_PTS points apart), else ATLAS_USAGE_PCT_PER_USD, else DEFAULT_K (the
2026-12-21 calibration, see docs/DECISIONS.md). An upper bound on K overstates the pipeline's share, which errs on the
side of headroom for the interactive sessions.

    record(meta, ...)                  one ledger line (llm calls it; never raises)
    meter(now=None, probe=True)        {used_pct, resets_at, by_job, by_step, interactive_other_pct, projected_pct, ...}
    estimate(step, n)                  percent of the week n calls (or rows) of a step would take
    share_passed(share)                the national loop's check: a reason string once the week's use passed the share
    write_today(m)                     deals-api-data/usage/today.json and the morning's one line
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

WEEK_S = 7 * 24 * 3600
PROBE_MAX_AGE_S = 15 * 60        # meter(): a reading older than this is refreshed with probe()
K_MIN_USD = 10.0                  # a span gives a K bound only with this much pipeline cost in it ...
K_MIN_PTS = 3.0                   # ... and this many points of utilization between its ends
# (2026-12-21 calibration, docs/DECISIONS.md "Usage meter, weekly share and local fallback") percent points of the week
# per ledger dollar, used until the ledger has its own spans: 51% used at 2026-12-21 16:00Z against an estimated
# ~$810 of pipeline cost since the 12-19 17:00Z reset (logged step costs plus measured per-call costs times call
# counts for the steps that log none) gives an upper bound of ~0.063 (100% of a week >= ~$1,600 of list-price calls).
DEFAULT_K = 0.063
# fallback cost of one Claude call of a step when the ledger has none of its calls yet (USD, the CLI's
# total_cost_usd), measured 2026-12-21 on production rows, read-only: the Sonnet row check 8 calls, mean $0.0165;
# the adjudicator 4 rows, reader A (Sonnet) $0.016 + reader B (Opus) $0.050 = $0.033 a call; the 12-20 refresh's
# 4,591 calls for $89.05; the national screens' 5,877 calls for $27.41 (onboard reports since 12-19 17:00Z)
FALLBACK_CALL_USD = {"row-check": 0.0165, "adjudicate": 0.033, "carried-recheck": 0.0165, "refresh": 0.0194,
                     "national": 0.0047}
# named estimates for `jobs usage --estimate NAME --n N`: (ledger step, model calls per item)
PRESETS = {"row-check-recheck": ("row-check", 1.0), "row-check": ("row-check", 1.0),
           "adjudicate": ("adjudicate", 2.0), "carried-recheck": ("carried-recheck", 2.0)}

_lock = threading.Lock()
_ctx = {"step": None}


# ---------------------------------------------------------------------------------------------------------- where
def usage_dir() -> Path | None:
    """The ledger's folder. In test mode (dealfinder.llm.model_blocked) only an explicit ATLAS_USAGE_DIR is written."""
    p = (os.environ.get("ATLAS_USAGE_DIR") or "").strip()
    if p:
        return Path(p)
    if os.environ.get("ATLAS_NO_MODEL", "").strip() == "1" or os.environ.get("DEALFINDER_ATLAS_DB", "") == "/dev/null":
        return None
    return Path.home() / "Library" / "Application Support" / "deals-api-data" / "usage"


def set_step(step: str | None) -> None:
    """The process's step label (`jobs` sets its command name) when ATLAS_USAGE_STEP is not set."""
    _ctx["step"] = step


def context() -> tuple[str, str]:
    """(job, step) of this process: ATLAS_USAGE_JOB (the morning and national scripts export it; else 'other') and
    ATLAS_USAGE_STEP (the morning script's step name), else the `jobs` command, else the program's name."""
    job = (os.environ.get("ATLAS_USAGE_JOB") or "").strip() or "other"
    step = (os.environ.get("ATLAS_USAGE_STEP") or "").strip() or _ctx["step"] or \
        Path(sys.argv[0] if sys.argv and sys.argv[0] else "python").stem
    return job, step


# ---------------------------------------------------------------------------------------------------------- reading
def rate_reading(info: dict | None) -> dict:
    """{util_pct, resets_at (epoch s), status} of the seven-day window from a rate_limit_event's rate_limit_info, or
    {} when it holds none. Pure."""
    if not isinstance(info, dict):
        return {}
    win = ((info.get("unifiedWindows") or {}).get("seven_day") or {}) if isinstance(info.get("unifiedWindows"), dict) \
        else {}
    util = win.get("utilization")
    if util is None and info.get("rateLimitType") == "seven_day":
        util = info.get("utilization")
    reset = win.get("resetsAt") or (info.get("resetsAt") if info.get("rateLimitType") == "seven_day" else None)
    out = {}
    if isinstance(util, (int, float)) and not isinstance(util, bool):
        out["util_pct"] = round(float(util) * 100, 2)
    if isinstance(reset, (int, float)) and not isinstance(reset, bool):
        out["resets_at"] = int(reset)
    if info.get("status") and (out or info.get("rateLimitType") == "seven_day"):
        out["status"] = str(info["status"])
    if info.get("status") == "rejected" and info.get("rateLimitType") == "seven_day" and "util_pct" not in out:
        out["util_pct"] = 100.0          # the limit itself answered
    return out


def parse_cli_stdout(stdout: str) -> tuple[dict, dict]:
    """(result object, rate_limit_info) from `claude -p` stdout: a stream-json transcript (one JSON object a line; the
    last `result` line and the last `rate_limit_event`), or a single `--output-format json` object (no reading).
    Raises ValueError when there is no result object. Pure."""
    s = (stdout or "").strip()
    try:
        one = json.loads(s)
        if isinstance(one, dict):
            return one, {}
    except ValueError:
        pass
    result, rate = None, {}
    for line in s.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result":
            result = d
        elif d.get("type") == "rate_limit_event" and isinstance(d.get("rate_limit_info"), dict):
            r = d["rate_limit_info"]
            if r.get("rateLimitType") == "seven_day" or "seven_day" in (r.get("unifiedWindows") or {}):
                rate = r
            elif not rate:
                rate = r
    if result is None:
        raise ValueError("no result line")
    return result, rate


# ---------------------------------------------------------------------------------------------------------- ledger
def _ledger_file(d: Path, when: datetime) -> Path:
    return d / f"ledger-{when:%Y-%m}.jsonl"


def record(meta: dict | None, model: str, web: bool = False, ok: bool = True, err: str | None = None,
           rate: dict | None = None, now: datetime | None = None, step: str | None = None) -> dict | None:
    """Append one call to the ledger. meta: the call's meta (backend, cost_usd, tokens, wall_s, model_ids). rate: a
    rate_reading(). Never raises (a ledger is never a condition of a call). Returns the line written, or None."""
    try:
        d = usage_dir()
        if d is None:
            return None
        now = now or datetime.now(timezone.utc)
        job, st = context()
        m = meta or {}
        line = {"ts": now.isoformat(timespec="seconds"), "job": job, "step": step or st, "model": model,
                "backend": m.get("backend") or "cli", "web": bool(web), "ok": bool(ok)}
        for k in ("model_ids", "in_tok", "cache_write_tok", "cache_read_tok", "out_tok", "cost_usd", "wall_s"):
            if m.get(k) is not None:
                line[k] = m[k]
        if err:
            line["err"] = str(err)[:160]
        if rate:
            line.update({k: rate[k] for k in ("util_pct", "resets_at", "status") if k in rate})
        d.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(line, separators=(",", ":")) + "\n").encode()
        with _lock:     # one write(2) of an O_APPEND file: whole lines across threads and processes
            fd = os.open(_ledger_file(d, now), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        return line
    except Exception:  # noqa: BLE001 - bookkeeping only
        return None


def _ts(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def read_ledger(since: datetime | None = None, until: datetime | None = None, d: Path | None = None) -> list[dict]:
    """Ledger lines with since <= ts < until, oldest first (each with '_t', its parsed time)."""
    d = d or usage_dir()
    if d is None or not d.exists():
        return []
    out = []
    for f in sorted(d.glob("ledger-*.jsonl")):
        if since is not None:       # a month file that ends before `since` is skipped
            try:
                y, mo = map(int, f.stem.split("-")[1:3])
                end = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=timezone.utc)
                if end <= since:
                    continue
            except (ValueError, IndexError):
                pass
        with open(f, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                t = _ts(r.get("ts"))
                if t is None or (since and t < since) or (until and t >= until):
                    continue
                r["_t"] = t
                out.append(r)
    out.sort(key=lambda r: r["_t"])
    return out


def latest_reading(rows: list[dict]) -> dict | None:
    """The newest ledger line with a utilization reading."""
    for r in reversed(rows):
        if r.get("util_pct") is not None:
            return r
    return None


# ---------------------------------------------------------------------------------------------------------- probe
PROBE_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


def probe(timeout: int = 90) -> dict:
    """One tiny Haiku call (about $0.0007 of the week) for a fresh reading; recorded in the ledger as step 'probe'.
    Returns its rate_reading() ({} when the CLI gave none). Refused in test mode like every model call."""
    from . import llm
    if llm.model_blocked():
        return {}
    cmd = llm._cli_cmd(PROBE_SCHEMA, "haiku", False)
    t0 = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="dealfinder-probe-") as cwd:
            p = subprocess.run(cmd, input="Answer ok=true.", capture_output=True, text=True, timeout=timeout,
                               cwd=cwd, env=llm._cli_env())
        out, info = parse_cli_stdout(p.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as e:
        record({"backend": "cli"}, "haiku", ok=False, err=f"probe: {e}", step="probe")
        return {}
    rate = rate_reading(info)
    meta = {"backend": "cli", "cost_usd": out.get("total_cost_usd"), "wall_s": round(time.monotonic() - t0, 3),
            **llm.usage_of(out)}
    record(meta, "haiku", ok=not out.get("is_error"), err=str(out.get("result"))[:160] if out.get("is_error") else None,
           rate=rate, step="probe")
    return rate


# ---------------------------------------------------------------------------------------------------------- meter
def _dt(epoch: int | float) -> datetime:
    return datetime.fromtimestamp(epoch, timezone.utc)


def _z(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def next_reset(now: datetime) -> datetime:
    """The weekly reset when no reading says: Saturday 09:00 America/Los_Angeles (ATLAS_USAGE_RESET 'DOW HH:MM',
    0 = Monday). From the limit messages: 'resets Dec 19 at 9am (America/Los_Angeles)', and resetsAt 2026-12-26 17:00Z."""
    from zoneinfo import ZoneInfo
    spec = (os.environ.get("ATLAS_USAGE_RESET") or "5 09:00").split()
    dow, (hh, mm) = int(spec[0]), map(int, spec[1].split(":"))
    la = now.astimezone(ZoneInfo("America/Los_Angeles"))
    cand = la.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=(dow - la.weekday()) % 7)
    if cand <= la:
        cand += timedelta(days=7)
    return cand.astimezone(timezone.utc)


def _job_of(r: dict) -> str:
    """The report's job: national (the loop, also when the morning runs it), morning, or the process's job label."""
    if r.get("step") in ("national",) or r.get("job") == "national":
        return "national"
    return r.get("job") or "other"


def windows(rows: list[dict]) -> list[list[dict]]:
    """The ledger cut into weekly windows: a new one begins where the reset time changes or the counter falls back
    (2026-12-22 18:17Z: from 97 to 0 with the same reset time, four days early). Pure."""
    out, high, reset = [[]], 0.0, None
    for r in rows:
        u, at = r.get("util_pct"), r.get("resets_at")
        if u is not None and at:
            if reset is not None and (at != reset or u <= high - K_MIN_PTS):
                out.append([])
                high = 0.0
            high, reset = max(high, u), at
        out[-1].append(r)
    return out


def k_bounds(rows: list[dict]) -> list[float]:
    """Upper bounds on K from spans between ledger readings: Delta(util) / pipeline cost in the span, for spans with
    at least K_MIN_USD of cost and K_MIN_PTS points, inside one weekly window. The readings are whole points, so only
    the first call at each new point is an end of a span. (2026-12-24) Every such span counts: the lowest are the ones
    in which nearly only the pipeline ran. Pure."""
    out = []
    for win in windows(rows):
        ends, c = [], 0.0
        for r in win:
            c += float(r.get("cost_usd") or 0) if r.get("step") != "probe" else 0.0
            if r.get("util_pct") is not None and r.get("resets_at") and (not ends or r["util_pct"] > ends[-1][0]):
                ends.append((float(r["util_pct"]), c))
        out += [(ub - ua) / (cb - ca) for i, (ua, ca) in enumerate(ends) for ub, cb in ends[i + 1:]
                if ub - ua >= K_MIN_PTS and cb - ca >= K_MIN_USD]
    return out


def k_estimate(rows: list[dict]) -> tuple[float, str]:
    """(K, how it was found)."""
    env = (os.environ.get("ATLAS_USAGE_PCT_PER_USD") or "").strip()
    if env:
        try:
            return float(env), "ATLAS_USAGE_PCT_PER_USD"
        except ValueError:
            pass
    b = k_bounds(rows)
    if b:
        return min(b), f"ledger: smallest of {len(b)} span bound(s) (upper bound)"
    return DEFAULT_K, "default calibration 2026-12-21 (upper bound, estimate)"


def meter(now: datetime | None = None, do_probe: bool = True, rows: list[dict] | None = None,
          week: bool = False) -> dict:
    """The week so far. used_pct is the CLI's own reading (real); the split is ledger cost x K (estimate).
    week=True: also the last 7 days' split by day."""
    now = now or datetime.now(timezone.utc)
    all_rows = rows if rows is not None else read_ledger(now - timedelta(days=15))
    reading = latest_reading(all_rows)
    if do_probe and (reading is None or (now - reading["_t"]).total_seconds() > PROBE_MAX_AGE_S):
        got = probe()
        if got.get("util_pct") is not None:
            reading = {**got, "_t": now, "ts": now.isoformat(timespec="seconds")}
            all_rows = all_rows + [dict(reading, step="probe", cost_usd=0.0)]
    if reading and reading.get("resets_at"):
        reset = _dt(reading["resets_at"])
        if reset <= now:               # the reading is from a past window
            reset = next_reset(now)
            reading = None
    else:
        reset = next_reset(now)
    start = reset - timedelta(seconds=WEEK_S)
    cut = windows(all_rows)
    if reading and len(cut) > 1:
        start = max(start, cut[-1][0]["_t"])       # (the counter fell back since: what was used before is not in it)
    win = [r for r in all_rows if start <= r["_t"] <= now]
    k, k_src = k_estimate(all_rows)
    by_job: dict[str, dict] = {}
    by_step: dict[str, dict] = {}
    local = {"calls": 0, "in_tok": 0, "out_tok": 0}
    for r in win:
        if r.get("step") == "probe":
            continue
        if r.get("backend") == "ollama":
            local["calls"] += 1
            local["in_tok"] += int(r.get("in_tok") or 0)
            local["out_tok"] += int(r.get("out_tok") or 0)
            continue
        c = float(r.get("cost_usd") or 0)
        for key, tab in ((_job_of(r), by_job), (f"{_job_of(r)}/{r.get('step')}", by_step)):
            t = tab.setdefault(key, {"calls": 0, "cost_usd": 0.0, "tokens": 0})
            t["calls"] += 1
            t["cost_usd"] += c
            t["tokens"] += sum(int(r.get(x) or 0) for x in ("in_tok", "cache_write_tok", "cache_read_tok", "out_tok"))
    used = float(reading["util_pct"]) if reading else None
    pipe_usd = sum(t["cost_usd"] for t in by_job.values())
    pipe_pct = pipe_usd * k
    scale = 1.0
    if used is not None and pipe_pct > used > 0:
        scale = used / pipe_pct           # K overstated for this window: the split is scaled to the real total
    for tab in (by_job, by_step):
        for t in tab.values():
            t["cost_usd"] = round(t["cost_usd"], 4)
            t["pct"] = round(t["cost_usd"] * k * scale, 2)
    pipe_pct = round(pipe_pct * scale, 2)
    elapsed_h = max((now - start).total_seconds() / 3600, 1e-6)
    left_h = max((reset - now).total_seconds() / 3600, 0.0)
    burn, burn_src = None, None
    reads = [r for r in win if r.get("util_pct") is not None]
    recent = [r for r in reads if (now - r["_t"]).total_seconds() <= 24 * 3600]
    before = ([r for r in reads if (now - r["_t"]).total_seconds() > 24 * 3600][-1:] or recent[:1] or [None])[0]      # the reading a day ago
    if len(recent) >= 2 and (recent[-1]["_t"] - recent[0]["_t"]).total_seconds() >= 3600:
        burn = (float(recent[-1]["util_pct"]) - float(recent[0]["util_pct"])) / \
            ((recent[-1]["_t"] - recent[0]["_t"]).total_seconds() / 3600)
        burn_src = "last 24 h of readings"
    elif used is not None:
        burn, burn_src = used / elapsed_h, "average since the reset"
    out = {"now": now.isoformat(timespec="seconds"), "used_pct": used,
           "used_source": "claude -p rate_limit_event (seven_day utilization)" if used is not None else "no reading",
           "reading_at": reading["ts"] if reading else None, "status": (reading or {}).get("status"),
           "window_start": _z(start), "resets_at": _z(reset),
           "hours_to_reset": round(left_h, 1),
           "day_pct": round(used - float(before["util_pct"]), 1) if used is not None and before else None,
           "pct_per_usd": round(k, 4), "pct_per_usd_source": k_src,
           "pipeline_usd": round(pipe_usd, 2), "pipeline_pct": pipe_pct,
           "interactive_other_pct": round(max(0.0, used - pipe_pct), 2) if used is not None else None,
           "by_job": dict(sorted(by_job.items(), key=lambda kv: -kv[1]["cost_usd"])),
           "by_step": dict(sorted(by_step.items(), key=lambda kv: -kv[1]["cost_usd"])),
           "local_calls": local,
           "burn_pct_per_h": round(burn, 3) if burn is not None else None, "burn_source": burn_src,
           "projected_pct": round(used + burn * left_h, 1) if burn is not None and used is not None else None}
    if burn and used is not None and burn > 0 and used < 100:
        hit = now + timedelta(hours=(100 - used) / burn)
        out["projected_limit_at"] = _z(hit) if hit < reset else None
    if week:
        days: dict[str, dict] = {}
        for r in all_rows:
            if r["_t"] < now - timedelta(days=7) or r.get("step") == "probe" or r.get("backend") == "ollama":
                continue
            d = days.setdefault(r["_t"].date().isoformat(), {})
            j = _job_of(r)
            d[j] = round(d.get(j, 0.0) + float(r.get("cost_usd") or 0) * k, 3)
        out["last_7_days_pct_by_day"] = dict(sorted(days.items()))
    return out


def top(m: dict, n: int = 3) -> list[dict]:
    """The n largest consumers: pipeline steps and interactive/other, by percent of the week."""
    items = [{"who": k, "pct": v["pct"]} for k, v in m.get("by_step", {}).items()]
    if m.get("interactive_other_pct") is not None:
        items.append({"who": "interactive/other", "pct": m["interactive_other_pct"]})
    return sorted(items, key=lambda x: -x["pct"])[:n]


def line(m: dict) -> str:
    """The one line for the morning log."""
    if m.get("used_pct") is None:
        return f"usage: no weekly reading (resets {m.get('resets_at')})"
    t = ", ".join(f"{x['who']} {x['pct']:.0f}%" for x in top(m))
    proj = m.get("projected_pct")
    return (f"usage: {m['used_pct']:.0f}% of the weekly limit used, projected {proj:.0f}% at reset "
            f"{m['resets_at']}" if proj is not None else f"usage: {m['used_pct']:.0f}% used") + f"; top: {t}"


def write_today(m: dict, d: Path | None = None) -> Path | None:
    """usage/today.json: weekly % used, projected % at reset and the top 3 consumers (atomic replace)."""
    d = d or usage_dir()
    if d is None:
        return None
    d.mkdir(parents=True, exist_ok=True)
    doc = {"at": m.get("now"), "used_pct": m.get("used_pct"), "projected_pct": m.get("projected_pct"),
           "resets_at": m.get("resets_at"), "top": top(m), "pipeline_pct": m.get("pipeline_pct"),
           "interactive_other_pct": m.get("interactive_other_pct"), "split_is_estimate": True,
           "pct_per_usd": m.get("pct_per_usd")}
    p = d / "today.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, p)
    return p


# ---------------------------------------------------------------------------------------------------------- estimate
def per_call_usd(step: str, rows: list[dict]) -> tuple[float, str, int]:
    """(mean cost of one Claude call of this step, where from, calls averaged) from the ledger, else the fallback."""
    cs = [float(r["cost_usd"]) for r in rows if r.get("step") == step and r.get("backend", "cli") != "ollama"
          and r.get("ok", True) and r.get("cost_usd")]
    if cs:
        return sum(cs) / len(cs), "ledger mean", len(cs)
    if step in FALLBACK_CALL_USD:
        return FALLBACK_CALL_USD[step], "fallback (measured 2026-12-21)", 0
    return 0.0, "no data", 0


def estimate(name: str, n: int, rows: list[dict] | None = None, k: float | None = None) -> dict:
    """Percent of the week n items of a named estimate (PRESETS) or n calls of a ledger step would take."""
    rows = rows if rows is not None else read_ledger(datetime.now(timezone.utc) - timedelta(days=62))
    step, per_item = PRESETS.get(name, (name, 1.0))
    usd, src, ncalls = per_call_usd(step, rows)
    if k is None:
        k, k_src = k_estimate(rows)
    else:
        k_src = "given"
    calls = n * per_item
    cost = calls * usd
    return {"estimate": name, "step": step, "n": n, "calls": round(calls), "usd_per_call": round(usd, 5),
            "usd_source": src, "calls_averaged": ncalls, "cost_usd": round(cost, 2), "pct_per_usd": round(k, 4),
            "pct_per_usd_source": k_src, "pct_of_week": round(cost * k, 1)}


# ---------------------------------------------------------------------------------------------------------- share
LAST_DAY_H, LAST_DAY_SHARE = 24.0, 95.0      # the share in the hours before the reset (ATLAS_NATIONAL_LAST_DAY_SHARE)
DAY_MAX_PCT = 30.0                           # ... not once this much of the week went in 24 h (the owner's rule for a day)


def share_setting(default: float = 60.0, name: str = "ATLAS_NATIONAL_WEEKLY_SHARE") -> float | None:
    """The setting `name` in percent (60, 60%, 0.6 all mean 60%); 0 / off: None. Unset: default."""
    v = os.environ.get(name)
    if v is None:
        return default
    v = v.strip().rstrip("%").lower()
    if v in ("", "0", "off", "none", "no"):
        return None
    try:
        x = float(v)
    except ValueError:
        return default
    return x * 100 if 0 < x <= 1 else x


def share_passed(share: float | None, m: dict | None = None) -> str | None:
    """The national loop's check before each batch: a reason once the week's total use (the real reading) is at or
    past `share` percent, else None. No reading: None (the usage-limit answer still stops the loop).
    (2026-12-26) In the last 24 hours before the reset the share is ATLAS_NATIONAL_LAST_DAY_SHARE (95), so the week does
    not end unused."""
    if share is None:
        return None
    m = m if m is not None else meter()
    used = m.get("used_pct")
    if used is None:
        return None
    name, left, day = "ATLAS_NATIONAL_WEEKLY_SHARE", m.get("hours_to_reset"), m.get("day_pct")
    last = share_setting(LAST_DAY_SHARE, "ATLAS_NATIONAL_LAST_DAY_SHARE")
    if left is not None and left <= LAST_DAY_H and day is not None and day < DAY_MAX_PCT and last and last > share:
        name, share = "ATLAS_NATIONAL_LAST_DAY_SHARE", last
    if used >= share:
        return f"weekly share: {used:.0f}% of the weekly limit used >= {name} {share:.0f}%"
    return None
