"""Offline tests for the one path of third-party API calls (dealfinder/atlas/thirdparty.py; docs/DECISIONS.md
2026-11-27 "One path for third-party API calls" and "Review of #80").

No network at all: every socket connect and host lookup raises in this process (and in the child processes of
the rate-limit test), and thirdparty.TRANSPORT is replaced by a mock that records each request. Own temporary DB,
rest file and request log; nothing depends on the date the test runs or on the local OSM extract.

    .venv/bin/python tests/atlas/test_thirdparty.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHILD = len(sys.argv) > 2 and sys.argv[1] == "--child"
TMP = Path(sys.argv[3]) if CHILD else Path(tempfile.mkdtemp(prefix="atlas_thirdparty_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / ("child.db" if CHILD else "atlas0.db"))
if not CHILD:                    # a child shares the parent's rest file and request log (its environment)
    os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
    os.environ["ATLAS_THIRD_PARTY_DB"] = str(TMP / "third_party.db")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_CONTACT", None)
os.environ.pop("ATLAS_NOMINATIM_RUN_CAP", None)
os.environ.pop("ATLAS_REPLAY", None)
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))


def _no_net(*a, **k):
    raise AssertionError("a real network call in a unit test")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = _no_net

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import netguard, store, thirdparty as tp  # noqa: E402
from dealfinder.atlas import venues as V  # noqa: E402

NOM = "https://nominatim.openstreetmap.org/search?q=North+Park&format=jsonv2"
NOM_HOST = "nominatim.openstreetmap.org"
TYPED = "geocode-typed"
SENT: list = []
assert tp.GAP_S[NOM_HOST] >= 1.0 and tp.NOMINATIM_MIN_GAP_S >= 1.0, "Nominatim: at most 1 request a second"
assert tp._gap(NOM_HOST) >= 1.0
tp.GAP_S[NOM_HOST] = 0.05           # (only to keep these tests quick)
tp.NOMINATIM_MIN_GAP_S = 0.0
# (2026-11-27) the owner's table: Nominatim "api-client" (his decision, typed places only); every other host honours
assert tp.ROBOTS[NOM_HOST] == "api-client", "the owner set Nominatim to api-client on 2026-11-27"
# (2026-12-15) Geofabrik is "honour" again (its robots.txt disallows *.osm.pbf and *.md5); the extract reads the
# planet from osm-pds, also "honour". Nominatim is the ONE api-client host, and it is named on the public bot page
GEO = "download.geofabrik.de"
assert tp.ROBOTS[GEO] == "honour" and tp.ROBOTS[tp.OSM_PDS_HOST] == "honour"
assert [h for h, m in tp.ROBOTS.items() if m != "honour"] == [NOM_HOST] and tp.ROBOTS_DEFAULT == "honour", \
    "every other host honours robots.txt (Overpass stays off: the owner chose the local extract)"
assert tp.ROBOTS_SCOPE == {}, "no scoped exemption is left"
assert tp.POLICY[NOM_HOST] == {"geocode-typed"}, "the policy table is unchanged: typed places only"
ROBOTS_NOM = b"User-agent: ia_archiver\nAllow: /\n\nUser-agent: *\nDisallow: /search\nDisallow: /reverse\n"
ROBOTS_OVERPASS = b"User-agent: *\nDisallow: /api/\n"


def transport(answers: dict | None = None, robots: tuple = (404, b"")):
    """A mock TRANSPORT: robots.txt answers `robots`; any other URL the first matching (substring -> (status, headers,
    body)) of `answers`, else 200 with an empty JSON list. Records (time, method, url, headers)."""
    def t(method, url, data, headers, timeout, sink=None):
        SENT.append((time.time(), method, url, dict(headers)))
        if url.endswith("/robots.txt"):
            return robots[0], {}, robots[1]
        for k, v in (answers or {}).items():
            if k in url:
                return v
        if sink is not None:
            sink.write(b"PK")
            return 200, {}, b""
        return 200, {"Content-Type": "application/json"}, b"[]"
    return t


def fresh(answers=None, robots=(404, b"")):
    """Clean state: a new rest file, request log and DB; this process starts a new run."""
    fresh.n = getattr(fresh, "n", 0) + 1
    os.environ["ATLAS_REST_FILE"] = str(TMP / f"rests{fresh.n}.json")
    os.environ["ATLAS_THIRD_PARTY_DB"] = str(TMP / f"third_party{fresh.n}.db")
    store.DB = TMP / f"atlas{fresh.n}.db"
    lf._REST.clear()
    lf._LADDER.clear()
    tp.new_run()
    V._label_retry.clear()
    SENT.clear()
    tp.TRANSPORT = transport(answers, robots)
    # this test runs on a temporary DB, which run_cap treats as a replay (cap 0): a bounded test sets the cap itself
    os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "50"
    return store.connect()


def api_calls():
    return [s for s in SENT if not s[2].endswith("/robots.txt")]


def raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc as e:
        return e
    raise AssertionError(f"{fn.__name__} did not raise {exc.__name__}")


def test_rate_limit_across_three_processes():
    """Three processes asking the same host at once take turns: no two requests (robots.txt included) closer than
    the host's gap, across all three."""
    fresh()
    env = {**os.environ, "DEALFINDER_ATLAS_DB": str(TMP / "child.db")}
    outs = [TMP / f"child{i}.json" for i in range(3)]
    procs = [subprocess.Popen([sys.executable, __file__, "--child", str(o), str(TMP)], env=env) for o in outs]
    for p in procs:
        assert p.wait(timeout=60) == 0
    times = sorted(t for o in outs for t in json.loads(o.read_text()))
    assert len(times) == 3 * (1 + 4), times            # each child: its robots.txt and 4 lookups
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= 0.3 - 0.02, gaps                 # the test host's gap is 0.3 s
    rows = tp.report("2000-01-01")["rows"]
    assert sum(r["n"] for r in rows if r["purpose"] == "child-lookup" and r["status"] == "200") == 12, rows
    print(f"   3 processes, 15 requests: smallest gap {min(gaps):.3f}s (gap 0.3s), mean {sum(gaps) / len(gaps):.3f}s")


