"""Offline tests for the national onboarding loop and the coverage report (dealfinder/atlas/national.py).

No network: Census places, the OSM extract and the Foursquare extract are tiny files written here; the onboarding
itself (onboard.run_parallel) and the backup are replaced by fakes.

    .venv/bin/python tests/atlas/test_national.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_national_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = str(TMP / "extract.sqlite")
os.environ["ATLAS_NATIONAL_QUEUE"] = str(TMP / "queue.json")
os.environ["ATLAS_NATIONAL_FIRST"] = str(TMP / "first.json")        # none unless a test writes it
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import fsq, national as N, onboard as O, store, venues as V  # noqa: E402

fsq.FSQ_DIR = TMP / "fsq"
N.QUIET = ""                    # no quiet window unless a test sets one (the suite may run at any hour)
N.BIG_CITIES = TMP / "no-big-cities.json"   # the 100k+ order only where a test sets its own list
N.METROS = TMP / "no-metros.json"           # ... and the metros'
N.METROS.write_text('{"metros": []}')
REL = "2026-11-17"


def square(s, w, n, e):
    return [[(w, s), (e, s), (e, n), (w, n), (w, s)]]


# two towns: Bigtown (more venues) and Smallville; a few venues outside both
PLACES = [({"GEOID": "0600001", "NAME": "Smallville", "STUSPS": "CA", "NAMELSAD": "Smallville city"},
           square(32.70, -117.20, 32.73, -117.17)),
          ({"GEOID": "0600002", "NAME": "Bigtown", "STUSPS": "CA", "NAMELSAD": "Bigtown city"},
           square(32.80, -117.20, 32.85, -117.15))]
O.census_records = lambda fetch=True, path=None: PLACES


def osm_extract():
    els = [("node", 1, 32.71, -117.19, {"amenity": "bar", "name": "Small Bar", "website": "https://smallbar.com"}),
           ("node", 2, 32.81, -117.19, {"amenity": "bar", "name": "Big Bar A", "website": "https://bigbara.com"}),
           ("node", 3, 32.82, -117.18, {"amenity": "restaurant", "name": "Big Grill", "website": "https://bg.com"}),
           ("node", 4, 32.83, -117.17, {"amenity": "cafe", "name": "Big Cafe"}),
           ("node", 5, 32.84, -117.16, {"amenity": "pub", "name": "Big Pub", "website": "https://bigpub.com"}),
           ("node", 6, 32.84, -117.16, {"place": "suburb", "name": "Uptown"})]
    # six venues in open country, one block (layers.region_of)
    els += [("node", 10 + i, 33.501 + i * 0.001, -116.501, {"amenity": "restaurant", "name": f"Rural {i}"})
            for i in range(6)]
    els += [("node", 30, 34.501, -115.501, {"amenity": "restaurant", "name": "Lonely Diner"})]   # 1 venue: no block
    V.write_extract(os.environ["ATLAS_OSM_EXTRACT"], els, [[(-118.0, 32.0), (-115.0, 32.0), (-115.0, 35.0),
                                                            (-118.0, 35.0)]], source="test", osm_date=store.now_iso())


def fsq_extract(rows):
    p = fsq.extract_path(REL)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.unlink(missing_ok=True)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE place (id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, tile TEXT, amenity TEXT, "
              "cats TEXT, addr TEXT, phone TEXT, website TEXT, socials TEXT, refreshed TEXT, created TEXT)")
    c.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    for i, (lat, lon, web) in enumerate(rows):
        c.execute("INSERT INTO place VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (f"f{i}", f"F {i}", lat, lon, V.tile_of(lat, lon), "bar", "[]", "", None, web, None, "2026-10-01",
                   "2020-01-01"))
    c.commit()
    c.close()
    fsq._EXTRACT_CON.clear()


def test_queue_orders_by_expected_sites_and_adds_uncovered_blocks():
    osm_extract()
    # Smallville has many Foursquare websites: it goes first on the larger of the two sources' counts
    fsq_extract([(32.71 + i * 0.001, -117.19, f"https://s{i}.com") for i in range(5)] + [(32.82, -117.18, None)])
    q = N.build_queue(log=lambda *_: None)
    keys = [c["key"] for c in q["queue"]]
    assert keys[:2] == ["census:0600001", "census:0600002"], keys
    small, big = q["queue"][0], q["queue"][1]
    assert small["osm"] == 1 and small["fsq_site"] == 5 and small["sites_est"] == 5, small
    assert big["osm"] == 4 and big["osm_site"] == 3 and big["sites_est"] == 3, big
    blocks = [c for c in q["queue"] if c["kind"] == "block"]
    assert len(blocks) == 1 and blocks[0]["osm"] == 6, blocks          # the lonely diner's block is under the floor
    assert O.resolve(blocks[0]["spec"]).key == blocks[0]["key"]          # its spec resolves to the queue's key
    assert q["points"] == {"osm": 12, "fsq": 6}
    assert json.loads(Path(os.environ["ATLAS_NATIONAL_QUEUE"]).read_text())["areas"] == q["areas"]


def test_census_geoid_spec_resolves():
    a = O.resolve("census:0600002")
    assert a.key == "census:0600002" and a.name == "Bigtown, CA" and a.contains(32.82, -117.18)
    try:
        O.resolve("census:0699999")
        raise AssertionError("an unknown GEOID resolved")
    except ValueError:
        pass


def test_throughput_merges_overlapping_runs():
    d = TMP / "reports"
    d.mkdir(exist_ok=True)

    def rep(name, a, b, sites, req):
        (d / f"onboard-{name}.md").write_text(f"- Run: {a} -> {b}, wall 1 s; status **complete**\n"
                                              f"- This run: {sites} sites read (verdicts {{}}), requests {req}; x\n")
    rep("a", "2026-12-05T08:00:00+00:00", "2026-12-05T09:00:00+00:00", 3000, 20000)
    rep("b", "2026-12-05T08:30:00+00:00", "2026-12-05T10:00:00+00:00", 3000, 16000)   # overlaps a: one batch
    rep("c", "2026-12-06T08:00:00+00:00", "2026-12-06T08:30:00+00:00", 1000, 3600)
    t = N.throughput(d)
    assert [b["areas"] for b in t["batches"]] == [2, 1], t
    assert t["batches"][0]["sites_per_h"] == 3000 and t["batches"][1]["sites_per_h"] == 2000, t
    assert t["batches"][0]["requests_per_s"] == 5.0


def fresh_db():
    store.DB = TMP / f"atlas-{datetime.now().timestamp()}.db"
    return store.connect()


def add_venue(con, vid, lat, lon, website=None, amenity="bar", brand_key=None, source="osm"):
    row = {"venue_id": vid, "name": vid, "norm_name": vid, "brand_key": brand_key, "amenity": amenity,
           "cuisine": None, "lat": lat, "lon": lon, "cell": store.cell_of(lat, lon), "website": website,
           "opening_hours": None, "addr": "", "source": source, "fetched_at": store.now_iso()}
    con.execute(V._INSERT, [row[c] for c in V._COLS])


def test_coverage_national_and_per_area():
    from dealfinder.atlas import watch
    con = fresh_db()
    add_venue(con, "node/1", 32.71, -117.19, "https://smallbar.com")               # Smallville: screened, deals
    add_venue(con, "node/2", 32.715, -117.19, "https://smallgrill.com")            # Smallville: not screened
    add_venue(con, "node/3", 32.72, -117.18)                                       # Smallville: no site
    add_venue(con, "fsq/x", 32.81, -117.19, "https://bigbara.com", source="fsq")   # outside every onboarded area
    add_venue(con, "node/9", 32.72, -117.185, None, amenity="school")              # not food: never counted
    watch.save(con, "https://smallbar.com/", "venue", "node/1", "new",
               {"checked_at": store.now_iso(), "status": 200}, None)
    now = datetime.now(timezone.utc)
    for i, age in enumerate((0.5, 3.0)):
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status, last_checked) VALUES "
                    "(?,?,?,?,?,?,?)", (f"d{i}", "venue", "node/1", "t", "stated", "active",
                                        (now - timedelta(days=age)).isoformat()))
        con.execute("INSERT INTO deal_tier (deal_id, tier, page_checked) VALUES (?,?,?)",
                    (f"d{i}", "stated", (now - timedelta(days=age)).isoformat()))
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status, last_checked) VALUES "
                "('held', 'venue', 'node/2', 't', 'stated', 'active', ?)", (now.isoformat(),))    # no tier: not shown
    a = O.resolve("census:0600001")
    con.execute("INSERT INTO onboarded_area (area_key, name, status, tiles) VALUES (?,?,?,?)",
                (a.key, a.name, "partial", json.dumps(a.tiles())))
    con.commit()
    c = N.coverage(con, now=now, queue={"venues_est": 40, "sites_est": 20})
    n = c["national"]
    assert n["venues"] == 4 and n["with_site"] == 3 and n["independent_with_site"] == 3 and n["screened"] == 1, n
    assert n["with_deals"] == 1 and n["deals_read_1d_pct"] == 100.0 and n["map_pct_of_us"] == 10.0, n
    assert n["by_source"] == {"fsq": 1, "osm": 3}
    (row,) = c["areas"]
    assert row["venues"] == 3 and row["independent_with_site"] == 2 and row["screened"] == 1 and \
        row["screened_pct"] == 50.0 and row["with_deals"] == 1, row
    line = N.status_line(c)
    assert "4 venues on the map of ~40 US (10.0%)" in line and "1 of 3 independent sites screened" in line, line
    p = N.write_coverage(con, out_dir=TMP / "cov")
    assert Path(p).exists() and "Smallville, CA" in Path(p).read_text()


def test_run_batches_skips_complete_and_stops_when_busy():
    con = fresh_db()
    q = {"built_at": store.now_iso(), "venues_est": 0, "sites_est": 0, "areas": 5, "queue": [
        {"spec": f"census:06000{i}0", "key": f"census:06000{i}0", "name": f"T{i}", "venues_est": 10 - i,
         "sites_est": 5, "at": [0, 0]} for i in range(5)]}
    Path(os.environ["ATLAS_NATIONAL_QUEUE"]).write_text(json.dumps(q))
    con.execute("INSERT INTO onboarded_area (area_key, name, status) VALUES ('census:0600010', 'T1', 'complete')")
    con.commit()
    calls, backups = [], []
    real_rp, real_busy = O.run_parallel, O.morning_busy
    from dealfinder.atlas import jobs
    real_backup = jobs.backup_db

    def fake_rp(specs, parallel=2, log=None, **kw):
        calls.append((list(specs), parallel, kw.get("lanes")))
        for s in specs:
            con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status) VALUES (?,?,?)",
                        (s, s, "complete"))
        con.commit()
        return {"areas": {s: {"status": "complete", "sites_read": 10} for s in specs}, "sites_read": 10 * len(specs)}
    try:
        O.run_parallel, jobs.backup_db = fake_rp, (lambda *a, **k: backups.append(1) or "b.db")
        O.morning_busy = lambda con=None: None
        r = N.run(parallel=3, lanes=4, batch=2, log=lambda *_: None, report=False)
        assert r["stopped"] == "queue done", r
        assert [c[0] for c in calls] == [["census:0600000", "census:0600020"], ["census:0600030", "census:0600040"]]
        assert calls[0][1:] == (3, 4) and backups == [1] and r["sites_read"] == 40
        assert json.loads(con.execute("SELECT v FROM meta WHERE k='national:last_run'").fetchone()[0])["areas"] == 4
        # max_areas bounds a run; a held lock ends it before any backup or write
        con.execute("DELETE FROM onboarded_area")
        con.commit()
        calls.clear()
        r = N.run(batch=4, max_areas=3, log=lambda *_: None, report=False)
        assert r["stopped"] == "max_areas" and len(calls[0][0]) == 3, (r, calls)
        backups.clear()
        with O.national_lock():
            r = N.run(log=lambda *_: None, report=False)
        assert r["stopped"].startswith("busy") and backups == [], r
    finally:
        O.run_parallel, O.morning_busy, jobs.backup_db = real_rp, real_busy, real_backup


def _queue(n=3):
    q = {"built_at": store.now_iso(), "venues_est": 0, "sites_est": 0, "areas": n, "queue": [
        {"spec": f"census:07000{i}0", "key": f"census:07000{i}0", "name": f"Q{i}", "venues_est": 10, "sites_est": 5,
         "at": [0, 0]}
        for i in range(n)]}
    Path(os.environ["ATLAS_NATIONAL_QUEUE"]).write_text(json.dumps(q))


def test_loop_yields_quiet_window_morning_wait_hold_and_default_hours():
    from dealfinder.atlas import jobs
    con = fresh_db()
    _queue()
    calls, backups = [], []
    real = (O.run_parallel, O.morning_busy, jobs.backup_db)

    def fake_rp(specs, parallel=2, log=None, **kw):
        calls.append((list(specs), kw.get("stop_at")))
        # the first area is cut short by the stop time once: it resumes in the next batch
        got = {s: {"status": "complete", "sites_read": 1} for s in specs}
        if len(calls) == 1:
            got[specs[0]] = {"status": "partial", "stopped": "wall", "sites_read": 1}
        for s, g in got.items():
            con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status) VALUES (?,?,?)", (s, s, g["status"]))
        con.commit()
        return {"areas": got, "sites_read": len(specs), "stopped": "wall" if len(calls) == 1 else None}
    try:
        O.run_parallel, O.morning_busy = fake_rp, (lambda con=None: None)
        jobs.backup_db = lambda *a, **k: backups.append(1) or "b.db"
        noon = lambda: datetime(2026, 12, 15, 12, 0)
        # inside the quiet window: nothing starts, no backup
        r = N.run(log=lambda *_: None, report=False, now=lambda: datetime(2026, 12, 15, 3, 0), quiet="02:30-06:00")
        assert r["stopped"].startswith("quiet window") and not calls and not backups, r
        # another national run: nothing starts
        with O.national_lock():
            r = N.run(log=lambda *_: None, report=False, now=noon)
        assert r["stopped"] == "busy: another national run is going" and not calls, r
        # one batch = --parallel areas, its stop time the run's end; a wall-cut area resumes
        r = N.run(parallel=2, log=lambda *_: None, report=False, now=noon)
        assert r["hours"] == N.DEFAULT_HOURS and r["stopped"] == "queue done", r
        assert [c[0] for c in calls] == [["census:0700000", "census:0700010"], ["census:0700020", "census:0700000"]], calls
        assert calls[0][1] in ("17:59", "18:00"), calls               # noon + 6 h
        # the stop time stays before the quiet window
        calls.clear()
        con.execute("DELETE FROM onboarded_area")
        con.commit()
        N.run(parallel=3, log=lambda *_: None, report=False, now=lambda: datetime(2026, 12, 15, 2, 20),
              quiet="02:30-06:00")
        assert calls[0][1] == "02:30", calls
        # a restart the same day takes no second backup
        assert len(backups) == 1, backups
    finally:
        O.run_parallel, O.morning_busy, jobs.backup_db = real


def test_an_area_whose_sites_wait_for_their_networks_day_is_due_the_next_day_not_in_a_week():
    con = fresh_db()
    _queue(1)
    from dealfinder.atlas import jobs
    key, real = "census:0700000", (O.run_parallel, jobs.backup_db)

    def fake_rp(specs, **kw):
        con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status, sites, screened, last_run_at) "
                    "VALUES (?,?,?,?,?,?)", (key, "Q0", "partial", 100, 97, store.now_iso()))
        con.commit()
        return {"areas": {key: {"status": "partial", "screen": {"net_day": 3}}}, "sites_read": 0}
    try:
        O.run_parallel, jobs.backup_db = fake_rp, (lambda *a, **k: "b.db")
        N.run(parallel=1, log=lambda *_: None, report=False, quiet="off")
    finally:
        O.run_parallel, jobs.backup_db = real
    due = datetime.fromisoformat(con.execute("SELECT v FROM meta WHERE k=?", (f"reopen:{key}",)).fetchone()[0])
    assert timedelta(0) < due - datetime.now(timezone.utc) <= timedelta(days=1) and due.astimezone().hour == 3, due
    assert key in N.done_areas(con), "not again today"
    con.execute("UPDATE meta SET v=? WHERE k=?", (store.now_iso(), f"reopen:{key}"))
    con.execute("UPDATE onboarded_area SET last_run_at='2026-01-01T00:00:00+00:00'")
    assert key not in N.done_areas(con), "due"


# another process that wants the store to itself (jobs.ALONE, morning_lock): says when it has it, and gives it back
ALONE = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
from dealfinder.atlas import onboard as O
with O.alone():
    print("alone", flush=True)
    sys.stdin.readline()
"""


