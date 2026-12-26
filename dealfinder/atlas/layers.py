"""Atlas venue layers (docs/ATLAS.md "Venue layers"): three open datasets laid over the OpenStreetMap venues of a box.

    overture  Overture Maps places: a website (and phone, social links) for map venues that have none or only a
              social page, and the food and drink places the map lacks (confidence >= NEW_MIN_CONF, open, with an
              own website, in a loaded map tile; corroborated by a DOHMH establishment inside New York City, where
              a corroborated place with no own website is added too, elsewhere by OPEN_MIN_CONF)
    dohmh     NYC DOHMH restaurant inspections: last inspection date and phone of matched venues; venues the city lists
              as closed, or that no DOHMH establishment near them resembles, are flagged possibly_closed (never deleted)
    sla       NY State Liquor Authority active on-premises licences: matched venues get alcohol=<licence kind>

Every fact goes to venue_facts with its layer, release and record id; `undo(con, layer)` reverses a layer (a website
comes off a venue only while it still holds the value the layer wrote). A re-run of Overture or Foursquare only adds
venues and fills blanks; the city lists' facts are replaced (inside the run's box). DOHMH and SLA run only when the box touches New York City.
Downloads are cached in data/cache/venue_layers (gitignored). No LLM, no accounts.

Automatic, per map tile (`ensure_tiles`): when a tile is loaded or refreshed from OpenStreetMap, the tile fetcher
(venues._fetcher, after the callers waiting on the tile are released) lays the layers over the cell's tiles that lack
a run newer than their OSM load (the ask-time cell job that also did, discover.run_cell, was removed 2026-11-24);
one short write transaction per tile. Without `uvx`, or offline, the tile stays OSM-only (one log line) and is
tried again after RETRY_S. A website from Overture is not read by the sweep until `check_sites` has fetched it once
with our own fetcher and found it live and the venue's own (fact site_check, layer 'sitecheck'; a failure is
fetched again after CHECK_RETRY_S, never deleted).

Matching is conservative: the same name key (venues.name_key) within the layer's distance, else exactly one venue
within it scoring venues.MATCH_MIN on venues.name_score. Licences and terms (read 2026-11-17):
  * Overture places, release in the file name: CDLA-Permissive-2.0 (Meta, Microsoft, BrightQuery and others),
    Apache-2.0 (Foursquare: keep its copyright line and NOTICE), CC0-1.0 (AllThePlaces), per record in
    `sources[].license` (https://docs.overturemaps.org/attribution/). Fetched with the Overture CLI run by `uvx`
    (https://github.com/OvertureMaps/overturemaps-py), not a package dependency.
  * DOHMH 43nn-pn8j via the Socrata API: NYC Admin Code 23-502(d), open data "without any registration requirement,
    license requirement or restrictions on their use"; the city may require naming the source and version.
  * SLA 9s3h-dpkz via the Socrata API: OPEN-NY Terms of Use (2013-03-08), no attribution required, lawful use only.
"""
import asyncio
import json
import math
import os
from ..switches import switch as _switch
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from . import scope as _scope, store, thirdparty as _tp, venues as V
from .verify import DEAL_LISTING_HOSTS, DIRECTORY_HOSTS, SOCIAL_HOSTS, host_of
from .. import brands as _brands
from ..livefetch import BLOCKED_HOSTS

CACHE = Path(__file__).resolve().parents[2] / "data" / "cache" / "venue_layers"     # (venues.ROOT; discover imports this)
LAYERS = ("overture", "dohmh", "sla")         # (+ "fsq", atlas/fsq.py, after Overture in apply_tile)
# (2026-12-07, docs/DECISIONS.md "Overture blocks without the CLI's STAC requests") the CLI is run through
# overture_run.py inside its own uvx environment: the release and the release's file index come from STAC_HOST once a
# day / once a release through thirdparty.request (pace, request log, Retry-After, the ladder on a refusal), never
# from the CLI, which asked the catalog and the index again in every block's process (two requests a block in a burst:
# the catalog answered 429 on 12-07)
OVERTURE_PIN = "overturemaps@2.1.1"
OVERTURE_RUN = ["uvx", "--from", OVERTURE_PIN, "python", "-I", str(Path(__file__).with_name("overture_run.py"))]
STAC_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"            # overturemaps 2.1.1 core.STAC_CATALOG_URL
STAC_INDEX_URL = "https://stac.overturemaps.org/{release}/collections.parquet"   # core.STAC_INDEX_URL_TEMPLATE
STAC_RETRY_S = 600                # a failed catalog or index fetch is not tried again sooner (the blocks go --no-stac)
# the ladder key a refusal the CLI reports is rested under (thirdparty.run). The CLI reads Overture's public release
# bucket; this is the AWS bucket's host as the Overture docs name it (not checked against the CLI's code: unverified)
OVERTURE_REST_URL = "https://overturemaps-us-west-2.s3.amazonaws.com/release/"
MATCH_MIN_CONF = 0.7              # an Overture record must be at least this sure the place exists to lend a website
NEW_MIN_CONF = 0.8                # ... and this sure to become a venue of its own
OVERTURE_M = 80                   # Overture and OSM both place the business itself
CITY_M = 120                      # DOHMH and SLA points are geocoded street addresses
DUP_M = 120                       # a new place this close to a venue of a similar name is that venue
ABSENT_M = 150                    # no DOHMH establishment of a resembling name this close: possibly closed
COVERED_N = 3                     # ... judged only where DOHMH lists this many establishments within ABSENT_M
COVER_M = 500                     # a DOHMH establishment this close: the city list covers the ground (five boroughs)
# Generated "unofficial" place pages, one subdomain per business (review 2026-11-17: ~400 of 9,834 NYC websites the
# layer would have stored), and Google's discontinued business.site / negocio.site pages (404 since 2024).
GENERATED_HOSTS = ("business.site", "negocio.site", "hub.biz", "edan.io", "poi.place", "dinehere.us", "placeweb.site",
                   "gastrobars.com", "cafecityguide.website", "jany.io", "keeq.io", "lany.io", "paqe.io",
                   "eat24hour.com", "mybistro.online", "bestcafes.online", "gastro-america.com", "usdirectory.com",
                   "tablehero.com", "food-places.com", "foodeist.com", "netwaiter.com", "food94.com",
                   # (2026-12-22) copied menus and customers' remarks: one listed another chain's happy hour as the cafe's
                   "cafes-city.com", "cafes-usa.com", "local-cafes.com", "cafe-inspector.com", "cafes-nearby.com",
                   "res-menu.com", "menu-world.com")
NOT_OWN = SOCIAL_HOSTS + DIRECTORY_HOSTS + DEAL_LISTING_HOSTS + BLOCKED_HOSTS + GENERATED_HOSTS + ("linktr.ee",)
# Outside the city list's coverage a new venue rests on Overture alone. Calibrated on NYC (review 2026-11-17): of
# would-be new venues, a same-named DOHMH record was found for 73% at confidence >= 0.98, 58% at 0.96-0.98, 8% at
# 0.90-0.92 (mostly Foursquare) and 31-50% at 0.80-0.90.
# (2026-12-04, docs/DECISIONS.md "Map gaps") a record that matches no venue by name lends to the one venue of a
# resembling name this close (a name with its neighbourhood added: "Oliver's Astoria" for the map's "Oliver's",
# "Public House La Jolla" for "Public House"); further than this the dup check still keeps it off the map
TWIN_M = 40
# Inside New York City a place with no own website the city list corroborates is still a venue (the site finder,
# atlas/site_finder.py, looks for its website): Overture lists only a Yelp page or a link shortener for some
# ("Budda Kitchen & Bar", Washington Heights). Not elsewhere: without the city list nothing corroborates it.
NO_SITE_MIN_CONF = 0.9
# ... and never a company registration ("444 Pas Restaurant Associates Llc": an office caterer, BrightQuery)
_CORPORATE = re.compile(r"\b(?:llc|l\.l\.c|inc|corp|corporation|ltd|associates|holdings|enterprises?)\b\.?", re.I)
# (2026-12-06, gate 12-06 P315) an organisation, not a place to eat or drink, that Overture files under a food
# category: a district or business association ("Gaslamp Quarter Association", gaslamp.org, whose specials page lists
# the district's bars), a chamber of commerce, a business improvement district, a tourism office, a restaurant week or
# a food festival. Never a new venue, and its rows are never served (tiers.features not_a_venue). Bare "festival",
# "district", "downtown", "society" or "bureau" are business names too ("Chicken Festival", "The District Pub",
# "Bureau Bar") and are not read; nor is "club" (a members' club's bar may well be a venue).
NON_VENUE = re.compile(
    r"\b(?:association|assn|chamber of commerce|(?:business )?improvement district|visitors? (?:bureau|center|centre)|"
    r"convention (?:and|&) visitors|tourism|tourist (?:office|information|board)|"
    r"(?:restaurant|beer|cocktail|burger|taco|pizza|wine) week|"
    r"(?:downtown|district|business|merchants?)(?: [a-z]+){0,3} (?:alliance|partnership|council|coalition)|"
    r"main street (?:program|alliance|association)|"
    r"(?:food|wine|beer|whiske?y|chocolate|taco|tet|music|film) (?:[^,]{0,24} )?festival)\b", re.I)


def non_venue_org(name: str | None) -> bool:
    """The name is an organisation's or an event's, not a venue's (NON_VENUE). A company registration's trade name
    decides ("Jk Food Festival, Inc Dba Sushi Island" is a sushi restaurant)."""
    if not name:
        return False
    n = re.split(r"\b(?:dba|d/b/a)\b", _ascii(name), maxsplit=1, flags=re.I)
    return bool(NON_VENUE.search(n[-1]))


OPEN_MIN_CONF = 0.96               # 0.98 until the review of #13: the website check now keeps dead sites out of the sweep
AMENITY = {"restaurant": "restaurant", "casual_eatery": "restaurant", "food_and_drink": "restaurant",
           "fast_food_restaurant": "fast_food", "food_court": "food_court", "bar": "bar", "lounge": "bar",
           "alcoholic_beverage_venue": "bar", "brewery": "brewery", "winery": "bar", "distillery": "bar",
           "coffee_shop": "cafe", "cafe": "cafe", "smoothie_juice_bar": "cafe", "non_alcoholic_beverage_venue": "cafe"}
SLA_KINDS = ("Restaurant", "Food & Beverage Business", "Additional Bar", "Restaurant Brewer", "Club", "Cabaret",
             "Night Club", "Hotel", "Summer Restaurant", "Summer Food & beverage business")
NYC_COUNTIES = ("New York", "Kings", "Queens", "Bronx", "Richmond")
DOHMH_URL = "https://data.cityofnewyork.us/resource/43nn-pn8j.json"
SLA_URL = "https://data.ny.gov/resource/9s3h-dpkz.json"
NYC_BOX = (40.49, -74.27, 40.92, -73.68)     # discover.NYC_BOX
AUTO = _switch("ATLAS_VENUE_LAYERS")     # per-tile runs on map load and before a cell's sweep
FSQ_AUTO = _switch("ATLAS_FSQ_LAYER")    # (2026-12-14) the Foursquare layer in each tile run, when its extract is on disk
RETRY_S = 6 * 3600                # a tile whose run failed (no uvx, offline, 429) is tried again after this
CITY_MAX_AGE_D = 7                # per-tile runs reuse a DOHMH / SLA pull up to this many days old
CHECK_WALL_S = 25.0               # liveness checks per ensure_tiles call; what is left waits for the next call
CHECK_RETRY_S = 7 * 86400         # a website that failed its check is fetched again after this
BUSY_RETRY_S = 3600               # ... and after this when it answered 429
# Sites checked at once, by all batches together. 4 until 2026-12-22: at 16 Squarespace had answered 429 to 171 of 1,808
# checks, at 4 to 5 of 80. That was before the pace per /24 (livefetch.NET_PACE_S), which now holds whatever this is
CHECK_CONCURRENCY = 16
SITE_PAGE_BYTES = 1_500_000       # discover.SWEEP_PAGE_BYTES
# Overture is fetched per block of 4 x 4 map tiles (0.12 degrees): a bbox query has a fixed cost per call (the STAC
# index and file footers), so a block costs little more than a tile (13 MB in Tucson, 32 MB in Manhattan; 2026-11-17)
REGION_TILES = 4


def _own_site(url: str | None) -> bool:
    h = host_of(url)
    return bool(h) and not any(h == x or h.endswith("." + x) for x in NOT_OWN)


def _words(name: str) -> set[str]:
    """The name's distinctive words: 4+ letters, not a kind-of-place word ("coffee", "pizza", "bakery")."""
    return {V._stem(w) for w in _brands.norm_name(name).replace("'", "").split() if len(w) >= 4 and w not in V._DESCRIPTIVE}


