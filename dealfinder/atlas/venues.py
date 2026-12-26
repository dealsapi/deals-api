"""Atlas map layer (docs/ATLAS.md): OpenStreetMap food and drink venues fetched lazily per tile for any lat/lon on
Earth, plus the time zone, area label, place geocoding and venue matching the other atlas modules need.

Public functions (the contract):
    ensure_venues(lat, lon, radius_m, timeout_s=20) -> dict     load missing tiles (network, bounded by timeout_s)
    nearby(lat, lon, radius_m) -> list[dict]                    DB only, nearest first, each with distance_m
    tz_of(lat, lon) -> str                                      IANA zone, offline, worldwide
    area_label(lat, lon) -> str                                 "North Park, San Diego, CA"; cached per ~450 m square
    area_names(lat, lon) -> list[str]                           the label's neighbourhood plus other names in use nearby
    geocode_place(text, near=None) -> Place | None              typed place -> {"lat","lon","label","alternatives",
                                                                "ambiguous","kind","snapped"}; "near me" -> None
    country_of(lat, lon) -> str | None                          ISO 3166-1 alpha-2 ("US", "GB"), offline
    densest_point(points) -> (lat, lon) | None                  middle of the densest cluster of points
    merge_duplicate_venues(dry_run=False) -> dict               same name within 60 m -> one venue
    hours_from_page(raw_html, addr=None) -> str | None          opening hours a venue's own page states, OSM syntax
    set_site_hours(con, venue_id, spec, url) -> bool            store them (map hours win), marked meta 'hours:<id>'
    match_venue(name, addr, lat, lon, radius_m) -> dict | None  fuzzy name + distance; may create an 'agent/' venue
    import_snapshot() -> dict                                   one-time seed from data/snapshot (CLI --import-snapshot)

Data, services and the terms relied on (all read 2026-11-09):
  * Venue data is OpenStreetMap, licensed ODbL 1.0 (https://www.openstreetmap.org/copyright). Anything that shows it
    must carry ATTRIBUTION ("(c) OpenStreetMap contributors"); a derived database we redistribute stays ODbL.
  * Overpass API public instances (https://dev.overpass-api.de/overpass-doc/en/preface/commons.html: the main
    instance asks for fewer than 10,000 queries and 1 GB a day; https://wiki.openstreetmap.org/wiki/Overpass_API
    lists the instances). We send an identifying User-Agent, one query per group of tiles, at most
    MAX_PER_MIRROR requests at a time per instance, keep every tile for 60 days and back off after failures.
    Per-instance policy, from the wiki's instance table (read 2026-11-09): main instance overpass-api.de "under
    10,000 queries per day and 1 GB per day", send a User-Agent, pause 30 s after HTTP 429/406, "nowadays this server
    is overloaded"; maps.mail.ru (VK Maps) "currently no requests limitations"; overpass.private.coffee "no rate
    limit in place", large projects announce themselves first.
    Not used: overpass.openstreetmap.fr (it answers "only available to white-listed usages" to our User-Agent, so it
    is not for us), the regional instances (osm.ch, atownsend.org.uk, maprva.org, ovp.dresel.systems: Europe only)
    and overpass.kumi.systems (now the same host as private.coffee). Every other global instance on the wiki list
    (NextGIS, Overpass.ch, FairwayMapper, Geofabrik, Tracestrack, Overspan, Mapsource) needs an API key, i.e. an
    account: not added without the owner's go-ahead (overpass.nextgis.com and api.overpass.ch have free tiers).
    Measured 2026-11-09 (docs/ATLAS.md): the wait on the main instance is the server's queue, not our query. A
    one-node query (`node(1);out;`) took 26 s and 41 s on its two backends, the same as a four-tile venue query;
    /api/status did not answer within 20 s. So a smaller first query, `qt`, or a lower [timeout:] cannot make a cold
    load faster; what helps is asking every mirror at once and retrying quick gateway errors (502/504) promptly,
    which is what _fetch_elements does. The slot check via /api/status is not used: it was slower than the query.
  * A tile is read from the local extract (EXTRACT, built by osm_build.py) when wholly inside it: the same
    OSM data, cut from the OpenStreetMap planet on AWS Open Data (osm-pds) with data/seed/us.poly (ODbL 1.0,
    (c) OpenStreetMap contributors; before 2026-12-15 from Geofabrik's US file), no network. (2026-11-27) The 60-day refresh reads
    it too (rebuilt monthly: osm_extract.py, ops/atlas-osm-extract.sh); Overpass is asked only with ATLAS_OVERPASS=1.
  * Nominatim public instance (https://operations.osmfoundation.org/policies/nominatim/, re-read 2026-11-27): an
    absolute maximum of 1 request a second, an identifying User-Agent, results cached; systematic queries, "including
    reverse queries in a grid", and periodic bulk geocoding are not acceptable. (review of #80) So no reverse lookup
    is ever sent: area_label is offline (the cached labels, the neighbours' agreement, the map's place nodes). The
    only Nominatim use left is a place a person typed in an ask (_search_places, purpose "geocode-typed"). (2026-11-27)
    The owner set Nominatim to "api-client" in thirdparty.ROBOTS (its robots.txt disallows /search for all agents; he
    decided that interactive typed-place lookups under the usage policy are API use, not crawling), so those are
    asked; a replay or a process on a DB copy sends none (thirdparty.run_cap), and a refused, capped or resting
    Nominatim leaves the offline gazetteer. Every call (and every Overpass query) goes
    through atlas/thirdparty.py: one rate limit across our processes, robots.txt per that table, a refusal rests the
    host on the shared ladder, a per-run cap of Nominatim lookups (50), a request-log row per call.
  * Time zones are offline (tzfpy, see tz_of): no service.
  Risk to flag: both public services are best-effort with no SLA. On 2026-11-09 a cold tile took 17 to 86 s when it
  loaded at all (one of five never did inside 150 s); a hosted product needs its own Overpass instance, a keyed
  instance, or regional extracts.

Threading rules:
  * Safe to call from any thread. No SQLite write transaction is held across a network call: fetches happen in
    background fetcher threads that open their own short-lived connection only to store a finished result.
  * A tile is fetched by at most one fetcher per process (_inflight). A caller whose timeout_s runs out gets the tile
    back under "failed"/"pending" while the fetch carries on (up to FETCH_HARD_S) and stores its result for the next
    call; in a short-lived CLI process that background work dies with the process.
"""
import gzip
import hashlib
import json
import math
import os
from ..switches import switch as _switch
import queue
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from . import scope as _scope, store, thirdparty as _tp
from .. import brands as _brands
from ..places import with_diet
from ..store import brand_key as _brand_key_of, canon_brand as _canon_brand

ROOT = Path(__file__).resolve().parent.parent.parent
ATTRIBUTION = "© OpenStreetMap contributors"
UA = _tp.APP_UA      # the app identifier; requests send thirdparty.user_agent() (adds ATLAS_CONTACT when set)

# ---- what we load: AMENITIES, CRAFTS (craft=brewery), PLACE_KINDS (named place nodes for area_label), defined in
# osm_build.py (the extract build runs there without the server's dependencies) ----
# ---- tiles: fixed 0.03 degree squares (TILE_DEG, 3.3 km north-south), independent of store cells. Same grid as the
# old places.py tiles, so the October fetch log maps one-to-one onto tiles (import_snapshot). ----
from .osm_build import (AMENITIES, CRAFTS, PLACE_KINDS, TILE_DEG, EXTRACT_TAGS as _EXTRACT_TAGS,  # noqa: E402,F401
                        build_extract, read_poly as _read_poly, tile_of, wrap_lon as _wrap_lon, write_extract)  # noqa: F401 - re-exported
TILE_TTL_S = 60 * 86400          # map data older than this is reloaded, and never loaded (docs/DECISIONS.md "The map may be 60 days old")
FAIL_BACKOFF_S = 60              # a tile that failed is not retried sooner than this
STALE_BACKOFF_S = 6 * 3600       # a loaded tile whose refresh failed keeps serving; next refresh attempt after this
MAX_TILES_PER_QUERY = 6          # one Overpass query per group of tiles
MAX_TILES_PER_CALL = 64          # a radius that needs more than this is clipped to the nearest tiles

# ---- Overpass mirrors (order = preference when equally healthy) ----
MIRRORS = ["https://overpass-api.de/api/interpreter",
           "https://overpass.private.coffee/api/interpreter",
           "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
MIRROR_TIMEOUT_S = 60            # socket timeout per attempt; measured good answers took 15 to 54 s (2026-11-09)
HEDGE_S = 0.0                    # every mirror is asked at once and the first good answer wins (see module doc:
                                 # the wait is each server's queue, so asking in turn only adds the waits up)
RETRY_GAP_S = 4.0                # pause before asking the same mirror again after a slow failure, times its attempt
FAST_FAIL_S = 5.0                # a failure quicker than this is a gateway shedding load (502/504), not a spent try
FAST_RETRY_GAP_S = 2.0           # ... and is retried after this pause, times its fast-failure count (cap 10 s)
REFUSED_PAUSE_S = 30.0           # (review of #57) after a mirror's 401 / 403 / 406 / 429 / 451: not asked again this fetch
MAX_FAST_RETRIES = 6             # quick failures retried per mirror per fetch, on top of MAX_ATTEMPTS
MAX_ATTEMPTS = 3                 # per mirror per fetch
FETCH_HARD_S = 150               # a fetcher gives up (tile marked failed) after this, whatever the callers' timeouts
MAX_PER_MIRROR = 2               # concurrent requests per mirror, process-wide (the main instance gives 2 slots per IP)
COOLDOWN_S = 120                 # a mirror that just failed is asked last for this long, doubling per failure in a
                                 # row (cap 30 min); after 2 failures in a row it is only asked when nothing else is
                                 # in flight, so a dead mirror is probed rarely instead of on every fetch

NOMINATIM = "https://nominatim.openstreetmap.org"
NOMINATIM_TIMEOUT_S = 4

_lock = threading.Lock()                         # guards _inflight and _health
_inflight: dict[str, threading.Event] = {}       # tile -> set when its fetch has finished (either way)
_health: dict[str, dict] = {}                    # mirror -> {"fail_until", "fails", "ewma"}
_slots: dict[str, threading.Semaphore] = {}
STATS: Counter = Counter()                       # "<host> ok" / "<host> fail" counts for this process (measurement)


def _now() -> float:
    return time.time()


def _ts(iso: str | None) -> float:
    try:
        d = datetime.fromisoformat(iso)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        return 0.0


# ------------------------------------------------------------------------------------------------------- tile math
# tile_of (and _wrap_lon) come from osm_build.py, which writes the extract's tile index with it
def tile_bounds(tile: str) -> tuple[float, float, float, float]:
    """(south, west, north, east), rounded so the Overpass bbox is stable text."""
    i, j = (int(x) for x in tile.split("_"))
    return (round(i * TILE_DEG, 6), round(j * TILE_DEG, 6), round((i + 1) * TILE_DEG, 6), round((j + 1) * TILE_DEG, 6))


def _dist_to_tile(lat: float, lon: float, tile: str) -> float:
    s, w, n, e = tile_bounds(tile)
    dl = (lon - (w + e) / 2 + 180) % 360 - 180          # shortest way round to the tile's centre
    clon = lon if abs(dl) <= (e - w) / 2 else (w if dl < 0 else e)
    return store.haversine_m(lat, lon, min(max(lat, s), n), clon)


def tiles_within(lat: float, lon: float, radius_m: float) -> list[str]:
    """Tiles that intersect the circle, the one containing the point first, then nearest first."""
    lon = _wrap_lon(lon)
    lat = max(-89.99, min(89.99, lat))
    home = tile_of(lat, lon)
    dlat = radius_m / 111_000
    dlon = min(180.0, radius_m / (111_000 * max(0.01, math.cos(math.radians(lat)))))
    out = {home}
    for i in range(math.floor(max(-90.0, lat - dlat) / TILE_DEG), math.floor(min(89.999, lat + dlat) / TILE_DEG) + 1):
        for jj in range(math.floor((lon - dlon) / TILE_DEG), math.floor((lon + dlon) / TILE_DEG) + 1):
            j = math.floor(_wrap_lon((jj + 0.5) * TILE_DEG) / TILE_DEG)   # wrap across the antimeridian
            t = f"{i}_{j}"
            if t not in out and _dist_to_tile(lat, lon, t) <= radius_m:
                out.add(t)
    rest = sorted(out - {home}, key=lambda t: _dist_to_tile(lat, lon, t))
    return [home] + rest


def _open_ocean(tile: str) -> bool:
    """True when the tile's centre and corners are all in a nautical 'Etc/GMT' zone, i.e. beyond every country's
    territorial waters (the zone polygons cover land plus about 22 km of sea). Such a tile has no venues, so it is
    marked loaded-empty without a network call."""
    s, w, n, e = tile_bounds(tile)
    try:
        return all(_tz_raw(la, lo).startswith("Etc/")
                   for la, lo in (((s + n) / 2, (w + e) / 2), (s, w), (s, e), (n, w), (n, e)))
    except Exception:
        return False


# ------------------------------------------------------------------------------------------------- OSM -> venue row
def brand_key_for(name: str | None, brand_tag: str | None = None) -> str | None:
    """The package's brand key for a venue. An OSM brand tag marks a chain: its key is the known chain it resolves to
    (brands.resolve: "Starbucks Coffee" -> starbucks) or store.brand_key of the tag. With no brand tag the NAME must
    resolve to a chain we know ("Taco Bell Cantina" -> taco bell); otherwise the venue is local and has no brand_key.
    (The old places.py also gave every untagged fast_food venue its own name as a brand; Atlas does not, so a lone
    taqueria never triggers a brand job.)"""
    try:
        if brand_tag:
            return _brands.resolve(brand_tag) or _canon_brand(_brand_key_of(brand_tag)) or None
        return _brands.resolve(name) if name else None
    except Exception:
        return _canon_brand(_brand_key_of(brand_tag)) if brand_tag else None


# Multi-branch brands the map does not tag (round 6: Bareburger 13 venues, Eureka!, The Kebab Shop had no brand_key,
# so nothing downstream could tell them from a one-off). Evidence that a name is a brand, strongest first:
#   sibling    venues of the same normalised name already carry one brand_key (the map tagged some branches)
#   site       two or more venues of that name in different cells give the same own website (registrable domain)
#   frequency  the same name of two or more words at BRAND_FREQ_VENUES+ venues in BRAND_FREQ_CELLS+ cells of one
#              country (a one-word name repeats by chance: Sakura, Union, Harry's)
# A brand_key marks a multi-branch business; whether it is a national chain (brand jobs, no site sweep) is still
# discover.is_national: in the brand registry, or 25+ venues.
BRAND_FREQ_VENUES, BRAND_FREQ_CELLS = 8, 6
_BRAND_GENERIC = {"the", "a", "and", "of", "bar", "grill", "restaurant", "cafe", "coffee", "kitchen", "pub", "tavern", "house",
                  "pizza", "pizzeria", "sushi", "thai", "chinese", "indian", "mexican", "deli", "bakery", "bistro", "diner",
                  "food", "foods", "court", "truck", "cart", "market", "express", "garden", "palace", "king", "golden",
                  "dragon", "hong", "kong", "new", "york", "china", "star", "lucky", "wok", "noodle", "noodles", "burger",
                  "burgers", "taco", "tacos", "taqueria", "halal", "fried", "chicken", "ice", "cream", "tea", "juice",
                  "lounge", "club", "room", "corner", "village", "city", "union", "station", "street", "st", "hot", "dog",
                  "dogs", "bbq", "grille", "cantina", "inn", "hotel", "lobby", "rooftop", "terrace", "great", "wall", "no", "1"}


def assign_brand_keys(con: sqlite3.Connection | None = None, names: set[str] | None = None, dry_run: bool = False) -> dict:
    """Give brand_key to venues of multi-branch brands the map left untagged (rules above). `names` limits the work
    to those normalised names (a tile load passes the names it just stored). Returns {"venues": n, "brands": n,
    "by_rule": {...}, "examples": [...]}. Caller's transaction when `con` is given; else its own, committed."""
    from . import verify
    own = con is None
    con = con or _own_con()
    out = {"venues": 0, "brands": 0, "by_rule": {}, "examples": []}
    try:
        groups: dict[str, list] = {}
        sql = "SELECT venue_id, name, norm_name, brand_key, cell, website, lat, lon FROM venues WHERE name != ''"
        if names is not None:
            names = {n for n in names if n}
            if not names:
                return out
            rows = []
            lst = sorted(names)
            for i in range(0, len(lst), 400):
                rows += con.execute(sql + f" AND norm_name IN ({','.join('?' * len(lst[i:i + 400]))})", lst[i:i + 400]).fetchall()
        else:
            rows = con.execute(sql).fetchall()
        for r in rows:
            if r["norm_name"]:
                groups.setdefault(r["norm_name"], []).append(r)
        new_names: dict[str, str] = {}
        for nn, vs in groups.items():
            bare = [v for v in vs if not v["brand_key"]]
            if not bare:
                continue
            if len(vs) < 2 and not any("/location" in str(v["website"] or "").lower() for v in bare):
                continue
            country = lru_cache(maxsize=None)(lambda la, lo: country_of(la, lo))
            cc = {v["venue_id"]: country(round(v["lat"], 1), round(v["lon"], 1)) for v in vs} if len(vs) <= 400 else {}
            keys = Counter(v["brand_key"] for v in vs if v["brand_key"])
            words = [w for w in nn.split() if w not in _BRAND_GENERIC]
            picks: dict[str, tuple[str, str]] = {}
            if len(keys) == 1 and (keys.most_common(1)[0][1] >= 3 or keys.most_common(1)[0][1] * 2 >= len(vs)) and words:
                k = next(iter(keys))
                tagged = {cc.get(v["venue_id"]) for v in vs if v["brand_key"]}
                for v in bare:
                    if cc.get(v["venue_id"]) in tagged:
                        picks[v["venue_id"]] = (k, "sibling")
            if not keys and words:
                k = _canon_brand(_brand_key_of(vs[0]["name"]))
                by_host: dict[str, list] = {}
                for v in bare:
                    h = verify.host_of(v["website"]) if v["website"] else ""
                    if h and not verify._in(h, verify.SHARED_HOSTS) and verify.classify(v["website"]) == "other":
                        by_host.setdefault(verify.reg_domain(h), []).append(v)
                shared = [x for x in by_host.values() if len({v["cell"] for v in x}) >= 2]
                if k and shared:
                    cs = {cc.get(v["venue_id"]) for x in shared for v in x}
                    for v in bare:                       # every branch of that name in the countries the site covers
                        if cc.get(v["venue_id"]) in cs:
                            picks[v["venue_id"]] = (k, "site")
                elif k and len(nn.split()) >= 2 and len(words) >= 1:
                    per: dict = {}
                    for v in bare:
                        per.setdefault(cc.get(v["venue_id"]), []).append(v)
                    for c_, x in per.items():
                        if c_ and len(x) >= BRAND_FREQ_VENUES and len({v["cell"] for v in x}) >= BRAND_FREQ_CELLS:
                            for v in x:
                                picks[v["venue_id"]] = (k, "frequency")
            if not picks and not keys and words:
                # its own website is one branch page of a list of branches (/locations/<branch>): a multi-branch
                # business even where the map holds one of its venues (Eureka!, Blanco, Dos Caminos)
                k = _canon_brand(_brand_key_of(vs[0]["name"]))
                for v in bare:
                    if k and re.search(r"/(?:locations?|our-locations)/[a-z0-9][a-z0-9-]+", str(v["website"] or "").lower()):
                        picks[v["venue_id"]] = (k, "branch_page")
            if not picks:
                continue
            out["brands"] += 1
            for vid, (k, rule) in picks.items():
                out["venues"] += 1
                out["by_rule"][rule] = out["by_rule"].get(rule, 0) + 1
                new_names[k] = new_names.get(k) or vs[0]["name"]
                if not dry_run:
                    con.execute("UPDATE venues SET brand_key=? WHERE venue_id=? AND brand_key IS NULL", (k, vid))
            if len(out["examples"]) < 400:
                k, rule = next(iter(picks.values()))
                out["examples"].append(f"{rule}: {vs[0]['name']} -> {k!r} ({len(picks)} of {len(vs)} venues)")
        if not dry_run and new_names:
            _upsert_brands(con, new_names)
            if own:
                con.commit()
    finally:
        if own:
            con.close()
    return out


def _addr_of(t: dict) -> str:
    street = " ".join(x for x in (t.get("addr:housenumber"), t.get("addr:street")) if x).strip()
    if not street:
        return ""
    city = (t.get("addr:city") or "").strip()
    return f"{street}, {city}" if city else street


def _row_from_element(el: dict, fetched_at: str) -> dict | None:
    t = el.get("tags") or {}
    if t.get("amenity") not in AMENITIES and t.get("craft") not in CRAFTS:
        return None                                   # a place node (see _place_from_element), or not ours
    name = (t.get("name") or "").strip()
    lat = el.get("lat", (el.get("center") or {}).get("lat"))
    lon = el.get("lon", (el.get("center") or {}).get("lon"))
    if not name or lat is None or lon is None:
        return None
    amenity = t.get("amenity") if t.get("amenity") in AMENITIES else (
        t.get("craft") if t.get("craft") in CRAFTS else t.get("amenity"))
    brand = (t.get("brand") or "").strip() or None
    if not brand and (t.get("brand:wikidata") or t.get("brand:wikipedia")):
        brand = name                                  # tagged as a chain's branch with no brand name: its own name
    return {"venue_id": f"{el['type']}/{el['id']}", "name": name[:200], "norm_name": _brands.norm_name(name),
            "brand_key": brand_key_for(name, brand), "amenity": amenity, "cuisine": with_diet(t.get("cuisine"), t),
            "lat": float(lat), "lon": float(lon), "cell": store.cell_of(float(lat), float(lon)),
            "website": t.get("website") or t.get("contact:website") or t.get("brand:website"),
            "opening_hours": t.get("opening_hours"), "addr": _addr_of(t), "source": "osm", "fetched_at": fetched_at,
            "_brand_name": brand}


def _place_from_element(el: dict) -> list | None:
    """[name, lat, lon, kind] for a named place=suburb|neighbourhood|quarter node, else None."""
    t = el.get("tags") or {}
    if t.get("place") not in PLACE_KINDS or t.get("amenity") or el.get("lat") is None:
        return None
    name = (t.get("name:en") or t.get("name") or "").strip()
    return [name[:80], round(float(el["lat"]), 5), round(float(el["lon"]), 5), t["place"]] if name else None


_COLS = ("venue_id", "name", "norm_name", "brand_key", "amenity", "cuisine", "lat", "lon", "cell", "website",
         "opening_hours", "addr", "source", "fetched_at")
_INSERT = f"INSERT OR REPLACE INTO venues ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})"


def _own_con(busy_s: float | None = None) -> sqlite3.Connection:
    """A private connection for a background thread (closed by the caller), so fetcher threads never leave a
    thread-local connection behind. store.connect() has already created the schema."""
    con = sqlite3.connect(str(store.DB), timeout=store.BUSY_S if busy_s is None else busy_s,
                          isolation_level=store.ISOLATION)
    con.row_factory = sqlite3.Row
    return con


@lru_cache(maxsize=1)
def _seed_brands() -> dict:
    try:
        return json.loads((ROOT / "data" / "seed" / "brand_sources.json").read_text()).get("brands") or {}
    except Exception:
        return {}


def _upsert_brands(con: sqlite3.Connection, names: dict[str, str | None]) -> None:
    """brands rows for these brand keys: n_venues recounted from venues; name from the seed, the OSM brand tag or the
    key; domains / deals_url from data/seed/brand_sources.json when the brand is listed there. Caller commits."""
    keys = [k for k in names if k]
    seed = _seed_brands()
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        counts = dict(con.execute(f"SELECT brand_key, COUNT(*) FROM venues WHERE brand_key IN "
                                  f"({','.join('?' * len(chunk))}) GROUP BY brand_key", chunk).fetchall())
        for k in chunk:
            s = seed.get(k) or {}
            srcs = s.get("sources") or []
            deals_url = next((x.get("url") for kind in ("deals", "rewards", "news", "home") for x in srcs
                              if x.get("kind") == kind and x.get("url")), None) or (srcs[0].get("url") if srcs else None)
            domains = json.dumps(s["domains"]) if s.get("domains") else None
            con.execute(
                "INSERT INTO brands (brand_key, name, domains, deals_url, n_venues) VALUES (?,?,?,?,?) "
                "ON CONFLICT(brand_key) DO UPDATE SET n_venues=excluded.n_venues, "
                "name=COALESCE(brands.name, excluded.name), domains=COALESCE(excluded.domains, brands.domains), "
                "deals_url=COALESCE(excluded.deals_url, brands.deals_url)",
                (k, s.get("brand") or names.get(k) or k.title(), domains, deals_url, counts.get(k, 0)))


def _keep_known_websites(con: sqlite3.Connection, rows: list[dict]) -> None:
    """A refresh must not lose a website we hold for a venue the map has none for: discovery finds venues' own sites
    by name and wrote them to venues.website (the removed discover.find_sites; an agent's claimed site), and INSERT OR
    REPLACE would blank them every TILE_TTL_S. A website the map does give wins, but its social or directory page
    never replaces a venue's own site that Overture or Foursquare gave us (2026-12-25)."""
    from . import layers as L
    paged = {r["venue_id"]: r for r in rows if r.get("website") and
             not L._own_site(r["website"] if "//" in r["website"] else "http://" + r["website"])}
    ids = list(paged)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for v in con.execute("SELECT venue_id, website FROM venues v WHERE EXISTS (SELECT 1 FROM venue_facts f WHERE "
                             "f.venue_id=v.venue_id AND f.field='website' AND f.layer IN ('overture','fsq') AND "
                             f"f.value=v.website) AND venue_id IN ({','.join('?' * len(chunk))})", chunk).fetchall():
            paged[v["venue_id"]]["website"] = v["website"]
    bare = {r["venue_id"]: r for r in rows if not r.get("website")}
    ids = list(bare)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for v in con.execute("SELECT venue_id, website FROM venues WHERE website IS NOT NULL AND website != '' AND "
                             f"venue_id IN ({','.join('?' * len(chunk))})", chunk).fetchall():
            bare[v["venue_id"]]["website"] = v["website"]
    # opening hours read from the venue's own site (set_site_hours, marked in meta 'hours:<venue_id>') are kept the
    # same way while the map has none; when the map gains hours they win and the mark goes
    by_id = {r["venue_id"]: r for r in rows}
    ids = list(by_id)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = {m["k"][len(HOURS_META):] for m in con.execute(
            f"SELECT k FROM meta WHERE k IN ({','.join('?' * len(chunk))})", [HOURS_META + x for x in chunk]).fetchall()}
        for vid in marks:
            r = by_id[vid]
            old = con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (vid,)).fetchone()
            new_osm = (r.get("opening_hours") or "").strip()
            if _mark_src(con, vid) == "osm":             # a doubt mark on the map's own hours: gone when the map changes
                if not old or (old["opening_hours"] or "").strip() != new_osm:
                    con.execute("DELETE FROM meta WHERE k=?", (HOURS_META + vid,))
                continue
            if new_osm and old and old["opening_hours"] and not hours_differ(new_osm, old["opening_hours"]):
                con.execute("DELETE FROM meta WHERE k=?", (HOURS_META + vid,))      # the map now agrees: its value, no mark
                continue
            if old and old["opening_hours"]:
                r["opening_hours"] = old["opening_hours"]                           # the page's hours stand
                if new_osm:
                    m = con.execute("SELECT v FROM meta WHERE k=?", (HOURS_META + vid,)).fetchone()
                    try:
                        info = json.loads(m["v"]) if m else {}
                    except ValueError:
                        info = {}
                    info["osm"] = new_osm[:300]
                    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + vid, json.dumps(info)))


