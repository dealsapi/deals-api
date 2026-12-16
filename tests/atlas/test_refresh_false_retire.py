#!/usr/bin/env python3
"""Refresh false retirements and holds; happy-hour prices from linked menu PDFs (2026-12-15; docs/DECISIONS.md
"Refresh false retirements and holds; happy-hour prices from linked menu PDFs").

1. together's second look keeps every repeated block: bar Ella's page prints its happy hour twice under the same day
   line; the copy with the row's prices lost its day line and the row was held on one read.
2. A dead cited page needs two reads in a row that answer 404 / 410 (Dunedin: one 404 on read 14 held it).
3. A dead page's offer, moved to another page of the site in new words, gets that page asked for a re-read.
4. A row left out of ONE page-set read is the adjudicator's to decide (reason pageset_absent); a serve verdict made
   after the absence lifts the hold.
5. `jobs menu-pdf-fill`: the PDF links a page offers, the row's window as an anchor, a plan with a fake fetch and a
   fake reader, --apply (a held row filled; a retired row restored) and --undo.

Offline (a socket guard), invented venues, temp DBs; the model is never called.

    .venv/bin/python tests/atlas/test_refresh_false_retire.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_falseret_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_TOGETHER_EVERY_COPY", "ATLAS_DEAD_TWICE", "ATLAS_DEAD_MOVED_REREAD",
          "ATLAS_ADJ_PAGESET_ABSENT", "ATLAS_ADJUDICATE", "ATLAS_MENU_PDF_FILL", "ATLAS_HOLD_UNPRICED"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import adjudicate, doubt, menu_pdf, refresh, store, unpriced_fill as uf, verify, watch  # noqa: E402

_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Tin Gull', 'tin gull', 'bar', 32.79, -117.25, ?, 'https://tingull.test/', "
                "'1 Garnet Ave', 'osm')", (store.cell_of(32.79, -117.25),))
    con.commit()
    return con


def add_deal(con, did, title, items, days, st, en, quote, url, status="active"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'happy_hour', ?, ?, "
                "?, 'confirmed', ?, '2026-11-01', '2026-12-10', '2026-12-10')",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]),
                 json.dumps(days) if days is not None else None, st, en, status))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'tingull.test', 'venue_site', ?, 1, '2026-12-10')", (did, url, quote))


# ---------------------------------------------------------------------------------------------- 1. every copy
FILL = ("<p>Our kitchen serves coastal small plates and a raw bar. Walk-ins welcome; groups of eight or more please "
        "call ahead.</p><p>The patio is dog friendly and heated through winter.</p>")
TWO = ("<html><body><main><h1>Our menu</h1><h3>Happy Hour</h3><p>be happy</p><p>4-6 Mon - Thurs || 4 - 7pm Friday</p>"
       "<p>$4.50 Drinks</p><p>House wines</p><p>$5.50 Drinks</p><p>Pacifico, Corona</p>" + FILL +
       "<h2>Drinks</h2><p>Margarita | 12</p><p>Negroni | 13</p><p>Old Fashioned | 13</p>"
       "<h3>Happy Hour</h3><p>be happy</p><p>4-6 Mon - Thurs || 4 - 7pm Friday</p>"
       "<p>$4 Drinks</p><p>Bud Light Michelob Ultra</p><p>$5 Drinks</p><p>Wells Modelo Coors Light</p>"
       "<p>$6 Drinks</p><p>Espresso tini</p>" + FILL + "</main></body></html>")


def test_every_copy():
    deal = {"title": "Happy hour: $4 Bud Light & Michelob Ultra, $5 wells & Modelo, $6 drafts", "days": "[0,1,2,3]",
            "start_time": "16:00", "end_time": "18:00",
            "items": json.dumps([{"name": "bud light", "price": 4}, {"name": "wells", "price": 5}])}
    q = "be happy 4-6 mon - thurs || 4 - 7pm friday $4 drinks bud light michelob ultra $5 drinks wells modelo"
    text = verify.page_text(TWO)
    norm = "\n".join(watch.normalise(TWO))
    vb = refresh.page_blocks(TWO)
    assert refresh.together(deal, q, vb) == "days", refresh.together(deal, q, vb)     # the day line was kept once
    ok, how, why = refresh.judge_deal(deal, q, TWO, text, verify._tight(text), norm, vb, None)
    assert ok and how, (ok, how, why)
    refresh.EVERY_COPY = False
    try:
        ok, _h, why = refresh.judge_deal(deal, q, TWO, text, verify._tight(text), norm, vb, None)
        assert not ok and why.startswith("not_together:days"), why
    finally:
        refresh.EVERY_COPY = True
    # change detection keeps one copy of a repeated block, as before
    assert watch.normalise(TWO).count("4-6 mon - thurs || 4 - 7pm friday") == 1
    assert watch.normalise(TWO, verdict=True, every_copy=True).count("4-6 mon - thurs || 4 - 7pm friday") == 2


# ---------------------------------------------------------------------------------------------- 2. dead twice
def test_dead_twice():
    assert not refresh.dead_read("failed", 404, {"checks": 13, "status": 200})        # one 404 after 13 good reads
    assert refresh.dead_read("failed", 404, {"checks": 13, "status": 404})            # the second in a row
    assert refresh.dead_read("failed", 410, {"checks": 5, "status": 404})
    assert not refresh.dead_read("failed", 404, {"checks": 1, "status": 404})         # DEAD_READS still applies
    assert not refresh.dead_read("failed", 500, {"checks": 9, "status": 500})
    refresh.DEAD_TWICE = False
    try:
        assert refresh.dead_read("failed", 404, {"checks": 13, "status": 200})        # the old rule
    finally:
        refresh.DEAD_TWICE = True


# ---------------------------------------------------------------------------------------------- 3. moved offer
def test_moved_reread():
    from dealfinder.atlas import page_store
    con = fresh()
    page_store.keep(con, "https://tingull.test/", "<html><body><main><h2>Weekly specials</h2><p>Happy hour every day "
                    "from 3pm-6pm: sliders from $10, $7 draft beers, $10 sangrias.</p>" + FILL + "</main></body></html>",
                    "refresh_sibling", "node/1", force=True)
    page_store.keep(con, "https://tingull.test/contact", "<html><body><main><p>Call us at 555-0100 or write to the "
                    "office. Reservations for groups of eight or more.</p>" + FILL + "</main></body></html>",
                    "refresh_sibling", "node/1", force=True)
    con.commit()
    got = refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour",
                                     "Daily 3-6pm happy hour: $8 sliders", store.now_iso())
    assert got == ["https://tingull.test/"], got
    r = con.execute("SELECT asked_by FROM page_reread WHERE url='https://tingull.test/'").fetchone()
    assert r and r[0] == "dead_page_moved"
    w = con.execute("SELECT owner, scope, outcome FROM page_watch WHERE url='https://tingull.test/'").fetchone()
    assert tuple(w) == ("node/1", "venue", "linked"), tuple(w)
    # asked once: the same page is not asked again (nor its tries reset) within MOVED_REASK_D days
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour",
                                      "Daily 3-6pm happy hour: $8 sliders", store.now_iso()) == []
    # a title naming no kind of offer asks nothing; another venue's watched page is never asked
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/x", "Cheeseburger", store.now_iso()) == []
    con.execute("UPDATE page_watch SET owner='node/9' WHERE url='https://tingull.test/'")
    con.execute("DELETE FROM page_reread")
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour", "happy hour",
                                      store.now_iso()) == []


def test_moved_reread_never_another_venues_page():
    """(review of #268) an unwatched page read for ANOTHER venue record is never enrolled for this one, and a site
    several venue records share is never searched (anthonys.com/.../bell-street-diner/ for Anthony's Fish Bar)."""
    from dealfinder.atlas import page_store
    con = fresh()
    body = ("<html><body><main><h2>Happy hour</h2><p>Every day 3-6pm: $6 drafts, $9 cocktails.</p>" + FILL +
            "</main></body></html>")
    page_store.keep(con, "https://tingull.test/other-diner/", body, "sweep", "node/9", force=True)
    con.commit()
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour", "happy hour",
                                      store.now_iso()) == []
    assert not con.execute("SELECT 1 FROM page_watch WHERE url='https://tingull.test/other-diner/'").fetchone()
    # this venue's own page on a shared site: still nothing (the site is a group's)
    page_store.keep(con, "https://tingull.test/", body, "sweep", "node/1", force=True)
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/9', 'Tin Gull Diner', 'tin gull diner', 'restaurant', 32.70, -117.15, ?, "
                "'https://tingull.test/other-diner/', '9 Bay St', 'osm')", (store.cell_of(32.70, -117.15),))
    con.commit()
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour", "happy hour",
                                      store.now_iso()) == []
    con.execute("DELETE FROM venues WHERE venue_id='node/9'")
    assert refresh.moved_offer_reread(con, "node/1", "https://tingull.test/menus/happy-hour", "happy hour",
                                      store.now_iso()) == ["https://tingull.test/"]


