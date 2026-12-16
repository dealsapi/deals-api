"""What a venue's own stored pages say about when it is open, for the site-listed wording's "on" guard (2026-11-30;
set C of the stated-window blind read, docs/DECISIONS.md "Set C scored"). Deterministic parsing of stored page text
only: no fetch, no model.

    facts(venue, pages, today) -> {"hours": {dow: [[a, b], ...] | "closed" | "ambiguous"} | None,
                                   "temp_closed": {"url", "quote"} | None,
                                   "closures": [{"date", "close_at" (minutes) | None, "quote", "url"}]}

  hours        the opening hours the venue's own pages state (venues.hours_read, its visible block or JSON-LD, plus
               the closed weekdays its words name: "monday closed", "closed sunday and monday"; and a plain day-group
               rule list, "monday & tuesday : 5pm-9pm"). Two pages that disagree on a day make that day "ambiguous": the
               wording never says "on" on it.
  temp_closed  the page marks THIS location "temporarily closed": next to its street address, or on a page that
               prints no other location's address (P095 the Polk St location in a list, P215 a branch page).
  closures     dated closures and holiday hours: "closed thanksgiving", "closed dec 25", "dec 24 closing at 3pm",
               "closed thursday dec 10 for a private event". They never move a row's start date (the fault PR #93
               repairs): they are read by the wording only.

Stored under meta 'vfacts:<venue_id>' by `jobs venue-facts (--dry-run | --apply --log F | --undo --log F)`, which
reads them and nothing else. The wording that read them (search._venue_facts, ATLAS_STATED_LISTED) was removed
2026-12-08 (tag parked/stated-listed); branch_doubt and PROGRAMME are still read by other_location.py."""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from urllib.parse import urlparse

META = "vfacts:"

_HD = r"(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?"
_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_T = r"(\d{1,2})(?::(\d\d))?\s?([ap])\.?m\.?"
# "monday & tuesday : 5pm-9pm", "mon-thu 11am - 10pm", "sunday: 4:00 pm - 9:00 pm"
_RULE = re.compile(rf"(?<![a-z])({_HD}(?:\s*(?:-|–|—|to|thru|through|&|and|,)\s*{_HD})*)\s*[:|]?\s*"
                   rf"(?:{_T}\s*(?:-|–|—|to|until|till)\s*(?:{_T}|(midnight|close))|(closed))", re.I)
_TEMP = re.compile(r"\b(?:temporarily closed|closed temporarily|temporarily closing|closed until further notice|"
                   r"closed for (?:repairs|renovations?|remodel(?:ing)?|construction))\b", re.I)   # (set F, P202)
# a closure of something else: a road, the patio, the kitchen, delivery, a parking lot, one service ("lunch hours -
# temporarily closed until further notice": dinner is open)
_TEMP_OTHER = re.compile(r"\b(?:road|street|lane|avenue|lot|parking|patio|kitchen|rooftop|terrace|dining room|delivery|"
                         r"pickup|takeout|drive[- ]thru|bar|pool|garage|entrance|lunch|brunch|breakfast|dinner|"
                         r"happy hour)\b[^0-9.|,]{0,30}$", re.I)       # (not across an address: "polk street, tx 77003")
# a part of the week or a past or dated span, not the location now: "temporarily closed sundays", "temporarily closed
# from june 30 to july 13", a map widget's "temporarily closed 1:35 am - 3:58 pm"
_TEMP_PART = re.compile(r"\s*(?:on\s+)?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*s\b|from\s+[a-z]+\.?\s+\d|\d|"
                        r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d)", re.I)
# on a single-location page: said of the venue itself ("we are temporarily closed", "temporarily closed for relocation")
_TEMP_SELF = re.compile(r"(?:\b(?:we are|we're|we will be|will be|is|are|currently|remain|remains)\s+(?:now\s+)?$)", re.I)
_TEMP_WHY = re.compile(r"^\s*(?:for|due to|until|while|through)\b", re.I)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|" \
       r"nov(?:ember)?|dec(?:ember)?)\.?"
_HOLI = r"(thanksgiving(?: day| eve)?|christmas(?: day| eve)?|new year'?s(?: day| eve)?|independence day|july 4(?:th)?|" \
        r"memorial day|labor day|easter(?: sunday)?|martin luther king(?: jr\.?)? day|mlk day|presidents'? day)"
HORIZON_DAYS = 125      # (set E) dated facts are read to this many days ahead: past Easter 2027 from a 30 Nov read


def easter(y: int) -> date:
    """Easter Sunday of year y (the anonymous Gregorian computus). Pure."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    mo = (h + l_ - 7 * m + 114) // 31
    return date(y, mo, ((h + l_ - 7 * m + 114) % 31) + 1)


def broad_holiday(day: date) -> str | None:
    """(set E, P115, P263, P287) the holiday on `day` for an offer that pauses "on holidays": every US federal holiday
    (and its observed weekday), Christmas Eve, New Year's Eve and Easter Sunday. Pure."""
    from . import ontology
    if day == easter(day.year):
        return "Easter"
    n = ontology.holidays(day.year).get(day)
    return None if n is None or n.startswith("Thanksgiving Eve") else n
_WHEN = rf"(?:(?:{_HD}),?\s+)?(?:{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?|(\d{{1,2}})/(\d{{1,2}})|{_HOLI})"
# "closed christmas day" (not "... day: closed christmas eve: 11am - 5pm": the "closed" is the label before's, and the
# date is followed by its own hours)
_CLOSED_ON = re.compile(rf"\bclosed\s+(?:on\s+|for\s+)?(?:the\s+)?{_WHEN}(?![\w'])(?!\s+(?:day|eve)\b)"
                        rf"(?!\s*[:\-–—|]?\s*\d)", re.I)
# "christmas day: closed" (not "december 3rd closed thanksgiving day!": a calendar heading over a closure of
# another date)
_WHEN_CLOSED = re.compile(rf"{_WHEN}(?:\s*[:\-–—]\s*(?:we\s+(?:are|will be)\s+)?closed\b|"
                          rf"\s+(?:we\s+(?:are|will be)\s+)?closed\b"
                          rf"(?!\s*(?:on\s+|for\s+)?(?:the\s+)?(?:{_HOLI}|{_MON}\s+\d|{_HD}\b)))", re.I)
# (set E) every name of the list: "closed on thanksgiving, christmas, and new years day" (P075), "we are closed on the
# following: new year's day easter sunday memorial day ..." (P259: no separators at all), "closed christmas, easter,
# thanksgiving and bossman day" (P029)
_CLOSED_LIST = re.compile(rf"\bclosed\s*(?:on\s*)?(?:the following(?: days| holidays)?\s*)?[:\-–]?\s*"
                          rf"((?:(?:super bowl|{_HOLI})(?:\s*(?:,|&|/|\band\b)\s*|\s+)*){{2,10}})", re.I)
