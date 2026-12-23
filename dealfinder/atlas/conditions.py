"""Typed conditions: WHO can get a deal and WHAT it needs, as rows (2026-12-06; docs/DECISIONS.md "Deal conditions as
a stored field").

A deal row had fields for when (days, hours, dates), how (channel, code) and what (items, price), and nowhere to put
"with a $15 purchase", "for students", "at the bar", "dine-in only" or "a lunch special": the extraction's `gates`
went into tags (dim 'gate', a bare word with no value) and its `conditions` note into the summary's parenthesis. The
2026-12-06 gate read ten such rows as terms_wrong (questions v2.1: "a title or summary does not supply a missing
term"), and four more whose only limit is a meal period the page gives no clock hours for. Here every deal gets zero
or more `deal_condition` rows:

    deal_id, ord       the deal and the condition's place in its list
    kind               KINDS: discount | min_spend | audience | with_purchase | location_in_venue | dine_in_only |
                       day_part | during_event | limit
    value              discount: percent | amount (a percentage or a sum of money off; the figure is `amount`, what
                       it is off is `applies_to`: "25% off all wines by the bottle" is {percent, 25, "all wines by
                       the bottle"}). A row whose items carry no price kept such a discount only in its title;
                       audience: who (students, seniors, military, kids, members, ...); with_purchase: what must be
                       bought, in the row's words ("an entrée or sandwich"); location_in_venue: bar | bar & lounge |
                       lounge | patio; day_part: lunch | brunch | breakfast | dinner | happy_hour | early_bird |
                       late_night; during_event: the event ("bingo"); NULL for the others
    amount             min_spend: the amount (in the row's currency); discount: the percentage or the sum; NULL
                       otherwise
    applies_to         discount: what the discount is off, in the row's words, or NULL when its words name nothing
    text               the clause it was read from (<= 140 chars): every condition has one
    source             'quote' | 'summary' | 'title': which of the row's own words stated it (in that order of
                       preference; a discount is read from the title, then the summary, never a quote line)
    sig                row_sig() of what it was derived from (title, summary, items, quote lines, whether hours are
                       stored, RULES): a reader uses the stored rows only while it matches. A row changed since by a
                       write path that does not come through store.upsert_deal (the refresh's merge, a re-pointed
                       source page) is read through the same rules from its words as they are now (`of`, `for_row`),
                       as a row's packed schedule is read while its time_window rows are stale; `jobs conditions`
                       brings the table itself up to date

Nothing here reads a page, fetches or calls a model: the rules read the row's own stored words (its evidence quote
lines, its summary, its title). The extraction's `gates` (tags dim 'gate', served as `gates`) never make a condition
on their own: a bare gate has no value and was often loose ("minimum of 6 wings" and "no minimum" both gated
min_spend). Nothing is guessed: a clause in a
negative ("no minimum", "not valid during happy hour"), a "dine in & to go", a row naming two meal periods or an
"all-day happy hour" gives no condition (an event that turns the deal off is a `limit`), and a quote line that names another offer's price is not read. `day_part` is stored only for a row with NO stored hours: clock hours, when stored, are the limit.

    derive(row, quotes) -> [condition dict]               pure
    write_conditions(con, deal_id) -> int                 one deal, from its stored row (store.upsert_deal calls it)
    load(con, deal_ids) / attach(deals, conds)            search: deal["conditions"] while the rows still match
    for_row(deal) -> [condition dict] | None              search's shaped row: the attached rows, else the rules now
    lean(conds, full) -> [condition dict] | None          the lean answer's cut: the typed part, no source
    of(con, deal_id) -> [condition dict]                  one deal's conditions as served (the packet builder,
                                                          get_object): the stored rows while fresh, else the rules
    backfill(con, mode, log)                              `jobs conditions` (dry run | --apply --log F | --undo --log F)

Off at once: ATLAS_CONDITIONS=0 (nothing is written or served; the stored rows stay)."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re

SWITCH = "ATLAS_CONDITIONS"
RULES = 4                       # bump when a rule changes what derive() returns: every stored sig then goes stale
KINDS = ("discount", "min_spend", "audience", "with_purchase", "location_in_venue", "dine_in_only", "day_part",
         "during_event", "limit")
COLS = ("deal_id", "ord", "kind", "value", "amount", "applies_to", "text", "source", "sig")
SERVED = ("kind", "value", "amount", "applies_to", "text", "source")
TEXT_MAX = 140
MAX_CONDITIONS = 8

def on() -> bool:
    """Default on; ATLAS_CONDITIONS=0 / off / false stops the write and the serving at once."""
    return str(os.environ.get(SWITCH, "1")).strip().lower() not in ("0", "off", "false", "no")


# ---------------------------------------------------------------- the rules (pure)
_NEG = re.compile(r"(?:\b(?:paused?|suspended|unavailable)\b|\bnot?\b|\bnon[- ]?|\bwithout\b|\bexclud\w+|\bexcept\b|\bother than\b|\bunless\b|\bcannot\b|"
                  r"\bcan'?t\b|\bnever\b)[\w ,'’/&-]{0,40}$", re.I)
# (review of #137) said of the thing just named: "lunch special excluded", "kids menu not included"
_NEG_AFTER = re.compile(r"^\s*(?:items?\s+|menu\s+)?(?:(?:is|are)\s+)?(?:excluded|not (?:included|available|valid|offered)|"
                        r"do(?:es)? not apply|n/a\b)", re.I)
# (review of #137) a period named only to place the offer beside it: "listed after the happy hour items", "replaces
# happy hour", "outside of happy hour", "continuing after the happy hour"
_REL_BEFORE = re.compile(r"\b(?:after|outside(?: of)?|before|replac\w+|instead of|following|beyond|until|till|past|"
                         r"besides|beside)\s+(?:the\s+|our\s+|regular\s+)?$", re.I)
INPUT_MAX = 2000                # a title, summary or quote line is read up to here (stored maxima: 110 / 311 / 160)
_AMT = r"[$£€]\s?(\d{1,4}(?:\.\d{1,2})?)"
_MIN = [re.compile(p, re.I) for p in (
    rf"(?<!\d )\bmin(?:imum|\.)?(?: (?:food |drink |bar )?(?:purchase|order|spend|check|tab|bill))?(?: of)? {_AMT}",
    rf"{_AMT}\+? ?(?:minimum|min\b\.?)",
    rf"\b(?:with|w/|on|for) (?:a |an |any |every |each |the |your )?(?:purchase|order|tab|check|bill)s? (?:of |over |above )(?:at least )?{_AMT}",
    rf"\b(?:with|w/) (?:a |an |any |every |each |your )?{_AMT}\+?(?: or more)?(?: [a-z]+){{0,2}} (?:purchase|order|spend)\b",
    rf"\b(?:spend|spending|purchases? (?:of|over)|orders? (?:of|over|above)|order (?:of )?at least) {_AMT}",
    rf"\b(?:item|entr[eé]e|check|tab|bill|purchase)s? (?:over|above|of at least) {_AMT}",
    rf"\b(?:on|for|with) (?:all |any )?{_AMT}\+ (?:orders?|purchases?|tabs?|checks?)\b",       # "on $15+ orders"
)]
# what may follow the amount of a minimum: "with purchase of $20 house bottle" is a bottle, not a minimum
_MIN_TAIL = re.compile(r"\s*(?:$|[+.,;:)!*|\]-]|–|—|or more\b|and (?:up|over|above)\b|minimum\b|min\b|purchase\b|orders?\b|"
                       r"spend\b|adult\b|food\b|(?:in|on|of) (?:food|drinks?|purchase)\b|for\b|at\b|per\b|before\b|"
                       r"with (?:promo |coupon )?code\b|using\b|use\b|"
                       r"dine\b|to\b|get\b|receive\b|\(|[a-z]+ (?:purchase|order|spend)\b|[a-z]+ [a-z]+ (?:purchase|order|spend)\b)", re.I)

_STOP = r"[^.;:,()|*!\n]{2,60}?"
_WP_END = (r"(?=$|[.;:,()|*!\n]| (?:for|and get|to get|get|gets|receive|per person at|on|from|every|each|during|while|"
           r"at|code|use|using|valid|only|limit)\b)")
_WP = [re.compile(p, re.I) for p in (
    rf"\b(?:with|w/|requires?|needs?) (?:the |any |a |an |your |every |each )?(?:purchase|order) of (?P<what>{_STOP}){_WP_END}",
    # "with entrée", "with any adult meal", "+ entrée or sandwich"; never "with the meal promised in 45 minutes"
    r"\b(?:with|w/|\+) ?(?:(?:any|a|an|your|every|each|one|1) )?(?P<what>(?:(?:adult|brunch|dinner|lunch|regular|"
    r"full[- ]priced?|paid|paying) ){0,2}entr[eé]es?(?: or (?:sandwich|salad|burger|pizza|pasta))?)"
    r"(?: purchase| order)?\b(?! (?:deal|special|prep|plan|kit|combo|box))",
    r"\b(?:with|w/) (?:any|a|an|your|every|each|one|1) (?P<what>(?:(?:adult|brunch|dinner|lunch|regular|"
    r"full[- ]priced?|paid|paying) ){0,2}meals?)(?: purchase| order)?\b(?! (?:deal|special|prep|plan|kit|combo|box))",
    r"\b(?:with|w/) (?P<what>(?:(?:adult|regular|full[- ]priced?|paid|paying) ){1,2}meals?)(?: purchase| order)?\b"
    r"(?! (?:deal|special|prep|plan|kit|combo|box))",
    r"\b(?:with|w/) (?:the |any |a |an |your |every |each |one |1 )?(?P<what>(?:[a-z'’-]+ ){0,2}(?:beverage|drink|food|"
    r"sandwich|pizza|pie|burger|appetizer|bottle|pitcher|beer|cocktail|wine|coffee|bagel|taco|bowl|sub|slice))"
    r"s? (?:purchase|order)\b",
    rf"\bwhen you (?:buy|order|purchase) (?P<what>{_STOP}){_WP_END}",
    r"\b(?P<what>(?:[a-z'’-]+ ){0,2}[a-z'’-]+) purchase (?:is )?(?:required|necessary)\b",
    # (price-terms, 12-06 evening gate P281) "free topping with any paleta purchase"
    r"\bwith (?:the |any |a |an |your |every |each |one |1 )?(?P<what>(?:[a-z'’-]+ ){0,1}[a-z'’-]+) (?:purchase|order)\b",
    # (price-terms, P178) a freebie on the thing bought: "free cream cheese ... on your sandwich"
    r"\bfree\b[^.;:|$]{0,60}?\b(?:on|with) (?:your|any|every|each|a) (?P<what>(?:[a-z'’-]+ )?(?:sandwich|burger|bagel|"
    r"pizza|meal|entr[eé]e|sub|wrap|bowl|salad|taco|burrito|hot dog|cone|paleta|sundae|smoothie)(?:e?s)?)\b",
)]

_PLACE = r"(?:(?:front|back|outdoor|outside|rooftop|upstairs|downstairs|inside|indoor|main) )?(?:bar[- ]?tops?|bar (?:area|counter|deck|seating|seats)|bar|lounge|cantina|patio|high[- ]?tops?(?: tables?)?|balcony|taproom|tap room)"
_PLACES = rf"{_PLACE}(?:\s*(?:,|&|/|\+|and|or|,\s*and)\s*(?:the |our )?{_PLACE}){{0,3}}"
# restrictive wording, read in any of the row's sources: "bar and patio only", "exclusively at the bar top", "only in
# the bar area", "bar seating only"
_LOC_ONLY = re.compile(rf"\b(?P<a>{_PLACES})(?: area| seating| guests)? (?:only|exclusively)\b|"
                       rf"\b(?:only|exclusively)(?: available| served| offered| valid)? (?:at|in|on) (?:the |our )?(?P<b>{_PLACES})\b|"
                       rf"\b(?:available|served|offered|valid) (?:only |exclusively )(?:at|in|on) (?:the |our )?(?P<c>{_PLACES})\b",
                       re.I)
# plain wording, read only in the row's summary and title (the extraction's own statement of the offer): a quote line
# that says "sit at the bar and enjoy" is often about another offer or is no restriction
_LOC_AT = re.compile(rf"\b(?:at|in|on) (?:the |our )(?P<a>{_PLACES})\b(?! (?:menu|bites|snacks|food|(?:&|and) grill))|"
                     r"\b(?P<b>bar)[- ]only\b", re.I)
# (review of #137) a food or drink station is no place in the venue ("salad bar only $22.95"), nor is a place the
# row only points at ("games are shown at the bar", "listed under 'join us at the bar'") or a name ("at The Bar Room")
_STATION = re.compile(r"(?:salad|raw|sushi|taco|oyster|juice|coffee|dessert|candy|omelet+e?|pasta|potato|nacho|mary|mimosa|"
                      r"chocolate|snack|sundae|toppings?|breakfast|burrito|poke|noodle|soup|cereal|yogurt|espresso|tapas|"
                      r"protein|granola|energy|waffle|pancake|carving|seafood|buffet)\s$", re.I)
_LOC_POINTS = re.compile(r"(?:shown|listed|sign(?:ed)?[- ]?ups?|sign up|posted|watch(?:ed|ing)?|playing|televised|under|says|"
                         r"said|reads|heading|headed|join us|meet)\W+(?:\w+\W+){0,3}$", re.I)
_LOC_NAME = re.compile(r"\b(?:at|in|on) The [A-Z]")
# (price-terms, 12-06 evening gate) a quote line's plain "happy hour available in the bar area" / "visit us in our
# lounge" is read when the row's own title or summary names the same place ("lounge happy hour", "Bar-area happy
# hour"): the extraction kept the place as a word and dropped it as a term (P009, P054, P070)
_PLACE_WORD = re.compile(r"\b(bar|lounge|cantina|patio|balcony|taproom|rooftop|bar ?top)s?\b", re.I)
# the offer is also served away from the bar: "at the bar and in the dining room"
_LOC_ALSO = re.compile(r"^\s*(?:,|&|and|or|/|\+)\s*(?:in |on |at |throughout )?(?:the |our |your |a |any )?(?:dining room|restaurant|"
                       r"tables?|main|everywhere|dining area)", re.I)


def _own_place(own_words: str, m) -> bool:
    """Do the row's own title / summary name the place a quote line's plain "in the bar area" names?"""
    g = next((x for x in m.groups() if x), "")
    want = {w.lower().replace(" ", "") for w in _PLACE_WORD.findall(g)}
    have = {w.lower().replace(" ", "") for w in _PLACE_WORD.findall(own_words)}
    return bool(want & have)


def _place(m) -> str:
    v = next(x for x in m.groups() if x)
    v = re.sub(r"\s*(?:,\s*and|,|/|\+|\band\b|\bor\b)\s*", " & ", re.sub(r"\b(?:the|our) ", "", v.lower()))
    return re.sub(r"\s+", " ", v).strip()


_OFF = r"(?:to[- ]?go|take[- ]?out|take[- ]?away|carry[- ]?out|pick[- ]?up|delivery|online)"
_TOGO = r"(?:to[- ]?go|take[- ]?out|take[- ]?away|carry[- ]?out)(?: orders?)?"
_DINE = re.compile(r"\bdine[- ]?in(?: (?:orders?|guests?|customers?|parties))? only\b|\bfor dine[- ]?in\b|"
                   r"\bon dine[- ]?in(?: orders?)?\b|\bdine[- ]?in orders\b|\bvalid (?:for )?dine[- ]?in\b|"
                   rf"\bnot (?:valid|available|offered) (?:for|on|with) {_TOGO}\b", re.I)
_DINE_ALSO = re.compile(rf"dine[- ]?in\s*(?:,|&|and|or|/|\+)\s*{_OFF}|{_OFF}\s*(?:,|&|and|or|/|\+)\s*dine[- ]?in", re.I)
_OFF_RX = re.compile(_OFF, re.I)


def _other_channel_too(clause: str) -> bool:
    """(review of #137) the clause names another way to get it that it does not rule out: "for dine-in as well as
    takeout", "available for dine-in or get it online"; never "dine-in only, no takeout"."""
    return any(not re.search(r"(?:\bno\b|\bnot\b|n't\b|\bexcept\b|\bexclud\w+|\bnever\b)[^.;]{0,30}$", clause[:m.start()], re.I)
               for m in _OFF_RX.finditer(clause))

_MEALS = ("breakfast", "brunch", "lunch", "dinner")
_NOT_ITEM = r"(?! (?:box|plate|bowl|burrito|sandwich|taco|platter|for two|for 2|buffet|roll|bento|pizza|cocktail))"
_DAY_PART = [
    ("late_night", re.compile(r"\blate[- ]?ni(?:ght|te) (?:happy hour|specials?|menu|deals?|only)\b|"
                              r"\breverse happy ?hours?\b", re.I)),
    ("early_bird", re.compile(r"\bearly[- ]bird\b", re.I)),
    # (price-terms, 12-06 evening gate P103) "the last hour before close": a limit no clock hour can state
    ("last_hour", re.compile(r"\b(?:last|final) hour(?: before (?:we )?clos\w*)?\b", re.I)),
    ("happy_hour", re.compile(r"\b(?:happy ?hours?|happiest of hours|social hour|aperitivo hour|ap[ée]ro hour)\b", re.I)),
] + [(m, re.compile(rf"\b{m}(?:time)? (?:specials?|deals?|menu|only|hours|service|prix[- ]fixe|express)\b|"
                    rf"\b(?:during|at|weekday|weekend|daily|every ?day|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
                    rf"thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?) {m}\b{_NOT_ITEM}", re.I))
     for m in _MEALS]

_ALL_DAY = re.compile(r"\ball[- ](?:day|night)\b|\bopen (?:to|till|til|until) close\b|\b24/7\b", re.I)
_EVENT = re.compile(r"\bduring (?:the |all |any |our |every |weekly |home |live |televised )*"
                    r"(?P<ev>(?:[\w'’&-]+ ){0,4}?(?:games?|bingo|trivia|karaoke|match(?:es)?|fights?|shows?|"
                    r"watch part(?:y|ies)|live music|concerts?|races?))\b", re.I)
# (review of #137) not an event: "during happy hour. trivia at 7", "during the week we show every match"; and an event
# added to a schedule ("Mon-Fri 3-6pm + during your favorite game") is no requirement
_EVENT_NOT = re.compile(r"\b(?:happy ?hours?|week|weekdays?|weekends?|lunch|dinner|brunch|breakfast|we|you|our|the)\b", re.I)
_EVENT_ADDED = re.compile(r"(?:\+|&|\band\b|\bplus\b|\balso\b|\bor\b)\s*$", re.I)

_NUM = r"(?:one|two|three|four|five|six|\d{1,2})"
_PER = r"(?:person|customer|guest|table|check|party|visit|adult|household|order|transaction|day)"
_LIMIT = re.compile(rf"\b(?:limit(?:ed to)?(?: of)?|max(?:imum)?(?: of)?) {_NUM}\b(?: [\w'’-]+){{0,3}}?(?: per {_PER})?|"
                    rf"(?<![$£€\d.])(?<!for )\b(?:one|1) per (?:person|customer|guest|table|check|party|visit|adult|household)\b|"
                    rf"\bup to {_NUM}\b[^.;()|]{{0,40}}?\bper (?:table(?:/check)?|check|party|adult|person|customer|guest)\b",
                    re.I)
_KIDS_AGE = re.compile(r"\b(?:kids?|children|child)\b[^.;()|]{0,12}?\b\d{1,2}\s*(?:&|and|or)\s*(?:under|younger)\b|"
                       r"\b\d{1,2}\s*(?:&|and|or)\s*(?:under|younger)\b|"
                       r"\b(?:kids?|children|child|ages?)\b[^.;()|]{0,12}?\bunder (?:the age of )?\d{1,2}\b", re.I)
# (read B, B092) "for American Dream employees only (ID required)": a venue's or a mall's own staff
_STAFF = re.compile(r"\b(?:employees?|staff|team members?) only\b|"
                    r"\bfor (?:[\w'’&.-]+ ){0,4}(?:employees|staff|team members)\b(?! (?:picks?|favou?rites?|meals?))", re.I)
_LOCALS = re.compile(r"\bfor (?:all |our )?locals\b|\blocals (?:get|receive|save|enjoy)\b", re.I)
_LADIES = re.compile(r"\bladies(?:'|’)? ?(?:night|drink|get|receive|only)\b|\bfor (?:the |all )?ladies\b", re.I)
_NEW = re.compile(r"\b(?:new|first[- ]time) (?:customers?|guests?|members?|users?|subscribers?)\b|"
                  r"\b(?:your|their) first (?:order|visit|purchase)\b", re.I)
_MEMBERS = re.compile(r"\b(?:rewards?|loyalty|perks|vip|club) members?\b|\bmembers?[- ]only\b|\bfor (?:our |all )?members\b|"
                      r"\bmembers (?:get|receive|save|enjoy)\b|\bmembership (?:required|only)\b|"
                      # (price-terms) "Club Luna Rewards exclusive", "rewards exclusive: redeem in the app" (P269)
                      r"\b(?:rewards?|loyalty)(?: program| club| members?)? exclusive\b|\bexclusive (?:to|for) (?:our )?"
                      r"(?:[\w'’]+ )?(?:rewards|loyalty|club) members?\b", re.I)
# (price-terms, 12-06 evening gate P043) a card the buyer must pay with: "Capital One cardholders get 50% off ... when
# paying with their Capital One debit or credit card"
_CARDHOLDERS = re.compile(r"\bcard ?holders?\b|\bwhen (?:paying|you pay) with (?:a |an |your |their )?[^.;|]{0,40}?"
                          r"\b(?:credit|debit) card\b", re.I)
# (price-terms, P161) a coupon the buyer must bring or claim: "coupon from chuckecheese.com required", "must visit
# ... to get coupon", "present this coupon"; a coupon CODE is the row's `code`, not this
_COUPON = re.compile(r"\bcoupon (?:from [\w.-]+ )?(?:is |must be )?(?:required|needed|necessary)\b|"
                     r"\b(?:with|present|show|bring|redeem|print|use) (?:this|the|a|our|your) (?:printed |printable |digital |"
                     r"mobile )?coupon\b(?! code)|\bmust (?:visit|go to|download|print|present|show|bring|have|use) "
                     r"[^.;|]{0,40}?\bcoupon\b(?! code)|\bwith (?:this )?coupon\b(?! code)", re.I)
AUDIENCE_NAMES = {"student": "students", "senior": "seniors", "military": "military", "kids": "kids",
                  "teacher": "teachers", "first_responder": "first responders", "healthcare": "healthcare workers",
                  "industry": "industry workers", "locals": "locals", "hotel_guest": "hotel guests",
                  "employee": "employees", "ticket_holder": "ticket holders", "ladies": "ladies", "members": "members",
                  "new_customers": "new customers", "cardholders": "cardholders", "coupon_holders": "coupon holders"}


_BREAK = re.compile(r"\.(?!\d)|[;|()\n]")          # a sentence or bracket break ("$11.50": that dot is a decimal)


def _clause(text: str, a: int, b: int) -> str:
    """The clause around text[a:b]: back and forward to a sentence or bracket break, at most TEXT_MAX characters."""
    lo = max((m.end() for m in _BREAK.finditer(text, 0, a)), default=0)
    nxt = _BREAK.search(text, b)
    hi = nxt.start() if nxt else len(text)
    if hi - lo > TEXT_MAX:
        lo = max(lo, a - 50)
        hi = min(hi, lo + TEXT_MAX)
    return re.sub(r"\s+", " ", text[lo:hi]).strip()


def _negated(text: str, a: int) -> bool:
    return bool(_NEG.search(text[max(0, a - 45):a]))


def _texts(row: dict, quotes) -> list[tuple[str, str]]:
    """The row's sources in order of preference. A quote line that names an offer term the row itself does not state
    (a price, a percentage, a period: quote_times.owns) is another offer's line on the same page and is not read: a
    row cites several lines, and "$6 small bites ... dine-in only" under a "$3 drink specials" row is the bites'."""
    from . import quote_times as _qt
    mine = _qt.row_terms(row)
    # (review of #137) the quote lines in one order whatever order the caller holds them in, so the stored rows, the
    # packet and a served row read the same; every text cut at INPUT_MAX; an HTML entity is its character
    qs = sorted({_plain(q) for q in quotes or [] if str(q or "").strip()})
    out = [("quote", q) for q in qs if _qt.owns(q, mine) != "other_offer"]
    for k in ("summary", "title"):
        if str(row.get(k) or "").strip():
            out.append((k, _plain(row[k])))
    return out


def _plain(v) -> str:
    return html.unescape(str(v))[:INPUT_MAX]


def _min_spend(text: str) -> list[tuple[float, int, int]]:
    out = []
    for rx in _MIN:
        for m in rx.finditer(text):
            if _negated(text, m.start()) or not _MIN_TAIL.match(text[m.end():m.end() + 40]):
                continue
            try:
                amt = float(m.group(1))
            except (TypeError, ValueError):
                continue
            if amt > 0 and not any(abs(amt - x) < 0.005 for x, _, _ in out):
                out.append((amt, m.start(), m.end()))
    return out


def _with_purchase(text: str) -> list[tuple[str, int, int]]:
    for rx in _WP:
        for m in rx.finditer(text):
            what = re.sub(r"\s+", " ", m.group("what") or "").strip(" -–—:").lower()
            what = re.sub(r"^(?:the|your) ", "", what)
            if not what or _negated(text, m.start()) or re.match(r"[$£€]\s?\d|\d+(?:\.\d\d)?\s?(?:\+|or more)", what):
                continue                       # "with purchase of $20 or more" is a minimum (min_spend)
            if re.search(r"\b(?:comes?|served|paired|topped|made|filled|included|start(?:s|ing)?)\s+$", text[:m.start()], re.I) \
                    or re.search(r"[$£€]\s?\d", what):
                continue                       # (review of #137) "all tables come with an order of chips and salsa $48"
            if what in ("purchase", "order", "no", "any", "a", "an", "it", "them") or \
                    re.match(r"(?:the|us|our|your|their|his|my|its|this|that|these|those|or|and|of|me|him|her|you|"
                             r"initial|regular|original|current|whole|entire|same|other|dine[- ]?in|catering|group|party|large "
                             r"order|separate|individual)\b", what) or \
                    re.match(r"(?:qualifying|eligible|minimum|min|additional|first|next|second|another|same|this|that|"
                             r"each|every|total|single|separate|new|large|small|big|future|full|paid|pickup|"
                             r"delivery|carry[- ]?out|take[- ]?out|to[- ]go|mobile|app|digital|gift)\b", what) or \
                    re.match(r"(?:online|ahead|direct|directly|in advance|early|now|today|by|through|via|from|on|at|in|with|"
                             r"using|before|after|for)\b", what):
                continue                       # "when you order online" is a channel, not a purchase
            return [(what[:60], m.start(), m.end())]
    return []


def _audiences(text: str) -> list[tuple[str, int, int]]:
    from . import ontology as _onto
    out, low = [], text.lower()
    for aid in _onto._hits("audience", low):
        rx = next((r for e, r in _onto._RX["audience"] if e["id"] == aid), None)
        m = rx.search(low) if rx else None
        if not m or _NEG_AFTER.match(low[m.end():m.end() + 30]) or re.search(r"\bnon[- ]?$", low[:m.start()]):
            continue                           # "kids menu not included", "welcomes non-ticket holders"
        if aid == "kids" and re.search(r"[$£€]\s?\d+(?:\.\d\d)?\s+$", low[:m.start()]) and \
                not re.search(r"\bfree\b|\beat", low[m.start():m.end() + 12]):
            continue                           # "$99.95 adults, $24.95 kids 12 and under": a price tier, not who gets it
        out.append((aid, m.start(), m.end()))
    if len(out) > 1:                           # "school faculty with badge": the badge is the teachers', not a ticket
        out = [o for o in out if not (o[0] == "ticket_holder" and "badge" in low[o[1]:o[2]])]
    for aid, rx in (("ladies", _LADIES), ("members", _MEMBERS), ("new_customers", _NEW), ("locals", _LOCALS),
                    ("employee", _STAFF), ("cardholders", _CARDHOLDERS), ("coupon_holders", _COUPON)):
        if any(o[0] == aid for o in out):
            continue
        m = rx.search(text)
        if m and aid == "cardholders" and re.search(r"\bfees?\b|\bsurcharge|\bhigher\b|\bcash (?:discount|price)|"
                                                    r"\bcharge[ds]?\b|\badded\b|\bconvenience\b",
                                                    text[max(0, m.start() - 80):m.end() + 60], re.I):
            continue                   # (review) "a 3% fee applies when paying with a credit card": a surcharge
        if m and not _negated(text, m.start()):
            out.append((aid, m.start(), m.end()))
    return out


_DAYWORD = (r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|sday|urday)?s?|weekdays?|weekends?|daily|"
            r"every ?day|tonight|today")
