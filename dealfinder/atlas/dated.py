"""Dated listings: where a row's evidence sits on its page (2026-11-25, op63-read; docs/DECISIONS.md "Dated listings").

The blind read of the 2026-11-25 morning found one family of causes behind most of its wrong outcomes: pages that list
offers under dates (SpotHopper-style "upcoming days" widgets, event calendars, "today's specials", dated posts) read as
if they stated a standing weekly schedule.
  - a weekly schedule taken from ONE dated slot of a widget ("monday november 30th daily happy hour ..." -> Mon), or
    the days a re-read happened to see (a changed page's trigger snippet holds only the slots that rolled in);
  - a "changed" verdict on a today's-specials slot turned into a replacement row holding that one slot;
  - rows resting on past calendar entries kept as leads, or re-pointed to a page whose only dates are years old.

The reader distinguishes two questions, and keeps them apart:
  currency  is the offer current? Words inside a dated entry whose date has passed are not evidence that it is,
            whatever they say of themselves ("every tuesday" in a 2024 event's description).
  schedule  what are its weekly days and hours? A recurring statement says so ("every thursday", "mon-fri 4-7",
            "daily", "tuesdays"). (2026-11-27) The vendor's day-by-day lists, the widgets that show a whole week, are
            read by their own structure in atlas/rolling.py; the whole-week reading in reconcile, the one-slot rewrite
            flag / hold and the one-slot replacement check that lived here were removed with it.

Pure functions over the folded visible text (verify.page_text / a saved text); the callers decide what to do:
  refresh.sibling_gate    a sibling whose only support is past-dated never keeps a row; a standing statement in other
                          words does (standing_cover)
  refresh.settle          an expiring row whose only support is past-dated is not served as a lead
Off switches: ATLAS_DATED_READ=0 (all of it; read at import), or one by one (read at each call):
ATLAS_DATED_SIBLINGS=0, ATLAS_DATED_EXPIRING=0; ATLAS_DATED_PAST_BELOW=0 (past_only)."""
from __future__ import annotations

import os
from ..switches import switch as _switch
import re
from datetime import date, timedelta

ON = _switch("ATLAS_DATED_READ")


def switch(name: str) -> bool:
    """One behaviour's switch: ATLAS_DATED_<name>=0 turns it off, ATLAS_DATED_READ=0 turns all of them off."""
    return ON and os.environ.get(f"ATLAS_DATED_{name}", "1") != "0"


_WD = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WDAY_RX = r"(mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?\.?"
_MON_RX = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
           r"nov(?:ember)?|dec(?:ember)?)")
# a dated entry's head: "wednesday november 25th", "thu, nov 26", "tuesday, march 22, 2022", "monday 11.23.26",
# "fri 11/27", "november 19, 2026" (a year makes a bare month-day a calendar date, not a menu's print line)
# (a dotted numeric date needs its year, "monday 11.23.26": "monday 1.5 oysters" is a price)
_WN = r"(?P<{}>mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?\.?"
_MN = (r"(?P<{}>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
       r"nov(?:ember)?|dec(?:ember)?)")
HEAD = re.compile(
    r"\b" + _WN.format("w1") + r",?\s+" + _MN.format("m1") + r"(?![a-z])\.?\s+(?P<d1>\d{1,2})(?:st|nd|rd|th)?\b"
    r"(?:,?\s+(?P<y1>20\d\d))?|"
    r"\b" + _WN.format("w2") + r",?\s+(?P<m2>\d{1,2})(?:/(?P<d2>\d{1,2})(?:/(?P<y2>\d{2}|20\d\d))?|"
    r"\.(?P<d3>\d{1,2})\.(?P<y3>\d{2}|20\d\d))(?![\d.])|"
    r"\b" + _MN.format("m4") + r"(?![a-z])\.?\s+(?P<d4>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y4>20\d\d)\b|"
    r"\b(?P<m5>\d{1,2})/(?P<d5>\d{1,2})/(?P<y5>20\d\d)\b",
    re.I)