def test_dead_page_gate_asks_only_on_the_first_dead_mark():
    """(review of #268) the morning re-marks a dead page's row every day; the moved-offer re-read is asked only when
    the row first becomes kept:dead_page."""
    from dealfinder.atlas import page_store
    con = fresh()
    dead = "https://tingull.test/menus/happy-hour"
    add_deal(con, "d9", "Daily 3-6pm happy hour: $8 sliders", [("sliders", 8)], None, "15:00", "18:00",
             "everyday 3pm - 6pm", dead)
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how) VALUES ('d9', ?, 'present', 'quote')", (dead,))
    page_store.keep(con, "https://tingull.test/", "<html><body><main><p>Happy hour every day 3-6pm: sliders from $10."
                    "</p>" + FILL + "</main></body></html>", "sweep", "node/1", force=True)
    con.commit()
    calls = []
    keep, refresh.moved_offer_reread = refresh.moved_offer_reread, lambda *a, **k: calls.append(a) or []
    sib, refresh.SIBLINGS = refresh.SIBLINGS, False
    try:
        row = {"deal_id": "d9", "venue_id": "node/1", "title": "Daily 3-6pm happy hour: $8 sliders"}
        for _ in range(3):
            res = {"deals": {}}
            refresh.dead_page_gate(con, [({"url": dead, "owner": "node/1"}, row, "dead_page:404")], {}, res, None,
                                   None, None, None, {})
        assert len(calls) == 1, calls
        assert con.execute("SELECT how FROM deal_refresh WHERE deal_id='d9'").fetchone()[0] == "kept:dead_page"
    finally:
        refresh.moved_offer_reread, refresh.SIBLINGS = keep, sib


