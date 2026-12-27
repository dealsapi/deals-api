"""Atlas intent reader: plain words -> filters. Deterministic, no LLM, no I/O. Every facet (items, cuisines and diets,
dayparts, categories, deal types, channels, styles) and the rewrites, negators, moments and holidays are the data of
ontology.json (atlas/ontology.py), with the ids ingest stores in the deals' tags. Round 12 keys: "exclude" (what a
negation ruled out: {"items", "cuisines", "categories"}), "read_as" ([(said, read as)]: rewrites and corrected
misspellings), "sit_down" ("date night", "fancy"); deal_types also "percent_off", "combo", "everyday".

    parse(text, local_now) -> {
      "dayparts": [...],            store.DAYPARTS; from the words, else from the clock at `when`
      "daypart_source": "text" | "clock",
      "categories": [...],          store.CATEGORIES named in the words
      "cuisines": [...], "items": [...],   canonical singular words ("taco", "oyster", "mexican")
      "max_price": float | None,    "under $10", "$5 beer", "10 bucks or less"
      "cheap": bool,                "cheap", "best value": weight deal value more
      "deal_words": bool,           (m67) the words ask for an offer: deals, specials, happy hour, discount, promo
      "when": aware datetime | None the moment the ask is about, when the words name one ("Thursday 5:30pm",
                                    "tomorrow morning"). A daypart word alone ("happy hour", "breakfast") never
                                    moves the clock: it filters, and each deal keeps its real status ("starts at
                                    4pm", "tomorrow 7-11am").
      "when_source": "now" | "text"
      "about_now": bool,            False when the ask is about another time
      "place": str | None,          "near Times Square" -> "Times Square"; never "me" / "here"
      "place_explicit": bool,       the place followed a preposition (near / in / at ...)
      "place_prep": str | None,     that preposition ("near", "in", "around", "at", ...): with the caller's position
                                    known, search.py only goes there after in / near / around (a venue follows "at")
      "max_price_strict": bool,     "under $10" (below 10) rather than "$10 or less" / "up to $10" (10 included)
      "leftover": str,              the words nothing above recognised, in order ("late night food deals
                                    Williamsburg" -> "Williamsburg"; "City Tacos" -> "City"): a venue or place
                                    name the caller may want (search.py resolves it; nothing is assumed here)
      "near_me": bool,              the words said "near me" / "around here" (needs the caller's lat/lon)
      "channels": [...],            how they want to get it: "online" (order online / in the app), "delivery", "pickup"
      "deal_types": [...],          "bogo" (BOGO, 2 for 1, half off the second), "free" (a free item)
      "audiences": [...],           who the offer is for: "kids" (kids eat free), "student", "senior", "industry" ...
      "quick": bool,                "something quick", "grab and go", "fast food": counter service first
      "group": bool,                "for the family", "for a group": party-size offers (family feasts) are not put last
      "meal": str | None,           the meal word of the ask (breakfast | brunch | lunch | dinner), from the words only
      "by_slice": bool,             "slice", "slice of pizza", "dollar slice": a slice, not a whole pie (round 8)
      "mode": "find" | "best",      find = "what, near me" (an item, cuisine, meal, food/coffee/dessert, or a channel):
                                    grouped, filled to 15 (docs/ATLAS.md "Find mode"); best = the best deal right now
    }
"drinks" means bar drinks; with a coffee, tea or boba word in the ask the category is coffee only.
`local_now` is the wall clock where the person is (aware datetime). Everything is computed on that clock.
"""
import re
from datetime import date, datetime, timedelta

from . import ontology as _lex

DAYPARTS = ("breakfast", "brunch", "lunch", "happy_hour", "dinner", "late_night")

# representative time used when the ask names a daypart that is not on right now, and its usual window (minutes)
ANCHOR = {"breakfast": (8, 30), "brunch": (11, 30), "lunch": (12, 30), "happy_hour": (17, 0), "dinner": (19, 0),
          "late_night": (22, 30)}
WINDOW = {"breakfast": (5 * 60, 11 * 60), "brunch": (10 * 60, 15 * 60), "lunch": (11 * 60, 15 * 60),
          "happy_hour": (15 * 60, 19 * 60), "dinner": (17 * 60, 22 * 60), "late_night": (22 * 60, 26 * 60)}

# every facet of the ask (daypart, category, item, cuisine and diet, deal type, channel, style) is data: the synonym
# patterns and phrase lists of ontology.json, whose ids are the ids ingest stores in the deals' tags
_DAYPART_RX = _lex.facet("daypart")
_CATEGORY_RX = _lex.facet("category")      # a meal word alone ("breakfast") names the daypart, not "food"
_ITEM_RX = _lex.facet("item")              # canonical item -> pattern
_CUISINE_RX = _lex.facet("cuisine")
_NEAR_ME = re.compile(r"\b(?:near(?:by| ?to)? (?:me|here|us)|nearby|around (?:me|here|us)|close(?: to(?: me| here| us|\W*$)|\s?by(?: me| here| us)?)|"
                      r"in (?:my|this|the) (?:area|neighbou?rhood|hood)|within walking distance|walking distance|"
                      r"(?:near|around|by|at|from) my (?:location|place|office|hotel|house|apartment|work)|"
                      r"where i am|my (?:current )?location|around the corner|in the area|close to where i am)\b", re.I)
_PLACE = re.compile(r"\b(near|around|close to|by|next to|outside|in|at)\s+((?:the\s+)?[A-Za-z0-9][\w'’.&-]*(?:[ ,]+[\w'’.&-]+){0,6})",
                    re.I)
_NOT_PLACE = re.compile(r"^(?:me|here|us|my|this|that|a|an|there|town|general|particular|total|budget|mind|"
                        r"\d+\s*(?:min|minute|hour|hr)s?|an?\s+(?:hour|minute|bit|while)|advance|store|person|app|"
                        r"the (?:app|morning|afternoon|evening|area|neighbou?rhood|hood|city|mood)|order|stock|time(?! out\b)|"
                        r"happy hour|lunch|dinner|breakfast|brunch|bulk|cash|half)\b", re.I)
_WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3,
             "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
_WEEKDAY_RX = re.compile(r"\b(?:(this|next|on)\s+)?(" + "|".join(sorted(_WEEKDAYS, key=len, reverse=True)) + r")(?:day)?s?\b", re.I)
# a bare number after "at" is an hour only when the words end there or go on as an ask does, never as a name does ("7 Grand")
_HOUR_ENDS = (r"(?=\s*(?:$|[^\w\s$&']|(?:or|and|to|till?|until|in|near|at|around|by|close|next|on|for|with|under|please|o'?clock|sharp|ish|"
              r"tonight|today|tomorrow|this|now|cheap|deals?|specials?|happy|dinner|lunch|brunch|breakfast|drinks?|food|"
              r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*)\b))")
_CLOCK_RX = re.compile(r"\b(?:at|around|by|after|before|@)?\s*(?<![$\d.])(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])|"
                       r"(?:\b(?:at|around|by|@)\s+|(?<![\d$£€.:/]))(\d{1,2}):(\d{2})\b|\b(?:at|around|by|@|before|after|until|till)\s+(\d{1,2})(?:ish)?\b" + _HOUR_ENDS, re.I)
_SAID_TIME = re.compile(r"\b(?:at|around|by|before|after|until|till|from|to)\s+(?:about\s+)?(?:\d{1,2}(?::\d{2})?\s*[ap]\.?m\b\.?|"
                        r"(?:\d{1,2}(?::\d{2})?(?:\s*(?:or|to|-)\s*\d{1,2}(?::\d{2})?)?(?:ish|\s+o'?clock)?|noon|midday|midnight|sunset|"
                        r"dusk|night|home)" + _HOUR_ENDS + ")", re.I)
_PRICE_RX = [
    re.compile(r"(?:under|below|less than|max(?:imum)?|up to|no more than|at most|<=?|within|cheaper than)\s*\$?\s?(\d{1,3}(?:\.\d{1,2})?)"
               r"(?!\s*(?:min|minute|hour|hr|block|mile|km|m\b|%))", re.I),
    re.compile(r"\$\s?(\d{1,3}(?:\.\d{1,2})?)\s*(?:or (?:less|under|below)|max|tops|budget|and under)", re.I),
    re.compile(r"(\d{1,3})[\s-]*(?:bucks|dollars?)\s*(?:or (?:less|under)|max|tops)?", re.I),   # "5 dollar lunch"
    re.compile(r"\$\s?(\d{1,3}(?:\.\d{1,2})?)(?!\s*off)", re.I),       # "$5 beer", "$1 oysters": the price they want
]
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
              "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
              "fifty": 50}
