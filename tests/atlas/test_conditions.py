#!/usr/bin/env python3
"""Typed deal conditions (2026-12-06; atlas/conditions.py; docs/DECISIONS.md "Deal conditions as a stored field"): the
pure rules, the write at upsert, the sig a reader checks, the served row / object / gate packet, the store-only
backfill `jobs conditions` (dry run, apply with a log, undo) and the off switch; and the heading-set hours of
atlas/quote_times.py (heading_clause, fill_heading, `jobs quote-times --headings`).

Offline (a socket guard), invented venues, a temp DB; the model is never called.

    .venv/bin/python tests/atlas/test_conditions.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_cond_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_CONDITIONS"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import conditions as C, quote_times as Q, store  # noqa: E402


def row(title, summary=None, st=None, en=None, days=None, items=None):
    return {"title": title, "summary": summary, "start_time": st, "end_time": en, "days": days, "items": items or []}


def kinds(conds):
    """(kind, value, amount) of every condition but the discount terms (test_discount_is_a_structured_term)."""
    return [(c["kind"], c["value"], c["amount"]) for c in conds if c["kind"] != "discount"]


def discounts(conds):
    return [(c["value"], c["amount"], c["applies_to"]) for c in conds if c["kind"] == "discount"]


# ---------------------------------------------------------------- the pure rules: the ten rows of the 12-06 gate

def test_the_gate_rows_get_their_condition():
    # P102: a purchase named in the quote's bracket
    c = C.derive(row("$5 all-you-can-eat tacos, $6 cazadores, Tue 5-10pm", st="17:00", en="22:00"),
                 ["taco junkie tuesdays $5 all you can eat tacos from 5-10pm (with purchase of a beverage) $6 cazadores"])
    assert kinds(c) == [("with_purchase", "a beverage", None)] and c[0]["source"] == "quote", c
    assert c[0]["text"] == "with purchase of a beverage", c
    # P135: a minimum, the group with its age limit from the summary, dine-in only, a per-table limit
    c = C.derive(row("Kids eat free on Tuesdays, up to two kids' meals per table with a $10 adult food purchase",
                     "On Tuesdays, up to two kids' meals per table or check are free with a $10 adult food purchase; "
                     "dine-in only, kids 12 and under."),
                 ["tuesday kids eat free up to two kids' meals per table/check with a $10 adult food purchase."])
    got = {k[0]: k for k in kinds(c)}
    assert got["min_spend"] == ("min_spend", None, 10.0) and got["audience"] == ("audience", "kids", None), c
    assert "dine_in_only" in got and "limit" in got, c
    assert "12 and under" in next(x for x in c if x["kind"] == "audience")["text"], c
    # P149 / P261 / P292: "with entrée", "with the purchase of an entrée or sandwich", in the summary only
    c = C.derive(row("Complimentary drink with brunch entrée, Sat & Sun 11am-4pm", st="11:00", en="16:00"),
                 ["entreés one complimentary bellini, bloody mary, mimosa, screwdriver, coffee, tea, or juice with entrée."])
    assert kinds(c) == [("with_purchase", "entrée", None)], c
    c = C.derive(row("60-minute bottomless cocktails $29.99 with entrée",
                     "(Requires purchase of an entrée or sandwich; $29.99 cash or $30.89 card)", st="11:00", en="16:00"),
                 ["enjoy 60 minutes of bottomless beverages for $29.99 (cash) or $30.89 (card) with the purchase of an "
                  "entrée or sandwich."])
    assert kinds(c) == [("with_purchase", "an entrée or sandwich", None)], c
    c = C.derive(row("$9 steak appetizers with entrée purchase, Fri 10:30am-5pm",
                     "$9 steak appetizers, Fri 10:30am-5pm (During Friday lunch, with the purchase of one entrée per "
                     "person at the table.)", st="10:30", en="17:00"),
                 ["lunch-sized portions of perry's filet mignon fridays only appetizers, each only $9 during lunch"])
    assert kinds(c) == [("with_purchase", "one entrée", None)] and c[0]["source"] == "summary", c
    # P167 / P456 / P480: minimum spend, one figure or two
    c = C.derive(row("Free personal queso with $15 purchase, Mon"), ["monday: free personal queso with $15 purchase"])
    assert kinds(c) == [("min_spend", None, 15.0)], c
    c = C.derive(row("$25 add-on: 90 minutes bottomless mimosas",
                     "$25 add-on, Sat & Sun 11am-3pm (Add to any lunch/brunch item over $10; 90 minutes)",
                     st="11:00", en="15:00"),
                 ["bottomless brunch $25.00 add 90 minutes of bottomless mimosas & bloody marys to any lunch / brunch "
                  "item over $10"])
    assert kinds(c) == [("min_spend", None, 10.0)], c
    c = C.derive(row("Senior (55+) 10% off", "Senior (55+) 10% off (Minimum purchase $11.50 at lunch, $12.50 at dinner; "
                                             "excludes specials and happy hour items)"),
                 ["senior discount for 55+. get 10% off minimum purchase of $11.50 for lunch. get 10% off minimum "
                  "purchase of $12.50 for dinner. excludes any specials happy hour"])
    assert kinds(c) == [("min_spend", None, 11.5), ("min_spend", None, 12.5), ("audience", "seniors", None),
                        ("limit", None, None)], c             # (2026-12-22) "excludes specials and happy hour items"
    assert discounts(c) == [("percent", 10.0, None)], c
    assert next(x for x in c if x["kind"] == "min_spend")["text"] == "get 10% off minimum purchase of $11.50 for lunch", c
    # ("$11.50": the dot is no sentence break)
    # P316: "in the bar & lounge" is the summary's statement; (price-terms, RULES 3) the quote's plain "in the bar &
    # lounge" is read too now that the row's own summary names the same place, so the quote is the source
    c = C.derive(row("Social hour: $10 signature cocktails",
                     "Monday-Saturday 5-6:30pm social hour in the bar & lounge: $10 signature cocktails.",
                     st="17:00", en="18:30"),
                 ["join us monday-saturday from 5-6:30 pm in the bar & lounge, where sweeping views set the scene."])
    assert kinds(c) == [("location_in_venue", "bar & lounge", None)] and c[0]["source"] == "quote", c
    # P469: a group
    c = C.derive(row("10% off for USD students and staff, Monday through Thursday",
                     "USD students and staff get 10% off Monday through Thursday."),
                 ["usd students and staff 10% off monday through thursday"])
    assert kinds(c) == [("audience", "students", None), ("audience", "employees", None)], c      # "students and staff"


def test_day_part_only_for_a_row_with_no_hours():
    # the four meal-period rows of the gate (P162, P243, P323, P326): the limit is a meal period with no clock hours
    for title, summary, want in (
            ("Lunch specials $14.95-$17.95 cash: sushi, sashimi, teriyaki", None, "lunch"),
            ("Early bird entrées $10 chicken marsala, veal parmigiana", None, "early_bird"),
            ("Tuesday lunch special: buffalo chicken wrap $17", None, "lunch"),
            ("Monday bento special: teriyaki chicken bento $11.99",
             "On Mondays, the teriyaki chicken bento is $11.99 as a lunch special; the excerpt gives no hours.", "lunch"),
            ("Happy hour: $10 bar bites, shots and wine", None, "happy_hour"),
            ("Late night happy hour: $6 house liquor", None, "late_night"),
            ("Sundays: $9 mimosas at brunch", None, "brunch")):
        c = C.derive(row(title, summary), [])
        assert kinds(c) == [("day_part", want, None)], (title, c)
    # stored hours are the limit: no day_part beside them
    assert C.derive(row("Lunch specials $14.95", st="11:00", en="15:00"), []) == []
    assert C.derive(row("Lunch specials $14.95", en="15:00"), []) == []
    assert C.derive(row("All-day happy hour: drink specials starting at $3, daily"), []) == []
    # a dish named for a meal, two meals, or a meal in a negative: none
    for title, summary in (("Breakfast burrito $5", None), ("$12 lunch box", None), ("Dinner for two $50", None),
                           ("10% off lunch or dinner", "10% off at lunch specials and dinner specials"),
                           ("Senior 10% off", "excludes specials and happy hour items"),
                           ("$5 wings", "Not valid during happy hour")):
        assert [x for x in C.derive(row(title, summary), []) if x["kind"] == "day_part"] == [], (title, summary)
    # the quote lines never give a day part: another offer's heading often stands in them
    assert C.derive(row("$5 premium tequila shots on Tuesdays"), ["happy hour monday - friday 3-6pm $5 tequila shots"]) == []


def test_nothing_is_guessed():
    none = [
        (row("$5 juices, Tue", "$5 juices, Tue (No code, app or minimum; price applied at checkout)"), ["tuesday - $5 juices"]),
        (row("10% off orders with code 10OFF", "Enter the code to take 10% off (no minimum stated)."), []),
        (row("$20 house bottle of wine", None), ["$20 house bottle wine with purchase of $20 bottle list"]),
        (row("10% off direct online orders"), ["order get 10% off when you order online."]),
        (row("USD students & staff 10% off", "Dine in & to go, Monday through Thursday"), ["both locations · dine in & to go"]),
        (row("Taco Tuesday: 50% off select tacos"), ["sit at the bar and enjoy a great happy hour"]),
        (row("$9 tacos (3 per order), Tue"), ["platos de tacos 2 per order"]),
        (row("$1 wings, minimum 6 per order"), ["$1 wings 5-8 pm, minimum of 6 per order"]),
        (row("Burger with fries and a drink $12"), ["burger served with a drink $12"]),
        (row("Happy hour at the bar and in the dining room: $5 drafts", st="16:00", en="18:00"), []),
        (row("$29.99 per person bottomless brunch", st="11:00", en="15:00"), ["$29.99 per person"]),
        # a quote line of another offer on the page (it names a price the row does not state) is not read
        (row("Drink specials starting at $3, daily", st="15:00", en="18:00"),
         ["daily specials start at $3", "$6 small bites 3pm-6pm mon. - fri. $6 small bites menu is available for dine-in only."]),
        (row("All-day happy hour: drink specials starting at $3, daily"), []),
        # a quote line that runs on into the next offer: the group is not this row's (its own words do not name it)
        (row("Barbecue baby back ribs full rack for $16.99, Mon & Tue"),
         ["barbecue baby back ribs full rack for $16.99 barbecue baby back ribs tuesday kids 12 & under."]),
    ]
    for r, q in none:
        assert kinds(C.derive(r, q)) == [], (r["title"], C.derive(r, q))
    # the same words, stated: a condition
    # (read B, B045) "$15+ orders" is a minimum; the group its quote line names stays out, because the row's own
    # words do not name it (read C: a group taken from a quote line alone was another offer's 7 times in about 20)
    c = C.derive(row("BOGO free Coca-Cola fountain drink on $15+ orders, daily through Dec 31",
                     "(Once per day; one per transaction)"),
                 ["with qualifying purchase of a regular-sized coca-cola fountain drink, rewards members can enjoy a "
                  "second regular-sized coca-cola fountain drink for free on"])
    assert kinds(c) == [("min_spend", None, 15.0)], c
    for title, quote in (("$4.50 Bud drafts and half off American whiskeys, Mon",
                          "monday $4.50 bud drafts i 1/2 off american whiskeys tuesday service industry night"),
                         ("Happy hour: $14 nachos, Mon-Fri 12-3pm",
                          "happy hour welcomes non-ticket holders and is open to all ages"),
                         ("Happy hour Mon-Fri 3-7pm", "locals receive happy hour until 8pm with valid id")):
        assert [x for x in C.derive(row(title, st="12:00", en="15:00"), [quote]) if x["kind"] == "audience"] == [], title
    assert kinds(C.derive(row("Happy hour for non-ticket holders too", st="12:00", en="15:00"), [])) == []
    c = C.derive(row("Staff reverse happy hour Fri-Sat 7-9pm: half-off select bites",
                     "For American Dream employees only (American Dream ID required), Friday and Saturday 7-9pm.",
                     st="19:00", en="21:00"), [])
    assert kinds(c) == [("audience", "employees", None)], c
    assert kinds(C.derive(row("Staff picks: $9 burger and a beer", st="16:00", en="18:00"), [])) == []
    assert kinds(C.derive(row("Happy hour", "At the bar only: $5 drafts", st="16:00", en="18:00"), [])) == \
        [("location_in_venue", "bar", None)]
    assert kinds(C.derive(row("$4 margaritas, Mon-Fri 3-6pm", "(Bar and patio only)", st="15:00", en="18:00"), [])) == \
        [("location_in_venue", "bar & patio", None)]
    assert kinds(C.derive(row("$10 taco meal, Tue", "$10 taco meal, Tue (Dine-in only)"), [])) == [("dine_in_only", None, None)]
    assert kinds(C.derive(row("Half off wine"), ["not valid for take-out orders"])) == [("dine_in_only", None, None)]
    assert kinds(C.derive(row("$5 Heinekens during all matches", st="12:00", en="16:00"),
                          ["$5 heinekens during all matches"])) == [("during_event", "matches", None)]
    assert kinds(C.derive(row("$1.99 house margaritas, Mon", "(Limit 3 per guest; valid all day)"), [])) == \
        [("limit", None, None)]
    c = C.derive(row("Spend $15, save 15%; spend $25, save 25%"), ["spend $15, save 15%---- spend $25, save 25%"])
    assert [x["amount"] for x in c] == [15.0, 25.0], c
    for c in (C.derive(row("Kids eat free with adult entree, dine-in only, limit 2 per table, students at the bar only",
                           "with a $10 minimum purchase during bingo"), [])):
        assert set(c) == {"kind", "value", "amount", "applies_to", "text", "source"} and c["text"] and \
            c["kind"] in C.KINDS, c


def test_the_readers_own_note_is_a_condition():
    """(2026-12-22) the closing parenthesis ingest keeps: limits are told, descriptions and remarks are not."""
    c = C.derive(row("$25 bottomless brunch", "$25 bottomless brunch (Requires any entrée; 90 minutes; includes soup)",
                     st="10:00", en="14:00"), [])
    assert [(x["kind"], x["text"]) for x in c] == [("limit", "Requires any entrée"), ("limit", "90 minutes")], c
    # one a typed rule reads is said once
    assert kinds(C.derive(row("$5 wings", "$5 wings (Dine-in only)", st="10:00", en="14:00"), [])) == \
        [("dine_in_only", None, None)]
    for note in ("Includes soup or salad", "the page lists this price for members only", "Day taken from the heading"):
        assert C.note_of(f"$5 wings ({note})") == [], note
    r = C.with_note(row("$5 wings", "$5 wings (cash only)"), "bar only")
    assert C.note_of(r["summary"]) == ["cash only", "bar only"], r


def test_discount_is_a_structured_term():
    """(board #253) the 12-06 relabel: 24 of the 46 strict-only failures were a percent or dollar discount held only
    in the title, the items carrying no price."""
    for title, want in (
            ("25% off all wines by the bottle", [("percent", 25.0, "wines by the bottle")]),
            ("$5 off craft cocktails at Thursday happy hour", [("amount", 5.0, "craft cocktails")]),
            ("Happy hour Mon-Fri 3-6:15pm: $2 off all drinks and $2 off appetizers",
             [("amount", 2.0, "drinks"), ("amount", 2.0, "appetizers")]),
            ("Pasta Thursdays: $15 pastas, $18 Junction shrimp scampi and half off wine bottles",
             [("percent", 50.0, "wine bottles")]),
            ("Half-off domestic bottles and seltzers, 10-11pm Fridays", [("percent", 50.0, "domestic bottles and seltzers")]),
            ("Loaded nachos & papas $3 off, Sun 11am-11pm", [("amount", 3.0, "loaded nachos & papas")]),
            ("Tacos half off on Tuesdays, 2:00-8:00 pm", [("percent", 50.0, "tacos")]),
            ("Happy hour! 1/2 price appetizers |pizzas| wine| cocktails and more", [("percent", 50.0, "appetizers")]),
            ("Dark hour: $2 pilsners, $3 wine, $5 cocktails, $3 off appetizers", [("amount", 3.0, "appetizers")]),
            ("student 10% discount, Mon-Thu & Sun 11:30am-9pm", [("percent", 10.0, None)]),
            ("20% off for locals on Neat Nights, Wed", [("percent", 20.0, None)]),
            ("$1 off everything before the show, Mon Mar 8 4-7pm", [("amount", 1.0, "everything")]),
            # no discount: a price, a saving worded otherwise, a figure in a negative, a tier's condition
            ("Weekday happy hour: 20% off dine-in orders, 2:30-5 pm", [("percent", 20.0, "dine-in orders")]),
            ("Half-price bone-in wings every Monday, in store and pick-up", [("percent", 50.0, "bone-in wings")]),
            ("Buy one, get one half off pizzas on Monday", []), ("4pk 16oz cans, 2nd 50% off, Thu", []),
            ("$5 burgers", []), ("Save $4 with the combo", []), ("Not valid with 10% off coupons", []),
            ("Lunch specials $14.95-$17.95", [])):
        assert discounts(C.derive(row(title), [])) == want, (title, C.derive(row(title), []))
    # the title first, then the summary; never a quote line (another offer's "50% off" often stands in one)
    c = C.derive(row("Wine Wednesday", "Bottles of wine are 50% off on Wednesdays."), ["happy hour 50% off drafts"])
    assert discounts(c) == [("percent", 50.0, "bottles of wine")] and c[0]["source"] == "summary", c
    assert discounts(C.derive(row("Wine Wednesday"), ["wine wednesday 50% off bottles"])) == []
    c = C.derive(row("20% off for locals on Neat Nights, Wed"), [])
    assert [x["kind"] for x in c] == ["discount", "audience"] and c[1]["value"] == "locals", c
    assert c[0]["text"] == "20% off for locals on Neat Nights, Wed" and set(c[0]) == set(C.SERVED), c


def test_review_137_false_conditions():
    """The reviewer's rows (review of #137): each of these gave a plainly false condition."""
    none = [
        # day part: a period named only to place the offer beside it, or said not to apply
        (row("$10 burger and fries", "Listed directly after the happy hour items, but gives no days or hours"), []),
        (row("$6 wings", "continuing after the happy hour"), ["$6 wings all night"]),
        (row("Game day pricing: $5 drafts", "game day pricing replaces happy hour"), []),
        (row("Free wonton soup on large orders", "lunch special excluded"), []),
        (row("$5 drafts", "Available outside of happy hour"), []),
        # location: a food station, a place the row only points at, a name
        (row("Soup and salad bar only $22.95", st="11:00", en="15:00"), []),
        (row("$5 drafts on game days", "games are shown at the bar", st="11:00", en="15:00"), []),
        (row("$6.99 wings", "note: listed under 'join us at the bar'", st="11:00", en="15:00"), []),
        (row("Happy Hour at The Bar Room: $5 drafts", st="16:00", en="18:00"), []),
        (row("$5 drafts at The Patio on Lamont", st="16:00", en="18:00"), []),
        (row("Trivia night $5 drafts", "sign up at the bar for trivia", st="19:00", en="21:00"), []),
        # dine-in: another way to get it in the same clause
        (row("$10 burger", "available for dine-in or get it online or on our app for pick-up or delivery"), []),
        (row("$10 burger", "for dine-in as well as takeout"), []),
        (row("$10 burger", "on dine-in orders and to-go orders"), []),
        # with a purchase: what the offer comes with
        (row("Fajita dinner $48 per person", "all tables come with an order of chips and salsa $48 per person",
             st="17:00", en="21:00"), []),
        (row("$30 prix fixe", "Comes with entree, appetizer and dessert", st="17:00", en="21:00"), []),
        # during an event: no event, or one added to a schedule
        (row("$5 drafts", "During happy hour. Trivia at 7pm", st="16:00", en="18:00"), []),
        (row("$5 drafts", "during the week we show every match", st="16:00", en="18:00"), []),
        (row("$5 drafts Mon-Fri 3-6pm + during your favorite game", st="15:00", en="18:00"), []),
        # audience: a price tier, a thing not included
        (row("Brunch buffet: $99.95 adults, $24.95 kids 12 and under", st="10:00", en="14:00"), []),
        (row("$20 family meal", "Kids menu not included", st="16:00", en="20:00"), []),
        # minimum and limit
        (row("Lunch combo", "Ready in 15 min $10.", st="11:00", en="14:00"), []),
        (row("$5 wells", "No limit 2 pm to close", st="14:00", en="23:00"), []),
        (row("Wings 2 for 1 per person", st="14:00", en="23:00"), []),
    ]
    for r, q in none:
        assert kinds(C.derive(r, q)) == [], (r["title"], r["summary"], C.derive(r, q))
    # the same rules still read the true ones
    assert kinds(C.derive(row("$10 burger", "Dine-in only, no takeout"), [])) == [("dine_in_only", None, None)]
    assert kinds(C.derive(row("$10 burger", "Dine in only; not available for pick up or delivery"), [])) == \
        [("dine_in_only", None, None)]
    assert kinds(C.derive(row("Kids eat free with adult entree, Tue"), [])) == \
        [("audience", "kids", None), ("with_purchase", "adult entree", None)]
    assert kinds(C.derive(row("Happy hour: $5 drafts at the bar", st="16:00", en="18:00"), [])) == \
        [("location_in_venue", "bar", None)]
    assert kinds(C.derive(row("$5 Heinekens during all matches", st="12:00", en="16:00"), [])) == \
        [("during_event", "matches", None)]
    # discounts: no flat figure for "up to" or a range; the thing stops at the next price; "all you can eat"
    for title, want in (("Up to 50% off bottles", []), ("10-20% off wine", []),
                        ("Happy hour / $2 off drafts $2 off appetizers $2 off select wines $12 cocktail specials",
                         [("amount", 2.0, "drafts"), ("amount", 2.0, "appetizers"), ("amount", 2.0, "wines")]),
                        ("10% off all you can eat", [("percent", 10.0, "all you can eat")]),
                        ("$3 off food and buy-one-get-one drinks", [("amount", 3.0, "food")])):
        assert discounts(C.derive(row(title, st="16:00", en="18:00"), [])) == want, (title, C.derive(row(title), []))
    # an HTML entity is its character (a clause no longer ends at "&amp;"); a very long text is cut, not a slow path
    c = C.derive(row("Sweet &amp; spicy wings half off with a $10 purchase"), [])
    assert discounts(c) and all("&amp" not in x["text"] for x in c), c
    import time
    t0 = time.time()
    C.derive(row("50% off tacos and " * 8000, "with purchase of a drink " * 8000), ["dine-in only " * 8000])
    assert time.time() - t0 < 2.0, time.time() - t0
    # the stored rows and a served row read the same row: its items too, and its quote lines in any order
    r = {"title": "Wing night", "summary": None, "items": json.dumps([{"name": "wings", "price": 0.75}]),
         "start_time": None, "end_time": None}
    q = ["wings $0.75 each, dine-in only", "a second line"]
    assert kinds(C.derive(r, q)) == [("dine_in_only", None, None)] == kinds(C.derive(r, q[::-1]))
    assert kinds(C.derive({**r, "items": "[]"}, q)) == []            # without the item's price the line is another offer's
    assert C.row_sig(r, q) == C.row_sig({**r, "items": [{"name": "wings", "price": 0.75}]}, q[::-1])
    assert C.row_sig(r, q) != C.row_sig({**r, "items": "[]"}, q)


# ---------------------------------------------------------------- the stored rows

def fresh_db():
    con = store.connect()
    for t in ("deals", "tags", "evidence", "time_window", "deal_dish", "deal_condition", "venues", "deal_tier",
              "deal_change", "deal_override", "page_snapshot", "site_page", "meta"):
        con.execute(f"DELETE FROM {t}")
    con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, addr, website) VALUES "
                "('node/1', 'Queso House', 32.7157, -117.1611, ?, '1 Main St, San Diego, CA 92101', 'https://qh.example')",
                (store.cell_of(32.7157, -117.1611),))
    con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, addr, website) VALUES "
                "('node/2', 'Draft Room', 32.7160, -117.1611, ?, '5 Main St, San Diego, CA 92101', 'https://qh.example')",
                (store.cell_of(32.7160, -117.1611),))
    con.commit()
    return con


