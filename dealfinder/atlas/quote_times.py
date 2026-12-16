"""Days and hours a row's own quote lines state, where its structured fields have none (2026-11-30; docs/DECISIONS.md
"Days and hours from the row's own quote lines").

The 2026-11-30 demo showed rows whose page states their days and hours served as "times not confirmed". On the copy
most of those rows HAD their days and hours stored (the cause there was the wording of `stated` rows, search.py); the
rest, rows whose quote states one window while the fields are empty, come from two write points that never read the
quote for hours: a page-set row keeps the model's windows as they are (page_set.fixed_of / discover.fixed_schedule,
and the model often leaves the hours out of a window its own quote line states), and discover.reconcile corrects
hours from the quote only when the row already has a start or an end.

One pure reading, used by the backfill (the ingest write point behind ATLAS_QUOTE_TIMES never went on and was
removed 2026-12-08, tag parked/quote-times-write-point):

    window_of(lines, row) -> {"days", "daily", "start", "end", "refuse"}   the one window the lines state, or why not
    fill(row, basis, lines) -> (patch, reason)                             what to fill on this row (empty fields only)

A window is read only when it is unambiguous: one clock span (both shared parsers, rank.text_schedule and
discover.times_from_text, read the same one), at most one group of days ("daily" counts as one) and days only from
the clause that states the span, no second window anywhere in the lines, no "all day" beside a clock span, no date or
holiday (a dated listing is not a weekly window), no "except" / "every other" / "not valid" / "closed" clause, no
opening-hours line ("open 10am-10pm") or page chrome, and a span of at most 14 hours; and every clause stating the
span is the row's own offer (owns: no price, discount, N-for-1, half, free or period word the row does not state, and
at least one of its own). The first version, without the ownership rule, filled 163 rows on the 11-30 copy, many with
another offer's window from the same line ("$1 wings 5-8 pm" beside a "$10 beer, shot & 6 wings" row).
Existing fields are never overwritten: days are filled only on a row that stores none with the `days_unstated` marker (NULL days without it
means every day, which is stated); hours only on a row with neither a start nor an end, or the missing side of a row
whose stored side is the span's.

    backfill(con, mode, log)                                            `jobs quote-times (--dry-run | --apply | --undo)`

The backfill is store-only: it reads the stored quote lines (evidence.quote) and nothing else on the page, writes the
row's packed fields, its days / hours markers, its time_window (re-derived), a deal_change `backfilled` row, and one
JSON line per row to the log (before and after, the time_window rows included), which `--undo` reads back. It skips
owner-decided rows (deal_override), rows the rolling parser wrote (their schedule is the page's structure), menu and
everyday rows (never days or hours), rows with more than one stored window and rows not active. It never touches
deal_tier: a tier is not promoted here.


(2026-12-06, docs/DECISIONS.md "Deal conditions as a stored field") Heading-set hours. A page often states a period's
hours once, in the heading over its list ("happy hour mon-fri 3-6pm" above the drinks), and the row's quote is a line
of the list. `heading_clause(text, quote, row)` reads that heading from the page text and `fill` then treats it as
one more line, under every guard above, when the row's own quote lines state no window. The heading must name the
period the ROW itself names, positively and as its only period (its title, summary or items say "happy hour", not
"after the happy hour" or "late night happy hour", and not "all day"): on the 12-06 copy the nearest period
heading above a row that does not name it was another offer's nearly every time ("happy hour 3-6pm" above "wine
Wednesday, all day"). It must state its clock span within HEAD_GAP characters with no figure in between, sit within
HEAD_CHARS before the quote as the LAST period word there, with no weekday or second span in between, and its days must be the
row's. Backfill: `jobs quote-times --headings` (the stored text of each quoted page; off by default, so the job is as before)."""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager

SOURCE = "quote-times"
STATUS = "backfilled"          # deal_change status: not in doubt.REWRITE_CLEAR, so it clears no hold
MAX_SPAN_MIN = 14 * 60

REFUSALS = ("no_window", "two_windows", "date", "except", "opening_hours", "parsers_disagree", "implausible",
            "page_chrome", "other_offer", "unowned_window", "disagrees_with_stored", "event", "leading_span")
SKIPS = ("owner_decided", "parser_row", "menu_or_everyday", "several_windows_stored", "nothing_empty")

_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|" \
         r"nov(?:ember)?|dec(?:ember)?)"