def _ascii(name: str) -> str:
    """Accents folded ("Cathédrale" -> "Cathedrale"): norm_name drops non-ASCII letters, which split the word."""
    return unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()


# words of a place, not of a business: two names that share only these are not one business ("Encontro North Park"
# and "North Park Beer Co", 95 m apart, were judged one and the restaurant never reached the map; 2026-12-04)
DIRECTION_WORDS = frozenset({"north", "south", "east", "west", "upper", "lower", "uptown", "downtown", "midtown",
                             "central", "village", "heights", "city"})


def _site_fits(url: str, *names: str) -> bool:
    """The website's host carries the business's name: its whole core ("joejuice") or a distinctive word of it. A
    record's first website is often someone else's page (a directory, a news listing, a blog, another shop).
    (2026-12-04) Accents are folded first ("Café Vendôme" fits cafevendome.com). A page whose PATH names the venue
    on another host was tried and dropped: of 699 such lends on a copy most were directories (local.yahoo.com,
    bizapedia, city-data, cityseekr, nymag listings), docs/DECISIONS.md "Map gaps"."""
    host = re.sub(r"[^a-z0-9]", "", host_of(url).rsplit(".", 1)[0])
    for n in map(_ascii, names):
        core = re.sub(r"[^a-z0-9]", "", _brands.core_name(n).replace("'", ""))
        if (len(core) >= 3 and core in host) or any(w in host for w in _words(n)):
            return True
    return False


def place_words(con, box) -> frozenset:
    """Distinctive words of the place names around a box: the map's neighbourhood nodes in its tiles and the ring
    around them (meta places:<tile>, stored with each tile load), the onboarded areas' city names, and
    DIRECTION_WORDS. Two venue names that share only these do not resemble (_resembles geo=)."""
    s, w, n, e = box
    d = V.TILE_DEG
    tiles = {V.tile_of(la, lo) for la in (s - d, s, (s + n) / 2, n, n + d) for lo in (w - d, w, (w + e) / 2, e, e + d)}
    out = set(DIRECTION_WORDS)
    try:
        for t in tiles:
            r = con.execute("SELECT v FROM meta WHERE k=?", (f"places:{t}",)).fetchone()
            for pl in (json.loads(r[0]) if r and r[0] else ()):
                out |= _words(_ascii(pl[0]))
        for name, bb in con.execute("SELECT name, bbox FROM onboarded_area WHERE source NOT LIKE 'bbox%'"):
            bs, bw, bn, be = json.loads(bb or "[0,0,0,0]")
            if bs <= n and s <= bn and bw <= e and w <= be:          # only the areas around this box
                out |= _words(_ascii((name or "").split(",")[0]))
    except (sqlite3.Error, ValueError, TypeError):
        pass                          # a store without these tables: direction words only
    return frozenset(out)


def _resembles(a: str, b: str, geo: frozenset = frozenset()) -> bool:
    """Looser than Index.match, for "is it there at all": the city often names a business differently ("HOKEY POKE /
    THE CHICK SHOP"). name_score caps names with a word of their own each at 0.5, so 0.5 means nothing here.
    geo (place_words): shared words that only name the place do not count, and a name that is the other with its
    place added ("Public House La Jolla" / "Public House") is the other."""
    if V.name_key(a) == V.name_key(b) or V.name_score(a, b) >= 0.6 or bool((_words(a) & _words(b)) - geo):
        return True
    if geo:
        ka, kb = _unplaced_key(a, geo), _unplaced_key(b, geo)
        # one name is the other plus its place: one of them loses nothing ("Grand Shanghai Restaurant" is not
        # "Shanghai Garden Restaurant" because both shrink to "restaurant")
        return len(ka) >= 4 and ka == kb and (ka == _unplaced_key(a, frozenset()) or kb == _unplaced_key(b, frozenset()))
    return False


def _twin_name(a: str, b: str, geo: frozenset) -> bool:
    """Tighter than _resembles, for lending to a venue the record did not match: a close spelling (name_score >= 0.6),
    one name the other plus its place, or every word of the shorter name inside the longer ("Oliver's" / "Oliver's
    Astoria", "Los Panchos" / "Los Panchos Tacos & Cantina"). One shared word is not enough ("Kabob Town" is not
    "Pizza Town", "Fulton Deli" is not "711 Fulton"; review of fix/map-gaps)."""
    if V.name_key(a) == V.name_key(b) or V.name_score(a, b) >= 0.6:
        return True
    ka, kb = _unplaced_key(a, geo), _unplaced_key(b, geo)
    if len(ka) >= 4 and ka == kb and (ka == _unplaced_key(a, frozenset()) or kb == _unplaced_key(b, frozenset())):
        return True
    ta, tb = (set(_brands.norm_name(_ascii(n)).replace("'", "").split()) - {"the", "and", "&"} for n in (a, b))
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(short) and short <= long_ and any(len(t) >= 4 and t not in V._DESCRIPTIVE for t in short)


def _unplaced_key(name: str, geo: frozenset) -> str:
    """name_key of the name without its place words and the short words around them ("La Jolla" -> "")."""
    toks = _brands.norm_name(_ascii(name)).replace("'", "").split()
    return V.name_key(" ".join(t for t in toks if len(t) > 2 and V._stem(t) not in geo))


def _phone(p: str | None) -> str | None:
    d = re.sub(r"\D", "", p or "")[-10:]
    return d if len(d) == 10 and d[0] not in "01" else None


class Index:
    """Venues bucketed by ~0.001 degree squares, for near(lat, lon, r) -> [(distance_m, venue)] nearest first."""

    def __init__(self, rows):
        self.grid: dict[tuple[int, int], list[dict]] = {}
        for r in rows:
            self.add(dict(r))

    def add(self, v: dict) -> None:
        v.setdefault("_key", V.name_key(v["name"]))
        self.grid.setdefault((round(v["lat"] * 1000), round(v["lon"] * 1000)), []).append(v)

    def near(self, lat: float, lon: float, r_m: float) -> list[tuple[float, dict]]:
        i, j, k = round(lat * 1000), round(lon * 1000), math.ceil(r_m / 80)
        out = [(store.haversine_m(lat, lon, v["lat"], v["lon"]), v) for a in range(i - k, i + k + 1)
               for b in range(j - k, j + k + 1) for v in self.grid.get((a, b), ())]
        return sorted((x for x in out if x[0] <= r_m), key=lambda x: x[0])

    def match(self, name: str, lat: float, lon: float, r_m: float) -> dict | None:
        """The one venue this record is: the same name key, nearest; else the only one at venues.MATCH_MIN."""
        key, near = V.name_key(name), self.near(lat, lon, r_m)
        if len(key) >= 3:
            for _, v in near:
                if v["_key"] == key:
                    return v
        fuzzy = [v for _, v in near if V.name_score(name, v["name"]) >= V.MATCH_MIN]
        return fuzzy[0] if len(fuzzy) == 1 else None


def _venues_in(con, box) -> list[dict]:
    s, w, n, e = box
    return [dict(r) for r in con.execute("SELECT venue_id, name, lat, lon, website, source FROM venues WHERE lat "
                                         "BETWEEN ? AND ? AND lon BETWEEN ? AND ?", (s, n, w, e))]


def _fact(con, vid, field, value, layer, release, ref) -> None:
    con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                (vid, field, value, layer, release, ref, store.now_iso()))


def undo(con, layer: str, box=None) -> dict:
    """Reverse a layer (only for venues inside `box` when given, so a run over one box keeps another box's work):
    websites it wrote come off (only where unchanged since), venues it added go unless a deal hangs on them, its
    facts go. Caller commits.
    (2026-12-21, docs/DECISIONS.md "The crawl and the database lock") with a box, each statement on venues also names the box's own
    venues (`only`): the same rows, found by position instead of by reading all 500,000 venues, ~1 s a tile, most of
    it with the write lock held; and the facts of venues that are gone are looked for before the write starts, in the
    whole store."""
    inbox, args = "", (layer,)
    only, own, lost = "", (), []
    if box:
        lost = con.execute("SELECT venue_id, field FROM venue_facts WHERE layer=? AND venue_id NOT IN (SELECT venue_id "
                           "FROM venues)", (layer,)).fetchall()
        only = "venue_id IN (SELECT venue_id FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?) AND "
        own = (box[0], box[2], box[1], box[3])
        inbox = " AND venue_id IN (SELECT venue_id FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?)"
        args = (layer, box[0], box[2], box[1], box[3])
    # a website that replaced a social or directory page (fact website_prev) gives that page back
    con.execute("UPDATE venues SET website=(SELECT value FROM venue_facts p WHERE p.venue_id=venues.venue_id AND "
                "p.layer=? AND p.field='website_prev') WHERE " + only + "venue_id || char(1) || website IN (SELECT venue_id || "
                "char(1) || value FROM venue_facts WHERE layer=? AND field='website'" + inbox + ") AND venue_id IN "
                "(SELECT venue_id FROM venue_facts WHERE layer=? AND field='website_prev')",
                (layer,) + own + args + (layer,))
    n_site = con.execute("UPDATE venues SET website=NULL WHERE " + only + "venue_id || char(1) || website IN (SELECT "
                         "venue_id || char(1) || value FROM venue_facts WHERE layer=? AND field='website'" + inbox + ")",
                         own + args).rowcount
    drop = [r[0] for r in con.execute(
        "SELECT venue_id FROM venues WHERE venue_id IN (SELECT venue_id FROM venue_facts WHERE layer=? AND field='added'"
        + inbox + ") AND venue_id NOT IN (SELECT venue_id FROM deals WHERE venue_id IS NOT NULL)", args)]
    con.executemany("DELETE FROM venues WHERE venue_id=?", [(v,) for v in drop])
    keep = " AND NOT (field='added' AND venue_id IN (SELECT venue_id FROM venues))"
    con.execute("DELETE FROM venue_facts WHERE layer=?" + keep + inbox, args)
    if box:             # the facts of the venues just removed, and of any gone before
        con.executemany("DELETE FROM venue_facts WHERE layer=? AND venue_id=?", [(layer, v) for v in drop])
        con.executemany("DELETE FROM venue_facts WHERE layer=? AND venue_id=? AND field=? AND venue_id NOT IN (SELECT "
                        "venue_id FROM venues)", [(layer, r[0], r[1]) for r in lost])
    return {"websites_removed": n_site, "venues_removed": len(drop)}


# ------------------------------------------------------------------------------------------------------- downloads
def _get_json(url: str, params: dict) -> list:
    """One Socrata page through atlas/thirdparty.py (pace across processes, robots.txt, the refusal ladder, the
    request log; purpose "socrata:dohmh" / "socrata:sla")."""
    purpose = "socrata:" + ("dohmh" if url == DOHMH_URL else "sla" if url == SLA_URL else host_of(url))
    r = _tp.request(url + "?" + urllib.parse.urlencode(params), purpose, headers={"Accept": "application/json"},
                    timeout=180)
    return json.loads(r.body)


def _soda(name: str, url: str, params: dict, max_age_d: int = 0) -> list:
    """All rows of a Socrata query, 50,000 a page, one request at a time; cached for the UTC day (or reused while
    under max_age_d days old)."""
    path = CACHE / f"{name}_{datetime.now(timezone.utc):%Y-%m-%d}.json"
    old = sorted(CACHE.glob(f"{name}_????-??-??.json"))
    if old and time.time() - old[-1].stat().st_mtime < max_age_d * 86400:
        path = old[-1]
    if path.exists():
        return json.loads(path.read_text())
    if getattr(_offline, "on", False):
        raise RuntimeError(f"offline: no cached {name} pull")
    rows: list = []
    while True:
        page = _get_json(url, {**params, "$limit": 50000, "$offset": len(rows)})
        rows += page
        if len(page) < 50000:
            break                       # (the pause between pages is thirdparty's per-host pace)
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows))
    return rows


# monotonic time of the last failed lookup: offline, each tile would wait out the timeout. Never 0.0 for "none": on macOS
# monotonic() counts from boot, so for 10 minutes after a restart every lookup was refused (2026-12-21).
_release_failed = [float("-inf")]
_index_failed: dict[str, float] = {}       # release -> monotonic time of its index's last failed fetch


def _stac_catalog() -> dict:
    """Overture's STAC catalog (its "latest" names the newest release), one request through thirdparty.request: our
    User-Agent, robots.txt, the shared pace, the request log; a 429 / 403 rests stac.overturemaps.org on the ladder
    for its step or its Retry-After, whichever is longer (thirdparty._answer_refusal). Raises _tp.Unavailable."""
    r = _tp.request(STAC_CATALOG_URL, "overture-stac", headers={"Accept": "application/json"}, timeout=30)
    return json.loads(r.body)


