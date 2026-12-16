"""Offline tests for the store-only guard (atlas/netguard.py, jobs.store_only_job; docs/DECISIONS.md 2026-11-27
"Store-only jobs cannot reach the network") and the ingest path that asked Nominatim for a venue already on file.

Each store-only job is run through jobs.main on a small invented graph while every store.connect() also tries to open
a connection and resolve a host: the test fails if any such attempt gets past the guard to the (stubbed, never real)
network below it. No network at all, no LLM. Own temporary DB; no test depends on the date it runs.

    .venv/bin/python tests/atlas/test_store_only.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_store_only_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / "morning.lock")
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

# the "network" under the guard: never real; records every attempt that reaches it
REACHED: list = []


def _reached(kind):
    def f(*a, **k):
        REACHED.append((kind, str(a[1] if kind == "connect" and len(a) > 1 else (a[0] if a else k))[:60]))
        raise OSError(f"no network in tests ({kind})")
    return f


socket.socket.connect = _reached("connect")
socket.socket.connect_ex = _reached("connect")
socket.create_connection = _reached("create_connection")
socket.getaddrinfo = _reached("getaddrinfo")

from dealfinder import llm  # noqa: E402
from dealfinder.atlas import jobs, netguard, rolling, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

NOMINATIM: list = []
_real_nominatim = _venues._nominatim


def _nominatim_recorder(path, params, max_wait_s=1.0):
    NOMINATIM.append((path, dict(params)))
    return _real_nominatim(path, params, max_wait_s)    # reaches the stubbed socket (or the guard) and fails


_venues._nominatim = _nominatim_recorder


def _model_reached(*a, **k):        # never a real model call: the backends are stubs that fail
    raise llm.LLMError("model reached")


llm._cli = llm._api = _model_reached

FRI = date(2031, 3, 7)
_WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MO = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
       "december")
URL = "https://kettle.test/specials"


def head(d: date) -> str:
    sfx = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{_WD[d.weekday()]} {_MO[d.month - 1]} {d.day}{sfx}"


def week_text() -> str:
    out = ["the copper kettle - specials skip to main content menu drinks specials events order specials"]
    for i in range(7):
        d = FRI + timedelta(days=i)
        es = ["$5 16oz copper cans 11:00 am - 02:00 am"] if d.weekday() in (4, 5) else []
        if d.weekday() == 1:
            es.append("taco tuesday $2 tacos 04:00 pm - 09:00 pm")
        if es:
            out.append(head(d) + " " + " ".join(es))
    out.append("book a party , opens in a new tab")
    return " ".join(out)


_n = [0]


def fresh_db():
    """A venue (its area label NOT cached: an ingest that asks for it would reach Nominatim), a stored row the parser
    replaces, the specials list's stored text, and a refresh link."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, 'https://kettle.test/',"
                " '100 Main St', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES ('old_cans', 'venue', 'node/7', "
                "'$5 cans Fri-Sat', ?, 'price_point', '[4, 5]', '11:00', '02:00', 'confirmed', 'active', '2031-03-01', "
                "'2031-03-01', '2031-03-01')", (json.dumps([{"name": "copper can", "price": 5}]),))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('old_cans', ?, 'kettle.test', 'venue_site', '$5 16oz copper cans', 1, '2031-03-01')", (URL,))
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at) VALUES ('old_cans', ?, '2031-03-01')", (URL,))
    t = week_text()
    con.execute("INSERT INTO site_page (url, site, role, venue_id, text, chars, read_at, src, status) VALUES "
                "(?, 'kettle.test', 'other', 'node/7', ?, ?, '2031-03-07T15:00:00+00:00', 'watch', 'ok')",
                (URL, t.encode(), len(t)))
    con.commit()
    assert not con.execute("SELECT 1 FROM meta WHERE k LIKE 'lbl:%'").fetchone()
    return con


def test_ingest_of_a_known_venues_row_asks_no_geocoder():
    """The path the live operator saw: rolling-rebuild -> rolling._ingest -> discover.ingest asked for the area's name
    (venues.area_label -> Nominatim reverse) for every venue whose label was not cached. Outside any guard: the
    path itself no longer asks."""
    con = fresh_db()
    NOMINATIM.clear()
    REACHED.clear()
    out = rolling.rebuild(con, dry_run=False)
    assert out["rows_stored"] >= 1, out
    assert NOMINATIM == [] and REACHED == [], (NOMINATIM, REACHED)


