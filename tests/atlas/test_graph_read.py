#!/usr/bin/env python3
"""ATLAS_GRAPH_READ (plan PR 25; on by default since plan PR 27): the ask path's candidate set from graph.db, rows from
the store at answer time. On unless ATLAS_GRAPH_READ=0, and the read is identical either way; a hold, a new price or a passed date since the build is applied from the
store; a deal added, re-activated or moved since the build is served (the change marker, review of 2026-12-09); no
build (the live box before its first morning graph build), a stale one, a failed build check (yesterday's build
kept), or a store that cannot say what changed since it falls back to the store's own read, and the tool
trace says so.

  .venv/bin/python tests/atlas/test_graph_read.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-graph-read-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_GRAPH_READ", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import search as S, store  # noqa: E402
from dealfinder.atlas.graph import build as B, conn as C  # noqa: E402

T1 = "2026-12-01T00:00:00+00:00"
# (2026-12-11) an ask time inside deals_near's window (one day back, 14 ahead) whenever the test runs
from datetime import datetime as _dt, timedelta as _td
_AT_NOW = (_dt.now() + _td(hours=1)).strftime("%Y-%m-%dT%H:00")
HERE = (40.7500, -73.9800)
S.GRAPH_TTL_S = 0.0


def deal(con, vid, title, price=2.0):
    return store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", "title": title,
                                   "deal_type": "price_point", "price": price},
                             {"basis": ["price_point"]},
                             [{"url": f"https://x.example/{abs(hash(title))}", "host": "x.example", "kind": "venue_site",
                               "quote": title, "page_confirmed": 1}])


def plant():
    con = store.connect()
    for i, (lat, lon) in enumerate(((40.7500, -73.9800), (40.7510, -73.9810), (40.7520, -73.9790), (40.7400, -73.9900))):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                    "addr) VALUES (?, ?, ?, 'restaurant', ?, ?, ?, 'https://x.example', 'osm', ?, "
                    "'1 Main St, New York, NY 10001')", (f"node/{i}", f"Place {i}", f"place {i}", lat, lon,
                                                         store.cell_of(lat, lon), T1))
    ids = {k: deal(con, v, t) for k, v, t in (("a", "node/0", "$2 tacos"), ("b", "node/1", "$5 beer"),
                                               ("c", "node/2", "$3 wings"), ("d", "node/3", "$6 burger"))}
    con.commit()
    assert B.build(parity="off")["swapped"]
    return ids


IDS = plant()


def read(flag: str | None):
    """flag None: the switch unset (the default)."""
    if flag is None:
        os.environ.pop("ATLAS_GRAPH_READ", None)
    else:
        os.environ["ATLAS_GRAPH_READ"] = flag
    try:
        v, d = S._read_graph(*HERE, 2500)
    finally:
        os.environ.pop("ATLAS_GRAPH_READ", None)
    return [(x["venue_id"], x["distance_m"]) for x in v], \
        json.dumps([{k: x for k, x in r.items() if k != "venue"} for r in d], sort_keys=True, default=str)


def test_on_by_default_and_identical_off():
    before = dict(S.GRAPH_READ_STATS)
    v1, d1 = read(None)                                # unset: on (plan PR 27)
    assert S.GRAPH_READ_STATS["graph"] == before["graph"] + 1
    v0, d0 = read("0")                                 # ATLAS_GRAPH_READ=0: off
    assert S.GRAPH_READ_STATS["fallback_off"] == before["fallback_off"] + 1
    assert read("1") == (v1, d1)
    assert v0 == v1 and d0 == d1


def test_store_wins_at_answer_time():
    con = store.connect()
    con.execute("UPDATE deals SET price = 1.5 WHERE deal_id = ?", (IDS["a"],))           # changed since the build
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at) VALUES (?, 'unserved', ?)", (IDS["b"], T1))
    con.execute("UPDATE deals SET status = 'expired' WHERE deal_id = ?", (IDS["c"],))
    new = deal(con, "node/0", "$1 oysters")                                               # added since the build
    con.commit()
    v, d = read("1")
    rows = {r["deal_id"]: r for r in json.loads(d)}
    assert rows[IDS["a"]]["price"] == 1.5, "a changed row is served as it is now"
    assert IDS["b"] not in rows and IDS["c"] not in rows, "a hold or an end since the build is applied"
    assert new in rows, "a deal added since the build is served (it is marked after the build's snapshot)"
    assert read("1") == read("0")


def test_falls_back_without_a_usable_build():
    before = dict(S.GRAPH_READ_STATS)
    real = C.MAX_AGE_H
    C.MAX_AGE_H = -1.0                                   # every build is stale
    try:
        read("1")
    finally:
        C.MAX_AGE_H = real
    assert S.GRAPH_READ_STATS["fallback_stale"] == before["fallback_stale"] + 1
    os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "nowhere")
    try:
        read("1")
    finally:
        os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
    assert S.GRAPH_READ_STATS["fallback_missing"] == before["fallback_missing"] + 1


def test_candidates_are_kept_per_build_and_circle():
    """(perf, 2026-12-09) a circle's candidate ids are read from graph.db once per build: the next ask of the same
    circle reads none, a new build (new build id) reads again and sees its new deals; rows are re-read from the store
    every time either way."""
    from dealfinder.atlas.graph import read as GR
    calls = []
    real = GR.venues_near

    def counted(*a, **k):
        calls.append(1)
        return real(*a, **k)
    GR.venues_near = counted
    try:
        S._CAND_CACHE.clear()
        first = read("1")
        second = read("1")
        assert len(calls) == 1 and first == second, calls
        con = store.connect()
        new = deal(con, "node/1", "$4 nachos")
        con.commit()
        assert new in {r["deal_id"] for r in json.loads(read("1")[1])}, "same build: the marker adds the new deal"
        assert len(calls) == 1, "the circle's graph candidates are still the kept ones"
        assert B.build(parity="off")["swapped"]
        got = {r["deal_id"] for r in json.loads(read("1")[1])}
        assert len(calls) == 2 and new in got, (calls, new in got)
    finally:
        GR.venues_near = real


def test_content_is_the_builds_until_a_row_changes():
    """(2026-12-09, GRAPH-ARCHITECTURE 3.5 as amended) on the graph read a venue deal's content (row, tags, evidence,
    windows, dish links, conditions) is the build's while the store's change marker (row_mark) says the deal is
    unchanged since the build's snapshot; a deal edited after it (its row or only a tag) is served wholly from the
    store; a held or ended row is dropped; a store without the marker's triggers turns the reuse off."""
    con = store.connect()
    a, d = deal(con, "node/0", "$2 sliders"), deal(con, "node/1", "$3 fries")
    e = deal(con, "node/2", "$7 nachos")
    con.commit()
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    first = read("1")
    assert first == read("0"), "unchanged store: the build's content is the store's"
    assert a in S._CONTENT["rows"] and S._CONTENT["build"], "the content was kept for the build"
    # an edit after the build: the deal row (price), only a tag, and a hold / an end
    con.execute("UPDATE deals SET price = 1.25 WHERE deal_id = ?", (a,))
    con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, 'family', 'potato')", (d,))
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at) VALUES (?, 'unserved', ?)", (e,  T1))
    con.commit()
    got = read("1")
    rows = {r["deal_id"]: r for r in json.loads(got[1])}
    assert rows[a]["price"] == 1.25, "a row edited after the build is the store's"
    assert "potato" in rows[d]["tags"].get("family", []), "a tag added after the build is the store's"
    assert e not in rows, "a held row is dropped"
    assert got == read("0"), "the graph read and the store read agree after the edits"
    con.execute("UPDATE deals SET status = 'expired' WHERE deal_id = ?", (d,))
    con.commit()
    assert d not in {r["deal_id"] for r in json.loads(read("1")[1])}, "an ended row is dropped"
    # no marker triggers in the store: every row from the store
    con.execute("DROP TRIGGER row_mark_tags_ins")
    con.commit()
    S._CONTENT.update(build=None, rows={})
    read("1")
    assert S._CONTENT["build"] is None and not S._CONTENT["rows"], "no reuse without every trigger"
    store.ensure_row_mark(con)