# (set E, P297) holiday hours by name: "christmas eve: 11 am - 10 pm christmas day: closed new year's day: 11 am - 10 pm"
_HOLI_HOURS = re.compile(rf"{_HOLI}\s*[:\-–]\s*(?:{_T}\s*(?:-|–|—|to)\s*{_T}|(closed))", re.I)
_HOURS_HEADING = re.compile(r"\b(?:holiday|special|christmas|thanksgiving|new year'?s?)\s+(?:hours|schedule)\b", re.I)
_DATE_HOURS = re.compile(rf"(?:{_HD},?\s+)?{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(20\d\d)?\s*[:\-–]?\s*"
                         rf"(?:{_T}\s*(?:-|–|—|to)\s*{_T}|(closed))", re.I)
_CLOSING_AT = re.compile(rf"{_WHEN}\s*(?:[:\-–—,]\s*)?(?:we\s+(?:are|will be)\s+)?(?:open\s+(?:until|till|til)|"
                         rf"clos(?:ing|es|e)\s+(?:at|early at)|close early at)\s+{_T}", re.I)


def _min(h, mi, ap) -> int | None:
    h, mi = int(h), int(mi or 0)
    if not 1 <= h <= 12 or mi > 59:
        return None
    return (h % 12 + (12 if ap.lower() == "p" else 0)) * 60 + mi


def _days_of(group: str) -> list[int]:
    toks = [(m.group(0), m.start(), m.end()) for m in re.finditer(_HD, group, re.I)]
    out: set[int] = set()
    for i, (t, a, b) in enumerate(toks):
        d = _DAYS[t[:3].lower()]
        if i and re.match(r"\s*(?:-|–|—|to|thru|through)\s*$", group[toks[i - 1][2]:a], re.I):
            p = _DAYS[toks[i - 1][0][:3].lower()]
            out.update((p + k) % 7 for k in range(((d - p) % 7) + 1))
        out.add(d)
    return sorted(out)


def rule_hours(text: str) -> dict | None:
    """A plain day-group rule list ("monday & tuesday : 5pm-9pm wednesday - saturday : 11am-10pm sunday : closed"):
    {dow: [[a, b]] | "closed"}, only when two or more rules sit within 300 characters of each other and no day gets
    two different readings. None otherwise. Pure."""
    t = text or ""
    rules = []
    for m in _RULE.finditer(t):
        ds = _days_of(m.group(1))
        if not ds:
            continue
        if m.group(9):
            rules.append((m.start(), ds, "closed", m.end()))
            continue
        a = _min(m.group(2), m.group(3), m.group(4))
        b = 1440 if m.group(8) and m.group(8).lower() == "midnight" else \
            None if m.group(8) else _min(m.group(5), m.group(6), m.group(7))
        if a is None or b is None:
            continue
        rules.append((m.start(), ds, [[a, b if b > a else b + 1440]], m.end()))
    # the densest cluster of rules (an hours block)
    best: list = []
    for i in range(len(rules)):
        block = [rules[i]]
        for r in rules[i + 1:]:
            if r[0] - block[-1][0] <= 300:
                block.append(r)
            else:
                break
        if len(block) > len(best):
            best = block
    if len(best) < 2 or not _hours_block(t, best[0][0]):
        return None
    out: dict = {}
    for _pos, ds, v, _end in best:
        for d in ds:
            if d in out and out[d] != v:
                return None
            out[d] = v
    # a clock range or a day name between two rules that no rule read: "t, w, th: 2pm - 12am", "thursday holiday
    # hours closed" (a holiday, not the weekday)
    unread = any(re.search(rf"{_T}\s*(?:-|–|—|to|until|till)|(?<![a-z]){_HD}(?![a-z])", t[x[3]:y[0]], re.I)
                 for x, y in zip(best, best[1:]))
    if len(out) >= 4 and not unread:
        # (set D, P070) a weekday left out of an explicit opening list is closed (2026-12-01: not when a clock range
        # between two rules went unread, "mon: closed t, w, th: 2pm - 12am fri: 2pm - 2am": those days are unknown)
        for d in range(7):
            out.setdefault(d, "closed")
    return out


MAX_DAY_SPAN = 16 * 60          # a span longer than this is a misread ("11:30pm - 9:00pm"), not opening hours
_OPEN_AT = re.compile(rf"(?<![a-z])({_HD}(?:\s*(?:-|–|—|to|thru|through|&|and|,)\s*{_HD})*)\s*[:|]?\s*"
                      rf"(?:@|at|from|opens?(?:\s+at)?)\s*{_T}", re.I)
_SEASON = re.compile(rf"\bopen\s+(?:from\s+)?{_MON}\s*(?:-|–|—|to|through|thru|until|till)\s*{_MON}", re.I)


_HOURS_HEAD = re.compile(r"\b(?:hours|open|opening|we are open|business hours)\b", re.I)
_NOT_HOURS = re.compile(r"\b(?:happy ?hours?|special|specials|brunch|lunch|kitchen|late night|reverse)\b", re.I)


def _hours_block(text: str, pos: int) -> bool:
    """Is the rule cluster starting at `pos` an opening-hours block: an "hours" / "open" word in the 120 characters
    before it, and no happy-hour, specials or meal word in the 50 just before. Pure."""
    before = text[max(0, pos - 120):pos]
    return bool(_HOURS_HEAD.search(before)) and not _NOT_HOURS.search(text[max(0, pos - 50):pos])


def open_at_hours(text: str) -> dict | None:
    """(set D, P070) an opening list that gives each day's opening time only ("tues - fri @ 5pm sat @3pm sun @ 12pm"):
    {dow: [[open, open + 12 h]] for the days it names, "closed" for the days it leaves out}, only when three or more
    rules sit within 200 characters and name four or more days. None otherwise. Pure."""
    rules = []
    for m in _OPEN_AT.finditer(text or ""):
        ds = _days_of(m.group(1))
        a = _min(m.group(2), m.group(3), m.group(4))
        if ds and a is not None:
            rules.append((m.start(), ds, a))
    best: list = []
    for i in range(len(rules)):
        block = [rules[i]]
        for r in rules[i + 1:]:
            if r[0] - block[-1][0] <= 200:
                block.append(r)
            else:
                break
        if len(block) > len(best):
            best = block
    named = {d for _p, ds, _a in best for d in ds}
    at_sign = all("@" in (text or "")[p:p + 40] for p, _ds, _a in best)     # "tues - fri @ 5pm": an opening list itself
    if len(best) < 3 or len(named) < 4 or not (at_sign or _hours_block(text or "", best[0][0])):
        return None
    out: dict = {d: "closed" for d in range(7) if d not in named}
    for _p, ds, a in best:
        for d in ds:
            if d in out and out[d] != [[a, a + 720]]:
                return None
            out[d] = [[a, a + 720]]
    return out


def season(text: str) -> list[int] | None:
    """(set D, P013, P239) the months a seasonal venue is open, from its own hours ("hours open may - november"):
    [5, 6, ..., 11], or None. Pure."""
    m = _SEASON.search(text or "")
    if not m:
        return None
    a, b = _MONTHS.index(m.group(1)[:3].lower()) + 1, _MONTHS.index(m.group(2)[:3].lower()) + 1
    months = [((a - 1 + k) % 12) + 1 for k in range(((b - a) % 12) + 1)]
    return months if len(months) < 12 else None


