"""Onboard a city with no hand steps (`jobs onboard <city or boundary>`; docs/DECISIONS.md 2026-11-20 "Onboarding a
city").

Before this, a city was seeded by hand: a pool file built offline from a disc round the city centre
(ops/seeds/build_local.py), `jobs screen` over it, then `jobs refresh` / `jobs tiers` by hand. The disc missed 27% of
the panel's NYC and San Diego asks (La Jolla, Sorrento Mesa, Miramar ...), and the pool held only OSM websites, which
cover a third to a half of independent venues (challenger round 2, 2026-11-20). One command now does it all,
resumable and idempotent, safe for a city already partly screened:

1. **Area** = the city's administrative boundary, never a circle. A named city ("San Diego, CA", "CA San Diego",
   "New York") comes from the bundled Census place boundaries of the 200 benchmark cities (data/seed/city_bounds.json,
   ops/seeds/build_city_bounds.py), else from the Census Bureau's national place file (public domain, no account;
   downloaded once into data/cache/census/). A bbox ("s,w,n,e") or a polygon file (GeoJSON or Osmosis .poly) works too.
2. **Venues** = the store's map for every tile the boundary touches: OSM tiles from the local extract (never Overpass:
   onboarding stops if the extract is missing or stale) with the Overture layer laid over each (`layers.ensure_tiles`:
   a website for venues the map gives none, new places with their own website, one venue key, no duplicates of
   venues already stored). Each venue's website source is reported (osm / overture / claimed / agent). Chain branches
   a brand job covers (`discover.is_national`) are left to the chain cycle.
3. **Screen** every venue site not already screened, through the existing screen (atlas/screen.py: the sweep's reader,
   one `verify._get` per request with robots.txt, pacing, per-network slots and the shared rest file; the keyword
   pre-screen, then extraction only where it fires), with `deep=True`: a site's linked happy-hour / specials pages
   and its menu page are always read, past the usual page budget (round 2: 5 of 15 deals sat one link below the page
   we held). Spend is upkeep's class with a per-run `usd` ceiling and its own ledger key `onboard:<slug>`.
4. **Enrol** every offer page for the morning refresh (the screen enrols offer pages; `refresh.link` gives every stored
   deal its refresh link), make sure every new row has a tier, write `data/reports/onboard-<slug>-<day>.md`, and record
   the area in `onboarded_area` (`jobs refresh-status` lists covered areas and their last read).
5. `dry_run` fetches nothing and writes nothing: counts and an estimated cost and time. `max_sites` caps the sites read
   this run. A queue (`run_queue`) runs several areas in sequence overnight, holding the morning job's lock
   (data/.morning.lock) and starting nothing after `stop_at` (02:40 local by default), so it never overlaps the 03:00
   morning refresh.
"""
from __future__ import annotations

import hashlib
import fcntl
import json
import math
import os
import re
import shutil
import struct
import time
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from . import store, thirdparty as _tp
from . import venues as V

ROOT = V.ROOT
SEED_BOUNDS = ROOT / "data" / "seed" / "city_bounds.json"
CENSUS_URL = "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip"
CENSUS_DIR = ROOT / "data" / "cache" / "census"
SIMPLIFY_TOL = 0.0003            # degrees (~30 m): the bundled file's tolerance
LOCK = Path(os.environ.get("ATLAS_MORNING_LOCK") or ROOT / "data" / ".morning.lock")    # ops/atlas-morning.sh's lock
CATCHUP_WAIT_S = 120.0           # (review of #84) morning_lock: the longest wait for a catch-up write window
# (2026-11-27, "Pacing limits removed") was "02:40" with a 3 h quiet window, to keep an overnight queue clear of the
# 03:00 morning job. That job is off, and the morning lock already keeps the two from fetching at once (one fetching
# job at a time, unchanged): no stop by default. `--stop-at HH:MM` remains for an operator
STOP_AT = None
QUIET_H = 3.0                    # ... nor in the QUIET_H hours after it (the morning refresh starts at 03:00)
RUN_USD = float("inf")           # (2026-11-27) was $5.00 a run: no ceiling unless --usd is given by hand
FOOD = set(V.AMENITIES) | set(V.CRAFTS)
# order of reading: likelier offer posters first (drinks asks improve first), as the screen's pool order did
KIND = {"bar": 0.35, "pub": 0.35, "brewery": 0.35, "biergarten": 0.35, "nightclub": 0.25, "restaurant": 0.2,
        "food_court": 0.1, "cafe": 0.1, "fast_food": 0.1, "ice_cream": 0.05}
# Estimates for a dry run, measured on the first onboard run (San Diego outside the old circle, 2026-11-20; docs/
# DECISIONS.md "Onboarding a city"): 286 sites in 505 s of screening (2 lanes), 1,484 requests (robots.txt included),
# 67 extraction calls for $0.2905 (CLI ledger); the 2026-11-19/20 disc screen had run cheaper (0.177 calls x $0.00355
# per site, 1.02 sites/s): outskirts sites sit in small slices, and the deep read adds pages.
REQ_PER_SITE, CALLS_PER_SITE, USD_PER_CALL, SITES_PER_S = 5.19, 0.234, 0.00434, 0.566
OVERTURE_BLOCK_S = 20.0          # one Overture download per 4 x 4 tile block not yet cached (5-60 s measured)
TILE_S = 1.2                     # mapping one new tile with its Overture layer (86 tiles in 101 s)
# (review of #47) venues this far outside a named city's Census line still count as the city's (Area.covers): the
# cartographic file is clipped to the shoreline (piers fell outside) and generalised to 1:500,000
EDGE_M = float(os.environ.get("ATLAS_ONBOARD_EDGE_M", "").strip() or 300)       # (0 turns it off)

_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
           "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR").split()
_FIPS = dict(zip("01 02 04 05 06 08 09 10 11 12 13 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 "
                 "37 38 39 40 41 42 44 45 46 47 48 49 50 51 53 54 55 56 72".split(), _STATES))   # (same order)


def _log(msg: str) -> None:
    """Progress lines go to stderr (stdout carries the JSON result)."""
    import sys
    print(msg, file=sys.stderr, flush=True)


class Busy(RuntimeError):
    """Another job holds the morning lock (or a refresh is running)."""


# ------------------------------------------------------------------------------------------------ the area
class Area:
    """A boundary (rings of (lon, lat); outer rings and holes alike, even-odd rule) with a fast point test: edges are
    bucketed by latitude band, so a test reads only the edges that cross its band.
    edge_m (review of #47): `covers` also takes venues up to this far outside the line. The Census cartographic file
    is generalised (1:500,000) and clipped to the shoreline, so NYC's piers (Pier 15's Watermark Bar, Pier 41's Red
    Hook Winery, Brooklyn Bridge Park) fell outside New York; 300 m takes them in and, at the land edge, the first
    block of the next town (dry runs on the 2026-11-20 copy: San Diego +43 sites not yet screened, NYC +34). Named
    cities only: a bbox or a boundary file is taken as drawn."""
    BAND = 0.01

    def __init__(self, rings, name: str, key: str, source: str, circle: dict | None = None, geoid: str | None = None,
                 edge_m: float = 0.0):
        self.rings = [[(float(x), float(y)) for x, y in r] for r in rings if len(r) >= 3]
        if not self.rings:
            raise ValueError("the boundary has no ring")
        self.name, self.key, self.source, self.circle, self.geoid = name, key, source, circle, geoid
        lats = [y for r in self.rings for _, y in r]
        lons = [x for r in self.rings for x, _ in r]
        self.bbox = (min(lats), min(lons), max(lats), max(lons))
        self.edge_m = max(0.0, float(edge_m or 0.0))
        self._ky = 110540.0
        self._kx = math.cos(math.radians((self.bbox[0] + self.bbox[2]) / 2)) * 111320.0
        dy, dx = self.edge_m / self._ky, self.edge_m / self._kx
        self.pad = (self.bbox[0] - dy, self.bbox[1] - dx, self.bbox[2] + dy, self.bbox[3] + dx)   # covers' box
        self.slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "area"
        self._bands: dict[int, list] = {}
        self._ebands: dict[int, list] = {}           # every edge (horizontal ones too), for the distance test
        for r in self.rings:
            for i in range(len(r)):
                (x1, y1), (x2, y2) = r[i], r[(i + 1) % len(r)]
                for b in range(math.floor(min(y1, y2) / self.BAND), math.floor(max(y1, y2) / self.BAND) + 1):
                    self._ebands.setdefault(b, []).append((x1, y1, x2, y2))
                    if y1 != y2:
                        self._bands.setdefault(b, []).append((x1, y1, x2, y2))

    def contains(self, lat: float, lon: float) -> bool:
        s, w, n, e = self.bbox
        if not (s <= lat <= n and w <= lon <= e):
            return False
        inside = False
        for x1, y1, x2, y2 in self._bands.get(math.floor(lat / self.BAND), ()):
            if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                inside = not inside
        return inside

    def edge_distance_m(self, lat: float, lon: float, within: float) -> float | None:
        """Metres from the point to the nearest boundary edge when that is at most `within`, else None."""
        dy = within / self._ky
        best = None
        for b in range(math.floor((lat - dy) / self.BAND), math.floor((lat + dy) / self.BAND) + 1):
            for x1, y1, x2, y2 in self._ebands.get(b, ()):
                ax, ay = (x1 - lon) * self._kx, (y1 - lat) * self._ky
                bx, by = (x2 - lon) * self._kx, (y2 - lat) * self._ky
                ex, ey = bx - ax, by - ay
                L = ex * ex + ey * ey
                t = 0.0 if L == 0 else max(0.0, min(1.0, -(ax * ex + ay * ey) / L))
                d = math.hypot(ax + t * ex, ay + t * ey)
                if d <= within and (best is None or d < best):
                    best = d
        return best

    def covers(self, lat: float, lon: float) -> bool:
        """Inside the boundary, or within edge_m of it."""
        if self.contains(lat, lon):
            return True
        if not self.edge_m:
            return False
        s, w, n, e = self.pad
        return s <= lat <= n and w <= lon <= e and self.edge_distance_m(lat, lon, self.edge_m) is not None

    def in_circle(self, lat: float, lon: float) -> bool:
        c = self.circle
        return bool(c) and store.haversine_m(c["lat"], c["lon"], lat, lon) <= c["radius_km"] * 1000

    def tiles(self) -> list[str]:
        """The map tiles (venues.TILE_DEG) the area touches: those an edge passes through, and those whose centre is
        inside."""
        T = V.TILE_DEG
        dy, dx = self.edge_m / self._ky, self.edge_m / self._kx     # (the edge buffer's tiles too)
        edge: set[str] = set()
        for r in self.rings:
            for i in range(len(r)):
                (x1, y1), (x2, y2) = r[i], r[(i + 1) % len(r)]
                for a in range(math.floor((min(y1, y2) - dy) / T), math.floor((max(y1, y2) + dy) / T) + 1):
                    for b in range(math.floor((min(x1, x2) - dx) / T), math.floor((max(x1, x2) + dx) / T) + 1):
                        edge.add(f"{a}_{b}")
        s, w, n, e = self.pad
        out = []
        for a in range(math.floor(s / T), math.floor(n / T) + 1):
            for b in range(math.floor(w / T), math.floor(e / T) + 1):
                t = f"{a}_{b}"
                if t in edge or self.contains((a + 0.5) * T, (b + 0.5) * T):
                    out.append(t)
        return out


