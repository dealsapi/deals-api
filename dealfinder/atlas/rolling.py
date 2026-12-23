"""Rolling day-by-day specials pages: a deterministic reader (2026-11-27; docs/DECISIONS.md "Rolling specials parser").

One restaurant-website vendor (SpotHopper) draws a venue's specials page as a list of the coming days, each under a
dated heading, each entry ending in the vendor's own clock range:

    specials friday november 27th $5 16oz cans 11:00 am - 02:30 am $4 pints 11:00 am - 02:30 am
    saturday november 28th $5 16oz cans 11:00 am - 02:30 am ...

(some venues print the heading again before every entry). The list rolls forward a day every morning, so the page
"changes" every morning, and the refresh used to send the rolled-in slice to the model, which titled the row from one
day while another pass set its days: on the 2026-11-27 morning 335 such pages changed and the blind read found one
day's hours copied to other days, wrong weekdays, dropped days, weekday-only offers stored as every day and one-offs
stored as weekly. Here the page's own structure is read instead:

  parse        split by dated heading and by entry (each ends in a clock range); None when the page does not fit
  group        identical entries (normalised text) across the visible days: one offer per distinct entry, with each
               day's own window(s)
  accumulate   across mornings (table rolling_entry): a weekday outside today's view keeps what an earlier morning
               saw; a weekday that comes round in view without the entry drops it; an offer with no weekday left ended
  rows_of      the rows to store: one per distinct window, days = the weekdays the entry is listed under with that
               window; an entry listed on one date only whose words mark an event or a one-off gets that date as its
               validity, not a weekly day; the title is written from these fields, so it cannot disagree with them

The model is asked only about an entry text not seen before on that site (rolling_cache): is it an offer at all (not a
regular menu price or a bare event listing), its items and prices, and a short label. Days and hours never come from
the model. The refresh (refresh._page) hands a fitting page here instead of the snippet / verdict / rewrite path;
`jobs rolling-rebuild` rebuilds the stored rows of these pages from stored page text. Off: ATLAS_ROLLING_PARSER=0.
Pure functions above the "store" line; the writers below it take a connection and never commit."""
from __future__ import annotations

import hashlib
import json
import os
from ..switches import switch as _switch
import re
from datetime import date, datetime, timedelta

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
           "december")
_WD_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MON_SHORT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# the vendor's dated heading: "friday november 27th" (full weekday and month names, an ordinal day)
HEAD = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\s+(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)\b")
# the vendor's clock range, which closes every entry: "11:00 am - 02:30 am" (two-digit hours), or a start alone
# ("04:00 pm - ", an offer with no end time)
CLOCK = re.compile(r"(?<![\d:])(\d{2}):(\d{2})\s([ap])m\s-(?:\s(\d{2}):(\d{2})\s([ap])m)?(?![a-z\d:])")
# the vendor's image placeholders printed beside an entry ("special 1", "special image 2", "specials image photo 3")
_CHROME = re.compile(r"\bspecials?(?: image)?(?: photo)?[ _]\d{1,2}\b(?! ?[ap]m|:|\.\d|%| ?for\b| ?off\b)")
VIEW_BEFORE_D, VIEW_AFTER_D = 1, 8     # every heading lies between the read date less 1 and plus 8 days
FOOTER_MAX = 120                       # words after the last entry beyond this (not an address / hours footer): no fit
ENTRY_MAX = 1500                      # an "entry" longer than this is page text the clock list does not explain
LABEL_MAX = 90                         # the offer's label in a title


def on() -> bool:
    """ATLAS_ROLLING_PARSER: on unless '0' (read at each call)."""
    return _switch("ATLAS_ROLLING_PARSER")


def _hm(h: str, m: str, ap: str) -> str:
    return f"{int(h) % 12 + (12 if ap == 'p' else 0):02d}:{m}"


def _resolve(month: int, day: int, near: date) -> date | None:
    """A yearless month-day: the year that puts it nearest `near`."""
    best = None
    for y in (near.year - 1, near.year, near.year + 1):
        try:
            x = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((x - near).days) < abs((best - near).days):
            best = x
    return best


def norm_entry(s: str) -> str:
    """An entry's words for grouping: lower case, every run of other characters one space ($, %, digits and the
    decimal point kept). The same entry printed under two dates has the same norm."""
    s = (s or "").lower().replace("’", "'")
    s = re.sub(r"(?<=\d)\.(?=\d)", "\x00", s)
    s = re.sub(r"[^a-z0-9$%\x00]+", " ", s).replace("\x00", ".")
    return re.sub(r"\s+", " ", s).strip()


def entry_key(norm: str) -> str:
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


# a clock range in an entry's own words, both meridiems written ("11 am - 2 pm", "3pm-6pm", "9:00 pm - close")
_BODY_RANGE = re.compile(r"(?:\b(?:from|between|until|till|til)\s)?\b(\d{1,2})(?::(\d\d))?\s?([ap])\.?m?\.?\s?"
                         r"(?:-|–|to|till|til|until)\s?(?:(\d{1,2})(?::(\d\d))?\s?([ap])\.?m\b\.?|"
                         r"(close|closing|late)\b)", re.I)


def _mins(hm: str | None) -> int | None:
    return int(hm[:2]) * 60 + int(hm[3:5]) if hm else None


def _within(w: tuple, outer: tuple) -> bool:
    """Window w lies inside window outer (an end past midnight read as the next day; an open end as outer's)."""
    a0, a1 = _mins(outer[0]), _mins(outer[1])
    b0, b1 = _mins(w[0]), _mins(w[1])
    if a0 is None or a1 is None or b0 is None:
        return False
    if a1 <= a0:
        a1 += 1440
    shift = 1440 if b0 < a0 else 0
    if b1 is None:
        return a0 <= b0 + shift < a1
    b1 = b1 + shift if b1 > b0 else b1 + shift + 1440
    return a0 <= b0 + shift and b1 <= a1


def body_windows(text: str, vendor: tuple) -> list[tuple]:
    """The entry's own words may state more, or less, than the vendor's one range. Every range the words state, when
    one of them is the vendor's ("11 am - 2 pm & 11 pm - 1:30am" over 11:00 am - 02:00 pm; "2:00 pm - 6:00 pm &
    9:00 pm - close") or all of them lie inside it (a day's entry "burnt ends till sold out! happy hour 11 am - 5 pm"
    printed over the day's 11:00 am - 12:00 am); else the vendor's range alone. Both meridiems must be written ("4-6"
    is left to the vendor's range). Pure."""
    out = []
    for m in _BODY_RANGE.finditer(text or ""):
        h1, m1, a1, h2, m2, a2, close = m.groups()
        if not 1 <= int(h1) <= 12 or (h2 and not 1 <= int(h2) <= 12):
            continue
        w = (_hm(h1, m1 or "00", a1.lower()), _hm(h2, m2 or "00", a2.lower()) if h2 else None)
        if w not in out:
            out.append(w)
    if not out:
        return [vendor]
    if (len(out) > 1 and vendor in out) or (vendor[1] and all(_within(w, vendor) for w in out) and vendor not in out) \
            or (not vendor[1] and all(w[0] == vendor[0] for w in out)):
        return out
    return [vendor]


# (review of #78) a clock range in the entry's words with no meridiem ("happy hour 5-7", "4:00-6:00"); not a price
# ("$5-7"), a fraction, a quantity ("2-4 people") or a date
_NOM_RANGE = re.compile(r"(?<![\d$:./])(\d{1,2})(?::(\d\d))?\s?(?:-|–|to)\s?(\d{1,2})(?::(\d\d))?(?!\s?[ap]\.?m)"
                        r"(?![\d%:./])(?!\s?(?:oz|lb|lbs|people|ppl|pc|pcs|piece|pieces|wings|tacos|for|x\b))", re.I)


def clock_unclear(text: str, vendor: tuple, windows: list) -> str | None:
    """(review of #78) Why the row's window cannot be taken from this entry, or None. The entry's own words state a
    clock range that the vendor's range overrode (body_windows kept the vendor's: "industry mondays 2pm - 1am" over
    04:00 pm - 01:00 am; "wednesday rewind $3 rails 7pm-close" over 09:00 pm - 01:30 am), or a range with no
    meridiem that no reading makes the vendor's ("happy hour 5-7 karaoke @ 8pm" over 05:00 pm - 02:00 am). Which of
    the two is the offer's is not on the page: the entry is held (no row written, the stored rows kept) rather than
    served on a guess. A no-meridiem range that one reading makes the vendor's ("happy hour 4-6" over 04:00 pm -
    06:00 pm) is clear. Pure."""
    t = plain_words(text or "")
    if windows == [vendor]:
        for m in _BODY_RANGE.finditer(t):
            h1, m1, a1 = m.group(1), m.group(2), m.group(3)
            if 1 <= int(h1) <= 12 and _hm(h1, m1 or "00", a1.lower()) != vendor[0]:
                return f"the entry states {m.group(0).strip()!r}, the list {window_text(*vendor)}"
    stated = [(m.start(), m.end()) for m in _BODY_RANGE.finditer(t)]
    for m in _NOM_RANGE.finditer(t):
        if any(a <= m.start() < b for a, b in stated):
            continue
        h1, m1, h2, m2 = m.group(1), m.group(2) or "00", m.group(3), m.group(4) or "00"
        if not (1 <= int(h1) <= 12 and 1 <= int(h2) <= 12):
            continue
        reads = {(_hm(h1, m1, x), _hm(h2, m2, y)) for x, y in (("p", "p"), ("a", "p"), ("a", "a"))}
        if not any(r in windows or r == vendor for r in reads):
            return f"the entry states {m.group(0).strip()!r} (no am/pm), the list {window_text(*vendor)}"
    return None


