"""Write-point causes of wrong stored windows found by the blind read of 2026-11-30 (judging/stated-window-2026-11-30;
docs/DECISIONS.md "Review of the stated-window blind read"), each as a pure rule and a store-only job over existing
rows (dry-run / apply with a log / undo). The write point at ingest (ATLAS_QUOTE_TIMES, never on) was removed
2026-12-08 (tag parked/quote-times-write-point); the job derives with quote_times.job_rules():

  dates      a one-date event or a dated calendar entry stored as a recurring weekday (Christmas dinner pick-up "Fri
             Dec 25" stored as every Friday; "Cyber Monday (Nov 30)"; "December 1-23" lost): the date or the date
             range the row's own title, summary or quote lines state is stored as valid_from / valid_to, when exactly
             one date or one range is stated and its weekday is among the row's days
  all-night  "all night" read as all day (rank.says_all_day): the row's stored windows are derived again with the
             fixed reading (hours_basis 'unstated', never 'all_day')
  windows    a window the row's own title states that neither the row nor a same-title sibling row holds
             (windows._more_windows): its windows are derived again
  day-range  a row stored as exactly two non-adjacent days ("mon~fri", "mon · fri" read as Monday and Friday) whose
             own quote states the range: widened to it; also from a tilde range on its cited page (tilde_range)
  window-days  a page read's windows that state less than their row (windows.settle, what every new page read gets):
             filled where a page quote gives them and nothing else could own them, cleared where the page says otherwise: the rows whose days change
  window-hours the same for the rows whose hours alone change
  all-day    a row with no hours whose own words call its days "all day" and whose stored window took the other days'
             hours from them ("Tue-Fri 4-6pm, all day Monday"): its windows are derived again
  wrong-branch-report   served rows whose cited page is on another host than the venue's own website, or on another
             branch's path of the same site: listed only (a separate piece of work)

    jobs window-fixes --fix dates|all-night|windows|day-range|window-days|window-hours|all-day (--dry-run | --apply --log F | --undo --log F) [--report F]
    jobs wrong-branch-report --report F

No fetch, no model. Owner-decided rows and rolling-parser rows are skipped; deal_tier is never touched."""
from __future__ import annotations

import json
import os
import re
from contextlib import nullcontext
from datetime import date, datetime, timezone
from urllib.parse import urlparse

FIXES = ("dates", "all-night", "windows", "day-range", "window-days", "window-hours", "all-day")
SOURCE = "window-fixes"
STATUS = "backfilled"

_MON = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                        "dec"))}
_MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|" \
         r"nov(?:ember)?|dec(?:ember)?)\.?"
_WD = r"(?:mon|tues?|wed(?:nes)?|thur?s?|fri|sat(?:ur)?|sun)(?:day)?"
_ORD = r"(?:st|nd|rd|th)?"
# "december 1-23", "dec 1 - dec 23", "nov 28 to dec 2"
_RANGE = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}}){_ORD}\s*(?:-|–|—|to|through|thru)\s*(?:{_MONTH}\s+)?(\d{{1,2}}){_ORD}\b",
                    re.I)
# "friday, december 25", "dec 24", "december 3rd"; "monday 11/30", "(nov 30)"
_DATE = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}}){_ORD}(?!\s*(?:-|–|—|to|through|thru)\s*\d)(?![\d:])(?:,?\s+(20\d\d))?", re.I)
# a date that bounds an offer ("valid through Sep 1", "expires Jan 1", "order by Dec 21") or dates the page itself
# ("posted Oct 13, 2013"): not the offer's one date
_BOUND_BEFORE = re.compile(r"(?:until|through|thru|till|til|expires?|exp\.?|valid|ends?|ending|by|before|starting|"
                           r"starts|from|since|after|posted|updated|published|copyright|©|deadline|preorder|order)"
                           r"\W{1,3}(?:\w+\W{1,3})?$", re.I)
_DATE_DM = re.compile(rf"\b(\d{{1,2}}){_ORD}\s+(?:of\s+)?{_MONTH}\b", re.I)
_SLASH = re.compile(rf"\b{_WD},?\s+(\d{{1,2}})/(\d{{1,2}})(?:/(\d{{2,4}}))?\b", re.I)


