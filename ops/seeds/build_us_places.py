"""Write data/seed/us_places.json: every Census place (incorporated city, town, village, borough, and census-designated
place) in the 50 states and DC, with a centre and a size, for typed "City, ST" places (atlas/places.py; docs/DECISIONS.md
"US cities and towns offline"), and under "towns" the names people give their town that are no Census place (docs/
DECISIONS.md "Town names that are no Census place"): Census county subdivisions that are towns and townships and lie where
the venue addresses of ours that name them are, then the other towns our venue addresses name.

    .venv/bin/python ops/seeds/build_us_places.py [PLACE_ZIP] [OSM_EXTRACT] [--downloaded YYYY-MM-DD]
        [--cousub=COUSUB_ZIP] [--venues=ATLAS_DB] [--keep-places]

--keep-places writes the towns again and leaves the places as the seed file has them (a newer extract moves centres).

COUSUB_ZIP is the county subdivision file of the same family, by default next to PLACE_ZIP:
https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_cousub_500k.zip. ATLAS_DB (default data/atlas.db) is opened
read-only.

PLACE_ZIP is the Census Bureau's 2024 cartographic boundary file of places, 1:500,000, the file `jobs onboard` already
downloads (onboard.census_file, data/cache/census/cb_2024_us_place_500k.zip; U.S. Census Bureau, public domain):
https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip. OSM_EXTRACT is the local OpenStreetMap
extract the map already uses (data/cache/osm_extract.sqlite, built by `jobs osm-extract` from the Geofabrik US file;
ODbL). Nothing is downloaded here: the files must already be on disk. Stdlib only.

Each place gets:
  * its name and aliases (the Census name without "(balance)" or a government type, a name in brackets, the first
    name of a consolidated government: "Nashville-Davidson metropolitan government (balance)" -> "Nashville");
  * a centre: the middle of the densest square kilometre of food and drink venues inside the place's outline (the
    OSM extract; at least DENSE_MIN venues), which is where a city's downtown or main street is; else a point inside
    the outline at or near its centroid;
  * its equivalent radius (land area / pi, square-rooted), and for the 200 benchmark cities of
    data/seed/city_bounds.json their 2024 population (for "Portland" alone: the far larger one).
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import sys
import unicodedata
import zipfile
from collections import Counter
from datetime import date
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import onboard  # noqa: E402  (read_dbf / read_shp: the stdlib shapefile reader)
from dealfinder.atlas.places import norm as places_norm  # noqa: E402

OUT = ROOT / "data" / "seed" / "us_places.json"
CELL_DEG = 0.01            # about 1.1 km of latitude
DENSE_MIN = 15             # venues in the densest cell, else the outline's own centre
NEAR_M = 700               # the centre is the mean of the venues this close to the densest cell's middle
STATES = set(onboard._STATES) - {"PR"}
# LSAD: plantation, town, township, charter township. The others (CCDs, districts, precincts) are no town's name
SUBDIVISIONS = {"39", "43", "44", "49"}
ADDRESS_MIN = 10                     # venues naming a town in their address before it is one
ADDRESS_SPREAD_KM = 12               # ... with four in five of them this close to their median point, else no one place;
                                     # and a subdivision is that town only with its centre this close to it
BORDER_KM = 25                       # ... and not beside that name in another state: that is it, with the state wrong
_STREET = re.compile(r"(?i)^(?:suite|ste|unit)\b|^(?:north|south|east|west)$|\b(?:street|st|avenue|ave|road|rd|boulevard|blvd|suite|mall|plaza)\.?$")
_STATE_ZIP = re.compile(r"(?:^|\s)([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?$")
INCORPORATED_NOT = {"57"}  # LSAD 57: census-designated place (not incorporated)
GOV_WORDS = (" city (balance)", "consolidated government", "metropolitan government", "metro government", "unified government",
             "urban county", "(balance)")


def fix_text(s: str) -> str:
    """read_dbf decodes latin-1; the file is UTF-8 (its .cpg)."""
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return s


def ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def aliases(name: str, lsad: str) -> tuple[str, list[str]]:
    """(display name, other names people type)."""
    n = name
    for w in GOV_WORDS:
        n = n.replace(w, "")
    n = " ".join(n.split()).strip(" -/")
    out: list[str] = []
    if "(" in n and n.endswith(")"):
        inner = n[n.index("(") + 1:-1].strip()
        outer = n[:n.index("(")].strip()
        out += [outer, inner]
        n = outer if lsad != "25" or not inner else n
    if (lsad in ("00", "UG", "UC", "MG", "CG") or name != n) and any(c in n for c in "-/"):
        first = n.replace("/", "-").split("-")[0].strip()
        if len(first) > 2:
            out.append(first)
    if n.startswith("Urban ") and lsad == "57":
        out.append(n[len("Urban "):])                       # "Urban Honolulu" CDP is Honolulu
    if n.endswith(" City") and n.count(" ") >= 1 and lsad == "25":
        pass                                                # "Boise City", "Carson City": the name people type
    display = out[0] if out and "(" in n else n
    al = sorted({a for a in out if a and a != display})
    return display, al


def ring_area(r) -> float:
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(r, r[1:] + r[:1])) / 2.0


def inside(rings, lon: float, lat: float) -> bool:
    c = False
    for r in rings:
        j = len(r) - 1
        for i in range(len(r)):
            xi, yi = r[i]
            xj, yj = r[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
                c = not c
            j = i
    return c


def inner_point(rings) -> tuple[float, float]:
    """(lat, lon): the area centroid of the largest ring when it lies inside the outline, else the middle of the
    widest inside stretch of a horizontal line through the largest ring's middle latitude."""
    big = max(rings, key=lambda r: abs(ring_area(r)))
    a = ring_area(big)
    if abs(a) > 1e-12:
        cx = sum((x0 + x1) * (x0 * y1 - x1 * y0) for (x0, y0), (x1, y1) in zip(big, big[1:] + big[:1])) / (6 * a)
        cy = sum((y0 + y1) * (x0 * y1 - x1 * y0) for (x0, y0), (x1, y1) in zip(big, big[1:] + big[:1])) / (6 * a)
        if inside(rings, cx, cy):
            return cy, cx
    ys = sorted(y for _, y in big)
    y = (ys[0] + ys[-1]) / 2
    xs = []
    for r in rings:
        for (x0, y0), (x1, y1) in zip(r, r[1:] + r[:1]):
            if (y0 > y) != (y1 > y):
                xs.append(x0 + (y - y0) * (x1 - x0) / (y1 - y0))
    xs.sort()
    best = max(((xs[i + 1] - xs[i], (xs[i] + xs[i + 1]) / 2) for i in range(0, len(xs) - 1, 2)), default=None)
    if best:
        return y, best[1]
    x, yy = big[0]
    return yy, x


