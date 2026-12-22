"""One-day specials (2026-12-21; docs/DECISIONS.md "A special listed under a date is stored for that date"). Switch
ATLAS_ONE_DAY, default ON (=0 turns it off).

Why: a page that prints "wednesday december 23rd: $12 burger" gives the offer for that date. Stored as every Wednesday,
the row check (row_check.py) rightly refuses it ("one dated entry, never says it repeats") and the deal is lost. Here
the date the page prints becomes the row's: valid_from / valid_to, its title says the date, and it is over after it.

Most such pages are one vendor's rolling list of the coming days, whose entries nearly always come back a week later
(4,515 of 4,545 in the stored reads). So a stamped row is renewed: when a later read lists the same entry under its next
date, the row moves to that date. It never claims more than the page prints, and it does not vanish after a week.

  decide   (pure) the date(s) a row's quote is listed under on its page's text, or why none can be said: the nearest
           heading above must name a weekday AND a month-day that agree (which also settles the year), on a weekday the
           row stores; never a range, a "through" / "posted" date, words that state a recurrence, a quote that also
           stands outside a dated entry, or two dates of one weekday (the page itself shows it weekly). A row on
           several weekdays takes the span of its dates only when the span says exactly the dates listed.
  at_write writer.write_local: a NEW row, or one stamped before (its dates follow the read). A stored weekly row that
           was never stamped is left alone.
  renew    `jobs row-check`, before it settles: stamped rows whose page has been read again since (store only).
  repair   `jobs one-day`: rows the row check holds on their days alone get their date and go back through that check.
           Dry run by default; --apply writes an undo log; --undo --log F puts the rows and their holds back."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date, timedelta

from ..switches import switch as _switch

SOURCE = "one-day"
LISTED = "listed_date"       # basis tag of a stamped row: its date is its page's list's, not a day chosen for the offer
#                              (rank.holiday_doubt: a list prints its Friday entry under December 25 as well)
MARK = "one_day:"            # meta key prefix: {"dates", "title", "summary", "read"} (title / summary as first written)
AHEAD_D = 60                 # a heading further ahead than this is not taken
SLOT_REACH = 1500            # a rolling list's entry lies this close under its heading
_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DAYS_ONLY = "days do not match the text"

_D = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"
_DF = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
# words that state a schedule of their own. A special's name ("taco tuesday") is not one: under a dated heading it is
# that date's entry
_RECUR = re.compile(rf"\b(?:every|each)\s+(?:single\s+)?(?:{_D}|day|week|weekday|weekend|night|other)\b|\beveryday\b|"
                    rf"\b{_DF}s\b|\b(?:weekly|nightly|weekdays|weeknights|weekends|daily(?! (?:specials?|house)\b))\b|\ball week\b|"
                    rf"\b{_D}s?\.?\s*(?:-|–|—|to|thru|through)\s*{_D}s?\b", re.I)
_BOUND = re.compile(r"\b(?:until|till|through|thru|expires?|ends?|ending|starting|starts|beginning|now|posted|updated|"
                    r"published|valid)\s+(?:on\s+)?(?:[a-z]+day,?\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                    r"[a-z]*\.?\s+\d", re.I)
_FROM = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s\d{1,2}(?:st|nd|rd|th)?(?:,?\s20\d\d)?"
                   r"\s*(?:-|–|—|to|thru|through|until)\s*$", re.I)


def on() -> bool:
    return _switch("ATLAS_ONE_DAY")


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


# ------------------------------------------------------------------------------------------------ the page (pure)
def _slot(text: str, s: int, e: int, hs: list[dict]) -> tuple[dict | None, int, int]:
    """(the dated heading the span [s, e) is listed under, where the entry starts and ends); (None, 0, 0) under none."""
    from . import dated, rolling
    above = [h for h in hs if h["end"] <= s]
    if not above:
        return None, 0, 0
    h = above[-1]
    if h["inline"] or h["until"] or h["weekday"] is None or not h["date"] or h["date"].weekday() != h["weekday"] or \
            re.search(r"\s(?:1/[234]|2/3|3/4)$", h["said"]) or _FROM.search(text[max(0, h["start"] - 40):h["start"]]):
        # ("friday 1/2 off wine" is no 2nd of January; "december 20 - sunday, january 3" is a range's end)
        return None, 0, 0
    nxt = next((x["start"] for x in hs if x["start"] >= e), len(text))
    clock = rolling.CLOCK.search(text, s, min(nxt, e + 700))
    if clock and s - h["end"] <= SLOT_REACH and rolling.HEAD.match(text, h["start"]):
        # the rolling list: each entry is closed by its clock range, so the entry opens where the last one closed
        prev = [k.end() for k in rolling.CLOCK.finditer(text, h["end"], s)]
        return h, prev[-1] if prev else h["end"], max(e, clock.end())
    if dated.entry_of(text, (s, e), hs, below_ok=False) is not h or s - h["end"] > dated.HEAD_REACH:
        return None, 0, 0
    return h, h["end"], max(e, min(nxt, e + 100))


def _spans(quote: str, text: str) -> list[tuple[int, int]]:
    """Every place the whole quote (less a leading date) stands on the text."""
    from . import dated
    words = re.findall(r"[a-z0-9$%]+", dated.core(quote))
    if len(words) < 2 or sum(map(len, words)) < 10:
        return []
    rx = r"(?<![a-z0-9$%])" + r"[^a-z0-9$%]{1,6}".join(map(re.escape, words))
    return [m.span() for m in re.finditer(rx, text)][:40]


def decide(row: dict, quotes, text: str | None, read: date) -> tuple[list[date], str | None]:
    """([the dates the row's offer is listed on], None), or ([], why not). `text` is the page's visible text, `read`
    the venue's date when it was read. Pure."""
    from . import dated, verify, window_fixes
    t = verify._fold(text or "")
    quotes = [q for q in quotes or [] if q]
    hs = dated.heads(t, read)
    if not any(h["weekday"] is not None and h["date"] for h in hs):
        return [], "no_date"
    # the row's own title and summary may say "Mondays": the reader's words, not the page's; only the page is read
    found: set[date] = set()
    placed = False
    for q in quotes:
        if _RECUR.search(dated.core(q)):
            return [], "recurring"
        here = set()
        for s, e in _spans(q, t):
            placed = True
            h, a, b = _slot(t, s, e, hs)
            if h is None:
                return [], "also_undated"
            entry = t[a:b]
            if _RECUR.search(entry):
                return [], "recurring"
            if _BOUND.search(entry) or window_fixes._RANGE.search(t[h["start"]:h["end"] + 40] + " " + entry):
                return [], "range"
            here.add(h["date"])
        if here and found and here != found:
            return [], "quotes_disagree"
        found |= here
    if not placed:
        return [], "not_placed"
    days = sorted(set(_jl(row.get("days")) or []))
    ds = sorted(d for d in found if not days or d.weekday() in days)
    if not ds:
        return [], "weekday_mismatch"
    if len({d.weekday() for d in ds}) < len(ds):
        return [], "listed_weekly"                   # (a date just past counts: this week's and next week's)
    ds = [d for d in ds if d >= read]
    if not ds:
        return [], "past"
    if (ds[-1] - read).days > AHEAD_D:
        return [], "far_ahead"
    if days and {d.weekday() for d in ds} != set(days):
        return [], "day_not_listed"
    span = {ds[0] + timedelta(days=i) for i in range((ds[-1] - ds[0]).days + 1)}
    if {d for d in span if not days or d.weekday() in days} != set(ds):
        return [], "dates_not_a_span"
    return ds, None


def entries(con, did: str, quotes, page: str) -> list[tuple[int, int]]:
    """Where a stamped row's entries stand on its page (folded text), one per date, each from its dated heading: what
    the row check must see to judge all of its dates. [] for any other row."""
    from . import dated
    m = mark_of(con, did)
    if not m:
        return []
    hs = dated.heads(page, date.fromisoformat(m["read"]))
    out = {}
    for q in quotes:
        for s, e in _spans(q or "", page):
            h, _a, b = _slot(page, s, e, hs)
            if h and h["date"].isoformat() in m["dates"]:
                out.setdefault(h["date"], (h["start"], b))
    return [out[d] for d in sorted(out)]


# ------------------------------------------------------------------------------------------------ its words (pure)
def label(dates: list[date]) -> str:
    """"Wed Dec 23"; "Dec 22-24"; "Dec 21, 23, 24"; "Dec 31, Jan 2"."""
    if len(dates) == 1:
        d = dates[0]
        return f"{_WD[d.weekday()]} {_MON[d.month - 1]} {d.day}"
    if (dates[-1] - dates[0]).days == len(dates) - 1 and dates[0].month == dates[-1].month:
        return f"{_MON[dates[0].month - 1]} {dates[0].day}-{dates[-1].day}"
    out, mon = [], None
    for d in dates:
        out.append(str(d.day) if d.month == mon else f"{_MON[d.month - 1]} {d.day}")
        mon = d.month
    return ", ".join(out)


_SEP = r"\s*(?:-|–|—|/|,\s*and\b|,|&|\band\b|\bto\b|\bthru\b|\bthrough\b)\s*"
_DW = r"(?:mon|tues?|wed|thu(?:rs?)?|fri|sat|sun|" + _DF + r")"
_WEEKLY = re.compile(rf"\b(?:(?:on|for)\s+)?(?:{_DW}\.?,?\s+)?(?:{'|'.join(_MON)})[a-z]*\.?\s\d{{1,2}}(?:st|nd|rd|th)?\b"
                     r"(?:,?\s20\d\d)?|"
                     rf"\b(?:(?:on|every|each)\s+)?(?:{_DW}s?\b\.?(?:{_SEP}(?:every\s+)?{_DW}s?\b\.?)+)|"
                     rf"\b(?:on|every|each)\s+{_DW}s?\b|\b(?:(?:first|second|third|fourth|last)\s+)?{_DF}s\b|(?<=, ){_DW}\b(?=\s+\d|\s*$|,)|"
                     r"\b(?:every ?day|daily|nightly|(?:on )?weekdays|(?:on )?weeknights|(?:on )?weekends)\b", re.I)
_LEAD = re.compile(r"(?:on|every|each)\b", re.I)
_NAMED = re.compile(r"\b(?:taco|wine|wing|wings|burger|pizza|margarita|marg|martini|oyster|sushi|ladies|industry|bbq|"
                    r"whiskey|thirsty|fish|steak|pasta|brunch)\s+$", re.I)


def _trim(s: str, cap: int) -> str:
    if len(s) > cap:
        s = s[:cap + 1].rsplit(" ", 1)[0]
        s = re.sub(r"\s(?:&|and|with|or|on|of)$", "", s[:cap].rstrip(" ,;:-"))
    return s.rstrip(" ,;:-")


def said(words: str | None, dates: list[date], append: bool = False, cap: int = 240) -> str | None:
    """The words with their weekly schedule ("on Wednesdays", "Tuesday-Thursday", ", Wed") said as the date; appended
    when they state none and `append`. A special's name ("Taco Tuesdays") keeps its weekday."""
    if not words:
        return words
    lab, done = label(dates), [False]
    if lab.lower() in words.lower():
        return words

    def sub(m):
        if re.search(r"\b(?:until|till|through|thru|by|ends?|expires?)\s$", words[:m.start()], re.I):
            return m.group(0)
        if _NAMED.search(words[:m.start()]) and not _LEAD.match(m.group(0)):
            return re.sub(r"s$", "", m.group(0))
        if done[0]:
            return ""
        done[0] = True
        return lab + ("," if re.match(r"\s+\d", words[m.end():]) else "")
    out = _WEEKLY.sub(sub, words)
    out = re.sub(r"\s+([,.;:])", r"\1", re.sub(r"\s{2,}", " ", out.replace("()", ""))).strip(" ,;")
    out = re.sub(r",(?:\s*,)+", ",", out)
    if append and not done[0]:
        tail = f", {lab}"
        out = _trim(out, cap - len(tail)) + tail
    elif done[0] and len(out) > cap:                 # the words before the date give way, never the date
        i = out.index(lab)
        out = _trim(out[:i], max(20, cap - len(out[i:]) - 2)) + ", " + out[i:]
    return out[:cap]


def stamped(title: str | None, summary: str | None, dates: list[date]) -> dict:
    t = said(title, dates, append=True, cap=110)
    return {"valid_from": dates[0].isoformat(), "valid_to": dates[-1].isoformat(), "title": t,
            "summary": t if summary == title else said(summary, dates)}


# ------------------------------------------------------------------------------------------------ store
def mark_of(con, did: str) -> dict | None:
    r = con.execute("SELECT v FROM meta WHERE k=?", (MARK + did,)).fetchone()
    return (_jl(r[0]) or None) if r else None


def _mark(con, did: str, dates: list[date], title, summary, read: date) -> None:
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (MARK + did, json.dumps(
        {"dates": [d.isoformat() for d in dates], "title": title, "summary": summary, "read": read.isoformat()})))


def _read_day(con, venue_id: str | None, at: str | None) -> date | None:
    from . import rolling
    return rolling.local_date(con, venue_id, at)


# reasons that mean the page now shows the offer as a standing one: a stamped row read again so is weekly again
_STANDING = ("recurring", "also_undated", "listed_weekly")


def at_write(con, row: dict, tags: dict, did: str, new: bool, evidence, page_text: str | None, url: str | None,
             at: str | None) -> str | None:
    """writer.write_local, before the upsert: date `row` in place when its page lists it under a date. Only a new row
    or one stamped before. Returns what was done. Caller commits."""
    if not on() or row.get("scope") != "venue" or not (page_text and url):
        return None
    m = None if new else mark_of(con, did)
    if not new and not m:
        return None
    if row.get("valid_from") or row.get("valid_to"):
        con.execute("DELETE FROM meta WHERE k=?", (MARK + did,))      # the read dated it itself
        return None
    from . import lineage, store
    read = _read_day(con, row.get("venue_id"), at or store.now_iso())
    if read is None:
        return None
    ds, why = decide(row, [e.get("quote") for e in evidence or [] if e.get("url") == url],
                     lineage.visible(page_text), read)
    if not ds:
        if not m:
            return None
        if why in _STANDING:
            con.execute("DELETE FROM meta WHERE k=?", (MARK + did,))
            return "standing"
        ds = [date.fromisoformat(x) for x in m["dates"]]              # nothing new said: its dates stand
    title, summary = row.get("title"), row.get("summary")
    row.update(stamped(title, summary, ds))
    tags["basis"] = [*(tags.get("basis") or []), LISTED]
    _mark(con, did, ds, title, summary, read)
    return "dated"


def undated(con, row: dict) -> dict:
    """The row as its page's reader would state it: a stamped row without the dates and title this module gave it (for
    comparisons with a fresh read, which states the weekday). Any other row unchanged."""
    m = mark_of(con, row["deal_id"]) if row.get("deal_id") and row.get("valid_to") else None
    if not m or row["valid_to"] != m["dates"][-1]:
        return row
    return {**row, "valid_from": None, "valid_to": None, "title": m["title"], "summary": m["summary"]}


_COLS = ("valid_from", "valid_to", "title", "summary", "status")


def _state(con, did: str) -> dict:
    r = con.execute(f"SELECT {','.join(_COLS)} FROM deals WHERE deal_id=?", (did,)).fetchone()
    return dict(zip(_COLS, r))


def _set(con, did: str, new: dict) -> None:
    """Write these columns and the tag; the typed windows and conditions follow (a page-set read's windows are kept)."""
    from . import conditions, windows

    def row():
        return windows._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
    kept = windows.page_set_kept(con, row())
    con.execute(f"UPDATE deals SET {','.join(c + '=?' for c in new)} WHERE deal_id=?", [*new.values(), did])
    if new["valid_to"]:
        con.execute("INSERT OR IGNORE INTO tags VALUES (?,'basis',?)", (did, LISTED))
    else:
        con.execute("DELETE FROM tags WHERE deal_id=? AND dim='basis' AND value=?", (did, LISTED))
    if kept:
        con.execute("UPDATE time_window SET sig=? WHERE deal_id=?", (windows.row_sig(row()), did))
    windows.write_windows(con, did, False)
    conditions.write_conditions(con, did)


def _page(con, did: str, venue_id: str | None) -> tuple[list[str], str | None, date | None]:
    """(the row's quotes on it, text, read date) of the newest stored read of the page the row cites."""
    from . import page_store
    ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=? ORDER BY page_confirmed DESC, url", (did,)).fetchall()
    best = ([], None, None)
    for url in dict.fromkeys(r[0] for r in ev):
        got = page_store.newest(con, url)
        read = _read_day(con, venue_id, got[1]) if got else None
        if not read:
            continue
        qs = [q for u, q in ev if u == url and q]
        if best[1] is None:
            best = (qs, got[0], read)
        # of several cited pages, the one that lists the offer under a date
        if decide({}, qs, got[0], read)[1] not in ("no_date", "not_placed"):
            return qs, got[0], read
    return best


def renew(con) -> dict:
    """Stamped rows whose page has been read since: moved to the next date it lists them under. A row that ran out and
    whose page lists it again is active again. Store only; commits."""
    from . import store, writer
    out = Counter()
    if not on():
        return dict(out)
    for (k, v) in con.execute("SELECT k, v FROM meta WHERE k >= ? AND k < ?", (MARK, MARK[:-1] + ";")).fetchall():
        did, m = k[len(MARK):], _jl(v)
        r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        if r is None or not m:
            continue
        rej = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{did}",)).fetchone()
        ran_out = r["status"] == "expired" and rej and rej[0] == "past_valid_to"
        if r["valid_to"] != m["dates"][-1] or not (r["status"] == "active" or ran_out):
            continue                              # rewritten, retired or decided by someone else
        qs, text, read = _page(con, did, r["venue_id"])
        if not text or read.isoformat() <= m["read"]:
            continue
        ds, _why = decide(dict(r), qs, text, read)
        if not ds:
            out["not_listed"] += 1
            continue
        if [d.isoformat() for d in ds] != m["dates"]:
            _set(con, did, {**stamped(m["title"], m["summary"], ds), "status": "active"})
            if ran_out:
                con.execute("DELETE FROM meta WHERE k=?", (f"rej:{did}",))
            writer.log_change(con, did, "backfilled", SOURCE, None, None, at=store.now_iso(),
                              reason=f"renewed: its page lists it for {label(ds)}")
            out["renewed"] += 1
        _mark(con, did, ds, m["title"], m["summary"], read)
    con.commit()
    return dict(out)


# ------------------------------------------------------------------------------------------------ the repair
def objections(why: str | None) -> set[str]:
    """What the row check held a row for, without its note: {"days do not match the text"}."""
    w = re.sub(r"^row check:\s*", "", str(why or "")).split(" (")[0]
    return {x.strip() for x in w.split(";") if x.strip()}


def plan(con, today: date | None = None) -> list[dict]:
    """Every row the row check holds on its days alone: {deal_id, action: date | refuse, reason, dates, set, ...}.
    Reads only."""
    from . import dated, not_deal, row_check, store
    held = con.execute("SELECT d.*, h.why AS hold_why FROM hold h JOIN deals d ON d.deal_id=h.subject_id WHERE "
                       "h.subject='deal' AND h.cause=? AND h.by=? AND d.status='active' AND d.scope='venue' AND "
                       "d.valid_from IS NULL AND d.valid_to IS NULL ORDER BY d.deal_id",
                       (row_check.FAILED, row_check.SOURCE)).fetchall()
    held = [dict(r) for r in held if objections(r["hold_why"]) == {DAYS_ONLY}]
    owner = not_deal._owner_decided(con, [r["deal_id"] for r in held]) if held else set()
    out, seen = [], set()

    def key(r, quotes):
        q = max((dated.core(x) for x in quotes), key=len, default="")
        return r["venue_id"], r["start_time"], r["end_time"], re.sub(r"[^a-z0-9$]+", " ", q)[:60]
    for r in held:
        did = r["deal_id"]
        x = {"deal_id": did, "title": r["title"], "found_by": r["found_by"], "why": r["hold_why"]}
        out.append(x)
        if did in owner:
            x.update(action="refuse", reason="owner_decided")
            continue
        qs, text, read = _page(con, did, r["venue_id"])
        now = today or _read_day(con, r["venue_id"], store.now_iso())
        ds, why = decide(r, qs, text, read) if text else ([], "no_page")
        if ds and ds[-1] < now:
            ds, why = [], "past"
        if ds:
            k = key(r, qs)
            twins = con.execute("SELECT * FROM deals d WHERE venue_id=? AND start_time IS ? AND end_time IS ? AND "
                                "status='active' AND scope='venue' AND deal_id!=? AND NOT EXISTS (SELECT 1 FROM hold h "
                                "WHERE h.subject='deal' AND h.subject_id=d.deal_id)",
                                (r["venue_id"], r["start_time"], r["end_time"], did)).fetchall()
            days = {d.weekday() for d in ds}
            if (k, ds[0]) in seen or any(
                    k == key(tw, [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=? AND quote IS "
                                                            "NOT NULL", (tw["deal_id"],))]) and
                    days <= set(_jl(tw["days"]) or range(7)) for tw in twins):
                ds, why = [], "same_offer_stored"
            else:
                seen.add((k, ds[0]))
        if not ds:
            x.update(action="refuse", reason=why)
            continue
        x.update(action="date", reason=None, dates=[d.isoformat() for d in ds], read=read.isoformat(),
                 set=stamped(r["title"], r["summary"], ds))
    return out


