"""Every mapped venue has a dated, honest state (docs/ATLAS.md "Venue states"; Stage 1 of the US coverage plan).

Derived at ask time from what the store already knows: no fetch, no model call, no table of states. The map of an
ask's circle is loaded from the local OSM extract on demand (venues.ensure_local), so every venue an answer can name
is in `venues` by then; its state is read off the rows below in a few dict lookups. Measured on a copy of the live
store (2026-11-30): the site index is one scan of page_watch's ~58k venue rows (0.13 s warm, 0.65 s from a cold disk
cache; rebuilt every INDEX_TTL_S like search's read index), the nearest-deal index 0.08 s, and the states of a 2.5 km
circle of 4,819 East Village venues 9 ms (Boise's 294: 0.4 ms). A materialised table of all 486k mapped venues would
need the whole country loaded into the store first (2,677 of the extract's 53,909 tiles are loaded today; about 5 ms
a tile, so about 4.5 minutes and roughly 330k more venue rows) and a job to keep every state in step with each refresh, screen
and hold; the derived view is always current and costs nothing at rest. See docs/DECISIONS.md "Venue states derived
at ask time".

States (exactly one per venue, first that applies):
  deal_served               the venue has a local row served now (read_graph's rows: tier confirmed / stated, not
                            held); `checked` is the newest page_checked / last_checked of those rows
  chain_branch              the venue is a branch of a chain (chain_offers.is_branch); `brand_offer` says whether a
                            brand-level offer of that chain is served here (labelled brand-level, never "local")
  offer_wording_unconfirmed the venue's own site was read and offer wording was seen, but nothing is served for it:
                            active local rows that are all held or unserved (doubt holds, tier `unserved`), or a page
                            of its site that is watched as an offer page (page_watch outcome new / changed /
                            unchanged_* / thin / rebaselined / linked; not one watched only for its menu
                            prices, which counts as read with no offer), or a screen verdict `no_offer_stored` (the
                            page stated offers; none passed the write checks). Never said as "no deals"
  checked_none              the site was read and showed no offer: page_watch outcome screened_none, error
                            `no_offers`; `checked` is that read's date
  unreadable                a read was tried and the site could not be read: screened_none with error refused,
                            robots, failed, unreadable (the offer page is an image or scan), script_only, unreached, dead,
                            parked, closed (the site says the venue closed) or not_own_site (the website on file is
                            another business's), or a watched page whose last read was refused / failed (review of
                            #99: not a fetch our own pacing put off, "paced: ..." / "robots.txt not read: ...": no read
                            was made, so that site stays not_yet_checked), or a host resting on the refusal ladder
                            (refused / robots; _resting_refusals); `why` and `checked` say which and when
  no_website_on_file        no own website on file: no website, or only a social / directory / delivery page
                            (`website` = "social_or_directory" then). Said as "no website found yet", never "has no
                            website": (review of #99) a second venue-data layer has a site for about 41% of these
  not_yet_checked           an own website is on file and no read of it is stored

A host's reads are matched by its site host (verify.host_of, `www.` folded), as coverage's site_reads does, so venues
that share one site share its reads.
"""
from __future__ import annotations

import math
import os
from ..switches import switch as _switch
import re
import sqlite3
import threading
import time

from . import store

STATES = ("deal_served", "chain_branch", "offer_wording_unconfirmed", "checked_none", "unreadable",
          "no_website_on_file", "not_yet_checked")
INDEX_TTL_S = 300.0
OFFER_OUTCOMES = ("new", "changed", "unchanged_304", "unchanged_hash", "thin", "rebaselined", "linked")
# (review of #99) a `failed` watch row whose error is our own pacing, not the site: no read was made
OWN_DEFERRALS = ("paced:", "robots.txt not read")
UNREAD_ERRORS = ("refused", "robots", "failed", "unreadable", "script_only", "unreached", "dead", "parked", "closed",
                 "not_own_site")