# ---------------------------------------------------------------------------------------------- 4. adjudicator
def test_pageset_absent_eligible():
    con = fresh()
    url = "https://tingull.test/specials"
    add_deal(con, "d1", "Happy hour: $5 drafts, Mon-Fri 3-6pm", [("drafts", 5)], [0, 1, 2, 3, 4], "15:00", "18:00",
             "happy hour mon-fri 3-6pm $5 drafts", url)
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at, checked_at) "
                "VALUES ('d1', ?, 'absent', 'pageset:absent', 1, '2026-12-15T02:00:00+00:00', "
                "'2026-12-15T02:00:00+00:00', '2026-12-15T02:00:00+00:00')", (url,))
    con.commit()
    now = "2026-12-15T12:00:00+00:00"
    assert doubt.doubts(con, ["d1"], now) == {"d1": "open_miss"}
    assert adjudicate.eligible_now(con, ["d1"], now)["d1"][0] == "pageset_absent"
    os.environ["ATLAS_ADJ_PAGESET_ABSENT"] = "0"
    try:
        assert adjudicate.eligible_now(con, ["d1"], now) == {}
    finally:
        os.environ.pop("ATLAS_ADJ_PAGESET_ABSENT")
    # a serve verdict made before the absence lifts nothing; one made after it lifts the hold
    con.execute("INSERT INTO adjudication (deal_id, reason, verdict, at) VALUES ('d1', 'pageset_absent', 'serve', "
                "'2026-12-14T00:00:00+00:00')")
    assert doubt.doubts(con, ["d1"], now) == {"d1": "open_miss"}
    con.execute("UPDATE adjudication SET at='2026-12-15T05:00:00+00:00'")
    assert doubt.doubts(con, ["d1"], now) == {}
    # a second absence (held as still on page) is the #88 path's; a plain first miss of the quote matcher is not
    con.execute("UPDATE deal_refresh SET how=NULL")
    assert doubt.doubts(con, ["d1"], now) == {"d1": "open_miss"}
    assert adjudicate.eligible_now(con, ["d1"], now) == {}


