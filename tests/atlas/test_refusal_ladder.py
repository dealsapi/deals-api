"""Offline tests for the refusal ladder (2026-11-23, op55): a host that refuses climbs 72 h -> 30 days -> "do not ask"
until a human clears it; an "are you human" page or a "stay away" at once (livefetch.rest / LADDER_S, on the one fetch path verify._get; watch.ladder_sync,
watch.hosts_report, `jobs hosts`; tiers.load for the deals of a do-not-ask host).

No network: every request goes through verify._get on an httpx MockTransport. The clock is moved by patching
livefetch's `time` (the rests' wall clock); the fetch deadlines keep the real monotonic clock. Each test has its own
DB and rest file; data/atlas.db and the machine's shared rest file are never touched.

    .venv/bin/python tests/atlas/test_refusal_ladder.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_ladder_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import store, verify, watch  # noqa: E402

_n = [0]
H72, D30 = 72 * 3600, 30 * 86400


class Clock:
    """livefetch's `time` with the wall clock moved by `offset` seconds (monotonic and sleep untouched)."""
    def __init__(self):
        self.offset = 0.0

    def time(self):
        return time.time() + self.offset

    def __getattr__(self, k):
        return getattr(time, k)


CLOCK = Clock()
lf.time = CLOCK


def reset():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    CLOCK.offset = 0.0
    for x in (lf.CACHE.pages, lf.CACHE.robots, lf._NEXT, lf._REST, lf._LADDER):
        x.clear()
    lf._SHARED.update(sig=None, rests={})
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    return store.connect()


ASKED: list = []


def handler(req):
    h, p = req.url.host, req.url.path
    ASKED.append(str(req.url))
    if p == "/robots.txt":
        if h == "robo.test":
            # (2026-12-11) a group naming us: the robots.txt exception (docs/CRAWL-RULES.md) never covers it
            return lf.httpx.Response(200, text="User-agent: dealfinder-live\nDisallow: /private\n")
        if h == "sgwall.test":
            return lf.httpx.Response(202, headers={"sg-captcha": "challenge"})
        if h == "norobots.test":
            return lf.httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return lf.httpx.Response(404)
    if h == "down.test":
        return lf.httpx.Response(503, text="<html><title>Service unavailable</title></html>",
                                 headers={"content-type": "text/html"})
    if h == "slow.test":
        raise lf.httpx.ReadTimeout("slow", request=req)
    if h == "cf.test":
        return lf.httpx.Response(503, text="<html><title>Just a moment...</title></html>",
                                 headers={"content-type": "text/html"})
    if h == "hop.test":
        return lf.httpx.Response(301, headers={"location": "https://no8.test/menu"})
    # (2026-12-06, "A throttle is not a refusal") a 429 no longer climbs the ladder (tests/atlas/test_throttle.py): the
    # ladder's Retry-After rule is shown on a 403 that carries one
    if h == "rate.test":
        return lf.httpx.Response(403, headers={"retry-after": str(40 * 86400)})
    if h == "brief.test":
        return lf.httpx.Response(403, headers={"retry-after": "3600"})
    if h == "wall.test":
        return lf.httpx.Response(200, text="<html><title>Just a moment...</title><body>checking</body></html>",
                                 headers={"content-type": "text/html"})
    if h == "words.test":
        return lf.httpx.Response(403, text="<html><body>Automated access is <b>not permitted</b>.</body></html>")
    if h == "cfwall.test":
        return lf.httpx.Response(403, text="<html><title>Just a moment...</title></html>", headers={"cf-mitigated": "challenge"})
    if h == "echo.test":
        return lf.httpx.Response(403, text=f"<html><body>Forbidden. Your browser: {lf.UA}</body></html>")
    if h == "pagewall.test":            # its robots.txt answers; the page is the captcha
        return lf.httpx.Response(202, headers={"sg-captcha": "challenge"})
    if h == "waf.test":
        return lf.httpx.Response(405, text="<html><script src='/awswaf.js'></script><p>Human verification, please wait a moment "
                                 "while we look at this visit to our page.</p></html>", headers={"content-type": "text/html"})
    if h in ("cflaw.test", "cfwords.test"):
        return lf.httpx.Response(451 if h == "cflaw.test" else 403, headers={"cf-mitigated": "challenge"},
                                 text="<html><title>Just a moment...</title><p>Bots are not allowed.</p></html>")
    if h == "script.test":             # (the word is in the page's code, not said to anybody)
        return lf.httpx.Response(403, headers={"cf-mitigated": "challenge"},
                                 text="<html><script>if (bot) { blocked() }</script></html>")
    if h == "legal.test":
        return lf.httpx.Response(451, text="Unavailable")
    if h == "sgwall.test":
        return lf.httpx.Response(202, headers={"sg-captcha": "challenge"})
    if h == "acc.test":
        return lf.httpx.Response(406, text="Not Acceptable")
    if h.startswith("no") or (h == "s3.amazonaws.com" and "private" in p):
        return lf.httpx.Response(403, text="Forbidden")
    return lf.httpx.Response(200, text=f"<html><body><p>page {p}</p></body></html>", headers={"content-type": "text/html"})


