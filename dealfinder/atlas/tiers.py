"""Serving tiers for local deals (docs/DECISIONS.md 2026-11-20 "Serve local deals by tier").

About one stored local deal in six misleads; three fixes at extraction failed blind checks. So every venue deal gets
a typed tier, decided by ONE deterministic function from the stored row and the page it cites, and the answer path
serves by it (search.py):

    confirmed  the quote is on the page; the stored days and hours are in the quote and agree with it; one window;
               the page shows at most one phone and one ZIP; no date or one-off event words; offer wording; not a
               multi-branch business; no review text, ordinal weekday ("2nd Saturday") or kids-menu line; (rule v4)
               the site states this venue's street or phone (site_identity "matches"; on a site of several places,
               the cited page or the quote's block names this branch); (rule v8) every served price is printed by
               the quote on the page. May lead, may be said to be on at the asked time, always "per the venue's site, checked <date>".
    stated     everything else on a page we read (and OpenStreetMap's `happy_hours`): never leads over a confirmed
               local row or a chain offer, never "on now", worded as a lead: "times not confirmed".
    unserved   the quote is not on the page; the page is another branch's (2+ phones or ZIPs, the venue's own
               street and phone on neither); not an offer (a bare menu line, a menu or service-hours line with no
               offer words, a kids-menu line served as an adult deal); a passed date, or date / event words with no
               end date; (rule v4) a site that contradicts the venue (another area's, or another stored venue's
               single-place site); (rule v8) a page naming its branches without this venue's (branch_listing).
               Never returned.

Every caller judges a row on its CITED page (cited() over the stored evidence): ingest, the refresh and `jobs tiers`
(f66, 2026-11-24: ingest used to judge one page's quote on another page's text).

    judge(row, venue, text, ctx) -> (tier, reasons, features)     pure, no I/O
    write(con, deal_id, ...)                                       table deal_tier (store.py)
    tier_deal(con, deal_id, text, checked_at)                      ingest and revalidate call this
    backfill(con, pages=None, dry_run=False, report=None)          `jobs tiers` (idempotent)
    load(con, deal_ids) -> {deal_id: {...}}                        search's read path

Days and hours are read with rank.text_schedule, the shared parser (windows.text_windows builds on it); dates with
discover's patterns; the street with venues.street_on_page; multi-site businesses with layers.far_twin."""
from __future__ import annotations

import functools
import json
import os
from ..switches import switch as _switch
import re
import threading
import time

from . import store

TIERS = ("confirmed", "stated", "unserved")
RULE_V = 12                                    # bump when judge() changes: backfill re-judges older rows
# (rule v12, 2026-12-15) the schedule checks read a letter-spaced quote with its words joined (unspaced); it only takes
# schedule reasons away from rows whose quote is letter-spaced, so RULE_V_ACCEPT stays 8
# (rule v9, m67, 2026-11-24) v9 only ADDS an unserve to v8 (service_hours: the row's only window is its menu's service
# period), so a v8 tier is still a valid v9 tier (at worst one not yet taken out): RULE_V_ACCEPT stays 8
# (rule v8, f66, 2026-11-24) stricter than v7: a served price not printed by the quote keeps a row out of confirmed, and
# a page that names its branches without this venue's is not served (branch_not_listed). A v7 tier may now be wrong
# (confirmed with a price off the page), so RULE_V_ACCEPT moves to 8: only a re-judged tier has its read date carried
# (panel 57: v6's two one-row layout rules became owner decisions, overrides.py. RULE_V was NOT bumped for it.)
# (rule v7, 2026-11-24, located spans promote) v7 only ADDS a promotion to v6, so a v6 tier is still a valid v7 tier
# (at worst one not yet promoted): the morning refresh moves page_checked on rows of RULE_V_ACCEPT or later
# (refresh._present), and a row a --no-fetch `jobs tiers` cannot re-read does not decay to "stale" for the bump
RULE_V_ACCEPT = 8
# (rule v10, 2026-11-25) v10 only ADDS unserves to v9 (offer_checks: window_conflict, not_here, venue_closed,
# other_city), so RULE_V_ACCEPT stays 8
# (rule v11, 2026-12-06) v11 moves rows between unserved and stated on a brand's own site (sibling_site); a v8-v10 tier
# of any other row is unchanged, so RULE_V_ACCEPT stays 8
OSM_FOUND_BY = "osm:happy_hours"      # (the OSM happy-hours lead feature was removed 2026-11-23: rows left from it are
#                                       never tiered or served; `jobs housekeep` expires them)

# offer wording: what makes a priced line a deal rather than a menu line (weekday names alone do not: "monday -
# friday | 12 pm - 3 pm lunch menu" is a menu; "tuesdays", "every monday" and "taco tuesday" do)
_OFFER = re.compile(
    r"happy\s?hours?|\bspecials?\b|\bdeals?\b|\bdiscount|\d\s?%\s?off|[$£€]\s?\d+(?:\.\d\d)?\s+off\b|\boff\b|"
    r"half[- ]?(?:price|off|priced)|1/2 (?:off|price)|\bbogo\b|buy (?:one|1|2|two)\b|\b2 ?for ?1\b|two for one|\bfree\b|"
    r"bottomless|early bird|\bindustry\b|prix[- ]?fixe|pre[- ]?fixe|\bcourses?\b|\bset (?:menu|lunch|dinner)\b|"
    r"per person|\bfor [$£€]\s?\d|[$£€]\s?\d+(?:\.\d\d)? (?:each|all|any)\b|\bselect\b|\bnights?\b|\bsav(?:e|ings?)\b|"
    r"\bcombos?\b|\breduced\b|\bbucks?\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|mimosas?|bloody mar|bellinis?|"
    r"micheladas?|\bunlimited\b|all you can|\$\d+(?:\.\d\d)? (?:drinks|apps|appetizers|bites|plates)\b|"
    r"\bevery (?:mon|tue|wed|thu|fri|sat|sun)|\b(?:taco|wing|burger|pizza|oyster|pasta|steak|sushi)\s+(?:mon|tue|wed|thu|fri|sat|sun)",
    re.I)
# a menu or service-hours line: "lunch menu", "bagels available mon-fri 6:30-10am", "breakfast saturday & sunday"
_SERVICE = re.compile(r"\bmenu\b|\bavailable\b|\bserved\b|\bservice\b|\bhours\s*:|\bopen(?:s|ing)?\b|\bkitchen\b|"
                      r"\bbreakfast\b|\blunch\b|\bbrunch\b|\bdinner\b", re.I)
# the line names an ordinary menu section: "lunch menu", "kids menu" (not an offer unless it says one)
_MENU_SECTION = re.compile(r"\b(?:breakfast|lunch|brunch|dinner|kids?'?s?|children'?s?|bar|dessert|drinks?|food|late[- ]night)"
                           r"\s+menu\b", re.I)
_PRICE = re.compile(r"[$£€]\s?\d|\d\s?%")
# ordinal weekdays: a monthly event, never "every Saturday"
_ORDINAL = re.compile(r"\b(?:1st|2nd|3rd|4th|5th|first|second|third|fourth|fifth|last|every other|alternate)\s+"
                      r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b|\bmonthly\b|\bonce a month\b|\bof (?:each|every|the) month\b",
                      re.I)
# text inside a review / testimonial widget: the venue's page quoting a customer
_REVIEW = re.compile(r"\breview(?:ed)? by\b|\byelp\b|tripadvisor|testimonial|★|☆|\bgoogle reviews?\b|"
                     r"\bverified (?:diner|guest|buyer)\b|\breviews?\s*[:(]", re.I)
_CLOCK = re.compile(r"(?<![\d$£€.:/])\d{1,2}(?::\d{2})?\s?(?:a\.?m\.?|p\.?m\.?)(?![a-z])|\bnoon\b|\bmidnight\b", re.I)
_CLOSE = re.compile(r"\b(?:close|closing|doors|last call)\b", re.I)
_GROUP_LOC = re.compile(r"\b(?:any|all|each|both|participating|select)\s+(?:of\s+(?:our|the)\s+)?(?:locations|restaurants|stores|"
                        r"bars|venues|outposts)\b", re.I)
_SEASON = re.compile(r"\bseasonal\b|\bthis (?:fall|autumn|winter|spring|summer|season)\b|\bwill end\b|"
                     r"\b(?:fall|autumn|winter|spring|summer|holiday)\s+(?:\w+\s+)?(?:specials?|deals?|promotions?)\b|"
                     r"\b(?:through|thru|until|till|til|ends?\s+(?:at|on|after))\s+(?:thanksgiving|christmas|new year'?s?|"
                     r"labor day|memorial day|easter|the holidays)\b|\blimited[- ]time\b|\bfor a limited\b", re.I)
_KIDS = re.compile(r"\bkids?'?s?\b|\bchildren'?s?\b|\bchild\b|\b1[0-2] (?:and|&) under\b|\blittle ones\b|\bkeiki\b", re.I)
_PHONE = re.compile(r"\(?\b([2-9]\d{2})\)?[\s.-]{0,2}(\d{3})[\s.-](\d{4})\b")
_SENTENCES = re.compile(r"[.;!]\s")
_YEAR = re.compile(r"\b20\d\d\b")
_SLASH_DATE = re.compile(r"(?<![\d/$])\d{1,2}/\d{1,2}(?![\d/])")
_KIND_WORD = {"bar": "bar", "nightclub": "club", "restaurant": "restaurant", "cafe": "cafe", "fast_food": "restaurant"}

# ---- the schedule re-check on the page (2026-11-21, rule v3; DECISIONS.md "Schedule re-check on the cited page")
# A stored row whose days or hours did not pass the in-quote checks is checked again: the line itself with a
# list-aware day reader, and the heading that governs the quote on the saved page ("happy hour | monday - friday from
# 3 - 5pm. ... $8 margaritas"). The stored values are only compared, never rewritten. ONLY the line's own schedule
# would promote (a heading that agrees promoted 8 misleading rows in 60 on the first blind check); a heading that states
# another schedule flags the row (`schedule_conflict`) for the refresh to re-read. Page texts are flat (verify.page_text: one line, no tags), so "near" is defined on the
# words: the heading is the CLOSEST day expression and the CLOSEST time span before the quote (a time printed right
# after the line also counts when the line names its own days), each within SCHED_BEFORE characters, the two at most
# SCHED_GAP characters apart with no price between them, not a date ("friday november 20th"), not opening hours.
SCHED_BEFORE = 300                           # characters before the quote searched for its heading
SCHED_AFTER = 40                             # a time right after the line: "$6 cocktails 03:00 pm - 06:00 pm"
SCHED_GAP = 40                               # a heading's days and time: one statement
_DAY_WORDS = (r"weekdays?|weekends?|midweek|daily|every ?day|nightly|every night|seven days|7 days|all week")
_DAY_TOK = r"(?<![a-z])(?:mon|tues?|wed(?:nes)?|thur?s?|thrs|fri|sat(?:ur)?|sun)(?:days?|s)?(?![a-z])"
_DAY_ONE = re.compile(rf"(?:{_DAY_TOK})|\b(?:{_DAY_WORDS})\b", re.I)
_DAY_RUN = re.compile(rf"(?:{_DAY_TOK}|\b(?:{_DAY_WORDS})\b)(?:\.?\s{{0,2}}(?:-|to|through|thru|&|and|,|/|\+)\s{{0,2}}"
                      rf"(?:{_DAY_TOK}|\b(?:{_DAY_WORDS})\b))*", re.I)
_DATED_AFTER = re.compile(r"\.?\s*,?\s*(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*\d|"
                          r"\d{1,2}(?:st|nd|rd|th)\b|\d{1,2}/\d{1,2})", re.I)
_RANGE_SEP = re.compile(r"^\.?\s{0,2}(?:-|to|through|thru)\s{0,2}$", re.I)
# opening, kitchen or service hours: a schedule beside these words is the place's, not the offer's
_HOURS_WORDS = re.compile(r"(?<!happy )\bhours\b(?!\s*(?:menu|specials?|deals?))|\bopen(?:s|ing)?\b(?!\s+menu)|\bkitchen\b|"
                          r"\bclosed\b|\bbusiness\b|\bdining room\b|\bdelivery\b|\bpick ?up\b|\btake ?out\b", re.I)
# an exception that names a day ("except sunday", "closed mondays"); "except holidays" is not one
_DAY_EXCEPT = re.compile(rf"\b(?:except|excluding|excl\.?|not|closed|other than|no)\s+(?:on\s+)?(?:{_DAY_TOK}|\b(?:{_DAY_WORDS})\b)",
                         re.I)
_W3 = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "thr": 3, "fri": 4, "sat": 5, "sun": 6}


def _run_days(run: str) -> set[int] | None:
    """The weekdays a day expression names ("mon-fri", "sun, mon, tues", "wed & thurs", "daily"); None when it is
    a lone short word that may be English ("sun", "sat", "wed", "mon")."""
    toks = list(_DAY_ONE.finditer(run))
    if len(toks) == 1 and len(toks[0].group(0)) <= 3 and toks[0].group(0).lower() in ("sun", "sat", "wed", "mon"):
        return None
    days: set[int] = set()
    prev = None
    for m in toks:
        w = m.group(0).lower()
        if not re.match(r"(?:mon|tue|wed|thu|thr|fri|sat|sun)", w):
            days |= {5, 6} if w.startswith("weekend") else {0, 1, 2, 3, 4} if w.startswith(("weekday", "midweek")) \
                else set(range(7))
            prev = None
            continue
        i = _W3[w[:3]]
        if prev is not None and _RANGE_SEP.match(run[prev[1]:m.start()]):
            j = prev[0]
            days |= set(range(j, i + 1)) if j <= i else set(range(j, 7)) | set(range(0, i + 1))
        days.add(i)
        prev = (i, m.end())
    return days


def _day_runs(text: str) -> list[tuple[int, int, set[int] | None, bool]]:
    """(start, end, days, dated) for each day expression in folded text; dated: a date follows ("friday nov 20")."""
    out = []
    for m in _DAY_RUN.finditer(text):
        out.append((m.start(), m.end(), _run_days(m.group(0)), bool(_DATED_AFTER.match(text[m.end():m.end() + 14]))))
    return out


def _spans(text: str) -> list[tuple[int, int, int, int | None]]:
    """(start, end, from, to) for each clock range in folded text ("3 - 5pm", "03:00 pm - 06:00 pm", "9pm-close"),
    read by the shared parser."""
    from . import rank
    out = []
    for rx in (rank._TS_RANGE, rank._TS_OPEN):
        for m in rx.finditer(text):
            sp = rank.text_schedule(m.group(0))[1]
            if sp:
                out.append((m.start(), m.end(), sp[0][0], sp[0][1]))
    return sorted(out)


def page_schedule(t: str, qs: int, qe: int, q: str, want: set[int] | None, st: int | None, en: int | None) -> tuple[str | None, dict]:
    """('agree' | 'conflict' | None, detail): do the stored days (`want`, None = days unstated) and start (/end) time
    match the schedule that governs the quote at t[qs:qe]? Each of days and hours comes from the quote itself when it
    names them, else from the heading before it (module notes above). 'conflict' when the line itself, or the heading
    found by the same rule for a line that names no schedule, states other days or another start: the refresh reads
    the page again. None when there is no single governing schedule to check against: no stored start, several
    times in the line or in the heading's list ("mon-thu 11-2:30 | fri-sat 11-3:30"), a lone day word, a date,
    opening hours, an exception for a day, nothing near."""
    from . import rank
    if st is None or want is None or not t:
        return None, {}
    qruns = _day_runs(q)
    qspans = _spans(q)
    if len(qspans) > 1 or any(r[3] for r in qruns) or (qspans and rank._TS_ALLDAY.search(q)):
        return None, {"why": "line_states_several"}
    if _DAY_EXCEPT.search(q):
        return None, {"why": "except_a_day"}
    before = t[max(0, qs - SCHED_BEFORE):qs]
    off = max(0, qs - SCHED_BEFORE)
    det: dict = {}
    parts = []                                  # page positions of the heading's pieces
    qd: set[int] | None = None
    if qruns:
        if any(r[2] is None for r in qruns):
            return None, {"why": "lone_day_word"}
        qd = set().union(*[r[2] for r in qruns])
        days_ok, det["days_from"] = qd == want, "quote"
    else:
        runs = [r for r in _day_runs(before) if r[2] is not None or r[3]]
        if not runs:
            return None, {"why": "no_days_near"}
        d = runs[-1]
        if d[3]:
            return None, {"why": "dated"}
        days_ok, det["days_from"], det["page_days"] = d[2] == want, "page", sorted(d[2])
        parts.append((off + d[0], off + d[1]))
    if qspans:
        a, b = qspans[0][2], qspans[0][3]
        det["hours_from"] = "quote"
    else:
        cand = [(qs - (off + s[1]), off + s[0], off + s[1], s[2], s[3]) for s in _spans(before)]
        if qd is not None:                      # "... $6 cocktails (bar only) 03:00 pm - 06:00 pm"
            after = t[qe:qe + SCHED_AFTER]
            cand += [(s[0], qe + s[0], qe + s[1], s[2], s[3]) for s in _spans(after)
                     if re.fullmatch(r"[\s,;:.()|/-]{0,4}", after[:s[0]])]
        if not cand:
            return None, {"why": "no_time_near"}
        _dist, ps, pe, a, b = min(cand)
        det["hours_from"] = "page"
        parts.append((ps, pe))
        if qd is not None:
            # the time's own days, when the heading names them, must cover the line's ("monday through friday from
            # 3pm to 6pm! ... wednesday: $1 wings"), else the time is another day's
            near = t[max(0, ps - SCHED_GAP):min(pe + SCHED_GAP, qs)] if pe <= qs else t[max(qe, ps - SCHED_GAP):pe + SCHED_GAP]
            own = [r for r in _day_runs(near) if r[2] and not r[3]]
            if own and not any(qd <= r[2] for r in own):
                return None, {**det, "why": "time_is_another_days"}
    hours_ok = a == st and (b is None or en is None or b % 1440 == en % 1440)
    if len(parts) == 2:                         # the heading's days and time are one statement
        (s1, e1), (s2, e2) = sorted(parts)
        if s2 - e1 > SCHED_GAP or _PRICE.search(t[e1:s2]):
            return None, {**det, "why": "days_and_time_apart"}
    if parts:
        lo, hi = min(p[0] for p in parts), max(p[1] for p in parts)
        around = t[max(0, lo - 30):hi + 25]
        if _HOURS_WORDS.search(around) or rank._TS_NOT.search(around):
            return None, {**det, "why": "opening_hours_or_except"}
        # another clock window right beside the heading: one line of a list of windows, not THE schedule
        if _spans(t[max(0, lo - 60):lo]) or _spans(t[hi:hi + 40] if hi > qs else t[hi:min(hi + 40, qs)]):
            return None, {**det, "why": "heading_lists_several"}
        det["heading"] = t[lo:hi][:120]
    if days_ok and hours_ok:
        # (tightening after the blind 60 of the first version: 8 of 60 misleading, 5 of 28 where both days and
        # hours came from a heading, and headings carried a lunch menu's hours onto a happy hour.) Only a schedule
        # the quoted line states itself promotes; a heading that agrees is recorded, never trusted
        if det["days_from"] == det["hours_from"] == "quote":
            # a dated calendar around the line ("monday november 23rd ... $5 shots ... 11:00 am - 02:00 am"): the
            # line is one date's listing, not a weekly offer
            if any(r[3] for r in _day_runs(before[-SCHED_BEFORE:]) + _day_runs(t[qe:qe + 80])):
                return None, {**det, "why": "dated_listing"}
            return "agree", det
        return None, {**det, "why": "heading_agrees_not_trusted"}
    if det["days_from"] == det["hours_from"] and not rank._TS_ALLDAY.search(q):
        return "conflict", {**det, "page_start": rank._hhmm(a)}
    return None, {**det, "why": "differs_mixed"}