_WORD_PRICE = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")(?=[\s-]*(?:dollars?|bucks)\b)", re.I)
_DEAL_WORDS = re.compile(r"\b(?:deals?|specials?|happy\s?hours?|hh|discount(?:s|ed)?|offers?|promos?|promotions?|"
                         r"coupons?|bogo|2[- ]for[- ]1|two for one|half[- ]off|half[- ]price|sales?|steals?)\b|% off",
                         re.I)
_CHEAP = re.compile(r"\b(?:cheap(?:est|er)?|best (?:value|deal|bang)|bargains?|budget|inexpensive|affordable|broke|"
                    r"good and cheap|on a budget|steals?)\b", re.I)
_CHANNEL_RX = _lex.facet("channel")        # online / delivery / pickup: a "find" ask about food (rank.channel_fit)
_DEALTYPE_RX = _lex.facet("deal_type")     # bogo, free, percent_off, combo, everyday: rank.deal_type_fit
_AUDIENCE_RX = _lex.facet("audience")       # kids, student, senior, military, industry ...: who the offer is for
_I_AM = r"\b(?:i['’]?m|i am|we['’]?re|we are|as|i(?= work\b)|we(?= work\b))\s+(?:both\s+|all\s+)?(?:an?\s+)?(?:\w+\s+){0,2}?"
_DISCOUNT = re.compile(r"\bdiscounts?\b")
_ANY_GROUP = "|".join(rx for c, rx in _AUDIENCE_RX if c != "kids")
# "not a student", "veterans park", "police station", "cop a deal": words of a group that name none
_NO_GROUP = re.compile(rf"\bnot (?:an? |for )?(?:{_ANY_GROUP})\b|\bcop (?=an?\b|some\b)|\b(?:{_ANY_GROUP}) (?:park|station|base|plaza|"
                       r"center|union|memorial|stadium|museum|bridge|hospital|housing|st|street|ave|avenue|blvd|boulevard|pkwy|parkway|hwy|highway)\b")
_ITS_OFFER = r"(?:discounts?|deals?|specials?|offers?|free|menus?|nights?|happy hour|early birds?|eats|rates?|prices?|pricing|perks?|ids?)\b"
# a clear ask for a group's own offers: "military lunch deals", "55 and over specials", "deals for local teachers"
_ASKS_FOR = {c: re.compile(rf"\b(?:{rx})\+?(?: (?:and|&|or) \w+)?(?: (?!(?:for|to|at|wants?|needs?)\b)\w+)? {_ITS_OFFER}|"
                           rf"\b{_ITS_OFFER}(?: \w+){{0,2}}? for (?:(?:the|an?|all|local|retired) )*(?:{rx})")
             for c, rx in _AUDIENCE_RX if c != "kids"}
_QUICK = _lex.style_rx("quick")          # "something quick": counter service first (ontology.json style facet)
_SIT_DOWN = _lex.style_rx("sit_down")    # "date night", "fancy": a sit-down place, not a counter (rank.rank_find)
_GROUP = _lex.style_rx("group")          # "for the family", "for a group": party-size offers are wanted (rank.rank_find)
# (2026-11-23 panel baseline: group asks 17% correct) a head count of two or more: "for 5 people", "to feed 4 people",
# "party of 6", "4 of us", "for 8 guests". The style words above have "for 4" / "for 6" but no count with "people", so
# "dinner deal for 5 people" and "lunch deals for 8 people" were read as one person's asks
# (review of #56) three or more: two people are a couple, not a group ("2 people deal", "two of us happy hour"; see
# _COUPLE), so a head count of 2 no longer turns one person's formats into "one-person offers" for them
_NUM_W = r"(?:[3-9]|1\d|20|three|four|five|six|seven|eight|nine|ten|eleven|twelve|a dozen)"
_PARTY_N = re.compile(rf"\b{_NUM_W}\s+(?:(?:hungry|thirsty)\s+)?(?:people|persons|ppl|guests|adults|of us|kids|friends|"
                      rf"coworkers|colleagues|(?<!five )(?<!\b5 )guys|girls|ladies|dudes|boys|teens|teenagers|students)\b|"
                      # (review of #58) a drinks order for a head count: "late night drinks for 5", "bottle service for
                      # 10", "pitchers for 6" (were one person's asks; "drinks for 6" was caught by the style words only)
                      rf"\b(?:drinks|beers?|cocktails|rounds?|pitchers|shots|wine|bottle service|happy hour|apps|"
                      rf"appetizers|wings|pizzas?|tacos)\s+for\s+{_NUM_W}\b(?!\s*(?:dollars?|bucks|\$|%|[ap]\.?m\b|"
                      rf"o'?clock|:))|"
                      rf"\bwith (?:the )?(?:girls|guys|boys|ladies|gang|crew|squad)\b|"
                      rf"\b(?:party|group|table|family) of\s+{_NUM_W}\b|\bfeeds?\s+{_NUM_W}\b|"
                      rf"\b(?:to\s+)?feed(?:ing)?\s+(?:the\s+)?(?:{_NUM_W}|everyone|everybody|a crowd|the (?:family|team|office))\b|"
                      # (panel 57, plain-language asks) "lunch for 8", "dinner for 3", "takeout for 10": a meal or an
                      # order for a head count (never a price: "2 for $6", "for 5 dollars" have no meal word before
                      # "for", and a "$" or "dollars" after the number is not a head count)
                      rf"\b(?:breakfast|brunch|lunch|dinner|supper|food|meals?|eats|snacks|takeout|take-out|catering|"
                      rf"order|reservations?)\s+for\s+{_NUM_W}\b(?!\s*(?:dollars?|bucks|\$|%|[ap]\.?m\b|o'?clock|:))|"
                      rf"\b(?:feed|feeding|for|with)\s+(?:the|my|our)\s+(?:whole\s+)?(?:team|office|crew|gang|kids|"
                      rf"family|squad|coworkers|friends|staff)\b|\bwith (?:friends|coworkers|colleagues)\b|"
                      rf"\bfor (?:everyone|everybody)\b",
                      re.I)
# (panel 57) a food ask said without a food word: "need to feed 6 people cheap", "how do I feed 10 kids", "catering for
# 20 people", "I'm starving". Live, "need to feed 6 people cheap" was a group ask with no food in it, so its 8 rows were
# happy-hour drinks and no group note was said. With no item, cuisine, category or meal named, these words are "food".
_FOOD_ASK = re.compile(r"\b(?:feed(?:s|ing)?|cater(?:s|ing)?|potluck|starving|starved|famished|"
                       r"(?:big|large|bulk|group) (?:food )?order)\b", re.I)
# (review of #56) a couple: the style words make "for two", "couple" and "date night" group asks (a family offer
# first, 2026-11-20). For two people one person's formats (a meal deal, an entree special) still fit, so a couple's
# ask keeps that order and is never told "these are one-person offers" (rank.group_fit, search.group_note).
_COUPLE = re.compile(r"\b(?:for (?:two|2|us two|the two of us)|couples?|date night|(?:two|2) (?:people|persons|ppl|"
                     r"guests|adults|of us)|"
                     # (review of #58) "me and my wife want sushi", "dinner with my boyfriend", "my husband and i"
                     r"(?:me and|with) my (?:wife|husband|girlfriend|boyfriend|partner|fianc[eé]e?|spouse|date|gf|bf)|"
                     r"my (?:wife|husband|girlfriend|boyfriend|partner|fianc[eé]e?|spouse|gf|bf) and (?:i|me))\b", re.I)
