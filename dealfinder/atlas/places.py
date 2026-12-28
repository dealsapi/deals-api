"""US cities and towns, offline (2026-11-30, docs/DECISIONS.md "US cities and towns offline").

A plain "City, ST" is the most natural place an agent sends, and it used to need Nominatim: past its 10-a-minute /
50-a-day ceiling (thirdparty.CEILING) "Las Vegas, NV" came back as "could not find that place; add a city and state".
Every Census place in the 50 states and DC (incorporated cities, towns, villages and boroughs, and census-designated
places such as Paradise, NV, which holds the Strip) is now read from data/seed/us_places.json, written by
ops/seeds/build_us_places.py from the Census Bureau's 2024 place file that `jobs onboard` already downloads
(https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip, public domain) with centres from the local
OpenStreetMap extract (an OSM "Downtown" place node inside the outline, else the benchmark city's own point, else the
densest square km of food and drink venues, else a point inside the outline). Nothing here touches the network.

What a text resolves to (`read`):
  * "City, ST", "City, State", "City ST", "city,, st", "City, ST, USA": that place (incorporated before a
    census-designated place of the same name, then the larger);
  * "X, City, ST" (and "X, City" when City alone resolves): the city, with X left for the caller to place inside it;
  * "City" alone: only a benchmark city (data/seed/city_bounds.json, the 200 largest) that dwarfs every namesake:
    at least DOMINANT times every other benchmark city of the name and at least UNLISTED_X times the smallest
    benchmark population (any place not in the list is smaller than that). "Portland" is Oregon's, "Columbus" is
    Ohio's; "Springfield" and "Kansas City" are not decided here (`candidates` lists them, so a caller with no
    other reading can ask for the state).
A town that is no Census place (a township, "Edison, NJ"; a postal name, "Van Nuys, CA") is read only WITH its state,
and only when no Census place there has the name (`find`; the seed's "towns", docs/DECISIONS.md "Town names that are no
Census place"). A bare name never means one.
Nicknames ("Vegas", "NYC", "Philly", "the Strip") are one explicit table, ALIASES, below.
`abroad(text)` says when the words name a place outside the US ("Toronto, ON", "Paris, France", "London").
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "data" / "seed" / "us_places.json"
DOMINANT = 4.0           # a benchmark city this many times every other benchmark city of its name ...
UNLISTED_X = 3.0         # ... and this many times the smallest benchmark population (an upper bound for the rest)
CITY_RADIUS_MIN_M = 2500     # a city ask searches its own extent: at least the ask's widened circle (search.WIDEN_M)
CITY_RADIUS_MAX_M = 8000     # ... and at most search.MAX_RADIUS_M
REACH_EXTRA_KM = 15.0    # "X, City, ST": a reading of X farther than the city's radius plus this is not in that city

STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan",
    "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas",
    "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia", "WI": "wisconsin",
    "WY": "wyoming"}
_STATE_NAMES = {v: k for k, v in STATES.items()} | {"washington state": "WA", "washington dc": "DC",
                                                    "d c": "DC", "wash dc": "DC"}
_COUNTRY_TAIL = re.compile(r"(?:,\s*|\s+)(?:usa|u\.s\.a\.?|u\.s\.?|us|united states(?: of america)?|america)\s*\.?$",
                           re.I)
_ABBR = {"st": "saint", "ste": "sainte", "ft": "fort", "mt": "mount", "pt": "point"}

# Words after a comma that name another country, a Canadian province or territory, or a Mexican state: never the US.
_ABROAD_TAIL = {
    "canada", "mexico", "méxico", "uk", "u k", "united kingdom", "england", "scotland", "wales", "ireland",
    "northern ireland", "france", "germany", "italy", "spain", "portugal", "netherlands", "belgium", "switzerland",
    "austria", "greece", "japan", "china", "korea", "south korea", "india", "australia", "new zealand", "brazil",
    "argentina", "colombia", "peru", "chile", "thailand", "vietnam", "philippines", "singapore", "israel", "turkey",
    "egypt", "uae", "united arab emirates", "denmark", "sweden", "norway", "finland", "iceland", "poland", "czechia",
    "czech republic", "hungary", "croatia", "cuba", "jamaica", "bahamas", "dominican republic", "costa rica",
    "puerto rico", "pr", "guam", "gu", "virgin islands", "usvi", "vi", "american samoa", "as", "northern mariana islands",
    "mp", "on", "ontario", "bc", "b c", "british columbia", "qc", "quebec", "québec", "ab", "alberta", "mb",
    "manitoba", "sk", "saskatchewan", "ns", "nova scotia", "nb", "new brunswick", "nl", "newfoundland", "pe", "pei",
    "prince edward island", "yt", "yukon", "nt", "nu", "nunavut", "baja california", "baja california sur", "bcs",
    "jalisco", "quintana roo", "cdmx", "nuevo leon", "nuevo león", "sonora", "chihuahua", "tamaulipas", "coahuila"}
# Cities abroad that people name alone. Alone, they are the world city ("London", "Vancouver"), not a US namesake;
# with a US state ("London, KY", "Vancouver, WA") the US place answers.
_ABROAD_CITIES = {
    "london", "paris", "tokyo", "toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "edmonton",
    "winnipeg", "quebec city", "mexico city", "ciudad de mexico", "tijuana", "cancun", "cancún", "guadalajara",
    "monterrey", "cabo san lucas", "cabo", "puerto vallarta", "ensenada", "rosarito", "juarez", "ciudad juarez", "rome",
    "milan", "florence", "venice italy", "berlin", "munich", "frankfurt", "hamburg", "madrid", "barcelona", "lisbon",
    "amsterdam", "brussels", "vienna", "prague", "budapest", "warsaw", "copenhagen", "stockholm", "oslo", "helsinki",
    "dublin ireland", "edinburgh", "glasgow", "manchester uk", "sydney", "melbourne", "brisbane", "perth australia",
    "auckland", "singapore", "hong kong", "shanghai", "beijing", "seoul", "bangkok", "dubai", "tel aviv", "istanbul",
    "athens greece", "cairo", "mumbai", "delhi", "new delhi", "sao paulo", "são paulo", "rio de janeiro",
    "buenos aires", "lima", "bogota", "bogotá", "havana", "san juan", "nassau", "reykjavik", "kyoto", "osaka"}


TOWN_NEAR_KM = 100           # a town this near is one people name with the city ("San Jose, San Francisco")


@lru_cache(maxsize=1)
def _metros() -> list:
    """The rings [[lon, lat], ...] of each Census metro area (ops/seeds/build_metros.py), as national.metros reads them."""
    file = ROOT / "data" / "seed" / "metros.json"
    return [m["rings"] for m in json.loads(file.read_text())["metros"]]


def _inside(rings: list, lat: float, lon: float) -> bool:
    """Even-odd rule, holes included. Pure."""
    return sum((y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1
               for r in rings for (x1, y1), (x2, y2) in zip(r, r[1:] + r[:1])) % 2 == 1


@lru_cache(maxsize=1)
def _outlines() -> dict:
    cities = json.loads((ROOT / "data" / "seed" / "city_bounds.json").read_text())["cities"].values()
    return {(norm(c["name"]), c["state"]): c["rings"] for c in cities if c.get("rings")}


def outline(name: str, state: str) -> list | None:
    """The rings of a benchmark city's Census outline (data/seed/city_bounds.json), None for a smaller town."""
    return _outlines().get((norm(name), state))


