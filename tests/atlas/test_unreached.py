"""Offline tests for "No answer is not a dead site" (docs/DECISIONS.md, 2026-12-22): a failed name lookup is no verdict,
'no such name' only a spaced, repeated one, and `jobs unreached` makes the sites that resolve again due.

No network: names resolve from a table (a fake resolver), every connection is refused. No model. Own temporary DBs.

    .venv/bin/python tests/atlas/test_unreached.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import contextlib
import json
import os
import socket
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_unreached_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OPT_OUT_FILE"] = str(TMP / "optout.json")
os.environ["ATLAS_NATIONAL_QUEUE"] = str(TMP / "queue.json")
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import (discover, layers, national, onboard, screen, store, venue_state, venues,  # noqa: E402
                              verify, watch)

NOW = datetime.now(timezone.utc)
BIG, SMALL = (40.70, -73.95), (32.70, -117.15)
_n = [0]


def iso(days=0.0):
    return (NOW + timedelta(days=days)).isoformat(timespec="seconds")


@contextlib.contextmanager
def resolver(answers, known=True):
    """asyncio's lookups from a table: host -> an exception to raise; any other name does not exist. known: do the
    known names resolve. Connections are refused."""
    async def gai(self, host, port, *a, **k):
        x = answers.get(host)
        if x is None and known and host in getattr(lf, "KNOWN_NAMES", ()):
            x = "93.184.216.34"
        if x == "slow":
            await asyncio.sleep(9)
        if isinstance(x, str):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (x, port))]
        raise x or socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")

    async def refuse(self, *a, **k):
        raise ConnectionRefusedError(61, "Connection refused")
    saved = asyncio.BaseEventLoop.getaddrinfo, lf.httpcore.AnyIOBackend.connect_tcp
    asyncio.BaseEventLoop.getaddrinfo, lf.httpcore.AnyIOBackend.connect_tcp = gai, refuse
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._NET_OF.clear()
    if hasattr(lf, "_NAMES"):
        lf._NAMES.update(at=float("-inf"), ok=True)
    try:
        yield
    finally:
        asyncio.BaseEventLoop.getaddrinfo, lf.httpcore.AnyIOBackend.connect_tcp = saved
        if hasattr(lf, "_NAMES"):
            lf._NAMES.update(at=float("-inf"), ok=True)


def fresh(sites=()):
    """A DB with one overture venue per (host, (lat, lon)); its url is https://host/."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    layers.OWN_WAITS.clear()
    lf.CAUSES.clear()             # (in-memory notes of an earlier test's fetches of the same names)
    lf.CAUSES_HOST.clear()
    con = store.connect()
    for i, (host, (lat, lon)) in enumerate(sites):
        lat += i * 0.0001
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?,?,?,'bar',?,?,?,?,'overture')", (f"overture/{i}", host, host, lat, lon, store.cell_of(lat, lon),
                                                         f"https://{host}/"))
    con.commit()
    return con


def check(con):
    box = (30, -120, 45, -70)
    layers.check_sites(con, box, time.monotonic() + 20)
    return dict(con.execute("SELECT v.name, f.value FROM venue_facts f JOIN venues v USING(venue_id) WHERE "
                            "f.field='site_check'").fetchall())


# ------------------------------------------------------------------------------------------------ prevention
def test_a_failed_lookup_says_nothing_about_the_site():
    """What 12-15/16 was: no free file handle. macOS then answers EAI_NONAME for every name, known ones too."""
    for why, x, known in (("no handle", None, False), ("no socket", OSError(24, "Too many open files"), True),
                          ("try again", socket.gaierror(socket.EAI_AGAIN, "try again"), True)):
        con = fresh([("a.test", BIG)])
        with resolver({"a.test": x}, known):
            assert check(con) == {}, (why, check(con))
            assert layers.OWN_WAITS == {"overture/0"}, why        # the screen takes no strike for it


def test_no_such_name_while_known_names_resolve_is_unreached_not_dead():
    con = fresh([("gone.test", BIG), ("refuses.test", BIG)])
    with resolver({"refuses.test": "93.184.216.34"}):
        assert check(con) == {"gone.test": "fail:unreached", "refuses.test": "fail:unreached"}
    got = dict(con.execute("SELECT url, net_error FROM fetch_cause").fetchall())
    assert got == {"https://gone.test/": "dns", "https://refuses.test/": "connect_refused"}, got