def test_a_late_wake_never_shortens_the_gap():
    """(2026-12-21) a process woken late sent right before the next one's booked turn."""
    import threading
    import types
    fresh()
    tp.GAP_S["late.test"] = 0.3
    starts, first, real = [], [True], tp.time

    def sleep(s):
        late = first[0]
        first[0] = False
        real.sleep(s + (0.2 if late else 0.0))          # the first sleeper oversleeps
    tp.time = types.SimpleNamespace(time=real.time, sleep=sleep, monotonic=real.monotonic, strftime=real.strftime,
                                    gmtime=real.gmtime)
    try:
        def ask():
            tp._reserve("late.test", None)
            starts.append(real.time())
        ask()
        ts = [threading.Thread(target=ask) for _ in range(3)]
        for t in ts:
            t.start()
            real.sleep(0.02)
        [t.join(10) for t in ts]
    finally:
        tp.time = real
        tp.GAP_S.pop("late.test", None)
    gaps = [b - a for a, b in zip(sorted(starts), sorted(starts)[1:])]
    assert len(starts) == 4 and min(gaps) >= 0.3 - 0.02, gaps


def child(out: str) -> None:
    tp.GAP_S["pace.test"] = 0.3
    tp.TRANSPORT = transport()
    for i in range(4):
        tp.request(f"https://pace.test/api?i={i}", "child-lookup")
    Path(out).write_text(json.dumps([s[0] for s in SENT]))


def test_nominatim_only_for_typed_places():
    """(review of #80) Nominatim's policy: no systematic queries, "including reverse queries in a grid", no periodic
    bulk use. Nothing but a typed place is sent, and area_label / a venue's address never call it."""
    fresh()
    for url, purpose in (("https://nominatim.openstreetmap.org/reverse?lat=40.1&lon=-73.1", "area-label"),
                         ("https://nominatim.openstreetmap.org/reverse?lat=40.1&lon=-73.1", "reverse"),
                         (NOM, "geocode"), (NOM, "address")):
        raises(tp.NotAllowed, tp.request, url, purpose)
    assert not SENT, "nothing sent, not even robots.txt"
    rows = tp.report("2000-01-01")["rows"]
    assert {r["status"] for r in rows} == {"not-sent:policy"} and not tp.report("2000-01-01")["sent"], rows
    # the old reverse path through venues is refused too, and area_label / _geocode_address never ask
    raises(tp.NotAllowed, V._nominatim, "reverse", {"lat": "40.1", "lon": "-73.1", "zoom": 16})
    assert V.area_label(41.51, -100.51).startswith("near ")
    assert V._geocode_address("100 Main St", 40.7, -74.0, 300) is None
    assert not SENT
    tp.request(NOM, TYPED)                                # a typed place is the one use left
    assert [s[2].split("?")[0] for s in SENT] == ["https://nominatim.openstreetmap.org/search"], \
        "(owner's table: api-client) no robots.txt read, the search itself"