_BIGGER = re.compile(r"\b(?:famil(?:y|ies)|group|party|crowd|team|office|everyone|everybody|kids)\b", re.I)
# (2026-12-24) the whole ask is one of these: a closed list by design (rank.wrong_for_two rows go last); any other ask is not touched
_FOR_TWO = re.compile(r"(?:(?:a|the|our|good|best|nice) )*(?:date night(?: dinner)?|romantic (?:dinner(?: for (?:two|2))?|meal)|anniversary dinner|(?:table|dinner) for (?:two|2)|"
                      r"dinner with my (?:wife|husband|girlfriend|boyfriend|partner))(?: (?:deals?|specials?|tonight|today|near me|nearby))*"
                      r"(?: (?:in|near) (?!.*\b(?:with|for|and|or|no|not)\b)[^\d$]+)?[\s.!?]*", re.I)
# items that are bar drinks (every dish under "alcohol" in the taxonomy), or (oysters) a happy-hour staple: an ask
# about one of these stays a "best deal" ask
DRINK_ITEMS = {"oyster"} | {d for d in _lex.DISH if "alcohol" in _lex.ancestors(d)}
MEALS = ("breakfast", "brunch", "lunch", "dinner")
PASSABLE_MEALS = ("breakfast", "brunch", "lunch")   # meals whose WINDOW can be over for the day (search._say_find says so)


_WB: dict = {}


def _wb(rx: str):
    """A facet's synonym pattern as a whole-word regex, compiled once. (2026-12-04) parse and leftover built these
    with re.search(f"...") on every ask: about 450 distinct patterns, and past 512 the `re` module empties its cache,
    so every ask recompiled most of them (the cold p95 of PR #107: 661 ms against 452 ms once it added dishes)."""
    got = _WB.get(rx)
    if got is None:
        got = _WB[rx] = re.compile(rf"\b(?:{rx})\b", re.I)
    return got


_ASKABLE = {c: k for k, (c, _rx) in enumerate(_ITEM_RX)}     # ask-able dishes, in ontology order
_OWN = {c: re.compile(rf"\b(?:{rx})\b", re.I) for c, rx in _ITEM_RX + _CUISINE_RX}


class _Hit:
    """A match of DishRx, with the re.Match methods the read path uses (start, end, span, group)."""
    __slots__ = ("_s", "_a", "_b")

    def __init__(self, s: str, a: int, b: int):
        self._s, self._a, self._b = s, a, b

    def start(self, g=0):
        return self._a

    def end(self, g=0):
        return self._b

    def span(self, g=0):
        return self._a, self._b

    def group(self, g=0):
        return self._s[self._a:self._b]


class DishRx:
    """The words of an asked dish in a text, read by the links' own rule matcher (ontology.dish_spans), never by a
    second synonym list: a span counts when the dish it names answers the ask through the taxonomy (the dish, anything
    narrower: "burger" reads "Quarter Pounder"; an ask_parent dish its parent's too; a bundle that contains it), and
    only where the matcher placed it ("chicken" is not read inside "chicken-fried steak", "oyster" not in "oyster
    bar"). The read path's positional checks (head of the title, the price of the asked item, which day an item is
    tied to: rank.head_hit, _price_for_ask, item_days) take this where they took a regex: search / finditer /
    fullmatch / match. `unguarded()`: a venue's name, where "Taco Shack" does say tacos."""

    def __init__(self, ask: str, guard: bool = True):
        self.ask, self.guard = ask, guard
        self._ung = None
        self.ids = _lex.reach(ask) | _lex.bundles_for(ask)
        self.pattern = f"dish:{ask}"
        # a fast pre-check over the raw words (every pattern of the dishes it answers): most texts name none of them
        self._pre = re.compile(r"\b(?:" + "|".join(f"(?:{_lex._pattern(_lex.DISH[x])})" for x in sorted(self.ids)) + r")\b", re.I)

    def unguarded(self) -> "DishRx":
        # (2026-12-04) built once: each new one compiles the pre-check over every dish it answers, and rank.venue_is
        # asked for one per venue (20,000 compiles over the 64 benchmark asks)
        if not self.guard:
            return self
        if self._ung is None:
            self._ung = DishRx(self.ask, guard=False)
        return self._ung

    def finditer(self, text, pos: int = 0, endpos: int | None = None):
        text = str(text or "")
        if text.isascii() and not self._pre.search(text):
            return iter(())
        end = len(text) if endpos is None else endpos
        return iter([_Hit(text, a, b) for a, b, ids in _lex.dish_spans(text, self.guard)
                     if ids & self.ids and a >= pos and b <= end])

    def search(self, text, pos: int = 0, endpos: int | None = None):
        return next(self.finditer(text, pos, endpos), None)

    def match(self, text, pos: int = 0):
        return next((h for h in self.finditer(text, pos) if h.start() == pos), None)

    def fullmatch(self, text):
        text = str(text or "")
        return next((h for h in self.finditer(text) if h.start() == 0 and h.end() == len(text)), None)


_DISH_RXS: dict = {}


def pattern_for(canonical: str):
    """How the read path finds an asked thing in a deal's words: for a dish of the taxonomy a DishRx (the links' own
    matcher, reaching narrower dishes and bundles that hold it); for a cuisine word its compiled synonym pattern."""
    c = str(canonical).lower()
    if c in _lex.DISH:
        if c not in _DISH_RXS:
            _DISH_RXS[c] = DishRx(c)
        return _DISH_RXS[c]
    return _OWN.get(c)


def daypart_at(t: datetime) -> str:
    """The daypart a clock time falls in (weekend late mornings are brunch)."""
    m = t.hour * 60 + t.minute
    if m < 5 * 60:
        return "late_night"
    if m < 10 * 60 + 30:
        return "brunch" if t.weekday() >= 5 and m >= 10 * 60 else "breakfast"
    if m < 15 * 60:
        return "brunch" if t.weekday() >= 5 and m < 14 * 60 else "lunch"
    if m < 18 * 60:
        return "happy_hour"
    if m < 22 * 60:
        return "dinner"
    return "late_night"


def _at(day: datetime, h: int, m: int = 0) -> datetime:
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


_MOMENTS = _lex.moments()
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_WORDS = "january|february|march|april|june|july|august|september|sept|october|november|december|" + "|".join(_MONTHS)
_MONTH_DAY = re.compile(r"\b(" + _MONTH_WORDS + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?!\s*(?:%|\$|bucks|dollars|pm|am|:))", re.I)


def _month_day(m, today: date) -> date | None:
    """"dec 24" -> the next Dec 24 on or after today (None for a day the month does not have)."""
    mo, d = _MONTHS.index(m.group(1).lower()[:3]) + 1, int(m.group(2))
    for y in (today.year, today.year + 1):
        try:
            got = date(y, mo, d)
        except ValueError:
            return None
        if got >= today:
            return got
    return None


def _clock_time(text: str) -> tuple[int, int, bool] | None:
    """(hour, minute, explicit am/pm) from "5:30pm", "at 7", "at 17:30"; "noon"/"midnight" too."""
    if re.search(r"\bnoon\b|\bmidday\b", text, re.I):
        return 12, 0, True
    if re.search(r"(?<!after )(?<!past )\bmidnight\b(?! (?:snacks?|food|eats|munchies|bites?))", text, re.I):
        return 0, 0, True
    m = _CLOCK_RX.search(text)
    if not m:
        return None
    if m.group(1):
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()[0]
        if not 1 <= h <= 12 or mi > 59:
            return None
        return (h % 12) + (12 if ap == "p" else 0), mi, True
    h, mi = (int(m.group(4)), int(m.group(5))) if m.group(4) else (int(m.group(6)), 0)
    if h > 23 or mi > 59:
        return None
    return h, mi, h > 12 or h == 0