def _release(box) -> str:
    """The latest Overture release, looked up at most once a UTC day (CACHE/release_<day>.txt). The lookup fails now
    and then (429, offline): then the last release looked up, else the newest cached download of this box; a failed
    lookup is not tried again for 10 minutes. (2026-12-07) Read off the STAC catalog by our own request, not by the
    CLI's `releases latest` (no Retry-After, no request log)."""
    day = CACHE / f"release_{datetime.now(timezone.utc):%Y-%m-%d}.txt"
    if day.exists():
        return day.read_text().strip()
    try:
        if time.monotonic() - _release_failed[0] < 600:
            raise _tp.Unavailable("release lookup failed under 10 minutes ago")
        rel = str(_stac_catalog().get("latest") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", rel):
            raise _tp.Unavailable(f"no release in the STAC catalog ({rel[:40]!r})")
    except (_tp.Unavailable, ValueError, AttributeError):
        _release_failed[0] = time.monotonic()
        s, w, n, e = box
        old = sorted(CACHE.glob("release_*.txt"))
        if old:
            return old[-1].read_text().strip()
        cached = sorted(CACHE.glob(f"overture_*_{s}_{w}_{n}_{e}.geojsonseq"))
        if not cached:
            raise
        return cached[-1].name.split("_")[2]
    CACHE.mkdir(parents=True, exist_ok=True)
    day.write_text(rel)
    return rel


def stac_index(rel: str) -> Path | None:
    """The release's STAC file index (collections.parquet: which data files cover which bbox), kept at
    CACHE/stac_index_<release>.parquet: fetched once per release through thirdparty.request (a published release's
    index does not change). None when it cannot be had now (offline, resting, refused, a failed fetch in the last
    STAC_RETRY_S): the block is then read with --no-stac (the CLI scans the data files' footers in the bucket: 53-75 MB
    a block against 13-32 MB, 2026-11-17)."""
    path = CACHE / f"stac_index_{rel}.parquet"
    if path.exists():
        return path
    if time.monotonic() - _index_failed.get(rel, -1e9) < STAC_RETRY_S:
        return None
    CACHE.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.part")
    try:
        with open(part, "wb") as f:
            _tp.request(STAC_INDEX_URL.format(release=rel), "overture-stac", timeout=120, sink=f,
                        headers={"Accept": "application/octet-stream"})
        raw = part.read_bytes()
        if len(raw) < 12 or raw[:4] != b"PAR1" or raw[-4:] != b"PAR1":     # (review) a cut download is not kept
            raise _tp.Unavailable("the STAC index is not a whole parquet file")
        part.rename(path)
        for old in CACHE.glob("stac_index_*.parquet"):
            if old != path:
                old.unlink(missing_ok=True)
        return path
    except (_tp.Unavailable, OSError) as ex:
        part.unlink(missing_ok=True)
        _index_failed[rel] = time.monotonic()
        _log_once(f"Overture STAC index for {rel} not fetched, blocks read with --no-stac ({type(ex).__name__}: "
                  f"{str(ex)[:120]})")
        return None


class _OneDownload:
    """One Overture download at a time on this machine (every process of ours: an exclusive flock on
    CACHE/.overture-download.lock), so blocks are fetched one after another, each after thirdparty's GAP_S["overture"]
    turn, never two bursts together (2026-12-07; before: up to _cli_slots per process, and any number of processes)."""

    def __enter__(self):
        import fcntl
        CACHE.mkdir(parents=True, exist_ok=True)
        self.f = open(CACHE / ".overture-download.lock", "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        import fcntl
        try:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        finally:
            self.f.close()
        return False


def overture_cmd(box, rel: str, out: Path, index: Path | None) -> list[str]:
    """The download command for one block: overture_run.py with the release (no catalog request) and the cached
    index, or --no-stac without one."""
    s, w, n, e = box
    return OVERTURE_RUN + ["--release", rel, "--index", str(index) if index else "", "--",
                           "download", f"--bbox={w},{s},{e},{n}", "-f", "geojsonseq", "-t", "place", "-r", rel,
                           "-o", str(out)] + ([] if index else ["--no-stac"])


def overture_file(box) -> tuple[Path, str]:
    """(geojsonseq of every Overture place in the box, release), downloaded once per release with the Overture CLI:
    a bbox query of the cloud-hosted GeoParquet release (one map tile: ~5 s, see docs/ATLAS.md)."""
    if not shutil.which(OVERTURE_RUN[0]):
        raise RuntimeError("the Overture layer needs `uvx` (https://docs.astral.sh/uv/) to run the overturemaps CLI")
    s, w, n, e = box
    rel = _release(box)
    path = CACHE / f"overture_place_{rel}_{s}_{w}_{n}_{e}.geojsonseq"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.part")     # another process may fetch it too
        # the release's STAC index picks the files the bbox touches: 13 MB / 3 s for a Tucson block, 32 MB for
        # Manhattan's, against 53 / 75 MB with --no-stac (2026-11-17). (2026-12-07) The index is ours, fetched once
        # per release (stac_index); the CLI is never let ask the STAC host itself
        index = stac_index(rel)
        for attempt in (0, 1):
            # (2026-11-18) with the local OSM extract a new place's tiles all load at once, and the server's tile
            # fetcher and the worker's ensure_cell asked for the same block together: 3 downloads failed (the tiles
            # then stayed OSM-only for RETRY_S) where Overpass's slow loads had kept them apart. One retry, and a
            # file another process finished meanwhile is used
            try:
                with _OneDownload():
                    if path.exists():                   # another process fetched it while this one waited its turn
                        return path, rel
                    cmd = overture_cmd(box, rel, part, index)
                    _tp.run("overture", "overture-download", OVERTURE_REST_URL, lambda: subprocess.run(
                        cmd, check=True, capture_output=True, text=True,
                        timeout=60 + 3000 * (n - s) * (e - w) * (1 if index else 4)))   # one tile: 63 s; NYC: ~13 min
                break
            except _tp.Unavailable as ex:     # refused earlier in this run, or resting: not asked
                part.unlink(missing_ok=True)
                raise RuntimeError(f"overturemaps not asked: {ex}"[:200]) from None
            except subprocess.CalledProcessError as ex:
                if path.exists():
                    return path, rel
                if index and "index unreadable" in (ex.stderr or ""):
                    # (review) a cached index the CLI cannot read is dropped (fetched again next time) and this
                    # block retried without it
                    Path(index).unlink(missing_ok=True)
                    index = None
                if attempt or "overture" in _tp.stopped():     # a refusal is never retried
                    part.unlink(missing_ok=True)
                    raise RuntimeError(f"overturemaps download failed: {(ex.stderr or '').strip()[-160:]}") from None
                time.sleep(3)
        part.rename(path)
        Path(f"{part}.state").unlink(missing_ok=True)
    return path, rel


def region_of(tile: str) -> tuple[float, float, float, float]:
    """The block of REGION_TILES x REGION_TILES map tiles holding this tile: the unit Overture is fetched in."""
    i, j = (int(x) // REGION_TILES * REGION_TILES for x in tile.split("_"))
    k = REGION_TILES - 1
    return V.tile_bounds(f"{i}_{j}")[:2] + V.tile_bounds(f"{i + k}_{j + k}")[2:]


_region_locks: dict[tuple, threading.Lock] = {}


def overture_food(box) -> tuple[Path, str]:
    """overture_file, kept to its food and drink records (a tenth of the lines; the full download is deleted). One
    download per block at a time in this process (two tiles of a block load together); a new release's file
    replaces the block's older ones."""
    s, w, n, e = box
    with _guard:
        lock = _region_locks.setdefault(tuple(box), threading.Lock())
    with lock:
        rel = _release(box)
        path = CACHE / f"overture_food_{rel}_{s}_{w}_{n}_{e}.geojsonseq"
        if not path.exists():
            part = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.part")
            try:
                raw, _ = overture_file(box)             # (same release: _release is cached for the day)
                with open(raw) as f, open(part, "w") as g:
                    g.writelines(line for line in f if '"food_and_drink"' in line)
            except (RuntimeError, OSError):
                # another process cut the block meanwhile: its download failed here, or it deleted the raw file
                # this process was handed before it could open it (review of #28)
                part.unlink(missing_ok=True)
                if path.exists():
                    return path, rel
                raise
            part.rename(path)
            raw.unlink(missing_ok=True)
            for old in CACHE.glob(f"overture_food_*_{s}_{w}_{n}_{e}.geojsonseq"):
                if old != path:
                    old.unlink(missing_ok=True)
    return path, rel


def overture_places(path: Path, box=None) -> list[dict]:
    """Food and drink places, open or of unknown status, MATCH_MIN_CONF or surer, surest first; only those inside
    box (south <= lat < north, west <= lon < east) when given."""
    out = []
    with open(path) as f:
        for line in f:
            if '"food_and_drink"' not in line:
                continue
            ft = json.loads(line)
            if box:
                lon, lat = ft["geometry"]["coordinates"][:2]
                if not (box[0] <= lat < box[2] and box[1] <= lon < box[3]):
                    continue
            p = ft["properties"]
            name = ((p.get("names") or {}).get("primary") or "").strip()
            if not name or (p.get("confidence") or 0) < MATCH_MIN_CONF or p.get("operating_status") not in (None, "open") \
                    or ((p.get("taxonomy") or {}).get("hierarchy") or [None])[0] != "food_and_drink":
                continue
            sites = p.get("websites") or []
            own = [u for u in sites if _own_site(u)]
            lon, lat = ft["geometry"]["coordinates"][:2]
            src = next((x for x in p.get("sources") or [] if not x.get("property")), {})
            out.append({"id": ft["id"], "name": name, "lat": lat, "lon": lon, "conf": p["confidence"],
                        "open": p.get("operating_status") == "open", "cat": p.get("basic_category"),
                        "sites": own, "socials": [u for u in sites if not _own_site(u)] + (p.get("socials") or []),
                        "phone": next(filter(None, map(_phone, p.get("phones") or [])), None),
                        "addr": ((p.get("addresses") or [{}])[0] or {}).get("freeform"),
                        "brand": (((p.get("brand") or {}).get("names") or {}).get("primary")),
                        "dataset": f"{src.get('dataset')}:{src.get('license')}"})
    return sorted(out, key=lambda r: -r["conf"])


# ---------------------------------------------------------------------------------------------------------- layers
def on_file(con, ids: list[str]) -> set[str]:
    """Those of these venue ids the store has."""
    return {r[0] for i in range(0, len(ids), 500) for r in con.execute(
        f"SELECT venue_id FROM venues WHERE venue_id IN ({','.join('?' * len(ids[i:i + 500]))})", ids[i:i + 500])}


def apply_overture(con, places: list[dict], release: str, box, city: list[dict], again: bool = False) -> dict:
    """Websites, phones and social links for matched venues (a venue's own website is never replaced; a website must
    carry the name, _site_fits) and new venues for confident, open places with such a website that resemble no venue
    near them, inside an OpenStreetMap tile already loaded (else the tile's later load would duplicate them). Where
    the city list covers the ground (a DOHMH establishment within COVER_M; `city`: dohmh_rows, [] outside New York)
    a DOHMH establishment of a resembling name must corroborate the place; elsewhere its confidence must reach
    OPEN_MIN_CONF. (2026-12-04, docs/DECISIONS.md "Map gaps") A record that matches no venue lends to the one venue
    of a resembling name within TWIN_M; a page whose path names the venue on another own host is its website; a
    social or directory page on file is replaced (website_prev keeps it for undo); shared place words do not make two
    names one (place_words); in New York City a corroborated place without an own website is added without one.
    again (2026-12-25): the layer lay here before, so it only adds venues and fills blanks; also a social or directory
    page stays (the site finder looks for a better one and reads it). A venue on file is never written over.
    Caller commits."""
    pad = DUP_M / 111_000            # a venue just across the box's edge is still a duplicate (per-tile runs)
    near = (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad)
    idx = Index(_venues_in(con, near))
    loaded = {r[0] for r in con.execute("SELECT tile FROM venue_tiles WHERE status='ok'")}
    city_idx = Index({"venue_id": x["camis"], "name": x["name"], "lat": x["lat"], "lon": x["lon"]} for x in city)
    # (2026-12-21) of the venues in `idx` only (nothing else is looked up here): all 411,000 took 0.3 s a tile
    phones = {r[0] for r in con.execute("SELECT venue_id FROM venue_facts WHERE field='phone' AND venue_id IN (SELECT "
                                        "venue_id FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?)",
                                        (near[0], near[2], near[1], near[3]))}
    out = {"places": len(places), "matched": 0, "matched_twin": 0, "websites": 0, "websites_replaced": 0, "phones": 0,
           "socials": 0, "added": 0, "added_no_site": 0, "dup_skipped": 0, "uncorroborated": 0, "unloaded_tile": 0,
           "added_open": 0, "foreign_refused": 0, "far_refused": 0, "non_venue": 0}
    geo = place_words(con, box)
    there = on_file(con, ["overture/" + p["id"] for p in places])
    # (2026-12-06) a site `jobs relay-swaps` took off a venue is never lent to it again (venue_facts website_refused,
    # layer 'repair': not a layer's fact, so no undo or relay restore drops it)
    refused = {(r[0], r[1]) for r in con.execute("SELECT venue_id, value FROM venue_facts WHERE field='website_refused'")}
    brands = {}
    for p in places:
        v = idx.match(p["name"], p["lat"], p["lon"], OVERTURE_M)
        if not v:
            twins = [x for _, x in idx.near(p["lat"], p["lon"], TWIN_M) if _twin_name(p["name"], x["name"], geo)]
            if len(twins) == 1:
                v = twins[0]
                v["_twin"] = True
                out["matched_twin"] += 1
        ref = f"{p['id']} {p['dataset']}"
        # (2026-12-06, board #270) never a site of the name's brand in another country (foreign_site)
        here = {"name": v["name"] if v else p["name"], "lat": p["lat"], "lon": p["lon"]}
        if v and v.get("_twin"):
            v.pop("_twin")      # lent to a twin: the website must carry the venue's own name (a neighbour of a
            fit = [u for u in p["sites"] if _site_fits(u, v["name"])]                # shared word lent nothing)
        else:
            fit = [u for u in p["sites"] if _site_fits(u, p["name"], *([v["name"]] if v else []))]
        site = next((u for u in fit if not foreign_site(u, here) and not foreign_site(u, {**here, "name": p["name"]})
                     and not (v and (v["venue_id"], refused_key(u)) in refused)), None)
        # (counted only where a site would have been lent: none on file or only a page)
        out["foreign_refused"] += bool(fit) and site is None and not (v and v.get("website") and _own_site(
            v["website"] if "//" in v["website"] else "http://" + v["website"]))
        if v:
            out["matched"] += 1
            old = v.get("website")
            # none, or only a social / directory page (kept in website_prev); a schemeless own site is still own
            # (an own site on file is never replaced here). (2026-12-06) A page on file is replaced only by a site
            # whose stored pages do not place it far from the venue (far_by_pages, the rule of `jobs wrong-site`)
            if again and old:
                site = None
            if site and old and not _own_site(old if "//" in old else "http://" + old) and \
                    far_by_pages(con, v, site):
                out["far_refused"] += 1
                site = None
            if site and not _own_site(old if not old or "//" in old else "http://" + old):
                con.execute("UPDATE venues SET website=? WHERE venue_id=? AND (website IS NULL OR website='' OR "
                            "website=?)", (site, v["venue_id"], old or ""))
                if old:
                    _fact(con, v["venue_id"], "website_prev", old, "overture", release, ref)
                    out["websites_replaced"] += 1
                _fact(con, v["venue_id"], "website", site, "overture", release, ref)
                v["website"] = site
                out["websites"] += 1
            if p["phone"] and v["venue_id"] not in phones:
                _fact(con, v["venue_id"], "phone", p["phone"], "overture", release, ref)
                phones.add(v["venue_id"])
                out["phones"] += 1
            if p["socials"] and not v.get("website"):
                _fact(con, v["venue_id"], "socials", json.dumps(p["socials"][:4]), "overture", release, ref)
                out["socials"] += 1
            continue
        if "overture/" + p["id"] in there or p["conf"] < NEW_MIN_CONF or not p["open"] or p["cat"] not in AMENITY:
            continue
        if non_venue_org(p["name"]):
            out["non_venue"] += 1         # (2026-12-06) an association, a tourism office, a festival: not a venue
            continue
        covered = city_idx.near(p["lat"], p["lon"], COVER_M)
        if not site and not (covered and p["conf"] >= NO_SITE_MIN_CONF and not _CORPORATE.search(p["name"])):
            continue
        if V.tile_of(p["lat"], p["lon"]) not in loaded:
            out["unloaded_tile"] += 1
            continue
        if not (any(d <= CITY_M and _resembles(p["name"], x["name"], geo) for d, x in covered) if covered
                else p["conf"] >= OPEN_MIN_CONF):
            out["uncorroborated"] += 1
            continue
        hosts = {host_of(u) for u in p["sites"]} - {""}       # any own site of the record, fitting or not
        if any(_resembles(p["name"], x["name"], geo) or host_of(x.get("website")) in hosts
               for _, x in idx.near(p["lat"], p["lon"], DUP_M)):
            out["dup_skipped"] += 1
            continue
        if not _scope.in_us(p["lat"], p["lon"]):
            out["outside_us"] = out.get("outside_us", 0) + 1     # (2026-11-27) US only
            continue
        vid = "overture/" + p["id"]
        bk = V.brand_key_for(p["name"], p["brand"])
        brands[bk] = p["brand"] or p["name"]
        row = {"venue_id": vid, "name": p["name"][:200], "norm_name": _brands.norm_name(p["name"]), "brand_key": bk,
               "amenity": AMENITY[p["cat"]], "cuisine": None, "lat": p["lat"], "lon": p["lon"],
               "cell": store.cell_of(p["lat"], p["lon"]), "website": site, "opening_hours": None,
               "addr": p["addr"] or "", "source": "overture", "fetched_at": store.now_iso()}
        con.execute(V._INSERT, [row[c] for c in V._COLS])
        # (plan PR 19) the venue's H3 cell, from the point just written (a deferred write: no read here)
        con.execute("UPDATE venues SET h3=? WHERE venue_id=?", (store.h3_cell(p["lat"], p["lon"]), vid))
        _fact(con, vid, "added", p["id"], "overture", release, ref)
        if p["phone"]:
            _fact(con, vid, "phone", p["phone"], "overture", release, ref)
            phones.add(vid)
        if not site and p["socials"]:
            _fact(con, vid, "socials", json.dumps(p["socials"][:4]), "overture", release, ref)
        idx.add(row)
        out["added"] += 1
        out["added_no_site"] += not site
        out["added_open"] += not covered
    V._upsert_brands(con, {k: n for k, n in brands.items() if k})
    return out


def refused_key(url: str) -> str:
    """The key a refused website is stored under (venue_facts website_refused): its host, `www.` folded."""
    return host_of(url if "//" in (url or "") else "http://" + (url or "")).removeprefix("www.")


def far_by_pages(con, v: dict, site: str) -> bool:
    """(2026-12-06, board #270) The stored pages of `site` (page_snapshot and site_page; no fetch) place it far from
    venue v by the far_site rule of `jobs wrong-site` (#118: a far ZIP or "<city>, <ST>" AND phones none of which is
    local; tiers.far_site). False when nothing of the site is stored: the site check reads the page later."""
    from . import lineage, site_pages, tiers
    key = tiers.site_key(site if "//" in site else "http://" + site)
    if not key or con is None:
        return False
    # (review) read past apply_tile's _Deferred: a read through it flushes the tile's pending writes and holds the
    # write lock for the rest of the tile's matching. Nothing read here is written by the tile run
    con = getattr(con, "con", con)
    pages = {u: t for u, (t, _at) in site_pages.texts_for_sites(con, [key]).items()}
    try:
        newest: dict[str, tuple[str, str]] = {}
        for u, h, at in con.execute("SELECT url, hash, at FROM page_snapshot WHERE url LIKE ?", (f"%{key}%",)):
            if tiers.site_key(u) == key and (u not in newest or str(at or "") >= newest[u][1]):
                newest[u] = (h, str(at or ""))
        for u, (h, _at) in newest.items():
            t = lineage.snapshot_text(con, h)
            if t:
                pages[u] = t
    except sqlite3.Error:
        pass
    if not pages:
        return False
    cur = con.execute("SELECT * FROM venues WHERE venue_id=?", (v.get("venue_id"),))
    row = cur.fetchone()
    venue = {**(dict(zip([c[0] for c in cur.description], row)) if row else {}),
             **{k: v[k] for k in ("venue_id", "name", "lat", "lon") if k in v}}
    got = [(u, pages[u]) for u in sorted(pages, key=tiers._site_order(None))[:tiers.SITE_PAGES_MAX]]
    if not tiers.site_places(got, float(venue["lat"]), float(venue["lon"]))["far"]:
        return False                       # (as wrong_site.plan: no far place stated, no identity_ctx read)
    return tiers.site_identity(venue, got, tiers.identity_ctx(con, venue, key)).get("why") == "far_site"


def dohmh_rows(max_age_d: int = 0) -> list[dict]:
    """One row per DOHMH establishment: camis, dba, phone, lat, lon, last (inspection date), closed (the latest
    inspection closed it and nothing re-opened it since)."""
    base = _soda("dohmh_establishments", DOHMH_URL, {
        "$select": "camis,dba,phone,latitude,longitude,max(inspection_date) AS last",
        "$group": "camis,dba,phone,latitude,longitude", "$order": "camis"}, max_age_d)
    acts = _soda("dohmh_closures", DOHMH_URL, {
        "$select": "camis,action,max(inspection_date) AS d", "$group": "camis,action", "$order": "camis,action",
        "$where": "upper(action) like '%CLOSED BY DOHMH%' OR upper(action) like '%RE-OPENED%'"}, max_age_d)
    shut, reopened = {}, {}
    for a in acts:
        d = reopened if "RE-OPENED" in a["action"].upper() else shut
        d[a["camis"]] = max(a["d"], d.get(a["camis"], ""))
    by: dict[str, dict] = {}
    for r in base:
        if r.get("latitude") in (None, "0", "0.0") or not r.get("dba"):
            continue
        if r["camis"] not in by or r["last"][:10] > by[r["camis"]]["last"]:
            c = r["camis"]
            by[c] = {"camis": c, "name": r["dba"], "phone": _phone(r.get("phone")), "lat": float(r["latitude"]),
                     "lon": float(r["longitude"]), "last": r["last"][:10],
                     "closed": shut.get(c, "")[:10] if shut.get(c, "")[:10] == r["last"][:10] and
                     shut[c] > reopened.get(c, "") else None}
    return [x for x in by.values() if abs(x["lat"]) > 1]


def apply_dohmh(con, rows: list[dict], release: str, box) -> dict:
    """Matched venues: last_inspected, a phone where none is known, possibly_closed when DOHMH closed them. Map
    venues where DOHMH covers the ground but lists nothing of a resembling name nearby, and that no open Overture
    place matched (run apply_overture first): possibly_closed. Caller commits."""
    here = _venues_in(con, box)
    idx = Index(here)
    phones = {r[0] for r in con.execute("SELECT venue_id FROM venue_facts WHERE field='phone'")}
    out = {"establishments": len(rows), "matched": 0, "phones": 0, "closed_by_dohmh": 0, "absent": 0}
    seen_open = {r[0] for r in con.execute("SELECT venue_id FROM venue_facts WHERE layer='overture'")}
    closed: dict[str, tuple[dict, dict]] = {}
    last: dict[str, tuple[str, str]] = {}
    for r in rows:
        v = idx.match(r["name"], r["lat"], r["lon"], CITY_M)
        if not v:
            continue
        out["matched"] += 1
        if r["last"] >= last.get(v["venue_id"], ("",))[0]:
            last[v["venue_id"]] = (r["last"], r["camis"])
        if r["phone"] and v["venue_id"] not in phones:
            _fact(con, v["venue_id"], "phone", r["phone"], "dohmh", release, r["camis"])
            phones.add(v["venue_id"])
            out["phones"] += 1
        if r["closed"]:
            closed[v["venue_id"]] = (v, r)
    for vid, (d, camis) in last.items():
        _fact(con, vid, "last_inspected", d if d > "1900-01-01" else "not_yet", "dohmh", release, camis)
    city = Index({"venue_id": x["camis"], "name": x["name"], "lat": x["lat"], "lon": x["lon"]} for x in rows)
    open_camis = {x["camis"] for x in rows if not x["closed"]}
    for vid, (v, r) in closed.items():      # not when another, open, record of that name is there (a new permit)
        if not any(x["venue_id"] in open_camis and _resembles(v["name"], x["name"])
                   for _, x in city.near(v["lat"], v["lon"], CITY_M)):
            _fact(con, vid, "possibly_closed", f"closed_by_dohmh:{r['closed']}", "dohmh", release, r["camis"])
            out["closed_by_dohmh"] += 1
    for v in here:
        if v["source"] != "osm" or v["venue_id"] in seen_open:     # an open Overture place matched it: not absent
            continue
        near = city.near(v["lat"], v["lon"], ABSENT_M)
        if len(near) >= COVERED_N and not any(_resembles(v["name"], x["name"]) for _, x in near):
            _fact(con, v["venue_id"], "possibly_closed", "not_in_dohmh", "dohmh", release, None)
            out["absent"] += 1
    return out


def sla_rows(max_age_d: int = 0) -> list[dict]:
    rows = _soda("sla_active", SLA_URL, {
        "$select": "licensepermitid,description,legalname,dba,georeference", "$order": "licensepermitid",
        "$where": "premisescounty in (%s) AND description in (%s)" % (
            ",".join(f"'{c}'" for c in NYC_COUNTIES), ",".join("'%s'" % k.replace("'", "''") for k in SLA_KINDS))},
        max_age_d)
    return [{"id": r["licensepermitid"], "name": r.get("dba") or r["legalname"], "kind": r["description"],
             "lon": r["georeference"]["coordinates"][0], "lat": r["georeference"]["coordinates"][1]}
            for r in rows if r.get("georeference") and (r.get("dba") or r.get("legalname"))]


def apply_sla(con, rows: list[dict], release: str, box) -> dict:
    """Matched venues get alcohol=<licence kind>. Caller commits."""
    idx = Index(_venues_in(con, box))
    n = 0
    for r in rows:
        v = idx.match(r["name"], r["lat"], r["lon"], CITY_M)
        if v:
            _fact(con, v["venue_id"], "alcohol", r["kind"], "sla", release, r["id"])
            n += 1
    return {"licences": len(rows), "matched": n}


def _in_nyc(box) -> bool:
    """The city lists apply only where the box touches New York City."""
    s, w, n, e = box
    ns, nw, nn, ne = NYC_BOX
    return s < nn and n > ns and w < ne and e > nw


def run(box, dry_run: bool = False) -> dict:
    """All three layers over the box; Overture's only adds and fills blanks (apply_overture `again`), the city lists'
    facts are replaced. Dry run: everything inside one transaction that is rolled back."""
    con = store.connect()
    t0, out = time.monotonic(), {}
    s, w, n, e = box
    count = "SELECT COUNT(*), SUM(website IS NOT NULL AND website != '') FROM venues WHERE lat BETWEEN ? AND ? AND " \
            "lon BETWEEN ? AND ?"
    out["before"] = list(con.execute(count, (s, n, w, e)).fetchone())
    path, rel = overture_file(box)
    places = overture_places(path)
    nyc = _in_nyc(box)
    dohmh, sla = (dohmh_rows(), sla_rows()) if nyc else ([], [])
    today = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    try:
        out["overture"] = {**apply_overture(con, places, rel, box, dohmh, again=True), "release": rel}
        if nyc:
            out["dohmh"] = {"undo": undo(con, "dohmh", box), **apply_dohmh(con, dohmh, today, box), "release": today}
            out["sla"] = {"undo": undo(con, "sla", box), **apply_sla(con, sla, today, box), "release": today}
        out["after"] = list(con.execute(count, (s, n, w, e)).fetchone())
    finally:
        con.rollback() if dry_run else con.commit()
    out["wall_s"] = round(time.monotonic() - t0, 1)
    return out


# ------------------------------------------------------------------------------------------- automatic, per map tile
_tile_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()
_cli_slots = threading.BoundedSemaphore(2)        # Overture downloads at a time (a wide ask loads up to 64 tiles)
# (2026-12-22, docs/DECISIONS.md "The crawl reads as many areas as the Mac has room for") shared by all batches: with
# one batch at a time, 16 areas read hardly more than 4
_check_slots = threading.BoundedSemaphore(CHECK_CONCURRENCY)
_logged: set[str] = set()


def _log_once(msg: str) -> None:
    if msg not in _logged:
        _logged.add(msg)
        print(f"  ! venue layers: {msg}", file=sys.stderr, flush=True)


def _age_s(iso: str | None) -> float:
    try:
        return time.time() - datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return float("inf")


class _Deferred:
    """A connection whose reads go through and whose writes wait for the next read or flush(): the matching in
    between runs without the database's write lock (a dense Manhattan tile: ~5 s of name matching)."""

    def __init__(self, con):
        self.con, self.ops, self.lock_s, self.since = con, [], 0.0, None

    def execute(self, sql: str, args=()):
        if re.match(r"\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I):
            self.ops.append((sql, args))
            return None
        self.flush(commit=False)
        return self.con.execute(sql, args)

    def flush(self, commit: bool = True) -> None:
        if self.ops and self.since is None:
            self.since = time.monotonic()            # the write transaction opens here
        for sql, args in self.ops:
            self.con.execute(sql, args)
        self.ops.clear()
        if commit:
            self.con.commit()
            if self.since is not None:
                self.lock_s = max(self.lock_s, time.monotonic() - self.since)
            self.since = None


def apply_tile(con, tile: str) -> dict:
    """The layers over one loaded map tile. (2026-12-25, docs/DECISIONS.md "A re-lay only adds") Over a tile laid before
    they add venues and fill blanks: no venue is removed, no name, address or website on file changes. The city lists'
    facts are replaced. Downloads, parsing and matching run outside any write transaction; each layer's writes are a
    short transaction of their own (`lock_s`: the longest)."""
    box = V.tile_bounds(tile)
    t0 = time.monotonic()
    with _cli_slots:
        path, rel = cached_food(region_of(tile)) if getattr(_offline, "on", False) else overture_food(region_of(tile))
    places = overture_places(path, box)
    nyc = _in_nyc(box)
    age = CITY_OFFLINE_MAX_AGE_D if getattr(_offline, "on", False) else CITY_MAX_AGE_D
    dohmh, sla = (dohmh_rows(age), sla_rows(age)) if nyc else ([], [])
    t1 = time.monotonic()
    today = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    own = (box[0], box[1], box[2] - 1e-9, box[3] - 1e-9)    # undo is inclusive; a tile owns its south and west edges
    # (2026-12-14, atlas/fsq.py) Foursquare OS Places after Overture, from the local US extract when one is on disk:
    # it fills only what OSM and Overture left
    from . import fsq as _fsq
    fsq_rel = _fsq.latest_local() if FSQ_AUTO else None
    d = _Deferred(con)
    try:
        t = time.monotonic()
        again = con.execute("SELECT 1 FROM venue_facts WHERE layer IN ('overture','fsq') AND venue_id IN (SELECT venue_id "
                            "FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?) LIMIT 1",
                            (own[0], own[2], own[1], own[3])).fetchone() is not None
        out = {"undo": {x: undo(con, x, own) for x in (("dohmh", "sla") if nyc else ())}}
        con.commit()
        d.lock_s = time.monotonic() - t
        out["overture"] = apply_overture(d, places, rel, box, dohmh, again)
        d.flush()
        if nyc:
            out["dohmh"] = apply_dohmh(d, dohmh, today, box)
            d.flush()
            out["sla"] = apply_sla(d, sla, today, box)
        d.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"layers:{tile}", json.dumps(
            {"status": "ok", "at": store.now_iso(), "release": rel})))
        d.flush()
    except BaseException:
        con.rollback()
        raise
    if fsq_rel:
        out["fsq"] = _fsq.apply_tile(con, tile, fsq_rel, again=again)     # (its own short transaction)
    return {**out, "release": rel, "fetch_s": round(t1 - t0, 2), "apply_s": round(time.monotonic() - t1, 2),
            "lock_s": round(d.lock_s, 3)}


def ensure_tiles(tiles, check_wall_s: float = CHECK_WALL_S) -> dict:
    """Lay the layers over each loaded tile whose last run is older than its OSM load (a refresh re-runs it), then
    check the tiles' unchecked Overture websites for up to check_wall_s. A failed run (no uvx, offline) leaves the
    tile OSM-only, is logged once and tried again after RETRY_S. One caller per tile at a time in this process: a
    discovery job waits here for the tile fetcher's run. Returns {"applied": {tile: counts}, "failed": {tile:
    error}, "check": {...}}. Never raises."""
    out: dict = {"applied": {}, "failed": {}, "check": {"due": 0, "checked": 0, "ok": 0, "fail": {}}}
    if not AUTO or not tiles:
        return out
    deadline = time.monotonic() + check_wall_s
    con = V._own_con()
    try:
        for t in dict.fromkeys(tiles):
            with _guard:
                lock = _tile_locks.setdefault(t, threading.Lock())
            with lock:
                row = con.execute("SELECT status, fetched_at FROM venue_tiles WHERE tile=?", (t,)).fetchone()
                if not row or row["status"] != "ok":
                    continue
                m = con.execute("SELECT v FROM meta WHERE k=?", (f"layers:{t}",)).fetchone()
                mk = json.loads(m[0]) if m else {}
                due = not mk or (mk.get("status") == "ok" and (mk.get("at") or "") < (row["fetched_at"] or "")) or \
                    (mk.get("status") != "ok" and _age_s(mk.get("at")) > RETRY_S)
                if due:
                    try:
                        out["applied"][t] = apply_tile(con, t)
                    except Exception as ex:  # noqa: BLE001 - the map works without the layers
                        err = store.err(ex)[:200]
                        out["failed"][t] = err
                        _log_once(f"tile left OSM-only, retried in {RETRY_S // 3600} h ({err})")
                        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"layers:{t}", json.dumps(
                            {"status": "failed", "at": store.now_iso(), "error": err})))
                        con.commit()
                c = check_sites(con, V.tile_bounds(t), deadline)
                for k in ("due", "checked", "ok"):
                    out["check"][k] += c[k]
                for k, n in c["fail"].items():
                    out["check"]["fail"][k] = out["check"]["fail"].get(k, 0) + n
    except Exception as ex:  # noqa: BLE001
        out["error"] = f"{type(ex).__name__}: {ex}"[:200]
    finally:
        con.close()
    return out