ORDER = ("downtown", "circle", "dense", "inner")
DOWNTOWN = ("downtown", "central business district", "historic downtown", "downtown historic district")


def venue_grid(extract: Path) -> tuple[dict, list, list]:
    """(food-venue grid {cell: [index]}, venue points, downtown place nodes [(name lower, lat, lon)])."""
    from dealfinder.atlas import osm_extract
    grid: dict[tuple[int, int], list[int]] = {}
    pts: list[tuple[float, float]] = []
    downs: list[tuple[str, float, float]] = []
    con = sqlite3.connect(f"file:{extract}?mode=ro", uri=True)
    for lat, lon, tags in con.execute("SELECT lat, lon, tags FROM el"):
        try:
            t = json.loads(tags)
        except ValueError:
            continue
        if lat is None:
            continue
        if t.get("place") in ("suburb", "neighbourhood", "quarter"):
            n = ascii_fold(str(t.get("name") or "")).lower().strip()
            if n.startswith("downtown") or n.endswith(" downtown") or n in DOWNTOWN:
                downs.append((n, lat, lon))
            continue
        if not osm_extract.venue_kind(t):
            continue
        grid.setdefault((math.floor(lat / CELL_DEG), math.floor(lon / CELL_DEG)), []).append(len(pts))
        pts.append((lat, lon))
    con.close()
    return grid, pts, downs


