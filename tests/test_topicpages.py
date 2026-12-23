"""Food-first order and the topic pages (dealfinder/topicpages.py, geopages.section_of): offline, made-up rows.

    python3 tests/test_topicpages.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dealfinder import citypages as C  # noqa: E402
from dealfinder import devsite as D  # noqa: E402
from dealfinder import geopages as G  # noqa: E402
from dealfinder import topicpages as T  # noqa: E402

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=ZoneInfo("America/New_York"))          # a Tuesday
TOPIC = {t.slug: t for t in T.TOPICS}


def _d(title, venue="Cafe A", *, days=None, start=None, end=None, price=9.0, dtype="special", area=("Midtown", "/x/midtown"),
       checked="2026-12-15", host=None, addr="1 Main St", chain=False):
    vid = re.sub(r"\W", "", venue + addr).lower()
    return {"deal_id": vid + title, "venue_id": vid, "venue_name": venue, "title": title, "summary": "", "items": [],
            "deal_type": dtype, "days": days, "start_time": start, "end_time": end, "valid_from": None, "valid_to": None,
            "price": price, "savings_abs": None, "savings_pct": None, "checked": checked, "conditions": [],
            "source": f"https://{host or vid + '.example'}/deals", "addr": addr, "lat": 40.7, "lon": -74.0,
            "amenity": "restaurant", "website": None, "place_area": area, "chain": chain}


def _place(deals, n_deals=T.MIN_PLACE_DEALS):
    return {"name": "Testburg", "path": "/ca/testburg", "deals": deals, "listed": n_deals, "now": NOW, "zone": "Eastern",
            "locality": "Testburg", "region": "CA", "trail": [("/", "Home"), ("/ca/testburg", "Testburg")]}


def _lunches(n, **k):
    return [_d(f"${8 + i} lunch special with soup", f"Cafe {i}", start="11:00", end="15:00", price=8.0 + i, **k) for i in range(n)]


def test_ten_pages_open_with_todays_best_deal_and_ten_like_them_do_not():
    """The answer-first test (docs/GROWTH-SEO-GEO.md): every topic and every city is on both sides, the docs name the
    pages, and the sentence is a dated row of the page with its venue and hours, or it is not there."""
    both = {f"{c}/{t}" for c in T.TEST_CITIES for t in T.TEST_TOPICS}
    kept = both - T.ANSWER_FIRST
    assert len(T.ANSWER_FIRST) == len(kept) == 10 and T.ANSWER_FIRST < both and set(T.TEST_TOPICS) < set(TOPIC)
    for part in T.TEST_CITIES + T.TEST_TOPICS:
        assert any(part in p for p in T.ANSWER_FIRST) and any(part in p for p in kept), part
    with open(os.path.join(os.path.dirname(D.webbotauth.__file__), "..", "docs", "GROWTH-SEO-GEO.md")) as f:
        rows = re.findall(r"^\| `(/[^`]+)` \| `(/[^`]+)` \|$", f.read(), re.M)
    assert {a for a, _ in rows} == T.ANSWER_FIRST and {b for _, b in rows} == kept
    lunch = TOPIC["lunch-specials"]
    good = _d("$12 lunch special with soup", "Good <Cafe>", days=[1], start="11:00", end="15:00", price=12.0)
    rows = [good, _d("$5 lunch special", "Monday Only", days=[0], start="11:00", end="15:00", price=5.0),
            _d("$6 lunch special", "No Hours", days=[1], price=6.0), _d("$7 beer with lunch", "Bar", days=[1], start="11:00", end="15:00", price=7.0)]
    was = G.TT.signals, G.TT.not_dining
    G.TT.signals, G.TT.not_dining = (lambda con, ids, now: dict.fromkeys(ids, 0.5)), (lambda con, ids: set())
    try:
        on = next(p for p in sorted(T.ANSWER_FIRST) if p.endswith("/lunch-specials"))
        off = next(p for p in sorted(kept) if p.endswith("/lunch-specials"))
        for path, ds, want in ((on, rows, True), (off, rows, False), (on, rows[1:], False)):
            place = {**_place(ds), "path": path.rsplit("/", 1)[0]}
            place["first"] = T.best_today(place, [(lunch, ds)], None)
            body = T.page(place, lunch, ds, [])[4]
            first = D.to_text(re.search(r"</h1>\s*(<p.*?</p>)", body, re.S)[1])
            assert first.startswith("Lunch specials in Testburg today, December 15, 2026: [Good <Cafe>]") == want, first
            assert not want or "$12 lunch special with soup (11 am–3 pm)." in first, first
    finally:
        G.TT.signals, G.TT.not_dining = was


def test_sections_put_food_first_and_drinks_last():
    s = G.section_of
    assert [x for x, _ in G.SECTIONS] == ["lunch", "food", "happy-hours", "drinks"]
    assert s(_d("$12 lunch special")) == "lunch"
    assert s(_d("$9 noodle bowl", start="11:00", end="14:00")) == "lunch"
    assert s(_d("Taco Tuesday: $3 tacos")) == "food" and s(_d("Prime rib dinner")) == "food"
    assert s(_d("Lunchtime happy hour: $5 sliders", dtype="happy_hour")) == "happy-hours"
    assert s(_d("$5 margaritas", start="12:00", end="15:00")) == "drinks"      # a drink at lunchtime is not a lunch
    assert s(_d("10% off for teachers")) == "drinks"                           # names no food: never called food


def test_brunch_and_mimosas_are_not_lunch():
    s = G.section_of
    assert s(_d("$42 bottomless boozy brunch: one entree and mimosas", start="11:00", end="15:30")) == "food"
    assert s({**_d("Bottomless mimosas, Sat & Sun", start="11:00", end="13:30"), "summary": "with brunch"}) == "drinks"


def test_drinks_at_lunchtime_do_not_lead_a_food_page():
    s = G.section_of
    assert s(_d("Lunch hour drinks: $7 beers, $10 wines by the glass")) == "drinks"
    assert s(_d("$6 glass of house wine with lunch, Mon-Fri")) == s(_d("Lunch wine special: $25 bottle")) == "drinks"
    for lunch in ("$14 lunch special with free drink", "$17 lunch & any drink", "Lunch special: starter + main + drink, $19.95",
                  "Weekday lunch specials from $7.99, with a fountain drink added for $1.69"):
        assert s(_d(lunch)) == "lunch", lunch
    assert s(_d("$25 lunch special: any dish plus a margarita")) == "lunch"
    assert s(_d("$4 mango lassi add-on with lunch special")) == "drinks"      # an extra on a lunch is not a lunch
    assert s(_d("Add an endless mug to any lunch special for $2.49")) == "drinks"
    assert not TOPIC["food-specials-by-day"].match(_d("Kids eat free on Mondays", days=[0]))        # it has its own page
    assert s(_d("$6 pint with any pretzel", start="12:00", end="15:00")) == "drinks"
    for extra in ("Lunch combo: fries + soda added for $3 with a sandwich", "With any entree: soup or house salad $6.95"):
        assert s(_d(extra, start="12:00", end="14:00")) == "drinks", extra
    assert not TOPIC["oyster-deals"].match(_d("Oyster bar drink specials: $8 house wine"))
    combo = {**_d("$15 lunch; add a beer for $5"), "items": [{"name": "lunch plate", "price": 15}, {"name": "draft beer", "price": 5}]}
    assert G.food_price(combo) == 15 and G.food_price(_d("$9 bowl")) == 9          # sorted by what the food costs


def test_one_off_and_secondhand_rows_stay_off_the_weekly_pages():
    """Found by reading the Chicago and Houston rows on 2026-12-22: a New Year's Eve offer is not a weekly deal."""
    t = TOPIC["kids-eat-free"]
    def kept(title):
        return bool(T.rows_of(t, _place([_d(title, checked=NOW.date().isoformat())])))
    assert kept("Kids eat free with adult entree, Thu 3-6pm")
    assert kept("Kids eat free, Mon-Fri 11am-4pm through Feb 11") and kept("Kids eat free on Mondays until Dec. 31")
    for title in ("Kids eat free with adult entree, Thu Dec 31 3-6pm", "Kids eat free on New Year's Eve",
                  "Kids eat free on Sundays (reported in a 2017 review)"):
        assert not kept(title), title
    assert G.section_of(_d("Kids eat free on Tuesdays", start="11:00", end="14:00")) == "food"     # not a lunch special