_DISC = re.compile(r"(?<![\d.])(?P<pct>\d{1,3})\s?%\s?(?:off|discounts?)\b|"
                   r"\b(?P<half>half[- ]?(?:off|priced?)|1/2[- ]?(?:off|priced?))\b|"
                   r"[$£€]\s?(?P<amt>\d{1,3}(?:\.\d{1,2})?)\s?(?:off|discount)\b", re.I)
# where the thing a discount is off ends: punctuation, a schedule word, a condition, the next offer
_DISC_STOP = re.compile(rf"[,;:(|•·*!/$£€]|\s[-–—]\s|\s\+\s|\.(?!\d)|(?<![-\w])(?:{_DAYWORD}|at|on|in|during|every|from|until|till|"
                        r"with|w/|for|when|while|before|after|all[- ]day|all[- ]night|happy hour|and [$£€]?\d|and half|"
                        r"and 1/2|and buy|and bogo|and free|and get|plus|use|using|coupon|promo|\d{1,3}\s?%|\d{1,2}(?::\d\d)?\s?(?:am|pm|-))\b", re.I)
_BOGO_BEFORE = re.compile(r"\b(?:buy|bogo|2nd|second|get (?:one|1|a|the)|next one)\b", re.I)
_DISC_LEAD = re.compile(r"^(?:of |on |all |your |any |select |selected |our |the |every )+", re.I)
_NOT_A_THING = re.compile(rf"^(?:{_DAYWORD}|discounts?|deals?|specials?|offers?|happy hour|students?|seniors?|military|"
                          r"veterans?|locals?|teachers?|members?|ladies|kids?|one|get|buy|small|large|select|more|up|each|"
                          r"it|them|your|our|regular|price|prices|menu price|the|or more|with code|code|purchase|"
                          r"any purchase|orders?|any order|your order|your purchase|with|w)$", re.I)