def test_robots_table_per_host():
    """(review of #80; owner's decision 2026-11-27) An entry set to "honour" obeys the host's robots.txt: Nominatim's
    and overpass-api.de's real ones (read 2026-11-27: both disallow their API paths for all agents) keep them off and
    the callers fall back. The committed entry for Nominatim is "api-client" (the owner's): the robots.txt read is
    skipped, and every other rule (the policy, cap, pace, ladder) still applies. Overpass stays "honour"."""
    old = tp.ROBOTS[NOM_HOST]
    fresh(robots=(200, ROBOTS_NOM))
    tp.ROBOTS[NOM_HOST] = "honour"                        # (test only: how the host behaved before the decision)
    try:
        _robots_honoured()
    finally:
        tp.ROBOTS[NOM_HOST] = old
    _robots_overpass_and_api_client()


def _robots_honoured():
    raises(tp.RobotsDisallow, tp.request, NOM, TYPED)
    raises(tp.RobotsDisallow, tp.request, NOM + "&again", TYPED)
    assert [s[2] for s in SENT] == ["https://nominatim.openstreetmap.org/robots.txt"], "robots.txt read once, no call"
    assert not lf.ladder_get(NOM_HOST), "a disallow is not a refusal"
    # the ask falls back to the offline gazetteer, at once, instead of "try again"
    t0 = time.monotonic()
    got = V.geocode_place("North Park")
    took = time.monotonic() - t0
    assert got is not None and got["ambiguous"] and \
        {"North Park, Chicago, IL", "North Park, San Diego, CA"} <= {a["label"] for a in got["alternatives"]}, got
    assert len(api_calls()) == 0 and took < 1.0, took
    print(f"   typed place with Nominatim off: gazetteer answer in {took * 1000:.0f} ms")


def _robots_overpass_and_api_client():
    # Overpass: the main instance's robots.txt disallows /api/ for everyone; the tile fetch is told "refused"
    fresh(robots=(200, ROBOTS_OVERPASS))
    e = raises(RuntimeError, V._overpass_request, V.MIRRORS[0], "[out:json];node(1,2,3,4);out;", 10)
    import re
    assert re.match(V._REFUSED_ERR, str(e)), e
    assert api_calls() == []
    # the owner's entry (committed): robots.txt not consulted for that host; every other rule still applies
    old = tp.ROBOTS[NOM_HOST]
    try:
        fresh(robots=(200, ROBOTS_NOM))
        assert tp.robots_mode(NOM_HOST) == "api-client"
        tp.request(NOM, TYPED)
        assert [s[2].split("?")[0] for s in SENT] == ["https://nominatim.openstreetmap.org/search"]
        raises(tp.NotAllowed, tp.request, "https://nominatim.openstreetmap.org/reverse?lat=1&lon=2", "area-label")
        tp.ROBOTS[NOM_HOST] = "anything else"
        assert tp.robots_mode(NOM_HOST) == "honour", "an unknown value reads as honour"
    finally:
        tp.ROBOTS[NOM_HOST] = old


def test_nominatim_429_rests_host_and_later_calls_are_skipped():
    fresh({"search": (429, {"Retry-After": "120"}, b"")})
    raises(tp.Refused, tp.request, NOM, TYPED)
    assert len(api_calls()) == 1
    s = lf.ladder_get(NOM_HOST)
    assert s and s["level"] == 1 and s["status"] == 429, s
    assert s["until"] - time.time() > 71 * 3600, "the first refusal rests 72 h (the ladder's first step)"
    assert lf.resting(NOM), "the shared rest store has the host"
    for _ in range(3):
        raises(tp.Refused, tp.request, NOM, TYPED)
    assert len(api_calls()) == 1, "never retried around the refusal"
    tp.new_run()                                          # a later run in this process: the ladder rest holds
    raises(tp.Refused, tp.request, NOM, TYPED)
    assert len(api_calls()) == 1
    statuses = {r["status"]: r["n"] for r in tp.report("2000-01-01")["rows"] if r["purpose"] == TYPED}
    assert statuses["429"] == 1 and statuses["not-sent:stopped"] == 3 and statuses["not-sent:resting"] == 1, statuses
    # the step is the shared ladder's (lf.rest, kind "api"): a refusal after the 72 h rest climbs to 30 days, as for
    # pages (tests/atlas/test_refusal_ladder.py); here, the next step from this state
    s2 = lf.ladder_step(NOM_HOST, 429, "again", now=s["until"] + 60)
    assert s2["level"] == 2 and s2["until"] - s["until"] > 29 * 86400, s2
    # and a typed place in an ask falls back to the gazetteer, not "try again"
    assert V.geocode_place("North Park") is not None