WHY_TEXT = {"refused": "the site refused our reader", "robots": "the site's robots.txt asks readers to stay out",
            "failed": "its page could not be fetched", "unreadable": "its offer page is an image or a scan",
            "script_only": "the site shows nothing without scripts", "unreached": "the website did not answer", "dead": "the website is down",
            "parked": "the web address is parked", "closed": "the site says the venue has closed",
            "not_own_site": "the website on file is not the venue's own", "held": "offers found, held until confirmed"}
NEVER_SCREENED = "2000-01-01T00:00:00+00:00"   # site_finder.NEVER_SCREENED: an enrolled site's checked_at, no read made
LIST_MAX = 10                    # nearby_venues in a lean answer (nearest first); fields=full: LIST_MAX_FULL
LIST_MAX_FULL = 40


def enabled() -> bool:
    """ATLAS_VENUE_STATES: on by default; 0 restores answers exactly as before (no new fields or sentences)."""
    return _switch("ATLAS_VENUE_STATES")


_IDX: dict = {"until": 0.0, "db": None, "hosts": {}}
_IDX_LOCK = threading.Lock()


_HOST = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://([^/?#:@\s]+)(?=[/?#:]|$)")


def _host(url: str) -> str:
    """verify.host_of, fast for the plain URLs page_watch holds (a regex, not urlparse); anything else goes to it."""
    m = _HOST.match(url or "")
    if m:
        return m.group(1).lower().rstrip(".").removeprefix("www.")
    from . import verify
    return verify.host_of(url)


def _newer(a: str | None, b: str | None) -> bool:
    return bool(a) and (not b or a > b)


def host_index(force: bool = False) -> dict:
    """{host: {offer, wording, none, bad: (why, at)}}: the newest read of each kind per site host, from page_watch
    scope 'venue'. Rebuilt every INDEX_TTL_S (and when the store path changes). force: rebuild now while readers keep
    the current one (the serving process's refresher, search.refresh_indexes, so no ask pays for the rebuild)."""
    db = os.environ.get("DEALFINDER_ATLAS_DB")
    now = time.monotonic()
    if not force and _IDX["until"] > now and _IDX["db"] == db:
        return _IDX["hosts"]
    with _IDX_LOCK:
        if not force and _IDX["until"] > now and _IDX["db"] == db:
            return _IDX["hosts"]
        hosts: dict = {}
        try:
            con = store.connect()
            # watched for its menu prices only: no deal was ever read off it (menu_items.watch_pages)
            menu = {r[0] for r in con.execute("SELECT url FROM price_seen EXCEPT SELECT url FROM evidence")}
            for url, at, outcome, err, seen in con.execute(
                    "SELECT url, checked_at, outcome, error, COALESCE(offers_stated, extracted_at, NULLIF(needs_extract, 0)) "
                    "FROM page_watch WHERE scope='venue' AND checked_at IS NOT NULL"):
                h = _host(url)
                if not h or at == NEVER_SCREENED:
                    continue             # (2026-12-16) a site enrolled for its first rescreen: no read was made yet
                e = hosts.setdefault(h, {})
                if outcome in OFFER_OUTCOMES:
                    k = "none" if url in menu and seen is None else "offer"   # seen: offer text was found on it
                elif outcome == "screened_none":
                    err = err or ""
                    k = "none" if err == "no_offers" else "wording" if err == "no_offer_stored" else \
                        "bad" if err in UNREAD_ERRORS else None
                elif outcome in ("refused", "failed") and not str(err or "").startswith(OWN_DEFERRALS):
                    k, err = "bad", outcome
                else:
                    k = None                 # skipped, out_of_scope: says nothing about the site
                if k is None:
                    continue
                if k == "bad":
                    if _newer(at, (e.get("bad") or (None, None))[1]):
                        e["bad"] = (err, at)
                elif _newer(at, e.get(k)):
                    e[k] = at
            _resting_refusals(con, hosts)
        except sqlite3.Error:
            hosts = {}
        _IDX.update(until=now + INDEX_TTL_S, db=db, hosts=hosts)
        return hosts


