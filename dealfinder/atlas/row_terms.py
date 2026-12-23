"""Row terms the page states (2026-11-30; docs/DECISIONS.md "Row terms the page states: days, start date, channel").

The blind read of the 2026-11-30 refresh found rows created or rewritten that morning only 71% correct. Four causes
sat at the point where rows are written:
  1. weekdays invented from a home page's "today's specials" box (atlas/rolling.py, kind 'today'): the box shows the
     current day's card with no weekday, and the parser stored the union of the days it happened to read the page on
     ("Mon & Fri"). Fixed in rolling.py: such an entry gets a row only when its own words state its days.
  2. an invented start date: discover.apply_closure moved every active row of a venue to the day after a holiday
     closure weeks away ("closed december 25-26" -> valid_from 2026-12-27 on a running Friday special). Fixed there:
     only a closure in force moves a start date.
  3. days dropped, widened or narrowed on a write: a page-set rewrite to no days (C095 "Mon" -> every day), a new row
     with no days under "kids eat free every monday!", a row on one window of a "monday - friday: ... saturday: ...
     sunday: ..." schedule, four listed December dates stored as every Wed & Fri.
  4. an online-only price or a required code served as in-store: page_set.raw_row wrote every row `in_store` with no
     code. Fixed in page_set.raw_row through channel_code() below.

This module holds the pure checks (days_conflict, start_unquoted, channel_code / channel_conflict), the hold they put
a row in, and the store scan behind `jobs hold-row-terms`.

The hold (doubt.py reason `terms_doubt`): hold hold_terms:<id> (holds.py) = {cause, why, at, fp}. It applies while the
row's terms are still the ones it was marked on (fp: days, hours, dates, channel, code, price), so a rewrite to other
terms lifts it by itself (the writer then judges the new terms again). It never touches deal_override and never
rewrites a row: the stored terms stay, only serving stops. An owner restore made after the mark wins (doubt.py).
ATLAS_HOLD_TERMS=0 turns the hold, the write-time marking and every write-point change of this decision off (review of
#93, 2026-12-04: off is main's behaviour; see on())."""
from __future__ import annotations

import hashlib
import json
import os
from ..switches import switch as _switch
import re
from datetime import date, timedelta

HOLD_KEY = "hold_terms:"
CAUSES = ("today_box", "start_date", "days_quote", "days_dated", "channel")   # (hold causes; "days" = both days rules)


def on() -> bool:
    """ATLAS_HOLD_TERMS (default on). Off (`0`): every change of "Row terms the page states" is off, not only the hold:
    the write-point code / channel fill, the page-set channel / code, the rolling today-block and printed-price rules,
    the page-set days-erasure guard and apply_closure's skip of a closure not yet begun (review of #93, 2026-12-04:
    off is main's behaviour)."""
    return _switch("ATLAS_HOLD_TERMS")


# ------------------------------------------------------------------------------------------------ the hold
def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def fingerprint(row: dict) -> str:
    """The terms a mark is about: days, hours, dates, channel, code, price (pure)."""
    d = _jl(row.get("days"))
    key = [sorted(d) if isinstance(d, list) else None, row.get("start_time"), row.get("end_time"),
           row.get("valid_from"), row.get("valid_to"), row.get("channel"), str(row.get("code") or "").lower() or None,
           row.get("price")]
    return hashlib.sha1(json.dumps(key, default=str).encode()).hexdigest()[:16]


def mark(con, did: str, cause: str, why: str, now: str | None = None, by: str | None = None) -> bool:
    """Hold one row (hold hold_terms:<id> (holds.py)), on its current terms. False when the row is not stored. `by` names the
    job that set it (`repair-row-terms`, so its --undo lifts only its own holds). Writes; the caller commits."""
    from . import store
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    if r is None:
        return False
    from . import holds as _holds
    old = _holds.get(con, HOLD_KEY, did)
    old = (old,) if old is not None else None
    fp = fingerprint(dict(r))
    at = now or store.now_iso()
    if old:
        try:
            o = json.loads(old[0])
            if o.get("fp") == fp and o.get("cause") == cause:
                at = o.get("at") or at              # the same hold on the same terms: its time is kept
        except ValueError:
            pass
    v = {"cause": cause, "why": str(why)[:300], "at": at, "fp": fp}
    if by:
        v["by"] = by
    _holds.put(con, HOLD_KEY, did, json.dumps(v))          # (plan PR 21) the typed hold table
    return True


def clear(con, did: str, causes: tuple = CAUSES) -> None:
    """Lift a hold of one of `causes` (a later write found the terms stated). Writes; the caller commits."""
    from . import holds as _holds
    r = _holds.get(con, HOLD_KEY, did)
    if not r:
        return
    try:
        cause = json.loads(r).get("cause")
    except ValueError:
        cause = None
    if cause in causes or cause is None:
        _holds.drop(con, HOLD_KEY, did)


def holds(con, deal_ids: list[str], today: str | None = None) -> dict[str, tuple[str, str]]:
    """{deal_id: (cause, since)} of the rows held here whose terms are still the marked ones (a start_date hold lapses
    once the row's start date is today or past). Reads only; {} when off."""
    if not on() or not deal_ids:
        return {}
    from . import store
    today = str(today or store.now_iso())[:10]
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        try:
            from . import holds as _holds
            marks = _holds.many(con, HOLD_KEY, chunk)                   # (plan PR 21) the typed hold table
        except Exception as e:  # noqa: BLE001 - a store without the hold table: no such hold
            if not store.absent(e):
                raise                   # (2026-12-22) unread holds are not "no holds": a held row could be served
            return {}
        if not marks:
            continue
        rows = {r["deal_id"]: dict(r) for r in con.execute(
            f"SELECT * FROM deals WHERE deal_id IN ({','.join('?' * len(marks))})", list(marks))}
        for did, v in marks.items():
            try:
                m = json.loads(v)
            except ValueError:
                continue
            r = rows.get(did)
            if r is None or m.get("fp") != fingerprint(r):
                continue
            if m.get("cause") == "start_date" and str(r.get("valid_from") or "")[:10] <= today:
                # (review of #93) a start date the page does not state misleads only while it is ahead: once it has
                # passed (the day after a closure that is now over), the row serves as a running offer again
                continue
            out[did] = (str(m.get("cause") or "days"), str(m.get("at") or ""))
    return out


# ------------------------------------------------------------------------------------------------ the page's text
def _text(page_text: str | None) -> str:
    from . import lineage, verify
    return verify._fold(lineage.visible(page_text or ""))


def _span(t: str, quote: str | None):
    from . import tiers, verify
    q = verify._fold(quote or "")
    if len(re.sub(r"[^a-z0-9]", "", q)) < 8:
        return None
    return tiers._quote_span(t, q)


def _spans_all(t: str, quote: str | None, cap: int = 12) -> list[tuple[int, int]]:
    """Every place the quote's words stand on the page in order (a day-by-day list prints one entry under each of its
    days), else tiers._quote_span's one place."""
    from . import verify
    q = verify._fold(quote or "")
    words = re.findall(r"[a-z0-9$%]+", q)
    out = []
    if words and sum(len(w) for w in words) >= 10:
        for m in re.finditer(r"\W{0,6}".join(re.escape(w) for w in words), t):
            out.append((m.start(), m.end()))
            if len(out) >= cap:
                break
    if not out:
        sp = _span(t, quote)
        if sp:
            out.append(sp)
    return out


# ---- 3. days: the weekday (or date) words adjacent to the quote
# (Measured on the 11-30 store copy, docs/DECISIONS.md: a nearest weekday word within 160 characters before the quote,
# a schedule block "after" the quote taken as its days, and month words read loosely ("margarita 6" as March 6) were
# wrong in nearly every sampled flag: day-by-day lists print the next day's heading right after an entry, and "wed",
# "sat", "sun" alone are not read as days. Only these adjacent forms are kept.)
HEAD_BEFORE = 25         # a weekday heading immediately above the quote: nothing but punctuation and a few words between
BLOCK_BEFORE = 900       # a happy-hour schedule block ("happy hour monday - friday: 4 pm -10pm saturday: ...") this close
BLOCK_AFTER = 8          # ... or starting right after the quote ("$6 house wine ... tuesday social hour 3 pm - 6 pm")
PAIR_REACH = 30          # a block's weekday and its clock window: one statement
PAIR_GAP = 40            # consecutive (weekday, window) pairs of one block
DATE_BEFORE = 300        # a calendar date this close before the quote, no price between: the offer's date
DATE_AHEAD_D, DATE_PAST_D = 45, 0    # ... only a date from today to 45 days on (an event's), not a past post's
_NOT_DAYS = re.compile(r"\b(?:daily|every ?day|weekly|weekday|today'?s?)\s+(?:[a-z]+\s+){0,2}?(?:specials?|deals?|"
                       r"features?|menu|offers?|soup|catch|happenings?|events?|low prices?)\b", re.I)