def test_403_and_retry_after_on_5xx_rest_the_host():
    fresh({"census": (403, {}, b""), "socrata.test": (503, {"Retry-After": "600"}, b"")})
    for url in ("https://www2.census.gov/geo/x.zip", "https://socrata.test/resource/a.json"):
        raises(tp.Refused, tp.request, url, "t")
    assert lf.ladder_get("www2.census.gov")["status"] == 403
    assert lf.ladder_get("socrata.test")["status"] == 503
    assert set(tp.stopped()) == {"www2.census.gov", "socrata.test"}
    fresh({"x.test": (500, {}, b"")})                      # a 5xx with no Retry-After: an error, not a refusal
    e = raises(tp.HTTPStatus, tp.request, "https://x.test/a", "t")
    assert e.status == 500
    assert not lf.ladder_get("x.test") and not tp.stopped()


def test_overpass_429_is_a_pause_then_a_refusal():
    """(review of #80) overpass-api.de documents 429 as its rate-limit answer: the first one pauses the mirror for
    max(Retry-After, 30 s) across our processes (no ladder rest, not retried in that fetch); the second in the run
    stops it and climbs its ladder. A 403 rests it at once."""
    fresh({"interpreter": (429, {"Retry-After": "45"}, b"")})
    host = "overpass-api.de"
    e = raises(RuntimeError, V._overpass_request, V.MIRRORS[0], "[out:json];node(1,2,3,4);out;", 10)
    import re
    assert re.match(V._REFUSED_ERR, str(e)), e
    assert not lf.ladder_get(host), "one 429 is a slow-down, not a refusal"
    con = tp._connect()
    next_at = con.execute("SELECT next_at FROM pace WHERE host=?", (host,)).fetchone()[0]
    con.close()
    assert next_at - time.time() > 40, "paused for the Retry-After (45 s) in the shared pace table"
    # within the pause an ask-time fetch is not sent (its wait is bounded); nothing retried around the pause
    raises(RuntimeError, V._overpass_request, V.MIRRORS[0], "q", 10)
    assert len(api_calls()) == 1
    rows = {r["status"]: r["n"] for r in tp.report("2000-01-01")["rows"] if r["purpose"] == "overpass-tiles"}
    assert rows == {"429": 1, "not-sent:busy": 1}, rows
    # the pause over, a second 429 in the same run: a refusal (stop + 72 h ladder rest)
    tp._NEXT.pop(host, None)
    con = tp._connect()
    con.execute("UPDATE pace SET next_at=0 WHERE host=?", (host,))
    con.close()
    raises(RuntimeError, V._overpass_request, V.MIRRORS[0], "q", 10)
    s = lf.ladder_get(host)
    assert s and s["status"] == 429 and s["level"] == 1, s
    assert host in tp.stopped() and len(api_calls()) == 2
    raises(RuntimeError, V._overpass_request, V.MIRRORS[0], "q", 10)
    assert len(api_calls()) == 2
    # a 403: rested at once
    fresh({"interpreter": (403, {}, b"")})
    raises(RuntimeError, V._overpass_request, V.MIRRORS[1], "q", 10)
    assert lf.ladder_get("overpass.private.coffee")["status"] == 403
    # a 429 from a host not documented that way (Socrata) is a refusal at once
    fresh({"data.ny.gov": (429, {}, b"")})
    raises(tp.Refused, tp.request, "https://data.ny.gov/resource/x.json", "socrata:sla")
    assert lf.ladder_get("data.ny.gov")["status"] == 429


def test_per_run_cap():
    fresh()
    os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "3"
    try:
        for i in range(3):
            tp.request(NOM + f"&i={i}", TYPED)
        for i in range(2):
            raises(tp.Capped, tp.request, NOM + "&more", TYPED)
        assert len(api_calls()) == 3
        # the cap is per host: other hosts are not capped
        tp.request("https://data.ny.gov/resource/x.json", "socrata:sla")
        r = tp.report("2000-01-01")
        assert r["sent"][NOM_HOST] == 3, r    # 3 lookups (api-client: no robots.txt read)
        caps = sum(x["n"] for x in r["rows"] if x["status"] == "not-sent:cap")
        assert caps == 2, r
        # a long-lived server: the count starts again once RUN_WINDOW_S has passed since the window opened
        tp._SENT[NOM_HOST][0] -= tp.RUN_WINDOW_S + 1
        tp.request(NOM + "&next-day", TYPED)
        assert tp._SENT[NOM_HOST][1] == 1
        tp.new_run()                                      # a new run starts a new count
        tp.request(NOM + "&again", TYPED)
    finally:
        os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "50"
    _replay_caps()