def _resting_refusals(con, hosts: dict, now: float | None = None) -> None:
    """(2026-12-16) A host now resting on the refusal ladder (the store's copy, meta `ladder:<host>`, which
    watch.ladder_sync keeps in step with the shared rest file) refused our reader or its robots.txt shut it out, and
    will not be asked until the rest ends: a read was tried and failed, so its venues are `unreadable` (refused /
    robots), never `not_yet_checked` and never `checked_none`. Crust & Brew (crustandbrew.com) refused the finder's
    screen on 12-15; its enrolment row read as "checked, no offers" and the answer said "No deals known". Only a whole
    host's key counts (a shared platform's path or a robots page key holds a '/'), and only while it rests: a cleared
    key (until 0) or a rest that ended says nothing, so the site is read again on its schedule."""
    import json
    from datetime import datetime, timezone
    now = time.time() if now is None else now
    for k, v in con.execute("SELECT k, v FROM meta WHERE k LIKE 'ladder:%'"):
        h = k[len("ladder:"):].lower().removeprefix("www.")
        if not h or "/" in h or not v or not v.startswith("{"):
            continue
        try:
            s = json.loads(v)
            until, at = float(s.get("until") or 0), float(s.get("at") or 0)
        except (ValueError, TypeError, AttributeError):
            continue
        why = {"refusal": "refused", "wall": "refused", "never": "refused", "robots": "robots"}.get(s.get("kind"))
        if not why or until <= now or not at:
            continue
        iso = datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")
        e = hosts.setdefault(h, {})
        if _newer(iso, (e.get("bad") or (None, None))[1]):
            e["bad"] = (why, iso)


def _day(iso: str | None) -> str | None:
    return str(iso)[:10] if iso else None


def states(venues: list[dict], deals: list[dict], con=None) -> dict[str, dict]:
    """{venue_id: {state, checked?, why?, brand_offer?, website?}} for each venue (rows of search._nearby: with
    branch_of set on chain branches). deals: read_graph's served rows for the same circle (any filters by the ask
    must NOT have been applied: the state is about the venue, not the words)."""
    from .search import _own_site_host
    served: dict = {}
    brands: set = set()
    for d in deals:
        v = d.get("venue") or {}
        if d.get("scope") == "venue" and not d.get("chain"):
            t = d.get("page_checked") or d.get("last_checked")
            vid = d.get("venue_id") or v.get("venue_id")
            if vid and (vid not in served or _newer(t, served[vid])):
                served[vid] = t
        else:
            b = d.get("brand_key") or v.get("branch_of") or v.get("brand_key")
            if b:
                brands.add(b)
    idx = host_index()
    out: dict = {}
    need_held = []
    for v in venues:
        vid = v.get("venue_id")
        if vid in served:
            out[vid] = {"state": "deal_served", **({"checked": _day(served[vid])} if served[vid] else {})}
            continue
        if v.get("branch_of"):
            out[vid] = {"state": "chain_branch", "brand_offer": v["branch_of"] in brands}
            continue
        web = (v.get("website") or "").strip()
        h = _own_site_host(web) if web else None
        if not h:
            out[vid] = {"state": "no_website_on_file", **({"website": "social_or_directory"} if web else {})}
            continue
        e = idx.get(h) or {}
        if e.get("offer") or e.get("wording"):
            at = max(t for t in (e.get("offer"), e.get("wording")) if t)
            out[vid] = {"state": "offer_wording_unconfirmed", "checked": _day(at)}
        elif e.get("none"):
            out[vid] = {"state": "checked_none", "checked": _day(e["none"])}
        elif e.get("bad"):
            why, at = e["bad"]
            out[vid] = {"state": "unreadable", "why": why, "checked": _day(at)}
        else:
            out[vid] = {"state": "not_yet_checked"}
        need_held.append(vid)
    # active local rows that none of them is served (held on doubt, tier unserved): offers were read, not confirmed
    if need_held:
        try:
            con = con or store.connect()
            for i in range(0, len(need_held), 500):
                chunk = need_held[i:i + 500]
                for vid, at in con.execute(
                        f"SELECT venue_id, MAX(last_checked) FROM deals WHERE status='active' AND scope='venue' AND "
                        f"venue_id IN ({','.join('?' * len(chunk))}) GROUP BY venue_id", chunk):
                    s = out.get(vid)
                    if s and s["state"] != "offer_wording_unconfirmed":
                        out[vid] = {"state": "offer_wording_unconfirmed", "why": "held",
                                    **({"checked": _day(at)} if at else {})}
        except sqlite3.Error:
            pass
    return out


