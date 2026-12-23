"""Rows that are not deals by the owner's rules: classed at the write point, stored with the reason, not served
(2026-12-06; docs/DECISIONS.md "Non-deal classes at the write point (ingest-filter)").

docs/PLAN.md, "Shelved or out": "Per-user, targeted or one-time offers and codes: never stored or surfaced"; from a
rewards programme only an offer that is the same for every member counts. The store served such rows all the same
(gate `new_customer`, ranked last): on 2026-12-06 the daily gate read 17 of 150 served rows as not a deal (a
first-order reward, a loyalty pitch, a ticketed trip among them), 13 of 21 wrong new rows of the watched-gap read were
sign-up and loyalty rewards, party packages with a minimum, holiday menus at a plain price and tickets, and the
sibling-terms read found 5 sign-up / loyalty rows served. docs/eval/QUESTIONS_v2.md section 1 calls every class here
`not_a_deal`.

Rules only, on the row's own words: its title and summary (what the extraction said the offer is), its quote lines
(the page's words for it), its gates and basis tags. Nothing is fetched, no model is called. Classes (gift_card is tried first, then in this order; first match wins):

  per_user        one-time or per-person rewards: a reward for signing up, joining a list / club / rewards programme,
                  downloading the app or creating an account; a first-order / first-visit / new-customer discount; a
                  birthday reward; a refer-a-friend reward; a points pitch ("earn 1 point per $1", "$5 off every 75
                  points", "exclusive offers for members" with no stated offer). NOT a stated offer every member gets
                  ("rewards members: $5 burgers on Mondays", "12% off Wednesdays for registered users").
  private_event   party / group / private-event packages, buyouts, room hire and catering offers: priced per person
                  for a group, with a guest or spend minimum, or a catering order discount.
  ticketed        tickets, admission, cover, entry fees, classes, workshops, tours, tastings and trips sold at a price
                  ("paint & sip $45", "tickets $25"). NOT a freebie or discount a ticket holder gets ("show your
                  ticket stub for 10% off"), and NOT a priced food or drink offer during an event.
  holiday_menu    a holiday's set menu, dinner, brunch or buffet at a plain price (Thanksgiving dinner $65, a New
                  Year's Eve prix fixe), with no saving or freebie stated in the row's words.
  gift_card       gift-card bonuses and gift-card sales ("buy $50 in gift cards, get a $10 bonus card").

Left alone on purpose: plain menu prices, cheap menu items, combos and standing set / prix-fixe meals (the owner's
question on menu prices is open), paid-membership perks, cash discounts, times-only happy hours (their own hold).

How a classed row is kept from serving: hold hold_not_deal:<id> (holds.py) = {class, why, at} (the row, its evidence and
its history stay, so audits see it), read by doubt.doubts as reason `not_a_deal` (on by default since 2026-12-08, as the
server and the morning job had run it; ATLAS_NOT_DEAL=0 = nothing marked at the write point, no mark read, marks stay). The mark is re-tested at read time against the row's words as they are now: a
rewrite the rules no longer class lifts the hold by itself. An owner restore made after the mark wins
(doubt._restored_after), and a row with an owner decision on file is never marked.

    classify(row, tags, quotes) -> {"class", "why"} | None        pure
    mark_at_write(con, did, row, tags, quotes) -> str | None      writer.write_local, after the row is stored
    holds(con, deal_ids) -> {deal_id: (class, at)}                doubt.doubts
    plan / apply / undo, add_parser / cli                         `jobs not-deals` (dry run | --apply | --undo, --log)
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
import sqlite3
from datetime import datetime, timezone

SOURCE = "not-deals"
HOLD_KEY = "hold_not_deal:"
REASON = "not_a_deal"
CLASSES = ("per_user", "private_event", "ticketed", "holiday_menu", "gift_card")
HOLIDAY_ITEM = 15.0            # ... and no price in the title under this (a list of item specials)
HOLIDAY_PRICE = 25.0           # a holiday "dinner" / "menu" priced from here is a set meal, not a drink special
QUOTE_STORED = 160             # store.upsert_deal's cut of an evidence quote
JOB_BYS = ("reread", "row-check", "carried-recheck")   # marks a job set by its own rule: kept until
# the adjudicator's two machine readers serve the row (atlas/adjudicate.py, 2026-12-11: no human step)
RULES = 2                      # bump when classify() changes what it returns (recorded in each mark); 2: class-bound


def on() -> bool:
    """Rows are marked at the write point and marks are read at serving. On by default since 2026-12-08 (the owner rule:
    per-user and one-time offers are never surfaced; the server and the morning job ran with ATLAS_NOT_DEAL=1);
    ATLAS_NOT_DEAL=0 turns it off. The job marks whatever the switch says."""
    return _switch("ATLAS_NOT_DEAL")


def _jl(v) -> list:
    if isinstance(v, (list, tuple)):
        return list(v)
    try:
        x = json.loads(v) if v else []
    except (TypeError, ValueError):
        return []
    return x if isinstance(x, list) else []


def _fold(s) -> str:
    s = str(s or "").lower().replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------------------------------------------- shared words
_SAVING = re.compile(
    r"\d\s?% off|\bpercent off\b|\$\s?\d+(?:\.\d\d)? off\b|\bhalf[- ](?:off|price)|\b(?:1/2|½) (?:off|price)|"
    r"\bbogo\b|\bbuy (?:one|1|two|2)\b[^.|]{0,40}\bget\b|\b2[- ]for[- ]1\b|\btwo[- ]for[- ]one\b|\bfree\b|"
    r"\bcomplimentary\b|\bon the house\b|\bdiscount(?:ed|s)?\b|\bsave\b|\bsavings?\b|\breg(?:ular(?:ly)?)?\.? (?:price )?\$|"
    r"\bkids eat free\b|\bspecial price\b|\bearly[- ]bird\b")

# ------------------------------------------------------------------------------------------------------- per_user
_PROGRAMME = (r"(?:rewards?|loyalty|club|e-?club|vip|list|mailing list|email list|e-?mail(?:s| list)?|newsletter|texts?|"
              r"text (?:club|list|alerts?)|sms|app|account|family|insiders?|member(?:ship)?|program(?:me)?|perks|royalty|"
              r"extras|crew|circle|society|nation|community|updates)")
_JOIN = r"(?:sign(?:ing)?[- ]?up|join(?:ing)?|subscrib(?:e|ing)|register(?:ing)?|enroll(?:ing)?|opt(?:ing)?[- ]in)"
_GET = r"(?:get|gets|receive|receives|enjoy|earn|earns|score|unlock|unlocks|claim|save|for)"
# a reward for the act of joining: "when you sign up", "for joining", "sign up for rewards and get", "download our app"
_SIGNUP = re.compile(
    rf"\b(?:when|if|after|once) (?:you|they) (?:{_JOIN}|download|create an? (?:online )?account|become a member)\b|"
    rf"\bfor (?:signing up|joining|subscribing|registering|enrolling|downloading|creating an account|becoming a member)\b|"
    rf"\b{_JOIN}\b(?! us\b)[^.|]{{0,80}}?\b{_PROGRAMME}\b[^.|]{{0,60}}?\b(?:and|to|&|:|-)\s*{_GET}\b|"
    rf"\b{_JOIN} (?:now |today |here )?(?:and|to|&) {_GET}\b|"
    rf"\b{_JOIN} (?:bonus|reward|offer|gift|perk|freebie|special|discount|coupon)\b|"
    rf"\bwelcome (?:offer|reward|gift|bonus|treat|discount|coupon)\b|"
    rf"\bdownload(?:ing)? (?:the|our|their) (?:[\w+&'-]+ ){{0,6}}?app\b[^.|]{{0,60}}?\b(?:and|to|&)\s*(?!for\b){_GET}\b|"
    rf"\bdownload(?:ing)? (?:the|our|their) (?:[\w+&'-]+ ){{0,6}}?app for (?:\$|\d|a free|free)|"
    rf"\bfor (?:[\w&'-]+ ){{0,3}}sign[- ]?ups\b|\bbecome an? (?:[\w&'-]+ ){{0,4}}(?:vip|member|insider)\b[^.|]{{0,20}}?(?:and|&|to) {_GET}\b|"
    rf"\bnew (?:rewards? |loyalty |app |e-?club |club |email |online |mobile |vip |text )*"
    rf"(?:members?|sign[- ]?ups?|subscribers?|customers?|users?|guests?|diners?|accounts?|clients?|patients?)\b|"
    rf"\bfirst[- ]time (?:customers?|guests?|diners?|users?|visitors?|orders?|app users?|online orders?|purchase)\b|"
    rf"\bfirst[- ]timers?\b")
# the page's own line, read only for a row the extraction based on signup_reward: "sign up ... and receive ..."
_SIGNUP_QUOTE = re.compile(rf"\b{_JOIN}\b(?! us\b)[^.|]{{0,80}}?(?:\band\b|\bto\b|&|,)\s*{_GET}\b")
# the weak form, "with sign-up" / "on registration": a condition as often as a reward, so not beside a weekday schedule
_SIGNUP_WEAK = re.compile(
    rf"\b(?:with|on|upon|at|after|just for) (?:(?!guest)[\w&'-]+ ){{0,5}}?"
    rf"(?:sign[- ]?up|signing up|registration|enrollment|enrolment|joining|download)\b(?! (?:sheet|required|is required))")
_WEEKDAYS = re.compile(r"\b(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:days?)?\b|\bweekdays?\b|\bweekends?\b")
_FIRST = re.compile(
    r"\b(?:your|their|a|1st|on|the|my) (?:very )?(?:first|1st) (?:online |app |mobile |web(?:site)? |delivery |pick-?up |"
    r"in-?app |digital |direct |catering |takeout |take-out |to-go )*(?:order|purchase|visit|meal|booking|reservation|"
    r"box|subscription)\b|"
    r"\bfirst (?:online |app |mobile |web(?:site)? |delivery |pick-?up |in-?app |digital |direct )+(?:order|purchase)s?\b|"
    r"(?:^|[|:(] ?)first (?:order|purchase|visit)\b|\boff first (?:order|purchase|visit)\b|\bfirst[- ]order\b")
_NOT_SIGNUP = re.compile(r"\bno (?:sign[- ]?up|registration|membership|ticket|rsvp|account)\b|\bwithout (?:signing up|joining|"
                         r"an account|a membership)\b|\b(?:sign[- ]?up|register|join) (?:not|is not|isn't) (?:required|needed)\b|"
                         r"\bno need to (?:sign|join|register)\b")
# joining something that is not a programme: a class, a league, a team, a run club's run, trivia
_ACTIVITY = re.compile(r"\b(?:sign(?:ing)?[- ]?up|join(?:ing)?|register(?:ing)?)\b[^.|]{0,40}\b(?:class|league|team|trivia|"
                       r"tournament|run|ride|race|bingo|karaoke|open mic|game|event|party|workshop|tasting|waitlist)\b")
_BIRTHDAY = re.compile(r"\b(?:birthdays?|b-?days?)\b")
_BIRTHDAY_NOT = re.compile(r"\bbirthday (?:part(?:y|ies)|package|celebration package|cake\b(?! free)|bash\b)|"
                           r"\b(?:our|the bar's|anniversary and|restaurant's|\d+(?:st|nd|rd|th)) birthday\b|"
                           r"\bbirthday of\b|'s birthday\b")
_REFERRAL = re.compile(r"\brefer(?:s|red|ring)? (?:a|your|\d+) (?:friend|buddy|colleague|business|customer)s?\b|"
                       r"\breferral (?:reward|bonus|program|programme|credit|code|offer)\b|"
                       r"\b(?:give|gift) \$?\d+,? ?(?:and )?get \$?\d+\b")
_POINTS = re.compile(
    r"\b(?:earn|earns|earning|collect|rack up|accumulate|get|gets|receive)\b[^.|]{0,40}\b(?:points?|stamps?|stars?|punch(?:es)?)\b|"
    r"\b\d[\d,]*x? (?:bonus )?points\b|\b(?:points?|stamps?|punch(?:es)?|stars?) (?:per|for every|for each|on every|with every)\b|"
    r"\b(?:every|each|at|reach|after|once you reach|for) \d[\d,]* (?:points?|stamps?|punches|stars?|visits?)\b|"
    r"\b(?:double|triple|2x|3x|bonus) (?:points?|stamps?|stars?)\b|\bpoints? (?:=|equals?|unlocks?|gets?|earns?)\b|"
    r"\bredeem(?:ing|able)? (?:your |\d+ )?(?:points?|stamps?|stars?|rewards)\b|"
    r"\b(?:punch|stamp|loyalty|frequent[- ]\w+) card\b|"
    r"\bcash ?back\b|\b(?:rewards?|loyalty|members?)\b[^|]{0,60}\b(?:after|for) every \$\s?\d+ (?:spent|you spend|in purchases)\b|\bredeem(?:ing)? (?:[\w-]+ ){1,3}points\b")
# a schedule in the row's own words: an offer every member gets every Monday is not a reward for joining
_RECURS = re.compile(r"\b(?:daily|every ?day|everyday|every (?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?|"
                     r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b|each (?:week|month)|every (?:week|month)|monthly|weekly)\b")
_PITCH = re.compile(r"\bexclusive (?:member )?(?:deals?|offers?|rewards?|perks?|discounts?|promotions?|specials?|savings|coupons?)\b|"
                    r"\b(?:special|member|members-only|personali[sz]ed|surprise) (?:offers?|rewards?|perks?|deals?) (?:and|&|like|such as)\b|"
                    r"\b(?:rewards?|perks|offers|deals|freebies|free (?:food|stuff|pizza|coffee|drinks?)) (?:and more|& more)\b")
_LOYAL_GATES = {"loyalty", "signup", "new_customer", "membership", "app"}

# ----------------------------------------------------------------------------------------------------- private_event
# read in the TITLE (the offer as named); a summary's "gratuity added to parties of 6" or "closed for a private
# event" is a condition of another offer, not a package
_EVENT_TITLE = re.compile(
    r"\b(?:party|parties|group|event|events|celebration|buyout|buy-out|wedding|shower|reception|corporate|"
    r"team[- ]building|private (?:dining|event|party|room)|bachelor(?:ette)?|birthday|holiday party|"
    r"graduation|rehearsal dinner|quincea[ñn]era|field trip|banquet) (?:packages?|pricing)\b|"
    r"\bprivate (?:event|part(?:y|ies)|dining|room|hire|buyouts?|function|celebration|booking|rental)s?\b|"
    r"\b(?:full|partial|venue|restaurant|bar|room) (?:buy-?outs?|rental|hire)\b|\bbuy-?outs?\b|\bsemi-private\b|"
    r"\broom (?:rental|fee|hire|minimum)\b|\b(?:book|host|plan) (?:your|a|an|the) (?:\w+ ){0,3}"
    r"(?:party|event|celebration|gathering|shower|reception|outing|holiday party|buyout)\b|"
    r"\bbanquet (?:dinner|lunch|hall|room|menu|facilit\w+)\b|\bgroup (?:dining|events?|bookings?|menu|rates?|outings?)\b|"
    r"\bfood (?:and|&) beverage minimum\b|\bf&b minimum\b")
# the same, said plainly in the summary
_EVENT_SUMMARY = re.compile(
    r"\b(?:party|private[- ]event|private[- ]party|group|event|banquet|corporate|wedding) packages?\b|\bbuy-?outs?\b|"
    r"\broom (?:rental|fee|hire)\b|\bfood (?:and|&) beverage minimum\b|\bf&b minimum\b|"
    r"\b(?:for|as an?|is an?|under) private (?:events?|part(?:y|ies)|dining)\b|\bprivate (?:event|party) (?:offer|option|pricing|menu)\b")
_GUEST_MIN = re.compile(r"\b(?:minimum|min\.?)(?: of)? (\d+) (?:guests|people|persons|ppl|pax|adults|kids|children)\b|"
                        r"\b(\d+)[- ](?:guest|person|people|ppl|pax) minimum\b|"
                        r"\b(?:for|of) (?:groups|parties) of (\d+)(?: or more|\+| and up| to \d+)?|"
                        r"\b(?:groups|parties) of (\d+) (?:or more|\+|and up)|\b(\d+)\+ (?:guests|people)\b")
GUEST_MIN = 8                  # "minimum 10 persons" is a group booking; "for groups of 4+" is a table of friends
_CATERING_TITLE = re.compile(r"\bcater(?:ing|ed)\b")
_CATERING_SUMMARY = re.compile(r"\bcatering (?:special|orders?|menu|packages?|deal|discount|trays?|offer|coupon|only)\b|"
                               r"\boff (?:all |any |your |next |first )?catering\b|\bon (?:all |any |your )?catering orders\b")
_NEGATED = re.compile(r"\b(?:not (?:valid|available|applicable|for)|excludes?|excluding|except|cannot be (?:used|applied)|"
                      r"does not (?:apply|include)|not including|no|unless|closed for|gratuity (?:\w+ ){0,4}|split checks? (?:\w+ ){0,3}|"
                      r"reservations? (?:\w+ ){0,5})"
                      r"(?:[\w,&/$%-]+ ){0,6}?(?:cater(?:ing|ed)|private (?:events?|part(?:y|ies))|large (?:groups?|part(?:y|ies))|"
                      r"(?:groups?|parties|party) of \d+|parties (?:over|larger)|banquets?)\b[^.|;)]*")

# ---------------------------------------------------------------------------------------------------------- ticketed
# read in the TITLE: "NYE party tickets from $35", "$25 ticket: three cookies ...", "$10 entry + complimentary drink"
_TICKET = re.compile(
    r"\btickets?\b|\$\s?\d+(?:\.\d\d)?\+? ?(?:per |a |/ ?|each )?(?:admission|cover|entry|registration|buy-?in|entry fee|"
    r"per player|per team|per bowler|per golfer|per racer|per rider|per runner)\b|"
    r"\b(?:admission|cover(?: charge)?|entry(?: fee)?|registration(?: fee)?|buy-?in|entrance(?: fee)?)"
    r"(?: is| are|:| -| for| only| just| price[sd]?(?: at)?| cost[s]?| starts? at| start(?:ing)? at| from)* \$\s?\d|"
    r"\bgeneral admission\b")
_CLASS_WORD = (r"(?:class(?:es)?|workshops?|masterclass(?:es)?|seminars?|lessons?|clinics?|paint (?:and|&|n|'n') sip|"
               r"sip (?:and|&|n|'n') paint|paint night|(?:brewery|distillery|winery|vineyard|cellar|factory|walking|boat|"
               r"bus|guided|ghost|facility|farm|roastery|behind[- ]the[- ]scenes) tours?|(?:bus|road|day|ski|fishing) trips?|"
               r"wreath[- ]making|candle[- ]making|cookie decorating|gingerbread (?:house )?(?:decorating|building|workshop))")
_CLASS = re.compile(rf"\b{_CLASS_WORD}\b[^|]{{0,60}}\$\s?\d|\$\s?\d+(?:\.\d\d)?\+?[^|$]{{0,30}}\b{_CLASS_WORD}\b|"
                    r"\btrip (?:to|up|down)\b[^|]{0,80}\$\s?\d")
# said in the summary: "(Ticketed family-friendly event)", "this arts & drafts is ticketed, $90 includes ..."
_TICKETED_SUMMARY = re.compile(r"\(ticketed\b|\bticketed (?:event|class|dinner|tasting|experience|collab|monthly|family|workshop|"
                               r"brunch|party|show)\b|\b(?:is|are) ticketed\b|\bticket price\b|\btickets? (?:are |is |cost |from |"
                               r"start(?:s|ing)? at )?\$\s?\d")
# a freebie or discount a ticket holder gets, a free event, or an offer made during an event is not a ticket sale
_TICKET_PERK = re.compile(
    r"\b(?:show|present|bring|with|flash)(?: us| your| a| an| the| any| same[- ]day)*(?: [\w&'-]+){0,5} (?:tickets?|ticket stubs?|"
    r"stubs?|wristbands?|pass(?:es)?|playbills?|badges?|bibs?)\b|\bticket[- ]?holders?\b|\bticket stubs?\b|"
    r"\bno (?:cover|tickets?|admission|entry fee|registration)\b|\bfree (?:[\w&'-]+ ){0,3}(?:admission|entry|cover|tickets?|"
    r"class(?:es)?|lessons?|workshops?|tours?)\b|\bfree to (?:play|enter|attend|join)\b|"
    r"\b(?:raffle|drink|beer|food|meal|game|arcade|ride|play|sunday|season|lottery|golden|parking) tickets?\b|"
    r"\btickets? (?:for|to) (?:the )?raffle\b|\bticket to ride\b|\bwin (?:a |two |2 |free )?(?:pair of )?tickets\b|"
    r"\b(?:after|before|during|following|unless there is an?|event itself is)(?: [\w&'-]+){0,4} (?:class(?:es)?|lessons?|workshops?|"
    r"tours?|ticketed|event|show|game|concert)\b|\btickets? required\b|\boff (?:[\w&'-]+ ){0,4}(?:lessons?|class(?:es)?)\b")

# ------------------------------------------------------------------------------------------------------ holiday_menu
_HOLIDAY = re.compile(
    r"\b(?:thanksgiving|friendsgiving|christmas(?: eve| day)?|xmas|x-mas|new year'?s?(?: eve| day)?|nye|"
    r"valentine'?s?(?: day)?|galentine'?s?|easter|mother'?s day|father'?s day|passover|seder|rosh hashanah|hanukkah|"
    r"chanukah|yom kippur|lunar new year|chinese new year|diwali|eid|st\.? patrick'?s(?: day)?|"
    r"st\.? paddy'?s|cinco de mayo|4th of july|fourth of july|independence day|halloween|juneteenth|mardi gras|"
    r"fat tuesday|oktoberfest|feast of (?:the )?seven fishes|noche buena|nochebuena|three kings|kwanzaa|"
    r"noel)\b")
# a holiday named as a bound of another offer's dates ("through the Tuesday before New Year's Eve", "except Easter")
_HOLIDAY_BOUND = re.compile(r"\b(?:before|through|thru|until|till|after|except|excluding|excludes|closed(?: on| for)?|not (?:valid|available)(?: on)?|since|from)"
                            r"(?: the)? (?:\w+ ){0,2}$")
_SET_MENU = re.compile(
    r"\b(?:prix[- ]?fixe|pre[- ]?fixe|price[- ]fixed?|fixed[- ]price|set menu|tasting menu|special menu|"
    r"(?:\d|two|three|four|five|six|seven|multi)[- ]course|courses?\b|buffet|feast|dinner|supper|brunch|lunch(?:eon)?|"
    r"menu|meal|dining|seating|tea service|afternoon tea|high tea|package|to[- ]go|take[- ]?(?:home|out)|"
    r"heat (?:and|&|n|'n') (?:serve|eat)|family[- ]style|pre-?orders?|turkey|ham|prime rib|experience|open bar|party|"
    r"celebration|gala|soir[ée]e|bash|tasting)\b")
_DRINK = re.compile(r"\b(?:bottomless|unlimited|mimosas?|bloody mar\w+|cocktails?|margaritas?|beers?|drafts?|pints?|steins?|"
                    r"shots?|wines? by|hurricanes?|refills?|happy hour|drink specials?)\b")
_PER_HEAD = re.compile(r"\$\s?\d+(?:\.\d\d)?\+? ?(?:per (?:person|guest|adult|child|head|couple|kid)|pp\b|p\.p\.|/ ?(?:person|guest|"
                       r"adult|pp|couple|child)|a (?:person|head|couple)|for (?:two|2|adults|children|kids|couples?)|each)|"
                       r"\b(?:adults?|children|kids|per person|per guest|per couple)\b[^.|]{0,20}\$\s?\d")

# --------------------------------------------------------------------------------------------------------- gift_card
_GIFT = re.compile(r"\b(?:e-?)?gift ?(?:cards?|certificates?|vouchers?)\b|\be-?gift\b|\bbonus (?:cards?|certificates?|bucks|cash)\b|"
                   r"\bgift cards?\b")
_GIFT_NOT = re.compile(r"\b(?:not (?:valid|available|applicable|redeemable)|excludes?|excluding|except|cannot be (?:used|applied|"
                       r"combined)|does not (?:apply|include)|not including|no|other than|exclusive of|excl\.?|"
                       r"alcohol,? (?:tax,? )?(?:or |and )?)(?:[\w,&/-]+ ){0,8}?(?:e-?)?gift ?(?:cards?|certificates?)\b|"
                       r"\bgift ?cards? (?:purchases? )?(?:excluded|not included|not valid|do(?:es)? not (?:apply|count|qualify))\b|"
                       r"\b(?:win|raffle|drawing|chance to win|prize|giveaway|enter to win|winner)\b[^.|]{0,60}\bgift ?(?:cards?|certificates?)\b|"
                       r"\bgift ?(?:cards?|certificates?)\b[^.|]{0,40}\b(?:prizes?|raffle|drawing|giveaway|winners?)\b")


def _text(row: dict) -> tuple[str, str]:
    """(the row's own description: title + summary, folded; its item names)"""
    names = " ".join(str((i or {}).get("name") or "") for i in _jl(row.get("items")) if isinstance(i, dict))
    return _fold(f"{row.get('title') or ''} | {row.get('summary') or ''}"), _fold(names)


def _hit(rx, s: str) -> str | None:
    m = rx.search(s)
    return m.group(0).strip()[:60] if m else None


def per_user_of(title: str, desc: str, quote: str, gates: set, basis: set) -> str | None:
    if _NOT_SIGNUP.search(desc) or _NOT_SIGNUP.search(quote):
        return None
    activity = bool(_ACTIVITY.search(desc))
    m = _hit(_FIRST, desc)
    if m:
        return f"first order / visit: \"{m}\""
    recurs = bool(_RECURS.search(desc))
    m = _hit(_SIGNUP, desc)
    if m and not activity and not recurs:
        return f"sign-up reward: \"{m}\""
    sched = recurs or bool(_WEEKDAYS.search(desc))
    m = _hit(_SIGNUP_WEAK, desc)
    if m and not activity and not sched:
        return f"sign-up reward: \"{m}\""
    if "signup_reward" in basis and not activity and not sched:
        m = _hit(_SIGNUP, quote) or _hit(_FIRST, quote) or _hit(_SIGNUP_QUOTE, quote)
        if m:
            return f"sign-up reward (basis signup_reward): \"{m}\""
    if _BIRTHDAY.search(desc) and not _BIRTHDAY_NOT.search(desc) and _SAVING.search(desc):
        return f"birthday reward: \"{_hit(_BIRTHDAY, desc)}\""
    m = _hit(_REFERRAL, desc)
    if m:
        return f"referral reward: \"{m}\""
    # (blind read 2026-12-06) the accrual words are read in the title only: a summary's "no app or punch card needed"
    # is not a pitch, and "buy 5, get the 6th free" in one purchase is a quantity deal, so no ordinal rule
    m = _hit(_POINTS, title)
    if m:
        return f"points pitch: \"{m}\""
    m = _hit(_PITCH, desc)
    if m and gates & _LOYAL_GATES:
        return f"loyalty pitch: \"{m}\""
    return None


def private_event_of(title: str, summary: str) -> str | None:
    t, sm = _NEGATED.sub(" ", title), _NEGATED.sub(" ", summary)
    m = _hit(_EVENT_TITLE, t) or _hit(_EVENT_SUMMARY, sm)
    if m:
        return f"party / private-event package: \"{m}\""
    for g in _GUEST_MIN.finditer(t):
        n = int(next(x for x in g.groups() if x))
        if n >= GUEST_MIN and not _SAVING.search(t):      # (review) a freebie for a big table is not a package
            return f"group booking with a guest minimum: \"{g.group(0).strip()}\""
    m = _hit(_CATERING_TITLE, t) or _hit(_CATERING_SUMMARY, sm)
    if m:
        return f"catering offer: \"{m}\""
    return None


# (2026-12-09, row-check; docs/DECISIONS.md "Row check for new rows") food or drink priced for the people at a class,
# workshop or lesson: the class is sold (a paint-and-sip studio's "$5 wine at the Snowtini class, Jan 7"), so the
# price is a perk of a ticket, not a restaurant offer. Read before the ticket-perk exemption, which lets "during the
# event" offers through: a trivia night or a game is open to anyone, a class is not
_CLASS_BOUND = re.compile(
    r"\b(?:during|at|with|for|in)(?: (?:the|a|an|our|your|any|each|every|all|its|this|these))?(?: [\w'&.-]+){0,6}? "
    r"(?:paint[- ]?(?:and|&|n|'n')[- ]?sip|sip[- ]?(?:and|&|n|'n')[- ]?paint|paint night|class(?:es)?|workshops?|"
    r"masterclass(?:es)?|lessons?|seminars?)\b|\bpaint[- ]?(?:and|&|n|'n')[- ]?sip\b|\bsip[- ]?(?:and|&|n|'n')[- ]?paint\b")
_CLASS_BOUND_NOT = re.compile(r"\bfree (?:[\w'&-]+ ){0,3}(?:class(?:es)?|lessons?|workshops?)\b|\bno (?:class|lesson|workshop)|\bwithout (?:a |the )?(?:class|lesson|workshop)|"
                              r"\b(?:no|without) (?:purchase|ticket|booking|registration)\b|\bclass of (?:19|20)\d\d\b|"
                              r"\bworld[- ]class\b|\bfirst[- ]class\b|\bhigh[- ]class\b")


def class_bound_of(title: str, summary: str) -> str | None:
    """Food or drink priced only for the people at a class, workshop or lesson (a paint-and-sip class's wine): the
    words, or None. Pure."""
    for s in (title, summary):
        t = _CLASS_BOUND_NOT.sub(" ", s)
        m = _hit(_CLASS_BOUND, t)
        if m:
            return m
    return None


def ticketed_of(title: str, summary: str) -> str | None:
    m = class_bound_of(title, summary)
    if m:
        return f"priced for the people at a class or workshop: \"{m}\""
    if _TICKET_PERK.search(title):
        return None
    m = _hit(_TICKET, title)
    if m:
        return f"ticket / admission: \"{m}\""
    m = _hit(_CLASS, title)
    if m:
        return f"class / tour / trip sold at a price: \"{m}\""
    m = _hit(_TICKETED_SUMMARY, summary)
    if m and "$" in title and not _TICKET_PERK.search(summary):
        return f"ticketed event: \"{m}\""
    return None


def holiday_menu_of(title: str, desc: str, quote: str, top_price: float) -> str | None:
    hm = _HOLIDAY.search(title)
    if not hm or not _SET_MENU.search(title) or _HOLIDAY_BOUND.search(title[:hm.start()]):
        return None
    h = hm.group(0)
    # (review) the price alone stands in for per-head wording only for one meal price: not beside drink words
    # ("$30 bottomless mimosas Easter brunch") and not in a list of item prices ("$8 hurricanes, ... $26 crawfish boil")
    prices = [float(x.replace(',', '')) for x in _PX.findall(title)]
    by_price = top_price >= HOLIDAY_PRICE and min(prices) >= HOLIDAY_ITEM and not _DRINK.search(title)
    if not (_PER_HEAD.search(title) or by_price or (not _DRINK.search(title) and (_PER_HEAD.search(desc) or _PER_HEAD.search(quote)))):
        return None
    if _SAVING.search(desc) or _SAVING.search(quote):
        return None
    return f"holiday set menu at a plain price: \"{h}\""


_GIFT_PRIZE = re.compile(r"\b(?:win|wins|winner|winners|winning|prizes?|raffle|drawing|giveaway|trivia|bingo|contest)\b")


def gift_card_of(title: str) -> str | None:
    if _GIFT_PRIZE.search(title):
        return None
    t = _GIFT_NOT.sub(" ", title)
    m = _hit(_GIFT, t)
    return f"gift-card offer: \"{m}\"" if m else None


_PX = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d{1,5})(?:\.\d{1,2})?")