def page_hours(text: str, addr: str | None) -> dict | None:
    """{dow: spans | "closed"} one page states, or None. Pure."""
    from . import rank, venues
    spec, _sure = venues.hours_read(text, addr)
    out: dict = {}
    if spec:
        # (set D, P011) day by day: one malformed day ("monday 11:30pm - 9:00pm") is unknown, the rest still count
        for d in range(7):
            sp = rank._day_spans(spec, d)
            if sp is None or any(b - a > MAX_DAY_SPAN for a, b in sp):
                continue
            out[d] = [list(x) for x in sp] if sp else "closed"
    else:
        rh = rule_hours(text) or open_at_hours(text)
        if rh:
            out = dict(rh)
    for d in venues.closed_days_from_page(text):
        out[d] = "closed" if out.get(d) in (None, "closed") else "ambiguous"
    # (set F, P129) "hours m-t | closed w-th | 4pm-12am f | 4pm-2am": abbreviated day ranges, stated outright
    out.update(abbrev_hours(text))
    # (set F, P258) "sunday- thursday: 11 am - 11 pm ... monday: 6-11pm": a single-day line in an hours block beats the
    # range it sits in
    out.update(day_overrides(text))
    # (2026-12-01) "12:00 am - 8:30 pm": opening at midnight and closing that evening is a slip for noon or for the
    # opening the page states elsewhere ("open daily 11:00 am to 8:30 pm"): unknown, never open from midnight
    # (review of #100) likewise any opening before 4am that closes that afternoon or evening: The Pomeroy's "saturday -
    # sunday: 1am - 3:30pm (brunch)" is 11am
    out = {d: v for d, v in out.items() if not (isinstance(v, list) and any(a < 240 and 600 <= b < 1440 for a, b in v))}
    return out or None


_AB = {"m": 0, "mo": 0, "mon": 0, "t": 1, "tu": 1, "tue": 1, "tues": 1, "w": 2, "we": 2, "wed": 2, "th": 3, "thu": 3,
       "thur": 3, "thurs": 3, "f": 4, "fr": 4, "fri": 4, "sa": 5, "sat": 5, "su": 6, "sun": 6}
_ABD = r"(?:thurs|thur|tues|mon|tue|wed|thu|fri|sat|sun|mo|tu|we|th|fr|sa|su|m|t|w|f)"
_TM = r"(\d{1,2})(?::(\d\d))?\s?([ap])\.?m?\.?"
_ABRULE = re.compile(rf"(?<![a-z])({_ABD})(?:\s*-\s*({_ABD}))?\s*\|\s*(?:(closed)|{_TM}\s*-\s*{_TM})", re.I)


def abbrev_hours(text: str) -> dict:
    """{dow: spans | "closed"} from abbreviated day-range lines with a bar ("m-t | closed w-th | 4pm-12am f | 4pm-2am
    sat | 11am-2am sun | 11am-9pm"), only when three or more such lines sit together. Two blocks that disagree (kitchen
    hours, bar hours) keep the widest span. Pure."""
    from . import verify
    t = verify._fold(text or "")
    ms = list(_ABRULE.finditer(t))
    if len(ms) < 3:
        return {}
    got: dict = {}
    for m in ms:
        a, b = _AB[m.group(1).lower()], _AB[(m.group(2) or m.group(1)).lower()]
        days = [(a + k) % 7 for k in range(((b - a) % 7) + 1)]
        if m.group(3):
            v = "closed"
        else:
            x, y = _min(m.group(4), m.group(5), m.group(6)), _min(m.group(7), m.group(8), m.group(9))
            if x is None or y is None:
                continue
            v = [x, y if y > x else y + 1440]
        for d in days:
            got.setdefault(d, []).append(v)
    out = {}
    for d, vs in got.items():
        sp = [v for v in vs if v != "closed"]
        out[d] = "closed" if not sp else [[min(v[0] for v in sp), max(v[1] for v in sp)]]
    return out


_ONE_DAY = re.compile(rf"(?<![a-z])({_HD})\s*:\s*(\d{{1,2}})(?::(\d\d))?\s?(?:([ap])\.?m\.?)?\s*(?:-|–|to)\s*{_T}",
                      re.I)


def day_overrides(text: str) -> dict:
    """{dow: [[a, b]]} of single-day lines inside an opening-hours block ("monday: 6-11pm" after "sunday- thursday: 11
    am - 11 pm"): the day named alone wins over the range it sits in. Pure."""
    from . import verify
    t = verify._fold(text or "")
    out = {}
    for m in _ONE_DAY.finditer(t):
        if re.match(r"\s*(?:-|–|to|thru|through|&|and)\b", t[m.end(1):m.end(1) + 6]) or \
                re.search(r"(?:-|–|to|thru|through|&|and|,)\s*$", t[max(0, m.start(1) - 6):m.start(1)]):
            continue
        before = t[max(0, m.start() - 160):m.start()]
        if not re.search(r"\bhours\b", before) or _NOT_HOURS.search(before[-60:]):
            continue
        # (2026-12-01) the nearest "hours" heading is the block's: not "happy hours", "kitchen hours", "brunch hours"
        # (White Oak's "happy hours monday - wednesday: 12pm - 7pm thursday: all day friday: 12pm - 7pm" gave Friday
        # 12-7pm)
        head = list(re.finditer(r"\bhours\b", before))[-1]
        near = before[max(0, head.start() - 25):head.end() + 12]
        if _NOT_HOURS.search(near) or re.search(r"\b(?:dinner|supper)\b", near):     # "hours dinner sun: 6-9:30pm"
            continue
        # the line must follow a day-range rule of the same block (else it is an ordinary day of a list)
        if not re.search(rf"{_HD}\s*(?:-|–|to|thru|through)\s*{_HD}", before):
            continue
        y = _min(m.group(5), m.group(6), m.group(7))
        ap = m.group(4) or m.group(7)
        x = _min(m.group(2), m.group(3), ap)
        if x is None or y is None:
            continue
        if not m.group(4) and x >= y:
            x = _min(m.group(2), m.group(3), "a" if ap.lower() == "p" else "p")
        if x is None:
            continue
        out[_DAYS[m.group(1)[:3].lower()]] = [[x, y if y > x else y + 1440]]
    return out