def parse(text: str, read: date) -> dict | None:
    """The page as the vendor's rolling list, or None when no dated heading is found.
    {dates: [{date, entries: [{text, norm, window, windows}]}], view: (first, last) date, misfits: [why], chrome,
    footer}. A page fits (fits()) when it has no misfit: every heading is a real date whose weekday is the one named,
    within the read window, in order, and every stretch between headings is a run of entries each closed by a clock
    range (trailing words after the last clock of the last day are the page footer). Pure."""
    t = re.sub(r"\s+", " ", (text or "").lower().replace("–", "-").replace("—", "-"))
    t = re.sub(r"\s+", " ", _CHROME.sub(" ", t))
    hs = list(HEAD.finditer(t))
    if not hs:
        return None
    misfits: list[str] = []
    heads, odd = [], []
    for m in hs:
        d = _resolve(_MONTHS.index(m.group(2)) + 1, int(m.group(3)), read)
        if d is None:
            odd.append(f"heading {m.group(0)!r} is no date")
            continue
        if d.weekday() != _WEEKDAYS.index(m.group(1)):
            odd.append(f"heading {m.group(0)!r}: {d.isoformat()} is a {_WEEKDAYS[d.weekday()]}")
            continue
        if not (-VIEW_BEFORE_D <= (d - read).days <= VIEW_AFTER_D):
            odd.append(f"heading {m.group(0)!r} is {(d - read).days} days from the read")
            continue
        heads.append((m, d))
    if len(heads) < 2:
        # a dated phrase that is not a heading of the list ("5-borough winner special! starts thursday june 11th!")
        # is an entry's words on a page whose list has two or more headings; otherwise the page is something else
        # (an events calendar, a stale page whose dates are last year's)
        misfits += odd
    for (_m0, d0), (_m1, d1) in zip(heads, heads[1:]):
        if d1 < d0:
            misfits.append(f"headings out of order ({d0.isoformat()} then {d1.isoformat()})")
            break
    by_date: dict[date, list[dict]] = {}
    footer = ""
    for i, (m, d) in enumerate(heads):
        end = heads[i + 1][0].start() if i + 1 < len(heads) else len(t)
        seg = t[m.end():end]
        pos = 0
        n = 0
        last = i + 1 == len(heads)
        for c in CLOCK.finditer(seg):
            body = seg[pos:c.start()].strip(" .,;:|-•·*")
            if last and n and footer_like(body):
                # the page's footer after the last day (an address, the opening hours in the vendor's own clock
                # format: "location ... katy, tx 77449 get directions mon-thu 11:00 am - 09:00 pm"): not entries
                break
            pos = c.end()
            vendor = (_hm(c.group(1), c.group(2), c.group(3)),
                      _hm(c.group(4), c.group(5), c.group(6)) if c.group(4) else None)
            if not body:
                misfits.append(f"{d.isoformat()}: a clock range with no entry before it")
                continue
            if len(body) > ENTRY_MAX:
                misfits.append(f"{d.isoformat()}: an entry of {len(body)} characters")
                continue
            norm = norm_entry(body)
            if not re.search(r"[a-z]", norm):
                misfits.append(f"{d.isoformat()}: an entry with no words ({body[:40]!r})")
                continue
            n += 1
            ws = body_windows(body, vendor)
            by_date.setdefault(d, []).append({"text": body, "norm": norm, "window": vendor, "windows": ws,
                                              "unclear": clock_unclear(body, vendor, ws)})
        rest = seg[pos:].strip(" .,;:|-•·*")
        if i + 1 < len(heads):
            if rest:
                misfits.append(f"{d.isoformat()}: words with no clock range ({rest[:60]!r})")
        else:
            footer = rest
        if not n and not rest and not (i + 1 < len(heads) and heads[i + 1][1] == d):
            # (a heading printed twice in a row, around an image placeholder, opens nothing the first time)
            misfits.append(f"{d.isoformat()}: a heading with nothing under it")
    if not by_date:
        misfits.append("no entry closed by a clock range")
    if len(footer) > FOOTER_MAX and not footer_like(footer[:120]):
        # the vendor's page ends a few words after its last entry ("book a party , opens in a new tab"), or in its
        # address and hours; a page that goes on with other content is a dated line inside some other page
        misfits.append(f"{len(footer)} characters of page text after the last entry ({footer[:60]!r})")
    dates = sorted(by_date)
    return {"dates": [{"date": d, "entries": by_date[d]} for d in dates],
            "view": (dates[0], dates[-1]) if dates else None, "misfits": misfits,
            "chrome": t[:hs[0].start()][-400:], "footer": footer[:2000]}


_FOOTER = re.compile(r"\b\d{5}(?:-\d{4})?\b|\(\d{3}\)\s?\d{3}|\b\d{3}[-.]\d{3}[-.]\d{4}\b|get directions|\blocation\b|"
                     r"hours of operation|\bopening hours\b|copyright|©|all rights reserved|privacy policy|"
                     r"opens in a new tab|\bnewsletter\b|\bsign up\b|\bsubscribe\b|find us on|contact us|call us|"
                     r"write us|gallery photo|skip photo gallery", re.I)
_DAYTIME_WORDS = re.compile(r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day)?s?\b|\b(?:am|pm|to|and|thru|"
                            r"through|closed|open|daily|everyday|kitchen|bar|hours?)\b|\d+", re.I)


def footer_like(body: str) -> bool:
    """An "entry" that is the page's footer: an address, a phone number, chrome, or only weekday and clock words (the
    opening hours: "9:00 pm fri"). Pure."""
    if _FOOTER.search(body or ""):
        return True
    rest = _DAYTIME_WORDS.sub(" ", norm_entry(body))
    return len(re.sub(r"[^a-z]", "", rest)) < 3


def fits(p: dict | None) -> bool:
    return bool(p) and not p["misfits"] and bool(p["dates"])


def group(p: dict) -> dict[str, dict]:
    """{key: {text, norm, on: {iso date: [windows]}}}: one offer per distinct entry (normalised text) across the
    visible days, each date with that day's own window(s). Pure."""
    out: dict[str, dict] = {}
    for day in p["dates"]:
        for e in day["entries"]:
            k = entry_key(e["norm"])
            g = out.setdefault(k, {"text": e["text"], "norm": e["norm"], "on": {}, "unclear": None})
            g["unclear"] = g["unclear"] or e.get("unclear")
            ws = g["on"].setdefault(day["date"].isoformat(), [])
            for w in e["windows"]:
                if list(w) not in ws:
                    ws.append(list(w))
    return out


# ---- across mornings
def accumulate(prev: dict | None, p: dict, read: date) -> dict:
    """The page's offers after this morning's read. prev / result: {key: {text, norm, days: {"0".."6": {windows,
    seen}}, dates: [iso], first_seen, last_seen, ended}}. In view are the dates from the first to the last heading
    shown (a day inside that span with no heading lists nothing; days past the last heading are not shown): an entry
    listed on a date sets that weekday's windows; a weekday whose date in view does not list the entry drops it from
    the offer (the offer is not there when its weekday comes round); a weekday not in view keeps what an earlier
    morning saw. An offer with no weekday left is ended (kept, so its cache and history stay).
    (review of #78) A date in view that is no evidence of a normal day (no heading for it, every entry under it a
    closure or holiday notice, or a public holiday: Thanksgiving week's Thursday) drops a weekday only on its second
    such date (`weak`: the dates it was missed on), so one holiday closure does not end the week's offers; a normal
    date without the entry still drops it at once. Pure."""
    state = json.loads(json.dumps(prev or {}))
    g = group(p)
    first, last = p["view"]
    view = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    listed = {day["date"].isoformat(): day["entries"] for day in p["dates"]}
    for k, x in g.items():
        s = state.setdefault(k, {"text": x["text"], "norm": x["norm"], "days": {}, "dates": [],
                                 "first_seen": read.isoformat()})
        s["text"] = x["text"]
        s["last_seen"] = read.isoformat()
        s["ended"] = None
        s["unclear"] = x.get("unclear")
    for d in view:
        iso, wd = d.isoformat(), str(d.weekday())
        es = listed.get(iso) or []
        weak = not es or all(notice(e["text"]) for e in es) or holiday(d)
        for k, s in state.items():
            on_day = g.get(k, {}).get("on", {}).get(iso)
            if on_day:
                s["days"][wd] = {"windows": on_day, "seen": iso}
                if iso not in s["dates"]:
                    s["dates"] = sorted(s["dates"] + [iso])[-60:]
            elif wd in s["days"] and s["days"][wd].get("seen", "") <= iso:
                if weak:
                    missed = sorted(set(s["days"][wd].get("weak") or []) | {iso})
                    if len(missed) < 2:
                        s["days"][wd]["weak"] = missed
                        continue
                del s["days"][wd]
    for k, s in state.items():
        if not s["days"] and not s.get("ended"):
            s["ended"] = read.isoformat()
    return state


# (review of #78) an entry that is a notice, not an offer: postponed, cancelled, closed. Never served, whatever a
# reading (model or seeded) says; a date whose entries are all notices is no evidence of a normal day
_NOTICE = re.compile(r"\b(?:postponed|cancell?ed|canceling|cancelling|rescheduled|(?:we are|we're|will be|we will be|"
                     r"kitchen|bar|restaurant) closed|closed (?:for|today|tonight|on|early|until|thru|through)|"
                     r"closing (?:early|at)|no (?:specials?|happy hour) (?:today|tonight|this))\b", re.I)


def notice(text: str) -> bool:
    return bool(_NOTICE.search(text or ""))


def holiday(d: date) -> bool:
    """(review of #78) A US public holiday when venues close or replace their specials: Thanksgiving (the fourth
    Thursday of November), Christmas Eve and Day, New Year's Eve and Day, the Fourth of July. Pure."""
    if (d.month, d.day) in ((12, 24), (12, 25), (12, 31), (1, 1), (7, 4)):
        return True
    return d.month == 11 and d.weekday() == 3 and 22 <= d.day <= 28


# (review of #78) the words of an offer's terms: a price, a percentage or an amount off, a "buy one", "2 for", free.
# A stored row's reading is carried to the entry it quotes only when the entry states such terms: on the blind read
# 6 of 25 seeded entries were a happy hour with times and no stated offer ("join us for happy hour!"), served
_TERMS = re.compile(r"\$\s?\d|\d\s?%|\d+\s?(?:cents|¢)|\bhalf[- ]?(?:off|price|priced)\b|\b1/2 (?:off|price|priced)\b|"
                    r"\bbogo\b|\bbuy (?:one|1|2|two)\b|\b(?:2|two) for\b|\b2\s?x\s?1\b|\b2 ?for ?1\b|\bfree\b|"
                    r"\bcomplimentary\b|\bdiscount|\b\d+(?:\.\d\d)? off\b|\boff (?:all|any|select|every|our|draft|"
                    r"drafts|wells?|wine|beer|cocktails|apps|appetizers|food|bottles?)\b", re.I)


def offer_terms(text: str) -> bool:
    return bool(_TERMS.search(plain_words(text or "")))


# an entry's words that make it an event or a one-off (a date of its own, a game, a holiday ...)
_ONE_OFF = re.compile(
    r"\bvs\.?\s|\bversus\b|\s@\s+[a-z]|watch party|tailgate|anniversary (?:party|celebration|weekend|night|bash)|"
    r"restaurant week|black friday|small business saturday|cyber monday|friendsgiving|thanksgiving|christmas|new year|"
    r"nye\b|valentine|st\.? patrick|cinco de mayo|"
    r"mother'?s day|father'?s day|fourth of july|4th of july|halloween|super bowl|memorial day|labor day|"
    r"\bone night only\b|\btonight only\b|\bthis (?:mon|tues|wednes|thurs|fri|satur|sun)day only\b|\bone day only\b|"
    r"\bspecial event\b|\bticket|\bfestival\b|\btasting\b|\bpremiere\b|\bgrand opening\b|\blast day\b|\bfundraiser\b|"
    r"\bbenefit\b|\bcharity\b|\bpop[- ]up (?:event|market|dinner|shop|kitchen)\b|\bguest (?:chef|bartender|dj)\b|"
    r"\bfight night\b|\bufc\b|"
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)(?![a-z])\.?\s\d{1,2}(?:st|nd|rd|th)?\b(?![:.]\d)|\b\d{1,2}/\d{1,2}\b(?!/)",
    re.I)


_FRACTIONS = {(1, 2), (1, 3), (1, 4), (2, 3), (3, 4)}     # "1/2 off boneless wings" is no date


_RECURS = re.compile(r"\bevery\b|\bweekly\b|\beach week\b|\bnightly\b|\bdaily\b|\bis back\b|\ball season\b|"
                     r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|\bgame ?days\b|\bweekends\b|\bweeknights\b",
                     re.I)