_DAILY_WORD = re.compile(r"^(?:daily|every ?day|nightly|every night|seven days|7 days|all week)$", re.I)
_SENT_END = re.compile(r"[.?](?:\s|$)")
_ALLDAY = re.compile(r"\ball day\b|\ball night\b", re.I)
_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december")
_DATE_NEAR = re.compile(r"\b(?P<mn>january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|"
                        r"september|sept|sep|october|oct|november|nov|december|dec)\.?\s+(?P<md>\d{1,2})(?:st|nd|rd|th)?"
                        r"(?:,?\s+(?P<my>20\d\d))?\b(?![\d.:%])"
                        r"|(?<![\d$./])\b(?P<sm>1[0-2]|0?[1-9])/(?P<sd>3[01]|[12]\d|0?[1-9])(?:/(?P<sy>\d{2,4}))?\b(?![\d%])",
                        re.I)
_RANGE_GAP = re.compile(r"^[\s,.(]*(?:-|–|to|through|thru|until|till)[\s,.(]*(?:[a-z]+day,?\s*)?$", re.I)


def _date_of(m, today: str | None) -> date | None:
    """The date a _DATE_NEAR match names (its own year, else the year that puts it nearest today); None for a
    fraction ("1/2")."""
    if m.group("mn"):
        mon = next(i for i, n in enumerate(_MONTH_NAMES) if n.startswith(m.group("mn").lower()[:3])) + 1
        day, yr = int(m.group("md")), m.group("my")
    else:
        mon, day, yr = int(m.group("sm")), int(m.group("sd")), m.group("sy")
        if (mon, day) in ((1, 2), (1, 3), (1, 4), (2, 3), (3, 4)) and not yr:
            return None
    if yr:
        try:
            return date(int(yr) + (2000 if len(yr) == 2 else 0), mon, day)
        except ValueError:
            return None
    try:
        t0 = date.fromisoformat(str(today)[:10]) if today else date.today()
    except ValueError:
        return None
    best = None
    for y in (t0.year - 1, t0.year, t0.year + 1):
        try:
            x = date(y, mon, day)
        except ValueError:
            continue
        if best is None or abs((x - t0).days) < abs((best - t0).days):
            best = x
    return best


def _runs(text: str) -> list[tuple[int, int, set[int] | None, bool]]:
    """tiers._day_runs without "daily specials" / "today's specials" (a heading, not a schedule) and lone short words
    that may be English ("sun", "sat", "wed", "mon")."""
    from . import tiers
    masked = _NOT_DAYS.sub(lambda m: " " * len(m.group(0)), text)
    return [r for r in tiers._day_runs(masked) if r[2] is not None]


def _block(t: str, lo: int, hi: int) -> list[tuple[int, int, set[int]]]:
    """The schedule blocks in t[lo:hi]: two or more (weekday run, clock window or "all day") pairs in a row, each
    window within PAIR_REACH after its days (or, the clock-first way, just before them: "4 pm - 6 pm weekdays | 3 pm -
    6 pm saturdays"), the pairs at most PAIR_GAP apart with no price between, and no opening-hours words just before.
    [(start, end, days)] in page positions."""
    from . import tiers
    seg = t[lo:hi]
    spans = tiers._spans(seg)
    runs = [r for r in _runs(seg) if not r[3]]
    pairs, used = [], set()
    for i, (s, e, days, _dated) in enumerate(runs):
        nxt_run = runs[i + 1][0] if i + 1 < len(runs) else len(seg)
        # a clock window belongs to the nearest weekday run before it ("sunday night happy hour mon-fri 3pm-7pm": the
        # window is Mon-Fri's, not Sunday's)
        w = next((sp for sp in spans if e <= sp[0] <= min(e + PAIR_REACH, nxt_run) and sp[0] not in used), None)
        if w is not None:
            used.add(w[0])
            pairs.append((s, w[1], days))
            continue
        m = _ALLDAY.search(seg[e:min(e + PAIR_REACH, nxt_run)])
        if m:
            pairs.append((s, e + m.end(), days))
            continue
        prev_end = runs[i - 1][1] if i else 0
        m = re.search(r"\ball day\s*$", seg[max(prev_end, s - 12):s])          # "... all day sunday"
        if m:
            pairs.append((max(prev_end, s - 12) + m.start(), e, days))
        # (a clock printed before a weekday is not taken as its window: "friday double happy hour 5 pm - 7 pm & 11 pm
        # - 1 am taco tuesday" read Tuesday into the happy hour's block)
    out, cur = [], []
    for p in pairs:
        if cur and (p[0] - cur[-1][1] > PAIR_GAP or tiers._PRICE.search(seg[cur[-1][1]:max(p[0], cur[-1][1])])):
            if len(cur) >= 2:
                out.append(cur)
            cur = []
        cur.append(p)
    if len(cur) >= 2:
        out.append(cur)
    res = []
    for c in out:
        a, b = c[0][0], c[-1][1]
        if tiers._HOURS_WORDS.search(seg[max(0, a - 30):a]):
            continue                         # the place's opening hours, not an offer's schedule
        res.append((lo + a, lo + b, set().union(*[p[2] for p in c])))
    return res


def days_said(page_text: str | None, quote: str | None, today: str | None = None) -> dict | None:
    """The weekdays the page states for the offer quoted, from the words adjacent to the quote: the quote's own day
    words (with a schedule block the quote opens inside); else a weekday heading immediately above it (HEAD_BEFORE);
    else a schedule block starting right after it, or a happy-hour schedule block above it; else a calendar date near
    today just above it. {days: set, where, dated: bool, text} at the quote's first place on the page, or None
    (nothing adjacent, the quote not on the page, or an exception that names a day). Pure."""
    got = days_said_all(page_text, quote, today)
    return got[0] if got else None


def days_said_all(page_text: str | None, quote: str | None, today: str | None = None) -> list[dict]:
    """days_said at every place the quote stands on the page (places with nothing adjacent left out). Pure."""
    return [g for g in _said_places(page_text, quote, today) if g]


def _said_places(page_text: str | None, quote: str | None, today: str | None = None) -> list[dict | None]:
    t = _text(page_text)
    return [_said_at(t, a, b, today) for a, b in _spans_all(t, quote)]


def _listed_dates(t: str, lo: int, hi: int, today: str | None) -> set | None:
    """The calendar dates listed one by one in t[lo:hi] ("december 4th - film one * december 11th - ... * wednesday,
    december 23rd"): three or more, none joined to the next as a from-to range ("valid 11/1/2026 - 12/31/2026"); else
    None. Pure."""
    ms = list(_DATE_NEAR.finditer(t[lo:hi]))
    out = set()
    for a, b in zip(ms, ms[1:]):
        if _RANGE_GAP.match(t[lo + a.end():lo + b.start()]):
            return None
    for m in ms:
        d0 = _date_of(m, today)
        if d0:
            out.add(d0)
    return out if len(out) >= 3 else None


def _said_at(t: str, qs: int, qe: int, today: str | None = None) -> dict | None:
    """days_said at one place of the quote (t[qs:qe]); a dated one carries the dates listed around it (`listed`)."""
    got = _said_at0(t, qs, qe, today)
    if got and got.get("dated"):
        got["listed"] = _listed_dates(t, max(0, qs - DATE_BEFORE), qe, today)
    return got


