"""Typed time windows: WHEN a deal runs, as rows (docs/DECISIONS.md 2026-11-18 "Typed time windows", the first step of
the ontology design). A deal row packs its schedule into `days` (JSON) plus one `start_time` and one `end_time`; a deal
that runs on two schedules ("Mon-Fri 4-7pm, Sat-Sun noon-7pm") kept only one of them unless ingest split it into
sibling rows. Here every deal gets one or more `time_window` rows:

    deal_id, ord          the deal and the window's place in its list (0 = the row's own packed window)
    days, days_basis      JSON weekday list (Mon=0) | NULL; basis 'stated' | 'daily' (every day) | 'unstated'
                          (the source named no days: ingest's days_unstated marker)
    start_time, end_time  'HH:MM' | NULL; hours_basis 'stated' | 'start_only' | 'end_only' | 'all_day' | 'unstated'
    crosses_midnight      1 when the window ends on the next day (end < start; an end of 00:00 is the end of the
                          same day, not a crossing)
    source, source_text   'row' (the packed fields) | 'text' (completed or re-read from the deal's own words: days or
                          hours the row lacks that its words state, the completion search used to redo on every
                          request (rank.with_text_schedule); a second schedule in its title; an end misread by twelve
                          hours), and the words it came from (<= 160 chars)
    sig                   row_sig() of the deal fields it was derived from (days, hours, dates, title, summary, basis
                          tags): a reader uses the windows only while it matches, so a row changed by any write path
                          falls back to its packed fields until the next write_windows (ingest, the refresh's writes,
                          `jobs windows`)

The dated range (valid_from / valid_to) and holiday exceptions belong to the deal, not to a window (the ontology
design puts them on the Offer): they stay on the deals row and are not copied here. All-day is hours_basis 'all_day'.

A deal whose source gave neither days nor hours has one window with days_basis = hours_basis = 'unstated': the
explicit "unknown" state. Nothing here guesses: a second window is added only when the deal's own title states two
or more schedules, one of them is exactly the packed one, and the row has no sibling (same owner, same title: ingest
already split that offer into one row per window).

    derive(deal, siblings=()) -> [window dict]          pure
    write_windows(con, deal_id) -> int                   one deal, from its stored row (ingest calls it)
    backfill(con) -> {"deals", "windows", "multi", ...}  every deal; idempotent (python -m dealfinder.atlas.jobs windows)
    load(con, deal_ids) -> {deal_id: [window dict]}      the stored rows
    attach(deals, wins)                                  search: deal["windows"] on each deal whose rows still match
"""
from __future__ import annotations

import hashlib
import json
import re

from . import rank as _rank

COLS = ("deal_id", "ord", "days", "days_basis", "start_time", "end_time", "hours_basis", "crosses_midnight", "source",
        "source_text", "sig")
MAX_WINDOWS = 4


def row_sig(d: dict) -> str:
    """The deal fields a window is derived from, its `basis` tags included (days_unstated / hours_unstated and the
    menu-price markers decide whether its words complete the row: a retag that changes them changes the windows)."""
    days = _rank._days(d)
    # (the last False was "has a team trigger", removed 2026-11-24: kept as a constant so every stored sig still matches)
    key = json.dumps([sorted(set(days)), d.get("start_time"), d.get("end_time"), d.get("valid_from"), d.get("valid_to"),
                      d.get("title"), d.get("summary"), sorted(_rank._basis(d)), False])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def owner(d: dict) -> tuple:
    """(scope, venue_id | brand_key, title): active rows with the same owner and title are siblings (one offer that
    ingest split into one row per window)."""
    return (d.get("scope"), d.get("venue_id") if d.get("scope") == "venue" else d.get("brand_key"), d.get("title"))


