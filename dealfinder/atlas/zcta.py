"""Typed ZIP codes, offline (2026-11-29, docs/DECISIONS.md "ZIP codes from the Census ZCTA file").

A ZIP a person types is never sent to Nominatim: its postcode points are computed from OSM addresses and came back
4.2 km off (19103, Center City Philadelphia) and 31 km off (59001, Absarokee MT) in the two live tests of
2026-11-27. A typed ZIP is placed at the internal point of its Census ZIP Code Tabulation Area instead, from the
Census Bureau's gazetteer file (public domain, a few MB of text):

    https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip

columns GEOID (the 5-digit ZCTA), ALAND / AWATER (m2), INTPTLAT / INTPTLONG (the internal point: a point inside the
area, at or near its centre). ZCTAs are the Census Bureau's areal approximations of USPS ZIP delivery areas; a
PO-box-only or brand-new ZIP has none, so it is "not found" (never a guess).

Where the table comes from, in order:
  1. data/seed/zcta_points.json, committed (ops/seeds/build_zcta_points.py writes it from the file below);
  2. the raw file in data/cache/census/ (the zip as downloaded, or its .txt), when the owner drops it in by hand;
  3. nothing: every ZIP is "not found" (still never sent to Nominatim).
Only the 50 states and DC are kept (scope.in_us on the point, and the territories' ZIP ranges left out).

`zcta_file(fetch=True)` downloads the file once through atlas/thirdparty.py (robots.txt of www2.census.gov honoured,
the pace, the refusal ladder, the request log), like onboard.census_file. Nothing else here touches the network.
"""
from __future__ import annotations

import io
import json
import math
import re
import zipfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
URL = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip"
VINTAGE = "2024 Census Gazetteer, ZIP Code Tabulation Areas (2020 ZCTA definitions)"
CACHE_DIR = ROOT / "data" / "cache" / "census"       # the same folder as onboard.CENSUS_DIR
SEED = ROOT / "data" / "seed" / "zcta_points.json"
# ZIP ranges of the territories (USPS): Puerto Rico and the U.S. Virgin Islands 006-009, Guam / Northern Mariana
# Islands / Palau / Micronesia / Marshall Islands 969, American Samoa 96799. Out of scope (the 50 states and DC only);
# the point test (scope.in_us) drops them as well.
_TERRITORY = re.compile(r"^(?:00[6-9]|969|96799)")
# (review of #86) an address reading must lie within the ZCTA's equivalent radius plus this of the internal point of
# the ZIP the address names, or it is dropped (a wrong location). Of 522,869 Overture food places with a US postcode
# in data/cache/venue_layers, 1.1% lie farther than r + 5 km from their ZIP's point (many of them postcode errors in
# the layer: 90017 at 32 km, 99503 at 448 km); the builder's 3 km + 2.5 r let a reading 36 km off pass for 93311.
ADDRESS_ZIP_SLACK_KM = 5.0
ADDRESS_ZIP_RADII = 1.0
# (review of #86) a ZIP ask searches the ZIP's own extent: the equivalent radius, at least the ask's own widened
# circle (search.WIDEN_M, 2.5 km) and at most search.MAX_RADIUS_M (8 km)
ZIP_SEARCH_MIN_M = 2500
ZIP_SEARCH_MAX_M = 8000