def town_of(addr: str | None, lat: float, lon: float) -> str | None:
    """"Tempe, AZ" for a venue: the town its address names, else the benchmark city's outline it lies in, else the one small
    town whose middle it is in. None when none of them says."""
    for part in reversed((addr or "").split(",")[1:]):
        name = re.sub(r"\b[A-Z]{2}\b|\b\d{5}(?:-\d{4})?\b", " ", part).strip()
        got = [t for t in find(name) if km(lat, lon, t["lat"], t["lon"]) <= 2 * t["r_km"] + 5] if name else []
        if got:
            return f"{got[0]['name']}, {got[0]['state']}"
    around = [(t, outline(t["name"], t["state"])) for t in _near(lat, lon)]
    got = [t for t, rings in around if rings and _inside(rings, lat, lon)] or \
        [t for t, rings in around if not rings and km(lat, lon, t["lat"], t["lon"]) <= .6 * t["r_km"]]
    return f"{got[0]['name']}, {got[0]['state']}" if len(got) == 1 else None


def _near(lat: float, lon: float) -> list[dict]:
    """The places that could hold the point, by their centre and size."""
    return [t for ts in _table()["by_name"].values() for t in ts
            if t["kind"] != "a" and abs(t["lat"] - lat) < .5 and km(lat, lon, t["lat"], t["lon"]) <= 2 * t["r_km"] + 1]


@lru_cache(maxsize=512)
def named_metro(name: str, state: str) -> list:
    """The rings of the metro a city gives its name to ("Mesa, AZ": Phoenix-Mesa-Chandler, AZ), else []."""
    for m in json.loads((ROOT / "data" / "seed" / "metros.json").read_text())["metros"]:
        towns, _, states = m["name"].rpartition(", ")
        if state in states.split("-") and norm(name) in map(norm, re.split(r"-+|/", towns)):
            return m["rings"]
    return []


@lru_cache(maxsize=512)
def _metro(lat: float, lon: float) -> list:
    return next((m for m in _metros() if _inside(m, lat, lon)), [])