def get(*urls, budget=5.0):
    async def go():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as c:
            return await asyncio.gather(*(verify._get(c, lf, u, time.monotonic() + budget, cache=False) for u in urls))
    return asyncio.run(go())


def sent(host):
    return [u for u in ASKED if lf.host_of(u).removeprefix("www.") == host and not u.endswith("/robots.txt")]


def forget_process():
    """A new process: its in-memory rests and ladder are gone; the shared file remains."""
    lf._REST.clear()
    lf._LADDER.clear()
    lf._SHARED.update(sig=None, rests={})


def test_the_ladder_72h_then_30_days_then_do_not_ask_and_never_twice_in_a_run():
    reset()
    ASKED.clear()
    r = get("https://no1.test/menu")[0]
    assert r.status == 403
    s = lf.ladder_get("no1.test")
    assert s["level"] == 1 and abs(s["until"] - CLOCK.time() - H72) < 5, s
    # the same run, and another process: never asked again while it rests
    r = get("https://no1.test/specials", "https://www.no1.test/hh")
    assert all("resting" in (x.error or "") for x in r) and sent("no1.test") == ["https://no1.test/menu"], ASKED
    forget_process()
    assert lf.resting("https://no1.test/x") and get("https://no1.test/x")[0].status == 403
    assert sent("no1.test") == ["https://no1.test/menu"], "the shared file holds the rest for every process"
    # 72 h later it is asked once more; a second refusal rests it 30 days
    CLOCK.offset = H72 + 60
    assert not lf.resting("https://no1.test/menu")
    get("https://no1.test/menu")
    s = lf.ladder_get("no1.test")
    assert s["level"] == 2 and abs(s["until"] - CLOCK.time() - D30) < 5 and len(sent("no1.test")) == 2, s
    CLOCK.offset += 20 * 86400
    get("https://no1.test/menu")
    assert len(sent("no1.test")) == 2, "still resting 20 days into the 30"
    # after the 30 days, a third refusal: do not ask, for good
    CLOCK.offset = H72 + 60 + D30 + 60
    get("https://no1.test/menu")
    s = lf.ladder_get("no1.test")
    assert s["level"] == 3 and s["until"] >= lf.FOREVER and len(sent("no1.test")) == 3, s
    assert lf.do_not_ask("https://www.no1.test/anything")
    CLOCK.offset += 400 * 86400
    forget_process()
    get("https://no1.test/menu", "https://no1.test/other")
    assert len(sent("no1.test")) == 3, "a do-not-ask host is never asked again, a year on, by any process"
    skip = watch.rest_skip(store.connect())
    assert skip("https://no1.test/menu").startswith("do not ask"), skip("https://no1.test/menu")


