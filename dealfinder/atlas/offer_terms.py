"""Offer terms the page states at the write point: one-date events, weekday terms and the pickup / online channel
(2026-12-06; docs/DECISIONS.md "Dated, weekday and channel terms at the write point (terms2)").

The 12-06 gate's served rows judged terms_wrong held 6 one-date / one-event / weekend-only offers stored as standing or
on the wrong days and 5 pickup- or online-only offers stored in store or `any`. None was caught by the guards already
in place: row_terms (#93: channel only from the row's own online / app words; "carry-out only" read as in store),
window_fixes C42 (`calendar_date`, `dates_of`: store-only `jobs window-fixes`, and a date only when a
"<month> <day>" stands in the row's own lines). Each rule here is pure,
runs at the write point (writer.write_local, every venue row but the rolling parser's) and as the store-only job
`jobs offer-terms` (dry run by default; --apply --log F; --undo --log F):

  pickup     channel `pickup` when the offer's own lines (its quote, title or summary) say pick-up / carry-out /
             take-out ONLY ("pick up/carry out only", "for pick-up orders only"), or the heading of the specials
             section it stands in does ("specials pick up only", "specials call to order *pick up only*"; up to
             SECTION_MAX characters, no other section between); never when its own lines name dine-in, delivery or in
             store, or negate the pickup words. (A "takeout only." line just above the quote was tried and dropped:
             it is usually the previous offer's fine print.)
  online     channel `online` when the offer is a coupon of an online-ordering page ("specials & coupons" on
             smorefood's /order-online/, "$30.00 needed") or its quote redeems a code "at checkout" beside "order
             now / online" with no in-person words
  holiday    a row whose own title or summary names one holiday or annual event (Father's Day, Día de los Muertos,
             ...) with no recurrence word and no stored dates: valid_from = valid_to = that day. The day is the most
             recent one when it fell at most HOLIDAY_PAST_D days before the page was read (an event the page still
             shows after it: the date is past, so rank hides the row and the morning's expiry ends it), else the next
             one
  over       the offer's own quoted line says when it is over: "today only", "this week only", "this summer", "till
             labor day", "2nd monday in july". That date is its end (over_of). A relative one counts from the day we
             FIRST read the line. (A date in the title alone is no end: 8 of 11 past ones were weekly deals the page lists
             again under their next date)
  calendar   a vendor week calendar ("sunday december 6th ... bottomless mimosas $25", the format rolling.HEAD reads)
             on any stored page of the row's site that lists the row's whole quote: the row's days are the weekdays of
             the headings it stands under, when it stores no days and its own title / summary name no weekday
  weekend    a brunch row with no days whose quote follows "weekend" / "saturday & sunday" (no other weekday, no
             "daily") within WEEKEND_BEFORE characters: days Sat, Sun
  dish_day   a weekday named only inside a dish in the title ("sunday roast") is dropped from the row's days when the
             rest of the title states others ("Saturdays")

The write point is on by default since 2026-12-08 (the morning job had run with it; ATLAS_OFFER_TERMS=0 turns it
off); the job runs only when asked. No fetch, no model."""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
from datetime import date, datetime, timedelta, timezone

SOURCE = "offer-terms"
STATUS = "repaired"
KINDS = ("pickup", "online", "holiday", "over", "calendar", "weekend", "dish_day")
WEEKEND_BEFORE = 600        # "weekend brunch" this close above a brunch row's quote
HOLIDAY_PAST_D = 45         # a holiday at most this many days before the page was read: the event the page still shows

_WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WD_RX = re.compile(r"\b(mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?s?\b")
_WD_FULL = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b")


def on() -> bool:
    """ATLAS_OFFER_TERMS: the write point, on by default since 2026-12-08 (adopted by the owner and run by the morning
    job since 12-07, though its registered read of 12-06 missed its bar; docs/DECISIONS.md). `0` turns it off."""
    return _switch("ATLAS_OFFER_TERMS")


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _fold(s: str | None) -> str:
    from . import verify
    return verify._fold(s or "")


def _page(t: str | None) -> str:
    from . import row_terms
    return row_terms._text(t) if t else ""


def _spans(t: str, q: str | None) -> list[tuple[int, int]]:
    from . import row_terms
    return row_terms._spans_all(t, q, cap=6) if t and q else []


def _wd(token: str) -> int | None:
    t = token.lower()[:3]
    return {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}.get(t)


# ------------------------------------------------------------------------------------------------ channel
_PU = r"(?:pick[- ]?ups?|carry[- ]?outs?|take[- ]?outs?|to[- ]go)"
PICKUP_ONLY = re.compile(
    rf"\b{_PU}(?:\s*(?:/|or|and|&|,)\s*{_PU})*\s+(?:orders?\s+)?only\b(?!\s+(?:one|1|two|2|once)\b)|"
    rf"\b(?:only|exclusively)\s+(?:available\s+)?(?:for|on|with)\s+{_PU}(?:\s+orders?)?\b|"
    rf"\bfor\s+{_PU}(?:\s+orders?)?\s+only\b|\bvalid\s+(?:for|on)\s+{_PU}\s+orders?\s+only\b", re.I)
