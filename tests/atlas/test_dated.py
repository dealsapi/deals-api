"""Offline tests for the dated-listing reader (atlas/dated.py) and its callers: reconcile's whole-week reading, the
writer's dated hold, the refresh's dated-slot replacements, past-dated leads, sibling hygiene, unrelated pages and the
decision pages (docs/DECISIONS.md 2026-11-25 "Dated listings").

No network (sockets refused; pages through an httpx MockTransport), no LLM (verdicts faked). Own temporary DB.

    .venv/bin/python tests/atlas/test_dated.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_dated_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_PAGE_SET"] = "0"   # (2026-11-27) these tests exercise the old snippet + verdict gate (atlas/page_set.py is on by default)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
for k in list(os.environ):
    if k.startswith("ATLAS_DATED_"):
        os.environ.pop(k)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import dated, discover, lineage, refresh, siblings, store, tiers, verify, writer  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket


async def _no_dns(host):
    return None


lf._net_key = _no_dns
LAT, LON = 40.7440, -73.9870
_n = [0]
T = date(2026, 11, 25)                       # a Wednesday


def head(d: date) -> str:
    sfx = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{d.strftime('%A').lower()} {d.strftime('%B').lower()} {d.day}{sfx}"


def week(start: date, entry, n: int = 7) -> str:
    """A SpotHopper-style specials list over n days: entry(day) -> the day's text ('' for none)."""
    out = ["specials"]
    for i in range(n):
        d = start + timedelta(days=i)
        e = entry(d)
        if e:
            out.append(f"{head(d)} {e}")
    return " ".join(out) + " book a party"


def wine30(d: date) -> str:
    w = "12:00 pm - 06:00 pm" if d.weekday() == 6 else "04:00 pm - 06:00 pm"
    return f"daily happy hour $30 bottle of wine, $1.50 oysters & $10 flatbreads {w}"


def with_toggle(name, value, fn):
    old = os.environ.get(name)
    os.environ[name] = value
    try:
        return fn()
    finally:
        if old is None:
            os.environ.pop(name)
        else:
            os.environ[name] = old


# ---------------------------------------------------------------------------------------------------- pure reader
def test_heads_read_widget_numeric_and_calendar_dates():
    hs = dated.heads("wednesday november 25th lunch special. monday 11.23.26 soup tuesday, march 22, 2022 trivia "
                     "monday 1.5 oysters", T)
    got = [(h["said"], h["date"]) for h in hs]
    assert ("wednesday november 25th", date(2026, 11, 25)) in got
    assert ("monday 11.23.26", date(2026, 11, 23)) in got
    assert ("tuesday, march 22, 2022", date(2022, 3, 22)) in got
    assert not any("1.5" in s for s, _ in got)           # a price after a weekday is not a date


def test_context_dated_standing_and_past():
    text = week(T, wine30)
    assert dated.context("daily happy hour $30 bottle of wine", text, T)["kind"] == "dated"
    std = "happy hour monday to friday 4-7pm: $5 drafts and $6 wells at the bar. " + text
    assert dated.context("happy hour monday to friday 4-7pm: $5 drafts", std, T)["kind"] == "standing"
    cal = ("events sweet science fri - yay drink specials $4 mixed drinks $7 frozen drinks friday, february 17, 2023 "
           "8:00 pm view event trivia tuesday, february 14, 2023 7:00 pm view event")
    ctx = dated.context("fri - yay drink specials $4 mixed drinks $7 frozen drinks", cal, T)
    assert ctx["kind"] == "dated" and ctx["past"]
    assert dated.past_only("fri - yay drink specials $4 mixed drinks $7 frozen drinks", cal, T) == "2023-02-17"