def metro_town(name: str, p: dict) -> dict | None:
    """The other town of that name in the city's metro (the Census areas the crawl uses): "Mesa, Phoenix", "Hoboken, New
    York". The likeliest within TOWN_NEAR_KM, the city's own state first; None when that one lies in another metro:
    "Mountain View, San Francisco" is not the hamlet of that name across the bay."""
    got = [t for t in find(bare(name)) if t["kind"] != "a" and (t["name"], t["state"]) != (p["name"], p["state"])
           and km(p["lat"], p["lon"], t["lat"], t["lon"]) <= TOWN_NEAR_KM]
    best = min(got, key=lambda t: t["state"] != p["state"], default=None)          # (min keeps find's order)
    return best if best and _inside(_metro(p["lat"], p["lon"]), best["lat"], best["lon"]) else None


def norm(s: str | None) -> str:
    """Lower case, accents folded, punctuation to spaces, "St." -> "saint", "Ft." -> "fort", "Mt." -> "mount". Pure."""
    t = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    t = t.replace("'", "").replace("’", "")
    words = re.sub(r"[^a-z0-9]+", " ", t).split()
    return " ".join(_ABBR.get(w, w) for w in words)


@lru_cache(maxsize=1)
def _table() -> dict:
    """{"by_name": {norm name: [place]}, "towns": {(norm name, state): [name, lat, lon, r_km]} of the towns that are no
    Census place, "floor": smallest benchmark population}. A place: {name, state, kind, lat, lon, r_km, pop}. Empty
    when the seed file is missing (every city then falls through to the old path)."""
    by: dict[str, list] = {}
    pops = []
    try:
        data = json.loads(SEED.read_text())
        places = data["places"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"by_name": {}, "towns": {}, "floor": 0, "big": []}
    for st, rows in places.items():
        for r in rows:
            p = {"name": r[0], "state": st, "kind": r[1], "lat": float(r[2]), "lon": float(r[3]),
                 "r_km": float(r[4]), "pop": int(r[5]) if len(r) > 5 and r[5] else 0}
            if p["pop"]:
                pops.append(p["pop"])
            for n in {norm(r[0]), *(norm(a) for a in (r[6] if len(r) > 6 else []))}:
                if n:
                    by.setdefault(n, []).append(p)
    big = {(p["name"], p["state"]): p for ps in by.values() for p in ps if p["pop"]}
    towns = {(norm(r[0]), st): r for st, rows in data.get("towns", {}).items() for r in rows}
    return {"by_name": by, "towns": towns, "floor": min(pops) if pops else 0, "big": list(big.values())}