def counts(st: dict[str, dict]) -> dict[str, int]:
    c = {k: 0 for k in STATES}
    for s in st.values():
        c[s["state"]] += 1
    return c


def listing(venues: list[dict], st: dict[str, dict], n: int, clean=None) -> list[dict]:
    """The nearest n venues with their state (venues come nearest first), for a calling agent. clean: the served-text
    cleaner for names (map text is third-party data)."""
    out = []
    for v in venues[:n]:
        s = st.get(v.get("venue_id"))
        if not s:
            continue
        name = clean(v.get("name")) if clean else str(v.get("name") or "")[:80]
        out.append({"venue_id": v.get("venue_id"), "name": name,
                    "distance_m": v.get("distance_m"), **({"kind": v["amenity"]} if v.get("amenity") else {}), **s})
    return out


_PART = {"not_yet_checked": ("has a website we have not read", "have websites we have not read"),
         "no_website_on_file": ("has no website found yet", "have no website found yet"),
         "chain_branch": ("is a chain branch", "are chain branches"),
         "checked_none": ("showed no deals when read", "showed no deals when read"),
         "offer_wording_unconfirmed": ("mentions offers we have not listed", "mention offers we have not listed"),
         "unreadable": ("has a site we could not read", "have sites we could not read"),
         "deal_served": ("has a deal listed here", "have deals listed here")}       # (per-state words, for listings)
CHECKED = ("deal_served", "offer_wording_unconfirmed", "checked_none")     # the venue's own site was read for offers


def around(c: dict[str, int], near: str, short: bool = False, compact: bool = False) -> str | None:
    """The count sentence of an area with no local deal in the answer (review of #99: it always accounts for EVERY
    place in the circle, in three groups: chain branches, places whose own site was read for offers (CHECKED) and the
    rest, not checked: no website found yet, a site not read, a site we could not read). "of 100 places to eat or drink
    within 2.5 km, 13 are chain branches and none of the other 87 has been checked for deals yet". The first version
    named up to three of the seven states and, short of room, only the unread one: "Of 100 places within 1.6 mi, 26
    have websites we have not read" left 74 unexplained (here: none of them read either). short: "of 100 places within
    2.5 km, ...". compact, when room is shortest: "100 places within 2.5 km: 13 chain branches and 87 not checked yet".
    None when the circle holds no venue."""
    total = sum(c.values())
    if not total:
        return None
    chain = c.get("chain_branch", 0)
    checked = sum(c.get(k, 0) for k in CHECKED)
    other = total - chain
    rest = other - checked
    was = lambda n: "was" if n == 1 else "were"  # noqa: E731
    if compact and total > 1:
        parts = [p for n, p in ((chain, f"{chain} chain branch{'es' if chain != 1 else ''}"),
                                (checked, f"{checked} checked for deals"), (rest, f"{rest} not checked yet")) if n]
        if len(parts) > 1:
            return f"{total} places within {near}: " + ", ".join(parts[:-1]) + " and " + parts[-1]
    what = "place" + ("" if short or compact else " to eat or drink")
    if total == 1:
        return f"the one {what} within {near} " + ("is a chain branch" if chain else
                                                     "was checked for deals" if checked else
                                                     "has not been checked for deals yet")
    whats = "places" + ("" if short or compact else " to eat or drink")
    every = "both" if total == 2 else f"all {total}"
    if chain == total:
        return f"{every} {whats} within {near} are chain branches"
    if not chain:
        if not checked:
            return (f"none of the {total} {whats} within {near} has been checked for deals yet" if total > 2 else
                    f"neither of the 2 {whats} within {near} has been checked for deals yet")
        if checked == total:
            return f"{every} {whats} within {near} were checked for deals"
        return f"only {checked} of the {total} {whats} within {near} {was(checked)} checked for deals"
    head = f"of {total} {whats} within {near}, {chain} {'is a chain branch' if chain == 1 else 'are chain branches'} and "
    if other == 1:
        return head + ("the other one was checked for deals" if checked else "the other one has not been checked for deals yet")
    if not checked:
        return head + (f"none of the other {other} has been checked for deals yet" if other > 2 else
                       "neither of the other 2 has been checked for deals yet")
    if checked == other:
        return head + (f"the other {other} were checked for deals" if other > 2 else "both others were checked for deals")
    return head + f"only {checked} of the other {other} {was(checked)} checked for deals"


