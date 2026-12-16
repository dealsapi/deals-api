"""(2026-12-06, board #208/#209; docs/DECISIONS.md "A model failure is never a verdict") The subscription's usage limit
stops a run at once, and a failed model read is never written as a verdict.

On 2026-12-04 the weekly limit failed every model call from ~17:48 local; the onboarding queue kept going for 7 hours
(~3,700 failed calls) and wrote 'no_offer_stored' for ~3,100 sites the model never read. Here: dealfinder.llm
remembers the limit and refuses further calls in the same process without spawning `claude -p`; `jobs` exits 3 with a
message when the limit answered during the command; the page extraction reports a missing answer as a failure.
No network, no model (every model path is a stub; tests/atlas/_nomodel.py first), no DB.

    .venv/bin/python tests/atlas/test_usage_limit.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import contextlib
import io
import os
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")
sys.path.insert(0, str(ROOT))

from dealfinder import llm  # noqa: E402

WEEKLY = "success: You've hit your weekly limit · resets 9am (America/Los_Angeles)"


def _raise(e):
    def f():
        raise e
    return f


@contextlib.contextmanager
def model_reachable(record):
    """llm.run with the test-mode refusal lifted and the CLI replaced by a recorder: nothing is spawned."""
    saved = (llm._refuse_in_test_mode, llm._run_once)
    llm._refuse_in_test_mode = lambda: None
    llm._run_once = lambda *a, **k: record.append(a) or {"ok": True}
    try:
        yield
    finally:
        llm._refuse_in_test_mode, llm._run_once = saved
        llm.reset_usage_limit()


def test_the_usage_limit_is_remembered_and_no_later_call_is_made():
    calls: list = []
    with model_reachable(calls):
        assert llm.run("p", {"type": "object"}) == {"ok": True} and len(calls) == 1
        try:
            llm._call_with_backoff(_raise(llm.LLMError(WEEKLY)), sleep=lambda s: None)
        except llm.LLMError as e:
            assert str(e).startswith("usage_limit"), e
        else:
            raise AssertionError("the usage limit is raised")
        assert "weekly limit" in (llm.usage_limited() or "")
        for _ in range(3):
            try:
                llm.extract("p", {"type": "object"})
            except llm.LLMError as e:
                assert str(e).startswith("usage_limit") and "no call made" in str(e), e
            else:
                raise AssertionError("a call after the usage limit")
        assert len(calls) == 1, "no `claude -p` child after the limit answered"
        out = llm.agent("p", {"type": "object"}, meta=(m := {}))
        assert out is None and m["error"].startswith("usage_limit") and len(calls) == 1
        # the latch ends after USAGE_LATCH_S (a long-lived process asks again after the reset); the record stays
        saved = llm.USAGE_LATCH_S
        llm.USAGE_LATCH_S = 0.0
        try:
            assert llm.run("p", {"type": "object"}) == {"ok": True} and len(calls) == 2
            assert llm.usage_limited(), "the command still ends as stopped by the limit"
        finally:
            llm.USAGE_LATCH_S = saved
    assert llm.usage_limited() is None


def test_a_rate_limit_or_a_page_that_says_limit_does_not_latch():
    calls: list = []
    with model_reachable(calls):
        n = [0]

        def flaky():
            n[0] += 1
            if n[0] < 2:
                raise llm.LLMError("error_during_execution: API Error: 429 rate_limit_error")
            return {"ok": True}
        saved = llm.BACKOFF_S
        llm.BACKOFF_S = 0.0
        try:
            assert llm._call_with_backoff(flaky, sleep=lambda s: None) == {"ok": True}
        finally:
            llm.BACKOFF_S = saved
            llm._pause["until"] = 0.0
        try:       # the model's own words (an off-schema answer quoting a page) are never the limit
            llm._call_with_backoff(_raise(llm.AnswerError("success: weekly limit reached, resets 9am")),
                                   sleep=lambda s: None)
        except llm.AnswerError:
            pass
        assert llm.usage_limited() is None
        assert llm.run("p", {"type": "object"}) == {"ok": True}


def test_jobs_exit_3_with_a_message_when_the_limit_answered():
    from dealfinder.atlas import jobs
    a = types.SimpleNamespace(cmd="onboard")
    assert jobs._usage_exit(a, 0) == 0 and jobs._usage_exit(a, 1) == 1
    llm._note_usage(WEEKLY)
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert jobs._usage_exit(a, 0) == 3
            assert jobs._usage_exit(a, None) == 3
            assert jobs._usage_exit(a, 2) == 2, "an error code of its own is kept"
        assert "STOPPED" in err.getvalue() and "usage limit" in err.getvalue() and "weekly limit" in err.getvalue()
    finally:
        llm.reset_usage_limit()


def test_the_page_extraction_reports_every_kind_of_failed_read():
    """discover._extract_rows (the screen's, the refresh's and catch-up's extraction): the usage limit, a timeout, a
    malformed answer and no answer at all each come back as meta['error'] with no rows (never as 'no deal'), and
    the error string trips modelpool.Guard at once for the usage limit."""
    from dealfinder.atlas import discover, modelpool
    now = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    sn = {"venue": {"venue_id": "node/1", "name": "Tap", "addr": "1 Main St", "website": "https://tap.example/"},
          "venue_id": "node/1", "url": "https://tap.example/", "text": "Happy hour Mon-Fri 4-6pm $5 drafts"}
    real = llm.extract
    cases = [(_raise(llm.LLMError("usage_limit: " + WEEKLY)), "usage_limit"),
             (_raise(llm.LLMError("timeout")), "timeout"),
             (_raise(llm.AnswerError("success: here are the deals")), "AnswerError"),
             (lambda: None, "no answer")]
    try:
        for fn, want in cases:
            llm.extract = lambda *a, _fn=fn, **k: _fn()
            rows, meta = discover._extract_rows([dict(sn)], "San Diego, CA", now, "test")
            assert rows == [] and want in (meta.get("error") or ""), (want, meta)
    finally:
        llm.extract = real
    g = modelpool.Guard(limit=8)
    g.fail("LLMError: usage_limit: " + WEEKLY)
    assert g.stopped and "usage limit" in g.stopped, "the usage limit stops a guarded job at the first failure"


def test_only_a_limit_is_free_and_a_failed_second_call_marks_only_its_pages():
    """(review of the fix) A usage or rate limit is retried without counting towards 'failed'; a timeout or a
    malformed answer counts (a page that always times out ends after two). When the first call answers and only the
    second one (the pages it skipped) fails, only those pages are unread."""
    from dealfinder.atlas import discover, screen
    assert screen.limit_error("LLMError: usage_limit: " + WEEKLY)
    assert screen.limit_error("LLMError: error_during_execution: API Error: 429 rate_limit_error")
    assert not screen.limit_error("LLMError: timeout") and not screen.limit_error(None)
    assert not screen.limit_error("AnswerError: success: we hit a rate limit of 2 drinks"), "the model's own words"
    now = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)

    def sn(i):
        return {"venue": {"venue_id": f"node/{i}", "name": f"Tap {i}", "addr": "1 Main St",
                          "website": f"https://t{i}.example/"},
                "venue_id": f"node/{i}", "url": f"https://t{i}.example/", "text": "Happy hour Mon-Fri 4-6pm $5 drafts"}
    n = [0]

    def ext(*a, **k):
        n[0] += 1
        if n[0] == 1:
            return {"deals": [], "no_deal_pages": [{"url": "https://t1.example/"}]}
        raise llm.LLMError("timeout")
    real = llm.extract
    llm.extract = ext
    try:
        rows, meta = discover._extract_rows([sn(1), sn(2)], "San Diego, CA", now, "test")
    finally:
        llm.extract = real
    assert "timeout" in meta["error"] and meta["error_urls"] == ["https://t2.example/"], meta


def test_the_repair_job_puts_back_only_the_unread_verdicts_and_undoes():
    """`jobs unread-verdicts` (atlas/unread_verdicts.py): in the window, a 'no_offer_stored' row with no stated count
    (the model never answered) is deleted, logged, and its 'complete' area set 'partial'; a row the model answered
    (a stated count), a row outside the window and other verdicts stay. --undo restores the row exactly, except for a
    site read again since."""
    import tempfile
    from dealfinder.atlas import store, unread_verdicts as uv, venues, watch
    tmp = Path(tempfile.mkdtemp(prefix="atlas_unread_"))
    saved_db = store.DB
    store.DB = tmp / "atlas.db"
    try:
        con = store.connect()
        lat, lon = 47.61, -122.33
        con.execute("INSERT INTO onboarded_area (area_key, name, tiles, status, last_run_at) VALUES (?,?,?,?,?)",
                    ("seattle", "Seattle, WA", f'["{venues.tile_of(lat, lon)}"]', "complete", uv.SINCE))

        def add(i, at, err="no_offer_stored", stated=None):
            vid, url = f"node/{i}", f"https://s{i}.example/"
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) "
                        "VALUES (?,?,?,'bar',?,?,?,?,'osm')", (vid, f"s{i}", f"s{i}", lat, lon,
                                                               store.cell_of(lat, lon), url))
            watch.save(con, url, "venue", vid, "screened_none",
                       {"checked_at": at, "status": 200, "page_hash": f"h{i}", "chars": 900, "norm_v": watch.NORM_V,
                        "error": err, "offers_stated": stated}, None)
            return url
        unread = [add(1, "2026-12-05T02:10:00+00:00"), add(2, "2026-12-05T08:40:00+00:00")]
        answered = add(3, "2026-12-05T01:40:00+00:00", stated=2)
        before = add(4, "2026-12-04T22:00:00+00:00")
        other = add(5, "2026-12-05T03:00:00+00:00", err="no_offers")
        con.commit()
        p = uv.plan(con)
        assert p["to_reset"] == 2 and sorted(p["urls"]) == unread and p["left_alone_model_answered"] == 1, p
        assert p["areas_complete_to_partial"] == ["Seattle, WA"], p
        rows0 = {u: dict(con.execute("SELECT * FROM page_watch WHERE url=?", (u,)).fetchone()) for u in unread}
        log = str(tmp / "u.jsonl")
        out = uv.apply(con, log)
        assert out == {"deleted": 2, "areas_set_partial": 1, "log": log}, out
        left = {r[0] for r in con.execute("SELECT url FROM page_watch")}
        assert left == {answered, before, other}, left
        assert con.execute("SELECT status FROM onboarded_area").fetchone()[0] == "partial"
        try:
            uv.apply(con, log)
        except FileExistsError:
            pass
        else:
            raise AssertionError("a second --apply never writes over the first one's log")
        # one site is read again before the undo: it keeps its new verdict
        watch.save(con, unread[1], "venue", "node/2", "new", {"checked_at": store.now_iso(), "status": 200,
                                                              "page_hash": "x", "norm_v": watch.NORM_V}, None)
        con.commit()
        u = uv.undo(con, log)
        assert u == {"restored": 1, "read_again_since": 1, "areas_restored": 1, "areas_changed_since": 0}, u
        assert dict(con.execute("SELECT * FROM page_watch WHERE url=?", (unread[0],)).fetchone()) == rows0[unread[0]]
        assert con.execute("SELECT outcome FROM page_watch WHERE url=?", (unread[1],)).fetchone()[0] == "new"
        assert con.execute("SELECT status FROM onboarded_area").fetchone()[0] == "complete"
    finally:
        store.DB = saved_db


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