def classify(row: dict, tags: dict | None, quotes: list[str] | None) -> dict | None:
    """The row's non-deal class, or None: {"class": one of CLASSES, "why": the rule and the words it read}. Pure:
    reads the row's title, summary, quote lines and its gate / basis tags."""
    tags = tags or {}
    gates = {str(g).lower() for g in _jl(tags.get("gate"))} | {str(g).lower() for g in _jl(tags.get("gates"))}
    basis = {str(b).lower() for b in _jl(tags.get("basis"))}
    desc, _names = _text(row)
    title = _fold(row.get("title"))
    quote = _fold(" | ".join(q for q in quotes or [] if q))
    summary = _fold(row.get("summary"))
    top = max([float(x.replace(',', '')) for x in _PX.findall(title)] or [0.0])
    for cls, why in (("gift_card", gift_card_of(title)),
                     ("per_user", per_user_of(title, desc, quote, gates, basis)),
                     ("private_event", private_event_of(title, summary)),
                     ("ticketed", ticketed_of(title, summary)),
                     ("holiday_menu", holiday_menu_of(title, desc, quote, top))):
        if why:
            return {"class": cls, "why": why}
    return None


# ------------------------------------------------------------------------------------------------- the hold (marks)
def _tags_of(con, did: str) -> dict:
    t: dict = {}
    for dim, val in con.execute("SELECT dim, value FROM tags WHERE deal_id=? AND dim IN ('gate','basis')", (did,)):
        t.setdefault(dim, []).append(val)
    return t