def downtown_node(rings, name: str, downs) -> tuple[float, float] | None:
    """An OpenStreetMap place node named "Downtown", "Downtown <name>", "<name> Downtown", "Central Business
    District" or "Historic Downtown" inside the outline; with several, one carrying the city's own name first."""
    nm = ascii_fold(name).lower()
    xs = [x for r in rings for x, _ in r]
    ys = [y for r in rings for _, y in r]
    s, n, w, e = min(ys), max(ys), min(xs), max(xs)
    got = []
    for dn, la, lo in downs:
        if not (s <= la <= n and w <= lo <= e):
            continue
        own = dn in (f"downtown {nm}", f"{nm} downtown", f"downtown {nm} historic district")
        if not (own or dn in DOWNTOWN):
            continue
        if inside(rings, lo, la):
            got.append((0 if own else 1, 0 if dn == "downtown" else 1, la, lo))
    if not got:
        return None
    _, _, la, lo = min(got)
    return la, lo


def dense_centre(rings, grid, pts) -> tuple[float, float, int] | None:
    xs = [x for r in rings for x, _ in r]
    ys = [y for r in rings for _, y in r]
    cells = []
    for i in range(math.floor(min(ys) / CELL_DEG), math.floor(max(ys) / CELL_DEG) + 1):
        for j in range(math.floor(min(xs) / CELL_DEG), math.floor(max(xs) / CELL_DEG) + 1):
            n = len(grid.get((i, j), ()))
            if n >= DENSE_MIN:
                cells.append((n, i, j))
    for n, i, j in sorted(cells, reverse=True)[:6]:
        mid = ((i + 0.5) * CELL_DEG, (j + 0.5) * CELL_DEG)
        if not inside(rings, mid[1], mid[0]):
            continue
        near = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for k in grid.get((i + di, j + dj), ()):
                    la, lo = pts[k]
                    dy = (la - mid[0]) * 111_000
                    dx = (lo - mid[1]) * 111_000 * math.cos(math.radians(mid[0]))
                    if dx * dx + dy * dy <= NEAR_M * NEAR_M:
                        near.append((la, lo))
        if near:
            return sum(p[0] for p in near) / len(near), sum(p[1] for p in near) / len(near), n
    return None


def _km(a, b, c, d) -> float:
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def merge_cores(rows: list) -> int:
    """Two incorporated places of one name in one state, the smaller one's centre inside the larger's radius (the old
    city inside its consolidated government: "Louisville city" inside "Louisville/Jefferson County metro government
    (balance)"): one row, with the larger one's size, population and aliases and the smaller one's centre (the
    historic core). Returns how many rows were merged away."""
    by: dict[str, list] = {}
    for r in rows:
        if r[1] == "i":
            by.setdefault(r[0].lower(), []).append(r)
    gone = []
    for same in by.values():
        if len(same) != 2:
            continue
        big, small = sorted(same, key=lambda r: -r[4])
        if _km(big[2], big[3], small[2], small[3]) <= big[4]:
            big[2], big[3] = small[2], small[3]
            gone.append(small)
    for g in gone:
        rows.remove(g)
    return len(gone)