# ---- the review of 2026-12-22: each rule failed on a real row first -------------------------------------------------

def _kept(slug, title, **k):
    k.setdefault("checked", NOW.date().isoformat())
    return bool(T.rows_of(TOPIC[slug], _place([_d(title, **k)])))


def test_cities_that_share_a_row_keep_their_own_neighborhood():
    from dealfinder import citypages as C
    row = _d("$9 lunch special")
    m = C.model([{"key": f"k{n}", "name": n, "state": "CA", "slug": n.lower()} for n in ("Aville", "Bville")],
                {0: [row], 1: [row]}, NOW)
    for c in m["cities"]:
        C.place_areas(c)
    assert [c["deals"][0]["place_area"][0] for c in m["cities"]] == ["Aville", "Bville"]


def test_what_is_not_an_offer_to_a_customer_is_not_listed():
    today = NOW.date()
    for title in ("Free lunch program", "Free summer meals program", "Book direct, up to 15% off your stay",
                  "Free kids' meals at the grill with up to 15% off hotel stay", "Super Bowl LV: 20 wings for $20",
                  "Free food on Sundays (reported in a 2017 review)", "$9 lunch, valid through Jan 30, 2026"):
        assert G.listable([_d(title)], today) == [], title
    for title in ("Free lunch with any purchase", "Super Bowl LXI: 20 wings for $20", "$30 bottle of 2019 Malbec",
                  "$9 lunch, valid through Jan 30, 2027", "$2 off cans of beer to stay", "20% off karaoke room and drinks"):
        assert len(G.listable([_d(title)], today)) == 1, title