# ---------------------------------------------------------------------------------------- website liveness check
# A website Overture lends is the sweep's only way to a venue the map gives none, and a quarter of them were stale in
# the PR #5 review (dead, bot walls, parked, expired domains serving gambling spam, generated listing pages). The
# sweep reads it only after one GET by our own fetcher (verify._get: honest User-Agent, robots.txt, public addresses
# only, the never-fetch list on every hop) found it live and the venue's own: the page names the venue and gives its
# street or phone or reads like a place to eat or drink, and is not a parked, closed or spam page.
# (2026-11-18) a website attached by name alone (a guide's or an agent's claim, layer 'claimed': claim_website) is
# checked the same way before anything reads it: a namesake's site fails the location agreement (page_verdict)
# (2026-12-04) and one the site finder wrote (layer 'sitefinder', atlas/site_finder.py): it writes its own 'ok' check,
# so this only matters once a later check of that address fails
UNCHECKED_SQL = ("(venues.source IN ('overture','fsq') OR EXISTS (SELECT 1 FROM venue_facts f WHERE "
                 "f.venue_id=venues.venue_id AND f.field='website' AND f.layer IN ('overture','claimed','sitefinder',"
                 "'fsq') AND f.value=venues.website)) AND NOT "
                 "EXISTS (SELECT 1 "
                 "FROM venue_facts c WHERE c.venue_id=venues.venue_id AND c.field='site_check' AND c.value='ok' AND "
                 "c.release=venues.website)")


