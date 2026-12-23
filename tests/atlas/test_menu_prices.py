#!/usr/bin/env python3
"""(2026-12-07, owner decision 2) Plain menu prices get their own list: atlas/menu_prices.py classes a row, search.py
serves a plain menu price under `menu_prices`, never among `deals`, `alternatives` or the far ring. docs/DECISIONS.md
"Plain menu prices get their own list".

Offline, invented rows (the cases are the 12-06 gates' own wordings); the model is never called.

    .venv/bin/python tests/atlas/test_menu_prices.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

from dealfinder.atlas import menu_prices as M  # noqa: E402
from dealfinder.atlas import search as S  # noqa: E402

os.environ.pop("ATLAS_MENU_SPLIT", None)


def row(title, price=None, basis=(), items=None, days=None, start=None, end=None, quote="", url="https://v.test/menu",
        **kw):
    return {"deal_id": kw.pop("deal_id", "x"), "scope": kw.pop("scope", "venue"), "title": title, "summary": kw.pop("summary", None),
            "price": price, "regular_price": kw.pop("regular_price", None), "items": json.dumps(items or []),
            "days": days, "start_time": start, "end_time": end, "valid_to": kw.pop("valid_to", None),
            "deal_type": kw.pop("deal_type", "price_point"), "tags": {"basis": list(basis)},
            "evidence": [{"url": url, "quote": quote or title}], **kw}


ST = ("everyday_value", "days_unstated", "hours_unstated")


def test_staples_cheap_items_and_page_deal_words():
    assert M.kind(row("$8.65 chorizo burrito", 8.65, ST, [{"name": "chorizo burrito", "price": 8.65}])) == "staple"
    assert M.kind(row("$6.99 peanut butter and jelly sandwich", 6.99, ST)) == "staple"
    # (owner) a single item under $5 stays a deal: "super cheap stuff would work"
    assert M.kind(row("$4 birria taco", 4.0, ST, [{"name": "birria taco", "price": 4}])) is None
    assert M.kind(row("$1 wings, daily", 1.0, ("everyday_value",))) is None
    # the always-on test: (a) a saving, (b) the page's deal words or a deals page, (c) several items under "specials"
    assert M.kind(row("$9.99 burrito", 9.99, ST, quote="regular $12.99 burrito now $9.99")) is None
    assert M.kind(row("$9.99 meal deal: burger, fries and soda", 9.99, ST)) is None
    assert M.kind(row("$9.49 baja chicken burrito", 9.49, ST, url="https://v.test/weekly-deals")) is None
    assert M.kind(row("Homemade dips $8 each or 3 for $20", 8.0, ST)) is None
    assert M.kind(row("$37.40 4 cheesesteaks, 2 fries and a 2 liter soda", 37.4, ("bundle_price", "hours_unstated"),
                      quote="everyday specials: 4 cheesesteak, 2 french fries and a 2 liter soda $37.40")) is None
    # (blind read A) an everyday combo stays a deal: its page often lists it under a "deals" heading the row lacks
    assert M.kind(row("The Ube Solo $15: ube cake slice, ube latte and mini cake flan", 15.0,
                      ("bundle_price", "combo", "days_unstated", "hours_unstated"))) is None
    # (blind read B) several items each at its own price, and a meal with sides, stay deals: one was a happy-hour list
    assert M.kind(row("$8.65 chorizo burrito, $10 machaca burrito", 8.65, ST,
                      [{"name": "chorizo burrito", "price": 8.65}, {"name": "machaca burrito", "price": 10}])) is None
    assert M.kind(row("6pc whole wings meal with fries and drink $8", 8.0, ST, [{"name": "6pc wings meal", "price": 8}])) is None
    assert M.kind(row("6 buffalo wings with fries & soda $12.95", 12.95, ST, [{"name": "buffalo wings", "price": 12.95}])) is None
    # (the "with ... and" test reads the title only: a summary describing one sandwich is no combo)
    assert M.kind(row("$6.99 peanut butter and jelly sandwich", 6.99, ST,
                      summary="Peanut butter with strawberry jelly and your choice of bread.")) == "staple"
    # a condition makes the price a limited offer
    assert M.kind(row("Entree $9.99 with $25+ Power Card purchase", 9.99, ST)) is None
    # a channel list is not a condition ("dine in, take out or order online")
    assert M.kind(row("$13.50 smash burger with tots", 13.5, ST, quote="dine in, take out or order online")) == "staple"


def test_a_row_that_calls_itself_the_everyday_price_is_a_menu_price_whatever_its_menu_neighbours():
    """(2026-12-22) the reader stored the next menu lines as the row's items, so one dish looked like several."""
    near = [{"name": "caprese salad", "price": 9}, {"name": "caesar salad", "price": 9}, {"name": "cafe salad", "price": 11}]
    say = "Caprese salad is $9 on the everyday menu, with no days or hours stated."
    assert M.kind(row("$9 caprese salad", 9.0, ST, near, summary=say)) == "staple"
    assert M.kind(row("$9 caprese salad", 9.0, ST, near, summary="Caprese salad at $9, its menu price.")) == "staple"
    assert M.kind(row("$9 caprese salad", 9.0, ST, near, summary="Caprese salad is $9.")) is None      # its words do not say so
    # (owner) under $5 stays a deal, also when a dearer neighbour is among the items
    assert M.kind(row("$3 egg sandwich", 3.0, ST, [{"name": "egg sandwich", "price": 3}, {"name": "with ham", "price": 6}],
                      summary="Egg sandwich is $3 on the everyday menu.")) is None
    # (review) also when the row's own price is its dearest item; and a combo's parts carry no price of their own
    assert M.kind(row("$4.50-$6 sandwiches", 6.0, ST, [{"name": "ham", "price": 4.5}, {"name": "cubano", "price": 6}],
                      summary="Sandwiches are $4.50-$6 on the everyday menu.")) is None
    assert M.kind(row("$10 cheeseburger, fries and a drink", 10.0, ST, [{"name": "cheeseburger"}, {"name": "fries"}, {"name": "drink"}],
                      summary="A burger, fries and a drink for $10, an everyday price.")) is None
    # a real saving, a condition, a window or the page's deal words keep it a deal
    for title, kw in (("$12 wings", {"regular_price": 16}), ("$12 wings, online only", {}), ("$12 wings", {"days": [1]}),
                      ("$12 wings and fries combo deal", {}), ("$12 wings", {"basis": (*ST, "bundle_price")})):
        kw = {"basis": ST, **kw}
        assert M.kind(row(title, 12.0, items=near, summary="Wings at the everyday menu price.", **kw)) is None, (title, kw)
    assert M.kind(row("Buy one pizza at menu price, get one for $12", 12.0, ST, near,
                      summary="Buy any pizza at menu price and get a second for $12.")) is None
    assert M.kind(row("Monthly special: crab pizza $20.99", 20.99, ST, near,
                      summary="Listed for this month; the page gives no regular prices.")) is None


