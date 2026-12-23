"""Named spots (malls, clubs, parks, venues ...), street addresses and crossings, placed offline.

osm_build.py writes them from the US OpenStreetMap file into the table `spot` of the local extract, and
public._head_in_city reads them for "X, City, ST". Nothing is sent anywhere and nothing typed is stored. The rule for
every answer: a wrong place is worse than none, so readings of the words that lie apart are no answer (_one).
Standard library only at import: osm_build runs in the pyosmium side environment (docs/DECISIONS.md "Named spots").
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import unicodedata
from functools import lru_cache

from . import places, zcta

# What people name as "near X": the OSM tags whose named objects are kept (True: any value).
KINDS = {
    "shop": {"mall"}, "landuse": {"retail"}, "place": {"suburb", "neighbourhood", "quarter", "square"},
    "leisure": {"golf_course", "park", "stadium", "sports_centre", "marina", "garden", "nature_reserve", "water_park",
                "resort"},
    "tourism": {"attraction", "museum", "zoo", "theme_park", "aquarium", "gallery", "hotel"},
    "amenity": {"theatre", "university", "college", "hospital", "arts_centre", "conference_centre", "exhibition_centre",
                "events_venue", "music_venue", "marketplace", "casino", "ferry_terminal"},
    "aeroway": {"aerodrome"}, "railway": {"station"}, "public_transport": {"station"}, "natural": {"beach"},
    "man_made": {"pier"}, "historic": {"monument"}, "club": True,
}
NAMES = ("name", "alt_name", "short_name", "official_name", "old_name", "iata")     # ("JFK", "LAX")
SCHEMA = ("CREATE TABLE spot (k TEXT, n INTEGER, lat INTEGER, lon INTEGER, name TEXT, city TEXT, known INTEGER, "
          "PRIMARY KEY (k, n, lat, lon)) WITHOUT ROWID")
# a row is a named spot (n = -1, k = key(name), city = HOTEL for a hotel, known = it has a Wikidata entry) or one
# address per block of a street (n = the house number's hundred, k = the street's name without direction and type,
# name = its direction and type, city = the town the address names); lat and lon in 1/10,000 degree (11 m)
UNIT = 10_000
HOTEL = "hotel"
SAME_M = 1000                 # readings of the same words this close together are one place
BLOCK_M = 500                 # ... and of one address
HYPHENED, MAX_BLOCK = 10 ** 5, 10 ** 6
CORNER_M = 250                # two streets with addresses this close to each other cross there
_SPELL = {"theatre": "theater", "centre": "center"}
_DIRS = {"north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw",
         "southeast": "se", "southwest": "sw"}
_TYPES = {"street": "st", "avenue": "ave", "av": "ave", "boulevard": "blvd", "road": "rd", "drive": "dr", "place": "pl",
          "court": "ct", "lane": "ln", "highway": "hwy", "parkway": "pkwy", "square": "sq", "terrace": "ter",
          "circle": "cir", "trail": "trl", "way": "way", "plaza": "plz"}
_ORDINAL = dict(zip("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(),
                    "1st 2nd 3rd 4th 5th 6th 7th 8th 9th 10th 11th 12th".split()))
_D, _T = set(_DIRS.values()), set(_TYPES.values())
_NUMBER = re.compile(r"\s*(\d+)(-\d+)?[a-z]?\s+(?=\S)", re.I)
_UNIT_TAIL = re.compile(r"\s+(?:(?:suite|ste|unit|apt|floor|fl|room|rm)\b\.?|#).*$", re.I)


def key(name: str | None) -> str:
    """How a spot's name is compared: places.norm, "&" as "and", one spelling, no leading "the", and no closing
    "mall" / "shopping center" when two words are left without it. Pure."""
    ws = [_SPELL.get(w, w) for w in places.norm(str(name or "").replace("&", " and ")).split()]
    ws = ws[1:] if ws[:1] == ["the"] and len(ws) > 1 else ws
    for tail in (["shopping", "center"], ["shopping", "mall"], ["mall"]):
        if len(ws) >= 2 + len(tail) and ws[-len(tail):] == tail:
            return " ".join(ws[:-len(tail)])
    return " ".join(ws)


@lru_cache(maxsize=100_000)          # (the build asks for the same streets 37 million times)
def street(text: str | None) -> tuple[str, str, str]:
    """(direction, name, type) of a street, in one spelling: "East Skyline Drive" -> ("e", "skyline", "dr"). Pure."""
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    ws = re.sub(r"[^a-z0-9]+", " ", re.sub(r"['.]", "", t)).split()
    ws = [_DIRS.get(w) or _ORDINAL.get(w) or w for w in ws]
    d = kind = ""
    if len(ws) > 1 and ws[-1] in _D:
        d = ws.pop()
    if len(ws) > 1 and _TYPES.get(ws[-1], ws[-1]) in _T:
        kind = _TYPES.get(ws[-1], ws[-1])
        ws.pop()
    if len(ws) > 1 and ws[0] in _D:
        d = ws.pop(0)
    return d, " ".join("saint" if w == "st" else w for w in ws), kind


def block(number: str) -> int | None:
    """The hundred of a house number ("2905" -> 29). A Queens number "90-15" is block 90 of a count of its own, never
    the 9015 of another street of that name. None when it is no number. Pure."""
    m = re.match(r"(\d+)(-\d+)?", number or "")
    if not m:
        return None
    return HYPHENED + int(m.group(1)) if m.group(2) and len(m.group(1)) <= 3 else int(m.group(1)) // 100


def is_named(tags: dict) -> bool:
    return bool(tags.get("name")) and any(tags.get(k) and (v is True or tags[k] in v) for k, v in KINDS.items())


def spot_rows(tags: dict, lat: float, lon: float) -> list[tuple]:
    """The `spot` rows of one OSM object: its names when it is a kind people name, and its address. Pure."""
    at = (round(lat * UNIT), round(lon * UNIT))
    out = []
    if is_named(tags):
        names = {key(x) for t in NAMES for x in (tags.get(t) or "").split(";")} - {""}
        hotel = HOTEL if tags.get("tourism") == "hotel" else None
        out += [(k, -1, *at, tags["name"], hotel, int("wikidata" in tags)) for k in names]
    n = block(tags.get("addr:housenumber", ""))
    if n is not None and tags.get("addr:street"):
        d, name, kind = street(tags["addr:street"])
        if name:
            out.append((name, n, *at, f"{d}|{kind}", places.norm(tags.get("addr:city")) or None, 0))
    return out


# ------------------------------------------------------------------------------------------------------- the ask
def _file() -> str:
    from . import venues as V
    return os.environ.get("ATLAS_OSM_SPOTS") or V.EXTRACT


def _m(a: tuple, b: tuple) -> float:
    return places.km(a[0], a[1], b[0], b[1]) * 1000


def _own(pts: list[tuple], p: dict) -> list[tuple]:
    """Those inside the city's own radius when there are any, else all."""
    return [x for x in pts if places.km(p["lat"], p["lon"], x[0], x[1]) <= p["r_km"]] or pts