def claim_website(con, venue_id: str, site: str, ref: str) -> bool:
    """Give a venue with no website one found by its name (a guide's venue_website, an own-looking page a deal was
    confirmed on), with fact website/'claimed' so UNCHECKED_SQL holds it back until check_sites has found it the
    venue's own and in the venue's place. True when it was set (the caller commits)."""
    if not con.execute("UPDATE venues SET website=? WHERE venue_id=? AND (website IS NULL OR website='')",
                       (site, venue_id)).rowcount:
        return False
    con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                (venue_id, "website", site, "claimed", str(ref or "")[:120], None, store.now_iso()))
    return True


PARKED = re.compile(r"domain (?:name )?(?:is |may be )?for sale|buy this domain|this domain (?:has expired|is parked|is "
                    r"available|name has expired)|parked (?:free|domain|by)|domain parking|hugedomains|afternic|"
                    r"sedoparking|this (?:site|website|store|shop|account) (?:is|has been) (?:suspended|unavailable|"
                    r"disabled|deactivated)|(?:web)?site (?:has )?expired|domain has expired|renew (?:this|your) "
                    r"domain|future home of|launching soon|site (?:is )?coming soon|under construction", re.I)
# (2026-12-06, an internal note (not published)) The registrar's parking stub: the whole answer is one script that sends the
# browser to /lander (the parking page itself, never fetched by us). 141 of 189 sampled `script_only` sites that
# answered were this page, filed as "shows nothing without scripts"; the four /lander pages read all load the
# registrar's parking script. Strict on purpose (review): the pattern is anchored at both ends, so the script must be
# the whole document; only one external script tag (a CDN's beacon) may follow it. A page with any element or text of
# its own is not caught. The length test in lander_stub runs first and is load-bearing: the pattern alone is
# quadratic on a long run of whitespace.
LANDER_STUB = re.compile(r"\A\s*(?:<!DOCTYPE html>)?\s*<html>\s*<head>\s*<script>\s*window\.onload\s*=\s*function\s*\(\)"
                         r"\s*\{\s*window\.location\.href\s*=\s*\"/lander(?:\?[^\"<>]{0,300})?\"\s*;?\s*\}\s*;?\s*</script>"
                         r"\s*</head>\s*</html>\s*(?:<script\b[^<>]{0,400}\bsrc=[^<>]{0,400}>\s*</script>\s*)?\Z", re.I)