def one_off(text: str) -> bool:
    """The entry's own words (footnotes and exclusion clauses aside) mark an event or a one-off, and state no
    recurrence of their own ("every sunday", "tailgate thursdays", "weekly"). Pure."""
    t = plain_words(text)
    if _RECURS.search(t):
        return False
    for m in _ONE_OFF.finditer(t):
        md = re.fullmatch(r"(\d{1,2})/(\d{1,2})", m.group(0))
        if md and ((int(md.group(1)), int(md.group(2))) in _FRACTIONS or not (1 <= int(md.group(1)) <= 12 and
                                                                             1 <= int(md.group(2)) <= 31)):
            continue
        return True
    return False


def _ampm(hm: str) -> str:
    h, m = int(hm[:2]), hm[3:5]
    ap = "am" if h < 12 or h == 24 else "pm"
    h12 = h % 12 or 12
    return f"{h12}{'' if m == '00' else ':' + m}{ap}"


def window_text(start: str | None, end: str | None) -> str:
    if not start and not end:
        return ""
    if start and end:
        a, b = _ampm(start), _ampm(end)
        if a[-2:] == b[-2:] and start < end:
            a = a[:-2]
        return f"{a}-{b}"
    return f"from {_ampm(start)}" if start else f"until {_ampm(end)}"


def days_text(days: list[int] | None) -> str:
    """"daily", "Mon-Fri", "Tue & Thu", "Mon, Wed & Fri"."""
    if not days or len(days) == 7:
        return "daily"
    ds = sorted(set(days))
    runs, cur = [], [ds[0]]
    for d in ds[1:]:
        if d == cur[-1] + 1:
            cur.append(d)
        else:
            runs.append(cur)
            cur = [d]
    runs.append(cur)
    parts = []
    for r in runs:
        parts += [f"{_WD_SHORT[r[0]]}-{_WD_SHORT[r[-1]]}"] if len(r) >= 3 else [_WD_SHORT[x] for x in r]
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " & " + parts[-1]


def label_of(entry_text: str, cls: dict | None) -> str:
    """The offer's words for its title: the model's label when its prices are all in the entry's words, else the
    entry's own words (first sentence, footnotes cut), capitalised. Never days or hours. Pure."""
    t = entry_text or ""
    lab = str((cls or {}).get("label") or "").strip()
    prices = set(re.findall(r"\$\s?(\d+(?:\.\d\d)?)", t.lower()))
    if lab:
        lp = set(re.findall(r"\$\s?(\d+(?:\.\d\d)?)", lab.lower()))
        if lp <= prices and len(lab) <= LABEL_MAX + 20:
            return _cut(lab, LABEL_MAX)
    words = _BODY_RANGE.sub(" ", plain_words(t))          # the entry's own clock words: the title's tail says them
    words = re.sub(r"\s*&\s*(?=[,.;|]|$)", " ", words)
    words = re.sub(r"\s+", " ", words).strip(" .,;:|-•&")
    return _cut(words[:1].upper() + words[1:], LABEL_MAX) if words else "Special"


def plain_words(t: str) -> str:
    """An entry's words without its footnotes ("*additional add-ons are extra*", "*no specials on gamedays or special
    events") and exclusion clauses. Pure."""
    w = re.sub(r"\*[^*]{0,200}\*?", " ", t or "")
    w = re.sub(r"\b(?:no specials? on|not valid on|not available on|excludes?|excluding|except)\b[^.!|;]*", " ", w,
               flags=re.I)
    return re.sub(r"\s+", " ", w).strip()


