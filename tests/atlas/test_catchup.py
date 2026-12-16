#!/usr/bin/env python3
"""`jobs catch-up` and the removed pacing limits (2026-11-27; docs/DECISIONS.md "Pacing limits removed").

- A page the refresh carried over (an operator's page-set cap of 0 here) is read by catch-up from the stored body,
  with no request to any site, and decided by the refresh's own page-set code; a second catch-up finds nothing.
- A page whose stored body is not its current version (a later read changed it) waits.
- The page-set trial: 40 page-set reads in all until the owner clears it, then no cap; ATLAS_PAGE_SET_MAX overrides.
- No default spend ceiling, wall or run cap; an operator's hand-set ones still bind.
- modelpool: N workers in flight, the failure guard, the usage-limit stop; dealfinder.llm's back-off on rate limits.

Offline (a socket guard + httpx MockTransport), no model (fake answers), temp DBs, no date dependence.

    .venv/bin/python tests/atlas/test_catchup.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_catchup_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_PAGE_SET", "ATLAS_PAGE_SET_MAX", "ATLAS_UPKEEP_DAILY_USD",
          "ATLAS_UPKEEP_DAILY_STARTS", "ATLAS_MODEL_WORKERS", "ATLAS_PAGE_RAW"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf, llm  # noqa: E402
from dealfinder.atlas import catchup, discover, jobs, modelpool, netguard, page_set as P, refresh, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda snips, label, now, key, second_read=None: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
ANSWER: dict = {"offers": []}
ASKED: list = []


def fake_ask(venue, url, part, today, note=""):
    ASKED.append(url)
    return json.loads(json.dumps(ANSWER)), {"cost_usd": 0.01}


P.ask = fake_ask
URL = "https://lantern.test/specials"


def offer(label, items, windows, quotes, kind="happy_hour", deal_type="happy_hour"):
    return {"label": label, "kind": kind, "deal_type": deal_type,
            "items": [{"name": n, "price": p, "regular_price": None} for n, p in items],
            "windows": [{"days": d, "start": s, "end": e} for d, s, e in windows], "valid_from": None,
            "valid_to": None, "gates": [], "conditions": None, "locations": [], "quotes": quotes}


HH = offer("$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)],
           [([0, 1, 2, 3], "16:00", "18:00"), ([4], "14:00", "19:00")],
           ["happy hour", "monday - thursday 4pm - 6pm", "friday 2pm - 7pm", "$5 drafts, $7 margaritas"])
TACO = offer("Taco Tuesday $2 street tacos", [("street tacos", 2)], [([1], None, None)],
             ["taco tuesday", "$2 street tacos all day"], kind="day_special", deal_type="price_point")
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
        "<p>Friday 2pm - 7pm</p><p>$5 drafts, $7 margaritas</p><h2>Taco Tuesday</h2><p>$2 street tacos all day</p>"
        "<h2>Trivia Night</h2><p>Wednesdays at 8pm</p><p>Our kitchen serves seasonal plates from local farms, with a "
        "raw bar and wood-fired flatbreads. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty, with a dedicated host and a custom menu.</p></main></body></html>")
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                "VALUES ('node/1', 'The Brass Lantern', 'brass lantern', 'bar', 40.7845, -73.9775, ?, "
                "'https://lantern.test/', '442 Amsterdam Ave', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.commit()
    return con


def add_deal(con, did, title, items, days, quote):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'happy_hour', ?, "
                "NULL, NULL, 'confirmed', 'active', '2026-03-01', '2026-03-01', '2026-03-01')",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]), json.dumps(days)))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'lantern.test', 'venue_site', ?, 1, '2026-03-01')", (did, URL, quote))
    con.commit()


class Site:
    def __init__(self, pages):
        self.pages = dict(pages)
        self.log: list[str] = []

    def handler(self, req):
        self.log.append(str(req.url))
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def run(site, **kw):
    real = lf.client

    def client(limits=None, **k):
        k.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **k)
    lf.client = client
    try:
        return refresh.run(due_only=False, **kw)
    finally:
        lf.client = real


def carried_over(con):
    """The page-set read the refresh did not make (cap 0): the page waits with needs_extract and its stored body."""
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], "$2 street tacos all day")
    site = Site({"/specials": PAGE.replace("$5 drafts", "$4 drafts")})
    run(site)
    site.pages["/specials"] = PAGE
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    ASKED.clear()
    out = run(site, page_set_max=0)
    assert ASKED == [] and out["page_set"].get("capped") == 1, out.get("page_set")
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1
    assert P.current_raw(con, URL) and "$5 drafts" in P.current_raw(con, URL)
    return site


# ------------------------------------------------------------------------------------------------ catch-up
def test_catch_up_reads_a_carried_over_page_from_the_store_and_asks_no_site():
    con = fresh()
    site = carried_over(con)
    n_req = len(site.log)
    bl = catchup.backlog(con)
    assert [i["url"] for i in bl["ps"]] == [URL] and bl["ps"][0]["why"] == "needs_extract", bl
    assert jobs.main(["catch-up", "--dry-run"]) == 0
    os.environ["ATLAS_MODEL_WORKERS"] = "8"
    try:
        with netguard.store_only("catch-up", allow_llm=True):
            out = catchup.run(con, do_tiers=False)
    finally:
        os.environ.pop("ATLAS_MODEL_WORKERS", None)
    assert len(site.log) == n_req, "catch-up never asks a site"
    assert out.get("page_set_done") == 1 and len(ASKED) == 1, out
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 0
    t = con.execute("SELECT title, days FROM deals WHERE deal_id='taco'").fetchone()
    assert t[0] == "Taco Tuesday $2 street tacos, Tue" and json.loads(t[1]) == [1], tuple(t)
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status='active' AND title LIKE '$5 drafts%'").fetchone()[0] == 1
    assert P.trial_state(con)["cleared"], "(review of #84) no trial record: cleared by the 2026-11-27 A/B, not counted"
    # the lock is released, and a second catch-up finds nothing left
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k='refresh:lock'").fetchone()[0] == 0
    ASKED.clear()
    again = catchup.run(con, do_tiers=False)
    assert ASKED == [] and again["stopped"] == "nothing left" and again["pages"] == 0, again
    # the same through the command (the store-only guard with model calls allowed)
    assert jobs.main(["catch-up", "--no-tiers"]) == 0


def test_catch_up_waits_when_the_stored_body_is_not_the_current_version():
    con = fresh()
    carried_over(con)
    con.execute("UPDATE page_watch SET page_hash='a-newer-read' WHERE url=?", (URL,))
    con.commit()
    bl = catchup.backlog(con)
    assert bl["ps"] == [] and bl["waiting"] == {"page_changed_since": 1}, bl
    ASKED.clear()
    out = catchup.run(con, do_tiers=False)
    assert ASKED == [] and out["stopped"] == "nothing left", out
    assert con.execute("SELECT days FROM deals WHERE deal_id='taco'").fetchone()[0] == "[2]"


def test_catch_up_waits_for_a_running_refresh_before_it_writes():
    con = fresh()
    carried_over(con)
    from dealfinder.atlas import watch
    assert watch._lock(con, "refresh:lock")             # a refresh is running (another process)
    ASKED.clear()
    out = catchup.run(con, do_tiers=False, lock_wait_s=0.0)
    assert out["stopped"] == "a refresh held refresh:lock past the wait", out
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1, "nothing written"
    con.execute("DELETE FROM meta WHERE k='refresh:lock'")
    con.commit()


def test_a_refresh_waits_for_a_catch_up_write_window():
    con = fresh()
    from dealfinder.atlas import watch
    assert watch._lock(con, "refresh:lock", by="catch-up")
    t0 = time.monotonic()

    def release():
        time.sleep(0.5)
        c = store.connect()
        c.execute("DELETE FROM meta WHERE k='refresh:lock'")
        c.commit()
    th = threading.Thread(target=release)
    th.start()
    assert refresh.take_lock(con, wait_s=10)
    th.join()
    assert time.monotonic() - t0 >= 0.4
    con.execute("DELETE FROM meta WHERE k='refresh:lock'")
    con.commit()
    assert watch._lock(con, "refresh:lock")                       # a refresh's own lock: no wait for it
    assert not refresh.take_lock(con, wait_s=10)
    con.execute("DELETE FROM meta WHERE k='refresh:lock'")
    con.commit()


# ------------------------------------------------------------------------------------------------ the trial
def test_the_page_set_trial_is_cleared_by_default_and_can_be_armed_for_40_reads_in_all():
    """(review of #84) The 2026-11-27 blind A/B is the evidence the review of #81's gate asked for: a store with no
    trial record has no page-set cap. `--arm` starts a new one-time trial (a model change): 40 reads in all, then 0
    until `--clear`."""
    con = fresh()
    assert P.max_pages(con) is None and P.trial_state(con)["cleared"] and "84.9%" in P.trial_state(con)["note"]
    P.trial_count(con)
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k=?", (P.TRIAL_KEY,)).fetchone()[0] == 0, "nothing counted"
    assert jobs.main(["page-set-trial", "--arm"]) == 2, "--arm needs a note"
    P.trial_arm(con, "owner", "model change: sonnet 5.5 -> 6")
    assert P.max_pages(con) == 40
    for _ in range(39):
        P.trial_count(con)
    assert P.max_pages(con) == 1
    P.trial_count(con)
    assert P.max_pages(con) == 0, "the trial is used: pages wait for the owner's blind read"
    assert jobs.main(["page-set-trial", "--clear"]) == 2, "--clear needs a note"
    P.trial_clear(con, "owner", "blind read of the 40 passed")
    assert P.max_pages(con) is None
    P.trial_count(con)
    assert P.trial_state(con)["read"] == 40
    os.environ["ATLAS_PAGE_SET_MAX"] = "5"
    try:
        assert P.max_pages(con) == 5, "an operator's per-run bound overrides"
    finally:
        os.environ.pop("ATLAS_PAGE_SET_MAX")


# ------------------------------------------------------------------------------------------------ review of #84
OLD_PAGE = PAGE.replace("<h2>Trivia", "<p>Sunday $3 well drinks</p><h2>Trivia")


def _first_absence(con):
    """'old' left out by a page-set read (held, first absence), its body stored; the miss moved 21 h back."""
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], "$2 street tacos all day")
    add_deal(con, "old", "$3 well drinks, Sun", [("well drinks", 3)], [6], "sunday $3 well drinks")
    site = Site({"/specials": OLD_PAGE.replace("$5 drafts", "$4 drafts")})
    run(site)
    site.pages["/specials"] = PAGE
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    run(site)
    r = con.execute("SELECT how, verdict, misses FROM deal_refresh WHERE deal_id='old'").fetchone()
    assert tuple(r) == (P.ABSENT_HOW, "absent", 1), tuple(r)
    then = (datetime.now(timezone.utc) - timedelta(hours=refresh.MISS_GAP_H + 1)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()
    return site, then


def test_catch_up_never_retires_on_a_body_the_site_has_not_shown_since_the_first_absence():
    """(review of #84) The two-absence rule is two looks at the SITE a gap apart. A stored body last confirmed at the
    first absence is not a second look, however late catch-up reads it: no second read is due. Once a later fetch
    confirmed the same version after the gap, catch-up's second read retires."""
    con = fresh()
    site, then = _first_absence(con)
    h = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (URL,)).fetchone()[0]

    def waiting(checked_at):
        # the body as a refresh stored it, the page still waiting for a reading (its own call failed)
        con.execute("UPDATE page_watch SET checked_at=?, needs_extract=1 WHERE url=?", (checked_at, URL))
        P.save_raw(con, URL, "node/1", PAGE, h, checked_at)
        con.commit()
    # 1. the body the site last showed at the first absence: no second read is due, and a reading of it (it waits
    #    with needs_extract) is dated then, so the second absence is no later than the first: held, not retired
    waiting(then)
    bl = catchup.backlog(con)
    assert [(i["url"], i["why"]) for i in bl["ps"]] == [(URL, "needs_extract")], bl
    assert not catchup._second_read_due(refresh._linked(con)[URL][0] if refresh._linked(con)[URL][0]["deal_id"] == "old"
                                        else refresh._linked(con)[URL][1], then)
    ASKED.clear()
    out = catchup.run(con, do_tiers=False)
    assert ASKED and con.execute("SELECT status FROM deals WHERE deal_id='old'").fetchone()[0] == "active", out
    # 2. a later fetch showed the same version after the gap: the second read retires
    waiting(datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con.execute("UPDATE page_watch SET needs_extract=0 WHERE url=?", (URL,))
    con.commit()
    bl = catchup.backlog(con)
    assert [(i["url"], i["why"]) for i in bl["ps"]] == [(URL, "second_read")], bl
    n_req = len(site.log)
    with netguard.store_only("catch-up", allow_llm=True):
        out = catchup.run(con, do_tiers=False)
    assert len(site.log) == n_req and out.get("page_set_done") == 1, out
    assert con.execute("SELECT status FROM deals WHERE deal_id='old'").fetchone()[0] == "expired"


def test_the_rolling_step_reads_a_list_only_on_the_venues_own_day():
    """(review of #84) A San Diego list read at 20:00 local (04:00 UTC the next day) is that local day's list: read by
    catch-up until local midnight, not after, though the UTC date is the same."""
    con = fresh()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/sd', 'Harbor Tap', 'harbor tap', 'bar', 32.7157, -117.1611, ?, 'https://harbor.test/', 'osm')",
                (store.cell_of(32.7157, -117.1611),))
    u = "https://harbor.test/specials"
    con.execute("INSERT INTO page_watch (url, scope, owner, page_hash, checked_at) VALUES (?, 'venue', 'node/sd', "
                "'h1', '2026-01-10T04:00:00+00:00')", (u,))
    con.execute("INSERT INTO rolling_page (url, owner, kind) VALUES (?, 'node/sd', 'list')", (u,))
    P.save_raw(con, u, "node/sd", "<html><body>list</body></html>", "h1", "2026-01-10T04:00:00+00:00")
    con.commit()
    real = catchup._now
    try:
        for read, now, want in (
                ("2026-01-10T04:00:00+00:00", "2026-01-10T07:30:00+00:00", 1),  # read 20:00 Jan 9 local, now 23:30
                ("2026-01-10T04:00:00+00:00", "2026-01-10T09:00:00+00:00", 0),  # now 01:00 Jan 10: same UTC date
                ("2026-01-09T06:00:00+00:00", "2026-01-09T20:00:00+00:00", 0)):  # read 22:00 Jan 8, now noon Jan 9
            con.execute("UPDATE page_raw SET read_at=? WHERE url=?", (read, u))
            t = datetime.fromisoformat(now)
            catchup._now = lambda t=t: t
            got = catchup._rolling_items(con, t, set())
            assert len(got) == want, (now, got)
    finally:
        catchup._now = real


def test_loop_sleeps_when_idle_and_stops_on_the_usage_limit_without_spinning():
    con = fresh()
    slept = []
    real_sleep = catchup.time.sleep
    catchup.time.sleep = lambda s: slept.append(s)
    try:
        out = catchup.run(con, do_tiers=False, loop=True, idle_s=300, max_idle=3)
    finally:
        catchup.time.sleep = real_sleep
    assert out["stopped"] == "idle limit (tests)" and slept == [300, 300, 300], (out, slept)
    # the usage limit: the first failed answer stops the run, loop or not; the pages stay for the next one
    con = fresh()
    carried_over(con)
    calls = []

    def limited(venue, url, part, today, note=""):
        calls.append(url)
        return None, {"error": "LLMError: usage_limit: You've hit your limit · resets 5pm (America/New_York)"}
    saved = P.ask
    P.ask = limited
    try:
        out = catchup.run(con, do_tiers=False, loop=True, idle_s=0.01, max_idle=2)
    finally:
        P.ask = saved
    assert out["stopped"].startswith("model usage limit reached") and len(calls) == 1, (out, calls)
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1


def test_a_page_with_nothing_to_change_does_not_keep_a_one_off_run_going():
    """(review of #84) A rolling list page waiting with needs_extract (catch-up leaves it to the parser) used to be
    taken again every pass: a one-off run never ended."""
    con = fresh()
    carried_over(con)
    real = catchup._prepare

    def as_list(c, item):
        p = real(c, item)
        if p:
            p.pop("gate", None)
            p["skip_rolling_list"] = True
        return p
    catchup._prepare = as_list
    try:
        out = catchup.run(con, do_tiers=False)
    finally:
        catchup._prepare = real
    assert out["stopped"] == "nothing left" and out["pages"] == 1 and out.get("skipped_rolling_list") == 1, out


def test_a_waiting_job_asks_catch_up_to_yield_and_an_onboarding_does_not_fail_on_its_window():
    from dealfinder.atlas import onboard, watch
    con = fresh()
    assert watch._lock(con, "refresh:lock", by="catch-up")
    seen = []

    def catch_up_side():
        # catch-up's side, between two pages: a want from another job -> it yields (here: releases its window)
        for _ in range(100):
            c = store.connect()
            if c.execute("SELECT 1 FROM meta WHERE k=?", (refresh.WANT_KEY,)).fetchone():
                seen.append("want")
                c.execute("DELETE FROM meta WHERE k='refresh:lock'")
                c.commit()
                return
            time.sleep(0.02)
    th = threading.Thread(target=catch_up_side)
    th.start()
    assert refresh.take_lock(con, wait_s=10)
    th.join()
    assert seen == ["want"] and not con.execute("SELECT 1 FROM meta WHERE k=?", (refresh.WANT_KEY,)).fetchone()
    refresh.release_lock(con)
    # catch-up never takes the window while another live process wants the lock
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (refresh.WANT_KEY, json.dumps({"pid": 1, "at": "x"})))
    con.commit()
    assert catchup._wanted_by_other(con) and not catchup._write_lock(con, 0.0)
    con.execute("DELETE FROM meta WHERE k=?", (refresh.WANT_KEY,))
    con.commit()
    # an onboarding beside a catch-up window: waits up to CATCHUP_WAIT_S, then starts (catch-up fetches nothing)
    assert watch._lock(con, "refresh:lock", by="catch-up")
    saved, saved_lock = onboard.CATCHUP_WAIT_S, onboard.LOCK
    onboard.CATCHUP_WAIT_S = 0.3
    onboard.LOCK = TMP / ".morning.lock"
    try:
        t0 = time.monotonic()
        with onboard.morning_lock(con):
            pass
        assert 0.25 <= time.monotonic() - t0 < 5
        con.execute("DELETE FROM meta WHERE k='refresh:lock'")
        con.commit()
        assert watch._lock(con, "refresh:lock")                  # a refresh's own lock: Busy at once
        try:
            with onboard.morning_lock(con):
                raise AssertionError("an onboarding started beside a refresh")
        except onboard.Busy:
            pass
    finally:
        onboard.CATCHUP_WAIT_S, onboard.LOCK = saved, saved_lock
        refresh.release_lock(con)
    # a lock whose process is gone is taken over at once
    con.execute("INSERT OR REPLACE INTO meta VALUES ('refresh:lock', ?)",
                (json.dumps({"at": store.now_iso(), "pid": 2 ** 22 + 12345}),))
    con.commit()
    assert refresh.take_lock(con, wait_s=0)
    refresh.release_lock(con)