def test_our_own_time_limit_on_a_lookup_is_not_the_name():
    async def go():
        await lf.PublicOnlyBackend().connect_tcp("busy.test", 443, timeout=0.05)
    with resolver({"busy.test": "slow"}):
        try:
            asyncio.run(go())
        except lf.httpcore.ConnectError as e:
            assert lf.net_error_kind(e) == "dns_unsure", lf.net_error_kind(e)
        else:
            raise AssertionError("connected")


def test_an_unsure_lookup_never_makes_a_page_gone():
    p = verify._P("https://a.test/", error="ConnectError")
    p.net = "dns_unsure"
    assert verify.page_dead(p) is None


def test_the_sweep_leaves_a_site_it_could_not_look_up():
    async def read():
        async with lf.client() as c:
            async def get(u, deadline):
                return await verify._get(c, lf, u, deadline, cache=False)
            return await discover._sweep_site(get, {"url": "https://a.test/", "venues": [{"venue_id": "v"}]}, {},
                                              asyncio.Semaphore(1), time.monotonic() + 20, None, [])
    with resolver({}, known=False):
        r = asyncio.run(read())
        assert r.get("own_wait") and not r.get("unusable"), r
        assert screen.reason_of(r, 0) is None
    with resolver({}):
        r = asyncio.run(read())
        assert r["unusable"] == "fail:unreached" and screen.reason_of(r, 0) == "unreached", r


def test_only_the_sites_own_word_is_a_refusal():
    stop = [(403, "HTTP 403"), (401, "HTTP 401"), (406, "HTTP 406"), (451, "HTTP 451"), (200, "blocked: bot wall"),
            (0, "disallowed by robots.txt"), (0, "robots.txt disallows the site (host resting)"),
            (403, "HTTP 403 (refusal 2) (rest shared by another process) (host resting)"),
            (0, f"robots.txt HTTP 202 ({lf.SG_CHALLENGE_WHY})"), (0, "robots.txt HTTP 202"),
            (0, "robots.txt redirect to a resting host (403)"), (0, "blocked: opted out (permanent)")]
    wait = [(429, "throttled: HTTP 429"), (0, "robots.txt HTTP 429 (throttled)"), (503, "throttled: HTTP 503")]
    none = [(0, "timeout"), (0, "robots.txt unreachable (ConnectError)"), (404, "HTTP 404"), (500, "HTTP 500"),
            (0, "robots.txt HTTP 503"), (0, "robots.txt: too many redirects"), (0, "too many redirects"),
            (0, "disallowed by robots.txt (over the size or rule cap)"), (0, lf.NET_BUSY_WHY), (409, "HTTP 409")]
    for told, rows in (("stop", stop), ("wait", wait), (None, none)):
        for st, err in rows:
            assert lf.said(st, err) == told, (st, err, lf.said(st, err))
            v = layers.unusable(verify._P("https://a.test/", st, error=err), "https://a.test/")
            assert (v == "fail:blocked") == (told == "stop"), (st, err, v)


def test_one_schedule_without_an_end():
    for reason in screen.AGAIN:
        con = fresh([("a.test", BIG)])
        url = "https://a.test/"
        watch.save(con, url, "venue", "overture/0", "screened_none", {"checked_at": iso(-40), "error": "no_offers"}, None)
        for n in range(1, 9):
            screen._record_unread(con, "", {"_url": url, "venue_id": "overture/0"}, reason, iso())
            r = con.execute("SELECT * FROM page_watch").fetchone()
            step = screen.AGAIN_D[min(n, len(screen.AGAIN_D)) - 1]
            days = (datetime.fromisoformat(r["next_due"]) - datetime.fromisoformat(iso())).total_seconds() / 86400
            assert r["checks"] == n and 0.79 * step <= days <= 1.21 * step, (reason, n, days)
            assert r["error"] == ("dead" if reason == "unreached" and n >= screen.DEAD_AFTER else reason)
        # a readable answer in between starts the count again
        screen._record_unread(con, "", {"_url": url, "venue_id": "overture/0"}, "no_offers", iso())
        screen._record_unread(con, "", {"_url": url, "venue_id": "overture/0"}, reason, iso())
        assert tuple(con.execute("SELECT error, checks FROM page_watch").fetchone()) == (reason, 1)