def _quote_span(t: str, q: str) -> tuple[int, int] | None:
    """Where the whole quote sits on the folded page (its words in order), else where discover finds its first
    word run, stretched by the quote's length."""
    from . import discover
    words = re.findall(r"[a-z0-9$%]+", q)
    if words and sum(len(w) for w in words) >= 10:
        m = re.search(r"\W{0,6}".join(re.escape(w) for w in words), t)
        if m:
            return m.start(), m.end()
    pos = discover._quote_pos(t, q)
    return (pos[0], min(len(t), pos[0] + len(q))) if pos else None


# ---- (rule v7, located spans promote, ATLAS_TIER_V2_PROMOTE: shipped off after the review of #63, 1/18 misleading on
# fresh rows and 18/61 on adversarial ones; removed 2026-12-08 with evidence_backfill.py, tag parked/tier-v7)
def service_hours_on() -> bool:
    """(rule v9) the shared service-hours check is on (discover.service_hours_on: ATLAS_SERVICE_HOURS unset or not 0)."""
    from . import discover
    return discover.service_hours_on()


# ---- venue identity (2026-11-21, rule v4; DECISIONS.md "Venue identity before confirmed")
# Wrong-branch and wrong-business pages were the largest single cause of misleading rows in the blind checks: in 5 of
# 7 known cases the website on file for the venue was itself the other business's site (Gilda's on the Wharf, Santa
# Cruz, on a Queens Gilda's), so "its own single-location site" proves nothing. A row is confirmed only when the site
# says it is THIS venue: its street address or phone on the cited page or on another saved page of the same site
# (home, contact, locations, any footer). Computed once per (venue, site) from saved page texts only (never fetched
# here), stored in venue_site_identity:
#     matches         the venue's street (number + street, unit ignored) or phone is stated on the site, one location
#     multi_location  the site lists several addresses or ZIPs, or other venues in the store share it: confirmed
#                     only when the cited page (one address) or the block around the quote names this branch
#     contradicts     not this venue's street or phone, and the site states only another area's ZIPs (another
#                     sectional centre than every ZIP within 3 km) or another stored venue's street / phone (a
#                     venue->website join fault): every row unserved, the link flagged site_elsewhere
#     unknown         nothing either way (or no saved page of the site states anything): stated
LD_MARK = " schema.org: "               # a saved page text may carry its JSON-LD address / telephone after this
IDENTITIES = ("matches", "multi_location", "contradicts", "unknown")
SITE_PAGES_MAX = 40                           # saved pages of one site read for its identity
NEAR_NAME_M = 1000                            # a neighbourhood name within this reach names the branch
PLACED_M = 150                                # the site's one address placed this near the venue's map point is its own
# (rule v5, review of #51) "another area" contradicts only when at least this many ZIPs are known within 3 km. The
# area list is usually 1-2 ZIPs, and a brand's site printing its other branches' ZIPs (Outback, STK, Hennessey's) or a
# neighbouring borough's (Canton Harbor, LIC 11101 against 10016/11222) then "contradicted" good rows: in the review's
# blind 30 of newly unserved rows, all 9 other_area rows had <= 2 area ZIPs; 6 were good, 1 wrong-branch
AREA_ZIPS_MIN = 3
_ID_PATH = re.compile(r"contact|locations?|find-?us|visit|directions|about|hours|info", re.I)
_STREET_TYPE = (r"st|street|ave|avenue|av|blvd|boulevard|rd|road|dr|drive|way|pl|place|ln|lane|ct|court|pkwy|parkway|"
                r"hwy|highway|sq|square|ter|terrace|cir|circle|plaza|broadway")
# a street address printed on a page: house number, optional direction, up to three name words, a street type
_ADDR_ON_PAGE = re.compile(rf"(?<![\d$.#/:-])\b(\d{{1,5}})(?:-\d{{1,4}})?\s+((?:(?:[nsew]|north|south|east|west)\.?\s+)?"
                           rf"(?:[a-z0-9']+\.?\s+){{0,3}}?)({_STREET_TYPE})\b\.?")
_US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC "
                 "ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR".split())
_ST_ALT = "|".join(sorted(x.lower() for x in _US_STATES))
# what follows a street address printed as an address: ", city, st", "city, st 12345", "st 12345", or a phone
_LOCATED = re.compile(rf"^[^$]{{0,60}}?(?:,\s*[a-z .'-]{{2,30}},?\s*(?:{_ST_ALT})\b|\b(?:{_ST_ALT})\.?,?\s+\d{{5}}\b|"
                      r"\(?\b[2-9]\d{2}\)?[\s.-]{0,2}\d{3}[\s.-]?\d{4}\b)")


@functools.lru_cache(maxsize=1 << 19)      # (2026-12-21) pure; site_index asks it for every website on file
def site_key(url: str | None) -> str:
    """The site a page belongs to: its registrable domain, or host + first path part on a shared host (a Square or
    Wix site, popmenu.com/<venue>)."""
    from urllib.parse import urlparse
    from . import verify
    u = urlparse(url if re.match(r"^https?://", str(url or ""), re.I) else f"https://{url or ''}")
    h = (u.hostname or "").lower().removeprefix("www.")
    if not h:
        return ""
    if verify._in(h, verify.SHARED_HOSTS):
        seg = next((s for s in u.path.lower().split("/") if s), "")
        return f"{h}/{seg}" if seg and h in verify.SHARED_HOSTS else h
    return verify.reg_domain(h)


def page_role(url: str | None) -> str:
    """'home' (the site's root), 'contact' (contact / locations / find us / visit / about / hours), or 'other'."""
    from urllib.parse import urlparse
    p = urlparse(str(url or "")).path.strip("/").lower()
    if p in ("", "index.html", "index.php", "home"):
        return "home"
    return "contact" if _ID_PATH.search("/".join(p.split("/")[-2:])) else "other"


def phones_of(*values) -> list[str]:
    """US phone numbers as 10 digits, from whatever the map and the city layers store ("+1 619-555-0101")."""
    out = []
    for v in values:
        d = re.sub(r"\D", "", str(v or ""))
        d = d[1:] if len(d) == 11 and d.startswith("1") else d
        if len(d) == 10 and d not in out:
            out.append(d)
    return out


def phone_on(t: str, phones: list[str]) -> bool:
    """One of the venue's phones is printed on the page, however it is spaced: "(619) 555-0101", "619.555.0101",
    "+1 619 555 0101", "6195550101"."""
    return any(re.search(rf"(?<![\d$])(?:\+?1[\s.-]{{0,2}})?\(?{p[:3]}\)?[\s.-]{{0,2}}{p[3:6]}[\s.-]{{0,2}}{p[6:]}(?!\d)", t)
               for p in phones)


def street_on(t: str, addr: str | None) -> bool:
    """The venue's street address (venues.street_on_page: number + street, unit and suite ignored), also when the map
    spells a numbered street or highway the page does not ("221 highway 101" / "221 hwy 101", "33 West 17th Street" /
    "33 w. 17th st.")."""
    from . import venues
    if not addr or not t:
        return False
    if venues.street_on_page(addr, t):
        return True
    # (a page prints "w." and "st."; a highway's name is its number, which street_on_page will not take alone)
    t2 = re.sub(r"\b([nsew]|st|ave|blvd|rd|dr|pl|ct|ln|hwy|pkwy)\.", r"\1", t)
    if t2 != t and venues.street_on_page(addr, t2):
        return True
    k = venues._addr_key(addr)
    m = re.match(r"(?:(?:state|us|ca|sr|route|rte|hwy|highway|county road|cr)\s+)+(\d+[a-z]?)\b", k[1]) if k else None
    if m:
        return bool(re.search(rf"(?<![\d$.]){re.escape(k[0])}\s+(?:[nsew]\.?\s+)?(?:(?:state|us|ca|sr|rd|road|route|rte|hwy|highway|"
                              rf"pacific coast)\.?\s+)+(?:highway\s+|hwy\.?\s+|route\s+)?{m.group(1)}\b", t2))
    return False


def street_words(addr_words: str) -> str:
    """A street as page_addrs and known_streets compare it: abbreviations, no directions, no ordinal suffix."""
    from . import venues
    ws = [venues._STREET_ABBR.get(w.strip(".'"), w.strip(".'")) for w in addr_words.split()]
    return " ".join(re.sub(r"(?<=\d)(?:st|nd|rd|th)$", "", w) for w in ws if w not in venues._DIRS)


_STREETS: dict[str, tuple[float, set[str]]] = {}
STREETS_TTL_S = 3600.0                        # (review of #51) the long-running server re-reads venues added since


def known_streets(con) -> set[str]:
    """Every street a stored venue's address names (street_words), per database, rebuilt after STREETS_TTL_S: a
    page's "address" on a street no venue in the store stands on ("16 negroni st", "21 wings your way") is a menu
    line, not a place."""
    from . import venues
    k = str(store.DB)
    got = _STREETS.get(k)
    if got is None or time.monotonic() - got[0] > STREETS_TTL_S:
        out = set()
        for (a,) in con.execute("SELECT addr FROM venues WHERE addr IS NOT NULL AND addr != ''"):
            ak = venues._addr_key(a)
            if ak:
                out.add(street_words(ak[1]))
        _STREETS[k] = got = (time.monotonic(), out)
    return got[1]


def page_addrs(t: str, located: bool = True, streets: set[str] | None = None) -> dict[tuple[str, str], str]:
    """The distinct street addresses a page prints, {(number, street words): as printed}: directions and spelling
    folded, so "123 n main st" and "123 main street" are one address, and one per house number ("1061 w madison st"
    / "1061 madison ave"). located: only an address printed as one, with a state and ZIP, a city and state, or a
    phone right after it ("81 pearl st new york, ny 10004"); streets (known_streets): only a street some stored venue
    stands on. A menu line ("6 phony negroni st germain", "2 eggs your way") is neither."""
    from . import venues
    out: dict[tuple[str, str], str] = {}
    nums: set[str] = set()
    for m in _ADDR_ON_PAGE.finditer(t or ""):
        if len(m.group(1)) == 5 and re.search(r"\b[a-z]{2}\s$", t[max(0, m.start() - 3):m.start()]):
            continue                                    # a ZIP followed by the next line ("ny 11237 l jefferson st")
        name = [w for w in m.group(2).split() if w.strip(".") not in venues._DIRS and
                w.strip(".") not in ("north", "south", "east", "west")]
        if not name and m.group(3) != "broadway":
            continue                                    # "36 ave", "500 sq": no street name
        if name and re.fullmatch(r"\d{3,}", name[0]):
            continue                                    # "88, 573 columbus ave": a unit number before the address
        if located and not _LOCATED.match(t[m.end():m.end() + 70]):
            continue
        words = street_words(f"{m.group(2)} {m.group(3)}")
        if not words or (streets is not None and words not in streets) or m.group(1) in nums:
            continue
        nums.add(m.group(1))
        out[(m.group(1), words)] = m.group(0).strip()
    return out


# ---- (rule v8, f66, 2026-11-24) a page that names its branches, without this venue's
# The op61 blind 60 of onboarded rows had 3 rows on a multi-location site's page for another branch (Pink Taco: the
# /locations/washington-dc page renders "choose location ... boston"; Mia Bella: "locations & menus vintage park
# greenway plaza", the venue on Main St; Proper 21: the fstreet.proper21.com page, the venue on K St), and 13
# McCormick & Schmick's / Morton's rows on a chain page whose location list names "houston, tx (uptown park)" and
# "rosemont, il" but neither Washington nor Chicago. Such pages name their branches by place, rarely by street. On a
# business with several places (its site identity multi_location, or a multi-branch venue: tiers.multi_branch) the rule
# reads three kinds of branch label: a "<known place>, <ST>" label (a state code that is not also an English word:
# "order on mobile, or" is not Mobile, Oregon), two or more known places in one "locations" menu, and another stored
# branch's street in the page's host or path. When the page names branches this way and none of them is where the
# venue is (its own place names: its city and the neighbourhoods within ~2.5 km, layers.place_terms; when the page
# names neighbourhoods, its big city alone does not count), and the page does not print the venue's street or phone,
# the row is not served as this venue's offer. A first, wider version (one known name in a "locations" menu, any state
# code, any business) fired on "mobile", "mexico", "washington" in nav text: 215 of the first 6,000 rows re-tiered.
_LOC_WORD = re.compile(r"\b(?:locations?|choose (?:a |your )?location|select (?:a |your )?location|"
                       r"find (?:a |your )?location|our restaurants)\b")
LOC_SEGMENT = 160                          # characters after a "locations" word read as the location menu
LOC_LIST = 800                             # ... and as a list of "<place>, <st>" branch labels (McCormick's runs ~600)
_ST_WORDS = {"or", "in", "me", "ok", "oh", "hi", "de", "la", "co", "id", "al", "ar", "ma", "pa", "ne", "wa"}
_ST_LABEL = "|".join(sorted(x.lower() for x in _US_STATES if x.lower() not in _ST_WORDS))
_ST_AFTER = re.compile(rf",\s*(?:{_ST_LABEL})\b(?![-'])")          # ", tx" (the place before it read by _PLACE_BEFORE)
_PLACE_BEFORE = re.compile(r"([a-z][a-z.'-]*(?:\s[a-z][a-z.'-]*){0,3})$")
AREA_PLACES_M = 40_000                     # neighbourhood names this far from the venue can name another branch
_CITIES: dict[str, tuple[float, set[str], set[str]]] = {}


def known_cities(con) -> tuple[set[str], set[str]]:
    """(cities, metros): place names a page can name a branch by, lower-case. metros: the bundled benchmark cities
    (onboard's Census bundle); cities: those and every city a stored venue's address ends with (2+ venues). Per
    database, rebuilt after STREETS_TTL_S."""
    from . import layers
    k = str(store.DB)
    got = _CITIES.get(k)
    if got is None or time.monotonic() - got[0] > STREETS_TTL_S:
        out: dict[str, int] = {}
        metros: set[str] = set()
        try:
            from . import onboard
            for c in onboard._bundled().values():
                for n in (c.get("name"), c.get("census_name")):
                    if n:
                        metros.add(str(n).lower())
        except Exception:  # noqa: BLE001 - no bundle: the store's cities
            pass
        if con is not None:
            for (a,) in con.execute("SELECT addr FROM venues WHERE addr LIKE '%,%'"):
                m = layers._ADDR_TAIL.search(str(a))
                if m:
                    n = m.group(1).strip().lower()
                    out[n] = out.get(n, 0) + 1
        cities = {n for n, c in out.items() if c >= 2 and len(n) >= 4} | metros
        _CITIES[k] = got = (time.monotonic(), cities, metros)
    return got[1], got[2]


def branch_ctx(con, venue: dict, ictx: dict | None = None) -> dict:
    """What branch_listing needs about where the venue is, from the store (offline): {own: its own place names, area:
    place names within AREA_PLACES_M, cities / metros: known_cities, others: other stored venues sharing the site}.
    ictx: the venue's identity_ctx (its place names and the site's other branches), read again when None."""
    from . import layers, venues
    ictx = ictx or {}
    cities, metros = known_cities(con)
    out: dict = {"own": set(), "area": set(), "cities": cities, "metros": metros,
                 "others": list(ictx.get("others") or ())}
    m = layers._ADDR_TAIL.search(str(venue.get("addr") or ""))
    if m:
        out["own"].add(m.group(1).strip().lower())
    try:
        lat, lon = float(venue["lat"]), float(venue["lon"])
    except (KeyError, TypeError, ValueError):
        return out
    try:
        names = ictx["names"] if "names" in ictx else layers.place_terms(lat, lon, venue.get("addr")).get("names")
        out["own"] |= {n for n in names or () if n}
        out["area"] = {p["name"].lower() for p in venues.places_near(lat, lon, AREA_PLACES_M)
                       if len(p["name"]) >= 4 and p["name"].lower() not in layers._PLACE_GENERIC}
    except Exception:  # noqa: BLE001 - an older map layer: what we have
        pass
    if "washington" in out["own"]:
        out["own"] |= {"washington dc"}
    return out


