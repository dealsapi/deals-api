#!/usr/bin/env python3
"""Recovering held and refused page-set offers (2026-11-29; atlas/page_set.py admit_of / rewrite_rule / cleaner and
matcher fixes, atlas/page_set_replay.py, atlas/overrides.py same-terms inheritance; docs/DECISIONS.md "Recovering
held and refused page-set offers").

Offline (a socket guard), invented venues, temp DBs, fixed dates; the model is never called (fake answers).

    .venv/bin/python tests/atlas/test_page_set_recover.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_recover_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_PAGE_SET", None)
os.environ.pop("ATLAS_PAGE_SET_ADMIT", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, overrides, page_set as P, page_set_replay as R, refresh, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
P.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))
R.ask_second = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))

URL = "https://lantern.test/specials"
NOW = "2026-03-10T15:00:00+00:00"
TODAY = "2026-03-10"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu.</p><p>Our bartenders pour local beers and natural wines, and "
        "the patio opens when the weather turns warm.</p>")
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
        "<p>$5 drafts, $7 margaritas</p><h2>Specials</h2><p>Saint Patrick's supper March 17 5pm - 10pm</p>"
        "<p>three courses $55 per person</p><h2>Everyday specials</h2><p>2 large plain pizzas $17.50</p>"
        "<p>Sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3</p><p>Lunch fixe open - 4 pm daily $ 25 ++ per person</p>"
        "<p>Whiskey wednesday - 2-for-1 5pm - 7pm</p><p>Half off wine bottles | all day</p>"
        "<p>Half off two-handed sandwiches until 3pm</p><p>$6 margaritas all day</p><h2>Menu</h2>"
        "<p>Cheeseburger $14</p>" + FILL + "</main></body></html>")
_n = [0]


def offer(label, items, windows, quotes, kind="day_special", deal_type="special", **kw):
    return {"label": label, "kind": kind, "deal_type": deal_type,
            "items": [{"name": n, "price": p, "regular_price": kw.get("reg")} for n, p in items],
            "windows": [{"days": d, "start": s, "end": e} for d, s, e in windows], "valid_from": kw.get("vf"),
            "valid_to": kw.get("vt"), "gates": [], "conditions": None, "locations": [], "quotes": quotes}


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Brass Lantern', 'brass lantern', 'bar', 40.7845, -73.9775, ?, 'https://lantern.test/', "
                "'442 Amsterdam Ave', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.commit()
    return con


def add_deal(con, did, title, items, days, st, en, quote, status="active", url=URL):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'special', ?, ?, "
                "?, 'confirmed', ?, '2026-03-01', '2026-03-01', '2026-03-01')",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]),
                 json.dumps(days) if days is not None else None, st, en, status))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'lantern.test', 'venue_site', ?, 1, '2026-03-01')", (did, url, quote))
    con.commit()


def idx_of(html=PAGE):
    return P.page_index(P.page_blocks(html))


def clean(o, html=PAGE):
    c, why = P.clean_offer(o, idx_of(html))
    assert c is not None, why
    return c


# ------------------------------------------------------------------------------------------------ item 2: admission
def test_admission_needs_evidence_in_the_offers_own_lines():
    idx = idx_of()
    dated = clean(offer("Saint Patrick's supper $55", [("three courses", 55)], [(None, "17:00", "22:00")],
                        ["saint patrick's supper march 17 5pm - 10pm", "three courses $55 per person"],
                        vf="2026-03-17", vt="2026-03-17"))
    assert "dated" in P.offer_evidence(dated, idx, TODAY)
    # (B-prime) "dated" no longer admits by default (holiday / event menus: 3 of 15 right in the blind A/B)
    assert P.admit_of(dated, idx, TODAY) is None
    saved = P.NEW_SIGNALS
    P.NEW_SIGNALS = {"dated", "window", "saving", "happy_hour"}
    try:
        assert P.admit_of(dated, idx, TODAY) == {"rewrite": False, "evidence": ["dated"]}   # (its window: dated)
    finally:
        P.NEW_SIGNALS = saved
    # over: no evidence of a current offer (and ingest refuses it as expired anyway)
    assert "dated" not in P.offer_evidence(dated, idx, "2026-03-18")
    window = clean(offer("Sliders $8 for 1, $15 for 3", [("1 slider", 8), ("3 sliders", 15)], [([6], "12:00", "23:00")],
                         ["sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3"]))
    assert P.offer_evidence(window, idx, TODAY) == ["window"]
    hh = clean(offer("$5 drafts", [("drafts", 5)], [([0, 1, 2, 3], "16:00", "18:00")],
                     ["monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"], kind="happy_hour"))
    assert "happy_hour" in P.offer_evidence(hh, idx, TODAY) and "window" in P.offer_evidence(hh, idx, TODAY)
    saving = {"label": "x", "items": [{"name": "wings", "price": 8, "regular_price": 12}], "windows": [],
              "quotes": ["wings 8 (reg 12)"]}
    assert P.offer_evidence(saving, None, TODAY) == ["saving"]
    # a bundle under an "everyday specials" heading is NOT evidence (menu lines and offers alike, labelled set)
    bundle = clean(offer("2 large plain pizzas $17.50", [("2 large plain pizzas", 17.5)], [(None, None, None)],
                         ["everyday specials", "2 large plain pizzas $17.50"], kind="bundle"))
    assert P.offer_evidence(bundle, idx, TODAY) == [] and P.admit_of(bundle, idx, TODAY) is None
    # a free item with a purchase is not a "saving" here (ingest's own free_with_purchase rule judges it)
    free = {"label": "free cocktail", "items": [{"name": "cocktail", "price": 0}], "windows": [],
            "quotes": ["all rodeo long get a complimentary cocktail when you order a brisket grilled cheese!"]}
    assert P.offer_evidence(free, None, TODAY) == []
    # "happy hour" somewhere in a long block, not before the offer's own price: no
    far = {"label": "bbq platter $36", "items": [{"name": "bbq platter", "price": 36}], "windows": [],
           "quotes": ["tuesday: misfit bbq platter $36 happy hour: daily 3pm - 6pm wednesday: bourbon street pasta $26"]}
    assert "happy_hour" not in P.offer_evidence(far, None, TODAY)


def test_prices_must_stand_in_their_own_quotes():
    assert P.prices_in_quotes({"items": [{"name": "x", "price": 25.9}], "quotes": ["starting at just $25.9 per guest"]})
    assert P.prices_in_quotes({"items": [{"name": "x", "price": 8.0}], "quotes": ["sun 8.00 for 1"]})
    # "$ 25 ++" does not state $5
    assert not P.prices_in_quotes({"items": [{"name": "x", "price": 25}, {"name": "y", "price": 5}],
                                   "quotes": ["lunch fixe open - 4 pm daily $ 25 ++ per person"]})
    assert P.prices_in_quotes({"items": [{"name": "kids", "price": 0}], "quotes": ["kids eat free tuesday"]})
    assert not P.prices_in_quotes({"items": [{"name": "kids", "price": 0}], "quotes": ["kids menu tuesday"]})


def test_ingest_honours_the_admission_note_only_on_the_page_set_key():
    assert discover.ps_admit_of("pageset:https://x.test/", {"_ps_admit": {"rewrite": True}}) == {"rewrite": True}
    assert discover.ps_admit_of("sweep:cell", {"_ps_admit": {"rewrite": True}}) == {}
    assert discover.ps_admit_of("pageset:https://x.test/", {}) == {}
    assert "menu_price" in discover.PS_NEW_OVERRIDABLE and "trivial" not in discover.PS_REWRITE_OVERRIDABLE
    assert "upsell" not in discover.PS_REWRITE_OVERRIDABLE
    # the job is store-only; with a second look it may call the model, still with no socket of its own
    from types import SimpleNamespace as ns
    from dealfinder.atlas import jobs
    assert jobs.store_only_job(ns(cmd="page-set-replay", second_look=False, second_look_only=False)) == "page-set-replay"
    assert jobs.store_only_job(ns(cmd="page-set-replay", second_look=True, second_look_only=False)) == \
        "page-set-replay --second-look"
    assert jobs.store_only_job(ns(cmd="page-set-replay", second_look=False, second_look_only=True)) == \
        "page-set-replay --second-look"


def test_a_dated_offer_ingest_called_a_menu_price_is_stored_and_a_bundle_is_not():
    con = fresh()
    sup = offer("Saint Patrick's supper $55", [("three course supper", 55)], [(None, "17:00", "22:00")],
                ["saint patrick's supper march 17 5pm - 10pm", "three courses $55 per person"],
                kind="set_menu", deal_type="price_point", vf="2026-03-17", vt="2026-03-17")
    bun = offer("2 large plain pizzas $17.50", [("2 large plain pizzas", 17.5)], [(None, None, None)],
                ["everyday specials", "2 large plain pizzas $17.50"], kind="bundle", deal_type="bundle")
    cs = P.clean_set({"offers": [sup, bun]}, P.page_blocks(PAGE))["offers"]
    assert len(cs) == 2, cs
    venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}

    def run(admit_on):
        P.ADMIT_ON = admit_on
        try:
            ds = P.reconcile(con, URL, "node/1", cs, [], NOW, venues, page_idx=idx_of())
            res = {"deals": {"confirmed": {}, "expired": 0}}
            return P.apply(con, URL, "node/1", cs, ds, raw=PAGE, page_text=None, page_hash="h", now=NOW, today=TODAY,
                           res=res, rows=[])
        finally:
            P.ADMIT_ON = True
    before = run(False)
    assert before["counts"].get("new_stored", 0) == 0, before        # #81's rules: both refused by ingest
    # default signals (none since the review of #87): the one-date supper is not admitted either
    dflt = run(True)
    assert dflt["counts"].get("new_stored", 0) == 0, dflt
    saved = P.NEW_SIGNALS
    P.NEW_SIGNALS = {"dated"}
    try:
        after = run(True)
    finally:
        P.NEW_SIGNALS = saved
    out = {r["deal_id"]: r.get("outcome") for r in after["results"]}
    stored = [k for k, v in out.items() if str(v).startswith("stored")]
    assert len(stored) == 1 and "page-set rule" in out[stored[0]], out
    t = con.execute("SELECT title FROM deals WHERE deal_id=?", (stored[0],)).fetchone()[0]
    assert "supper" in t.lower(), t
    # a window admits only an offer with no dates
    win = clean(offer("Sliders $8 for 1, $15 for 3", [("1 slider", 8), ("3 sliders", 15)], [([6], "12:00", "23:00")],
                      ["sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3"]))
    # (review of #87) no signal admits a new offer by default ("window": 8 of 15 right on the fresh confirmation)
    assert P.NEW_SIGNALS == set() and P.admit_of(win, idx_of(), TODAY) is None
    saved = P.NEW_SIGNALS
    P.NEW_SIGNALS = {"window"}
    try:
        assert P.admit_of(win, idx_of(), TODAY) == {"rewrite": False, "evidence": ["window"]}
        assert P.admit_of(dict(win, valid_from="2026-03-15", valid_to="2026-03-15"), idx_of(), TODAY) is None
    finally:
        P.NEW_SIGNALS = saved


# ------------------------------------------------------------------------------------------------ item 1: rewrites
def test_rewrite_rule_splits_swaps_expires_past_dates_and_refuses_lost_terms():
    idx = idx_of()
    row = {"deal_id": "a", "title": "Lucky hour 5-8pm: chef-driven bites and cocktails", "items": "[]",
           "r_quote": "lucky hour indulge in a curated menu of chef-driven bites"}
    brunch = {"label": "Endless Sunday brunch $65", "items": [{"name": "endless brunch", "price": 65}],
              "windows": [{"days": [6], "start": "10:30", "end": "16:00"}], "quotes": ["endless sunday brunch $65"]}
    assert P.swapped(brunch, row) and P.rewrite_rule(brunch, row, [], idx, TODAY)["action"] == "split"
    # the same terms worded otherwise are not a swap
    r2 = {"deal_id": "b", "title": "Bar-area happy hour 9pm-close: half-price appetizers", "items": "[]", "r_quote": ""}
    o2 = {"label": "Happy hour: half-price appetizers and more", "items": [], "windows": [], "quotes": ["x"]}
    assert not P.swapped(o2, r2)
    past = {"label": "$6 well drinks", "items": [{"name": "well drinks", "price": 6}], "valid_from": "2026-03-04",
            "valid_to": "2026-03-04", "windows": [{"days": [2], "start": "22:00", "end": "00:00"}],
            "quotes": ["wednesday march 4: $6 well drinks"]}
    wr = {"deal_id": "c", "title": "$6 well drinks 10pm-midnight", "items": json.dumps([{"name": "well drinks", "price": 6}]),
          "r_quote": "$6 well drinks"}
    assert P.rewrite_rule(past, wr, [{"days": None, "start": "22:00", "end": "00:00"}], idx, TODAY)["action"] == "expire"
    # (review of #87) an end date its lines do not state does not expire the row
    assert P.rewrite_rule(dict(past, quotes=["$6 well drinks"]), wr, [{"days": None, "start": "22:00", "end": "00:00"}],
                          idx, TODAY)["action"] != "expire"
    assert P.date_quoted("2026-11-30", ["enjoy 2/$12 medium drinks from 11/23-11/30"])
    assert P.date_quoted("2026-11-28", ["valid november 23-28"]) and P.date_quoted("2026-02-11", ["through feb 11th"])
    assert not P.date_quoted("2026-11-03", ["$11/3 drinks"]) and not P.date_quoted("2026-03-04", ["march 14"])
    assert P.date_quoted("2026-10-31", ["october 2026 lunch specials 1 for $10.95"])
    assert P.date_quoted("2026-11-26", ["our fall weeknight specials will end at thanksgiving"])
    assert not P.date_quoted("2026-11-19", ["our fall weeknight specials will end at thanksgiving"])
    assert P.date_quoted("2024-02-22", ["national margarita day: $8 flavored margaritas"])
    # one past week's showing of a weekly offer does not expire the weekly row; a dated one-off row does
    trivia = {"label": "$5 select beers at trivia", "items": [{"name": "select beers", "price": 5}],
              "valid_from": "2026-03-04", "valid_to": "2026-03-04", "windows": [{"days": [2], "start": "19:00",
                                                                                 "end": "21:00"}],
              "quotes": ["wednesday trivia - $5 select beers", "mar 4 2026"]}
    weekly = {"deal_id": "t", "title": "$5 select beers on Wednesdays", "items": json.dumps([{"name": "select beers",
                                                                                              "price": 5}]),
              "r_quote": "wednesday trivia - $5 select beers"}
    assert P.recent_instance(trivia, weekly, [{"days": [2], "start": None, "end": None}], TODAY)
    assert P.rewrite_rule(trivia, weekly, [{"days": [2], "start": None, "end": None}], idx, TODAY)["action"] != "expire"
    once = dict(weekly, title="$5 select beers at trivia, Wednesday March 4")
    assert P.rewrite_rule(trivia, once, [{"days": [2], "start": None, "end": None}], idx, TODAY)["action"] == "expire"
    old_ev = dict(trivia, valid_from="2025-03-05", valid_to="2025-03-05", quotes=["wednesday trivia - $5 select beers",
                                                                                  "mar 5 2025"])
    assert P.rewrite_rule(old_ev, weekly, [{"days": [2], "start": None, "end": None}], idx, TODAY)["action"] == "expire"
    tue = {"deal_id": "d", "title": "Tuesday: $4 all beers", "items": json.dumps([{"name": "beers", "price": 4}]),
           "r_quote": "tuesday $4 all beers"}
    nodays = {"label": "$4 all beers", "items": [{"name": "all beers", "price": 4}],
              "windows": [{"days": None, "start": None, "end": None}], "quotes": ["$4 all beers"]}
    got = P.rewrite_rule(nodays, tue, [{"days": [1], "start": None, "end": None}], idx, TODAY)
    assert got["action"] == "refuse" and "days" in got["why"], got
    # a policy refusal stays a refusal; a menu-price refusal of a checked rewrite does not
    ok = {"label": "$4 all beers", "items": [{"name": "all beers", "price": 4}],
          "windows": [{"days": [1], "start": None, "end": None}], "quotes": ["tuesday $4 all beers"]}
    assert P.rewrite_rule(ok, tue, [{"days": [1], "start": None, "end": None}], idx, TODAY,
                          "not_a_deal=1,not_a_deal:preorder=1")["action"] == "refuse"
    assert P.rewrite_rule(ok, tue, [{"days": [1], "start": None, "end": None}], idx, TODAY,
                          "no_basis=1,no_basis:menu_price=1")["action"] == "rewrite"
    assert P.refusal_kind("no_basis=1,no_basis:standing_combo=1") == "standing_combo"
    # the convergence hash takes windows with and without hours
    two = {"label": "x", "items": [], "windows": [{"days": [1], "start": None, "end": None},
                                                  {"days": [1], "start": "16:00", "end": "18:00"}], "quotes": ["q"]}
    assert P.offer_hash(two) == P.offer_hash(dict(two, windows=list(reversed(two["windows"]))))
    assert P.refusal_kind("chain=1") == "chain"


def test_a_swapped_match_is_an_absence_and_a_new_offer():
    con = fresh()
    add_deal(con, "lucky", "Lucky hour: chef-driven bites and cocktails", [], [1, 2, 3, 6], "17:00", "20:00",
             "whiskey wednesday - 2-for-1 5pm - 7pm")
    rows = P.page_rows(con, URL)
    o = clean(offer("2-for-1 sliders", [("1 slider", 8), ("3 sliders", 15)], [([6], "12:00", "23:00")],
                    ["sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3", "whiskey wednesday - 2-for-1 5pm - 7pm"]))
    venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}
    ds = P.reconcile(con, URL, "node/1", [o], rows, NOW, venues, page_idx=idx_of())
    acts = sorted(d["action"] for d in ds)
    assert acts == ["absent", "new"], ds


# ------------------------------------------------------------------------------------------------ item 3: mechanics
def test_month_words_are_whole_months_and_exception_dates_are_not_one_offs():
    assert not P._DATE_RX.search("$6 margaritas 8 martinis 10")
    assert P._DATE_RX.search("saturday nov 29 $20 bottomless brunch")
    assert P._one_off_dates("saturday nov 29 $20 bottomless brunch")
    assert not P._one_off_dates("happy hour specials are unavailable november 26 and 27. $5 well cocktails")
    assert not P._one_off_dates("happiest of hours monday-friday 3-5 pm, march 3 menu $5 wells")
    page = PAGE.replace("<p>Cheeseburger $14</p>", "<p>happy monday- friday 3pm-7pm hour $4 draft beer $6 margaritas 8</p>")
    c, why = P.clean_offer(offer("$4 drafts", [("draft beer", 4)], [([0, 1, 2, 3, 4], "15:00", "19:00")],
                                 ["happy monday- friday 3pm-7pm hour $4 draft beer $6 margaritas 8"], kind="happy_hour"),
                           idx_of(page))
    assert c is not None, why


def test_offers_of_different_things_under_one_heading_are_not_merged():
    a = offer("Half-price two-handed sandwiches", [("two-handed sandwiches", None)], [([2], None, None)],
              ["whiskey wednesday - 2-for-1 5pm - 7pm", "half off two-handed sandwiches until 3pm"], kind="discount")
    b = offer("Half-price wine bottles", [("wine bottles", None)], [([2], None, None)],
              ["whiskey wednesday - 2-for-1 5pm - 7pm", "half off wine bottles | all day"], kind="discount")
    got = P.clean_set({"offers": [a, b]}, P.page_blocks(PAGE))
    assert len(got["offers"]) == 2, got
    # the same offer listed twice is still one
    got = P.clean_set([{"offers": [b]}, {"offers": [dict(b, quotes=["half off wine bottles | all day"])]}],
                      P.page_blocks(PAGE))
    assert len(got["offers"]) == 1, got


def test_a_row_quoted_inside_another_offers_line_does_not_take_it():
    con = fresh()
    add_deal(con, "mon", "Monday whiskey night with fried chicken", [], [0], None, None, "whiskey wednesday - 2-for-1")
    add_deal(con, "wine", "Half-off wine bottles on Wednesdays", [], [2], None, None, "half off wine bottles on wednesday")
    rows = P.page_rows(con, URL)
    o = {"label": "Half-price wine bottles", "kind": "discount", "items": [{"name": "wine bottles", "price": None,
                                                                           "regular_price": None}],
         "windows": [{"days": [2], "start": None, "end": None}], "valid_from": None, "valid_to": None,
         "quotes": ["whiskey wednesday - 2-for-1 5pm - 7pm half off wine bottles"], "title": "Half-price wine bottles, Wed"}
    ws = {r["deal_id"]: P.row_windows(con, r) for r in rows}
    got, how, dup = P.match([o], rows, ws)
    assert got == {"wine": 0}, (got, how)


# ------------------------------------------------------------------------------------------------ item 3: second look
def test_second_look_releases_only_a_verbatim_priced_same_offer_and_collapses_duplicates():
    con = fresh()
    add_deal(con, "hold1", "Sliders $8 for 1, $15 for 3 on Sundays", [("1 slider", 8), ("3 sliders", 15)], [6], None,
             None, "sliders sun, 12pm-11pm")
    add_deal(con, "hold2", "$6 margaritas all day", [("margaritas", 6)], None, None, None, "$6 margaritas all day")
    add_deal(con, "hold3", "Trivia night", [], [2], "20:00", None, "trivia wednesdays")
    add_deal(con, "srv", "$6 margaritas, every day", [("margaritas", 6)], None, None, None, "$6 margaritas all day")
    for d in ("hold1", "hold2", "hold3"):
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at) VALUES "
                    "(?, ?, 'absent', ?, 1, ?, ?)", (d, URL, P.ABSENT_HOW, NOW, NOW))
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how) VALUES ('srv', ?, 'present', 'pageset')", (URL,))
    con.commit()
    rows = R.held_rows(con, URL)
    assert [r["deal_id"] for r in rows] == ["hold1", "hold2", "hold3"], rows
    ans = {"rows": [
        {"n": 1, "stated": True, "why": "on the page", "offer": offer(
            "Sliders $8 for 1, $15 for 3", [("1 slider", 8), ("3 sliders", 15)], [([6], "12:00", "23:00")],
            ["sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3"])},
        {"n": 2, "stated": True, "why": "on the page", "offer": offer(
            "$6 margaritas", [("margaritas", 6)], [(None, None, None)], ["$6 margaritas all day"])},
        {"n": 3, "stated": True, "why": "listed", "offer": offer(
            "Trivia night", [], [([2], "20:00", None)], ["trivia wednesdays at 8"])}]}
    ds = R.second_decide(con, URL, rows, ans, P.page_blocks(PAGE), TODAY)
    by = {d["deal_id"]: d for d in ds}
    assert by["hold1"]["action"] in ("confirm", "rewrite"), by["hold1"]
    assert by["hold2"]["action"] == "duplicate" and by["hold2"]["keep"] == "srv", by["hold2"]
    assert by["hold3"]["action"] == "held", by["hold3"]            # quote not on the page / no term
    saved = P.REWRITE_LIFT
    P.REWRITE_LIFT = {"chain", "basis", "trust"}      # the second look as measured (it is off by default)
    try:
        counts = R.second_apply(con, URL, rows, ds, raw=PAGE, now=NOW, today=TODAY)
    finally:
        P.REWRITE_LIFT = saved
    con.commit()
    assert counts.get("duplicate") == 1, counts
    assert con.execute("SELECT status FROM deals WHERE deal_id='hold2'").fetchone()[0] == "expired"
    assert con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='hold3'").fetchone()[0] == "absent"
    v = con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='hold1'").fetchone()[0]
    assert v == "present", v
    # "not stated" stays held
    ds = R.second_decide(con, URL, rows[:1], {"rows": [{"n": 1, "stated": False, "why": "gone", "offer": None}]},
                         P.page_blocks(PAGE), TODAY)
    assert ds[0]["action"] == "held"


def test_second_look_duplicates_are_the_same_things_and_other_cited_pages_are_read():
    srv = {"title": "$6 margaritas all day Tuesdays", "items": json.dumps([{"name": "margaritas", "price": 6}])}
    shot = {"label": "$6 shot of the day", "items": [{"name": "shot of the day", "price": 6}],
            "windows": [{"days": [4], "start": None, "end": None}], "quotes": ["$6 shot of the day"]}
    assert not R._dup_of(shot, srv, [{"days": [1], "start": None, "end": None}])     # "day" is not a shared thing
    hh = {"title": "Happy hour: $5 drafts, $7 wine, Mon-Fri 3-6pm",
          "items": json.dumps([{"name": "drafts", "price": 5}, {"name": "wine", "price": 7}])}
    more = {"label": "Happy hour: $5 drafts, $7 wine, $8 fries", "items": [
        {"name": "drafts", "price": 5}, {"name": "wine", "price": 7}, {"name": "fries", "price": 8}],
        "windows": [{"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "18:00"}], "quotes": ["x"]}
    assert R._dup_of(more, hh, [{"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "18:00"}])
    con = fresh()
    add_deal(con, "h", "$5 cans with happy hour", [("cans", 5)], [0], "16:00", "18:00", "happy hour mon 4-6pm")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('h', 'https://lantern.test/menu', 'lantern.test', 'venue_site', '$5 cans', 1, '2026-03-01')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('h', 'https://other.test/x', 'other.test', 'third_party', '$5 cans', 1, '2026-03-01')")
    con.commit()
    rows = P.page_rows(con, URL)
    assert R.other_cited(con, URL, rows) == ["https://lantern.test/menu"]


def test_b_prime_guards_things_apart_fold_and_confirm_windows():
    # different things at one price never match (the replay matched them one way, then the other)
    pizza = {"title": "Lunch: small plain pizza $7.99 with drink",
             "items": json.dumps([{"name": "small plain pizza", "price": 7.99}])}
    fingers = {"label": "Lunch: 5 piece chicken finger platter $7.99 with drink",
               "items": [{"name": "5 pieces chicken finger platter", "price": 7.99}]}
    assert P.things_apart(fingers, pizza)
    assert not P.things_apart({"label": "$8 small plain pizza", "items": []}, pizza)
    # a new offer a served row of the owner already carries folds into it (no second row)
    con = fresh()
    add_deal(con, "srv", "$6 margaritas all day", [("margaritas", 6)], None, None, None, "$6 margaritas all day")
    o = clean(offer("$6 margaritas", [("margaritas", 6)], [(None, None, None)], ["$6 margaritas all day"]))
    o2 = clean(offer("Sliders $8 for 1, $15 for 3", [("1 slider", 8), ("3 sliders", 15)], [([6], "12:00", "23:00")],
                     ["sliders sun, 12pm-11pm 8.00 for 1, 15.00 for 3"]))
    venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}
    # the same margaritas listed a second time (not merged by the cleaner): the row matches one, the other folds
    o_b = dict(o, label="$6 house margaritas", title="$6 house margaritas")
    rows = P.page_rows(con, URL)
    ds = P.reconcile(con, URL, "node/1", [o, o_b, o2], rows, NOW, venues, page_idx=idx_of())
    acts = sorted((d["action"], d.get("folded_into") or "") for d in ds if d.get("offer") is not None)
    assert ("new", "") in acts, acts                           # the sliders
    assert ("left", "srv") in acts, acts                       # the second margaritas folded into the served row
    assert sum(1 for a, _ in acts if a == "new") == 1, acts
    # (review of #87) never folded into a row this read rewrites to ANOTHER offer (Hubbard Grille: the $6 drinks
    # folded into the row being rewritten to the $6 appetizers, and were lost)
    con = fresh()
    add_deal(con, "combo", "Happy hour: $5 drafts, $7 margaritas, $8 sliders", [("drafts", 5), ("margaritas", 7),
                                                                              ("sliders", 8)], None, None, None,
             "$5 drafts, $7 margaritas")
    hh = clean(offer("$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)],
                     [([0, 1, 2, 3], "16:00", "18:00")], ["monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"],
                     kind="happy_hour"))
    sl = clean(offer("Sliders $8", [("sliders", 8)], [(None, None, None)], ["sliders sun, 12pm-11pm 8.00 for 1"]))
    rows = P.page_rows(con, URL)
    ds = P.reconcile(con, URL, "node/1", [hh, sl], rows, NOW, venues, page_idx=idx_of())
    by = {(d["action"], d.get("deal_id") or d.get("folded_into")) for d in ds}
    assert ("rewrite", "combo") in by, ds
    assert any(d["action"] == "new" and d["offer"] == 1 for d in ds), ds      # the sliders: a row of their own
    assert P.dup_of(sl, rows[0], P.row_windows(con, rows[0]))                 # (which the old fold took as a copy)
    # the second look is off unless asked for
    os.environ.pop("ATLAS_PAGE_SET_SECOND_LOOK", None)
    assert not R.second_look_on()
    from dealfinder.atlas import jobs
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = jobs.main(["page-set-replay", "--answers", str(TMP), "--dry-run", "--second-look"])
    assert rc == 2 and "second look is off" in buf.getvalue(), buf.getvalue()
    # an offer that states less of the schedule confirms a row without overwriting its windows
    con = fresh()
    add_deal(con, "hh", "$5 drafts, Mon-Thu 4-6pm", [("drafts", 5)], [0, 1, 2, 3], "16:00", "18:00",
             "$5 drafts, $7 margaritas")
    full = clean(offer("$5 drafts", [("drafts", 5)], [([0, 1, 2, 3], "16:00", "18:00")],
                       ["monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"], kind="happy_hour"))
    P.write_schedule(con, "hh", full)
    con.commit()
    less = dict(full, windows=[{"days": [0, 1, 2, 3], "start": None, "end": None}])
    rows = P.page_rows(con, URL)
    ds = P.reconcile(con, URL, "node/1", [less], rows, NOW, venues, page_idx=idx_of())
    assert [d["action"] for d in ds if d.get("deal_id") == "hh"] == ["confirm"], ds
    P.apply(con, URL, "node/1", [less], ds, raw=PAGE, page_text=None, page_hash="h", now=NOW, today=TODAY,
            res={"deals": {"confirmed": {}, "expired": 0}}, rows=rows)
    con.commit()
    w = con.execute("SELECT start_time, end_time FROM time_window WHERE deal_id='hh'").fetchall()
    assert [tuple(x) for x in w] == [("16:00", "18:00")], w


# ------------------------------------------------------------------------------------------------ item 5: replay
def _answer_file(d: Path, url: str, text: str, offers: list, at: str | None = None) -> None:
    import hashlib
    blocks = P.page_blocks(P.text_to_raw(text))
    ch = P.chunks(blocks)
    parts = [{"part_hash": hashlib.sha256(p.encode()).hexdigest(), "answer": {"offers": offers}} for p in ch["parts"]]
    d.mkdir(parents=True, exist_ok=True)
    (d / (hashlib.md5(url.encode()).hexdigest() + ".json")).write_text(json.dumps(
        {"url": url, "text_hash": hashlib.sha256(text.encode()).hexdigest(), "owner": "node/1", "today": TODAY,
         "status": "ok", "parts": parts, "skip_ids": [], "at": at}))


def test_replay_never_retires_a_held_row_and_is_idempotent():
    con = fresh()
    text = "the brass lantern\nhappy hour\nmonday - thursday 4pm - 6pm\n$5 drafts, $7 margaritas\n" \
           "lunch fixe open - 4 pm daily $ 25 ++ per person\n" + "our story is long and full of farms. " * 20
    con.execute("INSERT INTO page_snapshot (url, at, text) VALUES (?, ?, ?)", (URL, "2026-03-09T10:00:00+00:00", text))
    con.execute("INSERT INTO page_watch (url, owner, page_hash) VALUES (?, 'node/1', 'h1')", (URL,))
    add_deal(con, "hh", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm", [("drafts", 5), ("margaritas", 7)], [0, 1, 2, 3],
             "16:00", "18:00", "$5 drafts, $7 margaritas")
    add_deal(con, "gone", "$3 oysters on Fridays", [("oysters", 3)], [4], None, None, "$3 oysters fridays")
    # an earlier page-set read held "gone" two days ago (its clock started then)
    long_ago = (datetime.fromisoformat(NOW) - timedelta(hours=refresh.MISS_GAP_H + 30)).isoformat()
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at) VALUES "
                "('gone', ?, 'absent', ?, 1, ?, ?)", (URL, P.ABSENT_HOW, long_ago, long_ago))
    con.commit()
    hh = offer("$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)], [([0, 1, 2, 3], "16:00", "18:00")],
               ["happy hour", "monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"], kind="happy_hour")
    ad = TMP / f"answers{_n[0]}"
    _answer_file(ad, URL, text, [hh], at=long_ago)       # saved by the read that held "gone"
    s1 = R.run(con, str(ad), apply=True)
    assert s1["outcomes"] == {"replayed": 1}, s1
    st = con.execute("SELECT d.status, r.verdict, r.how, r.last_miss_at FROM deals d JOIN deal_refresh r USING(deal_id) "
                     "WHERE deal_id='gone'").fetchone()
    assert tuple(st) == ("active", "absent", P.ABSENT_HOW, long_ago), tuple(st)     # held, clock unchanged
    assert con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='hh'").fetchone()[0] == "present"
    def state():
        return ([tuple(r) for r in con.execute("SELECT deal_id, status, title, items, days, start_time, end_time, "
                                               "valid_from, valid_to FROM deals ORDER BY deal_id")],
                [tuple(r) for r in con.execute("SELECT deal_id, url, verdict, how, misses, first_miss_at, last_miss_at "
                                               "FROM deal_refresh ORDER BY deal_id")],
                [tuple(r) for r in con.execute("SELECT deal_id, ord, days, start_time, end_time FROM time_window "
                                               "ORDER BY deal_id, ord")])
    snap = state()
    s2 = R.run(con, str(ad), apply=True)
    assert s2["decisions"].get("retired", 0) == 0 and s2["decisions"].get("new_stored", 0) == 0, s2
    assert state() == snap                      # (B-prime) a second run changes nothing (only read times move)
    s2b = R.run(con, str(ad), apply=True)
    assert s2b["outcomes"] == {"replayed": 1} and state() == snap, s2b      # nor a third
    # (review of #87) a page decided since the answer (the morning refresh's second page-set read on the same text
    # added a row, or changed one): skipped, nothing undone
    from dealfinder.atlas import writer
    import time
    time.sleep(1.1)     # (a later read: after the last run's recorded end, at second resolution)
    add_deal(con, "later", "$4 well drinks, Mon-Thu", [("well drinks", 4)], [0, 1, 2, 3], None, None,
             "$5 drafts, $7 margaritas")
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at) VALUES "
                "('later', ?, ?, 'present', 'pageset', ?)", (URL, writer.now_us(), writer.now_us()))
    con.commit()
    snap2 = state()
    s4 = R.run(con, str(ad), apply=True)
    assert s4["outcomes"] == {"skipped:newer_decision:row_decided_since": 1} and state() == snap2, s4
    con.execute("DELETE FROM deal_refresh WHERE deal_id='later'")
    con.execute("DELETE FROM evidence WHERE deal_id='later'")
    con.execute("DELETE FROM deals WHERE deal_id='later'")
    writer.log_change(con, "hh", "rewritten", P.SOURCE, None, None, URL, reason="a later read")
    con.commit()
    s5 = R.run(con, str(ad), apply=False)
    assert s5["outcomes"] == {"skipped:newer_decision:row_changed_since": 1}, s5
    # an answer that cannot be placed in time is not replayed
    _answer_file(ad, URL, text, [hh], at=None)
    assert R.run(con, str(ad), apply=False)["outcomes"] == {"skipped:newer_decision:no_answer_time": 1}
    _answer_file(ad, URL, text, [hh], at=long_ago)
    # a changed page text: skipped, nothing decided
    con.execute("INSERT INTO page_snapshot (url, at, text) VALUES (?, ?, ?)", (URL, "2026-03-10T10:00:00+00:00",
                                                                              text + "new line"))
    con.commit()
    s3 = R.run(con, str(ad), apply=False)
    assert s3["outcomes"] == {"skipped:text_changed": 1}, s3


def test_a_replay_never_newly_holds_a_row_nor_undoes_another_reads_newer_change():
    """(review of #87) izakayanomad.com's replay held the happy hour that www.izakayanomad.com/ rewrote ten minutes
    after the answer was saved; a replay must leave both kinds of row as they are."""
    from dealfinder.atlas import writer
    con = fresh()
    add_deal(con, "served", "$3 oysters on Fridays", [("oysters", 3)], [4], None, None, "$3 oysters fridays")
    add_deal(con, "hh", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3], "16:00", "18:00", "$5 drafts, $7 margaritas")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how) VALUES ('served', ?, 'present', 'pageset')", (URL,))
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how) VALUES ('hh', ?, 'present', 'pageset')", (URL,))
    since = "2026-03-09T10:00:00+00:00"
    writer.log_change(con, "hh", "rewritten", P.SOURCE + ":https://www.lantern.test/", None, None,
                      "https://www.lantern.test/", reason="the other URL's read", at="2026-03-09T10:10:00.000001+00:00")
    con.commit()
    rows = P.page_rows(con, URL)
    venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}
    o = clean(offer("$5 drafts and $8 margaritas", [("drafts", 5), ("margaritas", 8)], [([0, 1, 2, 3], "16:00", "18:00")],
                    ["monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"], kind="happy_hour"))
    real = P.reconcile(con, URL, "node/1", [o], rows, NOW, venues, page_idx=idx_of())
    by = {d.get("deal_id"): d["action"] for d in real}
    assert by == {"served": "absent", "hh": "rewrite"}, real            # a real read holds and rewrites
    rep = P.reconcile(con, URL, "node/1", [o], rows, NOW, venues, page_idx=idx_of(), replay=True, replay_since=since)
    by = {d.get("deal_id"): d["action"] for d in rep}
    assert by == {"served": "left", "hh": "left"}, rep                  # a replay does neither
    assert not any(d["action"] == "new" for d in rep), rep
    # the page's own later change (the read that saved the answer applied it) does not count
    con.execute("DELETE FROM deal_change")
    writer.log_change(con, "hh", "rewritten", P.SOURCE + ":" + URL, None, None, URL, reason="its own apply",
                      at="2026-03-09T10:05:00.000001+00:00")
    con.commit()
    rep = P.reconcile(con, URL, "node/1", [o], P.page_rows(con, URL), NOW, venues, page_idx=idx_of(), replay=True,
                      replay_since=since)
    assert {d.get("deal_id"): d["action"] for d in rep}["hh"] == "rewrite", rep
    # a served row whose replayed rewrite is not stored stays served (a real read holds it)
    rows = P.page_rows(con, URL)
    dec = [d for d in rep if d.get("deal_id") == "hh"]
    con.execute("UPDATE deals SET venue_id='node/none' WHERE deal_id='hh'")     # ingest cannot store it
    con.commit()
    rows = [dict(r, venue_id="node/none") if r["deal_id"] == "hh" else r for r in rows]
    got = P.apply(con, URL, "node/1", [o], dec, raw=PAGE, page_text=None, page_hash="h", now=NOW, today=TODAY,
                  res={"deals": {"confirmed": {}, "expired": 0}}, rows=rows, replay=True)
    assert got["counts"].get("rewrite_not_stored_left") == 1, got
    assert con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='hh'").fetchone()[0] == "present"
    got = P.apply(con, URL, "node/1", [o], dec, raw=PAGE, page_text=None, page_hash="h", now=NOW, today=TODAY,
                  res={"deals": {"confirmed": {}, "expired": 0}}, rows=rows)
    assert got["counts"].get("rewrite_not_stored") == 1, got
    assert con.execute("SELECT verdict FROM deal_refresh WHERE deal_id='hh'").fetchone()[0] == "expiring"


# ------------------------------------------------------------------------------------------------ item 4: inheritance
def test_a_hold_is_inherited_only_by_a_row_with_the_same_terms():
    old = {"title": "Drink specials: $32 rum bucket", "items": json.dumps([{"name": "rum", "price": 32}]),
           "days": json.dumps([4, 5]), "start_time": "16:00", "end_time": None}
    same = dict(old, title="$32 rum bucket, Fri & Sat")
    other = dict(old, items=json.dumps([{"name": "rum", "price": 26}]), title="$26 rum bucket")
    assert overrides.terms_differ(old, same) == []
    assert overrides.terms_differ(old, other) == ["prices"]
    con = fresh()
    add_deal(con, "old1", "Drink specials: $32 rum bucket", [("rum", 32)], [4, 5], "16:00", None, "rummy in my tummy")
    add_deal(con, "old2", "Not a deal: rum menu", [("rum", 32)], None, None, None, "rum menu line")
    overrides.decide(con, "old1", "unserved", "terms_wrong: prices now $26")
    overrides.decide(con, "old2", "rejected", "not a deal")
    ev = [{"quote": "rummy in my tummy"}]
    d_new = {"scope": "venue", "venue_id": "node/1", "title": "$26 rum bucket",
             "items": json.dumps([{"name": "rum", "price": 26}]), "days": json.dumps([4, 5]), "start_time": "16:00"}
    assert overrides.on_upsert(con, "new1", d_new, ev) is None
    assert not con.execute("SELECT 1 FROM deal_override WHERE deal_id='new1'").fetchone()      # not passed on
    d_same = dict(d_new, items=json.dumps([{"name": "rum", "price": 32}]), title="$32 rum bucket")
    overrides.on_upsert(con, "new2", d_same, ev)
    assert con.execute("SELECT status FROM deal_override WHERE deal_id='new2'").fetchone()[0] == "unserved"
    # a rejection is passed on whatever the terms
    st = overrides.on_upsert(con, "new3", dict(d_new, title="$20 rum menu"), [{"quote": "rum menu line"}])
    assert st == "rejected", st
    rev = overrides.inherited_review(con)
    assert {r["deal_id"]: r["would_lift"] for r in rev} == {"new2": False, "new3": False}, rev
    # (review of #87) a hold for anything but its terms (here: members-only) is passed on whatever the terms
    add_deal(con, "old4", "Members: $20 rum flight", [("rum flight", 20)], None, None, None, "members rum flight")
    overrides.decide(con, "old4", "unserved", "members-only (paid membership)")
    overrides.on_upsert(con, "new4", dict(d_new, title="$18 rum flight", items=json.dumps([{"name": "rum flight",
                                                                                            "price": 18}])),
                        [{"quote": "members rum flight"}])
    assert con.execute("SELECT status FROM deal_override WHERE deal_id='new4'").fetchone()[0] == "unserved"
    assert overrides.terms_hold({"reason": "op73 (J006): terms_wrong: prices now $26"})
    assert overrides.terms_hold({"reason": "op69 (I014): wrong price: stored $6 cans"})
    assert not overrides.terms_hold({"reason": "wrong scope: EUR 7 meal"})
    assert not overrides.terms_hold({"reason": "not_a_deal: regular price"})


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} recover tests passed")