# ---------------------------------------------------------------- the deal's own words, clause by clause
_ABBR = {"m": 0, "t": 1, "tu": 1, "w": 2, "th": 3, "f": 4, "sa": 5, "su": 6}
_ABBR_RX = re.compile(r"(?<![\w'’$.-])(m|tu|t|w|th|f|sa|su)\.?\s?(?:-|–|—|thru)\s?(m|tu|w|th|f|sa|su)\b(?![-'’.]\w)", re.I)
_PRODUCT_LEAD = re.compile(r"(?:[$£€]\s?\d+(?:\.\d\d)?|\b(?:of|a|an|the))\s+$", re.I)
_NAME_AFTER = re.compile(r" (?!(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b|(?:Brunch|Funday|Fun|Happy|"
                         r"Special|Night|Lunch|Dinner|Only|All|Day|From)\b)[A-Z][a-z]")
_ALL_DAY = re.compile(r"\ball[- ]day\b", re.I)
_JOIN = re.compile(r"^\s*(?:,|&|/|\+|\band\b|\bor\b)?\s*$", re.I)
_SEG = re.compile(r";|(?<![\d$])\.\s+|\s\|\s|\n")
_SEP = re.compile(r"\s*(?:,|;|&|\+|\band\b|\bplus\b)\s*", re.I)


def _day_groups(seg: str) -> list[tuple[int, int, tuple]]:
    """Day expressions in a clause, in order, as (start, end, days); neighbours joined only by ',', '&', 'and', '/'
    ("Sat & Sun", "Thu, Fri and Sat") are one group."""
    toks = []
    for m in _rank._TS_DAYS.finditer(seg):
        a = m.group(1).lower()[:3]
        if len(m.group(0)) <= 3 and a in ("sun", "sat", "wed", "mon") and not m.group(0)[:1].isupper():
            continue                              # "sat", "wed", "sun" in running text are words (rank.text_schedule)
        if not m.group(2) and len(m.group(0)) <= 4 and (_PRODUCT_LEAD.search(seg[:m.start()]) or
                                                        (a == "sun" and _NAME_AFTER.match(seg, m.end()))):
            continue                              # a product's name ("bucket of Sun Cruiser"), not a weekday
        i = _rank._W_DAY[a]
        if m.group(2):
            j = _rank._W_DAY[m.group(2).lower()[:3]]
            ds = set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        else:
            ds = {i}
        toks.append((m.start(), m.end(), ds))
    for m in _ABBR_RX.finditer(seg):
        i, j = _ABBR[m.group(1).lower()], _ABBR[m.group(2).lower()]
        if i != j and not any(a <= m.start() < b for a, b, _ in toks):
            toks.append((m.start(), m.end(), set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))))
    for rx, ds in _rank._TS_WORDS:
        for m in rx.finditer(seg):
            if not any(a <= m.start() < b for a, b, _ in toks):
                toks.append((m.start(), m.end(), set(ds)))
    toks.sort()
    out: list[list] = []
    for a, b, ds in toks:
        if out and _JOIN.match(seg[out[-1][1]:a]):
            out[-1][1], out[-1][2] = b, out[-1][2] | ds
        else:
            out.append([a, b, set(ds)])
    return [(a, b, tuple(sorted(ds))) for a, b, ds in out]