def test_candidate_cache_is_bounded_and_emptied_on_a_new_build():
    """(review of #223) at most CAND_CACHE_MAX circles and CAND_CACHE_IDS ids, oldest out first; a new build empties
    it. Answers are the same with or without a hit."""
    real = (S.CAND_CACHE_MAX, S.CAND_CACHE_IDS)
    S.CAND_CACHE_MAX = 3
    try:
        S._CAND_CACHE.clear()
        S._CAND_STATE.update(build=None, ids=0)
        os.environ["ATLAS_GRAPH_READ"] = "1"
        for k in range(6):
            S._read_graph(HERE[0] + k * 1e-4, HERE[1], 2500)
        assert len(S._CAND_CACHE) == 3, len(S._CAND_CACHE)
        assert S._CAND_STATE["ids"] == sum(len(v[0]) + len(v[1]) for v in S._CAND_CACHE.values())
        S.CAND_CACHE_IDS = 1                                # a circle bigger than the budget is not kept
        S._CAND_CACHE.clear()
        S._CAND_STATE.update(ids=0)
        S._read_graph(*HERE, 2500)
        assert not S._CAND_CACHE
        S.CAND_CACHE_IDS = real[1]
        S._read_graph(*HERE, 2500)
        assert len(S._CAND_CACHE) == 1
        assert B.build(parity="off")["swapped"]
        S._read_graph(HERE[0] + 1e-4, HERE[1], 2500)
        assert len(S._CAND_CACHE) == 1, "the old build's circles were dropped"
    finally:
        S.CAND_CACHE_MAX, S.CAND_CACHE_IDS = real
        os.environ.pop("ATLAS_GRAPH_READ", None)
    assert read("1") == read("0")