def _norm(s: str) -> str:
    s = re.sub(r"\b(?:city|town|village|cdp|municipality|borough|consolidated government|metro government|"
               r"unified government|urban county|balance)\b|\(.*?\)", " ", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s.replace("st.", "saint").replace("ft.", "fort")).strip()


def parse_name(spec: str) -> tuple[str, str | None]:
    """("san diego", "CA") from "San Diego, CA", "CA San Diego", "San Diego CA", "CA/San Diego"; state None when not
    given."""
    s = spec.strip()
    m = re.fullmatch(r"(.+?)\s*,\s*([A-Za-z]{2})", s) or re.fullmatch(r"(.+?)\s+([A-Za-z]{2})", s)
    if m and m.group(2).upper() in _STATES:
        return _norm(m.group(1)), m.group(2).upper()
    m = re.fullmatch(r"([A-Za-z]{2})\s*[/,:\s]\s*(.+)", s)
    if m and m.group(1).upper() in _STATES:
        return _norm(m.group(2)), m.group(1).upper()
    return _norm(s), None


@lru_cache(maxsize=1)
def _bundled() -> dict:
    try:
        return json.loads(SEED_BOUNDS.read_text())["cities"]
    except (OSError, ValueError, KeyError):
        return {}


def resolve(spec: str, fetch: bool = True) -> Area:
    """The Area for a named city, a bbox ("s,w,n,e", optionally "bbox:" first) or a polygon file. A named city not
    in the bundle is read from the Census national place file, downloaded once when fetch is True."""
    spec = (spec or "").strip()
    if os.path.isfile(spec):
        return file_area(spec)
    nums = re.fullmatch(r"(?:bbox:)?\s*" + r"\s*,\s*".join([r"(-?\d+(?:\.\d+)?)"] * 4) + r"\s*", spec)
    if nums:
        s, w, n, e = (float(x) for x in nums.groups())
        if not (s < n and w < e):
            raise ValueError("bbox is south,west,north,east")
        return Area([[(w, s), (e, s), (e, n), (w, n)]], f"bbox {s},{w},{n},{e}", f"bbox:{s},{w},{n},{e}", "bbox")
    geo = re.fullmatch(r"census:(\d{7})", spec)
    if geo:                    # (2026-12-14, atlas/national.py) a Census place by its GEOID: the national queue's spec
        c = _bundled().get(geo.group(1))
        if c:
            return Area(c["rings"], f"{c['name']}, {c['state']}", f"census:{geo.group(1)}",
                        "Census 2024 place boundary (bundled)", c.get("circle"), geo.group(1), edge_m=EDGE_M)
        return census_geoid(geo.group(1), fetch=fetch)
    name, st = parse_name(spec)
    hits = [(g, c) for g, c in _bundled().items() if (st is None or c["state"] == st) and
            name in (_norm(c["name"]), _norm(c["census_name"]))]
    if len(hits) > 1:
        raise ValueError(f"'{spec}' is ambiguous: " + "; ".join(f"{c['name']}, {c['state']}" for _, c in hits))
    if hits:
        g, c = hits[0]
        return Area(c["rings"], f"{c['name']}, {c['state']}", f"census:{g}", "Census 2024 place boundary (bundled)",
                    c.get("circle"), g, edge_m=EDGE_M)
    if not st:
        raise ValueError(f"'{spec}' is not one of the bundled cities: give its state ('{spec}, ST') or a boundary file")
    return census_area(name, st, fetch=fetch)


def file_area(path: str) -> Area:
    """A GeoJSON (Polygon, MultiPolygon, Feature, FeatureCollection) or Osmosis .poly boundary."""
    if path.endswith(".poly"):
        rings = V._read_poly(path)
    else:
        g = json.loads(Path(path).read_text())
        rings = []

        def walk(o):
            t = o.get("type")
            if t == "FeatureCollection":
                for f in o.get("features") or []:
                    walk(f)
            elif t == "Feature":
                walk(o.get("geometry") or {})
            elif t == "Polygon":
                rings.extend(o["coordinates"])
            elif t == "MultiPolygon":
                for p in o["coordinates"]:
                    rings.extend(p)
        walk(g)
    h = hashlib.sha1(json.dumps(rings).encode()).hexdigest()[:12]
    return Area(rings, Path(path).stem, f"file:{h}", f"file {path}")


# ---- the Census national place file (any US place) -------------------------------------------------------------
def read_dbf(data: bytes) -> list[dict]:
    n, hlen, rlen = struct.unpack("<IHH", data[4:12])
    fields, off = [], 32
    while data[off] != 0x0D:
        fields.append((data[off:off + 11].split(b"\0")[0].decode(), data[off + 16]))
        off += 32
    out = []
    for i in range(n):
        rec = data[hlen + i * rlen: hlen + (i + 1) * rlen]
        pos, d = 1, {}
        for name, ln in fields:
            d[name] = rec[pos:pos + ln].decode("latin-1").strip()
            pos += ln
        out.append(d)
    return out


def read_shp(data: bytes):
    """Yields each record's rings ([(lon, lat), ...]) in file order (None for a null shape); polygons only."""
    off = 100
    while off < len(data):
        _, clen = struct.unpack(">ii", data[off:off + 8])
        body = data[off + 8: off + 8 + clen * 2]
        off += 8 + clen * 2
        st = struct.unpack("<i", body[:4])[0]
        if st == 0:
            yield None
            continue
        if st not in (5, 15, 25):
            raise ValueError(f"shape type {st} is not a polygon")
        nparts, npts = struct.unpack("<ii", body[36:44])
        parts = list(struct.unpack(f"<{nparts}i", body[44:44 + 4 * nparts])) + [npts]
        p0 = 44 + 4 * nparts
        pts = struct.unpack(f"<{2 * npts}d", body[p0:p0 + 16 * npts])
        xy = list(zip(pts[0::2], pts[1::2]))
        yield [xy[parts[k]:parts[k + 1]] for k in range(nparts)]


def _dp(pts, tol):
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            x, y = pts[i]
            t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / L2))
            d = (x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2
            if d > best:
                best, bi = d, i
        if bi > 0 and best > tol * tol:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    return [p for p, k in zip(pts, keep) if k]


def simplify_ring(ring, tol: float = SIMPLIFY_TOL):
    """Douglas-Peucker on a closed ring (split at its first point and the point farthest from it), 5 decimals."""
    ring = list(ring)
    if ring and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) < 3:
        return None
    fx, fy = ring[0]
    far = max(range(len(ring)), key=lambda i: (ring[i][0] - fx) ** 2 + (ring[i][1] - fy) ** 2)
    out = _dp(ring[:far + 1], tol)[:-1] + _dp(ring[far:] + [ring[0]], tol)[:-1]
    out = [(round(x, 5), round(y, 5)) for x, y in out]
    out = [p for i, p in enumerate(out) if i == 0 or p != out[i - 1]]
    return out if len(out) >= 3 else None


def census_file(fetch: bool = True) -> Path:
    """The Census Bureau's 2024 cartographic boundary file of places (1:500,000; public domain), downloaded once."""
    path = CENSUS_DIR / CENSUS_URL.rsplit("/", 1)[1]
    if path.exists():
        return path
    if not fetch:
        raise FileNotFoundError(f"{path} is not downloaded yet (a dry run fetches nothing)")
    # (review of #47) one 22 MB government file, so not verify._get (whose byte cap is for web pages). (2026-11-27)
    # Through atlas/thirdparty.py: robots.txt read first (https://www2.census.gov/robots.txt read 2026-11-20: no group
    # for generic agents, nothing disallowed under /geo/), the refusal ladder, the pace, the request log
    CENSUS_DIR.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    try:
        with open(part, "wb") as f:
            _tp.request(CENSUS_URL, "census-places", timeout=300, sink=f)
    except _tp.Unavailable as ex:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"Census place file not downloaded: {ex}") from None
    part.rename(path)
    return path


_CENSUS_RECS: dict = {}


def census_records(fetch: bool = True, path: Path | None = None) -> list[tuple[dict, list]]:
    """Every place of the Census file: (dbf record, rings), read once per process (32,000 places)."""
    p = path or census_file(fetch)
    key = str(p)
    if key not in _CENSUS_RECS:
        z = zipfile.ZipFile(p)
        base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
        _CENSUS_RECS[key] = list(zip(read_dbf(z.read(base + ".dbf")), read_shp(z.read(base + ".shp"))))
    return _CENSUS_RECS[key]