def test_the_third_refusal_is_for_good_however_slowly_they_come():
    """A site that blocked us once is asked again 30 days on (its label's date); each new refusal counts, a 406 too, and
    is never forgotten. The public /bot page promises it: 72 hours, 30 days, then not again."""
    reset()
    ASKED.clear()
    for host in ("no8.test", "acc.test"):
        for i, gap in enumerate((0, 35, 200)):               # (200 days: past the 90 after which a step was forgotten)
            CLOCK.offset += gap * 86400
            forget_process()
            get(f"https://{host}/")
            assert lf.ladder_get(host)["level"] == i + 1 and len(sent(host)) == i + 1, (host, lf.ladder_get(host))
        assert lf.do_not_ask(f"https://{host}/")
        for _ in range(4):
            CLOCK.offset += 400 * 86400
            forget_process()
            get(f"https://{host}/", f"https://{host}/menu")
        assert len(sent(host)) == 3, ASKED
    from dealfinder import webbotauth
    assert webbotauth.refusal_words().endswith("for good (we do not ask again)") and lf.LADDER_S == (H72, D30, None)
    page = " ".join((ROOT / "docs" / "bot" / "index.html").read_text().split())
    assert "an HTTP 401, 403, 406 or 451 stops requests" in page and "{{REFUSALS}}. A 451, or a refusal telling bots to stay away, " \
        "stops us for good at once. A challenge or firewall page stops us until the site, or the company that builds or hosts it, " \
        "lets us in." in page and "refuses us (401, 403, 406, 451, a challenge" in page


def test_the_never_asked_groups_are_asked_once_and_not_again():
    """Words that tell bots to stay away, a 451: for good at the first. An "are you human" page: it waits for a yes, not
    "do not ask". A page that only repeats our name is no such word."""
    reset()
    ASKED.clear()
    from dealfinder.atlas import fetch_cause
    con = store.connect()
    hosts = {"wall.test": "wall", "cf.test": "wall", "cfwall.test": "wall", "sgwall.test": "wall",
             "words.test": "told", "legal.test": "told", "norobots.test": "robots", "echo.test": "blocked"}
    for h, group in hosts.items():
        r = get(f"https://{h}/")[0]
        fetch_cause.record(con, f"https://{h}/", "screen", "refused")
        assert fetch_cause.refusals(con).get(h) == group, (h, r.status, r.error, fetch_cause.refusals(con))
        assert bool(lf.do_not_ask(f"https://{h}/")) == (group == "told"), (h, lf.ladder_get(h))
        assert bool(lf.waiting(f"https://{h}/")) == (group == "wall"), (h, lf.ladder_get(h))
    n = {h: len(sent(h)) for h in hosts}
    assert n["sgwall.test"] == n["norobots.test"] == 0 and n["words.test"] == 1, n
    CLOCK.offset = 400 * 86400
    forget_process()
    lf.CACHE.robots.clear()
    for h in hosts:
        get(f"https://{h}/", f"https://{h}/menu")
    assert {h for h in hosts if len(sent(h)) > n[h]} == {"echo.test"}, ASKED      # (its second refusal)


def test_hosts_whose_stored_refusal_is_for_good_are_marked_once():
    from dealfinder.atlas import fetch_cause
    con = reset()
    for h, label, c in (("a.test", "refused", {"stage": "http", "status": 403, "challenge": "cloudflare", "edge": "cloudflare"}),
                        ("b.test", "refused", {"stage": "http", "status": 403, "error": "HTTP 403"}),
                        ("c.test", "no_offers", {"stage": "http", "status": 403, "challenge": "cloudflare", "edge": "cloudflare"}),
                        ("d.test", "dead", {"stage": "http", "status": 521, "challenge": "cloudflare", "error": "HTTP 521"})):
        watch.save(con, f"https://{h}/", "venue", "node/1", "screened_none",
                   {"checked_at": store.now_iso(), "status": 0, "norm_v": watch.NORM_V, "error": label}, None)
        fetch_cause.record(con, f"https://{h}/", "screen", label, cause=c)
    lf.ladder_put({"e.test": {"level": 2, "at": 1.0, "until": 2.0, "status": 403, "why": "HTTP 403", "n": 2, "kind": "refusal"}})
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, checked_at, interval_h, checks, status, error) VALUES "
                "('https://www.e.test/deals', 'brand', 'e', 'refused', ?, 24, 3, 403, 'HTTP 403')", (at := store.now_iso(),))
    fetch_cause.record(con, "https://www.e.test/deals", "refresh", "refused", at=at, cause={"stage": "http", "status": 403, "error": "HTTP 403"})
    con.execute("INSERT INTO meta VALUES ('ladder:backfilled', '')")
    con.commit()
    out = watch.ladder_sync(con)
    assert (out["walls"], out["stopped"]) == (1, 1), out
    # (c was read since; d is the CDN saying the site is down)
    assert [h for h in "abcde" if lf.do_not_ask(f"https://{h}.test/")] == ["e"] and lf.waiting("https://a.test/")
    out = watch.ladder_sync(con)
    assert not {"walls", "stopped"} & set(out), out