def branch_hours(text: str) -> dict | None:
    """(set F, P058) A site printing several branches' hours ("hours mon - thu 11:30 am - 2:45 pm ... canoga park ...
    hours mon - fri 11:15 am - 2:45 pm"), for a venue with no stored address: each day from the latest opening to the
    earliest closing among the branches that give it. None unless two or more "hours" blocks read. Pure."""
    from . import verify
    t = verify._fold(text or "")
    blocks = []
    starts = [m.start() for m in re.finditer(r"\bhours\b", t)]
    for i, a0 in enumerate(starts):
        end = min(a0 + 400, starts[i + 1] if i + 1 < len(starts) else len(t))
        ph = page_hours(t[a0:end], None)       # one block: up to the next "hours"
        if ph and len(ph) >= 5 and any(v not in ("closed", "ambiguous") for v in ph.values()):
            blocks.append(ph)
    uniq = []
    for b in blocks:
        if b not in uniq:
            uniq.append(b)
    if len(uniq) < 2:
        return None
    out = {}
    for d in range(7):
        vs = [b[d] for b in uniq if d in b and b[d] not in ("ambiguous",)]
        if not vs:
            continue
        if all(v == "closed" for v in vs):
            out[d] = "closed"
            continue
        sp = [v for v in vs if v != "closed"]
        cur = [list(x) for x in sp[0]]
        for other in sp[1:]:            # the times every branch is open: latest opening, earliest closing
            cur = [[max(a, c), min(b, e)] for a, b in cur for c, e in other if min(b, e) > max(a, c)]
        if cur:
            out[d] = cur                # (no time every branch is open: unknown, never a block)
    return out or None


def unlisted_location(venue: dict, pages: list[tuple[str, str]]) -> str | None:
    """(set F, P021) The venue's own site lists its locations (a "location" word and street addresses with state and
    ZIP) and none of them is this venue's stored address (its street number printed nowhere on its pages): the first
    listed address, else None. Pure."""
    from . import verify
    key = _street_key(venue.get("addr"))
    if not key or not pages:
        return None
    num = key.split()[0]
    core = _street_core(venue.get("addr"))
    listed = []
    for _u, text in pages:
        t = verify._fold(text or "")
        if re.search(rf"(?<![\d$.:]){re.escape(num)}(?!\d)", t):
            return None
        if not re.search(r"\blocations?\b", t):
            continue
        for x in _ZIP_ADDR.finditer(t):
            if _street_core(x.group(0)) == core:
                return None
            listed.append(x.group(0))
    return listed[0][:80] if listed else None


def _street_key(addr: str | None) -> str | None:
    m = re.match(r"\s*(\d{1,6})\s+(?:[nsew]\.?\s+|north\s+|south\s+|east\s+|west\s+)?([a-z0-9]+)", (addr or "").lower())
    return f"{m.group(1)} {m.group(2)}" if m else None


def temp_closed(text: str, addr: str | None, own_page: bool = False) -> str | None:
    """The quote that marks this location temporarily closed, or None: next to its street address; on a page printing
    no other address, said of the venue itself ("we are temporarily closed", "temporarily closed for relocation");
    or, on the venue's own website page, as the status after its phone in the hours-and-location card (P215:
    "700 plaza dr, secaucus, nj 07094 201-555-0120 temporarily closed"). Not a road, patio, kitchen or delivery. Pure."""
    from . import tiers, verify
    t = verify._fold(text or "")
    ms = list(_TEMP.finditer(t))
    if not ms:
        return None
    key = _street_key(addr)
    ms = [m for m in ms if not _TEMP_OTHER.search(t[max(0, m.start() - 40):m.start()]) and
          not _TEMP_PART.match(t[m.end():m.end() + 30])]
    for m in ms:
        near = t[max(0, m.start() - 220):m.end() + 220]
        if key and key in re.sub(r"\s+", " ", near):
            return t[max(0, m.start() - 80):m.end() + 40]
    try:
        addrs = tiers.page_addrs(t)
        n_addr = len(addrs)
        if n_addr == 1 and key and key.split()[0] not in {num for num, _w in addrs}:
            n_addr = 2              # the page's one address is another location's (The Rustic's Houston page)
    except Exception:  # noqa: BLE001
        n_addr = 2
    if own_page:
        for m in ms:
            if re.search(r"\d{3}[-. )]\s?\d{3}[-.]\d{4}\s*$", t[max(0, m.start() - 25):m.start()]):
                return t[max(0, m.start() - 80):m.end() + 40]
    if n_addr <= 1:
        for m in ms:
            if _TEMP_SELF.search(t[max(0, m.start() - 20):m.start()]) or _TEMP_WHY.match(t[m.end():m.end() + 12]):
                return t[max(0, m.start() - 80):m.end() + 40]
    return None


def _date_of(m, today: date, base: int = 0) -> date | None:
    from . import ontology
    g = m.groups()
    mon, dd, sm, sd, holi = g[base], g[base + 1], g[base + 2], g[base + 3], g[base + 4]
    cands = []
    if mon:
        cands = [(_MONTHS.index(mon[:3].lower()) + 1, int(dd))]
    elif sm:
        cands = [(int(sm), int(sd))]
    elif holi:
        h = holi.lower().replace("’", "'")
        if h.startswith("easter"):
            for y in (today.year, today.year + 1):
                if -1 <= (easter(y) - today).days <= HORIZON_DAYS:
                    return easter(y)
            return None
        name = ("Thanksgiving Eve" if "thanksgiving eve" in h else "Thanksgiving" if "thanksgiving" in h else
                "Christmas Eve" if "christmas eve" in h else "Christmas" if "christmas" in h else
                "New Year's Eve" if "eve" in h and "new year" in h else "New Year's Day" if "new year" in h else
                "Independence Day" if "independence" in h or "july" in h else "Memorial Day" if "memorial" in h else
                "Labor Day" if "labor" in h else
                "Martin Luther King Jr. Day" if "king" in h or "mlk" in h else
                "Presidents' Day" if "president" in h else None)
        for y in (today.year, today.year + 1):
            for d, n in ontology.holidays(y).items():
                if n == name and -1 <= (d - today).days <= HORIZON_DAYS:
                    return d
        return None
    for mo, d in cands:
        for y in (today.year, today.year + 1):
            try:
                x = date(y, mo, d)
            except ValueError:
                return None
            if -1 <= (x - today).days <= HORIZON_DAYS:
                return x
    return None