def _quotes_of(con, did: str) -> list[str]:
    return [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]


def classify_stored(con, did: str) -> dict | None:
    """classify() on the row as stored now (its fields, tags and quote lines). Reads only."""
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    return classify(dict(r), _tags_of(con, did), _quotes_of(con, did)) if r is not None else None


def _by(v) -> str | None:
    try:
        return (json.loads(v) or {}).get("by")
    except (TypeError, ValueError):
        return None


def _mark(con, did: str, c: dict, by: str, at: str | None = None) -> str:
    from . import store
    v = json.dumps({"class": c["class"], "why": c["why"][:200], "at": at or store.now_iso(), "by": by, "rules": RULES})
    from . import holds as _holds
    _holds.put(con, HOLD_KEY, did, v)                     # (plan PR 21) the typed hold table
    return v


def _owner_decided(con, ids) -> set[str]:
    ids, out = list(ids), set()
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        try:
            out |= {r[0] for r in con.execute(f"SELECT DISTINCT deal_id FROM deal_override WHERE deal_id IN "
                                              f"({','.join('?' * len(part))})", part)}
        except Exception:  # noqa: BLE001 - a store without the table: no owner decisions
            return set()
    return out


MARKED = {"n": 0, "last": None}     # rows the write point classed in this process


def mark_at_write(con, did: str, row: dict, tags: dict | None, quotes: list[str] | None) -> str | None:
    """The write point's step, after the row is stored: a row the rules class gets its mark (kept as first set while
    the class is the same), a row they no longer class loses it. A row with an owner decision on file is left alone.
    Returns the class, or None. Writes the hold table only; the caller commits."""
    if not on() or not did or row.get("scope") not in (None, "venue"):
        return None
    # (review) the stored quote is what holds() will read (store.upsert_deal keeps QUOTE_STORED characters)
    c = classify(row, tags, [str(q)[:QUOTE_STORED] for q in quotes or [] if q])
    from . import holds as _holds
    prev = _holds.get(con, HOLD_KEY, did)
    prev = (prev,) if prev is not None else None
    if prev is not None and _by(prev[0]) in JOB_BYS:
        # (review of #224; row-check 2026-12-09) a mark a job set by its own rule (by 'reread': a plain menu price the
        # re-read wrote; by 'row-check': a new row pending or failing its check) is not the write point's to lift or
        # replace: it stays until the adjudicator reads the row (row_check.settle lifts only its own pending mark on a pass)
        return c["class"] if c else None
    if c is None:
        if prev is not None:
            _holds.drop(con, HOLD_KEY, did)
        return None
    if _owner_decided(con, [did]):
        return None
    try:
        same = prev is not None and (json.loads(prev[0]) or {}).get("class") == c["class"]
    except (TypeError, ValueError):
        same = False
    if not same:
        _mark(con, did, c, "write")
        MARKED["n"] += 1
        MARKED["last"] = f"{did}: {c['class']}: {c['why'][:120]}"
    return c["class"]