def test_a_wall_by_any_status_waits_and_a_no_on_it_is_never():
    reset()
    ASKED.clear()
    hosts = {"pagewall.test": "wall", "waf.test": "wall", "script.test": "wall", "cflaw.test": "never", "cfwords.test": "never"}
    for h, kind in hosts.items():
        p = get(f"https://{h}/")[0]
        assert lf.said(p.status, p.error) == "stop", (h, p.status, p.error)
        assert (lf.ladder_get(h) or {}).get("kind") == kind, (h, lf.ladder_get(h))
        assert bool(lf.waiting(f"https://{h}/")) == (kind == "wall") != bool(lf.do_not_ask(f"https://{h}/")), h
        assert lf.said(0, get(f"https://{h}/")[0].error) == "stop" and len(sent(h)) == 1, (h, ASKED)


def test_three_real_refusals_on_record_stop_a_host_and_nothing_less():
    """(review of #398) a host at its second step that refused a page again after that step's rest had begun and been lost."""
    from dealfinder.atlas import fetch_cause
    con = reset()
    now = CLOCK.time()
    iso = lambda d: datetime.fromtimestamp(now - d * 86400, timezone.utc).isoformat(timespec="seconds")   # noqa: E731
    step = {"level": 2, "n": 2, "first": now - 30 * 86400, "at": now - 27 * 86400, "until": now + 3 * 86400, "status": 403,
            "why": "HTTP 403", "kind": "refusal"}
    lf.ladder_put({f"{h}.test": {**step, **s} for h, s in {
        "three": {}, "rested": {}, "same": {}, "wall": {}, "unknown": {}, "one": {"level": 1, "n": 1}, "rule": {"kind": "robots", "why": "robots.txt disallows"}}.items()})
    for h, d, err in (("three", 1, "HTTP 403"), ("rested", 1, "HTTP 403 (host resting)"), ("same", 27, "HTTP 403"), ("wall", 1, "HTTP 403"), ("unknown", 1, "HTTP 403"), ("one", 1, "HTTP 403"),
                      ("rule", 1, "HTTP 403"), ("slow", 1, "HTTP 403")):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, checked_at, interval_h, checks, status, error) VALUES "
                    "(?, 'venue', 'v', 'refused', ?, ?, 9, 403, ?)", (f"https://{h}.test/menu", iso(d), watch.MAX_INTERVAL_H, err))
        if h != "unknown":                                      # (its answer was never stored: it proves nothing)
            fetch_cause.record(con, f"https://{h}.test/menu", "refresh", "refused", at=iso(d), cause={
                "stage": "resting" if "resting" in err else "http", "status": 403, "error": err, "edge": "cloudflare", "challenge": "cloudflare" if h == "wall" else None})
    con.execute("INSERT INTO meta VALUES ('brandblock:https://chain.test/deals', ?)",
                (json.dumps({"at": iso(5), "n": 3, "status": 403}),))
    con.execute("INSERT INTO meta VALUES ('ladder:backfilled', ?)", (iso(40),))
    con.commit()
    out = watch.ladder_sync(con)
    assert {k for k in lf.ladder_all() if lf.do_not_ask(f"https://{k}/")} == {"three.test"}, (out, lf.ladder_all())
    assert lf.waiting("https://wall.test/") and lf.ladder_get("wall.test")["level"] == 2


def test_a_rest_is_no_new_refusal_of_a_brand_page():
    from dealfinder.atlas import discover
    con = reset()
    u = "https://chain.test/deals"
    for err in ("HTTP 403", "HTTP 403 (host resting)", "HTTP 403 (rest shared by another process) (host resting)"):
        discover._note_brand_page(con, u, verify._P(u, 403, error=err))
    assert discover._block_state(con, u)["n"] == 1


def test_an_answers_why_keeps_waiting_and_never_hosts():
    from dealfinder.atlas import venue_state
    con = reset()
    lf.rest("https://a.test/", 403, f"{lf.WALL_WHY} (unclear)", kind="wall")
    lf.rest("https://b.test/", 451, "HTTP 451", kind="never")
    watch.ladder_sync(con)
    hosts: dict = {}
    venue_state._resting_refusals(con, hosts, CLOCK.time())
    assert {h: e["bad"][0] for h, e in hosts.items()} == {"a.test": "refused", "b.test": "refused"}