def test_a_job_that_needs_the_store_alone_goes_between_two_pieces_of_the_national_jobs_work():
    import subprocess
    import threading
    started = threading.Event()

    def piece():
        with O.beside():
            started.set()
    with O.beside(), O.beside():                 # two slices under way
        p = subprocess.Popen([sys.executable, "-c", ALONE, str(ROOT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env={**os.environ, "ATLAS_MORNING_LOCK": str(O.LOCK)})
        time.sleep(1.5)
        t = threading.Thread(target=piece)
        t.start()                                # a third would start: the job that waits comes first
        assert not started.wait(1.0), "no new slice before it"
    assert p.stdout.readline().strip() == "alone" and not started.is_set()
    p.kill()                                     # however it ends
    p.wait()
    assert started.wait(5), "the national job goes on"
    t.join()
    with O.alone(), O.beside():                  # its own work never waits for itself
        pass


def test_the_national_job_reads_beside_the_morning_lock_and_an_ask_does_not_read_then():
    con = fresh_db()
    with O.national_lock():
        with O.morning_lock(con):
            assert O._alone == 1
        assert O.morning_busy(con) == "the national job is running"
    assert O._alone == 0 and O.morning_busy(con) is None


def test_the_feed_gives_the_next_areas_under_the_same_stops():
    """(2026-12-21) run_parallel asks N.run's feed for the next area: queue order, never one twice, none past max_areas,
    in the quiet window; an area cut before its screen is taken again."""
    from dealfinder.atlas import jobs
    con = fresh_db()
    _queue(6)
    K = [f"census:07000{i}0" for i in range(6)]
    real = (O.run_parallel, O.morning_busy, jobs.backup_db)
    clock = [datetime(2026, 12, 15, 12, 0)]
    calls, mode = [], ["all"]

    def fake_rp(specs, parallel=2, log=None, feed=None, **kw):
        got = list(specs)
        if mode[0] == "all":
            while (s := feed()) is not None:
                got.append(s)
        elif mode[0] == "quiet":
            clock[0] = datetime(2026, 12, 15, 2, 31)
            assert feed() is None
        calls.append(got)
        areas = {s: {"status": "complete", "sites_read": 1} for s in got}
        if mode[0] == "mapped" and len(calls) == 1:
            areas[got[0]] = {"status": "partial", "stopped": "stop time (after mapping)"}
        if mode[0] == "locked":
            areas[got[0]] = {"status": "error", "error": "OperationalError: database is locked"}
        for s, g in areas.items():
            con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status) VALUES (?,?,?)", (s, s, g["status"]))
        con.commit()
        return {"areas": areas, "sites_read": len(got)}

    def go(m, **k):
        mode[0] = m
        calls.clear()
        con.execute("DELETE FROM onboarded_area")
        con.commit()
        return N.run(parallel=2, log=lambda *_: None, report=False, now=lambda: clock[0], quiet="02:30-06:00", **k)
    try:
        O.run_parallel, O.morning_busy, jobs.backup_db = fake_rp, (lambda con=None: None), (lambda *a, **k: "b.db")
        r = go("all")
        assert calls == [K] and r["stopped"] == "queue done" and r["sites_read"] == 6, (calls, r)
        r = go("all", max_areas=3)
        assert calls == [K[:3]] and r["stopped"] == "max_areas", (calls, r)
        r = go("mapped")
        assert calls[0] == K[:2] and sum(calls[1:], []).count(K[0]) == 1, calls
        r = go("locked")                   # the store's lock cut an area off: taken once more this run, not for ever
        took = sum(calls, [])
        assert took.count(K[0]) == 2 and max(map(took.count, K)) == 2 and r["stopped"] == "queue done", (calls, r)
        clock[0] = datetime(2026, 12, 15, 2, 20)
        r = go("quiet")
        assert calls == [K[:2]] and r["stopped"].startswith("quiet window"), (calls, r)
    finally:
        O.run_parallel, O.morning_busy, jobs.backup_db = real


def test_the_weekly_share_stops_a_hold_in_progress():
    """(2026-12-22) The share passed while areas are being read: run_parallel's stop_if says so and no Claude call starts
    after it (before, only the next area waited: those being read went on for the rest of the hold)."""
    from dealfinder import llm
    from dealfinder.atlas import jobs
    fresh_db()
    _queue(4)
    real = (O.run_parallel, O.morning_busy, jobs.backup_db, N.weekly_share_stop)
    used, real_stop = [10.0], N.weekly_share_stop
    seen = []

    def fake_rp(specs, stop_if=None, **kw):
        seen.append((stop_if(), llm.claude_paused()))
        used[0] = 99.0
        seen.append((stop_if(), llm.claude_paused()))
        return {"areas": {}, "sites_read": 0, "stopped": "usage_limit"}      # (the pause reads as one to the slices)
    try:
        N.weekly_share_stop = lambda out, log: real_stop(out, log, meter=lambda: {"used_pct": used[0]})
        O.run_parallel, O.morning_busy, jobs.backup_db = fake_rp, (lambda con=None: None), (lambda *a, **k: "b.db")
        r = N.run(parallel=2, log=lambda *_: None, report=False, quiet="off")
        assert seen[0] == (None, None) and seen[1][0] == "weekly_share" and seen[1][1] == r["weekly_share"], seen
        assert r["stopped"] == "weekly_share" and r["batches"] == 1, r
    finally:
        O.run_parallel, O.morning_busy, jobs.backup_db, N.weekly_share_stop = real
        llm.resume_claude()


def test_quiet_window_parsing():
    assert N.in_quiet(datetime(2026, 1, 1, 23, 30), "23:00-01:00") and N.in_quiet(datetime(2026, 1, 1, 0, 30), "23:00-01:00")
    assert not N.in_quiet(datetime(2026, 1, 1, 12, 0), "23:00-01:00") and not N.in_quiet(datetime(2026, 1, 1, 3), "off")
    assert N.minutes_to_quiet(datetime(2026, 1, 1, 2, 0), "02:30-06:00") == 30


def test_shell_loop_backs_off_and_stops_after_max_restarts():
    import subprocess
    fake = TMP / "fakepy.sh"
    fake.write_text("#!/bin/sh\necho run $(ps -o ni= -p $$) >> \"$ATLAS_LOG_DIR/runs.txt\"\nexit 1\n")
    fake.chmod(0o755)
    logs = TMP / "nlogs"
    env = {**os.environ, "ATLAS_PYTHON": str(fake), "ATLAS_LOG_DIR": str(logs), "ATLAS_NATIONAL_LOOP": "1",
           "ATLAS_NATIONAL_BACKOFF_S": "0", "ATLAS_NATIONAL_MAX_RESTARTS": "3", "ATLAS_WEB_BOT_AUTH": "0"}
    rc = subprocess.run(["/bin/zsh", str(ROOT / "ops" / "atlas-national.sh")], env=env, timeout=60).returncode
    assert rc == 1
    log = (logs / "national.log").read_text()
    runs = (logs / "runs.txt").read_text().split()
    assert runs.count("run") == 3, log
    assert min(int(n) for n in runs[1::2]) > os.nice(0), "the crawl runs behind the live API"
    assert "failed run 1 of 3: retrying in 0s" in log and "3 failed runs in a row: the loop stops" in log, log


def test_a_scheduled_run_that_crashed_is_retried_once_it_can_start():
    import subprocess
    fake = TMP / "fakepy2.sh"      # next_start.py: 6 hours; the run: the exit codes in order
    fake.write_text('#!/bin/sh\ncase "$1" in *next_start.py) echo 6; exit 0;; esac\n'
                    'echo run >> "$ATLAS_LOG_DIR/runs.txt"\n'
                    'exit $(echo $CODES | cut -d" " -f$(wc -l < "$ATLAS_LOG_DIR/runs.txt"))\n')
    fake.chmod(0o755)
    for codes, plist, runs, want in (("1 1 0", "x.plist", 3, 0), ("3 0", "x.plist", 1, 3), ("1 0", "", 1, 1)):
        logs = TMP / f"sched-{runs}-{want}"
        env = {**os.environ, "ATLAS_PYTHON": str(fake), "ATLAS_LOG_DIR": str(logs), "ATLAS_NATIONAL_PLIST": plist,
               "ATLAS_NATIONAL_LOOP": "0", "ATLAS_NATIONAL_BACKOFF_S": "0", "ATLAS_WEB_BOT_AUTH": "0", "CODES": codes}
        rc = subprocess.run(["/bin/zsh", str(ROOT / "ops" / "atlas-national.sh")], env=env, timeout=60).returncode
        assert (rc, (logs / "runs.txt").read_text().count("run")) == (want, runs), (logs / "national.log").read_text()


def test_big_cities_first_by_population_then_the_rest():
    big = [{"geoid": "0600002", "name": "Bigtown", "state": "CA", "pop2024": 250000},
           {"geoid": "0600001", "name": "Smallville", "state": "CA", "pop2024": 120000},
           {"geoid": "4009050", "name": "Broken Arrow", "state": "OK", "pop2024": 122756}]
    rows = [{"spec": "census:0699999", "key": "census:0699999", "name": "Dense Town", "kind": "place", "venues_est": 900,
             "sites_est": 500},
            {"spec": "census:0600001", "key": "census:0600001", "name": "Smallville", "kind": "place", "venues_est": 50,
             "sites_est": 20},
            {"spec": "census:0600002", "key": "census:0600002", "name": "Bigtown", "kind": "place", "venues_est": 10,
             "sites_est": 5}]
    out = N.order(rows, big)
    # population order; Broken Arrow, which the counts never saw, still gets a row; then the rest as they were
    assert [c["key"] for c in out] == ["census:0600002", "census:4009050", "census:0600001", "census:0699999"], out
    assert out[0]["pop2024"] == 250000 and "pop2024" not in out[3]
    # an old queue file is read in the new order
    path = TMP / "big-queue.json"
    path.write_text(json.dumps({"built_at": store.now_iso(), "venues_est": 0, "sites_est": 0, "areas": 3, "queue": rows}))
    seed = TMP / "big.json"
    seed.write_text(json.dumps({"places": big}))
    was = N.BIG_CITIES
    try:
        N.BIG_CITIES = seed
        q = N.load_queue(path, build=False)
        assert [c["key"] for c in q["queue"]][:3] == ["census:0600002", "census:4009050", "census:0600001"]
        assert q["areas"] == 4
        con = fresh_db()
        con.execute("INSERT INTO onboarded_area (area_key, name, status) VALUES ('census:0600002', 'Bigtown', 'complete')")
        con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened) VALUES "
                    "('census:0600001', 'S', 'partial', 100, 60)")
        con.commit()
        b = N.big_status(con)
        assert b == {"total": 3, "complete": 1, "started": 1, "not_started": 1, "next": "Broken Arrow, OK"}, b
        c = N.coverage(con, queue={"venues_est": 10, "sites_est": 5})
        assert "100k+ cities onboarded: 1/3 (1 started)" in N.status_line(c), N.status_line(c)
    finally:
        N.BIG_CITIES = was