def _when(text: str, now: datetime, dayparts: list[str]) -> tuple[datetime | None, str, bool]:
    """(when, source, a day word was used). The moment the words point at, or (None, "now", False)."""
    low = text.lower()
    day, day_word = now, False
    named = _lex.named_day(low, now.date())
    md = _MONTH_DAY.search(low)
    if re.search(r"\byesterday(?![-\w])|\blast night\b", low):
        day, day_word = now - timedelta(days=1), True       # in the past: the caller's range check says so plainly
    elif re.search(r"\bday after tomorrow\b", low):
        day, day_word = now + timedelta(days=2), True
    elif re.search(r"\b(?:tomorrow|tmrw|tmw)\b", low):
        day, day_word = now + timedelta(days=1), True
    elif named or md:
        # a date in words: a holiday by name ("christmas eve 7pm", "thanksgiving") or "dec 24", "nov 26th"
        d = named[0] if named else _month_day(md, now.date())
        if d is not None:
            day, day_word = now + timedelta(days=(d - now.date()).days), True
    else:
        m = _WEEKDAY_RX.search(low)
        if m:
            delta = (_WEEKDAYS[m.group(2).lower()] - now.weekday()) % 7
            if (m.group(1) or "").lower() == "next" and delta == 0:
                delta = 7
            day, day_word = now + timedelta(days=delta), True
        elif re.search(r"\bthis weekend\b|\bweekend\b", low) and now.weekday() < 5:
            day, day_word = now + timedelta(days=5 - now.weekday()), True

    ct = _clock_time(low)
    if ct:
        h, mi, explicit = ct
        if not explicit and h < 12:
            # "at 7" with no am/pm: morning for breakfast asks, otherwise the next 7 o'clock that makes sense
            evening = not ({"breakfast", "brunch"} & set(dayparts)) and (h < 7 or (not day_word and now.hour >= h))
            if evening or ({"dinner", "happy_hour", "late_night"} & set(dayparts) and h < 12):
                h += 12
        t = _at(day, h, mi)
        if not day_word and t < now - timedelta(minutes=30):
            t += timedelta(days=1)
        return t, "text", True

    m = re.search(r"\bin (?:about |around )?(\d{1,3}|an?|half an|a couple(?: of)?|a few) ?(min(?:ute)?s?|h(?:ou)?rs?)\b", low)
    if m:
        q = m.group(1)
        n = 0.5 if q.startswith("half") else 2 if "couple" in q else 3 if "few" in q else 1 if q in ("a", "an") else int(q)
        return now + (timedelta(hours=n) if m.group(2).startswith("h") else timedelta(minutes=n)), "text", True
    if re.search(r"\bin an? (?:hour|bit|while)\b|\bin a little\b|\blater\b(?! today| tonight)", low) and not day_word:
        return now + timedelta(hours=1), "text", True

    # a part of the day in words ("tonight", "this morning", "after work"): ontology.json `moments`, first match wins
    plain = re.sub(r"late[- ]?night|date night", " ", low)
    part = next((hm for rx, hm in _MOMENTS if rx.search(plain)), None)
    if part:
        if not day_word and now.hour < NIGHT_ENDS_H and re.search(r"\btonight\b", plain):
            return None, "now", False         # said at 00:30: the night still going on, not the evening to come
        t = _at(day, *part)
        if not day_word and now <= t <= now + MOMENT_NOW_WITHIN:
            # (2026-12-14, real-use eval) "cheap tacos tonight" said at 6:30pm, "dollar oysters tonight" at 5:30pm: the
            # part of the day has begun or is about to, so it means now. Moving the ask to 7pm dropped every deal that
            # ends by then (four Williamsburg oyster happy hours) and asked about a moment nobody said
            return None, "now", False
        if not day_word and t < now:
            # "tonight" said at 9pm, "this morning" said at 10am: it means now
            return (None, "now", False) if now.hour >= part[0] and (now - t) < timedelta(hours=6) else (t + timedelta(days=1), "text", True)
        return t, "text", True

    if day_word:
        dp = next((d for d in dayparts), None)
        h, mi = ANCHOR[dp] if dp else (20, 0) if named and named[1].endswith("Eve") else (12, 30)
        if day.date() == now.date():
            return None, "now", False       # "Monday" said on a Monday with no time: today, now
        return _at(day, h, mi), "text", True
    return None, "now", False


NIGHT_ENDS_H = 5        # before this hour the night of the day before is still going on (rank.NIGHT_END)
_DAY_NAMES = r"(mon|tue|wed|thu|fri|sat|sun)(?:day|sday|nesday|rsday|urday|s|rs)?s?"
_TWO_DAYS = re.compile(rf"\b{_DAY_NAMES}\s*(?:-|–|&|to|or|and|through|thru)\s*{_DAY_NAMES}\b")


def _span(low: str, now: datetime, when: datetime | None) -> tuple[datetime, datetime] | None:
    """(2026-12-22, docs/DECISIONS.md "Another day's deals are not part of the answer") (from, to) when the words name a
    stretch of days, not a moment: "this weekend", "this week", "friday or saturday", "tomorrow" with no hour. `when` is
    then only the point the answer is worded around; a deal on at any time inside the stretch fits (rank.span_moment)."""
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    wd = now.weekday()

    def days(first: int, n: int):
        a = day0 + timedelta(days=first)
        return max(a, now), a + timedelta(days=n)
    if _clock_time(low):
        return None
    if re.search(r"\btonight\b", low) and not re.search(r"\blate(?:r|st)?\b", low):
        # an evening, from the first happy hours on: `when` alone (19:00) lost the 4-7pm ones. After midnight it is the
        # night still going on (_when: now), so what is on now
        return (max(now, _at(now, 17, 0)), day0 + timedelta(days=1)) if now.hour >= NIGHT_ENDS_H else None
    if re.search(r"\bnext week\b(?!end)", low):
        return days(7 - wd, 7)
    if re.search(r"\bweekend\b", low):
        return days((when.date() - now.date()).days - when.weekday() + 5 if when else 5 - wd, 2)
    if re.search(r"\b(?:this|all|during the|rest of the|later this) week\b", low):
        return days(0, 7 - wd if wd < 6 else 7)
    if any(rx.search(re.sub(r"late[- ]?night|date night", " ", low)) for rx, _hm in _MOMENTS):
        return None                       # "tomorrow night", "friday after work": a part of one day
    m = _TWO_DAYS.search(low)
    if m:
        a, b = _WEEKDAYS[m[1]], _WEEKDAYS[m[2]]
        n = (b - a) % 7 + 1
        if (wd - a) % 7 < n:              # inside it today
            return days(0, (b - wd) % 7 + 1)
        return days((a - wd) % 7, n)
    if when is not None and when.date() != now.date():
        return days((when.date() - now.date()).days, 1) if when > now else None
    return None


def when_words(text: str | None, local_now: datetime) -> datetime | None:
    """A moment said in plain words, on the clock where the person is: "thursday 5pm", "tomorrow 8am", "tonight",
    "friday 6pm", "in 2 hours", "tomorrow lunch", "5:30pm". None when the words name no time. A weekday whose time
    has already passed today means next week ("monday 9am" asked on Monday evening); a bare clock time that has
    passed means tomorrow; "tonight" said at night means now."""
    low = _lex.rewrite(re.sub(r"\s+", " ", str(text or "")).strip().lower()[:80])[0]     # "mañana a las 6pm"
    if not low:
        return None
    dayparts = [d for d, rx in _DAYPART_RX if _wb(rx).search(low)]
    t, _, _ = _when(low, local_now, dayparts)
    if t is None:
        if re.search(r"\btonight\b|\bthis (?:morning|afternoon|evening)\b|\btoday\b|\bnow\b|\b(?:mon|tue|wed|thu|fri|sat|sun)", low) \
                and not dayparts:
            return local_now
        if dayparts:
            t = _at(local_now, *ANCHOR[dayparts[0]])
            return t if t >= local_now - timedelta(minutes=30) else t + timedelta(days=1)
        return None
    if _WEEKDAY_RX.search(low) and t.date() == local_now.date() and t < local_now - timedelta(minutes=30):
        t += timedelta(days=7)
    return t