def put(con, did, title, summary=None, quote=None, st=None, en=None, days=None, url="https://qh.example/specials",
        gates=(), venue="node/1"):
    d = {"deal_id": did, "scope": "venue", "venue_id": venue, "title": title, "summary": summary, "items": [],
         "deal_type": "special", "days": days, "start_time": st, "end_time": en, "channel": "in_store",
         "trust": "confirmed", "found_by": "test"}
    ev = [{"url": url, "host": "qh.example", "kind": "venue_site", "quote": quote, "page_confirmed": 1}] if quote else []
    store.upsert_deal(con, d, {"gate": list(gates)}, ev)
    con.commit()
    return did


def test_upsert_writes_them_and_a_changed_row_goes_stale():
    con = fresh_db()
    put(con, "d1", "Free personal queso with $15 purchase, Mon", quote="monday: free personal queso with $15 purchase",
        days=[0])
    put(con, "d2", "$5 drafts, Mon-Fri 4-6pm", st="16:00", en="18:00", gates=("min_spend", "bar_only", "student"))
    assert C.of(con, "d1") == [{"kind": "min_spend", "amount": 15.0, "text": "monday: free personal queso with $15 purchase",
                                "source": "quote"}]
    assert C.of(con, "d2") == []                               # the extraction's bare gates never make a condition
    assert con.execute("SELECT COUNT(*) FROM deal_condition").fetchone()[0] == 1
    # a row changed by a write path that is not upsert_deal: the stored rows no longer match, and the reader takes
    # the rules' reading of the row as it is now, never the stale rows
    con.execute("UPDATE deals SET title='Free personal queso, Mon, $20 and up' WHERE deal_id='d1'")
    con.execute("UPDATE evidence SET quote='monday: free personal queso with $20 purchase' WHERE deal_id='d1'")
    con.commit()
    assert [c["amount"] for c in C.of(con, "d1")] == [20.0], C.of(con, "d1")
    assert con.execute("SELECT amount FROM deal_condition WHERE deal_id='d1'").fetchone()[0] == 15.0      # stale, unread
    d = {"deal_id": "d1", "title": "Free personal queso, Mon, $20 and up", "summary": None, "start_time": None,
         "end_time": None,
         "evidence": [{"url": "u", "quote": "monday: free personal queso with $20 purchase"}]}
    C.attach([d], C.load(con, ["d1"]))
    assert "conditions" not in d and [c["amount"] for c in C.for_row(d)] == [20.0]
    con.execute("UPDATE evidence SET quote='monday: free personal queso' WHERE deal_id='d1'")
    con.commit()
    assert C.of(con, "d1") == [] and C.for_row({**d, "evidence": []}) is None
    assert C.write_conditions(con, "d1") == 0 and con.execute("SELECT COUNT(*) FROM deal_condition").fetchone()[0] == 0
    # a deal that is gone leaves no rows
    con.execute("INSERT INTO deal_condition VALUES ('gone', 0, 'limit', NULL, NULL, NULL, 'limit 1', 'title', 'x')")
    assert C.write_conditions(con, "gone") == 0
    assert con.execute("SELECT COUNT(*) FROM deal_condition WHERE deal_id='gone'").fetchone()[0] == 0
    con.commit()