def test_named_areas_go_first_in_their_order_then_the_100k_list():
    big = [{"geoid": "0600002", "name": "Bigtown", "state": "CA", "pop2024": 250000},
           {"geoid": "4009050", "name": "Broken Arrow", "state": "OK", "pop2024": 122756}]
    rows = [{"spec": "census:0600002", "key": "census:0600002", "name": "Bigtown", "kind": "place", "venues_est": 10,
             "sites_est": 5},
            {"spec": "census:0681344", "key": "census:0681344", "name": "Upland, CA", "kind": "place", "venues_est": 9,
             "sites_est": 4},
            {"spec": "census:0699999", "key": "census:0699999", "name": "Dense Town", "kind": "place", "venues_est": 900,
             "sites_est": 500}]
    first = [{"key": "census:4009050", "name": "Broken Arrow, OK"}, {"key": "census:0681344", "name": "Upland, CA"},
             {"key": "census:0688888", "name": "Nowhere, CA"}]
    out = N.order(rows, big, first)
    # in the file's order, a row even for one the counts never saw; then the 100k+ list; then the rest
    assert [c["key"] for c in out] == ["census:4009050", "census:0681344", "census:0688888", "census:0600002",
                                       "census:0699999"], out
    assert out[0]["pop2024"] == 122756 and out[1]["sites_est"] == 4 and out[2]["name"] == "Nowhere, CA"
    assert [c["key"] for c in N.order(rows, big, [])] == ["census:0600002", "census:4009050", "census:0681344",
                                                         "census:0699999"]
    # read from FIRST; a broken file is no list, never a failed run
    path = Path(os.environ["ATLAS_NATIONAL_FIRST"])
    try:
        path.write_text(json.dumps({"areas": first + [{"key": "bbox:1,2,3,4"}]}))
        assert [a["key"] for a in N.first_areas()] == [a["key"] for a in first]
        assert [c["key"] for c in N.order(rows, big)][:3] == ["census:4009050", "census:0681344", "census:0688888"]
        path.write_text("{not json")
        assert N.first_areas() == []
    finally:
        path.unlink(missing_ok=True)
    # once a named area is done the loop skips it like any other
    con = fresh_db()
    con.execute("INSERT INTO onboarded_area (area_key, name, status) VALUES ('census:4009050', 'BA', 'complete')")
    con.commit()
    done = N.done_areas(con)
    assert [c["key"] for c in out if c["key"] not in done][0] == "census:0681344"