def text_windows(text: str) -> list[dict]:
    """Schedule clauses a deal's own words state, each {"days": tuple | None, "start", "end" (minutes | None),
    "all_day", "text"}. A time attaches to the day expression next to it on its own side of a separator:
    "weekdays 4-7pm, weekends noon-7pm", "4-7pm weekdays, 12-4pm weekends", "Mon-Fri 3-7pm and all day Saturday",
    "Mon-Fri 3-5pm & 9-11pm" (both on Mon-Fri). Clauses with the same hours are merged. Nothing when the words make
    exceptions ("except Fridays"): those are rank.text_schedule's business."""
    t = str(text or "")
    if not t or _rank._TS_NOT.search(t):
        return []
    found: list[dict] = []
    for seg in _SEG.split(t):
        groups = _day_groups(seg)
        used = set()
        edges = [0] + [x for g in groups for x in (g[0], g[1])] + [len(seg)]
        for i in range(len(groups) + 1):
            piece = seg[edges[2 * i]:edges[2 * i + 1]]
            subs = _SEP.split(piece)
            left = i - 1 if i > 0 else None
            right = i if i < len(groups) else None
            for k, sub in enumerate(subs):
                _, spans, allday = _rank.text_schedule(sub)
                allday = allday and bool(_ALL_DAY.search(sub))       # "all night" is an evening, not a day
                if not spans and not allday:
                    continue
                if left is None:
                    g = right
                elif right is None:
                    g = left
                else:
                    g = right if (len(subs) > 1 and k == len(subs) - 1) else left
                if g is not None:
                    used.add(g)
                days = groups[g][2] if g is not None else None
                clause = (seg[groups[g][0]:groups[g][1]] + " " if g is not None else "") + sub.strip()
                for a, b in spans or [(None, None)]:
                    found.append({"days": days, "start": a, "end": b, "all_day": allday and not spans, "text": clause})
        for gi, g in enumerate(groups):
            if gi not in used:
                found.append({"days": g[2], "start": None, "end": None, "all_day": False, "text": seg[g[0]:g[1]]})
    timed = [c for c in found if c["start"] is not None]
    covered = set().union(*[set(c["days"] or range(7)) for c in timed]) if timed else set()
    # "all day Tuesday, 11am-9pm": the hours are the window, "all day" is a word
    found = [c for c in found if not (c["all_day"] and set(c["days"] or range(7)) <= covered)]
    merged: list[dict] = []
    for c in found:
        same = next((m for m in merged if (m["start"], m["end"], m["all_day"]) == (c["start"], c["end"], c["all_day"])
                     and (m["days"] is None) == (c["days"] is None)), None)
        if same is None:
            merged.append(dict(c))
        elif c["days"] is not None:
            same["days"] = tuple(sorted(set(same["days"]) | set(c["days"])))
    return merged


# ---------------------------------------------------------------- derivation
def _fmt(m: int | None) -> str | None:
    return None if m is None else _rank._hhmm(m)


def _days_basis(days: list | None, d: dict) -> str:
    if days and len(set(days)) < 7:
        return "stated"
    return "unstated" if _rank.days_unstated(d) else "daily"


def _window(d: dict, days, st, en, source: str, text: str | None, sig: str, ord_: int) -> dict:
    view = {**d, "days": list(days) if days else None, "start_time": st, "end_time": en}
    a, b = _rank._hm(st), _rank._hm(en)
    if a is not None and b is not None:
        hb = "stated"
    elif a is not None:
        hb = "start_only"
    elif b is not None:
        hb = "end_only"
    else:
        hb = "all_day" if _rank.all_day(view) else "unstated"
    return {"deal_id": d.get("deal_id"), "ord": ord_, "days": sorted(set(days)) if days and len(set(days)) < 7 else None,
            "days_basis": _days_basis(list(days or []), view), "start_time": st, "end_time": en, "hours_basis": hb,
            "crosses_midnight": int(a is not None and b is not None and b != 0 and b <= a), "source": source,
            "source_text": (text or "")[:160] or None, "sig": sig}


def _matches(c: dict, days: list, st: int | None, en: int | None) -> bool:
    if c["all_day"]:
        if st is not None or en is not None:
            return False
    elif c["start"] != st or (c["end"] if c["end"] is None else c["end"] % 1440) != (en if en is None else en % 1440):
        return False
    if c["days"] is None:
        return True
    return set(c["days"]) == (set(days) or set(range(7)))