# a date, a dated range or a holiday: a listing for a date is not a weekly window
_DATE = re.compile(rf"\b{_MONTH}\.?\s+\d{{1,2}}(?!\d)|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b|"
                   r"(?<![\d$£€.])(?!(?:1/[234]|2/3|3/4)(?![\d/]))\d{1,2}/\d{1,2}(?:/\d{2,4})?(?![\d%])|\b\d{1,2}(?:st|nd|rd|th)\b|"
                   rf"\b(?:through|thru|until|till|starting|beginning|from)\s+{_MONTH}\b|\b20\d\d\b|"
                   r"\b(?:thanksgiving|christmas|new year'?s?|black friday|cyber monday|halloween|valentine'?s?|easter|"
                   r"mother'?s day|father'?s day|memorial day|labor day|independence day|july 4(?:th)?|fourth of july|"
                   r"st\.? patrick'?s?|cinco de mayo|super bowl|mardi gras|game ?day|season)\b|"
                   r"\b(?:this|next|last|coming)\s+(?:mon|tues?|wed(?:nes)?|thur?s?|fri|sat(?:ur)?|sun)(?:day)?\b|"
                   r"\b(?:today|tonight|tomorrow)\b", re.I)
# beside rank's exception words: "every other day", "other days" (a window for the days the offer is NOT on)
_EXCEPT = re.compile(r"\bevery other\b|\bother days?\b|\bexcept\b", re.I)
_CLAUSE = re.compile(r"\s*[·•|;★]\s*")
# offer terms: prices, percentages, N-for-1, BOGO, half off, free
_PRICE = re.compile(r"[$£€]\s?(\d{1,4}(?:\.\d{1,2})?)|(?<![\d.])(\d{1,4}(?:\.\d\d)?)\s?\$")
_PCT = re.compile(r"(\d{1,3})\s?%")
_FLAGS = {"n_for_1": re.compile(r"\b\d\s?-?\s?(?:for|x)\s?-?\s?1\b|\b2-4-1\b|\bbogo\b|\bbuy (?:one|1)\b", re.I),
          "half": re.compile(r"\bhalf\b|(?<![\d/])1/2(?![\d/])|\b50\s?%", re.I),
          "free": re.compile(r"\bfree\b|\bon us\b|\bcomplimentary\b", re.I)}
# words that name the offer's own period: a clause naming one of the row's own is the row's window even with no price
_PERIOD = re.compile(r"\b(happy ?hours?|happiest of hours|social hour|aperitivo|ap[ée]ro|lunch|brunch|breakfast|dinner|"
                     r"late[ -]?ni(?:ght|te)|early bird|reverse happy)\b", re.I)
_OPENING = re.compile(r"\b(?:open|opens|opening|hours of operation|business hours|store hours|kitchen hours|"
                      r"kitchen (?:is )?open)\b|"
                      # (review of #98) "kitchen closes at 10pm", "closes at 2am", and an "hours:" label ("hours: mon-fri
                      # 11am-10pm happy hour $5 drafts" filled 11am-10pm); "happy hours:" is not a label
                      r"\bkitchen\s+clos(?:es|ed|ing)\b|\bclos(?:es|ing)\s+at\b|"
                      r"(?:^|[.;:|·•,]\s*|\b(?:our|the|bar|restaurant|store|venue)\s+)hours\s*:", re.I)
# (review of #98) an event's time is not the offer's: "college thursday $5 drafts $7 wells specials + live djs 9pm-close"
# filled the drinks with the DJs' 9pm start
_EVENT = re.compile(r"\b(?:djs?|dj's|live (?:music|band|dj|entertainment)|trivia|karaoke|bingo|comedy|open mic|"
                    r"drag (?:show|brunch)|band)\b", re.I)
# (review of #98) a line that OPENS with a clock span and names a day after it is a list whose times trail each day's
# block ("... $6 select apps 3-6 pm fri the nooner ..." gave Friday's lunch Nooner Thursday's happy hour 3-6pm;
# "... $5 guac & chips | 4pm - 7pm brunch saturdays $3 mimosas" gave Saturday brunch Friday's 4-7pm)
_LEADING_SPAN = re.compile(r"^[\s\W]*(?:\d{1,2}(?::\d\d)?\s?(?:[ap]\.?m\.?)?|noon)\s?(?:-|–|—|to|until|till|til)\s?"
                           r"(?:\d{1,2}(?::\d\d)?\s?(?:[ap]\.?m\.?)?|noon|midnight|close)\b", re.I)
_DAY = r"(?:mon|tues?|wed(?:nes)?|thur?s?|thrs|fri|sat(?:ur)?|sun)(?:days?|s)?"
_DAY_TOKEN = re.compile(rf"(?<![a-z]){_DAY}(?![a-z])|\bweekdays?\b|\bweekends?\b|\bweeknights?\b|\bmidweek\b|"
                        r"\bdaily\b|\bevery ?day\b|\bnightly\b|\bevery night\b|\ball week\b|\b7 days\b", re.I)