def apply(con, rows: list[dict], log: str) -> int:
    """Date these rows (plan's), log each for --undo, and put them back before the row check (pending, still held)."""
    from . import holds, not_deal, row_check, store, writer
    n = 0
    with open(log, "a") as f:
        for x in rows:
            did = x["deal_id"]
            before = {**_state(con, did), "hold": holds.get(con, not_deal.HOLD_KEY, did)}
            _set(con, did, x["set"])
            _mark(con, did, [date.fromisoformat(d) for d in x["dates"]], before["title"], before["summary"],
                  date.fromisoformat(x["read"]))
            writer.log_change(con, did, "backfilled", SOURCE, None, None, at=store.now_iso(),
                              reason=f"its page lists it for {', '.join(x['dates'])}")
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": did, "before": before,
                                "after": _state(con, did)}) + "\n")
            n += 1
        f.flush()
    row_check.requeue(con, [x["deal_id"] for x in rows], why="re-check: dated as its page lists it (one-day)")
    con.commit()
    return n


def undo(con, log: str) -> dict:
    """Put back the rows of an --apply log, hold included; a row another writer changed since is left alone."""
    from . import holds, not_deal, store, writer
    out = Counter()
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e.get("kind") != "apply":
            continue
        did, b = e["deal_id"], dict(e["before"])
        if _state(con, did) != e["after"]:
            out["changed_since"] += 1
            continue
        hold = b.pop("hold")
        _set(con, did, b)
        con.execute("DELETE FROM meta WHERE k=?", (MARK + did,))
        if hold:
            holds.put(con, not_deal.HOLD_KEY, did, hold)
        writer.log_change(con, did, "backfilled", f"{SOURCE} --undo", None, None, at=store.now_iso(),
                          reason="undo: weekly again, held again")
        out["undone"] += 1
    con.commit()
    return dict(out)


