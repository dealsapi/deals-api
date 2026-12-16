#!/usr/bin/env python3
"""(2026-12-07, unpriced-fix) Read a happy hour's prices off its own page before an unpriced hold
(atlas/unpriced_fill.py): the happy-hour block and its priced entries, the deterministic fill at the write point
(still_on_page.row_refusal / write_refusal) and in `jobs hold-unpriced`, the reader's fill (offer_fill), and the
store job `jobs unpriced-fill` (plan, apply, undo; a usage limit stops it). docs/DECISIONS.md "Read a happy hour's
prices off its page before an unpriced hold (unpriced-fix)".

Offline (a socket guard), invented venues and pages (shaped like the 2026-12-07 holds), temp DBs; the reader is
stubbed, the model is never called.

    .venv/bin/python tests/atlas/test_unpriced_fill.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_unpriced_fill_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_OFFER_RULE", "ATLAS_HOLD_UNPRICED", "ATLAS_UNPRICED_FILL", "ATLAS_OFFER_ROW_KEYS"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import doubt, still_on_page as S, store, unpriced_fill as U  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)

URL = "https://casita.test/menus/"
NOW = "2026-03-10T15:00:00+00:00"
_n = [0]

# a menu page shaped like Fonda's /menus/ (invented): the happy-hour heading, its hours per location, a priced
# group with bare prices, long descriptions, then a drinks list "name · price", then the next menu section
MENU = (
    "menus dinner specials desserts drinks brunch happy hour vegetarian & vegan "
    "dinner appetizers guacamole · 16.50 made to order. flautas · 13.50 crispy tortillas. "
    "single scoop $5 happy hour uptown monday: 4 pm / 9:30 pm tuesday - saturday: 4 pm / 7 pm "
    "harbor monday: 4 pm / 10 pm tuesday - saturday: 4 pm / 6 pm sunday: 4 pm / 9 pm "
    "botanas all botanas 12 guacamole made to order, served with chips and salsa. nachos crispy tortilla chips "
    "layered with chorizo, black beans, cheese and crema. flautas de pollo two crispy tortillas filled with chicken. "
    "drinks beer · 7 wine · 8 sangria · 9 classic margarita · 11 "
    "vegetarian & vegan appetizers guacamole (serves two) · 16.50 queso fundido · 16.95 entrees enchiladas · 24.95"
)
HH_QUOTE = "harbor monday: 4 pm / 10 pm tuesday - saturday: 4 pm / 6 pm sunday: 4 pm / 9 pm"


def _offers_for(url):
    return [{"label": "botanas $12, beer $7", "kind": "happy_hour", "deal_type": "happy_hour",
             "items": [{"name": "all botanas", "price": 12}, {"name": "beer", "price": 7}],
             "windows": [{"days": [0], "start": "16:00", "end": "22:00"},
                         {"days": [1, 2, 3, 4, 5], "start": "16:00", "end": "18:00"}],
             "locations": [], "quotes": [HH_QUOTE, "botanas all botanas 12", "drinks beer · 7"]}]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'Casita Harbor', 'casita harbor', 'restaurant', 40.67, -73.98, ?, 'https://casita.test/', "
                "'434 7th Ave', 'osm')", (store.cell_of(40.67, -73.98),))
    con.commit()
    return con


def add_deal(con, did, title, quote, days=(0,), start="16:00", end="22:00", items=(), url=URL, page=MENU,
             deal_type="happy_hour"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed, found_by) VALUES (?, 'venue', 'node/1', ?, ?, ?, ?, "
                "?, ?, 'confirmed', 'active', '2026-03-01', '2026-03-01', '2026-03-01', 'screen:onboard-test')",
                (did, title, json.dumps(list(items)), deal_type, json.dumps(list(days)) if days else None, start, end))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'casita.test', 'venue_site', ?, 1, '2026-03-01')", (did, url, quote))
    con.execute("INSERT INTO deal_tier (deal_id, tier, src, rule_v, at) VALUES (?, 'stated', 'page', 11, ?)",
                (did, "2026-03-01"))
    if page is not None and not con.execute("SELECT 1 FROM page_snapshot WHERE url=?", (url,)).fetchone():
        con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES (?, ?, ?, ?, ?)",
                    (f"h{did}", page, len(page), url, "2026-03-09T10:00:00+00:00"))
    con.commit()


def row(con, did):
    return dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())


# ------------------------------------------------------------------------------------------------ pure helpers
def test_block_and_entries_on_a_menu_page():
    ft = U._fold(MENU)
    anc = U._anchors(ft, [HH_QUOTE], False)
    assert anc, "the quote anchors the block (moved back to the happy-hour heading before it)"
    blk = U.block_of(ft, anc[0])
    assert blk.startswith("happy hour") and "vegetarian" not in blk and "enchiladas" not in blk, blk
    got = [(e["name"], e["price"]) for e in U.entries_of(blk)]
    assert ("all botanas", 12.0) in got and ("beer", 7.0) in got and ("classic margarita", 11.0) in got, got
    assert not any(p and p > 12 for _n, p in got), got     # the regular menu after the block is not read


def test_block_stops_at_another_days_offer_and_at_events():
    ft = U._fold("happy hour mon-fri 3-6pm $5 drafts, $7 house wine. tuesday: $1 off tequila. live music friday $10 cover")
    blk = U.block_of(ft, (0, 10))
    assert "tequila" not in blk and "cover" not in blk, blk
    got = [(e["name"], e["price"]) for e in U.entries_of(blk)]
    assert got == [("drafts", 5.0), ("house wine", 7.0)], got


def test_entries_never_read_times_sizes_covers_or_minimums():
    for t in ("happy hour 4-7pm daily at the bar",
              "happy hour 16 oz pints 3-6pm",
              "happy hour pool $6/hour during happy hour",
              "happy hour bottles over $50 half off",
              "happy hour $20 day pass for students"):
        got = [(e["name"], e["price"]) for e in U.entries_of(U._fold(t)) if e["price"] is not None]
        assert not got, (t, got)


def test_discounts_and_ranges():
    got = U.entries_of(U._fold("happy hour daily 3-6pm: half off apps and $2 off tequila"))
    names = [e["name"] for e in got]
    assert "apps (half off)" in names and "tequila ($2 off)" in names, names
    got = U.entries_of(U._fold("happy hour 4-5pm. come join us for drinks and small bites from $4-$8."))
    assert [(e["name"], e["price"], e.get("price_max")) for e in got] == [("drinks", 4.0, 8.0)] or \
        any(e["price"] == 4.0 and e.get("price_max") == 8.0 for e in got), got


def test_offer_fill_picks_the_one_happy_hour_that_fits():
    r = {"title": "Happy hour Mon-Fri 3-6pm", "deal_type": "happy_hour", "items": "[]", "price": None,
         "days": "[0, 1, 2, 3, 4]", "start_time": "15:00", "end_time": "18:00"}
    hh = {"label": "$5 drafts and $7 wine", "kind": "happy_hour", "deal_type": "happy_hour",
          "items": [{"name": "drafts", "price": 5}, {"name": "wine", "price": 7}],
          "windows": [{"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "18:00"}], "locations": [],
          "quotes": ["happy hour monday - friday 3-6pm", "$5 drafts $7 wine"]}
    late = dict(hh, label="$4 wells late", items=[{"name": "wells", "price": 4}],
                windows=[{"days": [4, 5], "start": "22:00", "end": None}], quotes=["late night fri-sat 10pm $4 wells"])
    g = U.offer_fill(r, ["happy hour monday - friday 3-6pm"], [hh, late], {"name": "Casita Harbor"}, URL)
    assert g and g["price"] == 5 and [i["name"] for i in g["items"]] == ["drafts", "wine"], g
    # another location's happy hour is not this venue's
    other = dict(hh, locations=["Uptown"])
    assert U.offer_fill(r, [], [other], {"name": "Casita Harbor", "addr": "434 7th Ave"}, URL) is None
    # a happy hour the reader split in two (drinks, food) with the row's window: merged back
    hh2 = dict(hh, label="$6 cocktails", items=[{"name": "cocktails", "price": 6}], quotes=["$6 cocktails 3-6pm weekdays"])
    g = U.offer_fill(r, ["happy hour monday - friday 3-6pm"], [hh, hh2], {"name": "Casita Harbor"}, URL)
    assert g and [i["name"] for i in g["items"]] == ["drafts", "wine", "cocktails"], g
    # a price the page does not print: no fill
    g = U.offer_fill(r, ["happy hour monday - friday 3-6pm"], [hh], {"name": "Casita Harbor"}, URL,
                     page=U._fold("happy hour monday - friday 3-6pm $5 drafts"))
    assert g is None, g
    # a discount stated only in the label: the label is the item
    disc = dict(hh, label="half-price appetizers", items=[{"name": "appetizers", "price": None}])
    g = U.offer_fill(r, [], [disc], {"name": "Casita Harbor"}, URL)
    assert g and g["items"][0]["name"] == "half-price appetizers" and g["price"] is None, g
    # the window does not start when the row starts: not this row's offer
    r2 = dict(r, start_time="16:00")
    assert U.offer_fill(r2, [], [hh], {"name": "Casita Harbor"}, URL) is None
    # (read A) a row "from 4pm to close" is not a 4-7pm happy hour's (another day's offer with the same start)
    r3 = dict(r, end_time=None)
    assert U.offer_fill(r3, [], [hh], {"name": "Casita Harbor"}, URL) is None
    # a window with no days is only a row's with no days
    nodays = dict(hh, windows=[{"days": None, "start": "15:00", "end": "18:00"}], quotes=["happy hour 3-6pm $5 drafts $7 wine"])
    assert U.offer_fill(r, [], [nodays], {"name": "Casita Harbor"}, URL) is None
    assert U.offer_fill(dict(r, days=None), ["happy hour 3-6pm"], [nodays], {"name": "Casita Harbor"}, URL)
    # a condition the row would not carry: no fill; bar only / dine-in (the venue's own setting): filled
    online = dict(hh, conditions="online orders 3-5pm only")
    assert U.offer_fill(r, [], [online], {"name": "Casita Harbor"}, URL) is None
    bar = dict(hh, gates=["bar_only"], conditions="bar only")
    assert U.offer_fill(r, ["happy hour monday - friday 3-6pm"], [bar], {"name": "Casita Harbor"}, URL)
    # (read A, Radiator) two prices swapped against the page's layout: no fill
    page = U._fold("happy hour monday - friday 3-6pm drinks 25% off barrel pick market mule $11 old fashioned $10 "
                   "pickle back (house shot) $8 red or white wine $10 drafts $1 off")
    lead = [{"name": "market mule", "price": 11}, {"name": "old fashioned", "price": 10}]
    good = dict(hh, items=lead + [{"name": "pickle back (house shot)", "price": 8}, {"name": "red or white wine", "price": 10}])
    swapped = dict(hh, items=lead + [{"name": "pickle back (house shot)", "price": 10},
                                     {"name": "red or white wine", "price": 8}])
    assert U.prices_bound(good["items"], page) and not U.prices_bound(swapped["items"], page)
    assert U.offer_fill(r, ["happy hour monday - friday 3-6pm"], [swapped], {"name": "Casita Harbor"}, URL, page) is None
    assert U.prices_bound([{"name": "drafts", "price": 5}, {"name": "wine", "price": 7}], U._fold("$5 drafts, $7 wine"))


# ------------------------------------------------------------------------------------------------ write point
def _hh_row(**kw):
    return dict({"title": "Harbor happy hour Mon 4-10pm", "deal_type": "happy_hour", "items": [], "price": None,
                 "days": [0], "start_time": "16:00", "end_time": "22:00", "venue_id": "node/1"}, **kw)


def test_row_refusal_fills_from_the_readers_kept_answer_for_the_same_text():
    con = fresh()
    ev = [{"url": URL, "quote": HH_QUOTE}]
    # no kept answer: refused as before
    assert S.row_refusal(con, _hh_row(_tier_texts={URL: MENU}), ev, None)
    U.keep_offers(con, URL, MENU, _offers_for(URL))
    con.commit()
    d = _hh_row(_tier_texts={URL: MENU})
    assert S.row_refusal(con, d, ev, None) is None
    assert d["price"] == 12 and [i["name"] for i in d["items"]] == ["all botanas", "beer"], d
    # the page's text changed since the reader read it: the kept answer is not used
    assert S.row_refusal(con, _hh_row(_tier_texts={URL: MENU + " new dessert menu"}), ev, None)
    # off: refused
    os.environ["ATLAS_UNPRICED_FILL"] = "0"
    try:
        assert S.row_refusal(con, _hh_row(_tier_texts={URL: MENU}), ev, None)
    finally:
        os.environ.pop("ATLAS_UNPRICED_FILL", None)


def test_write_refusal_fills_from_the_stored_page_and_its_kept_answer():
    con = fresh()
    add_deal(con, "seed", "seed row", HH_QUOTE)      # stores the page snapshot
    U.keep_offers(con, URL, MENU, _offers_for(URL))
    con.commit()
    d = _hh_row(_quotes=[HH_QUOTE])
    assert S.write_refusal(con, d, [{"url": URL, "quote": HH_QUOTE}], None) is None
    assert d["price"] == 12


# ------------------------------------------------------------------------------------------------ hold-unpriced
def test_hold_unpriced_fills_instead_of_holding_and_undo_puts_back():
    con = fresh()
    add_deal(con, "hh", "Harbor happy hour Mon 4-10pm", HH_QUOTE)
    add_deal(con, "bare", "Happy hour 3-6pm", "happy hour 3-6pm daily", days=(), start="15:00", end="18:00",
             url="https://casita.test/", page="happy hour 3-6pm daily. call for reservations")
    U.keep_offers(con, URL, MENU, _offers_for(URL))
    con.commit()
    log = str(TMP / "hold.jsonl")
    out = S.hold_unpriced(con, apply=True, log=log, now=NOW)
    assert out["filled"] == 1 and out["held"] == 1, out
    assert json.loads(row(con, "hh")["items"])[0]["price"] == 12
    assert not holds.row_key(con, 'hold_unpriced:hh')
    assert holds.row_key(con, 'hold_unpriced:bare')
    ch = con.execute("SELECT source FROM deal_change WHERE old_deal_id='hh'").fetchone()
    assert ch and ch[0] == "hold-unpriced:fill"
    u = S.undo_unpriced(con, log)
    assert u["undone"] == 2, u
    assert row(con, "hh")["items"] == "[]" and row(con, "hh")["price"] is None
    # (review) the undo puts the hold back, so the kept answer does not fill the row again the next morning
    assert holds.row_key(con, 'hold_unpriced:hh')
    assert S.hold_unpriced(con, apply=False, now=NOW)["filled"] == 0


def test_a_happy_hour_priced_only_in_its_quote_is_held_then_filled_from_its_page():
    """(2026-12-15) Leku Ona's "Happy hour 4-6pm Tue-Fri, drinks": the row shows no price, its quote prints "$2 off
    draft beer". It was served as priced (the quote counted); now it is held by its served words, and the reader fills
    it from its page. A non-happy-hour row keeps the old test."""
    con = fresh()
    gap_q = "happy hour specials $2 off draft beer & glasses of wine"
    add_deal(con, "gap", "Happy hour 4-6pm Tue-Fri, drinks", gap_q, days=(1, 2, 3, 4), start="16:00", end="18:00",
             items=[{"name": "happy hour menu drinks", "price": None}])
    add_deal(con, "taco", "Taco Tuesday", "taco tuesday $2 tacos", days=(1,), deal_type="special", url="https://casita.test/t",
             page="taco tuesday $2 tacos")
    r = row(con, "gap")
    assert S.row_offer_stated(r, [gap_q]) and not S.served_offer_stated(r) and S.unpriced(r, [gap_q])
    assert not S.unpriced(row(con, "taco"), ["taco tuesday $2 tacos"]), "a non-happy-hour row: old test"
    out = S.hold_unpriced(con, apply=True, log=str(TMP / "gap.jsonl"), now=NOW)
    assert out["held"] == 1 and out["held_quote_gap"] == 1, out
    assert "gap" in doubt.unpriced_holds(con, ["gap"]), "the priced quote no longer lifts the hold"
    assert U.candidates(r, [gap_q], [(URL, MENU)]), "its page is a reader candidate"
    # (an owner restore made after the mark still wins at read time: doubt._restored_after, unchanged)


# ------------------------------------------------------------------------------------------------ the store job
def test_job_plan_apply_undo_with_a_stubbed_reader():
    con = fresh()
    add_deal(con, "hh", "Harbor happy hour Mon 4-10pm", HH_QUOTE)
    add_deal(con, "bare", "Happy hour 3-6pm", "happy hour 3-6pm daily", days=(), start="15:00", end="18:00",
             url="https://casita.test/", page="happy hour 3-6pm daily. call for reservations")
    S.mark_unpriced(con, "hh", "test", NOW)
    S.mark_unpriced(con, "bare", "test", NOW)
    con.commit()
    assert set(U.current_holds(con)) == {"hh", "bare"}
    calls = []
    real = U.read_page
    U.read_page = lambda v, u, t, today=None: (calls.append(u), (_offers_for(u), {"cost_usd": 0.01}))[1]
    try:
        p = U.plan(con, workers=1)
    finally:
        U.read_page = real
    assert calls == [URL], calls                      # only the candidate page is read, once
    assert p["candidates"] == 1 and p["fill"] == 1 and "bare" in p["kept"], p
    log = str(TMP / "fill.jsonl")
    assert U.apply(con, p, log) == {"answers_kept": 1, "filled": 1}
    assert json.loads(row(con, "hh")["items"])[1] == {"name": "beer", "price": 7, "regular_price": None}
    assert "hh" not in doubt.unpriced_holds(con, ["hh"]) and U.current_holds(con) == ["bare"]
    assert U.undo(con, log) == {"undone": 1, "answers_undone": 1}
    assert U.cached_offers(con, URL, MENU) is None      # the kept answer goes with the undo
    U.keep_offers(con, URL, MENU, _offers_for(URL))     # (kept again for the reuse check below)
    con.commit()
    assert row(con, "hh")["items"] == "[]" and U.current_holds(con) in (["hh", "bare"], ["bare", "hh"])
    U.read_page = lambda *a, **k: (_ for _ in ()).throw(AssertionError("a kept answer is not read again"))
    try:
        p2 = U.plan(con, ["hh"], workers=1)       # undone: the kept answer for the same text is reused
    finally:
        U.read_page = real
    assert p2.get("reused") == 1, p2
    assert p2["fill"] == 1 and p2["reads"] == 0, p2


def test_job_stops_on_a_usage_limit_and_decides_nothing():
    con = fresh()
    add_deal(con, "hh", "Harbor happy hour Mon 4-10pm", HH_QUOTE)
    S.mark_unpriced(con, "hh", "test", NOW)
    con.commit()
    real = U.read_page
    U.read_page = lambda v, u, t, today=None: (None, {"error": "Claude AI usage limit reached|1765000000"})
    try:
        p = U.plan(con, workers=1)
    finally:
        U.read_page = real
    assert p["stopped"] and p["fill"] == 0 and p["read_failed"] == 1 and p["kept"] == ["hh"], p


def test_morning_job_runs_unpriced_fill_after_the_lock_is_released():
    # (review) under the script's own lock the job's morning_lock is Busy: it runs after `rm -rf "$LOCK"`
    sh = (ROOT / "ops" / "atlas-morning.sh").read_text()
    i = sh.index("step hold-unpriced hold-unpriced --apply --log")
    r = sh.index('rm -rf "$LOCK"\ntrap - EXIT INT TERM')
    j = sh.index("step unpriced-fill unpriced-fill --apply --log")
    k = sh.index("step catch-up")
    assert r < i < j < k and 'UNPRICED_FILL:-1' in sh   # (#163) hold-unpriced also runs after the release


def test_where_ok_ignores_street_words():
    assert not U._where_ok({"locations": ["Midtown, 220 W 44th Street"]}, {"name": "Casita", "addr": "12 Court Street"})
    assert U._where_ok({"locations": ["Harbor"]}, {"name": "Casita Harbor", "addr": "434 7th Ave"})


def test_jobs_cli_knows_unpriced_fill():
    from dealfinder.atlas import jobs
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    U.add_parser(sub)
    a = ap.parse_args(["unpriced-fill", "--apply", "--log", "x.jsonl", "--plan", "p.json"])
    assert a.apply and a.plan == "p.json" and not a.no_model
    assert "unpriced-fill" not in jobs.STORE_ONLY      # it calls the reader (claude -p); hold-unpriced stays store-only
    assert "hold-unpriced" in jobs.STORE_ONLY


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"{len(fns)} passed")