def _replay_caps():
    """(2026-11-27, owner's decision) A replay never loops typed places through Nominatim: cap 0 under ATLAS_REPLAY=1
    (whatever ATLAS_NOMINATIM_RUN_CAP says) and, by default, in a process on a DB copy (every panel / eval runner);
    the live default DB keeps the interactive cap of 50."""
    keep = {k: os.environ.get(k) for k in ("ATLAS_NOMINATIM_RUN_CAP", "ATLAS_REPLAY", "DEALFINDER_ATLAS_DB")}
    keep_db = store.DB
    live = str(ROOT / "data" / "atlas.db")
    try:
        os.environ.pop("ATLAS_NOMINATIM_RUN_CAP", None)
        os.environ.pop("ATLAS_REPLAY", None)
        os.environ.pop("DEALFINDER_ATLAS_DB", None)
        # (review of #82) replay() reads the store this process uses (store.DB); these lines only compare paths, the
        # live file is never opened
        store.DB = Path(live)
        assert not tp.replay() and tp.run_cap(NOM_HOST) == 50, "the live server / CLI: the default cap"
        os.environ["DEALFINDER_ATLAS_DB"] = live
        assert not tp.replay() and tp.run_cap(NOM_HOST) == 50, "the live DB named explicitly is still live"
        store.DB = keep_db
        os.environ.pop("DEALFINDER_ATLAS_DB", None)
        assert tp.replay() and tp.run_cap(NOM_HOST) == 0, "(review of #82) a copy set in code, not by the variable"
        os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "panel-copy.db")
        assert tp.replay() and tp.run_cap(NOM_HOST) == 0, "a DB copy (a panel or eval runner): no lookups"
        os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "7"
        assert tp.run_cap(NOM_HOST) == 7, "an explicit cap on a copy (a bounded A/B) is honoured"
        os.environ["ATLAS_REPLAY"] = "1"
        assert tp.run_cap(NOM_HOST) == 0, "ATLAS_REPLAY=1 wins over any cap"
        os.environ.pop("DEALFINDER_ATLAS_DB", None)
        store.DB = Path(live)
        assert tp.run_cap(NOM_HOST) == 0, "... on the live DB too"
        store.DB = keep_db
        os.environ.pop("ATLAS_REPLAY", None)
        # (review of #82) every `jobs` command runs as a replay (batch): cap 0, and the variable is put back after
        from dealfinder.atlas import jobs
        seen = {}
        real_run = jobs._run
        jobs._run = lambda a, ap: seen.update(replay=os.environ.get("ATLAS_REPLAY"), cap=tp.run_cap(NOM_HOST)) or 0
        try:
            os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "50"
            jobs.main(["status"])
        finally:
            jobs._run = real_run
        assert seen == {"replay": "1", "cap": 0} and os.environ.get("ATLAS_REPLAY") is None, seen
        os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "x"
        store.DB = Path(live)
        assert tp.run_cap(NOM_HOST) == 50 and tp.run_cap("data.ny.gov") is None
        store.DB = keep_db
        assert tp.run_cap(NOM_HOST) == 0, "an unreadable cap on a copy: 0"
        # the cap in force refuses before anything is sent, and the ask falls back to the gazetteer
        os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "panel-copy.db")
        os.environ.pop("ATLAS_NOMINATIM_RUN_CAP", None)
        tp.new_run()
        SENT.clear()
        raises(tp.Capped, tp.request, NOM, TYPED)
        got = V.geocode_place("North Park")
        assert got is not None and not SENT, "a replay sends nothing; the gazetteer answers"
    finally:
        store.DB = keep_db
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_burst_ceiling_and_cache():
    """(review of #82) The live server answering a loop of asks (an agent replaying a panel over HTTP) is not a
    replay by any flag: the ceilings hold it. At most ATLAS_NOMINATIM_PER_MIN lookups in any 60 s and _PER_DAY in any
    24 h, across processes and restarts (the request log), then the gazetteer answers; a typed place already asked,
    found or not, costs no second request."""
    keep = {k: os.environ.get(k) for k in ("ATLAS_NOMINATIM_PER_MIN", "ATLAS_NOMINATIM_PER_DAY")}
    assert tp.ceiling(NOM_HOST) == (10, 50) and tp.ceiling("data.ny.gov") is None, "the committed ceilings"
    fresh()
    os.environ["ATLAS_NOMINATIM_PER_MIN"], os.environ["ATLAS_NOMINATIM_PER_DAY"] = "3", "5"
    try:
        for i in range(3):
            tp.request(NOM + f"&b={i}", TYPED)
        raises(tp.Capped, tp.request, NOM + "&b=3", TYPED)
        assert len(api_calls()) == 3
        # a minute later (the log's rows and this process's own times moved back 61 s): two more, then the day's 5
        con = tp._connect()
        ago = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat(timespec="seconds")
        con.execute("UPDATE request_log SET at=? WHERE host=?", (ago, NOM_HOST))
        con.close()
        tp._TIMES[NOM_HOST] = [t - 61 for t in tp._TIMES[NOM_HOST]]
        tp.request(NOM + "&b=4", TYPED)
        tp.request(NOM + "&b=5", TYPED)
        raises(tp.Capped, tp.request, NOM + "&b=6", TYPED)
        tp.new_run()                                      # a restart: this process's own count is gone, the log is not
        raises(tp.Capped, tp.request, NOM + "&b=7", TYPED)
        assert len(api_calls()) == 5
        r = tp.report("2000-01-01")
        st = {x["status"]: x["n"] for x in r["rows"] if x["host"] == NOM_HOST}
        assert st.get("not-sent:minute") == 1 and st.get("not-sent:day") == 2, st
        # past the ceiling a typed place falls back to the offline gazetteer, nothing sent
        SENT.clear()
        got = V.geocode_place("North Park")
        assert got is not None and not SENT
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    # the cache: a hit and a miss each cost one request, ever (the miss is not re-asked after a day)
    fresh({"nominatim": (200, {}, b"[]")})
    assert V.geocode_place("Zzqx Nowhere") is None and V.geocode_place("zzqx nowhere") is None
    assert len(api_calls()) == 1, api_calls()
    con = store.connect()
    v = json.loads(con.execute("SELECT v FROM meta WHERE k='geo5:zzqx nowhere'").fetchone()[0])
    assert v == [], v
    real_now = V._now
    V._now = lambda: real_now() + 3 * 86400
    try:
        assert V.geocode_place("Zzqx Nowhere") is None and len(api_calls()) == 1, "a miss is kept for good"
    finally:
        V._now = real_now


