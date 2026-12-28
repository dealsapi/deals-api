"""Atlas ranking (docs/ATLAS.md "Ranking"). Pure functions, no I/O, deterministic.

    value_of(deal) -> float 0..1          deal quality; stored on the deal at upsert (discover.py imports it lazily)
                                          and recomputed at rank time, so a rule change reaches rows already stored
    rank_all(deals, ctx) -> dict          THE pipeline: one full ordered list (tier, then score), chains, also
    rank_split(deals, ctx) -> (deals, also)   the first `limit` of that list, and the `also` list
    rank(deals, ctx) -> list[dict]        rank_split()[0]
    never_serve(deal) / is_standing(deal) sweepstakes and points promos are dropped; standing value menus rank last
    time_status(deal, venue, now, ref)    window logic (midnight crossing, days, valid_from/to, opening hours)
    open_at(deal, venue, wall)            the "on at this day and time" decision over the deal's typed windows
    attach_brand_deals(...)               brand deal -> nearest venue of that brand in radius, same country, regions

score = value x trust x freshness x time_fit x distance x intent_fit x novelty [x variety]   (each 0..1, in `why`)
Order is by `rank_tier` first, `score` within a tier; `score` is the sort key actually used (the variety factor and
the chain cap are folded into it). The list is computed once and never depends on `limit`: a shorter limit is a
prefix of a longer one.

VALUE (value_of): a deal's value needs EVIDENCE OF A DISCOUNT.
 1. Evidence, each giving a depth d in 0..1 (score s = min(1, d / 0.6): 60% off is full, 30% off is 0.5):
      - item with price and regular_price:   d = 1 - price / regular_price
      - "% off" (stored or read from text):  d = pct / 100; 5% or less is trivial (score 0.1, deal capped at 0.2)
      - "$ off":                             d = abs / what it comes off (the price, the item class's typical price,
                                             $40 for "off your check", $30 for an unknown thing), never more than a
                                             quarter (what it comes off is a guess); "$1 off" caps the deal at 0.2,
                                             "$2 off" at 0.4
      - bogo / 2-for-1:                      d = 0.5; "buy 12 get 1 free" d = 1/13
      - free with a purchase (an add-on):    modest, scaled by the add-on's typical price: s = typical / 25, 0.1..0.45
      - free outright:                       s = 0.4 + typical / 20, 0.5..0.95 (sign-up rewards then halve by gate)
      - a bare price, no regular price:      counts ONLY for a recognised item class and only when clearly below
                                             that class's typical price (d = 1 - price / TYPICAL; d < 0.2 scores at
                                             most 0.15). $12+ caps the item at 0.6, $20+ at 0.35: an expensive item
                                             never scores high on price alone. An unrecognised item scores nothing.
                                             A price with no time limit (no happy-hour type, no days, no hours, no end
                                             date, or ingest's `basis` tags without time_limited / special_price /
                                             below_regular / bundle_price) is a menu price: x0.6, at most 0.4. Chain (brand) prices
                                             are held against 65% of the class's typical price.
    When ingest tagged the deal's `basis` and none of the tags is a discount basis, bare prices do not count.
 2. base = 0.9 x (0.7 x best + 0.3 x mean of the top three); +0.08 when it covers drink and food, +0.03 for 3+
    priced items (only when the best item scores 0.3 or more).
 3. Prices but no evidence -> NO_EVIDENCE (0.2). No price, no discount, nothing free -> VAGUE (0.10; 0.15 if it at
    least names items). Not about food or drink (shipping, parking, corkage, delivery fee) -> at most 0.12.
 4. friction: multiply by GATE_FACTOR for each gate (app 0.85, code 0.85, min_spend 0.85, loyalty 0.9,
    new_customer 0.5, membership 0.5, card 0.6, student/senior/military/kids 0.6, delivery_only 0.5,
    conditional 0.7 ...). Sign-up wording and "kids eat free" add their gate when ingest did not.
 5. standing menus ("value menu", "dollar menu", basis standing_value_menu) are capped at STANDING_CAP.
 TYPICAL prices are tuning constants (rough 2026 US city menu prices), NOT sourced facts: unverified estimates.
"""
import json
import logging
import math
import os
from ..switches import switch as _switch
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from functools import lru_cache

from .. import who as _who
from . import answer_fit as _fit
from . import ontology as _onto
from . import own_source as _own_source
from . import plain as _plain

_log = logging.getLogger("atlas.rank")
# (review of PR #52) a row that raises while being scored is skipped so one bad row never fails a request, but that
# hid a bug that dropped every chain offer with stated weekdays (1,961 rows over the 300 panel asks) with no trace
# but a debug counter. Every skip is now counted by cause (SKIPS, and `debug.skip_reasons` in the answer), logged once
# per cause, and raised under ATLAS_RANK_STRICT=1 (the tests set it).
SKIPS: Counter = Counter()
_SKIP_LOGGED: set = set()


def _skip(d: dict, exc: Exception, where: str, reasons: Counter | None = None) -> None:
    if os.environ.get("ATLAS_RANK_STRICT") == "1":
        raise exc
    cause = f"{where}: {type(exc).__name__}: {str(exc)[:80]}"
    SKIPS[cause] += 1
    if reasons is not None:
        reasons[cause] += 1
    if cause not in _SKIP_LOGGED and len(_SKIP_LOGGED) < 500:
        _SKIP_LOGGED.add(cause)
        dd = d if isinstance(d, dict) else {}
        _log.warning("rank skipped a row (%s), deal %s, chain=%s; further skips of this cause are counted only",
                     cause, dd.get("deal_id"), bool(dd.get("brand_key") or dd.get("offer")), exc_info=exc)


def _hashable(v):
    """A cache-key part as a hashable value: lists and dicts as sorted JSON (a chain_offer row's `days` list made the
    profile key unhashable, review of PR #52)."""
    if isinstance(v, (list, dict, set)):
        return json.dumps(sorted(v, key=str) if isinstance(v, set) else v, sort_keys=True, default=str)
    if isinstance(v, tuple):
        return tuple(_hashable(x) for x in v)
    return v

# ---------------------------------------------------------------- value

# (class, regex on the item/text, typical price USD, kind). First match wins, so specific classes come first.
# Unverified estimates used only to rank; never shown to a user as a "regular price".
_ITEM_CLASSES = [
    ("bottomless", r"bottomless|unlimited|all[- ]you[- ]can", 30.0, "drink"),
    ("pitcher", r"pitchers?|buckets?", 24.0, "drink"),
    ("wine_bottle", r"bottles? of (?:wine|ros[eé]|prosecco|champagne)|wine bottles?", 45.0, "drink"),
    ("margarita", r"margs?\b|margaritas?", 14.0, "drink"),
    ("well", r"wells?\b|well drinks?|rail drinks?|mixed drinks?|highballs?", 10.0, "drink"),
    ("cocktail", r"cocktails?|martinis?|old fashioneds?|negronis?|spritz(?:es)?|mules?\b|mojitos?|palomas?|"
                 r"daiquiris?|sangrias?|mimosas?|bloody marys?|bellinis?|manhattans?|sidecars?", 15.0, "drink"),
    ("wine", r"wines?\b|ros[eé]|prosecco|champagne|bubbles|glass(?:es)? of", 13.0, "drink"),
    ("shot", r"shots?\b|shooters?", 9.0, "drink"),
    ("beer", r"drafts?\b|draughts?|beers?\b|lagers?|ipas?\b|pints?\b|pilsners?|tall ?boys?|cans?\b|domestics?|"
             r"imports?\b|ciders?|seltzers?|taps\b|" + "|".join(_onto._DATA["beer_brands"]), 8.0, "drink"),
    ("sake", r"sake", 11.0, "drink"),
    ("oyster", r"oysters?", 3.75, "food"),
    ("breakfast_sandwich", r"breakfast (?:sandwich(?:es)?|burritos?|tacos?|wraps?)|egg (?:and|&|n) cheese|bec\b|"
                           r"egg sandwich(?:es)?|mcmuffins?", 7.5, "food"),
    ("taco", r"tacos?\b", 5.0, "food"),
    ("slice", r"slices?\b", 4.5, "food"),
    ("pizza", r"pizzas?|pies?\b", 20.0, "food"),
    ("slider", r"sliders?", 5.5, "food"),
    ("burger", r"burgers?|cheeseburgers?", 16.0, "food"),
    ("wings", r"wings?\b", 14.0, "food"),
    ("fries", r"fries|tots\b|chips\b", 6.5, "food"),
    ("hot_dog", r"hot ?dogs?|franks?\b", 6.0, "food"),
    ("latte", r"lattes?|cappuccinos?|espresso drinks?|cold brews?|mochas?|macchiatos?|frapp\w+", 5.75, "coffee"),
    ("boba", r"boba|bubble teas?|milk teas?|matcha", 6.5, "coffee"),
    ("coffee", r"coffees?|drip|americanos?|espressos?|tea\b|teas\b", 3.5, "coffee"),
    ("bagel", r"bagels?", 4.5, "food"),
    ("donut", r"dou?ghnuts?|donuts?|munchkins?", 2.5, "dessert"),
    ("pastry", r"pastr(?:y|ies)|croissants?|muffins?|scones?|cookies?", 4.5, "dessert"),
    ("ice_cream", r"ice cream|gelato|froyo|frozen yogurt|sundaes?|milkshakes?|shakes?\b|cones?\b|blizzards?|frosty",
     6.5, "dessert"),
    ("dessert", r"desserts?|cakes?\b|cheesecake|brownies?", 9.0, "dessert"),
    ("burrito", r"burritos?|bowls?\b|quesadillas?", 12.5, "food"),
    ("half_sub", r"6[- ]?inch|six[- ]inch|half subs?", 7.0, "food"),
    ("sub", r"subs?\b|footlongs?|hoagies?|sandwich(?:es)?|wraps?\b|paninis?|hero(?:es)?\b",
     10.0, "food"),
    ("sushi", r"sushi|rolls?\b|nigiri|sashimi|hand ?rolls?", 9.0, "food"),
    ("dumpling", r"dumplings?|bao\b|buns?\b|gyoza|empanadas?|wontons?", 8.0, "food"),
    ("nachos", r"nachos?|guac(?:amole)?|queso", 12.0, "food"),
    ("app", r"apps\b|appetizers?|small plates?|bar bites?|bites\b|snacks?|tapas|starters?|flatbreads?", 13.0, "food"),
    ("nuggets", r"nuggets?|tenders?|strips\b", 8.0, "food"),
    ("prix_fixe", r"prix[- ]fixe|\d[- ]course|tasting menu|course (?:dinner|menu|meal)", 60.0, "food"),
    ("steak", r"steaks?\b|prime rib|ribeye|filet|lobsters?", 38.0, "food"),
    ("brunch", r"brunch", 22.0, "food"),
    ("breakfast", r"breakfast|pancakes?|waffles?|omelet\w*|eggs\b", 13.0, "food"),
    ("lunch", r"lunch(?:es)?\b|lunch (?:special|combo|entree|plate|box)s?|combos?\b|plates?\b|bento|specials?\b|"
              r"meals?\b", 16.0, "food"),
    ("pasta", r"pastas?|spaghetti|noodles?|ramen|pho\b|pad thai|curr(?:y|ies)", 18.0, "food"),
    ("salad", r"salads?|soups?", 13.0, "food"),
    ("entree", r"entr[eé]es?|mains?\b|dinners?\b|chicken|ribs\b|bbq|seafood|fish\b", 22.0, "food"),
    ("soft", r"soft drinks?|fountain drinks?|sodas?|smoothies?|juices?|lemonades?|aguas? frescas?", 4.5, "soft"),
    ("drink", r"drinks?\b|beverages?|liquor|spirits|tequila|whiske?y|bourbon|vodka|mezcal", 10.0, "drink"),
    ("food", r"food\b|menu\b|kitchen|everything|entire|all items|order|check\b|bill\b|tab\b", 14.0, "food"),
]
_ITEM_RX = [(c, re.compile(rf"\b(?:{rx})", re.I), p, k) for c, rx, p, k in _ITEM_CLASSES]
_GENERIC = {"food", "lunch", "entree"}        # catch-all classes: a bare price against them is weak evidence
DEFAULT_TYPICAL = 14.0

GATE_FACTOR = {"app": 0.85, "loyalty": 0.9, "code": 0.85, "min_spend": 0.85, "new_customer": 0.5, "membership": 0.5,
               "card": 0.6, "student": 0.6, "senior": 0.6, "military": 0.6, "kids": 0.6, "delivery_only": 0.5,
               "pickup_only": 0.95, "bar_only": 0.97, "dine_in": 1.0, "conditional": 0.7}
FULL_DEPTH = 0.6      # a 60% discount (or deeper) is a full item score
TINY_ABS = 2.0        # "$1 off", "$2 off": tiny savings
TINY_CAP = 0.25       # a free add-on "up to $2" is never worth more than this before friction
TRIVIAL_PCT = 5.0     # "3% off": not a deal
VAGUE = 0.10
VAGUE_NAMED = 0.15
NO_EVIDENCE = 0.2     # states prices, but nothing shows they are below what the thing usually costs
CONCRETE_FLOOR = 0.2  # any deal that states a price, a discount or a free item sits above every vague one (pre-gates)
NON_FOOD_CAP = 0.12   # shipping, parking, corkage, a delivery fee: not a food or drink deal
CHAIN_TYPICAL = 0.65  # chain prices are judged against this share of the class's typical (bar/restaurant) price
EVERYDAY = (0.6, 0.4)  # a price with no time limit: score x0.6, at most 0.4

STANDING_CAP = 0.3    # an everyday value menu is a price list, not a deal: never above this
# round 9: ingest's basis `menu_price` = the venue's cheapest serving of an item family ABOVE the value ceiling ("what
# it costs here"; one per venue per family, item tag + price). Never a deal: find mode's `menu_price` group only
MENU_BASIS = {"menu_price"}


def menu_price_of(deal: dict) -> bool:
    """A menu price (basis `menu_price`), whatever else is tagged: an `everyday_value` row ingest re-classed to
    menu_price under a lower ceiling may carry both, and menu_price wins."""
    return bool(_basis(deal) & MENU_BASIS)
# ingest's `basis` tags (discover.BASIS) that say WHY this is a deal; `special_price` is the venue's own claim ("happy
# hour", "taco Tuesday"). The two non-discount tags are not in here, nor the markers
# days_unstated / hours_unstated (read by days_unstated() / hours_unstated() for the time wording and fit).
DISCOUNT_BASIS = {"below_regular", "time_limited", "percent_off", "amount_off", "free_with_purchase", "bundle_price",
                  "special_price"}
LIMITED_BASIS = {"time_limited", "below_regular", "bundle_price", "special_price"}

# Not deals: games of chance and points promos. Never served (belt and braces; ingest should not store them).
_NEVER_SERVE = re.compile(
    r"sweepstakes?|instant[- ]win|scan (?:&|and) win|enter (?:to|for a chance to) win|chance (?:to win|at)|giveaways?|"
    r"\braffle|game of chance|\bcontest\b|bonus (?:stars?|points?)|(?:double|triple|\dx) (?:stars?|points?)|"
    r"\bearn \d+ (?:bonus )?(?:stars?|points?)", re.I)
# Standing menus: an everyday price list. Wording until ingest tags them (basis 'standing_value_menu').
_STANDING = re.compile(r"\bvalue menu|\bdollar menu|\beveryday value|\$\d+(?:\.\d\d)? menu\b|\bvalue meals?\b|"
                       r"\bongoing (?:value|set-price|everyday|daily)", re.I)
_NON_FOOD = re.compile(r"\b(?:shipping|parking|garage|corkage|gift ?cards?|merch(?:andise)?|delivery fees?|t-?shirts?|"
                       r"tote bags?|swag|wi-?fi)\b", re.I)
_SIGNUP = re.compile(r"\bsign(?:ing)?[- ]?ups?\b(?! by\b)|\bwelcome (?:reward|offer|bonus|gift)|\bnew (?:members?|customers?|"
                     r"users?|rewards|app users?|subscribers?|guests?|my rewards|[a-z]+ rewards members?)\b|"
                     r"\bfirst[- ]time\b|\bfirst (?:order|visit|meal|purchase)\b|\bwhen you join\b|\bfor joining\b|"
                     r"\bjoin (?:our|the) [\w ]{0,20}(?:club|rewards|list)\b", re.I)
_KIDS = re.compile(r"\bkids? (?:eat|dine|meals?) free\b|\bfree kids?\b|\bkids? free\b", re.I)
# Deals that only run when something else happens (a home game, a show, a ticket). Wording until ingest tags gate
# 'conditional'. Group 1 is the condition, shown to the reader.
_COND = re.compile(
    r"\b((?:(?:on|during|for)\s+)?(?:[A-Z][\w'’.]+\s+){0,2}(?:home\s+)?game[- ]?(?:days?|nights?)|"
    r"(?:(?:on|during|for)\s+)?(?:[A-Z][\w'’.]+\s+){0,2}home games?|"
    r"during\s+(?:the\s+|all\s+|every\s+|any\s+)?[\w'’ -]{2,40}?(?:games?|match(?:es)?|shows?|concerts?|events?|playoffs|"
    r"broadcasts?|season)\b|"
    r"when the\s+[\w'’ -]{2,40}?(?=[,.;:()]|$)|"
    r"with\s+(?:an?\s+|your\s+|any\s+)?(?:[\w'’-]+\s+){0,3}tickets?(?:\s+stubs?)?)", re.I)

# "not available on game days", "paused during special events": when the deal is off, not what it depends on
_COND_OFF = re.compile(r"\b(?:not|never|except(?:ing)?|exclud\w*|paused?|unavailable|suspended)\b[^.;()]{0,60}$", re.I)


# Deals for a restricted audience ("service industry night", students, members): most askers cannot use them, so
# they are served as conditional. Gate values ingest may write (store.GATES today, more tomorrow) -> the words shown.
AUDIENCE_GATES = {"student": "students only", "senior": "seniors only", "military": "military only",
                  "membership": "members only", "card": "card holders only", "industry": "service-industry workers only",
                  "service_industry": "service-industry workers only", "industry_workers": "service-industry workers only",
                  "hospitality": "hospitality workers only", "staff": "staff only", "locals": "locals only",
                  "residents": "residents only", "hotel_guest": "hotel guests only", "teacher": "teachers only",
                  "first_responder": "first responders only", "healthcare": "healthcare workers only",
                  "ticket": "with a ticket", "ticket_holder": "ticket holders only", "employee": "employees only"}
# an offer for a catering or group order is not something a person walking by can use
_CATERING = re.compile(r"\bcater(?:ing|ed)\b|\bparty (?:platters?|packs?|trays?)\b|\bgroup (?:orders?|packages?|dining)\b|"
                       r"\bbox(?:ed)? lunch(?:es)? for\b|\bprivate (?:events?|part(?:y|ies)|dining)\b|\bserves (?:1\d|[2-9]\d)\b|"
                       r"\boffice lunch|\bcorporate (?:orders?|lunch|events?)", re.I)


def never_serve(deal: dict) -> bool:
    """Sweepstakes, instant-win games and bonus-points promos: not a discount a hungry person can use."""
    return bool(_NEVER_SERVE.search(f"{deal.get('title') or ''}. {deal.get('summary') or ''}"))


def _tags(deal: dict) -> dict:
    t = deal.get("tags")
    return t if isinstance(t, dict) else {}


def _basis(deal: dict) -> set[str]:
    """Ingest's `basis` tags (below_regular, time_limited, special_price, percent_off, amount_off, free_with_purchase,
    bundle_price, standing_value_menu, signup_reward, and the markers days_unstated / hours_unstated); empty on rows
    stored before the tag existed. A row whose only limit is its meal's service hours (meal_hours_only) reads as a
    menu price."""
    b = {str(x).lower() for x in _jlist(_tags(deal).get("basis"))}
    if b and b & DISCOUNT_BASIS <= {"time_limited", "special_price"} and meal_hours_only(deal):
        b = (b - {"time_limited", "special_price"}) | {"menu_price"}
    return b


_MEAL_HOURS = re.compile(r"\b(?:during|at|in|for|served (?:at|during|for)?|available (?:at|during|for)?)\s*(?:the\s+)?"
                         r"(?:breakfast|brunch|lunch|dinner)\s+(?:hours|service|time|menu)\b|"
                         r"\b(?:breakfast|brunch|lunch|dinner)\s+(?:is\s+)?served\b", re.I)
_OFFER_WORD = re.compile(r"\b(?:special|deal|happy|off|save|savings|bogo|free|discount|half|only|value|combo|promo|"
                         r"limited|reduced|sale)\b|%|\d\s?for\s?\$|\bfor (?:two|2)\b", re.I)
# a meal said only as when a dish is served: "... at dinner", "Weekday lunch: ..." (meal_hours_only)
_MEAL_WHEN = re.compile(r"\b(?:at|during|for)\s+(?:breakfast|brunch|lunch|dinner)\s*$|"
                        r"^\s*(?:(?:weekday|weekend|weeknight|daily|everyday|sunday|saturday)\s+)?"
                        r"(?:breakfast|brunch|lunch|dinner)\s*:", re.I)
# a set meal, a format or several items at one price: a meal special, not one dish off the menu
_MEAL_SET = re.compile(r"pri[xs][- ]?fixe|pre[- ]?fixe|\bset\b|\bcourses?\b|\bmenu\b|\bbento\b|\bbox\b|\bplatters?\b|"
                       r"\bplates?\b|\bmeals?\b|\bentr[eé]es?\b|\bbuffet\b|\btasting\b|\bomakase\b|\bpick\b|\bchoice\b|"
                       r"\bchoose\b|\bany\b|\ball\b|\d+\s*(?:pc|pcs|piece|pieces)\b|\b(?:and|with|plus)\b|[&+,/]|"
                       r"(?<![$.\d])\b\d+\s+[a-z]|"
                       # (review of #45) two dishes at one price each ("rump steak $22 or schnitzel $20", "margherita or
                       # pepperoni pizza $15 each"): a meal's specials, not one dish's menu line
                       r"\bor\b|\beach\b", re.I)


def meal_hours_only(deal: dict) -> bool:
    """(2026-11-19, seed-5 truth check) The row's time limit is just when the meal is served ("$8.30 breakfast
    burritos during breakfast hours", Hawkins Pac-Out): no regular price, no offer word. Its hours are the menu's,
    not a discount, so it is a menu price (find mode labels it "menu price"; a meal ask does not serve it).
    (2026-11-21, panel v1) The meal said only as WHEN one dish is served is the same: "$9 mixed greens salad at
    dinner" (Mominette), "Weekday lunch: market vegetables $9" (Westville) led dinner and lunch asks as deals. Only
    for one dish: a set meal, a combo or several items at one price ("lunch: 2 tacos and a soda $9", "weekday
    lunch prix fixe") stays a meal special."""
    if not _meal_hours_title(str(deal.get("title") or "")):
        return False
    if _num(deal.get("regular_price")) or any(isinstance(i, dict) and _num(i.get("regular_price")) for i in _jlist(deal.get("items"))):
        return False
    return True


@lru_cache(maxsize=20000)
def _meal_hours_title(title: str) -> bool:
    """meal_hours_only's reading of the title alone (its window said in it is left out first: search.tidy_title)."""
    hours = _MEAL_HOURS.search(title)
    if not hours:
        from . import search as _search
        title = _search.tidy_title(title)
    when = not hours and _MEAL_WHEN.search(title)
    if not (hours or when):
        return False
    rest = (_MEAL_HOURS if hours else _MEAL_WHEN).sub(" ", title)
    # (review of #45) a drink at a meal is a drink special, not the meal's menu: "Weekend brunch: $25 bottomless
    # mimosas", "Sunday brunch 11am-4pm: $5 H-Town drafts" (5 of the 14 rows the widened rule first dropped)
    return not (_OFFER_WORD.search(rest) or (when and (_MEAL_SET.search(rest) or lead_kind(rest)[1] == "drink")))


_FACETS_MEMO: dict = {}


_DISH_MEMO: dict = {}


def dish_links(deal: dict) -> set:
    """The Dish ids the deal's title and items link to (atlas/dishes.py; docs/DECISIONS.md "Dish links"): the typed
    deal_dish rows search attached (deal["dishes"]), else the same derivation over the row now (a row any write path
    changed since its rows were written, or a deal built in code), the venue's name never read."""
    got = deal.get("dishes")
    if got is not None:
        return set(got)
    v = deal.get("venue") or {}
    t = _tags(deal)
    key = (deal.get("deal_id") or deal.get("id"), deal.get("title"), str(deal.get("items")), v.get("name"),
           str(t.get("family")), str(t.get("onto_llm")), str(deal.get("_dish_model")), deal.get("brand_key"), v.get("brand_key"))
    out = _DISH_MEMO.get(key)
    if out is None:
        from . import dishes as _dishes
        out = set(_dishes.ids(_dishes.derive(deal, v.get("name"), deal.get("brand_key") or v.get("brand_key"),
                                             deal.get("_dish_model"))))
        if len(_DISH_MEMO) > 60000:
            _DISH_MEMO.clear()
        _DISH_MEMO[key] = out
    return out


# how an ask for a dish ranks what it matches (docs/DECISIONS.md "Dish links"): the dish itself, then narrower dishes
# by distance down the taxonomy; a variant's parent (ask_parent: a plain burger deal for a cheeseburger ask) last
DISH_FIT = {0: 1.0, 1: 0.97}
DISH_FIT_DEEP = 0.94
DISH_FIT_PARENT = 0.85
DISH_FIT_BUNDLE = 0.8         # a bundle that contains the dish (ontology `contains`: a Biggie Bag holds a burger)


def dish_fit(deal: dict, ask: str) -> tuple[float, str, int] | None:
    """(fit, linked dish, distance) when the deal answers an ask for the dish `ask` through its links: a link to that
    dish or to anything narrower (any depth down: a Quarter Pounder offer answers "burger", a birria taco "taco");
    for an ask_parent dish (cheeseburger) also a link to its parent or a chain item under it (a plain burger, a
    Quarter Pounder: cheese is an option; ontology.parent_reach, never a slider or a veggie burger), at distance -1. Never upward otherwise: "taco" is not answered by a "mexican food"
    deal, "sandwich" not by a burger (a burger is only loosely a sandwich). Last, a bundle linked to the deal that
    contains the dish (a Biggie Bag for "burger"), at distance -2: labelled, after every offer on the dish itself."""
    links = dish_links(deal)
    best = None
    for d in sorted(links):          # (2026-12-09) a tie in distance goes to the first id, not to the set's hash order
        k = _onto.distance(ask, d)
        if k is not None and (best is None or k < best[2]):
            best = (DISH_FIT.get(k, DISH_FIT_DEEP), d, k)
    if best is None:
        # `ask_also`: "sliders" reaches slider sandwiches too (pulled pork sliders), which are no burgers
        d = next((d for d in sorted(links) for t in _onto.DISH.get(ask, {}).get("ask_also", [])
                  if _onto.distance(t, d) is not None), None)
        if d:
            best = (DISH_FIT[0], d, 0)
    if best is None and _onto.DISH.get(ask, {}).get("ask_parent"):
        d = next((d for d in sorted(links, key=lambda x: (x not in _onto.parents(ask), x)) if d in _onto.parent_reach(ask)), None)
        if d:
            best = (DISH_FIT_PARENT, d, -1)
    if best is None:
        # (2026-12-04) a chain's bundle holds the dish only at that chain: a bar's "adult happy meal" links to Happy
        # Meal (it answers a "happy meal" ask) but is no bundle that "includes a cheeseburger"
        v = deal.get("venue") or {}
        own = {deal.get("brand_key"), v.get("brand_key")} - {None}
        b = next((d for d in sorted(links, key=lambda x: (bool(_onto.DISH.get(x, {}).get("needs_brand")), x))
                  if d in _onto.bundles_for(ask)
                  and (not _onto.DISH.get(d, {}).get("brand") or own & set(_onto.DISH[d].get("brands", ())))), None)
        if b:
            best = (DISH_FIT_BUNDLE, b, -2)
    return best


def facets(deal: dict) -> dict[str, set]:
    """The deal's ontology facets {item, cuisine, diet, deal_type, audience, channel: ids}: the stored tags of a row
    ingest tagged (dim 'onto'), else the same tagger (ontology.tag) over the row's own words now, the venue's name
    taken out first. Every ask facet is matched against these ids (match_detail, deal_type_fit, channel_fit).
    `item` is read from the typed dish links, never the item tags: the linked dishes and every dish they are (a
    Quarter Pounder offer has item ids quarter pounder and burger), roots left out."""
    got = _facets(deal)
    return {**got, "item": _onto.closure_up(dish_links(deal)) - set(_onto.ROOTS)}


def _facets(deal: dict) -> dict[str, set]:
    t = _tags(deal)
    if _onto.VERSION in _jlist(t.get("onto")):
        return {f: {str(x).lower() for x in _jlist(t.get(f))} for f in _onto.FACETS}
    v = deal.get("venue") or {}
    key = (deal.get("deal_id") or deal.get("id"), deal.get("title"), v.get("name"))
    got = _FACETS_MEMO.get(key)
    if got is None:
        text = " ".join([str(deal.get("title") or "")] + [str(i.get("name") or "") for i in _jlist(deal.get("items"))
                                                          if isinstance(i, dict)])
        if len(str(v.get("name") or "")) >= 4:
            text = re.sub(re.escape(str(v["name"])), " ", text, flags=re.I)
        got = {f: set(x) for f, x in _onto.tag(
            text, str(deal.get("summary") or ""), deal_type=deal.get("deal_type"), basis=_basis(deal),
            channel=deal.get("channel"), gates=_gates_of(deal), venue_cuisine=v.get("cuisine"),
            items=_jlist(t.get("family"))).items()}       # (food: a venue cuisine counts for any row here)
        if len(_FACETS_MEMO) > 60000:
            _FACETS_MEMO.clear()
        _FACETS_MEMO[key] = got
    return got


def is_standing(deal: dict) -> bool:
    """A standing value menu (not time-limited, not a discount): shown only when nothing else exists."""
    if (deal.get("deal_type") or "") in ("value_menu", "standing_menu"):
        return True
    tags = _tags(deal)
    basis = _basis(deal)
    if (deal.get("valid_to") or "time_limited" in basis) and not basis & MENU_BASIS:
        return False    # (2026-11-19, seed 6) a dated or limited-time promo is not a standing menu, whatever else ingest
        #                 tagged: Dairy Queen's "$8 Meal Deal ... through Nov 29" was served on now AND flagged standing
    if "standing_value_menu" in basis or basis & MENU_BASIS:
        return True
    # an everyday combo: ingest gave it a basis, none of them a discount or a time limit (at most "bundle_price"),
    # and the row has no days, hours or end date. "$16.99 pizza and a soda" every day is a menu line, not a deal
    if basis and not (basis - {"days_unstated", "hours_unstated", "no_terms"}) & (DISCOUNT_BASIS - {"bundle_price"}) \
            and not _days(deal) and not deal.get("start_time") and not deal.get("end_time") and not deal.get("valid_to"):
        return True
    if any(str(x).lower() in ("value menu", "value_menu", "standing") for dim in ("item", "kind") for x in _jlist(tags.get(dim))):
        return True
    return bool(_STANDING.search(f"{deal.get('title') or ''}. {deal.get('summary') or ''}"))


def is_signup(deal: dict) -> bool:
    """A reward for joining (new members / first order): not a deal a regular can use."""
    if "signup_reward" in _basis(deal) or {"new_customer", "signup"} & {str(g).lower() for g in _jlist(_tags(deal).get("gate"))}:
        return True
    return bool(_SIGNUP.search(str(deal.get("title") or "")))


def condition_of(deal: dict) -> str | None:
    """The condition a deal depends on ("Padres home game days", "with a same-evening Broadway ticket"), or None.
    From gate 'conditional' (ingest) or, until rows carry it, from wording in the title or summary."""
    title, summary = str(deal.get("title") or ""), str(deal.get("summary") or "")
    m = next((m for t in (title, summary) for m in _COND.finditer(t) if not _COND_OFF.search(t[:m.start()])), None)
    tags = _tags(deal)
    gates = {str(g).lower() for g in _jlist(tags.get("gate"))} | {str(g).lower() for g in _jlist(deal.get("gates"))}
    season = bool(m and re.search(r"\bseason\s*$", m.group(1), re.I) and deal.get("valid_to"))
    if season:
        m = None             # (2026-11-19) "every Saturday during college football season" with its end date stored is a
        #                      dated run, not a condition (Casey's 40% off pizza read as "when a game is on"), nor is
        #                      ingest's `conditional` gate written for those words (review of #31: a re-extraction did)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip(" ,.;:")[:70]
    if _CATERING.search(title):
        return "for catering or group orders"
    # a restricted audience: the deal's audience facet (ontology.json; kids eat free is no restriction), ingest's gate
    aud = sorted(a for a in facets(deal)["audience"] | {str(x).lower() for x in _jlist(tags.get("audience"))}
                 if a not in ("", "all", "anyone", "everyone", "public") and _onto.restricted(a))
    who = list(dict.fromkeys(AUDIENCE_GATES[g][:-5] for g in aud if AUDIENCE_GATES.get(g, "").endswith(" only")))
    if len(who) > 1:                     # every group it is for: "first responders only" was said of a military offer too
        return ", ".join(who[:-1]) + f" and {who[-1]} only"
    quotes = " ".join(str(e.get("quote") or "") for e in deal.get("evidence") or () if isinstance(e, dict))
    for g in aud + sorted(gates):        # (a bare gate counts unless the page's quote is held and nothing bears it out)
        if g in AUDIENCE_GATES and (g in aud or (days_unstated(deal) or not _onto.another_days(g, quotes, _days(deal))) and (
                g == "industry" or not quotes.strip() or _onto.names_group(g, f"{title} {summary} {quotes}"))):
            return AUDIENCE_GATES[g]
    if aud:
        return f"for {aud[0].replace('_', ' ')} only"[:70]
    if _INDUSTRY_TEXT.search(title) or (_INDUSTRY_TEXT.search(summary) and
                                        (not quotes.strip() or _INDUSTRY_TEXT.search(quotes))):
        # (2026-11-23, review of #55: Meller's late happy hour, "let the bartender know that you work in hospitality",
        # had no gate on some copies) an offer whose own words restrict it to hospitality workers is never served as
        # an offer for everyone, gate or no gate. (review of #56) The title says so, or the summary does and the
        # page's quote (when one is held) bears it out. Meller's two rows share one summary ("hospitality workers can
        # ask the bartender for a special happy hour menu"), but only the late one's quote says so; on the summary
        # alone the everyday 12-7pm happy hour was served "service-industry workers only". A quote alone is no
        # trigger: quotes run on into the next card ("... monday industry night"), 7 false hits on the 2026-11-23 copy
        return AUDIENCE_GATES["industry"]
    if "conditional" in gates and not season:
        # (2026-12-14, serving review) the gate alone is no condition: on the 12-07 copy 4,355 of the 4,880 served rows
        # that carry it state none the rules above read, and a sample of 30 was all fine print ("bar area only", "plus
        # tax", "with an entree", "code PIZZA"). Served as "only when its condition is met" they sat in the
        # conditional tier, after another day's deals (Teleferic's Mon-Thu 3-6pm happy hour, Locksmith's $20 Girl
        # Dinner, both truth deals). A condition the extractor said in words ("Condition: ...") is still a condition
        said = re.search(r"\bCondition: ([^.]{2,80})", summary)
        if said:
            return said.group(1).strip(" ,;:")[:70]
    return None


_INDUSTRY_TEXT = re.compile(r"\b(?:service|hospitality|restaurant|bar)[- ]industry\b|"
                            r"\bindustry (?:night|nights|workers?|folks|employees?|people|professionals|only|members|discount)\b|"
                            r"\bhospitality (?:workers?|staff|employees?|crew|folks|professionals)\b|"
                            r"\b(?:you |who )?work(?:s|ing)? in (?:the )?(?:hospitality|service industry|restaurant industry)\b|"
                            r"\bs\.?i\.?n\.? (?:night|sunday)\b", re.I)


_MONEY = r"[$£€]\s?(\d{1,3}(?:\.\d{1,2})?)"
_HALF = re.compile(r"\b(?:half[- ]?(?:off|price[d]?)|1/2[- ](?:off|price)|½[- ]?(?:off|price)|50\s?%)", re.I)
_PCT = re.compile(r"(\d{1,2}(?:\.\d)?)\s?%\s?(?:off|discount)|(?:save|take)\s+(\d{1,2}(?:\.\d)?)\s?%", re.I)
_ABS = re.compile(rf"{_MONEY}\s+off\b|(?:save|take)\s+{_MONEY}", re.I)
_ABS_WHAT = re.compile(rf"{_MONEY}\s+off\s+((?:[\w&'’-]+\s?){{1,5}})", re.I)
_BOGO = _onto.rx("deal_type", "bogo")
_BUY_N = re.compile(r"\bbuy (\d{1,2}|a dozen|two|three|four|five|six)\b[^.;]*?\bget (\d|one|a|an)\b[^.;]*?\bfree\b", re.I)
_ABS_OF = re.compile(rf"{_MONEY}\s+off\s+(?:of\s+|any\s+|your\s+|an?\s+)?(?:orders?|purchases?|checks?|bills?|tabs?)?\s*"
                     rf"(?:of|over|above)?\s*{_MONEY}", re.I)
_FREE = _onto.rx("deal_type", "free")
_FREE_WHAT = re.compile(r"\bfree\s+([^,.;:(]+?)(?=\s+(?:with|w/|when|on|for|via|after|if|at|every|all)\b|[,.;:(]|$)", re.I)
_WITH_PURCHASE = re.compile(r"\bfree\b[^.;:]*?\b(?:with|w/|when you|on (?:any |all )?orders?|after|if you)\b|"
                            r"\b(?:with|when you (?:buy|order|spend|purchase)|buy)\b[^.;:]*?\bfree\b|\bkids? eat free\b", re.I)
_PRICE_POINT = re.compile(rf"{_MONEY}(?!\s*(?:off\b|purchase|minimum|min\b|or more|\+))\s+((?:[\w&'-]+\s?){{1,4}})", re.I)
_MIN_SPEND = re.compile(rf"{_MONEY}\s?\+|{_MONEY}\s+(?:or more|purchase|minimum|min\b|order)|"
                        rf"(?:spend|orders? (?:of|over)|purchases? of)\s+{_MONEY}|"
                        rf"with\s+(?:an?\s+|any\s+)?{_MONEY}\s?\+?\s+(?:purchase|order|spend)", re.I)
_ADDON = re.compile(r"\badd[- ]?ons?\b|\bupgrades?\b|\bupcharge\b|\bextra\b|\badd(?:ed)? (?:a|an|to)\b|\bfor \+", re.I)
_SOFT_DRINK = re.compile(r"\b(?:an?|medium|small|large|soft|fountain|any size|regular|value)\s+(?:soft\s+|fountain\s+)?drinks?\b", re.I)
_NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "a dozen": 12}


def _jlist(v) -> list:
    """Lists arrive as python lists or as JSON strings (straight from the deals row); anything else is []."""
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    if isinstance(v, str):
        try:
            x = json.loads(v)
        except ValueError:
            return [s.strip() for s in v.split(",") if s.strip()]
        return x if isinstance(x, list) else []
    return []


def _num(v) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        x = float(str(v).replace("$", "").strip())
    except ValueError:
        return None
    return x if math.isfinite(x) and x >= 0 else None


@lru_cache(maxsize=20000)
def _classify(name: str) -> tuple[str | None, float, str | None]:
    for cls, rx, price, kind in _ITEM_RX:
        if rx.search(name):
            return cls, price, kind
    return None, DEFAULT_TYPICAL, None


def classify(name: str | None) -> tuple[str | None, float, str | None]:
    """(class, typical price, kind drink|food|coffee|dessert|soft) for an item name; (None, DEFAULT_TYPICAL, None)
    if unknown."""
    return _classify(str(name)) if name else (None, DEFAULT_TYPICAL, None)


_PART_SPLIT = re.compile(r"\s*(?:,|\+|&|\(|\)|/|\band\b|\bwith\b|\bplus\b)\s*", re.I)
_LEAD_SPLIT = re.compile(r"\s*(?:,|\+|&|\(|/|;|\band\b|\bwith\b|\bplus\b|\bor\b|\bfor\b|\bwhen\b)\s*", re.I)


def typical_for(name: str | None) -> tuple[str | None, float, str | None]:
    """classify(), but a bundle or a multiple is priced as the sum of its parts: "taco combo (2 tacos, side, chips)"
    is two tacos plus chips, "hot dog + chips" is both, "3 sliders" is three sliders. Only when the name says it is
    a bundle (combo / meal / box / "+" / a count of 2 or more); a list of alternatives ("margarita, martini or old
    fashioned") is one item."""
    cls, typical, kind = classify(name)
    text = str(name or "")
    bundle = re.search(r"\bcombos?\b|\bmeals?\b|\bbundle\b|\bbox\b|\s\+\s|\s&\s", text, re.I) or \
        re.match(r"\s*(?:[2-9]|1[0-2])\s+(?!for\b|off\b|%)", text)
    if not bundle or (re.search(r"\bor\b", text, re.I) and not re.search(r"\bcombos?\b|\s\+\s", text, re.I)):
        return cls, typical, kind
    parts: dict[str, float] = {}
    for part in _PART_SPLIT.split(str(name or "")):
        c, p, _ = classify(part)
        if c is None or c in ("food", "lunch", "drink"):
            continue
        m = re.match(r"\s*(\d{1,2})\s+(?!for\b|off\b|%)", part)
        qty = int(m.group(1)) if m and 1 <= int(m.group(1)) <= 12 else 1
        parts[c] = max(parts.get(c, 0.0), qty * p)
    if len(parts) > 1 or (parts and next(iter(parts.values())) > typical):
        return cls, round(sum(sorted(parts.values(), reverse=True)[:4]), 2), kind
    return cls, typical, kind


def _kinds(text: str) -> set[str]:
    """Every kind (drink/food/coffee/dessert) the text names, ignoring the catch-all classes."""
    return {k for c, rx, _, k in _ITEM_RX if c not in ("food", "lunch", "soft") and rx.search(text or "")}


def lead_kind(name: str) -> tuple[str | None, str | None]:
    """(class, kind) of what an item or clause is mainly about: its leading part ("hot dog + chips + soft drink" is
    a hot dog; "espresso martini" a cocktail; "Quarter Pounder meal with fries and a drink" food, not a drink)."""
    text = _SOFT_DRINK.sub(" ", re.sub(rf"^\s*{_MONEY}\s*", "", str(name or ""))).strip()
    for part in _LEAD_SPLIT.split(text):
        if part.strip():
            cls, _, kind = classify(part)
            if cls is not None and cls != "food":
                return cls, kind
            break
    cls, _, kind = classify(text)
    return cls, kind


def _gates_of(deal: dict) -> list[str]:
    g = _jlist(deal.get("gates"))
    g += _jlist(_tags(deal).get("gate"))
    if deal.get("code") and "code" not in g:
        g.append("code")
    if deal.get("channel") == "app" and "app" not in g:
        g.append("app")
    return sorted({str(x).lower() for x in g if x})


def _s(depth: float) -> float:
    return max(0.0, min(1.0, depth / FULL_DEPTH))


def _days(deal: dict) -> list[int]:
    return [int(d) for d in _jlist(deal.get("days")) if str(d).strip().lstrip("-").isdigit()]


def days_unstated(deal: dict) -> bool:
    """Ingest's marker: the row has no days because the source did not say which days (NOT "every day")."""
    return "days_unstated" in _basis(deal) and not _days(deal)


def _time_limited(deal: dict) -> bool:
    """The price holds only at certain times (a happy hour, a weekly night, a dated promo): evidence that it is
    below the everyday price. From ingest's basis tags when present, else from the row."""
    basis = _basis(deal)
    if basis:
        return bool(basis & LIMITED_BASIS)
    days = _days(deal)
    return bool((deal.get("deal_type") or "").lower() == "happy_hour" or (days and len(set(days)) < 7)
                or deal.get("start_time") or deal.get("end_time") or deal.get("valid_to"))


def _bare(price: float, cls: str | None, typical: float, limited: bool, chain: bool) -> float | None:
    """Score of a price with no regular price beside it; None when the item class is not recognised."""
    if cls is None or cls == "soft":
        return None
    if chain:
        typical *= CHAIN_TYPICAL
    if price >= typical:
        return 0.05
    depth = 1 - price / typical
    s = _s(depth)
    if depth < 0.2:
        s = min(s, 0.15)                     # not clearly below the usual price
    if cls in _GENERIC:
        s = min(s, 0.45)                     # "a $12 special": we do not know what it is
    if price >= 20:
        s = min(s, 0.35)                     # expensive things never score high on price alone
    elif price >= 12:
        s = min(s, 0.6)
    if not limited:
        s = min(s * EVERYDAY[0], EVERYDAY[1])
    return s


def _free_score(what: str, with_purchase: bool) -> float:
    cls, typical, _ = typical_for(what)
    if cls in _GENERIC or cls == "food":
        cls = None
    if with_purchase:
        return max(0.1, min(0.45, typical / 25)) if cls else 0.2
    return max(0.5, min(0.95, 0.4 + typical / 20)) if cls else 0.5


def value_of(deal: dict) -> float:
    """Deal quality in 0..1 from the plain deals row (plus optional 'items', 'gates' and 'tags'; JSON strings are
    fine). See the module docstring for the rules. Deterministic; no clock, no I/O."""
    return _value_detail(deal)[0]


# ingest may mark a deal that states no terms at all (no price, no discount, nothing free); any of these values, on
# any of these tag dims, is honoured. Unknown tags are ignored.
_TERMLESS_TAGS = {"no_terms", "termless", "term_less", "no_price", "no_prices", "vague", "unpriced"}


def has_terms(deal: dict) -> bool:
    """The deal states something a person can weigh: a price, a discount or a free item. A bare "Happy hour" or
    "Monday pizza night (no prices listed)" does not; such rows rank below everything that has terms."""
    tags = _tags(deal)
    if any(str(x).lower() in _TERMLESS_TAGS for dim in ("quality", "terms", "kind") for x in _jlist(tags.get(dim))):
        return False
    if any(str(x).lower() in _TERMLESS_TAGS for x in _jlist(tags.get("basis"))):
        # (2026-12-14, real-use eval) the extractor's basis marker is of the read that wrote it; a title that states a
        # price or a discount outranks it. On the 12-14 copy 85 active rows carried no_prices / no_terms beside a
        # priced title ("Happy hour 3-6pm Mon-Fri: $5 cheese quesadilla, $7 smashburger ..."), and each ranked below
        # every row with terms (Recess Beer Garden, 201 m from the Denver ask, at row 89)
        if not _CONCRETE.search(str(deal.get("title") or "")):
            return False
    return _value_detail(deal)[1]


def _value_detail(deal: dict) -> tuple[float, bool]:
    """(value, concrete): value_of's number, and whether the deal states any terms (a price, a discount, a free item)."""
    title = str(deal.get("title") or "")
    text = f"{title}. {deal.get('summary') or ''}"
    dtype = (deal.get("deal_type") or "").lower()
    basis = _basis(deal)
    chain = deal.get("scope") == "brand"
    limited = _time_limited(deal)
    price_counts = bool(basis & DISCOUNT_BASIS) if basis else True
    gates = set(_gates_of(deal))
    with_purchase = "free_with_purchase" in basis or bool(_WITH_PURCHASE.search(title)) or \
        ("min_spend" in gates and bool(_FREE.search(title)))
    scores: list[float] = []
    kinds: set[str] = set()
    priced = 0
    named = False
    saw_price = False
    cap = 1.0

    for it in _jlist(deal.get("items"))[:8]:
        if not isinstance(it, dict):
            it = {"name": str(it)}
        name = str(it.get("name") or "")
        cls, typical, kind = typical_for(name)
        named = named or bool(name.strip())
        price, regular = _num(it.get("price")), _num(it.get("regular_price"))
        free = price == 0 or (price is None and bool(_FREE.search(name)))
        if price is None and not free:
            continue
        if free:
            if _NON_FOOD.search(name):
                continue
            scores.append(_free_score(_FREE.sub(" ", name), with_purchase))
            if kind and kind != "soft":
                kinds.add(kind)
            continue
        saw_price = True
        if re.search(r"\bkids?\b|\bchild(?:ren)?\b", name, re.I) and not regular:
            continue                         # the children's price of a thing is not the deal
        if regular and regular > price:
            d = 1 - price / regular
            scores.append(0.05 if d * 100 <= TRIVIAL_PCT else _s(d))
            priced += 1
        elif price_counts:
            s = _bare(price, cls, typical, limited, chain)
            if s is None:
                continue
            if _ADDON.search(name):
                s = min(s, 0.5)              # an upcharge: what it saves is not known
            scores.append(s)
            priced += 1
        else:
            continue
        if kind and kind != "soft":
            kinds.add(kind)

    # headline price on the row
    price, regular = _num(deal.get("price")), _num(deal.get("regular_price"))
    if price is not None and not scores and not saw_price:
        cls, typical, kind = classify(title)
        saw_price = True
        s = None
        if price == 0:
            m = _FREE_WHAT.search(title)
            s = _free_score(m.group(1) if m else title, with_purchase)
        elif regular and regular > price:
            d = 1 - price / regular
            s = 0.05 if d * 100 <= TRIVIAL_PCT else _s(d)
        elif price_counts:
            s = _bare(price, cls, typical, limited, chain)
        if s is not None:
            scores.append(s)
            priced += 1
            if kind and kind != "soft":
                kinds.add(kind)

    # deal-level discounts: read from the text (what the reader sees), else the stored fields
    pct, sabs = None, _num(deal.get("savings_abs"))
    if _HALF.search(text):
        pct = 50.0
    else:
        m = _PCT.search(text)
        if m:
            pct = float(m.group(1) or m.group(2))
    if pct is None:
        pct = _num(deal.get("savings_pct"))
        if pct is not None and 0 < pct <= 1:
            pct *= 100                                    # stored as a fraction
    if sabs is None:
        m = _ABS.search(text)
        if m:
            sabs = float(m.group(1) or m.group(2))
    bogo = dtype == "bogo" or bool(_BOGO.search(text))
    buy_n = _BUY_N.search(text)
    if pct is None and sabs:
        m = _ABS_OF.search(text)
        if m and float(m.group(2)) > sabs:
            pct = 100 * sabs / float(m.group(2))          # "$10 off $30" is a third off, not "ten dollars"
    if pct is not None and pct > 0:
        if pct <= TRIVIAL_PCT:
            scores.append(0.1)
            cap = min(cap, 0.2)                           # "3% off": trivial
        else:
            scores.append(_s(min(pct, 100) / 100))
        kinds |= _kinds(text)
    elif sabs is not None and sabs > 0 and not priced:
        m = _ABS_WHAT.search(text)
        cls, typical, kind = classify(m.group(2) if m else title)
        base = 30.0 if cls is None else 40.0 if cls == "food" else typical
        base = (price + sabs) if price else (regular or base)
        scores.append(_s(sabs / max(base, sabs * 4)))        # what it comes off is a guess: never more than a quarter
        if sabs <= 1:
            cap = min(cap, 0.2)
        elif sabs <= TINY_ABS:
            cap = min(cap, 0.4)
        kinds |= _kinds(text)
    if buy_n and _NUM_WORDS.get(buy_n.group(1).lower(), 0) != 1 and buy_n.group(1) not in ("1",):
        n = _NUM_WORDS.get(buy_n.group(1).lower()) or int(buy_n.group(1))
        got = _NUM_WORDS.get(buy_n.group(2).lower()) or int(buy_n.group(2))
        scores.append(_s(got / (n + got)))                # "buy 12 get 1 free" is 8% off
        kinds |= _kinds(text)
    elif bogo:
        scores.append(_s(0.5))
        kinds |= _kinds(text)
    elif (dtype == "free_item" or _FREE.search(title)) and not any(_FREE.search(str(i.get("name") or "")) or _num(i.get("price")) == 0
                                                               for i in _jlist(deal.get("items")) if isinstance(i, dict)) \
            and price != 0:
        m = _FREE_WHAT.search(title)
        if not (m and _NON_FOOD.search(m.group(1))):
            scores.append(_free_score(m.group(1) if m else "", with_purchase))
            kinds |= _kinds(title)
    m = re.search(rf"\bup to {_MONEY}", text, re.I)
    if m and float(m.group(1)) <= TINY_ABS and (dtype == "free_item" or _FREE.search(title)):
        cap = min(cap, TINY_CAP)                          # "one free add-on (up to $2)": free, but worth two dollars

    # price points written in the title ("$5 drafts, $7 margaritas") when items were not structured
    if not priced and price_counts:
        for m in _PRICE_POINT.finditer(title):
            saw_price = True
            cls, typical, kind = typical_for(m.group(2))
            s = _bare(float(m.group(1)), cls, typical, limited, chain)
            if s is None:
                continue
            if kind and kind != "soft":
                kinds.add(kind)
            scores.append(s)
            priced += 1

    if not scores:
        named = named or classify(title)[0] is not None
        saw_price = saw_price or bool(re.search(_MONEY, title))
        v = NO_EVIDENCE if saw_price else VAGUE_NAMED if named else VAGUE
    else:
        top = sorted(scores, reverse=True)[:3]
        v = 0.9 * (0.7 * top[0] + 0.3 * sum(top) / len(top))
        if top[0] >= 0.3:
            if "drink" in kinds and kinds & {"food", "dessert"}:
                v += 0.08
            if priced >= 3:
                v += 0.03
        v = max(CONCRETE_FLOOR, min(v, cap))
    if _NON_FOOD.search(title):
        v = min(v, NON_FOOD_CAP)
    if is_standing(deal):
        v = min(v, STANDING_CAP)
    if "new_customer" not in gates and ("signup_reward" in basis or _SIGNUP.search(title)):
        gates.add("new_customer")
    if "kids" not in gates and _KIDS.search(title):
        gates.add("kids")
    if "conditional" not in gates and _COND.search(title):
        gates.add("conditional")
    for g in sorted(gates):
        v *= GATE_FACTOR.get(g, 0.9)
    return round(max(0.02, min(1.0, v)), 3), bool(scores) or saw_price


# ---------------------------------------------------------------- a schedule the deal states only in its own words

_TS_DAY = (r"(?<![a-z])(mon|tues?|wed(?:nes)?|thur?s?|thrs|fri|sat(?:ur)?|sun)(?:days?|s)?(?![a-z])(?![-‑](?:dried|kissed|set|rise|style))")
_TS_DAYS = re.compile(_TS_DAY + r"(?:\.?\s?(?:-|–|—|to|through|thru)\s?" + _TS_DAY + r")?(?!,? (?!1/[234]|2/3)\d{1,2}/\d)", re.I)   # not "Monday 11/23"
_TS_WORDS = [(re.compile(r"\bweek(?:day|night)s?\b(?!-un)|\bmidweek\b", re.I), [0, 1, 2, 3, 4]), (re.compile(r"\bweekends?\b", re.I), [5, 6]),
             (re.compile(r"\bdaily\b|\bevery ?day\b|\b7 days\b|\bseven days\b|\bnightly\b|\bevery night\b|\ball week\b", re.I),
              [0, 1, 2, 3, 4, 5, 6])]
BUT_RX = r"(?:(?<=day )|(?<=days )|(?<=daily )|(?<=night )|(?<=nights )|(?<=evening )|(?<=evenings ))but(?: not)?"      # "every day but Monday"
NOT_RX = r"(?<!wine[ -])(?<!why )not(?: (?:valid|available|offered|good))?"      # before a weekday: "Wine Not Wednesdays" is that day
_TS_NOT = re.compile(rf"\b(?:{BUT_RX}|except|excluding|excl\.?|not (?:valid|available|offered|good)|closed|other than|black ?out)\b", re.I)
_TS_T = r"(?:(\d{1,2})(?::(\d{2}))?\s?(a\.?m\.?|p\.?m\.?)?|(noon|midnight))"
_TS_RANGE = re.compile(r"(?<![\d$£€.:/])" + _TS_T + r"\s?(?:-|–|—|to|until|till|til|through)\s?" + _TS_T.replace(r"(a\.?m\.?|p\.?m\.?)?", r"(a\.?m\.?|p\.?m\.?)")
                       + r"(?![\w%])", re.I)
_TS_OPEN = re.compile(r"(?<![\d$£€.:/])(\d{1,2})(?::(\d{2}))?\s?(a\.?m\.?|p\.?m\.?)\s?(?:-|–|—|to|until|till|til)\s?(?:close|closing|late|last call)\b", re.I)
_TS_ALLDAY = re.compile(r"\ball[- ]day\b|\ball night\b|\bopen (?:to|-|–|until|till) clos(?:e|ing)\b", re.I)


def _ts_min(h, mi, ap, word) -> int | None:
    if word:
        return 720 if word.lower() == "noon" else 1440
    h, mi = int(h), int(mi or 0)
    if not ap:
        return h * 60 + mi if h <= 23 and mi < 60 else None
    if not 1 <= h <= 12 or mi > 59:
        return None
    return (h % 12 + (12 if ap.lower().startswith("p") else 0)) * 60 + mi


@lru_cache(maxsize=20000)
def text_schedule(text: str) -> tuple:
    """What a deal's own words say about when it runs: (days tuple or None, ((start, end or None), ...), says all
    day). "Happy hour Mon-Fri 4-7pm" -> ((0,1,2,3,4), ((960, 1140),), False); "9pm-close" -> an open-ended span.
    Nothing is guessed when the text makes exceptions ("except Fridays", "not valid")."""
    t = str(text or "")
    if _TS_NOT.search(t):
        return None, (), False
    days: set[int] = set()
    for m in _TS_DAYS.finditer(t):
        a = m.group(1).lower()[:3]
        if len(m.group(0)) <= 3 and a in ("sun", "sat", "wed", "mon") and not m.group(0)[:1].isupper():
            continue                              # "sat", "wed", "sun" in running text are words, not days
        i = _W_DAY[a]
        if m.group(2):
            j = _W_DAY[m.group(2).lower()[:3]]
            days |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        else:
            days.add(i)
    for rx, ds in _TS_WORDS:
        if rx.search(t):
            days |= set(ds)
    spans = []
    for m in _TS_RANGE.finditer(t):
        b = _ts_min(m.group(5), m.group(6), m.group(7), m.group(8))
        ap1 = m.group(3) or (None if m.group(4) else (m.group(7) if m.group(5) else None))
        a = _ts_min(m.group(1), m.group(2), ap1, m.group(4))
        if a is None or b is None:
            continue
        if not m.group(3) and not m.group(4) and m.group(5):
            # "11-2pm" is 11am-2pm; "10-2am" is 10pm-2am: the unmarked start is the last such hour before the end
            if a >= b and b <= 720 and m.group(7).lower().startswith("a"):
                a = (a + 720) % 1440
            elif a >= b:
                a = (a - 720) % 1440
        spans.append((a % 1440, b))
    for m in _TS_OPEN.finditer(t):
        a = _ts_min(m.group(1), m.group(2), m.group(3), None)
        if a is not None:
            spans.append((a % 1440, None))
    return (tuple(sorted(days)) or None), tuple(dict.fromkeys(spans)), bool(_TS_ALLDAY.search(t))


_W_DAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "thr": 3, "fri": 4, "sat": 5, "sun": 6}   # "Mon-Thrs" (issue #11)


def _hhmm(m: int) -> str:
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _all_day_then(deal: dict) -> bool:
    """The deal's own words call exactly the row's days "all day"; the hours they state are other days'."""
    from .windows import text_windows
    days = set(_days(deal))
    cl = [c for k in ("title", "summary") for c in text_windows(deal.get(k)) if c["days"]]
    return bool(days) and any(c["all_day"] and days <= set(c["days"]) for c in cl) and \
        not any(c["start"] is not None and set(c["days"]) <= days for c in cl)


def with_text_schedule(deal: dict) -> dict:
    """Serve-time fallback: when the row lacks days (ingest's marker days_unstated) or one side of its hours, and
    the deal's own title or summary states them ("Happy hour 4-7pm" stored with only a start), use the text. The
    stored value is never overridden, only completed: a stored start must be the start of the range in the text.
    Returns the same dict when nothing changes, else a copy with the fields filled and "_text_sched" naming them."""
    st, en = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    need_days = not _days(deal) and "days_unstated" in _basis(deal)
    if (st is not None and en is not None) and not need_days:
        return deal
    days, spans, _ = text_schedule(f"{deal.get('title') or ''}. {deal.get('summary') or ''}")
    patch: dict = {}
    full = [x for x in spans if x[1] is not None]
    if st is None and en is None:
        if len(spans) == 1 and full and not _all_day_then(deal):
            patch["start_time"], patch["end_time"] = _hhmm(full[0][0]), _hhmm(full[0][1])
    elif en is None:
        cand = [x for x in full if x[0] == st % 1440]
        # (review of PR #52) "3pm - close Mon & Thu, 3-6:30pm other days": the words also say this start runs to
        # close, so the other range's end is not this row's (Islands' Monday window was stored 3-6:30pm)
        if len(cand) == 1 and (st % 1440, None) not in spans:
            patch["end_time"] = _hhmm(cand[0][1])
    elif st is None:
        cand = [x for x in full if x[1] % 1440 == en % 1440]
        cand = cand if not any(b is None for _, b in spans) else []   # an open-ended span beside it: ambiguous
        if len(cand) == 1:
            patch["start_time"] = _hhmm(cand[0][0])
    if need_days and days and len(spans) <= 1 and not (len(days) == 7 and _basis(deal) & (EVERYDAY_BASIS | MENU_BASIS)):
        # (round 9: "its everyday price" in a menu price's summary is not a schedule: "every day" read off it made
        # menu prices look like all-day deals in best-mode answers)
        patch["days"] = list(days)
    if not patch:
        return deal
    return {**deal, **patch, "_text_sched": sorted(patch)}


_ALLDAY_ONLY = re.compile(r"\ball[- ]day\b|\bopen (?:to|-|–|until|till) clos(?:e|ing)\b", re.I)


def says_all_day(deal: dict) -> bool:
    t = f"{deal.get('title') or ''}. {deal.get('summary') or ''}"
    from . import quote_times
    if quote_times.job_rules_on():
        # (2026-11-30, `jobs window-fixes --fix all-night` only; blind read P064) "all night" is an evening with no stated start, not all day:
        # Parc's "Monday all night" happy hour was stored and said as "Mon all day"
        return bool(_ALLDAY_ONLY.search(t)) and not _TS_NOT.search(t)
    return text_schedule(t)[2]


def all_day(deal: dict) -> bool:
    """No hours on the row and that MEANS all day (the store contract: NULL start and end = all day): ingest did not
    mark hours_unstated, and either the text says "all day" or the deal does not call itself a happy hour or a meal
    (an hour-less "happy hour" or "lunch special" is not all day)."""
    if deal.get("start_time") or deal.get("end_time"):
        return False
    if deal.get("_all_day") is False:
        return False                          # a window of several, without hours (window_views)
    if deal.get("_all_day") or says_all_day(deal):
        return True                           # the deal's own words: "50% off all sake, all day"
    if "hours_unstated" in _basis(deal) or _jlist(_tags(deal).get("meal_period")):
        return False
    # daypart TAGS do not make hours ("lunch, dinner" on a Monday burger combo); a daypart in the deal's own name does
    return (deal.get("deal_type") or "") != "happy_hour" and not _title_dayparts(str(deal.get("title") or ""))


# ---------------------------------------------------------------- per-deal profile (cached: nothing here needs a clock)

# what fits a morning: coffee, breakfast and bakery things, juice; alcohol only when it is a brunch drink
_MORNING_CLASSES = {"breakfast_sandwich", "bagel", "donut", "pastry", "latte", "coffee", "boba", "breakfast", "brunch"}
_MORNING_TEXT = re.compile(r"\bbreakfast|\bbrunch|\bmorning|\bbagels?\b|\bcoffees?\b(?! liqueur)|\blattes?\b|\bespressos?\b(?! martini)|"
                           r"\bcappuccino|\bcold brews?\b(?! martini)|\bpastr|\bcroissant|\bdonut|\bdoughnut|\bmuffin|\bpancake|"
                           r"\bwaffle|\bomelet|\beggs?\b|\boatmeal|\bsmoothie|\bjuices?\b|\btea\b|\bmatcha|\bbiscuits?\b|"
                           r"\bhash ?browns?|\bscones?\b|\bavocado toast|\bacai", re.I)
_MORNING_DRINK = re.compile(r"\bmimosas?|\bbloody mar|\bbellinis?|\bbrunch|\bbreakfast|\birish coffee", re.I)
_MORNING_ONLY = re.compile(r"\bbreakfast|\bbrunch|\bmimosas?|\bbloody mar|\bbellinis?|\bmorning|"
                           r"\b(?:champagne|prosecco|bubbly|cava)\b[^.;]{0,40}\b(?:orange juice|o\.?j\.?)\b", re.I)
# a perk on the fee, not on the food: never the lead of a walk-up ask, never a row of `deals` for a chain
_FEE_PROMO = re.compile(r"\bdelivery fees?\b|\bfree delivery\b|\$0 delivery|\bno delivery fee|\bservice fees?\b", re.I)
_ALCOHOL = re.compile(r"martinis?|cocktails?|\bbeers?\b|\bwines?\b|\bshots?\b|margaritas?|\bdrafts?\b|\bpints?\b|sangrias?|"
                      r"\bsake\b|\bwells?\b|spritz|tequila|whiske?y|bourbon|vodka|mezcal|\bipas?\b|seltzers?|champagne|prosecco|"
                      r"pitchers?|\bbuckets?\b|\bbooze|\bliquor|\bros[eé]\b|\bbottomless\b", re.I)
_FEE = re.compile(r"\bfees?\b|\bdelivery\b|\bshipping\b|\bsurcharge\b|\bdeposit\b|\bgratuity\b|\bcover(?: charge)?\b|"
                  r"\bcorkage\b|\bparking\b", re.I)
_PROFILES: dict = {}
_PROFILE_MAX = 200_000     # above the store's active deals (95,187 on 2026-12-24): when the cap is below them, warm() empties what it fills


def profile(deal: dict) -> dict:
    """Everything about a deal that does not depend on the clock or the asker, computed once per stored version:
    value, standing / sign-up / never-serve / condition flags, the text item asks are matched on (title and item
    names only), priced entries, the kinds and categories it is about, a stated minimum spend."""
    tags = _tags(deal)
    key = deal.get("_pk")              # search.read_graph builds the key once per row; other callers get it built here
    if key is None:
        key = (deal.get("deal_id"), deal.get("title"), deal.get("last_checked"), str(deal.get("items")),
               deal.get("price"), deal.get("deal_type"), deal.get("scope"), str(deal.get("days")), deal.get("start_time"),
               deal.get("end_time"), deal.get("valid_to"), str(sorted((k, tuple(sorted(map(str, _jlist(v))))) for k, v in tags.items())),
               str(deal.get("gates")), deal.get("code"), deal.get("channel"), deal.get("savings_abs"), deal.get("savings_pct"),
               deal.get("summary"), deal.get("serves"), deal.get("min_qty"))
    else:
        key = (key, str(deal.get("start_time")), str(deal.get("end_time")), str(deal.get("days")))   # text-completed rows differ
    try:
        hash(key)
    except TypeError:
        key = _hashable(key)           # (review of PR #52) whoever built `_pk`, a list in it never drops the row
    hit = _PROFILES.get(key) if deal.get("deal_id") else None
    if hit is not None:
        return hit
    title = str(deal.get("title") or "")
    gates = _gates_of(deal)
    entries = []            # (name lower, price or None, class, kind, is add-on, is a fee, price shown in the title)
    shown = {float(x) for x in re.findall(_MONEY, title)}
    kinds: set[str] = set()
    classes: set[str] = set()
    names = []
    for it in _jlist(deal.get("items")):
        if not isinstance(it, dict) or not it.get("name"):
            continue
        name = str(it["name"])
        names.append(name)
        cls, kind = lead_kind(name)
        price = _num(it.get("price"))
        entries.append((name.lower(), price, cls, kind, bool(_ADDON.search(name)), bool(_FEE.search(name)),
                        price is not None and price in shown))
        if kind and kind != "soft":
            kinds.add(kind)
        if cls:
            classes.add(cls)
    for m in _PRICE_POINT.finditer(title):               # "$3 tacos" in the title, when the items do not say it
        words = m.group(2).strip().lower()
        cls, kind = lead_kind(words)
        if not any(e[1] == float(m.group(1)) and (e[2] == cls or words.split()[0] in e[0]) for e in entries):
            entries.append((words, float(m.group(1)), cls, kind, False, bool(_FEE.search(words)), True))
    if not kinds:
        for clause in re.split(r"[,;:]|\band\b", title):
            cls, kind = lead_kind(clause)
            if kind and kind != "soft" and cls not in ("food", "lunch"):
                kinds.add(kind)
                classes.add(cls)
    if kinds == {"drink"}:
        # (2026-11-18) the words guessed a drink ("Go Buckets ...: 4 nuggets, 2 wings or 1 tender with fries": a
        # bucket read as a beer bucket) while every dish it links is food: the links decide. KFC's Go Buckets were
        # then neither "wings for dinner" nor kept off "two for one drinks"
        up = _onto.closure_up(dish_links(deal))
        if "food" in up and "drinks" not in up:
            kinds = {"food"}
            classes = {c for c in classes if _KIND_OF_CLASS.get(c) != "drink"}
    cats = [{"drink": "drinks"}.get(k, k) for k in ("drink", "food", "coffee", "dessert") if k in kinds]
    if not cats:
        cats = [str(c) for c in _jlist(tags.get("category"))]
    if not cats:
        cats = ["drinks"] if (deal.get("deal_type") == "happy_hour" or "happy_hour" in _dayparts(deal)) else ["food"]
    spend = None
    for m in _MIN_SPEND.finditer(f"{title}. {deal.get('summary') or ''}"):
        x = next((float(g) for g in m.groups() if g), None)
        if x is not None and (spend is None or x > spend):
            spend = x
    value, concrete = _value_detail({**deal, "gates": gates})
    text_l = " | ".join([title] + names).lower()
    alcohol = bool(_ALCOHOL.search(text_l)) or "drink" in kinds
    morning = bool(_MORNING_DRINK.search(text_l)) or \
        ((bool(classes & _MORNING_CLASSES) or bool(_MORNING_TEXT.search(text_l))) and not alcohol)
    # terms: a price, a discount or a free item ON FOOD OR DRINK ("$0 delivery fee" and free parking are not)
    prof = {"value": value, "terms": concrete and has_terms(deal) and not _NON_FOOD.search(title),
            "standing": is_standing(deal), "never": never_serve(deal),
            "signup": is_signup(deal), "cond": condition_of(deal), "text": " | ".join([title] + names).lower(),
            "entries": entries, "kinds": kinds, "classes": classes, "cats": cats, "gates": gates, "min_spend": spend,
            # morning: coffee, breakfast and bakery things, juice, or an explicit brunch drink (mimosa, bloody mary);
            # morning_only: the deal names breakfast or brunch (it is over by mid-afternoon when it states no hours)
            "alcohol": alcohol, "morning": morning, "morning_only": bool(_MORNING_ONLY.search(title)),
            # (2026-11-19, seed-7 truth) an offer for a table, not one diner: a Dish it links to is a party-size one
            # (ontology `party`: family feasts, "serves 4", party packs, "meal for 4"). IHOP's $39.99 Family Feast
            # led three breakfast answers while its $6 value menu sat behind it
            # (2026-11-20, blind s8 test) a chain offer table row carries it typed, by rule from its own terms
            # (chain_offers.serves_of: two pizzas, ten chili dogs, "2 or more" mediums); other rows read the links
            # (`party_links`: the links' reading alone, which THE chain rule's slots in rank_find still go by)
            "party_links": (pl := any(_onto.DISH.get(x, {}).get("party") for x in dish_links(deal))),
            # (2026-11-21, panel v1) every row is typed by the one rule, a local row too: Giovannie's "cheese pizza,
            # 6 garlic knots & 2-liter soda" and La Roma's "50 pc wings ... for $75" led one person's dinner ask
            # because only chain table rows carried `serves`
            "party": (sv := _serves(deal))["serves"] == "group" or pl,
            # (2026-11-20) made for a table (a family meal, a bundle, kids eat free), not a buy-several deal: what a
            # group ask puts first (chain_offers.family_offer, or the party Dish links)
            "family": pl or _family(deal),
            "made": _who.made_for(deal, lambda t: _family({"title": t}, kids=False), _serves(deal)["serves"] == "group", "kids" in gates),
            # (2026-11-23) one person's format, for a group ask (group_fit)
            "single": single_serve(deal),
            "min_qty": _num(sv.get("min_qty")),
            "with_purchase": bool(_KIDS.search(title) or _WITH_PURCHASE.search(title) or "kids" in gates)}
    if deal.get("deal_id"):
        if len(_PROFILES) >= _PROFILE_MAX:
            _PROFILES.clear()
        _PROFILES[key] = prof
    return prof


def _serves(deal: dict) -> dict:
    """Who the row feeds: the chain offer table's typed `serves` / `min_qty`, else the same rule over the row's own
    words now (chain_offers.serves_of, memoised): the one reading for every row, chain or local.
    (review of #45) A row with no typed `serves` is read from its title alone. Its summary and item list are the
    reader's paraphrase of a page, not the offer's terms: "$8 burgers on Wednesdays" summarised as "six burgers are $8
    each", a happy hour's items naming "snacks to share", "$4.29 ... in a review" read as a 29-inch pizza. On the
    live copy those made 249 local rows a group's, a third of them plainly one person's (drinks happy hours among
    them). A title that prices three or more things is a list of specials ("Happy hour: $6 beer, $10 wine, $12
    cocktails, snacks to share"): one shareable line in it does not make the row a group's."""
    if deal.get("serves"):
        return {"serves": deal["serves"], "min_qty": deal.get("min_qty")}
    from . import chain_offers
    title = str(deal.get("title") or "")
    if len(_LIST_PRICES.findall(title)) >= 3:
        return {"serves": "one", "min_qty": None}
    return chain_offers._serves_memo(title, "", None)


_LIST_PRICES = re.compile(r"[$£€]\s?\d")


def _family(deal: dict, kids: bool = True) -> bool:
    from . import chain_offers
    return chain_offers.family_offer({"title": deal.get("title"), "terms": deal.get("summary"), "items": deal.get("items")}, kids)


# (2026-11-23 panel baseline: group asks 17% correct, 24 of 29 led by one person's offer: Domino's personal pizza,
# McDonald's meal deal, IHOP's value menu, a lunch special) the formats that feed one person, read on the title: a
# personal / single item, a meal or combo, a value menu, a lunch special or set, a box or bowl. An offer that applies to
# the whole table (a happy hour, a percentage or amount off, a BOGO, kids eat free) is not one of these.
_SINGLE_SERVE = re.compile(r"\b(?:personal|individual|single|solo|for one|for me|one[- ]person)\b|\b(?:\d|two|three) for me\b|"
                           r"\bmeals?\b|\bcombos?\b|\bvalue (?:menu|meals?)\b|\b(?:dollar|under \$\d+) menu\b|"
                           r"\b(?:lunch|dinner|breakfast) (?:specials?|combos?|sets?|plates?|boxe?s?)\b|\bmeal of the day\b|"
                           r"\bbento\b|\bbowls?\b|\bbox\b|\bplatter for one\b|\bentr[eé]e\b", re.I)
_TABLE_WIDE = re.compile(r"happy[- ]?hours?|\d\s?%|\bpercent\b|half[- ]?(?:off|price)|\bbogo\b|\bbuy (?:one|1|2|two)\b|"
                         r"\b2[- ]?for[- ]?1\b|\btwo for one\b|[$£€]\s?\d+(?:\.\d\d)?\s+off\b|\bkids? (?:eat|dine)\b|"
                         r"\ball you can\b|\bbottomless\b|\bpitchers?\b|\bto share\b|\bshareables?\b", re.I)


def single_serve(deal: dict) -> bool:
    """(2026-11-23) One person's format (a personal pizza, a meal deal, a value menu, a lunch special), on the title;
    never a group's offer (profile party) or one that applies to the whole table (_TABLE_WIDE)."""
    title = str(deal.get("title") or "")
    return bool(_SINGLE_SERVE.search(title)) and not _TABLE_WIDE.search(title)


GROUP_SINGLE = 2

# (panel 57, review of #56 fresh ask r56-063) a per-order limit: Buffalo Wild Wings' Thursday BOGO says "limit 1", so
# for an office lunch for 8 it saves one order. Per person ("one per person", "limit 1 per guest") is not one: each
# person at the table can use it.
_PER_ORDER = r"(?:order|check|table|transaction|visit|customer|account|guest check|ticket|household|party|purchase|car)"
# ("limit one" alone, or "limit one per order"; never "limited to one drink per patron", "limit one with a full dinner",
# "limit one offer per guest": those are per person)
_ORDER_LIMIT = re.compile(rf"\blimit(?:ed to)?:?\s*(?:1|one)\b(?:(?=\s*(?:[.,;:)!]|$))|"
                          rf"\s+(?:(?:offer|coupon|deal)\s+)?(?:per|each)\s+{_PER_ORDER}\b)|"
                          rf"\b(?:1|one)\s+(?:offer\s+|coupon\s+|deal\s+)?per\s+{_PER_ORDER}\b|"
                          rf"\bmax(?:imum)?\.?\s*(?:of\s+)?(?:1|one)\s+per\s+{_PER_ORDER}\b", re.I)


def order_limit(deal: dict) -> str | None:
    """"limit 1 per order" when the offer's own words (title, then terms / summary) cap it at one per order, check,
    table or visit; None otherwise (and for a per-person limit)."""
    for s in (deal.get("title"), deal.get("summary"), deal.get("terms")):
        m = _ORDER_LIMIT.search(str(s or ""))
        if m:
            w = re.search(rf"\b{_PER_ORDER}\b", m.group(0), re.I)
            return f"limit 1 per {w.group(0).lower() if w else 'order'}"
    return None


def group_fit(prof: dict, deal: dict, intent: dict) -> float:
    """(2026-11-23) How well an offer feeds a group or family ask: under 1 made for the people asked for (who.feeds); 1 the rest alike: food for several, a "2 or more" order, an offer anyone at the table can use (a happy hour, a
    percentage off, a large pizza), so a place's own offer still comes before a chain's buy-several code by the keys
    after this one (2026-11-20); GROUP_SINGLE one person's format (single_serve), last. A group ask puts them in this
    order."""
    if intent.get("couple"):
        return 0 if prof["family"] else 1
    made = _who.feeds(prof["made"], intent, _drinks_only(prof))
    if made != 1:
        return made
    if prof["party"]:
        return 1
    if order_limit(deal):
        # (panel 57) one per order of an offer not made for a table (a BOGO, a priced item): one person's format on a
        # group ask, whatever its kind (a party-size offer limited to one still feeds the table, above)
        return GROUP_SINGLE
    if (prof["min_qty"] or 0) >= 2:
        return 1
    t = str(deal.get("title") or "")
    if _WITH_PURCHASE.search(t) and not _KIDS.search(t) and not _TABLE_WIDE.search(t):
        # (review of #56, out-of-panel asks: "need to feed 6 people cheap" led by McDonald's "free medium fries with a
        # $1+ app purchase") a free add-on with a purchase feeds no one by itself: with one person's formats
        return GROUP_SINGLE
    return GROUP_SINGLE if prof.get("single") else 1


_TWO = re.compile(r"\bfor (?:two|2|a couple)\b(?! (?:hours?|days?|adults|large|pieces)\b)|\bcouples?\b(?! of\b)|\bdate[ -]nights?\b", re.I)


def wrong_for_two(d: dict) -> bool:
    """A row plainly wrong for a couple's night out: a kids' or family offer, or a fast-food or cafe chain's. Never one whose
    title says it is for two."""
    from . import chain_offers
    v, title = d.get("venue") or {}, str(d.get("title") or "")
    return not _TWO.search(title) and (
        "kids" in profile(d)["made"] or bool(re.search(r"(?i)\bfamil(?:y|ies)\b(?![ -]style)", title)) or _who.party_range(d)[0] > 2 or
        any(chain_offers.is_counter(k) for k in (d.get("brand_key"), v.get("brand_key"), v.get("branch_of"))))


def _drinks_only(prof: dict) -> bool:
    food = "food" in prof["cats"] or prof["kinds"] & {"food", "coffee", "dessert"}
    return not food and bool(prof["alcohol"] or prof["kinds"] == {"drink"})


def _breakfast_dish(deal: dict) -> bool:
    """The deal links to a breakfast dish (anything under "breakfast item": an Egg McMuffin, chilaquiles, a
    breakfast burrito) and to no alcohol (a meal-part link of the Dish taxonomy)."""
    up = _onto.closure_up(dish_links(deal))
    return "breakfast item" in up and "alcohol" not in up


def breakfast_chain_meal(deal: dict, venue: dict | None) -> bool:
    """(2026-11-19, seed-5 truth check) A meal deal of an all-day breakfast chain (registry kind "breakfast":
    Denny's, IHOP, Waffle House; search puts it on the branch as `brand_kind`) that names no dish of another kind
    and no alcohol: Denny's "Triple Play combo meals from $6.99" holds Slams and breakfast sliders all day, so it
    answers a breakfast ask. A burger or sandwich deal there still does not."""
    if (venue or {}).get("brand_kind") != "breakfast":
        return False
    prof = profile(deal)
    food = {c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "food"}
    title = str(deal.get("title") or "")
    return not prof["alcohol"] and "food" in prof["kinds"] and not (food - _GENERIC_FOOD) and \
        not _OTHER_DISH.search(title) and not _OTHER_MEAL.search(title)   # (IHOP's "Lunch/dinner beverage bundle")


_OTHER_MEAL = re.compile(r"\b(?:lunch|dinner|supper|late[- ]night|happy hour)\b", re.I)


def morning_ok(deal: dict, venue: dict | None = None) -> bool:
    """Does the deal fit a morning? Its own items do (coffee, breakfast, bakery, juice; alcohol only as a brunch
    drink; a dish linked under "breakfast item"), or the venue is a cafe / bakery / breakfast place and the deal is
    not about alcohol, or it is an all-day breakfast chain's meal deal (breakfast_chain_meal)."""
    prof = profile(deal)
    return prof["morning"] or (venue_kind(venue) == "cafe" and not prof["alcohol"]) or _breakfast_dish(deal) or \
        breakfast_chain_meal(deal, venue)


def hour_misfit(deal: dict, venue: dict | None, daypart: str | None) -> str | None:
    """Why a deal that is on does not answer the hour the ask is about, or None: at breakfast time only what fits
    a morning does (not wine, oysters, a burger special); late at night a brunch or breakfast deal does not."""
    if daypart == "breakfast" and not morning_ok(deal, venue):
        return "not a morning deal"
    if daypart == "late_night" and profile(deal)["morning_only"]:
        return "a brunch deal"
    return None


# ---------------------------------------------------------------- time

# The clock range each daypart means (minutes after midnight; late night runs to 3am). Used to decide whether a deal
# belongs to an asked daypart, and as the plausible window of a deal that states no hours.
DAYPART_WINDOWS = {"breakfast": (5 * 60, 11 * 60), "brunch": (9 * 60, 15 * 60), "lunch": (11 * 60, 15 * 60),
                   "happy_hour": (14 * 60, 19 * 60), "dinner": (17 * 60, 22 * 60), "late_night": (21 * 60, 27 * 60)}
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SOON_MIN = 90
ENDING_MIN = 20
FIT = {"on_now": 1.0, "starts_soon": 0.85, "later_today": 0.6, "other_day": 0.25}   # later_today eases to 0.4 by 8 h out
FIT_ASSUMED_ON = 0.8                  # "likely on now, hours not listed"
FIT_ASSUMED_LATER = 0.45              # hours not listed, and not inside the deal's daypart range now
FIT_CONDITIONAL = 0.3                 # runs only when something else happens (a home game, a ticket)
FIT_UNCONFIRMED = 0.5                 # the source names no days (basis 'days_unstated') and its hours fit the clock
NIGHT_END = 29 * 60                   # one day's opening hours (and a deal's window) never run past 5am the next day
# Opening hours we do NOT know (the map has none for 40% of deal venues): a conservative prior by venue type, used
# only to decide whether an all-day / hour-less / open-ended deal may be "likely on" (always hedged, never tier 1).
# (open, close on Sun-Thu, close on Fri-Sat), minutes; tuning constants from the round-4 misses (bars that open at
# 5pm, kitchens that close at 9, weeknight closes at 11pm-midnight), not sourced facts.
PRIOR_HOURS = {"bar": (17 * 60, 23 * 60, 25 * 60), "nightclub": (21 * 60, 26 * 60, 26 * 60),
               "cafe": (7 * 60, 16 * 60, 16 * 60), "fast_food": (6 * 60 + 30, 22 * 60, 22 * 60),
               "restaurant": (11 * 60 + 30, 21 * 60, 22 * 60)}
BAR_WEEKEND_OPEN = 12 * 60            # bars and pubs on Sat/Sun
DAY_MENU_FROM = 11 * 60               # an all-day / hour-less deal on lunch-or-later items does not start before this
CHAIN_MENU_FROM = 10 * 60 + 30        # ... at a chain or fast-food counter (the lunch menu)
MORNING_ONLY_UNTIL = 16 * 60          # an hour-less brunch / breakfast deal is over by then
_OH_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


def _hm(t) -> int | None:
    """'16:00' | '1600' | '4pm' | '4:30 PM' -> minutes after midnight; None when unreadable. '24:00' -> 1440."""
    if t is None:
        return None
    return _hm_cached(str(t))


@lru_cache(maxsize=4096)
def _hm_cached(t: str) -> int | None:
    s = t.strip().lower()
    m = re.fullmatch(r"(\d{1,2}):?(\d{2})?\s*([ap])\.?m?\.?", s)
    if m:
        h, mi = int(m.group(1)) % 12, int(m.group(2) or 0)
        return (h + (12 if m.group(3) == "p" else 0)) * 60 + mi if mi < 60 else None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", s) or re.fullmatch(r"(\d{2})(\d{2})", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    return h * 60 + mi if h <= 24 and mi < 60 else None


def _date(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def clock(minutes: int) -> str:
    """420 -> '7am', 1110 -> '6:30pm', 0/1440 -> 'midnight', 720 -> 'noon'."""
    minutes %= 1440
    if minutes == 0:
        return "midnight"
    if minutes == 720:
        return "noon"
    h, m = divmod(minutes, 60)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''}{'am' if h < 12 else 'pm'}"


def span_text(a: int, b: int) -> str:
    """(960, 1140) -> '4-7pm'; (660, 900) -> '11am-3pm'; (1320, 120) -> '10pm-2am'; (660, 120) -> '11am-2am'."""
    x, y = clock(a), clock(b)
    if (b - a) % 1440 > 720:             # (2026-12-21) more than half a day: "11-2am" read as three hours at night
        return f"{x}-{y}"
    if x[-2:] == y[-2:] and x[-1] == "m" and y[-1] == "m":
        x = x[:-2]
    return f"{x}-{y}"


_OH_TIME = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\+?$")
_OH_OPEN_END = re.compile(r"^(\d{1,2}):(\d{2})\+$")


@lru_cache(maxsize=50000)
def _opening_spans(spec: str, dow: int):
    # drop fallbacks; a comment alone after the days (Mo-We,Su "open for events") is no regular opening: closed
    spec = re.sub(r'((?:^|;)\s*(?:[A-Z][a-z](?:-[A-Z][a-z])?(?:,\s*)?)+)\s*"[^"]*"\s*(?=;|$)', r"\1 off", spec.split("||")[0])
    spec = re.sub(r'"[^"]*"', "", spec).strip().rstrip(";").strip()                  # ... other comments are dropped
    if spec == "24/7":
        return ((0, 1440),)
    found = None
    # rules are split on ";" and on a comma that ends one rule and starts the next ("... 22:00, Fr 11:00-...",
    # "Mo-Tu off, We-Fr 16:00-26:00")
    parts = re.split(r";|(?:(?<=\d)\+?|(?<=off)|(?<=closed))\s*,\s*(?=(?:[A-Z][a-z](?:-[A-Z][a-z])?(?:,\s*)?)+\s+(?:\d|off\b|closed\b))", spec)
    for rule in parts:
        rule = rule.strip()
        if not rule or rule.startswith(("PH", "SH")) or \
                re.match(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|easter|\d{4})\b", rule):
            continue                                     # holiday and dated exceptions: the weekly rules are what we use
        m = re.match(r"^((?:[A-Z][a-z](?:-[A-Z][a-z])?(?:,\s*)?)+)?\s*(.*)$", rule)
        if not m:
            return None
        dspec, times = (m.group(1) or "").strip().rstrip(","), m.group(2).strip()
        days: set[int] = set()
        if not dspec:
            days = set(range(7))
        for p in [x.strip() for x in dspec.split(",") if x.strip()]:
            a, _, b = p.partition("-")
            if a not in _OH_DAYS or (b and b not in _OH_DAYS):
                return None
            i, j = _OH_DAYS.index(a), _OH_DAYS.index(b or a)
            days |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        spans: list[tuple[int, int]] = []
        if times not in ("off", "closed"):
            for t in times.split(","):
                t = t.strip()
                mm = _OH_TIME.match(t)
                if not mm:
                    oe = _OH_OPEN_END.match(t)           # "17:00+": open from 5pm, no stated close
                    if oe and int(oe.group(1)) <= 24 and int(oe.group(2)) < 60:
                        a_ = int(oe.group(1)) * 60 + int(oe.group(2))
                        spans.append((a_ % 1440, (a_ + 240) % 1440))
                        continue
                    return None
                h1, m1, h2, m2 = (int(x) for x in mm.groups())
                # OSM writes a close after midnight as 24:00 + the hour: "11:00-26:00" closes at 2am the next day
                if h1 > 24 or h2 > 48 or m1 > 59 or m2 > 59:
                    return None
                a_, b_ = h1 * 60 + m1, h2 * 60 + m2
                if a_ >= 1440:
                    a_ -= 1440
                if b_ > 1440:
                    b_ -= 1440                           # end <= start reads as "past midnight" below
                    if b_ >= a_ and h2 >= 24 and a_ != b_:
                        b_ = a_                          # 10:00-36:00: open round the clock, in effect
                spans.append((a_, b_))
        if dow in days:
            # a later rule replaces an earlier one for the same day (the OSM rule), except when the two do not
            # overlap at all: "Mo-Su 12:00-16:00; Mo-Th,Su 17:00-22:00" is a lunch and a dinner service, both open
            if found and spans and all(b_ <= c or d <= a_ for a_, b_ in spans for c, d in found
                                       if b_ > a_ and d > c):
                found = tuple(sorted(set(found) | set(spans)))
            else:
                found = tuple(spans)
    return found if found is not None else (() if parts else None)


def opening_spans(spec: str | None, dow: int) -> list[tuple[int, int]] | None:
    """Opening spans (start, end minutes; end <= start means past midnight) for weekday `dow` from an OSM
    opening_hours string. None = unknown/unparseable; [] = closed that day. Common forms only; hours past midnight
    written the OSM way ("Mo-Su 11:00-26:00", "Fr-Sa 10:30-25:00") close at 2am / 1am the next day. Never raises."""
    if not spec or not isinstance(spec, str):
        return None
    try:
        got = _opening_spans(spec, int(dow) % 7)
    except Exception:  # noqa: BLE001 - one odd opening_hours string must never fail a request
        return None
    return list(got) if got is not None else None


def _merge(spans: list[tuple[int, int]], gap: int = 150) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(spans):
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _intersect(xs: list[tuple[int, int]], ys: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out = []
    for a, b in xs:
        for c, d in ys:
            lo, hi = max(a, c), min(b, d)
            if hi - lo >= 15:
                out.append((lo, hi))
    return sorted(set(out))


_BAR_NAME = re.compile(r"\b(?:bars?|pubs?|taverns?|saloons?|lounges?|tap ?rooms?|tap ?house|ale ?house|brew(?:ery|ing|pub|house)|"
                       r"beer (?:hall|garden)|biergarten|cantina|speakeasy|cocktails?|wine bar|sports bar)\b", re.I)
_CAFE_NAME = re.compile(r"\b(?:caf[eé]s?|coffee|espresso|roasters?|bakery|bakeshop|boulangerie|patisserie|bagels?|donuts?|doughnuts?|"
                        r"diner|breakfast|brunch|pancakes?|waffles?|creperie|juice|smoothies?|tea ?(?:house|room)|boba)\b", re.I)
_CAFE_CUISINE = {"coffee shop", "coffee", "cafe", "bagel", "donut", "doughnut", "breakfast", "bakery", "bubble tea", "juice",
                 "pancake", "crepe", "tea", "brunch"}


def venue_kind(venue: dict | None) -> str:
    """bar | nightclub | cafe | fast_food | restaurant: the kind of place, from the map's amenity tag, its cuisine
    tag, a chain's brand_key, else the venue's name. Decides the opening-hours prior (PRIOR_HOURS)."""
    v = venue or {}
    am = str(v.get("amenity") or "").lower()
    cuisines = {x.strip().lower().replace("_", " ") for x in re.split(r"[;,]", str(v.get("cuisine") or "")) if x.strip()}
    name = str(v.get("name") or "")
    if am == "nightclub":
        return "nightclub"
    if am in ("bar", "pub", "biergarten", "brewery"):
        return "bar"
    if am in ("cafe", "ice_cream") or cuisines & _CAFE_CUISINE:
        return "cafe"
    if am in ("fast_food", "food_court"):
        return "fast_food"
    if am == "restaurant":
        return "restaurant"         # before brand_key: ingest gives every multi-branch business one, sit-down ones too
    if v.get("brand_key"):
        return "fast_food"
    if _CAFE_NAME.search(name):
        return "cafe"
    if _BAR_NAME.search(name):
        return "bar"
    return "restaurant"


def prior_hours(venue: dict | None, dow: int) -> tuple[int, int]:
    """(open, close) minutes we ASSUME for a venue whose opening hours are not listed; close may pass 1440."""
    kind = venue_kind(venue)
    o, c_week, c_end = PRIOR_HOURS[kind]
    if kind == "bar" and dow in (5, 6):
        o = BAR_WEEKEND_OPEN
    return o, (c_end if dow in (4, 5) else c_week)


@lru_cache(maxsize=50000)
def _day_spans(spec: str, dow: int):
    """Opening spans that START on weekday `dow`, as (a, b) with b > a (b > 1440: past midnight), never past
    NIGHT_END; () = closed; None = unknown, unparseable, or not believable (a span that starts late at night and
    runs most of the next day is a typo in the map: "Mo-Th 23:30-22:30")."""
    # "A || B": B is the fallback rule set (a cafe by day "||" a bar by night): the venue is open in either
    parts = [opening_spans(p, dow) for p in spec.split("||") if p.strip()] if "||" in spec else [opening_spans(spec, dow)]
    parts = [p for p in parts if p is not None]
    if not parts:
        return None
    got = [x for p in parts for x in p]
    out = []
    for a, b in got:
        if b <= a:
            b += 1440
        if a >= 20 * 60 and b - a >= 16 * 60:
            return None
        if a < 12 * 60 and 1440 < b <= 1440 + 6 * 60 and b - 720 > a and _closes_by_evening(spec, dow):
            b -= 720           # "Mo-Sa 10:00-19:00; Su 10:00-04:00": 4pm, not 4am (seed-5 truth check, TASTE)
        if b > NIGHT_END and not (a == 0 and b == 1440):
            b = max(a + 15, NIGHT_END)
        out.append((a, b))
    return tuple(sorted(out))


def _closes_by_evening(spec: str, dow: int) -> bool:
    """Every other day the hours name (three at least) opens and closes the same day by 8pm: a morning opening
    that "closes" at 1-6am on `dow` is then a 12-hour slip in the map (10:00-04:00 meant 4pm), not a late night.
    (Review of #31: by 10pm cut real late Saturdays: a taqueria open to 1:30am beside 10pm weekdays, "Sa 10:00-26:00",
    a bar whose other days are open-ended "16:00+". 11 of 43,908 mapped venues are read as pm, all cafes and day places.)"""
    if "+" in spec or re.search(r"\b2[4-9]:\d\d", spec):
        return False
    ends = []
    for d in range(7):
        if d == dow:
            continue
        for a, b in opening_spans(spec, d) or ():
            if b <= a:
                return False
            ends.append(b)
    return len(ends) >= 3 and max(ends) <= 20 * 60


def open_spans(venue: dict | None, day: date) -> tuple[list | None, list | None]:
    """(own, full) for local date `day`: `own` = the opening spans that start that day; `full` = those plus the
    tail of the previous evening's span that runs past midnight (as (0, b)). (None, None) when the venue's hours
    are not known; ([], ...) when it is closed that day."""
    spec = (venue or {}).get("opening_hours")
    if not spec or not isinstance(spec, str):
        # hours unknown, but the venue's site names days it is closed (search attaches `closed_days`, Mon=0)
        if day.weekday() in ((venue or {}).get("closed_days") or ()):
            return [], []
        return None, None
    own = _day_spans(spec, day.weekday())
    if own is None:
        return None, None
    prev = _day_spans(spec, (day.weekday() - 1) % 7) or ()
    tail = [(0, b - 1440) for a, b in prev if b > 1440]
    return list(own), sorted(set(tail + list(own)))


def open_weekdays(venue: dict | None, start_time: str | None = None) -> list[int] | None:
    """Weekdays (Mon=0) the venue opens by its stored hours, or by the closed days its site names when it has no
    hours; None when that is not known or it opens every day. A window starting before 5am also runs on a day whose
    previous evening's span passes midnight. A deal stored as running every day runs on these days only."""
    spec = (venue or {}).get("opening_hours")
    if spec and isinstance(spec, str):
        spans = [_day_spans(spec, d) for d in range(7)]
        if any(s is None for s in spans) or not any(spans):
            return None
        early = (_hm(start_time) if start_time else 9999) < SMALL_HOURS * 60
        days = [d for d in range(7) if spans[d] or (early and any(b > 1440 for _, b in spans[(d - 1) % 7]))]
    else:
        shut = (venue or {}).get("closed_days") or ()
        days = [d for d in range(7) if d not in shut]
    return days if 0 < len(days) < 7 else None


def is_open(venue: dict | None, wall: datetime) -> bool | None:
    """Is the venue open at local wall-clock time `wall`, by its stored opening hours? None when they are not known."""
    _, full = open_spans(venue, wall.date())
    if full is None:
        return None
    m = wall.hour * 60 + wall.minute
    return any(a <= m < b for a, b in full)


def _raw_span(deal: dict) -> tuple[int, int] | None:
    """The deal's own stated window (minutes; end may pass 1440), with a missing side stood in for by half an hour
    next to the stated one; None when it states no hours."""
    st, en = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    if st is None and en is None:
        return None
    if st is None:
        return max(0, en - 30), en
    if en is None:
        return st, st + 30
    return st, (en if en > st else en + 1440)


_CONFLICTS: dict = {}


def hours_conflict(deal: dict, venue: dict | None) -> bool:
    """The venue's stored opening hours leave NO time at all for this deal on any day it runs (a 10pm-1am special
    at a venue the map says closes at 10; a Tuesday deal at a venue the map says is closed on Tuesdays). One of the
    two is wrong and we cannot tell which: the hours are then treated as not known for this deal (it is hedged,
    never tier 1), rather than the deal silently never being on."""
    spec = (venue or {}).get("opening_hours")
    if not spec or not isinstance(spec, str):
        return False
    key = (spec, str(deal.get("days")), deal.get("start_time"), deal.get("end_time"))
    hit = _CONFLICTS.get(key)
    if hit is not None:
        return hit
    days = _days(deal) or list(range(7))
    raw = _raw_span(deal)
    if all(_day_spans(spec, d) == () for d in range(7)):
        _CONFLICTS[key] = False        # mapped as closed all week ("closed", "off"): the venue is shut, not a conflict
        return False
    ok = False
    for dow in set(days):
        own = _day_spans(spec, dow)
        if own is None:
            ok = True                      # unreadable for that day: no evidence of a conflict
            break
        if raw is None:
            if own:
                ok = True
                break
            continue
        prev = _day_spans(spec, (dow - 1) % 7) or ()
        full = [(0, b - 1440) for a, b in prev if b > 1440] + list(own)
        if _intersect([raw], full):
            ok = True
            break
    if len(_CONFLICTS) > 50000:
        _CONFLICTS.clear()
    _CONFLICTS[key] = not ok
    return not ok


def _page_beats_map(deal: dict, venue: dict | None) -> bool:
    """A window the deal states in full, confirmed on the owner's own page (trust `confirmed`), at a venue whose
    stored opening hours come from the MAP (no `hours_src: "site"` mark; search attaches it from ingest's meta
    `hours:<venue_id>`): where the two disagree the page is believed and the row is hedged. A venue mapped closed
    all week is shut, whatever its page says."""
    v = venue or {}
    if v.get("hours_src") == "site" or str(deal.get("trust") or "") != "confirmed":
        return False
    spec = v.get("opening_hours")
    if not spec or not isinstance(spec, str):
        return False
    return not all(_day_spans(spec, d) == () for d in range(7))


def _menu_bounds(deal: dict, venue: dict | None) -> tuple[int | None, int | None]:
    """(not before, not after) for a deal that states no start of its own: things people eat and drink from lunch
    on (burgers, oysters, wine, a taco night) are not "on" at 8am just because the venue is open or the deal says
    "all day"; an hour-less brunch or breakfast deal is over by mid-afternoon (unless it says "all day")."""
    prof = profile(deal)
    lo = hi = None
    if not morning_ok(deal, venue):
        lo = CHAIN_MENU_FROM if (deal.get("scope") == "brand" or venue_kind(venue) == "fast_food") else DAY_MENU_FROM
    if prof["morning_only"] and not says_all_day(deal):
        hi = MORNING_ONLY_UNTIL
    return lo, hi


MORNING_FROM = 5 * 60                 # before this it is still last night (a 24-hour place at 3am), not the morning


def _clip(wins: list, lo: int | None, hi: int | None, cap: int | None) -> list[tuple[int, int]]:
    """Windows with the morning band [MORNING_FROM, lo) taken out, and nothing after `hi` / `cap`."""
    out = []
    for a, b in wins:
        for lim in (hi, cap):
            if lim is not None:
                b = min(b, lim)
        parts = [(a, b)]
        if lo is not None and lo > MORNING_FROM:
            parts = [(a, min(b, MORNING_FROM)), (max(a, lo), b)]
        out += [(x, y) for x, y in parts if y - x >= 15]
    return out


def _windows(deal: dict, venue: dict | None, day: date) -> tuple[list[tuple[int, int]], str]:
    """Windows on local date `day` as (start_min, end_min) with end possibly > 1440 (runs past midnight), and how we
    know. A deal is on only inside (its own window) ∩ (the venue's opening hours):
      'stated'        the deal gives both hours: cut down to the venue's opening hours when those are known (a
                      3-7pm happy hour at a place that opens at 5 runs 5-7; nothing on a closed day)
      'until'         the deal gives only an end ("until 6pm") and the venue's hours are not known: the start is a
                      guess from the venue type and is never worded as a start
      'open_end'      the deal gives only a start ("from 9pm"): the end is NOT known. The window is a guess (three
                      hours; five for a start from 7pm on; never past the venue's close) and is worded as one
      'opening'       no hours on the deal and that means all day (all_day): it runs while the venue is open
      'allday'        the same, at a venue whose opening hours we do not know: the prior for its type
                      (PRIOR_HOURS), hedged ("likely on now, all day; opening hours not listed")
      'assumed_open'  hours not listed; the venue's opening hours cut down to the deal's daypart ranges
      'assumed'       hours not listed and no opening hours: the prior cut down to the deal's daypart ranges.
    Windows without a stated start are also held to _menu_bounds, and one that belongs to a named day ("Monday all
    day") ends at midnight unless the deal also runs the next day. Stored hours that leave the deal no time on any
    of its days (hours_conflict) are treated as not known."""
    st, en = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    v = venue or {}
    own, full = open_spans(v, day)
    if own is not None and hours_conflict(deal, v):
        own = full = None
    known = own is not None
    dow = day.weekday()
    po, pc = prior_hours(v, dow)
    if not known and morning_ok(deal, v):
        po = min(po, PRIOR_HOURS["fast_food"][0])        # a place with a breakfast deal opens for breakfast
    if st is not None and en is not None:
        if en <= st:
            en += 1440
        if not known:
            return [(st, en)], "stated"
        cut = _intersect([(st, en)], full)
        if cut != [(st, en)] and _page_beats_map(deal, v):
            # the venue's own page states this window and we confirmed it there; the opening hours that would cut
            # it are the MAP's (not read off the venue's site): the page wins and the row is hedged while the two
            # disagree ("the listed opening hours differ"). Site-read hours cut the window as before.
            return [(st, en)], "differs"
        return cut, "stated"
    if st is not None:      # "from 9pm": the end is not known; never "until close"
        cap = st + (180 if st < 19 * 60 else 300)
        if not known:
            return [(st, min(cap, max(pc, st + 120)))], "open_end"
        for a, b in full:
            if a <= st < b:
                return [(st, min(b, cap))], "open_end"
            if st < a < cap and b - a >= 15:
                return [(a, min(b, cap))], "open_end"
        return [], "open_end"
    days = _days(deal)
    cap = None if (not days or (dow + 1) % 7 in days) else 1440
    lo, hi = _menu_bounds(deal, v)
    if en is not None:      # "until 6pm": from opening when known (an afternoon end did not run all day: 5 h at most)
        floor = 0 if en <= 12 * 60 else en - 300
        if known:
            cands = [a for a, b in own if a < en]
            if not cands:
                return [], "stated"
            s0 = max(min(cands), floor)
            if lo is not None and s0 < lo < en - 30:
                s0 = lo
            return _intersect([(s0, en)], full), "stated"
        # the start is a guess: the deal's own dayparts ("lunch until 3pm" starts at lunch), else the venue type's
        # usual opening, else three hours before the end. Never worded as a start, and hedged while it is on
        cands = [DAYPART_WINDOWS[d][0] for d in _dayparts(deal) if d in DAYPART_WINDOWS and DAYPART_WINDOWS[d][0] < en - 30]
        s0 = max(min(cands), floor) if cands else max(po, floor) if po < en - 30 else max(0, en - 180)
        if lo is not None and s0 < lo < en - 30:
            s0 = lo
        return [(s0, en)], "until"
    if all_day(deal):
        return _clip(own if known else [(po, pc)], lo, hi, cap), ("opening" if known else "allday")
    dps = _merge([DAYPART_WINDOWS[d] for d in _dayparts(deal) if d in DAYPART_WINDOWS]
                 + ([DAYPART_WINDOWS["breakfast"]] if breakfast_chain_meal(deal, v) else []))
    base = own if known else [(po, pc)]
    wins = _intersect(base, dps) if dps else list(base)
    if not wins:
        # the daypart tags and the venue's hours (or type) disagree: the venue's stored hours stand. (2026-11-21,
        # panel v1) a guess from the kind of place does not: a meal the deal's own title names keeps its meal's hours
        # (Paris Bar, a bar with no stored hours: its "weekday lunch prix fixe" read "likely on then" at 7pm)
        named = not known and [DAYPART_WINDOWS[d] for d in _title_dayparts(str(deal.get("title") or ""))
                               if d in DAYPART_WINDOWS and d in _MEAL_WORD]
        wins = _merge(named) if named else list(base)
    return _clip(wins, lo, hi, cap), ("assumed_open" if known else "assumed")


def _dayparts(deal: dict) -> list[str]:
    tags = _tags(deal)
    dps = [str(d) for d in _jlist(tags.get("daypart"))] or [str(d) for d in _jlist(deal.get("dayparts"))]
    if not deal.get("start_time") and not deal.get("end_time"):
        if (deal.get("deal_type") or "") == "happy_hour":
            return ["happy_hour"]         # an hour-less "happy hour" is a happy hour, whatever else it was tagged
        named = _title_dayparts(str(deal.get("title") or ""))
        if named:
            return named                  # "Two-course prix fixe lunch $32" with no hours is a lunch deal
    return dps


_TITLE_DP = [("breakfast", re.compile(r"\bbreakfast\b", re.I)), ("brunch", re.compile(r"\bbrunch\b", re.I)),
             ("lunch", re.compile(r"\blunch(?:es|time)?\b", re.I)), ("happy_hour", re.compile(r"\bhappy hour\b", re.I)),
             ("dinner", re.compile(r"\bdinners?\b|\bsupper\b", re.I)), ("late_night", re.compile(r"\blate[- ]?night\b", re.I))]


_DP_ORDER = ("breakfast", "lunch", "dinner", "late_night")
_DP_SPAN = re.compile(r"\b(breakfast|lunch|dinner)\s*(?:to|through|thru|until|till|-|–)\s*(lunch|dinner|late[- ]?night)\b", re.I)


@lru_cache(maxsize=20000)
def _title_dayparts_cached(title: str) -> tuple:
    got = [dp for dp, rx in _TITLE_DP if rx.search(title)]
    m = _DP_SPAN.search(title)
    if m:
        # (2026-11-20) "lunch to late night" runs through dinner: McDonald's $5 McDouble meal read "later today" at 6:30pm
        a, b = _DP_ORDER.index(m.group(1).lower()), _DP_ORDER.index(re.sub(r"[- ]", "_", m.group(2).lower()))
        got += [dp for dp in _DP_ORDER[a:b + 1] if dp not in got]
    return tuple(got)


def _title_dayparts(title: str) -> list[str]:
    return list(_title_dayparts_cached(title))


def _days_text(days: list[int]) -> str:
    if not days or len(set(days)) >= 7:
        return "daily"
    ds = sorted(set(days))
    if ds == [0, 1, 2, 3, 4]:
        return "Mon-Fri"
    if ds == [5, 6]:
        return "Sat-Sun"
    if len(ds) >= 2 and ds == list(range(ds[0], ds[-1] + 1)):
        return f"{DAY_NAMES[ds[0]]}-{DAY_NAMES[ds[-1]]}"
    if len(ds) >= 3:                      # a run that wraps the week: Sun, Mon-Thu -> "Sun-Thu"
        gaps = [i for i in range(len(ds)) if (ds[i] - ds[i - 1]) % 7 != 1]
        if len(gaps) == 1:
            return f"{DAY_NAMES[ds[gaps[0]]]}-{DAY_NAMES[ds[gaps[0] - 1]]}"
    return ", ".join(DAY_NAMES[d] for d in ds)


def schedule_text(deal: dict, venue: dict | None = None) -> str | None:
    """The deal's standing schedule in a few words: "Mon-Fri 4-7pm", "daily until 7pm", "Thu from 6pm", "Tue all day".
    None when the row states neither hours nor days. What the source left out is said, never filled in: "4-7pm, days
    not listed" (basis days_unstated), "Tue, hours not listed" (no hours, and not an all-day deal: see all_day). A
    schedule the deal states only in its own words counts (with_text_schedule). A deal stored as running every day
    at a `venue` whose hours show a closed day runs on its open days ("Wed-Mon 2-5:30pm", not "daily")."""
    deal = open_days_only(deal, venue)
    views = window_views(deal)
    if views[0] is not deal:              # its typed windows; several: "Mon-Fri 4-7pm; Sat-Sun noon-7pm"
        parts = [schedule_text(v, venue) for v in views]
        return "; ".join(dict.fromkeys(p for p in parts if p)) or None
    if "_text_sched" not in deal:
        deal = with_text_schedule(deal)
    days = _days(deal)
    if not days and venue and (deal.get("start_time") or deal.get("end_time")) and not days_unstated(deal) and \
            not hours_conflict(deal, venue):
        days = open_weekdays(venue, deal.get("start_time")) or []
    st, en = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    nodays = days_unstated(deal)
    if st is None and en is None:
        if not (days and len(set(days)) < 7):
            return None
        return f"{_days_text(days)} all day" if all_day(deal) else f"{_days_text(days)}, hours not listed"
    hours = span_text(st, en) if st is not None and en is not None else f"from {clock(st)}" if st is not None else \
        f"until {clock(en)}"
    if nodays:
        return f"{hours}, days not listed"
    return f"{_days_text(days)} {hours}"


def _day_word(day: date, today: date) -> str:
    """today / tomorrow / yesterday / Thu (within a week ahead) / Nov 19."""
    delta = (day - today).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    return DAY_NAMES[day.weekday()] if 1 < delta < 7 else f"{day.strftime('%b')} {day.day}"


SMALL_HOURS = 5                       # before 5am the asker is still in last night: "tonight", "later today", weekday names


def _day_label(day: date, at: datetime, reader: date | None = None, smin: int | None = None) -> str:
    """The day a window starts on, in words, relative to the moment the ask is ABOUT (`at`, a naive local datetime),
    never to the server's clock. `reader`: the date on the reader's own clock when the ask is about another moment.
      - the reader is on another date than the ask is about: weekday names only ("Wed 2-4am", "Tue 10pm-2am");
        "today" and "tomorrow" would be read against the wrong day (round 5: at Wed 01:20 "today" meant Tuesday and
        a 2am start 40 minutes away read "tomorrow 2-4am");
      - otherwise today / tomorrow, except in the small hours (before SMALL_HOURS), which are the tail of the
        evening before: a window that began yesterday evening or begins before dawn is "tonight", one after dawn
        is "later today", and the next calendar day is named ("Thu"), never "tomorrow"."""
    base = at.date()
    delta = (day - base).days
    if reader is not None and reader != base:
        # a weekday name is unambiguous only within a week of the reader's own day
        return DAY_NAMES[day.weekday()] if -1 <= (day - reader).days < 7 else f"{day.strftime('%b')} {day.day}"
    name = DAY_NAMES[day.weekday()] if -1 <= delta < 7 else f"{day.strftime('%b')} {day.day}"
    small = at.hour < SMALL_HOURS
    if delta == 0:
        if small:
            return "tonight" if smin is not None and smin < SMALL_HOURS * 60 else "later today"
        return "today"
    if delta == -1:
        return "tonight" if small else "yesterday"
    if delta == 1:
        return name if small else "tomorrow"
    return name


def _hours_words(deal: dict, smin: int, emin: int, span: str, basis: str, opens: bool = False) -> str:
    """The window in words, never inventing an end we guessed and never hiding a start we know: "4-7pm", "until
    10:30am", "from 9pm", "all day"; and, where the venue's stored opening hours are what starts the window
    (`opens`): "from 5pm (when it opens)" for an all-day deal, "from 4pm (when it opens) until 6pm" for a deal that
    states only its end (round 5: "today all day" at a bar that opens at 5pm, "today until 6pm" at one that opens
    at 4)."""
    if span == "all day" or basis == "allday":
        return "all day"
    if basis == "opening":
        return f"from {clock(smin)} (when it opens)" if opens else f"from {clock(smin)}"
    has_st, has_en = bool(deal.get("start_time")), bool(deal.get("end_time"))
    if basis in ("stated", "open_end", "until"):
        if has_st and has_en:
            return span
        if has_en:
            return f"from {clock(smin)} (when it opens) until {clock(emin)}" if opens and basis == "stated" else f"until {clock(emin)}"
        return f"from {clock(smin)}"
    return span


_MEAL_WORD = {"breakfast": "breakfast", "brunch": "brunch", "lunch": "lunch", "dinner": "dinner", "late_night": "late-night"}


def unlisted_hours(deal: dict) -> str:
    """How an hour-less window is said: "hours not listed", or, for a deal whose own title names its meals (the rule
    that already cuts its window, _title_dayparts: McDonald's "$4 breakfast meal"), "breakfast hours" (2026-11-20,
    live: the $4 breakfast meal read "every day, hours not listed"; "times not listed" made the sentence too long to
    keep its walk distance)."""
    dp = [d for d in _title_dayparts(str(deal.get("title") or "")) if d in _MEAL_WORD] or \
        [d for d in _jlist(_tags(deal).get("meal_period")) if d in _MEAL_WORD]     # (chain-fixes2) a stored meal period
    if not dp or len(dp) > 2:
        return "hours not listed"
    return " and ".join(_MEAL_WORD[d] for d in dp) + " hours"     # (the "likely" hedge says the times are ours)


def run_days(deal: dict, days: list[int] | None, day: str) -> str:
    """(plain wording) The days a deal with no stated hours runs, in words: "Mon", "Mon-Fri", "every day"; for one dated to a
    few days, the day it is about (`day`: "today", "Thu")."""
    vf, vt = _date(deal.get("valid_from")), _date(deal.get("valid_to"))
    if vf and vt and (vt - vf).days < 7:
        return day
    return _days_text(days) if days and len(set(days)) < 7 else "every day"


def _describe(deal: dict, s: datetime, e: datetime, basis: str, wall: datetime, days: list[int], opens: bool = False) -> dict:
    """Status, minutes, fit and words for the window (s, e) as seen from the wall clock `wall`, the moment the ask
    is about. One wording for every day: "<day> <hours>" ("today 4-7pm", "tomorrow from 5pm (when it opens)", "Thu
    until 6pm"); the day word is relative to `wall` (_day_label)."""
    today = wall.date()
    smin, emin = s.hour * 60 + s.minute, e.hour * 60 + e.minute
    allday = (e - s) >= timedelta(hours=23, minutes=59)
    span = "all day" if allday else span_text(smin, emin)
    on_days = f" ({_days_text(days)})" if days and len(set(days)) < 7 else ""
    assumed = basis in ("assumed", "assumed_open")
    hours = _hours_words(deal, smin, emin, span, basis, opens)
    plain = _plain.on()
    if e <= wall:       # only when worded against a later clock than the one the window was picked for
        return {"status": "other_day", "minutes": None, "fit": FIT["other_day"], "basis": basis,
                "text": f"ended {_day_word(s.date(), today)} at {clock(emin)}"}
    if s <= wall:
        left = int((e - wall).total_seconds() // 60)
        if assumed:
            return {"status": "on_now", "minutes": None, "fit": FIT_ASSUMED_ON, "basis": basis,
                    "text": f"{run_days(deal, days, 'today')}, {unlisted_hours(deal)}" if plain else
                    f"likely on now, {unlisted_hours(deal)}"}
        if basis == "open_end":     # "from 9pm" with no end: on, as far as we know; the end is never invented
            return {"status": "on_now", "minutes": None, "fit": FIT_ASSUMED_ON, "basis": basis,
                    "text": f"started at {clock(smin)}, end not listed" if plain else
                    f"likely on now, from {clock(smin)}, end not listed"}
        if basis == "allday":       # all day, at a venue whose opening hours we do not have: not asserted
            return {"status": "on_now", "minutes": None, "fit": FIT_ASSUMED_ON, "basis": basis,
                    "text": f"{run_days(deal, days, 'today')}, all day" if plain else
                    f"likely on now, all day{on_days}; opening hours not listed"}
        if basis == "until":        # only an end is stated and the venue's hours are not known: the start is a guess
            return {"status": "on_now", "minutes": left, "fit": FIT_ASSUMED_ON, "basis": basis,
                    "text": f"until {clock(emin)}, start not listed" if plain else
                    f"likely on now, until {clock(emin)}; opening hours not listed"}
        if allday:
            return {"status": "on_now", "minutes": left, "fit": 1.0, "basis": basis, "text": f"on now, all day{on_days}"}
        fit = FIT["on_now"]
        if left <= 5:
            fit = 0.15
        elif left <= ENDING_MIN:
            fit = 0.45
        end_word = f"until {clock(emin)}"
        text = f"ends in {left} min" if left <= 45 else f"on now {end_word}"
        return {"status": "on_now", "minutes": left, "fit": fit, "basis": basis, "text": text}
    wait = int((s - wall).total_seconds() // 60)
    # "tonight at 1am" belongs to today; a window that merely begins at midnight because the venue never closes does not
    late_tonight = s.date() == today + timedelta(days=1) and s.hour < 4 and wall.hour >= 12 and bool(deal.get("start_time"))
    same_day = s.date() == today or late_tonight
    dw = "tonight" if late_tonight else _day_label(s.date(), wall, None, smin)
    if dw == "later today" and hours == "all day":
        dw = "later today,"
    if assumed:
        # hours are not listed and now is outside the deal's usual daypart: say so, and do not promise a start time
        if plain:
            dw = run_days(deal, days, dw.rstrip(","))
        if same_day:
            return {"status": "later_today", "minutes": None, "fit": FIT_ASSUMED_LATER, "basis": basis,
                    "text": f"{dw}, {unlisted_hours(deal)}" if plain else f"later today, {unlisted_hours(deal)}"}
        return {"status": "other_day", "minutes": None, "fit": round(FIT["other_day"] * 0.9, 3), "basis": basis,
                "text": f"{dw}, {unlisted_hours(deal)}"}
    if same_day:
        if basis in ("allday", "until"):            # when the venue opens is not known: no start is promised
            return {"status": "later_today", "minutes": None, "fit": FIT["later_today"], "basis": basis,
                    "text": f"{dw} {hours}"}
        if basis == "opening":                      # all day, once the venue is open (and the kitchen serves it)
            st = "starts_soon" if wait <= SOON_MIN else "later_today"
            fit = FIT[st] if wait <= 180 else max(0.4, 0.6 - 0.2 * (wait - 180) / 300)
            return {"status": st, "minutes": wait, "fit": round(fit, 3), "basis": basis,
                    "text": f"{dw} {hours}"}
        if wait <= SOON_MIN:
            st = "starts_soon"
            text = f"starts at {clock(smin)}" + (" (when it opens)" if opens else "") + \
                (f", until {clock(emin)}" if deal.get("end_time") and span != "all day" else "")
        else:
            st = "later_today"
            text = f"{dw} {hours}"
        fit = FIT[st]
        if st == "later_today" and wait > 180:      # 0.6 up to 3 hours out, easing to 0.4 at 8 hours or more
            fit = max(0.4, 0.6 - 0.2 * (wait - 180) / 300)
        return {"status": st, "minutes": wait, "fit": round(fit, 3), "basis": basis, "text": text}
    return {"status": "other_day", "minutes": wait, "fit": FIT["other_day"], "basis": basis, "text": f"{dw} {hours}"}


_TS_JOIN = re.compile(r"^[\s,]*(?:and|&|\+|plus|then|again|also|or)[\s,]*(?:(?:again|then|also|from|at)[\s,]*)*$", re.I)


@lru_cache(maxsize=20000)
def _second_hours(text: str, st: int, en: int) -> tuple:
    """((start, end or None), ...): the hours the words add to the row's own for the same days: "Mon-Fri 3-6pm and 9pm
    until close", "3-5pm & 9-11pm". Only what follows the row's hours with nothing but a joining word between."""
    if _TS_NOT.search(text):
        return ()
    ms = sorted([(m.start(), m.end(), m[0]) for rx in (_TS_RANGE, _TS_OPEN) for m in rx.finditer(text)])
    out = []
    for (_a, b, own), (c, _d, more) in zip(ms, ms[1:]):
        if (st, en) in text_schedule(own)[1] and _TS_JOIN.match(text[b:c]):
            out += [x for x in text_schedule(more)[1] if x[0] >= en]
    return tuple(out[:1])                # (a second set of days with its own late hours is another row's)


def _again(deal: dict) -> list[dict]:
    """(2026-12-22) The row's further windows of the same day that its own words state and its one stored window lacks."""
    st, en = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    if st is None or en is None or en <= st:
        return []
    more = _second_hours(f"{deal.get('title') or ''}. {deal.get('summary') or ''}", st, en)
    return [{**{k: v for k, v in deal.items() if k not in ("windows", "_text_sched")},
             "start_time": _hhmm(a), "end_time": None if b is None else _hhmm(b)} for a, b in more]


def window_views(deal: dict) -> list[dict]:
    """The deal once per typed time window (atlas/windows.py; search attaches a deal's stored windows as
    deal["windows"] while they still match its row): a copy whose days, start_time and end_time are that window's.
    This is the read path of every "when" decision; the deal itself (its packed fields, completed from its words by
    with_text_schedule) only when it carries no windows: a graph without the table, or a row changed since its
    windows were written."""
    ws = deal.get("windows")
    again = _again(deal)
    if not ws:
        return [deal, *again]
    out = []
    for w in ws:
        days = list(_jlist(w.get("days"))) or None
        if days is None and w.get("days_basis") == "daily" and "days_unstated" in _basis(deal):
            days = list(range(7))         # a window the words state for every day, on a row whose own days are unstated
        v = {**deal, "days": days, "start_time": w.get("start_time"), "end_time": w.get("end_time")}
        if days is None and w.get("days_basis") == "unstated" and _days(deal):
            # (2026-12-22) the page read found no days, the row stores some: never "every day" ("days not listed", or
            # what its own words say: with_text_schedule)
            tags = _tags(deal)
            v["tags"] = {**tags, "basis": [*_jlist(tags.get("basis")), "days_unstated"]}
        v.pop("windows", None)
        v.pop("_text_sched", None)        # completed again per window (with_text_schedule)
        if not (w.get("start_time") or w.get("end_time")) and str(w.get("source_text")).startswith("page_set") and \
                (timed := [x for x in ws if x.get("start_time") or x.get("end_time")]):
            # (2026-12-23) "Mon-Fri 3-6pm, Sun all day": the hours our title states are the other window's, never Sunday's
            if w.get("days_basis") == "unstated" or w.get("days") in [x.get("days") for x in timed]:
                continue                  # no days, or days with hours of their own: the timed window is said
            v["_text_sched"], v["_all_day"] = (), w.get("hours_basis") == "all_day" or _all_day_then(v)
        out.append(v)
    starts = {_hm(v.get("start_time")) for v in out}
    return out + [v for v in again if _hm(v["start_time"]) not in starts]


def open_at(deal: dict, venue: dict | None, wall: datetime):
    """THE "is it on at this day and time" decision, over the deal's typed windows (window_views): (start, end, basis,
    view) of the window that counts at local wall-clock `wall` (the one it is inside, else the next to start within
    eight days, across all windows), `view` being the deal as that window; None when no window recurs. time_status,
    daypart_match and schedule_text read windows only through window_views; the per-window rules are _next_window."""
    best = None
    for v in window_views(deal):
        if "_text_sched" not in v:
            v = with_text_schedule(v)
        b = _next_window(v, venue, wall)
        if b is not None and (best is None or b[0] < best[0]):
            best = (*b, v)
    return best


def _next_window(deal: dict, venue: dict | None, wall: datetime):
    """(start, end, basis) of the window that counts at `wall`: the one it is inside, else the next to start within
    eight days; None when there is none (expired, or never recurs)."""
    days = _days(deal)
    vf, vt = _date(deal.get("valid_from")), _date(deal.get("valid_to"))
    today = wall.date()
    if vt and today > vt and not (today - vt == timedelta(days=1) and wall.hour < 5):
        return None
    best = None
    for off in range(-1, 9):
        day = today + timedelta(days=off)
        if (days and day.weekday() not in days) or (vf and day < vf) or (vt and day > vt):
            continue
        wins, basis = _windows(deal, venue, day)
        base = datetime(day.year, day.month, day.day)
        for a, b in wins:
            s, e = base + timedelta(minutes=a), base + timedelta(minutes=b)
            if e <= wall:
                continue
            if best is None or s < best[0]:
                best = (s, e, basis)
        if best:
            break       # days are visited in order, so the first day with an unfinished window has the next one
    return best


CHECK = "check before you go"


_EXCEPT_HOLIDAYS = re.compile(r"\b(?:except(?:ing)?|excluding|excludes?|excl\.?|not|no|does not apply)\b[^.;]{0,40}?\bholidays?\b",
                              re.I)
# (THATDAY: the asked holiday as the words name it; OTHERDAY: another one.) A day is left out only where a leaving-out
# word reaches it through a plain list of days; anything less clear is unsure, and the warning stays
_LEAVES = r"(?<!not )(?<!never )(?:except(?:ing|s|ed)?|exclud(?:es?|ing|ed)|excl\.?|closed|unavailable|no happy hours?|" \
    r"(?:not|n't)(?: be)? (?:available|valid|offered|served|honou?red|applicable|apply|on))"
_DAY_LIST = r"(?:[\s,:&/()]|(?<=\bp)\.|(?<=\bst)\.|\.{3}|\b(?:on|for|the|or|and|following|listed|select|certain|major|other|all|p|st|such as|like|includ\w+|" \
    r"holidays?|OTHERDAY|easter|halloween|mlk|valentines?|day|eve|\w+'s)\b)*"
_LEFT_OUT = re.compile(rf"\b{_LEAVES}(?:[^.;$%]{{0,80}}?\bholidays?\b)?{_DAY_LIST}\bTHATDAY\b"
                       r"(?=\s*(?:$|[.;,()/&]|(?:and|or|with|through|at)\b))|"
                       r"\bTHATDAY\W{0,3}(?:is |are |we are |we're )?(?:closed|excluded)\b(?=\s*(?:$|[.;,)!]))", re.I)
_LEAVING_WORD = re.compile(r"\b(?:not|no|never|except\w*|exclud\w*|excl|closed|unavailable|blackout)\b|n't\b", re.I)


def holiday_said(words: str, day: date) -> bool | None:
    """What a page's own words say of the holiday `day`: True it runs ("half price on New Year's Eve"), False it does not
    ("not available on Easter or New Year's Eve", "closed New Year's Day"), None they do not name it or are not clear."""
    from .ontology import NAMED_DAYS, fold, named_day
    said = NAMED_DAYS.sub(lambda m: "THATDAY" if (named_day(m[0], day) or (None,))[0] == day else "OTHERDAY",
                          fold(words).replace("\u2019", "'"))
    if "THATDAY" not in said:
        return None
    return False if _LEFT_OUT.search(said) else None if _LEAVING_WORD.search(said) else True


def runs_on_holiday(deal: dict, day: date) -> bool | None:
    """holiday_said of a deal: left out by its title or summary, else named by either. A title that names the day against
    a summary that seems to leave it out is unsure."""
    title = holiday_said(str(deal.get("title") or ""), day)
    both = holiday_said(_said(deal), day)
    return (None if title else False) if both is False else title or both


def _said(deal: dict) -> str:
    return f"{deal.get('title') or ''}. {deal.get('summary') or ''}"


def holiday_doubt(deal: dict, day: date) -> str | None:
    """The holiday (ontology.json calendar: US federal holidays and the eves restaurants keep) that puts this deal in
    doubt on `day`: any deal, local or a chain's, not made for the day (2026-12-25). None outside the US."""
    from .ontology import holiday_on
    name = holiday_on(day)
    if not name:
        return None
    country = [str(c).lower() for c in _jlist(_tags(deal).get("country"))]
    if country and "us" not in country:
        return None
    said = runs_on_holiday(deal, day)
    vf, vt = _date(deal.get("valid_from")), _date(deal.get("valid_to"))
    # (2026-12-21, atlas/one_day.py) a date taken from the page's list of coming days is no sign of either: the list
    # prints its Friday fish fry under December 25 too, and the place may be shut
    listed = "listed_date" in _basis(deal)
    if said or (said is None and vf and vt and (vt - vf).days <= 7 and not listed):
        return None      # made for the day ("half price on Thanksgiving dinner") or dated for this week: it runs
    return name


def open_days_only(deal: dict, venue: dict | None) -> dict:
    """(2026-12-15, precision read: Dziupla "Happy hour Mon-Fri 4-7pm" and Firehouse PB "50% off downstairs, Mon-Fri" at
    places whose hours say closed Monday and Tuesday) The deal with its stated weekdays cut to the days the venue opens
    by its stored hours (open_weekdays; its typed windows too). A deal is never on, and never said to run, on a day
    the venue's hours say it is closed: "Wed-Fri 4-7pm", and on a Monday it is another day's deal, not "likely on now".
    A deal whose every stated day is a closed day stays as it is (one of the two is wrong: hedged, hours_conflict, as
    decided for Fogo de Chao and Bodega 88). Unchanged when the hours are unknown or open every day,
    or the deal states no days (open_weekdays already reads an every-day deal that way). Pure."""
    if not venue or not (venue.get("opening_hours") or venue.get("closed_days")):
        return deal
    # the days as every reader sees them: a row's packed fields completed from its own words (with_text_schedule), so
    # the typed windows and the packed fields are cut alike (test_windows' parity property)
    src = deal if deal.get("windows") else with_text_schedule(deal)

    def cut(days, start):
        ds = list(_jlist(days)) if days not in (None, "") else []
        if not ds or len(set(ds)) >= 7:
            # no days, or every day: the every-day rule decides (schedule_text, open_weekdays), the same whether the
            # week came from the row, its words or a typed window (window_views fills range(7) for a "daily" window)
            return days, False
        op = open_weekdays(venue, start)
        if not op:
            return days, False
        kept = [d for d in ds if d in op]
        if not kept:
            return days, False    # every stated day closed: one of the two is wrong, hedged as before (hours_conflict)
        return kept, kept != ds
    days, changed = cut(src.get("days"), src.get("start_time"))
    ws = deal.get("windows")
    new_ws = None
    if ws:
        new_ws = []
        for w in ws:
            wd, ch = cut(w.get("days"), w.get("start_time"))
            changed = changed or ch
            new_ws.append({**w, "days": wd} if ch else w)
    if not changed:
        return deal
    out = {**src, "days": days, "_closed_cut": True}
    if new_ws is not None:
        out["windows"] = new_ws
    return out


def title_open_days(title: str | None, deal: dict, venue: dict | None) -> str | None:
    """The title with a day range it states cut to the venue's open days (open_days_only): "Happy hour Mon-Fri 4-7pm"
    at a place closed Monday and Tuesday reads "Happy hour Wed-Fri 4-7pm". Only a range that names exactly the row's
    stated days is rewritten; any other title is left as it is. Pure."""
    t = str(title or "")
    cut = open_days_only(deal, venue)
    if cut is deal or not t:
        return title
    before = sorted(set(_jlist(deal.get("days")) or []))
    after = list(_jlist(cut.get("days")) or [])
    if not before or not after:
        return title
    for m in _TS_DAYS.finditer(t):
        got = _text_days(m.group(0))
        if got and sorted(set(got)) == before:
            return t[:m.start()] + _days_text(after) + t[m.end():]
    return title


def _text_days(words: str) -> list[int]:
    m = _TS_DAYS.match(words)
    if not m:
        return []
    a = _W_DAY.get(m.group(1).lower()[:3])
    b = _W_DAY.get(m.group(2).lower()[:3]) if m.group(2) else None
    if a is None:
        return []
    if b is None:
        return [a]
    return [(a + i) % 7 for i in range(((b - a) % 7) + 1)]


def time_status(deal: dict, venue: dict | None, now: datetime, ref: datetime | None = None) -> dict | None:
    """Where the deal's window stands at local time `now`, the moment the ask is ABOUT (a datetime in the venue's
    zone; only its wall clock is used). Returns {"status": on_now|starts_soon|later_today|other_day|unconfirmed,
    "minutes": to the end when on now, to the start otherwise (None when not known), "text", "fit" (0..1), "basis":
    stated|open_end|opening|allday|assumed_open|assumed, "certainty": stated|likely|unconfirmed}, or None when the
    deal is over for good (valid_to passed) or never recurs.

    certainty:
      stated       the days and the hours are the deal's own (or it is an all-day deal on a stated day);
      likely       the day is right but the hours are not listed, or only a start is ("from 9pm"): "likely on now,
                   hours not listed", "likely on now, from 9pm, end not listed". Never "until close";
      unconfirmed  the source names no days (ingest's basis days_unstated, and the deal's own words name none
                   either): the status is "unconfirmed", never on_now / starts_soon / later_today, and the text is
                   the hours with the hedge: "4-7pm, days not listed; check before you go". "window" says where
                   the hours stand on the clock: now | later | other.

    ref: the clock the reader is on, when it is not `now` (an ask about Thursday 5pm made on Monday). Status and fit
    are still judged at `now`; the result gains "shown": {status, minutes, text} for the reader: a deal that is on
    at the asked moment has status "on_then" and text "on then, Thu 4-7pm" (never "on now", which it is not for the
    reader); the others keep their status with the day named ("Thu 9pm-midnight").

    A schedule the row lacks but the deal's own title or summary states is used (with_text_schedule). A deal with
    several typed windows is judged on the one that counts at `now` (open_at), and worded as that window."""
    wall = now.replace(tzinfo=None)
    deal = open_days_only(deal, venue)
    best = open_at(deal, venue, wall)
    if best is None:
        return None
    s, e, basis, deal = best
    days = _days(deal)
    # 'differs': a window confirmed on the venue's own page that the MAP's opening hours would cut (_windows). It is
    # worded as the page states it; while the map says the venue is shut it is hedged, not asserted
    differs = basis == "differs"
    if differs:
        basis = "stated"
    if basis == "until" and s <= wall < e and str(deal.get("trust") or "") == "confirmed" and \
            (e - wall) <= timedelta(minutes=UNTIL_SURE_MIN) and e.hour * 60 + e.minute >= 15 * 60:
        # only the end is stated ("happy hour until 7pm"), on the venue's own page, and the ask is within the last
        # stretch before it: the known side of the window makes it on (round 5: Bua, 208 m away, sat at row 28
        # as "likely on"). Earlier than that the start is still a guess and the row stays hedged
        basis = "stated"
    own, _ = open_spans(venue, s.date())
    full_conflict = hours_conflict(deal, venue)
    smin, emin = s.hour * 60 + s.minute, e.hour * 60 + e.minute
    # the window starts when the venue opens (its stored hours), not at a time the deal states: said in the words
    opens = bool(own) and not full_conflict and not deal.get("start_time") and smin > 0 and any(a == smin for a, _b in own) \
        and (e - s) < timedelta(hours=23, minutes=59)
    out = _describe(deal, s, e, basis, wall, days, opens)
    nodays = days_unstated(deal)
    assumed = basis in ("assumed", "assumed_open")
    conflict = full_conflict
    if differs and out["status"] in ("on_now", "starts_soon") and is_open(venue, max(wall, s)) is False:
        conflict = True
    # hours_known: False = the venue's opening hours are not stored (or contradict the deal); True = the window was
    # cut to them
    out["hours_known"] = own is not None and not conflict
    out["certainty"] = "unconfirmed" if nodays else "likely" if assumed or conflict or basis in ("open_end", "allday", "until") \
        else "stated"
    if conflict and out["status"] == "on_now" and basis == "stated":
        # the venue's stored opening hours leave this deal no time (at all, or right now): one of the two is wrong
        out["text"] = _plain.pick("", "likely on now, ") + \
            f"{_hours_words(deal, smin, emin, span_text(smin, emin), basis)}; the listed opening hours differ"
        out["fit"], out["minutes"] = min(out["fit"], FIT_ASSUMED_ON), None
    elif conflict and differs and out["status"] == "starts_soon":
        out["text"] += "; the listed opening hours differ"
    # (2026-12-25) on a holiday or holiday eve (ontology.json calendar) every deal not made for the day may not run: each
    # carries the same warning (search._shape words it) and keeps its place. Only one whose words leave holidays out is
    # hedged like a deal whose days are not listed
    hol = holiday_doubt(deal, s.date()) if out["status"] in ("on_now", "starts_soon", "later_today") else None
    if hol:
        if runs_on_holiday(deal, s.date()) is False:
            return None                      # its own words say it does not run that day, or that the place is closed
        out["holiday"] = hol
    if nodays or (hol and _EXCEPT_HOLIDAYS.search(_said(deal))):    # nothing is "on now" or "today"
        st = out["status"]
        smin, emin = s.hour * 60 + s.minute, e.hour * 60 + e.minute
        span = "all day" if (e - s) >= timedelta(hours=23, minutes=59) else span_text(smin, emin)
        hours = None if assumed else "all day" if basis == "opening" else _hours_words(deal, smin, emin, span, basis)
        plain = _plain.on()
        text = f"{hours}, days not listed" if hours else "days and hours not listed"
        if hol and not nodays:
            text = (f"{hours}; may not run on {hol}" if hours else
                    f"{run_days(deal, days, 'today')}, {unlisted_hours(deal)}; may not run on {hol}") if plain else \
                f"{hours or 'hours not listed'}, {hol}: may not run on the holiday"
            out["certainty"] = "unconfirmed"
        text += "" if plain else f"; {CHECK}"
        window = "now" if st in ("on_now", "starts_soon") else "later" if st == "later_today" else "other"
        fit = {"now": FIT_UNCONFIRMED, "later": FIT_UNCONFIRMED * 0.6, "other": FIT_UNCONFIRMED * 0.4}[window]
        if assumed:
            fit *= 0.8
        # (review of #79) `_standing`: where the window stood before the hedge (search._shape reads it for a listed
        # window on a holiday and drops it; never served)
        out = {**out, "status": "unconfirmed", "minutes": None, "text": text, "fit": round(fit, 3), "window": window,
               **({} if nodays else {"_standing": st})}
        if ref is not None:
            out["shown"] = {"status": "unconfirmed", "minutes": None, "text": text}
        return out
    if ref is not None:
        rwall = ref.astimezone(now.tzinfo).replace(tzinfo=None) if ref.tzinfo and now.tzinfo else ref.replace(tzinfo=None)
        if abs((rwall - wall).total_seconds()) >= 60:
            span = "all day" if (e - s) >= timedelta(hours=23, minutes=59) else span_text(smin, emin)
            st = out["status"]
            plain = _plain.on()
            hours = unlisted_hours(deal) if assumed else "all day" if basis == "allday" or (basis == "opening" and st == "on_now") else \
                _hours_words(deal, smin, emin, span, basis, opens and st != "on_now")
            if basis == "open_end":
                hours += ", end not listed"
            elif basis in ("allday", "until"):
                hours += (", start not listed" if basis == "until" else "") if plain else "; opening hours not listed"
            elif conflict and basis == "stated":
                hours += "; the listed opening hours differ"
            # the day the window STARTED (a Friday-night deal asked about at Saturday 00:30 is Friday's), in words
            # relative to the moment the ask is ABOUT, never to the reader's clock: weekday names when the reader
            # is on another date ("today" at Wed 01:20 meant Tuesday; a 2am start read "tomorrow 2-4am")
            day = _day_label(s.date(), wall, rwall.date(), smin)
            sep = ", " if assumed or hours.startswith("hours not") else " "
            if assumed and st == "on_now" and s.date() != wall.date():
                day, sep = "", ""            # the tail of last evening with no stated hours: a day name would mislead
            elif (assumed or hours.startswith("all day")) and st == "on_now" and (len(set(days)) == 7 or not days):
                # (2026-11-18) an every-day offer with no hours (or all day), on at the asked moment: the day name alone
                # read as "Fridays only" (IHOP's Breakfast Faves Combo, "likely on then, Fri, hours not listed")
                day, sep = "every day", ", "
            if plain and assumed:
                out["shown"] = {"status": "on_then" if st == "on_now" else st, "minutes": None,
                                "text": f"{run_days(deal, days, day or _day_label(s.date(), wall, rwall.date(), smin))}, {hours}"}
            elif st == "on_now" and plain and out["certainty"] == "likely":
                if basis == "allday":
                    day, sep = run_days(deal, days, day), ", "
                out["shown"] = {"status": "on_then", "minutes": None, "text": f"{day}{sep}{hours}"}
            elif st == "on_now":
                lead = "likely on then, " if out["certainty"] == "likely" else "on then, "
                out["shown"] = {"status": "on_then", "minutes": None, "text": f"{lead}{day}{sep}{hours}"}
            else:
                out["shown"] = {"status": st, "minutes": None, "text": f"{day}{sep}{hours}"}
    return out


# ---------------------------------------------------------------- the other factors

# How far we trust a deal (every tier rests on a page we fetched: verify.trust_of).
TRUST_FACTOR = {"confirmed": 1.0, "corroborated": 0.92, "reported": 0.78}
WALK_M_PER_MIN = 80.0
WALKABLE_M = 800      # "walkable": a ten-minute walk. Tier 1 holds only deals this close
UNCONFIRMED_NEAR_M = 1600   # (2026-12-14) a days-not-listed deal whose hours are now joins the NOW tier this close
HALF_M = 400.0        # the distance at which the distance factor is 0.5 (tuned on the round-3 grids, docs/ATLAS.md)
CHAIN_HALF_M = 250.0


def trust_kind(deal: dict) -> str:
    """confirmed | corroborated | reported, from deals.trust."""
    t = str(deal.get("trust") or "reported")
    return t if t in ("confirmed", "corroborated") else "reported"


def walk_min(distance_m: float) -> int:
    return max(1, int(round(distance_m / WALK_M_PER_MIN)))


def distance_factor(distance_m: float | None, chain: bool = False) -> float:
    """How much a walk costs: 1 / (1 + (d / HALF_M)^2). Flat for the first minute or two, then steep: 100 m 0.94,
    200 m 0.80, 400 m 0.50, 800 m 0.20, 1.6 km 0.06. Inside walking range (WALKABLE_M) this factor spans 5x, more
    than `value` does among real deals, so distance decides there unless a deal is about twice as good.
    chain=True (a national chain offer, the same at every store): HALF_M is CHAIN_HALF_M: 250 m 0.5, 800 m 0.09."""
    if distance_m is None:
        return 0.5
    half = CHAIN_HALF_M if chain else HALF_M
    return round(max(0.02, 1.0 / (1.0 + (max(0.0, float(distance_m)) / half) ** 2)), 3)


def freshness_factor(deal: dict, now: datetime) -> float:
    """Age of the last check (last_confirmed, else last_checked). Venue deals: full for 7 days, 0.6 at 30, 0.4 from
    90. Brand deals move faster: full for 2 days, 0.6 at 7, 0.3 from 21."""
    stamp = deal.get("last_confirmed") or deal.get("last_checked") or deal.get("first_seen")
    try:
        t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.5
    if t.tzinfo is None:
        t = t.replace(tzinfo=now.tzinfo)
    age = max(0.0, (now - t).total_seconds() / 86400) if now.tzinfo else 0.0
    pts = [(2, 1.0), (7, 0.6), (21, 0.3)] if deal.get("scope") == "brand" else [(7, 1.0), (30, 0.6), (90, 0.4)]
    if age <= pts[0][0]:
        return 1.0
    for (d0, f0), (d1, f1) in zip(pts, pts[1:]):
        if age <= d1:
            return round(f0 + (f1 - f0) * (age - d0) / (d1 - d0), 3)
    return pts[-1][1]


def novelty_factor(seen: dict | None, now: datetime) -> float:
    """seen = {"n": times shown, "last_shown": iso}. 0.35^n right after showing (enough to move even the best deal
    off the top for a client that asks again), recovering to 1.0 over 72 hours; never below 0.15 (a great deal can
    still come back)."""
    if not seen or not seen.get("n"):
        return 1.0
    base = max(0.15, 0.35 ** int(seen["n"]))
    try:
        t = datetime.fromisoformat(str(seen.get("last_shown")).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=now.tzinfo)
        hours = max(0.0, (now - t).total_seconds() / 3600)
    except (TypeError, ValueError):
        hours = 0.0
    return round(base + (1 - base) * min(1.0, hours / 72.0), 3)


def stem(w: str) -> str:
    w = str(w).lower().strip()
    w = re.sub(r"[^a-z0-9 ]", "", w)
    for suf, rep in (("ies", "y"), ("oes", "o"), ("ches", "ch"), ("shes", "sh"), ("s", "")):
        if w.endswith(suf) and len(w) > len(suf) + 2 and not w.endswith("ss"):
            return w[: -len(suf)] + rep
    return w


# ---------------------------------------------------------------- does the deal answer the ask?

_DAYPART_TEXT = {"breakfast": r"breakfast|morning special", "brunch": r"brunch",
                 "lunch": r"lunch|midday", "happy_hour": r"happy hour|oyster hour|aperitivo",
                 "dinner": r"dinner|supper|prix[- ]fixe", "late_night": r"late[- ]?night|after dark|night ?cap"}
_BRUNCH_TEXT = re.compile(r"brunch|mimosas?|bloody mar|bellinis?|bottomless", re.I)
MIN_OVERLAP = 90          # minutes a deal's stated window must share with a daypart's range (or the whole window)
_OWN_HH = re.compile(r"\bhappy\s*hours?\b|\bhappy hr\b", re.I)


def own_happy_hour(deal: dict) -> bool:
    """(2026-11-23, Le Coq miss) The venue itself calls the offer a happy hour: its title says so, or ingest typed it
    one. Such a deal is a happy hour at whatever hour its page states ("late-night happy hour 8:30-11:30pm",
    "reverse happy hour 10pm-close"), not only inside the 2-7pm range the word means when a deal does not say."""
    return (deal.get("deal_type") or "") == "happy_hour" or bool(_OWN_HH.search(str(deal.get("title") or "")))


_T_RANGE = re.compile(r"\b(\d{1,2})(?::(\d\d))?\s*([ap])?\.?m?\.?\s*(?:-|–|—|to|until)\s*(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\b", re.I)
_T_ONE = re.compile(r"\b(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\b", re.I)


def _clock(h: str, m: str | None, ap: str) -> int:
    return (int(h) % 12 + (12 if ap.lower() == "p" else 0)) * 60 + int(m or 0)


def title_hours_disagree(deal: dict) -> bool:
    """(review of #55) The title names a time range and the row's stored start is no time the title names: "Bar-area
    happy hour 3-6pm" stored 21:00, "Friday happy hour 5-7pm" stored 23:00-01:00 (45 of the 312 rows the 2pm-to-close
    widening newly matched, all stated-tier). Such a row is not widened: its stated hours are in doubt."""
    t = str(deal.get("title") or "")
    st = _hm(deal.get("start_time"))
    ranges = list(_T_RANGE.finditer(t))
    if st is None or not ranges:
        return False
    named = {_clock(h, mm, ap) for h, mm, ap in _T_ONE.findall(t)}
    for r in ranges:
        h1, m1, a1, h2, m2, a2 = r.groups()
        if not a1:          # "4-7pm": the first time takes the second's half of the day unless that makes it later
            a1 = a2 if int(h1) % 12 <= int(h2) % 12 else ("a" if a2.lower() == "p" else "p")
        named.add(_clock(h1, m1, a1))
    return st not in named


def _class_fits(dp: str, deal: dict, venue: dict | None, stated: bool) -> bool:
    """Is this the kind of thing people mean by that daypart? Breakfast is what fits a morning (morning_ok: coffee,
    breakfast and bakery things, juice; alcohol only as a brunch drink; anything non-alcoholic at a cafe), never
    wine, oysters, a pasta night or a burger special, whatever hours the deal keeps. Brunch is food or a brunch
    drink; lunch and dinner are something to eat; late night is not a brunch deal; happy hour takes anything."""
    prof = profile(deal)
    kinds, text = prof["kinds"], prof["text"]
    if dp == "breakfast":
        return morning_ok(deal, venue)
    if dp == "brunch":
        return "food" in kinds or bool(_BRUNCH_TEXT.search(text)) or (stated and not kinds)
    if dp in ("lunch", "dinner"):
        return "food" in kinds or "food" in prof["cats"]
    if dp == "late_night":
        return not prof["morning_only"]
    if dp == "happy_hour":
        return happy_hour_kind(deal, venue, prof)
    return True


HH_VENUES = frozenset({"bar", "pub", "nightclub", "brewery", "biergarten"})
HH_BOX = (14 * 60, 21 * 60)       # an afternoon-to-evening window: "$1 oysters 4-7pm" is a happy hour in all but name
_HH_WORDS = re.compile(r"\bdrinks? specials?\b|\bbar (?:menu|bites|snacks|food)\b", re.I)


def happy_hour_kind(deal: dict, venue: dict | None, prof: dict | None = None) -> bool:
    """(2026-12-15, NYC wedge eval) Is this what a person asking for happy hour wants? A happy hour by its own name,
    anything with alcohol, any offer at a bar, pub, club or brewery, or a food offer boxed into the afternoon or
    early evening ("$1 oysters 4-7pm"). Not an all-day or lunch food price at a restaurant whose hours merely overlap
    2-7pm: Gino's $12.50 pizza (11:30am-10:30pm), Lenny's hero BOGO (11am-9pm), Lileo's 20% off the menu (1-6pm)
    and three Sunday or Thursday pizza specials filled 9 of 120 first-ten slots of happy-hour asks, judged no answer
    by both blind readers. Pure."""
    prof = prof or profile(deal)
    if own_happy_hour(deal) or _ALCOHOL.search(prof["text"]) or _HH_WORDS.search(prof["text"]):
        return True
    if str((venue or {}).get("amenity") or "").lower() in HH_VENUES:
        return True
    a, b = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    if a is None or b is None:
        return False
    b = b if b > a else b + 1440
    return HH_BOX[0] <= a and b <= HH_BOX[1]


def daypart_match(deal: dict, asked: list[str], day: date | None = None, venue: dict | None = None) -> bool:
    """daypart_match1 on each of the deal's typed windows (window_views): one that fits is enough."""
    return any(daypart_match1(v, asked, day, venue) for v in window_views(deal))


def daypart_match1(deal: dict, asked: list[str], day: date | None = None, venue: dict | None = None) -> bool:
    """Does the deal belong to one of the asked dayparts? It must run inside that daypart's clock range (breakfast
    5-11, brunch 9-15 on weekends, lunch 11-15, happy hour 14-19, dinner 17-22, late night 21-03) on `day` or one
    of the seven days after it:
      - hours stated: the window overlaps the range by MIN_OVERLAP minutes (or lies inside it);
      - no hours: it is tagged for the daypart or its title names it (untagged all-day food counts for lunch and
        dinner), AND the venue is open in that range (its stored hours, else the prior for its type);
    and in both cases its item class must fit (_class_fits). Tags alone never make a 3-7pm happy hour "late night"."""
    day = day or date.today()
    venue = venue if venue is not None else (deal.get("venue") or {})
    prof = profile(deal)
    days = _days(deal)
    vf, vt = _date(deal.get("valid_from")), _date(deal.get("valid_to"))
    own = set(_dayparts(deal))
    title = str(deal.get("title") or "").lower()
    stated = _hm(deal.get("start_time")) is not None or _hm(deal.get("end_time")) is not None
    for dp in asked:
        rng = DAYPART_WINDOWS.get(dp)
        if not rng or not _class_fits(dp, deal, venue, stated):
            continue
        if dp == "happy_hour" and re.search(r"\b(?:breakfast|brunch|lunch(?:es|eon)?|dinner)\b", title) and \
                not re.search(rf"\b(?:{_DAYPART_TEXT[dp]}|{_DAYPART_TEXT['late_night']})", title):
            continue        # (2026-11-19) a deal named for another meal is not a happy hour because its hours run into
            #                 2pm: "Lunch combos: pizza & soda $10.25 ... Mon-Fri 11am-4pm" answered "happy hour"
        if not stated:
            # (2026-11-21, panel v1) a meal the title names is the deal's meal: the generic words of another meal
            # ("prix fixe" reads as dinner) do not add it. Paris Bar's "$32 weekday lunch prix fixe", no hours, led a
            # 7pm dinner ask
            meals = set(_title_dayparts(title)) & set(_MEAL_WORD)
            named = dp in own or (bool(re.search(rf"\b(?:{_DAYPART_TEXT[dp]})", title)) and (not meals or dp in meals)) or \
                (dp == "breakfast" and ("brunch" in own or _breakfast_dish(deal) or breakfast_chain_meal(deal, venue))) or \
                (not own and dp in ("lunch", "dinner") and "food" in prof["cats"])
            if not named:
                continue
        lo, hi = rng
        if dp == "happy_hour" and stated and own_happy_hour(deal) and not title_hours_disagree(deal):
            # (2026-11-23, challenger round 4: Le Coq's confirmed "Late-night happy hour 8:30-11:30pm Fri & Sat" was
            # no answer to "happy hour" on a Friday at 9pm, so its Tue-Thu sibling, another day, stood for the venue
            # and the answer was blank) a happy hour by its own name runs when its page says: any stated window from
            # the afternoon on counts. Whether it is on at the asked time is time_status's call, as for every row
            hi = NIGHT_END
        for off in range(0, 8):
            d = day + timedelta(days=off)
            if (days and d.weekday() not in days) or (vf and d < vf) or (vt and d > vt):
                continue
            if dp == "brunch" and d.weekday() < 5:
                continue
            # the deal's windows that day, already cut to the venue's opening hours (or, when those are not known,
            # to the prior for its type) and to what the items allow (_menu_bounds)
            wins, _ = _windows(deal, venue, d)
            for a, b in wins:
                need = min(MIN_OVERLAP, b - a) if stated else 30
                if min(b, hi) - max(a, lo) >= need:
                    return True
    return False


def venue_is(venue: dict | None, item: str, rx) -> bool:
    """Is the venue that kind of place: the asked item's word in its name ("Riki Sushi", "City Tacos") or its map
    cuisine (cuisine=sushi; japanese counts for sushi, mexican for tacos)?"""
    v = venue or {}
    name = str(v.get("name") or "").lower()
    rx = rx.unguarded() if hasattr(rx, "unguarded") else rx      # a name: "Taco Shack" does say tacos
    if name and rx.search(name):
        return True
    # the map's cuisine list, main cuisine first: only its first two values say what KIND of place it is (a
    # pizzeria tagged "pizza;pastry;coffee_shop" is not a coffee place; a Sichuan restaurant is not a dumpling house)
    vc = [x.strip().lower().replace("_", " ") for x in re.split(r"[;,]", str(v.get("cuisine") or "")) if x.strip()][:2]
    return bool(set(vc) & set(_onto.entry("item", str(item).lower()).get("venue") or ())) or any(rx.fullmatch(x) for x in vc)


VENUE_MATCH_MAX_M = 1600      # a "venue match" is only offered inside the normal search circle, never the widened one
_KIND_OF_CLASS = {c: k for c, _, _, k in _ITEM_CLASSES}
# food classes that name no particular dish: a deal about only these (or about everything) can stand for "the food
# at this sushi place". A deal that names another dish (oysters, tacos, ribs, wings) or only drinks cannot.
_GENERIC_FOOD = {"food", "lunch", "entree", "app", "prix_fixe", "brunch", "breakfast", "salad"}
_OTHER_DISH = re.compile(r"\b(?:oysters?|tacos?|wings?|ribs?|burgers?|pizzas?|sushi|rolls?|nachos?|sliders?|fries|hot ?dogs?|"
                         r"steaks?|lobsters?|crab|mussels|pasta|ramen|dumplings?|burritos?|sandwich(?:es)?|flights?|shots?)\b", re.I)


_FOOD_WORDS = re.compile(r"\b(?:lunch(?:es)?|dinners?|brunch|food|bites?|plates?|menu|orders?|bill|check|entr[eé]es?|mains?|"
                         r"appetizers?|apps|pri[xs][- ]?fixe|pre[- ]?fixe|omakase|tasting|courses?|combos?|meals?|kitchen|everything)\b", re.I)


def venue_match_ok(deal: dict, venue: dict | None, items: list) -> bool:
    """May this deal stand in for an asked item it does not name, because the venue is that kind of place? Only a
    FOOD deal that names no other dish ("half off appetizers", "20% off your bill", "$12 lunch special" at a sushi
    place), at a venue within VENUE_MATCH_MAX_M. Never a drinks-only deal (a sake special is not a sushi deal), a
    deal about another dish (rib day at a pie shop, $1 oysters, Taco Tuesday at a burger bar)."""
    prof = profile(deal)
    if ((venue or {}).get("distance_m") or 0) > VENUE_MATCH_MAX_M:
        return False
    food = {c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "food"}
    # the deal's OWN words must be about food (a tag is not enough: a bare "Happy hour" at a sushi bar is not a sushi deal)
    if not food and "food" not in prof["kinds"] and (prof["alcohol"] or not _FOOD_WORDS.search(prof["text"])):
        return False                 # ("martini combo", "wine with your order": a drinks deal, whatever word follows)
    if food - _GENERIC_FOOD:
        return False
    drinks = {c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "drink"}
    if len(drinks) > len(food):
        return False                 # mostly a drinks list ("$29 martini combo, $7 beer, $10 wine" at a cafe)
    return not _OTHER_DISH.search(str(deal.get("title") or ""))


_ITEM_CLAUSE = re.compile(r"\s+(?:and|&|\+|plus)\s+|\s*[,;/]\s*", re.I)
_SCHED_FILLER = re.compile(r"\b(?:every|each|all|on|only|from|at|the|a|day|days|week|long|and|til|till|until|open|"
                           r"close|late|happy|hours?|valid|available|served|offered|starting|starts?)\b", re.I)


def _schedule_only(clause: str) -> bool:
    """A clause that names no thing, only when ("every day", "Mon-Fri 4-7pm", "daily til close"): it qualifies the
    whole title, it does not give another thing another day."""
    t = clause
    for rx in (_TS_RANGE, _TS_OPEN, _TS_ALLDAY, _TS_DAYS, *(r for r, _ in _TS_WORDS)):
        t = rx.sub(" ", t)
    return not re.search(r"[a-z]{2,}", _SCHED_FILLER.sub(" ", t), re.I)


def item_days(title: str, rx) -> set | None:
    """Weekdays a title ties an item to, when it names different things for different days ("Monday pizza night
    and Tuesday pasta": pizza is Monday's). None when the item is not tied to a day (one clause, no day named in
    the item's clause, or every clause names the same days)."""
    clauses = [c for c in _ITEM_CLAUSE.split(str(title or "")) if c.strip()]
    if len(clauses) < 2:
        return None
    tied: set = set()
    other: set = set()
    for c in clauses:
        ds = text_schedule(c)[0]
        if rx.search(c.lower()):
            if not ds:
                return None
            tied |= set(ds)
        elif ds and not _schedule_only(c):     # "$2 tacos Tuesday-style, every day": "every day" is no other thing
            other |= set(ds)
    return tied if tied and other - tied else None


def _price_for_ask(prof: dict, intent: dict, patterns: list) -> tuple[float | None, bool]:
    """(the price that counts against the ask's cap, whether any price for the asked thing is known). The price of
    the matched item when the ask named one; else of an item in the asked category; else (a meal daypart) of
    something to eat; else of any real item. Add-ons, upgrades and fees (a "$0 delivery fee") are not prices of a
    thing. When the deal's title shows prices for the asked thing, the lowest price SHOWN is the one that counts: a
    row titled "pizzas at $10.99 each" is not an under-$10 pizza because a $5.99 item hides in its item list."""
    entries = [e for e in prof["entries"] if e[1] is not None and not e[4] and not e[5]]
    if prof.get("with_purchase"):
        # "kids eat free with an adult entree", "free rice with any entree": the free thing is not a price to pay
        entries = [e for e in entries if e[1] > 0]
    if patterns:
        entries = [e for e in entries if any(rx.search(e[0]) for rx in patterns)]
    elif intent.get("categories"):
        want = {{"drinks": "drink"}.get(c, c) for c in intent["categories"]}
        entries = [e for e in entries if e[3] in want]
    elif intent.get("daypart_source") == "text" and set(intent.get("dayparts") or []) & {"breakfast", "brunch", "lunch", "dinner"}:
        want = {"food", "coffee", "dessert"} if "breakfast" in intent["dayparts"] else {"food"}
        entries = [e for e in entries if e[3] in want]
    else:
        entries = [e for e in entries if e[2] is not None and e[2] != "soft"] or entries
    if not entries:
        return None, False
    shown = [e for e in entries if e[6]]
    p = min(e[1] for e in (shown or entries))
    if prof.get("min_spend"):
        p = max(p, prof["min_spend"])          # "$1 chalupa with a $15 order" costs $15
    return p, True


def match_detail(deal: dict, intent: dict | None, at: datetime | None = None) -> dict:
    """How the deal answers the ask: {"fit": 0..1 soft factor, "matched": fits EVERYTHING the ask names, "note":
    None | "price not listed" | "new members only" | "venue match", "near": matched the thing asked for but failed
    the price cap for lack of a price, or is a sign-up reward (candidates for `also` / the last-resort tier),
    "venue_match": the deal does not name the asked item but the venue is that kind of place}.

    Items: the asked ontology id among the deal's item tags (facets: ingest's tags, or the same tagger over an
      untagged row's words; the venue's name is never read, nor an item word that only describes a place or a flavour:
      "Docks Oyster Bar", "coffee liqueur"). Fallback: the venue itself is that kind of place by name or map cuisine
      (venue_is): any deal there matches as a "venue match" (fit 0.6), ranked below every direct match and labelled.
    Cuisines (and diets): the deal's cuisine / diet tags, or the venue's map cuisine (a cuisine is a venue property).
    Categories: the deal's own kinds (profile cats). "Drinks" are bar drinks.
    Dayparts named in the words: daypart_match on the asked day (clock range overlap + item class).
      Dayparts from the clock only: never a filter; a deal tagged for other dayparts gets 0.85, a deal that is only
      about bar drinks gets 0.5 at breakfast time.
    Price cap: a HARD filter on the price of the asked thing (_price_for_ask); "under $10" means below 10, "$10 or
      less" / "up to $10" include 10 (intent's max_price_strict). No known price for it -> not matched, note "price
      not listed".
    Sign-up rewards never satisfy an item, cuisine or category ask (note "new members only")."""
    out = {"fit": 1.0, "matched": True, "note": None, "near": False, "venue_match": False, "item": None, "kind": None,
           "misses": (0, 0)}
    if not intent:
        return out
    prof = profile(deal)
    fit, matched = 1.0, True
    items, cuisines = intent.get("items") or [], intent.get("cuisines") or []
    patterns = []
    venue = deal.get("venue") or {}
    if items or cuisines:
        from .intent import pattern_for
        vname = str(venue.get("name") or "").lower().strip()
        fac = facets(deal)
        hit = False
        missed = []
        dish_f = 0.0
        for a in items:
            rx = pattern_for(a) or re.compile(rf"\b{re.escape(str(a))}s?\b", re.I)
            patterns.append((a, rx))
            # a dish the ontology knows: through the deal's dish links (the dish or anything narrower, dish_fit); a
            # word it does not know ("pint": callers may pass their own) is read in the text
            if _onto.entry("item", str(a).lower()):
                df = dish_fit(deal, str(a).lower())
            else:
                df = (1.0, None, 0) if rx.search(prof["text"].replace(vname, " ") if len(vname) >= 4 else prof["text"]) else None
            if df is not None:
                tied = item_days(str(deal.get("title") or ""), rx) if at is not None else None
                if tied and at.weekday() not in tied:
                    missed.append(a)
                    continue                 # "Monday pizza night and Tuesday pasta", asked about pizza on a Tuesday
                hit = True
                if df[0] > dish_f:
                    dish_f = df[0]
                    # (2026-12-04, owner) how the row relates to the asked dish, from the ontology's own links, for
                    # the answer's `match` (search._match_info): the dish itself, a narrower one, its broader one
                    out["rel"] = {"asked": str(a).lower(), "linked": df[1] or str(a).lower(), "distance": df[2]}
                    if df[1] and df[2] != 0:     # matched through the taxonomy: say which dish it is
                        out["dish"] = {"asked": str(a).lower(), "linked": df[1], "label": _onto.label(df[1]),
                                       "distance": df[2]}
                    else:
                        out.pop("dish", None)
                if not rx.search(str(deal.get("title") or "").lower()):     # the item is in the item list, not the title
                    # (the line of the dish that matched first: never a bundle's line for a burger match)
                    rx1 = pattern_for(df[1]) if df[1] and df[2] in (-1, 0, 1, 2) else None
                    e = (next((e for e in prof["entries"] if rx1.search(e[0])), None) if rx1 is not None else None) or \
                        next((e for e in prof["entries"] if rx.search(e[0])), None)
                    if e is not None and out.get("item") is None:
                        out["item"] = {"name": e[0], **({"price": e[1]} if e[1] is not None else {})}
            else:
                missed.append(a)
        if hit:
            fit *= dish_f
        if hit and len(items) > 1:
            # "pizza and beer": a deal naming every asked item first, then one naming the food (rank_find orders by it)
            from .intent import DRINK_ITEMS
            out["misses"] = (len(missed), int(any(m not in DRINK_ITEMS for m in missed)))
        if not hit and cuisines:
            # the deal's cuisine and diet tags (its words, its dishes; for food, the venue's), or the venue's map
            # cuisine: a cuisine is a property of the place (a cuisine tag is never read off a beer)
            vc, vd = _onto.venue_cuisines(venue.get("cuisine"))
            hit = bool(set(cuisines) & (fac["cuisine"] | fac["diet"] | set(vc) | set(vd)))
        # the venue itself is that kind of place: a local venue's own food or drink deal only (never a national
        # chain offer, a sign-up reward, a value menu or a delivery-fee perk)
        if not hit and items and deal.get("scope") != "brand" and not prof["signup"] and not prof["standing"] \
                and not _NON_FOOD.search(str(deal.get("title") or "")) and venue_match_ok(deal, venue, items) \
                and any(venue_is(venue, a, rx) for a, rx in patterns):
            hit = out["venue_match"] = True
            fit *= 0.6
        if not hit and items and deal.get("scope") != "brand" and not prof["signup"] and not prof["standing"] \
                and (venue.get("distance_m") or 0) <= VENUE_MATCH_MAX_M and any(rx.search(vname) for _, rx in patterns):
            # the venue is NAMED for the asked thing ("Riki Sushi") and this deal is not about it (a sake special):
            # not a match, but worth one labelled line under `also` rather than an empty answer that hides the place
            out["near"], out["kind"] = True, str(items[0])
        if not hit and items and not out["near"]:
            # one step up the taxonomy is a labelled alternative, never a match: no birria taco deal, but a taco
            # deal is shown under `also` as "a taco deal, not birria taco" (never above a root or a structural node)
            # (2026-12-04) the nearest such dish up the chain: no stout deal for "guinness", but a beer deal
            links = dish_links(deal)
            for a in items:
                level, up = _onto.parents(str(a).lower()), None
                for _step in range(3):
                    up = next((p for p in level if _onto.DISH.get(p, {}).get("ask", True)
                               and p not in _onto.ROOTS and any(_onto.distance(p, d) is not None for d in links)), None)
                    level = [g for p in level if p not in _onto.ROOTS and _onto.DISH.get(p, {}).get("ask", True)
                             for g in _onto.parents(p)]
                    if up or not level:
                        break
                if up:
                    out["near"], out["kind"] = True, up
                    out["note"] = f"{_art(_onto.label(up))} {_onto.label(up)} deal, not {_onto.label(str(a).lower())}"
                    break
        fit *= 1.0 if hit else 0.3
        matched = matched and hit
        if hit and items and not out["venue_match"]:
            # (2026-12-04) what the ask said ABOUT the dish: a diet ("vegan burger" returned a McDouble) or a
            # filling ("pulled pork sliders" returned short rib ones). A row on the dish that does not say it is not
            # an answer: it is offered apart, labelled ("a burger deal, not said to be vegan")
            miss = narrow_miss(deal, prof, intent, patterns, out)
            if miss is None and only_negated(deal, prof, intent, patterns):
                # "tacos but not fish": every taco this row names is a fish taco. Not an answer, not an alternative
                matched = False
                fit *= 0.2
            elif miss:
                matched = False
                fit *= 0.5
                out.update(near=True, kind=_onto.label(str(items[0]).lower()), note=miss, narrow=True)
                out.pop("dish", None)
                out.pop("rel", None)
    if intent.get("audiences"):
        # who it is for: a hard facet in both modes ("student discount" is for students only)
        hit = bool(set(intent["audiences"]) & facets(deal)["audience"])
        fit *= 1.0 if hit else 0.3
        matched = matched and hit
    if intent.get("deal_types") and not deal_type_fit(deal, prof, intent["deal_types"]):
        # what kind of deal: a preference when the ask names what it is for ("half price wine": any wine offer, the
        # half-price ones first, the rest labelled), a filter only alone ("BOGO deals")
        if dtype_soft(intent):
            fit *= DTYPE_MISS_FIT
            out["dtype_miss"] = True
        else:
            fit *= 0.3
            matched = False
    cats = intent.get("categories") or []
    if cats:
        # the deal's own kinds, or (the Dish taxonomy) a link under the category's root: churros are dessert, a
        # margarita is a bar drink, a Frappuccino is coffee
        links = dish_links(deal)
        up = _onto.closure_up(links)
        hit = bool(set(cats) & set(prof["cats"])) or any(_CAT_DISH.get(c) in up for c in cats)
        if hit and cats == ["drinks"] and links and not (prof["alcohol"] or "alcohol" in up or "drinks" in links):
            hit = False                       # every dish it links is food: KFC's Go Buckets are no drinks deal
            #                                   (the words' guess read "2 wings ... drink" as a drink list); and
            #                                   "drinks" are bar drinks: a soda with a lunch combo, a value menu's
            #                                   value drink or a latte is no drinks deal (2026-11-19: "Two sopes + 20
            #                                   oz soda" answered "cheap drink", Checkers' value menu "drink specials")
        fit *= 1.0 if hit else 0.35
        matched = matched and hit
    dps = intent.get("dayparts") or []
    if dps and intent.get("daypart_source") != "clock":
        m = daypart_match(deal, dps, (at or datetime.now()).date())
        fit *= 1.0 if m else 0.3
        matched = matched and m
    elif dps:
        own = set(_dayparts(deal))
        if own and not own & set(dps):
            fit *= 0.85
        if dps[0] == "breakfast" and prof["kinds"] == {"drink"} and not _BRUNCH_TEXT.search(prof["text"]):
            fit *= 0.5                        # a cocktail special is not what 8am is about
    mp = _num(intent.get("max_price"))
    if mp is not None and matched:
        p, known = (None, False) if out["venue_match"] else _price_for_ask(prof, intent, [rx for _, rx in patterns])
        if not known:
            matched = False
            out["note"], out["near"] = "price not listed", True
            fit *= 0.6
        elif p > mp + 1e-9 or (intent.get("max_price_strict") and p > mp - 1e-9):
            matched = False
            fit *= 0.2
    elif mp is not None:
        fit *= 0.5
    if matched and prof["signup"] and specific(intent):
        matched = False
        out["note"], out["near"] = "new members only", True
    if matched and out["venue_match"]:
        out["note"] = "venue match"
    if not matched and out["kind"] and not out["note"]:
        out["note"] = f"a {out['kind']} place; this deal is not on {out['kind']}"
    out["fit"], out["matched"] = round(fit, 3), matched
    return out


_CAT_DISH = {"dessert": "dessert", "drinks": "alcohol", "coffee": "coffee"}


def _ask_lines(deal: dict, prof: dict, rx) -> list[str]:
    """The deal's own lines for an asked dish: its item names that name it, else its title."""
    names = [str(i.get("name") or "") for i in _jlist(deal.get("items")) if isinstance(i, dict)]
    return [n for n in names + [e[0] for e in prof["entries"]] if n and rx.search(n)] or [str(deal.get("title") or "")]


def narrow_miss(deal: dict, prof: dict, intent: dict, patterns: list, out: dict | None = None) -> str | None:
    """An item ask that says more than the dish: a diet word ("vegan burger", "halal chicken", "gluten free pizza")
    or a filling ("pulled pork sliders"). None when the deal's line for the dish says it too (or the venue is that
    kind of place by its name or the first value of its map cuisine: every burger at a vegan place); else the label the row is served
    under, apart from the answer. A diet said nearly (ontology `near`: a veggie burger for "vegan burger") stays an
    answer, after the exact ones, its `matched_dish` saying what it is. Pure."""
    venue = deal.get("venue") or {}
    title = str(deal.get("title") or "")
    diets = [c for c in intent.get("cuisines") or [] if c in _onto.DIETS]
    fillings = intent.get("fillings") or {}
    if not diets and not fillings:
        return None
    for a, rx in patterns:
        a = str(a).lower()
        if a not in _onto.DISH or (dish_fit(deal, a) is None and not rx.search(prof["text"])):
            continue                         # (another asked item matched this row, not this one)
        lines = _ask_lines(deal, prof, rx)
        f = fillings.get(a)
        if f:
            toks = [stem(w) for w in re.findall(r"[a-z]+", f.lower())]
            reach = _onto.reach(a)
            said = [t[x:y].lower() for t in lines + [title] for x, y, ids in _onto.dish_spans(t) if ids & reach]
            if not any(all(k in [stem(w) for w in re.findall(r"[a-z]+", sp)] for k in toks) for sp in said):
                return f"{_art(_onto.label(a))} {_onto.label(a)} deal, not {f}"
        for d in diets:
            # the map's cuisine list: a diet says what KIND of place it is only as the FIRST value ("vegan;burger").
            # After another cuisine it is an options tag (review of #114: 6,708 venues read "burger;vegan;vegetarian",
            # "mexican;vegetarian", "pizza;gluten_free"; a beef burger tray answered "vegan burger" there)
            _vc, vd = _onto.venue_cuisines(re.split(r"[;,]", str(venue.get("cuisine") or ""))[0])
            linked = {x for x in dish_links(deal) if _onto.distance(a, x) is not None}
            got = [_diet_in(d, t, rx, linked if len(lines) == 1 else
                            {x for sp in _onto.dish_spans(t) for x in sp[2] if x in linked}) for t in lines]
            if "yes" in got and out is not None and not rx.search(title):
                line = next(t for t, g in zip(lines, got) if g == "yes")     # the line that says it is the one shown
                e = next((e for e in prof["entries"] if e[0] == line.lower()), None)
                out["item"] = {"name": line, **({"price": e[1]} if e and e[1] is not None else {})}
            if d in vd or "yes" in got or _onto.diet_says(d, str(venue.get("name") or "")) == "yes" \
                    or _diet_in(d, title, rx) == "yes":
                continue
            if "near" in got:
                if out is not None:          # an answer, labelled: "veggie burger (asked for vegan burger)"
                    line = next(t for t, g in zip(lines, got) if g == "near")
                    out["dish"] = {"asked": a, "asked_as": f"{d} {_onto.label(a)}", "linked": a, "label": _clean_line(line),
                                   "distance": -1}
                    out["rel"] = {**(out.get("rel") or {"asked": a, "linked": a, "distance": 0}), "near_diet": d}
                continue
            return f"{_art(_onto.label(a))} {_onto.label(a)} deal, not said to be {d}"
    return None


_CLAUSE = re.compile(r"[,;|+]|\s(?:or|and|&|with|plus)\s", re.I)


def _diet_in(diet: str, text: str, rx, dishes=()) -> str | None:
    """ontology.diet_says for the asked dish inside a longer text: the clause that names the dish ("falafel,
    vegetable, chicken or merguez platter, or pizza" says nothing about the pizza; review of #114), or a heading
    before a colon ("Vegan Mondays: $10 burgers"). A text of one clause is read whole."""
    text = str(text or "")
    parts = [c for c in _CLAUSE.split(text) if c and c.strip()]
    if len(parts) <= 1:
        return _onto.diet_says(diet, text, dishes)
    head = text.split(":", 1)[0] if ":" in text else ""
    got = [_onto.diet_says(diet, c, dishes) for c in parts if rx.search(c)] + \
          ([_onto.diet_says(diet, head)] if head and not rx.search(head) and len(_onto.dish_spans(head)) == 0 else [])
    return "yes" if "yes" in got else "near" if "near" in got else None


def only_negated(deal: dict, prof: dict, intent: dict, patterns: list) -> bool:
    """An item ask that rules out a kind of the item ("tacos but not fish", "sushi, no salmon"): True when every
    mention of the asked dish in the deal's words is the ruled-out kind (search's exclusion alone keeps a row whose
    only taco is a fish taco when it also lists another dish). A row that names the dish plainly as well stays."""
    neg = [str(n).lower() for n in (intent.get("exclude") or {}).get("items") or [] if str(n).lower() in _onto.DISH]
    if not neg:
        return False
    from .intent import pattern_for
    bad = frozenset(x for n in neg for x in _onto.reach(n))
    nrx = [pattern_for(n) for n in neg]
    texts = [str(deal.get("title") or "")] + [str(i.get("name") or "") for i in _jlist(deal.get("items")) if isinstance(i, dict)]
    seen = False
    for a, _rx in patterns:
        a = str(a).lower()
        if a not in _onto.DISH:
            continue
        reach = _onto.reach(a)
        for t in texts:
            for x, y, ids in _onto.dish_spans(t):
                if not ids & reach:
                    continue
                seen = True
                if not ids & bad and not any(r.search(t[x:y]) for r in nrx):
                    return False             # the dish, named without the ruled-out kind
    return seen


def _art(word: str) -> str:
    return "an" if str(word)[:1].lower() in "aeiou" else "a"


def _clean_line(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\$\s?\d+(?:\.\d{1,2})?|\(.*?\)", " ", str(s))).strip(" ,;:-")[:40] or str(s)[:40]


def excluded_by(deal: dict, exclude: dict | None) -> bool:
    """The ask ruled this deal out ("not pizza", "anything but sushi", "no bars": intent `exclude`). An item or cuisine
    is excluded where it would have matched (match_detail, venue matches included: "not pizza" is no pizzeria
    either); "drinks" (bars) excludes bars and pubs and drinks-only deals; another category, deals of only that kind."""
    if not exclude:
        return False
    from .intent import pattern_for
    for a in exclude.get("items") or []:
        md = match_detail(deal, {"items": [a]})
        if not md["matched"]:
            continue
        # a deal that also offers another thing of the same kind stays ("drinks but no beer": "$5 house wine, $5
        # draft, $8 wells" still has wine); one whose only such thing is the excluded one, or a place of that kind, goes
        rx, kind = pattern_for(a), classify(a)[2]
        if md["venue_match"] or not any(e[3] == kind and not e[4] and not e[5] and not (rx and rx.search(e[0]))
                                        for e in profile(deal)["entries"]):
            return True
        # (review of #114) a food dish ruled out: a place of that kind (Domino's "large pizza, 8-pc wings" for
        # "besides pizza") and a deal NAMED for it ("Taco Tuesday: street tacos, $5 margaritas" for "besides tacos":
        # the heading before the colon) go too. A plain list keeps the rule above ("$8 pizza, $9 wings" still has
        # wings), and so do drinks ("$5 drafts, $6 wine" answers "drinks but no beer")
        from .intent import DRINK_ITEMS
        title = str(deal.get("title") or "")
        if rx is not None and a not in DRINK_ITEMS and (
                venue_is(deal.get("venue"), a, rx) or (":" in title and rx.search(title.split(":", 1)[0]))):
            return True
    for c in exclude.get("cuisines") or []:
        if match_detail(deal, {"cuisines": [c]})["matched"]:
            return True
    cats = set(exclude.get("categories") or [])
    if cats:
        prof = profile(deal)
        if "drinks" in cats and (venue_kind(deal.get("venue")) in ("bar", "nightclub") or prof["kinds"] == {"drink"}):
            return True
        if prof["cats"] and set(prof["cats"]) <= cats:
            return True
    return False


# ---------------------------------------------------------------- brand deals -> venues

_STATE_RX = re.compile(r",\s*([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?\s*(?:,\s*(?:USA|United States))?\s*$")


def state_of(venue: dict | None) -> str | None:
    """US state code from a venue's address ("..., San Diego, CA 92104"), or its 'state' field; None if unknown."""
    if not venue:
        return None
    if venue.get("state"):
        return str(venue["state"]).upper()[:2]
    m = _STATE_RX.search(str(venue.get("addr") or ""))
    return m.group(1) if m else None


_BRAND_GENERIC_WORDS = {"the", "a", "and", "of", "pizza", "taco", "tacos", "burger", "burgers", "chicken", "coffee", "cafe",
                        "grill", "bar", "restaurant", "express", "kitchen", "sub", "subs", "sandwich", "sandwiches",
                        "deli", "shop", "house", "co", "company", "s"}


def _name_words(name) -> list[str]:
    t = re.sub(r"['’`]s?\b", "", str(name or "").lower()).replace("&", " and ")
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()   # (review: Häagen-Dazs, Così, Döner Haus)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return t.split()


def brand_name_agrees(venue_name, names) -> bool:
    """Does the venue's own name agree with its chain (chain_offers.is_branch, the one definition of a branch)? EVERY
    distinctive word of one of the chain's names (registry name, aliases, seed name, the key itself) is a word of the
    venue's name, or the whole name, squashed, is inside it ("Popeye's" is Popeyes; "dq" for Dairy Queen is an alias).
    A name with no Latin letters (スターバックス) cannot be compared and agrees. (2026-11-19: the first distinctive word
    alone let "Red Rooster Bar and Grill", keyed 'red lobster' by the fuzzy resolver, and "El Pollo Rico" agree.)"""
    vl = _name_words(venue_name)
    vw, vs = {x.rstrip("s") for x in vl}, "".join(vl)          # ("Popeye's" is Popeyes)
    if not vw:
        return True
    names = [n for n in names or () if _name_words(n)]
    if not names:
        return True                                # (a brand known only by a non-Latin name: 小龙坎火锅)
    for n in names:
        nl = _name_words(n)
        w = [x for x in nl if x not in _BRAND_GENERIC_WORDS] or nl
        # the squashed name inside the squashed venue name ("Mc Donald's") needs 5+ letters: at 4, "Ça Va" (a French
        # brasserie) read as Cava (review of PR #38)
        if w and (all(x.rstrip("s") in vw for x in w) or (len("".join(nl)) >= 5 and "".join(nl) in vs)):
            return True
    return False


def branch_of(venue: dict | None) -> str | None:
    """The chain a venue is a branch of (chain_offers.is_branch, the one definition), or None for an independent
    place. search's map read stores it on each venue (`branch_of`); a venue built elsewhere is judged here."""
    v = venue or {}
    if "branch_of" in v:
        return v["branch_of"]
    from . import chain_offers
    return chain_offers.is_branch(v)


ATTESTED_BRANCH_M = 1600     # an attested branch this close is preferred to a nearer bare map point (branch_pick)
ATTESTED_EXTRA_M = 800       # ... when it is at most this much farther (a ten-minute walk, WALKABLE_M)


def branch_attested(v: dict) -> bool:
    """The map record of a branch carries something only an open branch has: the chain's own page for it (a
    locator URL) or its opening hours. A bare point with neither is often a closed or misplaced store: the one
    Wendy's at 551 Boylston St, Boston, on OSM with no page and no hours, is not on Wendy's own locator."""
    return bool(str(v.get("website") or "").strip() or str(v.get("opening_hours") or "").strip())


def branch_pick(vs: list[dict]) -> dict | None:
    """(2026-11-21, panel v1) The branch a chain offer is served at, from its branches nearest first: the nearest
    attested one (branch_attested) within ATTESTED_BRANCH_M, else the nearest. A wrong branch sends a person to
    nothing; a farther attested one costs a longer walk.
    (review of #45) ... and at most ATTESTED_EXTRA_M farther than the nearest. A bare map point is often a real store:
    on the panel's blind diff one bare point was gone (Wendy's, 617 m, attested branch 1.2 km) and one was real
    (McDonald's, 461 m; the attested branch 1.3 km sent the ask to another chain). Over the 300 panel spots the rule
    moved 70 of 5,251 chain offers, 9 of them by more than 800 m."""
    if not vs:
        return None
    near = vs[0].get("distance_m") or 0
    return next((v for v in vs if branch_attested(v) and (v.get("distance_m") or 0) <= ATTESTED_BRANCH_M and
                 (v.get("distance_m") or 0) - near <= ATTESTED_EXTRA_M), vs[0])


# a chain's takeout-only store format, by its name on the map ("Buffalo Wild Wings GO", "Chili's To Go")
# (review of #55) the map writes nine of them "Buffalo Wild Wings 'GO'": a closing quote after GO counts too
_TAKEOUT_FORMAT = re.compile(r"\bgo\b[\W_]*$|\b(?:to go|takeout|take-out)\b", re.I)   # ("express" is a brand word: Panda Express)


def attach_brand_deals(brand_deals: list[dict], venues: list[dict], default_state: str | None = None,
                       country: str | None = None) -> list[dict]:
    """Each brand deal attaches to the NEAREST venue of that brand among `venues` (already limited to the radius,
    each with distance_m). Regional deals (regions = list of state codes) apply only where the venue's state is
    known (from its address, else default_state) and listed; with the state unknown only national deals attach.
    country: ISO code of where the venues are (None = unknown, no check). A brand deal is an offer in ONE country
    (deal['country'], or its tags dim 'country' as ingest writes them, default "US": every brand deal found so far
    is a US national or regional offer), so it never attaches to a store in another country (no "$8 Quarter
    Pounder" in London).
    A deal attaches only to a branch of its chain (branch_of: the chain is on the seed list or the registry, whose
    aliases bring the map's other keys for it, and the venue's own name agrees with the chain's), never to a venue by
    its brand tag alone."""
    by_brand: dict[str, list[dict]] = {}
    for v in venues:
        bk = branch_of(v)
        if bk:
            by_brand.setdefault(bk, []).append(v)
    for vs in by_brand.values():
        vs.sort(key=lambda v: v.get("distance_m") or 0)
    out = []
    here = str(country).upper() if country else None
    for d in brand_deals:
        vs = by_brand.get(d.get("brand_key")) or []
        if d.get("market") is not None:
            # (2026-12-16, atlas/event_triggers.py) a sponsor deal holds only in its market (circles / polygons around
            # the metro): attached to the nearest branch inside it, never to one outside, whatever the ask's radius
            from . import event_triggers as _ev
            vs = [x for x in vs if _ev.in_market(d["market"], x.get("lat"), x.get("lon"))]
        v = branch_pick(vs)
        if not v:
            continue
        if here:
            own = d.get("country") or next(iter(_jlist(_tags(d).get("country"))), None) or "US"
            if str(own).upper() != here:
                continue
        # (2026-12-21, atlas/chain_regions.py) where the offer runs: its states or metro areas, never a state or metro
        # it excludes, never "select markets" it does not name; an app / rewards offer only where that is known; the
        # national price not said where the offer's price is higher
        from . import chain_regions as _cr
        d = _cr.serve_here(d, v, default_state)
        if d is None:
            continue
        # (2026-11-20) a chain happy hour's drink prices as the branch's state law allows them (chain_offers)
        from . import chain_offers as _co
        if "dine_in" in {str(g) for g in _jlist(_tags(d).get("gate"))} and \
                _TAKEOUT_FORMAT.search(str(v.get("name") or "")):
            # (review of PR #52, blind panel) Buffalo Wild Wings' dine-in happy hour was served at its "GO" stores
            # (takeout and delivery only, Phoenix 44th St, DC Rhode Island Place)
            continue
        # (review of PR #52) the chain's own page: "not valid in oklahoma, massachusetts, north carolina": tags
        # not_region, read in chain_regions.serve_here above
        d = _co.law_at_branch(d, v, default_state)
        if d is None:
            continue
        if "hh_alt" not in d and "offer" not in d and (lab := _co.hh_label(d)):
            d = {**d, "hh_alt": lab}      # (the `deals` brand-row path; the table's rows carry it from as_deal)
        out.append({**d, "venue": v})
    return out


# ---------------------------------------------------------------- rank

FILL_TO = 5           # first page: conditional deals (a game day) only while the list is shorter than this
TODAY_TO = 10         # first page: later-today deals, and deals whose days are not listed, fill a whole answer
                      # (public.NEAR_TOP). 5 and 8 until 2026-12-22: "drink specials" at 11:30 got 5 rows of 22
SHORT = 3             # first page: standing menus and another day's deals only while the list is shorter than this
ALSO_MAX = 3
ALSO_MIN_SCORE = 0.2   # an "also" deal must be strong on its own (score without the intent factor)
CHAINS_IN_FIRST = 2   # national chain offers allowed in the first CHAIN_WINDOW rows of `deals` ...
CHAIN_WINDOW = 8
CHAIN_EVERY = 4       # ... then one more per this many further rows
CHAINS_MAX = 5        # rows in the separate `chains` section
EXCLUDED_PLACE = 0.3  # novelty factor of another deal at a venue or brand whose deal was already shown (exclude=)
FOCUS_MAX = 5         # deals of a venue the ask named
REAL_DEAL_VALUE = 0.3  # tier 1 is for real deals: "$1 off all drinks" (0.2) next door does not outrank a strong deal 900 m away
SEEN_RECENT_H = 24    # a client's "shown before" window: deals (and their places) shown this recently give way
SAME_PLACE_M = 150    # two map entries this close whose names are one a prefix of the other are one business
GUESS_UNTIL_H = 10    # from midnight until this hour a "likely on" row is a guess: it never leads (see _score_row)
GUESS_AFTER = 2       # ... and follows this many later-today rows ("what starts next") in the list
LATE_EVERYDAY_MAX = 8  # round 10: "late night food": everyday food prices at places open then, after the real deals
UNTIL_SURE_MIN = 150  # "until 7pm" confirmed on the venue's page, asked this close to the end: on, whatever its opening hours
ON_NOW_FIRST = _switch("ATLAS_ON_NOW_FIRST")   # (review of #79) on-now rows before starts-soon ones in a tier

(TIER_FOCUS, TIER_NOW_NEAR, TIER_NOW, TIER_SHOWN, TIER_UNCONFIRMED, TIER_LATER, TIER_STANDING, TIER_OTHER_DAY,
 TIER_CONDITIONAL, TIER_SIGNUP, TIER_REPEAT) = range(11)
TODAY_TIERS = (TIER_NOW_NEAR, TIER_NOW, TIER_SHOWN, TIER_UNCONFIRMED, TIER_LATER)
ON_TIERS = (TIER_NOW_NEAR, TIER_NOW, TIER_SHOWN)
# within a tier, before the score: local deals, then national chain offers. Rows that state no terms (CLASS_TERMLESS
# is kept as a name for them) follow the rows of their own class that do: a local happy hour with no prices listed
# still goes before every chain offer
CLASS_LOCAL, CLASS_CHAIN, CLASS_TERMLESS = 0, 2, 3
BAND_M = 400          # inside every tier but NOW_NEAR, rows are ordered in distance bands this wide, then by score
BAND_MAX = 4
SAME_SPOT_M = 60      # two map entries this close that share their first distinctive name word are one business
SAME_OFFER_SIM = 0.6  # title-token overlap (Jaccard) at which two rows at related venues are the same offer
_THIRD_PARTY = {"third_party", "third-party", "third_party_only", "aggregator", "directory", "listing_site", "editorial"}


def specific(intent: dict | None) -> bool:
    """The ask names something to match: an item, a cuisine, a category, a daypart in words, or a price cap."""
    i = intent or {}
    return bool(i.get("categories") or i.get("items") or i.get("cuisines") or _num(i.get("max_price")) is not None
                or (i.get("dayparts") and i.get("daypart_source") != "clock"))


def is_chain_offer(deal: dict) -> bool:
    """A national (or regional) chain offer: a brand-scope deal, the same at every store. A happy hour at one
    location of a chain is a venue deal and is not one of these."""
    return deal.get("scope") == "brand"


# THE chain rule (2026-11-19, seed-6 run; ATLAS.md "Chains"), the one place it is decided for both rankers: one answer
# serves at most CHAIN_ROWS_MAX chain rows (a national offer and a chain branch's own deal alike, in any group, ring
# or gate, on the asked item or not) and at most one row per chain. It is lifted only for the venue the ask names
# (focus rows are not counted) and where no local deal is known at all (then still one per chain, and `say` says no
# local deals are known). Before, a chain offer on the asked item was never capped, the far ring had a cap of its
# own and a chain could have two rows: Jersey City "sandwiches" served 5 chain rows of 6 (Checkers twice).
# (review of #33) The cap is for chain rows that crowd the answer, not for the answer itself: a chain row that IS
# the asked item on at the asked time nearby (find mode's `_direct`, group match_now) may go past it, up to
# CHAIN_ROWS_CEIL in all, as may every chain row where no local deal is known. Capped at 2, "cheap burgers" in
# Norfolk showed Wendy's and Sonic, held back McDonald's $8 Quarter Pounder meal and said "Only 2 burger deals known".
CHAIN_ROWS_MAX = 2
CHAIN_ROWS_CEIL = 5
# (2026-12-20, the owner: "Definitely show chain deals"; docs/DECISIONS.md) The cap scales with local supply. Where the area
# is sparse (fewer than CHAIN_FILL_LOCALS local deals known in the circle searched: ctx["area_locals"], set by
# search.py) and the first page holds fewer than CHAIN_FILL_TO local rows, chain rows fill the slots the locals leave:
# up to CHAIN_FILL_TO - (local rows) chain rows in all, still one per chain, ranked where the ranker puts them. Only a
# chain row fit to fill does (fill_ok: on the asked thing at the asked time, terms stated, nothing to sign up for, not
# a third-party report, not a delivery promo, not a group offer). Where locals are plentiful (Jersey City, NYC, San
# Diego: 250+ local deals in the circle) nothing changes. Broken Arrow, OK served 5 rows while Taco Bell's Luxe Box
# (9 min walk) and Sonic's $7 meal (1.1 mi) were held back by the cap of 2.
CHAIN_FILL_TO = 10
CHAIN_FILL_LOCALS = 100


def chain_room(ctx: dict | None, local_rows: int) -> int:
    """How many chain rows the first page may hold under the fill (0: the fill is off, THE chain rule as before).
    local_rows: the local (non-chain) rows the page holds without it."""
    ctx = ctx or {}
    area = ctx.get("area_locals")
    # an ask that names a time is filled wherever its page is short
    if area is None or ctx.get("paging") or (int(area) >= CHAIN_FILL_LOCALS and not names_a_time(ctx)):
        return 0
    return max(0, CHAIN_FILL_TO - int(local_rows))


def fill_ok(x: dict) -> bool:
    """A chain row that may take a fill slot (chain_room) beyond THE chain rule's cap: terms stated, open to anyone
    walking in (no app, rewards account, membership or other gate; no sign-up reward), the brand's own word (not a
    third-party report), not a delivery or fee promo, not an offer for a group on one person's ask, not one this
    client was just shown, and not an offer the table holds as uncertain. The time and ask fit are the caller's (its
    tiers or groups)."""
    return not (x.get("_termless") or x.get("_third") or x.get("third_party") or x.get("_fee") or x.get("_gated")
                or x.get("needs") or x.get("_for_group") or x.get("_seen") or x.get("rank_tier") == TIER_SIGNUP
                or (x.get("offer") or {}).get("status") == "uncertain")


def chain_key(x: dict) -> str | None:
    """The chain a row belongs to (its brand, else a chain branch's own name), or None for a local row."""
    v = x.get("venue") or {}
    if not (x.get("chain") or x.get("chain_venue") or is_chain_offer(x)):
        return None
    bk = x.get("brand_key") or branch_of(v)
    return str(bk) if bk else "name:" + re.sub(r"[^a-z0-9]+", " ", str(v.get("name") or "").lower()).strip()


def chain_gate(lift: bool = False, room: int = 0):
    """ok(row) for one answer under THE chain rule: True when the row may be served (a chain row is then counted).
    Call it only for rows actually served, in order. lift: no local deal is known in the circle; direct: the row is
    the asked item on at the asked time (both: up to CHAIN_ROWS_CEIL chain rows instead of CHAIN_ROWS_MAX).
    room (chain_room): a sparse area's fill; fill: the row may take a fill slot (fill_ok and the caller's time and
    ask fit), up to `room` chain rows in all."""
    used: set = set()

    def ok(x: dict, direct: bool = False, fill: bool = False) -> bool:
        if x.get("rank_tier") == TIER_FOCUS:
            return True                  # the venue (or chain) the ask names
        k = chain_key(x)
        if k is None:
            return True
        cap = CHAIN_ROWS_CEIL if lift or direct else CHAIN_ROWS_MAX
        if fill:
            cap = max(cap, room)
        if k in used or len(used) >= cap:
            return False
        used.add(k)
        return True
    return ok


_ORDER_WIDE = re.compile(r"\d+\s?% off|[$£€]\s?\d+(?:\.\d\d)? off\b", re.I)


def order_wide(deal: dict) -> bool:
    """(2026-11-18, chain precision) A national chain's discount on the whole order or menu, no dish named ("20% off
    regular menu-price items", "$3 off $20+ purchase"): the same everywhere, so in find mode it follows the chain
    offers of its own group (local offers already come first there)."""
    return is_chain_offer(deal) and bool(_ORDER_WIDE.search(str(deal.get("title") or ""))) and \
        not any(i not in _onto.ROOTS for i in dish_links(deal))


def third_party_only(deal: dict, kind: str | None = None) -> bool:
    """Only third parties say so: trust `reported` or `corroborated` (served kinds: neither was confirmed on the
    owner's own page), or ingest's origin marker (a tag dim `origin` / `source` with a third-party value). Clearly
    labelled ("Reported by <host>; not confirmed on the venue's site"), never tier 1, and ranked below deals the
    owner's own page backs."""
    if (kind or trust_kind(deal)) in ("reported", "corroborated"):
        return True         # corroborated = third parties agree; the owner's own page did not confirm it
    tags = _tags(deal)
    return any(str(x).lower() in _THIRD_PARTY for dim in ("origin", "source") for x in _jlist(tags.get(dim))) and \
        (kind or trust_kind(deal)) != "confirmed"


def _norm_name(name) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


_NAME_GENERIC = set("the bar grill cafe restaurant pub tavern kitchen pizza pizzeria coffee house lounge taqueria deli "
                    "bistro cantina brewery brewing club room and of sushi fishbar rooftop".split())
_NAME_ABBR = {"st": "street", "ave": "avenue", "av": "avenue", "blvd": "boulevard", "rd": "road", "co": "company",
              "mt": "mount", "ft": "fort", "bros": "brothers", "n": "and"}


def _biz(venue: dict) -> tuple:
    toks = [_NAME_ABBR.get(t, t) for t in _norm_name(re.sub(r"['’`]", "", str(venue.get("name") or ""))).split()]
    if len(toks) > 1 and toks[0] == "the":
        toks = toks[1:]
    return tuple(toks), venue.get("lat"), venue.get("lon")


def _apart_m(a: tuple, b: tuple) -> float | None:
    if None in (a[1], a[2], b[1], b[2]):
        return None
    dx = (a[2] - b[2]) * 111_000 * math.cos(math.radians(a[1]))
    dy = (a[1] - b[1]) * 111_000
    return math.hypot(dx, dy)


def same_business(a: tuple, b: tuple) -> bool:
    """Two map entries are one business: the same normalised name, or (within SAME_PLACE_M of each other) one name
    is the other plus a suffix ("Eureka" / "Eureka! Austin", "The Whiskey" / "The Whiskey on Grand", "Fools Gold" /
    "Fools Gold NYC"). A name made only of generic words ("The Bar") never merges by prefix."""
    ta, tb = a[0], b[0]
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    d = _apart_m(a, b)
    if d is None:
        return False
    # next door to each other and the same first distinctive word: "Crave Fishbar" / "Crave Sushi Bar"
    if d <= SAME_SPOT_M and ta[0] == tb[0] and ta[0] not in _NAME_GENERIC and len(ta[0]) >= 4:
        return True
    short, long_ = (ta, tb) if len(ta) < len(tb) else (tb, ta)
    if long_[:len(short)] != short or all(t in _NAME_GENERIC for t in short):
        return False
    return d <= SAME_PLACE_M


def _offer_tokens(deal: dict) -> frozenset:
    """Prices and content words of the title: what makes two rows "the same offer"."""
    return frozenset(w for w in re.findall(r"\$?\d+(?:\.\d+)?%?|[a-z]{3,}", str(deal.get("title") or "").lower())
                     if w not in ("the", "and", "for", "with", "all", "off", "happy", "hour", "daily", "from", "until"))


_SCHED_TOKEN = re.compile(r"^(?:\d{1,2}|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun|mondays?|tuesdays?|wednesdays?|"
                          r"thursdays?|fridays?|saturdays?|sundays?|weekdays?|weekends?|every|day|days|night|nights|"
                          r"noon|close|late|pm|am|midnight|only|each)$")


def _content_tokens(deal: dict) -> frozenset:
    """_offer_tokens without the schedule: day names, clock numbers, am/pm. Two offers that share only their window
    ("Mon-Fri 4-7pm") are not the same offer (2026-12-14, serving review: Locksmith Bar's priced happy hour was
    dropped as a "weaker copy" of its $20 Girl Dinner, Mon-Fri 4-7pm, read off the same page)."""
    return frozenset(re.sub(r"^(\$\d+)\.0+$", r"\1", t) for t in _offer_tokens(deal) if not _SCHED_TOKEN.match(t))


def same_offer(x: dict, y: dict) -> bool:
    """Two rows are one offer listed twice: their titles say nearly the same thing (SAME_OFFER_SIM) AND the venues
    are the same spot (within SAME_SPOT_M: "Landshark Bar & Grill" / "5 O'Clock Somewhere" at one address) or one
    name is the other plus a suffix, however far apart the map puts them ("The Whiskey" / "The Whiskey
    Brooklyn": one bar's page attached to two map entries)."""
    a, b = x["_biz"], y["_biz"]
    if not a[0] or not b[0]:
        return False
    d = _apart_m(a, b)
    short, long_ = (a[0], b[0]) if len(a[0]) < len(b[0]) else (b[0], a[0])
    related = (d is not None and d <= SAME_SPOT_M) or \
        (long_[:len(short)] == short and not all(t in _NAME_GENERIC for t in short) and (d is None or d <= 3000))
    if not related:
        return False
    ta, tb = x["_otoks"], y["_otoks"]
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= SAME_OFFER_SIM


class _SameIndex:
    """The rows placed so far, indexed so that `any(same_business(...))` / `any(same_offer(...))` over them reads only
    the rows that can answer yes (perf, 2026-12-09: the plain scan was quadratic, ~0.9 s of a 1.6 s ask at Long
    Island City 3 mi). Same answers by construction: every yes of same_business and of same_offer's name branch has
    the same first name token (equal names, the same first distinctive word, or one name a prefix of the other), and
    the only other yes (same_offer's spot branch) is within SAME_SPOT_M, which a grid of cells at least that wide
    finds in the neighbouring cells. Rows whose coordinates are not plain finite numbers are always read."""
    _CELL_DEG = SAME_SPOT_M / 111_000

    def __init__(self):
        self.by_tok: dict = {}
        self.grid: dict = {}
        self.odd: list = []

    @staticmethod
    def _xy(b: tuple):
        la, lo = b[1], b[2]
        if type(la) in (int, float) and type(lo) in (int, float) and math.isfinite(la) and math.isfinite(lo) \
                and abs(la) < 89:
            return la, lo
        return None

    def add(self, x: dict) -> None:
        b = x["_biz"]
        if b[0]:
            self.by_tok.setdefault(b[0][0], []).append(x)
        xy = self._xy(b)
        if xy is None:
            if b[1] is not None and b[2] is not None:
                self.odd.append(x)              # neither None nor a plain number: always read
            return
        c = (math.floor(xy[0] / self._CELL_DEG), math.floor(xy[1] / self._CELL_DEG))
        self.grid.setdefault(c, []).append(x)

    def any_business(self, b: tuple) -> bool:
        if not b[0]:
            return False
        return any(same_business(b, y["_biz"]) for y in self.by_tok.get(b[0][0], ()))

    def any_offer(self, x: dict, other_venues: bool = False):
        """any(same_offer(x, y)) over the rows (other_venues: only rows of another _vid); None when x's own
        coordinates are odd (the caller then reads every row)."""
        b = x["_biz"]
        if not b[0] or not x["_otoks"]:
            return False                        # same_offer is False against every row
        xy = self._xy(b)
        if xy is None and b[1] is not None and b[2] is not None:
            return None
        cand: dict = {id(y): y for y in self.by_tok.get(b[0][0], ())}
        for y in self.odd:
            cand[id(y)] = y
        if xy is not None:
            ci, cj = math.floor(xy[0] / self._CELL_DEG), math.floor(xy[1] / self._CELL_DEG)
            # _apart_m scales longitude by cos(x's latitude): the cells to read east-west widen with it (+1 margin)
            k = int(math.ceil(1 / max(math.cos(math.radians(xy[0])), 1e-6))) + 1
            for i in range(ci - 2, ci + 3):
                for j in range(cj - k, cj + k + 1):
                    for y in self.grid.get((i, j), ()):
                        cand[id(y)] = y
        return any(same_offer(x, y) for y in cand.values() if not other_venues or y["_vid"] != x["_vid"])


def _superseded(deals: list[dict]) -> set:
    """Ids of deals that are a weaker copy of another deal at the SAME venue: same kind of offer (both happy hours,
    or titles that share most words), on overlapping days, with overlapping hours, where the other one is confirmed
    on the owner's page and this one is not ("happy hour 3-6pm" confirmed, "noon-6pm" reported: keep the first);
    or an older read of the same offer on the same page whose days a later read does not repeat (below)."""
    by_venue: dict = {}
    for d in deals:
        if not isinstance(d, dict) or (d.get("status") or "active") != "active":
            continue
        v = d.get("venue") or {}
        if d.get("scope") != "brand" and v.get("venue_id"):
            by_venue.setdefault(v["venue_id"], []).append(d)
    drop: set = set()

    def sure(d: dict) -> int:
        # (2026-11-23, Le Coq miss) how firmly the row is the venue's offer: the serving tier first (tiers.py: a
        # `confirmed` row's page states its schedule; a `stated` row is a lead), then the page check. Before tiered
        # serving every row read on the owner's page was trust "confirmed", so a stated copy with other hours
        # ("Happy hour ... Fri-Sat 10-11:30pm") was never weaker than the confirmed row ("Late-night happy hour
        # 8:30-11:30pm Fri & Sat") and, with a price, stood for the venue in its place
        conf = str(d.get("trust")) == "confirmed"
        st = d.get("serve_tier")
        return 2 if conf and st in (None, "confirmed") else 1 if conf else 0

    for rows in by_venue.values():
        if len(rows) < 2:
            continue
        for d in rows:
            lvl = sure(d)
            good = [g for g in rows if sure(g) > lvl]
            if not good:
                continue
            sp = _raw_span(d)
            dd = set(_days(d)) or set(range(7))
            hh = (d.get("deal_type") or "") == "happy_hour" or "happy hour" in str(d.get("title") or "").lower()
            td = _offer_tokens(d)
            cd = _content_tokens(d)
            for g in good:
                gp = _raw_span(g)
                # (review of #63) the stronger row stands for this one only on days it covers: a confirmed Monday 3-7pm
                # happy hour is no reason to drop the venue's stated Mon-Fri 12-7pm one, which is the only row on
                # Tuesday-Friday (The Dawson 39, panel p1-032). Before, any shared day was enough
                if not dd <= (set(_days(g)) or set(range(7))):
                    continue
                if sp and gp and not (min(sp[1], gp[1]) - max(sp[0], gp[0]) >= 30):
                    continue
                ghh = (g.get("deal_type") or "") == "happy_hour" or "happy hour" in str(g.get("title") or "").lower()
                tg = _offer_tokens(g)
                sim = len(td & tg) / len(td | tg) if td and tg else 0.0
                # (2026-12-14) what the two rows offer, the schedule left out: two different offers in one window
                # (a priced happy hour and a $20 dinner set, both Mon-Fri 4-7pm) are not two versions of one. The
                # window words alone made a Jaccard of 0.3, and two "happy hour" rows folded on the window alone
                cg = _content_tokens(g)
                csim = len(cd & cg) / len(cd | cg) if cd and cg else 0.0
                # a weaker row that names nothing of its own (no item, no price) is a version of any row in its window
                bare = not cd or cd <= cg
                # ... or one whose every price the other states, with two words of what is offered in common ("$19 lunch
                # special, also for takeout" beside "$19 lunch special: boss burger, steak & eggs ...")
                pd, pg = {t for t in cd if t.startswith("$")}, {t for t in cg if t.startswith("$")}
                # (a one-night special inside a wider window, "Wine Wednesday $10 off house wines" beside a Tue-Sat happy
                # hour, is its own offer)
                night = bool(_days(d)) and set(_days(d)) < (set(_days(g)) or set(range(7)))
                bare = bare or bool(pd and pd <= pg and len((cd - pd) & (cg - pg)) >= 2 and not night)
                # two versions of one happy hour need both windows stated (and overlapping) and something offered in
                # common, or a firmer row that names nothing but its window (Le Coq's confirmed "Late-night happy hour
                # 8:30-11:30pm Fri & Sat" stands for its stated copy with other hours); otherwise the words decide
                if (hh and ghh and sp and gp and (bare or not cg or csim >= 0.2)) or sim >= 0.5 or \
                        (sp and gp and (bare or csim >= 0.5 or (csim >= 0.3 and not night))):
                    drop.add(d.get("deal_id"))
                    break
        # (2026-11-21, panel v1) one offer, one version, the newest read deciding its days: The Gin Mill's "Fry Day: $5
        # fries" read on Nov 10 as Saturday was read again from the same menu page on Nov 17 and 20 as Friday, and the
        # Saturday copy led a Saturday dinner ask. A row is dropped when another row of the same offer (same price,
        # titles sharing most words) cited on the same page was read STALE_VERSION_D or more days later and states
        # other days: that later read did not find this version again. Two rows read together (two nights of one
        # special) both stand
        # (review of #45) only one version against one version, and only a priced offer: a page that lists a special
        # night by night is read as several rows, and two reads can each catch a different part of the week. Maggie
        # Reilly's Mon/Wed/Fri rows (Nov 10) and its Tue/Thu/Sat rows (Nov 20), The Tipsy Crow's unpriced Fri-Sun and
        # Mon-Thu "Drink Exchange" rows, are halves of one schedule, not an old and a new version
        def kin(a: dict, b: dict) -> bool:
            if _num(a.get("price")) != _num(b.get("price")):
                return False
            ta, tb = _offer_tokens(a), _offer_tokens(b)
            return bool(ta and tb and len(ta & tb) / len(ta | tb) >= 0.5) \
                and _same_page(a, b)

        def split(a: dict) -> bool:
            """The read that wrote `a` (same page, within a day) also wrote a row at its price on other days."""
            da = set(_days(a)) or set(range(7))
            for x in rows:
                if x is a or _num(x.get("price")) != _num(a.get("price")) or not _same_page(x, a) or \
                        (set(_days(x)) or set(range(7))) & da:
                    continue
                gap = _days_between(a.get("last_checked"), x.get("last_checked"))
                if gap is not None and abs(gap) < 1:
                    return True
            return False
        for d in rows:
            if d.get("deal_id") in drop or _num(d.get("price")) is None:
                continue
            dd = set(_days(d)) or set(range(7))
            for g in rows:
                if g is d or g.get("deal_id") in drop or (set(_days(g)) or set(range(7))) & dd or not kin(d, g):
                    continue
                age = _days_between(d.get("last_checked"), g.get("last_checked"))
                if age is not None and age >= STALE_VERSION_D and not split(d) and not split(g):
                    drop.add(d.get("deal_id"))
                    break
    return drop


STALE_VERSION_D = 3      # a same-offer row read this many days after another, from the same page, supersedes its days


def _same_page(a: dict, b: dict) -> bool:
    """The two rows cite one page (evidence URL, scheme and trailing slash ignored)."""
    norm = lambda u: re.sub(r"^https?://(?:www\.)?|/+$", "", str(u or "").lower())  # noqa: E731
    ua = {norm(e.get("url")) for e in a.get("evidence") or () if isinstance(e, dict) and e.get("url")}
    return bool(ua & {norm(e.get("url")) for e in b.get("evidence") or () if isinstance(e, dict) and e.get("url")})


def _days_between(older, newer) -> float | None:
    """Days from `older` to `newer` (ISO times), None when either is unreadable."""
    try:
        a = datetime.fromisoformat(str(older).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(newer).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if (a.tzinfo is None) != (b.tzinfo is None):
        a, b = a.replace(tzinfo=None), b.replace(tzinfo=None)
    return (b - a).total_seconds() / 86400


def _recent(seen_row: dict | None, now: datetime) -> bool:
    """Shown to this client within SEEN_RECENT_H hours."""
    if not seen_row or not seen_row.get("n"):
        return False
    try:
        t = datetime.fromisoformat(str(seen_row.get("last_shown")).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=now.tzinfo)
        return (now - t).total_seconds() < SEEN_RECENT_H * 3600
    except (TypeError, ValueError):
        return True


_TS_MEMO: dict = {}
_TS_MEMO_MAX = 60000


def _time_status_memo(d: dict, venue: dict, now: datetime, ref: datetime | None) -> dict | None:
    """time_status, remembered per (stored version of the deal, venue hours, asked minute, reader's minute). Its
    answer depends on nothing else, and every request in the same minute for the same circle asks it again for the
    same rows (a third of the ranking's CPU). Only for rows read from the graph (they carry `_pk`); the result is
    shared and must not be mutated."""
    pk = d.get("_pk")
    if pk is None:
        return time_status(d, venue, now, ref)
    try:
        hash(pk)                         # already hashable (the read path builds it so): _hashable would return it
    except TypeError:
        pk = _hashable(pk)
    # whole minutes: every request inside one minute gets the answer for hh:mm:00 (and the same key)
    now = now.replace(second=0, microsecond=0)
    wall = now.replace(tzinfo=None)
    rwall = None
    if ref is not None:
        ref = ref.replace(second=0, microsecond=0)
        r = ref.astimezone(now.tzinfo) if ref.tzinfo and now.tzinfo else ref
        rwall = r.replace(tzinfo=None)
    cd = venue.get("closed_days")
    key = (pk, d.get("trust"), d.get("valid_from"), d.get("start_time"), d.get("end_time"), str(d.get("days")), d.get("_wkey"),
           venue.get("venue_id"), venue.get("opening_hours"), venue.get("hours_src"), tuple(cd) if cd else None, wall, rwall)
    hit = _TS_MEMO.get(key, _TS_MEMO)
    if hit is not _TS_MEMO:
        return hit
    out = time_status(d, venue, now, ref)
    if len(_TS_MEMO) >= _TS_MEMO_MAX:
        _TS_MEMO.clear()
    _TS_MEMO[key] = out
    return out


# ---- THE definition of "best" (2026-12-14, docs/DECISIONS.md "What 'best' means, and how the ranking is measured")
# A row's place in an answer is decided in two steps, both here:
#   1. its tier (_score_row.tier_of): the venue the ask named; on now (or starting within SOON_MIN) on a stated
#      schedule within a ten-minute walk with real terms (NOW_NEAR); on now otherwise; shown to this client before;
#      days not listed but hours now; later today; everyday menus; another day; conditional; sign-up rewards; repeats.
#      Then, inside a tier, rank_all.group_of: one person's ask before group offers, the asked kind, direct matches,
#      local before chain, with terms, walkable, independent, the owner's page, a real saving, then 400 m bands.
#   2. inside a group, best_score: the product of the factors below, each 0..1, so a row weak on any one of them
#      cannot be rescued by the others. Every factor is said in the row's `why`.
BEST_FACTORS = (
    ("value", "how good the offer is: the saving against the usual price (value_of)"),
    ("trust", "who says so: the venue's own page 1.0, corroborated 0.92, a third party 0.78 (TRUST_FACTOR)"),
    ("freshness", "how recently the page was read (freshness_factor)"),
    ("time_fit", "on at the asked moment 1.0, starting soon 0.85, later today 0.6-0.4, another day 0.25 (FIT)"),
    ("distance", "0.5 at HALF_M (400 m), falling with distance; chains at CHAIN_HALF_M (distance_factor)"),
    ("intent_fit", "how well it answers the words of the ask (match_detail)"),
    ("novelty", "not shown to this client recently, and not a place already shown on an earlier page"),
)


def best_score(why: dict, cheap: bool = False) -> float:
    """The score of one row inside its tier and group: the product of the BEST_FACTORS in `why` (a factor missing from
    `why` counts 1.0). A "cheap" ask weighs value once more (0.5 + 0.5 x value). Pure; the one place the product is
    taken."""
    score = 1.0
    for k, _ in BEST_FACTORS:
        score *= float(why.get(k, 1.0))
    if cheap:
        score *= 0.5 + 0.5 * float(why.get("value", 1.0))
    return score


def _score_row(d: dict, now: datetime, ref: datetime, intent: dict, ex_full: set, ex_pre: tuple, seen: dict,
               ex_venues: set, ex_brands: set, seen_places: dict, focus: dict, recent_places: set, clock: datetime,
               clock_dp: str | None = None) -> dict | None:
    did = str(d.get("deal_id") or "")
    if (d.get("status") or "active") != "active":
        return None
    excluded = did in ex_full or bool(ex_pre and did.startswith(ex_pre))
    d = with_text_schedule(d)
    d.setdefault("_text_sched", ())          # checked: the helpers below do not look again
    prof = profile(d)
    if prof["never"]:
        return None
    venue = d.get("venue") or {}
    at = _time_status_memo(d, venue, now, ref)
    inside = span_moment(d, venue, now, intent.get("span"), at)
    if inside is not None:                   # (2026-12-22) on at a time the ask covers: judged and worded at that time
        now = inside
        at = _time_status_memo(d, venue, now, ref)
        at = at and {**at, "fit": round(at["fit"] * FIT_WITHIN, 3)}      # after an equal deal on at the asked moment
    if at is None:
        return None
    shown = at.get("shown") or at
    md = match_detail(d, intent, now)
    chain = is_chain_offer(d)
    # a deal at ONE branch of a chain (branch_of; never a bare brand tag): served with `chain: true` like a national
    # offer, never counted as a local deal, and behind independent venues' deals of its group; it keeps its tier (a
    # happy hour at a branch is a real, walk-in deal)
    chain_venue = not chain and bool(branch_of(venue))
    vid = venue.get("venue_id") or venue.get("name")
    bk = d.get("brand_key") or venue.get("brand_key")
    # (2026-11-21, panel v1) a condition is on top of the row's days, never instead of them: Mike's at Venetia's
    # bloody mary "during 1pm Sunday games" (Sun 12:30-4pm) led a Saturday cocktail ask as "only during 1pm Sunday
    # games". On another day it is that day's row (status other_day), its condition still said and still gated
    cond_all = prof["cond"]
    # "military discount", "I'm a teacher": the asker meets the condition "military only". It is still said (`when`)
    met = bool(cond_all) and cond_all.endswith(" only") and \
        bool({*(intent.get("audiences") or ()), *(intent.get("member_of") or ())} & facets(d)["audience"])
    cond = cond_all if not met and at["status"] != "other_day" and at.get("window") != "other" else None
    fit = min(at["fit"], FIT_CONDITIONAL) if cond else at["fit"]
    tk = trust_kind(d)
    nov = novelty_factor(seen.get(did), clock)
    if vid in ex_venues or (bk and bk in ex_brands):
        nov *= EXCLUDED_PLACE
    place_seen = min(seen_places.get(vid, 1.0), seen_places.get(bk, 1.0) if bk else 1.0)
    if place_seen < 1.0 and did not in seen:
        nov *= place_seen
    why = {"value": round(min(1.0, prof["value"]), 2),
           "trust": TRUST_FACTOR.get(tk, 0.5),
           "freshness": round(freshness_factor(d, clock), 2),
           "time_fit": round(fit, 2),
           "distance": round(distance_factor(venue.get("distance_m"), chain), 2),
           "intent_fit": round(md["fit"], 2),
           "novelty": round(nov, 2)}
    score = best_score(why, cheap=bool(intent.get("cheap")))
    when = {"text": shown["text"], "status": shown["status"], "minutes": shown["minutes"]}
    if shown["status"] == "unconfirmed" and at.get("window"):
        # (2026-12-15, random-city eval: Ridge Grill's 4-6pm happy hour, days not listed, asked at 5:30pm CT, was served
        # "listed for another time") where the hours of a days-not-listed row stand on the clock (when_at's `window`)
        # is served with it; it was dropped here, and search._shape then took every "unconfirmed" row for "other"
        when["window"] = at["window"]
    if at.get("holiday"):
        when["holiday"] = at["holiday"]
        if at.get("_standing"):
            when["_standing"] = at["_standing"]   # (review of #79) read and dropped by search._shape
    certainty = at.get("certainty") or "stated"
    cw = (cond_all if cond_all.endswith(" only") else
          f"only {'' if re.match(r'(?:on|during|with|when|for)' + chr(92) + 'b', cond_all, re.I) else 'on '}{cond_all}") \
        if cond_all else None
    if cond:
        when = {"text": cw, "status": "conditional", "minutes": None, "condition": cond, "hedged": True}
    elif cond_all:
        when.update(text=f"{shown['text']}; {cw}", condition=cond_all, **({} if met else {"hedged": True}))
    elif certainty != "stated":
        when["hedged"] = True                # hours or days not listed: `text` says which; never a plain "on now"
    sched = schedule_text(d, venue)
    if sched:
        when["schedule"] = sched
    focused = bool(focus) and (vid in (focus.get("venues") or ()) or (bk and bk == focus.get("brand")))
    status = "conditional" if cond else at["status"]
    third = third_party_only(d, tk)
    termless = not prof["terms"]
    cls = CLASS_CHAIN if chain else CLASS_LOCAL
    # on, but not what this hour is for (the ask named nothing and the clock says breakfast or late night)
    misfit = hour_misfit(d, venue, clock_dp) if at["status"] in ("on_now", "starts_soon") and not cond else None
    seen_deal = _recent(seen.get(did), clock)
    seen_any = seen_deal or vid in recent_places or bool(bk and bk in recent_places)
    dist = venue.get("distance_m") or 0
    # After midnight and before mid-morning most places are shut, and a row that is only "likely on" (hours not
    # listed, only a start, opening hours unknown or contradicted) is a guess (round 5: such rows were #1 at
    # closed venues at 00:30, 01:20 and 08:00). It never leads: it is served in the LATER tier after the next
    # things to start, still worded "likely on ..."
    guess = at["status"] in ("on_now", "starts_soon") and not cond and certainty == "likely" and not focused \
        and now.hour < GUESS_UNTIL_H
    fee = bool(_FEE_PROMO.search(str(d.get("title") or ""))) or str(d.get("channel") or "") == "delivery" \
        or "delivery_only" in prof["gates"]
    # (owner, 2026-11-19) an offer any user of the chain's app or free rewards account gets answers the ask, served
    # with the label; (review of #34) both, said both ways. (2026-11-20, blind s8 test) set here, for every mode and
    # section: best-mode drinks answers and `also` rows had served Noodles & Company's rewards-only drink BOGO and El
    # Pollo Loco's rewards churros with no condition said
    gs = set(prof["gates"]) - ({"kids"} if intent.get("family") else set())       # children are coming: no condition
    gated = bool(prof["signup"] or (cond_all and not met) or fee or gs & (GATED_GATES - OPEN_GATES)
                 or str(d.get("channel") or "") == "delivery")
    app = "app" in gs or str(d.get("channel") or "") == "app"
    # (review of PR #52) said for a gated row too: Chipotle's rewards-members BOGO, tagged "locals" by its reader,
    # was served labelled "locals only" with its rewards account unsaid
    needs = " and ".join(w for w, on in (("the app", app), ("a rewards account", "loyalty" in gs)) if on) or None

    def tier_of(seen_flag: bool) -> int:
        if focused:
            return TIER_FOCUS
        if prof["signup"]:
            return TIER_SIGNUP               # a reward for joining is never an ordinary deal, whatever the ask
        if prof["standing"]:
            return TIER_STANDING
        if cond:
            return TIER_CONDITIONAL
        if status == "unconfirmed":
            # (2026-12-14, real-use eval) a deal whose source names no days but whose hours are now, within a
            # 20-minute walk, is an answer before a sure deal three miles off: it joins the NOW tier (hedged, its
            # time fit still FIT_UNCONFIRMED, after a stated row in its distance band: group_of). Beyond the walk it
            # stays below every deal that is on. On the 3-mile default the old order put "Happy hour 4-6pm" 200 m
            # away (days not listed) under 100+ on-now rows 2-5 km out (Houston, Seattle, Austin, Denver asks)
            if at.get("window") == "now" and dist <= UNCONFIRMED_NEAR_M and not third and not termless:
                return TIER_NOW
            return TIER_UNCONFIRMED if at.get("window") == "now" else TIER_OTHER_DAY
        if status in ("on_now", "starts_soon"):
            if misfit or guess:
                return TIER_LATER            # wine at 8am, a brunch deal at midnight: after everything that fits the hour
            if seen_flag:
                return TIER_SHOWN
            real = cls == CLASS_LOCAL and not termless and not third and prof["value"] >= REAL_DEAL_VALUE
            # (review of #26) an offer that is not the asked kind ("$9 house wine" for "half price wine") is never in
            # the near tier: the asked kind on now comes first, wherever it is in the circle
            return TIER_NOW_NEAR if (certainty == "stated" and real and dist <= WALKABLE_M and not md.get("dtype_miss")) \
                else TIER_NOW
        return TIER_LATER if status == "later_today" else TIER_OTHER_DAY

    def dated_tier(t: int) -> int:
        # (2026-12-21) a menu dated in the past (atlas/past_dated.py) is never in the near tier of sure deals; inside
        # the NOW tier it goes with the days-not-listed rows (group_of). Not lower: most such menus are still in use
        # nor a drinks offer on a family's ask: every food offer that is on goes first
        return TIER_NOW if (d.get("past_dated") or feeds > 1) and t == TIER_NOW_NEAR else t

    feeds = _who.feeds(prof["made"], intent, _drinks_only(prof))
    tier = dated_tier(tier_of(seen_any))
    matched = md["matched"] or focused
    if not matched and md["note"] == "new members only":
        tier = TIER_SIGNUP
    if misfit and not when.get("hedged"):
        when["off_hour"] = misfit
    note = md["note"]
    if fee and not note:
        note = "delivery promo"              # a fee or delivery-only perk: said, so nobody walks over for it
    # "$7 house wine" for "half price wine": said, never passed off. Its own field, beside whatever note the row has
    # (review of #26: a "days not listed" BOGO went out for "50% off sushi" with no word that it was not percent-off)
    t0 = (intent.get("deal_types") or [""])[0]
    dtype_note = f"not {DTYPE_WORD.get(t0, t0)}" if md.get("dtype_miss") else None
    tier0 = tier
    if matched and not focused and (vid in ex_venues or (bk and bk in ex_brands)):
        tier = TIER_REPEAT                   # a place already shown on an earlier page: after every place not yet shown
    return {**d, "score": score, "why": why, "intent_matched": matched, "fits": _who.feeds_say(prof["made"], intent), "_feeds": feeds, "standing": prof["standing"],
            "at_status": status, "certainty": "conditional" if cond else certainty, "rank_tier": tier,
            "_base": score / md["fit"] if md["fit"] else 0.0, "when": when, "end_guessed": _end_guessed(d, shown.get("basis")),
            "categories": list(prof["cats"]), "chain": chain, "chain_venue": chain_venue, "trust_kind": tk, "note": note,
            "dtype_note": dtype_note, "needs": needs, "_gated": gated,
            "_near": md["near"], "_guess": guess and tier == TIER_LATER, "_fee": fee, "_weak": prof["value"] < REAL_DEAL_VALUE,
            # a deal on another dish or kind than the asked one ("a chicken deal, not wing"; was `_kind`): search
            # serves it in `also` only beside an answer, else among the alternatives (2026-11-20)
            "_chainv": chain_venue, "near_miss": bool(md.get("kind")) and not md["matched"], "_narrow": bool(md.get("narrow")),
            "shown_before": seen_deal, "venue_match": md["venue_match"], "terms": not termless, "matched_item": md.get("item"), "matched_dish": md.get("dish"), "match_rel": md.get("rel"),
            "third_party": third, "_vid": vid, "_bk": bk, "_biz": _biz(venue), "_tier0": tier0, "_tier_unseen": dated_tier(tier_of(False)),
            "_cls": cls, "_seen": seen_any, "_excluded": excluded, "_third": third, "_termless": termless,
            "_otoks": _offer_tokens(d), "_dist": dist, "_misses": md["misses"],
            # does the deal fit the hour the clock implies (breakfast time: a morning deal), whenever it runs
            "_fits": hour_misfit(d, venue, clock_dp) is None,
            # (2026-11-21, panel v1) THE who-it-feeds rule, stated once for both rankers and the answer: an offer for a
            # group (profile party: serves_of or the party Dish links) does not fit one person's ask. It follows
            # every one-person answer (rank_find, rank_all) and never leads (search.party_out)
            "_for_group": bool(prof["party"]) and not intent.get("group"),
            # (2026-11-23) the who-it-feeds key both rankers put first: a group ask's table offers before one person's
            # (group_fit 0-2); one person's ask, a group's offer last (1) as above
            "_gfit": group_fit(prof, d, intent)
            if intent.get("group") else (1 if prof["party"] else 0)}


FIT_WITHIN = 0.5


def span_moment(deal: dict, venue: dict, at: datetime, span: tuple | None, st: dict | None) -> datetime | None:
    """The first moment inside the asked stretch of days (intent.span) at which the deal is on, for a deal that is not
    on at `at` (st: its status there); None without a span, or when it is not on in it."""
    if not span or (st and (st["status"] in ("on_now", "starts_soon") or st.get("window") == "now")):
        return None
    a, b = (t.replace(tzinfo=None) for t in span)
    got = open_at(deal, venue, a)
    if got is None or got[0] >= b:
        return None
    s, e = max(got[0], a), got[1]
    same = datetime.combine(s.date(), at.time())     # (an all-day deal is judged at the asked hour, not at midnight)
    return (same if s <= same < min(e, b) else s).replace(tzinfo=at.tzinfo)


def names_a_day(ctx: dict) -> bool:
    """The ask names a day or an hour: `when=`, one in its words, "now", "today", "tonight". "dinner" or "happy hour" alone
    names neither: a page still short is filled with other days' deals (search `days_r`)."""
    q = ctx.get("intent") or {}
    return bool(ctx.get("when_asked") or q.get("when") or q.get("says_now") or q.get("span"))


def names_a_time(ctx: dict) -> bool:
    """The ask says when: `when=` (ctx.when_asked), a day or an hour in its words, a meal or happy hour, or "now",
    "today", "tonight". "tacos" does not: it is asked of any day, and its other-day rows stay on the page, labelled."""
    return names_a_day(ctx) or (ctx.get("intent") or {}).get("daypart_source") == "text"


def off_day(x: dict) -> bool:
    """A scored row that is not on at any point of the asked day from the asked time on: another day's, or one whose
    hours today are over (its days listed or not). A days-not-listed row that may still be on is not one."""
    return x.get("at_status") == "other_day" or \
        (x.get("at_status") == "unconfirmed" and x.get("rank_tier") == TIER_OTHER_DAY)


def _end_guessed(d: dict, basis: str | None) -> bool:
    """No page says when it ends: only a start, or no hours at all (a meal its title names does end with the meal)."""
    return basis in ("allday", "open_end") or basis in ("assumed", "assumed_open") and unlisted_hours(d) == "hours not listed"


def off_label(x: dict, now: datetime) -> str:
    """The label of a filled `off_day` row. One that runs today, whose end is our guess, at a place not known to be shut
    may still be on: its label says that its hours are not listed, not that it is over."""
    if x.get("end_guessed") and now.weekday() in (_days(x) or range(7)) and is_open(x.get("venue"), now) is not False:
        return _plain.OPEN_ENDED
    return "not on for the rest of today"


FAR_M = 16093         # ten miles


def reach_m(deals: list[dict], walk_m: float, radius: float) -> float:
    """How far one goes for a deal here anyway: to the CHAIN_FILL_LOCALS-th local deal around the point, whatever it is for
    (or `radius`, where fewer are known); at least the walk."""
    far = sorted((d.get("venue") or {}).get("distance_m") or 0 for d in deals if _local_count([d]))
    return max(walk_m, far[CHAIN_FILL_LOCALS - 1] if len(far) >= CHAIN_FILL_LOCALS else radius)


def locals_first(rows: list[dict], reach: float) -> list[dict]:
    """(2026-12-26, owner: chain rows fill up) A local row within `reach` stands above every chain row it answers the ask as
    closely as (`_ask_key`: the ranking's own order without distance and who offers it). Nothing else moves."""
    out, rest = [], rows
    while (i := next((i for i, x in enumerate(rest) if chain_key(x)), None)) is not None:
        up = [x for x in rest[i:] if not chain_key(x) and x["_dist"] <= reach and x["_ask_key"] <= rest[i]["_ask_key"]]
        moved = {id(x) for x in up}
        out += rest[:i] + up + [rest[i]]
        rest = [x for x in rest[i + 1:] if id(x) not in moved]
    return out + rest


def near_first(rows: list[dict]) -> list[dict]:
    """(2026-12-25) No row over ten miles away stands above a nearer one usable that day: a family pizza offer 17 miles
    out stood over a pizza place at 7. Such rows move to just after the last nearer usable row; the rest keep their
    order. The callers leave it out where the ask names a place, a chain or a distance."""
    dist = lambda x: x.get("_dist") or (x.get("venue") or {}).get("distance_m") or 0  # noqa: E731
    usable = lambda x: x.get("at_status") != "conditional" and not off_day(x) and x.get("rank_tier") not in (  # noqa: E731
        TIER_SIGNUP, TIER_REPEAT) and x.get("group") not in ("another_day", "gated", "menu_price")
    far = [dist(x) > FAR_M for x in rows]
    end = max((i + 1 for i, x in enumerate(rows) if not far[i] and usable(x)), default=0)
    if not any(far[:end]):
        return rows
    return [x for x, f in zip(rows[:end], far) if not f] + [x for x, f in zip(rows[:end], far) if f] + rows[end:]


def rank_all(deals: list[dict], ctx: dict | None = None) -> dict:
    """Score, filter, order and diversify ONCE. Nothing here depends on `limit`: callers take a prefix.

    deals: deals rows (dicts), each with 'venue' (venue row + distance_m; brand deals already attached) and
      optionally 'tags' ({dim: [values]}) and 'evidence' (rows, for the trust kind). Value is computed here
      (profile / value_of; the stored column is not read). Unknown tags are ignored.
    ctx: now (aware local datetime the ask is ABOUT; default: datetime.now()), ref_now (the reader's actual clock;
      default = now), intent (intent.parse output or None), exclude (deal ids or id prefixes of >= 8 chars: dropped),
      exclude_venues / exclude_brands (places whose deals were already shown: their other deals go last, so
      "different ones" means different places), seen ({deal_id: {"n", "last_shown"}}: what this client was shown),
      seen_places ({venue_id or brand_key: factor}), focus ({"venues": set of venue ids, "brand": key}: the venue
      the ask named; its deals come first, up to FOCUS_MAX), paging (default: exclude is non-empty).

    Returns {"deals", "chains", "also", "skipped", "total", "matched_total", "local_now", "local_any"}.
    `deals` is ordered by rank_tier, then (inside a tier) class, then score. One deal per venue (map entries that
    are one business under two names count as one venue), one per brand. Tiers:
      0 FOCUS        the venue the ask named
      1 NOW_NEAR     on now (or starting within 90 minutes) on a STATED schedule, within WALKABLE_M, a local deal
                     the owner's page backs (not third-party-only) worth REAL_DEAL_VALUE or more. Distance
                     dominates the score here
      2 NOW          on now, but weaker: farther than WALKABLE_M, or "likely on" (hours not listed / only a start),
                     or reported by a third party only (these by score); then national chain offers; then rows
                     that state no terms
      3 SHOWN        on now, but this client was shown the deal (or another at the same place) within
                     SEEN_RECENT_H: after every on-now deal that is new to them; `shown_before` marks the deal
      4 UNCONFIRMED  the source names no days and the hours fit the clock: "4-7pm, days not listed; check before
                     you go". Never above a deal whose schedule is stated and on
      5 LATER        later that day
      6 STANDING     everyday value menus
      7 OTHER_DAY    another day (and days-unlisted deals whose hours are not now)
      8 CONDITIONAL  runs only when something else is true (a home game, a ticket, a restricted audience such as
                     service-industry night): the lowest ordinary tier; `when.condition` says what
      9 SIGNUP       sign-up rewards that name the asked item, only when nothing else matched
      10 REPEAT      later pages only: further deals of places already listed, and chain offers left over from
                     tiers the pages have already passed
    First page (no exclude) is a PREFIX of that order, cut at the first row a fill rule refuses: UNCONFIRMED and
      LATER rows only while the list is shorter than TODAY_TO, CONDITIONAL shorter than FILL_TO, STANDING
      shorter than SHORT, OTHER_DAY only when nothing is on or coming today (up to SHORT), SIGNUP only an empty
      list. When the ask named a daypart ("happy hour" at 8pm) LATER is not capped, nor is OTHER_DAY when nothing is
      on or coming that day. Else another day's rows are returned apart (`other_day`; `days`: all of them), never in `deals`: search fills
      a short page with them when the ask names no day. Later pages continue from the cut, so the tier never goes back up from
      one page to the next (rows of a tier the pages have passed are served last, as REPEAT).
    National chain offers: never tier 1; in a tier they follow the local deals; at most CHAINS_IN_FIRST in the
      first CHAIN_WINDOW rows (then one per CHAIN_EVERY). The rest go to `chains` (at most CHAINS_MAX, one per
      brand), never padding `deals`, except a sparse area's fill (chain_room: up to CHAIN_FILL_TO rows, one per chain).
    Variety: when the ask named nothing, a category that already outnumbers the others in the list so far costs the
      next deal of it 15% per extra row (why.variety).
    Scores never rise down the list inside a tier: a row placed after a higher class is capped at the score above
      it (why.below says which class it follows).
    also: when the ask is specific, up to ALSO_MAX deals that do NOT match it: first those that are the thing asked
      for but state no price for it (note "price not listed"), then strong deals on now.
    skipped: rows that raised while being scored (never fails the request; a debug counter).
    Each returned row has: score, why, rank_tier, when {text, status, minutes[, schedule][, condition][, hedged]},
      at_status, certainty, categories, chain, trust_kind, note, intent_matched, standing, shown_before,
      venue_match, terms."""
    ctx = ctx or {}
    now = ctx.get("now") or datetime.now().astimezone()
    ref = ctx.get("ref_now") or now
    intent = ctx.get("intent") or {}
    exclude = [str(x) for x in (ctx.get("exclude") or []) if x]
    ex_full = {x for x in exclude if len(x) >= 16}
    ex_pre = tuple(x for x in exclude if 8 <= len(x) < 16)
    seen = ctx.get("seen") or {}
    ex_venues, ex_brands = set(ctx.get("exclude_venues") or ()), set(ctx.get("exclude_brands") or ())
    seen_places = ctx.get("seen_places") or {}
    focus = ctx.get("focus") or {}
    paging = bool(exclude) if ctx.get("paging") is None else bool(ctx.get("paging"))
    is_specific = specific(intent)
    daypart_ask = bool(intent.get("dayparts")) and intent.get("daypart_source") != "clock"
    drinks_ask = (daypart_ask and "happy_hour" in (intent.get("dayparts") or [])) or \
        "drinks" in (intent.get("categories") or [])
    # round 10: "late night food" (the late-night daypart in the words, food or nothing else named): cheap food at
    # places open then is part of the answer. Everyday food prices (never menu prices, never in no-words answers)
    # follow every real deal, at most LATE_EVERYDAY_MAX, each labelled "everyday price: ..."
    late_food = late_food_ask(intent)

    # places of deals this client was shown within the day: their other deals give way too
    recent_places: set = set()
    if seen:
        for d in deals:
            if _recent(seen.get(str(d.get("deal_id") or "")), ref):
                v = d.get("venue") or {}
                recent_places.add(v.get("venue_id") or v.get("name"))
                bk = d.get("brand_key") or v.get("brand_key")
                if bk:
                    recent_places.add(bk)
        recent_places.discard(None)

    clock_dp = (intent.get("dayparts") or [None])[0] if intent.get("daypart_source") == "clock" else None
    try:
        superseded = _superseded(deals)
    except Exception:  # noqa: BLE001
        superseded = set()
    scored, shown_rows, skipped = [], [], 0
    withheld: list = []                      # (m67) everyday rows this ask does not get (debug.withheld)
    withheld_meal: list = []                 # (v10) ... of them, meal-menu lines (rank.meal_menu)
    skip_reasons: Counter = Counter()
    for d in deals:
        try:
            if d.get("deal_id") in superseded or menu_price_of(d):
                continue                     # (a menu price is what a thing costs, not a deal: find mode only, round 9)
            if everyday_withheld(d, intent):
                withheld.append(d.get("deal_id"))
                if meal_menu(d):
                    withheld_meal.append(d.get("deal_id"))
                continue                     # (m67) an everyday menu price is no answer to "deals" / "specials"
            if late_food and _basis(d) & {"days_unstated", "hours_unstated"} and everyday_of(d, profile(d)):
                # (round 10, as rank_find does) an everyday price holds whenever the place is open
                tags = _tags(d)
                d = {**d, "tags": {**tags, "basis": [v for v in _jlist(tags.get("basis"))
                                                     if str(v).lower() not in ("days_unstated", "hours_unstated")]}}
                d.pop("_pk", None)
            row = _score_row(d, now, ref, intent, ex_full, ex_pre, seen, ex_venues, ex_brands, seen_places, focus,
                             recent_places, ref, clock_dp)
        except Exception as e:  # noqa: BLE001 - one bad venue or deal row must never fail the request
            skipped += 1
            _skip(d, e, "rank_all", skip_reasons)          # counted by cause and logged (review of PR #52)
            continue
        if row is None:
            continue
        (shown_rows if row["_excluded"] else scored).append(row)

    pool = [x for x in scored if x["intent_matched"]]
    # sign-up rewards: their own last tier, whether the ask named nothing (matched) or named the item (not matched)
    signup = [x for x in scored if x["rank_tier"] == TIER_SIGNUP and (x["intent_matched"] or x["note"] == "new members only")]
    locals_now = [x for x in pool if not x["chain"] and not x["chain_venue"] and x["rank_tier"] in ON_TIERS]

    # later pages: the tier the earlier pages reached. What is left of a tier above it (chain offers the cap held
    # back) is served last, so the order never goes back up; a business already shown under another name is a repeat
    if paging:
        floor = max((x["_tier_unseen"] for x in shown_rows if x["intent_matched"] and not x["chain"]
                     and x["_tier_unseen"] not in (TIER_FOCUS, TIER_SIGNUP, TIER_REPEAT)), default=0)
        shown_biz = [x["_biz"] for x in shown_rows if x["intent_matched"]]
        for x in pool:
            if x["rank_tier"] in (TIER_FOCUS, TIER_REPEAT):
                continue
            if x["rank_tier"] < floor or any(same_business(x["_biz"], b) for b in shown_biz):
                x["why"]["repeat_of_tier"] = x["rank_tier"]
                x["rank_tier"] = TIER_REPEAT

    key = lambda x: (-x["score"], (x.get("venue") or {}).get("distance_m") or 0, str(x.get("deal_id")))  # noqa: E731
    full: list[dict] = []
    deferred_chains: list[dict] = []
    venues_used: dict = {}
    brands_used: set = set()
    chain_n = 0

    placed = _SameIndex()                # `full` indexed: one row per business (the map sometimes has the same bar
                                         # twice), one row per offer; same answers as a scan of `full`

    def eligible(x) -> bool:
        if x["rank_tier"] == TIER_FOCUS:
            if venues_used.get(x["_vid"], 0) >= FOCUS_MAX:
                return False
            hit = placed.any_offer(x, other_venues=True)
            if hit is None:
                hit = any(same_offer(x, y) for y in full if y["_vid"] != x["_vid"])
            return not hit
        if x["_vid"] in venues_used or (x["_bk"] and x["_bk"] in brands_used) or placed.any_business(x["_biz"]):
            return False
        hit = placed.any_offer(x)
        if hit is None:
            hit = any(same_offer(x, y) for y in full)
        return not hit

    def group_of(x) -> tuple:
        # inside a tier, before the score: new to this client first (tiers below the on-now ones; those have
        # TIER_SHOWN); direct matches before venue matches; local before chain; then, except in NOW_NEAR (all
        # walkable, owner-confirmed, with terms: its score lets distance dominate), walkable before farther, the
        # owner's own page before third-party-only, rows with terms before rows without, and distance bands of
        # BAND_M: a deal 300 m away never sits below one 900 m away in the same tier
        first = 1 if x["_seen"] and x["rank_tier"] not in ON_TIERS else 0
        if ON_NOW_FIRST and x["rank_tier"] in ON_TIERS and x.get("at_status") == "starts_soon":
            # (review of #79) inside the on-now tiers a window that has not started yet follows every row that is on:
            # an agent asked "what's on now" leads with what is on (a parser row starting in 35 minutes outranked a
            # walkable happy hour on now). After the asked kind and the group fit, before everything else.
            first = 1
        if x["_guess"]:
            first = 3                                        # a guess at this hour: after what starts later today
        # (review of #26) the asked kind of deal before other offers on the asked thing ("half price wine")
        # (2026-11-21) an offer for a group follows every one-person row of its tier on one person's ask (_for_group)
        # (2026-12-04) the asked dish itself before its parent's offers ("beer (asked for IPA)", dish_fit distance -1)
        head = (x["_gfit"], 1 if x.get("dtype_note") else 0, first,
                2 if x["venue_match"] else 1 if (x.get("matched_dish") or {}).get("distance") == -1 else 0,
                x["_cls"])
        if x["rank_tier"] in (TIER_NOW_NEAR, TIER_FOCUS):
            return head + (1 if x["_termless"] else 0, 0, 0, 0, 0, 0)
        far = 1 if x["_dist"] > WALKABLE_M else 0
        band = min(BAND_MAX, int(x["_dist"] // BAND_M))
        if x["_cls"] == CLASS_CHAIN:     # chain offers: the brand's own page before a third-party report, then nearer
            return head + (1 if x["_termless"] else 0, 1 if x["_third"] else 0, far, band, 0, 0)
        # local rows: with terms; walkable; independent venues before a chain's branch; the owner's page before
        # third parties; a real saving before a weak one ("$17 sandwich", "$1 off"); then nearer
        # (2026-12-14) within a 20-minute walk a stated deal before a days-not-listed one, and both before any deal
        # beyond that walk (UNCONFIRMED_NEAR_M; only days-not-listed rows this close are in this tier)
        ring = 1 if x["_dist"] > UNCONFIRMED_NEAR_M else 0
        return head + (1 if x["_termless"] or x["_fee"] else 0, ring,
                       1 if x.get("at_status") == "unconfirmed" or x.get("past_dated") else 0,
                       far, 1 if x["_chainv"] else 0, 1 if x["_third"] else 0, 1 if x["_weak"] else 0, band)

    _GROUP_WORDS = ("offers for a family" if intent.get("family") else "offers that feed a group" if intent.get("group") else "offers for one person",
                    "deals of the asked kind", "deals new to you", "direct matches", "local deals",
                    "deals that state terms", "deals within a 20-minute walk", "deals whose days are listed", "deals within a ten-minute walk",
                    "deals at independent venues", "deals confirmed on the venue's own site", "deals with a real saving",
                    "nearer deals")
    _CHAIN_WORDS = _GROUP_WORDS[:6] + ("offers confirmed on the brand's own site", "nearer offers", "nearer offers",
                                       "nearer offers", "nearer offers")
    # (2026-11-19, seed 6) A client that was shown everything that is on gets those deals again first, marked
    # shown_before (TIER_SHOWN), then what starts later today as usual. Pulling never-shown later-today and other-day
    # rows ahead of them ("Nothing new is on right now. New for later: ...") read as "nothing is on" while the rows
    # below were on at the asked time (Seattle happy hour), and put another day's row at the head of a drinks answer.

    for tier in range(TIER_REPEAT):
        tier_rows = [x for x in (signup if tier == TIER_SIGNUP else pool) if x["rank_tier"] == tier]
        if not tier_rows:
            continue
        cat_n: dict[str, int] = {}
        picked = 0
        last = None                      # score of the row above, in this tier: scores never rise down the list
        gk = [group_of(x) for x in tier_rows]           # once a row (nothing it reads changes in this loop)
        groups = sorted(set(gk))
        for gi, g in enumerate(groups):
            rows = sorted((x for x, k in zip(tier_rows, gk) if k == g), key=key)
            queues: dict[str, list] = {}
            for x in rows:
                queues.setdefault(x["categories"][0] if x["categories"] else "food", []).append(x)
            heads = {c: 0 for c in queues}
            while True:
                best = None
                for c, q in queues.items():
                    i = heads[c]
                    while i < len(q) and not eligible(q[i]):
                        i += 1
                    heads[c] = i
                    if i >= len(q):
                        continue
                    x = q[i]
                    pen = 1.0
                    if not is_specific and tier != TIER_FOCUS:
                        excess = cat_n.get(c, 0) - (picked - cat_n.get(c, 0)) - 1
                        if excess > 0:
                            pen = 0.85 ** excess
                    adj = x["score"] * pen
                    cand = (-adj, key(x), c, pen)
                    if best is None or cand[:2] < best[:2]:
                        best = cand
                if best is None:
                    break
                c, pen = best[2], best[3]
                x = queues[c][heads[c]]
                heads[c] += 1
                if x["chain"] and tier != TIER_FOCUS:
                    pos = len(full)
                    allowed = CHAINS_IN_FIRST + max(0, (pos - (CHAIN_WINDOW - CHAIN_EVERY)) // CHAIN_EVERY)
                    # a national offer only a third party reports (the $4 breakfast meal one deals blog lists), or
                    # a delivery-fee promo, is a chain OPTION: served under `chains`, never a row of `deals`
                    if chain_n >= allowed or x["_third"] or x["_fee"] or (drinks_ask and not profile(x)["alcohol"]):
                        deferred_chains.append(x)
                        continue
                    chain_n += 1
                shown = x["score"] * pen
                if pen < 1.0 and x["score"]:
                    x["why"]["variety"] = round(pen, 2)
                if last is not None and shown > last:
                    shown = last             # a lower class, or the variety factor easing: keep the order honest
                if g != groups[0]:           # why this row follows rows with a lower score factor product
                    words = _CHAIN_WORDS if x["_cls"] == CLASS_CHAIN and groups[0][3] == CLASS_CHAIN else _GROUP_WORDS
                    i0 = next((i for i in range(len(g)) if g[i] != groups[0][i]), None)
                    x["why"]["below"] = "deals on now (this one has not started yet)" if (
                        i0 == 2 and tier in ON_TIERS and x.get("at_status") == "starts_soon") else \
                        words[i0] if i0 is not None else "the rows above"
                if x["_guess"]:
                    x["why"]["below"] = "what starts later today (at this hour a 'likely on' row is a guess)"
                x["score"] = shown
                last = shown
                full.append(x)
                placed.add(x)
                venues_used[x["_vid"]] = venues_used.get(x["_vid"], 0) + 1
                if x["_bk"] and tier != TIER_FOCUS:
                    brands_used.add(x["_bk"])
                cat_n[c] = cat_n.get(c, 0) + 1
                picked += 1

    # guesses (see _score_row): the next GUESS_AFTER things to start lead, then the rows that may be on, then the
    # rest of later today. All one tier, so the order never goes back up; scores are capped so they never rise
    seg = [i for i, x in enumerate(full) if x["rank_tier"] == TIER_LATER]
    if seg and any(full[i]["_guess"] for i in seg):
        rows = [full[i] for i in seg]
        later = [x for x in rows if not x["_guess"]]
        order = later[:GUESS_AFTER] + [x for x in rows if x["_guess"]] + later[GUESS_AFTER:]
        cap = None
        for x in order:
            if cap is not None and x["score"] > cap:
                x["score"] = cap
            cap = x["score"]
        full[seg[0]:seg[-1] + 1] = order

    out: list[dict] = []
    # first page: another day's rows wait here (docs/DECISIONS.md "Another day's deals are not part of the answer")
    other_day: list[dict] = []
    # a sign-up reward is served only when nothing else answers the ask: on a later page that means nothing else
    # was shown on the earlier ones either (round 5: a tier-9 rewards row followed tier-10 rows)
    others = any(x["rank_tier"] != TIER_SIGNUP for x in pool) or \
        any(x["intent_matched"] and x["_tier_unseen"] != TIER_SIGNUP for x in shown_rows)
    if paging:
        out = [x for x in full if x["rank_tier"] != TIER_SIGNUP or not others]
        # every place has had its turn: the other deals of places already listed, and what the earlier pages left
        # behind, fill the page (never a one-row page while more is known), as their own last tier
        listed = {id(x) for x in full} | {id(x) for x in deferred_chains}
        more = sorted((x for x in pool if id(x) not in listed and (x["_tier0"] != TIER_SIGNUP or not others)),
                      key=lambda x: (x["_tier0"], key(x)))
        last = out[-1]["score"] if out and out[-1]["rank_tier"] == TIER_REPEAT else None
        for x in more:
            x["why"].setdefault("repeat_of_tier", x["_tier0"])
            x["rank_tier"] = TIER_REPEAT
            if last is not None and x["score"] > last:
                x["score"] = last
            last = x["score"]
            out.append(x)
    else:
        today_rows = 0
        late_n = 0
        for x in full:                   # a prefix of `full`: stop at the first row a fill rule refuses
            t, pos = x["rank_tier"], len(out)
            if clock_dp == "breakfast" and not is_specific and not x["_fits"] and \
                    t in (TIER_UNCONFIRMED, TIER_LATER, TIER_OTHER_DAY, TIER_STANDING, TIER_CONDITIONAL):
                # breakfast time: the list is not padded with lunch specials, wine or a taco night. They are
                # offered (at most SHORT) only when not one morning deal is known
                if any(y["_fits"] for y in out) or pos >= SHORT:
                    continue
            if late_food and t == TIER_STANDING:
                if late_n < LATE_EVERYDAY_MAX and late_everyday_ok(x):
                    x["label"] = everyday_label(x, profile(x), _label_intent(x), "everyday price")
                    out.append(x)
                    late_n += 1
                continue                 # (the next tiers still follow: they are not cut by a skipped row)
            if late_food and t > TIER_STANDING:
                # (round 11, owner's decision) "late night food": real deals on then / soon, then the cheap food open
                # then, then stop. Another day's deals (and conditional / sign-up rows after them) are not listed;
                # round 10's `continue` above had let them through
                break
            if (t == TIER_UNCONFIRMED and pos >= TODAY_TO) or \
                    (t == TIER_LATER and pos >= TODAY_TO and not daypart_ask) or \
                    (t == TIER_STANDING and pos >= SHORT) or \
                    (t == TIER_OTHER_DAY and not daypart_ask and (today_rows or pos >= SHORT)) or \
                    (t == TIER_CONDITIONAL and pos + len(other_day) >= FILL_TO) or \
                    (t == TIER_SIGNUP and pos + len(other_day) > 0):
                break
            if t == TIER_OTHER_DAY:
                other_day.append(x)      # placed below: beside the answer, or as "coming up" when nothing is on
                continue
            out.append(x)
            if t in TODAY_TIERS or t == TIER_FOCUS:
                today_rows += 1

    # THE chain rule (chain_gate) over the first page: `deals`, then the `chains` options, together
    # (2026-12-20) a sparse area's fill (chain_room): chain rows on at the asked time that answer the ask fill the
    # slots the local rows leave, up to CHAIN_FILL_TO rows, one per chain, each in its own tier after that tier's rows
    # (2026-12-22) a chain happy hour with no hours for this branch is offered apart (search `hh_alts`): it takes no slot
    hh_vary = [] if paging else [x for x in out + deferred_chains if x.get("hh_alt") and x["rank_tier"] != TIER_FOCUS]
    if hh_vary:
        out, deferred_chains = ([x for x in xs if not any(x is y for y in hh_vary)] for xs in (out, deferred_chains))
    room = 0 if paging else chain_room({**ctx, "paging": paging}, sum(1 for x in out if chain_key(x) is None))

    def fills(x: dict) -> bool:
        return x["rank_tier"] in (TIER_NOW_NEAR, TIER_NOW) and fill_ok(x) and \
            (x["intent_matched"] or not is_specific) and not (drinks_ask and not profile(x)["alcohol"])
    chain_ok = (lambda x, *a, **k: True) if paging else chain_gate(lift=not _local_count(deals), room=room)
    out = [x for x in out if chain_ok(x, fill=fills(x))]
    if room:
        used_v = {x["_vid"] for x in out}
        # in tier order, then nearer (400 m bands, uncapped: Dave & Buster's 7 km out had beaten Sonic at 1.7 km on
        # score), then the score
        for x in sorted(deferred_chains, key=lambda x: (x["rank_tier"], int(x["_dist"] // BAND_M), -x["score"])):
            if x["_vid"] in used_v or not fills(x) or not chain_ok(x, fill=True):
                continue
            pos = max((i + 1 for i, y in enumerate(out) if y["rank_tier"] <= x["rank_tier"]), default=0)
            above = out[pos - 1] if pos else None
            if above is not None and above["rank_tier"] == x["rank_tier"]:
                if x["score"] > above["score"]:
                    x["score"] = above["score"]      # scores never rise down the list inside a tier
                if above["_cls"] != CLASS_CHAIN:
                    x["why"]["below"] = "local deals"
            x["why"]["chain_fill"] = True
            out.insert(pos, x)
            used_v.add(x["_vid"])
        deferred_chains = [x for x in deferred_chains if not x["why"].get("chain_fill")]
    if other_day and not any(x["rank_tier"] in TODAY_TIERS or x["rank_tier"] == TIER_FOCUS for x in out):
        # nothing is on that day: they are what is coming up (search words and labels them so). In tier order still
        i = next((i for i, x in enumerate(out) if x["rank_tier"] > TIER_OTHER_DAY), len(out))
        out[i:i], other_day = other_day, []
    # chain deals on then that are not the asked happy hour: search lists them last, labelled, when the page is short
    chain_other: list[dict] = []
    if not paging and daypart_ask and set(intent.get("dayparts") or ()) == {"happy_hour"} and not any(
            intent.get(k) for k in ("items", "cuisines", "categories", "max_price", "deal_types", "channels", "audiences", "exclude")):
        taken = {x["_bk"] for x in out + deferred_chains if x["_bk"]}
        for x in sorted((x for x in scored if not x["intent_matched"] and is_chain_offer(x) and fill_ok(x)
                         and x["at_status"] == "on_now" and x["certainty"] != "unconfirmed" and not x["_excluded"]),
                        key=lambda x: (int(x["_dist"] // BAND_M), -x["score"], str(x.get("deal_id")))):
            if x["_bk"] not in taken:
                taken.add(x["_bk"])
                chain_other.append(x)
        chain_other = chain_other[:CHAIN_FILL_TO]
    chains: list[dict] = []
    seen_chains: list[dict] = []
    shown_brands = {x["_bk"] for x in out if x["_bk"]}
    for x in sorted(deferred_chains, key=lambda x: (x["rank_tier"], key(x))):
        if len(chains) >= CHAINS_MAX:
            break
        if x["_bk"] in shown_brands or (not paging and x["rank_tier"] not in TODAY_TIERS):
            continue
        if not paging and drinks_ask and not profile(x)["alcohol"]:
            continue                     # (2026-11-18) a happy-hour or drinks ask is not answered with a pizza
        if not paging and x["_seen"]:
            seen_chains.append(x)        # ... and a chain option this client was just shown is offered again only
            continue                     # when nothing else is left (as in find mode)
        if not chain_ok(x):
            continue
        chains.append(x)
        shown_brands.add(x["_bk"])
    if not out and not chains and seen_chains and chain_ok(seen_chains[0]):
        chains.append(seen_chains[0])

    also: list[dict] = []
    if is_specific:
        used_v = {x["_vid"] for x in out + chains}
        used_b = {x["_bk"] for x in out + chains if x["_bk"]}
        near = sorted((x for x in scored if not x["intent_matched"] and x["_near"] and x["rank_tier"] in TODAY_TIERS
                       and (x["note"] == "price not listed" or x["near_miss"])),
                      key=lambda x: (1 if x["near_miss"] else 0, key(x)))
        rest = sorted((x for x in scored if not x["intent_matched"] and not x["_near"] and x["rank_tier"] in (TIER_NOW_NEAR, TIER_NOW)
                       and x["_cls"] == CLASS_LOCAL and x["certainty"] == "stated" and x["_base"] >= ALSO_MIN_SCORE),
                      key=lambda x: (-x["_base"], str(x.get("deal_id"))))
        for x in near + rest:
            if len(also) >= ALSO_MAX:
                break
            if x["_vid"] in used_v or (x["_bk"] and x["_bk"] in used_b) or not chain_ok(x):
                continue                 # (THE chain rule counts `also` too: one answer, at most 2 chain rows)
            also.append(x)
            used_v.add(x["_vid"])
            if x["_bk"]:
                used_b.add(x["_bk"])
    for x in out + chains if is_specific else ():
        if x["rank_tier"] == TIER_STANDING and not x.get("label"):
            # (2026-11-19, seed 6) an everyday price in a best-mode answer to an ask says so, as find mode's rows do
            # (no-words answers stay unlabelled, round 10)
            x["label"] = everyday_label(x, profile(x), _label_intent(x), "everyday price")
    days = [] if paging else [x for x in full if off_day(x)]       # all of them, for a page that is short (search `days_r`)
    for x in out + chains + also + other_day + chain_other + hh_vary + days:
        x["score"] = round(x["score"], 4)
        for k in ("_narrow", "_base", "_near", "_vid", "_bk", "_biz", "_tier0", "_tier_unseen", "_cls", "_seen", "_excluded", "_pk",
                  "_text_sched", "_third", "_termless", "_otoks", "_dist", "_misses", "_fits", "_fee", "_weak", "_chainv", "_guess", "_gated"):
            x.pop(k, None)
    return {"deals": out, "chains": chains, "also": also, "other_day": other_day, "days": days, "chain_other": chain_other, "hh_vary": hh_vary, "skipped": skipped, "skip_reasons": dict(skip_reasons), "withheld": withheld, "withheld_meal": withheld_meal, "total": len(full),
            # (2026-12-14) every scored row that fits the ask, placed or not (one row a place on a first page): the
            # same place's other offers for search.also_here
            "pool": pool,
            # what `next` can still reach: sign-up rewards only count when they are all there is
            "matched_total": len([x for x in pool if x["rank_tier"] != TIER_SIGNUP]) or len(signup),
            "local_on": sum(1 for x in scored if not x["chain"] and not x["chain_venue"] and x["at_status"] in ("on_now", "starts_soon")),
            "local_now": len({(x.get("venue") or {}).get("venue_id") for x in locals_now}),
            # local = an independent venue's deal: neither a national offer nor a deal at a chain's branch
            "local_any": sum(1 for x in pool if not x["chain"] and not x["chain_venue"]),
            "local_known": sum(1 for x in scored + shown_rows if not x["chain"] and not x["chain_venue"]),
            # local deals among those that answer the ask which are on (or about to be) at the asked time
            "local_on_matched": sum(1 for x in pool if not x["chain"] and not x["chain_venue"]
                                    and x["at_status"] in ("on_now", "starts_soon"))}


def late_food_ask(intent: dict | None) -> bool:
    """(round 10) "late night food", "late night eats", "late night": the late-night daypart named in the words, and
    nothing but food (or nothing) beside it."""
    i = intent or {}
    return i.get("daypart_source") == "text" and "late_night" in (i.get("dayparts") or []) and \
        not i.get("items") and not i.get("cuisines") and not (set(i.get("categories") or []) - {"food"})


def _label_intent(x: dict) -> dict:
    """(round 10) An intent that names the row's own family, so its label names the item ("everyday price: $1.50
    slice", "$15 for 4 tacos"); {} when the row has no family the ask words know."""
    fams = [str(f).lower() for f in _jlist(_tags(x).get("family"))]
    if "slice" in fams:
        return {"items": ["pizza"], "by_slice": True}
    return next(({"items": [f]} for f in _onto.valid("item", fams) + sorted(facets(x)["item"])
                 if _onto.entry("item", f).get("family")), {})


def late_everyday_ok(x: dict) -> bool:
    """(round 10) A row for "late night food" after the real deals: an everyday food price (one menu line or a value
    menu, basis everyday_value / value menu; never a menu price) at a place open then by its stated hours (status
    on now, not "likely"), about food (no alcohol, not a sweet or a coffee alone, not a side)."""
    prof = profile(x)
    b = _basis(x)
    if menu_price_of(x) or not (b & EVERYDAY_BASIS or prof["standing"]) or _days(x) or x.get("start_time"):
        return False
    if x.get("at_status") not in ("on_now", "starts_soon") or x.get("certainty") != "stated":
        return False
    title = str(x.get("title") or "")
    if prof["alcohol"] or "food" not in prof["kinds"] or _SIDE_DISH.search(title) or prof["signup"] or \
            prof["with_purchase"] or prof["party"] or _UPSELL.search(title) or \
            re.search(r"\bwith (?:a|an|any|your|every) [\w ]{0,24}(?:order|purchase|entr[eé]e|meal)\b", title, re.I):
        return False                      # (an add-on with an order, a family meal: not cheap food for one)
    p, known = _price_for_ask(prof, {}, [])
    return not known or p <= CHEAP_CAP + 1e-9


def rank_split(deals: list[dict], ctx: dict | None = None) -> tuple[list[dict], list[dict]]:
    """(the first ctx['limit'] (default 10) rows of rank_all's `deals`, its `also`)."""
    r = rank_all(deals, ctx)
    return r["deals"][: int((ctx or {}).get("limit") or 8)], r["also"]


def rank(deals: list[dict], ctx: dict | None = None) -> list[dict]:
    """rank_split without the `also` list: the deals that answer the ask, best first."""
    return rank_split(deals, ctx)[0]


# ---------------------------------------------------------------- find mode: "what, near me" (round 7)
#
# "burritos near me", "pizza", "coffee", "something quick for lunch", "delivery deal": the person wants a LIST of
# usable answers to one question, not the one best deal right now. rank_find scores every row with the same
# _score_row (time, trust, value, distance, novelty), then serves labelled groups, best first:
#   match_now    the asked thing (item, cuisine, meal, category, channel), on now (or on then), with concrete terms;
#                time-limited specials (a stated day or hour window, or basis time_limited / special_price /
#                lunch_special) belong here, never under everyday (round 8);
#   everyday     a standing price on it with no window: a value menu, an everyday staple (basis everyday_value /
#                standing_value_menu, or the wording): "everyday price: $1.50 slice", not "deal";
#   match_later  ... starting later today (starts_soon first);
#   venue_match  another FOOD deal at a place that serves the asked thing (its name, map cuisine or brand), on today;
#   another_day  the asked thing on another day (the next times it runs);
#   walk_in      a channel ask only ("delivery deal"): food deals that state no such terms, walk-in;
#   gated        app / rewards / delivery-only / card / members offers, sign-ups (last) and conditional ones, with
#                the condition as the label. Shown when the ask names a channel (then an app or delivery offer that
#                fits it is an ordinary match), or to reach FIND_LIMIT rows; never above an ungated row.
#   farther      rows of match_now / everyday / match_later beyond ctx["near_m"] (1.2 km in a dense area, round 8):
#                after every nearby row that answers the ask, only to reach FIND_LIMIT rows; ahead of another day's
#                rows, walk-in and gated rows (2026-11-19); when nothing nearby fits, never hidden as seen.
# Chains are ordinary rows, not set apart, under THE chain rule (chain_gate: at most CHAIN_ROWS_MAX on the page, one
# per chain). National offers only a third party reports stay labelled and follow the confirmed rows of their group.
# Nothing unrelated is ever added to reach the count.

FIND_LIMIT = 15             # default page of a find ask; the fill rules count to this, never to `limit` (prefix rule)
FIND_HALF_M = 600.0         # distance factor in find mode: 0.5 at 600 m (a burrito 1 km away is still a burrito)
FIND_EVERYDAY_MAX = 6       # first page: everyday prices, while later groups need the room (round 9: else no cap)
FIND_MENU_MAX = 6           # first page: menu prices, the same way
FIND_VENUE_MAX = 6          # first page: venue matches
FIND_OTHER_DAY_MAX = 5      # first page: another day's (unless nothing of the ask is on or coming today)
FIND_WALKIN_MAX = 6         # first page: walk-in deals answering a channel ask
FIND_PER_VENUE = 2          # rows per venue (the second only in another group); one per brand per group, 2 in all
FIND_LIKELY = 0.85          # a "likely on" row's factor inside its group (hours not listed, opening hours unknown)
EVERYDAY_BASIS = {"standing_value_menu", "everyday_value", "everyday_price", "value_menu"}   # a standing price, no window
GATED_GATES = {"app", "loyalty", "membership", "card", "delivery_only", "new_customer", "signup", "kids"}
# (owner, 2026-11-19) open to anyone with the chain's app or free rewards account: served as answers, labelled (`needs`);
# a paid membership, a payment card, new members only, delivery and kids stay `gated`
OPEN_GATES = {"app", "loyalty"}


def limited(deal: dict) -> bool:
    """Not everyone who walks in gets it: members, a named group, new customers, card holders, hotel guests, or on a condition."""
    prof = profile(deal)
    return bool(prof["signup"] or prof["cond"] or set(prof["gates"]) & (GATED_GATES - OPEN_GATES))


# (2026-12-04, owner via the orchestrator, board #72) `menu_price` is last: a plain menu price ("$18 chargrilled burger":
# what it costs, no offer) follows every advertised offer on the asked thing, the far ring's, another day's and the
# conditional ones included. Until then it sat fourth, above real offers that were farther or on another day
FIND_GROUPS = ("match_now", "everyday", "match_later", "whole_pie", "venue_match", "farther", "another_day",
               "walk_in", "gated", "menu_price")   # (2026-11-19) the asked thing on then 1.6-2.5 km away before other days and app offers
FIND_NEAR_GROUPS = ("match_now", "everyday", "match_later", "menu_price")   # what moves to `farther` beyond near_m
_FIT_GROUPS = ("match_now", "everyday", "match_later", "farther")   # rows that answer the ask at the asked time
MINE_MAX, MINE_PAGE = 3, 10     # rank_find: offers for the asker's own group ("I'm a teacher"), in a page of ten
FIND_NEAR_M = 1200.0        # round 8: in a dense area every row within this comes before any row beyond it
FIND_DENSE_VENUES = 150     # venues within FIND_NEAR_M that make an area dense (search.py decides; NYC points: 600+)
FIND_BAND_M = 400.0         # inside a group: 400 m distance bands first, then certainty, then the rest
CHEAP_CAP = 15.0            # "cheap eats" with no price in the words: at most this per person for the asked thing

# chains by brand key -> what they are KNOWN for (not everything on the menu: a Quarter Pounder meal is not a coffee
# answer): a brand's other food offer at its nearest store is a venue match for these asks ("Luxe Box" for burrito)
BRAND_SERVES = {
    "chipotle": {"burrito", "taco"}, "taco bell": {"taco", "burrito"}, "qdoba": {"burrito", "taco"},
    "moes": {"burrito", "taco"}, "dos toros": {"burrito", "taco"},
    "dominos": {"pizza"}, "pizza hut": {"pizza"}, "papa johns": {"pizza"}, "little caesars": {"pizza"}, "sbarro": {"pizza"},
    "mcdonalds": {"burger"}, "wendys": {"burger"}, "burger king": {"burger"}, "carls jr": {"burger"},
    "shake shack": {"burger"}, "five guys": {"burger"}, "smashburger": {"burger"}, "bareburger": {"burger"},
    "white castle": {"burger", "slider"}, "culver": {"burger"},
    "popeyes": {"chicken sandwich", "fried chicken", "chicken"}, "chick fil a": {"chicken sandwich", "chicken"},
    "kfc": {"fried chicken", "chicken"}, "wingstop": {"wing"}, "buffalo wild wings": {"wing"},
    "subway": {"sandwich"}, "jersey mikes": {"sandwich"}, "jimmy johns": {"sandwich"}, "potbelly": {"sandwich"},
    "panera": {"sandwich", "salad", "soup"}, "pret a manger": {"sandwich"},
    "starbucks": {"coffee"}, "dunkin": {"coffee", "donut"}, "tim hortons": {"coffee", "donut"}, "costa": {"coffee"},
    "blue bottle": {"coffee"}, "joe coffee": {"coffee"}, "gregorys coffee": {"coffee"},
    "sweetgreen": {"salad"}, "chopt": {"salad"}, "just salad": {"salad"},
    "baskin robbins": {"ice cream"}, "dairy queen": {"ice cream"}, "krispy kreme": {"donut"},
    "dennys": {"pancake"}, "ihop": {"pancake"},
    "gong cha": {"boba"}, "kung fu tea": {"boba"}, "chatime": {"boba"}, "coco": {"boba"}, "tiger sugar": {"boba"},
}
_DESSERT_PLACE = {"ice cream", "ice_cream", "dessert", "donut", "doughnut", "cake", "frozen yogurt", "frozen_yogurt",
                  "bakery", "pastry", "gelato", "cupcake", "chocolate", "crepe", "waffle"}
_COFFEE_PLACE = {"coffee shop", "coffee_shop", "coffee", "cafe"}
_DRINKY = re.compile(r"\bhappy hour|\bbeers?\b|\bwines?\b|cocktails?|margaritas?|\bdrafts?\b|\bpints?\b|\bshots?\b|"
                     r"\bwells?\b|sangria|spritz|mimosas?|\bbottles? of\b", re.I)
_SITDOWN = re.compile(r"\bprix[- ]?fixe|\bpre[- ]?fixe|\btasting menu|\bomakase|\b(?:two|three|four|2|3|4)[- ]courses?|"
                      r"\bcourses\b|\bpower lunch|\bluncheon|\bdinner for two|\bbrunch for two|\bbottomless\b", re.I)
def find_mode(intent: dict | None) -> bool:
    """Is this a "what, near me" ask (intent.mode_of)? Dicts built by hand without `mode` are judged the same way."""
    i = intent or {}
    if "mode" in i:
        return i.get("mode") == "find"
    from .intent import mode_of
    # a hand-built dict may name a drink by another word ("pint"): a bar drink keeps the best-deal mode
    return mode_of({**i, "items": [a for a in i.get("items") or [] if classify(str(a))[2] != "drink"]}) == "find"


def deal_type_fit(deal: dict, prof: dict, types: list) -> bool:
    """The kind of deal asked for (ontology.json facet deal_type) among the deal's deal_type tags (facets: its words,
    its deal_type column, its basis). A BOGO is also a free item."""
    have = facets(deal)["deal_type"]
    return bool(set(types or ()) & (have | ({"free"} if "bogo" in have else set())))


DTYPE_MISS_FIT = 0.7          # an offer on the asked thing that is not the asked kind of deal ("$7 wine" for "half price wine")
DTYPE_WORD = {"bogo": "2-for-1", "percent_off": "percent-off", "free": "free", "combo": "combo", "everyday": "value-menu"}


def dtype_soft(intent: dict | None) -> bool:
    """The kind of deal asked for is a preference, not a filter: the ask also names what it is for (an item, a
    cuisine, a category: "two for one drinks", "bogo burgers"). Alone ("BOGO deals near me") it is the whole ask."""
    i = intent or {}
    # (review of #26) "food" names nothing: "kids eat free", "free food near me", "BOGO food deals" are the kind alone
    return bool(i.get("deal_types") and (i.get("items") or i.get("cuisines")
                                         or set(i.get("categories") or ()) - {"food"}))


def ask_what(intent: dict | None) -> str:
    """The asked thing in a word, for labels and `say`: "burrito", "lunch", "dessert", "food"."""
    i = intent or {}
    if i.get("items") or i.get("cuisines"):
        said = i.get("item_words") or {}
        # (a diet said with a dish is in the dish's said word: "vegan burger")
        return str(([said.get(x, x) for x in i.get("items") or []] + (i.get("cuisines") or []))[0])
    if i.get("meal"):
        return str(i["meal"])
    cats = [c for c in i.get("categories") or [] if c != "drinks"]
    if not set(cats) - {"food"} and (i.get("audiences") or ["kids"])[0] != "kids":
        return str(i["audiences"][0]).replace("_", " ")                    # "military discount": "Only 3 military deals known"
    return str(cats[0]) if cats else "drinks" if "drinks" in (i.get("categories") or []) else "food"


def serves(venue: dict | None, intent: dict | None) -> bool:
    """Does the place serve the asked thing: named for it or mapped as that kind of place (venue_is), a brand known
    to sell it (BRAND_SERVES), or, for a dessert / coffee ask, a dessert shop / cafe by its map cuisine or amenity."""
    v, i = venue or {}, intent or {}
    from .intent import pattern_for
    bk = str(v.get("brand_key") or "").lower()
    for a in (i.get("items") or []) + (i.get("cuisines") or []):
        rx = pattern_for(a) or re.compile(rf"\b{re.escape(str(a))}s?\b", re.I)
        if venue_is(v, a, rx) or a in BRAND_SERVES.get(bk, ()):
            return True
    cats = set(i.get("categories") or [])
    vc = {x.strip().lower().replace("_", " ") for x in re.split(r"[;,]", str(v.get("cuisine") or "")) if x.strip()}
    vc = set(list(vc)[:2]) | ({str(v.get("amenity")).lower().replace("_", " ")} if v.get("amenity") else set())
    if "dessert" in cats and (vc & {x.replace("_", " ") for x in _DESSERT_PLACE} or {"ice cream", "donut", "boba"} & BRAND_SERVES.get(bk, set())):
        return True
    if "coffee" in cats and (vc & {x.replace("_", " ") for x in _COFFEE_PLACE} or "coffee" in BRAND_SERVES.get(bk, ())):
        return True
    return False


# dishes that go with the asked one at the same kind of place: Taco Tuesday at a taqueria answers "burrito"; $1
# oysters at a pizza bar do not answer "pizza"
_FAMILY = {"burrito": {"taco", "burrito", "nacho", "quesadilla"}, "taco": {"taco", "burrito", "nacho", "quesadilla"},
           "pizza": {"pizza"}, "sushi": {"sushi", "roll"}, "ramen": {"ramen", "dumpling"}, "wing": {"wing"},
           "burger": {"burger", "frie", "fries", "slider"}, "sandwich": {"sandwich"}, "chicken sandwich": {"sandwich", "wing"},
           "dumpling": {"dumpling"}}


def find_venue_ok(deal: dict, venue: dict | None, intent: dict) -> bool:
    """May this deal stand for the asked thing at a place that serves it (find mode's `venue_match`)? Looser than
    venue_match_ok, which also guards best mode: a food deal with terms, about food at least as much as drinks
    (never a margarita list with one taco on it), whose other dishes are of the same family (tacos for a burrito
    ask, never $1 oysters for pizza), within VENUE_MATCH_MAX_M."""
    prof = profile(deal)
    if ((venue or {}).get("distance_m") or 0) > VENUE_MATCH_MAX_M or not prof["terms"]:
        return False
    food = {c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "food"}
    drinks = {c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "drink"}
    if not food and "food" not in prof["kinds"] and not prof["kinds"] & {"coffee", "dessert"} and \
            (prof["alcohol"] or not _FOOD_WORDS.search(prof["text"])):
        return False
    if len(drinks) > len(food) or (prof["alcohol"] and not food and not _FOOD_WORDS.search(prof["text"])):
        return False
    fam = set()
    for a in (intent.get("items") or []):
        fam |= _FAMILY.get(str(a), {str(a)})
    others = {stem(m.lower()).replace(" ", "") for m in _OTHER_DISH.findall(str(deal.get("title") or ""))}
    return all(o in fam or o.rstrip("s") in fam for o in others)


def channel_fit(deal: dict, prof: dict, channels: list) -> bool:
    """Does the deal fit how the person wants to get it ("online": app / online / delivery / pickup ordering;
    "delivery"; "pickup": carryout, takeout, order ahead, or an app / online order)? The deal's channel tags (facets:
    its own words outside a negative clause such as "excluded from delivery orders", its channel column, its gates);
    never the list of every channel a brand page names (a value menu also sold on the app is not an app deal)."""
    have = facets(deal)["channel"]
    fits = {"online": {"online", "delivery", "pickup"}, "pickup": {"pickup", "online"}, "delivery": {"delivery"}}
    return any(have & fits.get(c, {c}) for c in channels or ())


def everyday_of(deal: dict, prof: dict) -> bool:
    """An everyday price, not a deal (round 8): a standing price with NO window. A row that states days, hours or an
    end date is time-limited (Taco Tuesday combos, a weekday lunch special, a $1 lunch combo Mon-Fri) and so is a row
    whose basis is a discount; otherwise a standing value menu or everyday combo (is_standing) or ingest's basis
    `everyday_value` / `standing_value_menu`. `lunch_special` / `combo` / `special_price` with no window are specials
    (served as matches, "days not listed" when the source names none), never "everyday"."""
    if _days(deal) or deal.get("start_time") or deal.get("end_time") or deal.get("valid_to") or menu_price_of(deal):
        return False
    basis = _basis(deal)
    if basis & {"percent_off", "amount_off", "below_regular", "free_with_purchase"}:
        return False
    return bool(prof.get("standing") or basis & EVERYDAY_BASIS)


def single_menu_line(deal: dict) -> bool:
    """One item at one price off the menu (basis menu_price / everyday_value / everyday_price), not a value menu."""
    b = _basis(deal)
    return bool(b & MENU_BASIS) or (bool(b & {"everyday_value", "everyday_price"}) and "standing_value_menu" not in b
                                    and not _STANDING.search(f"{deal.get('title') or ''}. {deal.get('summary') or ''}"))


# (m67, 2026-11-24) an everyday staple price (basis everyday_value) answers a price ask ("cheap eats", "cheapest lunch",
# "breakfast under $10", "best deal on pizza") and an ask that names no offer ("tacos near me", "late night food"),
# never an ask for deals / specials / happy hour: blind readers called 20 of 25 such rows (new cities) and 7 of 10
# (NYC / SD) "not a deal, the regular menu price". Kept for those asks when its own title or quote states a value
# signal (a value meal, a deal or special, a combo, happy hour, "all day", a saving). Off: ATLAS_EVERYDAY_DEAL_ASKS=1.
_EV_SIGNAL = re.compile(r"\bvalue\b|\bdeals?\b|\bspecials?\b|\bcombos?\b|happy\s?hours?|\ball day\b|\d\s?% off|"
                        r"[$£€]\s?\d+(?:\.\d\d)? off\b|half[- ]?(?:off|price)|\bsav(?:e|ings)\b|\bregular(?:ly)? (?:price|\$)|"
                        r"\bwas [$£€]|\bbogo\b|\bdollar (?:menu|slice|pizza)|\bpromo|[$£€]\s?\d+(?:\.\d\d)? (?:menu|meals?)\b|"
                        # (review of #67) two of the five offers the rule withheld on the panel: "buy 1 get 1 free",
                        # "add chips, pickles and any drink to a sandwich for only $6"
                        r"\bbuy (?:1|one|2|two) get (?:1|one)\b|\bget (?:1|one) free\b|\bfor only [$£€]", re.I)


def everyday_withheld(deal: dict, intent: dict | None) -> bool:
    """(m67) A local everyday-staple row (basis everyday_value, one menu line) that this ask does not get: the ask asks
    for an offer (intent deal_words) and not about price (not `cheap`, no max price), and the row's own title and
    quotes state no value signal (_EV_SIGNAL). Chain value menus (standing_value_menu) and every other row: never."""
    if os.environ.get("ATLAS_EVERYDAY_DEAL_ASKS", "0").strip() not in ("0", ""):
        return False
    i = intent or {}
    if not i.get("deal_words") or i.get("cheap") or _num(i.get("max_price")) is not None:
        return False
    if i.get("items") or set(i.get("categories") or []) & {"coffee", "dessert"}:
        return False      # an item ask ("wings specials") gets menu prices too, each labelled (rank_find's menu_ok)
    b = _basis(deal)
    if deal.get("scope") == "brand" or "standing_value_menu" in b:
        return False
    if "everyday_value" not in b or b & DISCOUNT_BASIS:
        # (review of #69) an ask that names lunch ("lunch specials near me") keeps a lunch box / set / combo as the
        # lead main gave it ("times not confirmed"); a generic deal ask still does not get it
        return i.get("meal") != "lunch" and meal_menu(deal)
    ev = [e for e in deal.get("evidence") or () if isinstance(e, dict)]
    quotes = " ".join(str(e.get("quote") or "") for e in ev)
    if any(_EV_PAGE.search(_url_path(e.get("url"))) for e in ev):
        return False      # read off the venue's deals / specials / happy-hour page: the page itself calls it an offer
    return not _EV_SIGNAL.search(f"{deal.get('title') or ''} . {quotes}")


# (2026-11-25, onboarding's wrong rows) a meal's own menu line stored as a "lunch special": ingest's lunch_special basis
# with no days, no hours and no reduction, its quotes and title giving no value word (a combo counts as none: "breakfast
# combo $13.99" is a menu item's name), not read off a deals / specials page. "Tuna sushi lunch set $16.95", a catering
# "lunch box $18", a breakfast-platters "combo". Withheld from a generic deal ask, like the everyday staples above;
# price, item and plain asks keep them. A prix fixe, courses, per-person set or bottomless brunch is an offer and kept.
# Off: ATLAS_MEAL_MENU_DEAL_ASKS=1.
_MEAL_SIGNAL = re.compile(_EV_SIGNAL.pattern.replace(r"\bcombos?\b|", "") + r"|pri[xs][- ]?fixe?|pre[- ]?fixe?|"
                          r"\bcourses?\b|\bper person\b|\bbottomless\b|\bboozy\b|\bunlimited\b|\ball you can\b|\bfree\b|"
                          r"\bincluded?\b|\bwith (?:a |any )?(?:drink|soda|beverage|coffee)\b|"
                          r"\bearly[- ]?bird\b", re.I)    # (review of #69: Aqua Marina's early-bird entrées)


def meal_menu(deal: dict) -> bool:
    """(2026-11-25) A meal-menu line stored as a lunch special (notes above). Pure."""
    if os.environ.get("ATLAS_MEAL_MENU_DEAL_ASKS", "0").strip() not in ("0", ""):
        return False
    b = {str(x).lower() for x in _jlist(_tags(deal).get("basis"))}
    if "lunch_special" not in b or not {"days_unstated", "hours_unstated"} <= b or _days(deal) or \
            deal.get("start_time") or deal.get("end_time") or deal.get("valid_to"):
        return False
    if b & {"percent_off", "amount_off", "below_regular", "free_with_purchase", "time_limited", "everyday_value"}:
        return False
    ev = [e for e in deal.get("evidence") or () if isinstance(e, dict)]
    if not ev or any(_EV_PAGE.search(_url_path(e.get("url"))) for e in ev):
        return False
    quotes = " ".join(str(e.get("quote") or "") for e in ev)
    return not _MEAL_SIGNAL.search(f"{deal.get('title') or ''} . {quotes}")


_EV_PAGE = re.compile(r"happy|special|deal|promo|offer|event|happening|weekly|value|coupon", re.I)   # ("happenings": review of #67)


def _url_path(u) -> str:
    from urllib.parse import urlparse
    try:
        return urlparse(str(u or "")).path or ""
    except ValueError:
        return ""


def _menu_split_on() -> bool:
    from . import menu_prices
    return menu_prices.on()


def _menu_kind(deal: dict) -> str | None:
    from . import menu_prices
    return menu_prices.row_kind(deal)


def menu_line_of(deal: dict, prof: dict) -> bool:
    """A price off the menu, not a deal with a window: an everyday price or a menu price (round 9)."""
    return menu_price_of(deal) or everyday_of(deal, prof)


# find mode's bar for a row that answers the ask: concrete terms in its own words (a price, a percentage, half off, a
# BOGO, a free thing, or an item with its price). "Lunch special", "Bottomless brunch" and a price-less happy-hour
# window have none: they are never match_now / everyday (round 8)
_CONCRETE = re.compile(r"[$£€]\s?\d|\d+\s?%|\d+\s?percent\b|half[- ]?(?:off|price)|1/2[- ]off|\bbogo\b|\bb1g1\b|"
                       r"\bbuy (?:one|1)\b|\b2[- ]for[- ]1\b|\btwo[- ]for[- ]one\b|\d+\s?¢|\b\d+\s?cents?\b|\b\d+\s?(?:dollars|bucks)\b", re.I)
_SOFT_ONLY = re.compile(r"\b(?:soft drinks?|sodas?|fountain (?:drinks?|sodas?)|cokes?|pepsis?|sprites?|lemonades?|"
                        r"iced teas?|bottled water|waters?|beverages?|frost(?:y|ies))\b", re.I)
_GARBLED = re.compile(r"\bcut off\b|\btruncated\b|\bexcerpt\b|\bnot (?:shown|legible|readable)\b|\billegible\b", re.I)


def concrete_terms(deal: dict, prof: dict | None = None, fee_ok: bool = False) -> bool:
    """Does the row state something a person can act on: a price, a percentage, half off, BOGO, a free thing, or an
    item with its own price? (find mode; best mode keeps has_terms, where a stated window is a term.) A delivery-fee
    perk has terms only for a channel ask (fee_ok: "$0 delivery fee" IS a delivery deal)."""
    prof = prof or profile(deal)
    title = str(deal.get("title") or "")
    if (_NON_FOOD.search(title) or _FEE_PROMO.search(title)) and not (fee_ok and _FEE_PROMO.search(title)):
        return False
    text = f"{deal.get('title') or ''}. {deal.get('summary') or ''}"
    return bool(_CONCRETE.search(text) or _FREE.search(text) or any(e[1] is not None and not e[5] for e in prof["entries"]))


# "with / includes / choice of / served with": what follows is a side of the thing the price is for ("sashimi lunch
# special with miso soup and salad", "pizza with a green salad", "prix fixe brunch with coffee"). Not a side marker
# when a price or a discount follows it ("happy hour with $5 tacos") or when nothing to eat comes before it.
_SIDE = re.compile(r"(?:\b(?:served with|comes with|with|includes?|including|incl|sides? of|choice of|choose|plus)\b|\bw/|\bw\.(?=\s))"
                   r"(?![^,;:]{0,6}?(?:[$£€]\s?\d|\d+\s?%|half\b|bogo|free\b|\d+\s+for\b))", re.I)
_ALT = re.compile(r";|\|| or (?=\s*(?:\d|an?\b|one\b|two\b|[$£€]))|:\s|[$£€]\s?\d", re.I)
# "$6 meal: bacon, egg & cheese sandwich, hash browns and coffee": the parts of a meal after the first are its sides
_BUNDLE_HEAD = re.compile(r"\b(?:meals?|combos?|box(?:es)?|bundles?|sets?|platters?|specials?|deals?)\s*:", re.I)
_ENTRY_HEAD = re.compile(r"\(|\bwith\b|\bw/|\bincl|\bserved\b|\bcomes\b|\bplus\b|\bchoice of\b|\bincludes?\b", re.I)


def _eats_before(text: str) -> bool:
    return any(k in ("food", "coffee", "dessert") for c, rx, _, k in _ITEM_RX if rx.search(text))


def head_hit(rx, text: str, first_entry: str | None = None) -> bool | None:
    """Is the asked thing (rx) the head of what the price in `text` is for, not a side or part of something else?
    None when rx does not occur. A hit counts when no side marker (_SIDE, with food before it) comes before it, or a
    new alternative (";", ": ", "or 1 ...") starts between that marker and the hit."""
    hits = list(rx.finditer(text))
    if not hits:
        return None
    for h in hits:
        side = None
        for sm in _SIDE.finditer(text, 0, h.start()):
            if _eats_before(text[:sm.start()]):
                side = sm
        if side is None:
            # a later part of a meal ("$6 meal: BEC, hash browns and coffee"), unless an alternative or a new price
            # starts before it ("lunch special: 2 tacos + soda or 1 burrito + soda", "lunch sets: sushi $16, sashimi")
            bh = None
            for bm in _BUNDLE_HEAD.finditer(text, 0, h.start()):
                bh = bm
            seg = text[bh.end():h.start()] if bh else ""
            if bh and _eats_before(seg) and not _ALT.search(seg.replace(": ", "  ")) and \
                    not (first_entry and rx.search(first_entry)):
                continue                     # (the meal's first item, "bacon, egg & cheese sandwich", is its head)
            return True
        if _ALT.search(text, side.end(), h.start()):
            return True
    return False


_SLICE = re.compile(r"\bslices?\b|\bby the slice\b|\bdollar pizza\b|\b\$1 pizza\b", re.I)

# round 9: the asked family must be the HEAD noun of the priced item. English names are head-final: in "La Pizza house
# salad" the thing is a salad, in "3 pollo asado tacos" tacos. Inside one segment of the name (up to a comma, "and",
# "with", "on" (a carrier: "egg & cheese on a bagel"), a bracket or a new price), no other dish word may follow the
# asked one; a word in brackets ("Thai iced tea (bubble tea)") counts only when the name before the bracket names no
# other dish ("$13 BB (crispy chicken sandwich)"); "no boba" is not boba.
_SEG_END = re.compile(r"[,;:()/+|]|\s&\s|\s-\s|\bw\.(?=\s)|\b(?:and|or|with|w/|on|plus|served|comes|includes?|over|in)\b|[$£€]\s?\d", re.I)
_NEG_BEFORE = re.compile(r"\b(?:no|without|not|minus|sans|hold the)\s+$", re.I)
# (round 10) a half portion or a side is not the thing: Panera's "half salads" in a mix & match value menu is no salad
_PART_BEFORE = re.compile(r"\b(?:half|half-size|half size|side|side of a?|cup of|kids'?|kid'?s|mini)[\s-]+$", re.I)
# (round 10) head nouns the class words above do not have: "Pita latifa (falafel burrito)" is a pita, not a burrito
_EXTRA_HEAD = re.compile(r"\b(?:pitas?|laffas?|lafa|gyros?|shawarmas?|kebabs?|kababs?|arepas?|crepes?)\b", re.I)
# (round 10) desserts named "pie" / "slice": "Banana cream pie slice" is no slice of pizza
_DESSERT_PIE = re.compile(r"\b(?:(?:banana |coconut |boston |chocolate )?cream|apple|cherry|pecan|pumpkin|key lime|lemon(?: meringue)?|"
                          r"sweet potato|blueberry|peach|fruit|berry|strawberry|rhubarb|mud|whoopie|custard|chess|shoofly|"
                          r"pot|shepherd'?s|cottage|meat|mince) pies?\b|\b(?:pie|cake|cheesecake|tart|quiche|pound cake|bread) slices?\b|"
                          r"\bslices? of (?:pie|cake|cheesecake|tart|quiche|bread)\b", re.I)
# (round 10) "Coffee, tea & milk": a mixed drink or a list, not a coffee ("coffee or tea" is an alternative)
_MIXED_DRINK = re.compile(r"\bcoffee\s*(?:,|&|\+|\band\b)\s*(?:milk\s+)?tea\b|\btea\s*(?:,|&|\+|\band\b)\s*coffee\b|"
                          r"\byuan ?yang\b|\byuen ?yeung\b", re.I)
_HEAD_GENERIC = {"food", "lunch", "entree", "app", "prix_fixe", "brunch", "breakfast", "drink", "soft", "bottomless", "pitcher"}
_HEAD_FAMILY = {"pizza": {"pizza", "slice"}, "bagel": {"bagel", "sub", "breakfast_sandwich"},
                "breakfast sandwich": {"breakfast_sandwich", "sub", "bagel", "breakfast"},
                "chicken sandwich": {"sub", "burger", "breakfast_sandwich"}, "sandwich": {"sub", "half_sub"},
                "burger": {"burger", "slider"}, "coffee": {"coffee", "latte"}, "ice cream": {"ice_cream", "dessert"},
                "salad": {"salad", "burrito"}}           # (a "supergreen bowl (salad)" is a salad)
# an add-on or upsell is never an answer: "with a drink & chip for $3 more", "+$2 for guac", "make it a meal"
_UPSELL = re.compile(r"\bfor (?:an? )?(?:extra |additional )?[$£€]\s?\d+(?:\.\d\d)?\s*(?:more|extra)\b|\+\s?[$£€]\s?\d|"
                     r"\badd(?:-on|\s+on)?\b[^.;]{0,30}?[$£€]\s?\d|[$£€]\s?\d+(?:\.\d\d)?\s*(?:more|extra|upcharge|add[- ]on)\b|"
                     r"\bmake it a (?:meal|combo)\b|\bupgrade\b|\badd[- ]ons?\b", re.I)
# a free staple with a purchase is not a deal: "entrées come with 1 free white rice"
_FREE_SIDE = re.compile(r"\bfree\s+(?:\d+\s+|one\s+|a\s+|an\s+)?(?:(?:white|brown|steamed|fried|plain|extra|side of)\s+)?"
                        r"(?:rice|bread|chips?|salsa|sauces?|dressings?|water|refills?|toppings?|napkins?|utensils?|pickles?|side)\b", re.I)
# (round 10) a side, not a meal: "$7.50 Tossed salad" at a pizzeria is no dinner value
_SIDE_DISH = re.compile(r"\b(?:tossed|side|house|garden|green|dinner|small|simple|mixed green|mixed greens) salads?\b|"
                        r"\bcup of soup\b|\bside of\b|\bsides?\b(?! ?car)", re.I)
_SWEET = re.compile(r"\b(?:cookies?|brownies?|cakes?|cupcakes?|cheesecakes?|ice cream|gelato|cand(?:y|ies)|chocolates?|"
                    r"macaro?ons?|desserts?|sundaes?|milkshakes?|pudding)\b", re.I)


def _other_dishes(text: str, fam: set) -> bool:
    return any(c not in _HEAD_GENERIC and c not in fam and k in ("food", "dessert", "coffee") and r.search(text)
               for c, r, _, k in _ITEM_RX)


def head_final(rx, text: str, ask: str = "") -> bool | None:
    """Is the asked thing (rx) the head noun of the priced item in `text` (round 9)? None when rx does not occur."""
    hits = list(rx.finditer(text))
    if not hits:
        return None
    for h in hits:
        if _NEG_BEFORE.search(text[max(0, h.start() - 12):h.start()]) or \
                _PART_BEFORE.search(text[max(0, h.start() - 14):h.start()]):
            continue
        fam = {c for c, r, _, _k in _ITEM_RX if r.fullmatch(h.group(0))} | _HEAD_FAMILY.get(str(ask).lower(), set())
        m = _SEG_END.search(text, h.end())
        if _other_dishes(text[h.end():m.start() if m else len(text)], fam):
            continue                         # "pizza house salad": a salad
        op, cl = text.rfind("(", 0, h.start()), text.rfind(")", 0, h.start())
        if op > cl:
            start = 0
            for s in _SEG_END.finditer(text, 0, op):
                start = s.end()
            if _other_dishes(text[start:op], fam) or _EXTRA_HEAD.search(text[start:op]):
                continue                     # "Thai iced tea (bubble tea)": a Thai iced tea
        return True
    return False


_PICK_EACH = re.compile(r"[$]\s?\d+(?:\.\d\d)?\s*each\b.{0,80}\b(?:eligible|choose|pick|mix (?:&|and) match|any (?:two|2))\b|"
                        r"\b(?:eligible|choose|pick|mix (?:&|and) match|any (?:two|2))\b.{0,80}[$]\s?\d+(?:\.\d\d)?\s*each\b", re.I)


def find_item_reject(deal: dict, prof: dict, intent: dict) -> str | None:
    """Why a row whose words name the asked item still does not answer a find ask, or None (round 8). The asked item
    must be the thing the price is for: the head of the title (not a side: "with miso soup and salad"; not inside
    another dish: "surf & turf (surfside & a cheeseburger)"), or an entry of its item list with its own price (not a
    price-less "drinks, appetizers and burgers at special prices"). "slice" wants a slice, not a whole pie; "cheap
    eats" (no price in the words) a per-person price under CHEAP_CAP."""
    from .intent import pattern_for
    items = [str(a) for a in intent.get("items") or []]
    title = str(deal.get("title") or "")
    vname = str((deal.get("venue") or {}).get("name") or "")
    if len(vname) >= 4:
        title = re.sub(re.escape(vname), " ", title, flags=re.I)
    # round 9: an add-on or upsell whose only price is the extra ("with a drink & chip for $3 more"), or a free
    # staple with a purchase, answers nothing (a $12.95 lunch that also lists "+$2 steak" still does). (2026-12-24) Not when
    # the ask names the chain: Bareburger's "$1 side and drink with any burger, weekday lunch" is its lunch combo
    if not intent.get("named_chain") and ((_UPSELL.search(title) and not _CONCRETE.search(_UPSELL.sub(" ", title))) or \
            (prof["entries"] and all(e[4] for e in prof["entries"]))):
        return "add_on"
    if "free" in (intent.get("deal_types") or ()) and any(
            (pattern_for(a) or re.compile(rf"\b{re.escape(a)}s?\b", re.I)).search(m.group(1))
            for m in _FREE_WHAT.finditer(title) for a in items):
        return None          # "free appetizer" asked, "entrée with a free appetizer" offered: the free thing is the answer
    if _FREE_SIDE.search(title) and not _CONCRETE.search(_FREE_SIDE.sub(" ", title)):
        return "free_side"
    # a single menu line (one item, one price) is the item its title names, never another item ingest listed beside
    # it ("$12 3 pollo asado tacos" is not a burrito because a pollo asado burrito is $12 too); a value menu is a list
    menu_line = single_menu_line(deal)
    tagged = facets(deal)["item"]
    if "pizza" in items and _DESSERT_PIE.search(title) and not re.search(r"\bpizzas?\b", title, re.I):
        return "not_head_item"               # (round 10) "Banana cream pie slice" tagged slice
    if "coffee" in items and (_MIXED_DRINK.search(title) or (
            re.search(r"\b(?:tea|matcha|chai|hojicha)\b", title, re.I) and not pattern_for("coffee").search(title))):
        return "not_head_item"               # (round 10) "$0.50 Coffee, tea & milk"
    if items:
        ok = False
        for a in items:
            rx = pattern_for(a) or re.compile(rf"\b{re.escape(a)}s?\b", re.I)
            h = head_hit(rx, title, prof["entries"][0][0] if prof["entries"] else None)
            if h and head_final(rx, title, a) is not False:
                ok = True
                break
            if menu_line and a.lower() in tagged and h is None:
                # ingest's item tag on a menu line: the head of the title must be a dish of the asked kind by the wider
                # class words ("$6.95 tuna roll" tagged sushi, "soft serve, cup or cone" tagged ice cream); "$13 rice
                # bowl" tagged salad and "Thai iced tea (bubble tea)" are not
                cls = lead_kind(a)[0]
                crx = next((r for c, r, _, _k in _ITEM_RX if c == cls), None) if cls not in _HEAD_GENERIC else None
                if crx is not None and head_final(crx, title, a):
                    ok = True
                    break
            if h is None and not menu_line:
                for e in prof["entries"]:
                    eh = _ENTRY_HEAD.split(e[0], 1)[0]
                    if e[1] is not None and not e[4] and not e[5] and rx.search(eh) and head_final(rx, eh, a) is not False:
                        ok = True
                        break
                # the item's words occur nowhere, yet the extraction model tagged it ("2-for-1 scoops": ice cream)
                ok = ok or (a.lower() in tagged and not any(rx.search(e[0]) for e in prof["entries"]))
            if not ok and _PICK_EACH.search(title) and any(
                    not re.search(r"\b(?:half|cup of|side|mini)\s+$", t[max(0, m.start() - 8):m.start()], re.I)
                    for t in [title] + [e[0] for e in prof["entries"]] for m in rx.finditer(t)):
                # (2026-11-19, seed-6 truth) a pick-from list priced per choice ("2 or more eligible items from $6.99
                # each (pizza, sandwiches, wings ...)"): each listed choice is the thing the price is for (Papa John's
                # Pairings for "cheap wings" in Columbia was set aside as "a pizza deal")
                ok = True
            if ok:
                break
        if not ok:
            return "not_head_item"
        # (round 10) "small (6 slices)" counts the slices of a whole pie: not a slice price
        cut = lambda t: re.sub(r"\(?\b(?:\d{1,2}|six|eight|ten|twelve)[- ](?:cut )?slices?\)?|\bcut into \d+ slices?", " ", t, flags=re.I)  # noqa: E731
        if intent.get("by_slice") and "pizza" in items and not (
                _SLICE.search(cut(title)) or any(_SLICE.search(cut(e[0])) for e in prof["entries"] if e[1] is not None)):
            return "whole_pie"
    if intent.get("cheap") and _num(intent.get("max_price")) is None and not set(intent.get("audiences") or ()) - {"kids"}:
        pats = [pattern_for(a) for a in items if pattern_for(a) is not None]
        p, known = _price_for_ask(prof, intent, pats)
        if not known:                        # "Adult happy meal $28: ..." : the lowest price the title shows
            shown = [float(m) for m in re.findall(_MONEY, title)]
            p, known = (min(shown), True) if shown and not _ABS.search(title) else (None, False)
        if known and p > CHEAP_CAP + 1e-9:
            return "over_cheap_cap"
    return None


_PER_PIECE_FAM = {"taco", "slice", "donut", "empanada", "hot dog"}
_NUMW = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "a dozen": 12}
_COUNT_RX = [re.compile(r"^\s*(?:[$£€]\s?\d+(?:\.\d\d)?\s+)?(\d{1,2}|two|three|four|five|six)\s+(?!(?:oz|in|inch|\"|pc))\D", re.I),
             re.compile(r"\((\d{1,2})\s?(?:pc|pcs|pieces?|per order|ct)?\b[^)]*\)", re.I),
             re.compile(r"\b(\d{1,2})\s?(?:pc|pcs|pieces|ct)\b", re.I),
             re.compile(r"\b(\d{1,2}|two|three|four|five|six)\s+(?:[a-z'-]+\s+){0,3}(?:tacos|slices|donuts|doughnuts|empanadas|"
                        r"hot ?dogs|wings|dumplings|sliders)\b", re.I)]


def count_of(text: str) -> int:
    """(round 10) How many pieces a price is for: "4 tacos", "De rajas tacos (4)", "(3 per order)", "3 soft tacos
    for $12", "6 pc"; 1 when none is said."""
    for rx in _COUNT_RX:
        m = rx.search(text or "")
        if m:
            g = m.group(1).lower()
            n = int(g) if g.isdigit() else _NUMW.get(g, 1)
            if 1 < n <= 24:
                return n
    return 1


def ask_family(intent: dict) -> str | None:
    """(round 10) The menu family whose everyday ceiling a price for this ask is judged against, or None (a meal, a
    whole pizza, an ask with no family ceiling)."""
    items = [str(a).lower() for a in intent.get("items") or []]
    if items:
        if items[0] == "pizza":
            return "slice" if intent.get("by_slice") else None
        return _onto.entry("item", items[0]).get("family")      # (ontology.json item attribute)
    cats = set(intent.get("categories") or [])
    if "dessert" in cats:
        return "dessert"
    if "coffee" in cats:
        return "coffee"
    return None


def over_ask_ceiling(deal: dict, prof: dict, intent: dict, price: float | None) -> bool:
    """(round 10) An everyday row whose price for the asked thing is above the ask's family ceiling: served as a menu
    price ("menu price: $9.99 bagel sandwich"), never as an everyday price for that ask. Per piece for tacos, slices,
    donuts ("$15 for 4 tacos" is $3.75 a taco)."""
    fam = ask_family(intent)
    if fam is None or price is None or price <= 0:
        return False
    try:
        from . import discover as _d
    except Exception:  # noqa: BLE001 - no ingest module: no ceiling
        return False
    first = prof["entries"][0][0] if prof["entries"] else str(deal.get("title") or "")
    cap = _d.item_ceiling(fam, f"{deal.get('title') or ''} {first}")
    if cap is None:
        return False
    n = count_of(re.sub(rf"^\s*{_MONEY}\s*", "", str(deal.get("title") or ""))) if fam in _PER_PIECE_FAM else 1
    if n == 1 and fam in _PER_PIECE_FAM:
        n = count_of(first)
    return price / max(1, n) > cap + 1e-9


def _money(p: float) -> str:
    return f"${p:,.0f}" if abs(p - round(p)) < 0.005 else f"${p:,.2f}"


_BAGEL_FILLED = re.compile(r"\begg|\bcheese\b|\bbacon|\bsausage|\bham\b|\bbec\b|\blox\b|salmon|sandwich", re.I)


def _plural(word: str) -> str:
    return word if word.endswith("s") else word + ("es" if re.search(r"(?:ch|sh|x|z)$", word) else "s")


def _ask_segment(title: str, pats: list) -> str | None:
    """The part of the title the asked dish is named in: from the comma, semicolon or bracket before its first
    mention (or the start) to the next comma, semicolon or "with". None when the title does not name it."""
    for rx in pats:
        m = rx.search(title)
        if m:
            a = max(title.rfind(c, 0, m.start()) for c in ",;(") + 1
            ends = [i for i in (title.find(c, m.end()) for c in ",;") if i >= 0]
            # (seed 7) nor what follows a "with": "mcdouble or mcchicken with 4 pc nuggets" holds no 4 burgers
            w = re.search(r"\s(?:with|plus|\+)\s", title[m.end():])
            ends += [m.end() + w.start()] if w else []
            return title[a:min(ends) if ends else len(title)]
    return None


def list_only(title: str, pats: list) -> bool:
    """(2026-11-19, seed 6) The asked dish is named only inside a bracketed list of three or more things after
    another head ("2 or more eligible items from $6.99 each (pizza, sandwiches, wings, sides, desserts)"): the row
    does answer, but after the rows that are about the dish itself (Papa John's mix-and-match led "sandwiches")."""
    for rx in pats:
        m = rx.search(title)
        if m:
            o = title.rfind("(", 0, m.start())
            if o < 0 or ")" in title[o:m.start()]:
                return False
            c = title.find(")", m.end())
            return title[o + 1:c if c >= 0 else len(title)].count(",") >= 2
    return False


def everyday_label(deal: dict, prof: dict, intent: dict, kind: str = "everyday price") -> str:
    """"everyday price: $1.50 slice" (the price of the asked thing, else the lowest price shown), "; prices vary" for a
    chain's menu price that differs by store (tags dim `caveat`). kind "menu price" for a menu price (round 9: "menu
    price: $13 burrito", the row's own price when no entry names the item). A filled bagel says so ("bagel with egg &
    cheese"), never a plain "bagel"."""
    from .intent import pattern_for
    items = [str(a) for a in intent.get("items") or []]
    pats = [pattern_for(a) for a in items if pattern_for(a) is not None]
    p, known = _price_for_ask(prof, {k: v for k, v in intent.items() if k != "max_price"}, pats) if pats else (None, False)
    word = "slice" if intent.get("by_slice") else (items[0] if items else "")
    word = {"wing": "wings", "dumpling": "dumplings"}.get(word, word)
    mb = re.search(rf"\b(breakfast|brunch) {re.escape(word)}", prof["text"]) if word and word != "breakfast sandwich" else None
    if mb:
        word = f"{mb.group(1)} {word}"      # (round 10) "$7 breakfast burrito": a morning-only item says so
    if word == "bagel" and _BAGEL_FILLED.search(prof["text"]):
        word = "bagel with egg & cheese" if re.search(r"\begg", prof["text"]) else "bagel sandwich"
    if not known and kind == "menu price" and word and _num(deal.get("price")):
        p, known = _num(deal.get("price")), True     # ingest's menu price IS the asked family's price (item tag + price)
    title = str(deal.get("title") or "")
    first = prof["entries"][0][0] if prof["entries"] else re.sub(rf"^\s*{_MONEY}\s*", "", title).lower()
    # (round 10) the count from the title too ("De rajas tacos (4)", "3 soft tacos for $12", "(3 per order)"); only
    # the count said with the asked dish (2026-11-19, seed 6: "2 or more eligible items ... (pizza, sandwiches" was
    # "for 2 sandwichs", and "(10pc classic wings" made a Checkers clucker "for 10 sandwichs")
    # (seed 7) and never a count said with another dish: "mcdouble or mcchicken with 4 pc nuggets" was "for 4 burgers",
    # "(10pc classic wings)" "for 10 burgers"
    seg = _ask_segment(title, pats)
    fm = next((mm for mm in (rx.search(first) for rx in pats) if mm), None)
    fw = re.search(r"\s(?:with|plus|\+)\s", first[fm.end():]) if fm else None
    first = (first[:fm.end() + fw.start()] if fw else first) if fm else None
    n = max(count_of(re.sub(rf"^\s*(?:from\s+)?{_MONEY}\s*", "", seg, flags=re.I)) if seg is not None else 1,
            count_of(first) if first is not None else 1)
    if known and word and word.split()[-1] in ((items[0] if items else ""), "wings", "dumplings") and n > 1 and not word.endswith("s"):
        word = f"for {n} {_plural(word)}"    # "$15 for 4 tacos", not "$15 taco"
    if not known:
        p, known = _price_for_ask(prof, {}, [])
        word = ""                            # the price is the row's, not the asked item's: never "$6 coffee"
    # (round 10) a floor the page prints ("$23.10+", "from $12") is said as one
    frm = "from " if re.search(rf"^\s*from\s+[$£€]|[$£€]\s?\d+(?:\.\d\d)?\+|\bfrom\s+[$£€]\s?\d", title, re.I) else ""
    lab = kind + (f": {frm}{_money(p)}" + (f" {word}" if word else "") if known and p and p > 0 else "")
    if deal.get("price_note"):
        lab += "; price varies here"          # (2026-12-21, chain_regions.unpriced_here) higher-priced here
    elif "prices_vary" in {str(c).lower() for c in _jlist(_tags(deal).get("caveat"))}:
        lab += "; prices vary"
    return lab


def _gate_label(row: dict, prof: dict) -> str:
    gates = set(prof.get("gates") or ())
    if prof.get("signup"):
        return "new members only"
    if row.get("_cond"):
        return str(row["_cond"])
    if row.get("_fee") or "delivery_only" in gates:
        return "delivery only"
    if "app" in gates:
        return "in the app"
    if "loyalty" in gates:
        return "rewards members"
    if "membership" in gates:
        return "members only"
    if "card" in gates:
        return "card holders only"
    if "kids" in gates or prof.get("with_purchase") and _KIDS.search(str(row.get("title") or "")):
        return "with kids"
    return "conditions apply"


def _local_count(deals: list[dict]) -> int:
    """Local (non-chain) active deals among rows rank_find did not score (beyond near_m): coverage still counts them."""
    return sum(1 for d in deals if isinstance(d, dict) and isinstance(d.get("venue") or {}, dict)
               and d.get("scope") != "brand" and (d.get("status") or "active") == "active"
               and not branch_of(d.get("venue")))


_MEAL_OFFER = re.compile(r"\b(?:meals?|combos?|box(?:es)?|bundles?|platters?|plates?|feasts?)\b", re.I)


def rank_find(deals: list[dict], ctx: dict | None = None) -> dict:
    """Find mode (see above). Same ctx and the same return keys as rank_all, plus each row's `group` and `label`
    and `group_totals` ({group: rows in the whole order}). Nothing depends on `limit`: callers take a prefix."""
    ctx = ctx or {}
    now = ctx.get("now") or datetime.now().astimezone()
    ref = ctx.get("ref_now") or now
    intent = ctx.get("intent") or {}
    exclude = [str(x) for x in (ctx.get("exclude") or []) if x]
    ex_full = {x for x in exclude if len(x) >= 16}
    ex_pre = tuple(x for x in exclude if 8 <= len(x) < 16)
    seen = ctx.get("seen") or {}
    ex_venues, ex_brands = set(ctx.get("exclude_venues") or ()), set(ctx.get("exclude_brands") or ())
    seen_places = ctx.get("seen_places") or {}
    paging = bool(exclude) if ctx.get("paging") is None else bool(ctx.get("paging"))
    channels = list(intent.get("channels") or [])
    dtypes = list(intent.get("deal_types") or [])
    audiences = list(intent.get("audiences") or [])
    groups = [a for a in audiences if a != "kids"]      # "military discount": every offer for them, any day and distance
    ask_items = {str(a).lower() for a in intent.get("items") or []}
    meal = intent.get("meal")
    meal_ask = bool(meal) or (not intent.get("items") and not intent.get("cuisines")
                              and "food" in (intent.get("categories") or []))
    quick, cheap, sit_down = bool(intent.get("quick")), bool(intent.get("cheap")), bool(intent.get("sit_down"))
    named = bool(intent.get("items") or intent.get("cuisines") or intent.get("categories")
                 or (intent.get("daypart_source") == "text" and intent.get("dayparts")) or _num(intent.get("max_price")) is not None)
    what = ask_what(intent)
    # round 9: menu prices ("what it costs here") answer an ask for an item (or coffee / dessert), never a meal, a
    # price cap, "cheap", a channel or a kind of deal: those ask for deals
    menu_ok = bool(ask_items or set(intent.get("categories") or []) & {"coffee", "dessert"}) and not meal_ask \
        and not channels and not dtypes and not cheap and _num(intent.get("max_price")) is None
    shifted = abs((now - ref).total_seconds()) >= 60
    near_m = _num(ctx.get("near_m"))         # round 8: rows beyond this go to `farther` (search.py sets it)
    no_local = not _local_count(deals)       # no local deal at all in the ranked circle: THE chain rule is lifted
    # (review of #26) places and brands this client was shown within the day: inside a group, their OTHER offers
    # follow an equally placed offer of a place not yet shown (Wendy's "$3 off $20" for lunch, after its free chili
    # at breakfast, sat above Papa John's and Shake Shack offers the client had never seen). Order only: nothing is
    # hidden for it
    shown_places: set = set()
    for d in deals if seen else ():
        if _recent(seen.get(str(d.get("deal_id") or "")), ref):
            v = d.get("venue") or {}
            shown_places.update(k for k in (v.get("venue_id"), d.get("brand_key"), v.get("brand_key")) if k)
    try:
        superseded = _superseded(deals)
    except Exception:  # noqa: BLE001
        superseded = set()

    rows, also_pool, skipped = [], [], 0
    far_pool: list[dict] = []
    memo = ctx.get("row_memo")               # {(id(row), id(intent)): scored row}, kept by search() for one request
    withheld: list = []                      # (m67) everyday rows this ask does not get (debug.withheld)
    withheld_meal: list = []                 # (v10) ... of them, meal-menu lines (rank.meal_menu)
    skip_reasons: Counter = Counter()
    local_known = 0
    # round 8: rows beyond near_m can only fill the page (`farther`); they are scored only when the near rows leave
    # room for them, or for a later page (paging goes through everything)
    near_deals, far_deals = deals, []
    if near_m is not None:
        near_deals = [d for d in deals if ((d.get("venue") or {}).get("distance_m") or 0) <= near_m + 1e-6]
        far_deals = [d for d in deals if ((d.get("venue") or {}).get("distance_m") or 0) > near_m + 1e-6]

    def consume(batch):
        nonlocal skipped, local_known
        for d in batch:
            d0 = d
            try:
                if d.get("deal_id") in superseded:
                    continue
                b = _basis(d)
                if b & MENU_BASIS and not menu_ok:
                    continue                     # a menu price answers an item ask only (round 9)
                if everyday_withheld(d, intent):
                    withheld.append(d.get("deal_id"))
                    if meal_menu(d):
                        withheld_meal.append(d.get("deal_id"))
                    continue                     # (m67) an everyday menu price is no answer to "lunch deals"
                if b & {"days_unstated", "hours_unstated"} and (b & MENU_BASIS or everyday_of(d, profile(d))):
                    # an everyday price (a menu price, no window) holds whenever the place is open: "days / hours not
                    # listed" is a statement about a scheduled deal, not about a menu (round 8; the opening hours, or the
                    # prior for the type of place with "likely", decide whether it is on)
                    tags = _tags(d)
                    d = {**d, "tags": {**tags, "basis": [v for v in _jlist(tags.get("basis"))
                                                         if str(v).lower() not in ("days_unstated", "hours_unstated")]}}
                    d.pop("_pk", None)
                # (2026-12-04) one request's passes over the same rows for the same ask (the answer, then the
                # alternatives' "its next day / with a condition" pass over the same circle) score each row once
                # (the memo holds the row and the intent themselves, so an id is never another object's)
                mkey = (id(d0), id(intent))
                hit = memo.get(mkey) if memo is not None else None
                if hit is not None and hit[0] is d0 and hit[1] is intent:
                    x = None if hit[2] is None else {**hit[2], "why": dict(hit[2]["why"])}
                else:
                    x = _score_row(d, now, ref, intent, ex_full, ex_pre, seen, ex_venues, ex_brands, seen_places, {}, set(), ref, None)
                    if memo is not None:
                        memo[mkey] = (d0, intent, None if x is None else {**x, "why": dict(x["why"])})
            except Exception as e:  # noqa: BLE001 - one bad row never fails the request
                skipped += 1
                _skip(d, e, "rank_find", skip_reasons)     # counted by cause and logged (review of PR #52)
                continue
            if x is None:
                continue
            if not x["chain"] and not x["chain_venue"]:
                local_known += 1
            if x["_excluded"]:
                continue
            prof = profile(x)
            venue = x.get("venue") or {}
            st, cert = x["at_status"], x["certainty"]
            food = "food" in prof["kinds"] or "food" in prof["cats"] or bool(prof["kinds"] & {"coffee", "dessert"})
            drinks_only = _drinks_only(prof)
            fit = None
            if x["_narrow"]:
                also_pool.append(x)              # the dish without the diet or filling asked for: apart, labelled
                continue
            if (x["intent_matched"] and not x["venue_match"]) or (x["note"] == "new members only" and prof["signup"]):
                fit = "item"                     # (a sign-up reward on the asked thing: served last in `gated`)
                if not named and not dtypes and not groups and (drinks_only or not food):
                    fit = None                   # a channel ask alone ("delivery deal") is about food
            elif x["venue_match"] and x["intent_matched"] and concrete_terms(x, prof):
                fit = "venue"                    # (a bare "Brunch special" at a taqueria answers nothing: round 8)
            elif (intent.get("items") or intent.get("cuisines") or "dessert" in (intent.get("categories") or [])) \
                    and not prof["signup"] and food and not drinks_only and _num(intent.get("max_price")) is None \
                    and serves(venue, intent) and find_venue_ok(x, venue, intent) \
                    and not _NON_FOOD.search(str(x.get("title") or "")):
                fit = "venue"                    # another food deal at a place that serves it (a taqueria for a burrito)
            dmiss = fit is not None and bool(dtypes) and not deal_type_fit(x, prof, dtypes)
            if dmiss and not dtype_soft(intent):
                fit = None                       # "BOGO deals", "free food": only that kind of deal
            #                                      ("bogo burgers": any burger offer, the BOGOs first, the rest labelled)
            if fit is not None and audiences and not facets(x)["audience"] & set(audiences):
                fit = None                       # "kids eat free", "student discount": offers for them only
            x["_mine"] = not drinks_only and bool(set(intent.get("member_of") or ()) & facets(x)["audience"])
            n_drink = len({c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "drink"})
            n_food = len({c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "food"})
            if fit == "item" and channels and not named and (drinks_only or (prof["classes"] and all(
                    _KIND_OF_CLASS.get(c) in ("drink", "soft") for c in prof["classes"])) or (
                    not n_food and prof["entries"] and all(_SOFT_ONLY.search(e[0]) for e in prof["entries"]))):
                fit = None                       # a channel ask is about food: a 99-cent soda is not a pickup deal
            if fit == "item":
                # round 8: concrete terms, the asked item as the thing the price is for, a slice for "slice", a
                # per-person cap for "cheap eats"; a readable title. A row that fails is not an answer (a place that
                # serves the thing may still list it under venue_match)
                # (round 9: a tag alone never makes a menu line the asked item: "$13 rice bowl" tagged salad)
                reject = "garbled" if _GARBLED.search(str(x.get("title") or "")) else \
                    "no_terms" if not groups and not concrete_terms(x, prof, bool(channels)) else \
                    find_item_reject(x, prof, intent)
                if reject == "whole_pie" and not menu_price_of(x) and food and not drinks_only and \
                        len({c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "drink"}) <= \
                        len({c for c in prof["classes"] if _KIND_OF_CLASS.get(c) == "food"}):
                    fit = "whole_pie"            # "slice": a whole-pie deal (not a bar list), after every slice (round 9)
                elif reject:
                    if reject == "no_terms" and ask_items and not x["venue_match"]:
                        # (review of #24) the asked dish with no price stated ("Monday happy hour: wings and snacks"):
                        # not an answer, but a labelled line under `also` rather than nothing
                        x["_near"], x["note"] = True, "price not listed"
                    fit = "venue" if reject == "not_head_item" and ask_items and not prof["signup"] \
                        and food and not drinks_only and serves(venue, intent) and find_venue_ok(x, venue, intent) else None
            if fit == "item" and meal_ask and meal != "brunch" and menu_line_of(x, prof) and (
                    prof["alcohol"] or ("food" not in prof["kinds"] and _SWEET.search(str(x.get("title") or "")))
                    or (meal == "breakfast" and (not (prof["morning"] or breakfast_chain_meal(x, venue))
                                             or ("food" not in prof["kinds"] and "boba" in prof["classes"])))
                    or (_SIDE_DISH.search(str(x.get("title") or "")) and not _PICK_EACH.search(str(x.get("title") or "")))):
                fit = None                       # an everyday price for a meal is food: not oysters and prosecco, not a
                #                                  cookie; for breakfast, breakfast food or coffee (not a $15 burger)
            if fit == "venue" and _basis(x) & {"everyday_value", "everyday_price"} and \
                    not _STANDING.search(f"{x.get('title') or ''}. {x.get('summary') or ''}"):
                fit = None                       # one menu line of another dish ("$6.55 house salad" at a pizzeria) is
                #                                  not a deal at a pizza place; a value menu still is
            if menu_price_of(x) and fit != "item":
                continue                         # a menu price of something else is no answer, not even under `also`
            if fit == "item" and meal_ask and meal != "brunch" and (drinks_only or n_drink > n_food):
                fit = None                       # a meal ask is about food: a bar's drink list with one snack is not lunch
            if fit == "item" and meal_ask and meal != "brunch" and not n_food and not prof["kinds"] & {"food", "dessert"} \
                    and _DRINKY.search(str(x.get("title") or "")) and not _FOOD_WORDS.search(str(x.get("title") or "")):
                fit = None                       # "2-for-1 happy hour" is not cheap eats or dinner (round 8)
            if fit == "item" and meal == "brunch" and not (prof["morning"] or _BRUNCH_TEXT.search(prof["text"])):
                fit = None                   # brunch is brunch food or a brunch drink, not a lunch omakase or a beer list
            if fit == "item" and meal == "dinner" and prof["morning"] and not prof["alcohol"]:
                fit = None                   # a bagel or a breakfast-sandwich meal is not dinner
            if fit == "item" and meal_ask and x["_termless"] and \
                    (_DRINKY.search(str(x.get("title") or "")) or not _FOOD_WORDS.search(prof["text"])):
                fit = None                       # a bare "Happy hour" tagged dinner says nothing a hungry person can use
            if fit is None and x["_mine"]:
                fit = "item"                     # "I'm a teacher, what's good for lunch": the teachers' discount too
            if fit is None:
                also_pool.append(x)
                continue
            if fit == "item" and channels and not channel_fit(x, prof, channels):
                fit = "walk_in"
            x["_cond"] = prof["cond"]
            gated = x["_gated"]                  # (x["needs"]: the app / rewards label, _score_row)
            if gated and channels and fit == "item" and not prof["signup"] and not prof["cond"]:
                gated = False                    # an app or delivery offer IS what a channel ask is for
            if gated and audiences and fit == "item" and not prof["signup"] and not x["_fee"]:
                gated = False                    # a students-only or kids offer IS what "student discount" asks for
            today = st in ("on_now", "starts_soon", "later_today") or (st == "unconfirmed" and x.get("rank_tier") in (TIER_UNCONFIRMED, TIER_NOW))
            # (2026-12-07, owner decision 2; atlas/menu_prices.py) with the menu-price split on, a menu-reader row the
            # split keeps as a deal (a cheap line under $5, a stated saving, an everyday deal) is an everyday price,
            # never the `menu_price` group; only the split's own menu rows (ranked for `menu_prices`) are
            split = _menu_split_on()
            cheap_menu = split and menu_price_of(x) and not _menu_kind(x)
            if menu_price_of(x) and not cheap_menu:
                if not today or st == "unconfirmed":
                    continue                     # what it costs at a place that is shut then: no answer
                g = "menu_price"
            elif fit == "whole_pie":
                if not today or st == "unconfirmed":
                    continue
                g = "gated" if gated else "whole_pie"
                x["_wp_price"] = bool(everyday_of(x, prof))    # (round 10) a plain whole-pie price, not a deal
            elif gated:
                if not today and st != "other_day":
                    also_pool.append(x)
                    continue
                g = "gated"
            elif fit == "walk_in":
                if st not in ("on_now", "starts_soon") or drinks_only or n_drink > n_food:
                    continue                     # walk-in instead of delivery: food that is on now, nothing else
                g = "walk_in"
            elif fit == "venue":
                if not today:
                    continue
                g = "venue_match"
            elif everyday_of(x, prof) or cheap_menu:
                # (2026-11-19, seed-6 truth) an everyday price at a place that opens later is not on at the asked time:
                # NYC's "$3.95 baklava" (opens 11:30) led an 8:30 croissant ask as an everyday price on then
                g = "everyday" if st in ("on_now", "starts_soon") else "match_later" if st == "later_today" \
                    else "another_day"
                x["_ev_later"] = g == "match_later"      # (still a price, not a deal: its label says so)
                # (2026-12-07) with the split on, a row the split keeps as a deal (a cheap item, a page's own deal)
                # is never regrouped as a menu price; search ranks no other row here (its menu rows are listed apart)
                if g == "everyday" and menu_ok and single_menu_line(x) and (not split or _menu_kind(x)):
                    from .intent import pattern_for
                    pats = [pattern_for(a) for a in ask_items if pattern_for(a) is not None]
                    pa, _k = _price_for_ask(prof, {k: v for k, v in intent.items() if k != "max_price"}, pats)
                    if over_ask_ceiling(x, prof, intent, pa if pa is not None else _num(x.get("price"))):
                        g = "menu_price"         # (round 10) above the ask's ceiling: what it costs, not value
            elif st == "on_now" or (st == "unconfirmed" and x.get("rank_tier") == TIER_NOW):
                # (2026-12-14) a days-not-listed row whose hours are now within a 20-minute walk (_score_row puts it in
                # the NOW tier) answers with what is on, hedged in its words and weighed down as a "likely" row below
                g = "match_now"
            elif st in ("starts_soon", "later_today"):
                g = "match_later"
            elif st in ("other_day", "unconfirmed"):
                # another day, or days not listed (round 8: a row whose source names no days is never match_now or
                # match_later, whatever its hours; it follows everything that is certainly on today, "days not listed")
                g = "another_day"
            else:                                # conditional status without a gate (wording only)
                g = "gated"
            dist = venue.get("distance_m") or 0
            sub = g
            if near_m is not None and dist > near_m + 1e-6:
                if g not in FIND_NEAR_GROUPS and not groups and not x["_mine"]:
                    if g == "another_day":
                        x["group"] = g
                        far_pool.append(x)
                    continue                     # beyond the near circle only the asked thing itself is worth the walk
                g = "farther"
            x["group"], x["_sub"] = g, sub
            x["venue_fit"] = fit == "venue"      # not the asked thing: a deal at a place that serves it (any group)
            # inside a group: value x distance (find curve, chains alike) x trust x the time fit x novelty
            f = max(0.15, why_v := x["why"]["value"]) * (1.0 / (1.0 + (dist / FIND_HALF_M) ** 2)) * x["why"]["trust"] \
                * x["why"]["novelty"] * x["why"]["freshness"]
            if cert in ("likely", "unconfirmed"):
                f *= FIND_LIKELY
            # the kind of place the words ask for (ontology.json styles): "something quick" is a counter, "date night"
            # a sit-down place; a row of the other kind follows those that fit, at any distance
            counter = bool(x["chain"] or x["chain_venue"] or venue_kind(venue) in ("fast_food", "cafe"))
            off_style = (quick and not counter and not prof["kinds"] & {"coffee"} and bool(_SITDOWN.search(str(x.get("title") or "")))) \
                or (sit_down and counter)
            if quick:
                f *= 1.0 if (counter or prof["kinds"] & {"coffee"}) else 0.75
            if off_style:
                f *= 0.5
            if cheap:
                f *= 0.5 + 0.5 * why_v
            title = str(x.get("title") or "")
            drinky = meal_ask and bool(prof["alcohol"] or _DRINKY.search(title)) and \
                (venue_kind(venue) in ("bar", "nightclub") or bool(_DRINKY.search(title))) and \
                not (meal == "brunch" and _BRUNCH_TEXT.search(title))
            # a meal ask: a row that names the meal (or, for brunch, brunch food) before food in general; an item ask: the
            # item in the title before the item found only in a long item list ("$7 pizza" inside a happy-hour list)
            in_list = False
            if meal:
                aside = 0 if re.search(rf"\b(?:{_DAYPART_TEXT.get(meal, meal)})", title, re.I) or \
                    (meal == "brunch" and _BRUNCH_TEXT.search(title)) else 1
            else:
                from .intent import pattern_for      # (a row matched on its tag alone, the word written nowhere: last)
                aside = 1 if x.get("matched_item") else 0 if not ask_items or any(
                    (pattern_for(a) or re.compile(re.escape(a), re.I)).search(title) for a in ask_items) else 2
                in_list = bool(ask_items) and list_only(title, [r for r in (pattern_for(a) for a in ask_items) if r is not None])
            # round 8: days-unlisted rows last; then 400 m bands (nearest first: "certain before hedged at a similar
            # distance", not a stated row 1.1 km away before a likely one next door); an everyday price by band, then
            # price; `farther` rows keep their own group's order (on now, everyday, later)
            everyday = sub in ("everyday", "menu_price")     # (menu prices: by band, then price, the same way)
            price = None
            if everyday:
                from .intent import pattern_for
                pats = [pattern_for(a) for a in ask_items if pattern_for(a) is not None]
                price, _known = _price_for_ask(prof, {k: v for k, v in intent.items() if k != "max_price"}, pats)
            # (2026-11-18) inside a group a place's own offer comes before a national chain's, and a chain offer its
            # own page confirms before one only a third party reports: in thin places chain rows had taken the head of
            # 4 in 5 meal answers ahead of the local offers below them
            x["_dmiss"] = dmiss
            x["_generic"] = x["chain"] and order_wide(x)
            # who it feeds: 0 one person, 1 one person's order with a "2 or more" minimum, 2 a group (profile party)
            x["_party"] = 2 if prof["party"] else 1 if (prof["min_qty"] or 0) >= 2 else 0
            # a group ask: a family offer first (0), then the rest alike (1), so a place's own offer comes before a
            # chain's buy-several code by the keys after this one (2026-11-20: Shake Shack's buy-2-get-1 led "family
            # dinner deals" in Midtown ahead of every local row)
            # (2026-11-23 panel baseline) and one person's format (Domino's personal pizza, a meal deal, a value
            # menu) after both (2): group_fit
            # (review of #56) a couple ("date night", "for two"): one person's formats are not put last
            x["_group_key"] = group_fit(prof, x, intent)
            x["_party_links"] = (0 if prof["party_links"] else 1) if intent.get("group") else (1 if prof["party_links"] else 0)
            # (2026-12-21; atlas/answer_fit.py) a chain offer that is not for the asked meal ("20% off everything" for
            # a lunch special): labelled, after the rows that are
            x["_general"] = _fit.general_chain(x, meal)
            # an item ask answered by a bundle that holds the dish (dish_fit distance -2: a Luxe Box for "burrito")
            x["_bundle"] = bool(ask_items) and (x.get("matched_dish") or {}).get("distance") == -2
            if ask_items or meal_ask:            # the price THE same-chain rule compares (select), x the minimum
                from .intent import pattern_for
                pp, _k = _price_for_ask(prof, {} if not ask_items else {k: v for k, v in intent.items() if k != "max_price"},
                                        [p for p in (pattern_for(a) for a in ask_items) if p is not None])
                x["_pprice"] = pp * max(1.0, prof["min_qty"] or 1.0) if pp is not None else None
            x["_fkey"] = (1 if dmiss else 0,                  # the asked kind of deal first ("bogo burgers")
                          # (2026-11-19, seed-7 truth) one diner's offer before a table's (family feast, "serves 4"),
                          # unless the ask is for a group ("family dinner deals", "lunch for the office")
                          # (review of #36) and a group's offer first when the ask is for one ("family breakfast
                          # deals", "dinner for two"): the party Dish is no ask item, so this key carries that ask
                          # (2026-11-20) then a "2 or more" order after a single one
                          x["_group_key"] if intent.get("group") else x["_party"],
                          # (owner, 2026-11-19) an app / rewards offer is an answer, after a walk-in one of its group:
                          # McDonald's weekly app fries must not take the chain's one slot from its $5 meal deals
                          1 if x.get("needs") else 0,
                          0 if not x["chain"] else 3 if x["_third"] else 2 if x["_generic"] else 1,
                          1 if x["_seen"] else 0,
                          FIND_GROUPS.index(sub) if g == "farther" else 0,
                          1 if st == "unconfirmed" or x.get("past_dated") else 0,     # (2026-12-21) nor a menu dated in the past
                          x.get("_misses") or (0, 0),       # every asked item named first, then the food asked for
                          # (2026-12-04) the asked dish itself before its parent's offers: a cheeseburger deal
                          # before a plain burger one ("burger (asked for cheeseburger)", dish_fit distance -1)
                          1 if (x.get("matched_dish") or {}).get("distance") == -1 else 0,
                          1 if in_list else 0,              # ... then the dish only inside a list of everything
                          1 if off_style else 0,
                          0 if not everyday or st == "on_now" else 1,
                          # (review of #26) as good so far, a place or brand this client was shown follows one it
                          # was not, before distance decides
                          1 if x["_vid"] in shown_places or (x["_bk"] and x["_bk"] in shown_places) else 0,
                          int(dist // FIND_BAND_M),
                          0 if st != "starts_soon" or sub != "match_later" else -1,
                          1 if cert == "likely" else 0,
                          1 if x["_third"] else 0,
                          1 if drinky else 0,
                          aside,
                          1 if x["_termless"] else 0,
                          1 if prof["signup"] else 0,
                          price if price is not None else 999.0,
                          -round(f, 6), dist, str(x.get("deal_id")))
            x["_direct"] = fit == "item" and bool(ask_items) and aside == 0 and not in_list and sub in FIND_NEAR_GROUPS
            x["_everyday_label"] = everyday_label(x, prof, intent, "menu price" if sub == "menu_price" else "everyday price") \
                if everyday or x.get("_ev_later") else everyday_label(x, prof, {}, "everyday price") if x.get("_wp_price") else None
            x["_gated_label"] = (("whole pie; " if fit == "whole_pie" else "") + _gate_label(x, prof)) if g == "gated" else None
            x["_f"] = f
            rows.append(x)
    aside_rows: list[dict] = []              # another day's rows, not part of the page (first page: select)
    held_chains = [0]                        # chain rows that answer the ask nearby, held back by THE chain rule
    fill_room = [0]                          # (2026-12-20) a sparse area's fill (chain_room), set after a first select

    def fills(x: dict) -> bool:
        # a chain row fit to fill (fill_ok) that answers the ask at the asked time: on then or an everyday price on
        # then, near or in the far ring (never later today, another day, a venue match, a walk-in or a gated row)
        return x.get("_sub", x["group"]) in ("match_now", "everyday") and fill_ok(x)

    def select():
        order = {g: i for i, g in enumerate(FIND_GROUPS)}
        # (owner, 2026-11-19) an app / rewards answer leads only when no walk-in answer is on at the asked time: it
        # follows the near walk-in groups (on now, everyday, later today) and comes before menu prices, the far ring
        # and other days (Wendy's "$1 off a premium combo in the app" had led 7 seed-5 breakfast answers). (Review of
        # #34) and after the far ring: a walk-in deal on then 1.6-2.5 km away is a walk-in answer, and El Pollo Loco's
        # rewards churros and Carl's Jr.'s app bag had led over Vito's pizza special and Pizza Hut's box in seed 5
        after = order["farther"] + 0.5
        # (2026-11-20, blind s8 test) one person's ask: an offer for a group (Pizza Hut's two-pizza box, ten chili
        # dogs, 30-piece wings) follows every one-person answer, the far ring's included, labelled "for a group"; it
        # leads only when nothing else answers, or when the ask is for a group. An item ask: a bundle that holds the
        # dish (Taco Bell's Luxe Box for "burrito") follows the offers whose items name it, near and on then
        def gkey(x, demote: bool = True):
            g = order[x["group"]]
            if x["group"] == "farther" and x.get("_sub") == "menu_price":
                return order["menu_price"]       # (2026-12-04) a menu price beyond near_m: with the menu prices, last
            if x.get("needs") and x["group"] in FIND_NEAR_GROUPS:
                return max(g, after)
            if x["_feeds"] < 1 and x["group"] == "farther" and x.get("_sub") in FIND_NEAR_GROUPS:
                g = order[x["_sub"]]             # made for who is asked for: the walk does not set it back
            if not demote:
                return g
            if (x["_for_group"] or x["_general"] or x["_feeds"] > 1) and x["group"] in (*FIND_NEAR_GROUPS, "farther"):
                return max(g, after)         # (2026-12-21) and a general chain offer (for another meal, or none)
            if x["_bundle"] and x["group"] in FIND_NEAR_GROUPS:
                return max(g, order["match_later"] + 0.5)
            return g
        has_later = any(r.get("group") == "match_later" for r in rows)
        # THE chain rule's slots (below) still go by each row's place before these demotions (who-it-feeds as the
        # Dish links read it): a group offer or a bundle keeps its chain slot and is served as a lower, labelled row,
        # never first (recall of the s5-s7 truth sets kept: Pizza Hut's box answers a family; it does not lead one
        # person's ask)
        # (2026-12-04, owner decision 2 and the orchestrator's board note #162) an item ask is ordered by how a row
        # relates to the asked dish, read off the ontology's links: the dish itself or a kind of it (exact,
        # narrower) first, then a bundle that holds it (contains), then the broader dish an ask also takes and a
        # diet only nearly said (broader, near). Inside each find group, so a row on another day never passes one
        # that is on (2026-11-19); the other keys (walk-in before app, distance bands ...) decide after it. Before,
        # the relation sat ninth among those keys and a plain burger 100 m nearer led a cheeseburger
        def rel_rank(x) -> int:
            m = x.get("match_rel")
            if not ask_items or not m:
                return 0
            return 2 if m.get("near_diet") or m.get("distance") == -1 else 1 if m.get("distance") == -2 else 0
        for i, x in enumerate(sorted(rows, key=lambda x: (gkey(x, demote=False), x["_fkey"][:1]
                                                          + (rel_rank(x), x["_party_links"]) + x["_fkey"][2:]))):
            x["_slot"] = i
        rows.sort(key=lambda x: (gkey(x), x["_fkey"][:1], rel_rank(x), x["_fkey"][1:]))
        # THE same-chain rule (2026-11-20, blind s8 test), stated once: when one chain has several offers that answer
        # the ask in one group, the one that stands for the chain (its first row there; the rest follow, and the
        # one-row-per-chain rule below usually drops them) is, for an item ask, the offer whose items name the dish
        # (not a bundle holding it) and then the cheapest for that dish; for a meal ask, one person's offer and then
        # the cheapest meal (its price times any "2 or more" minimum), a meal only ever giving way to a meal (not to a
        # value-menu list or an add-on); a walk-in offer before an app one, the asked kind of deal first. McDonald's $4
        # breakfast meal before its $5 one, its $5 McDouble meal before the $8 Quarter Pounder meal, Domino's $5.99
        # personal pizza before its $7.99 carryout large
        if ask_items or meal_ask:
            meal_like = lambda x: bool(_MEAL_OFFER.search(str(x.get("title") or "")))  # noqa: E731
            slots: dict = {}
            for i, x in enumerate(rows):
                if x["_bk"] and x.get("_sub", x["group"]) in _FIT_GROUPS:     # (the far ring: per its own group)
                    slots.setdefault((x["_bk"], x["group"], x.get("_sub")), []).append(i)
            for idx in slots.values():
                if len(idx) > 1:
                    lead_meal = meal_ask and meal_like(rows[idx[0]])
                    pick = lambda x: (1 if x["_dmiss"] else 0, 1 if x.get("needs") else 0,  # noqa: E731
                                      1 if x["_general"] else 0,
                                      x["_group_key"] if intent.get("group") else x["_party"], 1 if x["_bundle"] else 0,
                                      1 if (lead_meal and not meal_like(x)) or _ADDON.search(str(x.get("title") or "")) else 0,
                                      x["_pprice"] if x.get("_pprice") is not None else 999.0)
                    places = sorted(rows[i]["_slot"] for i in idx)      # (the chain's slot priority stays its own)
                    for i, x, sl in zip(idx, sorted((rows[i] for i in idx), key=pick), places):
                        rows[i], x["_slot"] = x, sl
        for x in rows:
            x["_ask_key"] = (gkey({**x, "group": x["_sub"] if x["group"] == "farther" else x["group"]}, demote=False), x["_fkey"][:1],
                             rel_rank(x), x["_fkey"][1:3], x["_fkey"][6:12])
        rows[:] = locals_first(rows, ctx.get("reach_m", math.inf))
        if not ctx.get("far_ok"):
            rows[:] = near_first(rows)
        # one business, one offer: a venue at most FIND_PER_VENUE times (once per group), a brand once per group and
        # twice in all; map entries that are one business count as one venue; the same offer twice is one row
        full: list[dict] = []
        per_venue: dict = {}
        per_brand: dict = {}
        seen_vg: set = set()
        seen_bg: set = set()
        biz_g: list = []
        for v in ex_venues:
            per_venue[v] = 1                     # a place shown on an earlier page has had one row
        for b in ex_brands:
            per_brand[b] = 1
        brand_direct: dict = {}
        for x in rows:
            g, vid, bk = x["group"], x["_vid"], x["_bk"]
            if (vid, g) in seen_vg or per_venue.get(vid, 0) >= FIND_PER_VENUE:
                continue
            # a chain: one row per ask (at its nearest branch), a second only when both are distinct deals ON the item
            if bk and ((bk, g) in seen_bg or per_brand.get(bk, 0) >= FIND_PER_VENUE
                       or (per_brand.get(bk, 0) >= 1 and not (x["_direct"] and brand_direct.get(bk)))):
                continue
            if any(gg == g and same_business(x["_biz"], b) for b, gg in biz_g) or any(same_offer(x, y) for y in full):
                continue
            if bk:
                brand_direct[bk] = brand_direct.get(bk, True) and x["_direct"]
            full.append(x)
            seen_vg.add((vid, g))
            per_venue[vid] = per_venue.get(vid, 0) + 1
            if bk:
                seen_bg.add((bk, g))
                per_brand[bk] = per_brand.get(bk, 0) + 1
            biz_g.append((x["_biz"], g))

        totals: dict = {}
        for x in full:
            totals[x["group"]] = totals.get(x["group"], 0) + 1
        # first page: a prefix of `full` under fixed caps (never `limit`); later pages go through everything
        today_matches = totals.get("match_now", 0) + totals.get("match_later", 0) + totals.get("everyday", 0) \
            + totals.get("menu_price", 0)
        caps = {"everyday": FIND_EVERYDAY_MAX, "menu_price": FIND_MENU_MAX, "venue_match": FIND_VENUE_MAX,
                "walk_in": FIND_WALKIN_MAX, "another_day": None if not today_matches else FIND_OTHER_DAY_MAX}
        out: list[dict] = []
        if paging:
            out = list(full)
        else:
            # round 9: a cap only makes room for the groups after it. Pass 1 takes every group under its cap; while
            # the page is short of FIND_LIMIT the rows the caps held back come back in order (702 nearby everyday
            # prices were hidden behind a cap of 6 on pages with room); then gated / farther rows fill what is left
            used: dict = {}
            keep: set = set()
            held: list = []
            fill: list = []
            seen_fill: list = []
            near_fit = any(x["group"] in FIND_NEAR_GROUPS and x["group"] != "menu_price" for x in full)

            def hidden(x):                       # shown before and filler: left off this first page (see below)
                return x["_seen"] and not x["_direct"] and not (x["group"] == "farther" and not near_fit) and \
                    (x.get("_sub") in ("everyday", "menu_price") or
                     (chain_key(x) is not None and x["group"] not in ("match_now", "match_later")))
            # THE chain rule (chain_gate): at most CHAIN_ROWS_MAX chain rows on the page, one per chain; lifted (one
            # per chain) only where no local deal is known at all. The slots go to the chain rows that answer the ask
            # at the asked time first (the far ring's included), then the rest: in page order an "another day" chain
            # row took the slot of Wendy's on-time burger combo at 2.0 km (seed-5 replay, 2026-11-19). The asked item
            # itself on then nearby (on_item) first; it may go past the cap (up to CHAIN_ROWS_CEIL), the rest may not
            chain_ok = chain_gate(lift=no_local, room=fill_room[0])
            # the ask names a time and something of it is on that day: another day's rows are set aside (off_day)
            # (a group's few offers all stay, another day's labelled)
            set_aside = {i for i, x in enumerate(full) if off_day(x)} if names_a_time(ctx) and not groups and any(
                x["group"] in _FIT_GROUPS and x.get("_sub") != "menu_price" and not off_day(x) and not hidden(x)
                for x in full) else set()
            aside_rows[:] = [full[i] for i in sorted(set_aside)]
            # (seed 7) the far ring's too (1.6-2.5 km, still the ask's circle): Wendy's Dave's Single combo for "burgers"
            # at 1.7 km, shown at lunch, lost its slot to McDonald's and Checkers everyday prices beside it
            on_item = lambda x: x["_direct"] and x.get("_sub", x["group"]) == "match_now"  # noqa: E731
            slots = {i for i in sorted(range(len(full)), key=lambda i: (not on_item(full[i]), full[i]["group"] not in _FIT_GROUPS,
                                                                         full[i]["_general"], full[i]["_slot"]))
                     if i not in set_aside and chain_key(full[i]) is not None and not hidden(full[i])
                     and chain_ok(full[i], on_item(full[i]), fills(full[i]))}
            held_chains[0] = sum(1 for i, x in enumerate(full) if i not in slots and chain_key(x) is not None
                                 and not hidden(x) and x["group"] in ("match_now", "everyday", "match_later"))
            for i, x in enumerate(full):
                if i in set_aside:
                    continue
                g = x["group"]
                # (2026-11-18, random-city rolls) an offer this client was shown in the last day is not repeated on
                # a later ask's first page (nor is a menu or everyday price it was shown) unless nothing else is left
                # to show: then one, marked shown_before. The rest stay on the next pages. Before, the same
                # McDonald's / Taco Bell rows led most of one caller's seven asks
                # (review of #23) a chain offer ON the asked item ("$8 Quarter Pounder meal" for "cheap burgers") is
                # never hidden as seen. A chain's promotion on at the asked time (match_now / match_later) the client
                # saw for another ask is shown again, marked shown_before, after the new rows (its _fkey): on a
                # replay of the 12 rolls, 10 such rows (Papa John's 20% off at dinner after lunch) were hidden,
                # leaving the answer empty or a farther row. Seen everyday / menu prices and the far ring stay
                # hidden: those are the filler the judges called repetitive
                # (2026-11-19, seed-5 truth check) with nothing that fits within near_m, a fitting row of the far ring
                # (out to the ask's 2.5 km) IS the answer: not hidden as seen (Corona: Taco Bell's Luxe Box at 2.2 km
                # was never offered)
                if hidden(x):
                    seen_fill.append(i)
                    continue
                if chain_key(x) is not None and i not in slots:
                    continue                     # THE chain rule: the rest on later pages
                if (g == "gated" and not channels) or g == "farther":
                    fill.append(i)               # app / rewards offers and the far ring: only to reach a useful count
                    continue
                cap = caps.get(g)
                if cap is not None and used.get(g, 0) >= cap:
                    held.append(i)
                    continue
                used[g] = used.get(g, 0) + 1
                keep.add(i)
            for i in held + fill:
                if len(keep) >= FIND_LIMIT:
                    break
                keep.add(i)
            if not keep and seen_fill:
                keep.add(seen_fill[0])
            elif seen_fill and not any(full[i]["group"] in _FIT_GROUPS and full[i]["group"] != "farther" for i in keep):
                # (2026-11-19, seed-6 truth) the far ring does not count as an answer here: Seattle's dinner ask hid
                # Subway's Sub of the Day (1.3 km, on then, shown at lunch) behind happy hours 1.6-1.8 km away
                # (2026-11-19, seed-5 truth check) an everyday price this client was shown is filler only while
                # something else answers the ask: with only other days' or app rows left, Blimpie's $7.99 meal deal
                # (915 m) gave way to a days-not-listed salad. One comes back, marked shown_before
                fit_seen = next((i for i in seen_fill if full[i]["group"] in _FIT_GROUPS and chain_ok(full[i])), None)
                if fit_seen is not None:
                    keep.add(fit_seen)
            out = [full[i] for i in sorted(keep)]
        # (2026-11-18, chain precision) a chain promo only third parties report follows every other row on the page
        # (ATLAS.md "Third-party-only deals"; on the asked item, main put McDonald's reported $8 Quarter Pounder meal
        # first in five cities). (Review of #27) an order-wide national discount is NOT moved across groups: moved
        # behind a farther local row it also fell behind everyday prices and other days' rows (Papa John's 20% off, on
        # then, below "another day" rows in Houston); inside its group it already follows local and chain offers
        out = [x for x in out if not (x["chain"] and x["_third"])] + [x for x in out if x["chain"] and x["_third"]]
        return full, totals, out

    consume(near_deals)
    full, totals, out = select()
    if far_deals and (paging or len(out) < FIND_LIMIT):
        if ask_items and not intent.get("cuisines"):
            # beyond near_m only the asked item itself is served: rows whose words (or item tags) never name it are
            # not scored at all (a cheap pre-filter; the full rules still decide)
            from .intent import pattern_for
            dish_asks = [a for a in ask_items if a in _onto.DISH]
            pats = [pattern_for(a) or re.compile(rf"\b{re.escape(a)}s?\b", re.I) for a in ask_items if a not in _onto.DISH]
            keep = [d for d in far_deals if any(dish_fit(d, a) for a in dish_asks)
                    or any(rx.search(profile(d)["text"]) for rx in pats)]
            local_known += _local_count([d for d in far_deals if d not in keep])
            far_deals = keep
        consume(far_deals)
        full, totals, out = select()
    elif far_deals:                         # not scored: still counted as local deals known here
        local_known += _local_count(far_deals)
    # (2026-12-20) a sparse area whose first page holds fewer than CHAIN_FILL_TO local rows: chain rows that answer the
    # ask at the asked time fill the rest (chain_room, fill_ok), once more through the same selection
    room = 0 if paging else chain_room({**ctx, "paging": paging}, sum(1 for x in out if chain_key(x) is None))
    was = {id(x) for x in out}
    if room > CHAIN_ROWS_MAX and any(id(x) not in was and chain_key(x) is not None and fills(x) for x in full):
        fill_room[0] = room
        full, totals, out = select()
        for x in out:
            if id(x) not in was:
                x["why"]["chain_fill"] = True

    if intent.get("member_of") and not paging:      # up to MINE_MAX offers for the asker's own group on the first page
        shown = {id(x) for x in out}
        page = MINE_PAGE - MINE_MAX
        mine = [x for x in out[page:] + [x for x in full if id(x) not in shown] if x["_mine"]]
        mine = mine[:max(0, MINE_MAX - sum(x["_mine"] for x in out[:page]))]
        out = out[:page] + mine + [x for x in out[page:] if not any(x is y for y in mine)]

    # the served score is the find score, never rising down the list inside a group
    last: dict = {}
    for x in out:
        sc = x["_f"]
        if x["group"] in last and sc > last[x["group"]]:
            sc = last[x["group"]]
        x["score"] = last[x["group"]] = sc
    # labels: what the group is, in a few words; the condition for gated rows
    for x in out:
        g = x["group"]
        st = x["at_status"]
        sub = x.get("_sub") or g
        hol = (x.get("when") or {}).get("holiday")
        unlisted = f"{hol}: may not run" if hol else "days not listed"
        plain = _plain.on()
        likely = _plain.OPEN_ENDED if plain else "likely on then" if shifted else "likely on now"
        lab = {"match_now": likely if x["certainty"] == "likely"
               else unlisted if st == "unconfirmed" else "on then" if shifted else "on now",
               "match_later": "starts soon" if st == "starts_soon" else f"{unlisted}; open later today"
               if st == "unconfirmed" else ("later that day" if shifted else "later today"),
               "everyday": x.get("_everyday_label") or "everyday price",
               "menu_price": x.get("_everyday_label") or "menu price",
               "whole_pie": "whole pie; " + x["_everyday_label"] if x.get("_wp_price") and x.get("_everyday_label") else
               "whole pie; " + ("starts soon" if st == "starts_soon" else ("later that day" if shifted else "later today")
                                             if st == "later_today" else likely if x["certainty"] == "likely"
                                             else "on" + (" then" if shifted else " now")),
               "venue_match": f"at a {what} place" + ("; everyday price" if x.get("standing") else ""),
               "another_day": unlisted if st == "unconfirmed" else "another day",
               "walk_in": "walk-in; no " + "/".join(channels) + " terms known",
               "gated": x.get("_gated_label") or "conditions apply"}[sub]
        if g == "farther":
            km = ((x.get("venue") or {}).get("distance_m") or 0) / 1000.0
            lab = f"farther, {km:.1f} km; {lab}"
        if x.get("_dmiss"):
            lab += f"; not {DTYPE_WORD.get(dtypes[0], dtypes[0])}"
        if g != "gated" and (_own_source.other_site(x) if plain else x.get("third_party")):
            lab += "; " + (_plain.ELSEWHERE if plain else "reported, not confirmed")
        if x.get("_ev_later"):
            lab += f"; {x.get('_everyday_label') or 'everyday price'}"
        if x.get("needs") and g != "gated":
            lab += f"; needs {x['needs']}"
        if x["_party"]:                          # (2026-11-20) who it feeds, as its own terms say
            lab += "; for a group" if x["_party"] == 2 else f"; buy {int(profile(x)['min_qty'])} or more"
        if x["_general"]:
            lab += "; " + _fit.GENERAL_LABEL.format(meal=meal)
        x["label"] = lab
        x["find"] = True
        if x.get("_wp_price"):
            x["whole_pie_price"] = True          # (round 10) `say` counts it as a price, not a deal

    also: list[dict] = []
    used_v = {x["_vid"] for x in out}
    near = sorted((x for x in also_pool if x["_near"] and x["rank_tier"] in TODAY_TIERS
                   and (x["note"] == "price not listed" or x["near_miss"])), key=lambda x: (1 if x["near_miss"] else 0, -x["score"]))
    # (round 10) an item ask is never padded with strong deals on something else (bar happy hours for "bubble tea"):
    # only the asked thing with no price stated for it, or a deal of its kind
    rest = [] if (ask_items or intent.get("cuisines")) else \
        sorted((x for x in also_pool if not x["intent_matched"] and not x["_near"] and x["rank_tier"] in (TIER_NOW_NEAR, TIER_NOW)
                and x["_cls"] == CLASS_LOCAL and x["certainty"] == "stated" and x["_base"] >= ALSO_MIN_SCORE),
               key=lambda x: (-x["_base"], str(x.get("deal_id"))))
    # THE chain rule counts `also` too (one answer, at most CHAIN_ROWS_MAX chain rows): Jersey City "wings" kept two
    # chain rows in `deals` and added Checkers and Dairy Queen as "a chicken deal, not wing"
    also_ok = chain_gate(lift=no_local, room=fill_room[0])
    for x in out:
        also_ok(x, x["_direct"] and x.get("_sub", x["group"]) == "match_now", True)
    for x in near + rest:
        if len(also) >= ALSO_MAX:
            break
        if x["_vid"] in used_v or (not paging and not also_ok(x)):
            continue
        also.append(x)
        used_v.add(x["_vid"])
    days = [] if paging else [x for x in full if off_day(x)]       # as rank_all's; far_days: those past the near circle
    far_days, placed = [], _SameIndex()
    for x in sorted(far_pool, key=lambda x: (int(x["_dist"] // BAND_M), -x["score"], str(x.get("deal_id")))) if not paging else ():
        if off_day(x) and not placed.any_business(x["_biz"]) and not placed.any_offer(x):
            placed.add(x)
            far_days.append(x)
    for x in out + also + aside_rows + days + far_days:
        x["score"] = round(x["score"], 4)
        for k in ("_narrow", "_base", "_near", "_vid", "_bk", "_biz", "_tier0", "_tier_unseen", "_cls", "_seen", "_excluded", "_pk",
                  "_text_sched", "_third", "_termless", "_otoks", "_dist", "_misses", "_fits", "_fee", "_weak", "_chainv",
                  "_guess", "_fkey", "_cond", "_gated_label", "_f", "_sub", "_direct", "_everyday_label", "_wp_price", "_dmiss",
                  "_generic", "_ev_later", "_gated", "_party", "_bundle", "_pprice", "_slot",
                  "_party_links", "_group_key", "_general"):
            x.pop(k, None)
    locals_on = [x for x in out if not x["chain"] and not x["chain_venue"] and x["at_status"] in ("on_now", "starts_soon")]
    return {"deals": out, "chains": [], "also": also, "other_day": aside_rows, "days": days, "far_days": far_days, "skipped": skipped, "skip_reasons": dict(skip_reasons), "withheld": withheld, "withheld_meal": withheld_meal, "total": len(full), "mode": "find",
            "matched_total": len(full), "group_totals": totals,
            # the same place's other offers, for search.also_here (as rank_all's pool)
            "pool": [x for x in rows if x["group"] in ("match_now", "match_later", "another_day")],
            "local_on": len(locals_on), "local_now": len({(x.get("venue") or {}).get("venue_id") for x in locals_on}),
            "local_any": sum(1 for x in full if not x["chain"] and not x["chain_venue"]),
            "local_known": local_known, "local_on_matched": len(locals_on),
            # THE chain rule was lifted: no local deal is known here at all, so every row is a chain's (`say` says so)
            # (review of #33: and only when every row is one; a regional brand's branch is not counted local by
            # _local_count but is not a chain row either: "these are all chain offers" sat above Me-n-Ed's)
            "chains_only": no_local and sum(1 for x in out if chain_key(x) is not None) > CHAIN_ROWS_MAX
            and all(chain_key(x) is not None for x in out),
            "chains_held": 0 if paging else held_chains[0]}