def test_a_failing_site_is_judged_by_the_last_pass_and_is_never_out_for_good():
    """Two strikes used to keep a site out of every later run (meta screen:<area> 'failed')."""
    con = fresh([("a.test", BIG), ("q.test", BIG)])
    asked = []

    def read(ids, *a, sites_out=None, **k):
        asked.append(list(ids))
        for v in ids:
            i = v[-1]
            sites_out.append({"url": f"https://{'aq'[int(i)]}.test/", "venue_ids": [v], "code": "f",
                              **({"error": "timeout"} if i == "0" else {"error": lf.NET_BUSY_WHY, "own_wait": True})})
        return {}
    con.execute("INSERT INTO meta VALUES ('screen:x', ?)", (json.dumps({"failed": {"a.test": 2, "q.test": 2}}),))
    con.commit()
    real, discover.read_venue_sites = discover.read_venue_sites, read
    load, screen._load_missing = screen._load_missing, lambda *a: 0
    try:
        with resolver({}):
            st = screen.run(["X"], pools={"X": [{"venue_id": f"overture/{i}", "city": "X"} for i in (0, 1)]}, slug="x")["X"]
    finally:
        discover.read_venue_sites, screen._load_missing = real, load
    assert len(asked) == screen.PASSES and "failed" not in st, (asked, st)
    got = {r["url"]: r["error"] for r in con.execute("SELECT url, error FROM page_watch")}
    assert got == {"https://a.test/": "failed"}, got          # our own queue is no verdict: q.test stays to be read
    why = con.execute("SELECT error FROM fetch_cause WHERE url='https://a.test/'").fetchone()
    assert why and why[0] == "timeout", "no verdict without its reason"


def test_what_the_release_asks_of_each_group():
    """Never: opt-out, robots.txt, "are you human", told to stay away, on any row of the host. After its 30 days: only
    blocked. Once: no stored reason. The rest at once. Undo puts the rows back; the ladder is never touched."""
    from dealfinder.atlas import fetch_cause
    http = lambda st, err=None, **k: {"stage": "http", "status": st, "error": err or f"HTTP {st}", **k}   # noqa: E731
    rows = (("optout", "dead", 10, None), ("rule", "dead", 10, {"stage": "robots", "error": "robots.txt disallows the site"}),
            ("wall", "dead", 10, http(403, challenge="cloudflare")), ("sg", "refused", -1, {"stage": "robots", "error":
             "robots.txt HTTP 202 (sg-captcha challenge)", "challenge": "siteground"}),
            ("told", "refused", -1, http(403, "HTTP 403, asks bots to stay away")), ("other", "dead", 10, None),
            ("wait", "refused", 10, http(403)), ("month", "refused", -1, http(403)), ("ladder", "failed", 10, None),
            ("third", "refused", -1, http(403)),
            ("noreason", "refused", 10, None), ("cap", "robots", 10, {"stage": "robots", "robots": "disallowed_cap",
             "error": "disallowed by robots.txt (over our size cap)"}), ("clean", "dead", 10, None))
    con = fresh([(f"{r[0]}.test", BIG) for r in rows])
    con.execute("INSERT INTO onboarded_area (area_key, name, tiles, last_run_at) VALUES ('big', 'big', ?, ?)",
                (json.dumps([venues.tile_of(*BIG)]), iso(-9)))
    for i, (h, label, days, cause) in enumerate(rows):
        u = f"https://{h}.test/"
        watch.save(con, u, "venue", f"overture/{i}", "screened_none",
                   {"checked_at": iso(days - 30), "status": 0, "norm_v": watch.NORM_V, "error": label}, None)
        con.execute("UPDATE page_watch SET interval_h=?, next_due=? WHERE url=?", (watch.SCREENED_NONE_H, iso(days), u))
        con.execute("DELETE FROM fetch_cause WHERE url=?", (u,))
        if cause:
            fetch_cause.record(con, u, "screen", label, cause=cause)
    fetch_cause.record(con, "https://www.other.test/specials", "refresh", "refused", cause=http(403, "HTTP 403, asks bots to stay away"))
    con.commit()
    out, lf.crawl_rules.opted_out = lf.crawl_rules.opted_out, lambda h, *a: h == "optout.test"
    lf._LADDER.update({"ladder.test": {"level": 1, "at": 1, "until": 2, "status": 403, "why": "HTTP 403", "kind": "refusal"},
                       "third.test": {"level": 3, "at": 1, "until": lf.FOREVER, "status": 403, "why": "HTTP 403", "kind": "refusal"}})
    before = con.execute("SELECT * FROM page_watch ORDER BY url").fetchall()
    ladder = lf.ladder_all()
    log = str(TMP / f"u{_n[0]}.jsonl")
    try:
        with names(up=lambda h: True) as U:
            assert {r["url"][8:-6] for r in U.due(con)} == {"month"}
            due = U.due(con, True)
            assert {r["url"][8:-6] for r in due} == {"month", "noreason", "cap", "clean"}, due
            U.look_up(due)
            assert U.apply(con, due, log)["made_due"] == 4 and lf.ladder_all() == ladder
            U.undo(con, log)
        assert [tuple(r) for r in con.execute("SELECT * FROM page_watch ORDER BY url")] == [tuple(r) for r in before]
        assert lf.ladder_all() == ladder
    finally:
        lf.crawl_rules.opted_out = out
        lf._LADDER.clear()


