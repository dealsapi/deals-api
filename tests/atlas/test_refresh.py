"""Offline tests for the morning refresh (dealfinder/atlas/refresh.py, `jobs refresh`, `jobs refresh-status`).

No network: pages are served by an httpx MockTransport through the production fetch (`watch.fetch` -> `verify._get`),
so robots.txt, conditional requests and refusals take the real path. No LLM: extraction is replaced by a counter.
Each test runs on its own temporary atlas DB; data/atlas.db is never touched.

    .venv/bin/python tests/atlas/test_refresh.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_refresh_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_PAGE_SET"] = "0"   # (2026-11-27) these tests exercise the old snippet + verdict gate (atlas/page_set.py is on by default)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, store, watch  # noqa: E402

# (review of #57) area labels (discover._area_label -> venues._nominatim) never reach the public Nominatim from a test:
# these tests made a real reverse-geocode request before (caught by a socket guard on 2026-11-23)
from dealfinder.atlas import venues as _venues  # noqa: E402


def _no_nominatim(*a, **k):
    raise OSError("no network in tests")


_venues._nominatim = _no_nominatim

_n = [0]
QUOTE = "happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")


def page(offer="Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", extra=""):
    return (f"<html><body><main><h1>The Gin Mill</h1><h2>Specials</h2><p>{offer}</p>{extra}{FILL}"
            f"<p>442 Amsterdam Ave, New York, NY 10024</p></main></body></html>")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()                                       # one test's refusal must not rest the next test's host
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', 40.7845, -73.9775, ?, 'https://bar.test/', 'osm')",
                (store.cell_of(40.7845, -73.9775),))
    con.commit()
    return con


def add_deal(con, did="d1", url="https://bar.test/hh", quote=QUOTE, title="Happy hour Mon-Fri 4-7pm: $5 drafts"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'happy_hour', "
                "'[0,1,2,3,4]', '16:00', '19:00', 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01')",
                (did, title, json.dumps([{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}])))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'bar.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, quote))
    con.commit()


class Site:
    """A fake venue site: pages by path, optional ETag, a log of requests."""

    def __init__(self, pages, etag=False):
        self.pages, self.etag, self.log = dict(pages), etag, []

    def handler(self, req):
        self.log.append((req.url.path, req.headers.get("if-none-match"), req.headers.get("user-agent")))
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        if body is None:
            return lf.httpx.Response(404)
        if body == 403:
            return lf.httpx.Response(403)
        tag = '"' + watch.page_hash(watch.normalise(body)) + '"'
        if self.etag and req.headers.get("if-none-match") == tag:
            return lf.httpx.Response(304, headers={"etag": tag})
        return lf.httpx.Response(200, html=body, headers={"etag": tag} if self.etag else {})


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


def no_llm(calls):
    def fake(snips, label, now, key, second_read=None):
        calls.append(snips[0]["text"])
        return [], {"cost_usd": 0.01}
    return fake


VERDICT_CALLS: list = []
VERDICT = {"answer": None}          # what the fake re-read verdict answers for every deal (None: the call fails)


def fake_verdicts(venue, url, rows, text, kind, today):
    """No LLM in these tests: the gate's verdict call (refresh.ask_verdicts) answers VERDICT['answer']."""
    VERDICT_CALLS.append({"url": url, "ids": [r["deal_id"] for r in rows], "text": text, "kind": kind})
    a = VERDICT["answer"]
    if a is None:
        return None, {"cost_usd": 0.001, "error": "test: no verdict"}
    return {r["deal_id"]: {"verdict": a, "quote": "", "note": f"test says {a}", "new": VERDICT.get("new")}
            for r in rows}, {"cost_usd": 0.001}


refresh.ask_verdicts = fake_verdicts


def run(site, **kw):
    kw.setdefault("due_only", False)
    return with_site(site, lambda: refresh.run(**kw))


def deal_row(con, did="d1"):
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    r = con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    return d, dict(r) if r else None


def age_misses(con, hours):
    """Move recorded misses `hours` into the past (a later morning)."""
    then = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()


# ---------------------------------------------------------------------------------------------- links
def test_link_enrols_the_cited_page_and_reports_deals_without_one():
    con = fresh_db()
    add_deal(con, "d1", "https://bar.test/hh")
    add_deal(con, "d2", "https://bar.test/menu")
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status) VALUES ('d3', 'venue', 'node/1', "
                "'agent only', 'reported', 'active')")
    # the screen called /menu 'no_offers': a stored deal rests on it, so it is enrolled anyway
    watch.save(con, "https://bar.test/menu", "venue", "node/1", "screened_none",
               {"checked_at": store.now_iso(), "status": 200, "error": "no_offers"}, None)
    con.commit()
    out = refresh.link(con)
    assert out["linked"] == 2 and out["no_link"] == 1 and out["no_link_ids"] == ["d3"], out
    assert out["enrolled_new"] == 1 and out["enrolled_from_screen"] == 1 and out["coverage_before"] == 0, out
    assert {r[0] for r in con.execute("SELECT outcome FROM page_watch")} == {"linked"}
    assert refresh.link(con)["coverage_before"] == 2, "idempotent; the second pass finds both pages enrolled"


def test_a_refused_screen_verdict_blocks_the_link():
    con = fresh_db()
    add_deal(con, "d1", "https://bar.test/hh")
    add_deal(con, "d2", "https://walled.test/")
    watch.save(con, "https://walled.test/", "venue", "node/1", "screened_none",
               {"checked_at": store.now_iso(), "status": 0, "error": "refused"}, None)
    con.commit()
    out = refresh.link(con)
    assert out["blocked"] == {"refused": 1} and out["linked"] == 1, out
    kept = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND deal_id NOT IN "
                                      "(SELECT deal_id FROM deal_refresh WHERE blocked IS NULL)")]
    assert kept == ["d2"], kept       # not read by the refresh (no scheduled job reads it since `jobs upkeep` went)


# ---------------------------------------------------------------------------------------------- deals on a page
def test_quote_on_page_confirms_with_the_read_date_and_no_llm():
    con = fresh_db()
    add_deal(con)
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        out = run(Site({"/hh": page()}))
    finally:
        discover._extract_rows = real
    d, r = deal_row(con)
    assert out["deals"]["confirmed"] == {"quote": 1}, out["deals"]
    assert r["verdict"] == "present" and r["how"] == "quote" and d["last_checked"] > "2026-11-02", (d, r)
    assert d["last_confirmed"] == d["last_checked"] and calls == [] and out["calls"] == 0
    t = con.execute("SELECT tier, page_checked FROM deal_tier WHERE deal_id='d1'").fetchone()
    assert t and t[1] == d["last_checked"], t        # re-tiered on the text just read


def test_one_miss_never_expires_a_second_miss_on_a_later_run_does():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Brunch Sat-Sun 11am-3pm: bottomless mimosas $30")})
    out1 = run(site, extract=False)
    d, r = deal_row(con)
    assert out1["deals"]["absent_first"] == 1 and d["status"] == "active", (out1["deals"], d)
    assert r["verdict"] == "absent" and r["misses"] == 1 and "quote_gone" in r["reason"], r
    out2 = run(site, extract=False)                     # same morning: inside the gap, not the later read
    d, r = deal_row(con)
    assert d["status"] == "active" and out2["deals"]["absent_again"] == 1 and r["misses"] == 1, (d, r)
    age_misses(con, refresh.MISS_GAP_H + 1)
    # (review of PR #46) the second miss alone retires nothing: the page still states an offer, so its re-read decides,
    # and with extraction off the deal waits for the next run's gate
    out3 = run(site, extract=False)
    d, r = deal_row(con)
    assert d["status"] == "active" and r["verdict"] == "expiring" and out3["deals"]["expired"] == 0, (d, r)
    assert out3["deals"].get("expiry_waiting") == 1 and out3["triggers"].get("second_miss_reread") == 1, out3
    # (2026-11-23 "Retirement fails safe") the re-read ran and did not store the deal again, but its verdict call
    # failed: nothing is retired, the deal stays expiring
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    VERDICT["answer"], VERDICT_CALLS[:] = None, []
    try:
        out4 = run(site)
        d, r = deal_row(con)
        assert d["status"] == "active" and r["verdict"] == "expiring" and out4["deals"]["expired"] == 0, (d, r)
        assert out4["deals"]["expiring_kept"] == {"no_verdict": 1} and len(VERDICT_CALLS) == 1, out4["deals"]
        # an "unclear" verdict keeps it too
        VERDICT["answer"] = "unclear"
        out5 = run(site)
        d, r = deal_row(con)
        assert d["status"] == "active" and r["verdict"] == "expiring" and r["how"] == "kept:unclear", r
        # ... and on the same page version it is not asked again (no call, still expiring)
        n = len(VERDICT_CALLS)
        run(site)
        assert len(VERDICT_CALLS) == n and deal_row(con)[1]["verdict"] == "expiring"
        # the page changes and the verdict says gone: retired, with its evidence
        site.pages["/hh"] = page(offer="Brunch Sat-Sun 11am-3pm: bottomless mimosas $32")
        VERDICT["answer"] = "gone"
        out6 = run(site)
    finally:
        discover._extract_rows = real
        VERDICT["answer"] = None
    d, r = deal_row(con)
    assert d["status"] == "expired" and r["verdict"] == "expired" and out6["deals"]["expired"] == 1, (d, r)
    assert "brunch" in calls[0], calls      # the page's uncovered offer blocks went to the re-read
    assert "mimosas $32" in VERDICT_CALLS[-1]["text"] and VERDICT_CALLS[-1]["kind"] == "whole page", VERDICT_CALLS[-1]
    rej = con.execute("SELECT v FROM meta WHERE k='rej:d1'").fetchone()[0]
    assert rej.startswith("refresh_absent:absent on two reads") and "quote_gone" in rej and "verdict gone" in rej, rej
    ev = con.execute("SELECT * FROM refresh_retirement WHERE deal_id='d1'").fetchone()
    import zlib
    assert ev["verdict"] == "gone" and ev["rule"] == "quote_gone" and "mimosas $32" in zlib.decompress(ev["excerpt"]).decode()
    assert json.loads(ev["prior"])["verdict"] == "expiring", ev["prior"]


