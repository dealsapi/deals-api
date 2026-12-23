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
import json
import re
from datetime import date, datetime, timedelta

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
                     r"(?:temporarily\s+)?closed\s+(?:for\s+(?:the\s+)?(?:20\d\d\s+)?(?:season|winter(?! (?:break|holidays?))|renovations?|repairs|remodel(?:ing)?)|"
                     r"until\s+(?:further notice|(?:the\s+)?spring|20\d\d))\b|"
                     r"\bclosed for (?:the )?(?:20\d\d )?(?:season|winter)\b\W{0,4}(?:see you|we'?ll be back|we will be back|back in|"
                     r"reopening|reopens|we reopen)")
# (the part is the subject right before "is closed" / "closed": a venue's name or street often holds such a word,
# "sun cafe organics is currently closed", "1033 spring garden st juno is closed"; after the fresh blind read: a
# lounge's "ace café hours closed for the season" is its café's)
_PART_BEFORE = re.compile(r"\b(?:(?:sister|next door)\b[^.!|]*|(?:patio|rooftop|roof deck|deck|biergarten|beer garden|garden|terrace|courtyard|pool|food truck|"
                          r"kitchen|lunch|brunch|breakfast|dinner|dining room|location|cafe|café|(?:coffee|tiki|ice cream) bar)s?"
                          r"(?:\s+(?:area|seating|service|menu|hours))?)"
                          r"(?:\s+(?:is|are))?\s*$")


# (2026-12-22) a notice with no subject of its own ("(closed for winter - reopening may 6)") may end a passage about the patio
_OUTDOORS = re.compile(r"\b(?:patio|rooftop|deck|biergarten|beer garden|terrace|courtyard|pool)")
_MONTHS = "janfebmaraprmayjunjulaugsepoctnovdec"
_BACK = re.compile(r"\b(?:see you|back|re-?open(?:s|ing)?|return(?:s|ing)?|until)\b[a-z ']{0,20}?\b(?:(jan|feb|mar|apr|may|jun|jul|aug|"
                   r"sep|oct|nov|dec)[a-z]*\b\.?(?: (\d{1,2})(?:st|nd|rd|th)?\b)?|spring)(?:,? (20\d\d))?\b")


def _notice(text: str | None) -> tuple[str, re.Match] | None:
    from . import verify
    t = verify._fold(text or "")
    for m in _CLOSED.finditer(t):
        if _PART_BEFORE.search(t[max(0, m.start() - 30):m.start()]):
            continue
        if "roof" in t[max(0, m.start() - 300):m.start()]:
            continue                       # (Cantina: "cantina hours ... roof hours closed for the season!")
        if m.group(0).startswith("closed") and _OUTDOORS.search(t[max(0, m.start() - 130):m.start()]):
            continue
        y = re.search(r"until\s+(20\d\d)\b", m.group(0))
        if y and int(y.group(1)) < datetime.now().year:
            continue                       # (review of #69) "closed until 2025": a closure that has ended
        return t, m
    return None


def venue_closed(text: str | None) -> str | None:
    """The cited page's words saying the venue is closed (module notes), else None. Pure."""
    n = _notice(text)
    return n[0][max(0, n[1].start() - 40):n[1].end()] if n else None


def closed_until(text: str | None, today: str) -> tuple[str, str] | None:
    """(last closed day, the page's words) of a venue its page says is closed now. The day before the return it gives
    ("see you april 2027"; spring is read as March 1); with no return given, 30 days from today, which the next read
    of the page renews. None once the return has passed: with no year, one more than 240 days off is last year's. Pure."""
    n = _notice(text)
    if not n:
        return None
    t, m = n
    if re.search(r"\b(?:remains?|(?:is|are) still) open\b", t[m.end():m.end() + 250]):
        return None                        # (Tomukun) its noodle bar is closed, its Korean BBQ next door is not
    b, now = _BACK.search(t, m.start(), m.end() + 90), date.fromisoformat(today[:10])
    if not b:
        return (now + timedelta(days=30)).isoformat(), t[m.start():m.end()]
    mon, day, year = b.groups()
    month = _MONTHS.index(mon) // 3 + 1 if mon else 3
    try:
        back = date(int(year or now.year), month, int(day or 1))
        if not year and back <= now:
            back = back.replace(year=now.year + 1)
            if (back - now).days > 240:
                return None
    except ValueError:
        return None
    return ((back - timedelta(days=1)).isoformat(), t[m.start():b.end()]) if back > now else None


# (2026-12-23) Pa'ina: "before we're officially closed! our last day of service will be saturday july 11th"
_GONE = re.compile(r"\b(?:our|the) (?:last|final) day (?:of (?:service|business|operations?)|open)\b|\bpermanently clos(?:ed|ing)\b|"
                   r"\bhas officially closed\b|\bofficially closed(?= (?:for business|(?:its|our) doors)|\W{1,3}our last day)|"
                   r"\bclos(?:e|ed|ing) (?:(?:its|our) doors|permanently|for good(?! friday))\b")
