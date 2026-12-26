#!/usr/bin/env python3
"""Evidence record v2 (atlas/lineage.py) and the one writer of local deals (atlas/writer.py): per-field selectors on a
content-hashed snapshot, OSM opening_hours as the window's canonical string, the record check, the change log, the
refresh's per-field check, and the field-level lineage behind fields=full. Offline: temp DBs, pages served by an httpx
MockTransport through the production fetch, no LLM (the verdict and extraction calls are replaced).

    .venv/bin/python tests/atlas/test_lineage.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_lineage_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_CHAIN_TABLE", None)
os.environ["ATLAS_ROW_CHECK"] = "0"   # (2026-12-10) the row check is on by default; its own tests are test_row_check.py
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    """No network: any connection that is not loopback fails the test run."""
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, lineage as L, refresh, search as S, store, tiers, verify, watch, writer as W  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402


def _no_net(*a, **k):
    raise OSError("no network in tests")


_venues._nominatim = _no_net
VERDICTS: list = []
refresh.ask_verdicts = lambda venue, url, rows, text, kind, today: (
    VERDICTS.append([r["deal_id"] for r in rows]) or None, {"cost_usd": 0.0, "error": "test: no verdict"})
discover._extract_rows = lambda snips, label, now, key, second_read=None: ([], {"cost_usd": 0.0})

_n = [0]
LAT, LON = 40.7845, -73.9775
QUOTE = "happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")


def page(offer="Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas"):
    return (f"<html><body><main><h1>The Gin Mill</h1><h2>Specials</h2><p>{offer}</p>{FILL}"
            f"<p>442 Amsterdam Ave, New York, NY 10024</p></main></body></html>")


def _quiesce():
    """(review of #85) The flake: S.search queues its request-log row to search's background writer thread, which
    connects to whatever store.DB is when it runs. A test that searched and returned left that write in flight; the
    next fresh() repointed store.DB, the writer opened the NEW file and ran the schema script on it at the same moment
    as this thread, and the main thread's `PRAGMA journal_mode=WAL` got "database is locked" (6 of 25 runs, always
    in the test after the serving test). Drain the queue and let any tile thread finish before switching stores."""
    import threading
    S.flush_writes(10.0)
    for th in threading.enumerate():
        if th is not threading.current_thread() and th.name.startswith("atlas-tiles"):
            th.join(10.0)


def fresh():
    _quiesce()
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', ?, ?, ?, 'https://bar.test/', '442 Amsterdam Ave', 'osm')",
                (LAT, LON, store.cell_of(LAT, LON)))
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer, release, ref) VALUES "
                "('node/1', 'website', 'https://bar.test/', 'overture', '2026-10', '08f2a100c0ffee')")
    con.commit()
    return con


ROW = {"scope": "venue", "venue_id": "node/1", "title": "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas",
       "deal_type": "happy_hour", "days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00",
       "items": [{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}], "trust": "confirmed"}
TAGS = {"daypart": ["happy_hour"], "category": ["drinks"], "gate": ["bar_only"], "basis": ["time_limited"]}
EV = [{"url": "https://bar.test/hh", "host": "bar.test", "kind": "venue_site", "quote": QUOTE, "page_confirmed": 1,
       "checked_at": "2026-11-20T09:00:00+00:00"}]
TEXT = verify.page_text(page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas, at the bar only"))


def write(con, row=None, text=TEXT, hints=None):
    did = W.write_local(con, dict(row or ROW), TAGS, EV, source="cell:1_2:drinks", page_text=text,
                        page_url=EV[0]["url"], fetched_at=EV[0]["checked_at"], extractor="extract:abcd1234:haiku",
                        hints=hints)
    con.commit()
    return did


# ---------------------------------------------------------------------------------------------- formats
def test_opening_hours_is_the_canonical_window_string_and_reads_back():
    cases = [(([0, 1, 2, 3, 4], "16:00", "19:00"), "Mo-Fr 16:00-19:00"),
             (([4, 5], "21:00", "02:00"), "Fr,Sa 21:00-02:00"),
             (([3], "21:00", "00:00"), "Th 21:00-24:00"),
             ((None, "11:00", "15:00"), "Mo-Su 11:00-15:00"),
             (([0, 2, 4], "17:00", None), "Mo,We,Fr 17:00+"),
             (([5, 6], None, None), "Sa,Su"),
             (([0, 1, 2, 3, 4], None, "19:00"), 'Mo-Fr "until 19:00"'),
             (([0, 1, 2, 4, 5, 6], "15:00", "18:00"), "Mo-We,Fr-Su 15:00-18:00")]
    for (days, a, b), want in cases:
        got = L.opening_hours(days, a, b)
        assert got == want, (days, a, b, got)
        back = L.parse_opening_hours(got)
        assert back == ((sorted(days) if days and len(days) < 7 else None), a, b), (got, back)


def test_a_snapshot_is_stored_once_per_content_compressed():
    con = fresh()
    h1 = L.put_snapshot(con, TEXT, "https://bar.test/hh", "t1")
    h2 = L.put_snapshot(con, TEXT, "https://bar.test/other", "t2")
    assert h1 == h2 == L.snapshot_hash(TEXT) and con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 1
    r = con.execute("SELECT text, chars, norm, url FROM page_snapshot").fetchone()
    assert zlib.decompress(r[0]).decode() == TEXT and r[1] == len(TEXT) and r[2] == L.SNAPSHOT_NORM and r[3].endswith("/hh")
    assert L.snapshot_text(con, h1) == TEXT


# ---------------------------------------------------------------------------------------------- locating
def test_each_field_gets_its_own_selector_on_the_page():
    con = fresh()
    venue = {"venue_id": "node/1", "name": "The Gin Mill", "_aliases": {"osm": "node/1", "overture": "x"}}
    fs = L.locate(dict(ROW, items=json.dumps(ROW["items"]), days=json.dumps(ROW["days"])), QUOTE, TEXT, TAGS, None, venue)
    by = {(f["field"], f["value"]): f for f in fs}
    assert by[("price", "5")]["exact"] == "$5" and by[("price", "7")]["exact"] == "$7", fs
    assert by[("item", "drafts")]["exact"] == "drafts" and by[("item", "margaritas")]["exact"] == "margaritas"
    assert by[("days", "Mo-Fr")]["exact"] == "mon-fri" and by[("days", "Mo-Fr")]["agrees"] == 1
    assert by[("hours", "Mo-Fr 16:00-19:00")]["exact"] == "4-7pm", fs
    assert by[("conditions", "bar_only")]["exact"] == "at the bar" and by[("conditions", "bar_only")]["how"] == "near"
    v = [f for f in fs if f["field"] == "venue"][0]
    assert json.loads(v["value"]) == {"venue_id": "node/1", "osm": "node/1", "overture": "x"} and v["exact"] == "the gin mill"
    for f in fs:          # a TextQuoteSelector: the exact text sits between its prefix and suffix in the snapshot
        if f["exact"]:
            assert TEXT[f["start"]:f["end"]] == f["exact"] and TEXT[:f["start"]].endswith(f["prefix"]), f
            assert TEXT[f["end"]:].startswith(f["suffix"]), f
    assert all(f["how"] in ("quote", "near", "page") for f in fs if f["exact"])


def test_a_field_the_page_does_not_state_is_recorded_as_not_located():
    row = dict(ROW, start_time="17:00", end_time="20:00")       # stored hours the page does not say
    fs = L.locate(row, QUOTE, TEXT, TAGS)
    h = [f for f in fs if f["field"] == "hours"][0]
    assert h["how"] == "none" and h["exact"] is None and not h["agrees"] and h["value"] == "Mo-Fr 17:00-20:00", h
    assert not L.schedule_located(fs)
    assert L.schedule_located(L.locate(ROW, QUOTE, TEXT, TAGS))


def test_an_extractors_field_quote_is_taken_only_where_the_page_states_the_stored_value():
    text = verify.page_text(page("Specials: $5 drafts, $7 margaritas. " + "x " * 200 + "Happy hour runs Mon-Fri, 4-7pm"))
    q = "specials: $5 drafts, $7 margaritas"
    fs = L.locate(ROW, q, text, TAGS)
    assert [f["how"] for f in fs if f["field"] == "hours"] == ["none"], "4-7pm is far beyond the quote's surroundings"
    good = L.locate(ROW, q, text, TAGS, hints={"hours": ["4-7pm"], "days": ["mon-fri"]})
    h = [f for f in good if f["field"] == "hours"][0]
    assert h["how"] == "model" and h["exact"] == "4-7pm" and h["agrees"], h
    bad = L.locate(ROW, q, text, TAGS, hints={"hours": ["5-8pm"], "days": ["sat-sun"]})   # not on the page / not the value
    assert {f["field"]: f["how"] for f in bad if f["field"] in ("hours", "days")} == {"hours": "none", "days": "none"}


# ---------------------------------------------------------------------------------------------- the writer
def test_the_writer_refuses_a_broken_record_before_writing_anything():
    con = fresh()
    for bad, why in ((dict(ROW, venue_id=None), "venue_id"), (dict(ROW, title=" "), "title"),
                     (dict(ROW, trust="maybe"), "trust"), (dict(ROW, days=[0, 9]), "days"),
                     (dict(ROW, start_time="4pm"), "start_time"), (dict(ROW, scope="brand"), "scope")):
        try:
            W.write_local(con, bad, TAGS, EV, source="t")
        except W.InvalidDeal as e:
            assert why in str(e), (why, e)
        else:
            raise AssertionError(f"accepted a record with bad {why}")
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == 0


def test_the_writer_stores_the_deal_its_fields_and_one_change_row_per_change():
    con = fresh()
    did = write(con)
    d = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    assert d and d["status"] == "active" and d["trust"] == "confirmed"
    fs = [dict(r) for r in con.execute("SELECT * FROM deal_field WHERE deal_id=? ORDER BY field, ord", (did,))]
    assert {f["field"] for f in fs} == {"price", "item", "days", "hours", "conditions", "venue"}, fs
    h = L.snapshot_hash(TEXT)
    assert all(f["page_hash"] == h and f["url"] == EV[0]["url"] and f["fetched_at"] == EV[0]["checked_at"] for f in fs)
    assert all(f["extractor"] == f"extract:abcd1234:haiku|locator:{L.LOCATOR_V}" and f["locator_v"] == L.LOCATOR_V
               for f in fs)
    ch = [dict(r) for r in con.execute("SELECT * FROM deal_change WHERE old_deal_id=?", (did,))]
    assert len(ch) == 1 and ch[0]["status"] == "created" and ch[0]["page_hash"] == h and ch[0]["old_terms"] is None
    assert json.loads(ch[0]["new_terms"])["start_time"] == "16:00" and ch[0]["source"] == "cell:1_2:drinks"
    write(con)                                     # the same terms re-found: no change row
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == 1
    write(con, dict(ROW, deal_id=did, end_time="20:00"),
          text=verify.page_text(page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only")))
    ch = [dict(r) for r in con.execute("SELECT * FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,))]
    assert [c["status"] for c in ch] == ["created", "rewritten"], ch
    assert json.loads(ch[1]["old_terms"])["end_time"] == "19:00" and json.loads(ch[1]["new_terms"])["end_time"] == "20:00"
    # the fields moved to the new page version; the old snapshot nothing points at any more is gone
    assert con.execute("SELECT COUNT(DISTINCT page_hash) FROM deal_field").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 1
    W.set_status(con, did, "expired", source="refresh", reason="gone", url=EV[0]["url"], checked_at=store.now_iso())
    W.set_status(con, did, "active", source="refresh-reeval", reason="restore_present")
    con.commit()
    st = [r[0] for r in con.execute("SELECT status FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,))]
    assert st == ["created", "rewritten", "expired", "restored"], st


def test_a_row_without_a_page_read_this_run_keeps_its_old_fields():
    con = fresh()
    did = write(con)
    n = con.execute("SELECT COUNT(*) FROM deal_field").fetchone()[0]
    W.write_local(con, dict(ROW), TAGS, EV, source="t")          # no page text: evidence v2 untouched
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM deal_field WHERE deal_id=?", (did,)).fetchone()[0] == n


# ---------------------------------------------------------------------------------------------- the refresh check
def test_check_fields_catches_a_changed_hour_or_item_that_the_quote_match_lets_through():
    fs = L.locate(ROW, QUOTE, TEXT, TAGS)
    assert L.check_fields(fs, TEXT) is None
    later = verify.page_text(page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only"))
    assert L.check_fields(fs, later).startswith("hours:"), L.check_fields(fs, later)
    swapped = verify.page_text(page("Happy Hour Mon-Fri 4-7pm: $5 ciders, $7 margaritas, at the bar only"))
    assert L.check_fields(fs, swapped).startswith("item:drafts"), L.check_fields(fs, swapped)
    moved = verify.page_text("<p>Welcome to the gin mill</p>" + FILL + "<p>Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 "
                             "margaritas, at the bar only</p>")
    assert L.check_fields(fs, moved) is None, "the same lines elsewhere on the page are still the offer"
    respelled = verify.page_text(page("Happy Hour Mon-Fri 4 - 7 pm: $5 drafts, $7 margaritas, at the bar only"))
    assert L.check_fields(fs, respelled) is None, "canon spelling of times"


def test_judge_deal_without_fields_is_the_matcher_as_before():
    later = page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only")
    text = verify.page_text(later)
    blocks = watch.normalise(later)
    d = dict(ROW, items=json.dumps(ROW["items"]), days=json.dumps(ROW["days"]))
    ok, how, why = refresh.judge_deal(d, QUOTE, later, text, verify._tight(text), "\n".join(blocks))
    assert ok, (how, why)
    ok2, _h, why2 = refresh.judge_deal(d, QUOTE, later, text, verify._tight(text), "\n".join(blocks),
                                       fields=L.locate(ROW, QUOTE, TEXT, TAGS))
    assert not ok2 and why2.startswith("field_changed:hours:"), why2


class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def run(site):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        return refresh.run(due_only=False)
    finally:
        lf.client = real


def test_the_morning_refresh_misses_a_v2_row_whose_hours_changed_and_confirms_an_old_row():
    con = fresh()
    did = write(con)
    old = W.write_local(con, dict(ROW, title="Happy hour drafts", deal_type="special", start_time="16:00",
                                  items=[{"name": "drafts", "price": 5}]), {"daypart": ["dinner"]}, EV, source="t")
    con.execute("DELETE FROM deal_field WHERE deal_id=?", (old,))      # a row extracted before evidence v2
    con.commit()
    out = run(Site({"/hh": page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only")}))
    r = {x[0]: dict(x) for x in con.execute("SELECT deal_id, verdict, how, reason FROM deal_refresh")}
    assert r[did]["verdict"] == "absent" and r[did]["reason"].startswith("field_changed:hours:"), (r, out["deals"])
    assert r[old]["verdict"] == "present", r
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "active", "one miss never retires"
    # the page goes back: present, and its v2 fields carry the read date
    out = run(Site({"/hh": page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas, at the bar only")}))
    r = dict(con.execute("SELECT verdict, checked_at FROM deal_refresh WHERE deal_id=?", (did,)).fetchone())
    assert r["verdict"] == "present", (r, out["deals"])
    assert {x[0] for x in con.execute("SELECT checked_at FROM deal_field WHERE deal_id=?", (did,))} == {r["checked_at"]}


def test_a_first_miss_field_change_asks_no_verdict_and_is_held_until_a_read_confirms_it():
    """(2026-11-27, hold on doubt) the review of #72's first-read verdict is gone: a first-miss field_changed row costs
    no call on that read, stays a first miss held from serving (atlas/doubt.py open_miss), and the hold clears by
    itself when the next read confirms it (nothing written to deal_override)."""
    from dealfinder.atlas import doubt
    real = refresh.ask_verdicts
    asked: list = []
    try:
        refresh.ask_verdicts = lambda venue, url, rows, text, kind, today: (
            asked.append([r["deal_id"] for r in rows]) or
            ({r["deal_id"]: {"verdict": "present", "quote": "", "note": "t", "new": None} for r in rows}, {"cost_usd": 0.0}))
        con = fresh()
        did = write(con)
        out = run(Site({"/hh": page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only")}))
        r = dict(con.execute("SELECT verdict, misses FROM deal_refresh WHERE deal_id=?", (did,)).fetchone())
        assert (r["verdict"], r["misses"]) == ("absent", 1), (r, out["deals"])
        assert asked == [] and out["calls"] == 0, (asked, out["calls"])
        assert doubt.doubts(con, [did]) == {did: "open_miss"}
        out = run(Site({"/hh": page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas, at the bar only")}))
        assert doubt.doubts(con, [did]) == {}, "a later read confirmed it: the hold clears by itself"
        assert con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0] == 0
    finally:
        refresh.ask_verdicts = real


def test_ingest_writes_v2_evidence_and_a_change_row_through_the_writer():
    con = fresh()
    site = Site({"/hh": page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas")})
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        raw = {"venue_name": "The Gin Mill", "address": "442 Amsterdam Ave", "venue_website": "https://bar.test/",
               "title": "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", "summary": "Happy hour.",
               "items": [{"name": "drafts", "price": 5, "regular_price": None},
                         {"name": "margaritas", "price": 7, "regular_price": None}],
               "deal_type": "happy_hour", "dayparts": ["happy_hour"], "categories": ["drinks"], "days": [0, 1, 2, 3, 4],
               "start_time": "16:00", "end_time": "19:00", "valid_from": None, "valid_to": None, "gates": [],
               "code": None, "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
               "evidence": [{"url": "https://bar.test/hh", "kind": "venue_site", "quote": QUOTE, "source_date": None}],
               "_from_page": True, "_venue_id": "node/1", "_extractor": discover.EXTRACTOR_ID}
        out = discover.ingest("cell:test:drinks", [raw], scope="venue", today="2026-11-23", centre=(LAT, LON),
                              expire=False, capture=False)
    finally:
        lf.client = real
    assert out["n_stored"] == 1, out
    did = out["deal_ids"][0]
    fs = {(r["field"], r["value"]): dict(r) for r in con.execute("SELECT * FROM deal_field WHERE deal_id=?", (did,))}
    assert fs[("hours", "Mo-Fr 16:00-19:00")]["exact"] == "4-7pm" and fs[("price", "5")]["how"] == "quote", fs
    assert all(f["extractor"].startswith(discover.EXTRACTOR_ID) for f in fs.values())
    assert discover.EXTRACTOR_ID.startswith("extract:") and discover.EXTRACTOR_ID.endswith(":" + discover.MODEL_EXTRACT)
    ch = con.execute("SELECT status, source, page_hash FROM deal_change WHERE old_deal_id=?", (did,)).fetchall()
    assert [tuple(c) for c in ch] == [("created", "cell:test:drinks", fs[("hours", "Mo-Fr 16:00-19:00")]["page_hash"])]
    assert L.snapshot_text(con, ch[0][2]).startswith("the gin mill")


def _ingest(con, text, *offers):
    site = Site({"/hh": page(text)})
    real = lf.client
    lf.client = lambda limits=None, **kw: lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    try:
        return discover.ingest("cell:test:drinks", [
            {"venue_name": "The Gin Mill", "address": "442 Amsterdam Ave", "venue_website": "https://bar.test/", "summary": "",
             "deal_type": "happy_hour", "dayparts": ["happy_hour"], "categories": ["drinks"], "valid_from": None, "valid_to": None,
             "gates": [], "code": None, "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
             "evidence": [{"url": "https://bar.test/hh", "kind": "venue_site", "quote": o["title"], "source_date": None}],
             "_from_page": True, "_venue_id": "node/1", "_extractor": discover.EXTRACTOR_ID, **o} for o in offers],
            scope="venue", today="2026-11-23", centre=(LAT, LON), expire=False, capture=False)
    finally:
        lf.client = real


def test_a_saving_without_a_price_and_a_priced_offer_are_one_row_at_one_schedule_and_two_at_two():
    """(2026-12-25) "Half off oysters Mon-Thu 3-6pm" was replaced by the bar's Mon-Fri happy hour: 167 merges since November."""
    oysters = {"title": "Half off oysters at oyster happy hour Mon-Thu 3-6pm", "items": [{"name": "oysters", "price": None}],
               "days": [0, 1, 2, 3], "start_time": "15:00", "end_time": "18:00"}
    drafts = {"title": "Happy hour Mon-Fri 3-6pm: $5 drafts", "items": [{"name": "drafts", "price": 5}],
              "days": [0, 1, 2, 3, 4], "start_time": "15:00", "end_time": "18:00"}
    text = f"{oysters['title']}. {drafts['title']}"

    def rows(*offers):
        con = fresh()
        _ingest(con, text, *offers)
        return sorted((r[0], json.loads(r[1])) for r in con.execute("SELECT title, days FROM deals WHERE status='active'"))
    for order in ((oysters, drafts), (drafts, oysters)):
        got = rows(*order)
        assert len(got) == 2 and "oysters" in got[0][0] and got[0][1] == [0, 1, 2, 3] and got[1][1] == [0, 1, 2, 3, 4], got
    got = rows(oysters, {**drafts, "days": [0, 1, 2, 3], "title": "Happy hour Mon-Thu 3-6pm: $5 drafts"})
    assert len(got) == 1 and "oysters" in got[0][0] and "$5 drafts" in got[0][0], got