def test_past_only_spares_a_standing_mention_and_an_inline_date():
    # the offer named in a standing weekly list: its old event entries do not make it past-only (Rullo's NFL HH)
    text = ("we have great events every week! sunday 12-4 p.m.: nfl happy hour - games on the big screen, queso & "
            "more! sunday 9:30 p.m.: karaoke wednesday 8 p.m.: trivia monthly short story club we also have film "
            "screenings, bands, talent showcases and dj nights. view event jan 26 sunday football happy hour sunday, january 26, 2025 12:00 pm 4:00 pm nfl happy hour 12-4 "
            "p.m.: $10 bloody marys, $8 micheladas view event")
    assert dated.past_only("nfl happy hour 12-4 p.m.: $10 bloody marys, $8 micheladas", text, T) is None
    # a date inside another entry's sentence opens no entry (Rivercrest's burger every Monday)
    text = ("one time only deal: buy one draft beer, get the second for 5 cents only on friday, april 7th, 2023 late "
            "night happy hour biscuit sliders $29 bottomless brunch burger & beer for $18 every monday music bingo")
    assert dated.context("burger & beer for $18 every monday", text, T)["kind"] == "standing"


def test_page_only_past_and_template_urls():
    old = " ".join(f"tacos & tequila tuesdays {d} 6:00 pm" for d in
                   ("tuesday, november 14, 2023", "tuesday, december 5, 2023", "tuesday, february 6, 2024"))
    assert dated.page_only_past(old, T) == "2024-02-06"
    assert dated.page_only_past(week(T, wine30), T) is None
    assert siblings.template_url("https://www.tenzannewyork.net/{{offerFinance.learnMoreCta.href}}")
    assert siblings.template_url("https://x.test/%7B%7Bcta%7D%7D")
    assert not siblings.template_url("https://x.test/menu")


def test_unrelated_page_is_conservative():
    spam = ("situs slot gacor hari ini maxwin, daftar slot online terpercaya, deposit pulsa, togel casino poker "
            "jackpot bandar betting slot gacor") * 8
    assert siblings.unrelated_page(spam, "Tenzan")
    # the venue's name, or a page that is mostly food words, is never flagged
    assert not siblings.unrelated_page(spam + " tenzan sushi", "Tenzan")
    food = ("menu lunch dinner sushi rolls happy hour beer wine cocktails specials " * 20) + spam
    assert not siblings.unrelated_page(food, "Tenzan")


def test_standing_cover_reads_a_happy_hour_in_other_words():
    home = "lucky's cocktail lounge happy hour tue-sun 4-7pm (all day monday) $5 beers live dj"
    deal = {"deal_type": "happy_hour", "start_time": "16:00", "end_time": "19:00", "price": None, "items": "[]",
            "days": [4]}
    assert dated.standing_cover(deal, home, T)
    assert not dated.standing_cover(dict(deal, start_time="17:00"), home, T)           # another window
    assert not dated.standing_cover(dict(deal, price=5.0), home, T)                   # a priced row needs its prices
    assert not dated.standing_cover(dict(deal, days=[0]), "happy hour tue-sun 4-7pm", T)   # Monday is not covered
    # (review of #68) a row naming its own item or promotion is not a plain happy hour
    wild = dict(deal, days=[2], start_time="16:00", end_time="17:00",
                title="Wild Wednesday happy hour 4-5pm: half-dozen wild oysters get a bonus oyster",
                items='[{"name": "half-dozen wild oysters with bonus oyster", "price": null}]')
    assert not dated.standing_cover(wild, "happy hour menu (mon-thu, 4-5pm, at both bars)", T)
    assert dated.standing_cover(dict(deal, title="Friday happy hour 4-7pm"), home, T)


def test_today_block_is_read_only_with_blocks():
    text = ("reviews ... specials beer $6.00 - select beers 12:00 pm - 07:00 pm all specials newsletter location 184 "
            "kent ave hours fri, sat 12:00 pm - 11:00 pm")
    new = {"days": None, "start_time": "12:00", "end_time": "19:00", "quote": "beer $6.00 - select beers 12:00 pm - 07:00 pm"}
    assert dated.context(new["quote"], text, T)["kind"] == "standing"          # without blocks=True: not read
    assert dated.context(new["quote"], text, T, blocks=True)["kind"] == "dated"


# ---------------------------------------------------------------------------------------------------- DB fixtures
def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/1', 'Wine Thirty', 'wine thirty', 'bar', ?, ?, ?, 'https://w.test/', 'osm')",
                (LAT, LON, store.cell_of(LAT, LON)))
    con.commit()
    return con