def _things(low: str) -> tuple[list, list, list]:
    """(items, cuisines, categories) named in lower-case words."""
    # the dishes named, read like a deal's words (ontology.dishes_in: the longest reading wins, "chicken-fried steak"
    # is steak), then only the narrowest of a chain ("chicken sandwich" is not also chicken and sandwich; "birria
    # tacos" not also tacos): a broader dish the words name only as part of a narrower one adds nothing
    got = _lex.dishes_in(low, guard=False)
    # (2026-12-04) a bare "pitchers" is an ask for pitchers of anything, not also for beer (the dish the links read
    # inside the same word); "pitcher of margaritas" names both
    bare = {w for d, w in got if _lex.DISH[d].get("inner") == "all" and re.fullmatch(rf"{re.escape(d)}(?:e?s)?", w)}
    items = sorted((d for d, w in got if d in _ASKABLE and not (w in bare and _lex.DISH[d].get("inner") != "all")),
                   key=_ASKABLE.get)
    items = [i for i in items if not any(i in _lex.ancestors(j) for j in items if j != i)]
    # (review of #114) a pour named with a drink of its own family is not a second thing asked for: "draft IPA",
    # "guinness on draft" (ontology `pour`). As two items the ask took every draft beer beside the IPAs
    for p in [i for i in items if _lex.DISH[i].get("pour")]:
        fam = set(_lex.parents(p))
        if any(j != p and (_lex.ancestors(j) | {j}) & fam for j in items):
            items.remove(p)
    cuisines = [c for c, rx in _CUISINE_RX if _wb(rx).search(low)]
    cats = [c for c, rx in _CATEGORY_RX if _wb(rx).search(low)]
    if "food" in cats and len(cats) > 1 and not re.search(r"\b(?:food|eats?|bites?|meals?|hungry|grub|snacks?)\b", low):
        cats.remove("food")      # "lunch" alone implies food; with "coffee" also named, coffee is the ask
    if items and "food" in cats and re.search(r"\bfood\b", low) is None:
        cats.remove("food")      # "taco dinner": the item is the filter, the meal word adds nothing
    if items:
        # "wings and beer": the items are the filter; keep a category only when its own generic word is there
        generic = {"drinks": r"drinks?|drinking|booze|bars?|pubs?", "coffee": r"caf[eé]s?|caffeine",
                   "dessert": r"desserts?|sweets?", "food": r"food|eats?|bites?|meals?|grub|snacks?"}
        cats = [c for c in cats if re.search(rf"\b(?:{generic[c]})\b", low)]
        # (review of #24) the generic word only inside a dish's own name adds nothing: "soft drinks", "well drinks",
        # "fountain drinks" are the dish, not also "bar drinks"
        rest = low
        for _d, w in _lex.dishes_in(low, guard=False):
            rest = rest.replace(w, " ")
        cats = [c for c in cats if re.search(rf"\b(?:{generic[c]})\b", rest)]
    if "drinks" in cats and ("coffee" in cats or re.search(r"\b(?:coffees?|lattes?|teas?|boba|matcha|espressos?|cold brews?)\b", low)) and not re.search(r"\b(?:beers?|wines?|cocktails?|booze|bars?|pubs?|shots?|"
                                                                r"margaritas?|martinis?|happy\s*hours?)\b", low):
        cats.remove("drinks")    # "coffee drinks", "boba drinks": not the bar kind
    return items, cuisines, cats


# ---- reading the words before the rules: ontology rewrites, misspellings, exclusions (docs/ATLAS.md "Reading the words")
_NEG_END = re.compile(r"[,.;!?]|\b(?:but|please|near|in|at|around|for|under|tonight|today|tomorrow|now|with|thanks|instead|"
                      r"just|only|either)\b", re.I)
_VOCAB_START = None
_FUZZY_VOCAB = None


def _vocab_start():
    """A phrase that starts with ask vocabulary (an item, cuisine, kind of deal, daypart or style word)."""
    global _VOCAB_START
    if _VOCAB_START is None:
        alts = [rx for _, rx in _ITEM_RX + _CUISINE_RX + _CATEGORY_RX + _DAYPART_RX] + \
               [_QUICK.pattern, _SIT_DOWN.pattern]
        _VOCAB_START = re.compile(r"(?:(?:the|a|an|any|more)\s+)?(?:" + "|".join(f"(?:{a})" for a in alts) + r")\b", re.I)
    return _VOCAB_START


def _fuzzy_vocab() -> frozenset:
    """Words a misspelling may be corrected to: the canonical items, cuisine and diet words, ontology fuzzy_words."""
    global _FUZZY_VOCAB
    if _FUZZY_VOCAB is None:
        words = set(_lex.FUZZY_WORDS) | {c for c, _rx in _CATEGORY_RX}
        # (never a dish of ontology `no_typo_items`: with "chai", "lager", "prime rib", "matcha" as targets, "chain",
        # "larger", "price" and "match" were "corrected" into them; review of #114)
        skip = set(_lex._DATA.get("no_typo_items") or ())
        for c, _rx in [x for x in _ITEM_RX if not _lex.DISH[x[0]].get("brand") and x[0] not in skip] + _CUISINE_RX:
            for w in c.split():
                words |= {w, w + "s"}
        for e in _lex._DATA["facets"]["cuisine"]:
            words |= {w for p in e["words"] for w in p.lower().split()}
        _FUZZY_VOCAB = frozenset(w for w in words if len(w) >= 4)
    return _FUZZY_VOCAB


def _place_word(w: str) -> bool:
    """(review of #97) A word that names a city on its own and must never be "corrected" to a food word: a nickname
    of atlas/places.py ALIASES ("Vegas" was read as "vegan", so "cheap eats in Vegas" searched nowhere) or one of the
    200 benchmark cities ("Tempe" is not "tempeh"). Pure but for the bundled table."""
    try:
        from . import places as _pl
        k = _pl.norm(w)
        return k in _pl.ALIASES or any(p["pop"] for p in _pl.find(k))
    except Exception:  # noqa: BLE001 - no table: nothing is a place word, as before
        return False