def test_served_in_the_row_the_object_and_the_gate_packet():
    from dealfinder.atlas import objects, search
    con = fresh_db()
    put(con, "d1", "Free personal queso with $15 purchase, Mon", quote="monday: free personal queso with $15 purchase",
        days=[0])
    put(con, "d2", "$5 drafts, Mon-Fri 4-6pm", quote="$5 drafts monday - friday 4-6pm", st="16:00", en="18:00",
        days=[0, 1, 2, 3, 4], venue="node/2")
    want = [{"kind": "min_spend", "amount": 15.0, "text": "monday: free personal queso with $15 purchase", "source": "quote"}]
    # the search row (full, lean and slim shapes), and a row without conditions has no key
    out = search.search(32.7157, -117.1611, limit=10, _now="2026-12-07T17:00:00-08:00")       # a Monday, 5pm
    rows = {d["id"]: d for d in out.get("deals", []) + out.get("also", [])}
    assert set(rows) >= {"d1", "d2"}, out
    assert rows["d1"]["conditions"] == [{"kind": "min_spend", "amount": 15.0}], rows.get("d1")     # lean: the typed part
    full = search.search(32.7157, -117.1611, limit=10, _now="2026-12-07T17:00:00-08:00", fields="full")
    assert {d["id"]: d for d in full["deals"]}["d1"]["conditions"] == want, full
    assert C.lean([{"kind": "limit", "text": "limit 3 per guest", "source": "summary"},
                   {"kind": "dine_in_only", "text": "dine-in only", "source": "quote"},
                   {"kind": "discount", "value": "percent", "amount": 10.0, "text": "10% off", "source": "title"}]) == \
        [{"kind": "limit", "text": "limit 3 per guest"}, {"kind": "dine_in_only"},
         {"kind": "discount", "value": "percent", "amount": 10.0}]
    assert "conditions" not in rows["d2"], rows["d2"]
    # the typed object
    o = objects.get_object("Deal", "d1")
    assert o["properties"]["conditions"] == want, o["properties"]
    assert "conditions" not in objects.get_object("Deal", "d2")["properties"]
    assert any(p["name"] == "conditions" and p["type"] == "json" for t in objects.describe()["object_types"]
               if t["id"] == "Deal" for p in t["properties"])
    assert objects.problems(objects.connect_ro()) == []
    # a row whose words changed outside upsert_deal: the object reads the rules now, not the stale stored rows
    con.execute("UPDATE deals SET title='Free personal queso, Mon' WHERE deal_id='d1'")
    con.execute("UPDATE evidence SET quote='monday: free personal queso' WHERE deal_id='d1'")
    con.commit()
    assert "conditions" not in objects.get_object("Deal", "d1")["properties"]
    con.execute("UPDATE deals SET title='Free personal queso with $15 purchase, Mon' WHERE deal_id='d1'")
    con.commit()
    assert objects.get_object("Deal", "d1")["properties"]["conditions"][0]["source"] == "title"
    con.execute("UPDATE evidence SET quote='monday: free personal queso with $15 purchase' WHERE deal_id='d1'")
    con.commit()
    # the gate's packet row: `conditions` beside the other stored fields; absent when the row has none
    terms = _packet_terms(con, "d1")
    assert terms["conditions"] == want and list(terms)[-2:] == ["marked", "quotes"], terms
    assert "conditions" not in _packet_terms(con, "d2")


