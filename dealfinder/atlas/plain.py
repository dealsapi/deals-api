"""Plain wording: how an answer says what it knows (owner, 2026-12-21; docs/DECISIONS.md "Plain wording").

  - The page states days and hours: they are said as they are ("on now until 4am, Sun-Thu 10pm-4am").
  - The page leaves something out: that is said once, as a fact ("Mon, hours not listed"), and never as "on now".
  - A specific known doubt stays, one a row: a dated menu, a holiday, hours that disagree.
  - No "not confirmed", no "check before you go": every row carries its source link.

Words only. when.status, when.hedged, when.listed_status, when.window, tier, trust, coverage and the ranking are what they
were, so an agent can still tell a stated row from a confirmed one. Nothing here says "confirmed" or "verified".

The measurement behind it (`jobs carried-recheck`, 1,778 random rows read again 2026-12-11 to 12-21): the days or hours
were wrong on 2.6% of rows with both in the quote and 3.8-5.3% of rows without; no old hedge marked rows that were
mostly wrong. ATLAS_PLAIN_WORDING=0 brings the old words back."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from ..switches import switch as _switch

SWITCH = "ATLAS_PLAIN_WORDING"


def on() -> bool:
    return _switch(SWITCH)


def pick(plain, old):
    """The plain words, or the old ones with the switch off."""
    return plain if on() else old


ELSEWHERE = "reported by another site"                      # was "reported, not confirmed"
OPEN_ENDED = "hours not fully listed"                       # a label: was "likely on now"
OTHER_HOURS = "the page also lists other hours"             # tiers.py schedule_conflict / day_heading_conflict
UNCLEAR = "hours unclear on the page"                       # a stored window that cannot be one ("Wed 11pm-6pm")
CONFLICT_REASONS = frozenset({"schedule_conflict", "day_heading_conflict"})

_ON = re.compile(r"(?:on (?:now|then)\b|ends in \d)")
_MISSING = re.compile(r"\b(?:hours|days|start|end|times) (?:and hours )?(?:not listed|vary|unclear)|\bbreakfast hours|"
                      r"\bbrunch hours|\blunch hours|\bdinner hours|\blate-night hours|\bmay not run\b|opening hours differ")
_HOLIDAY = re.compile(r"; may not run on [^;,]+")


def said_on(when: dict | None) -> bool:
    """The row's own words say it is on at the asked moment."""
    return bool(_ON.match(str((when or {}).get("text") or "")))


def stand(when: dict | None) -> str:
    """Where a served row stands, by what its words can claim: on | soon | later | other | maybe | conditional. `maybe`: it
    may be on, but its page leaves out the days or hours that would say so."""
    w = when or {}
    st = w.get("status")
    if said_on(w):
        return "on"
    if st == "conditional":
        return "conditional"
    real = w.get("listed_status") or st
    if real == "unconfirmed":
        real = {"now": "on_now", "later": "later_today"}.get(w.get("window"), "other_day")
    text = str(w.get("text") or "")
    if real == "other_day":
        return "other"
    if real not in ("starts_soon", "later_today") or _MISSING.search(text):
        return "maybe"
    return "soon" if real == "starts_soon" or text.startswith("starts at") else "later"


def odd_window(d: dict) -> bool:
    """A stored window that runs past midnight into the next day's business hours ("Wed 11pm-6pm"): a slip of the reading."""
    s, e = str(d.get("start_time") or "")[:5], str(d.get("end_time") or "")[:5]
    return bool(s and e) and "06:00" < e < s


def stated_text(said: str, d: dict, sched: str | None, days: str, price_only: bool) -> str:
    """`when.text` of a row whose page states the offer, from the ranker's own words (`said`): the days and hours plainly,
    then at most one doubt. `days`: its days in words. Pure."""
    if price_only and not sched:
        return "price as listed"
    if odd_window(d):
        return f"{days}, {UNCLEAR}"
    dated = bool(d.get("past_dated"))                       # (its label says "menu dated 2025": the row's one doubt)
    text = _HOLIDAY.sub("", said) if dated else said
    if sched and ";" not in sched and sched not in text and re.match(r"on now until|ends in \d", text):
        first, sep, rest = text.partition("; ")
        text = (f"on now, {sched}" if sched.endswith("all day") else f"{first}, {sched}") + sep + rest
    if CONFLICT_REASONS & set(str(d.get("tier_reasons") or "").split(",")) and not dated and not _MISSING.search(text):
        text += f"; {OTHER_HOURS}"
    return text


# ---------------------------------------------------------------- is the plainer wording right? (jobs refresh-status)

# a re-check's note that is about days or hours (row_check's reasons, and the first reader's one-liner)
_TIMES_NOTE = re.compile(
    r"\b(?:days?|hours?) do(?:es)? not match|\bhours_not_in|\b(?:days?|hours?|times?)\b[^.;|]{0,60}?\b(?:differs?|rather than|"
    r"instead|not just|now depend|omit)|\bpage (?:now )?(?:also )?(?:lists?|says?|gives?)\b[^.;|]{0,40}?\b(?:mon|tue|wed|thu|fri|"
    r"sat|sun|weekend|daily|every day)", re.I)