# what a map answer can hold, by its source: an Overpass answer has relations (multipolygon venues), the local extract
# does not (osm_build skips them). Only stored venues of these kinds can be "gone" from an answer.
OVERPASS_KINDS = ("node", "way", "relation")
EXTRACT_KINDS = ("node", "way")


# (review of #83) what keeps a venue the map no longer has (or has under another business's name): any of these, and
# the row is held and listed (venue_map_gone) instead of deleted, so nothing that hangs on it is orphaned. (table,
# column, label); a non-empty venues.website counts too ('website': a site discovery kept for it, or the map's).
_HOLD_REFS = (("deals", "venue_id", "deals"), ("deal_override", "venue_id", "override"),
              ("site_page", "venue_id", "site_page"), ("venue_site_identity", "venue_id", "identity"),
              ("page_watch", "owner", "watch"), ("rescreen_site", "owner", "rescreen"),
              ("rolling_page", "owner", "rolling"), ("watch_subpage", "owner", "subpage"))
_NAME_STOP = {"restaurant", "bar", "cafe", "the", "and", "grill", "kitchen", "lounge", "pub", "tavern", "bistro",
              "eatery", "co", "company"}


def same_business(a: str | None, b: str | None) -> bool:
    """(review of #83) Two map names of one OSM id that name the same business: equal after normalising, one's words
    within the other's ("Yong Su San Restaurant" / "Yong Su San", "Taco Bell Cantina" / "Taco Bell"), or a close
    spelling ("La Colonial" / "Le Colonial"). Not: "Burger King" / "Chipotle", "Mochinut" / "SALT Burgers + Fries".
    Pure."""
    from difflib import SequenceMatcher
    # (2026-11-29) accents folded first: norm_name drops non-ASCII ("Rōti" -> "r ti"), which split Roti
    na, nb = _fold_name(a), _fold_name(b)
    if not na or not nb:
        return False                                # (review of #85) no name to compare is not the same name
    if na == nb:
        return True
    wa = [w for w in na.split() if w not in _NAME_STOP] or na.split()
    wb = [w for w in nb.split() if w not in _NAME_STOP] or nb.split()
    if not wa or not wb:
        return False
    if set(wa) <= set(wb) or set(wb) <= set(wa):
        return True
    return SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio() >= 0.8


def _hold_refs(con: sqlite3.Connection, vid: str, website: str | None) -> list[str]:
    """What hangs on a venue (see _HOLD_REFS): [] means it can be deleted with nothing left pointing at it."""
    out = []
    for table, col, label in _HOLD_REFS:
        try:
            if con.execute(f"SELECT 1 FROM {table} WHERE {col}=? LIMIT 1", (vid,)).fetchone():
                out.append(label)
        except sqlite3.OperationalError:          # a store without that table
            pass
    if (website or "").strip():
        out.append("website")
    return out


def _extract_has(ids: list[str], path: str | None = None) -> set[str]:
    """(review of #83) Which of these 'node/1' / 'way/2' ids the local extract holds anywhere (any tile): a venue that
    moved into a tile outside this answer is not gone. One scan of the file per type and call; called only when an
    answer lacks a stored venue (a handful per reload)."""
    path = path or EXTRACT
    by: dict[str, list[int]] = {}
    for v in ids:
        ty, _, i = v.partition("/")
        if i.isdigit():
            by.setdefault(ty, []).append(int(i))
    out: set[str] = set()
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for ty, nums in by.items():
            for k in range(0, len(nums), 500):
                chunk = nums[k:k + 500]
                out |= {f"{ty}/{i}" for (i,) in con.execute(
                    f"SELECT id FROM el WHERE type=? AND id IN ({','.join('?' * len(chunk))})", (ty, *chunk))}
    finally:
        con.close()
    return out


# (2026-11-29, Geofabrik A/B) a gone id whose business the same answer has under another id this close (same_business)
# was redrawn, not closed: in the 2026-11-26 data 17 of 164 removed venues were (node -> building way or back, 0-15 m),
# among them Queenstown Bistro and Arbella with 4 active rows each. Listed why='remapped', never held.
REMAP_M = 50.0


def _fold_name(name: str | None) -> str:
    """(2026-11-29) brands.norm_name's form after folding accents ("Rōti" -> "roti"; norm_name alone drops the letter).
    (review of #85) Letters with no ASCII form (CJK, Cyrillic, "ø", "ß") are KEPT, where norm_name drops them: two
    all-CJK names both normalised to "" and compared equal, so any CJK-named venue renamed to another CJK name was
    "the same business". For ASCII names this is norm_name exactly."""
    s = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c))
    s = s.lower().replace("’", "'").replace("&", " and ").replace("+", " and ")
    s = re.sub(r"'s\b", "", s)
    return " ".join("".join(c if (c.isalnum() or c == " ") else " " for c in s).split())


def _site_host(url: str | None) -> str:
    h = (urllib.parse.urlparse((url or "").strip()).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _remapped_to(con, v, present: dict, stored: dict, claimed: set) -> str | None:
    """(review of #85) The id in this answer that is the gone venue v redrawn, or None. All of:
      - the same name after folding accents, case and punctuation (_fold_name equal: not same_business's looser
        "one name within the other" or close spelling, which would take "Joe's Pizza" for "Joe's Pizzeria")
      - the same category (amenity), within REMAP_M
      - not a different street address (both stated and different: a move across the street, a neighbour)
      - exactly one such candidate (two qualifying ids is ambiguous: held), not already claimed in this load
      - a NEW id (not a stored venue before this load): a redraw makes a new id, while a stored venue of the same
        name nearby is another branch. Exception: a stored duplicate of the same place (same street address stated
        on both, nothing hanging on it but a website of the same site), which is merged into v."""
    if v["lat"] is None or v["lon"] is None:
        return None
    name = _fold_name(v["name"])
    if not name:
        return None
    ka = _addr_key(v["addr"])
    found = []
    for vid, r in present.items():
        if vid == v["venue_id"] or vid in claimed:
            continue
        if abs(r["lat"] - v["lat"]) > 0.001 or abs(r["lon"] - v["lon"]) > 0.0015:
            continue
        if _dist_m(v["lat"], v["lon"], r["lat"], r["lon"]) > REMAP_M or _fold_name(r["name"]) != name:
            continue
        if (r.get("amenity") or "") != (v["amenity"] or ""):
            continue
        same = _same_addr(ka, _addr_key(r.get("addr")))
        if same is False:
            continue
        if vid in stored:
            if same is not True:
                continue
            refs = _hold_refs(con, vid, stored[vid]["website"])
            if refs and (refs != ["website"] or _site_host(stored[vid]["website"]) != _site_host(v["website"])):
                continue
        found.append(vid)
    return found[0] if len(found) == 1 else None


def _dist_m(la1: float, lo1: float, la2: float, lo2: float) -> float:
    import math
    return math.hypot((la1 - la2) * 111_195.0, (lo1 - lo2) * 111_195.0 * math.cos(math.radians((la1 + la2) / 2)))


def _list_held(con, vid: str, name: str | None, tile: str | None, now: str, data_at: str | None, why: str,
               refs: list[str], old_name: str | None = None, new_id: str | None = None) -> None:
    d = con.execute("SELECT COUNT(*), COALESCE(SUM(status='active'), 0) FROM deals WHERE venue_id=?", (vid,)).fetchone()
    con.execute(
        "INSERT INTO venue_map_gone (venue_id, name, tile, first_at, checked_at, data_at, deals_active, deals_total, "
        "why, old_name, refs, new_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(venue_id) DO UPDATE SET "
        "name=excluded.name, new_id=excluded.new_id, "
        "tile=COALESCE(excluded.tile, tile), checked_at=excluded.checked_at, data_at=excluded.data_at, "
        "deals_active=excluded.deals_active, deals_total=excluded.deals_total, refs=excluded.refs, "
        # a different reason restarts the hold; the same one, or any on a renamed venue, keeps its start. The name
        # before a rename stays until that name is back (2026-12-22: also while the venue is off the map)
        "first_at=CASE WHEN why=excluded.why OR old_name IS NOT NULL THEN first_at ELSE excluded.first_at END, "
        "old_name=COALESCE(old_name, excluded.old_name), "
        "why=excluded.why",
        (vid, name, tile, now, now, data_at or now, d[1], d[0], why, old_name, json.dumps(refs), new_id))


def _read_soon(con, vid: str, now: str) -> None:
    """(2026-12-22) A venue just seen renamed: its pages and those its active deals cite are due now in the refresh
    queue, so the next read can say whose the deals are (doubt.renamed_page). No page that refused us, and the usual
    pace per host."""
    try:
        con.execute(
            "UPDATE page_watch SET next_due=? WHERE scope='venue' AND outcome NOT IN ('screened_none', 'refused') AND "
            "next_due > ? AND EXISTS (SELECT 1 FROM deals WHERE venue_id=? AND status='active') AND url IN "
            "(SELECT url FROM page_watch WHERE owner=? UNION SELECT e.url FROM evidence e JOIN deals d USING (deal_id) "
            "WHERE d.venue_id=? AND d.status='active' AND e.kind='venue_site')", (now, now, vid, vid, vid))
    except sqlite3.OperationalError:          # a store without the page tables
        pass


def _layer_twins(con, rows: list[dict]) -> dict[str, str]:
    """{map id: our id} of the map's new places that we already hold from Overture or Foursquare (the name and distance
    by which such a record is matched to a map venue, layers.apply_overture). Each venue of ours is taken once."""
    from . import layers as L
    have, out, geo = L.on_file(con, [r["venue_id"] for r in rows]), {}, {}
    pad = L.OVERTURE_M / 70_000                     # degrees, enough for longitude up to latitude 50
    for r in rows:
        if r["venue_id"] in have:
            continue
        ours = L.Index(v for v in L._venues_in(con, (r["lat"] - pad, r["lon"] - pad, r["lat"] + pad, r["lon"] + pad))
                       if v["venue_id"].startswith(("overture/", "fsq/")) and v["venue_id"] not in out.values())
        v = ours.match(r["name"], r["lat"], r["lon"], L.OVERTURE_M)
        if not v and ours.grid:
            t = tile_of(r["lat"], r["lon"])
            if t not in geo:
                geo[t] = L.place_words(con, tile_bounds(t))
            near = [x for _, x in ours.near(r["lat"], r["lon"], L.TWIN_M) if L._twin_name(r["name"], x["name"], geo[t])]
            v = near[0] if len(near) == 1 else None
        if v:
            out[r["venue_id"]] = v["venue_id"]
    return out


def _store_tiles(tiles: list[str], elements: list[dict], data_at: str | None = None, busy_s: float | None = None,
                 kinds: tuple = OVERPASS_KINDS) -> int:
    """Write one finished map answer (Overpass, or the local extract with kinds=EXTRACT_KINDS): venues, the tiles'
    rows, brands. One short transaction. A venue the map gives no website keeps the one already stored for it
    (_keep_known_websites). data_at: when the map data was cut (the local extract's date), written as the tiles'
    fetched_at; default now. busy_s: how long to wait for another process's write lock (an ask waits ASK_MAP_BUSY_S).
    (2026-11-27) A stored venue counts as gone from the map only if its id is of a kind the answer can hold: never an
    October-seed 'geo/' venue (stored with source 'osm' but never on the map), never a relation after an extract
    read. (review of #83) Nor one the extract still holds in another tile (it moved). A gone venue that anything
    hangs on (_hold_refs: deal rows, an owner override, a website, site pages, screening or rescreen state) is held
    and listed (venue_map_gone why='gone'); only one nothing hangs on is deleted. A venue the answer has under a
    different business's name (same_business) that anything hangs on is listed why='renamed'. Either listing holds
    the venue's deal rows from serving (atlas/doubt.py). (2026-11-29) A gone venue whose business this answer has
    under another id within REMAP_M (redrawn) is listed why='remapped' with that new_id instead, and is not held.
    (2026-12-22) A renamed venue that is then gone keeps its listing's old_name and start, so it is 'renamed' again when
    it returns; it is never 'remapped', which would serve the old business's deals.
    (2026-12-25) A place new on the map that we already hold from Overture or Foursquare (_layer_twins) is not stored a
    second time: ours stays, and takes the map's opening hours and own website where it has none."""
    from . import layers as L
    from . import site_finder as _sf
    now = store.now_iso()
    by_tile: dict[str, list[dict]] = {t: [] for t in tiles}
    extra, names = [], {}
    places: dict[str, list] = {t: [] for t in tiles}
    for el in elements:
        pl = _place_from_element(el)
        if pl:
            if tile_of(pl[1], pl[2]) in places:
                places[tile_of(pl[1], pl[2])].append(pl)
            continue
        r = _row_from_element(el, now)
        if not r or not _scope.in_us(r["lat"], r["lon"]):
            continue                                  # (2026-11-27) US only: a border tile's other side is not stored
        names[r["brand_key"]] = r.pop("_brand_name") or names.get(r["brand_key"])
        (by_tile[tile_of(r["lat"], r["lon"])] if tile_of(r["lat"], r["lon"]) in by_tile else extra).append(r)
    con = _own_con(busy_s)
    # every venue this answer has, wherever its centre is: one moved into a neighbouring tile of the same answer is
    # not "gone" from its old tile (it was deleted there, losing its kept website, before the reinsert)
    present = {r["venue_id"]: r for rs in list(by_tile.values()) + [extra] for r in rs}
    try:
        store.ensure_map_gone(con)                  # a store opened by an older process may not have it yet
        # (review of #85) a venue listed 'remapped' (old id -> new_id) IS its new id's element: the element is
        # written under the old id, so its row, website, deals, overrides and screening state stay where they are and
        # no second venue appears; a later reload does the same (stable). The old id itself back on the map ends it.
        alias = {r[1]: r[0] for r in con.execute(
            "SELECT venue_id, new_id FROM venue_map_gone WHERE why='remapped' AND new_id IS NOT NULL")}
        aliased: set = set()
        for new_id, old_id in alias.items():
            if new_id in present and old_id not in present:
                r = present.pop(new_id)
                r["venue_id"] = old_id
                present[old_id] = r
                aliased.add(old_id)
        alias_of = {old_id: new_id for new_id, old_id in alias.items()}
        ids = list(present)
        # the stored venues each tile's answer lacks (read before the write transaction; after an extract read checked
        # against the whole file, so a venue that moved to a tile outside this answer is not gone)
        missing: dict[str, list] = {}
        for t in tiles:
            old = con.execute("SELECT status, n FROM venue_tiles WHERE tile=?", (t,)).fetchone()
            # a refresh drops OSM venues that are gone from the map, unless the new answer looks truncated (under
            # half the previous count)
            if old and old["status"] in ("ok", "stale") and len(by_tile[t]) >= 0.5 * (old["n"] or 0):
                s, w, n, e = tile_bounds(t)
                missing[t] = [v for v in con.execute(
                    "SELECT venue_id, name, website, lat, lon, amenity, addr FROM venues WHERE source='osm' AND lat>=? "
                    "AND lat<? AND lon>=? AND lon<?", (s, n, w, e)).fetchall()
                    if v["venue_id"] not in present and v["venue_id"].split("/")[0] in kinds]
        if kinds == EXTRACT_KINDS and any(missing.values()):
            ask = [v["venue_id"] for vs in missing.values() for v in vs]
            try:        # (review of #85) a remapped venue whose new id is elsewhere in the extract is not gone either
                moved = _extract_has(ask + [alias_of[x] for x in ask if x in alias_of])
            except sqlite3.Error:
                moved = None                        # the extract cannot say: nothing counts as gone this time
            missing = {t: [v for v in vs if moved is not None and v["venue_id"] not in moved
                           and alias_of.get(v["venue_id"]) not in moved] for t, vs in missing.items()}
        # stored names of the venues in this answer (the rename check)
        stored: dict[str, sqlite3.Row] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            stored.update({r["venue_id"]: r for r in con.execute(
                f"SELECT venue_id, name, website FROM venues WHERE source='osm' AND venue_id IN "
                f"({','.join('?' * len(chunk))})", chunk)})
        pins = _sf.pinned(con, ids)
        twins = _layer_twins(con, list(present.values()))
        with con:
            # held venues the map has again: no longer gone (one renamed before it went, old_name, is judged next)
            back = [x for x in ids if x not in aliased]     # (review of #85) an alias in use is kept
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                con.execute(f"DELETE FROM venue_map_gone WHERE why='gone' AND old_name IS NULL AND venue_id IN "
                            f"({','.join('?' * len(chunk))})", chunk)
            for i in range(0, len(back), 500):
                chunk = back[i:i + 500]
                con.execute(f"DELETE FROM venue_map_gone WHERE why='remapped' AND venue_id IN "
                            f"({','.join('?' * len(chunk))})", chunk)
            renamed = {}
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                renamed.update({r["venue_id"]: r for r in con.execute(
                    f"SELECT venue_id, old_name, first_at FROM venue_map_gone WHERE old_name IS NOT NULL AND venue_id IN "
                    f"({','.join('?' * len(chunk))})", chunk)})
            for vid, r in present.items():
                was = stored.get(vid)
                before = renamed[vid]["old_name"] if vid in renamed else (was["name"] if was else None)
                # (2026-12-22) a map still giving the name the finder replaced is no rename. A pin written after the
                # rename was listed does not undo it: the finder may have read the old business's page
                pin = pins.get(vid)
                if pin and "name" in pin and vid in renamed and not (pin["name"][2] or "~") < renamed[vid]["first_at"]:
                    pin = None
                name = _sf.pinned_name(pin, r["name"])
                if before is None or same_business(before, name):
                    if vid in renamed:              # the name before the rename is back
                        con.execute("DELETE FROM venue_map_gone WHERE venue_id=?", (vid,))
                    continue
                refs = _hold_refs(con, vid, was["website"] if was else None)
                if refs:
                    _list_held(con, vid, name, tile_of(r["lat"], r["lon"]), now, data_at, "renamed", refs,
                               old_name=before)
                    if vid not in renamed:
                        _read_soon(con, vid, now)
                elif vid in renamed:            # nothing of the old business is left to hold
                    con.execute("DELETE FROM venue_map_gone WHERE venue_id=?", (vid,))
            # every gone venue is judged before any tile is written, so a redraw into another tile of this answer
            # is written under the old id too
            claimed: set = set()
            for t in tiles:
                for v in missing.get(t, ()):
                    refs = _hold_refs(con, v["venue_id"], v["website"])
                    if refs:
                        was_renamed = con.execute("SELECT 1 FROM venue_map_gone WHERE venue_id=? AND old_name IS NOT NULL",
                                                  (v["venue_id"],)).fetchone()
                        to = None if was_renamed else _remapped_to(con, v, present, stored, claimed)
                        _list_held(con, v["venue_id"], v["name"], t, now, data_at, "remapped" if to else "gone", refs,
                                   new_id=to)
                        if to:              # (review of #85) the new id's element becomes this venue: no duplicate
                            claimed.add(to)
                            r = present.pop(to)
                            r["venue_id"] = v["venue_id"]
                            present[v["venue_id"]] = r
                            for q in ("DELETE FROM venues WHERE venue_id=?", "DELETE FROM venue_facts WHERE venue_id=?",
                                      "DELETE FROM venue_map_gone WHERE venue_id=?"):
                                con.execute(q, (to,))       # a stored bare duplicate (_remapped_to), or nothing
                            con.execute("DELETE FROM meta WHERE k=?", (HOURS_META + to,))
                    else:                           # nothing hangs on it: the row and its layer facts go
                        con.execute("DELETE FROM venues WHERE venue_id=?", (v["venue_id"],))
                        con.execute("DELETE FROM venue_facts WHERE venue_id=?", (v["venue_id"],))
                        con.execute("DELETE FROM meta WHERE k=?", (HOURS_META + v["venue_id"],))
            refused = _sf._refused(con, twins.values())
            for r in [r for rs in (*by_tile.values(), extra) for r in rs if r["venue_id"] in twins]:
                site = r["website"] or ""       # a social page would keep the own site out, a refused one was taken back
                site = site if not site or "//" in site else "http://" + site
                lend = L._own_site(site) and (twins[r["venue_id"]], L.refused_key(site)) not in refused
                for c in [c for c in ("opening_hours", "website") if r[c] and (c != "website" or lend)]:
                    con.execute(f"UPDATE venues SET {c}=? WHERE venue_id=? AND COALESCE({c}, '')=''",
                                (r[c], twins[r["venue_id"]]))
            extra = [r for r in extra if r["venue_id"] not in twins]
            for t in tiles:
                rows = by_tile[t] = [r for r in by_tile[t] if r["venue_id"] not in twins]
                _keep_known_websites(con, rows)
                _sf.keep_pins(con, rows)        # (2026-12-14) a site / name the finder verified outlives a stale map
                con.executemany(_INSERT, [[r[c] for c in _COLS] for r in rows])
                store.set_h3(con, [r["venue_id"] for r in rows])           # (plan PR 19) the venue's H3 cell
                con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status, error) VALUES (?,?,?,?,?)",
                            (t, data_at or now, len(rows), "ok", None))
                con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (f"places:{t}", json.dumps(places[t])))
            _keep_known_websites(con, extra)
            _sf.keep_pins(con, extra)
            con.executemany(_INSERT, [[r[c] for c in _COLS] for r in extra])   # centre just outside the asked tiles
            store.set_h3(con, [r["venue_id"] for r in extra])
            _upsert_brands(con, names)
            try:        # multi-branch names the map does not tag as a brand (assign_brand_keys), for the names just loaded
                loaded = {r["norm_name"] for rs in list(by_tile.values()) + [extra] for r in rs if not r.get("brand_key")}
                assign_brand_keys(con, names=loaded)
            except Exception:  # noqa: BLE001 - a refinement; the tile is stored either way
                pass
    finally:
        con.close()
    return sum(len(v) for v in by_tile.values())


def _mark_failed(tiles: list[str], error: str) -> None:
    now = store.now_iso()
    con = _own_con()
    try:
        with con:
            for t in tiles:
                old = con.execute("SELECT status FROM venue_tiles WHERE tile=?", (t,)).fetchone()
                if old and old["status"] in ("ok", "stale"):   # keep serving the old venues; try again later
                    con.execute("UPDATE venue_tiles SET status='stale', fetched_at=?, error=? WHERE tile=?",
                                (now, error[:300], t))
                else:
                    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status, error) "
                                "VALUES (?,?,?,?,?)", (t, now, 0, "failed", error[:300]))
    finally:
        con.close()


# ----------------------------------------------------------------------------------------------------- Overpass
def overpass_query(tiles: list[str], server_timeout: int = 25) -> str:
    parts = []
    for t in tiles:
        s, w, n, e = tile_bounds(t)
        box = f"({s},{w},{n},{e})"
        parts.append(f'nwr["amenity"~"^({"|".join(AMENITIES)})$"]["name"]{box};')
        parts.append(f'nwr["craft"~"^({"|".join(CRAFTS)})$"]["name"]{box};')
        parts.append(f'node["place"~"^({"|".join(PLACE_KINDS)})$"]["name"]{box};')
    return f"[out:json][timeout:{server_timeout}];({''.join(parts)});out center tags qt;"


_REFUSED_ERR = r"HTTP (?:401|403|406|429|451)\b|refused\b"     # a mirror's answer that is not retried in a fetch


