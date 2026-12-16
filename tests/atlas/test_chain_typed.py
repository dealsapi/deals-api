#!/usr/bin/env python3
"""Chain offers on the typed links, and the brand-scope rows of `deals` off the read path (graph plan PR 22,
docs/ONTOLOGY.md step 5). Offline: a temp store.

  .venv/bin/python tests/atlas/test_chain_typed.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-chain-typed-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_CHAIN_HOLDS", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import chain_offers as C, objects as O, store  # noqa: E402

T1, T2, T3 = "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", "2026-12-03T00:00:00+00:00"
WIN = [{"days": [1], "days_basis": "stated", "start_time": "16:00", "end_time": "19:00", "hours_basis": "stated"},
       {"days": None, "days_basis": "daily", "start_time": "22:00", "end_time": "01:00", "hours_basis": "stated"}]
ITEMS = [{"name": "cheeseburger", "price": 5.0, "regular_price": 9.0}, {"name": "fries", "price": 2.0}]
SRC = [{"url": "https://patty.example/deals", "kind": "brand_site", "quote": "$5 cheeseburger", "checked_at": T2,
        "page_confirmed": 1}, {"url": "https://news.example/x", "kind": "press", "quote": "q", "checked_at": T1},
       {"url": "https://patty.example/deals", "kind": "brand_site", "quote": "again", "checked_at": T1}]


def _offer(con, oid, **kw):
    o = {"offer_id": oid, "brand_key": "pattyco", "title": "$5 cheeseburger", "status": "active", "confidence": "high",
         "windows": json.dumps(WIN), "items": json.dumps(ITEMS), "dishes": json.dumps(["cheeseburger", "fries"]),
         "sources": json.dumps(SRC), "checked_at": T2, "from_deal": oid, **kw}
    C._put(con, o)


def _brand_row(con, did, status="active", checked=T1):
    con.execute("INSERT OR REPLACE INTO deals (deal_id, scope, brand_key, title, status, trust, first_seen, last_checked) "
                "VALUES (?, 'brand', 'pattyco', '$5 cheeseburger', ?, 'confirmed', ?, ?)", (did, status, T1, checked))


def _served(con) -> set:
    return {d["deal_id"] for d in C.served(con, ["pattyco"])}


def test_typed_rows_follow_every_write():
    con = store.connect()
    con.execute("INSERT OR IGNORE INTO brands (brand_key, name, domains, n_venues) VALUES ('pattyco', 'Patty Co', '[]', 1)")
    _offer(con, "c1")
    con.commit()
    w = [tuple(r) for r in con.execute("SELECT ord, days, days_basis, start_time, end_time FROM chain_offer_window "
                                       "WHERE offer_id='c1' ORDER BY ord")]
    assert w == [(0, "[1]", "stated", "16:00", "19:00"), (1, None, "daily", "22:00", "01:00")], w
    assert [tuple(r) for r in con.execute("SELECT name, price, regular_price FROM chain_offer_item WHERE offer_id='c1' "
                                          "ORDER BY ord")] == [("cheeseburger", 5.0, 9.0), ("fries", 2.0, None)]
    assert [r[0] for r in con.execute("SELECT dish_id FROM chain_offer_dish WHERE offer_id='c1' ORDER BY ord")] == \
        ["cheeseburger", "fries"]
    assert con.execute("SELECT COUNT(*) FROM chain_offer_source WHERE offer_id='c1'").fetchone()[0] == 3
    # an UPDATE of one JSON column rewrites its rows only; a status update rewrites none
    con.execute("UPDATE chain_offer SET sources=? WHERE offer_id='c1'", (json.dumps(SRC[:1]),))
    con.execute("UPDATE chain_offer SET status='uncertain' WHERE offer_id='c1'")
    assert con.execute("SELECT COUNT(*) FROM chain_offer_source WHERE offer_id='c1'").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM chain_offer_window WHERE offer_id='c1'").fetchone()[0] == 2
    # a value that is not a JSON list gives no rows and does not block the write
    con.execute("UPDATE chain_offer SET items='not json', dishes='{\"a\": 1}' WHERE offer_id='c1'")
    assert con.execute("SELECT COUNT(*) FROM chain_offer_item WHERE offer_id='c1'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM chain_offer_dish WHERE offer_id='c1'").fetchone()[0] == 0
    con.execute("DELETE FROM chain_offer WHERE offer_id='c1'")
    for t in store.CHAIN_TYPED:
        assert con.execute(f"SELECT COUNT(*) FROM {t} WHERE offer_id='c1'").fetchone()[0] == 0, t
    con.commit()


def test_fill_rebuilds_offers_stored_before_the_triggers():
    con = store.connect()
    _offer(con, "c2")
    con.execute("DELETE FROM chain_offer_window")              # as a store made before PR 22 has none
    got = store.fill_chain_typed(con)
    con.commit()
    assert got["chain_offer_window"] == con.execute("SELECT COUNT(*) FROM chain_offer_window").fetchone()[0] >= 2
    assert store.fill_chain_typed(con) == got                  # idempotent
    con.rollback()


def test_brand_row_reaches_the_offer_without_a_join():
    """served() reads chain_offer only; the brand row's status and read date are the offer's own columns."""
    con = store.connect()
    _brand_row(con, "c3")
    _offer(con, "c3")                                          # stored after its brand row: reads it once
    con.commit()
    assert tuple(con.execute("SELECT brand_row_status, brand_row_checked FROM chain_offer WHERE offer_id='c3'").fetchone()) \
        == ("active", T1)
    assert "c3" in _served(con)
    # the brand job expires the row: the offer is out at once (as the join did), before agree_with_deals ends it
    con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id='c3'", (T3,))
    con.commit()
    assert con.execute("SELECT brand_row_status FROM chain_offer WHERE offer_id='c3'").fetchone()[0] == "expired"
    assert "c3" not in _served(con)
    # the chain's own page confirmed it after the row's last write: the newer read wins (disagrees() unchanged)
    con.execute("UPDATE deals SET last_checked=? WHERE deal_id='c3'", (T1,))
    con.commit()
    assert "c3" in _served(con)
    # a brand row written again by INSERT OR REPLACE, and one deleted
    _brand_row(con, "c3", status="active", checked=T2)
    assert con.execute("SELECT brand_row_checked FROM chain_offer WHERE offer_id='c3'").fetchone()[0] == T2
    con.execute("DELETE FROM deals WHERE deal_id='c3'")
    assert tuple(con.execute("SELECT brand_row_status, brand_row_checked FROM chain_offer WHERE offer_id='c3'").fetchone()) \
        == (None, None)
    assert "c3" in _served(con)
    con.commit()
    # served() never reads `deals`
    import inspect
    src = inspect.getsource(C.served)
    assert "FROM deals" not in src and "JOIN deals" not in src


def test_old_store_gets_the_columns_and_the_first_copy():
    old = TMP / "old.db"
    with closing(sqlite3.connect(old)) as o:
        o.executescript(store.SCHEMA.split("-- (plan PR 22) a chain offer's windows")[0] + ";")
        o.execute("INSERT INTO deals (deal_id, scope, brand_key, title, status, trust, last_checked) VALUES "
                  "('b1', 'brand', 'x', 't', 'expired', 'confirmed', ?)", (T1,))
        o.execute("INSERT INTO chain_offer (offer_id, brand_key, title, status, from_deal, windows) VALUES "
                  "('b1', 'x', 't', 'active', 'b1', ?)", (json.dumps(WIN),))
        o.commit()
        assert "brand_row_status" not in {r[1] for r in o.execute("PRAGMA table_info(chain_offer)")}
    prev = store.DB
    try:
        store.DB = old
        store._local.con = None
        con = store.connect()
        assert tuple(con.execute("SELECT brand_row_status, brand_row_checked FROM chain_offer").fetchone()) == ("expired", T1)
        assert con.execute("SELECT COUNT(*) FROM chain_offer_window WHERE offer_id='b1'").fetchone()[0] == 2
        assert con.execute("SELECT 1 FROM meta WHERE k=?", (store.CHAIN_TYPED_MARK,)).fetchone()
        con.close()
    finally:
        store.DB = prev
        store._local.con = None


def test_chain_offer_on_the_typed_links():
    con = store.connect()
    con.execute("INSERT OR IGNORE INTO brands (brand_key, name, domains, n_venues) VALUES ('pattyco', 'Patty Co', '[]', 1)")
    _offer(con, "c5", from_deal=None)
    _offer(con, "c6", status="ended", from_deal=None)
    con.commit()
    O._local.con = None
    with closing(O.connect_ro()) as ro:
        assert O.problems(ro) == [], O.problems(ro)
        assert [w["key"] for w in O.linked(ro, "ChainOffer", "c5", "chain_runs_in")] == [["c5", 0], ["c5", 1]]
        assert [i["title"] for i in O.linked(ro, "ChainOffer", "c5", "chain_has_item")] == ["cheeseburger", "fries"]
        assert [d["key"] for d in O.linked(ro, "ChainOffer", "c5", "chain_offers_dish")] == [["cheeseburger"], ["fries"]]
        ev = O.linked(ro, "ChainOffer", "c5", "chain_supported_by")
        assert [e["key"] for e in ev] == [["c5", "https://news.example/x"], ["c5", "https://patty.example/deals"]]
        assert ev[1]["properties"]["quote"] == "$5 cheeseburger"                   # the first of a repeated url
        w = O.get(ro, "TimeWindow", ("c5", 1))
        assert w["properties"]["crosses_midnight"] == 1 and w["properties"]["source"] == "chain"
    g = O.get_object("ChainOffer", "c5", public=True)
    links = {(l["link"], l["direction"]): l for l in g["links"]}
    assert g["served"] and [o["label"] for o in links["chain_runs_in", "out"]["objects"]] == \
        ["Tue 16:00-19:00", "daily 22:00-01:00"]
    tw = O.get_object("TimeWindow", "c5:0", public=True)
    assert tw["provenance"]["of"] == {"type": "ChainOffer", "id": "c5"}
    # an ended offer's parts are not served, nor listed from the offer's stub
    assert O.get_object("TimeWindow", "c6:0", public=True) is None
    assert O.get_object("Evidence", "c6:https://patty.example/deals", public=True) is None
    stub = O.get_object("ChainOffer", "c6", public=True)
    assert stub["served"] is False and {l["link"] for l in stub["links"]} == {"offered_by"}
    # a dish does not list chain offers country-wide
    dl = {(l["link"], l["direction"]): l for l in O.get_object("Dish", "cheeseburger", public=True)["links"]}
    assert dl["chain_offers_dish", "in"]["objects"] == [] and dl["chain_offers_dish", "in"]["not_listed"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