def test_a_site_made_due_is_read_again():
    con = fresh([("a.test", BIG), ("b.test", BIG), ("c.test", BIG)])
    for i, (h, err, at) in enumerate((("a.test", "unreached", -4), ("b.test", "unreached", -0.1), ("c.test", "failed", -4))):
        screen._record_unread(con, "", {"_url": f"https://{h}/", "venue_id": f"overture/{i}"}, err, iso(at))
    con.commit()
    with names(up=lambda h: True) as U:
        rows = U.due(con)
        assert {r["url"] for r in rows} == {"https://a.test/", "https://c.test/"}, rows
        U.look_up(rows)
        U.apply(con, rows, str(TMP / f"u{_n[0]}.jsonl"))
    assert onboard.screened_keys(con) == {discover._site_key("https://b.test/")}
    todo, _why = screen._pending(con, [{"venue_id": f"overture/{i}"} for i in range(3)], {}, lambda u: None, set())
    assert {p["_url"] for p in todo} == {"https://a.test/", "https://c.test/"}, todo


def test_the_screen_stops_while_known_names_do_not_resolve():
    con = fresh([("a.test", BIG)])
    asked = []
    real, discover.read_venue_sites = discover.read_venue_sites, lambda *a, **k: asked.append(a) or {}
    load, screen._load_missing = screen._load_missing, lambda *a: 0
    try:
        with resolver({}, known=False):
            lf._NAMES.update(at=float("-inf"), ok=False)         # what the last failed lookup found
            st = screen.run(["X"], pools={"X": [{"venue_id": "overture/0", "city": "X"}]}, slug="x")["X"]
    finally:
        discover.read_venue_sites, screen._load_missing = real, load
    assert st["stopped"] == "names_down" and not asked, st
    assert con.execute("SELECT COUNT(*) FROM page_watch").fetchone()[0] == 0
    assert "names_down" in onboard.ALL_STOP


def test_the_state_says_what_is_known():
    assert "unreached" in venue_state.UNREAD_ERRORS and venue_state.WHY_TEXT["unreached"]


