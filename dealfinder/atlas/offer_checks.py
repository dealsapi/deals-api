"""Tier rule v10: four deterministic checks on a stored venue row (docs/DECISIONS.md 2026-11-25 "Onboarding's wrong
rows"). A blind read of 120 rows from the eight cities onboarded 2026-11-24 / 25 found 26 of 111 served rows wrong;
these checks take out the shapes that are cheap to recognise without a model. Each is pure, reads only the stored row,
its cited quote and the cited page's stored text, and has its own switch (ATLAS_<NAME>=0 turns it off; tiers.load then
serves the tier the row had without it, at once and without a re-tier).

    window_conflict   the row's own title states its clock times and the stored start is none of them ("Bar happy
                      hour 2-6pm" stored from 20:00), or the stored start is between 01:00 and 06:59 while its words
                      give only pm times ("8:00 pm - close" stored 02:00-06:00): the served window contradicts the
                      row's words, and which one is right is unknown.             ATLAS_WINDOW_CONFLICT
    not_here          the quote, or the page right around it, says the offer is not available at this store ("this
                      store is not yet ready for text ordering").                 ATLAS_NOT_HERE
    venue_closed      the cited page says the venue itself is closed for the season, for renovations or until
                      further notice ("juno is closed for the season. see you in spring 2027!").  ATLAS_VENUE_CLOSED
    other_city        (in tiers.site_identity) every page of the site we hold prints one street address, in a named
                      city that is not one of the venue's own place names, and neither the venue's street nor its
                      phone: the site is another place's (El Dorado's Scottsdale site for a Phoenix bar).
                                                                                  ATLAS_OTHER_CITY

The answer side (rank.meal_menu: meal-menu lines withheld from generic deal asks) is in rank.py."""
from __future__ import annotations

import os
import re
from datetime import datetime

CHECKS = ("window_conflict", "not_here", "venue_closed")     # tier reasons this module adds (other_city: site_contradicts)
SWITCH = {"window_conflict": "ATLAS_WINDOW_CONFLICT", "not_here": "ATLAS_NOT_HERE", "venue_closed": "ATLAS_VENUE_CLOSED",
          "other_city": "ATLAS_OTHER_CITY"}


def on(check: str) -> bool:
    """The check's switch: its ATLAS_<NAME> unset or anything but 0."""
    return os.environ.get(SWITCH[check], "1").strip() != "0"


# ---- window_conflict
WINDOW_SLACK_MIN = 60                      # a title time this close to the stored start agrees with it
# a clock time said as a START: not after "until", "till", "to", "through" or a range dash (those are ends)
# ("high noon" is a seltzer brand, not 12:00)
_CLOCK = re.compile(r"(?<![\d$£€.:/])(\d{1,2})(?::(\d{2}))?\s?(a\.?m\.?|p\.?m\.?)(?![a-z])|(?<!high )\b(noon|midnight)\b", re.I)
_END_BEFORE = re.compile(r"(?:\buntil|\btill|\btil|\bto|\bthrough|\bthru|\bbefore|\bby|[-–—])\s*$", re.I)
_PM = re.compile(r"\d\s?p\.?m\b|\bnoon\b", re.I)
_AM = re.compile(r"\d\s?a\.?m\b|\bmidnight\b|\bbreakfast\b|\bbrunch\b|\bmorning\b|\bearly\b|\bafter hours\b|"
                 r"\b(?:1|2|3|4)\s?(?::\d\d)?\s?(?:-|–|to)\s?(?:5|6|7|8)\s?(?::\d\d)?\s?a", re.I)