_BCTX: dict[tuple, tuple[float, dict]] = {}
BCTX_MAX = 4000


def _branch_ctx_memo(con, venue: dict, site: str) -> dict:
    """branch_ctx with the site's other branches (identity_ctx), kept per (database, venue, site) for STREETS_TTL_S:
    one ingest stores many rows of one venue, and each would read the map's places again."""
    k = (str(store.DB), venue.get("venue_id"), site, venue.get("addr"))
    got = _BCTX.get(k)
    if got is None or time.monotonic() - got[0] > STREETS_TTL_S:
        if len(_BCTX) > BCTX_MAX:
            _BCTX.clear()
        _BCTX[k] = got = (time.monotonic(), branch_ctx(con, venue, identity_ctx(
            con, venue, site, site_index_cached(con))))
    return got[1]


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def branch_listing(t: str, url: str | None, venue: dict, bctx: dict | None) -> dict:
    """(rule v8, pure) The branches the page names, and whether this venue's is among them: {labels, own, fires}.
    t: the cited page's visible text (folded, lower-case). fires: the page names a branch and none of them is where the
    venue is. The caller applies it only to a business with several places whose page does not print the venue's
    street or phone."""
    if not t or not bctx:
        return {"labels": [], "own": False, "fires": False}
    own_names = {n.lower() for n in bctx.get("own") or ()}
    cities = set(bctx.get("cities") or ())
    known = cities | set(bctx.get("area") or ()) | own_names
    t = re.sub(r"\bd\.c\.", "dc", t)
    labels: set[str] = set()
    st_labels: set[str] = set()
    zipped: set[str] = set()
    # "<place>, <st>" labels count inside a locations list (LOC_LIST characters after a "locations" word) or as an
    # address (with its ZIP): a beer list's "hazy ipa / richmond, va / 6.8%" names a brewery's town, not a branch
    loc_spans = [(m.end(), m.end() + LOC_LIST) for m in _LOC_WORD.finditer(t)]
    for m in _ST_AFTER.finditer(t):                 # "houston, tx (uptown park)", "rosemont, il", "washington, dc"
        in_list = any(a <= m.start() < b for a, b in loc_spans)
        has_zip = bool(re.match(r"\s*\d{5}\b", t[m.end():m.end() + 8]))
        if not in_list and not has_zip:
            continue
        p = _PLACE_BEFORE.search(t[max(0, m.start() - 60):m.start()])
        if not p:
            continue
        ws = p.group(1).split()
        for k in range(min(4, len(ws)), 0, -1):          # the longest known place name ending the phrase
            n = " ".join(ws[-k:])
            if n in known:
                st_labels.add(n)
                if has_zip:
                    zipped.add(n)
                break
    # one "<place>, <st>" alone is a branch only as an address (with its ZIP): "bone in wings buffalo, tx hot" is a sauce
    labels |= st_labels if len(st_labels) >= 2 else zipped
    # (in a "locations" menu, only neighbourhood-level places within AREA_PLACES_M of the venue: "mobile ordering" and
    # "portland" in a nav bar are not branches of a New York bar)
    near = (set(bctx.get("area") or ()) | own_names) - set(bctx.get("metros") or ())
    for m in _LOC_WORD.finditer(t):                  # "locations & menus vintage park greenway plaza private dining"
        seg = t[m.end():m.end() + LOC_SEGMENT]
        got = {n for n in near if len(n) >= 4 and n in seg and re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", seg)}
        got = {n for n in got if not any(n != o and n in o for o in got)}      # "heights" inside "houston heights"
        if len(got) >= 2:
            labels |= got
    # another stored branch's street in the page's host or path ("fstreet.proper21.com" for the F St branch)
    if url:
        from urllib.parse import urlsplit
        from . import venues
        sp = urlsplit(url)
        toks = {_squash(x) for x in re.split(r"[./_-]+", (sp.hostname or "") + "/" + sp.path) if x}
        def street_toks(addr):
            k = venues._addr_key(addr)
            if not k:
                return set()
            w = street_words(k[1])
            return {_squash(w), _squash(re.sub(r"\bst$", "street", w)), _squash(re.sub(r"\bave$", "avenue", w))} - {""}
        mine = street_toks(venue.get("addr"))
        for o in bctx.get("others") or ():
            hit = {x for x in street_toks(o.get("addr")) & toks if len(x) >= 4}
            if hit and not (mine & toks):
                labels.add("street:" + sorted(hit)[0])
    # the page is this venue's when it names one of its own places anywhere ("new york nyc - midtown" on STK's list,
    # beside "east rutherford, nj 07073"). A site that names its branches by neighbourhood names its city too ("mia
    # bella trattoria | italian restaurant in houston, tx ... vintage park greenway plaza"): then the venue's big city
    # alone does not make the page this branch's
    # (review of #66) the venue's own website is one branch's page (".../locations/mulberry-street/") and the cited page
    # sits under another branch's path on the same host (".../locations/battery-park-city/menu/"): Parm's Mulberry St
    # row was served Battery Park City's happy hour. The URL decides; the place names cannot (in Manhattan the next
    # branch is within the venue's own ~2.5 km of place names)
    other_path = None
    if url and venue.get("website"):
        a, b = _branch_slug(venue["website"]), _branch_slug(url)
        if a and b and a[0] == b[0] and a[1] != b[1]:
            other_path = b[1]
            labels.add("path:" + other_path)
    if not labels:
        return {"labels": [], "own": False, "fires": False}
    if other_path:
        every = _every_branch(t)
        return {"labels": sorted(labels)[:12], "own": every, "fires": not every}
    pool = own_names - set(layers_generic())
    if labels - cities:                               # neighbourhood-level labels (or a branch street) on the page
        pool -= set(bctx.get("metros") or ())
    mine = {n for n in pool if len(n) >= 4 and n in t and re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", t)}
    # a locations menu shortens a place's name ("heights" for Houston Heights on Barnaby's list): there, a multi-word own
    # name's last word, or the name without its first word, counts too (only in the menu: "white house" is not "house
    # wine"; this can only keep a row served)
    short = {x for n in pool if len(n.split()) >= 2 for x in (n.split()[-1], " ".join(n.split()[1:])) if len(x) >= 5}
    if short and not mine:
        segs = " | ".join(t[m.end():m.end() + LOC_SEGMENT] for m in _LOC_WORD.finditer(t))
        mine = {x for x in short if x in segs and re.search(rf"(?<![a-z]){re.escape(x)}(?![a-z])", segs)}
    # an offer the page gives at every branch ("10% off all food (all locations)" on City Tacos' page, whose menu says
    # "ob playground" for the venue's Ocean Beach branch) is this branch's too; "participating locations" is not that
    every = _every_branch(t)
    return {"labels": sorted(labels)[:12], "own": bool(mine) or every, "fires": not mine and not every}


_BRANCH_SEG = ("locations", "location", "restaurants", "restaurant", "stores", "store", "branches", "branch")


def _branch_slug(u: str) -> tuple[str, str] | None:
    """(host, branch slug) of a URL under a branch path (".../locations/<slug>/..."), else None."""
    from urllib.parse import urlsplit
    sp = urlsplit(u or "")
    parts = [p for p in sp.path.lower().split("/") if p]
    for i, p in enumerate(parts[:-1]):
        if p in _BRANCH_SEG:
            return (sp.hostname or "").removeprefix("www."), parts[i + 1]
    return None


def _every_branch(t: str) -> bool:
    """The page says an offer is at every branch ("(all locations)"); a link label ("view all of our locations", "see
    all locations", "find all locations") is navigation, not that (review of #66: Maman's happy-hour page, which lists
    its selected stores, carries "view all of our locations" in its menu)."""
    return any(not re.search(r"\b(?:view|see|find|browse|explore|show)\s*$", t[max(0, m.start() - 12):m.start()])
               for m in _ALL_BRANCHES.finditer(t))


_ALL_BRANCHES = re.compile(r"\b(?:all|every|each)\s+(?:of\s+(?:our|the)\s+)?(?:locations?|restaurants|stores|branches|"
                           r"outposts)\b")


def layers_generic() -> set[str]:
    from . import layers
    return set(layers._PLACE_GENERIC) | {"united states", "usa", "unit e"}


def _zips(t: str) -> set[str]:
    """ZIP codes printed after a US state code ("san diego, ca 92104")."""
    from . import layers
    return {z for st, z in layers._STATE_ZIP.findall((t or "").upper()) if st in _US_STATES}


# ---- (2026-12-04, board #102) far_site: the site states it is in another town than the venue
# Jersey City's "Barge Inn" (node/9995781425, no street on the map) has the OSM website bargeinntavern.com, the Barge
# Inn of Newport, OREGON. Its page prints "358 sw bay blvd, newport, or" and "or 97365", and the screen stored and
# served "$9 house cheeseburger" from it as the Jersey City venue's. No rule above caught it: the venue has no street
# or ZIP on file (no area ZIPs, so other_area cannot fire), "newport" is also a Jersey City neighbourhood (other_city
# reads the city name alone), and no home / contact page was saved. far_site reads the places the site states by
# their position: a ZIP printed after a state code (its Census ZCTA point, zcta.py) and the "<city>, <ST>" printed
# right after a street address (that Census place, places.py), both offline. The site contradicts the venue when at
# least one such place is FAR_SITE_KM or more from the venue and none is within NEAR_SITE_KM, no ZIP of the venue's
# area is printed, no phone printed has an area code of the venue's area or its own phone's, the site states neither
# the venue's street nor its phone, and no other stored venue shares the site (a chain's site: the branch rules).
# Switch: ATLAS_FAR_SITE=0 turns it off at the next judgment (classify).
FAR_SITE_KM = 150.0
NEAR_SITE_KM = 80.0
_PHONE_CODE = re.compile(r"\(?\b([2-9]\d{2})\)?[\s.-]{0,2}\d{3}[\s.-]\d{4}\b")     # (layers.elsewhere's pattern)
_TOLL_FREE = re.compile(r"8(?:00|33|44|55|66|77|88)$")


def non_venue_on() -> bool:
    """(2026-12-06) ATLAS_NON_VENUE=0 serves an organisation's rows again at once (load() reads the tier without it)."""
    return _switch("ATLAS_NON_VENUE")


def far_site_on() -> bool:
    return _switch("ATLAS_FAR_SITE")


# ---- (rule v11, 2026-12-06, board #226) a brand's own site names a sibling branch: not another business's site
# `other_venue` (rule v4) meant "the venue's website is another business's": another stored venue's street or phone on
# a site that prints one place. On 2026-12-06, 373 of its 406 active rows (128 venues) were on a site whose "other
# venue" is a branch of the SAME business (Dirty Birds' specials page carries the Pacific Beach phone; the Ocean Beach
# and Liberty Station records were unserved for it): the brand's own site, which the readers' branch rule
# (QUESTIONS_listed_on.md v1.1, removed 2026-12-08 with tag parked/stated-listed) reads page by page. Now such a site is `multi_location` / `sibling_site`,
# and the CITED PAGE decides (sibling_page): a page that carries a sibling's street or phone, prints one address that
# is not the venue's, or sits under another place's path is that branch's page (reason `sibling_branch_page`,
# unserved, as before); a page tied to no one location speaks for the brand and is served as stated at each branch
# when the row's own quoted line states its days and hours (decide: `sibling_site_terms` otherwise; rule v8's
# branch_not_listed still reads its location lists). Switch: ATLAS_BRAND_SITE=0 (classify, and load()
# serves the rows it released as unserved again at once).
SIBLING_TERMS = {"days_not_in_quote", "hours_not_in_quote", "several_windows", "schedule_conflict"}


def brand_site_on() -> bool:
    return _switch("ATLAS_BRAND_SITE")


def same_brand(a: dict | None, b: dict | None) -> bool:
    """Two venue records of one business: the same brand key, or names that agree (venues.same_business). Pure."""
    from . import venues
    a, b = a or {}, b or {}
    if a.get("brand_key") and a.get("brand_key") == b.get("brand_key"):
        return True
    return venues.same_business(a.get("name"), b.get("name"))


_URL_WORDS = re.compile(r"[a-z]+")


def url_other_city(url: str | None, bctx: dict | None) -> str | None:
    """A city the page's path names that is none of the venue's own places ("/menus/boise", "/ojedas-dallas/the-food/",
    "/boston/menus/happyhour-food/" for a venue elsewhere), or None; None too when the path names one of the venue's
    own places. Whole path words only, names of 5+ letters. Pure."""
    from urllib.parse import urlsplit, unquote
    from . import layers
    if not url or not bctx:
        return None
    path = " ".join(_URL_WORDS.findall(unquote(urlsplit(url).path or "").lower()))
    if not path:
        return None
    own = {str(n).lower() for n in (bctx.get("own") or ())} | {str(n).lower() for n in (bctx.get("area") or ())}
    def named(n: str, hay: str = path) -> bool:
        # (review) not as a dish: "/menu/buffalo-wings", "/drinks/manhattan", "/boston-cream-pie", "/denver-omelet"
        return bool(re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z]){_TOWN_FOOD}{_URL_DISH}", hay))
    if any(len(n) >= 4 and named(n) for n in own):
        return None
    cities = sorted(bctx.get("cities") or (), key=len, reverse=True)
    # (review) the slug of a branch path names a place whatever its length: "/locations/mesa/", "/locations/reno"
    slug = _branch_slug(url)
    if slug:
        sw = " ".join(_URL_WORDS.findall(slug[1]))
        for n in cities:
            if len(n) >= 4 and n not in own and re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", sw):
                return n
    if _URL_DRINKS.search(path):
        return None                      # a drinks or cocktail list names its drinks ("manhattan"), not a branch
    for n in cities:
        if len(n) >= 5 and n not in own and n not in layers._PLACE_GENERIC and n not in _URL_NOT_CITY and named(n):
            return n
    return None


_URL_DISH = r"(?!\s+(?:wings?|cream|omelet(?:te)?|hot|chicken|dip|roll|burger|sandwich|dog|mule|salad|chowder|" \
            r"cheesesteak|fries|ribs|bbq|brisket|sauce|special|club|iced|tea)\b)"
_URL_DRINKS = re.compile(r"\b(?:drinks?|cocktails?|beverages?|bar menu|wine list|spirits)\b")
# path words that are also town names ("/specials/union-square" is caught by its neighbourhood, not by "union")
_URL_NOT_CITY = {"union", "media", "happy", "orange", "mobile", "home", "menus", "local", "garden", "university",
                 "sandwich", "social", "summit", "plaza", "center", "centre", "front", "market", "central", "liberty",
                 "price", "paradise", "enterprise", "commerce", "industry", "holiday", "weekend", "brunch", "lunch",
                 "dinner", "events", "specials", "catering", "family", "party", "island", "beach", "harbor", "park",
                 "hills", "valley", "village", "ocean", "river", "lake", "spring", "springs", "falls", "grove", "ranch"}


def sibling_page(t: str, url: str | None, venue: dict, bctx: dict | None) -> str | None:
    """(rule v11, pure) Why the cited page of a brand's own site is ONE other branch's page, or None (the page is tied
    to no single place: it speaks for the brand). t: the page's text (folded, with its JSON-LD contact). The caller
    applies it only when the page does not print the venue's own street or phone.
      'contact'      a sibling branch's street or phone is on the page
      'one_address'  the page body prints exactly one located street address (not the venue's: see the caller)
      'url:<place>'  the page's path names another place (a far neighbourhood: discover.url_names_other_place; a city
                     that is none of the venue's places: url_other_city)"""
    from . import discover
    for o in (bctx or {}).get("others") or ():
        # (review) any other record's contact: a sibling's, or another business's that the site reading missed
        if street_on(t, o.get("addr")) or phone_on(t, o.get("phones") or []):
            return "contact"
    body = t.split(LD_MARK.strip().lower())[0]
    if len(page_addrs(body)) == 1:
        return "one_address"
    try:
        far = discover.url_names_other_place(url, venue) if venue.get("lat") is not None else None
    except Exception:  # noqa: BLE001 - an older map layer: the city names alone
        far = None
    far = far or url_other_city(url, bctx)
    return f"url:{far}" if far else None


def site_places(pages: list[tuple[str, str]], lat: float, lon: float, own: set[str] | None = None) -> dict:
    """The places a site's pages state for themselves, each with its distance from (lat, lon) (pure but for the
    bundled ZCTA and Census place tables): {"far": [...], "near": [...], "mid": [...], "zips": [...], "codes": [...]}.
    An entry is {"what": "zip 97365" | "newport, OR", "km": distance}. far: FAR_SITE_KM or more; near: within
    NEAR_SITE_KM; mid: between (neither contradicts nor agrees). codes: phone area codes printed (toll-free
    excluded). own: the venue's own place names (identity_ctx names / near): a "<city>, <ST>" naming one of them is
    skipped (review: "hillcrest, ca" on a San Diego page is the neighbourhood, not Hillcrest CDP 336 km north)."""
    from . import offer_checks, places, zcta
    own = {str(n).lower() for n in own or ()}
    out: dict = {"far": [], "near": [], "mid": [], "zips": [], "codes": []}
    seen: set[str] = set()
    zips: set[str] = set()
    codes: set[str] = set()

    def put(what: str, plat: float, plon: float) -> None:
        if what in seen:
            return
        seen.add(what)
        d = round(places.km(lat, lon, plat, plon), 1)
        out["far" if d >= FAR_SITE_KM else "near" if d <= NEAR_SITE_KM else "mid"].append({"what": what, "km": d})
    for _url, text in pages[:SITE_PAGES_MAX]:
        t = (text or "").lower()
        if not t:
            continue
        for z in sorted(_zips(t)):
            zips.add(z)
            pt = zcta.lookup(z)
            if pt:
                put(f"zip {z}", pt[0], pt[1])
        for printed in page_addrs(t).values():
            got = offer_checks.address_place(t, printed)
            if got and got[0] not in own:
                hits = places.find(got[0], got[1])
                if hits:
                    put(f"{got[0]}, {got[1]}", hits[0]["lat"], hits[0]["lon"])
        codes |= {a for a in _PHONE_CODE.findall(t) if not _TOLL_FREE.match(a)}
    out["zips"], out["codes"] = sorted(zips), sorted(codes)
    return out


_ALL_PLACES: list | None = None
TOWN_SLACK_KM = 3.0
# a town's name used as a dish or style, not as a place ("new york strip", "philly cheesesteak" is no town name)
_TOWN_FOOD = r"(?!\s+(?:strip|steak|style|cheesecake|pizza|bagels?|sirloin|deli|sour|slice|cut)\b)"


def venue_towns(lat: float, lon: float, addr: str | None = None) -> list[str]:
    """The towns a venue stands in, lower case: its address's city and every Census place (places.py) whose centre is
    within its equivalent radius + TOWN_SLACK_KM of the venue ("jersey city", "new york" for a Jersey City bar by
    the river; "kansas city" for one in Prairie Village). Offline."""
    global _ALL_PLACES
    from . import layers, places
    if _ALL_PLACES is None:
        seen, allp = set(), []
        for ps in places._table()["by_name"].values():
            for q in ps:
                k = (q["name"], q["state"], q["lat"], q["lon"])
                if k not in seen:
                    seen.add(k)
                    allp.append(q)
        _ALL_PLACES = allp
    out = set()
    m = layers._ADDR_TAIL.search(str(addr or ""))
    if m:
        out.add(m.group(1).strip().lower())
    for q in _ALL_PLACES:
        if abs(q["lat"] - lat) < 0.7 and abs(q["lon"] - lon) < 0.9 and \
                places.km(lat, lon, q["lat"], q["lon"]) <= q["r_km"] + TOWN_SLACK_KM:
            out.add(q["name"].lower())
    return sorted(n for n in out if len(n) >= 4)


def towns_on(pages: list[tuple[str, str]], towns: list[str]) -> list[str]:
    """The venue's towns a site names anywhere (its text or a page address: "/houston/happy-hour/"), not as a dish."""
    hay = " ".join(f"{u} {t}" for u, t in pages[:SITE_PAGES_MAX]).lower()
    hay = re.sub(r"[-_/]+", " ", hay)
    return [n for n in towns if re.search(rf"\b{re.escape(n)}\b{_TOWN_FOOD}", hay)]


def far_site(venue: dict, pages: list[tuple[str, str]], ctx: dict, matched: bool, shared_with: int) -> dict | None:
    """The far_site evidence (see above) for venue on these pages of one site, or None when the site does not
    contradict the venue's place this way."""
    if matched or shared_with or venue.get("brand_key") or not ctx.get("latlon"):
        return None
    lat, lon = ctx["latlon"]
    sp = site_places(pages, lat, lon, set(ctx.get("names") or ()) | set(ctx.get("near") or ()))
    if not sp["far"] or sp["near"] or sp["mid"]:
        return None
    if set(sp["zips"]) & set(ctx.get("area_zips") or ()):
        return None
    own = set(ctx.get("codes") or ()) | {p[:3] for p in ctx.get("phones") or ()}
    if set(sp["codes"]) & own:
        return None
    # (review) two independent kinds of evidence: a far place (ZIP or "<city>, <ST>") AND phones printed, none of
    # them local. One far address line alone (a corporate-office footer "dallas, tx 75201", a festival, "best in
    # 90210" read as Indiana) is not enough
    if not sp["codes"]:
        return None
    # (dry run of 2026-12-04) a brand's site that lists its towns by name only ("omaha kansas city", "ft. lauderdale
    # miami tampa orlando", /houston/ in the page address) with an address printed for one of them names the venue's
    # town: a multi-location site, not another business's
    if towns_on(pages, venue_towns(lat, lon, venue.get("addr"))):
        return None
    return {"far": sorted(sp["far"], key=lambda x: x["km"])[:5], "codes": sp["codes"][:5]}


def site_identity(venue: dict, pages: list[tuple[str, str]], ctx: dict | None = None) -> dict:
    """The evidence one site gives about venue `venue` (pure). pages: [(url, text)] of the site, the cited page among
    them; ctx (identity_ctx): the venue's phones, the ZIPs of its area, the neighbourhood names near it, and the
    other stored venues that list the same site. Returns the signals and the class (classify)."""
    ctx = ctx or {}
    addr = venue.get("addr")
    phones = ctx.get("phones") or phones_of(venue.get("phone"))
    sig = {"pages": 0, "roles": [], "matched": [], "max_addrs": 0, "multi_pages": {}, "zips": [], "other_venue": None,
           "shared_with": len(ctx.get("others") or ()), "near": list(ctx.get("near") or ())[:12],
           "area_known": bool(ctx.get("area_zips")), "contact_known": bool(addr or phones)}
    zips: set[str] = set()
    one: set[str] = set()                         # the address of a page that prints exactly one
    every: set = set()                            # every address the site prints
    for url, text in pages[:SITE_PAGES_MAX]:
        t = (text or "").lower()
        if not t:
            continue
        role = page_role(url)
        sig["pages"] += 1
        if role not in sig["roles"]:
            sig["roles"].append(role)
        if street_on(t, addr) or phone_on(t, phones):
            sig["matched"].append(url)
        body = t.split(LD_MARK.strip().lower())[0]
        pa = page_addrs(body, streets=ctx.get("streets"))
        sig["max_addrs"] = max(sig["max_addrs"], len(pa))
        if len(pa) >= 2:
            sig["multi_pages"][url] = len(pa)
        every |= set(pa)
        if len(pa) == 1:
            one.add(next(iter(pa.values())))
        zips |= _zips(t)
        for o in ctx.get("others") or ():
            # (rule v11) another BUSINESS's contact wins over a sibling branch's: other_same is true only when
            # every other record the site names is a branch of the venue's own business
            if (sig["other_venue"] is None or (sig.get("other_same") and not o.get("same"))) and \
                    (street_on(t, o.get("addr")) or phone_on(t, o.get("phones") or [])):
                sig["other_venue"] = o.get("venue_id")
                sig["other_same"] = bool(o.get("same"))
    # the map's address for the venue is missing or another spelling, but the one address the site prints stands at
    # the venue's map point (placed from the map's own house numbers on that street, within PLACED_M): the site
    # states where the venue is (Olea's site prints "171 lafayette ave", the map "327 Adelphi Street", the corner)
    if not sig["matched"] and len(one) == 1 and ctx.get("place"):
        a = next(iter(one))
        if ctx["place"](a):
            sig["matched"].append("placed:" + a)
    sig["zips"] = sorted(zips)[:20]
    sig["site_addrs"] = len(every)
    area = set(ctx.get("area_zips") or ())
    sig["other_area"] = len(area) >= AREA_ZIPS_MIN and bool(zips) and not ({z[:3] for z in zips} & {z[:3] for z in area})
    sig["several_zips"] = len(zips) >= 2
    # (rule v10, other_city) the site's one street address, printed in a named city that is none of the venue's own
    # place names and not placed at the venue's map point (offer_checks)
    if not sig["matched"] and len(every) == 1 and len(one) == 1 and ctx.get("cities"):
        from . import offer_checks
        a = next(iter(one))
        city = next((offer_checks.address_city((tx or "").lower(), a) for _u, tx in pages[:SITE_PAGES_MAX]
                     if a in (tx or "").lower()), None)
        own = {str(n).lower() for n in ctx.get("names") or ()} | {str(n).lower() for n in ctx.get("near") or ()}
        if city and city in ctx["cities"] and city not in own and not (ctx.get("place") and ctx["place"](a)):
            sig["other_city"] = f"{a}, {city}"
    fs = far_site(venue, pages, ctx, bool(sig["matched"]), sig["shared_with"])
    if fs:
        sig["far_site"] = fs
    # (2026-12-06, board #270) the site is the venue's name with another country's added (tacotimecanada.com for a San
    # Diego "Taco Time Food Truck"; layers._country_brand_host) and prints neither its street nor its phone. A foreign
    # country domain alone is not read here: earls.ca serves Earls' Boston branch, easydoes.it a Chicago bar
    if not sig["matched"] and pages:
        from . import layers, verify
        h = verify.host_of(pages[0][0] or "")
        if h and layers._country_brand_host(h, venue.get("name")) and layers.foreign_site("http://" + h, venue):
            sig["foreign_brand"] = h
    sig["identity"], sig["why"] = classify(sig)
    if sig.get("other_city") and sig["why"] == "other_city":
        sig["without_oc"] = list(classify({**sig, "other_city": None}))
    return sig


def classify(sig: dict) -> tuple[str, str]:
    """(identity, why) from site_identity's signals."""
    multi = sig.get("max_addrs", 0) >= 2 or sig.get("several_zips") or sig.get("shared_with", 0) > 0
    if sig.get("matched"):
        return ("multi_location", "several_places" if sig.get("shared_with", 0) == 0 else "shared_site") if multi \
            else ("matches", "street_or_phone")
    # (another stored venue's street on a site that prints only that one place: the venue's website is that
    # business's site. A group's site printing several places (taogroup.com) may hold this venue's page too.)
    if sig.get("other_venue") and sig.get("site_addrs", 0) <= 1 and not sig.get("several_zips"):
        if sig.get("other_same") and brand_site_on():
            # (rule v11) the brand's own site naming a sibling branch: the cited page decides (sibling_page)
            return "multi_location", "sibling_site"
        return "contradicts", "other_venue"
    if sig.get("other_area"):
        return "contradicts", "other_area"
    if sig.get("foreign_brand"):
        return "contradicts", "foreign_brand_site"   # (2026-12-06) the brand's site for another country
    if sig.get("far_site") and far_site_on():
        return "contradicts", "far_site"            # (2026-12-04, board #102) the site states another town
    if sig.get("other_city") and not multi:
        from . import offer_checks
        if offer_checks.on("other_city"):
            return "contradicts", "other_city"      # (rule v10) the site's one address is in another city
    if multi:
        return "multi_location", "several_places_unmatched"
    if not sig.get("contact_known"):
        return "unknown", "no_address_or_phone_on_file"
    if not set(sig.get("roles") or ()) & {"home", "contact"}:
        return "unknown", "no_home_or_contact_page_saved"
    return "unknown", "not_stated"


def site_index(con) -> dict[str, list[tuple]]:
    """{site: [(venue_id, addr, lat, lon), ...]} for every stored venue's website (venues and venue_facts): built once
    by a backfill instead of one query per venue."""
    out: dict[str, list[tuple]] = {}
    seen = set()
    for r in con.execute("SELECT venue_id, addr, lat, lon, website FROM venues WHERE website IS NOT NULL AND website != '' "
                         "UNION ALL SELECT v.venue_id, v.addr, v.lat, v.lon, f.value FROM venue_facts f JOIN venues v ON "
                         "v.venue_id=f.venue_id WHERE f.field='website' AND f.value IS NOT NULL AND f.value != ''"):
        k = site_key(r[4])
        if k and (r[0], k) not in seen:
            seen.add((r[0], k))
            out.setdefault(k, []).append((r[0], r[1], r[2], r[3]))
    return out


def _index_added(con, index: dict, since: tuple) -> dict:
    """site_index's `index` (left as it is: other threads read it) with the venues and website facts whose rowid is past
    `since` (their largest rowids when it was built)."""
    out = dict(index)
    for r in con.execute("SELECT venue_id, addr, lat, lon, website FROM venues WHERE rowid > ? AND website IS NOT NULL AND "
                         "website != '' UNION ALL SELECT v.venue_id, v.addr, v.lat, v.lon, f.value FROM venue_facts f "
                         "JOIN venues v ON v.venue_id=f.venue_id WHERE f.rowid > ? AND f.field='website' AND f.value IS "
                         "NOT NULL AND f.value != ''", since):
        k = site_key(r[4])
        if k:
            out[k] = [x for x in out.get(k, ()) if x[0] != r[0]] + [(r[0], r[1], r[2], r[3])]
    return out


_SIDX: dict[str, tuple[float, tuple, dict]] = {}
_SIDX_LOCK = threading.Lock()


def site_index_cached(con) -> dict[str, list[tuple]]:
    """site_index, kept per database for STREETS_TTL_S (as known_streets / _branch_ctx_memo) and built again at once
    when a venue or website fact was added since (the tables' largest rowid moved; an edited website waits for the TTL,
    as _branch_ctx_memo's identity does). (2026-12-11) tier_deal ran identity_ctx's `website LIKE '%dom%'` query (a
    scan of venues and of venue_facts' website rows, ~0.1 s on the 1 GB store) once per venue tiered: the morning
    refresh paid it for every carried deal's venue, about half of tier_deal's time."""
    k = str(store.DB)
    mark = tuple(r or 0 for r in con.execute("SELECT (SELECT MAX(rowid) FROM venues), "
                             "(SELECT MAX(rowid) FROM venue_facts WHERE field='website')").fetchone())
    with _SIDX_LOCK:            # (2026-12-21) one thread builds it; the others wait for that build instead of their own
        got = _SIDX.get(k)
        if got is not None and got[1] != mark and mark[0] >= got[1][0] and mark[1] >= got[1][1] and \
                time.monotonic() - got[0] <= STREETS_TTL_S:
            # (2026-12-21, docs/DECISIONS.md "The crawl and the database lock") rows were only added: they are read alone and put in
            # a copy. Beside a map load, which adds venues all the time, every tiered row built all of it again (~1 s
            # of Python over 300,000 websites), inside ingest's write transaction
            _SIDX[k] = got = (got[0], mark, _index_added(con, got[2], got[1]))
        elif got is None or got[1] != mark or time.monotonic() - got[0] > STREETS_TTL_S:
            _SIDX[k] = got = (time.monotonic(), mark, site_index(con))
    return got[2]


def identity_ctx(con, venue: dict, site: str, index: dict | None = None) -> dict:
    """What site_identity needs from the store (offline): every phone the map and the city layers give the venue, the
    ZIPs of its area (layers.place_terms), neighbourhood names within NEAR_NAME_M, and the other stored venues whose
    website is the same site at another address (more than 150 m away and not the same street address)."""
    from . import layers, venues
    from . import store as _st
    vid = venue.get("venue_id")
    ph = [r[0] for r in con.execute("SELECT value FROM venue_facts WHERE venue_id=? AND field='phone'", (vid,))] \
        if con is not None and vid else []
    ctx: dict = {"phones": phones_of(venue.get("phone"), *ph), "area_zips": [], "near": [], "others": [],
                 "streets": known_streets(con) if con is not None else None,
                 "cities": known_cities(con)[0] if con is not None else None}     # (rule v10, other_city)
    try:
        lat, lon = float(venue["lat"]), float(venue["lon"])
    except (KeyError, TypeError, ValueError):
        return ctx
    ctx["latlon"] = (lat, lon)
    try:
        pt = layers.place_terms(lat, lon, venue.get("addr"))
        own = re.search(r"\b(\d{5})(?:-\d{4})?\s*(?:,\s*usa)?\s*$", str(venue.get("addr") or ""), re.I)
        ctx["area_zips"] = sorted(set(pt.get("zips") or ()) | ({own.group(1)} if own else set()))
        ctx["names"] = sorted(n for n in pt.get("names") or () if n)      # (rule v8) branch_ctx's own place names
        ctx["codes"] = sorted(pt.get("codes") or ())                         # (far_site) the area's phone area codes
        ctx["near"] = [p["name"].lower() for p in venues.places_near(lat, lon, NEAR_NAME_M)
                       if len(p["name"]) >= 4 and p["name"].lower() not in layers._PLACE_GENERIC]
    except Exception:  # noqa: BLE001 - an older map layer: what we have
        pass
    def place(a: str) -> bool:
        pt = venues._interpolate_address(a, lat, lon, 1500)
        return bool(pt) and _st.haversine_m(lat, lon, pt[0], pt[1]) <= PLACED_M
    ctx["place"] = place
    if con is None or not site:
        return ctx
    dom = site.split("/")[0]
    mine = venues._addr_key(venue.get("addr"))
    seen = set()
    if index is not None:
        cands = [(*x, site) for x in index.get(site, ()) if x[0] != vid]
    else:
        cands = con.execute("SELECT v.venue_id, v.addr, v.lat, v.lon, v.website FROM venues v WHERE v.website LIKE ? AND "
                            "v.venue_id != ? UNION SELECT v.venue_id, v.addr, v.lat, v.lon, f.value FROM venue_facts f JOIN "
                            "venues v ON v.venue_id=f.venue_id WHERE f.field='website' AND f.value LIKE ? AND v.venue_id != ?",
                            (f"%{dom}%", vid, f"%{dom}%", vid)).fetchall()
    for r in cands:
        if r[0] in seen or site_key(r[4]) != site:
            continue
        seen.add(r[0])
        k = venues._addr_key(r[1])
        if (mine and k and k == mine) or _st.haversine_m(lat, lon, r[2], r[3]) <= 150:
            continue                       # the same place mapped twice (OSM and Overture), not another branch
        oph = [x[0] for x in con.execute("SELECT value FROM venue_facts WHERE venue_id=? AND field='phone'", (r[0],))]
        # (rule v11) is the other record a branch of the same business (same_brand), or another business
        nm = con.execute("SELECT name, brand_key FROM venues WHERE venue_id=?", (r[0],)).fetchone()
        o = {"venue_id": r[0], "addr": r[1], "phones": phones_of(*oph)}
        if nm:
            o["name"] = nm[0]
            o["same"] = same_brand(venue, {"name": nm[0], "brand_key": nm[1]})
        ctx["others"].append(o)
    return ctx


def load_identity(con, venue_id: str, site: str) -> dict | None:
    r = con.execute("SELECT detail FROM venue_site_identity WHERE venue_id=? AND site=?", (venue_id, site)).fetchone() \
        if con is not None else None
    return json.loads(r[0]) if r and r[0] else None


def write_identity(con, venue_id: str, site: str, sig: dict, website: str | None) -> None:
    """One row per (venue, site). site_elsewhere: the site contradicts the venue AND it is the website on file for the
    venue: that website prints only another place (review of #51: in 17 of 20 hand-read it was the brand's own site
    showing another branch, so it is not a join fault as such); the link itself is kept (nothing is deleted)."""
    bad = int(sig["identity"] == "contradicts" and bool(website) and site_key(website) == site)
    con.execute("INSERT OR REPLACE INTO venue_site_identity (venue_id, site, identity, why, site_elsewhere, detail, at) "
                "VALUES (?,?,?,?,?,?,?)", (venue_id, site, sig["identity"], sig["why"], bad,
                                           json.dumps(sig, sort_keys=True), store.now_iso()))


def ld_contact(raw: str | None) -> str:
    """The address and telephone a page's schema.org JSON-LD states (folded text, '' when none), kept after LD_MARK
    in a saved page text: a footer drawn by script, or a site that prints its address only in an image, still says
    where it is there."""
    from . import verify
    vals = []
    for blk in re.findall(r"<script[^>]+ld\+json[^>]*>(.*?)</script>", (raw or "")[:600_000], re.I | re.S):
        for k, v in re.findall(r'"(streetAddress|addressLocality|addressRegion|postalCode|telephone)"\s*:\s*"([^"]{1,120})"',
                               blk):
            vals.append(v)
    return verify._fold(" ".join(dict.fromkeys(vals)))[:2000]


THIN_PAGE = 500                                # visible characters below which a page did not load for us (unread)
SNAPSHOT_SLACK_H = 6                           # (rule v10) a stored snapshot this much older than a row's last read is
#                                                not used to re-judge it (backfill snapshots=True)
STALE_DAYS = 30                                # a confirmed row whose page was last read longer ago is served as stated
MENU_BASIS = {"menu_price", "everyday_value", "standing_value_menu", "everyday_price"}


@functools.lru_cache(maxsize=200_000)
def _url_other(url: str) -> bool:
    """verify.classify(url) == "other" (no venue, no brand: a function of the URL and verify's host lists alone),
    remembered: cited() asks it for every own-site evidence row of every deal on each graph read (perf, 2026-12-09)."""
    from . import verify
    return verify.classify(url) == "other"


def cited(evidence: list[dict]) -> dict | None:
    """The page a row's tier is judged on: its own-site evidence, page-confirmed first, then (f66) the one read most
    recently (checked_at: the page the row's terms were last read from, at ingest, or confirmed on, by the refresh's
    writer.seen_present), then by URL. One answer for the same stored evidence in any order, so ingest, the refresh
    and `jobs tiers` judge the same page. Before f66 ties went to store order (by URL): a row re-stored from a site's
    menu page kept citing the event page while its terms and v2 spans came from the menu page (River Roast's
    chardonnay offer, on the libations PDF only, judged confirmed on /menus/happy-hour)."""
    own = [e for e in evidence or [] if e.get("kind") == "venue_site" and _url_other(e["url"])]
    own.sort(key=lambda e: e.get("url") or "")
    own.sort(key=lambda e: str(e.get("checked_at") or ""), reverse=True)
    own.sort(key=lambda e: 0 if e.get("page_confirmed") else 1)
    return own[0] if own else None


_FAR: dict[tuple, tuple[float, int, bool]] = {}


def _far_twin_memo(con, venue_id: str, lat: float, lon: float, website: str) -> bool:
    """layers.far_twin, kept for STREETS_TTL_S per (database, venue, place, website) while no venue is added
    (2026-12-11: its `website LIKE '%dom%'` scan of venues ran once per deal tier_deal tiered, ~20 ms each)."""
    from . import layers
    mark = con.execute("SELECT MAX(rowid) FROM venues").fetchone()[0]
    k = (str(store.DB), venue_id, lat, lon, website)
    got = _FAR.get(k)
    if got is None or got[1] != mark or time.monotonic() - got[0] > STREETS_TTL_S:
        if len(_FAR) > BCTX_MAX:
            _FAR.clear()
        _FAR[k] = got = (time.monotonic(), mark, layers.far_twin(con, venue_id, lat, lon, website))
    return got[2]


def multi_branch(con, venue: dict) -> str | None:
    """Why this venue is one branch of several, or None: the strict chain definition (chain_offers.is_branch), its
    own name on the seed list, a brand key the map or assign_brand_keys gave it (the same name at several places, a
    shared site), its site shared with a venue far away (layers.far_twin), or a branch page of a locations list."""
    from . import chain_offers, layers
    from .. import store as _keys
    name = str(venue.get("name") or "")
    if chain_offers.is_branch(venue):
        return "chain"
    if name and chain_offers._branch(name, _keys.brand_key(name) or ""):
        return "seed_name"
    if venue.get("brand_key"):
        return "brand_key"
    w = str(venue.get("website") or "")
    if re.search(r"/(?:locations?|our-locations|pubs?/all-pubs)/[a-z0-9-]+", w.lower()):
        return "branch_page"
    if con is not None and w and venue.get("venue_id") and venue.get("lat") is not None:
        try:
            if _far_twin_memo(con, venue["venue_id"], float(venue["lat"]), float(venue["lon"]), w):
                return "shared_site"
        except Exception:  # noqa: BLE001 - a refinement
            pass
    return None


def features(row: dict, tags: dict, quote: str | None, url: str | None, venue: dict, text: str | None,
             branch: str | None, today: str, ident: dict | None = None, bctx: dict | None = None) -> dict:
    """The checkable facts behind a tier (stored with it). `text` is the cited page's visible text (verify.page_text,
    perhaps with its JSON-LD contact after LD_MARK); `branch` is multi_branch(venue); `ident` is site_identity for the
    venue and the cited page's site (None: read from the cited page alone)."""
    from . import discover, layers, rank, verify
    q = verify._fold(quote or "")
    full = verify._fold(text or "") if text else ""
    t = full.split(LD_MARK.strip())[0].strip() if full else ""      # the quote checks read the visible text only
    basis = set((tags or {}).get("basis") or [])
    # (review of #44) a page whose visible text is a few words ("home | grumpy bean": a script-rendered site read
    # without its script) and lacks the quote did not load for us: it is treated as unread, never as "the quote is
    # gone" (40 of the 155 quote_not_on_page rows on the 2026-11-20 copy had under 300 visible characters, and were
    # hidden as unserved). A short page that has the quote is judged as usual.
    thin = bool(t) and len(t) < THIN_PAGE and not discover._quote_on_page(t, q)
    if thin:
        t = ""
    f: dict = {"page": bool(t), "thin_page": thin, "url": url, "branch": branch, "menu_row": bool(basis & MENU_BASIS)}
    # (2026-12-06, gate 12-06 P315) the venue is an organisation, not a place to eat or drink: a district or business
    # association, a chamber of commerce, a tourism office, a restaurant week (layers.non_venue_org). Its site lists
    # other businesses' specials ("Gaslamp Quarter Association", gaslamp.org/specials/: nine served rows of Gaslamp bars'
    # happy hours served as the association's own)
    f["not_a_venue"] = layers.non_venue_org(venue.get("name"))
    f["on_page"] = bool(t) and discover._quote_on_page(t, q)
    pos = discover._quote_pos(t, q) if f["on_page"] else None
    before = t[max(0, pos[0] - 300):pos[0]] if pos else ""
    after = t[pos[1]:pos[1] + 150] if pos else ""
    # days and hours in the quote itself, by the shared parser (rule v12: on the quote with letter-spaced words
    # joined, unspaced(); the page comparisons below still use the quote as stored)
    q_raw, q = q, unspaced(q)
    qd, spans, allday = rank.text_schedule(q)
    # (review of #44) the row's days and times by rank's readers, not copies
    sd, st, en = sorted(set(rank._days(row))) or None, rank._hm(row.get("start_time")), rank._hm(row.get("end_time"))
    f["q_days"] = list(qd) if qd else None
    f["q_spans"] = [list(s) for s in spans]
    f["days_agree"] = bool(qd) and list(qd) == (sd or list(range(7)))
    f["hours_agree"] = bool(spans) and any(
        (a == st and (b is None or en is None or b % 1440 == en % 1440)) or
        (b is not None and en is not None and b % 1440 == en % 1440 and st in (None, a)) for a, b in spans) \
        and st is not None
    # (review of #44) two schedules the shared parser reads but the rule above could not match: an end only ("$6
    # well drinks ... on weekdays until 8pm", stored with no start and that end) and "all day" (stored with no hours).
    # On the panel diff both were served "times not confirmed" although the quote states them.
    until = re.compile(r"\b(?:until|till|til)\s?" + rank._TS_T + r"(?![\w%])", re.I)     # the shared time pattern
    ends = [] if spans else [rank._ts_min(*m.groups()) for m in until.finditer(q)]
    # (each only when the quote names no other time: the blind check of the first version found "open till 5 pm and
    # 8 till close" stored as "until 5pm" and "doors open at 11pm ... drink specials all night" stored as all night)
    times = len(_CLOCK.findall(q))
    f["end_only"] = st is None and en is not None and len(ends) == 1 and ends[0] is not None and \
        ends[0] % 1440 == en % 1440 and times <= 1 and not _CLOSE.search(q)
    f["all_day"] = st is None and en is None and allday and not spans and times == 0 and not _CLOSE.search(q)
    f["hours_agree"] = f["hours_agree"] or f["end_only"] or f["all_day"]
    f["few_sentences"] = len(_SENTENCES.split(q)) <= 2
    f["one_window"] = (len(spans) == 1 or f["end_only"] or f["all_day"]) and f["few_sentences"]
    q = q_raw
    # (rule v3) days or hours not in the quote: checked against the schedule that governs it on the page
    f["sched_page"] = None
    if pos and not (f["days_agree"] and f["hours_agree"] and f["one_window"]):
        span = _quote_span(t, q)
        if span:
            want = set(sd) if sd else (None if "days_unstated" in basis else set(range(7)))
            f["sched_page"], f["sched_detail"] = page_schedule(t, span[0], span[1], q, want, st, en)
    # (rule v8, review of #66) the day heading the page prints right before a quote that starts with its offer
    # (review of #66) the whole quote's span: `pos` is only where its first word run sits
    qspan = _quote_span(t, q) if pos else None
    f["lead_day"] = lead_day_conflict(t, qspan, q, set(sd) if sd else None)
    # the page: one place, or several
    f["n_phones"] = len({"".join(m.groups()) for m in _PHONE.finditer(t)}) if t else 0
    f["n_zips"] = len({z for _s, z in layers._STATE_ZIP.findall(t.upper())}) if t else 0
    addr = venue.get("addr")
    phones = venue.get("phones") or phones_of(venue.get("phone"))
    f["own_on_page"] = bool(t) and (street_on(full, addr) or phone_on(full, phones))
    # (rule v4) whose site is it: the site's identity (site_identity, computed once per venue and site from its
    # saved pages), with the page just read added; for a site listing several places, does the cited page (one
    # address) or the block around the quote name this branch
    if t:
        if ident is None:
            ident = site_identity(venue, [(url or "", full)], {"phones": phones})
        elif not ident.get("matched") and (street_on(full, addr) or phone_on(full, phones)):
            # the page just read states the venue's street or phone (the site's reading had not seen it)
            ident = {**ident, "matched": [url or ""]}
            ident["identity"], ident["why"] = classify(ident)
        f["identity"], f["identity_why"] = ident["identity"], ident["why"]
        # (only for a row that passed a check under the rules of 2026-12-22: this rule releases no unread row)
        f["own_location"] = bool(row.get("checked")) and own_location(venue.get("website"), url, addr, venue.get("location_page"))
        if f["own_location"] and f["identity"] == "contradicts":
            # the brand's site, and the venue's own page is on it: a site of several places, not another place's
            f["identity"], f["identity_why"] = "multi_location", "own_location_page"
        f["site_pages"], f["site_matched"] = ident.get("pages"), len(ident.get("matched") or ())
        named = False
        if f["identity"] == "multi_location":
            blk = t[max(0, pos[0] - 300):pos[1] + 300] if pos else ""
            # (the cited page's own address count as the site reading made it, with the store's streets)
            several = (url in (ident.get("multi_pages") or {})) if ident.get("pages", 0) > 1 else len(page_addrs(t)) >= 2
            named = (f["own_on_page"] and not several) or \
                bool(blk) and (street_on(blk, addr) or phone_on(blk, phones) or
                               any(re.search(rf"\b{re.escape(n)}\b", blk) for n in ident.get("near") or ()))
        f["branch_named"] = named
    # dates
    vt = row.get("valid_to")
    f["valid_to_set"] = bool(vt)
    f["passed"] = bool(vt) and str(vt) < today
    f["dated_words"] = bool(discover._DATE_RX.search(q) or _SLASH_DATE.search(q) or _YEAR.search(q) or
                            discover._ONE_TIME_EVENT.search(q) or discover._ONE_TIME.search(q))
    # is it an offer
    f["offer_words"] = bool(_OFFER.search(q) or rank._ALCOHOL.search(q))
    f["service_words"] = bool(_SERVICE.search(q) or _SERVICE.search(before[-40:]))
    # (a priced set menu, "$20 brunch menu", or one with something included, is an offer; so is a labelled kids menu)
    f["menu_section"] = bool(_MENU_SECTION.search(q)) and not re.search(r"[$£€]\s?\d+(?:\.\d\d)?\s+(?:[a-z]+\s+)?menu\b|"
                                                                         r"\binclud", q)
    f["bare_menu"] = bool(_PRICE.search(q)) and not f["offer_words"] and not qd and not spans
    title = str(row.get("title") or "")
    kids_offer = "kids" in set((tags or {}).get("gate") or []) or bool(_KIDS.search(title))
    f["kids_line"] = not kids_offer and bool(_KIDS.search(q) or _KIDS.search(before[-200:]))
    f["menu_section"] = f["menu_section"] and not kids_offer
    f["ordinal"] = bool(_ORDINAL.search(q) or _ORDINAL.search(before[-150:]))
    # (review of #44) the offer is a whole group's ("at any of our locations"), or a season's ("our fall weeknight
    # specials will end at thanksgiving" above the quote): the blind stated-lead misreading L023 had both
    f["group_words"] = bool(_GROUP_LOC.search(q) or _GROUP_LOC.search(before[-150:]))
    f["season"] = bool(_SEASON.search(q) or _SEASON.search(before[-300:]))
    f["review"] = bool(_REVIEW.search(before) or _REVIEW.search(after))
    # (rule v6, 2026-11-23 panel baseline) a page about another business, read from the saved page alone (no fetch, no
    # model). (panel 57) v6's two card-layout rules, days printed after the time (Osetra) and a quote whose
    # stored hours were a live-music slot's (Tori Bar), fired on one row each on the whole copy: they are now the
    # owner's decisions on those rows (`jobs deal-override ... unserved`, atlas/overrides.py), not rules
    f["other_business"] = other_business_page(url, venue.get("name"), t)
    # (rule v8, f66) every price the row serves is printed in the quote or the block around it on this page
    # (review of #66: measured from the whole quote, qspan; `pos` ends after its first five words, so a long quote's own
    # prices fell outside the window)
    f["prices_unplaced"] = prices_unplaced(row, t, qspan) if t else []
    # (rule v8, f66) the page names its branches and this venue's is not among them (branch_listing)
    # (only a business with several places: its site identity or the venue's branch reading says so)
    if t and bctx is not None and (branch or f.get("identity") == "multi_location") and not f["own_on_page"]:
        bl = branch_listing(t, url, venue, bctx)
        f["branch_labels"] = bl["labels"]
        f["branch_not_listed"] = bl["fires"]
    # (rule v11) on a brand's own site that names a sibling branch: is the cited page that one branch's
    if t and f.get("identity_why") == "sibling_site" and not f["own_on_page"]:
        f["sibling_page"] = sibling_page(full, url, venue, bctx)
    # (rule v10, 2026-11-25) the offer is not available at this store, or the venue is closed (offer_checks)
    if t:
        from . import offer_checks
        f["not_here"] = offer_checks.not_here(t, q)
        # (review of #69) not on a site of several places: "midtown is temporarily closed for renovations" or
        # "ballpark location: we're closed for the season" there names another branch, not this venue
        f["venue_closed"] = offer_checks.venue_closed(t) if f.get("identity") != "multi_location" else None
        if f.get("identity_why") == "other_city":
            f["other_city"], f["identity_without_oc"] = ident.get("other_city"), ident.get("without_oc")
    return f


# (rule v12, 2026-12-15, random-city eval) a quote copied from a letter-spaced heading ("happy hour m o n d ay - f r i d ay
# • 4 - 7 p m": James Joyce Irish Pub, Baltimore) states its days and hours, but no reader saw them, and the row was
# served "times not confirmed". Three or more one-letter words in a row (a last one of up to two letters) are joined,
# and "7 p m" reads "7 pm", for the schedule checks only
_SPACED = re.compile(r"(?<![a-z0-9])(?:[a-z] ){2,}[a-z]{1,2}(?![a-z])")
_SPACED_MERIDIEM = re.compile(r"(\d)\s?([ap])\s(m)(?![a-z])")


def unspaced(q: str) -> str:
    """The folded quote with letter-spaced words joined: "m o n d ay - f r i d ay • 4 - 7 p m" -> "monday - friday •
    4 - 7 pm". Ordinary text is unchanged. Pure."""
    if not q:
        return q
    q = _SPACED_MERIDIEM.sub(r"\1 \2\3", q)
    return _SPACED.sub(lambda m: m.group(0).replace(" ", ""), q)


LEAD_DAY_GAP = 40                              # characters between a day heading and the quote it heads (no price)


def lead_day_conflict(t: str, pos: tuple[int, int] | None, q: str, want: set[int] | None) -> list[int] | None:
    """(rule v8, review of #66) The days of a day heading printed right before the quote (a day expression, then at most
    LEAD_DAY_GAP characters and no price) when they share none of the row's days (`want`; None: every day), the quote
    opens with its offer (a price before its first day word) and ends with day words that the page follows with the
    next item's price. Else None.
    The rule-v3 schedule check reads the heading only when the quote names no days, so a quote that ran on into the
    NEXT item's heading was read as stating its days: Off the Wagon's page lists "wednesday 7pm-4am $7 spritzes ...
    thursday 7pm-4am $8 mules", the quote "$7 spritzes ... sarti thursday 7pm-4am" was stored and promoted as Thursday
    (f66's blind NYC / SD set, both readers misleading). Pure."""
    if not pos or not t:
        return None
    qr = [r for r in _day_runs(q) if r[2]]
    pm = _PRICE.search(q)
    if not qr or not (pm and pm.start() < qr[0][0]):
        return None                                # no day words, or the quote opens with its own days
    # the quote ENDS with its day words (and a time), and the page goes straight on to a price: those day words head
    # the next item (a "<day> <time> <items>" list). A list that puts each item's day after it ("$1 oysters sunday -
    # wednesday, 5-7pm / 30% off wine bottles, all night thursday / catering ...") goes on to no price, and is left alone
    tail = q[qr[-1][1]:]
    if len(tail) > 25 or _PRICE.search(tail) or not _PRICE.search(t[pos[1]:pos[1] + 12]):
        return None
    pre = t[max(0, pos[0] - 120):pos[0]]
    runs = [r for r in _day_runs(pre) if r[2]]
    if not runs:
        return None
    d = runs[-1]
    gap = pre[d[1]:]
    if d[3] or len(gap) > LEAD_DAY_GAP or _PRICE.search(gap):
        return None
    if d[2] & (want if want else set(range(7))):
        return None
    return sorted(d[2])


PRICE_NEAR = 400                               # characters around the quote a served price may stand in
PRICE_SECTION = 1500                           # ... or after it, in its section (up to the next schedule heading)


def served_prices(row: dict) -> list[float]:
    """The prices a row serves (its headline price and its items' prices), above zero ("kids eat free" is no price)."""
    out = set()
    try:
        items = json.loads(row.get("items") or "[]") if isinstance(row.get("items"), str) else (row.get("items") or [])
    except ValueError:
        items = []
    for p in [row.get("price")] + [i.get("price") for i in items if isinstance(i, dict)]:
        try:
            if p is not None and float(p) > 0:
                out.add(round(float(p), 2))
        except (TypeError, ValueError):
            pass
    return sorted(out)


# a bare number that is not a price: a time, a range's first end, a size, a count, a date or a percentage
_NOT_PRICE_AFTER = (r"(?!\d|[.,]\d|\s?(?:[-–:/%+x]|a\.?m\b|p\.?m\b|am\b|pm\b|o'?clock|oz\b|ml\b|cl\b|lbs?\b|in\b|inch|\"|'|"
                    r"th\b|st\b|nd\b|rd\b|hours?\b|hrs?\b|min|people|guests|persons?|pcs?\b|pieces?\b|ct\b|count\b|"
                    r"days?\b|years?\b|yrs?\b|and under\b|& under\b|or more\b|percent))")


def _price_rx(p: float):
    """A served price as the page prints it: "$6", "$ 6", "$6.00", "6.00" for 6, and a bare "6" as a menu prints it
    ("margarita 7 jose cuervo", "house pints 5") when it is not a time, range, size or count; "$6.5", "$6.50", "6.50"
    for 6.5."""
    if p == int(p):
        n = str(int(p))
        return re.compile(rf"(?<![\d.,])(?:[$£€]\s?{n}(?:\.0{{1,2}})?|{n}\.00)(?!\d|[.,]\d)|"
                          rf"(?<![\d.,:/#$£€-]){n}{_NOT_PRICE_AFTER}")
    c = f"{p:.2f}"
    return re.compile(rf"(?<![\d.,])(?:[$£€]\s?)?{re.escape(c)}(?!\d)|[$£€]\s?{re.escape(c.rstrip('0'))}(?!\d)")


def prices_unplaced(row: dict, t: str, pos: tuple[int, int] | None) -> list[float]:
    """(rule v8, f66) The served prices NOT printed in the quote or within PRICE_NEAR characters of it on the cited page's
    visible text `t` (folded). On the op61 promotions a re-tier would have made, 6 of 71 served a price the page does
    not give (Monarch and Lion $9 wine, page $10; Escalante's $19 enchilada, page $16) and 10 more carried prices printed
    nowhere in the text: a row whose price a person cannot see on the page is not confirmed. No quote on the page:
    every price counts as unplaced (the row is not confirmed for other reasons anyway).

    (review of #66) Also placed: a price printed in the quote's SECTION after it, up to the next schedule heading (a day
    expression with a clock range just after it) or PRICE_SECTION characters. A happy-hour heading is often the quote,
    and its menu runs on below it (Tokyo Pearl's "$10 specialty drinks"): the 400-character window alone kept 27 of 50
    correct rows out of `confirmed` on a blind random sample of the review's demotions (0 of the 21 this section
    places were misleading; on f66's own 20 judged NYC / SD demotions, 0 of 6). The price anywhere on the page placed
    2 misleading rows of 27 (Sathi's $15.95 lunch is $16.95; $15.95 is a kebab)."""
    ps = served_prices(row)
    if not ps:
        return []
    if not pos:
        return ps
    blk = t[max(0, pos[0] - PRICE_NEAR):pos[1] + PRICE_NEAR]
    tail = t[pos[1]:pos[1] + PRICE_SECTION]
    for d in _day_runs(tail):
        if d[2] and d[0] > 20 and _spans(tail[d[1]:d[1] + 40]):
            tail = tail[:d[0]]
            break
    return [p for p in ps if not _price_rx(p).search(blk) and not _price_rx(p).search(tail)]


_BRAND_SLUGS: set[str] | None = None


def _brand_slugs() -> set[str]:
    """Compact names (letters and digits) of every chain on the seed list and in the brand registry, 6+ characters."""
    global _BRAND_SLUGS
    if _BRAND_SLUGS is None:
        from . import chain_offers, verify
        names: set[str] = set()
        try:
            for c in chain_offers.seed_chains().values():
                names |= {c.get("name") or "", c.get("brand_key") or "", *(c.get("aliases") or [])}
        except Exception:                       # noqa: BLE001 (a missing seed file leaves the registry's names)
            pass
        try:
            for bk in verify.brand_aliases().values():
                names |= {bk, *verify.brand_names(bk)}
        except Exception:                       # noqa: BLE001
            pass
        # names of two or more words only: a one-word name is too often a place or a word ("chinatown" in
        # pekingduckhousenyc.com/chinatown, the restaurant's own branch page)
        _BRAND_SLUGS = {s for s in (re.sub(r"[^a-z0-9]", "", verify._fold(n)) for n in names
                                    if len(re.findall(r"[a-z0-9]+", verify._fold(n))) >= 2) if len(s) >= 6}
    return _BRAND_SLUGS


def other_business_page(url: str | None, venue_name: str | None, text: str | None = None) -> bool:
    """(Santo Brúklin, 2026-11-23) The cited page is about another business: a path segment of its URL is a chain's
    name ("todosossantos.nyc/restaurant/tgi-fridays/tgi-friday-happy-hour-menu-2/", a blog post about TGI Fridays'
    menu, stored as Santo Brúklin's happy hour) and the venue's own name is not that chain's. The host is not read
    (a chain's own domain is its site, and the brand is the venue there). (review of #56) With the page text, the
    page must also name that chain at least twice and more often than the venue: a chain's name is also a place's
    ("penn-station" is Penn Station Subs and a NYC station: a bar's "/locations/penn-station/" page is its own branch
    page). The TGI Fridays posts name the chain 169 and 196 times and Santo Brúklin never."""
    if not url or not venue_name:
        return False
    from urllib.parse import urlsplit
    from . import verify
    own = re.sub(r"[^a-z0-9]", "", verify._fold(venue_name))
    flat = re.sub(r"[^a-z0-9]", "", verify._fold(text)) if text else None
    for seg in urlsplit(url).path.split("/"):
        s = re.sub(r"[^a-z0-9]", "", verify._fold(seg))
        if len(s) >= 6 and s in _brand_slugs() and s not in own and own not in s:
            if flat is None:
                return True
            n = flat.count(s)
            if n >= 2 and n > (flat.count(own) if own else 0):
                return True
    return False


_LOCATION = re.compile(r"/locations?/([a-z0-9/_-]*[a-z0-9])", re.I)


def own_location(website: str | None, url: str | None, addr: str | None, page: str | None) -> bool:
    """(2026-12-22) The venue's website is its own location page on the brand's site ("hookreel.com/location/glen-burnie/"),
    that page's text (`page`, location_page) prints the venue's street, and the cited page is on that site and not another
    location's page. Without the street it can be another store of the town: Twin Peaks "plano-tx" is 3312 N. Central
    Expwy, our row's venue 1700. No text or no stored street: not known, so False. Pure."""
    from . import verify
    own, cited_at = _LOCATION.search(website or ""), _LOCATION.search(url or "")
    if not own or not url or site_key(website) != site_key(url):
        return False
    if cited_at and not f"{cited_at[1]}/".lower().startswith(f"{own[1]}/".lower()):
        return False
    return street_on(verify._fold(page or ""), addr)


def location_page(con, website: str | None) -> str | None:
    """The stored text of a venue's own location page, with its JSON-LD address when saved (site_page). No fetch."""
    from . import page_store, site_pages
    if not _LOCATION.search(website or ""):
        return None
    saved = con.execute("SELECT text FROM site_page WHERE url=?", (website,)).fetchone()
    return " ".join(filter(None, (page_store.stored_text(con, website)[0], site_pages._unpack(saved[0]) if saved else ""))) or None


def decide(f: dict) -> tuple[str, list[str]]:
    """(tier, reasons) from features(). Reasons name every rule that kept the row out of the tier above."""
    from . import offer_checks
    if f.get("not_a_venue") and non_venue_on():
        # (2026-12-06) page or none: an organisation's row is never served; the tier it would have had is kept for the
        # switch (load() serves it at once with ATLAS_NON_VENUE=0)
        f["without_not_a_venue"] = list(decide({**f, "not_a_venue": False}))
        return "unserved", ["not_a_venue"]
    v10 = [c for c in offer_checks.CHECKS if f.get(c) and offer_checks.on(c)]
    if not f.get("page"):
        out = (["service_hours"] if f.get("service_hours") else []) + \
            (["window_conflict"] if "window_conflict" in v10 else [])
        if out:
            return "unserved", out                     # (rules v9, v10) judged on the stored terms: no page needed
        return "stated", ["thin_page" if f.get("thin_page") else "no_page"]
    out: list[str] = []
    if not f["on_page"]:
        out.append("quote_not_on_page")
    if f["passed"]:
        out.append("passed")
    if (f["n_phones"] >= 2 or f["n_zips"] >= 2) and not f["own_on_page"] and not f.get("own_location"):
        out.append("other_branch_page")
    if not f["menu_row"] and not f["offer_words"] and f["menu_section"]:
        out.append("not_an_offer")                  # "monday - friday | 12 pm - 3 pm lunch menu ... $17"
    # (rule v4) the site is another business's or another area's: not even a lead (the venue's website link is
    # flagged site_elsewhere in venue_site_identity)
    idn = f.get("identity", "unknown")
    if idn == "contradicts":
        out.append("site_contradicts")
    # (rule v6) the page is about another business: not even a lead (v6's two schedule-layout rules are owner decisions
    # since panel 57, see features)
    if f.get("other_business"):
        out.append("other_business_page")
    # (rule v8, f66) the page names the business's branches and this venue's is not among them
    if f.get("branch_not_listed"):
        out.append("branch_not_listed")
    # (rule v11) a brand's own site, and the cited page is one other branch's
    if f.get("sibling_page"):
        out.append("sibling_branch_page")
    # (rule v9, m67) its only window is the menu's service period (discover.service_hours_drop): a menu price, not an
    # offer. Off at once with ATLAS_SERVICE_HOURS=0 (load() serves the tier the row had without it)
    if f.get("service_hours"):
        out.append("service_hours")
    # (rule v10, 2026-11-25) the stored window contradicts the row's words; not available at this store; the venue
    # is closed (offer_checks; each off at once with its ATLAS_<NAME>=0, load() serving the tier without it)
    out += v10
    if out:
        return "unserved", out
    # (a bare menu line, a service-hours line, kids words or date words are weaker evidence: measured on the pooled
    # judged rows they flag good rows as often as bad ones, so they keep a row out of `confirmed`, not out of the answer)
    # (rule v3) the stored days and one window stated by the quoted line itself (page_schedule) pass the three
    # schedule checks; a line or heading that states another schedule keeps the row stated and sends the page to the
    # refresh. (review of #50) The promotion ("agree" promoting a row) is not used: its fresh blind 60 measured 4/58
    # misleading (upper 16.4%, above the tier's ~12%), 3 of the 4 wrong-branch or changed pages, for 0 panel first rows.
    # Its switch, ATLAS_TIER_V3_PROMOTE, was never set and was removed 2026-11-23 (docs/DECISIONS.md "Bloat cleanup").
    checks = (("days_not_in_quote", f["days_agree"]), ("hours_not_in_quote", f["hours_agree"]),
              # (a line that states exactly one window itself is one schedule, however many sentences it runs to)
              ("several_windows", f["one_window"]),
              ("schedule_conflict", f.get("sched_page") != "conflict"),
              ("several_places_on_page", f["n_phones"] <= 1 and f["n_zips"] <= 1),
              ("no_offer_words", f["offer_words"]), ("dated_words",not f["dated_words"]), ("kids_line", not f["kids_line"]), ("multi_branch", not f["branch"]),
              ("ordinal_weekday", not f["ordinal"]), ("review_text", not f["review"]), ("menu_row", not f["menu_row"]),
              ("group_offer", not f.get("group_words")), ("seasonal", not f.get("season")),
              # (rule v4) only a site that states this venue's street or phone; on a site of several places, only a
              # page or block that names this branch
              ("identity_unknown", idn != "unknown"),
              ("identity_multi_location", idn != "multi_location" or f.get("branch_named")),
              # (rule v8, f66) a served price the page does not print by the quote: never confirmed
              ("price_not_on_page", not f.get("prices_unplaced")),
              # (rule v8, review of #66) the page's day heading right before the quote names none of the row's days
              ("day_heading_conflict", not f.get("lead_day")))
    out = [why for why, ok in checks if not ok]
    # (rule v11, after the blind read of 2026-12-06) on a brand's site that names only a sibling branch nothing ties
    # the row to this branch, and it is served only when its own quoted line states its schedule: of the 79 released
    # rows both readers judged, those with none of these four reasons were right 11 of 12, the others 34 of 67 (hours
    # left empty for an "8pm - close" special, a lunch-only price served all day)
    if idn == "multi_location" and f.get("identity_why") == "sibling_site" and set(out) & SIBLING_TERMS:
        return "unserved", ["sibling_site_terms"] + [w for w in out if w in SIBLING_TERMS]
    return ("stated", out) if out else ("confirmed", [])


def judge(row: dict, tags: dict, evidence: list[dict], venue: dict, text: str | None, branch: str | None,
          today: str | None = None, ident: dict | None = None, fields: list[dict] | None = None,
          bctx: dict | None = None) -> tuple[str, list[str], dict]:
    """(tier, reasons, features) for one stored venue deal and its cited page text; ident: site_identity of the
    venue and the cited page's site (None: the cited page alone); fields: the row's evidence v2 (lineage.fields_for;
    rule v7 reads the spans on the cited page). Pure."""
    e = cited(evidence) or {}
    today = today or store.now_iso()[:10]
    f = features(row, tags, e.get("quote"), e.get("url"), venue, text if e else None, branch, today, ident, bctx)
    if fields and f.get("page"):
        cf = [x for x in fields if x.get("url") == e.get("url")]
        if f.get("prices_unplaced") and cf:
            # (rule v8) a price the evidence v2 record located on THIS page version (its span still reads the same)
            # is placed, however the page prints it
            from . import lineage
            vis = lineage.visible(text)
            h = lineage.snapshot_hash(vis)
            from . import verify as _v
            ft = _v._fold(vis)
            ok = set()
            for x in cf:
                if x.get("field") == "price" and x.get("page_hash") == h and x.get("agrees") and \
                        x.get("how") in ("quote", "near") and x.get("pos_start") is not None and \
                        ft[int(x["pos_start"]):int(x["pos_end"])] == x.get("exact"):
                    try:
                        ok.add(round(float(x.get("value")), 2))
                    except (TypeError, ValueError):
                        pass
            f["prices_unplaced"] = [p for p in f["prices_unplaced"] if p not in ok]
    # (rule v9, m67) the stored terms and quotes re-judged by the ingest rules with the shared service-hours check
    # (discover.service_window): a row whose window is only the menu's service hours is not served
    from . import discover
    quotes = " ".join(str(x.get("quote") or "") for x in evidence or ())
    if text and e.get("quote"):
        # (review of #67) the page's "lunch specials" heading right above the cited quote (discover.service_heading)
        head = discover.service_heading(text, e.get("quote"))
        quotes = f"{quotes} {head}" if head else quotes
    try:
        f["service_hours"] = discover.service_hours_drop(row, (tags or {}).get("basis") or (), quotes,
                                                         discover.open_span(venue.get("opening_hours")))
    except Exception:  # noqa: BLE001 - a row the rules cannot read keeps the tier it had
        f["service_hours"] = False
    # (rule v10) the stored window against the row's own words: no page needed
    from . import offer_checks
    f["window_conflict"] = offer_checks.window_conflict(row, e.get("quote"))
    tier, reasons = decide(f)
    if f["service_hours"]:
        # what the row is without the check: load() serves this at once when ATLAS_SERVICE_HOURS=0
        f["without_service_hours"] = list(decide({**f, "service_hours": False}))
    if f.get("identity_why") == "sibling_site":
        # (rule v11) what the row is with ATLAS_BRAND_SITE=0: load() serves this at once
        f["without_brand_site"] = ["unserved", ["site_contradicts"]]
    fired = v10_fired(f)
    if fired:
        # (rule v10) what the row is without the v10 checks: load() serves this when every check that fired is off
        f["v10"] = fired
        f["without_v10"] = list(decide(without_v10(f)))
    return tier, reasons, f


def v10_fired(f: dict) -> list[str]:
    """The rule-v10 checks that fire on these features, whatever their switches (offer_checks)."""
    from . import offer_checks
    return [c for c in (*offer_checks.CHECKS, "other_city") if f.get(c)]


def without_v10(f: dict) -> dict:
    """The features with every rule-v10 check taken out (other_city: the site identity classify gives without it)."""
    g = {**f, **{c: None for c in v10_fired(f)}}
    if f.get("other_city"):
        g["identity"], g["identity_why"] = f.get("identity_without_oc") or ("unknown", "not_stated")
    return g


# ------------------------------------------------------------------------------------------------ store
def write(con, deal_id: str, tier: str, reasons: list[str], feat: dict | None, url: str | None,
          page_checked: str | None, src: str = "page") -> None:
    from . import overrides
    if overrides.in_force(con, [deal_id]):
        # (2026-11-23) the owner's decision (`jobs deal-override`) holds the row at unserved, whatever this run judged.
        # (review of #71) what it judged is kept (features.without_override): a restore after a re-read corrected the
        # row's terms serves that tier, judged on the new terms, not the one from before the decision
        feat = {**(feat or {}), "without_override": [tier, list(reasons), src]}
        tier, reasons, src = "unserved", [overrides.REASON], "owner"
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (deal_id, tier, ",".join(reasons), json.dumps(feat or {}, sort_keys=True),
                                              url, page_checked, src, RULE_V, store.now_iso()))