def census_geoid(geoid: str, fetch: bool = True, path: Path | None = None) -> Area:
    """The Area of a Census place by its GEOID (state FIPS + place code)."""
    for d, rings in census_records(fetch, path):
        if d.get("GEOID") == geoid and rings:
            st = d.get("STUSPS") or _FIPS.get(d.get("STATEFP", ""), "")
            rs = [r for r in (simplify_ring(x) for x in rings) if r]
            return Area(rs, f"{d.get('NAME')}, {st}", f"census:{geoid}", "Census 2024 place boundary", None, geoid,
                        edge_m=EDGE_M)
    raise ValueError(f"no Census place with GEOID {geoid}")


def census_area(name: str, state: str, fetch: bool = True, path: Path | None = None) -> Area:
    z = zipfile.ZipFile(path or census_file(fetch))
    base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
    recs = read_dbf(z.read(base + ".dbf"))
    hits = []
    for d, rings in zip(recs, read_shp(z.read(base + ".shp"))):
        stusps = d.get("STUSPS") or _FIPS.get(d.get("STATEFP", ""), "")
        if rings and stusps == state and name in (_norm(d.get("NAME", "")), _norm(d.get("NAMELSAD", ""))):
            hits.append((d, rings))
    if not hits:
        raise ValueError(f"no Census place '{name}' in {state}")
    if len(hits) > 1:      # e.g. a city and a CDP of one name: the larger land area
        hits.sort(key=lambda x: -int(x[0].get("ALAND") or 0))
    d, rings = hits[0]
    rs = [r for r in (simplify_ring(x) for x in rings) if r]
    return Area(rs, f"{d.get('NAME')}, {state}", f"census:{d.get('GEOID')}", "Census 2024 place boundary", None,
                d.get("GEOID"), edge_m=EDGE_M)


# ------------------------------------------------------------------------------------------------ venues
_NATIONAL: dict[tuple, bool] = {}
LINK_HOSTS = ("linktr.ee", "linktree.com", "beacons.ai", "bio.link", "linkin.bio", "lnk.bio", "msha.ke", "tap.bio",
              "campsite.bio", "bit.ly", "tinyurl.com", "goo.gl", "g.page", "maps.app.goo.gl")


def _national(v: dict) -> bool:
    """discover.is_national of a venue, kept per name, website and read policy (all it depends on)."""
    from . import brand_policy, discover
    bk = v.get("brand_key")
    if not bk:
        return False
    k = (bk, v.get("website"), brand_policy.policy(bk))
    if k not in _NATIONAL:
        _NATIONAL[k] = discover.is_national(bk, v)
    return _NATIONAL[k]


def _site(url: str | None) -> tuple[str | None, str | None]:
    """(url with a scheme, site key) of an own website, or (None, None) for none / a social or directory page."""
    from . import discover, verify
    u = (url or "").strip()
    if not u:
        return None, None
    u = u if u.lower().startswith("http") else "https://" + u
    if verify.classify(u) != "other":
        return None, None
    # (review of #47) an ordering marketplace's storefront (the sweep never reads one: discover.MENU_ORDER_HOSTS) or a
    # link-in-bio / short-link page is not the venue's own site: neither a site to screen nor one to count
    h = verify.host_of(u)
    if any(h == x or h.endswith("." + x) for x in discover.MENU_ORDER_HOSTS + LINK_HOSTS):
        return None, None
    return u, discover._site_key(u)


def _venue(area: Area, r: dict, src: str) -> dict:
    url, key = _site(r.get("website"))
    return {"venue_id": r["venue_id"], "name": r["name"], "lat": r["lat"], "lon": r["lon"], "amenity": r.get("amenity"),
            "brand_key": r.get("brand_key"), "chain": _national(r), "url": url, "key": key,
            "src": src if url else None, "in_circle": area.in_circle(r["lat"], r["lon"])}


def stored_venues(con, area: Area, tiles: set[str] | None = None) -> list[dict]:
    """Food and drink venues of the store inside the area (only those in `tiles` when given), each with its website's
    source: overture (Overture lent it, or the venue is an Overture place), claimed (found by name), sitefinder
    (atlas/site_finder.py), osm, agent."""
    s, w, n, e = area.pad
    lent = {r[0]: r[1] for r in con.execute(
        "SELECT f.venue_id, f.layer FROM venue_facts f JOIN venues v USING(venue_id) WHERE f.field='website' AND "
        "f.layer IN ('overture','claimed','sitefinder','fsq') AND f.value=v.website AND v.lat BETWEEN ? AND ? AND "
        "v.lon BETWEEN ? AND ?",
        (s, n, w, e))}
    out = []
    for r in con.execute("SELECT venue_id, name, lat, lon, amenity, brand_key, website, source FROM venues WHERE lat "
                         "BETWEEN ? AND ? AND lon BETWEEN ? AND ?", (s, n, w, e)):
        if r["amenity"] not in FOOD or not area.covers(r["lat"], r["lon"]):
            continue
        if tiles is not None and V.tile_of(r["lat"], r["lon"]) not in tiles:
            continue
        src = r["source"] if r["source"] in ("overture", "fsq") else lent.get(r["venue_id"]) or r["source"] or "osm"
        out.append(_venue(area, dict(r), src))
    return out


def _overture_cached(tile: str):
    """(path, release) of the cached Overture food file of the tile's block, or None (a dry run downloads nothing)."""
    from . import layers
    s, w, n, e = layers.region_of(tile)
    got = sorted(layers.CACHE.glob(f"overture_food_*_{s}_{w}_{n}_{e}.geojsonseq"))
    return (got[-1], got[-1].name.split("_")[2]) if got else None


def preview_venues(area: Area, tiles: list[str]) -> tuple[list[dict], dict]:
    """For tiles the store has not loaded: their venues as a load would store them, without writing anything: the OSM
    elements of the local extract, and the Overture places of the block's cached file matched the way
    layers.apply_overture matches them (a website for a matched venue that has none; a new venue for a confident,
    open place with its own website that resembles no venue near it). Blocks with no cached Overture file are
    counted, not downloaded."""
    from . import layers
    out, info = [], {"tiles": len(tiles), "extract_missing": 0, "overture_blocks": 0, "overture_blocks_missing": 0}
    blocks: dict[tuple, list[str]] = {}
    for t in tiles:
        blocks.setdefault(layers.region_of(t), []).append(t)
    for blk, ts in blocks.items():
        osm: list[dict] = []
        for t in list(ts):
            els = V._extract_elements([t])
            if els is None:              # a load leaves it unmapped (and so without the Overture layer) too
                info["extract_missing"] += 1
                ts.remove(t)
                continue
            for el in els:
                r = V._row_from_element(el, "")
                if r:
                    r.pop("_brand_name", None)
                    osm.append(r)
        if not ts:
            continue
        idx = layers.Index(osm)
        src = {r["venue_id"]: "osm" for r in osm if r.get("website")}
        cached = _overture_cached(ts[0])
        info["overture_blocks"] += 1
        if not cached:
            info["overture_blocks_missing"] += 1
        else:
            for t in ts:
                for p in layers.overture_places(cached[0], V.tile_bounds(t)):
                    v = idx.match(p["name"], p["lat"], p["lon"], layers.OVERTURE_M)
                    site = next((u for u in p["sites"] if layers._site_fits(u, p["name"], *([v["name"]] if v else []))), None)
                    if v:
                        if site and not v.get("website"):
                            v["website"] = site
                            src[v["venue_id"]] = "overture"
                        continue
                    if p["conf"] < layers.OPEN_MIN_CONF or not p["open"] or not site or p["cat"] not in layers.AMENITY:
                        continue
                    host = layers.host_of(site)
                    if any(layers._resembles(p["name"], x["name"]) or (host and layers.host_of(x.get("website")) == host)
                           for _, x in idx.near(p["lat"], p["lon"], layers.DUP_M)):
                        continue
                    row = {"venue_id": "overture/" + p["id"], "name": p["name"], "lat": p["lat"], "lon": p["lon"],
                           "amenity": layers.AMENITY[p["cat"]], "brand_key": V.brand_key_for(p["name"], p["brand"]),
                           "website": site}
                    idx.add(row)
                    src[row["venue_id"]] = "overture"
        for r in idx.grid.values():
            for v in r:
                if v.get("amenity") in FOOD and area.covers(v["lat"], v["lon"]):
                    out.append(_venue(area, v, src.get(v["venue_id"], "osm")))
    return out, info


def screened_keys(con) -> set[str]:
    """Site keys the screen will not read again (screen._pending's rule: a page_watch verdict of the last 30 days)."""
    from . import discover, screen
    cutoff = (datetime.now(timezone.utc) - timedelta(days=screen.SCREEN_DAYS)).isoformat(timespec="seconds")
    return {discover._site_key(r[0]) for r in con.execute(
        f"SELECT url FROM page_watch WHERE {screen.SCREENED_SQL}", (cutoff,))}


def summarise(con, vs: list[dict]) -> dict:
    """Counts over an area's venues: chain branches, independents, websites by source, sites screened and new (inside
    and outside the old screen circle)."""
    done = screened_keys(con)
    ind = [v for v in vs if not v["chain"]]
    by_src: dict[str, int] = {}
    for v in ind:
        if v["url"]:
            by_src[v["src"]] = by_src.get(v["src"], 0) + 1
    sites: dict[str, dict] = {}
    for v in ind:
        if v["key"]:
            s = sites.setdefault(v["key"], {"in_circle": False, "src": v["src"]})
            s["in_circle"] = s["in_circle"] or v["in_circle"]
    new = {k: s for k, s in sites.items() if k not in done}
    new_src: dict[str, int] = {}
    for s in new.values():
        new_src[s["src"]] = new_src.get(s["src"], 0) + 1
    return {"venues": len(vs), "chain_branches": len(vs) - len(ind), "independent": len(ind),
            "with_website": sum(by_src.values()), "website_by_source": by_src,
            "no_website": sum(1 for v in ind if not v["url"]),
            "venues_in_old_circle": sum(1 for v in vs if v["in_circle"]),
            "sites": len(sites), "sites_screened": len(sites) - len(new), "sites_new": len(new),
            "sites_new_by_source": new_src,
            "sites_new_in_old_circle": sum(1 for s in new.values() if s["in_circle"]),
            "sites_new_outside_old_circle": sum(1 for s in new.values() if not s["in_circle"])}