def test_one_catch_up_at_a_time():
    """(review of #84) The morning script's catch-up step beside a live `--loop` would ask for the same pages twice."""
    con = fresh()
    carried_over(con)
    con.execute("INSERT OR REPLACE INTO meta VALUES ('catchup:running', ?)", (json.dumps({"pid": 1, "loop": True}),))
    con.commit()
    ASKED.clear()
    out = catchup.run(con, do_tiers=False)
    assert out["stopped"].startswith("another catch-up is running") and ASKED == [], out
    con.execute("UPDATE meta SET v=? WHERE k='catchup:running'", (json.dumps({"pid": 2 ** 22 + 12345}),))
    con.commit()
    out = catchup.run(con, do_tiers=False)                 # a crashed loop's record: ignored
    assert out.get("page_set_done") == 1, out
    assert not con.execute("SELECT 1 FROM meta WHERE k='catchup:running'").fetchone()


def _row_the_read_leaves_alone(con):
    """The review of #95's loop (C41): a row deal_refresh links to URL, held as a first page-set absence a gap ago,
    that URL's read never judges, so catch-up's own query (_LINKED_SQL) keeps "a second read due" after every read.
    In the review's harness the row was in the rolling parser's skip list (refresh._page leaves such rows out of the
    due rule, catch-up did not); here its evidence is on another page (page_set.page_rows leaves it out): the same
    effect. The page's body is stored, current and confirmed now; nothing else waits."""
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], "$2 street tacos all day")
    site = Site({"/specials": PAGE})
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    run(site)
    old = (datetime.now(timezone.utc) - timedelta(hours=refresh.MISS_GAP_H + 5)).isoformat(timespec="seconds")
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, trust, status, first_seen, "
                "last_checked, last_confirmed) VALUES ('ghost', 'venue', 'node/1', '$6 wings, Mon', '[]', 'price_point', "
                "'[0]', 'confirmed', 'active', '2026-03-01', '2026-03-01', '2026-03-01')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES ('ghost', "
                "'https://lantern.test/menu', 'lantern.test', 'venue_site', 'monday $6 wings', 1, '2026-03-01')")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at, verdict_at) "
                "VALUES ('ghost', ?, 'absent', ?, 1, ?, ?, ?)", (URL, P.ABSENT_HOW, old, old, old))
    h = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (URL,)).fetchone()[0]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute("UPDATE page_watch SET checked_at=?, needs_extract=0 WHERE url=?", (now, URL))
    P.save_raw(con, URL, "node/1", PAGE, h, now)
    con.commit()
    assert [(i["url"], i["why"]) for i in catchup.backlog(con)["ps"]] == [(URL, "second_read")]
    return h