def load(con, deal_ids: list[str], now: str | None = None, decay: bool = True, hold: bool = True) -> dict[str, dict]:
    """{deal_id: {tier, page_checked, src, reasons[, stale]}} for search's read path. (review of #44) A `confirmed`
    row whose page we last read more than STALE_DAYS ago (or never dated) is served as `stated`, reason "stale": a
    page read a month ago no longer lets anyone say the offer is on. The stored tier is unchanged; a re-read (ingest,
    revalidate, `jobs tiers`) restores it."""
    from datetime import timedelta
    from .. import livefetch as lf
    from .refresh import EXPIRING_UNSERVE_DAYS
    out: dict[str, dict] = {}
    cut = _utc(now or store.now_iso(), -timedelta(days=STALE_DAYS))
    # (2026-11-23 "Retirement fails safe") a deal the morning refresh missed twice that its re-read did not retire
    # (no verdict, "unclear", "less detail") stays `expiring`: served as a lead at most, never `confirmed`, and not
    # served at all once its first miss is EXPIRING_UNSERVE_DAYS old with no confirmation since (the stale-keep bound)
    ucut = _utc(now or store.now_iso(), -timedelta(days=EXPIRING_UNSERVE_DAYS))
    from . import doubt
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        # (2026-11-27, atlas/doubt.py) rows the refresh itself doubts are held from serving: a derived state, cleared by
        # the next read that confirms or rewrites the row (not an owner decision; the overrides table is not touched)
        held = doubt.doubts(con, chunk, now) if decay and hold else {}     # (hold=False: doubt.counts)
        # (2026-12-14, atlas/adjudicate.py) a row a tier gate alone unserves (sibling_site_terms, other_branch_page)
        # that both machine readers served on its current page read is served as `stated`
        from . import adjudicate
        lifted = set()
        if adjudicate.on():
            gated = {r[0]: str(r[2] or "") for r in con.execute(
                f"SELECT deal_id, reasons, page_checked FROM deal_tier WHERE tier='unserved' AND deal_id IN "
                f"({','.join('?' * len(chunk))})", chunk) if adjudicate.tier_gate(r[1])}
            lifted = adjudicate.tier_lifts(con, gated) if gated else set()
        for r in con.execute(f"SELECT t.deal_id, t.tier, t.page_checked, t.src, t.reasons, r.verdict, r.first_miss_at, "
                             f"r.url, CASE WHEN t.tier='confirmed' THEN json_extract(t.features, '$.promoted_by') END, "
                             f"CASE WHEN t.tier='confirmed' THEN json_extract(t.features, '$.v6_reasons') END, "
                             f"CASE WHEN t.tier='unserved' THEN json_extract(t.features, '$.without_service_hours') END, "
                             f"r.how, CASE WHEN t.tier='unserved' THEN json_extract(t.features, '$.v10') END, "
                             f"CASE WHEN t.tier='unserved' THEN json_extract(t.features, '$.without_v10') END, "
                             f"CASE WHEN t.tier='unserved' THEN json_extract(t.features, '$.without_far_site') END, "
                             f"CASE WHEN t.tier!='unserved' THEN json_extract(t.features, '$.without_brand_site') END, "
                             f"CASE WHEN t.tier='unserved' THEN json_extract(t.features, '$.without_not_a_venue') END "
                             f"FROM deal_tier t LEFT JOIN deal_refresh r ON r.deal_id=t.deal_id WHERE t.deal_id IN "
                             f"({','.join('?' * len(chunk))})", chunk):
            t = {"tier": r[1], "page_checked": r[2], "src": r[3], "reasons": r[4]}
            if r[0] in lifted and t["tier"] == "unserved":
                t.update(tier="stated", adjudicated=True, reasons=",".join(x for x in (t["reasons"], "adjudicated_serve") if x))
            if r[10] and not service_hours_on():
                # (rule v9 off: ATLAS_SERVICE_HOURS=0) a row the service-hours check took out is served as the tier it
                # had without it, at once and without a re-tier
                try:
                    wt, wr = json.loads(r[10])
                    t.update(tier=wt, reasons=",".join(list(wr) + ["service_hours_off"]))
                except (ValueError, TypeError):
                    pass
            if r[12] and r[13]:
                # (rule v10 off: every check that fired on the row has its ATLAS_<NAME>=0) served as the tier it had
                # without them, at once and without a re-tier
                from . import offer_checks
                try:
                    fired, (wt, wr) = json.loads(r[12]), json.loads(r[13])
                    if fired and not any(offer_checks.on(c) for c in fired):
                        t.update(tier=wt, reasons=",".join(list(wr) + ["v10_off"]))
                except (ValueError, TypeError):
                    pass
            if r[14] and not far_site_on():
                # (2026-12-04, ATLAS_FAR_SITE=0) a row `jobs wrong-site --apply` took out is served as the tier it had
                # before, at once and without a re-tier
                try:
                    wt, wr = json.loads(r[14])
                    t.update(tier=wt, reasons=",".join([x for x in str(wr or "").split(",") if x] + ["far_site_off"]))
                except (ValueError, TypeError):
                    pass
            if r[16] and not non_venue_on():
                # (2026-12-06, ATLAS_NON_VENUE=0) an organisation's row is served as the tier it had without the rule
                try:
                    wt, wr = json.loads(r[16])
                    wr = wr.split(",") if isinstance(wr, str) else list(wr or [])
                    t.update(tier=wt, reasons=",".join([x for x in wr if x] + ["non_venue_off"]))
                except (ValueError, TypeError):
                    pass
            if r[15] and not brand_site_on():
                # (rule v11 off: ATLAS_BRAND_SITE=0) a row on a brand's site that names a sibling branch is unserved
                # as it was (site_contradicts), at once and without a re-tier
                t.update(tier="unserved", reasons="site_contradicts,brand_site_off")
            old_read = t["src"] == "page" and _utc(t["page_checked"]) < cut
            if decay and old_read and r[7] and t["tier"] != "unserved" and (lf.do_not_ask(r[7]) or lf.waiting(r[7])):
                # (2026-11-23, op55) its page's host is marked do not ask, or waits behind a wall: the offer can
                # never be re-read, so once its last read is STALE_DAYS old it is not served at all (a lead forever
                # would be an unverifiable offer served forever). Clearing the host (jobs hosts --clear) lets the
                # next refresh read it again
                t.update(tier="unserved", stale=True, reasons=",".join(x for x in (t["reasons"], "host_do_not_ask") if x))
            if decay and t["tier"] == "confirmed" and old_read:
                t.update(tier="stated", stale=True, reasons=",".join(x for x in (t["reasons"], "stale") if x))
            if decay and r[5] == "expiring" and t["tier"] != "unserved" and str(r[11] or "").startswith("kept:past_dated"):
                # (2026-11-25, dated listings) an expiring row whose only support on its page is past-dated entries
                # (refresh.past_lead): not a lead at all
                from . import dated
                if dated.switch("EXPIRING"):
                    t.update(tier="unserved", expiring=True,
                             reasons=",".join(x for x in (t["reasons"], "refresh_past_dated") if x))
            if decay and r[5] == "expiring" and t["tier"] != "unserved":
                old = _utc(r[6]) < ucut
                t.update(tier="unserved" if old else "stated", expiring=True,
                         reasons=",".join(x for x in (t["reasons"], "refresh_unconfirmed" if old else "refresh_expiring") if x))
            if r[0] in held and t["tier"] != "unserved":
                t.update(tier="unserved", hold=held[r[0]], reasons=",".join(x for x in (t["reasons"], f"hold:{held[r[0]]}") if x))
            out[r[0]] = t
    # (2026-11-27, owner's decision; atlas/own_source.py) a local row none of whose sources is the venue's (or its
    # brand's) own page is not served, as for chain offers since #79: derived here, nothing written; an own source
    # added later serves it again by itself; a row with no tier yet is held too. An owner restore lifts it (own_source)
    if decay:
        from . import own_source
        for did, why in own_source.held(con, deal_ids).items():
            t = out.get(did) or {"tier": "stated", "page_checked": None, "src": None, "reasons": ""}
            if t["tier"] != "unserved":
                t = {**t, "tier": "unserved", "third_party_only": True,
                     "reasons": ",".join(x for x in (t.get("reasons"), why) if x)}
            out[did] = t
    # (2026-12-21; atlas/past_dated.py) a row whose own source is dated in the past: over (its words say it ended, or
    # its only page is an old one-off post) is not served; a menu file or event page of a past year or season is a
    # lead at most, labelled with its date and ranked after the current rows of its group (rank.py reads `past_dated`)
    if decay and hold:
        from . import past_dated
        for did, (kind, said) in past_dated.of_rows(con, [i for i in deal_ids if (out.get(i) or {}).get("tier") != "unserved"],
                                                    past_dated.day(now)).items():
            t = out.get(did) or {"tier": "stated", "page_checked": None, "src": None, "reasons": ""}
            out[did] = {**t, "tier": "unserved" if kind == past_dated.OVER else "stated", "past_dated": said,
                        "reasons": ",".join(x for x in (t.get("reasons"), kind) if x)}
    # (2026-11-23) the owner's decisions (`jobs deal-override`, atlas/overrides.py) on the read path: a rejected or
    # unserved deal is never served, whatever another writer did to its status or tier since
    from . import overrides
    for did, o in overrides.in_force(con, deal_ids).items():
        out[did] = {**(out.get(did) or {"page_checked": None}), "tier": "unserved", "src": "owner",
                    "reasons": overrides.REASON, "override": o["status"]}
    for did in unsafe_text(con, [i for i in deal_ids if (out.get(i) or {}).get("tier") != "unserved"]):
        t = out.get(did) or {"page_checked": None, "src": None}
        out[did] = {**t, "tier": "unserved", "reasons": ",".join(x for x in (t.get("reasons"), "unsafe_text") if x)}
    return out