# the words that make a line a standing (recurring) statement of its own schedule
RECUR = re.compile(
    r"\bevery\s*(?:day|night|week|weekday|weeknight|weekend|single day|mon|tue|wed|thu|fri|sat|sun)|\beveryday\b|\bdaily\b|"
    r"\bnightly\b|\bweekly\b|\b(?:7|seven) days\b|\ball week\b|\bweekdays\b|\bweeknights\b|\bweekends\b|"
    r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*days\b|"
    r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?\s?(?:-|–|to|thru|through)\s?"
    r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\b|"
    r"\b(?:taco|wine|wing|burger|pizza|margarita|marg|martini|oyster|sushi|ladies|industry|trivia|karaoke|brunch)s?\s+"
    r"(?:mon|tues?|wednes|thurs?|fri|satur|sun)days?\b|"
    r"\b(?:mon|tues?|wednes|thurs?|fri|satur|sun)day\s+(?:special|happy hour|night|brunch|funday)s\b",
    re.I)
RELATIVE = re.compile(r"\btoday'?s (?:specials?|features?|deals?|menu)\b|\bthis week'?s (?:specials?|features?|deals?)\b|"
                      r"\b(?:only\s+)?(?:today|tonight)\s+only\b", re.I)
# a SpotHopper home page's specials block: "specials <today's entries> all specials" (drawn by script from the day's
# list: La Nonna's "specials beer $6.00 - select beers 12:00 pm - 07:00 pm all specials" on 2026-11-24, its standing
# $8 wines the next day)
_BLOCK_OPEN = re.compile(r"\bspecials\b(?![^\n]{0,3}(?:&|and|menu))", re.I)
_BLOCK_CLOSE = re.compile(r"\ball specials\b", re.I)


def today_block(text: str, span: tuple[int, int]) -> bool:
    """The span sits inside a home page's today's-specials block (a "specials" heading within 400 characters above,
    "all specials" within 600 characters below, no dated head between them). Pure."""
    s, e = span
    above = text[max(0, s - 400):s]
    below = text[e:e + 600]
    if not _BLOCK_OPEN.search(above) or not _BLOCK_CLOSE.search(below):
        return False
    last = list(_BLOCK_OPEN.finditer(above))[-1]
    seg = above[last.end():] + text[s:e] + below[:_BLOCK_CLOSE.search(below).start()]
    return not HEAD.search(seg) and len(re.findall(r"\d{1,2}:\d\d\s?[ap]m\s?-\s?\d{1,2}:\d\d\s?[ap]m", seg)) <= 3


_INLINE = re.compile(r"\b(?:on|until|till|til|through|thru|by|from|starting|since|before|after|ends?|ending|expires?|valid|"
                     r"posted|published|updated|of)\s*:?\s*$", re.I)
HEAD_REACH = 260         # a dated head this far above the quote, with no other head between, opens the quote's entry
AFTER_REACH = 90         # ... or a date this close after the quote's end (event lists print the title, then its date)
WIDGET_AHEAD_D = 14      # a widget's heads lie between yesterday and this many days ahead


def _year_for(mo: int, dd: int, today: date) -> date | None:
    """A yearless month-day: the year that puts it nearest today."""
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            x = date(y, mo, dd)
        except ValueError:
            continue
        if best is None or abs((x - today).days) < abs((best - today).days):
            best = x
    return best


# (review of #68) the end of a date range right after a head: an optional clock time, a range word, an optional weekday,
# then month day [year] or m/d[/yy]
_RANGE_END = re.compile(
    r"^\s*(?:[•@|,]?\s*\d{1,2}(?::\d\d)?\s*[ap]\.?m\.?)?\s*(?:-|–|—|to|through|thru|until|till)\s*"
    r"(?:(?:mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?\.?,?\s*)?"
    r"(?:" + _MON_RX + r"(?![a-z])\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?|(\d{1,2})/(\d{1,2})(?:/(\d{2}|20\d\d))?)\b",
    re.I)