# a plain list after a discount's first thing: ", house wines, house drafts and select seltzers" (no figure in it)
_DISC_LIST = re.compile(r"((?:\s*,\s*[a-z][^,$£€%\d;:()|/]{1,30}?)*,?\s+(?:and|&)\s+[a-z][^,$£€%\d;:()|/]{1,30}?)"
                        r"(?=\s*$|\s*[,;:(|.!]|\s+(?:daily|every|on|from|during|at|until|till|with|for)\b)", re.I)


def _thing(s: str, cap: int = 60) -> str | None:
    s = re.sub(r"\s+", " ", s).strip(" -–—:.&")
    # what is left hanging where the thing was cut at a price: "bottles of wine under [$100]", "orders of [$15]"
    s = re.sub(r"(?:\s+(?:and|&|or|are|is|get|gets|take|takes|at|for|enjoy|under|over|of|priced|more than|less than|"
               r"above|below|from|up to|or more|with code|code))+$", "", s, flags=re.I)
    s = re.sub(r"^(?:take|get|enjoy|receive|save)\s+", "", s, flags=re.I)
    if len(s) < 3 or len(s) > cap or _NOT_A_THING.match(s) or not re.search(r"[a-z]{3}", s, re.I) or \
            re.search(r"\d\s?%|[$£€]|\boff\b", s, re.I):
        return None
    return s.lower()