LANDER_STUB_CHARS = 1000


def lander_stub(raw: str | None) -> bool:
    """A page that is only the parking redirect to /lander (see LANDER_STUB)."""
    return bool(raw) and len(raw) < LANDER_STUB_CHARS and bool(LANDER_STUB.match(raw))


CLOSED = re.compile(r"permanently closed|closed permanently|(?:have|has) (?:officially )?closed (?:our|its) doors|"
                    r"closed for good", re.I)
_SPAM_WORDS = (r"slots?|casinos?|togel|judi|gacor|poker|baccarat|sbobet|maxwin|jackpot|sportsbook|betting|"
               r"bandar|situs|deposit|escort|viagra|cialis|replica|payday loans?")
SPAM = re.compile(rf"\b(?:{_SPAM_WORDS})\b", re.I)
# (2026-12-25, docs/DECISIONS.md "A hijacked site") more of the same words, and phrases no restaurant prints in Chinese,
# Thai, Russian, Korean and Japanese (betting, slots, lottery, casino names): one of those is enough
_HIJACK = re.compile(rf"\b(?:{_SPAM_WORDS}|slot777|slot88|roulette|jackpots|sportsbooks|escorts|bitcoin|porn|glücksspiel\w*)\b", re.I)
_HIJACK_PHRASE = re.compile("博彩|娱乐城|娛樂城|棋牌|彩票|老虎机|老虎機|百家乐|百家樂|王者信用|信用网|投注|开户|真人视讯|体育平台|"
                            "สล็อต|บาคาร่า|คาสิโน|เว็บตรง|แทงบอล|หวย|казино|카지노|토토사이트|바카라|オンラインカジノ")


def hijacked(text: str | None) -> bool:
    """The page is gambling or drug spam now: three of those words, or one foreign phrase, and not one word a place to eat
    or drink prints (discover._HOSPITALITY). Spam hidden in a restaurant's own page is not it. Pure."""
    from . import discover
    t = text or ""
    return bool(_HIJACK_PHRASE.search(t) or len({w.lower() for w in _HIJACK.findall(t)}) >= 3) and \
        not discover._HOSPITALITY.search(t)


from ..livefetch import BOT_WALL, UNREACHED_RETRY_D, said  # noqa: E402  (one list: the fetcher refuses a challenge page by its title)


_ADDR_TAIL = re.compile(r",\s*([A-Za-z][A-Za-z .'-]{2,40})(?:,\s*[A-Z]{2}(?:\s+(\d{5}))?)?(?:,\s*USA)?\s*$")
_NYC_BOROUGHS = {"new york", "brooklyn", "queens", "bronx", "staten island", "manhattan", "long island city", "astoria"}
_PLACE_GENERIC = {"downtown", "midtown", "uptown", "chinatown", "little italy", "old town", "city center", "north end",
                  "south end", "east side", "west side", "the village", "harbor", "waterfront", "university"}


PHONES_NEAR_SQL = ("SELECT f.value FROM venues v CROSS JOIN venue_facts f ON f.venue_id=v.venue_id AND f.field='phone' "
                   "WHERE v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ? ORDER BY f.layer, f.rowid LIMIT 400")


def place_terms(lat: float, lon: float, addr: str | None = None) -> dict:
    """Where a venue is, offline (DB only, never fetches), for page_verdict's location agreement:
    {"names": city and neighbourhood names, "zips": ZIP codes of the venues within 3 km}. Names come from the venue's
    own address ("..., Cambridge"), the city tails of nearby venues' addresses ("..., Hoboken, NJ 07030"), the place
    nodes on the map within 2.5 km and the area label cached for the square; a New York borough adds "new york"."""
    names, zips, codes = set(), set(), set()
    m = _ADDR_TAIL.search(str(addr or ""))
    if m:
        names.add(m.group(1).strip().lower())
    try:
        for n in V.nearby(lat, lon, 3000)[:300]:
            m = _ADDR_TAIL.search(n.get("addr") or "")
            if m:
                if m.group(2):
                    zips.add(m.group(2))
                if n["distance_m"] <= 2000:
                    names.add(m.group(1).strip().lower())
        names.update(pl["name"].lower() for pl in V.places_near(lat, lon, 2500))
        d = 3000 / 111_000          # area codes of the phones the map and the city layers give venues within ~3 km
        # (2026-12-07, "Several areas onboarded at once") the same rows as before, found from the venues in the box
        # instead of from every phone on file: the old form (venue_facts by field, each joined to its venue) read all
        # 117,569 phone facts per call (0.1-0.5 s of CPU per checked venue, most of an onboarding's CPU). The ORDER BY
        # is that form's own order (the field index: layer, then rowid), so the 400 kept in a dense box are the same
        for (ph,) in store.connect().execute(PHONES_NEAR_SQL, (lat - d, lat + d, lon - 1.3 * d, lon + 1.3 * d)):
            ph = re.sub(r"\D", "", str(ph))[-10:]
            if len(ph) == 10:
                codes.add(ph[:3])
        lbl = V._meta_get(V._label_key(lat, lon))
        if lbl and not lbl.startswith("near "):
            names.update(x.strip().lower() for x in lbl.split(",")[:2])
    except Exception:  # noqa: BLE001 - an older map layer: what we have
        pass
    if names & _NYC_BOROUGHS:
        names.update(("new york", "nyc"))
    names = {n.removeprefix("downtown ").strip() for n in names}
    return {"names": sorted(n for n in names if (len(n) >= 4 or n == "nyc") and n not in _PLACE_GENERIC),
            "zips": sorted(zips), "codes": sorted(codes)}


def placed(raw: str, low: str, v: dict, url: str = "") -> bool:
    """The page agrees with where venue v is: it names the venue's city or neighbourhood, prints a ZIP code of its
    area, or a phone number in the venue's area code (v["places"] from place_terms, v["phone"]); structured data
    (JSON-LD) and a place name in the site's own host (mathildebrooklyn.com) count. A site found by name is trusted only with this, or with the venue's street or phone on it:
    Overture lent hongkongharvard.com (a Cambridge MA restaurant) to six "Hong Kong" venues in New York and San
    Diego, and the check passed them on name + "reads like a restaurant" (2026-11-17)."""
    from . import verify
    pl = v.get("places") or {}
    ld = " ".join(re.findall(r"<script[^>]+ld\+json[^>]*>(.*?)</script>", raw[:400_000], re.I | re.S))
    hay = f"{low} {verify._fold(ld)}"
    if any(re.search(rf"\b{re.escape(n)}\b", hay) for n in pl.get("names") or ()):
        return True
    host = re.sub(r"[^a-z0-9]", "", host_of(url))
    if host and any(len(k) >= 5 and k in host for k in (re.sub(r"[^a-z0-9]", "", n) for n in pl.get("names") or ())):
        return True                                      # mathildebrooklyn.com, napolishobokenpizza.com
    if set(re.findall(r"\b\d{5}\b", hay)) & set(pl.get("zips") or ()):
        return True
    ph = re.sub(r"\D", "", str(v.get("phone") or ""))[-10:]
    return len(ph) == 10 and ph[:3] in set(re.findall(r"\(?\b([2-9]\d{2})\)?[\s.-]{0,2}\d{3}[\s.-]\d{4}\b", hay))


# ... and a verdict younger than CHECK_RETRY_S (any failure verdict, 'closed' too): the sweep does not read that
# address again before then (the check fetches it again after CHECK_RETRY_S). 'unreached' stands UNREACHED_RETRY_D days:
# each of its counted tries is a new request
NO_SITE_RECENT_SQL = ("EXISTS (SELECT 1 FROM venue_facts z WHERE z.venue_id=venues.venue_id AND z.field='site_check' "
                      "AND z.release=venues.website AND z.value LIKE 'fail:%' AND z.value != 'fail:busy' AND z.at > "
                      "strftime('%Y-%m-%dT%H:%M:%S', 'now', CASE z.value WHEN 'fail:unreached' THEN "
                      f"'-{UNREACHED_RETRY_D} days' ELSE '-{CHECK_RETRY_S // 86400} days' END))")


def unusable(p, url: str) -> str | None:
    """'fail:<why>' when a fetched home page (verify._get result) is no usable website whoever it belongs to: no
    answer (busy / unreached / dead), refused (blocked), an excluded host, a bot wall, a parked or for-sale domain, spam, a closing
    notice, or a blank / script-only page; None when it is a readable page."""
    from . import discover, verify
    raw = p.text or ""
    if p.error or not raw:
        err = str(p.error or "empty")
        told = said(p.status, err, getattr(p, "throttled", False))
        if told == "wait" or p.status == 429 or "ReadTimeout" in err:
            # rate-limited (Squarespace, at bursts; its robots.txt too, or a 503 with Retry-After): again in
            # BUSY_RETRY_S. (2026-12-06, "A throttle is not a refusal") a robots.txt 429 was 'fail:blocked' below
            return "fail:busy"
        if told == "stop":
            return "fail:blocked"                        # the site's own word: a refusal, a bot wall, a robots.txt rule
        if p.status == 200:
            return "fail:empty"
        # a page that is not there (a 404), else nothing: no connection, TLS, a 5xx, a robots.txt we could not fetch
        return "fail:dead" if 300 <= p.status < 500 else "fail:unreached"
    final = getattr(p, "final_url", None) or url
    if not _own_site(final):
        return "fail:excluded_host"
    text = discover._visible(raw)
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
    title = verify._fold(m.group(1)) if m else ""
    for h in {host_of(final), host_of(url), "www." + host_of(final)}:      # a parked page prints its domain
        text, title = text.replace(h, ""), title.replace(h, "")
    text, title = re.sub(r"\s+", " ", text), re.sub(r"\s+", " ", title)
    head = f"{title} {text[:800]}"
    if BOT_WALL.search(head) and len(text) < 1500:
        return "fail:blocked"
    if PARKED.search(head) or (len(text) < 1000 and re.search(r"\bcoming soon\b", head, re.I)) or lander_stub(raw):
        return "fail:parked"
    if len(set(x.lower() for x in SPAM.findall(f"{title} {text[:5000]}"))) >= 3 or \
            hijacked(f"{title} {text}"):
        return "fail:spam"
    if CLOSED.search(text[:3000]):
        return "fail:closed"
    if len(text) < 150:
        return "fail:empty"                              # a script-only shell: the sweep could not read it either
    return None


def page_verdict(p, url: str, v: dict) -> str:
    """'ok' or 'fail:<why>' for one fetched home page (verify._get result) of venue v (name, addr, phone, places):
    `unusable` first; a page that names the venue is its own only with location agreement: the venue's street or
    phone on it, or `placed` (its city or neighbourhood, an area ZIP or area code); else 'fail:elsewhere'."""
    from . import discover, verify
    bad = unusable(p, url)
    if bad:
        return bad
    raw = p.text
    final = getattr(p, "final_url", None) or url
    text = discover._visible(raw)
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
    title = verify._fold(m.group(1)) if m else ""
    for h in {host_of(final), host_of(url), "www." + host_of(final)}:      # (as unusable: the domain is no name)
        text, title = text.replace(h, ""), title.replace(h, "")
    text, title = re.sub(r"\s+", " ", text), re.sub(r"\s+", " ", title)
    sq = verify._squash
    name = unicodedata.normalize("NFKD", v.get("name") or "").encode("ascii", "ignore").decode()   # Pokéworks
    og = " ".join(verify._fold(x) for x in re.findall(
        r"<meta[^>]+property=[\"']og:(?:site_name|title)[\"'][^>]*content=[\"']([^\"']{0,200})", raw, re.I))
    title = f"{title} {og}"                              # the name only in a logo image: og:site_name carries it
    allw = re.findall(r"[a-z0-9]+", verify._fold(name).replace("'", ""))
    words = [w for w in allw if w != "the"]
    full = "".join(words)
    fulls = {full, "".join(allw)}                        # "Yogurt On The Rocks" is printed with its "the"
    strong = [w for w in words if w not in verify._GENERIC and len(w) >= 3]
    in_title = len(full) >= 3 and (any(f in sq(title) for f in fulls) or
                                   (bool(strong) and all(w in sq(title) for w in strong)) or
                                   any(w in sq(title) for w in _words(name)))
    low = text[:60_000].lower()
    where = _street_or_phone(v, low)
    if not (in_title or (len(full) >= 4 and any(f in sq(text[:20_000]) for f in fulls))):
        # (local precision, 2026-11-20) the map misspells a name ("Ponchana" for Pochana Thai Kitchen, whose own
        # page prints its street "33-16 30th avenue"): the venue's street or phone on its own site is enough
        # (review of #41) the venue's street, or its phone beside a name close to the map's: a phone alone is not
        # enough (a Woodside Korean restaurant whose map phone is a bakery chain's branch got the bakery's site)
        same = verify.reg_domain(host_of(final)) == verify.reg_domain(host_of(url))
        ok = same and (V.street_on_page(v.get("addr"), low) or
                       (where and _name_near(name, f"{title} {text[:20_000]}", (url, final))))
        return "ok" if ok else "fail:not_venue"
    # the title names it and the address carries the name: its own site even where the page is all script (Wix)
    fits = in_title and _site_fits(final, name)
    md = re.search(r"<meta[^>]+name=[\"']description[\"'][^>]*content=[\"']([^\"']{0,400})", raw, re.I)
    eats = bool(discover._HOSPITALITY.search(f"{title} {verify._fold(md.group(1)) if md else ''} {text[:3000]}"))
    # where it is: placed (the page agrees with the venue's area), else unplaced (says nothing either way) or
    # elsewhere (prints only addresses of another region, or the same site is on a venue in another metro)
    located = (placed(raw, low, v, final) or not (v.get("far_twin") or elsewhere(raw, low, v))) and \
        not foreign_site(final, v)
    if verify.reg_domain(host_of(final)) != verify.reg_domain(host_of(url)):
        # forwards elsewhere: its street or phone, or a name-fit host that reads like a place to eat or drink (a
        # Little Rock bar "Town Pump" forwarded to a Montana convenience-store chain's townpump.com; review of #13)
        return "ok" if where or (fits and eats and located) else "fail:moved"
    if where:
        return "ok"
    if not (fits or eats):
        return "fail:not_venue"
    return "ok" if located else "fail:elsewhere"