def unsafe_text(con, deal_ids: list[str]) -> set[str]:
    """(2026-12-23) The rows whose own words speak to an AI assistant or ask for private data (safety.unsafe): never
    served, whatever wrote them, with no switch and no lift."""
    from .. import safety
    bad = set()
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for did, *texts in [*con.execute(f"SELECT d.deal_id, d.title, d.summary, d.items, v.name FROM deals d LEFT JOIN venues v "
                                         f"ON v.venue_id=d.venue_id WHERE d.deal_id IN ({marks})", chunk),
                            *con.execute(f"SELECT deal_id, quote FROM evidence WHERE deal_id IN ({marks})", chunk)]:
            if safety.unsafe(*texts):
                bad.add(did)
    return bad


def why(con, deal_ids: list[str]) -> dict[str, dict]:
    """Why each venue row has its stored tier, for `debug.tier_why` (fields=full): {deal_id: {tier, rule, reasons}}.
    rule: 'quote' (confirmed by the quote's own checks) or 'none' (not confirmed: reasons). Read from deal_tier;
    nothing is recomputed. (The rule v7 record, 'v7_located_spans', went with the rule on 2026-12-08.)"""
    out: dict[str, dict] = {}
    ids = list(deal_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for did, tier, reasons in con.execute(
                f"SELECT deal_id, tier, reasons FROM deal_tier WHERE deal_id IN ({','.join('?' * len(chunk))})", chunk):
            out[did] = {"tier": tier, "reasons": [x for x in (reasons or "").split(",") if x],
                        "rule": "quote" if tier == "confirmed" else "none"}
    return out


def _utc(ts, shift=None) -> str:
    """An ISO time (written with +00:00 or Z) as UTC 'YYYY-MM-DDTHH:MM:SS', comparable as text; '' when unreadable."""
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    d = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return (d + shift if shift else d).strftime("%Y-%m-%dT%H:%M:%S")


def _row(con, deal_id: str) -> tuple[dict, dict, list[dict], dict] | None:
    d = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if not d or d["scope"] != "venue":
        return None
    d = dict(d)
    d["checked"] = bool(con.execute("SELECT 1 FROM meta WHERE k=? AND json_valid(v) AND json_extract(v, '$.sig') IS NOT NULL "
                                    "AND json_extract(v, '$.verdict')='pass'", (f"row_check:{deal_id}",)).fetchone())
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (d["venue_id"],)).fetchone()
    v = dict(v) if v else {"venue_id": d["venue_id"]}
    ph = [r[0] for r in con.execute("SELECT value FROM venue_facts WHERE venue_id=? AND field='phone'", (d["venue_id"],))]
    v["phone"] = ph[0] if ph else None
    v["phones"] = phones_of(*ph)
    v["location_page"] = location_page(con, v.get("website")) if d["checked"] else None
    return d, store.deal_tags(con, [deal_id]).get(deal_id, {}), store.deal_evidence(con, [deal_id]).get(deal_id, []), v