def _discounts(text: str) -> list[tuple[str, float, str | None, int, int]]:
    """(kind 'percent' | 'amount', figure, what it is off or None, start, end) for each discount the text states:
    "25% off all wines by the bottle", "half-off draft beer", "$2 off tequilas", "loaded nachos $3 off". A figure in
    a negative clause gives nothing."""
    out = []
    for m in _DISC.finditer(text):
        if _negated(text, m.start()) or _BOGO_BEFORE.search(text[max(0, m.start() - 32):m.start()]):
            continue                           # "buy one, get one half off", "2nd 50% off": the second one's price
        if re.search(r"\bup to\s*$|\d\s?%?\s?(?:-|–|—|to)\s?$|\bmax(?:imum)?\s*$|\bcode:?\s*[\"'“]?$", text[:m.start()], re.I):
            continue                           # (review of #137) "up to 50% off", "10-20% off": no one figure
        if m.group("pct"):
            kind, amt = "percent", float(m.group("pct"))
            if not 0 < amt <= 100:
                continue
        elif m.group("half"):
            kind, amt = "percent", 50.0
        else:
            kind, amt = "amount", float(m.group("amt"))
        after = text[m.end():]
        stop = _DISC_STOP.search(after)
        raw = after[:stop.start() if stop else len(after)].strip()
        lst = _DISC_LIST.match(after[stop.start():]) if stop and after[stop.start()] == "," and raw else None
        if lst and not any(_NOT_A_THING.match(x.strip()) or re.match(rf"(?:{_DAYWORD})\b", x.strip(), re.I)
                           for x in re.split(r",|\band\b|&", lst.group(1)) if x.strip()):
            # (price-terms, 12-06 evening gate P246) "$1 off well drinks, house wines, house drafts and select
            # seltzers, daily": the discount is off the whole list, not its first entry
            raw = (raw + lst.group(1)).strip()
        what = "all you can eat" if re.match(r"all[- ]you[- ]can[- ]eat\b", raw, re.I) else \
            _thing(_DISC_LEAD.sub("", raw), 90 if lst else 60)
        if what is None:
            # the thing before the figure: "loaded nachos & papas $3 off", "tacos half off on Tuesdays"
            before = text[:m.start()]
            cut = max((x.end() for x in re.finditer(r"[,;:(|•·*!/]|\s[-–—]\s|\.(?!\d)|\band\b|\bplus\b|[$£€]\s?\d+(?:\.\d\d)?",
                                                    before)), default=0)
            what = _thing(_DISC_LEAD.sub("", before[cut:].strip()))
        if not any(o[0] == kind and o[1] == amt and o[2] == what for o in out):
            out.append((kind, amt, what, m.start(), m.end()))
    return out