def _packet_terms(con, did):
    """eval_gate's packet row for one deal (Store.terms reads only its connection)."""
    from dealfinder.atlas import eval_gate
    st = eval_gate.Store.__new__(eval_gate.Store)
    st.con = con
    return st.terms(did)["terms"]


def test_backfill_dry_run_apply_undo_and_the_switch():
    from dealfinder.atlas import jobs
    con = fresh_db()
    put(con, "d1", "Free personal queso with $15 purchase, Mon", quote="monday: free personal queso with $15 purchase")
    put(con, "d2", "Lunch specials $9.95", quote="lunch specials $9.95 gringo burrito")
    put(con, "d3", "$5 drafts, Mon-Fri 4-6pm", st="16:00", en="18:00")
    con.execute("DELETE FROM deal_condition")                  # rows stored before the field existed
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='d2'")
    con.commit()
    before = [tuple(r) for r in con.execute("SELECT * FROM deals ORDER BY deal_id")]
    r = C.backfill(con, "dry-run")
    assert (r["deals_changed"], r["conditions"], r["by_kind"]) == (1, 1, {"min_spend": 1}), r
    assert con.execute("SELECT COUNT(*) FROM deal_condition").fetchone()[0] == 0          # a dry run writes nothing
    assert C.backfill(con, "dry-run", all_rows=True)["deals_changed"] == 2
    log = str(TMP / "cond.jsonl")
    try:
        C.backfill(con, "apply")
        raise AssertionError("--apply without --log was accepted")
    except SystemExit:
        pass
    r = C.backfill(con, "apply", log=log, all_rows=True)
    assert r["deals_changed"] == 2 and C.of(con, "d1")[0]["amount"] == 15.0 and C.of(con, "d2")[0]["value"] == "lunch"
    assert [tuple(x) for x in con.execute("SELECT * FROM deals ORDER BY deal_id")] == before      # store-only: no deals column
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == 0
    assert C.backfill(con, "dry-run", all_rows=True)["deals_changed"] == 0                # idempotent
    # undo puts back what the log says, and leaves alone a deal written since
    con.execute("UPDATE deals SET title='Lunch and dinner specials $9.95' WHERE deal_id='d2'")
    C.write_conditions(con, "d2")
    con.commit()
    u = C.backfill(con, "undo", log=log)
    assert (u["undone"], u["changed_since"]) == (1, 1), u
    assert con.execute("SELECT COUNT(*) FROM deal_condition WHERE deal_id='d1'").fetchone()[0] == 0
    # the CLI: a dry run by default, --apply needs --log
    assert jobs.main(["conditions"]) == 0
    assert jobs.main(["conditions", "--apply"]) == 2
    assert jobs.main(["conditions", "--apply", "--no-backup", "--log", str(TMP / "cond2.jsonl")]) == 0
    assert C.of(con, "d1")[0]["amount"] == 15.0
    assert jobs.main(["conditions", "--undo", "--no-backup", "--log", str(TMP / "cond2.jsonl")]) == 0
    assert con.execute("SELECT COUNT(*) FROM deal_condition WHERE deal_id='d1'").fetchone()[0] == 0
    # the switch: nothing written, nothing served; the stored rows stay
    C.backfill(con, "apply", log=str(TMP / "cond3.jsonl"))
    n = con.execute("SELECT COUNT(*) FROM deal_condition").fetchone()[0]
    os.environ["ATLAS_CONDITIONS"] = "0"
    try:
        assert not C.on() and C.of(con, "d1") == []
        put(con, "d9", "Free chips with $20 purchase", quote="free chips with $20 purchase")
        assert con.execute("SELECT COUNT(*) FROM deal_condition").fetchone()[0] == n
        d = {"deal_id": "d1", "title": "x", "evidence": []}
        C.attach([d], C.load(con, ["d1"]))
        assert "conditions" not in d
        assert jobs.main(["conditions"]) == 2
    finally:
        os.environ.pop("ATLAS_CONDITIONS", None)
    assert C.of(con, "d1")[0]["amount"] == 15.0