def _price_now(did):
    return {r["deal_id"]: r for r in json.loads(read("1")[1])}.get(did, {}).get("price")


def test_restored_store_or_emptied_marker_is_never_served_stale():
    """(review of #225, hole 1) a store restored from an older backup, or a row_mark emptied, restarts the counter
    low: reuse stops while the store's highest seq is below the build's, a deal is reused only at the exact seq it
    was read at, and an edit made after either always reads as newer (seq never below the clock)."""
    import sqlite3 as _sq
    con = store.connect()
    a = deal(con, "node/0", "$2 dumplings", price=2.0)
    con.commit()
    backup = TMP / "older.db"
    backup.unlink(missing_ok=True)
    b = _sq.connect(backup)
    con.backup(b)
    b.close()
    con.execute("UPDATE deals SET price = 2.5 WHERE deal_id = ?", (a,))
    con.commit()
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    assert _price_now(a) == 2.5                                  # kept for the build
    src = _sq.connect(backup)                                    # restore the older copy over the store
    src.backup(con)
    src.close()
    assert store.connect().execute("SELECT price FROM deals WHERE deal_id=?", (a,)).fetchone()[0] == 2.0
    assert _price_now(a) == 2.0, "the restored row is the store's, not the kept content"
    con.execute("UPDATE deals SET price = 3.0 WHERE deal_id = ?", (a,))
    con.commit()
    assert _price_now(a) == 3.0, "an edit after a restore is the store's"
    assert read("1") == read("0")
    assert B.build(parity="off")["swapped"]                      # the reviewer's repro: row_mark emptied, then an edit
    S._CAND_CACHE.clear()
    assert _price_now(a) == 3.0
    con.execute("DELETE FROM row_mark")
    con.execute("UPDATE deals SET price = 0.01 WHERE deal_id = ?", (a,))
    con.commit()
    assert _price_now(a) == 0.01, "an edit after row_mark was emptied is the store's"


def test_writes_while_a_trigger_was_missing_are_never_served_stale():
    """(review of #225, hole 2) a write made while a marker trigger was missing stays unmarked once the trigger is
    back; ensure_row_mark changes the epoch when it re-makes one, and a build is trusted only in its own epoch."""
    con = store.connect()
    store.ensure_row_mark(con)
    d = deal(con, "node/1", "$3 sliders")
    con.commit()
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    first = {r["deal_id"]: r for r in json.loads(read("1")[1])}[d]
    assert "pickle" not in first["tags"].get("family", [])
    epoch = store.row_mark_epoch(con)
    con.execute("DROP TRIGGER row_mark_tags_ins")
    con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, 'family', 'pickle')", (d,))
    con.commit()
    rows = {r["deal_id"]: r for r in json.loads(read("1")[1])}
    assert "pickle" in rows[d]["tags"]["family"], "while the trigger is missing: the store's"
    assert store.ensure_row_mark(con) and store.row_mark_epoch(con) != epoch, "re-making a trigger is a new epoch"
    rows = {r["deal_id"]: r for r in json.loads(read("1")[1])}
    assert "pickle" in rows[d]["tags"]["family"], "after the trigger is back: still the store's (other epoch)"
    assert read("1") == read("0")
    assert not store.ensure_row_mark(con), "nothing to re-make: the epoch stays"