def _cut(s: str, cap: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= cap:
        return s
    c = s[:cap + 1]
    c = c[:c.rfind(" ")] if " " in c[cap // 2:] else c[:cap]
    if re.match(r"\s*off\b", s[len(c):], re.I):
        c = re.sub(r"(?:\s+(?:and|or|plus))?\s+\$?\s?[\d.]+%?$", "", c)       # never "$2" cut out of "$2 off drafts"
    return c.rstrip(" ,;:-&/|")


def rows_of(s: dict, today: date) -> list[dict]:
    """The rows an offer's accumulated state says to store: one per distinct window, with the weekdays listing it
    under that window ({days, start_time, end_time, valid_from, valid_to}). An offer listed on one date only, whose
    words mark an event or a one-off, is that date's (valid_from = valid_to = the date), never weekly. Pure."""
    if s.get("ended") or not s.get("days"):
        return []
    by_win: dict[tuple, set[int]] = {}
    for wd, x in s["days"].items():
        for w in x.get("windows") or [[None, None]]:
            by_win.setdefault((w[0], w[1]), set()).add(int(wd))
    dated = None
    if len(s.get("dates") or []) == 1 and one_off(s.get("text") or ""):
        dated = s["dates"][0]
    out = []
    for (a, b), wds in sorted(by_win.items(), key=lambda kv: (min(kv[1]), kv[0][0] or "")):
        days = sorted(wds)
        out.append({"days": days, "start_time": a, "end_time": b, "valid_from": dated, "valid_to": dated})
    return out


# a schedule phrase (a range of weekdays, "every <weekday>", "daily", "weekdays"), never a bare weekday name, which
# may be a product's ("monday night 404 lager") or a special's own name ("taco tuesday")
_WDN = r"(?:mon|tues?|wed(?:nes)?|thur?s?|fri|sat(?:ur)?|sun)(?:day)?s?\.?"
_DAY_WORDS = re.compile(
    r"\b(?:from\s+)?" + _WDN + r"\s*(?:-|–|to|through|thru)\s*" + _WDN +
    r"|\bevery\s+" + _WDN + r"(?:\s*(?:,|&|and)\s*" + _WDN + r")*"
    r"|\b(?:every\s?day|daily|nightly|weekdays|weeknights|weekends|7 days a week)\b", re.I)


def _agreeing_label(label: str, days: list[int] | None) -> str:
    """The label without day words that disagree with the row's days ("... for $10 monday through friday" on a row
    the page lists on Friday only): the title's days are the row's. Named specials whose day is the row's ("taco
    tuesday" on a Tuesday row) stay. Pure."""
    from . import discover
    said = discover.days_from_text(label)
    want = sorted(days) if days and len(days) < 7 else list(range(7))
    daily = bool(re.search(r"\b(?:every\s?day|daily|nightly|7 days a week)\b", label, re.I))
    if (said is None and not daily) or (said is not None and sorted(said) == want) or (daily and len(want) == 7):
        return label
    out = _DAY_WORDS.sub(" ", label)
    out = re.sub(r"\s+([,.;:!|])", r"\1", re.sub(r"\s+", " ", out)).strip(" ,;:-&|")
    return out[:1].upper() + out[1:] if len(re.sub(r"[^a-z]", "", out.lower())) >= 5 else label


def title_of(label: str, row: dict) -> str:
    """"<label>, <days> <window>" from the row's own fields (a dated row names its date). Pure."""
    label = _agreeing_label(label, row.get("days"))
    when = window_text(row.get("start_time"), row.get("end_time"))
    if row.get("valid_from") and row.get("valid_from") == row.get("valid_to"):
        d = date.fromisoformat(row["valid_from"])
        day = f"{_WD_SHORT[d.weekday()]} {_MON_SHORT[d.month - 1]} {d.day}"
    else:
        day = days_text(row.get("days"))
    tail = f", {day}" + (f" {when}" if when else "")
    return _cut(label, 110 - len(tail)) + tail


def quote_of(s: dict) -> str:
    """The evidence quote: the entry's own words as the page prints them (at most 160 characters)."""
    return _cut(s.get("text") or "", 160)


# a home page's today-only block: "specials <today's entries, each closed by a clock range> all specials"
_TODAY_OPEN = re.compile(r"\bspecials\b")
_TODAY_CLOSE = re.compile(r"\ball specials\b")
TODAY_REACH = 1500       # the block's entries lie this close above "all specials"


def parse_today(text: str, read: date) -> dict | None:
    """The vendor's home-page block that shows today's entries only, as a one-day list dated `read` (the venue's
    local date of the read): the last "specials" before "all specials", then entries each closed by a clock range
    and nothing else. None when there is no such block. Pure."""
    t = re.sub(r"\s+", " ", (text or "").lower().replace("–", "-").replace("—", "-"))
    t = re.sub(r"\s+", " ", _CHROME.sub(" ", t))
    for c in _TODAY_CLOSE.finditer(t):
        above = t[max(0, c.start() - TODAY_REACH):c.start()]
        opens = list(_TODAY_OPEN.finditer(above))
        if not opens:
            continue
        seg = above[opens[-1].end():]
        if HEAD.search(seg) or not CLOCK.search(seg):
            continue
        entries, pos, bad = [], 0, []
        for k in CLOCK.finditer(seg):
            body = seg[pos:k.start()].strip(" .,;:|-•·*")
            pos = k.end()
            vendor = (_hm(k.group(1), k.group(2), k.group(3)),
                      _hm(k.group(4), k.group(5), k.group(6)) if k.group(4) else None)
            norm = norm_entry(body)
            if not body or len(body) > ENTRY_MAX or not re.search(r"[a-z]", norm):
                bad.append(f"today block: an unreadable entry ({body[:40]!r})")
                continue
            ws = body_windows(body, vendor)
            entries.append({"text": body, "norm": norm, "window": vendor, "windows": ws,
                            "unclear": clock_unclear(body, vendor, ws)})
        if seg[pos:].strip(" .,;:|-•·*"):
            bad.append(f"today block: words with no clock range ({seg[pos:].strip()[:60]!r})")
        return {"dates": [{"date": read, "entries": entries}] if entries else [], "view": (read, read),
                "misfits": bad + ([] if entries else ["today block: no entry"]), "chrome": "", "footer": "",
                "today": True, "region": seg}
    return None


# ------------------------------------------------------------------------------------------------ store
# Tables (store.py schema 17): rolling_entry (one row per page and entry: its accumulated state and the deals it
# wrote), rolling_cache (per site and entry text: the model's reading, or the stored row's terms it was seeded from),
# rolling_page (per page: the last read, its view, and why it did not fit).
SOURCE = "rolling"
EXTRACTOR = "rolling:v1"
MODEL = os.environ.get("ATLAS_MODEL_ROLLING") or "haiku"
CLASSIFY_BATCH = 30      # entries per model call (one page's new entries, at most this many)
LIST_FRESH_D = 14        # a site's specials list read this recently makes its home page's today block redundant
_EVENT_PATH = re.compile(r"/[^/?]*event", re.I)     # the vendor's events page has the same shape: not a specials list


def canon(url: str) -> str:
    from . import siblings
    return siblings.canon_url(url)


def site_of(url: str) -> str:
    from . import tiers
    return tiers.site_key(url)


def load_state(con, cu: str) -> tuple[dict, dict]:
    """({key: state}, {key: [deal ids]}) of a page (canonical URL)."""
    st, ids = {}, {}
    for r in con.execute("SELECT key, state, deal_ids FROM rolling_entry WHERE url=?", (cu,)):
        st[r[0]] = json.loads(r[1])
        ids[r[0]] = json.loads(r[2] or "[]")
    return st, ids


def save_state(con, cu: str, site: str, state: dict, ids: dict, now: str) -> None:
    con.execute("DELETE FROM rolling_entry WHERE url=?", (cu,))
    for k, s in state.items():
        con.execute("INSERT INTO rolling_entry (url, key, site, state, deal_ids, updated_at) VALUES (?,?,?,?,?,?)",
                    (cu, k, site, json.dumps(s, sort_keys=True), json.dumps(sorted(set(ids.get(k) or []))), now))


def cache_get(con, site: str, keys) -> dict[str, dict]:
    keys = list(keys)
    out = {}
    for i in range(0, len(keys), 400):
        part = keys[i:i + 400]
        for r in con.execute(f"SELECT key, cls FROM rolling_cache WHERE site=? AND key IN "
                             f"({','.join('?' * len(part))})", [site] + part):
            out[r[0]] = json.loads(r[1])
    return out


def cache_put(con, site: str, key: str, text: str, cls: dict, src: str, now: str) -> None:
    con.execute("INSERT OR REPLACE INTO rolling_cache (site, key, text, cls, src, at) VALUES (?,?,?,?,?,?)",
                (site, key, (text or "")[:600], json.dumps(cls, sort_keys=True), src, now))


def list_known(con, site: str, read: date) -> str | None:
    """The canonical URL of the site's specials list read within LIST_FRESH_D days, else None."""
    since = (read - timedelta(days=LIST_FRESH_D)).isoformat()
    r = con.execute("SELECT url FROM rolling_page WHERE site=? AND kind='list' AND misfit IS NULL AND read_on>=? "
                    "ORDER BY read_on DESC LIMIT 1", (site, since)).fetchone()
    return r[0] if r else None


def page_rows(con, cu: str) -> list[dict]:
    """The active venue deals whose refresh link (deal_refresh) or cited evidence is this page (canonical URL)."""
    host = cu.split("/")[0]
    out, seen = [], set()
    # (2026-12-21) the spellings of this page on file first (each table's url index), then only their rows: the same
    # rows in the same order as reading every active deal against LIKE (0.1-0.3 s, twice a specials page)
    for table, last in (("deal_refresh", ""), ("evidence", ", x.url")):
        urls = [u for (u,) in con.execute(f"SELECT DISTINCT url FROM {table} WHERE url LIKE ?", (f"%{host}%",))
                if canon(u) == cu]
        for i in range(0, len(urls), 400):
            part = urls[i:i + 400]
            for r in con.execute(f"SELECT d.*, x.url AS r_url FROM {table} x JOIN deals d USING(deal_id) WHERE x.url IN "
                                 f"({','.join('?' * len(part))}) AND d.status='active' AND d.scope='venue' "
                                 f"ORDER BY d.rowid{last}", part):
                if r["deal_id"] not in seen:
                    seen.add(r["deal_id"])
                    out.append(dict(r))
    return out


def quotes_of(con, ids) -> dict[str, list[str]]:
    ids = list(ids)
    out: dict[str, list[str]] = {}
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        for r in con.execute(f"SELECT deal_id, quote FROM evidence WHERE deal_id IN ({','.join('?' * len(part))}) "
                             f"AND quote IS NOT NULL AND quote<>''", part):
            out.setdefault(r[0], []).append(r[1])
    return out


def overridden(con, ids) -> set[str]:
    """Deals with any owner decision on file (deal_override, whatever its status): never touched here."""
    ids = list(ids)
    out = set()
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        out |= {r[0] for r in con.execute(f"SELECT DISTINCT deal_id FROM deal_override WHERE deal_id IN "
                                          f"({','.join('?' * len(part))})", part)}
    return out


def deal_id_of(owner: str, cu: str, key: str, row: dict) -> str:
    """A parser row's id: the venue, the page, the entry and the window (and the date of a one-off), not its days,
    so an offer keeps its id while its weekdays accumulate."""
    h = hashlib.sha1(json.dumps([owner, cu, key, row.get("start_time"), row.get("end_time"),
                                 row.get("valid_from")]).encode()).hexdigest()
    return "r" + h[:15]


def _quote_core(q: str | None) -> str:
    """A stored quote's words without a leading dated heading and the vendor's clock range."""
    n = norm_entry(q or "")
    n = re.sub(r"^(?:" + "|".join(_WEEKDAYS) + r") (?:" + "|".join(_MONTHS) + r") \d{1,2}(?:st|nd|rd|th) ", "", n)
    return re.sub(r"\s+", " ", re.sub(r"\b\d{2} \d{2} [ap]m(?: \d{2} \d{2} [ap]m)?\b", " ", n)).strip()


def match_rows(state: dict, rows: list[dict], quotes: dict[str, list[str]]) -> dict[str, list[str]]:
    """{entry key: [deal ids]}: the stored rows whose quote is this entry's words (the quote's core, at least 12
    characters, sits in the entry's norm or the entry's norm in the quote's core; the shortest such entry). Pure."""
    out: dict[str, list[str]] = {}
    for r in rows:
        best, score = None, None
        for q in quotes.get(r["deal_id"]) or []:
            c = _quote_core(q)
            if len(c) < 12:
                continue
            for k, s in state.items():
                n = s["norm"]
                # the entry's own words exactly, then an entry that holds the quote (the shortest), then the longest
                # entry the quote holds (a quote that ran on past its entry)
                sc = (0, 0) if c == n else (1, len(n)) if c in n else (2, -len(n)) if len(n) >= 12 and n in c else None
                if sc is not None and (score is None or sc < score):
                    best, score = k, sc
        if best:
            out.setdefault(best, []).append(r["deal_id"])
    return out


def seed_cls(row: dict, entry_text: str) -> dict | None:
    """A stored row's terms as the reading of the entry it was read from (no model call): its type and items. None
    when the row prints a price the entry's words do not (it was read from more than this entry)."""
    try:
        items = json.loads(row.get("items") or "[]") if isinstance(row.get("items"), str) else (row.get("items") or [])
    except ValueError:
        items = []
    prices = {round(float(x), 2) for x in re.findall(r"\$\s?(\d+(?:\.\d\d)?)", (entry_text or "").lower())}
    for i in items:
        p = i.get("price") if isinstance(i, dict) else None
        if isinstance(p, (int, float)) and round(float(p), 2) not in prices:
            return None
    keep = [{"name": str(i.get("name") or "")[:60], "price": i.get("price"), "regular_price": i.get("regular_price")}
            for i in items if isinstance(i, dict) and str(i.get("name") or "").strip()]
    return {"kind": "offer", "deal_type": row.get("deal_type") or "special", "items": keep[:12], "label": None,
            "categories": [], "why": f"seeded from stored row {row['deal_id']}"}


CLASSIFY_PROMPT = """A restaurant or bar's own specials page lists entries day by day. For each entry below (its words \
exactly as the page prints them; its days and hours are known and are NOT your concern), say what it is:
- offer: a special, discount, happy hour, deal price or promotion a customer can get (a price for a named item or \
group of items on the specials list counts: "$5 16oz cans", "half off wings", "happy hour $1 off drafts").
- menu_item: a regular menu item at its everyday price, or a dish description with no price or saving.
- event: an event, entertainment or game listing with no offer in it (trivia, live music, karaoke, a game on TV), \
or a ticketed event.
- other: anything else (a notice, a closure, a charity donation, an ad for the venue).
For an offer give: deal_type (one of {types}); items: the offer's items with their prices as the entry prints \
them (price null when none is printed; regular_price only when the entry prints the usual price); categories \
(drinks, food, coffee, dessert); label: at most 80 characters naming the offer with its prices, in the entry's own \
words, with NO days, dates or hours ("$5 16oz Montucky Cold Snap cans", "Happy hour: $1 off drafts, $5 wells"). \
For any other kind, items is [] and label null. Use only each entry's own words.

Venue: {venue}
ENTRIES:
{entries}"""
CLASSIFY_SCHEMA = {
    "type": "object",
    "properties": {"entries": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"}, "kind": {"type": "string", "enum": ["offer", "menu_item", "event", "other"]},
            "deal_type": {"type": ["string", "null"]},
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "price": {"type": ["number", "null"]},
                "regular_price": {"type": ["number", "null"]}}, "required": ["name", "price"]}},
            "categories": {"type": "array", "items": {"type": "string"}},
            "label": {"type": ["string", "null"]}},
        "required": ["id", "kind", "deal_type", "items", "categories", "label"]}}},
    "required": ["entries"]}


def classify(venue: dict, entries: list[tuple[str, str]]) -> tuple[dict[str, dict], dict]:
    """One model call over (key, entry text) pairs: {key: {kind, deal_type, items, categories, label}} and the
    call's meta (cost_usd, error). Never days or hours."""
    from .. import llm
    from . import discover, store
    ids = {f"e{n + 1}": k for n, (k, _t) in enumerate(entries)}
    prompt = CLASSIFY_PROMPT.format(types=", ".join(store.DEAL_TYPES), venue=venue.get("name") or "?",
                                    entries="\n".join(f"e{n + 1}: {t[:600]}" for n, (_k, t) in enumerate(entries)))
    meta: dict = {}
    try:
        got = llm.extract(prompt, CLASSIFY_SCHEMA, model=MODEL, timeout=discover.EXTRACT_TIMEOUT_S, meta=meta,
                          offpath=True)
    except Exception as ex:  # noqa: BLE001 - no reading: the entries wait for the next morning
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return {}, meta
    return read_classified(got, ids), meta


def read_classified(got, ids: dict[str, str]) -> dict[str, dict]:
    """The model's answer, checked: {entry key: reading} for the ids it answered with a known kind. Pure."""
    from . import store
    out = {}
    rows = got.get("entries") if isinstance(got, dict) else None
    for e in rows if isinstance(rows, list) else []:
        if not isinstance(e, dict) or e.get("id") not in ids or e.get("kind") not in ("offer", "menu_item", "event",
                                                                                    "other"):
            continue
        dt = e.get("deal_type") if e.get("deal_type") in store.DEAL_TYPES else "special"
        items = [{"name": str(i.get("name") or "")[:60],
                  "price": i.get("price") if isinstance(i.get("price"), (int, float)) else None,
                  "regular_price": i.get("regular_price") if isinstance(i.get("regular_price"), (int, float)) else None}
                 for i in e.get("items") or [] if isinstance(i, dict) and str(i.get("name") or "").strip()][:12]
        out[ids[e["id"]]] = {"kind": e["kind"], "deal_type": dt, "items": items,
                             "categories": [c for c in e.get("categories") or [] if c in store.CATEGORIES],
                             "label": str(e.get("label") or "")[:110] or None, "why": "model"}
    return out


