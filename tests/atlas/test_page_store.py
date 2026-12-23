"""Offline tests for the venue page store (atlas/page_store.py, table page_read). No network, no model.

    .venv/bin/python tests/atlas/test_page_store.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_page_store_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ["ATLAS_PAGE_STORE"] = "0"
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import eval_gate as G  # noqa: E402
from dealfinder.atlas import jobs, lineage, offer_terms, other_location, page_set, page_store as PS, store  # noqa: E402
from dealfinder.atlas import unpriced_fill  # noqa: E402

URL = "https://www.bar.test/happy-hour"
_n = [0]


FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>")


def page(offer="Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas"):
    return (f"<html><body><main><h1>The Gin Mill</h1><p>{offer}</p>{FILL}<p>442 Amsterdam Ave</p></main></body>"
            "</html>")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


class On:
    def __enter__(self):
        os.environ["ATLAS_PAGE_STORE"] = "1"

    def __exit__(self, *a):
        os.environ["ATLAS_PAGE_STORE"] = "0"


def got(body, status=200):
    return {URL: {"status": status, "text": body if status == 200 else ""}}


def test_off_stores_nothing():
    """(2026-12-08) on by default since the owner's decision of 12-07; ATLAS_PAGE_STORE=0 (set at the top of this
    file) stores nothing."""
    con = fresh_db()
    assert not PS.on()
    assert PS.keep_fetched(con, got(page()), "refresh") == 0
    assert con.execute("SELECT COUNT(*) FROM page_read").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 0


def test_a_page_is_stored_once_per_text_without_a_url_and_the_venue_readers_do_not_see_it():
    con = fresh_db()
    with On():
        assert PS.keep_fetched(con, got(page()), "refresh", {URL: "node/1"}) == 1
        assert PS.keep_fetched(con, got(page()), "rescreen") == 1
        assert PS.keep_fetched(con, {URL: {"status": 0, "skipped": True}}, "refresh") == 0
    rows = [dict(r) for r in con.execute("SELECT * FROM page_read")]
    assert len(rows) == 1 and rows[0]["owner"] == "node/1" and rows[0]["job"] == "rescreen", rows
    assert rows[0]["read_at"] >= rows[0]["first_read"]
    s = con.execute("SELECT url, text FROM page_snapshot WHERE hash=?", (rows[0]["hash"],)).fetchone()
    assert s["url"] is None and isinstance(s["text"], bytes)
    t = lineage.snapshot_text(con, rows[0]["hash"])
    assert "$7 margaritas" in t and "<p>" not in t, t
    assert page_set.stored_text(con, URL) == (None, None)
    assert PS.newest(con, URL.replace("https://www.", "http://"))[0] == t      # any spelling of the url


def test_only_the_newest_texts_of_a_url_are_kept_and_their_orphan_snapshots_go():
    con = fresh_db()
    with On():
        for i in range(PS.KEEP + 2):
            PS.keep(con, URL, page(f"Happy hour ${i + 3} drafts"), "refresh")
            time.sleep(0.002)
    assert con.execute("SELECT COUNT(*) FROM page_read").fetchone()[0] == PS.KEEP
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == PS.KEEP
    assert f"${PS.KEEP + 4} drafts" in PS.newest(con, URL)[0]


def test_long_pages_are_cut_at_the_cap():
    con = fresh_db()
    with On():
        PS.keep(con, URL, "word " * 100_000, "sweep")
    assert con.execute("SELECT chars FROM page_read").fetchone()[0] == PS.chars_cap()


def test_a_304_redates_only_the_text_of_the_version_page_watch_has():
    con = fresh_db()
    con.execute("INSERT INTO page_watch (url, scope, owner, page_hash) VALUES (?, 'venue', 'node/1', 'v1')", (URL,))
    old = "2026-01-01T00:00:00+00:00"
    with On():
        PS.keep(con, URL, page(), "refresh", at=old, watch_now=True)
        assert PS.keep_fetched(con, got("", 304), "refresh") == 1
        assert con.execute("SELECT read_at FROM page_read").fetchone()[0] > old
        con.execute("UPDATE page_read SET read_at=?", (old,))
        con.execute("UPDATE page_watch SET page_hash='v2'")       # the page changed and the store did not see it
        assert PS.keep_fetched(con, got("", 304), "refresh") == 0
        assert con.execute("SELECT read_at FROM page_read").fetchone()[0] == old
        PS.keep(con, URL + "/x", page(), "rescreen")               # not watch_now: never re-dated by a 304
        assert con.execute("SELECT watch_hash FROM page_read WHERE url=?", (URL + "/x",)).fetchone()[0] is None


def test_prune_drops_old_texts_and_keeps_a_snapshot_something_else_names():
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(days=PS.RETAIN_D + 1)).isoformat(timespec="seconds")
    with On():
        PS.keep(con, URL, page(), "refresh", at=old)
        PS.keep(con, URL + "/b", page("Taco Tuesday $2 tacos"), "refresh", at=old)
        PS.keep(con, URL + "/c", page("Wine Wednesday half off bottles"), "refresh")
    hb = con.execute("SELECT hash FROM page_read WHERE url=?", (URL + "/b",)).fetchone()[0]
    con.execute("INSERT INTO deals (deal_id, scope, title, trust, status) VALUES ('d1', 'venue', 't', 'confirmed', 'active')")
    con.execute("INSERT INTO deal_field (deal_id, field, how, page_hash) VALUES ('d1', 'price', 'quote', ?)", (hb,))
    assert jobs.housekeep(con, dry_run=True)["page_read_stale"] == 2
    assert PS.prune(con) == 2
    assert [r[0] for r in con.execute("SELECT url FROM page_read")] == [URL + "/c"]
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 2     # /b's text kept: deal_field names it
    # (2026-12-22) a venue writer's text (it has a url) that a recent decision rests on stays; one of an old decision goes,
    # and so does /b's once its deal ends
    new = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for text, at in (("old decision", old), ("new decision", new)):
        con.execute("INSERT INTO decision_page (deal_id, at, kind, role, url, hash) VALUES ('d1', ?, 'retired', 'cited', ?, ?)",
                    (at, URL, lineage.put_snapshot(con, text, URL, old)))
    PS.prune(con)
    assert not lineage.snapshot_text(con, lineage.snapshot_hash("old decision"))
    assert lineage.snapshot_text(con, lineage.snapshot_hash("new decision")) and lineage.snapshot_text(con, hb)
    con.execute("UPDATE deals SET status='expired'")
    con.execute("DELETE FROM decision_page")
    PS.prune(con)
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 1 and PS.prune(con) == 0
    rep = PS.report(con)
    assert rep["rows"] == 1 and rep["texts"] == 1 and rep["bytes"] > 0 and rep["bytes_only_here"] == rep["bytes"], rep


def test_training_text_is_only_a_copy_first_read_from_the_policy_date():
    """(2026-12-22) the bot page says so; a re-read of an unchanged old copy does not make it new."""
    from dealfinder import policy
    con, old = fresh_db(), policy.TRAINING_TEXT_FROM
    try:
        policy.TRAINING_TEXT_FROM = "2026-12-24"
        with On():
            PS.keep(con, URL, page(), "refresh", at="2026-12-23T23:59:59+00:00")
            PS.keep(con, URL, page(), "refresh", at="2026-12-26T00:00:00+00:00")
            PS.keep(con, URL + "/n", page("Taco Tuesday $2 tacos"), "refresh", at="2026-12-24T00:00:00+00:00")
        rows = [tuple(r) for r in con.execute("SELECT url, first_read, read_at FROM page_read")]
        assert PS.training_text(con, URL) is None, rows
        assert "taco tuesday" in (PS.training_text(con, URL + "/n") or ""), rows
        policy.TRAINING_TEXT_FROM = ""
        assert PS.training_text(con, URL + "/n") is None
    finally:
        policy.TRAINING_TEXT_FROM = old


def test_lineage_keeps_a_page_read_text_and_a_venue_writer_adopts_it():
    con = fresh_db()
    with On():
        PS.keep(con, URL, page(), "refresh")
    h = con.execute("SELECT hash FROM page_read").fetchone()[0]
    assert lineage.drop_unreferenced(con, [h]) == 0
    t = lineage.snapshot_text(con, h)
    # a decision later keeps the very same text for the url: the snapshot takes the url, as it would have without
    # the store, so page_set.stored_text finds it; the store's prune never deletes it
    assert lineage.put_snapshot(con, t, URL, "2026-12-07T10:00:00+00:00") == h
    assert page_set.stored_text(con, URL)[0] == t
    con.execute("DELETE FROM page_read")
    assert lineage.drop_orphan(con, h) == 0 and lineage.snapshot_text(con, h) == t


def test_the_gate_and_the_recheck_readers_read_the_store():
    con = fresh_db()
    old_t = page("Happy hour $9 drafts")
    lineage.put_snapshot(con, PS.text_of(old_t), URL, "2026-11-01T00:00:00+00:00")     # an older evidence snapshot
    with On():
        PS.keep(con, URL, page(), "refresh", at="2026-12-01T00:00:00+00:00")
        PS.keep(con, URL, page(), "refresh", at="2026-12-06T00:00:00+00:00")           # read again: re-dated
        PS.keep(con, URL + "/only", page("Oyster hour $1 oysters"), "sweep", at="2026-12-06T00:00:00+00:00")
    # the evening gate's packet builder
    p = G.Store(con, "2026-12-07T00:00:00+00:00").page_text(URL)
    assert p and "$7 margaritas" in p["text"] and p["read_at"].startswith("2026-12-06"), p
    p = G.Store(con, "2026-12-03T00:00:00+00:00").page_text(URL)       # first read before asof, re-read after it
    assert p and "$7 margaritas" in p["text"] and p["read_at"].startswith("2026-12-01"), p
    p = G.Store(con, "2026-11-15T00:00:00+00:00").page_text(URL)       # before the store's text: the old snapshot
    assert p and "$9 drafts" in p["text"], p
    assert "$1 oysters" in G.Store(con, "2026-12-07T00:00:00+00:00").page_text(URL + "/only")["text"]
    # price-terms / unpriced-fill / hold-unpriced (offer_terms._Pages)
    pg = offer_terms._Pages(con)
    assert "$7 margaritas" in pg.get(URL)[0] and "$1 oysters" in pg.get(URL + "/only")[0]
    # hold-other-location
    sn = other_location._snapshots(con, {URL, URL + "/only"})
    assert "$7 margaritas" in sn[URL] and "$1 oysters" in sn[URL + "/only"], sn
    # unpriced-fill without the job's cache
    assert "$7 margaritas" in dict(unpriced_fill.stored_pages(con, "d0", [URL]))[URL]
    assert PS.stored_text(con, URL)[1].startswith("page_read 2026-12-06")
    # a newer venue snapshot still wins over an older store text
    lineage.put_snapshot(con, PS.text_of(page("Happy hour $4 drafts")), URL, "2026-12-07T00:00:00+00:00")
    assert "$4 drafts" in offer_terms._Pages(con).get(URL)[0] and "$4 drafts" in PS.stored_text(con, URL)[0]


def test_a_reverted_page_gives_the_venue_readers_the_writers_newest_text():
    """(review of #164, blocker) T1 -> T2 -> T1 with the store on: page_set.stored_text must say T1 (as with the store
    off), not the stale T2; the evidence's old snapshot loses its url instead of staying a venue snapshot forever."""
    for on in (False, True):
        con = fresh_db()
        f = [{"field": "price", "ord": 0, "how": "exact", "value": "5"}]
        for body, at in ((page("Happy hour $5 drafts"), "2026-12-01T08:00:00+00:00"),
                         (page("Happy hour $6 drafts"), "2026-12-02T08:00:00+00:00"),
                         (page("Happy hour $5 drafts"), "2026-12-03T08:00:00+00:00")):
            t = PS.text_of(body)
            h = lineage.put_snapshot(con, t, URL, at)
            lineage.write_fields(con, "d1", f, URL, h, at, "x", at)
            if on:
                PS.keep(con, URL, body, "refresh", at=at, force=True)
        t, where = page_set.stored_text(con, URL)
        assert "$5 drafts" in t and where.endswith("2026-12-03T08:00:00+00:00"), (on, where)
        if on:      # the $6 text is the store's only: no url any more
            h6 = lineage.snapshot_hash(PS.text_of(page("Happy hour $6 drafts")))
            assert con.execute("SELECT url FROM page_snapshot WHERE hash=?", (h6,)).fetchone()[0] is None


