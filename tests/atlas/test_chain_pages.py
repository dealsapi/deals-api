"""Offline tests for the chain page store (chain_offers.store_pages, table chain_page). No network, no model.

    .venv/bin/python tests/atlas/test_chain_pages.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_pages_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_CHAIN_PAGES", None)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import chain_offers as C  # noqa: E402
from dealfinder.atlas import eval_gate as G  # noqa: E402
from dealfinder.atlas import lineage, store  # noqa: E402

C.seed_chains = lambda: {"examplechain": {"brand_key": "examplechain", "name": "Example Chain"}}
URL = "https://www.examplechain.test/deals"
_n = [0]
PAGE = ("<html><body><h1>Deals</h1><p>Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee. Prices and "
        "participation may vary.</p></body></html>")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def test_a_page_is_stored_once_per_text_compressed_and_found_by_the_audit_reader():
    con = fresh_db()
    assert C.store_pages(con, {URL: PAGE}, "examplechain", "brand_job") == 1
    assert C.store_pages(con, {URL: PAGE}, "examplechain", "brand_job") == 1
    con.commit()
    rows = con.execute("SELECT url, hash, brand_key, job FROM chain_page").fetchall()
    assert len(rows) == 1 and rows[0]["brand_key"] == "examplechain", [dict(r) for r in rows]
    t = lineage.snapshot_text(con, rows[0]["hash"])
    assert "participation may vary" in t and "<p>" not in t, t
    raw = con.execute("SELECT text FROM page_snapshot WHERE hash=?", (rows[0]["hash"],)).fetchone()[0]
    assert isinstance(raw, bytes) and len(raw) < len(t.encode()) + 64
    p = G.Store(con, "2099-01-01T00:00:00+00:00").page_text(URL)
    assert p and "meal deal" in p["text"].lower(), p


def test_only_the_newest_texts_of_a_url_are_kept_and_long_pages_are_cut():
    con = fresh_db()
    for i in range(C.CHAIN_PAGE_KEEP + 3):
        C.store_pages(con, {URL: PAGE.replace("$6", f"${i + 6}")}, "examplechain", "brand_job")
        time.sleep(0.002)
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM chain_page WHERE url=?", (URL,)).fetchone()[0]
    snaps = con.execute("SELECT COUNT(*) FROM page_snapshot WHERE url IS NULL").fetchone()[0]
    assert n == C.CHAIN_PAGE_KEEP and snaps == C.CHAIN_PAGE_KEEP, (n, snaps)
    C.store_pages(con, {URL + "/long": "x" * (C.CHAIN_PAGE_CHARS + 5000)}, None, "chain_check")
    h = con.execute("SELECT hash FROM chain_page WHERE url=?", (URL + "/long",)).fetchone()[0]
    assert len(lineage.snapshot_text(con, h)) == C.CHAIN_PAGE_CHARS


def test_a_chain_page_text_survives_the_lineage_prune_and_the_switch_stores_nothing():
    con = fresh_db()
    C.store_pages(con, {URL: PAGE}, "examplechain", "brand_job")
    h = con.execute("SELECT hash FROM chain_page").fetchone()[0]
    assert lineage.drop_unreferenced(con, [h]) == 0
    assert con.execute("SELECT 1 FROM page_snapshot WHERE hash=?", (h,)).fetchone()
    os.environ["ATLAS_CHAIN_PAGES"] = "0"
    try:
        assert C.store_pages(con, {URL + "/2": PAGE}, None, "brand_job") == 0
    finally:
        os.environ.pop("ATLAS_CHAIN_PAGES")


def test_the_brand_job_stores_every_page_it_read_even_on_an_unmigrated_table():
    con = fresh_db()
    assert C.from_brand_job(con, "examplechain", [], {URL: PAGE, URL + "/2": "<html><body><p>rewards</p></body></html>"}) is None
    assert con.execute("SELECT COUNT(*) FROM chain_page WHERE job='brand_job'").fetchone()[0] == 2
    assert C.store_pages(con, {URL + "/bad": None, "": PAGE}, None, "brand_job") == 0, "nothing to store: no error"


def test_review_a_chain_page_never_becomes_a_venue_pages_newest_text():
    """(review) page_set.stored_text and the other venue readers find a page's newest snapshot by page_snapshot.url:
    a chain text is stored without one, and an existing venue snapshot of the same text keeps its own url."""
    from dealfinder.atlas import page_set, still_on_page
    con = fresh_db()
    venue_text = "deals get the $6 meal deal at our restaurant"
    hv = lineage.put_snapshot(con, venue_text, URL, "2026-12-01T00:00:00+00:00")
    C.store_pages(con, {URL: PAGE}, "examplechain", "brand_job")
    con.commit()
    t, where = page_set.stored_text(con, URL)
    assert t == venue_text, (t, where)
    assert con.execute("SELECT COUNT(*) FROM page_snapshot WHERE url=?", (URL,)).fetchone()[0] == 1
    assert "participation may vary" in C.chain_page_text(con, URL)[0]
    # the very same text as the venue's snapshot: shared, the venue's url kept
    C.store_pages(con, {URL + "/v": venue_text}, None, "chain_check")
    assert con.execute("SELECT url FROM page_snapshot WHERE hash=?", (hv,)).fetchone()[0] == URL
    assert C.chain_page_text(con, URL + "/v")[0] == venue_text, "a second url finds its text through chain_page"


def test_review_the_prune_never_drops_a_snapshot_another_table_names():
    con = fresh_db()
    texts = [PAGE.replace("$6", f"${i + 6}") for i in range(C.CHAIN_PAGE_KEEP + 1)]
    for t in texts[:1]:
        C.store_pages(con, {URL: t}, None, "brand_job")
    h0 = con.execute("SELECT hash FROM chain_page").fetchone()[0]
    con.execute("INSERT INTO deal_change (old_deal_id, at, status, source, page_hash) VALUES ('d1', '2026-12-01', 'held', 'x', ?)", (h0,))
    for t in texts[1:]:
        time.sleep(0.002)
        C.store_pages(con, {URL: t}, None, "brand_job")
    assert not con.execute("SELECT 1 FROM chain_page WHERE hash=?", (h0,)).fetchone(), "pruned from chain_page"
    assert con.execute("SELECT 1 FROM page_snapshot WHERE hash=?", (h0,)).fetchone(), "kept: a deal_change names it"


if __name__ == "__main__":
    only = sys.argv[1:]
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