# ---------------------------------------------------------------------------------------------- serving
def test_lineage_is_behind_fields_full_only_and_absent_for_older_rows():
    con = fresh()
    did = write(con)
    tiers.tier_deal(con, did, TEXT)
    con.commit()
    # the next Tuesday 5pm, in the window (the search takes one day back to 14 ahead: a fixed date falls out of it)
    now = datetime.now(timezone(timedelta(hours=-5)))
    tue = now + timedelta(days=(1 - now.weekday()) % 7 or 7)
    when = tue.strftime("%Y-%m-%dT17:00:00-05:00")
    lean = S.search(LAT, LON, when=when, radius_m=800, wait_s=0)
    full = S.search(LAT, LON, when=when, radius_m=800, wait_s=0, fields="full")
    assert "lineage" not in json.dumps(lean.get("debug") or {}) and "page_hash" not in json.dumps(lean), lean.get("debug")
    lin = (full.get("debug") or {}).get("lineage") or {}
    assert did in lin, (full.get("debug"), [d.get("id") for d in full.get("deals") or []])
    hrs = [f for f in lin[did] if f["field"] == "hours"][0]
    assert hrs["exact"] == "4-7pm" and hrs["url"] == EV[0]["url"] and hrs["read_at"] == EV[0]["checked_at"], hrs
    con.execute("DELETE FROM deal_field")
    con.commit()
    full2 = S.search(LAT, LON, when=when, radius_m=800, wait_s=0, fields="full")
    assert "lineage" not in (full2.get("debug") or {}), full2.get("debug")


