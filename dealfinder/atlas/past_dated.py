"""Rows whose own source is dated in the past (2026-12-21; docs/DECISIONS.md "Three classes of bad answer").

Vin de Syrah (San Diego) led a December 2026 happy-hour ask from "Happy-Hour-Syrah-Menu-2025-v4.pdf". This module says
which served rows rest on a source that dates ITSELF in the past, from what the store holds: the row's words, its quote
and the URL of the page it cites. One of two outcomes (`judge`):

  over   the row's own words say it has ended ("exp 5/31/25"), or that the only page behind it is an old one-off
         publication (a 2013 post, a 2017 review, a 2022 calendar) and neither its title nor its quote states a recurrence.
         Not served.
  dated  the menu file it cites is dated in a past year or a past season (in its file name, or as the reader of the page
         noted: "the menu is labelled 2024"), or the page is an event's own page whose dates are all past. Still served, never
         as current: tier `stated` at most, after the current rows of its group, labelled "menu dated 2025".

A dated menu is NOT hidden: most venues keep using the file they named "Happy-Hour-2025.pdf" (docs/DECISIONS.md has the
sample), so hiding would lose good rows.

What is not evidence, on purpose: a copyright year, a wine vintage, a year the place opened, a blog post or upload folder
date (/2025/08/), the dates of other entries on the page, and the year in an HTML page's address (/menu-2022 is a
permalink whose text is kept up to date: two of 14 in the store print "2026"). A row with a stated end still ahead, or
whose words or file name also carry the current year or a later one, is never judged; nor is a year that ended under
MIN_AGE_D days ago (else every "2026" menu would turn old overnight on New Year's Day).

Derived at read time (tiers.load); nothing is written, nothing waits for a person. ATLAS_PAST_DATED=0 turns it off."""
from __future__ import annotations

import functools
import re
from datetime import date, timedelta
from urllib.parse import unquote, urlsplit

from ..switches import switch as _switch

SWITCH = "ATLAS_PAST_DATED"
OVER, DATED = "past_over", "past_dated"            # the tier reasons
EVENT_PAGE = "event page"
MIN_AGE_D = 180          # a year ends on Dec 31: a "2026" menu is not called old on Jan 1, 2027, but from the end of June

_MON = r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)[a-z]*\.?"
_M3 = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_YEAR = re.compile(r"(?<!\d)(20[12]\d)(?!\d)")
# "exp 5/31/25", "valid through 12/31/2025", "ends Dec 5, 2025": an END. ("valid 12/01/25 to 12/31/26" states a start:
# any later date in the same words wins)
_END = re.compile(
    r"\b(?:exp(?:ire[sd]?|iration)?|valid (?:through|thru|until|till|to)|good (?:through|thru|until|till)|ends?|ended|"
    r"through|thru|until|till)\b[\s.,:;]{0,4}(?:(?:on|date)[\s.,:]{1,3})?"
    rf"(?:(?P<mon>{_MON})\s*(?:(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?)?,?\s*(?P<y1>20\d\d)|"
    r"(?P<m2>\d{1,2})/(?P<d2>\d{1,2})/(?P<y2>20\d\d|\d\d))(?!\d)", re.I)
_ANY_DATE = re.compile(r"(?<![\d/$.])(\d{1,2})/(\d{1,2})/(20\d\d|\d\d)(?![\d/])")
# the page reader's own note of what the source is ("the page is a 2022 calendar", "per a post dated 2013-10-13")
_ONEOFF = r"(?:archive post|post|review(?:er)?|calendar|archive)"
_DOC = rf"(?:{_ONEOFF}|(?:menu|drinks?|price|specials?|food)? ?(?:menu|pdf|file|sheet|card|flyer)|events? page|event|page|listing)"
_WHEN = rf"(?:(?:{_MON}|q[1-4])\s*(?:\d{{1,2}},?\s*)?)?(20[12]\d)(?:[-/]\d{{1,2}}){{0,2}}"
_NOTE = re.compile(
    rf"\b{_WHEN}(?:[- ](?:named|dated))?\s+(?:(?!copyright|upload|and\b|to\b|through\b)[a-z'-]+\s+){{0,2}}?(?P<n1>{_DOC})s?\b|"
    rf"\b(?P<n2>{_DOC})s?\b(?:(?!copyright|upload|since|until|through)[^.;()\d]){{0,30}}?\b(?:dated|labell?ed|named|marked(?: as)?(?: new)?(?: for)?|"
    rf"last updated(?: in)?|from)\s+{_WHEN}", re.I)
