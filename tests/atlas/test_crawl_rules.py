"""Offline tests for the amended crawl rules (2026-12-11, docs/CRAWL-RULES.md; owner-approved rule set):
the robots.txt exception for a venue's own domain, permanent opt-outs read before every fetch, and the Meta block.

No network: every request goes through verify._get on an httpx MockTransport. Own DB, rest file, crawl log and
opt-out file in a temp dir; data/atlas.db and the machine's shared files are never touched.

    .venv/bin/python tests/atlas/test_crawl_rules.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_crawl_rules_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_CRAWL_LOG"] = str(TMP / "crawl_rules.db")
os.environ["ATLAS_OPT_OUT_FILE"] = str(TMP / "opt_out_hosts.txt")
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_ROBOTS_OVERRIDE"] = "1"   # (2026-12-14) the exception is off by default; these tests cover its code
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import crawl_rules as cr  # noqa: E402
from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import store, thirdparty, verify  # noqa: E402

_n = [0]


def reset():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    for x in (lf.CACHE.pages, lf.CACHE.robots, lf._NEXT, lf._REST, lf._LADDER, lf._THROTTLE, lf._NET_429,
              lf._NET_REST):
        x.clear()
    lf._SHARED.update(sig=None, rests={})
    lf._OVERRIDE_PAGES.clear()
    for f in ("ATLAS_REST_FILE", "ATLAS_CRAWL_LOG", "ATLAS_OPT_OUT_FILE"):
        Path(os.environ[f]).unlink(missing_ok=True)
    cr._OPT["sig"] = None
    ASKED.clear()


ASKED: list = []
ROBOTS = {
    "star.test": "User-agent: *\nDisallow: /\n",
    "starpage.test": "User-agent: *\nDisallow: /happy-hour\n",
    "named.test": "User-agent: dealfinder-live\nDisallow: /\n\nUser-agent: *\nAllow: /\n",
    "namedfam.test": "User-agent: dealfinder\nDisallow: /menu\n",
    "namedok.test": "User-agent: dealfinder-live\nDisallow: /private\n\nUser-agent: *\nDisallow: /\n",
    "delay.test": "User-agent: *\nCrawl-delay: 1\nDisallow: /\n",
    "mysite.wixsite.com": "User-agent: *\nDisallow: /\n",
    "www.mcdonalds.com": "User-agent: *\nDisallow: /\n",
}


def handler(req):
    h, p = req.url.host, req.url.path
    ASKED.append(str(req.url))
    if p == "/robots.txt":
        return lf.httpx.Response(200, text=ROBOTS[h]) if h in ROBOTS else lf.httpx.Response(404)
    return lf.httpx.Response(200, text=f"<html><title>{h}</title><body>Happy hour 4-6 pm $5 drafts {p}</body></html>",
                             headers={"content-type": "text/html"})


def get(*urls, budget=8.0):
    async def go():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as c:
            return [await verify._get(c, lf, u, time.monotonic() + budget, cache=False) for u in urls]
    return asyncio.run(go())


def sent(url):
    return url in ASKED


# ---- the robots.txt exception -------------------------------------------------------------------------------------

def test_star_disallow_on_a_venue_home_and_menu_page_is_read_and_logged():
    reset()
    a, b = get("https://star.test/", "https://star.test/menu")
    assert a.status == 200 and not a.error and sent("https://star.test/"), a.error
    assert b.status == 200 and sent("https://star.test/menu"), b.error
    log = cr.overrides()
    assert {(r["host"], r["path"]) for r in log} == {("star.test", "/"), ("star.test", "/menu")}, log
    assert all(r["rule"] == "Disallow: /" and r["at"] and r["at_iso"] for r in log), log
    assert lf.ladder_get("star.test") is None, "an overridden page is no refusal"


def test_exception_off_by_default_robots_obeyed_as_written():
    """(2026-12-14) ATLAS_ROBOTS_OVERRIDE unset: a `*` disallow refuses a venue's home and menu page alike, nothing is
    sent or logged, and a robots.txt rest is not lifted for a covered page."""
    old = os.environ.pop("ATLAS_ROBOTS_OVERRIDE")
    try:
        assert not cr.override_on()
        reset()
        a, b = get("https://star.test/", "https://star.test/menu")
        for r, u in ((a, "https://star.test/"), (b, "https://star.test/menu")):
            assert "disallowed by robots" in (r.error or "") or "host resting" in (r.error or ""), r.error
            assert not sent(u), u
        assert not cr.overrides() and lf.robots_override("https://star.test/menu") is None
        reset()
        lf.rest("https://star.test/", 0, "robots.txt disallows the site", kind="robots")
        assert lf.resting("https://star.test/menu") and lf.resting("https://star.test/")
        for v in ("0", "off", ""):
            os.environ["ATLAS_ROBOTS_OVERRIDE"] = v
            assert not cr.override_on()
    finally:
        os.environ["ATLAS_ROBOTS_OVERRIDE"] = old


def test_a_page_not_covered_is_still_refused():
    reset()
    r = get("https://star.test/about-us")[0]
    assert "disallowed by robots" in r.error and not sent("https://star.test/about-us"), r.error
    assert not cr.overrides()


def test_once_a_day_per_page():
    reset()
    a = get("https://starpage.test/happy-hour")[0]
    assert a.status == 200, a.error
    ASKED.clear()
    k = get("https://starpage.test/happy-hour")[0]      # the next caller of this process: from memory, no request
    assert k.status == 200 and "Happy hour" in k.text and not ASKED, (k.error, ASKED)
    lf._OVERRIDE_PAGES.clear()                          # (another process, or after 15 minutes)
    b = get("https://starpage.test/happy-hour")[0]
    assert b.error and b.error.startswith("robots override") and not sent("https://starpage.test/happy-hour"), b.error
    assert b.own_wait and lf.ladder_get("starpage.test") is None
    assert len(cr.overrides()) == 1
    # a day later it may be read again
    import sqlite3
    with sqlite3.connect(os.environ["ATLAS_CRAWL_LOG"]) as con:
        con.execute("UPDATE robots_override SET at = at - 86401")
    assert cr.override_due("https://starpage.test/happy-hour")


def test_a_group_naming_our_token_is_obeyed_and_never_overridden():
    reset()
    a, b, c = get("https://named.test/menu", "https://namedfam.test/menu", "https://namedok.test/menu")
    assert "disallowed by robots" in a.error and not sent("https://named.test/menu"), a.error
    assert "disallowed by robots" in b.error and not sent("https://namedfam.test/menu"), b.error
    # namedok: our group allows /menu (its only rule is /private), so the * group's Disallow: / does not apply to us
    assert c.status == 200 and not cr.overrides(), (c.error, cr.overrides())


def test_a_group_naming_us_that_refuses_root_is_a_permanent_opt_out():
    reset()
    get("https://named.test/")
    assert cr.opted_out("named.test") and cr.opted_out("https://www.named.test/x")
    ROBOTS["named.test"] = "User-agent: *\nAllow: /\n"          # they lift it later: the opt-out stays
    try:
        lf.CACHE.robots.clear()
        ASKED.clear()
        r = get("https://named.test/menu")[0]
        assert r.error == f"blocked: {cr.OPT_OUT_WHY}" and not ASKED, (r.error, ASKED)
    finally:
        ROBOTS["named.test"] = "User-agent: dealfinder-live\nDisallow: /\n\nUser-agent: *\nAllow: /\n"


def test_crawl_delay_still_paces_an_overridden_page():
    reset()
    get("https://delay.test/")
    t0 = time.monotonic()
    r = get("https://delay.test/menu")[0]
    assert r.status == 200 and time.monotonic() - t0 >= 0.9, (r.error, time.monotonic() - t0)


def test_third_party_platforms_and_chains_are_never_overridden():
    reset()
    a, b = get("https://mysite.wixsite.com/", "https://www.mcdonalds.com/menu")
    assert "disallowed by robots" in a.error and "disallowed by robots" in b.error, (a.error, b.error)
    assert not cr.overrides()
    for u in ("https://linktr.ee/bar", "https://www.yelp.com/menu/x", "https://www.opentable.com/r/x",
              "https://www.doordash.com/store/x", "https://www.tiktok.com/@bar", "https://x.com/bar",
              "https://www.toasttab.com/bar/menu", "https://www.groupon.com/deals/x"):
        assert cr.third_party(u), u
    assert not cr.third_party("https://www.joesbar.com/")


def test_a_robots_rest_from_before_is_lifted_for_a_covered_page_only():
    reset()
    lf.rest("https://star.test/", 0, "robots.txt disallows the site", kind="robots")
    assert not lf.resting("https://star.test/menu") and lf.resting("https://star.test/about")
    lf.ladder_put({"star.test": {**lf.ladder_get("star.test"), "level": 3, "until": lf.FOREVER}})
    assert not lf.do_not_ask("https://star.test/menu") and lf.do_not_ask("https://star.test/about")
    r = get("https://star.test/menu")[0]
    assert r.status == 200 and sent("https://star.test/menu"), r.error
    r = get("https://star.test/about")[0]
    assert "host resting" in (r.error or "") and not sent("https://star.test/about"), r.error
    lf.rest("https://star.test/", 403, "HTTP 403")     # a real refusal: never lifted
    lf._REST["star.test"] = (time.time() + 3600, 403, "HTTP 403", time.time())
    ASKED.clear()
    r = get("https://star.test/specials")[0]
    assert "host resting" in (r.error or "") and not ASKED, r.error


def test_no_log_no_override():
    reset()
    old = os.environ["ATLAS_CRAWL_LOG"]
    os.environ["ATLAS_CRAWL_LOG"] = "off"
    try:
        r = get("https://star.test/menu")[0]
        assert "disallowed by robots" in (r.error or "") and not sent("https://star.test/menu"), r.error
    finally:
        os.environ["ATLAS_CRAWL_LOG"] = old


def test_rescreen_takes_back_robots_sites_the_exception_covers():
    reset()
    from dealfinder.atlas import rescreen
    con = store.connect()
    old = "2026-10-01T00:00:00+00:00"
    for u, err in (("https://star.test/", "robots"), ("https://mysite.wixsite.com/", "robots"),
                   ("https://plain.test/", rescreen.POOL_ERROR), ("https://star.test/about", "robots")):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                    (u, "venue", "node/" + u, "screened_none", err, old))
    con.commit()
    got = {c["url"] for c in rescreen.candidates(con)}
    assert got == {"https://star.test/", "https://plain.test/"}, got


# ---- opt-outs and Meta --------------------------------------------------------------------------------------------

def test_opt_out_file_is_read_before_every_fetch():
    reset()
    Path(os.environ["ATLAS_OPT_OUT_FILE"]).write_text("# test\nquiet.test  # asked by mail\n")
    r = get("https://www.quiet.test/specials")[0]
    assert r.error == f"blocked: {cr.OPT_OUT_WHY}" and not ASKED, (r.error, ASKED)
    assert lf.blocked("https://sub.quiet.test/") == cr.OPT_OUT_WHY and lf.blocked("https://notquiet.test/") is None


def test_a_failed_read_never_clears_an_opt_out():
    """(2026-12-21) one locked read gave an empty list, and the empty list was kept."""
    reset()
    keep, retry = dict(cr._OPT), cr.OPT_RETRY_S
    real = cr._db

    class Broken:
        def __enter__(self):
            raise sqlite3.OperationalError("database is locked")

        def __exit__(self, *a):
            return False
    try:
        cr.OPT_RETRY_S = 0.0
        assert cr.record_opt_out("asked-us.test", "mail")
        assert cr.opted_out("www.asked-us.test") and not cr.opted_out("other.test") and not cr.opt_out_unread()
        cr._db = Broken
        os.utime(os.environ["ATLAS_CRAWL_LOG"], (1, 1))              # the log changed: it is read again, and fails
        assert cr.opted_out("asked-us.test") and lf.blocked("https://asked-us.test/") == cr.OPT_OUT_WHY
        assert lf.blocked("https://other.test/menu") is None         # the last good list still answers for the others
        cr._OPT.update(sig=None, hosts=frozenset(), good=None, failed=0.0)    # a new process that never read it
        assert cr.opt_out_unread() and lf.blocked("https://other.test/menu") == cr.OPT_OUT_UNREAD_WHY
        cr._db = real                                                # readable again: no restart needed
        assert lf.blocked("https://other.test/menu") is None and cr.opted_out("asked-us.test")
    finally:
        cr._db, cr.OPT_RETRY_S = real, retry
        cr._OPT.update({**keep, "sig": None, "failed": 0.0})


def test_meta_properties_are_never_fetched_anywhere():
    reset()
    urls = ["https://www.instagram.com/bar/", "https://facebook.com/bar", "https://m.facebook.com/bar",
            "https://fb.com/x", "https://www.threads.net/@bar", "https://www.threads.com/@bar",
            "https://scontent-lax3-1.cdninstagram.com/v/a.jpg", "https://scontent.xx.fbcdn.net/a.jpg", "https://fb.me/x"]
    for u in urls:
        assert lf.blocked(u) == cr.META_WHY, u
    got = get(*urls)
    assert all(g.error == f"blocked: {cr.META_WHY}" for g in got) and not ASKED, ([g.error for g in got], ASKED)
    # a redirect to Meta is refused at the hop
    ROBOTS["hop.test"] = "User-agent: *\nAllow: /\n"
    old = globals()["handler"]

    def hop(req):
        if req.url.host == "hop.test" and req.url.path == "/ig":
            ASKED.append(str(req.url))
            return lf.httpx.Response(302, headers={"location": "https://www.instagram.com/bar/"})
        return old(req)
    globals()["handler"] = hop
    try:
        r = get("https://hop.test/ig")[0]
    finally:
        globals()["handler"] = old
    assert r.error == f"blocked: {cr.META_WHY}" and not any("instagram" in a for a in ASKED), (r.error, ASKED)
    # the third-party API path refuses Meta and opt-outs too
    for h in ("graph.facebook.com", "www.instagram.com"):
        try:
            thirdparty._gate(h, f"https://{h}/x", "test")
            raise AssertionError(h)
        except thirdparty.NotAllowed:
            pass


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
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