def _prepare(text: str | None, fuzzy: bool = True) -> tuple[str, list[str], list[tuple[str, str]]]:
    """The ask as the rules below read it: (positive words, excluded phrases, [(said, read as)]).
    1. ontology rewrites: Spanish, slang and shorthand to the canonical words ("hora feliz" -> "happy hour");
    2. misspellings (fuzzy=True): a word nothing recognises that is one edit from a vocabulary word ("pizzza");
       tried before any venue-name reading of the leftover words (search.unknown_venue);
    3. exclusions: a negator ("not", "no", "anything but", "without" ...) followed by vocabulary is taken out of the
       positive words and returned on its own ("not pizza" -> "", ["pizza"]). "no more than $10" is not one: no
       vocabulary follows the negator."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()[:300].replace("’", "'")
    # (review of #58) a price said in words: "ten dollar lunch", "lunch under ten dollars", "two dollar tacos"
    raw = _WORD_PRICE.sub(lambda m: str(_NUM_WORDS[m.group(1).lower()]), raw)
    s, read_as = _lex.rewrite(raw)
    read_as = [(a, b) for a, b in read_as if a.lower() != b.lower()]
    if fuzzy:
        for w in sorted(set(leftover(s, fuzzy=False).split()), key=len, reverse=True):
            if _place_word(w) or w.lower() in _lex._DATA["not_typos"]:
                continue                    # (review of #97) "cheap eats in Vegas" is not "in vegan", nor lamb chops chips
            fix = _lex.correct(w, _fuzzy_vocab())
            if fix:
                s = re.sub(rf"(?<![\w']){re.escape(w)}(?![\w'])", fix, s)
                read_as.append((w, fix))
    neg: list[str] = []
    keep, i = [], 0
    for m in _lex.NEGATOR.finditer(s):
        if m.start() < i:
            continue
        rest = _NEG_END.split(s[m.end():], maxsplit=1)[0]
        span = re.match(r"\s*(\S+(?:\s+\S+){0,3})", rest)
        if not span or not _vocab_start().match(span.group(1)):
            continue
        keep.append(s[i:m.start()])
        neg.append(span.group(1).strip(" ,.").lower())
        i = m.end() + span.end()
    keep.append(s[i:])
    return re.sub(r"\s+", " ", " ".join(keep)).strip(), neg, read_as


MOMENT_NOW_WITHIN = timedelta(hours=2)   # a part of the day in words starting this soon means now


_SAYS_NOW = re.compile(r"\b(?:now|today|tonight|this evening|currently|(?:still|anything|what(?:['’]?s| is)) open"
                       r"|rn(?! (?:discount|deal|special|offer)))\b")      # (rank.names_a_day; "rn discount": nurses)


def parse(text: str | None, local_now: datetime, fuzzy: bool = True) -> dict:
    """Read the ask. Never raises on odd input; an empty or unreadable text gives the clock defaults. fuzzy=False:
    no misspelling is corrected (a place's own words are read before any correction: "Desert Ridge")."""
    raw, negated, read_as = _prepare(text, fuzzy)
    low = raw.lower()
    out: dict = {"dayparts": [], "daypart_source": "clock", "categories": [], "cuisines": [], "items": [],
                 "max_price": None, "cheap": False, "when": None, "when_source": "now", "about_now": True,
                 "place": None, "place_explicit": False, "place_prep": None, "leftover": "", "near_me": False,
                 "max_price_strict": False, "channels": [], "deal_types": [], "audiences": [], "member_of": [], "quick": False, "meal": None, "mode": "best",
                 "by_slice": False, "sit_down": False, "group": False, "several": False, "family": False, "exclude": {}, "read_as": read_as,
                 "deal_words": False, "span": None, "says_now": bool(_SAYS_NOW.search(low))}

    dayparts = [d for d, rx in _DAYPART_RX if _wb(rx).search(low)]
    if "dinner" in dayparts and "date night" in low and "late_night" in dayparts and "late night" not in low:
        dayparts.remove("late_night")
    out["items"], out["cuisines"], out["categories"] = _things(low)
    if not (out["items"] or out["cuisines"] or out["categories"] or set(dayparts) & set(MEALS)) and _FOOD_ASK.search(low):
        out["categories"] = ["food"]
    # the word said for an item, when it is not the canonical one ("waffles" is item pancake): answers echo it
    # ("no waffle deals", never "no pancake deals")
    out["item_words"] = {}
    for c in out["items"]:
        m = _OWN[c].search(low)
        s = (raw if len(raw) == len(low) else low)[m.start():m.end()] if m else c
        s = s[:-1] if s.lower().endswith("s") and _OWN[c].fullmatch(s[:-1]) else s
        w = s if len(s) > 1 and s.isupper() else s.lower()           # "IPAs" -> "IPA", "Waffles" -> "waffle"
        if w.lower() != c:
            out["item_words"][c] = w
        elif _lex.label(c) != c and _lex.label(c).lower() == c:
            out["item_words"][c] = _lex.label(c)      # a dish written in capitals: "No IPA deals", never "ipa"
    # (2026-12-04) a diet said with a dish is said back with it: "no vegan burger deals", never "burger or vegan"
    diets = [c for c in out["cuisines"] if c in _DIETS]
    for c in out["items"] if diets else ():
        w = out["item_words"].get(c, c)
        if not any(x in w.lower() for d in diets for x in (d, *_lex.DIETS[d].get("words", ()))):
            out["item_words"][c] = f"{diets[0]} {w}"
    # (2026-12-04) the filling said with a dish whose kinds differ by it ("pulled pork sliders", ontology `inner`):
    # only that filling answers; the dish with another one is offered apart, labelled (rank.match_detail)
    out["fillings"] = {}
    for c in out["items"]:
        m = _OWN[c].search(low) if _lex.DISH[c].get("inner") is True else None
        f = re.sub(r"\s*\S+$", "", m.group(0)).strip() if m else ""
        if f:
            out["fillings"][c] = f
    if negated:
        ex_items, ex_cuisines, ex_cats = _things(" ; ".join(negated))
        out["exclude"] = {k: v for k, v in (("items", ex_items), ("cuisines", ex_cuisines), ("categories", ex_cats)) if v}
        if not (out["items"] or out["cuisines"] or out["categories"] or dayparts) and (ex_items or ex_cuisines):
            out["categories"] = ["food"]     # "anything but sushi": food, just not that

    for i, rx in enumerate(_PRICE_RX):
        m = rx.search(low)
        if m:
            try:
                p = float(m.group(1))
            except ValueError:
                continue
            if 0 < p <= 500:
                out["max_price"] = p
                # "under $10" means below 10; "$10 or less", "up to $10", "max $10" and a bare "$5 beer" include it
                out["max_price_strict"] = i == 0 and bool(re.match(r"under|below|less than|cheaper than|<(?!=)", m.group(0)))
                break
    out["cheap"] = bool(_CHEAP.search(low))
    # (m67) the ask asks for an offer ("deals", "specials", "happy hour", "discount"): an everyday menu price is no
    # answer to it (rank.everyday_withheld), unless the ask is also about price ("cheap", "under $10", "best deal")
    out["deal_words"] = bool(_DEAL_WORDS.search(low))

    when, src, _ = _when(low, local_now, dayparts)
    if when is not None and local_now - timedelta(minutes=30) <= when <= local_now:
        # a time that has just passed ("drinks at 6pm" said at 6:20) means now: the answer is never for a moment the
        # reader has already missed. A time still ahead, however near, is that time: "at 6pm" said at 5:50 used to be
        # read as now and served a 3-6pm happy hour as "on now", which is over by the time asked about.
        when, src = None, "now"
    if dayparts:
        # a daypart word filters; it never moves the clock (each deal then shows its real status for the reader)
        out["dayparts"], out["daypart_source"] = dayparts, "text"
    out["when"], out["when_source"] = when, src
    out["span"] = _span(low, local_now, when)
    out["about_now"] = when is None
    if not dayparts:
        out["dayparts"] = [daypart_at(when or local_now)]

    out["channels"] = [c for c, rx in _CHANNEL_RX if _wb(rx).search(low)]
    out["deal_types"] = [c for c, rx in _DEALTYPE_RX if _wb(rx).search(low)]
    if "bogo" in out["deal_types"]:
        out["deal_types"] = ["bogo"]         # "buy one get one free" is a BOGO, not a free item
    who = _NO_GROUP.sub(" ", low)
    named = [c for c, rx in _AUDIENCE_RX if _wb(rx).search(who if c != "kids" else low)]
    # only a clear ask for a group's offers ("military discount") hides everyone else's. Any other mention ("I'm a
    # teacher, what's good for lunch", "dinner with my veteran dad") may be who asks: theirs are added (rank.rank_find)
    def asks(c, rx):
        rest = re.sub(rf"{_I_AM}(?:{rx})\b", " , ", who)
        own = any(re.search(rf"\b{_ITS_OFFER}", m.group(0)) for m in _wb(rx).finditer(rest))       # "industry night"
        return own or bool(_DISCOUNT.search(low) or _ASKS_FOR[c].search(rest))
    out["member_of"] = [c for c, rx in _AUDIENCE_RX if c in named and c != "kids" and not asks(c, rx)]
    out["audiences"] = [c for c in named if c not in out["member_of"]]
    out["quick"] = bool(_QUICK.search(low))
    out["sit_down"] = bool(_SIT_DOWN.search(low)) and not out["quick"]
    big = bool(_PARTY_N.search(low) or _PARTY_N.search(str(text or "")))
    out["group"] = bool(_GROUP.search(low) or big or _COUPLE.search(low))
    out["for_two"] = bool(_FOR_TWO.fullmatch(str(text or "").strip())) and not (out["items"] or out["cuisines"])
    out["couple"] = out["group"] and bool(_COUPLE.search(low)) and not big and not _BIGGER.search(low)
    from .. import who
    who.apply(out, **who.read_words(low, _GROUP, _PARTY_N, out["couple"]))
    # "slice of pizza": the item is pizza, and only a slice (not a whole pie) answers it (rank.rank_find)
    out["by_slice"] = "pizza" in out["items"] and bool(re.search(r"\b(?:slices?|by the slice)\b", low)) \
        and not re.search(r"\bslices? of (?:pie|cake|cheesecake|bread|quiche|toast)\b", low)
    meal = [d for d in dayparts if d in MEALS]
    out["meal"] = meal[0] if meal else None
    if out["meal"] is None and out["categories"] == ["food"] and not (out["items"] or out["cuisines"]) \
            and _FOOD_ASK.search(low) and out["dayparts"][0] in MEALS:
        # (panel 57) "need to feed 6 people" at 6:30pm is a dinner ask, read as "cheap dinner to feed 6 people" is
        out["meal"] = out["dayparts"][0]
    out["mode"] = mode_of(out)
    out["near_me"] = bool(_NEAR_ME.search(low))
    stripped = _NEAR_ME.sub(" ", raw)
    stripped, m, pos = _SAID_TIME.sub(" ; ", stripped), None, 0      # (a time is no place: "lunch at noon in Chicago")
    while m := _PLACE.search(stripped, pos):
        pos = m.start(2)                         # what is no place may hold one: "at a rooftop bar in Chicago"
        cand = m.group(2).strip(" ,.")
        # cut the place at the first word that belongs to the ask rather than to a place name
        cand = re.split(r"\b(?:right now|now|today|tonight|tomorrow|this (?:morning|afternoon|evening|weekend)|at \d|"
                        r"around \d|after \d|before \d|for (?:under|less|about|\$|\d)|under \$?\d|with |that |which |"
                        r"please|thanks|on (?:mon|tue|wed|thu|fri|sat|sun)\w*|(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|"
                        r"sat(?:ur)?|sun)(?:day)?\b|for (?:lunch|dinner|breakfast|brunch|happy hour|drinks|two|2|\d)|"
                        r"\d{1,2}(?::\d{2})?\s?[ap]m)", cand, maxsplit=1, flags=re.I)[0].strip(" ,.")
        if len(cand) < 3 or _NOT_PLACE.match(cand) or re.fullmatch(r"[\d\s:apm.]+", cand, re.I):
            continue
        if re.fullmatch(r"(?:the\s+)?(?:" + "|".join(rx for _, rx in _ITEM_RX[:20]) + r")", cand, re.I):
            continue
        out["place"] = cand[:80]
        out["place_explicit"] = True
        out["place_prep"] = m.group(1).lower()
        break
    out["leftover"] = leftover(raw, fuzzy=False)    # (raw is already rewritten and corrected)
    return out


NOT_FOOD_SAY = "We only hold food and drink deals."
_OFF_TOPIC = _lex.off_topic()


def off_topic(text: str | None, local_now: datetime, named: str = "") -> bool:
    """The ask names something we hold no deals for (ontology.json `off_topic`) and nothing to eat or drink. A named
    place is not the subject ("lunch near the Museum of Modern Art"), and words it cannot judge are a food ask: missing
    one of these costs less than telling a person who asked for food that we do not hold it. named: the venue or chain the
    answer took the words to mean; one called by the subject ("Sudsy's Car Wash") was asked for by name."""
    subjects, food = _OFF_TOPIC
    low = str(text or "").lower()[:300]
    if not subjects.search(low) or subjects.search(named):
        return False
    p = parse(low, local_now, fuzzy=False)
    if p["items"] or p["cuisines"] or p["categories"] or p["daypart_source"] == "text":
        return False
    if p["place_explicit"]:
        low = low.replace(p["place"], " ")
    return bool(subjects.search(low)) and not food.search(low)


# ---- a follow-up ask (search `context` = the words of the ask before it; docs/ATLAS.md "Follow-ups")
_FOLLOW_LEAD = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|and|so|well|hmm+|cool|nice|great|thanks|then|but|or|no|nah|yes|yeah)[,!. ]+)*"
    r"(?:(?:what|how) about|what of|and|or|but|any|got any|is there(?: any)?|are there(?: any)?|do they have(?: any)?|"
    r"maybe|actually|i(?:'d| would) (?:rather|prefer)(?: have)?|show me|give me|let'?s (?:do|try))\b[\s,:]*", re.I)