def estimate(sites: int, overture_blocks: int = 0, tiles: int = 0) -> dict:
    calls = sites * CALLS_PER_SITE
    return {"sites": sites, "requests": round(sites * REQ_PER_SITE), "llm_calls": round(calls),
            "llm_usd_cli_ledger": round(calls * USD_PER_CALL, 2),
            "wall_h": round((sites / SITES_PER_S + overture_blocks * OVERTURE_BLOCK_S + tiles * TILE_S) / 3600, 2),
            "basis": f"onboard run San Diego 2026-11-20 (286 sites): {REQ_PER_SITE} requests, {CALLS_PER_SITE} calls x "
                     f"${USD_PER_CALL} per site, {SITES_PER_S} sites/s; +{TILE_S:g} s per tile to map, "
                     f"+{OVERTURE_BLOCK_S:g} s per Overture block to download"}


def plan(area: Area, con=None, outside_circle: bool = False) -> dict:
    """The dry run: nothing fetched, nothing written."""
    con = con or store.connect()
    tiles = area.tiles()
    loaded = {r[0] for r in con.execute(f"SELECT tile FROM venue_tiles WHERE status IN ('ok','stale') AND tile IN "
                                        f"({','.join('?' * len(tiles))})", tiles)}
    vs = stored_venues(con, area, loaded)
    pv, info = preview_venues(area, [t for t in tiles if t not in loaded])
    have = {v["venue_id"] for v in vs}
    vs += [v for v in pv if v["venue_id"] not in have]
    sm = summarise(con, vs)
    n = sm["sites_new_outside_old_circle"] if outside_circle else sm["sites_new"]
    return {"area": area_info(area), "tiles": len(tiles), "tiles_loaded": len(loaded), "preview": info,
            "extract": V.extract_status() or "ok", **sm,
            "estimate": estimate(n, info["overture_blocks_missing"], len(tiles) - len(loaded))}


def area_info(area: Area) -> dict:
    return {"name": area.name, "key": area.key, "source": area.source, "bbox": [round(x, 5) for x in area.bbox],
            "old_circle": area.circle}


# ------------------------------------------------------------------------------------------------ the run
def load_map(area: Area, tiles: list[str], log=_log) -> dict:
    """Every tile of the area in the store (from the local extract only) with the Overture layer over it."""
    from . import layers
    why = V.extract_status()
    if why:
        raise RuntimeError(f"local OSM extract {why}: rebuild it (ops/README.md); onboarding never maps from Overpass")
    con = store.connect()
    # (2026-11-27) a loaded tile due its 60-day refresh is reloaded from the extract too (venues.reload_due), never
    # from Overpass
    now, data_at = V._now(), V._extract_date()
    have = {r["tile"] for r in con.execute(f"SELECT * FROM venue_tiles WHERE status IN ('ok','stale') AND tile IN "
                                           f"({','.join('?' * len(tiles))})", tiles)
            if not V.reload_due(r, data_at, now)}
    out = {"tiles": len(tiles), "already_loaded": len(have), "loaded": 0, "failed": [], "layers_applied": 0,
           "layers_failed": {}}
    # Tiles are stored here, one at a time, straight from the extract (not through ensure_venues: its fetcher thread
    # lays the Overture layer over each tile in the background, and a dozen such runs at once locked the database
    # and left tiles OSM-only for 6 h; first SD run, 2026-11-20). The layer then runs once, below, in this thread.
    for t in tiles:
        if t in have:
            continue
        els = V._extract_elements([t]) if V.extract_covers(t) else None
        if els is None:
            out["failed"].append(t)                          # not wholly inside the extract: left to the live map
            continue
        V._store_tiles([t], els, V._extract_date(), kinds=V.EXTRACT_KINDS)
        out["loaded"] += 1
    # a layer run that failed recently (offline, a lock) is retried now, not after layers.RETRY_S
    for t in tiles:
        m = con.execute("SELECT v FROM meta WHERE k=?", (f"layers:{t}",)).fetchone()
        if m and '"failed"' in m[0]:
            con.execute("DELETE FROM meta WHERE k=?", (f"layers:{t}",))
    con.commit()
    t0 = time.monotonic()
    lay = layers.ensure_tiles(tiles, check_wall_s=0)        # websites are checked per slice by the screen
    out["layers_applied"], out["layers_failed"] = len(lay.get("applied") or {}), lay.get("failed") or {}
    out["layers_s"] = round(time.monotonic() - t0, 1)
    log(f"  onboard {area.name}: map {out['tiles']} tiles ({out['already_loaded']} loaded before, {out['loaded']} now, "
        f"{len(out['failed'])} failed), Overture laid over {out['layers_applied']} in {out['layers_s']} s")
    return out


def until_stop(stop_at: str | None, now: datetime | None = None) -> float | None:
    """Seconds until the next stop time (local), None for no stop, 0 inside the quiet window after it.
    (review of #47) Measured in real seconds across a DST change: on the spring-forward night a naive difference was
    an hour too long (01:00 -> 02:40 is 40 real minutes, not 100), so a run would have reached 03:40, past the 03:00
    morning job. Each local time is taken at its earlier reading (fold 0 / 1), so the stop is never late."""
    if not stop_at or str(stop_at).lower() == "none":
        return None
    hh, mm = (int(x) for x in str(stop_at).split(":"))
    now = now or datetime.now()
    stop = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for base in (stop - timedelta(days=1), stop):
        if base <= now < base + timedelta(hours=QUIET_H):
            return 0.0
    if stop <= now:
        stop += timedelta(days=1)

    def ts(d: datetime, early: bool) -> float:
        a, b = d.replace(fold=0).timestamp(), d.replace(fold=1).timestamp()
        return min(a, b) if early else max(a, b)
    return max(0.0, ts(stop, True) - ts(now, False))


# (2026-12-26, docs/DECISIONS.md "The national job beside the morning") the national job reads beside the morning refresh;
# a job that must have the store to itself (every holder of morning_lock, jobs.ALONE) takes its turn between the national
# job's pieces of work. Two flocks beside LOCK: `alone` holds the turn while it waits for the pieces under way, so none
# starts before it. The system frees both when a process ends, however it ends.
_alone = 0                       # this process has the store to itself: its own pieces of work do not wait for it


@contextmanager
def _flock(name: str, how: int):
    fd = os.open(LOCK.with_name(f"{LOCK.name}.{name}"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, how)
        yield
    finally:
        os.close(fd)


@contextmanager
def beside():
    """One piece of the national job's work on the store (a map, a slice of sites, an area's close)."""
    if _alone:
        yield
        return
    with _flock("turn", fcntl.LOCK_SH):
        work = _flock("work", fcntl.LOCK_SH)
        work.__enter__()
    try:
        yield
    finally:
        work.__exit__(None, None, None)


@contextmanager
def alone():
    """The store without the national job: waits for its pieces under way (a slice of sites: seconds to minutes)."""
    global _alone
    if _alone:
        yield
        return
    with _flock("turn", fcntl.LOCK_EX), _flock("work", fcntl.LOCK_EX):
        _alone += 1
        try:
            yield
        finally:
            _alone -= 1


@contextmanager
def national_lock():
    """One national run at a time (its own lock: it does not hold the morning's)."""
    try:
        with _flock("national", fcntl.LOCK_EX | fcntl.LOCK_NB):
            yield
    except BlockingIOError:
        raise Busy("another national run is going")


@contextmanager
def morning_lock(con=None):
    """The morning job's lock directory (ops/atlas-morning.sh: one holder, its PID inside, a dead holder's lock taken
    over), and no `jobs refresh` running (meta refresh:lock)."""
    from . import refresh
    con = con or store.connect()
    # (review of #84) `jobs catch-up` holds refresh:lock (by "catch-up") only while it writes one batch, and fetches
    # nothing: an onboarding that finds it so waits up to CATCHUP_WAIT_S for that window (asking catch-up to yield),
    # and if catch-up still holds it (another batch), starts anyway. Any other holder is a fetching job: Busy.
    deadline = time.monotonic() + CATCHUP_WAIT_S
    want = None
    try:
        while True:
            refresh._clear_dead_holder(con)
            r = con.execute("SELECT v FROM meta WHERE k='refresh:lock'").fetchone()
            if not r:
                break
            try:
                h = json.loads(r[0])
                at = datetime.fromisoformat(h["at"])
                fresh = (datetime.now(at.tzinfo) - at).total_seconds() < refresh.LOCK_STALE_S
            except (ValueError, KeyError, TypeError):
                break
            if not fresh:
                break
            if h.get("by") != "catch-up":
                raise Busy("a refresh is running (meta refresh:lock)")
            if time.monotonic() > deadline:
                break                       # catch-up: no request to any site, so no clash with this job's fetching
            if want is None:
                want = json.dumps({"pid": os.getpid(), "at": store.now_iso()})
                con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (refresh.WANT_KEY, want))
                con.commit()
            time.sleep(0.5)
    finally:
        if want is not None:
            con.execute("DELETE FROM meta WHERE k=? AND v=?", (refresh.WANT_KEY, want))
            con.commit()
    try:
        os.mkdir(LOCK)
    except FileExistsError:
        # (review of #47) a lock is taken over only when its holder is gone: no such process (not a PermissionError,
        # which means a live process of another user), or no PID file in a lock directory older than a minute (the
        # morning script writes its PID just after mkdir: a younger directory is a holder starting up)
        try:
            holder = int((LOCK / "pid").read_text().strip())
        except (OSError, ValueError):
            try:
                young = time.time() - LOCK.stat().st_mtime < 60
            except OSError:
                young = False
            if young:
                raise Busy(f"{LOCK} is being taken (no PID yet)")
            holder = None
        if holder is not None:
            try:
                os.kill(holder, 0)
                raise Busy(f"{LOCK} is held by pid {holder}")
            except PermissionError:
                raise Busy(f"{LOCK} is held by pid {holder}")
            except ProcessLookupError:
                pass
        shutil.rmtree(LOCK, ignore_errors=True)
        try:
            os.mkdir(LOCK)
        except FileExistsError:
            raise Busy(f"{LOCK} was taken by another process")
    (LOCK / "pid").write_text(str(os.getpid()))
    try:
        with alone():
            yield
    finally:
        try:
            if (LOCK / "pid").read_text().strip() == str(os.getpid()):
                shutil.rmtree(LOCK, ignore_errors=True)
        except OSError:
            pass