def test_a_dish_merged_with_the_next_lines_special_name_is_a_menu_price():
    """(2026-12-09, recall-gaps) Dallas BBQ's table mat: "steak & baby back ribs* 25.99 smokehouse special 25.99" read as
    "Smokehouse special: steak & baby back ribs for $25.99". A heading over dishes ("lunch special ... $13.99") and a
    row that IS the named special stay deals."""
    q = "*time of purchase only steak & baby back ribs* 25.99 smokehouse special 25.99"
    bad = row("Smokehouse special: steak & baby back ribs for $25.99", 25.99, basis=("bundle_price",),
              items=[{"name": "steak & baby back ribs", "price": 25.99}], quote=q)
    assert M.merged_lines(bad) and M.kind(bad) == "menu_price"
    own = row("Smokehouse special $25.99", 25.99, items=[{"name": "smokehouse special", "price": 25.99}], quote=q)
    assert not M.merged_lines(own)
    lunch = row("$13.99 lunch special: Thai entrees", 13.99, items=[{"name": "egg plant", "price": 13.99},
                                                                    {"name": "thai basil", "price": 13.99}],
                quote="lunch special l-egg plant $13.99 l-garlic pepper $13.99 l-thai basil $13.99")
    assert not M.merged_lines(lunch)


def test_menu_reader_prices_and_savings():
    assert M.kind(row("$20 Gallaghers house blend burger", 20.0, ("menu_price",))) == "menu_price"
    assert M.kind(row("$4.50 latte", 4.5, ("menu_price",))) is None             # under $5: a deal (owner)
    assert M.kind(row("Half off wings", None, ("percent_off", "time_limited"))) is None
    assert M.kind(row("$12 burger", 12.0, ST, regular_price=16.0)) is None
    assert M.kind(row("$20 burger", 20.0, ("menu_price",), scope="brand")) is None


def test_switch():
    os.environ["ATLAS_MENU_SPLIT"] = "0"
    try:
        assert not M.on() and not M.is_menu_price(row("$8.65 chorizo burrito", 8.65, ST))
    finally:
        os.environ.pop("ATLAS_MENU_SPLIT")
    assert M.on() and M.is_menu_price(row("$8.65 chorizo burrito", 8.65, ST))