_DOC_FILE = re.compile(r"\.(?:pdf|jpe?g|png|webp|docx?)$", re.I)
_MDY = re.compile(r"(?<!\d)(\d{1,2})[._-](\d{1,2})[._-](20[12]\d|[12]\d)(?!\d)")
_SEASON = re.compile(r"(?<![a-z])(spring|summer|fall|autumn|winter)[ _.-]{0,3}(?:[a-z]+[ _.-]{1,3}){0,3}(20[12]\d|2\d)(?!\d)|"
                     r"(?<!\d)(20[12]\d)[ _.-]{0,3}(spring|summer|fall|autumn|winter)(?![a-z])", re.I)
# the last day a season's menu is taken as current: a month past the season, so a menu still up is not called old early
_SEASON_END = {"spring": (6, 30), "summer": (9, 30), "fall": (12, 31), "autumn": (12, 31), "winter": (3, 31)}
_EVENT_PATH = re.compile(r"/(?:events?|happenings|calendar)/(20[12]\d)/(\d{1,2})/(\d{1,2})(?=/|[a-z])", re.I)
_UPLOAD = re.compile(r"/(20[12]\d)/(?:0?[1-9]|1[0-2])/")


def on() -> bool:
    return _switch(SWITCH)


def _y(s: str) -> int:
    return int(s) if len(s) == 4 else 2000 + int(s)


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def day(now: str | None) -> date:
    """The date of an ISO time ('' or None: today)."""
    try:
        return date.fromisoformat(str(now)[:10])
    except ValueError:
        return date.today()


def _current(y: int, today: date) -> bool:
    """A source dated only by this year may still be the current one: the year ended under MIN_AGE_D days ago, or not yet."""
    return date(y, 12, 31) + timedelta(days=MIN_AGE_D) >= today