def add_deal(con, did, url, quote, title, days=None, start=None, end=None, price=None, items=None, deal_type="special"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, price, "
                "trust, status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, ?, ?, ?, "
                "?, ?, 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01')",
                (did, title, json.dumps(items or []), deal_type, json.dumps(days) if days else None, start, end, price))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'w.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, quote))
    con.commit()


def test_expiring_past_dated_rows_are_not_served():
    con = fresh_db()
    add_deal(con, "d1", "https://w.test/events", "fri - yay drink specials $4 mixed drinks", "$4 mixed drinks Fridays",
             days=[4])
    con.execute("INSERT INTO deal_tier (deal_id, tier, reasons, page_checked, src, rule_v) VALUES ('d1', 'stated', '', ?, "
                "'page', 9)", (store.now_iso(),))
    now = store.now_iso()
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, misses, first_miss_at) VALUES ('d1', "
                "'https://w.test/events', 'expiring', 1, ?)", (now,))
    cal = ("events fri - yay drink specials $4 mixed drinks $7 frozen drinks friday, february 17, 2023 8:00 pm "
           "trivia tuesday, february 14, 2023 7:00 pm")
    p = {"deal_id": "d1", "quote": "fri - yay drink specials $4 mixed drinks", "page_text": cal, "at": now}
    assert refresh.past_lead(con, p, now)
    con.commit()
    assert tiers.load(con, ["d1"])["d1"]["tier"] == "unserved"
    assert with_toggle("ATLAS_DATED_EXPIRING", "0", lambda: tiers.load(con, ["d1"])["d1"]["tier"]) == "stated"
    # a standing page: not marked
    p2 = dict(p, page_text="happy hour every friday: fri - yay drink specials $4 mixed drinks 4-7pm")
    assert not refresh.past_lead(con, dict(p2, deal_id="d2"), now)


def test_sibling_decide_skips_archives_and_keeps_a_standing_statement():
    con = fresh_db()
    q = "friday happy hour 4-7pm with $5 drafts and dj from 8pm, october 4, 2024"
    add_deal(con, "d1", "https://w.test/events/friday", q, "Friday happy hour 4-7pm", days=[4], start="16:00", end="19:00",
             deal_type="happy_hour")
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id='d1'").fetchone())
    archive = siblings.page_of(" ".join(f"friday happy hour 4-7pm with $5 drafts and dj from 8pm {x} 6:00 pm view event"
                                        for x in ("friday, october 4, 2024", "friday, october 11, 2024"))
                               + " " + "lucky's cocktail lounge events and parties " * 30)
    home = siblings.page_of("wine thirty cocktail lounge happy hour tue-sun 4-7pm (all day monday) " +
                            "drinks dancing and late night bites in bed stuy " * 30)
    pages = [({"url": "https://w.test/events-calendar/taco", "outcome": "unchanged_hash"}, "snapshot", archive),
             ({"url": "https://w.test/", "outcome": "unchanged_hash"}, "snapshot", home)]
    dec = refresh.sibling_decide(con, d, q, pages, [], T)
    assert dec and dec["kind"] == "found" and dec["cand"]["url"] == "https://w.test/" and dec["how"] == "standing"
    # off: the archive's quote match keeps it, as before
    dec = with_toggle("ATLAS_DATED_SIBLINGS", "0", lambda: refresh.sibling_decide(con, d, q, pages, [], T))
    assert dec is None or dec["cand"]["url"] != "https://w.test/" or dec["how"] != "standing"
    # a template placeholder URL is never a sibling
    bad = [({"url": "https://w.test/{{offerFinance.learnMoreCta.href}}", "outcome": "unchanged_hash"}, "snapshot", home)]
    assert refresh.sibling_decide(con, d, q, bad, [], T) is None


