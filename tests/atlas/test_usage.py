"""(2026-12-21, docs/DECISIONS.md "Usage meter, weekly share and local fallback") dealfinder/usage.py and the parts of
dealfinder/llm.py, atlas/discover.py and atlas/national.py that use it: the CLI's stream-json reading, the call ledger,
the weekly meter and its split, run estimates, the national loop's weekly share, and the local fallback (Haiku
first-pass calls only, never the checkers, one local job at a time, rows marked local:<model>). No model, no network:
the CLI and Ollama are stubs, the ledger lives in a temp folder.

    .venv/bin/python tests/atlas/test_usage.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import contextlib
import fcntl
import json
import os
import subprocess as sp
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")
sys.path.insert(0, str(ROOT))

from dealfinder import llm, usage  # noqa: E402

KEYS = ("ATLAS_USAGE_DIR", "ATLAS_USAGE_JOB", "ATLAS_USAGE_STEP", "ATLAS_USAGE_PCT_PER_USD", "ATLAS_LOCAL_FALLBACK",
        "ATLAS_LOCAL_FALLBACK_MODEL", "ATLAS_LOCAL_FALLBACK_ALIASES", "ATLAS_LOCAL_WAIT_S", "ATLAS_LOCAL_FALLBACK_WALL_S",
        "ATLAS_NATIONAL_WEEKLY_SHARE", "ATLAS_LLM_BACKEND", "ATLAS_OLLAMA_MODEL", "ATLAS_CLI_STREAM")
T0 = datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc)
RESET = int(datetime(2026, 12, 26, 17, 0, tzinfo=timezone.utc).timestamp())


@contextlib.contextmanager
def env(**kw):
    saved = {k: os.environ.get(k) for k in KEYS}
    for k in KEYS:
        os.environ.pop(k, None)
    d = tempfile.mkdtemp(prefix="usage-test-")
    os.environ["ATLAS_USAGE_DIR"] = d
    os.environ.update({k: v for k, v in kw.items() if v is not None})
    try:
        yield Path(d)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def fresh_llm():
    """A clean process state: no latch, no pause, no local lock or spent budget; the test guard lifted."""
    saved_guard = llm._refuse_in_test_mode
    llm._refuse_in_test_mode = lambda: None
    llm.reset_usage_limit()
    llm.resume_claude()
    if llm._local["fd"] is not None:
        os.close(llm._local["fd"])
    llm._local.update(fd=None, busy_by=None, spent_s=0.0, off=None)
    llm._local_sem.update(sem=None, n=0)
    try:
        yield
    finally:
        llm._refuse_in_test_mode = saved_guard
        llm.reset_usage_limit()
        llm.resume_claude()
        if llm._local["fd"] is not None:
            os.close(llm._local["fd"])
        llm._local.update(fd=None, busy_by=None, spent_s=0.0, off=None)
        llm._local_sem.update(sem=None, n=0)


def stream(result: dict, util=0.51, status="allowed") -> str:
    lines = [{"type": "system", "subtype": "init"},
             {"type": "rate_limit_event", "rate_limit_info": {
                 "status": status, "resetsAt": RESET, "rateLimitType": "seven_day",
                 "unifiedWindows": {"seven_day": {"utilization": util, "resetsAt": RESET, "status": status}}}},
             {"type": "result", **result}]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


def row(t, cost=0.0, job="morning", step="refresh", util=None, backend="cli", **kw):
    r = {"_t": t, "ts": t.isoformat(), "job": job, "step": step, "cost_usd": cost, "backend": backend, "ok": True, **kw}
    if util is not None:
        r.update(util_pct=util, resets_at=RESET)
    return r


# ------------------------------------------------------------------------------------------------ reading
def test_stream_json_result_and_reading_are_parsed():
    out, info = usage.parse_cli_stdout(stream({"structured_output": {"ok": True}, "total_cost_usd": 0.01}))
    assert out["structured_output"] == {"ok": True}
    assert usage.rate_reading(info) == {"util_pct": 51.0, "resets_at": RESET, "status": "allowed"}
    one, info = usage.parse_cli_stdout(json.dumps({"structured_output": {"a": 1}}))   # the plain json result
    assert one == {"structured_output": {"a": 1}} and info == {}
    try:
        usage.parse_cli_stdout('{"type": "system"}\n{"type": "assistant"}\n')
    except ValueError:
        pass
    else:
        raise AssertionError("no result line is an error")
    # the limit itself: rejected with no utilization reads as 100%
    assert usage.rate_reading({"status": "rejected", "rateLimitType": "seven_day", "resetsAt": RESET})["util_pct"] == 100.0
    assert usage.rate_reading(None) == {} and usage.rate_reading({"status": "allowed"}) == {}


def test_a_model_call_takes_text_only():
    """What the CLI would be started with: no "@path" it could expand, and both of its own switches against it."""
    got = {}

    def run(cmd, **kw):
        got.update(kw, cmd=cmd)
        return sp.CompletedProcess(cmd, 0, stdout=stream({"structured_output": {"ok": True}}, 0.1), stderr="")

    paths = ("@" + "a/" * 400 + "../" * 402 + "x", "@/tmp/x.txt", "@~/x.txt", "@../../x", "@./x", "@a/../../x", '@"/tmp/a b.txt"', '@"a/../../x"', "@'/tmp/x'", "@FILE:///x")
    plain = "tacos @$5, 2 @ $9, @5pm, @tacoshop, hi@tacos.example, https://x.example/@tacos/video, @tacos/menu, 1/2 off @ 4... ok"
    with env(), fresh_llm():
        real, llm.subprocess.run = llm.subprocess.run, run
        try:
            for web in (False, True):
                got.clear()
                llm._cli("\n".join(paths) + "\n" + plain, {"type": "object"}, "haiku", web, 5)
                assert "--restricted" in got["cmd"] and got["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"
                *sent, last = got["input"].split("\n")
                assert sent == ["@ " + p[1:] for p in paths] and last == plain, got["input"]
        finally:
            llm.subprocess.run = real


def test_text_only_takes_long_pages_in_one_pass():
    for unit in ("@", "a", "@a", "@a/", "../", "@a ", "@/x ", "@a/../"):
        t0 = time.monotonic()
        llm.text_only(unit * (800_000 // len(unit)))
        assert time.monotonic() - t0 < 5, unit          # about 0.1 s; a pattern that looks back over the page takes minutes


def test_the_cli_runs_stream_json_and_each_call_is_a_ledger_line():
    with env(ATLAS_USAGE_JOB="national", ATLAS_USAGE_STEP="national") as d, fresh_llm():
        cmd = llm._cli_cmd({"type": "object"}, "haiku", False)
        i = cmd.index("--output-format")
        assert cmd[i + 1] == "stream-json" and "--verbose" in cmd
        os.environ["ATLAS_CLI_STREAM"] = "0"
        cmd = llm._cli_cmd({"type": "object"}, "haiku", False)
        assert cmd[cmd.index("--output-format") + 1] == "json" and "--verbose" not in cmd
        os.environ.pop("ATLAS_CLI_STREAM")
        res = {"structured_output": {"ok": True}, "total_cost_usd": 0.02, "usage": {"input_tokens": 3,
               "output_tokens": 40}, "modelUsage": {"claude-haiku-5-5": {}}}
        real = llm.subprocess.run
        llm.subprocess.run = lambda cmd, **kw: sp.CompletedProcess(cmd, 0, stdout=stream(res, 0.42), stderr="")
        try:
            meta = {}
            assert llm._cli("p", {"type": "object"}, "haiku", False, 5, meta) == {"ok": True}
            assert meta["weekly"]["util_pct"] == 42.0 and meta["cost_usd"] == 0.02
            llm._cli("p", {"type": "object"}, "haiku", False, 5)       # no meta given: still recorded
        finally:
            llm.subprocess.run = real
        rows = usage.read_ledger(d=d)
        assert len(rows) == 2, rows
        r = rows[0]
        assert r["job"] == "national" and r["step"] == "national" and r["model"] == "haiku" and r["cost_usd"] == 0.02
        assert r["util_pct"] == 42.0 and r["resets_at"] == RESET and r["out_tok"] == 40 and r["ok"] is True


def test_the_usage_limit_in_a_stream_is_still_the_usage_limit():
    with env(), fresh_llm():
        res = {"is_error": True, "subtype": "success", "result": "You've hit your weekly limit · resets 9am "
                                                                  "(America/Los_Angeles)"}
        real = llm.subprocess.run
        llm.subprocess.run = lambda cmd, **kw: sp.CompletedProcess(cmd, 1, stdout=stream(res, 1.0, "rejected"),
                                                                    stderr="")
        try:
            llm.run("p", {"type": "object"}, model="sonnet")
        except llm.LLMError as e:
            assert str(e).startswith("usage_limit"), e
        else:
            raise AssertionError("raised")
        finally:
            llm.subprocess.run = real
        assert llm.usage_limited()


def test_no_ledger_is_written_in_test_mode_without_a_folder():
    saved = os.environ.pop("ATLAS_USAGE_DIR", None)
    try:
        assert usage.usage_dir() is None and usage.record({}, "haiku") is None
    finally:
        if saved is not None:
            os.environ["ATLAS_USAGE_DIR"] = saved


# ------------------------------------------------------------------------------------------------ meter
def test_meter_real_total_split_remainder_and_projection():
    rows = [row(T0 - timedelta(hours=20), 0, step="probe", util=30.0),
            row(T0 - timedelta(hours=10), 100.0, step="refresh"),
            row(T0 - timedelta(hours=9), 50.0, job="national", step="national"),
            row(T0 - timedelta(hours=8), 20.0, step="row-check"),
            row(T0 - timedelta(hours=7), 0.0, job="national", step="national", backend="ollama", in_tok=5000),
            row(T0 - timedelta(hours=1), 0.0, step="probe", util=40.0)]
    with env(ATLAS_USAGE_PCT_PER_USD="0.05"):
        m = usage.meter(now=T0, do_probe=False, rows=rows)
    assert m["used_pct"] == 40.0 and m["resets_at"] == "2026-12-26T17:00Z" and m["window_start"] == "2026-12-19T17:00Z"
    assert m["by_job"]["morning"]["pct"] == 6.0 and m["by_job"]["national"]["pct"] == 2.5, m["by_job"]
    assert m["by_step"]["morning/refresh"]["calls"] == 1 and "morning/probe" not in m["by_step"]
    assert m["pipeline_pct"] == 8.5 and m["interactive_other_pct"] == 31.5
    assert m["local_calls"]["calls"] == 1                   # a local call uses none of the week
    assert m["burn_source"] == "last 24 h of readings" and abs(m["burn_pct_per_h"] - 10 / 19) < 1e-3
    assert m["projected_pct"] == round(40 + 10 / 19 * 121, 1)
    top = usage.top(m)
    assert top[0] == {"who": "interactive/other", "pct": 31.5} and top[1]["who"] == "morning/refresh"
    assert "40% of the weekly limit used" in usage.line(m)


def test_an_overstated_k_is_scaled_to_the_real_total():
    rows = [row(T0 - timedelta(hours=5), 1000.0), row(T0 - timedelta(hours=1), 0, step="probe", util=20.0)]
    with env(ATLAS_USAGE_PCT_PER_USD="0.1"):
        m = usage.meter(now=T0, do_probe=False, rows=rows)
    assert m["pipeline_pct"] == 20.0 and m["interactive_other_pct"] == 0.0


def test_k_is_the_smallest_span_bound_and_needs_enough_cost():
    rows = [row(T0 - timedelta(hours=30), 0, util=10.0), row(T0 - timedelta(hours=29), 200.0),
            row(T0 - timedelta(hours=28), 0, util=30.0)]       # 20 points over $200: K <= 0.1
    with env():
        assert usage.k_bounds(rows) == [0.1]
        k, src = usage.k_estimate(rows)
        assert k == 0.1 and src.startswith("ledger")
        assert usage.k_estimate(rows[:2])[0] == usage.DEFAULT_K            # no span: the calibration
        small = [row(T0 - timedelta(hours=3), 0, util=10.0), row(T0 - timedelta(hours=2), 2.0),
                 row(T0 - timedelta(hours=1), 0, util=30.0)]
        assert usage.k_bounds(small) == []                                # $2 is too little to bound K
        os.environ["ATLAS_USAGE_PCT_PER_USD"] = "0.07"
        assert usage.k_estimate(rows) == (0.07, "ATLAS_USAGE_PCT_PER_USD")


def test_an_early_reset_starts_a_new_week_for_the_split():
    """(2026-12-22) The counter fell from 97 to 0 with the same reset time. Cost before it is not in the new reading,
    and no span runs across it. A span of the pipeline alone sets K, however much chats used later."""
    h = lambda n: T0 - timedelta(hours=n)                                   # noqa: E731
    rows = [row(h(60), 900.0, util=50.0), row(h(50), 1000.0, util=97.0), row(h(40), 0, util=0.0),
            row(h(30), 100.0, util=4.0), row(h(20), 0, util=40.0)]          # 4 points over $100, then 36 of chats
    with env():
        assert usage.k_estimate(rows)[0] == 0.04
        m = usage.meter(now=T0, do_probe=False, rows=rows)
    assert m["pipeline_usd"] == 100.0 and m["pipeline_pct"] == 4.0 and m["interactive_other_pct"] == 36.0, m
    assert m["window_start"] == usage._z(h(40))


def test_no_reading_and_a_stale_window():
    with env():
        m = usage.meter(now=T0, do_probe=False, rows=[row(T0 - timedelta(hours=2), 5.0)])
        assert m["used_pct"] is None and m["projected_pct"] is None and m["interactive_other_pct"] is None
        assert m["resets_at"] == "2026-12-26T17:00Z"         # Saturday 9am Los Angeles
        old = [dict(row(T0 - timedelta(days=9), 0, util=99.0), resets_at=RESET - 7 * 86400)]
        assert usage.meter(now=T0, do_probe=False, rows=old)["used_pct"] is None    # last week's reading


def test_next_reset_is_saturday_9am_pacific():
    assert usage.next_reset(T0) == datetime(2026, 12, 26, 17, 0, tzinfo=timezone.utc)
    assert usage.next_reset(datetime(2026, 12, 26, 17, 0, tzinfo=timezone.utc)) == \
        datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc)
    assert usage.next_reset(datetime(2026, 7, 1, tzinfo=timezone.utc)).hour == 16    # summer time


def test_today_json():
    with env() as d:
        m = {"now": "x", "used_pct": 51.0, "projected_pct": 90.0, "resets_at": "r", "by_step": {
            "morning/adjudicate": {"pct": 20.0}, "national/national": {"pct": 5.0}, "morning/refresh": {"pct": 4.0},
            "morning/tiers": {"pct": 0.0}}, "interactive_other_pct": 22.0}
        p = usage.write_today(m)
        doc = json.loads(p.read_text())
        assert p == d / "today.json" and doc["used_pct"] == 51.0 and doc["projected_pct"] == 90.0
        assert [x["who"] for x in doc["top"]] == ["interactive/other", "morning/adjudicate", "national/national"]


# ------------------------------------------------------------------------------------------------ estimate
def test_estimate_from_the_ledger_mean_or_the_fallback():
    rows = [row(T0, 0.02, step="row-check"), row(T0, 0.04, step="row-check"),
            row(T0, 0.0, step="row-check", backend="ollama")]
    with env():
        e = usage.estimate("row-check-recheck", 1000, rows=rows, k=0.1)
        assert e["calls"] == 1000 and e["usd_per_call"] == 0.03 and e["usd_source"] == "ledger mean"
        assert e["cost_usd"] == 30.0 and e["pct_of_week"] == 3.0
        e = usage.estimate("adjudicate", 100, rows=[], k=0.1)                 # 2 calls a row, fallback cost
        assert e["calls"] == 200 and e["usd_source"].startswith("fallback")
        assert usage.estimate("whatever-step", 10, rows=[], k=0.1)["pct_of_week"] == 0.0


# ------------------------------------------------------------------------------------------------ share
def test_share_setting_and_check():
    with env():
        assert usage.share_setting() == 60.0
        for v, want in (("60", 60.0), ("60%", 60.0), ("0.6", 60.0), ("off", None), ("0", None), ("bad", 60.0)):
            os.environ["ATLAS_NATIONAL_WEEKLY_SHARE"] = v
            assert usage.share_setting() == want, (v, usage.share_setting())
    assert usage.share_passed(60.0, {"used_pct": 59.0}) is None
    assert "61% of the weekly limit used" in usage.share_passed(60.0, {"used_pct": 61.0})
    assert usage.share_passed(60.0, {"used_pct": None}) is None and usage.share_passed(None, {"used_pct": 99}) is None


def test_the_last_day_before_the_reset_has_its_own_share():
    def at(left_h, *used):          # readings (hours before now, percent)
        now = datetime.fromtimestamp(RESET, timezone.utc) - timedelta(hours=left_h)
        return usage.meter(now=now, do_probe=False, rows=[row(now - timedelta(hours=h), 0, util=u) for h, u in used])
    with env():
        passed = lambda m, share=80.0: usage.share_passed(share, m)
        assert at(20, (25, 70.0), (1, 85.0))["day_pct"] == 15.0
        assert not passed(at(20, (25, 70.0), (1, 85.0))), "the last day: up to 95%"
        assert "85% of" in passed(at(25, (25, 70.0), (1, 85.0))), "a day earlier 80% holds"
        assert "LAST_DAY_SHARE 95%" in passed(at(20, (25, 70.0), (1, 95.0)))
        assert "WEEKLY_SHARE 80%" in passed(at(20, (25, 54.0), (1, 84.0))), "30% of the week went in this day"
        assert not passed(at(20, (25, 70.0), (1, 98.0)), 100.0), "never lower than the week's own share"
        assert "80%" in passed({"used_pct": 85.0}), "a reading that names no reset"
        os.environ["ATLAS_NATIONAL_LAST_DAY_SHARE"] = "off"
        assert passed(at(20, (25, 70.0), (1, 85.0)))


def test_national_stops_or_pauses_at_its_share():
    from dealfinder.atlas import national
    logs = []
    with env(ATLAS_NATIONAL_WEEKLY_SHARE="60"), fresh_llm():
        out = {}
        assert national.weekly_share_stop(out, logs.append, meter=lambda: {"used_pct": 30.0}) is False
        assert "stopped" not in out
        assert national.weekly_share_stop(out, logs.append, meter=lambda: {"used_pct": 65.0}) is True
        assert out["stopped"] == "weekly_share" and not llm.claude_paused()
        os.environ["ATLAS_LOCAL_FALLBACK"] = "1"         # with the fallback: go on, Claude paused
        out = {}
        assert national.weekly_share_stop(out, logs.append, meter=lambda: {"used_pct": 65.0}) is False
        assert llm.claude_paused() and "local fallback on" in out["weekly_share"]
        assert national.weekly_share_stop({}, logs.append, meter=lambda: {"used_pct": 2.0}) is False
        assert not llm.claude_paused()                   # the reset: Claude again

        def broken():
            raise RuntimeError("no meter")
        assert national.weekly_share_stop({}, logs.append, meter=broken) is False


# ------------------------------------------------------------------------------------------------ local fallback
def ollama_ok(calls):
    def post(url, body, timeout):
        calls.append(body["model"])
        return {"model": body["model"], "message": {"content": '{"deals": []}'}, "done_reason": "stop",
                "prompt_eval_count": 10, "eval_count": 5, "eval_duration": 1_000_000_000}
    return post


@contextlib.contextmanager
def stub_ollama(calls):
    real = llm._ollama_post
    llm._ollama_post = ollama_ok(calls)
    try:
        yield
    finally:
        llm._ollama_post = real


@contextlib.contextmanager
def no_cli(seen):
    real = llm._run_once

    def fake(*a, **k):
        seen.append(a[2])
        raise RuntimeError("You've hit your weekly limit · resets 9am (America/Los_Angeles)")
    llm._run_once = fake
    try:
        yield
    finally:
        llm._run_once = real


def test_fallback_off_by_default_and_only_for_opted_in_haiku():
    calls, seen = [], []
    with env(), fresh_llm(), stub_ollama(calls), no_cli(seen):
        llm.pause_claude("weekly share passed")
        for kw in ({"model": "haiku", "local_ok": True},):          # fallback off: refused, no call made
            try:
                llm.run("p", {"type": "object"}, **kw)
            except llm.LLMError as e:
                assert str(e).startswith("usage_limit")
        os.environ["ATLAS_LOCAL_FALLBACK"] = "1"
        meta = {}
        assert llm.run("p", {"type": "object"}, model="haiku", local_ok=True, meta=meta) == {"deals": []}
        assert calls == [llm.LOCAL_FALLBACK_MODEL] and llm.answered_locally(meta) == f"local:{llm.LOCAL_FALLBACK_MODEL}"
        for kw in ({"model": "sonnet", "local_ok": True}, {"model": "opus", "local_ok": True},
                   {"model": "haiku"}, {"model": "haiku", "local_ok": True, "web": True}):
            try:
                llm.run("p", {"type": "object"}, **kw)
            except llm.LLMError as e:
                assert str(e).startswith("usage_limit"), (kw, e)    # the checkers wait: no verdict
            else:
                raise AssertionError(f"{kw} must not go local")
        assert len(calls) == 1 and seen == []                       # and no Claude call was made while paused
        rows = usage.read_ledger()
        assert rows[-1]["backend"] == "ollama" and rows[-1]["model"].startswith("local:")


def test_the_real_limit_answering_sends_the_same_call_local():
    calls, seen = [], []
    with env(ATLAS_LOCAL_FALLBACK="1", ATLAS_LOCAL_FALLBACK_MODEL="m9"), fresh_llm(), stub_ollama(calls), no_cli(seen):
        assert llm.run("p", {"type": "object"}, model="haiku", local_ok=True) == {"deals": []}
        assert seen == ["haiku"] and calls == ["m9"] and llm.usage_limited()
        assert llm.usage_latched() is None          # the screens go on: the local model takes their reads
        try:
            llm.run("p", {"type": "object"}, model="sonnet")
        except llm.LLMError as e:
            assert "no call made" in str(e)
        assert seen == ["haiku"]


def test_one_local_job_at_a_time():
    calls = []
    with env(ATLAS_LOCAL_FALLBACK="1") as d, fresh_llm(), stub_ollama(calls):
        llm.pause_claude("share")
        other = os.open(d / "local-model.lock", os.O_RDWR | os.O_CREAT)   # another process holds the local model
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.pwrite(other, b"pid 999 national run", 0)
        try:
            assert not llm.local_fallback_ready() and llm.usage_latched() == "share"   # so the screens stop
            try:
                llm.run("p", {"type": "object"}, model="haiku", local_ok=True)
            except llm.LLMError as e:
                assert "local model busy" in str(e) and "pid 999" in str(e) and str(e).startswith("usage_limit")
            else:
                raise AssertionError("a second local job")
            assert calls == []
        finally:
            os.close(other)
        assert llm.run("p", {"type": "object"}, model="haiku", local_ok=True) == {"deals": []}
        assert llm._local["fd"] is not None and llm._local_sem["n"] == 1


def test_threads_of_one_process_do_not_refuse_each_other_the_local_model():
    # (2026-12-21) four areas asked at once: flock refused one, and the national run ended with nothing read
    from concurrent.futures import ThreadPoolExecutor
    with env(ATLAS_LOCAL_FALLBACK="1"), fresh_llm(), stub_ollama([]):
        llm.pause_claude("share")
        with ThreadPoolExecutor(8) as ex:
            got = list(ex.map(lambda _: llm.usage_latched(), range(4000)))
        assert got == [None] * 4000, f"{sum(1 for x in got if x)} refused"


def test_the_local_budget_turns_the_fallback_off():
    calls = []
    with env(ATLAS_LOCAL_FALLBACK="1", ATLAS_LOCAL_FALLBACK_WALL_S="0.000001"), fresh_llm(), stub_ollama(calls):
        llm.pause_claude("share")
        llm.run("p", {"type": "object"}, model="haiku", local_ok=True)
        assert llm._local["off"] and not llm.fallback_routes("haiku", False, True)
        try:
            llm.run("p", {"type": "object"}, model="haiku", local_ok=True)
        except llm.LLMError as e:
            assert str(e).startswith("usage_limit")
        assert len(calls) == 1


def test_rows_read_locally_carry_the_marker():
    from dealfinder.atlas import discover, writer
    assert discover.extractor_for(None) == discover.EXTRACTOR_ID
    x = discover.extractor_for("local:qwen3.8:27b-q4_K_M")
    assert x == discover.EXTRACTOR_BASE + ":local:qwen3.8:27b-q4_K_M" and writer.LOCAL_MARK in x
    assert writer.LOCAL_MARK not in discover.EXTRACTOR_ID


def test_rows_read_locally_in_extract_rows():
    """discover._extract_rows: a call the local model answered gives rows with the local extractor id."""
    from dealfinder.atlas import discover
    real = llm.extract

    def fake(prompt, schema, **kw):
        assert kw.get("local_ok") is True
        kw["meta"].update(backend="ollama", local_model="m1", model_ids=["m1"], cost_usd=0.0)
        return {"deals": [{"title": "$5 tacos", "evidence": [{"url": "https://a.example/hh", "quote": "$5 tacos"}]}],
                "no_deal_pages": []}
    llm.extract = fake
    os.environ["ATLAS_LOCAL_FALLBACK"] = "1"
    try:
        snips = [{"url": "https://a.example/hh", "text": "$5 tacos", "venue": {"venue_id": "v1", "name": "A",
                                                                              "website": "https://a.example"}}]
        rows, meta = discover._extract_rows(snips, "here", datetime(2026, 12, 21), "k")
    finally:
        llm.extract = real
        os.environ.pop("ATLAS_LOCAL_FALLBACK", None)
    assert rows and rows[0]["_extractor"].endswith(":local:m1") and rows[0]["_by"] == "local:m1", rows
    assert meta.get("local") == 1


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