def _run_job(args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = jobs.main(args)
    return rc, buf.getvalue()


# every store.connect() inside a job also tries the network: the guard must refuse each try
PROBES: list = []
_real_connect = store.connect


def _probing_connect():
    for f, a in ((socket.create_connection, (("probe.example", 443),)), (socket.getaddrinfo, ("probe.example", 443))):
        try:
            f(*a)
            PROBES.append("opened")
        except netguard.NetworkForbidden:
            PROBES.append("refused")
        except OSError:
            PROBES.append("reached")
    try:
        subprocess.run(["curl", "--version"], capture_output=True, timeout=5)     # (no request either way)
        PROBES.append("subprocess ran")
    except netguard.NetworkForbidden:
        PROBES.append("refused")
    except (OSError, subprocess.SubprocessError):
        PROBES.append("subprocess ran")
    try:
        llm.extract("x", {"type": "object"}, timeout=1)
        PROBES.append("llm ran")
    except llm.LLMError as ex:
        PROBES.append("refused" if "store-only" in str(ex) else "llm ran")
    return _real_connect()


JOBS = [["rolling-rebuild", "--dry-run"], ["rolling-rebuild", "--apply"], ["drop-non-us"], ["drop-non-us", "--apply"],
        ["tiers", "--no-fetch", "--dry-run"], ["tiers", "--no-fetch"], ["housekeep"], ["housekeep", "--apply"],
        ["refresh-status"], ["refresh-status", "--json"],
        ["deal-override", "old_cans", "unserved", "--reason", "test"], ["deal-overrides"],
        ["deal-override", "old_cans", "restore"], ["repoint-dead", "--dry-run"], ["repoint-dead", "--apply"],
        ["status"], ["outcomes"], ["hosts"], ["windows", "--dry-run"], ["retag", "--dry-run"],
        ["reread", "--list"], ["refresh", "--link-only", "--dry-run"], ["chain-revalidate", "--no-fetch"],
        # (review of #79) also documented as no network
        ["rescreen", "--dry-run", "--sites", "5"], ["chain-agree"], ["chain-agree", "--apply"],
        # (2026-11-27) the third-party-only local rows' own-page search
        ["own-source", "--dry-run"], ["own-source", "--apply"]]


def test_store_only_jobs_cannot_open_a_socket():
    fresh_db()
    store.connect = _probing_connect
    try:
        for args in JOBS:
            PROBES.clear()
            REACHED.clear()
            NOMINATIM.clear()
            try:
                rc, out = _run_job(args)
            except SystemExit as ex:      # argparse: a job the CLI does not know
                raise AssertionError(f"{args}: exited {ex.code}") from None
            assert PROBES, f"{args}: the job never opened the store"
            assert set(PROBES) == {"refused"}, (args, sorted(set(PROBES)))
            assert REACHED == [] and NOMINATIM == [], (args, REACHED, NOMINATIM)
            assert netguard.active() is None, f"{args}: the guard outlived the job"
    finally:
        store.connect = _real_connect


def test_which_commands_are_store_only():
    import argparse
    ns = lambda **k: argparse.Namespace(**k)  # noqa: E731
    assert jobs.store_only_job(ns(cmd="rolling-rebuild", apply=True, classify=False)) == "rolling-rebuild"
    assert jobs.store_only_job(ns(cmd="rolling-rebuild", apply=True, classify=True)) == "rolling-rebuild --classify"
    assert jobs.store_only_job(ns(cmd="tiers", no_fetch=True)) == "tiers --no-fetch"
    assert jobs.store_only_job(ns(cmd="tiers", no_fetch=False)) is None
    assert jobs.store_only_job(ns(cmd="retag", llm_usd=0.5)) is None
    assert jobs.store_only_job(ns(cmd="refresh", link_only=False, dry_run=False)) is None
    for c in ("brands-refresh", "onboard", "watch", "venue-layers", "chain-review"):
        assert jobs.store_only_job(ns(cmd=c)) is None, c
    for c in ("drop-non-us", "housekeep", "refresh-status", "deal-override",
              "repoint-dead", "own-source"):
        assert jobs.store_only_job(ns(cmd=c)) == c, c
    # (review of #79) the rescreen's dry run and the audit's scoring are documented as no network too
    assert jobs.store_only_job(ns(cmd="rescreen", dry_run=True)) == "rescreen --dry-run"
    assert jobs.store_only_job(ns(cmd="rescreen", dry_run=False)) is None
    assert jobs.store_only_job(ns(cmd="refresh-audit", score=["k", "a"])) == "refresh-audit --score"
    assert jobs.store_only_job(ns(cmd="refresh-audit", score=None)) is None


def test_the_guard_restores_the_network_after_the_block_and_may_allow_the_model():
    with netguard.store_only("x"):
        try:
            socket.create_connection(("probe.example", 443))
            raise AssertionError("connected")
        except netguard.NetworkForbidden:
            pass
        with netguard.store_only("y"):            # nested: the outer one stays in force
            pass
        assert netguard.active() == "x"
    assert netguard.active() is None
    REACHED.clear()
    try:
        socket.create_connection(("probe.example", 443))
    except netguard.NetworkForbidden:
        raise AssertionError("still guarded") from None
    except OSError:
        pass
    assert REACHED, "the original socket functions were not restored"
    with netguard.store_only("rolling-rebuild --classify", allow_llm=True):
        assert netguard.llm_allowed()
        try:
            socket.getaddrinfo("probe.example", 443)
            raise AssertionError("resolved")
        except netguard.NetworkForbidden:
            pass


def test_review79_the_guard_has_no_side_doors():
    """(review of #79) host lookups outside getaddrinfo, UDP with no connect, a networked tool behind a shell or `env`,
    os.system and posix_spawn, and a thread are all refused; a local tool is not; everything is restored after."""
    import threading
    assert netguard.tool_in(["sh", "-c", "cd /tmp && claude -p hi"]) == "claude"
    assert netguard.tool_in("x=1; /usr/bin/curl -s https://a") == "curl"
    assert netguard.tool_in(["/usr/bin/env", "wget", "u"]) == "wget"
    assert netguard.tool_in(["pdftotext", "-l", "6", "-", "-"]) is None
    with netguard.store_only("probe"):
        for f, a in ((socket.gethostbyname, ("probe.example",)), (socket.gethostbyname_ex, ("probe.example",)),
                     (socket.gethostbyaddr, ("192.0.2.1",))):
            try:
                f(*a)
                raise AssertionError(f"{f.__name__} not refused")
            except netguard.NetworkForbidden:
                pass
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(b"x", ("192.0.2.1", 53))
            raise AssertionError("sendto not refused")
        except netguard.NetworkForbidden:
            pass
        finally:
            s.close()
        for cmd in (["sh", "-c", "claude -p hi"], ["/usr/bin/env", "curl", "--version"], "cd / && wget -V"):
            try:
                subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, timeout=5)
                raise AssertionError(f"{cmd} not refused")
            except netguard.NetworkForbidden:
                pass
        for f in (lambda: os.system("curl --version"), lambda: os.posix_spawnp("curl", ["curl", "--version"], {})):
            try:
                f()
                raise AssertionError("os-level spawn not refused")
            except netguard.NetworkForbidden:
                pass
        got = []

        def t():
            try:
                socket.create_connection(("probe.example", 443))
            except netguard.NetworkForbidden:
                got.append("refused")
            except OSError:
                got.append("reached")
        th = threading.Thread(target=t)
        th.start()
        th.join()
        assert got == ["refused"], got
        assert subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True).stdout.strip() == "1"
    assert socket.gethostbyname.__name__ != "f" and os.system.__name__ == "system"