_RECUR = re.compile(r"\bevery\s+(?:mon|tue|wed|thu|fri|sat|sun|day|week|night|other)|\b(?:mon|tues|wednes|thurs|fri|"
                    r"satur|sun)days\b|\bweekly\b|\beach week\b|\bnightly\b|\bdaily\b|\bweekdays?\b|\bweekends\b|"
                    r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*(?:-|–|—|to|through|thru)\s*(?:mon|tue|wed|thu|fri|sat|"
                    r"sun)[a-z]*\b|\bon\s+(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|\ball week\b", re.I)


def _year_for(m: int, d: int, today: date, year: int | None = None) -> date | None:
    """The date of month m day d nearest the read: within 45 days before it or 120 after (a stated year must be that
    date's year)."""
    for y in (today.year, today.year + 1, today.year - 1):
        try:
            x = date(y, m, d)
        except ValueError:
            return None
        if -45 <= (x - today).days <= 120:
            return x if year in (None, x.year) else None
    return None


def dates_in(text: str, today: date) -> tuple[set, list]:
    """(single dates, ranges [(from, to)]) a text states. Pure."""
    t = str(text or "")
    singles, ranges = set(), []
    spans = []
    for m in _RANGE.finditer(t):
        m1 = _MON[m.group(1)[:3].lower()]
        m2 = _MON[m.group(3)[:3].lower()] if m.group(3) else m1
        a, b = _year_for(m1, int(m.group(2)), today), _year_for(m2, int(m.group(4)), today)
        if a and b and a <= b and (b - a).days <= 62:
            ranges.append((a, b))
            spans.append(m.span())
    free = lambda m: not any(lo <= m.start() < hi for lo, hi in spans)  # noqa: E731
    for m in _DATE.finditer(t):
        if free(m) and not _BOUND_BEFORE.search(t[max(0, m.start() - 30):m.start()]):
            x = _year_for(_MON[m.group(1)[:3].lower()], int(m.group(2)), today,
                          int(m.group(3)) if m.group(3) else None)
            if x:
                singles.add(x)
    for m in _DATE_DM.finditer(t):
        if free(m) and not _BOUND_BEFORE.search(t[max(0, m.start() - 30):m.start()]):
            x = _year_for(_MON[m.group(2)[:3].lower()], int(m.group(1)), today)
            if x:
                singles.add(x)
    for m in _SLASH.finditer(t):
        mo, dd = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= dd <= 31:
            x = _year_for(mo, dd, today)
            if x:
                singles.add(x)
    return singles, ranges


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def dates_of(row: dict, lines, today: date) -> tuple[dict, str | None]:
    """The date or date range to store on a row with no validity dates: ({"valid_from", "valid_to"}, None) or ({},
    reason). Read from the row's title, summary and quote lines together: exactly one single date, or exactly one
    range (several dates: a calendar the row is one entry of, refused), and a single date's weekday among the row's
    stored days (when it stores days). Pure."""
    if row.get("valid_from") or row.get("valid_to"):
        return {}, "dates_stored"
    texts = [str(row.get("title") or ""), str(row.get("summary") or "")] + [str(x or "") for x in lines or []]
    singles, ranges = set(), set()
    for t in texts:
        s, r = dates_in(t, today)
        singles |= s
        ranges |= set(r)
    if not singles and not ranges:
        return {}, "no_date"
    if ranges:
        if len(ranges) > 1:
            return {}, "several_ranges"
        a, b = next(iter(ranges))
        if any(not (a <= x <= b) for x in singles):
            return {}, "dates_outside_range"
        if (b - a).days < 7:
            return {}, "calendar_week"      # "Nov 9-15": the week a dated calendar showed, not the offer's dates
        return {"valid_from": a.isoformat(), "valid_to": b.isoformat()}, None
    if len(singles) > 1:
        return {}, "several_dates"
    if any(_RECUR.search(t) for t in texts):
        # "wing wednesdays starting on wednesday november 18th ... every wednesday": a weekly offer that a dated
        # calendar shows on one date; storing that date would end it (C33's rule for page-set expiries)
        return {}, "recurring"
    x = next(iter(singles))
    days = _jl(row.get("days")) or []
    if days and x.weekday() not in days:
        return {}, "weekday_mismatch"
    return {"valid_from": x.isoformat(), "valid_to": x.isoformat()}, None


def calendar_date(text: str | None, quotes, row: dict, today: date) -> tuple[dict, str | None]:
    """A dated calendar page (two or more "<weekday> <month> <day>th" headings, the vendor format rolling.HEAD reads):
    the date of the ONE heading whose block holds the row's quote (Las Vegas Brewing's "thursday december 3rd ...
    thirsty thursday" stored as every Thursday, P021). A quote under several headings (a weekly offer the calendar
    repeats), recurrence words, or a heading on another weekday than the row stores: no date. Pure."""
    from . import rolling, verify
    t = verify._fold(text or "")
    heads = list(rolling.HEAD.finditer(t))
    if len(heads) < 2:
        return {}, "no_calendar"
    qs = [verify._tight(q)[:60] for q in quotes or [] if len(verify._tight(q)) >= 12]
    if not qs:
        return {}, "no_quote"
    if any(_RECUR.search(x) for x in [str(row.get("title") or ""), str(row.get("summary") or "")] + list(quotes or [])):
        return {}, "recurring"
    hit = set()
    for i, m in enumerate(heads):
        block = verify._tight(t[m.end(): heads[i + 1].start() if i + 1 < len(heads) else m.end() + 3000])
        if any(q in block or q[:28] in block for q in qs):
            x = _year_for(rolling._MONTHS.index(m.group(2)) + 1, int(m.group(3)), today)
            if x:
                hit.add(x)
    if not hit:
        return {}, "quote_not_under_a_heading"
    if len(hit) > 1:
        return {}, "under_several_headings"
    x = next(iter(hit))
    days = _jl(row.get("days")) or []
    if days and x.weekday() not in days:
        return {}, "weekday_mismatch"
    return {"valid_from": x.isoformat(), "valid_to": x.isoformat()}, None


# ---------------------------------------------------------------- jobs over existing rows (store only)

_TILDE_DAYS = re.compile(rf"\b({_WD})s?\.?\s*[~\u2053\u301c\u223c\uff5e]\s*({_WD})s?\b", re.I)


def tilde_range(con, r: dict) -> dict | None:
    """(2026-12-22) The patch for a row that stores only the two ends of a range its quote or its cited page writes with a
    tilde ("mon ~ sat" read as Monday and Saturday): its days, and "Mon & Sat" in its title and summary. Only a row of just
    those two days, or whose title names them as a pair; never where the source also writes the pair as a list. Pure of
    writes. `_pair`: (the two days, the range), for its windows."""
    from . import discover, page_store
    have = set(_jl(r["days"]) or [])
    pairs = list(re.finditer(rf"\b({_WD}s?)\s*(?:&|and)\s*({_WD}s?)\b", str(r["title"] or ""), re.I))
    if len(have) != 2 and not pairs:
        return None
    idx = lambda w: discover._DAY_NAMES[w.lower()[:3]]  # noqa: E731
    named = [{idx(m.group(1)), idx(m.group(2))} for m in pairs]
    urls = [u for (u,) in con.execute("SELECT DISTINCT url FROM evidence WHERE deal_id=?", (r["deal_id"],)) if u]
    texts = r["quotes"] + [p[0] for p in (page_store.newest(con, u) for u in urls) if p]
    for m in (m for t in texts for m in _TILDE_DAYS.finditer(t)):
        a, b = idx(m.group(1)), idx(m.group(2))
        span = {(a + i) % 7 for i in range((b - a) % 7 + 1)}
        if not {a, b} <= have or span <= have or (have != {a, b} and {a, b} not in named):
            continue
        if any(_pair_rx(a, b).search(t) for t in texts):
            return None
        return {"days": sorted(have | span), **_ranged(r, a, b), "_pair": [sorted({a, b}), sorted(span)]}
    return None


def _pair_rx(a: int, b: int):
    return re.compile(rf"\b({_WORDS[a]})\s*(?:&|and|,|/|\+)\s*({_WORDS[b]})\b", re.I)


def _ranged(r: dict, a: int, b: int) -> dict:
    """The title and summary with "Mon & Sat" written "Mon-Sat", where that changes them."""
    new = {k: _pair_rx(a, b).sub(r"\1-\2", r[k]) for k in ("title", "summary") if r[k]}
    return {k: v for k, v in new.items() if v != r[k]}


_WORDS = [r"mon(?:days?)?", r"tue(?:s|sdays?)?", r"wed(?:nesdays?)?", r"thu(?:rs?|rsdays?)?", r"fri(?:days?)?",
          r"sat(?:urdays?)?", r"sun(?:days?)?"]


def _rows(con, where: str = "") -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT deal_id, venue_id, title, summary, items, days, start_time, end_time, valid_from, valid_to, found_by, "
        f"last_checked, status FROM deals WHERE scope='venue' AND status='active' {where}")]
    ids = {r["deal_id"] for r in rows}
    q, basis, owner = {}, {}, set()
    for did, quote in con.execute("SELECT deal_id, quote FROM evidence ORDER BY deal_id, url"):
        if did in ids and quote:
            q.setdefault(did, []).append(quote)
    for did, v in con.execute("SELECT deal_id, value FROM tags WHERE dim='basis'"):
        if did in ids:
            basis.setdefault(did, set()).add(v)
    for (did,) in con.execute("SELECT DISTINCT deal_id FROM deal_override"):
        owner.add(did)
    for r in rows:
        r["quotes"], r["basis"], r["owner_decided"] = q.get(r["deal_id"], []), basis.get(r["deal_id"], set()), \
            r["deal_id"] in owner
    return rows