def test_a_drink_offer_is_not_a_food_special():
    s = G.section_of
    for title in ("$5 High Life and $8 shot combos", "Bottomless mimosas $20 at brunch", "Weekend brunch drink specials at $10",
                  "2-hour unlimited mimosas for $25 with purchase of entree", "20% off any bottle of wine with dinner",
                  "$5 Tecate beers with any taco order", "Tuesdays: half-price bottles of wine with any entree, lunch and dinner",
                  "Half-off bottles of wine every Tuesday, with prime rib"):
        assert s(_d(title)) == "drinks", title
        assert not _kept("food-specials-by-day", title, days=[1]), title
    for title in ("$16 burger + beer + shot", "Bottomless brunch: one entree plus unlimited mimosas", "Free pizza slice with cocktails",
                  "$12 breakfast specialties", "$9 combo", "$8 dinner meals with side and drink", "Two-for-one nigiri",
                  "Weekend brunch $27 with two complimentary drinks"):
        assert s(_d(title)) == "food", title
    assert G.kinds(_d("$5 High Life and $8 shot combos")) == ["drink"]          # the map's Food filter reads the same words


def test_taco_tuesday_is_taco_offers_for_tuesday():
    k = lambda title, **a: _kept("taco-tuesday", title, **a)                    # noqa: E731
    assert k("$2 tacos", days=[1]) and k("Taco Tuesday: $3 tacos, $5 margaritas") and k("$20 unlimited tacos", days=[1, 2])
    assert not k("Lunch special: 3 tacos with soda $14.95") and not k("Happy hour: $4 tacos", days=[0, 1, 2, 3, 4])
    assert not k("Taco Tuesday: 10% off all food", days=[1]) and not k("$10 taco salad", days=[1])
    assert not k("$5 Tecate beers with any taco order, on Taco Tuesday", days=[1])


def test_an_item_named_only_as_excluded_is_not_on_offer():
    assert not _kept("wing-specials", "Half-price appetizers (excludes wings and sampler), daily 3-6pm")
    assert not _kept("wing-specials", "$5 bites, wings not included, Mon")
    assert _kept("wing-specials", "Half-price wings, excludes boneless, Mon") and _kept("wing-specials", "$1 wings. No exceptions")


def test_only_hours_that_end_in_the_afternoon_are_lunch():
    s = lambda a, b: G.section_of(_d("$8 burgers", start=a, end=b))             # noqa: E731
    assert s("12:00", "15:00") == "lunch"
    assert s("12:00", "02:00") == s("11:00", "00:00") == s("14:00", "13:00") == "food"
    assert G.section_of(_d("Free thermal lunch bag included")) != "lunch"


def test_kids_eat_free_is_a_free_meal_not_a_price_by_age():
    k = lambda title: _kept("kids-eat-free", title)                             # noqa: E731
    for title in ("Kids 4 & under free, ages 5-10 half price on all-you-can-eat", "Children ages 0-3 free; ages 4-10 $1.50 per year of age",
                  "Kids under 40 inches free; kids 40-50 inches 50% off"):
        assert not k(title), title
    assert k("Kids eat free with each adult meal $14+") and k("Free kids meal with an adult entree, $18.95 or more")


