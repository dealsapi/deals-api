#!/usr/bin/env python3
"""Read on ask (atlas/ask_read.py): which venues an ask queues, the bounds, the answer's note, the lock it waits for,
the read's bookkeeping, and the next ask serving what the read stored. Offline: a temp store, the map layer stubbed,
the screen stubbed (no fetch), no model (tests/atlas/_nomodel.py).

  .venv/bin/python tests/atlas/test_ask_read.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import json
import os
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-ask-read-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
for k in ("DEALFINDER_PUBLIC", "ATLAS_VENUE_STATES", "ATLAS_DEMAND_LOG", "ATLAS_ASK_READ", "ATLAS_REPLAY"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

venues_stub = types.ModuleType("dealfinder.atlas.venues")
venues_stub.tz_of = lambda lat, lon: "America/Denver"
venues_stub.area_label = lambda lat, lon: "Testville, CO"
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: "Testville, CO"
venues_stub.geocode_place = lambda text: None
venues_stub.ROOT = ROOT
venues_stub.AMENITIES, venues_stub.CRAFTS = ("bar", "pub", "restaurant", "cafe", "fast_food"), ("brewery",)  # onboard
sys.modules["dealfinder.atlas.venues"] = venues_stub

from dealfinder import public as PUB  # noqa: E402
from dealfinder.atlas import ask_read as AR, onboard, ontology as ONT, rank as R, refresh, rescreen, screen  # noqa: E402
from dealfinder.atlas import search as S, store, venue_state as VS  # noqa: E402

ONT.holiday_on = lambda day: None
P = (39.7000, -104.9000)
con = store.connect()
_n = [0]
TODAY = datetime.now(timezone.utc)
DAY = lambda d: (TODAY - timedelta(days=d)).isoformat(timespec="seconds")  # noqa: E731


def venue(north_m, name, website=None, brand=None, amenity="bar"):
    _n[0] += 1
    lat, lon = P[0] + north_m / 111_000, P[1]
    vid = f"node/{_n[0]}"
    con.execute("INSERT INTO venues (venue_id,name,norm_name,brand_key,amenity,lat,lon,cell,website,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'osm',?)", (vid, name, store.norm(name), brand, amenity, lat, lon,
                                                       store.cell_of(lat, lon), website, store.now_iso()))
    return vid


def deal(vid, title, host):
    d = {"scope": "venue", "venue_id": vid, "title": title, "deal_type": "happy_hour", "start_time": "16:00",
         "end_time": "19:00", "trust": "confirmed"}
    d["value"] = R.value_of({**d, "gates": []})
    ev = [{"url": f"https://{host}/specials", "host": host, "kind": "venue_site", "quote": title,
           "page_confirmed": True, "source_date": "2026-12-01"}]
    return store.upsert_deal(con, d, {"daypart": ["happy_hour"], "category": ["drinks"]}, ev)


def watch(url, outcome, owner, error=None, days=3):
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                (url, "venue", owner, outcome, error, DAY(days)))


IDS = {}
IDS["served"] = venue(100, "Served Bar", "https://served.example")
deal(IDS["served"], "$5 drafts and $6 wells", "served.example")
watch("https://served.example/", "unchanged_hash", IDS["served"], days=1)
IDS["unread"] = venue(150, "Unread Tavern", "https://unread.example")
IDS["old_none"] = venue(200, "Old Quiet Pub", "https://oldquiet.example")
watch("https://oldquiet.example/", "screened_none", IDS["old_none"], "no_offers", days=40)
IDS["new_none"] = venue(250, "New Quiet Pub", "https://newquiet.example")
watch("https://newquiet.example/", "screened_none", IDS["new_none"], "no_offers", days=10)
IDS["refused"] = venue(300, "Fortress Bar", "https://fortress.example")
watch("https://fortress.example/", "screened_none", IDS["refused"], "refused", days=60)
IDS["failed"] = venue(320, "Flaky Grill", "https://flaky.example")
watch("https://flaky.example/", "screened_none", IDS["failed"], "failed", days=45)
IDS["branch"] = venue(340, "McDonald's", "https://mcdonalds.example", brand="mcd", amenity="fast_food")
IDS["noweb"] = venue(360, "Corner Cafe", amenity="cafe")
IDS["social"] = venue(380, "Insta Bar", "https://www.instagram.com/instabar")
IDS["far_unread"] = venue(2500, "Far Unread Saloon", "https://farunread.example")
IDS["named"] = venue(2600, "Zebra Lounge", "https://zebralounge.example")
watch("https://zebralounge.example/", "screened_none", IDS["named"], "no_offers", days=10)
con.commit()

onboard._NATIONAL[("mcd", "https://mcdonalds.example", "read")] = True   # a national chain (discover.is_national), as on the live store
STARTED = []
AR._start = lambda: STARTED.append(1)            # no worker thread unless a test starts one


def reset(serving=True):
    with AR._cond:
        AR._queue.clear()
        AR._running.clear()
        AR._tried.clear()
        AR._waiting[0] = None
    AR._loaded[0] = True
    AR._serving = serving
    VS._IDX["until"] = VS._NEAR["until"] = 0.0
    S._READS["until"] = 0.0


def at5():
    tz = ZoneInfo("America/Denver")
    return datetime.now(tz).replace(hour=17, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")


def ask(q=None, radius_mi=None):
    return PUB.deals_near_v2(near={"lat": P[0], "lon": P[1]}, q=q, at=at5(), radius_mi=radius_mi)


def names(note):
    return [v["name"] for v in (note or {}).get("venues") or []]


# ---------------------------------------------------------------------------------------------------------------- tests

def test_due_reads_only_unread_or_old_reads_of_sites_with_nothing_stored():
    now = TODAY
    assert AR.due({"state": "not_yet_checked"}, now=now)
    assert AR.due({"state": "checked_none", "checked": DAY(40)[:10]}, now=now)
    assert not AR.due({"state": "checked_none", "checked": DAY(10)[:10]}, now=now)
    assert AR.due({"state": "checked_none", "checked": DAY(10)[:10]}, named=True, now=now)     # NAMED_DAYS 7
    assert not AR.due({"state": "checked_none", "checked": DAY(3)[:10]}, named=True, now=now)
    assert AR.due({"state": "unreadable", "why": "failed", "checked": DAY(45)[:10]}, now=now)
    for st in ({"state": "unreadable", "why": "refused", "checked": DAY(90)[:10]},
               {"state": "unreadable", "why": "dead", "checked": DAY(90)[:10]},
               {"state": "deal_served"}, {"state": "chain_branch"}, {"state": "offer_wording_unconfirmed"},
               {"state": "no_website_on_file"}, None):
        assert not AR.due(st, named=True, now=now), st


def test_off_outside_a_serving_process_and_in_replay_or_public_mode():
    reset(serving=False)
    out = ask()
    assert "read_on_ask" not in out["trace"] and not AR._queue
    nomodel = os.environ.pop("ATLAS_NO_MODEL")      # (tests/atlas/_nomodel.py sets it: no read on ask either)
    try:
        assert AR.serve() is True
    finally:
        os.environ["ATLAS_NO_MODEL"] = nomodel
    assert AR.serve() is False
    os.environ.pop("ATLAS_NO_MODEL")
    os.environ["ATLAS_REPLAY"] = "1"
    try:
        assert AR.serve() is False
    finally:
        os.environ.pop("ATLAS_REPLAY")
    os.environ["DEALFINDER_PUBLIC"] = "1"
    try:
        assert AR.serve() is False
        os.environ["ATLAS_ASK_READ"] = "1"
        # (2026-12-15, security audit H1) set by hand it still stays off: a public server makes no model call, so
        # a read would fetch a third-party site for an anonymous caller and never extract it
        assert AR.serve() is False
        os.environ["DEALFINDER_LLM_BACKGROUND"] = "1"
        assert AR.serve() is True                    # on only where background model calls are allowed too
    finally:
        os.environ.pop("DEALFINDER_PUBLIC")
        os.environ.pop("ATLAS_ASK_READ")
        os.environ.pop("DEALFINDER_LLM_BACKGROUND", None)
    os.environ["ATLAS_ASK_READ"] = "0"
    try:
        assert AR.serve() is False
    finally:
        os.environ.pop("ATLAS_ASK_READ")
        os.environ["ATLAS_NO_MODEL"] = nomodel
    AR._serving = False


def test_an_ask_queues_the_nearest_due_sites_and_says_so():
    reset()
    t0 = time.perf_counter()
    out = ask(radius_mi=1)
    note = out["trace"].get("read_on_ask")
    assert note, out["trace"]
    # nearest first: the unread site, the 40-day-old empty read, the failed read; never the served venue, the 10-day
    # read, the refused or social sites, the chain branch or the venue with no website; PER_ASK of them
    assert names(note) == ["Unread Tavern", "Old Quiet Pub", "Flaky Grill"], names(note)
    assert all(v["status"] == "queued" for v in note["venues"])
    assert note["note"].startswith("Reading 3 venues' sites now") and note["eta_s"] == 60
    assert list(AR._queue) == ["unread.example", "oldquiet.example", "flaky.example"]
    assert STARTED, "the worker is started"
    assert (time.perf_counter() - t0) < 5


def test_a_second_ask_does_not_queue_twice_and_reports_the_reads_under_way():
    reset()
    ask(radius_mi=1)
    with AR._cond:
        AR._running["unread.example"] = AR._queue.pop("unread.example")
    out = ask(radius_mi=1)
    note = out["trace"]["read_on_ask"]
    st = {v["name"]: v["status"] for v in note["venues"]}
    assert st == {"Unread Tavern": "reading", "Old Quiet Pub": "queued", "Flaky Grill": "queued"}, st
    assert len(AR._queue) == 2
    # a site tried within RETRY_H is not queued again once its read ended
    with AR._cond:
        AR._running.clear()
        AR._queue.clear()
        for k in ("unread.example", "oldquiet.example", "flaky.example"):
            AR._tried[k] = time.time()
    out = ask(radius_mi=1)
    assert "read_on_ask" not in out["trace"] and not AR._queue


def test_a_named_venue_goes_first_with_its_shorter_age_and_a_sentence_in_say():
    reset()
    out = ask("Zebra Lounge")
    assert (out.get("match") or {}).get("venue") == "Zebra Lounge", out.get("match")
    note = out["trace"]["read_on_ask"]
    assert note["venues"][0] == {"venue_id": IDS["named"], "name": "Zebra Lounge", "named": True, "status": "queued"}
    assert next(iter(AR._queue)) == "zebralounge.example"
    assert "reading it now; ask again in about a minute" in out["say"], out["say"]


def test_the_queue_is_bounded_and_a_named_venue_displaces_a_circle_one():
    reset()
    with AR._cond:
        for i in range(AR.QUEUE_MAX):
            AR._queue[f"x{i}.example"] = {"site_key": f"x{i}.example", "venue_id": f"x{i}", "name": f"X{i}"}
    out = ask(radius_mi=1)
    assert "read_on_ask" not in out["trace"] and len(AR._queue) == AR.QUEUE_MAX      # full: nothing more
    note = AR.request([{"venue_id": IDS["named"], "name": "Zebra Lounge", "website": "https://zebralounge.example",
                        "named": True}])
    assert len(AR._queue) == AR.QUEUE_MAX and next(iter(AR._queue)) == "zebralounge.example"
    assert f"x{AR.QUEUE_MAX - 1}.example" not in AR._queue
    assert note["venues"][0]["status"] == "queued"


def test_a_long_queue_says_when_to_ask_again():
    reset()
    with AR._cond:
        AR._running["busy.example"] = {"site_key": "busy.example"}
        for i in range(AR.BATCH):
            AR._queue[f"y{i}.example"] = {"site_key": f"y{i}.example", "venue_id": f"y{i}", "name": f"Y{i}"}
    note = ask(radius_mi=1)["trace"]["read_on_ask"]
    assert note["eta_s"] == 3 * AR.ETA_S and "shortly" in note["note"] and "about 3 minutes" in note["note"], note


def test_get_object_on_a_venue_queues_its_read():
    from dealfinder.atlas import objects as O
    reset()
    o = O.get_object("Venue", IDS["unread"])
    assert o["read_on_ask"]["venues"] == [{"venue_id": IDS["unread"], "name": "Unread Tavern", "named": True,
                                           "status": "queued"}]
    assert "read_on_ask" not in O.get_object("Venue", IDS["served"])
    assert "read_on_ask" not in O.get_object("Venue", IDS["branch"])
    AR._serving = False
    reset(serving=False)
    assert "read_on_ask" not in O.get_object("Venue", IDS["old_none"])


def test_morning_busy_reads_both_locks_without_taking_them():
    lock = onboard.LOCK
    assert onboard.morning_busy(con) is None
    lock.mkdir()
    try:
        (lock / "pid").write_text(str(os.getpid()))
        assert "morning job" in onboard.morning_busy(con)
        (lock / "pid").write_text("999999")                       # a holder that is gone: free (left for takeover)
        assert onboard.morning_busy(con) is None
        assert lock.exists()
    finally:
        import shutil
        shutil.rmtree(lock)
    h = {"pid": os.getpid(), "at": store.now_iso()}
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (refresh.LOCK_KEY, json.dumps(h)))
    con.commit()
    try:
        assert "refresh is running" in onboard.morning_busy(con)
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (refresh.LOCK_KEY, json.dumps({**h, "by": "catch-up"})))
        con.commit()
        assert onboard.morning_busy(con) is None                 # catch-up fetches nothing
    finally:
        con.execute("DELETE FROM meta WHERE k=?", (refresh.LOCK_KEY,))
        con.commit()


def test_read_records_the_try_and_the_next_ask_serves_the_new_row():
    reset()
    out = ask(radius_mi=1)
    assert not any(d.get("venue", {}).get("name") == "Unread Tavern" for d in out.get("deals") or [])
    calls = {}

    def fake_screen(cities, pools=None, slug=None, ledger_key=None, deep=False, lanes=2, chunk=60, screen_days=None,
                    **kw):
        calls.update(cities=cities, pools=pools, slug=slug, deep=deep, chunk=chunk, screen_days=screen_days)
        c = store.connect()
        deal(IDS["unread"], "$3 tallboys all night", "unread.example")
        c.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, checked_at) VALUES (?,?,?,?,?)",
                  ("https://unread.example/", "venue", IDS["unread"], "new", store.now_iso()))
        c.commit()
        return {cities[0]: {"totals": {}}}

    after = []
    real_screen, real_after = screen.run, rescreen._after_new
    screen.run = fake_screen
    rescreen._after_new = lambda c, res: after.append(list(res["deal_ids"]))
    try:
        batch = [{**AR._queue["unread.example"]}]
        got = AR.read(batch)
    finally:
        screen.run, rescreen._after_new = real_screen, real_after
    assert calls["slug"] == AR.SLUG and calls["deep"] is True and calls["chunk"] == 1 and calls["screen_days"] == AR.DAYS
    assert [r["venue_id"] for r in calls["pools"][AR.LABEL]] == [IDS["unread"]]
    assert got["deals_new"] == 1 and after == [got["deal_ids"]]
    row = con.execute("SELECT venue_id, result, deals_new FROM ask_read WHERE site_key='unread.example'").fetchone()
    assert tuple(row) == (IDS["unread"], "stored 1", 1)
    out = ask(radius_mi=1)
    assert any((d.get("venue") or {}).get("name") == "Unread Tavern" for d in out.get("deals") or []), \
        [(d.get("venue") or {}).get("name") for d in out.get("deals") or []]
    # its state is read now: the next ask does not queue it again, even with no memory of the try
    reset()
    out = ask(radius_mi=1)
    assert "Unread Tavern" not in names(out["trace"].get("read_on_ask"))
    # and a restart remembers the try from table ask_read
    AR._loaded[0] = False
    AR._load_tried()
    assert "unread.example" in AR._tried


def test_the_worker_waits_while_another_job_holds_the_lock():
    reset()
    real_busy, real_read, real_poll = AR._busy, AR.read, AR.POLL_S
    busy = ["the morning job (or an onboarding) is running"]
    done = threading.Event()
    seen = []
    AR._busy = lambda: busy[0]
    AR.read = lambda batch: (seen.append([b["site_key"] for b in batch]), done.set())
    AR.POLL_S = 0.05
    try:
        note = AR.request([{"venue_id": IDS["unread"], "name": "Unread Tavern", "website": "https://unread.example"}])
        assert note["venues"][0]["status"] == "queued"
        t = threading.Thread(target=AR._loop, daemon=True)
        t.start()
        time.sleep(0.3)
        assert not seen and AR.status()["waiting_for"] == busy[0]
        note = AR.request([{"venue_id": IDS["unread"], "name": "Unread Tavern", "website": "https://unread.example"}])
        assert note["waiting_for"] == busy[0] and "once another reading job ends" in note["note"]
        busy[0] = None
        assert done.wait(3)
        assert seen == [["unread.example"]]
        time.sleep(0.1)
        assert "unread.example" in AR._tried and not AR._running
    finally:
        AR._busy, AR.read, AR.POLL_S = real_busy, real_read, real_poll
        AR._serving = False                          # (the test's worker thread is a daemon, left waiting)


def test_no_network_and_no_model():
    from dealfinder import llm
    assert llm.model_blocked() if hasattr(llm, "model_blocked") else True
    assert sys.modules["dealfinder.atlas.venues"] is venues_stub


if __name__ == "__main__":
    fns = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", f.__name__)
    AR._serving = False
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