SECTION_MAX = 3000          # a "specials pick up only" section heading covers the lines under it this far down
_SECTION_PU = re.compile(rf"\bspecials\s+(?:[a-z*]+\s+){{0,3}}?\*?{_PU}(?:\s*(?:/|or|and|&)\s*{_PU})*\s+only\b|"
                         rf"\b{_PU}(?:\s*(?:/|or|and|&)\s*{_PU})*\s+only\s+(?:[a-z]+\s+){{0,2}}specials\b", re.I)
_PU_NOT = re.compile(rf"\b(?:not|no|excludes?|excluding)\s+(?:valid\s+|available\s+|good\s+)?(?:for\s+|on\s+|with\s+)?"
                     rf"{_PU}\b|(?<!not valid for )(?<!not available for )(?<!no )\bdine[- ]?in\b|\bdelivery\b|"
                     rf"\bin[- ]?(?:store|house|person)\b|\bat the bar\b", re.I)
# an online-ordering platform's order page (the coupons it lists are redeemed in its checkout)
_ORDER_PAGE = re.compile(r"smorefood\.com/order-online/|beyondmenu\.com/|menufy\.com/|chownow\.com/order/|"
                         r"order\.online/|toasttab\.com/(?:local/order|online)/|slicelife\.com/|ordering\.app/|"
                         r"/order-online(?:/|$)|/online-ordering(?:/|$)", re.I)
_COUPON_BLOCK = re.compile(r"\bspecials\s*&\s*coupons\b|\bcoupons\b", re.I)
_NEEDED = re.compile(r"\$\s?\d+(?:\.\d\d)?\s+needed\b", re.I)
_CHECKOUT = re.compile(r"\b(?:code|coupon)\b[^.|]{0,40}\bat (?:the )?checkout\b|\bat (?:the )?checkout\b[^.|]{0,30}"
                       r"\b(?:code|coupon)\b", re.I)
_ORDER_NOW = re.compile(r"\border (?:now|online|here|today)\b|\bonline\b", re.I)
_IN_PERSON = re.compile(r"\b(?:dine[- ]?in|in[- ]?(?:store|house|person|restaurant)|at the (?:bar|counter|register)|"
                        r"present|show (?:this|the|your)|mention)\b", re.I)


def pickup_of(row: dict, quotes: list[str], page_text: str | None) -> str | None:
    """Why the offer is pickup-only (its own lines, or its specials section's heading), else None. Pure."""
    own = " | ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + [q for q in quotes or [] if q])
    own_f = _fold(own)
    if _PU_NOT.search(own_f):
        return None             # (dine-in / delivery / in store named in its own lines, or the pickup words negated)
    m = PICKUP_ONLY.search(own_f)
    if m:
        return f"pickup only: {m.group(0)!r} (its own lines)"
    t = _page(page_text)
    if not t:
        return None
    for q in quotes or []:
        for a, _b in _spans(t, q):
            # the heading of the whole specials section ("specials pick up only pizza specials ..."): it covers every
            # line under it up to the next section heading (another "specials" / "menu" word) or SECTION_MAX
            above = t[max(0, a - SECTION_MAX):a]
            hs = list(_SECTION_PU.finditer(above))
            if not hs:
                continue
            between = above[hs[-1].end() + 30:]
            if re.search(r"\bspecials?\b|\bmenu\b|\bhappy hour\b", between) or _PU_NOT.search(between):
                continue
            return f"pickup only: the section heading {hs[-1].group(0)!r} above its lines"
    return None