_JOIN = re.compile(r"^(?:\s|,|&|/|\+|\band\b|\bor\b|-|–|—|\bto\b|\bthrough\b|\bthru\b|\.)*$", re.I)
# a clock time written with its meridiem (or noon / midnight): more distinct ones than the one span holds is a second
# window ("eats served 5pm - 7pm and 10pm 'til closing")
_CLOCK = re.compile(r"(?<![\d$£€.:])(\d{1,2})(?::(\d\d))?\s?([ap])\.?m\b|\b(noon|midnight)\b", re.I)
# a navigation bar, footer or sign-up box: hours in it are the venue's, not the offer's
_CHROME = re.compile(r"\bcopyright\b|©|\bfacebook\b|\binstagram\b|\bbook a table\b|\bdirections\b|\bprivacy\b|"
                     r"\bnewsletter\b|\bsubscribe\b", re.I)


_JOB_RULES = {"on": False}


def job_rules_on() -> bool:
    """The fixed readings `jobs window-fixes` derives with (rank.says_all_day's "all night", windows._more_windows):
    on only inside job_rules(). Ingest and serving never read them (2026-12-08: the ATLAS_QUOTE_TIMES write point
    was removed, tag parked/quote-times-write-point)."""
    return _JOB_RULES["on"]


@contextmanager
def job_rules():
    was = _JOB_RULES["on"]
    _JOB_RULES["on"] = True
    try:
        yield
    finally:
        _JOB_RULES["on"] = was


def _hhmm(m: int) -> str:
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _day_groups(line: str) -> int:
    """How many separate groups of days a line names ("monday & wednesday" is one; "saturday: ... sunday: ..." is
    two). Pure."""
    # (as rank.text_schedule: a bare lower-case "sun", "sat", "wed" or "mon" in running text is a word, not a day)
    ms = [m for m in _DAY_TOKEN.finditer(line) if not (m.group(0) in ("sun", "sat", "wed", "mon"))]
    if not ms:
        return 0
    groups = 1
    for a, b in zip(ms, ms[1:]):
        if not _JOIN.match(line[a.end():b.start()]):
            groups += 1
    return groups


def terms(text: str) -> dict:
    """The offer terms a text states: {"prices": set, "pcts": set, "flags": set, "periods": set}. Pure."""
    t = str(text or "")
    prices = {round(float(a or b), 2) for a, b in _PRICE.findall(t)}
    pcts = {int(x) for x in _PCT.findall(t)}
    flags = {k for k, rx in _FLAGS.items() if rx.search(t)}
    periods = {re.sub(r"[^a-z]", "", m.group(1).lower()).replace("hours", "hour").replace("nite", "night")
               .replace("happiestofhours", "happyhour").replace("apero", "aperitivo").replace("apéro", "aperitivo")
               for m in _PERIOD.finditer(t)}
    return {"prices": prices, "pcts": pcts, "flags": flags, "periods": periods}


def row_terms(row: dict) -> dict:
    """The terms the row itself states: its title, summary and items (their prices too). Pure."""
    items = _jl(row.get("items")) or []
    words = " ".join([str(row.get("title") or ""), str(row.get("summary") or "")] +
                     [str(i.get("name") or "") if isinstance(i, dict) else str(i) for i in items])
    t = terms(words)
    for i in items:
        if isinstance(i, dict):
            for k in ("price", "regular_price"):
                try:
                    if i.get(k) is not None:
                        t["prices"].add(round(float(i[k]), 2))
                except (TypeError, ValueError):
                    pass
    if 50 in t["pcts"]:
        t["flags"].add("half")
    if "half" in t["flags"]:
        t["pcts"].add(50)
    return t


def owns(clause: str, mine: dict | None) -> str | None:
    """Is a clause that states a day or a clock window this row's? None when it is; else why not: it names an offer
    term the row does not state ("other_offer": "$1 wings 5-8 pm" beside a "$10 beer, shot & 6 wings" row), or it
    names none of the row's terms nor its period ("unowned_window": a "happy hour mon-fri 2-6pm" line under a "10%
    off league members" row). No row (None): not judged. Pure."""
    if mine is None:
        return None
    c = terms(clause)
    # (a period the row does not name is another offer's window too: "friday happy hour 3pm-7pm and $11 small ...
    # shrimp baskets" under a shrimp-basket row; "bottomless brunch ... 12pm - 4pm" under an online-order discount)
    if any(not any(abs(p - q) < 0.01 for q in mine["prices"]) for p in c["prices"]) or \
            (c["pcts"] - mine["pcts"]) or (c["flags"] - mine["flags"]) or (c["periods"] - mine["periods"]):
        return "other_offer"
    shared = bool(c["prices"] or c["pcts"] or (c["flags"] & mine["flags"]) or (c["periods"] & mine["periods"]))
    return None if shared else "unowned_window"