def test_request_log_rows():
    fresh()

    def t(method, url, data, headers, timeout, sink=None):
        SENT.append((time.time(), method, url, dict(headers)))
        if "boom.test" in url and not url.endswith("robots.txt"):
            raise OSError("connection reset")
        return (404, {}, b"") if url.endswith("robots.txt") else (200, {}, b"[]")
    tp.TRANSPORT = t
    tp.request(NOM + "&lat=40.12345&lon=-73.98765", TYPED)
    raises(tp.Unavailable, tp.request, "https://boom.test/x?secret=1", "socrata:dohmh")
    con = tp._connect()
    rows = [tuple(r) for r in con.execute("SELECT host, purpose, status FROM request_log ORDER BY id")]
    assert rows == [(NOM_HOST, TYPED, "200"),
                    ("boom.test", "robots.txt", "404"), ("boom.test", "socrata:dohmh", "error:OSError")], rows
    cols = [r[1] for r in con.execute("PRAGMA table_info(request_log)")]
    assert cols == ["id", "at", "run", "host", "purpose", "status", "ms"], cols
    dump = "\n".join(con.iterdump())
    con.close()
    for s in ("North", "40.123", "73.987", "secret", "q="):
        assert s not in dump, f"{s} must not be in the request log"
    rep = tp.report("2000-01-01")
    assert rep["sent"] == {NOM_HOST: 1, "boom.test": 2}, rep


def test_no_contact_unless_the_variable_is_set():
    fresh()
    tp.request(NOM, TYPED)
    uas = {s[3]["User-Agent"] for s in SENT}
    assert uas == {tp.APP_UA}, uas
    assert "contact" not in tp.APP_UA and "@" not in tp.APP_UA and "dealfinder-atlas" in tp.APP_UA
    fresh()
    os.environ["ATLAS_CONTACT"] = "ops@example.invalid\r\nX-Evil: 1"
    try:
        tp.request(NOM, TYPED)
    finally:
        os.environ.pop("ATLAS_CONTACT", None)
    uas = {s[3]["User-Agent"] for s in SENT}
    assert uas == {tp.APP_UA[:-1] + "; contact: ops@example.invalid X-Evil: 1)"}, uas
    assert V.UA == tp.APP_UA


def test_robots_refusal_and_unavailable():
    fresh(robots=(429, b""))                              # a refused robots.txt is a refusal (an "honour" host)
    raises(tp.Refused, tp.request, "https://www2.census.gov/geo/x.zip", "census")
    assert lf.ladder_get("www2.census.gov")["status"] == 429 and not api_calls()
    fresh(robots=(503, b""))                              # a 5xx robots.txt: not asked for STOP_RETRY_S, not forever
    raises(tp.Unavailable, tp.request, "https://data.ny.gov/resource/x.json", "socrata:sla")
    raises(tp.Refused, tp.request, "https://data.ny.gov/resource/x.json", "socrata:sla")
    assert len(SENT) == 1 and not lf.ladder_get("data.ny.gov")
    why, until = tp._STOPPED["data.ny.gov"]
    assert 0 < until - time.time() <= tp.STOP_RETRY_S
    tp._STOPPED["data.ny.gov"] = (why, time.time() - 1)   # the stop ends (a long-lived server asks again later)
    tp.TRANSPORT = transport()
    tp.request("https://data.ny.gov/resource/x.json", "socrata:sla")