def derive(d: dict, siblings=()) -> list[dict]:
    """The deal's windows, ord 0 first (its packed window, completed from its own words where the row lacks days or
    hours: rank.with_text_schedule, the serve-time rule, applied once here; an end misread by twelve hours is put
    right when its own words state the window: "11am-2pm" stored 11:00-02:00). Then the other schedules its words state, when one
    of them is exactly the packed window, and the row has no siblings (other active rows of the same owner and
    title, `siblings` = their (days, start_time, end_time): ingest split that offer itself). Pure: same row and
    siblings, same windows."""
    sig = row_sig(d)
    title, summary = str(d.get("title") or ""), str(d.get("summary") or "")
    src, note = "row", title
    full = _rank.with_text_schedule(d)      # days or hours the row lacks that its own words state
    if full is not d:
        d, src = {k: v for k, v in full.items() if k != "_text_sched"}, "text"
        note = f"{'+'.join(full['_text_sched'])} from its words: {title}. {summary}"
    days = _rank._days(d)
    st_s, en_s = d.get("start_time"), d.get("end_time")
    st, en = _rank._hm(st_s), _rank._hm(en_s)
    if st is not None and en is not None and en <= st:
        # a span "past midnight" whose own words say the same start and an end twelve hours later ("11am-2pm")
        spans = _rank.text_schedule(f"{title}. {summary}")[1]
        fixed = [b for a, b in spans if a == st and b is not None and b % 1440 == (en + 720) % 1440 and b > st]
        if fixed and (st, en) not in [(a, None if b is None else b % 1440) for a, b in spans]:
            en_s, en, src = _fmt(fixed[0]), fixed[0], "text"
            note = f"end {d.get('end_time')} -> {en_s}: its own words"
    out = [_window(d, days, st_s, en_s, src, note, sig, 0)]
    from . import quote_times as _qt
    if _qt.job_rules_on():
        # (2026-11-30, `jobs window-fixes --fix windows` only; blind read of 2026-11-30, cause c) every window the row's own title states
        # that neither the row nor a same-title sibling holds (ingest's split keeps the others on
        # sibling rows; a window no sibling holds was lost: Le Coq's late-night Fri & Sat 10-11:30pm)
        return _more_windows(d, out, days, st, en, siblings, title, summary, sig)
    if siblings:
        return out          # ingest already split this offer into one row per window (discover.normalize_all)
    cl = text_windows(title)    # the title only: summaries describe neighbouring offers and sibling rows too
    if len(cl) < 2 or not any(_matches(c, days, st, en) and (c["start"] is not None or c["all_day"]) for c in cl):
        return out          # one schedule, or the words do not state the row's own window: nothing is added
    for c in cl:
        if _matches(c, days, st, en) or not (c["start"] is not None or c["all_day"]) or len(out) >= MAX_WINDOWS:
            continue
        cdays = list(c["days"]) if c["days"] is not None else days
        if c["start"] is not None and c["end"] is not None and st is not None and en is not None and \
                set(cdays or range(7)) <= set(days or range(7)) and st <= c["start"] and \
                (c["end"] % 1440 or 1440) <= ((en % 1440 or 1440) if en > st else en + 1440):
            continue        # inside the row's own window ("12-4pm (Sun 1-4pm)" on a Sunday row): nothing new
        out.append(_window(d, cdays, _fmt(c["start"]), _fmt(c["end"]), "text", c["text"], sig, len(out)))
    return out


def _more_windows(d: dict, out: list[dict], days: list, st: int | None, en: int | None, siblings, title: str,
                  summary: str, sig: str) -> list[dict]:
    """(`jobs window-fixes` only: quote_times.job_rules) derive's extra windows: the title's schedule clauses, when one of them is exactly the
    packed window; a clause that a same-title sibling
    row holds (ingest split the offer) or that lies inside the row's own window is not added. A clause with no hours
    and no "all day" adds nothing ("all night" is not all day). Pure."""
    cl = text_windows(title)     # the title only: a summary also names other branches' windows ("at the West Loop
    #                              and River North locations") and neighbouring offers (dry run of 2026-11-30)
    if len(cl) < 2 or not any(_matches(c, days, st, en) and (c["start"] is not None or c["all_day"]) for c in cl):
        return out
    held = []
    for sd, ss, se in siblings or ():
        sdays = _rank._jlist(sd) if sd else []
        held.append((list(sdays), _rank._hm(ss), _rank._hm(se)))
    for c in cl:
        if _matches(c, days, st, en) or not (c["start"] is not None or c["all_day"]) or len(out) >= MAX_WINDOWS:
            continue
        if any(_matches(c, hd, hs, he) for hd, hs, he in held):
            continue            # a sibling row holds this window
        cdays = list(c["days"]) if c["days"] is not None else days
        if c["start"] is not None and c["end"] is not None and st is not None and en is not None and \
                set(cdays or range(7)) <= set(days or range(7)) and st <= c["start"] and \
                (c["end"] % 1440 or 1440) <= ((en % 1440 or 1440) if en > st else en + 1440):
            continue
        out.append(_window(d, cdays, _fmt(c["start"]), _fmt(c["end"]), "text", c["text"], sig, len(out)))
    return out