def morning_busy(con=None) -> str | None:
    """(2026-12-14, atlas/ask_read.py) Why a fetching job may not start now, without waiting or taking anything:
    morning_lock's lock directory held by a live process (the morning job, an onboarding), or a fresh refresh:lock
    held by any job but catch-up (which fetches nothing). None: free. Read only; a dead holder is left for the next
    morning_lock to take over."""
    from . import refresh
    con = con or store.connect()
    try:
        with _flock("national", fcntl.LOCK_SH | fcntl.LOCK_NB):
            pass
    except BlockingIOError:
        return "the national job is running"
    try:
        h = refresh.lock_holder(con)
    except Exception:  # noqa: BLE001 - an unreadable meta is not a reason to fetch: busy
        return "the refresh lock could not be read"
    if h:
        try:
            at = datetime.fromisoformat(h["at"])
            fresh = (datetime.now(at.tzinfo) - at).total_seconds() < refresh.LOCK_STALE_S
        except (ValueError, KeyError, TypeError):
            fresh = False
        if fresh and h.get("by") != "catch-up" and (not h.get("pid") or refresh._pid_alive(h["pid"])):
            return f"a refresh is running ({h.get('by') or 'refresh'})"
    if LOCK.exists():
        try:
            holder = int((LOCK / "pid").read_text().strip())
        except (OSError, ValueError):
            try:
                young = time.time() - LOCK.stat().st_mtime < 60
            except OSError:
                young = False
            return "the morning job is starting" if young else None
        if refresh._pid_alive(holder):
            return "the morning job (or an onboarding) is running"
    return None