# (2026-11-30, the owner: "if someone puts Vegas, it should know") Nicknames and short forms people say instead of a
# city, read only as the WHOLE text (or as the city part beside a head: "Bellagio, Vegas"), never inside other words.
# The one table of them; each has a test (tests/atlas/test_places.py). A value is (Census name, state): that place's
# centre and size; or an area that is no Census place (a borough, a region, a strip): its own point, radius and full
# label, approximate centres read off public maps (good to about 1 km; enough to pick a search point).
# An alias never shadows a real place WITH its state: "Las Vegas, NM" is New Mexico's, "Manhattan, KS" Kansas's,
# "Brooklyn, MI" Michigan's (review of #97: unless the state named is the alias's own: "South Beach, FL" is Miami
# Beach's, not the small CDP of that name near Vero Beach). Alone, the alias is the far larger place it names (a
# benchmark city or an NYC borough against small namesakes); no alias may be the name of a benchmark city elsewhere
# (review of #97: "frisco" was San Francisco, but Frisco, TX has 235k people).
ALIASES: dict[str, object] = {
    "vegas": ("Las Vegas", "NV"), "lv": ("Las Vegas", "NV"), "sin city": ("Las Vegas", "NV"),
    "nyc": ("New York", "NY"), "new york city": ("New York", "NY"), "ny ny": ("New York", "NY"),
    "the big apple": ("New York", "NY"), "big apple": ("New York", "NY"),
    "philly": ("Philadelphia", "PA"), "la": ("Los Angeles", "CA"), "l a": ("Los Angeles", "CA"),
    # (review of #97) not "frisco": Frisco, TX is a benchmark city of 235k; "Frisco" alone must not be San Francisco
    "sf": ("San Francisco", "CA"), "san fran": ("San Francisco", "CA"),
    "dc": ("Washington", "DC"), "washington dc": ("Washington", "DC"), "d c": ("Washington", "DC"),
    "washington d c": ("Washington", "DC"), "nola": ("New Orleans", "LA"), "atl": ("Atlanta", "GA"),
    "chi town": ("Chicago", "IL"), "chitown": ("Chicago", "IL"), "chi": ("Chicago", "IL"),
    "jersey city": ("Jersey City", "NJ"), "sd": ("San Diego", "CA"), "slc": ("Salt Lake City", "UT"),
    "kc": ("Kansas City", "MO"), "okc": ("Oklahoma City", "OK"), "htx": ("Houston", "TX"), "h town": ("Houston", "TX"),
    "nashville": ("Nashville", "TN"), "austin": ("Austin", "TX"), "miami": ("Miami", "FL"),
    # (review of #97) city nicknames people say; none is a Census place's name
    "motor city": ("Detroit", "MI"), "motown": ("Detroit", "MI"), "beantown": ("Boston", "MA"),
    "the big easy": ("New Orleans", "LA"), "big easy": ("New Orleans", "LA"), "music city": ("Nashville", "TN"),
    "hotlanta": ("Atlanta", "GA"), "mile high city": ("Denver", "CO"), "the mile high city": ("Denver", "CO"),
    "windy city": ("Chicago", "IL"), "the windy city": ("Chicago", "IL"), "pdx": ("Portland", "OR"),
    "atx": ("Austin", "TX"), "stl": ("St. Louis", "MO"),
    "twin cities": {"name": "Twin Cities", "label": "Minneapolis, MN (the Twin Cities, read as Minneapolis)",
                    "state": "MN", "lat": 44.9778, "lon": -93.2650, "r_km": 8.0},
    "the twin cities": {"name": "Twin Cities", "label": "Minneapolis, MN (the Twin Cities, read as Minneapolis)",
                        "state": "MN", "lat": 44.9778, "lon": -93.2650, "r_km": 8.0},
    "summerlin": {"name": "Summerlin", "label": "Summerlin, Las Vegas, NV (centre: Downtown Summerlin)", "state": "NV",
                  "lat": 36.1525, "lon": -115.3330, "r_km": 5.0},
    "manhattan": {"name": "Manhattan", "label": "Midtown Manhattan, New York, NY", "state": "NY",
                  "lat": 40.7549, "lon": -73.9840, "r_km": 6.0},
    "brooklyn": {"name": "Brooklyn", "label": "Downtown Brooklyn, New York, NY", "state": "NY",
                 "lat": 40.6928, "lon": -73.9903, "r_km": 8.0},
    "queens": {"name": "Queens", "label": "Queens, New York, NY (centre: Jackson Heights)", "state": "NY",
               "lat": 40.7557, "lon": -73.8831, "r_km": 8.0},
    "the bronx": {"name": "The Bronx", "label": "The Bronx, New York, NY (centre: Fordham)", "state": "NY",
                  "lat": 40.8615, "lon": -73.8905, "r_km": 6.0},
    "bronx": {"name": "The Bronx", "label": "The Bronx, New York, NY (centre: Fordham)", "state": "NY",
              "lat": 40.8615, "lon": -73.8905, "r_km": 6.0},
    "staten island": {"name": "Staten Island", "label": "Staten Island, New York, NY (centre: St. George)",
                      "state": "NY", "lat": 40.6437, "lon": -74.0736, "r_km": 6.0},
    "the bay area": {"name": "Bay Area", "label": "San Francisco, CA (the Bay Area, read as San Francisco)",
                     "state": "CA", "lat": 37.7890, "lon": -122.4010, "r_km": 8.0},
    "bay area": {"name": "Bay Area", "label": "San Francisco, CA (the Bay Area, read as San Francisco)",
                 "state": "CA", "lat": 37.7890, "lon": -122.4010, "r_km": 8.0},
    "south beach": {"name": "South Beach", "label": "South Beach, Miami Beach, FL", "state": "FL",
                    "lat": 25.7826, "lon": -80.1341, "r_km": 2.5},
    "sobe": {"name": "South Beach", "label": "South Beach, Miami Beach, FL", "state": "FL",
             "lat": 25.7826, "lon": -80.1341, "r_km": 2.5},
    "the strip": {"name": "Las Vegas Strip", "label": "Las Vegas Strip, Paradise, NV", "state": "NV",
                  "lat": 36.1147, "lon": -115.1728, "r_km": 3.5},
    "las vegas strip": {"name": "Las Vegas Strip", "label": "Las Vegas Strip, Paradise, NV", "state": "NV",
                        "lat": 36.1147, "lon": -115.1728, "r_km": 3.5},
    "the vegas strip": {"name": "Las Vegas Strip", "label": "Las Vegas Strip, Paradise, NV", "state": "NV",
                        "lat": 36.1147, "lon": -115.1728, "r_km": 3.5},
    "vegas strip": {"name": "Las Vegas Strip", "label": "Las Vegas Strip, Paradise, NV", "state": "NV",
                    "lat": 36.1147, "lon": -115.1728, "r_km": 3.5},
}


def alias(text: str | None, state: str | None = None) -> dict | None:
    """The place a nickname names (ALIASES), as a place dict with its full `label`; None when the text is no alias,
    or the state named is not the alias's ("Vegas, NM" is not Las Vegas, NV). Pure but for the bundled table."""
    v = ALIASES.get(norm(text))
    if v is None:
        return None
    if isinstance(v, dict):
        p = {"kind": "a", "pop": 0, **v}
    else:
        got = find(v[0], v[1])
        if not got:
            return None
        p = {**got[0], "alias": norm(text)}
    if state and p["state"] != state:
        return None
    return p