HOURS_REPORT_H = 26          # a morning's figure: the same span as the rest of refresh-status
HOURS_ALARM = 0.10           # said out loud in the report above this share of the random re-check, over 7 days


def times_note(*notes: str | None) -> bool:
    """Whether a failed re-check's notes are about the row's days or hours. Pure."""
    return bool(_TIMES_NOTE.search(" | ".join(str(n or "") for n in notes)))


def _window(terms: dict) -> tuple:
    days = terms.get("days")
    if isinstance(days, str):
        try:
            days = json.loads(days)
        except ValueError:
            days = None
    got = tuple(sorted({int(x) for x in days or []}))
    return (() if len(got) == 7 else got, str(terms.get("start_time") or "")[:5], str(terms.get("end_time") or "")[:5])


def hours_report(con, now: datetime | None = None) -> dict:
    """Of the rows an answer can call "on now" (served tier, stored days and hours), how many a re-read found wrong.
    No row served is logged (privacy), so this counts the rows that would be worded that way:
      random   the daily random re-check (`jobs carried-recheck`, 300 rows): {checked, wrong} in the last 26 h and 7 days;
               `wrong` = failed on its days or hours. The unbiased figure.
      reread   the morning's page reads in the last 26 h: rows read, and rows whose days or hours were rewritten (a page
               that changed counts too: the row was wrong until then).
      outcomes log_outcome answers `used: false` on such rows, 7 days.
    Reads only."""
    now = now or datetime.now(timezone.utc)
    day, week = ((now - timedelta(hours=h)).isoformat(timespec="seconds") for h in (HOURS_REPORT_H, 24 * 7))
    served = ("d.status='active' AND d.scope='venue' AND t.tier IN ('confirmed','stated') AND "
              "(d.start_time IS NOT NULL OR d.end_time IS NOT NULL)")
    out = {"random_26h": {"checked": 0, "wrong": 0}, "random_7d": {"checked": 0, "wrong": 0}}
    # (no join on the tier: a failed row may be held or retired by now, and must still count)
    for v, st, en in con.execute(
            "SELECT m.v, d.start_time, d.end_time FROM meta m JOIN deals d ON d.deal_id=substr(m.k, 15) "
            "WHERE m.k >= 'carried_check:' AND m.k < 'carried_check;' AND json_extract(m.v, '$.at') >= ?", (week,)):
        x = json.loads(v)
        if not (x["had_hours"] if "had_hours" in x else st or en):
            continue
        # (rows checked before 2026-12-22 carry no `times`: any failed term counts, which can only overstate)
        wrong = x.get("verdict") == "fail" and x.get("times", True)
        for k, since in (("random_26h", day), ("random_7d", week)):
            if x["at"] >= since:
                out[k]["checked"] += 1
                out[k]["wrong"] += bool(wrong)
    read = con.execute(f"SELECT COUNT(*) FROM deal_refresh r JOIN deals d USING(deal_id) JOIN deal_tier t USING(deal_id) "
                       f"WHERE {served} AND r.checked_at >= ?", (day,)).fetchone()[0]
    moved = set()
    for did, a, b in con.execute("SELECT old_deal_id, old_terms, new_terms FROM deal_change WHERE at >= ? AND "
                                 "status='rewritten' AND source='refresh'", (day,)):
        try:
            a, b = json.loads(a or "{}"), json.loads(b or "{}")
        except ValueError:
            continue
        if (a.get("start_time") or a.get("end_time")) and _window(a) != _window(b):
            moved.add(did)
    out["reread_26h"] = {"read": read, "changed": len(moved)}
    out["outcomes_7d"] = con.execute(
        "SELECT COUNT(*) FROM outcome_log o JOIN deals d USING(deal_id) WHERE o.used=0 AND o.at >= ? AND "
        "(d.start_time IS NOT NULL OR d.end_time IS NOT NULL)", (week,)).fetchone()[0]
    return out


def hours_line(r: dict) -> str:
    """One line of `jobs refresh-status`."""
    if not r or r.get("error"):
        return f"  hours said plainly: unavailable ({str((r or {}).get('error'))[:80]})"

    def share(x):
        n = x["checked"]
        return f"{x['wrong']} of {n} wrong" + (f" ({100 * x['wrong'] / n:.1f}%)" if n else "")
    wk, rr = r["random_7d"], r["reread_26h"]
    high = wk["checked"] >= 100 and wk["wrong"] / wk["checked"] > HOURS_ALARM
    return (f"  hours said plainly (rows with stated hours): random re-check {share(r['random_26h'])} in the last 26 h, "
            f"{share(wk)} over 7 days; page re-reads changed the days or hours of {rr['changed']} of {rr['read']} rows "
            f"read; {r['outcomes_7d']} reported wrong by users (7 days)"
            + (f". HIGH: over {HOURS_ALARM:.0%}, see docs/DECISIONS.md \"Plain wording\"" if high else ""))