def online_of(row: dict, quotes: list[str], page_text: str | None, urls: list[str]) -> str | None:
    """Why the offer is online-only (an online-ordering page's coupon; a code redeemed at checkout), else None. Pure."""
    own = _fold(" | ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + [q for q in quotes or [] if q]))
    if _IN_PERSON.search(own):
        return None
    if any(_ORDER_PAGE.search(u or "") for u in urls or []):
        t = _page(page_text)
        for q in quotes or []:
            for a, b in _spans(t, q):
                if _NEEDED.search(t[a:b + 40]) or _COUPON_BLOCK.search(t[max(0, a - 400):a]):
                    return "online: a coupon of the online-ordering page it cites"
    m = _CHECKOUT.search(own)
    if m and _ORDER_NOW.search(own):
        return f"online: {m.group(0)!r} with an order-online link"
    return None


# ------------------------------------------------------------------------------------------------ dates
def _nth(y: int, m: int, wd: int, n: int) -> date:
    if n > 0:
        d = date(y, m, 1)
        d += timedelta(days=(wd - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - wd) % 7)


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    mo = (h + l_ - 7 * m + 114) // 31
    return date(y, mo, (h + l_ - 7 * m + 114) % 31 + 1)


# (name, words, the day in year y). Annual days only; a season, week or month of one is not a date.
HOLIDAYS = (
    ("new year's eve", r"new year'?s eve|\bnye\b", lambda y: date(y, 12, 31)),
    ("new year's day", r"new year'?s day", lambda y: date(y, 1, 1)),
    ("valentine's day", r"valentine'?s day|\bvalentine'?s\b(?! (?:week|weekend|month|season))", lambda y: date(y, 2, 14)),
    ("st. patrick's day", r"st\.? patrick'?s day|saint patrick'?s day|st\.? patty'?s day", lambda y: date(y, 3, 17)),
    ("cinco de mayo", r"cinco de mayo", lambda y: date(y, 5, 5)),
    ("mother's day", r"mother'?s day", lambda y: _nth(y, 5, 6, 2)),
    ("memorial day", r"memorial day", lambda y: _nth(y, 5, 0, -1)),
    ("father's day", r"father'?s day", lambda y: _nth(y, 6, 6, 3)),
    ("independence day", r"fourth of july|4th of july|independence day|july 4th", lambda y: date(y, 7, 4)),
    ("labor day", r"labor day", lambda y: _nth(y, 9, 0, 1)),
    ("halloween", r"halloween", lambda y: date(y, 10, 31)),
    ("día de los muertos", r"d[ií]a de (?:los )?muertos|day of the dead", lambda y: date(y, 11, 2)),
    ("veterans day", r"veterans'? day", lambda y: date(y, 11, 11)),
    ("thanksgiving", r"thanksgiving(?: day)?(?! (?:week|weekend|season|leftovers?))", lambda y: _nth(y, 11, 3, 4)),
    ("black friday", r"black friday", lambda y: _nth(y, 11, 3, 4) + timedelta(days=1)),
    ("christmas eve", r"christmas eve", lambda y: date(y, 12, 24)),
    # (review of terms2) only "christmas day" / "on christmas": a bare "christmas" names seasonal items ("christmas
    # cocktail pop-up", "christmas lasagna"), not the day
    ("christmas day", r"christmas day|on christmas(?! eve)", lambda y: date(y, 12, 25)),
    ("easter", r"easter(?: sunday)?(?! (?:week|weekend|season|egg hunt))", _easter),
)
# (review of terms2) a closing word boundary ("eastern shore oysters" is no Easter) and never a business named after the
# day ("cinco de mayo restaurant")
_HOL_RX = [(n, re.compile(rf"\b(?:{w})\b(?!'s\b)(?!\s+(?:restaurant|cantina|grill|bar|kitchen|cafe|caf[eé]|taqueria|"
                          rf"bistro|mexican|tavern|lounge|eatery)\b)", re.I), f) for n, w, f in HOLIDAYS]
_RECUR = re.compile(r"\bevery\b|\bdaily\b|\bweekly\b|\bnightly\b|\beach (?:week|day|night|mon|tue|wed|thu|fri|sat|sun)|"
                    r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|\ball (?:week|month|season)\b|\bthrough(?:out)?\b|"
                    r"\buntil\b|\bseason\b|\bweekends?\b|\bmonth\b", re.I)
_HOL_NOT = re.compile(r"\b(?:except|excluding|excludes|not (?:valid|available|offered|included)|closed|"
                      r"blackout|other than|besides)\b[^.|]{0,40}$", re.I)


def holiday_of(row: dict, quotes: list[str], read: date) -> tuple[dict, str] | None:
    """({valid_from, valid_to}, why) for a one-holiday offer with no stored dates, else None. The holiday must be in
    the row's own title or summary (what the row claims) AND in one of its quote lines, the only holiday named there,
    with no recurrence word in the title / summary and not after an exclusion ("closed on christmas"). Pure."""
    if row.get("valid_from") or row.get("valid_to"):
        return None
    own = _fold(" ".join(str(row.get(k) or "") for k in ("title", "summary")))
    qtext = _fold(" | ".join(q for q in quotes or [] if q))
    if not own or not qtext or _RECUR.search(own):
        return None
    hits = []
    for n, rx, f in _HOL_RX:
        m = rx.search(own)
        if m and not _HOL_NOT.search(own[:m.start()]):
            mq = rx.search(qtext)
            # (review of terms2) a recurrence word after the day in the same line of the quote: a standing offer the
            # day is only part of ("christmas ... pop-up bar open nightly"); one before it ("open every day including
            # father's day") says the venue's hours, not the offer's
            after = re.split(r"[.!|]", qtext[mq.end():], maxsplit=1)[0] if mq else ""
            if mq and not _HOL_NOT.search(qtext[:mq.start()]) and not _RECUR.search(after):
                hits.append((n, f))
    names = {n for n, _f in hits}
    if names == {"christmas eve", "christmas day"}:
        hits = [h for h in hits if h[0] == "christmas eve"]
        names = {"christmas eve"}
    if len(names) != 1:
        return None
    n, f = hits[0]
    cands = sorted(f(y) for y in (read.year - 1, read.year, read.year + 1))
    past = [d for d in cands if d <= read]
    nxt = [d for d in cands if d > read]
    x = past[-1] if past and (read - past[-1]).days <= HOLIDAY_PAST_D else (nxt[0] if nxt else None)
    if x is None:
        return None
    days = _jl(row.get("days")) or []
    if days and x.weekday() not in days:
        return None
    return ({"valid_from": x.isoformat(), "valid_to": x.isoformat()},
            f"one day: {n} {x.isoformat()} (named in its own words{', already past when read' if x < read else ''})")


_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_REL = re.compile(rf"\b(?:(today|tonight)|this (week|weekend|{_DAY})(?: night)?) only\b|"
                  r"\bonly (?:for )?(?:(today|tonight)|this (week|weekend))\b", re.I)
_SEASON = re.compile(r"\b(?:this|during the)\s+(spring|summer|fall|autumn|winter)\b|"
                     r"\b(spring|summer|fall|autumn|winter)\s+only\b", re.I)
_UNTIL = re.compile(r"\b(?:until|till?|through|thru|ends?(?: on)?)\s+(?:the end of\s+)?$", re.I)
_NTH = re.compile(rf"\b(1st|2nd|3rd|4th|first|second|third|fourth|last)\s+({_DAY})\s+(?:in|of)\s+"
                  r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)
_ORD = {"1st": 1, "first": 1, "2nd": 2, "second": 2, "3rd": 3, "third": 3, "4th": 4, "fourth": 4, "last": -1}


# "new this fall" and "starting this winter" are starts, "closed until labor day" is the kitchen's, "until 9/10pm" a clock
_NOT_END = re.compile(r"\b(?:new|back|start(?:s|ing)|begin(?:s|ning)|closed)\s+(?:this|during the|until|till?|through|thru)\b|"
                      r"\b\d{1,2}/\d{1,2}\s?[ap]\.?m\b", re.I)


_NOT_OFFER = re.compile(rf"\b(?:{_DAY}s?|mon|tue|wed|thu|fri|sat|sun|the|and|off|all|for|only|with|from|happy|hour|specials?|every)\b")


def _offer_words(s: str | None) -> set[str]:
    return set(re.findall(r"[$]\d+|\d+%|[a-z]{3,}", _NOT_OFFER.sub(" ", _fold(s))))


def _years(f, read: date) -> list[date]:
    return [f(y) for y in (read.year - 1, read.year, read.year + 1)]


def over_of(row: dict, quotes: list[str], read: date, first: date | None = None) -> tuple[dict, str] | None:
    """({valid_from, valid_to}, why) for an offer with no stored end whose own quoted line says when it is
    over (see the module notes), else None. `first`: the day the line was first read, `read` the last. Pure."""
    from . import discover, past_dated, verify
    if row.get("valid_to"):
        return None
    first, days = first or read, _jl(row.get("days")) or []

    def nearest(f):
        return min(_years(f, read), key=lambda d: abs((d - read).days)).isoformat()   # (a page kept a year means this year)

    qs = [_fold(q) for q in quotes or [] if q]
    words = _offer_words(row.get("title"))
    # a weekly offer ends only by a sentence of its own, any row only by a line of its own (else the date is another
    # item's, the patio's, the kitchen's)
    for q in [x for q in qs for x in (re.split(r"[.!?;]\s+|\s[-|/]\s(?!\d)", q) if days else [q])]:
        if (days or len(qs) > 1) and not words & _offer_words(q):
            continue
        q = _NOT_END.sub(" ", q)
        m = _REL.search(q)
        said = next(g for g in m.groups() if g).lower() if m else ""
        if said and not (days and said.startswith("to")):       # (a weekly special keeps its days beside a "today only" one)
            wd = first.weekday() if said in ("today", "tonight") else 6 if said.startswith("week") else _wd(said)
            return {"valid_to": (first + timedelta(days=(wd - first.weekday()) % 7)).isoformat()}, \
                f"{m.group(0)!r}, first read {first.isoformat()}"
        m = _NTH.search(q)
        if m:
            mo, n, wd = discover._MONTHS[m.group(3).lower()], _ORD[m.group(1).lower()], _wd(m.group(2))
            d = next(d for d in _years(lambda y: _nth(y, mo, wd, n), read) if d >= read - timedelta(days=HOLIDAY_PAST_D))
            return {"valid_from": d.isoformat(), "valid_to": d.isoformat()}, f"one day a year: {m.group(0)!r}"
        m = _SEASON.search(q)
        if m:
            end = past_dated._SEASON_END[(m.group(1) or m.group(2)).lower()]
            return {"valid_to": nearest(lambda y: date(y, *end))}, f"{m.group(0)!r}, read {read.isoformat()}"
        for n, rx, f in _HOL_RX:
            m = rx.search(q)
            if m and _UNTIL.search(q[:m.start()]):
                return {"valid_to": nearest(f)}, f"runs until {n}"
        # (a re-read after the date used to clear it: discover.expiry_from_text reads only dates still to come)
        end = (verify._END_MD.search(q) or verify._END_NUM.search(q)) and \
            verify.past_end_in_text(q, read.isoformat(), first.isoformat())
        if end:
            return {"valid_to": end}, f"ended {end} by its own words"
    return None


# ------------------------------------------------------------------------------------------------ weekdays
def _week_shown(heads) -> bool:
    """The calendar's headings, dated in page order (a month lower than the one before it is the next year's: "december
    31st, january 1st"), cover at least seven consecutive days with no gap over two days (a day with no specials is
    left out by the vendor; a list of a few far-apart event dates is not a week). (review of terms2) Pure."""
    from . import rolling
    year, prev, ds = 2001, None, []
    for m in heads:
        mo = rolling._MONTHS.index(m.group(2)) + 1
        if prev is not None and mo < prev:
            year += 1
        prev = mo
        try:
            ds.append(date(year, mo, int(m.group(3))))
        except ValueError:
            return False
    ds = sorted(set(ds))
    if len(ds) < 3 or (ds[-1] - ds[0]).days < 6:
        return False
    return all((b - a).days <= 2 for a, b in zip(ds, ds[1:]))


def calendar_days_of(row: dict, quotes: list[str], pages: list[str]) -> tuple[list[int], str] | None:
    """(days, why) from a vendor week calendar on one of `pages` that lists the row's quote under its "<weekday>
    <month> <day>th" headings (three or more) holding its whole quote: the weekdays of those headings, for a row that
    stores no days and names no weekday in its title or summary (never all seven). Pure."""
    from . import rolling, verify
    if _jl(row.get("days")) or _WD_RX.search(_fold(" ".join(str(row.get(k) or "") for k in ("title", "summary")))):
        return None             # (a row that states its days keeps them: a partial quote match narrowed stated days)
    qs = [verify._tight(q) for q in quotes or [] if q and len(verify._tight(q)) >= 16]
    if not qs:
        return None
    got: set[int] = set()
    for p in pages or []:
        t = _fold(p)
        heads = list(rolling.HEAD.finditer(t))
        if len(heads) < 3:
            continue
        if not _week_shown(heads):
            continue            # (fewer than seven days shown, or a sparse event list: a missing weekday says nothing)
        for i, m in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else min(len(t), m.end() + 600)
            block = verify._tight(t[m.end():end])
            if any(q in block for q in qs):
                got.add(_WD.index(m.group(1)))
    if not got or len(got) == 7:
        return None
    names = ", ".join(_WD[d].capitalize() for d in sorted(got))
    return sorted(got), f"days {names}: the week calendar lists it under {names} only"


_WEEKEND = re.compile(r"\bweekends?\b|\bsat(?:urday)?s?\s*(?:&|and|\+|-|–|to)\s*sun(?:day)?s?\b", re.I)
_DAILY = re.compile(r"\bdaily\b|\bevery ?day\b|\b7 days\b|\bseven days\b|\ball week\b", re.I)


def weekend_of(row: dict, quotes: list[str], page_text: str | None) -> tuple[list[int], str] | None:
    """([5, 6], why) for a brunch row with no days whose quote (or the text at most WEEKEND_BEFORE characters above
    it) says weekend / Saturday & Sunday and names no other weekday and no "daily". Pure."""
    if _jl(row.get("days")):
        return None
    own = _fold(" ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + [q for q in quotes or [] if q]))
    if not re.search(r"\bbrunch\b", own) and not re.search(r"\bbottomless\b", own):
        return None
    if _DAILY.search(own) or {_wd(m.group(1)) for m in _WD_RX.finditer(own)} - {5, 6, None}:
        return None             # (its own words state its days: "daily until 3pm")
    t = _page(page_text)
    for q in quotes or []:
        for a, b in _spans(t, q):
            w = t[max(0, a - WEEKEND_BEFORE):b]
            if not _WEEKEND.search(w) or _DAILY.search(w) or not re.search(r"\bbrunch\b", w):
                continue
            other = {_wd(m.group(1)) for m in _WD_RX.finditer(w)} - {5, 6, None}
            if other:
                continue
            return [5, 6], "days Sat, Sun: weekend brunch above its lines"
    return None


_DISH_DAY = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:roast|gravy|sauce|funday)\b",
                       re.I)