# ------------------------------------------------------------------------------------------------ the job
def backlog_db():
    """Sites of a big area, one of a small one, labelled on the old fixed clock, and sites the job must leave alone."""
    hosts = [f"up{i}.test" for i in range(5)] + ["gone.test"]
    other = ["parked.test", "refused.test", "unknown.test", "rule.test"]
    con = fresh([(h, SMALL if h == "up4.test" else BIG) for h in hosts + other])
    ids = {n: v for v, n in con.execute("SELECT venue_id, name FROM venues")}
    for h in hosts + other:
        err = {"parked.test": "parked", "refused.test": "refused", "unknown.test": "refused", "rule.test": "robots",
               "up1.test": "refused", "up2.test": "failed", "up3.test": "script_only"}.get(h, "dead")
        watch.save(con, f"https://{h}/", "venue", ids[h], "screened_none", {"checked_at": iso(-6), "error": err}, None)
        why = {"refused.test": "HTTP 403", "rule.test": "disallowed by robots.txt", "unknown.test": None,
               "up1.test": "robots.txt HTTP 503"}.get(h, "timeout")
        con.execute("DELETE FROM fetch_cause WHERE url=?", (f"https://{h}/",))
        con.execute("INSERT INTO fetch_cause (url, source, stage, status, error) VALUES (?,'screen',?,?,?)",
                    (f"https://{h}/", why and "http", 403 if why == "HTTP 403" else 0, why))
        con.execute("INSERT INTO venue_facts VALUES (?,'site_check','fail:dead','sitecheck',?,'',?)",
                    (ids[h], f"https://{h}/", iso(-6)))
    for k, at in (("big", BIG), ("small", SMALL)):
        con.execute("INSERT INTO onboarded_area (area_key, name, tiles, status, sites, screened, last_run_at) VALUES "
                    "(?,?,?,'complete',10,10,?)", (k, k, json.dumps([venues.tile_of(*at)]), iso(-6)))
    con.commit()
    (TMP / "queue.json").write_text(json.dumps({"built_at": iso(), "venues_est": 0, "sites_est": 0, "areas": 2,
                                                "queue": [{"key": "small", "name": "small", "venues_est": 1, "sites_est": 1},
                                                          {"key": "big", "name": "big", "venues_est": 9, "sites_est": 9}]}))
    return con


@contextlib.contextmanager
def names(up=lambda h: h.startswith("up"), known=lambda: True, reopen=4):
    from dealfinder.atlas import unreached as U
    saved = U.lookup, U.REOPEN_MIN
    U.lookup = lambda h: "yes" if (known() if h in lf.KNOWN_NAMES else up(h)) else "no"
    U.REOPEN_MIN = reopen
    try:
        yield U
    finally:
        U.lookup, U.REOPEN_MIN = saved


def dump(con):
    return {t: sorted(map(tuple, con.execute(f"SELECT * FROM {t}")), key=str) for t in
            ("page_watch", "venue_facts", "meta", "onboarded_area")}


def test_the_backlog_is_made_due_and_undone():
    con = backlog_db()
    before = dump(con)
    with names() as U:
        assert U.due(con) == []                                       # without --backlog: nothing is due yet
        rows = U.due(con, backlog=True)
        assert [r["url"] for r in rows][0] == "https://up4.test/"      # the queue's first area first
        assert {r["url"].split("/")[2] for r in rows} == {f"up{i}.test" for i in range(5)} | {"gone.test", "unknown.test"}
        assert [r["url"] for r in U.due(con, True, areas=["small"])] == ["https://up4.test/"]
        assert U.look_up(rows) is None
        assert dump(con) == before                                    # a dry run writes nothing
        log = str(TMP / f"u{_n[0]}.jsonl")
        out = U.apply(con, rows, log)
        assert (out["made_due"], out["no_such_name"], out["checks_removed"], out["areas_reopened"]) == (5, 2, 5, 1), out
        assert not {discover._site_key(f"https://up{i}.test/") for i in range(5)} & onboard.screened_keys(con)
        assert national.reopened(con) == {"big"} and national.done_areas(con) == {"small"}
        todo, _ = screen._pending(con, [{"venue_id": r["owner"]} for r in rows], {}, lambda u: None, set())
        assert len(todo) == 5 and not any(p["_verdict"] for p in todo), todo
        assert U.due(con, backlog=True) == []                         # run again: nothing is written twice
        got = U.undo(con, log)
        assert got == {"pages": 7, "checks": 5, "areas": 1, "changed_since": 0}, got
    assert dump(con) == before