def _ended(words: str, today: date) -> str | None:
    """The words of a stated end that has passed, when no date in them is today or later."""
    last, said = None, None
    for m in _END.finditer(words):
        if m["mon"]:
            mo = _M3.index(m["mon"].lower()[:3]) + 1
            d = _date(_y(m["y1"]), mo, int(m["d1"])) if m["d1"] else _date(_y(m["y1"]) + mo // 12, mo % 12 + 1, 1)
        else:
            d = _date(_y(m["y2"]), int(m["m2"]), int(m["d2"]))
        if d and (last is None or d > last):
            last, said = d, m.group(0)
    if last is None or last >= today:
        return None
    if any((d := _date(_y(y), int(mo), int(dd))) and d >= today for mo, dd, y in _ANY_DATE.findall(words)):
        return None
    return None if any(int(y) > last.year for y in _YEAR.findall(words)) else said


def file_date(url: str | None, today: date) -> str | None:
    """"2025" / "summer 2026": the past year or season a menu FILE is named for; None for an HTML page, a file that
    also names a current year (_current), or one uploaded in one (/2026/10/)."""
    path = unquote(urlsplit(str(url or "")).path)
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if not _DOC_FILE.search(name) or any(_current(int(y), today) for y in _UPLOAD.findall(path)):
        return None
    stem = _DOC_FILE.sub("", name)
    m = _SEASON.search(stem)
    if m:
        season, y = (m[1] or m[4]).lower(), _y(m[2] or m[3])
        mo, dd = _SEASON_END[season]
        end = _date(y + (1 if season == "winter" else 0), mo, dd)
        if end and end < today:
            return f"{season} {y}"
    years = [int(y) for y in _YEAR.findall(stem)]
    years += [_y(y) for mo, dd, y in _MDY.findall(stem) if 1 <= int(mo) <= 12 and 1 <= int(dd) <= 31]
    return str(max(years)) if years and not _current(max(years), today) else None


@functools.lru_cache(maxsize=100_000)
def judge(title: str, summary: str, quote: str, url: str, valid_to: str, today: date) -> tuple[str, str] | None:
    """(OVER | DATED, what is said: "menu dated 2025") for one row, None when nothing dates it in the past. Pure."""
    if valid_to and valid_to[:10] >= today.isoformat():
        return None
    from . import dated
    note = f"{title}. {summary}"
    words = f"{note} {quote}"
    end = _ended(words, today)
    if end:
        return OVER, f"ended: {end}"
    if not any(_current(int(y), today) for y in _YEAR.findall(note)):
        for m in _NOTE.finditer(note):
            y = m.group(1) or m.group(4)
            noun = (m["n1"] or m["n2"]).lower().strip()
            if re.fullmatch(_ONEOFF, noun) and not dated.RECUR.search(f"{title}. {quote}"):
                return OVER, f"from a {y} {noun}"
            kind = "menu" if re.search(r"menu|pdf|file|sheet|card|flyer", noun) else "page"
            return DATED, f"{kind} dated {y}"
    f = file_date(url, today)
    if f:
        return DATED, f"menu dated {f}"
    m = _EVENT_PATH.search(urlsplit(url).path)
    if m and not _current(int(m[1]), today):
        return DATED, f"{EVENT_PAGE} dated {m[1]}"      # (of_rows then reads the page's own dates)
    return None


def _runs_out(con, url: str, today: date) -> bool:
    """The event's page, as last read, prints no date of a current year: a repeating event keeps the address of its
    first date (/events/2020/7/12/daily-specials prints "January 1, 2026 ... January 2, 2028": 13 of the 18 rows on
    such addresses). No stored text: False, the address alone is not enough."""
    from . import page_store
    try:
        got = page_store.newest(con, url)
    except Exception:  # noqa: BLE001  (a store without the page tables)
        return False
    text = re.sub(r"(?:©|\(c\)|copyright)[\s\d,-]*", " ", got[0], flags=re.I) if got else ""
    return bool(text) and not any(_current(int(y), today) for y in _YEAR.findall(text))


def of_rows(con, deal_ids: list[str], today: date | None = None, force: bool = False) -> dict[str, tuple[str, str]]:
    """{deal_id: (OVER | DATED, what)} of the given active venue rows, judged on the page each cites (tiers.cited). An
    owner `restore` lifts it, as it does own_source's hold. {} with the switch off (force: judged anyway). Reads only."""
    if not (on() or force) or not deal_ids:
        return {}
    from . import doubt, tiers
    today = today or date.today()
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        # only rows with something that looks like a date in their words or a cited address are read
        rows = {r[0]: r for r in con.execute(
            f"SELECT deal_id, title, summary, valid_to FROM deals d WHERE deal_id IN ({marks}) AND status='active' AND "
            f"scope='venue' AND (title GLOB '*20[12][0-9]*' OR summary GLOB '*20[12][0-9]*' OR title GLOB '*/[0-9]*/*' "
            f"OR summary GLOB '*/[0-9]*/*' OR EXISTS (SELECT 1 FROM evidence e WHERE e.deal_id=d.deal_id AND "
            f"(e.url GLOB '*20[12][0-9]*' OR e.url GLOB '*[0-9][._-][12][0-9]*' OR "
            f"e.url LIKE '%spring%' OR e.url LIKE '%summer%' OR e.url LIKE '%fall%' OR e.url LIKE '%winter%' OR "
            f"e.url LIKE '%autumn%' OR e.quote GLOB '*20[12][0-9]*' OR e.quote GLOB '*/[0-9]*/*')))", chunk)}
        if not rows:
            continue
        ev: dict[str, list] = {}
        ids = list(rows)
        for did, url, kind, quote, pc, at in con.execute(
                f"SELECT deal_id, url, kind, quote, page_confirmed, checked_at FROM evidence WHERE deal_id IN "
                f"({','.join('?' * len(ids))})", ids):
            ev.setdefault(did, []).append({"url": url, "kind": kind, "quote": quote, "page_confirmed": pc, "checked_at": at})
        for did, (_, title, summary, vto) in rows.items():
            e = tiers.cited(ev.get(did) or [])
            if e is None:
                continue
            got = judge(str(title or ""), str(summary or ""), str(e.get("quote") or ""), str(e.get("url") or ""),
                        str(vto or ""), today)
            if got and got[1].startswith(EVENT_PAGE) and not _runs_out(con, str(e.get("url") or ""), today):
                continue
            if got:
                out[did] = got
    for did in doubt._restored_after(con, list(out)) if out else ():
        out.pop(did, None)
    return out