def test_a_plain_menu_price_is_not_a_wing_special():
    k = lambda title, dtype="price_point", **a: _kept("wing-specials", title, dtype=dtype, **a)     # noqa: E731
    for title in ("$10 mid-joint chicken wings, 3 pc", "Lao'd chicken wings $12.99", "Fish & wings combo meal $8.99", "$3 fried chicken wing (a la carte)"):
        assert not k(title), title
    assert not k("4 chicken wings with fries and soda $10.95", "bundle")
    assert k("$0.75 wings", price=0.75) and k("$10 wings", days=[2]) and k("Weekly special: $9 wings")
    assert k("Large pizza and 24 wings for $29.95", "bundle") and k("Football special: 6 wings $7.23")


def test_one_section_needs_no_jump_links():
    assert G.jump_html([("houston", "Houston", 157)]) == ""
    assert G.jump_html([("a", "A", 1), ("b", "B", 2)]).count("<a ") == 2


def test_a_condition_the_title_already_states_is_not_repeated():
    d = _d("Kids eat free with an adult entree, ages 10 and under")
    assert "<small>" not in G.deal_cells({**d, "conditions": ["kids eat free with the adult entree"]})
    assert "Dine-in only" in G.deal_cells({**d, "conditions": ["Dine-in only"]})
    assert "$19.95" in G.deal_cells({**d, "conditions": ["adult entree of $19.95 or more"]})      # a new number is news


def test_topic_rules_read_the_deals_own_title_and_days():
    lunch, taco, kids, wings, oysters = (TOPIC[k].match for k in ("lunch-specials", "taco-tuesday", "kids-eat-free",
                                                                  "wing-specials", "oyster-deals"))
    assert lunch(_d("$12 lunch special")) and not lunch(_d("$12 dinner special"))
    assert taco(_d("$3 tacos on Tuesdays", days=[1])) and not taco(_d("$4 fish tacos"))      # every day: not a Tuesday deal
    assert not taco(_d("$3 crunchy tacos on Mondays", days=[0]))
    assert not taco(_d("Taco Tuesday: 10% off all food", days=[1]))            # no taco on offer
    assert not taco(_d("$2.50 Mexican beer on Taco Tuesday", days=[1]))        # the day's name is not a taco deal
    assert kids(_d("Kids eat free with an adult entree", price=0)) and kids(_d("Free kid's meal with entree", price=0))
    assert not kids(_d("Free ice cream cone with kids meal purchase", price=0))
    assert not kids(_d("Kids' menu $15"))
    assert wings(_d("$1 wings, Wed")) and not wings(_d("Wingstop gift card", price=5))
    assert oysters(_d("$1 oysters, Mon-Fri 4-6pm", dtype="happy_hour"))


def test_a_topic_page_needs_ten_places_with_a_stated_price_read_this_week():
    assert T.MIN_PLACES == 10
    made = lambda ds, **k: [p[0] for p in T.pages(_place(ds, **k))]           # noqa: E731
    assert made(_lunches(10)) == ["/ca/testburg/lunch-specials"]
    assert made(_lunches(9)) == []
    old = (NOW - timedelta(days=T.FRESH_DAYS + 1)).date().isoformat()
    assert made(_lunches(9) + _lunches(1, checked=old, addr="9 Old St")) == []            # not read this week
    assert made(_lunches(9) + [_d("Lunch special", "Vague Cafe", price=None)]) == []      # no price or discount stated
    branches = [_d("$9 lunch special", "Chain Cafe", host="chain.example", addr=f"{i} Oak St") for i in range(12)]
    assert made(branches) == []                                               # twelve branches of one name: one place
    assert made(_lunches(10), n_deals=T.MIN_PLACE_DEALS - 1) == []            # a thinly read city gets no topic pages


def test_one_place_is_listed_once_with_each_different_deal():
    ds = [_d("Taco Tuesday: 10% off all food", "City Tacos", days=[1], host="c.example", addr=a, price=None) for a in ("1 A St", "2 B St")]
    ds += [_d("10% off all food on Taco Tuesdays (all locations)", "City Tacos", days=[1], host="c.example", addr="1 A St", price=None),
           _d("$2.50 fish tacos on Taco Tuesday", "City Tacos", days=[1], host="c.example", addr="1 A St", price=2.5)]
    for d in ds[:3]:
        d["savings_pct"] = 10
    g = T.places(ds)
    assert len(g) == 1 and len(g[0]["deals"]) == 2 and g[0]["addrs"] == ["1 A St", "2 B St"]
    two = T.places([_d("$15 sushi lunch", "Jun", price=15), _d("$15 ramen lunch bowl with gyoza", "Jun", price=15)])
    assert len(two[0]["deals"]) == 2                                          # same price, different food: both stay


