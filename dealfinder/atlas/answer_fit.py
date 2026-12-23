"""What a row is FOR (2026-12-21; docs/DECISIONS.md "Three classes of bad answer").

  not_food(deal)            the offer is nothing to eat or drink: entry or an activity (event_only: "Free pool, Sun", "No
                            cover with guest list sign-up"), or a service, a room or a thing (service_only: "15% off
                            sessions with Chad", a hotel rate). It answers only an ask that names such a thing
                            (`activity_ask`), never a plain, food or happy-hour one. ATLAS_EVENT_NOT_FOOD=0 turns the
                            rule off.
  general_chain(deal, ...)  a chain offer that is not for the asked meal: it neither names the meal (in words, or by hours
                            set for it) nor is something one person eats as a meal ("20% off regular menu-price items",
                            "$6 take-home entree with any entree", a kids-eat-free night, a free drink). It is still served,
                            labelled "general chain offer, not a lunch deal", after the rows that do answer. ATLAS_CHAIN_MEAL_FIT=0 turns
                            the rule off.

Pure functions; rank.py applies them. Neither hides a chain offer."""
from __future__ import annotations

import re
from functools import lru_cache

from ..switches import switch as _switch

GENERAL_LABEL = "general chain offer, not a {meal} deal"


def event_rule_on() -> bool:
    return _switch("ATLAS_EVENT_NOT_FOOD")


def chain_rule_on() -> bool:
    return _switch("ATLAS_CHAIN_MEAL_FIT")


def activity_ask(intent: dict | None) -> bool:
    """The ask's own words name entry, an activity, a service or a room ("free pool", "events tonight", "wings and free
    pool"): the only asks a row of not_food answers."""
    left = str((intent or {}).get("leftover") or "")
    return bool(re.search(rf"\b(?:events?|nightlife|things|hotels?|rooms?|sessions?|{_THING}|{_ACT})\b", left, re.I) or _SERVICE.search(left))


# a treatment, a pastime or a thing, by its one plain word: a row that offers it is no food (_SERVICE), an ask that says it
# asks for it (activity_ask: "golf simulator", "mechanical bull")
_THING = (r"massages?|reiki|acupuncture|readings?|hair ?cuts?|manicures?|pedicures?|tattoos?|simulators?|dances?|gift ?wrapping|"
          r"shuttles?|parking|bull rid(?:es?|ing)|mechanical bulls?|board games?|tabletop games?|day pass(?:es)?")

# ---- entry and activities
_ACT = (r"(?:entry|entrance|admission|cover(?: charge)?|pool(?: tables?| games?)?|billiards|darts|bowling|lanes?|lane reservations?|"
        r"shuffleboard|cornhole|arcade(?: games?| play)?|game ?play|game cards?|play game cards?|games?(?! ?(?:day|night|time))|"
        r"jukebox|karaoke|trivia(?: night)?|bingo(?: cards?)?|comedy(?: shows?)?|shows?|concerts?|live music|movies?|tickets?|"
        r"(?:dance |line dance |salsa |latin dance )?(?:lessons?|class(?:es)?)|dancing|skating|mini[- ]?golf|axe throwing|"
        r"nightlife admission|cover stickers?|clothes check|coat check|parties(?: (?:&|and) events?)?|private events?|party packages?|adventure zone|playtime|all-you-can-play)")
_OFF = (r"(?:free|no|complimentary|half[- ]?(?:off|priced?)|1/2 (?:off|priced?)|\d{1,3}\s?% off|[$]\d+(?:\.\d\d)? off|bogo|"
        r"buy one,? get one(?: free)?|discounted|2[- ]for[- ]1)")
_EVENT_OFFER = re.compile(rf"\b(?:ladies |kids |guests )?{_OFF}\s+(?:(?!(?:and|with|plus|at|in|on|during|for|to|before|after)\b)[\w'’-]+\s+){{0,3}}?{_ACT}\b(?:\s*\([^)]*\))?|"
                          rf"\b{_ACT}\s+(?:is |are )?(?:free|half[- ]?(?:off|priced?)|buy one,? get one(?: free)?)\b", re.I)
# what the offer hangs on, not what it is: "... with drink purchase", "during happy hour", "when you buy lunch"
_COND = re.compile(r"\s*,?\s*\b(?:with|when|during|for|by|before|after|at|until|from)\b.*$", re.I)
_ELSE = re.compile(r"[$£€]\s?\d|\d\s?[%¢]|\bfree\b|\bhalf\b|\bbogo\b|\bspecials?\b|\bhappy hour\b|\bdeals?\b|\bdiscount|\bbyob\b", re.I)
_MEAL_WORD = re.compile(r"\b(?:lunch|dinner|breakfast|brunch|supper)\b", re.I)


def _names(deal: dict) -> list[str]:
    from .rank import _jlist
    return [str(i.get("name") or "") for i in _jlist(deal.get("items")) if isinstance(i, dict)]