def test_the_committed_first_list_names_census_places():
    from dealfinder.atlas import onboard as O
    f = json.loads((ROOT / "data" / "seed" / "national_first.json").read_text())
    keys = [a["key"] for a in f["areas"]]
    assert len(keys) == len(set(keys)) and all(re.fullmatch(r"census:\d{7}", k) for k in keys), keys
    assert keys and all(a.get("why") and a.get("name") for a in f["areas"])     # its order is data, not a rule
    assert N.first_areas(ROOT / "data" / "seed" / "national_first.json") == f["areas"]


def _metros(*ms):
    """A metro list for N.METROS: (name, square), most people first."""
    path = TMP / "metros.json"
    path.write_text(json.dumps({"metros": [{"name": n, "rings": square(*box)} for n, box in ms]}))
    return path


def test_metros_come_before_the_rest_whatever_the_city_limits():
    # three metros by population, and one too small to be among the top ones; a suburb, or open ground, is in the metro
    # its venues are in
    def row(key, sites, lat, lon):
        return {"spec": key, "key": key, "name": key, "kind": "place", "venues_est": sites, "sites_est": sites, "at": [lat, lon]}
    rows = [row("census:0000001", 900, 50, 50), row("census:0000002", 90, 1.5, 1.5), row("census:0000003", 80, 3.5, 3.5),
            row("census:0000004", 70, 7.5, 7.5), row("census:0000005", 60, 5.5, 5.5), row("bbox:3.0,3.0,3.1,3.1", 9, 3.1, 3.1),
            row("census:0000006", 5, 3.2, 3.9), row("census:0000007", 1, 5.1, 5.1),
            {k: v for k, v in row("census:0000008", 0, 0, 0).items() if k != "at"}]
    was = N.METROS, N.TOP_METROS
    try:
        N.METROS = _metros(("Most", (1, 1, 2, 2)), ("Second", (3, 3, 4, 4)), ("Third", (5, 5, 6, 6)), ("Small", (7, 7, 8, 8)))
        N.TOP_METROS = 3
        got = lambda first: [c["key"][-3:] for c in N.order(rows, [], first)]
        # the priority cities' metros in the file's order (a small one too), then the others by population, then the rest
        p3, p4 = ({"key": f"census:000000{i}", "priority": True} for i in (6, 4))
        assert got([p4, p3]) == ["004", "006", "003", "3.1", "002", "005", "007", "001", "008"], got([p4, p3])
        assert [c["key"][-1] for c in N.order(rows, [], [p4, p3]) if c["lead"]] == ["4", "6", "3", "1"]
        # `next` areas' metros follow the priority ones, in the file's order, ahead of larger metros; none becomes `lead`
        nxt = [{"key": f"census:000000{i}", "next": True} for i in (7, 4)]
        out = N.order(rows, [], [nxt[0], nxt[1], p3])
        assert [c["key"][-3:] for c in out][:5] == ["006", "003", "3.1", "007", "005"], [c["key"] for c in out]
        assert [c["key"][-1] for c in out][5] == "4" and [c["key"][-1] for c in out if c["lead"]] == ["6", "3", "1"]
        # a named area that is not a priority city moves inside its metro and before the rest, never its metro
        assert got([{"key": "census:0000007"}]) == ["002", "003", "3.1", "006", "007", "005", "001", "004", "008"]
        assert [c["key"][-1] for c in N.order([rows[0], rows[4]], [], [])] == ["5", "1"]       # few areas, many metros
        N.METROS = TMP / "no-such-file.json"
        assert got([])[0] == "001"
    finally:
        N.METROS, N.TOP_METROS = was