def _store_body_again(con, h):
    """The end of a run prunes the decided page's body (page_set.prune_raw); a later refresh stores it anew."""
    P.save_raw(con, URL, "node/1", PAGE, h, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con.commit()


def test_a_page_is_read_at_most_once_per_catch_up_run():
    """(C41, review of #95) The read leaves 'ghost' alone, so the page stays "second read due": main read it again on
    every pass (506 times in the review's harness). Now: one read a run. The end of the run prunes the body, so the
    next run reads nothing; with the body stored again (a later refresh) a new run reads it once more, and
    --all-pages the same."""
    con = fresh()
    h = _row_the_read_leaves_alone(con)
    ASKED.clear()
    with netguard.store_only("catch-up", allow_llm=True):
        out = catchup.run(con, do_tiers=False, max_pages=20)   # the bound keeps main's loop finite here
    assert ASKED == [URL] and out["pages"] == 1 and out["stopped"] == "nothing left", (len(ASKED), out)
    assert tuple(con.execute("SELECT status, misses FROM deals JOIN deal_refresh USING(deal_id) WHERE deal_id='ghost'"
                             ).fetchone()) == ("active", 1), "the row the read leaves alone is left alone"
    assert P.current_raw(con, URL) is None, "pruned at the end of the run"
    ASKED.clear()
    assert catchup.run(con, do_tiers=False, max_pages=20)["pages"] == 0 and ASKED == []
    for kw in ({}, {"all_pages": True}):
        _store_body_again(con, h)
        ASKED.clear()
        out = catchup.run(con, do_tiers=False, max_pages=20, **kw)
        assert out["pages"] == 1 and ASKED == [URL], (kw, len(ASKED), out)


def test_loop_reads_a_page_again_only_when_its_stored_body_changed():
    """(C41) `--loop`: at most once per pass, and never again at the same stored body hash however many passes; a
    new body (a refresh stored a newer read of the page) is read once."""
    con = fresh()
    h = _row_the_read_leaves_alone(con)
    ASKED.clear()
    slept = []
    real_sleep = catchup.time.sleep

    def sleep(s):
        slept.append(s)
        if len(slept) == 2:          # between two idle passes, a refresh stores a newer read of the page
            c = store.connect()
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            c.execute("UPDATE page_watch SET page_hash=?, checked_at=? WHERE url=?", (h + "-2", now, URL))
            P.save_raw(c, URL, "node/1", PAGE.replace("Trivia Night", "Quiz Night"), h + "-2", now)
            c.commit()
    catchup.time.sleep = sleep
    try:
        with netguard.store_only("catch-up", allow_llm=True):
            out = catchup.run(con, do_tiers=False, loop=True, idle_s=0, max_idle=4, max_pages=20)
    finally:
        catchup.time.sleep = real_sleep
    assert ASKED == [URL, URL] and out["pages"] == 2 and out["stopped"] == "idle limit (tests)", (len(ASKED), out)
    assert out["passes"] == 2 and len(slept) == 4, out


def test_review96_a_failed_read_gets_one_retry_in_the_run_and_no_more():
    """(review of #96) A transient failure (a timeout, a malformed answer) is tried once more in the same run, so the
    page does not wait a day for the next refresh; a page that keeps failing is read exactly FAILED_TRIES (2) times a
    run, also in --loop at the same body; a call that raises counts as a failed read; ATLAS_MODEL_FAIL_STOP still
    stops the run."""
    def with_ask(fn, **kw):
        saved = P.ask
        P.ask = fn
        try:
            with netguard.store_only("catch-up", allow_llm=True):
                return catchup.run(con, do_tiers=False, **kw)
        finally:
            P.ask = saved
    # transient: the first answer fails, the retry decides the page
    con = fresh()
    carried_over(con)
    calls = []

    def flaky(venue, url, part, today, note=""):
        calls.append(url)
        if len(calls) == 1:
            return None, {"error": "TimeoutExpired: stub"}
        return fake_ask(venue, url, part, today, note)
    out = with_ask(flaky)
    assert calls == [URL, URL] and out.get("page_set_done") == 1, (calls, out)
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 0
    # always failing: exactly two reads, one-off and --loop alike
    for kw in ({}, {"loop": True, "idle_s": 0, "max_idle": 3}):
        con = fresh()
        carried_over(con)
        calls.clear()
        out = with_ask(lambda *a, **k: (calls.append(URL), (None, {"error": "no offers list"}))[1], **kw)
        assert calls == [URL, URL], (kw, calls, out)
        assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1
    # a call that raises: two tries, then left
    con = fresh()
    carried_over(con)
    calls.clear()
    saved_read = P.read

    def boom(*a, **k):
        calls.append(URL)
        raise RuntimeError("stub crash in the call")
    P.read = boom
    try:
        out = with_ask(fake_ask)
    finally:
        P.read = saved_read
    assert calls == [URL, URL], (calls, out)
    # the fail-stop guard still stops a job (limit 1: the first failure stops it, no retry is started)
    con = fresh()
    carried_over(con)
    calls.clear()
    os.environ["ATLAS_MODEL_FAIL_STOP"] = "1"
    try:
        out = with_ask(lambda *a, **k: (calls.append(URL), (None, {"error": "no offers list"}))[1])
    finally:
        os.environ.pop("ATLAS_MODEL_FAIL_STOP", None)
    assert calls == [URL] and "ATLAS_MODEL_FAIL_STOP" in str(out["stopped"]), (calls, out)


def test_the_lock_heartbeat_keeps_a_long_job_fresh():
    from dealfinder.atlas import watch
    con = fresh()
    with refresh.held_lock(con, by="rescreen") as ok:
        assert ok
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(timespec="seconds")
        v = refresh.lock_holder(con)
        con.execute("UPDATE meta SET v=? WHERE k='refresh:lock'", (json.dumps({**v, "at": old}),))
        con.commit()
        with refresh.LockBeat(every=0.05):
            time.sleep(0.3)
        assert refresh.lock_holder(con)["at"] > old
        assert not watch._lock(con, "refresh:lock", stale_s=refresh.LOCK_STALE_S, by="catch-up")
    assert refresh.lock_holder(con) is None, "released"


def test_stored_bodies_are_pruned_when_superseded_or_unconfirmed_for_72_h():
    con = fresh()
    carried_over(con)
    assert con.execute("SELECT COUNT(*) FROM page_raw").fetchone()[0] == 1
    assert P.prune_raw(con) == 0
    old = (datetime.now(timezone.utc) - timedelta(hours=P.RAW_KEEP_H + 1)).isoformat(timespec="seconds")
    con.execute("UPDATE page_watch SET checked_at=? WHERE url=?", (old, URL))
    assert P.prune_raw(con) == 1 and con.execute("SELECT COUNT(*) FROM page_raw").fetchone()[0] == 0
    con.execute("UPDATE page_watch SET checked_at=? WHERE url=?", (store.now_iso(), URL))
    P.save_raw(con, URL, "node/1", PAGE, "some-old-version", store.now_iso())
    assert P.prune_raw(con) == 1, "a version the page no longer has"
    # nothing left to read (extracted, no open re-read): dropped; a waiting page's body is kept
    h = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (URL,)).fetchone()[0]
    P.save_raw(con, URL, "node/1", PAGE, h, store.now_iso())
    assert P.prune_raw(con) == 0, "needs_extract: kept"
    con.execute("UPDATE page_watch SET needs_extract=0 WHERE url=?", (URL,))
    assert P.prune_raw(con) == 1, "decided: dropped"
    # a rolling list read today is kept for catch-up's rolling step
    P.save_raw(con, URL, "node/1", PAGE, h, store.now_iso())
    con.execute("INSERT INTO rolling_page (url, owner, kind) VALUES (?, 'node/1', 'list')", (URL,))
    assert P.prune_raw(con) == 0


