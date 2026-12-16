#!/usr/bin/env python3
"""The owner's hand corrections of local deals (atlas/overrides.py, `jobs deal-override`): recorded with the time and
reason, held through re-tiering, re-extraction and other writers, listed, and lifted by `restore`. Offline: a temp graph.

  .venv/bin/python tests/atlas/test_overrides.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-overrides-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import jobs, overrides as O, search as S, store, tiers as T  # noqa: E402

VENUE = {"venue_id": "node/9", "name": "Osetra the Fishhouse", "lat": 32.7107, "lon": -117.1601,
         "website": "https://osetra.example/", "addr": "904 Fifth Ave"}
QUOTE = "friday & saturday late night happy hour from 9:00pm to 12:00am"
PAGE = ("osetra the fishhouse 904 fifth ave san diego (619) 555-0120 happy hour & tapas from 4:00pm to 6:30pm | daily "
        "live music from 9:00pm to 12:00am | " + QUOTE + " | sunday-thursday " + "-" * 600)
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    return store.connect()


def put(con, title="Late night happy hour Fri & Sat 9:00pm-12:00am", days=(4, 5), start="21:00", quote=QUOTE):
    v = VENUE
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) VALUES "
                "(?,?,?,?,?,?,?,?,?,'osm')", (v["venue_id"], v["name"], store.norm(v["name"]), "restaurant", v["lat"],
                                              v["lon"], store.cell_of(v["lat"], v["lon"]), v["website"], v["addr"]))
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": v["venue_id"], "title": title, "deal_type": "happy_hour",
                                  "days": list(days), "start_time": start, "end_time": "00:00", "trust": "confirmed"},
                            {"daypart": ["late_night"], "category": ["drinks"], "basis": ["time_limited"]},
                            [{"url": "https://osetra.example/happy-hour", "kind": "venue_site", "quote": quote,
                              "page_confirmed": 1}])
    con.commit()
    return did


def served(con) -> list[str]:
    _v, deals = S._read_graph(VENUE["lat"], VENUE["lon"], 500)
    return [d["deal_id"] for d in deals]


def test_unserved_holds_through_retiering_and_reextraction_and_restore_lifts_it():
    con = fresh()
    did = put(con)
    T.tier_deal(con, did, PAGE)
    con.commit()
    assert served(con) == [did]
    before = T.load(con, [did])[did]["tier"]
    r = O.decide(con, did, "unserved", "days printed after the time: the Fri-Sat days are the live music's")
    assert r["after"]["tier"] == "unserved" and r["before"]["tier"] == before
    assert served(con) == []
    # `jobs tiers` / the refresh re-judge it: still unserved (owner)
    T.tier_deal(con, did, PAGE)
    T.write(con, did, "confirmed", [], {}, None, None)
    con.commit()
    t = con.execute("SELECT tier, src, reasons FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    assert (t["tier"], t["src"], t["reasons"]) == ("unserved", "owner", O.REASON)
    # a writer that knows nothing of overrides (refresh.py, verify.py) overwrites the tier: the read path still holds
    con.execute("UPDATE deal_tier SET tier='confirmed', src='page' WHERE deal_id=?", (did,))
    con.commit()
    assert served(con) == [] and T.load(con, [did])[did]["override"] == "unserved"
    # re-extraction of the same slot (same id) keeps it stored and unserved
    assert put(con) == did and served(con) == []
    assert O.reapply(con)["tier_fixed"] == 1 and O.reapply(con)["tier_fixed"] == 0     # idempotent
    # restore: back to the tier it had before the decision
    O.decide(con, did, "restore", "checked: the card does say Fri-Sat")
    assert con.execute("SELECT tier FROM deal_tier WHERE deal_id=?", (did,)).fetchone()[0] == before
    assert served(con) == [did] and O.in_force(con) == {}


def test_rejected_is_never_recreated_from_the_same_page_line():
    con = fresh()
    did = put(con)
    O.decide(con, did, "rejected", "not an offer: a live-music listing")
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "rejected"
    assert served(con) == []
    # the same slot re-extracted: stays rejected
    assert put(con) == did
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "rejected"
    # reworded and re-timed from the same page line (another deal id): rejected too, logged as inherited
    other = put(con, title="Late night HH Fri-Sat from 9pm", start="22:00")
    assert other != did
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (other,)).fetchone()[0] == "rejected"
    row = O.listing(con)[0]
    assert row["deal_id"] == other and row["inherited_from"] == did and row["status"] == "rejected"
    # a refresh that re-activates the row (refresh.py has no override check): the read path still drops it
    con.execute("UPDATE deals SET status='active' WHERE deal_id IN (?,?)", (did, other))
    con.commit()
    assert served(con) == []
    assert O.reapply(con)["status_fixed"] == 2
    # another line of the same page is a new deal, served
    third = put(con, title="Happy hour & tapas daily 4-6:30pm", days=(0, 1, 2, 3, 4, 5, 6), start="16:00",
                quote="happy hour & tapas from 4:00pm to 6:30pm")
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (third,)).fetchone()[0] == "active"
    assert served(con) == [third]


def test_cli_records_time_and_reason_and_lists():
    con = fresh()
    did = put(con)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert jobs.main(["deal-override", did, "unserved"]) == 1                 # a reason is required
        assert jobs.main(["deal-override", "nope", "rejected", "--reason", "x"]) == 1
        assert jobs.main(["deal-override", did, "restore"]) == 1                  # nothing to restore
        assert jobs.main(["deal-override", did, "unserved", "--reason", "wrong slot"]) == 0
        assert jobs.main(["deal-overrides", "--json"]) == 0
    lines = buf.getvalue().strip().splitlines()
    assert json.loads(lines[0])["error"].startswith("a reason is required")
    listed = json.loads(lines[-1])
    assert len(listed) == 1 and listed[0]["deal_id"] == did and listed[0]["reason"] == "wrong slot"
    assert listed[0]["at"] and listed[0]["by"] == "owner" and listed[0]["venue"] == VENUE["name"]
    log = con.execute("SELECT status, reason, before FROM deal_override WHERE deal_id=?", (did,)).fetchall()
    assert [(r[0], r[1]) for r in log] == [("unserved", "wrong slot")] and json.loads(log[0][2])["status"] == "active"


def test_chain_offers_are_not_venue_overrides():
    con = fresh()
    con.execute("INSERT INTO deals (deal_id, scope, brand_key, title, trust, status) VALUES ('b1','brand','x','t',"
                "'confirmed','active')")
    con.commit()
    try:
        O.decide(con, "b1", "rejected", "x")
    except ValueError as e:
        assert "chain-override" in str(e)
    else:
        raise AssertionError("a brand deal must go through chain-override")



def test_housekeep_is_a_dry_run_unless_applied_and_keeps_what_may_come_back():
    """(2026-11-23, bloat cleanup) `jobs housekeep`: meta nobody reads, tier rows of long-gone deals, leftover OSM lead
    rows and old `seen` / `requests` rows; a dry run writes nothing; an owner decision, a saved retirement and an
    active deal keep their tier rows."""
    con = fresh()
    live, old, decided = put(con), put(con, title="Old $5 wells", days=(0,), start="16:00", quote="old $5 wells"), \
        put(con, title="Decided $6 wine", days=(1,), start="17:00", quote="decided $6 wine")
    for did in (live, old, decided):
        T.write(con, did, "stated", [], {}, "https://osetra.example/happy-hour", "2026-11-01")
    con.execute("UPDATE deals SET status='expired', last_checked='2026-01-01T00:00:00+00:00' WHERE deal_id IN (?,?)",
                (old, decided))
    O.decide(con, decided, "rejected", "test")
    con.execute("UPDATE deals SET status='expired', last_checked='2026-01-01T00:00:00+00:00' WHERE deal_id=?", (decided,))
    osm = put(con, title="Happy hour (Mo-Fr 16:00-19:00)", days=(2,), start="18:00", quote="happy hour mo-fr")
    con.execute("UPDATE deals SET found_by=? WHERE deal_id=?", (T.OSM_FOUND_BY, osm))
    for k in ("robotsx:a", "geo2:b", "jobres:c", "repaired10:d", "ask:e", "ok:keep"):
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, 'x')", (k,))
    # (2026-11-26) the removed ask-time discovery's cell and map rows go; a brand job's row stays
    for k, kind in (("cell:12_34:drinks", "cell"), ("map:12_34", "map"), ("brand:taco bell", "upkeep")):
        con.execute("INSERT OR REPLACE INTO jobs (key, kind, status, finished_at) VALUES (?, ?, 'done', ?)",
                    (k, kind, store.now_iso()))
    con.execute("INSERT INTO seen VALUES ('c1','d1','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',3)")
    con.execute("INSERT INTO seen VALUES ('c1','d2',?,?,1)", (store.now_iso(), store.now_iso()))
    con.execute("INSERT INTO requests (at) VALUES ('2026-01-01T00:00:00+00:00')")
    con.commit()
    dry = jobs.housekeep(con)
    assert dry["meta"] == {"robotsx:": 1, "geo2:": 1, "jobres:": 1, "repaired10:": 1, "ask:": 1} and \
        dry["tier_rows_inactive"] == 1, dry
    assert dry["jobs"] == {"cell:": 1, "map:": 1}, dry
    assert dry["osm_leads_expired"] == 1 and dry["seen"] == 1 and dry["requests"] == 1, dry
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k='robotsx:a'").fetchone()[0] == 1, "a dry run writes nothing"
    out = jobs.housekeep(con, dry_run=False)
    assert out["tier_rows_inactive"] == 1, out
    left = {r[0] for r in con.execute("SELECT deal_id FROM deal_tier")}
    assert live in left and decided in left and old not in left and osm not in left, left
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (osm,)).fetchone()[0] == "expired"
    assert [r[0] for r in con.execute("SELECT k FROM meta WHERE k IN ('robotsx:a','geo2:b','jobres:c','repaired10:d','ask:e','ok:keep')")] == ["ok:keep"]
    assert [r[0] for r in con.execute("SELECT key FROM jobs")] == ["brand:taco bell"]
    assert con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 1 and con.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
    again = jobs.housekeep(con)
    assert again["tier_rows_inactive"] == 0 and again["osm_leads_expired"] == 0 and not any(again["meta"].values()) \
        and not any(again["jobs"].values()), again

if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