def groups_only(con, ids: list[str]) -> dict[str, list[str]]:
    """{deal_id: ["military only"]} for the rows only some people can get whose title does not name them: what a page
    that lists the row must say beside it (rank.condition_of, as an answer does)."""
    from . import ontology as _onto, rank as _rank, store as _store
    out: dict[str, list[str]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        qs = ",".join("?" * len(chunk))
        tags, ev = _store.deal_tags(con, chunk), {}
        for r in con.execute(f"SELECT deal_id, quote FROM evidence WHERE deal_id IN ({qs})", chunk):
            ev.setdefault(r[0], []).append({"quote": r[1]})
        for did, title, summary, days in con.execute(f"SELECT deal_id, title, summary, days FROM deals WHERE deal_id IN ({qs})", chunk):
            said = _rank.condition_of({"title": title, "summary": summary, "days": days, "tags": tags.get(did, {}), "evidence": ev.get(did)}) or ""
            if said.endswith(" only") and not _onto.tag(title)["audience"]:
                out[did] = [said]
    return out


def _names_audience(text: str, aid: str) -> bool:
    """Do these words name the group at all (the facet's own words, with no context asked)?"""
    from . import ontology as _onto
    rx = next((r for e, r in _onto._RX["audience"] if e["id"] == aid), None) or \
        {"ladies": re.compile(r"\bladies\b", re.I), "members": re.compile(r"\bmembers?(?:hip)?\b|\brewards\b|\bloyalty\b", re.I),
         "new_customers": _NEW, "locals": re.compile(r"\blocals?\b", re.I),
         "employee": re.compile(r"\bemployees?\b|\bstaff\b|\bteam members?\b", re.I),
         "cardholders": re.compile(r"\bcard ?holders?\b|\b(?:credit|debit) card\b|\b(?:paying|pay|paid) (?:with|by)\b[^.;|]{0,40}"
                                   r"\bcard\b", re.I),
         "coupon_holders": re.compile(r"\bcoupons?\b", re.I)}.get(aid)
    return bool(rx and rx.search(text.lower()))


# ---- (2026-12-22, the owner's test: going there knowing only what we show, can they get it?) A group that alone can get the
# deal is every audience above but the unrestricted ones (kids eat free). "Bar only" or "limit 2" is none
_GROUP_WORDS = {                # bare words of a limit already known to be one, where the facet's rules want a context
    "members": r"\bmembers?(?:hip)?\b|\b(?:rewards?|loyalty) (?:program|club)\b", "ladies": r"\bladies\b", "locals": r"\blocals\b",
    "new_customers": _NEW.pattern + r"|\bfirst[- ](?:time|visit|order|purchase)\b", "ticket_holder": r"\btickets?\b",
    "employee": r"\bemployees?\b|\bstaff only\b", "cardholders": _CARDHOLDERS.pattern, "coupon_holders": r"\bcoupons?\b(?! code)"}
_GROUP_NOT = re.compile(r"\b(?:not?|cannot|can'?t|never|excl\w+|except)\b", re.I)
_GROUP_OUT = re.compile(r"(?: (?!only\b)[\w'-]+){0,2} (?:not included|excluded)\b", re.I)       # "locals tower not included"


def groups_in(text: str | None, page: bool = False) -> list[str]:
    """The audience ids these limits (";" between) keep the offer to; page: every group a page's text names. Pure."""
    from . import ontology as _onto
    facet = {e["id"]: r for e, r in _onto._RX["audience"]}
    out, parts = [], [str(text or "").lower()] if page else str(text or "").lower().split(";")
    for aid in AUDIENCE_NAMES:
        rx = re.compile(_GROUP_WORDS[aid], re.I) if aid in _GROUP_WORDS else facet[aid]
        hits = [(c, m) for c in parts for m in [rx.search(c)] if m] if _onto.restricted(aid) else []
        if not page and aid == "employee" and {"healthcare", "industry", "teacher"} & set(out):
            continue                           # "health care employee badge": one group, not two
        if any(page or not _GROUP_NOT.search(c[:m.start()]) and not _GROUP_OUT.match(c[m.end():]) for c, m in hits):
            out.append(aid)
    return out


def groups_note(aids: list[str]) -> str:
    """These groups as a limit derive() reads back, whatever words the page used. Pure."""
    who = [AUDIENCE_NAMES[a] for a in aids if a != "coupon_holders"]
    return "; ".join(([f"for {' or '.join(who)} only"] if who else []) + (["coupon required"] if "coupon_holders" in aids else []))


def shown_groups(row: dict, quotes=()) -> set[str]:
    """The groups an answer names for this row. Pure."""
    return {c["value"] for c in derive(row, quotes) if c["kind"] == "audience"} - {"kids"}


_AGE = re.compile(r"(?<![$\d])[5-7]\d ?(?:\+|(?:years )?(?:and|or|&) (?:older|over|up|above)\b)", re.I)       # "62 and older", "55+"


def keep_groups(con, deal_id: str, row: dict, quotes, page_text: str | None) -> None:
    """A new read of a stored row that leaves out the group the row is for gets it back, unless the page it was read
    from no longer names that group, or the new words name a group themselves (the next offer on the page). Mutates `row`."""
    words = f"{row.get('title')}. {row.get('summary')}"
    if _AGE.search(words) or groups_in(words, page=True):
        return
    had = {c["value"] for c in of(con, deal_id) if c["kind"] == "audience"} - shown_groups(row, quotes)
    named = groups_in(page_text, page=True) if page_text else list(AUDIENCE_NAMES)
    lost = [a for a, name in AUDIENCE_NAMES.items() if name in had and a in named]
    if lost:
        row["summary"] = with_note(row, groups_note(lost))["summary"]


def day_part_of(row: dict) -> tuple[str, str, str] | None:
    """(value, source, clause) of the ONE meal period or happy hour the row's own title or summary limits it to, or
    None: none named, two named ("lunch or dinner"), or named in a negative ("excludes happy hour"). Pure."""
    found: dict[str, tuple[str, str]] = {}
    if any(_ALL_DAY.search(str(t or "")) for t in [row.get("title"), row.get("summary"), *(row.get("_quotes") or ())]):
        return None                            # "all-day happy hour": its own words say there is no period
    for src in ("title", "summary"):
        t = str(row.get(src) or "")
        taken: list[tuple[int, int]] = []
        for val, rx in _DAY_PART:
            for m in rx.finditer(t):
                if any(a <= m.start() < b for a, b in taken):
                    continue                   # "late night happy hour" is late night, not also a happy hour
                taken.append((m.start(), m.end()))
                if not _negated(t, m.start()) and not _REL_BEFORE.search(t[:m.start()]) and \
                        not _NEG_AFTER.match(t[m.end():m.end() + 30]):
                    found.setdefault(val, (src, _clause(t, m.start(), m.end())))
    if len(found) != 1:
        return None
    (val, (src, cl)), = found.items()
    return val, src, cl


def derive(row: dict, quotes=()) -> list[dict]:
    """The row's conditions from its own words (quote lines, then summary, then title):
    [{"kind", "value", "amount", "text", "source"}], in KINDS order, at most MAX_CONDITIONS. Pure."""
    row = {**row, "title": _plain(row.get("title") or ""), "summary": _plain(row.get("summary") or "")}
    texts = _texts(row, quotes)
    row["_quotes"] = [t for src, t in texts if src == "quote"]
    out: list[dict] = []

    def add(kind, value, amount, text, source, applies_to=None):
        if not any(c["kind"] == kind and c["value"] == value and c["amount"] == amount and
                   c["applies_to"] == applies_to and (kind != "limit" or c["text"] == text) for c in out):
            out.append({"kind": kind, "value": value, "amount": amount, "applies_to": applies_to,
                        "text": (text or None), "source": source})

    # ---- discount: a percentage or a sum off, stated in the row's title (else its summary)
    for src in ("title", "summary"):
        t = str(row.get(src) or "")
        got = _discounts(t)
        for kind, amt, what, a, b in got:
            add("discount", kind, amt, _clause(t, a, b), src, what)
        if got:
            break

    # ---- min_spend: every figure the first stating source gives ("$11.50 for lunch ... $12.50 for dinner")
    for src, t in texts:
        got = _min_spend(t)
        for amt, a, b in got:
            add("min_spend", None, amt, _clause(t, a, b), src)
        if got:
            break
    # ---- audience: who, by the ontology's audience facet over each source
    seen_aud: set[str] = set()
    own_words = f"{row.get('title') or ''} | {row.get('summary') or ''}"
    for src, t in texts:
        for aid, a, b in _audiences(t):
            if src == "quote" and not _names_audience(own_words, aid):
                # a quote line can run on into the next offer ("... ribs full rack for $16.99 ... tuesday kids 12 &
                # under", read A K063; "monday $4.50 bud drafts ... tuesday service industry night", read C): a group
                # is the row's only when its own title or summary names it too. Read C tried letting a restricted
                # group stand on the quote alone: 7 of about 20 such audiences were another offer's or no restriction
                # at all ("welcomes non-ticket holders", "locals receive happy hour until 8pm"). The cost is known: a
                # row whose own words leave the group out keeps none (read B's B045, "rewards members can enjoy ...")
                continue
            if aid not in seen_aud:
                seen_aud.add(aid)
                add("audience", AUDIENCE_NAMES.get(aid, aid.replace("_", " ")), None, _clause(t, a, b), src)
    for c in out:
        if c["kind"] == "audience" and c["value"] == "kids" and not _KIDS_AGE.search(c["text"] or ""):
            # the age limit, where another of the row's sources states it ("kids 12 and under")
            for src, t in texts:
                m = _KIDS_AGE.search(t)
                if m:
                    c["text"], c["source"] = _clause(t, m.start(), m.end()), src
                    break
    # ---- with_purchase: what must be bought
    for src, t in texts:
        got = _with_purchase(t)
        for what, a, b in got:
            add("with_purchase", what, None, _clause(t, a, b), src)
        if got:
            break
    # ---- location_in_venue
    for src, t in texts:
        m = _LOC_ONLY.search(t)
        plain = m is None
        if plain and src != "quote":
            m = _LOC_AT.search(t)
        elif plain:
            m = _LOC_AT.search(t)
            if m and not _own_place(own_words, m):
                m = None
        if not m or _negated(t, m.start()) or _LOC_ALSO.match(t[m.end():m.end() + 40]):
            continue
        a = m.start(next(g for g in ("a", "b", "c") if m.groupdict().get(g)))
        if _STATION.search(t[:a]) or _LOC_NAME.search(t[m.start():m.end() + 8]) or \
                (plain and _LOC_POINTS.search(t[:m.start()]) and
                 not re.search(r"happy ?hours?\W+$", t[:m.start()], re.I)):
            continue
        add("location_in_venue", _place(m), None, _clause(t, m.start(), m.end()), src)
        break
    # ---- dine_in_only
    also = any(_DINE_ALSO.search(t) for _, t in texts)
    for src, t in texts:
        m = _DINE.search(t)
        if not m or also:
            continue
        ruled_out = m.group(0).lower().startswith("not ")          # "not valid for take-out": dine-in only, said so
        cl = _clause(t, m.start(), m.end())
        if not ruled_out and (_negated(t, m.start()) or _other_channel_too(cl)):
            continue
        add("dine_in_only", None, None, cl, src)
        break
    # ---- day_part: only for a row that stores no hours
    if not (row.get("start_time") or row.get("end_time")):
        dp = day_part_of(row)
        if dp:
            add("day_part", dp[0], None, dp[2], dp[1])
    # ---- during_event
    for src, t in texts:
        m = _EVENT.search(t)
        if m and not _negated(t, m.start()) and not _EVENT_NOT.search(m.group("ev")) and \
                not _EVENT_ADDED.search(t[:m.start()]):
            add("during_event", re.sub(r"\s+", " ", m.group("ev")).strip().lower()[:60], None,
                _clause(t, m.start(), m.end()), src)
            break
    # ---- limit
    for src, t in texts:
        m = _LIMIT.search(t)
        if m and not _negated(t, m.start()):
            add("limit", None, None, _clause(t, m.start(), m.end()), src)
            break
    # ---- limit: what the reader noted and no rule above read; an event that turns the deal off ("not on game days")
    said = {w for x in out if x["kind"] != "discount" for w in _NOTE_WORDS.findall((x["text"] or "").lower())}
    off = [_clause(row["summary"][m.start():], 0, len(m[0])) for m in _EVENT_OFF.finditer(row["summary"])]
    for c in dict.fromkeys(note_of(row["summary"]) + off):
        if not said.issuperset(_NOTE_WORDS.findall(_NOTE_VERB.sub("", c.lower()))):
            add("limit", None, None, c, "summary")
    out.sort(key=lambda c: KINDS.index(c["kind"]))
    return out[:MAX_CONDITIONS]


# the reader's own condition note: ingest keeps it as the summary's closing parenthesis ("(requires any brunch entree)")
_NOTE = re.compile(r"\s*\(((?:[^()]|\([^()]*\))*)\)[\s.]*$")
_NOTE_LIMITS = re.compile(r"\b(?:only|excl\w+|except|not? (?:valid|available|offered|substitut\w+|combin\w+|to[- ]?go|take[- ]?out)|"
                          r"not during|can(?:not|'t)|must|requir\w+|with (?:a |an |any |the )?purchase|purchase of|minimum|maximum|min\.?|"
                          r"at (?:the )?(?:bar|counter)|participating|while supplies|per (?:person|table|guest|party|check)|"
                          r"whole table|ages? \d+|\d+ minutes?|members?|mention|reservations?|dine[- ]?in|in[- ]house|"
                          r"pick[- ]?up|carry[- ]?out|take[- ]?out)\b", re.I)
_NOTE_ASIDE = re.compile(r"\b(?:page|listed|listing|excerpt|heading|conflict\w*|wording|text|stated?|not a deal)\b|^no (?:code|app|limit|minimum|purchase)\b", re.I)

_EVENT_OFF = re.compile(r"\b(?:not|never|except(?:ing)?|exclud\w*|paused?|unavailable|suspended)\b[^.;()]{0,80}?"
                        r"\b(?:games?|matche?s?|shows?|concerts?|events?|season)\b(?: (?:day|night)s?)?", re.I)
_NOTE_WORDS = re.compile(r"[^\W\d_]{3,}|\d+")
_NOTE_VERB = re.compile(r"\b(?:requir\w+|must|valid|only)\b")


def note_of(summary: str | None) -> list[str]:
    """The limits in a summary's closing parenthesis, one per clause: not the menu's description ("includes soup"),
    nor the reader's remark about the page. Pure."""
    m = _NOTE.search(str(summary or ""))
    return [c for c in (re.sub(r"\s+", " ", x).strip(" .") for x in (m.group(1).split(";") if m else ()))
            if c and len(c) <= TEXT_MAX and _NOTE_LIMITS.search(c) and not _NOTE_ASIDE.search(c)]


def with_note(row: dict, note: str) -> dict:
    """The row with one more limit in its summary's closing parenthesis. Pure."""
    note = re.sub(r"\s*[()]+\s*", ", ", str(note)).strip(" ,.")
    s = str(row.get("summary") or row.get("title") or "").strip()
    m = _NOTE.search(s)
    return {**row, "summary": f"{s[:m.start()]} ({m.group(1)}; {note})" if m else f"{s.rstrip(' .')} ({note})"}


def without_note(row: dict, words: str) -> dict:
    """The row without the clauses of its summary's closing parenthesis that these words name. Pure."""
    s, gone = str(row.get("summary") or ""), re.sub(r"\s+", " ", str(words)).lower()
    m = _NOTE.search(s)
    left = [c.strip() for c in m.group(1).split(";") if c.strip(" .").lower() not in gone] if m else []
    return {**row, "summary": s[:m.start()] + (f" ({'; '.join(left)})" if left else "")} if m else row


# ---------------------------------------------------------------- the stored rows
def row_sig(row: dict, quotes=()) -> str:
    """What a deal's conditions were derived from: a change to any of it makes the stored rows stale."""
    items = row.get("items")
    if isinstance(items, str):                 # the stored column is JSON text; a served row may hold it parsed
        try:
            items = json.loads(items)
        except ValueError:
            pass
    key = json.dumps([RULES, row.get("title"), row.get("summary"), sorted(str(q) for q in quotes or [] if q),
                      bool(row.get("start_time") or row.get("end_time")), items], sort_keys=True, default=str)
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def ensure(con) -> None:
    """The table, on a store made before schema 21 (store.connect makes it on every new connection)."""
    from . import store
    con.execute(store.CONDITION_DDL)


def _quotes(con, ids: list[str]) -> dict[str, list[str]]:
    """{deal_id: [quote line, by url]} for these deals."""
    quotes: dict[str, list[str]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for did, q in con.execute(f"SELECT deal_id, quote FROM evidence WHERE deal_id IN ({','.join('?' * len(chunk))}) "
                                  "ORDER BY deal_id, url", chunk):
            if q:
                quotes.setdefault(did, []).append(q)
    return quotes


def _stored(con, did: str) -> list[dict]:
    return [dict(zip(COLS, r)) for r in con.execute(
        f"SELECT {','.join(COLS)} FROM deal_condition WHERE deal_id=? ORDER BY ord", (did,))]


def _put(con, did: str, conds: list[dict], sig: str) -> None:
    con.execute("DELETE FROM deal_condition WHERE deal_id=?", (did,))
    for i, c in enumerate(conds):
        con.execute(f"INSERT INTO deal_condition ({','.join(COLS)}) VALUES (?,?,?,?,?,?,?,?,?)",
                    (did, i, c["kind"], c.get("value"), c.get("amount"), c.get("applies_to"), c.get("text"), c["source"],
                     sig))


def write_conditions(con, deal_id: str) -> int:
    """(Re)write one deal's conditions from its stored row and quote lines. Caller commits. Returns the number
    stored. With the switch off nothing is written (the stored rows stay as they are)."""
    if not on():
        return 0
    r = con.execute("SELECT deal_id, scope, title, summary, items, start_time, end_time FROM deals WHERE deal_id=?",
                    (deal_id,)).fetchone()
    if r is None:
        con.execute("DELETE FROM deal_condition WHERE deal_id=?", (deal_id,))
        return 0
    row = dict(r)
    q = _quotes(con, [deal_id]).get(deal_id, [])
    conds = derive(row, q)
    _put(con, deal_id, conds, row_sig(row, q))
    return len(conds)


def load(con, deal_ids: list[str]) -> dict[str, list[dict]]:
    """{deal_id: [stored condition row, ord order]} (no entry for a deal with none; {} on a store without the table)."""
    out: dict[str, list[dict]] = {}
    try:
        for i in range(0, len(deal_ids), 500):
            chunk = deal_ids[i:i + 500]
            for r in con.execute(f"SELECT {','.join(COLS)} FROM deal_condition WHERE deal_id IN "
                                 f"({','.join('?' * len(chunk))}) ORDER BY deal_id, ord", chunk):
                c = dict(zip(COLS, r))
                out.setdefault(c["deal_id"], []).append(c)
    except Exception:  # noqa: BLE001 - a store without the table yet (an old copy): no deal has conditions
        return {}
    return out


def shape(conds: list[dict]) -> list[dict]:
    """Stored rows as served: only the SERVED keys, nothing empty."""
    return [{k: c[k] for k in SERVED if c.get(k) is not None} for c in conds]


def _row_quotes(d: dict) -> list[str]:
    return [e.get("quote") for e in d.get("evidence") or [] if e.get("quote")]


def attach(deals: list[dict], conds: dict[str, list[dict]]) -> None:
    """Search's read: deal["conditions"] = its stored rows while they were derived from this version of the row (its
    title, summary, quote lines: the deal carries `evidence` here). A deal with no fresh rows gets no key (for_row
    then reads the rules for the few rows an answer returns)."""
    if not on():
        return
    for d in deals:
        cs = conds.get(d.get("deal_id"))
        if cs and cs[0]["sig"] == row_sig(d, _row_quotes(d)):
            d["conditions"] = shape(cs)


def for_row(d: dict) -> list[dict] | None:
    """A served row's conditions: what attach() put on it, else (a row with no stored rows, or stale ones) the rules
    read from its words as they are now. None when there are none or the switch is off. Never raises."""
    if not on():
        return None
    if "conditions" in d:
        return d["conditions"] or None
    try:
        return shape(derive(d, _row_quotes(d))) or None
    except Exception:  # noqa: BLE001 - a served row never fails on a condition rule
        return None


def lean(conds: list[dict] | None, full: bool = False) -> list[dict] | None:
    """A served row's conditions in the lean answer: the typed part (kind, value, amount, applies_to); the words a
    condition was read from only where they are all it has (a limit, a discount that names nothing). full: as stored."""
    if not conds or full:
        return conds or None
    return [{k: c[k] for k in ("kind", "value", "amount", "applies_to", "text") if k in c and
             (k != "text" or (c["kind"] != "dine_in_only" and not any(x in c for x in ("value", "amount", "applies_to"))))}
            for c in conds]


def of(con, deal_id: str) -> list[dict]:
    """One deal's conditions as served (the packet builder, get_object): its stored rows while their sig matches the
    row as it is stored now, else the rules read from the row now. [] when none, or the switch is off."""
    if not on():
        return []
    r = con.execute("SELECT title, summary, items, start_time, end_time FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if r is None:
        return []
    row, q = dict(r), _quotes(con, [deal_id]).get(deal_id, [])
    cs = load(con, [deal_id]).get(deal_id)
    if cs and cs[0]["sig"] == row_sig(row, q):
        return shape(cs)
    return shape(derive(row, q))


# ---------------------------------------------------------------- the backfill (store only)
def plan(con, all_rows: bool = False) -> list[dict]:
    """Every venue deal (active only unless all_rows) whose stored conditions differ from what derive() gives now:
    [{deal_id, title, before: [stored rows], after: [conditions], sig}]. Reads only."""
    ensure_ok = True
    try:
        con.execute("SELECT 1 FROM deal_condition LIMIT 1")
    except Exception:  # noqa: BLE001 - a read-only copy made before schema 21
        ensure_ok = False
    rows = [dict(r) for r in con.execute(
        "SELECT deal_id, title, summary, items, start_time, end_time FROM deals WHERE scope='venue'"
        + ("" if all_rows else " AND status='active'") + " ORDER BY deal_id")]
    ids = [r["deal_id"] for r in rows]
    quotes = _quotes(con, ids)
    old = load(con, ids) if ensure_ok else {}
    out = []
    for r in rows:
        did = r["deal_id"]
        q = quotes.get(did, [])
        sig = row_sig(r, q)
        after = derive(r, q)
        before = old.get(did, [])
        same = len(before) == len(after) and all(
            b["sig"] == sig and all(b.get(k) == a.get(k) for k in SERVED) for b, a in zip(before, after))
        if not same:
            out.append({"deal_id": did, "title": r["title"], "before": before, "after": after, "sig": sig})
    return out


def backfill(con, mode: str = "dry-run", log: str | None = None, all_rows: bool = False) -> dict:
    """mode 'dry-run' (counts and a sample; writes nothing), 'apply' (writes each changed deal's conditions, one JSON
    line per deal to `log`, before and after, and commits) or 'undo' (reads `log` and puts back every deal whose
    stored conditions are still what this job wrote; a deal written since is left alone and counted). Store-only: only
    the deal_condition table is written (no deals column, tag, tier, hold or deal_change row)."""
    from collections import Counter
    from . import store
    if mode == "undo":
        if not log or not os.path.exists(log):
            raise SystemExit(f"refused: --undo needs the --log of the --apply run ({log!r} not found)")
        ensure(con)
        done = Counter()
        entries = [json.loads(x) for x in open(log) if x.strip()]
        for e in reversed(entries):
            if e.get("kind") != "apply":
                continue
            did = e["deal_id"]
            now = [{k: c.get(k) for k in COLS[2:]} for c in _stored(con, did)]
            if now != [{**{k: c.get(k) for k in SERVED}, "sig": e["sig"]} for c in e["after"]]:
                done["changed_since"] += 1
                continue
            con.execute("DELETE FROM deal_condition WHERE deal_id=?", (did,))
            for b in e["before"]:
                con.execute(f"INSERT INTO deal_condition ({','.join(COLS)}) VALUES (?,?,?,?,?,?,?,?,?)",
                            [b.get(c) for c in COLS])
            done["undone"] += 1
        con.commit()
        with open(log, "a") as f:
            f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
        return {"mode": "undo", "undone": done["undone"], "changed_since": done["changed_since"], "log": log}
    todo = plan(con, all_rows)
    kinds = Counter(c["kind"] for d in todo for c in d["after"])
    srcs = Counter(c["source"] for d in todo for c in d["after"])
    out = {"mode": mode, "deals_changed": len(todo), "deals_with_conditions": sum(1 for d in todo if d["after"]),
           "cleared": sum(1 for d in todo if d["before"] and not d["after"]),
           "conditions": sum(kinds.values()), "by_kind": {k: kinds[k] for k in KINDS if kinds[k]},
           "by_source": dict(sorted(srcs.items())),
           "sample": [{"deal_id": d["deal_id"], "title": d["title"], "conditions": shape(d["after"])}
                      for d in [x for x in todo if x["after"]][:25]]}
    if mode != "apply":
        return out
    if not log:
        raise SystemExit("refused: --apply needs --log (the undo reads it)")
    ensure(con)
    with open(log, "a") as f:
        for d in todo:
            _put(con, d["deal_id"], d["after"], d["sig"])
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": d["deal_id"], "sig": d["sig"],
                                "before": d["before"], "after": d["after"]}, default=str) + "\n")
    con.commit()
    out["log"] = log
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("conditions", help="(2026-12-06, atlas/conditions.py) each deal's typed conditions (minimum "
                                          "spend, audience, with a purchase, at the bar, dine-in only, meal period) "
                                          "from its own stored words; dry run by default; --apply --log F, "
                                          "--undo --log F; store-only (writes deal_condition only)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="JSONL log: --apply appends one line per deal; --undo reads it")
    x.add_argument("--all", action="store_true", help="every venue row, not only the active ones")
    x.add_argument("--report", default=None, help="write the whole plan (every changed deal) to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply on a scratch copy: skip the backup (C10)")


def cli(a) -> int:
    from . import onboard, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode != "undo" and not on():
        print(json.dumps({"error": f"{SWITCH}=0: conditions are off"}))
        return 2
    if mode in ("apply", "undo") and not a.log:
        print(json.dumps({"error": f"--{mode} needs --log"}))
        return 2
    if mode == "dry-run":
        r = backfill(con, mode, all_rows=a.all)
    else:
        if not a.no_backup:
            from .jobs import backup_db
            print(json.dumps({"backup": backup_db()}))          # C10: a failed backup stops here
        try:
            with onboard.morning_lock(con):
                r = backfill(con, mode, log=a.log, all_rows=a.all)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
    if a.report:
        open(a.report, "w").write(json.dumps(dict(r, plan=plan(con, a.all)) if mode == "dry-run" else r, indent=1,
                                             default=str))
    print(json.dumps(r, indent=1, default=str))
    return 0