def test_usage_limit_wordings_of_the_cli_stop_and_model_text_never_does():
    for msg in ("Claude AI usage limit reached|1764280800", "5-hour limit reached ∙ resets 3pm",
                "Weekly limit reached · resets Mon 9am", "You've hit your limit · resets 5pm (America/New_York)",
                "Session limit reached", "You're out of extra usage"):
        assert llm._rate_kind(llm.LLMError(f"success: {msg}")) == "usage", msg
    for msg in ("API Error: 429 rate_limit_error", "Overloaded", "Rate limit reached for requests",
                "You have reached your rate limit"):
        assert llm._rate_kind(llm.LLMError(msg)) == "rate", msg
    # an off-schema answer carries the page's own words: never a limit
    assert llm._rate_kind(llm.AnswerError("success: Happy hour resets at 5pm; usage limit 2 per guest")) is None
    assert issubclass(llm.AnswerError, llm.LLMError)


# ------------------------------------------------------------------------------------------------ no pacing caps
def test_no_default_spend_ceiling_wall_or_run_cap_and_hand_set_ones_bind():
    from dealfinder.atlas import chain_offers, onboard, refresh_audit, rescreen, siblings, site_pages, watch
    assert jobs.UPKEEP_DAILY_USD is None and jobs.UPKEEP_DAILY_STARTS is None
    inf = float("inf")
    assert refresh.RUN_USD == inf and refresh.MAX_RUN_S == inf and refresh.HELD_REREAD_CAP is None
    assert refresh.SUBPAGE_RUN_CAP == inf and site_pages.RUN_CAP == inf and siblings.FETCH_RUN_CAP == inf
    assert watch.MAX_RUN_S == inf and onboard.RUN_USD == inf and onboard.STOP_AT is None
    assert refresh_audit.RUN_USD == inf and P.MAX_CHUNKS is None
    cfg = rescreen.settings()
    assert cfg["max_requests"] == inf and cfg["wall_s"] == inf and cfg["usd"] == inf and rescreen.SITES_MAX == inf
    import inspect
    sig = inspect.signature(chain_offers.review).parameters
    assert sig["max_items"].default is None and sig["usd"].default is None
    con = fresh()
    day = jobs._now().date().isoformat()
    jobs.record_upkeep_spend(con, "x", 500.0)
    assert jobs.upkeep_room(con, start=True) is None, "no ceiling: $500 spent today is bookkeeping"
    jobs.UPKEEP_DAILY_USD = 100.0
    try:
        assert "ceiling" in jobs.upkeep_room(con)
    finally:
        jobs.UPKEEP_DAILY_USD = None
    assert jobs.status()["upkeep"]["day_ceiling_usd"] is None
    assert round(jobs.spend_by_day(con, upkeep=True)[day], 2) == 500.0