def title_starts(title: str) -> list[int]:
    """Minutes after midnight the title gives as a start: every range's start (rank.text_schedule, "3-6pm" -> 900)
    and every clock time not said as an end ("from 10pm", "at 9pm"; not "until 8pm")."""
    from . import rank
    # ("after 9.30pm": a dotted clock is a clock; it read as no start, and the title as naming only its other window)
    t = re.sub(r"(\d{1,2})\.(\d{2})(\s?[ap]\.?m)", r"\1:\2\3", str(title or ""), flags=re.I)
    out = [a for a, _b in rank.text_schedule(t)[1] if a is not None]
    for m in _CLOCK.finditer(t):
        if _END_BEFORE.search(t[max(0, m.start() - 8):m.start()]):
            continue
        v = rank._ts_min(m.group(1), m.group(2), m.group(3), m.group(4))
        if v is not None:
            out.append(v % 1440)
    return out


def window_conflict(row: dict, quote: str | None) -> str | None:
    """'title' / 'night' when the stored window contradicts the row's own words (module notes), else None. Pure."""
    from . import rank
    st = rank._hm(row.get("start_time"))
    if st is None:
        return None
    title = str(row.get("title") or "")
    starts = title_starts(title)
    if starts and not any(abs(((a - st + 720) % 1440) - 720) < WINDOW_SLACK_MIN for a in starts):
        return "title"
    words = f"{title} {quote or ''}"
    if 60 <= st < 7 * 60 and _PM.search(words) and not _AM.search(words):
        return "night"
    return None


# ---- the clock windows a quote states (discover.schedule_check keeps a quoted window as written)
def stated_windows(text: str) -> list[tuple[str, str | None]]:
    """The clock windows a text states with its meridiem written out: a range whose start or end carries am / pm
    ("3-6pm", "9pm-close", "8:00 pm - close"), or "from 10pm". A bare "11-noon", "starting at 10:30" or "4-7" is left
    out: times_from_text fills a missing meridiem with a guess (afternoon), and a repair must not rest on a guess."""
    from . import discover
    t = (text or "").replace("–", "-").replace("—", "-")
    t = re.sub(r"(\d{1,2})\.(\d{2})(\s?[ap]\.?m)", r"\1:\2\3", t, flags=re.I)
    out = []
    for m in discover._RANGE_RX.finditer(t):
        h1, m1, ap1, h2, m2, ap2, word = m.groups()
        if not (ap1 or ap2):
            continue
        for w in discover.times_from_text(m.group(0)):
            if w[0]:
                out.append(w)
    for m in discover._FROM_RX.finditer(t):
        if m.group(3):
            for w in discover.times_from_text(m.group(0)):
                if w[0]:
                    out.append(w)
    return list(dict.fromkeys(out))


# ---- not_here
NEAR_CHARS = 250                           # page text either side of the quote read for not_here
_NOT_HERE = re.compile(r"\b(?:this|our) (?:store|location|restaurant|branch) (?:is )?(?:not|isn'?t|is not) (?:yet )?"
                       r"(?:ready|available|participating|offering)\b|"
                       r"\bnot (?:yet )?(?:available|offered|valid) (?:at|in) (?:this|our) (?:store|location|restaurant|branch)\b|"
                       r"\bnot available at this (?:store|location|restaurant)\b|"
                       r"\bnon-?participating (?:store|location)\b")
# ("this location does not offer ..." was dropped after the fresh blind read: on a page of several locations it named
# another location, Tokyo Tuna's, not the venue's)


def not_here(text: str | None, quote: str | None) -> str | None:
    """The words saying the offer is not available at this store, in the quote or within NEAR_CHARS of it on the
    cited page's folded visible text, else None. Pure."""
    from . import discover, verify
    q = verify._fold(quote or "")
    m = _NOT_HERE.search(q)
    if m:
        return m.group(0)
    t = verify._fold(text or "")
    pos = discover._quote_pos(t, q) if t and q else None
    if not pos:
        return None
    m = _NOT_HERE.search(t[max(0, pos[0] - NEAR_CHARS):pos[1] + len(q) + NEAR_CHARS])
    return m.group(0) if m else None