_STATE_ZIP = re.compile(r"\b([A-Z]{2})\.?,?\s+(\d{5})(?:-\d{4})?\b")


# (local precision, 2026-11-20) a foreign country domain for a venue in the US: Overture gave a Brooklyn "Pizza
# Emporium" pizzaemporium.com.au (Grange, Queensland) and the check passed it on name + "reads like a restaurant"
FOREIGN_TLD = re.compile(r"\.(?:com?\.|org\.|net\.)?(?:au|uk|ca|nz|ie|de|fr|es|it|nl|be|mx|br|ar|jp|kr|cn|hk|sg|in|za|ae|"
                         r"ph|my|tw|th|pt|gr|se|no|dk|fi|pl|cz|at|ch|tr|il)$", re.I)


FOREIGN_HOST_WORDS = ("canada", "australia", "newzealand", "malaysia", "singapore", "philippines", "dubai")
# US places whose name ends in one of those words: La Cañada Flintridge, CA ("hillstreetcafelacanada.com")
US_PLACE_ENDINGS = ("lacanada",)


def _country_brand_host(h: str, name: str | None) -> bool:
    """(2026-12-06, board #270) The host is a brand's site for another country: the venue's name with a country
    word after it ("tacotimecanada.com", TacoTime's Canadian chain site, lent by Overture to a San Diego
    food truck "Taco Time Food Truck"; its promotions page was stored as the truck's deals). Only where the rest of the
    host fits the name (_site_fits) and the name does not carry the word itself ("Dabao Singapore",
    "Canada Steak Burger", "Little House Malaysian Kitchen" keep theirs); a host that merely contains a country word
    is not enough (saigonsingapore.com is a Portland restaurant's, mocaustralia.com a Los Angeles cafe's), nor the word
    first ("dubaishawarmacafe.com" names a kind of shawarma, not Dubai's branch). Words that name US places too
    (mexico, england, india as a cuisine) are left out, and so are hosts ending in a US place that ends in one of the
    words (US_PLACE_ENDINGS: "hillstreetcafelacanada.com" is in La Cañada Flintridge, California)."""
    if not name:
        return False
    label = re.sub(r"[^a-z0-9]", "", h.removeprefix("www.").split(".")[0])
    folded = re.sub(r"[^a-z0-9]", "", _ascii(name).lower())
    for w in FOREIGN_HOST_WORDS:
        if w in folded or not label.endswith(w) or label.endswith(US_PLACE_ENDINGS):
            continue
        rest = label[:-len(w)]
        if len(rest) >= 3 and _site_fits(f"http://{rest}.com", name):
            return True
    return False


def foreign_site(url: str, v: dict) -> bool:
    """The site's host is under another country's domain than the one the venue stands in (venues.country_of), or
    (2026-12-06) is the venue's name with another country's name added (_country_brand_host), for a US venue."""
    from . import verify
    h = host_of(url or "")
    m = FOREIGN_TLD.search(h) if h else None
    if not h or verify._in(h, verify.SHARED_HOSTS):
        return False
    brand_host = not m and _country_brand_host(h, v.get("name"))
    if not m and not brand_host:
        return False
    try:
        cc = V.country_of(float(v["lat"]), float(v["lon"]))
    except (KeyError, TypeError, ValueError):
        return False
    if brand_host:
        return cc == "US"
    tld = h.rsplit(".", 1)[-1].upper()
    # (US venues only: a UK chain's .co.uk site serves its Dublin branch too)
    return cc == "US" and {"UK": "GB"}.get(tld, tld) != cc


def elsewhere(raw: str, low: str, v: dict) -> bool:
    """(2026-11-18, review of #20) The page places the business in another region: it prints US addresses
    ("Beaverton, OR 97005", "Cambridge, MA 02138", "Escondido, CA 92025") and none is in the venue's area (an area
    ZIP, or a ZIP of the same 3-digit sectional centre as one), or phone numbers none of which has an area code of
    the venue's area (place_terms "codes"). A page that prints no address says nothing here:
    most small venues' home pages are a logo, a menu link and an Instagram feed (18 of 40 real sites failed on
    that alone)."""
    pl = v.get("places") or {}
    zips, codes = set(pl.get("zips") or ()), set(pl.get("codes") or ())
    ld = " ".join(re.findall(r"<script[^>]+ld\+json[^>]*>(.*?)</script>", raw[:400_000], re.I | re.S))
    text = f"{low} {ld}"
    seen = {z for _st, z in _STATE_ZIP.findall(text.upper())}
    if zips and seen and not (seen & zips) and not ({z[:3] for z in seen} & {z[:3] for z in zips}):
        return True
    # its phone numbers, none in an area code of the venue's area (PizzaTime's five Washington branches, "(360)
    # 650-0555", on a Brooklyn "Pizza Time"); toll-free numbers say nothing
    tel = {a for a in re.findall(r"\(?\b([2-9]\d{2})\)?[\s.-]{0,2}\d{3}[\s.-]\d{4}\b", text)
           if not re.match(r"8(?:00|33|44|55|66|77|88)$", a)}
    return bool(codes and tel) and not (tel & codes)


def far_twin(con, venue_id: str, lat: float, lon: float, website: str) -> bool:
    """The venue's website's registrable domain is also the website of a venue more than FAR_TWIN_M away (Overture
    lent hongkongharvard.com to six "Hong Kong" venues in New York and San Diego; a chain's site is on every
    branch): the site must then agree on the venue's place (placed) to be this venue's own."""
    from .tiers import site_key          # (2026-12-22) on a shared platform the tenant's site, not the platform
    dom = site_key(website)
    if not dom:
        return False
    for r in con.execute("SELECT website, lat, lon FROM venues WHERE website LIKE ? AND venue_id != ?",
                         (f"%{dom}%", venue_id)):
        if site_key(r["website"]) == dom and store.haversine_m(lat, lon, r["lat"], r["lon"]) > FAR_TWIN_M:
            return True
    return False


FAR_TWIN_M = 80_000
# a contact / locations / about page of the same site, read when the home page does not say where the venue is
_PLACE_LINK = re.compile(r"contact|locations?|find-?us|visit|directions|about|hours|info|stores?", re.I)