def dish_day_of(row: dict) -> tuple[list[int], str] | None:
    """(days, why) when the row's days add a weekday named only inside a dish in its title ("sunday roast") to the
    weekdays its title states ("Saturdays"). Pure."""
    days = set(_jl(row.get("days")) or [])
    title = _fold(row.get("title"))
    dish = {_WD.index(m.group(1).lower()) for m in _DISH_DAY.finditer(title)}
    if not dish or not days & dish:
        return None
    rest = _DISH_DAY.sub(" ", title)
    named = {_WD.index(m.group(1)) for m in _WD_FULL.finditer(rest)}
    if not named or named & dish or days - dish != named:
        return None
    return sorted(named), f"days {', '.join(_WD[d].capitalize() for d in sorted(named))}: " \
                          f"'{_WD[next(iter(dish))]}' is part of a dish name"


# ------------------------------------------------------------------------------------------------ one row
def changes_of(row: dict, quotes: list[str], pages: list[str], urls: list[str], read: date,
               calendar_pages: list[str] | None = None, kinds: tuple = KINDS, first: date | None = None) -> list[dict]:
    """Every change the rules make to one row: [{kind, set: {field: new}, why}], in KINDS order, each judged on the
    row as the earlier ones left it. Pure."""
    r = dict(row)
    out = []
    page = " ".join(p for p in pages if p)
    ch = str(r.get("channel") or "")

    def put(kind, st, why):
        out.append({"kind": kind, "set": st, "why": why})
        r.update(st)
    if "pickup" in kinds and ch in ("in_store", "any", ""):
        w = pickup_of(r, quotes, page)
        if w:
            put("pickup", {"channel": "pickup"}, w)
    if "online" in kinds and str(r.get("channel") or "") in ("in_store", "any", ""):
        w = online_of(r, quotes, page, urls)
        if w:
            put("online", {"channel": "online"}, w)
    if "holiday" in kinds:
        g = holiday_of(r, quotes, read)
        if g:
            put("holiday", g[0], g[1])
    if "over" in kinds:
        # only a line its page still prints: an old quote's "expires 12/4" is not the end of the coupon renewed since
        now = [_fold(p) for p in pages]
        g = over_of(r, [q for q in quotes if any(_fold(q) in p for p in now)], read, first)
        if g:
            put("over", g[0], g[1])
    for kind, fn in (("calendar", lambda: calendar_days_of(r, quotes, list(calendar_pages or []) + pages)),
                     ("weekend", lambda: weekend_of(r, quotes, page)),
                     ("dish_day", lambda: dish_day_of(r))):
        if kind not in kinds or any(o["set"].get("days") is not None for o in out):
            continue
        g = fn()
        if g:
            put(kind, {"days": g[0]}, g[1])
    return out