def closures(text: str, today: date) -> list[dict]:
    """Dated closures and holiday hours a page states. Pure."""
    from . import verify
    t = verify._fold(text or "")
    out = {}
    for rx, kind in ((_CLOSED_ON, "closed"), (_WHEN_CLOSED, "closed"), (_CLOSING_AT, "close_at")):
        for m in rx.finditer(t):
            if re.match(r"\s*(?:and|&|-|–|to|through|thru)\s*\d", t[m.end():m.end() + 8]) or \
                    (kind == "closed" and re.match(r"\s*[:\-–—]?\s*\d(?!\d{3})", t[m.end():m.end() + 8])):
                continue                    # a span of dates ("closed dec 24 - jan 2"): not read here
            if re.search(r"\b(?:every|each|on)\s*$", t[max(0, m.start() - 8):m.start()]) and kind == "closed":
                continue
            d = _date_of(m, today, 0)
            if not d:
                continue
            close_at = None
            if kind == "close_at":
                g = m.groups()
                close_at = _min(g[5], g[6], g[7])
                if close_at is None:
                    continue
            prev = out.get(d.isoformat())
            if prev and prev["close_at"] is None:
                continue                    # closed all day wins
            out[d.isoformat()] = {"date": d.isoformat(), "close_at": close_at, "quote": t[m.start():m.end() + 30]}
    # "closed : super bowl, thanksgiving, christmas eve, christmas", "(closed thanksgiving and christmas day)"
    for m in _CLOSED_LIST.finditer(t):
        for h in re.finditer(_HOLI, m.group(1), re.I):
            if re.match(r"\s*[:\-–—]?\s*\d", t[m.start(1) + h.end():m.start(1) + h.end() + 8]):
                continue                    # "... new year's eve: 11 am - 11 pm": that date's own hours, not closed
            d = _date_of(_Holi(h.group(0)), today, 0)
            if d and d.isoformat() not in out:
                out[d.isoformat()] = {"date": d.isoformat(), "close_at": None, "quote": t[m.start():m.end()]}
    # special / holiday hours: "thursday, dec 24, 2026 : 11am - 3pm", "fri, dec 25, 2026: closed"; a date with its year,
    # or a date in a block headed "holiday hours" / "special hours"
    for m in _HOLI_HOURS.finditer(t):
        if not _HOURS_HEADING.search(t[max(0, m.start() - 240):m.start()]):
            continue
        d = _date_of(_Holi(m.group(1)), today, 0)
        if not d:
            continue
        if m.group(8):
            out[d.isoformat()] = {"date": d.isoformat(), "close_at": None, "quote": t[m.start():m.end()]}
            continue
        a, b = _min(m.group(2), m.group(3), m.group(4)), _min(m.group(5), m.group(6), m.group(7))
        prev = out.get(d.isoformat())
        if a is None or b is None or (prev and prev["close_at"] is None):
            continue
        out[d.isoformat()] = {"date": d.isoformat(), "close_at": b if b > a else b + 1440, "open_at": a,
                              "quote": t[m.start():m.end()]}
    for m in _DATE_HOURS.finditer(t):
        if not m.group(3) and not _HOURS_HEADING.search(t[max(0, m.start() - 160):m.start()]):
            continue
        d = None
        mo = _MONTHS.index(m.group(1)[:3].lower()) + 1
        for y in ([int(m.group(3))] if m.group(3) else [today.year, today.year + 1]):
            try:
                x = date(y, mo, int(m.group(2)))
            except ValueError:
                break
            if -1 <= (x - today).days <= HORIZON_DAYS:
                d = x
                break
        if not d:
            continue
        if m.group(10):
            out[d.isoformat()] = {"date": d.isoformat(), "close_at": None, "quote": t[m.start():m.end()]}
            continue
        a, b = _min(m.group(4), m.group(5), m.group(6)), _min(m.group(7), m.group(8), m.group(9))
        if a is None or b is None:
            continue
        prev = out.get(d.isoformat())
        if prev and prev["close_at"] is None:
            continue
        out[d.isoformat()] = {"date": d.isoformat(), "close_at": b if b > a else b + 1440, "open_at": a,
                              "quote": t[m.start():m.end()]}
    return sorted(out.values(), key=lambda x: x["date"])


class _Holi:
    """A match-like holder of one holiday name, for _date_of."""
    def __init__(self, name):
        self._g = (None, None, None, None, name)

    def groups(self):
        return self._g


