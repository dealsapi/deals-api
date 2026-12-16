"""Built-in place gazetteer (offline) and distance.

Atlas reads a typed place here first (atlas/search.py and public.resolve_place call _catalog_landmark /
_landmark) before it asks the map geocoder (atlas/venues.geocode_place). Public mode (DEALFINDER_PUBLIC=1) accepts
neighbourhood slugs too."""
import math, os, re

# Well-known landmarks so common agent phrasings don't depend on a geocoder hit.
LANDMARKS = {
    "downtown brooklyn": (40.6928, -73.9903, "Downtown Brooklyn (Borough Hall)"),
    "borough hall": (40.6928, -73.9903, "Borough Hall, Brooklyn"),
    "williamsburg": (40.7144, -73.9566, "Williamsburg, Brooklyn"),
    "park slope": (40.6710, -73.9814, "Park Slope, Brooklyn"),
    "280 park ave": (40.7565, -73.9752, "280 Park Ave, Midtown East"),
    "midtown": (40.7549, -73.9840, "Midtown Manhattan"),
    "times square": (40.7580, -73.9855, "Times Square"),
    "nyu": (40.7295, -73.9965, "NYU Washington Square"),
    "utc san diego": (32.8708, -117.2108, "Westfield UTC, San Diego"),
    "utc": (32.8708, -117.2108, "Westfield UTC, San Diego"),
    "ucsd": (32.8801, -117.2340, "UC San Diego"),
    "gaslamp": (32.7116, -117.1601, "Gaslamp Quarter, San Diego"),
    "the loop": (41.8826, -87.6290, "The Loop, Chicago"),
    "downtown la": (34.0488, -118.2518, "Downtown Los Angeles"),
    "usc": (34.0224, -118.2851, "USC, Los Angeles"),
    "downtown houston": (29.7589, -95.3677, "Downtown Houston"),
    "salesforce tower": (37.7897, -122.3972, "Salesforce Tower, San Francisco"),
    "embarcadero center": (37.7949, -122.3987, "Embarcadero Center, San Francisco"),
    "union square, san francisco": (37.7880, -122.4075, "Union Square, San Francisco"),
    "union square sf": (37.7880, -122.4075, "Union Square, San Francisco"),
    "chase center": (37.7680, -122.3877, "Chase Center, San Francisco"),
    "fidi sf": (37.7946, -122.3999, "Financial District, San Francisco"),
    "financial district sf": (37.7946, -122.3999, "Financial District, San Francisco"),
    "east village": (40.7265, -73.9815, "East Village, Manhattan"),
    "upper west side": (40.7870, -73.9754, "Upper West Side, Manhattan"),
    "astoria": (40.7644, -73.9235, "Astoria, Queens"),
    "mission district": (37.7599, -122.4148, "Mission District, San Francisco"),
    "the mission": (37.7599, -122.4148, "Mission District, San Francisco"),
    "soma": (37.7785, -122.4056, "SoMa, San Francisco"),
    "marina district": (37.8037, -122.4368, "Marina District, San Francisco"),
    "santa monica": (34.0159, -118.4961, "Santa Monica"),
    "wicker park": (41.9088, -87.6796, "Wicker Park, Chicago"),
    "montrose": (29.7449, -95.3907, "Montrose, Houston"),
}


# Other names agents use for the same supported areas -> LANDMARKS key. Kept out of LANDMARKS so keyword_intent's
# substring scan of a user's note doesn't read "keep me in the loop" as Chicago. EXACT_ONLY entries must be the whole
# place text (optionally "the ..." or "... chicago"); the rest match as whole words anywhere in it. "fidi" alone is
# left out on purpose: it names both Manhattan's and San Francisco's Financial District. No Upper East Side entry
# exists in the gazetteer, so "ues" is not mapped either.
PLACE_ALIASES = {
    "loop": "the loop", "chicago loop": "the loop", "loop chicago": "the loop",
    "downtown los angeles": "downtown la", "dtla": "downtown la",
    "fidi sf": "financial district sf", "sf fidi": "financial district sf", "fidi san francisco": "financial district sf",
    "financial district san francisco": "financial district sf", "soma sf": "soma", "south of market": "soma",
    "uws": "upper west side", "mission sf": "mission district", "downtown bk": "downtown brooklyn",
}
EXACT_ONLY = {"loop"}