def test_the_server_rate_limits_apply_in_public_mode_only():
    from dealfinder import serve
    local = serve.Harden(lambda *a: None, public=False, token=None, hosts={"testserver"})
    assert local.bucket is None and local.all is None
    assert serve.bind_error("0.0.0.0", public=False, token=None), "the private server still refuses a LAN bind"
    os.environ["HOST"] = "0.0.0.0"          # (review of #84) a private server on another address (with a token)
    try:
        lan = serve.Harden(lambda *a: None, public=False, token="t", hosts={"testserver"})
        assert lan.bucket.burst == 60 and lan.all.burst == 600
    finally:
        os.environ.pop("HOST")
    pub = serve.Harden(lambda *a: None, public=True, token=None)
    assert pub.bucket.burst == 60 and pub.all.burst == 600
    hand = serve.Harden(lambda *a: None, rate_per_min=5, public=False, token=None, hosts={"testserver"})
    assert hand.bucket.burst == 5


# ------------------------------------------------------------------------------------------------ model calls
def test_modelpool_keeps_n_calls_in_flight_and_the_guard_stops_a_failing_loop():
    live, peak = [0], [0]
    lock = threading.Lock()

    def call(i):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= 1
        return i * 2
    assert modelpool.map_calls(call, list(range(24)), 8) == [i * 2 for i in range(24)]
    assert peak[0] == 8, peak
    g = modelpool.Guard(limit=3)
    seen = []

    def bad(i):
        seen.append(i)
        g.fail("LLMError: malformed")
        return None
    modelpool.map_calls(bad, list(range(50)), 1, guard=g)
    assert g.stopped and len(seen) == 3, (g.stopped, len(seen))
    g2 = modelpool.Guard(limit=3)
    g2.fail("x")
    g2.fail("x")
    g2.ok()
    g2.fail("x")
    assert not g2.stopped, "a success resets the run"
    g2.fail("usage_limit: Claude AI usage limit reached")
    assert g2.stopped and "usage limit" in g2.stopped