def test_a_copy_made_before_the_table_still_reads():
    """A read-only copy of an older store has no deal_condition: the Deal view reads NULL, load() reads {}."""
    from dealfinder.atlas import objects
    con = fresh_db()
    put(con, "d1", "Free personal queso with $15 purchase, Mon", quote="monday: free personal queso with $15 purchase")
    old = TMP / "old.db"
    dst = sqlite3.connect(old)
    con.backup(dst)
    dst.execute("DROP TABLE deal_condition")
    dst.commit()
    dst.close()
    ro = objects.connect_ro(old)
    try:
        o = objects.get(ro, "Deal", "d1")
        assert o is not None and o["properties"]["conditions"] is None, o
        assert C.load(ro, ["d1"]) == {} and C.of(ro, "d1")[0]["amount"] == 15.0      # read by the rules, no table
        assert C.backfill(ro, "dry-run")["deals_changed"] == 1         # the plan is read without the table
    finally:
        ro.close()


# ---------------------------------------------------------------- heading-set hours (atlas/quote_times.py)

PAGE = ("our menu drinks food happy hour monday - friday 3pm - 6pm house margarita on the rocks, draft beer, "
        "house red and white wine, well cocktails, chips and salsa. dinner served nightly. taco tuesday all day: "
        "$3 tacos and $5 mexican lagers every tuesday")