def first_read(con, row: dict, quotes: list[str], read: date) -> date:
    """The day we first read one of these lines at this venue: a reworded title makes a new row of an old line."""
    qs = [q for q in quotes or [] if q]
    at = con.execute(f"SELECT min(d.first_seen) FROM deals d JOIN evidence e ON e.deal_id=d.deal_id WHERE d.venue_id=? AND "
                     f"(d.deal_id=? OR e.quote IN ({','.join('?' * len(qs))}))",
                     [row.get("venue_id"), row.get("deal_id"), *qs]).fetchone()[0]
    return min(read, date.fromisoformat(at[:10])) if at else read


def fill(row: dict, quotes: list[str], page_text: str | None, page_url: str | None, today: str | None,
         con=None) -> list[str]:
    """writer.write_local's step (every venue row but the rolling parser's): the rules on the page the row was just
    read from. Mutates `row`; returns what was set. Off with ATLAS_OFFER_TERMS=0. An owner decision on the row is kept
    by the writer's own rules (overrides are applied on top of the stored row)."""
    if not on() or row.get("scope") != "venue":
        return []
    try:
        read = date.fromisoformat(str(today or "")[:10])
    except ValueError:
        read = datetime.now(timezone.utc).date()
    got = changes_of(row, [q for q in quotes or [] if q], [page_text] if page_text else [],
                     [page_url] if page_url else [], read, first=con and first_read(con, row, quotes, read))
    for c in got:
        row.update(c["set"])
    return [f"{c['kind']}: {c['why']}" for c in got]