def test_a_site_on_the_old_clock_is_due_when_its_30_days_are_over():
    con = backlog_db()                                                 # (watch.save counts the 30 days from the write)
    with names() as U:
        assert U.due(con, now=iso(29)) == []
        got = {r["url"].split("/")[2] for r in U.due(con, now=iso(31))}
        assert {"up0.test", "up2.test", "up3.test", "gone.test"} <= got, got
        assert not got & {"parked.test", "rule.test"}, got             # a page that was read, and robots.txt: never


def test_sites_lost_to_redirects_are_made_due_once():
    con = backlog_db()
    for h, err in (("up0.test", "too many redirects"), ("rule.test", "too many redirects")):
        con.execute("UPDATE fetch_cause SET stage='redirects', status=0, error=? WHERE url=?", (err, f"https://{h}/"))
    con.commit()
    before = dump(con)
    with names() as U:
        rows = U.due(con, redirects=True)          # not due yet and on the old clock; a robots rule stays left alone
        assert [r["url"] for r in rows] == ["https://up0.test/"], rows
        U.look_up(rows)
        log = str(TMP / f"u{_n[0]}.jsonl")
        out = U.apply(con, rows, log)
        assert (out["made_due"], out["checks_removed"]) == (1, 1), out
        assert U.due(con, redirects=True) == []
        U.undo(con, log)
    assert dump(con) == before


def test_the_sample_never_asks_a_site_that_refused():
    con = backlog_db()
    asked = []

    @contextlib.asynccontextmanager
    async def factory():
        async def get(url, deadline):
            asked.append(url)
            return verify._P(url, 200, "<title>Up</title>" + "<p>Lunch and dinner every day of the week.</p>" * 9) \
                if "up" in url else verify._P(url, error="timeout")
        yield get
    real, layers._factory = layers._factory, factory
    try:
        with names() as U:
            before = dump(con)["page_watch"]
            line = U.sample(con, 40, seed=1)
            assert U.sample(con, 0) == line, "nothing asked: the last result stays"
    finally:
        layers._factory = real
    # up1 is labelled 'refused': not asked
    assert sorted(asked) == [f"https://{h}.test/" for h in ("gone", "up0", "up2", "up3", "up4")], asked
    assert dump(con)["page_watch"] == before
    real, onboard.resolve = onboard.resolve, lambda *a, **k: type("Everywhere", (), {"covers": lambda self, *p: True})()
    try:
        assert national.coverage(con)["falsely_marked"] == [line]
    finally:
        onboard.resolve = real
    assert "about 4 of 10 with a website" in line and "4 of 5 asked were readable, of 5 marked" in line, line


def test_a_site_that_refused_us_is_left_alone():
    con = backlog_db()
    lf._LADDER["up0.test"] = {"level": 1, "at": 1.0, "until": 2.0, "status": 403, "why": "HTTP 403", "n": 1}   # rest over
    lf._LADDER["up1.test"] = {"level": 0, "at": 1.0, "until": 0, "cleared": 3.0, "status": 403, "n": 1}        # cleared
    for u, days in (("https://www.up2.test/menu", -20), ("https://up3.test/menu", -31)):     # another address of the host
        con.execute("INSERT INTO fetch_cause (url, source, verdict, status, at) VALUES (?,'refresh','refused',403,?)",
                    (u, iso(days)))
    watch.save(con, "https://gone.test/x", "venue", "v", "screened_none", {"checked_at": iso(-2), "error": "robots"}, None)
    con.commit()
    try:
        with names() as U:
            left = []
            rows = U.due(con, True, refused=left)
            assert {r["url"].split("/")[2] for r in rows} == {"up1.test", "up4.test", "unknown.test"}, rows
            # (up3's refusal is 31 days old, its own label 6: it waits for the label's date)
            assert {r["url"].split("/")[2] for r in left} == {"up0.test", "up2.test", "up3.test", "gone.test", "refused.test",
                                                               "rule.test"}, left
    finally:
        lf._LADDER.clear()