_STATES = {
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
_ZIP_WORDS = re.compile(r"\b(?:zip(?:\s*code)?|zipcode|postal\s+code|postcode|usa|us|united\s+states)\b", re.I)
_ZIP_TOKEN = re.compile(r"(?<![\d-])(\d{5})(?:-\d{4})?(?![\d-])")


# ------------------------------------------------------------------------------------------------ the typed text
# street words (not "ct" / "fl": those are also Connecticut and Florida, "Miami, FL 33130")
_STREETISH = re.compile(r"\b(?:st|street|ave|avenue|av|rd|road|blvd|boulevard|dr|drive|ln|lane|way|pkwy|parkway|"
                        r"hwy|highway|court|pl|place|cir|circle|ter|terrace|trl|trail|broadway|expressway|expy|"
                        r"turnpike|tpke|freeway|fwy|plaza|sq|square|loop|row|pike|suite|ste|apt|unit|floor)\b",
                        re.I)


@lru_cache(maxsize=1)
def _city_names() -> frozenset:
    """Lower-case names of the 200 bundled Census cities (data/seed/city_bounds.json)."""
    try:
        cities = json.loads((ROOT / "data" / "seed" / "city_bounds.json").read_text())["cities"].values()
        return frozenset(str(c.get("name") or "").lower() for c in cities if c.get("name"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return frozenset()


@lru_cache(maxsize=1)
def _city_circles() -> dict:
    """{lower-case name: [(state, lat, lon, radius_km)]} of the bundled Census cities."""
    out: dict = {}
    try:
        for c in json.loads((ROOT / "data" / "seed" / "city_bounds.json").read_text())["cities"].values():
            ci = c.get("circle") or {}
            if c.get("name") and ci.get("lat") is not None:
                out.setdefault(str(c["name"]).lower(), []).append((c.get("state"), float(ci["lat"]), float(ci["lon"]),
                                                                   float(ci.get("radius_km") or 0)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return out


def city_conflict(text: str | None, zip5: str) -> bool:
    """(review of #86) The words beside a ZIP name a bundled city ("Chicago 19103") and the ZIP's point lies more
    than 10 km outside every bundled city of that name: the words and the ZIP disagree. Offline."""
    z = lookup(zip5)
    if z is None:
        return False
    t = _ZIP_WORDS.sub(" ", _ZIP_TOKEN.sub(" ", text or ""))
    words = " ".join(re.sub(r"[^a-z ]+", " ", t.split(",")[0].lower()).split())
    if not words:
        return False
    from . import store
    circles = _city_circles()
    name = max((c for c in circles if words == c or words.startswith(c + " ")), key=len, default=None)
    if name is None:
        return False
    return all(store.haversine_m(z[0], z[1], la, lo) > (r + 10.0) * 1000 for _, la, lo, r in circles[name])


def zip_tokens(text: str | None) -> list[str]:
    """Every 5-digit run standing alone in the text (a ZIP, ZIP+4, or a 5-digit house number). Pure."""
    return _ZIP_TOKEN.findall(text or "")


# (review of #86) a full street address: a house number (1 to 6 digits, maybe a letter or a half: "221B", "12-14")
# and, after it in the same comma-separated part, a street word: "10001 Westheimer Rd", "1000 5th Ave, New York, NY
# 10028". Only such a text may reach Nominatim with a ZIP-shaped number in it.
_HOUSE_THEN_STREET = re.compile(r"(?:^|[\s,#])\d{1,6}(?:[a-z]|-\d{1,5})?\s+[^,]*?\b(?:st|street|ave|avenue|av|rd|"
                                r"road|blvd|boulevard|dr|drive|ln|lane|way|pkwy|parkway|hwy|highway|court|ct|pl|place|"
                                r"cir|circle|ter|terrace|trl|trail|broadway|expressway|expy|turnpike|tpke|freeway|"
                                r"fwy|plaza|sq|square|loop|row|pike)\b", re.I)


def is_address(text: str | None) -> bool:
    """(review of #86) A full street address (a house number, then a street word in the same part). Pure."""
    return bool(_HOUSE_THEN_STREET.search(text or ""))


def address_zip(text: str | None) -> str | None:
    """(review of #86) The ZIP a full street address names, for the consistency check of a geocoder's reading: the
    last 5-digit run that is not the house number ("10001 Westheimer Rd, Houston, TX 77042" -> "77042"; "10001
    Westheimer Rd" -> None). Pure."""
    t = text or ""
    house = _HOUSE_THEN_STREET.search(t)
    keep = [m.group(1) for m in _ZIP_TOKEN.finditer(t)
            if not (house and house.start() <= m.start() < house.start() + 8 and m.start() < house.end()
                    and re.match(r"[\s,#]*$", t[house.start():m.start()]))]
    return keep[-1] if keep else None


_MILITARY = re.compile(r"^(?:09[0-8]|340|96[2-6])")   # APO / FPO / DPO (USPS): AE 090-098, AA 340, AP 962-966


def out_of_scope(zip5: str | None) -> str | None:
    """(review of #86) "a U.S. territory" or "a military (APO/FPO/DPO)" when the ZIP's range is one, else None. Pure."""
    if not zip5:
        return None
    if _TERRITORY.match(zip5):
        return "a U.S. territory"
    if _MILITARY.match(zip5):
        return "a military (APO/FPO/DPO)"
    return None


_LEAD_WORDS = re.compile(r"^(?:\W|near|around|in|at|by|the|zip(?:\s*code)?|zipcode|postal\s+code|postcode)*$", re.I)


def _deal_words(words: str) -> bool:
    """The words are all an ask ("happy hour", "tacos", "cheap beer"), nothing intent.parse leaves unread."""
    if not words.strip():
        return True
    try:
        from datetime import datetime, timezone
        from . import intent
        p = intent.parse(words, datetime(2026, 1, 1, 12, tzinfo=timezone.utc))   # a fixed moment: only words matter
        return not (p.get("leftover") or "").strip() and not p.get("place")
    except Exception:  # noqa: BLE001
        return False


def _place_near_zip(words: str, zip5: str) -> bool:
    """The words name a place we know around the ZIP's point, offline: the bundled Census city or the cached area
    label there, or a neighbourhood name on the map within the ZIP's radius plus 3 km ("92104 North Park")."""
    z = lookup(zip5)
    if z is None:
        return False
    want = " ".join(re.sub(r"[^a-z ]+", " ", words.lower()).split())
    if not want:
        return True
    try:
        from . import venues
        names = set()
        for f in (venues.census_city, venues.area_city):
            c = f(z[0], z[1])
            if c:
                names.add(c.rsplit(",", 1)[0].strip().lower())
        for p in venues.places_near(z[0], z[1], (z[2] + 3.0) * 1000):
            names.add(" ".join(re.sub(r"[^a-z ]+", " ", str(p.get("name") or "").lower()).split()))
    except Exception:  # noqa: BLE001
        return False
    return any(n and (want == n or want.startswith(n + " ")) for n in names)


def zip_ask(text: str | None) -> str | None:
    """The 5-digit ZIP when the typed place IS a ZIP: the ZIP alone ("19103", "19103-1234", "zip 19103") or a ZIP
    with words and no other number ("Philadelphia, PA 19103", "San Diego 92104", "5th ave 10003"). Not a ZIP (None):
    a full street address, which carries a house number and a street word ("1000 5th Ave, New York, NY 10028",
    "10001 Westheimer Rd"; the address path, the ZIP only a check); another number beside it; and a text that STARTS
    with five digits followed by words that are neither an ask ("92104 happy hour"), nor a state or a bundled city
    ("19103 Philadelphia"), nor a place on the map around that ZIP ("92104 North Park"): "10001 Westheimer" is a
    house number in Houston, not Manhattan's ZIP. Such a text is `zip_unclear` (a question, never Nominatim)."""
    t = (text or "").strip()
    ms = list(_ZIP_TOKEN.finditer(t))
    if len(ms) != 1 or is_address(t):
        return None
    m = ms[0]
    before, after = t[:m.start()], t[m.end():]
    if re.search(r"\d", before + " " + after):
        return None                      # a house number, a second code, "Apt 5": not a ZIP alone
    z = m.group(1)
    if not _LEAD_WORDS.match(before) or re.search(r"\bzip|\bpostal|\bpostcode", before, re.I):
        return z                         # words, then the ZIP ("San Diego, CA 92104"), or "ZIP 92104 ..."
    words = re.sub(r"[^a-z ]+", " ", _ZIP_WORDS.sub(" ", after).lower())
    words = " ".join(words.split())
    if not words or words_state(t) or any(words == c or words.startswith(c + " ") for c in _city_names()):
        return z
    if _deal_words(words) or _place_near_zip(words, z):
        return z
    return None


_ZIP_PHRASE = re.compile(r"(?:\b(?:in|near|around|at|by|for)\s+)?(?:\b(?:the\s+)?(?:zip(?:\s*code)?|zipcode|postal\s+"
                         r"code|postcode)\s*[:#]?\s*)?#?(?<![\d-])(\d{5})(?:-\d{4})?(?![\d-])", re.I)


def zip_in_words(q: str | None) -> tuple[str, str] | None:
    """(review of #86) An ask whose words carry one ZIP and no street address ("happy hour in 92104", "92104 tacos"):
    (the ZIP, the words without it and its "in / near / zip"). None otherwise. Pure."""
    t = q or ""
    if zip_ask(t) is None:               # "10001 Westheimer happy hour" is not a ZIP ask (zip_ask's rules)
        return None
    m = _ZIP_PHRASE.search(t)
    if not m:
        return None
    rest = " ".join((t[:m.start()] + " " + t[m.end():]).split())
    return m.group(1), rest


def zip_unclear(text: str | None) -> bool:
    """(review of #86) A 5-digit run that is neither a ZIP ask nor inside a full street address ("10001 Westheimer",
    "123 Main 92104", "10003 10011"): it is never sent to Nominatim, and the caller is asked which was meant."""
    t = text or ""
    return bool(zip_tokens(t)) and not is_address(t) and zip_ask(t) is None


def nominatim_ok(text: str | None) -> bool:
    """(review of #86) May this typed text be sent to Nominatim? Not when it holds a ZIP-shaped number, unless it is a
    full street address (the ZIP is then checked against the reading). The one gate in venues._search_places."""
    t = text or ""
    return not zip_tokens(t) or is_address(t)


def words_state(text: str | None) -> str | None:
    """The state the words name ("Philadelphia, PA 19103" -> "PA", "Springfield, Illinois" -> "IL"), or None: a state
    code at the end of a comma-separated part (upper case, or after a comma), else a state's full name as the last
    part's last words ("1600 Pennsylvania Ave NW, Washington" names no state: Pennsylvania is the avenue). Pure."""
    t = _ZIP_WORDS.sub(" ", _ZIP_TOKEN.sub(" ", text or ""))
    for m in re.finditer(r"(?:^|[\s,])([A-Za-z]{2})\.?\s*(?=,|$)", t.strip()):
        c = m.group(1).upper()
        if c in _STATES and (m.group(1).isupper() or "," in t):
            return c                     # a state code first: "Washington, DC 20001" is DC
    parts = [p for p in (re.sub(r"[^a-z ]+", " ", x.lower()).strip() for x in t.split(",")) if p]
    last = " " + " ".join(parts[-1].split()) + " " if parts else " "
    for code, name in _STATES.items():
        # "washington" alone is the city as often as the state, so it never decides
        if name != "washington" and last.endswith(f" {name} "):
            return code
    return None


# ------------------------------------------------------------------------------------------------ the file
def parse(raw: bytes | str) -> dict[str, tuple[float, float, float]]:
    """{zip: (lat, lon, equivalent radius km)} from the gazetteer text (tab separated, a header line; the last
    column name carries trailing blanks in some vintages). Territories dropped by ZIP range only (the point test is
    in `build`). Pure."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
    lines = text.splitlines()
    if not lines:
        return {}
    head = [h.strip().upper() for h in lines[0].split("\t")]
    try:
        gi, la, lo = head.index("GEOID"), head.index("INTPTLAT"), head.index("INTPTLONG")
    except ValueError:
        raise ValueError("not a Census ZCTA gazetteer file (no GEOID / INTPTLAT / INTPTLONG columns)") from None
    al = head.index("ALAND") if "ALAND" in head else None
    aw = head.index("AWATER") if "AWATER" in head else None
    out: dict[str, tuple[float, float, float]] = {}
    for ln in lines[1:]:
        p = [x.strip() for x in ln.split("\t")]
        if len(p) <= max(gi, la, lo):
            continue
        z = p[gi]
        if not re.fullmatch(r"\d{5}", z) or _TERRITORY.match(z):
            continue
        try:
            lat, lon = float(p[la]), float(p[lo])
        except ValueError:
            continue
        area = 0.0
        for i in (al, aw):
            if i is not None and i < len(p):
                try:
                    area += float(p[i])
                except ValueError:
                    pass
        out[z] = (round(lat, 5), round(lon, 5), round(math.sqrt(area / math.pi) / 1000.0, 1) if area > 0 else 0.0)
    return out


def read_raw(path: Path) -> bytes:
    """The gazetteer text from the downloaded zip, or a .txt the owner put there."""
    if str(path).endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".txt"))
            return z.read(name)
    return Path(path).read_bytes()


def build(raw: bytes | str) -> dict[str, tuple[float, float, float]]:
    """parse(), then only the points in the 50 states or DC (scope.in_us, offline)."""
    from . import scope
    return {z: v for z, v in parse(raw).items() if scope.in_us(v[0], v[1])}


def raw_files() -> list[Path]:
    """Candidate raw files in data/cache/census/: the downloaded zip first, then any ZCTA gazetteer .txt / .zip."""
    name = URL.rsplit("/", 1)[1]
    out = [CACHE_DIR / name, CACHE_DIR / name.replace(".zip", ".txt")]
    try:
        out += sorted(p for p in CACHE_DIR.glob("*Gaz_zcta*") if p not in out and p.suffix in (".zip", ".txt"))
    except OSError:
        pass
    return [p for p in out if p.exists()]


def zcta_file(fetch: bool = True) -> Path:
    """The gazetteer zip in data/cache/census/, downloaded once (like onboard.census_file) through
    atlas/thirdparty.py: www2.census.gov's robots.txt read first and honoured (thirdparty.ROBOTS), its pace, the
    refusal ladder, the request log. RuntimeError when it cannot be had; the owner can then put the file there."""
    from . import thirdparty as _tp
    have = raw_files()
    if have:
        return have[0]
    path = CACHE_DIR / URL.rsplit("/", 1)[1]
    if not fetch:
        raise FileNotFoundError(f"{path} is not downloaded yet")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    try:
        with open(part, "wb") as f:
            _tp.request(URL, "census-zcta", timeout=300, sink=f)
    except _tp.Unavailable as ex:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"Census ZCTA gazetteer not downloaded: {ex}") from None
    part.rename(path)
    return path


@lru_cache(maxsize=1)
def table() -> dict[str, tuple[float, float, float]]:
    """{zip: (lat, lon, radius_km)}: the committed seed, else the raw file in data/cache/census/, else {}."""
    try:
        d = json.loads(SEED.read_text())
        return {z: (float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else 0.0) for z, v in d["zcta"].items()}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    for p in raw_files():
        try:
            return build(read_raw(p))
        except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile):
            continue
    return {}


def source() -> str:
    """Where the table was read from (for a report): 'seed', 'raw' or 'none'."""
    if SEED.exists():
        return "seed"
    return "raw" if raw_files() else "none"


def lookup(zip5: str | None) -> tuple[float, float, float] | None:
    """(lat, lon, equivalent radius km) of the ZCTA, or None (not a ZCTA in the 50 states or DC)."""
    if not zip5 or not re.fullmatch(r"\d{5}", zip5):
        return None
    return table().get(zip5)


def search_radius_m(zip5: str | None) -> int | None:
    """(review of #86) The radius a ZIP ask searches when the caller set none: the ZCTA's equivalent radius rounded
    up to 100 m, bounded to ZIP_SEARCH_MIN_M..ZIP_SEARCH_MAX_M. None (the ask's usual 1.6 km circle, widened once to
    2.5 km) when that radius is no more than ZIP_SEARCH_MIN_M, or the ZIP is not in the table."""
    z = lookup(zip5)
    if z is None:
        return None
    r = int(math.ceil(z[2] * 10.0)) * 100
    if r <= ZIP_SEARCH_MIN_M:
        return None
    return min(ZIP_SEARCH_MAX_M, r)


def near_zip(zip5: str, lat: float, lon: float) -> bool | None:
    """For a typed ADDRESS naming this ZIP: is a geocoder's reading plausibly in it? None when the ZIP is not in
    the table (nothing to check against)."""
    z = lookup(zip5)
    if z is None:
        return None
    from . import store
    reach = (ADDRESS_ZIP_SLACK_KM + ADDRESS_ZIP_RADII * z[2]) * 1000.0
    return store.haversine_m(lat, lon, z[0], z[1]) <= reach


def write_seed(points: dict, out: Path, downloaded: str) -> None:
    """data/seed/zcta_points.json (ops/seeds/build_zcta_points.py)."""
    doc = {"source": URL, "vintage": VINTAGE, "downloaded": downloaded,
           "licence": "U.S. Government work, no copyright (17 U.S.C. 105); cite as U.S. Census Bureau, 2024 "
                      "Gazetteer Files, ZIP Code Tabulation Areas",
           "note": "ZCTA internal points (INTPTLAT / INTPTLONG), 5 decimals; r_km = sqrt((ALAND + AWATER) / pi), the "
                   "radius of a circle of the ZCTA's area. Only points in the 50 states and DC (atlas/zcta.py build).",
           "format": "zip -> [lat, lon, r_km]",
           "zcta": {z: list(points[z]) for z in sorted(points)}}
    buf = io.StringIO()
    json.dump(doc, buf, separators=(",", ":"))
    Path(out).write_text(buf.getvalue())