def keep_repaired(con, did: str, row: dict) -> list[str]:
    """(review of terms2) The write point's step after fill(): days / valid dates that `jobs offer-terms` wrote on the
    stored row (its latest deal_change of source SOURCE, still the stored values) are carried onto a new read of the
    row that states none, so a calendar day taken from a sibling page, or a dish-day fix, survives the next refresh.
    Mutates `row`; returns what was kept. Reads only."""
    r = con.execute("SELECT days, valid_from, valid_to FROM deals WHERE deal_id=?", (did,)).fetchone()
    if r is None:
        return []
    ch = con.execute("SELECT source, new_terms FROM deal_change WHERE old_deal_id=? ORDER BY at DESC LIMIT 1",
                     (did,)).fetchone()
    if not ch or ch[0] != SOURCE or not ch[1]:
        return []
    try:
        nt = json.loads(ch[1]) or {}
    except ValueError:
        return []
    out = []
    stored_days = _jl(r[0])
    if stored_days and not _jl(row.get("days")) and _jl(nt.get("days")) == stored_days:
        row["days"] = stored_days
        out.append(f"kept days {stored_days} ({SOURCE})")
    if r[1] and not row.get("valid_from") and not row.get("valid_to") and nt.get("valid_from") == r[1]:
        row["valid_from"], row["valid_to"] = r[1], r[2]
        out.append(f"kept dates {r[1]}..{r[2]} ({SOURCE})")
    return out


# ------------------------------------------------------------------------------------------------ the store-only job
_FIELDS = ("channel", "days", "valid_from", "valid_to")


def _host(u: str | None) -> str:
    from urllib.parse import urlparse
    h = urlparse(u or "").netloc.lower()
    return h[4:] if h.startswith("www.") else h