_FOLLOW_TAIL = re.compile(r"(?:[\s,]*\b(?:instead|too|as well|also|then|though|please|(?:to go )?with (?:it|that))\b)*[\s?!.,]*$", re.I)
_FOLLOW_ELSE = re.compile(r"\b(?:(?:any|some)thing (?:else|different)|what else|something other|more options|"
                          r"(?:other|different) (?:options?|deals?|stuff|things?|places?|ideas?|choices))\b", re.I)
FOLLOW_PREPS = ("near", "around", "close to", "next to", "outside", "in")


_FOLLOW_MORE = re.compile(r"^\W*(?:(?:show|give) me )?(?:some |any |a few )?(?:more|next|others?|keep going|go on)\b[\w\s]*\W*$|"
                          r"^\W*(?:any )?other\b.*\b(?:deals?|places?|spots?|options?|ones)\W*$", re.I)
# "cheaper", "anything cheaper?", "something less expensive", "cheaper ones" (after the lead-in is taken off)
_FOLLOW_CHEAPER = re.compile(
    r"^\W*(?:(?:any|some)(?:thing|where| ?one)? |a |one |somewhere |got (?:any|some)thing )?(?:that'?s |that is )?"
    r"(?:(?:a (?:bit|little) |even |much )?cheaper|less expensive|less pricey|lower[- ]priced?|more affordable|"
    r"(?:algo )?m[aá]s barat[oa]s?|"
    r"not (?:so|as|that) (?:expensive|pricey))\b(?: (?:ones?|options?|deals?|places?|spots?|than (?:that|those|this)))?\W*$", re.I)
_FOLLOW_NOW = re.compile(r"\b(?:now|today|tonight|right now|this (?:morning|afternoon|evening))\b", re.I)
_DIETS = frozenset(e["id"] for e in _lex._DATA["facets"]["cuisine"] if e.get("diet"))


def follow_up(q: str | None, context: str | None, local_now: datetime) -> tuple[str, dict] | None:
    """Read `q` as the turn after `context` (the previous ask's own words): (the words to answer, how they were
    read), or None when there is nothing to carry. Readings, by rule (no model call, no session state):
      new     q names another thing to eat or drink ("what about drinks", "and dessert?", "how about beer instead";
              a meal only after "what / how about"): it replaces the previous thing; the previous ask's day and time
              (when still ahead, and q names no time or meal of its own) and the place it named carry over, its
              price cap does not (a cap is about the thing it was said of);
      else    q asks for something else and names nothing ("anything else?", "other options"): the previous item or
              cuisine is ruled out (search drops every row on it) and the area's other food answers, same moment;
      more    q asks for more of the same ("more", "show me more", "any other taco deals"): the previous ask again;
              rows already shown are left out only by `exclude` (the previous answer's `next`), which the note says;
      cheaper q asks for the same thing for less ("cheaper", "anything cheaper?"): the previous ask again, capped
              below the price of its first answer (search runs it once more to learn that price; with no price
              there, by value). "cheaper than $8" is a refinement with its own cap;
      refine  q only adds a condition ("under $8", "on friday", "for delivery", "with fries", "a vegan one"): the
              previous ask with it added; a day, a time ("now", "today" included) or a price in q wins, and a day
              alone keeps the previous ask's hour.
    Returned as {"follow_up", "from", "read_as", "carried"[, "note"]} for `understood.context`, with the two parses
    (`_prev`, `_cur`) and `_core` (q without its filler) for search to settle the time."""
    q, context = str(q or "").strip(), str(context or "").strip()
    if not q or not context:
        return None
    prev = parse(context, local_now)
    lead = _FOLLOW_LEAD.match(q)
    core = _FOLLOW_TAIL.sub("", _FOLLOW_LEAD.sub("", q, count=1)).strip()
    else_ask = bool(_FOLLOW_ELSE.search(q))
    if else_ask:
        core = _FOLLOW_TAIL.sub("", _FOLLOW_ELSE.sub(" ", core)).strip(" ,?!.")
    cur = parse(core, local_now)
    asked_about = bool(lead and re.search(r"\b(?:what|how) (?:about|of)\b", lead.group(0), re.I))
    with_it = bool(re.match(r"\s*(?:with|plus|for|that(?:'s| is| are)?|one that|a |an |is there a|ones?)\b", core, re.I))
    thing = bool(cur["items"] or set(cur["cuisines"]) - _DIETS or cur["categories"])
    names = (thing and not with_it) or (asked_about and cur["daypart_source"] == "text")
    things = [_lex.label(i) for i in prev["items"]] + list(prev["cuisines"])
    carried, note = [], None
    ex = cur.get("exclude") or {}
    # "besides pizza", "anything but sushi", "not mexican": a negation and nothing else
    neg_only = bool(ex) and not cur["items"] and not (set(cur["cuisines"]) - _DIETS) and set(cur["categories"]) <= {"food"}
    if _FOLLOW_CHEAPER.match(core) and cur.get("max_price") is None:
        mode, text = "cheaper", context
    elif neg_only and not else_ask:
        if set(ex.get("items") or []) & set(prev["items"]) or set(ex.get("cuisines") or []) & set(prev["cuisines"]):
            # the previous thing itself is ruled out: the area's other food, as "anything else?" gives
            mode, text, else_ask = "else", " ".join(f"no {t}" for t in things), True
        else:
            mode, text = "refine", f"{context} {core}".strip()     # the previous ask, minus that
    elif _FOLLOW_MORE.match(q) and not (thing and not (set(cur["items"]) <= set(prev["items"]))):
        mode, text = "more", context
        note = "the same ask again: follow the previous answer's `next` (or send exclude=) to leave out rows already shown"
    elif names and not else_ask:
        mode, text = "new", core
    elif else_ask:
        mode, text = "else", " ".join(([f"no {t}" for t in things]) + ([core] if core else []))
        if not things:
            note = "the previous ask named no item to rule out: follow its `next` for rows not shown yet"
    else:
        mode, text = "refine", f"{context} {core}".strip()
    if mode in ("new", "else"):
        if prev.get("place") and prev.get("place_prep") in FOLLOW_PREPS and not cur.get("place"):
            carried.append("place")
        if prev.get("when") is not None and prev["when"] >= local_now - timedelta(minutes=30) and cur.get("when") is None \
                and cur["daypart_source"] != "text" and not _FOLLOW_NOW.search(core):
            carried.append("when")
    return text, {"follow_up": mode, "from": context, "read_as": text, "carried": carried, "note": note,
                  "_prev": prev, "_cur": cur, "_core": core, "_else": else_ask}