# ---- one page
def read_page(con, url: str, text: str, read: date, owner: str | None, home: bool = False) -> dict | None:
    """Parse one read page and accumulate its offers (nothing written). A specials list -> kind 'list'; a home page
    -> its today-only block: kind 'today' when the site has no specials list read lately, else 'home' (the list is
    preferred: the block's entries only drop out of the change trigger, and stored rows quoting them are replaced by
    the list's). Returns the work for write_page, with `skip`: the deals on the page that the change checker must
    leave to this module; None when the page is not one of these."""
    cu, site = canon(url), site_of(url)
    if home:
        p = parse_today(text, read)
        if not p:
            return None
        lst = list_known(con, site, read)
        kind = "home" if lst else "today"
    else:
        if _EVENT_PATH.search(url):
            return None
        p = parse(text, read)
        if not p:
            return None
        kind, lst = "list", None
    work = {"url": url, "canon": cu, "site": site, "kind": kind, "read": read, "owner": owner, "parsed": p,
            "fits": fits(p), "misfits": p["misfits"][:6], "skip": set(), "owned": set()}
    if not work["fits"]:
        return work
    rows = [r for r in page_rows(con, cu)]
    quotes = quotes_of(con, [r["deal_id"] for r in rows])
    if kind == "home":
        return _as_home(con, work, lst, {}, rows, quotes)
    prev, ids = load_state(con, cu)
    state = accumulate(prev, p, read)
    owned = {i for v in ids.values() for i in v}
    legacy = [r for r in rows if r["deal_id"] not in owned]
    m = match_rows(state, legacy, quotes)
    first, last = p["view"]
    view_wds = {(first + timedelta(days=i)).weekday() for i in range((last - first).days + 1)}
    region = p.get("region") if kind == "today" else None
    outside = (p.get("chrome") or "") + " " + (p.get("footer") or "")
    keep_old = set()
    matched = {i for v in m.values() for i in v}
    for r in legacy:
        if r["deal_id"] in matched:
            continue
        cores = [_quote_core(q) for q in quotes.get(r["deal_id"]) or []]
        if kind == "today":
            # a home page: only the block's own rows are this module's
            keep_old.add(r["deal_id"])
        elif any(len(c) >= 12 and c in norm_entry(outside) for c in cores):
            keep_old.add(r["deal_id"])          # a line outside the list (a page heading): the change checker's
    work.update(state=state, ids=ids, rows=rows, matched=m, prev_ids=ids, owned=owned,
                legacy=[r for r in legacy if r["deal_id"] not in keep_old], view_wds=view_wds, region=region)
    work["skip"] = owned | {r["deal_id"] for r in work["legacy"]}
    return work


def _days(v) -> list[int] | None:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return v if isinstance(v, list) else None


def _terms_on() -> bool:
    """(review of #93, 2026-12-04) the row-terms rules here (printed prices, today-block days) follow ATLAS_HOLD_TERMS"""
    from . import row_terms
    return row_terms.on()


def printed_items(items: list[dict], entry_text: str) -> list[dict]:
    """(2026-11-30) The reading's items with a regular price only where the entry's own words print it: a reading
    seeded from an old model row carried that row's "regular $9" onto the entry "$ 8 misguided marg $7 cab ..." (the
    11-30 blind read, Brazen Head: the page's happy-hour prices stored as regular prices). Pure."""
    prices = {round(float(x), 2) for x in re.findall(r"\$\s?(\d+(?:\.\d\d)?)", (entry_text or "").lower())}
    out = []
    for i in items:
        i = dict(i)
        rp = i.get("regular_price")
        if isinstance(rp, (int, float)) and round(float(rp), 2) not in prices:
            i["regular_price"] = None
        out.append(i)
    return out


def raw_row(venue: dict, url: str, s: dict, cls: dict, row: dict, did: str) -> dict:
    """One parsed offer row in discover's extraction-row shape, with its schedule fixed (`_fixed`: ingest keeps these
    days, hours and dates whatever its own checks read) and its id (`_fixed_id`)."""
    days = row["days"] if row.get("days") and len(row["days"]) < 7 else None
    fixed = {"days": days, "start_time": row.get("start_time"), "end_time": row.get("end_time"),
             "valid_from": row.get("valid_from"), "valid_to": row.get("valid_to")}
    title = title_of(label_of(s.get("text") or "", cls), dict(row, days=days))
    return {"venue_name": venue.get("name"), "address": venue.get("addr") or "", "venue_website": venue.get("website"),
            "named_location": None, "named_venue": None, "title": title, "summary": title,
            "items": (printed_items(cls.get("items") or [], s.get("text") or "") if _terms_on() else
                      [dict(i) for i in cls.get("items") or []]),
            "deal_type": cls.get("deal_type") or "special",
            "dayparts": [], "categories": list(cls.get("categories") or []), "when_quote": None, "gates": [],
            "code": None, "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
            "evidence": [{"url": url, "kind": "venue_site", "quote": quote_of(s), "source_date": None}],
            "_venue_id": venue["venue_id"], "_pin_venue": True, "_from_page": True, "_extractor": EXTRACTOR,
            "_fixed": fixed, "_fixed_id": did, **fixed}


# (review of #78) one offer worded differently from day to day ("cocktail happy hour 'til 6pm. $2 off!" on Thursday,
# "happy hour 'til 6pm! take $2 off select cocktails" on Wednesday): on the blind read 14 of 47 wrong rows on these
# pages came back as two to four rows of one offer, each on the days of its wording. Entries are one family when they
# are listed on different weekdays, print the same prices (at least one), share at least 80% of the shorter one's
# words (four or more; plurals and filler words aside), are not notices or unclear, and no reading says one is an
# offer and the other is not. The family's words are its shortest member's (true on every day it is listed: a
# longer wording may name an item only one day has) and so is its reading; its days are its members', each with its
# own window, so "Mon-Thu 3-6pm" and "Fri 12-6pm" are two rows of one family, not five rows of five wordings.
_FAM_STOP = frozenset("the a an and or our all with like for at of on in to take get enjoy join us many more is are be "
                      "your you we it its this that from til till until every each s come try".split())
FAMILY_SHARE = 0.8
FAMILY_MIN_WORDS = 4


def _fam_words(norm: str) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in (norm or "").split() if w not in _FAM_STOP}


def _fam_prices(norm: str) -> frozenset:
    return frozenset(re.findall(r"\$\d+(?:\.\d+)?|\d+(?:\.\d+)?%", norm or ""))


def families(state: dict, cls: dict) -> tuple[dict, dict, dict]:
    """(fstate, fcls, members): the page's live offers with near-identical wordings joined (module notes above).
    fstate {family key: state}, family key = the smallest member key (a lone entry keeps its own key, so its ids do
    not move); fcls {family key: reading} (its shortest member's, else none: it waits); members {family key: [entry
    keys]}. Pure."""
    live = sorted(k for k, s in state.items() if not s.get("ended") and s.get("days"))
    info = {}
    for k in live:
        s = state[k]
        ok = not s.get("unclear") and not notice(s.get("text") or "")
        info[k] = (ok, _fam_words(s["norm"]), _fam_prices(s["norm"]), set(s["days"]))
    parent = {k: k for k in live}
    days_of = {k: set(info[k][3]) for k in live}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def kind(k):
        c = cls.get(k)
        return (c.get("kind"), c.get("deal_type")) if c else None
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            (oka, wa, pa, _da), (okb, wb, pb, _db) = info[a], info[b]
            if not (oka and okb and pa and pa == pb):
                continue
            small = min(len(wa), len(wb))
            if small < FAMILY_MIN_WORDS or len(wa & wb) < FAMILY_SHARE * small:
                continue
            ka, kb = kind(a), kind(b)
            if ka and kb and ka != kb:
                continue
            ra, rb = find(a), find(b)
            if ra == rb or days_of[ra] & days_of[rb]:
                continue
            if any(kind(x) and kind(y) and kind(x) != kind(y) for x in live if find(x) == ra
                   for y in live if find(y) == rb):
                continue
            lo, hi = sorted((ra, rb))
            parent[hi] = lo
            days_of[lo] |= days_of[hi]
    members: dict[str, list[str]] = {}
    for k in live:
        members.setdefault(find(k), []).append(k)
    fstate, fcls = {}, {}
    for fk, ks in members.items():
        if len(ks) == 1:
            fstate[fk] = state[fk]
            if fk in cls:
                fcls[fk] = cls[fk]
            continue
        rep = min(ks, key=lambda k: (len(state[k]["text"]), k))
        days: dict = {}
        for k in ks:
            days.update(json.loads(json.dumps(state[k]["days"])))
        fstate[fk] = {"text": state[rep]["text"], "norm": state[rep]["norm"], "days": days,
                      "dates": sorted({x for k in ks for x in state[k].get("dates") or []}), "ended": None,
                      "members": sorted(ks), "rep": rep}
        if rep in cls:
            fcls[fk] = cls[rep]
        else:
            # the shortest wording has no reading: another member's (a model reading first), its items cut to those
            # the shortest wording names, and no label (the title is the shortest wording's words)
            got = sorted((k for k in ks if k in cls), key=lambda k: (0 if cls[k].get("why") == "model" else 1,
                                                                    len(state[k]["text"]), k))
            if got:
                c = json.loads(json.dumps(cls[got[0]]))
                words = set(state[rep]["norm"].split())
                c["items"] = [i for i in c.get("items") or [] if any(
                    len(w) >= 4 and w in words for w in norm_entry(str(i.get("name") or "")).split())]
                c["label"] = None
                fcls[fk] = c
    return fstate, fcls, members


def entry_days(text: str) -> list[int] | None:
    """(2026-11-30) The weekdays an entry's own words state for it ("every monday", "mon-fri", "taco tuesday", "daily":
    all seven), else None. Pure."""
    from . import discover
    t = plain_words(text or "")
    # (review of #93) "daily" only as a schedule ("available daily from 5 pm", "daily!", "daily 3-6pm"), never a dish's
    # word: "daily vegetable" / "daily veg" made Chicken Pie Shop's Sunday turkey dinner card an every-day row
    if re.search(r"\b(?:every\s?day|nightly|7 days a week|seven days a week|all week)\b|"
                 r"\bdaily\b(?!\s+[a-z])|\bdaily\s+(?:from|until|till|at|after|before|between|starting|only|in|on|"
                 r"and|or|happy\s?hours?|brunch|breakfast|lunch|dinner)\b", t, re.I) and \
            not re.search(r"\bdaily (?:\w+ )?specials?\b", t, re.I):
        return list(range(7))
    d = discover.days_from_text(t)
    return sorted(set(d)) if d else None


def today_rows(s: dict, days: list[int]) -> list[dict]:
    """(2026-11-30) The rows of a today-block entry whose words state its days: those days, with the window(s) of the
    latest morning it was listed (the block shows one day, so earlier mornings' windows are older). Pure."""
    if s.get("ended") or not s.get("days"):
        return []
    last = max(s["days"].values(), key=lambda x: str(x.get("seen") or ""))
    out = []
    for w in last.get("windows") or [[None, None]]:
        out.append({"days": sorted(set(days)), "start_time": w[0], "end_time": w[1], "valid_from": None,
                    "valid_to": None})
    return out