def test_a_queue_file_from_before_the_metros_is_rebuilt_at_once():
    osm_extract()
    fsq_extract([])
    path = TMP / "old-queue.json"
    q = N.build_queue(out=path, log=lambda *_: None)
    small = next(c for c in q["queue"] if c["key"] == "census:0600001")
    assert small["at"] == [32.71, -117.19]                                # where its venues are
    for c in q["queue"]:
        c.pop("at", None)
    path.write_text(json.dumps(q))
    assert not any("at" in c for c in N.load_queue(path, build=False)["queue"])
    assert any("at" in c for c in N.load_queue(path, log=lambda *_: None)["queue"])
    assert any("at" in c for c in json.loads(path.read_text())["queue"])


def test_a_block_with_few_venues_joins_only_inside_a_top_metro():
    osm_extract()                       # the lonely diner: one venue at 34.501, -115.501, in no Census place
    fsq_extract([])
    was = N.METROS
    try:
        for box, n in (((34, -116, 35, -115), 2), ((40, -90, 41, -89), 1)):
            N.METROS = _metros(("M", box))
            q = N.build_queue(out=TMP / "blocks.json", log=lambda *_: None)
            assert sum(c["kind"] == "block" for c in q["queue"]) == q["blocks"] == n, (box, q["queue"])
    finally:
        N.METROS = was