# ---------------------------------------------------------------------------------------------- 5. menu PDFs
HOME = ("<html><body><main><h2>Happy hour 4pm to 6pm daily</h2><p><a href='/s/Tin_Menu.pdf'>Menu</a> "
        "<a href='https://static.spotapps.co/website_images/ab/happy_hour_5.pdf'>Happy hour menu</a> "
        "<a href='https://other.test/menu.pdf'>Partner</a> <a href='/s/careers.pdf'>Jobs</a></p>" + FILL +
        "</main></body></html>")
PDF = ("SANDWICHES & BURGERS   CLASSIC BURGER $16\nLINDA'S BURGER $21\n\nEVERYDAY 4PM - 6PM\nFOOD\n"
       "THE HAPPY MEAL $12\nPlain cheeseburger & a small fry.\nCHICKEN STRIPS\nQUESADILLA\n" + "menu text " * 30)


def test_pdf_links_and_window():
    links = menu_pdf.pdf_links(HOME, "https://tingull.test/")
    assert "https://static.spotapps.co/website_images/ab/happy_hour_5.pdf" in links, links    # SpotHopper's host
    assert links[0].endswith("happy_hour_5.pdf"), links                                       # the happy hour first
    assert "https://tingull.test/s/Tin_Menu.pdf" in links
    assert not any("other.test" in u or "careers" in u for u in links), links
    rx = menu_pdf.window_rx({"start_time": "16:00", "end_time": "18:00"})
    assert rx.search("everyday 4pm - 6pm") and rx.search("4-6pm") and rx.search("4:00 pm to 6:00 pm")
    assert not rx.search("14-16") and menu_pdf.window_rx({"start_time": None, "end_time": "18:00"}) is None
    row = {"title": "Happy hour 4pm-6pm daily", "deal_type": "happy_hour", "items": "[]", "price": None,
           "start_time": "16:00", "end_time": "18:00", "days": None}
    got = menu_pdf.candidates(row, ["happy hour 4pm to 6pm daily"], [("https://tingull.test/s/Tin_Menu.pdf", PDF)])
    assert [u for u, _t in got] == ["https://tingull.test/s/Tin_Menu.pdf"], got


def _fake_fetch(pages):
    def fetch(items):
        out = {}
        for it in items:
            u = it["url"]
            if u in pages:
                body = pages[u]
                text = ("<html><body><pre>" + body + "</pre></body></html>") if u.endswith(".pdf") else body
                out[u] = {"status": 200, "text": text, "final_url": u, "content_type": "text/html; from=pdf"}
            else:
                out[u] = {"status": 404, "text": "", "error": "HTTP 404", "final_url": u}
        return out
    return fetch


def _fake_reader(venue, url, text, today=None):
    if "happy meal" not in text.lower():
        return [], {}
    return [{"kind": "happy_hour", "label": "Happy hour food", "items": [{"name": "The Happy Meal", "price": 12}],
             "windows": [{"days": None, "start": "16:00", "end": "18:00"}],
             "quotes": ["EVERYDAY 4PM - 6PM", "THE HAPPY MEAL $12"], "gates": []}], {}