def subdivisions(zpath: Path, taken: set, grid, pts) -> dict:
    """{(norm name, state): [row]} of the county subdivisions that are towns or townships, without the names a Census
    place has in the state (the place wins)."""
    z = zipfile.ZipFile(zpath)
    base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
    out: dict = {}
    for d, rings in zip(onboard.read_dbf(z.read(base + ".dbf")), onboard.read_shp(z.read(base + ".shp"))):
        st, lsad, name = d.get("STUSPS"), d.get("LSAD", ""), fix_text(d.get("NAME", ""))
        key = (places_norm(name), st)
        if st not in STATES or lsad not in SUBDIVISIONS or not rings or key in taken or any(c.isdigit() for c in name):
            continue
        lat, lon = (dense_centre(rings, grid, pts) or inner_point(rings))[:2]
        r_km = math.sqrt(max(0, int(d.get("ALAND") or 0)) / math.pi) / 1000
        out.setdefault(key, []).append([name, round(lat, 3), round(lon, 3), round(r_km, 1)])
    return out


def named_subdivisions(subs: dict, said: dict) -> dict:
    """{(norm name, state): (state, row)} of the subdivisions the venue addresses mean: of those with the name in the
    state, the one nearest the median point of the venues naming it (so one bad coordinate moves nothing), and only
    within ADDRESS_SPREAD_KM of that point. A name no address has, or only far from each of its subdivisions, is left
    to address_towns: a township elsewhere in the state is a wrong place. Pure."""
    out = {}
    for (name, st), rows in subs.items():
        at = said.get((name, st), []) + said.get((f"{name} township", st), [])
        if not at:
            continue
        lat, lon = median(a[0] for a in at), median(a[1] for a in at)
        row = min(rows, key=lambda r: _km(lat, lon, r[1], r[2]))
        if _km(lat, lon, row[1], row[2]) <= ADDRESS_SPREAD_KM:
            out[(name, st)] = (st, row)
    return out


def address_town(addr: str) -> tuple[str | None, str | None]:
    """(town, state or None) a venue's address names: "1 A St, Edison, NJ 08817" -> ("Edison", "NJ"); "1 A St, Kent" ->
    ("Kent", None); (None, None) when it names no town. Pure."""
    parts = [p.strip(" .") for p in addr.split(",") if p.strip(" .")]
    if parts and parts[-1].lower() in ("us", "usa", "united states"):
        parts.pop()
    state = None
    m = _STATE_ZIP.search(parts[-1]) if parts else None
    if m:
        state = m[1]
        parts[-1] = parts[-1][:m.start()].strip()
        parts = [p for p in parts if p]
    elif parts and re.fullmatch(r"\d{5}(?:-\d{4})?", parts[-1]):
        parts.pop()
    if len(parts) < 2 or any(c.isdigit() for c in parts[-1]) or len(parts[-1]) < 3 or _STREET.search(parts[-1]):
        return None, None
    return parts[-1], state