def _range_end(after: str, start: date | None, today: date) -> date | None:
    """The end date of a range that starts at a head (the text right after it), else None. A yearless end takes the
    first year that puts it on or after the start. Pure."""
    m = _RANGE_END.match(after or "")
    if not m:
        return None
    try:
        if m.group(1):
            mo, dd, y = _MONTHS.index(m.group(1)[:3].lower()) + 1, int(m.group(2)), m.group(3)
        else:
            mo, dd, y = int(m.group(4)), int(m.group(5)), m.group(6)
        if y:
            return date(int(y) + 2000 if int(y) < 100 else int(y), mo, dd)
        base = start or today
        for yy in (base.year, base.year + 1):
            x = date(yy, mo, dd)
            if x >= base:
                return x
    except (ValueError, IndexError):
        return None
    return None


def heads(text: str, today: date) -> list[dict]:
    """[{start, end, date, weekday, said}] for every dated head in the text, in order. weekday is the weekday the head
    names (None when it names none); date None when it cannot be read. Pure."""
    out = []
    for m in HEAD.finditer(text or ""):
        g = m.groupdict()
        wd, d = None, None
        try:
            if g["w1"]:                                # weekday month day [year]
                wd = _WD.index(g["w1"][:3].lower())
                mo, dd = _MONTHS.index(g["m1"][:3].lower()) + 1, int(g["d1"])
                d = date(int(g["y1"]), mo, dd) if g["y1"] else _year_for(mo, dd, today)
            elif g["w2"]:                              # weekday mm/dd[/yy], weekday mm.dd.yy
                wd = _WD.index(g["w2"][:3].lower())
                mo, dd = int(g["m2"]), int(g["d2"] or g["d3"])
                y = g["y2"] or g["y3"]
                if y:
                    d = date(int(y) + 2000 if int(y) < 100 else int(y), mo, dd)
                else:
                    d = _year_for(mo, dd, today)
            elif g["m4"]:                              # month day, year
                d = date(int(g["y4"]), _MONTHS.index(g["m4"][:3].lower()) + 1, int(g["d4"]))
            else:                                      # mm/dd/yyyy
                d = date(int(g["y5"]), int(g["m5"]), int(g["d5"]))
        except (ValueError, IndexError, TypeError):
            d = None
        # a date inside a sentence ("... for 5 cents only on friday, april 7th, 2023", "valid through nov 30, 2026") ends
        # its own entry; it opens none
        inline = bool(_INLINE.search(text[max(0, m.start() - 16):m.start()]))
        # (review of #68) a head that opens a date range ("mon, nov 2 - sun, nov 29", "thursday 9/13/26 - 1/10/27",
        # "june 23, 2026 05:30 pm until december 01, 2026"): the entry runs to the range's end
        until = _range_end(text[m.end():m.end() + 60], d, today)
        out.append({"start": m.start(), "end": m.end(), "date": d, "weekday": wd, "said": m.group(0), "inline": inline,
                    "until": until})
    # the heads of an upcoming-days widget (weekday true for its date, yesterday to WIDGET_AHEAD_D ahead, two or more)
    wh = [h for h in out if h["weekday"] is not None and h["date"] and h["date"].weekday() == h["weekday"]
          and -1 <= (h["date"] - today).days <= WIDGET_AHEAD_D]
    if len(wh) >= 2:
        for h in wh:
            h["widget"] = True
    return out


SLOT_REACH = 1500        # a widget slot's text: from its head to the next head, at most this long


def core(quote: str | None) -> str:
    """The quote without a leading date head ("friday november 20th lunch special ..." -> "lunch special ..."): a
    widget entry's words are the same under any date. Pure."""
    from . import verify
    q = verify._fold(quote or "")
    m = HEAD.match(q)
    if m and m.start() == 0:
        rest = q[m.end():].strip(" ,.-|:")
        # (review of #68) a quote that runs on into the next dated slot ("thursday november 19th happy hour 4-6 04:00 pm
        # - 06:00 pm friday november 20th happy hour 4-6pm ...") is the first slot's entry only
        nxt = HEAD.search(rest)
        if nxt and nxt.start() >= 12:
            rest = rest[:nxt.start()].strip(" ,.-|:")
        if len(rest) >= 12:
            return rest
    return q


