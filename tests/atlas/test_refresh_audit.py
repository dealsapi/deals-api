"""Offline tests for the refresh audit (dealfinder/atlas/refresh_audit.py, `jobs refresh-audit`) and the fortnightly
LLM re-read of held sites (atlas/refresh.py).

No network: pages are served by an httpx MockTransport through the production fetch (`watch.fetch` -> `verify._get`).
No LLM: extraction is replaced by a fake that returns model-shaped rows. Each test runs on its own temporary atlas DB;
data/atlas.db is never touched.

    .venv/bin/python tests/atlas/test_refresh_audit.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_raudit_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, refresh_audit as ra, store, watch  # noqa: E402

# (review of #57) area labels (discover._area_label -> venues._nominatim) never reach the public Nominatim from a test:
# these tests made a real reverse-geocode request before (caught by a socket guard on 2026-11-23)
from dealfinder.atlas import venues as _venues  # noqa: E402


def _no_nominatim(*a, **k):
    raise OSError("no network in tests")


_venues._nominatim = _no_nominatim

refresh.ask_verdicts = lambda *a, **k: (None, {"error": "no LLM in tests"})   # the gate's verdict call (never real)

_n = [0]
HH_QUOTE = "happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>"
        "<p>Our story: two friends, one old bar, and a neighbourhood that kept coming back for more.</p>")


def page(*offers):
    body = "".join(f"<p>{o}</p>" for o in offers)
    return (f"<html><body><main><h1>The Gin Mill</h1><h2>Specials</h2>{body}{FILL}"
            f"<p>442 Amsterdam Ave, New York, NY 10024</p></main></body></html>")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    for vid, host in (("node/1", "bar.test"), ("node/2", "quiet.test")):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?, 'The Gin Mill', 'gin mill', 'bar', 40.7845, -73.9775, ?, ?, 'osm')",
                    (vid, store.cell_of(40.7845, -73.9775), f"https://{host}/"))
    con.commit()
    return con


def add_deal(con, did, url, quote, title, items, days="[0,1,2,3,4]", start="16:00", end="19:00", dtype="happy_hour",
             status="active", price=None):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, price, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, ?, ?, ?, ?, "
                "'confirmed', ?, ?, '2026-11-01', ?, '2026-11-01')",
                (did, title, json.dumps(items), dtype, days, start, end, status, price, store.now_iso()))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'bar.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, quote))
    con.commit()


def row(title, quote, url="https://bar.test/hh", days=(0, 1, 2, 3, 4), start="16:00", end="19:00", items=(), dtype="special"):
    return {"venue_name": "The Gin Mill", "title": title, "deal_type": dtype, "days": list(days) if days else None,
            "start_time": start, "end_time": end, "items": [{"name": n, "price": p} for n, p in items],
            "evidence": [{"url": url, "kind": "venue_site", "quote": quote}]}


class Site:
    def __init__(self, pages):
        self.pages, self.log = dict(pages), []

    def handler(self, req):
        self.log.append(req.url.path)
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.host + req.url.path) or self.pages.get(req.url.path)
        if body is None:
            return lf.httpx.Response(404)
        if body == 403:
            return lf.httpx.Response(403)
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


def fake_llm(rows_by_url, calls):
    def fake(snips, label, now, key, second_read=None):
        calls.append((key, snips[0]["url"], snips[0]["text"]))
        return [dict(r) for r in rows_by_url.get(snips[0]["url"], [])], {"cost_usd": 0.002}
    return fake


HH_ITEMS = [{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}]


def setup_pages(con):
    """One offer page with a stored happy hour (reworded on the page), a stored taco deal the page dropped, a
    retired oyster deal the page still states, and a new wing night nobody stored."""
    add_deal(con, "hh", "https://bar.test/hh", HH_QUOTE, "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", HH_ITEMS)
    add_deal(con, "taco", "https://bar.test/hh", "taco tuesday $2 tacos all night", "Taco Tuesday $2 tacos",
             [{"name": "tacos", "price": 2}], days="[1]", start=None, end=None, dtype="special")
    add_deal(con, "oys", "https://bar.test/hh", "$1 oysters thursdays 5-7pm", "$1 oysters Thursday 5-7pm",
             [{"name": "oysters", "price": 1}], days="[3]", start="17:00", end="19:00", dtype="special", status="expired")
    refresh.link(con)
    con.execute("UPDATE deal_refresh SET verdict='present', how='quote' WHERE deal_id IN ('hh','taco')")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict) VALUES ('oys', 'https://bar.test/hh', 'expired')")
    con.commit()
    html = page("Happy Hour Monday to Friday 4 to 7: drafts $5 and margaritas $7",
                "$1 oysters thursdays 5-7pm", "Wing Wednesday: 50 cent wings 6-10pm")
    fresh = [row("Weekday happy hour 4-7pm: $5 drafts, $7 margaritas",
                 "happy hour monday to friday 4 to 7: drafts $5 and margaritas $7", items=[("drafts", 5), ("margaritas", 7)],
                 dtype="happy_hour"),
             row("$1 oysters Thursday 5-7pm", "$1 oysters thursdays 5-7pm", days=[3], start="17:00", items=[("oysters", 1)]),
             row("50 cent wings Wednesday 6-10pm", "wing wednesday: 50 cent wings 6-10pm", days=[2], start="18:00",
                 end="22:00", items=[("wings", 0.5)])]
    return html, fresh


# ---------------------------------------------------------------------------------------------- compare
def test_compare_classes_each_disagreement_and_matches_rewording():
    con = fresh_db()
    html, fresh = setup_pages(con)
    side = ra.stored_side(con, "https://bar.test/hh", "node/1")
    assert {s["deal_id"] for s in side["active"]} == {"hh", "taco"} and [s["deal_id"] for s in side["retired"]] == ["oys"]
    c = ra.compare({"url": "https://bar.test/hh"}, html, fresh, side, None, store.now_iso()[:10])
    kinds = sorted(d["kind"] for d in c["disagreements"])
    assert kinds == ["silent_miss", "stale_keep", "wrong_retire"], c["disagreements"]
    assert c["agree"] == 1, "the reworded happy hour is the stored row (ingest's slot matcher)"
    sm = next(d for d in c["disagreements"] if d["kind"] == "silent_miss")
    assert "wings" in sm["offer"]["title"].lower() and sm["cause"] == "checker", sm      # never hashed
    st = next(d for d in c["disagreements"] if d["kind"] == "stale_keep")
    assert st["deal_id"] == "taco" and st["refresh_verdict"] == "present" and st["matcher_now"].startswith("absent"), st
    wr = next(d for d in c["disagreements"] if d["kind"] == "wrong_retire")
    assert wr["deal_id"] == "oys" and wr["retired_by"] == "refresh", wr


def test_a_stored_deal_left_out_by_the_llm_but_quoted_on_the_page_is_no_stale_keep():
    con = fresh_db()
    _, fresh = setup_pages(con)
    html = page("Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", "$1 oysters thursdays 5-7pm")
    side = ra.stored_side(con, "https://bar.test/hh", "node/1")
    c = ra.compare({"url": "https://bar.test/hh"}, html, fresh[1:], side, None, store.now_iso()[:10])
    hh = [d for d in c["disagreements"] if d.get("deal_id") == "hh"]
    assert len(hh) == 1 and hh[0]["kind"] == "keep_unextracted", hh       # its quote is on the page
    # reworded so that only looser facts match: still counted as a stale keep for the readers
    c2 = ra.compare({"url": "https://bar.test/hh"}, page("Happy Hour Monday to Friday 4 to 7: drafts $5 and margaritas $7"),
                    fresh[1:], side, None, store.now_iso()[:10])
    assert {d["deal_id"] for d in c2["disagreements"] if d["kind"] == "stale_keep"} == {"hh", "taco"}
    assert [d["deal_id"] for d in c["disagreements"] if d["kind"] == "stale_keep"] == ["taco"]


def test_drift_when_price_or_hours_differ():
    con = fresh_db()
    add_deal(con, "hh", "https://bar.test/hh", HH_QUOTE, "Happy hour Mon-Fri 4-7pm: $5 drafts", HH_ITEMS, price=5.0)
    refresh.link(con)
    html = page("Happy hour mon-fri 4-6pm: $6 drafts, $8 margaritas")
    fresh = [row("Happy hour Mon-Fri 4-6pm: $6 drafts, $8 margaritas", "happy hour mon-fri 4-6pm: $6 drafts, $8 margaritas",
                 end="18:00", items=[("drafts", 6), ("margaritas", 8)], dtype="happy_hour")]
    fresh[0]["price"] = 6
    c = ra.compare({"url": "https://bar.test/hh"}, html, fresh, ra.stored_side(con, "https://bar.test/hh", "node/1"),
                   None, store.now_iso()[:10])
    d = [x for x in c["disagreements"] if x["kind"] == "drift"]
    assert len(d) == 1 and any("end_time" in x for x in d[0]["differs"]) and any("price" in x for x in d[0]["differs"]), c


def test_miss_cause_noise_filter_since_last_read_and_extraction():
    blocks_old = ["the gin mill", "specials", "wing wednesday: 50 cent wings 6-10pm", "442 amsterdam ave"]
    html = page("Wing Wednesday: 50 cent wings 6-10pm")
    blocks = watch.normalise(html)
    f = discover.normalize_all(row("50 cent wings", "wing wednesday: 50 cent wings 6-10pm", days=[2]), "2026-11-20")[0]
    prev = {"blocks": json.dumps([watch.block_hash(b) for b in blocks]), "checked_at": "2026-11-20T03:00:00+00:00",
            "changed_at": None, "extracted_at": None}
    c = ra.miss_cause(f, blocks, html, prev, [])
    assert c["cause"] == "extraction" and "baseline" in c["detail"] and c["blame"] == "coverage", c
    # (review of PR #48) an extraction stamp with no recorded change (the screen's or a held re-read's) is no trigger
    c = ra.miss_cause(f, blocks, html, dict(prev, extracted_at="2026-11-19T03:05:00+00:00"), [])
    assert c["blame"] == "coverage" and "trigger fired" not in c["detail"], c
    prev2 = dict(prev, changed_at="2026-11-19T03:00:00+00:00", extracted_at="2026-11-19T03:05:00+00:00")
    c = ra.miss_cause(f, blocks, html, prev2, [])
    assert "trigger fired" in c["detail"] and c["blame"] == "refresh", c
    prev3 = dict(prev, blocks=json.dumps([watch.block_hash(b) for b in blocks_old if "wing" not in b]))
    c = ra.miss_cause(f, blocks, html, prev3, [])
    assert c["cause"] == "since_last_read" and c["blame"] == "pending", c
    # a block the filter drops (a social-feed embed) is a noise-filter suppression
    emb = ("<html><body><main><h1>The Gin Mill</h1><div class=\"sbi_feed\"><p>Wing Wednesday: 50 cent wings 6-10pm</p>"
           f"</div>{FILL}</main></body></html>")
    b2 = watch.normalise(emb)
    prev4 = dict(prev, blocks=json.dumps([watch.block_hash(b) for b in b2]), changed_at="2026-11-19T03:00:00+00:00")
    c = ra.miss_cause(f, b2, emb, prev4, [])
    assert c["cause"] == "noise_filter" and c["blame"] == "refresh", c
    # ... but on a page that never changed since its baseline no trigger could fire: the original read missed it
    c = ra.miss_cause(f, b2, emb, dict(prev4, changed_at=None), [])
    assert c["cause"] == "extraction" and "filter would also drop" in c["detail"] and c["blame"] == "coverage", c


# ---------------------------------------------------------------------------------------------- the job
def test_run_reports_without_writing_deals_and_sets_status():
    con = fresh_db()
    html, fresh = setup_pages(con)
    watch.save(con, "https://quiet.test/", "venue", "node/2", "screened_none",
               {"checked_at": store.now_iso(), "status": 200, "error": "no_offer_stored"}, None)
    watch.save(con, "https://walled.test/", "venue", "node/1", "linked", {"checked_at": store.now_iso(), "status": 200}, None)
    con.commit()
    before = [tuple(r) for r in con.execute("SELECT * FROM deals ORDER BY deal_id")]
    pw_before = [tuple(r) for r in con.execute("SELECT * FROM page_watch ORDER BY url")]
    site = Site({"bar.test/hh": html, "quiet.test/": page("Happy hour daily 3-6pm: $4 wells"), "walled.test/": 403})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = fake_llm({"https://bar.test/hh": fresh, "https://quiet.test/": [
        row("Daily happy hour 3-6pm: $4 wells", "happy hour daily 3-6pm: $4 wells", url="https://quiet.test/",
            days=list(range(7)), start="15:00", end="18:00", items=[("wells", 4)], dtype="happy_hour")]}, calls)
    try:
        out = with_site(site, lambda: ra.run(n=10, seed=1, usd=1.0, report_dir=str(TMP / f"rep{_n[0]}")))
    finally:
        discover._extract_rows = real
    assert out["pages_fetched"] == 3 and out["pages_readable"] == 2 and out["unreadable"] == {"refused": 1}, out
    assert out["calls"] == 2 and all(k == "refresh-audit" for k, _, _ in calls), calls
    assert "drafts $5" in calls[0][2] or "drafts $5" in calls[1][2], "the page text, not the stored quote"
    assert out["disagreements"] == {"silent_miss": 2, "stale_keep": 1, "wrong_retire": 1}, out["disagreements"]
    assert out["verdict"].startswith("OVER"), out["verdict"]
    assert [tuple(r) for r in con.execute("SELECT * FROM deals ORDER BY deal_id")] == before, "no deal writes"
    assert [tuple(r) for r in con.execute("SELECT * FROM page_watch ORDER BY url")] == pw_before, "no page_watch writes"
    assert not con.execute("SELECT 1 FROM meta WHERE k='refresh:lock'").fetchone(), "lock released"
    led = [k for (k,) in con.execute("SELECT k FROM meta WHERE k LIKE 'spend:%'")]
    assert len(led) == 2 and all(k.endswith(":refresh-audit@upkeep") for k in led), led
    rep = Path(out["report"])
    md = rep.read_text()
    assert "**Verdict:** OVER" in md and "silent_miss" in md and "wing wednesday" in md, md[:500]
    lines = [json.loads(x) for x in open(str(rep)[:-3] + ".jsonl")]
    assert lines[0]["type"] == "summary" and sum(1 for x in lines if x["type"] == "disagreement") == 4
    pk = [json.loads(x) for x in open(str(rep)[:-3] + ".packet.jsonl")]
    key = [json.loads(x) for x in open(str(rep)[:-3] + ".key.jsonl")]
    assert len(pk) == len(key) >= 5 and {k["kind"] for k in key} >= {"silent_miss", "stale_keep", "wrong_retire", "control_agree"}
    assert not any("kind" in p or "deal_id" in p or "cause" in p for p in pk), "the packet is blind"
    assert all(p["excerpt"] for p in pk)
    s = refresh.status(con)
    assert s["last_audit"]["verdict"].startswith("OVER") and "last refresh audit:" in refresh.status_text(s)
    # scoring readers' answers: the wing night is real, the taco is gone, the oysters are still there; one false alarm
    ans = []
    for k in key:
        st = {"silent_miss": "yes_same", "stale_keep": "no", "wrong_retire": "yes_same", "control_agree": "yes_same"}[k["kind"]]
        ans.append({"item": k["item"], "stated": st, "is_deal": "yes"})
    sm_items = [k["item"] for k in key if k["kind"] == "silent_miss"]
    ans = [dict(a, stated="no") if a["item"] == sm_items[0] else a for a in ans]
    ap = TMP / f"ans{_n[0]}.jsonl"
    ap.write_text("\n".join(json.dumps(a) for a in ans))
    sc = ra.score(str(rep)[:-3] + ".key.jsonl", [str(ap)])
    assert sc["silent_miss"]["real_lenient"] == 1 and sc["silent_miss"]["false_alarm_rate"] == 0.5, sc
    assert sc["stale_keep"]["real_strict"] == 1 and sc["control_agree"]["real_strict"] == 0, sc


def test_ceiling_lock_and_apply():
    con = fresh_db()
    html, fresh = setup_pages(con)
    site = Site({"bar.test/hh": html})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = fake_llm({"https://bar.test/hh": fresh}, calls)
    try:
        out = with_site(site, lambda: ra.run(n=5, seed=1, usd=0.0, report_dir=str(TMP / f"rep{_n[0]}")))
        assert out["calls"] == 0 and out["extract_skipped"].startswith("run limit") and out["pages_readable"] == 0, out
        con.execute("INSERT OR REPLACE INTO meta VALUES ('refresh:lock', ?)", (json.dumps({"at": store.now_iso()}),))
        con.commit()
        assert "error" in ra.run(n=5), "never overlaps a refresh"
        con.execute("DELETE FROM meta WHERE k='refresh:lock'")
        con.commit()
        out = with_site(site, lambda: ra.run(n=5, seed=1, usd=1.0, apply=True, report_dir=str(TMP / f"rep{_n[0]}b")))
        assert out["applied"] == 1 and watch._row(con, "https://bar.test/hh")["needs_extract"] == 1, out
        assert con.execute("SELECT status FROM deals WHERE deal_id='taco'").fetchone()[0] == "active"
    finally:
        discover._extract_rows = real


def test_sample_is_seeded_and_stratified():
    con = fresh_db()
    setup_pages(con)
    for i in range(30):
        watch.save(con, f"https://quiet{i}.test/", "venue", "node/2", "screened_none",
                   {"checked_at": store.now_iso(), "status": 200, "error": "no_offer_stored"}, None)
        watch.save(con, f"https://other{i}.test/", "venue", "node/2", "linked", {"checked_at": store.now_iso(), "status": 200}, None)
    con.commit()
    a, info = ra.sample(con, 20, seed=5)
    b, _ = ra.sample(con, 20, seed=5)
    assert [p["url"] for p in a] == [p["url"] for p in b] and len(a) == 20
    assert info["offer"] == {"population": 1, "drawn": 1}, info
    assert {p["stratum"] for p in a} == {"offer", "none", "held"} and all(p["city"] == "nyc" for p in a)
    assert ra.wilson(0, 0) == (None, None) and ra.wilson(5, 100)[0] < 0.05 < ra.wilson(5, 100)[1]


# ---------------------------------------------------------------------------------------------- held re-read
def test_held_site_gets_a_fortnightly_llm_reread_without_a_change():
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    watch.save(con, "https://quiet.test/", "venue", "node/2", "screened_none",
               {"checked_at": old, "status": 200, "error": "no_offer_stored"}, None)
    con.commit()
    html = page("Happy hour Mon-Fri 3-6pm: $6 wine, $5 beer")
    site = Site({"quiet.test/": html})
    calls = []
    real = discover._extract_rows
    discover._extract_rows = fake_llm({}, calls)
    try:
        out = with_site(site, lambda: refresh.run(due_only=True))
        assert out["held"]["checked"] == 1 and out["held"]["reread"] == 0 and calls == [], out["held"]
        r = watch._row(con, "https://quiet.test/")
        assert r["extracted_at"] == old, "the clock starts at the screen's read"
        # a week later: hash check only (the page did not change)
        wk = (datetime.now(timezone.utc) - timedelta(days=7, hours=1)).isoformat(timespec="seconds")
        con.execute("UPDATE page_watch SET checked_at=?, extracted_at=? WHERE url='https://quiet.test/'",
                    (wk, (datetime.now(timezone.utc) - timedelta(days=7, hours=2)).isoformat(timespec="seconds")))
        con.commit()
        out = with_site(site, lambda: refresh.run(due_only=True))
        assert out["held"]["checked"] == 1 and out["held"]["reread"] == 0 and calls == [], out["held"]
        # two weeks after the last LLM read: one extraction over the offer blocks, though nothing changed
        con.execute("UPDATE page_watch SET checked_at=?, extracted_at=? WHERE url='https://quiet.test/'",
                    (wk, (datetime.now(timezone.utc) - timedelta(days=14, hours=1)).isoformat(timespec="seconds")))
        con.commit()
        assert [t["reread"] for t in refresh.targets(con)] == [True]
        out = with_site(site, lambda: refresh.run(due_only=True))
        assert out["held"]["reread"] == 1 and out["calls"] == 1 and len(calls) == 1 and "$6 wine" in calls[0][2], out
        r = watch._row(con, "https://quiet.test/")
        assert r["extracted_at"] > wk and r["outcome"] == "screened_none" and r["needs_extract"] == 0, r
        assert refresh.targets(con) == [], "not due again for a week"
        # the cap: a re-read past it is not read this run
        con.execute("UPDATE page_watch SET checked_at=?, extracted_at=? WHERE url='https://quiet.test/'",
                    (wk, (datetime.now(timezone.utc) - timedelta(days=20)).isoformat(timespec="seconds")))
        con.commit()
        cap = refresh.HELD_REREAD_CAP
        refresh.HELD_REREAD_CAP = 0
        try:
            assert refresh.targets(con) == []
        finally:
            refresh.HELD_REREAD_CAP = cap
        assert refresh.status(con)["held_reread_due"] == 1
    finally:
        discover._extract_rows = real


# ---------------------------------------------------------------------------------------------- review of PR #48
def test_a_menu_price_the_fresh_read_calls_a_deal_is_no_silent_miss():
    # the first run's largest false-alarm class (18 of 19): plain menu prices; the store's basis reads them as menus
    con = fresh_db()
    _, fresh = setup_pages(con)
    menu = [row("$7.80 turkey burger", "turkey burger $7.80", days=None, start=None, end=None,
                items=[("turkey burger", 7.8)], dtype="menu_item"),
            row("Tiki Tuesday: $7 mai tai", "tiki tuesday - $7 mai tai", days=[1], start=None, end=None,
                items=[("mai tai", 7)])]
    html = page("Happy Hour Monday to Friday 4 to 7: drafts $5 and margaritas $7", "turkey burger $7.80",
                "tiki tuesday - $7 mai tai")
    c = ra.compare({"url": "https://bar.test/hh"}, html, fresh[:1] + menu, ra.stored_side(con, "https://bar.test/hh", "node/1"),
                   None, store.now_iso()[:10])
    sm = [d["offer"]["title"] for d in c["disagreements"] if d["kind"] == "silent_miss"]
    assert sm == ["Tiki Tuesday: $7 mai tai"] and c["not_deal"] == 1 and c["fresh_deals"] == 2, (sm, c["not_deal"])
    # a named weekday special is a miss the readers see; since "Change checker recall" ingest stores it (named_special),
    # so a re-read would close it (it was ingest_reject 'menu_price' before)
    tiki = next(d for d in c["disagreements"] if d["kind"] == "silent_miss")
    assert tiki["ingest_reject"] is None, tiki
    assert ra.deal_reading({"title": "$9 mixed greens salad at dinner", "items": [{"name": "salad", "price": 9}]}, "")[0] is False


def test_changed_stratum_change_seen_and_a_verdict_that_does_not_cry_wolf():
    con = fresh_db()
    setup_pages(con)
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=2)).isoformat(timespec="seconds")
    for i in range(12):
        watch.save(con, f"https://changed{i}.test/", "venue", "node/2", "changed",
                   {"checked_at": recent, "status": 200, "changed_at": recent}, None)
    con.execute("UPDATE page_watch SET changed_at=? WHERE url LIKE 'https://changed%'", (recent,))
    con.commit()
    pages, info = ra.sample(con, 20, seed=3)
    assert info["changed"]["population"] == 12 and any(p["stratum"] == "changed" for p in pages), info
    assert ra.change_seen({"changed_at": recent, "extracted_at": None}) == "noise"
    assert ra.change_seen({"changed_at": recent, "extracted_at": now.isoformat()}) == "triggered"
    assert ra.change_seen({"changed_at": (now - timedelta(days=30)).isoformat()}) is None
    th = dict(ra.THRESHOLDS)
    base = {"silent_miss_refresh": {"rate_weighted": 0.0, "of": 90}, "stale_keep": {"rate": 0.0, "of": 178},
            "wrong_retire": {"rate": 1.0, "of": 3}, "silent_miss": {"rate_weighted": 0.17},
            "changed": {"pages": 20, "refresh_miss_pages": 0, "triggered": 4, "noise": 16}}
    v = ra._verdict(base, th, {"rates": {"silent_miss": {"rate_weighted": 0.15}}})
    assert v.startswith("PASS") and "wrong retires n/a (n=3)" in v and "coverage gap 17.0%" in v, v
    assert ra._verdict(base, th, {"rates": {"silent_miss": {"rate_weighted": 0.05}}}).startswith("OVER: coverage gap grew")
    assert ra._verdict({**base, "silent_miss_refresh": {"rate_weighted": 0.08, "of": 90}}, th).startswith("OVER: refresh misses")


def test_score_counts_a_miss_already_stored_as_a_false_alarm_and_folds_unextracted_keeps():
    k = TMP / "k2.jsonl"
    k.write_text("\n".join(json.dumps(x) for x in [{"item": "a1", "kind": "silent_miss"}, {"item": "a2", "kind": "silent_miss"},
                                                    {"item": "a3", "kind": "keep_unextracted"}]))
    a = TMP / "a2.jsonl"
    a.write_text("\n".join(json.dumps(x) for x in [
        {"item": "a1", "stated": "yes_same", "is_deal": "yes", "stored_as": "Hoppy hour 3-6pm"},
        {"item": "a2", "stated": "yes_same", "is_deal": "yes", "stored_as": "none"},
        {"item": "a3", "stated": "no", "is_deal": "yes"}]))
    sc = ra.score(str(k), [str(a)])
    assert sc["silent_miss"]["real_strict"] == 1 and sc["silent_miss"]["false_alarm_rate"] == 0.5, sc
    assert sc["stale_keep_total"]["real_strict"] == 1, sc


def test_cli_refresh_audit_score_runs():
    fresh_db()
    from dealfinder.atlas import jobs
    k = TMP / "k.jsonl"
    k.write_text(json.dumps({"item": "a001", "kind": "stale_keep"}) + "\n")
    a = TMP / "a.jsonl"
    a.write_text(json.dumps({"item": "a001", "stated": "no", "is_deal": "yes"}) + "\n")
    assert jobs.main(["refresh-audit", "--score", str(k), str(a)]) == 0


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