def test_the_rescreen_uses_only_what_screen_has():
    import ast
    from dealfinder.atlas import rescreen, screen
    used = {n.attr for n in ast.walk(ast.parse(Path(rescreen.__file__).read_text())) if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name) and n.value.id == "screen"}
    assert not {a for a in used if not hasattr(screen, a)}


def test_requests_in_flight_when_the_first_refusal_lands_are_one_refusal():
    reset()
    ASKED.clear()
    lf.GAP_S, gap = 0.0, lf.GAP_S
    try:
        r = get("https://no2.test/a", "https://no2.test/b", "https://no2.test/c")
    finally:
        lf.GAP_S = gap
    assert all(x.status == 403 for x in r)
    s = lf.ladder_get("no2.test")
    assert s["level"] == 1 and s["n"] == 1, s


def test_retry_after_longer_than_the_step_is_honoured_and_a_shorter_one_is_not():
    reset()
    get("https://rate.test/menu")
    s = lf.ladder_get("rate.test")
    assert s["level"] == 1 and s["until"] - CLOCK.time() > 39 * 86400, s           # 40 days asked, 40 days kept
    get("https://brief.test/menu")
    s = lf.ladder_get("brief.test")
    assert s["level"] == 1 and abs(s["until"] - CLOCK.time() - H72) < 5, s           # 1 h asked: the 72 h step holds


def test_a_bot_wall_waits_and_a_robots_rule_rests():
    reset()
    ASKED.clear()
    r = get("https://wall.test/")[0]
    assert r.error == "blocked: bot wall" and lf.waiting("https://wall.test/")
    # a robots.txt rule against one page rests that page only (no request for it, ever, until its rest ends)
    r = get("https://robo.test/private/area")[0]
    assert r.error.startswith("disallowed")
    assert lf.ladder_get("robo.test/private/area")["kind"] == "robots" and lf.ladder_get("robo.test") is None
    assert lf.resting("https://robo.test/private/area") and not lf.resting("https://robo.test/menu")
    assert get("https://robo.test/menu")[0].status == 200
    # a robots.txt that refuses the whole site rests the host
    r = get("https://norobots.test/about")[0]      # (not a page the robots.txt exception covers)
    assert r.error.startswith("disallowed") and lf.ladder_get("norobots.test")["kind"] == "robots"
    # a robots.txt that failed to load (5xx, timeout) is not a refusal: nothing on the ladder for it
    assert not [k for k in lf.ladder_all() if k.startswith("gone.test")]


def test_a_shared_platform_rests_paths_and_never_climbs_the_platform_on_tenant_403s():
    reset()
    S3 = "https://s3.amazonaws.com"
    get(f"{S3}/a/private.pdf", f"{S3}/b/private.pdf", f"{S3}/c/private.pdf")
    assert lf.ladder_get("s3.amazonaws.com/a/private.pdf")["level"] == 1
    assert lf.resting(f"{S3}/z/menu.pdf"), "three refused paths rest the platform for REST_S"
    assert lf.ladder_get("s3.amazonaws.com") is None, "but its ladder does not climb"
    CLOCK.offset = lf.REST_S + 60
    assert not lf.resting(f"{S3}/z/menu.pdf") and lf.resting(f"{S3}/a/private.pdf")


def test_a_human_clears_a_do_not_ask_host_and_every_process_sees_it():
    con = reset()
    lf.rest("https://no3.test/", 403, "HTTP 403, asks bots to stay away", kind="never")
    assert lf.ladder_get("no3.test")["level"] == 3
    rep = watch.hosts_report(con)
    assert rep["counts"]["do_not_ask"]["keys"] == 1 and rep["hosts"][0]["key"] == "no3.test", rep
    # another process still holds the rest in memory; the clear in the file ends it there too
    other_rest = dict(lf._REST)
    old = watch.hosts_clear(con, "https://www.no3.test/specials")
    assert old["level"] == 3 and lf.ladder_get("no3.test")["level"] == 0
    lf._REST.update(other_rest)
    assert not lf.resting("https://no3.test/menu") and not lf.do_not_ask("https://no3.test/menu")
    n = len(sent("no3.test"))
    get("https://no3.test/menu")
    assert len(sent("no3.test")) == n + 1 and lf.ladder_get("no3.test")["level"] == 1, "cleared: the ladder restarts"
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='ladder:no3.test'").fetchone()[0])["cleared"]


