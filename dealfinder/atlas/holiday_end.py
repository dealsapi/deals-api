"""A row its own words tie to a named holiday ("through Christmas", "Christmas Eve dinner", "New Year's Eve menu") and
that states no end ends that day (2026-12-22; docs/DECISIONS.md). Without it the holiday's offer is served all year.
An exclusion ("not valid on Christmas Eve"), a closure and a name ("Santa Fe", "Christmas Ale") do not count.

  end_of    (pure) the date, or None
  at_write  writer.write_local
  jobs holiday-end [--apply --log F | --undo --log F]   stored rows; dry run by default"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

SOURCE = "holiday-end"
LOOKBACK_D = 45              # read this long after a holiday, the words still mean that one, not next year's
_HOL = (r"(?:christmas eve|christmas day|christmas|xmas|new year[’']?s? eve|nye|new year[’']?s? day|"
        r"(?<!lunar )(?<!chinese )new year(?:[’']s)?|thanksgiving)")
_TIED = re.compile(
    rf"\b(?:through|thru|until|till|during|for) (?:the )?{_HOL}(?:\s*(?:&|and)\s*{_HOL})?\b|"
    rf"\b{_HOL}(?! in july)(?:\s*(?:&|and)\s*{_HOL})?(?: [\wü’'-]+){{0,2}}? (?:dinner|menu|brunch|lunch|buffet|prix fixe|feast|special|deal|promo|"
    rf"celebration|sale|package|barrel)s?\b", re.I)
# a row with its own weekdays is a weekly offer unless the words tie the offer itself to the holiday: a page named for one
# ("the New Year's Eve menu page lists ...") does not (review, 2026-12-23)
_ITSELF = re.compile(
    rf"\b(?:through|thru|until|till|during|for) (?:the )?{_HOL}|\b\d+ days of\b[^.;]{{0,30}}?{_HOL}|"
    rf"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day {_HOL}|\b{_HOL} week\b", re.I)
_NOT = re.compile(r"\b(?:not|except|exclud\w*|closed|no|unavailable|other than)\b", re.I)


def _day(name: str, year: int) -> date:
    n = name.lower().replace("’", "'")
    if "thanksgiving" in n:
        first = date(year, 11, 1)
        return first + timedelta(days=(3 - first.weekday()) % 7 + 21)        # the fourth Thursday
    if "eve" in n.split():
        return date(year, 12, 24 if "christmas" in n else 31)
    if n == "nye":
        return date(year, 12, 31)
    return date(year, 12, 25) if "mas" in n else date(year, 1, 1)


def end_of(title: str | None, summary: str | None, read: date, weekly: bool = False) -> date | None:
    """The last of the holidays the words tie the row to, each the first one not LOOKBACK_D before the read."""
    since, out = read - timedelta(days=LOOKBACK_D), []
    if weekly and not any(_ITSELF.search(t or "") for t in (title, summary)):
        return None
    for text in (title or "", summary or ""):
        for m in _TIED.finditer(text):
            if _NOT.search(re.split(r"[.;:!?()]", text[:m.start()])[-1]):
                continue
            for name in re.findall(_HOL, m.group(0), re.I):
                d = _day(name, since.year)
                out.append(d if d >= since else _day(name, since.year + 1))
    return max(out, default=None)


def _read_day(con, venue_id: str | None, at: str | None) -> date | None:
    from . import rolling, store
    return rolling.local_date(con, venue_id, at or store.now_iso())


def at_write(con, row: dict, fetched_at: str | None) -> None:
    if row.get("valid_to"):
        return
    read = _read_day(con, row.get("venue_id"), fetched_at)
    end = read and end_of(row.get("title"), row.get("summary"), read, bool(row.get("days")))
    if end and str(row.get("valid_from") or "") <= end.isoformat():
        row["valid_to"] = end.isoformat()


def plan(con) -> list[dict]:
    """Active rows with no end that the rule dates: {deal_id, title, end}. Reads only."""
    out = []
    for r in con.execute("SELECT deal_id, venue_id, title, summary, valid_from, last_checked, days FROM deals WHERE "
                         "status='active' AND valid_to IS NULL ORDER BY deal_id").fetchall():
        if not re.search(_HOL, f"{r['title']} {r['summary']}", re.I):
            continue
        read = _read_day(con, r["venue_id"], r["last_checked"])
        end = read and end_of(r["title"], r["summary"], read, r["days"] not in (None, "", "[]"))
        if end and str(r["valid_from"] or "") <= end.isoformat():
            out.append({"deal_id": r["deal_id"], "title": r["title"], "end": end.isoformat()})
    return out


def _set(con, did: str, end: str | None, why: str) -> None:
    from . import conditions, windows, writer
    windows.set_row(con, did, {"valid_to": end})
    conditions.write_conditions(con, did)
    writer.log_change(con, did, "backfilled", SOURCE, None, None, reason=why)


def apply(con, rows: list[dict], log: str) -> int:
    with open(log, "a") as fh:
        for x in rows:
            fh.write(json.dumps(x) + "\n")
            fh.flush()
            _set(con, x["deal_id"], x["end"], f"ends on the holiday it names: {x['end']}")
    con.commit()
    return len(rows)


def undo(con, log: str) -> int:
    n = 0
    for x in (json.loads(line) for line in open(log) if line.strip()):
        r = con.execute("SELECT valid_to FROM deals WHERE deal_id=?", (x["deal_id"],)).fetchone()
        if r and r[0] == x["end"]:
            _set(con, x["deal_id"], None, "holiday end undone")
            n += 1
    con.commit()
    return n


def add_parser(sub) -> None:
    p = sub.add_parser("holiday-end", help="(2026-12-22, atlas/holiday_end.py) stored rows tied to a named holiday with "
                                           "no end: end that day. Dry run by default; store only")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    p.add_argument("--log", help="JSONL of the rows changed (--apply writes it, --undo reads it)")


def cli(a) -> int:
    from . import store
    if (a.apply or a.undo) and not a.log:
        raise SystemExit("refused: --apply and --undo need --log")
    con = store.connect()
    if a.undo:
        print(json.dumps({"undone": undo(con, a.log)}))
        return 0
    rows = plan(con)
    if a.apply:
        print(json.dumps({"applied": apply(con, rows, a.log), "log": a.log}))
    else:
        print(json.dumps({"rows": len(rows), "would": rows}, indent=1))
    return 0