def plan(work: dict, cls: dict[str, dict], owners: list[str], held: set[str]) -> dict:
    """What a page's offers say to store, before any write: {rows: [(owner, key, row, id)], waiting: [keys],
    not_offer: [keys], unclear: [keys]} over its families (work['fstate'] when set, else each entry alone; cls is
    then the families' readings). held: (owner, key) pairs an owner decision on a stored row of that entry keeps
    from being written again. An entry that is a notice (postponed, cancelled, closed) is never an offer, whatever
    its reading; one whose clock is unclear (clock_unclear) is held. The id is per site, not per URL, so two URLs of
    one list write one set of rows. `notice` lists the notice entries (also in not_offer): a notice is about one
    date, not a reading of the offer, so the stored rows it matches are kept (write_page).
    (2026-11-30, docs/DECISIONS.md "Row terms the page states") A home page's today-only block (kind 'today') shows
    the current day's entries under no weekday: the weekdays accumulated across mornings are only the days the page
    was read on (the 11-30 blind read: seven rows served "Mon & Fri", "Mon", "Mon, Fri & Sun" from undated cards).
    Such an entry gets a row only when its own words state its days (entry_days: "every monday", "mon-fri", "daily"),
    with those days; else it is `undated`: no row is written, and the rows stored for it are held, not served
    (write_page). Pure."""
    out = {"rows": [], "waiting": [], "not_offer": [], "unclear": [], "notice": [], "undated": []}
    today_block = work.get("kind") == "today" and _terms_on()
    for k, s in sorted((work.get("fstate") or work["state"]).items()):
        if s.get("ended") or not s.get("days"):
            continue
        if notice(s.get("text") or ""):
            out["not_offer"].append(k)
            out["notice"].append(k)
            continue
        said = entry_days(s.get("text") or "") if today_block else None
        if today_block and said is None:
            out["undated"].append(k)
            continue
        if s.get("unclear"):
            out["unclear"].append(k)
            continue
        c = cls.get(k)
        if c is None:
            out["waiting"].append(k)
            continue
        if c.get("kind") != "offer":
            out["not_offer"].append(k)
            continue
        for r in (today_rows(s, said) if today_block else rows_of(s, work["read"])):
            for o in owners:
                if (o, k) not in held:
                    out["rows"].append((o, k, r, deal_id_of(o, work["site"], k, r)))
    return out


def write_page(con, work: dict, *, page_raw: str | None = None, classify_fn=None, spend=None, dry_run: bool = False,
               now: str | None = None) -> dict:
    """Store what a read page says (read_page's work): readings for its new entries (seeded from the stored rows
    that quote them, else classify_fn, one call per CLASSIFY_BATCH entries, else they wait), one row per offer and
    window through the normal ingest (schedule fixed), and retirements: this module's earlier rows the page no longer
    supports, and the change checker's rows of the page that these replace (never a row with an owner decision).
    dry_run: the same plan, nothing written, no call. Returns counts and the plan. Caller commits."""
    from . import store
    now = now or store.now_iso()
    res = {"url": work["url"], "kind": work["kind"], "fits": work["fits"], "calls": 0, "cost_usd": 0.0,
           "seeded": 0, "classified": 0, "waiting": 0, "not_offer": 0, "rows": 0, "stored": 0, "retired_own": 0,
           "replaced": 0, "kept_override": 0, "refused": 0, "planned": [], "pending": [], "retired_ids": [],
           "stored_ids": []}
    if not work["fits"]:
        if not dry_run:
            _page_note(con, work, now, None)
        return res
    if work["kind"] == "home":
        return _write_home(con, work, res, dry_run, now)
    site = work["site"]
    state = work["state"]
    rows_by_id = {r["deal_id"]: r for r in work["rows"]}
    live = [k for k, s in state.items() if not s.get("ended") and s.get("days")]
    cls = cache_get(con, site, live)
    seeds = work.get("seeds") or {}
    # seed: an entry a stored row quotes takes that row's terms (no call), only when the entry's words state terms
    # (offer_terms) and it is not a notice: a times-only happy hour or a "postponed" line waits for a reading
    for k in live:
        if k in cls:
            continue
        if k in seeds:                          # (a rebuild's first pass: seeded from another page of the site)
            cls[k] = seeds[k]
            res["seeded"] += 1
            if not dry_run:
                cache_put(con, site, k, state[k]["text"], seeds[k], "seed:" + str(seeds[k].get("why", ""))[-16:], now)
            continue
        if not offer_terms(state[k]["text"]) or notice(state[k]["text"]):
            continue
        for i in work["matched"].get(k) or []:
            c = seed_cls(rows_by_id[i], state[k]["text"])
            if c:
                cls[k] = c
                res["seeded"] += 1
                if not dry_run:
                    cache_put(con, site, k, state[k]["text"], c, f"seed:{i}", now)
                break
    # (review of #78) near-identical wordings of one offer are one family: one reading, one row per window
    fstate, fcls, members = families(state, cls)
    fam_of = {k: fk for fk, ks in members.items() for k in ks}
    # the model reads only what no family member's reading answers: a lone entry, or a family's words (its shortest)
    # (2026-11-30) never a today-block entry that states no days of its own: it gets no row whatever it is
    need = [fstate[fk].get("rep", fk) for fk in fstate if fk not in fcls and not notice(fstate[fk].get("text") or "")
            and not fstate[fk].get("unclear") and not (work["kind"] == "today" and _terms_on() and
                                                       entry_days(fstate[fk].get("text") or "") is None)]
    if need and classify_fn and not dry_run:
        venue = _venue(con, work["owner"])
        for i in range(0, len(need), CLASSIFY_BATCH):
            part = need[i:i + CLASSIFY_BATCH]
            got, meta = classify_fn(venue, [(k, state[k]["text"]) for k in part])
            if got is None:
                break                               # no room for the call: the rest wait
            res["calls"] += 1
            c = float(meta.get("cost_usd") or 0)
            res["cost_usd"] += c
            if spend:
                spend(c)
            for k, v in (got or {}).items():
                if k not in state:
                    continue
                cls[k] = v
                res["classified"] += 1
                cache_put(con, site, k, state[k]["text"], v, "model", now)
        fstate, fcls, members = families(state, cls)
        fam_of = {k: fk for fk, ks in members.items() for k in ks}
    fmatched: dict[str, list[str]] = {}
    for k, ids in work["matched"].items():
        fk = fam_of.get(k, k)
        fmatched.setdefault(fk, [])
        fmatched[fk] += [i for i in ids if i not in fmatched[fk]]
    # owners: the page's reader and every venue record whose rows this page holds
    owners = sorted({o for o in [work["owner"]] + [r["venue_id"] for r in work["rows"]] if o})
    over = overridden(con, rows_by_id)
    # an owner's restore of a stored row keeps the parser from writing a second row of that entry for that venue; a
    # rejection or an unserve does not (the parser's row of the same page line inherits it: overrides.on_upsert)
    from . import overrides
    hold = over - set(overrides.in_force(con, list(over)))
    held = {(rows_by_id[i]["venue_id"], k) for k, ids in fmatched.items() for i in ids if i in hold}
    pl = plan(dict(work, fstate=fstate), fcls, owners, held)
    # (2026-11-30) an undated today-block entry, like an unclear one, writes nothing and keeps the rows it matches
    keep_keys = set(pl["unclear"]) | set(pl["undated"])
    res.update(waiting=len(pl["waiting"]), not_offer=len(pl["not_offer"]), rows=len(pl["rows"]),
               unclear=len(pl["unclear"]), undated=len(pl["undated"]),
               families=sum(1 for ks in members.values() if len(ks) > 1))
    res["planned"] = [{"owner": o, "key": k, "id": did, **r, "text": fstate[k]["text"][:200],
                       "members": members.get(k, [k]),
                       "title": title_of(label_of(fstate[k]["text"], fcls.get(k)),
                                         dict(r, days=r["days"] if len(r["days"]) < 7 else None))}
                      for o, k, r, did in pl["rows"]]
    # (for the report) what a waiting entry will be stored as once it is read as an offer: its schedule is known now
    res["pending"] = [{"key": k, **r, "text": fstate[k]["text"][:200],
                       "title": title_of(label_of(fstate[k]["text"], None),
                                         dict(r, days=r["days"] if len(r["days"]) < 7 else None))}
                      for k in pl["waiting"] for r in rows_of(fstate[k], work["read"])]
    res["unclear_entries"] = [{"key": k, "text": fstate[k]["text"][:200], "why": fstate[k].get("unclear")}
                              for k in pl["unclear"]]
    stored: set[str] = set()
    if not dry_run and pl["rows"]:
        stored = _ingest(con, dict(work, state=fstate), pl["rows"], fcls, page_raw)
    elif dry_run:
        stored = {did for _o, _k, _r, did in pl["rows"]}
    res["stored"] = len(stored)
    res["refused"] = len(pl["rows"]) - len(stored)
    res["stored_ids"] = sorted(stored)
    new_ids: dict[str, list[str]] = {}
    inherited: set[tuple] = set()           # (venue, family) whose parser rows start under an owner's hold
    for o, k, r, did in pl["rows"]:
        if did in stored:
            new_ids.setdefault(k, []).append(did)
            # the owner's rejection or unserve of a stored row of this entry, at this venue, holds for the parser's
            for i in fmatched.get(k) or []:
                if i in over and i not in hold and rows_by_id[i]["venue_id"] == o:
                    if dry_run:
                        inherited.add((o, k))
                    elif overrides.inherit(con, did, i, "rolling: the parser's row of the same page entry") or \
                            overrides.in_force(con, [did]).get(did):
                        # (2026-11-29) not when the hold was not passed on (overrides.inherit: a row with other terms)
                        inherited.add((o, k))
                    break
    # (a family's rows are every member's: kept on file per entry, so a member that ends does not retire them)
    entry_ids = {k: list(new_ids.get(fam_of.get(k, k)) or []) for k in state}
    # retire this module's earlier rows the page no longer supports (never one another URL of the site still holds)
    others = _held_elsewhere(con, site, work["canon"]) if not dry_run else set()
    res["held_undated"] = 0
    res["held_undated_ids"] = []
    for k, ids in work["prev_ids"].items():
        for i in ids:
            if i in stored or i in over or i not in rows_by_id or i in others:
                continue
            fk = fam_of.get(k, k)
            if fk in pl["waiting"] or fk in keep_keys:
                # its family has no reading yet, or its clock became unclear: kept until it is decided
                entry_ids.setdefault(k, [])
                if i not in entry_ids[k]:
                    entry_ids[k].append(i)
                if fk in pl["undated"]:
                    # (2026-11-30) a row this module wrote for a today-block entry that names no weekday: its days are
                    # the mornings the page was read on. Held (doubt.py terms_doubt), not retired: the stored terms stay
                    # on file, nothing new is guessed, and the retirement paths are left as they are
                    res["held_undated"] += 1
                    res["held_undated_ids"].append(i)
                    if not dry_run:
                        from . import row_terms
                        row_terms.mark(con, i, "today_box", f"today_box: {work['url']}'s today-only block names no "
                                       f"weekday for {str(state.get(k, {}).get('text') or '')[:80]!r}", now)
                continue
            res["retired_own"] += 1
            res["retired_ids"].append(i)
            if not dry_run:
                why = ("rolling: no longer listed when its weekday came round" if state.get(k, {}).get("ended") or
                       not state.get(k, {}).get("days") else "rolling: the offer's window, validity or wording moved")
                _retire(con, i, work["url"], why, now, (new_ids.get(fk) or [None])[0])
    # retire the change checker's rows these replace
    stored_days: dict[str, set[int]] = {}
    for o, k, r, did in pl["rows"]:
        if did in stored:
            stored_days.setdefault(k, set()).update(r["days"])
    res["kept_refused"] = res["kept_uncovered"] = res["kept_notice"] = 0
    for r in work["legacy"]:
        i = r["deal_id"]
        if i in over:
            res["kept_override"] += 1
            continue
        k = next((k for k, ids in fmatched.items() if i in ids), None)
        if k is not None and k in pl["notice"]:
            # (2026-11-27, after #78) its entry is a notice for one date ("postponed: daily happy hour | $7 sangria,
            # margaritas, & mimosas"): no evidence about the standing offer either way. Cafe Bloom's daily happy hour
            # was retired "not an offer" with no replacement on the first rebuild. Kept, as for a waiting entry.
            # (review of #79) Kept but HELD, not served: the page says the offer is off for now (Cafe Bloom's home
            # page, read the same week: "while we renew our liquor license, our bar is temporarily dry"), so serving
            # its standing terms would send someone for sangria the venue cannot pour. Not retired either: a notice is
            # temporary. deal_refresh how 'kept:notice' (doubt.py reason `notice`); cleared when a later read no
            # longer matches the row to a notice
            res["kept_notice"] += 1
            if not dry_run:
                hold_notice(con, i, work["url"], ((work.get("fstate") or work["state"]).get(k) or {}).get("text"), now)
            continue
        if not dry_run:
            clear_notice(con, i)
        if k is not None and (k in pl["waiting"] or k in keep_keys):
            continue                                  # its entry has no reading (or no clear clock): the row stays
        mine = [did for o, k2, _r, did in pl["rows"] if o == r["venue_id"] and k2 == k and did in stored]
        if k is not None and ((r["venue_id"], k) in inherited or (mine and not dry_run and all(
                con.execute("SELECT 1 FROM deal_override WHERE deal_id=? AND inherited_from IS NOT NULL", (x,)).fetchone()
                for x in mine))):
            # (review of #78) the parser's rows of this entry at this venue start unserved (they inherit an owner's
            # unserve of another stored row of the same entry): a served row is not retired for an unserved one (30
            # served rows on the first rebuild, Maggie Mae's among them; also when another URL of the site made them
            # inherit it); kept while that decision stands (owner review)
            res["kept_held"] = res.get("kept_held", 0) + 1
            continue
        if k is not None and k not in pl["not_offer"] and not new_ids.get(k):
            # (review of #78) ingest refused every row of its entry ("50% appetizer": no_basis): the stored row is
            # not retired for a replacement that was never written (28 offers lost so on the first rebuild)
            res["kept_refused"] += 1
            continue
        if k is None:
            d = _days(r.get("days"))
            if d is not None and not set(d) & work["view_wds"]:
                continue                              # its weekday is not in view: not evidence either way yet
            if pl["waiting"] or keep_keys:
                # an entry of the page has no reading yet and may be this row's offer in other words: kept until every
                # entry is read (the next run), so a reworded offer is never left with no row in between
                continue
        elif (pl["waiting"] or keep_keys) and k not in pl["not_offer"]:
            d = _days(r.get("days"))
            if not set(d if d is not None else range(7)) <= stored_days.get(k, set()):
                # (review of #78) the row's days reach past its entry's ("Mon-Thu" matched to a Fri/Sat entry while the
                # Mon-Thu entries wait for a reading): kept until every entry of the page is read
                res["kept_uncovered"] += 1
                continue
        res["replaced"] += 1
        res["retired_ids"].append(i)
        if not dry_run:
            rep = (new_ids.get(k) or [None])[0] if k else None
            why = ("rolling_replaced: the specials list read by its own structure" + (
                "" if k else "; the entry is not listed on a day in view") + (
                "; not an offer" if k in pl["not_offer"] else ""))
            _retire(con, i, work["url"], why, now, rep)
    if not dry_run:
        save_state(con, work["canon"], site, state, entry_ids, now)
        _page_note(con, work, now, res)
    return res