def _said_at0(t: str, qs: int, qe: int, today: str | None = None) -> dict | None:
    from . import tiers
    q = t[qs:qe]
    if tiers._DAY_EXCEPT.search(q):
        return None
    # (the quote's own day words, opening hours aside: "hours: sunday - thursday: 4pm - 10pm" in a long quote; a dated
    # heading counts only when the quote opens with it: one further in is the next listing the quote ran into,
    # "50% appetizer 11:00 am - 09:00 pm ... wednesday december 2n")
    rq = [r for r in _runs(q) if not tiers._HOURS_WORDS.search(q[max(0, r[0] - 30):r[0]]) and (not r[3] or r[0] <= 3)]
    if rq:
        # the quote opens inside a schedule block that starts before it ("mon-fri 12-7pm · [sat-sun 4-7pm ...]")
        blk = [b for b in _block(t, max(0, qs - 300), qe) if b[0] < qs <= b[1] + 20]
        days = set().union(*[r[2] for r in rq]) | (blk[-1][2] if blk else set())
        sp = tiers._spans(q)
        clocked = any(abs(a - r[1]) <= 20 or abs(r[0] - b) <= 20 for r in rq for a, b, _x, _y in sp)
        return {"days": days, "where": "quote", "dated": any(r[3] for r in rq), "runs": len(rq) + len(blk),
                "clocked": clocked, "text": q[rq[0][0]:rq[-1][1]][:80]}
    # a weekday heading immediately above the quote ("monday november 30th happy hour! $10 margaritas ...", "tuesday:
    # $3 tacos"): nothing but a few words, no price and no sentence end between
    off = max(0, qs - HEAD_BEFORE - 80)          # (read from further up, so a long run is read whole)
    head = [r for r in _runs(t[off:qs]) if off + r[1] >= qs - HEAD_BEFORE and
            not _DAILY_WORD.match(t[off + r[0]:off + r[1]].strip())]
    if head:
        s, e, d, dated = head[-1]
        gap = t[off + e:qs]
        # not the tail of the line before ("$10 burgers every thursday and [game day promos ...]"), not a schedule line
        # of its own ("sunday: 12pm-6pm ** complimentary delivery", "brunch sat - sun 11am - 4pm $25 lunch fixe")
        own_clock = any(sp[0] <= 12 for sp in tiers._spans(t[off + e:min(qs, off + e + 40)]))
        if not tiers._PRICE.search(gap) and not _SENT_END.search(gap) and not own_clock and \
                not tiers._PRICE.search(t[max(0, off + s - 30):off + s]) and \
                not tiers._HOURS_WORDS.search(t[max(0, off + s - 30):qs]):
            blk = [b for b in _block(t, max(0, qs - 400), qs) if b[1] >= off + e - 2]
            if blk:
                # the heading closes a schedule block ("happy hour 4 pm - 6 pm weekdays | 3 pm - 6 pm saturdays")
                return {"days": blk[-1][2], "where": "block_before", "dated": False, "narrow_only": True,
                        "text": t[blk[-1][0]:blk[-1][1]][:120]}
            return {"days": d, "where": "heading", "dated": dated, "text": t[off + s:off + e][:80]}
    after = [b for b in _block(t, qe, min(len(t), qe + BLOCK_AFTER + 400)) if b[0] - qe <= BLOCK_AFTER]
    if after:
        b = after[0]
        return {"days": b[2], "where": "block_after", "dated": False, "narrow_only": True, "text": t[b[0]:b[1]][:120]}
    before = _block(t, max(0, qs - BLOCK_BEFORE), qs)
    if before:
        b = before[-1]
        # a happy-hour schedule over the menu it governs ("happy hour monday - friday: 4 pm -10pm saturday: ... happy
        # hour menu ... house chardonnay $ 5"); not when another weekday heading stands between the block and the
        # quote (the quote is under that day: "happy hour monday-friday 3pm-6pm ... tuesday taco specials ... $7")
        hh = _HH.search(t[max(0, b[0] - 30):b[0]]) or _hh_between(t[b[1]:qs])
        if hh and not _runs(t[b[1]:qs]):
            return {"days": b[2], "where": "block_before", "dated": False, "narrow_only": True,
                    "text": t[b[0]:b[1]][:120]}
    # a calendar date near today just above the offer ("bubbles & bows: a sparkling holiday tasting dec 12 2:00 pm -
    # 5:00 pm ... tickets are $35"): the offer is that date's
    off = max(0, qs - DATE_BEFORE)
    for m in reversed(list(_DATE_NEAR.finditer(t[off:qs]))):
        d0 = _date_of(m, today)
        if d0 is None:
            continue
        try:
            t0 = date.fromisoformat(str(today)[:10]) if today else date.today()
        except ValueError:
            return None
        if not -DATE_PAST_D <= (d0 - t0).days <= DATE_AHEAD_D:
            return None
        if not tiers._PRICE.search(t[off + m.end():qs]) and not tiers._HOURS_WORDS.search(
                t[max(0, off + m.start() - 40):off + m.start()]) and not _NOT_A_DATE.search(
                t[max(0, off + m.start() - 30):off + m.start()]):
            return {"days": set(), "where": "date_before", "dated": True, "text": m.group(0)}
        return None
    return None


_NOT_A_DATE = re.compile(r"\b(?:updated|posted|published|copyright|est\.?|since|reviewed|wrote|ago|expires?|expiry|"
                         r"expiration|ends?|ended|until|till|through|thru|by)\b\W*$", re.I)


_HH = re.compile(r"\bhappy\s?hours?\b", re.I)


def _hh_between(gap: str) -> bool:
    """A happy-hour menu under its schedule: "happy hour monday - friday ... happy hour menu ... wines ... $5"."""
    return bool(_HH.search(gap[:200]))


# (2026-11-30, the two-reader read of the rows this job would hold, judging/row-terms-ab-2026-11-30) the days rules
# kept, by name: `days_quote` (its quote names one run of days with a clock, the row is every day: 11 wrong / 2 right
# by both readers) and `days_dated` (the page dates the offer: 9 / 2). Removed: a schedule block beside the offer
# covering more days (7 / 9, six of the seven the low-harm fewer-days kind) and an undated weekday heading above the
# quote (8 / 6, 3 split; with a "the page says every day" guard still about 8 / 2 / 3, under the 75% target, so not
# tuned further on 17 rows). The right rows of the kept rules were loyalty / member perks (no schedule of their own)
# and a row another of whose quotes says "daily": both guarded.
DAYS_RULES = ("days_quote", "days_dated")
_PERK = re.compile(r"\b(?:rewards?|loyalty|points?|members?(?:hip)?|sign[- ]?up|signing up|book club|subscribe|"
                   r"newsletter|e-?club|vip club|join (?:our|the) (?:list|club|program))\b", re.I)