def venue_towns(db: Path) -> dict:
    """{(norm name, state): [(lat, lon, spelling)]} of the towns the store's venue addresses name."""
    from dealfinder.atlas import chain_regions
    got: dict = {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for addr, lat, lon in con.execute("SELECT addr, lat, lon FROM venues WHERE addr LIKE '%,%'"):
        town, st = address_town(addr)
        if not town:
            continue
        st = st or chain_regions.state_at(round(lat, 3), round(lon, 3))
        if st in STATES:
            got.setdefault((places_norm(town), st), []).append((lat, lon, town))
    con.close()
    return got


def address_towns(got: dict, taken: set, rows: list) -> dict:
    """{(norm name, state): (state, row)} of the towns of `got` (venue_towns) that ADDRESS_MIN or more venues name,
    centred on the venues' median point, without the names already `taken`, and without a name another state has
    beside it, as a Census row or with more venues (a venue across a state line whose address names no state:
    "Hoboken, NY", "Bronx, NJ"). `rows`: the Census rows, [state, name, lat, lon, r_km]."""
    census: dict = {}
    for r in rows:
        census.setdefault(places_norm(r[1]), []).append(r)
    middle = {k: (median(a[0] for a in at), median(a[1] for a in at), len(at)) for k, at in got.items()}
    states: dict = {}
    for name, st in got:
        states.setdefault(name, []).append(st)
    out = {}
    for key, at in got.items():
        if len(at) < ADDRESS_MIN or key in taken or not key[0]:
            continue
        lat, lon, n = middle[key]
        far = sorted(_km(lat, lon, a[0], a[1]) for a in at)[n * 4 // 5]
        if far > ADDRESS_SPREAD_KM or any(r[0] != key[1] and _km(lat, lon, r[2], r[3]) <= r[4] + BORDER_KM
                                          for r in census.get(key[0], ())):
            continue
        if any(m > n and _km(lat, lon, la, lo) <= BORDER_KM
               for la, lo, m in (middle[(key[0], st)] for st in states[key[0]])):
            continue
        spelt = Counter(a[2] for a in at)
        name = max(sorted(spelt), key=lambda s: (not s.isupper() and not s.islower(), spelt[s]))
        out[key] = (key[1], [name, round(lat, 3), round(lon, 3), round(far, 1)])
    return out


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    day = next((argv[i + 1] for i, a in enumerate(argv) if a == "--downloaded" and i + 1 < len(argv)), None)
    zpath = Path(args[0]) if args else onboard.census_file(fetch=False)
    extract = Path(args[1]) if len(args) > 1 else ROOT / "data" / "cache" / "osm_extract.sqlite"
    cmp_path = next((a.split("=", 1)[1] for a in argv if a.startswith("--compare=")), None)
    compare: dict | None = {} if cmp_path else None
    bench, circles = {}, {}
    for geoid, c in json.loads((ROOT / "data" / "seed" / "city_bounds.json").read_text())["cities"].items():
        bench[geoid] = (c["name"], int(c.get("population_2024") or 0))
        circles[geoid] = (float(c["circle"]["lat"]), float(c["circle"]["lon"]))
    grid, pts, downs = venue_grid(extract)
    z = zipfile.ZipFile(zpath)
    base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
    recs = onboard.read_dbf(z.read(base + ".dbf"))
    places: dict[str, list] = {}
    used: dict[str, int] = {}
    for d, rings in zip(recs, onboard.read_shp(z.read(base + ".shp"))):
        st = d.get("STUSPS") or onboard._FIPS.get(d.get("STATEFP", ""), "")
        if st not in STATES or not rings:
            continue
        name = fix_text(d.get("NAME", ""))
        lsad = d.get("LSAD", "")
        display, al = aliases(name, lsad)
        geoid = d.get("GEOID")
        pop = 0
        if geoid in bench:
            bname, pop = bench[geoid]
            if bname != display:
                al = sorted(set(al) | {display}) if display.lower() != bname.lower() else al
                display = bname
        if display.endswith(" CDP"):
            display = display[:-4]
        if display.startswith("Urban ") and lsad in INCORPORATED_NOT:
            al = sorted(set(al) | {display})
            display = display[len("Urban "):]                # "Urban Honolulu" CDP is Honolulu
        fold = ascii_fold(display)
        if fold != display:
            al = sorted(set(al) | {fold})
        al = [a for a in al if a.lower() != display.lower()]
        cands = {"downtown": downtown_node(rings, display, downs),
                 "circle": circles.get(geoid),
                 "dense": (dense_centre(rings, grid, pts) or (None, None))[:2],
                 "inner": inner_point(rings)}
        cands["dense"] = cands["dense"] if cands["dense"][0] is not None else None
        how = next(k for k in ORDER if cands.get(k))
        lat, lon = cands[how]
        used[how] = used.get(how, 0) + 1
        if compare is not None and geoid in bench:
            compare[f"{display}, {st}"] = {k: v for k, v in cands.items() if v}
        r_km = math.sqrt(max(0, int(d.get("ALAND") or 0)) / math.pi) / 1000
        row = [display, "c" if lsad in INCORPORATED_NOT else "i", round(lat, 4), round(lon, 4), round(r_km, 2)]
        if pop or al:
            row.append(pop)
        if al:
            row.append(al)
        places.setdefault(st, []).append(row)
    merged = 0
    for rows in places.values():
        merged += merge_cores(rows)
        rows.sort(key=lambda r: r[0])
    day = day or date.fromtimestamp(zpath.stat().st_mtime).isoformat()
    opt = dict(a[2:].split("=", 1) for a in argv if a.startswith("--") and "=" in a)
    taken = {(places_norm(n), st) for st, rows in places.items() for r in rows
             for n in (r[0], *(r[6] if len(r) > 6 else []))}
    said = venue_towns(Path(opt.get("venues") or ROOT / "data" / "atlas.db"))
    subs = subdivisions(Path(opt.get("cousub") or zpath.with_name("cb_2024_us_cousub_500k.zip")), taken, grid, pts)
    # only those an address of ours means: a town we hold nothing in gains little, and the file stays small
    more = named_subdivisions(subs, said)
    taken |= set(more) | {(f"{n} township", st) for n, st in more}
    named = address_towns(said, taken, [[st, r[0], *r[2:5]] for st, rows in places.items() for r in rows] +
                          [[st, *r] for (_, st), rows in subs.items() for r in rows])
    towns: dict[str, list] = {}
    for st, row in sorted([*more.values(), *named.values()], key=lambda x: (x[0], x[1][0])):
        towns.setdefault(st, []).append(row)
    out = {"source": onboard.CENSUS_URL, "downloaded": day,
           "licence": "Census: U.S. Government work, no copyright (17 U.S.C. 105), U.S. Census Bureau, "
                      "cb_2024_us_place_500k, 2024 Cartographic Boundary Files. Centres from OpenStreetMap food and "
                      "drink venues (ODbL 1.0, (c) OpenStreetMap contributors), the local extract of "
                      + _osm_date(extract),
           "format": "state -> [[name, kind (i incorporated | c census-designated), lat, lon, equivalent radius km, "
                     "population_2024 (benchmark cities, else 0; only when aliases or a population follow), "
                     "[aliases]]]; centre = the densest food-and-drink square km inside the outline, else a point "
                     "inside the outline near its centroid (ops/seeds/build_us_places.py)",
           "towns_source": "state -> [[name, lat, lon, radius km]]. U.S. Census Bureau cb_2024_us_cousub_500k (public "
                           "domain) towns and townships where our venue addresses name them, centres as for places; other names: the "
                           f"median point of the {ADDRESS_MIN} or more venues of our store naming the town in their address "
                           "(OpenStreetMap ODbL 1.0; Overture Maps places; Foursquare OS Places, Apache 2.0)",
           "places": places,
           "towns": towns}
    if "--keep-places" in argv:
        out = {**json.loads(OUT.read_text()), "towns_source": out["towns_source"], "towns": towns}
    OUT.write_text(json.dumps(out, separators=(",", ":"), ensure_ascii=False))
    n = sum(len(v) for v in places.values())
    print(f"{n:,} places in {len(places)} states (DC counted); centres {used}; {merged} cores merged; "
          f"towns: {len(more):,} subdivisions, {len(named):,} from addresses -> {OUT} ({OUT.stat().st_size:,} bytes)")
    if cmp_path:
        Path(cmp_path).write_text(json.dumps(compare, indent=0))


def _osm_date(extract: Path) -> str:
    try:
        con = sqlite3.connect(f"file:{extract}?mode=ro", uri=True)
        v = con.execute("SELECT v FROM meta WHERE k='osm_date'").fetchone()
        con.close()
        return (v[0] if v else "unknown date")[:10]
    except sqlite3.Error:
        return "unknown date"


if __name__ == "__main__":
    main(sys.argv[1:])