def _held_elsewhere(con, site: str, cu: str) -> set[str]:
    """The deal ids another URL of the site holds for a live entry (parser ids are per site: two URLs of one list
    write the same rows, and one URL's read never retires a row the other still lists)."""
    out: set[str] = set()
    for st, ids in con.execute("SELECT state, deal_ids FROM rolling_entry WHERE site=? AND url<>?", (site, cu)):
        s = json.loads(st)
        if not s.get("ended") and s.get("days"):
            out |= set(json.loads(ids or "[]"))
    return out


def _write_home(con, work, res, dry_run, now) -> dict:
    """A home page's today block on a site whose specials list is read: the stored rows quoting the block are
    replaced by the list's rows of the same entries (when the list holds them)."""
    over = overridden(con, [r["deal_id"] for r in work["legacy"]])
    for r in work["legacy"]:
        if r["deal_id"] in over:
            res["kept_override"] += 1
            continue
        k = next(k for k, ids in work["matched"].items() if r["deal_id"] in ids)
        reps = work["ids"].get(k) or []
        rep = reps[0] if reps else None
        if not rep:
            continue
        if all(con.execute("SELECT 1 FROM deal_override WHERE deal_id=?", (x,)).fetchone() for x in reps):
            # (review of #78) the list's rows of this entry are all under an owner decision (inherited): a served row is
            # not retired for them
            res["kept_held"] = res.get("kept_held", 0) + 1
            continue
        res["replaced"] += 1
        res["retired_ids"].append(r["deal_id"])
        if not dry_run:
            _retire(con, r["deal_id"], work["url"], "rolling_replaced: the today block of a site whose specials list "
                    "is read", now, rep)
    if not dry_run:
        _page_note(con, work, now, res)
    return res


def _venue(con, vid: str | None) -> dict:
    r = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone() if vid else None
    return dict(r) if r else {"venue_id": vid}


def _ingest(con, work: dict, rows: list[tuple], cls: dict, page_raw: str | None) -> set[str]:
    """The planned rows through discover.ingest, one call per owner, the page's text in the fetch cache (no request).
    Returns the ids stored."""
    import time
    from .. import livefetch as lf
    from . import discover
    stored: set[str] = set()
    by_owner: dict[str, list] = {}
    for o, k, r, did in rows:
        by_owner.setdefault(o, []).append((k, r, did))
    for o, part in by_owner.items():
        v = _venue(con, o)
        if v.get("lat") is None:
            continue
        raws = [raw_row(v, work["url"], work["state"][k], cls[k], r, did) for k, r, did in part]
        if page_raw:
            lf.CACHE.put(lf.Page(work["url"], 200, work["url"], page_raw, time.time(), 0.0, content_type="text/html"))
        con.commit()
        local = work["read"].isoformat()
        ing = discover.ingest(f"{SOURCE}:{work['canon'][:80]}", raws, scope="venue", today=local,
                              centre=(v["lat"], v["lon"]), expire=False, capture=False)
        got = set(ing.get("deal_ids") or ())
        stored |= {did for _k, _r, did in part if did in got}
    return stored


def _retire(con, did: str, url: str, why: str, now: str, new_id: str | None) -> None:
    """Expire one row (logged: deal_change `replaced` when a parser row takes its place, else `expired`)."""
    from . import writer
    before = writer.terms_of(con, did)
    writer.set_status(con, did, "expired", source=SOURCE, reason=why, url=url, checked_at=now)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", why[:300]))
    con.execute("UPDATE deal_refresh SET verdict='expired', checked_at=?, reason=? WHERE deal_id=?",
                (now, why[:400], did))
    if new_id:
        writer.log_change(con, did, "replaced", SOURCE, before, writer.terms_of(con, new_id), url, reason=why,
                          extractor=EXTRACTOR, new_id=new_id)


NOTICE_HOW = "kept:notice"


def hold_notice(con, did: str, url: str, text: str | None, now: str) -> None:
    """(review of #79) Hold a stored row its page lists under a notice ("postponed: daily happy hour ..."): deal_refresh
    verdict 'expiring', how 'kept:notice' (doubt.py reason `notice`: not served, not retired). The time the hold began
    is kept across mornings (an owner `restore` made after it wins). Idempotent; the caller commits."""
    why = f"rolling: the page lists it under a notice: {str(text or '')[:200]}"
    r = con.execute("SELECT how, verdict_at FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    if r is None:
        con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, reason, verdict_at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (did, url, now, "expiring", NOTICE_HOW, now, why, now))
        return
    began = r[1] if r[0] == NOTICE_HOW and r[1] else now
    con.execute("UPDATE deal_refresh SET verdict='expiring', how=?, checked_at=?, reason=?, verdict_at=? WHERE deal_id=?",
                (NOTICE_HOW, now, why, began, did))


def clear_notice(con, did: str) -> None:
    """Lift a notice hold (the row is no longer matched to a notice): the refresh judges the row afresh."""
    con.execute("UPDATE deal_refresh SET verdict=NULL, how=NULL, reason=NULL, verdict_at=NULL WHERE deal_id=? AND how=?",
                (did, NOTICE_HOW))


# ---- the morning refresh (refresh._page / refresh._run)
_RAW_CLOCK = re.compile(r"\d\d:\d\d\s?[ap]m", re.I)
def on_read(con, t: dict, raw: str, now: str | None = None) -> dict | None:
    """refresh._page's hook for one readable page: the work for write_page when the page is a rolling specials list
    (or a home page's today block) that fits, else None (a page that has the vendor's headings and does not fit is
    noted in rolling_page and left to the change checker)."""
    from . import store, tiers, verify
    if not raw or not _RAW_CLOCK.search(raw):
        return None                         # (cheap) no clock in the vendor's format anywhere on the page
    u, owner = t["url"], t.get("owner")
    v = _venue(con, owner)
    if v.get("lat") is None:
        return None
    try:
        from . import discover
        read = discover._local_today(v["lat"], v["lon"]).date()
    except Exception:  # noqa: BLE001
        return None
    text = verify.page_text(raw)
    work = read_page(con, u, text, read, owner, home=tiers.page_role(u) == "home")
    if work is None:
        return None
    if not work["fits"]:
        _page_note(con, work, now or store.now_iso(), None)
        return None
    return work


def outside(work: dict | None, kept: list[int], blocks: list[str]) -> list[int]:
    """The change trigger's blocks that lie outside what this module reads: on a list, every block that carries a
    dated heading or a clock range or sits inside an entry; on a home page, the blocks inside its today block."""
    if not work or not kept:
        return kept
    if work["kind"] == "list":
        region = " ".join(e["norm"] for d in work["parsed"]["dates"] for e in d["entries"])
    else:
        region = norm_entry(work.get("region") or work["parsed"].get("region") or "")
    out = []
    for i in kept:
        b = (blocks[i] or "").lower()
        n = norm_entry(CLOCK.sub(" ", HEAD.sub(" ", b)))
        if (work["kind"] == "list" and (HEAD.search(b) or CLOCK.search(b))) or (len(n) >= 6 and n in region):
            continue
        out.append(i)
    return out