def days_check(row: dict, quote: str | None, page_text: str | None, today: str | None = None,
               quotes: list[str] | None = None, rules: tuple = DAYS_RULES) -> tuple[str, str] | None:
    """(rule, why) when the row's days disagree with the words adjacent to its quote under one of `rules`, else None.
    Not judged: a loyalty / member perk (its title, summary or quotes name rewards, points, members, a sign-up), or a
    row any of whose quotes (`quotes`, all its cited lines) says every day. Where the quote stands in several places (a
    day-by-day list), the row conflicts only when every place disagrees. Pure."""
    from . import discover
    allq = [q for q in (quotes or []) + [quote] if q]
    if _PERK.search(" ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + allq)):
        return None
    if any(discover._DAILY_SAID.search(q) for q in allq):
        return None
    # (second review of #93) the quote's own dated headings: a quote that holds two or more is a stretch of a day-by-day
    # list, not one listing ("monday november 30th happy hour! ... tuesday december 1st happy hour! ..." quoted for a
    # Sunday row); a quote that opens with one is that day's listing, and a row on that weekday agrees with it, even when
    # the date is no longer on the page ("thursday november 12th happy hour! $1 off drafts ..." placed on the Monday copy)
    from . import verify
    dq = [r for r in _runs(verify._fold(quote or "")) if r[3]]
    if len(dq) >= 2:
        return None
    d0 = _jl(row.get("days"))
    if dq and dq[0][0] <= 3 and isinstance(d0, list) and d0 and dq[0][2] & set(d0):
        return None
    places = _said_places(page_text, quote, today)
    if not any(places) or (len(places) > 1 and not all(places)):
        return None             # (a place with nothing adjacent may be the row's own day's listing: not judged)
    first = None
    for got in places:
        w = _conflict_at(row, quote, got)
        if w is None or w[0] not in rules:
            return None
        first = first or w
    return first


def days_conflict(row: dict, quote: str | None, page_text: str | None, today: str | None = None,
                  quotes: list[str] | None = None, rules: tuple = DAYS_RULES) -> str | None:
    """days_check's reason only. Pure."""
    got = days_check(row, quote, page_text, today, quotes, rules)
    return got[1] if got else None


def _conflict_at(row: dict, quote: str | None, got: dict) -> str | None:
    from . import discover
    explicit = row.get("_window_days") is not None          # the row's per-day windows name its days one by one
    d = row.get("_window_days") if explicit else _jl(row.get("days"))
    stated = isinstance(d, (list, set, tuple)) and bool(d) and (explicit or len(set(d)) < 7)
    have = set(d) if stated else set(range(7))
    vf, vt = row.get("valid_from"), row.get("valid_to")
    daily_quote = bool(quote and discover._DAILY_SAID.search(quote))
    if got["dated"]:
        # a dated heading ("monday november 30th ...", "saturday, december 12, 2026 ..."): one date's listing
        if vf and vt:
            try:
                a, b = date.fromisoformat(str(vf)[:10]), date.fromisoformat(str(vt)[:10])
            except ValueError:
                return None
            listed = got.get("listed")
            if (b - a).days <= 6 or not listed:
                return None                     # a one-off, one week's run or a promotion period: not judged here
            runs_on = {a + timedelta(days=i) for i in range((b - a).days + 1)}
            runs_on = {x for x in runs_on if x.weekday() in have}
            extra = sorted(x for x in runs_on if x not in listed)
            if not extra:
                return None
            return ("days_dated", f"days: the page lists dates {sorted(x.isoformat() for x in listed)} beside the "
                                  f"offer; the row also runs on {', '.join(x.isoformat() for x in extra[:4])}")
        if vf or vt:
            return None
        if not stated and not daily_quote:
            return "days_dated", f"days: the page dates the offer ({got['text']!r}); the row is every day with no date"
        if stated and got["days"] and not got["days"] & have:
            return "days_dated", f"days: the page lists the offer under {got['text']!r}; the row has {sorted(have)}"
        return None
    if got["days"] == have:
        return None
    if not stated and daily_quote:
        return None
    if got["where"] == "quote":
        # a quote's own day words are judged loosely: only an every-day row whose quote names one run of days, as a
        # schedule (a clock window beside it), and no "daily" ("mon-thur 4pm - 8pm (happy hour)", "happy hour: 3 pm to
        # 6 pm monday thru friday"). (A row on other days than its quote names, or a day named in passing, "weekend
        # specials", "pork chop sunday supper", was mostly wrong to hold on the store copy)
        if not stated and got.get("runs") == 1 and len(got["days"]) < 7 and got.get("clocked"):
            return "days_quote", f"days: its quote names {sorted(got['days'])} ({got['text']!r}); the row is every day"
        return None
    # (2026-11-30, two-reader read) an undated weekday heading or a schedule block beside the offer is no longer a
    # reason to hold (removed rules `days_heading`, `days_block`)
    return None


# ---- 2. a start date the page does not state
def start_unquoted(row: dict, quotes: list[str], page_text: str | None, today: str) -> str | None:
    """Why the row's start date is not the page's, or None: a valid_from after today that neither its quotes nor the
    page names anywhere (page_set.date_quoted's spellings; the first of a month the page names counts: "december
    special" -> 12-01). (On the store copy a date named only further up the page, an event list's heading, was right
    in every sampled row: only a date the page never states is held.) Pure."""
    from . import page_set
    vf = row.get("valid_from")
    if not vf or str(vf)[:10] <= str(today)[:10]:
        return None
    t = _text(page_text) if page_text else ""
    texts = [q for q in quotes or [] if q] + ([t] if t else [])
    if page_set.date_quoted(str(vf)[:10], texts):
        return None
    try:
        d0 = date.fromisoformat(str(vf)[:10])
    except ValueError:
        return None
    mn = _MONTH_NAMES[d0.month - 1]
    if d0.day == 1 and re.search(rf"\b(?:{mn}|{mn[:3]})\b", " ".join(texts), re.I):
        return None
    return f"start date {vf}: not named by its quotes or the page"


# ---- 4. channel and code
_CODE = re.compile(r"\b(?:promo(?:tion(?:al)?)?\s+code|coupon\s+code|discount\s+code|offer\s+code|use\s+code|"
                   r"with\s+code|enter\s+code|apply\s+code|code)\s*[:\-]?\s*[\"'“”]?([a-z0-9][a-z0-9_-]{2,19})\b", re.I)
_CODE_STOP = frozenset("at is for to the and below above here in on when required needed checkout online only applies "
                       "applied will must from of your a an this that be can expires valid not with or no".split())
# an offer's online channel in its own words ("30% off your orders online", "10% off online only", "order online and
# receive ...", "15% off your next online order") or a shop's product listing ("choose options ... bonus: free cooler
# bag"); never a site's navigation ("online ordering", "shop online", "order online": 3 of 3 such flags were wrong on
# the store copy)
_ONLINE = re.compile(r"\b(?:on|for|with|to) (?:your |all |any |every )?(?:next |first )?online (?:orders?|purchases?)\b|"
                     r"\b\d{1,2}\s?% off (?:your |all |any )?(?:next |first )?(?:online orders?|orders? online)\b|"
                     r"\b(?:your|all|any) orders? (?:placed )?online\b|\borders (?:placed )?online\b|"
                     r"\bonline (?:only|exclusive|orders? only|purchases? only)\b|"
                     r"\border online (?:and|to) (?:get|receive|save|enjoy)\b|\bweb(?:site)? (?:orders? only|exclusive)\b|"
                     r"\bchoose options\b|\bfree shipping\b|\bships? free\b", re.I)
_SHOP = re.compile(r"\bchoose options\b|\bfree shipping\b|\bships? free\b", re.I)
_ONLINE_PAGE = re.compile(r"\b\d{1,2}\s?% off (?:all |your )?online orders?\b|\bonline orders? (?:get|save|receive) "
                          r"\d{1,2}\s?%", re.I)
_ONLINE_PRICE = re.compile(r"\bdiscounted price is\b", re.I)
_APP = re.compile(r"\b(?:in|on|through|via|with) (?:our|the) (?:mobile )?app\b|\bapp[- ](?:only|exclusive)\b|"
                  r"\bmobile order(?:s|ing)? only\b|\bonly (?:in|on) (?:our|the) app\b", re.I)
# (review of #93) an app phrase that does not limit the offer: Slice's ordering-site footer ("order on the app we prefer no
# crazy fees", 10 of 24 app flags on the store copy), a loyalty challenge ("... challenge on our mobile app for 25
# points"), gift cards sold "via our app", or an offer sold "in-store and through the app"
_APP_NOT = re.compile(r"^\s*we prefer\b|^[^.!|]{0,25}\bpoints?\b|^\s*store\b", re.I)
_APP_NOT_BEFORE = re.compile(r"(?:\bchallenge|\bgift cards?(?: available now)?|"
                             r"\b(?:in[- ]store|dine[- ]in) (?:and|or)(?: (?:through|via|on|in))?(?: (?:the|our))?"
                             r"(?: [a-z']+){0,3})\W*$", re.I)


def _app_in(text: str):
    """The first _APP match in text that limits an offer to the app (none of _APP_NOT / _APP_NOT_BEFORE), else None."""
    for m in _APP.finditer(text):
        if _APP_NOT.search(text[m.end():m.end() + 40]) or _APP_NOT_BEFORE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        return m
    return None


_IN_STORE = re.compile(r"\b(?:in[- ]store|dine[- ]in|in[- ]house|in person|at the bar)(?: only)?\b", re.I)


# (second review of #93) a code that is not a promo code: "dress code: CASUAL" was filled into a row as its code
_NOT_PROMO_CODE = re.compile(r"\b(?:dress|zip|postal|post|area|qr|bar|country|source|color|colour|secret|morse)\s*-?\s*code\b",
                             re.I)


def code_of(text: str | None) -> str | None:
    """The promo code a text names ("25% off everything with code monday25" -> "MONDAY25"), else None. A code
    word must hold a digit and a letter (all digits is more often a store number), or be a capitalised word of four or
    more letters in the original text. Pure."""
    for m in _CODE.finditer(text or ""):
        tok = m.group(1)
        if tok.lower() in _CODE_STOP or _NOT_PROMO_CODE.search((text or "")[max(0, m.start() - 12):m.start() + 5]):
            continue
        if (re.search(r"\d", tok) and re.search(r"[a-z]", tok, re.I)) or (len(tok) >= 4 and tok.isupper()):
            return tok.upper()
    return None


def channel_code(quotes: list[str], page_text: str | None) -> dict:
    """{channel, code, why} the page states for an offer: from its quotes and the lines just before them (200
    characters) and after (80). channel 'online' (an online-order price or shop page: "15% off online orders" above a
    "discounted price is $25.50" menu, "choose options ... bonus: free cooler bag"), 'app' (an app-only price), None
    (not stated: the caller keeps its default). A code named there is returned. Pure."""
    qtext = " ".join(q for q in quotes or [] if q)
    t = _text(page_text) if page_text else ""
    after, above = [], []
    for q in quotes or []:
        sp = _span(t, q) if t else None
        if sp:
            after.append(t[sp[1]:sp[1] + 80])
            above.append(t[max(0, sp[0] - 200):sp[1]])
    # the channel from the quote and the lines above it (its heading); a code from the quote or the line just after it
    # (one above it is the previous offer's: "24ct. wings use code: wingwed24 ... [thursday & sunday prime rib]")
    # (review of #93, 2026-12-04) on a coupon list the lines beside one offer are the next or previous offer's ("free
    # wonton soup on purchase over $35" followed by the next coupon's "code: ed35"; "30% off your orders online" above
    # "milk tea on purchase over $25"): a code and an offer's own channel words count only in the quote itself; only a
    # shop page's chrome ("choose options", "free shipping") counts in the lines above
    near = " ".join([qtext] + above)
    code = code_of(qtext)
    if code and (len({_loose(c) for q in quotes or [] if q for c in page_codes(q)}) > 1 or
                 re.search(r"\bcodes?\s*[:\-]?\s*[\"'“”]?[a-z0-9][a-z0-9%_-]{2,19}[\"'“”]?\s*(?:or|and|,|/)\s*[a-z]*\d",
                           qtext, re.I)):
        code = None                 # several codes in its own lines (a tiered offer: "$5 off code volume5, $10 off ..."):
                                    # which is this row's is not stated
    am = _app_in(qtext)
    if am:
        return {"channel": "app", "code": code, "why": f"app: {am.group(0)!r}"}
    m = _ONLINE.search(qtext) or _SHOP.search(near)
    if m and not _IN_STORE.search(qtext):
        return {"channel": "online", "code": code, "why": f"online: {m.group(0)!r}"}
    if t and _ONLINE_PAGE.search(t) and (_ONLINE_PRICE.search(near) or _online_menu_price(quotes, page_text)):
        return {"channel": "online", "code": code, "why": f"online: {_ONLINE_PAGE.search(t).group(0)!r} on the page and "
                                                          f"the offer's price is the online menu's"}
    return {"channel": None, "code": code, "why": None}


def channel_conflict(row: dict, quotes: list[str], page_text: str | None) -> str | None:
    """Why the row's channel or code is not the page's, or None: the page states an online or app channel and the row
    says in store, or names a code the row does not carry. (Since the two-reader read this is the scan's finder of
    candidates for the repair below, not a hold.) Pure."""
    got = channel_code(quotes, page_text)
    ch = str(row.get("channel") or "")
    bad = []
    if got["channel"] and ch == "in_store":
        # (a row saying `any` or another channel makes no in-store claim: only an in-store row is judged)
        bad.append(f"channel {ch}, the page: {got['why']}")
    if got["code"] and str(row.get("code") or "").upper() != got["code"]:
        bad.append(f"code {row.get('code') or 'none'}, the page names code {got['code']}")
    return "; ".join(bad) or None


# ---- 4b. (2026-11-30, two-reader read) channel and code repaired from the row's own words
# In 70 of the 78 rows both readers judged wrong for channel / code, the row's own title or summary already named the
# code or said online / app / website: only the `channel` and `code` fields were wrong (page_set.raw_row wrote every row
# in store with no code). So these are filled from the row's text, at the write point and by `jobs repair-row-terms`,
# instead of holding the row. Guards from the read: a negation ("not for online or take-out", P075) never sets online;
# a dine-in / present-at-payment offer keeps in_store and gets its code (P140); a code the stored page no longer shows
# while it shows another one near the offer is held, not filled (P054, P083: TURKEY20 vs FRIDAY20); a page whose prices
# are an online-ordering menu's ("15% off online orders" over "discounted price is $29.75", P022, P085) makes it online.
_T_ONLINE = re.compile(r"\bonline (?:orders?|customers?|purchases?|only|exclusive|pickup)\b|"
                       r"\b(?:ordered|orders? placed) online\b|\border online (?:only|to get|and (?:get|receive|save))\b|"
                       r"\b(?:direct )?website orders?\b|"
                       # (second review of #93) "on / from our website" only after an ordering verb: "specials listed
                       # on our website" is not an online-only offer
                       # (review of #93, 2026-12-04) never booking / reserving words: "book online", "reservations
                       # via our website" say how to reserve an in-person offer, not where it is redeemed (Upstairs
                       # Circus, Brewery X); nor a bare "via / through our website"
                       r"\b(?:(?:order(?:s|ed|ing)?|placed(?: directly)?|purchased?|bought|buy) (?:on|from|through|via)) "
                       r"(?:the )?(?:venue's |restaurant's |our )?(?:own )?(?:web ?site|"
                       r"online store)\b|\bsite-?wide\b|(?<!not )(?<!n't )(?<!never )\bused online\b", re.I)
# (an app the offer is limited to; never an appetizer: "lunch box special with one app and one entree")
_T_APP = re.compile(r"\b(?:in|through|via|on) (?:the|our) (?:official )?(?:[a-z']+ )?(?:mobile )?app\b(?! and| store)|"
                    r"\bapp[- ](?:only|exclusive)\b|\b(?:first|next) app order\b|\bordering in the app\b", re.I)
_T_NOT_ONLINE = re.compile(r"\bnot (?:valid |available |good )?(?:for |on |with |in )?(?:online|delivery|take-?out|"
                           r"third[- ]party)|\bno online\b|\bexclud(?:es|ing) online\b|\bonline (?:orders? )?excluded\b|"
                           # (second review of #93) a negation after the phrase: "online orders not accepted",
                           # "website orders not eligible", "cannot be used online"
                           r"\b(?:online|website|web) (?:orders?|ordering|purchases?)(?: are| is)? (?:not|never|in"
                           r"eligible)\b|\b(?:can ?not|can't|cannot|may not|won't) be (?:used|redeemed|applied) online\b",
                           re.I)
_T_IN_STORE = re.compile(r"\b(?:dine[- ]in|in[- ]store|in person|carry-?out)(?: (?:or|and|&) (?:pick ?-?up|take-?out|"
                         r"carry-?out))? only\b|\bpresent (?:it |the coupon |coupon )?(?:at|when) pay|\bmust present\b|"
                         r"\bmention (?:the )?coupon\b|\bshow (?:this|the) coupon\b", re.I)


# (review of #93, 2026-12-04) an in-person place named beside the online / app words: "order in the bakery, online or
# in the app" (Einstein Bros) names every channel
_IN_PLACE = re.compile(r"\b(?:in|at) (?:the|our|any) (?:bakery|bakeries|shop|shops|restaurant|restaurants|cafe|caf[eé]s?|"
                       r"bar|store|stores|counter|taproom|brewery|location|locations|drive[- ]thru)\b|\bdrive[- ]thru\b", re.I)


def text_channel_code(title: str | None, summary: str | None) -> dict:
    """{channel: 'online' | 'app' | None, code, why} the row's own title and summary state. Pure."""
    t = " ".join(x for x in (title, summary) if x)
    code = code_of(t)
    if _T_NOT_ONLINE.search(t) or _T_IN_STORE.search(t):
        return {"channel": None, "code": code, "why": "in store (its own words)" if _T_IN_STORE.search(t) else
                "online excluded (its own words)"}
    m_on, m_app = _T_ONLINE.search(t), _app_in(t) or _T_APP.search(t)
    if (m_on or m_app) and (re.search(r"\b(?:dine[- ]in|in[- ]store|in person|walk[- ]in)\b", t, re.I) or
                            _CH_IN_STORE.search(t) or _IN_PLACE.search(t)):
        # every channel named ("available for dine-in, online pickup, and delivery"): not an online-only offer
        return {"channel": None, "code": code, "why": "in store and online (its own words)"}
    if m_on:
        return {"channel": "online", "code": code, "why": f"online: {m_on.group(0)!r} (its own words)"}
    if m_app:
        return {"channel": "app", "code": code, "why": f"app: {m_app.group(0)!r} (its own words)"}
    return {"channel": None, "code": code, "why": None}


def _online_menu_price(quotes: list[str], page_text: str | None) -> bool:
    """The page is an online-ordering menu with its own discount ("15% off online orders") and the row's lines are that
    menu's prices ("original price was $ 35.00 discounted price is $29.75"). Pure."""
    if not page_text:
        return False
    t = _text(page_text)
    if not _ONLINE_PAGE.search(t):
        return False
    for q in quotes or []:
        for a, b in _spans_all(t, q, cap=3):
            if re.search(r"\b(?:discounted price is|original price was)\b", t[max(0, a - 120):b + 120]):
                return True
    return False


_CH_IN_STORE = re.compile(r"\b(?:in[- ]?store|in[- ]?caf[eé]|in[- ]restaurant|in person|dine[- ]in|walk[- ]in|at the bar|"
                          r"at (?:the|our|any|participating) (?:restaurant|cafe|caf[eé]|location|counter|store)s?)\b", re.I)
_CH_ONLINE = re.compile(r"\bonline\b|\bwebsite\b|\bweb ?site\b", re.I)
_CH_APP = re.compile(r"\b(?:mobile )?app\b(?! ?store)", re.I)
_CH_PHONE = re.compile(r"\b(?:by phone|call (?:us|in|ahead)|phone orders?|delivery|pick ?-?up|carry-?out|take-?out)\b", re.I)
BESIDE = 300            # the page text this close around the offer's lines is read for the channels it names


def _loose(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def channels_beside(quotes: list[str], page_text: str | None) -> set[str] | None:
    """The channels the page names around the offer's lines (BESIDE characters either side of each place they
    stand): 'in_store', 'online', 'app', 'phone'. None when no line of the offer is found on the page. Pure."""
    if not page_text:
        return None
    t = _text(page_text)
    found = False
    out: set[str] = set()
    for q in quotes or []:
        for a, b in _spans_all(t, q, cap=4):
            found = True
            w = t[max(0, a - BESIDE):b + BESIDE]
            for name, rx in (("in_store", _CH_IN_STORE), ("online", _CH_ONLINE), ("app", _CH_APP),
                             ("phone", _CH_PHONE)):
                if rx.search(w) or (name == "in_store" and _IN_PLACE.search(w)):
                    out.add(name)
    return out if found else None


def code_well_formed(code: str, pages: list[str]) -> bool:
    """The row's code stands on a page as one code: its letters and digits appear there (any punctuation between:
    "10%off" for 10OFF counts as the page's own code, not a different one), and it is not two or more of the page's
    codes run together ("DS1116DS1117DS1118"). Pure."""
    lc = _loose(code)
    for p in pages:
        codes = [_loose(c) for c in page_codes(p)]
        if any(lc != c and lc.startswith(c) and len(c) < len(lc) for c in codes) and \
                sum(1 for c in codes if c in lc) >= 2:
            return False
    return True


def same_offer_code(quotes: list[str], code: str, pages: list[str]) -> str | None:
    """The well-formed code the page shows for the SAME offer instead of `code`: the offer's quote (the code word in it
    masked) stands on the page with another code in that place ("use code turkey20 for 20% off lane reservations" ->
    the page's "use code friday20 for 20% off lane reservations"). None when the page shows no such line. Pure."""
    lc = _loose(code)
    for q in quotes or []:
        fq = re.sub(r"\s+", " ", (q or "").lower())
        words = re.findall(r"[a-z0-9$%]+", fq)
        if not words or not any(_loose(w) == lc for w in words):
            continue
        pat = r"\W{0,6}".join(r"([a-z0-9][a-z0-9%_-]{2,19})" if _loose(w) == lc else re.escape(w) for w in words)
        for p in pages:
            for mm in re.finditer(pat, _text(p)):
                other = code_of("code " + mm.group(1))
                if other and _loose(other) != lc:
                    return other
    return None


def repair_of(row: dict, quotes: list[str], pages: list[str]) -> dict:
    """What the row's own words (and, for an online-ordering menu, its page) say its channel and code are:
    {set: {field: value} of changes, hold: why or None, why}. (Second review of #93: kept conservative, as answers
    carry no channel field yet.)
      code     only an empty code is filled, from the row's own words, and only with a code that stands on the stored
               page as one code (code_well_formed; no page: filled). Held, not filled, only when the page shows a
               different well-formed code for the same offer (same_offer_code: TURKEY20 vs FRIDAY20). A garbled code
               ("10OFF" for "10%off", three tier codes run together) is neither held nor filled.
      channel  narrowed from in store to online / app only when the row's own words say so AND the page around the
               offer's lines names no in-store or other channel (channels_beside); when the page names several
               channels the row becomes `any`; never without the page; a row already `any` is never narrowed.
    Pure."""
    got = text_channel_code(row.get("title"), row.get("summary"))
    ch = str(row.get("channel") or "")
    pages = [p for p in pages if p]
    out: dict = {}
    why = []
    if got["code"] and not row.get("code"):
        mine = got["code"]
        on_page = any(_loose(mine) in _loose(_text(p)) for p in pages)
        if pages and not on_page:
            other = same_offer_code(quotes, mine, pages)
            if other:
                return {"set": {}, "hold": f"channel: its text names code {mine}, the page now shows {other} for the "
                                           f"same offer", "why": None}
        elif code_well_formed(mine, pages) and (on_page or not pages):
            out["code"] = mine
            why.append(f"code {mine} (its own words)")
    target = got["channel"]
    if not target and got["why"] is None and ch in ("in_store", "") and _online_menu_price(quotes, " ".join(pages)):
        target, got["why"] = "online", "online: the page's prices are its online-ordering menu's"
        beside = {"online"}
    else:
        beside = channels_beside(quotes, " ".join(pages)) if pages else None
        if target == "online" and beside == set() and _online_menu_price(quotes, " ".join(pages)):
            beside = {"online"}         # its own words say online and its prices are the page's online-ordering menu's
    if target and ch in ("in_store", "", "None") and beside:
        # (review of #93, 2026-12-04) narrowed only when the page beside the offer names the target channel itself and
        # no other: a page that names no channel there (an empty set) is no confirmation (Upstairs Circus, Einstein Bros)
        if beside == {target}:
            out["channel"] = target
            why.append(got["why"])
        elif len(beside) >= 2:
            out["channel"] = "any"
            why.append(f"{got['why']}; the page names several channels beside the offer ({', '.join(sorted(beside))})")
    return {"set": out, "hold": None, "why": "; ".join(w for w in why if w) or None}


def page_codes(page_text: str | None) -> list[str]:
    """Every promo code the page's own text names (code_of's rule), in order. Pure."""
    out = []
    for m in _CODE.finditer(_text(page_text) if page_text else ""):
        c = code_of(m.group(0))
        if c and c not in out:
            out.append(c)
    return out


def verify_tight(s: str) -> str:
    from . import verify
    return verify._tight(s or "")


def fill_from_text(row: dict, quotes: list[str] | None = None, page_text: str | None = None) -> list[str]:
    """writer.write_local's step before the write (every row but the rolling parser's): repair_of on the page the row
    was just read from (an empty code the row's own words name; a channel narrowed only as repair_of allows, never
    without the page). Returns what was set. Pure apart from mutating `row`."""
    got = repair_of(row, list(quotes or []), [page_text] if page_text else [])
    for k, v in got["set"].items():
        row[k] = v
    return [f"{k}={v}" for k, v in got["set"].items()]


# ------------------------------------------------------------------------------------------------ the write point
def code_mismatch(row: dict, quotes: list[str], page_text: str | None) -> str | None:
    """The row carries a code the page does not show while the page shows a different well-formed code for the same
    offer (same_offer_code). A garbled code ("10OFF" for "10%off", tier codes run together) is not a reason to hold.
    Pure."""
    mine = str(row.get("code") or "").upper()
    if not mine or not page_text:
        return None
    if _loose(mine) in _loose(_text(page_text)) or not code_well_formed(mine, [page_text]):
        return None
    other = same_offer_code(quotes, mine, [page_text])
    if other:
        return f"channel: the row's code {mine} is not on the page, which shows {other} for the same offer"
    return None


def judge(row: dict, quote: str | None, page_text: str | None, today: str,
          quotes: list[str] | None = None) -> tuple[str, str] | None:
    """(cause, why) of the first check a freshly written row fails on the page it was read from, else None: the days
    rules (DAYS_RULES), a start date the page never names, a code the page contradicts. Pure."""
    if not page_text or not quote:
        return None
    got = days_check(row, quote, page_text, today, quotes)
    if got:
        return got
    w = start_unquoted(row, [quote], page_text, today)
    if w:
        return "start_date", w
    w = code_mismatch(row, [quote], page_text)
    if w:
        return "channel", w
    return None


def after_write(con, did: str, quote: str | None, page_text: str | None, today: str | None = None,
                quotes: list[str] | None = None) -> str | None:
    """writer.write_local's step for a model-written row: hold it when its days, start date or code disagree with the
    page it was just read from (judge); lift a write-time hold the new terms pass. Returns the cause held, or None.
    Never with no page text (nothing judged, any mark kept). Writes; the caller commits."""
    if not on() or not page_text or not quote:
        return None
    from . import store
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    if r is None:
        return None
    today = today or store.now_iso()[:10]
    got = judge(dict(r), quote, page_text, today, quotes)
    if got:
        mark(con, did, got[0], got[1])
        return got[0]
    clear(con, did, WRITE_CAUSES)
    return None


WRITE_CAUSES = ("days", "days_quote", "days_dated", "days_heading", "days_block", "start_date", "channel")


# ------------------------------------------------------------------------------------------------ the store scan
def _stored_page(con, url: str, cache: dict) -> str | None:
    if url in cache:
        return cache[url]
    from . import page_set
    try:
        t, _at = page_set.stored_text(con, url)
    except Exception:  # noqa: BLE001
        t = None
    cache[url] = t
    return t


def closure_back(con, venue_id: str, today: str) -> tuple[str, bool] | None:
    """(the day after the venue's stored closure, the closure is in force today) or None."""
    from . import discover
    r = con.execute("SELECT v FROM meta WHERE k=?", (discover.CLOSURE_META + venue_id,)).fetchone()
    if not r:
        return None
    try:
        c = json.loads(r[0])
        back = (date.fromisoformat(c["to"]) + timedelta(days=1)).isoformat()
        return back, c["from"] <= today <= c["to"]
    except (ValueError, KeyError, TypeError):
        return None


def today_box_ids(con) -> dict[str, str]:
    """{deal_id: why} of the active parser rows written from a home page's today-only block whose entry's words state
    no weekday (rolling.entry_days is None): their days are the mornings the page was read on."""
    from . import rolling
    out: dict[str, str] = {}
    for url, st, ids in con.execute("SELECT e.url, e.state, e.deal_ids FROM rolling_entry e JOIN rolling_page p ON "
                                    "p.url=e.url WHERE p.kind='today'"):
        s = json.loads(st)
        if rolling.entry_days(s.get("text") or "") is not None:
            continue
        seen = sorted({int(k) for k in (s.get("days") or {})})
        for did in json.loads(ids or "[]"):
            out[did] = (f"today_box: {url}'s today-only block names no weekday for {str(s.get('text'))[:60]!r}; days "
                        f"{seen} are the mornings it was read")
    return out


def hold_job(con, apply: bool = False, causes: tuple = CAUSES, served_only: bool = True,
             today: str | None = None) -> dict:
    """`jobs hold-row-terms`: scan(), and with apply each row found is held (mark). Rows with an owner decision on
    file are listed but never marked. Store only; the only write is the meta mark. {counts, held, rows}."""
    from . import rolling, store
    rows = scan(con, causes, today=today, served_only=served_only)
    ids = [r["deal_id"] for rs in rows.values() for r in rs]
    owner = rolling.overridden(con, ids) if ids else set()     # any owner decision on file, whatever its status
    held = 0
    now = store.now_iso()
    for cause, rs in rows.items():
        for r in rs:
            r["owner_decision"] = r["deal_id"] in owner
            if apply and not r["owner_decision"]:
                if mark(con, r["deal_id"], cause, r["why"], now):
                    held += 1
    if apply:
        con.commit()
    return {"dry_run": not apply, "served_only": served_only, "today": today or now[:10],
            "counts": {c: len(rs) for c, rs in rows.items()},
            "counts_served": {c: sum(1 for r in rs if r["served"]) for c, rs in rows.items()},
            "owner_decision": sum(1 for rs in rows.values() for r in rs if r["owner_decision"]),
            "held": held, "rows": rows}


def scan(con, causes: tuple = CAUSES, today: str | None = None, served_only: bool = True) -> dict:
    """`jobs hold-row-terms`: the active venue rows that show one of the four faults, judged on stored page text only
    (no fetch, no model). {cause: [{deal_id, venue_id, title, why, served}]}. served_only: rows tiers.load serves
    (the hold off for this read). Reads only."""
    from . import store, tiers
    today = today or store.now_iso()[:10]
    rows = {r["deal_id"]: dict(r) for r in con.execute("SELECT * FROM deals WHERE status='active' AND scope='venue'")}
    served = set()
    if served_only:
        ids = list(rows)
        base = tiers.load(con, ids, hold=False)
        served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
        held = set()
        from . import doubt
        held = set(doubt.doubts(con, list(served)))
        served -= held
    ev: dict[str, list[tuple[str, str]]] = {}
    for did, url, q in con.execute("SELECT deal_id, url, quote FROM evidence WHERE quote IS NOT NULL AND quote<>''"):
        if did in rows:
            ev.setdefault(did, []).append((url, q))
    out: dict[str, list] = {c: [] for c in causes}
    pages: dict = {}
    tb = today_box_ids(con) if "today_box" in causes else {}
    # a row with two or more per-day windows, each naming its days (or daily): its days are their union, named one by
    # one ("Mon-Fri 4-6pm, Sat-Sun 12-4pm" is a stated week, not "every day / not stated")
    wins: dict[str, list] = {}
    for did, days, basis in con.execute("SELECT deal_id, days, days_basis FROM time_window"):
        if did in rows:
            wins.setdefault(did, []).append((days, basis))
    windays: dict[str, list[int]] = {}
    for did, ws in wins.items():
        if len(ws) > 1 and all(b in ("stated", "daily") for _d, b in ws):
            u: set[int] = set()
            for dd, b in ws:
                u |= set(range(7)) if b == "daily" else set(_jl(dd) or [])
            windays[did] = sorted(u)

    def add(cause, did, why):
        r = rows[did]
        out[cause].append({"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "why": why,
                           "served": did in served, "found_by": r.get("found_by")})
    for did, r in rows.items():
        if served_only and did not in served:
            continue
        if did in tb:
            add("today_box", did, tb[did])
            continue
        parser = str(r.get("found_by") or "").startswith("rolling:")
        qs = ev.get(did) or []
        if "start_date" in causes and r.get("valid_from") and str(r["valid_from"])[:10] > today:
            cb = closure_back(con, r["venue_id"], today)
            if cb and cb[0] == str(r["valid_from"])[:10]:
                pass    # the day after a closure: repaired when not begun (`repair-row-terms`), else the venue's notice
            elif not parser:
                texts = [q for _u, q in qs]
                # (review of #93) every cited page, not only the first with stored text: ERIS's "thursday, december
                # 3, 2026" event page was skipped for its menu page, and the event's start date was flagged unnamed
                stored = [p for p in dict.fromkeys(_stored_page(con, u, pages) for u, _q in qs) if p]
                w = start_unquoted(r, texts, stored[0] if stored else None, today)
                if w and any(start_unquoted(r, texts, p, today) is None for p in stored[1:]):
                    w = None
                if w:
                    add("start_date", did, w)
                    continue
        if parser:
            continue                                # (days / hours: the list's own structure; channel: in store)
        days_rules = tuple(c for c in causes if c in DAYS_RULES)
        allq = [q for _u, q in qs]
        for u, q in qs:
            page = _stored_page(con, u, pages)
            if not page:
                continue
            if days_rules:
                got = days_check(dict(r, _window_days=windays[did]) if did in windays else r, q, page, today, allq,
                                 days_rules)
                if got:
                    add(got[0], did, f"{got[1]} [{u}]")
                    break
            if "channel" in causes:
                # (2026-11-30, two-reader read) only a code the page contradicts is held; a channel / code the row's
                # own words state is repaired by `repair-row-terms`
                w = code_mismatch(r, [q], page) or repair_of(r, [q], [page])["hold"]
                if w:
                    add("channel", did, f"{w} [{u}]")
                    break
    return out


def repair_scan(con, today: str | None = None, served_only: bool = True) -> dict:
    """`jobs repair-row-terms`: the store-only repairs (no fetch, no model); each {deal_id, title, why, served, set:
    {field: [old, new]}}:
      code / channel   the row's own title or summary name its code or say online / app (text_channel_code; an
                       online-ordering menu page's prices: online), among the active venue rows (all but the rolling
                       parser's). `channel_held`: rows whose text names a code the stored page no longer shows while it
                       shows another (held, not repaired). `channel_residue`: rows the page check flags (channel / code
                       beside the quote) whose own words give no hint (left alone, listed)
      start_date       valid_from = the day after a stored closure that has not begun (discover.apply_closure before
                       2026-11-30): set back to the start date the row was last written with (deal_change), else none
    Reads only."""
    from . import store, tiers
    today = today or store.now_iso()[:10]
    rows = {r["deal_id"]: dict(r) for r in con.execute("SELECT * FROM deals WHERE status='active' AND scope='venue'")}
    served = set()
    base = tiers.load(con, list(rows), hold=False)
    served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
    ev: dict[str, list[tuple[str, str]]] = {}
    for did, url, q in con.execute("SELECT deal_id, url, quote FROM evidence WHERE quote IS NOT NULL AND quote<>''"):
        if did in rows:
            ev.setdefault(did, []).append((url, q))
    pages: dict = {}
    out: dict[str, list] = {"code": [], "channel": [], "start_date": [], "channel_held": [], "channel_residue": []}
    for did, r in rows.items():
        if served_only and did not in served:
            continue
        qs = ev.get(did) or []
        item = {"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "served": did in served,
                "found_by": r.get("found_by")}
        parser = str(r.get("found_by") or "").startswith("rolling:")
        vf = str(r.get("valid_from") or "")[:10]
        if vf and vf > today:
            cb = closure_back(con, r["venue_id"], today)
            if cb and cb[0] == vf and not cb[1]:
                prev = None
                for (nt,) in con.execute("SELECT new_terms FROM deal_change WHERE old_deal_id=? AND new_terms IS NOT "
                                         "NULL ORDER BY at DESC", (did,)):
                    try:
                        v = (json.loads(nt) or {}).get("valid_from")
                    except ValueError:
                        continue
                    if v != r.get("valid_from"):
                        prev = v if (v is None or str(v)[:10] < cb[0]) else None
                        break
                out["start_date"].append(dict(item, set={"valid_from": [r.get("valid_from"), prev]},
                                              why=f"valid_from {vf}: the day after a closure not yet begun"))
        if parser:
            continue                    # (the parser's rows are in store from its list, their words its entry's)
        quotes = [q for _u, q in qs]
        plist = [p for p in dict.fromkeys(_stored_page(con, u, pages) for u, _q in qs) if p]
        rp = repair_of(r, quotes, plist)
        if rp["hold"]:
            out["channel_held"].append(dict(item, why=rp["hold"]))
            continue
        for k, v in rp["set"].items():
            out["code" if k == "code" else "channel"].append(dict(item, set={k: [r.get(k), v]}, why=rp["why"]))
        if not rp["set"]:
            flagged = None
            for u, q in qs:
                p = _stored_page(con, u, pages)
                flagged = channel_conflict(r, [q], p) if p else None
                if flagged:
                    break
            if flagged:
                out["channel_residue"].append(dict(item, why=flagged))
    return out


REPAIR_SOURCE = "repair-row-terms"
REPAIR_KINDS = ("code", "channel", "start_date")


def repair_job(con, apply: bool = False, kinds: tuple = REPAIR_KINDS, served_only: bool = True,
               today: str | None = None, undo: bool = False) -> dict:
    """`jobs repair-row-terms`: repair_scan, and with apply each change is written (the row's channel / code /
    valid_from only) and logged as deal_change `repaired` (source REPAIR_SOURCE, terms before and after); rows with an
    owner decision on file are listed but never touched; `channel_held` rows get the hold (cause `channel`).
    undo: put back the fields of every row whose latest deal_change is this job's repair and whose fields still hold
    the repaired values (logged `repaired`, reason 'undo ...'). Store only. {counts, applied, rows}."""
    from . import rolling, store, writer
    now = store.now_iso()
    if undo:
        # (second review of #93) a row repaired twice in one run (its code, then its channel) has two `repaired` rows;
        # undo walks back the whole latest run of this job's repairs of the row (not only the newest, which left 14
        # filled codes behind on the store copy) and puts back each field's value from before its first repair
        done = []
        ids = [r[0] for r in con.execute("SELECT DISTINCT old_deal_id FROM deal_change WHERE status='repaired' AND "
                                         "source=?", (REPAIR_SOURCE,))]
        for did in ids:
            run = []
            for at, st, src, reason, old, new in con.execute(
                    "SELECT at, status, source, reason, old_terms, new_terms FROM deal_change WHERE old_deal_id=? "
                    "ORDER BY at DESC", (did,)):
                if st != "repaired" or src != REPAIR_SOURCE or str(reason or "").startswith("undo"):
                    break
                run.append((at, json.loads(old or "{}"), json.loads(new or "{}")))
            if not run:
                continue                        # its latest change is not this job's repair (or already undone)
            newest = run[0][2]
            back: dict = {}
            for _at, o, n in run:               # newest first: the oldest repair's "before" wins
                for k in ("channel", "code", "valid_from"):
                    if o.get(k) != n.get(k):
                        back[k] = o.get(k)
            cur = writer.terms_of(con, did) or {}
            if not back or any(cur.get(k) != newest.get(k) for k in back):
                continue                        # changed since (by a read or by hand): left alone
            done.append({"deal_id": did, "fields": {k: [cur.get(k), v] for k, v in back.items()}})
            if apply:
                con.execute(f"UPDATE deals SET {', '.join(k + '=?' for k in back)} WHERE deal_id=?",
                            list(back.values()) + [did])
                writer.log_change(con, did, "repaired", REPAIR_SOURCE, cur, writer.terms_of(con, did), None,
                                  reason=f"undo of the repair of {run[-1][0][:19]}" + (
                                      f" (and {len(run) - 1} later)" if len(run) > 1 else ""))
        # (review of #93, 2026-12-04) the holds this job set (`channel_held`, meta marked by REPAIR_SOURCE) are lifted
        from . import holds as _holds
        lifted = []
        for d, v in _holds.every(con, HOLD_KEY).items():
            try:
                if (json.loads(v) or {}).get("by") == REPAIR_SOURCE:
                    lifted.append(d)
            except ValueError:
                continue
        if apply:
            for d in lifted:
                _holds.drop(con, HOLD_KEY, d)
            con.commit()
        return {"undo": True, "dry_run": not apply, "undone": len(done), "holds_lifted": len(lifted),
                "sample": done[:20], "holds_lifted_ids": lifted[:20]}
    sc = repair_scan(con, today=today, served_only=served_only)
    ids = [r["deal_id"] for rs in sc.values() for r in rs]
    owner = rolling.overridden(con, ids) if ids else set()
    applied: dict[str, int] = {}
    for kind, rs in sc.items():
        for r in rs:
            r["owner_decision"] = r["deal_id"] in owner
            if not apply or r["owner_decision"]:
                continue
            if kind == "channel_held":
                if not ({"code", "channel"} & set(kinds)):
                    continue                # (review of #93, 2026-12-04) `--kind start_date` holds nothing
                from . import holds as _holds
                if _holds.get(con, HOLD_KEY, r["deal_id"]) is not None:
                    continue                # already held (another job's mark is never replaced, so --undo is exact)
                if mark(con, r["deal_id"], "channel", r["why"], now, by=REPAIR_SOURCE):
                    applied[kind] = applied.get(kind, 0) + 1
                continue
            if kind not in kinds:
                continue
            before = writer.terms_of(con, r["deal_id"])
            (field, (old, new)), = r["set"].items()
            if (before or {}).get(field) != old:
                continue                    # (changed since the scan: left alone)
            con.execute(f"UPDATE deals SET {field}=? WHERE deal_id=?", (new, r["deal_id"]))
            writer.log_change(con, r["deal_id"], "repaired", REPAIR_SOURCE, before,
                              writer.terms_of(con, r["deal_id"]), None, reason=f"{kind}: {r['why']}")
            applied[kind] = applied.get(kind, 0) + 1
    if apply:
        con.commit()
    return {"dry_run": not apply, "served_only": served_only, "today": today or now[:10],
            "counts": {k: len(v) for k, v in sc.items()},
            "counts_served": {k: sum(1 for r in v if r["served"]) for k, v in sc.items()},
            "owner_decision": sum(1 for rs in sc.values() for r in rs if r["owner_decision"]),
            "applied": applied, "rows": sc}