def _host(u: str | None) -> str:
    h = (urlparse(u or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def facts(venue: dict, pages: list[tuple[str, str]], today: date) -> dict:
    """The facts of one venue from its own stored pages [(url, text)]. Pure."""
    hours: dict = {}
    src = {}
    tc, cl, seas, weather, ex, hol = None, {}, None, False, set(), False
    for url, text in pages:
        seas = seas or season(text)
        weather = weather or bool(re.search(r"\bhours?\b[^|]{0,30}\bweather[- ]permitting\b|\bweather[- ]permitting\b"
                                            r"[^|]{0,30}\b(?:hours|open)\b", text or "", re.I))
        # (set E, P075) "hours open everyday except holidays", "closed on major holidays": no "on" on a holiday
        hol = hol or bool(_HOLI_CLOSED.search(text or ""))
        ph = (branch_hours(text) if not venue.get("addr") else None) or page_hours(text, venue.get("addr"))
        for d, v in (ph or {}).items():
            if d not in hours:
                hours[d], src[d] = v, url
            elif hours[d] != v:
                hours[d] = "ambiguous"
        if not tc:
            q = temp_closed(text, venue.get("addr"), own_page=bool(venue.get("website")) and
                            url.rstrip("/").split("://")[-1].lstrip("w.") == str(venue["website"]).rstrip("/").split("://")[-1].lstrip("w."))
            if q:
                tc = {"url": url, "quote": q[:240]}
        for c in closures(text, today):
            prev = cl.get(c["date"])
            if not prev or (prev["close_at"] is not None and c["close_at"] is None):
                cl[c["date"]] = {**c, "url": url}
        ex.update(promo_excluded(text, today))
    return {"hours": {str(d): v for d, v in sorted(hours.items())} or None, "temp_closed": tc,
            "closures": sorted(cl.values(), key=lambda x: x["date"]), "season": seas, "weather": weather,
            "excluded": sorted(ex), "holidays_closed": hol, "unlisted": unlisted_location(venue, pages)}


_HOLI_CLOSED = re.compile(r"\b(?:open|hours)\b[^.|]{0,40}\bexcept (?:on )?(?:major |most |all )?holidays\b|"
                          r"\bclosed (?:on )?(?:all |most |major |federal )?holidays\b", re.I)


# (set E, P203) a venue-wide exclusion on any of its own pages: "promos not available on new year's eve or valentine's
# day" (Lala's menu page), "specials not valid on christmas eve": every offer of the venue
_PROMO = r"\b(?:promos?|promotions?|specials?|happy hours?|deals?|offers?|discounts?)\b"


def promo_excluded(text: str, today: date) -> set[str]:
    """The dates a page excludes every offer of the venue on. Pure."""
    from . import verify
    t = verify._fold(text or "")
    out: set[str] = set()
    for m in _EXCL.finditer(t):
        if not re.search(_PROMO + r"[^.|;]{0,25}$", t[max(0, m.start() - 40):m.start()]):
            continue
        for nm in re.finditer(_NAMED, m.group(1), re.I):
            d = _named_date(nm.group(0), today)
            if d:
                out.add(d.isoformat())
    return out


# ---------------------------------------------------------------- what the row's own offer text says (set D)

RMETA = "rfacts:"
_ORD = r"(?:first|second|third|fourth|fifth|last|1st|2nd|3rd|4th|5th)"
ORDINAL = re.compile(rf"\b(?:every|each|on\s+the|on|the)?\s*({_ORD}(?:\s*(?:and|&|,|/)\s*{_ORD})*)\s+({_HD})"
                     rf"(?:\s+of\s+(?:the|each|every)\s+month)?", re.I)
SOFT = re.compile(r"\b(weather permitting|weather-permitting|seasonally|seasonal (?:hours|only|event|offer|special|happy hour)|"
                  r"(?:offer|special|deal|event|happy hour) is seasonal|summer only|summer (?:hours|season|months)|"
                  r"enjoy the summer|during (?:the )?summer|blackout (?:days?|dates?)|special days|"
                  r"subject to availability)\b", re.I)
_NAMED = rf"(?:{_HOLI}|valentine'?s(?: day)?|super bowl(?: sunday)?|mother'?s day|father'?s day|st\.? patrick'?s(?: day)?|" \
         rf"halloween|{_MON}\s+\d{{1,2}}(?:st|nd|rd|th)?)"
_EXCL = re.compile(rf"\bnot (?:available|valid|offered|served)\s+(?:on\s+)?({_NAMED}(?:\s*(?:,|or|and|&)\s*{_NAMED})*)", re.I)
_HOLI_SEASON = re.compile(r"\b(?:holiday (?:season|hours|schedule)|during the holidays|over the holidays)\b[^|]{0,240}?"
                          r"\b(?:may not|might not|not be available|unavailable|subject to change|may vary|may be affected|"
                          r"not offered|will not be)", re.I)
_HH_LINE = re.compile(r"\bhappy\s*hours?\b", re.I)


def _named_date(name: str, today: date) -> date | None:
    from . import ontology
    n = name.lower().replace("’", "'")
    fixed = {"valentine": (2, 14), "st. patrick": (3, 17), "st patrick": (3, 17), "halloween": (10, 31)}
    for k, (mo, dd) in fixed.items():
        if n.startswith(k):
            for y in (today.year, today.year + 1):
                x = date(y, mo, dd)
                if -1 <= (x - today).days <= 366:
                    return x
    m = re.match(rf"{_MON}\s+(\d{{1,2}})", n)
    if m:
        mo = _MONTHS.index(m.group(1)[:3]) + 1
        for y in (today.year, today.year + 1):
            try:
                x = date(y, mo, int(m.group(2)))
            except ValueError:
                return None
            if -1 <= (x - today).days <= 366:
                return x
        return None
    if n.startswith(("mother", "father", "super bowl")):
        return None                 # moving dates the ontology does not hold: not read
    return _date_of(_Holi(n), today, 0)


def _context(text: str, quotes: list[str], reach: int) -> list[str]:
    """The cited page's text around each of the row's quote lines (folded), `reach` characters each side."""
    from . import verify
    t = verify._fold(text or "")
    out = []
    for q in quotes or []:
        f = verify._fold(q)[:60]
        i = t.find(f) if len(f) >= 12 else -1
        if i >= 0:
            out.append(t[max(0, i - reach):i + len(f) + reach])
    return out


# (set E) an offer the venue says it may pause on holidays, in words with no dates: "happy hour may be paused on
# holidays, select matches, and special events" (P115), "promotion not valid during holidays" (P263), "pricing and
# availability is subject to change upon special events and holidays" (P287)
_VAGUE_HOLI = re.compile(r"\b(?:paused|suspended|not (?:valid|available|offered|served)|unavailable|subject to change|"
                         r"may (?:vary|change|not (?:be available|apply|run))|excluded|exclude[sd]?|blackout)\b"
                         r"[^.|]{0,60}?\bholidays?\b|\bholidays?\b[^.|]{0,30}\b(?:excluded|not included|may vary|"
                         r"subject to change|paused)\b", re.I)
_EVENTS = re.compile(r"\b(?:special events?|events?|matches|games?|game ?days?|private parties)\b", re.I)
# (set E, P129) an event held once a month, stored as a plain weekday: "a monthly complimentary cocktail hour"
MONTHLY = re.compile(r"\b(?:monthly|once a month|every month|each month|one (?:\w+ )?a month)\b"
                     r"(?!\s+(?:specials?|menus?|features?|rotating|newsletter|wine club|membership|subscription|"
                     r"drink|cocktail of|beer of|rotation|changing))", re.I)
# (set E, P079, P129) conditions on who gets it: an RSVP, while supplies last, the first N guests
LIMITED = re.compile(r"\b(rsvp (?:required|at|to|through|by|now|here|for)|rsvp'?d? only|reservations? required|"
                     r"(?:rewards?|loyalty) members? only|members only|wine club members|"
                     r"while supplies last|limited to (?:the )?first \d+|first \d+ (?:guests|people|customers|tables))\b",
                     re.I)
# (set E, P058, P093) a dated programme or season the row's dates may not hold: "houston restaurant weeks ... available
# august 1", "summer menu", "through labor day"
PROGRAMME = re.compile(rf"\b(restaurant weeks?|dine ?out [a-z]+ week|(?:summer|fall|autumn|winter|spring) (?:menu|special|"
                       rf"specials|series|hours|only|edition|season)|(?:through|thru|until|till) labor day|"
                       rf"(?:available|starting|starts|begins|beginning|from|launching) {_MON} \d{{1,2}}(?:st|nd|rd|th)?)"
                       rf"\b", re.I)
# (set E, P014, P059, P144, P262) a page for several locations: the offer stated for others than this venue
# (not "please, select a location number of people": a booking widget; not "find a location", "our locations": the
# navigation of every chain site)
_MULTI = re.compile(r"\b(?:showing menu for|view the restaurant)\b", re.I)


def branch_doubt(cited_text: str | None, quotes: list[str], venue: dict | None) -> str | None:
    """(set E, P014, P059, P144, P262) The row's offer sits on a page for other locations and this venue's own location
    is not named beside it: the reason, else None. A doubt when the page says "showing menu for <a location>" or "view
    the restaurant" (a district directory); or, on a page that is not the venue's own branch page, when the page
    prints another location's street address (with a street type, its state and ZIP, on a street other than this
    venue's) and either never prints this venue's street number, names the other location in the cited page's path
    ("/secaucus-nj-menu/"), or names the other street beside the offer (within 400 characters) and not this one. The
    venue: {addr, name, website, cited}. Pure."""
    from . import verify
    t = verify._fold(cited_text or "")
    if not t or not quotes:
        return None
    pos = []
    for q in quotes:
        f = verify._fold(q)[:60]
        i = t.find(f) if len(f) >= 12 else -1
        if i >= 0:
            pos.append(i)
    if not pos:
        return None
    m = _MULTI.search(t)
    if m:
        return t[max(0, m.start() - 40):m.end() + 40]
    web, cited = str((venue or {}).get("website") or ""), str((venue or {}).get("cited") or "")
    if web and cited and _host(web) == _host(cited):
        wp = (urlparse(web).path or "/").rstrip("/")
        if wp and (urlparse(cited).path or "/").rstrip("/").startswith(wp):
            return None                         # the venue's own branch page (/locations/montrose/, /nomad)
    addr = str((venue or {}).get("addr") or "")
    key = _street_key(addr)
    num = key.split()[0] if key else None
    if not num:
        return None
    own_core = _street_core(addr)
    name_words = set(re.findall(r"[a-z]+", str((venue or {}).get("name") or "").lower()))
    own_at = [x.start() for x in re.finditer(rf"(?<![\d$.:]){re.escape(num)}(?!\d)", t)]
    # other locations: only addresses printed with a street type, a state and a ZIP ("609 n la brea ave los angeles,
    # ca 90036"), never a menu line ("16 negroni st.", "2 eggs your way"), on a street other than this venue's
    others = {}
    for x in _ZIP_ADDR.finditer(t):
        if x.group(1) == num or _street_core(x.group(0)) == own_core:
            continue
        words = re.sub(r"\s+", " ", x.group(2)).strip()
        others[x.group(1)] = (x.start(), words, x.group(0))
    if not others:
        return None
    if not own_at:
        p = next(iter(others.values()))
        return f"another location's address on the page, not this one's: {p[2][:60]}"
    path = (urlparse(cited).path or "").lower()
    for _a, words, full in others.values():
        city = re.search(r"\b(?:st|street|ave|avenue|blvd|boulevard|rd|road|dr|drive|fwy|freeway|hwy|highway|way|pkwy|"
                         r"parkway)\b\.?,?\s+([a-z][a-z ]{2,24}?),?\s+[a-z]{2}\.?,?\s+\d{5}\b", full)
        for w in ([city.group(1).strip()] if city else []) + [words]:
            slug = w.replace(" ", "-")
            if len(slug) >= 5 and slug in path and not set(w.split()) & name_words and w not in addr.lower():
                return f"the cited page's path names another location: {slug}"
    own_st = key.split()[1]
    for i in pos:
        near = t[max(0, i - 400):i + 400]
        hit = [s for _a, s, _f in others.values() if s and len(s) >= 4 and not set(s.split()) & name_words and
               re.search(rf"\b{re.escape(s)}\b", near)]
        if hit and not re.search(rf"\b{re.escape(own_st)}\b", near) and \
                not re.search(rf"(?<![\d$.:]){re.escape(num)}(?!\d)", near):
            return f"another location named beside the offer: {hit[0]}"
    return None


_DIRS = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west", "northeast", "northwest",
         "southeast", "southwest"}


def _street_core(addr: str | None) -> str | None:
    """The first word of the street name, number and directions dropped: "142 Southeast 1st Avenue" and "190 se 1st
    ave" are both "1st". Pure."""
    toks = re.findall(r"[a-z0-9']+", (addr or "").lower())
    if not toks or not toks[0].isdigit():
        return None
    for w in toks[1:]:
        if w not in _DIRS:
            return w
    return None


# a street address with a street type, a state and a ZIP: number, street words (group 2: the first one or two words
# of the street name, directions dropped), a street type, then within 50 characters a two-letter state and a ZIP
_ZIP_ADDR = re.compile(r"(?<![$\d.,:_/-])\b(\d{1,6})\s+(?:[nsew]{1,2}\.?\s+|north\s+|south\s+|east\s+|west\s+)?"
                       r"([a-z0-9][a-z0-9'.]*(?:\s+[a-z][a-z'.]+)?)\s+(?:st|street|ave|avenue|blvd|boulevard|rd|road|dr|"
                       r"drive|fwy|freeway|hwy|highway|way|pl|place|ln|lane|pkwy|parkway|ct|court|sq|square|ter|terrace|"
                       r"cir|circle|trl|trail|plaza|pike|expy|expressway)\b\.?[^|$]{0,50}?,?\s+[a-z]{2}\.?,?\s+\d{5}\b",
                       re.I)



def _implied_end(text: str, today: date) -> date | None:
    """An end the quote implies: "through labor day" (this year's Labor Day). Pure. (Moved here from derived_holds.py,
    removed 2026-12-08.)"""
    from . import ontology
    if re.search(r"\b(?:through|thru|until|till)\s+labor day\b", text, re.I):
        for d, n in ontology.holidays(today.year).items():
            if n == "Labor Day":
                return d
    return None


def row_facts(row: dict, quotes: list[str], cited_text: str | None, today: date, venue: dict | None = None) -> dict:
    """What the row's own offer text says that limits "on" (set D of the stated-window read). Read from its title,
    summary and quote lines, and the cited page's text around its quote lines:
      ordinal       "every third thursday", "second and fourth sunday" (P133, P179, P120)
      soft          "weather permitting", "summer", "blackout days", "special days", "subject to availability" (P047,
                    P063, P121, P284)
      excluded      dates the offer is not available on ("not available on new year's eve or valentine's day", P096)
      holiday_season  a notice that the offer may not run over the holiday season (P178)
      happy_hours   for a happy hour, every happy-hour window the cited page states (P019): the wording says "on" only
                    where the row's window and each overlapping one agree
    Pure."""
    from . import discover, rank, verify
    own = " | ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + list(quotes or []))
    near = _context(cited_text or "", quotes, 160)
    wide = _context(cited_text or "", quotes, 320)
    out: dict = {}
    for t in [verify._fold(own)] + near:
        m = ORDINAL.search(t)
        if m and not re.search(r"\b(?:floor|location|course|round|place|time|visit|year)\b",
                               t[m.end():m.end() + 12]):
            out["ordinal"] = f"{m.group(1)} {m.group(2)}".strip()
            break
    for t in [verify._fold(own)] + near:
        m = SOFT.search(t)
        if m:
            out["soft"] = m.group(1).lower()
            break
    ex = set()
    for t in [verify._fold(own)] + wide:
        for m in _EXCL.finditer(t):
            for nm in re.finditer(_NAMED, m.group(1), re.I):
                d = _named_date(nm.group(0), today)
                if d:
                    ex.add(d.isoformat())
    if ex:
        out["excluded"] = sorted(ex)
    # (set E) on the offer's own words or its section of the page (the 200 characters around its quote lines)
    sect = [verify._fold(own)] + _context(cited_text or "", quotes, 200)
    for t in sect:
        m = _VAGUE_HOLI.search(t)
        if m:
            span = t[max(0, m.start() - 60):m.end() + 60]
            out["holidays"] = "holidays and special events" if _EVENTS.search(span) else "holidays"
            break
    if (row.get("days") is None or row.get("days")) and not row.get("valid_to"):
        for t in [verify._fold(own)] + _context(cited_text or "", quotes, 80):
            if MONTHLY.search(t):
                out["monthly"] = True
                break
    for t in [verify._fold(own)] + near:
        m = LIMITED.search(t)
        if m:
            out["limited"] = m.group(1).lower()
            break
    for t in [verify._fold(own)] + near:
        m = PROGRAMME.search(t)
        if m:
            out["programme"] = m.group(1).lower()
            ie = _implied_end(t, today)
            if ie:
                out["programme_end"] = ie.isoformat()
            break
    if venue is not None:
        b = branch_doubt(cited_text, quotes, venue)
        if b:
            out["branch"] = b[:160]
    page = verify._fold(cited_text or "")
    hs = _HOLI_SEASON.search(page)
    if hs:
        y = today.year if today.month >= 6 else today.year - 1
        out["holiday_season"] = [f"{y}-11-20", f"{y + 1}-01-04"]
    if rank.own_happy_hour(row) and page:
        wins = []
        for m in _HH_LINE.finditer(page):
            seg = page[m.end():m.end() + 70]
            first = rank._TS_RANGE.search(seg)
            if not first:
                continue
            seg = seg[:first.end()]             # the line's own days and its first clock range only
            d, sp, _ = rank.text_schedule(seg)
            full = [x for x in sp if x[1] is not None]
            if len(full) == 1:
                wins.append({"days": list(d) if d else None, "start": full[0][0], "end": full[0][1]})
        uniq = []
        for w in wins:
            if w not in uniq:
                uniq.append(w)
        if uniq:
            out["happy_hours"] = uniq[:6]
    return out


# ---------------------------------------------------------------- the job (store only)

def _pages(con, st, vid: str, website: str | None) -> list[tuple[str, str]]:
    """The venue's own stored pages: every page of its record whose host is its website's (or, with no website, the
    pages its rows cite)."""
    out = []
    own = _host(website)
    # (set E, P110) and the hosts its own page-set rows cite: The Neighborly's map website is another domain than the
    # site its page set reads ("*closed thanksgiving and christmas day" was on that site only)
    cited = {_host(u[len("pageset:"):]) for (u,) in con.execute(
        "SELECT found_by FROM deals WHERE venue_id=? AND scope='venue' AND status='active' AND found_by LIKE 'pageset:%'",
        (vid,))}
    for u in st.venue_pages(vid):
        h = _host(u)
        if own and h != own and not h.endswith("." + own) and h not in cited:
            continue
        pt = st.page_text(u)
        if pt:
            out.append((u, pt["text"]))
    return out


def plan(con, today: date | None = None, venue_ids: list[str] | None = None) -> list[dict]:
    """The facts of every venue with an active stated or confirmed row (or the given venues). Reads only."""
    from . import eval_gate as G
    today = today or datetime.now(timezone.utc).date()
    st = G.Store(con, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    vids = venue_ids or sorted({v for (v,) in con.execute("SELECT DISTINCT venue_id FROM deals WHERE scope='venue' AND "
                                                          "status='active' AND venue_id IS NOT NULL")})
    out = []
    for vid in vids:
        v = con.execute("SELECT venue_id, name, addr, website, opening_hours FROM venues WHERE venue_id=?",
                        (vid,)).fetchone()
        if not v:
            continue
        f = facts(dict(v), _pages(con, st, vid, v["website"]), today)
        rf = {}
        for r in con.execute("SELECT deal_id, title, summary, items, deal_type FROM deals WHERE venue_id=? AND "
                             "scope='venue' AND status='active' AND found_by NOT LIKE 'rolling:%'", (vid,)):
            t = st.terms(r["deal_id"])
            if not t:
                continue
            pg = st.page_text(t["cited"][0]) if t["cited"] else None
            tg = {}
            for x in con.execute("SELECT dim, value FROM tags WHERE deal_id=?", (r["deal_id"],)):
                tg.setdefault(x[0], []).append(x[1])
            x = row_facts({**dict(r), "tags": tg}, [q["quote"] for q in t["terms"]["quotes"] if q.get("quote")],
                          pg["text"] if pg else None, today,
                          venue={**dict(v), "cited": t["cited"][0] if t["cited"] else None})
            if x:
                rf[r["deal_id"]] = x
        if f["hours"] or f["temp_closed"] or f["closures"] or f.get("season") or f.get("weather") or \
                f.get("excluded") or f.get("holidays_closed") or f.get("unlisted") or rf:
            out.append({"venue_id": vid, "name": v["name"], "opening_hours": v["opening_hours"], "facts": f,
                        "row_facts": rf})
    return out


def run(con, mode: str, log: str | None = None, today: date | None = None) -> dict:
    from collections import Counter
    from . import store
    if mode == "undo":
        if not log or not os.path.exists(log):
            raise SystemExit(f"refused: --undo needs the --log of the --apply run ({log!r} not found)")
        n = 0
        for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
            if e.get("kind") != "apply":
                continue
            k = e.get("key") or (META + e["venue_id"])
            if e["before"] is None:
                con.execute("DELETE FROM meta WHERE k=?", (k,))
            else:
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, e["before"]))
            n += 1
        con.commit()
        return {"mode": "undo", "undone": n}
    rows = plan(con, today)
    c = Counter()
    for r in rows:
        f = r["facts"]
        c["venues_with_facts"] += 1
        c["with_page_hours"] += bool(f["hours"])
        c["with_closed_weekday"] += bool(f["hours"] and any(v == "closed" for v in f["hours"].values()))
        c["with_ambiguous_day"] += bool(f["hours"] and any(v == "ambiguous" for v in f["hours"].values()))
        c["temporarily_closed"] += bool(f["temp_closed"])
        c["with_dated_closures"] += bool(f["closures"])
        c["seasonal"] += bool(f.get("season"))
        c["weather_permitting"] += bool(f.get("weather"))
        c["venue_wide_excluded_dates"] += bool(f.get("excluded"))
        c["holidays_closed"] += bool(f.get("holidays_closed"))
        c["location_not_listed"] += bool(f.get("unlisted"))
        for x in r.get("row_facts", {}).values():
            for kk in ("ordinal", "soft", "excluded", "holiday_season", "happy_hours", "holidays", "monthly", "limited",
                       "programme", "branch"):
                c[f"rows_{kk}"] += kk in x
    out = {"mode": mode, **c, "sample": rows[:15]}
    out["rows"] = rows
    if mode != "apply":
        return out
    if not log:
        raise SystemExit("refused: --apply needs --log (the undo reads it)")
    with open(log, "a") as fh:
        for r in rows:
            k = META + r["venue_id"]
            prev = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            val = json.dumps({**r["facts"], "at": store.now_iso()})
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, val))
            fh.write(json.dumps({"kind": "apply", "venue_id": r["venue_id"], "key": k, "before": prev[0] if prev else None,
                                 "after": val}) + "\n")
            for did, x in (r.get("row_facts") or {}).items():
                k2 = RMETA + did
                prev2 = con.execute("SELECT v FROM meta WHERE k=?", (k2,)).fetchone()
                v2 = json.dumps({**x, "at": store.now_iso()})
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k2, v2))
                fh.write(json.dumps({"kind": "apply", "venue_id": r["venue_id"], "key": k2,
                                     "before": prev2[0] if prev2 else None, "after": v2}) + "\n")
    con.commit()
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("venue-facts", help="(2026-11-30, atlas/venue_facts.py) what each venue's own stored pages say "
                                           "about its opening hours, a temporary closure and dated closures, for the "
                                           "site-listed wording's 'on' guard (meta vfacts:); store-only")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None)
    x.add_argument("--report", default=None)
    x.add_argument("--no-backup", action="store_true")


def cli(a) -> int:
    from . import store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode in ("apply", "undo") and not a.no_backup:
        from .jobs import backup_db
        print(json.dumps({"backup": backup_db()}))
    r = run(con, mode, log=a.log)
    if a.report:
        open(a.report, "w").write(json.dumps(r, indent=1, default=str))
    print(json.dumps({k: v for k, v in r.items() if k not in ("rows", "sample")}, indent=1, default=str))
    return 0