# ---- venue_closed
# the venue itself closed for a season, a renovation or until further notice; a part of it ("biergarten closed for
# the season", "lunch temporarily closed", a "carmel, in - temporarily closed" branch label) is not the venue
_CLOSED = re.compile(r"\b(?:we(?:'re| are| have)(?: currently| now)?|(?:is|are|has been) (?:currently|now|temporarily))\s+"
                     r"(?:temporarily\s+)?closed\s+(?:for\s+(?:the\s+)?(?:season|winter|renovations?|repairs|remodel(?:ing)?)|"
                     r"until\s+(?:further notice|(?:the\s+)?spring|20\d\d))\b|"
                     r"\bclosed for the (?:season|winter)\b\W{0,4}(?:see you|we'?ll be back|we will be back|back in|"
                     r"reopening|reopens|we reopen)")
# (the part is the subject right before "is closed" / "closed": a venue's name or street often holds such a word,
# "sun cafe organics is currently closed", "1033 spring garden st juno is closed"; after the fresh blind read: a
# lounge's "ace café hours closed for the season" is its café's)
_PART_BEFORE = re.compile(r"\b(?:patio|rooftop|roof deck|deck|biergarten|beer garden|garden|terrace|courtyard|pool|"
                          r"kitchen|lunch|brunch|breakfast|dinner|dining room|location|cafe|café)s?(?:\s+(?:area|service|menu|hours))?"
                          r"(?:\s+(?:is|are))?\s*$")


def venue_closed(text: str | None) -> str | None:
    """The cited page's words saying the venue is closed (module notes), else None. Pure."""
    from . import verify
    t = verify._fold(text or "")
    for m in _CLOSED.finditer(t):
        if _PART_BEFORE.search(t[max(0, m.start() - 30):m.start()]):
            continue
        y = re.search(r"until\s+(20\d\d)\b", m.group(0))
        if y and int(y.group(1)) < datetime.now().year:
            continue                       # (review of #69) "closed until 2025": a closure that has ended
        return t[max(0, m.start() - 40):m.end()]
    return None


# ---- other_city (read by tiers.site_identity / classify)
_ST_TAIL = None


def address_city(t: str, printed: str) -> str | None:
    """The city a page prints right after a street address ("8708 e. mcdowell road scottsdale, az" -> "scottsdale"),
    else None (no "<city>, <state>" right after it)."""
    global _ST_TAIL
    from . import tiers
    if _ST_TAIL is None:
        _ST_TAIL = re.compile(r"\s*,?\s*(?:(?:suite|ste|unit|#)\s*[\w-]+\s*,?\s*)?([a-z][a-z .'-]{2,30}?)\s*,?\s*(?:"
                              + tiers._ST_ALT + r")\b")
    i = t.find(printed)
    if i < 0:
        return None
    m = _ST_TAIL.match(re.sub(r"[\s\x00-\x1f]+", " ", t[i + len(printed):i + len(printed) + 80]))   # (block marks: \x03)
    return m.group(1).strip() if m else None


_PLACE_TAIL = None


def address_place(t: str, printed: str) -> tuple[str, str] | None:
    """(city, state code) a page prints right after a street address ("358 sw bay blvd , newport, or" -> ("newport",
    "OR")), else None. (2026-12-04, board #102, read by tiers.site_places.) As address_city's pattern, but the state
    must start a word: address_city's lazy city stops early when a state code ends a city name ("philadelphia, pa"
    reads "philadelph" + "ia"); address_city is left as it is (rule v10's measured behaviour)."""
    global _PLACE_TAIL
    from . import tiers
    if _PLACE_TAIL is None:
        _PLACE_TAIL = re.compile(r"\s*,?\s*(?:(?:suite|ste|unit|#)\s*[\w-]+\s*,?\s*)?([a-z][a-z .'-]{2,30}?)\s*,?\s*\b("
                                 + tiers._ST_ALT + r")\b")
    i = t.find(printed)
    if i < 0:
        return None
    m = _PLACE_TAIL.match(re.sub(r"[\s\x00-\x1f]+", " ", t[i + len(printed):i + len(printed) + 80]))
    return (m.group(1).strip(), m.group(2).upper()) if m else None