def test_menu_pdf_plan_apply_undo():
    con = fresh()
    home = "https://tingull.test/"
    add_deal(con, "h1", "Happy hour 4pm-6pm daily", [], None, "16:00", "18:00", "happy hour 4pm to 6pm daily", home)
    add_deal(con, "r1", "Happy hour 4pm-6pm daily", [], None, "16:00", "18:00", "happy hour 4pm to 6pm daily", home,
             status="expired")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, reason) VALUES "
                "('r1', ?, 'expired', 'pageset:absent', 2, 'absent on two page-set reads')", (home,))
    con.execute("INSERT INTO refresh_retirement (deal_id, retired_at, url, rule, reason, verdict) VALUES "
                "('r1', '2026-11-29T19:00:00+00:00', ?, 'pageset', 'pageset:absent', 'gone')", (home,))
    con.execute("INSERT INTO deal_change (old_deal_id, at, new_deal_id, url, source, status, reason) VALUES "
                "('r1', '2026-11-29T19:00:00+00:00', 'r1', ?, 'refresh', 'expired', 'absent on two page-set reads')",
                (home,))
    from dealfinder.atlas import holds, still_on_page as sop
    holds.put(con, sop.UNPRICED_KEY, "h1", json.dumps({"at": "2026-12-01"}), ignore=True)
    con.commit()
    tg = menu_pdf.targets(con, "2026-11-01", ["h1", "r1"])
    assert tg == {"h1": "held", "r1": "retired"}, tg
    uf.read_page, keep_reader = _fake_reader, uf.read_page
    try:
        fetch = _fake_fetch({home: HOME, "https://tingull.test/s/Tin_Menu.pdf": PDF})
        p = menu_pdf.plan(con, "2026-11-01", ["h1", "r1"], fetch=fetch, workers=1)
        assert p["fill"] == 2 and p["candidates"] == 2, {k: v for k, v in p.items() if k != "rows"}
        # a retired row whose page no longer states its happy hour is not restored
        gone = _fake_fetch({home: HOME.replace("Happy hour 4pm to 6pm daily", "Welcome"),
                            "https://tingull.test/s/Tin_Menu.pdf": PDF})
        p2 = menu_pdf.plan(con, "2026-11-01", ["r1"], fetch=gone, workers=1)
        assert p2["retired_quote_gone"] == 1 and p2["fill"] == 0
    finally:
        uf.read_page = keep_reader
    log = str(TMP / "mpdf.jsonl")
    done = menu_pdf.apply(con, p, log)
    assert done == {"filled": 1, "restored": 1}, done
    for did in ("h1", "r1"):
        r = con.execute("SELECT status, price, items FROM deals WHERE deal_id=?", (did,)).fetchone()
        assert r["status"] == "active" and r["price"] == 12 and "Happy Meal" in r["items"], dict(r)
        assert con.execute("SELECT 1 FROM evidence WHERE deal_id=? AND url LIKE '%Tin_Menu.pdf'", (did,)).fetchone()
    assert holds.get(con, sop.UNPRICED_KEY, "h1") is None
    rr = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='r1'").fetchone()
    assert tuple(rr) == ("present", menu_pdf.RESTORED_HOW)
    assert con.execute("SELECT restored_by FROM refresh_retirement WHERE deal_id='r1'").fetchone()[0] == menu_pdf.SOURCE
    assert doubt.doubts(con, ["h1", "r1"]) == {}
    # (review of #268) both rows are checked against the PDF from now on, and the PDF is watched for the venue
    pdf = "https://tingull.test/s/Tin_Menu.pdf"
    for did in ("h1", "r1"):
        assert con.execute("SELECT url FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[0] == pdf
    assert tuple(con.execute("SELECT owner, outcome FROM page_watch WHERE url=?", (pdf,)).fetchone()) == \
        ("node/1", "linked")
    # (review of #268) the refresh reads that PDF with the menu-PDF cap (25 MB; Linda's is 11.3 MB), others keep 10 MB
    assert menu_pdf.menu_pdf_urls(con) == {pdf}
    keep_urls = verify.MENU_PDF_URLS
    try:
        verify.MENU_PDF_URLS = menu_pdf.menu_pdf_urls(con)
        assert verify.pdf_cap(pdf) == verify.MENU_PDF_MAX_BYTES == 25_000_000
        assert verify.pdf_cap("https://tingull.test/s/other.pdf") == verify.PDF_MAX_BYTES == 10_000_000
        assert verify.pdf_cap("https://tingull.test/s/x", pdf) == verify.MENU_PDF_MAX_BYTES     # a redirect hop to it
    finally:
        verify.MENU_PDF_URLS = keep_urls
    import inspect
    assert "verify.MENU_PDF_URLS = _menu_pdf.menu_pdf_urls(con)" in inspect.getsource(refresh.run)
    u = menu_pdf.undo(con, log)
    assert u == {"undone": 2}, u
    assert menu_pdf.menu_pdf_urls(con) == set()
    r = con.execute("SELECT status, price FROM deals WHERE deal_id='r1'").fetchone()
    assert r["status"] == "expired" and r["price"] is None
    assert con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='r1'").fetchone()[0] == "expired"
    assert con.execute("SELECT restored_at FROM refresh_retirement WHERE deal_id='r1'").fetchone()[0] is None
    assert con.execute("SELECT price FROM deals WHERE deal_id='h1'").fetchone()[0] is None
    assert holds.get(con, sop.UNPRICED_KEY, "h1") is not None
    assert not con.execute("SELECT 1 FROM evidence WHERE url LIKE '%Tin_Menu.pdf'").fetchone()
    assert not con.execute("SELECT 1 FROM deal_refresh WHERE deal_id='h1'").fetchone()
    assert con.execute("SELECT url FROM deal_refresh WHERE deal_id='r1'").fetchone()[0] == home
    assert not con.execute("SELECT 1 FROM page_watch WHERE url=?", (pdf,)).fetchone()


def test_menu_pdf_skips_a_shared_site():
    """(review of #268) a site several venue records share is a group's: its PDFs are never read for one of them."""
    con = fresh()
    home = "https://tingull.test/"
    add_deal(con, "h1", "Happy hour 4pm-6pm daily", [], None, "16:00", "18:00", "happy hour 4pm to 6pm daily", home)
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/2', 'Tin Gull East', 'tin gull east', 'bar', 32.70, -117.15, ?, 'https://tingull.test/east/', "
                "'9 Bay St', 'osm')", (store.cell_of(32.70, -117.15),))
    from dealfinder.atlas import holds, still_on_page as sop
    holds.put(con, sop.UNPRICED_KEY, "h1", json.dumps({"at": "2026-12-01"}), ignore=True)
    con.commit()
    asked = []

    def fetch(items):
        asked.extend(it["url"] for it in items)
        return {}
    p = menu_pdf.plan(con, None, ["h1"], fetch=fetch, workers=1)
    assert p["fill"] == 0 and p.get("skipped_shared_or_offsite") == 1 and asked == [], (p, asked)