def place(quote: str | None, text: str) -> tuple[int, int] | None:
    """Where the quote sits on the folded text: the whole quote, its words in order, else its first three-word run
    stretched by its length. Pure."""
    from . import verify
    q = verify._fold(quote or "")
    words = re.findall(r"[a-z0-9$%]+", q)
    if not words or sum(len(w) for w in words) < 10:
        return None
    m = re.search(r"\W{0,6}".join(re.escape(w) for w in words[:40]), text or "")
    if m:
        return m.start(), m.end()
    for i in range(max(1, len(words) - 2)):
        run = r"\W{0,6}".join(re.escape(w) for w in words[i:i + 3])
        m = re.search(run, text or "")
        if m:
            return m.start(), min(len(text), m.start() + len(q))
    return None


def all_places(quote: str | None, text: str, cap: int = 12) -> list[tuple[int, int]]:
    """Every place the quote's opening words sit (a widget repeats one entry under each date). Pure."""
    from . import verify
    q = verify._fold(quote or "")
    words = re.findall(r"[a-z0-9$%]+", q)
    if not words or sum(len(w) for w in words) < 10:
        return []
    n = min(len(words), 6)
    rx = re.compile(r"\W{0,6}".join(re.escape(w) for w in words[:n]))
    out = []
    for m in rx.finditer(text or ""):
        out.append((m.start(), min(len(text), m.start() + len(q))))
        if len(out) >= cap:
            break
    return out


def entry_of(text: str, span: tuple[int, int], hs: list[dict], below_ok: bool = True) -> dict:
    """The dated entry a span sits in: the nearest head above it within HEAD_REACH with no other head between, else a
    date printed just after it (an event's title, then its date); {} when it sits in no dated entry. Pure."""
    s, e = span
    above = [h for h in hs if h["end"] <= s and not h.get("inline")]
    if above and above[-1].get("widget") and s - above[-1]["end"] <= SLOT_REACH:
        return above[-1]                 # a widget's slot runs from its head to the next one (several entries a day)
    if above and s - above[-1]["end"] <= HEAD_REACH:
        h = above[-1]
        gap = text[h["end"]:s]
        # a head that sits in the middle of another entry's sentence ("only on friday, april 7th, 2023 late night happy
        # hour ... burger & beer for $18 every monday") opens no entry for a quote two items later: an entry's head is
        # followed by that entry, so at most two price / clock items may lie between it and the quote
        if len(re.findall(r"[$£€]\s?\d|\d\s?(?:am|pm)\b", gap)) <= 2:
            return h
    below = [h for h in hs if h["start"] >= e] if below_ok else []
    # (only for a line that states no time of its own: "happy hour 3pm-6pm / friday november 27th 9:00pm / reagan ..."
    # is a standing line above an event list, "$10 espresso martini saturdays apr 4 ... saturday, april 4, 2026" an
    # event's title above its date)
    if below and below[0]["start"] - e <= AFTER_REACH and len(re.findall(r"[$£€]\s?\d", text[e:below[0]["start"]])) <= 1 \
            and not re.search(r"\d\s?(?:am|pm|a\.m|p\.m)\b|\d:\d\d", text[s:e]):
        return below[0]
    inside = [h for h in hs if s <= h["start"] < e]
    return inside[0] if inside else {}


def context(quote: str | None, text: str, today: date, blocks: bool = False) -> dict:
    """Where a row's quote sits: {kind: 'dated' | 'standing' | 'unplaced', date, past, recurring, relative, head}.
    dated: inside a dated entry (entry_of), or under a "today's specials" / "this week" heading; past: that entry's date
    is before today (a quote carrying its own recurring words is still past when its entry is: currency, not schedule);
    recurring: the quote states its own schedule (RECUR). A quote placed several times (a widget repeats its entry) is
    'dated' when every place is, and past only when every place is. Pure."""
    q = core(quote)
    rec = bool(RECUR.search(q))
    places = all_places(q, text) or ([place(q, text)] if place(q, text) else [])
    if not places:
        return {"kind": "unplaced", "date": None, "past": False, "recurring": rec, "relative": False, "head": None}
    hs = heads(text, today)
    ents = [entry_of(text, sp, hs) for sp in places]
    rel = any(RELATIVE.search(text[max(0, sp[0] - 400):sp[0]]) or (blocks and today_block(text, sp)) for sp in places)
    if all(ents):
        ds = [x["date"] for x in ents if x.get("date")]
        # (review of #68) an entry that opens a range is current through the range's end
        ends = [x.get("until") or x["date"] for x in ents if x.get("date")]
        past = bool(ds) and len(ds) == len(ents) and max(ends) < today
        return {"kind": "dated", "date": (max(ds).isoformat() if ds else None), "past": past, "recurring": rec,
                "relative": rel, "head": ents[0]["said"],
                "weekdays": sorted({x["date"].weekday() if x.get("date") else x.get("weekday") for x in ents} - {None})}
    if rel and not rec:
        return {"kind": "dated", "date": None, "past": False, "recurring": rec, "relative": True, "head": "today"}
    # some_dated: the line is also listed in dated slots (a widget repeats a standing "everyday" entry under each date)
    return {"kind": "standing", "date": None, "past": False, "recurring": rec, "relative": rel, "head": None,
            "some_dated": any(ents)}