def test_a_reworded_offer_the_reread_stores_again_is_kept():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Happy hour every weekday from four to seven: drafts five bucks, margs seven")})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    real_x, real_i = discover._extract_rows, discover.ingest
    seen = []
    discover._extract_rows = lambda snips, *a, **k: ([{"title": "Happy hour"}], {"cost_usd": 0.002})

    def ingest(key, rows, **kw):
        seen.append(lf.CACHE.get("https://bar.test/hh") is not None)
        return {"n_stored": 1, "deal_ids": ["d1"]}          # ingest mapped the reworded row to the stored slot
    discover.ingest = ingest
    try:
        out = run(site)
    finally:
        discover._extract_rows, discover.ingest = real_x, real_i
    d, r = deal_row(con)
    assert d["status"] == "active" and r["verdict"] == "present" and r["how"] == "llm" and r["misses"] == 0, (d, r)
    assert out["deals"]["confirmed"].get("llm") == 1 and out["deals"]["expired"] == 0, out["deals"]
    assert seen == [True], "ingest confirms on the text this run read (no second request)"


def test_review54_an_offer_the_reread_stores_again_from_a_past_listing_is_retired_only_on_gone():
    # (review of #54) on the first live morning's pages the extraction re-read stored 4 offers again from a 2022 and a
    # 2024 event calendar and two customer reviews, and each was confirmed. The verdict now sees the deals stored
    # again too, as stored after the re-read; "gone" retires them, any other answer keeps the re-read's confirmation
    for answer, status in (("gone", "expired"), ("changed", "active"), ("less_detail", "active"), (None, "active")):
        con = fresh_db()
        add_deal(con)
        site = Site({"/hh": page(offer="Sunday, March 27, 2022: happy hour every weekday from four to seven, drafts five")})
        run(site, extract=False)
        age_misses(con, refresh.MISS_GAP_H + 1)
        real_x, real_i = discover._extract_rows, discover.ingest
        discover._extract_rows = lambda snips, *a, **k: ([{"title": "Happy hour"}], {"cost_usd": 0.002})
        discover.ingest = lambda key, rows, **kw: {"n_stored": 1, "deal_ids": ["d1"]}
        VERDICT["answer"], VERDICT_CALLS[:] = answer, []
        try:
            out = run(site)
        finally:
            discover._extract_rows, discover.ingest = real_x, real_i
            VERDICT["answer"] = None
        d, r = deal_row(con)
        assert d["status"] == status and len(VERDICT_CALLS) == 1 and VERDICT_CALLS[0]["ids"] == ["d1"], (answer, d, r)
        if status == "active":
            assert r["verdict"] == "present" and r["how"] == "llm", (answer, r)
        else:
            assert out["deals"]["expired"] == 1 and "verdict gone" in r["reason"], (answer, r)


def test_a_page_with_no_offer_left_is_retired_only_on_a_verdict():
    # (2026-11-23 "Retirement fails safe") the first live morning retired 80 deals "with no offer left on the page"
    # without a call; Encanto's and Surf Rider's offers were still there. No extraction runs (no offer block), but the
    # verdict is asked on the page text, and without one nothing is retired
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Welcome to our neighbourhood bar on the Upper West Side, since 1993.")})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    VERDICT_CALLS[:] = []
    try:
        VERDICT["answer"] = None
        run(site)
        d, r = deal_row(con)
        assert d["status"] == "active" and r["verdict"] == "expiring" and calls == [], (d, r, calls)
        assert len(VERDICT_CALLS) == 1 and "since 1993" in VERDICT_CALLS[0]["text"], VERDICT_CALLS
        VERDICT["answer"] = "gone"
        run(site)
    finally:
        discover._extract_rows = real
        VERDICT["answer"] = None
    d, r = deal_row(con)
    assert d["status"] == "expired" and calls == [] and "verdict gone" in r["reason"], (d, r, calls)


def test_review54_a_changed_offer_the_reread_did_not_store_is_sent_to_extraction_again():
    # (review of #54) "changed" retires the stored terms; when this run's re-read stored no row in their place, the
    # offer at its new terms must not be lost: the page is marked for extraction and the next run sends its offer
    # blocks again (the new "$6 drafts" line)
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Happy Hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas")})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    VERDICT_CALLS[:] = []
    try:
        VERDICT["answer"] = "changed"
        out = run(site)
        d, r = deal_row(con)
        assert d["status"] == "expired" and out["deals"].get("changed_unreplaced") == 1, (d, out["deals"])
        assert con.execute("SELECT needs_extract FROM page_watch WHERE url='https://bar.test/hh'").fetchone()[0] == 1
        n = len(calls)
        run(site)
        assert len(calls) == n + 1 and "$6 drafts" in calls[-1], calls
    finally:
        discover._extract_rows = real
        VERDICT["answer"] = None


NEW_TERMS = {"title": "Happy hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas",
             "items": [{"name": "drafts", "price": 6}, {"name": "margaritas", "price": 8}], "days": [0, 1, 2, 3, 4],
             "start_time": "16:00", "end_time": "19:00", "deal_type": "happy_hour",
             "quote": "happy hour mon-fri 4-7pm: $6 drafts, $8 margaritas", "when_quote": None}


def _changed_run(new, offer="Happy Hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas"):
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer=offer)})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    real = discover._extract_rows
    discover._extract_rows = no_llm([])
    VERDICT_CALLS[:] = []
    try:
        VERDICT.update(answer="changed", new=new)
        out = run(site)
    finally:
        discover._extract_rows = real
        VERDICT.update(answer=None, new=None)
    return con, out


def test_old_path_a_changed_verdict_retires_the_row_and_reextracts_the_page():
    # (2026-11-27, page-set re-extraction) the verdict no longer carries new terms (refresh.replace_changed is gone):
    # on the old path (ATLAS_PAGE_SET=0) a "changed" row is retired with its evidence and its page marked for
    # extraction, so the next run sends the new terms to the snippet extraction
    con, out = _changed_run(NEW_TERMS)
    d, r = deal_row(con)
    assert d["status"] == "expired", (d, r)
    assert con.execute("SELECT verdict FROM refresh_retirement WHERE deal_id='d1'").fetchone()[0] == "changed"
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url='https://bar.test/hh'").fetchone()[0] == 1
    assert out["deals"].get("changed_unreplaced") == 1, out["deals"]
    assert not con.execute("SELECT COUNT(*) FROM deal_change WHERE status IN ('updated','invalid','split')").fetchone()[0]