# ---- a service, a room or a thing sold beside the food, said by the row's own item. "session" alone is also a beer
# ("$4 Session IPA"), so it needs its person or length
_SERVICE = re.compile(
    r"\bsessions? (?:with|for)\b|\b(?:hour|minute|min)s?(?: long)? sessions?\b|"
    rf"\b(?:{_THING})\b|"
    r"\b(?:hotel|overnight) stays?\b|\broom (?:rates?|accommodations?)\b", re.I)


def edible(s: str) -> bool:
    from . import rank as R
    return bool(R._ALCOHOL.search(s) or R._FOOD_WORDS.search(s) or R._OTHER_DISH.search(s) or
                re.search(r"\bdrinks?\b|\bpopcorn\b|\bsnacks?\b|\bsoda\b|\bcoffee\b", s, re.I) or
                any(r.search(s) for _c, r, _p, _k in R._ITEM_RX))


def service_only(deal: dict) -> bool:
    """True when every item the row offers is a service, a room or a thing that is no food or drink (_SERVICE), and its
    title offers nothing to eat or drink beside it. A row that names no item is never judged. Pure."""
    names = _names(deal)
    if not names or not all(_SERVICE.search(n) for n in names):
        return False
    if re.search(r"\bmeals?\b|\beats?\b", " ".join([*names, str(deal.get("title") or "")]), re.I):
        return False                                 # ("... eat free with a $20 day pass" is the meal)
    return not edible(_COND.sub(" ", _SERVICE.sub(" ", str(deal.get("title") or ""))))


def not_food(deal: dict) -> bool:
    """The row offers entry, an activity, a service or a room, and nothing to eat or drink."""
    return event_only(deal) or service_only(deal)


@lru_cache(maxsize=65536)
def _offers_event(title: str) -> bool:
    return bool(_EVENT_OFFER.search(title))


def event_only(deal: dict) -> bool:
    """True when what the row offers is entry or an activity and nothing to eat or drink. Conservative: a second offer
    beside it ("free pool and $5 Modelo"), any food or drink the row offers, or a meal it names ("Free pool with any lunch
    purchase") keeps the row for food asks. Pure."""
    title = str(deal.get("title") or "")
    if not _offers_event(title) or _MEAL_WORD.search(title) or re.search(r"\bdrink tickets?\b", title, re.I):
        return False
    rest = _EVENT_OFFER.sub(" ", title)
    # (the condition is cut only after an event offer opened the title: "Happy hour, with free pool" keeps "Happy hour")
    first = _EVENT_OFFER.search(title)
    head, tail = title[:first.start()], title[first.start():]
    rest = _EVENT_OFFER.sub(" ", head) + " " + _COND.sub(" ", _EVENT_OFFER.sub(" ", tail))
    if _ELSE.search(rest) or edible(rest):
        return False
    return not any(edible(_EVENT_OFFER.sub(" ", n)) and not _EVENT_OFFER.search(n) and not re.search(rf"\b{_ACT}\b", n, re.I)
                   for n in _names(deal))


# ---- chain offers and the asked meal
_MEAL_NAMES = {"lunch": r"lunch|midday", "dinner": r"dinner|supper", "breakfast": r"breakfast|brunch|morning",
               "brunch": r"brunch|breakfast"}
_MEAL_SPAN = {"breakfast": (5, 11.5), "brunch": (8, 15), "lunch": (10.5, 16), "dinner": (15.5, 23)}
MEAL_HOURS_MAX = 5.5          # a stated window this short that sits in the meal's hours is set for that meal
_LATER = re.compile(r"\btake[- ]?home\b|\bto[- ]go (?:entr[eé]es?|meals?|pasta)\b.{0,30}\bwith\b|\bfor later\b|\bgift\b|\bbounce ?back\b|"
                    r"\bnext (?:visit|order|purchase)\b|\bpower card purchase\b|\bdozen\b|\bbucket of (?:fresh|bagels)", re.I)
_KIDS_FREE = re.compile(r"^\W*kids?\b|\bkids?\b.{0,40}\bfree\b|\bfree kids?\b|\bkids? (?:combo|meal|menu)\b", re.I)
_HAPPY = re.compile(r"\b(?:happy|social) hours?\b", re.I)
_BREAKFAST = re.compile(r"\bbreakfast\b", re.I)
_FREEBIE = re.compile(r"(?:^\W*|:\s*)(?:\d+ )?(?:get (?:a )?)?(?:free|complimentary)\b|\bfree\b.{0,60}\bwith\b", re.I)
_BOGO = re.compile(r"\bbogo\b|\bbuy (?:one|1|two|2|any)\b|\b2[- ]for[- ]1\b", re.I)
_SIDE_ONLY = re.compile(r"\b(?:fries|tots|chips|dip|refills?|pie|cinnapack|soft drinks?|sodas?|teas?|lemonades?|coffees?|lattes?|"
                        r"shakes?|slushe?s|sundaes?|drinks?|mai tais?|ice creams?|cones?|churros?|do(?:ugh)?nuts?|cookies?|sauces?|guac(?:amole)?|breadsticks?|pretzels?|appetizers?)\b", re.I)