def test_an_unread_area_comes_before_one_already_read():
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(days=N.RETRY_D + 1)).isoformat()
    for k, screened in (("census:r1", 97), ("census:r2", 40), ("census:r3", 97)):
        con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened, last_run_at) VALUES (?,?,?,?,?,?)",
                    (k, k, "partial", 100, screened, old))
    con.execute("INSERT INTO meta VALUES ('reopen:census:r3', ?)", (store.now_iso(),))
    con.commit()
    q = {"queue": [{"key": f"census:{k}", "venues_est": 9} for k in ("r1", "r2", "r3", "new", "small")]}
    q["queue"][-1]["venues_est"] = 1
    # never opened first; of the opened, r1 is read but for its leftovers: after r2 (cut short) and r3 (reopened)
    assert [c["key"][7:] for c in N.to_read(con, q, {"census:r2"}, 5)] == ["new", "r3", "r1"]
    # every LEFTOVER_EVERY-th area is an opened one, so their sites are read too
    first = [N.to_read(con, q, {f"t{i}" for i in range(n)}, 0)[0]["key"][7:] for n in range(2 * N.LEFTOVER_EVERY)]
    assert first == (["r2"] + ["new"] * (N.LEFTOVER_EVERY - 1)) * 2, first
    # in a priority city's metro it keeps its place: only its own run maps and first reads its new venues
    q["queue"][0]["lead"] = True
    assert [c["key"][7:] for c in N.to_read(con, q, set(), 0)] == ["r1", "r2", "r3", "new", "small"]


def test_reopened_areas_are_read_weakest_metro_first():
    con = fresh_db()
    tile = lambda i: V.tile_of(30 + i, -90)
    long_ago = "2026-12-01T00:00:00+00:00"
    # metro 0 has the largest share waiting, 1 is marked weak, 2 has a small share; "out" is in no top metro
    for i, (k, waiting) in enumerate((("a0", 8), ("b0", 0), ("c1", 1), ("d2", 2), ("out", 9))):
        con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened, tiles, last_run_at) "
                    "VALUES (?,?,'partial',10,10,?,?)", (f"census:{k}", k, json.dumps([tile(i)]), long_ago))
        if k != "b0":
            con.execute("INSERT INTO meta VALUES (?,?)", (f"reopen:census:{k}", store.now_iso()))
        for n in range(waiting):
            con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES (?,?,?,?,'x')", (f"{k}/{n}", k, 30 + i, -90))
            con.execute("INSERT INTO page_watch (url, scope, owner, outcome, interval_h) VALUES (?,'venue',?,'screened_none',0)",
                        (f"https://{k}{n}.com", f"{k}/{n}"))
    con.commit()
    q = {"queue": [{"key": f"census:{k}", "venues_est": 9, "metro": m, "lead": m == 3} for k, m in
                   (("new3", 3), ("d2", 2), ("c1", 1), ("b0", 0), ("a0", 0), ("out", None))]}
    path = Path(os.environ["ATLAS_NATIONAL_FIRST"])
    try:
        path.write_text(json.dumps({"areas": [{"key": "census:c1", "weak": True}]}))
        q["turn"] = N.weakest_first(con, q)
    finally:
        path.unlink(missing_ok=True)
    got = lambda: [c["key"][7:] for c in N.to_read(con, q, set(), 0)]
    assert got() == ["c1", "a0", "d2", "out", "b0", "new3"], got()
    # cut short by the end of a hold: no longer reopened, but it keeps its turn for the rest of the run
    con.execute("UPDATE onboarded_area SET last_run_at=?, screened=5 WHERE area_key='census:c1'", (store.now_iso(),))
    con.commit()
    assert "census:c1" not in N.reopened(con) and got()[0] == "c1"