def test_together_a_price_elsewhere_on_the_page_no_longer_confirms_a_changed_offer():
    # (2026-11-23, op55) the review of #54's held-out set: the matcher confirmed 13 of 29 removed or changed offers.
    # A menu printing "$19" under every sandwich kept "friedman's club ... $19" confirmed after it went to $22; one
    # "$10" for another drink kept "friday $10 paradiso spritz"; a weekday the quote names that the page no longer says
    q = "friedmans club turkey, avocado, blt, pepperjack, red onion, cranberry aioli $ 19"
    deal = {"title": "$19 Friedman's club", "items": json.dumps([{"name": "friedman's club", "price": 19}])}

    def judge(html, d=deal, quote=q):
        text = refresh.verify.page_text(html)
        blocks = watch.normalise(html)
        return refresh.judge_deal(d, quote, html, text, refresh.verify._tight(text), "\n".join(blocks))
    menu = lambda club: ("<html><body><h2>sandwiches</h2><p>pastrami</p><p>hand cut pastrami, mustard</p><p>$ 19</p>"  # noqa: E731
                         "<p>friedmans club</p><p>turkey, avocado, blt, pepperjack, red onion, cranberry aioli</p>"
                         f"<p>{club}</p><p>tuna melt</p><p>albacore, swiss, rye</p><p>$ 19</p></body></html>")
    ok, how, why = judge(menu("$ 19"))
    assert ok, (how, why)
    ok, how, why = judge(menu("$ 22"))
    assert not ok and why.startswith("not_together:price:$19"), (ok, how, why)
    refresh.MATCH_LEVEL = 0
    try:
        assert judge(menu("$ 22"))[0], "the rule before: the $19 printed for the pastrami confirmed it"
    finally:
        refresh.MATCH_LEVEL = 2
    spritz = {"title": "Friday: $10 paradiso spritz", "items": json.dumps([{"name": "paradiso spritz", "price": 10}])}
    qs = "friday in paradise $10 paradiso spritz during happy hour & after midnight!"
    page_ = lambda day: ("<html><body><h2>specials</h2>" + f"<p>{day} in paradise</p><p>$10 paradiso spritz during "  # noqa: E731
                         "happy hour &amp; after midnight!</p><p>pinky up: paradiso beer and a shot $15</p></body></html>")
    assert judge(page_("friday"), spritz, qs)[0]
    ok, how, why = judge(page_("saturday"), spritz, qs)
    assert not ok and "not_together:days" in why, (ok, how, why)


def test_a_kept_deal_on_an_unchanged_page_is_asked_again_after_a_fortnight():
    # (2026-11-23, op55) a deal kept on "less detail" was never asked again while its page did not change, and went
    # unserved after 7 days for good. Now its verdict is asked again once it is HELD_REREAD_H old
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Happy hour is back! Ask your server for this season's specials.")})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    real = discover._extract_rows
    discover._extract_rows = no_llm([])
    try:
        VERDICT.update(answer="less_detail", new=None)
        VERDICT_CALLS[:] = []
        run(site)
        _, r = deal_row(con)
        assert r["verdict"] == "expiring" and r["how"] == "kept:less_detail" and r["verdict_at"], r
        run(site)
        assert len(VERDICT_CALLS) == 1, "same page version, fresh verdict: not asked again"
        old = (datetime.now(timezone.utc) - timedelta(hours=refresh.HELD_REREAD_H + 1)).isoformat(timespec="seconds")
        con.execute("UPDATE deal_refresh SET verdict_at=?", (old,))
        con.commit()
        VERDICT.update(answer="present")
        out = run(site)
        assert len(VERDICT_CALLS) == 2 and out["deals"].get("kept_reasked") == 1, (VERDICT_CALLS, out["deals"])
        _, r = deal_row(con)
        assert r["verdict"] == "present" and r["how"] == "llm_verdict" and r["page_hash"], r
        # a verdict of present carries the deal on that page version: the next read asks nothing
        run(site)
        assert len(VERDICT_CALLS) == 2, VERDICT_CALLS
        _, r = deal_row(con)
        # (2026-12-10, CARRY_MATCH) its quote is not on the page, so it is carried as a model read's confirmation
        assert r["verdict"] == "present" and r["how"] == refresh.CARRIED_VERDICT, r
        run(site)
        assert len(VERDICT_CALLS) == 2 and deal_row(con)[1]["how"] == refresh.CARRIED_VERDICT
    finally:
        discover._extract_rows = real
        VERDICT.update(answer=None, new=None)


def test_an_expiring_deal_is_a_lead_then_unserved():
    from dealfinder.atlas import tiers
    con = fresh_db()
    add_deal(con)
    tiers.write(con, "d1", "confirmed", [], {}, "https://bar.test/hh", store.now_iso())
    now = datetime.now(timezone.utc)
    # (2026-11-27) an expiring row with no verdict kept yet is held from serving (atlas/doubt.py open_miss); one the
    # upcoming-days widget rule kept (kept:rotating) is still a lead, then unserved
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, misses, first_miss_at) VALUES ('d1', 'https://bar.test/hh', "
                "'expiring', 1, ?)", ((now - timedelta(days=2)).isoformat(timespec="seconds"),))
    con.commit()
    t = tiers.load(con, ["d1"])["d1"]
    assert t["tier"] == "unserved" and t.get("hold") == "open_miss", t
    con.execute("UPDATE deal_refresh SET how='kept:rotating'")
    t = tiers.load(con, ["d1"])["d1"]
    assert t["tier"] == "stated" and "refresh_expiring" in t["reasons"], t
    con.execute("UPDATE deal_refresh SET first_miss_at=?",
                ((now - timedelta(days=refresh.EXPIRING_UNSERVE_DAYS + 1)).isoformat(timespec="seconds"),))
    t = tiers.load(con, ["d1"])["d1"]
    assert t["tier"] == "unserved" and "refresh_unconfirmed" in t["reasons"], t
    con.execute("UPDATE deal_refresh SET verdict='present'")
    assert tiers.load(con, ["d1"])["d1"]["tier"] == "confirmed"


def test_a_respelled_quote_is_still_present():
    con = fresh_db()
    add_deal(con, quote="happy hour mon-fri til 7pm: $5 drafts")
    out = run(Site({"/hh": page(offer="Happy Hour Monday - Friday until 7 PM &mdash; $5.00 drafts")}), extract=False)
    _, r = deal_row(con)
    assert r["verdict"] == "present" and r["how"] in ("canonical", "normalised", "quote"), (r, out["deals"])
    assert refresh.canon("Tues & Thurs 4:00 p.m. thru 6pm, 2-for-1 wings") == "tue and thu 4pm through 6pm, 2for1 wings"


def test_a_per_person_price_without_its_sign_is_still_the_price():
    # (review of PR #46, blind read) Boqueria's brunch feast: the page writes "29/person", the quote "$29/person"
    q = "BRUNCH FEAST (family style) – $29/person, Pick 2 tapas + 3 brunch dishes for the table"
    text = ("brunch sat-sun 11 am-4 pm brunch feast (family style) 29/person pick 2 tapas + 3 brunch dishes for the "
            "table; churros clásicos for dessert")
    ok, how, _ = refresh.judge_deal({"title": "brunch"}, q, f"<p>{text}</p>", text, refresh.verify._tight(text), text)
    assert ok and how == "quote", (ok, how)
    ok, _, why = refresh.judge_deal({"title": "brunch"}, q, f"<p>{text}</p>", text.replace("29/person", "32/person"),
                                    refresh.verify._tight(text.replace("29/person", "32/person")), text.replace("29/", "32/"))
    assert not ok and why.startswith("price_changed:$29"), why


def test_a_menu_price_row_is_found_by_its_item_and_price():
    # (review of PR #46, blind read) Davelle's "$7 cold brew": the quote's line was re-laid-out, the item and price stay
    text = "espresso 4 americano 5 macchiato 6 cortado 6 cappuccino 7 flat white 7 cold brew 7 latte available hot or iced"
    d = {"title": "$7 Cold brew", "items": json.dumps([{"name": "cold brew", "price": 7.0}]), "days": None}
    tj = lambda d, t: refresh.judge_deal(d, "cold brew 7 geisha pour over 12", "<p>x</p>", t, refresh.verify._tight(t), t)
    assert tj(d, text)[:2] == (True, "items")
    assert not tj(d, text.replace("cold brew 7", "cold brew 8"))[0]
    assert not tj({**d, "days": "[0]", "start_time": "15:00"}, text)[0], "never for a timed offer"


def test_a_quote_inside_a_past_dated_listing_is_not_confirmed():
    from datetime import date
    today = date(2026, 11, 20)
    stale = ("mar 25 to mar 26 fuzzy fri, mar 25, 2022 10:00 pm view event → mar 22 6:00 pm dyke beer happy hour! "
             "tuesday, march 22, 2022 6:00 pm 11:00 pm google calendar ics view event → mar 19 numbers sat, mar 19, 2022")
    assert refresh.past_dated("dyke beer happy hour! tuesday", stale, today) == "2022-03-25"
    # a current listing that also carries an old date in its copy, a vintage, a copyright line: not past
    live = ("sanctuary date: tuesday november 24 time: 8:00 pm - 2:00 am every tuesday, may 27, 2025 8pm - close free "
            "cover happy hour specials all night")
    assert refresh.past_dated("happy hour specials all night", live, today) is None
    assert refresh.past_dated("happy hour weekdays 4-6 pm", "happy hour weekdays 4-6 pm soave 7 nardello, 2024 "
                              "rosato 7 © 2023 by burger corner", today) is None
    assert refresh.past_dated("happy hour weekdays 4-6 pm", "happy hour weekdays 4-6 pm through dec 31, 2026", today) is None
    con = fresh_db()
    add_deal(con, quote="happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas")
    out = run(Site({"/hh": page(offer="Past events: Tuesday, March 22, 2022 &mdash; Happy Hour Mon-Fri 4-7pm: $5 drafts, "
                                      "$7 margaritas (March 22, 2022)")}), extract=False)
    _, r = deal_row(con)
    assert r["verdict"] == "absent" and r["reason"].startswith("past_dated:2022-03-22"), (r, out["deals"])