def test_a_step_is_never_forgotten():
    reset()
    get("https://no4.test/menu")
    CLOCK.offset = H72 + 91 * 86400
    get("https://no4.test/menu")
    assert lf.ladder_get("no4.test")["level"] == 2, "a refusal 90+ days after the last rest ended is the second"


def test_backfill_from_the_dbs_refusal_history_and_the_db_copy_restores_a_lost_file():
    """The 30 hosts of 2026-11-23 had refused on Nov 20 (interval 72 h) and again on Nov 23 (interval doubled to
    144 h): they start at step 2, resting 30 days from their last refusal; a one-time refusal starts at step 1."""
    con = reset()
    now = datetime.now(timezone.utc)
    at2 = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    at1 = (now - timedelta(hours=100)).isoformat(timespec="seconds")
    for url, at, iv, outcome, err in (("https://twice.test/hh", at2, 144, "refused", "HTTP 403"),
                                      ("https://www.twice.test/menu", at2, 144, "refused", "HTTP 403"),
                                      ("https://once.test/hh", at1, 72, "refused", "HTTP 403"),
                                      ("https://screen.test/", at1, 720, "screened_none", "refused")):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, checked_at, interval_h, status, error, checks, "
                    "changes) VALUES (?, 'venue', 'node/1', ?, ?, ?, 403, ?, 1, 0)", (url, outcome, at, iv, err))
    con.commit()
    out = watch.ladder_sync(con)
    assert out["backfilled"] == 3, out
    s = lf.ladder_get("twice.test")
    assert s["level"] == 2 and abs(s["until"] - (datetime.fromisoformat(at2).timestamp() + D30)) < 5, s
    assert lf.ladder_get("once.test")["level"] == 1 and not lf.resting("https://once.test/hh"), "its 72 h are over"
    assert lf.ladder_get("screen.test")["level"] == 1
    assert lf.resting("https://twice.test/anything")
    # history alone never marks "do not ask"; the next real refusal of a step-2 host does
    CLOCK.offset = D30 + 3600
    get("https://twice.test/hh")
    assert lf.ladder_get("twice.test")["level"] == 2, "twice.test answers 200 here: no refusal, no step"
    # the second sync does not backfill again; a lost file is restored from the DB's copy
    assert watch.ladder_sync(con)["backfilled"] == 0
    CLOCK.offset = 0
    Path(os.environ["ATLAS_REST_FILE"]).unlink()
    forget_process()
    assert lf.ladder_get("twice.test") is None
    out = watch.ladder_sync(con)
    assert out["to_file"] >= 3 and lf.ladder_get("twice.test")["level"] == 2 and lf.resting("https://twice.test/x"), out


def test_deals_of_a_do_not_ask_host_stop_being_served_after_the_staleness_window():
    from dealfinder.atlas import tiers
    con = reset()
    old = (datetime.now(timezone.utc) - timedelta(days=tiers.STALE_DAYS + 2)).isoformat(timespec="seconds")
    new = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    for did, host, checked in (("d_old", "no5.test", old), ("d_new", "no5.test", new), ("d_ok", "fine.test", old), ("d_wall", "wait.test", old)):
        con.execute("INSERT INTO deal_tier (deal_id, tier, page_checked, src, reasons, rule_v) VALUES (?, 'confirmed', ?, "
                    "'page', '', ?)", (did, checked, tiers.RULE_V))
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict) VALUES (?, ?, 'present')", (did, f"https://{host}/hh"))
    con.commit()
    lf.ladder_put({"no5.test": {"level": 3, "at": CLOCK.time(), "until": lf.FOREVER, "status": 403, "why": "HTTP 403",
                                "n": 3, "kind": "refusal"}})
    lf.rest("https://wait.test/", 403, f"{lf.WALL_WHY} (unclear)", kind="wall")
    t = tiers.load(con, ["d_old", "d_new", "d_ok", "d_wall"])
    assert t["d_wall"]["tier"] == "unserved", "a host that waits cannot be read again either"
    assert t["d_old"]["tier"] == "unserved" and "host_do_not_ask" in t["d_old"]["reasons"], t["d_old"]
    assert t["d_new"]["tier"] == "confirmed", "read 2 days ago: still served as read"
    assert t["d_ok"]["tier"] == "stated", "an old read of a host that does not refuse: the usual stale lead"