def _overpass_request(mirror: str, query: str, timeout: float) -> list[dict]:
    """One POST to one mirror -> OSM elements. Raises on any failure, including a 200 that carries an Overpass
    'remark' (server-side timeout or out-of-memory: the elements are then partial). Through atlas/thirdparty.py
    (pace across processes, robots.txt, a refusal stops the mirror for the run and rests it on the ladder, the
    request log). Tests monkeypatch this."""
    try:
        r = _tp.request(mirror, "overpass-tiles", method="POST", data=urllib.parse.urlencode({"data": query}).encode(),
                        headers={"Accept-Encoding": "gzip", "Accept": "application/json"}, timeout=timeout,
                        max_wait_s=max(0.0, timeout - 2.0))
        body = r.body
        if (_tp._header(r.headers, "content-encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
    except (_tp.Refused, _tp.RobotsDisallow, _tp.Capped, _tp.SlowDown, _tp.NotAllowed) as e:
        raise RuntimeError(f"refused: {e}"[:100]) from None       # not asked again this fetch (_REFUSED_ERR)
    except _tp.HTTPStatus as e:
        raise RuntimeError(f"HTTP {e.status}") from None
    except Exception as e:
        raise RuntimeError("timeout" if "timed out" in str(e).lower() else f"{type(e).__name__}: {e}"[:80]) from None
    try:
        doc = json.loads(body)
    except Exception:
        raise RuntimeError("not JSON: " + body[:60].decode("utf-8", "replace")) from None
    if doc.get("remark"):
        raise RuntimeError("remark: " + str(doc["remark"])[:80])
    return doc.get("elements") or []


def _host(url: str) -> str:
    return urllib.parse.urlparse(url).hostname or url


def _mirror_order() -> list[str]:
    now = _now()
    with _lock:
        def key(m):
            h = _health.get(m) or {}
            return (h.get("fail_until", 0) > now, h.get("fails", 0), h.get("ewma", 10.0), MIRRORS.index(m))
        return sorted(MIRRORS, key=key)


def _resting(mirror: str, now: float) -> bool:
    with _lock:
        h = _health.get(mirror) or {}
        return h.get("fails", 0) >= 2 and h.get("fail_until", 0) > now


def _record(mirror: str, ok: bool, took: float, soft: bool = False) -> None:
    """soft: a quick gateway error that will be retried within this fetch; counted, but no cooldown."""
    with _lock:
        h = _health.setdefault(mirror, {"fail_until": 0, "fails": 0, "ewma": 10.0})
        if ok:
            h["fails"], h["fail_until"] = 0, 0
            h["ewma"] = 0.5 * h["ewma"] + 0.5 * took
        elif not soft:
            h["fails"] += 1
            h["fail_until"] = _now() + min(1800, COOLDOWN_S * 2 ** (h["fails"] - 1))
        STATS[f"{_host(mirror)} {'ok' if ok else 'fail'}"] += 1


def _fetch_elements(tiles: list[str], hard_s: float = FETCH_HARD_S) -> list[dict]:
    """Raced fetch across mirrors: ask them all (healthiest first, HEDGE_S apart, 0 = at once); the first good answer
    wins and the stragglers are ignored. A mirror that fails quickly (a 502/504 from a gateway shedding load, under
    FAST_FAIL_S) is asked again after a short growing pause, up to MAX_FAST_RETRIES times; a slow failure (a
    timeout) uses up one of its MAX_ATTEMPTS and waits RETRY_GAP_S. Raises RuntimeError with the per-mirror errors
    when none succeeds within hard_s."""
    query = overpass_query(tiles)
    results: queue.Queue = queue.Queue()
    deadline = _now() + hard_s
    attempts: Counter = Counter()
    fast: Counter = Counter()
    next_ok: dict[str, float] = {}
    flying: set[str] = set()
    errors: list[str] = []
    last_launch = 0.0

    def attempt(m: str, sem: threading.Semaphore) -> None:
        t0 = _now()
        try:
            els = _overpass_request(m, query, max(2.0, min(MIRROR_TIMEOUT_S, deadline - t0)))
            _record(m, True, _now() - t0)
            results.put((m, els, None, _now() - t0))
        except Exception as e:  # noqa: BLE001 - every failure is a mirror failure
            took = _now() - t0
            _record(m, False, took, soft=took < FAST_FAIL_S and fast[m] < MAX_FAST_RETRIES and
                    not re.match(_REFUSED_ERR, str(e)))
            results.put((m, None, str(e)[:100] or type(e).__name__, took))
        finally:
            sem.release()

    while _now() < deadline:
        now = _now()
        if not flying or now - last_launch >= HEDGE_S:
            for m in _mirror_order():
                if m in flying or attempts[m] >= MAX_ATTEMPTS or next_ok.get(m, 0) > now:
                    continue
                if flying and _resting(m, now):
                    continue
                sem = _slots.setdefault(m, threading.Semaphore(MAX_PER_MIRROR))
                if not sem.acquire(blocking=False):
                    continue
                attempts[m] += 1
                flying.add(m)
                last_launch = now
                threading.Thread(target=attempt, args=(m, sem), daemon=True, name=f"overpass-{_host(m)}").start()
                break
        if not flying and all(attempts[m] >= MAX_ATTEMPTS for m in MIRRORS):
            break
        try:
            m, els, err, took = results.get(timeout=0.2)
        except queue.Empty:
            continue
        flying.discard(m)
        if err is None:
            return els
        errors.append(f"{_host(m)}: {err}")
        if re.match(_REFUSED_ERR, err or ""):
            # (review of #57) the mirror refused or rate-limited us: not a gateway shedding load, so no quick retry;
            # its wiki entry asks for a 30 s pause after a 429 / 406 (module doc), and this fetch moves on to the others
            attempts[m] = MAX_ATTEMPTS
            next_ok[m] = _now() + REFUSED_PAUSE_S
        elif took < FAST_FAIL_S and fast[m] < MAX_FAST_RETRIES:
            fast[m] += 1
            attempts[m] -= 1                 # not a spent try: the gateway turned us away at the door
            next_ok[m] = _now() + min(10.0, FAST_RETRY_GAP_S * fast[m])
        else:
            next_ok[m] = _now() + RETRY_GAP_S * attempts[m]
    raise RuntimeError("; ".join(errors[-6:]) or "no mirror answered in time")


# ------------------------------------------------------------------------------------- local extract (no network)
# (2026-11-18, docs/DECISIONS.md "Local OSM extract") A tile never loaded is read from a local SQLite extract of the
# same OSM objects the Overpass query asks for (cut from the osm-pds planet with data/seed/us.poly, built by
# osm_build.py), in milliseconds instead of 25-78 s. Only for tiles wholly inside the extract's boundary.
# ATLAS_OSM_EXTRACT=<path> picks the file, 0 turns it off.
# (2026-11-27, docs/DECISIONS.md "Monthly OSM extract") the refreshes now read the extract too: it is rebuilt monthly
# (ops/atlas-osm-extract.sh) and a tile due its 60-day refresh reloads from it, no network. Overpass is asked only
# with ATLAS_OVERPASS=1 (the owner's switch; robots.txt is still honoured per thirdparty.ROBOTS), and then only for
# tiles the extract does not cover. Off, such a tile stays unloaded ('failed') and an ask there says the map is not
# loaded (search coverage.map).
EXTRACT = os.environ.get("ATLAS_OSM_EXTRACT") or str(ROOT / "data" / "cache" / "osm_extract.sqlite")
OVERPASS = os.environ.get("ATLAS_OVERPASS", "0") == "1"
def _extract_meta(path: str) -> dict | None:
    """{"rings": [[(lon, lat), ...]], "osm_date": ...} of an extract file, or None (no file, or not one). Read again
    when the file changes, so a server picks up a file built (or rebuilt) after it started."""
    try:
        if path in ("", "0"):
            return None
        # (review of #83) keyed by the file the link points at, read from that file: a switch (or a rollback)
        # between the stat and the read can never cache one file's meta under the other's key
        real = os.path.realpath(path)
        return _extract_meta_at(real, os.stat(real).st_mtime)
    except OSError:
        return None


@lru_cache(maxsize=4)
def _extract_meta_at(path: str, mtime: float) -> dict | None:
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        finally:
            con.close()
        return {**meta, "rings": json.loads(meta["rings"])}
    except Exception:  # noqa: BLE001 - a broken file is no extract
        return None


def _in_rings(lat: float, lon: float, rings) -> bool:
    """Point in polygon (even-odd over all rings, so a hole ring cuts out)."""
    inside = False
    for ring in rings:
        j = len(ring) - 1
        for i in range(len(ring)):
            (xi, yi), (xj, yj) = ring[i], ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
    return inside


def extract_covers(tile: str, path: str | None = None) -> bool:
    meta = _extract_meta(path or EXTRACT)
    if not meta:
        return False
    s, w, n, e = tile_bounds(tile)
    return all(_in_rings(la, lo, meta["rings"]) for la, lo in ((s, w), (s, e), (n, w), (n, e)))


def _extract_date(path: str | None = None) -> str | None:
    """When the extract's OSM data was cut (the PBF's replication timestamp, else the build time), as an ISO string;
    None when there is no extract, or its data is TILE_TTL_S or older: a tile is never served from map data older
    than a loaded tile may get before its refresh (review of #28; rebuild monthly, ops/README.md)."""
    meta = _extract_meta(path or EXTRACT)
    try:
        d = datetime.fromisoformat(str(meta.get("osm_date") or meta.get("built_at")).replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return d.isoformat(timespec="seconds") if _now() - d.timestamp() < TILE_TTL_S else None


def extract_status(path: str | None = None) -> str | None:
    """None when the local extract is usable; else why not ("off", "missing: <path>", "stale: <path>"). Review of
    PR #37: from a fresh checkout the default file is absent (data/cache/ is not in git), every unmapped tile went to
    Overpass and a first ask waited the full 20 s map timeout for nothing."""
    path = path or EXTRACT
    if path in ("", "0"):
        return "off"
    if _extract_meta(path) is None:
        return f"missing: {path}"
    return None if _extract_date(path) else f"stale: {path}"


def extract_covers_point(lat: float, lon: float) -> bool:
    """The usable local extract holds the tile of this point (its map loads in milliseconds, never from Overpass)."""
    return extract_status() is None and extract_covers(tile_of(lat, lon))


def _extract_elements(tiles: list[str], path: str | None = None) -> list[dict] | None:
    """The tiles' OSM elements from the local extract, shaped like an Overpass `out center tags` answer, or None when
    there is no extract, its data is too old (_extract_date) or one of the tiles is not wholly inside it."""
    path = path or EXTRACT
    if not tiles or not _extract_date(path) or not all(extract_covers(t, path) for t in tiles):
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute(f"SELECT type, id, lat, lon, tags FROM el WHERE tile IN ({','.join('?' * len(tiles))})",
                           tiles).fetchall()
    finally:
        con.close()
    STATS["extract ok"] += 1
    return [{"type": ty, "id": i, **({"lat": la, "lon": lo} if ty == "node" else {"center": {"lat": la, "lon": lo}}),
             "tags": json.loads(tg)} for ty, i, la, lo, tg in rows]


# _read_poly, build_extract and write_extract live in osm_build.py (imported above), which runs with pyosmium in the
# side environment: `python -m dealfinder.atlas.osm_build` (ops/README.md "Local OSM extract").


def _fetcher(tiles: list[str], events: list[threading.Event], out: dict) -> None:
    try:
        try:
            # (2026-11-27, docs/DECISIONS.md "Monthly OSM extract") a first load AND a 60-day refresh read the local
            # extract (rebuilt monthly, ops/atlas-osm-extract.sh), store-only: a tile from it is dated by its data, so
            # it falls due when that data turns 60 days old and then reloads from the newer file, dropping venues
            # closed since (a venue with deal rows is held and reported, _store_tiles). Overpass only with
            # ATLAS_OVERPASS=1, for tiles the extract does not cover
            data_at = _extract_date()
            inside = [t for t in tiles if data_at and extract_covers(t)]
            outside = [t for t in tiles if t not in inside]
            n, stored, errs = 0, False, []
            if inside:
                try:
                    els = _extract_elements(inside)
                except Exception as e:  # noqa: BLE001 - a broken extract: those tiles are failed (or stale)
                    els, errs = None, [f"local OSM extract unreadable: {e}"[:200]]
                if els is not None:
                    n, stored = n + _store_tiles(inside, els, data_at, kinds=EXTRACT_KINDS), True
                else:
                    outside += inside
            if outside and OVERPASS:
                try:
                    n, stored = n + _store_tiles(outside, _fetch_elements(outside)), True
                except Exception as e:  # noqa: BLE001 - only these tiles failed; the extract's are stored
                    errs.append(str(e)[:300] or type(e).__name__)
                    _mark_failed(outside, errs[-1])
            elif outside:
                why = extract_status() or "tile not wholly inside the extract's boundary"
                errs.append(f"no map source: local OSM extract {why}; Overpass off (ATLAS_OVERPASS)")
                _mark_failed(outside, "; ".join(errs))
            if errs:
                out["error"] = "; ".join(errs)[:300]
            if stored:
                out["n"] = n
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)[:300] or type(e).__name__
            try:
                _mark_failed(tiles, out["error"])
            except Exception:
                pass
    finally:
        with _lock:
            for t in tiles:
                _inflight.pop(t, None)
        for ev in events:
            ev.set()
    if "n" in out:          # callers released: now the venue layers for these tiles (docs/ATLAS.md "Venue layers")
        from . import layers
        layers.ensure_tiles(tiles)


def _due(row, now: float) -> bool:
    if row is None:
        return True
    age = now - _ts(row["fetched_at"])
    return age > {"ok": TILE_TTL_S, "stale": STALE_BACKOFF_S}.get(row["status"], FAIL_BACKOFF_S)


def reload_due(row, data_at: str | None, now: float | None = None) -> bool:
    """A loaded tile ('ok' or 'stale') due its refresh that the usable extract (dated data_at) can refresh: 'ok' past
    TILE_TTL_S with older data than the extract's, 'stale' past STALE_BACKOFF_S ('stale' rows carry the failed
    refresh's time, not their data's). (2026-11-27) The refresh is a reload from the extract, store-only."""
    if not data_at or row is None or row["status"] not in ("ok", "stale") or not _due(row, _now() if now is None else now):
        return False
    return row["status"] == "stale" or _ts(data_at) > _ts(row["fetched_at"])


def reload_from_extract(tiles: list[str], due_only: bool = True, busy_s: float = 15) -> dict:
    """Reload these tiles from the local extract, store-only (no network, no venue layers): every tile wholly inside a
    usable extract, or with due_only only those reload_due says (and those never loaded). Venues with deal rows that
    the new data lacks are held and reported (venue_map_gone), never deleted. Returns {"tiles", "loaded",
    "skipped_not_due", "outside"} (+ "error")."""
    out = {"tiles": 0, "loaded": 0, "skipped_not_due": 0, "outside": 0}
    data_at = _extract_date()
    if not data_at:
        out["error"] = f"local OSM extract {extract_status()}"
        return out
    con = store.connect()
    rows = {}
    for i in range(0, len(tiles), 500):
        chunk = tiles[i:i + 500]
        rows.update({r["tile"]: r for r in con.execute(
            f"SELECT * FROM venue_tiles WHERE tile IN ({','.join('?' * len(chunk))})", chunk)})
    now, todo = _now(), []
    for t in tiles:
        if not extract_covers(t):
            out["outside"] += 1
        elif due_only and rows.get(t) is not None and rows[t]["status"] != "failed" and \
                not reload_due(rows[t], data_at, now):
            out["skipped_not_due"] += 1
        else:
            todo.append(t)
    for i in range(0, len(todo), MAX_TILES_PER_QUERY):
        group = todo[i:i + MAX_TILES_PER_QUERY]
        els = _extract_elements(group)
        if els is None:
            out["outside"] += len(group)
            continue
        out["loaded"] += _store_tiles(group, els, data_at, busy_s=busy_s, kinds=EXTRACT_KINDS)
        out["tiles"] += len(group)
    return out


def map_gone(con=None) -> list[dict]:
    """The held venues (venue_map_gone): gone from the map data (why 'gone') or on it under another business's name
    ('renamed'), kept because something hangs on them (refs); their deal rows are held from serving (atlas/doubt.py)
    until the hold clears. ('remapped': the same business under new_id nearby; listed, not held.)"""
    con = con or store.connect()
    store.ensure_map_gone(con)
    return [dict(r) for r in con.execute("SELECT * FROM venue_map_gone ORDER BY deals_active DESC, name").fetchall()]


def ensure_venues(lat: float, lon: float, radius_m: float, timeout_s: float = 20) -> dict:
    """Make sure the OSM venues for every tile touching the circle are in the store. Returns
    {"loaded": venues in the tiles whose fetch finished during this call (0 when all were cached), "failed": [tile, ...] not loaded (includes
    "pending"), "pending": [tile, ...] still being fetched in the background when timeout_s ran out,
    "tiles": n, "cached": n already loaded, "errors": {tile: text}}. Never raises for network trouble."""
    t0 = _now()
    con = store.connect()
    tiles = tiles_within(lat, lon, radius_m)[:MAX_TILES_PER_CALL]
    qs = ",".join("?" * len(tiles))
    rows = {r["tile"]: r for r in con.execute(f"SELECT * FROM venue_tiles WHERE tile IN ({qs})", tiles)}
    due = [t for t in tiles if _due(rows.get(t), t0)]
    res = {"loaded": 0, "failed": [], "pending": [], "tiles": len(tiles), "cached": len(tiles) - len(due),
           "errors": {}}
    for t in tiles:                       # failed a moment ago: not retried yet, still not loaded
        r = rows.get(t)
        if t not in due and r["status"] == "failed":
            res["failed"].append(t)
            res["errors"][t] = r["error"] or "failed"
            res["cached"] -= 1
    if not due:
        return res

    # open ocean: loaded-empty, no network. Only for tiles never loaded (a loaded tile is by definition not ocean).
    # (so is everything south of 60 S: the Antarctic Treaty area has research stations, not restaurants; a request
    # there used to wait 90 s on the map servers before it could say "nothing here")
    ocean = [t for t in due if rows.get(t) is None and (tile_bounds(t)[2] <= -60.0 or _open_ocean(t))]
    if ocean:
        now = store.now_iso()
        with con:
            con.executemany("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status, error) VALUES (?,?,0,'ok',?)",
                            [(t, now, "open ocean or Antarctica (offline check); not fetched") for t in ocean])
        due = [t for t in due if t not in ocean]

    waits: dict[str, threading.Event] = {}
    with _lock:
        mine = [t for t in due if t not in _inflight]
        for t in due:
            if t in _inflight:
                waits[t] = _inflight[t]
        groups = [mine[i:i + MAX_TILES_PER_QUERY] for i in range(0, len(mine), MAX_TILES_PER_QUERY)]
        started = []
        for g in groups:
            evs = [threading.Event() for _ in g]
            for t, ev in zip(g, evs):
                _inflight[t] = waits[t] = ev
            started.append(threading.Thread(target=_fetcher, args=(g, evs, {}), daemon=True, name="atlas-tiles"))
    for th in started:
        th.start()

    deadline = t0 + max(0.0, timeout_s)
    for t in due:
        if not waits[t].wait(max(0.0, deadline - _now())):
            res["pending"].append(t)
    done = [t for t in due if t not in res["pending"]]
    if done:
        for r in con.execute(f"SELECT tile, status, error, n FROM venue_tiles WHERE tile IN "
                             f"({','.join('?' * len(done))})", done):
            if r["status"] == "ok":
                res["loaded"] += r["n"] or 0
            elif r["status"] == "failed":
                res["failed"].append(r["tile"])
                res["errors"][r["tile"]] = r["error"] or "failed"
            elif r["status"] == "stale":
                res.setdefault("stale", []).append(r["tile"])
    for t in res["pending"]:
        res["failed"].append(t)
        res["errors"][t] = f"still fetching after {timeout_s:g} s; the result is stored when it arrives"
    res["wall_s"] = round(_now() - t0, 2)
    return res


# ------------------------------------------------------------------------------ ask-time map (local extract only)
# (review of #64, 2026-11-24) The removed ask path (jobs.request) loaded a new point's map from the local extract, so
# a consumer anywhere in the US got the chain offers at the branches around them. Without it a never-mapped point had
# no venues and no chain offers at all. ensure_local puts back only that load: no network, no queue, no thread.
ASK_MAP = _switch("ATLAS_ASK_MAP")     # 0: an ask never loads map tiles (the store only)
ASK_MAP_BUDGET_S = float(os.environ.get("ATLAS_ASK_MAP_BUDGET_S") or 1.5)   # no tile group starts after this
ASK_MAP_BUSY_S = 2.0           # an ask waits at most this long for a write lock another process holds


def ensure_local(lat: float, lon: float, radius_m: float, budget_s: float | None = None) -> dict:
    """The map for an ask, from the local extract only. The tiles the circle touches that were never loaded (no
    venue_tiles row, or a 'failed' one, so holding no venue), or are due their 60-day refresh while the extract holds
    newer data (2026-11-27), and lie wholly inside a usable extract are read from it and stored (_store_tiles with the
    extract's date, exactly what ensure_venues does). Never a network call: no Overpass (a tile outside the extract is
    left as it is), no venue
    layers (layers.ensure_tiles may download; `jobs onboard` lays them), no thread. Tiles another thread is loading
    are skipped, no tile group starts once budget_s has passed, and a write lock is waited for ASK_MAP_BUSY_S at most.
    Never raises. Returns {"loaded": venues stored, "tiles": tiles stored, "skipped": n, "wall_s"} (+ "error")."""
    t0 = _now()
    budget_s = ASK_MAP_BUDGET_S if budget_s is None else budget_s
    out: dict = {"loaded": 0, "tiles": 0, "skipped": 0, "wall_s": 0.0}
    try:
        data_at = _extract_date() if ASK_MAP else None
        if not data_at:
            return out
        tiles = tiles_within(lat, lon, radius_m)[:MAX_TILES_PER_CALL]
        con = store.connect()
        have = {r["tile"]: r for r in con.execute(
            f"SELECT * FROM venue_tiles WHERE tile IN ({','.join('?' * len(tiles))})", tiles)}
        # never loaded or failed, and (2026-11-27) a loaded tile due its 60-day refresh (or 'stale' past its backoff)
        # when the extract's data is newer than the tile's: reloaded from the extract, store-only
        now = _now()
        want = [t for t in tiles if have.get(t) is None or have[t]["status"] == "failed" or
                reload_due(have[t], data_at, now)]
        if not want:
            return out
        want = [t for t in want if extract_covers(t)]
        with _lock:
            mine = [t for t in want if t not in _inflight]
            evs = {t: threading.Event() for t in mine}
            _inflight.update(evs)
        out["skipped"] = len(want) - len(mine)
        try:
            for i in range(0, len(mine), MAX_TILES_PER_QUERY):
                if _now() - t0 > budget_s:
                    out["skipped"] += len(mine) - i
                    break
                group = mine[i:i + MAX_TILES_PER_QUERY]
                els = _extract_elements(group)
                if els is None:
                    out["skipped"] += len(group)
                    continue
                out["loaded"] += _store_tiles(group, els, data_at, busy_s=ASK_MAP_BUSY_S, kinds=EXTRACT_KINDS)
                out["tiles"] += len(group)
        finally:
            with _lock:
                for t, ev in evs.items():
                    _inflight.pop(t, None)
                    ev.set()
    except Exception as ex:  # noqa: BLE001 - the ask still answers from what is stored
        out["error"] = f"{type(ex).__name__}: {ex}"[:200]
    out["wall_s"] = round(_now() - t0, 3)
    return out


# -------------------------------------------------------------------------------------------------------- nearby
def nearby(lat: float, lon: float, radius_m: float) -> list[dict]:
    """Venues within radius_m, nearest first, each a venues row dict plus distance_m. DB only; never fetches."""
    con = store.connect()
    dlat = radius_m / 111_000
    dlon = radius_m / (111_000 * max(0.01, math.cos(math.radians(lat))))
    out = []
    for r in con.execute("SELECT * FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                         (lat - dlat, lat + dlat, lon - dlon, lon + dlon)):
        d = store.haversine_m(lat, lon, r["lat"], r["lon"])
        if d <= radius_m:
            v = dict(r)
            v["distance_m"] = round(d)
            out.append(v)
    out.sort(key=lambda v: v["distance_m"])
    return out


# ------------------------------------------------------------------------------------------------------ time zone
@lru_cache(maxsize=4096)
def _tz_raw(lat: float, lon: float) -> str:
    # tzfpy (https://github.com/ringsaturn/tzfpy, MIT; data from timezone-boundary-builder, ODbL): chosen over
    # timezonefinder because it is one 5 MB wheel with no dependencies (timezonefinder pulls numpy and h3), loads in
    # about 0.3 s, answers in microseconds and covers the whole globe including oceans (Etc/GMT zones). Its polygons
    # are simplified, so a point within a few hundred metres of a zone border can get the neighbour's zone; fine for
    # "is this deal on now". Imported lazily so importing this module stays cheap.
    import tzfpy
    return tzfpy.get_tz(lon, lat) or ""


def tz_of(lat: float, lon: float) -> str:
    """IANA time zone name for a point, offline, anywhere on Earth ("America/Phoenix"). At sea, an "Etc/GMT+N" zone.
    If the lookup library is missing, the nautical zone from the longitude (never raises)."""
    lon = _wrap_lon(lon)
    try:
        z = _tz_raw(round(lat, 4), round(lon, 4))
        if z:
            return z
    except Exception:
        pass
    h = int(round(lon / 15.0))
    return "Etc/GMT" if h == 0 else f"Etc/GMT{'-' if h > 0 else '+'}{abs(h)}"   # POSIX sign: GMT+8 is UTC-8


# ------------------------------------------------------------------------------------------------------ Nominatim
_Busy = _tp.Busy          # the throttle queue is longer than the caller waits: nothing was sent
# (review of #80) the only caller left is _search_places (a place a person typed in an ask); any other path ("reverse")
# goes to thirdparty under its own name, which thirdparty.POLICY refuses without sending anything
_NOMINATIM_PURPOSE = {"search": "geocode-typed"}


def _nominatim(path: str, params: dict, max_wait_s: float = 1.0):
    """One GET to the public Nominatim through atlas/thirdparty.py (at most 1 request a second across our processes,
    its usage policy (typed places only), robots.txt per thirdparty.ROBOTS, the refusal ladder, the per-run cap, the
    request log; 4 s timeout). Raises _Busy when the host's next turn is more than max_wait_s away,
    thirdparty.Unavailable otherwise (not allowed, robots.txt, refused, resting, capped, network). Tests monkeypatch."""
    url = f"{NOMINATIM}/{path}?{urllib.parse.urlencode({**params, 'format': 'jsonv2', 'addressdetails': 1})}"
    r = _tp.request(url, _NOMINATIM_PURPOSE.get(path, path), headers={"Accept-Language": "en"},
                    timeout=NOMINATIM_TIMEOUT_S, max_wait_s=max_wait_s)
    try:
        return json.loads(r.body)
    except ValueError:
        raise _tp.Unavailable("nominatim: not JSON") from None


def _meta_get(k: str):
    r = store.connect().execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def _meta_set(k: str, v: str) -> None:
    con = store.connect()
    with con:
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (k, v))


_STATE_CODE_COUNTRIES = {"us", "ca", "au"}
_COUNTRY_SHORT = {"gb": "UK", "us": "USA"}
# "Capitol Hill, MP" reads as nothing: a US territory is named in full (ISO 3166-2:US codes)
_US_TERRITORIES = {"MP": "Northern Mariana Islands", "GU": "Guam", "PR": "Puerto Rico", "VI": "U.S. Virgin Islands",
                   "AS": "American Samoa", "UM": "U.S. Minor Outlying Islands"}


_ADMIN_NAME = re.compile(r"\b(?:Community Board|Council District|District \d|Ward \d|Precinct|Census)\b", re.I)
# Nominatim files these under `suburb`; nobody means them when they say where they are
_BOROUGHS = {"manhattan", "brooklyn", "queens", "the bronx", "bronx", "staten island"}
_LONDON_BOROUGHS = set("BDG BNE BEX BEN BRY CMD CRY EAL ENF GRE HCK HMF HRY HRW HAV HIL HNS ISL KEC KTT LBH LEW LND MRT "
                       "NWM RDB RIC SWK STN TWH WFT WND WSM".split())      # ISO 3166-2:GB codes, read 2026-11-09
_HOOD_KEYS = ("neighbourhood", "suburb", "quarter", "city_district", "borough")
# Nominatim files heritage and planning polygons under `neighbourhood` too ("Asian Pacific Thematic Historic
# District" for the Gaslamp Quarter, 2026-11-09). Nobody says they are in one: such a name never labels a place.
_DISTRICT_NAME = re.compile(r"\bhistoric(?:al)? district\b|\bthematic\b|\bconservation (?:area|district)\b|\bheritage "
                            r"(?:area|district)\b|\boverlay\b|\bsubdivision\b|\baddition\b|\btract\b|\bredevelopment\b|"
                            r"\bplanning (?:area|district)\b|\bspecial district\b|\bbusiness improvement\b", re.I)


def _hood_from_address(a: dict) -> tuple[str | None, str | None]:
    """(name, address key) of the neighbourhood a Nominatim address names. `neighbourhood` first; then `suburb`
    unless it is a borough ("Brooklyn"), in which case the `quarter` under it ("Williamsburg"); a quarter under a
    real suburb is a micro-name ("Altadena" inside North Park) and is not used; administrative names ("Manhattan
    Community Board 3") never are. Falls back to the borough or district when nothing finer is named."""
    def ok(k):
        return bool(a.get(k)) and not _ADMIN_NAME.search(a[k]) and not _DISTRICT_NAME.search(a[k])
    if ok("neighbourhood") and a["neighbourhood"].lower() not in _BOROUGHS:
        return a["neighbourhood"], "neighbourhood"
    if ok("suburb") and a["suburb"].lower() not in _BOROUGHS:
        return a["suburb"], "suburb"
    if ok("quarter"):
        return a["quarter"], "quarter"
    for k in ("suburb", "city_district", "borough"):
        if ok(k):
            return a[k], k
    return None, None


def _label_from_address(a: dict, hood: str | None = None, country: bool = False) -> str | None:
    """"North Park, San Diego, CA" from a Nominatim address: neighbourhood (the given one, else _hood_from_address),
    city, then the state code (US, Canada, Australia) or the country. A US territory is named in full. country=True
    (typed-place candidates) also names the country after a Canadian or Australian state code: "WA" alone is
    Washington to most readers, "WA, Australia" is not."""
    hood = hood or _hood_from_address(a)[0]
    city = next((a[k] for k in ("city", "town", "village", "municipality", "hamlet", "county") if a.get(k)), None)
    if city:
        city = re.sub(r"^(City|Town|Village|Borough) of ", "", city)
    cc = (a.get("country_code") or "").lower()
    if cc == "gb" and str(a.get("ISO3166-2-lvl8") or "")[3:] in _LONDON_BOROUGHS:
        city = "London"                       # Nominatim's `city` there is the borough ("City of Westminster")
    boro = a.get("suburb") or ""
    if boro.lower() in _BOROUGHS and boro != "Manhattan" and hood and hood != boro:
        city = boro                           # "Williamsburg, Brooklyn, NY", as people say it
    iso = a.get("ISO3166-2-lvl4") or ""
    tail = None
    if cc in _STATE_CODE_COUNTRIES and "-" in iso:
        region = iso.split("-", 1)[1]
        if cc == "us":
            region = _US_TERRITORIES.get(region, region)
        elif country:
            tail = a.get("country")
    else:
        region = _US_TERRITORIES.get(cc.upper()) or _COUNTRY_SHORT.get(cc) or a.get("country")
    if hood and city and hood.lower().endswith(city.lower()):   # "Downtown San Diego" already names the city
        city = None
    parts = []
    for p in (hood, city, region, tail):
        if p and p not in parts:
            parts.append(p)
    return ", ".join(parts) if (hood or city) else None


def _nearby_city(lat: float, lon: float) -> str | None:
    """The city most venues around the point are tagged with."""
    try:
        cities = Counter(v["addr"].rsplit(", ", 1)[1] for v in nearby(lat, lon, 1500)[:80]
                         if v.get("addr") and ", " in v["addr"])
        return cities.most_common(1)[0][0] if cities else None
    except Exception:
        return None


def _fallback_label(lat: float, lon: float) -> str:
    """No reverse geocode: the nearest named neighbourhood on the map plus the city most venues around the point are
    tagged with ("North Park, San Diego"), else "near <city>", else the coordinates."""
    city = _nearby_city(lat, lon)
    try:
        near = [p for p in places_near(lat, lon, 1500) if p["kind"] != "quarter" and not _DISTRICT_NAME.search(p["name"])]
    except Exception:
        near = []
    if near:
        return f"{near[0]['name']}, {city}" if city and city != near[0]["name"] else near[0]["name"]
    return f"near {city}" if city else f"near {lat:.3f},{lon:.3f}"


@lru_cache(maxsize=1)
def _gazetteer() -> list[tuple[str, float, float]]:
    """Named place nodes for the metros in data/seed/live_gazetteer.json (OpenStreetMap, ODbL): [(name, lat, lon)]."""
    try:
        g = json.loads((ROOT / "data" / "seed" / "live_gazetteer.json").read_text())
        return [(str(p[0]), float(p[1]), float(p[2])) for rows in (g.get("metros") or {}).values() for p in rows
                if isinstance(p, list) and len(p) >= 3]
    except Exception:
        return []


def count_near(lat: float, lon: float, m: float) -> int:
    """How many venues the store holds in the square reaching m from a point. Never fetches."""
    d, e = m / 111_000, m / (111_000 * max(0.01, math.cos(math.radians(lat))))
    return store.connect().execute("SELECT COUNT(*) FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                                   (lat - d, lat + d, lon - e, lon + e)).fetchone()[0]


def places_near(lat: float, lon: float, reach_m: float = 2500) -> list[dict]:
    """Named neighbourhood-level places within reach_m, nearest first: [{"name", "lat", "lon", "kind", "distance_m"}].
    Sources, both OpenStreetMap place nodes and both offline: the place=suburb|neighbourhood|quarter nodes stored
    with each loaded tile (meta 'places:<tile>'; tiles loaded before 2026-11-09 have none until their refresh) and
    the committed metro gazetteer (kind 'gazetteer'). Never fetches."""
    out: dict[str, dict] = {}
    dlat = reach_m / 111_000
    dlon = reach_m / (111_000 * max(0.01, math.cos(math.radians(lat))))

    def add(name, la, lo, kind):
        if abs(la - lat) > dlat or abs(lo - lon) > dlon:
            return
        d = store.haversine_m(lat, lon, la, lo)
        k = name.lower()
        if d <= reach_m and (k not in out or d < out[k]["distance_m"]):
            out[k] = {"name": name, "lat": la, "lon": lo, "kind": kind, "distance_m": round(d)}

    try:
        tiles = tiles_within(lat, lon, reach_m)[:25]
        con = store.connect()
        for r in con.execute(f"SELECT v FROM meta WHERE k IN ({','.join('?' * len(tiles))})",
                             [f"places:{t}" for t in tiles]):
            for p in json.loads(r["v"] or "[]"):
                add(str(p[0]), float(p[1]), float(p[2]), str(p[3]))
    except Exception:
        pass
    for name, la, lo in _gazetteer():
        if name.lower() not in out:
            add(name, la, lo, "gazetteer")
    return sorted(out.values(), key=lambda p: p["distance_m"])


LABEL_GRID_DEG = 0.004           # labels are cached per square this size (about 450 m): a 1.7 km cell spans
                                 # neighbourhoods, and one label per cell named the whole cell after its first asker
_label_locks: dict[str, threading.Lock] = {}   # (unused since the review of #80, when area_label went offline; kept
_label_retry: dict[str, float] = {}            # because tests and tools still clear them)


def _label_key(lat: float, lon: float) -> str:
    return f"lbl:{math.floor(lat / LABEL_GRID_DEG)}_{math.floor(_wrap_lon(lon) / LABEL_GRID_DEG)}"


def _ring_labels(lat: float, lon: float, ring: int) -> list[tuple[int, str]]:
    """Cached labels of the squares around the point's own (not it): [(square distance, label)]. Never fetches."""
    i, j = math.floor(lat / LABEL_GRID_DEG), math.floor(_wrap_lon(lon) / LABEL_GRID_DEG)
    keys = {f"lbl:{i + di}_{j + dj}": max(abs(di), abs(dj)) for di in range(-ring, ring + 1)
            for dj in range(-ring, ring + 1) if di or dj}
    try:
        rows = store.connect().execute(f"SELECT k, v FROM meta WHERE k IN ({','.join('?' * len(keys))})", list(keys))
        return [(keys[r["k"]], r["v"]) for r in rows if r["v"] and not _DISTRICT_NAME.search(r["v"].split(",")[0])]
    except Exception:
        return []


def offline_label(lat: float, lon: float) -> str | None:
    """(2026-11-27) The area label from data on disk when the neighbours agree: at least 3 of the 8 squares around the
    point's own have a cached Nominatim label and all of them are the same label. Measured on a copy of the 11-27 DB,
    leaving each cached square out: 171 of the 183 squares this rule labels get the label Nominatim gave that square
    (14 of 14 among the squares a rolling rebuild writes for). None otherwise. Never fetches, never cached."""
    near = [v for _d, v in _ring_labels(lat, lon, 1)]
    return near[0] if len(near) >= 3 and len(set(near)) == 1 else None


def cached_area_names(lat: float, lon: float, ring: int = 1) -> list[str]:
    """(review of #80) The Nominatim labels on disk for a point: its own square's cached label, then the cached labels
    of the squares within `ring` (1: the 8 around it, about 450 m). Offline, never fetches. The ingest's branch check
    reads these before dropping a row as another branch's, where it asked Nominatim for the area's label until the
    review of #80 removed every reverse lookup (Nominatim's usage policy: no reverse queries in a grid). area_city is
    left out on purpose: where it differs from Nominatim it often names a neighbouring city or a generic word
    ("National City", "Macon-Bibb County", "New York" for a Queens square), and the branch check matches words by
    substring, so it would keep rows that name another branch."""
    try:
        own = _meta_get(_label_key(lat, lon))
    except Exception:  # noqa: BLE001
        own = None
    out = [own] if own and not _DISTRICT_NAME.search(own.split(",")[0]) else []
    out += [v for _d, v in sorted(_ring_labels(lat, lon, ring))]
    return list(dict.fromkeys(out))


def area_city(lat: float, lon: float) -> str | None:
    """(2026-11-27) "City, ST" for a point from the cached labels within 3 squares (about 1.3 km; nearer squares
    weigh more), offline: the state code is the labels' last part, the city the middle part of three-part labels.
    On the 11-27 copy it equals the last two parts of the square's own Nominatim label for 2,282 of the 2,537 cached
    squares it names (90%). When no label around names both: the bundled Census place outline holding the point
    (census_city), else None. Both together: 2,708 of the 3,047 cached squares named (89%)."""
    states: Counter = Counter()
    cities: Counter = Counter()
    for d, v in _ring_labels(lat, lon, 3):
        parts = [p.strip() for p in v.split(",")]
        states[parts[-1]] += 1.0 / d
        if len(parts) == 3:
            cities[parts[1]] += 1.0 / d
    if not states or not cities:
        return census_city(lat, lon)
    return f"{cities.most_common(1)[0][0]}, {states.most_common(1)[0][0]}"


@lru_cache(maxsize=1)
def _city_outlines() -> list:
    """[(bbox, rings, "City, ST")] of the bundled Census place outlines (data/seed/city_bounds.json: 200 cities)."""
    out = []
    try:
        cities = json.loads((ROOT / "data" / "seed" / "city_bounds.json").read_text())["cities"]
        for c in cities.values():
            rings = [r for r in c.get("rings") or [] if r]
            if rings and c.get("name") and c.get("state"):
                xs, ys = [x for r in rings for x, _ in r], [y for r in rings for _, y in r]
                out.append(((min(xs), min(ys), max(xs), max(ys)), rings, f"{c['name']}, {c['state']}"))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return out


def census_city(lat: float, lon: float) -> str | None:
    """"City, ST" when the point lies inside one of the bundled Census place outlines (the 200 benchmark cities),
    offline; None elsewhere."""
    for (w, s, e, n), rings, name in _city_outlines():
        if w <= lon <= e and s <= lat <= n:
            inside = False
            for r in rings:                       # even-odd rule over all rings
                for k in range(len(r)):
                    (x1, y1), (x2, y2) = r[k - 1], r[k]
                    if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
                        inside = not inside
            if inside:
                return name
    return None


def area_label(lat: float, lon: float, budget_s: float = 6.0, network: bool = True) -> str:
    """Human label for where a point is: "North Park, San Diego, CA" (neighbourhood, city, state code; country
    outside the US, Canada and Australia). Offline only (review of #80): Nominatim's usage policy
    (https://operations.osmfoundation.org/policies/nominatim/, read 2026-11-27) lists systematic queries, "including
    reverse queries in a grid", as unacceptable, and these labels were per-square reverse lookups made by every batch
    job, so none is sent any more. In order: the square's cached Nominatim label (meta 'lbl:<i>_<j>', looked up before
    2026-11-27 and kept as the policy asks), the label the neighbouring squares agree on (offline_label), else the
    nearest place node on the map and the venues' city ("North Park, San Diego"), "near <city>" or "near 32.748,
    -117.130" (_fallback_label; never cached). budget_s and network are kept for callers and ignored."""
    key = _label_key(lat, lon)
    hit = _meta_get(key)
    if hit and not _DISTRICT_NAME.search(hit.split(",")[0]):
        return hit
    near = offline_label(lat, lon)
    if near:
        return near
    return _fallback_label(lat, lon)


# ------------------------------------------------------------------------------------------------------- country
_TZ_COUNTRY_FALLBACK = {
    "America/New_York": "US", "America/Chicago": "US", "America/Denver": "US", "America/Los_Angeles": "US",
    "America/Phoenix": "US", "America/Anchorage": "US", "Pacific/Honolulu": "US", "America/Detroit": "US",
    "America/Boise": "US", "America/Juneau": "US", "America/Sitka": "US", "America/Nome": "US", "America/Adak": "US",
    "America/Menominee": "US", "America/Yakutat": "US", "America/Metlakatla": "US",
    "America/Toronto": "CA", "America/Vancouver": "CA", "America/Edmonton": "CA", "America/Winnipeg": "CA",
    "America/Halifax": "CA", "America/Montreal": "CA", "America/Mexico_City": "MX", "America/Tijuana": "MX",
    "Europe/London": "GB", "Europe/Dublin": "IE", "Europe/Paris": "FR", "Europe/Berlin": "DE", "Europe/Madrid": "ES",
    "Europe/Rome": "IT", "Europe/Amsterdam": "NL", "Europe/Brussels": "BE", "Europe/Lisbon": "PT",
    "Europe/Zurich": "CH", "Europe/Vienna": "AT", "Europe/Stockholm": "SE", "Europe/Oslo": "NO",
    "Europe/Copenhagen": "DK", "Europe/Helsinki": "FI", "Europe/Warsaw": "PL", "Europe/Prague": "CZ",
    "Europe/Athens": "GR", "Europe/Istanbul": "TR", "Asia/Tokyo": "JP", "Asia/Seoul": "KR", "Asia/Shanghai": "CN",
    "Asia/Hong_Kong": "HK", "Asia/Singapore": "SG", "Asia/Kolkata": "IN", "Asia/Dubai": "AE", "Asia/Bangkok": "TH",
    "Australia/Sydney": "AU", "Australia/Melbourne": "AU", "Australia/Brisbane": "AU", "Australia/Perth": "AU",
    "Pacific/Auckland": "NZ", "America/Sao_Paulo": "BR", "America/Argentina/Buenos_Aires": "AR",
    "Africa/Johannesburg": "ZA", "America/Puerto_Rico": "PR", "America/Bogota": "CO", "America/Lima": "PE",
}
_US_TZ_PREFIX = ("America/Indiana/", "America/Kentucky/", "America/North_Dakota/")


@lru_cache(maxsize=1)
def _tz_countries() -> dict[str, str]:
    """IANA zone -> ISO 3166-1 alpha-2 country, from the system's zone.tab (tz database, public domain) when it is
    installed, on top of a built-in table of the common zones."""
    out = dict(_TZ_COUNTRY_FALLBACK)
    for p in ("/usr/share/zoneinfo/zone.tab", "/usr/share/zoneinfo/tzdata.zi/../zone.tab", "/usr/lib/zoneinfo/zone.tab",
              "/usr/share/lib/zoneinfo/tab/zone_sun.tab"):
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("#"):
                        continue
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) >= 3 and len(parts[0]) == 2:
                        out[parts[2]] = parts[0]
            break
        except OSError:
            continue
    return out


def country_of(lat: float, lon: float) -> str | None:
    """ISO 3166-1 alpha-2 country code for a point, upper case ("US", "GB", "MX"), offline: the point's time zone
    (tz_of) looked up in the tz database's zone-to-country table. None at sea (an Etc/GMT zone) or for a zone the
    table does not know. US territories come back under their own codes (PR, GU, VI). Near a border the simplified
    zone polygons can give the neighbour's country (a few hundred metres)."""
    if lat <= -60.0:
        return "AQ"
    try:
        tz = tz_of(lat, lon)
    except Exception:
        return None
    if not tz or tz.startswith("Etc/"):
        return None
    cc = _tz_countries().get(tz)
    if cc:
        return cc
    if tz.startswith(_US_TZ_PREFIX):
        return "US"
    return None


# ------------------------------------------------------------------------------------------------- dense cluster
def densest_point(points, bin_m: float = 110.0, min_points: int = 6) -> tuple[float, float] | None:
    """The middle of the densest cluster among (lat, lon) points: the points fall into bins about bin_m across, the
    bin whose 3x3 block holds the most points wins, and the mean of the points in that block is returned. None for
    fewer than min_points points. This is where a neighbourhood's bars and restaurants actually are (Garnet Avenue
    for Pacific Beach), which a polygon's centroid often is not."""
    pts = [(float(a), float(b)) for a, b in points or []]
    if len(pts) < min_points:
        return None
    lat0 = sum(p[0] for p in pts) / len(pts)
    dlat = bin_m / 111_000
    dlon = bin_m / (111_000 * max(0.2, math.cos(math.radians(lat0))))
    bins: dict[tuple[int, int], list] = {}
    for la, lo in pts:
        bins.setdefault((math.floor(la / dlat), math.floor(lo / dlon)), []).append((la, lo))
    best, best_n = None, 0
    for (i, j) in bins:
        n = sum(len(bins.get((i + a, j + b), ())) for a in (-1, 0, 1) for b in (-1, 0, 1))
        if n > best_n or (n == best_n and best is not None and (i, j) < best):
            best, best_n = (i, j), n
    block = [p for a in (-1, 0, 1) for b in (-1, 0, 1) for p in bins.get((best[0] + a, best[1] + b), ())]
    return (round(sum(p[0] for p in block) / len(block), 6), round(sum(p[1] for p in block) / len(block), 6))


# --------------------------------------------------------------------------------------------------- geocoding
_VAGUE = re.compile(r"^(?:(?:near|around|close to|by|next to)\s+)?(?:me|here|us|my (?:current )?(?:location|place|"
                    r"area|house|home|office)|(?:current|this) (?:location|place|area)|home|work|nearby|anywhere|"
                    r"somewhere|around|local|locally|close by|my neighbou?rhood)$")
_LATLON = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[, ]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")
# Abbreviations people type for neighbourhoods: [(full name, city)]. Expanded only when the text also names the
# city, or a bias point says which one is meant; alone they come back as a question (ambiguous + alternatives).
_ABBREV = {
    "fidi": [("Financial District", "New York"), ("Financial District", "San Francisco")],
    "les": [("Lower East Side", "New York")], "uws": [("Upper West Side", "New York")],
    "ues": [("Upper East Side", "New York")], "soho": [("SoHo", "New York"), ("Soho", "London")],
    "noho": [("NoHo", "New York"), ("North Hollywood", "Los Angeles")], "nolita": [("Nolita", "New York")],
    "tribeca": [("Tribeca", "New York")], "dumbo": [("Dumbo", "Brooklyn")], "nomad": [("NoMad", "New York")],
    "dtla": [("Downtown Los Angeles", "Los Angeles")], "weho": [("West Hollywood", "California")],
    "soma": [("South of Market", "San Francisco")], "lodo": [("LoDo", "Denver")], "rino": [("RiNo", "Denver")],
    "noda": [("NoDa", "Charlotte")], "otr": [("Over-the-Rhine", "Cincinnati")],
    "slu": [("South Lake Union", "Seattle")], "pb": [("Pacific Beach", "San Diego")],
    "ob": [("Ocean Beach", "San Diego")], "cwe": [("Central West End", "St. Louis")],
}
_CITY_ALIASES = {"nyc": "new york", "ny": "new york", "new york city": "new york", "manhattan": "new york",
                 "sf": "san francisco", "la": "los angeles", "sd": "san diego", "philly": "philadelphia",
                 "dc": "washington", "chi": "chicago", "bk": "brooklyn"}
_HOOD_TYPES = ("neighbourhood", "suburb", "quarter", "city_district", "borough", "postcode", "residential", "hamlet")
SNAP_MAX_SPAN_M = 7000           # a result whose box is wider than this is a town or a region: never snapped
AMBIGUOUS_GAP = 0.12             # a runner-up this close in importance, in another place, makes the answer a question
AMBIGUOUS_FAR_M = 40_000


class Place(dict):
    """geocode_place's result: a dict {"lat", "lon", "label", "alternatives", "ambiguous", "kind", "snapped"} that
    still unpacks and indexes like the old (lat, lon, label) tuple, so older callers keep working."""

    def __getitem__(self, k):
        if isinstance(k, (int, slice)):
            return (dict.__getitem__(self, "lat"), dict.__getitem__(self, "lon"), dict.__getitem__(self, "label"))[k]
        return dict.__getitem__(self, k)

    def __iter__(self):                        # `lat, lon, label = geocode_place(...)` still works
        return iter((dict.__getitem__(self, "lat"), dict.__getitem__(self, "lon"), dict.__getitem__(self, "label")))

    def keys(self):
        return dict.keys(self)

    def as_dict(self) -> dict:
        return {k: dict.__getitem__(self, k) for k in dict.keys(self)}


def _clean_place(text: str | None) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip().strip(".!?")).strip()
    return re.sub(r"^(?:near|around|in|at|close to)\s+(?!me\b)", "", t, flags=re.I) if len(t) > 6 else t


def _cand(r: dict, query: str) -> dict:
    a = r.get("address") or {}
    la, lo = float(r["lat"]), float(r["lon"])
    own = r.get("name") if (r.get("addresstype") in ("neighbourhood", "suburb", "quarter") and r.get("name") and
                            not _DISTRICT_NAME.search(r["name"]) and r["name"].lower() not in _BOROUGHS) else None
    # a result that IS a neighbourhood is labelled with its own name ("Gaslamp Quarter", not the suburb around it)
    label = _label_from_address(a, own, country=True) or ", ".join((r.get("display_name") or query).split(", ")[:3])
    if a.get("postcode") and re.fullmatch(r"\d{5}(?:-\d{4})?", query.strip()):
        label = f"{label} {a['postcode']}"
    elif (r.get("name") and r.get("category") in ("place", "boundary") and r.get("addresstype") != "postcode"
          and re.sub(r"^(City|Town|Village|Borough|Township) of ", "", r["name"]).lower() not in label.lower()
          and not _DISTRICT_NAME.search(r["name"])):
        # a village or hamlet inside a town was labelled with the town alone ("Ocean Beach" -> "Islip, NY")
        label = f"{re.sub(r'^(City|Town|Village|Borough|Township) of ', '', r['name'])}, {label}"
    if r.get("name") and r.get("category") in ("leisure", "tourism", "amenity", "natural", "historic", "aeroway",
                                                "railway", "building") and r["name"] not in label:
        label = f"{r['name']}, {label}"              # a typed landmark keeps its name: "Balboa Park, San Diego, CA"
    box = None
    try:
        s, n, w, e = (float(x) for x in r.get("boundingbox") or [])
        box = [s, w, n, e]
    except (TypeError, ValueError):
        box = None
    return {"lat": la, "lon": lo, "label": label, "name": r.get("name") or "",
            "importance": float(r.get("importance") or 0), "kind": r.get("addresstype") or r.get("type") or "", "category": r.get("category") or "",
            "country": (a.get("country_code") or "").upper() or None, "box": box}


class GeocodeUnavailable(Exception):
    """The geocoder did not answer (throttle queue, timeout, network) even after a retry: not "no such place"."""


GEOCODE_RETRY_S = 1.2            # one retry after a transient failure, past Nominatim's 1 request/s policy


NOMINATIM_BUDGET_S = 8.0         # (review of #80) the most one typed place may add to an ask, all lookups together


def _nominatim_retry(path: str, params: dict, max_wait_s: float, deadline: float | None = None):
    """_nominatim, tried twice: a busy throttle queue or a dropped request is retried once after GEOCODE_RETRY_S
    (round 12: "Chelsea", "Staten Island", "07030" failed once and worked on the next ask). (review of #80) With a
    deadline (_now() time), no wait or retry runs past it: each call needs its wait plus NOMINATIM_TIMEOUT_S to fit."""
    def wait(w: float) -> float:
        if deadline is None:
            return w
        left = deadline - _now() - NOMINATIM_TIMEOUT_S
        if left < 0:
            raise _Busy("geocode budget spent")
        return min(w, left)
    try:
        return _nominatim(path, params, max_wait_s=wait(max_wait_s))
    except Exception as e:
        if isinstance(e, (_tp.Refused, _tp.Capped, _tp.RobotsDisallow, _tp.NotAllowed, _tp.SlowDown,
                          _tp.netguard.NetworkForbidden)) or getattr(e, "code", None) in (401, 403, 429, 451):
            raise                       # (review of #57) refused, rate-limited, capped: never asked again at once
        if deadline is not None and deadline - _now() < GEOCODE_RETRY_S + NOMINATIM_TIMEOUT_S:
            raise
        time.sleep(GEOCODE_RETRY_S)
        return _nominatim(path, params, max_wait_s=wait(max_wait_s + GEOCODE_RETRY_S))


_ZIP = re.compile(r"\d{5}(?:-\d{4})?")
MIN_PLACE_RANK = 12              # (review of #82) Nominatim place_rank below this is a state or a country: no location
_WHOLE_AREA = {"state", "county", "country"}   # (review of #86) Nominatim address types that cover a whole area
# (2026-11-29) A typed ZIP is never sent to Nominatim: atlas/zcta.py places it at its Census ZCTA's internal point
# (Nominatim's own ZIP points came back 4.2 km and 31 km off in the two live tests). The #82 postcode check and
# venue anchor (_zip_anchor, ZIP_ANCHOR_*) only ever judged Nominatim ZIP answers, so they are gone with them.
# A ZCTA point is not snapped to a venue cluster: on the 60 metro ZIPs of the A/B the snap moved 35 points and made 18
# farther from the ZIP's venues, 16 nearer (median 0.60 km unsnapped, 0.68 km snapped).
_ASK = threading.local()         # (review of #82) the one deadline of the typed place being resolved (geocode_place)
# (2026-11-29) A street is not what a typed NAME means: "Liberty Bell" matched a road called Liberty Bell in
# Northeast Philadelphia, 16 km from the bell, which would win outright for a caller in Philadelphia. A street reading
# counts only when the text has a number (an address) or names a street ("Broadway", "Main St, Springfield").
_STREET_WORD = re.compile(r"\b(?:st|street|ave|avenue|av|rd|road|blvd|boulevard|dr|drive|ln|lane|pkwy|parkway|hwy|"
                          r"highway|broadway|expressway|expy|turnpike|tpke|freeway|fwy)\b\.?", re.I)
# A landmark's own object often carries a longer name than people type ("Liberty Bell Center"): the bias search also
# keeps a name that is the typed words followed only by these
_LANDMARK_TAIL = {"center", "centre", "museum", "pavilion", "memorial", "monument", "plaza", "site", "national",
                  "historic", "historical", "park", "visitor"}


def _us_result(r: dict) -> bool:
    """(review of #82) A raw Nominatim result is a location in the 50 states or DC: its country code (when it gives
    one) is us, and its point lies in a US state (scope.in_us, offline). Pure."""
    a = r.get("address") or {}
    if (a.get("country_code") or "us").lower() != "us":
        return False
    try:
        return bool(_scope.in_us(float(r["lat"]), float(r["lon"])))
    except (KeyError, TypeError, ValueError):
        return False


def _plausible(r: dict, q: str, zip5: str | None = None) -> bool:
    """(review of #82) A wrong location is worse than none. Any result must be in the US and not a whole state or
    country (place_rank, when given). (2026-11-29) For a typed ADDRESS that names a ZIP (zip5), the result must also
    lie in or near that ZIP's Census area (zcta.near_zip: within 3 km plus 2.5 radii of its internal point; no check
    when the ZIP is not in the file). Pure but for the bundled ZCTA table."""
    if not (r.get("lat") and r.get("lon")) or not _us_result(r):
        return False
    if "postcode" in (r.get("addresstype"), r.get("type")):
        return False                    # (2026-11-29) Nominatim's ZIP points are never a reading (4.2 km, 31 km off)
    if r.get("addresstype") in _WHOLE_AREA:
        return False                    # (review of #86) a whole state or county is no location
    try:
        if r.get("place_rank") is not None and int(r["place_rank"]) < MIN_PLACE_RANK:
            return False
    except (TypeError, ValueError):
        pass
    from . import zcta as _zcta
    want = _zcta.words_state(q)
    got = str((r.get("address") or {}).get("ISO3166-2-lvl4") or "")
    if want and got.upper().startswith("US-") and got[3:].upper() != want:
        return False                    # (review of #86) the text names a state and this reading is in another one
    if zip5 is not None:
        try:
            if _zcta.near_zip(zip5, float(r["lat"]), float(r["lon"])) is False:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _search_places(q: str, box: tuple[float, float, float, float] | None = None) -> list[dict] | None:
    """Nominatim candidates for a typed place, ONE search (review of #82), cached in meta 'geo5:<text>' for good,
    misses included (a typed place never costs a second request; 'geo3:' and 'geo4:' entries were filtered by older
    rules and are not read). box = (south, west, north, east): only results inside it (a bias search around the
    caller; cached under 'geo5b:<text>|<box>'). Only plausible results are kept (_plausible: in the US, not a state,
    county or country; in the state the text names; a typed address naming a ZIP, near that ZIP's Census area).
    (2026-11-29, review of #86) A ZIP is never asked here: a text with a ZIP-shaped number that is not a full street
    address (zcta.nominatim_ok) gets no candidates and sends nothing.
    None on network trouble after one retry (not cached)."""
    from . import zcta as _zcta
    low = q.lower().strip()
    if not _zcta.nominatim_ok(q):
        # (review of #86) a ZIP-shaped number outside a full street address ("92104", "92104 happy hour", "10001
        # Westheimer"): the Census ZCTA file or a question, never Nominatim (nothing sent, nothing cached)
        return []
    # (review of #86) 'geo5': readings kept since the state and ZIP-area checks; 'geo4' entries were kept without them
    # and are not read (at most one new request for each place typed before)
    key = ("geo5:" + low[:120]) if box is None else f"geo5b:{low[:100]}|{','.join(f'{x:.1f}' for x in box)}"
    hit = _meta_get(key)
    if hit:
        v = json.loads(hit)
        return v if isinstance(v, list) else []
    # (review of #80, #82) every lookup of one typed place together: at most NOMINATIM_BUDGET_S from its start
    dl = getattr(_ASK, "deadline", None) or (_now() + NOMINATIM_BUDGET_S)
    zip5 = _zcta.address_zip(q)         # (review of #86) the ZIP a street address names: readings are checked against it
    try:
        if box is not None:
            s, w, n, e = box
            res = _nominatim_retry("search", {"q": q, "limit": 5, "viewbox": f"{w},{n},{e},{s}", "bounded": 1,
                                              "countrycodes": "us"}, 4.0, dl)
        else:
            # one plain search, US only: places, landmarks, streets and addresses together (the "layer=address
            # first, then plain" pair cost two requests for every neighbourhood and landmark)
            res = _nominatim_retry("search", {"q": q, "limit": 10, "countrycodes": "us"}, 4.0, dl)
    except (_tp.RobotsDisallow, _tp.NotAllowed, _tp.Refused, _tp.Capped, _tp.netguard.NetworkForbidden) as e:
        # (review of #80) Nominatim is not asked (robots.txt per thirdparty.ROBOTS, its policy, a refusal rest, the
        # run's cap or ceiling, a store-only job): no candidates from it, not cached, so geocode_place goes on to
        # the offline gazetteer instead of answering "try again" for ever. (2026-11-30) The reason is kept for the
        # ask (lookup_skipped), so a place it could not look up is never answered "could not find that place"
        _ASK.skipped = type(e).__name__
        return []
    except Exception:
        return None
    if not isinstance(res, list):
        res = []
    cands = [_cand(r, q) for r in res if _plausible(r, q, zip5)]
    _meta_set(key, json.dumps(cands))
    return cands


_METRO_LABEL = {"nyc": ("New York, NY", 0.50), "la": ("Los Angeles, CA", 0.48), "chicago": ("Chicago, IL", 0.46),
                "houston": ("Houston, TX", 0.44), "dc": ("Washington, DC", 0.44), "sf": ("San Francisco, CA", 0.44),
                "san-diego": ("San Diego, CA", 0.42)}


@lru_cache(maxsize=1)
def _gazetteer_by_name() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    try:
        g = json.loads((ROOT / "data" / "seed" / "live_gazetteer.json").read_text())
        for metro, rows in (g.get("metros") or {}).items():
            city, imp = _METRO_LABEL.get(metro, (metro.title(), 0.40))
            for p in rows:
                if isinstance(p, list) and len(p) >= 3:
                    la, lo = float(p[1]), float(p[2])
                    d = 0.0065
                    out.setdefault(str(p[0]).lower(), []).append(
                        {"lat": la, "lon": lo, "label": f"{p[0]}, {city}", "importance": imp, "kind": "neighbourhood",
                         "category": "place", "country": "US", "box": [la - d, lo - d * 1.3, la + d, lo + d * 1.3]})
    except Exception:
        pass
    return out


def _known_places(text: str) -> list[dict]:
    """Neighbourhoods of that exact name in the committed metro gazetteer (OpenStreetMap place nodes of seven US
    metros), as geocoder candidates. OpenStreetMap's own importance ranks Detroit's West Village above Manhattan's
    (0.37 against 0.08); the neighbourhoods of the metros we know best get a floor above that, bigger metros first."""
    return [dict(c) for c in _gazetteer_by_name().get(text.strip().lower(), [])]


# Neighbourhoods of big cities are what people mean ("Capitol Hill" is DC or Seattle before Saipan), but OpenStreetMap
# importance does not say so (Manhattan's Financial District 0.08, Oakland's 0.41). A neighbourhood-level candidate
# whose label names one of these cities is ranked at no less than the floor, plus BIG_CITY_BONUS. Tuning constants in
# rough order of city size, not sourced facts.
_BIG_CITY = {"new york": 0.50, "brooklyn": 0.50, "queens": 0.50, "the bronx": 0.50, "bronx": 0.50, "manhattan": 0.50,
             "los angeles": 0.48, "london": 0.48, "chicago": 0.46, "houston": 0.44, "washington": 0.44,
             "san francisco": 0.44, "toronto": 0.44, "philadelphia": 0.43, "boston": 0.43, "seattle": 0.43,
             "dallas": 0.43, "atlanta": 0.43, "miami": 0.43, "san diego": 0.42, "denver": 0.42, "austin": 0.42,
             "phoenix": 0.42, "portland": 0.42, "minneapolis": 0.42, "detroit": 0.42, "vancouver": 0.42,
             "montreal": 0.42, "sydney": 0.42, "melbourne": 0.42}
BIG_CITY_BONUS = 0.05
NAME_MISMATCH = 0.15             # a candidate that does not carry the typed words (an exonym: "Flushing" -> Vlissingen)
NEAR_WINS_M = 50_000             # with a bias point, a candidate this close to the caller is the answer, no question
SAME_PLACE_M = 3_000             # namesakes this close are one place (a node and its boundary) ...
SAME_LABEL_M = 30_000            # ... or this close with the very same label (a city's node and its boundary)


def _place_weight(c: dict, query: str | None = None) -> float:
    """A candidate's importance for ranking and for the ambiguity test: Nominatim's, lifted for a big city's
    neighbourhood, lowered when neither its name nor its label carries any word of the query."""
    w = float(c.get("importance") or 0)
    parts = [p.strip().lower() for p in (c.get("label") or "").split(",")]
    if c.get("kind") in _HOOD_TYPES and len(parts) >= 2:
        floors = [_BIG_CITY[p] for p in parts[1:] if p in _BIG_CITY]
        if floors:
            w = max(w, max(floors)) + BIG_CITY_BONUS
    if query:
        words = [x for x in re.findall(r"[^\W_]+", query.lower()) if len(x) >= 3]
        hay = f"{c.get('name') or ''} {c.get('label') or ''}".lower()
        if words and not any(x in hay for x in words):
            w -= NAME_MISMATCH
    return w


def _rank_places(cands: list[dict], near: tuple[float, float] | None, query: str | None = None) -> list[dict]:
    """Best first: weight (_place_weight), plus (with a bias point) nearness and being in the same country as the
    caller. Namesakes within 3 km of a better candidate, or within 30 km with the same label, are dropped (the same
    place twice: a node and its boundary); Oakland's Financial District is not San Francisco's."""
    cc = None
    if near:
        try:
            cc = country_of(near[0], near[1])
        except Exception:
            cc = None
    for c in cands:
        c["_w"] = s = _place_weight(c, query)
        if near:
            d = store.haversine_m(near[0], near[1], c["lat"], c["lon"])
            c["distance_m"] = round(d)
            s += 0.7 if d < NEAR_WINS_M else 0.5 if d < 100_000 else 0.25 if d < 500_000 else 0.0
            if cc and c.get("country") == cc:
                s += 0.15
        c["_score"] = s
    out: list[dict] = []
    for c in sorted(cands, key=lambda c: -c["_score"]):
        def same(o):
            d = store.haversine_m(c["lat"], c["lon"], o["lat"], o["lon"])
            return d < SAME_PLACE_M or (d < SAME_LABEL_M and (c.get("label") or "").lower() == (o.get("label") or "").lower())
        if not any(same(o) for o in out):
            out.append(c)
    return out


def _snap(c: dict, load_s: float = 0.0) -> tuple[float, float] | None:
    """For a neighbourhood-sized result (or a ZIP code): the middle of the densest cluster of food and drink venues
    inside its bounding box, from the venues already on the map. None when the result is not that kind of place,
    its box is too big, or fewer than 6 venues are loaded there (then the centroid stands). load_s > 0 lets the map
    tiles around the centroid load first (bounded), so the first ask and later asks land on the same spot."""
    if c.get("kind") not in _HOOD_TYPES or not c.get("box"):
        return None
    s, w, n, e = c["box"]
    if c.get("kind") == "postcode":         # a ZIP's box is the whole delivery area: look around its centre instead
        dl = 1200 / 111_000
        dn = 1200 / (111_000 * max(0.2, math.cos(math.radians(c["lat"]))))
        s, w, n, e = c["lat"] - dl, c["lon"] - dn, c["lat"] + dl, c["lon"] + dn
    span = max(store.haversine_m(s, w, n, w), store.haversine_m(s, w, s, e))
    if span > SNAP_MAX_SPAN_M or span < 150:
        return None
    try:
        if load_s > 0:
            ensure_venues(c["lat"], c["lon"], min(2500.0, span / 2 + 300), timeout_s=load_s)
        rows = store.connect().execute(
            "SELECT lat, lon FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND "
            "(brand_key IS NULL OR brand_key='')", (s, n, w, e)).fetchall()
    except Exception:
        return None
    return densest_point([(r["lat"], r["lon"]) for r in rows])


GEOCODE_BUDGET_S = 3.0           # what a typed place should cost; a first map load for the snap gets what is left
MARKET = (40.7128, -74.0060)     # the target market (docs/ATLAS.md): the bias point when the caller sent no position
BIAS_BOX_KM = 50                 # the bias search looks this far around the caller (or the market) ...
BIAS_UNLESS_IMPORTANCE = 0.5     # ... only when no reading is this prominent already ("Paris", "North Park")
LOW_CONFIDENCE = 0.01            # Nominatim importance below this, far from the bias point: not a reading
FAR_FROM_BIAS_M = 500_000
_PLACE_CATEGORIES = {"place", "boundary", "leisure", "tourism", "aeroway", "natural", "historic", "railway"}
SNAP_DENSE_VENUES = 15           # venues within SNAP_DENSE_M of a centroid: it is already among them, never snapped
SNAP_DENSE_M = 300


def _name_words(s) -> tuple:
    w = re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower())
    return tuple(w[1:] if w[:1] == ["the"] else w)