def window_of(lines, row: dict | None = None) -> dict:
    """The one window a row's quote lines state: {"days": sorted list or None, "daily": bool, "start": "HH:MM" or
    None, "end": "HH:MM" or None, "refuse": None or a reason from REFUSALS}. With `row` (its title, summary and
    items), every clause that states a day or a clock window must be the row's own (owns). Pure."""
    from . import discover, rank
    lines = [str(x or "").strip() for x in lines or [] if str(x or "").strip()]
    out = {"days": None, "daily": False, "start": None, "end": None, "refuse": None}
    if not lines:
        out["refuse"] = "no_window"
        return out
    mine = row_terms(row) if row is not None else None
    spans, daysets, allday = set(), set(), False
    for raw in lines:
        ln = discover.strip_event_clauses(raw)       # "come for trivia night on tuesdays": the event's day
        if rank._TS_NOT.search(ln) or _EXCEPT.search(ln):
            out["refuse"] = "except"
            return out
        if _DATE.search(ln):
            out["refuse"] = "date"
            return out
        d, sp, ad = rank.text_schedule(ln)
        if _day_groups(ln) > 1:
            out["refuse"] = "two_windows"
            return out
        if (d or sp) and _OPENING.search(ln):
            out["refuse"] = "opening_hours"
            return out
        if (d or sp) and _CHROME.search(ln):
            out["refuse"] = "page_chrome"
            return out
        if sp and _EVENT.search(ln):
            out["refuse"] = "event"
            return out
        lead = _LEADING_SPAN.match(ln)
        if sp and lead and _DAY_TOKEN.search(ln[lead.end():]):
            out["refuse"] = "leading_span"
            return out
        tw = discover.times_from_text(ln)
        got = {(_hhmm(a), _hhmm(b) if b is not None else None) for a, b in sp}
        if set(tw) != got and (sp or [w for w in tw if w[0] and w[1]]):
            # the two shared readers must read the same clock windows in the line ("2-3 tacos" is no window to one)
            out["refuse"] = "parsers_disagree"
            return out
        clocks = {(int(h) % 12 + (12 if (ap or "").lower() == "p" else 0)) * 60 + int(mi or 0) if not w else
                  (720 if w.lower() == "noon" else 0) for h, mi, ap, w in _CLOCK.findall(ln)}
        if len(clocks) > 2 * len(sp) and sp:
            out["refuse"] = "two_windows"
            return out
        allday = allday or ad
        if not (d or sp):
            continue
        # a window is days and a clock span stated together: days are taken only from a clause that also states the
        # span ("monday & wednesday kava happy hour 6pm to 9pm"); every clause stating a span must be this row's
        here = set()
        for cl in _CLAUSE.split(ln):
            cd, cs, _ = rank.text_schedule(cl)
            if not cs:
                continue
            why = owns(cl, mine)
            if why:
                out["refuse"] = why
                return out
            here |= set(cs)
            if cd:
                daysets.add(tuple(cd))
        spans |= here
        if sp and not here:
            out["refuse"] = "two_windows"        # a span the clauses split apart ("4 - 7pm" read across a " - ")
            return out
    if len(spans) > 1 or len(daysets) > 1 or (allday and spans):
        out["refuse"] = "two_windows"
        return out
    if spans:
        a, b = next(iter(spans))
        if b is not None:
            e = b if b > a else b + 1440
            if e - a > MAX_SPAN_MIN:
                out["refuse"] = "implausible"
                return out
        out["start"], out["end"] = _hhmm(a), (_hhmm(b) if b is not None else None)
    if daysets:
        ds = list(next(iter(daysets)))
        if len(ds) == 7:
            out["daily"] = True
        else:
            out["days"] = ds
    if not (out["start"] or out["days"] or out["daily"]):
        out["refuse"] = "no_window"
    return out


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def fill(row: dict, basis, lines) -> tuple[dict, str | None]:
    """What to fill on this row from its own quote lines: (patch, None) or ({}, reason). The patch holds only fields
    that are empty now: "days" (a list), "daily" (True: the days_unstated marker goes, days stay NULL = every day),
    "start_time", "end_time". Never overwrites; refuses when the quote's window disagrees with what is stored. Pure."""
    basis = set(basis or ())
    days = _jl(row.get("days"))
    has_days = bool(days)
    days_empty = not has_days and "days_unstated" in basis
    st, en = row.get("start_time") or None, row.get("end_time") or None
    if not days_empty and (st and en):
        return {}, "nothing_empty"
    w = window_of(lines, row)
    if w["refuse"]:
        return {}, w["refuse"]
    patch: dict = {}
    # stored days the quote contradicts: the quote is about another window
    if has_days and w["days"] and set(w["days"]) != set(days):
        return {}, "disagrees_with_stored"
    if has_days and w["daily"] and len(set(days)) < 7:
        return {}, "disagrees_with_stored"
    if days_empty:
        if w["days"]:
            patch["days"] = w["days"]
        elif w["daily"]:
            patch["daily"] = True
    if w["start"]:
        if st is None and en is None:
            patch["start_time"] = w["start"]
            if w["end"]:
                patch["end_time"] = w["end"]
        elif st and not en:
            if st != w["start"]:
                return {}, "disagrees_with_stored"
            if w["end"]:
                patch["end_time"] = w["end"]
        elif en and not st:
            if w["end"] != en:
                return {}, "disagrees_with_stored"
            patch["start_time"] = w["start"]
        elif (st, en) != (w["start"], w["end"]):
            return {}, "disagrees_with_stored"
    if not patch:
        return {}, "no_window"          # the quote states nothing for the fields that are empty
    return patch, None