def label(p: dict) -> str:
    return p.get("label") or f"{p['name']}, {p['state']}"


def not_near(fb: dict) -> str:
    """The first words of an answer for "X, City, ST" whose X was not placed (public._head_in_city's fallback note):
    it is not near X (or: it is for the neighbourhood X starts with), where it is, and what to send instead. Pure."""
    x = " ".join(re.sub(r"[<>\x00-\x1f]", " ", str(fb.get("text") or "")).split())[:40]
    spot = f"the middle of ZIP {fb['zip']}" if fb.get("zip") else f"the centre of {fb.get('city')}"
    street = "" if x[:1].isdigit() else "street address, "
    if fb.get("hood"):
        return (f"This answer is for {fb['hood']}: we could not place '{x}' itself. For the exact spot send its {street}"
                "lat and lon, or a ZIP.")
    return (f"This answer is NOT near '{x}': we could not place it, so it is for {spot}. Send its {street}lat and lon, "
            "a ZIP or a neighbourhood.")


def radius_m(p: dict) -> int:
    """The default search radius of a city ask: its equivalent radius, within CITY_RADIUS_MIN_M..MAX_M."""
    return int(min(CITY_RADIUS_MAX_M, max(CITY_RADIUS_MIN_M, p["r_km"] * 1000)))


def reach_km(p: dict) -> float:
    return p["r_km"] + REACH_EXTRA_KM


def find(name: str, state: str | None = None) -> list[dict]:
    """Places of that name (or alias), in one state when given; best first: incorporated, then population, then
    land area. With a state that has no Census place of the name, its town of that name (module docstring). Pure but
    for the bundled table."""
    n = norm(name)
    got = _table()["by_name"].get(n, [])
    if state:
        got = [p for p in got if p["state"] == state]
        towns = _table()["towns"]
        r = None if got else towns.get((n, state)) or towns.get((n.removesuffix(" township"), state))
        if r:
            got = [{"name": r[0], "state": state, "kind": "t", "lat": r[1], "lon": r[2], "r_km": r[3], "pop": 0}]
    seen, out = set(), []
    for p in sorted(got, key=lambda p: (p["kind"] != "i", -p["pop"], -p["r_km"])):
        k = (p["name"], p["state"], p["lat"], p["lon"])
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _state_of(part: str) -> str | None:
    raw = re.sub(r"[^a-z]+", "", (part or "").lower())
    if len(raw) == 2 and raw.upper() in STATES:
        return raw.upper()                   # before norm(): "MT" is Montana, not "mount"
    t = norm(part)
    if t.replace(" ", "") == "dc":
        return "DC"
    return _STATE_NAMES.get(t)


TOWN = 50_000                 # what a town outside the benchmark cities weighs in readings(): the table has no population
MAP_HOOD, MAP_GUESS = 0.5, 0.1      # a neighbourhood of the map weighs this share of its city: with a Wikidata entry, without
FAR_BIGGER = 4


def readings(text: str) -> list[dict]:
    """Every place a bare name ("West Village", "Glendale") can mean, from our own tables, likeliest first: benchmark
    cities, then the rest by weight. One a city; a spot of the map at a town of that name is that town. {"label", "lat", "lon", "kind": "city", "town", "hood" (built in:
    geo) or "spot" (the map's, spots.py, and the committed gazetteer's), "sure", "weight"}; a neighbourhood weighs its
    city's population, by how well we know it."""
    from ..geo import AMBIGUOUS_PLACES, METRO_PLACES
    from . import spots, venues
    names = {norm(text)} | {norm(x[0]) for x in venues._ABBREV.get(norm(text), ())}
    out: list[dict] = []

    def add(name, la, lo, weight, kind, sure=True, city=None, r_km=0.0):
        if not any(km(la, lo, o["lat"], o["lon"]) <= 8 + (0 if r_km else o["r_km"]) or o["label"] == name or (city and o["in"] == city) for o in out):
            out.append({"label": name, "lat": la, "lon": lo, "weight": weight, "kind": kind, "sure": sure, "in": city,
                        "r_km": r_km})
    towns = [p for n in names for p in find(n)]
    for p in towns:
        add(label(p), p["lat"], p["lon"], p["pop"] or TOWN, "city" if p["pop"] else "town", r_km=p["r_km"])
    on_map = [x for n in names for x in spots.named(n)]
    on_map = [x for x in on_map if spots.key(x[2]) in {spots.key(n) for n in names}] or on_map     # (else an old name's)
    # (a common name outside New York is sure only once the map was there to show its namesakes)
    hoods = [(1, bool(on_map) or m == "nyc" or n not in AMBIGUOUS_PLACES, lab, la, lo)
             for m, ps in METRO_PLACES.items() for n, la, lo, lab in ps if norm(n) in names]
    hoods += [(MAP_HOOD if known else MAP_GUESS, known, n, la, lo) for la, lo, n, known in on_map]
    hoods += [(MAP_GUESS, False, c["label"].split(",")[0], c["lat"], c["lon"]) for n in names for c in venues._known_places(n)]
    placed = []
    for share, sure, n, la, lo in hoods:
        p = min(_table()["big"], key=lambda p: km(la, lo, p["lat"], p["lon"]) / p["r_km"])
        if share == 1 or km(la, lo, p["lat"], p["lon"]) <= 1.5 * p["r_km"]:
            placed.append((share * p["pop"], "hood" if share == 1 else "spot", sure, n if share == 1 else f"{n}, {label(p)}", la, lo, label(p)))
    for w, kind, sure, lab, la, lo, city in sorted(placed, key=lambda x: -x[0]):
        add(lab, la, lo, w, kind, sure, city)
    return sorted(out, key=lambda r: (r["kind"] != "city", -r["weight"]))