# ---------------------------------------------------------------- the nearest checked local deal

_NEAR: dict = {"until": 0.0, "db": None, "grid": {}}
_NEAR_LOCK = threading.Lock()
NEAREST_MAX_M = 40_000           # (review of #99; 80 km before) about 25 mi, a half-hour drive: beyond it a "nearest
                                 # deal" is no help to the person, and on foot even this is a drive (said so)
NEAREST_VENUES = 3               # venues with a served row read for the pick, nearest first
NEAREST_READS = 10               # candidate venues looked at, at most (a held venue serves nothing)


def _grid() -> dict:
    """{(floor lat, floor lon): [(lat, lon, venue_id)]} of independent venues with an active local row whose tier is
    not `unserved`: where a checked local deal may be served. Rebuilt every INDEX_TTL_S."""
    db = os.environ.get("DEALFINDER_ATLAS_DB")
    now = time.monotonic()
    if _NEAR["until"] > now and _NEAR["db"] == db:
        return _NEAR["grid"]
    with _NEAR_LOCK:
        if _NEAR["until"] > now and _NEAR["db"] == db:
            return _NEAR["grid"]
        grid: dict = {}
        try:
            for vid, la, lo in store.connect().execute(
                    "SELECT DISTINCT v.venue_id, v.lat, v.lon FROM deals d JOIN venues v ON v.venue_id = d.venue_id "
                    "LEFT JOIN deal_tier t ON t.deal_id = d.deal_id WHERE d.status='active' AND d.scope='venue' AND "
                    "COALESCE(t.tier, '') != 'unserved' AND COALESCE(t.src, 'page') != 'osm'"):
                grid.setdefault((math.floor(la), math.floor(lo)), []).append((la, lo, vid))
        except sqlite3.Error:
            grid = {}
        _NEAR.update(until=now + INDEX_TTL_S, db=db, grid=grid)
        return grid


def nearest_candidates(lat: float, lon: float, beyond_m: float, skip: set, n: int = NEAREST_READS,
                       max_m: float = NEAREST_MAX_M) -> list[tuple[float, float, float, str]]:
    """Up to n (distance_m, lat, lon, venue_id) of venues that may serve a local deal, nearest first, farther than
    beyond_m and within max_m, not in skip."""
    grid = _grid()
    if not grid:
        return []
    reach = int(math.ceil(max_m / 111_000 / max(0.2, math.cos(math.radians(lat))))) + 1
    i0, j0 = math.floor(lat), math.floor(lon)
    got = []
    for di in range(-int(math.ceil(max_m / 111_000)) - 1, int(math.ceil(max_m / 111_000)) + 2):
        for dj in range(-reach, reach + 1):
            for la, lo, vid in grid.get((i0 + di, j0 + dj), ()):
                if vid in skip:
                    continue
                d = store.haversine_m(lat, lon, la, lo)
                if beyond_m < d <= max_m:
                    got.append((d, la, lo, vid))
    got.sort()
    return got[:n]


# ---------------------------------------------------------------- the demand log

DEMAND_DEG = 0.1                 # grid cell: 0.1 degree (about 11 km north-south), coarser than the request log's 0.01
DEMAND_KEEP_DAYS = 90            # rows older than this are deleted (on write, once a day per process; jobs housekeep)
DEMAND_KINDS = ("any", "happy_hour", "breakfast", "brunch", "lunch", "dinner", "late_night", "drinks", "food",
                "coffee", "dessert", "item")