def _among_venues(c: dict) -> bool:
    """The result's own point already has SNAP_DENSE_VENUES venues within SNAP_DENSE_M: snapping to the densest
    cluster of its box would only move it away ("Union Square" landed 900 m off, in the East Village). The snap is
    for centroids in a venue desert (Pacific Beach's is 1.3 km inland of the bar strip)."""
    try:
        d = SNAP_DENSE_M / 111_000
        dl = d / max(0.2, math.cos(math.radians(c["lat"])))
        n = store.connect().execute("SELECT COUNT(*) FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                                    (c["lat"] - d, c["lat"] + d, c["lon"] - dl, c["lon"] + dl)).fetchone()[0]
        return n >= SNAP_DENSE_VENUES
    except Exception:
        return False


def _bias_candidates(t: str, near: tuple[float, float] | None, cands: list[dict]) -> list[dict]:
    """Readings the unbounded search left out: when none of `cands` lies within NEAR_WINS_M of the caller (or, with
    no position, of the target market), one bounded search around that point, keeping only places, parks,
    landmarks and airports whose own name IS the typed text ("Central Park" asked from Union Square is Manhattan's,
    which the unbounded top ten leaves out for Chicago, Fife and Incheon). Cached; at most one extra request."""
    bias = near or MARKET
    if not cands or any(store.haversine_m(bias[0], bias[1], c["lat"], c["lon"]) <= NEAR_WINS_M
                        or float(c.get("importance") or 0) >= BIAS_UNLESS_IMPORTANCE for c in cands):
        return []        # nothing at all (a bounded search finds a subset of nothing), one nearby, or one prominent
    c = (round(bias[0], 1), round(bias[1], 1))     # the box Nominatim sees is centred to 0.1 degree, never on the caller
    d = BIAS_BOX_KM / 111.0
    dl = d / max(0.2, math.cos(math.radians(c[0])))
    got = _search_places(t, box=(c[0] - d, c[1] - dl, c[0] + d, c[1] + dl)) or []
    want = _name_words(t)

    def named(c) -> bool:
        w = _name_words(c.get("name"))
        # (2026-11-29) "Liberty Bell Center" is the Liberty Bell: the typed words, then only landmark words
        return w == want or (len(w) > len(want) and w[:len(want)] == want and set(w[len(want):]) <= _LANDMARK_TAIL)
    return [dict(c) for c in got if c.get("category") in _PLACE_CATEGORIES and named(c)
            and not any(store.haversine_m(c["lat"], c["lon"], o["lat"], o["lon"]) < 1500 for o in cands)]


def geocode_place(text: str, near: tuple[float, float] | None = None, load_s: float | None = None) -> "Place | None":
    """A typed place -> Place, or None when it cannot be placed.

        {"lat", "lon", "label",                       where it is ("Pacific Beach, San Diego, CA")
         "alternatives": [{"lat", "lon", "label"}],   not ambiguous: other places the text could mean, best first (at
                                                      most 4). AMBIGUOUS: every reading to offer, best first, the
                                                      top pick included as the first (at most 5), so a caller that
                                                      lists `alternatives` never leaves out New York or DC
         "ambiguous": bool,                           True: the caller should ask "which one?" before trusting it;
                                                      never True with fewer than two readings
         "kind": Nominatim's address type ("suburb", "city", "postcode", "road", "latlon", ...),
         "snapped": bool}                             True: moved from the centroid to the densest venue cluster

    (A Place also unpacks and indexes like the old (lat, lon, label) tuple.)

    * `near` = (lat, lon) of the caller, when known: candidates are ranked by importance AND by distance to it,
      and those in the caller's country are preferred, so "Capitol Hill" asked from Seattle is Seattle's. A candidate
      within 50 km of the caller wins outright and is never a question.
    * Importance is Nominatim's, lifted for neighbourhoods of big cities (_BIG_CITY) and lowered for a candidate
      that does not carry the typed words ("Flushing" is Queens before Vlissingen). Labels carry the state (US) or
      state and country ("Ocean Beach, WA, Australia").
    * Without `near`, the most important candidate wins; when a runner-up in another place (40+ km away) is nearly
      as important ("Springfield", "Capitol Hill"), the result is marked ambiguous and the runners-up are returned.
    * Abbreviations (FiDi, LES, UWS, UES, SoHo, NoHo, DTLA, SoMa, LoDo, RiNo ...) are expanded only when the text
      names the city too ("FiDi NYC") or `near` says which one; alone, the expansion is returned as ambiguous with
      every reading in `alternatives` ("FiDi" never becomes a village in DR Congo).
    * A neighbourhood, district or ZIP-code result is snapped to the densest cluster of food and drink venues inside
      its bounding box once the map there is loaded, falling back to the centroid. load_s bounds a first map
      load (None: what is left of GEOCODE_BUDGET_S, at least 1 s); an ambiguous result never loads the map (the
      caller is about to ask which one), it only uses a snap already stored.
    * (2026-11-29) A typed ZIP ("19103", "Philadelphia, PA 19103") is answered from the Census ZCTA file
      (atlas/zcta.py, offline) and never sent to Nominatim; a ZIP not in it is None ("not found").
    * (2026-11-29) A typed name with no number is not a street of that name: street readings are dropped unless the
      text names a street ("Liberty Bell" is not Liberty Bell Rd in Northeast Philadelphia).
    Vague words that name no place ("near me", "here", "home") return None without a network call. Results are
    cached in meta ('geo5:<text>', for good); otherwise one throttled Nominatim search (two for a name with no
    reading near the caller and none prominent: the bias search)."""
    t0 = _now()
    _ASK.skipped = None
    t = _clean_place(text)
    low = t.lower()
    if len(low) < 2 or _VAGUE.match(low) or not re.search(r"[^\W_]", low):
        return None
    m = _LATLON.match(t)
    if m and abs(float(m.group(1))) <= 90 and abs(float(m.group(2))) <= 180:
        la, lo = float(m.group(1)), float(m.group(2))
        return Place(lat=la, lon=lo, label=area_label(la, lo), alternatives=[], ambiguous=False, kind="latlon",
                     snapped=False)
    from . import zcta as _zcta
    zip5 = _zcta.zip_ask(t)
    if zip5 is not None:
        # (2026-11-29) a typed ZIP ("19103", "Philadelphia, PA 19103"): the Census ZCTA file, offline, never Nominatim
        top = _zip_candidate(t, zip5)
        if top is None:
            return None
        return _finish_place(top, [], False, load_s, t0)
    if not _zcta.nominatim_ok(t):
        return None     # (review of #86) "10001 Westheimer", "123 Main 92104": a ZIP-shaped number, neither a ZIP nor an
        #                 address: never Nominatim (public.resolve_place asks which was meant)
    queries, forced_ambiguous = [t], False
    head, _, rest = low.partition(",")
    words = head.split()
    ab_key = head.strip() if head.strip() in _ABBREV else (words[0] if len(words) > 1 and words[0] in _ABBREV else None)
    ab = _ABBREV.get(ab_key) if ab_key else None
    if ab:
        ctx = rest.strip() if ab_key == head.strip() else (" ".join(words[1:]) + " " + rest).strip()
        ctx = _CITY_ALIASES.get(ctx, ctx)
        if ctx:
            pick = [x for x in ab if ctx in x[1].lower() or x[1].lower() in ctx]
            queries = [f"{x[0]}, {x[1]}" for x in pick] or [t]
        else:
            queries = [f"{x[0]}, {x[1]}" for x in ab]
            forced_ambiguous = near is None and len(ab) > 1
    cands: list[dict] = []
    unavailable = False
    # (review of #82) one deadline for every lookup of this typed place (each reading of an abbreviation and the
    # bias search included): the ask never waits more than NOMINATIM_BUDGET_S for Nominatim
    _ASK.deadline = _now() + NOMINATIM_BUDGET_S
    try:
        for q in queries[:3]:
            got = _search_places(q)
            if got is None:
                unavailable = True                       # network trouble (after a retry) is not cached
                continue
            if len(queries) > 1:
                got = sorted(got, key=lambda c: -c["importance"])[:1]     # each reading contributes its best match
            cands += [dict(c) for c in got]
        if not re.search(r"\d", t) and not _STREET_WORD.search(head):
            # (2026-11-29) a typed name is not a street of that name ("Liberty Bell" is not Liberty Bell Rd, NE
            # Philadelphia): street readings only for an address or a text that names a street
            cands = [c for c in cands if c.get("category") != "highway"]
        if "," not in t and len(queries) == 1:
            # the metro gazetteer adds what the geocoder left out (Manhattan's West Village is not in its first ten);
            # where the geocoder has the same node, its label stands (the gazetteer files Oakland under "sf")
            cands += [k for k in _known_places(t)
                      if not any(store.haversine_m(k["lat"], k["lon"], c["lat"], c["lon"]) < 1500 for c in cands)]
            if not unavailable and not re.search(r"\d", t):
                # (review of #82) never for a ZIP or an address (it cost every ZIP a second request, around New York,
                # for nothing); for a name only when no reading is near the caller / the market or prominent
                cands += _bias_candidates(t, near, cands)
    finally:
        _ASK.deadline = None
    if unavailable and not cands:
        # (review of #82) the geocoder did not answer and the offline gazetteer has nothing: "try again", not
        # "no such place"; with a gazetteer reading, that answers (the fallback on a timeout)
        raise GeocodeUnavailable(t)
    if "," not in t:
        # low confidence: a reading far from the caller (or, with no position, from the target market) that the
        # geocoder itself ranks near zero ("123 Fake Street" -> a shop in Xi'an, importance 0.00007) is no reading:
        # better "not found, add a city" than an answer for another continent. A city named with a comma is exempt
        bias = near or MARKET
        cands = [c for c in cands if float(c.get("importance") or 0) >= LOW_CONFIDENCE
                 or store.haversine_m(bias[0], bias[1], c["lat"], c["lon"]) <= FAR_FROM_BIAS_M]
    if not cands:
        return None
    ranked = _rank_places(cands, near, None if len(queries) > 1 else t)
    if near is not None:                                 # one within 50 km of the caller goes first, whatever its fame
        ranked.sort(key=lambda c: c.get("distance_m", 1e12) > NEAR_WINS_M)
    top = ranked[0]
    others = ranked[1:5]
    ambiguous = forced_ambiguous and bool(others)
    if near is not None and top.get("distance_m", 1e12) <= NEAR_WINS_M:
        ambiguous = False                                # the one by the caller: never a question
    elif near is None and not forced_ambiguous and others:
        # (review of #82) a typed address or "name, city" too: two readings far apart and about as likely ("100 Main
        # St, Springfield") are a "which one?" question, never a silent pick
        runner = others[0]
        ambiguous = runner["_w"] >= top["_w"] - AMBIGUOUS_GAP and \
            store.haversine_m(top["lat"], top["lon"], runner["lat"], runner["lon"]) > AMBIGUOUS_FAR_M
    elif near is not None and others and top.get("distance_m", 0) > 500_000:
        ambiguous = True                                 # nothing by that name near the caller
    return _finish_place(top, others, ambiguous, load_s, t0)


def cached_places(text: str) -> list[dict]:
    """(2026-11-30) The readings an earlier Nominatim search of exactly this text left in the cache (meta 'geo5:'),
    street readings dropped as geocode_place drops them for a name: never a request. [] when it was never asked.
    Used for "X, City, ST" (public._head_in_city), whose own text may never have been looked up while X alone was."""
    t = _clean_place(text)
    try:
        v = json.loads(_meta_get("geo5:" + t.lower().strip()[:120]) or "[]")
    except Exception:  # noqa: BLE001 - no store, or a damaged entry: nothing cached
        return []
    if not isinstance(v, list):
        return []
    keep_streets = bool(re.search(r"\d", t)) or bool(_STREET_WORD.search(t))
    return [dict(c) for c in v if isinstance(c, dict) and c.get("lat") is not None
            and (keep_streets or c.get("category") != "highway")]


def lookup_skipped() -> str | None:
    """(2026-11-30) Why the last geocode_place on this thread did not ask Nominatim, when it did not: "Capped" (the
    run's cap or the 10-a-minute / 50-a-day ceiling), "NotAllowed", "Refused", "RobotsDisallow" or
    "NetworkForbidden"; None when it asked (or needed nothing). Read by public.resolve_place."""
    return getattr(_ASK, "skipped", None)


def _zip_candidate(t: str, zip5: str) -> dict | None:
    """(2026-11-29) A typed ZIP as a geocoder candidate, from the Census ZCTA file (atlas/zcta.py): its internal
    point, labelled "Philadelphia, PA 19103" when the point lies in one of the bundled Census city outlines (else the
    cached area labels around it, else "ZIP 59001"). None when the ZIP has no ZCTA in the 50 states or DC (PO-box-only,
    new, a territory) or when the words beside it name another state than the one we can place it in ("Chicago, IL
    19103"): better "not found" than a guess. Offline."""
    from . import zcta as _zcta
    hit = _zcta.lookup(zip5)
    if hit is None:
        return None
    la, lo, r_km = hit
    city = None
    try:
        city = census_city(la, lo) or area_city(la, lo)
    except Exception:  # noqa: BLE001 - a label is a nicety; the point stands
        city = None
    st = city.rsplit(", ", 1)[-1].strip() if city and ", " in city else None
    want = _zcta.words_state(t)
    if want and st and len(st) == 2 and want != st:
        return None
    if _zcta.city_conflict(t, zip5):
        return None                      # (review of #86) "Chicago 19103": the words name a city the ZIP is not in
    return {"lat": la, "lon": lo, "label": f"{city} {zip5}" if city else f"ZIP {zip5}", "kind": "postcode",
            "category": "place", "importance": 0.0, "country": "US", "box": None, "r_km": r_km,
            "source": "census-zcta", "_w": 0.0}


def _finish_place(top: dict, others: list[dict], ambiguous: bool, load_s: float | None, t0: float) -> "Place":
    """The common tail of geocode_place: snap a neighbourhood to its densest venue cluster (cached in meta
    'geosnap:'; never a Census ZIP point), list the alternatives, build the Place."""
    if load_s is None:
        load_s = max(1.0, GEOCODE_BUDGET_S - (_now() - t0))
    la, lo, snapped = top["lat"], top["lon"], False
    if top.get("source") == "census-zcta":
        return Place(lat=la, lon=lo, label=top["label"], alternatives=[], ambiguous=False, kind="postcode",
                     snapped=False)
    key = f"geosnap:{top['label'].lower()[:90]}|{top['lat']:.3f},{top['lon']:.3f}"
    dense = _among_venues(top)
    hit = None if dense else _meta_get(key)
    if dense:
        pass                                             # the centroid is already where the venues are: kept
    elif hit:
        try:
            la, lo = (float(x) for x in json.loads(hit))
            snapped = True
        except (ValueError, TypeError):
            pass
    else:
        pt = _snap(top, 0.0 if ambiguous else load_s)
        if pt:
            la, lo, snapped = pt[0], pt[1], True
            _meta_set(key, json.dumps([la, lo]))
    alt = lambda c, la=None, lo=None: {"lat": c["lat"] if la is None else la, "lon": c["lon"] if lo is None else lo,  # noqa: E731
                                       "label": c["label"], "importance": round(float(c.get("importance") or 0), 3)}
    if ambiguous:
        alts = [alt(top, la, lo)] + [alt(c) for c in others]
    else:
        alts = [alt(c) for c in others if c["_w"] >= top["_w"] - 0.25][:4]
    return Place(lat=la, lon=lo, label=top["label"], alternatives=alts, ambiguous=bool(ambiguous),
                 kind=top.get("kind") or "", snapped=snapped)


# ---------------------------------------------------------------------------------------------------- match_venue
MATCH_MIN = 0.86                 # name similarity needed with no address support
WEAK_PREFIX = 0.8                # name_score for a one-word leading-name match; accepted only when unique nearby
MATCH_MIN_WITH_ADDR = 0.6        # ... when the street number and street also agree
_STREET_ABBR = {"street": "st", "avenue": "ave", "av": "ave", "boulevard": "blvd", "road": "rd", "drive": "dr",
                "place": "pl", "court": "ct", "lane": "ln", "highway": "hwy", "parkway": "pkwy", "square": "sq",
                "north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw",
                "southeast": "se", "southwest": "sw",
                # spelled-out street numbers: "560 Fourth Ave" is "560 4th Avenue"
                "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th",
                "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th",
                "twelfth": "12th"}
_ORDINALS = {"1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th", "11th", "12th"}


def _addr_key(addr: str | None) -> tuple[str, str] | None:
    """(street number, normalised street) from the first part of an address; None when it has no street number."""
    first = (addr or "").split(",")[0].lower()
    m = re.match(r"\s*(\d+[a-z]?)(?:\s*-\s*\d+)?\s+(.+)", first)
    if not m:
        return None
    words = []
    for w in re.sub(r"[^a-z0-9 ]", " ", m.group(2)).split():
        if w in ("ste", "suite", "unit", "apt", "floor", "fl"):
            break
        words.append(_STREET_ABBR.get(w, w))
    words = words[:4]
    return (m.group(1), " ".join(words)) if words else None


def _same_addr(a: tuple | None, b: tuple | None) -> bool | None:
    """True / False when both addresses have a street number, None when either lacks one."""
    if not a or not b:
        return None
    if a[0] != b[0]:
        return False
    # ("st nicholas ave" / "saint nicholas ave": "st" is dropped as a street word, so "saint" is too)
    wa, wb = [w for w in a[1].split() if w != "saint"] or a[1].split(), [w for w in b[1].split() if w != "saint"] or b[1].split()
    core_a = [w for w in wa if w not in _STREET_ABBR.values() or w in _ORDINALS] or wa
    core_b = [w for w in wb if w not in _STREET_ABBR.values() or w in _ORDINALS] or wb
    return core_a[0] == core_b[0]


def street_on_page(addr: str | None, text: str | None) -> bool:
    """The venue's street address (house number and street) is printed in `text` (lower-case page text). The one
    matcher the website check, the site guess and the page checks share (it was written three times). Tolerates what
    pages print differently from the map: a Queens house number "33-16" (the map's "33-16 30th Avenue"; Pochana's own
    site was failed as not the venue's), an ordinal with or without its suffix ("190 n 14 st" for "190 N 14th St";
    KRU Brooklyn), a direction word between number and street, abbreviations either way.
    (review of #41) Not another place on a same-named street: only direction / street-type words may stand between
    number and street ("open 12 to 3 pm" is not "12 3rd Ave"), a different direction ("200 W 14th St" for "200 E 14th
    St") or street type ("100 5th Street" for "100 5th Ave") is not the venue's, a bare street number needs its street
    type after it, and a Queens number must be printed whole ("33 30th St" is not "33-16 30th Avenue")."""
    k = _addr_key(addr)
    if not k or not text:
        return False
    ws = [w for w in k[1].split() if w != "saint"] or k[1].split()       # ("Saint Marks Place" / "st marks pl")
    core = _street_core((k[0], " ".join(ws)))
    norm = lambda w: re.sub(r"(?<=\d)(?:st|nd|rd|th)$", "", _STREET_ABBR.get(w, w))  # noqa: E731
    want = norm(core)
    if not want:
        return False
    hy = re.match(r"\s*\d+[a-z]?(\s*-\s*\d+)?", str(addr or "").split(",")[0].lower())
    hy = re.sub(r"\s", "", (hy.group(1) or "") if hy else "")
    ci = ws.index(core) if core in ws else 0
    vdir = next((w for w in ws[:ci] if w in _DIRS), None)
    vtype = ws[ci + 1] if ci + 1 < len(ws) and ws[ci + 1] in _TYPES else None
    for m in re.finditer(rf"(?<![\d$.])\b{re.escape(k[0])}(\s*-\s*\d+)?\s+((?:[a-z0-9.']+\s+){{0,3}}[a-z0-9.']+)", text):
        if hy and re.sub(r"\s", "", m.group(1) or "") != hy:
            continue
        toks = [_STREET_ABBR.get(w.strip(".'"), w.strip(".'")) for w in m.group(2).split()]
        nt = [norm(w) for w in toks]
        if want not in nt:
            continue
        i = nt.index(want)
        if any(w not in _DIRS and w not in _TYPES and w not in ("saint", "st") for w in toks[:i]):
            continue
        pdir = next((w for w in toks[:i] if w in _DIRS), None)
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if (vdir and pdir and pdir != vdir) or (vtype and nxt in _TYPES and nxt != vtype):
            continue
        if want.isdigit() and not re.search(r"\d(?:st|nd|rd|th)$", toks[i]) and nxt not in _TYPES:
            continue
        return True
    return False


_DIRS = {"n", "s", "e", "w", "ne", "nw", "se", "sw"}
_TYPES = {"st", "ave", "blvd", "rd", "dr", "pl", "ct", "ln", "hwy", "pkwy", "sq"}


def _squash(s: str) -> str:
    return s.replace(" ", "")


def _stem(s: str) -> str:
    return s[:-1] if len(s) > 3 and s.endswith("s") else s


_FILLER = {"and", "the", "of", "on", "at", "in", "a"}
# words that say what kind of place it is, not which one
_DESCRIPTIVE = (_brands.GENERIC_TAIL | _brands.DESCRIPTOR_WORDS | _brands.PRODUCT_WORDS | _FILLER | {
    "steakhouse", "taqueria", "brewpub", "saloon", "diner", "deli", "bakery", "coffee", "roasters", "roastery",
    "alehouse", "public", "tasting", "wine", "cocktail", "cocktails", "sushi", "ramen", "bbq", "barbecue", "tacos",
    "mexican", "italian", "thai", "seafood", "oyster", "sports", "beer", "garden", "spirits", "distillery", "winery",
    "cerveceria", "trattoria", "osteria", "ristorante", "brasserie", "gastropub", "food", "foods", "market",
    # what kind of kitchen it is: "The Harp" / "The Harp Irish Pub & Grill" are one pub (2026-11-09: mapped twice)
    "irish", "american", "japanese", "chinese", "korean", "indian", "french", "greek", "vietnamese", "mediterranean",
    "spanish", "german", "british", "english", "cuban", "peruvian", "brazilian", "ethiopian", "lebanese", "turkish",
    "hawaiian", "cajun", "southern", "asian", "fusion", "vegan", "vegetarian", "organic", "craft", "neighborhood",
    "neighbourhood", "local", "original", "famous", "authentic", "gourmet", "fresh"})


def _tok_same(a: str, b: str) -> bool:
    if _stem(a) == _stem(b):
        return True
    return min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8


def _shared_word(a: str | None, b: str | None) -> bool:
    """The two names share a distinctive word (4+ letters, not a generic venue word)."""
    skip = _brands.GENERIC_TAIL | _FILLER
    ta = {_stem(w) for w in _brands.norm_name(a).split() if len(w) >= 4 and w not in skip}
    return bool(ta & {_stem(w) for w in _brands.norm_name(b).split() if len(w) >= 4 and w not in skip})


def name_score(a: str | None, b: str | None) -> float:
    """0..1 that two venue names are the same business. Built on brands.name_match ('&'/'and', apostrophes, a leading
    "The", generic tails such as "Bar & Grill"), plus (a is the name being looked up, b the stored venue's):
      * a name whose core is under 3 characters never matches anything (the old data pinned 8 different bars to a
        venue named "H"); cores under 5 characters must be equal (plural/possessive 's' aside);
      * when EACH name has a word the other lacks ("Blue Moon Wine Bar" / "Blue Moon Diner", "Thai Garden" /
        "Thai Orchid") they are different businesses however similar the letters: capped at 0.5;
      * a name that is the other's leading words ("Starbucks" / "Starbucks Reserve Roastery") scores 0.9."""
    ca, cb = _brands.core_name(a), _brands.core_name(b)
    sa, sb = _squash(ca), _squash(cb)
    if len(sa) < 3 or len(sb) < 3:
        return 0.0
    if sa == sb or _stem(sa) == _stem(sb):
        return 1.0
    ta, tb = ca.split(), cb.split()
    if min(len(sa), len(sb)) < 5:
        # a 4-letter name matches a longer one only as its whole leading word followed by kind-of-place words
        # ("Harp" / "Harp Irish"); anything else this short must be equal
        short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
        if min(len(sa), len(sb)) == 4 and len(short) == 1 and len(long_) > 1 and _tok_same(short[0], long_[0]) and \
                all(w in _DESCRIPTIVE for w in long_[1:]):
            return 0.9
        return 0.0
    s = _brands.name_match(a, b)
    wa, wb = [w for w in ta if w not in _FILLER], [w for w in tb if w not in _FILLER]
    if any(not any(_tok_same(x, y) for y in wb) for x in wa) and any(not any(_tok_same(x, y) for y in wa) for x in wb):
        # each side has a word of its own; joined spellings ("Bluefoot" / "Blue Foot") were settled above
        return min(s, 0.5) if SequenceMatcher(None, sa, sb).ratio() < 0.92 else s
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(short) < len(long_) and all(_tok_same(x, y) for x, y in zip(short, long_)):
        extra = long_[len(short):]
        if len(short) >= 2 or len(short[0]) >= 7 or all(w in _DESCRIPTIVE for w in extra):
            s = max(s, 0.9)              # "Starbucks" / "Starbucks Reserve Roastery", "Heist" / "Heist Steakhouse"
        elif short is ta:                # a (the name being looked up) is one short leading word of b: weak, see
            s = max(s, WEAK_PREFIX)      # match_venue; never the other way round ("Lucky Strike" is not "Lucky's")
    return s


def _own_words(a: str | None, b: str | None) -> bool:
    """Each name has a distinctive word the other lacks ("Little Finch" / "Olive & Finch"): two businesses, even at
    one address."""
    ta = [w for w in _brands.core_name(a).split() if w not in _FILLER]
    tb = [w for w in _brands.core_name(b).split() if w not in _FILLER]
    return any(not any(_tok_same(x, y) for y in tb) for x in ta) and any(not any(_tok_same(x, y) for y in ta) for x in tb)


def _street_core(k: tuple[str, str] | None) -> str:
    if not k:
        return ""
    ws = k[1].split()
    core = [w for w in ws if w not in _STREET_ABBR.values() or w in _ORDINALS] or ws
    return core[0]


def _interpolate_address(addr: str, lat: float, lon: float, reach_m: float) -> tuple[float, float] | None:
    """A street address placed from the map itself, offline: the venues already on the map on the same street with
    house numbers bracket it (same side of the street preferred) and the point is interpolated between the two
    nearest numbers; with a number on one side only, that venue's spot when it is within 60 numbers. Block-level
    accuracy (tens of metres to a block), used when the geocoder does not know the house number."""
    want = _addr_key(addr)
    if not want or not re.match(r"^\d+$", want[0]):
        return None
    num, street = int(want[0]), _street_core(want)
    pts = []
    for v in nearby(lat, lon, reach_m):
        k = _addr_key(v.get("addr"))
        if k and re.match(r"^\d+$", k[0]) and _street_core(k) == street and \
                (k[1].split()[0] == want[1].split()[0] or len(k[1].split()) == 1 or len(want[1].split()) == 1):
            pts.append((int(k[0]), v["lat"], v["lon"]))
    if not pts:
        return None
    same_side = [p for p in pts if p[0] % 2 == num % 2] or pts
    below = max((p for p in same_side if p[0] <= num), key=lambda p: p[0], default=None)
    above = min((p for p in same_side if p[0] >= num), key=lambda p: p[0], default=None)
    if below and above:
        if above[0] == below[0]:
            return below[1], below[2]
        if above[0] - below[0] > 600:
            near_ = below if num - below[0] <= above[0] - num else above
            return (near_[1], near_[2]) if abs(near_[0] - num) <= 60 else None
        f = (num - below[0]) / (above[0] - below[0])
        return below[1] + f * (above[1] - below[1]), below[2] + f * (above[2] - below[2])
    one = below or above
    return (one[1], one[2]) if abs(one[0] - num) <= 60 else None


def _agent_id(name: str, addr: str) -> str:
    k = _addr_key(addr)
    return "agent/" + hashlib.sha1(f"{_brands.norm_name(name)}|{k[0]} {k[1]}".encode()).hexdigest()[:12]


def _geocode_address(addr: str, lat: float, lon: float, reach_m: float) -> tuple[float, float] | None:
    """A street address -> point from the cache of Nominatim answers kept before 2026-11-27 (meta 'geo:addr:...': a
    point only where Nominatim matched the house number). (review of #80) No lookup is sent any more: these were
    addresses of venues an extraction named, geocoded by batch jobs, which is the bulk geocoding Nominatim's usage
    policy does not accept; callers place an uncached address from the numbered venues on its street
    (_interpolate_address). reach_m is kept for callers."""
    k = _addr_key(addr)
    hit = _meta_get(f"geo:addr:{k[0]} {k[1]}|{store.cell_of(lat, lon)}")
    if hit:
        v = json.loads(hit)
        if isinstance(v, list):
            return float(v[0]), float(v[1])
    return None


_PAREN = re.compile(r"\(([^()]{0,80})\)")


def name_variants(name: str) -> list[str]:
    """The names an agent's venue string may stand for: "The Roxy Hotel (Roxy Bar)" -> the whole, "The Roxy Hotel",
    "Roxy Bar"; "Angela's (listed as Carbon Angela's Kitchen)" -> also "Carbon Angela's Kitchen". The first entry
    without brackets is the display name."""
    name = re.sub(r"\s+", " ", name or "").strip()
    inner = [re.sub(r"^(?:listed|known|formerly|also|aka|a\.k\.a\.|inside|at|in)\b(?:\s+(?:as|known as|the))?\s*", "",
                    m.strip(), flags=re.I).strip() for m in _PAREN.findall(name)]
    bare = re.sub(r"\s+", " ", _PAREN.sub(" ", name)).strip(" -,")
    out = [bare or name] + ([name] if bare and bare != name else []) + [x for x in inner if len(x) >= 3]
    return list(dict.fromkeys(x for x in out if x))


def _canonical(cands: list[dict]) -> dict:
    """One of several map entries for the same business (OpenStreetMap often has a venue twice: a node and a
    building, or an old and a new node 20 m apart). Which one a deal lands on must not depend on where the search
    was centred, or one venue's deals end up split over two ids: the entry that already has deals, then the one with
    an address, a website, and the lowest id."""
    if len(cands) == 1:
        return cands[0]
    con = store.connect()
    def key(v):
        n = con.execute("SELECT COUNT(*) FROM deals WHERE venue_id=?", (v["venue_id"],)).fetchone()[0]
        return (0 if n else 1, 0 if v.get("source") == "osm" else 1, 0 if v.get("addr") else 1,
                0 if v.get("website") else 1, v["venue_id"])
    return min(cands, key=key)


TWIN_M = 150                     # same name this close together: one business mapped twice
SAME_SITE_M = 40                 # same website host this close together: one business under two names


def _site_host(url: str | None) -> str | None:
    """Host of a venue's own website, or None for none / a social or shared-platform page (many venues share those)."""
    try:
        h = (urllib.parse.urlparse(url if "://" in (url or "") else f"https://{url}").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return None
    if not h or "." not in h or re.search(r"(?:facebook|instagram|yelp|linktr|square|wixsite|squarespace|toasttab|"
                                           r"business\.site|google|doordash|ubereats|grubhub)\.", h + "."):
        return None
    return h


def match_venue(name: str, addr: str | None, lat: float, lon: float, radius_m: float) -> dict | None:
    """The stored venue a discovered deal belongs to, or None.

    0. The name is tried in each of its readings (name_variants: brackets dropped, and what is inside them).
       Several map entries for one business (same name within TWIN_M) resolve to one canonical entry (_canonical),
       whatever the search centre, so a venue's deals never split across duplicate ids.
    1. Name match among nearby(lat, lon, radius_m): name_score >= 0.86; or, when street number and street agree,
       >= 0.6 or one distinctive word in common. A candidate whose address contradicts the given one (both have street numbers) is a different place
       and is skipped. Best = address agreement, then name score, then nearest. A one-word name that is only the
       leading word of a longer one ("Heist" for "The Heist Steakhouse") matches when exactly one venue fits.
    2. Otherwise, when addr has a street number: the 'agent/<sha12>' venue already made for this name and address,
       or the address geocoded (Nominatim, boxed to the area); if it lands within radius_m + 400 m, an OSM venue
       within 60 m of that point with a similar name (>= 0.7), else a new source='agent' venue.
    Names under 3 characters match nothing and create nothing. Returns the venue dict plus distance_m from
    (lat, lon). May block on the Nominatim throttle (up to about 12 s) in step 2 only."""
    names = [n for n in name_variants(name) if len(_squash(_brands.core_name(n))) >= 3]
    if not names:
        return None
    name = names[0]
    want = _addr_key(addr)
    best, weak, passed, contra = None, [], [], []
    for v in nearby(lat, lon, radius_m):
        s = max(name_score(n, v["name"]) for n in names)
        same = _same_addr(want, _addr_key(v.get("addr")))
        if same is False:
            if s >= 0.95:
                contra.append(((0, round(s, 1), -v["distance_m"]), v))   # the name exactly, another street number
            continue
        if s == WEAK_PREFIX and not same:
            weak.append(v)
            continue
        if s < MATCH_MIN and not (same and (s >= MATCH_MIN_WITH_ADDR or any(
                _shared_word(n, v["name"]) and not _own_words(n, v["name"]) for n in names))):
            continue        # (a shared word at one address is not enough when each name has a word of its own:
            #                 "Little Finch" is not "Olive & Finch"; sister venues stay separate)
        rank = (1 if same else 0, round(s, 1), -v["distance_m"])
        passed.append((rank, v))
        if best is None or rank > best[0]:
            best = (rank, v)
    if best is None and contra:
        # Only same-named venues whose street number differs from the given one. When the given address can be
        # placed (geocoder, else the numbered venues on that street) and lands within 250 m of one of them, the
        # agent's number or the map's is slightly off: that venue. When it lands elsewhere, the address is a branch
        # the map lacks and step 2 makes it. When it cannot be placed at all, the same-named venue is taken rather
        # than dropping the deal (several apart: the nearest to the search centre).
        cl = [v for _, v in contra]
        pt = _geocode_address(addr, lat, lon, radius_m + 400) or _interpolate_address(addr, lat, lon, radius_m + 400)
        if pt:
            near_ = min(cl, key=lambda v: store.haversine_m(pt[0], pt[1], v["lat"], v["lon"]))
            if store.haversine_m(pt[0], pt[1], near_["lat"], near_["lon"]) <= 250:
                return _canonical([v for v in cl if store.haversine_m(near_["lat"], near_["lon"], v["lat"], v["lon"]) <= TWIN_M])
        else:
            passed, best = contra, max(contra, key=lambda x: x[0])
    if best and want and best[0][0] == 0:
        # Branches: several same-named venues apart from each other, none with a matching address on the map
        # (La Puerta in the Gaslamp and in Mission Hills). The deal belongs to the branch at the given address,
        # not to whichever is nearest the search centre.
        b0 = best[1]
        rivals = [v for r, v in passed + contra if r[1] >= best[0][1] - 0.1 and
                  store.haversine_m(b0["lat"], b0["lon"], v["lat"], v["lon"]) > TWIN_M]
        if rivals:
            pt = _geocode_address(addr, lat, lon, radius_m + 400) or _interpolate_address(addr, lat, lon, radius_m + 400)
            if pt:
                near_ = min([b0] + rivals, key=lambda v: store.haversine_m(pt[0], pt[1], v["lat"], v["lon"]))
                best = (best[0], near_)
    if best:
        b = best[1]
        twins = [v for r, v in passed if r[1] >= best[0][1] - 0.1 and
                 store.haversine_m(b["lat"], b["lon"], v["lat"], v["lon"]) <= TWIN_M and
                 _same_addr(_addr_key(b.get("addr")), _addr_key(v.get("addr"))) is not False]
        # the same business under another name: same website host, within SAME_SITE_M (an agent-made venue beside the
        # map's own entry, "The Harp Irish Pub & Grill" 9 m from "The Harp")
        host = _site_host(b.get("website"))
        if host:
            ids = {v["venue_id"] for v in twins}
            twins += [v for v in nearby(b["lat"], b["lon"], SAME_SITE_M)
                      if v["venue_id"] not in ids and v["venue_id"] != b["venue_id"] and _site_host(v.get("website")) == host
                      and _same_addr(_addr_key(b.get("addr")), _addr_key(v.get("addr"))) is not False]
            twins = [{**v, "distance_m": round(store.haversine_m(lat, lon, v["lat"], v["lon"]))} for v in twins]
        if not any(v["venue_id"] == b["venue_id"] for v in twins):
            twins.append(b)
        return _canonical(twins)
    if weak and all(store.haversine_m(weak[0]["lat"], weak[0]["lon"], v["lat"], v["lon"]) <= TWIN_M for v in weak):
        return _canonical(weak)
    if not want:
        return None

    con = store.connect()
    vid = _agent_id(name, addr)
    r = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
    if r:
        return {**dict(r), "distance_m": round(store.haversine_m(lat, lon, r["lat"], r["lon"]))}
    pt = _geocode_address(addr, lat, lon, radius_m + 400)
    exact = pt is not None
    if not pt:      # the geocoder does not know the house number: place it from the numbered venues on that street
        pt = _interpolate_address(addr, lat, lon, radius_m + 400)
    if not pt or store.haversine_m(lat, lon, *pt) > radius_m + 400 or not _scope.in_us(*pt):
        return None                                   # (2026-11-27) never a venue outside the US
    for v in nearby(pt[0], pt[1], 60 if exact else 120):   # the address is an OSM venue under a looser spelling
        if max(name_score(n, v["name"]) for n in names) >= 0.7 or \
                _brands._ratio(_brands.norm_name(name), v["norm_name"] or "") >= 0.8:
            return {**v, "distance_m": round(store.haversine_m(lat, lon, v["lat"], v["lon"]))}
    row = {"venue_id": vid, "name": name.strip()[:200], "norm_name": _brands.norm_name(name),
           "brand_key": brand_key_for(name), "amenity": None, "cuisine": None, "lat": pt[0], "lon": pt[1],
           "cell": store.cell_of(*pt), "website": None, "opening_hours": None, "addr": addr.strip()[:200],
           "source": "agent", "fetched_at": store.now_iso()}
    with con:
        con.execute(_INSERT.replace("INSERT OR REPLACE", "INSERT OR IGNORE"), [row[c] for c in _COLS])
        store.set_h3(con, [vid])
        if row["brand_key"]:
            _upsert_brands(con, {row["brand_key"]: None})
    return {**row, "distance_m": round(store.haversine_m(lat, lon, *pt))}


SAME_SITE_MERGE_M = 80           # merge_duplicate_venues: same website this close, one name the other's leading words


_NAME_ABBR = {"street": "st", "saint": "st", "avenue": "ave", "av": "ave", "boulevard": "blvd", "road": "rd", "drive": "dr",
              "mount": "mt", "fort": "ft", "north": "n", "south": "s", "east": "e", "west": "w", "company": "co",
              "brothers": "bros", "number": "no", "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th",
              "fifth": "5th", "sixth": "6th", "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th",
              "eleventh": "11th", "twelfth": "12th", "and": "", "the": ""}


def name_key(name: str | None) -> str:
    """A venue name with abbreviations folded, for telling one business mapped twice: "11th St. Bar" and "11th
    Street Bar", "Phebe's Tavern" and "Phebes", "St. Mazie" and "Saint Mazie" give the same key."""
    core = _brands.core_name(name) or _brands.norm_name(name)
    toks = [_NAME_ABBR.get(w, w) for w in re.findall(r"[a-z0-9]+", core.lower().replace("'", "").replace("\u2019", ""))]
    return "".join(_stem(t) for t in toks if t)


def _leading_name(a: str | None, b: str | None) -> bool:
    """One name is the other's leading words (punctuation aside): "Eureka" / "Eureka! Austin", "The Whiskey" / "The
    Whiskey on Grand". Names with a word of their own each ("Park Street Cantina" / "Park Street Tavern") are not."""
    ta = [w for w in re.findall(r"[a-z0-9]+", (a or "").lower().replace("'", "")) if w != "the"]
    tb = [w for w in re.findall(r"[a-z0-9]+", (b or "").lower().replace("'", "")) if w != "the"]
    if not ta or not tb or len("".join(ta)) < 3 or len("".join(tb)) < 3:
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return all(_tok_same(x, y) for x, y in zip(short, long_))


def _name_words(name: str | None) -> list[str]:
    """The words of a name with accents, apostrophes, plurals and abbreviations folded ("Phebe's" -> "phebe")."""
    words = _fold_name(re.sub("['\u2019]", "", name or "")).split()
    return [w for w in (_stem(_NAME_ABBR.get(w, w)) for w in words) if w]


def same_place(con, a: dict, b: dict) -> bool:
    """(2026-12-22, docs/DECISIONS.md "One place, two map records") Two venue records are one place, for showing it once.
    Stricter than merge_duplicate_venues, which rewrites rows. All of:
      - no conflict: not two street addresses, two units at one address, or two pages of one site
      - a link: the same website host or the same street address. For a chain's branches only the address counts
      - the same name within TWIN_M; or the same website and one name the other's first words within SAME_SITE_M, where
        the words left over only say what kind of place it is or where ("Lido" / "Lido Harlem", not "X" / "X Annex")
    Sister bars with a word of their own each ("Juniper Bar" / "Juniper Cafe") stay apart. Reads only."""
    from . import chain_offers, fsq, layers
    d = store.haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
    wa, wb = _name_words(a["name"]), _name_words(b["name"])
    short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    equal = "".join(wa) == "".join(wb)
    if len("".join(short)) < 3 or d > (TWIN_M if equal else SAME_SITE_M) or not (equal or long_[:len(short)] == short):
        return False
    addr = _same_addr(_addr_key(a.get("addr")), _addr_key(b.get("addr")))
    ua, ub = ((fsq.addr_key(v.get("addr")) or (None, None))[1] for v in (a, b))
    if addr is False or (ua and ub and ua != ub):
        return False
    host = _site_host(a.get("website"))
    site = bool(host) and host == _site_host(b.get("website"))
    if not addr:
        pa, pb = (urllib.parse.urlparse(v.get("website") or "").path.strip("/").lower() for v in (a, b))
        if not site or (pa and pb and pa != pb) or chain_offers.is_branch(a) or chain_offers.is_branch(b):
            return False
    if equal:
        return True
    left = {w for w in long_[len(short):] if w not in _DESCRIPTIVE}
    return site and (not left or left <= layers.place_words(con, (a["lat"], a["lon"], a["lat"], a["lon"])))


def one_place(con, venues: list[dict]) -> dict[str, dict]:
    """{venue_id: the record that stands for it} for the records of `venues` that are another's place (same_place). The
    map's own entry stands first, then the one with an address, then the lowest id; every other record is compared
    with that one, never with a third, so near places do not chain together. Reads only."""
    order = sorted(venues, key=lambda v: (v["venue_id"].split("/")[0] not in ("node", "way", "relation"),
                                          not v.get("addr"), v["venue_id"]))
    kept: dict[tuple, list[dict]] = {}
    out: dict[str, dict] = {}
    step = TWIN_M / 111_000
    for v in order:
        # one name starts the other, so their first letters agree; a longitude step is shorter: twice the reach
        k, y, x = "".join(_name_words(v["name"]))[:3], int(v["lat"] // step), int(v["lon"] // step)
        for u in (u for i in (-1, 0, 1) for j in (-2, -1, 0, 1, 2) for u in kept.get((k, y + i, x + j), ())):
            if same_place(con, u, v):
                out[v["venue_id"]] = u
                break
        else:
            kept.setdefault((k, y, x), []).append(v)
    return out


def merge_duplicate_venues(dry_run: bool = False, within_m: float = 60.0) -> dict:
    """One business mapped twice (the same normalized name within `within_m`, or within 250 m at the same street
    address, or within 150 m with the same website: an OSM node and its building, an agent-made venue geocoded a
    little way from the map's own entry): every deal moves to one canonical entry (_canonical: the one that
    already has deals, then the OSM one, with an address, a website, the lowest id) and an agent-made duplicate row
    is deleted (OSM duplicates stay on the map; they just hold no deals). Only venues that have deals, or were made
    by an agent, are looked at. Returns {"groups", "venues_merged", "deals_moved", "examples"}."""
    con = store.connect()
    seeds = [dict(r) for r in con.execute(
        "SELECT * FROM venues WHERE source='agent' OR venue_id IN (SELECT DISTINCT venue_id FROM deals WHERE venue_id IS NOT NULL)")]
    done: set[str] = set()
    out = {"groups": 0, "venues_merged": 0, "deals_moved": 0, "examples": []}
    for v in seeds:
        if v["venue_id"] in done:
            continue
        core = name_key(v["name"])
        if len(core) < 3:
            continue
        vk, vh = _addr_key(v.get("addr")), _site_host(v.get("website"))
        group = [x for x in nearby(v["lat"], v["lon"], 250)
                 if _same_addr(vk, _addr_key(x.get("addr"))) is not False and
                 ((name_key(x["name"]) == core and
                   (x["distance_m"] <= within_m or _same_addr(vk, _addr_key(x.get("addr"))) is True or
                    (vh and _site_host(x.get("website")) == vh and x["distance_m"] <= 150))) or
                  # one business under two names: the same website, next door, one name the other's leading words
                  # ("The Whiskey" / "The Whiskey on Grand", "Fools Gold" / "Fools Gold NYC", "Eureka" / "Eureka!
                  # Austin": each was served twice)
                  (vh and _site_host(x.get("website")) == vh and x["distance_m"] <= SAME_SITE_MERGE_M and
                   _leading_name(v["name"], x["name"])))]
        if len(group) < 2:
            continue
        n_deals = {x["venue_id"]: con.execute("SELECT COUNT(*) FROM deals WHERE venue_id=?", (x["venue_id"],)).fetchone()[0]
                   for x in group}
        keep = min(group, key=lambda x: (0 if x.get("source") == "osm" else 1,
                                         0 if x["venue_id"].split("/")[0] in ("node", "way", "relation") else 1,
                                         0 if n_deals[x["venue_id"]] else 1,
                                         0 if x.get("addr") else 1, 0 if x.get("website") else 1, x["venue_id"]))
        losers = [x for x in group if x["venue_id"] != keep["venue_id"]]
        done.update(x["venue_id"] for x in group)
        moved = 0
        for x in losers:
            n = con.execute("SELECT COUNT(*) FROM deals WHERE venue_id=?", (x["venue_id"],)).fetchone()[0]
            moved += n
            if not dry_run:
                ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE venue_id=?", (x["venue_id"],))]
                con.execute("UPDATE deals SET venue_id=? WHERE venue_id=?", (keep["venue_id"], x["venue_id"]))
                from . import dishes
                dishes.relink(con, ids)          # another venue: another name skipped, another brand
                if x.get("source") == "agent":
                    con.execute("DELETE FROM venues WHERE venue_id=?", (x["venue_id"],))
                if not keep.get("website") and x.get("website"):
                    con.execute("UPDATE venues SET website=? WHERE venue_id=? AND (website IS NULL OR website='')",
                                (x["website"], keep["venue_id"]))
        if moved or any(x.get("source") == "agent" for x in losers):
            out["groups"] += 1
            out["venues_merged"] += len(losers)
            out["deals_moved"] += moved
            if len(out["examples"]) < 12:
                out["examples"].append(f"{keep['name']} ({keep['venue_id']}) <- " + ", ".join(
                    f"{x['name']} ({x['venue_id']}, {x['distance_m']} m)" for x in losers))
    # A venue that is not on the map itself (made from a geocoded address: 'agent/...', or the October seed's
    # 'geo/...') and sits far from a map entry of the same name at the same street number and street: the geocoder
    # put the address on a namesake street (Maison Harlem, 341 St Nicholas Avenue in West Harlem, was also placed on
    # St Nicholas Avenue in Bushwick and led the list there). Its deals move to the map's entry and the row goes.
    out["misplaced"] = 0
    for v in seeds:
        if v["venue_id"] in done or v["venue_id"].split("/")[0] not in ("geo", "agent"):
            continue
        vk, core = _addr_key(v.get("addr")), name_key(v["name"])
        if not vk or len(core) < 3:
            continue
        twins = []
        for x in con.execute("SELECT * FROM venues WHERE norm_name=? AND venue_id != ?", (v.get("norm_name"), v["venue_id"])):
            x = dict(x)
            dist = store.haversine_m(v["lat"], v["lon"], x["lat"], x["lon"])
            if x["venue_id"].split("/")[0] in ("node", "way", "relation") and 250 < dist <= 60_000 and \
                    _same_addr(vk, _addr_key(x.get("addr"))) is True and \
                    (not _site_host(v.get("website")) or not _site_host(x.get("website")) or
                     _site_host(v.get("website")) == _site_host(x.get("website"))):
                twins.append((dist, x))
        if len(twins) != 1:
            continue
        dist, keep = twins[0]
        n = con.execute("SELECT COUNT(*) FROM deals WHERE venue_id=?", (v["venue_id"],)).fetchone()[0]
        out["misplaced"] += 1
        out["deals_moved"] += n
        if len(out["examples"]) < 30:
            out["examples"].append(f"misplaced: {v['name']} ({v['venue_id']}, {v.get('addr')}) -> {keep['venue_id']} {round(dist)} m away, {n} deals")
        if not dry_run:
            ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE venue_id=?", (v["venue_id"],))]
            con.execute("UPDATE deals SET venue_id=? WHERE venue_id=?", (keep["venue_id"], v["venue_id"]))
            con.execute("DELETE FROM venues WHERE venue_id=?", (v["venue_id"],))
            from . import dishes
            dishes.relink(con, ids)
    if not dry_run:
        con.commit()
    return out


# --------------------------------------------------------------------------- opening hours from the venue's own site
# OpenStreetMap carries opening hours for about 60% of the venues that hold deals (measured 2026-11-09: 870 of
# 1,441); for the rest a deal with no hours of its own was served "on now" while the venue was shut. The site sweep
# already reads each venue's own pages, so the hours come from there: schema.org JSON-LD (openingHoursSpecification /
# openingHours), else the visible hours block ("Monday - Friday 11am - 10pm", "Closed Tuesdays"). They are written to
# venues.opening_hours in OSM opening_hours syntax (serving parses nothing new) and marked in meta
# 'hours:<venue_id>' = {"src": "site", "url", "at"} so a tile refresh that still has no hours keeps them
# (_keep_known_websites). Where the map has hours too and the page disagrees by more than an hour or a closed day,
# the page's hours are stored and the map's kept in the mark ("osm"); hours that agree stay the map's. Only facts are
# kept (days and clock times), no text.
HOURS_META = "hours:"
_OSM_DAY = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
_HD = r"(?:mon|tues?|wed(?:nes|s)?|thu(?:rs?)?|thrs|fri|sat(?:ur)?|sun)(?:days?)?\.?"
_HD_IDX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "thr": 3, "fri": 4, "sat": 5, "sun": 6}
_HSEP = r"\s*(?:-|–|—|~|to|thru|through|until|till?)\s*"
_HDSEP = r"\s*(?:\|\s*)?(?:-|\u2013|\u2014|~|to|thru|through|,|&|and|/|\+)\s*(?:\|\s*)?"   # ("monday - | friday": one range over two cells)
_HDSPEC = (rf"(?:{_HD}(?:{_HDSEP}{_HD})*|daily|every\s?day|7 days(?: a week)?|"
           rf"weekdays|weekends|seven days(?: a week)?)")
# (2026-12-01) a bare "a" / "p" is a meridiem only when written against the number ("11a - 4p"), not the next word
# ("sunday 10am-2:30 / 4-8:30 a concept by ...": not 8:30am)
_HT = r"(?:\d{1,2}(?:[:.]\d{2})?(?:\s?(?:a\.?m\.?|p\.?m\.?)|[ap])?(?![\w$%])|noon|midnight|12 noon)"
_HRANGE = rf"{_HT}{_HSEP}(?:{_HT}|close|closing|late)"
# (2026-12-01) a split shift written with a middle dot or bullet: "11:00 am - 3:00 pm · 5:00 pm - 9:00 pm"
_HVAL = rf"(?:closed|{_HRANGE}(?:\s*(?:,|&|and|/|\||·|•|;)\s*{_HRANGE})?)"
# (2026-12-01: not "black friday 11am-2am" or "good friday ...", a holiday's hours)
_HRULE = re.compile(rf"(?<![a-z])(?<!black )(?<!good )({_HDSPEC})\s*[:|,-]?\s*(?::\s*\|\s*)?(?:from\s|open\s)?"
                    rf"({_HVAL})", re.I)
_HCLOSED = re.compile(rf"\bclosed\s+(?:on\s+|every\s+)?({_HD}(?:{_HSEP}{_HD}|(?:\s*(?:,|&|and|/)\s*{_HD})+)?)", re.I)
_HRANGE_C = re.compile(rf"({_HT}){_HSEP}({_HT}|close|closing|late)", re.I)
_HLABEL_SKIP = re.compile(r"h[ao]ppy|\$\s?\d|\d\s?%|brunch|kitchen|deliver|take-?out|pick-?up|carry-?out|late[- ]night|"
                          r"(?<!restaurant & )(?<!restaurant and )bar hours|special|"
                          r"breakfast|live music|trivia|karaoke|oyster|tasting|drive[- ]?thru|curbside|catering|"
                          r"cocktail hour|social hour|golden hour|wine hour|aperitivo|offer valid|"
                          r"valid (?:at|on|for|only|through|until)|lunch club|"
                          r"phone (?:operating )?hours|office hours", re.I)      # (review of #100: Telefèric's phone line)
# (2026-12-01) a holiday's or a date's own hours between two rules ("sunday 9:30am - 2am thanksgiving 10am-2am"):
# not a weekday the block failed to read
_HOLIDAY_LINE = re.compile(r"\b(?:thanksgiving|christmas|new year|holiday|easter|memorial|labor day|independence|"
                           r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d)", re.I)
# (2026-12-01) an offer's label written after its schedule: "every tuesday - sunday | 4pm to 6pm happy hour"
# (not the next block's heading: "... sat: 11am - 10pm happy hour mon - fri: 2pm - 7pm")
_HLABEL_AFTER = re.compile(rf"[\s|:,.\-]*(?:h[ao]ppy|social|golden|cocktail|reverse)\s*h(?:ou)?rs?\b"
                           rf"(?![\s|:,.\-]*(?:{_HD}|\d|daily|every|weekdays|weekends|noon))", re.I)
# (2026-12-01) a meal block headed with "hours" too ("hours dinner mon - thur ...", "dinner hours"): joined with the
# other meal blocks (Kome Nori's weekend brunch), not taken alone as the day
_HLABEL_MEAL_HOURS = re.compile(r"\b(?:lunch|dinner|supper|brunch)\s+hours\b|"
                                r"\bhours\s*:?\s*(?:lunch|dinner|supper|brunch)\b", re.I)
_HLABEL_MEAL = re.compile(r"\blunch\b|\bdinner\b|\bsupper\b|\bbrunch\b", re.I)
_HLABEL_SKIP_HEAD = re.compile(_HLABEL_SKIP.pattern.replace("brunch|", ""), re.I)   # a block HEADED brunch is a meal block
_H_ADDR = re.compile(r"(?<![\d$.:])(\d{1,5})[a-z]? (?:[nsew]\.? )?(?:broadway|[a-z0-9.' ]{2,28}?\b(?:street|st|avenue|ave|blvd|"
                     r"boulevard|road|rd|broadway|place|pl|drive|dr|way|lane|ln|highway|hwy|parkway|pkwy|square|sq|mall))\b", re.I)
_HLABEL_OPEN = re.compile(r"\bhours\b|\bopen\b|\bvisit\b|\bfind us\b", re.I)
_LDJSON = re.compile(r"<script[^>]+type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_BLOCK_END = re.compile(r"<br\s*/?>|</(?:p|div|li|tr|h[1-6]|dt|dd|section|span|td|th|strong|b|a)\s*>", re.I)


_DAY_STOP = re.compile(r"days?\.\s*$", re.I)       # a day written out and a full stop: a sentence's end, no abbreviation


def closed_rule(text: str, m) -> bool:
    """(2026-12-01, review of #98) Is this "closed <day>" match a weekday the venue is closed on? Not when the "closed"
    is the value of the day named just before it ("tuesday closed wednesday 3 p.m. - 9 p.m.": Tuesday is closed, not
    Wednesday), and not when the day named after it has hours of its own ("closed tuesday 11:00 am - 3:00 pm"). An
    hours list read one way gave the next day "closed" on 4 of 40 venues in the final review of #98. Pure."""
    before = text[max(0, m.start() - 30):m.start()]
    if _DAY_STOP.search(before):
        return True                                      # "9pm on sundays. closed mondays": the next sentence
    if re.search(rf"(?<![a-z]){_HD}\s*[:|\-]?\s*$", before, re.I):
        return False
    after = text[m.end(1):m.end(1) + 16]
    return not re.match(rf"\s*[:|\-]?\s*(?:from\s+|open\s+)?(?:\d|noon\b|midnight\b)", after, re.I)


def day_closed_rule(text: str, m) -> bool:
    """(review of #100) Is this "<day> closed" match (group 1 the days) a weekday the venue is closed on? Not when the
    days are the tail of a clock time before them and "closed" is followed by another day with no hours of its own:
    "kitchen 'til 9pm sun-thurs, 10pm fri-sat closed monday" (Table, Donkey and Stick) read Friday and Saturday closed.
    Which day the "closed" belongs to is then unclear: neither is written closed (closed_rule declines "closed monday"
    there too, the day before it being named). Pure."""
    if _DAY_STOP.search(m.group(1)):
        return False                                     # "on sundays. closed mondays"
    # the days follow a clock time written with am / pm ("10pm fri-sat"; not a phone number's "0868 tuesday closed")
    if not re.search(r"\d(?::\d\d)?\s?(?:[ap]\.?m\.?|[ap])\s*,?\s*$", text[max(0, m.start(1) - 14):m.start(1)], re.I):
        return True
    nxt = re.match(rf"\s*[:|\-]?\s*({_HD}(?:{_HDSEP}{_HD})?)(?![a-z])(.{{0,20}})", text[m.end():m.end() + 60], re.I | re.S)
    if nxt and set(_h_days(m.group(1))) <= set(_h_days(nxt.group(1))):
        return True                                      # "tuesday closed tuesday and wednesday": one statement
    # the day after has hours or a "closed" of its own ("monday: closed tuesday-thursday : 3pm - 11pm", "tue closed wed
    # food 5pm-10pm", "sunday closed monday closed"): two rules, and this "closed" is the day before's
    return not (nxt and not re.search(r"\d|\bnoon\b|\bmidnight\b|\bclosed\b", nxt.group(2), re.I))


def _h_days(spec: str) -> list[int]:
    s = spec.lower()
    if re.match(r"daily|every|7 days|seven", s):
        return list(range(7))
    if s.startswith("weekdays"):
        return [0, 1, 2, 3, 4]
    if s.startswith("weekends"):
        return [5, 6]
    out: list[int] = []
    prev_end = 0
    for m in re.finditer(r"mon|tue|wed|thu|thr|fri|sat|sun", s):
        d = _HD_IDX[m.group(0)]
        between = s[prev_end:m.start()]
        if out and re.search(r"-|~|\bto\b|thru|through", between) and not re.search(r",|&|\band\b|/|\+", between):
            a = out[-1]
            out += [(a + i) % 7 for i in range(1, ((d - a) % 7) + 1)]
        else:
            out.append(d)
        prev_end = m.end()
    return list(dict.fromkeys(out))


def _h_time(t: str) -> tuple[int | None, str | None]:
    """(minutes | None, meridiem 'a' | 'p' | None) of one clock word."""
    t = t.strip().lower().replace(".", ":" if re.match(r"^\d{1,2}\.\d{2}", t.strip()) else "")
    if "noon" in t:
        return 720, "p"
    if t == "midnight":
        return 0, "a"
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s?([ap])?m?$", t.replace(" ", ""))
    if not m:
        return None, None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if mi > 59 or h > 24 or (ap and h > 12):
        return None, None
    if ap == "p" and h < 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return (h % 24) * 60 + mi, ap or ("x" if h > 12 else None)


def _h_span(a: str, b: str) -> str | None:
    """One opening span in OSM form ('11:00-22:00', '17:00-02:00', '17:00+'). A side with no am/pm is read the way
    that gives a believable opening span (four hours or more): '11-10pm' is 11am, '5-10pm' is 5pm, '11-2am' 11am."""
    ta, apa = _h_time(a)
    if ta is None:
        return None
    if re.match(r"clos|late", b.strip().lower()):
        if apa is None:
            ta = ta + 720 if ta < 720 and ta // 60 < 11 and ta // 60 >= 1 and ta // 60 <= 9 else ta
        return f"{ta // 60:02d}:{ta % 60:02d}+"
    tb, apb = _h_time(b)
    if tb is None:
        return None
    if apa is None and apb in ("a", "p") and ta < 720:
        # (2026-12-01) "5 - 6.30 pm": read in the end's meridiem it is a short span (a happy hour, not a day's
        # opening); the other reading (5am - 6:30pm) is a guess. Unknown, never the 13-hour guess.
        x = ta + (720 if apb == "p" and ta != 0 else 0)
        if x < tb and tb - x < 240:
            return None
    opts = []
    for x in ([ta] if apa else [ta % 720, ta % 720 + 720]):
        for y in ([tb] if apb else [tb % 720, tb % 720 + 720]):
            dur = (y - x) % 1440
            if apa and apb and apa != "x" and apb != "x":
                if dur >= 60:                            # both sides written out: taken as written
                    opts.append((0, 0, x, y))
                continue
            # (2026-12-01) the SHORTEST believable reading, not the longest: "5-9" is 5pm-9pm (not 5pm-9am), "11am - 3"
            # is 11am-3pm (not 3am); "11-10pm" is still 11am, "5-10pm" 5pm, "11-2am" 11am. A wrong guess may only
            # take an "on" away.
            # (review of #100) and never a guess longer than 18 hours ("5 - 1pm" was 5pm-1pm, 20 hours: a bakery's
            # 5am-1pm), nor one whose unwritten end falls between 4am and 10am the next morning ("daily 3-5:30", a
            # happy hour, was 3pm-5:30am)
            if dur > 1080 or (apb is None and x + dur > 1440 and 240 < (x + dur) % 1440 < 600):
                continue
            if dur >= 240 and not (apa is None and x < 300) and not (apa is None and apb is None and x < 420):
                opts.append((0 if 360 <= x <= 1080 else 1, dur, x, y))
    if not opts:
        return None
    _, _, x, y = min(opts)
    return f"{x // 60:02d}:{x % 60:02d}-{(y % 1440) // 60:02d}:{y % 60:02d}"


def _h_overlap(x: str, y: str) -> bool:
    def mm(sp):
        m = re.match(r"^(\d{2}):(\d{2})(?:-(\d{2}):(\d{2})|\+)$", sp)
        if not m:
            return None
        a_ = int(m.group(1)) * 60 + int(m.group(2))
        b_ = a_ + 240 if m.group(3) is None else int(m.group(3)) * 60 + int(m.group(4))
        return a_, b_ if b_ > a_ else b_ + 1440
    p, q = mm(x), mm(y)
    return bool(p and q and min(p[1], q[1]) - max(p[0], q[0]) > 0)


def _h_build(days: dict[int, list[str] | None]) -> str | None:
    """{weekday: [spans] | None (closed)} -> an OSM opening_hours string every day of which is stated (a day the
    source does not name is written 'off': a block that lists Wed-Sun means closed Mon-Tue). None when fewer than
    three days are open or a span is unbelievable."""
    open_days = [d for d, v in days.items() if v]
    if len(open_days) < 3:
        return None
    # "4:30pm to 12pm" for an evening venue means midnight (Dragonfly: stored 16:30-12:00, read as open until noon)
    days = {d: ([re.sub(r"^((?:1[5-9]|2\d):\d\d)-12:00$", r"\1-00:00", x) for x in v] if v else v) for d, v in days.items()}
    def merged(spans: list[str]) -> list[str]:
        # overlapping or touching spans of one day are one span ("11:00-16:00,11:00-23:00": brunch inside the day)
        mm = []
        for x in spans:
            m = re.match(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$", x)
            if not m:
                return spans
            a_ = int(m.group(1)) * 60 + int(m.group(2))
            b_ = int(m.group(3)) * 60 + int(m.group(4))
            mm.append([a_, b_ if b_ > a_ else b_ + 1440])
        mm.sort()
        out_ = [mm[0]]
        for a_, b_ in mm[1:]:
            if a_ <= out_[-1][1]:
                out_[-1][1] = max(out_[-1][1], b_)
            else:
                out_.append([a_, b_])
        return [f"{a_ // 60:02d}:{a_ % 60:02d}-{(b_ % 1440) // 60:02d}:{b_ % 60:02d}" for a_, b_ in out_]

    days = {d: (merged(list(v)) if v else v) for d, v in days.items()}
    vals = {d: ",".join(days[d]) if days.get(d) else "off" for d in range(7)}
    parts, i = [], 0
    while i < 7:
        j = i
        while j + 1 < 7 and vals[j + 1] == vals[i]:
            j += 1
        parts.append((f"{_OSM_DAY[i]}-{_OSM_DAY[j]}" if j > i else _OSM_DAY[i]) + " " + vals[i])
        i = j + 1
    return "; ".join(parts)


def _ld_objects(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _ld_objects(v)
    elif isinstance(node, list):
        for v in node:
            yield from _ld_objects(v)


def _hours_from_ld(raw: str, addr: str | None = None) -> str | None:
    """schema.org hours from JSON-LD. With several businesses on the page (a group's locations) only the one whose
    streetAddress carries this venue's street number is used; no number to match on, none is."""
    found: list[tuple[str, str]] = []
    for blob in _LDJSON.findall(raw or "")[:12]:
        try:
            data = json.loads(blob.strip())
        except ValueError:
            continue
        for o in _ld_objects(data):
            days: dict[int, list[str] | None] = {}
            spec = o.get("openingHoursSpecification")
            if isinstance(spec, dict):
                spec = [spec]
            for s in spec if isinstance(spec, list) else []:
                if not isinstance(s, dict) or s.get("validFrom") or s.get("validThrough"):
                    continue                             # dated exceptions (holidays) are not the weekly rule
                dows = s.get("dayOfWeek")
                dows = [dows] if isinstance(dows, str) else dows if isinstance(dows, list) else []
                op, cl = str(s.get("opens") or ""), str(s.get("closes") or "")
                mo, mc = re.match(r"^(\d{1,2}):(\d{2})", op), re.match(r"^(\d{1,2}):(\d{2})", cl)
                for dw in dows:
                    key = str(dw).rsplit("/", 1)[-1].lower()[:3]
                    if key not in _HD_IDX or not mo or not mc:
                        continue
                    span = f"{int(mo.group(1)) % 24:02d}:{mo.group(2)}-{int(mc.group(1)) % 24:02d}:{mc.group(2)}"
                    if span.split("-")[0] == span.split("-")[1]:
                        if span.startswith("00:00"):
                            continue                     # 00:00-00:00 is how builders write "closed"
                    days.setdefault(_HD_IDX[key], [])
                    if span not in days[_HD_IDX[key]]:
                        days[_HD_IDX[key]].append(span)
            oh = o.get("openingHours")
            if not days and oh:
                for line in ([oh] if isinstance(oh, str) else oh if isinstance(oh, list) else []):
                    for m in re.finditer(r"((?:Mo|Tu|We|Th|Fr|Sa|Su)(?:\s*[-,]\s*(?:Mo|Tu|We|Th|Fr|Sa|Su))*)\s+"
                                         r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", str(line)):
                        toks = re.findall(r"Mo|Tu|We|Th|Fr|Sa|Su|-", m.group(1))
                        ds: list[int] = []
                        for k, tk in enumerate(toks):
                            if tk == "-":
                                continue
                            i = _OSM_DAY.index(tk)
                            if k >= 2 and toks[k - 1] == "-" and ds:
                                a = ds[-1]
                                ds += [(a + n) % 7 for n in range(1, ((i - a) % 7) + 1)]
                            else:
                                ds.append(i)
                        h1, h2 = m.group(2), m.group(3)
                        span = f"{int(h1.split(':')[0]) % 24:02d}:{h1.split(':')[1]}-{int(h2.split(':')[0]) % 24:02d}:{h2.split(':')[1]}"
                        for d in ds:
                            days.setdefault(d, [])
                            if span not in days[d]:
                                days[d].append(span)
            built = _h_build({d: sorted(v) for d, v in days.items()}) if days else None
            if built:
                a = o.get("address")
                street = str(a.get("streetAddress") or "") if isinstance(a, dict) else str(a or "")
                found.append((built, street))
    if not found:
        return None
    if len({b for b, _ in found}) == 1:
        return found[0][0]
    k = _addr_key(addr)
    mine = {b for b, street in found if k and _addr_key(street) and _addr_key(street)[0] == k[0]}
    return mine.pop() if len(mine) == 1 else None


@lru_cache(maxsize=64)       # (2026-12-21) pure; the hours, the closure and the closed days of one page each ask for it
def _hours_text(raw: str) -> str:
    t = re.sub(r"<(script|style|noscript|svg)\b[^>]*>.*?</\1\s*>", " ", raw or "", flags=re.S | re.I)
    t = _BLOCK_END.sub(" | ", t)
    t = re.sub(r"<[^>]{0,2000}>", " ", t)
    import html as _html
    t = _html.unescape(t).replace(" ", " ").replace("–", "-").replace("—", "-").replace("’", "'")
    t = re.sub(r"\((?:noon|midnight)\)", " ", re.sub(r"\s+", " ", t), flags=re.I)
    t = re.sub(r"(\d\s?[ap]\.?m\.?)-ish\b", r"\1", t, flags=re.I)
    t = re.sub(r"(?<![\d:.$])(\d{1,2})([0-5]\d)\s?([ap]m)\b", r"\1:\2\3", t, flags=re.I)      # "530pm - 1030pm" (Hanoi House)
    # (2026-12-01) a day name a site builder split after its first letter ("t hursday: 4:00 pm - 12:00 am")
    t = re.sub(r"\b(m) (onday)\b|\b(t) (uesday|hursday)\b|\b(w) (ednesday)\b|\b(f) (riday)\b|\b(s) (aturday|unday)\b",
               lambda m: "".join(g for g in m.groups() if g), t, flags=re.I)
    # (review of #100) and an hour split after its first figure (Telefèric: "mon to thu 1 1:30 am to 09:15 pm")
    t = re.sub(r"(?<![\d:.$])1 ([0-2]:[0-5]\d\s?[ap]\.?m)", r"1\1", t, flags=re.I)
    return re.sub(r"(?:\s*\|\s*)+", " | ", t).lower()


def _hours_from_text(raw: str, addr: str | None = None) -> str | None:
    """The visible opening-hours block. Rules ("mon - thu | 11am - 9pm", "sunday: closed") that sit together form a
    block; blocks headed happy hour / brunch / kitchen / delivery are not opening hours; lunch and dinner blocks are
    joined. Two different unlabelled blocks (two locations on one page) give nothing."""
    text = _hours_text(raw)[:400_000]
    # "wednesday - monday (closed on tuesday) 11:30am - 9pm (last call)": the aside sits between the days and the
    # times; the days already say it (a day the block does not name is closed)
    text = re.sub(r"\(\s*(?:closed|last call|l\.c\.)[^)]{0,40}\)", " ", text)
    # (2026-12-01) a service named after its span: "tuesday-thursday 11am-2:30pm (lunch) 5-10pm (dinner)" is one day
    text = re.sub(r"\s*\(\s*(?:lunch|dinner|brunch|breakfast|supper)\s*\)", ",", text)
    k = _addr_key(addr)
    rules = []
    for m in _HRULE.finditer(text):
        rules.append((m.start(), m.end(), m.group(1), m.group(2)))
    if not rules:
        return None
    blocks: list[list[tuple]] = []
    for r in rules:
        gap_ = text[blocks[-1][-1][1]:r[0]] if blocks else ""
        if blocks and r[0] - blocks[-1][-1][1] <= 60 and not _HLABEL_SKIP.search(gap_) \
                and not _HLABEL_MEAL.search(gap_) and not _H_ADDR.search(gap_) and not re.search(r"\bhours\b", gap_):
            blocks[-1].append(r)
        else:
            blocks.append([r])
    plain, meals = [], []
    has_dinner = False
    partial_open: set[int] = set()
    for b in blocks:
        head = text[max(0, b[0][0] - 70):b[0][0]]
        # the block's label: the words before it on its own line, else the line above ("happy hour | mon - fri ...");
        # a price two lines up belongs to something else
        segs = [x.strip() for x in head[-60:].split("|")]
        tail_head = segs[-1] if len(segs[-1]) >= 4 else " ".join(segs[-2:])
        days: dict[int, list[str] | None] = {}
        ok = True
        for _, _, dspec, val in b:
            ds = _h_days(dspec)
            if not ds:
                ok = False
                break
            if val.strip().lower() == "closed":
                for d in ds:
                    days.setdefault(d, None)
                continue
            spans = [_h_span(x, y) for x, y in _HRANGE_C.findall(val)]
            if not spans or any(s is None for s in spans):
                ok = False
                break
            if any(_h_overlap(x, y) for i, x in enumerate(spans) for y in spans[i + 1:]):
                ok = False                               # "5pm to 9pm | 5pm to 10pm": columns of a table, not one day
                break
            for d in ds:
                cur = days.get(d) or []
                if any(_h_overlap(x, y) for x in cur for y in spans if x != y):
                    ok = False                           # one day, two overlapping spans: two blocks run together
                days[d] = cur + [s for s in spans if s not in cur]
        if not ok or not days:
            continue
        # (2026-12-01) a clock range between two rules that no rule read ("mon: closed t, w, th: 2pm - 12am fri: ..."):
        # days went unread inside the block, and a day the block does not name would be written as closed
        incomplete = any(_HRANGE_C.search(text[x[1]:y[0]]) and not _HOLIDAY_LINE.search(text[x[1]:y[0]])
                         for x, y in zip(b, b[1:]))
        # a day named right after the last rule that we could not read ("sat: noon-ish"): the block is incomplete,
        # and an unread day would be written as closed
        incomplete = incomplete or bool(re.match(rf"[\s|,;]*{_HD}(?![a-z])", text[b[-1][1]:b[-1][1] + 24], re.I))
        if _HLABEL_SKIP.search(text[b[0][0]:b[-1][1]]):
            continue                                     # prices or offer words inside the block: a deal's schedule
        if _HLABEL_AFTER.match(text[b[-1][1]:b[-1][1] + 30]):
            continue                                     # (2026-12-01) "tuesday - sunday | 4pm to 6pm happy hour"
        seg = text[max(0, b[0][0] - 120):b[-1][1] + 160]
        for m in _HCLOSED.finditer(seg):
            if not closed_rule(seg, m):
                continue
            for d in _h_days(m.group(1)):
                days[d] = None
        if _HLABEL_SKIP_HEAD.search(tail_head):
            continue
        # whose hours: a street address printed just before the block (a group's page lists each venue's address
        # and hours: Rondo's page gave it a sister restaurant's "monday - sunday 11am - 9pm")
        nums = [m.group(1) for m in _H_ADDR.finditer(text[max(0, b[0][0] - 220):b[0][0]])][-1:]      # the nearest one above
        mine = None if not nums or not k else (k[0] in nums)
        if incomplete:
            if mine is not False:            # never read itself, but its days are stated (see `elsewhere` below)
                partial_open.update(d for d, v in days.items() if v)
            continue
        if _HLABEL_MEAL.search(tail_head) and (_HLABEL_MEAL_HOURS.search(tail_head) or
                                               not re.search(r"\bhours\b", tail_head.replace("brunch hours", ""))):
            if mine is not False:
                meals.append(days)
                has_dinner = has_dinner or bool(re.search(r"\bdinner\b|\bsupper\b", tail_head))
        else:
            plain.append((days, bool(_HLABEL_OPEN.search(head)), mine))
    cands = []
    for i, (days, headed, mine) in enumerate(plain):
        # (2026-12-01) a day this block leaves out is written "off"; not when another hours block of the page (not
        # under another address) gives that day hours: the list was split in two ("tuesday 11am - 9pm wednesday 11am -
        # 9pm thursday holiday hours closed friday ..."), and the day is unknown, never closed
        elsewhere = partial_open | {d for j, (o, _h, m) in enumerate(plain) if j != i and m is not False
                                    for d, v in o.items() if v}
        if mine is not True and any(d not in days for d in elsewhere):
            partial_open.update(elsewhere)
            continue
        built = _h_build({d: (sorted(v) if v else None) for d, v in days.items()})
        if built:
            cands.append((built, headed, mine))
    own = list(dict.fromkeys(b for b, _, m in cands if m))
    if len(own) == 1:
        return own[0]                                    # the block under this venue's own address
    cands = [c for c in cands if c[2] is not False]      # never a block under another address
    uniq = list(dict.fromkeys(b for b, _, _ in cands))
    if len(uniq) == 1:
        return uniq[0]
    if len(uniq) > 1:
        headed = list(dict.fromkeys(b for b, h, _ in cands if h))
        return headed[0] if len(headed) == 1 else None
    # meal blocks stand in for opening hours only when dinner is among them: a brunch or lunch block alone is one
    # service, not the day (Brigade: "brunch thu to mon 10am-2pm" was stored as its hours; so were Amali's lunch
    # and brunch while its dinner line went unread)
    # (2026-12-01) not when an opening-hours block was there but could not be read whole: the meal blocks are then
    # services inside the day (The Smith: lunch and dinner menus beside "mon - thurs: 8am - 11pm ...")
    if meals and has_dinner and not partial_open:
        union: dict[int, list[str] | None] = {}
        for days in meals:
            for d, v in days.items():
                if v:
                    union[d] = sorted(set((union.get(d) or []) + v))
                else:
                    union.setdefault(d, None)
        return _h_build(union)
    return None


_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_MDATE = (r"(?:(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?\.?,?\s+)?"
          r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?")
_CLOSURE = re.compile(rf"\b(?:we (?:will be|are|\'ll be)|will be|we\'re|are|is)?\s*(?:temporarily )?closed\s+(?:for [a-z ]{{3,30}}\s+)?"
                      rf"(?:from\s+)?{_MDATE}\s*(?:-|through|thru|to|until|till)\s*(?:{_MDATE}|(\d{{1,2}})(?:st|nd|rd|th)?)", re.I)


def closure_from_page(raw: str, today: str) -> tuple[str, str, str] | None:
    """A temporary closure the venue's own page announces for a span of dates that has not ended ("We will be
    closed from Monday, November 9 through Sunday, November 16") -> (from, to, quote of at most 120 characters).
    Spans longer than 120 days are left alone. With no such span: a venue the page says is closed now, for the season
    or for repairs, until the return it gives (offer_checks.closed_until)."""
    from datetime import date
    try:
        t0 = date.fromisoformat(today[:10])
    except ValueError:
        return None
    text = _hours_text(raw)[:200_000]
    for m in _CLOSURE.finditer(text):
        m1, d1, m2, d2, d2b = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        try:
            a = date(t0.year, _MONTHS[m1[:3].lower()], int(d1))
            b = date(t0.year, _MONTHS[(m2 or m1)[:3].lower()], int(d2 or d2b))
        except (ValueError, KeyError, TypeError):
            continue
        if b < a:
            b = b.replace(year=b.year + 1)
        if b < t0 or (b - a).days > 120 or (a - t0).days > 60:
            continue
        wd = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+$", text[max(0, m.start(1) - 12):m.start(1)], re.I)
        if wd and wd.group(1).lower() != a.strftime("%a").lower():
            continue                                    # (2026-12-23) "monday, dec 23rd" is a notice of 2024
        return a.isoformat(), b.isoformat(), m.group(0).strip()[:120]
    from . import offer_checks
    c = offer_checks.closed_until(text, today)              # (2026-12-22) "closed for season! see you april 2027"
    return (t0.isoformat(), c[0], c[1][:120]) if c else None


def closed_days_from_page(raw: str) -> list[int]:
    """Weekdays the page says the venue is closed on ("Closed Tuesdays", "tuesday | closed"), when it gives no
    full hours block to carry them."""
    text = _hours_text(raw)[:400_000]
    out: set[int] = set()
    for m in _HCLOSED.finditer(text):
        if not closed_rule(text, m):
            continue                                     # "tuesday closed wednesday 3 pm - 9 pm": Wednesday is open
        if not re.search(r"\d", text[m.end():m.end() + 12]):       # "closed monday, november 9" is a date, not a weekday rule
            out.update(_h_days(m.group(1)))
    for m in re.finditer(rf"(?<![a-z])({_HD}(?:{_HDSEP}{_HD})?)\s*[:|-]?\s*(?:~[^~|]{{0,30}}~\s*)?-?closed\b", text, re.I):
        if not day_closed_rule(text, m):
            continue                                     # "10pm fri-sat closed monday": whose "closed" is unclear
        out.update(_h_days(m.group(1)))                  # "tuesday | closed", "mon-tues: closed", "monday | -closed-"
    return sorted(out) if 0 < len(out) <= 3 else []


def open_days_from_page(raw: str) -> set[int]:
    """(2026-12-22) Weekdays the page gives opening hours for anywhere, another place's on the same page included; a
    happy hour's, a kitchen's or another labelled service's (_HLABEL_SKIP) left out."""
    text, out = _hours_text(raw)[:400_000], set()
    for m in _HRULE.finditer(text):
        label = " ".join(text[max(0, m.start() - 60):m.start()].split("|")[-2:])
        if m.group(2) != "closed" and not _HLABEL_SKIP.search(label) and not _HLABEL_AFTER.match(text[m.end():m.end() + 30]):
            out.update(_h_days(m.group(1)))
    return out


def _hours_sane(spec: str | None) -> bool:
    """A believable week for a place to eat or drink: open 12 to 168 hours in all, every span two hours or longer,
    and open on Friday and on Saturday. (Of the first 346 specs read off venue pages, 17 had Friday or Saturday
    "off": lunch-service lines, a happy hour's Mon-Fri schedule, a block cut short. A venue wrongly shown as closed
    all weekend is worse than one with no hours.)"""
    if not spec:
        return False
    if re.search(r"(?:^|;\s*)(?:Fr|Sa|Fr-Sa|Fr-Su|Sa-Su|Th-Sa|Th-Su|We-Sa|We-Su|Tu-Sa|Tu-Su|Mo-Fr|Mo-Sa|Mo-Su|Tu-Fr|We-Fr|Th-Fr) off\b", spec):
        return False
    total = 0
    for rule in spec.split(";"):
        m = re.match(r"\s*((?:Mo|Tu|We|Th|Fr|Sa|Su)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?)\s+(.*)$", rule)
        if not m:
            return False
        a, _, b = m.group(1).partition("-")
        n = ((_OSM_DAY.index(b or a) - _OSM_DAY.index(a)) % 7) + 1
        if m.group(2).strip() == "off":
            continue
        for sp in m.group(2).split(","):
            mm = re.match(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$", sp.strip())
            if not mm:
                if re.match(r"^\d{2}:\d{2}\+$", sp.strip()):
                    total += 4 * 60 * n
                    continue
                return False
            x, y = int(mm.group(1)) * 60 + int(mm.group(2)), int(mm.group(3)) * 60 + int(mm.group(4))
            dur = (y - x) % 1440 or 1440
            if dur < 120:
                return False
            total += dur * n
    return 12 * 60 <= total <= 168 * 60


def hours_from_page(raw: str, addr: str | None = None) -> str | None:
    """A venue's opening hours as its own page states them, in OSM opening_hours syntax ("Mo-Th 11:00-22:00; Fr-Sa
    11:00-02:00; Su off"), or None when the page gives none we can read with confidence. JSON-LD first (it is the
    venue's own structured statement), then the visible hours block. Every day is stated in the result: closed
    days are 'off'."""
    return hours_read(raw, addr)[0]


def hours_read(raw: str, addr: str | None = None) -> tuple[str | None, bool | None]:
    """(spec, sure) for one page. A page can state its hours twice: JSON-LD and the visible block. Of 260 venue pages
    that gave both (2026-11-10), 78 disagreed by more than an hour or a closed day (a site builder's stale JSON-LD:
    Lost Lake's says 4pm-2am, its page 7am-midnight; a visible dinner block read as the whole day). `sure` is True
    when the two agree, None when the page states its hours once (nothing to check against), False when they
    disagree: the visible block is then returned (what a visitor reads) and the caller marks the hours doubtful."""
    try:
        ld, tx = _hours_from_ld(raw, addr), _hours_from_text(raw, addr)
    except Exception:  # noqa: BLE001 - a page we cannot read gives no hours, never an error
        return None, None
    ld, tx = (ld if _hours_sane(ld) else None), (tx if _hours_sane(tx) else None)
    if ld and tx:
        return (tx, True) if not hours_differ(ld, tx) else (tx, False)
    got = ld or tx
    if ld and not tx:
        # JSON-LD alone, and the page's own words call a weekday closed that it has open (Scuderie Italia: "mon:
        # closed" on the page, Monday 3-10pm in its JSON-LD): the words win for that day, and the read is not sure
        try:
            wk = _week(ld)
            shut = [d for d in closed_days_from_page(raw) if wk and wk[d]]
        except Exception:  # noqa: BLE001
            shut = []
        if shut and wk:
            days = {d: ([f"{a_ // 60:02d}:{a_ % 60:02d}-{(b_ % 1440) // 60:02d}:{b_ % 60:02d}" for a_, b_ in wk[d]] if wk[d] and d not in shut
                        else None) for d in range(7)}
            fixed = _h_build(days)
            if _hours_sane(fixed):
                return fixed, False
    return got, None


def _mark_src(con, venue_id: str) -> str | None:
    """'site' | 'site_doubt' | 'osm' from meta 'hours:<venue_id>', None when there is no mark."""
    m = con.execute("SELECT v FROM meta WHERE k=?", (HOURS_META + venue_id,)).fetchone()
    if not m:
        return None
    try:
        return str((json.loads(m["v"] if not isinstance(m, tuple) else m[0]) or {}).get("src") or "site")
    except (ValueError, TypeError):
        return "site"


def hours_mark(con, venue_id: str) -> dict:
    m = con.execute("SELECT v FROM meta WHERE k=?", (HOURS_META + venue_id,)).fetchone()
    try:
        return dict(json.loads(m[0])) if m else {}
    except (ValueError, TypeError):
        return {}


def set_hours_doubt(con, venue_id: str, why: str | None) -> bool:
    """Mark (why given) or clear (why None) doubt on a venue's stored hours in meta 'hours:<venue_id>'. Hours read
    off the site: src 'site' <-> 'site_doubt'; the map's hours: a mark {"src": "osm", "doubt": true, "why"} that is
    deleted when the doubt clears. Only doubts of the same family are cleared ('deal_window' by a deal check; a
    'sources' doubt set by set_site_hours stays). Returns True when the mark changed. Caller commits."""
    row = con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    if not row or not (row[0] or "").strip():
        return False
    info = hours_mark(con, venue_id)
    src = str(info.get("src") or ("site" if info else "osm"))
    if why:
        if info.get("doubt") and str(info.get("why") or "").split(":")[0] != why.split(":")[0]:
            return False                                  # already doubted for another reason: that one stands
        new = {**info, "src": "site_doubt" if src.startswith("site") else "osm", "doubt": True, "why": why[:120]}
        if new == info:
            return False
        new.setdefault("at", store.now_iso())
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + venue_id, json.dumps(new)))
        return True
    if not info.get("doubt") or not str(info.get("why") or "").startswith("deal_window"):
        return False
    if src.startswith("site"):
        info.pop("doubt", None), info.pop("why", None)
        info["src"] = "site"
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + venue_id, json.dumps(info)))
    elif info.get("agree"):
        info.pop("doubt", None), info.pop("why", None)
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + venue_id, json.dumps(info)))
    else:
        con.execute("DELETE FROM meta WHERE k=?", (HOURS_META + venue_id,))
    return True


def set_site_hours(con, venue_id: str, spec: str, url: str, sure: bool | None = None,
                   closed: list[int] | None = None) -> bool:
    """Store hours read from the venue's own page and mark them in meta 'hours:<venue_id>':
      {"src": "site", "url", "at"[, "osm": the map's value]}                  believed: serving may cut a deal's
            window to them. The page states them twice alike (`sure` True), or once and the map has none;
      {"src": "osm", "agree": "site", "url", "at", "said": the page's hours}   the page and the map agree (within an
            hour, same closed days): the map's string stays in venues.opening_hours (returns False), and the mark
            says the venue's own page backs it: as believable as src 'site';
      {"src": "site_doubt", "doubt": true, "why", ...}                        stored, not to be relied on: the
            page states its hours twice and differently (`sure` False, why 'page_statements_differ'), or once and
            the map's hours say otherwise by more than an hour or a closed day (why 'differs_from_map').
    Round 5 let any site read replace the map's hours (391 venues); the testers then saw windows cut by hours that
    were a sister venue's, a dinner block, or stale JSON-LD. Returns True when hours were written. Caller commits."""
    row = con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    if not row or not _hours_sane(spec):
        return False
    old = hours_mark(con, venue_id)
    had = (row["opening_hours"] or "").strip()
    osm = old.get("osm") if old else (had or None)
    if old and str(old.get("src") or "site") == "osm":
        osm = had or None
    info = {"src": "site", "url": url[:300], "at": store.now_iso()}
    # the same page gives other hours, both readings believed. Never the map's words: where page and map agreed, the mark's
    # `said`. (A better reader of ours on an unchanged page looks the same and is logged too.)
    before = had if old and str(old.get("src") or "site") == "site" else (old or {}).get("said")
    if before and not old.get("doubt") and old.get("url") == info["url"] and _week(before) != _week(spec) and \
            sure is not False and (sure or not osm or not hours_differ(str(osm), spec)):
        store.place_change(con, venue_id, "hours", before, spec, info["url"], info["at"], old.get("at"))
    if osm:
        info["osm"] = str(osm)[:300]
    if osm and not hours_differ(str(osm), spec):
        # the page and the map say the same: the map's string stays, with a mark that the venue's own page agrees
        mark = {"src": "osm", "agree": "site", "url": url[:300], "at": store.now_iso(), "said": spec}
        if closed:
            mark.update(closed=sorted({int(d) for d in closed if 0 <= int(d) <= 6}), closed_own=True)
        if had != str(osm):
            con.execute("UPDATE venues SET opening_hours=? WHERE venue_id=?", (str(osm), venue_id))
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + venue_id, json.dumps(mark)))
        return False
    if sure is False:
        info.update(src="site_doubt", doubt=True, why="page_statements_differ")
    elif osm and sure is not True:
        info.update(src="site_doubt", doubt=True, why="differs_from_map")
    if closed:      # weekdays the page SAYS it is closed ("Tuesday: closed"), as opposed to days its block leaves out
        info.update(closed=sorted({int(d) for d in closed if 0 <= int(d) <= 6}), closed_own=True)
    con.execute("UPDATE venues SET opening_hours=? WHERE venue_id=?", (spec, venue_id))
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (HOURS_META + venue_id, json.dumps(info)))
    return True