def tier_deal(con, deal_id: str, text: str | None, page_checked: str | None = None, url: str | None = None,
              texts: dict[str, str] | None = None) -> str | None:
    """Judge one stored venue deal on its cited page's text and write the tier (ingest after its upsert, revalidate
    after its checks). An OpenStreetMap lead keeps its own tier, and so does a row already tiered whose page was not
    read this time (text None). Caller commits. Returns the tier.

    (2026-11-24, f66) url: the page `text` was read from. The row is judged on its CITED page only (cited() over its
    stored evidence), the page `jobs tiers` re-judges it on: `text` is used when `url` is that page; otherwise the
    cited page's text from `texts` ({url: text}, the other pages this run read); otherwise the page was not read this
    time (as text None). Ingest used to judge a quote of page A on the text of page B when a row was re-stored from a
    second page of its site (Cadillac Bar, River Roast, Lodge Tavern: 26 onboarded rows a re-tier changed). url None:
    the caller states the text is the cited page's (tests, older callers)."""
    got = _row(con, deal_id)
    if not got or got[0].get("found_by") == OSM_FOUND_BY:
        return None
    if url is not None or texts:
        cu = (cited(got[2]) or {}).get("url")
        text = text if (cu is not None and cu == url) else (texts or {}).get(cu) if cu else None
    if text is None and con.execute("SELECT 1 FROM deal_tier WHERE deal_id=?", (deal_id,)).fetchone():
        return None
    d, tags, ev, v = got
    # (rule v4) the site's identity as the last `jobs tiers` stored it, with this page added (judge merges them).
    # (2026-11-23 "Site identity pages") Read again, from this page and the site's saved home / contact pages
    # (site_pages, no fetch), when no identity is stored yet (a new site was read from this page alone, without
    # JSON-LD, until the nightly run), or when the stored one is `unknown` and a home / contact page was saved since
    site = site_key((cited(ev) or {}).get("url"))
    ident = load_identity(con, v["venue_id"], site) if site else None
    if ident and ident.get("why") == "far_site" and not far_site_on():
        ident = None                       # (ATLAS_FAR_SITE=0) a stored far_site contradiction is read again without it
    if ident and ident.get("other_venue") and ident.get("why") in ("other_venue", "sibling_site"):
        ident = _sibling_ident(con, v, ident)
    if site and text and (ident is None or ident.get("identity") == "unknown"):
        ident = _identity_with_saved(con, v, site, (cited(ev) or {}).get("url"), text, ident) or ident
    # (rule v8) where the venue is and the site's other stored branches, as `jobs tiers` reads them (branch_listing)
    bctx = _branch_ctx_memo(con, v, site) if text and site else None
    tier, reasons, f = judge(d, tags, ev, v, text, multi_branch(con, v), ident=ident,
                             fields=_fields(con, [deal_id]).get(deal_id), bctx=bctx)
    write(con, deal_id, tier, reasons, f, (cited(ev) or {}).get("url"),
          page_checked or (store.now_iso() if text is not None else None))     # (no page read: no checked date)
    return tier