def nearest_landmark(lat: float, lon: float, max_m: float = 2500) -> str | None:
    """Label of the closest gazetteer entry within max_m of the point; else the closest named place inside a covered
    metro (METRO_PLACES) within 1.5 km ("Wrigley Field, Chicago" for a lat/lon at Wrigley); else None."""
    best = min(LANDMARKS.values(), key=lambda v: haversine_m(lat, lon, v[0], v[1]))
    if haversine_m(lat, lon, best[0], best[1]) <= max_m:
        return best[2]
    near = min(((haversine_m(lat, lon, la, lo), lab) for v in METRO_PLACES.values() for _, la, lo, lab in v),
               default=(None, None))
    return near[1] if near[0] is not None and near[0] <= 1500 else None


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class UnsupportedLocation(ValueError):
    pass


def supported_areas() -> list[str]:
    """Neighborhood slugs (as used in page URLs) plus landmark names, for error messages."""
    from .web import HOODS
    # a landmark that is a hood's own point under another name ("utc san diego" = utc, "union square, san francisco"
    # = union-square) is listed once, as the hood (Fable r9 nice-to-have 12)
    hood_pts = {tuple(LANDMARKS[k][:2]) for _, k in HOODS.values() if k in LANDMARKS}
    return sorted(HOODS) + sorted(k for k in LANDMARKS if k.replace(" ", "-") not in HOODS
                                  and tuple(LANDMARKS[k][:2]) not in hood_pts)


# Supported metros = the six cities with neighborhood pages (web.HOODS). Each gazetteer landmark belongs to the metro
# whose neighborhoods are nearest; a metro's box is its landmarks' extent plus METRO_PAD degrees (~28 km), which
# covers every serve radius. metro_of() reads them to tell which metro a gazetteer place belongs to.
METRO_PAD = 0.25


def metro_bboxes() -> dict[str, tuple[float, float, float, float]]:
    """{city slug: (min_lat, max_lat, min_lon, max_lon)} derived from LANDMARKS and web.HOODS."""
    from .web import HOODS
    pts: dict[str, list[tuple[float, float]]] = {}
    for city, key in HOODS.values():
        pts.setdefault(city, []).append(LANDMARKS[key][:2])
    centers = {c: (sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v)) for c, v in pts.items()}
    for lat, lon, _ in LANDMARKS.values():
        c = min(centers, key=lambda k: haversine_m(lat, lon, *centers[k]))
        if haversine_m(lat, lon, *centers[c]) < 100_000:
            pts[c].append((lat, lon))
    return {c: (min(p[0] for p in v) - METRO_PAD, max(p[0] for p in v) + METRO_PAD,
                min(p[1] for p in v) - METRO_PAD, max(p[1] for p in v) + METRO_PAD) for c, v in pts.items()}


def metro_of(lat, lon, boxes: dict | None = None) -> str | None:
    if lat is None or lon is None:
        return None
    for c, (a, b, w, e) in (boxes or metro_bboxes()).items():
        if a <= lat <= b and w <= lon <= e:
            return c
    return None


# ------------------------------------------------------------------------------------------------ city / state scope
# A gazetteer word names a place in ONE metro ("midtown" is Midtown Manhattan here), but the same word names places in
# other cities ("Midtown, Houston", "Midtown Atlanta", "East Village, San Diego"). Before a gazetteer hit is used, the
# text is read for the city or state it names; a hit whose metro differs from the one named is rejected, then the
# text is re-scoped to the metro it names (METRO_PLACES below) or answered as unsupported (spec 15.20).
METRO_WORDS = {  # words that name one covered metro
    "nyc": r"new york city|new york|\bnyc\b|manhattan|brooklyn|queens|the bronx|\bbronx\b|staten island",
    "sf": r"san francisco|\bsf\b|bay area|\bfrisco\b",
    "san-diego": r"san diego",
    "la": r"los angeles|\bl\.a\.(?=\s|,|$)|(?:,|\bin)\s*la\s*(?=,|$)",
    "chicago": r"chicago|chi-?town",
    "houston": r"houston|\bhtx\b",
}
_US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
    "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms",
    "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
    "new mexico": "nm", "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn",
    "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington state": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc", "washington dc": "dc", "washington d c": "dc"}