def _week(spec: str) -> list | None:
    """[(open, close minutes) spans per weekday] via the serving parser; None when it cannot read the string."""
    try:
        from . import rank
        out = []
        for d in range(7):
            sp = rank.opening_spans(spec, d)
            if sp is None:
                return None
            out.append([(a, b if b > a else b + 1440) for a, b in sp])
        return out
    except Exception:  # noqa: BLE001
        return None


def hours_differ(a: str, b: str, slack_min: int = 60) -> bool:
    """Two opening_hours strings say materially different things: a day open in one and closed in the other, or a
    first opening / last closing more than `slack_min` apart. A string the serving parser cannot read differs from
    one it can."""
    wa, wb = _week(a), _week(b)
    if wa is None or wb is None:
        return wa is not wb
    for x, y in zip(wa, wb):
        if bool(x) != bool(y):
            return True
        if x and (abs(min(s for s, _ in x) - min(s for s, _ in y)) > slack_min or
                  abs(max(e for _, e in x) - max(e for _, e in y)) > slack_min):
            return True
    return False


def hours_source(con, venue_id: str) -> str:
    """'site' (read from the venue's own page), 'osm', or '' when the venue has no hours."""
    row = con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    if not row or not (row["opening_hours"] or "").strip():
        return ""
    return "site" if str(_mark_src(con, venue_id) or "osm").startswith("site") else "osm"