def test_a_body_cut_by_our_deadline_is_never_a_miss():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Brunch Sat-Sun 11am-3pm: bottomless mimosas $30")})
    real = watch.fetch

    def cut_fetch(items, **kw):
        out = real(items, **kw)
        for v in out.values():
            v["cut"] = True
        return out
    watch.fetch = cut_fetch
    try:
        for _ in range(2):
            out = run(site, extract=False)
            age_misses(con, 48)
    finally:
        watch.fetch = real
    d, r = deal_row(con)
    assert out["deals"]["unread"] == 1 and out["deals"]["absent_first"] == 0 and d["status"] == "active", out["deals"]


def test_pages_are_fetched_fetch_slice_at_a_time_and_committed_slice_at_a_time():
    """(2026-12-21) one watch.fetch for FETCH_SLICE pages, a commit per WRITE_SLICE; a run with a wall fetches SLICE; the same
    store either way."""
    real, size = watch.fetch, (refresh.SLICE, refresh.FETCH_SLICE, refresh.WRITE_SLICE)
    sizes, seen = [], []

    def spy(items, **kw):
        sizes.append(len(items))
        return real(items, **kw)
    real_page = refresh._page

    def page_spy(con, t, *a, **k):
        seen.append(con.in_transaction)
        return real_page(con, t, *a, **k)
    refresh.SLICE, refresh.FETCH_SLICE, refresh.WRITE_SLICE, watch.fetch, refresh._page = 2, 5, 2, spy, page_spy
    try:
        stores = []
        for kw in ({}, {"max_run_s": 3600.0}):
            con = fresh_db()
            for i in range(7):
                add_deal(con, f"d{i}", f"https://bar.test/p{i}")
            sizes.clear()
            seen.clear()
            out = run(Site({f"/p{i}": page() for i in range(7)}), extract=False, identity_cap=0, **kw)
            assert out["pages"] == 7 and out["deals"]["confirmed"] == {"quote": 7}, out["deals"]
            assert sizes == ([5, 2] if not kw else [2, 2, 2, 1]), sizes
            assert [i for i, t in enumerate(seen) if not t] == ([0, 2, 4, 5] if not kw else [0, 2, 4, 6]), seen
            stores.append([tuple(r) for r in con.execute("SELECT url, outcome, page_hash FROM page_watch ORDER BY url")])
        assert stores[0] == stores[1] and len(stores[0]) == 7
    finally:
        (refresh.SLICE, refresh.FETCH_SLICE, refresh.WRITE_SLICE), watch.fetch, refresh._page = size, real, real_page


def test_a_miss_then_the_offer_back_resets_the_record():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Brunch Sat-Sun 11am-3pm: bottomless mimosas $30")})
    run(site, extract=False)
    site.pages["/hh"] = page()
    age_misses(con, refresh.MISS_GAP_H + 1)
    run(site, extract=False)
    d, r = deal_row(con)
    assert d["status"] == "active" and r["verdict"] == "present" and r["misses"] == 0, r


def test_a_changed_quoted_price_is_a_miss_not_a_confirmation():
    con = fresh_db()
    add_deal(con)
    out = run(Site({"/hh": page(offer="Happy Hour Mon-Fri 4-7pm: $6 drafts, $7 margaritas")}), extract=False)
    _, r = deal_row(con)
    assert out["deals"]["absent_first"] == 1 and r["reason"].startswith("price_changed:$5"), r


def test_thin_failed_and_refused_reads_never_count_as_a_miss():
    con = fresh_db()
    add_deal(con, "d1", "https://bar.test/hh")
    add_deal(con, "d2", "https://bar.test/gone")
    add_deal(con, "d3", "https://bar.test/shell")
    toast = ("<html><body><main><p>drink menus</p><p>" + "order online pickup delivery sign in " * 6 +
             "</p><p>powered by toast</p></main></body></html>")
    site = Site({"/hh": 403, "/shell": toast})
    for _ in range(2):
        out = run(site, extract=False)
        age_misses(con, 48)
    assert out["deals"]["unread"] == 3 and out["deals"]["absent_first"] == 0, out["deals"]
    assert {r[0] for r in con.execute("SELECT status FROM deals")} == {"active"}


def test_304_carries_a_deal_found_on_that_page_version_and_saves_validators():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()}, etag=True)
    run(site)
    pw = watch._row(con, "https://bar.test/hh")
    assert pw["etag"], "the ETag of a 200 is saved"
    site.log.clear()
    out = run(site)
    assert site.log[-1][1] == pw["etag"], site.log      # conditional request with the stored validator
    assert out["not_modified"] == 1 and out["deals"]["confirmed"] == {"carried": 1}, out
    assert all(x[2] == lf.UA for x in site.log)


def test_a_row_served_on_a_verdict_is_redated_only_by_an_unchanged_read_of_the_page_it_was_made_on():
    """(2026-12-31) A row held as still on the page and served by the machine readers' verdict takes the date of an
    unchanged read (200 or 304) and its page is read daily; its hold stays. With no verdict, or one from before the page
    changed or on another page, nothing moves; nor on a changed page. What is served is the same before and after."""
    from dealfinder.atlas import page_set, tiers
    url, old, t0, t1, t2 = ("https://bar.test/hh", "2026-11-01", "2026-11-02T00:00:00+00:00",
                            "2026-11-03T00:00:00+00:00", "2026-11-04T00:00:00+00:00")
    os.environ["ATLAS_PAGE_SET"] = "1"
    try:
        for name, etag, verdict, changed_page, dated in (
                ("unchanged", False, (url, t2), False, True), ("304", True, (url, t2), False, True),
                ("no verdict", False, None, False, False), ("older version", False, (url, t0), False, False),
                ("another page", False, ("https://bar.test/menu", t2), False, False),
                ("changed page", False, (url, t2), True, False)):
            con = fresh_db()
            add_deal(con)
            site = Site({"/hh": page()}, etag=etag)
            run(site, extract=False)
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, first_miss_at=?", (page_set.STILL_ON_PAGE_HOW, t0))
            con.execute("UPDATE page_watch SET changed_at=?, interval_h=100", (t1,))
            con.execute("UPDATE deals SET last_checked=?, last_confirmed=?", (old, old))
            if verdict:
                con.execute("INSERT INTO adjudication (deal_id, verdict, url, at) VALUES ('d1', 'serve', ?, ?)", verdict)
            con.commit()
            before = tiers.load(con, ["d1"])["d1"]["tier"]
            if changed_page:
                site.pages["/hh"] = page(extra="<p>New: $9 burgers every Monday</p>")
            out = run(site, extract=False)
            d, r = deal_row(con)
            assert (d["last_checked"] > old, d["last_confirmed"] > old) == (dated, dated), (name, d, out["outcomes"])
            assert out["not_modified"] == (name == "304"), (name, out)
            assert r["verdict"] == "absent" and r["how"] == page_set.STILL_ON_PAGE_HOW, (name, r)
            assert tiers.load(con, ["d1"])["d1"]["tier"] == before, name
            if not changed_page:
                assert (watch._row(con, url)["interval_h"] <= refresh.DAILY_H) == dated, name
    finally:
        os.environ["ATLAS_PAGE_SET"] = "0"


def test_a_page_our_own_queue_held_back_is_tried_once_more_and_never_judged():
    """(2026-12-31) own_wait: nothing was sent, so it is no answer of the site's. Read at the end of the run if it can be,
    else left due as it was, counted as capped."""
    real = watch.fetch
    for waits in (1, 2):
        con = fresh_db()
        add_deal(con)
        site = Site({"/hh": page()})
        run(site)
        before, asked = watch._row(con, "https://bar.test/hh"), []

        def fetch(items, **kw):
            asked.append(1)
            if len(asked) <= waits:
                return {i["url"]: {"status": 0, "error": "its shared host is busy", "own_wait": True} for i in items}
            return real(items, **kw)
        watch.fetch = fetch
        try:
            out = run(site)
        finally:
            watch.fetch = real
        assert len(asked) == 2 and "failed" not in out["outcomes"], out
        assert (out["pages"], out["capped"], out["left_due"]) == ((1, 0, 0) if waits == 1 else (0, 1, 1)), out
        assert (watch._row(con, "https://bar.test/hh") == before) == (waits == 2), waits