# ---------------------------------------------------------------- hours set by the heading over the quote
HEAD_CHARS = 300        # how far above the quote a heading is looked for (as discover.SERVICE_HEAD_CHARS)
HEAD_GAP = 40           # the heading's clock span starts within this many characters of its period word
HEAD_CLAUSE = 90
_HEAD_FIGURE = re.compile(r"[$£€%]|\d")


def _period_key(word: str) -> str | None:
    return next(iter(terms(word)["periods"]), None)


# (review of #137) a period the row names only to set itself apart from it is not the row's: "listed after the happy
# hour items; available all day", "game day pricing replaces happy hour", "not valid during happy hour", "dinner
# only; not offered at lunch", "late night happy hour ... after 10pm" under a "happy hour 3pm - 6pm" heading
_PERIOD_NOT = re.compile(r"(?:\bnot?\b|\bnon[- ]?|\bwithout\b|\bexclud\w+|\bexcept\b|\bafter\b|\boutside\b|\bbefore\b|"
                         r"\breplac\w+|\binstead of\b|\bfollowing\b|\bbeyond\b|\bpast\b)[\w ,'’/&-]{0,40}$", re.I)
_ROW_ALL_DAY = re.compile(r"\ball[- ](?:day|night)\b", re.I)


def names_period(row: dict, period: str | None) -> bool:
    """Does the row itself name this period as its own: positively (not after a negative or a relative word), as the
    ONLY period it names, and without saying "all day"? Pure."""
    if not period:
        return False
    items = _jl(row.get("items")) or []
    words = " | ".join([str(row.get("title") or ""), str(row.get("summary") or "")] +
                       [str(i.get("name") or "") if isinstance(i, dict) else str(i) for i in items])
    if _ROW_ALL_DAY.search(words):
        return False
    named, own = set(), False
    for m in _PERIOD.finditer(words):
        k = _period_key(m.group(0))
        named.add(k)
        if k == period and not _PERIOD_NOT.search(words[max(0, m.start() - 45):m.start()]):
            own = True
        elif k == period:
            return False
    return own and named == {period}


def heading_clause(text: str | None, quote: str | None, row: dict) -> tuple[str | None, str | None]:
    """(clause, None) for the heading over the row's quote that names the row's own period and states one clock
    window ("happy hour monday - friday 3pm - 6pm"), else (None, why): no_text | quote_not_found | no_heading |
    not_rows_period | no_span_at_heading | figure_before_span | day_between | span_between, or a
    refusal of window_of. `text` is the page's stored text. Pure."""
    from . import discover, rank, verify
    if not text or not quote:
        return None, "no_text"
    try:
        t = verify._fold(text)
        pos = discover._quote_pos(t, verify._fold(quote))
    except Exception:  # noqa: BLE001 - a refinement: no heading read, the row stays as it is
        return None, "no_text"
    if not pos:
        return None, "quote_not_found"
    win = t[max(0, pos[0] - HEAD_CHARS):pos[0]]
    ms = list(_PERIOD.finditer(win))
    if not ms:
        return None, "no_heading"
    m = ms[-1]
    period = _period_key(m.group(0))
    if not names_period(row, period):
        return None, "not_rows_period"
    rest = win[m.start():]
    cut = re.search(r"[$£€]|\d\s?%", rest)
    clause = rest[:min(HEAD_CLAUSE, cut.start() if cut else HEAD_CLAUSE)]
    spans = list(rank._TS_RANGE.finditer(clause))
    if not spans:
        return None, "no_span_at_heading"
    gap = clause[len(m.group(0)):spans[0].start()]
    if len(gap) > HEAD_GAP or _HEAD_FIGURE.search(gap):
        return None, "figure_before_span"       # "dinner specials any taco 2.99 11am-2pm": the taco's window
    clause = clause[:spans[-1].end()]
    w = window_of([clause], None)
    if w["refuse"] or not w["start"]:
        return None, w["refuse"] or "no_span_at_heading"
    between = rest[len(clause):]
    if any(x.group(0) not in ("sun", "sat", "wed", "mon") for x in _DAY_TOKEN.finditer(between)):
        return None, "day_between"              # a day's own block starts between the heading and the quote
    if rank.text_schedule(between)[1]:
        return None, "span_between"
    return clause, None