_PRUNED: dict = {"day": None, "db": None}
# (review of #99) at most this many (cell, kind) rows are started per UTC day by one serving process: asks from random
# points (a scraper, a test loop) can no longer grow the table without bound; at 90 days' retention that is 1.8M rows
# (about 100 MB) at the very worst, and a normal day starts a few hundred. A row already started still counts every ask
DEMAND_NEW_KEYS_DAY = 20_000
_KEYS: dict = {"day": None, "db": None, "keys": set()}


AROUND_RX = (r"\b(?:of \d+|the one|all \d+|none of the \d+|only \d+ of the \d+) places? (?:to eat or drink )?"
             r"within ")                                       # the count sentence, as `say` carries it


def demand_enabled() -> bool:
    return _switch("ATLAS_DEMAND_LOG")


def demand_cell(lat: float, lon: float) -> str:
    """'<i>_<j>': the 0.1-degree grid square of a point (its south-west corner is i/10, j/10)."""
    return f"{math.floor(lat / DEMAND_DEG)}_{math.floor(lon / DEMAND_DEG)}"


def demand_kind(intent: dict | None) -> str:
    """One word of a closed vocabulary for what was asked (never the person's words, never an item's name)."""
    it = intent or {}
    if it.get("daypart_source") == "text" and it.get("dayparts"):
        return it["dayparts"][0] if it["dayparts"][0] in DEMAND_KINDS else "any"
    if it.get("items") or it.get("cuisines"):
        return "item"
    cats = [c for c in it.get("categories") or [] if c in DEMAND_KINDS]
    return cats[0] if cats else "any"


def demand_rows(lat: float, lon: float, intent: dict | None, unread: int, day: str) -> list[tuple]:
    """[(cell, day, kind, unread)], or [] when today's DEMAND_NEW_KEYS_DAY new rows are used up. (review of #99) No
    time of day is kept: the first version stored `last_at` to the second, which in a quiet cell dated one person's
    ask."""
    key = (demand_cell(lat, lon), demand_kind(intent))
    db = os.environ.get("DEALFINDER_ATLAS_DB")
    if _KEYS["day"] != day or _KEYS["db"] != db:
        _KEYS.update(day=day, db=db, keys=set())
    keys = _KEYS["keys"]
    if key not in keys:
        if len(keys) >= DEMAND_NEW_KEYS_DAY:
            return []
        keys.add(key)
    return [(key[0], day, key[1], int(unread))]


DEMAND_SQL = ("INSERT INTO demand_cell (cell, day, kind, asks, unread) VALUES (?,?,?,1,?) "
              "ON CONFLICT(cell, day, kind) DO UPDATE SET asks = asks + 1, unread = MAX(unread, excluded.unread)")


def prune_due(day: str) -> bool:
    """True once a UTC day per process and store: the caller then deletes rows older than DEMAND_KEEP_DAYS."""
    db = os.environ.get("DEALFINDER_ATLAS_DB")
    if _PRUNED["day"] == day and _PRUNED["db"] == db:
        return False
    _PRUNED.update(day=day, db=db)
    return True


def prune_sql(day: str) -> tuple[str, list[tuple]]:
    from datetime import date, timedelta
    cut = (date.fromisoformat(day) - timedelta(days=DEMAND_KEEP_DAYS)).isoformat()
    return "DELETE FROM demand_cell WHERE day < ?", [(cut,)]


def most_asked(con, days: int = 30, limit: int = 50) -> list[dict]:
    """For a later job: the most-asked grid cells with unread venue sites in the last `days` days."""
    from datetime import datetime, timedelta, timezone
    cut = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()      # rows are dated by UTC day
    return [{"cell": r[0], "asks": r[1], "unread": r[2], "last_day": r[3],
             "lat": (int(r[0].split("_")[0]) + 0.5) * DEMAND_DEG, "lon": (int(r[0].split("_")[1]) + 0.5) * DEMAND_DEG}
            for r in con.execute("SELECT cell, SUM(asks), MAX(unread), MAX(day) FROM demand_cell WHERE day >= ? "
                                 "GROUP BY cell ORDER BY SUM(asks) DESC, MAX(unread) DESC LIMIT ?", (cut, limit))]
