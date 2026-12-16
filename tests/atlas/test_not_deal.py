"""Offline tests for "Non-deal classes at the write point" (2026-12-06, ingest-filter; atlas/not_deal.py, the step in
writer.write_local, doubt.py reason `not_a_deal`, `jobs not-deals`; docs/DECISIONS.md).

Fixture rows are invented (venues, offers and prices made up, shaped like the rows the 12-06 gate, the watched-gap
read and the sibling-terms read judged not a deal). No network (sockets refused), no model. Own temporary DB.

    .venv/bin/python tests/atlas/test_not_deal.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_notdeal_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ["ATLAS_NOT_DEAL"] = "1"              # (the hold's tests; the default is off)
os.environ["ATLAS_ROW_CHECK"] = "0"   # (2026-12-10) the row check is on by default; its own tests are test_row_check.py
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import doubt, not_deal as N, store, tiers, writer  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)

SITE = "https://kettle.test/"
AT = "2031-11-28T10:00:00+00:00"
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


def C(title, summary=None, quote=None, gates=(), basis=()):
    c = N.classify({"title": title, "summary": summary or title}, {"gate": list(gates), "basis": list(basis)},
                   [quote] if quote else [])
    return c["class"] if c else None


# ------------------------------------------------------------------------------------------------ per_user
def test_signup_first_order_app_download_rewards():
    for t in ("Free appetizer when you sign up for Kettle Rewards",
              "Free dessert for joining the mobile club",
              "$5 off your next order for signing up",
              "10% off your first online order",
              "15% off first online order with code get15",
              "Free cinnamon sticks with your first app order",
              "20% off for new online customers, through Dec 31",
              "10% off your first meal, Monday to Friday, for first-time diners",
              "Free taco with app download",
              "$10 off for new rewards members",
              "25 bonus rewards points for signing up",
              "$5 off your next take out order for VIP sign-ups"):
        assert C(t) == "per_user", t
    # the page's words, when the extraction said signup_reward
    assert C("Free chips & queso next visit", quote="sign up for friends of the kettle and receive free chips & queso",
             basis=["signup_reward"]) == "per_user"


def test_birthday_referral_points_pitch():
    assert C("Free dessert on your birthday") == "per_user"
    assert C("Free dessert or champagne for birthdays and anniversaries") == "per_user"
    assert C("Free smoothie for referring a friend to Kettle Rewards") == "per_user"
    assert C("Rewards: $5 off next order for every 100 points") == "per_user"
    assert C("Rewards: 100 points = $5 off, 400 points = $20 off") == "per_user"
    assert C("Stamp card: free slice after 10 stamps") == "per_user"
    assert C("7% cash back: earn $10 after every $150 spent") == "per_user"
    assert C("Free coffee deal for rewards members ordering in the app",
             "Listed as an example of exclusive rewards deals when ordering in the app", gates=["loyalty", "app"]) == "per_user"


def test_offers_every_member_gets_and_conditions_are_left_alone():
    for t, s in (("$5 shakes on Thursdays for loyalty members", "Loyalty members get a $5 shake on Thursdays; the app "
                                                                "sign-up is required."),
                 ("Wednesday: 12% off online order of $10 or more with code happywed", "On Wednesdays, registered app "
                  "users get 12% off an order of $10 or more."),
                 ("Rewards members: $5 off when you spend $10 on the chicken bucket", "Rewards members get $5 off when "
                  "they spend $10; membership sign-up is free."),
                 ("Happy hour: 15% off all sandwiches, 1pm-4pm Mon-Fri", "Walk-in happy hour on weekdays, with no "
                                                                         "ticket or sign-up needed."),
                 ("Locals Club: 25% off food & beverages, $1 beer on sign-up, daily", None),
                 ("$34.99 five-course prix fixe with a complimentary drink, Monday-Thursday", "Requires loyalty "
                  "sign-up; bar dining only."),
                 ("Free big slice of pizza for open mic performers on the first Tuesday of the month", "Performers who "
                  "sign up and perform get one free slice."),
                 ("$1 off a draft on the first Friday of the month, after a Friday class", "Join any Friday class."),
                 ("No cover with guest list sign-up", None),
                 ("Buy 3 pollos con tajadas, get the 4th free on Fridays", None),
                 ("Sunday Miller Lite bucket $25; buy 5, get the 6th free", None),              # blind read P082
                 ("50% off select cocktails, beer and wine, every day", "Every single day with no app or punch card."),  # P008
                 ("Happy hour: $2 Irish point oysters, $5 beers, Mon-Fri 4-7pm", None),
                 ("$1 old fashioned, Thu 5-8pm", "A one-off for the bar's birthday; no date stated."),
                 ("Military: 10% off the check", "Excludes alcohol and gift card purchases."),
                 ("$5 burger and a beer, Mondays", "Join us every Monday.")):
        assert C(t, s, gates=["loyalty", "signup", "new_customer"]) is None, t


# ------------------------------------------------------------------------------------------------ private_event
def test_party_packages_catering_and_group_minimums():
    assert C("$530 banquet dinner, Mon-Fri", "Minimum 10 persons") == "private_event"
    assert C("Birthday party package: $25 per child, pizza and soda") == "private_event"
    assert C("Private event buyout from $2,000") == "private_event"
    assert C("10% off catering orders over $200") == "private_event"
    assert C("Holiday party platters $95", "Catering menu; order 48 hours ahead") == "private_event"
    assert C("Brunch prix fixe: $20, $30 or $50 for groups of 8+, daily until 3pm") == "private_event"
    assert C("$45 early bird 3-hour open bar, 3-10pm", "Any 3-hour period; listed under private parties") == "private_event"


def test_tables_of_friends_beer_names_and_exclusions_are_left_alone():
    for t, s in (("$4 Coors Light and Coors Banquet drafts on Sundays", None),
                 ("$5 bowling per person for groups of 4+, Mon 6pm-12am", None),
                 ("Buy one entree get one free for parties of 2+", None),
                 ("Free pizza with drink purchase for happy hour parties of 6+", None),
                 ("Weekend brunch buffet $25.99 per person", "21% gratuity added to parties of 5 or more."),
                 ("Lunch prix fixe $45, Mon-Fri 11am-4pm", "Regular dining only, not for private events or group bookings."),
                 ("Weekday happy hour 3-7pm at the bar", "Happy hour is closed Mon 12/7 for a private event."),
                 ("10% off dine-in and takeout with a valid student ID", "Not valid on delivery or catering."),
                 ("Bottomless bloody marys & mimosas, 2-hour package $25, Saturday & Sunday brunch", None),
                 ("$1 wings, minimum 10, on Mondays", None)):
        assert C(t, s) is None, t


# ------------------------------------------------------------------------------------------------ ticketed
def test_tickets_admission_classes_and_trips():
    assert C("New Year's Eve party tickets from $35, Thu Dec 31") == "ticketed"
    assert C("Cookie Chalet $25 ticket: three cookies, icing, toppings, Sat Dec 12 12-3pm") == "ticketed"
    assert C("After-party: $10 entry + complimentary drink, until 11:30pm") == "ticketed"
    assert C("Pasta-making class $75 per person, first Thursdays") == "ticketed"
    assert C("Paint & sip, $45, Sat from 3pm") == "ticketed"
    assert C("Bus trip to the 76ers game, $210") == "ticketed"
    assert C("Lights & Flights: custom candle and wine flight, $45, Wed Dec 16", "Ticketed monthly collab") == "ticketed"


def test_ticket_holder_perks_free_classes_and_offers_inside_events_are_left_alone():
    for t, s in (("10% off with your same-day theater ticket stub", None),
                 ("$3 tacos with Baby Buck line dancing tickets, from 8pm", None),
                 ("Free Latin dance lessons, Thu 8:30-9:30pm", None),
                 ("Free pottery class with any dish purchase, Thursdays 5-7pm", None),
                 ("$5 bloody marys during NFL Sunday Ticket games", None),
                 ("$12 mimosas or $55 bottle of bubbly during holiday drag brunch", "The event itself is a ticketed show."),
                 ("$10 cocktails, daily 6-7pm", "Every day unless there is a ticketed event"),
                 ("Exclusive bottle special: 2 bottles for $399, Thu Dec 31", "New Year's Eve party; tickets required"),
                 ("Friday after class: 2 for $12 mix & match rails, Fri 8pm-2am", None),
                 ("$15 Tour 18 sampler platter (choice of 3), Fri 11am-9pm", None),
                 ("Members: 20% off lessons, league, food & drinks", None),
                 ("No cover and $5 drafts on Fridays", None)):
        assert C(t, s) is None, t


# ------------------------------------------------------------------------------------------------ holiday_menu
def test_plain_price_holiday_menus():
    assert C("Christmas Eve prix fixe, $85 per person, Thu Dec 24 4-9pm") == "holiday_menu"
    assert C("Thanksgiving dinner $65") == "holiday_menu"
    assert C("Christmas buffet: $99.95 adults, $24.95 kids 12 and under, Fri Dec 25") == "holiday_menu"
    assert C("New Year's Eve: open bar, passed bites, DJ, champagne, $150 pp, Thu Dec 31 10pm-1am") == "holiday_menu"
    assert C("Easter brunch $18 per person") == "holiday_menu"
    assert C("Christmas prime rib dinner to go: $325, $595 or $1,190, Thu Dec 24 11am-3pm") == "holiday_menu"


def test_holiday_offers_with_a_saving_and_holidays_as_date_bounds_are_left_alone():
    for t, s, q in (("Mother's Day brunch $60, moms get a free mimosa", None, None),
                    ("Thanksgiving dinner $65", None, "thanksgiving dinner $65 per person - kids eat free"),
                    ("Valentine's Day dinner for two $99 (save $30)", None, None),
                    ("St. Patrick's Day: $5 Guinness and $6 Jameson", None, None),
                    ("$30 prime rib frites on Tuesdays through the Tuesday before New Year's Eve dinner service", None, None),
                    ("Taco Tuesday $2 tacos (except Christmas dinner service)", None, None),
                    ("Lunch prix fixe $29 Monday - Friday 11am - 4pm", None, None),          # owner question open
                    ("Sunday brunch: 2 courses with mimosas, $50 per person", None, None)):  # owner question open
        assert C(t, s, q) is None, t


# ------------------------------------------------------------------------------------------------ gift_card
def test_gift_card_bonuses_only_when_the_offer_is_the_card():
    assert C("Buy $50 in gift cards, get a $10 bonus card, through Dec 31") == "gift_card"
    assert C("Holiday e-gift card deal: 20% bonus") == "gift_card"
    assert C("6 free boneless wings with a $15+ app order", "Minimum $15 excluding alcohol, tax and gift cards") is None
    assert C("Trivia Tuesday: win a $25 gift card, $4 drafts") is None
    assert C("Whisky Tuesdays: 50% off a select pour", "Try 8 of the 14 and receive a $50 gift card") is None


def test_review_false_positives():
    for t, sm in (("2 Point Conversion football package $60.95 + tax, through Feb 15", None),
                  ("3 Point Play: 3 tacos and a beer for $12", None),
                  ("$5 off for every $25 spent on Tuesdays", None),
                  ("New Year's Day brunch: $25 bottomless mimosas", None),
                  ("$30 bottomless mimosas Easter brunch", None),
                  ("Mardi Gras menu: $8 hurricanes, $12 po'boys, $26 crawfish boil", None),
                  ("2-course holiday prix fixe lunch from $29, daily 11am-3pm through Dec 23", None),
                  ("Festive menu: 3 courses $40, daily through Dec 30", None),
                  ("Trivia night: $4 drafts, $25 gift card for the winning team", None),
                  ("Happy hour $5 drafts, Mon-Fri 4-6pm", "Download our app to see the menu and for directions"),
                  ("Taco Tuesday: $2 tacos", "Sign up for our newsletter to get updates"),
                  ("Family meal deal $39.99 feeds 4", "Also available for catering"),
                  ("Event menu: $5 beers during Padres home games", None),
                  ("Complimentary magnum of champagne for parties of 10 or more", None),
                  ("Ticket to Ride board game night: $3 drafts", None)):
        assert C(t, sm) is None, t
    assert C("Rewards: $5 off for every $50 spent") == "per_user"
    assert C("Free taco when you download our app", "Download our app and get a free taco") == "per_user"


def test_review_write_point_reads_the_quote_as_stored():
    con = fresh_db()
    long_q = ("christmas eve dinner $65 per person " + "with all the trimmings and sides " * 5 +
              "and a complimentary glass of prosecco")
    assert len(long_q) > 200 and "complimentary" not in long_q[:N.QUOTE_STORED]
    did = _write(con, "Christmas Eve dinner $65, Thu Dec 24", long_q)
    # the stored quote is cut before "complimentary": the write point and the read agree on the stored words
    assert (holds.row_key(con, N.HOLD_KEY + did) is not None) == \
        (did in doubt.doubts(con, [did]))


def test_review_switch_off_with_marks_present_changes_nothing_and_brand_rows_are_left():
    con = fresh_db()
    _seed(con, "d1", "Free dessert on your birthday", "free dessert on your birthday")
    con.commit()
    N.apply(con, N.plan(con), str(TMP / f"sw{_n[0]}.jsonl"))
    os.environ["ATLAS_NOT_DEAL"] = "0"
    try:
        assert doubt.doubts(con, ["d1"]) == {} and doubt.counts(con)["not_a_deal"] == 0
    finally:
        os.environ["ATLAS_NOT_DEAL"] = "1"
    assert N.mark_at_write(con, "b1", {"scope": "brand", "title": "10% off your first order"}, {}, []) is None


def test_plain_menu_prices_and_set_meals_are_not_touched():
    for t in ("Chorizo burrito $8.65", "$1 wings all day every day", "Bottomless brunch $26.99 with entree purchase",
              "The ube solo $15: cake slice + latte + flan", "Happy hour Mon-Fri 3-6pm: $5 drafts, $7 wine",
              "Two large pizzas $24.95", "Kids eat free on Tuesdays with an adult entree"):
        assert C(t) is None, t


# ------------------------------------------------------------------------------------------------ hold, write point, job
def _write(con, title, quote, tags=None, summary=None, deal_id=None):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": summary or title,
           "items": [{"name": "item", "price": 5.0}], "deal_type": "special", "days": None, "start_time": None,
           "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store"}
    if deal_id:
        row["deal_id"] = deal_id
    ev = [{"url": SITE, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": AT}]
    did = writer.write_local(con, row, tags if tags is not None else {}, ev, source="pageset:" + SITE,
                             page_text="specials " + quote + " menu", page_url=SITE, fetched_at=AT)
    con.commit()
    return did


def test_write_point_stores_the_row_with_its_reason_and_holds_it():
    con = fresh_db()
    did = _write(con, "10% off your first online order", "10% off your first online order",
                 {"gate": ["new_customer"], "basis": ["signup_reward"]})
    ok = _write(con, "$5 drafts on Mondays", "monday $5 drafts")
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "active"     # stored
    m = json.loads(holds.row_key(con, N.HOLD_KEY + did)[0])
    assert m["class"] == "per_user" and "first" in m["why"] and m["by"] == "write", m
    assert holds.row_key(con, N.HOLD_KEY + ok) is None
    assert doubt.doubts(con, [did, ok]) == {did: "not_a_deal"}
    for d in (did, ok):
        tiers.write(con, d, "stated", [], None, SITE, AT)
    con.commit()
    got = tiers.load(con, [did, ok])
    assert got[did]["tier"] == "unserved" and got[ok]["tier"] == "stated", got
    assert doubt.counts(con)["not_a_deal"] == 1


def test_a_rewrite_that_is_no_longer_a_class_lifts_the_hold_and_the_switch_turns_it_off():
    con = fresh_db()
    did = _write(con, "10% off your first online order", "10% off your first online order")
    assert doubt.doubts(con, [did]) == {did: "not_a_deal"}
    # read time: the row's words changed under the mark (a merge that does not come through the writer)
    con.execute("UPDATE deals SET title='10% off online orders', summary='10% off online orders' WHERE deal_id=?", (did,))
    con.execute("UPDATE evidence SET quote='10% off online orders' WHERE deal_id=?", (did,))
    con.commit()
    assert doubt.doubts(con, [did]) == {}
    # write time: the mark itself goes
    did2 = _write(con, "Free taco with app download", "free taco with download")
    assert N.HOLD_KEY + did2 in {p + i for p in holds.KINDS for i in holds.every(con, p)}
    _write(con, "Free taco with any drink", "free taco with any drink", deal_id=did2)
    assert N.HOLD_KEY + did2 not in {p + i for p in holds.KINDS for i in holds.every(con, p)}
    did3 = _write(con, "Free dessert on your birthday", "free dessert on your birthday")
    for off in ("0",):                  # (2026-12-08) unset is on now: 0 is the off path
        os.environ["ATLAS_NOT_DEAL"] = off
        try:
            assert doubt.doubts(con, [did3]) == {}
            did4 = _write(con, f"$5 off for signing up ({off})", "sign up and get $5 off")
            assert holds.row_key(con, N.HOLD_KEY + did4) is None
        finally:
            os.environ["ATLAS_NOT_DEAL"] = "1"
    assert doubt.doubts(con, [did3]) == {did3: "not_a_deal"}


def _seed(con, did, title, quote, gates=(), basis=()):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, channel, trust, "
                "status, first_seen, last_checked, found_by) VALUES (?, 'venue', 'node/7', ?, ?, '[]', 'special', "
                "'in_store', 'confirmed', 'active', ?, ?, ?)", (did, title, title, AT, AT, "pageset:" + SITE))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'kettle.test', 'venue_site', ?, 1, ?)", (did, SITE, quote, AT))
    for dim, vals in (("gate", gates), ("basis", basis)):
        for v in vals:
            con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, ?, ?)", (did, dim, v))


def test_job_dry_run_apply_and_undo():
    con = fresh_db()
    _seed(con, "d1", "Free appetizer when you sign up for Kettle Rewards", "sign up, get a free app",
          gates=["signup", "new_customer"], basis=["signup_reward"])
    _seed(con, "d2", "New Year's Eve party tickets from $35, Thu Dec 31", "tickets start at $35")
    _seed(con, "d3", "Christmas Eve prix fixe, $85 per person", "christmas eve prix fixe $85 per person")
    _seed(con, "d4", "$7 burger and a beer on Mondays", "monday: burger and a beer $7")
    _seed(con, "d5", "$5 off for signing up", "sign up & get $5 off")
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES (?, 'd5', 'node/7', "
                "'restore', 'owner says serve', 'owner')", (AT,))
    con.commit()
    n_changes = con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0]
    p = N.plan(con)
    by = {o["deal_id"]: o["class"] for o in p["rows"]}
    assert by == {"d1": "per_user", "d2": "ticketed", "d3": "holiday_menu"}, by
    assert p["skipped"] == {"owner_decided": 1} and p["active_venue_rows"] == 5, p
    assert len(holds.every(con, 'hold_not_deal:')) == 0     # dry run
    log = str(TMP / f"nd{_n[0]}.jsonl")
    done = N.apply(con, p, log)
    assert done["rows"] == 3 and done["per_user"] == 1, done
    assert doubt.doubts(con, ["d1", "d2", "d3", "d4", "d5"]) == {d: "not_a_deal" for d in ("d1", "d2", "d3")}
    # the rows themselves are untouched: still active, same history
    assert {r[0] for r in con.execute("SELECT status FROM deals")} == {"active"}
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == n_changes
    p2 = N.plan(con)
    assert p2["rows"] == [] and p2["marked_already"] == 3, p2                     # idempotent
    try:
        N.apply(con, p, log)
        raise AssertionError("an existing log must not be reused")
    except FileExistsError:
        pass
    assert N.plan(con, classes=("ticketed",))["marked_already"] == 1
    # a mark the write point replaced since is left alone by the undo
    holds.put(con, N.HOLD_KEY, "d1", json.dumps({"class": "per_user", "why": "x", "at": AT, "by": "write"}))
    con.commit()
    u = N.undo(con, log)
    assert u == {"changed_since": 1, "undone": 2}, u
    assert doubt.doubts(con, ["d1", "d2", "d3"]) == {"d1": "not_a_deal"}


def test_owner_restore_after_the_mark_wins():
    con = fresh_db()
    _seed(con, "d1", "Free dessert on your birthday", "free dessert on your birthday")
    con.commit()
    N.apply(con, N.plan(con), str(TMP / f"own{_n[0]}.jsonl"))
    assert doubt.doubts(con, ["d1"]) == {"d1": "not_a_deal"}
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2099-01-01T00:00:00+00:00', 'd1', 'node/7', 'restore', 'owner says serve', 'owner')")
    con.commit()
    assert doubt.doubts(con, ["d1"]) == {}


def test_the_job_is_registered_store_only():
    from dealfinder.atlas import jobs
    assert "not-deals" in jobs.STORE_ONLY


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
