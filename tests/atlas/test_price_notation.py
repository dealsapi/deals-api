#!/usr/bin/env python3
"""Prices written without a dollar sign before them (2026-12-04; docs/DECISIONS.md "Prices written without a dollar
sign before them"). Switch ATLAS_CENT_PRICES, off by default.

Offline (a socket guard), invented venues, temp DBs, fixed dates; the model is never called.

    .venv/bin/python tests/atlas/test_price_notation.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_price_notation_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_PAGE_SET", "ATLAS_PAGE_SET_ADMIT", "ATLAS_PAGE_SET_NEW_SIGNALS",
          "ATLAS_CENT_PRICES"):
    os.environ.pop(k, None)
os.environ["ATLAS_CENT_PRICES"] = "0"      # (2026-12-08) on by default now; these tests read the off path
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, page_set, store, verify  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
page_set.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))


def on(name, v=True):
    if v:
        os.environ[name] = "1"
    else:
        os.environ[name] = "0"      # (2026-12-08) the switches here are on by default now


def has(p, text):
    return bool(re.search(verify._price_pat(p), verify._fold(text)))


def alt(p, text):
    """One of the new forms alone (cent_alts) finds price p: for look-alikes the old "$7" form may match anyway."""
    return any(re.search(a, verify._fold(text)) for a in verify.cent_alts(p))


def test_switch_off_is_the_old_pattern():
    on("ATLAS_CENT_PRICES", False)
    assert not verify.cent_prices_on()
    for p in (0.99, 0.5, 1.0, 7.0, 9.99, 16.0):
        whole, cents = int(p), round((p - int(p)) * 100)
        assert verify._price_pat(p) == verify._PRICE_TOKEN.format(
            whole=whole, cents=rf"\.{cents:02d}" if cents else r"(?:\.00)?")
    assert not has(0.99, "monday 99 cent wings! all day monday")
    assert not has(1.0, "1$ wings $12 sliders")
    assert has(0.99, "wings $0.99 each") and has(7.0, "mai tai $7") and has(7.0, "pinte 7 €")
    # the item-near check reads the same token as before
    d = {"title": "$7 margaritas on Tuesdays", "items": [{"name": "margaritas", "price": 7.0}]}
    assert verify.price_item_on_page(d, "tiki tuesday margaritas $7 all night")
    assert not verify.price_item_on_page(d, "tiki tuesday margaritas 7 all night")


def test_cents_and_trailing_sign():
    on("ATLAS_CENT_PRICES")
    try:
        assert has(0.99, "monday 99 cent wings! all day monday | minimum order 5 | dine-in only")
        assert has(0.25, "wednesday 25¢ wings 9pm-gone (dine-in only*)")
        assert has(0.5, "pool is only 50 cents everyday")
        assert has(0.05, "5¢ refills") and has(0.05, "refills $.05 each")
        assert has(0.75, "food specials $.75 cent boneless wings")
        assert has(0.89, "wing wednesday $.89 cent wings")
        assert has(1.0, "1$ wings $12 sliders $10 chicken pot pie")
        assert has(16.0, '16" large pizza with one toppings for 16$ (take out only)')
        assert has(16.0, "large pizza for 16$.") and has(20.0, "monday burger special 20$ - byob")
        assert has(5.0, "beers 5$ 2pm-6pm") and has(0.99, "wings 0.99$ each") and has(1.5, "tacos 1.50$")
        assert has(0.99, "wings $0.99 each") and has(7.0, "mai tai $7")          # the old forms still count
        # never another price's digits
        assert not has(0.99, "pitcher $1.99 cents off")           # "$1.99" is not 99 cents
        assert not has(0.99, "199 cents") and not has(0.99, "1.99 cents") and not has(0.99, "$99 cents")
        assert not has(0.5, "open till 2:50 cents")               # a digit, point, colon or sign before it
        assert not has(1.99, "99 cents") and not has(1.99, "99¢")  # cents are for a price under a dollar only
        assert not has(0.25, "25 centavos") and not has(0.25, "25 centimeters")
        assert not has(0.75, "$1.75") and not has(0.75, "$.755") and not alt(0.75, "1.75") and not alt(0.75, "4:$.75")
        assert not has(0.05, "$.5 off") and not has(0.5, "$.05")  # "$.05" is five cents, "$.5" is not written so
        assert not has(1.0, "11$ burgers") and not alt(1.0, "$1$ shots")      # "11$" is not "1$"; a sign before it
        assert not has(1.0, "buy 1 $5 beer") and not has(1.0, "1$5 beer")     # the sign belongs to the 5
        assert not has(5.0, "happy hour 3-5 $ drafts") and not has(10.0, "top 10 $ saving tips")   # sign must touch
        assert not has(0.99, "99 problems") and not has(0.25, "25 wings")
        assert verify.cent_alts(0) == [] and verify.cent_alts(0.004) == [] and verify.cent_alts(-1) == []
        assert not has(0.004, "0$ cover")
        # ingest's token check keeps the price and the item-near check finds it
        d = {"title": "99 cent wings, Mon", "items": [{"name": "wings", "price": 0.99}]}
        assert verify.price_item_on_page(d, verify._fold("monday 99 cent wings! all day monday"))
        assert verify.quote_carries_facts(d, "99 cent wings! all day monday")
        o = {"items": [{"name": "wings", "price": 0.99}], "quotes": ["99 cent wings!", "all day monday"]}
        assert page_set.prices_in_quotes(o)
        o = {"items": [{"name": "wings", "price": 0.25}], "quotes": ["wednesday 25¢ wings 9pm-gone"]}
        assert page_set.prices_in_quotes(o)
        o = {"items": [{"name": "wings", "price": 0.99}], "quotes": ["wings every monday"]}
        assert not page_set.prices_in_quotes(o)
    finally:
        on("ATLAS_CENT_PRICES", False)
    o = {"items": [{"name": "wings", "price": 0.99}], "quotes": ["99 cent wings!", "all day monday"]}
    assert not page_set.prices_in_quotes(o)                      # off: as before


def test_reconcile_keeps_a_cent_price():
    """discover.reconcile drops an item price that is nowhere on the page; "99 cent" is on the page."""
    def run():
        d = {"title": "$0.99 wings all day Monday", "summary": "", "items": [{"name": "wings", "price": 0.99,
                                                                               "regular_price": None}],
             "days": [0], "start_time": None, "end_time": None, "valid_from": None, "valid_to": None, "price": 0.99,
             "regular_price": None, "savings_abs": None, "savings_pct": None, "deal_type": "special", "scope": "venue"}
        text = verify._fold("football specials $8 cutwater lemon drop martini monday 99 cent wings! all day monday "
                            "| minimum order 5 | dine-in only")
        ev = [{"url": "https://example.test/specials", "kind": "venue_site", "quote": "99 cent wings! all day monday",
               "_text": text, "match": "quote", "page_confirmed": 1}]
        discover.reconcile(d, ev)
        return d["items"][0]["price"]
    on("ATLAS_CENT_PRICES", False)
    assert run() is None
    on("ATLAS_CENT_PRICES")
    try:
        assert run() == 0.99
    finally:
        on("ATLAS_CENT_PRICES", False)


# ------------------------------------------------------------------------------------------------ through ingest
URL = "https://lantern.test/specials"
NOW = "2026-03-10T15:00:00+00:00"
TODAY = "2026-03-10"
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Weekly specials</h2>"
        "<p>Wednesday 25¢ wings 9pm-close (dine-in only)</p><p>Monday 99 cent wings! all day Monday</p>"
        "<p>Monday 1/2 off all food until 9pm</p><p>Sangria 2 for 1 every Friday - all day</p>"
        "<h2>Bar</h2><p>Margaritas $12</p><p>Our kitchen serves seasonal plates from local farms, with a raw bar and "
        "wood-fired flatbreads. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty.</p></main></body></html>")
_n = [0]


def _offer(label, items, windows, quotes, kind="day_special", deal_type="special"):
    return {"label": label, "kind": kind, "deal_type": deal_type,
            "items": [{"name": n, "price": p, "regular_price": None} for n, p in items],
            "windows": [{"days": d, "start": s, "end": e} for d, s, e in windows], "valid_from": None, "valid_to": None,
            "gates": [], "conditions": None, "locations": [], "quotes": quotes}


OFFERS = [_offer("25¢ wings", [("wings", 0.25)], [([2], "21:00", None)], ["wednesday 25¢ wings 9pm-close (dine-in only)"]),
          _offer("99 cent wings", [("wings", 0.99)], [([0], None, None)], ["monday 99 cent wings! all day monday"]),
          _offer("Half off all food", [("all food", None)], [([0], None, "21:00")], ["monday 1/2 off all food until 9pm"],
                 kind="discount", deal_type="percent_off"),
          _offer("2-for-1 sangria", [("sangria", None)], [([4], None, None)], ["sangria 2 for 1 every friday - all day"],
                 kind="bogo", deal_type="bogo")]


def _read(cent):
    """The four offers through page_set.reconcile / apply / discover.ingest on a fresh store: {label: outcome}."""
    on("ATLAS_CENT_PRICES", cent)
    try:
        _n[0] += 1
        store.DB = TMP / f"atlas{_n[0]}.db"
        os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
        lf.CACHE.clear()
        con = store.connect()
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                    "VALUES ('node/1', 'The Brass Lantern', 'brass lantern', 'bar', 40.7845, -73.9775, ?, "
                    "'https://lantern.test/', '442 Amsterdam Ave', 'osm')", (store.cell_of(40.7845, -73.9775),))
        con.commit()
        blocks = page_set.page_blocks(PAGE)
        cs = page_set.clean_set({"offers": OFFERS}, blocks)
        assert len(cs["offers"]) == 4, cs
        venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}
        ds = page_set.reconcile(con, URL, "node/1", cs["offers"], [], NOW, venues, page_idx=page_set.page_index(blocks))
        out = page_set.apply(con, URL, "node/1", cs["offers"], ds, raw=PAGE, page_text=None, page_hash="h", now=NOW,
                             today=TODAY, res={"deals": {"confirmed": {}, "expired": 0}}, rows=[])
        res = {cs["offers"][r["offer"]]["label"]: str(r.get("outcome")) for r in out["results"]}
        rows = {t: json.loads(i) for t, i in con.execute("SELECT title, items FROM deals WHERE status='active'")}
        return res, rows
    finally:
        on("ATLAS_CENT_PRICES", False)


def test_through_ingest_the_switch_stores_the_cent_priced_rows_and_nothing_else():
    off, rows_off = _read(False)
    # today: a cent price is not found on a page that prints "$" elsewhere, the item loses it and the row is a "menu
    # price"; the two offers with no price are refused by the snippet confirmer and stay so
    assert off["25¢ wings"].startswith("no_basis") and off["99 cent wings"].startswith("no_basis"), off
    assert off["Half off all food"] == "untrusted=1" and off["2-for-1 sangria"] == "untrusted=1", off
    assert rows_off == {}, rows_off
    cent, rows = _read(True)
    assert cent["25¢ wings"] == "stored" and cent["99 cent wings"] == "stored", cent
    assert cent["Half off all food"] == off["Half off all food"] and cent["2-for-1 sangria"] == off["2-for-1 sangria"]
    assert sorted(i[0]["price"] for i in rows.values()) == [0.25, 0.99], rows          # stored with their prices


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print("ok", name)
    print(f"{n} tests passed")