STATE_METROS = {"ny": {"nyc"}, "ca": {"sf", "san-diego", "la"}, "il": {"chicago"}, "tx": {"houston"}}
# Cities we do not cover. Not exhaustive: "<anything>, <state code>" outside our states and any state name are read
# too, so this list only has to catch a city written without its state ("Midtown Atlanta", "Seattle").
FOREIGN_CITIES = (
    "atlanta", "austin", "dallas", "fort worth", "san antonio", "el paso", "seattle", "tacoma", "spokane", "portland",
    "denver", "boulder", "boston", "cambridge ma", "miami", "orlando", "tampa", "jacksonville", "philadelphia", "philly",
    "pittsburgh", "detroit", "hoboken", "jersey city", "newark", "yonkers", "nashville", "memphis", "new orleans", "las vegas", "vegas", "reno", "phoenix", "tempe",
    "scottsdale", "tucson", "albuquerque", "salt lake city", "boise", "minneapolis", "st paul", "saint paul",
    "st louis", "st. louis", "saint louis", "kansas city", "omaha", "des moines", "milwaukee", "madison wi",
    "indianapolis", "cleveland", "cincinnati", "louisville", "charlotte", "raleigh", "durham",
    "richmond va", "virginia beach", "baltimore", "washington dc", "d.c.", "rochester",
    "albany", "syracuse", "providence", "hartford", "new haven", "honolulu", "anchorage", "sacramento", "fresno",
    "san jose", "bakersfield", "oklahoma city", "tulsa", "little rock", "birmingham", "savannah",
    "charleston", "greenville", "knoxville", "chattanooga", "baton rouge", "corpus christi", "lubbock", "laredo",
    "toronto", "vancouver", "montreal", "calgary", "london", "mexico city", "tijuana")
_STATE_CODES = set(_US_STATES.values())
# Words around a place name that are not another city ("Midtown office", "Astoria, near the N train").
_FILLER = re.compile(r"^(?:the|area|near|by|around|office|work|home|downtown|uptown|neighborhood|neighbourhood|"
                     r"district|side|east|west|north|south|usa|us|united states|my|our|place|apartment|apt|hotel|"
                     r"campus|station|stop|block|corner|please|asap|today|tonight|now|\d+\w*)$")