def holds(con, deal_ids: list[str]) -> dict[str, tuple[str, str]]:
    """{deal_id: (class, when marked)} of the marked rows the rules still class, read from the row's words as they
    are now: a rewrite that is no longer one of the classes lifts the hold by itself. {} when off. Reads only."""
    if not on() or not deal_ids:
        return {}
    from . import store
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        try:
            from . import holds as _holds
            marks = _holds.many(con, HOLD_KEY, chunk)                    # (plan PR 21) the typed hold table
        except Exception as e:  # noqa: BLE001 - a store without the hold table: no such hold
            if not store.absent(e):
                raise                   # (2026-12-22) unread holds are not "no holds": a held row could be served
            return {}
        for did, v in marks.items():
            try:
                c = classify_stored(con, did)
            except sqlite3.Error:
                raise                   # the store could not be read: not "the rules no longer class it"
            except Exception:  # noqa: BLE001 - (review) the search path fails open: no hold on a row that cannot be read
                c = None
            if c is None:
                if _by(v) not in JOB_BYS:
                    continue
                c = {"class": (json.loads(v) or {}).get("class") or "plain_menu_price"}   # (review of #224) a job's own mark
            try:
                at = str((json.loads(v) or {}).get("at") or "")
            except (TypeError, ValueError):
                at = ""
            out[did] = (c["class"], at)
    return out