def test_review61_a_locator_failure_never_costs_the_deal():
    """(review of #61) ingest writes a run in one transaction and rolls it back on an exception: a failure to locate
    or store the spans must leave the deal stored exactly as without v2, with no fields and the change row kept."""
    con = fresh()
    real = L.locate

    def boom(*a, **k):
        raise RuntimeError("locator bug")
    L.locate = boom
    try:
        n0 = W.LOCATE_ERRORS["n"]
        did = write(con)
    finally:
        L.locate = real
    assert W.LOCATE_ERRORS["n"] == n0 + 1, W.LOCATE_ERRORS
    d = con.execute("SELECT status, title, start_time FROM deals WHERE deal_id=?", (did,)).fetchone()
    assert tuple(d) == ("active", ROW["title"], "16:00"), tuple(d)
    assert con.execute("SELECT COUNT(*) FROM deal_field WHERE deal_id=?", (did,)).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 0, "the savepoint takes the snapshot back too"
    assert [r[0] for r in con.execute("SELECT status FROM deal_change WHERE old_deal_id=?", (did,))] == ["created"]


def test_review61_a_rejected_deal_is_not_recreated_through_the_writer():
    from dealfinder.atlas import overrides
    con = fresh()
    did = write(con)
    overrides.decide(con, did, "rejected", "not an offer (test)")
    did2 = write(con)                       # the same row read again from the same page
    assert did2 == did
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "rejected"
    st = [r[0] for r in con.execute("SELECT status FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,))]
    assert st == ["created"], st            # the re-read changed no term: no 'rewritten' row, nothing restored
    # ... and under another id (a reworded title) from the same page line: rejected too (overrides.on_upsert)
    did3 = write(con, dict(ROW, deal_type="special"))
    assert did3 != did, "a new id"
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did3,)).fetchone()[0] == "rejected"