# ---- standing statements in other words (the sibling gate)
_HH = re.compile(r"\bhappy\s*hours?\b|\bhh\b", re.I)


def standing_cover(deal: dict, text: str, today: date) -> str | None:
    """A standing statement on the page that covers a plain happy-hour row stated in other words: "happy hour tue-sun
    4-7pm" for a stored "Friday happy hour 4-7pm". Only for a happy_hour row with a window and no stored price (its
    terms are its days and window, nothing else a statement in other words could leave out): the page must say
    "happy hour" with that very window, and days that include the row's (or none, read as every day open), outside
    any dated entry. Returns the words found, or None. Pure."""
    import json
    from . import discover, verify
    if (deal.get("deal_type") or "") != "happy_hour" or not (deal.get("start_time") and deal.get("end_time")):
        return None
    if isinstance(deal.get("price"), (int, float)) and deal["price"]:
        return None
    try:
        items = json.loads(deal["items"]) if isinstance(deal.get("items"), str) else (deal.get("items") or [])
    except ValueError:
        items = []
    if any(isinstance(i, dict) and i.get("price") for i in items):
        return None
    # (review of #68) a row naming an item or a promotion of its own is not a plain happy hour: "Wild Wednesday happy
    # hour 4-5pm: half-dozen wild oysters get a bonus oyster" is not kept by "happy hour menu (m-th, 4-5)"
    if any(isinstance(i, dict) and re.search(r"[a-z]{4,}", re.sub(r"\b(?:happy|hours?|drinks?|food|specials?|menu)\b", "",
                                                                     str(i.get("name") or "").lower())) for i in items):
        return None
    rest = re.sub(r"\b(?:happy|hours?|hh|daily|every|weekdays?|weekends?|nightly|specials?|at|the|and|on|from|until|"
                  r"to|all|bar|(?:mon|tues?|wednes|thurs?|fri|satur|sun)(?:days?)?|mon|tue|wed|thu|fri|sat|sun|am|pm|"
                  r"noon|close)\b|[^a-z]+", " ", str(deal.get("title") or "").lower())
    if re.search(r"[a-z]{4,}", rest):
        return None
    days = deal.get("days")
    if isinstance(days, str):
        try:
            days = json.loads(days)
        except ValueError:
            days = None
    want = set(days or range(7))
    hs = heads(text, today)
    for m in _HH.finditer(text or ""):
        win = text[m.start(): m.end() + 90]
        cut = re.split(r"(?<=[a-z0-9)])[.!](?:\s|$)", win)[0]
        ts = discover.times_from_text(cut)
        if not any(a == deal["start_time"] and b == deal["end_time"] for a, b in ts):
            continue
        if entry_of(text, (m.start(), m.end()), hs):
            continue
        d = discover.days_from_text(cut)
        if d is None and not re.search(r"\b(?:mon|tue|wed|thu|fri|sat|sun)", cut):
            if not want or len(want) == 7 or re.search(r"\bdaily\b|\bevery\s?day\b|\bnightly\b", cut):
                return verify._fold(cut)[:160]
            continue
        if d and want <= set(d):
            return verify._fold(cut)[:160]
    return None