def _skip(r: dict) -> str | None:
    if r["owner_decided"]:
        return "owner_decided"
    if str(r["found_by"] or "").startswith("rolling:"):
        return "parser_row"
    return None


def _windows_now(con, did: str) -> list[tuple]:
    return [tuple(w) for w in con.execute("SELECT days, days_basis, start_time, end_time, hours_basis FROM time_window "
                                          "WHERE deal_id=? ORDER BY ord", (did,))]


def _took_hours(now: list[tuple], new: list[tuple]) -> bool:
    return bool(now and new and now[0][2] and new[0][4] == "all_day")


def _derived(con, did: str) -> list[tuple]:
    """The windows windows.write_windows would store for the row now (with the switch's rules on), not written."""
    from . import windows as W
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    d = W._with_tags(con, [dict(r)])[0]
    if W.page_set_kept(con, d):
        return _windows_now(con, did)
    col_v = d.get("venue_id")
    sibs = [dict(x) for x in con.execute("SELECT days, start_time, end_time FROM deals WHERE scope='venue' AND "
                                         "venue_id=? AND title=? AND deal_id!=? AND status='active'",
                                         (col_v, d.get("title"), did))]
    ws = W.derive(d, [(x["days"], x["start_time"], x["end_time"]) for x in sibs])
    return [(json.dumps(w["days"]) if w["days"] is not None else None, w["days_basis"], w["start_time"], w["end_time"],
             w["hours_basis"]) for w in ws]


