"""Offline tests for the 2026-11-26 sibling misses (docs/DECISIONS.md 2026-11-26 "Sibling misses: repeated offers
and other venue records").

That morning 5 of 26 judgeable retirements were wrong and the sibling check kept none of them:
  - 3 (Bodega 88 x2, Condado Tacos): the offer was still on the cited page, listed under its day after the same text
    under another day. watch.normalise kept a repeated block once, so the verdict saw the later day heading with
    nothing under it ("changed") and refresh.together found no day beside the quote. Now normalise(verdict=True)
    keeps a repeat that follows another line (ATLAS_VERDICT_REPEATS);
  - 2 (Patterson Park, Rosa Mexicano): the offer was on a page of the same site held under another venue record (a
    duplicate record of the same place; another branch of the chain). siblings.candidates now takes those pages too
    (ATLAS_SIBLINGS_OTHER_RECORDS), and the run keeps the text of every page it reads on those sites.

No network (httpx MockTransport through the production fetch), no LLM (the verdict is faked), own temporary DB.

    .venv/bin/python tests/atlas/test_sibling_misses.py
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
TMP = Path(tempfile.mkdtemp(prefix="atlas_sibmiss_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_PAGE_SET"] = "0"   # (2026-11-27) these tests exercise the old snippet + verdict gate (atlas/page_set.py is on by default)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, siblings, store, verify, watch  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket


async def _no_dns(host):
    return None


lf._net_key = _no_dns

LAT, LON = 29.7793, -95.4064                 # Houston Heights
_n = [0]
FILL = ("<p>Our kitchen is open late and our patio is dog friendly. We host trivia, watch parties and private events "
        "for up to eighty guests, with a dedicated host and a custom menu. Ask about weekday availability.</p>"
        "<p>Parking: free lot behind the building, street parking on Patterson and 22nd. Rideshare drop-off at the "
        "front door. We are a short walk from the Heights hike and bike trail.</p>")

# ---------------------------------------------------------------------------------------------- repeated blocks
BODEGA = ("<html><body><main><h2>specials</h2>"
          "<h4>thursday november 26th</h4><p>happy hour! $6.00 - beer | $6.00 - wine</p>"
          "<p>thursday night football platter of wings and a pint of beer $19.99</p>"
          "<p>bucket of sun cruiser for $34.00</p><p>08:00 pm - 12:00 am</p>"
          "<h4>friday november 27th</h4><p>happy hour! $6.00 - beer | $6.00 - wine</p><p>12:00 pm - 07:00 pm</p>"
          "<p>late night special. after 10pm buy one drink get second drink half price</p><p>10:00 pm - 01:00 am</p>"
          "<h4>saturday november 28th</h4><p>saturday football</p><p>bucket of sun cruiser for $34.00</p>"
          "<p>01:00 pm - 12:00 am</p>"
          "<h4>sunday november 29th</h4><p>sunday football</p><p>bucket of sun cruiser for $34.00</p>"
          "<p>01:00 pm - 12:00 am</p></main></body></html>")
BODEGA_QUOTE = "saturday football bucket of sun cruiser for $34.00 01:00 pm - 12:00 am"
BODEGA_DEAL = {"deal_id": "b1", "title": "Saturday football: bucket of Sun Cruiser $34", "days": "[5]",
               "start_time": "13:00", "end_time": "00:00", "items": json.dumps([{"name": "bucket of sun cruiser",
                                                                                 "price": 34.0}])}


def test_verdict_blocks_keep_an_offer_repeated_under_another_day():
    vb = refresh.verdict_blocks(BODEGA)
    assert vb.count("bucket of sun cruiser for $34.00") == 3, vb
    i = vb.index("saturday football")
    assert vb[i + 1] == "bucket of sun cruiser for $34.00", vb
    assert watch.normalise(BODEGA).count("bucket of sun cruiser for $34.00") == 1, "change detection untouched"
    watch.VERDICT_REPEATS = False
    try:
        assert refresh.verdict_blocks(BODEGA).count("bucket of sun cruiser for $34.00") == 1, "switch off: as before"
    finally:
        watch.VERDICT_REPEATS = True


def test_a_mobile_and_desktop_copy_of_one_menu_is_still_kept_once():
    menu = "".join(f"<p>{x}</p>" for x in ("tacos al pastor $4.50 each", "carnitas burrito with rice $12.00",
                                           "house margarita on the rocks $9.00", "chips and salsa verde $5.00"))
    vb = refresh.verdict_blocks(f"<html><body><div>{menu}</div><div>{menu}</div></body></html>")
    assert vb.count("carnitas burrito with rice $12.00") == 1, vb
    assert vb.count("house margarita on the rocks $9.00") == 1, vb
    assert vb.count("tacos al pastor $4.50 each") == 2, "only the copy's first block comes back"


def test_the_matcher_finds_the_saturday_offer_beside_its_day():
    text = verify.page_text(BODEGA)
    norm = "\n".join(watch.normalise(BODEGA))
    ok, how, why = refresh.judge_deal(BODEGA_DEAL, BODEGA_QUOTE, BODEGA, text, verify._tight(text), norm)
    assert ok and how in ("quote", "normalised", "canonical"), (ok, how, why)
    # (2026-12-15) refresh.EVERY_COPY's second look (every repeated block kept) finds it too: both off, as before
    watch.VERDICT_REPEATS, refresh.EVERY_COPY = False, False
    try:
        ok, how, why = refresh.judge_deal(BODEGA_DEAL, BODEGA_QUOTE, BODEGA, text, verify._tight(text), norm)
        assert not ok and why.startswith("not_together:days"), (ok, how, why)
    finally:
        watch.VERDICT_REPEATS, refresh.EVERY_COPY = True, True
    watch.VERDICT_REPEATS = False
    try:
        ok, how, why = refresh.judge_deal(BODEGA_DEAL, BODEGA_QUOTE, BODEGA, text, verify._tight(text), norm)
        assert ok, (ok, how, why)
    finally:
        watch.VERDICT_REPEATS = True


def test_the_verdict_text_shows_the_offer_under_its_day():
    vt, _kind = refresh.verdict_text([{"r_quote": BODEGA_QUOTE, "title": BODEGA_DEAL["title"]}], [], BODEGA, [])
    assert "saturday football\nbucket of sun cruiser for $34.00" in vt, vt


def test_an_offer_that_really_moved_to_another_day_still_misses():
    moved = BODEGA.replace("football</p><p>bucket of sun cruiser for $34.00</p>", "football</p>")     # Thursday only
    text = verify.page_text(moved)
    ok, how, why = refresh.judge_deal(BODEGA_DEAL, BODEGA_QUOTE, moved, text, verify._tight(text),
                                      "\n".join(watch.normalise(moved)))
    assert not ok, (ok, how, why)


# ---------------------------------------------------------------------------------------------- other venue records
class Site:
    def __init__(self, pages):
        self.pages, self.log = dict(pages), []

    def handler(self, req):
        self.log.append(req.url.path)
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        if body is None:
            return lf.httpx.Response(404)
        return lf.httpx.Response(200, html=body)


def with_site(site, fn):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        return fn()
    finally:
        lf.client = real


def fake_verdicts(venue, url, rows, text, kind, today):
    return {r["deal_id"]: {"verdict": "gone", "quote": "", "note": "test", "new": None} for r in rows}, {"cost_usd": 0.001}


refresh.ask_verdicts = fake_verdicts
discover._extract_rows = lambda snips, *a, **k: ([], {"cost_usd": 0.0})

QUOTE = "industry tuesday $7 fireball, $7 espolon, $8 jameson 2pm-11pm"


def page(body: str, addr: bool = True) -> str:
    a = "<p>2205 Patterson St, Houston, TX 77007</p>" if addr else ""
    return f"<html><body><main><h1>Patterson Park</h1>{body}{FILL}{FILL}{a}</main></body></html>"


def fresh_db(branch: bool = False):
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    rows = [("geo/1", "Patterson Park", LAT, LON, "https://park.test/", None),
            ("node/9", "Patterson Park", LAT + 0.0001, LON, "https://www.park.test/", None),     # the same place
            ("node/7", "Other Bar", LAT, LON, None, None)]                                       # same point, other name
    if branch:      # another branch of the business, 5 km away, on the same site
        rows.append(("node/5", "Patterson Park", LAT + 0.05, LON, "https://park.test/locations/galleria", None))
    for vid, name, lat, lon, web, brand in rows:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell, website, source) "
                    "VALUES (?, ?, ?, ?, 'bar', ?, ?, ?, ?, 'osm')",
                    (vid, name, name.lower(), brand, lat, lon, store.cell_of(lat, lon), web))
    con.commit()
    return con


def add_deal(con, did, url, quote, title, days=(1,)):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'geo/1', ?, ?, 'special', ?, "
                "'14:00', '23:00', 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01')",
                (did, title, json.dumps([{"name": "fireball", "price": 7.0}, {"name": "jameson", "price": 8.0}]),
                 json.dumps(list(days))))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'park.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, quote))
    con.commit()


def watch_page(con, url, owner):
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, next_due) VALUES (?, 'venue', ?, 'new', 200, "
                "'2026-01-01')", (url, owner))
    con.commit()


def two_mornings(con, site):
    with_site(site, lambda: refresh.run(due_only=False))
    then = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()
    return with_site(site, lambda: refresh.run(due_only=False))


def state(con, did):
    d = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0]
    return d, dict(con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone())


def test_candidates_take_the_same_sites_pages_of_a_duplicate_record_and_never_a_branchs():
    con = fresh_db(branch=True)
    watch_page(con, "https://park.test/", "geo/1")
    watch_page(con, "https://park.test/happy-hours-specials", "node/9")         # same place: taken
    watch_page(con, "https://park.test/event/industry-night", "node/5")         # branch, chain-wide path: taken
    watch_page(con, "https://park.test/locations/galleria", "node/5")           # branch's own page: never
    watch_page(con, "https://park.test/other-specials", "node/7")               # same point, other name: never
    watch_page(con, "https://elsewhere.test/specials", "node/9")                # another site: never
    got = [(c["url"], c.get("rel")) for c in siblings.candidates(con, "geo/1", "https://park.test/")]
    assert got == [("https://park.test/happy-hours-specials", "place")], "2026-11-27: the branch relation is deleted"
    assert not hasattr(siblings, "OTHER_BRANCHES") and not hasattr(siblings, "chain_wide")
    # (2026-11-27) another page the row already cites as evidence is a candidate of the venue's own
    got = [(c["url"], c.get("rel")) for c in siblings.candidates(con, "geo/1", "https://park.test/",
                                                                ["https://park.test/menu.pdf", "https://elsewhere.test/x"])]
    assert ("https://park.test/menu.pdf", "own") in got and not any("elsewhere" in u for u, _r in got), got
    siblings.OTHER_RECORDS = False
    try:
        assert siblings.candidates(con, "geo/1", "https://park.test/") == [], "switch off: the owner's pages only"
    finally:
        siblings.OTHER_RECORDS = True


def test_a_gone_offer_on_a_duplicate_records_specials_page_is_kept_and_cited_there():
    con = fresh_db()
    add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
    watch_page(con, "https://park.test/happy-hours-specials", "node/9")
    sp = page(f"<h2>weekly specials</h2><h3>tuesday</h3><p>{QUOTE}</p><h3>thursday</h3><p>trivia at 8pm</p>")
    site = Site({"/": page("<h2>events</h2><p>monday karaoke, thursday trivia</p>"), "/happy-hours-specials": sp})
    out = two_mornings(con, site)
    st, r = state(con, "p1")
    assert st == "active" and r["how"] == "sibling:quote", (st, r, out.get("siblings"))
    assert r["url"] == "https://park.test/happy-hours-specials", r
    assert out["siblings"]["pages_run"] >= 1 and out["siblings"]["pages_fetched"] == 0, out["siblings"]


def test_the_same_morning_without_other_records_retires_it():
    siblings.OTHER_RECORDS = False
    try:
        con = fresh_db()
        add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
        watch_page(con, "https://park.test/happy-hours-specials", "node/9")
        sp = page(f"<h2>weekly specials</h2><h3>tuesday</h3><p>{QUOTE}</p>")
        two_mornings(con, Site({"/": page("<p>monday karaoke, thursday trivia</p>"), "/happy-hours-specials": sp}))
        assert state(con, "p1")[0] == "expired"
    finally:
        siblings.OTHER_RECORDS = True


def test_a_branchs_location_page_never_keeps_an_offer():
    con = fresh_db(branch=True)
    add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
    watch_page(con, "https://park.test/locations/galleria", "node/5")
    gal = page(f"<h2>galleria</h2><h3>tuesday</h3><p>{QUOTE}</p>", addr=False)
    two_mornings(con, Site({"/": page("<p>monday karaoke, thursday trivia</p>", addr=False), "/locations/galleria": gal}))
    assert state(con, "p1")[0] == "expired"


def test_a_chain_wide_event_page_held_under_another_branch_never_keeps_the_offer():
    con = fresh_db(branch=True)
    add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
    watch_page(con, "https://park.test/event/industry-tuesday", "node/5")
    ev = page(f"<h2>at all our locations</h2><h3>tuesday</h3><p>{QUOTE}</p>", addr=False)
    two_mornings(con, Site({"/": page("<p>monday karaoke, thursday trivia</p>", addr=False),
                            "/event/industry-tuesday": ev}))
    assert state(con, "p1")[0] == "expired", "another branch's pages are never candidates (2026-11-27: deleted)"


def test_the_days_above_a_span_stop_at_the_nearest_day_heading():
    """(review of #72) an offer dropped from Saturday, still listed under Sunday right below Saturday's bare heading:
    not confirmed for Saturday (with ATLAS_VERDICT_REPEATS the Sunday copy comes back, and Saturday's heading sat in
    its 3-block window)."""
    deal = {"deal_id": "s1", "title": "Free shot with first drink, Saturdays", "days": "[5]", "items": "[]"}
    q = "sat november 21st free shot with first drink! 10am-04am"
    lines = ["fri november 27th", "free shot with first drink!", "11am-02am", "happy hour! $5 drafts", "04pm-07pm",
             "sat november 28th", "12pm-04am", "sun november 29th", "free shot with first drink!", "10am-04am"]
    blocks = [refresh.canon(x) for x in lines]
    assert refresh.together(deal, q, blocks) == "days"
    refresh.NEAREST_DAY = False
    try:
        assert refresh.together(deal, q, blocks) is None, "switch off: the 3-block window as before"
    finally:
        refresh.NEAREST_DAY = True
    kept = [refresh.canon(x) for x in lines[:6] + ["free shot with first drink!", "10am-04am"] + lines[7:]]
    assert refresh.together(deal, q, kept) is None, "listed under Saturday: confirmed"


def test_a_persistently_dead_cited_page_sends_its_rows_to_the_sibling_check_then_expiring_never_retired():
    """(review of #72) a cited page answering 404 on its 3rd read or later: found on the venue's other page -> kept
    and cited there; found nowhere -> `kept:dead_page` expiring (a lead, then unserved), still active."""
    for with_sibling in (True, False):
        con = fresh_db()
        add_deal(con, "p1", "https://park.test/old-specials", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checks, next_due) VALUES "
                    "('https://park.test/old-specials', 'venue', 'geo/1', 'failed', 404, 4, '2026-01-01')")
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict) VALUES ('p1', 'https://park.test/old-specials', "
                    "'present')")
        pages = {"/": page("<p>monday karaoke, thursday trivia</p>")}
        if with_sibling:
            watch_page(con, "https://park.test/happy-hours-specials", "geo/1")
            pages["/happy-hours-specials"] = page(f"<h3>tuesday</h3><p>{QUOTE}</p>")
        con.commit()
        out = with_site(Site(pages), lambda: refresh.run(due_only=False))
        st, r = state(con, "p1")
        assert st == "active", (with_sibling, st, r)
        if with_sibling:
            assert r["how"] == "sibling:quote" and r["url"].endswith("/happy-hours-specials"), r
        else:
            assert (r["verdict"], r["how"]) == ("expiring", "kept:dead_page"), r
        assert out["deals"]["dead_page"]["rows"] == 1, out["deals"]
    refresh.DEAD_PAGE = False
    try:
        con = fresh_db()
        add_deal(con, "p1", "https://park.test/old-specials", QUOTE, "Industry Tuesday")
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checks, next_due) VALUES "
                    "('https://park.test/old-specials', 'venue', 'geo/1', 'failed', 404, 4, '2026-01-01')")
        con.commit()
        with_site(Site({"/": page("<p>x</p>")}), lambda: refresh.run(due_only=False))
        assert state(con, "p1")[1]["how"] != "kept:dead_page", "switch off: unread as before"
    finally:
        refresh.DEAD_PAGE = True


def test_the_dedicated_page_rule_is_deleted():
    assert not hasattr(siblings, "DEDICATED") and not hasattr(siblings, "dedicated")


def test_held_text_takes_an_older_saved_text_of_a_page_read_unchanged_since():
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")     # past the 7-day window
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    u = "https://park.test/event/lunch"
    con.execute("INSERT INTO page_snapshot (hash, text, chars, norm, url, at) VALUES ('h1', ?, 30, 'page_text:1', ?, ?)",
                (zlib.compress(b"lunch combo $19.84 mon-fri until 4pm"), u, old))
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checked_at, changed_at) VALUES "
                "(?, 'venue', 'node/9', 'unchanged_hash', 200, ?, ?)", (u, now, None))
    con.commit()
    since = siblings.since_iso()
    got = siblings.held_text(con, u, since)
    assert got and got[1] == "snapshot_unchanged" and "19.84" in got[0], got
    con.execute("UPDATE page_watch SET changed_at=? WHERE url=?", (now, u))            # changed after the saved text
    assert siblings.held_text(con, u, since) is None
    con.execute("UPDATE page_watch SET changed_at=NULL, outcome='changed' WHERE url=?", (u,))
    assert siblings.held_text(con, u, since) is None
    siblings.HELD_UNCHANGED = False
    try:
        con.execute("UPDATE page_watch SET outcome='unchanged_hash' WHERE url=?", (u,))
        assert siblings.held_text(con, u, since) is None, "switch off: only a text saved within the window"
    finally:
        siblings.HELD_UNCHANGED = True


def test_held_text_takes_a_saved_text_up_to_seven_days_old_unless_the_page_changed_after_it():
    """(2026-11-27) a saved sibling text (site_page / snapshot, a PDF's stored text too) counts up to 7 days old,
    instead of 26 h, but never one older than the page's last recorded change."""
    con = fresh_db()
    now = datetime.now(timezone.utc)
    u = "https://park.test/specials.pdf"
    con.execute("INSERT INTO page_snapshot (hash, text, chars, norm, url, at) VALUES ('h2', ?, 30, 'page_text:1', ?, ?)",
                (zlib.compress(b"industry tuesday $7 fireball"), u, (now - timedelta(days=5)).isoformat(timespec="seconds")))
    con.commit()
    since = siblings.since_iso()
    assert siblings.HELD_FRESH_H == 24 * 7
    got = siblings.held_text(con, u, since)
    assert got and got[1] == "snapshot" and "fireball" in got[0], got
    assert siblings.held_text(con, u, siblings.since_iso(hours=26)) is None, "the old 26 h window would not hold it"
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checked_at, changed_at) VALUES "
                "(?, 'venue', 'geo/1', 'changed', 200, ?, ?)", (u, now.isoformat(timespec="seconds"),
                                                               (now - timedelta(days=2)).isoformat(timespec="seconds")))
    assert siblings.held_text(con, u, since) is None, "the page changed after the text was saved"


def test_loose_folds_plurals_and_time_spellings_but_never_prices():
    assert verify._tight(siblings.loose("Lunch combos every day till 5 PM: free chips & salsa")) == \
        verify._tight(siblings.loose("lunch combo every day til 5pm - free chip and salsa"))
    assert siblings.loose("$4 tacos") == "$4 taco" and siblings.loose("glass of wine") == "glass of wine"
    assert siblings.loose("$4.50 drinks") != siblings.loose("$5.50 drinks")


TACO_Q = "happy hour tacos, wings and margaritas till 7 pm: $3 tacos, $6 wings, $5 margaritas"
TACO_DEAL = {"deal_id": "e1", "title": "Happy hour till 7pm: $3 tacos, $6 wings, $5 margaritas", "days": None,
             "start_time": None, "end_time": "19:00",
             "items": json.dumps([{"name": "tacos", "price": 3.0}, {"name": "wings", "price": 6.0},
                                  {"name": "margaritas", "price": 5.0}])}


def test_an_own_page_keeps_an_offer_by_a_loose_or_facts_match_another_records_page_only_by_its_quote():
    pg = siblings.page_of(page("<h2>happy hour</h2><p>Happy Hour taco, wing and margarita until 7PM</p>"
                               "<p>$3 taco, $6 wing, $5 margarita</p>"))
    ok, how, _w = refresh.judge_deal(TACO_DEAL, TACO_Q, pg["raw"], pg["text"], pg["tight"], pg["norm"], pg["pblocks"])
    assert how not in siblings.SIBLING_HOW, ("plurals break the quote-level matchers", ok, how)
    assert siblings.find_on(TACO_DEAL, [TACO_Q], pg) is None, "another record's page keeps only by a quote-level match"
    got = siblings.find_on(TACO_DEAL, [TACO_Q], pg, own=True)
    assert got and got[0] == "loose", got
    menu = siblings.page_of(page("<h2>happy hour menu</h2><p>tacos $3</p><p>wings $6</p><p>margaritas $5</p>"
                                 "<p>served until 7pm</p>"))
    assert siblings.find_on(TACO_DEAL, [TACO_Q], menu, own=True) is None, "never by a facts match (parked)"


def test_extra_evidence_pages_are_never_fetched_and_the_fetch_plan_is_unchanged():
    """(2026-11-27) no new reads: the pages a row cites as evidence are matched only when their text is in hand, and
    the known pages planned for a read are the ones main planned."""
    con = fresh_db()
    for u in ("https://park.test/a-specials", "https://park.test/b-specials"):
        watch_page(con, u, "geo/1")
    planned = []
    ps = refresh.sibling_pages(con, "geo/1", "https://park.test/", {}, lambda u: planned.append(u) or True,
                               siblings.since_iso(), ["https://park.test/menu.pdf"])
    assert planned == ["https://park.test/a-specials", "https://park.test/b-specials"], planned
    assert all(src == "fetch" for _c, src, _t in ps) and len(ps) == 2, ps
    con.execute("INSERT INTO page_snapshot (hash, text, chars, norm, url, at) VALUES ('m1', ?, 9, 'page_text:1', ?, ?)",
                (zlib.compress(b"menu text"), "https://park.test/menu.pdf", datetime.now(timezone.utc).isoformat()))
    ps = refresh.sibling_pages(con, "geo/1", "https://park.test/", {}, lambda u: True, siblings.since_iso(),
                               ["https://park.test/menu.pdf"])
    assert [(c["url"], src) for c, src, _t in ps][-1] == ("https://park.test/menu.pdf", "snapshot"), ps


def test_a_changed_verdict_is_kept_only_by_its_own_cited_quote():
    """Beckett's on 2026-11-27: a "changed" 3-9pm row was matched on its drinks page by another quote the row once had
    for that page ("monday to friday: 4 pm - 8 pm"). For a changed verdict only the cited quote counts."""
    con = fresh_db()
    add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
    other_q = "industry night specials all week $7 fireball shots"
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('p1', 'https://park.test/drinks', 'park.test', 'venue_site', ?, 1, '2026-11-01')", (other_q,))
    con.commit()
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id='p1'").fetchone())
    pg = siblings.page_of(page(f"<h2>drinks</h2><p>{other_q}</p>"))
    pages = [({"url": "https://park.test/drinks", "rel": "own", "outcome": "new"}, "run", pg)]
    today = datetime.now(timezone.utc).date()
    assert refresh.sibling_decide(con, d, QUOTE, pages, [], today)["kind"] == "found", "gone: any quote it had there"
    assert refresh.sibling_decide(con, d, QUOTE, pages, [], today, verdict="changed") is None


def test_a_changed_verdict_goes_to_the_sibling_check_before_any_replacement():
    """(2026-11-27) Mavericks, Las Fuentes, Millie's: a "changed" verdict on a page that dropped or re-laid-out the offer
    while the venue's own other page still states it as stored. The row is kept and cited there; no replacement is
    built. A changed offer stated nowhere else is retired as before."""
    real = refresh.ask_verdicts
    new = {"title": "Industry Monday: $7 Fireball", "items": [{"name": "fireball", "price": 7}], "days": [0],
           "start_time": "14:00", "end_time": "23:00", "deal_type": "special", "quote": "industry monday $7 fireball",
           "when_quote": None}
    refresh.ask_verdicts = lambda venue, url, rows, text, kind, today: (
        {r["deal_id"]: {"verdict": "changed", "quote": "", "note": "t", "new": new} for r in rows}, {"cost_usd": 0.001})
    try:
        for with_sibling in (True, False):
            con = fresh_db()
            add_deal(con, "p1", "https://park.test/", QUOTE, "Industry Tuesday: $7 Fireball, $7 Espolon, $8 Jameson")
            pages = {"/": page("<h2>specials</h2><p>industry monday $7 fireball 2pm-11pm</p>")}
            if with_sibling:
                watch_page(con, "https://park.test/happy-hours-specials", "geo/1")
                pages["/happy-hours-specials"] = page(f"<h2>weekly specials</h2><h3>tuesday</h3><p>{QUOTE}</p>")
            out = two_mornings(con, Site(pages))
            st, r = state(con, "p1")
            reps = con.execute("SELECT COUNT(*) FROM deal_change WHERE old_deal_id='p1' AND status IN "
                               "('replaced', 'updated', 'invalid', 'dated_slot', 'split')").fetchone()[0]
            if with_sibling:
                assert st == "active" and r["how"] == "sibling:quote", (st, r, out.get("siblings"))
                assert reps == 0, "kept on its sibling: no replacement built"
            else:
                assert st == "expired", (st, r)
    finally:
        refresh.ask_verdicts = real


if __name__ == "__main__":
    n = 0
    for k, f in list(globals().items()):
        if k.startswith("test_") and callable(f):
            f()
            n += 1
            print("ok", k)
    print(f"{n} passed")