def test_page_store_keeps_each_page_read_redates_on_304_and_stores_nothing_when_off():
    """(2026-12-07, atlas/page_store.py) with ATLAS_PAGE_STORE=1 the refresh keeps the visible text of each page it
    reads (page_read; the snapshot has no url, so page_set.stored_text is unchanged); a 304 re-dates it; off: nothing."""
    from dealfinder.atlas import page_set, page_store
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()}, etag=True)
    os.environ["ATLAS_PAGE_STORE"] = "0"           # (2026-12-08) on by default now: 0 is the off path
    run(site)
    assert con.execute("SELECT COUNT(*) FROM page_read").fetchone()[0] == 0, "off"
    os.environ["ATLAS_PAGE_STORE"] = "1"
    try:
        con = fresh_db()
        add_deal(con)
        run(site)
        rows = [dict(r) for r in con.execute("SELECT * FROM page_read")]
        assert len(rows) == 1 and rows[0]["url"] == "https://bar.test/hh" and rows[0]["job"] == "refresh", rows
        assert rows[0]["owner"] == "node/1" and rows[0]["watch_hash"] == watch._row(con, rows[0]["url"])["page_hash"]
        assert con.execute("SELECT url FROM page_snapshot WHERE hash=?", (rows[0]["hash"],)).fetchone()[0] is None
        assert page_set.stored_text(con, rows[0]["url"]) == (None, None)       # the venue readers do not see it
        assert "$7 margaritas" in page_store.newest(con, rows[0]["url"])[0]
        con.execute("UPDATE page_read SET read_at='2026-01-01T00:00:00+00:00'")
        con.commit()
        out = run(site)
        assert out["not_modified"] == 1, out
        r2 = [dict(r) for r in con.execute("SELECT * FROM page_read")]
        assert len(r2) == 1 and r2[0]["read_at"] > "2026-12-01" and r2[0]["first_read"] == rows[0]["first_read"], r2
    finally:
        os.environ["ATLAS_PAGE_STORE"] = "0"


def test_a_deal_not_yet_found_on_this_version_forces_a_full_read():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Brunch Sat-Sun 11am-3pm: bottomless mimosas $30")}, etag=True)
    run(site, extract=False)
    site.log.clear()
    run(site, extract=False)
    assert [x for x in site.log if x[0] == "/hh"][0][1] is None, site.log    # absent last time: no conditional


def test_linked_page_is_due_again_within_a_day():
    con = fresh_db()
    add_deal(con)
    run(Site({"/hh": page()}))
    due = datetime.fromisoformat(watch._row(con, "https://bar.test/hh")["next_due"])
    assert due - datetime.now(timezone.utc) <= timedelta(hours=refresh.DAILY_H, minutes=1)


# ---------------------------------------------------------------------------------------------- noise filter
def test_date_rolls_embeds_and_stored_quotes_never_reach_the_llm():
    con = fresh_db()
    add_deal(con)
    embed0 = '<div class="sbi_item"><p>Thursdays just got better! $48 bottomless drinks 5-7pm</p></div>'
    site = Site({"/hh": page(extra="<p>4 events on thursday, november 19th, 2026</p>"
                             f'<div id="sb_instagram" class="sbi">{embed0}</div>')})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        embed1 = '<div class="sbi_item"><p>Fridays now: $40 bottomless drinks 4-6pm, tag us!</p></div>'
        site.pages["/hh"] = page(extra="<p>2 events on friday, november 20th, 2026</p>"
                                 f'<div id="sb_instagram" class="sbi">{embed1}</div>'
                                 "<p>Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas!</p>")
        out = run(site)
        assert out["triggers"]["before"] == 1 and out["triggers"]["after"] == 0, out["triggers"]
        assert {"date_only", "embed"} <= set(out["triggers"]["dropped"]), out["triggers"]
        assert calls == []
        # a real new offer still goes, with the heading above it, and only those blocks
        site.pages["/hh"] = page(extra="<h3>Late night</h3><p>Sun-Thu 10pm-close: half-price wings and $4 tall boys</p>")
        out = run(site)
        assert out["triggers"]["after"] == 1 and out["calls"] == 1, out
        assert "half-price wings" in calls[0] and "late night" in calls[0] and "442 amsterdam" not in calls[0], calls
        assert con.execute("SELECT v FROM meta WHERE k LIKE 'spend:%:refresh@upkeep'").fetchone(), "ledger row written"
    finally:
        discover._extract_rows = real


def test_quoted_prices_compare_as_numbers():
    assert refresh._missing_prices("$2.5 domestic cans", "$2.50 domestic cans") == []
    assert refresh._missing_prices("brunch feast - $29/person", "brunch feast $29 /person") == []
    assert refresh._missing_prices("£4.50 tacos or a sharer for £25!", "£4.50 tacos ... £25!") == []
    assert refresh._missing_prices("$5 drafts, $7 margs", "$6 drafts, $7 margs") == ["5"]


def test_weekday_change_is_not_a_date_roll():
    assert refresh.date_only("thursday november 19th") and refresh.date_only("today 11/20")
    assert refresh.date_only("4 events on thursday, november 19th, 2026") and refresh.date_only("2026-11-20")
    assert not refresh.date_only("tuesday $1 oysters") and not refresh.date_only("04:00 pm - 08:00 pm")
    assert refresh.mask_dates("tuesday $1 oysters") == "tuesday $1 oysters"
    assert refresh.mask_dates("thursday 11/26: $1 oysters") == refresh.mask_dates("friday 11/27: $1 oysters")


def test_a_requested_reread_calls_the_model_once_even_when_stored_quotes_cover_the_page():
    """(2026-11-26, op68) An operator queued pages of rows with wrong terms (page_watch.needs_extract=1); the refresh
    took the mark for its automatic retry, found every offer block covered by a stored quote and cleared it with no
    call: 11 of 32 rows were never re-read. The automatic mark still skips covered blocks; a requested re-read
    (page_reread) sends them, once, and says so."""
    con = fresh_db()
    covered = ("happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas, $8 house wines and $9 classic cocktails at the bar "
               "and on the patio, every weekday from four until seven, with bar snacks from the kitchen and live jazz")
    add_deal(con, quote=covered)        # the page's one block, which the stored quote covers
    site = Site({"/hh": f"<html><body><main><p>{covered}</p></main></body></html>"})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        con.execute("UPDATE page_watch SET needs_extract=1 WHERE url='https://bar.test/hh'")
        con.commit()
        out = run(site)
        assert out["calls"] == 0 and watch._row(con, "https://bar.test/hh")["needs_extract"] == 0, out
        got = refresh.request_reread(con, ["https://bar.test/hh", "https://nowhere.test/"], "operator", "wrong items")
        con.commit()
        assert got["asked"] == 1 and got["not_watched"] == ["https://nowhere.test/"], got
        assert refresh.status(con)["rereads"]["pending"] == 1
        con.execute("UPDATE page_watch SET next_due='2099-01-01T00:00:00+00:00' WHERE url='https://bar.test/hh'")
        con.commit()
        out = run(site, due_only=True)                  # targeted although not due
        assert out["calls"] == 1 and "$9 classic cocktails" in calls[-1] and out["rereads"] == {
            "asked": 1, "queued": 1, "done": 1, "unreadable": 0, "not_done": 0, "held_changed": 0}, out
        r = dict(con.execute("SELECT * FROM page_reread").fetchone())
        assert r["done_at"] and r["result"].startswith("extracted") and r["asked_by"] == "operator", r
        assert watch._row(con, "https://bar.test/hh")["needs_extract"] == 0
        s = refresh.status(con)
        assert s["rereads"] == {"asked": 1, "done": 1, "pending": 0, "gave_up": 0, "pending_why": {},
                                "held_changed": []}, s["rereads"]
        assert "requested re-reads (page_reread: always one LLM call): asked 1, done 1, pending 0" in refresh.status_text(s)
        out = run(site)
        assert out["calls"] == 0 and len(calls) == 1, "done once: no second call"
        # no room under the run's cap: the ask stays pending, with the reason
        refresh.request_reread(con, ["https://bar.test/hh"], "reviewer")
        con.commit()
        out = run(site, usd=0.0)
        assert out["rereads"]["not_done"] == 1 and len(calls) == 1, out
        r = dict(con.execute("SELECT * FROM page_reread").fetchone())
        assert r["done_at"] is None and r["last_try"].startswith("no room: run limit") and r["tries"] == 1, r
        assert refresh.status(con)["rereads"]["pending_why"] == {"no room": 1}
    finally:
        discover._extract_rows = real


def test_a_requested_reread_of_an_unreadable_page_stays_pending_with_the_reason():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        refresh.request_reread(con, ["https://bar.test/hh"], "operator")
        con.commit()
        site.pages["/hh"] = None                         # 404 now
        out = run(site)
        assert out["rereads"]["unreadable"] == 1 and not calls, out
        r = dict(con.execute("SELECT * FROM page_reread").fetchone())
        assert r["done_at"] is None and r["last_try"] == "not read: failed HTTP 404", r
        assert watch._row(con, "https://bar.test/hh")["needs_extract"] == 1, "a page read before keeps its mark"
        site.pages["/hh"] = page()
        out = run(site)
        assert out["rereads"]["done"] == 1 and len(calls) == 1, out
    finally:
        discover._extract_rows = real