def _active_deals(con, venue_ids: list[str]) -> set[str]:
    out: set[str] = set()
    for i in range(0, len(venue_ids), 500):
        part = venue_ids[i:i + 500]
        out.update(r[0] for r in con.execute(f"SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                             f"venue_id IN ({','.join('?' * len(part))})", part))
    return out


def _tiers_of(con, ids) -> dict[str, int]:
    out: dict[str, int] = {}
    ids = list(ids)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        got = dict(con.execute(f"SELECT deal_id, tier FROM deal_tier WHERE deal_id IN ({','.join('?' * len(part))})",
                               part).fetchall())
        for d in part:
            t = got.get(d) or "none"
            out[t] = out.get(t, 0) + 1
    return out


def _offer_sites(con, venue_ids: list[str]) -> int:
    """Venue sites with a page the morning refresh reads (enrolled by the screen, or linked to a stored deal)."""
    owners: set[str] = set()
    for i in range(0, len(venue_ids), 500):
        part = venue_ids[i:i + 500]
        owners.update(r[0] for r in con.execute(
            f"SELECT DISTINCT owner FROM page_watch WHERE scope='venue' AND outcome != 'screened_none' AND owner IN "
            f"({','.join('?' * len(part))})", part))
    return len(owners)


def _ledger(con, key: str) -> float:
    return round(sum(max(0.0, float(v)) for k, v in con.execute("SELECT k, v FROM meta WHERE k >= 'spend:' AND "
                                                                 "k < 'spend;'") if k.endswith(f":{key}@upkeep")), 6)


def record_area(con, area: Area, tiles: list[str], **cols) -> None:
    now = store.now_iso()
    con.execute("INSERT INTO onboarded_area (area_key, name, source, geoid, bbox, tiles, first_at) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(area_key) DO NOTHING",
                (area.key, area.name, area.source, area.geoid, json.dumps([round(x, 5) for x in area.bbox]),
                 json.dumps(tiles), now))
    if cols:
        con.execute(f"UPDATE onboarded_area SET {', '.join(f'{k}=?' for k in cols)} WHERE area_key=?",
                    [*cols.values(), area.key])
    con.commit()


def run(spec: str, dry_run: bool = False, max_sites: int = 0, usd: float = RUN_USD, outside_circle: bool = False,
        stop_at: str | None = STOP_AT, lanes: int = 2, chunk: int = 60, report_dir: str | None = None,
        lock: bool = True, save_pages: str | None = None, log=_log) -> dict:
    """Onboard one area (see the module doc). Returns the counts written to the report."""
    area = resolve(spec, fetch=not dry_run)
    con = store.connect()
    if dry_run:
        return {"dry_run": True, **plan(area, con, outside_circle)}
    wall = until_stop(stop_at)
    if wall == 0:
        return {"area": area_info(area), "error": f"inside the morning window ({stop_at} + {QUIET_H:g} h): not started"}
    deadline = time.monotonic() + wall if wall else None
    try:
        with morning_lock(con) if lock else nullcontext():
            return _onboard(con, area, max_sites, usd, outside_circle, deadline, lanes, chunk, report_dir, log,
                            save_pages)
    except Busy as ex:
        return {"area": area_info(area), "error": f"busy: {ex}"}


MIN_SCREEN_S = 120.0             # (review of #47) less than this left before the stop time after mapping: no slice


def _onboard(con, area, max_sites, usd, outside_circle, deadline, lanes, chunk, report_dir, log, save_pages=None,
             shared=None) -> dict:
    """One area under the caller's lock. deadline: time.monotonic() by which no slice may start (None: no stop).
    (review of #47) The deadline counts from the start, map loading included: the screen was given the whole time
    left at the start, so an hour of mapping NYC's Overture blocks would have pushed its last slice past 03:00. A run
    that raises leaves its area 'error', not 'running'."""
    tiles = area.tiles()
    started = store.now_iso()
    record_area(con, area, tiles, status="running", last_run_at=started)
    try:
        return _onboard_area(con, area, tiles, started, max_sites, usd, outside_circle, deadline, lanes, chunk,
                             report_dir, log, save_pages, shared)
    except BaseException:
        con.rollback()       # (2026-12-21) record_area commits: not with half of the step that failed
        record_area(con, area, tiles, status="error")
        raise


def _refusal_counts(lf) -> dict:
    """{"host status": n}: refusals and (2026-12-06) throttles (429 / 503 Retry-After, livefetch.throttle) by host.
    The caller holds lf._NET_LOCK."""
    out = dict(lf.STATS.get("refused_host") or {})
    for k, n in (lf.STATS.get("throttled_host") or {}).items():
        out[k] = out.get(k, 0) + n
    return out


def _onboard_area(con, area, tiles, started, max_sites, usd, outside_circle, deadline, lanes, chunk, report_dir, log,
                  save_pages=None, shared=None) -> dict:
    """shared (run_parallel's Shared, None for one area at a time): the map and the closing steps of the areas run one
    at a time (shared.gate), only their screens overlap; a site two areas hold is read by the first that plans it."""
    from .. import livefetch as lf
    from . import screen
    t0 = time.monotonic()
    gate = shared.gate if shared else nullcontext()
    with lf._NET_LOCK:
        ref0 = _refusal_counts(lf)
    work = beside if shared else nullcontext
    with gate, work():
        mp = load_map(area, tiles, log)
        vs = stored_venues(con, area)
        before = summarise(con, vs)
        pool = [v for v in vs if not v["chain"] and v["key"] and not (outside_circle and v["in_circle"])]
        pool.sort(key=lambda v: (-KIND.get(v["amenity"] or "", 0.1), v["venue_id"]))
        lent: set[str] = set()           # sites another area read at once holds too and planned first
        if shared:
            mine = [v for v in pool if shared.claim(v["key"], area.key)]
            lent, pool = {v["key"] for v in pool} - {v["key"] for v in mine}, mine
    rows = [{"venue_id": v["venue_id"], "name": v["name"], "lat": v["lat"], "lon": v["lon"], "amenity": v["amenity"],
             "p_kind": KIND.get(v["amenity"] or "", 0.1), "rank": i, "city": area.name, "website_from": v["src"]}
            for i, v in enumerate(pool, 1)]
    ids = [v["venue_id"] for v in vs]
    deals0 = _active_deals(con, ids)
    slug = f"onboard-{area.slug}"
    ledger_key = f"onboard:{area.slug}"
    led0 = _ledger(con, ledger_key)
    st0 = (screen.status(area.name, con, slug=slug).get("totals") or {})
    saved: dict[str, str] = {}
    with shared.screens if shared else nullcontext():
        left = None if deadline is None else deadline - time.monotonic()     # after any wait for a place
        if left is not None and left < MIN_SCREEN_S:
            st = {"stopped": "stop time (after mapping)", "totals": st0}
        elif usd <= 0:
            st = {"stopped": "usd_cap", "totals": st0}
        else:
            st = screen.run([area.name], pools={area.name: rows}, slug=slug, ledger_key=ledger_key, usd_cap=usd,
                            wall_s=left or 0, chunk=chunk, lanes=lanes, max_sites=max_sites, deep=True, sample=0,
                            after_slice=_page_saver(save_pages, saved), piece=work,
                            halt_if=shared.stopped if shared else None).get(area.name) or {}
    if shared and st.get("stopped") in ALL_STOP:
        shared.stop(st["stopped"])       # the usage limit, a ceiling or the stop time: every area stops with it
    with gate, work():
        return _onboard_close(con, area, tiles, started, t0, st, st0, mp, vs, before, rows, ids, deals0, saved, ref0,
                              led0, ledger_key, max_sites, outside_circle, report_dir, shared, lent)


def _onboard_close(con, area, tiles, started, t0, st, st0, mp, vs, before, rows, ids, deals0, saved, ref0, led0,
                   ledger_key, max_sites, outside_circle, report_dir, shared, lent) -> dict:
    """After an area's screen: refresh links, tiers for its new rows, the counts, the report, the area's record
    (the second half of _onboard_area as it was; run_parallel runs it for one area at a time)."""
    from .. import livefetch as lf
    from . import refresh, tiers
    tot = st.get("totals") or {}
    lk = {} if shared else refresh.link(con)       # areas read at once: once, after the last (run_parallel)
    deals1 = _active_deals(con, ids)
    new = sorted(deals1 - deals0)
    # every new row carries a tier (ingest tiers it on the page it read; a row it could not tier gets one now, from
    # the page text this run cached, else from the stored row alone)
    tiered = {r[0] for r in con.execute(f"SELECT deal_id FROM deal_tier WHERE deal_id IN ({','.join('?' * len(new))})",
                                        new)} if new else set()
    late = 0
    for did in new:
        if did in tiered:
            continue
        e = tiers.cited(store.deal_evidence(con, [did]).get(did, [])) or {}
        pg = lf.CACHE.get(e.get("url")) if e.get("url") else None
        tiers.tier_deal(con, did, saved.get(e.get("url")) or (lf_text(pg) if pg else None), url=e.get("url"))
        late += 1
    con.commit()
    after = summarise(con, vs)
    with lf._NET_LOCK:
        ref1 = _refusal_counts(lf)
    refusals: dict[str, dict[str, int]] = {}
    for k, n in ref1.items():
        d = n - ref0.get(k, 0)
        if d > 0:
            host, _, status = k.rpartition(" ")
            refusals.setdefault(status, {})[host] = refusals.setdefault(status, {}).get(host, 0) + d
    left = after["sites_new_outside_old_circle"] if outside_circle else after["sites_new"]
    out = {"area": area_info(area), "started": started, "finished": store.now_iso(),
           "wall_s": round(time.monotonic() - t0, 1), "map": mp, "before": before, "after": after,
           "pool": len(rows), "max_sites": max_sites, "outside_circle_only": outside_circle,
           "screen": {"sites_read": int(tot.get("sites_read", 0)) - int(st0.get("sites_read", 0)),
                      "reasons": _delta(tot.get("reasons") or {}, st0.get("reasons") or {}),
                      "verdict_reused": int(tot.get("verdict_reused", 0)) - int(st0.get("verdict_reused", 0)),
                      "retry": int(tot.get("retry", 0)) - int(st0.get("retry", 0)),
                      "net_day": int(tot.get("net_day", 0)) - int(st0.get("net_day", 0)),
                      "llm_calls": int(tot.get("calls", 0)) - int(st0.get("calls", 0)),
                      "cost_usd": round(float(tot.get("cost_usd", 0)) - float(st0.get("cost_usd", 0)), 4),
                      "deep_pages": int(tot.get("deep_pages", 0)) - int(st0.get("deep_pages", 0)),
                      "stopped": st.get("stopped"), "requests": (st.get("requests") or {}).get("total"),
                      "not_read": st.get("not_read")},
           "ledger_usd": round(_ledger(con, ledger_key) - led0, 4), "ledger_key": ledger_key,
           "offer_sites": _offer_sites(con, ids), "deals_new": len(new), "deals_new_by_tier": _tiers_of(con, new),
           "deals_area_by_tier": _tiers_of(con, deals1), "tiered_late": late,
           "link": {k: lk.get(k) for k in ("deals", "linked", "enrolled_new", "enrolled_from_screen", "blocked", "no_link")},
           "refusals": refusals, "sites_left": left}
    if shared:
        # the refusals are the whole run's while this area was read (the counters are the process's, not an area's)
        out["parallel"] = {"areas_at_once": shared.n, "net_pace_s": shared.net_pace_s,
                           "sites_left_to_another_area": len(lent), "refusals_of": "every area read meanwhile"}
    out["status"] = "complete" if not left else "partial"
    out["report"] = write_report(out, report_dir)
    record_area(con, area, tiles, status=out["status"], last_run_at=started, venues=after["venues"],
                sites=after["sites"], screened=after["sites_screened"], offer_sites=out["offer_sites"],
                deals=len(deals1), last_report=out["report"],
                cost_usd=round(float(tot.get("cost_usd", 0) or 0), 4))
    return out


def _page_saver(path: str | None, saved: dict):
    """after_slice for screen.run: the visible text of every page a slice's deals cite, kept in `saved` ({url: text},
    for tiering rows ingest could not tier) and, with `path`, in a SQLite file (table page: url, status, final_url,
    html, text, at; `jobs tiers --pages` reads it) for a hand or blind check. Read from the slice's own page cache
    (livefetch.CACHE), never fetched again."""
    import sqlite3
    from .. import livefetch as lf
    from . import verify
    pc = None
    if path:
        pc = sqlite3.connect(path, check_same_thread=False)
        pc.execute("CREATE TABLE IF NOT EXISTS page (url TEXT PRIMARY KEY, status INTEGER, final_url TEXT, html TEXT, "
                   "text TEXT, at TEXT)")

    def save(r: dict, _sites) -> None:
        con = store.connect()
        for evs in store.deal_evidence(con, list(r.get("deal_ids") or [])).values():
            for e in evs:
                u = e.get("url")
                pg = lf.CACHE.get(u) if u else None
                if not pg or not pg.text or u in saved:
                    continue
                saved[u] = verify.page_text(pg.text)[:300_000]
                if pc is not None:
                    pc.execute("INSERT OR REPLACE INTO page VALUES (?,?,?,?,?,?)",
                               (u, pg.status, pg.final_url, pg.text, saved[u], store.now_iso()))
        if pc is not None:
            pc.commit()
    return save


def lf_text(pg) -> str | None:
    from . import verify
    try:
        return verify.page_text(pg.text)[:300_000] if pg and pg.text else None
    except Exception:  # noqa: BLE001
        return None


def _delta(a: dict, b: dict) -> dict:
    return {k: int(a.get(k, 0)) - int(b.get(k, 0)) for k in a if int(a.get(k, 0)) - int(b.get(k, 0))}


def write_report(o: dict, report_dir: str | None = None) -> str:
    folder = Path(report_dir) if report_dir else store.DB.parent / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"onboard-{re.sub(r'[^a-z0-9]+', '-', o['area']['name'].lower()).strip('-')}-{o['started'][:10]}.md"
    a, b, sc = o["after"], o["before"], o["screen"]
    ref = o.get("refusals") or {}
    lines = [
        f"# Onboarding {o['area']['name']}, {o['started'][:10]}",
        "",
        f"- Area: {o['area']['source']} ({o['area']['key']}), bbox {o['area']['bbox']}; old screen circle "
        f"{o['area']['old_circle'] or 'none'}",
        f"- Run: {o['started']} -> {o['finished']}, wall {o['wall_s']:.0f} s; status **{o['status']}** "
        f"({o['sites_left']} sites left{' outside the old circle' if o['outside_circle_only'] else ''}); "
        f"max sites {o['max_sites'] or 'none'}",
        f"- Map: {o['map']['tiles']} tiles ({o['map']['already_loaded']} loaded before, {o['map']['loaded']} now, "
        f"{len(o['map']['failed'])} failed); Overture laid over {o['map']['layers_applied']} tiles "
        f"({len(o['map']['layers_failed'])} failed)",
        "",
        "| | before | after |",
        "|---|---|---|",
        f"| food and drink venues in the boundary | {b['venues']} | {a['venues']} |",
        f"| chain branches (chain cycle) | {b['chain_branches']} | {a['chain_branches']} |",
        f"| independents with an own website | {b['with_website']} | {a['with_website']} |",
        f"| ... website by source | {b['website_by_source']} | {a['website_by_source']} |",
        f"| independents with no website | {b['no_website']} | {a['no_website']} |",
        f"| sites | {b['sites']} | {a['sites']} |",
        f"| sites screened | {b['sites_screened']} | {a['sites_screened']} |",
        f"| sites not screened (outside the old circle) | {b['sites_new']} ({b['sites_new_outside_old_circle']}) | "
        f"{a['sites_new']} ({a['sites_new_outside_old_circle']}) |",
        "",
        f"- This run: {sc['sites_read']} sites read (verdicts {sc['reasons']}), {sc['verdict_reused']} by a recent "
        f"website-check verdict, {sc['retry']} to retry; requests {sc['requests']}; extra deal / menu pages read by "
        f"the always-follow rule: {sc['deep_pages']}; stopped: {sc['stopped'] or 'no'}",
        f"- Offer sites in the boundary (pages the morning refresh reads): {o['offer_sites']}",
        f"- Deals: {o['deals_new']} new, by tier {o['deals_new_by_tier']} ({o['tiered_late']} tiered after ingest); "
        f"all active deals in the boundary by tier {o['deals_area_by_tier']}",
        *([f"- Refresh links: {o['link']}"] if o["link"]["deals"] is not None else []),
        "- Refusals by status and host: " + ("; ".join(
            f"{s}: " + ", ".join(f"{h} {n}" for h, n in sorted(hs.items(), key=lambda x: -x[1])[:15])
            + (f" (+{len(hs) - 15} more hosts)" if len(hs) > 15 else "") for s, hs in sorted(ref.items())) or "none"),
        f"- LLM: {sc['llm_calls']} calls, ${sc['cost_usd']} (screen tally); ledger `{o['ledger_key']}@upkeep` "
        f"${o['ledger_usd']}",
        *([f"- Read beside other areas (`--parallel {o['parallel']['areas_at_once']}`, a request to one shared "
           f"network every {o['parallel']['net_pace_s']:g} s at most): the wall time and the refusals above are those "
           f"of every area read meanwhile; {o['parallel']['sites_left_to_another_area']} sites this area shares with "
           f"another were left to that area's read"] if o.get("parallel") else []),
        "",
    ]
    path.write_text("\n".join(lines))
    return str(path)


def read_queue(path: str) -> list[str]:
    return [ln.split("#", 1)[0].strip() for ln in Path(path).read_text().splitlines()
            if ln.split("#", 1)[0].strip()]


def run_queue(path: str, log=_log, **kw) -> dict:
    """Each area of the queue file in turn (one per line, '#' comments), under one hold of the morning lock; stops
    at the stop time, when an area is cut short (wall, ceiling) or on an error. An area already complete is skipped."""
    con = store.connect()
    out: dict = {"areas": {}}
    stop_at = kw.get("stop_at", STOP_AT)
    # (review of #47) --usd is the whole queue's ceiling, not each area's: the queue's spend lands on upkeep's daily
    # ledger, which the 03:00 morning job shares (ATLAS_UPKEEP_DAILY_USD 8.00 in ops/atlas-morning.sh), so twelve
    # areas at $5 each could have left the morning refresh no extraction budget
    total = float(kw.get("usd", RUN_USD))
    spent = 0.0
    try:
        with morning_lock(con) if kw.get("lock", True) else nullcontext():
            for spec in read_queue(path):
                wall = until_stop(stop_at)
                if wall == 0:
                    out["stopped"] = "morning window"
                    break
                if total - spent <= 0.0:
                    out["stopped"] = "usd_cap"
                    break
                try:
                    area = resolve(spec)
                except (ValueError, OSError) as ex:
                    out["areas"][spec] = {"error": str(ex)[:200]}
                    continue
                row = con.execute("SELECT status FROM onboarded_area WHERE area_key=?", (area.key,)).fetchone()
                if row and row[0] == "complete" and not kw.get("outside_circle"):
                    out["areas"][spec] = {"skipped": "complete"}
                    continue
                deadline = time.monotonic() + wall if wall else None
                r = _onboard(con, area, kw.get("max_sites", 0), round(total - spent, 4), kw.get("outside_circle", False),
                             deadline, kw.get("lanes", 2), kw.get("chunk", 60), kw.get("report_dir"), log,
                             kw.get("save_pages"))
                spent += float((r.get("screen") or {}).get("cost_usd") or 0.0)
                out["areas"][spec] = {k: r.get(k) for k in ("status", "wall_s", "report", "sites_left", "deals_new")}
                if r["screen"].get("stopped"):
                    out["stopped"] = r["screen"]["stopped"]
                    break
    except Busy as ex:
        out["error"] = f"busy: {ex}"
    return out


# ------------------------------------------------------------------------------- several areas at once (2026-12-07)
# docs/DECISIONS.md "Several areas onboarded at once"; docs/LIMITS.md B62-B65. ONE process, under one hold of the morning
# lock, or the national job's own (2026-12-26, B30): livefetch paces every host and counts every /24's
# requests in flight per process, so the areas' screens run as threads of this process and every request of every
# area passes the same per-host turn (GAP_S / Crawl-delay), the same per-/24 slots (NET_CONCURRENCY), the same
# robots.txt cache, rests and refusal ladder as one area's did. What several screens at once could raise is how often
# a shared platform's /24 (Squarespace, Cloudflare, Shopify: the same few networks in every city) is asked, so the run
# also spaces the request starts to one /24 (livefetch.NET_PACE_S) and reads at most livefetch.NET_SITE_CONCURRENCY
# sites of one /24 at a time (a site waits for its network before its time budget starts, never inside it).
PARALLEL_MAX = 16                # areas screened at once, at most (each with its own `lanes` slices in flight); the national
#                                  loop starts at its PARALLEL and follows the Mac's room up to this (atlas/room.py)
# Seconds between two request starts to one /24 while areas are read at once: the morning refresh's own per-/24 gap
# (watch.NET_GAP_S, B8), so at most 2 requests a second to one network. One area read alone (no spacing, 4 in flight)
# sent its busiest /24 8-12 requests in its busiest second and 22-26 in its busiest 10 s (measured 2026-12-07); at
# once: 3-4 and 12-21. Over a whole minute a network can get more than one area alone sent it (83 against 27
# measured), because more of its sites are read per minute: that is the speed-up itself, held under 120 a minute.
# ATLAS_ONBOARD_NET_PACE_S slows it further (never below 0.5).


def _net_pace(default: float = 0.5) -> float:
    try:
        v = float(os.environ.get("ATLAS_ONBOARD_NET_PACE_S", "").strip() or default)
    except ValueError:
        return default
    return max(default, v) if math.isfinite(v) else default


PARALLEL_NET_PACE_S = _net_pace()
# (2026-12-21, docs/DECISIONS.md "A faster crawl and morning") with a feed (the national loop) this many areas beyond
# the ones reading sites may load their map or close, so a finished area's place is taken at once (never more than
# PARALLEL_MAX read sites: Shared.screens)
MAP_AHEAD = 2
LOCK_RETRIES = 2                 # times an area cut off by the store's lock is taken again at once (what it read is stored)
STOP_ASK_S = 60.0                # the caller's own stop (stop_if: the weekly share) is asked at most this often in a hold
ALL_STOP = ("usage_limit", "upkeep_daily", "wall", "names_down", "pace_file")    # a screen's stop that stops every area
#                                                                        (usd_cap: its own share)


class Shared:
    """What the areas read at once share: `gate` (map loading and the closing steps, one area at a time), the stop
    every screen asks before a slice starts, and the sites already planned by an area (read once, by the first)."""

    def __init__(self, n: int, net_pace_s: float, stop_if=None, slots=None):
        import threading
        self.n, self.net_pace_s = n, net_pace_s
        self.gate = threading.Lock()
        # areas reading sites at once (B63), whatever loads maps ahead
        self.screens = slots or threading.BoundedSemaphore(n)
        self._lock = threading.Lock()
        self._why: str | None = None
        self._sites: dict[str, str] = {}
        self._stop_if, self._ask_at = stop_if, 0.0

    def stop(self, why: str) -> None:
        with self._lock:
            self._why = self._why or why

    def stopped(self) -> str | None:
        from .. import llm
        if llm.usage_latched():
            self.stop("usage_limit")
        with self._lock:
            now = time.monotonic()
            ask = self._stop_if and not self._why and now >= self._ask_at
            if ask:
                self._ask_at = now + STOP_ASK_S
        why = self._stop_if() if ask else None
        if why:
            self.stop(why)
        with self._lock:
            return self._why

    def claim(self, site_key: str, area_key: str) -> bool:
        with self._lock:
            return self._sites.setdefault(site_key, area_key) == area_key


def _settle_shared(con, todo, out: dict) -> None:
    """After every area ended: an area left 'partial' only by sites it shares with another area (read by that area,
    perhaps after this one closed) is complete once they are read. Nothing is assumed: the counts are taken again."""
    for spec, area in todo:
        got = out["areas"].get(spec) or {}
        if got.get("status") != "partial" or got.get("stopped"):
            continue
        after = summarise(con, stored_venues(con, area))
        if after["sites_new"] == 0:
            con.execute("UPDATE onboarded_area SET status='complete', screened=? WHERE area_key=?",
                        (after["sites_screened"], area.key))
            con.commit()
            got.update(status="complete", sites_left=0)


def run_parallel(specs: list[str], parallel: int = 2, log=_log, feed=None, stop_if=None, slots=None, **kw) -> dict:
    """`jobs onboard --areas "A; B; C" --parallel N` (or --queue FILE --parallel N): up to N areas' screens at once,
    in this one process, under one hold of the morning lock (lock=False: the caller's own). Same reads, same stores and reports as the queue's; no
    host asked faster than alone, a /24 at most once per PARALLEL_NET_PACE_S (see above). Stops every area at the first usage-limit answer,
    ceiling or stop time (an area cut short stays 'partial' and resumes on the next run; a model failure is never a
    verdict). --usd, when given, is split evenly between the areas (never more in all). An area that raises is
    recorded 'error' and the others go on.
    (2026-12-21) feed() -> the next area or None (nothing more this hold), asked one caller at a time whenever a place
    is free, so a finished area is replaced at once instead of when the slowest of the batch ends; still at most
    `parallel` areas read sites at once. Not with a finite usd (its even split needs the whole list).
    stop_if() -> a reason that stops every area or None, asked before a slice starts, every STOP_ASK_S at most.
    slots (room.Slots, with a feed): the number of areas at once then moves with the Mac's room, not `parallel`.
    An area already complete is skipped, unless `jobs unreached` reopened it (2026-12-25)."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from .. import livefetch as lf
    n = max(1, min(int(parallel or 1), PARALLEL_MAX))
    con = store.connect()
    out: dict = {"areas": {}, "parallel": n, "net_pace_s": PARALLEL_NET_PACE_S}
    stop_at = kw.get("stop_at", STOP_AT)
    wall = until_stop(stop_at)
    if wall == 0:
        return {**out, "stopped": "morning window"}
    deadline = time.monotonic() + wall if wall else None
    todo: list[tuple[str, Area]] = []
    seen: set[str] = set()
    total = float(kw.get("usd", RUN_USD))
    if feed is not None and total != float("inf"):
        raise ValueError("run_parallel: a feed of areas takes no usd ceiling")

    from . import national, refresh      # (national imports this module)

    def admit(spec: str):
        """(spec, area) to run, or None (recorded in out when it is not simply a repeat)."""
        try:
            area = resolve(spec)
        except (ValueError, OSError) as ex:
            out["areas"][spec] = {"error": str(ex)[:200]}
            return None
        if area.key in seen:
            return None                  # the same area named twice: once
        seen.add(area.key)
        row = store.connect().execute("SELECT status FROM onboarded_area WHERE area_key=?", (area.key,)).fetchone()
        if row and row[0] == "complete" and not kw.get("outside_circle") and area.key not in national.reopened(store.connect()):
            out["areas"][spec] = {"skipped": "complete"}
            return None
        return spec, area

    todo.extend(x for x in map(admit, specs) if x)
    con.commit()
    each = total if total == float("inf") else round(total / max(1, len(todo)), 4)
    shared = Shared(n, PARALLEL_NET_PACE_S, stop_if, slots)
    t0 = time.monotonic()

    def one(item):
        spec, area = item
        why = shared.stopped()
        if why:
            return spec, {"not_started": why}
        if deadline is not None and deadline - time.monotonic() <= 0:
            shared.stop("wall")
            return spec, {"not_started": "wall"}
        for left in range(LOCK_RETRIES, -1, -1):
            try:
                r = _onboard(store.connect(), area, kw.get("max_sites", 0), each, kw.get("outside_circle", False),
                             deadline, kw.get("lanes", 2), kw.get("chunk", 60), kw.get("report_dir"), log, None, shared)
                break
            except Exception as ex:  # noqa: BLE001 - this area is recorded 'error' (_onboard); the others go on
                store.connect().rollback()       # (nothing half-written goes on holding the lock)
                again = left and store.lock_error(ex) and not shared.stopped() and \
                    (deadline is None or deadline - time.monotonic() > MIN_SCREEN_S)
                log(f"  ! onboard {area.name}: {store.err(ex)}" + (": taken again" if again else ""))
                if not again:
                    return spec, {"error": f"{type(ex).__name__}: {str(ex)[:200]}"}
        got = {k: r.get(k) for k in ("status", "wall_s", "report", "sites_left", "deals_new")}
        got.update(sites_read=r["screen"].get("sites_read"), llm_calls=r["screen"].get("llm_calls"),
                   cost_usd=r["screen"].get("cost_usd"), stopped=r["screen"].get("stopped"))
        return spec, got

    feed_lock, ended = threading.Lock(), threading.Event()

    def fed(i: int, item=None) -> None:
        """One worker of a fed run: its area of the first list, then the next from the feed until it has none or every
        area stops."""
        if item:
            out["areas"][item[0]] = one(item)[1]
        while not shared.stopped() and (deadline is None or deadline - time.monotonic() > MIN_SCREEN_S):
            if slots and i >= slots.n + MAP_AHEAD:       # no room for its area now
                if ended.wait(1.0):
                    return
                continue
            with feed_lock:
                try:
                    spec = feed()
                except Exception as ex:  # noqa: BLE001 - no more areas this hold; the ones being read go on
                    log(f"  ! onboard feed: {type(ex).__name__}: {str(ex)[:160]}")
                    spec = None
                if spec is None:
                    ended.set()
                    return
                item = admit(spec)
                if item is None:
                    continue
                todo.append(item)
            out["areas"][item[0]] = one(item)[1]

    try:
        with morning_lock(con) if kw.get("lock", True) else nullcontext(), store.patient(con):
            pace0, lf.NET_PACE_S = lf.NET_PACE_S, max(lf.NET_PACE_S, PARALLEL_NET_PACE_S)
            iso0, store.ISOLATION = store.ISOLATION, "IMMEDIATE"
            workers = (slots.high if slots else n) + (MAP_AHEAD if feed else 0)
            ex, over = ThreadPoolExecutor(workers, thread_name_prefix="onboard-area"), threading.Event()
            try:
                first = dict(enumerate(todo))
                futs = [] if feed else [ex.submit(one, item) for item in first.values()]
                more = [ex.submit(fed, i, first.get(i)) for i in range(max(workers, len(first)))] if feed else []
                if slots:
                    threading.Thread(target=slots.follow, args=(over, log), daemon=True).start()
                for f in futs:
                    spec, got = f.result()
                    out["areas"][spec] = got
                for f in more:
                    f.result()
            except BaseException:
                shared.stop("interrupted")       # (review) Ctrl-C: no slice starts, no area begins
                raise
            finally:
                # (review) the spacing and the lock outlive every area thread: a slice in flight ends under them,
                # however often the wait is interrupted
                while True:
                    try:
                        ex.shutdown(wait=True)
                        break
                    except KeyboardInterrupt:
                        shared.stop("interrupted")
                over.set()
                lf.NET_PACE_S, store.ISOLATION = pace0, iso0
            _settle_shared(con, todo, out)
            refresh.link(con)        # (2026-12-31) it goes over every stored deal: after each area it was half the run's work
            con.commit()
    except Busy as ex:
        out["error"] = f"busy: {ex}"
        return out
    out["wall_s"] = round(time.monotonic() - t0, 1)
    read = sum(int(a.get("sites_read") or 0) for a in out["areas"].values())
    out["sites_read"], out["sites_per_s"] = read, round(read / max(out["wall_s"], 0.1), 3)
    why = shared.stopped()
    if why:
        out["stopped"] = why
    return out


# ------------------------------------------------------------------------------------------------ command line
def add_parser(sub) -> None:
    x = sub.add_parser("onboard", help="onboard a city with no hand steps (atlas/onboard.py): its boundary's venues "
                                       "(OSM extract + Overture websites), every site not yet screened read once "
                                       "(the screen, deep), offer pages enrolled for the morning refresh, tiers, a "
                                       "report in data/reports/; resumable and idempotent (network + LLM)")
    x.add_argument("area", nargs="?", help="'San Diego, CA' | 'CA San Diego' | 's,w,n,e' | a GeoJSON or .poly file")
    x.add_argument("--queue", help="file of areas, one per line: run them in turn (overnight)")
    x.add_argument("--areas", help="several areas, separated by ';' (\"Clifton, NJ; Passaic, NJ\"): as --queue")
    x.add_argument("--parallel", type=int, default=1,
                   help=f"with --areas or --queue: read up to this many areas at once (at most {PARALLEL_MAX}; "
                        "only `jobs national` follows this machine's room), in this "
                        "one process and under the one lock; no host is asked faster than alone, a shared network "
                        "at most twice a second, and every area stops at the first usage-limit answer (default 1: "
                        "in turn)")
    x.add_argument("--dry-run", action="store_true", help="fetch nothing, write nothing: counts and an estimate")
    x.add_argument("--max-sites", type=int, default=0, help="read at most this many sites this run (per area)")
    x.add_argument("--usd", type=float, default=RUN_USD, help="stop starting slices once this run spent this much "
                                                             "(one area; with --queue, the whole queue; default: no "
                                                             "ceiling, the calls run on the subscription)")
    x.add_argument("--outside-circle", action="store_true", help="only venues outside the old screen circle")
    x.add_argument("--stop-at", default=STOP_AT, help="local HH:MM after which no slice starts and no area begins, "
                                                     f"nor in the {QUIET_H:g} h after it ('none': no stop)")
    x.add_argument("--lanes", type=int, default=2)
    x.add_argument("--chunk", type=int, default=60)
    x.add_argument("--report-dir", default=None)
    x.add_argument("--save-pages", default=None, help="SQLite file: the text of every page a new deal cites (for a hand check)")
    x.add_argument("--json", action="store_true", help="print the whole result as JSON")


def cli(a) -> int:
    specs = None
    if getattr(a, "areas", None):
        if a.queue or a.area:
            print("give one of: an area, --areas, --queue FILE")
            return 2
        specs = [x.strip() for x in a.areas.split(";") if x.strip()]
    elif a.queue and (getattr(a, "parallel", 1) or 1) > 1 and not a.dry_run:
        specs = read_queue(a.queue)
    if specs is not None and (getattr(a, "parallel", 1) or 1) > 1 and not a.dry_run:
        if a.save_pages:
            print("--save-pages is for one area at a time (not with --parallel)")
            return 2
        out = run_parallel(specs, a.parallel, max_sites=a.max_sites, usd=a.usd, outside_circle=a.outside_circle,
                           stop_at=a.stop_at, lanes=a.lanes, chunk=a.chunk, report_dir=a.report_dir)
        print(json.dumps(out, default=str, indent=1))
        return 1 if out.get("error") else 0
    if specs is not None:                # --areas without --parallel: the queue's path, from a temporary queue file
        import atexit
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("\n".join(specs) + "\n")
        a.queue = f.name
        atexit.register(lambda p=f.name: os.path.exists(p) and os.remove(p))
    if a.queue and a.dry_run:
        # (review of #62) `--queue FILE --dry-run` used to ignore --dry-run and run the whole queue for real (the
        # screen fetched sites and spent). Now each area's own dry run: counts and an estimate, nothing fetched or
        # written, no lock taken
        out: dict = {"dry_run": True, "areas": {}}
        for spec in read_queue(a.queue):
            try:
                out["areas"][spec] = run(spec, dry_run=True, max_sites=a.max_sites, usd=a.usd,
                                         outside_circle=a.outside_circle, stop_at=a.stop_at, lanes=a.lanes,
                                         chunk=a.chunk, report_dir=a.report_dir, save_pages=a.save_pages)
            except (ValueError, FileNotFoundError, RuntimeError, OSError) as ex:
                out["areas"][spec] = {"error": str(ex)[:200]}
        print(json.dumps(out, default=str, indent=1))
        return 0
    if a.queue:
        out = run_queue(a.queue, max_sites=a.max_sites, usd=a.usd, outside_circle=a.outside_circle,
                        stop_at=a.stop_at, lanes=a.lanes, chunk=a.chunk, report_dir=a.report_dir, save_pages=a.save_pages)
        print(json.dumps(out, default=str, indent=1))
        return 1 if out.get("error") else 0
    if not a.area:
        print("give an area or --queue FILE")
        return 2
    try:
        out = run(a.area, dry_run=a.dry_run, max_sites=a.max_sites, usd=a.usd, outside_circle=a.outside_circle,
                  stop_at=a.stop_at, lanes=a.lanes, chunk=a.chunk, report_dir=a.report_dir, save_pages=a.save_pages)
    except (ValueError, FileNotFoundError, RuntimeError) as ex:
        print(f"onboard: {ex}")
        return 2
    if a.json or a.dry_run:
        print(json.dumps(out, default=str, indent=1))
    else:
        print(json.dumps({k: out.get(k) for k in ("area", "status", "wall_s", "report", "sites_left", "deals_new",
                                                  "deals_new_by_tier", "offer_sites", "ledger_usd", "error")},
                         default=str, indent=1))
    return 1 if out.get("error") else 0