def fill_heading(row: dict, basis, pairs) -> tuple[dict, str | None, list[str]]:
    """What to fill from the headings over the row's quotes: (patch, None, [heading clause]) or ({}, why, []).
    `pairs` is [(page text, quote)]. Only for a row with no start and no end whose own quote lines state no window
    (the caller asks `fill` first); the headings found must agree on one window (fill refuses two), and a heading
    that states days fills hours only on a row storing those days (or none, marked days_unstated). Pure."""
    if row.get("start_time") or row.get("end_time"):
        return {}, "nothing_empty", []
    heads, whys = [], []
    for text, quote in pairs or []:
        c, why = heading_clause(text, quote, row)
        if c and c not in heads:
            heads.append(c)
        elif why:
            whys.append(why)
    if not heads:
        return {}, (whys[0] if whys else "no_text"), []
    w = window_of(heads, row)
    if w["refuse"]:
        return {}, w["refuse"], []
    days = _jl(row.get("days"))
    if (w["days"] or w["daily"]) and not days and "days_unstated" not in set(basis or ()):
        if not w["daily"]:
            return {}, "disagrees_with_stored", []      # the row is stored every day; the heading names some days
    patch, why = fill(row, basis, heads)
    if why:
        return {}, why, []
    return patch, None, heads


# ---------------------------------------------------------------- the backfill (store only)

MENU_OR_EVERYDAY = {"menu_price", "standing_value_menu", "everyday_value", "everyday_price", "value_menu"}


def candidates(con, headings: bool = False) -> list[dict]:
    """Active venue rows with an empty days or hours field, with their quote lines, basis tags and stored windows.
    headings: each row with no hours also carries `pairs`, [(stored text of the quoted page, quote)]. Reads only."""
    rows = [dict(r) for r in con.execute(
        "SELECT deal_id, scope, venue_id, title, summary, items, days, start_time, end_time, found_by, status FROM deals "
        "WHERE scope='venue' AND status='active' AND ((start_time IS NULL OR end_time IS NULL) OR days IS NULL "
        "OR days IN ('', '[]', 'null'))")]
    ids = {r["deal_id"] for r in rows}
    q, basis, wins, owner, qurl = {}, {}, {}, set(), {}
    for did, quote, url in con.execute("SELECT deal_id, quote, url FROM evidence ORDER BY deal_id, url"):
        if did in ids and quote:
            q.setdefault(did, []).append(quote)
            qurl.setdefault(did, []).append((url, quote))
    for did, v in con.execute("SELECT deal_id, value FROM tags WHERE dim='basis'"):
        if did in ids:
            basis.setdefault(did, set()).add(v)
    for w in con.execute("SELECT * FROM time_window ORDER BY deal_id, ord"):
        if w["deal_id"] in ids:
            wins.setdefault(w["deal_id"], []).append(dict(w))
    for (did,) in con.execute("SELECT DISTINCT deal_id FROM deal_override"):
        owner.add(did)
    for r in rows:
        r["quotes"], r["basis"], r["windows"] = q.get(r["deal_id"], []), basis.get(r["deal_id"], set()), \
            wins.get(r["deal_id"], [])
        r["owner_decided"] = r["deal_id"] in owner
    if headings:
        from . import page_set
        texts: dict = {}
        for r in rows:
            r["pairs"] = []
            if r["start_time"] or r["end_time"]:
                continue
            for url, quote in qurl.get(r["deal_id"], []):
                if url not in texts:
                    texts[url] = page_set.stored_text(con, url)[0]
                if texts[url]:
                    r["pairs"].append((texts[url], quote))
    return rows