def test_review80_ingest_branch_check_reads_only_labels_on_disk():
    """(review of #79, then #80) ingest's branch check reads the offline label first; a row that names another
    location (and would be dropped as another branch's) is checked against the Nominatim labels already on disk
    around the venue and the centre (venues.cached_area_names). No lookup is ever asked for (#80: no reverse queries in
    a grid), guarded or not."""
    from dealfinder.atlas import venues as V
    from dealfinder.atlas import discover
    con = fresh_db()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/8', 'The Copper Kettle', 'copper kettle', 'bar', 40.7900, -73.9700, ?, 'https://kettle.test/',"
                " '900 Other St', 'osm')", (store.cell_of(40.79, -73.97),))
    con.commit()
    asked = []
    real = discover._area_label

    def spy(lat, lon, network=True):
        asked.append(network)
        return "Briar Hollow, New York, NY" if network else "near New York"
    discover._area_label = spy
    import time
    from dealfinder import livefetch as lf
    try:
        v = dict(con.execute("SELECT * FROM venues WHERE venue_id='node/7'").fetchone())
        raw = rolling.raw_row(v, URL, {"text": "$5 16oz copper cans"},
                              {"items": [{"name": "copper can", "price": 5}], "deal_type": "price_point"},
                              {"days": [4], "start_time": "11:00", "end_time": "14:00"}, "rkettle0000001")
        raw["named_location"] = "Briar Hollow"          # the page says it is at a location not on our map
        page = "<html><body><p>Briar Hollow location: $5 16oz copper cans, Friday 11am - 2pm</p></body></html>"
        outs = {}
        for cached in (False, True):
            if cached:                                  # a label Nominatim gave this square before 2026-11-27
                with con:
                    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                                (V._label_key(40.7845, -73.9775), "Briar Hollow, New York, NY"))
            for guarded in (False, True):
                lf.CACHE.put(lf.Page(URL, 200, URL, page, time.time(), 0.0, content_type="text/html"))
                with con:
                    con.execute("DELETE FROM deals")
                asked.clear()
                if guarded:
                    with netguard.store_only("probe"):
                        out = discover.ingest("t", [dict(raw)], scope="venue", today="2031-03-07",
                                              centre=(40.7845, -73.9775), capture=False)
                else:
                    out = discover.ingest("t", [dict(raw)], scope="venue", today="2031-03-07",
                                          centre=(40.7845, -73.9775), capture=False)
                assert False in asked and True not in asked, asked
                outs[(cached, guarded)] = out["dropped"].get("other_branch", 0)
        assert outs == {(False, False): 1, (False, True): 1, (True, False): 0, (True, True): 0}, outs
    finally:
        discover._area_label = real


if __name__ == "__main__":
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("PASS", fn.__name__)
            ok += 1
        except Exception:
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print(f"{ok}/{len(fns)} passed")
    sys.exit(0 if ok == len(fns) else 1)