def mode_of(p: dict) -> str:
    """"find" for a "what, near me" ask (an item, a cuisine, a meal word, food / coffee / dessert, or a way of ordering:
    "burritos near me", "coffee", "something quick for lunch", "delivery deal"), else "best" (no words, happy hour,
    drinks, late night, a venue's name: the best deal right now). See docs/ATLAS.md "Find mode"."""
    texted = set(p.get("dayparts") or []) if p.get("daypart_source") == "text" else set()
    cats = set(p.get("categories") or [])
    food_items = [i for i in p.get("items") or [] if i not in DRINK_ITEMS]
    if "happy_hour" in texted or "drinks" in cats or (p.get("items") and not food_items and not p.get("cuisines")):
        return "best"                    # (2026-11-18) "half price wine" is a drinks ask like "wine", not a food find
    if food_items or p.get("cuisines") or p.get("channels") or p.get("deal_types") or p.get("audiences"):
        return "find"
    if texted & set(MEALS):
        return "find"
    if cats & {"food", "coffee", "dessert"} and "late_night" not in texted:
        return "find"
    return "best"


_FILLER = re.compile(
    r"\b(?:deals?|specials?|offers?|discounts?|promos?|coupons?|best|good|great|top|any|some|find|show|give|tell|me|us|"
    r"what|whats|what's|where|wheres|where's|when|is|are|the|a|an|for|on|at|in|near|around|to|of|and|or|with|please|i|we|"
    r"want|looking|look|get|got|have|my|our|right|this|that|there|here|places?|spots?|open|under|over|below|less|than|"
    r"up|max|most|more|no|by|from|after|before|until|till|today|tonight|tomorrow|tmrw|morning|afternoon|evening|night|"
    r"weekend|next|later|soon|still(?= open\b)|rn$|time(?! out\b)|day|bucks|dollars|can|could|do|does|you|know|something|anything|different|nearby|"
    r"close|walking|distance|area|neighbou?rhood|hood|location|current|cheap(?:est|er)?|bargains?|budget|inexpensive|"
    r"affordable|value|bang|steals?|now|currently|asap|immediately|o'?clock|happening|going|available|valid|but|just|only|"
    r"instead|either|else|other|options?|ideas?|"
    # (panel 57) who the food is for and how it is asked, never a venue's name nor a misspelling to correct ("party" was
    # read as "patty", "friends" as "frieds")
    r"people|persons|ppl|guests|party|crew|friends|coworkers|colleagues|teammates|everyone|everybody|need|needs|"
    r"gotta|how|feed|feeding|feeds|starving|famished|"
    # (review of #58) who-words of the head-count and couple asks
    r"girls|ladies|dudes|teens|teenagers|students|wife|husband|girlfriend|boyfriend|spouse)\b", re.I)


def leftover(text: str | None, fuzzy: bool = True) -> str:
    """The words of an ask that no rule here recognises (dayparts, categories, items, cuisines, prices, time and
    filler words removed, and excluded phrases: "not pizza"), in their original order and case. Empty for "cheap
    tacos near me"; "Williamsburg" for "late night food deals Williamsburg". fuzzy=False keeps misspellings (a
    nearby venue's name is tried on the words as typed: search.venue_focus)."""
    s, _neg, _read = _prepare(text, fuzzy)
    s = _NEAR_ME.sub(" ", s)
    for rx in _PRICE_RX:
        s = rx.sub(" ", s)
    s = _CLOCK_RX.sub(" ", s)
    s = _WEEKDAY_RX.sub(" ", s)
    # the dishes the ask names, whole, as _things reads them (the longest reading wins): "fried chicken" is a dish, not
    # "chicken" plus a stray "fried" that then matched the venue "Kennedy Fried Chicken" (Bronx, 2026-11-18)
    for _d, w in _lex.dishes_in(s.lower(), guard=False):
        s = re.sub(rf"(?<![\w']){re.escape(w)}(?![\w'])", " ", s, flags=re.I)
    # items before categories: "bubble tea" is one item, not the word "bubble" left over once "tea" is taken as coffee
    for _, rx in _DAYPART_RX + _ITEM_RX + _CUISINE_RX + _CATEGORY_RX + _CHANNEL_RX + _DEALTYPE_RX + _AUDIENCE_RX:
        s = _wb(rx).sub(" ", s)
    s = _QUICK.sub(" ", s)
    s = _SIT_DOWN.sub(" ", s)
    s = _lex.NAMED_DAYS.sub(" ", s)
    s = _MONTH_DAY.sub(" ", s)
    for rx, _hm in _MOMENTS:
        s = rx.sub(" ", s)
    s = re.sub(r"\b(?:noon|midday|midnight)\b", " ", s, flags=re.I)
    s = _FILLER.sub(" ", s)
    s = re.sub(r"[$£€]?\d+(?:[.:]\d+)?(?:\s?[ap]\.?m\.?)?", " ", s)
    words = [w.strip(" ,.;:!?()\"'-") for w in s.split()]
    return " ".join(w for w in words if len(w) >= 2 or w.isalpha() and len(w) >= 2)


def strip_phrase(text: str, phrase: str) -> str:
    """`text` without the first occurrence of `phrase` (a venue or place name the caller resolved), matched
    loosely on letters and digits, so "Coin-Op happy hour" minus "coin op" is "happy hour" ("&" is "and", "Joey's" "joeys")."""
    toks = ["(?:and|n)?" if t == "and" else re.sub("s$", "'?s", t) for t in re.findall(r"[A-Za-z0-9]+", phrase or "")]
    if not toks:
        return text
    rx = re.compile(r"(?<![A-Za-z0-9])" + r"[^A-Za-z0-9]*".join(toks) + r"(?:'s)?(?![A-Za-z0-9])", re.I)
    return re.sub(r"\s+", " ", rx.sub(" ", text, count=1)).strip()


def words(intent: dict) -> list[str]:
    """The fixed-list foods and deal kinds of an ask, for the daily totals (growth.note_words). A diet can say something
    of a person's health or faith: left out."""
    said = intent.get("dayparts") if intent.get("daypart_source") == "text" else []
    return sorted({*(said or []), *(intent.get("categories") or []), *(intent.get("deal_types") or []),
                   *(i for i in intent.get("items") or [] if i not in _lex.DIET_DISHES),
                   *(c for c in intent.get("cuisines") or [] if c not in _lex.DIETS)})


def summary(intent: dict | None) -> str:
    """Compact, vocabulary-only description for the request log (never the person's words)."""
    if not intent:
        return ""
    bits = []
    if intent.get("daypart_source") == "text":
        bits += intent.get("dayparts") or []
    bits += intent.get("categories") or []
    # a diet can say something of a person's health or faith: never logged
    bits += [i for i in intent.get("items") or [] if i not in _lex.DIET_DISHES][:3] + [c for c in intent.get("cuisines") or [] if c not in _lex.DIETS][:2]
    if intent.get("max_price") is not None:
        bits.append(f"<=${intent['max_price']:g}")
    if intent.get("cheap"):
        bits.append("cheap")
    if not intent.get("about_now", True):
        bits.append("later")
    return ",".join(bits)[:120]