def far_likelier(got: list[dict]) -> dict | None:
    """The neighbourhood among readings() that is meant without a word more, else None: one we know, FAR_BIGGER than
    the next reading, and either the only neighbourhood of that name or one in the target market (venues.MARKET, as
    search.choose_place). Never before a benchmark city of that name (dominant() has judged those), and a spot of the
    map never before any town: Athens is no neighbourhood of Los Angeles, and we do not know the towns' sizes. Pure."""
    from .venues import MARKET
    top = got[0] if got else None
    if not top or top["kind"] not in ("hood", "spot") or not top["sure"] or any(top["weight"] < FAR_BIGGER * r["weight"] for r in got[1:]):
        return None
    others = {r["kind"] for r in got[1:]}
    if top["kind"] == "spot":
        return top if not others else None
    return top if others <= {"town"} or km(*MARKET, top["lat"], top["lon"]) <= 60 else None


RIVAL_VENUES = 62             # restaurants and bars around the middle of a neighbourhood people go to eat in
HAMLET_KM, HAMLET_RIVAL = 0.35, 30      # against a town this small, this many
RIVAL_CITIES = 5              # a name known spots in this many big cities have ("Central Park") is no one town's


def rivals(got: list[dict], town: dict) -> bool:
    """Does a neighbourhood among readings() rival the only town of the name? A built-in one does; a spot of the map
    when the map also has a neighbourhood of that name there (Laramie in Chicago is a train station), with many venues
    in the store around it and more than twice the town's: Buckhead, not Lehi."""
    from . import spots, venues
    if sum(r["kind"] == "spot" and r["sure"] for r in got) >= RIVAL_CITIES:
        return True
    least = HAMLET_RIVAL if town["r_km"] <= HAMLET_KM else RIVAL_VENUES
    here = None
    for r in got:
        if r["kind"] == "hood":
            return True
        if r["kind"] == "spot" and r["sure"]:
            n = venues.count_near(r["lat"], r["lon"], 800)
            if n < least:
                continue
            here = venues.count_near(town["lat"], town["lon"], max(800, town["r_km"] * 1000)) if here is None else here
            name = spots.key(r["label"].split(",")[0])
            if n > 2 * here and any(spots.key(q["name"]) == name and q["kind"] != "gazetteer"
                                    for q in venues.places_near(r["lat"], r["lon"], 3000)):
                return True
    return False


def split(text: str | None) -> tuple[list[str], str | None]:
    """(comma parts without the state and country, state code or None). "Las Vegas Strip, Las Vegas, NV" ->
    (["Las Vegas Strip", "Las Vegas"], "NV"); "las vegas nv" -> (["las vegas"], "NV") only when "las vegas" is a
    place in Nevada; "Seattle, Washington" -> (["Seattle"], "WA"). Pure but for the bundled table."""
    t = _COUNTRY_TAIL.sub("", (text or "").strip()).strip(" ,.")
    parts = [p.strip(" .") for p in t.split(",") if p.strip(" .")]
    if parts:
        # a ZIP after the state ("Las Vegas, NV 89109", "..., NV, 89109"): the state is what is read here
        parts[-1] = re.sub(r"\s*\b\d{5}(?:-\d{4})?$", "", parts[-1]).strip(" .")
        parts = [p for p in parts if p]
    if not parts:
        return [], None
    if len(parts) >= 2:
        st = _state_of(parts[-1])
        if st:
            return parts[:-1], st
    # no comma before the state: "Seattle WA", "boise idaho", "Salt Lake City Utah": only when the rest is a place
    # of that state ("Koreatown LA" is not Louisiana)
    words = parts[-1].split()
    for k in (3, 2, 1):
        if len(words) > k:
            st = _state_of(" ".join(words[-k:]))
            if st and find(" ".join(words[:-k]), st):
                return parts[:-1] + [" ".join(words[:-k])], st
    return parts, None


