#!/usr/bin/env python3
"""describe_ontology section=graph (plan PR 28): generated from graph/schema.py and graph/grammar.py, under 3,000
tokens, every table and column of the graph in it, every example a SELECT the graph runs.

  .venv/bin/python tests/atlas/test_graph_describe.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-graph-describe-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import objects as O, store  # noqa: E402
from dealfinder.atlas.graph import build as B, conn as C, describe as D, grammar as Q, schema as S  # noqa: E402


def test_budget_and_coverage():
    d = D.describe({t: 10 ** 6 for t in Q.TABLES})          # with counts: the largest it gets
    assert D.tokens(d) < D.BUDGET_TOKENS, D.tokens(d)
    assert set(d["tables"]) == set(Q.TABLES) and "build_meta" not in d["tables"]
    for t in Q.TABLES:
        names = [c.split(":")[0] for c in d["tables"][t]["cols"]]
        assert names == S.columns(t), (t, names)
    assert set(d["bound_tables"]) == set(Q.BOUND) and len(d["examples"]) == 3


def test_examples_run_on_a_graph():
    """Each example is valid DuckDB SQL over a real build, with the bound tables in place."""
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at) "
                "VALUES ('node/1', 'Taco Uno', 'taco uno', 'restaurant', 40.75, -73.98, ?, 'https://x.example', 'osm', "
                "'2026-12-01')", (store.cell_of(40.75, -73.98),))
    store.upsert_deal(con, {"scope": "venue", "venue_id": "node/1", "trust": "confirmed", "title": "$2 tacos Tuesday 4-7pm",
                            "deal_type": "price_point", "price": 2.0, "days": [1], "start_time": "16:00",
                            "end_time": "19:00"}, {"basis": ["price_point"], "daypart": ["happy_hour"]},
                      [{"url": "https://x.example/a", "host": "x.example", "kind": "venue_site", "quote": "$2 tacos",
                        "page_confirmed": 1}])
    con.commit()
    assert B.build(parity="off")["swapped"]
    import duckdb
    g = duckdb.connect(":memory:")
    g.execute(f"ATTACH '{C.build_file(C.graph_path())}' AS gdb (READ_ONLY)")
    g.execute("USE gdb")
    g.execute("CREATE TEMP TABLE near_venue AS SELECT venue_id, 10 AS distance_m FROM venue")
    g.execute("CREATE TEMP TABLE near_offer AS SELECT offer_id, venue_id, 10 AS distance_m FROM offer_at")
    for ask, sql in Q.EXAMPLES:
        rows = g.execute(sql).fetchall()
        assert isinstance(rows, list), ask
    assert g.execute(Q.EXAMPLES[0][1]).fetchall(), "the taco example finds the planted taco happy hour"


def _run_bounded(sql: str, lat: float, lon: float, radius_m: float) -> list:
    """An example run as graph_query will run it: the circle's venues and offers (read.pool) as near_venue/near_offer."""
    from dealfinder.atlas.graph import read as R
    con = C.connect_query()
    cur = con.cursor()
    vs, pairs = R.pool(cur, lat, lon, radius_m)
    cur.execute("CREATE TEMP TABLE near_venue AS SELECT unnest(?::VARCHAR[]) AS venue_id, unnest(?::INTEGER[]) AS "
                "distance_m", [[v["venue_id"] for v in vs], [v["distance_m"] for v in vs]])
    po = sorted(pairs)
    cur.execute("CREATE TEMP TABLE near_offer AS SELECT unnest(?::VARCHAR[]) AS offer_id, unnest(?::VARCHAR[]) AS "
                "venue_id, 0 AS distance_m", [[o for o, _ in po], [v for _, v in po]])
    rows = [r[0] for r in cur.execute(sql).fetchall()]
    con.close()
    return rows


def _next(weekday: int, hm: str) -> str:
    """The next date on `weekday` (Mon=0) at hm, ISO, at least a day out: the engine only answers for about now."""
    import datetime as dt
    d = dt.date.today() + dt.timedelta(days=1)
    while d.weekday() != weekday:
        d += dt.timedelta(days=1)
    return f"{d.isoformat()}T{hm}"


def _engine_ids(filt: dict, at: str) -> set:
    """Every offer deals_near returns for a filter (all pages, at its widest page), as 8-character id prefixes."""
    from dealfinder import public as P
    seen, ex = set(), []
    for _ in range(20):
        out = P.deals_near_v2(near={"lat": 40.75, "lon": -73.98}, filter=filt, radius_mi=1, at=at, limit=25,
                              exclude=ex or None)
        rows = [r for k in ("deals", "chains") for r in out.get(k) or []]
        ids = {str(r.get("id"))[:8] for r in rows if r.get("id")}
        if not ids - seen:
            break
        seen |= ids
        ex = sorted(seen)
    return seen