def test_content_cache_is_bounded():
    """(review of #225) at most CONTENT_MAX deals are kept, oldest out first; answers are the same."""
    real = S.CONTENT_MAX
    S.CONTENT_MAX = 2
    try:
        assert B.build(parity="off")["swapped"]
        S._CAND_CACHE.clear()
        first = read("1")
        assert len(S._CONTENT["rows"]) <= 2
        assert read("1") == first == read("0")
    finally:
        S.CONTENT_MAX = real


def _far_venue(con):
    con.execute("INSERT OR IGNORE INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, "
                "fetched_at, addr) VALUES ('node/9', 'Far Place', 'far place', 'restaurant', 40.9, -73.5, ?, "
                "'https://x.example', 'osm', ?, '9 Main St, New York, NY 10001')", (store.cell_of(40.9, -73.5), T1))
    con.execute("UPDATE venues SET lat = 40.9, lon = -73.5 WHERE venue_id = 'node/9'")


def test_deals_that_became_servable_after_the_build_are_served():
    """(review of 2026-12-09, blocking for the default) graph.db holds only what was servable at its snapshot and only
    the morning job builds. A deal re-activated after it (a hold lifted through its status), a city onboarded after
    it (new venue, new deal) or a deal moved to a venue in the circle was missing from the graph read until the next
    build while the store read served it. Each is a write to the deal's row, so the change marker lists it."""
    con = store.connect()
    _far_venue(con)
    held = deal(con, "node/1", "$4 margaritas")
    moved = deal(con, "node/9", "$9 pitchers")                  # node/9 is outside the 2.5 km circle
    con.execute("UPDATE deals SET status = 'held' WHERE deal_id = ?", (held,))
    con.commit()
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    before = {r["deal_id"] for r in json.loads(read("1")[1])}
    assert held not in before and moved not in before
    con.execute("UPDATE deals SET status = 'active' WHERE deal_id = ?", (held,))
    con.execute("UPDATE deals SET venue_id = 'node/2' WHERE deal_id = ?", (moved,))
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                "addr) VALUES ('node/8', 'New Place', 'new place', 'bar', 40.7505, -73.9805, ?, 'https://x.example', "
                "'osm', ?, '2 Main St, New York, NY 10001')", (store.cell_of(40.7505, -73.9805), T1))
    onboarded = deal(con, "node/8", "$3 drafts")
    con.commit()
    on, off = read("1"), read("0")
    got = {r["deal_id"] for r in json.loads(on[1])}
    assert held in got, "a deal re-activated after the build is served"
    assert moved in got, "a deal moved into the circle after the build is served"
    assert onboarded in got and "node/8" in {v for v, _ in on[0]}, "a venue and deal onboarded after the build"
    assert on == off


def test_known_lag_without_a_write_to_the_deal():
    """(review of 2026-12-09, not blocking: documented) eligibility gained after the build WITHOUT a write to the
    deal's row is not in the change marker: a tier set back to served by deal_tier alone, or a venue moved into the
    circle with no deal written. The graph read misses those until the next build (at most conn.MAX_AGE_H); nothing
    stale or held is ever served. When this is fixed, flip these asserts."""
    con = store.connect()
    _far_venue(con)
    t = deal(con, "node/0", "$5 sangria")
    far = deal(con, "node/9", "$1 oysters")
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at) VALUES (?, 'unserved', ?)", (t, T1))
    con.commit()
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    con.execute("DELETE FROM deal_tier WHERE deal_id = ?", (t,))
    con.execute("UPDATE venues SET lat = 40.7506, lon = -73.9806 WHERE venue_id = 'node/9'")
    con.commit()
    on = {r["deal_id"] for r in json.loads(read("1")[1])}
    off = {r["deal_id"] for r in json.loads(read("0")[1])}
    assert t in off and far in off
    assert t not in on and far not in on, "known lag: waits for the next build"
    con.execute("UPDATE venues SET lat = 40.9, lon = -73.5 WHERE venue_id = 'node/9'")
    con.commit()