# ------------------------------------------------------------------------------------------------ the store-only job
def plan(con, classes: tuple = CLASSES, ids: list[str] | None = None) -> dict:
    """Every active venue row the rules class and no mark holds yet: {rows: [{deal_id, venue_id, title, class, why,
    served}], counts, counts_served, marked_already, skipped}. `served` is whether the row is served today (a tier
    other than unserved, no other hold). Rows with an owner decision on file are skipped (counted). Reads only."""
    from collections import Counter
    from . import doubt, tiers
    where = "" if not ids else f" AND deal_id IN ({','.join('?' * len(ids))})"
    rows = {r["deal_id"]: dict(r) for r in con.execute(
        f"SELECT * FROM deals WHERE status='active' AND scope='venue'{where}", list(ids or []))}
    tags: dict[str, dict] = {}
    for did, dim, val in con.execute("SELECT deal_id, dim, value FROM tags WHERE dim IN ('gate','basis')"):
        if did in rows:
            tags.setdefault(did, {}).setdefault(dim, []).append(val)
    ev: dict[str, list[str]] = {}
    for did, q in con.execute("SELECT deal_id, quote FROM evidence WHERE quote IS NOT NULL AND quote<>''"):
        if did in rows:
            ev.setdefault(did, []).append(q)
    from . import holds as _holds
    marked = set(_holds.every(con, HOLD_KEY))
    hits = {}
    for did, r in rows.items():
        c = classify(r, tags.get(did), ev.get(did))
        if c and c["class"] in classes:
            hits[did] = c
    owner = _owner_decided(con, hits)
    base = tiers.load(con, list(hits), hold=False) if hits else {}
    served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
    other = doubt.doubts(con, list(served)) if served else {}
    served -= {d for d, why in other.items() if why != REASON}
    out, skipped, already = [], Counter(), 0
    for did, c in hits.items():
        if did in owner:
            skipped["owner_decided"] += 1
            continue
        if did in marked:
            already += 1
            continue
        r = rows[did]
        out.append({"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "class": c["class"],
                    "why": c["why"], "served": did in served})
    cnt = Counter(o["class"] for o in out)
    cnt_s = Counter(o["class"] for o in out if o["served"])
    return {"rows": out, "counts": dict(cnt), "counts_served": dict(cnt_s), "rows_marked": len(out),
            "rows_marked_served": sum(cnt_s.values()), "marked_already": already, "skipped": dict(skipped),
            "active_venue_rows": len(rows)}