def test_menu_pdf_max_s_stops_fetching_cleanly():
    con = fresh()
    home = "https://tingull.test/"
    add_deal(con, "h1", "Happy hour 4pm-6pm daily", [], None, "16:00", "18:00", "happy hour 4pm to 6pm daily", home)
    from dealfinder.atlas import holds, still_on_page as sop
    holds.put(con, sop.UNPRICED_KEY, "h1", json.dumps({"at": "2026-12-01"}), ignore=True)
    con.commit()
    asked = []

    def fetch(items):
        asked.extend(it["url"] for it in items)
        return {}
    p = menu_pdf.plan(con, None, ["h1"], fetch=fetch, workers=1, max_s=1e-9)
    assert asked == [] and p["stopped"] == "max_s" and p["not_fetched"] >= 1 and p["fill"] == 0, p
    p = menu_pdf.plan(con, None, ["h1"], fetch=fetch, workers=1, max_s=600)
    assert asked == [home] and "stopped" not in p, p


def test_adjudicate_reads_at_most_new_limit_pageset_absent_rows():
    con = fresh()
    url = "https://tingull.test/specials"
    for i in range(3):
        did = f"pa{i}"
        add_deal(con, did, f"Happy hour: ${5 + i} drafts, Mon-Fri 3-6pm", [("drafts", 5 + i)], [0, 1, 2, 3, 4],
                 "15:00", "18:00", f"happy hour mon-fri 3-6pm ${5 + i} drafts", url)
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, checked_at) VALUES "
                    "(?, ?, 'absent', 'pageset:absent', 1, '2026-12-15T02:00:00+00:00', '2026-12-15T02:00:00+00:00')",
                    (did, url))
    con.commit()
    os.environ["ATLAS_ADJUDICATE_NEW_LIMIT"] = "1"
    try:
        res = adjudicate.run(con, asker_a=lambda *a: ({}, {}), asker_b=lambda *a: ({}, {}), workers=1,
                             servable_only=False)
    finally:
        os.environ.pop("ATLAS_ADJUDICATE_NEW_LIMIT")
    assert res["targets"] == 1 and res["pageset_absent_deferred"] == 2, {k: v for k, v in res.items() if k != "rows"}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all ok")
