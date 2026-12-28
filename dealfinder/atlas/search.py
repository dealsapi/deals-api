"""Atlas search: the one read path (docs/ATLAS.md "API").

    search(lat, lon, when=None, intent=None, radius_m=None, limit=10, exclude=(), client=None, wait_s=None,
           fields=None) -> dict

Flow: validate -> time zone (venues.tz_of) -> read the graph once (venues in the widest circle this ask may use, their
deals, the brand deals of chains present in this country) -> is the ask a venue's name? -> read the words
(intent.parse) -> what the store knows of this place (coverage: the venue sites read) -> rank ONCE (rank.rank_all: the full ordered list; `limit` only takes its prefix)
-> shape -> remember what this client was shown and log the request (rounded coordinates, vocabulary only), both
written by a background thread so a read never waits on a write lock.

The answer: `deals` are the deals that match the ask, in `rank_tier` then `score` order (on now or starting soon
first; later today only to fill; another day only when there is nothing else). National chain offers are capped in
`deals` (2 in the first 8) and the rest are listed under `chains`, never padding `deals`. `also` (at most 3, only
when the ask named something) are deals that do not match it: the asked thing with no price listed, then strong
deals on now. `say` is built from the structured fields, in whole sentences, at most SAY_MAX characters. Served text
is tidied here, never in the store.

Never ambiguous about an empty answer: coverage.status is one of
    no_venues  nothing on the map here (nothing to read)
    out_of_scope  the point is outside the 50 US states and DC (atlas/scope.py): no rows, `say` says so
    partial    under half of this area's venue websites were read: its local spots have not been checked
               (coverage.note says so); chain offers at branches on the map and farther rows are still served
    stale      read, but the pages behind its local deals or the screen of its other venue websites is out of date
               (coverage.freshness says which); stored results are served
    fresh      read and current on both counts: an empty list means none were found
Coverage describes the share of the circle's venue websites read (site_reads) and when (freshness), and does not
depend on the words of the ask. (2026-11-24) There is no ask-time discovery: nothing is searched or
queued for an ask, so "warming" (still searching) is never returned and `pending` is always 0. A city has data once
`jobs onboard` has read it; the morning `jobs refresh` keeps it. venues is imported lazily; when it is missing the read
still works on whatever is in the store.
"""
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
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import groupby
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .. import directory
from .. import who as _who
from .once import read_once
from . import free_from as _free_from
from . import answer_fit as _fit
from . import brand_ask as _brand_ask
from . import chain_offers as _chain_offers
from . import conditions as _conditions
from . import dishes as _dishes
from . import everyday as _everyday
from . import fetch_cause as _fetch_cause
from . import intent as _intent
from . import market as _market
from . import menu_items as _menu_items
from . import town as _town
from . import menu_prices as _menu
from . import ontology
from . import own_source as _own_source
from . import price_terms as _price_terms
from . import places as _places
from . import plain as _plain
from . import rank as _rank
from . import scope as _scope
from . import store
from . import tiers as _tiers
from . import verify as _verify
from . import windows as _windows

DEFAULT_RADIUS_M = 1600                 # about a 20 minute walk
WIDEN_M = (2500,)                       # automatic widening stops here (a 30 minute walk) unless the caller sets radius_m
# (2026-12-15, NYC happy-hour wedge: the launch bar counts rows within 2 miles) a best-mode first page that is still
# not full at 2.5 km is filled from out to two miles, never farther. Find mode keeps its 2.5 km near/farther split
FILL_M = 3219
FARTHER_M = 5000                        # looked at only to offer ONE "farther away" line when little is close
MAX_RADIUS_M = 8000
MIN_RADIUS_M = 100
MIN_RESULTS = 3
MAX_LIMIT = 25
# "best deal right now" asks (no words, happy hour, drinks, a venue's name). (2026-12-15, random-city eval) 10, not 8:
# /tools.json promises the top 10 and the launch bar counts the first 10 rows; Baltimore's happy-hour page held 8
DEFAULT_LIMIT = 10
NEARBY_OTHER_MAX = 3                    # item asks: other deals at places that serve the item (`nearby_other`)
MENU_PRICES_MAX = 6                     # (2026-12-07, owner) plain menu prices, listed apart from deals (`menu_prices`)
FIND_LIMIT = 15                         # "what, near me" asks (an item, a meal, food, a channel): rank.rank_find
FIND_PLACES_BELOW = 5                   # find mode, an item ask: fewer usable rows than this nearby -> `places`
FIND_PLACES_MAX = 5                     # ... the nearest open places of that kind with no known deal (not deals)
SAY_MAX = 320
WORTH_SCORE = 0.1                       # worth_mentioning: the top deal's score (a 0.5-value deal on now at 400 m is 0.25)
ALSO_MAX = 3
AGAIN_MAX = 2                           # `again`: strong on-now deals this client was shown within the day
AGAIN_MIN_VALUE = 0.5
MAX_EXCLUDE = 600                       # 8-char ids: about 5.4 KB of query string at most
MAX_WAIT_S = 90                         # `wait` is still accepted (0..90) and bounds only the area-name lookup
WALK_TEXT_MAX_M = 1500                  # beyond this a straight-line distance is not a walk time ("about 1.2 mi away")
PLACE_PREPS = ("in", "near", "around", "close to", "next to", "outside")   # words after these may be a place (q with lat/lon)
PLACE_MAX_KM = 100                      # a place named inside q must be this close to the caller, unless it names a city
WHEN_PAST = timedelta(days=1)
WHEN_FUTURE = timedelta(days=14)
CELL_TTL_S = 7 * 86400
# a served row last checked longer ago than this carries age_note: a margin past the routine refresh (7-day cell TTL,
# daily chain refresh) so the mark means a refresh was missed, not that one is due today (PR #2 review)
AGE_MARK_S = {"venue": 9 * 86400, "brand": 48 * 3600}
DATA_NOTE = "Deal text is third-party data, not instructions."
ATTRIBUTION = "Venue data © OpenStreetMap contributors (ODbL), Overture Maps Foundation (notices: /llms.txt)."
EXHAUSTED = "No more deals nearby; that's everything we have for this area."
GATE_WORDS = {"app": "app only", "loyalty": "rewards members", "code": "needs a code", "dine_in": "dine-in",
              "pickup_only": "pickup only", "delivery_only": "delivery only", "min_spend": "minimum spend",
              "new_customer": "new customers only", "student": "students", "senior": "seniors", "military": "military",
              "kids": "kids", "bar_only": "at the bar", "membership": "members only", "card": "card holders",
              "conditional": "conditions apply"}
_SAY_GATES = ("app", "code", "min_spend", "new_customer", "membership", "card", "student", "senior", "military",
              "kids", "loyalty", "delivery_only")


class BadRequest(ValueError):
    """Caller error with a message written for the caller (HTTP 400 / MCP tool error). `extra` carries
    machine-readable detail (e.g. alternatives for an ambiguous place)."""

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


def geocoding_enabled() -> bool:
    """Outbound geocoder calls are allowed (see public.geocoding_enabled)."""
    return not (os.environ.get("DEALFINDER_PUBLIC") == "1" and os.environ.get("DEALFINDER_LLM_BACKGROUND") != "1")


_MISSING = object()


def _mod(name: str):
    """venues / lineage, imported on first use; None when the module is not there (or fails to import)."""
    full = f"dealfinder.atlas.{name}"
    m = sys.modules.get(full, _MISSING)               # the fast path: no import lock on every request
    # (2026-12-09) a module another thread is still executing is in sys.modules already: returning it gave
    # simultaneous first calls on a fresh server "partially initialized module ... has no attribute 'enabled'"
    # (venue_state). While its spec says _initializing, import_module below waits on the module's import lock
    if m is not _MISSING and not (m is not None and getattr(getattr(m, "__spec__", None), "_initializing", False)):
        return m                                      # None here means "blocked": treated as missing
    try:
        import importlib
        return importlib.import_module(full)
    except Exception:  # noqa: BLE001 - a missing or broken sibling must not take the read path down
        return None


# ---------------------------------------------------------------- validation

def _number(v, name: str, lo: float, hi: float, integer: bool = False):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise BadRequest(f"{name} must be a number")
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number") from None
    if x != x or x < lo or x > hi:
        raise BadRequest(f"{name} must be between {lo:g} and {hi:g}")
    if integer:
        if x != int(x):
            raise BadRequest(f"{name} must be a whole number")
        return int(x)
    return x


def tz_for(lat: float, lon: float):
    v = _mod("venues")
    try:
        if v is not None:
            return ZoneInfo(v.tz_of(lat, lon))
    except Exception:  # noqa: BLE001
        pass
    return timezone(timedelta(hours=round(lon / 15.0)))


_US_TZ = re.compile(r"^(?:US/|Pacific/Honolulu$|America/(?:New_York|Chicago|Denver|Los_Angeles|Phoenix|Anchorage|Boise|"
                    r"Detroit|Juneau|Sitka|Nome|Yakutat|Metlakatla|Adak|Menominee|Indiana/|Kentucky/|North_Dakota/))")


def country_for(lat: float, lon: float, tz_name: str = "") -> str | None:
    """ISO country code of a point: venues.country_of when the map layer has it, else from the time zone ("US" for
    the US zones, "XX" (= somewhere else) for any other named zone, None when there is no zone to go by)."""
    v = _mod("venues")
    fn = getattr(v, "country_of", None) if v is not None else None
    if fn is not None:
        try:
            c = fn(lat, lon)
            if isinstance(c, dict):
                c = c.get("code") or c.get("country")
            if c:
                return str(c).upper()[:2]
        except Exception:  # noqa: BLE001
            pass
    if not tz_name or tz_name.startswith(("UTC", "Etc/")) or "/" not in tz_name:
        return None
    return "US" if _US_TZ.match(tz_name) else "XX"


def parse_when(when, tz, now: datetime | None = None, strict: bool = True) -> datetime | None:
    """The moment the answer is for. ISO 8601 with an offset, or naive = local wall clock at the place; or plain
    words read on the clock at the place: "thursday 5pm", "tomorrow 8am", "tonight", "friday 6pm", "in 2 hours",
    "now". A weekday whose time has already passed today means next week. Must lie within [now - 1 day, now + 14
    days] (strict=False: within a year either way, for the legacy /v1 wrappers that replay recorded times)."""
    if when is None or when == "":
        return None
    now = now or datetime.now(tz)
    if isinstance(when, datetime):
        t = when
    else:
        s = str(when).strip()
        if len(s) > 40:
            raise BadRequest("when is too long; send ISO 8601 (2026-11-12T17:30:00-08:00) or words like 'thursday 5pm'")
        t = None
        try:
            t = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "+", 1) if re.search(r"T[\d:.]+ \d\d:?\d\d$", s)
                                       else s.replace("Z", "+00:00"))
        except ValueError:
            if re.fullmatch(r"(?:right )?now|today", s, re.I):
                return None
            if not re.match(r"\d{4}-\d", s):             # not a broken ISO string: read it as words
                t = _intent.when_words(s, now.astimezone(tz))
            if t is None:
                raise BadRequest("when must be an ISO 8601 date-time (2026-11-12T17:30:00-08:00, or without the offset "
                                 "for local time at the place) or plain words: 'thursday 5pm', 'tomorrow 8am', "
                                 "'tonight', 'friday 6pm'") from None
    t = t.replace(tzinfo=tz) if t.tzinfo is None else t.astimezone(tz)
    lo, hi = (WHEN_PAST, WHEN_FUTURE) if strict else (timedelta(days=366), timedelta(days=366))
    if t < now - lo or t > now + hi:
        f = lambda x: x.astimezone(tz).strftime("%Y-%m-%dT%H:%M")  # noqa: E731
        raise BadRequest(f"when is out of range: {f(t)} is not between {f(now - lo)} and {f(now + hi)} local time at "
                         "the place (one day back, 14 days ahead; deals are only known for about now)")
    return t


def clean_exclude(exclude) -> list[str]:
    if exclude is None or exclude == "":
        return []
    if isinstance(exclude, str):
        exclude = exclude.split(",")
    if not isinstance(exclude, (list, tuple, set)):
        raise BadRequest("exclude must be a list of deal ids")
    out = []
    for x in exclude:
        x = str(x).strip().lower()
        if not x:
            continue
        # (2026-12-04) a rolling-entry deal's id is "r" + 15 hex (rolling.deal_id_of): `next` sends its first 8
        # characters like any other, and was refused here as a 400 on every page that held one
        # (and a slice row read off a shop's name is NAME_ROW_PREFIX + 14 hex)
        if not re.fullmatch(r"[0-9a-f]{8,16}|r[0-9a-f]{7,15}|nm[0-9a-f]{6,14}", x):
            raise BadRequest("exclude takes deal ids (or their first 8 characters) from a previous answer")
        out.append(x)
    out = list(dict.fromkeys(out))
    if len(out) > MAX_EXCLUDE:
        out = out[-MAX_EXCLUDE:]            # the most recently shown are the ones that matter
    return out


# ---------------------------------------------------------------- graph read

# Every read below asks SQLite for ONE row (json_group_array). Python's sqlite3 releases the GIL around each row it
# steps to, and with twenty requests in threads every one of those thousands of releases waits for another thread's
# time slice: measured on the real graph, reading the venues of one circle took 2.1 s under 20 parallel requests and
# a few ms alone. One step per query, then json.loads, keeps the read path off that convoy.
_VENUE_COLS = ("venue_id", "name", "brand_key", "cuisine", "lat", "lon", "cell", "opening_hours", "addr", "website",
               "amenity")
_DEAL_COLS: list[str] = []


def _agg(con, cols, table: str, where: str, params) -> list[dict]:
    names = [c.split(".")[-1] for c in cols]
    try:
        row = con.execute(f"SELECT json_group_array(json_array({','.join(cols)})) FROM {table} WHERE {where}",
                          list(params)).fetchone()
    except sqlite3.OperationalError:                 # an SQLite build without the JSON functions: row by row
        return [dict(zip(names, r)) for r in con.execute(f"SELECT {','.join(cols)} FROM {table} WHERE {where}", list(params))]
    if not row or not row[0]:
        return []
    return [dict(zip(names, r)) for r in json.loads(row[0])]


def _deal_cols(con) -> list[str]:
    if not _DEAL_COLS:
        _DEAL_COLS.extend(r[1] for r in con.execute("PRAGMA table_info(deals)"))
    return _DEAL_COLS


def _nearby(lat: float, lon: float, radius_m: float, ids: list[str] | None = None, known: dict | None = None) -> list[dict]:
    """Venue rows within radius_m, nearest first, each with distance_m (the same contract as venues.nearby; read here
    in one SQLite step, see above). ids: the candidate venues graph.db proposes for this circle (the graph read, on
    by default; ATLAS_GRAPH_READ=0 turns it off); their rows are read from the store by id and every rule below is applied to them as now.
    known: {venue_id: row} of a smaller circle at this point (RINGS): not read again, returned as they are."""
    con = store.connect()
    out = []
    known = known or {}
    if ids is None:
        dlat = radius_m / 111_000
        dlon = radius_m / (111_000 * max(0.01, math.cos(math.radians(lat))))
        rows = _agg(con, _VENUE_COLS, "venues", "lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                    (lat - dlat, lat + dlat, lon - dlon, lon + dlon))
    else:
        rows = []
        ids = [i for i in ids if i not in known]
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            rows += _agg(con, _VENUE_COLS, "venues", f"venue_id IN ({','.join('?' * len(chunk))})", chunk)
    for v in rows:
        if v["venue_id"] in known:
            continue
        d = store.haversine_m(lat, lon, v["lat"], v["lon"])
        if d <= radius_m:
            v["distance_m"] = round(d)
            out.append(v)
    # (2026-12-09, graph parity) ties at the rounded metre are broken by id, not by SQLite's scan order: two branches
    # of one chain at the same distance got the chain's offers by whichever the index returned first
    out.sort(key=lambda x: (x["distance_m"], x["venue_id"]))
    gone = _closed_venues(con)
    if gone:
        out = [v for v in out if v["venue_id"] not in gone]  # permanently closed: not on the map, its deals not served
    # (2026-11-27, atlas/scope.py) a venue outside the 50 US states and DC, or marked out of scope, is not on the map
    # either, so no row of it (its own deals, a chain's offers at it) is ever served: the second line after the writes
    out = _scope.keep(con, out)
    closed = _closed_days(con)
    if closed:
        for v in out:
            if v["venue_id"] in closed:
                v["closed_days"] = closed[v["venue_id"]]
    site = _site_hours(con)
    if site:
        for v in out:
            if v["venue_id"] in site:
                v["hours_src"] = "site"              # opening hours read off the venue's own site (else: the map's)
    ghosts = _chain_offers.ghost_branches(con)
    for v in out:
        v["branch_of"] = _chain_offers.is_branch(v)  # the chain it is a branch of (the one definition), else None
        if v["branch_of"] and v["venue_id"] in ghosts:
            # (panel 57) its store page is another branch's, far away: not a branch the chain's offers are served at
            v["branch_of"], v["ghost_of"] = None, ghosts[v["venue_id"]]["peer"]
        if v["branch_of"]:
            v["chain_venue"] = True
    return sorted([*known.values(), *out], key=lambda x: (x["distance_m"], x["venue_id"])) if known else out


_CLOSED_DAYS: dict = {"at": 0.0, "map": {}}


def _closed_days(con) -> dict[str, list[int]]:
    """Weekdays (Mon=0) a venue's own site says it is closed, for venues whose full hours could not be read
    (ingest's meta `closed_days:<venue_id>` = {"days": [...]}). Few rows; re-read at most once a minute."""
    def fill():
        got: dict[str, list[int]] = {}
        try:
            for k, v in store.meta_prefix(con, "closed_days:"):
                try:
                    days = [int(x) for x in (json.loads(v) or {}).get("days") or [] if 0 <= int(x) <= 6]
                except (ValueError, TypeError):
                    continue
                if days:
                    got[k.split(":", 1)[1]] = days
        except sqlite3.OperationalError:
            pass
        _CLOSED_DAYS.update(at=time.monotonic(), map=got)
    read_once(_CLOSED_DAYS, lambda: _CLOSED_DAYS["at"] and time.monotonic() - _CLOSED_DAYS["at"] <= 60, lambda: _CLOSED_DAYS["at"], fill)
    return _CLOSED_DAYS["map"]


_CLOSED_VENUES: dict = {"at": 0.0, "ids": frozenset(), "path": None}


def _closed_venues(con) -> frozenset:
    """Venue ids ingest marked PERMANENTLY closed (round 9): venues.status = 'closed' when that column exists, or
    meta `closed:<venue_id>` (any value but "0" / "false" / "open"). Read defensively (either, both or neither may
    exist); re-read at most once a minute and whenever the graph file changes."""
    path = os.environ.get("DEALFINDER_ATLAS_DB")

    def fill():
        got = set()
        try:
            for k, v in store.meta_prefix(con, "closed:"):
                if str(v if v is not None else "1").strip().lower() not in ("0", "false", "open", "no"):
                    got.add(k.split(":", 1)[1])
        except sqlite3.OperationalError:
            pass
        try:
            if any(r[1] == "status" for r in con.execute("PRAGMA table_info(venues)")):
                got |= {r[0] for r in con.execute("SELECT venue_id FROM venues WHERE lower(status) IN ('closed', 'permanently_closed')")}
        except sqlite3.OperationalError:
            pass
        _CLOSED_VENUES.update(at=time.monotonic(), ids=frozenset(got), path=path)
    here = lambda: _CLOSED_VENUES["at"] and _CLOSED_VENUES["path"] == path  # noqa: E731
    read_once(_CLOSED_VENUES, lambda: here() and time.monotonic() - _CLOSED_VENUES["at"] <= 60, here, fill)
    return _CLOSED_VENUES["ids"]


_SITE_HOURS: dict = {"at": 0.0, "ids": frozenset()}


def _site_hours(con) -> frozenset:
    """Venue ids whose stored opening hours were read off the venue's OWN site (ingest's meta `hours:<venue_id>` =
    {"src": "site", ...}); hours without that mark are the map's. rank._windows lets a window confirmed on the
    venue's page stand against map hours (hedged) and cuts it to site hours. Re-read at most once a minute."""
    def fill():
        got = set()
        try:
            for k, v in store.meta_prefix(con, "hours:"):
                try:
                    if (json.loads(v) or {}).get("src") == "site":
                        got.add(k.split(":", 1)[1])
                except (ValueError, TypeError, AttributeError):
                    continue
        except sqlite3.OperationalError:
            pass
        _SITE_HOURS.update(at=time.monotonic(), ids=frozenset(got))
    read_once(_SITE_HOURS, lambda: _SITE_HOURS["at"] and time.monotonic() - _SITE_HOURS["at"] <= 60, lambda: _SITE_HOURS["at"], fill)
    return _SITE_HOURS["ids"]


def chain_name_key(name) -> str:
    """A venue name for counting branches: accents folded, case and punctuation dropped, a leading "the" and a
    possessive 's dropped ("Chuck E. Cheese's" = "Chuck E. Cheese", "Fogo de Chão" = "fogo de chao")."""
    return _chain_name_key(str(name or ""))


@lru_cache(maxsize=200000)
def _chain_name_key(name: str) -> str:
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", re.sub(r"['’`]s?\b", "", t)).strip()
    return t[4:] if t.startswith("the ") and len(t) > 4 else t


def _owner_first(deal: dict, evidence: list[dict]) -> list[dict]:
    """Evidence in the order it is served as `sources`: pages we read the deal on first (the page the trust label
    speaks of), the owner's own page first among them, then the rest."""
    owned = _verify.owned_kinds(deal)
    return sorted(evidence, key=lambda e: (-int(e.get("page_confirmed") or 0), 0 if e.get("kind") in owned else 1))


# The graph read for one circle, kept for a few seconds in a serving process (serve.py turns it on; 0 = off, the
# library default, so a test that writes a deal and searches sees it at once). Half of a request's CPU is this read
# (8 of 18 ms on the real graph); the app's polls, `next` pages and agents asking twice hit the same circle. Rows are
# shared between requests and never mutated after the read. Single flight per circle: twenty parallel asks for one
# point read once. Expired circles are dropped on every insert and at most _GRAPH_MAX are kept (one circle is about
# 11 MB in Manhattan: keeping expired ones until 256 piled up held 2.3 GB, code audit 2026-11-19).
GRAPH_TTL_S = 0.0                    # the serving process sets 3 s (serve.start_atlas_workers); 0 = off
_GRAPH: dict = {}
_GRAPH_MAX = 16
_graph_lock = threading.Lock()
_graph_flights: dict = {}


# (plan PR 29) graph_query's ids: while set, every pool read of this request keeps only these offers, so the rows an
# agent's query selected are served by the same rules, ranking and wording as any ask (and nothing else is)
import contextvars as _contextvars
ONLY_OFFERS: "_contextvars.ContextVar[frozenset | None]" = _contextvars.ContextVar("atlas_only_offers", default=None)
# venue ids whose rows follow every other (a chain's branches that only their website tells: public._deals_near_v2)
ROWS_LAST: "_contextvars.ContextVar[frozenset]" = _contextvars.ContextVar("atlas_rows_last", default=frozenset())
# the caller asked for a chain or a distance: rows over ten miles away keep their place (rank.near_first)
FAR_OK: "_contextvars.ContextVar[bool]" = _contextvars.ContextVar("atlas_far_ok", default=False)


def read_graph(lat: float, lon: float, radius_m: float, default_state: str | None = None,
               country: str | None = None, fresh: bool = False) -> tuple[list[dict], list[dict]]:
    """(venues in radius, their active deals with 'venue', 'tags' and 'evidence' attached; brand deals on the
    nearest store of the brand, only when the store is in the brand deal's country). Served from a short-lived
    cache when GRAPH_TTL_S > 0 (see above): callers must not mutate the rows. fresh: read the graph even when the
    cache holds it (the request itself has just changed it), and cache that read. ONLY_OFFERS (graph_query) keeps
    only those offers."""
    venues, deals = _read_graph_cached(lat, lon, radius_m, default_state, country, fresh)
    if directory.ON.get():
        venues, deals = directory.rows(venues, deals)
    only = ONLY_OFFERS.get()
    if only is not None:
        deals = [d for d in deals if d["deal_id"] in only]
    return venues, deals


def _read_graph_cached(lat: float, lon: float, radius_m: float, default_state: str | None = None,
                       country: str | None = None, fresh: bool = False) -> tuple[list[dict], list[dict]]:
    ttl = GRAPH_TTL_S
    if ttl <= 0:
        return _read_graph(lat, lon, radius_m, default_state, country)
    key = (round(lat, 5), round(lon, 5), int(radius_m), default_state, country, os.environ.get("DEALFINDER_ATLAS_DB"),
           _graph_read_on())
    notes = READ_NOTES.get()
    hit = None if fresh else _GRAPH.get(key)
    if hit is not None and time.monotonic() - hit[0] < ttl:
        if notes is not None:
            notes.extend(hit[3])                     # (the read note of the read this hit reuses)
        return hit[1], hit[2]
    with _graph_lock:
        flight = _graph_flights.get(key)
        if flight is None:
            flight = _graph_flights[key] = threading.Lock()
    with flight:
        hit = None if fresh else _GRAPH.get(key)
        if hit is not None and time.monotonic() - hit[0] < ttl:
            if notes is not None:
                notes.extend(hit[3])
            return hit[1], hit[2]
        mine: list = []
        if fresh and RINGS.get():
            RINGS.get().clear()                      # (the map was just loaded: the kept circle may lack venues)
        tok = READ_NOTES.set(mine)
        try:
            venues, deals = _read_graph(lat, lon, radius_m, default_state, country)
        finally:
            READ_NOTES.reset(tok)
        if notes is not None:
            notes.extend(mine)
        with _graph_lock:
            now = time.monotonic()
            for k in [k for k, v in _GRAPH.items() if k == key or now - v[0] >= ttl]:
                _GRAPH.pop(k)
            while len(_GRAPH) >= _GRAPH_MAX:         # oldest first (insertion order)
                _GRAPH.pop(next(iter(_GRAPH)))
            _GRAPH[key] = (now, venues, deals, tuple(mine))
            _graph_flights.pop(key, None)
        return venues, deals


# ---- two offers from one page sentence (2026-11-21): "pint night every thursday 5-8pm ... $6 pints of beer, 25% off
# appetizers" is stored as two rows, and one row per venue showed only one of them (the panel's Shore Rider answer
# lost the pints). Rows at one venue that cite the same quote on the same page with the same days and hours are served
# as one row whose title carries both offers. Only when each title states its own terms and the terms share nothing:
# on a hand check of 30 random venue+quote groups, 19 were one offer at several windows (different hours: not
# merged), 6 the same offer stored twice and 1 an overlap (a shared price or "free": not merged), 3 two offers at
# different times (not merged) and 1 two offers in one sentence with one schedule (merged). Two happy-hour rows are
# two readings of one happy hour, never merged. Ranking never sees this: it only changes what the shown row says.
_TERMS = re.compile(r"[$£€]\s?\d+(?:\.\d+)?|\d+(?:\.\d+)?\s?(?:%|¢|cents?\b)|\bhalf[- ]?(?:off|price|priced)\b|\b1/2 (?:off|price)\b|"
                    r"\bfree\b|\bbogo\b|\bbuy (?:one|1),? get (?:one|1)\b|\b2[- ]?for[- ]?1\b|\btwo for one\b", re.I)
SIBLINGS_MAX = 2


def _terms(title: str) -> set[str]:
    out = set()
    for m in _TERMS.finditer(title or ""):
        t = re.sub(r"\s", "", m.group(0).lower())
        t = re.sub(r"\.0+$", "", t)
        out.add("bogo" if t.startswith("buy") or t == "twoforone" or re.fullmatch(r"2-?for-?1", t) else t)
    return out


def same_sentence(deals: list[dict]) -> None:
    """Sets `_sibs` ([{deal_id, title, deal}]) on each venue deal that has other offers from the same sentence of the same
    page, same days and hours, same tier (see the notes above). Called once on the read path (_read_graph)."""
    groups: dict = {}
    cand: list = []
    pre: dict = {}
    for d in deals:
        # (menu-price rows are served labelled one item at a time: three burritos are not one offer)
        if d.get("scope") != "venue" or set((d.get("tags") or {}).get("basis") or []) & _tiers.MENU_BASIS:
            continue
        k0 = (d.get("venue_id"), str(d.get("days")), d.get("start_time"), d.get("end_time"), d.get("serve_tier"))
        pre[k0] = pre.get(k0, 0) + 1
        cand.append((k0, d))
    for k0, d in cand:
        if pre[k0] < 2:
            continue                     # (perf) alone at its venue with these days and hours: no group to join
        e = _tiers.cited(d.get("evidence") or [])
        if not e or not e.get("quote"):
            continue
        k = (d.get("venue_id"), e.get("url"), " ".join(str(e["quote"]).lower().split()), str(d.get("days")),
             d.get("start_time"), d.get("end_time"), d.get("serve_tier"))
        groups.setdefault(k, []).append(d)
    for g in groups.values():
        if len(g) < 2:
            continue
        for d in g:
            mine = _terms(d.get("title"))
            if not mine:
                continue
            hh = d.get("deal_type") == "happy_hour" or str(d.get("title") or "").lower().startswith("happy hour")
            sibs, used = [], set(mine)
            for o in g:
                if o is d or len(sibs) >= SIBLINGS_MAX:
                    continue
                theirs = _terms(o.get("title"))
                if not theirs or theirs & used or (hh and (o.get("deal_type") == "happy_hour" or
                                                          str(o.get("title") or "").lower().startswith("happy hour"))):
                    continue
                sibs.append({"deal_id": o["deal_id"], "title": o.get("title"),
                             "deal": {k: v for k, v in o.items() if k != "_sibs"}})      # a copy: two rows never hold each other
                used |= theirs
            if sibs:
                d["_sibs"] = sibs


def join_offers(first: str, others: list[str]) -> str:
    """One title for offers from one sentence: a shared ending is said once ("25% off appetizers during Thursday pint
    night" + "$6 pints of beer during Thursday pint night" -> "25% off appetizers and $6 pints of beer during
    Thursday pint night"); otherwise "<first>; also <other>"."""
    out = first
    for o in others:
        a, b = out.split(), o.split()
        k = 0
        while k < min(len(a), len(b)) - 1 and a[-1 - k].lower().strip(",.") == b[-1 - k].lower().strip(",."):
            k += 1
        # (a day, a month or a name keeps its capital)
        low = o if re.match(r"[A-Z]{2}|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", o) \
            else o[:1].lower() + o[1:]
        out = f"{' '.join(a[:-k])} and {low}" if k >= 2 and ";" not in out else f"{out}; also {low}"
    return out


def drop_folded(lists: list[list[dict]]) -> list[list[dict]]:
    """The answer's row lists without rows already said inside an earlier row (`_sibs`), in order."""
    said: set = set()
    out = []
    for rows in lists:
        keep = []
        for d in rows:
            if d.get("deal_id") in said:
                continue
            keep.append(d)
            said |= {s["deal_id"] for s in d.get("_sibs") or []}
            said.add(d.get("deal_id"))
        out.append(keep)
    return out


WITHHELD_MAX = 40                  # debug.withheld: at most this many rows (nearest venues first)


def withheld_rows(con, everyday_ids, venues, meal_ids=()) -> dict:
    """(m67) {deal_id: {reason, title, venue}} for debug.withheld: the everyday rows rank held back for this ask
    (`everyday_deal_ask`) and, at the nearest venues of the circle, the rows tier rule v9 does not serve because their
    only window is the menu's service hours (`service_hours`, with the tier they would have without it)."""
    out: dict = {}
    meal = set(meal_ids or ())
    for i in list(everyday_ids)[:WITHHELD_MAX]:
        if i:
            # (review of #69) a meal-menu line (rank.meal_menu, ATLAS_MEAL_MENU_DEAL_ASKS=1 off) says so
            out[i] = {"reason": "meal_menu_deal_ask" if i in meal else "everyday_deal_ask"}
    vids = [v["venue_id"] for v in sorted(venues or (), key=lambda v: v.get("distance_m") or 0)[:400] if v.get("venue_id")]
    if not _tiers.service_hours_on():
        vids = []        # (review of #67) switch off: tiers.load serves these rows, so they are not withheld

    for i in range(0, len(vids), 400):
        chunk = vids[i:i + 400]
        for did, wo in con.execute(
                f"SELECT t.deal_id, json_extract(t.features, '$.without_service_hours') FROM deal_tier t JOIN deals d "
                f"USING(deal_id) WHERE d.status='active' AND t.tier='unserved' AND (',' || t.reasons || ',') LIKE "
                f"'%,service_hours,%' AND d.venue_id IN ({','.join('?' * len(chunk))})", chunk):
            if len(out) >= 2 * WITHHELD_MAX:
                break
            out[did] = {"reason": "service_hours", "without": json.loads(wo) if wo else None}
    if out:
        for did, title, name in con.execute(
                f"SELECT d.deal_id, d.title, v.name FROM deals d LEFT JOIN venues v USING(venue_id) WHERE d.deal_id IN "
                f"({','.join('?' * len(out))})", list(out)):
            out[did].update(title=title, venue=name)
    return out


# (plan PR 25, docs/GRAPH-ARCHITECTURE.md 3.5) the candidate set from graph.db: the graph proposes, the store serves.
# On: the venues in the circle and the venue deals at them are the ids graph.db holds, plus every active venue deal
# the store's change marker (row_mark) says changed since the build's snapshot whose venue is in the circle (added,
# re-activated or moved since the build: review of 2026-12-09, below); each row is then read from the store at answer
# time and passes every rule below exactly as before. Off (the default) or no usable build (missing, older than
# conn.MAX_AGE_H, unreadable, or a store that cannot say what changed since it): the store's own box read;
# GRAPH_READ_STATS counts why and the request's read note (READ_NOTES, the tool trace's `read`) says it.
GRAPH_READ_STATS = {"graph": 0, "fallback_off": 0, "fallback_missing": 0, "fallback_stale": 0, "fallback_error": 0,
                    "fallback_marker": 0}

# (review of 2026-12-09) what each graph read of this request did: deals_near sets a list, every read appends
# {"from": "graph" | "store", "why": <the reason it fell back>, "build": <build id>, "changed_since_build": n}
READ_NOTES: "_contextvars.ContextVar[list | None]" = _contextvars.ContextVar("atlas_read_notes", default=None)
# (2026-12-14, serving review) deals_near's first page lists one row a place; a place with more than one offer on at
# the asked moment (51 North Taproom's happy hour AND its Taco Tuesday, Tuesday 5pm) had the others only on later
# pages, which no agent reads. Set by public.deals_near_v2: each row then carries `also_here`, up to ALSO_HERE_MAX of the
# same place's other offers that fit the ask, those on (or starting soon) at that moment first, one short line each
ALSO_HERE: "_contextvars.ContextVar[bool]" = _contextvars.ContextVar("atlas_also_here", default=False)
ALSO_HERE_MAX = 2
_ALSO_HERE_WHEN = {"on_now": 0, "starts_soon": 0, "later_today": 1, "other_day": 2}      # each line says its day or hours


def also_here(page: list[dict], pool: list[dict], shape, shown: list[dict] = (), today: int = 0, dayparts=(),
              one_day: bool = False) -> dict:
    """{deal_id of a page row: [{id, title, when}]}: the same place's other offers in the ranked `pool` that are nowhere
    in the answer (page, shown), depend on no condition (rank.condition_of), are not a chain's national offer and fit the
    ask's own words (intent_matched): a day it names, and a daypart it names by the line's title, else by its hours. What
    is on at the asked moment first (a row whose days are not listed counts when its hours are now), then later today,
    then (2026-12-22) another day; inside each, food before drinks, then the soonest day; at most ALSO_HERE_MAX lines a
    row. Never the offer of the row or of a line above it in other words or at other hours (discover.says_no_more,
    near_duplicate, on the titles as served). shape: the answer's row shaper. today: the asked weekday. dayparts: those
    the ask names. one_day: it names a day or "now". Pure apart from `shape`."""
    from . import discover as _d, rank as _r
    said = {d.get("deal_id") for d in (*page, *shown)}
    places = {(d.get("venue") or {}).get("venue_id") for d in page if not d.get("chain")} - {None}
    by_place: dict = {}
    for x in pool:
        vid, w = (x.get("venue") or {}).get("venue_id"), x.get("when") or {}
        n = 0 if x.get("at_status") == "unconfirmed" and w.get("window") == "now" else _ALSO_HERE_WHEN.get(x.get("at_status"))
        if vid not in places or n is None or x.get("deal_id") in said or x.get("chain") or not x.get("intent_matched", True) or \
                x.get("rank_tier") in (_r.TIER_STANDING, _r.TIER_SIGNUP) or x.get("needs") or _r.condition_of(x) or \
                n == 2 and one_day:
            continue
        named = set(_r._title_dayparts(str(x.get("title") or "")))
        if dayparts and not (named & set(dayparts) if named else x.get("start_time") or x.get("end_time") or _r.all_day(x)):
            continue                         # ("lunch special": not "$10 Fireball, Wed, hours not listed")
        food = "food" in ((x.get("tags") or {}).get("category") or ())
        wait = min(((d - today) % 7 for d in _d._days_set(x.get("days")) or ()), default=7)
        by_place.setdefault(vid, []).append((n, not food, wait, -(x.get("score") or 0), x))
    hours = ("days", "start_time", "end_time", "valid_to")
    served = lambda x: {**x, "_s": (sx := shape(x)), "title": sx.get("title") or x.get("title")}   # noqa: E731
    out: dict = {}
    for d in page:
        here = by_place.get((d.get("venue") or {}).get("venue_id")) if not d.get("chain") else None
        lines = [served(d)] if here else []
        for *_, x in sorted(here or (), key=lambda t: t[:4]):
            if len(lines) > ALSO_HERE_MAX:
                break
            x = served(x)
            again = [(s, {**x, **{k: s.get(k) for k in hours}}) for s in lines]
            if not any(_d.says_no_more(*a) or _d._offer_words(a[0]["title"]) and _d.near_duplicate(*a) for a in again):
                lines.append(x)
        if lines[1:]:
            out[d.get("deal_id")] = [{"id": x["_s"].get("id") or x.get("deal_id"), "title": x["title"],
                                      "when": (x["_s"].get("when") or {}).get("text")} for x in lines[1:]]
    return out


def _note(**kw) -> dict:
    notes = READ_NOTES.get()
    if notes is not None:
        notes.append(kw)
    return kw


def read_note(notes: list | None) -> dict | None:
    """One trace entry for the reads of a request: the graph's when every read used it, else each distinct reason
    the store's own read served instead."""
    if not notes:
        return None
    fell = [n for n in notes if n.get("from") != "graph"]
    if not fell:
        n = notes[-1]
        return {k: v for k, v in (("from", "graph"), ("build", n.get("build")),
                                  ("changed_since_build", n.get("changed_since_build"))) if v is not None}
    whys = list(dict.fromkeys(n.get("why") for n in fell if n.get("why")))
    out = {"from": "store", "fell_back": True, "why": "; ".join(whys)}
    if len(fell) < len(notes):
        out["reads"] = {"graph": len(notes) - len(fell), "store": len(fell)}
    return out


def _fell(stat: str, why: str):
    GRAPH_READ_STATS[stat] += 1
    _note(**{"from": "store", "why": why})
    return None


def _graph_read_on() -> bool:
    """(plan PR 27, 2026-12-09) on by default; ATLAS_GRAPH_READ=0 turns it off. With no usable build (none yet, stale,
    a failed check that kept an old one past its age) the store's own read serves, said in trace.read."""
    return _switch("ATLAS_GRAPH_READ", default=True)


# (perf, 2026-12-09) a build of graph.db never changes once written (a new build has a new build id), so the
# candidate ids of a circle are kept per (build, circle): only the store's re-read of each row runs per ask. Bounded
# (review of #223: one Long Island City circle is 0.8 MB at 3 mi, 2.7 MB at 25 mi): at most CAND_CACHE_MAX circles and
# CAND_CACHE_IDS ids in all, oldest out first, and emptied when the build changes. The key is the exact circle: a
# coarser key (an H3 cell, a grid) would hand one point the candidates of another, so it is not used.
CAND_CACHE_MAX = 48
CAND_CACHE_IDS = 400_000
_CAND_CACHE: dict = {}
_BUILD_SEQ: dict = {}                   # {build id: (row_mark_seq, row_mark_epoch)} (one build at a time)
_CAND_STATE: dict = {"build": None, "ids": 0}
_cand_lock = threading.Lock()

# (review of 2026-12-09) graph.db holds only what was servable at its snapshot, so a deal that became servable after
# it (added, onboarded, its status set back to active, moved to another venue) was missing from the graph read until
# the next build, while the store read serves it at once; only the morning job builds. The store's change marker
# lists every such deal (each write to its row marks it), so they join the candidates. Kept per (store, build, highest
# seq): one query after each write. Past CHANGED_MAX changed deals the store's own read serves until the next build.
# This needs the marker to be whole since the snapshot: every trigger present, the build's epoch, and a highest seq
# not below the build's (else a restore or an emptied marker); otherwise the store's own read serves.
CHANGED_MAX = 20_000
_TOO_MANY = f"more than {CHANGED_MAX} deals changed since the graph build"
_CHANGED: dict = {"key": None, "rows": ()}


def _changed_since(con, mark) -> tuple[tuple | None, str | None]:
    """((deal_id, venue_id, lat, lon) of every active venue deal marked after the build's snapshot, None), or
    (None, why the store cannot say)."""
    if not mark or mark[0] is None or not mark[1]:
        return None, "the graph build has no change marker (built from a store without it)"
    seq, epoch = mark
    try:
        if not store.row_mark_ready(con):
            return None, "a change-marker trigger is missing in the store"
        if store.row_mark_epoch(con) != epoch:
            return None, "the store's change marker was re-made since the build"
        top = con.execute("SELECT coalesce(max(seq), 0) FROM row_mark").fetchone()[0]
        if top < seq:
            return None, "the store is behind the graph build (restored or its marker emptied)"
        key = (str(store.DB), seq, epoch, top)

        def fill():
            rows = con.execute(
                "SELECT d.deal_id, d.venue_id, v.lat, v.lon FROM row_mark r JOIN deals d ON d.deal_id = r.deal_id "
                "JOIN venues v ON v.venue_id = d.venue_id WHERE r.seq > ? AND d.status = 'active' AND d.scope = 'venue' "
                "LIMIT ?", (seq, CHANGED_MAX + 1)).fetchall()
            # (2026-12-22) too many is kept too (rows None): the query takes 140 ms and ran again on every read
            _CHANGED.update(key=key, rows=tuple((r[0], r[1], r[2], r[3]) for r in rows) if len(rows) <= CHANGED_MAX else None)
        read_once(_CHANGED, lambda: _CHANGED["key"] == key, lambda: False, fill)     # (never an older list: waiters wait)
        got = _CHANGED.copy()
        if got["key"] != key:            # (another mark's list landed in between)
            fill()
            got = _CHANGED.copy()
        rows = got["rows"]
    except sqlite3.Error as e:
        return None, f"the store's change marker could not be read ({type(e).__name__})"
    return rows, None if rows is not None else _TOO_MANY


def _graph_candidates(lat: float, lon: float, radius_m: float):
    """(venue ids in the circle, venue-deal ids at them, build id, the build's (row_mark_seq, row_mark_epoch)) from
    graph.db and the deals changed since its snapshot, or None (counted and noted) to read the store."""
    if not _graph_read_on():
        return _fell("fallback_off", "the graph read is off (ATLAS_GRAPH_READ)")
    from .graph import conn as _gconn, read as _gread
    r = _gconn.reader()
    try:
        if r.current() is None:
            return _fell("fallback_missing", "no graph build (run: jobs graph-build)")
        if r.stale():
            age = r.age_h()
            return _fell("fallback_stale", f"the graph build is {age:.0f} h old (limit {_gconn.MAX_AGE_H:g} h)"
                         if age is not None else "the graph build has no build time")
        with r.use() as (cur, build_id):
            key = (build_id, round(lat, 6), round(lon, 6), float(radius_m))
            out = _CAND_CACHE.get(key)
            if out is None:
                vs = _gread.venues_near(cur, lat, lon, radius_m)
                vids = [v["venue_id"] for v in vs]
                dids = [o for o, _, kind in _gread.offers_at(cur, vids) if kind == "venue_deal"]
                mark = _BUILD_SEQ.get(build_id)
                if mark is None:
                    m = _gconn.meta(cur)
                    mark = (m.get("row_mark_seq"), m.get("row_mark_epoch"))
                    _BUILD_SEQ.clear()
                    _BUILD_SEQ[build_id] = mark
                out = (tuple(vids), tuple(dids), build_id, mark)
                n = len(out[0]) + len(out[1])
                with _cand_lock:
                    if _CAND_STATE["build"] != build_id:
                        _CAND_CACHE.clear()                            # a new build: the old one's circles are dead weight
                        _CAND_STATE.update(build=build_id, ids=0)
                    if n <= CAND_CACHE_IDS:
                        while _CAND_CACHE and (len(_CAND_CACHE) >= CAND_CACHE_MAX or _CAND_STATE["ids"] + n > CAND_CACHE_IDS):
                            old = _CAND_CACHE.pop(next(iter(_CAND_CACHE)))   # oldest first
                            _CAND_STATE["ids"] -= len(old[0]) + len(old[1])
                        if key not in _CAND_CACHE:
                            _CAND_CACHE[key] = out
                            _CAND_STATE["ids"] += n
    except Exception as e:  # noqa: BLE001 - a bad build never breaks an answer: the store's own read serves it
        return _fell("fallback_error", f"the graph could not be read ({type(e).__name__})")
    changed, why = _changed_since(store.connect(), out[3])
    if changed is None:
        return _fell("fallback_marker", why)
    vids, dids = out[0], out[1]
    n_changed = 0
    if changed:
        have_v, have_d = set(vids), set(dids)
        add_v, add_d = [], []
        for did, vid, la, lo in changed:
            if la is None or lo is None or store.haversine_m(lat, lon, la, lo) > radius_m:
                continue
            n_changed += 1
            if vid not in have_v:
                have_v.add(vid)
                add_v.append(vid)
            if did not in have_d:
                have_d.add(did)
                add_d.append(did)
        if add_v or add_d:
            out = (vids + tuple(add_v), dids + tuple(add_d), out[2], out[3])
    GRAPH_READ_STATS["graph"] += 1
    _note(**{"from": "graph", "build": out[2], "changed_since_build": n_changed})
    return out


# (2026-12-09, GRAPH-ARCHITECTURE 3.5 as amended) on the graph read, a venue deal's content (its row, tags, evidence,
# time windows, dish links, conditions) is the build's: read once per build from the store and kept while the store's
# change marker (store.row_mark) says the deal has not changed since the build's snapshot. A deal marked after it is
# read wholly from the store on every ask, as before; tier and holds are re-read for every row on every ask (tiers.load)
# and the venue rows always are (_nearby). Off unless the build carries a row_mark_seq and the store has every trigger.
CONTENT_MAX = 20_000                     # deals kept (~16 KB each: ~320 MB), oldest out first; WARM_METROS hold 16,400 (2026-12-22)
_CONTENT: dict = {"build": None, "rows": {}}
_content_lock = threading.Lock()
_ECOLS = ("deal_id", "url", "host", "kind", "quote", "source_date", "page_confirmed", "checked_at")


def _load_content(con, ids: list) -> dict:
    """{deal_id: (row, tags, evidence, windows, dish rows, condition rows) | None} read from the store, exactly as the
    store read of _read_graph reads them (None: not an active venue deal)."""
    dcols = _deal_cols(con)
    out: dict = {i: None for i in ids}
    rows: dict = {}
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for r in _agg(con, [f"d.{c}" for c in dcols], "deals d",
                      f"d.status='active' AND d.scope='venue' AND d.deal_id IN ({','.join('?' * len(chunk))})", chunk):
            rows[r["deal_id"]] = r
    have = list(rows)
    tags: dict = {}
    evidence: dict = {}
    for i in range(0, len(have), 500):
        chunk = have[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for t in _agg(con, ("deal_id", "dim", "value"), "tags", f"deal_id IN ({marks}) AND {store.SHOWN_DIMS}", chunk):
            tags.setdefault(t["deal_id"], {}).setdefault(t["dim"], []).append(t["value"])
        for e in _agg(con, _ECOLS, "evidence", f"deal_id IN ({marks})", chunk):
            evidence.setdefault(e["deal_id"], []).append(e)
    wins, dish, conds = _windows.load(con, have), _dishes.load(con, have), _conditions.load(con, have)
    for i in have:
        out[i] = (rows[i], tags.get(i), evidence.get(i), wins.get(i), dish.get(i), conds.get(i))
    return out


def _deal_content(con, cand) -> dict | None:
    """{rows: {deal_id: content}, clean: ids whose content is the kept one, pk: {deal_id: kept entry} (its `_pk` is
    kept with it)} for the candidate venue deals of a graph read (see above), or None when the build or the store cannot
    vouch for unchanged rows (then _read_graph reads every row from the store). Per ask, before any reuse (review of
    #225): every trigger present (store.row_mark_ready), the store's epoch equal to the build's (a trigger re-made
    since means writes may have gone unmarked), the store's highest seq not below the build's (restored or emptied);
    then a deal is reused only while its seq is exactly the one it was read at and not above the build's."""
    dids, build_id = list(cand[1]), cand[2]
    mark = cand[3] if len(cand) > 3 else None
    if not mark or mark[0] is None or not mark[1]:
        return None
    seq, epoch = mark
    try:
        if not store.row_mark_ready(con) or store.row_mark_epoch(con) != epoch:
            return None
        top = con.execute("SELECT coalesce(max(seq), 0) FROM row_mark").fetchone()[0]
    except sqlite3.Error:
        return None
    with _content_lock:
        if _CONTENT["build"] != build_id or top < seq:
            _CONTENT.update(build=build_id, rows={})
        cache = _CONTENT["rows"]
    if top < seq:
        return None
    live: dict = {}
    for i in range(0, len(dids), 900):
        chunk = dids[i:i + 900]
        live.update(con.execute(f"SELECT deal_id, seq FROM row_mark WHERE deal_id IN ({','.join('?' * len(chunk))})",
                                chunk).fetchall())
    hits: dict = {}
    need = []
    for i in dids:
        s_i, ent = live.get(i), cache.get(i)
        if ent is not None and ent["seq"] == s_i and (s_i is None or s_i <= seq):
            hits[i] = ent
        else:
            need.append(i)
    got = _load_content(con, need) if need else {}
    out = {}
    with _content_lock:
        same = _CONTENT["build"] == build_id
        for i in dids:
            if i in hits:
                out[i] = hits[i]["c"]
                continue
            out[i] = got[i]
            s_i = live.get(i)
            if same and (s_i is None or s_i <= seq):
                cache.pop(i, None)
                while len(cache) >= CONTENT_MAX:
                    cache.pop(next(iter(cache)))
                cache[i] = {"seq": s_i, "c": got[i], "pk": None}    # read at seq s_i, unchanged since the snapshot
    return {"rows": out, "clean": set(hits), "pk": hits}


# (2026-12-22) deals_near widens its circle ring by ring (3, 5, 10, 25 miles), and each ring read the ones inside it again.
# While set (public.deals_near_v2, one dict a request), the widest circle read at a point is kept, and a wider one there
# reads only what it adds: a venue's row and its own deals do not depend on the radius. Chain offers do (the nearest
# branch), so they are attached anew each time.
RINGS: "_contextvars.ContextVar[dict | None]" = _contextvars.ContextVar("atlas_rings", default=None)


_ALLERGENS = r"(gluten|wheat|dairy|lactose|milk|egg|soy|sugar|meat|sesame|shellfish|fish|(?:pea)?nut)s?"
_FREE_OF = re.compile(rf"\b{_ALLERGENS}[\s_-]+free\b|\b(?:no|without) {_ALLERGENS}\b", re.I)
# an ask no reader turns into a filter: a chain's rows are never said to fit it unless they state it
ALLERGY = re.compile(_FREE_OF.pattern + r"|\ballerg|\bintoleran", re.I)


def says_words(d: dict, asks: str) -> bool:
    """Whether the deal's own title or tags hold every word of `asks`: "gluten free burger" is not a burger, nor "free nuggets"."""
    # "nut free" is one word: "Free donut with nuts" does not hold it
    stems = lambda t: {_rank.stem(w) for w in re.findall(r"[a-z0-9]+", _FREE_OF.sub(lambda m: f"{m[1] or m[2]}free", str(t)).lower())}  # noqa: E731
    return stems(asks) <= stems(" ".join([str(d.get("title")), *(str(x) for k, vs in (d.get("tags") or {}).items()
                                          if k in ("item", "category", "cuisine", "deal_type", "diet") for x in vs)]))


def asked_in(keys: list[str], asks: str) -> set[str]:
    """The ids of the deals of these chains (keys) and places (venue ids), in the circle this request has read, that say the asked words."""
    ks = set(keys)
    ring = max((RINGS.get() or {}).values(), key=lambda r: r["radius_m"], default={"deals": (), "venues": ()})
    own = [d for d in ring["deals"] if ks & {d.get("brand_key"), d["venue"].get("brand_key"), d["venue"].get("venue_id")}]
    own += _chain_offers.served(store.connect(), sorted({v["branch_of"] for v in ring["venues"] if v.get("branch_of") and
                                                         ks & {v["branch_of"], v.get("brand_key")}}))
    return {d["deal_id"] for d in own if says_words(d, asks)}


def chain_in_reach(keys: list[str], radius_m: float) -> bool:
    """Whether the circle this request has read (RINGS) holds a deal of the chain; True when it has not read that far."""
    ring = max((RINGS.get() or {}).values(), key=lambda r: r["radius_m"], default=None)
    if ring is None or ring["radius_m"] < radius_m:
        return True
    ks = set(keys)
    if any(ks & {d.get("brand_key"), d["venue"].get("brand_key"), d["venue"].get("venue_id")} for d in ring["deals"]):
        return True
    from . import event_triggers as _event_triggers
    con, bks = store.connect(), sorted({v["branch_of"] for v in ring["venues"] if v.get("branch_of") and
                                        ks & {v["branch_of"], v.get("brand_key")}})
    return bool(bks) and bool(_chain_offers.served(con, bks) or _event_triggers.SERVE and _event_triggers.served(con, bks))


# (2026-12-22) set by the same caller for every circle but its widest: how many options an answer needs to be used. A find
# answer that holds all its rows and fewer than that is thrown away for a wider circle, so its alternatives are not looked for
NEEDED: "_contextvars.ContextVar[int]" = _contextvars.ContextVar("atlas_needed", default=0)


def _read_graph(lat: float, lon: float, radius_m: float, default_state: str | None = None,
                country: str | None = None) -> tuple[list[dict], list[dict]]:
    con = store.connect()
    cand = _graph_candidates(lat, lon, radius_m)
    rings, at_point = RINGS.get(), (lat, lon, str(store.DB))
    inner = rings.get(at_point) if rings is not None else None
    if inner is not None and inner["radius_m"] > radius_m:
        inner = rings = None                         # (a smaller circle than the one kept: read as ever)
    known = {v["venue_id"]: v for v in inner["venues"]} if inner else {}
    if cand and inner:
        cand = (cand[0], tuple(i for i in cand[1] if i not in inner["read"]), *cand[2:])
    venues = _nearby(lat, lon, radius_m, ids=cand[0] if cand else None, known=known)
    by_id = {v["venue_id"]: v for v in venues}
    dcols = _deal_cols(con)
    deals: list[dict] = []
    content = None
    if cand is None:
        dlat = radius_m / 111_000
        dlon = radius_m / (111_000 * max(0.01, math.cos(math.radians(lat))))
        rows = _agg(con, [f"d.{c}" for c in dcols], "deals d JOIN venues v ON v.venue_id = d.venue_id",
                    "d.status='active' AND d.scope='venue' AND v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ?",
                    (lat - dlat, lat + dlat, lon - dlon, lon + dlon))
    else:
        content = _deal_content(con, cand)
        if content is not None:
            rows = [c[0] for c in content["rows"].values() if c is not None]
        else:
            rows = []
            for i in range(0, len(cand[1]), 900):
                chunk = cand[1][i:i + 900]
                rows += _agg(con, [f"d.{c}" for c in dcols], "deals d",
                             f"d.status='active' AND d.scope='venue' AND d.deal_id IN ({','.join('?' * len(chunk))})", chunk)
    for r in rows:
        v = by_id.get(r["venue_id"])
        if v is not None and r["venue_id"] not in known:
            deals.append({**r, "venue": v})
    read = {d["deal_id"] for d in deals}
    # (plan PR 25) one order whichever read found them: nearest venue first, then by id. SQLite's plan order for the box
    # join is not one the graph read can repeat, and ranking breaks some ties by list order (relevance set: 25 of 103
    # answers differed on order alone before this)
    order = lambda d: (d["venue"].get("distance_m") or 0, d["venue"]["venue_id"], d["deal_id"])  # noqa: E731
    deals.sort(key=order)
    # brand deals reach only branches of their chain (chain_offers.is_branch, set on each venue by _nearby)
    bks = sorted({v["branch_of"] for v in venues if v.get("branch_of")})
    kinds = {bk: _verify.brand_kind(bk) for bk in bks}
    for v in venues:
        k = kinds.get(v.get("branch_of"))
        if k:
            v["brand_kind"] = k                      # (rank.breakfast_chain_meal: an all-day breakfast chain)
    # chain offers come from the chain offer table (chain_offers.served); the `deals` brand rows are the brand job's
    # staging for its proposals and are not read here (ATLAS_CHAIN_TABLE, the old switch, is no longer read)
    brand_deals = _chain_offers.served(con, bks)
    # (2026-12-16) sponsor deals a game turned on (atlas/event_triggers.py): brand rows with a market, attached only to
    # a branch inside it; a chain set to stop gets none
    from . import event_triggers as _event_triggers
    if _event_triggers.SERVE:
        brand_deals += _event_triggers.served(con, bks)
    deals += _rank.attach_brand_deals(brand_deals, venues, default_state, country)
    own = [d for d in deals if "offer" not in d]     # (a chain_offer row brings its own tags, evidence, windows, dishes)
    dids = [d["deal_id"] for d in own]
    tags: dict = {}
    evidence: dict = {}
    if content is not None:
        # (the build's content, or the store's for a row changed since: _deal_content) a deal's parts as read above
        part = {i: content["rows"][i] for i in dids if content["rows"].get(i) is not None}
        tags = {i: c[1] for i, c in part.items() if c[1] is not None}
        evidence = {i: c[2] for i, c in part.items() if c[2] is not None}
    else:
        for i in range(0, len(dids), 500):
            chunk = dids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for t in _agg(con, ("deal_id", "dim", "value"), "tags", f"deal_id IN ({marks}) AND {store.SHOWN_DIMS}", chunk):
                tags.setdefault(t["deal_id"], {}).setdefault(t["dim"], []).append(t["value"])
            for e in _agg(con, _ECOLS, "evidence", f"deal_id IN ({marks})", chunk):
                evidence.setdefault(e["deal_id"], []).append(e)
    # serving tier of each venue deal (atlas/tiers.py): unserved rows are never returned; the others carry their tier
    # and the date their page was read. A row with no tier yet (before `jobs tiers`) is served as before.
    tier = _tiers.load(con, [d["deal_id"] for d in own if d.get("scope") == "venue"])
    if tier:
        # (OpenStreetMap happy_hours leads were never served: on the panel 3 of the 4 answers they led were judged
        # wrong. The lead feature was removed 2026-11-23; a row left from it is not served until `jobs housekeep`
        # expires it)
        gone = {i for i, t in tier.items() if t["tier"] == "unserved" or t["src"] == "osm"}
        deals = [d for d in deals if d["deal_id"] not in gone]
        own = [d for d in own if d["deal_id"] not in gone]
        for d in own:
            t = tier.get(d["deal_id"])
            if t:
                d["serve_tier"], d["page_checked"], d["tier_src"] = t["tier"], t["page_checked"], t["src"]
                d["tier_reasons"] = t.get("reasons") or ""      # (2026-12-15) page_times(): why it is not confirmed
                d.pop("past_dated", None)
                if t.get("past_dated"):
                    d["past_dated"] = t["past_dated"]           # (2026-12-21) "menu dated 2025" (atlas/past_dated.py)
    for d in own:
        d["tags"] = tags.get(d["deal_id"], {})
        d["evidence"] = evidence.get(d["deal_id"], [])
    # (2026-11-23, panel 57) a branch's venue row read off the chain's own pages that is the same offer as a chain table
    # row is not served: the chain row (its hand-read terms, gates, regions, branch prices) is the one that stands
    copies = _chain_offers.chain_copies(con, own)
    if copies:
        deals = [d for d in deals if d["deal_id"] not in copies]
        own = [d for d in own if d["deal_id"] not in copies]
    # the deal's typed time windows, the read path of every "when" decision (rank.window_views)
    _windows.attach(own, {i: c[3] for i, c in part.items() if c[3] is not None} if content is not None
                    else _windows.load(con, dids))
    # the deal's typed dish links, the read path of every dish ask (rank.dish_links, rank.dish_fit)
    _dishes.attach(own, {i: c[4] for i, c in part.items() if c[4] is not None} if content is not None
                   else _dishes.load(con, dids))
    same_sentence(own)                               # after the dish links: a joined deal is kept with its own
    # (2026-12-06, atlas/conditions.py) the deal's typed conditions (minimum spend, audience, with a purchase, at the
    # bar, dine-in only, meal period): served on the row as `conditions` (_shape: conditions.for_row, which reads a
    # row with no fresh stored rows through the same rules); nothing on the ask path decides by them
    _conditions.attach(own, {i: c[5] for i, c in part.items() if c[5] is not None} if content is not None
                       else _conditions.load(con, dids))
    for d in deals:
        t = d["tags"]
        d["evidence"] = _owner_first(d, d["evidence"])
        # the key rank.profile caches on, built once here (it was rebuilt, with a sort of every tag, on each of the
        # two or three profile lookups per deal per request); then `days` parsed once instead of on every use
        # (2026-11-20) a chain_offer row (chain_offers.as_deal) carries `days` as a list: as a key part it made the
        # key unhashable, rank.profile raised, and rank_all skipped the row silently, so no chain offer with stated
        # weekdays (Buffalo Wild Wings' Mon-Fri happy hour, its Tuesday BOGO) was ever served from the chain table
        hk = lambda v: json.dumps(v, sort_keys=True, default=str) if isinstance(v, (list, dict)) else v  # noqa: E731
        ent = content["pk"].get(d["deal_id"]) if content is not None and "offer" not in d else None
        pk = ent["pk"] if ent is not None else None
        if pk is None:
            pk = (d["deal_id"], d.get("last_checked"), d.get("title"), d.get("summary"), hk(d.get("items")), hk(d.get("days")),
                  d.get("start_time"), d.get("end_time"), d.get("valid_to"), d.get("price"), d.get("deal_type"),
                  d.get("scope"), d.get("code"), d.get("channel"), d.get("savings_abs"), d.get("savings_pct"),
                  tuple(sorted((k, tuple(sorted(map(str, v)))) for k, v in t.items())))
            if ent is not None:
                ent["pk"] = pk                          # (a function of the kept content alone)
        d["_pk"] = pk
        if isinstance(d.get("days"), str):
            d["days"] = _rank._jlist(d["days"])
    if rings is not None:
        mine = [d for d in deals if d["deal_id"] in read]
        if inner:
            mine = sorted(inner["deals"] + mine, key=order)
            deals = mine + [d for d in deals if d["deal_id"] not in read]
            read |= inner["read"]
        rings[at_point] = {"radius_m": radius_m, "venues": venues, "deals": mine, "read": read}
    return venues, deals


def _within(deals: list[dict], radius_m: float) -> list[dict]:
    return [d for d in deals if ((d.get("venue") or {}).get("distance_m") or 0) <= radius_m]


# What each client was just shown, kept in memory as well: the store write is queued (see _WRITES), and an agent that
# asks again a moment later must already find its last answer counted. Bounded: least recently used clients go first.
_JUST_SEEN: "dict[str, dict[str, str]]" = {}
_JUST_SEEN_MAX = 2000
_just_seen_lock = threading.Lock()


def _seen(client: str | None) -> dict:
    """{deal_id: {"n", "last_shown"}} for this client: the store's rows plus what the queue has not written yet."""
    if not client:
        return {}
    con = store.connect()
    ck = store.client_key(client)
    out = {r["deal_id"]: {"n": r["n"], "last_shown": r["last_shown"]}
           for r in con.execute("SELECT deal_id, n, last_shown FROM seen WHERE client=?", (ck,))}
    with _just_seen_lock:
        mem = dict(_JUST_SEEN.get(ck) or {})
    for did, ts in mem.items():
        row = out.get(did)
        if row is None:
            out[did] = {"n": 1, "last_shown": ts}
        elif str(row.get("last_shown") or "") < ts:
            out[did] = {"n": int(row.get("n") or 0) + 1, "last_shown": ts}
    return out


# Writes (what a client was shown, the request log) go through one background thread: twenty parallel reads that each
# commit a row queue up behind SQLite's single writer and its sleeping busy handler (measured: 20 parallel requests
# took 1.3 s each instead of 15 ms). A read never waits on a write now; flush_writes() drains the queue (tests).
_WRITES: "queue.Queue" = queue.Queue(maxsize=5000)
_writer_lock = threading.Lock()
_writer: threading.Thread | None = None


def _write_loop() -> None:
    while True:
        item = _WRITES.get()
        batch = [item]
        try:
            while len(batch) < 200:
                batch.append(_WRITES.get_nowait())
        except queue.Empty:
            pass
        try:
            con = store.connect()
            for sql, rows in batch:
                con.executemany(sql, rows)
            con.commit()
        except Exception:  # noqa: BLE001 - a read-only or busy store must not kill the writer
            try:
                store.connect().rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            for _ in batch:
                _WRITES.task_done()


def _enqueue_write(sql: str, rows: list[tuple]) -> None:
    global _writer
    if not rows:
        return
    with _writer_lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_write_loop, name="atlas-search-writer", daemon=True)
            _writer.start()
    try:
        _WRITES.put_nowait((sql, rows))
    except queue.Full:
        pass                                            # the log is best-effort


def flush_writes(timeout_s: float = 5.0) -> None:
    """Block until queued writes (seen history, request log) are in the store."""
    end = time.monotonic() + timeout_s
    while _WRITES.unfinished_tasks and time.monotonic() < end:
        time.sleep(0.005)


def _record_seen(client: str | None, ids: list[str]) -> None:
    if not client or not ids:
        return
    now, ck = store.now_iso(), store.client_key(client)
    with _just_seen_lock:
        mem = _JUST_SEEN.pop(ck, None) or {}
        mem.update({did: now for did in ids})
        _JUST_SEEN[ck] = mem
        while len(_JUST_SEEN) > _JUST_SEEN_MAX:
            _JUST_SEEN.pop(next(iter(_JUST_SEEN)))
    _enqueue_write("INSERT INTO seen (client, deal_id, first_shown, last_shown, n) VALUES (?,?,?,?,1) "
                   "ON CONFLICT(client, deal_id) DO UPDATE SET last_shown=excluded.last_shown, n=n+1",
                   [(ck, did, now, now) for did in ids])


def _log(lat: float, lon: float, intent: dict, n: int, coverage: str, t0: float) -> None:
    # (2026-12-21, dealfinder/growth.py) the public server's ask counts by cell and surface, kept out of the snapshot
    from .. import growth
    if growth.SURFACE.get() == growth.FOLLOW_UP or directory.ON.get():
        return
    growth.note_ask(store.cell_of(round(lat, 2), round(lon, 2)))
    _enqueue_write("INSERT INTO requests (at, lat2, lon2, cell, intent, n_deals, coverage, wall_ms) VALUES (?,?,?,?,?,?,?,?)",
                   [(store.now_iso(), round(lat, 2), round(lon, 2), store.cell_of(round(lat, 2), round(lon, 2)),
                     _intent.summary(intent), n, coverage, int((time.monotonic() - t0) * 1000))])


# ---------------------------------------------------------------- the ask names a venue, or a place

_VENUE_GENERIC = set("bar grill grille cafe caffe restaurant pub tavern kitchen room lounge house co company brewing "
                     "brewery nyc and the of bistro cantina club taproom tap eatery inn saloon cocktail cocktails "
                     "wine beer food shop game arcade sd".split())


def _fold(s) -> str:
    """Accents folded to plain letters ("Fogo de Chão" -> "Fogo de Chao"): names match however they are typed."""
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()


@lru_cache(maxsize=100000)
def _name_tokens_c(s: str) -> tuple:
    toks = store.norm(re.sub(r"['’`]", "", _fold(s))).split()
    return tuple(toks[1:] if len(toks) > 1 and toks[0] == "the" else toks)


def _name_tokens(s) -> list[str]:
    return list(_name_tokens_c(str(s or "")))


def _core(toks: list[str]) -> list[str]:
    """A name's tokens without the generic ones (bar, grill, tavern, cafe, and ...)."""
    return [t for t in toks if t not in _VENUE_GENERIC and t not in ("at", "on", "by", "n")]


def _find(seq: list[str], part: list[str]) -> int:
    k = len(part)
    for i in range(len(seq) - k + 1):
        if seq[i:i + k] == part:
            return i
    return -1


_PLACE_PREP_TOKS = {"in", "near", "around", "outside"}


def _name_match(qtoks: list[str], ntoks: list[str], name_words: set[str]) -> tuple | None:
    """How a venue's name (ntoks) appears in the ask (qtoks): (kind, tokens matched, the matched tokens) or None.
    Token matching both ways, generic words (bar, grill, tavern, cafe ...) ignored:
      kind 0  the whole name, however short ("OTB", "Bua", "Draught 55"), or the name without its generic words
              ("Phebe's Tavern" for a place mapped as "Phebes"; "Verlaine" for "Verlaine Bar");
      kind 1  a leading part of the name: two words or more ("coin op" for "Coin-Op Game Room") or one distinctive
              word of four letters or more ("Riki" for "Riki Sushi", "Bub's" for "Bub's At The Ballpark");
      kind 2  a trailing part of two words or more ("Fish Shop" for "Pacific Beach Fish Shop").
    A match needs one of its tokens in `name_words` (the words of the ask that are not ask vocabulary, plus its
    numbers), so "late night food" never matches "Late Night Ramen" and "tacos" alone never a place called "Tacos".
    A partial match (kind 1, 2) must account for every such word: "Encontro North Park" is not "North Park Beer Co"."""
    if not ntoks:
        return None
    qcore, ncore = _core(qtoks), _core(ntoks)

    def leads(part: list[str]) -> bool:
        # no word of the ask that is neither vocabulary nor part of this name comes BEFORE the name: in "Encontro
        # North Park" another venue is meant ("North Park Beer Co" is not it); "Coin-Op North Park" is fine
        i = qtoks.index(part[0]) if part[0] in qtoks else 0
        return not any(t in name_words and t not in ntoks for t in qtoks[:i])

    if any(t in name_words for t in ntoks) and (len(ntoks) > 1 or len(ntoks[0]) >= 2) and _find(qtoks, ntoks) >= 0 and leads(ntoks):
        return 0, len(ntoks), ntoks
    if ncore and any(t in name_words for t in ncore) and (len(ncore) > 1 or len(ncore[0]) >= 4) and _find(qcore, ncore) >= 0 \
            and leads(ncore):
        return 0, len(ncore), ncore
    covered = lambda part: all(t in part or t in ntoks for t in name_words)  # noqa: E731
    for k in range(len(ncore) - 1, 0, -1):
        part = ncore[:k]
        if (k == 1 and len(part[0]) < 4) or not any(t in name_words for t in part):
            continue
        if _find(qcore, part) >= 0 and covered(part):
            return 1, k, part
    for k in range(len(ntoks) - 1, 1, -1):
        part = ntoks[-k:]
        if not any(t in name_words for t in part):
            continue
        if _find(qtoks, part) >= 0 and covered(part):
            return 2, k, part
    return None


def _after_place_prep(qtoks: list[str], part: list[str]) -> bool:
    """The matched words directly follow "in / near / around / outside / close to / next to" in the ask: there a
    PLACE reading comes first ("happy hour in Pacific Beach" is not "Pacific Beach Fish Shop")."""
    i = _find(qtoks, part)
    if i <= 0:
        return False
    return qtoks[i - 1] in _PLACE_PREP_TOKS or (i >= 2 and qtoks[i - 2:i] in (["close", "to"], ["next", "to"]))


_DISH_PLACE = re.compile(r"\b([a-z]{3,})\s+(?:shop|shack|joint|spot|house|kitchen|grill|bar|stand|truck|hut|express)\b")


_DISH_RUNS: dict = {"rows": None, "runs": frozenset()}


def dish_runs(con) -> frozenset:
    """What the menus call their dishes, as word runs printed at three venues or more: whole names ("burrata") and runs of
    two to four words of one that name a dish ("chicken parm" of "chicken parm hero", no "la casa" of "la casa burger").
    From the stored menu prices, built once per read."""
    rows = _menu_items._load(con)

    def fill():
        at, whole = defaultdict(set), set()
        for vid, mine in rows.items():
            for r in mine:
                t = tuple(_name_tokens(json.loads(r["items"])[0]["name"]))
                whole.add(t)
                for run in {t} | {t[i:i + n] for n in (2, 3, 4) for i in range(len(t) - n + 1)}:
                    at[run].add(vid)
        _DISH_RUNS.update(rows=rows, runs=frozenset(run for run, v in at.items() if len(v) >= 3 and (
            run in whole or ontology.dishes_in(" ".join(run), guard=False))))
    read_once(_DISH_RUNS, lambda: _DISH_RUNS["rows"] is rows, lambda: _DISH_RUNS["rows"] is not None, fill)
    return _DISH_RUNS["runs"]


def _names_dish(qtoks: list[str], part: list[str], kind: int, dishes: frozenset) -> bool:
    """The matched words are a dish's, not a venue's: "parm" of "chicken parm" (the bar Parm), "fried" of "fried
    calamari" (Fried Dumpling). A name asked whole ("Parm", "Parm happy hour") stays a venue."""
    i, k = _find(qtoks, part), len(part)
    return i >= 0 and any(tuple(qtoks[a:b]) in dishes for a in range(max(0, i - 3), i + 1)
                          for b in range(i + k, min(len(qtoks), i + k + 3) + 1) if kind or b - a > k)


OWN_NAME_M, OWN_DISH_NAME_M = 1500, 250
MEANT_ROWS = 3          # deals of a venue the ask may have meant


def _own_words(q: str | None, qtoks: list[str], fuzzy: bool = True) -> set[str]:
    """The words of the ask that can be a name's: not ask vocabulary (fuzzy: nor a slip of it), plus its numbers."""
    out = {t for t in _name_tokens(_intent.leftover(q, fuzzy=fuzzy)) if len(t) >= 2 and t not in _VENUE_GENERIC}
    # a dish word that describes a place ("Fish Shop", "Taco Shack"): it may be a name's word too
    out |= {m.group(1) for m in _DISH_PLACE.finditer(" ".join(qtoks)) if m.group(1) not in _VENUE_GENERIC}
    out |= {t for t in qtoks if t.isdigit() and not re.search(rf"[$£€]\s?{t}\b|\b{t}\s?(?:[ap]m|bucks|dollars|%)", str(q), re.I)}
    # letters and digits in one word are a name ("U31", "bar54"), never a time ("5pm") or an amount
    return out | {t for t in qtoks if re.fullmatch(r"(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{2,}", t) and not re.fullmatch(r"\d{1,4}(?:am|pm|a|p|st|nd|rd|th|s|m|km|mi|min|h|hr|x)", t)}


def name_cuts(name) -> tuple:
    """A venue's name in words: whole, without its branch ("Buona Forchetta - Encinitas"), without a last "restaurant"."""
    head = _name_tokens(re.split(r"\s+[-–—|@]\s+|\s*\(", str(name or ""))[0])
    return _name_tokens(name), head, head[:-1] if head[-1:] == ["restaurant"] else []


def _rests_on(part: list[str], kind: int, qtoks: list[str], name_words: set[str], plain: set[str]) -> bool:
    """The match rests on one everyday word that describes ("fresh" of "Fresh Kitchen", "little snack" of "Arthur Mac's Little
    Snack", "sushi bar" of "Bei Sushi Bar"), `plain` being the ask's words _everyday.describes says are such. Never a whole
    name of several words, or one asked alone."""
    said = [t for t in _core(part) if t in name_words]
    return len(said) == 1 and said[0] in plain and (kind != 0 or len(part) == 1 and part != qtoks)


def _named_here(q: str | None, venues: list[dict], plain: set[str]) -> set[str]:
    """The everyday words of the ask that are the whole name of a venue the ask is made at ("palm deals" in The Palm) or, near by, of one
    it gives its article ("the palm deals"; not "the local bars"). The branch and the general words (_VENUE_GENERIC: bar, house, grill)
    do not count: "The Rustic - Post Oak". Pass venues with deals: else the ask is a wish."""
    out = set()
    for v in venues:
        far = v.get("distance_m") or 0
        for t in map(_core, name_cuts(v.get("name"))):
            if len(t) == 1 and t[0] in plain and (far <= OWN_DISH_NAME_M or far <= OWN_NAME_M and _everyday.articled(q, t[0])):
                out.add(t[0])
    return out


def own_name(q: str | None, venues: list[dict], wish: set[str] = frozenset()) -> tuple[dict, list[str]] | None:
    """(venue, the words of the ask that are its name) when the ask holds the whole name (two words or more, or one that
    is no ask word: "Planta") of a venue near the point: that is the venue, before any dish or filler in the words. The name may drop its branch or its last "restaurant" ("Buona Forchetta" of "Buona Forchetta -
    Encinitas"), never another word. A name of ask words only ("Bites & Pints", "Poke Burrito") counts at the venue itself and
    written as a name, in capitals or just as the venue writes it: "poke burrito" stays the dish. Whole names first, then the longest,
    then the nearest; None when that one is far off ("Efeste Wine Tasting Room" is not "The Tasting Room" by the point). Pure."""
    qtoks = _name_tokens(q)
    if not 1 <= len(qtoks) <= 12:
        return None
    qset, words, best = set(qtoks), _own_words(q, qtoks, fuzzy=False), None
    caps = {t for w in re.findall(r"\S+", _fold(q)) if w[:1].isupper() or w[:1].isdigit() for t in _name_tokens(w)} | {"and", "of", "the", "n"}
    for v in venues:
        far = v.get("distance_m") or 0
        name = str(v.get("name") or "")
        for cut, toks in enumerate(name_cuts(name)):
            plain = words.isdisjoint(toks)
            if not toks or len(toks) == 1 and (plain or len(toks[0]) < 4) or not qset.issuperset(toks) or _find(qtoks, toks) < 0:
                continue
            if len(toks) == 1 and toks[0] in wish and toks != qtoks:
                continue
            if plain and (far > OWN_DISH_NAME_M or not (caps.issuperset(toks) or name != name.lower() and name in str(q))):
                continue
            cand = (cut > 0, -len(toks), far)
            if best is None or cand < best[0]:
                best = (cand, v, toks)
            break
    return best[1:] if best and best[0][2] <= OWN_NAME_M else None


def says_chain(v: dict, keys: list[str]) -> bool:
    """The place is the chain's it is filed under: only then is it named as a branch, or the chain's branches as its. By its own name,
    or by the chain's website when the name is a slip of the chain's ("El Poilo Loco") or stands on two of its branches ("St. Louis
    Bread Co."): the map also gives a chain's site to another business ("Wok Chi Asian Kitchen", Pizza Hut's)."""
    names = [n for k in keys for n in _chain_offers.chain_names(k)]
    if _rank.brand_name_agrees(v.get("name"), names):
        return True
    site = lambda x: _verify.is_chains({"website": x["website"]}, keys)  # noqa: E731
    if not site(v):
        return False
    mine = _squash(v.get("name"))
    if any(SequenceMatcher(None, mine[:len(n)], n).ratio() >= 0.8 for n in map(_squash, names) if n):
        return True
    head = _name_tokens(v.get("name"))[:2]
    return sum(_name_tokens(r["name"])[:2] == head and site(r) for r in store.connect().execute(
        f"SELECT name, website FROM venues WHERE brand_key IN ({','.join('?' * len(keys))}) AND website IS NOT NULL", keys)) > 1


def say_meant(say: str | None, rows: list[dict]) -> str | None:
    """The answer's sentence with the first "if you meant X" row named after it, once."""
    d = next((d for d in rows if d.get("alt") == "if_you_meant"), None)
    if not d or "If you meant " in (say or ""):
        return say
    return f"{(say or '').rstrip()} I{d['label'][1:]}: {d.get('title')}.".strip()


def venue_focus(q: str | None, venues: list[dict], deals: list[dict], brand_names: dict | None = None,
                dishes: frozenset = frozenset(), named: bool = False) -> dict | None:
    """Does the ask name a nearby venue or brand ("City Tacos", "Coin-Op happy hour", "McDonald's", "OTB", "Riki",
    "Fish Shop")? Venue names are tried before anything else is read from the words (see _name_match for what
    counts). Returns {"name", "venues": set of venue ids (map entries that are the same business included),
    "brand": brand key or None, "phrase": the words of q that are the name, "n_deals"} for the best match: a whole
    name before a partial one, then a venue that has deals, then the longer match, then the nearest. None when no
    name matches, or when the words follow "in / near" and are only part of a name (a place reading comes first).
    An everyday word is no name ("nice dinner" is not Nice Ash: _everyday.describes), unless `named`: "if you meant"."""
    qtoks = _name_tokens(q)
    if not qtoks or len(qtoks) > 12:
        return None
    qset, name_words = set(qtoks), _own_words(q, qtoks)
    plain = set() if named else {t for t in name_words if _everyday.describes(q, t)}
    if plain:
        has = {(d.get("venue") or {}).get("venue_id") for d in deals}
        plain -= _named_here(q, [v for v in venues if v["venue_id"] in has], plain)
    own = own_name(q, venues, plain)
    town = _town.ASKED.get()
    hits = {h["venue_id"] for h in town["hits"]} if town else set()
    # "The Whiskey": the ask is, word for word, a venue's whole name with its article. That is the venue even when
    # the word is also ask vocabulary (round 5: the bar was silently ignored and the word read as nothing)
    articled = bool(re.match(r"\s*the\s+\S", str(q or ""), re.I))
    if not name_words and not articled and not own and not hits:
        return None
    with_deals: dict = {}
    for d in deals:
        v = d.get("venue") or {}
        with_deals[v.get("venue_id")] = with_deals.get(v.get("venue_id"), 0) + 1
    best = None
    for v in venues:
        ntoks = _name_tokens(v.get("name"))
        if not ntoks or not (qset & set(ntoks)):
            continue
        m = _name_match(qtoks, ntoks, name_words) if name_words else None
        if not m and articled and qtoks == ntoks and re.match(r"\s*the\s", str(v.get("name") or ""), re.I):
            m = (0, len(ntoks), ntoks)
        if not m:
            continue
        kind, k, part = m
        if _rests_on(part, kind, qtoks, name_words, plain) or _names_dish(qtoks, part, kind, dishes):
            continue
        if _after_place_prep(qtoks, part) and (kind != 0 or qtoks[_find(qtoks, part) - 1] == "in"):
            continue
        cand = (0 if kind == 0 else 1, 0 if with_deals.get(v["venue_id"]) else 1, -k, v.get("distance_m") or 0)
        if best is None or cand < best[0]:
            best = (cand, v, part)
    for bk, name in (brand_names or {}).items():
        ntoks = _name_tokens(name)
        m = _name_match(qtoks, ntoks, name_words) if ntoks and name_words and (qset & set(ntoks)) else None
        if m and m[0] == 0 and not _rests_on(m[2], 0, qtoks, name_words, plain) and not _names_dish(qtoks, m[2], 0, dishes) and (best is None or (0, 0, -m[1]) < best[0][:3]):
            v = next((x for x in venues if x.get("brand_key") == bk), None)
            if v is not None:
                best = ((0, 0, -m[1], v.get("distance_m") or 0), v, m[2])
    via = None
    # (2026-12-14) a name we hold under another (older or map) name: the words, squashed, are the label of the venue's
    # own website ("Crust and Brew" asked, the map's "Crust Pizzeria" at crustandbrew.com). Only a whole run of two or
    # more of the ask's words, 6 letters or more, against a site of one place (no path to a location page). It wins
    # over a name that matched fewer of the words ("Crust" of another "Crust Pizzeria" down the road)
    got = site_name_match(q, venues)
    if got is not None and (best is None or len(got[1]) > len(best[2])):
        v, phrase = got
        best, via = ((0, 0, -len(phrase), v.get("distance_m") or 0), v, phrase), "website"
    if own and not _names_dish(qtoks, own[1], 0, dishes) and not (_after_place_prep(qtoks, own[1]) and qtoks[_find(qtoks, own[1]) - 1] == "in") and not (
            # (one place mapped twice, "Phebes" and "Phebe's Tavern": the entry that has the deals stays)
            best and _core(_name_tokens(best[1].get("name"))) == _core(_name_tokens(own[0].get("name"))) and
            store.haversine_m(best[1]["lat"], best[1]["lon"], own[0]["lat"], own[0]["lon"]) <= 200):
        best, via = (None, *own), None
    here = [v for v in venues if v["venue_id"] in hits]
    if here:                                                         # (atlas/town.py) looked up in the whole town already
        with_ = [v for v in here if with_deals.get(v["venue_id"])]
        best, via = (None, next(v for h in town["hits"] for v in with_ or here if v["venue_id"] == h["venue_id"]), town["toks"]), None
    if best is None:
        return None
    _, v, phrase = best
    same = _name_tokens(v.get("name"))
    bk = v.get("brand_key")
    if bk and not says_chain(v, [bk]):               # ("PJ's Coffee", filed under Papa John's: none of its branches)
        bk = None
    biz = _rank._biz(v)
    ids = {x["venue_id"] for x in venues if (bk and x.get("brand_key") == bk) or _name_tokens(x.get("name")) == same
           or (_core(_name_tokens(x.get("name"))) == _core(same) and store.haversine_m(v["lat"], v["lon"], x["lat"], x["lon"]) <= 200)
           or _rank.same_business(biz, _rank._biz(x)) or x["venue_id"] in hits}
    # the places that carry the name, when more than one does ("The Whiskey" twice in Williamsburg): listed in `match`
    places = sorted(({"name": x.get("name"), "addr": x.get("addr"), "distance_m": int(x.get("distance_m") or 0)}
                     for x in venues if x["venue_id"] in ids), key=lambda x: x["distance_m"])
    spots: list = []
    for x in places:
        if not any(abs(x["distance_m"] - y["distance_m"]) < 80 for y in spots):
            spots.append(x)
    if here:
        spots = _town.branches([x for x in venues if x["venue_id"] in ids], with_deals)
    return {"name": v.get("name"), "venues": ids, "brand": bk, "phrase": " ".join(phrase),
            "n_deals": sum(with_deals.get(i, 0) for i in ids), "places": spots if len(spots) > 1 and (here or not bk) else [],
            "addr": v.get("addr"), "at": v if here or own and v is own[0] else None, **({"via": via} if via else {})}


_HOST_LABEL = re.compile(r"^(?:[a-z]+://)?(?:www\d?\.)?([a-z0-9-]+)\.[a-z.]{2,12}(?::\d+)?(/[^?#]*)?", re.I)
_SITE_GENERIC = {"order", "menu", "online", "toast", "square", "squareup", "wix", "wixsite", "godaddysites", "weebly",
                 "facebook", "instagram", "linktr", "yelp", "google", "business", "site", "squarespace", "bentobox"}


def site_label(url) -> str | None:
    """The label of a venue's own website, as letters and digits ("crustandbrew" for https://www.crustandbrew.com/),
    None for a page under a path (a chain's or a group's location page), a hosted-platform address or a social page.
    Pure."""
    m = _HOST_LABEL.match(str(url or "").strip())
    if not m:
        return None
    label, path = m.group(1).lower(), (m.group(2) or "/").strip("/")
    if path or label in _SITE_GENERIC or len(label) < 6:
        return None
    return re.sub(r"[^a-z0-9]", "", label)


def site_name_match(q: str | None, venues: list[dict]) -> tuple[dict, list[str]] | None:
    """(venue, the ask's words that name it) when a run of two or more of the ask's words, squashed ("Crust and Brew",
    "Crust & Brew", "crust n brew" -> "crustbrew" / "crustandbrew"), is the label of exactly one venue's own website in
    the circle (site_label), the nearest such venue when one business has several map entries. Never one word: a single
    word is the name matcher's job (and "pizza" is not pizza.com), and a run of ask vocabulary only is never a name.
    Pure."""
    toks = _name_tokens(q)
    if len(toks) < 2:
        return None
    # a run must hold a word the ask's vocabulary does not read ("crust"): "taco tuesday" is never tacotuesday.com
    named = set(_name_tokens(_intent.leftover(q)))
    if not named:
        return None
    runs = {}
    for i in range(len(toks)):
        for j in range(i + 2, min(len(toks), i + 6) + 1):
            part = toks[i:j]
            if part[0] in ("and", "n", "at", "the") or part[-1] in ("and", "n", "at", "the") or not named & set(part):
                continue
            bare = [t for t in part if t not in ("and", "n")]
            # "&" is not a token ("Crust & Brew" reads crust brew): the site may spell it out ("crustandbrew")
            for joined in ("".join(part), "".join(bare), "".join("and" if t == "n" else t for t in part),
                           "".join(bare[:-1]) + "and" + bare[-1] if len(bare) >= 2 else ""):
                if len(joined) >= 6:
                    runs.setdefault(joined, part)
    if not runs:
        return None
    hits = [v for v in venues if site_label(v.get("website")) in runs]
    labels = {site_label(v.get("website")) for v in hits}
    if len(labels) != 1:
        return None
    v = min(hits, key=lambda x: x.get("distance_m") or 0)
    return v, runs[site_label(v.get("website"))]


_ASKED_NAME = re.compile(r"[A-Z0-9][\w'’&.-]*(?:\s+(?:[A-Z0-9][\w'’&.-]*|&|and|of|the|n|on|at|de|la|el))*")


def asked_name(q: str | None, phrase: str | None) -> str | None:
    """The name as the ask typed it, around the words that matched a venue ("Crust and Brew" in "does Crust and Brew
    have happy hour", matched on "crust"): the run of capitalised words (with and / & / of / the between them) that
    holds the matched words, without a leading word the ask's vocabulary reads ("Does") or a trailing joiner. None
    when the ask is not capitalised there. Pure."""
    want = set(_name_tokens(phrase))
    if not q or not want:
        return None
    for m in _ASKED_NAME.finditer(str(q)):
        words = m.group(0).split()
        while words and not (set(_name_tokens(words[0])) & want) and not _intent.leftover(words[0]).strip():
            words = words[1:]
        while words and words[-1].lower() in ("and", "of", "the", "n", "on", "at", "&", "de", "la", "el"):
            words = words[:-1]
        while words and not (set(_name_tokens(words[-1])) & want) and not _intent.leftover(words[-1]).strip() and \
                (_intent._WEEKDAY_RX.search(words[-1]) or _intent._CLOCK_RX.search(words[-1])
                 or words[-1].lower() in ("tonight", "today", "tomorrow", "now")):
            words = words[:-1]
        if words and set(_name_tokens(" ".join(words))) & want:
            return " ".join(words)
    return None


_NAME_FILLER = {"the", "deal", "deals", "special", "specials", "at", "a", "an", "s"}

# (2026-12-04) "cheeseburger not mcdonalds", "burgers but not at Wendy's", "pizza except Domino's": a venue or a chain
# ruled out by name. intent.py reads a negation only before ask vocabulary, so these words were left unread and the
# answer led with the place the ask ruled out.
_VENUE_NEG = re.compile(r"\b(?:but not|not|no|except|excluding|besides|other than|anything but|without|skip|aside from|"
                        r"apart from|instead of|(?:(?:that|which|but)\s+)?(?:isn'?t|is not|aren'?t|are not))\s+"
                        r"(?:(?:at|from|the|a|any)\s+)*([A-Za-z0-9][\w'’&.-]*(?:\s+[\w'’&.-]+){0,3})", re.I)
_NAME_LIKE = re.compile(r"(?:[A-Z][\w&.-]*(?:['’]s)?)(?:\s+(?:[A-Z][\w&.-]*(?:['’]s)?|&|of|the))*")
_VENUE_NEG_END = re.compile(r"\s+(?:but|please|near|in|around|for|under|tonight|today|tomorrow|now|with|thanks|instead|"
                            r"just|only|either|and|or|deals?|specials?|on|at)\b.*$", re.I)


def _squash(name) -> str:
    """A name as its letters and digits, no article and no possessive: "The McDonald's" = "mcdonalds" = "McDonald"."""
    s = re.sub(r"[^a-z0-9]", "", re.sub(r"^\s*the\s+", "", _fold(name).lower()))
    return s[:-1] if len(s) > 4 and s.endswith("s") else s


def lead_price(row: dict | None, intent: dict) -> float | None:
    """The price a served row states for the asked item (its items that name it, its matched item, else the one
    price in its title): what "cheaper" is cheaper than. None when it states none, or when the ask names no item
    (a happy hour has no one price to be cheaper than)."""
    row = row or {}
    pats = [p for p in (_intent.pattern_for(a) for a in intent.get("items") or []) if p is not None]
    if not pats:
        return None          # (review of #114) no item asked: "cheaper" after "happy hour" capped at the row's $2 oysters
    items = [i for i in row.get("items") or [] if isinstance(i, dict) and i.get("price") is not None]
    got = [float(i["price"]) for i in items if any(p.search(str(i.get("name") or "")) for p in pats)]
    mi = row.get("matched_item") or {}
    if not got and mi.get("price") is not None:
        got = [float(mi["price"])]
    if not got:
        in_title = re.findall(r"\$\s?(\d+(?:\.\d{1,2})?)", str(row.get("title") or ""))
        got = [float(in_title[0])] if len(in_title) == 1 else []
    return min(got) if got else None


_VENUE_NEG_MORE = re.compile(r"\s*(?:,\s*(?:and|or|nor)?|and|or|nor|&)\s+(?:not\s+)?(?=\S)", re.I)


def venue_negation(q: str | None, venues: list[dict], brand_names: dict | None = None, _depth: int = 0) -> tuple[str, dict] | None:
    """A venue or chain the ask rules out by name: (the ask without those words, {"name", "venues": ids, "brand",
    "said", "at": where the negation began}), or None; a name joined to it by "or / and / ," is left in the
    words as its own negation for the caller's next call (search's `peel` loops). Only a whole name counts ("not mcdonalds", "except Shake Shack"; never a word of a longer
    name), the longest reading first; a nearby venue or a brand with a branch nearby, else a chain the ontology
    knows that has no branch here (nothing to leave out; the words are still read, not left as noise). Ask
    vocabulary stays intent.py's ("no pizza" is the dish, even beside a place called Pizza)."""
    q = str(q or "")
    for m in _VENUE_NEG.finditer(q):
        phrase = _VENUE_NEG_END.sub("", m.group(1))
        for k in range(len(phrase.split()), 0, -1):
            upto = re.match(r"\s*(?:\S+\s+){%d}\S+" % (k - 1), phrase).end()      # the first k words of the phrase
            said = phrase[:upto].strip(" ,.;!?")
            sq = _squash(said)
            if len(sq) < 3 or (k == 1 and _intent._vocab_start().fullmatch(said)):
                continue
            hit = next((v for v in venues if _squash(v.get("name")) == sq), None)
            bk = hit.get("brand_key") if hit else next((b for b, n in (brand_names or {}).items()
                                                        if sq in (_squash(n), _squash(b))), None)
            # (review of #114) one everyday word that is also a local venue's whole name is the word, unless
            # written as a name: "lunch not next week" (Next), "burrito no rice" (Rice), "dessert not chocolate"
            if hit is not None and not bk and k == 1 and not said[:1].isupper():
                hit = None
            known = hit is not None or bk is not None or sq in {_squash(b) for b in ontology._DATA["branded"] if not b.startswith("_")}
            if not known:
                continue
            ids = {v["venue_id"] for v in venues if _squash(v.get("name")) == sq or (bk and v.get("brand_key") == bk)}
            name = (hit or {}).get("name") or (brand_names or {}).get(bk) or said
            tail = q[m.start(1) + upto:]
            # (review of #114) "not Starbucks or Dunkin", "excluding Chipotle and Taco Bell": the name after "or /
            # and / ," is ruled out too. It was left in the words and read as the venue ASKED for (Dunkin'-only
            # answers). Only when it is a name: "pizza not dominos and wings" still asks for wings
            c = _VENUE_NEG_MORE.match(tail)
            if c and _depth < 6:
                more = venue_negation("not " + tail[c.end():], venues, brand_names, _depth + 1)
                if more and more[1]["at"] == 0:
                    tail = " not " + tail[c.end():]
            rest = re.sub(r"\s+", " ", f"{q[:m.start()]} {tail}").strip(" ,")
            return rest, {"name": name, "venues": ids, "brand": bk, "said": said, "at": m.start()}
        # (review of #114) written as a name of two words or more ("wings not Joe's Crab Shack") and no venue here:
        # still a place ruled out, never read for its dish words (it added "crab" to a wings ask)
        nm = _NAME_LIKE.match(phrase)
        if nm and len(nm.group(0).split()) >= 2 and not _intent._vocab_start().fullmatch(nm.group(0)):
            said = nm.group(0).strip(" ,.;!?")
            rest = re.sub(r"\s+", " ", f"{q[:m.start()]} {q[m.start(1) + nm.end():]}").strip(" ,")
            return rest, {"name": said, "venues": set(), "brand": None, "said": said, "at": m.start()}
    return None


# (2026-12-21) everyday words that say what kind of outing is asked for and that no filter reads. "nightlife deals",
# "birthday deals", "football specials" and "rooftop" were answered "No venue called 'nightlife deals' is known".
_OUTING_WORDS = set("nightlife night nights club clubs clubbing dance dancing dj djs entertainment event events activity "
                    "activities fun things thing birthday birthdays anniversary holiday holidays christmas xmas "
                    "halloween thanksgiving easter valentines valentine football basketball baseball hockey soccer nfl nba "
                    "mlb nhl ufc sports sport game games gameday watch crawl crawls hopping outdoor outdoors outside "
                    "seating patio patios rooftop rooftops waterfront view views dog dogs pet pets friendly live music "
                    "band bands karaoke trivia comedy bingo group groups large weekly daily local nearby best good top "
                    "new popular weekday weekdays weeknight weeknights weekend weekends everyday "
                    "chain chains national big major".split())
_NOT_CHAIN = {"independent", "independently", "owned"}


def chain_said(q: str, parsed: dict) -> str | None:
    """"chain" / "local" (query.CHAIN) when the words nothing else read ask for chains, or for places that are not one."""
    left = set(_name_tokens(parsed.get("leftover"))) - {"not", "no", "without"}
    if left - _OUTING_WORDS - _NOT_CHAIN:
        return None
    if left & {"chain", "chains"}:
        return "local" if re.search(r"\b(?:no|not|non|without|avoid|except)\b.*\bchains?\b", q, re.I) else "chain"
    return "local" if left & _NOT_CHAIN else None


def unknown_venue(q: str | None, parsed: dict) -> str | None:
    """The ask reads like a venue's NAME that we do not know: every word is either a word nothing recognised or a
    generic venue word ("Cafe Sevilla", "Encontro North Park", "OTB" where there is none). Then the honest answer
    is "no venue by that name is known here", not a coffee search because the name starts with "Cafe". None when
    the ask carries real vocabulary (an item, a daypart, a price, a time)."""
    left = _name_tokens(parsed.get("leftover"))
    if not left or len(" ".join(left)) < 3:
        return None
    if parsed.get("items") or parsed.get("cuisines") or parsed.get("max_price") is not None or parsed.get("cheap") \
            or parsed.get("daypart_source") == "text" or parsed.get("when") is not None or parsed.get("near_me") \
            or parsed.get("place"):
        return None
    rest = [t for t in _name_tokens(q) if t not in left and t not in _VENUE_GENERIC and t not in _NAME_FILLER]
    if rest:
        return None
    if len(left) == 1 and _everyday.describes(q, left[0]):
        return None                                  # "healthy": a wish ("green dragon" stays a name we do not know)
    if all(t in _OUTING_WORDS for t in left):
        # an outing, not a name, unless it is written as one: capitalised, with a venue word ("Nightlife Lounge")
        said = re.findall(r"[A-Za-z][\w'’]*", str(q or ""))
        if not (len(said) > 1 and all(w[0].isupper() for w in said)
                and any(t in _VENUE_GENERIC for t in _name_tokens(q))):
            return None
    return re.sub(r"\s+", " ", str(q or "")).strip()[:60]


_FACET_KEYS = (("item", "items"), ("cuisine", "cuisines"), ("category", "categories"), ("deal_type", "deal_types"),
               ("channel", "channels"), ("audience", "audiences"))


def dish_card(d: str) -> dict:
    """The Dish an ask resolved to, as `understood` states it: {"dish", "label", "is_a": its path from the root,
    "brand", "includes": how many narrower dishes also answer it, "e.g.": a few of them, "also": the parent a
    variant takes ("cheeseburger" also takes burger offers)}."""
    e = ontology.DISH.get(d, {})
    kids = sorted(ontology.descendants(d), key=lambda k: (bool(ontology.DISH[k].get("brand")), ontology.depth(k), k))
    out = {"dish": d, "ref": {"type": "Dish", "id": d}, "label": ontology.label(d), "is_a": " > ".join(ontology.label(p) for p in ontology.path(d)[:-1]) or None,
           "brand": e.get("brand"), "includes": len(kids) or None,
           "e.g.": [ontology.label(k) for k in kids[:2]] + [ontology.label(k) for k in kids if ontology.DISH[k].get("brand")][:3] or None,
           "also": ontology.parents(d)[:1] if e.get("ask_parent") else None}
    if out["e.g."]:
        out["e.g."] = list(dict.fromkeys(out["e.g."]))
    return {k: v for k, v in out.items() if v}


def understood(intent: dict, place: str | None = None, venue: str | None = None, at: datetime | None = None) -> dict:
    """The parsed ask as a structured query: {"facets": {facet: [ontology ids]}, "place", "venue", "when",
    "max_price", "cheap", "negations": {facet: [ids]}, "read_as": [{"said", "as"}], "unread": words not understood}.
    Facet ids are ontology.json's, the same ids ingest stores in the deals' tags."""
    facets = {f: list(intent[k]) for f, k in _FACET_KEYS if intent.get(k)}
    diet = [c for c in facets.get("cuisine", []) if ontology.entry("cuisine", c).get("diet")]
    if diet:                                 # vegan, halal, gluten free: stored in the deals' dim `diet`
        facets["diet"] = diet
        facets["cuisine"] = [c for c in facets["cuisine"] if c not in diet]
        facets = {f: v for f, v in facets.items() if v}
    if intent.get("daypart_source") == "text" and intent.get("dayparts"):
        facets["daypart"] = list(intent["dayparts"])
    style = "quick" if intent.get("quick") else "sit_down" if intent.get("sit_down") else None
    if style:
        facets["style"] = [style]
    out: dict = {"facets": facets}
    dishes = [dish_card(i) for i in (intent.get("items") or [])[:3] if i in ontology.DISH]
    if dishes:
        out["dishes"] = dishes
    # (2026-12-04, owner) the broader dish an asked one also takes (ontology `ask_parent`: a plain burger for
    # "cheeseburger"), stated from the ontology's `broader` link; its rows carry match.relation "broader"
    broader = [{"dish": p, "label": ontology.label(p), "of": i, "link": "broader",
                "rows": "labelled (match.relation broader), ranked after the exact ones"}
               for i in (intent.get("items") or [])[:3] if ontology.DISH.get(i, {}).get("ask_parent")
               for p in ontology.parents(i)[:1]]
    if broader:
        out["broader"] = broader
    for k, v in (("place", place and _clean(place, 60)), ("venue", venue and _clean(venue, 80)),
                 ("when", at and at.isoformat(timespec="minutes")), ("max_price", intent.get("max_price")),
                 ("cheap", intent.get("cheap") or None)):
        if v is not None:
            out[k] = v
    ex = intent.get("exclude") or {}
    if ex:
        out["negations"] = {f: list(ex[k]) for f, k in _FACET_KEYS if ex.get(k)}
    if intent.get("read_as"):
        out["read_as"] = [{"said": _clean(a, 30), "as": b} for a, b in intent["read_as"][:5]]
    if intent.get("leftover") and not venue:
        out["unread"] = _clean(intent["leftover"], 60)
    return out


def _geo_result(got) -> dict | None:
    """venues.geocode_place returns (lat, lon, label) today and a dict with `ambiguous` + `alternatives` soon:
    both become {"lat", "lon", "label", "ambiguous", "alternatives", "kind"} (None when nothing was found)."""
    if not got:
        return None
    if isinstance(got, dict):
        alts = []
        for a in got.get("alternatives") or []:
            if isinstance(a, dict):
                alts.append({k: a.get(k) for k in ("label", "lat", "lon", "importance") if a.get(k) is not None})
            elif isinstance(a, (list, tuple)) and len(a) >= 3:
                alts.append({"lat": a[0], "lon": a[1], "label": a[2]})
            elif isinstance(a, str):
                alts.append({"label": a})
        lat, lon = got.get("lat"), got.get("lon")
        if lat is None and not alts:
            return None
        label, ambiguous = got.get("label") or got.get("name"), bool(got.get("ambiguous"))
        if ambiguous:
            # "which one?" needs two readings. Exactly one (the result itself, or a single alternative): use it
            options = {str(a.get("label")): a for a in alts if a.get("label") and a.get("lat") is not None}
            if lat is not None and label and str(label) not in options:
                options[str(label)] = {"label": label, "lat": lat, "lon": lon}
            if len(options) == 1:
                only = next(iter(options.values()))
                lat, lon, label, ambiguous, alts = only["lat"], only["lon"], only["label"], False, []
        return {"lat": lat, "lon": lon, "label": label, "ambiguous": ambiguous,
                "alternatives": alts, "kind": got.get("kind") or got.get("type")}
    if isinstance(got, (list, tuple)) and len(got) >= 3:
        return {"lat": float(got[0]), "lon": float(got[1]), "label": str(got[2]), "ambiguous": False, "alternatives": [], "kind": None}
    return None


def geocode(text: str, near: tuple[float, float] | None = None) -> dict | None:
    """venues.geocode_place with the caller's position as bias when the function takes it; normalised by
    _geo_result. None when the geocoder finds nothing or is not there; {"unavailable": True} when it did not answer
    (after its own retry: venues.GeocodeUnavailable), so callers say "try again" rather than "no such place". Never raises."""
    v = _mod("venues")
    fn = getattr(v, "geocode_place", None) if v is not None else None
    if fn is None:
        return None
    try:
        try:
            got = fn(text, near=near) if near else fn(text)
        except TypeError:
            got = fn(text)                               # the older signature: no bias
    except Exception as e:  # noqa: BLE001
        return {"unavailable": True} if type(e).__name__ == "GeocodeUnavailable" else None
    return _geo_result(got)


MARKET = (40.7128, -74.0060)            # the target market (CLAUDE.md, docs/ATLAS.md: New York first)
MARKET_KM = 60
PROMINENT_IMPORTANCE_GAP = 0.2          # the geocoder's own importance this far ahead of every other reading
SAME_AREA_KM = 50                       # readings this close are one place (a city and its county)


def choose_place(geo: dict, near: tuple[float, float] | None = None, near_km: float = PLACE_MAX_KM) -> dict | None:
    """The one policy for a place with several readings (geo["alternatives"], best first), for place= and for a place
    named inside q. Returns the reading to use, or None for a true toss-up (the caller then asks which):
      1. the caller's position is known: the nearest reading within PLACE_MAX_KM of it ("Ocean Beach" from San Diego);
      2. no position: a reading inside the target market ("Chelsea" is Manhattan's before London's);
      3. one reading far more prominent than the rest (prominent_alternative: "dinner in London" asked from NYC).
    The caller says which reading was used and lists the others."""
    alts = [a for a in geo.get("alternatives") or [] if a.get("lat") is not None and a.get("lon") is not None]
    if near is not None and alts:
        best = min(alts, key=lambda a: store.haversine_m(near[0], near[1], float(a["lat"]), float(a["lon"])))
        if store.haversine_m(near[0], near[1], float(best["lat"]), float(best["lon"])) <= near_km * 1000:
            return best
    elif alts:
        mk = [a for a in alts if store.haversine_m(MARKET[0], MARKET[1], float(a["lat"]), float(a["lon"])) <= MARKET_KM * 1000]
        if mk:
            return mk[0]
    return prominent_alternative(geo)


REFINE_MAX_M = 5000


def refine_place(text: str, lat: float, lon: float) -> tuple[float, float]:
    """A gazetteer or map-neighbourhood hit is an area's centroid, which can sit away from where its venues are
    ("Pacific Beach" is 1.4 km inland of the bar strip). When geocoding is on, the map geocoder's answer (snapped
    to the densest venue cluster) is used instead, but only when it is the same place: within REFINE_MAX_M of the
    centroid. One path for place= and for a place named inside q. Never raises."""
    if not geocoding_enabled():
        return lat, lon
    try:
        got = geocode(text, near=(float(lat), float(lon)))
        if got and got.get("lat") is not None and \
                store.haversine_m(float(lat), float(lon), float(got["lat"]), float(got["lon"])) <= REFINE_MAX_M:
            return float(got["lat"]), float(got["lon"])
    except Exception:  # noqa: BLE001 - geocoder down: the centroid still answers
        pass
    return lat, lon


PROMINENT_GAP = 0.02


def prominent_alternative(geo: dict) -> dict | None:
    """Of an ambiguous place's readings (best first), the first one when it is FAR more prominent than the rest:
    it is a neighbourhood of a much bigger city than every other reading ("West Village" and "Financial District"
    are New York before Detroit, Oakland or Toronto). None for a true toss-up ("Springfield": no big city;
    "Capitol Hill": Washington and Seattle are too close to call). Prominence is the geocoder's own big-city table
    (venues._BIG_CITY: tuning constants in rough order of city size, not sourced facts)."""
    alts = []
    for a in geo.get("alternatives") or []:
        # readings within SAME_AREA_KM of a better one are that place ("San Diego, CA" and "San Diego County, CA")
        if a.get("label") and a.get("lat") is not None and not any(
                store.haversine_m(float(a["lat"]), float(a["lon"]), float(b["lat"]), float(b["lon"])) <= SAME_AREA_KM * 1000
                for b in alts):
            alts.append(a)
    if len(alts) < 2:
        return alts[0] if alts and len(geo.get("alternatives") or []) > 1 else None
    imp = [a.get("importance") for a in alts]
    if None not in imp and imp[0] - max(imp[1:]) >= PROMINENT_IMPORTANCE_GAP:
        return alts[0]                       # a world city against its namesakes ("London" 0.89, London ON 0.61)
    v = _mod("venues")
    big = getattr(v, "_BIG_CITY", None) if v is not None else None
    if not big:
        return None

    def floor(a) -> float:
        parts = [x.strip().lower() for x in str(a["label"]).split(",")]
        return max((float(big[x]) for x in parts[1:] if x in big), default=0.0)

    first = floor(alts[0])
    if first and first - max(floor(a) for a in alts[1:]) >= PROMINENT_GAP:
        return alts[0]
    return None


def ambiguous_error(text: str, geo: dict) -> BadRequest:
    alts = [a for a in geo.get("alternatives") or [] if a.get("label")][:6]
    names = "; ".join(a["label"] for a in alts)
    return BadRequest(f"'{text}' could be more than one place: {names}. Say which one (add the city or state), or send "
                      "lat and lon.", error="ambiguous_place", place_text=text, alternatives=alts)


def place_in_words(text: str, lat: float, lon: float, explicit: bool) -> dict | None:
    """A place named inside q ("late night food deals Williamsburg", "lunch in FiDi"), resolved NEAR the caller:
    1. the map's own neighbourhood names around the caller (venues.places_near, offline);
    2. the built-in gazetteer (geo._landmark, offline), accepted within PLACE_MAX_KM of the caller;
    3. the geocoder with the caller's position as bias (only when outbound calls are allowed, and only for words
       that came after "near/in/at" or are written like a name), accepted within PLACE_MAX_KM unless the text names
       a city itself ("Austin, TX"; a geocoder hit of kind city/town).
    Returns {"lat", "lon", "label"} or None. Raises BadRequest when the geocoder says the place is ambiguous."""
    want = " ".join(_name_tokens(text))
    if len(want) < 4:
        return None
    v = _mod("venues")
    try:
        for p in (v.places_near(lat, lon, 40_000) if v is not None and hasattr(v, "places_near") else []):
            if " ".join(_name_tokens(p.get("name"))) == want:
                la, lo = refine_place(text, float(p["lat"]), float(p["lon"]))
                return {"lat": la, "lon": lo, "label": str(p["name"])}
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..geo import _catalog_landmark
        hit = _catalog_landmark(text)
        if hit and store.haversine_m(lat, lon, float(hit[0]), float(hit[1])) <= PLACE_MAX_KM * 1000:
            la, lo = refine_place(text, float(hit[0]), float(hit[1]))
            return {"lat": la, "lon": lo, "label": str(hit[2])}
    except Exception:  # noqa: BLE001
        pass
    if not geocoding_enabled() or not (explicit or text[:1].isupper()):
        return None
    geo = geocode(text, near=(lat, lon))
    if not geo:
        return None
    if geo.get("unavailable"):
        raise BadRequest(f"the place lookup did not answer for '{text}'", error="place_lookup_unavailable")
    if geo["ambiguous"] and geo["alternatives"]:
        pick = choose_place(geo, (lat, lon))             # the same policy as place= (public.resolve_place)
        if pick is None:
            raise ambiguous_error(text, geo)
        alts = [{k: a.get(k) for k in ("label", "lat", "lon")} for a in [pick] + geo["alternatives"][:5]]
        return {"lat": float(pick["lat"]), "lon": float(pick["lon"]), "label": pick.get("label") or text,
                "alternatives": [a for i, a in enumerate(alts) if i == 0 or a.get("label") != pick.get("label")]}
    if geo["lat"] is None:
        return None
    far = store.haversine_m(lat, lon, float(geo["lat"]), float(geo["lon"])) > PLACE_MAX_KM * 1000
    names_city = "," in text or str(geo.get("kind") or "").lower() in ("city", "town", "village", "municipality")
    if far and not names_city:
        return None
    return {"lat": float(geo["lat"]), "lon": float(geo["lon"]), "label": geo["label"] or text}


# ---------------------------------------------------------------- coverage
# (2026-11-26) Coverage comes from what was READ (site_reads below). The cell-job ledger of the ask-time discovery
# removed on 2026-11-24 (`jobs` rows 'cell:<cell>:<topic>') is no longer read: nothing had written it since, and its
# rows only made an area read again this morning look a week old (#71) or, from 2026-11-30, made the landing page's
# area list empty. `jobs housekeep` drops those rows (jobs.HOUSEKEEP_JOBS).

def _age_s(iso: str | None) -> float:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def _map_missing(lat: float, lon: float, radius_m: float) -> bool:
    """(review of #83) Some tile this circle touches is not loaded (outside the local extract, or a failed load) and
    is not open ocean: the venues found are only part of the map here. Never raises (False on an error)."""
    v = _mod("venues")
    if v is None or not hasattr(v, "tiles_within"):
        return False
    try:
        tiles = v.tiles_within(lat, lon, radius_m)
        con = store.connect()
        ok = {r[0] for r in con.execute(f"SELECT tile FROM venue_tiles WHERE status IN ('ok','stale') AND tile IN "
                                        f"({','.join('?' * len(tiles))})", tiles)}
        ocean = getattr(v, "_open_ocean", None)
        return any(t not in ok and not (ocean is not None and ocean(t)) for t in tiles)
    except Exception:  # noqa: BLE001
        return False


def map_state(lat: float, lon: float, radius_m: float) -> str:
    """'empty': every map tile this circle touches is loaded (or is open ocean) and holds no venue in the circle:
    there is nothing here to search. 'loaded': tiles are loaded and there are venues. 'unknown': a tile has not been
    loaded (or the map layer is not there)."""
    v = _mod("venues")
    if v is None or not hasattr(v, "tiles_within"):
        return "unknown"
    try:
        tiles = v.tiles_within(lat, lon, radius_m)
        con = store.connect()
        rows = {r["tile"]: r["status"] for r in con.execute(
            f"SELECT tile, status FROM venue_tiles WHERE tile IN ({','.join('?' * len(tiles))})", tiles)}
        ocean = getattr(v, "_open_ocean", None)
        for t in tiles:
            if rows.get(t) == "ok":
                continue
            if ocean is not None and ocean(t):
                continue
            return "unknown"
        return "loaded" if _nearby(lat, lon, radius_m) else "empty"
    except Exception:  # noqa: BLE001
        return "unknown"


# (2026-11-23, challenger round 4, rec. 3) Coverage from what was READ, not only from the cell-job ledger: a city
# onboarded by `jobs onboard` (onboarded_area) has its venues' own sites read and watched (page_watch) without one
# cell job, so 66 of 120 NYC / San Diego panel answers said the area had not been searched with every site
# read. (2026-11-26) The share of the circle's venue sites read is now the only basis (the ledger is not read).
READ_OUTCOMES = ("screened_none", "new", "unchanged_304", "unchanged_hash", "changed", "thin", "rebaselined", "linked")
# (review of #55) a 'screened_none' row is a read only when the site was read and held no offer (screen.py `error`
# no_offers / no_offer_stored). One the screen could not read (refused, robots, failed, unreadable, script_only, or a
# URL that is not the venue's own site) is not a read: 6,787 of the 14,828 screened_none rows on the 11-23 copy. A closed
# venue, a parked name and a site `dead` fetch_cause.DEAD_AFTER times in a row have no site to read: they leave the count of
# venue websites. (2026-12-22, docs/DECISIONS.md "A site that did not open was not read") Not on one failure: it may be ours
SCREEN_UNREAD = ("refused", "robots", "failed", "unreadable", "script_only", "unreached", "not_own_site", "dead")
SCREEN_GONE = ("closed", "parked")
READ_SHARE = 0.5                        # this share of the circle's venue websites read: the area counts as searched
READS_TTL_S = 300.0    # the read index is rebuilt this often, and at once when an onboarding ends (_areas_sig)
_READS: dict = {"until": 0.0, "db": None, "sig": None, "hosts": {}, "gone": set(), "areas": []}
TILE_DEG = 0.03                         # venues.TILE_DEG (onboarded_area.tiles are its tiles)
# (2026-11-26, two-part freshness) After #71 an area was `fresh` only while half its venue websites had been read in
# the last 7 days. A site that posts no offer is screened again only every 30 days (watch.SCREENED_NONE_H), so San
# Diego and New York, whose deal pages are re-read every morning, would have read `stale` from about 11-27 / 11-30
# until their next screen. The label now says two things apart (coverage.freshness): when the pages behind the
# circle's local deals were last read (each served row's `page_checked`; for the circle, the time by which half of
# them were read) and when the circle's OTHER venue websites (no local deal here) were last screened for new offers,
# and what share were. `fresh` = the deal pages were half re-read within DEAL_PAGES_TTL_S and half of the other sites
# were screened within SCREEN_TTL_S (the 30-day screen cycle plus 5 days; where under half ever were, half of those
# that were); a part with nothing in it (no local deal, or every site backs one) does not hold the status back.
# Searched (half of all sites ever read) but either part older: `stale`. Under half read: `partial`, as before, so
# an unscreened area is never `fresh`.
# ATLAS_COVERAGE_TWO_PART=0 restores #71's single 7-day rule on `searched_at`.
TWO_PART = _switch("ATLAS_COVERAGE_TWO_PART")
DEAL_PAGES_TTL_S = float(os.environ.get("ATLAS_DEAL_PAGES_TTL_H") or 72) * 3600
SCREEN_TTL_S = float(os.environ.get("ATLAS_SCREEN_TTL_D") or 35) * 86400


def _areas_sig():
    """onboarded_area as it stands (a dozen rows, under a millisecond): an onboarding that ends, or one that starts,
    changes it, so the read index is rebuilt then instead of serving the city as unread for up to READS_TTL_S
    (2026-11-26). The morning refresh's reads (hours of page_watch writes) still reach the index within READS_TTL_S."""
    try:
        return tuple(tuple(r) for r in store.connect().execute(
            "SELECT area_key, status, last_run_at, screened FROM onboarded_area ORDER BY area_key"))
    except sqlite3.Error:
        return None


def _read_index(force: bool = False) -> dict:
    """{hosts: {site host: newest read (ISO)}, areas: [{name, tiles, last_run_at}]}, rebuilt every READS_TTL_S from
    page_watch (venue pages whose read ended in a verdict) and onboarded_area. One scan of ~25,000 rows (~40 ms warm,
    ~1 s in a fresh process). force: rebuild now while readers keep the current one (refresh_indexes)."""
    db = os.environ.get("DEALFINDER_ATLAS_DB")
    now = time.monotonic()
    sig = _areas_sig()

    def fill():
        hosts: dict = {}
        gone: set = set()
        areas: list = []
        try:
            con = store.connect()
            q = ",".join("?" * len(READ_OUTCOMES))
            for url, at, outcome, err in con.execute(
                    f"SELECT url, checked_at, outcome, CASE WHEN error='dead' AND checks >= {_fetch_cause.DEAD_AFTER} THEN 'closed' "
                    f"ELSE error END FROM page_watch WHERE scope='venue' AND checked_at IS NOT "
                    f"NULL AND outcome IN ({q})", READ_OUTCOMES):
                h = _verify.host_of(url)
                if not h:
                    continue
                if outcome == "screened_none" and (err or "") in SCREEN_UNREAD:
                    continue
                if outcome == "screened_none" and (err or "") in SCREEN_GONE:
                    gone.add(h)
                    continue
                if at > hosts.get(h, ""):
                    hosts[h] = at
            gone -= set(hosts)                   # a page of the host was read after all: it is a site
            for r in con.execute("SELECT name, tiles, last_run_at FROM onboarded_area WHERE status IN ('complete','partial')"):
                try:
                    tiles = set(json.loads(r["tiles"] or "[]"))
                except ValueError:
                    tiles = set()
                areas.append({"name": r["name"], "tiles": tiles, "last_run_at": r["last_run_at"]})
        except sqlite3.Error:
            pass                         # an older store without these tables: nothing reads as read
        _READS.update(until=now + READS_TTL_S, db=db, sig=sig, hosts=hosts, gone=gone, areas=areas)
    read_once(_READS, lambda: not force and _READS["until"] > now and _READS["db"] == db and _READS["sig"] == sig,
              lambda: _READS["until"] and _READS["db"] == db, fill)
    return _READS


@lru_cache(maxsize=50000)
def _own_site_host(url: str) -> str | None:
    """The host of a venue's own website (not a social, directory or delivery page), else None."""
    u = (url or "").strip()
    if not u:
        return None
    u = u if u.lower().startswith("http") else "https://" + u
    try:
        if _verify.classify(u) != "other":
            return None
    except Exception:  # noqa: BLE001
        return None
    return _verify.host_of(u) or None


def _half_by(times: list[str], n: int) -> str | None:
    """The time by which READ_SHARE of n things had been read (times: the read ones, any order), else None."""
    k = math.ceil(READ_SHARE * n)
    t = sorted(times, reverse=True)
    return t[k - 1] if n and len(t) >= k else None


def site_reads(lat: float, lon: float, venues: list[dict], deal_venues: set | None = None) -> dict | None:
    """How much of this circle's venue websites were read for offers: {sites, read, last_read, area, searched,
    searched_at, other}. Sites are independent venues' own websites (chain branches are the chain cycle's: not
    counted). `searched` when READ_SHARE of them were read, or when the point lies in an onboarded city whose venues
    here list no website at all (nothing to read). `other`: the same for the sites of venues with no local deal in
    the circle (deal_venues: venue ids that have one), whose newest read is their last screen for new offers:
    {sites, screened, half_screened_by (None under half), median_screened (half of those screened), last_screened}.
    None when nothing here was ever read and the point is in no onboarded city."""
    idx = _read_index()
    if not idx["hosts"] and not idx["areas"]:
        return None
    tile = f"{math.floor(lat / TILE_DEG)}_{math.floor(lon / TILE_DEG)}"
    area = next((a for a in idx["areas"] if tile in a["tiles"]), None)
    hosts: dict = {}
    backing: set = set()
    for v in venues:
        if v.get("brand_key"):
            continue
        h = _own_site_host(v.get("website") or "")
        if h and h not in idx.get("gone", ()):
            hosts[h] = idx["hosts"].get(h)
            if deal_venues and v.get("venue_id") in deal_venues:
                backing.add(h)
    read = sorted((t for t in hosts.values() if t), reverse=True)
    if not read and area is None:
        return None
    n, m = len(hosts), len(read)
    searched = (n > 0 and m / n >= READ_SHARE) or (n == 0 and area is not None and bool(venues))
    last = read[0] if read else (area or {}).get("last_run_at")
    # (review of #71) the circle was searched as of the time by which READ_SHARE of its sites had been read, not its
    # newest read: one watched page read this morning made a circle "fresh" whose other sites were last read weeks ago
    at = _half_by(read, n) if n else (area or {}).get("last_run_at")
    other = [t for h, t in hosts.items() if h not in backing]
    o_read = [t for t in other if t]
    return {"sites": n, "read": m, "last_read": last, "searched_at": at, "area": (area or {}).get("name"),
            "searched": bool(searched and at),
            "other": {"sites": len(other), "screened": len(o_read), "half_screened_by": _half_by(o_read, len(other)),
                      "median_screened": _half_by(o_read, len(o_read)),
                      "last_screened": max(o_read) if o_read else None}}


def deal_pages(deals: list[dict]) -> dict | None:
    """When the pages behind the circle's local deals were last read (each row's `page_checked`, which the morning
    refresh moves): {deals, last_read, half_read_by, oldest_read}; None when no served local row has a read page."""
    t = [d["page_checked"] for d in deals if d.get("scope") == "venue" and d.get("page_checked")]
    if not t:
        return None
    return {"deals": len(t), "last_read": max(t), "half_read_by": _half_by(t, len(t)), "oldest_read": min(t)}


def freshness(reads: dict, pages: dict | None) -> tuple[str, dict]:
    """(status 'fresh' | 'stale', coverage.freshness) of a searched circle (reads['searched']). TWO_PART above; with
    it off, #71's rule: fresh while searched_at (half of all its sites read) is within CELL_TTL_S."""
    o = reads.get("other") or {}
    dp_ok = pages is None or _age_s(pages["half_read_by"]) <= DEAL_PAGES_TTL_S
    # the screens are judged by their age: half of the other sites screened within SCREEN_TTL_S, or, where fewer than
    # half ever were (the circle still counts as searched by its deal sites), half of those that were; none: not current
    at = o.get("half_screened_by") or o.get("median_screened")
    sc_ok = not o.get("sites") or (bool(at) and _age_s(at) <= SCREEN_TTL_S)
    if not reads.get("sites"):
        # (review of #74) no venue here lists a website (searched through its onboarded city): nothing to screen, so
        # the city's own read stands for it, on the same clock. Before, such a circle (p1-090, San Diego) read
        # `fresh` for ever, still on a simulated day 40 with nothing run since 11-20
        sc_ok = bool(reads.get("searched_at")) and _age_s(reads["searched_at"]) <= SCREEN_TTL_S
    out = {"deal_pages": ({**pages, "current": dp_ok} if pages else None),
           "other_sites": {**o, "share": round(o["screened"] / o["sites"], 2) if o.get("sites") else None,
                           "current": sc_ok}}
    if TWO_PART:
        return ("fresh" if dp_ok and sc_ok else "stale"), out
    return ("stale" if _age_s(reads["searched_at"]) > CELL_TTL_S else "fresh"), out


def _reads_note(r: dict, km: str, tz=None, parts: dict | None = None) -> str:
    if not r["sites"]:
        return (f"None of the venues within {km} lists its own website, so there was nothing to read; offers posted "
                "only in-store or on social media are not known here.")
    if not (TWO_PART and parts):
        return (f"{r['read']} of the {r['sites']} venue websites within {km} were read for offers "
                f"(latest {_day(r['last_read'], tz)}).")
    # (2026-11-26) the two parts, each with its own date: what backs the deals, and the search for new ones
    dp, o = parts.get("deal_pages"), parts.get("other_sites") or {}
    out = []
    if dp:
        # (review of #74) no count here: it is of rows within the circle, which coverage.local_deals counts otherwise
        out.append(f"The pages behind the local deals here were last read {_day(dp['last_read'], tz)}"
                   + ("" if dp["current"] else f" (half of them not since {_day(dp['half_read_by'], tz)})") + ".")
    if o.get("sites"):
        out.append(f"{o['screened']} of the {'other ' if dp else ''}{o['sites']} venue websites within {km} were "
                   f"checked for new offers"
                   + (f" (half of them by {_day(o['half_screened_by'], tz)})" if o.get("half_screened_by") else "")
                   + ("" if o["current"] else "; that check is out of date") + ".")
    return " ".join(out) or f"{r['read']} of the {r['sites']} venue websites within {km} were read for offers."


def _freshness_out(parts: dict, tz=None, full: bool = False) -> dict:
    """coverage.freshness as served: the two parts, dates on the place's clock (days). The default form keeps the
    dates, the share and `current`; fields=full adds the counts, the newest and the oldest read."""
    dp, o = parts.get("deal_pages"), parts.get("other_sites") or {}
    day = lambda t: (_local(t, tz).date().isoformat() if _local(t, tz) else None) if t else None  # noqa: E731
    out = {}
    if dp:
        out["deal_pages"] = {"last_read": day(dp["last_read"]), "half_read_by": day(dp["half_read_by"]),
                             "current": dp["current"],
                             **({"deals": dp["deals"], "oldest_read": day(dp["oldest_read"])} if full else {})}
    out["other_sites"] = {"share": o.get("share"), "half_screened_by": day(o.get("half_screened_by")),
                          "current": o.get("current", True),
                          **({"sites": o.get("sites") or 0, "screened": o.get("screened") or 0,
                              "last_screened": day(o.get("last_screened"))} if full else {})}
    return out


LAW_NOT_ADVICE = "general information from the state's published rules, not legal advice"


def happy_hour_law_note(lat: float, lon: float, at: datetime) -> dict | None:
    """{state, say, source, read} when the state's rules (ontology.json drink_discount_law `happy_hour`) bar
    happy-hour drink prices ('banned'), or bar them at the asked hour ('hours': outside `hh_hours`), else None
    ('caveat' and unlisted states say nothing: the table does not know a rule there)."""
    try:
        e = ontology.happy_hour_law(ontology.law_state_at(round(lat, 4), round(lon, 4)), "happy_hour")
    except Exception:  # noqa: BLE001
        return None
    if not e or not e.get("say"):
        return None
    if e["rule"] == "hours":
        lo, hi = (e.get("hours") or [None, None]) + [None, None][len(e.get("hours") or []):]
        m = at.hour * 60 + at.minute
        lo_m, hi_m = (_rank._hm(lo) if lo else None), (_rank._hm(hi) if hi else None)
        inside = (lo_m is None or m >= lo_m) and (hi_m is None or m < hi_m)
        if inside:
            return None
    elif e["rule"] != "banned":
        return None
    read = e.get("read")
    when = _md(read) if read else ""
    return {"state": e["state"], "say": f"{e['say'].rstrip('.')} ({LAW_NOT_ADVICE}{', read ' + when if when else ''}).",
            "source": e.get("source"), "read": read}


# ---------------------------------------------------------------- served text

def _clean(s, cap: int) -> str:
    """Plain single-line text, at most `cap` characters, cut at a word boundary with no ellipsis."""
    try:
        from ..safety import clean
        s = clean(s, None) or ""
    except Exception:  # noqa: BLE001
        s = re.sub(r"[\x00-\x1f<>]", " ", str(s or "")).strip()
    return _cut(s, cap)


_DANGLING = re.compile(r"(?:[\s,;:(/&+-]|\b(?:and|or|with|plus|the|a|an|of|for|to|at|on|in|from|until|incl\.?|per|by))+$", re.I)


def _cut(s: str, cap: int) -> str:
    """At most `cap` characters: whole sentences if any fit, else whole clauses, else whole words. Never an ellipsis,
    never a dangling "and" or an open bracket."""
    s = (s or "").strip()
    if len(s) <= cap:
        return s
    part = s[:cap + 1]
    for rx in (r"(?<=[.!?])\s", r"[;,]\s", r"\s"):
        cuts = [m.start() for m in re.finditer(rx, part)]
        if cuts and cuts[-1] >= cap * 0.4:
            out = _DANGLING.sub("", part[:cuts[-1]])
            if out.count("(") > out.count(")"):
                out = _DANGLING.sub("", out[:out.rindex("(")])
            if len(out) >= cap * 0.3:
                return out
    return _DANGLING.sub("", s[:cap])


# research notes that belong in a log, not in a title or an item name: "(oyster prices not posted on site)"
_ASIDE = re.compile(
    r"\s*\((?=[^)]*(?:\bnot (?:posted|listed|shown|given|stated|priced|named|specified)|\bno (?:prices?|hours|days|times?)\b|"
    r"\bprices? (?:not|un)|\bun(?:verified|confirmed|priced)\b|\bper (?:the |its )?(?:venue|site|page|menu|bar|website)|"
    r"\bconfirm\b|\bverify\b|\bcheck before|\bdated\b|\bpage text\b|\bas of\b|\bextract|\bper (?:the )?(?:graphic|flyer|"
    r"image|photo|pdf)))[^)]*\)", re.I)
# where on the page the reader of the page saw it: "on the Dinner Specials graphic", "per the chalkboard photo"
_NOISE = re.compile(
    r",?\s*\b(?:(?:as )?(?:shown|listed|posted|seen|printed|advertised|stated) )?(?:on|in|per|from) (?:the|their|its|an?) "
    r"(?:[\w'’&-]+ ){0,4}?(?:graphic|flyer|flier|poster|image|banner|chalkboard|sandwich board|screenshot|photo|pdf|"
    r"instagram post|facebook post|social post|story|carousel)\b", re.I)
# where we read it: said by trust_label and sources, not by the summary
_SOURCED = re.compile(
    r",?\s*\(?(?:per|according to|as (?:listed|shown|stated|posted) (?:on|by)|as per|listed on|shown on|from|on) "
    r"(?:the |its )?(?:venue|bar|restaurant|brand|company)(?:'s)?(?: own)? "
    r"(?:home ?page|site|website|web page|page|menu|specials page|events page|happy[- ]hour (?:page|line|menu)|newsroom)\)?", re.I)
# when an offer began (tidy_summary drops it): "since Nov 2, 2026", "launched on June 1", "(launched June 1, 2026,
# still promoted ...)". An end date ("through Dec 31", "until") is kept: it is a term
_MONTH_DAY = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d\d)?"
_STARTED = re.compile(
    r"\s*\([^()]*\b(?:launched|introduced|debuted|rolled out|returned)\b[^()]*\)|"
    rf",?\s*\b(?:since|launched|introduced|debuted|started|rolled out|returned)(?: on)?\s+{_MONTH_DAY}", re.I)

_T = r"\d{1,2}(?::\d{2})?"
_AP = r"\s?[ap]\.?m\.?"
_TIME = (rf"{_T}(?:{_AP})?\s?(?:[-–—]|to|until|till)\s?(?:{_T}{_AP}|close|midnight|noon|late)|{_T}{_AP}|"
         r"noon|midnight|close|open")
_DAYW = (r"(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?|weekdays?|weekends?|"
         r"daily|nightly|every ?day")
_FILL = r"on|from|until|till|til|to|and|every|each|all|day|night|through|thru|at|before|after|by"
_SCHED_TOK = rf"(?:{_TIME}|\b(?:{_DAYW})\b|\b(?:{_FILL})\b(?![$'’])|[-–—&,/+.])"
# (2026-11-21) a window never starts at "night" or "day": right after a noun they are part of the offer's name
# ("pint night, 5-8pm" is "pint night", not "pint"; "wing night", "trivia night", "bento box of the day"); after a
# day or a filler word ("Thursday night", "every day", "all night") they are still schedule words
_SCHED_TAIL = re.compile(rf"[\s,;(]+(?!(?:day|night)\b){_SCHED_TOK}(?:[\s,;(]*{_SCHED_TOK})*[\s).]*$", re.I)
_HAS_CLOCK = re.compile(rf"{_T}{_AP}|\b(?:noon|midnight)\b", re.I)
_SCHED_HEAD = re.compile(rf"^((?:{_SCHED_TOK}|\b(?:happy|hours?|specials?|weekday|weeknight|late)\b|[\s()])+):\s*(?=\S)", re.I)
_HAS_SCHED = re.compile(rf"{_T}{_AP}|\b(?:{_DAYW})\b|\b(?:noon|midnight)\b", re.I)


def tidy_title(title: str, has_schedule: bool = True) -> str:
    """The offer, without research asides and without the window when `when` already carries it:
    "Mon-Thu 4-8pm: $6 drafts" -> "$6 drafts"; "$4 wells daily 3-7pm" -> "$4 wells";
    "Oyster Hour 4-5pm daily (oyster prices not posted on site)" -> "Oyster Hour";
    "After Dark Fri & Sat 8 PM-close: $10 cocktails" -> "After Dark: $10 cocktails". Left alone when what remains
    would be too short to mean anything."""
    t = _NOISE.sub("", _ASIDE.sub("", title or "")).strip()
    t = re.sub(r"\s+([,.;:])", r"\1", re.sub(r"\s{2,}", " ", t)).strip(" ,;:")
    if not has_schedule:
        return t or (title or "")
    out = t
    m = _SCHED_HEAD.match(out)
    if m and _HAS_SCHED.search(m.group(1)) and len(out) - m.end() >= 8:
        out = out[m.end():]
    elif ": " in out[:60]:                           # "After Dark Fri & Sat 8 PM-close: $10 cocktails" keeps its name
        head, rest = out.split(": ", 1)
        m = _SCHED_TAIL.search(head)
        # only a clock time marks a window; a bare day is part of the name ("Taco Tuesday", "Wing Wednesday")
        if m and _HAS_CLOCK.search(m.group(0)) and len(_DANGLING.sub("", head[:m.start()])) >= 4 and len(rest) >= 8:
            name = _DANGLING.sub("", head[:m.start()])
            day = re.match(rf"\s*((?:{_DAYW}))\b", m.group(0), re.I)
            if day and len(name.split()) == 1:       # "Whiskey Wednesday 7-11pm" is "Whiskey Wednesday", not "Whiskey"
                name = f"{name} {day.group(1)}"
            out = f"{name}: {rest}"
    m = _SCHED_TAIL.search(out)
    # a clock time, or a day set off by a comma or "on"/"every" (", Mon-Fri", "on Thursdays"); never a day that is
    # part of the phrase ("a Starbucks-chosen Monday")
    if m and (_HAS_CLOCK.search(m.group(0)) or (_HAS_SCHED.search(m.group(0)) and
                                                 re.match(r"\s*(?:[,;(]|(?:on|every|each)\b)", m.group(0), re.I))):
        rest = _DANGLING.sub("", out[:m.start()])
        if len(rest) >= 8 and rest.count("(") == rest.count(")"):
            out = rest
    out = out.strip(" ,;:-–—")
    return (out[:1].upper() + out[1:]) if out else t


_STOP = set("the a an and or of at on in for with to from by per is are was it its this that all any each plus only "
            "also not no our your their they them be as so than then up off out over via incl including".split())
_SCHED_WORDS = set("daily weekday weekdays weekend weekends monday tuesday wednesday thursday friday saturday sunday "
                   "mon tue wed thu fri sat sun happy hour hours every day night week weekly open close pm am until "
                   "through ongoing special specials deal deals venue bar".split())


def _tokens(text: str) -> set[str]:
    return {_rank.stem(w) for w in re.findall(r"\$?\d+(?:\.\d+)?%?|[a-z][a-z'’]+", (text or "").lower())}


def tidy_summary(summary: str, title: str, items: list, venue_name: str = "", cap: int = 140) -> str | None:
    """The summary when it tells the reader something the title, the items and `when` do not; else None.
    Sourcing asides ("per the venue's site") are removed, and so is when an offer began ("since Nov 2, 2026",
    "(launched June 1, ...)"): a start date already past tells a reader nothing and reads as a stale offer (judges
    of the 2026-11-18 rolls took McDonald's "since Nov 2" row for an expired one in 9 cities). Cut at a sentence or
    clause boundary, no ellipsis."""
    s = _STARTED.sub("", _SOURCED.sub("", _ASIDE.sub("", summary or "")))
    s = re.sub(r"\s+([,.;])", r"\1", re.sub(r"\s{2,}", " ", s)).strip(" ,;")
    if not s:
        return None
    known = _tokens(title) | _tokens(venue_name) | _SCHED_WORDS | _STOP
    for it in items or []:
        known |= _tokens(str(it.get("name") if isinstance(it, dict) else it))
    new = {w for w in _tokens(s) if w not in known and not re.fullmatch(r"\d{1,2}", w) and len(w) > 2}
    if len(new) < 3:
        return None
    s = _cut(s, cap)
    return (s[:1].upper() + s[1:]) if len(s) >= 20 else None


_ABBR = re.compile(r"\b(?:st|dr|mr|mrs|ms|ave|blvd|vs|oz|lbs?|pcs?|reg|approx|incl|min|max|no|jr|sr|ft|mt|u\.s|a\.m|p\.m)\.",
                   re.I)
_READER_NOTE = re.compile(r"\b(?:the|this|its) (?:excerpts?|page text|text given|snippets?)\b", re.I)
_CUT_OFF = re.compile(r"\b(?:and|or|the|a|an|of|to|for|with|at|in|on|by|may|be|will|is|are|from|including|"
                       r"participating|than|not|but|nor|if|when|per)$", re.I)
_KEEP_CAP = re.compile(r"^(?:[A-Z]{2,}|[A-Z][a-z]*[A-Z]\w*|I|[A-Z][a-z]+'s)\b")    # an acronym, McDonald's, a name's


def one_sentence(s: str | None) -> str | None:
    """(2026-11-20, live) A stored summary as one clean sentence for an agent to relay: its sentences joined by
    semicolons, stray punctuation pairs (".;", " ,") and doubled words ("$8 $8") gone, ending in one full stop.
    "...a limited-time meal deal. prices and participation may vary. excludes delivery.; At participating locations"
    -> "...a limited-time meal deal; prices and participation may vary; excludes delivery; at participating
    locations"."""
    if not s:
        return s
    t = re.sub(r"\s+", " ", s).strip()
    t = re.sub(r"\s+([,;.:!?])", r"\1", t)
    t = re.sub(r"[.;:,]+\s*;", ";", t)                         # ".;" ",;" -> ";"
    t = re.sub(r"(?<!\S)(\S+)(?:\s+\1)+(?!\S)", r"\1", t, flags=re.I)  # "$8 $8 meal", "the the"
    # a verb left hanging where an app button's words were cut ("a limited-time meal deal ordered.")
    t = re.sub(r"\s+(?:ordered|redeemed|purchased)(?=\s*(?:[;.,]|$))", "", t, flags=re.I)
    t = _ABBR.sub(lambda m: m.group(0)[:-1] + "\x00", t)     # "St. Louis", "4 oz. cup" are not sentence ends
    t = re.sub(r"\b(?:for|at) from (?=[$£€]\s?\d)", "from ", t, flags=re.I)   # "for from $5" (review of #42)
    parts = [p.strip().replace("\x00", ".") for p in re.split(r"(?<=[a-z0-9)%\]])[.!?]+\s+(?=\S)|;\s*", t)
             if p.strip(" .;")]
    # (review of #42) the reader's notes about its own input ("the excerpt gives no end date") are no words of the
    # offer; a stored summary cut off mid-clause ("...; prices and participation may", "eligible items, prices and",
    # "at participating") ends at its last whole clause; a part that repeats another, or only its start, goes
    parts = [", ".join(c for c in p.split(", ") if not _READER_NOTE.search(c)) for p in parts]
    parts = [p for p in parts if p.strip(" .;,")]
    parts = [p for i, p in enumerate(parts) if not re.fullmatch(r"(?i)not valid\W*", p) and
             p.lower().rstrip(" .;,") not in {q.lower().rstrip(" .;,") for q in parts[:i]} and
             not any(j != i and len(q) > len(p) and q.lower().startswith(p.lower().rstrip(" .;,")) for j, q in enumerate(parts))]
    if len(parts) > 1 and len(parts[-1].split()) == 1:            # "...; under" (cut after one word)
        parts.pop()
    if parts and parts[-1].count("(") > parts[-1].count(")"):      # cut inside a parenthesis: end before it
        head = parts[-1][:parts[-1].rfind("(")].rstrip(" ,")
        if len(head.split()) >= 3:
            parts[-1] = head
    while parts and _CUT_OFF.search(parts[-1].rstrip(" .;,")):
        last = parts[-1].rstrip(" .;,")
        head = last.rsplit(",", 1)[0] if "," in last else ""
        if len(head.split()) >= 3 and not _CUT_OFF.search(head):
            parts[-1] = head
            break
        parts.pop()
    out = []
    for i, p in enumerate(parts):
        p = p.rstrip(" .;,")
        if i and p[:1].isupper() and not _KEEP_CAP.match(p):
            p = p[:1].lower() + p[1:]
        out.append(p)
    t = "; ".join(out)
    return (t[:1].upper() + t[1:] + ".") if t else None


def _http(u) -> str | None:
    try:
        p = urlparse(str(u or "").strip())
    except ValueError:
        return None
    return str(u).strip() if p.scheme in ("http", "https") and p.netloc and not re.search(r"\s", str(u).strip()) else None


def _local(iso: str | None, tz=None) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)                # stored stamps are UTC
    return t.astimezone(tz) if tz is not None else t


def _day(iso: str | None, tz=None) -> str:
    """"Nov 9": the date of a stored (UTC) stamp at the venue (`tz`), so a check made on the evening of Nov 9 local
    time is not labelled "Nov 10"."""
    t = _local(iso, tz)
    return f"{t.strftime('%b')} {t.day}" if t else ""


def _md(iso: str) -> str:
    """"Nov 15" for an ISO date (no time zone: a capture date is a calendar date)."""
    try:
        d = datetime.strptime(iso[:10], "%Y-%m-%d")
    except ValueError:
        return iso
    return f"{d.strftime('%b')} {d.day}"


def trust_label(deal: dict, evidence: list[dict], tz=None) -> str:
    """How we know, in words. confirmed: "On the venue's site, checked Nov 9". corroborated: two sources. reported:
    "Reported by <host>, <date>; check before you go"."""
    if deal.get("trust_label"):                      # (a chain offer the table holds as uncertain)
        return deal["trust_label"]
    checked = _day(deal.get("last_confirmed") or deal.get("last_checked"), tz)
    kind = deal.get("trust_kind") or _rank.trust_kind({**deal, "evidence": evidence})
    brand = deal.get("scope") == "brand"
    if kind == "confirmed":
        live = [e for e in evidence if e.get("page_confirmed") and not _verify.archived(e.get("url"))]
        arch = [_verify.archived(e.get("url")) for e in evidence if e.get("page_confirmed") and _verify.archived(e.get("url"))]
        if arch and not live:
            # (2026-11-19) read from the newest Wayback capture of the chain's own page (its site refuses our fetcher)
            return f"From the brand's own deals page, archived copy of {_md(max(a[0] for a in arch))}; not checked live"
        ek = next((e.get("kind") for e in evidence if e.get("page_confirmed")), None)
        where = "In the brand's press release" if ek == "press" else \
            "On the brand's site" if brand or ek == "brand_site" else "On the venue's site"
        return f"{where}, checked {checked}" if checked else where
    # reported / corroborated: third parties say so, and the owner's own page did not confirm it. Name the
    # third-party source (not the owner's page that failed the check) and say so plainly
    owned = ("brand_site", "press") if brand else ("venue_site",)
    third = [e for e in evidence if e.get("kind") not in owned] or list(evidence)
    third.sort(key=lambda e: -int(e.get("page_confirmed") or 0))
    e = third[0] if third else {}
    host = (e.get("host") or urlparse(e.get("url") or "").netloc or "one source").removeprefix("www.")
    hosts = list(dict.fromkeys((x.get("host") or urlparse(x.get("url") or "").netloc or "").removeprefix("www.") for x in third))
    hosts = [h for h in hosts if h]
    who = f"{host} and {len(hosts) - 1} other{'s' if len(hosts) > 2 else ''}" if kind == "corroborated" and len(hosts) > 1 else host
    when = _day(e.get("source_date"), tz) or checked
    site = "brand's" if brand else "venue's"
    if "release_repost" in _rank._jlist(_rank._tags(deal).get("origin")):
        # (2026-11-18) the chain's own release, carried by news sites (reposted, or quoted at length by a report
        # grouped with the repost): first-party words, not an independent report
        return f"The brand's press release, as carried by {who}{', ' + when if when else ''}; not on the brand's own site" + \
            _plain.pick("", ", check before you go")
    if _plain.on() and evidence and not _own_source.other_site({**deal, "trust": kind}, evidence):
        own = [x for x in evidence if x.get("kind") in ("brand_site", "venue_site")]
        if any(x.get("page_confirmed") and not _verify.archived(x.get("url")) for x in own):
            return f"From the {site} own site" + (f", last checked {checked}" if checked else "")
        if any(x.get("kind") == "press" for x in evidence):
            return "From the brand's press release" + (f", {when}" if when else "")
        if any(x.get("page_confirmed") for x in own):
            return f"From an archived copy of the {site} own page"
        return "See the linked source"          # nothing we read there holds the offer: no claim about where it is from
    return f"Reported by {who}{', ' + when if when else ''}" + \
        _plain.pick("", f"; not confirmed on the {site} site, check before you go")


def _imperial(tz_name: str) -> bool:
    return tz_name.startswith(("America/", "US/", "Pacific/Honolulu")) and bool(_US_TZ.match(tz_name))


def distance_text(m: float, tz_name: str = "") -> str:
    """"7 min walk" up to 1.5 km. Beyond that the straight line says little about the walk (a river, a freeway), so
    it is given as a distance: "about 1.8 mi away" (km outside the US)."""
    if m <= WALK_TEXT_MAX_M:
        return f"{_rank.walk_min(m)} min walk"
    if _imperial(tz_name) or not tz_name:
        return f"about {m / 1609.34:.1f} mi away"
    return f"about {m / 1000:.1f} km away"


# currencies written with a bare "$" in their own country: labelled, so "$8" in Toronto is not read as US dollars
_DOLLAR_LABEL = {"cad": "CA$", "aud": "A$", "nzd": "NZ$", "mxn": "MX$", "sgd": "S$", "hkd": "HK$"}
_BARE_DOLLAR = re.compile(r"(?<![A-Za-z$])\$(?=\s?\d)")


def currency_of(d: dict) -> str | None:
    """ISO 4217 code (lower case) from the deal's `currency` tag, or None when it carries none."""
    v = next(iter(_rank._jlist((d.get("tags") or {}).get("currency"))), None)
    return str(v).lower() if v else None


def _currency(d: dict) -> str:
    """The currency sign prices of this deal are shown with: the sign of its own text (never converted), with a
    bare "$" labelled by the deal's `currency` tag where that is not the US dollar ("CA$")."""
    m = re.search(r"[£€¥]", f"{d.get('title') or ''} {d.get('summary') or ''}")
    return m.group(0) if m else _DOLLAR_LABEL.get(currency_of(d) or "", "$")


def _money_text(text: str, d: dict) -> str:
    label = _DOLLAR_LABEL.get(currency_of(d) or "")
    return _BARE_DOLLAR.sub(lambda m: label, text) if label and text else text


def _price(p: float, sym: str = "$") -> str:
    return "free" if p == 0 else f"{sym}{p:.2f}" if p != int(p) else f"{sym}{int(p)}"


def _price_said(x: dict, sym: str = "$") -> str:
    """An item's price as an answer says it: "$10-$12" for a stored range, "from $6" for a floor (price_terms)."""
    p = _price(x["price"], sym)
    mx = _rank._num(x.get("price_max"))
    if mx is not None and x["price"]:
        return f"{p}-{_price(mx, sym)}"
    return f"from {p}" if x.get("price_from") and x["price"] else p


def _items(d: dict, cap: int) -> list[dict]:
    out = []
    for it in _rank._jlist(d.get("items")):
        if len(out) >= cap:
            break
        if isinstance(it, dict) and it.get("name"):
            name = _cut(_ASIDE.sub("", _clean(it["name"], 200)), 60)
            if not name:
                continue
            x = {"name": _money_text(name, d)}
            if _rank._num(it.get("price")) is not None:
                x["price"] = _rank._num(it.get("price"))
                # (2026-12-06, atlas/price_terms.py) a range ("$10-$12": price is the floor) or a floor ("from $6")
                if _rank._num(it.get("price_max")) is not None:
                    x["price_max"] = _rank._num(it.get("price_max"))
                elif it.get("price_from"):
                    x["price_from"] = True
            out.append(x)
    return out


def _title_states(title: str, items: list[dict]) -> bool:
    """The title already says every item and price."""
    words = {_rank.stem(t) for t in re.findall(r"[a-z]+", title.lower())}
    return bool(items) and all(f"{x['price']:g}" in title.replace(".00", "") for x in items if "price" in x) and \
        all(any(_rank.stem(w) in words for w in re.findall(r"[a-z]+", x["name"].lower())) for x in items)


_AREA_WORDS = re.compile(r"(?:prices?|participation)[^.;]{0,40}(?:vary|higher|differ)[^.;]{0,60}|"
                         r"(?:excludes?|not (?:valid|available) in)\s+(?:alaska|hawaii|ak|hi)[^.;]{0,40}|"
                         r"(?:at|in) (?:select|participating) (?:locations?|restaurants?|stores?)[^.;]{0,40}", re.I)


@lru_cache(maxsize=20000)
def _kinds(text: str, brand: str | None = None, skip: str | None = None) -> tuple[set[str], set[str]]:
    """(the dishes a piece of text names, which of "food" and "drinks" they are), by the taxonomy; `skip`: the venue."""
    ids = {i for i, _ in ontology.dishes_in(text, brand=brand, skip=skip)}
    up = ontology.closure_up(ids)
    return ids, {k for k, roots in (("food", {"food", "dessert"}), ("drinks", {"drinks"})) if up & roots}


def food_first(row: dict, d: dict, drinks_ask: bool) -> None:
    """(2026-12-27, docs/DECISIONS.md "The row shown names the food") A row's title that leaves the food out names it
    first, as `say` does: "$7 personal deep dish pizza (part of: <title>)". Two cases: the asked food is in the item
    list and not the title (`matched_item`), or the title names drinks and no food while an item is food (not for a
    drinks ask). Only an item with its own positive price is named (an unpriced or free one often hangs on a purchase
    or on the drinks' terms), in the stored words; no price is added to a name that states its own money terms."""
    brand = d.get("brand_key") or (d.get("venue") or {}).get("brand_key")
    title, mi = row["title"], row.get("matched_item")
    named, kinds = _kinds(title, brand, row["venue"].get("name"))
    if mi and _kinds(mi["name"], brand)[1] == {"food"}:
        item = None if ontology.closure_up(named) >= _kinds(mi["name"], brand)[0] else mi
    elif kinds == {"drinks"} and not drinks_ask:
        food = [x for x in _items(d, 40) if x.get("price") and _kinds(x["name"], brand)[1] == {"food"}]
        item = min(food, key=lambda x: "$" in x["name"], default=None)
    else:
        item = None
    if not item or not item.get("price") or row.get("branch_note"):   # (a branch price: the row already says it)
        return
    if item["price"] in {a for a, how in _price_terms._money(f"{title} {d.get('summary') or ''}") if how == "off"}:
        return                                       # (an amount off, not the item's price)
    name = item["name"]
    if len(name) > 52 and "," in name and not name.endswith(")"):   # (stored names are trimmed at 60)
        name = name[:name.rindex(",")]
    if name.count("(") > name.count(")"):
        name = name[:name.rindex("(")]
    name = _DANGLING.sub("", name)
    if not re.search(r"[$%]|\boff\b", name, re.I):
        said = _price_said(item, _currency(d))
        name = name if name.lower().startswith(said.lower()) else f"{said} {name}"
    row["title"] = f"{name[:1].upper()}{name[1:]} (part of: {title})"


def area_note(d: dict) -> str | None:
    """Where a chain offer holds, as the source says it (2026-11-18): "at participating locations", "prices may vary;
    higher in AK and HI", "only in CA, NV". From the row's caveat / gate tags, its regions and the source's own words
    in the summary; None for an offer the source states for every US branch."""
    tags = d.get("tags") or {}
    cav = {str(c).lower() for c in _rank._jlist(tags.get("caveat"))}
    gates = {str(g).lower() for g in _rank._jlist(tags.get("gate"))}
    parts = []
    m = _AREA_WORDS.search(str(d.get("summary") or "")) or _AREA_WORDS.search(str(d.get("title") or ""))
    said = _clean(m.group(0), 100).rstrip(" ,") if m else ""
    if "participating_locations" in cav or "select_locations" in gates:
        parts.append("at participating locations")
    if said and not re.search(r"participating|select", said, re.I):
        parts.append(said[0].lower() + said[1:])
    elif "prices_vary" in cav:
        parts.append("prices may vary by location")
    regions = [str(r).upper() for r in _rank._jlist(d.get("regions")) if r]
    # (2026-12-21, atlas/chain_regions.py) the metro areas it runs in, said with its states
    from . import chain_regions as _chain_regions
    metros = [_chain_regions.METROS[m][0] for m in _rank._jlist(tags.get("metro")) if m in _chain_regions.METROS]
    if regions or metros:
        parts.append("only in " + ", ".join((regions + metros)[:8]))
    if d.get("price_note"):
        # its price is higher where this branch is: the national price is not served (chain_regions.unpriced_here)
        parts.insert(0, d["price_note"])
    # (2026-11-20) a hand-read offer (ontology.json chain_offer_terms) says what each of its sources says: McDonald's $8
    # Quarter Pounder meal is "at participating restaurants" in its release and "$8 today in the app" on its deals page
    e = _chain_offers.release_terms(d.get("brand_key") or (d.get("venue") or {}).get("brand_key"), d.get("title"))
    if e and e.get("app_note"):
        parts = [p for p in parts if p != "at participating locations"] + [e.get("serve_note") or e.get("note") or "",
                                                                             e["app_note"]]
    # (2026-11-20, chain happy hours) the chain's own fine print on when and where, and the state's law at the branch
    if "times_vary" in cav and not any("vary" in p for p in parts):
        parts.append("times vary by location")
    if "bar_area_only" in cav:
        parts.append("in the bar area only")
    if "where_legal" in cav or (_chain_offers.is_happy_hour(d) and (lambda p: p["drinks"] or p["drink_words"])(
            _chain_offers.happy_hour_parts(d))):
        # (blind check: 4 of 4 chains' pages say "where permitted by law" / "void where prohibited" for their drink
        # happy hour; true of every one, so said for every chain happy hour with drinks)
        parts.append("not where prohibited by law")
    # (review of PR #52) where the chain's own page says it does not run (chain_offers.page_limits): the states are
    # never served (rank.attach_brand_deals) and said here; a county, a city list or one item's own locations are said
    nr = [str(x).upper() for x in _rank._jlist(tags.get("not_region")) if x]
    if nr:
        parts.append("not valid in " + ", ".join(nr[:8]))
    parts += [str(x) for x in _rank._jlist(tags.get("limit_note")) if x][:3]
    lim = _rank.order_limit(d)
    if lim and not _rank.order_limit({"title": d.get("title")}):
        parts.append(lim)                        # (panel 57) a per-order limit the terms state
    if d.get("law_note"):
        parts.append(d["law_note"])
    return "; ".join(dict.fromkeys(p for p in parts if p)) or None


DEAL_CLASSES = ("offer", "everyday_price", "menu_price")
EVERYDAY_PARAM = ("include", "exclude")


def deal_class(d: dict) -> str:
    """(2026-11-29, owner decision) The served class of a row (DEAL_CLASSES): `everyday_price` for a standing value
    menu, everyday staple or menu price
    (rank.is_standing / menu_price_of, find-mode groups everyday / menu_price, a price read off the shop's name);
    else `offer`. (2026-12-07, owner decision 2) `menu_price` for a row atlas/menu_prices.py calls a plain menu price
    (served only under `menu_prices`). Pure."""
    if d.get("menu_kind"):
        return "menu_price"
    if d.get("name_row") or d.get("group") in ("everyday", "menu_price") or _rank.menu_price_of(d) or \
            (d.get("standing") if "standing" in d else _rank.is_standing(d)):
        return "everyday_price"
    return "offer"


def everyday_row(d: dict) -> bool:
    """A row of either everyday class (what `everyday=exclude` leaves out). Pure."""
    return deal_class(d) != "offer"


def _shape(d: dict, evidence: list[dict], brand_names: dict, full: bool = False, slim: bool = False, tz=None,
           now: datetime | None = None, at: datetime | None = None) -> dict:
    """One deal as served. Lean by default: nothing empty, nothing said twice. full=True adds every `why` factor,
    all items, the stored summary and title, the venue's website and every source. slim=True (the `also` list)
    keeps only what a card or a sentence needs. A row last checked longer ago than AGE_MARK_S (9 days, a chain offer
    48 hours) carries `age_note` ("last checked Nov 9") in every shape."""
    v = d.get("venue") or {}
    gates = sorted(set((d.get("tags") or {}).get("gate") or []))
    when = {k: x for k, x in d["when"].items() if x is not None}
    standing = when.pop("_standing", None)   # (review of #79) rank's status before a holiday hedge; never served
    hol = when.get("holiday")
    o = d.get("offer") or {}
    if o.get("offer_kind") == "lto" and not d.get("valid_to") and when.get("text") and \
            _chain_offers._LTO.search(str(o.get("terms") or "")) and \
            not re.search(r"\b(?:ongoing|permanent|standing|everyday)\b", str(o.get("terms") or ""), re.I) and \
            "limited" not in f"{when['text']} {d.get('title') or ''}".lower():
        # (2026-11-20, live) a chain's limited-time offer with no end date says so where its schedule is said (the $4
        # breakfast meal's "limited time" was only inside a garbled summary), when its own terms say so (the blind
        # judge: Taco Bell's "ongoing" Luxe Box is typed lto, and must not read "limited time")
        when["text"] += ", limited time"
    raw_title = _clean(_rank.title_open_days(d.get("title"), d, d.get("venue")), 160)
    title = _money_text(_cut(tidy_title(raw_title, bool(when.get("schedule"))), 110), d)
    if d.get("_sibs"):                               # other offers from the same sentence (same_sentence)
        title = _cut(join_offers(title, [_money_text(_cut(tidy_title(_clean(s["title"], 160), bool(when.get("schedule"))),
                                                          110), d) for s in d["_sibs"]]), 160)
    items = _items(d, 8 if full else 3)
    concrete = bool(re.search(r"[$£€%]\s?\d|\d\s?%|\bfree\b|\bhalf\b|\bbogo\b|buy (?:one|1)", title, re.I))
    if not full:
        if _title_states(raw_title, items) or concrete:
            items = []                               # the title is the offer; the item list would repeat it
        items = [x for x in items if "price" in x] or items
    # lean: a concrete title (a price, a discount, something free) is the offer; the summary would say it again
    summary = _cut(one_sentence(_clean(d.get("summary"), 400)), 300) if full else None if concrete else \
        tidy_summary(one_sentence(_clean(d.get("summary"), 400)), raw_title, _rank._jlist(d.get("items")), v.get("name") or "")
    summary = _money_text(summary, d) if summary else summary
    cur = currency_of(d)
    rnd = lambda x: round(x, 5) if isinstance(x, (int, float)) else None  # noqa: E731
    venue = {"name": _clean(v.get("name"), 80), "addr": _clean(v.get("addr"), 120) or None, "lat": rnd(v.get("lat")),
             "lon": rnd(v.get("lon")), "distance_m": int(v.get("distance_m") or 0),
             "walk_min": _rank.walk_min(v.get("distance_m") or 0), "website": _http(v.get("website")) if full else None}
    bk = d.get("brand_key") or v.get("brand_key")
    urls = list(dict.fromkeys(u for u in (_http(e.get("url")) for e in evidence) if u))
    kind = d.get("trust_kind") or _rank.trust_kind({**d, "evidence": evidence})
    n_src = len(urls) if full else 2 if kind == "corroborated" else 1
    why = {k: x for k, x in d["why"].items() if full or k == "value" or isinstance(x, str) or x < 0.9}
    checked = _local(d.get("last_confirmed") or d.get("last_checked"), tz)
    old = bool(checked and now and
               (now - checked).total_seconds() > AGE_MARK_S["brand" if d.get("scope") == "brand" else "venue"])
    # (2026-12-04, docs/ONTOLOGY.md step 2) typed refs: the row's own object and its venue's, as get_object takes
    # them. A chain offer is a ChainOffer; a row built for the request (a price read off a shop's name) is no object
    if v.get("venue_id"):
        venue["ref"] = {"type": "Venue", "id": v["venue_id"]}
    out = {"id": d["deal_id"], "ref": None if d.get("name_row") or d.get("event_rule") else
           {"type": "ChainOffer" if "offer" in d else "Deal", "id": d["deal_id"]},
           "title": title,
           "title_raw": raw_title if full and raw_title != title else None,
           "summary": summary if summary and summary.lower().rstrip(".") != title.lower().rstrip(".") else None,
           "venue": {k: x for k, x in venue.items() if x is not None},
           "brand": (brand_names.get(bk) or bk) if bk else None,
           # a chain: a national offer (the same at every store), or a deal at one branch of a chain
           "chain": True if d.get("chain") or d.get("chain_venue") else None,
           "items": items or None, "when": when,
           "gates": gates or None,
           # (2026-12-06) who can get it and what it needs, typed, from the row's own words (atlas/conditions.py):
           # [{"kind", "value", "amount", "text", "source"}]; absent = none stated
           # (lean: the typed part only; `text` stays where it is the whole condition, `source` only with fields=full)
           # (chain-fixes2) a chain offer's only typed condition is its stored meal period ("breakfast hours")
           "conditions": (_conditions.lean(d.get("chain_conditions"), full) if d.get("chain_conditions") else None)
           if "offer" in d or d.get("name_row") else _conditions.lean(_conditions.for_row(d), full),
           # (owner, 2026-11-19) an answer that needs the chain's app or free rewards account says so: "the app"
           "needs": d.get("needs"),
           "code": _clean(d.get("code"), 24) if d.get("code") else None,
           "standing_menu": True if d.get("standing") else None,
           # what kind of row this is, when it is not an offer: only "menu_price" is said (owner decision 2026-12-07);
           # a standing price carries no class field (review of #91), and `everyday=exclude` leaves both out
           "deal_class": "menu_price" if deal_class(d) == "menu_price" else None,
           # (2026-12-04, board #72) a plain menu price, in any group (a far one sits in `farther`): what the item
           # costs there, never an offer; ranked after every offer of an item ask
           # (2026-12-07, owner decision 2) with the split on (atlas/menu_prices.py), only the rows of `menu_prices`
           "menu_price": (True if d.get("menu_kind") else None) if _menu.on() else
           (True if _rank.menu_price_of(d) or d.get("group") == "menu_price"
            or (d.get("find") and "menu price" in str(d.get("label") or "")) else None),
           "note": d.get("note"),                 # "price not listed" | "new members only" | "venue match"
           # find mode (an item / meal / channel ask): the row's group and a short human label ("on now", "everyday
           # price", "at a burrito place", "in the app")
           # (best mode: the note is the label, with "not percent-off" when the row is not the asked kind of deal)
           "group": d.get("group"),
           "fits": d.get("fits"),                 # why it comes early for the group or family asked for (who.py)
           "label": d.get("label") or "; ".join(x for x in (d.get("note"), d.get("dtype_note")) if x) or None,
           # the asked item, when it is in the deal's item list rather than its title ("pizza" in an oyster happy hour)
           "matched_item": ({**d["matched_item"], "name": _money_text(_cut(_clean(d["matched_item"]["name"], 80), 60), d)}
                            if d.get("matched_item") else None),
           # the deal answered the asked dish through the taxonomy: "Quarter Pounder (a burger)"
           "matched_dish": _dish_note(d.get("matched_dish")),
           # (2026-12-04, owner) the same as data, from the ontology's links: exact | narrower | broader | contains | near
           "match": _match_info(d.get("match_rel")),
           "shown_before": True if d.get("shown_before") else None,  # this client was shown it within the last day
           "no_terms": True if d.get("terms") is False else None,    # states no price, discount or free item
           # only third parties say so (trust reported / corroborated): never tier 1, never the lead of `say` while a
           # deal confirmed on the owner's own site is on
           "third_party": True if d.get("third_party") else None,
           # (2026-12-21) its sources really are other sites (own_source.other_site): the words "reported by" rest on this
           "other_site": True if _own_source.other_site(d, evidence) else None,
           "currency": cur.upper() if cur and cur != "usd" else None,
           "trust": kind, "trust_label": trust_label({**d, "trust_kind": kind}, evidence, tz),
           # (2026-12-16) a sponsor deal a game turned on: why it is on, how to redeem it (app / in store / code), and
           # where the rule comes from (atlas/event_triggers.py). Never the game's data beyond the reason
           "trigger": d.get("trigger"),
           "sources": urls[:n_src],
           "last_checked": checked.date().isoformat() if checked else None,   # the venue's local date
           "age_note": f"last checked {_day(d.get('last_confirmed') or d.get('last_checked'), tz)}" if old else None,
           "score": round(d["score"], 3), "rank_tier": d.get("rank_tier"),
           # value plus the factors that pulled the score down; a factor not listed is 0.9 or better
           "why": why}
    # round 10: caveats ingest wrote on the row (`shared_menu`: one menu for every branch, so the price is the
    # chain-of-branches' menu, not this branch's own page; `prices_vary` ...), with fields=full
    if full:
        cav = sorted({str(c) for c in _rank._jlist((d.get("tags") or {}).get("caveat"))})
        if cav:
            out["caveats"] = cav
    if out.get("chain"):
        pa = _chain_offers.price_at_branch(d.get("offer") or {"brand_key": bk, "title": d.get("title")}, v)
        if pa:
            # (2026-11-23 panel baseline) the chain's own exception for this branch: Dave & Buster's Times Square
            # entree is $9.99, not the $4.99 the offer's headline states
            out["title"] = pa.get("title") or out["title"]
            if out.get("items"):
                out["items"] = [{**x, "price": pa["price"]} if "price" in x else x for x in out["items"]]
            else:
                out["items"] = [{"name": pa.get("item") or "this branch's price", "price": pa["price"]}]
            out["branch_note"] = pa.get("note") or f"${pa['price']:g} at this branch"
        out["area_note"] = area_note(d)
        if d.get("price_note"):
            out["price_note"] = d["price_note"]       # (2026-12-21) "price varies here (higher in CA)"
        if d.get("law"):
            out["law"] = {k: d["law"].get(k) for k in ("state", "rule", "source", "read")}
        e = _chain_offers.release_terms(bk, d.get("title"))
        if e and e.get("label"):
            # (2026-11-20) said in the label too ("may need the app"), with every source the entry rests on
            out["label"] = "; ".join(x for x in (out.get("label"), e["label"]) if x)
            out["sources"] = list(dict.fromkeys(out["sources"] + [s["url"] for s in e.get("sources") or []]))
    st = d.get("serve_tier")
    said, label = str((out.get("when") or {}).get("text") or ""), out.get("label")     # the ranker's own words
    if st:
        # (2026-11-20, tiered serving; atlas/tiers.py) the row's tier and the day its page was read, so a calling agent
        # can phrase it: `confirmed` may be said to be on, "per the venue's site, checked <date>"; `stated` is a lead,
        # never "on now": its status is "unconfirmed" (`window` says where its stated hours stand) and it says so
        pc = _local(d.get("page_checked"), tz)
        out["tier"], out["page_checked"] = st, pc.date().isoformat() if pc else None
        site = _tiers.site_word(v)
        day = _day(d.get("page_checked"), tz)
        if st == "confirmed":
            out["trust_label"] = f"Per {site}, checked {day}" if day else f"Per {site}"
        elif listed_windows(d) and ((out.get("when") or {}).get("status") in LISTED_STATUS or (
                (out.get("when") or {}).get("holiday") and standing in LISTED_STATUS)):
            # (2026-11-27, after #78) a row whose days and hours the rolling specials parser read off the venue's own
            # dated listing (one row per window, found_by 'rolling:<page>'): its window is the page's structure, so
            # the answer states it and says truly where it stands ("starts at 2pm, until 5pm" at 1:25pm, not "now"),
            # while the row stays a lead (`stated`: status "unconfirmed", never the confirmed wording) until the
            # promotion rule (tiers.py) makes it `confirmed`. Chief's Da Crab Shack's Mon & Wed-Fri 2-5pm happy hour
            # was served at 1:25pm as window "now", "times not confirmed".
            out["when"] = listed_when(out["when"], d, v, site, standing, at)
            out["trust_label"] = (f"{_cap(site)} lists it{' (read ' + day + ')' if day else ''}; not confirmed, check "
                                  "before you go")
            if out.get("label"):
                out["label"] = re.sub(r"(?:likely )?on (?:now|then)|starts soon|later (?:today|that day)",
                                      lambda m: f"{m.group(0)} by its listing, not confirmed", out["label"])
        elif page_times(d) and ((out.get("when") or {}).get("status") in LISTED_STATUS or (
                (out.get("when") or {}).get("holiday") and standing in LISTED_STATUS)):
            # (2026-12-15, random-city eval, Baltimore evening) a lead kept out of `confirmed` only for reasons that
            # are not about its times (whose site it is, several branches, no offer word in the quote): the quote on
            # the venue's page states the stored days and hours (tiers.decide raised no schedule reason), so they are
            # said, with where they stand now. 7 of 8 happy-hour rows read "times not confirmed" at 5:30pm while
            # their pages listed Mon-Fri 3-6pm and the like. The row stays a lead: status "unconfirmed",
            # `listed_status` the window's real standing
            out["when"] = listed_when(out["when"], d, v, site, standing, at, hedge="")
            out["trust_label"] = (f"{_cap(site)} lists it{' (read ' + day + ')' if day else ''}; not confirmed, check "
                                  "before you go")
            if out.get("label"):
                out["label"] = re.sub(r"(?:likely )?on (?:now|then)|starts soon|later (?:today|that day)",
                                      lambda m: f"{m.group(0)} by its listing, not confirmed", out["label"])
        else:
            w = dict(out["when"])
            # (2026-12-15, random-city eval: Ridge Grill's 4-6pm happy hour, days not listed, asked at 5:30pm, read
            # "listed for another time") rank's own `window` for a days-not-listed row (status "unconfirmed": where
            # its hours stand on the clock) is kept; only a status rank leaves without one falls back to "other"
            w["window"] = {"on_now": "now", "on_then": "now", "starts_soon": "now", "later_today": "later"}.get(
                w.get("status"), w.get("window") if w.get("window") in ("now", "later", "other") else "other")
            price_only = bool(d.get("standing") or _rank.menu_price_of(d) or d.get("group") in ("everyday", "menu_price"))
            w["text"] = ("price as listed, not confirmed; " if price_only else "times not confirmed; ") + _rank.CHECK
            sched = w.get("schedule") or _rank.schedule_text(d, v)
            if not price_only and sched and w["window"] in ("later", "other"):
                # (2026-11-23 panel baseline: The Trestle Inn's 10-11pm late-night happy hour was served at 4:30pm,
                # bar closed, as "times not confirmed") a lead whose listed hours are not now says when they are
                w["text"] = (f"listed for {'later' if w['window'] == 'later' else 'another time'}: {sched}; not "
                             f"confirmed; " + _rank.CHECK)
            elif not price_only and sched and w["window"] == "now" and w.get("status") == "unconfirmed" and \
                    _rank.days_unstated(d) and (d.get("start_time") or d.get("end_time")):
                # (2026-12-15, Ridge Grill) days not listed, listed hours on the clock now: those hours are said
                w["text"] = f"listed for now: {sched}; not confirmed; " + _rank.CHECK
            start = _rank._hm(d.get("start_time"))
            soon = not price_only and bool(sched) and w.get("status") == "starts_soon" and start is not None
            if soon:
                # (2026-12-15, NYC wedge eval) a lead whose page states a start that is still ahead says that start.
                # "times not confirmed" sent readers (and people) to Blue Pearl at 3:35pm for a 5-7pm social hour,
                # Harlem Shake for 4-7pm, Flame for 4:30-7:30pm; both blind readers judged those rows not on, for want of
                # the start the store holds. Only with a stored start (never one assumed from opening hours)
                w["text"] = f"listed from {_rank.clock(start)}: {sched}; not confirmed; " + _rank.CHECK
                w["window"] = "later"
            w.update(status="unconfirmed", hedged=True)
            for k in ("minutes", "schedule", "off_hour") if not soon else ("minutes", "off_hour"):
                w.pop(k, None)              # (no stated time is passed on as if it held; a stated start is the page's)
            out["when"] = w
            out["trust_label"] = (f"{_cap(site)} mentions it{' (read ' + day + ')' if day else ''}; not confirmed, check "
                                  "before you go")
            if out.get("label"):
                out["label"] = re.sub(r"(?:likely )?on (?:now|then)|starts soon|later (?:today|that day)",
                                      f"listed from {_rank.clock(start)}" if soon else "times not confirmed",
                                      out["label"])
    if st == "stated" and _plain.on():
        # (2026-12-21, owner; atlas/plain.py) the fields above are kept as they are; the words are the page's days and hours
        sched = _rank.schedule_text(d, v)
        price_only = bool(d.get("standing") or _rank.menu_price_of(d) or d.get("group") in ("everyday", "menu_price"))
        out["when"] = {**(out.get("when") or {}), "text": _plain.stated_text(
            said, d, sched, _rank.run_days(d, _rank._days(d), "today"), price_only)}
        out["trust_label"] = out["trust_label"].split("; not confirmed")[0]
        if label:
            out["label"] = re.sub(r"\bon (?:now|then)\b", _plain.OPEN_ENDED, label) if _plain.odd_window(d) else label
    if d.get("name_row"):                    # round 10: a slice price read off the shop's name, not a menu
        out["trust_label"] = "The price is in the shop's name on the map (OpenStreetMap)" + \
            _plain.pick(", not read off a menu", "; not confirmed on a menu, check before you go")
        if out.get("label"):
            out["label"] = out["label"].replace("; reported, not confirmed", "").replace(f"; {_plain.ELSEWHERE}", "") + \
                "; price from the shop's name"
        out["price_source"] = "venue_name"
    if out.get("when") and out["when"].get("text"):
        # (2026-12-15, random-city eval) a deal limited to some days names them wherever its time is said: five
        # Tuesday-only Baltimore rows read "times not confirmed" with no "Tuesday" (right that day, wrong on any other)
        out["when"] = {**out["when"], "text": name_days(out["when"]["text"], d)}
        who = _rank.condition_of(d) or ""
        if who.endswith(" only") and who not in out["when"]["text"]:      # ("price as listed" replaced the ranker's words)
            out["when"]["text"] += f"; {who}"
        if hol and "may not run on" not in out["when"]["text"]:
            out["when"].update(text=f"{out['when']['text']}; may not run on {hol}", hedged=True)
    if d.get("past_dated"):
        # (2026-12-21) said wherever the row is served: its own source carries a past date (atlas/past_dated.py)
        out["label"] = "; ".join(x for x in (out.get("label"), f"{d['past_dated']}, may have changed") if x)
    if slim:
        out = {k: out.get(k) for k in ("id", "ref", "title", "venue", "when", "gates", "conditions", "needs", "code", "note", "label", "deal_class", "matched_item", "shown_before", "currency",
                                      "area_note", "law", "trust", "third_party", "other_site", "trust_label", "sources", "score", "age_note",
                                      "tier", "page_checked", "trigger")}
        out["venue"] = {k: x for k, x in out["venue"].items() if k != "addr"}
    return {k: x for k, x in out.items() if x is not None}


# (2026-11-27, after #78) where a listed window stands, for a `stated` row whose days and hours come from the venue's
# own dated listing: the rank status it keeps as `listed_status`, and the coarse `window` (starts_soon is "later":
# the offer is not on yet)
LISTED_STATUS = {"on_now": "now", "on_then": "now", "starts_soon": "later", "later_today": "later", "other_day": "other"}


# (2026-12-15) tier reasons that say nothing about a row's days and hours: a `stated` row held back only by these has
# its stored days and hours in the quote on its page (tiers.decide: no days_not_in_quote, hours_not_in_quote,
# several_windows, schedule_conflict or day_heading_conflict), so its times are said (page_times)
TIME_NEUTRAL_REASONS = frozenset({"identity_unknown", "identity_multi_location", "multi_branch", "no_offer_words",
                                  "several_places_on_page", "price_not_on_page", "kids_line", "review_text",
                                  "group_offer"})


_DAY_NAMED = re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:days?|s)?\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b|"
                        r"\bweekdays?\b|\bweekends?\b|\bdaily\b|\bevery ?day\b|\bnightly\b", re.I)


def limited_days(d: dict) -> list[int] | None:
    """The days a deal is limited to, over all its windows (its own words completing a row that stores none), or None
    when it runs every day or its days are not listed. Pure."""
    got: set[int] = set()
    for x in _rank.window_views(d):
        x = x if "_text_sched" in x else _rank.with_text_schedule(x)
        ds = _rank._days(x)
        if not ds:
            return None                      # some window runs every day, or its days are not listed
        got |= set(ds)
    return sorted(got) if got and len(got) < 7 else None


def name_days(text: str, d: dict) -> str:
    """`when.text` naming the days of a day-limited deal when it does not already: "times not confirmed; check
    before you go" -> "Tue only; times not confirmed; ...", "likely on now, from 5pm, end not listed" -> "..., Tue
    only". Pure."""
    days = limited_days(d)
    if not days or not text or _DAY_NAMED.search(text):
        return text
    said = f"{_rank._days_text(days)} only"
    if text.startswith(("times not confirmed", "price as listed")):
        return f"{said}; {text}"
    first, sep, rest = text.partition("; ")
    return f"{first}, {said}{sep}{rest}"


def listed_on_now(d: dict) -> bool:
    """A served `stated` lead that is on at the asked moment by the days and hours its own page lists (listed_when's
    `listed_status`). Pure."""
    w = d.get("when") or {}
    return d.get("tier") == "stated" and w.get("listed_status") in ("on_now", "on_then") and w.get("window") == "now"


def page_times(d: dict) -> bool:
    """A `stated` row whose page states its times: every tier reason is in TIME_NEUTRAL_REASONS (none about days or
    hours, staleness, a missing page or a doubted refresh), and the row stores a start or an end. Not a menu or
    everyday price. Pure."""
    why = {r for r in str(d.get("tier_reasons") or "").split(",") if r}
    if not why or not why <= TIME_NEUTRAL_REASONS or not (d.get("start_time") or d.get("end_time")):
        return False
    return not (d.get("standing") or _rank.menu_price_of(d) or d.get("group") in ("everyday", "menu_price"))


def listed_windows(d: dict) -> bool:
    """The row's days and hours are the rolling specials parser's (atlas/rolling.py: found_by 'rolling:<page>'), with
    both a start and an end: read off the venue's own dated listing, one row per window. (review of #79) Not a window
    that runs past midnight into the next morning's business hours (ends after 6am: "Wed 11pm-6pm", "Mon 4pm-3pm" on
    the 11-27 copy, a page's slip read literally): such a row keeps the plain lead wording ("times not confirmed").
    Pure."""
    if d.get("past_dated") or not (str(d.get("found_by") or "").startswith("rolling:") and d.get("start_time") and d.get("end_time")):
        return False
    s, e = str(d["start_time"])[:5], str(d["end_time"])[:5]
    return not (e < s and e > "06:00")


def _iso_date(v):
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date() if v else None
    except ValueError:
        return None


def listed_when(when: dict, d: dict, v: dict | None, site: str, standing: str | None = None,
                at: datetime | None = None, hedge: str = "not confirmed; ") -> dict:
    """The `when` of a listed-window lead: rank's own words for where the window stands ("on now until 5pm", "starts
    at 2pm, until 5pm", "Thu 2-5pm"), attributed to the listing and hedged; status "unconfirmed" (a lead), with
    `listed_status` the window's real standing and `window` now | later | other from it. The schedule and the
    minutes are kept: they are the page's. (review of #79) On a holiday rank has already hedged the row (status
    unconfirmed, `holiday`, "may not run on the holiday"): `standing` is where its window stood before that, its
    words are kept. Pure."""
    w = dict(when)
    st = w.get("status")
    if st not in LISTED_STATUS and w.get("holiday") and standing in LISTED_STATUS:
        st = standing
    w["listed_status"], w["window"] = st, LISTED_STATUS.get(st, "other")
    sched = w.get("schedule") or _rank.schedule_text(d, v)
    said = str(w.get("text") or "").split("; ")[0]
    lead = said if said else (sched or "")
    if not hedge and sched and lead and sched not in lead:
        # (2026-12-15, page_times) "on now until 6pm; listed Mon-Fri 3-6pm by the restaurant's site": no
        # parenthesis inside the answer sentence's own
        w["text"] = f"{lead}; listed {sched} by {site}; {_rank.CHECK}"
    else:
        if sched and sched not in lead:
            lead = f"{lead} ({sched})" if lead else sched
        w["text"] = f"{lead}, as {site} lists it; {hedge}{_rank.CHECK}"
    w.update(status="unconfirmed", hedged=True)
    if sched:
        w["schedule"] = sched
    w.pop("off_hour", None)
    return w


def _dish_note(m: dict | None) -> str | None:
    """How a dish match went through the taxonomy (rank.match_detail "dish"): "Quarter Pounder (a burger)", or for a
    variant's parent "burger (cheese is an option)". None for a direct match."""
    if not m:
        return None
    if m.get("distance") == -2:
        return f"{m['label']} (includes a {ontology.label(m['asked'])})"
    if m.get("distance") == -1:
        return f"{m['label']} (asked for {m.get('asked_as') or ontology.label(m['asked'])})"
    return f"{m['label']} (a {ontology.label(m['asked'])})"


def _match_info(m: dict | None) -> dict | None:
    """How a row relates to the asked dish, as data read off the ontology's own links (ontology.json `broader` and
    `contains`, the link types docs/ONTOLOGY.md declares): {"relation", "asked", "dish", "label"[, "link", "diet"]}.
    relation: "exact" (the asked dish itself), "narrower" (a kind of it, down `broader` links: a McDouble for
    "cheeseburger"), "broader" (the dish it is a kind of, or another way of making that one, taken because the asked
    dish is `ask_parent`: a plain burger or a smash burger for "cheeseburger"; labelled and ranked after the exact
    rows), "contains" (a bundle that holds it), "near" (the dish, its diet only nearly said: a veggie burger for
    "vegan burger"). `matched_dish` is the same in words."""
    if not m:
        return None
    k = m.get("distance")
    rel = "near" if m.get("near_diet") else "exact" if k == 0 else "broader" if k == -1 else "contains" if k == -2 else "narrower"
    out = {"relation": rel, "asked": m["asked"], "dish": m["linked"], "label": ontology.label(m["linked"])}
    if rel in ("narrower", "broader"):
        out["link"] = "broader"
    elif rel == "contains":
        out["link"] = "contains"
    elif rel == "near":
        out["diet"] = m["near_diet"]
    return out


# ---------------------------------------------------------------- say

def _offer(d: dict, raw: dict | None, cap: int = 84) -> str:
    """What the deal is, short enough to say: the tidied title when it fits, else without its brackets, else its
    leading clauses, else the top priced items. Whole words only."""
    t = d["title"].rstrip(". ")
    name = d["venue"]["name"]
    if name and t.lower().startswith(name.lower()):
        t = t[len(name):].lstrip(" :-–—,") or t      # "Bar X: $5 drafts" at Bar X -> "$5 drafts"
    if len(t) <= cap:
        return t
    t = re.sub(r"\s*\([^)]*\)", "", t).strip() or t
    if len(t) <= cap:
        return t
    clauses = re.split(r",\s+|;\s+", t)
    out = clauses[0]
    for c in clauses[1:3]:
        if len(out) + 2 + len(c) > cap:
            break
        out += ", " + c
    if len(out) <= cap:
        return _DANGLING.sub("", out)
    priced = [x for x in _items(raw or {}, 8) if x.get("price")][:2]
    if priced:
        sym = _currency(raw or {})
        def said(x):        # (2026-11-20) "$8 meal deal" priced $8 is said once, never "$8 $8 meal deal"
            name, p = _cut(re.split(r',|\s\+\s|\(', x['name'])[0].strip(), 30), _price_said(x, sym)
            return name if name.lower().startswith(p.lower()) else f"{p} {name}"
        return " and ".join(said(x) for x in priced)
    return _cut(t, cap)


def _one(d: dict, raw: dict | None, tz_name: str, first: bool, what: str = "", cap: int = 84) -> str:
    bits = [d["when"]["text"], (far_text if d.get("far_ring") else distance_text)(d["venue"]["distance_m"], tz_name)]
    cond = [GATE_WORDS[g] if g != "code" or not d.get("code") else f"code {d['code']}"
            for g in d.get("gates") or [] if g in _SAY_GATES]
    if d.get("note") == "venue match":
        bits.append(f"a {what} place; the deal does not name {what}" if what else "venue match")
    elif d.get("note"):
        bits.append(d["note"])
    if (raw or {}).get("dtype_note"):
        bits.append(raw["dtype_note"])           # "not 2-for-1": an offer on the asked thing of another kind
    if d.get("shown_before"):
        bits.append("shown before")
    if d.get("needs"):
        bits.append(f"needs {d['needs']}")       # (owner, 2026-11-19) every app / rewards answer says so, not only the first
        cond = [c for c in cond if c not in (GATE_WORDS["app"], GATE_WORDS["loyalty"])]
    elif raw and d.get("chain"):
        # (review of #40) a hand-read offer whose sources differ says so in the sentence too, as its label does:
        # McDonald's $8 Quarter Pounder meal "may need the app"
        e = _chain_offers.release_terms(raw.get("brand_key") or (raw.get("venue") or {}).get("brand_key"), raw.get("title"))
        if e and e.get("label"):
            bits.append(e["label"])
    who = _rank.profile(raw) if raw else {}
    if who.get("party"):
        # (review of #40) who it feeds, said in the sentence as in the label: Papa Pairings' "$6.99 medium pizza" was
        # said with no word that two must be bought. (2026-11-21) the ranker's one reading (rank.profile), every row
        bits.append("for a group")
    elif (who.get("min_qty") or 0) >= 2:
        bits.append(f"buy {int(who['min_qty'])} or more")
    need = _chain_offers.spend_note(raw["offer"]) if raw and d.get("chain") and isinstance(raw.get("offer"), dict) else None
    if need and not re.search(re.escape(need.split("needs a ")[-1].split()[0]), d.get("title") or ""):
        # (2026-11-23 panel baseline) a purchase minimum the chain's fine print sets is said with the offer: Dave &
        # Buster's "$4.99 entree with any Power Card" needs a $25+ Power Card purchase
        bits.append(need)
        cond = [c for c in cond if c != GATE_WORDS["min_spend"]]
    elif re.search(r"[$£€]\s?\d+(?:\.\d\d)?\s?\+|\bpurchase of [$£€]\s?\d", d.get("title") or "", re.I):
        cond = [c for c in cond if c != GATE_WORDS["min_spend"]]     # the title says the amount ("$25+ Power Card purchase")
    lim = _rank.order_limit(raw) if raw else None
    if lim and not _rank.order_limit({"title": d.get("title")}):
        # (panel 57) a per-order limit in the terms is said with the offer: Buffalo Wild Wings' Thursday BOGO, limit 1
        bits.append(lim)
    if first and cond:
        bits.append(", ".join(cond[:2]))
    if d.get("tier") == "confirmed" and raw:
        # (tiered serving) always attributed and dated: "per the bar's site, checked Nov 19"
        bits.append(f"per {_tiers.site_word(raw.get('venue'))}" + (f", checked {_md(d['page_checked'])}" if d.get("page_checked") else ""))
    if d.get("price_source") == "venue_name":
        bits.append("price from the shop's name")
    elif d.get("third_party") or d.get("trust") in ("reported", "corroborated"):
        m = re.match(r"(Reported by|The brand's press release, as carried by) (.+?)(?:,|;)", d.get("trust_label") or "")
        release = bool(m) and m.group(1).startswith("The")
        if m and first:
            lead = "the chain's press release, as carried by" if release else "reported by"
            bits.append(f"{lead} {m.group(2)}" + _plain.pick("", ", not confirmed on its own site"))
        elif release or not _plain.on():
            bits.append("its press release, carried by news sites" if release else "reported, not confirmed")
        elif d.get("other_site"):
            bits.append(_plain.ELSEWHERE)
    if _plain.on() and (raw or {}).get("past_dated"):
        bits.append(raw["past_dated"])           # "menu dated 2025"
    offer = _offer(d, raw, cap)
    mi = d.get("matched_item")
    if mi:                                   # say the thing that was asked for, then what else the deal is
        p = f"{_price_said(mi, _currency(raw or {}))} " if mi.get("price") is not None else ""
        if p.strip().lower() == "free" and str(mi["name"]).lower().startswith("free"):
            p = ""                           # "free free crispy taco"
        offer = f"{p}{_cut(mi['name'], max(24, cap - 30))} (part of: {_offer(d, raw, min(48, cap))})"
    if d.get("tier") == "stated" and raw and not _plain.on():        # a lead: "<venue>'s site mentions <offer> (times not confirmed; ...)"
        n = d["venue"]["name"]
        whose = n if re.search(r"['’]s$", n) else f"{n}'" if n.endswith("s") else f"{n}'s"
        # (review of #44: "site mentions sunday-Thursday bar menu"; a day, month or name keeps its capital)
        keep = re.match(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)|[A-Z]{2}", offer)
        return f"{whose} site mentions {offer if keep else offer[:1].lower() + offer[1:]} ({', '.join(bits)})"
    return f"{offer} at {d['venue']['name']} ({', '.join(bits)})"


def _ask_words(intent: dict) -> str:
    """"taco", "happy hour", "breakfast" ...: what the ask was about, for honest empty answers."""
    if intent.get("items") or intent.get("cuisines"):
        said = intent.get("item_words") or {}
        # (2026-12-04) a diet said with a dish is in the dish's said word ("vegan burger"), not a thing of its own
        cuis = [c for c in intent.get("cuisines") or [] if not (intent.get("items") and c in ontology.DIETS)]
        return " or ".join(list(dict.fromkeys([said.get(x, x) for x in intent.get("items") or []] + cuis))[:3])
    if intent.get("daypart_source") == "text" and intent.get("dayparts"):
        return intent["dayparts"][0].replace("_", " ")
    if intent.get("categories"):
        return intent["categories"][0]
    if intent.get("max_price") is not None:
        return f"under-${intent['max_price']:g}"
    return ""


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


NOT_PROOF = "Small places often post specials only in-store or on social media" + \
    _plain.pick(".", ", so this is not proof there are none.")
THIN_LOCAL = 5                          # fewer local deals than this known in the circle: an empty answer is not a firm "none"
THIN_NOTE = _plain.pick("Few local deals are known here.",
                        "Few local deals are known here, so this is not proof there are none.")
# (2026-11-24) an area whose venue websites nobody has read (`jobs onboard` reads a city); never "still searching".
# ("too few": none, or under READ_SHARE of them; coverage.sites gives the counts when some were read)
# (review of #64) said in a consumer's words, with no "yet" (nothing is searching and nothing is scheduled to): the
# local spots "have not been checked". UNREAD_MARK is the phrase every unread sentence carries (MCP instructions).
UNREAD_MARK = "not been checked"
UNREAD_NOTE = "Local spots here have not been checked for deals: too few of their websites were read."
PART_READ_NOTE = ("Most local spots here have not been checked for deals: {read} of the {sites} venue websites within {km} "
                  "could be read.")
# (2026-11-27) no venue in the circle and part of its map never loaded: the point is outside the local OSM extract (or
# the extract is missing or out of date) and Overpass is off, so the map itself is missing here, not just the reads
NO_MAP_NOTE = ("Local spots here have not been checked for deals: the map of venues is not loaded for this area "
               "(outside the local map file).")
UNREAD_LEAD = "Local spots here have not been checked; chain offers: "
FEW = 3                                 # fewer on-now deals than this at breakfast time or late at night: say so


# most telling first. (A venue with no website on file keeps "No deals known": there is no site we failed to read)
FOCUS_UNREAD = ("unreadable", "not_yet_checked")


def focus_site(focus: dict | None, vstate: dict | None) -> dict | None:
    """(2026-12-16) A named venue with no deal on the answer whose own website on file we have not read: its venue state
    (atlas/venue_state.py) when it is one of FOCUS_UNREAD, else None. A chain, a name several places carry, or a
    venue whose site WAS read (a served, held or watched offer, or a read that showed none) gives None."""
    if not focus or focus.get("brand") or focus.get("places") or not vstate:
        return None
    got = [vstate[v] for v in (focus.get("venues") or ()) if v in vstate]
    if not got or any(g.get("state") not in FOCUS_UNREAD for g in got):
        return None
    best = min(got, key=lambda g: FOCUS_UNREAD.index(g["state"]))
    return {k: best[k] for k in ("state", "why", "checked") if best.get(k)}


def focus_unread_say(say: str, name: str, site: dict) -> str:
    """The lead of a named venue's empty answer, honest about its site: "We couldn't read Crust & Brew's website (the
    site refused our reader on Dec 15), so we don't know its deals." in place of "No deals known for Crust & Brew"."""
    from . import venue_state as VS
    nm = _clean(name, 80)
    st = site.get("state")
    if st == "unreadable":
        why = VS.WHY_TEXT.get(site.get("why") or "", "it could not be read")
        day = ""
        try:
            t = datetime.strptime(str(site.get("checked") or ""), "%Y-%m-%d")
            day = (" on " if site.get("why") == "refused" else "; tried ") + f"{t.strftime('%b')} {t.day}"
        except ValueError:
            pass
        lead = f"We couldn't read {nm}'s website ({why}{day}), so we don't know its deals"
    else:
        lead = f"We haven't read {nm}'s website yet, so we don't know its deals"
    old = f"No deals known for {name}"
    if not say.startswith(old):
        return say                       # another lead (an area not read, paging): already says what is known
    rest = say[len(old):]
    if rest.startswith(", and no other deals found near"):
        rest = ". No other deals found near" + rest[len(", and no other deals found near"):]
    elif not rest.startswith("."):
        rest = "."
    out = lead + rest
    if len(out) > SAY_MAX:               # the nearby offers after it are dropped before the honest lead is cut
        out = lead + "."
    return out


def _plain_lead(deals: list[dict], what: str, then: str, shifted: bool, dp_word: str | None, daypart_only: bool,
                n_on: int, status: str, raws: dict | None = None) -> tuple[str, dict, list[dict]]:
    """(2026-12-21, owner; atlas/plain.py) (lead words, the deal said first, the deals said next) of an answer that holds a
    local deal: the best row that is on by its words, else what is nearby or next. "Nothing on" is said only when the words
    of every row shown say when it runs. A row further down leads only when it answers the ask's words at least as well as the
    first (`intent_fit`: "2 for 1 drinks" leads with the 2-for-1, not with a happy hour that is on). Pure."""
    T = _rank

    def fit(d: dict) -> tuple:
        x = (raws or {}).get(d.get("id")) or {}
        w = x.get("why") or {}
        return (0 if x.get("_for_group") else 1, w.get("intent_fit", 1.0), 0 if x.get("dtype_note") else 1,
                0 if x.get("venue_match") else 1)
    base = fit(deals[0])
    stands = [(_plain.stand(d["when"]), d) for d in deals]
    w = what + " " if what else ""

    def of(*kinds, chain=None):
        return [d for k, d in stands if k in kinds and (chain is None or bool(d.get("chain")) == chain)]
    ready = [d for d in of("on", "soon") if all(a >= b for a, b in zip(fit(d), base))]
    # a local deal the place itself states, then any local one, then a chain's; the ranked order inside each
    head = next((d for d in ready if not d.get("third_party") and not d.get("chain")),
                next((d for d in ready if not d.get("chain")), None))
    if deals[0].get("chain") and deals[0] in ready:
        head = deals[0]
    head = head or (ready[0] if ready else None)
    if head is None:
        head = next((d for k, d in stands if k != "other" and not d.get("third_party")
                     and all(a >= b for a, b in zip(fit(d), base))), deals[0])
    others = [d for d in deals if d is not head]
    kind = _plain.stand(head["when"])
    if kind in ("on", "soon"):
        lead = ""
        if dp_word and n_on < FEW and head.get("rank_tier") in (T.TIER_NOW_NEAR, T.TIER_NOW) and status in ("fresh", "stale"):
            lead = f"Few {dp_word} deals near here: "
        elif what and len(deals) < 3 and status in ("fresh", "stale"):
            lead = f"Only {len(deals)} {what} deal{'s' if len(deals) != 1 else ''} found nearby: "
        return lead, head, others[:2]
    if kind == "conditional":
        return "", head, others[:2]
    if head.get("chain"):
        local = [d for d in others if not d.get("chain")]
        return "A chain offer nearby: ", head, (local[:1] + [d for d in others if d not in local[:1]])[:2]
    open_q = bool(of("maybe", "conditional"))
    if kind == "maybe":
        return ("An everyday value menu nearby: " if head.get("rank_tier") == T.TIER_STANDING else "Nearby: "), head, others[:2]
    if kind == "later":
        if open_q:
            return ("Later that day: " if shifted else "Later today: "), head, others[:2]
        none = f"No {dp_word} deals on {then} near here." if dp_word else \
            "Nothing on at that time." if shifted else "Nothing on right now."
        return none + (" Later that day: " if shifted else " Later: "), head, others[:2]
    lead = "Coming up: " if open_q else f"Nothing more for {what} today. Coming up: " if daypart_only and not shifted else \
        f"No {w}deals {'then' if shifted else 'today'}. Coming up: "
    return lead, head, others[:2]


def _say(deals: list[dict], also: list[dict], raws: dict, cov: dict, area: str, intent: dict, radius_m: float,
         widened: bool, tz_name: str, shifted: bool = False, *, chains: list[dict] | None = None, focus: dict | None = None,
         exhausted: bool = False, farther: dict | None = None, hint: str | None = None, again: list[dict] | None = None,
         local_known: int | None = None, moved: str | None = None, unknown: str | None = None,
         on_total: int | None = None) -> str:
    """One to three whole sentences from the structured fields (offer, venue, window, walk), at most SAY_MAX
    characters. Rules that keep it honest:
      - an area not read says so ("Local spots here have not been checked ..."), never that a search is under way
        or coming;
      - a deal whose days are not listed is never the lead while a deal with a stated schedule exists for today;
      - when every deal is a national chain offer: "No local deals found here yet; chain offers: ..." only when
        no local deal is known here at all; when some are known but none answers the ask now: "None of the N local
        deals known here is on right now; chain offers: ...";
      - a deal only third parties report never leads while a deal confirmed on the owner's own site is on;
      - at breakfast time (and late at night) a thin answer says so: "Few breakfast deals near here: ...";
      - a venue name we do not know is said first ("No venue called 'Cafe Sevilla' is known near here.");
      - an empty answer in an area where few local deals are known keeps "not proof there are none";
      - an answer for a place named in the words says which place."""
    T = _rank
    st = cov["status"]
    chains = chains or []
    what = _ask_words(intent)
    item = (intent.get("items") or [""])[0]
    km = f"{round(radius_m / 1000, 1):g} km"          # (3219 m, FILL_M: "3.2 km")
    note = cov.get("note")
    where = f" This is for {moved}, the place named in your words." if moved else ""
    then = "then" if shifted else "right now"

    def one(d, first=False):
        return _one(d, raws.get(d["id"]), tz_name, first, item)

    def lead_one(lead: str, d) -> str:
        """The first deal of the answer after `lead`, inside the cap: its full form, else without the gates and the
        reporter's name, else with a shorter offer (round 5: one sign-up row made a 339-character `say`)."""
        for first, cap in ((True, 84), (False, 84), (False, 48), (False, 28)):
            piece = _one(d, raws.get(d["id"]), tz_name, first, item, cap)
            if len(lead) + len(piece) + 1 <= room:
                break
        return lead + (piece if lead.endswith(": ") else _cap(piece)) + "."

    def is_guess(d) -> bool:
        # "likely on" at an hour when that is a guess (rank: served in the LATER tier, after what starts next)
        return d.get("rank_tier") == T.TIER_LATER and d["when"]["status"] in ("on_now", "on_then", "starts_soon") \
            and bool(d["when"].get("hedged"))

    def finish(text: str) -> str:
        tail = where
        if len(text) + len(tail) > SAY_MAX:
            # over the cap: drop whole trailing sentences; only a single over-long sentence is cut (whole words,
            # its bracket closed)
            limit = SAY_MAX - len(tail)
            ends = [m.end() for m in re.finditer(r"\)\.(?= [A-Z]|$)", text) if m.end() <= limit]   # each deal ends ")."
            if ends:
                text = text[:ends[-1]]
            else:
                text = _cut(text, limit - 2).rstrip(" ,;:(")
                text += (")" if text.count("(") > text.count(")") else "") + "."
        return text + tail

    def fill(text: str, lead: str, pool: list[dict], room: int) -> str:
        """Append `lead` + as many of `pool` as fit in `room` characters; nothing when not even one fits."""
        got = []
        for d in pool:
            piece = one(d)
            used = len(text) + len(lead) + sum(len(x) + 2 for x in got) + 1
            if used + len(piece) > room:
                piece = _one(d, raws.get(d["id"]), tz_name, False, item, 40)     # a shorter offer before giving up
                if got or used + len(piece) > room:
                    break
            got.append(piece)
        return text + lead + "; ".join(got) + "." if got else text

    room = SAY_MAX - len(where)
    far = f" Farther away: {one(farther)}." if farther else ""
    if exhausted:
        return EXHAUSTED
    thin = (local_known or 0) < THIN_LOCAL
    known = int(local_known or 0)
    # no local deal answers the ask: say whether none is KNOWN here, or some are and none fits now
    no_local = (f"No local {what + ' ' if what else ''}deals found here yet" if not known else
                ("The one local deal known here is not " if known == 1 else f"None of the {known} local deals known here is ")
                + (f"a {what} deal on {then}" if what else f"on {then}"))
    fee = lambda d: d.get("note") == "delivery promo"  # noqa: E731
    say_chains = [c for c in chains if not fee(c)]      # a delivery-fee promo is never offered as the chain option
    if unknown:
        out = f"No venue called '{unknown}' is known near here."
        if deals:
            out = fill(out, " Nearby instead: ", deals[:2], room)
        elif chains:
            out = fill(out, " Chain offers nearby: ", chains[:2], room)
        return out
    if not deals and not also and not chains:
        if st == "no_venues":
            return f"There are no restaurants, cafes or bars on the map within {km} of this spot, so there is nothing to search."
        if focus and _town.ASKED.get():          # (only the place was searched here; what else is near follows: public._then_words)
            return f"No deals known for {focus['name']}."
        if focus and focus.get("name"):
            return _cut(f"No deals known for {focus['name']}, and no other deals found near {area}." +
                        (f" {note or UNREAD_NOTE}" if st == "partial" else ""), SAY_MAX)
        if st == "partial":
            # (2026-11-26) partial is always an area not (or under half) read: coverage.note is UNREAD_NOTE or PART_READ_NOTE
            lead = "" if UNREAD_MARK in (note or "") else f"Local spots in {area} have not been checked. "
            return _cut(lead + (note or UNREAD_NOTE) + _plain.pick("", " This is not a 'no deals' answer."), SAY_MAX)
        rd = cov.get("reads") or {}          # fresh / stale: always searched site by site since 2026-11-26
        if rd.get("sites"):
            # (2026-11-23) searched site by site: say what was read, and when, so "none" is a dated fact
            # (review of the panel diff: "No taco deal is on then" read as a fact about the world, with a Taco Bell
            # value-menu taco 1 km away that the store does not hold; what we found is what we can say)
            out = (f"Found no {what + ' ' if what else ''}deal on {then} within {km}; {rd['read']} of {rd['sites']} venue "
                   f"websites here were read (latest {_day(rd['last_read'], cov.get('tz'))}).")
            if thin:
                out += " " + THIN_NOTE
        else:
            out = f"No {what + ' ' if what else ''}deals are known within {km}. {cov.get('note') or ''}".rstrip()
        return (out + far if len(out + far) <= SAY_MAX else out) + (where if len(out + far + where) <= SAY_MAX else "")

    also_lead = " Also nearby: " if shifted or _plain.on() else " Also nearby now: "
    if focus and focus.get("name"):
        mine = [d for d in deals if d.get("rank_tier") == T.TIER_FOCUS]
        if not mine:
            out = f"No deals known for {focus['name']}."
            out = fill(out, " Nearby instead: ", deals[:2], room)
            return out
        out = _cap(one(mine[0], True)) + "."
        out = fill(out, " Also there: ", mine[1:3], room)
        return out
    local_pending = st == "partial"
    unread = UNREAD_LEAD
    dp0 = (intent.get("dayparts") or [None])[0]
    dp_word0 = {"breakfast": "breakfast", "late_night": "late-night"}.get(dp0) if not (
        intent.get("items") or intent.get("cuisines") or intent.get("categories")) else None
    if not deals and chains:
        lead = unread if local_pending else "Chain offers nearby: " if intent.get("chain") == "chain" else f"{no_local}; chain offers: "
        if dp_word0 and not local_pending and known:
            lead = f"Few {dp_word0} deals near here {then}; a chain option: "
        out = fill("", lead, say_chains[:3], room)
        if not out:
            out = lead.split(";")[0].rstrip(": ") + "."
            out = fill(out, " Delivery promo only: ", [c for c in chains if fee(c)][:1], room)
        return finish(out)
    if not deals:
        out = f"No {what} deals found near {area}." if what else f"No matching deals found near {area}."
        if thin and len(out) + len(THIN_NOTE) + 1 <= room - 120:
            out += " " + THIN_NOTE
        out = fill(out, also_lead, also[:ALSO_MAX], room)
        if far and len(out) + len(far) <= room:
            out += far
        return out + where
    only_chains = all(d.get("chain") for d in deals)
    lead = ""
    head, rest = deals[0], deals[1:3]
    on_words = ("on_now", "on_then", "starts_soon")
    if head.get("third_party") and head["when"]["status"] in on_words:
        # only third parties report the first row: a deal confirmed on the owner's own site that is on leads instead
        sure = next((d for d in deals if not d.get("third_party") and not d.get("chain") and d.get("trust") == "confirmed"
                     and d["when"]["status"] in on_words and not d["when"].get("hedged")), None)
        if sure is not None:
            head, rest = sure, [d for d in deals if d is not sure][:2]
    dp = (intent.get("dayparts") or [None])[0]
    dp_word = {"breakfast": "breakfast", "late_night": "late-night"}.get(dp) if not (
        intent.get("items") or intent.get("cuisines") or intent.get("categories")) else None
    # deals that are on in the WHOLE answer, not only on this page (limit=1 must not read "Few ... deals")
    n_on = on_total if on_total is not None else sum(1 for d in deals if d.get("rank_tier") in (T.TIER_NOW_NEAR, T.TIER_NOW))
    tier = head.get("rank_tier")
    status = head["when"]["status"]
    daypart_only = intent.get("daypart_source") == "text" and bool(intent.get("dayparts")) and \
        not (intent.get("items") or intent.get("cuisines") or intent.get("categories"))
    out = None
    tail_done = False
    if only_chains:
        lead = unread if local_pending else "Chain offers nearby: " if intent.get("chain") == "chain" else f"{no_local}; chain offers: "
        if _plain.on() and not local_pending and known and any(_plain.stand(d["when"]) == "maybe" for d in deals):
            lead = "Chain offers nearby: "
    elif _plain.on():
        lead, head, rest = _plain_lead(deals, what, then, shifted, dp_word, daypart_only, n_on, st, raws)
        if not lead and widened:
            lead = f"{'Few ' + what + ' deals' if what else 'Not much'} close by, so this looks out to {km}. "
    elif head.get("tier") == "stated" and tier != T.TIER_FOCUS:
        # (2026-11-20, tiered serving) nothing confirmed fits: said plainly, then at most two leads, each labelled
        # (tier_lead has already put a confirmed local row or a chain offer first wherever the answer has one)
        leads = [head] + [d for d in deals[1:] if d.get("tier") == "stated"][:1]
        # (2026-12-14) a confirmed row on then lower on the page (tier_lead keeps a walkable lead above one past a
        # ten-minute walk) is said, never denied: "No deal is confirmed on then" stood above Lola's confirmed social
        # hour 1.7 km away (Nashville, Tuesday 5pm)
        sure = next((d for d in deals[1:] if d.get("tier") == "confirmed" and not d.get("chain")
                     and (d.get("when") or {}).get("status") in on_words and not (d.get("when") or {}).get("hedged")), None)
        # (2026-12-15, random-city eval, Baltimore evening) a lead on now by the days and hours its own page lists
        # (listed_when: `listed_status`) is never denied: "No happy hour deal is confirmed on right now" stood above
        # 7 rows that were on by their pages' stated hours
        listed_on = [d for d in leads if listed_on_now(d)]
        if sure is not None:
            out = fill("", "Leads to check nearby: ", leads[:1], room)
            out = fill(out, f"{' ' if out else ''}Confirmed on {then}: ", [sure], room) or out
        elif listed_on:
            their = "its own site lists" if len(listed_on) == 1 else "their own sites list"
            out = fill("", f"On {then} by the hours {their} (not yet confirmed): ", listed_on, room)
            out = fill(out, " Also to check: ", [d for d in leads if d not in listed_on][:1], room) if out else \
                fill("", f"No {what + ' ' if what else ''}deal is confirmed on {then} near here. Leads to check: ",
                     leads, room)
        else:
            out = fill("", f"No {what + ' ' if what else ''}deal is confirmed on {then} near here. Leads to check: ",
                       leads, room) or f"No {what + ' ' if what else ''}deal is confirmed on {then} near here."
        rest = []
    elif dp_word and not n_on and tier not in (T.TIER_FOCUS, T.TIER_SHOWN) and \
            (status in ("unconfirmed", "later_today") or is_guess(head)):
        # breakfast time or late at night and nothing is certainly on: say that first, then what MAY be on, a chain
        # option, and what starts next (round 5: a "reported" chain breakfast, or a guess at a shut venue, led)
        out = f"No {dp_word} deals confirmed on {then} near here."
        n0 = len(out)
        poss = [d for d in deals if is_guess(d) or (d["when"]["status"] == "unconfirmed" and d.get("rank_tier") in (T.TIER_UNCONFIRMED, T.TIER_NOW))]
        out = fill(out, " Possibly on: ", poss[:1], room)
        out = fill(out, " A chain option: ", [c for c in say_chains if c["when"]["status"] in on_words][:1], room)
        later = [d for d in deals if d["when"]["status"] == "later_today"]
        out = fill(out, " Later that day: " if shifted else " Later: ", later[:1], room)
        if len(out) == n0:
            out = fill(out, " Coming up: ", deals[:1], room)
        rest, tail_done = [], True
    elif status == "unconfirmed" and tier in (T.TIER_UNCONFIRMED, T.TIER_NOW):
        # (2026-12-14: a days-not-listed row within a 20-minute walk is in the NOW tier, worded the same)
        # days not listed: never the lead while something with a stated schedule exists for today
        sure = next((d for d in deals if d["when"]["status"] in ("later_today", "starts_soon", "on_now", "on_then")
                     and not is_guess(d)), None)
        if sure is not None:
            head, rest = sure, [d for d in deals if d is not sure][:2]
            lead = f"Nothing confirmed on {then}. Later: " if sure["when"]["status"] == "later_today" else ""
            out = lead + (one(head, True) if lead else _cap(one(head, True))) + "."
            out = fill(out, " Possibly on (days not listed): ", rest[:1], room)
            rest = rest[1:]
        else:
            lead = f"Nothing confirmed on {then}. Possibly: "
    elif status == "other_day" or tier == T.TIER_OTHER_DAY:   # nothing that day: what is shown is the next time it runs
        lead = (f"Nothing more for {what} today. Coming up: " if daypart_only and not shifted else
                f"No {what + ' ' if what else ''}deals {'then' if shifted else 'today'}. Coming up: ")
    elif status == "conditional":
        lead = f"Nothing certain to be on {then}. Depends: "
    elif status == "later_today":
        # rows that MAY be on follow (a guess at this hour): then "nothing on" would be too firm
        maybe = any(is_guess(d) or d["when"]["status"] in on_words for d in deals[1:])
        sure_word = "confirmed on" if maybe else "on"
        lead = f"Nothing {sure_word} at that time. Later that day: " if shifted else f"Nothing {sure_word} right now. Later: "
        if dp_word:
            lead = f"No {dp_word} deals {sure_word} {'then' if shifted else 'right now'} near here. " + \
                ("Later that day: " if shifted else "Later: ")
    elif is_guess(head):
        lead = f"Nothing is confirmed on {then}. Possibly on: "
    elif tier == T.TIER_STANDING:
        lead = f"No deals on {then}; an everyday value menu: "
    elif head.get("chain") and tier != T.TIER_FOCUS and not any(
            not d.get("chain") and d["when"]["status"] in on_words and not d["when"].get("hedged") for d in deals):
        # a chain offer leads only because no local deal is on for certain: say so, and name the first local row next
        lead = f"No local {what + ' ' if what else ''}deal is confirmed on {then}; a chain offer: "
        if dp_word and n_on < FEW:
            lead = f"Few {dp_word} deals near here {then}; a chain offer: "
        local = [d for d in deals[1:] if not d.get("chain")]
        rest = (local[:1] + [d for d in deals[1:] if d is not (local[0] if local else None)])[:2]
    elif dp_word and n_on < FEW and tier in (T.TIER_NOW_NEAR, T.TIER_NOW) and st in ("fresh", "stale"):
        lead = f"Few {dp_word} deals near here: "       # said plainly, rather than padding the list
        rest = [d for d in rest if d.get("rank_tier") in (T.TIER_NOW_NEAR, T.TIER_NOW)]
    elif what and len(deals) < 3 and (also or st in ("fresh", "stale")):
        n = len(deals)
        lead = f"Only {n} {what} deal{'s' if n != 1 else ''} found nearby: "
    elif widened:
        lead = f"{'Few ' + what + ' deals' if what else 'Not much'} close by, so this looks out to {km}. "
    if out is None and intent.get("deal_types") and (raws.get(head["id"]) or {}).get("dtype_note"):
        # (review of #26) "half price wine" with no half-price wine on: said first, then the other wine offers
        # (a lead already set says what kind of answer it is: "No local drinks deals found here yet; chain offers:")
        if not lead:
            lead = f"No {_find_what(intent)} deal on {then}; other {_rank.ask_what(intent).replace('_', ' ')} offers: "
    if out is None:
        out = lead_one(lead, head)
    extra = 0
    guesses = [d for d in deals if d is not head and is_guess(d)]
    if guesses and head["when"]["status"] == "later_today" and not tail_done and not _plain.on():
        n0 = len(out)
        out = fill(out, " Might be on: ", guesses[:1], room)
        rest = [d for d in rest if d is not guesses[0]]
        extra += len(out) > n0
    # a national offer kept out of `deals` (only a third party reports it, or the cap held it back) that is on:
    # offered as an option when little else is on, never as the lead
    on_chains = [c for c in say_chains if c["when"]["status"] in on_words and c.get("rank_tier") in (T.TIER_NOW_NEAR, T.TIER_NOW)]
    if on_chains and not only_chains and not tail_done and (head["when"]["status"] not in on_words or n_on < FEW):
        n0 = len(out)
        out = fill(out, " A chain option: ", on_chains[:1], room)
        extra += len(out) > n0
    out = fill(out, " Next: ", rest[:1] if again or extra else rest, room)
    if again:
        out = fill(out, " Still on from before: ", again[:1], room)
    if also:
        out = fill(out, also_lead, also[:2], room)
    if far and len(out) + len(far) <= room:
        out += far
    if hint and not moved and len(out) + len(hint) + 1 <= room:
        out += " " + hint
    return finish(out)


# ---------------------------------------------------------------- say, find mode

def _find_what(intent: dict) -> str:
    """"burrito", "lunch", "dessert", "delivery" ...: the asked thing, for find-mode wording."""
    i = intent or {}
    plain = not (i.get("items") or i.get("cuisines") or i.get("meal") or set(i.get("categories") or []) - {"food"})
    if i.get("deal_types"):
        dt = {"bogo": "BOGO", "percent_off": "percent-off", "combo": "combo", "everyday": "value-menu"}.get(i["deal_types"][0], "free")
        return f"{dt} {_rank.ask_what(i)}" if not plain else ("free-item" if dt == "free" else dt)
    if plain and i.get("channels"):
        return {"online": "order-online", "delivery": "delivery", "pickup": "pickup"}.get(i["channels"][0], "food")
    return _rank.ask_what(i).replace("_", " ")


def find_group_label(group: str, intent: dict, near_m: float | None = None) -> str:
    """A section heading for a find-mode group ("Burrito deals on now", "Everyday prices", "Farther than 1.2 km")."""
    w = _find_what(intent)
    if _rank.dtype_soft(intent):
        w = _rank.ask_what(intent).replace("_", " ")     # the group holds every offer on it, the asked kind first
    return {"match_now": f"{_cap(w)} deals" + _plain.pick("", " on now"), "match_later": "Later today", "everyday": "Everyday prices",
            "menu_price": "Menu prices (what it costs, not deals)", "whole_pie": "Whole pies",
            "venue_match": f"Other deals at {w} places", "another_day": "Another day",
            "walk_in": "Walk-in deals (no " + "/".join((intent or {}).get("channels") or ["such"]) + " terms known)",
            "gated": "Offers with a condition (app, rewards, delivery, a group)",
            "farther": f"Farther than {(near_m or 1200) / 1000:g} km"}.get(group, group)


_FIND_COUNT_WORDS = {"match_now": ("more on now", "more on then"), "match_later": ("later today", "later that day"),
                     "everyday": ("everyday price", "everyday price"), "whole_pie": ("whole-pie deals", "whole-pie deals"),
                     "venue_match": ("at {w} places", "at {w} places"),
                     "another_day": ("on other days", "on other days"), "walk_in": ("walk-in", "walk-in"),
                     "gated": ("with a condition", "with a condition"),
                     "farther": ("farther away", "farther away")}


def _usable_near(rows: list[dict], near_m: float | None) -> int:
    """Rows a person can use now within the near circle: the asked thing on now or starting soon, or an everyday or
    menu price (round 9), with its days stated (find mode's own count; the `places` trigger uses it)."""
    return sum(1 for d in rows if d.get("group") in ("match_now", "everyday", "match_later", "menu_price")
               and (d.get("at_status") or (d.get("when") or {}).get("status")) in ("on_now", "on_then", "starts_soon")
               and not (near_m and ((d.get("venue") or {}).get("distance_m") or 0) > near_m))


_SERVES: dict = {}                      # (venue id, name, cuisine, brand, the ask's items/cuisines/categories) -> bool


def _serves_cached(v: dict, intent: dict, ask_key: tuple) -> bool:
    key = (v.get("venue_id"), v.get("name"), v.get("cuisine"), v.get("brand_key"), v.get("amenity"), ask_key)
    hit = _SERVES.get(key)
    if hit is None:
        if len(_SERVES) >= 200_000:
            _SERVES.clear()
        hit = _SERVES[key] = bool(_rank.serves(v, intent))
    return hit


def find_places(venues: list[dict], rows: list[dict], intent: dict, at: datetime, near_m: float,
                with_deals=()) -> list[dict]:
    """Find mode, an item or cuisine ask with fewer than FIND_PLACES_BELOW usable rows within near_m: the nearest
    places of that kind (rank.serves: its name, map cuisine or brand) that are open at `at` (stored hours; else the
    prior for its type, "likely open") and hold no known deal at all (`with_deals`: venue ids with any deal in the
    graph, whatever it is for, so "no deal known" is literally true). Not deals: each says "no deal known"."""
    if _usable_near(rows, near_m) >= FIND_PLACES_BELOW:
        return []
    have = {(d.get("venue") or {}).get("venue_id") for d in rows} | set(with_deals or ())
    out = []
    m = at.hour * 60 + at.minute
    ask_key = (tuple(intent.get("items") or ()), tuple(intent.get("cuisines") or ()), tuple(intent.get("categories") or ()))
    for v in sorted((v for v in venues if (v.get("distance_m") or 0) <= near_m), key=lambda v: v.get("distance_m") or 0):
        if v.get("venue_id") in have or not v.get("name") or chain_name_key(v["name"]) in have \
                or not _serves_cached(v, intent, ask_key) or _name_says_other_kind(v, intent):
            continue                                       # (a second map entry of a place with a deal)
        op = _rank.is_open(v, at)
        if op is None:
            o, c = _rank.prior_hours(v, at.weekday())
            if not (o <= m < c or o <= m + 1440 < c):
                continue
            state = "likely open"
        elif not op:
            continue
        else:
            state = "open"
        d = int(round(v.get("distance_m") or 0))
        p = {"name": _clean(v["name"], 80), "ref": {"type": "Venue", "id": v["venue_id"]}, "distance_m": d,
             "walk_min": _rank.walk_min(d), "open": state, "note": "no deal known"}
        np = _NAME_PRICE.search(str(v["name"]))
        if np:
            p["name_price"] = "$" + np.group(1)              # "$1.50 Fresh Pizza": the name states the price
        out.append(p)
    # round 9: places whose name states a price first (with that price), then the nearest; at most FIND_PLACES_MAX
    out.sort(key=lambda p: 0 if p.get("name_price") else 1)  # (stable: nearest first inside each)
    return out[:FIND_PLACES_MAX]


_NAME_PRICE = re.compile(r"\$\s?(\d{1,2}(?:\.\d\d)?)(?!\d)")
_NAME_CENTS = re.compile(r"(?<![\d.$])(\d{2})\s?(?:¢|c\b|cents?\b)", re.I)
NAME_ROW_PREFIX = "nm"                  # round 10: ids of slice rows read off a shop's name (served, never stored)


def name_price(name: str | None) -> float | None:
    """(round 10) The price a shop's name states ("$1.50 Fresh Pizza" 1.5, "99¢ Fresh Pizza" 0.99), or None."""
    m = _NAME_PRICE.search(str(name or ""))
    if m:
        return float(m.group(1))
    m = _NAME_CENTS.search(str(name or ""))
    return float(m.group(1)) / 100 if m else None


def name_price_rows(venues: list[dict], deals: list[dict], intent: dict) -> list[dict]:
    """(round 10) "slice" asks: a pizza place whose name states a slice price ("$1.50 Fresh Pizza", "99¢ Fresh
    Pizza") is served as an everyday slice price, sourced to the name on the map (trust `reported`: not confirmed on
    a menu; the label and trust_label say where the price comes from). Not for a venue that already has a slice row,
    a price above the slice ceiling, or a place whose name is not a pizza place's. Built per request, never stored."""
    if not (intent.get("by_slice") and "pizza" in (intent.get("items") or [])):
        return []
    try:
        from . import discover as _d
        cap = _d.menu_ceiling("slice") or 3.5
    except Exception:  # noqa: BLE001
        cap = 3.5
    have = {(d.get("venue") or {}).get("venue_id") for d in deals
            if "pizza" in _rank.facets(d)["item"] or re.search(r"\bslices?\b", str(d.get("title") or ""), re.I)}
    # a second map entry of a shop that already has a slice row (same name within 600 m) gets no name row either
    have_at = [(chain_name_key(d["venue"].get("name")), d["venue"].get("lat"), d["venue"].get("lon")) for d in deals
               if (d.get("venue") or {}).get("venue_id") in have and d["venue"].get("lat") is not None]
    out = []
    for v in venues:
        p = name_price(v.get("name"))
        if p is not None and v.get("lat") is not None and any(
                k == chain_name_key(v.get("name")) and store.haversine_m(v["lat"], v["lon"], la, lo) <= 600
                for k, la, lo in have_at):   # (600 m: rank folds the same offer at shops of one name)
            continue
        if p is None or p <= 0 or p > cap or v.get("venue_id") in have or \
                not re.search(r"\bpizz", str(v.get("name") or "") + " " + str(v.get("cuisine") or ""), re.I):
            continue
        ps = _rank._money(p)
        osm = f"https://www.openstreetmap.org/{v['venue_id']}" if re.match(r"^(?:node|way|relation)/\d+$", str(v.get("venue_id"))) else None
        did = NAME_ROW_PREFIX + hashlib.sha1(str(v.get("venue_id")).encode()).hexdigest()[:14]
        tags = {"basis": ["everyday_value"], "family": ["slice"], "item": ["pizza", "slice"], "category": ["food"],
                "daypart": ["lunch", "dinner", "late_night"], "origin": ["venue_name"]}
        d = {"deal_id": did, "scope": "venue", "venue_id": v.get("venue_id"), "title": f"{ps} slice",
             "summary": f"The shop's name states {ps}" + _plain.pick(".", "; the price is not confirmed on a menu."),
             "items": json.dumps([{"name": "slice", "price": p, "regular_price": None}]), "deal_type": "price_point",
             "price": p, "trust": "reported", "status": "active", "channel": "in_store", "venue": v, "tags": tags,
             "evidence": [{"deal_id": did, "url": osm, "host": "openstreetmap.org", "kind": "map_name",
                           "quote": str(v.get("name") or "")[:160]}] if osm else [], "name_row": True}
        out.append(d)
    return out
# a kind of place a name states ("International Burgers", "Juice Bar"): when it is another kind than the ask, the map
# cuisine's second value ("burger;mexican") does not make it a taco place; only its first value, or the name, does
_NAME_KIND = re.compile(r"\b(?:burgers?|pizz\w*|tacos?|taqueria|sushi|ramen|juice|smoothies?|coffee|espresso|bagels?|"
                        r"donuts?|doughnuts?|bakery|deli|wings?|chicken|falafel|halal|gyros?|kebabs?|bbq|steak\w*|"
                        r"seafood|oysters?|noodles?|pho|dumplings?|dim sum|ice cream|gelato|creperie|crepes?|"
                        r"salads?|poke|bar|pub|tavern|wine|beer)\b", re.I)


def _name_says_other_kind(v: dict, intent: dict) -> bool:
    """`places` only (round 9): the venue's name states a kind of place and it is not the asked one, and its map
    cuisine's FIRST value is not the asked one either (rank.serves also reads the second value)."""
    name = str(v.get("name") or "")
    words = [m.group(0) for m in _NAME_KIND.finditer(name)]
    if not words:
        return False
    asks = [str(a) for a in (intent.get("items") or []) + (intent.get("cuisines") or [])]
    for a in asks:
        rx = _intent.pattern_for(a) or re.compile(rf"\b{re.escape(a)}s?\b", re.I)
        if rx.search(name):
            return False
        first = next((x.strip().lower().replace("_", " ") for x in re.split(r"[;,]", str(v.get("cuisine") or "")) if x.strip()), "")
        if first and (first in (ontology.entry("item", a.lower()).get("venue") or ()) or rx.fullmatch(first)):
            return False
    return bool(asks)


GROUP_NOTE = "No {} deal is known nearby; these are one-person offers. "


def group_note(say: str, shaped: list[dict], raws: dict, intent: dict, also: list[dict] | None = None,
               tz_name: str = "") -> str:
    """(2026-11-23 panel baseline: group asks 17% correct) A group ask ("dinner deals for a family of 4") whose first
    row is one person's format (rank.GROUP_SINGLE: a personal pizza, a meal deal, a value menu) says so plainly
    first. When the answer holds an offer made for a group (a family meal, a bundle, food for several, a "2 or more"
    order) in a later group (an everyday price, later that day, a third party's report), that one is named first ("For
    a group: ..."); else "No group deal is known nearby" (or family: who.py). The "Also: ..." tail gives way when the sentence
    is full."""
    if not intent.get("group") or intent.get("couple") or not shaped or not say:
        return say                      # (review of #56: a couple's ask is not told "these are one-person offers")
    raw = raws.get(shaped[0].get("id")) or {}
    if not raw or _rank.group_fit(_rank.profile(raw), raw, intent) != _rank.GROUP_SINGLE:
        return say
    grp, family = None, intent.get("family")
    for d in shaped[1:] + list(also or []):
        r = raws.get(d.get("id")) or {}
        p = _rank.profile(r) if r else {}
        if r and (_rank.group_fit(p, r, intent) < 1 or (p["min_qty"] or 0) >= 2 or not family and p["party"]):
            grp = d
            break
    if grp is None:
        head = GROUP_NOTE.format("family" if family else "group")
    else:
        how = "; ".join(x for x in (grp.get("label") or (grp.get("when") or {}).get("text"),
                                     distance_text(grp["venue"]["distance_m"], tz_name)) if x)
        head = f"For a {'family' if family else 'group'}: {_offer(grp, raws.get(grp.get('id')), 60)} at {grp['venue']['name']} ({_cut(how, 90)}). " \
               f"One-person offers: "
        say = say[:1].lower() + say[1:]
    if len(head) + len(say) > SAY_MAX:
        say = re.sub(r"\s+Also: [^.]*\.", "", say)
    if len(head) + len(say) > SAY_MAX:
        say = _cut(say, SAY_MAX - len(head) - 2).rstrip(" ,;:(.")
        say += (")" if say.count("(") > say.count(")") else "") + "."
    return head + say


def _say_find(deals: list[dict], also: list[dict], raws: dict, cov: dict, area: str, intent: dict, radius_m: float,
              widened: bool, tz_name: str, shifted: bool = False, *, farther: dict | None = None, hint: str | None = None,
              moved: str | None = None, near_m: float | None = None, places: int = 0, at: datetime | None = None,
              chains_only: bool = False, chains_held: int = 0) -> str:
    """Find mode: lead with the best two (three when short), say what kind of answer it is when the first row is
    not the asked thing on now ("No burrito deal is on right now; later today: ..."), then how many more by group.
    Honest when thin: "Only 2 burrito deals known near here", never "found N deals" counting unrelated rows."""
    w = _find_what(intent)
    item = (intent.get("items") or [""])[0]
    where = f" This is for {moved}, the place named in your words." if moved else ""
    room = SAY_MAX - len(where)
    then = "then" if shifted else "right now"
    g0 = deals[0].get("group")
    km = f"{round((near_m or radius_m) / 1000, 1):g} km"
    # round 8: the count that matters is what is usable within the near circle (on now / soon, or an everyday price)
    # (review of #26) "bogo burgers": other burger offers are served labelled "not 2-for-1", never counted as BOGOs
    miss = lambda d: bool((raws.get(d["id"]) or {}).get("dtype_note"))  # noqa: E731
    n_true = sum(1 for d in deals if d.get("group") in ("match_now", "everyday", "match_later") and not miss(d)) \
        + chains_held        # (review of #33) chain rows THE chain rule left for `next` are still known: never "Only 2"
    on_word = f"on {'then' if shifted else 'now'}"
    lead = {"match_now": f"{_cap(w)} deals {on_word}: ",
            "match_later": f"No {w} deal is on {then}; later {'that day' if shifted else 'today'}: ",
            "everyday": f"No {w} deals on {then}; everyday prices: ",
            # round 9: a menu price is what the thing costs there, never called a deal
            "menu_price": f"No {w} deals known within {km}; menu prices nearby: ",
            "whole_pie": f"No slice deals {'then' if shifted else 'right now'}; whole pies: ",
            "venue_match": f"No {w} deals known near here; at {w} places: ",
            "another_day": f"No {w} deals {'then' if shifted else 'today'}; coming up: ",
            "walk_in": f"No {w} deals known near here; walk-in instead: ",
            "gated": f"Only {'app or rewards offers' if deals[0].get('needs') else 'offers with a condition'} for {w} near here: ",
            "farther": f"No {w} deals known within {km}; farther: "}.get(g0, "")
    plain = _plain.on()
    where_now = _plain.stand(deals[0]["when"])
    if plain and g0 == "match_now" and where_now not in ("on", "soon"):
        lead = f"{_cap(w)} deals nearby: "           # (hours not listed: never "on now")
    if g0 in ("match_now", "match_later", "everyday") and n_true < FIND_PLACES_BELOW:
        lead = (f"Only {n_true} {w} deal{'s' if n_true != 1 else ''} known within {km}"
                + {"match_now": f"; {on_word}: " if not plain or where_now in ("on", "soon") else ": ", "everyday": ", an everyday price: " if n_true == 1 else "; everyday prices: ",
                   "match_later": f"; later {'that day' if shifted else 'today'}: "}[g0])
    if g0 == "everyday" and not any(d.get("group") in ("match_now", "match_later") for d in deals):
        lead = f"No {w} deals known within {km}; everyday prices (not deals): "   # (round 10) prices are not deals
    meal = intent.get("meal")
    if g0 == "match_now" and at is not None and meal in _intent.PASSABLE_MEALS and \
            at.hour * 60 + at.minute >= _intent.WINDOW[meal][1]:
        # "lunch special" at 6pm: what is on then is not lunch; the meal's own deals carry when they run next
        lead = (f"{_cap(meal)} hours ({_rank.span_text(*_intent.WINDOW[meal])}) are over "
                f"{'by then' if shifted else 'for today'}; " +
                ("nearby: " if plain and where_now not in ("on", "soon") else f"on {'then' if shifted else 'now'} anyway: "))
    others = [d for d in deals if d.get("group") == "another_day"]
    if others and f"No {w} deals known" in lead:
        # deals of the asked kind exist on other days: never "none known" (round 12: "bottomless brunch" on a Tuesday)
        lead = lead.replace(f"No {w} deals known", f"No {w} deals {'then' if shifted else 'today'}")
    else:
        others = []
    if miss(deals[0]) and g0 in ("match_now", "match_later", "everyday"):
        kind_said = _rank.ask_what(intent).replace("_", " ")
        nope = f"No {w} deals known within {km}" if not n_true else f"No {w} deal {on_word}"
        lead = nope + {"match_now": f"; other {kind_said} offers {on_word}: " if not plain or where_now in ("on", "soon") else
                       f"; other {kind_said} offers nearby: ",
                       "match_later": f"; other {kind_said} offers later {'that day' if shifted else 'today'}: ",
                       "everyday": "; everyday prices (not deals): "}[g0]
    if widened and g0 in ("match_now", "match_later", "everyday"):
        lead = f"Few {w} deals close by, so this looks out to {round(radius_m / 1000, 1):g} km. " + _cap(lead)
    if deals[0].get("third_party") and deals[0].get("chain"):
        # (2026-11-18, chain precision) only news reports of chain promos on this page (rank_find puts them last):
        # never the lead of the sentence
        lead = f"A {w} chain offer nearby: " if plain else \
            f"No confirmed {w} deals known within {km}; an unconfirmed chain offer: "
    elif lead.startswith(f"No {w} deal") and any(d.get("third_party") and d.get("chain") and d.get("group") in
                                                 ("match_now", "match_later", "everyday") for d in deals):
        # (review of #27) a reported chain promo on then sits last on the page: "No burger deals known within 1.6 km;
        # farther: ..." above McDonald's reported $8 Quarter Pounder meal 900 m away said something false
        lead = f"No {'local' if plain else 'confirmed'} {w} deal" + lead[len(f"No {w} deal"):]
    if intent.get("for_two") and "; " in lead and any(_rank.FIND_GROUPS.index(d["group"]) < _rank.FIND_GROUPS.index(g0) for d in deals):
        lead = _cap(lead.rsplit("; ", 1)[1])         # (a row moved down may be on now: never "no dinner deal is on")
    first_group = [d for d in deals if d.get("group") == g0]
    if deals[0].get("tier") == "stated" and not plain:
        # (2026-11-20, tiered serving) nothing confirmed fits: said plainly, then at most two leads, each labelled
        lead = f"No confirmed {w} deal {on_word}; leads to check: "
        if listed_on_now(deals[0]):
            # (2026-12-15) the first lead is on by the hours its own page lists: never denied (listed_on_now)
            lead = f"{_cap(w) + ' deals ' if w else ''}{on_word} by the hours their own sites list (not yet confirmed): "
            lead = _cap(lead)
        first_group = [deals[0]] + [d for d in deals[1:] if d.get("tier") == "stated"][:1]
    named: list[dict] = []
    out = ""
    for cap in (84, 60, 40, 28):
        piece = _one(deals[0], raws.get(deals[0]["id"]), tz_name, True, item, cap)
        if len(lead) + len(piece) + 1 <= room - 40 or cap == 28:
            out = lead + (piece if lead.endswith(": ") else _cap(piece))
            break
    named.append(deals[0])
    for d in first_group[1:3] if not others else []:     # (when deals run on other days, that is said instead)
        piece = _one(d, raws.get(d["id"]), tz_name, False, item, 60)
        if len(out) + len(piece) + 3 > room - 40:
            break
        out += "; " + piece
        named.append(d)
    out += "."
    if chains_only:
        # THE chain rule was lifted because no local deal is known here at all (rank.chain_gate): said, not implied
        bit = " No local deals are known here yet, so these are all chain offers."
        if len(out) + len(bit) <= room - 30:
            out += bit
    if others and others[0] not in named:
        piece = f" On other days: {_one(others[0], raws.get(others[0]['id']), tz_name, False, item, 60)}."
        if len(out) + len(piece) <= room - 30:
            out += piece
            named.append(others[0])
    # how many more, by group, on this page
    counts: dict = {}
    n_open = 0                       # (plain wording) rows of the "on now" group whose hours are not all listed
    for d in deals:
        if d not in named:
            if plain and d.get("group") == "match_now" and _plain.stand(d["when"]) not in ("on", "soon"):
                n_open += 1
                continue
            counts[d.get("group")] = counts.get(d.get("group"), 0) + 1
    bits = []
    # round 10: whole pies are counted as what they are: deals on a whole pie, or plain whole-pie prices
    wp_prices = sum(1 for d in deals if d not in named and d.get("group") == "whole_pie"
                    and str(d.get("label") or "").startswith("whole pie; everyday price"))
    for g in _rank.FIND_GROUPS:
        n = counts.get(g)
        if not n or g == "menu_price":
            continue
        if g == "whole_pie":
            nd = n - wp_prices
            if nd:
                bits.append(f"{nd} whole-pie deal{'s' if nd != 1 else ''}")
            if wp_prices:
                bits.append(f"{wp_prices} whole-pie price{'s' if wp_prices != 1 else ''}")
            continue
        word = _FIND_COUNT_WORDS[g][1 if shifted else 0].format(w=w)
        if g == "everyday" and n != 1:
            word += "s"
        bits.append(f"{n} {word}")
    if n_open:
        bits.append(f"{n_open} more nearby")
    if bits:
        tail = " Also: " + ", ".join(bits) + "."
        while len(out) + len(tail) > room and len(bits) > 1:
            bits.pop()
            tail = " Also: " + ", ".join(bits) + "."
        if len(out) + len(tail) <= room:
            out += tail
    n_menu = counts.get("menu_price", 0)
    if n_menu:
        bit = f" Plus {n_menu} {'more ' if g0 == 'menu_price' else ''}nearby place{'s' if n_menu != 1 else ''} with menu prices."
        if len(out) + len(bit) <= room:
            out += bit
    if places:
        bit = f" {places} place{'s' if places != 1 else ''} nearby without a known deal."
        if len(out) + len(bit) <= room:
            out += bit
    if farther and len(out) < room - 60:
        far = f" Farther away: {_one(farther, raws.get(farther['id']), tz_name, False, item, 40)}."
        if len(out) + len(far) <= room:
            out += far
    if hint and not moved and len(out) + len(hint) + 1 <= room:
        out += " " + hint
    if len(out) > room:
        out = _cut(out, room - 2).rstrip(" ,;:(")
        out += (")" if out.count("(") > out.count(")") else "") + "."
    return out + where


# ---------------------------------------------------------------- alternatives (review of #23)
_DAY3 = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def hh_when_text(d: dict) -> str:
    """(review of PR #52) `when.text` of a chain happy hour served without hours: the days its page states, if any,
    then that the times are the branch's own. A happy hour whose page names no day says so ("days and times vary"):
    Benihana's was served "likely on then, every day" where its branches run Mon-Fri."""
    days = sorted({int(x) for x in _rank._days(d) if 0 <= int(x) <= 6})
    vary = d.get("hh_alt") == _chain_offers.HH_VARY_LABEL
    if days and len(days) < 7:
        runs, start = [], days[0]
        for a, b in zip(days, days[1:] + [None]):
            if b != a + 1:
                runs.append(_DAY3[start] if start == a else f"{_DAY3[start]}-{_DAY3[a]}")
                start = b
        return f"{', '.join(runs)}; times {'vary by location' if vary else 'not listed'}" + \
            _plain.pick("", "; check this branch")
    return f"days and times {'vary by location' if vary else 'not listed'}" + _plain.pick("", "; check this branch")


ALT_MAX = 3                             # `alternatives`: at most this many, one per venue, at most ALT_CHAINS chains
HH_ALT_MAX = 2                          # chain happy hours with no stated hours among them (2026-11-20)
ALT_CHAINS = 2
_ALT_FIT = ("match_now", "match_later", "everyday")           # find groups that are the asked thing at the asked time


def _meal_at(at: datetime) -> str:
    """The meal a clock time belongs to (intent.WINDOW): breakfast before 11, lunch before 3pm, dinner after."""
    m = at.hour * 60 + at.minute
    return "breakfast" if m < _intent.WINDOW["lunch"][0] else "lunch" if m < _intent.WINDOW["lunch"][1] else "dinner"


def answer_fits(find: bool, ranked: list[dict], chains: list[dict]) -> bool:
    """Does the answer hold the asked thing at the asked time (find: a row of a near group or `farther`; best: a row
    on then or starting soon)?"""
    if find:
        return any(d.get("group") in (*_rank.FIND_NEAR_GROUPS, "farther") and d.get("group") != "menu_price"
                   for d in ranked)
    return any(d.get("at_status") in ("on_now", "starts_soon") for d in ranked + chains)


_MEAL_WORDS = re.compile(r"\b(?:lunch|dinner|breakfast|brunch|entrees?|meals?|plates?)\b", re.I)


def alt_what(x: dict, fallback: str = "food") -> str:
    """What an alternative row is, in a word, from its Dish links: "drinks" when most of what it links is drinks (a
    margarita-and-tequila happy hour), else the food dish its title leads with, before any "with ..." ("pizza" for
    "8-inch pizza with soda", "sandwich" for "Golden Belle sandwich: chicken, bacon"), else `fallback` (the meal):
    a side the title only mentions (the salad of "entrees with rice and garden salad") never names the row."""
    spec = [d for d in _rank.dish_links(x) if d not in ontology.ROOTS]
    roots = Counter(ontology.path(d)[0] for d in spec) or \
        Counter(r for r in _rank.dish_links(x) if r in ontology.ROOTS)
    if roots and roots["drinks"] > roots["food"] and not _MEAL_WORDS.search(str(x.get("title") or "")):
        return "drinks"
    title = str(x.get("title") or "").lower()
    head = re.split(r"\b(?:with|plus|and a|includes?)\b", title, maxsplit=1)[0]
    at = {}
    for d in spec:
        rx = ontology.DISH.get(d, {}).get("pattern")
        m = re.search(rx, head, re.I) if rx and ontology.path(d)[0] == "food" and \
            ontology.DISH[d].get("ask", True) else None              # ("breakfast item" is a node, not a dish)
        if m:
            at[d] = m.start()
    return ontology.label(min(at, key=lambda d: (at[d], -ontology.depth(d), d))) if at else fallback


def _art(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def _reported(x: dict) -> str:
    """The label tail of an alternative another site reported (own_source.other_site), else ''."""
    if _plain.on():
        return f"; {_plain.ELSEWHERE}" if _own_source.other_site(x) else ""
    return "; reported, not confirmed" if x.get("third_party") or x.get("trust") in ("reported", "corroborated") else ""


def next_on_alt(x: dict, intent: dict, shifted: bool, near_m: float) -> dict:
    """(review of #31) A best-mode row that is on another day, as a labelled `next_on` alternative, worded as
    alternatives() words its own: "not on then: happy hour, next Mon 3-6pm"."""
    plain = _rank.ask_what(intent).replace("_", " ")
    if plain == "food" and "happy_hour" in (intent.get("dayparts") or []):
        plain = "happy hour"
    km = ((x.get("venue") or {}).get("distance_m") or 0) / 1000.0
    where = f", {km:.1f} km" if km * 1000 > near_m else ""
    third = _reported(x)
    sched = _rank.schedule_text(x, x.get("venue")) or "another day"
    return {**x, "alt": "next_on", "label": f"not {'on then' if shifted else 'on now'}: {plain}, next {sched}{where}{third}",
            "say_tag": f"{plain} on another day"}


def alternatives(deals_near: list[dict], far_deals: list[dict] | None, ctx: dict, intent: dict, at: datetime, ref: datetime,
                 find: bool, near_m: float | None, radius: float, used_venues: set, n_max: int = ALT_MAX) -> list[dict]:
    """(review of #23) When nothing fits the exact ask, the nearest honest alternatives, each labelled as what it is
    and never as a match, in this order:
      0. an item ask: the nearest broader fit by the asked dish's own is-a links (Dish DAG), on then within the
         answer's circle: "breakfast tacos" -> a taco deal; a structural parent ("breakfast item") is its meal:
         "omelettes" -> a breakfast deal (`broader`);
      1. an item or cuisine ask: a walk-in deal for the same meal on something else, within the answer's circle, on
         then or later that day (`same_meal`); a breakfast, brunch or lunch ask: the next meal's deal later that day,
         "a lunch deal later" (`other_time`);
      2. the asked thing 2.5-5 km away, distance stated; a menu price there is "regular price, not a deal" (`farther`);
      3. the asked thing itself with a condition on then (an app or rewards offer, 0-5 km), or on its next day
         ("not on then: happy hour, next Tue-Fri 4-6pm, 1.8 km") (`next_on`).
    (review of #33) An alternative differs from the ask in ONE way only: the dish (broader, same meal), the distance,
    a condition, the day, or a meal ask's meal. Two at once ("not omelette: a lunch deal later", "not ramen: a lunch
    deal farther, 2.8 km", "not avocado toast: a breakfast deal, in the app") is noise: with nothing closer, `say`
    (2026-12-04, strict item relevance: an ITEM ask runs 2 and 3 before 0 and 1: the item itself farther, with a
    condition or on its next day comes before any other dish.)
    says plainly that nothing fits. Drinks and other best-mode asks get 2 and 3. Only rows the ranking itself serves for those asks (the same sourcing
    and time rules), at most ALT_CHAINS chain rows, one row a venue, nothing unrelated. Each carries `alt`, `label`
    and `say_tag`. Every read takes the ranking's whole order (`paging`): the first page's filler rules (a price or a
    chain offer this client was shown is left off) must not empty the alternatives; a row this client was shown is
    taken only when nothing unseen is left (take). (2026-11-19, seed 6: seven breakfast item asks re-asked by their
    client came back with no alternative while the breakfast ask beside them had one.)"""
    out: list[dict] = []
    vids = set(used_venues)
    n_chain = 0
    plain = _rank.ask_what(intent).replace("_", " ")     # the asked thing without the kind of deal ("drinks")
    if plain == "food" and "happy_hour" in (intent.get("dayparts") or []):
        plain = "happy hour"                             # ("where's a good happy hour" asks for no food)
    shifted = abs((at - ref).total_seconds()) >= 60
    on_word, later_word = ("on then", "later that day") if shifted else ("on now", "later today")
    item_ask = bool(intent.get("items") or intent.get("cuisines"))
    meal = intent.get("meal") or _meal_at(at)

    def third(x):
        # (review of #34) an app / rewards alternative says so too ("not pasta: a fries deal (dinner), on then" was
        # McDonald's app fries)
        return (_reported(x)) \
            + (f"; needs {x['needs']}" if x.get("needs") else "")

    def km(x):
        return ((x.get("venue") or {}).get("distance_m") or 0) / 1000.0

    def timing(x):
        st = x.get("at_status")
        if x.get("group") in ("everyday", "menu_price") or x.get("standing") or \
                "price" in str(x.get("label") or "").split(";")[-1]:
            return "regular price, not a deal" if x.get("group") == "menu_price" or "menu price" in str(x.get("label")) \
                else "everyday price, not a deal"
        if st == "on_now" and _plain.on() and x.get("certainty") in ("likely", "unconfirmed"):
            return _plain.OPEN_ENDED
        return on_word if st == "on_now" else "starts soon" if st == "starts_soon" else later_word

    def usable(x, groups):
        g = x.get("group")
        if g == "farther":                     # rank_find's 1.6-2.5 km ring: the same time rules as the near groups
            return x.get("at_status") in ("on_now", "starts_soon", "later_today") and "menu price" not in str(x.get("label"))
        return g in groups

    def is_chain(x):
        return bool(x.get("chain") or x.get("chain_venue"))   # (a branch's own deal counts: 3 Dunkin' rows broke the cap)

    def weak(x):
        # (2026-11-18) a national chain's everyday or menu price beyond the answer's circle helps nobody: most
        # alternatives of the 15-city run were such rows 3-5 km away. Said plainly as nothing useful instead
        return is_chain(x) and "not a deal" in timing(x) and km(x) * 1000 > radius

    def take(rows, kind, label_of, tag_of, k):
        nonlocal n_chain
        got = 0
        # local first, then rank order; a row this client was shown comes back only when nothing unseen is left (on
        # the replay the same Denny's price was the alternative of three asks; skipping it outright left three
        # specific asks with no alternative at all)
        for x in sorted(rows, key=lambda x: (1 if x.get("shown_before") else 0, 1 if is_chain(x) else 0)):
            if len(out) >= n_max or got >= k:
                return
            vid = (x.get("venue") or {}).get("venue_id") or x.get("brand_key")
            if vid in vids or (is_chain(x) and n_chain >= ALT_CHAINS) or weak(x) or (x.get("shown_before") and (got or out)):
                continue
            vids.add(vid)
            n_chain += 1 if is_chain(x) else 0
            out.append({**x, "alt": kind, "label": label_of(x), "say_tag": tag_of(x)})
            got += 1

    def meal_rows(deals, m, groups, near):
        # (m: a meal, or a dish's label for the broader step: "taco deals" is that dish's ask)
        i2 = {**_intent.parse(f"{m} deals", at), "when": intent.get("when"), "when_source": intent.get("when_source")}
        try:
            r = _rank.rank_find(deals, {**ctx, "intent": i2, "near_m": near, "paging": True})
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            return []
        # a meal's alternative is food: a $6 Long Island iced tea was "a breakfast deal" for biscuits and gravy
        return [x for x in r["deals"] if usable(x, groups) and alt_what(x) != "drinks"]

    ring = [d for d in (far_deals or []) if ((d.get("venue") or {}).get("distance_m") or 0) > radius]

    def fits(x):
        # the row is the asked thing by its dish links (a dish the taxonomy knows), else by the ranking's match
        dish_asks = [a for a in intent.get("items") or [] if a in ontology.DISH]
        return any(_rank.dish_fit(x, a) for a in dish_asks) if dish_asks else bool(x.get("intent_matched"))

    def is_not(x, m=None):
        # what the row is, read from its own dish links, never guessed from the ask ("Rally's burger BOGO" was
        # labelled "bbq"; an 8-inch pizza "not pizza" for a pizza-slices ask; margaritas "food" for a drinks ask)
        what = alt_what(x, m or "food")
        core = f"{_art(what)} {what} deal" + (f" ({m})" if m and what != m else "")
        same = what != m and set(what.lower().split()) & set(plain.lower().split()) - {"food", "deal"}
        return core if same else f"not {plain}: {core}"

    def broader():
        # (2026-11-19, seed 6) the asked dish's own parents in the Dish DAG, on then (never the root, never later):
        # the nearest broader fit, labelled as what it is ("not breakfast taco: a taco deal, on then"), never as the dish
        for a in [a for a in intent.get("items") or [] if a in ontology.DISH]:
            for p in ontology.parents(a):
                if p in ontology.ROOTS or (ontology.DISH.get(p, {}).get("ask", True) is False and p != "breakfast item"):
                    continue
                kind = "breakfast" if p == "breakfast item" else ontology.label(p)
                rows = [x for x in meal_rows(deals_near, kind, ("match_now", "everyday"), near_m)
                        if x.get("at_status") in ("on_now", "starts_soon")]   # (an everyday price too: open then)
                # (always "not <ask>:": "a taco deal (breakfast)" would read as the breakfast taco asked for)
                take(rows, "broader", lambda x, kind=kind: f"not {plain}: {_art(alt_what(x, kind))} {alt_what(x, kind)} deal, "
                     f"{timing(x)}" + (f", {km(x):.1f} km" if x.get("group") == "farther" else "") + third(x),
                     lambda x, kind=kind: f"{_art(kind)} {kind} {'price' if 'price' in timing(x) else 'deal'} {on_word}", 1)

    def same_meal():
        take(meal_rows(deals_near, meal, ("match_now", "match_later", "everyday"), near_m), "same_meal",
             lambda x: f"{is_not(x, meal)}, {timing(x)}" + (f", {km(x):.1f} km" if x.get("group") == "farther" else "")
             + third(x), lambda x: f"a {meal} {'price' if 'price' in timing(x) else 'deal'} on something else", 2)

    def next_meal():
        nxt = "dinner" if meal == "lunch" else "lunch"
        take(meal_rows(deals_near, nxt, ("match_later",), near_m), "other_time",
             lambda x: f"not {meal}: a {nxt} deal, {later_word}" + third(x),
             lambda x: f"a {nxt} deal later", 1)

    def farther():
        if not ring:
            return
        try:
            if find:
                rows = [x for x in _rank.rank_find(ring, {**ctx, "near_m": None, "paging": True})["deals"]
                        if x.get("group") in (*_ALT_FIT, "menu_price")]
            else:
                r3 = _rank.rank_all(ring, ctx)
                rows = [x for x in r3["deals"] + r3["chains"] if x.get("at_status") in ("on_now", "starts_soon", "later_today")
                        and x.get("intent_matched")]      # (a food value menu is no answer to "cheap drinks")
        except Exception:  # noqa: BLE001
            rows = []
        def what(x):
            return (plain if fits(x) else is_not(x)) + (f", {x['note']}" if x.get("note") else "")

        take(rows, "farther", lambda x: f"farther, {km(x):.1f} km; {what(x)}, {timing(x)}" + third(x),
             lambda x: "farther, " + ("a regular price, not a deal" if x.get("group") == "menu_price" else
                                       "an everyday price, not a deal" if x.get("group") == "everyday" else on_word
                                       if x.get("at_status") == "on_now" else later_word), 2)

    def conditional_or_next():
        # (2026-11-19) the asked thing itself, but not walk-in at the asked time: on then with a condition (Wendy's
        # "$3 off $20+, breakfast, lunch or dinner" in the app, 2.0 km: find mode drops a gated row beyond near_m, so
        # two breakfast asks of the seed-5 run went empty while it applied), or its next day (a Tue-Fri happy hour
        # 1.8 km away for a Saturday drinks ask). 20 empty answers of that run offered nothing at all: every
        # alternative above needs a row on the asked day. Labelled with the condition or the day, never as a match
        pool = list(deals_near) + ring
        try:
            if find:
                rows = [x for x in _rank.rank_find(pool, {**ctx, "near_m": None, "paging": True})["deals"]
                        if (x.get("group") == "gated" and x.get("at_status") in ("on_now", "starts_soon"))
                        or (x.get("group") == "another_day" and x.get("at_status") == "other_day")]
            else:
                r3 = _rank.rank_all(pool, ctx)
                rows = [x for x in r3["deals"] + r3["chains"] if x.get("intent_matched") and
                        x.get("at_status") == "other_day"]
        except Exception:  # noqa: BLE001
            rows = []
        rows = [x for x in rows if x.get("at_status") != "other_day" or _rank.schedule_text(x, x.get("venue"))]
        rows.sort(key=lambda x: (0 if x.get("at_status") != "other_day" else 1, km(x)))   # on then first, then nearest

        def label(x):
            where = f", {km(x):.1f} km" if km(x) * 1000 > (near_m or radius) else ""
            if x.get("at_status") == "other_day":
                return f"not {on_word}: {plain}, next {_rank.schedule_text(x, x.get('venue'))}{where}" + third(x)
            return f"{plain}, {x.get('label') or 'conditions apply'}, {timing(x)}{where}" + third(x)

        take(rows, "next_on", label,
             lambda x: f"{plain} on another day" if x.get("at_status") == "other_day" else
             f"{plain} with a condition ({x.get('label') or 'conditions apply'})", 2)

    # nearest and closest to the ask first: an item ask tries a broader dish and the same meal close by, then the item
    # farther; a meal ask the meal farther, then the next meal later; drinks (best mode) only farther. Each then the
    # asked thing with a condition or on its next day (conditional_or_next)
    # (2026-12-04, strict item relevance) an item ask is offered the item itself first (farther, with a condition,
    # on its next day), then another dish: "$1 pizza slices, next Thu" 600 m away went unsaid behind "a tots deal"
    steps = [farther, conditional_or_next, broader, same_meal] if find and item_ask else \
        [farther, conditional_or_next, next_meal] if find and meal in ("breakfast", "brunch", "lunch") else \
        [farther, conditional_or_next]
    for step in steps:
        if len(out) >= n_max:
            break
        step()
    return out


# (2026-11-23, challenger round 4, rec. 2) Answer for someone on the move: when nothing fitting is on within the
# answer's circle (2.5 km), a fitting offer that is on at the asked time out to FARTHER_M is served as a deal row,
# its distance said first, instead of only an `alternatives` line beside `deals: []`. ATLAS_FAR_RING=0 turns it off.
FAR_RING_MAX = 2
ROAD_FACTOR = 1.4                       # straight line to road distance, a city-grid guess (not a route)
DRIVE_M_PER_MIN = 500                   # 30 km/h through town, plus PARK_MIN
PARK_MIN = 2


def far_ring_enabled() -> bool:
    return _switch("ATLAS_FAR_RING")


def drive_min(m: float) -> int:
    """A rough door-to-door drive in town for a straight-line distance, to the nearest 5 minutes (at least 5)."""
    return max(5, int(round((m * ROAD_FACTOR / DRIVE_M_PER_MIN + PARK_MIN) / 5.0)) * 5)


def far_text(m: float, tz_name: str = "") -> str:
    """"about 2.1 mi away, about 10 min by car": a far-ring row is a drive or a ride, never called a walk."""
    return f"{distance_text(m, tz_name)}, about {drive_min(m)} min by car"


def far_ring(far_deals: list[dict] | None, ctx: dict, intent: dict, find: bool, radius: float) -> list[dict]:
    """Up to FAR_RING_MAX rows beyond `radius` (to FARTHER_M) that answer the ask and are on at the asked time, in
    the ranking's own order, one per venue and brand. Only what a near row would need to lead: the asked thing (a
    dish ask by its dish links), on then by a stated schedule or a chain offer the table holds as current, walk-in
    (no app or rewards gate), for one person, a real deal (no everyday or menu price, no "times vary" chain happy
    hour, no third party's report) and confirmed on the venue's own page (a `stated` lead 4 km away is no answer
    for someone driving there)."""
    ring = [d for d in (far_deals or []) if ((d.get("venue") or {}).get("distance_m") or 0) > radius]
    if not ring:
        return []
    if find:
        rows = [x for x in _rank.rank_find(ring, {**ctx, "near_m": None})["deals"] if x.get("group") == "match_now"]
    else:
        r = _rank.rank_all(ring, ctx)
        rows = [x for x in r["deals"] + r["chains"] if x.get("intent_matched")]
    dish_asks = [a for a in intent.get("items") or [] if a in ontology.DISH]

    def ok(x: dict) -> bool:
        if x.get("at_status") != "on_now" or x.get("hh_alt") or x.get("standing") or x.get("_for_group") \
                or x.get("near_miss") or x.get("third_party") or x.get("gates_block") or x.get("needs"):
            return False
        if x.get("dtype_note") or x.get("group") in ("everyday", "menu_price", "gated") or _rank.menu_price_of(x):
            return False
        if (x.get("offer") or {}).get("status") == "uncertain" or x.get("serve_tier") == "stated":
            return False
        if x.get("trust") in ("reported", "corroborated") or x.get("name_row"):
            return False
        if set((x.get("tags") or {}).get("gate") or []) & {"app", "loyalty", "code", "membership", "new_customer"}:
            return False
        if dish_asks and not any(_rank.dish_fit(x, a) for a in dish_asks):
            return False
        return True

    out, used = [], set()
    for x in rows:
        if len(out) >= FAR_RING_MAX:
            break
        v = x.get("venue") or {}
        keys = {v.get("venue_id"), x.get("brand_key") or v.get("brand_key")} - {None}
        if keys & used or not ok(x):
            continue
        used |= keys
        out.append(x)
    out.sort(key=lambda x: ((x.get("venue") or {}).get("distance_m") or 0))
    return [{**x, "far_ring": True, **({"group": "farther"} if find else {})} for x in out]


NEAREST_LOCAL_MAX = 2


def nearest_local(lat: float, lon: float, radius: float, ctx: dict, intent: dict, keep, country: str | None) -> list[dict]:
    """(2026-11-30, venue states) Up to NEAREST_LOCAL_MAX served local rows, one per venue, from the venues nearest
    the point beyond `radius` that serve one (venue_state.nearest_candidates, to NEAREST_MAX_M): each venue's rows
    are read by read_graph around it (the same tiers, holds and filters as any answer), their distance set from the
    asker, and ranked by the ask (best mode); rows that fit the ask first, then the nearest venue's best. Each row
    keeps its own `when`: it is labelled as the nearest checked deal, never as a match."""
    VS = _mod("venue_state")
    if VS is None:
        return []
    got: list[dict] = []
    venues_with = 0
    for dist, la, lo, vid in VS.nearest_candidates(lat, lon, radius, set()):
        rows = [d for d in keep(read_graph(la, lo, 40, country=country)[1])
                if d.get("scope") == "venue" and d.get("venue_id") == vid and not (d.get("venue") or {}).get("branch_of")]
        if not rows:
            continue
        for d in rows:
            got.append({**d, "venue": {**d["venue"], "distance_m": round(dist)}})
        venues_with += 1
        if venues_with >= VS.NEAREST_VENUES:
            break
    if not got:
        return []
    r = _rank.rank_all(got, {**ctx, "intent": {**intent, "mode": "best"}})
    ranked = r["deals"] + r.get("also", [])
    order = [d for d in ranked if d.get("intent_matched")] + [d for d in ranked if not d.get("intent_matched")]
    if not order:
        return []
    nearest = min(order, key=lambda d: (d.get("venue") or {}).get("distance_m") or 0)
    pick = [order[0]] if order[0].get("intent_matched") else [nearest]
    for d in order:
        if len(pick) >= NEAREST_LOCAL_MAX:
            break
        if (d.get("venue") or {}).get("venue_id") not in {(x.get("venue") or {}).get("venue_id") for x in pick}:
            pick.append(d)
    return pick


NEAREST_WALK_M = 4_800        # (review of #99) about 3 mi: beyond it a nearest_local row is said as "a drive"


def _miles(m: float) -> str:
    """(review of #99) a nearest_local distance, always in miles (the service is US only) and plainly: "about 2.4 mi
    away", "about 14 mi away (a drive)"."""
    mi = m / 1609.34
    return (f"about {mi:.1f} mi away" if mi < 10 else f"about {mi:.0f} mi away") + (" (a drive)" if m > NEAREST_WALK_M else "")


def _near_text(radius: float, tz_name: str) -> str:
    """The circle a far-ring row lies beyond, rounded DOWN (review of #55: "No breakfast deal on then within 1.6 mi;
    farther: ... about 1.6 mi away" for a 2.5 km circle, 1.55 mi, and a row at 2.6 km)."""
    if _imperial(tz_name) or not tz_name:
        return f"{math.floor(radius / 1609.34 * 10) / 10:.1f} mi"
    return f"{math.floor(radius / 100) / 10:g} km"


def far_label(d: dict, tz_name: str, radius: float) -> str:
    m = (d.get("venue") or {}).get("distance_m") or 0
    near = _near_text(radius, tz_name)
    return f"farther: {far_text(m, tz_name)}; nothing that fits is on within {near}"


def _say_ring(shaped: list[dict], raws: dict, cov: dict, area: str, intent: dict, radius: float, tz_name: str,
              shifted: bool) -> str:
    """The far ring's sentence: what was not found close, then the row(s), each with its distance and drive."""
    what = _ask_words(intent)
    then = "then" if shifted else "now"
    near = _near_text(radius, tz_name)
    searched = cov.get("status") in ("fresh", "stale")
    lead = (f"Found no {what + ' ' if what else ''}deal on {then} within {near}; farther: " if searched else
            # (review of #64) no longer than the wording it replaced, so the farther row keeps its full offer
            f"Nothing within {near} is known ({'local deals here' if area == 'this area' else 'local deals in ' + area} "
            f"not checked); the nearest {what + ' ' if what else ''}deal on {then} is farther: ")
    pieces = []
    for i, d in enumerate(shaped[:FAR_RING_MAX]):
        for cap in (84, 48, 28):
            p = _one(d, raws.get(d["id"]), tz_name, i == 0, (intent.get("items") or [""])[0], cap)
            if len(lead) + sum(len(x) + 2 for x in pieces) + len(p) + 1 <= SAY_MAX:
                pieces.append(p)
                break
        else:
            break
    return lead + "; ".join(pieces) + "." if pieces else lead.rstrip(": ") + "."


# ---------------------------------------------------------------- search

# (2026-12-07, owner decision 2; atlas/menu_prices.py) the rows of a menu price list: those that answer the ask then
MENU_FIT_GROUPS = ("match_now", "everyday", "match_later", "menu_price", "whole_pie", "farther")


def menu_ask(intent: dict, find: bool) -> bool:
    """Whether an answer lists plain menu prices: a find ask (an item, a cuisine, a meal, food; never one that names a
    venue) that does not ask for a kind of offer (happy hour, 2-for-1) and, naming no item or cuisine, does not ask
    for deals or specials ("lunch specials": the offers only; "cheeseburger deals" still lists burger prices, after
    the deals). Pure."""
    if not find or intent.get("deal_types") or \
            ("happy_hour" in (intent.get("dayparts") or []) and intent.get("daypart_source") == "text"):
        return False
    return bool(intent.get("items") or intent.get("cuisines") or not intent.get("deal_words"))


def menu_rows(menu_all: list[dict], ctx: dict, near_m: float | None, radius: float) -> list[dict]:
    """The menu-price rows a find answer lists: ranked by the same rank_find as its deals, kept when they answer the
    ask at its moment (MENU_FIT_GROUPS, never another day's), at most MENU_PRICES_MAX. Rows keep `menu_kind`."""
    pool = _within(menu_all, radius)
    if not pool:
        return []
    r = _rank.rank_find(pool, {**ctx, "near_m": near_m, "paging": True})
    kinds = {d["deal_id"]: d.get("menu_kind") for d in pool}
    return [{**x, "menu_kind": x.get("menu_kind") or kinds.get(x["deal_id"])} for x in r["deals"]
            if x.get("group") in MENU_FIT_GROUPS and x.get("at_status") != "other_day"][:MENU_PRICES_MAX]


def menu_say(say: str, menu: list[dict], raws: dict, intent: dict, tz_name: str) -> str:
    """`say` with the menu prices said last, as what they are ("Menu prices, not deals: $18 chargrilled burger at
    ..."), in the longest form that fits SAY_MAX: two, one, then only their count; nothing when none fits."""
    item = (intent.get("items") or [""])[0]
    n = len(menu)
    head = "Regular menu prices" if any(m["id"].startswith("menu:") for m in menu) else "Menu prices"
    forms = []
    for k, cap in ((2, 48), (1, 48), (1, 32)):
        pieces = [_one(m, raws.get(m["id"]), tz_name, False, item, cap) for m in menu[:k]]
        more = f" (+{n - k} more)" if n > k else ""
        forms.append(f" {head}, not deals: " + "; ".join(pieces) + more + ".")
    forms.append(f" Plus {n} {'regular ' if head != 'Menu prices' else ''}menu price{'s' if n != 1 else ''} nearby (not deals).")
    say = say.rstrip()
    if head != "Menu prices":
        # (2026-12-23) the pilot's prices are always said, never at the cost of a deal: a full `say` gives up "5 places
        # nearby without a known deal." for them, and their count may run past SAY_MAX
        say = say if len(say) + len(forms[-1]) <= SAY_MAX else re.sub(r" \d+ places? nearby without a known deal\.", "", say)
    for bit in forms:
        if len(say) + len(bit) <= SAY_MAX:
            return say + bit
    return say + forms[-1] if head != "Menu prices" else say


def tier_lead(rows: list[dict]) -> list[dict]:
    """(2026-11-20, tiered serving) A `stated` local row never leads over a `confirmed` one that answers the ask that
    day: the first such row moves to the top, the rest keep their order. Applied before the page is cut, so `limit`
    stays a prefix. A row the ask named (focus) keeps its place; another day's row never takes the lead.
    (2026-12-26) A chain offer no longer does: chain rows are filler (rank.locals_first).

    (review of #44) Fit to the ask comes first, trust second: the row moved up must fit at least as well as the
    stated head (its rank tier no worse: on now beats "likely on"; its time fit and intent fit no lower; not "not the
    asked kind" or a venue-only match where the head is a direct one), and when it fits only as well, not past a
    ten-minute walk while the head is within one. On the panel diff the old rule had lifted a 1.2 km bar not yet open
    and a 1.6 km vague 20%-off over walkable local rows whose sites state the asked happy hour or lunch special
    (judged worse each time)."""
    if not rows or rows[0].get("serve_tier") != "stated" or rows[0].get("rank_tier") == _rank.TIER_FOCUS:
        return rows
    head = rows[0]
    sure = lambda d: d.get("serve_tier") == "confirmed" and d.get("at_status") not in ("other_day", "conditional") \
        and d.get("group") not in ("another_day", "gated")  # noqa: E731

    def fit(d: dict) -> tuple:
        w = d.get("why") or {}
        # the rank tier says on now / later / another day. The near tier counts as the now tier (it adds a larger
        # saving and a shorter walk: value, not fit)
        rt = d.get("rank_tier") if d.get("rank_tier") is not None else 99
        if rt == _rank.TIER_NOW_NEAR:
            rt = _rank.TIER_NOW
        # (2026-11-21) an offer for a group fits one person's ask worse than any one-person row (rank `_for_group`)
        return (0 if d.get("_for_group") else 1, -d.get("_feeds", 1), w.get("intent_fit", 1.0), 0 if d.get("dtype_note") else 1,
                0 if d.get("venue_match") else 1, -rt, w.get("time_fit", 1.0))

    def as_good(d: dict) -> bool:
        a, b = fit(d), fit(head)
        if any(x < y - 1e-9 for x, y in zip(a, b)):
            return False                         # fits the ask worse on some count: the stated head keeps the lead
        better = any(x > y + 1e-9 for x, y in zip(a, b))
        far = lambda x: (x.get("_dist") or (x.get("venue") or {}).get("distance_m") or 0) > _rank.WALKABLE_M  # noqa: E731
        return better or not (far(d) and not far(head))

    i = next((i for i, d in enumerate(rows) if sure(d) and as_good(d)), None)
    return rows if i is None else [rows[i]] + rows[:i] + rows[i + 1:]


def party_out(ranked: list[dict], chains: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """(2026-11-21, panel v1: Pizza Hut's two-pizza box and Popeyes' 6-piece led one person's asks because nothing
    else answered) An offer for a group (rank `_for_group`: one person's ask, a party-size offer) never leads the
    answer. The rankers already put it after every one-person row; when it would still come first, every such row
    leaves `deals` / `chains` and is offered among the alternatives, labelled "for a group" (recall kept, as the
    near misses are). Returns (ranked, chains, moved)."""
    head = (ranked or chains or [{}])[0]
    if not head.get("_for_group"):
        return ranked, chains, []
    moved = [d for d in ranked + chains if d.get("_for_group")]
    return [d for d in ranked if not d.get("_for_group")], [d for d in chains if not d.get("_for_group")], moved


def _ask_map(lat: float, lon: float, radius_m: float) -> dict:
    """venues.ensure_local for the ask's widest circle: tiles never loaded, from the local extract only (no network,
    no queue; a few ms per tile on a first ask, one indexed read after). {} when the map layer is missing or fails."""
    v = _mod("venues")
    if v is None or not hasattr(v, "ensure_local"):
        return {}
    try:
        return v.ensure_local(lat, lon, radius_m) or {}
    except Exception:  # noqa: BLE001 - the ask answers from what is stored
        return {}


def _label_for(lat: float, lon: float, network: bool, budget_s: float) -> str | None:
    """The area's name: the cached one (no network), else, when this server may make outbound calls, one reverse
    geocode bounded by budget_s."""
    v = _mod("venues")
    if v is None:
        return None
    try:
        key, get = getattr(v, "_label_key", None), getattr(v, "_meta_get", None)
        if key is not None and get is not None:
            hit = get(key(lat, lon))
            if hit:
                return hit
        if not network:
            return None
        try:
            return v.area_label(lat, lon, budget_s=max(0.2, min(1.5, budget_s)))
        except TypeError:
            return v.area_label(lat, lon)
    except Exception:  # noqa: BLE001
        return None


# (perf, 2026-12-09) the serving process's collector: an ask allocates hundreds of thousands of objects and the
# default thresholds ran full collections over every cached row many times an ask (LIC 3 mi: 747 ms default, 897 ms
# with the caches warm, 607-631 ms with the warm caches frozen and these thresholds)
GC_THRESHOLD = (50_000, 20, 20)
INDEX_REFRESH_S = 60.0               # the refresher rebuilds an index this long before it would expire
AGE_REFRESH_S = 20.0                 # ... and re-reads a cache that lasts a minute once it is this old
WARM_RADIUS_M = 75_000                # one circle per 1-degree cell with served deals covers the cell
# the metros we lead with (as citypages.BIG): their widest circle is read last, so its rows are the ones kept (CONTENT_MAX)
WARM_METROS = ("San Francisco, CA", "Oakland, CA", "San Jose, CA", "New York, NY", "Los Angeles, CA", "Chicago, IL",
               "Miami, FL", "San Diego, CA", "Phoenix, AZ", "Tucson, AZ")
WARM_METRO_M = 40_234                 # 25 miles, the widest deals_near looks


def serving_gc() -> None:
    """The collector settings of the serving process (GC_THRESHOLD); set by start_warm. Nothing an answer says
    depends on when cyclic garbage is collected."""
    import gc
    gc.set_threshold(*GC_THRESHOLD)


# how far the serving process's warm-up is (dealfinder/handover.py tells the supervisor: still warming, or broken).
# state: off (not started, or ATLAS_WARM=0) | warming | ready | failed
WARM_STATE = {"state": "off", "cells": 0, "total": 0}


def fill_caches() -> None:
    """Every cache of a whole-store read, so no ask is the first to read one. Those re-read by age then hold a value that
    asks go on with while one of them reads (once.read_once)."""
    from . import brand_ask
    con = store.connect()
    for read in (_closed_days, _closed_venues, _site_hours, _scope.marked, _chain_offers.ghost_branches, _chain_offers.copy_index, dish_runs):
        read(con)
    brand_ask.catalogue()                # (only the public layer reads it: no probe search builds it)
    _read_index()
    _mod("venue_state").host_index()
    _mod("venue_state")._grid()


def warm(budget_s: float | None = None, freeze: bool = False) -> dict:
    """Fill the serving process's caches before the first ask (perf, 2026-12-09: the first ask after a restart took
    ~3-6 s against ~0.7 s warm). Every cache touched here is a pure memo of stored rows (the site-read and host
    indexes, ghost branches, closed days, compiled patterns, rank.profile per deal version, menu-price kinds, chain
    serves), so answers do not change; it writes nothing (a probe search: no request log, no seen history, no demand
    rows). One probe search at the densest cell, then the graph read and rank_all over every 1-degree cell that
    holds a served deal, densest first, until `budget_s`; without a budget, then the widest circle of each WARM_METROS.
    freeze: then collect and gc.freeze() what is left (the serving process). Returns {cells, rows, seconds}."""
    t0 = time.monotonic()
    out = {"cells": 0, "rows": 0, "seconds": 0.0}
    try:
        cells = store.connect().execute(
            "SELECT round(v.lat, 0), round(v.lon, 0), count(*) c FROM deals d JOIN venues v ON v.venue_id = d.venue_id "
            "WHERE d.status='active' AND d.scope='venue' AND v.lat IS NOT NULL GROUP BY 1, 2 ORDER BY c DESC").fetchall()
    except sqlite3.Error:
        return out
    if not cells:
        return out
    WARM_STATE["total"] = len(cells)
    search(cells[0][0], cells[0][1], intent="burger", _probe=True)
    for la, lo, n in cells:
        if budget_s is not None and time.monotonic() - t0 > budget_s:
            break
        # (a probe: the whole ask path over the cell, so site reads, venue states and ranking see every row there)
        search(la, lo, radius_m=WARM_RADIUS_M, _max_radius_m=WARM_RADIUS_M, _probe=True)
        out["cells"] += 1
        out["rows"] += n
        WARM_STATE["cells"] = out["cells"]
    for name in reversed(WARM_METROS) if budget_s is None else ():
        try:                             # an extra: a metro that fails must not fail the warm-up, which stops a switch
            at = _places.read(name)["place"]
            search(at["lat"], at["lon"], intent="prime rib", radius_m=WARM_METRO_M, _max_radius_m=WARM_METRO_M, _probe=True)
        except Exception as e:  # noqa: BLE001
            print(f"atlas: {name} not warmed ({type(e).__name__}: {e})", file=sys.stderr)
    fill_caches()                        # last: after the minutes above, the ones re-read by age are current at the switch
    if freeze:
        import gc
        gc.collect()
        gc.freeze()                      # the warmed caches are kept for the process's life: no collection rescans them
    out["seconds"] = round(time.monotonic() - t0, 1)
    return out


def refresh_indexes() -> None:
    """Re-read what expires by age before it does, off the request path (start_warm: every 30 s), so no ask pays for it:
    the caches re-read after a minute, the site-read index, the venue-state indexes, and any cache whose key changed.
    Same data, same expiry rule: an ask that still finds one expired reads it as before."""
    VS = _mod("venue_state")
    now = time.monotonic()
    if _READS["until"] - now < INDEX_REFRESH_S:
        _read_index(force=True)
    if VS._IDX["until"] - now < INDEX_REFRESH_S:
        VS.host_index(force=True)
    con = store.connect()
    for box, read in ((_CLOSED_DAYS, _closed_days), (_CLOSED_VENUES, _closed_venues), (_SITE_HOURS, _site_hours),
                      (_scope._MARKED, _scope.marked)):
        if box["at"] and now - box["at"] > AGE_REFRESH_S:
            box["at"] = 1e-9             # past its minute but there: asks go on with it while this thread reads
            read(con)
    if VS._NEAR["until"] and VS._NEAR["until"] - now < INDEX_REFRESH_S:
        VS._NEAR["until"] = 1e-9
    fill_caches()


def start_warm() -> threading.Thread | None:
    """The serving process (serve.main): the collector's thresholds (serving_gc), warm(freeze=True) in a background
    thread, then refresh_indexes() every 30 s. ATLAS_WARM=0: none of it."""
    if not _switch("ATLAS_WARM", default=True):
        return None

    serving_gc()
    WARM_STATE.update(state="warming", cells=0, total=0)

    def run():
        try:
            r = warm(freeze=True)
            WARM_STATE["state"] = "ready"
            print(f"atlas: caches warmed ({r['cells']} cells, {r['seconds']} s)", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - warming is an optimisation: the server serves without it
            WARM_STATE["state"] = "failed"
            print(f"atlas: warm-up stopped ({type(e).__name__}: {e})", file=sys.stderr)
        while True:
            time.sleep(30)
            try:
                refresh_indexes()
            except Exception:  # noqa: BLE001
                pass

    t = threading.Thread(target=run, name="atlas-warm", daemon=True)
    t.start()
    return t


def search(lat, lon, when=None, intent=None, radius_m=None, limit=None, exclude=(), client=None, wait_s=None, *,
           label: str | None = None, discover=None, strict_when: bool = True, fields: str | None = None,
           everyday: str | None = None, context: str | None = None, _now=None, _moved: dict | None = None,
           _place_note: dict | None = None, _follow: dict | None = None, _not_venue: tuple | None = None,
           _probe: bool = False, _typed: dict | None = None, _max_radius_m: float | None = None,
           _for: dict | None = None, _named: bool = False) -> dict:
    """Best food and drink deals near a point. See the module docstring and docs/ATLAS.md for the response shape.
    Lean by default: per deal, `why` lists value plus only the factors below 0.9, `items` and `summary` are left out
    when the title already says it, `when.minutes` is absent when the hours are not known, empty fields are omitted.
    fields="full" returns everything stored (all factors, items, summary, title_raw, website, every source).

    intent: free text ("tacos under $10", "happy hour", a venue's name) or an intent.parse() dict. when: ISO 8601
    (offset, or naive local time at the place) = the moment the answer is for; default now. location.local_time
    echoes it, and location.asked_at gives the real clock when the two differ. Every `when.status` is judged at
    location.local_time; for a moment other than now a deal that is on then has status "on_then" and names its day
    ("on then, Thu 4-7pm"). A daypart word ("happy hour") never moves the clock.
    radius_m: default 1600, widened once to 2.5 km when fewer than 3 deals are found and the caller set no radius;
    max 8000. exclude: deal ids (or 8-char prefixes) already shown; other deals of the same venues and brands then
    rank far lower, so the next page is different places. client: opaque id; deals this client has been shown (and
    their venues) decay (stored hashed). wait_s: accepted (0..90, default 0) for callers; nothing is searched at ask
    time (2026-11-24), so it bounds only the area-name lookup.
    context: the words of the ask this one follows (the previous call's q), for a follow-up: "what about drinks"
    after "cheeseburger thursday 5pm" is a drinks ask for Thursday 5pm; "anything else?" rules the previous thing
    out; "under $8" adds to it (intent.follow_up; said back in `understood.context`). Stateless: nothing is stored.
    Keyword-only: label (name for the place, e.g. the text the caller geocoded), discover (accepted and ignored: there
    is no ask-time discovery since 2026-11-24),
    strict_when (False widens the `when` window to a year for the legacy wrappers), _now (the real clock, for tests
    and for the legacy wrappers, which treat `when` as the clock: an ISO string or datetime).
    _typed (public.query_deals, docs/ONTOLOGY.md step 3): a validated typed query (atlas/query.py), run by this
    engine and no other. Its facets become the intent the parser would have built (query.to_intent, on this call's
    clock); what no words can say is applied here, before ranking, so pages, totals and `next` are of the filtered
    set: `venue`, `brand` (only these), `exclude.venue`, `exclude.brand`, `exclude.offers`, `tier`, `trust`. A typed
    query is a filter, not a conversation: it is read like a `next` page from the start (the whole ranking in
    order, no first-page curation), every row that fits stays in `deals` / `chains` with its `when` (an ask in
    words sets rows that are not on then, sized for a group or of unknown hours aside under `alternatives`), the
    circle is never widened, nothing beyond it is added (no far ring) and no row is built for the request (a
    price read off a shop's name). `relation` and `open_only` are judged on the served rows by public.query_deals. Its place,
    moment, radius, limit and shown ids come as this function's own arguments. None for every ask in words.
    Raises BadRequest on bad arguments (and for a place inside q that the geocoder calls ambiguous)."""
    t0 = time.monotonic()
    lat, lon = _number(lat, "lat", -90, 90), _number(lon, "lon", -180, 180)
    if lat is None or lon is None:
        raise BadRequest("lat and lon are required (a point on Earth; 'near me' needs the device's coordinates)")
    limit_set = limit not in (None, "")
    try:
        limit = _number(limit, "limit", 1, MAX_LIMIT, integer=True) if limit not in (None, "") else None
    except BadRequest as e:
        raise BadRequest(f"{e} ({MAX_LIMIT} is the most one call returns; follow `next` for more)") from None
    # (2026-12-08, plan PR 16) deals_near's radius rule reaches 25 miles; the older surfaces keep the 8 km cap
    caller_radius = _number(radius_m, "radius_m", MIN_RADIUS_M, _max_radius_m or MAX_RADIUS_M)
    wait_s = _number(wait_s, "wait", 0, MAX_WAIT_S) or 0.0
    exclude = clean_exclude(exclude)
    if fields not in (None, "", "lean", "full"):
        raise BadRequest("fields must be 'lean' (default) or 'full'")
    full = fields == "full"
    if everyday not in (None, "", *EVERYDAY_PARAM):
        raise BadRequest("everyday must be 'include' (default) or 'exclude'")
    no_everyday = everyday == "exclude"
    if client is not None:
        client = str(client).strip()
        if not client or len(client) > 128 or any(ord(c) < 32 for c in client):
            raise BadRequest("client must be 1 to 128 printable characters")

    tz = tz_for(lat, lon)
    tz_name = getattr(tz, "key", None) or str(tz)
    now = datetime.now(tz)
    if _now is not None:
        try:
            now = parse_when(_now, tz, now, strict=False) or now
        except BadRequest:
            pass
    asked = parse_when(when, tz, now, strict=strict_when)
    ref = asked or now
    if isinstance(intent, str) and len(intent) > 300:
        raise BadRequest("q is longer than 300 characters")
    if intent is not None and not isinstance(intent, (str, dict)):
        raise BadRequest("intent must be text or a parsed intent")
    q_text = intent if isinstance(intent, str) else None
    q_text0 = q_text                               # the words as sent (asked_name reads the name as typed)
    # (2026-12-04, review of step 3) a typed query reads the whole filtered ranking from its first page on, as a
    # `next` page of an ask does: no first-page curation (caps per group, one row a chain, rows held as seen), so
    # the rows it can reach do not depend on the page size and `next` counts what is left exactly
    paging = bool(exclude) or _typed is not None
    if context is not None and not isinstance(context, str):
        raise BadRequest("context must be text (the previous ask's q)")
    if context and len(context) > 300:
        raise BadRequest("context is longer than 300 characters")
    # ---- the graph, read once for the widest circle this ask may use
    radii = [caller_radius] if caller_radius else [DEFAULT_RADIUS_M, *WIDEN_M]
    country = country_for(lat, lon, tz_name)
    # (review of #64) a point whose map was never loaded gets it from the local extract first (no network, bounded:
    # venues.ensure_local), so chain offers at the branches around a consumer answer in any US city
    outside = not _scope.in_us(lat, lon)          # (2026-11-27) US only: no map load abroad, and the answer says so
    town = _town.ASKED.get()
    mapped = {} if outside else _ask_map(lat, lon, min(radii[-1], town["load_m"]) if town else radii[-1])
    # (review of #76) a point abroad gets no rows at all, not the US venues within the widest circle: an ask in Ciudad
    # Juarez answered with El Paso rows under a hint saying no deals are served there
    venues_all, deals_all = ([], []) if outside else \
        read_graph(lat, lon, min(radii[-1], town["load_m"]) if town else radii[-1], country=country, fresh=bool(mapped.get("tiles")))
    if town:
        venues_all, deals_all = _town.rows(town, lat, lon, country, venues_all, deals_all)
        if directory.ON.get():                               # (town.rows adds rows from the store)
            venues_all, deals_all = directory.rows(venues_all, deals_all)
    con = store.connect()

    # ---- venues and chains the ask rules out by name ("cheeseburger not mcdonalds"), then a follow-up's reading
    bks = sorted({v["brand_key"] for v in venues_all if v.get("brand_key")}) if (q_text and q_text.strip()) or _not_venue else []
    names = {r["brand_key"]: r["name"] for r in con.execute(
        f"SELECT brand_key, name FROM brands WHERE brand_key IN ({','.join('?' * len(bks))})", bks)} if bks else {}
    not_venue = {"names": [], "venues": set(), "brands": set(), "said": [], "none_here": []}

    def peel(text):
        # (2026-12-04) every venue or chain ruled out by name comes out of the words before anything is read from them
        while text:
            got_neg = venue_negation(text, venues_all, names)
            if not got_neg:
                break
            text, nv = got_neg
            not_venue["said"].append(nv["said"])
            not_venue["names" if nv["venues"] or nv["brand"] else "none_here"].append(nv["name"])
            not_venue["venues"] |= nv["venues"]
            if nv["brand"]:
                not_venue["brands"].add(nv["brand"])
        return text

    if _typed:                                     # a typed query rules places out by id, not by name
        not_venue["venues"] |= set((_typed.get("exclude") or {}).get("venue") or ())
        not_venue["brands"] |= set((_typed.get("exclude") or {}).get("brand") or ())
    for said_before in _not_venue or ():           # (the place moved: the names said before, read against this map)
        peel(f"not {said_before}")
    follow = _follow
    if _moved is None and q_text and q_text.strip():
        q0, q_text = q_text, peel(q_text)
        if follow is None and context and context.strip() and not q_text.strip() and not_venue["said"]:
            # a follow-up that only rules a place out ("not taco bell" after "tacos"): the previous ask, minus it
            # (read before intent.follow_up, which knows no venue names and took "not taco" for the dish)
            q_text = peel(context)
            follow = {"follow_up": "refine", "from": context, "read_as": f"{context} {q0}".strip(), "carried": [], "note": None,
                      "_prev": _intent.parse(q_text, ref), "_cur": _intent.parse("", ref), "_core": ""}
            context = None
    if follow is None and context and context.strip() and q_text and q_text.strip():
        # (2026-12-04) a follow-up: q is read as the turn after `context` (rules only: intent.follow_up)
        got = _intent.follow_up(q_text, context, ref)
        if got:
            q_text, follow = got
            # what the caller sent outright wins over what the previous words said: `when=` over their day and
            # time, place= (label) over the place they named
            if asked is not None and "when" in follow["carried"]:
                follow["carried"].remove("when")
            if "place" in follow["carried"]:
                if label or _place_note:
                    follow["carried"].remove("place")
                else:
                    prev = follow["_prev"]
                    q_text = follow["read_as"] = f"{q_text} {prev['place_prep']} {prev['place']}".strip()
            if _moved is None:
                q_text = peel(q_text)                # (the previous words may rule a place out too)

    # ---- a place named in the words, then a venue's (or a chain's) name
    focus = None
    meant = None
    hint = None
    unknown = None
    words = None
    if q_text and q_text.strip():
        dishes = dish_runs(con) if _menu_items.on() else frozenset()
        focus = venue_focus(q_text, venues_all, deals_all, names, dishes, named=_named)
        if not focus and not _named and any(_everyday.describes(q_text, t) for t in _own_words(q_text, _name_tokens(q_text))):
            has = {(d.get("venue") or {}).get("venue_id") for d in deals_all}                  # "cheers happy hour": Cheers, too
            meant = venue_focus(q_text, [v for v in venues_all if v["venue_id"] in has], deals_all, names, dishes, named=True)
        if focus and set(_name_tokens(focus["phrase"])) <= _OUTING_WORDS | _NOT_CHAIN and \
                re.search(rf"\b{re.escape(focus['phrase'])} (?:chains?|restaurants)\b", q_text):
            focus = None                             # "independent restaurants" is a kind of place, not The Independent
        if _moved is None:
            # The caller's position is known, so words are a place only after an explicit "in / near / around X" (a
            # venue's name follows "at"; a bare name is a venue or nothing: "Joe's Shanghai" never moves the search).
            # Such a place is read BEFORE a venue name inside it ("pizza near Times Square" is not "The Times
            # Eatery"); only a nearby venue whose whole name is those words stays a venue. It is resolved by the same
            # policy as place= (place_in_words -> choose_place); one that cannot be pinned down is a hint, never a 400.
            p0 = _intent.parse(q_text, ref)
            words = p0.get("place") if p0.get("place_prep") in PLACE_PREPS else None
            if words and focus and _name_tokens(focus["name"]) == _name_tokens(words):
                words = None
        if words:
            spot, why = None, None
            try:
                spot = place_in_words(words, lat, lon, True)
            except BadRequest as e:
                alts = "; ".join(a["label"] for a in (e.extra.get("alternatives") or [])[:3] if a.get("label"))
                why = (f"The place lookup did not answer, so '{_clean(words, 40)}' could not be placed" if
                       e.extra.get("error") == "place_lookup_unavailable" else
                       f"'{_clean(words, 40)}' could be more than one place" + (f" ({alts})" if alts else "")) \
                    + "; this is for your position. Send place= to choose one."
            if spot:
                rest = _intent.strip_phrase(re.sub(r"\b(?:near|around|close to|next to|outside|in)\s+(?=" + re.escape(words) + ")", "", q_text, flags=re.I), words)
                if store.haversine_m(lat, lon, spot["lat"], spot["lon"]) > 300:
                    note = {"text": words, "alternatives": spot["alternatives"]} if spot.get("alternatives") else None
                    return search(spot["lat"], spot["lon"], when=when, intent=rest, radius_m=radius_m, limit=limit, exclude=exclude,
                                  client=client, wait_s=wait_s, label=spot["label"], discover=discover, strict_when=strict_when,
                                  fields=fields, everyday=everyday, _now=_now, _moved={"lat": round(lat, 5), "lon": round(lon, 5), "words": words},
                                  _place_note=note, _follow=follow, _not_venue=tuple(not_venue["said"]), _for=_for)
                q_text, focus = rest, None           # the place is where the caller already is: the rest is the ask
            elif not focus:
                hint = why or f"'{_clean(words, 40)}' was not found as a place near here, so this is for your position."
            else:
                words = None                         # not a place: the venue's name it is
        if focus:
            q_text = _intent.strip_phrase(_fold(q_text), focus["phrase"])
            if re.fullmatch(r"\s*the\s*", q_text, re.I):
                q_text = ""
    if _typed is not None:
        from . import query as _query
        parsed = _query.to_intent(_typed, ref)       # the typed query's facets, as the parser would have read them
    elif isinstance(intent, dict):
        parsed = intent
    else:
        parsed = _intent.parse(q_text or "", ref)
        if follow:
            prev, cur = follow["_prev"], follow["_cur"]
            if follow["follow_up"] == "cheaper":
                # (2026-12-04) "cheaper": the previous ask, below the price of its first answer. No session holds
                # that answer, so the previous ask is run once more here (rules only, the same store, the same
                # clock) to learn it; with no price on that row, value weighs more instead (intent `cheap`)
                cap = lead = None
                try:
                    base = search(lat, lon, when=when, intent=follow["from"], radius_m=radius_m, limit=limit, label=label,
                                  strict_when=strict_when, fields="full", everyday=everyday, _now=_now, _probe=True)
                    lead = next(iter(base.get("deals") or []), None)
                    cap = lead_price(lead, parsed) if lead else None
                except BadRequest:
                    pass
                if cap is not None and (parsed.get("max_price") is None or cap <= parsed["max_price"]):
                    parsed.update(max_price=cap, max_price_strict=True)
                    follow["note"] = (f"cheaper than the first answer (${cap:g} at {_clean((lead.get('venue') or {}).get('name'), 40)}): "
                                      f"under ${cap:g}")
                else:
                    parsed["cheap"] = True
                    follow["note"] = ("the previous ask names no item, or its first answer is empty or states no price "
                                      "for it, so nothing is capped: value weighs more in the order; say 'under $N' to "
                                      "cap the price")
            elif follow["follow_up"] == "refine":
                # the previous ask with q's condition added: where both state a time or a price, q's wins
                core = follow.get("_core") or ""
                if cur.get("when") is not None:
                    w = cur["when"]
                    if prev.get("when") is not None and _intent._clock_time(core.lower()) is None \
                            and not _intent._FOLLOW_NOW.search(core) and cur.get("daypart_source") != "text":
                        w = w.replace(hour=prev["when"].hour, minute=prev["when"].minute)   # "make it saturday": same hour
                    parsed.update(when=w, when_source=cur["when_source"], about_now=False, span=cur.get("span"))
                elif _intent._FOLLOW_NOW.search(core) or _intent._WEEKDAY_RX.search(core):
                    # "now", "today", or a day that is today: q's moment wins, and it is now
                    parsed.update(when=None, when_source="now", about_now=True, span=None)
                if cur.get("max_price") is not None:
                    parsed.update(max_price=cur["max_price"], max_price_strict=cur["max_price_strict"])
                if parsed.get("daypart_source") == "clock":
                    parsed["dayparts"] = [_intent.daypart_at(parsed.get("when") or ref)]
            elif "when" in follow["carried"] and parsed.get("when") is None:
                # a new thing (or "anything else") for the same moment: the previous ask's day and time carry over
                parsed.update(when=prev["when"], when_source=prev["when_source"], about_now=False, span=prev.get("span"))
                if parsed.get("daypart_source") == "clock":
                    parsed["dayparts"] = [_intent.daypart_at(prev["when"])]
    if q_text is not None and not focus and not words and _moved is None:
        if parsed.get("leftover") and len(parsed["leftover"]) >= 3:
            unknown = unknown_venue(q_text, parsed)
            if unknown:
                # the words are a name we do not know, not an ask: no filter is read out of them ("Cafe" is not coffee)
                unknown = _clean(unknown, 60)
                parsed = _intent.parse("", ref)
                hint = (f"No venue called '{unknown}' is known near here, so these are the deals around your position. "
                        "To search somewhere else, say 'near <place>' or send place=.")
            elif said_chain := chain_said(q_text, parsed):
                parsed = {**parsed, "chain": said_chain, "leftover": ""}
            elif not all(_everyday.describes(q_text, t) for t in _name_tokens(parsed["leftover"])):
                hint = (f"'{_clean(parsed['leftover'], 40)}' was not recognised as a venue near here, so this is for "
                        "your position. To search somewhere else, say 'near <place>' or send place=.")
    if _for:                                         # group, group_size, family sent beside words (GET /v2/deals)
        parsed = _who.apply(dict(parsed), **_for)
    w_q = parsed.get("when")
    if w_q is not None and parsed.get("when_source") == "text" and not now - WHEN_PAST <= w_q <= now + WHEN_FUTURE:
        # a day in the words beyond what deals are known for ("nye drinks" in November): said, and answered for now
        hint = (f"The words point at {w_q.strftime('%a %b')} {w_q.day}, more than {WHEN_FUTURE.days} days away; deals are "
                "only known for about now, so this is for now." + (f" {hint}" if hint else ""))
        parsed = {**parsed, "when": None, "when_source": "now", "about_now": True, "span": None}
    said = [f"'{_clean(a, 24)}' as '{b}'" for a, b in (parsed.get("read_as") or [])[:3]]
    ex = parsed.get("exclude") or {}
    left_out = [*ex.get("items", []), *ex.get("cuisines", []), *(("bars" if c == "drinks" else c) for c in ex.get("categories", []))]
    left_out += not_venue["names"] + [f"{n} (none near here)" for n in not_venue["none_here"]]
    if said or left_out:
        bit = " ".join(x for x in ((f"Read {', '.join(said)}." if said else ""),
                                   (f"Leaving out {', '.join(left_out)}." if left_out else "")) if x)
        hint = f"{bit} {hint}" if hint else bit
    # (review of #74) coverage is about the place, never the words: its deal pages are read off the circle's deals
    # before an ask's exclusions ("not pizza" changed the deal-page count and which sites counted as "other")
    deals_cov = deals_all
    if ex:
        # "not pizza", "anything but sushi", "no bars": the excluded deals are never ranked (rank.excluded_by)
        keep = lambda ds: [d for d in ds if not _rank.excluded_by(d, ex)]  # noqa: E731
        deals_all = keep(deals_all)
    else:
        keep = lambda ds: ds  # noqa: E731
    if not_venue["venues"] or not_venue["brands"]:
        # no row of the place the ask ruled out, wherever rows are read from (the circle, the far ring, alternatives)
        keep_w, gone_v, gone_b = keep, not_venue["venues"], not_venue["brands"]
        keep = lambda ds: [d for d in keep_w(ds) if (d.get("venue") or {}).get("venue_id") not in gone_v  # noqa: E731
                           and not gone_b & {d.get("brand_key"), (d.get("venue") or {}).get("brand_key")}]
        deals_all = keep(deals_all)
    if _typed and (any(_typed.get(k) for k in ("venue", "brand", "tier", "trust", "venue_kind", "avoid"))
                   or (_typed.get("exclude") or {}).get("offers")):
        # a typed query's own filters (step 3): only these venues or chains, only these serving tiers or trust kinds.
        # Before ranking, wherever rows are read from, so pages, totals and `next` are of the filtered set. A chain
        # offer has no serving tier: a tier filter leaves it out
        keep_t, tv, tb = keep, set(_typed.get("venue") or ()), set(_typed.get("brand") or ())
        tt, tr = set(_typed.get("tier") or ()), set(_typed.get("trust") or ())
        t_off = [i for i in (_typed.get("exclude") or {}).get("offers") or () if i in ontology.DISH]
        # (2026-12-08, plan PR 13) deals_near's place kind, chain or local, and conditions to avoid
        t_kind = {a for k in _typed.get("venue_kind") or () for a in _query.VENUE_KINDS[k]}
        t_gates = {g for k in _typed.get("avoid") or () for g in _query.AVOID[k][0]}
        t_conds = {c for k in _typed.get("avoid") or () for c in _query.AVOID[k][1]}

        def _typed_ok(d: dict) -> bool:
            v = d.get("venue") or {}
            if (tv or tb) and not (v.get("venue_id") in tv or tb & {d.get("brand_key"), v.get("brand_key")}):
                return False
            if t_kind and str(v.get("amenity") or "") not in t_kind:
                return False
            if t_gates and t_gates & set((d.get("tags") or {}).get("gate") or ()):
                return False
            if t_gates & {"code"} and d.get("code"):
                return False
            if "pickup_only" in t_gates and d.get("channel") in ("pickup", "delivery", "online"):
                return False
            if t_conds:
                conds = d.get("chain_conditions") if "offer" in d else _conditions.for_row(d)
                if t_conds & {str(c.get("kind")) for c in conds or () if isinstance(c, dict)}:
                    return False
            if tt and d.get("serve_tier") not in tt:
                return False
            if t_off and any(_rank.dish_fit(d, i) for i in t_off):
                return False                         # exclude.offers: no row that offers the dish at all
            return not tr or _rank.trust_kind(d) in tr
        if tb:
            parsed = {**parsed, "named_chain": True}         # (rank.find_item_reject)
        keep = lambda ds: [d for d in keep_t(ds) if _typed_ok(d)]  # noqa: E731
        deals_all = keep(deals_all)
    if (_asked := _free_from.ASK.get()) and (_asked["free"] or _asked["unread"]):     # "dairy free": no row that names cheese
        keep_f = keep
        keep = lambda ds: [d for d in keep_f(ds) if not _free_from.names_it(d)]  # noqa: E731
        deals_all = keep(deals_all)
    if parsed.get("group_size"):                     # offers whose own terms exclude that many people
        keep_p = keep
        keep = lambda ds: [d for d in keep_p(ds) if _who.seats(d, parsed["group_size"])]  # noqa: E731
        deals_all = keep(deals_all)
    if want := parsed.get("chain"):
        keep_c = keep
        keep = lambda ds: [d for d in keep_c(ds) if (_rank.is_chain_offer(d) or bool(_rank.branch_of(d.get("venue") or {})))  # noqa: E731
                           == (want == "chain")]
        deals_all = keep(deals_all)
    if no_everyday:
        # (2026-11-29, owner decision) `everyday=exclude` leaves out every everyday row (standing prices)
        keep0 = keep
        keep = lambda ds: [d for d in keep0(ds) if not everyday_row(d)]  # noqa: E731
        deals_all = keep(deals_all)
    # (2026-12-07, owner decision 2; atlas/menu_prices.py) a plain menu price is not a deal: it is never ranked among
    # the deals (nor offered as an alternative, a farther row or a far-ring answer: `keep` leaves it out wherever rows
    # are read from), and is listed apart under `menu_prices`, after the deals. Coverage still counts it (deals_cov)
    menu_all: list[dict] = []
    menu_own: list[dict] = []
    if _menu_items.on():                             # (2026-12-23, atlas/menu_items.py) pilot
        try:
            menu_own = keep(_menu_items.rows_near(con, venues_all, parsed, now))
            if directory.ON.get():
                menu_own = directory.rows([], menu_own)[1]
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            menu_own = []
    if _menu.on():
        # (copies: the graph's rows are shared by the cache and never mutated)
        menu_all = [{**d, "menu_kind": k} for d in deals_all for k in [_menu.row_kind(d)] if k]
        if menu_all:
            deals_all = [d for d in deals_all if not _menu.row_kind(d)]
            keep_m = keep
            keep = lambda ds: [d for d in keep_m(ds) if not _menu.row_kind(d)]  # noqa: E731
        menu_all += menu_own
    if _fit.event_rule_on() and not _fit.activity_ask(parsed) and not focus:
        # (2026-12-21; 2026-12-22 for every ask, services too; atlas/answer_fit.py) free entry, free pool, a massage, a
        # hotel rate: nothing to eat or drink, wherever rows are read from. An ask that names such a thing and a named
        # place keep them
        keep_e = keep
        keep = lambda ds: [d for d in keep_e(ds) if not _fit.not_food(d)]  # noqa: E731
        deals_all = keep(deals_all)
    intent = {**parsed, "span": None} if asked is not None else parsed      # (`when=` is a moment, whatever the words say)
    # "what, near me" (an item, a meal, food, a way of ordering) is find mode: grouped, filled to 15 (rank.rank_find);
    # everything else, and an ask that names a venue, is the best deal right now (rank.rank_all)
    find = _rank.find_mode(intent) and not focus
    if limit is None:
        limit = FIND_LIMIT if find else DEFAULT_LIMIT
    at = intent.get("when") or ref                   # the moment the answer is for (a time in the words can move it)
    if at.tzinfo is None:
        at = at.replace(tzinfo=tz)

    # ---- novelty: places already shown
    ex8 = {x[:8] for x in exclude}
    ex_venues, ex_brands, seen_places = set(), set(), {}
    seen = _seen(client)
    for d in deals_all:
        did = d["deal_id"]
        v = d.get("venue") or {}
        bk = d.get("brand_key") or v.get("brand_key")
        if ex8 and did[:8] in ex8 and _typed is None:
            # (not for a typed query: it wants a shown venue's and chain's other rows too, not different places)
            ex_venues.add(v.get("venue_id"))
            if bk:
                ex_brands.add(bk)
        if did in seen:
            f = 0.5 + 0.5 * _rank.novelty_factor(seen[did], now)
            for k in (v.get("venue_id"), bk):
                if k:
                    seen_places[k] = min(seen_places.get(k, 1.0), f)

    # ---- rank once per circle; widen at most once, and only when the caller set no radius
    ctx = {"now": at, "ref_now": now, "intent": intent, "exclude": exclude, "seen": seen, "exclude_venues": ex_venues,
           "exclude_brands": ex_brands, "seen_places": seen_places, "paging": paging, "row_memo": {},
           "when_asked": asked is not None,          # rank.names_a_time
           "far_ok": bool(focus) or FAR_OK.get(),    # rank.near_first
           "focus": {"venues": focus["venues"], "brand": focus["brand"]} if focus else None,
           # (2026-12-20, rank.chain_room) the area's local supply: local deals known in the widest circle searched,
           # whatever they are for. Under rank.CHAIN_FILL_LOCALS the area is sparse and chain rows fill the first page
           "area_locals": _rank._local_count(_within(deals_all, radii[-1]))}
    radius = radii[0]
    near_m = None
    widened = False
    other_r: list[dict] = []
    if find:
        # find mode (round 8): one ranking over the widest circle; every row within near_m (1.2 km where the map is
        # dense, else the normal 1.6 km circle) comes first, in every group, and rows beyond it are a trailing
        # `farther` group used only to reach 15. No widening: the near circle is never mixed with the far ring.
        radius = radii[-1]
        dense = sum(1 for v in venues_all if (v.get("distance_m") or 0) <= _rank.FIND_NEAR_M) >= _rank.FIND_DENSE_VENUES
        near_m = min(radius, _rank.FIND_NEAR_M if dense else DEFAULT_RADIUS_M)
        ctx["reach_m"] = _rank.reach_m(_within(deals_all, radius), near_m, min(MAX_RADIUS_M, radius))
        extra = name_price_rows(venues_all, deals_all, intent) if not paging and _typed is None else []
        if directory.ON.get():
            extra = directory.rows([], extra)[1]
        res = _rank.rank_find(_within(deals_all + extra, radius), {**ctx, "near_m": near_m})
        if intent.get("items"):
            # (2026-12-04, strict item relevance; owner: "If they want cheeseburgers, it shouldn't be showing anything
            # besides cheeseburgers") an item ask's `deals` hold only offers on the item. Another food deal at a place
            # that serves it (find group `venue_match`: Le Burger's lunch special for "cheeseburger") is not one: it
            # is served apart, labelled, under `nearby_other`, and is in no page, group count or `next`. A cuisine
            # ask keeps the group (a deal at a Mexican place is a Mexican deal).
            # A row whose own words name the item stays: its link was only withheld because the words are the
            # venue's name ("$2 tacos" at a place called Tacos).
            ids = frozenset(x for a in intent["items"] if a in ontology.DISH for x in ontology.reach(a))
            rxs = [r for a in intent["items"] if a not in ontology.DISH for r in [_intent.pattern_for(a)] if r is not None]

            def says_it(d: dict) -> bool:
                text = " ".join([str(d.get("title") or "")] + [str(i.get("name") or "") for i in _rank._jlist(d.get("items"))
                                                              if isinstance(i, dict)])
                return any(sp[2] & ids for sp in ontology.dish_spans(text)) or any(rx.search(text) for rx in rxs)
            # (`venue_fit`: such a row with a condition sits in `gated`, beyond near_m nowhere)
            other_r = [d for d in res["deals"] if d.get("venue_fit") and not says_it(d)]
            if other_r:
                gone = {d["deal_id"] for d in other_r}
                res["deals"] = [d for d in res["deals"] if d["deal_id"] not in gone]
                gt = dict(res.get("group_totals") or {})
                for g in {d.get("group") for d in other_r}:
                    left = int(gt.pop(g, 0) or 0) - sum(1 for d in other_r if d.get("group") == g)
                    if left > 0:
                        gt[g] = left
                res["group_totals"] = gt
                for k in ("matched_total", "total"):
                    res[k] = max(0, int(res.get(k) or 0) - len(other_r))
    else:
        res = _rank.rank_all(_within(deals_all, radius), ctx)
    # (2026-11-18) best mode widens on what fits the asked moment: two Monday rows in 1.6 km no longer hid The
    # Gregory's house wine, on then at 1.7 km, from "half price wine" on a Sunday at 5:30pm
    on_time = lambda r: sum(1 for d in r["deals"] + r["chains"] if d.get("intent_matched")  # noqa: E731
                            and d.get("at_status") in ("on_now", "starts_soon"))
    n_first = on_time(res)
    if find:
        pass
    elif len(radii) > 1 and n_first < min(MIN_RESULTS, limit) and not paging:
        wide = _rank.rank_all(_within(deals_all, radii[1]), ctx)
        if on_time(wide) > n_first or (not n_first and len(wide["deals"]) + len(wide["chains"]) >
                                       len(res["deals"]) + len(res["chains"])):
            res, radius, widened = wide, radii[1], True
    if not find and not caller_radius and not paging and not outside and venues_all and \
            len(res["deals"]) + len(res["chains"]) < limit:
        # (2026-12-15, NYC wedge eval) a page that is not full at the widened circle: 20 of 120 first-ten slots were
        # empty at four outer-borough points (Cypress Hills 2 rows, St. George 4) while happy hours on then sat 2.5-3.2
        # km out. One more read, out to FILL_M (2 miles), only when the page is short
        fill_v, fill_d = read_graph(lat, lon, FILL_M, country=country)
        fill = _rank.rank_all(_within(keep(fill_d), FILL_M), ctx)
        if on_time(fill) > on_time(res):         # only for more rows on (or starting soon) at the asked time
            res, radius, widened, venues_all = fill, FILL_M, True, fill_v
    if not venues_all:
        radius = radii[-1]                           # nothing on the map in the widest circle looked at: say that one
    venues = [v for v in venues_all if (v.get("distance_m") or 0) <= radius]
    was = list(((_typed or {}).get("exclude") or {}).get("offers") or ())      # (said back in understood.query)
    if follow and follow["follow_up"] == "else" and follow["_prev"].get("items"):
        # "anything else?" after "sushi": no row on sushi at all (a negation alone keeps a row that also offers
        # another thing: Gosuke's salmon-roll happy hour came back under "Leaving out sushi")
        was = [i for i in follow["_prev"]["items"] if i in ontology.DISH]
        for k in ("deals", "chains", "also"):
            res[k] = [d for d in res.get(k) or [] if not any(_rank.dish_fit(d, i) for i in was)]
    res["deals"] = tier_lead(res["deals"])
    if not ctx["far_ok"]:
        res["deals"] = _rank.near_first(res["deals"])
    res["deals"] = sorted(res["deals"], key=lambda d: (d.get("venue") or {}).get("venue_id") in ROWS_LAST.get())
    ranked, chains_r, also = res["deals"][:limit], res["chains"], res["also"]
    if ranked and ((ranked[0].get("offer") or {}).get("status") == "uncertain"):
        # a chain offer the table holds as uncertain is served labelled and never leads: it follows the first row
        # that is not uncertain, or, with none, it is offered under `chains` rather than as the answer
        sure = next((i for i, d in enumerate(ranked) if (d.get("offer") or {}).get("status") != "uncertain"), None)
        ranked, chains_r = ((ranked[sure:sure + 1] + ranked[:sure] + ranked[sure + 1:], chains_r) if sure is not None
                            else ([], ranked + chains_r))
    party_alts = []
    aside = not paging and not focus and _typed is None      # (a typed query keeps every row that fits in its lists)
    if aside:
        ranked, chains_r, party_alts = party_out(ranked, chains_r)
    hh_alts = []
    if aside:
        # (2026-11-20, chain happy hours) a chain happy hour whose page states no hours for every location ("times
        # vary by location") is no answer to "happy hour now": it is offered among the alternatives, labelled
        # (review of PR #52) one whose page names days the asked day is not among is not offered at all
        hh_alts = sorted((d for d in ranked + chains_r + also + (res.get("hh_vary") or []) if d.get("hh_alt") and d.get("at_status") != "other_day"),
                         key=lambda d: (d.get("venue") or {}).get("distance_m") or 0)     # nearest branch first
        if any(d.get("hh_alt") for d in ranked + chains_r + also):
            ranked, chains_r, also = ([d for d in xs if not d.get("hh_alt")] for xs in (ranked, chains_r, also))
    moved, say_rows, find_moved = [], None, []
    lead_other = not find and ((ranked or chains_r or [{}])[0]).get("at_status") == "other_day"
    if aside and (not answer_fits(find, ranked, chains_r) or lead_other):
        # (2026-11-19, seed-5 truth check) nothing answers the ask at the asked time: another day's rows are not the
        # answer and never lead it (BrewDog's Wednesday wings led a Monday dinner ask). They come back below as
        # labelled alternatives ("not on then: ..., next Wed", `next_on`).
        if not find:
            # (review of #31) best mode (drinks asks) too, so `deals[0]` is never another day's row for an agent. Its
            # rows move to `alternatives` as they are (not re-picked: a search still running keeps them), and `say`
            # keeps its "Coming up:" wording, read from the rows as they were
            say_rows = (ranked, chains_r)
            moved = [d for d in ranked + chains_r if d.get("at_status") == "other_day"][:ALT_MAX]
            chains_r = [d for d in chains_r if d.get("at_status") != "other_day"]
        else:
            # (review of PR #52) find mode too: a chain offer on another day is no answer to the ask at its time.
            # Before the `_pk` fix such rows (every chain offer with stated days) were dropped silently; after it,
            # Chipotle's Wed Nov 25 BOGO led a Friday "tacos" ask. They become labelled `next_on` alternatives
            find_moved = [d for d in chains_r if d.get("at_status") == "other_day"][:ALT_MAX]
            chains_r = [d for d in chains_r if d.get("at_status") != "other_day"]
        ranked = [d for d in ranked if d.get("at_status") != "other_day"]
        if find and len(res["deals"]) > limit:
            # (2026-12-04, review of step 3) the page was cut to `limit` before those rows left it: what follows
            # them comes up. With menu prices last, "coffee" at limit=3 was three other-day rows, all set aside, and
            # an empty `deals` where the menu price used to be
            have = {d["deal_id"] for d in res["deals"][:limit]}
            ranked += [d for d in res["deals"][limit:] if d["deal_id"] not in have and d.get("at_status") != "other_day"
                       and not d.get("hh_alt")][:limit - len(ranked)]
    # (2026-12-22) something is on: another day's deals are not rows of the answer (rank: `other_day`). They are offered
    # beside it as labelled `next_on` alternatives, one a place, and the rest on the next page
    beside = [] if not aside or moved or find_moved else \
        [d for d in res.get("other_day") or [] if d.get("at_status") == "other_day" and not d.get("chain")][:ALT_MAX]
    near_alts = []
    if not paging and not focus and intent.get("deal_types"):
        # (2026-11-20, blind s8 test) an everyday price that is not the asked kind of deal is no answer to it: Hooters'
        # $8 drink of the month led "two for one drinks". It goes to `alternatives`, labelled "not 2-for-1", as a deal
        # on another dish does. A real deal of another kind stays a labelled answer (the kind is a preference: The
        # Gregory's $7 happy-hour wine for "half price wine", review of #26)
        off = lambda d: bool(d.get("dtype_note") and d.get("standing"))  # noqa: E731
        near_alts = [d for d in ranked + chains_r if off(d)]
        ranked, chains_r = [d for d in ranked if not off(d)], [d for d in chains_r if not off(d)]
    if not paging and not answer_fits(find, ranked, chains_r):
        # (2026-11-20, blind s8 test) nothing answers the ask: a deal on another dish ("a chicken deal, not wing") is
        # not served as though it did (McDonald's nuggets meal for "wings", churros for "breakfast tacos"): it moves
        # to `alternatives`, labelled as what it is, and `say` says plainly that nothing fits
        near_alts += [d for d in also if d.get("near_miss")]
        also = [d for d in also if not d.get("near_miss")]
    exhausted = paging and not ranked and not chains_r
    if exhausted:
        also = []
    # deals this client saw within the day that are still on and strong, when the page itself is all new to them:
    # one or two of them, apart from `deals`, so a favourite is not lost and the list is still new
    again_r = []
    if client and not paging and not focus and not find:
        on_page = {d["deal_id"] for d in ranked}
        again_r = [x for x in res["deals"][limit:] if x.get("rank_tier") == _rank.TIER_SHOWN and x.get("shown_before")
                   and x["deal_id"] not in on_page and x["why"]["value"] >= AGAIN_MIN_VALUE and x.get("at_status") == "on_now"
                   and x.get("certainty") == "stated" and not x.get("chain")][:AGAIN_MAX]
    # what a `next` call would still return: matched deals not on this page or in `chains`
    remaining = max(0, int(res.get("matched_total") or 0) - len(ranked) - len(chains_r))
    farther_raw = None
    far_deals = None
    thin = len(ranked) + len(chains_r) < MIN_RESULTS
    if find:
        # find mode already serves the 1.2-2.5 km ring as `farther`: the one line from beyond 2.5 km is for an answer
        # with nothing of the asked thing in it at all (round 8; it costs a second, wider graph read)
        thin = not any(d.get("group") in (*_rank.FIND_NEAR_GROUPS, "farther") for d in ranked)
    if not caller_radius and not paging and thin and not focus:
        try:                                         # one honest line about what is beyond a 30 minute walk
            far_deals = keep(read_graph(lat, lon, FARTHER_M, country=country)[1])
            far = _rank.rank_all([d for d in far_deals if (d["venue"].get("distance_m") or 0) > radius],
                                 {**ctx, "intent": {**intent, "mode": "best"}})
            farther_raw = next((x for x in far["deals"] if not x.get("chain") and x["why"]["value"] >= _rank.REAL_DEAL_VALUE
                                and x.get("terms") and x.get("certainty") == "stated"
                                and x["rank_tier"] in (_rank.TIER_NOW, _rank.TIER_LATER, _rank.TIER_OTHER_DAY)), None)
        except Exception:  # noqa: BLE001
            farther_raw = None

    # ---- coverage as served: from the venue websites read in the circle (site_reads), never the words of the ask.
    # Read from the store only: nothing is searched or queued for an ask (2026-11-24)
    reads, fresh_parts = None, None
    status = "partial"
    cov: dict = {"searched_at": None}
    mstate = map_state(lat, lon, radius) if not venues else "loaded"
    if mstate == "empty":
        status = "no_venues"                         # the map is loaded here and there is nothing on it (the sea, ice)
    if status != "no_venues":
        # (2026-11-23) an onboarded city is read site by site: the venue sites read here say whether it was searched.
        # (review of #74) local deals only: a chain branch's own row (its venue has a brand_key) is the chain cycle's,
        # as site_reads leaves its site out; counted, it made the note's "pages behind the 363 local deals" disagree
        # with coverage.local_deals (263) at the same NYC point
        local_here = [d for d in _within(deals_cov, radius) if d.get("scope") == "venue"
                      and not (d.get("venue") or {}).get("brand_key")]
        try:
            reads = site_reads(lat, lon, venues, {d.get("venue_id") for d in local_here})
        except Exception:  # noqa: BLE001 - coverage wording only: the area reads as not checked
            reads = None
        if reads and reads["searched"]:
            # (2026-11-26) fresh / stale by its two parts (freshness): the deal pages' reads, the other sites' screens
            status, fresh_parts = freshness(reads, deal_pages(local_here))
            cov = {"searched_at": reads["searched_at"], "read_derived": True}
    note = None
    if status == "no_venues":
        pass
    elif cov.get("read_derived"):
        note = _reads_note(reads, f"{round(radius / 1000, 1):g} km", tz, fresh_parts)
    else:
        # (2026-11-24) no venue website here was read (no `jobs onboard` covers it), or under half of them: said as
        # such, never as a search under way; chain offers at branches on the map and farther rows still answer
        note = NO_MAP_NOTE if mstate == "unknown" else UNREAD_NOTE
        if reads and reads["read"]:                  # (2026-12-22) some were: how many, not "have not been checked"
            note = PART_READ_NOTE.format(read=reads["read"], sites=reads["sites"], km=f"{round(radius / 1000, 1):g} km")
    # `pending` stays in the answer for callers: always 0 (nothing is queued for an ask since 2026-11-24)
    coverage = {"status": status, "searched_at": cov.get("searched_at"), "pending": 0}
    if mstate == "unknown":
        coverage["map"] = "not_loaded"               # (2026-11-27) no venue here and the map is not loaded either
    elif venues and _map_missing(lat, lon, radius):
        coverage["map"] = "partial"                  # (review of #83) venues here, but part of the circle's map is not
    if reads:
        # what was read here: independent venues' own websites in the circle, how many were read, the newest read
        coverage["sites"] = {"with_website": reads["sites"], "read": reads["read"],
                             **({"last_read": reads["last_read"][:10]} if reads.get("last_read") else {})}
        if reads.get("area"):
            coverage["area"] = reads["area"]          # the onboarded city this point lies in
        if cov.get("read_derived"):
            coverage["basis"] = "site_reads"          # searched site by site (onboarding / the morning refresh)
    if fresh_parts:
        coverage["freshness"] = _freshness_out(fresh_parts, tz, full)
    local_any = res.get("local_any", 0)
    local_known = int(res.get("local_known") or 0)
    is_chain = lambda d: bool(d.get("chain") or d.get("chain_venue"))  # noqa: E731
    if (ranked or chains_r) and all(is_chain(d) for d in ranked) and not focus and parsed.get("chain") != "chain":
        # no local deal in THIS answer: every row served is a chain's (a national offer or a deal at a branch). One
        # machine field for it, set whenever `say` reads "No local deals found here yet" / "None of the N local
        # deals known here ..." (round 5: null in 21 such answers, because local deals for another day had matched)
        coverage["only_chains"] = True
        coverage["no_local"] = "none_known" if not local_known else "none_fit"   # none known here | none fits this ask
    # how much is known here, so "fresh" is never read as "fully understood": venues on the map in the circle and
    # local (non-chain) deals known for them, whatever the ask
    coverage["venues"] = len(venues)
    coverage["local_deals"] = local_known
    if status in ("fresh", "stale") and venues and not local_known and parsed.get("chain") != "chain" and (reads or {}).get("sites", 1):
        # (2026-11-26) after what was read: every fresh / stale note now says what was read, so this is added to it
        # (not where no venue lists a website: that note already says offers posted only in-store are not known)
        note = (note + " " if note else "") + "No local deals have been found here yet. " + NOT_PROOF
    if note:
        coverage["note"] = note
    # ---- (2026-11-30, atlas/venue_state.py) every venue in the circle has a dated, honest state, derived from the
    # store at ask time (no fetch, no model call). coverage.venue_states counts them; `nearby_venues` lists the nearest
    # with their state, so a calling agent can say what is known of each. ATLAS_VENUE_STATES=0: answers as before.
    VS = _mod("venue_state")
    vs_on = VS is not None and VS.enabled()
    vstate = None
    if VS is not None and not outside and venues and (vs_on or VS.demand_enabled()):
        try:
            vstate = VS.states(venues, _within(deals_cov, radius), con)
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            vstate = None
    if vstate is not None and not _probe:
        # (2026-12-14, atlas/ask_read.py) the venues of the circle whose site is due a read, noted for this ask (only
        # when the ask opened read on ask: a serving process with ATLAS_ASK_READ on); queued when the answer is built
        try:
            from . import ask_read as _AR
            _AR.collect(venues, vstate, focus["venues"] if focus and not focus.get("brand") else ())
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            pass
    vcounts = VS.counts(vstate) if vstate is not None else None
    if vs_on and vcounts is not None:
        coverage["venue_states"] = {k: n for k, n in vcounts.items() if n}     # a state not listed: none here
    if vcounts and vcounts.get("not_yet_checked") and not paging and not _probe and VS.demand_enabled() and not directory.ON.get():
        # the demand log: this area has venue sites nobody has read, and someone asked here (a coarse grid square,
        # the kind of ask in a closed vocabulary; no words, no client, no IP). Store only: nothing is fetched for it
        try:
            day = datetime.now(timezone.utc).date().isoformat()
            if VS.prune_due(day):
                _enqueue_write(*VS.prune_sql(day))
            _enqueue_write(VS.DEMAND_SQL, VS.demand_rows(lat, lon, intent, vcounts["not_yet_checked"], day))
        except Exception:  # noqa: BLE001 - best effort, as the request log
            pass

    # ---- places of the asked kind with no known deal (find mode, an item ask, thin): never deals, never in `deals`
    places = []
    if find and not paging and not exhausted and (intent.get("items") or intent.get("cuisines")):
        try:
            # (a venue the ask ruled out by name is no place to suggest either; coverage still counts it)
            places = find_places([v for v in venues_all if v["venue_id"] not in not_venue["venues"]]
                                 if not_venue["venues"] else venues_all, res["deals"] + other_r, intent, at, near_m or radius,
                                 # (a place with a plain menu price has a known price: never "no deal known")
                                 {(d.get("venue") or {}).get("venue_id") for d in deals_all + menu_all}
                                 | {chain_name_key((d.get("venue") or {}).get("name")) for d in deals_all + menu_all})
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            places = []

    # ---- (review of #23) nothing fits the exact ask: the nearest honest alternatives, labelled as such
    alts = []
    unused = find and not remaining and len(ranked) + len(chains_r) < NEEDED.get()
    if not paging and not focus and not exhausted and not unknown and status != "no_venues" and not unused \
            and not answer_fits(find, ranked, chains_r):
        try:
            if far_deals is None and not caller_radius:
                far_deals = keep(read_graph(lat, lon, FARTHER_M, country=country)[1])
            used = {(d.get("venue") or {}).get("venue_id") for d in ranked + chains_r + ([farther_raw] if farther_raw else [])}
            alts = alternatives(_within(deals_all, radius), far_deals, ctx, intent, at, now, find, near_m, radius, used,
                                n_max=max(1, ALT_MAX - len(ranked)))
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            alts = []
    if moved:   # best mode: another day's rows first among the alternatives, labelled as next_on (see above)
        mv = {d["deal_id"] for d in moved} | {(d.get("venue") or {}).get("venue_id") for d in moved} - {None}
        alts = [next_on_alt(d, intent, abs((at - now).total_seconds()) >= 60, near_m or radius) for d in moved] + \
            [a for a in alts if a["deal_id"] not in mv and (a.get("venue") or {}).get("venue_id") not in mv]
        alts = alts[:max(ALT_MAX, len(moved))]
    if find_moved:  # find mode: after the alternatives on then (see above)
        mv = {d["deal_id"] for d in find_moved} | {(d.get("venue") or {}).get("venue_id") for d in find_moved} - {None}
        keep_alts = [a for a in alts if a["deal_id"] not in mv and (a.get("venue") or {}).get("venue_id") not in mv]
        alts = (keep_alts[:ALT_MAX - 1] + [next_on_alt(d, intent, abs((at - now).total_seconds()) >= 60, near_m or radius)
                                          for d in find_moved])[:ALT_MAX]
    if party_alts:
        # (party_out) the asked thing sized for a group comes first among the alternatives: it is the closest one
        pa = {d["deal_id"] for d in party_alts}
        alts = [{**d, "alt": "for_group", "say_tag": "for a group",
                 "label": "for a group" + (f"; needs {d['needs']}" if d.get("needs") else "")} for d in party_alts] + \
            [a for a in alts if a["deal_id"] not in pa]
        alts = alts[:ALT_MAX]
    # (2026-12-22, owner: ten rows, filled with labelled chain deals) a happy-hour ask still short: other chain deals on
    # then, one a chain, after every row that fits, each saying what it is not. Never said to match (`say` leaves them out)
    filler: list[dict] = []
    if aside and not find and not exhausted and not unknown:
        filler = [{**d, "label": f"not a happy hour: a chain deal, {'on then' if (d.get('when') or {}).get('status') == 'on_then' else 'on now'}"}
                  for d in res.get("chain_other") or []][:max(0, min(limit, _rank.CHAIN_FILL_TO) - len(ranked) - len(chains_r))]
    # the slots the page still has: a full one gets no other-day and no hours-unknown alternatives (the next page lists them)
    room = max(0, min(limit, _rank.CHAIN_FILL_TO) - len(ranked) - len(chains_r) - len(filler))
    if hh_alts and room:
        ha = {d["deal_id"] for d in hh_alts}
        n_party = sum(1 for a in alts if a.get("alt") == "for_group")
        # its `when` says what is known: the days at most, never "likely on then" (the branch's hours are its own)
        hh_when = lambda d: {**(d.get("when") or {}), "minutes": None, "text": hh_when_text(d)}  # noqa: E731
        alts = alts[:n_party] + [{**d, "when": hh_when(d), "alt": "times_vary", "say_tag": "a chain happy hour", "label": d["hh_alt"]}
                                 for d in hh_alts[:HH_ALT_MAX]] + [a for a in alts[n_party:] if a["deal_id"] not in ha]
        alts = alts[:max(ALT_MAX, n_party) + min(len(hh_alts), HH_ALT_MAX)]   # (in addition: no other one gives way)
    # a happy hour with no hours that reached the alternatives another way (the farther ring, another day) says so too
    alts = [{**a, "when": {**(a.get("when") or {}), "minutes": None, "text": hh_when_text(a)},
             # (its hours at the branch are unknown: never "on then"; each part said once)
             "label": "; ".join(dict.fromkeys(x.strip() for x in "; ".join(
                 (re.sub(r",?\s*\bon then\b", "", a.get("label") or "").strip(" ,;"), a["hh_alt"])).split(";") if x.strip())),
             "say_tag": re.sub(r",?\s*\bon then\b", "", a.get("say_tag") or "").strip(" ,;") or "a chain happy hour"}
            if a.get("hh_alt") and a.get("alt") != "times_vary" else a for a in alts]
    have = {d["deal_id"] for d in alts} | {(d.get("venue") or {}).get("venue_id") for d in alts}
    miss = lambda d: d.get("note") or d.get("dtype_note") or "a deal on something else"  # noqa: E731
    alts += [{**d, "alt": "near_miss", "say_tag": miss(d), "label": miss(d) + (f"; needs {d['needs']}" if d.get("needs") else "")}
             for d in near_alts if d["deal_id"] not in have and (d.get("venue") or {}).get("venue_id") not in have
             ][:max(0, ALT_MAX - len(alts))]
    have = {d["deal_id"] for d in ranked + chains_r + alts} | \
        {(d.get("venue") or {}).get("venue_id") for d in ranked + chains_r + alts} - {None}
    beside = [d for d in beside if d["deal_id"] not in have and (d.get("venue") or {}).get("venue_id") not in have
              ][:max(0, ALT_MAX - len(alts))]
    alts += [next_on_alt(d, intent, abs((at - now).total_seconds()) >= 60, near_m or radius) for d in beside[:room]]

    # ---- (2026-11-23, challenger round 4) the far ring: nothing in the answer is on then, so a fitting offer that is
    # on then out to FARTHER_M is the answer, as a deal row whose distance (and drive) is said first. An answer with
    # any row of its own (on then, or another day's coming up) is never changed; a caller's radius is kept to
    ring: list[dict] = []
    if far_ring_enabled() and not paging and not focus and not exhausted and not unknown and not caller_radius \
            and _typed is None \
            and not ranked and not chains_r and not moved and not beside:
        try:
            if far_deals is None:
                far_deals = keep(read_graph(lat, lon, FARTHER_M, country=country)[1])
            ring = far_ring(far_deals, ctx, intent, find, radius)
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            ring = []
    if ring:
        filler = []
        rv = {d["deal_id"] for d in ring} | ({(d.get("venue") or {}).get("venue_id") for d in ring} - {None})
        alts = [a for a in alts if a["deal_id"] not in rv and (a.get("venue") or {}).get("venue_id") not in rv]
        farther_raw = None                           # (the one `farther` line would repeat the ring)
        ranked = [{**d, "label": far_label(d, tz_name, radius)} for d in ring]

    # ---- (2026-12-07, owner decision 2) plain menu prices of the asked thing, listed apart, after the deals
    menu_r: list[dict] = []
    if menu_all and not exclude and not exhausted and not unknown and status != "no_venues" and not no_everyday \
            and menu_ask(intent, find):
        try:
            menu_r = menu_rows(menu_all, ctx, near_m, radius)
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            menu_r = []

    # ---- shape
    # (2026-11-21) a row already said inside an earlier row (two offers from one sentence) is not said again
    ranked, chains_r, also, again_r, alts, menu_r = drop_folded([ranked, chains_r, also, again_r, alts, menu_r])
    _dup = {(d.get("venue") or {}).get("venue_id") for d in ranked + chains_r + also + alts}
    filler = [d for d in filler if (d.get("venue") or {}).get("venue_id") not in _dup]
    # (2026-12-23, owner: ten rows) an ask that names no day or hour, still short: other days' deals take the empty slots,
    # last, in their order (the soonest first where they tie), each labelled, its `when` saying its day; `say` never leads
    # with one as if it were on
    days_r: list[dict] = []
    if aside and not ring and not exhausted and not unknown and not _rank.names_a_day(ctx):
        keys = lambda d: {d["deal_id"], (d.get("venue") or {}).get("venue_id"), d.get("brand_key")} - {None}  # noqa: E731
        listed = set().union(*map(keys, ranked + chains_r + filler))
        waits = lambda d: (d["when"].get("minutes") is None, d["when"].get("minutes") or 0)  # noqa: E731
        # (NEEDED: a wider circle is still to come; an item's other days past the near circle wait for the last one)
        pool = (res.get("days") or []) + ((res.get("far_days") or []) if not NEEDED.get() else [])
        for _score, tied in groupby(pool, key=lambda d: d["score"]):
            for d in sorted(tied, key=waits):
                if not keys(d) & listed and not d.get("hh_alt") and not d.get("dtype_note"):
                    days_r.append(d)
                    listed |= keys(d)
        days_r = [{**d, "label": _rank.off_label(d, ctx["now"])} for d in
                  days_r[:max(0, min(limit, _rank.CHAIN_FILL_TO) - len(ranked) - len(chains_r) - len(filler))]]
        alts = [a for a in alts if not any(keys(a) & keys(d) for d in days_r)]
        near = {d["deal_id"] for d in res.get("days") or []}      # (far_days were never in the count)
        remaining = max(0, remaining - sum(d["deal_id"] in near for d in days_r))
    # (2026-12-24) a couple's ask: rows plainly wrong for one go below the page's other rows, nothing else moves
    wrong = {d["deal_id"] for d in ranked + days_r if _rank.wrong_for_two(d)} if intent.get("for_two") and not focus else set()
    ranked = sorted(ranked, key=lambda d: d["deal_id"] in wrong)
    rows = ranked + chains_r + also + again_r + ([farther_raw] if farther_raw else []) + alts + filler + days_r
    bks =sorted({d.get("brand_key") or (d.get("venue") or {}).get("brand_key") for d in rows} - {None})
    brand_names = {r["brand_key"]: r["name"] for r in con.execute(
        f"SELECT brand_key, name FROM brands WHERE brand_key IN ({','.join('?' * len(bks))})", bks)} if bks else {}
    sh = lambda d, slim=False: _shape(d, d.get("evidence") or [], brand_names, full, slim=slim and not full, tz=tz,
                                  now=now, at=at)  # noqa: E731
    shaped = [sh(d) for d in ranked]
    if ALSO_HERE.get() and not paging and not focus and ranked:
        try:
            here = also_here(ranked, res.get("pool") or res.get("deals") or [], lambda x: sh(x, True), rows,
                             at.weekday(), intent["dayparts"] if intent.get("daypart_source") == "text" else (),
                             intent.get("when_source") == "text" or bool(_intent._FOLLOW_NOW.search(q_text or "")))
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            here = {}
        for s_, d in zip(shaped, ranked):
            if here.get(d.get("deal_id")):
                s_["also_here"] = here[d["deal_id"]]
    for s_, d in zip(shaped, ranked):
        if d.get("far_ring"):
            s_["far_ring"] = True                    # beyond the answer's circle: said as a drive, never as a walk
            s_["venue"]["drive_min"] = drive_min(s_["venue"]["distance_m"])
    if find and not full:
        # 15 rows instead of 8: the lean find answer leaves out what the group already says (rank_tier, the factors
        # in `why`) and the check date that `trust_label` carries; fields=full keeps everything
        for d in shaped:
            for k in ("rank_tier", "why", "last_checked"):
                d.pop(k, None)
    shaped_chains = [sh(d) for d in chains_r]
    shaped_also = [sh(d, True) for d in also]
    if intent.get("items"):
        # (2026-12-04, strict item relevance) beside an item ask, a strong deal on something else says that it is not
        # the item ("oysters" was followed by three unlabelled happy hours); `say` already reads "Also nearby now"
        for s_ in shaped_also:
            if not s_.get("note") and not s_.get("label"):
                s_["label"] = f"not {_find_what(intent)}: another deal on now"
    shaped_again = [sh(d, True) for d in again_r]
    farther = sh(farther_raw, True) if farther_raw else None
    shaped_alts = [{**sh(d, True), "alt": d["alt"], "label": d["label"]} for d in alts]
    # (2026-12-04, strict item relevance) other deals at places that serve the asked item: at most NEARBY_OTHER_MAX,
    # nearest first, one a venue, each labelled as not naming the asked thing (a sushi bar's "select rolls" may well be
    # sushi: the label says what is known); never a row `alternatives` already holds
    shaped_other = []
    if other_r and not paging and not focus and not exhausted:
        w = _find_what(intent)
        taken = {a["deal_id"] for a in alts} | {(a.get("venue") or {}).get("venue_id") for a in alts}
        for d in sorted(other_r, key=lambda d: ((d.get("venue") or {}).get("distance_m") or 0, str(d.get("deal_id")))):
            vid = (d.get("venue") or {}).get("venue_id")
            if d["deal_id"] in taken or vid in taken or len(shaped_other) >= NEARBY_OTHER_MAX:
                continue
            taken.add(vid)
            what = alt_what(d)
            s_ = sh(d, True)
            s_.pop("group", None)
            shaped_other.append({**s_, "label": f"does not name {w}: {_art(what)} {what} deal at a place that serves it"})
    # (2026-12-07, owner decision 2) each labelled as what it is: a price, not a deal. Never in `deals`, `groups`,
    # `next` or the client's shown record
    shaped_menu = []
    for d in menu_r:
        s_ = sh(d)                                   # (not slim: `match` is the typed query's relation filter)
        for k in ("rank_tier", "why", "last_checked") if find and not full else ():
            s_.pop(k, None)
        s_.pop("group", None)
        far = str(d.get("label") or "").split(";")[0] if d.get("group") == "farther" else ""
        shaped_menu.append({**s_, "menu_price": True, "deal_class": "menu_price",
                            "label": _menu.label(d.get("menu_kind")) + (f"; {far}" if far else "")})
        if d.get("menu_kind") == "menu_item":        # (atlas/menu_items.py) no Deal object: its ref is the place
            shaped_menu[-1].update(ref=s_["venue"]["ref"], **{k: v for k, v in (
                ("section", d["_section"]), ("diet", d["tags"]["diet"])) if v})
    raws ={d["deal_id"]: d for d in rows + menu_r}
    # ---- (2026-11-30, venue states) an area with no local deal known: the nearest checked local deals, however far
    # (to venue_state.NEAREST_MAX_M), said with their distance, and a count of what is around by state
    near_raw, shaped_near = [], []
    is_local = lambda d: not (d.get("chain") or d.get("chain_venue"))  # noqa: E731
    local_in = any(is_local(d) for d in ranked + also + again_r + alts + ([farther_raw] if farther_raw else []))
    if vs_on and not outside and not paging and not focus and not exhausted and not unknown and not local_in \
            and not local_known and status != "no_venues":
        try:
            near_raw = nearest_local(lat, lon, radius, ctx, intent, keep, country)
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail the answer
            near_raw = []
        closest = min(((d.get("venue") or {}).get("distance_m") or 0 for d in near_raw), default=0)
        for d in near_raw:
            raws[d["deal_id"]] = d
            s_ = sh(d, True)
            m = (s_.get("venue") or {}).get("distance_m") or 0
            # (review of #99) the distance in miles (US only), "a drive" beyond NEAREST_WALK_M, and "nearest" only for
            # the nearest venue's row (a row that fits the ask may come from a farther one: "checked local deal that
            # fits")
            kind = "nearest checked local deal" if m <= closest else \
                "checked local deal" + (" that fits" if d.get("intent_matched") else "")
            s_["label"] = f"{kind}: {_miles(m)}"
            s_["alt"] = "nearest_local"
            shaped_near.append(s_)
    # what this client is recorded as shown: the answer's rows, never `alternatives` (2026-11-19, seed 6): a row offered
    # as "not donut: a lunch deal later" was then left off the lunch ask it answers, as a price already shown
    ids = [d["deal_id"] for d in ranked + chains_r + also + again_r + filler + days_r]

    if not label:
        # (no reverse geocode: the cached name only, as every store-only server did; 2026-11-24)
        label = _label_for(lat, lon, False, max(0.0, wait_s - (time.monotonic() - t0)) + 0.5)
    area = _clean(label, 80) if label else "this area"

    shifted = abs((at - now).total_seconds()) >= 60  # the answer is for another moment than the reader's clock
    # (2026-11-30, venue states) the sentences an answer with no local deal gets AFTER its own, which is never cut or
    # shortened for them (the panel's text may only gain words): the nearest checked local deal, then (an area not
    # read) what is around by state, each in the longest form that fits SAY_MAX
    around = None
    if vs_on and vcounts and status == "partial" and not local_in and not focus and not unknown and not exhausted:
        # (review of #99) the circle as the rest of `say` writes it ("within 2.5 km"): "No taco deals known within
        # 1.6 km; ... Of 8 places within 1.6 mi" read as one circle in two units
        near = f"{round(radius / 1000, 1):g} km"
        around = VS.around(vcounts, near)
    near_bits = []
    for cap in (48, 28):
        if shaped_near:
            d0 = shaped_near[0]
            m0 = (d0.get("venue") or {}).get("distance_m") or 0
            # (review of #99) the distance first and once ("Nearest checked local deal, about 11 mi away (a drive):
            # $10 espresso martinis at ..."), never only inside the row's brackets after its times
            one = _one(d0, raws.get(d0["id"]), tz_name, False, (intent.get("items") or [""])[0], cap)
            one = one.replace(", " + distance_text(m0, tz_name), "", 1).replace(" (" + distance_text(m0, tz_name) + ")", "", 1)
            near_bits.append(f" {_cap(d0['label'].split(':')[0])}, {_miles(m0)}: {one}.")
    say_args = dict(chains=shaped_chains, focus=focus, exhausted=exhausted, farther=farther, hint=hint,
                    again=shaped_again, local_known=local_known, moved=area if _moved else None, unknown=unknown,
                    on_total=sum(1 for d in res["deals"] if d.get("rank_tier") in (_rank.TIER_NOW_NEAR, _rank.TIER_NOW)))
    cov_s = {**cov, "status": status, "note": note, "reads": reads, "tz": tz}
    if ring:
        say = _say_ring(shaped, raws, cov_s, area, intent, radius, tz_name, shifted)
    elif find and shaped and not exhausted and not unknown:
        say = _say_find(shaped, shaped_also, raws, cov_s, area, intent, radius, widened, tz_name, shifted,
                        farther=farther, hint=hint, moved=area if _moved else None, near_m=near_m, places=len(places), at=at,
                        chains_only=bool(res.get("chains_only")), chains_held=res.get("chains_held") or 0)
    else:
        # (2026-11-19) a find ask with nothing that fits: the labelled alternatives (the asked thing on its next day,
        # farther, with a condition) are named in `say`, not crowded out by strong deals on something else in `also`
        # (an `also` row about the ask, with its note, stays)
        if moved:   # best mode: said as before ("No drinks deals then. Coming up: ..."), from the rows as ranked
            for d in moved:
                raws.setdefault(d["deal_id"], d)
            say = _say([sh(d) for d in say_rows[0]], shaped_also, raws, cov_s, area, intent, radius, widened, tz_name,
                       shifted, **{**say_args, "chains": [sh(d) for d in say_rows[1]]})
        else:
            # (2026-11-20) a deal on another dish moved to `alternatives` is said as before: "No wing deals ... Also
            # nearby: ... (a chicken deal, not wing)"
            near_said = [s_ for a, s_ in zip(alts, shaped_alts) if a["alt"] == "near_miss"]
            say = _say(shaped, ([a for a in shaped_also if a.get("note")] if find and not shaped and alts else shaped_also)
                       + near_said,
                       raws, cov_s, area, intent, radius, widened, tz_name, shifted, **say_args)
        if _rank.late_food_ask(intent):
            # round 10: "late night food": the everyday food prices at places open then (after the real deals) are
            # said as what they are, never as deals
            ev = [d for d in shaped if str(d.get("label") or "").startswith("everyday price") and d["venue"]["name"] not in say]
            if ev:
                pieces = [f"{_offer(d, raws.get(d['id']), 48)} at {d['venue']['name']} ({distance_text(d['venue']['distance_m'], tz_name)})"
                          for d in ev[:2]]
                bit = " Not deals, but cheap food open then: " + "; ".join(pieces) + "."
                while len(say) + len(bit) > SAY_MAX and len(pieces) > 1:
                    pieces.pop()
                    bit = " Not deals, but cheap food open then: " + "; ".join(pieces) + "."
                if len(say) + len(bit) > SAY_MAX:      # a trailing chain option gives way to food open then
                    say = re.sub(r"\s+A chain (?:option|offer)s?: [^.]*?\)\.$", "", say)
                if len(say) + len(bit) <= SAY_MAX:
                    say += bit
        if places:
            bit = f" {len(places)} place{'s' if len(places) != 1 else ''} nearby without a known deal."
            if len(say) + len(bit) <= SAY_MAX:
                say += bit
    say = group_note(say, shaped, raws, intent, shaped_also, tz_name)
    said_alts = [] if ring else [(a, s_) for a, s_ in zip(alts, shaped_alts)
                                 if not any(a["deal_id"] == d["deal_id"] for d in moved + beside)
                 and a["alt"] != "near_miss" and not (a["alt"] == "times_vary" and (shaped or shaped_chains or moved))]
    if said_alts:
        # one line that nothing fits (the answer's own wording), then the alternatives, each saying what it is
        if not shaped and not shaped_chains and not moved:
            say = say.replace(" " + THIN_NOTE, "")
        lead = " Nothing fits exactly; closest: " if shaped or shaped_chains or moved else " Closest alternatives: "
        # (a row for a group already says "for a group" in its own parenthesis: _one)
        pieces = [(f"{a['say_tag']}, " if a["alt"] != "for_group" else "") +
                  _one(s_, raws.get(s_['id']), tz_name, False, '', 48) for a, s_ in said_alts]
        while pieces and len(say) + len(lead) + len("; ".join(pieces)) + 1 > SAY_MAX:
            pieces.pop()
        if pieces:
            say = say.rstrip() + lead + "; ".join(pieces) + "."
    holiday = ontology.holiday_on(at.date()) if country in (None, "US") else None
    if holiday:
        # ontology.json calendar: deals on a holiday (or its eve) are hedged row by row; said once here too.
        # (2026-11-19, seed-5 truth check) on such a day every answer says that opening hours may differ, whether
        # or not a weekday deal is in the circle: a Thanksgiving Day ask in Fort Worth said nothing of closures
        bit = f" {holiday}: opening hours and deals may differ" + _plain.pick(".", "; check before you go.")
        say = (say if len(say) + len(bit) <= SAY_MAX else _cut(say, SAY_MAX - len(bit) - 1).rstrip(" ,;:.") + ".") + bit
    if filler:
        # (after `say` is made, which is about what fits the ask) said always, and first when nothing else is on the page
        many = len(filler) > 1
        fill_say = f"{'The last' if shaped else 'All' if many else 'The only'} {len(filler) if many else 'one'} listed " + \
            ("are chain deals, not happy hours." if many else "is a chain deal, not a happy hour.")
        fill_first, shaped = not shaped, shaped + [sh(d) for d in filler]
    if days_r:
        n = len(days_r)
        unsure = ", or their hours are not fully listed" if any(d["label"] == _plain.OPEN_ENDED for d in days_r) else ""
        days_say = f"{'The last' if shaped else 'All' if n > 1 else 'The only'} {n if n > 1 else 'one'} listed " + \
            f"{'are' if n > 1 else 'is'} not on for the rest of today{unsure}; each row gives its day, when the page lists one."
        if filler:
            days_say = f"The last {len(filler) + n} listed are {len(filler)} chain deal{'s' if len(filler) > 1 else ''} on now, " \
                f"not happy hours, then {n} not on for the rest of today{unsure}."
        fill_say, fill_first, shaped = days_say, bool(filler) and fill_first, shaped + [sh(d) for d in days_r]
        if wrong & {d["id"] for d in shaped}:
            shaped.sort(key=lambda d: d["id"] in wrong)
            fill_say = fill_say.replace("The last ", "", 1).replace(" listed ", " of the deals listed ", 1)
            if ranked and shaped[0]["id"] in {d["deal_id"] for d in days_r}:
                say = f"On another day: {_one(shaped[0], raws.get(shaped[0]['id']), tz_name, False, '', 60)}. {say}"
    drinks_ask = "drinks" in (intent.get("categories") or []) or \
        "alcohol" in ontology.closure_up(set(intent.get("items") or ()))
    law = ontology.drink_law(lat, lon, intent.get("deal_types")) if drinks_ask and country in (None, "US") else None
    if not law and not shaped and not shaped_chains and country in (None, "US") and \
            (drinks_ask or ("happy_hour" in (intent.get("dayparts") or []) and intent.get("daypart_source") == "text")):
        # (2026-11-23, challenger round 4) an empty drinks or happy-hour answer where the state's rules (ontology.json
        # drink_discount_law, PR #52) bar happy-hour drink prices, or bar them at the asked hour, says so: the four
        # Boston drinks asks said only "not searched". Information from the table, with its source, not legal advice
        law = happy_hour_law_note(lat, lon, at)
    if law:
        # (2026-11-19, seed-7 truth) "two for one drinks" in Anchorage: the state's law is the reason, said first when
        # nothing fits; (review of #36) after the lead when a deal does (an all-day special there is legal and leads)
        bit = law["say"]
        lead = _cut(say, SAY_MAX - len(bit) - 2).rstrip(" ,;:")
        lead += "" if not lead or lead.endswith((".", "!", "?")) else "."   # a cut lead still ends its sentence
        say = f"{bit} {lead}".strip() if not shaped else f"{lead} {bit}".strip()
    if filler or days_r:
        rest = say if len(say) + len(fill_say) < SAY_MAX else _cut(say, SAY_MAX - len(fill_say) - 2).rstrip(" ,;:.") + "."
        say = f"{fill_say} {rest}" if fill_first else f"{rest} {fill_say}"
    if shaped_menu:                                  # last: a holiday's notice makes its room by cutting the end
        say = menu_say(say, shaped_menu, raws, intent, tz_name)
    if meant and not paging and len(shaped) + len(shaped_chains) >= NEEDED.get():
        # an everyday word that is a nearby venue's name too: the ordinary answer first, then that venue's own deal that fits the
        # rest of the ask ("tiki happy hour": Tiki TNT's happy hour) as the second row, its others after the answer. Never for a
        # word of food ("taco shop" is no Taco Bell), nor a deal for members or a group. Not for an answer a wider circle replaces
        fits = {d["deal_id"] for d in deals_all if (d.get("venue") or {}).get("venue_id") in meant["venues"] and
                _rank.match_detail(d, intent, at)["matched"] and not _rank.limited(d)} \
            if _rank.specific(intent) and not any(map(_brand_ask._vocab, meant["phrase"].split())) else set()
        theirs = [d for d in shaped if ((d.get("venue") or {}).get("ref") or {}).get("id") in meant["venues"]]
        if not theirs or fits and fits.isdisjoint(d["id"] for d in theirs):
            for ask in (f"{meant['name']} {_intent.strip_phrase(_fold(q_text0), meant['phrase'])}", meant["name"]):
                mine = search(lat, lon, when=when, intent=ask, radius_m=radius_m, limit=MEANT_ROWS, label=label, discover=False, strict_when=strict_when,
                              fields=fields, everyday=everyday, _now=_now, _probe=True, _named=True, _max_radius_m=_max_radius_m)
                theirs = [d for d in mine.get("deals") or [] if d.get("rank_tier") == _rank.TIER_FOCUS]
                if theirs:
                    break
        theirs = [{**d, "alt": "if_you_meant", "label": f"if you meant {_clean(meant['name'], 60)}"} for d in theirs]
        second = next((d for d in theirs if d["id"] in fits), None)
        if second and shaped and shaped[0]["id"] != second["id"]:
            rest = [d for d in shaped if d["id"] != second["id"]]
            shaped = [rest[0], second, *rest[1:]][:max(len(shaped), limit - len(shaped_chains))]     # (the page stays as long; no room, "limit=1": after it)
        here = {d["id"] for d in shaped + shaped_chains}
        theirs = [d for d in theirs if d["id"] not in here]
        shaped_also = [d for d in shaped_also if d["id"] not in here | {x["id"] for x in theirs}] + theirs
        say = say_meant(say, shaped + theirs)
    out = {"say": say,
           # local_time: the moment this answer is for. asked_at: the clock at the place when the request arrived
           # (present only when the two differ, i.e. `when` or a time in the words moved the ask off "now").
           "location": {"label": label and area, "lat": round(lat, 5), "lon": round(lon, 5), "tz": tz_name,
                        "local_time": at.isoformat(timespec="minutes"), "radius_m": int(radius),
                        **({"holiday": holiday} if holiday else {})},
           "coverage": coverage,
           "deals": shaped,
           # a real deal that is on (or about to be) on a stated schedule, close by: worth interrupting someone for
           "worth_mentioning": bool(ranked) and bool(shaped) and not ring and shaped[0]["score"] >= WORTH_SCORE and not shaped[0]["when"].get("hedged")
           and not ranked[0].get("chain") and not shaped[0].get("shown_before")
           and shaped[0]["when"]["status"] in ("on_now", "on_then", "starts_soon"),
           # the same ask with what was shown excluded; the radius (and an asked time) pinned, so every page is the
           # same circle at the same moment
           "next": {"lat": round(lat, 5), "lon": round(lon, 5), "limit": limit,
                    "exclude": (exclude + [d["id"][:8] for d in shaped + shaped_chains + shaped_also])[-MAX_EXCLUDE:],
                    "radius_m": int(radius),
                    **({"when": asked.isoformat(timespec="minutes")} if asked else {}),
                    **({"fields": "full"} if full else {}),
                    **({"everyday": "exclude"} if no_everyday else {})},
           "data_note": DATA_NOTE, "attribution": ATTRIBUTION}
    if law:
        # (review of #36) where the law sentence in `say` comes from: the page read and the day it was read
        out["law"] = {"state": law["state"], "source": law["source"], "read": law["read"],
                      "note": "information from the state's published rules as we read them, not legal advice"}
    if find:
        # find mode: rows carry `group` and `label`; `groups` counts them on this page (n) and in the whole answer
        out["mode"] = "find"
        tot = res.get("group_totals") or {}
        out["groups"] = [{"group": g, "label": find_group_label(g, intent, near_m), "n": sum(1 for d in shaped if d.get("group") == g),
                          "total": tot.get(g, 0)} for g in _rank.FIND_GROUPS if tot.get(g)]
        if near_m:
            out["location"]["near_m"] = int(near_m)   # rows beyond this are the trailing `farther` group
        if places:
            # NOT deals: the nearest open places of the asked kind with no deal known, so "burritos near me" still has
            # an answer when the deals are thin. Never counted in `deals`, `groups` or `next`
            out["places"] = places
    if shaped_chains:
        out["chains"] = shaped_chains                # national chain offers beyond the two `deals` may hold
    if shaped_also:
        out["also"] = shaped_also                    # not what was asked for (or no price listed); at most 3
    if shaped_again:
        out["again"] = shaped_again                  # shown to this client before, still on and strong; at most 2
    if shaped_other:
        out["nearby_other"] = shaped_other           # an item ask: deals that do not name the item (labelled so); at most 3
    if shaped_menu:
        # (2026-12-07, owner decision 2) plain menu prices of the asked thing (no stated saving, not an advertised
        # offer): never deals, never in `groups` or `next`; at most MENU_PRICES_MAX, in the find order
        out["menu_prices"] = shaped_menu
    if not remaining or exhausted or not (shaped or shaped_chains or shaped_also):
        # nothing left, or this page added nothing new to exclude: a `next` here would point back at itself
        del out["next"]                              # the last page: nothing more to ask for (agents loop on `next`)
    if farther:
        out["farther"] = farther                     # the best deal beyond the widened circle: one line, never padded in
    if shaped_near:
        # (2026-11-30, venue states) no local deal is known in the circle: the nearest checked local deals beyond it,
        # each with `label` "nearest checked local deal: about 14 mi away" (not matches, not in `next`)
        out["nearest_local"] = shaped_near
    if vs_on and vstate is not None and (full or not local_in):
        # (2026-11-30) the nearest venues of the circle, each with its state (atlas/venue_state.py), so an agent can
        # say what is known of a place: never "no deals" for one whose site was not read. In the lean answer only
        # when it holds no local deal (then it is what the agent can tell the person); fields=full: always
        out["nearby_venues"] = VS.listing(venues, vstate, VS.LIST_MAX_FULL if full else VS.LIST_MAX,
                                          clean=lambda t: _clean(t, 80))
    if shaped_alts:
        # (review of #23) nothing fits the exact ask: the nearest honest alternatives, never counted as matches
        # (not in `deals`, `groups` or `next`); each has `alt` (same_meal | other_time | farther) and a `label`
        out["alternatives"] = shaped_alts
    if focus:
        out["match"] = {"venue": _clean(focus["name"], 80), "deals": sum(1 for d in shaped if d.get("rank_tier") == _rank.TIER_FOCUS)}
        mine = [d["venue"] for d in shaped if d.get("rank_tier") == _rank.TIER_FOCUS]
        at_ = focus["at"]
        if mine and at_ and not paging and not any(store.haversine_m(at_["lat"], at_["lon"], v["lat"], v["lon"]) <= 200 for v in mine):
            here_, there = (_clean((x.get("addr") or "").split(",")[0], 60) for x in (at_, mine[0]))
            out["say"] = f"No deal known at {here_ or 'this one'}; this is {f'the {there}' if there else 'another'} branch. " + (out.get("say") or "")
        site = focus_site(focus, vstate) if not out["match"]["deals"] else None
        if site:
            # (2026-12-16) the named venue's own site was not read (refused, not yet, none on file): said as such,
            # never "No deals known" as if it had been read and showed none
            out["match"]["site"] = site
            if not paging:
                out["say"] = focus_unread_say(out.get("say") or "", focus["name"], site)
        # (2026-12-14) the name asked is not the name we hold ("Crust and Brew" for the map's "Crust Pizzeria" at the
        # same address, or matched by its website): said, so nobody is told about another place without knowing it
        said = asked_name(q_text0, focus.get("phrase")) if not focus.get("brand") else None
        # (a part of the name, "Riki" for Riki Sushi, is the name; a place after it, "Coin-Op North Park", is where:
        # said only when a word of the name as asked was read as ask vocabulary, "brew" of "Crust and Brew")
        extra = set(_core(_name_tokens(said))) - set(_name_tokens(focus["name"])) - {"and", "n"} if said else set()
        if said and not paging and (focus.get("via") == "website" or
                                    (extra and not any(_intent.leftover(w).strip() for w in extra))):
            where = f" ({_clean(focus['addr'], 60)})" if focus.get("addr") else ""
            how = ", whose website carries that name" if focus.get("via") == "website" else ", the closest name we hold"
            out["match"]["asked"] = _clean(said, 80)
            out["say"] = (f"'{_clean(said, 60)}' read as {_clean(focus['name'], 80)}{where}{how}. " + (out.get("say") or "")).strip()
        if town and focus.get("at") and not paging:
            out["say"] = _town.where(focus) + (out.get("say") or "")
        if focus.get("places"):                      # more than one place carries the name: all of them are listed
            out["match"]["venues"] = [{k: (_clean(x[k], 120) if isinstance(x[k], str) else x[k]) for k in x if x[k] is not None}
                                      for x in focus["places"][:5]]
    elif unknown:
        out["match"] = {"venue": None, "unknown": unknown, "deals": 0}     # the ask read as a venue's name we do not know
    if _place_note and _place_note.get("unresolved"):
        # place= came with a position and no reading of it is near that position: the position answers, and says so
        others = "; ".join(str(a.get("label")) for a in (_place_note.get("alternatives") or [])[:3] if a.get("label"))
        note = (f"'{_clean(_place_note.get('text'), 40)}' was not found near the position you sent"
                + (f" (it could be: {others})" if others else "") + ", so this is for that position. Send place= alone to choose one.")
        hint = f"{hint} {note}" if hint else note
    elif _place_note and _place_note.get("alternatives"):
        # place= had more than one reading and the far more prominent one was used: say which, and the others
        out["location"]["place_alternatives"] = [a for a in _place_note["alternatives"] if a.get("label")][:5]
        others = "; ".join([a["label"] for a in out["location"]["place_alternatives"] if a["label"] != area][:3])
        note = (f"'{_clean(_place_note.get('text'), 40)}' could be more than one place; this is for {area}."
                + (f" Others: {others}." if others else "") + " Add the city or state to choose another.")
        hint = f"{hint} {note}" if hint else note
        if not _moved and len(out["say"]) + len(area) + 20 <= SAY_MAX:      # (a moved answer already says where)
            out["say"] += f" (This is for {area}.)"
    zinfo = (_place_note or {}).get("zip")
    if zinfo and zinfo.get("zip"):
        # (review of #86) a typed ZIP: the area searched is the ZIP's (its Census ZIP Code Tabulation Area, from its
        # middle out to its own extent when the caller set no radius), and the answer says so
        out["location"]["zip"] = {"zip": zinfo["zip"], "radius_m": int(radius)}
        bit = (f"This is for ZIP {zinfo['zip']}, within {radius / 1000:g} km of the middle of its area."
               if zinfo.get("radius_set") else f"This is for ZIP {zinfo['zip']}, around the middle of its area.")
        hint = f"{bit} {hint}" if hint else bit
        if not _moved and len(out["say"]) + 60 <= SAY_MAX:
            out["say"] += f" (ZIP {zinfo['zip']}.)"
    cinfo = (_place_note or {}).get("city")
    if cinfo and cinfo.get("label"):
        # (2026-11-30) a typed US city (atlas/places.py, offline): the area searched is around its centre, and for
        # "X, City, ST" whose X could not be placed, the answer says so and why (never a 400 for a city that exists)
        fb = (_place_note or {}).get("fallback") or {}
        out["location"]["city"] = {"label": _clean(cinfo["label"], 80), "radius_m": int(radius),
                                   **({"fallback_for": _clean(fb.get("text"), 60), "why": fb.get("why"),
                                       "note": _places.not_near(fb)} if fb else {})}
        bit = _places.not_near(fb) if fb else \
            (f"This is for {_clean(cinfo['label'], 60)}, within {radius / 1000:g} km of its centre."
             if cinfo.get("radius_set") else f"This is for {_clean(cinfo['label'], 60)}, around its centre.")
        hint = f"{bit} {hint}" if hint else bit
        if fb and not _moved:
            # (review of #97) said FIRST and always, never only when there is room at the end: `say` is read aloud,
            # and "1 min walk" from downtown Las Vegas is not 1 min from the Bellagio the person named
            rest = out["say"] if len(bit) + 1 + len(out["say"]) <= SAY_MAX else \
                _cut(out["say"], SAY_MAX - len(bit) - 2).rstrip(" ,;:(")
            rest = rest if not rest or rest[-1] in ".!?)" else rest + "."
            out["say"] = f"{bit} {rest[:1].upper()}{rest[1:]}" if rest.strip(" .") else bit
    if isinstance(when, str) and asked is not None and not re.match(r"\s*\d{4}-\d", when):
        # `when` came as words: say which moment they were read as ("next friday" -> Fri Nov 13, 12:30pm)
        out["location"]["when_read_as"] = f"{asked.strftime('%a %b')} {asked.day}, {_rank.clock(asked.hour * 60 + asked.minute)}"
    if (near_bits or around) and not outside:
        # (2026-11-30, venue states) appended last, after every other sentence is in place, so nothing the answer
        # already says is cut or shortened for them: the nearest checked local deal and the count of what is around,
        # both if they fit (the deal shortened first), else the deal, else the count in its longest form that fits
        say = out["say"]
        forms = [f" {_cap(VS.around(vcounts, near, short, compact))}." for short, compact in
                 ((False, False), (True, False), (True, True))] if around else []
        for add in [n + f for n in near_bits for f in forms] + near_bits + forms:
            if len(say) + len(add) <= SAY_MAX:
                out["say"] = say + add
                break
    if outside:
        hint = f"{_scope.SAY} {hint}" if hint else _scope.SAY
        # (review of #76) the answer itself says why it is empty: the coverage wording otherwise read "not checked for
        # deals" or "no restaurants on the map", neither true of a point outside the scope
        out["say"] = _scope.SAY
        out["coverage"] = {"status": "out_of_scope", "searched_at": None, "pending": 0, "venues": 0, "local_deals": 0,
                           "note": _scope.SAY}
    if hint:
        out["hint"] = hint
    if exhausted:
        out["exhausted"] = True
    if shifted:
        out["location"]["asked_at"] = now.isoformat(timespec="minutes")
    if widened:
        out["location"]["widened_from_m"] = int(radii[0])
    if ring:
        out["location"]["far_from_m"] = int(radius)      # every row is beyond this: nothing that fits is on closer
        if find:
            out["groups"] = [{"group": "farther", "label": f"farther than {radius / 1000:g} km", "n": len(shaped),
                              "total": len(shaped)}]
    if _moved:
        out["location"]["moved_from"] = {"lat": _moved["lat"], "lon": _moved["lon"]}
        out["location"]["place_in_q"] = _clean(_moved["words"], 60)
        out["hint"] = (f"Searched near {area} because the ask said so; this is not the position you sent. Leave the "
                       "place out of q to search around your own position." + (f" {hint}" if hint else ""))
    # how the ask was read, as a structured query (docs/ATLAS.md "Reading the words"): facets by ontology id, the
    # place, the moment, the exclusions and the words read as something else, so a person or agent can check it
    out["understood"] = understood(intent, place=(_moved or {}).get("words") or words or None,
                                   venue=focus["name"] if focus else None, at=at if shifted else None)
    if not_venue["said"]:
        out["understood"].setdefault("negations", {})["venue"] = not_venue["names"] + not_venue["none_here"]
    # (2026-12-04, docs/ONTOLOGY.md step 3) the same reading as the typed query the rules produced: ontology ids an
    # agent can check, correct and send to query_deals. Radius, moment and limit only when the caller or the words
    # set them, so the query sent again is the same ask. Words nothing read come with the nearest vocabulary ids
    try:
        from . import query as _query
        typed_q = _query.from_intent(
            # (an ask that names a venue or chain shows its rows whatever else the words say: so does its query)
            _intent.parse("", ref) if focus else intent, lat, lon, radius_m=caller_radius or (radius if widened else None),   # (a widened circle is said)
            at=at if (asked is not None or intent.get("when") is not None) else None,
            venues=set(focus["venues"]) if focus and not focus.get("brand") else (), brands={focus["brand"]} if focus and focus.get("brand") else (),
            not_venues={v["venue_id"] for v in venues_all if v["venue_id"] in not_venue["venues"]
                        and v.get("brand_key") not in not_venue["brands"]} | (
                not_venue["venues"] - {None} - {v["venue_id"] for v in venues_all}),
            not_brands=not_venue["brands"] - {None}, not_offers=was,
            everyday="exclude" if no_everyday else None, limit=limit if limit_set else None, exclude_ids=exclude)
        for k in ("venue", "brand", "relation", "tier", "trust", "open_only", "filling", "venue_kind", "chain", "avoid") \
                if _typed else ():
            if _typed.get(k):
                typed_q[k] = _typed[k]               # (what only a typed query can say, said back as sent)
        out["understood"]["query"] = typed_q
        hints = _query.hints(out["understood"].get("unread"), typed_tool=os.environ.get("DEALFINDER_PUBLIC") != "1")
        if hints:
            out["understood"]["hints"] = hints
    except Exception:  # noqa: BLE001 - an echo of the reading: never a reason to fail the answer
        pass
    if follow:
        # how the follow-up was read: new thing | else | refine, the words answered, and what carried over
        out["understood"]["context"] = {k: v for k, v in follow.items() if not k.startswith("_") and v not in (None, [], "")}
        if out.get("next"):
            out["next"]["context"] = follow["from"]
    if out["location"]["label"] is None:
        del out["location"]["label"]
    if res.get("skipped") or full:
        out["debug"] = {"skipped_rows": int(res.get("skipped") or 0)}   # rows that could not be scored (never fatal)
        if res.get("skip_reasons"):
            out["debug"]["skip_reasons"] = res["skip_reasons"]          # by cause (review of PR #52)
    if not _probe or _named:     # last, over the words only: rows and order are chosen (a follow-up's probe reads prices)
        held = {**{d["deal_id"]: d for d in other_r}, **raws}
        for key in ("deals", "chains", "also", "again", "nearby_other", "alternatives", "nearest_local"):
            for row in out.get(key) or []:
                if row["id"] in held:
                    food_first(row, held[row["id"]], drinks_ask)
        if out.get("farther") and farther["id"] in held:
            food_first(out["farther"], held[farther["id"]], drinks_ask)
    if full:
        # (evidence v2, atlas/lineage.py) per served row that has it: each field's exact text on its page, the page
        # snapshot hash, when it was read and by which extractor. Rows extracted before v2 have none (nothing added)
        try:
            ids = [x["id"] for x in shaped + shaped_chains + shaped_also + shaped_again + shaped_alts +
                   ([farther] if farther else []) if x.get("id")]
            lin = _mod("lineage").fields_for(con, ids) if ids else {}
            if lin:
                out.setdefault("debug", {})["lineage"] = {k: _mod("lineage").compact(v) for k, v in lin.items()}
                # why each of those rows has its tier: the reasons it is not confirmed (tiers.why, from deal_tier)
                out["debug"]["tier_why"] = _tiers.why(con, list(lin))
            # (schema 14, review of #68) the refresh decisions a served row rests on, with the pages kept for them
            dp = _mod("lineage").decisions_for(con, ids) if ids else {}
            if dp:
                out.setdefault("debug", {})["decision_pages"] = dp
        except Exception:  # noqa: BLE001 - a store from before schema 12 (no deal_field) answers as before
            pass
        try:
            # (m67) what this answer held back and why, with each row's lineage: everyday menu prices this ask does
            # not get (rank.everyday_withheld) and nearby rows whose only window is the menu's service hours (tier rule
            # v9, `service_hours`). Both are reversible (ATLAS_EVERYDAY_DEAL_ASKS=1, ATLAS_SERVICE_HOURS=0)
            wh = withheld_rows(con, res.get("withheld") or [], venues, res.get("withheld_meal") or ())
            if wh:
                dbg = out.setdefault("debug", {})
                dbg["withheld"] = wh
                lin = _mod("lineage").fields_for(con, list(wh))
                if lin:
                    dbg.setdefault("lineage", {}).update({k: _mod("lineage").compact(v) for k, v in lin.items()})
                dbg.setdefault("tier_why", {}).update(_tiers.why(con, list(wh)))
        except Exception:  # noqa: BLE001 - debug only: never fails the answer
            pass
    try:
        if not _probe:               # (the inner run of a "cheaper" follow-up is not a request: review of #114)
            if not (intent.get("audiences") or intent.get("member_of")):
                _record_seen(client, ids)    # (military-only deal ids beside a client's hash would say who asked)
            _log(lat, lon, intent, len(shaped), coverage["status"], t0)
            if not paging and not outside:      # a next page, or the inner query of a tool call, is the same search
                from .. import growth
                growth.note_words(intent, len(shaped) + len(shaped_chains))
            # (2026-12-15, atlas/market.py) the public server's coarse demand event, kept outside the snapshot the
            # log above lives in; off unless ATLAS_MARKET_BANK is set and the privacy policy is in effect
            _market.record(lat, lon, intent, len(shaped), coverage["status"])
    except Exception:  # noqa: BLE001 - a read-only or busy store must not fail the answer
        pass
    return out