class _Pages:
    """The newest stored text of a page (page_set.stored_text's order: its page_snapshot, else its site_page), with
    one index of page_snapshot built up front (the table has no url index: a lookup per row scanned it). (2026-12-07,
    "Venue page store") A venue page's text the page store kept (page_read) counts as a snapshot of that url, dated
    by its newest read, so price-terms, unpriced-fill and hold-unpriced read the newest text any reader kept. Reads
    only."""

    def __init__(self, con):
        from . import page_store
        self.con = con
        self.snap: dict[str, tuple[str, str]] = {}
        chars: dict[str, int] = {}
        for h, u, at, ch in con.execute("SELECT hash, url, at, chars FROM page_snapshot WHERE url IS NOT NULL"):
            if u not in self.snap or str(at or "") > str(self.snap[u][1] or ""):
                self.snap[u], chars[u] = (h, at), ch
        for u, (h, at, _first, ch) in page_store.index(con).items():
            if u not in self.snap or (str(at or "") > str(self.snap[u][1] or "") and page_store.prefer(ch, chars.get(u))):
                self.snap[u] = (h, at)
        self.cache: dict[str, tuple[str | None, str | None]] = {}

    def get(self, url: str) -> tuple[str | None, str | None]:
        import zlib
        if url in self.cache:
            return self.cache[url]
        out: tuple[str | None, str | None] = (None, None)
        variants = list(dict.fromkeys([url, url.rstrip("/"), url.rstrip("/") + "/"]))
        best = max((self.snap[v] for v in variants if v in self.snap), key=lambda x: str(x[1] or ""), default=None)
        r = self.con.execute("SELECT text FROM page_snapshot WHERE hash=?", (best[0],)).fetchone() if best else None
        if r and r[0]:
            out = (r[0], best[1])
        else:
            r = self.con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({','.join('?' * len(variants))}) "
                                 "ORDER BY read_at DESC LIMIT 1", variants).fetchone()
            if r and r[0]:
                out = (r[0], r[1])
        t = out[0]
        if isinstance(t, (bytes, bytearray)):
            try:
                t = zlib.decompress(t).decode("utf-8", "ignore")
            except zlib.error:
                t = bytes(t).decode("utf-8", "ignore")
        self.cache[url] = (t, out[1])
        return self.cache[url]


def _calendar_pages(con, hosts: set[str], cache: dict, pages: "_Pages") -> list[str]:
    """The newest stored text of every page of these hosts that is a vendor week calendar (two or more
    rolling.HEAD headings). Reads only."""
    from . import rolling
    out = []
    if "\0index" not in cache:
        idx: dict[str, list[str]] = {}
        for u in pages.snap:
            idx.setdefault(_host(u), []).append(u)
        for (u,) in con.execute("SELECT url FROM site_page WHERE text IS NOT NULL"):
            idx.setdefault(_host(u), []).append(u)
        cache["\0index"] = idx
    for h in sorted(hosts):
        if h not in cache:
            urls = cache["\0index"].get(h, [])
            texts = []
            for u in dict.fromkeys(urls):
                t, _w = pages.get(u)
                if t and len(rolling.HEAD.findall(_fold(t))) >= 2:
                    texts.append(t)
            cache[h] = texts
        out += cache[h]
    return out


def plan(con, served_only: bool = False, kinds: tuple = KINDS, ids: list[str] | None = None) -> dict:
    """Every active venue row the rules change, judged on its stored pages only: {rows: [{deal_id, title, served,
    changes, before}], counts, counts_served, skipped}. Rolling-parser rows and rows with an owner decision on file are
    skipped (counted). Reads only."""
    from collections import Counter
    from . import rolling, tiers
    where = "" if not ids else f" AND deal_id IN ({','.join('?' * len(ids))})"
    rows = {r["deal_id"]: dict(r) for r in con.execute(
        f"SELECT * FROM deals WHERE status='active' AND scope='venue'{where}", list(ids or []))}
    base = tiers.load(con, list(rows), hold=False)
    served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
    from . import doubt
    served -= set(doubt.doubts(con, list(served)))
    ev: dict[str, list[tuple[str, str]]] = {}
    for did, url, q in con.execute("SELECT deal_id, url, quote FROM evidence WHERE quote IS NOT NULL AND quote<>''"):
        if did in rows:
            ev.setdefault(did, []).append((url, q))
    owner = rolling.overridden(con, list(rows))
    pages = _Pages(con)
    cal: dict = {}
    skipped = Counter()
    out = []
    for did, r in rows.items():
        if served_only and did not in served:
            continue
        if str(r.get("found_by") or "").startswith("rolling:"):
            skipped["parser_row"] += 1
            continue
        if did in owner:
            skipped["owner_decided"] += 1
            continue
        qs = ev.get(did) or []
        if not qs:
            continue
        texts, reads = [], []
        for u, _q in qs:
            t, at = pages.get(u)
            if t:
                texts.append(t)
            if at:
                reads.append(str(at)[:10])
        try:
            read = date.fromisoformat(max(reads) if reads else str(r.get("last_checked") or "")[:10])
        except ValueError:
            read = datetime.now(timezone.utc).date()
        need_cal = "calendar" in kinds
        calp = _calendar_pages(con, {_host(u) for u, _q in qs}, cal, pages) if need_cal else []
        ch = changes_of(r, [q for _u, q in qs], texts, [u for u, _q in qs], read, calp, kinds,
                        first_read(con, r, [q for _u, q in qs], read) if over_of(r, [q for _u, q in qs], read) else None)
        if ch:
            out.append({"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "served": did in served,
                        "found_by": r.get("found_by"), "read": read.isoformat(), "changes": ch,
                        "before": {k: r.get(k) for k in _FIELDS}})
    cnt, cnt_s = Counter(), Counter()
    for o in out:
        for c in o["changes"]:
            cnt[c["kind"]] += 1
            if o["served"]:
                cnt_s[c["kind"]] += 1
    return {"rows": out, "counts": dict(cnt), "counts_served": dict(cnt_s), "rows_changed": len(out),
            "rows_changed_served": sum(1 for o in out if o["served"]), "skipped": dict(skipped)}