def test_an_item_ask_lists_menu_prices_after_the_deals_and_nowhere_else():
    """A burger ask with one real offer and two plain burger prices: the offer is the deal; the prices are under
    `menu_prices` (not `deals`, `alternatives`, `next`), `say` names them last as menu prices. A happy-hour ask lists
    none; with nothing but a menu price nearby, `deals` is empty and the answer still says what the burger costs."""
    base = T._area(36.2, -116.9)
    oh = "Mo-Su 10:00-23:00"
    T.deal(T.venue(base, 150, 0, "Offer Grill", cuisine="burger", oh=oh), "Burger Tuesday: $8 burgers",
           dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None, days=json.dumps([1]), deal_type="price_point",
           tag_items=("burger",), items=[{"name": "burger", "price": 8}], basis=("special_price", "time_limited"))
    T.deal(T.venue(base, 250, 0, "Plain Burger Co", cuisine="burger", oh=oh), "$18 Chargrilled burger",
           dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None, deal_type="price_point",
           basis=("menu_price", "days_unstated", "hours_unstated"), tag_items=("burger",),
           items=[{"name": "chargrilled burger", "price": 18}], price=18)
    T.deal(T.venue(base, 300, 0, "Diner 2", cuisine="american", oh=oh), "$14 cheeseburger",
           dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None, deal_type="price_point",
           basis=("everyday_value", "days_unstated", "hours_unstated"), tag_items=("cheeseburger",),
           items=[{"name": "cheeseburger", "price": 14}], price=14)
    T.con.commit()
    tue = T.on_weekday(base, 1, 13)
    r = S.search(*base, when=tue, intent="burger")
    assert [d["venue"]["name"] for d in r["deals"]] == ["Offer Grill"], [d["title"] for d in r["deals"]]
    mp = r.get("menu_prices") or []
    assert sorted(d["venue"]["name"] for d in mp) == ["Diner 2", "Plain Burger Co"], mp
    assert all(d["menu_price"] and d["deal_class"] == "menu_price" and "not a deal" in d["label"] for d in mp), mp
    assert "Menu prices, not deals:" in r["say"] and r["say"].index("Menu prices") > r["say"].index("Offer Grill"), r["say"]
    shown = set((r.get("next") or {}).get("exclude") or [])
    assert not any(d["id"][:8] in shown for d in mp) and not r.get("alternatives"), r.get("alternatives")
    assert not S.search(*base, when=tue, intent="burger happy hour").get("menu_prices")
    assert not S.search(*base, when=tue, intent="burger", everyday="exclude").get("menu_prices")   # (every everyday row out)
    wed = T.on_weekday(base, 2, 13)                       # the offer is Tuesday's: nothing but menu prices on then
    r = S.search(*base, when=wed, intent="cheeseburger")
    assert not any("cheeseburger" in d["title"].lower() and d["venue"]["name"] == "Diner 2" for d in r["deals"]), r["deals"]
    assert any(d["venue"]["name"] == "Diner 2" for d in r.get("menu_prices") or []), r.get("menu_prices")
    assert not any(a["venue"]["name"] in ("Diner 2", "Plain Burger Co") for a in r.get("alternatives") or [])
    assert "menu price" in r["say"].lower(), r["say"]
    # (review) a place with a menu price is never "no deal known" in `places`
    assert not {"Diner 2", "Plain Burger Co"} & {p["name"] for p in r.get("places") or []}, r.get("places")
    # (review) the typed query lists the menu prices that fit too, apart from its deals
    from dealfinder import public as V
    t = V.query_deals({"near": {"lat": base[0], "lon": base[1]}, "at": wed.isoformat() if hasattr(wed, "isoformat") else wed,
                       "dish": ["cheeseburger"]})
    assert any(d["venue"]["name"] == "Diner 2" for d in t.get("menu_prices") or []), t.get("menu_prices")
    assert not any(d["venue"]["name"] == "Diner 2" for d in t["deals"]), t["deals"]
    # the ontology says the same (function menu_price; get_object's served_as)
    from dealfinder.atlas import objects as O
    did = next(d["id"] for d in r["menu_prices"] if d["venue"]["name"] == "Diner 2")
    got = O.get_object("Deal", did)
    assert got.get("served_as") == "menu_price" and got.get("menu_price") == "staple", {k: got.get(k) for k in ("served_as", "menu_price", "served")}
    off = next(d["id"] for d in S.search(*base, when=tue, intent="burger")["deals"])
    assert O.get_object("Deal", off).get("served_as") == "deal"
    assert any(f["id"] == "menu_price" for f in O.FUNCTIONS) and O.SCHEMA_VERSION == "0.5"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} menu-price tests passed")