def test_review71_a_requested_reread_ends_and_never_passes_a_resting_host():
    """(review of #71) A requested re-read is fetched out of its turn, so it must end: the page's own failures
    (answered, unreadable) close it after REREAD_MAX_FAILS runs as `gave up`. A host in its rest period is never asked
    for it, and that run is not the page's failure."""
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        refresh.request_reread(con, ["https://bar.test/hh"], "operator")
        con.commit()
        # the host refused us (a 403 rests it): the next run sends nothing for the ask, which stays pending
        site.pages["/hh"] = 403
        run(site)
        n = len(site.log)
        out = run(site)
        assert len(site.log) == n, "a resting host is not asked, requested re-read or not"
        r = dict(con.execute("SELECT * FROM page_reread").fetchone())
        assert r["done_at"] is None and r["fails"] == 0 and out["rereads"]["unreadable"] == 1, (r, out)
        # the page answers 404 three runs running: the ask is closed, and later runs do not fetch it out of turn
        con.execute("DELETE FROM page_watch WHERE outcome='refused'")
        con.commit()
        lf._REST.clear()
        Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
        site.pages["/hh"] = None
        for i in range(refresh.REREAD_MAX_FAILS):
            run(site)
        r = dict(con.execute("SELECT * FROM page_reread").fetchone())
        assert r["done_at"] and r["result"].startswith("gave up after 3 failed reads: not read: failed HTTP 404"), r
        s = refresh.status(con)["rereads"]
        assert s["gave_up"] == 1 and s["pending"] == 0 and s["done"] == 0, s
        assert refresh.targets(con, due_only=True) == [] or all(not t.get("forced") for t in refresh.targets(con))
        assert not calls
    finally:
        discover._extract_rows = real


def test_review71_an_owner_held_row_a_reread_corrects_is_listed_and_restore_serves_its_new_tier():
    """(review of #71) An operator unserved a row for wrong terms (`jobs deal-override ... unserved`) and asked for the
    re-read. The re-read stores corrected terms on the same row; the owner's hold stands (a re-read is no review), the
    ask records that the held row changed, `jobs refresh-status` lists it, and a restore serves the tier judged on the
    NEW terms, not the tier the wrong row had before the decision."""
    from dealfinder.atlas import overrides, tiers
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Happy Hour Mon-Fri 4-6pm: $5 drafts, $7 margaritas")})
    run(site, extract=False)
    tiers.write(con, "d1", "confirmed", ["quote_on_page"], {}, "https://bar.test/hh", store.now_iso())
    con.commit()
    overrides.decide(con, "d1", "unserved", "wrong hours: the page says 4-6pm")
    refresh.request_reread(con, ["https://bar.test/hh"], "operator", deal_id="d1")
    con.commit()
    real_x, real_i = discover._extract_rows, discover.ingest
    discover._extract_rows = lambda snips, *a, **k: ([{"title": "Happy hour"}], {"cost_usd": 0.002})

    def ingest(key, rows, **kw):          # ingest maps the corrected row to the stored slot and tiers it (stated)
        con.execute("UPDATE deals SET end_time='18:00' WHERE deal_id='d1'")
        tiers.write(con, "d1", "stated", ["days_not_in_quote"], {}, "https://bar.test/hh", store.now_iso())
        return {"n_stored": 1, "deal_ids": ["d1"]}
    discover.ingest = ingest
    try:
        out = run(site)
    finally:
        discover._extract_rows, discover.ingest = real_x, real_i
    assert out["rereads"]["done"] == 1 and out["rereads"]["held_changed"] == 1, out["rereads"]
    r = dict(con.execute("SELECT * FROM page_reread").fetchone())
    assert json.loads(r["held"]) == [{"deal_id": "d1", "changed": True}], r
    assert tiers.load(con, ["d1"])["d1"]["tier"] == "unserved", "the hold stands until the owner lifts it"
    s = refresh.status(con)
    assert s["rereads"]["held_changed"] == ["d1"]
    assert "owner-held rows a re-read changed, still unserved (1; read the new terms, then `jobs deal-override <id> " \
           "restore`): d1" in refresh.status_text(s)
    overrides.decide(con, "d1", "restore", None)
    t = tiers.load(con, ["d1"])["d1"]
    assert t["tier"] == "stated" and t["src"] == "page", ("judged on the new terms, not the old 'confirmed'", t)
    assert refresh.status(con)["rereads"]["held_changed"] == []
    # a hold never re-tiered since the decision restores the tier from before it, as before
    tiers.write(con, "d1", "confirmed", ["quote_on_page"], {}, "https://bar.test/hh", store.now_iso())
    con.commit()
    overrides.decide(con, "d1", "unserved", "again")
    overrides.decide(con, "d1", "restore", None)
    assert con.execute("SELECT tier FROM deal_tier WHERE deal_id='d1'").fetchone()[0] == "confirmed"


def test_the_audit_and_tiers_queue_ask_for_a_requested_reread():
    """refresh_audit.queue_pages (the audit's --apply, tiers' schedule conflicts) expected the page to be read again:
    it now asks for a requested re-read. A screen verdict other than no_offer_stored is not asked."""
    from dealfinder.atlas import refresh_audit
    con = fresh_db()
    add_deal(con)
    refresh.link(con)
    watch.save(con, "https://bar.test/none", "venue", "node/1", "screened_none",
               {"checked_at": store.now_iso(), "status": 200, "error": "no_offers"}, None)
    con.commit()
    assert refresh_audit.queue_pages(con, {"https://bar.test/hh", "https://bar.test/none"}, by="tiers:x") == 1
    r = con.execute("SELECT url, asked_by FROM page_reread").fetchall()
    assert [tuple(x) for x in r] == [("https://bar.test/hh", "tiers:x")], r


def test_a_dead_never_read_subpage_is_not_waiting_and_is_extracted_if_it_comes_back():
    """(2026-11-26, op68) 140 of the 158 pages "waiting for extraction" were subpages enrolled from links that answer
    404 on every read: never read, nothing to extract. Such a page's mark is dropped and the status page counts it
    apart; if the page appears later, its first read is sent as on enrolment."""
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        u = "https://bar.test/765842"
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, changes, "
                    "needs_extract, norm_v) VALUES (?, 'venue', 'node/1', 'linked', ?, 20, 0, 0, 1, ?)",
                    (u, store.now_iso(), watch.NORM_V))
        con.execute("INSERT INTO watch_subpage (url, site, parent, owner, enrolled_at) VALUES (?, 'bar.test', "
                    "'https://bar.test/hh', 'node/1', ?)", (u, store.now_iso()))
        con.commit()
        assert refresh.status(con)["pages"]["needs_extract"] == 1
        run(site)
        w = watch._row(con, u)
        assert w["outcome"] == "failed" and w["needs_extract"] == 0, w
        assert w["interval_h"] == 40, "(review of #71) a dead link is asked half as often after each 404"
        run(site)
        assert watch._row(con, u)["interval_h"] == 80
        p = refresh.status(con)["pages"]
        assert p["needs_extract"] == 0 and p["dead_never_read"] == 1, p
        assert "dead links never read 1 (404 / 410: not waiting)" in refresh.status_text(refresh.status(con))
        site.pages["/765842"] = page(offer="Late night: $6 burgers after 10pm")
        n0 = len(calls)
        out = run(site)
        assert len(calls) == n0 + 1 and "$6 burgers" in calls[-1] and out["triggers"]["pending_retry"] == 1, out
        # a page with a body that fails later keeps its pending extraction (it was read; it may come back)
        assert not watch.dead_unread({"page_hash": "x"}, "failed", {"status": 404})
        assert watch.dead_unread({}, "failed", {"status": 410}) and not watch.dead_unread({}, "failed", {"status": 500})
    finally:
        discover._extract_rows = real


def test_jobs_reread_takes_an_operator_list():
    from dealfinder.atlas import jobs
    con = fresh_db()
    add_deal(con)
    refresh.link(con)
    con.commit()
    f = TMP / f"list{_n[0]}.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in [
        {"deal_id": "d1", "reviewed_action": "re_extract", "urls": ["https://bar.test/hh"], "reason": "wrong items"},
        {"deal_id": "d1", "reviewed_action": "override_unserved", "urls": ["https://bar.test/other"]},
        {"deal_id": "d1", "reviewed_action": "re_extract"}]) + "\n")
    assert jobs.main(["reread", "--file", str(f), "--dry-run"]) == 0
    assert con.execute("SELECT COUNT(*) FROM page_reread").fetchone()[0] == 0, "a dry run writes nothing"
    assert jobs.main(["reread", "--file", str(f), "--by", "operator:test"]) == 0
    r = dict(con.execute("SELECT * FROM page_reread").fetchone())
    assert r["url"] == "https://bar.test/hh" and r["asked_by"] == "operator:test" and r["deal_id"] == "d1", r
    assert con.execute("SELECT COUNT(*) FROM page_reread").fetchone()[0] == 1
    # (review of #71) an op69-style list: `action` and `reread_mark`; only its re-read lines are asked
    add_deal(con, "d2", "https://bar.test/menu")
    refresh.link(con)
    con.execute("DELETE FROM page_reread")
    con.commit()
    f.write_text("\n".join(json.dumps(x) for x in [
        {"deal_id": "d1", "action": "restore"},
        {"deal_id": "d1", "action": "leave_alone", "reread_mark": "https://bar.test/hh"},
        {"deal_id": "d2", "action": "unserve_reread", "reread_mark": "https://bar.test/menu"}]) + "\n")
    assert jobs.main(["reread", "--file", str(f)]) == 0
    assert [r[0] for r in con.execute("SELECT url FROM page_reread")] == ["https://bar.test/menu"]