def test_a_reopened_area_cut_short_keeps_its_turn_at_the_next_run():
    from dealfinder.atlas import jobs
    con = fresh_db()
    _queue(3)
    first, cut, never = (f"census:07000{i}0" for i in range(3))
    ago = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    for k in (first, cut):
        con.execute("INSERT INTO onboarded_area (area_key, name, status, last_run_at) VALUES (?,?,'partial','2026-12-01T00:00:00+00:00')", (k, k))
        con.execute("INSERT INTO meta VALUES (?,?)", (f"reopen:{k}", ago))
    con.commit()
    real = (O.run_parallel, O.morning_busy, jobs.backup_db, N.weakest_first)

    def fake_rp(specs, **kw):                   # each run began after the mark; the share stops all but the first area
        got = {s: {"status": "complete" if s == first else "partial", "sites_read": 1,
                   "stopped": None if s == first else "weekly_share"} for s in specs}
        for s, g in got.items():
            con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status, last_run_at) VALUES (?,?,?,?)",
                        (s, s, g["status"], (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")))
        con.commit()
        return {"areas": got, "sites_read": len(specs), "stopped": "weekly_share"}
    try:
        O.run_parallel, O.morning_busy, jobs.backup_db = fake_rp, (lambda con=None: None), (lambda *a, **k: "b.db")
        N.weakest_first = lambda con, q: {first: 0, cut: 1}
        r = N.run(parallel=3, log=lambda *_: None, report=False, now=lambda: datetime(2026, 12, 15, 12, 0))
        assert r["stopped"] == "weekly_share", r
        assert N.reopened(con) == {cut}          # not the finished one, nor one that had no turn
    finally:
        O.run_parallel, O.morning_busy, jobs.backup_db, N.weakest_first = real


def test_the_committed_metros_hold_their_cities():
    ms = N.metros(ROOT / "data" / "seed" / "metros.json")
    pops = [m["pop2024"] for m in json.loads((ROOT / "data" / "seed" / "metros.json").read_text())["metros"]]
    assert len(ms) >= N.TOP_METROS and pops == sorted(pops, reverse=True)
    metro = lambda lat, lon: next((a.name for a in ms if a.contains(lat, lon)), None)
    assert metro(32.2226, -110.9747) == metro(32.3909, -110.9665) == "Tucson, AZ"           # downtown; Oro Valley
    assert metro(37.7793, -122.4193).startswith("San Francisco") and metro(40.7357, -74.1724).startswith("New York")
    assert metro(39.0, -117.0) is None


def test_a_nearly_screened_area_counts_and_rests_then_is_taken_again():
    con = fresh_db()
    now = datetime.now(timezone.utc)
    rows = [("census:1", "partial", 100, 98, now.isoformat()), ("census:2", "partial", 100, 98,
             (now - timedelta(days=9)).isoformat()), ("census:3", "partial", 100, 60, now.isoformat()),
            ("census:4", "complete", 10, 10, None)]
    for k, st, si, sc, last in rows:
        con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened, last_run_at) VALUES "
                    "(?,?,?,?,?,?)", (k, k, st, si, sc, last))
    con.commit()
    assert N.done_areas(con, now) == {"census:1", "census:4"}          # 2: leftovers retried after RETRY_D days
    assert N.onboarded(con) == {"census:1", "census:2", "census:4"}


def _report(name, read, stopped="no", cap="none"):
    p = TMP / f"onboard-{name}.md"
    p.write_text(f"# Onboarding {name}\n\n- Run: a -> b, wall 336 s; status **partial** (58 sites left); max sites {cap}\n"
                 f"- Map: 1 tiles\n\n- This run: {read} sites read (verdicts {{}}), 0 by a recent website-check verdict, "
                 f"0 to retry; requests 9; extra deal / menu pages read by the always-follow rule: 0; stopped: {stopped}\n")
    return str(p)


def test_a_settled_area_rests_whatever_its_share():
    # (2026-12-16) Jacksonville at 94.5%: its last run read its pool to the end and found 1 site; taken again every run
    con = fresh_db()
    now = datetime.now(timezone.utc)
    rows = [("census:s1", 1054, 996, now, _report("s1", 1)),                        # settled: 1 read, uncut
            ("census:s2", 1054, 996, now, _report("s2", 40)),                       # still reading sites: take again
            ("census:s3", 373, 101, now, _report("s3", 0, "stop time (after mapping)")),   # cut short
            ("census:s4", 373, 101, now, _report("s4", 2, cap="50")),               # a capped run proves nothing
            ("census:s5", 1054, 996, now - timedelta(days=9), _report("s5", 1)),   # settled, but RETRY_D passed
            ("census:s6", 1054, 996, now, str(TMP / "missing.md")),                 # no report: take again
            ("census:s7", 1054, 996, now, _report("s7", 21))]                       # 21 <= 2% of 1054: settled
    for k, si, sc, last, rep in rows:
        con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened, last_run_at, last_report) "
                    "VALUES (?,?,?,?,?,?,?)", (k, k, "partial", si, sc, last.isoformat(), rep))
    con.commit()
    assert N.done_areas(con, now) == {"census:s1", "census:s7"}, N.done_areas(con, now)
    # settled is not onboarded: the 100k+ coverage line keeps counting the 95% rule only
    assert N.onboarded(con) == set()
    # a queue of only settled areas counts as a finished first pass (else every run would end 'queue done')
    q = {"queue": [{"key": "census:s1"}, {"key": "census:s7"}]}
    assert N.first_pass_done(con, q) and not N.first_pass_done(con, {"queue": [{"key": "census:s2"}]})