def test_cli_jobs_hosts_lists_and_clears():
    import subprocess
    con = reset()
    lf.ladder_put({"no6.test": {"level": 3, "at": CLOCK.time(), "until": lf.FOREVER, "status": 403, "why": "HTTP 403",
                                "n": 3, "kind": "refusal"},
                   "no7.test": {"level": 2, "at": CLOCK.time(), "until": CLOCK.time() + D30, "status": 403,
                                "why": "HTTP 403", "n": 2, "kind": "refusal"}})
    con.close()
    env = dict(os.environ, DEALFINDER_ATLAS_DB=str(store.DB))
    r = subprocess.run([sys.executable, "-m", "dealfinder.atlas.jobs", "hosts"], env=env, capture_output=True,
                       text=True, cwd=str(ROOT))
    assert "do_not_ask 1" in r.stdout and "no6.test" in r.stdout and "no7.test" in r.stdout, r.stdout + r.stderr
    r = subprocess.run([sys.executable, "-m", "dealfinder.atlas.jobs", "hosts", "--clear", "no6.test", "--json"], env=env,
                       capture_output=True, text=True, cwd=str(ROOT))
    rep = json.loads(r.stdout.strip().splitlines()[-1])
    assert "do_not_ask" not in rep["counts"] and rep["counts"]["resting"]["keys"] == 1, r.stdout + r.stderr


def test_review57_a_robots_rule_is_standing_the_page_is_never_asked_after_the_rest_ends():
    reset()
    ASKED.clear()
    for i in range(4):          # past each rest, a year on: robots.txt is read again, the page never
        CLOCK.offset = i * (D30 + 86400) + (400 * 86400 if i == 3 else 0)
        lf.CACHE.robots.clear()
        r = get("https://robo.test/private/area")[0]
        assert r.error, r.error
    assert not [u for u in ASKED if u.endswith("/private/menu")], ASKED
    assert lf.ladder_get("robo.test/private/area")["level"] == 3 and lf.ladder_get("robo.test") is None


def test_review57_a_5xx_or_a_timeout_is_not_a_refusal_but_a_503_bot_wall_is():
    reset()
    ASKED.clear()
    assert get("https://down.test/menu")[0].status == 503 and get("https://slow.test/menu")[0].error == "timeout"
    assert lf.ladder_get("down.test") is None and lf.ladder_get("slow.test") is None
    assert not lf.resting("https://down.test/menu") and not lf.resting("https://slow.test/menu")
    get("https://down.test/menu")
    assert len(sent("down.test")) == 2, "a 5xx host is asked again next time"
    assert get("https://cf.test/")[0].error == "blocked: bot wall" and lf.waiting("https://cf.test/")


def test_review57_a_redirect_to_a_resting_host_is_not_sent():
    reset()
    ASKED.clear()
    get("https://no8.test/menu")
    assert lf.ladder_get("no8.test")["level"] == 1
    r = get("https://hop.test/hh")[0]
    assert "resting" in (r.error or "") and len(sent("no8.test")) == 1, (r.error, ASKED)
    assert len([u for u in ASKED if lf.host_of(u) == "no8.test" and u.endswith("robots.txt")]) == 1, ASKED


def test_review57_a_brand_pages_refusal_history_counts_for_its_host():
    # (review of #57) the builder's backfill keyed a brand page's refusals by the page: a chain that refused on its
    # deals page twice was asked on its other pages as if it never had
    con = reset()
    at = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    con.execute("INSERT INTO meta VALUES (?,?)", ("brandblock:https://www.chain9.test/deals",
                                                  json.dumps({"at": at, "n": 2, "status": 403})))
    con.execute("INSERT INTO meta VALUES (?,?)", ("brandblock:https://order.toasttab.com/online/tenant9",
                                                  json.dumps({"at": at, "n": 1, "status": 403})))
    con.commit()
    watch.ladder_sync(con)
    assert lf.ladder_get("chain9.test")["level"] == 2, lf.ladder_all()
    ASKED.clear()
    get("https://chain9.test/menu", "https://www.chain9.test/locations")
    assert not sent("chain9.test"), ASKED
    # a shared platform's tenant: its path, never the platform
    assert lf.ladder_get("order.toasttab.com/online/tenant9")["level"] == 1 and lf.ladder_get("order.toasttab.com") is None