_UNIT = re.compile(r"\b(?:meals?|combos?|box(?:es)?|bundles?|platters?|plates?|bowls?|entr[eé]es?|buffet|3 for|3-course|\d for \$|"
                   r"value menu|duo|pairs?|\d[- ]courses?|pick (?:two|2)|choose|trio|mix (?:&|and|n) match|trifecta)\b", re.I)
_MAIN = re.compile(r"\b(?:burgers?|cheeseburgers?|sandwich(?:es)?|subs?|wraps?|tacos?|burritos?|quesadillas?|pizzas?|slices?|"
                   r"wings?|nuggets?|tenders?|chicken|ribs?|steaks?|sirloin|salads?|soups?|chili(?! ?s)|pasta|spaghetti|ravioli|"
                   r"noodles?|hot ?dogs?|chili dogs?|corn dogs?|fish|shrimp|salmon|sushi|rolls?|bowls?|melts?|patty|brisket|"
                   r"gyros?|falafel|philly|cheesesteaks?|meatloaf|pancakes?|omelet(?:te)?s?|bagels?|hot ?cakes|waffles?|"
                   r"biscuits?|baked potato(?:es)?|zingers|dumplings?|flatbreads?)\b", re.I)
_MORNING = re.compile(r"\bbreakfast|\bbrunch|\bpancakes?|\bbagels?|\bomelet|\bwaffles?|\bhot ?cakes|\beggs?\b|\bcoffee|\bbiscuits?|"
                      r"\bdonuts?|\bdoughnuts?|\bcroissants?|\bmuffins?", re.I)


_MORNING_DISH = re.compile(r"\b(?:pancakes?|bagels?|omelet(?:te)?s?|hot ?cakes|waffles?|biscuits?)\b", re.I)


_OTHER_MEAL = {"lunch": re.compile(r"\b(?:dinner|supper)\b", re.I), "dinner": re.compile(r"\blunch\b", re.I)}


def names_meal(deal: dict, meal: str) -> bool:
    """The offer is for this meal by its own words (title, summary, items, its typed terms) or by hours set for it. Pure."""
    from .rank import _hm, _title_dayparts
    if meal in (_title_dayparts(str(deal.get("title") or "")) or ()):
        return True                          # "(lunch to late night)" runs through dinner
    rx = re.compile(rf"\b(?:{_MEAL_NAMES.get(meal, re.escape(meal))})", re.I)
    if any(rx.search(s) for s in [str(deal.get("title") or ""), *_names(deal)]):
        return True
    a, b = _hm(deal.get("start_time")), _hm(deal.get("end_time"))
    lo, hi = _MEAL_SPAN.get(meal, (0, 24))
    return a is not None and b is not None and 0 < b - a <= MEAL_HOURS_MAX * 60 and a >= lo * 60 and b <= hi * 60


def general_chain(deal: dict, meal: str | None) -> bool:
    """A chain offer (brand scope) that is not for the asked meal (see the module doc). False with no meal asked, or the
    rule off. Pure."""
    from . import rank as R
    if not meal or not R.is_chain_offer(deal) or not chain_rule_on():
        return False
    title = str(deal.get("title") or "")
    if names_meal(deal, meal) and not _LATER.search(title):
        return False
    if _LATER.search(title) or _KIDS_FREE.search(title) or _HAPPY.search(title) or event_only(deal) or R.order_wide(deal):
        return True
    a, b = R._hm(deal.get("start_time")), R._hm(deal.get("end_time"))
    lo, hi = _MEAL_SPAN.get(meal, (0, 24))
    if a is not None and b is not None and a < b and (b <= lo * 60 or a >= hi * 60):
        return True                          # its stated hours end before the meal starts, or start after it
    if meal in ("breakfast", "brunch"):
        return not _MORNING.search(title)
    if _FREEBIE.search(title) and not _BOGO.search(title):
        return True                          # a perk on another order ("Free small chili with $5 purchase")
    if meal in _OTHER_MEAL and _OTHER_MEAL[meal].search(title):
        return True                          # "Lunch specials from $9.99" on a dinner ask
    if _BREAKFAST.search(title) and not _MAIN.search(re.sub(r"\bbreakfast \w+", " ", _MORNING_DISH.sub(" ", title))):
        return True                          # breakfast food on a lunch or dinner ask
    if _MAIN.search(title) or _UNIT.search(title):
        return False
    if _SIDE_ONLY.search(title) or R._ALCOHOL.search(title) or R.profile(deal).get("alcohol"):
        return True
    return False                             # nothing says it is not a meal ("Papa Pairings: two or more items $6.99")