def _sibling_ident(con, v: dict, ident: dict) -> dict:
    """(rule v11) A stored identity that rests on another stored venue's contact, classified again under the rule as
    it stands now: one stored before the rule does not say whether that venue is a branch of the same business (read
    from the two records, tiers.same_brand; the pages are not read again, so another business's site stays
    `contradicts`), and one stored under the rule reads `other_venue` again with ATLAS_BRAND_SITE=0. Reads only."""
    if "other_same" not in ident:
        o = con.execute("SELECT name, brand_key FROM venues WHERE venue_id=?", (ident["other_venue"],)).fetchone() \
            if con is not None else None
        ident = {**ident, "other_same": bool(o) and same_brand(v, {"name": o[0], "brand_key": o[1]})}
    idn, why = classify(ident)
    return ident if (idn, why) == (ident.get("identity"), ident.get("why")) else {**ident, "identity": idn, "why": why}


def _fields(con, deal_ids) -> dict[str, list[dict]]:
    """The rows' evidence v2 (lineage.fields_for); {} on a store from before schema 12."""
    from . import lineage
    try:
        return lineage.fields_for(con, deal_ids)
    except Exception:  # noqa: BLE001 - no deal_field table: rule v7 has nothing to read
        return {}


def _site_order(cited_url: str | None):
    """The order site_identity reads a site's pages in: the cited page, then home, then contact pages, then the rest."""
    return lambda u: (u != cited_url, {"home": 0, "contact": 1}.get(page_role(u), 2), u)