def _trace_read(flag: str | None) -> dict:
    from dealfinder import public as P
    if flag is None:
        os.environ.pop("ATLAS_GRAPH_READ", None)
    else:
        os.environ["ATLAS_GRAPH_READ"] = flag
    try:
        got = P.deals_near_v2(near={"lat": HERE[0], "lon": HERE[1]}, at=_AT_NOW, radius_mi=1)
    finally:
        os.environ.pop("ATLAS_GRAPH_READ", None)
    return got["trace"]["read"], [d["id"] for d in got.get("deals") or []]


def test_a_wider_circle_reads_only_what_it_adds():
    """(2026-12-22) deals_near widens from 3 to 25 miles: a venue or a deal of the inner circle is read once a request, and
    the wide circle is the one a read of its own gives, with and without the graph build."""
    con = store.connect()
    con.execute("UPDATE deals SET status = 'active'")
    con.execute("DELETE FROM deal_tier")
    con.commit()
    asked, real = [], S._tiers.load
    show = lambda got: json.dumps(got, sort_keys=True, default=str)  # noqa: E731
    for flag in ("1", "0"):
        os.environ["ATLAS_GRAPH_READ"] = flag
        near, wide = show(S._read_graph(*HERE, 200)), show(S._read_graph(*HERE, 2500))
        S._tiers.load = lambda c, ids, *a, **k: asked.append(list(ids)) or real(c, ids, *a, **k)
        tok = S.RINGS.set({})
        try:
            assert show(S._read_graph(*HERE, 200)) == near and show(S._read_graph(*HERE, 2500)) == wide
            assert show(S._read_graph(*HERE, 200)) == near, "a smaller circle after it is its own read"
        finally:
            S.RINGS.reset(tok)
            S._tiers.load = real
            os.environ.pop("ATLAS_GRAPH_READ", None)
        inner, added = set(asked[0]), set(asked[1])
        assert inner and added and not inner & added, (inner, added)
        asked.clear()


def test_alternatives_are_looked_for_only_in_the_circle_that_answers():
    from dealfinder import public as P
    calls, real = [], S.alternatives
    S.alternatives = lambda *a, **k: calls.append(1) or real(*a, **k)
    try:
        got = P.deals_near_v2(near={"lat": HERE[0], "lon": HERE[1]}, q="prime rib", at=_AT_NOW)
    finally:
        S.alternatives = real
    assert len(got["trace"]["radius"]["tried"]) == len(P.RADIUS_LADDER_MI) and len(calls) == 1, calls