def plan(con, fix: str, today: date | None = None) -> list[dict]:
    """Every candidate's decision for one fix: {deal_id, action: fill | skip | refuse, reason, patch | windows}. Reads
    only. The switch's rules are on for the reading (windows / all-night derive with them)."""
    if fix not in FIXES:
        raise SystemExit(f"--fix is one of {', '.join(FIXES)}")
    today = today or datetime.now(timezone.utc).date()
    out = []
    from . import quote_times
    with nullcontext() if fix == "all-day" else quote_times.job_rules():    # all-day: as the write derives
        if fix == "dates":
            from . import eval_gate as G
            st = G.Store(con, datetime.now(timezone.utc).isoformat(timespec="seconds"))
            cite = {}
            for did, u in con.execute("SELECT deal_id, url FROM deal_refresh"):
                cite.setdefault(did, u)
            for did, u in con.execute("SELECT deal_id, url FROM evidence ORDER BY deal_id, url"):
                cite.setdefault(did, u)
            for r in _rows(con, "AND valid_from IS NULL AND valid_to IS NULL"):
                base = {"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"], "quotes": r["quotes"],
                        "before": {"days": r["days"], "valid_from": None, "valid_to": None}}
                sk = _skip(r)
                if sk:
                    out.append({**base, "action": "skip", "reason": sk})
                    continue
                try:
                    t0 = date.fromisoformat(str(r["last_checked"] or "")[:10])
                except ValueError:
                    t0 = today
                patch, why = dates_of(r, r["quotes"], t0)
                if why == "no_date" and r["days"] and r["days"] not in ("[]", "null"):
                    # a dated calendar page: the one heading whose block holds the quote (stored text of the cited page)
                    cited = cite.get(r["deal_id"])
                    pg = st.page_text(cited) if cited else None
                    if pg:
                        patch, why = calendar_date(pg["text"], r["quotes"], r, t0)
                        if why in ("no_calendar", "no_quote", "quote_not_under_a_heading"):
                            why = "no_date"
                if why == "no_date":
                    continue
                out.append({**base, "action": "refuse", "reason": why} if why else
                           {**base, "action": "fill", "reason": None, "patch": patch,
                            "past": patch["valid_to"] < today.isoformat()})
        elif fix == "day-range":
            # (set B: P022 "mon~fri", P058 "mon · fri") rows stored as exactly two non-adjacent days whose own quote
            # states a range between them that the range reading (discover.range_marks) reads and main's did not
            from . import discover
            for r in _rows(con, "AND days IS NOT NULL"):
                ds = sorted(set(_jl(r["days"]) or []))
                patch = tilde_range(con, r)
                if patch:
                    sk = _skip(r)
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"], "quotes": r["quotes"],
                                "action": "skip" if sk else "fill", "reason": sk, "pair": patch.pop("_pair"),
                                "patch": patch, "before": {"days": ds}})
                    continue
                if len(ds) != 2 or (ds[1] - ds[0]) % 7 in (1, 6):
                    continue
                old_read = [discover.days_from_text(q) for q in r["quotes"]]
                new_read = [discover.days_from_text(discover.range_marks(q)) for q in r["quotes"]]
                want = None
                for a, b in zip(old_read, new_read):
                    if b and a != b and set(ds) <= set(b) and len(b) > 2:
                        span = [(ds[0] + i) % 7 for i in range(((ds[1] - ds[0]) % 7) + 1)]
                        alt = [(ds[1] + i) % 7 for i in range(((ds[0] - ds[1]) % 7) + 1)]
                        if sorted(b) in (sorted(span), sorted(alt)):
                            want = sorted(b)
                            break
                if not want:
                    continue
                full = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
                pair = rf"\b(?:{full[ds[0]]}s?|{full[ds[0]][:3]})\b\.?\s*(?:&|and|,|/|\+)\s*" \
                       rf"\b(?:{full[ds[1]]}s?|{full[ds[1]][:3]})\b"
                if any(re.search(pair, q, re.I) for q in r["quotes"]):     # (the title was written from the misread)
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "action": "refuse",
                                "reason": "named_as_two_days", "quotes": r["quotes"]})
                    continue
                sk = _skip(r)
                nw = len(_windows_now(con, r["deal_id"]))
                if sk or nw > 1:
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "action": "skip",
                                "reason": sk or "several_windows_stored", "quotes": r["quotes"]})
                    continue
                out.append({"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"],
                            "quotes": r["quotes"], "action": "fill", "reason": None,
                            "patch": {"days": want, **(_ranged(r, *ds) if want == sorted(span) else {})},
                            "pair": [ds, want], "before": {"days": ds}})
        elif fix in ("window-days", "window-hours"):
            from . import windows as W
            page_set = f"(SELECT deal_id FROM time_window WHERE source_text LIKE '{W.PAGE_SET_MARK}%')"
            venues = {v["venue_id"]: dict(v) for v in con.execute("SELECT venue_id, opening_hours FROM venues")}
            one = {x[0] for x in con.execute(f"SELECT deal_id FROM time_window WHERE deal_id NOT IN {page_set} GROUP BY 1 HAVING count(*)=1")}
            for r in _rows(con, "AND days IS NOT NULL") if fix == "window-days" else ():
                stored = set(json.loads(r["days"] or "[]"))
                # stored on the very days its quote leaves out
                said = next(filter(None, (W.left_out(t, stored) for t in r["quotes"])), None)
                rule = "left_out" if said else None
                if not rule and r["deal_id"] in one:
                    said = W.summary_days(con, r, venues.get(r["venue_id"]))      # fewer days than its summary and page both say
                    rule = "summary" if said else "no_days" if W.no_days(con, r) else None
                if rule:
                    sk = _skip(r)
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "action": "skip" if sk else "fill" if said else "clear",
                                "reason": sk, "before": {"days": r["days"]}, "patch": {"days": said}, "rule": rule})
            for r in _rows(con, f"AND deal_id IN {page_set}"):
                d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (r["deal_id"],)).fetchone())])[0]
                wins = W.load(con, [r["deal_id"]])[r["deal_id"]]
                patch, new = W.settle(con, d, wins) if W.page_set_kept(con, d) else ({}, wins)
                moves = "days" in patch or [w["days"] for w in new] != [w["days"] for w in wins] or \
                    [w["days_basis"] for w in new] != [w["days_basis"] for w in wins]
                if (patch or new != wins) and moves == (fix == "window-days"):
                    sk = _skip(r)
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "action": "skip" if sk else
                                "clear" if None in patch.values() else "fill", "reason": sk, "before": {k: d[k] for k in patch}, "patch": patch})
        else:
            if fix == "all-night":
                where = ("AND (lower(title) LIKE '%all night%' OR lower(summary) LIKE '%all night%' OR lower(title) "
                         "LIKE '%all-night%' OR lower(summary) LIKE '%all-night%')")
            else:
                where = "AND start_time IS NULL AND end_time IS NULL" if fix == "all-day" else ""
            for r in _rows(con, where):
                sk = _skip(r)
                now = _windows_now(con, r["deal_id"])
                if sk:
                    if fix == "all-night" or fix == "all-day" and _took_hours(now, _derived(con, r["deal_id"])):
                        out.append({"deal_id": r["deal_id"], "title": r["title"], "action": "skip", "reason": sk})
                    continue
                new = _derived(con, r["deal_id"])
                if new == now:
                    continue
                if fix == "all-day" and not _took_hours(now, new):
                    continue
                if fix == "all-night":
                    gone = [w for w in now if w[4] == "all_day"]
                    if not gone or len(new) < len(now) - len(gone):
                        continue
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"],
                                "action": "fill", "reason": None, "windows_before": now, "windows_after": new})
                else:
                    if fix != "all-day" and len(new) <= len(now):
                        continue            # only windows gained
                    out.append({"deal_id": r["deal_id"], "title": r["title"], "found_by": r["found_by"],
                                "action": "fill", "reason": None, "windows_before": now, "windows_after": new})
    return out