def test_extraction_stops_at_the_run_ceiling_and_leaves_the_page_queued():
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page()})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        run(site)
        site.pages["/hh"] = page(extra="<p>Taco Tuesday: $2 tacos 5-9pm</p>")
        out = run(site, usd=0.0)
        assert out["calls"] == 0 and out["extract_skipped"].startswith("run limit"), out
        assert watch._row(con, "https://bar.test/hh")["needs_extract"] == 1
        out = run(site, usd=1.0)
        assert out["calls"] == 1 and out["triggers"]["pending_retry"] == 1, out
        assert watch._row(con, "https://bar.test/hh")["needs_extract"] == 0
    finally:
        discover._extract_rows = real


# ---------------------------------------------------------------------------------------------- held sites
def test_no_offer_stored_site_is_held_from_the_sweep_and_checked_by_hash_only():
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    watch.save(con, "https://quiet.test/", "venue", "node/1", "screened_none",
               {"checked_at": old, "status": 200, "error": "no_offer_stored", "page_hash": "x"}, None)
    con.commit()
    site = Site({"/": page(offer="We have a happy hour, ask your server")})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = no_llm(calls)
    try:
        out = run(site)
        assert out["held"]["checked"] == 1 and out["held"]["baseline"] == 1 and calls == [], out["held"]
        row = watch._row(con, "https://quiet.test/")
        assert row["outcome"] == "screened_none" and row["error"] == "no_offer_stored" and row["blocks"], row
        assert refresh.targets(con) == [], "checked: not due again for a week"
        con.execute("UPDATE page_watch SET checked_at=? WHERE url='https://quiet.test/'", (old,))
        con.commit()
        site.pages["/"] = page(offer="We have a happy hour, ask your server", extra="<p>new photo: our patio</p>")
        out = run(site)
        assert out["held"]["changed"] == 1 and out["held"]["triggers"] == 0 and calls == [], out["held"]
        con.execute("UPDATE page_watch SET checked_at=? WHERE url='https://quiet.test/'", (old,))
        con.commit()
        site.pages["/"] = page(offer="Happy hour Mon-Fri 3-6pm: $6 wine, $5 beer")
        out = run(site)
        assert out["held"]["triggers"] == 1 and len(calls) == 1, out["held"]
    finally:
        discover._extract_rows = real


# ---------------------------------------------------------------------------------------------- run plumbing
def test_lock_status_and_network_cap():
    con = fresh_db()
    add_deal(con, "d1", "https://bar.test/hh")
    add_deal(con, "d2", "https://bar.test/menu")
    watch._lock(con, "refresh:lock")
    assert "another refresh" in refresh.run(due_only=False)["error"]
    con.execute("DELETE FROM meta WHERE k='refresh:lock'")
    con.commit()
    real = lf._net_key

    async def one_net(host):
        return "10.0.0.0/24"
    site = Site({"/hh": page(), "/menu": page()})
    waits, lf._net_key = lf.net_waits, one_net
    asked: list = []
    lf.net_waits = lambda url, net=None: asked.append(url) or len(asked) > 1      # its day has room for one page
    try:
        out = run(site)
    finally:
        lf._net_key, lf.net_waits = real, waits
    assert out["capped"] == 1 and out["left_due"] == 1 and out["pages"] == 1, out
    s = refresh.status(con)
    assert s["linked"] == 2 and s["without_link"] == 0 and s["last_run"]["capped"] == 1, s
    assert s["pages"]["never_read"] == 1, s["pages"]          # the capped page stays unread and due
    assert "Atlas morning refresh" in refresh.status_text(s)


def test_cli_refresh_status_runs():
    fresh_db()
    from dealfinder.atlas import jobs
    assert jobs.main(["refresh-status", "--json"]) == 0
    assert jobs.main(["refresh", "--link-only"]) == 0


def test_jobs_refresh_backs_up_and_expires_past_end_first():
    """(2026-11-24) `jobs upkeep` is removed; its two daily steps that nothing else did run at the start of every real
    `jobs refresh` (the morning job's first step): the day's backup (older copies past BACKUP_KEEP_DAYS deleted), then
    deals past their stated end date expired. A dry run does neither."""
    import sqlite3
    from dealfinder.atlas import jobs
    con = fresh_db()
    today = datetime.now(timezone.utc).date().isoformat()
    for did, vt in (("past", "2026-01-01"), ("future", "2999-01-01"), ("today", today), ("none", None)):
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status, valid_to) VALUES "
                    "(?, 'venue', 'node/1', ?, 'confirmed', 'active', ?)", (did, did, vt))
    con.commit()
    bdir = store.DB.parent / "backups"
    bdir.mkdir(exist_ok=True)
    (bdir / "atlas-2000-01-01.db").write_text("old")
    os.utime(bdir / "atlas-2000-01-01.db", (0, 0))
    seen = []
    real = refresh.run

    def fake_run(**kw):
        seen.append((kw.get("dry_run"), con.execute("SELECT status FROM deals WHERE deal_id='past'").fetchone()[0]))
        return {}
    refresh.run = fake_run
    try:
        assert jobs.main(["refresh", "--dry-run"]) == 0
        assert seen == [(True, "active")] and not list(bdir.glob(f"atlas-*{today}*.db")), seen
        assert jobs.main(["refresh", "--no-extract"]) == 0
    finally:
        refresh.run = real
    assert seen[1] == (False, "expired"), seen                  # expired before the refresh read anything
    st = {r[0]: r[1] for r in con.execute("SELECT deal_id, status FROM deals")}
    assert st == {"past": "expired", "future": "active", "today": "active", "none": "active"}, st
    assert con.execute("SELECT v FROM meta WHERE k='rej:past'").fetchone()[0] == "past_valid_to"
    # (2026-12-06, board #241) the refresh's own copy carries the name docs/eval/README.md reads as the `pre` copy
    dest = bdir / f"atlas-pre-refresh-{today}.db"
    assert dest.exists() and not (bdir / "atlas-2000-01-01.db").exists()
    # the backup is taken first: it holds the row as it was before the expiry
    assert sqlite3.connect(dest).execute("SELECT status FROM deals WHERE deal_id='past'").fetchone()[0] == "active"
    # (review of #62) a failed backup stops everything: nothing is expired, the refresh does not run, exit 2
    real_b = jobs.backup_db
    jobs.backup_db = lambda **kw: (_ for _ in ()).throw(OSError("disk full"))
    refresh.run = fake_run
    try:
        con.execute("UPDATE deals SET status='active' WHERE deal_id='past'")
        con.commit()
        out = jobs.refresh_prelude()
        n_runs = len(seen)
        rc = jobs.main(["refresh", "--no-extract"])
    finally:
        jobs.backup_db = real_b
        refresh.run = real
    assert out["errors"] == ["backup: OSError: disk full"] and out["stopped"], out
    assert out["expired_past_end"] is None, out
    assert rc == 2 and len(seen) == n_runs, (rc, seen)               # refresh.run never called
    assert con.execute("SELECT status FROM deals WHERE deal_id='past'").fetchone()[0] == "active"
    # a backup that fails part-way leaves no half-written copy behind
    import dealfinder.atlas.store as st_mod
    real_c = st_mod.connect

    class _Boom:
        def backup(self, dst):
            dst.execute("CREATE TABLE half (x)")
            raise sqlite3.OperationalError("database or disk is full")
    st_mod.connect = lambda: _Boom()
    try:
        try:
            jobs.backup_db()
            raise AssertionError("backup_db did not raise")
        except sqlite3.OperationalError:
            pass
    finally:
        st_mod.connect = real_c
    assert not list(bdir.glob("*.part")), list(bdir.glob("*"))
    assert sqlite3.connect(dest).execute("SELECT status FROM deals WHERE deal_id='past'").fetchone()[0] == "active"
    jobs.backup_db()
    # (2026-12-06, board #241) the first copy of a UTC day is never replaced: a later job's backup that day gets a
    # time suffix (before, brand-site's backup overwrote the morning's pre-refresh copy the daily gate reads)
    first = bdir / f"atlas-{today}.db"
    assert first.exists()
    con.execute("UPDATE deals SET title='changed after the first copy' WHERE deal_id='future'")
    con.commit()
    real_now = jobs._now
    later = []
    try:
        for k in range(4):
            jobs._now = lambda k=k: real_now().replace(hour=23, minute=50, second=k)
            later.append(jobs.backup_db())
        again = jobs.backup_db(tag="pre-refresh")
    finally:
        jobs._now = real_now
    title = lambda f: sqlite3.connect(f).execute("SELECT title FROM deals WHERE deal_id='future'").fetchone()[0]  # noqa: E731
    assert title(first) == "future" and title(dest) == "future", (title(first), title(dest))
    assert all(os.path.basename(x).startswith(f"atlas-{today}T2350") for x in later), later
    assert title(later[-1]) == "changed after the first copy"
    assert all(os.path.exists(x) for x in later), "copies of today are never rotated"
    assert os.path.basename(again).startswith(f"atlas-pre-refresh-{today}T") and os.path.exists(again), again
    try:
        jobs.backup_db(tag="../x")
        raise AssertionError("an unknown tag was accepted")
    except ValueError:
        pass