def _norm_place(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9,.' ]", " ", (text or "").lower().replace("’", "'")).split())


def named_scope(text: str) -> tuple[set[str], bool]:
    """(covered metros the text names, names a place we don't cover). "Midtown, Houston" -> ({houston}, False);
    "Midtown Atlanta" -> (set(), True); "Williamsburg, VA" -> (set(), True); "Astoria, Queens, NY" -> ({nyc}, False)."""
    t = _norm_place(text)
    metros = {m for m, rx in METRO_WORDS.items() if re.search(rx, t)}
    foreign = any(re.search(rf"(?<![a-z]){re.escape(c)}(?![a-z])", t) for c in FOREIGN_CITIES)
    for name, code in _US_STATES.items():
        if re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", t):
            if code not in STATE_METROS:
                foreign = True
            elif len(STATE_METROS[code]) == 1:
                metros |= STATE_METROS[code]
    for m in re.finditer(r",\s*([a-z]{2})\.?(?:\s+\d{5})?\s*(?=,|$)", t):  # "..., TX" / "..., WA 98101"
        code = m.group(1)
        if code in STATE_METROS:
            if len(STATE_METROS[code]) == 1:
                metros |= STATE_METROS[code]
        elif code in _STATE_CODES and not (code == "la" and "la" in metros):
            foreign = True  # ", LA" after a Los Angeles place is the city, not Louisiana
    return metros, foreign


def _landmark_metro(key: str) -> str | None:
    lat, lon, _ = LANDMARKS[key]
    return metro_of(lat, lon)


def _unknown_city_after(t: str, key: str) -> bool:
    """A comma clause right after the landmark that names an unknown place ("East Village, Des Moines"): not a street,
    not filler, not a covered metro. Without a comma, trailing words are read only through FOREIGN_CITIES."""
    m = re.search(rf"\b{re.escape(key)}\b\s*,\s*([a-z][a-z .']{{1,30}}?)\s*(?:,|$)", t)
    if not m:
        return False
    tail = m.group(1).strip(" .")
    if not tail or _FILLER.match(tail) or any(re.search(rx, tail) for rx in METRO_WORDS.values()):
        return False
    if re.search(r"\b(st|street|ave|avenue|blvd|rd|road|pl|place|sq|square|park|plaza|center|centre|tower|building|"
                 r"hall|station|campus|mall|market|floor|suite|bldg|ln|lane|way|dr|drive)\b", tail):
        return False
    if tail in _US_STATES or tail in _STATE_CODES:
        return False  # handled by named_scope
    if any(tail == k or tail in k.split() for k in LANDMARKS) or tail in METRO_PLACE_NAMES:
        return False  # "Midtown, Times Square": two names of one covered area
    return True


# Places inside a covered metro that are not one of our named areas. Coordinates: Nominatim results cached in
# data/cache/http (NYC, SF; read 2026-10-21) or the neighbourhood's approximate centre (OSM, read by hand 2026-10-26;
# good to ~1 km, enough to pick a search point). A name in several metros, or a common name ("Midtown", "Chinatown"),
# needs the city in the text (`ambiguous`). Whether we have data there is decided at lookup time (venue density).
METRO_PLACES: dict[str, list[tuple[str, float, float, str]]] = {
    "nyc": [("union square", 40.7361, -73.9902, "Union Square, Manhattan"), ("chelsea", 40.7465, -74.0015, "Chelsea, Manhattan"),
            ("chinatown", 40.7165, -73.9963, "Chinatown, Manhattan"), ("financial district", 40.7077, -74.0093, "Financial District, Manhattan"),
            ("fidi", 40.7077, -74.0093, "Financial District, Manhattan"), ("wall street", 40.7060, -74.0088, "Wall Street, Manhattan"),
            ("flatiron", 40.7411, -73.9896, "Flatiron, Manhattan"), ("gramercy", 40.7355, -73.9841, "Gramercy, Manhattan"),
            ("greenwich village", 40.7320, -73.9966, "Greenwich Village, Manhattan"), ("west village", 40.7342, -74.0056, "West Village, Manhattan"),
            ("hell's kitchen", 40.7644, -73.9924, "Hell's Kitchen, Manhattan"), ("hells kitchen", 40.7644, -73.9924, "Hell's Kitchen, Manhattan"),
            ("harlem", 40.8079, -73.9455, "Harlem, Manhattan"), ("east harlem", 40.7947, -73.9425, "East Harlem, Manhattan"),
            ("hudson yards", 40.7559, -74.0005, "Hudson Yards, Manhattan"), ("kips bay", 40.7395, -73.9771, "Kips Bay, Manhattan"),
            ("koreatown", 40.7476, -73.9865, "Koreatown, Manhattan"), ("little italy", 40.7193, -73.9982, "Little Italy, Manhattan"),
            ("lower east side", 40.7159, -73.9868, "Lower East Side, Manhattan"), ("meatpacking", 40.7408, -74.0081, "Meatpacking District, Manhattan"),
            ("murray hill", 40.7482, -73.9788, "Murray Hill, Manhattan"), ("noho", 40.7259, -73.9940, "NoHo, Manhattan"),
            ("nomad", 40.7447, -73.9883, "NoMad, Manhattan"), ("soho", 40.7229, -73.9988, "SoHo, Manhattan"),
            ("tribeca", 40.7154, -74.0093, "Tribeca, Manhattan"), ("upper east side", 40.7755, -73.9550, "Upper East Side, Manhattan"),
            ("ues", 40.7755, -73.9550, "Upper East Side, Manhattan"), ("washington heights", 40.8402, -73.9402, "Washington Heights, Manhattan"),
            ("morningside heights", 40.8100, -73.9625, "Morningside Heights, Manhattan"), ("battery park", 40.7028, -74.0158, "Battery Park, Manhattan"),
            ("grand central", 40.7527, -73.9772, "Grand Central, Manhattan"), ("penn station", 40.7506, -73.9935, "Penn Station, Manhattan"),
            ("rockefeller center", 40.7587, -73.9787, "Rockefeller Center, Manhattan"), ("bryant park", 40.7536, -73.9832, "Bryant Park, Manhattan"),
            ("empire state building", 40.7484, -73.9857, "Empire State Building, Manhattan"), ("world trade center", 40.7127, -74.0134, "World Trade Center, Manhattan"),
            ("columbia university", 40.8075, -73.9626, "Columbia University, Manhattan"), ("madison square garden", 40.7505, -73.9934, "Madison Square Garden, Manhattan"),
            ("brooklyn heights", 40.6961, -73.9950, "Brooklyn Heights, Brooklyn"), ("dumbo", 40.7029, -73.9901, "DUMBO, Brooklyn"),
            ("bushwick", 40.6943, -73.9187, "Bushwick, Brooklyn"), ("greenpoint", 40.7237, -73.9510, "Greenpoint, Brooklyn"),
            ("fort greene", 40.6908, -73.9766, "Fort Greene, Brooklyn"), ("clinton hill", 40.6897, -73.9653, "Clinton Hill, Brooklyn"),
            ("cobble hill", 40.6875, -73.9973, "Cobble Hill, Brooklyn"), ("carroll gardens", 40.6784, -73.9948, "Carroll Gardens, Brooklyn"),
            ("boerum hill", 40.6856, -73.9842, "Boerum Hill, Brooklyn"), ("prospect heights", 40.6779, -73.9685, "Prospect Heights, Brooklyn"),
            ("crown heights", 40.6675, -73.9436, "Crown Heights, Brooklyn"), ("bed stuy", 40.6834, -73.9412, "Bedford-Stuyvesant, Brooklyn"),
            ("bedford stuyvesant", 40.6834, -73.9412, "Bedford-Stuyvesant, Brooklyn"), ("red hook", 40.6751, -74.0096, "Red Hook, Brooklyn"),
            ("gowanus", 40.6792, -73.9885, "Gowanus, Brooklyn"), ("sunset park", 40.6442, -74.0076, "Sunset Park, Brooklyn"),
            ("bay ridge", 40.6320, -74.0232, "Bay Ridge, Brooklyn"), ("barclays center", 40.6826, -73.9754, "Barclays Center, Brooklyn"),
            ("long island city", 40.7455, -73.9485, "Long Island City, Queens"), ("lic", 40.7455, -73.9485, "Long Island City, Queens"),
            ("jackson heights", 40.7557, -73.8858, "Jackson Heights, Queens"), ("flushing", 40.7654, -73.8174, "Flushing, Queens"),
            ("forest hills", 40.7214, -73.8438, "Forest Hills, Queens"), ("sunnyside", 40.7433, -73.9196, "Sunnyside, Queens"),
            ("woodside", 40.7454, -73.9054, "Woodside, Queens"), ("ridgewood", 40.7081, -73.9142, "Ridgewood, Queens"),
            ("yankee stadium", 40.8296, -73.9262, "Yankee Stadium, Bronx"), ("citi field", 40.7571, -73.8458, "Citi Field, Queens"),
            ],  # Hoboken and Jersey City are other cities (NJ): not re-scoped into NYC
    "sf": [("castro", 37.7626, -122.4353, "Castro, San Francisco"), ("chinatown", 37.7943, -122.4064, "Chinatown, San Francisco"),
           ("dogpatch", 37.7607, -122.3892, "Dogpatch, San Francisco"), ("haight ashbury", 37.7700, -122.4470, "Haight-Ashbury, San Francisco"),
           ("haight", 37.7700, -122.4470, "Haight-Ashbury, San Francisco"), ("hayes valley", 37.7767, -122.4229, "Hayes Valley, San Francisco"),
           ("inner richmond", 37.7786, -122.4642, "Inner Richmond, San Francisco"), ("inner sunset", 37.7615, -122.4676, "Inner Sunset, San Francisco"),
           ("mission bay", 37.7708, -122.3912, "Mission Bay, San Francisco"), ("nob hill", 37.7945, -122.4156, "Nob Hill, San Francisco"),
           ("north beach", 37.8012, -122.4090, "North Beach, San Francisco"), ("russian hill", 37.8011, -122.4194, "Russian Hill, San Francisco"),
           ("pacific heights", 37.7925, -122.4382, "Pacific Heights, San Francisco"), ("potrero hill", 37.7605, -122.4009, "Potrero Hill, San Francisco"),
           ("noe valley", 37.7502, -122.4337, "Noe Valley, San Francisco"), ("fisherman's wharf", 37.8080, -122.4177, "Fisherman's Wharf, San Francisco"),
           ("fishermans wharf", 37.8080, -122.4177, "Fisherman's Wharf, San Francisco"), ("oracle park", 37.7786, -122.3893, "Oracle Park, San Francisco"),
           ("tenderloin", 37.7847, -122.4141, "Tenderloin, San Francisco"), ("civic center", 37.7793, -122.4193, "Civic Center, San Francisco"),
           ("japantown", 37.7854, -122.4294, "Japantown, San Francisco"), ("financial district", 37.7936, -122.3989, "Financial District, San Francisco"),
           ("union square", 37.7880, -122.4075, "Union Square, San Francisco"), ("oakland", 37.8044, -122.2712, "Oakland"),
           ("berkeley", 37.8715, -122.2730, "Berkeley")],
    "san-diego": [("la jolla", 32.8470, -117.2740, "La Jolla, San Diego"), ("east village", 32.7110, -117.1530, "East Village, San Diego"),
                  ("little italy", 32.7240, -117.1690, "Little Italy, San Diego"), ("north park", 32.7470, -117.1300, "North Park, San Diego"),
                  ("hillcrest", 32.7480, -117.1640, "Hillcrest, San Diego"), ("pacific beach", 32.7976, -117.2405, "Pacific Beach, San Diego"),
                  ("ocean beach", 32.7490, -117.2490, "Ocean Beach, San Diego"), ("mission valley", 32.7680, -117.1600, "Mission Valley, San Diego"),
                  ("old town", 32.7540, -117.1970, "Old Town, San Diego"), ("point loma", 32.7230, -117.2280, "Point Loma, San Diego"),
                  ("petco park", 32.7076, -117.1570, "Petco Park, San Diego"), ("balboa park", 32.7341, -117.1446, "Balboa Park, San Diego"),
                  ("mission beach", 32.7700, -117.2520, "Mission Beach, San Diego"), ("sorrento valley", 32.9000, -117.2300, "Sorrento Valley, San Diego"),
                  ("kearny mesa", 32.8240, -117.1550, "Kearny Mesa, San Diego"), ("convoy", 32.8240, -117.1550, "Convoy District, San Diego"),
                  ("torrey pines", 32.8990, -117.2450, "Torrey Pines, San Diego"), ("sdsu", 32.7757, -117.0719, "SDSU, San Diego"),
                  ("downtown san diego", 32.7157, -117.1611, "Downtown San Diego"), ("coronado", 32.6859, -117.1831, "Coronado"),
                  ("university city", 32.8672, -117.2136, "University City, San Diego"), ("del mar", 32.9595, -117.2653, "Del Mar")],
    "la": [("koreatown", 34.0618, -118.3009, "Koreatown, Los Angeles"), ("ktown", 34.0618, -118.3009, "Koreatown, Los Angeles"),
           ("hollywood", 34.0928, -118.3287, "Hollywood, Los Angeles"), ("west hollywood", 34.0900, -118.3617, "West Hollywood"),
           ("weho", 34.0900, -118.3617, "West Hollywood"), ("silver lake", 34.0869, -118.2702, "Silver Lake, Los Angeles"),
           ("echo park", 34.0782, -118.2606, "Echo Park, Los Angeles"), ("los feliz", 34.1063, -118.2848, "Los Feliz, Los Angeles"),
           ("venice", 33.9850, -118.4695, "Venice, Los Angeles"), ("culver city", 34.0211, -118.3965, "Culver City"),
           ("westwood", 34.0635, -118.4455, "Westwood, Los Angeles"), ("ucla", 34.0689, -118.4452, "UCLA, Los Angeles"),
           ("beverly hills", 34.0736, -118.4004, "Beverly Hills"), ("arts district", 34.0400, -118.2330, "Arts District, Los Angeles"),
           ("little tokyo", 34.0500, -118.2400, "Little Tokyo, Los Angeles"), ("chinatown", 34.0623, -118.2383, "Chinatown, Los Angeles"),
           ("fairfax", 34.0760, -118.3610, "Fairfax, Los Angeles"), ("mid wilshire", 34.0620, -118.3300, "Mid-Wilshire, Los Angeles"),
           ("pasadena", 34.1478, -118.1445, "Pasadena"), ("long beach", 33.7701, -118.1937, "Long Beach"),
           ("burbank", 34.1808, -118.3090, "Burbank"), ("glendale", 34.1425, -118.2551, "Glendale"),
           ("staples center", 34.0430, -118.2673, "Crypto.com Arena, Los Angeles"), ("crypto.com arena", 34.0430, -118.2673, "Crypto.com Arena, Los Angeles"),
           ("la live", 34.0450, -118.2665, "L.A. Live, Los Angeles"), ("exposition park", 34.0170, -118.2870, "Exposition Park, Los Angeles"),
           ("highland park", 34.1115, -118.1920, "Highland Park, Los Angeles"), ("brentwood", 34.0520, -118.4730, "Brentwood, Los Angeles"),
           ("marina del rey", 33.9803, -118.4517, "Marina del Rey")],
    "chicago": [("wrigley field", 41.9484, -87.6553, "Wrigley Field, Chicago"), ("wrigleyville", 41.9478, -87.6550, "Wrigleyville, Chicago"),
                ("lakeview", 41.9400, -87.6530, "Lakeview, Chicago"), ("lake view", 41.9400, -87.6530, "Lakeview, Chicago"),
                ("lincoln park", 41.9214, -87.6513, "Lincoln Park, Chicago"), ("river north", 41.8924, -87.6341, "River North, Chicago"),
                ("gold coast", 41.9050, -87.6270, "Gold Coast, Chicago"), ("streeterville", 41.8927, -87.6200, "Streeterville, Chicago"),
                ("west loop", 41.8826, -87.6487, "West Loop, Chicago"), ("south loop", 41.8569, -87.6270, "South Loop, Chicago"),
                ("logan square", 41.9231, -87.7093, "Logan Square, Chicago"), ("bucktown", 41.9200, -87.6800, "Bucktown, Chicago"),
                ("pilsen", 41.8556, -87.6563, "Pilsen, Chicago"), ("chinatown", 41.8517, -87.6338, "Chinatown, Chicago"),
                ("hyde park", 41.7943, -87.5907, "Hyde Park, Chicago"), ("magnificent mile", 41.8948, -87.6243, "Magnificent Mile, Chicago"),
                ("mag mile", 41.8948, -87.6243, "Magnificent Mile, Chicago"), ("millennium park", 41.8826, -87.6226, "Millennium Park, Chicago"),
                ("old town", 41.9110, -87.6380, "Old Town, Chicago"), ("andersonville", 41.9800, -87.6680, "Andersonville, Chicago"),
                ("ukrainian village", 41.8990, -87.6870, "Ukrainian Village, Chicago"), ("fulton market", 41.8866, -87.6520, "Fulton Market, Chicago"),
                ("navy pier", 41.8917, -87.6086, "Navy Pier, Chicago"), ("soldier field", 41.8623, -87.6167, "Soldier Field, Chicago"),
                ("united center", 41.8807, -87.6742, "United Center, Chicago"), ("river west", 41.8930, -87.6510, "River West, Chicago")],
    "houston": [("midtown", 29.7425, -95.3770, "Midtown, Houston"), ("museum district", 29.7220, -95.3900, "Museum District, Houston"),
                ("the heights", 29.7980, -95.3980, "The Heights, Houston"), ("houston heights", 29.7980, -95.3980, "The Heights, Houston"),
                ("heights", 29.7980, -95.3980, "The Heights, Houston"), ("river oaks", 29.7560, -95.4150, "River Oaks, Houston"),
                ("galleria", 29.7390, -95.4630, "Galleria, Houston"), ("uptown", 29.7500, -95.4600, "Uptown, Houston"),
                ("rice village", 29.7160, -95.4140, "Rice Village, Houston"), ("medical center", 29.7070, -95.4010, "Texas Medical Center, Houston"),
                ("texas medical center", 29.7070, -95.4010, "Texas Medical Center, Houston"), ("eado", 29.7530, -95.3500, "EaDo, Houston"),
                ("east downtown", 29.7530, -95.3500, "EaDo, Houston"), ("washington avenue", 29.7690, -95.3920, "Washington Avenue, Houston"),
                ("minute maid park", 29.7573, -95.3555, "Minute Maid Park, Houston"), ("toyota center", 29.7508, -95.3621, "Toyota Center, Houston"),
                ("nrg stadium", 29.6847, -95.4107, "NRG Stadium, Houston"), ("upper kirby", 29.7380, -95.4170, "Upper Kirby, Houston"),
                ("rice university", 29.7174, -95.4018, "Rice University, Houston"), ("university of houston", 29.7199, -95.3422, "University of Houston"),
                ("chinatown", 29.7050, -95.5440, "Chinatown, Houston")],
}
# Common names that name places in many cities: used only when the text also names the metro.
AMBIGUOUS_PLACES = {"midtown", "east village", "chinatown", "koreatown", "little italy", "financial district", "fidi",
                    "union square", "old town", "uptown", "heights", "the heights", "arts district", "hyde park",
                    "lincoln park", "highland park", "venice", "glendale", "pasadena", "richmond", "galleria",
                    "medical center", "civic center", "west village", "harlem", "chelsea", "convoy", "ucla", "lic",
                    "sunnyside", "woodside", "brentwood", "haight", "university city", "del mar", "coronado"}
METRO_PLACE_NAMES = {n for v in METRO_PLACES.values() for n, *_ in v}
def metro_place(text: str, metros: set[str] | None = None) -> tuple[str, tuple[float, float, str]] | None:
    """(metro, (lat, lon, label)) for a place inside a gazetteer metro that is not one of our named areas: the
    place's own point. `metros` = the metros the text names; an ambiguous name needs one."""
    t = _norm_place(text).replace("-", " ")
    hits = []
    for metro, places in METRO_PLACES.items():
        for name, lat, lon, label in places:
            if re.search(rf"(?<![a-z']){re.escape(name)}(?![a-z'])", t):
                hits.append((len(name), metro, name, lat, lon, label))
    if not hits:
        return None
    if metros:
        hits = [h for h in hits if h[1] in metros]
    else:
        where: dict = {}
        for h in hits:
            where.setdefault(h[2], set()).add(h[1])
        hits = [h for h in hits if h[2] not in AMBIGUOUS_PLACES and len(where[h[2]]) == 1]
    if not hits:
        return None
    _, metro, name, lat, lon, label = max(hits)
    return metro, (lat, lon, label)


def metro_named(text: str) -> str | None:
    """The one covered metro a place text points at: by its city/state words, else a METRO_PLACES name found in only
    one metro ("Wrigley Field" -> chicago). Used by the unsupported-area say ("Within Chicago we cover ...")."""
    metros, foreign = named_scope(text)
    if len(metros) == 1 and not foreign:
        return next(iter(metros))
    if metros or foreign:
        return None
    t = _norm_place(text).replace("-", " ")
    found = {metro for metro, places in METRO_PLACES.items() for name, *_ in places
             if name not in AMBIGUOUS_PLACES and re.search(rf"(?<![a-z']){re.escape(name)}(?![a-z'])", t)}
    return next(iter(found)) if len(found) == 1 else None


def _gazetteer(t: str):
    for k in sorted(LANDMARKS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(k)}\b", t):
            return k
    flat = " ".join(re.sub(r"[^a-z0-9 ]", " ", t.replace(".", "")).split())
    for k in sorted(PLACE_ALIASES, key=len, reverse=True):
        hit = flat in (k, f"the {k}", f"{k} chicago") if k in EXACT_ONLY else re.search(rf"\b{re.escape(k)}\b", flat)
        if hit:
            return PLACE_ALIASES[k]
    return None


def _landmark(text: str):
    """(lat, lon, label) from the built-in gazetteer, or None (see _catalog_landmark)."""
    return _catalog_landmark(text)


def _catalog_landmark(text: str):
    """(lat, lon, label) for a place text, or None. A gazetteer hit is used only when the text names no other city or
    state ("Midtown, Houston" is not Midtown Manhattan); then a place inside the metro the text names resolves through
    METRO_PLACES (its own point, or the nearest covered area); anything else is None (unsupported)."""
    t = (text or "").strip().lower()
    if os.environ.get("DEALFINDER_PUBLIC") == "1":
        from .web import HOODS
        if t in HOODS:
            return LANDMARKS[HOODS[t][1]]
        t = re.sub(r"[-_]+", " ", t)
    t = t.replace("’", "'")
    metros, foreign = named_scope(t)
    k = _gazetteer(t)
    if k is not None:
        lm = _landmark_metro(k)
        rest = t.replace(k, " ")  # the landmark's own words ("utc san diego") are not a second city
        r_metros, r_foreign = named_scope(rest)
        if not r_foreign and (not r_metros or r_metros == {lm}) and not _unknown_city_after(t, k):
            return LANDMARKS[k]
        metros, foreign = r_metros, r_foreign
    if foreign and not metros:
        return None
    hit = metro_place(t, metros or None)
    if hit and (not metros or hit[0] in metros):
        return hit[1]
    return None