def test_an_old_count_is_not_a_strike():
    con = backlog_db()
    con.execute("UPDATE page_watch SET checks=2 WHERE url='https://up0.test/'")
    con.commit()
    with names() as U:
        rows = U.due(con, True)
        U.look_up(rows)
        U.apply(con, rows, str(TMP / f"u{_n[0]}.jsonl"))
        screen._record_unread(con, "", {"_url": "https://up0.test/", "venue_id": "overture/0"}, "unreached", iso())
        r = con.execute("SELECT error, checks FROM page_watch WHERE url='https://up0.test/'").fetchone()
        assert tuple(r) == ("unreached", 1), tuple(r)
        # but the failures counted since stand: a name that resolves and never connects still ends dead
        later = NOW + timedelta(days=4)
        rows = [r for r in U.due(con, now=iso(4)) if "up0" in r["url"]]
        U.look_up(rows)
        U.apply(con, rows, str(TMP / f"u{_n[0]}b.jsonl"), later)
        assert con.execute("SELECT checks FROM page_watch WHERE url='https://up0.test/'").fetchone()[0] == 1


def test_a_strike_needs_a_new_check():
    """The website check's 'unreached' is not reused once the retry is due; other failures are (CHECK_RETRY_S)."""
    con = fresh([("a.test", BIG), ("b.test", BIG), ("c.test", BIG)])
    d = lf.UNREACHED_RETRY_D
    for i, (value, age) in enumerate((("fail:unreached", d + 0.5), ("fail:unreached", d - 0.5), ("fail:dead", d + 0.5))):
        con.execute("INSERT INTO venue_facts VALUES (?,'site_check',?,'sitecheck',?,'',?)",
                    (f"overture/{i}", value, f"https://{'abc'[i]}.test/", iso(-age)))
    con.commit()
    todo, _ = screen._pending(con, [{"venue_id": f"overture/{i}"} for i in range(3)], {}, lambda u: None, set())
    assert [p["_verdict"] for p in todo] == [None, "fail:unreached", "fail:dead"], todo
    assert [r["venue_id"] for r in layers.check_due(con, (30, -120, 45, -70))] == ["overture/0"]


def test_an_unknown_network_is_paced_as_one():
    """The lookup of a site's shared network failed on our side: such requests share one network's slots. Before, they
    had no limit at all."""
    pace, lf.NET_PACE_S = lf.NET_PACE_S, 0.0                        # the cap on requests in flight, not their spacing

    async def go(hosts):
        real, cur, peak = lf.client(), 0, 0

        async def one(h):
            nonlocal cur, peak
            async with lf.net_slot(real, f"https://{h}/", time.monotonic() + 5) as ok:
                assert ok
                cur += 1
                peak = max(peak, cur)
                await asyncio.sleep(0.03)
                cur -= 1
        await asyncio.gather(*(one(h) for h in hosts))
        return peak
    hosts = [f"s{i}.test" for i in range(12)]
    fail = socket.gaierror(socket.EAI_AGAIN, "try again")
    with resolver({h: fail for h in hosts}):
        assert asyncio.run(go(hosts)) == lf.NET_CONCURRENCY
        assert not lf._NET_OF                                      # looked up again next time
        lf._NET_OF[hosts[0]] = (0.0, "198.51.100.0/24")            # an old answer is better than none
        assert asyncio.run(lf._net_key(hosts[0])) == "198.51.100.0/24"
    with resolver({}, known=False):                                # no handles: every name "does not exist"
        assert asyncio.run(go(hosts)) == lf.NET_CONCURRENCY
    with resolver({}):                                             # really no such name: nothing to pace
        assert asyncio.run(lf._net_key("gone.test")) is None
    lf.NET_PACE_S = pace


def test_the_coverage_reports_repair_command_works():
    from collections import Counter
    from dealfinder.atlas import city_health, jobs
    con = backlog_db()
    con.execute("UPDATE onboarded_area SET area_key='census:2' WHERE area_key='small'")
    con.commit()
    cmd = [*city_health.cause("reachable", Counter())[1].split(), "--area", "census:2", "--apply"]      # as report() writes it
    with names():
        assert jobs.main([*cmd, "--no-backup", "--log", str(TMP / f"u{_n[0]}.jsonl")]) == 0
    assert con.execute("SELECT interval_h FROM page_watch WHERE url='https://up4.test/'").fetchone()[0] == 0


def test_an_unknown_area_is_an_error():
    backlog_db()
    from dealfinder.atlas import jobs
    with names():
        assert jobs.main(["unreached", "--backlog", "--area", "nowhere"]) == 2
        assert jobs.main(["unreached", "--backlog", "--area", "small"]) == 0


