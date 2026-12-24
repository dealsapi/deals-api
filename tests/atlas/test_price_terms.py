"""Offline tests for "Price ranges, missing prices and meal hours at the write point" (2026-12-06, price-terms;
atlas/price_terms.py, writer.write_local's step, `jobs price-terms`, the served item's price_max / price_from; and the
conditions rules of RULES 3 in atlas/conditions.py; docs/DECISIONS.md).

Fixture rows and pages are invented (venues, offers and prices made up, shaped like the 12-06 evening gate's rows).
No network (sockets refused), no model. Own temporary DB.

    .venv/bin/python tests/atlas/test_price_terms.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_priceterms_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
for k in ("ATLAS_PRICE_TERMS", "ATLAS_OFFER_TERMS", "ATLAS_CONDITIONS"):
    os.environ.pop(k, None)
os.environ["ATLAS_OFFER_TERMS"] = "0"      # (2026-12-08) on by default now; these tests read the off path
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import conditions as C, price_terms as P, search, store, writer  # noqa: E402

SITE = "https://kettle.test/"
_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, ?, '100 Main St', 'osm')",
                (store.cell_of(40.7845, -73.9775), SITE))
    con.commit()
    return con


def R(title, items=None, price=None, summary=None, **kw):
    return {"title": title, "summary": summary or title, "items": items or [], "price": price, **kw}


def I(name, price=None, **kw):
    return {"name": name, "price": price, "regular_price": None, **kw}


def kinds(ch):
    return [c["kind"] for c in ch]


# ------------------------------------------------------------------------------------------------ range / from
def test_2026_12_22_an_amount_off_stored_as_the_items_price_is_no_price():
    def items(title, its, quote=None):
        row = {"title": title, "summary": title, "price": its[0][1], "items": [{"name": n, "price": p} for n, p in its]}
        got = P.changes_of(row, [quote or title], [], [], ("amount_off",))
        return got and ([(i["name"], i["price"]) for i in got[0]["set"]["items"]], got[0]["set"]["price"])
    assert items("Late night: $6 schooners, $2 off kettle marga", [("schooners", 6.0), ("kettle marga", 2.0)]) == \
        ([("schooners", 6.0), ("kettle marga ($2 off)", None)], 6.0)
    assert items("$3 off large pizzas every Wednesday", [("large pizza", 3.0)]) == ([("large pizza ($3 off)", None)], None)
    # the same amount stated as a price too, or off something else: left alone
    assert not items("$2 off wine, $2 tacos", [("tacos", 2.0)])
    assert not items("$5 off brunch, burger $5", [("burger", 5.0)])
    assert not items("Burger $5", [("burger", 5.0)])
    row = {"title": "Das Boot discounts, Thu", "items": [{"name": "pbr das boot 20oz", "price": 5.0}]}
    for page in ("$5 off 42oz das boot. pbr das boot 20oz $5", "$5 off 42oz das boot. $5 pbr das boot 20oz"):
        assert not P.changes_of(row, ["$5 off 42oz das boot pbr das boot 20oz"], [page], [], ("amount_off",)), "the page prices it"
    row = {"title": "Late night $2 off draft beer", "items": [{"name": "draft beer", "price": 2.0}]}
    assert P.changes_of(row, [], ["weekdays $2 draft beer. late nite $2 off draft beer"], [], ("amount_off",)), "that price is another offer's"
    assert not items("$3 Off the Tee tacos", [("off the tee taco", 3.0)]), "a name"
    assert not items("$3 off wine and cocktails", [("shrimp cocktail (each)", 3.0)]), "another item"
    assert items("$2 off flights", [("beer flights, $2 off", 2.0)]) == ([("beer flights, $2 off", None)], None), "said once"


def test_range_stored_as_floor_gets_its_max():
    # P338 shape: "$10-$12 pizza" stored as a flat $10
    row = R("$10-$12 pizza and $5 beer on Sundays", [I("pizza", 10.0), I("beer", 5.0)], 10.0)
    ch = P.changes_of(row, ["game night special join us for $10-$12 pizza & $5 beer"], [], [])
    assert kinds(ch) == ["range"], ch
    its = ch[0]["set"]["items"]
    assert its[0]["price_max"] == 12.0 and "price_max" not in its[1], its
    # P001 shape: the floor copied over a group the range names; the quote's wider "$4-$8" does not decide
    row = R("Happy hour 3-5pm: $4-$5 bites and hand rolls, $6 sake and beer, $8 cocktails",
            [I("tuna rice bites", 4.0), I("hand rolls", 4.0), I("edamame", 4.0), I("draft beer", 6.0)], 4.0,
            summary="Happy hour: $4-$5 food specials, $6-$8 drink and cocktail specials")
    ch = P.changes_of(row, ["temaki happy hour $4-$8 specials | 3 pm-5 pm monday-thursday"], [], [])
    its = ch[0]["set"]["items"]
    assert [i.get("price_max") for i in its] == [5.0, 5.0, 5.0, None], its   # $6 is said alone: no max for it


def test_range_not_when_it_sums_up_priced_items_or_the_floor_is_said_alone():
    # "fajitas $19-$28" over items priced 19, 23, 27: the range is the list's spread, each item has its price
    row = R("Lunch: fajitas $19-$28", [I("chicken fajitas", 19.0), I("steak fajitas", 27.0), I("combo fajitas", 23.0)])
    assert P.changes_of(row, ["fajitas $19-$28"], [], []) == []
    # "$6 sake" is said alone beside "$6-$8 drinks": the $6 item is a flat price
    row = R("$6 sake and $6-$8 drinks", [I("sake", 6.0)])
    assert P.changes_of(row, ["$6 sake, $6-$8 drinks"], [], []) == []
    # a range that names another thing, over one item at its floor ("$4-$7 drinks" over "domestic beers $4")
    row = R("Happy hour: $8-$10 bites, $4-$7 drinks", [I("domestic beers", 4.0)])
    assert P.changes_of(row, ["$8-$10 bites, $4-$7 drinks"], [], []) == []
    # a clock span is no price range
    row = R("$5 drafts 4-7pm", [I("drafts", 5.0)])
    assert P.changes_of(row, ["$5 drafts 4-7pm"], [], []) == []


def test_from_price_said_of_each_item():
    # P046 shape
    row = R("Happy hour bites from $6, spirits from $6, wines by the glass from $6.50, cocktails from $7.50",
            [I("bites", 6.0), I("spirits", 6.0), I("wines by the glass", 6.5), I("hand-crafted cocktails", 7.5)], 6.0)
    ch = P.changes_of(row, ["bites starting at $6 · spirits from $6 · wines by the glass from $6.50 · "
                            "hand-crafted cocktails from $7.50"], [], [])
    assert kinds(ch) == ["from"] and all(i.get("price_from") for i in ch[0]["set"]["items"]), ch
    # "lunch specials from $11.99" over items with their own prices: the floor is the list's, not the $11.99 dish's
    row = R("Lunch specials from $11.99", [I("tamal en cazuela", 11.99), I("milanesa de pollo", 17.99)])
    assert P.changes_of(row, ["lunch specials from $11.99"], [], []) == []


# ------------------------------------------------------------------------------------------------ missing prices
def test_fill_price_one_amount_in_quote_and_title():
    # P322 shape
    row = R("1 medium 2-topping pizza, 10 wings and 2-liter soda for $29.99",
            [I("medium 2-topping pizza"), I("10 wings"), I("2-liter soda")], deal_type="bundle")
    ch = P.changes_of(row, ["pizza, wings & soda deal - 1 medium 2-topping pizza + 10 wings + 2l soda for $29.99"], [], [])
    assert kinds(ch) == ["fill_price"] and ch[0]["set"] == {"price": 29.99}, ch       # three items: the row's price
    one = R("Taco Tuesday: 3 tacos and a margarita for $20", [I("3 tacos and a margarita")], deal_type="bundle")
    ch = P.changes_of(one, ["taco tuesday 3 tacos and a margarita for $20"], [], [])
    assert ch[0]["set"]["price"] == 20.0 and ch[0]["set"]["items"][0]["price"] == 20.0, ch


def test_fill_price_never_a_saving_a_minimum_or_two_offers():
    for title, quote in (("Big game meal: 20 wings and 2 sides, save up to $5", "save up to $5 on the big game meal"),
                         ("Half-price wine bottles over $50", "half-price wine bottles over $50"),
                         ("Wed: 20% off appetizers and $20 hookahs", "20% off appetizers and $20 hookahs"),
                         ("Free meal with a $20 day pass", "free meal with a $20 day pass"),
                         ("Kids eat free on $15+ orders", "kids eat free on $15+ orders"),
                         ("Wine flight (regular $25)", "wine flight regular $25"),
                         ("Pizza deal $20 or $25 with wings", "pizza $20, with wings $25")):
        row = R(title, [I("thing")], deal_type="special")
        assert [c for c in P.changes_of(row, [quote], [], []) if c["kind"] == "fill_price"] == [], title


def test_free_item_price_zero():
    # P061 shape: "a happy hour beer on us" with the title's "Free" only
    row = R("Free happy hour beer with a large bites item or burger at lunch",
            [I("happy hour beer with large bites item or burger")], deal_type="happy_hour")
    ch = P.changes_of(row, ["order a large bites item or burger and enjoy a happy hour beer on us!"], [], [])
    assert kinds(ch) == ["free"] and ch[0]["set"]["price"] == 0.0 and ch[0]["set"]["items"][0]["price"] == 0.0, ch
    for title, quote in (("Free wifi and $5 beers", "free wifi"), ("Gluten-free pizza night", "gluten-free pizza"),
                         ("Free side with a $10 burger", "free side with any $10 burger")):
        assert P.changes_of(R(title, [I("x")]), [quote], [], []) == [], title


def test_quote_items_from_a_listed_quote():
    # P072 shape: no items, no price; the quote lists them and the title states the same amounts
    row = R("Happy hour: $5 bottled beer, $6 draft beer, $9 classic margaritas, all tacos $1, Mon 3-6pm")
    ch = P.changes_of(row, ["happy hour: $5 bottled beer, $6 draft beer, $9 classic margaritas, all tacos $1 off. "
                            "holidays and special events excluded. dine in only"], [], [])
    assert kinds(ch) == ["quote_items"], ch
    its = ch[0]["set"]["items"]
    assert [(i["name"], i["price"]) for i in its] == [("bottled beer", 5.0), ("draft beer", 6.0),
                                                      ("classic margaritas", 9.0), ("all tacos ($1 off)", None)], its
    assert ch[0]["set"]["price"] == 5.0
    # a quote with a clause that is no "$N thing" entry: nothing
    assert P.changes_of(R("Happy hour $5 beer $6 wine"), ["happy hour: $5 beer, wine all night"], [], []) == []


def test_item_price_from_the_page_beside_the_quote():
    page = ("taco tuesday special tacos available only on tuesdays! cdmx ribeye taco $8.00 ea sinaloan shrimp $7.00 ea "
            "fried fish taco $6.00 ea adobada fries $11.99 michelada $8.5 " + "x " * 400 + "michelada $12")
    row = R("Taco Tuesday specials", [I("sinaloan shrimp", 7.0), I("fried fish taco", 6.0), I("michelada")])
    ch = P.changes_of(row, ["sinaloan shrimp $7.00 ea fried fish taco $6.00 ea adobada fries $11.99"], [page], [SITE])
    assert kinds(ch) == ["item_price"] and ch[0]["set"]["items"][2]["price"] == 8.5, ch
    # an amount off is a deal wherever the page prints it (P102 shape); a wholly unpriced row takes only that
    page = "$ 3 off menu cocktails happy hour 3pm-6pm m-f " + "wine list " * 80 + "$ 3 off wine by the glass happy hour"
    row = R("$3 off menu cocktails, Mon-Fri 3-6pm", [I("menu cocktails"), I("wine by the glass")])
    ch = P.changes_of(row, ["$ 3 off menu cocktails happy hour 3pm-6pm m-f"], [page], [SITE])
    assert [i["name"] for i in ch[0]["set"]["items"]] == ["menu cocktails ($3 off)", "wine by the glass ($3 off)"], ch
    # a plain price for an item the row's own words discount ("half off select menu items and $10 humptinis")
    row = R("Half off select menu items and $10 humptinis", [I("humptinis", 10.0), I("select menu items")])
    assert P.changes_of(row, ["half off select menu items $10 humptinis"],
                        ["hump day half off select menu items $10 humptinis"], [SITE]) == []


def test_review_fixes_prices():
    # decimals are never cut short: "$13.99-$14.99:" is 14.99, not 14
    row = R("Dinner special $13.99-$14.99: entree", [I("entree a", 13.99), I("entree b", 13.99)])
    ch = P.changes_of(row, ["dinner special $13.99-$14.99: entree"], [], [])
    assert ch and ch[0]["set"]["items"][0]["price_max"] == 14.99, ch
    # a count or a clock after the dash is no range
    assert P.changes_of(R("$15 - 20 wings every Tuesday", [I("20 wings", 15.0)]), ["$15 - 20 wings"], [], []) == []
    assert P.changes_of(R("$3 - 4-6pm tacos", [I("tacos", 3.0), I("beer", 3.0)]), ["$3 - 4-6pm tacos and beer"], [], []) == []
    # a "$15+ orders" minimum is no floor
    assert P.changes_of(R("Free delivery on $15+ orders", [I("delivery", 15.0)]), ["free delivery on $15+ orders"], [], []) == []
    # fill_price prices the one item only when its name stands beside the amount
    row = R("Fall happy hour: oysters for $2.25 until 7pm", [I("fall happy hour drinks and food specials")])
    ch = P.changes_of(row, ["fall happy hour oysters for $2.25 until 7pm"], [], [])
    assert ch and ch[0]["set"] == {"price": 2.25}, ch


def test_review_fixes_meal_days_and_conditions():
    page = "lunch mon-fri 11am-3pm, sat-sun 10am-4pm"
    assert P.changes_of(R("Lunch combo $11", [I("lunch combo", 11.0)], 11.0), ["lunch combo $11"], [page],
                        ["https://kettle.test/x"], kinds=P.KINDS) == []
    for t in ("A 3% fee applies when paying with a credit card", "Prices 4% higher when you pay with a debit or credit card"):
        assert not [x for x in _cond("$5 burgers", quotes=[t]) + _cond("$5 burgers. " + t) if x[1] == "cardholders"], t
    for t in ("valid with any other order", "free chips with dine-in order"):
        assert not [x for x in _cond("Free chips", quotes=[t]) if x[0] == "with_purchase"], t


# ------------------------------------------------------------------------------------------------ meal hours
def test_meal_hours_from_the_lunch_menu_page():
    # P227 shape: the row names no meal; every page it cites is the lunch menu, which states one lunch window
    page = ("our menus lunch menu dinner menu lunch menu saturdays & sundays 12pm - 4pm panuozzo + salad $15 sangria "
            "sundays $15 pitcher of sangria limit 1 per table of 4 hours sat-sun: lunch 12pm - 4pm")
    row = R("$15 pitcher of sangria on Sundays", [I("pitcher of sangria", 15.0)], 15.0, days=[6])
    ch = P.changes_of(row, ["sangria sundays $15 pitcher of sangria limit 1 per table of 4"], [page],
                      ["https://kettle.test/lunch-menu/"])
    assert kinds(ch) == ["meal_hours"] and ch[0]["set"] == {"start_time": "12:00", "end_time": "16:00"}, ch
    # the same row also cited on the dinner menu: no
    assert P.changes_of(row, ["sangria sundays $15"], [page],
                        ["https://kettle.test/lunch-menu/", "https://kettle.test/dinner-menu/"]) == []
    # its own words carry a schedule word ("every Thursday"): the lunch page's hours are not its
    row2 = R("$1 oysters every Thursday", [I("oysters", 1.0)], 1.0, days=[3])
    assert P.changes_of(row2, ["$1 oysters"], [page], ["https://kettle.test/lunch-menu/"]) == []
    # the window's days must include the row's (a Wednesday row under a Sat-Sun lunch)
    row3 = R("$15 sangria pitcher on Wednesdays", [I("sangria", 15.0)], 15.0, days=[2])
    assert P.changes_of(row3, ["sangria $15"], [page], ["https://kettle.test/lunch-menu/"]) == []


def test_meal_hours_end_filled_and_disagreeing_windows_refused():
    page = "lunch special a sushi set $20 lunch time 12:00 pm - 2:30 pm (monday - friday) dinner 5pm - 10pm"
    row = R("$20 weekday lunch special: sushi set", [I("sushi set", 20.0)], 20.0, days=[0, 1, 2, 3, 4],
            start_time="12:00")
    ch = P.changes_of(row, ["lunch special a sushi set $20"], [page], [SITE])
    assert ch and ch[0]["set"] == {"start_time": "12:00", "end_time": "14:30"}, ch
    page2 = page + " weekend lunch 11am - 3pm"
    assert P.changes_of(row, ["lunch special a sushi set $20"], [page2], [SITE]) == []
    # an implausible lunch window (a nav "lunch 5pm-10pm") is refused
    assert P.changes_of(R("Lunch combo $11", [I("combo", 11.0)], 11.0), ["lunch combo $11"],
                        ["lunch 5pm - 10pm"], [SITE]) == []


def test_meal_hours_available_line_after_the_quote():
    # P350 shape
    page = ("your new favorite lunch break! mix and match two of your tex-mex favorites, including crispy tacos. served "
            "with rice, beans, chips & salsa - all for just $11.95! make lunch festive with a lil rita for only $3.95! "
            "available 11 am-3 pm. explore our lunch menu")
    row = R("Lunch combo: any two tex-mex favorites for $11.95", [I("lunch combo", 11.95)], 11.95)
    ch = P.changes_of(row, ["mix and match two of your tex-mex favorites, including crispy tacos. served with rice, "
                            "beans"], [page], [SITE])
    assert ch and ch[0]["set"] == {"start_time": "11:00", "end_time": "15:00"}, ch


# ------------------------------------------------------------------------------------------------ served shape
def test_served_item_and_answer_say_the_range_and_the_floor():
    d = {"items": json.dumps([{"name": "pizza", "price": 10.0, "price_max": 12.0},
                              {"name": "spirits", "price": 6.0, "price_from": True}, {"name": "beer", "price": 5.0}])}
    its = search._items(d, 8)
    assert its == [{"name": "pizza", "price": 10.0, "price_max": 12.0}, {"name": "spirits", "price": 6.0,
                                                                        "price_from": True},
                   {"name": "beer", "price": 5.0}], its
    assert search._price_said(its[0]) == "$10-$12" and search._price_said(its[1]) == "from $6"
    assert search._price_said(its[2]) == "$5"


# ------------------------------------------------------------------------------------------------ job + write point
def _seed(con, did, title, items, quote, page, url=SITE, price=None, found_by=None, start=None, days=None):
    at = "2031-11-28T10:00:00+00:00"
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, price, deal_type, days, start_time, "
                "channel, trust, status, first_seen, last_checked, found_by) VALUES (?, 'venue', 'node/7', ?, ?, ?, ?, "
                "'special', ?, ?, 'in_store', 'confirmed', 'active', ?, ?, ?)",
                (did, title, title, json.dumps(items), price, json.dumps(days) if days else None, start, at, at,
                 found_by or "pageset:" + url))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'kettle.test', 'venue_site', ?, 1, ?)", (did, url, quote, at))
    con.execute("INSERT OR REPLACE INTO page_snapshot (hash, text, chars, url, at) VALUES (?, ?, ?, ?, ?)",
                (did + "h", page, len(page), url, at))


def test_job_dry_run_apply_and_undo():
    con = fresh_db()
    _seed(con, "d1", "$10-$12 pizza and $5 beer", [I("pizza", 10.0), I("beer", 5.0)], "$10-$12 pizza & $5 beer",
          "specials $10-$12 pizza & $5 beer", price=10.0)
    _seed(con, "d2", "Wings, pizza and soda for $29.99", [I("wings"), I("pizza"), I("soda")],
          "wings + pizza + soda for $29.99", "deals wings + pizza + soda for $29.99", url=SITE + "deals")
    _seed(con, "d3", "$15 sangria pitcher", [I("sangria pitcher", 15.0)], "sangria sundays $15 pitcher of sangria",
          "lunch menu saturdays & sundays 12pm - 4pm sangria sundays $15 pitcher of sangria", url=SITE + "lunch-menu/",
          price=15.0, days=[6])
    _seed(con, "d4", "$7 burger", [I("burger", 7.0)], "smash burger $7", "menu smash burger $7 fries",
          url=SITE + "menu", price=7.0)
    _seed(con, "d5", "Happy hour: $5 beer, $6 wine", [], "happy hour: $5 beer, $6 wine", "hh happy hour: $5 beer, "
          "$6 wine", url=SITE + "hh", found_by="rolling:kettle.test/")
    con.commit()
    assert "d3" not in {o["deal_id"] for o in P.plan(con)["rows"]}    # meal_hours: not a default kind (read A)
    p = P.plan(con, kinds=P.KINDS)
    by = {o["deal_id"]: o for o in p["rows"]}
    assert set(by) == {"d1", "d2", "d3", "d5"}, by
    assert kinds(by["d5"]["changes"]) == ["quote_items"]            # a parser row: the price rules only
    assert con.execute("SELECT price FROM deals WHERE deal_id='d2'").fetchone()[0] is None          # dry run
    log = str(TMP / f"pt{_n[0]}.jsonl")
    done = P.apply(con, p, log)
    assert done["rows"] == 4, done
    assert json.loads(con.execute("SELECT items FROM deals WHERE deal_id='d1'").fetchone()[0])[0]["price_max"] == 12.0
    assert con.execute("SELECT price FROM deals WHERE deal_id='d2'").fetchone()[0] == 29.99
    assert tuple(con.execute("SELECT start_time, end_time FROM deals WHERE deal_id='d3'").fetchone()) == ("12:00", "16:00")
    assert con.execute("SELECT start_time FROM time_window WHERE deal_id='d3'").fetchone()[0] == "12:00"
    assert con.execute("SELECT COUNT(*) FROM deal_change WHERE source=?", (P.SOURCE,)).fetchone()[0] == 4
    assert P.plan(con, kinds=P.KINDS)["rows"] == []                    # idempotent
    try:
        P.apply(con, p, log)
        raise AssertionError("an existing log must not be reused")
    except FileExistsError:
        pass
    con.execute("UPDATE deals SET price=31 WHERE deal_id='d2'")         # changed since by another writer
    con.commit()
    u = P.undo(con, log)
    assert u == {"changed_since": 1, "undone": 3}, u
    assert "price_max" not in json.loads(con.execute("SELECT items FROM deals WHERE deal_id='d1'").fetchone()[0])[0]
    assert con.execute("SELECT end_time FROM deals WHERE deal_id='d3'").fetchone()[0] is None
    assert con.execute("SELECT COUNT(*) FROM time_window WHERE deal_id='d3' AND end_time IS NOT NULL").fetchone()[0] == 0
    assert con.execute("SELECT price FROM deals WHERE deal_id='d2'").fetchone()[0] == 31


def test_owner_decided_rows_are_skipped():
    con = fresh_db()
    _seed(con, "d1", "$10-$12 pizza", [I("pizza", 10.0)], "$10-$12 pizza", "specials $10-$12 pizza", price=10.0)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2031-11-28T10:00:00+00:00', 'd1', 'node/7', 'restore', 'owner read', 'owner')")
    con.commit()
    p = P.plan(con)
    assert p["rows"] == [] and p["skipped"].get("owner_decided") == 1, p


def _write(con, title, items, quote, page, url=SITE, price=None):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title, "items": items, "price": price,
           "deal_type": "price_point", "days": [6], "start_time": None, "end_time": None, "trust": "confirmed",
           "status": "active", "channel": "in_store"}
    ev = [{"url": url, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": "2031-11-28T10:00:00+00:00"}]
    did = writer.write_local(con, row, {}, ev, source="pageset:" + url, page_text=page, page_url=url,
                             fetched_at="2031-11-28T10:00:00+00:00")
    con.commit()
    return did, row


def test_write_point_and_the_switch():
    con = fresh_db()
    did, _row = _write(con, "$10-$12 pizza on Sundays", [I("pizza", 10.0)], "$10-$12 pizza", "sun $10-$12 pizza",
                       price=10.0)
    its = json.loads(con.execute("SELECT items FROM deals WHERE deal_id=?", (did,)).fetchone()[0])
    assert its[0]["price_max"] == 12.0, its
    page = "lunch menu saturdays & sundays 12pm - 4pm sangria sundays $15 pitcher"
    did2, _ = _write(con, "$15 sangria pitcher", [I("sangria pitcher", 15.0)], "sangria sundays $15 pitcher", page,
                     url=SITE + "lunch-menu/", price=15.0)
    # (review) not at the write point: hours a re-read adds are "not stated for this offer" to rewrite_check
    assert tuple(con.execute("SELECT start_time, end_time FROM deals WHERE deal_id=?", (did2,)).fetchone()) == \
        (None, None)
    p = P.plan(con, kinds=("meal_hours",))
    P.apply(con, p, str(TMP / f"wp{_n[0]}.jsonl"))
    _write(con, "$15 sangria pitcher", [I("sangria pitcher", 15.0)], "sangria sundays $15 pitcher", page,
           url=SITE + "lunch-menu/", price=15.0)                       # a re-read keeps the job's hours
    assert tuple(con.execute("SELECT start_time, end_time FROM deals WHERE deal_id=?", (did2,)).fetchone()) == \
        ("12:00", "16:00")
    assert not con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND status='unverified'", (did2,)).fetchone()
    os.environ["ATLAS_PRICE_TERMS"] = "0"
    try:
        con = fresh_db()
        did, _ = _write(con, "$10-$12 pizza on Sundays", [I("pizza", 10.0)], "$10-$12 pizza", "sun $10-$12 pizza",
                        price=10.0)
        its = json.loads(con.execute("SELECT items FROM deals WHERE deal_id=?", (did,)).fetchone()[0])
        assert "price_max" not in its[0], its
    finally:
        os.environ.pop("ATLAS_PRICE_TERMS", None)


# ------------------------------------------------------------------------------------------------ conditions RULES 3
def _cond(title, summary=None, quotes=(), items=None):
    return [(c["kind"], c["value"], c["applies_to"], c["source"]) for c in
            C.derive({"title": title, "summary": summary or title, "items": items or [], "start_time": None,
                      "end_time": None}, list(quotes))]


def test_conditions_title_only_terms_of_the_evening_gate():
    # P009 / P054: a quote's plain "in our lounge" read when the row's own words name the lounge
    c = _cond("Mon-Fri 4-6pm lounge happy hour: $5 off lounge menu", quotes=[
        "visit us monday - friday in our lounge from 4 - 6pm and enjoy $5 off our lounge menu"])
    assert ("location_in_venue", "lounge", None, "quote") in c, c
    c = _cond("Happy hour: $10 wings", "Bar-area happy hour Monday to Friday", ["happy hour available in the bar area "
                                                                                "monday - friday from 1:00 - 4:00."])
    assert ("location_in_venue", "bar area", None, "quote") in c, c
    # ... and not when its own words name no place ("sit at the bar and enjoy" is no restriction of this row)
    assert not [x for x in _cond("$5 drafts daily", quotes=["sit in the bar and enjoy $5 drafts"])
                if x[0] == "location_in_venue"]
    # P037: the cantina
    c = _cond("$4 happy hour specials", "$4 happy hour specials (In the cantina)", ["$4 specials in the cantina."])
    assert any(x[0] == "location_in_venue" and x[1] == "cantina" for x in c), c
    # P161 / P043 / P269: coupon holders, cardholders, a rewards exclusive
    c = _cond("$64.99 family deal", "$64.99 family deal (coupon from chuckecheese.com required)")
    assert ("audience", "coupon holders", None, "summary") in c, c
    assert not [x for x in _cond("$5 off, no coupon needed") if x[1] == "coupon holders"]
    c = _cond("50% off beverages when paying with a Capital One card", quotes=[
        "capital one cardholders get 50% off all handcrafted beverages"])
    assert ("audience", "cardholders", None, "quote") in c, c
    c = _cond("Kids eat free, Mon-Thu", "Kids eat free, Mon-Thu (Club Luna Rewards exclusive; redeem in the app)")
    assert ("audience", "members", None, "summary") in c, c
    # P281 / P178: what must be bought
    assert ("with_purchase", "paleta", None, "quote") in _cond("Free topping with any paleta purchase", quotes=[
        "free topping with any paleta purchase! limited time only!"])
    assert ("with_purchase", "sandwich", None, "quote") in _cond("Free cream cheese on a sandwich", quotes=[
        "free cream cheese, sliced cheese and extra veggies on your sandwich."])
    for junk in ("with qualifying purchase of a drink", "with the purchase of", "dine in with us or order ahead",
                 "with their first order", "with the initial order"):
        assert not [x for x in _cond("Free soda", quotes=[junk]) if x[0] == "with_purchase" and
                    x[1] in ("qualifying", "the", "us or", "their first", "initial")], junk
    # P246: the discount is off the whole list
    c = _cond("$1 off well drinks, house wines, house drafts and select seltzers, daily 3-6pm")
    assert ("discount", "amount", "well drinks, house wines, house drafts and select seltzers", "title") in \
        [(k, v, a, s) for k, v, a, s in c], c
    c = _cond("$5 off lounge menu and specialty cocktails, $10 select wines")
    assert [x for x in c if x[0] == "discount"][0][2] == "lounge menu and specialty cocktails", c
    # P103: the last hour before close
    assert ("day_part", "last_hour", None, "title") in _cond("Last hour: $7 2 slices & soda, daily")


def test_add_on():
    """(2026-12-23, "$1 lunch combo: any burger or sandwich with a side and fountain drink") The price of what is added is
    never the price of the whole; a price for the whole, a list and a row already said right stay as they are."""
    q = "order any melt or bowl and add a side and fountain drink for just $2. only dine-in mon to fri"
    say = "add a side and fountain drink to any melt or bowl for $2"
    r = R("$2 lunch combo: any melt or bowl with a side and fountain drink, dine-in Mon-Fri until 3pm",
          [I("any melt or bowl + side + fountain drink", 2.0)], 2.0,
          "For $2 you can order any melt or bowl with a side and fountain drink, dine-in only, until 3pm.")
    g, _why = P.add_on_of(r, [q])
    assert g == {"title": f"Lunch combo: {say}, dine-in Mon-Fri until 3pm", "summary": f"A{say[1:]}, dine-in only, until 3pm.",
                 "items": [I("side and fountain drink added to any melt or bowl", 2.0)]}, g
    assert P.add_on_of({**r, **g}, [q]) is None                              # said right: nothing more to do

    def title(t, quote):
        return (P.add_on_of(R(t), [quote]) or [{}])[0].get("title")
    # the label and the limits stay, the page's words name both parts, the title's capitals stay
    assert title("Lunch combo Mon-Fri: any melt or bowl plus a side and fountain drink for $2, dine-in", q) == \
        f"Lunch combo Mon-Fri: {say}, dine-in"
    assert title("Weekday lunch, any melt or bowl with a side and fountain drink for $2", q) == f"Weekday lunch: {say}"
    assert title("$2 for any melt or bowl with a side and fountain drink", q) == f"A{say[1:]}"
    assert title("Melt with Old Bay chips and a drink for $5.50", "add old bay chips and a drink to a melt for only $5.50") == \
        "Add Old Bay chips and a drink to a melt for $5.50"
    assert title("Any bagel with a hash brown and coffee for $5.50", "add a hash brown and a coffee to any bagel order $5.50") == \
        "Add a hash brown and a coffee to any bagel for $5.50"
    g = P.add_on_of(R("Make any melt a combo with chips for $2", [I("melt combo with chips", 2.0)]),
                    ["make any melt a combo with chips for $2"])[0]
    assert g == {"items": [I("chips added to any melt", 2.0)]}, g
    for t, quote in (
            ("$2 side and fountain drink with any melt or bowl", q),
            ("Order any melt or bowl, add a side and fountain drink for $2", q),
            ("Any melt or bowl with a side and fountain drink $12", q),                      # another price
            ("Any melt or bowl with a side and fountain drink $2, wings $6", q),             # two prices: not one sentence
            ("Any melt or bowl on Sundays with a side and fountain drink for $2", q),        # a limit in the middle
            ("Any melt or bowl 11am-3pm with a side and fountain drink for $2", q),
            ("Bagel with a coffee for $6", "start with a bagel and add a coffee. all for only $6"),
            ("Bagel with a coffee for $6", "order a bagel and add a coffee, all for only $6"),
            ("Melt with a draft beer for $15", "order any melt and add a draft beer for $15 total"),
            ("Salad with a drink for $9", "salad meal add a drink to any salad $9"),         # the sentence prices the meal
            ("Tacos and $5 drafts", "$3 tacos + $5 drafts")):
        assert title(t, quote) is None, (t, title(t, quote))
    con = fresh_db()                                                         # the write point, and a second read of it
    for _ in range(2):
        did, _row = _write(con, r["title"], [dict(i) for i in r["items"]], q, q, price=2.0)
        got = con.execute("SELECT title, price, status FROM deals WHERE deal_id=?", (did,)).fetchone()
        assert tuple(got) == \
            (f"Lunch combo: {say}, dine-in Mon-Fri until 3pm", 2.0, "active"), tuple(got)
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1


if __name__ == "__main__":
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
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