def test_thin_refused_and_short_reads_are_not_kept_and_never_beat_a_fuller_snapshot():
    con = fresh_db()
    with On():
        assert PS.keep_fetched(con, {URL: {"status": 200, "text": "<html><body>Loading...</body></html>"}}, "x") == 0
        assert PS.keep_fetched(con, {URL: {"status": 200, "text": page(), "refused": True}}, "x") == 0
        long_t = PS.text_of(page("Happy hour $5 drafts " + "and more plates from the kitchen " * 40))
        lineage.put_snapshot(con, long_t, URL, "2026-12-01T00:00:00+00:00")
        PS.keep(con, URL, "<p>" + "Sorry, this page is temporarily unavailable. " * 6 + "</p>", "refresh",
                at="2026-12-06T00:00:00+00:00")
    assert con.execute("SELECT COUNT(*) FROM page_read").fetchone()[0] == 1
    assert "$5 drafts" in offer_terms._Pages(con).get(URL)[0]
    assert "$5 drafts" in other_location._snapshots(con, {URL})[URL]
    assert "$5 drafts" in PS.stored_text(con, URL)[0]
    assert PS.prefer(100, 150) and not PS.prefer(100, 250) and PS.prefer(5, None)


def test_the_command_is_store_only_and_reports():
    assert "page-store" in jobs.STORE_ONLY
    con = fresh_db()
    rep = PS.report(con)
    assert rep["rows"] == 0 and rep["on"] is False and rep["keep"] == PS.KEEP, rep


if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
