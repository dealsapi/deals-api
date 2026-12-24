#!/usr/bin/env python3
"""Typed holds and venue facts (graph plan PRs 20 and 21, docs/ONTOLOGY.md step 4). Offline: a temp store.

PR 20: venue facts are written beside meta by triggers (readers still read meta). PR 21: holds are read and written
in the `hold` table only; nothing writes a hold into meta any more.

  .venv/bin/python tests/atlas/test_typed_facts.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-typed-facts-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import holds, store  # noqa: E402

T1 = "2026-12-01T00:00:00+00:00"
HOLD_PREFIXES = tuple(p for p, table, *_ in store.TYPED_FAMILIES if table == "hold")


def clean() -> dict:
    rep = store.typed_facts(store.connect())
    assert rep["differences"] == 0, json.dumps(rep, indent=1)
    return rep


def test_venue_families_have_triggers_and_holds_have_none():
    con = store.connect()
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    for prefix, table, *_ in store.TYPED_FAMILIES:
        name = prefix.rstrip(":")
        want = {f"meta_ins_{name}", f"meta_del_{name}", f"meta_upd_{name}"}
        assert (want <= have) if table != "hold" else not (want & have), name


def test_venue_fact_writes_of_every_kind_reach_the_typed_rows():
    con = store.connect()
    con.execute("INSERT INTO meta VALUES (?, ?)", ("hours:node/1", json.dumps({"src": "site", "url": "https://v.example/", "at": T1,
                                                                             "osm": "Mo-Fr 09:00-17:00"})))
    con.execute("INSERT INTO meta VALUES (?, ?)", ("closure:node/1", json.dumps({"from": "2026-12-24", "to": "2027-01-02",
                                                                               "quote": "closed for the holidays", "url": "u", "at": T1})))
    con.execute("INSERT INTO meta VALUES (?, ?)", ("closed_days:node/1", json.dumps({"days": [0, 6], "url": "u", "at": T1})))
    con.execute("INSERT INTO meta VALUES (?, ?)", ("closed:node/2", json.dumps({"permanent": True, "quote": "we closed",
                                                                              "src": "site", "url": "u", "at": T1})))
    con.execute("INSERT INTO meta VALUES (?, ?)", ("hoursx:node/9", "not a family"))     # a look-alike key: not copied
    con.commit()
    clean()
    assert dict(con.execute("SELECT basis, osm FROM venue_hours WHERE venue_id = 'node/1'").fetchone()) == \
        {"basis": "site", "osm": "Mo-Fr 09:00-17:00"}
    assert tuple(con.execute("SELECT from_date, to_date FROM venue_closure").fetchone()) == ("2026-12-24", "2027-01-02")
    assert json.loads(con.execute("SELECT days FROM venue_closed_days").fetchone()[0]) == [0, 6]
    assert con.execute("SELECT permanent FROM venue_closed WHERE venue_id = 'node/2'").fetchone()[0] == 1
    con.execute("INSERT OR IGNORE INTO meta VALUES (?, ?)", ("hours:node/1", json.dumps({"src": "other"})))
    con.execute("UPDATE meta SET v = ? WHERE k = 'hours:node/1'", (json.dumps({"src": "osm", "at": T1}),))
    con.execute("UPDATE meta SET k = 'closed:node/3' WHERE k = 'closed:node/2'")
    con.commit()
    clean()
    assert con.execute("SELECT basis, url FROM venue_hours").fetchone()[:] == ("osm", None)
    assert [r[0] for r in con.execute("SELECT venue_id FROM venue_closed")] == ["node/3"]
    con.execute("DELETE FROM meta WHERE k LIKE ?", ("%:node/1",))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('hours:bad', 'not json')")     # never blocks the meta write
    con.commit()
    clean()
    assert con.execute("SELECT COUNT(*) FROM venue_closure").fetchone()[0] == 0
    assert con.execute("SELECT basis, detail FROM venue_hours WHERE venue_id = 'bad'").fetchone()[:] == (None, "not json")


def test_holds_api():
    con = store.connect()
    v = {"cause": "days_dated", "why": "days: the page says friday", "at": T1, "fp": "ab", "by": "repair-row-terms"}
    holds.put(con, "hold_terms:", "d1", json.dumps(v))
    holds.put(con, "hold_not_deal:", "d1", {"class": "menu", "why": "w", "at": T1})
    holds.put(con, "chain_hold:", "o1", json.dumps({"kind": "region_list", "why": "IL", "at": T1}))
    holds.put(con, "hold_unpriced:", "d3", json.dumps({"at": T1, "why": "first"}), ignore=True)
    holds.put(con, "hold_unpriced:", "d3", json.dumps({"at": T1, "why": "second"}), ignore=True)
    h = {(r["subject"], r["subject_id"], r["kind"]): dict(r) for r in con.execute("SELECT * FROM hold")}
    assert h["deal", "d1", "terms"]["cause"] == "days_dated" and h["deal", "d1", "terms"]["by"] == "repair-row-terms"
    assert json.loads(h["deal", "d1", "terms"]["detail"]) == v and h["deal", "d1", "not_deal"]["cause"] == "menu"
    assert h["chain_offer", "o1", "chain"]["cause"] == "region_list" and h["deal", "d3", "unpriced"]["why"] == "first"
    assert holds.get(con, "hold_terms:", "d1") == json.dumps(v) and holds.row_key(con, "hold_terms:d1") == (json.dumps(v),)
    assert holds.many(con, "hold_terms:", ["d1", "dx"]) == {"d1": json.dumps(v)}
    assert set(holds.every(con, "hold_unpriced:")) == {"d3"}
    assert con.execute(f"SELECT {holds.exists_sql('hold_terms:', '?')}", ("d1",)).fetchone()[0] == 1
    assert holds.drop_key(con, "hold_terms:d1") and not holds.drop(con, "hold_terms:", "d1")
    assert holds.drop_subject(con, "deal", "d1") == 1 and holds.get(con, "hold_not_deal:", "d1") is None
    for bad in ("hours:", "hold_nope:"):
        try:
            holds.put(con, bad, "x", "{}")
            raise AssertionError(bad)
        except ValueError:
            pass
    con.rollback()


def test_migration_moves_every_hold_and_loses_none():
    """A store as PR 20 left it (meta holds, the hold triggers, no mark): the first connect of PR 21 code copies every
    meta hold into `hold`, drops the hold triggers, marks the store, and leaves the meta rows frozen."""
    old = TMP / "pr20.db"
    with closing(sqlite3.connect(old)) as o:
        o.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        o.executescript(store.TYPED_DDL)
        rows = [("hold_unpriced:a", json.dumps({"at": T1, "why": "w"})), ("hold_terms:b", json.dumps({"cause": "c"})),
                ("hold_not_deal:c", json.dumps({"class": "per_user"})), ("hold_branch:d", "not json"),
                ("hold_programme:e", "{}"), ("hold_venue_closed:node/1", "{}"), ("chain_hold:o1", json.dumps({"kind": "dup"})),
                ("hold_price:node/1:pho", "{}"), ("hours:node/5", json.dumps({"src": "site"})), ("spend:x", "1")]
        o.executemany("INSERT INTO meta VALUES (?, ?)", rows)
        # PR 20's hold trigger, as it was created there
        o.execute("CREATE TRIGGER meta_ins_hold_terms AFTER INSERT ON meta WHEN substr(NEW.k,1,11)='hold_terms:' "
                  "BEGIN INSERT OR REPLACE INTO hold (subject, kind, subject_id, detail) VALUES ('deal','terms',"
                  "substr(NEW.k,12),NEW.v); END")
        o.commit()
    prev = store.DB
    try:
        store.DB = old
        store._local.con = None
        con = store.connect()
        assert holds.counts(con) == {p: 1 for p in HOLD_PREFIXES}, holds.counts(con)
        assert holds.get(con, "hold_branch:", "d") == "not json" and holds.get(con, "chain_hold:", "o1") == '{"kind": "dup"}'
        mark = json.loads(con.execute("SELECT v FROM meta WHERE k = ?", (store.HOLDS_MARK,)).fetchone()[0])
        assert mark["copied"] == {p: 1 for p in HOLD_PREFIXES}
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='meta_ins_hold_terms'").fetchone()
        assert con.execute("SELECT COUNT(*) FROM meta WHERE k LIKE 'hold_%' OR k LIKE 'chain_hold:%'").fetchone()[0] == 8
        assert store.migrate_holds(con) is None                                    # once
        con.execute("DELETE FROM meta WHERE k = 'hold_terms:b'")                  # frozen meta: no effect now
        con.commit()
        assert holds.get(con, "hold_terms:", "b") == json.dumps({"cause": "c"})
        rep = store.typed_facts(con, apply=True)
        assert rep["differences"] == 0 and rep["holds"] == {p: 1 for p in HOLD_PREFIXES}, rep
        # (review of #207) a rollback to PR 20 code recreates its hold triggers on connect; the next connect of this
        # code drops them all again, keeps the holds, and copies nothing a second time
        con.executescript(store._typed_triggers_all())
        con.commit()
        stale = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'meta_%' "
                                           "AND (name LIKE '%hold%')")]
        assert len(stale) == 3 * len(HOLD_PREFIXES), stale
        con.close()
        store._local.con = None
        store._inited.discard(str(old))
        con = store.connect()
        assert not con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'meta_%hold%'").fetchall()
        assert holds.counts(con) == {p: 1 for p in HOLD_PREFIXES}
        assert {r[1] for r in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND "
                                          "name LIKE 'meta_ins_%'")} == {"meta"}           # venue-fact triggers stay
        con.close()
    finally:
        store.DB = prev
        store._local.con = None


# The writers of every hold kind, as the jobs call them.
def _write_every_kind(con):
    from dealfinder.atlas import chain_repair, not_deal, other_location, row_terms, still_on_page
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, status, trust, first_seen) VALUES "
                "('w1', 'venue', 'node/1', '$5 burger', 'active', 'confirmed', ?)", (T1,))
    still_on_page.mark_unpriced(con, "w1", "test")
    assert row_terms.mark(con, "w1", "days_dated", "test", by="t")
    not_deal._mark(con, "w1", {"class": "per_user", "why": "test"}, "t")
    other_location._mark(con, "w1", "other_branch", "test", "https://x.example/", "t")
    holds.put(con, chain_repair.HOLD_PREFIX, "o9", json.dumps({"kind": "duplicate", "why": "t"}))
    row_terms.clear(con, "w1")
    con.commit()


def test_no_writer_writes_a_hold_into_meta():
    """Fails if any hold writer still writes meta: a TEMP trigger records every hold-shaped meta write while the
    writers of every kind run, and a scan of the code finds no SQL that writes meta next to a hold key."""
    con = store.connect()
    con.execute("CREATE TEMP TABLE meta_hold_writes (k TEXT)")
    where = " OR ".join(f"substr(NEW.k, 1, {len(p)}) = '{p}'" for p in HOLD_PREFIXES)
    con.execute(f"CREATE TEMP TRIGGER watch_meta_holds AFTER INSERT ON main.meta WHEN {where} "
                "BEGIN INSERT INTO meta_hold_writes VALUES (NEW.k); END")
    con.execute(f"CREATE TEMP TRIGGER watch_meta_holds_u AFTER UPDATE ON main.meta WHEN {where} "
                "BEGIN INSERT INTO meta_hold_writes VALUES (NEW.k); END")
    _write_every_kind(con)
    assert con.execute("SELECT COUNT(*) FROM meta_hold_writes").fetchone()[0] == 0, \
        [r[0] for r in con.execute("SELECT k FROM meta_hold_writes")]
    assert set(holds.counts(con)[p] for p in ("hold_unpriced:", "hold_not_deal:", "hold_branch:", "chain_hold:")) == {1}
    assert holds.counts(con)["hold_terms:"] == 0                                    # cleared by row_terms.clear
    con.execute("DROP TRIGGER watch_meta_holds")
    con.execute("DROP TRIGGER watch_meta_holds_u")
    # the code: no statement that writes meta names a hold key
    keys = re.compile(r"hold_(?:unpriced|terms|not_deal|branch|programme|venue_closed)|chain_hold|HOLD_KEY|"
                      r"UNPRICED_KEY|HOLD_PREFIX")
    write = re.compile(r"(?:INSERT|REPLACE|UPDATE|DELETE)[^\"']*\bmeta\b", re.I)
    bad = []
    for p in (ROOT / "dealfinder").rglob("*.py"):
        lines = p.read_text().splitlines()
        for i, ln in enumerate(lines):
            if write.search(ln) and any(keys.search(x) for x in lines[i:i + 2]):
                bad.append(f"{p.relative_to(ROOT)}:{i + 1}: {ln.strip()[:120]}")
    assert not bad, "\n".join(bad)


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