def test_store_only_refuses_before_anything():
    fresh()
    with netguard.store_only("test-job"):
        raises(netguard.NetworkForbidden, tp.request, NOM, TYPED)
        assert V.area_label(41.51, -100.51).startswith("near ")
    assert not SENT and not tp.report("2000-01-01")["rows"], "nothing sent, nothing written"


def test_locked_or_missing_pace_file_does_not_stall():
    """A pace file another process holds locked costs a bounded wait (a few short SQLite timeouts), then this process
    paces alone; an ask-time call with max_wait_s waits no longer than that; a file that cannot be made is no file.
    Checked by the waits SQLite was given (`waits`), not by the clock: it counts its own naps, and at a low priority a
    wait of 0.33 s took 2.4 s."""
    fresh()
    tp._connect().close()
    waits, real = [], tp.sqlite3                          # the wait given to each statement that found the file locked

    class Con(sqlite3.Connection):
        def __init__(self, *a, timeout, **k):
            super().__init__(*a, timeout=timeout, **k)
            self.wait_s = timeout

        def execute(self, *a):
            try:
                return super().execute(*a)
            except sqlite3.OperationalError as e:
                if "locked" in str(e):
                    waits.append(self.wait_s)
                raise
    tp.sqlite3 = types.SimpleNamespace(**{**vars(real), "connect": Con})
    holder = sqlite3.connect(os.environ["ATLAS_THIRD_PARTY_DB"], isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        tp.request(NOM, TYPED, max_wait_s=1.0)            # an ask-time call first: its wait is a third of max_wait_s
        ask, waits[:] = list(waits), []
        tp._DB_DOWN["until"] = 0                          # (as if DB_DOWN_S had passed)
        tp.request("https://data.ny.gov/resource/x.json", "socrata:sla")
        batch, waits[:] = list(waits), []
        tp.request("https://data.ny.gov/resource/y.json", "socrata:sla")
    finally:
        tp.sqlite3 = real
        holder.execute("ROLLBACK")
        holder.close()
    assert ask == [1.0 / 3], ask
    # one bounded wait (robots.txt's turn), then the file is left alone, by the next call too
    assert batch == [tp.DB_TIMEOUT_S] and waits == [], (batch, waits)
    assert len(api_calls()) == 3
    tp._DB_DOWN["until"] = 0
    fresh()
    os.environ["ATLAS_THIRD_PARTY_DB"] = "/dev/null/no/such/dir/third_party.db"
    t0 = time.monotonic()
    tp.request(NOM, TYPED)
    assert time.monotonic() - t0 < 1.0 and len(api_calls()) == 1


def test_ask_time_geocode_latency_is_bounded():
    """Worst case an ask can wait for a typed place when Nominatim is on and slow: every lookup together within
    venues.NOMINATIM_BUDGET_S (plus one request timeout at most), then the gazetteer / 'try again'."""
    fresh()
    old = tp.ROBOTS[NOM_HOST]
    assert old == "api-client"                            # (the owner's committed entry: the on case)
    calls = []

    def slow(method, url, data, headers, timeout, sink=None):
        calls.append(time.monotonic())
        time.sleep(min(timeout, 1.0))
        raise TimeoutError("timed out")
    tp.TRANSPORT = slow
    oldt, oldb = V.NOMINATIM_TIMEOUT_S, V.NOMINATIM_BUDGET_S
    V.NOMINATIM_TIMEOUT_S, V.NOMINATIM_BUDGET_S = 1.0, 3.0   # scaled down 4x / 2.7x from 4 s / 8 s to keep it quick
    try:
        t0 = time.monotonic()
        try:
            V.geocode_place("Zzqx Placename")
        except V.GeocodeUnavailable:
            pass
        took = time.monotonic() - t0
        # (review of #82) one deadline per typed place: "FiDi" alone is two readings (two searches), still within
        # the budget, not one budget each
        t1 = time.monotonic()
        try:
            V.geocode_place("FiDi")
        except V.GeocodeUnavailable:
            pass
        took2 = time.monotonic() - t1
        # the fallback on a timeout: a place the offline gazetteer knows is answered from it, not "try again"
        t2 = time.monotonic()
        np_ = V.geocode_place("North Park")
        took3 = time.monotonic() - t2
    finally:
        tp.ROBOTS[NOM_HOST] = old
        V.NOMINATIM_TIMEOUT_S, V.NOMINATIM_BUDGET_S = oldt, oldb
    assert took <= 3.0 + 0.3 and took2 <= 3.0 + 0.3 and took3 <= 3.0 + 0.3, (took, took2, took3)
    assert np_ is not None and "North Park" in np_["label"], np_
    print(f"   slow Nominatim, budget 3 s / timeout 1 s: ask waited {took:.2f}s over {len(calls)} lookups; "
          f"FiDi {took2:.2f}s; North Park from the gazetteer in {took3:.2f}s")


def test_offline_label_and_area_city():
    con = fresh()
    i, j = 10000, -18000                                 # a made-up 3 x 3 block of label squares
    lat, lon = (i + 0.5) * V.LABEL_GRID_DEG, (j + 0.5) * V.LABEL_GRID_DEG
    with con:
        for di, dj in ((-1, 0), (1, 0), (0, 1)):
            con.execute("INSERT INTO meta (k, v) VALUES (?, ?)", (f"lbl:{i + di}_{j + dj}", "Elm Park, Testville, TS"))
    assert V.offline_label(lat, lon) == "Elm Park, Testville, TS"
    assert V.area_label(lat, lon) == "Elm Park, Testville, TS" and not SENT, "no lookup when the neighbours agree"
    assert V._meta_get(V._label_key(lat, lon)) is None, "an offline label is not cached as Nominatim's"
    assert V.area_city(lat, lon) == "Testville, TS"
    with con:
        con.execute("INSERT INTO meta (k, v) VALUES (?, ?)", (f"lbl:{i}_{j - 1}", "Oak Hill, Testville, TS"))
    assert V.offline_label(lat, lon) is None, "neighbours that disagree give no offline label"
    assert V.area_city(lat, lon) == "Testville, TS"
    assert set(V.cached_area_names(lat, lon)) == {"Elm Park, Testville, TS", "Oak Hill, Testville, TS"}, \
        "Nominatim's own cached labels only, never area_city"
    # nothing cached around: the bundled Census place outline (data/seed/city_bounds.json)
    assert V.area_city(40.7128, -74.0060) == "New York, NY" == V.census_city(40.7128, -74.0060)
    assert V.census_city(41.51, -100.51) is None and V.area_city(41.51, -100.51) is None
    assert not SENT



def test_every_robots_exception_is_stated_publicly_with_its_policy():
    """(2026-12-15) The public promise "robots.txt obeyed as written" names its one API exception: every host the
    ROBOTS table exempts is named on the bot page and in docs/CRAWL-RULES.md, with its usage policy's URL; and the
    limits the page states are the code's (1 a second, 10 a minute, 50 a day, every answer cached, typed places only)."""
    bot = (ROOT / "docs" / "bot" / "index.html").read_text()
    rules = (ROOT / "docs" / "CRAWL-RULES.md").read_text()
    exempt = [h for h, m in tp.ROBOTS.items() if m != "honour"]
    assert exempt == [NOM_HOST], exempt
    for doc in (bot, rules):
        assert NOM_HOST in doc and "https://operations.osmfoundation.org/policies/nominatim/" in doc
    assert "we make no exceptions" not in bot, "the old absolute wording is gone"
    assert "on every website we read" in bot and "One API exception" in bot
    assert tp.CEILING[NOM_HOST] == (10, 50) and "10 a minute and 50 a day" in bot
    assert tp.NOMINATIM_MIN_GAP_S >= 0.0 and "at most one request a second" in bot
    assert tp.POLICY[NOM_HOST] == {"geocode-typed"} and "a person typed" in bot
    # Geofabrik's robots.txt is obeyed: nothing is sent past it for the extract job (robots.txt read, then refused)
    srv_sent = []

    def geo(method, url, data, headers, timeout, sink=None):
        srv_sent.append(url)
        return (200, {}, b"User-agent: *\nDisallow: *.osm.pbf\nDisallow: *.md5\n") if url.endswith("/robots.txt") \
            else (200, {}, b"x")
    old = tp.TRANSPORT
    tp.TRANSPORT, tp.GAP_S[GEO] = geo, 0.0
    tp.new_run()
    try:
        for u in ("https://download.geofabrik.de/north-america/us-261126.osm.pbf",
                  "https://download.geofabrik.de/north-america/us-261126.osm.pbf.md5"):
            raises(tp.RobotsDisallow, tp.request, u, "osm-extract")
    finally:
        tp.TRANSPORT = old
    assert srv_sent == ["https://download.geofabrik.de/robots.txt"], srv_sent


if __name__ == "__main__":
    if CHILD:
        child(sys.argv[2])
        sys.exit(0)
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all thirdparty tests passed")