def _identity_with_saved(con, v: dict, site: str, url: str | None, text: str, stored: dict | None) -> dict | None:
    """tier_deal's site identity from the page just read plus the site's saved home / contact pages (site_pages).
    None: keep the stored one (no page saved since it was made). Writes the new identity (caller commits)."""
    from . import site_pages
    saved = site_pages.texts_for_sites(con, [site])
    if stored is not None:
        r = con.execute("SELECT at FROM venue_site_identity WHERE venue_id=? AND site=?", (v["venue_id"], site)).fetchone()
        if not saved or not any(_utc(at) > _utc(r[0] if r else "") for _t, at in saved.values()):
            return None
    us = sorted({url or "", *saved}, key=_site_order(url))[:SITE_PAGES_MAX]
    pages = [(u, text if u == (url or "") else saved[u][0]) for u in us]
    sig = site_identity(v, pages, identity_ctx(con, v, site, site_index_cached(con)))
    if saved or sig.get("why") == "far_site":
        # (2026-12-04, board #102) a far_site contradiction read from the cited page alone is kept too: the link is flagged
        # site_elsewhere and later reads of the site's other pages are judged with it (jobs tiers reads it again)
        write_identity(con, v["venue_id"], site, sig, _website(con, v["venue_id"]))
    return sig


def own_place(con, v: dict, texts: dict[str, str] | None = None, save: bool = True) -> bool:
    """The venue's own website prints its street or phone and no other place (site_identity `matches`): what a venue whose
    name 25 places share needs before anything of its site is stored. Read from the pages this run read (`texts`, and the
    home / contact pages in the fetch cache) with the saved ones; the stored answer when no page is at hand. save: a
    `matches` is written (caller commits); a no only refuses the new row, it never lowers what is served."""
    from . import own_source, site_pages
    from .. import livefetch as lf
    site = own_source.own_site_of(v)
    if not site:
        return False
    pages = {u: t for u, (t, _at) in site_pages.texts_for_sites(con, [site]).items()}
    for u, p in list(lf.CACHE.pages.items()):
        if p.ok and p.text and site_key(u) == site and site_pages.is_identity_page(u) and site_pages.same_site(u, p.final_url):
            pages[u] = site_pages.page_body(p.text)
    pages.update({u: t for u, t in (texts or {}).items() if site_key(u) == site})
    if not pages:
        return (load_identity(con, v["venue_id"], site) or {}).get("identity") == "matches"
    us = sorted(pages, key=_site_order(None))[:SITE_PAGES_MAX]
    sig = site_identity(v, [(u, pages[u]) for u in us], identity_ctx(con, v, site, site_index_cached(con)))
    if save and sig["identity"] == "matches":
        write_identity(con, v["venue_id"], site, sig, v.get("website"))
    return sig["identity"] == "matches"


def backfill(con, pages: dict | None = None, dry_run: bool = False, report: str | None = None,
             fetch: bool = True, budget_s: float = float("inf"), save_pages: str | None = None,
             snapshots: bool = False) -> dict:
    """Tier every active venue deal (`jobs tiers`). Each cited page is read once: from `pages` ({url: (text,
    checked_at)}, a stored page cache) or, with fetch, through watch.fetch (verify._get: honest User-Agent,
    robots.txt, pacing; never while the host rests). A row whose page cannot be read keeps the tier it has (none:
    stated, 'no_page'). Idempotent; dry_run counts and reports without writing. snapshots: a cited page not in `pages`
    is read from the text stored with the rows (page_snapshot), when it is not older than the row's last read."""
    from datetime import timedelta
    from . import watch, verify
    rows = [dict(r) for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                         "COALESCE(found_by,'') != ?", (OSM_FOUND_BY,))]
    ids = [r["deal_id"] for r in rows]
    ev = store.deal_evidence(con, ids)
    urls = sorted({(cited(ev.get(i, [])) or {}).get("url") for i in ids} - {None})
    texts: dict[str, tuple[str, str]] = {u: pages[u] for u in urls if pages and u in pages}
    out = {"deals": len(ids), "pages": len(urls), "from_cache": len(texts), "fetched": 0, "unread": 0,
           "tiers": {}, "changed": 0, "by_reason": {}}
    if fetch:
        todo = [u for u in urls if u not in texts]
        skip = watch.rest_skip(con)
        t_end = time.monotonic() + budget_s
        for i in range(0, len(todo), 400):
            if time.monotonic() > t_end:
                break
            got = watch.fetch([{"url": u} for u in todo[i:i + 400]], skip=skip)
            for u, pg in got.items():
                if pg.get("text") and not pg.get("error") and (pg.get("status") or 200) == 200 and not pg.get("skipped"):
                    # (rule v4) with the page's JSON-LD address / telephone after LD_MARK, for the site's identity
                    ld = ld_contact(pg["text"])
                    texts[u] = (verify.page_text(pg["text"])[:300_000] + (LD_MARK + ld if ld else ""), store.now_iso())
                    out["fetched"] += 1
    snap_at: dict[str, str] = {}
    same_since: dict[str, bool] = {}
    if snapshots:
        # (rule v10, 2026-11-25) the page text stored with the rows (page_snapshot, the newest of each cited URL not in
        # `pages`): a re-tier that fetches nothing and needs no page cache. A snapshot older than the row's last read
        # (SNAPSHOT_SLACK_H) is not used for that row: it would replace a judgment made on a newer page
        from . import lineage
        newest: dict[str, tuple[str, str]] = {}
        for u, h, at in con.execute("SELECT url, hash, at FROM page_snapshot WHERE url IS NOT NULL ORDER BY at"):
            newest[u] = (h, at)
        for u in urls:
            if u not in texts and u in newest:
                txt = lineage.snapshot_text(con, newest[u][0])
                if txt:
                    texts[u] = (txt, newest[u][1])
                    snap_at[u] = newest[u][1]
        out["from_snapshots"] = len(snap_at)
        # a snapshot older than a row's last read still IS the page when the watcher has seen no change to it since
        # (page_watch.changed_at at or before the snapshot): the refresh re-reads unchanged pages without storing them
        for u, ch, ck in con.execute("SELECT url, changed_at, checked_at FROM page_watch"):
            if u in snap_at and ck and _utc(ck) >= _utc(snap_at[u]) and (not ch or _utc(ch) <= _utc(snap_at[u], timedelta(hours=SNAPSHOT_SLACK_H))):
                same_since[u] = True
    if save_pages and texts:
        # (review of #44) the pages read, as a --pages cache: the dry run's fetches serve the real run (`--pages F
        # --no-fetch`), so the backfill asks each site once, not twice
        import sqlite3
        pc = sqlite3.connect(save_pages)
        pc.execute("CREATE TABLE IF NOT EXISTS page (url TEXT PRIMARY KEY, text TEXT, at TEXT)")
        pc.executemany("INSERT OR REPLACE INTO page VALUES (?,?,?)", [(u, t, at) for u, (t, at) in texts.items()])
        pc.commit()
        pc.close()
        out["saved_pages"] = len(texts)
    old = load(con, ids, decay=False)
    rep = open(report, "w") if report else None
    branch_memo: dict[str, str | None] = {}
    # (rule v4) every saved page by site: a venue's identity is read from all of its site's saved pages (the cited
    # pages, the home, contact and locations pages, any footer), once per (venue, site); nothing is fetched for it
    # (2026-11-23 "Site identity pages") with the home and contact pages the refresh saved (table site_page; no
    # fetch); a page also read or cached here is read in that copy (the one its rows are judged on)
    from . import site_pages as _sp
    saved = _sp.texts_for_sites(con, {site_key(u) for u in urls})
    out["site_pages_saved"] = len(saved)
    by_site: dict[str, list[str]] = {}
    for u in sorted(set(pages or ()) | set(texts) | set(saved)):
        by_site.setdefault(site_key(u), []).append(u)
    ident_memo: dict[tuple[str, str], dict | None] = {}
    bctx_memo: dict[tuple[str, str], dict] = {}
    sidx = None
    out["identity"], out["identity_sites"] = {}, {}

    def page_of(u: str) -> str:
        return (texts.get(u) or (pages or {}).get(u) or saved.get(u) or ("",))[0]

    def site_pages(site: str, cited_url: str | None) -> list[tuple[str, str]]:
        us = sorted(by_site.get(site, []), key=_site_order(cited_url))
        return [(u, page_of(u)) for u in us[:SITE_PAGES_MAX]]
    conflict_urls: set[str] = set()
    v2 = _fields(con, ids)
    for did in ids:
        got = _row(con, did)
        if not got:
            continue
        d, tags, evs, v = got
        e = cited(evs) or {}
        page = texts.get(e.get("url"))
        if page is not None and e.get("url") in snap_at and did in old and old[did].get("page_checked") and \
                _utc(snap_at[e["url"]]) < _utc(old[did]["page_checked"], -timedelta(hours=SNAPSHOT_SLACK_H)) and \
                not same_since.get(e["url"]):
            page = None                                 # the row was last judged on a newer page than the snapshot
            out["snapshot_older"] = out.get("snapshot_older", 0) + 1
        if e and page is None and did in old:
            out["unread"] += 1
            t = old[did]["tier"]
            # (rule v9, m67) the service-hours check reads only the stored terms and quotes: it applies to a row whose
            # page this run did not read too (its other checks keep their last judgment, kept in without_service_hours)
            svc = False
            if t != "unserved":
                try:
                    from . import discover
                    svc = discover.service_hours_drop(d, tags.get("basis") or (), " ".join(
                        str(x.get("quote") or "") for x in evs), discover.open_span(v.get("opening_hours")))
                except Exception:  # noqa: BLE001
                    svc = False
            # (rule v10) the stored window against the row's own words reads the stored terms only, too
            from . import offer_checks
            wc = offer_checks.window_conflict(d, e.get("quote")) if t != "unserved" else None
            why = (["service_hours"] if svc else []) + (["window_conflict"] if wc and offer_checks.on("window_conflict")
                                                        else [])
            if why:
                wr = [x for x in str(old[did].get("reasons") or "").split(",") if x]
                f = {"service_hours": svc, "unread": True, "url": e.get("url")}
                if svc:
                    f["without_service_hours"] = ["unserved", ["window_conflict"]] if len(why) == 2 else [t, wr]
                if wc:
                    f.update(window_conflict=wc, v10=["window_conflict"],
                             without_v10=["unserved", ["service_hours"]] if svc else [t, wr])
                t = "unserved"
                out["changed"] += 1
                for x in why:
                    out["by_reason"][x] = out["by_reason"].get(x, 0) + 1
                if rep:
                    rep.write(json.dumps({"deal_id": did, "venue_id": d["venue_id"], "venue": v.get("name"),
                                          "title": d["title"], "tier": t, "reasons": why,
                                          "before": old[did]["tier"], "url": e.get("url"), "quote": e.get("quote"),
                                          "features": f}) + "\n")
                if not dry_run:
                    write(con, did, t, why, f, e.get("url"), old[did].get("page_checked"))
            out["tiers"][t] = out["tiers"].get(t, 0) + 1
            continue
        if v["venue_id"] not in branch_memo:
            branch_memo[v["venue_id"]] = multi_branch(con, v)
        site = site_key(e.get("url")) if e else ""
        key = (v["venue_id"], site)
        if page and site and key not in ident_memo:
            if sidx is None:
                sidx = site_index(con)
            ictx = identity_ctx(con, v, site, sidx)
            ident_memo[key] = site_identity(v, site_pages(site, e.get("url")), ictx)
            bctx_memo[key] = branch_ctx(con, v, ictx)
            idn = ident_memo[key]["identity"]
            out["identity_sites"][idn] = out["identity_sites"].get(idn, 0) + 1
            if not dry_run and e.get("url") not in snap_at:
                # (rule v10) an identity read with a snapshot (no JSON-LD contact) is not stored for later reads
                write_identity(con, v["venue_id"], site, ident_memo[key], v.get("website"))
        tier, reasons, f = judge(d, tags, evs, v, page[0] if page else None, branch_memo[v["venue_id"]],
                                 ident=ident_memo.get(key) if page else None, fields=v2.get(did),
                                 bctx=bctx_memo.get(key) if page and site else None)
        if page is not None and e.get("url") in snap_at and did in old:
            # (rule v10) a row judged on a stored snapshot changes only when a rule-v10 check takes it out: a snapshot
            # is the visible text without the JSON-LD contact and may be another version than the row's last read, so
            # the other rules' verdicts on it are not trusted over the stored tier (on the 2026-11-25 copy a full
            # re-judge on snapshots moved 355 tiers, 61 of them back into serving). Off the v10 checks: the stored tier
            # (and rule v9's service hours, which the unread path applies from the stored terms too)
            from . import offer_checks
            fired = [c for c in v10_fired(f) if c == "other_city" or offer_checks.on(c)]
            ot, orr = old[did]["tier"], [x for x in str(old[did].get("reasons") or "").split(",") if x]
            if tier == "unserved" and (fired or f.get("service_hours")) and ot != "unserved":
                if fired:
                    f["without_v10"] = ["unserved", ["service_hours"]] if f.get("service_hours") else [ot, orr]
                if f.get("service_hours"):
                    f["without_service_hours"] = ["unserved", fired] if fired else [ot, orr]
                reasons = (["service_hours"] if f.get("service_hours") else []) + \
                    [{"other_city": "site_contradicts"}.get(c, c) for c in fired]
                # (review of #69) the row's last read stays its page_checked: a snapshot older than it must not age
                # the row (STALE_DAYS) when a switch later serves it again
                pc = old[did].get("page_checked")
                if pc and _utc(pc) > _utc(page[1]):
                    page = (page[0], pc)
            else:
                tier, reasons = ot, orr
                out["snapshot_kept"] = out.get("snapshot_kept", 0) + 1
                out["tiers"][tier] = out["tiers"].get(tier, 0) + 1
                continue
        if f.get("identity"):
            out["identity"][f["identity"]] = out["identity"].get(f["identity"], 0) + 1
        out["unread"] += int(bool(e) and page is None)
        out["tiers"][tier] = out["tiers"].get(tier, 0) + 1
        for r in reasons:
            out["by_reason"][r] = out["by_reason"].get(r, 0) + 1
        if (old.get(did) or {}).get("tier") != tier:
            out["changed"] += 1
            if tier == "confirmed" and f.get("sched_page") == "agree":
                out["promoted_by_page_schedule"] = out.get("promoted_by_page_schedule", 0) + 1
        for why in ("schedule_conflict",):
            if why in reasons and why not in str((old.get(did) or {}).get("reasons") or ""):
                conflict_urls.add(e.get("url"))  # newly in conflict: once, so a re-extraction that keeps it never loops
        if rep:
            rep.write(json.dumps({"deal_id": did, "venue_id": d["venue_id"], "venue": v.get("name"), "title": d["title"],
                                  "tier": tier, "reasons": reasons, "before": (old.get(did) or {}).get("tier"),
                                  "url": e.get("url"), "quote": e.get("quote"), "features": f}) + "\n")
        if not dry_run:
            write(con, did, tier, reasons, f, e.get("url"), page[1] if page else None)
    if rep:
        rep.close()
    conflict_urls.discard(None)
    out["schedule_conflict_pages"] = len(conflict_urls)
    # (rule v4) venues whose website on file prints only another place (another branch's page, rarely a join fault)
    out["websites_elsewhere"] = sum(1 for (vid, site), sig in ident_memo.items() if sig and
                                       sig["identity"] == "contradicts" and
                                       site_key(_website(con, vid)) == site)
    if not dry_run:
        from . import overrides
        out["owner_overrides"] = overrides.reapply(con, commit=False)   # (2026-11-23) the owner's decisions hold
        con.commit()
        if conflict_urls:
            # (rule v3) the page states another schedule than the stored row: the refresh's normal extraction reads
            # it again on its next run (refresh_audit.queue_pages: a requested re-read, page_reread); the row is not touched
            from . import refresh_audit
            out["schedule_conflict_queued"] = refresh_audit.queue_pages(con, conflict_urls, by="tiers:schedule_conflict")
    # (review of #77) `tiers` above are the stored tiers; serving also holds the rows the refresh doubts (atlas/doubt.py,
    # derived at read time, never stored): counted here so the report does not read them as served
    from . import doubt
    out["held_on_doubt"] = doubt.counts(con)
    return out


def _website(con, venue_id: str) -> str | None:
    r = con.execute("SELECT website FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    return r[0] if r else None


# ------------------------------------------------------------------------------------------------ wording
def site_word(venue: dict | None) -> str:
    """"the bar's site" / "the restaurant's site" / "the venue's site", by the venue's kind."""
    from . import rank
    try:
        k = rank.venue_kind(venue)
    except Exception:  # noqa: BLE001
        k = ""
    return f"the {_KIND_WORD.get(k, 'venue')}'s site"