def _state(con, did: str) -> dict:
    r = con.execute("SELECT days, start_time, end_time, valid_from, valid_to, title, summary FROM deals WHERE deal_id=?",
                    (did,)).fetchone()
    wins = [dict(w) for w in con.execute("SELECT * FROM time_window WHERE deal_id=? ORDER BY ord", (did,))]
    return {k: r[k] for k in r.keys()} | {
        "windows": wins, "marks": sorted(v for (v,) in con.execute(
            "SELECT value FROM tags WHERE deal_id=? AND dim='basis' AND value IN ('days_unstated','hours_unstated')", (did,)))}


def run(con, fix: str, mode: str, log: str | None = None, today: date | None = None, leave_out=()) -> dict:
    """dry-run | apply (log required) | undo (from the log; a row changed since by another writer is left alone)."""
    from collections import Counter
    from . import store, writer
    if mode == "undo":
        if not log or not os.path.exists(log):
            raise SystemExit(f"refused: --undo needs the --log of the --apply run ({log!r} not found)")
        done = Counter()
        for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
            if e.get("kind") != "apply" or e.get("fix") != fix:
                continue
            did, a, b = e["deal_id"], e["after"], e["before"]
            now = _state(con, did)
            if {k: now[k] for k in a if k != "windows"} != {k: a[k] for k in a if k != "windows"} or \
                    [{k: w[k] for k in ("days", "start_time", "end_time", "hours_basis")} for w in now["windows"]] != \
                    [{k: w[k] for k in ("days", "start_time", "end_time", "hours_basis")} for w in a["windows"]]:
                done["changed_since"] += 1
                continue
            from . import windows as W
            W.set_row(con, did, {k: b[k] for k in b if k not in ("windows", "marks")}, b["windows"],
                      {m: m in b["marks"] for m in W.UNSTATED} if "marks" in b else
                      {"days_unstated": False} if e.get("marked") else None)      # (a log of before 12-23)
            writer.log_change(con, did, STATUS, f"{SOURCE} --undo", None, None, reason=f"undo of {fix}")
            done["undone"] += 1
        con.commit()
        with open(log, "a") as f:
            f.write(json.dumps({"kind": "undo", "fix": fix, "at": store.now_iso(), **done}) + "\n")
        return {"fix": fix, "mode": "undo", **done}
    decisions = [d for d in plan(con, fix, today) if d["deal_id"] not in leave_out]
    cnt = Counter((d["action"], d["reason"]) for d in decisions)
    fills = [d for d in decisions if d["action"] == "fill"]
    out = {"fix": fix, "mode": mode, "fill": len(fills),
           "refused": {r: n for (a, r), n in sorted(cnt.items(), key=str) if a == "refuse"},
           "skipped": {r: n for (a, r), n in sorted(cnt.items(), key=str) if a == "skip"}}
    if fix == "dates":
        out["fill_single_date"] = sum(1 for d in fills if d["patch"]["valid_from"] == d["patch"]["valid_to"])
        out["fill_range"] = len(fills) - out["fill_single_date"]
        out["fill_already_past"] = sum(1 for d in fills if d.get("past"))
    elif fix == "day-range":
        out["rows_widened"] = len(fills)
    elif fix in ("window-days", "window-hours"):
        out["cleared"] = cnt[("clear", None)]
    else:
        out["windows_gained"] = sum(len(d["windows_after"]) - len(d["windows_before"]) for d in fills)
        out["all_day_windows_changed"] = sum(sum(1 for w in d["windows_before"] if w[4] == "all_day") for d in fills)
    out["sample"] = fills[:20]
    out["decisions"] = decisions
    if mode != "apply":
        return out
    if not log:
        raise SystemExit("refused: --apply needs --log (the undo reads it)")
    from . import quote_times
    with nullcontext() if fix == "all-day" else quote_times.job_rules():    # all-day: as the write derives
        from . import windows as W
        with open(log, "a") as f:
            for d in [d for d in decisions if d["action"] in ("fill", "clear")]:
                did = d["deal_id"]
                before = _state(con, did)
                if fix in ("window-days", "window-hours") and not d.get("rule"):
                    row = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
                    W.put(con, row, W.load(con, [did])[did])
                else:
                    W.set_row(con, did, d.get("patch") or {}, None, {"days_unstated": True} if d.get("rule") == "no_days" else None)
                    if d.get("pair"):           # each stored window of the two days takes the range; the others stay
                        row = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
                        W._store(con, did, [{**w, **(W.window(d["pair"][1], w["start_time"], w["end_time"], w["hours_basis"] == "all_day")
                                                     if _jl(w["days"]) == d["pair"][0] else {}), "sig": W.row_sig(row)} for w in before["windows"]])
                after = _state(con, did)
                writer.log_change(con, did, STATUS, SOURCE, None, None, reason=f"{fix}: " +
                                  (f"dates {d['patch']['valid_from']}..{d['patch']['valid_to']} from its own words"
                                   if fix == "dates" else f"windows {len(before['windows'])} -> {len(after['windows'])}"))
                f.write(json.dumps({"kind": "apply", "fix": fix, "at": store.now_iso(), "deal_id": did,
                                    "before": before, "after": after}, default=str) + "\n")
        con.commit()
    out["log"] = log
    return out