def test_heading_clause_reads_only_the_rows_own_period_heading():
    hh = row("Happy hour: house margaritas, drafts and wine", days=[0, 1, 2, 3, 4])
    c, why = Q.heading_clause(PAGE, "house margarita on the rocks, draft beer, house red and white wine", hh)
    assert (c, why) == ("happy hour monday - friday 3pm - 6pm", None), (c, why)
    # a row that does not name the period: the heading above it is usually another offer's
    c, why = Q.heading_clause(PAGE, "house margarita on the rocks, draft beer, house red and white wine",
                              row("House margaritas and draft beer"))
    assert (c, why) == (None, "not_rows_period"), (c, why)
    # a weekday's own block between the heading and the quote
    c, why = Q.heading_clause("happy hour monday - friday 3pm - 6pm wine wednesday half off bottles of wine all day long",
                              "half off bottles of wine all day long", row("Happy hour: half off bottles of wine"))
    assert (c, why) == (None, "day_between"), (c, why)
    # a figure between the period word and the span: another item's window
    c, why = Q.heading_clause("dinner specials specials any taco 2.99 11am-2pm monday mole enchiladas 13.50",
                              "mole enchiladas 13.50", row("Dinner: mole enchiladas $13.50"))
    assert c is None and why in ("figure_before_span", "no_span_at_heading"), (c, why)
    # no clock at the heading, another period in between, an opening-hours line, no text, a quote not on the page
    for text, quote, r, want in (
            ("lunch specials served with soup or salad chirashi lunch $15.95 sashimi lunch $15.95", "sashimi lunch $15.95",
             row("Lunch specials $15.95"), "no_span_at_heading"),
            ("happy hour 3pm - 6pm drafts and wells. brunch favorites bottomless mimosas and bellinis for the table",
             "bottomless mimosas and bellinis for the table", row("Happy hour: bottomless mimosas"), "not_rows_period"),
            ("happy hour 3pm - 6pm drafts and wells and a long list of house cocktails and bar bites that goes on and on "
             "for a while, then again 9pm - 11pm burgers and wings and fries here",
             "burgers and wings and fries here", row("Happy hour: burgers and wings"), "span_between"),
            (None, "x", hh, "no_text"),
            (PAGE, "this line is nowhere on the page at all", hh, "quote_not_found")):
        c, why = Q.heading_clause(text, quote, r)
        assert (c, why) == (None, want), (text, c, why)