def test_examples_match_the_engine():
    """(review of #209) Agents copy examples, so each example must select what deals_near selects for the same ask:
    the burger example every kind of burger (dish_reach, any depth) under $10, nothing else."""
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                "opening_hours) VALUES ('node/2', 'Grill Two', 'grill two', 'restaurant', 40.7502, -73.9801, ?, "
                "'https://y.example', 'osm', '2026-12-01', 'Mo-Su 00:00-24:00')", (store.cell_of(40.75, -73.98),))
    planted = {}
    for title, price in (("$8 smash burger", 8.0), ("$6 cheeseburger", 6.0), ("$9 patty melt", 9.0),
                         ("$7 veggie burger", 7.0), ("$12 burger", 12.0), ("$5 hot dog", 5.0)):
        planted[title] = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/2", "trust": "confirmed",
                                                 "title": f"Happy hour {title} (reg $15), 4-7pm daily",
                                                 "deal_type": "price_point", "price": price, "regular_price": 15.0,
                                                 "start_time": "16:00", "end_time": "19:00"},
                                           {"basis": ["below_regular"], "daypart": ["happy_hour"]},
                                           [{"url": f"https://y.example/{price}", "host": "y.example",
                                             "kind": "venue_site", "quote": title, "page_confirmed": 1}])
    con.commit()
    assert B.build(parity="off")["swapped"]
    at = _next(1, "18:00")
    sql = Q.EXAMPLES[2][1]
    got = {i[:8] for i in _run_bounded(sql, 40.75, -73.98, 1609.344)}
    eng = _engine_ids({"food": ["burger"], "max_price": 10}, at)
    want = {planted[t][:8] for t in ("$8 smash burger", "$6 cheeseburger", "$9 patty melt", "$7 veggie burger")}
    assert want <= got and planted["$12 burger"][:8] not in got and planted["$5 hot dog"][:8] not in got, got
    burgers_engine = eng & {v[:8] for v in planted.values()}
    assert got & {v[:8] for v in planted.values()} == burgers_engine, (got, burgers_engine)

    # taco in a happy-hour window on Tuesday: the engine's taco + happy-hour filter, on at Tuesday 17:30
    vid = "node/3"
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                "opening_hours) VALUES (?, 'Cantina Three', 'cantina three', 'restaurant', 40.7504, -73.9803, ?, "
                "'https://z.example', 'osm', '2026-12-01', 'Mo-Su 00:00-24:00')", (vid, store.cell_of(40.75, -73.98)))
    tac = {}
    for key, title, days, start, end, part in (
            ("tue", "Happy hour $2 fish tacos (reg $5), Tuesdays 4-7pm", [1], "16:00", "19:00", "happy_hour"),
            ("fri", "Happy hour $3 street tacos (reg $5), Fridays 4-7pm", [4], "16:00", "19:00", "happy_hour"),
            ("lunch", "Weekday lunch: $4 taco plate (reg $9), Mon-Fri 11am-2pm", [0, 1, 2, 3, 4], "11:00", "14:00",
             "lunch")):
        tac[key] = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", "title": title,
                                           "deal_type": "price_point", "price": 2.0, "regular_price": 5.0,
                                           "days": days, "start_time": start, "end_time": end},
                                     {"basis": ["below_regular"], "daypart": [part]},
                                     [{"url": f"https://z.example/{key}", "host": "z.example", "kind": "venue_site",
                                       "quote": title, "page_confirmed": 1}])
    con.commit()
    assert B.build(parity="off")["swapped"]
    got = {i[:8] for i in _run_bounded(Q.EXAMPLES[0][1], 40.75, -73.98, 1609.344)}
    eng = _engine_ids({"food": ["taco"], "daypart": ["happy_hour"], "on_now": True}, _next(1, "17:30"))
    assert got == eng and tac["tue"][:8] in got and tac["fri"][:8] not in got, (got, eng)

    # two needs at one venue: happy hour, and lunch on a weekday (engine: each need alone, lunch on at Wed 12:30)
    got = set(_run_bounded(Q.EXAMPLES[1][1], 40.75, -73.98, 1609.344))
    by_offer = dict(con.execute("SELECT substr(deal_id, 1, 8), venue_id FROM deals").fetchall())
    hh = {by_offer[i] for i in _engine_ids({"daypart": ["happy_hour"]}, _next(1, "17:30")) if i in by_offer}
    lunch = {by_offer[i] for i in _engine_ids({"daypart": ["lunch"], "on_now": True}, _next(2, "12:30"))
             if i in by_offer}
    assert got == hh & lunch, (got, hh, lunch)
    assert vid in got


def test_served_section():
    out = O.served("graph")
    assert out["tables"]["offer"]["rows"] >= 1 and out["rules"]
    try:
        O.served("nope")
    except ValueError as e:
        assert "graph" in str(e)
    else:
        raise AssertionError("an unknown section was accepted")


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