# ------------------------------------------------------------------------------------------------ snapshot import
SNAPSHOT_FILES = ("venues.jsonl.gz", "venues_live.jsonl.gz")


def import_snapshot(snapshot_dir: Path | None = None) -> dict:
    """One-time seed: load the committed October snapshot venues (data/snapshot/venues*.jsonl.gz) into atlas venues.

    A tile is marked loaded ONLY when the snapshot's own crawl_log has a successful fetch of exactly that square
    (places.py logged each 0.03 degree tile as 'overpass:(s, w, n, e)', status 200; our tiles use the same grid), i.e.
    the whole tile was demonstrably fetched; its fetched_at is that fetch's time, so it refreshes 60 days after
    October like any other tile. Snapshot venues outside logged squares are imported but their tiles stay unmarked. venues_live (Washington, DC)
    has no fetch log, so its tiles stay unmarked and are fetched lazily; its venues are still imported. Snapshot
    tiles pre-date nightclub / craft=brewery loading; they gain those at their refresh. Rows never overwrite a venue
    fetched later, and tiles already loaded are left alone."""
    d = Path(snapshot_dir or ROOT / "data" / "snapshot")
    con = store.connect()
    rows, names = [], {}
    for fn in SNAPSHOT_FILES:
        p = d / fn
        if not p.exists():
            continue
        with gzip.open(p, "rt", encoding="utf-8") as f:
            for line in f:
                v = json.loads(line)
                if not v.get("name") or v.get("lat") is None or not v.get("osm_id") or not _scope.in_us(v["lat"], v["lon"]):
                    continue
                bk = brand_key_for(v["name"], v.get("brand"))
                if bk:
                    names[bk] = v.get("brand") or names.get(bk)
                rows.append((v["osm_id"], v["name"], _brands.norm_name(v["name"]), bk, v.get("amenity"),
                             v.get("cuisine"), v["lat"], v["lon"], store.cell_of(v["lat"], v["lon"]),
                             v.get("website"), v.get("opening_hours"), v.get("addr") or "", "osm",
                             v.get("fetched_at")))
    old: dict[tuple[int, int], str] = {}
    p = d / "crawl_log.jsonl.gz"
    if p.exists():
        with gzip.open(p, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                m = re.match(r"overpass:\((-?[\d.]+), (-?[\d.]+), ", r.get("url") or "")
                if m and r.get("kind") == "overpass" and r.get("status") == 200:
                    k = (round(float(m.group(1)) / TILE_DEG), round(float(m.group(2)) / TILE_DEG))
                    old[k] = min(old.get(k, "9"), r.get("crawled_at") or "9")
    covered = {f"{a}_{b}": when for (a, b), when in old.items()}   # same grid: an old square is a tile
    n_new = marked = 0
    with con:
        before = con.execute("SELECT COUNT(*) FROM venues").fetchone()[0]
        con.executemany(_INSERT.replace("INSERT OR REPLACE", "INSERT OR IGNORE"), rows)
        store.set_h3(con, [r[0] for r in rows])
        n_new = con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] - before
        for t, when in covered.items():
            if con.execute("SELECT 1 FROM venue_tiles WHERE tile=? AND status='ok'", (t,)).fetchone():
                continue
            s, w, n, e = tile_bounds(t)
            cnt = con.execute("SELECT COUNT(*) FROM venues WHERE lat>=? AND lat<? AND lon>=? AND lon<?",
                              (s, n, w, e)).fetchone()[0]
            con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status, error) VALUES (?,?,?,?,?)",
                        (t, when, cnt, "ok", "seeded from data/snapshot (October fetch)"))
            marked += 1
        _upsert_brands(con, names)
    return {"snapshot_rows": len(rows), "venues_added": n_new, "old_squares_logged": len(old),
            "tiles_marked_loaded": marked, "brands": len(names)}