def test_review_137_a_period_named_to_set_the_row_apart_is_not_the_rows():
    """(review of #137, S2) each of these rows took the heading's window: it names the period only in a negative or
    a relative way, beside another period, or says "all day"."""
    hh = ("happy hour 3pm - 6pm: drafts and wells are discounted here. burger and fries with pickles, taco plate "
          "with rice and beans")
    for title, summary, page, quote in (
            ("$10 burger and fries", "Listed after the happy hour items; available all day", hh,
             "burger and fries with pickles"),
            ("Game day pricing on burger and fries", "Game day pricing replaces happy hour", hh,
             "burger and fries with pickles"),
            ("Taco plate $9", "Not valid during happy hour", hh, "taco plate with rice and beans"),
            ("Chef's tasting $65", "Dinner only; not offered at lunch",
             "lunch 11am - 2pm sandwiches and salads and the chef's tasting menu tonight", "chef's tasting menu tonight"),
            ("Late night happy hour $1 off drafts", "after 10pm", hh, "drafts and wells are discounted here")):
        r = row(title, summary)
        assert Q.heading_clause(page, quote, r) == (None, "not_rows_period"), (title, Q.heading_clause(page, quote, r))
        assert Q.fill_heading(r, set(), [(page, quote)])[0] == {}, title
    assert Q.names_period(row("Happy hour: drafts and wells"), "happyhour")
    assert not Q.names_period(row("Happy hour: drafts and wells", "all day Sunday"), "happyhour")
    assert not Q.names_period(row("Lunch and happy hour specials"), "happyhour")