def test_review61_the_field_check_has_an_off_switch_and_a_kept_row_is_relocated():
    con = fresh()
    did = write(con)
    fs = L.fields_for(con, [did])[did]
    moved = page("Happy Hour Mon-Fri from 4pm until 7pm: $5 drafts, $7 margaritas, at the bar only")   # reworded
    raw = moved
    text = verify.page_text(raw)
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone(), r_quote=QUOTE)
    ok_on = refresh.judge_deal(d, QUOTE, raw, text, verify._tight(text), "\n".join(watch.normalise(raw)), None, fs)
    refresh.FIELD_CHECK = False
    try:
        ok_off = refresh.judge_deal(d, QUOTE, raw, text, verify._tight(text), "\n".join(watch.normalise(raw)), None, fs)
        ok_old = refresh.judge_deal(d, QUOTE, raw, text, verify._tight(text), "\n".join(watch.normalise(raw)), None, None)
    finally:
        refresh.FIELD_CHECK = True
    assert ok_off == ok_old, (ok_off, ok_old)
    if ok_old[0]:
        assert not ok_on[0] and str(ok_on[2]).startswith("field_changed:"), ok_on
    # the verdict keeps it on the reworded page: its spans are located again there, so the next read checks the new text
    con.execute("INSERT OR REPLACE INTO deal_refresh (deal_id, url, verdict, misses) VALUES (?,?,?,?)",
                (did, EV[0]["url"], "expiring", 1))
    res = {"deals": {"confirmed": {}}}
    p = {"deal_id": did, "url": EV[0]["url"], "reason": "field_changed:hours:4-7pm", "page_hash": "h2", "at": "2026-11-24",
         "title": d["title"], "quote": QUOTE, "venue_id": "node/1", "row": d, "page_text": text}
    refresh.settle(con, [p], set(), res, None, {did: {"verdict": "present", "quote": "", "note": ""}}, None)
    con.commit()
    hrs = [f for f in L.fields_for(con, [did])[did] if f["field"] == "hours"][0]
    assert "4-7pm" not in (hrs["exact"] or "") and hrs["page_hash"] == L.snapshot_hash(text), hrs
    assert L.check_fields(L.fields_for(con, [did])[did], text) is None
    assert {r[0] for r in con.execute("SELECT extractor FROM deal_field WHERE deal_id=?", (did,))} == \
        {f"extract:abcd1234:haiku|locator:{L.LOCATOR_V}"}, "the row's own extractor is kept"


def test_schema_12_migrates_an_older_copy_in_place():
    import sqlite3
    p = TMP / "old.db"
    old = sqlite3.connect(p)
    old.executescript("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES ('schema_version','11');"
                      "CREATE TABLE deal_change (old_deal_id TEXT NOT NULL, at TEXT NOT NULL, new_deal_id TEXT, url TEXT, "
                      "source TEXT, status TEXT, reason TEXT, verdict_quote TEXT, verdict_note TEXT, old_terms TEXT, "
                      "new_terms TEXT, excerpt BLOB, PRIMARY KEY (old_deal_id, at));"
                      "INSERT INTO deal_change (old_deal_id, at, status) VALUES ('x', 't', 'replaced');")
    old.commit()
    old.close()
    store.DB = p
    con = store.connect()
    cols = {r[1] for r in con.execute("PRAGMA table_info(deal_change)")}
    assert {"page_hash", "extractor", "excerpt"} <= cols, cols
    assert con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == str(store.SCHEMA_VERSION) == "21"
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == 1
    assert {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= {"page_snapshot", "deal_field"}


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
