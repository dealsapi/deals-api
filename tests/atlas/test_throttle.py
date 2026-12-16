"""Offline tests for "A throttle is not a refusal" (2026-12-06, docs/DECISIONS.md; board #290 / #301): an HTTP 429, or a
503 with Retry-After, on a page or its robots.txt rests the host for the time asked (livefetch.throttle), never climbs
the refusal ladder and never puts a site out of the pool; real refusals (403, robots.txt rules, challenge pages) are
unchanged. And `jobs throttle-refusals`, the store-only repair of refusals recorded from a 429 before.

No network: every request goes through verify._get on an httpx MockTransport. Each test has its own DB and rest file;
data/atlas.db and the machine's shared rest file are never touched.

    .venv/bin/python tests/atlas/test_throttle.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_throttle_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, fetch_cause, layers, rescreen, screen, store, verify, watch  # noqa: E402

_n = [0]
H72 = 72 * 3600


def reset():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    for x in (lf.CACHE.pages, lf.CACHE.robots, lf._NEXT, lf._REST, lf._LADDER, lf._THROTTLE, lf._NET_429,
              lf._NET_REST):
        x.clear()
    lf._SHARED.update(sig=None, rests={})
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    return store.connect()


ASKED: list = []


def handler(req):
    h, p = req.url.host, req.url.path
    ASKED.append(str(req.url))
    if p == "/robots.txt":
        if h == "robo429.test":
            return lf.httpx.Response(429)
        if h == "robo503.test":
            return lf.httpx.Response(503, headers={"retry-after": "120"})
        if h == "rules.test":
            return lf.httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return lf.httpx.Response(404)
    if h == "sq.test":
        return lf.httpx.Response(429, text="<html><title>Too Many Requests</title></html>")
    if h == "long.test":
        return lf.httpx.Response(429, headers={"retry-after": str(3 * 86400)})
    if h == "busy503.test":
        return lf.httpx.Response(503, text="<html><title>Down for maintenance</title></html>",
                                 headers={"retry-after": "600", "content-type": "text/html"})
    if h == "plain503.test":
        return lf.httpx.Response(503, text="<html><title>Service unavailable</title></html>",
                                 headers={"content-type": "text/html"})
    if h == "cf.test":
        return lf.httpx.Response(503, text="<html><title>Just a moment...</title></html>",
                                 headers={"retry-after": "5", "content-type": "text/html"})
    if h == "no.test":
        return lf.httpx.Response(403, text="Forbidden")
    return lf.httpx.Response(200, text=f"<html><body><p>page {p}</p></body></html>", headers={"content-type": "text/html"})


def get(*urls, budget=5.0):
    async def go():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as c:
            return await asyncio.gather(*(verify._get(c, lf, u, time.monotonic() + budget, cache=False) for u in urls))
    return asyncio.run(go())


def test_a_page_429_rests_the_host_off_the_ladder_and_is_marked_throttled():
    reset()
    ASKED.clear()
    t0 = time.time()
    r = get("https://sq.test/menu")[0]
    assert r.status == 429 and r.throttled and "throttled" in r.error, (r.status, r.error)
    assert lf.ladder_get("sq.test") is None, "a 429 never climbs the refusal ladder"
    rest = lf.resting("https://sq.test/other")
    assert rest and rest[0] == 429 and rest[1].startswith("throttled"), rest
    until = lf._REST["sq.test"][0]
    assert abs(until - t0 - lf.THROTTLE_S) < 5, until - t0            # no Retry-After: THROTTLE_S
    # the host's other pages are answered from the rest, not sent, and still read as a throttle
    r2 = get("https://sq.test/hh")[0]
    assert r2.throttled and "(host resting)" in r2.error and ASKED.count("https://sq.test/hh") == 0, r2.error
    # the shared rest file carries it to every process; it is no ladder entry
    d = json.loads(Path(os.environ["ATLAS_REST_FILE"]).read_text())
    assert "sq.test" in d and "ladder:sq.test" not in d, d


def test_retry_after_is_honoured_and_repeat_throttles_back_off():
    reset()
    t0 = time.time()
    get("https://long.test/a")
    assert lf._REST["long.test"][0] - t0 > 3 * 86400 - 10, "a 3-day Retry-After is honoured as asked"
    assert lf.ladder_get("long.test") is None
    # repeat throttles of one host back off x4 (1 h, 4 h, 16 h ...) up to THROTTLE_MAX_S, never the ladder
    reset()
    now = time.time()
    u1 = lf.throttle("https://x.test/", 429, "HTTP 429", now=now)
    u1b = lf.throttle("https://x.test/", 429, "HTTP 429", now=now + 1)      # in flight while resting: the same one
    u2 = lf.throttle("https://x.test/", 429, "HTTP 429", now=u1 + 1)
    u3 = lf.throttle("https://x.test/", 429, "HTTP 429", now=u2 + 1)
    assert abs((u1 - now) - 3600) < 1 and u1b == u1, (u1 - now, u1b - u1)
    assert abs((u2 - u1 - 1) - 4 * 3600) < 1 and abs((u3 - u2 - 1) - 16 * 3600) < 1, (u2 - u1, u3 - u2)
    for _ in range(6):
        u = lf.throttle("https://x.test/", 429, "HTTP 429", now=lf._REST["x.test"][0] + 1)
    assert u - lf._REST["x.test"][3] <= lf.THROTTLE_MAX_S + 1 and lf.ladder_get("x.test") is None


def test_a_throttle_never_shortens_a_ladder_rest():
    reset()
    get("https://no.test/a")                                    # a real refusal: 72 h on the ladder
    until = lf._REST["no.test"][0]
    lf.throttle("https://no.test/b", 429, "HTTP 429")
    assert lf._REST["no.test"][0] == until and lf.ladder_get("no.test")["level"] == 1


def test_robots_txt_429_and_503_retry_after_are_throttles_not_refusals():
    reset()
    r = get("https://robo429.test/menu")[0]
    assert r.throttled and "robots.txt HTTP 429" in r.error and lf.ladder_get("robo429.test") is None, r.error
    assert lf.resting("https://robo429.test/x")[1].startswith("throttled")
    r = get("https://robo503.test/menu")[0]
    assert r.throttled and lf.ladder_get("robo503.test") is None, r.error
    assert lf._REST["robo503.test"][0] - time.time() > lf.THROTTLE_S - 10


def test_503_with_retry_after_is_a_throttle_a_plain_503_is_the_sites_trouble_a_challenge_stays_a_refusal():
    reset()
    a, b, c = get("https://busy503.test/", "https://plain503.test/", "https://cf.test/")
    assert a.throttled and a.status == 503 and lf.ladder_get("busy503.test") is None, a.error
    assert not b.throttled and not lf.resting("https://plain503.test/") and lf.ladder_get("plain503.test") is None
    assert c.error == "blocked: bot wall" and not c.throttled and lf.ladder_get("cf.test")["level"] == 1, c.error


def test_real_refusals_are_unchanged():
    reset()
    r = get("https://no.test/a")[0]
    assert r.status == 403 and not r.throttled and lf.ladder_get("no.test")["level"] == 1
    r = get("https://rules.test/a")[0]
    assert "disallowed by robots" in r.error and not r.throttled and lf.ladder_get("rules.test")


def test_callers_never_record_a_throttle_as_a_refusal():
    reset()
    # watch.fetch (the refresh, the rescreen's pre-check): skipped + throttled, never refused
    real = verify._get

    async def fake(client, lf_, url, deadline, **kw):
        return (await real(lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)), lf_, url, deadline, **kw))
    verify._get = fake
    try:
        got = watch.fetch([{"url": "https://sq.test/"}, {"url": "https://robo429.test/"},
                           {"url": "https://busy503.test/"}, {"url": "https://no.test/"}])
    finally:
        verify._get = real
    for u in ("https://sq.test/", "https://robo429.test/", "https://busy503.test/"):
        g = got[u]
        assert g.get("throttled") and g.get("skipped") and not g.get("refused"), (u, g)
        assert watch.judge(None, g)[0] == "skipped", u
        assert rescreen.assess({"url": u}, None, g, False) == {"kind": "deferred", "why": "throttled"}, u
    assert got["https://no.test/"]["refused"] and watch.judge(None, got["https://no.test/"])[0] == "refused"
    # a stale ladder rest from an old 429, answered from the rest, is no refusal either
    assert rescreen.assess({"url": "u"}, None, {"status": 0, "error": "HTTP 429 (refusal 1) (host resting)",
                                                "skipped": True}, False)["kind"] == "deferred"
    # the screen: a throttled home page is no verdict and not a failure
    for err in ("robots.txt HTTP 429 (throttled)", "throttled: HTTP 429", "throttled: HTTP 503",
                "throttled: robots.txt HTTP 429 (throttled) (host resting)", "robots.txt HTTP 429"):
        for code in ("x", "f"):
            s = {"code": code, "error": err}
            assert screen.reason_of(s, 0) is None and screen.throttled(s), (code, err)
    assert screen.reason_of({"code": "x", "error": "HTTP 403"}, 0) == "refused"
    assert screen.reason_of({"code": "x", "error": "disallowed by robots.txt"}, 0) == "robots"
    # the website check: busy (asked again after BUSY_RETRY_S), never blocked
    for st, err in ((0, "robots.txt HTTP 429 (throttled)"), (429, "throttled: HTTP 429"),
                    (503, "throttled: HTTP 503"), (0, "robots.txt HTTP 429")):
        p = verify._P("https://a.test/", st, "", "", err)
        assert layers.unusable(p, "https://a.test/") == "fail:busy", (st, err)
    assert layers.unusable(verify._P("https://a.test/", 403, "", "", "HTTP 403"), "https://a.test/") == "fail:blocked"
    # brand pages: a 429 sets no brandblock rest
    assert not discover._refused(verify._P("u", 429, "", "", "throttled: HTTP 429"))
    assert discover._refused(verify._P("u", 403, "", "", "HTTP 403"))
    assert discover._outcome(verify._P("u", 429, "", "", "throttled: HTTP 429"))[0].startswith("error:")
    assert fetch_cause.label({"stage": "throttled", "status": 429}) == "throttled (HTTP 429)"


# ------------------------------------------------------------------------------------------- jobs throttle-refusals
def _seed(con):
    from dealfinder.atlas import throttle_refusals as tr  # noqa: F401
    t = "2026-12-06T22:00:00+00:00"
    ins = ("INSERT INTO page_watch (url, scope, owner, status, outcome, checked_at, error, interval_h, next_due) "
           "VALUES (?,?,?,?,?,?,?,?,?)")
    con.execute(ins, ("https://pool.test/", "venue", "v1", 0, "screened_none", t, "refused", 720, t))
    con.execute(ins, ("https://onb.test/", "venue", "v2", 0, "screened_none", t, "refused", 720, t))
    con.execute(ins, ("https://real.test/", "venue", "v3", 0, "screened_none", t, "refused", 720, t))
    con.execute(ins, ("https://old.test/", "venue", "v4", 0, "screened_none", t, "refused", 720, t))
    con.execute(ins, ("https://ref.test/menu", "venue", "v5", 429, "refused", t, "HTTP 429", 144, t))
    con.execute("INSERT INTO rescreen_site (url, owner, last_try_at, last_result, screened_at) VALUES (?,?,?,?,?)",
                ("https://pool.test/", "v1", t, "precheck:refused", "2026-11-01T00:00:00+00:00"))
    fc = ("INSERT INTO fetch_cause (url, source, owner, verdict, at, basis, stage, status, robots, error) "
          "VALUES (?,?,?,?,?,?,?,?,?,?)")
    con.execute(fc, ("https://pool.test/", "screen", "v1", "refused", t, "fetch", "robots", 0, "http_429",
                     "robots.txt HTTP 429"))
    con.execute(fc, ("https://onb.test/", "screen", "v2", "refused", t, "fetch", "http", 429, "allowed", "HTTP 429"))
    con.execute(fc, ("https://onb.test/", "site_check", "v2", "fail:blocked", t, "fetch", "robots", 0, "http_429",
                     "robots.txt HTTP 429"))
    con.execute(fc, ("https://real.test/", "screen", "v3", "refused", t, "fetch", "http", 403, "allowed", "HTTP 403"))
    # a 429 cause from long before this verdict: not its fetch
    con.execute(fc, ("https://old.test/", "screen", "v4", "refused", "2026-11-20T00:00:00+00:00", "fetch", "http",
                     429, "allowed", "HTTP 429"))
    con.execute(fc, ("https://ref.test/menu", "refresh", "v5", "refused", t, "fetch", "http", 429, "allowed",
                     "HTTP 429"))
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer, release, ref, at) VALUES (?,?,?,?,?,?,?)",
                ("v2", "site_check", "fail:blocked", "sitecheck", "https://onb.test/", "0 https://onb.test/", t))
    con.execute("INSERT INTO meta VALUES (?,?)", ("brandblock:https://chain.test/deals",
                                                 json.dumps({"at": t, "n": 1, "status": 429})))
    con.execute("INSERT INTO meta VALUES (?,?)", ("brandblock:https://chain2.test/deals",
                                                 json.dumps({"at": t, "n": 1, "status": 403})))
    con.commit()
    now = time.time()
    lf.ladder_put({"sq429.test": {"level": 1, "at": now - 10, "until": now + H72, "status": 429, "why": "HTTP 429",
                                  "n": 1, "first": now - 10, "kind": "refusal"},
                   "twice.test": {"level": 2, "at": now - 10, "until": now + 30 * 86400, "status": 429,
                                  "why": "robots.txt HTTP 429", "n": 2, "first": now - 9e6, "kind": "refusal"},
                   "deny.test": {"level": 1, "at": now - 10, "until": now + H72, "status": 403, "why": "HTTP 403",
                                 "n": 1, "first": now - 10, "kind": "refusal"}})
    lf.share_rest("chain.test/deals", now + 7 * 86400, 429, "brand page refused")


def test_throttle_refusals_dry_run_apply_undo():
    from dealfinder.atlas import throttle_refusals as tr
    con = reset()
    _seed(con)
    p = tr.plan(con)
    assert (p["rescreen_refused_to_pool"], p["screen_refused_to_unscreened"], p["site_check_blocked_to_busy"],
            p["refresh_refused_to_failed"], p["brand_page_rests_removed"], p["ladder_steps_taken_back"]) == \
        (1, 1, 1, 1, 1, 2), {k: v for k, v in p.items() if not k.startswith("_")}
    assert p["urls_to_pool"] == ["https://pool.test/"] and p["urls_unscreened"] == ["https://onb.test/"]
    assert con.execute("SELECT COUNT(*) FROM page_watch WHERE error='refused'").fetchone()[0] == 4, "dry run writes nothing"
    log = str(TMP / f"tr{_n[0]}.jsonl")
    out = tr.apply(con, log)
    assert out["to_pool"] == 1 and out["unscreened"] == 1 and out["ladder_stepped_back"] == 2, out
    row = dict(con.execute("SELECT * FROM page_watch WHERE url='https://pool.test/'").fetchone())
    assert row["error"] == "no_offers" and row["checked_at"] == "2026-11-01T00:00:00+00:00", row
    assert con.execute("SELECT last_result, last_try_at FROM rescreen_site").fetchone()[:] == \
        ("cleared:throttle", "2026-12-06T22:00:00+00:00"), "RETRY_GAP_H still holds"
    assert not con.execute("SELECT 1 FROM page_watch WHERE url='https://onb.test/'").fetchone()
    assert con.execute("SELECT value FROM venue_facts WHERE venue_id='v2'").fetchone()[0] == "fail:busy"
    assert con.execute("SELECT outcome FROM page_watch WHERE url='https://ref.test/menu'").fetchone()[0] == "failed"
    for u in ("https://real.test/", "https://old.test/"):
        assert con.execute("SELECT error FROM page_watch WHERE url=?", (u,)).fetchone()[0] == "refused", u
    assert not con.execute("SELECT 1 FROM meta WHERE k='brandblock:https://chain.test/deals'").fetchone()
    assert con.execute("SELECT 1 FROM meta WHERE k='brandblock:https://chain2.test/deals'").fetchone()
    assert lf.ladder_get("sq429.test")["level"] == 0 and not lf.resting("https://sq429.test/")
    assert lf.ladder_get("twice.test")["level"] == 1 and not lf.resting("https://twice.test/")
    assert lf.ladder_get("deny.test")["level"] == 1 and lf.resting("https://deny.test/")
    lf._SHARED.update(sig=None, rests={})
    assert "chain.test/deals" not in lf.shared_rests()
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='ladder:twice.test'").fetchone()[0])["level"] == 1
    # a second run finds nothing (the stepped-back keys are not stepped back twice)
    p2 = tr.plan(con)
    assert not any(p2[k] for k in ("rescreen_refused_to_pool", "screen_refused_to_unscreened",
                                   "site_check_blocked_to_busy", "refresh_refused_to_failed",
                                   "brand_page_rests_removed", "ladder_steps_taken_back")), p2
    # undo puts every row and state back
    u = tr.undo(con, log)
    assert u["changed_since"] == 0 and u["restored"] == 7, u
    assert con.execute("SELECT COUNT(*) FROM page_watch WHERE error='refused'").fetchone()[0] == 4
    assert con.execute("SELECT outcome FROM page_watch WHERE url='https://ref.test/menu'").fetchone()[0] == "refused"
    assert con.execute("SELECT value FROM venue_facts WHERE venue_id='v2'").fetchone()[0] == "fail:blocked"
    assert lf.ladder_get("twice.test")["level"] == 2 and lf.resting("https://twice.test/")
    assert lf.ladder_get("sq429.test")["level"] == 1
    assert tr.plan(con)["ladder_steps_taken_back"] == 2


def test_throttle_refusals_cli_is_store_only_and_dry_run_by_default():
    from dealfinder.atlas import jobs
    assert "throttle-refusals" in jobs.STORE_ONLY
    con = reset()
    _seed(con)
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = jobs.main(["throttle-refusals"]) if hasattr(jobs, "main") else None
    if rc is not None:
        assert rc == 0, buf.getvalue()
        assert json.loads(buf.getvalue())["mode"] == "dry-run"
        assert con.execute("SELECT COUNT(*) FROM page_watch WHERE error='refused'").fetchone()[0] == 4


def test_review_forgive_keeps_earlier_steps_and_a_live_throttle_rest_and_undo_keeps_a_new_step():
    from dealfinder.atlas import throttle_refusals as tr
    con = reset()
    now = time.time()
    lf.ladder_put({"two.test": {"level": 2, "at": now - 10, "until": now + 30 * 86400, "status": 429,
                                "why": "HTTP 429", "n": 2, "first": now - 9e6, "kind": "refusal"}})
    old, _ = lf.ladder_forgive("two.test", tr.BY)
    # 1. stepped back to 1, and a real 403 now climbs to 2 (the earlier step is not forgotten)
    assert lf.ladder_get("two.test")["level"] == 1 and not lf.resting("https://two.test/")
    s = lf.ladder_step("two.test", 403, "HTTP 403")
    assert s["level"] == 2 and s["by"] is None, s
    # 2. undo does not put the old state over that new step
    log = TMP / f"u{_n[0]}.jsonl"
    log.write_text(json.dumps({"kind": "ladder", "key": "two.test", "state": old, "rest": None}) + "\n")
    assert tr.undo(con, str(log)) == {"restored": 0, "changed_since": 1}
    assert lf.ladder_get("two.test")["at"] == s["at"]
    # 3. a live throttle rest of a host survives its old 429 ladder step being taken back, in every process
    lf.ladder_put({"sq2.test": {"level": 1, "at": now - 10, "until": now + 600, "status": 429, "why": "HTTP 429",
                                "n": 1, "first": now - 10, "kind": "refusal"}})
    until = lf.throttle("https://sq2.test/", 429, "HTTP 429")
    assert until > now + 3000 and lf.resting("https://sq2.test/")[1].startswith("throttled")
    lf.ladder_forgive("sq2.test", tr.BY)
    assert lf.resting("https://sq2.test/")[1].startswith("throttled"), "this process"
    lf._REST.clear()
    lf._SHARED.update(sig=None, rests={})
    assert lf.resting("https://sq2.test/") and "throttled" in lf.resting("https://sq2.test/")[1], "another process"


def test_review_evidence_is_the_screens_own_cause_and_a_busy_site_check_is_no_failure():
    from dealfinder.atlas import throttle_refusals as tr
    con = reset()
    t = "2026-12-06T22:00:00+00:00"
    con.execute("INSERT INTO page_watch (url, scope, owner, status, outcome, checked_at, error) VALUES "
                "('https://mix.test/', 'venue', 'v9', 0, 'screened_none', ?, 'refused')", (t,))
    fc = ("INSERT INTO fetch_cause (url, source, owner, verdict, at, basis, stage, status, robots, error) "
          "VALUES (?,?,?,?,?,?,?,?,?,?)")
    con.execute(fc, ("https://mix.test/", "screen", "v9", "refused", t, "fetch", "http", 403, "allowed", "HTTP 403"))
    con.execute(fc, ("https://mix.test/", "site_check", "v9", "fail:blocked", t, "fetch", "robots", 0, "http_429",
                     "robots.txt HTTP 429"))
    # a site check of another address of the venue: not this verdict's evidence
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer, release, ref, at) VALUES "
                "('v9', 'site_check', 'fail:blocked', 'sitecheck', 'https://other.test/', '403 https://other.test/', ?)",
                (t,))
    con.commit()
    p = tr.plan(con)
    assert p["screen_refused_to_unscreened"] == 0 and p["site_check_blocked_to_busy"] == 0, p
    # 4. a website check 'fail:busy' from a throttle is no failure; one from a timeout still is
    con.execute(fc, ("https://b.test/", "site_check", "vb", "fail:busy", t, "fetch", "robots", 0, "http_429",
                     "robots.txt HTTP 429 (throttled)"))
    con.execute(fc, ("https://c.test/", "site_check", "vc", "fail:busy", t, "fetch", "exception", 0, None,
                     "timeout"))
    assert screen.check_throttled(con, "vb") and not screen.check_throttled(con, "vc")
    assert not screen.check_throttled(con, "nobody")


if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