def add_parser(sub) -> None:
    p = sub.add_parser("one-day", help="(2026-12-21, atlas/one_day.py) rows the row check holds because their page "
                                       "gives them for a date, not weekly: stored for that date and checked again. Dry "
                                       "run unless --apply; no fetch; --apply asks the model once per row")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="date the rows, then run the row check on them (needs --log)")
    g.add_argument("--undo", action="store_true", help="put back the rows of --log")
    p.add_argument("--log", default=None, help="JSONL of the rows changed (--apply writes it, --undo reads it)")
    p.add_argument("--limit", type=int, default=None, help="at most this many rows, the soonest dates first")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--report", default=None, help="write every decision to this JSON file")
    p.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import row_check, store
    if (a.apply or a.undo) and not a.log:
        raise SystemExit("refused: --apply and --undo need --log")
    if a.undo and not os.path.exists(a.log):
        raise SystemExit(f"refused: no such log: {a.log}")
    if a.apply and not (on() and row_check.on()):
        raise SystemExit("refused: ATLAS_ONE_DAY and ATLAS_ROW_CHECK must be on")
    con = store.connect()
    if (a.apply or a.undo) and not a.no_backup:
        from .jobs import backup_db
        print(json.dumps({"backup": backup_db()}))
    if a.undo:
        print(json.dumps(undo(con, a.log)))
        return 0
    rows = plan(con)
    todo = sorted((x for x in rows if x["action"] == "date"), key=lambda x: (x["dates"], x["deal_id"]))[:a.limit]
    if a.report:
        with open(a.report, "w") as f:
            json.dump(rows, f, indent=1)
    out = {"held_on_days": len(rows), "to_date": len(todo),
           "first_date": dict(sorted(Counter(x["dates"][0] for x in todo).items())),
           "listed_on": dict(sorted(Counter(d for x in todo for d in x["dates"]).items())),
           "refused": dict(Counter(x["reason"] for x in rows if x["action"] == "refuse").most_common())}
    if not a.apply:
        out["sample"] = [{"was": x["title"], "now": x["set"]["title"]} for x in todo[:10]]
        print(json.dumps(out, indent=1))
        return 0
    out["applied"] = apply(con, todo, a.log)
    print(json.dumps(out, indent=1))
    res = row_check.settle(con, [x["deal_id"] for x in todo], workers=a.workers)
    print(json.dumps({k: v for k, v in res.items() if k != "rows"} | {"log": a.log}, indent=1))
    return 2 if res["stopped"] else 0