# ---------------------------------------------------------------- storage (the table is in store.SCHEMA)
def _cells(w: dict) -> list:
    return [json.dumps(w[c]) if c == "days" and w[c] is not None else w[c] for c in COLS]


def _store(con, did: str, wins: list[dict]) -> None:
    con.execute("DELETE FROM time_window WHERE deal_id=?", (did,))
    con.executemany(f"INSERT INTO time_window ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                    [_cells(w) for w in wins])


def _with_tags(con, rows: list[dict]) -> list[dict]:
    ids = [r["deal_id"] for r in rows]
    tags: dict = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for t in con.execute(f"SELECT deal_id, dim, value FROM tags WHERE deal_id IN ({','.join('?' * len(chunk))}) "
                             "AND dim='basis'", chunk):
            tags.setdefault(t[0], {}).setdefault(t[1], []).append(t[2])
    for r in rows:
        r["tags"] = tags.get(r["deal_id"], {})
    return rows


PAGE_SET_MARK = "page_set"     # atlas/page_set.SCHEDULE_MARK


def page_set_kept(con, d: dict) -> int:
    """(2026-11-27, page-set re-extraction) The number of windows a page-set read wrote for this deal straight into
    time_window (source_text 'page_set: ...', atlas/page_set.write_schedule) that still match the stored row
    (row_sig): such windows are the page's own per-day schedule and are kept, not derived again. 0 when there are none
    or the row has changed since (any other writer): then they are derived as for any row. Reads only."""
    rows = con.execute("SELECT source_text, sig FROM time_window WHERE deal_id=? ORDER BY ord", (d["deal_id"],)).fetchall()
    if rows and str(rows[0][0] or "").startswith(PAGE_SET_MARK) and rows[0][1] == row_sig(d):
        return len(rows)
    return 0


def write_windows(con, deal_id: str, _sibs: bool = True) -> int:
    """(Re)write one deal's windows from its stored row, and its siblings' (a sibling stored before this row may have
    taken this row's window from the shared title). Caller commits. Returns the number written for this deal.
    A page-set schedule that still matches the row is kept (page_set_kept)."""
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if r is None:
        con.execute("DELETE FROM time_window WHERE deal_id=?", (deal_id,))
        return 0
    d = _with_tags(con, [dict(r)])[0]
    kept = page_set_kept(con, d)
    if kept:
        return kept
    col = "venue_id" if d.get("scope") == "venue" else "brand_key"
    sib_rows = [dict(x) for x in con.execute(f"SELECT * FROM deals WHERE scope IS ? AND {col}=? AND title=? AND "
                                             "deal_id!=? AND status='active'",
                                             (d.get("scope"), d.get(col), d.get("title"), deal_id))] if d.get(col) else []
    wins = derive(d, [(x["days"], x["start_time"], x["end_time"]) for x in sib_rows])
    _store(con, deal_id, wins)
    if _sibs:
        for x in sib_rows:
            write_windows(con, x["deal_id"], False)
    return len(wins)


def backfill(con, dry_run: bool = False) -> dict:
    """Every deal's windows from its stored row, in one transaction; rows of deals that no longer exist go. Running it
    twice writes the same rows (derive is pure). Returns counts."""
    rows = _with_tags(con, [dict(r) for r in con.execute("SELECT * FROM deals")])
    by_owner: dict = {}
    for r in rows:
        if r.get("status") == "active" and owner(r)[1]:
            by_owner.setdefault(owner(r), []).append(r)
    out = {"deals": len(rows), "windows": 0, "multi": 0, "multi_active": 0, "fixed_end": 0, "from_words": 0,
           "unknown": 0, "unknown_active": 0, "changed": 0}
    old = {}
    for w in con.execute(f"SELECT {','.join(COLS)} FROM time_window"):     # every column: a rule change is a change
        old.setdefault(w[0], []).append(tuple(w))
    kept_ps = 0
    for r in rows:
        olds = old.get(r["deal_id"]) or []
        if olds and str(olds[0][COLS.index("source_text")] or "").startswith(PAGE_SET_MARK) and \
                olds[0][COLS.index("sig")] == row_sig(r):
            kept_ps += 1           # a page-set schedule that still matches its row: kept (page_set_kept)
            out["windows"] += len(olds)
            out["multi"] += len(olds) > 1
            out["multi_active"] += len(olds) > 1 and r.get("status") == "active"
            continue
        sibs = [(s.get("days"), s.get("start_time"), s.get("end_time"))
                for s in by_owner.get(owner(r), []) if s["deal_id"] != r["deal_id"]]
        wins = derive(r, sibs)
        active = r.get("status") == "active"
        out["windows"] += len(wins)
        out["multi"] += len(wins) > 1
        out["multi_active"] += len(wins) > 1 and active
        fixed = str(wins[0]["source_text"] or "").startswith("end ")
        out["fixed_end"] += wins[0]["source"] == "text" and fixed
        out["from_words"] += wins[0]["source"] == "text" and not fixed and active
        unknown = wins[0]["days_basis"] == "unstated" and wins[0]["hours_basis"] == "unstated"
        out["unknown"] += unknown
        out["unknown_active"] += unknown and active
        new = sorted(tuple(_cells(w)) for w in wins)
        if sorted(old.get(r["deal_id"], [])) != new:
            out["changed"] += 1
            if not dry_run:
                _store(con, r["deal_id"], wins)
    out["page_set_kept"] = kept_ps
    if not dry_run:
        con.execute("DELETE FROM time_window WHERE deal_id NOT IN (SELECT deal_id FROM deals)")
        con.commit()
    return out


def load(con, deal_ids: list[str]) -> dict[str, list[dict]]:
    """{deal_id: [window dict, ord order]} for these deals (no entry when a deal has none stored)."""
    out: dict[str, list[dict]] = {}
    try:
        for i in range(0, len(deal_ids), 500):
            chunk = deal_ids[i:i + 500]
            for r in con.execute(f"SELECT * FROM time_window WHERE deal_id IN ({','.join('?' * len(chunk))}) ORDER BY "
                                 "deal_id, ord", chunk):
                w = dict(r)
                w["days"] = json.loads(w["days"]) if w["days"] else None
                out.setdefault(w["deal_id"], []).append(w)
    except Exception:  # noqa: BLE001 - a graph without the table yet (an old copy): every deal keeps its packed window
        return {}
    return out


def attach(deals: list[dict], wins: dict[str, list[dict]]) -> None:
    """Search's read of the windows: deal["windows"] = its stored rows while they were derived from this version of
    the row (sig). A deal with a second window keeps only its own (ord 0) while another active row of the same owner
    and title is among `deals` (a sibling restored or stored after the windows were written holds that schedule). A
    deal whose rows do not match gets none and is read from its packed fields (rank.window_views)."""
    groups: dict = {}
    for d in deals:
        if (d.get("status") or "active") == "active":
            groups.setdefault(owner(d), set()).add(d.get("deal_id"))
    for d in deals:
        ws = wins.get(d.get("deal_id"))
        if not ws or ws[0]["sig"] != row_sig(d):
            continue
        if len(ws) > 1 and len(groups.get(owner(d), ())) > 1:
            ws = ws[:1]
        d["windows"] = ws
        d["_wkey"] = tuple((str(w["days"]), w["start_time"], w["end_time"]) for w in ws)