def apply(con, p: dict, log: str) -> dict:
    """Mark every planned row (meta HOLD_KEY + id: class, why, when, by), one JSON line each to `log`. The row itself,
    its evidence, its tags and its deal_change history are not touched (a `held` / `restored` deal_change row would
    start or clear the rewrite doubt of doubt.py, and a newer row would end offer_terms.keep_repaired's memory).
    Caller holds the locks; commits."""
    from collections import Counter
    from . import store
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            did, k = o["deal_id"], HOLD_KEY + o["deal_id"]
            from . import holds as _holds
            if _holds.get(con, HOLD_KEY, did) is not None:
                done["marked_since"] += 1
                continue
            v = _mark(con, did, {"class": o["class"], "why": o["why"]}, SOURCE)
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": did, "key": k, "before": None,
                                "after": v, "class": o["class"], "served": o["served"]}) + "\n")
            done[o["class"]] += 1
            done["rows"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Remove every mark of `log` that is still the one --apply wrote (a mark the write point has replaced since is
    left alone and counted). Commits."""
    from collections import Counter
    from . import store
    done = Counter()
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e.get("kind") != "apply":
            continue
        from . import holds as _holds
        now = _holds.get_key(con, e["key"])
        if now is None or now != e["after"]:
            done["changed_since"] += 1
            continue
        _holds.drop_key(con, e["key"])
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("not-deals", help="(2026-12-06, atlas/not_deal.py) store-only: mark stored rows of the non-deal "
                                         "classes (per-user / one-time rewards, party and catering packages, tickets "
                                         "and classes, plain-price holiday menus, gift cards) so they are not served; "
                                         "dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--class", dest="classes", action="append", choices=CLASSES,
                   help="only these classes (repeatable; default all)")
    x.add_argument("--report", default=None, help="write every planned row to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    classes = tuple(a.classes or CLASSES)
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"not-deals-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "classes": list(classes), "switch_on": on()}
    if mode == "dry-run":
        p = plan(con, classes)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res.update({k: v for k, v in p.items() if k != "rows"})
        res["sample"] = [{"deal_id": o["deal_id"], "title": str(o["title"])[:80], "class": o["class"], "why": o["why"]}
                         for o in p["rows"][:15]]
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                p = plan(con, classes)                                       # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "planned_served": p["counts_served"],
                            "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