def plan(con, headings: bool = False) -> list[dict]:
    """Every candidate's decision: {deal_id, action: fill | skip | refuse, reason, patch}. headings: a row whose own
    quote lines state no window is also asked for the heading over its quote (`via` = "heading", `heading` = the
    clause). Reads only."""
    out = []
    for r in candidates(con, headings):
        base = {"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"], "quotes": r["quotes"],
                "before": {"days": r["days"], "start_time": r["start_time"], "end_time": r["end_time"]}}
        skip = ("owner_decided" if r["owner_decided"] else
                "parser_row" if str(r["found_by"] or "").startswith("rolling:") else
                "menu_or_everyday" if r["basis"] & MENU_OR_EVERYDAY else
                "several_windows_stored" if len(r["windows"]) > 1 else None)
        if skip:
            out.append({**base, "action": "skip", "reason": skip})
            continue
        patch, why = fill(r, r["basis"], r["quotes"])
        if why == "no_window" and headings and r.get("pairs"):
            hp, hwhy, heads = fill_heading(r, r["basis"], r["pairs"])
            if not hwhy:
                out.append({**base, "action": "fill", "reason": None, "patch": hp, "via": "heading", "heading": heads})
                continue
            base = {**base, "heading_refused": hwhy}
        if why:
            out.append({**base, "action": "refuse" if why != "nothing_empty" else "skip", "reason": why})
        else:
            out.append({**base, "action": "fill", "reason": None, "patch": patch})
    return out


def _state(con, did: str) -> dict:
    r = con.execute("SELECT days, start_time, end_time FROM deals WHERE deal_id=?", (did,)).fetchone()
    tags = sorted(v for (v,) in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='basis' AND value IN "
                                            "('days_unstated','hours_unstated')", (did,)))
    wins = [dict(w) for w in con.execute("SELECT * FROM time_window WHERE deal_id=? ORDER BY ord", (did,))]
    return {"days": r["days"], "start_time": r["start_time"], "end_time": r["end_time"], "markers": tags,
            "windows": wins} if r else {}


def _restore_windows(con, did: str, wins: list[dict]) -> None:
    from . import windows as W
    con.execute("DELETE FROM time_window WHERE deal_id=?", (did,))
    for w in wins:
        con.execute(f"INSERT INTO time_window ({','.join(W.COLS)}) VALUES ({','.join('?' * len(W.COLS))})",
                    [w.get(c) for c in W.COLS])