def _state(con, did: str) -> dict:
    r = con.execute(f"SELECT {', '.join(_FIELDS)} FROM deals WHERE deal_id=?", (did,)).fetchone()
    wins = [dict(w) for w in con.execute("SELECT * FROM time_window WHERE deal_id=? ORDER BY ord", (did,))]
    tags = sorted(f"{d}:{v}" for d, v in con.execute(
        "SELECT dim, value FROM tags WHERE deal_id=? AND dim IN ('gate','channel')", (did,)))
    return {k: r[k] for k in _FIELDS} | {"windows": wins, "tags": tags}


def _same(a: dict, b: dict) -> bool:
    keep = ("days", "days_basis", "start_time", "end_time", "hours_basis")
    return {k: a[k] for k in _FIELDS} == {k: b[k] for k in _FIELDS} and a["tags"] == b["tags"] and \
        [{k: w.get(k) for k in keep} for w in a["windows"]] == [{k: w.get(k) for k in keep} for w in b["windows"]]


def apply(con, p: dict, log: str) -> dict:
    """Write every planned change, one JSON line per row (before / after) to `log`, a deal_change `repaired` row each
    (source SOURCE). A row whose fields moved since the plan is left alone. Caller holds the locks; commits."""
    from collections import Counter
    from . import store, windows as W, writer
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            did = o["deal_id"]
            before = _state(con, did)
            if {k: before[k] for k in _FIELDS} != o["before"]:
                done["changed_since"] += 1
                continue
            t0 = writer.terms_of(con, did)
            st: dict = {}
            for c in o["changes"]:
                st.update(c["set"])
            W.set_row(con, did, st)
            if st.get("channel") == "pickup":
                con.execute("INSERT OR IGNORE INTO tags (deal_id, dim, value) VALUES (?, 'gate', 'pickup_only')", (did,))
                con.execute("INSERT OR IGNORE INTO tags (deal_id, dim, value) VALUES (?, 'channel', 'pickup')", (did,))
            if st.get("channel") == "online":
                con.execute("INSERT OR IGNORE INTO tags (deal_id, dim, value) VALUES (?, 'channel', 'online')", (did,))
            after = _state(con, did)
            writer.log_change(con, did, STATUS, SOURCE, t0, writer.terms_of(con, did), None,
                              reason="; ".join(f"{c['kind']}: {c['why']}" for c in o["changes"]))
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": did, "changes": o["changes"],
                                "before": before, "after": after}, default=str) + "\n")
            for c in o["changes"]:
                done[c["kind"]] += 1
            done["rows"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` whose state is still what --apply left (fields, windows, gate / channel tags); a
    row changed since by another writer is left alone and counted. Commits."""
    from collections import Counter
    from . import store, windows as W, writer
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") != "apply":
            continue
        did, a, b = e["deal_id"], e["after"], e["before"]
        now = _state(con, did)
        if not _same(now, a):
            done["changed_since"] += 1
            continue
        t0 = writer.terms_of(con, did)
        W.set_row(con, did, {k: b[k] for k in _FIELDS}, wins=b["windows"])
        for tg in set(a["tags"]) - set(b["tags"]):
            dim, val = tg.split(":", 1)
            con.execute("DELETE FROM tags WHERE deal_id=? AND dim=? AND value=?", (did, dim, val))
        writer.log_change(con, did, STATUS, f"{SOURCE} --undo", t0, writer.terms_of(con, did), None,
                          reason=f"undo of {SOURCE} {e.get('at', '')[:19]}")
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("offer-terms", help="(2026-12-06, atlas/offer_terms.py) store-only repair of one-date / "
                                           "weekday / pickup / online terms the stored page states; dry run unless "
                                           "--apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--kind", action="append", choices=KINDS, help="only these rules (repeatable; default all)")
    x.add_argument("--served-only", action="store_true", help="only rows served today")
    x.add_argument("--report", default=None, help="write every planned change to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    kinds = tuple(a.kind or KINDS)
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"offer-terms-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "kinds": list(kinds)}
    if mode == "dry-run":
        p = plan(con, served_only=a.served_only, kinds=kinds)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res.update({k: v for k, v in p.items() if k != "rows"})
        res["sample"] = [{"deal_id": o["deal_id"], "title": o["title"][:80], "changes": o["changes"]}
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
                p = plan(con, served_only=a.served_only, kinds=kinds)       # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