def test_page_shows_deal_price_days_hours_source_and_date():
    path, name, title, desc, body, ld = T.pages(_place(_lunches(12)))[0]
    assert (path, name) == ("/ca/testburg/lunch-specials", "ca/testburg/lunch-specials.html")
    assert title == "Testburg lunch specials: prices, days and hours"
    assert "<h1>Lunch specials in Testburg</h1>" in body and "12 places" in desc
    for must in ("$8 lunch special with soup", "11 am–3 pm", "Every day", "1 Main St", "2026-12-15",
                 'href="https://cafe01mainst.example/deals"', 'href="/x/midtown"', "As of <time"):
        assert must in body, must
    assert body.index("$8 lunch") < body.index("$12 lunch")                   # lowest price first
    assert {x["@type"] for x in ld} == {"CollectionPage", "BreadcrumbList"}
    for bad in ("aggregateRating", "review", "best", "check before", "never guess"):
        assert bad not in json.dumps(ld) + body, bad


def test_food_by_day_has_one_page_with_a_section_a_day():
    ds = [_d(f"${5 + i} burger night", f"Grill {i}", days=[i % 7], price=5.0 + i) for i in range(14)]
    ds += [_d("$5 fries every day", "Always", price=5.0), _d("$4 wells", "Bar", days=[0], price=4.0)]
    page = next(p for p in T.pages(_place(ds)) if p[0].endswith("/food-specials-by-day"))
    for i, day in enumerate(G.DAY_NAMES):
        assert f"<h2 id={day.lower()}>{day} food specials</h2>" in page[4]
        assert f'href="#{day.lower()}"' in page[4]
    assert "Always" not in page[4] and "$4 wells" not in page[4]              # every-day deals and drinks are elsewhere


def test_long_sections_are_capped_and_say_so():
    ds = _lunches(T.MIN_PLACES + 3)
    body = T.pages(_place(ds))[0][4]
    assert T.CAP_AREA < T.MIN_PLACES + 3 and body.count("lunch special with soup") == T.CAP_AREA
    assert f'<a href="/x/midtown#lunch">{T.MIN_PLACES + 3 - T.CAP_AREA} more in Midtown</a>' in body


def test_places_without_a_page_of_their_own_are_all_listed():
    ds = _lunches(T.MIN_PLACES + 3, area=("Elsewhere in Testburg", None))
    body = T.pages(_place(ds))[0][4]
    assert body.count("lunch special with soup") == T.MIN_PLACES + 3 and "not shown" not in body


def test_a_place_with_many_deals_does_not_fill_the_page():
    many = [_d(f"${9 + i} lunch: {w} plate", "Big Menu", price=9.0 + i) for i, w in enumerate(("soup", "duck", "eel", "yam", "tofu"))]
    body = T.pages(_place(_lunches(10) + many))[0][4]
    assert body.count(" plate") == T.MAX_DEALS and f"{5 - T.MAX_DEALS} more on its own page" in body


def test_the_first_deal_comes_before_the_line_for_assistants():
    ds = [{**d, "conditions": [], "lat": 1.0, "lon": 1.0} for d in _lunches(10)]
    body = G.area_page("/x/y", "Northside", "Testburg", ds, NOW, trail=[("/", "Home")], near="", ref="site-neighbourhood")[4]
    assert body.index("$8 lunch") < body.index("class=agentline") < body.index("<section class=agents")


def test_san_diego_areas_come_from_the_citys_own_boundaries():
    a = C.city_areas("census:0666000")
    names = {x["name"] for x in a}
    assert len(a) > 40 and {"North Park", "Pacific Beach", "Ocean Beach", "La Jolla", "Downtown"} <= names, names
    at = lambda lat, lon: G.area_of(lat, lon, a)["name"]                      # noqa: E731
    assert at(32.7484, -117.1297) == "North Park" and at(32.7118, -117.1600) == "Downtown"
    assert C.city_areas("census:0000000") == []


def test_every_menu_entry_is_a_page_that_can_exist():
    assert len(TOPIC) == len(T.TOPICS) and all(re.fullmatch(r"[a-z-]+", s) for s in TOPIC)
    assert ("/cities", "Food deals") in D.NAV


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