def dominant(cands: list[dict]) -> dict | None:
    """The one benchmark city of a name that dwarfs every namesake (module docstring), else None."""
    floor = _table()["floor"]
    listed = [p for p in cands if p["pop"]]
    if not listed or not floor:
        return None
    top = max(listed, key=lambda p: p["pop"])
    others = [p for p in cands if p is not top and (p["state"], p["name"]) != (top["state"], top["name"])]
    if any(p["pop"] and top["pop"] < DOMINANT * p["pop"] for p in others):
        return None
    if any(not p["pop"] for p in others) and top["pop"] < UNLISTED_X * floor:
        return None
    return top


def read(text: str | None) -> dict | None:
    """What the words say about a US city (module docstring), or None when they name none:
        {"place": the city or None, "head": the words before it ("Las Vegas Strip") or None,
         "candidates": every place of that name (best first; for a caller that must ask "which one?"),
         "state": the state named, or None}
    "place" is None for a bare name with several readings and no dominant one ("Springfield"). Pure but for the
    bundled table."""
    parts, st = split(text)
    if not parts:
        return None
    city, head = parts[-1], (", ".join(parts[:-1]) or None)
    a = alias(city, st)
    # (review of #97) with a state, an alias OF THAT STATE is what people mean ("South Beach, FL" is Miami Beach's,
    # not the 3k CDP near Vero Beach; alias() already drops an alias of another state, so a real place of the name
    # elsewhere still answers: "Las Vegas, NM", "Manhattan, KS", "Brooklyn, MI")
    if a is not None:
        # a nickname ("Vegas", "NYC", "Bellagio, Vegas", "Vegas, NV"): with no state it is the far larger place it
        # names; with a state that has a real place of that name ("Manhattan, KS") the real place answers
        return {"place": a, "head": head, "candidates": [a], "state": st}
    cands = find(city, st)
    m = re.match(r"(?i)\s*(?:downtown|central|city cent(?:er|re) of|center of|centre of)\s+(.+)$", city)
    if not cands and m and not head:
        # "Downtown Las Vegas", "downtown Boise, ID": the city's centre is its downtown (the OSM "Downtown" node
        # where there is one: ops/seeds/build_us_places.py)
        city, cands = m.group(1), find(m.group(1), st)
    if not cands and st == "DC":
        # (review of #97) "Dupont Circle, DC", "Adams Morgan, Washington DC": DC is one city, so the words before it
        # are a place inside Washington, DC (placed by public._head_in_city, else its centre, said so)
        dc = find("Washington", "DC")
        if dc:
            head = re.sub(r"(?i)\s+in washington$", "", ", ".join(parts))
            return {"place": dc[0], "head": head, "candidates": dc, "state": st}
    if not cands:
        return None
    if st:
        return {"place": cands[0], "head": head, "candidates": cands, "state": st}
    if len(cands) == 1:
        # one place of that name in the whole country, named without a state. A small one named alone could still
        # be a landmark or a neighbourhood elsewhere ("Central Park" is a CDP in Washington), so it decides alone
        # only as a benchmark city ("Indianapolis"), or beside a head ("X, City")
        return {"place": cands[0] if head or cands[0]["pop"] else None, "head": head, "candidates": cands,
                "state": None}
    return {"place": dominant(cands), "head": head, "candidates": cands, "state": None}


_FILLER_HEAD = re.compile(r"(?i)^\s*(?:(?:in|near|around|by|(?:close|next) to|outside(?: of)?|(?:some|any)where in)\s+)?"
                          r"(?:the\s+)?(?:greater\s+)?")
_FILLER_TAIL = re.compile(r"(?i)\s+(?:metro(?:politan)?(?: area)?|area|region|vicinity)\s*$")


# the words people put around a neighbourhood or a spot: "the Castro area", "near Fenway Park"
AROUND = frozenset("the near in around by area neighborhood neighbourhood district region vicinity".split())


# the last word of a spot's name, for words no map has ("Nosuch Plaza"); and words that alone or together name none, whatever
# the map calls so: a beer garden, a food hall, food trucks, a country club (sandwich)
_KINDS = ("airport amphitheater amphitheatre area arena avenue beach boulevard bridge building campus center centre district "
          "field garden gardens hall heights hills hospital mall market marketplace museum neighborhood neighbourhood park pier plaza "
          "square stadium station street theater theatre university village zoo")
SPOT_KIND = f"(?:{_KINDS.replace(' ', '|')})"
_PLAIN = frozenset(f"{_KINDS} the a and of club clubs country truck trucks food beer wine farmers fish music live comedy dance "
                   "dinner sports art arts golf pool mac tenderloin sex on".split()) - {"heights", "hills"}


def plain(words: str) -> bool:
    """Are these only words that name no one spot (_PLAIN)? Pure."""
    return set(norm(words).split()) <= _PLAIN