# ---- past-dated support (expiring rows, siblings)
_OPEN_END = re.compile(r"^\s*(?:-|–|—|to|through|until)?\s*(?:ongoing|until further notice|no end date|present)\b", re.I)
_WEEKLY_HEAD = re.compile(r"\bweekly (?:specials?|happenings|events|deals|lineup)\b|\bevery week\b|\bweekly\b", re.I)
PAST_BELOW = _switch("ATLAS_DATED_PAST_BELOW")   # an event's date printed after its title counts
def past_only(quote: str | None, text: str | None, today: date, series_ok: bool = True) -> str | None:
    """The date of the past entry when the quote sits on the page only inside dated entries that have all passed
    (and nowhere outside one); None otherwise (a standing place, a current or future entry, or not placed). Pure.
    series_ok=False (the sibling gate: a match there KEEPS a row the cited page lost, so a stale keep is the risk) does
    not let a recurrence stated under a passed date count as current (Lucky's "tacos & tequila all day on tuesdays" on
    its 2023-24 event page)."""
    if not text or not quote:
        return None
    ctx = context(quote, text, today)
    if not (ctx["kind"] == "dated" and ctx["past"] and ctx.get("date")):
        return None
    # (review of #68: 21 of 22 rows this called past-only on stored pages were read blind as standing or current) the
    # decision un-serves a lead (series_ok) or refuses a sibling, so it is kept to what readers call past:
    #   - a quote that states its own recurrence ("every wednesday", "espresso martini saturdays") is a standing
    #     series under a post's or an instance's date, unless the whole page is an archive (page_only_past);
    #   - every place must sit in a dated entry (not an inline "starting jan 1, 2026") whose date, or range end
    #     ("mon, nov 2 - sun, nov 29"), has passed.
    archive = page_only_past(text, today) or not series_ok
    if ctx.get("recurring") and not archive:
        return None
    hs0 = heads(text, today)
    for sp in all_places(core(quote), text) or ([place(core(quote), text)] if place(core(quote), text) else []):
        ent = entry_of(text, sp, hs0, below_ok=PAST_BELOW)
        if not ent or ent.get("inline") or not ent.get("date") or (ent.get("until") or ent["date"]) >= today:
            return None
        # the entry's own words around the quote state a recurrence or an open end ("boston's go-to tuesday date night
        # ... every tuesday", "jan 01, 2026 - ongoing", "weekly specials"): a series, not a passed one-off
        a, b = min(ent["start"], sp[0]), max(ent["end"], sp[1])
        around = text[a:b + 200]
        if not archive and (RECUR.search(around) or _OPEN_END.search(text[ent["end"]:ent["end"] + 40]) or
                            _WEEKLY_HEAD.search(text[max(0, a - 200):a + 40])):
            return None
    # the offer named outside any dated entry (a standing weekly list: "sunday 12-4 p.m.: nfl happy hour") is a
    # standing mention: its prices may rest on old entries, but the offer itself is not only past-dated
    words = re.findall(r"[a-z0-9$%]+", core(quote))
    if len(words) >= 3:
        hs = heads(text, today)
        rx = re.compile(r"\W{0,6}".join(re.escape(w) for w in words[:3]))
        spans = all_places(core(quote), text) or []
        for m in rx.finditer(text):
            if any(a <= m.start() < b for a, b in spans):
                continue                    # one of the quote's own (past) places
            # (a mention is a name, not an event's title: only a head above it opens its entry)
            ent = entry_of(text, (m.start(), m.end()), hs, below_ok=False)
            if not ent or (ent.get("date") and (ent.get("until") or ent["date"]) >= today):
                return None
    return ctx["date"]


def page_only_past(text: str | None, today: date) -> str | None:
    """A page whose every dated head is in the past (an abandoned events calendar: "tacos & tequila tuesdays" listed
    for Nov 2023-Feb 2024): the newest date, when the page has at least two dated heads and none today or later.
    Pure."""
    hs = [h for h in heads(text or "", today) if h["date"] and not h.get("inline")]
    if len(hs) < 2:
        return None
    newest = max(h["date"] for h in hs)
    return newest.isoformat() if newest < today - timedelta(days=PAGE_PAST_D) else None


PAGE_PAST_D = 14         # a page whose newest dated head is older than this is an archive (page_only_past)