# a pause, a part or a branch of it, its history, a guest's words, hours: not this venue closing
_NOT_GONE = re.compile(r"\bseasons?\b|\bterm\b|\b(?:for|until|in|next|this|the) (?:spring|summer|winter|fall)\b|\bbreak\b|\bholidays?\b|\bfor (?:mon|tues|wednes|thurs|"
                       r"fri|satur|sun)day|\brenovat|\bremodel|\bwelcom\w+ (?:you|everyone) back\b|\bsee you (?:in|next|soon|again)\b|\bnow offer|\btakeout\b|"
                       r"\blocations?\b|\bupstairs\b|\bdeli\b|\bbrunch\b|\b(?:lunch|dinner|buffet|dining room|dine-?in|drive-?thr\w+|food truck|next door|sister|voting|"
                       r"bar area|store|road|rd|pre-?sale|registration|kitchen|patio)\b[^.!]{0,30}\bclos|\bclos\w+ (?:permanently )?(?:our|the|its) (?!doors|\w* ?(?:shop|restaurant|pub|bar|cafe|business)\b)\w+|"
                       r"\bre-?(?:open|built|born)|\bback open\b|\buntil\b|\byears (?:later|after)\b|\bused to\b|\bthought\b|\breviews?\b|\bearl(?:y|ier|iest)\b|"
                       r"\b(?:covid|pandemic|fire|floods?)\b|\bin (?:1[89]\d\d|20[01]\d)\b|\bthey\b|\bgoing to close\b|\b(?:not|isn't) the end\b|"
                       r"\bmight be\b|\b(?:for|next) (?:renov|repair)|\broundup\b")
_DAY = re.compile(r"\b(jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)(?:uary|ruary|ch|il|ust|tember|ober|ember)?\.? "
                  r"(\d{1,2})(?: ?(?:st|nd|rd|th))?\b(?:,? (20\d\d))?")


def closed_for_good(text: str | None, today: str) -> str | None:
    """The page's words saying the venue has closed for good, else None: also while the last day it gives is still
    ahead (a day with no year is ahead when it comes within 90 days), or when it only says it will. Pure."""
    from . import verify
    t, now = verify._fold(text or ""), date.fromisoformat(today[:10])
    for m in _GONE.finditer(t):
        if _NOT_GONE.search(t[max(0, m.start() - 120):m.end() + 120]):
            continue
        d = _DAY.search(t, max(0, m.start() - 60), m.end() + 90)
        if d:
            try:
                day = date(int(d.group(3) or now.year), _MONTHS.index(d.group(1)[:3]) // 3 + 1, int(d.group(2)))
            except ValueError:
                continue
            if not d.group(3) and day < now and (day.replace(day=min(day.day, 28), year=now.year + 1) - now).days <= 90:
                continue
            if day >= now and (d.group(3) or (day - now).days <= 90):
                continue
        elif not re.search(r"closed\b", m.group(0)):
            continue
        return t[max(0, m.start() - 40):max(m.end(), d.end() if d else 0)]
    return None


def closed_sites(con, today: str) -> dict:
    """`jobs closed-sites`: the closed list search obeys (meta `closed:`) against the newest stored text of every venue's
    pages. A venue whose own site says it closed for good goes on it, not on a site of several branches (Verve: "spring
    street [permanently closed]" on every branch's page) nor from an article. It comes off once the quoted words are no
    longer on that page (never by the date rule: "april 26" with no year would read as ahead again next February). Rows
    made by hand stay. No fetch, no model. Commits.
    (2026-12-23) A closure for a season, repairs or given dates (venues.closure_from_page) goes the same way into meta
    `closure:` and holds the deals until its end: the site screen stored it, but no refresh of a site with deals did. It never ends early:
    a notice is often only reworded ("closed now through jan 6")."""
    from . import discover, lineage, store, venues, verify
    shut = {}

    def one_place(url):
        return len(con.execute("SELECT 1 FROM venues WHERE website LIKE ? LIMIT 2", (f"%{verify.host_of(url).removeprefix('www.')}%",)).fetchall()) < 2
    listed = {r["k"][7:]: json.loads(r["v"]) for r in store.meta_prefix(con, "closed:").fetchall() if r["v"].startswith("{")}
    pages, add, lift = 0, {}, []             # (written at the end: the store's lock is not held over the scan)
    for r in con.execute("SELECT url, owner, hash, max(read_at) AS at FROM page_read WHERE owner IS NOT NULL GROUP BY url, owner").fetchall():
        old, text = listed.get(r["owner"]), lineage.snapshot_text(con, r["hash"])
        if not text:
            continue
        pages += 1
        c = venues.closure_from_page(text, r["at"][:10]) if "closed" in text.lower() else None   # (30 days from the read, not from today)
        if c and c[1] >= today and (r["owner"] not in shut or c[1] > shut[r["owner"]][1]) and one_place(r["url"]):
            shut[r["owner"]] = (*c, r["url"])
        if old:
            if old.get("src") == "site" and old.get("url") == r["url"] and old["quote"] not in verify._fold(text):
                lift.append(r["owner"])     # (and listed again below when the notice was only reworded)
            else:
                continue
        q = None if r["owner"] in add or re.search(r"/(?:articles?|blog|news|press)/", r["url"]) else closed_for_good(text, today)
        if q and one_place(r["url"]):
            add[r["owner"]] = {"permanent": True, "quote": q[:200], "src": "site", "url": r["url"], "at": store.now_iso()}
    con.executemany("DELETE FROM meta WHERE k=?", [("closed:" + v,) for v in lift])
    con.executemany("INSERT OR IGNORE INTO meta VALUES (?,?)", [("closed:" + v, json.dumps(d)) for v, d in add.items()])
    held = {v: n for v, c in shut.items() for n in [discover.store_closure(con, v, c, today)] if n}
    for v in {r["k"][8:] for r in store.meta_prefix(con, "closure:").fetchall()} - shut.keys():
        discover.apply_closure(con, v, today)       # (one that begins today; one that is over goes)
    con.commit()
    return {"pages": pages, "closures": len(shut), "held": held, "added": {v: d["quote"] for v, d in add.items()}, "lifted": lift}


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