def test_the_trace_says_when_and_why_the_graph_read_fell_back():
    """(review of 2026-12-09) deals_near's trace carries `read`: from the graph (its build id), or from the store
    with fell_back and the reason. Every fallback answers exactly as the store read."""
    con = store.connect()
    store.ensure_row_mark(con)
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    off, ids_off = _trace_read("0")
    assert off["from"] == "store" and off["fell_back"] and "off" in off["why"], off
    on, ids_on = _trace_read("1")
    assert on["from"] == "graph" and on.get("build") and "fell_back" not in on, on
    assert ids_on == ids_off
    real = C.MAX_AGE_H
    C.MAX_AGE_H = -1.0
    try:
        r, ids = _trace_read("1")
    finally:
        C.MAX_AGE_H = real
    assert r["from"] == "store" and "old" in r["why"] and ids == ids_off, r
    con.execute("DROP TRIGGER row_mark_evidence_upd")
    con.commit()
    r, ids = _trace_read("1")
    assert r["from"] == "store" and "trigger is missing" in r["why"] and ids == ids_off, r
    store.ensure_row_mark(con)                                   # back, in a new epoch: the build is not trusted
    r, ids = _trace_read("1")
    assert r["from"] == "store" and "re-made" in r["why"] and ids == ids_off, r
    assert B.build(parity="off")["swapped"]
    assert _trace_read("1")[0]["from"] == "graph"
    real = S.CHANGED_MAX
    S.CHANGED_MAX = 0
    try:
        con.execute("UPDATE deals SET price = price WHERE deal_id = ?", (IDS["a"],))
        con.commit()
        r, ids = _trace_read("1")
        assert r["from"] == "store" and "changed since" in r["why"] and ids == ids_off, r
        asked = []
        con.set_trace_callback(asked.append)
        assert "changed since" in S._changed_since(con, S._BUILD_SEQ[next(iter(S._BUILD_SEQ))])[1]
        con.set_trace_callback(None)
        assert not [q for q in asked if "JOIN deals" in q], "the same store is not asked twice"
    finally:
        S.CHANGED_MAX = real
    con.execute("DELETE FROM row_mark")                          # emptied (or a restore): behind the build
    con.commit()
    r, ids = _trace_read("1")
    assert r["from"] == "store" and "behind" in r["why"] and ids == ids_off, r
    con.execute("UPDATE deals SET price = price WHERE deal_id = ?", (IDS["a"],))   # one write: ahead again
    con.commit()
    assert _trace_read("1")[0]["from"] == "graph"
    # the serving process's short read cache carries the note of the read it reuses
    S.GRAPH_TTL_S = 30.0
    try:
        S._GRAPH.clear()
        a, b = _trace_read("1")[0], _trace_read("1")[0]
        assert a == b and a["from"] == "graph", (a, b)
        assert _trace_read("0")[0]["from"] == "store", "the switch is part of the cache key"
    finally:
        S.GRAPH_TTL_S = 0.0
        S._GRAPH.clear()


def test_default_on_falls_back_silently_without_a_usable_build():
    """(plan PR 27) with the switch unset the graph read serves when a build is usable; otherwise the store's own
    read answers exactly as with the switch off, and trace.read says fell_back and why: no build yet (data/graph/ is
    empty until the morning job's first graph-build), a build older than conn.MAX_AGE_H, and a build whose parity
    check failed (the swap is refused, so yesterday's build keeps serving until it too is past its age)."""
    from dealfinder.atlas.graph import parity as GP
    con = store.connect()
    store.ensure_row_mark(con)
    assert B.build(parity="off")["swapped"]
    S._CAND_CACHE.clear()
    off, ids_off = _trace_read("0")
    on, ids_on = _trace_read(None)
    assert on["from"] == "graph" and on.get("build") and "fell_back" not in on, on
    assert ids_on == ids_off and off["fell_back"]
    old = on["build"]

    # no build at all: an empty graph folder
    empty = TMP / "empty-graph"
    empty.mkdir(exist_ok=True)
    os.environ["DEALFINDER_GRAPH_DIR"] = str(empty)
    try:
        r, ids = _trace_read(None)
    finally:
        os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
    assert r == {"from": "store", "fell_back": True, "why": "no graph build (run: jobs graph-build)"}, r
    assert ids == ids_off

    # a stale build
    real = C.MAX_AGE_H
    C.MAX_AGE_H = -1.0
    try:
        r, ids = _trace_read(None)
    finally:
        C.MAX_AGE_H = real
    assert r["from"] == "store" and r["fell_back"] and "h old (limit" in r["why"] and ids == ids_off, r

    # a build whose parity check fails: not swapped, yesterday's build keeps serving
    real_run = GP.run
    GP.run = lambda g, mode="full", **k: {"mode": mode, "cells": 5, "differ_cells": 1, "by_radius": {},
                                         "examples": [], "build_id": "x"}
    try:
        got = B.build(parity="sample")
    finally:
        GP.run = real_run
    assert not got["swapped"] and any(f.startswith("parity:") for f in got["fails"]), got
    assert not (TMP / "graph" / f"graph.{got['build_id']}.db").exists(), "the failed build is removed"
    r, ids = _trace_read(None)
    assert r["from"] == "graph" and r["build"] == old and ids == ids_off, r
    C.MAX_AGE_H = -1.0                                           # and once yesterday's build is past its age
    try:
        r, ids = _trace_read(None)
    finally:
        C.MAX_AGE_H = real
    assert r["from"] == "store" and r["fell_back"] and "old" in r["why"] and ids == ids_off, r


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