def test_llm_backs_off_on_rate_limits_and_stops_on_the_usage_limit():
    slept = []
    calls = [0]

    def flaky():
        calls[0] += 1
        if calls[0] < 3:
            raise llm.LLMError("error_during_execution: API Error: 429 rate_limit_error")
        return {"ok": True}
    saved = llm.BACKOFF_S
    llm.BACKOFF_S = 0.01
    llm._pause["until"] = 0.0
    try:
        assert llm._call_with_backoff(flaky, sleep=lambda s: slept.append(s)) == {"ok": True}
        assert calls[0] == 3
        try:
            llm._call_with_backoff(lambda: (_ for _ in ()).throw(llm.LLMError(
                "Claude AI usage limit reached|1764280800")), sleep=lambda s: None)
        except llm.LLMError as e:
            assert str(e).startswith("usage_limit"), e
        else:
            raise AssertionError("the usage limit is not waited out")
        try:
            llm._call_with_backoff(lambda: (_ for _ in ()).throw(llm.LLMError("refusal")), sleep=lambda s: None)
        except llm.LLMError as e:
            assert str(e) == "refusal"
        else:
            raise AssertionError("an ordinary error is raised at once")
    finally:
        llm.BACKOFF_S = saved
        llm._pause["until"] = 0.0
        llm.reset_usage_limit()         # (2026-12-06) the limit met above is remembered by the process
    # and the test-mode refusal still comes first: no model call from a test, back-off or not
    try:
        llm.extract("x", {"type": "object"})
    except llm.LLMError as e:
        assert "disabled" in str(e)
    else:
        raise AssertionError("a test reached the model")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