def backfill(con, mode: str, log: str | None = None, run_id: str | None = None, headings: bool = False,
             only_headings: bool = False) -> dict:
    """mode 'dry-run' (counts and a sample; writes nothing), 'apply' (fills, logs each row before and after to `log`,
    one JSON line each, and commits) or 'undo' (reads `log` and puts back every row whose fields are still what
    this job wrote; a row changed since by another writer is left alone and counted). Store-only."""
    from collections import Counter
    from . import store, windows as W, writer
    if mode == "undo":
        if not log or not os.path.exists(log):
            raise SystemExit(f"refused: --undo needs the --log of the --apply run ({log!r} not found)")
        done = Counter()
        entries = [json.loads(x) for x in open(log) if x.strip()]
        for e in reversed(entries):
            if e.get("kind") != "apply" or (run_id and e.get("run") != run_id):
                continue
            did = e["deal_id"]
            now = _state(con, did)
            a = e["after"]
            if not now or (now["days"], now["start_time"], now["end_time"]) != (a["days"], a["start_time"], a["end_time"]):
                done["changed_since"] += 1
                continue
            b = e["before"]
            con.execute("UPDATE deals SET days=?, start_time=?, end_time=? WHERE deal_id=?",
                        (b["days"], b["start_time"], b["end_time"], did))
            for m in ("days_unstated", "hours_unstated"):
                if m in b["markers"]:
                    con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (did, "basis", m))
                else:
                    con.execute("DELETE FROM tags WHERE deal_id=? AND dim='basis' AND value=?", (did, m))
            _restore_windows(con, did, b["windows"])
            writer.log_change(con, did, STATUS, SOURCE + " --undo", {k: a[k] for k in ("days", "start_time", "end_time")},
                              {k: b[k] for k in ("days", "start_time", "end_time")}, reason="undo of a quote-times fill")
            done["undone"] += 1
        con.commit()
        with open(log, "a") as f:
            f.write(json.dumps({"kind": "undo", "at": store.now_iso(), "run": run_id, **done}) + "\n")
        return {"mode": "undo", **done}
    decisions = plan(con, headings)
    if only_headings:      # `--headings-only`: the quote-line fills are left to a plain run of the job
        decisions = [d if d["action"] != "fill" or d.get("via") == "heading" else
                     {**d, "action": "skip", "reason": "not_a_heading_fill"} for d in decisions]
    cnt = Counter((d["action"], d["reason"]) for d in decisions)
    out = {"mode": mode, "candidates": len(decisions), "fill": cnt[("fill", None)],
           "fill_fields": dict(Counter(k for d in decisions if d["action"] == "fill" for k in d["patch"])),
           "refused": {r: n for (a, r), n in sorted(cnt.items()) if a == "refuse"},
           "skipped": {r: n for (a, r), n in sorted(cnt.items()) if a == "skip"}}
    fills = [d for d in decisions if d["action"] == "fill"]
    if headings:
        out["fill_via_heading"] = sum(1 for d in fills if d.get("via") == "heading")
        out["heading_refused"] = dict(Counter(d["heading_refused"] for d in decisions if d.get("heading_refused")))
    out["sample"] = [{k: d.get(k) for k in ("deal_id", "title", "quotes", "before", "patch", "heading") if k in d}
                     for d in fills[:25]]
    if mode != "apply":
        return out
    if not log:
        raise SystemExit("refused: --apply needs --log (the undo reads it)")
    run_id = run_id or store.now_iso()
    with open(log, "a") as f:
        for d in fills:
            did, p = d["deal_id"], d["patch"]
            before = _state(con, did)
            sets, args = [], []
            if "days" in p:
                sets.append("days=?")
                args.append(json.dumps(p["days"]))
            for k in ("start_time", "end_time"):
                if k in p:
                    sets.append(f"{k}=?")
                    args.append(p[k])
            if sets:
                con.execute(f"UPDATE deals SET {', '.join(sets)} WHERE deal_id=?", args + [did])
            if "days" in p or p.get("daily"):
                con.execute("DELETE FROM tags WHERE deal_id=? AND dim='basis' AND value='days_unstated'", (did,))
            if "start_time" in p or "end_time" in p:
                con.execute("DELETE FROM tags WHERE deal_id=? AND dim='basis' AND value='hours_unstated'", (did,))
            W.write_windows(con, did, False)
            after = _state(con, did)
            writer.log_change(con, did, STATUS, SOURCE, {k: before[k] for k in ("days", "start_time", "end_time")},
                              {k: after[k] for k in ("days", "start_time", "end_time")},
                              reason=(f"filled {', '.join(sorted(p))} from the heading over its quote: "
                                      + " | ".join(d["heading"])[:300]) if d.get("via") == "heading" else
                              (f"filled {', '.join(sorted(p))} from its own quote lines: "
                               + " | ".join(d["quotes"])[:300]))
            f.write(json.dumps({"kind": "apply", "run": run_id, "at": store.now_iso(), "deal_id": did, "patch": p,
                                "quotes": d["quotes"], "before": before, "after": after,
                                **({"via": "heading", "heading": d["heading"]} if d.get("via") == "heading" else {})},
                               default=str) + "\n")
    con.commit()
    out["run"] = run_id
    out["log"] = log
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("quote-times", help="(2026-11-30, atlas/quote_times.py) fill empty days / hours of active rows "
                                           "from an unambiguous window in the row's own quote lines; never overwrites, "
                                           "skips owner-decided, parser, menu and several-window rows; logged before "
                                           "and after; store-only")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="JSONL log: --apply appends one line per row; --undo reads it")
    x.add_argument("--run", default=None, help="--undo: only this run id (default: every apply line in the log)")
    x.add_argument("--report", default=None, help="write the whole result (every decision) to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply on a scratch copy: skip the backup (C10)")
    x.add_argument("--headings", action="store_true",
                   help="(2026-12-06) also fill a row whose own quote lines state no window from the heading over "
                        "its quote on the stored page text, when the heading names the row's own period")
    x.add_argument("--headings-only", action="store_true", help="--headings, and only those fills")


def cli(a) -> int:
    from . import store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode in ("apply", "undo") and not a.no_backup:
        from .jobs import backup_db
        print(json.dumps({"backup": backup_db()}))          # C10: a failed backup stops here
    hd = bool(a.headings or a.headings_only)
    r = backfill(con, mode, log=a.log, run_id=a.run, headings=hd, only_headings=bool(a.headings_only))
    if a.report:
        full = dict(r, decisions=plan(con, hd)) if mode == "dry-run" else r
        open(a.report, "w").write(json.dumps(full, indent=1, default=str))
    print(json.dumps(r, indent=1, default=str))
    return 0