def test_fill_heading_and_the_days_guard():
    q = "house margarita on the rocks, draft beer, house red and white wine"
    hh = row("Happy hour: house margaritas, drafts and wine", days=[0, 1, 2, 3, 4])
    patch, why, heads = Q.fill_heading(hh, set(), [(PAGE, q)])
    assert (patch, why, heads) == ({"start_time": "15:00", "end_time": "18:00"}, None,
                                   ["happy hour monday - friday 3pm - 6pm"]), (patch, why)
    # the row stores other days, or is stored every day while the heading names some: refused
    assert Q.fill_heading({**hh, "days": [5, 6]}, set(), [(PAGE, q)])[1] == "disagrees_with_stored"
    assert Q.fill_heading({**hh, "days": None}, set(), [(PAGE, q)])[1] == "disagrees_with_stored"
    # a row with no days stored and the marker: days and hours
    patch, why, _ = Q.fill_heading({**hh, "days": None}, {"days_unstated"}, [(PAGE, q)])
    assert patch == {"days": [0, 1, 2, 3, 4], "start_time": "15:00", "end_time": "18:00"} and why is None, (patch, why)
    # a row that has hours is never touched; two pages whose headings disagree: refused
    assert Q.fill_heading({**hh, "start_time": "16:00"}, set(), [(PAGE, q)])[1] == "nothing_empty"
    other = PAGE.replace("3pm - 6pm", "4pm - 7pm")
    assert Q.fill_heading(hh, set(), [(PAGE, q), (other, q)])[1] == "two_windows"


def test_heading_backfill_job_fills_logs_and_undoes():
    from dealfinder.atlas import jobs
    q = "house margarita on the rocks, draft beer, house red and white wine"
    o = {"title": "Happy hour: house margaritas, drafts and wine"}
    # the backfill: nothing without --headings; with it the row is filled, logged and undone
    con = fresh_db()
    put(con, "h1", o["title"], quote=q, days=[0, 1, 2, 3, 4], url="https://qh.example/menu")
    put(con, "h2", "House margaritas and draft beer", quote=q, days=[0, 1, 2, 3, 4], url="https://qh.example/menu")
    con.execute("INSERT INTO site_page (url, site, venue_id, text, read_at, src) VALUES (?,?,?,?,?,?)",
                ("https://qh.example/menu", "qh.example", "node/1", PAGE, "2026-12-06T00:00:00+00:00", "test"))
    con.commit()
    from dealfinder.atlas import page_set
    assert page_set.stored_text(con, "https://qh.example/menu")[0] == PAGE
    assert Q.backfill(con, "dry-run")["fill"] == 0
    r = Q.backfill(con, "dry-run", headings=True)
    assert (r["fill"], r["fill_via_heading"]) == (1, 1) and r["sample"][0]["deal_id"] == "h1", r
    assert r["heading_refused"] == {"not_rows_period": 1}, r
    log = str(TMP / "qt.jsonl")
    assert jobs.main(["quote-times", "--apply", "--headings-only", "--no-backup", "--log", log]) == 0
    got = con.execute("SELECT start_time, end_time FROM deals WHERE deal_id='h1'").fetchone()
    assert tuple(got) == ("15:00", "18:00"), tuple(got)
    assert tuple(con.execute("SELECT start_time, end_time FROM deals WHERE deal_id='h2'").fetchone()) == (None, None)
    ch = con.execute("SELECT status, reason FROM deal_change WHERE old_deal_id='h1'").fetchone()
    assert ch[0] == "backfilled" and "heading over its quote" in ch[1], tuple(ch)
    assert json.loads(open(log).readline())["via"] == "heading"
    # (review of #137, S6) the job writes the deals row and its windows, as before, and never deal_condition: the row's
    # stored conditions go stale with its hours and a reader takes the rules' reading (conditions.of)
    n_cond = con.execute("SELECT COUNT(*), GROUP_CONCAT(sig) FROM deal_condition").fetchone()
    assert [c["kind"] for c in C.of(con, "h1")] == []           # hours stored now: no day part served
    assert jobs.main(["quote-times", "--undo", "--no-backup", "--log", log]) == 0
    assert tuple(con.execute("SELECT start_time, end_time FROM deals WHERE deal_id='h1'").fetchone()) == (None, None)
    assert tuple(con.execute("SELECT COUNT(*), GROUP_CONCAT(sig) FROM deal_condition").fetchone()) == tuple(n_cond)
    assert [c["value"] for c in C.of(con, "h1")] == ["happy_hour"]


def test_2026_12_22_when_a_deal_is_off_is_shown():
    def limits(summary):
        return [c["text"] for c in C.derive({"title": "Happy hour: $5 drafts", "summary": summary}) if c["kind"] == "limit"]
    assert limits("$5 drafts, Mon-Fri 5-7pm; paused during special events and comedy shows.") == [
        "paused during special events and comedy shows"]
    assert limits("$5 drafts 3-6pm. Not valid on Padres home game days.") == ["Not valid on Padres home game days"]
    assert limits("$5 drafts during Padres games") == []


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} conditions tests passed")