def test_unrelated_cited_page_flags_and_caps_never_retires():
    con = fresh_db()
    add_deal(con, "d1", "https://w.test/menu", "gyoza $8", "$8 gyoza", price=8.0)
    con.execute("INSERT INTO deal_tier (deal_id, tier, reasons, page_checked, src, rule_v) VALUES ('d1', 'confirmed', '', "
                "?, 'page', 9)", (store.now_iso(),))
    res = {"deals": {"unread": 0}}
    refresh.unrelated_flag(con, [{"deal_id": "d1"}], "https://w.test/menu", "h1", "unrelated page", store.now_iso(), res)
    refresh.unrelated_flag(con, [{"deal_id": "d1"}], "https://w.test/menu", "h1", "unrelated page", store.now_iso(), res)
    assert tuple(con.execute("SELECT tier, reasons FROM deal_tier WHERE deal_id='d1'").fetchone()) == ("stated", "page_unrelated")
    assert con.execute("SELECT COUNT(*) FROM deal_change WHERE old_deal_id='d1' AND status='flagged'").fetchone()[0] == 1
    assert con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0] == "active"
    assert res["deals"]["unread"] == 2


def test_decision_pages_keep_full_text_once_and_survive_relocation():
    con = fresh_db()
    big = "specials " + "x" * 30000 + " the end of the page"
    n = refresh.keep_pages(con, "d1", "2026-11-25T16:00:00+00:00", "retired",
                           [("https://w.test/", "cited", big), ("https://w.test/specials", "sibling", "happy hour " * 80)])
    n += refresh.keep_pages(con, "d2", "2026-11-25T16:00:01+00:00", "repointed", [("https://w.test/", "cited", big)])
    assert n == 3
    rows = con.execute("SELECT deal_id, kind, role, hash, chars FROM decision_page ORDER BY deal_id, role").fetchall()
    assert len(rows) == 3 and rows[0]["hash"] == rows[2]["hash"]                    # one page, stored once
    assert con.execute("SELECT COUNT(*) FROM page_snapshot").fetchone()[0] == 2
    assert lineage.snapshot_text(con, rows[0]["hash"]).endswith("the end of the page")   # the whole page, not an excerpt
    assert lineage.drop_unreferenced(con, [rows[0]["hash"]]) == 0
    # (review of #68) fields=full debug shows them: lineage.decisions_for
    dp = lineage.decisions_for(con, ["d1", "d2", "nope"])
    assert {x["role"] for x in dp["d1"]} == {"cited", "sibling"} and dp["d2"][0]["kind"] == "repointed" and "nope" not in dp
    assert with_toggle("ATLAS_DECISION_PAGES", "0", lambda: (setattr(refresh, "DECISION_PAGES", False),
                                                             refresh.keep_pages(con, "d3", "t", "retired",
                                                                                [("u", "cited", "text")]))[1]) == 0
    refresh.DECISION_PAGES = True


# ---------------------------------------------------------------------------------------------------- one morning
class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body is not None else lf.httpx.Response(404)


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


FILL = ("<p>Our bartenders love trying new recipes and are strict on quality. We hope this shows in every glass. The "
        "back room seats forty for birthdays and office parties, with a host and a custom menu. Ask about weekday "
        "availability and our seasonal cocktail list, which changes with the market every few weeks.</p>") * 2


def test_a_gone_offer_restated_on_the_home_page_is_kept_with_its_pages_on_file():
    con = fresh_db()
    q = "friday happy hour 4-7pm with $5 drafts, october 4, 2024"
    add_deal(con, "d1", "https://w.test/events/friday", q, "Friday happy hour 4-7pm", days=[4], start="16:00", end="19:00",
             deal_type="happy_hour")
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, changes, norm_v) VALUES "
                "('https://w.test/', 'venue', 'node/1', 'unchanged_hash', ?, 20, 1, 0, 1)", (store.now_iso(),))
    con.commit()
    site = Site({"/events/friday": f"<html><body><h1>Events</h1><p>No events listed.</p>{FILL}</body></html>",
                 "/": f"<html><body><h1>Wine Thirty</h1><p>Happy hour Tue-Sun 4-7pm (all day Monday)</p>{FILL}"
                      f"<p>12 W 30th St, New York, NY 10001</p></body></html>"})
    refresh.ask_verdicts = lambda venue, url, rows, text, kind, today: (
        {r["deal_id"]: {"verdict": "gone", "quote": "", "note": "test", "new": None} for r in rows}, {"cost_usd": 0.0})
    discover._extract_rows = lambda snips, *a, **k: ([], {"cost_usd": 0.0})
    with_site(site, lambda: refresh.run(due_only=False))
    then = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()
    with_site(site, lambda: refresh.run(due_only=False))
    st = con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0]
    r = con.execute("SELECT url, how FROM deal_refresh WHERE deal_id='d1'").fetchone()
    assert st == "active" and r[1] == "sibling:standing" and r[0] == "https://w.test/", (st, tuple(r))
    kinds = {(x[0], x[1]) for x in con.execute("SELECT kind, role FROM decision_page WHERE deal_id='d1'")}
    assert kinds == {("repointed", "cited"), ("repointed", "sibling")}, kinds