def test_the_order_comes_from_the_argument_or_the_list_file():
    con = backlog_db()
    from dealfinder.atlas import jobs
    first = lambda rows: rows[0]["area"]                                  # noqa: E731
    lst = TMP / "first.json"
    saved, national.FIRST = national.FIRST, lst
    try:
        with names() as U:
            assert first(U.due(con, True)) == "small"                     # the queue's order
            assert first(U.due(con, True, areas=["big", "small"])) == "big"
            assert first(U.due(con, True, areas=["small", "big"])) == "small"
            # only the entries marked priority, in the file's order; one never onboarded is passed over
            lst.write_text(json.dumps({"areas": [{"key": "census:9"}, {"key": "census:1", "priority": True},
                                                 {"key": "census:2", "priority": True}]}))
            con.execute("UPDATE onboarded_area SET area_key='census:2' WHERE area_key='small'")
            con.commit()
            assert U.priority_areas(con) == ["small"]
            log = str(TMP / f"u{_n[0]}.jsonl")
            assert jobs.main(["unreached", "--backlog", "--priority", "--apply", "--no-backup", "--log", log]) == 0
            # a named area is read again however few its sites (one here, under REOPEN_MIN)
            assert national.reopened(con) == {"census:2"}
            assert {json.loads(x)["url"] for x in open(log) if '"page"' in x} == {"https://up4.test/"}
            lst.write_text("{}")
            assert jobs.main(["unreached", "--backlog", "--priority"]) == 2
    finally:
        national.FIRST = saved


def test_undo_leaves_a_site_read_since():
    con = backlog_db()
    with names() as U:
        rows = U.due(con, True)
        U.look_up(rows)
        log = str(TMP / f"u{_n[0]}.jsonl")
        U.apply(con, rows, log)
        screen._record_unread(con, "", {"_url": "https://up0.test/", "venue_id": "overture/0"}, "no_offers", iso(1))
        assert U.undo(con, log)["changed_since"] == 1
    assert con.execute("SELECT error FROM page_watch WHERE url='https://up0.test/'").fetchone()[0] == "no_offers"


def test_an_area_run_since_is_not_reopened():
    con = backlog_db()
    with names() as U:
        rows = U.due(con, True)
        U.look_up(rows)
        U.apply(con, rows, str(TMP / f"u{_n[0]}.jsonl"))
    con.execute("UPDATE onboarded_area SET last_run_at=?", (iso(1),))
    assert national.reopened(con) == set()


def test_nothing_is_judged_when_known_names_stop_answering():
    con = backlog_db()
    before = dump(con)
    with names(up=lambda h: False, known=lambda: False) as U:
        rows = U.due(con, True)
        assert U.look_up(rows) == "known names do not resolve"
        U.apply(con, rows, str(TMP / f"u{_n[0]}.jsonl"))
    assert dump(con) == before


def test_a_due_site_with_no_name_is_looked_up_for_good():
    con = fresh([("gone.test", BIG)])
    screen._record_unread(con, "", {"_url": "https://gone.test/", "venue_id": "overture/0"}, "unreached", iso(-3.1))
    con.commit()
    con.execute("UPDATE page_watch SET next_due=?", (iso(-1),))
    with names() as U:
        for day, want in ((0, ("unreached", 2)), (3.7, ("dead", 3)), (15, ("dead", 4)), (48, ("dead", 5))):
            rows = U.due(con, now=iso(day))
            assert len(rows) == 1, (day, rows)
            U.look_up(rows)
            U.apply(con, rows, str(TMP / f"u{_n[0]}.jsonl"), NOW + timedelta(days=day))
            assert tuple(con.execute("SELECT error, checks FROM page_watch").fetchone()) == want, day
            assert U.due(con, now=iso(day + 2)) == []


if __name__ == "__main__":
    bad = 0
    for k, f in list(globals().items()):
        if k.startswith("test_") and callable(f):
            try:
                f()
                print("ok  ", k)
            except Exception as e:  # noqa: BLE001
                bad += 1
                print("FAIL", k, type(e).__name__, str(e)[:300])
    sys.exit(bool(bad))