def bare(text: str | None) -> str:
    """norm(text) without the AROUND words at its ends; norm(text) when nothing else is left. Pure."""
    ws = re.sub(r"^(?:close|next) to ", "", norm(text)).split()
    while ws and ws[0] in AROUND:
        ws = ws[1:]
    while ws and ws[-1] in AROUND - {"district"}:             # (the Theater District is not a theater)
        ws = ws[:-1]
    return " ".join(ws) or norm(text)


def unfilled(text: str | None) -> str:
    """(review of #97) The words with what people say around a place taken off: "near Las Vegas", "the Las Vegas
    area", "greater Boston", "in Seattle, WA", "Seattle metro" -> "Las Vegas", "Boston", "Seattle, WA". Used only when
    the words as typed read as no place (a Census CDP such as "Greater Upper Marlboro, MD" keeps its name). Pure."""
    parts = [p.strip() for p in str(text or "").split(",")]
    parts[0] = _FILLER_HEAD.sub("", parts[0], count=1)
    k = len(parts) - 2 if len(parts) > 1 and _state_of(parts[-1]) else len(parts) - 1
    parts[k] = _FILLER_TAIL.sub("", parts[k])
    return ", ".join(p for p in parts if p)


def read_loose(text: str | None) -> dict | None:
    """`read`; when the words as typed read as nothing, `read` of them without filler words (`unfilled`); then "X in
    City[, State]" as "X, City[, State]", when what follows the last "in" is one city ("Hole in the Wall" is not)."""
    got = read(text)
    if got is None:
        u = unfilled(text)
        if u and norm(u) != norm(text):
            got = read(u)
    m = None if got else re.match(r"(?i)(.*\S)\s+in\s+(.+)", str(text or ""))
    city = read_loose(m[2]) if m else None
    return {**city, "head": m[1]} if city and city["place"] else got


def _osa(a: str, b: str, cap: int) -> int:
    """Optimal string alignment distance (a swap of two neighbours counts one)."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def misspelt(text: str | None) -> dict | None:
    """(review of #97) "Pheonix, AZ", "Albuqerque, NM", "San Fransisco, CA", "Philedelphia": a benchmark city (the
    200 largest) one edit away (two for a name of 9 letters or more; a swap of neighbours is one), the ONLY benchmark
    city that close, in the state named (any state when none is), while the words name no Census place or alias
    themselves. The place, labelled with what was read ("Phoenix, AZ (read as 'Pheonix, AZ')"); else None. Only a
    last resort for words nothing else could read (public.resolve_place). Pure but for the bundled table."""
    parts, st = split(text)
    if len(parts) != 1:
        return None
    name = norm(parts[0])
    if len(name) < 5 or find(name, st) or alias(name):     # "Pittsburg, PA" (there is none in PA) is Pittsburgh
        return None
    cap = 2 if len(name) >= 9 else 1
    near: dict = {}
    for key, ps in _table()["by_name"].items():
        bench = [p for p in ps if p["pop"] and (not st or p["state"] == st)]
        if bench and abs(len(key) - len(name)) <= cap and _osa(key, name, cap) <= cap:
            near.update({(p["name"], p["state"]): p for p in bench})
    if len(near) != 1:
        return None
    p = next(iter(near.values()))
    return {**p, "label": f"{p['name']}, {p['state']} (read as '{str(text).strip()[:40]}')"}


def state_named(text: str | None) -> str | None:
    """(review of #97) The words are a whole state and nothing else ("Indiana", "Delaware", "Washington State"): its
    code, else None (DC is a city). A state is no place to search, and a town of the same name (Indiana, PA) is not
    what was meant. Pure."""
    t = norm(_COUNTRY_TAIL.sub("", str(text or "")))
    if t not in _STATE_NAMES:
        t = re.sub(r"^(?:the )?state of ", "", re.sub(r" state$", "", t))
    code = _STATE_NAMES.get(t)
    return None if code in (None, "DC") else code


def abroad(text: str | None) -> str | None:
    """The words name a place outside the 50 states and DC: the words that say so ("Toronto, ON" -> "ON"), else
    None. A tail after a comma that is a country, a Canadian province or a Mexican state; or the whole text a
    world city named alone ("London"; "London, KY" is Kentucky's). Pure."""
    t = (text or "").strip()
    parts = [p.strip(" .") for p in t.split(",") if p.strip(" .")]
    if not parts:
        return None
    last = " ".join(re.sub(r"[^a-z0-9éó ]+", " ", parts[-1].lower()).split())
    if len(parts) >= 2 and last in _ABROAD_TAIL:
        return parts[-1]
    whole = " ".join(re.sub(r"[^a-z0-9éó ]+", " ", " ".join(parts).lower()).split())
    if whole in _ABROAD_CITIES:
        return parts[0]
    return None


def km(a: float, b: float, c: float, d: float) -> float:
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))