# ---------------------------------------------------------------------------------------------------- review of #68
def test_review78_a_dated_list_never_narrows_days_to_the_titles_weekday():
    # (review of #78) without the calendar rule's `_cal_days`, schedule_check cut a Mon-Fri row on a day-by-day list
    # to the one weekday its title (written from one day's entry) names: "Happy hour 4-8pm Fridays" Mon-Fri -> Fri
    page = week(T, lambda x: "happy hour 4-8pm $5 wells 04:00 pm - 08:00 pm" if x.weekday() < 5 else
                "brunch $20 bottomless 10:00 am - 02:00 pm")
    d = {"title": "Happy hour 4-8pm Fridays", "summary": "", "items": [], "days": [0, 1, 2, 3, 4],
         "start_time": "16:00", "end_time": "20:00", "scope": "venue", "_today": T.isoformat(), "deal_type": "happy_hour"}
    ev = [{"url": "https://w.test/specials", "kind": "venue_site", "quote": "happy hour 4-8pm $5 wells",
           "_text": page, "page_confirmed": True, "match": True}]
    notes = discover.reconcile(d, ev)
    assert d["days"] == [0, 1, 2, 3, 4], (d["days"], notes)
    assert d.get("_cal_days"), notes
    # the guard itself: without the mark the title's weekday narrows, with it the days stay
    d2 = {"title": "Happy hour 4-8pm Fridays", "summary": "", "days": [0, 1, 2, 3, 4], "_markers": []}
    discover.schedule_check(d2, "happy hour 4-8pm $5 wells")
    assert d2["days"] == [4], d2["days"]
    d3 = dict(d2, days=[0, 1, 2, 3, 4], _cal_days=True, _markers=[])
    discover.schedule_check(d3, "happy hour 4-8pm $5 wells")
    assert d3["days"] == [0, 1, 2, 3, 4], d3["days"]


def test_review68_past_only_reads_ranges_and_recurrence():
    # a range's end, not its start, says whether the entry has passed
    assert dated.past_only("50% off food & beverage purchase", "member perks mon, nov 2 - sun, nov 29 50% off food & "
                           "beverage purchase for silver members", T) is None
    assert dated.past_only("free boneless wings weekly", "deals thursday 9/13/26 - 1/10/27 free boneless wings weekly "
                           "with any order", T) is None
    # a recurring line under an instance's or a post's date is a standing series (the page is no archive)
    page = ("events tuesday november 24th trivia 8pm saturday november 28th dj night "
            "thursday, november 19, 2026 trivia thursdays $5 pints during trivia every thursday 7pm-9pm")
    assert dated.past_only("$5 pints during trivia every thursday 7pm-9pm", page, T) is None
    # ... but the sibling gate (series_ok=False) does not keep a row on a recurrence under a passed date
    assert dated.past_only("$5 pints during trivia every thursday 7pm-9pm", page, T, series_ok=False) == "2026-11-19"
    # a one-off past event still is past-only
    one = "events industry night! monday, november 9, 2026 4:00 pm $5 beers for service industry staff"
    assert dated.past_only("industry night! $5 beers for service industry staff", one, T)


if __name__ == "__main__":
    fns =[v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("PASS", fn.__name__)
            ok += 1
        except Exception:
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print(f"{ok}/{len(fns)} passed")
    sys.exit(0 if ok == len(fns) else 1)