# ---------------------------------------------------------------- wrong-branch report (listed only)

def _host(u: str | None) -> str:
    h = (urlparse(u or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _path(u: str | None) -> str:
    return (urlparse(u or "").path or "/").rstrip("/").lower() or "/"


_BRANCH_PATH = re.compile(r"/(?:locations?|branch(?:es)?|stores?|restaurants?|venues?)/([^/]+)", re.I)


def wrong_branch_report(con, asof: str | None = None) -> dict:
    """Served rows whose cited page is not the venue's own site: another host than venues.website, or the same site
    under another branch's path (/locations/<a> against the venue's /locations/<b>). Reads only."""
    from collections import Counter
    from . import eval_gate as G
    asof = asof or datetime.now(timezone.utc).isoformat(timespec="seconds")
    states = G.row_states(con, asof)
    served = [d for d, x in states.items() if G.served(x) and not x.get("hold")]
    st = G.Store(con, asof)
    web = {r[0]: r[1] for r in con.execute("SELECT venue_id, website FROM venues")}
    name = {r[0]: r[1] for r in con.execute("SELECT venue_id, name FROM venues")}
    rows, c = [], Counter()
    for did in served:
        t = st.terms(did)
        if not t or not t["cited"]:
            continue
        cu, w = t["cited"][0], web.get(t["venue_id"])
        if not w:
            c["no_website"] += 1
            continue
        why = None
        if _host(cu) != _host(w) and not _host(cu).endswith("." + _host(w)) and not _host(w).endswith("." + _host(cu)):
            why = "other_host"
        else:
            a, b = _BRANCH_PATH.search(_path(w)), _BRANCH_PATH.search(_path(cu))
            if a and b and a.group(1) != b.group(1):
                why = "other_branch_path"
            elif a and not _path(cu).startswith(_path(w)):
                # the venue's own site is one branch's page (/locations/bryant-park) and the cited page is a page of
                # the group site outside it (/happy-hour): the group page may list other branches only (Maman,
                # Del Frisco's Grille, Brado's /gruppo-menus-2/ in the blind read)
                why = "group_page_outside_branch"
        if why:
            c[why] += 1
            rows.append({"deal_id": did, "venue_id": t["venue_id"], "venue": name.get(t["venue_id"]), "website": w,
                         "cited": cu, "why": why, "tier": states[did]["tier"], "title": t["terms"]["title"]})
        else:
            c["own_site"] += 1
    return {"served": len(served), "counts": dict(c), "rows": rows}


def short_hours_report(con, max_minutes: int = 240) -> dict:
    """(set B: `Mo-Su 16:00-18:00` on P032, P053: happy-hour times saved as opening hours) Venues whose stored opening
    hours give every open day at most `max_minutes`, with their served rows counted. A data fault of its own: listed
    only (the stated wording never clips a window to opening hours). Reads only."""
    from collections import Counter
    from . import rank
    rows = []
    act = Counter(v for (v,) in con.execute("SELECT venue_id FROM deals WHERE scope='venue' AND status='active'"))
    for vid, name, spec in con.execute("SELECT venue_id, name, opening_hours FROM venues WHERE opening_hours IS NOT NULL "
                                       "AND opening_hours != ''"):
        try:
            spans = [rank._day_spans(spec, d) for d in range(7)]
        except Exception:  # noqa: BLE001 - an unreadable spec is not this report's
            continue
        if any(s is None for s in spans) or not any(spans):
            continue
        mins = [sum(min(b, 2880) - a for a, b in s) for s in spans if s]
        if mins and max(mins) <= max_minutes:
            rows.append({"venue_id": vid, "name": name, "opening_hours": spec, "max_minutes_a_day": max(mins),
                         "active_rows": act.get(vid, 0)})
    return {"max_minutes": max_minutes, "venues": len(rows), "with_active_rows": sum(1 for r in rows if r["active_rows"]),
            "active_rows": sum(r["active_rows"] for r in rows), "rows": rows}


def add_parser(sub) -> None:
    x = sub.add_parser("window-fixes", help="(2026-11-30, atlas/window_fixes.py) store-only fixes of stored windows "
                                            "found by the stated-window blind read: dates of one-date events, 'all "
                                            "night' read as all day, windows the row's own words state; logged, undo")
    x.add_argument("--fix", required=True, choices=FIXES)
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None)
    x.add_argument("--report", default=None, help="write every decision to this JSON file")
    x.add_argument("--leave-out", default="", help="deal ids to leave as they are, comma-separated")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup (C10)")
    y = sub.add_parser("wrong-branch-report", help="(2026-11-30) served rows whose cited page is not the venue's own "
                                                   "site (another host, or another branch's path); a report only")
    y.add_argument("--report", required=True)
    y.add_argument("--asof", default=None)
    z = sub.add_parser("short-hours-report", help="(2026-11-30) venues whose stored opening hours give every open day "
                                                  "four hours or less (happy-hour times saved as opening hours); a "
                                                  "report only")
    z.add_argument("--report", required=True)
    z.add_argument("--max-minutes", type=int, default=240)


def cli(a) -> int:
    from . import store
    con = store.connect()
    if a.cmd == "short-hours-report":
        r = short_hours_report(con, a.max_minutes)
        open(a.report, "w").write(json.dumps(r, indent=1, default=str))
        print(json.dumps({k: v for k, v in r.items() if k != "rows"} | {"report": a.report}, indent=1))
        return 0
    if a.cmd == "wrong-branch-report":
        r = wrong_branch_report(con, a.asof)
        open(a.report, "w").write(json.dumps(r, indent=1, default=str))
        print(json.dumps({"served": r["served"], "counts": r["counts"], "report": a.report}, indent=1))
        return 0
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode in ("apply", "undo") and not a.no_backup:
        from .jobs import backup_db
        print(json.dumps({"backup": backup_db()}))
    r = run(con, a.fix, mode, log=a.log, leave_out=set(a.leave_out.split(",")))
    if a.report:
        open(a.report, "w").write(json.dumps(r, indent=1, default=str))
    print(json.dumps({k: v for k, v in r.items() if k not in ("decisions", "sample")}, indent=1, default=str))
    return 0