def run(con, items: list[tuple[dict, str]], *, room=None, spend=None, extract: bool = True) -> dict:
    """refresh._run's step after the fetch: write_page for every rolling page this run read. The model is asked
    only for entries never read on that site, while room() says the run may start a call."""
    tot = {"pages": 0, "lists": 0, "today": 0, "home": 0, "seeded": 0, "classified": 0, "waiting": 0, "not_offer": 0,
           "kept_notice": 0, "undated": 0, "held_undated": 0, "rows": 0, "stored": 0, "retired_own": 0, "replaced": 0,
           "kept_override": 0, "calls": 0, "cost_usd": 0.0,
           "errors": 0}

    def ask(venue, entries):
        if not extract or (room and room()):
            return None, {}
        return classify(venue, entries)
    for work, raw in items:
        try:
            r = write_page(con, work, page_raw=raw, classify_fn=ask, spend=spend)
        except Exception as ex:  # noqa: BLE001 - one page's failure leaves its rows as they were
            tot["errors"] += 1
            tot["last_error"] = f"{work['url']}: {type(ex).__name__}: {str(ex)[:160]}"
            continue
        con.commit()
        tot["pages"] += 1
        tot[{"list": "lists"}.get(work["kind"], work["kind"])] += 1
        for k in ("seeded", "classified", "waiting", "not_offer", "kept_notice", "undated", "held_undated", "rows",
                  "stored", "retired_own",
                  "replaced", "kept_override", "calls"):
            tot[k] += r.get(k, 0)
        tot["cost_usd"] += r["cost_usd"]
    tot["cost_usd"] = round(tot["cost_usd"], 4)
    return tot


def local_date(con, owner: str | None, at: str | None) -> date | None:
    """The venue-local date of a read time (ISO, UTC)."""
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    v = _venue(con, owner)
    if v.get("lat") is not None:
        try:
            from zoneinfo import ZoneInfo
            from . import venues
            return t.astimezone(ZoneInfo(venues.tz_of(v["lat"], v["lon"]))).date()
        except Exception:  # noqa: BLE001 - the UTC date then
            pass
    return t.date()


def _stored_texts(con) -> dict[str, tuple[str, str, str]]:
    """{canonical URL: (url, text, read at)}: the newest stored visible text of every page (site_page, else the
    decision / evidence snapshots), only pages that carry the vendor's heading or clock range."""
    import zlib
    out: dict[str, tuple[str, str, str]] = {}

    def dec(b):
        try:
            return zlib.decompress(b).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001 - stored uncompressed
            return b.decode("utf-8", "ignore") if isinstance(b, bytes) else (b or "")
    newest: dict[str, tuple] = {}
    for src in ("SELECT url, text, read_at FROM site_page WHERE text IS NOT NULL",
                "SELECT url, text, at FROM page_snapshot"):
        for u, blob, at in con.execute(src):
            cu = canon(u)
            if cu not in newest or str(at) > str(newest[cu][2]):
                newest[cu] = (u, blob, at)
    for cu, (u, blob, at) in newest.items():
        t = dec(blob)
        low = t.lower()
        if CLOCK.search(low) and (HEAD.search(low) or _TODAY_CLOSE.search(low)):
            out[cu] = (u, t, at)
    return out


def _owner_of(con, url: str, cu: str) -> str | None:
    for q in ("SELECT owner FROM page_watch WHERE url=? AND owner IS NOT NULL",
              "SELECT venue_id FROM site_page WHERE url=? AND venue_id IS NOT NULL"):
        r = con.execute(q, (url,)).fetchone()
        if r:
            return r[0]
    rows = page_rows(con, cu)
    return rows[0]["venue_id"] if rows else None


def rebuild(con, dry_run: bool = True, sites: list[str] | None = None, limit: int | None = None,
            classify_fn=None, report: str | None = None) -> dict:
    """`jobs rolling-rebuild`: every stored rolling specials page rebuilt from its newest stored text (no fetch; the
    model only with classify_fn, which the job passes only with --classify): the parser's rows written, the rows they
    replace retired (never a row with an owner decision), entries no stored row quotes left for the next morning's
    refresh to read. Lists first, then home pages (whose today block a list makes redundant). dry_run: the plan and
    its counts, nothing written. report: JSON lines of every page's plan (rows, retirements)."""
    from . import store, tiers
    now = store.now_iso()
    texts = _stored_texts(con)
    pages = []
    for cu, (u, t, at) in texts.items():
        if sites and site_of(u) not in sites:
            continue
        home = tiers.page_role(u) == "home"
        pages.append((home, cu, u, t, at))
    pages.sort(key=lambda x: (x[0], x[1]))
    if limit:
        pages = pages[:limit]
    out = {"dry_run": dry_run, "pages_seen": len(pages), "lists": 0, "lists_fit": 0, "today": 0, "home": 0,
           "misfit": 0, "sites_fit": 0, "rows_planned": 0, "rows_stored": 0, "retired_own": 0, "replaced": 0,
           "kept_override": 0, "entries_live": 0, "seeded": 0, "waiting": 0, "not_offer": 0, "calls": 0,
           "cost_usd": 0.0, "refused": 0, "misfits": {}, "active_before": 0, "active_after": None}
    rep = open(report, "w") if report else None
    known: dict[str, str] = {}            # site -> list page canon (this run)
    mem: dict[str, tuple[dict, dict]] = {}  # list canon -> (state, ids), for a dry run's home pages
    before: set[str] = set()                # the active rows these pages hold that this module takes over
    gone: set[str] = set()                  # ... retired (or, in a dry run, to be)
    made: set[str] = set()                  # the parser's rows stored (or planned)
    sites_fit: set[str] = set()
    # (review of #78) first pass: every list page's seeds (an entry a stored row quotes, with terms in its words),
    # per site, so a site's two URLs of one list seed each other whatever the order (the second apply wrote 6 more
    # rows before this: not idempotent)
    seeds: dict[str, dict[str, dict]] = {}
    for home, cu, u, t, at in pages:
        if home:
            continue
        owner = _owner_of(con, u, cu)
        read = local_date(con, owner, at)
        w = read_page(con, u, t, read, owner) if read else None
        if not w or not w["fits"] or w["kind"] != "list":
            continue
        rows_by_id = {r["deal_id"]: r for r in w["rows"]}
        mine = seeds.setdefault(w["site"], {})
        for k, ids in w["matched"].items():
            s = w["state"][k]
            if k in mine or not offer_terms(s["text"]) or notice(s["text"]):
                continue
            for i in ids:
                c = seed_cls(rows_by_id[i], s["text"])
                if c:
                    mine[k] = c
                    break
    for home, cu, u, t, at in pages:
        owner = _owner_of(con, u, cu)
        read = local_date(con, owner, at)
        if read is None:
            continue
        last = con.execute("SELECT read_on FROM rolling_page WHERE url=?", (cu,)).fetchone()
        if last and last[0] and last[0] > read.isoformat():
            continue                              # a later morning's read already holds this page
        work = read_page(con, u, t, read, owner, home=home)
        if work is None:
            continue
        if home and work["fits"] and work["kind"] == "today" and site_of(u) in known:
            work = _as_home(con, work, known[site_of(u)], mem)
        out["home" if work["kind"] == "home" else work["kind"] if work["kind"] == "today" else "lists"] += 1
        if not work["fits"]:
            out["misfit"] += 1
            k = re.sub(r"'[^']*'|\"[^\"]*\"|\d+", "#", (work["misfits"] or ["?"])[0])[:60]
            out["misfits"][k] = out["misfits"].get(k, 0) + 1
            continue
        if work["kind"] == "list":
            out["lists_fit"] += 1
            known[work["site"]] = cu
            sites_fit.add(work["site"])
        # (a dry run writes nothing, so a row cited by two of these pages is counted on the first only)
        work["legacy"] = [r for r in work.get("legacy") or [] if r["deal_id"] not in gone]
        before |= {r["deal_id"] for r in work.get("rows") or [] if r["deal_id"] in work["skip"]}
        work["seeds"] = seeds.get(work["site"]) or {}
        res = write_page(con, work, page_raw=t, classify_fn=classify_fn, dry_run=dry_run, now=now)
        gone |= set(res["retired_ids"])
        made |= set(res["stored_ids"])
        if work["kind"] != "home":
            ids = {}
            for p in res["planned"]:
                for k in p.get("members") or [p["key"]]:
                    ids.setdefault(k, []).append(p["id"])
            mem[cu] = (work["state"], ids)
            out["entries_live"] += len([s for s in work["state"].values() if not s.get("ended") and s.get("days")])
        for k in ("seeded", "waiting", "not_offer", "calls", "retired_own", "replaced", "kept_override", "refused",
                  "unclear", "families", "kept_refused", "kept_uncovered", "kept_held", "kept_notice", "undated",
                  "held_undated"):
            out[k] = out.get(k, 0) + res.get(k, 0)
        out["rows_planned"] += res["rows"]
        out["rows_stored"] += res["stored"]
        out["cost_usd"] += res["cost_usd"]
        if rep:
            rep.write(json.dumps({"url": u, "canon": cu, "kind": work["kind"], "read": read.isoformat(), "owner": owner,
                                  "view": [str(x) for x in work["parsed"]["view"] or ()],
                                  "legacy": [r["deal_id"] for r in work["legacy"]],
                                  "matched": work["matched"], "res": res}, default=str) + "\n")
        if not dry_run:
            con.commit()
    out["sites_fit"] = len(sites_fit)
    out["active_before"] = len(before)
    out["active_after"] = len((before - gone) | made)
    out["kept_unchanged"] = len(before - gone - made)      # waiting for a reading, out of view, or owner-held
    if rep:
        rep.close()
    out["cost_usd"] = round(out["cost_usd"], 4)
    return out


def _as_home(con, work: dict, lst: str, mem: dict, rows: list | None = None, quotes: dict | None = None) -> dict:
    """A home page's today block on a site whose specials list is read (`lst`; its state from `mem` when this
    rebuild holds it, else stored): kind 'home'. The stored rows quoting the block are matched on the list's entries
    (write_page replaces them by the list's rows)."""
    state, ids = mem[lst] if lst in mem else load_state(con, lst)
    p = work["parsed"]
    rows = page_rows(con, work["canon"]) if rows is None else rows
    quotes = quotes_of(con, [r["deal_id"] for r in rows]) if quotes is None else quotes
    g = group(p)
    inside = {}
    for r in rows:
        for q in quotes.get(r["deal_id"]) or []:
            c = _quote_core(q)
            if len(c) >= 12 and any(c in x["norm"] or x["norm"] in c for x in g.values()):
                inside[r["deal_id"]] = r
                break
    m = match_rows(state, list(inside.values()), quotes)
    work.update(kind="home", list_canon=lst, state=state, ids=ids, rows=rows, matched=m, prev_ids=ids,
                legacy=[inside[i] for ks in m.values() for i in ks], view_wds=set(), owned=set(),
                region=p.get("region") or "")
    work["skip"] = {i for ks in m.values() for i in ks}
    return work


def _page_note(con, work: dict, now: str, res: dict | None) -> None:
    p = work["parsed"]
    view = p.get("view") or (None, None)
    con.execute("INSERT OR REPLACE INTO rolling_page (url, site, owner, kind, read_on, view_from, view_to, entries, "
                "offers, rows, misfit, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (work["canon"], work["site"], work["owner"], work["kind"], work["read"].isoformat(),
                 view[0].isoformat() if view[0] else None, view[1].isoformat() if view[1] else None,
                 sum(len(d["entries"]) for d in p.get("dates") or []),
                 len([s for s in (work.get("state") or {}).values() if not s.get("ended")]),
                 (res or {}).get("stored"), None if work["fits"] else "; ".join(work["misfits"])[:400], now))