def _one(pts: list[tuple], p: dict, within: int = SAME_M) -> tuple | None:
    """The one place a list of readings (lat, lon, ...) means, or None: the _own ones, and only when they all lie `within` metres of the middle one."""
    own = _own(pts, p)
    if not own:
        return None
    mid = (sorted(x[0] for x in own)[len(own) // 2], sorted(x[1] for x in own)[len(own) // 2])
    best = min(own, key=lambda x: _m(x, mid))
    return best if all(_m(x, best) <= within for x in own) else None


def _rows(con, k: str, lo: int, hi: int, p: dict) -> list[tuple]:
    """(lat, lon, name, city, known, n) of the rows of key k with lo <= n <= hi within the city's reach."""
    dlat = places.reach_km(p) / 111.0
    dlon = dlat / max(0.2, math.cos(math.radians(p["lat"])))
    got = con.execute("SELECT lat, lon, name, city, known, n FROM spot WHERE k=? AND n BETWEEN ? AND ? AND lat BETWEEN "
                      "? AND ? AND lon BETWEEN ? AND ?",
                      (k, lo, hi, round((p["lat"] - dlat) * UNIT), round((p["lat"] + dlat) * UNIT),
                       round((p["lon"] - dlon) * UNIT), round((p["lon"] + dlon) * UNIT))).fetchall()
    return [(r[0] / UNIT, r[1] / UNIT, *r[2:]) for r in got]


def _street_rows(con, text: str, p: dict) -> list[tuple]:
    """The address rows of the street the words name. A direction or type the words give must be the row's; a row
    without one counts only when no row has it."""
    d, name, kind = street(text)
    out = _rows(con, name, 0, MAX_BLOCK, p) if name else []
    for want, i in ((d, 0), (kind, 2)):
        if want:
            same = [r for r in out if r[2].partition("|")[i] == want]
            out = same or [r for r in out if not r[2].partition("|")[i]]
    # another town's street of that name counts only when this city has none (a row may name no town: it stays)
    mine = places.norm(p["name"])
    return [r for r in out if r[3] in (None, mine)] if any(r[3] == mine for r in out) else out


def _named(con, text: str, p: dict) -> tuple | None:
    k, city = key(text), " " + places.norm(p["name"])
    for q in dict.fromkeys((k, k.removesuffix(city), key(places.bare(text)), k + " in" + city, k + city)):
        got = _rows(con, q, -1, -1, p)
        if q == k + city:                        # "SeaWorld" is SeaWorld San Diego; a hotel chain's house is not the chain
            got = [r for r in got if r[3] != HOTEL]
        hit = _one([r for r in got if r[4]] or got, p)
        if hit and (hit[4] or not (_chain(con, q, hit) or _nearer(con, q, hit, p))):
            return hit[0], hit[1], hit[2]
    return None


def _town(text: str, p: dict) -> bool:
    """Are the words a town or neighbourhood in or around the city? "Scottsdale, Phoenix" is not Scottsdale Airport."""
    return any(places.km(p["lat"], p["lon"], r["lat"], r["lon"]) <= places.TOWN_NEAR_KM
               for r in places.readings(places.bare(text)) if r["sure"])


def _longer(con, text: str, p: dict) -> tuple | None:
    """The spot whose name starts with the words, two or more of them ("Lincoln Center" for the Performing Arts): only when
    all such names lie in one place, and one is known, or three say so ("Ferry Building Gate B"), or the words are a street
    it stands on ("Arthur Avenue Market"); a lone "Oak Grove Park" is not Oak Grove. The label is the map's own name."""
    k = key(places.bare(text))
    if " " not in k or places.plain(k) or _rows(con, k, -1, -1, p) or _town(text, p):      # (two of that very name: no tie-break)
        return None
    got = [(r[0] / UNIT, r[1] / UNIT, *r[2:]) for r in con.execute(
        "SELECT lat, lon, name, known FROM spot WHERE k > ? AND k < ? AND n=-1 AND city IS NOT ?", (k + " ", k + "!", HOTEL))]
    got = [r for r in got if places.km(p["lat"], p["lon"], r[0], r[1]) <= places.reach_km(p)]
    sure = len(got) >= 3 or any(r[3] for r in got) or re.search(r" (?:avenue|boulevard|street)$", k)
    hit = _one(got, p) if sure else None
    return hit and (*hit[:2], min((r[2] for r in got), key=len))


FEW_AIRPORTS = 20            # words more airports' names than this hold say nothing of one


@lru_cache(maxsize=2)
def _airports(file: str) -> list[tuple]:
    con = sqlite3.connect(f"file:{file}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT k, lat, lon, name FROM spot WHERE n=-1 AND known AND city IS NULL AND name LIKE "
                           "'%Airport'").fetchall()
        coded = {r[1:3] for r in rows if len(r[0]) == 3}              # those with a code
        return [(set(k.split()), la / UNIT, lo / UNIT, name, (la, lo) in coded) for k, la, lo, name in rows]
    finally:
        con.close()


def _airport(text: str, p: dict) -> tuple | None:
    """The city's airport by its code or any words of its name: "SFO", "Sky Harbor", "Tucson airport" (the city p is always given)."""
    ws = set(key(places.bare(text)).split())
    own = ws - {"airport", "international"}
    named = [a for a in _airports(_file()) if own <= a[0] and (own != ws or a[4])]
    if not own or (own == ws and (own <= set(places.norm(p["name"]).split()) or len(named) > FEW_AIRPORTS or not named or _town(text, p))):
        return None                              # ("Executive", with no "airport", names none)
    got = [a[1:4] for a in named if places.km(p["lat"], p["lon"], *a[1:3]) <= places.reach_km(p)]
    return _one(got, p, 2 * SAME_M)


def _chain(con, k: str, hit: tuple) -> bool:
    """A hotel whose name other hotels carry too, anywhere: "Marriott" names a brand, not one of its houses."""
    return hit[3] == HOTEL and any(_m((la / UNIT, lo / UNIT), hit) > SAME_M for la, lo in con.execute(
        "SELECT lat, lon FROM spot WHERE k=? AND n=-1 AND city=?", (k, HOTEL)))


def _nearer(con, k: str, hit: tuple, p: dict) -> bool:
    """A spot whose longer name starts with the same words lies elsewhere and nearer to the centre, so the words may
    mean that one ("Crossroads" is a shopping strip 12 miles out, and the Crossroads district downtown)."""
    mid = (p["lat"], p["lon"])
    return any(_m(x, mid) < _m(hit, mid) and _m(x, hit) > SAME_M for x in (
        (la / UNIT, lo / UNIT) for la, lo in con.execute(
            "SELECT lat, lon FROM spot WHERE k > ? AND k < ? AND n=-1", (k + " ", k + "!"))))


def _address(con, text: str, p: dict, zip5: str | None = None) -> tuple | None:
    m = _NUMBER.match(text)
    if not m:
        return None
    n, words = block(m.group(1) + (m.group(2) or "")), _UNIT_TAIL.sub("", text[m.end():])
    rows = [r for r in _street_rows(con, words, p)
            if abs(r[5] - n) <= 1 and (not zip5 or zcta.near_zip(zip5, r[0], r[1]) is not False)]
    # with no direction typed, "Pine St" is the one without: E Pine St is another street
    if not street(words)[0]:
        rows = _own(rows, p)
        rows = [r for r in rows if r[2].startswith("|")] or rows
    # the block itself; else the middle of the blocks on both sides, when they are neighbours on the ground
    hit = _one([r for r in rows if r[5] == n], p, BLOCK_M)
    if hit is None and not any(r[5] == n for r in rows):
        a, b = (_one([r for r in rows if r[5] == x], p, BLOCK_M) for x in (n - 1, n + 1))
        if a and b and _m(a, b) <= SAME_M:
            hit = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return (hit[0], hit[1], text.strip()) if hit else None


def _corner(con, text: str, p: dict) -> tuple | None:
    two = re.split(r"\s*(?:&|/|@|\band\b|\bat\b)\s*", text.strip(), flags=re.I)
    if len(two) != 2 or not all(two):
        return None
    a, b = (_street_rows(con, t, p) for t in two)
    cell: dict = {}
    for r in b:
        cell.setdefault((int(r[0] * 250), int(r[1] * 250)), []).append(r)       # 0.004 degree: wider than CORNER_M
    near = [(_m(x, y), (x[0] + y[0]) / 2, (x[1] + y[1]) / 2) for x in a for i in (-1, 0, 1) for j in (-1, 0, 1)
            for y in cell.get((int(x[0] * 250) + i, int(x[1] * 250) + j), ())]
    hit = _one([(la, lo) for d, la, lo in near if d <= CORNER_M], p)
    return (hit[0], hit[1], text.strip()) if hit else None


def named(text: str) -> list[tuple]:
    """Every spot of that name in the country, hotels left out: [(lat, lon, name, known)]."""
    try:
        con = sqlite3.connect(f"file:{_file()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        return [(a / UNIT, b / UNIT, n, bool(k)) for a, b, n, k in con.execute(
            "SELECT lat, lon, name, known FROM spot WHERE k=? AND n=-1 AND city IS NOT ?", (key(text), HOTEL))]
    except sqlite3.Error:                 # no such file, or an extract built before it had spots
        return []
    finally:
        con.close()


def find(head: str, p: dict, zip5: str | None = None) -> tuple[float, float, str] | None:
    """Where X of "X, City, ST" is, for the city p (a places.py place): (lat, lon, name), or None when the words name
    nothing there, or more than one place. zip5: the ZIP an address came with; it must lie in or near it."""
    try:
        con = sqlite3.connect(f"file:{_file()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        first, *rest = head.split(",")
        hit = None
        for text in dict.fromkeys((first, places.unfilled(first))):       # "near 5th St & Main St"
            hit = hit or _named(con, text, p) or _address(con, text, p, zip5) or _corner(con, text, p)
        hit = hit or _airport(first, p) or _longer(con, first, p)
        for text in rest:                  # "La Encantada, 2905 E Skyline Dr"
            hit = hit or _address(con, text, p, zip5)
        return hit
    except sqlite3.Error:                 # no such file, or an extract built before it had spots
        pass
    finally:
        con.close()
    return None
