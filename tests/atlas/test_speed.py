"""Offline tests for docs/DECISIONS.md 2026-12-21 "A faster crawl and morning": the store lookups made cheaper give the
answers the slow ones gave, and the morning script's overlapped step keeps its order.

    .venv/bin/python tests/atlas/test_speed.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_speed_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import discover, other_location, rolling, siblings, store, tiers  # noqa: E402


def _store():
    """300 venues in a few tight clusters on 12 sites (several spellings), watched pages, deals and evidence."""
    con = store.connect()
    rnd = random.Random(4)
    for i in range(300):
        c = i % 20
        lat, lon = 40.0 + c * 0.05 + rnd.uniform(-0.002, 0.002), -75.0 + rnd.uniform(-0.002, 0.002)
        site = f"site{rnd.randrange(12)}.test"
        web = rnd.choice([f"https://{site}/", f"http://www.{site}/x", f"https://{site}/loc/{c}"])
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?,?,?,'bar',?,?,?,?,'osm')", (f"n/{i}", f"Bar {i % 40}", f"bar {i % 40}", lat, lon,
                                                    store.cell_of(lat, lon), web))
        if i % 3 == 0:
            con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome) VALUES (?, 'venue', ?, 'linked')",
                        (f"https://{site}/p{i}", f"n/{i}"))
        if i % 7 == 0:
            con.execute("INSERT INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                        (f"n/{i}", "website", f"https://site{rnd.randrange(12)}.test/", "overture", None, "r", "2026-12-01"))
    for d in range(120):
        site, st = f"site{d % 12}.test", "active" if d % 5 else "expired"
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status) VALUES (?, 'venue', ?, 't', 'confirmed', ?)",
                    (f"d{119 - d:03}", f"n/{d}", st))
        con.execute("INSERT INTO deal_refresh (deal_id, url) VALUES (?,?)",
                    (f"d{119 - d:03}", rnd.choice([f"https://{site}/s", f"https://www.{site}/s/", f"https://{site}/other"])))
        for u in {rnd.choice([f"https://{site}/s", f"https://{site}/s/", f"https://{site}/q"]) for _ in range(2)}:
            con.execute("INSERT INTO evidence (deal_id, url, quote) VALUES (?,?,'q')", (f"d{119 - d:03}", u))
    con.commit()
    return con


CON = _store()


def test_rolling_page_rows_are_the_old_querys_rows_in_its_order():
    q = ("SELECT d.*, r.url AS r_url FROM deals d JOIN deal_refresh r USING(deal_id) WHERE d.status='active' AND "
         "d.scope='venue' AND r.url LIKE ? UNION ALL SELECT d.*, e.url AS r_url FROM deals d JOIN evidence e "
         "USING(deal_id) WHERE d.status='active' AND d.scope='venue' AND e.url LIKE ?")
    n = 0
    for s in range(12):
        cu = rolling.canon(f"https://site{s}.test/s")
        host, want, seen = cu.split("/")[0], [], set()
        for r in CON.execute(q, (f"%{host}%",) * 2):
            if r["deal_id"] not in seen and rolling.canon(r["r_url"]) == cu:
                seen.add(r["deal_id"])
                want.append(dict(r))
        got = rolling.page_rows(CON, cu)
        assert got == want, (cu, got, want)
        n += len(got)
    assert n > 30


def test_the_site_index_gives_the_venues_the_like_scan_gave():
    for s in range(12):
        site = f"site{s}.test"
        rows = CON.execute("SELECT v.venue_id, v.website FROM venues v WHERE v.website LIKE ? UNION SELECT v.venue_id, "
                           "f.value FROM venue_facts f JOIN venues v ON v.venue_id=f.venue_id WHERE f.field='website' AND "
                           "f.value LIKE ?", (f"%{site}%",) * 2).fetchall()
        want = list(dict.fromkeys(r[0] for r in rows if tiers.site_key(r[1]) == site))
        assert [v["venue_id"] for v in other_location._site_venues(CON, site)] == want and want, site


def test_kin_is_the_same_with_only_the_near_owners_read():
    """The reference: every other record on the site whose distance is within SAME_PLACE_M is considered."""
    real, asked = CON, []

    class Wide:                  # the lookup as it was: every owner of the site, however far
        def execute(self, q, a=()):
            if "CROSS JOIN page_watch" in q:
                asked.append(1)
                return real.execute("SELECT DISTINCT owner FROM page_watch WHERE scope='venue' AND url LIKE ? AND owner<>?",
                                    (a[4], a[5]))
            return real.execute(q, a)
    n = 0
    for i in range(300):
        for s in range(12):
            a, b = siblings.kin(CON, f"n/{i}", f"site{s}.test"), siblings.kin(Wide(), f"n/{i}", f"site{s}.test")
            assert a == b, (i, s, a, b)
            n += bool(a)
    assert asked and n, (len(asked), n)


def test_has_other_branch_is_asked_again_when_a_venue_is_added():
    v = {"venue_id": "x/1", "website": "https://newsite.test/", "lat": 41.0, "lon": -75.0}
    assert discover._has_other_branch(CON, v) is False
    CON.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('x/2', 'B', 'b', 'bar', 42.0, -75.0, ?, 'https://www.newsite.test/', 'osm')", (store.cell_of(42.0, -75.0),))
    CON.commit()
    assert discover._has_other_branch(CON, v) is True


def test_the_lookups_use_their_indexes():
    for q, a, ix in (("SELECT text, at FROM page_snapshot WHERE url=? AND at>=? ORDER BY at DESC LIMIT 1", ("u", "2"),
                      "page_snapshot_url"),
                     ("SELECT url FROM site_page WHERE venue_id=?", ("v",), "site_page_venue"),
                     ("SELECT url FROM page_watch WHERE owner=?", ("v",), "page_watch_owner"),
                     ("SELECT deal_id FROM evidence WHERE url=?", ("u",), "evidence_url")):
        plan = " ".join(r[3] for r in CON.execute("EXPLAIN QUERY PLAN " + q, a))
        assert ix in plan, (q, plan)


def test_the_morning_runs_find_sites_beside_the_reads_and_waits_for_it_before_the_graph():
    sh = (ROOT / "ops" / "atlas-morning.sh").read_text()
    at = [sh.index(x) for x in ('rm -rf "$LOCK"\ntrap - EXIT', "\nstep chain-repair", "\nstep catch-up", "( step find-sites",
                                "\nstep row-check", "step adjudicate", "step carried-recheck", "wait $FIND_PID",
                                "\nstep graph-build")]
    assert at == sorted(at), at
    # what runs beside it takes no lock (find-sites holds it) and fetches nothing
    for f in ("row_check.py", "adjudicate.py", "carried_audit.py"):
        src = (ROOT / "dealfinder" / "atlas" / f).read_text()
        if f == "row_check.py":          # its --recheck-conditions and --undo take the lock; the morning passes neither
            assert "\nstep row-check row-check --exit-zero\n" in sh
            src = src.split("\ndef recheck_conditions(")[0]
        assert "morning_lock" not in src and "held_lock" not in src, f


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