def test_review57_a_chain_offer_of_a_do_not_ask_host_is_held_uncertain_and_queued_not_dropped():
    from dealfinder.atlas import chain_offers
    con = reset()
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
    new = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
    for oid, host, checked in (("o_old", "no9.test", old), ("o_new", "no9.test", new), ("o_ok", "fine9.test", old)):
        con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, sources, checked_at, status, first_seen) "
                    "VALUES (?, 'chain9', '$5 meal', ?, ?, 'active', ?)",
                    (oid, json.dumps([{"url": f"https://{host}/deals", "kind": "brand_site", "quote": "$5 meal"}]),
                     checked, old))
    con.commit()
    lf.ladder_put({"no9.test": {"level": 3, "at": CLOCK.time(), "until": lf.FOREVER, "status": 403, "why": "HTTP 403",
                                "n": 3, "kind": "refusal"}})
    real = chain_offers._fetched
    chain_offers._fetched = lambda con, urls: {}      # every page unread (the do-not-ask one is skipped by rest_skip)
    try:
        res = chain_offers.recheck(con)
        res2 = chain_offers.recheck(con)
    finally:
        chain_offers._fetched = real
    st = dict(con.execute("SELECT offer_id, status FROM chain_offer").fetchall())
    assert st == {"o_old": "uncertain", "o_new": "active", "o_ok": "active"}, st
    assert res["do_not_ask_held"] == 1 and res2["do_not_ask_held"] == 1, (res, res2)
    q = con.execute("SELECT kind, verdict FROM chain_offer_change WHERE offer_id='o_old' ORDER BY change_id").fetchall()
    assert [tuple(x) for x in q] == [("update", "auto_applied"), ("end", "queued")], [tuple(x) for x in q]
    assert [x["deal_id"] for x in chain_offers.served(con, ["chain9"])].count("o_old") == 1, "still served, labelled"


def test_a_full_file_never_forgets_a_running_rest():
    """(2026-12-21) the file sat at its cap; ladder history (kept rest + 90 days) outlived every plain rest in the trim, so
    another process asked refused sites again."""
    path, cap = os.environ["ATLAS_REST_FILE"], lf.REST_FILE_MAX
    keep = dict(lf._REST), dict(lf._LADDER)
    now = time.time()
    over = {f"{lf.LADDER_PREFIX}old{i}.example": [now + 80 * 86400 + i, 1, json.dumps({"level": 1, "at": now - 9e5, "until": now - 6e5})]
            for i in range(40)}
    try:
        lf._REST.clear(); lf._LADDER.clear()
        Path(path).write_text(json.dumps(over))
        lf.REST_FILE_MAX = 20
        lf.ladder_step("refused-us.example", 403, "HTTP 403")
        d = json.loads(Path(path).read_text())
        assert len(d) == 20 and "refused-us.example" in d and lf.LADDER_PREFIX + "refused-us.example" in d, sorted(d)
        lf._REST.clear(); lf._LADDER.clear()                 # another process: only the file
        assert lf.resting("https://refused-us.example/menu")[0] == 403
        del d["refused-us.example"]                          # the plain entry lost: the ladder state still says no
        Path(path).write_text(json.dumps(d)); os.utime(path, (now + 5, now + 5))
        assert lf.resting("https://refused-us.example/menu")[0] == 403
        assert lf.resting("https://old3.example/") is None   # a rest that is over
        lf.ladder_clear("refused-us.example")
        assert lf.resting("https://refused-us.example/menu") is None
    finally:
        lf.REST_FILE_MAX = cap
        lf._REST.clear(); lf._REST.update(keep[0]); lf._LADDER.clear(); lf._LADDER.update(keep[1])
        Path(path).unlink(missing_ok=True)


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
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