# ------------------------------------------------------------------------------------------------------------ CLI
def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.venues", description=__doc__.split("\n")[0])
    ap.add_argument("--import-snapshot", action="store_true", help="seed atlas venues from data/snapshot")
    sub = ap.add_subparsers(dest="cmd")
    e = sub.add_parser("ensure", help="load OSM venues around a point and print counts")
    e.add_argument("lat", type=float)
    e.add_argument("lon", type=float)
    e.add_argument("--radius", type=float, default=2000)
    e.add_argument("--timeout", type=float, default=FETCH_HARD_S + 5,
                   help="seconds to wait (default: as long as a fetch may take, since a CLI process cannot finish "
                        "it in the background)")
    lb = sub.add_parser("where", help="time zone and area label for a point")
    lb.add_argument("lat", type=float)
    lb.add_argument("lon", type=float)
    g = sub.add_parser("geocode", help="geocode a typed place")
    g.add_argument("text")
    x = sub.add_parser("extract-build", help="build the local OSM extract new tiles load from (needs pyosmium; no "
                                             "network): Geofabrik's PBF and .poly in, data/cache/osm_extract.sqlite out")
    x.add_argument("--pbf", required=True)
    x.add_argument("--poly", required=True)
    x.add_argument("--out", default=EXTRACT)
    rl = sub.add_parser("extract-reload", help="reload map tiles from the local extract, store-only: the onboarded "
                                               "areas' tiles (or every loaded tile with --all-tiles)")
    rl.add_argument("--all-tiles", action="store_true")
    rl.add_argument("--force", action="store_true", help="every tile, not only those due their 60-day refresh")
    sub.add_parser("map-gone", help="venues held because something hangs on them while the map no longer has them, or "
                                         "has them under another business's name (their deal rows are not served)")
    a = ap.parse_args(argv)
    if a.cmd == "extract-reload":
        con = store.connect()
        if a.all_tiles:
            tiles = [r[0] for r in con.execute("SELECT tile FROM venue_tiles WHERE status IN ('ok','stale')")]
        else:
            tiles = sorted({t for (ts,) in con.execute("SELECT tiles FROM onboarded_area") for t in json.loads(ts or "[]")})
        print(json.dumps(reload_from_extract(tiles, due_only=not a.force)))
        return 0
    if a.cmd == "map-gone":
        print(json.dumps(map_gone(), indent=1))
        return 0
    if a.cmd == "extract-build":
        print(json.dumps(build_extract(a.pbf, a.poly, a.out)))
        return 0
    if a.import_snapshot:
        print(json.dumps(import_snapshot()))
    if a.cmd == "ensure":
        r = ensure_venues(a.lat, a.lon, a.radius, timeout_s=a.timeout)
        near = nearby(a.lat, a.lon, a.radius)
        print(json.dumps({**r, "venues_within_radius": len(near), "with_website": sum(1 for v in near if v["website"]),
                          "branded": sum(1 for v in near if v["brand_key"]), "tz": tz_of(a.lat, a.lon),
                          "mirrors": dict(STATS)}))
    elif a.cmd == "where":
        print(json.dumps({"tz": tz_of(a.lat, a.lon), "label": area_label(a.lat, a.lon),
                          "cell": store.cell_of(a.lat, a.lon), "tile": tile_of(a.lat, a.lon)}))
    elif a.cmd == "geocode":
        got = geocode_place(a.text)
        print(json.dumps(got.as_dict() if got else None))
    elif not a.import_snapshot:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