def test_jobs_lift_the_open_file_limit():
    import resource
    from dealfinder.atlas import jobs
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))      # what launchd starts a job with
        got = jobs.raise_open_files()
        want = jobs.OPEN_FILES if hard == resource.RLIM_INFINITY else min(jobs.OPEN_FILES, hard)
        assert got == want == resource.getrlimit(resource.RLIMIT_NOFILE)[0], (got, want)
        assert jobs.raise_open_files(64) == got                          # never lowers it
        assert N.open_files().startswith("fds ") and N.open_files().endswith(f"/{got}"), N.open_files()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_maintenance_once_the_first_pass_is_done_within_a_daily_budget():
    con = fresh_db()
    q = {"built_at": store.now_iso(), "venues_est": 0, "sites_est": 0, "areas": 2, "queue": [
        {"spec": "census:0800010", "key": "census:0800010", "name": "M1", "venues_est": 10, "sites_est": 5,
         "at": [0, 0]},
        {"spec": "census:0800020", "key": "census:0800020", "name": "M2", "venues_est": 10, "sites_est": 5}]}
    Path(os.environ["ATLAS_NATIONAL_QUEUE"]).write_text(json.dumps(q))
    old = "2026-12-01T00:00:00+00:00"
    for k in ("census:0800010", "census:0800020"):
        con.execute("INSERT INTO onboarded_area (area_key, name, status, tiles, last_run_at, sites, screened) VALUES "
                    "(?,?,?,?,?,?,?)", (k, k, "complete", json.dumps([f"t-{k}"]), old, 10, 10))
    # M2's tile was re-loaded since its last run (a new extract): its new venues are due
    con.execute("INSERT INTO venue_tiles VALUES (?,?,?,?,?)", ("t-census:0800020", "2026-12-10T00:00:00+00:00", 5,
                                                              "ok", None))
    con.execute("INSERT INTO venue_tiles VALUES (?,?,?,?,?)", ("t-census:0800010", "2026-11-01T00:00:00+00:00", 5,
                                                              "ok", None))
    con.commit()
    assert N.first_pass_done(con, q)
    assert [c["key"] for c in N.refreshed_areas(con, q)] == ["census:0800020"]
    jobs_run, rp = [], []
    real = (N._job, O.run_parallel, O.morning_busy)
    from dealfinder.atlas import jobs
    real_b = jobs.backup_db
    clock = [0.0]
    real_mono = N.time.monotonic

    def fake_job(args, wall, log=None):
        jobs_run.append((args[0], wall))
        clock[0] += wall               # each step uses its whole wall
        return {"rc": 0}

    def fake_rp(specs, parallel=2, log=None, **kw):
        rp.append(list(specs))
        clock[0] += 600
        return {"areas": {s: {"status": "complete"} for s in specs}, "sites_read": 7}
    try:
        N._job, O.run_parallel, O.morning_busy = fake_job, fake_rp, (lambda con=None: None)
        jobs.backup_db = lambda *a, **k: "b.db"
        N.time.monotonic = lambda: real_mono() + clock[0]
        r = N.run(log=lambda *_: None, report=False, maint_hours=3, now=lambda: datetime(2026, 12, 15, 12, 0))
        assert r["mode"] == "maintenance" and r["stopped"] == "maintenance done today", r
        assert [j[0] for j in jobs_run] == ["rescreen", "find-sites"], jobs_run
        assert round(jobs_run[0][1]) == 4860 and round(jobs_run[1][1]) == 2160, jobs_run
        assert rp == [["census:0800020"]]
        assert 2.0 < r["used_today_h"] <= 3.0, r
        # the same day again: every step is done, nothing runs, the run ends at once
        jobs_run.clear()
        rp.clear()
        r = N.run(log=lambda *_: None, report=False, maint_hours=3, now=lambda: datetime(2026, 12, 15, 19, 0))
        assert jobs_run == [] and rp == [] and r["stopped"].startswith("maintenance"), r
        # a smaller budget is a cap: the second step gets only what is left
        day = N._day()
        con.execute("DELETE FROM meta WHERE k=?", (f"national:maint:{day}",))
        con.commit()
        r = N.run(log=lambda *_: None, report=False, maint_hours=1, now=lambda: datetime(2026, 12, 15, 12, 0))
        assert round(jobs_run[0][1]) == 1620 and r["used_today_h"] <= 1.0 and r["stopped"].startswith("maintenance"), r
        # first pass not done: the normal loop, no maintenance
        con.execute("UPDATE onboarded_area SET status='partial', screened=1 WHERE area_key='census:0800020'")
        con.commit()
        assert not N.first_pass_done(con, q)
    finally:
        N._job, O.run_parallel, O.morning_busy = real
        jobs.backup_db = real_b
        N.time.monotonic = real_mono


def test_the_committed_seed_is_the_census_100k_list():
    b = json.loads((ROOT / "data" / "seed" / "place_pop_100k.json").read_text())
    ps = b["places"]
    assert len(ps) == 342 and all(p["pop2024"] >= 100_000 for p in ps)
    assert ps[0]["name"] == "New York" and [p["pop2024"] for p in ps] == sorted((p["pop2024"] for p in ps), reverse=True)
    names = {(p["name"], p["state"]) for p in ps}
    assert ("Ontario", "CA") in names and ("Broken Arrow", "OK") in names
    assert b["source"].startswith("https://www2.census.gov/programs-surveys/popest/")


def test_plan_counts_what_is_left():
    con = fresh_db()
    q = {"built_at": store.now_iso(), "venues_est": 30, "sites_est": 30, "areas": 2, "queue": [
        {"spec": "census:0600001", "key": "census:0600001", "name": "A", "venues_est": 20, "sites_est": 20},
        {"spec": "census:0600002", "key": "census:0600002", "name": "B", "venues_est": 10, "sites_est": 10}]}
    con.execute("INSERT INTO onboarded_area (area_key, name, status) VALUES ('census:0600001', 'A', 'complete')")
    con.commit()
    p = N.plan(con, queue=q, sites_per_h=5)
    assert p["areas_left"] == 1 and p["sites_left_est"] == 10 and p["hours_left"] == 2.0, p
    con.execute("INSERT INTO onboarded_area (area_key, name, status, sites, screened) VALUES "
                "('census:0600002', 'B', 'partial', 3, 1)")
    con.execute("UPDATE onboarded_area SET sites=5 WHERE area_key='census:0600001'")
    con.commit()
    p = N.plan(con, queue=q, sites_per_h=5)
    # ratio (5 + 3) / (20 + 10); B: 10 x 0.267 = 3 expected, 1 already screened
    assert p["screen_ratio"] == 0.267 and p["sites_to_screen_est"] == 2 and p["hours_left"] == 0.4, p


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