def place_links(raw: str, base: str, n: int = 2) -> list[str]:
    """Up to n same-site links whose address or text reads like a contact, locations or about page."""
    from urllib.parse import urljoin
    from . import verify
    out = []
    for href, label in re.findall(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", raw[:400_000], re.I | re.S):
        u = urljoin(base, verify._html.unescape(href.strip()))
        if not re.match(r"^https?://", u) or verify.reg_domain(host_of(u)) != verify.reg_domain(host_of(base)) or \
                re.search(r"\.(?:pdf|jpe?g|png|gif)(?:\?|$)", u, re.I) or u.rstrip("/") == base.rstrip("/"):
            continue
        if _PLACE_LINK.search(u.rsplit("/", 2)[-2] + "/" + u.rsplit("/", 1)[-1]) or \
                _PLACE_LINK.search(re.sub(r"<[^>]+>", " ", label)[:60]):
            if u not in out:
                out.append(u)
        if len(out) >= n:
            break
    return out


def page_placed(raw: str, url: str, v: dict) -> bool:
    """A second page of the venue's site (place_links) gives its street, phone or place (placed)."""
    from . import discover
    low = re.sub(r"\s+", " ", discover._visible(raw or ""))[:60_000]
    return _street_or_phone(v, low.lower()) or placed(raw or "", low, v, url)


def _name_near(name: str, hay: str, urls) -> bool:
    """A map name misspelt by a letter or two ("Inatesso" / Inatteso, "Capital Bestro" / Capitol Bistro) is on the
    page or in its host: a distinctive word of it within ~80% similarity of a page word, or its letters in the host."""
    from difflib import SequenceMatcher
    from . import verify
    words = [w for w in re.findall(r"[a-z0-9]+", verify._fold(name).replace("'", "")) if len(w) >= 4 and
             w not in verify._GENERIC]
    full = re.sub(r"[^a-z0-9]", "", verify._fold(name))
    short = [w for w in re.findall(r"[a-z0-9]+", verify._fold(name)) if len(w) >= 3 and w not in ("the", "and")]
    for u in urls:
        h = re.sub(r"[^a-z0-9]", "", host_of(u or "").rsplit(".", 1)[0])
        if len(full) >= 4 and h and (full[:6] in h or SequenceMatcher(None, full, h[:len(full) + 2]).ratio() >= 0.8 or
                                     (short and all(w in h for w in short))):
            return True
    toks = set(re.findall(r"[a-z0-9]+", verify._fold(hay).replace("'", "")))
    # (same first letter: "Foodside" is not the page's "Woodside")
    return any(t[:1] == w[:1] and abs(len(w) - len(t)) <= 2 and SequenceMatcher(None, w, t).ratio() >= 0.8
               for w in words for t in toks)


def _street_or_phone(v: dict, low: str) -> bool:
    """The venue's phone or street address (venues.street_on_page) is on the page."""
    return bool(v.get("phone") and v["phone"] in re.sub(r"\D", "", low)) or V.street_on_page(v.get("addr"), low)


@__import__("contextlib").asynccontextmanager
async def _factory():
    """`await get(url, deadline)` -> page, our own polite fetcher (as discover._fetch_factory). Tests replace this."""
    from .. import livefetch as lf
    from . import verify
    async with lf.client(lf.httpx.Limits(max_connections=CHECK_CONCURRENCY * 2)) as client:
        async def get(url: str, deadline: float):
            # as much as the sweep reads: a Wix page's <title> can sit past 400 kB of inline style (The Saddle, Tucson)
            # (2026-12-22) robots.txt gets the page's time: at its default 2.2 s a slow site was never read at all
            return await verify._get(client, lf, url, deadline, max_bytes=SITE_PAGE_BYTES, req_timeout_s=8.0, cache=False,
                                     robots_timeout_s=8.0)
        yield get


# Venues whose website check did not happen for OUR reasons (our queue for a shared network, the one-batch-at-a-time
# wait, our wall): screen.py takes no strike for them. Dropped when the venue is checked or the screen reads the mark
OWN_WAITS: set = set()


def own_wait(venue_id: str) -> None:
    if len(OWN_WAITS) >= 50_000:
        OWN_WAITS.clear()
    OWN_WAITS.add(venue_id)


async def _fetch_all(rows: list[dict], deadline: float) -> dict:
    from .. import livefetch as lf
    from . import verify
    sem, locks, out = asyncio.Semaphore(CHECK_CONCURRENCY), {}, {}
    async with _factory() as get:
        async def ask(r, url: str, secs: float):
            """One GET, or None when it was never sent (no room before our wall): our wait, never the site's answer."""
            async with locks.setdefault(verify.reg_domain(host_of(r["url"])), asyncio.Lock()):
                # it waits for one of the process's check places and (2026-12-07, onboard.run_parallel, while a
                # per-network spacing is set) its shared network's room before its own time starts
                net_site = await lf.site_slot(url, deadline, _check_slots)
                if net_site is not False:
                    try:
                        if deadline - time.monotonic() >= 1.0:
                            return await get(url, min(deadline, time.monotonic() + secs))
                    finally:
                        _check_slots.release()
                        lf.site_slot_release(net_site)
            own_wait(r["venue_id"])

        async def one(r):
            async with sem:
                p = await ask(r, r["url"], 10.0)
            if p is None:
                return
            if p.error == "timeout" and deadline - time.monotonic() < 0.5 or str(p.error).startswith("paced"):
                own_wait(r["venue_id"])
                return            # our own wall ran out, or the host's Crawl-delay: not the site's fault, next call
            if getattr(p, "own_wait", False) or getattr(p, "unreached", None) == "dns_unsure":
                # (2026-12-07) the request was never sent: our own queue for its shared network (no slot, or the
                # network's spacing) ran past its 10 s. Not the site's answer, so no verdict: next call. Two parallel
                # trials on a copy had turned 10 such waits into 'fail:dead'. (2026-12-22) nor when the name lookup
                # itself failed on our side
                own_wait(r["venue_id"])
                return
            OWN_WAITS.discard(r["venue_id"])
            verdict, final = page_verdict(p, r["url"], r), getattr(p, "final_url", None) or r["url"]
            if verdict == "fail:elsewhere":
                # the place is often only on the contact or locations page (a multi-location independent's home
                # page names no city): one or two more GETs before calling it someone else's site
                for u in place_links(p.text or "", final):
                    q = await ask(r, u, 8.0)
                    if q is None or getattr(q, "own_wait", False):       # never sent: our wait, no verdict
                        own_wait(r["venue_id"])
                        return
                    if not q.error and q.text and page_placed(q.text, u, r):
                        verdict = "ok"
                        break
            out[r["venue_id"]] = (verdict, final, p.status)
        await asyncio.gather(*(one(r) for r in rows), return_exceptions=True)
    return out


def check_due(con, box, only: set | None = None) -> list[dict]:
    """Websites in the box the sweep may not read before a check (UNCHECKED_SQL) whose check is due: none yet for the
    current address, or a failure older than CHECK_RETRY_S (BUSY_RETRY_S for a 429 / timeout, UNREACHED_RETRY_D days for no answer). Likelier deal posters
    first (bars and pubs before cafes: discover.deal_prior), so a short check window reaches them first."""
    from .discover import deal_prior
    s, w, n, e = box
    rows = [dict(r) for r in con.execute(
        "SELECT venues.venue_id, name, addr, website, lat, lon, amenity, cuisine, brand_key, cell, (SELECT value FROM "
        "venue_facts p WHERE p.venue_id=venues.venue_id AND p.field='phone' LIMIT 1) AS phone, c.value AS chk, "
        "c.release AS chk_url, c.at AS chk_at FROM venues LEFT JOIN venue_facts c ON c.venue_id=venues.venue_id AND "
        "c.field='site_check' AND c.layer='sitecheck' WHERE lat "
        f"BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND website != '' AND {UNCHECKED_SQL}", (s, n, w, e))]
    if only is not None:                                 # (the local screen: its own venues only)
        rows = [r for r in rows if r["venue_id"] in only]
    retry = {"fail:busy": BUSY_RETRY_S, "fail:unreached": UNREACHED_RETRY_D * 86400}
    due = [r for r in rows if not (r["chk_url"] == r["website"] and
                                   _age_s(r["chk_at"]) < retry.get(r["chk"], CHECK_RETRY_S))]
    return sorted(due, key=lambda r: -deal_prior(r.get("amenity"), r.get("cuisine")))


def check_sites(con, box, deadline: float, only: set | None = None) -> dict:
    """Fetch, once, each Overture website in the box that has no check for its current address (or whose check
    failed over CHECK_RETRY_S ago), until `deadline` (time.monotonic()), and store the verdict: venue_facts field
    site_check, layer 'sitecheck', value 'ok' | 'fail:<why>', release = the address checked, ref = '<HTTP status>
    <final address>'. One short write at the end. Returns {"due", "checked", "ok", "fail": {why: n}}."""
    due = check_due(con, box, only)
    out = {"due": len(due), "checked": 0, "ok": 0, "fail": {}}
    if not due or deadline - time.monotonic() < 2.0:
        # (2026-12-07, "Several areas onboarded at once") no time to fetch any: the place terms below are not worked
        # out either. onboard.load_map calls this per tile with no check time (the screen checks per slice), and the
        # terms (0.11 s of CPU a venue, measured) were a third of an onboarding's wall time, for nothing
        return out
    todo = []
    for r in due:
        r["url"] = r["website"] if re.match(r"^https?://", r["website"], re.I) else "https://" + r["website"]
        r["places"] = place_terms(r["lat"], r["lon"], r["addr"])
        r["far_twin"] = far_twin(con, r["venue_id"], r["lat"], r["lon"], r["website"])
        todo.append(r)
    if deadline - time.monotonic() < 2.0:
        return out
    from .. import livefetch as lf
    got = lf.run(_fetch_all(todo, deadline))
    now = store.now_iso()
    facts = []
    fetch_fails = ("fail:blocked", "fail:dead", "fail:unreached", "fail:busy", "fail:empty")    # (no page read: not a page's verdict)
    for r in todo:
        if r["venue_id"] not in got:
            continue
        verdict, final, status = got[r["venue_id"]]
        facts.append((r["venue_id"], "site_check", verdict, "sitecheck", r["website"], f"{status} {final}"[:300], now))
        out["checked"] += 1
        if verdict == "ok":
            out["ok"] += 1
        else:
            out["fail"][verdict[5:]] = out["fail"].get(verdict[5:], 0) + 1
    if facts:
        con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)", facts)
        # (2026-12-04, atlas/fetch_cause.py) each failed fetch's cause beside its verdict, record only; after the
        # verdicts' own write (review of #106: never the transaction's first write, so a busy DB waits once, not per row)
        from . import fetch_cause
        for r in todo:
            g = got.get(r["venue_id"])
            if g and g[0] in fetch_fails:
                fetch_cause.record(con, r["url"], "site_check", g[0], r["venue_id"], at=now)
        con.commit()
    return out


# ------------------------------------------------------------------------------- relay over loaded tiles, offline
# (2026-12-04, board #186) `jobs relay-tiles --area X`: apply_tile over an area's loaded tiles from the CACHED Overture
# blocks and city pulls only (no Overture CLI, no Socrata request), so a rule change in this module reaches the live
# map without whole-box downloads (`jobs venue-layers` downloads the box afresh). Dry run by default: the Overture
# layer's counts with every write discarded. --apply snapshots the tiles' layer rows first (a JSON log); --undo
# restores that snapshot.
_offline = threading.local()
CITY_OFFLINE_MAX_AGE_D = 30


def cached_food(box) -> tuple[Path, str]:
    """The newest cached overture_food block for this box, or RuntimeError (never downloads)."""
    s, w, n, e = box
    found = sorted(CACHE.glob(f"overture_food_*_{s}_{w}_{n}_{e}.geojsonseq"))
    if not found:
        raise RuntimeError("no cached Overture block")
    return found[-1], found[-1].name.split("_")[2]


class _NoCommit:
    """A connection whose commits do nothing, so a dry run's writes can all be rolled back at the end."""

    def __init__(self, con):
        self.con = con

    def execute(self, *a):
        return self.con.execute(*a)

    def executemany(self, *a):
        return self.con.executemany(*a)

    def commit(self):
        pass

    def rollback(self):
        pass


def _in_tiles(con, tiles, sql: str, args=()):
    for t in tiles:
        s, w, n, e = V.tile_bounds(t)
        yield from con.execute(sql + " lat>=? AND lat<? AND lon>=? AND lon<?", (*args, s, n, w, e))


_LAID = (*LAYERS, "fsq")


def snapshot(con, tiles) -> dict:
    """What a relay can change in these tiles: every venue's website, the layer-added venues, the layers' facts, the
    tiles' run state. The ring of tiles around them too: a record lends to a venue up to DUP_M across a tile's edge."""
    ring = {f"{int(i) + di}_{int(j) + dj}" for t in tiles for i, j in [t.split("_")] for di in (-1, 0, 1)
            for dj in (-1, 0, 1)}
    meta_tiles, tiles = list(tiles), sorted(ring)
    rows = [dict(r) for r in _in_tiles(con, tiles, "SELECT * FROM venues WHERE")]
    ids = [r["venue_id"] for r in rows]
    facts = []
    for i in range(0, len(ids), 500):
        c = ids[i:i + 500]
        facts += [list(r) for r in con.execute(f"SELECT * FROM venue_facts WHERE layer IN ({','.join('?' * len(_LAID))}) "
                                               f"AND venue_id IN ({','.join('?' * len(c))})", (*_LAID, *c))]
    meta = {t: (r[0] if r else None) for t in meta_tiles
            for r in [con.execute("SELECT v FROM meta WHERE k=?", (f"layers:{t}",)).fetchone()]}
    return {"tiles": list(tiles), "websites": {r["venue_id"]: r["website"] for r in rows},
            "added": [r for r in rows if r["source"] in _LAID], "facts": facts, "meta": meta, "layers": _LAID}


def restore(con, snap: dict) -> dict:
    """Put the tiles back as `snapshot` saw them (a venue added since that a deal now hangs on stays). Caller commits."""
    tiles, keep = snap["tiles"], {r["venue_id"] for r in snap["added"]}
    laid = snap.get("layers", LAYERS)            # a log from before 2026-12-25 holds nothing of Foursquare's: left alone
    gone = [r[0] for r in _in_tiles(con, tiles, "SELECT venue_id, source FROM venues WHERE source IN ('overture','fsq') AND")
            if r[1] in laid and r[0] not in keep]
    held = {r[0] for r in con.execute("SELECT DISTINCT venue_id FROM deals WHERE venue_id LIKE 'overture/%' OR "
                                      "venue_id LIKE 'fsq/%'")}
    n_del = 0
    for vid in gone:
        if vid not in held:
            con.execute("DELETE FROM venues WHERE venue_id=?", (vid,))
            n_del += 1
    for r in snap["added"]:
        con.execute(f"INSERT OR REPLACE INTO venues ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
        if "h3" not in r:
            store.set_h3(con, [r["venue_id"]])       # a snapshot taken before venues.h3
    for vid, site in snap["websites"].items():
        con.execute("UPDATE venues SET website=? WHERE venue_id=?", (site, vid))
    ids = list(snap["websites"]) + gone
    for i in range(0, len(ids), 500):
        c = ids[i:i + 500]
        con.execute(f"DELETE FROM venue_facts WHERE layer IN ({','.join('?' * len(laid))}) AND venue_id IN "
                    f"({','.join('?' * len(c))})", (*laid, *c))
    con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)", [tuple(f) for f in snap["facts"]])
    for t, v in snap["meta"].items():
        con.execute("DELETE FROM meta WHERE k=?", (f"layers:{t}",)) if v is None else \
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"layers:{t}", v))
    return {"venues_deleted": n_del, "venues_restored": len(snap["added"]), "facts": len(snap["facts"])}


def counts(con, tiles) -> dict:
    """Layer-added venues, venues with a website and the layers' facts in these tiles."""
    out = {"overture_venues": 0, "websites": 0, **{f"facts_{x}": 0 for x in LAYERS}}
    for vid, src, site in _in_tiles(con, tiles, "SELECT venue_id, source, website FROM venues WHERE"):
        out["overture_venues"] += src == "overture"
        out["websites"] += bool(site)
        for (layer,) in con.execute("SELECT layer FROM venue_facts WHERE venue_id=?", (vid,)):
            if layer in LAYERS:
                out[f"facts_{layer}"] += 1
    return out


def relay(con, tiles, apply: bool = False) -> dict:
    """The layers over every loaded tile of `tiles` from cached data only (apply_tile, offline). A dry run does the
    same inside one transaction that is rolled back, so `before`/`after` are the real change. Returns the counts,
    per-reason skips and per-tile failures (a failed tile is left as apply_tile left it; --undo restores it)."""
    ok = {r[0] for r in con.execute("SELECT tile FROM venue_tiles WHERE status='ok'")}
    out: dict = {"tiles": 0, "skipped": {}, "failed": {}, "before": counts(con, tiles)}
    run_con = con if apply else _NoCommit(con)
    _offline.on = True
    try:
        for t in tiles:
            why = None if t in ok else "not_loaded"
            if not why:
                try:
                    cached_food(region_of(t))
                except RuntimeError:
                    why = "no_cached_block"
            if why:
                out["skipped"][why] = out["skipped"].get(why, 0) + 1
                continue
            try:
                apply_tile(run_con, t)
            except RuntimeError as ex:          # an offline city pull missing: the tile is left as it is
                k = str(ex)[:60]
                out["skipped"][k] = out["skipped"].get(k, 0) + 1
                continue
            except Exception as ex:  # noqa: BLE001 - e.g. the server holds the write lock: next tile
                out["failed"][t] = f"{type(ex).__name__}: {ex}"[:120]
                if apply:
                    con.rollback()
                continue
            out["tiles"] += 1
        out["after"] = counts(con, tiles)
    finally:
        _offline.on = False
        if not apply:
            con.rollback()
    return out