def test_every_backup_copy_rotates():
    """(2026-12-22) Every atlas-*.db copy with its -shm and -wal: the 3 newest daily (pre-refresh) ones and the 2 newest
    others stay, nothing past 7 days but the newest daily; never an open file or one younger than a day."""
    from dealfinder.atlas import jobs
    con = fresh_db()
    con.commit()
    bdir = store.DB.parent / "backups"

    def put(*files):
        shutil.rmtree(bdir, ignore_errors=True)
        bdir.mkdir()
        for name, days in files:
            (bdir / name).write_text("x")
            os.utime(bdir / name, (time.time() - days * 86400,) * 2)

    def gone():
        return sorted(f.name for f in jobs.old_backups(bdir))
    day = "atlas-pre-refresh-2026-12-%02d.db"
    put((day % 1, 2), (day % 2, 3), (day % 3, 4), (day % 4, 5), (day % 4 + "-wal", 5),           # daily: 3 stay
        ("atlas-2026-12-05.db", 2), ("atlas-pre-tiers-2026-12-04.db", 3), ("atlas-2026-12-03T101010Z.db", 4),
        ("atlas-2026-02-30.db", 9), ("atlas-s8.db-shm", 9), ("rests-pre-x.json", 99), ("atlas-x.db.part", 99))
    want = ["atlas-2026-02-30.db", "atlas-2026-12-03T101010Z.db", day % 4, day % 4 + "-wal", "atlas-s8.db-shm"]
    assert gone() == want, gone()
    with open(bdir / (day % 4 + "-wal")):                                       # one of its files is open: all stay
        assert day % 4 not in gone() and day % 4 + "-wal" not in gone() and "atlas-2026-02-30.db" in gone()
    assert len(list(bdir.iterdir())) == 12, "a listing deletes nothing"
    (bdir / (day % 4 + "-shm")).symlink_to(bdir / "vanished")                   # listed, then gone before it is looked at
    assert day % 4 not in gone() and "atlas-2026-02-30.db" in gone(), "in use a moment ago: its copy stays"
    (bdir / (day % 4 + "-shm")).unlink()
    (bdir / (day % 9)).symlink_to(bdir / "vanished")                             # a copy another run just deleted
    assert gone() == want, "it takes no other copy's place"
    (bdir / (day % 9)).unlink()
    new = jobs.backup_db()
    left = {f.name for f in bdir.iterdir()}
    assert os.path.basename(new) in left and not left & set(want), left
    assert "atlas-2026-12-05.db" in left and "atlas-pre-tiers-2026-12-04.db" not in left, "2 others with the new one"
    put((day % 1, 20), (day % 2, 30), ("atlas-pre-x.db", 8), *[("atlas-young%d.db" % k, 0.5) for k in range(5)])
    assert gone() == [day % 2, "atlas-pre-x.db"], gone()
    real, jobs.LSOF = jobs.LSOF, "/no/lsof"                                     # cannot tell what is open: all stay
    try:
        assert gone() == []
    finally:
        jobs.LSOF = real


def test_review58_refresh_reeval_apply_never_reactivates_a_rejected_deal():
    from dealfinder.atlas import overrides
    con = fresh_db()
    add_deal(con)
    site = Site({"/hh": page(offer="Brunch Sat-Sun 11-3: bottomless mimosas $25")})
    run(site, extract=False)
    age_misses(con, refresh.MISS_GAP_H + 1)
    real = discover._extract_rows
    discover._extract_rows = no_llm([])
    try:
        VERDICT.update(answer="gone", new=None)
        run(site)
    finally:
        discover._extract_rows = real
        VERDICT.update(answer=None, new=None)
    assert con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0] == "expired"
    overrides.decide(con, "d1", "rejected", "test: the owner takes it down")
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='d1'")    # as refresh left it before the decision
    con.commit()
    site.pages["/hh"] = page()                        # the offer is back on the page: reeval would restore it
    VERDICT.update(answer="present", new=None)
    try:
        with_site(site, lambda: refresh.reevaluate(con, apply=True))
    finally:
        VERDICT.update(answer=None, new=None)
    st = con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0]
    assert con.execute("SELECT COUNT(*) FROM refresh_restoration WHERE deal_id='d1'").fetchone()[0] == 1  # it ran
    assert st == "rejected", st
    from dealfinder.atlas import tiers
    assert tiers.load(con, ["d1"])["d1"]["tier"] == "unserved"


def test_review58_restore_never_reactivates_a_row_the_refresh_retired_meanwhile():
    from dealfinder.atlas import overrides
    con = fresh_db()
    add_deal(con)
    overrides.decide(con, "d1", "unserved", "test: hold")
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='d1'")     # the refresh retired it since
    con.commit()
    overrides.decide(con, "d1", "restore", "test: lift")
    assert con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0] == "expired"
    assert overrides.in_force(con) == {}
    # a rejection lifted puts the status back
    add_deal(con, did="d2", quote="taco tuesday $2 tacos all day", title="Taco Tuesday $2 tacos")
    overrides.decide(con, "d2", "rejected", "test")
    overrides.decide(con, "d2", "restore", "test: lift")
    assert con.execute("SELECT status FROM deals WHERE deal_id='d2'").fetchone()[0] == "active"

def test_pages_with_a_deal_or_unread_offers_get_a_head_start_and_no_page_waits_for_ever():
    """(2026-12-23) Past a shared network's cap pages wait a day. A page with an active deal, or one whose new offer
    text no model has read yet, goes before a page with neither that is a little longer overdue; one overdue by more
    than the head start still goes first, so none is passed over every morning."""
    con = fresh_db()
    now = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)
    late = refresh.DEAL_HEAD_START_D
    for name, days, unread in (("deal", 0.1, 0), ("unread", 0.2, 1), ("plain", late - 0.5, 0), ("ended", late - 0.4, 0),
                               ("old", late + 0.5, 0)):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due, needs_extract) VALUES "
                    "(?, 'venue', 'node/1', 'new', ?, ?)",
                    (f"https://bar.test/{name}", (now - timedelta(days=days)).isoformat(timespec="seconds"), unread))
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome) VALUES ('https://bar.test/never', 'venue', 'node/1', 'new')")
    for name in ("deal", "ended"):
        add_deal(con, name, f"https://bar.test/{name}")
    refresh.link(con)
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='ended'")
    con.commit()
    got = [t["url"].rsplit("/", 1)[1] for t in refresh.targets(con, now=now)]
    assert got == ["never", "old", "unread", "deal", "ended", "plain"], got


def test_a_page_due_while_the_run_goes_on_is_read_in_it():
    """(2026-12-24) A page read near the end of a run is due DAILY_H later, after the next run has begun: it waited for
    the run after that. The held sites keep their week, and a refused page its whole rest: next_due is when it ends."""
    con = fresh_db()
    now = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)
    read = now - timedelta(days=1) + timedelta(hours=5.5)            # the last page of yesterday's run (12-24's took 5.5 h)
    for name, due in (("late", read + timedelta(hours=refresh.DAILY_H)), ("tomorrow", now + timedelta(hours=refresh.DAILY_H))):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due) VALUES (?, 'venue', 'node/1', 'new', ?)",
                    (f"https://bar.test/{name}", due.isoformat(timespec="seconds")))
    for outcome in ("refused", "skipped"):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due) VALUES (?, 'venue', 'node/1', ?, ?)",
                    (f"https://rest.test/{outcome}", outcome, (now + timedelta(hours=2)).isoformat(timespec="seconds")))
    held = now - timedelta(hours=refresh.HELD_CHECK_H - 1)
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES ('https://bar.test/held', "
                "'venue', 'node/1', 'screened_none', 'no_offer_stored', ?)", (held.isoformat(timespec="seconds"),))
    con.commit()
    got = [t["url"].rsplit("/", 1)[1] for t in refresh.targets(con, now=now)]
    assert got == ["late"], got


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
