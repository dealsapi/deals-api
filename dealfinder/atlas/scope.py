"""Coverage scope: the 50 US states and DC (2026-11-27, docs/DECISIONS.md "US-only scope").

An audit on 2026-11-27 found venues and served deals in London, Dublin, Sydney, Wellington, Toronto and Paris: the
2026-11-10 world-point test asks ran the ask-time discovery of the day (removed 2026-11-24) and nothing checked the
country on the ask, the map load or the deal write; the morning refresh then kept re-reading those venues' pages.
Map loads around US border cities (Detroit, El Paso, Laredo) also stored venues across the border.

`in_us(lat, lon)` is the one test, offline and fast (microseconds):
  1. the point's IANA time zone (tzfpy, the polygons of timezone-boundary-builder, built from OpenStreetMap's
     boundaries) is one of the US states' zones. US territories have their own zones (America/Puerto_Rico,
     Pacific/Guam, America/St_Thomas, Pacific/Pago_Pago, Pacific/Saipan, Pacific/Midway ...), so they are OUT of
     scope for now; so is a point at sea (an Etc/GMT zone).
  2. else, the point lies inside a bundled U.S. Census outline: a state of data/seed/state_bounds.json (TIGER/Line
     2024, state waters included; 15 states, Texas among them) or one of the 200 cities of data/seed/city_bounds.json
     (cartographic place boundaries 2024; San Diego, El Paso, Laredo, Detroit, Buffalo, Seattle among them). This
     only adds points the simplified zone polygons put a few hundred metres over the border.
Limits: within a few hundred metres of the Canadian or Mexican border, outside the bundled Census outlines, the zone
polygons can put a point on the wrong side (in the 2026-11-27 store no venue was within that distance on the wrong
side: every venue the zone test put abroad had a foreign address or lay in a foreign city, and every venue inside a
bundled Census place tested US). Point Roberts, WA and the Northwest Angle, MN have US zones.

The store side (`jobs drop-non-us`): venues outside the scope are marked in `venue_out_of_scope` with what was done
(their active deals retired to 'expired', their pages taken off the refresh and the rescreen by page_watch error
'out_of_scope', the previous outcome, error and needs_extract kept on the mark). Store only: nothing is fetched. Owner
overrides (deal_override) are left in place. Idempotent: a second run finds nothing to do. (review of #76) The
retirements go through writer.set_status (a deal_change row, source 'drop-non-us'); writer.set_status never puts a
deal at such a venue back to active; the screen (screen._pending) skips such venues; the table is in store.SCHEMA;
`--undo` lifts marks (the venues that now test in the US, or named ones) and restores their pages and deals.
"""
from __future__ import annotations

import json
import math
import time
from functools import lru_cache
from pathlib import Path

from .once import read_once

US_ZONES = frozenset((
    "America/New_York", "America/Detroit", "America/Chicago", "America/Menominee", "America/Denver", "America/Boise",
    "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "America/Juneau", "America/Sitka",
    "America/Metlakatla", "America/Yakutat", "America/Nome", "America/Adak", "Pacific/Honolulu",
    "US/Eastern", "US/Central", "US/Mountain", "US/Pacific", "US/Alaska", "US/Hawaii", "US/Arizona", "US/Michigan",
    "US/East-Indiana", "US/Indiana-Starke", "US/Aleutian", "Navajo"))
US_ZONE_PREFIXES = ("America/Indiana/", "America/Kentucky/", "America/North_Dakota/")
TABLE = "venue_out_of_scope"
PAGE_ERROR = "out_of_scope"          # page_watch.error: neither refresh.targets nor rescreen.candidates selects it
SOURCE = "drop-non-us"               # deal_change.source of the job's retirements (review of #76)
SAY = "Atlas covers the 50 US states and DC only; this point is outside them, so no deals are served here."
SEED = Path(__file__).resolve().parents[2] / "data" / "seed"


def _tz(lat: float, lon: float) -> str | None:
    """The point's IANA zone, '' at sea; None when the zone library is missing."""
    try:
        import tzfpy
    except Exception:  # noqa: BLE001
        return None
    try:
        return tzfpy.get_tz(lon, lat) or ""
    except Exception:  # noqa: BLE001
        return ""


def us_zone(tz: str | None) -> bool:
    return bool(tz) and (tz in US_ZONES or tz.startswith(US_ZONE_PREFIXES))


@lru_cache(maxsize=1)
def _census() -> list:
    """[(bbox, rings)] per bundled Census outline (the drink-law states, then the 200 cities); bbox is
    (west, south, east, north); rings as ontology._inside takes them."""
    out = []
    try:
        from . import ontology
        for rings in ontology._state_rings().values():
            if rings:
                out.append(((min(b[0] for b, _ in rings), min(b[1] for b, _ in rings),
                             max(b[2] for b, _ in rings), max(b[3] for b, _ in rings)), rings))
    except Exception:  # noqa: BLE001 - the zone test still answers
        pass
    try:
        cities = json.loads((SEED / "city_bounds.json").read_text())["cities"]
        for c in cities.values():
            rings = [((min(x for x, _ in r), min(y for _, y in r), max(x for x, _ in r), max(y for _, y in r)), r)
                     for r in c.get("rings") or [] if r]
            if rings:
                out.append(((min(b[0] for b, _ in rings), min(b[1] for b, _ in rings),
                             max(b[2] for b, _ in rings), max(b[3] for b, _ in rings)), rings))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return out


def in_census(lat: float, lon: float) -> bool:
    """Inside a bundled U.S. Census outline (a drink-law state or one of the 200 cities)."""
    from . import ontology
    for (w, s, e, n), rings in _census():
        if w <= lon <= e and s <= lat <= n and ontology._inside(lat, lon, rings):
            return True
    return False


def _rough_us(lat: float, lon: float) -> bool:
    """Only when the zone library is missing: boxes around the lower 48, Alaska and Hawaii (generous; a broken
    install must not drop the whole country)."""
    return (24.3 <= lat <= 49.5 and -125.0 <= lon <= -66.8) or (51.0 <= lat <= 71.6 and (lon <= -129.9 or lon >= 172.0)) \
        or (18.8 <= lat <= 22.4 and -160.4 <= lon <= -154.7)


@lru_cache(maxsize=262144)
def _in_us(lat: float, lon: float) -> bool:
    tz = _tz(lat, lon)
    if tz is None:
        return _rough_us(lat, lon)
    if us_zone(tz):
        return True
    return in_census(lat, lon)


def in_us(lat, lon) -> bool:
    """True when the point is in one of the 50 US states or DC (see the module docstring for how and its limits).
    A missing or unreadable coordinate is False."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(la) and math.isfinite(lo)) or not (-90 <= la <= 90):
        return False
    lo = ((lo + 180.0) % 360.0) - 180.0
    return _in_us(round(la, 5), round(lo, 5))


def where(lat, lon) -> str:
    """A short label for a report: the country code (venues.country_of) or the zone; 'sea' at sea."""
    try:
        from . import venues
        c = venues.country_of(float(lat), float(lon))
        if c:
            return c
    except Exception:  # noqa: BLE001
        pass
    tz = _tz(float(lat), float(lon))
    return tz or "sea"


# ---------------------------------------------------------------- the store's marks

def ensure_table(con) -> None:
    con.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (venue_id TEXT PRIMARY KEY, country TEXT, marked_at TEXT, "
                "deals TEXT, pages TEXT)")


_MARKED: dict = {"at": 0.0, "ids": frozenset(), "key": None}


def marked(con) -> frozenset:
    """Venue ids marked out of scope (re-read at most once a minute and whenever the DB file changes)."""
    import os
    key = os.environ.get("DEALFINDER_ATLAS_DB")

    def fill():
        try:
            ids = frozenset(r[0] for r in con.execute(f"SELECT venue_id FROM {TABLE}"))
        except Exception:  # noqa: BLE001 - a store without the table: nothing marked
            ids = frozenset()
        _MARKED.update(at=time.monotonic(), ids=ids, key=key)
    here = lambda: _MARKED["at"] and _MARKED["key"] == key  # noqa: E731
    read_once(_MARKED, lambda: here() and time.monotonic() - _MARKED["at"] <= 60, here, fill)
    return _MARKED["ids"]


def forget_marks() -> None:
    _MARKED.update(at=0.0, ids=frozenset(), key=None)


def serves(con, venue: dict) -> bool:
    """The serving guard: the venue is inside the scope and not marked out of it."""
    return in_us(venue.get("lat"), venue.get("lon")) and venue.get("venue_id") not in marked(con)


def keep(con, venues: list[dict]) -> list[dict]:
    """The venues `serves` keeps (search._nearby: the map an answer is built on)."""
    m = marked(con)
    return [v for v in venues if v.get("venue_id") not in m and in_us(v.get("lat"), v.get("lon"))]


def venue_out(con, venue_id: str | None) -> bool:
    """For a write: the stored venue lies outside the scope (or is marked). An unknown venue id is not refused here."""
    if not venue_id:
        return False
    try:
        r = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return False
    if r is None:
        return False
    if not in_us(r[0], r[1]):
        return True
    try:
        return con.execute(f"SELECT 1 FROM {TABLE} WHERE venue_id=?", (venue_id,)).fetchone() is not None
    except Exception:  # noqa: BLE001 - no table yet
        return False


def drop_non_us(con, apply: bool = False, sample: int = 0) -> dict:
    """`jobs drop-non-us`: find every venue outside the scope; with apply, mark it, retire its active deals
    ('expired') and take its pages off the refresh and the rescreen. A page another, in-scope venue's active deal
    cites is left as it is. Owner overrides are never touched. Counts by country; `sample` venues listed."""
    from . import store, writer
    if apply:
        ensure_table(con)
    try:            # (review of #76) a dry run writes nothing, not even the table
        have = {r[0] for r in con.execute(f"SELECT venue_id FROM {TABLE}")}
    except Exception:  # noqa: BLE001 - no table yet: nothing marked
        have = set()
    out_ids: dict[str, dict] = {}
    for r in con.execute("SELECT venue_id, name, lat, lon, addr FROM venues"):
        if not in_us(r[2], r[3]):
            out_ids[r[0]] = {"venue_id": r[0], "name": r[1], "lat": r[2], "lon": r[3], "addr": r[4]}
    by_country: dict[str, dict] = {}
    deals_by: dict[str, list[str]] = {}
    for did, vid in con.execute("SELECT deal_id, venue_id FROM deals WHERE status='active' AND scope='venue'"):
        if vid in out_ids:
            deals_by.setdefault(vid, []).append(did)
    pages_by: dict[str, list[tuple]] = {}
    for url, owner, outcome, error, nx in con.execute(
            "SELECT url, owner, outcome, error, needs_extract FROM page_watch WHERE scope='venue' AND owner IS NOT NULL"):
        if owner in out_ids and error != PAGE_ERROR:
            # (review of #76) needs_extract kept too, so `--undo` puts the page back exactly
            pages_by.setdefault(owner, []).append((url, outcome, error, nx))
    cited_in = set()
    urls = [u for ps in pages_by.values() for u, *_ in ps]
    for i in range(0, len(urls), 500):
        q = urls[i:i + 500]
        for u, vid in con.execute(
                "SELECT e.url, d.venue_id FROM evidence e JOIN deals d ON d.deal_id=e.deal_id WHERE d.status='active' "
                f"AND d.scope='venue' AND e.url IN ({','.join('?' * len(q))})", q):
            if vid not in out_ids:
                cited_in.add(u)
    overrides = set()
    try:
        overrides = {r[0] for r in con.execute("SELECT DISTINCT venue_id FROM deal_override") if r[0] in out_ids}
    except Exception:  # noqa: BLE001
        pass
    for vid, v in out_ids.items():
        v["country"] = where(v["lat"], v["lon"])
        c = by_country.setdefault(v["country"], {"venues": 0, "new_marks": 0, "with_deals": 0, "deals": 0, "pages": 0})
        c["venues"] += 1
        c["new_marks"] += vid not in have
        c["with_deals"] += bool(deals_by.get(vid))
        c["deals"] += len(deals_by.get(vid, ()))
        c["pages"] += sum(1 for u, *_ in pages_by.get(vid, ()) if u not in cited_in)
    res = {"apply": apply, "venues_out": len(out_ids), "already_marked": len(have & set(out_ids)),
           "to_mark": len(set(out_ids) - have), "deals_to_retire": sum(len(x) for x in deals_by.values()),
           "venues_with_deals": sum(1 for x in deals_by.values() if x),
           "pages_to_stop": sum(1 for ps in pages_by.values() for u, *_ in ps if u not in cited_in),
           "pages_kept_cited_by_us_deal": len(cited_in), "venues_with_owner_overrides_left": len(overrides),
           "by_country": dict(sorted(by_country.items(), key=lambda kv: -kv[1]["venues"]))}
    if sample:
        ranked = sorted(out_ids.values(), key=lambda v: (-len(deals_by.get(v["venue_id"], ())), v["venue_id"]))
        res["sample"] = [{**v, "deals": len(deals_by.get(v["venue_id"], ()))} for v in ranked[:sample]]
    if not apply:
        return res
    now = store.now_iso()
    with con:
        for vid, v in out_ids.items():
            dids = deals_by.get(vid, [])
            pages = [p for p in pages_by.get(vid, []) if p[0] not in cited_in]
            for did in dids:
                # (review of #76) through the one writer, so each retirement is a deal_change row (source
                # drop-non-us) like every other status change, and `--undo` can tell its own retirements apart
                writer.set_status(con, did, "expired", source=SOURCE, reason=PAGE_ERROR, checked_at=now)
            for u, *_ in pages:
                con.execute("UPDATE page_watch SET error=?, outcome='screened_none', needs_extract=0 WHERE url=?",
                            (PAGE_ERROR, u))
                con.execute("UPDATE page_reread SET done_at=?, result=? WHERE url=? AND done_at IS NULL",
                            (now, PAGE_ERROR, u))
            old = con.execute(f"SELECT deals, pages FROM {TABLE} WHERE venue_id=?", (vid,)).fetchone()
            if old is None:
                con.execute(f"INSERT INTO {TABLE} (venue_id, country, marked_at, deals, pages) VALUES (?,?,?,?,?)",
                            (vid, v["country"], now, json.dumps(dids), json.dumps(pages)))
            elif dids or pages:      # a later run (a deal or page added since): kept with what was there
                con.execute(f"UPDATE {TABLE} SET deals=?, pages=? WHERE venue_id=?",
                            (json.dumps(json.loads(old[0] or "[]") + dids), json.dumps(json.loads(old[1] or "[]") + pages), vid))
    forget_marks()
    res["marked"] = res["to_mark"]
    res["retired"] = res["deals_to_retire"]
    res["pages_stopped"] = res["pages_to_stop"]
    return res


def undo_drop(con, venue_ids: list[str] | None = None, apply: bool = False) -> dict:
    """(review of #76) `jobs drop-non-us --undo`: lift marks. By default only the marked venues that now test inside
    the scope (a corrected `in_us`); `venue_ids` names marks to lift whatever they test (the guards at the deal write
    and the ask still hold for a venue outside the US). For each: the mark is deleted, each page whose page_watch
    error is still 'out_of_scope' gets its kept outcome, error and needs_extract back, its page_reread rows closed by
    the drop are reopened, and each retired deal still 'expired' whose latest change is this job's retirement is put
    back to 'active'. Store only. Dry run (counts) unless apply."""
    from . import writer
    try:
        rows = con.execute(f"SELECT venue_id, deals, pages FROM {TABLE}").fetchall()
    except Exception:  # noqa: BLE001 - no table: nothing was ever dropped
        rows = []
    want = set(venue_ids or ())
    pick = []
    for vid, deals, pages in rows:
        if want:
            if vid in want:
                pick.append((vid, deals, pages))
            continue
        v = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (vid,)).fetchone()
        if v is not None and in_us(v[0], v[1]):
            pick.append((vid, deals, pages))
    res = {"apply": apply, "marked": len(rows), "to_lift": len(pick), "unknown_ids": sorted(want - {r[0] for r in rows}),
           "pages_to_restore": 0, "deals_to_restore": 0}
    plans = []
    for vid, deals, pages in pick:
        ps = [p for p in json.loads(pages or "[]") if con.execute(
            "SELECT 1 FROM page_watch WHERE url=? AND error=?", (p[0], PAGE_ERROR)).fetchone()]
        ds = []
        for did in json.loads(deals or "[]"):
            st = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()
            last = con.execute("SELECT source FROM deal_change WHERE old_deal_id=? ORDER BY at DESC LIMIT 1",
                               (did,)).fetchone()
            if st and st[0] == "expired" and last and last[0] == SOURCE:
                ds.append(did)
        plans.append((vid, ps, ds))
        res["pages_to_restore"] += len(ps)
        res["deals_to_restore"] += len(ds)
    if not apply:
        return res
    with con:
        for vid, ps, ds in plans:
            con.execute(f"DELETE FROM {TABLE} WHERE venue_id=?", (vid,))
            forget_marks()
            for p in ps:
                nx = p[3] if len(p) > 3 else 0
                con.execute("UPDATE page_watch SET outcome=?, error=?, needs_extract=? WHERE url=? AND error=?",
                            (p[1], p[2], nx or 0, p[0], PAGE_ERROR))
                con.execute("UPDATE page_reread SET done_at=NULL, result=NULL WHERE url=? AND result=?", (p[0], PAGE_ERROR))
            for did in ds:
                writer.set_status(con, did, "active", source=SOURCE + " --undo", reason="mark lifted")
    forget_marks()
    res.update(lifted=len(plans), pages_restored=res["pages_to_restore"], deals_restored=res["deals_to_restore"])
    return res


def add_parser(sub) -> None:
    x = sub.add_parser("drop-non-us", help="venues outside the 50 US states and DC (atlas/scope.py): mark them out of "
                                           "scope, retire their active deals, take their pages off the refresh and "
                                           "the rescreen. Store only, no fetch, no LLM; owner overrides left in "
                                           "place; idempotent. Dry run (counts) unless --apply")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="write the marks and retirements")
    g.add_argument("--dry-run", action="store_true", help="counts only (the default)")
    x.add_argument("--sample", type=int, default=0, help="list this many venues of the drop list")
    x.add_argument("--undo", action="store_true", help="lift marks instead (review of #76): the marked venues that now "
                                                       "test in the US, or those named by --venue; dry run unless --apply")
    x.add_argument("--venue", action="append", default=[], help="with --undo: a marked venue id to lift (repeatable)")


def cli(a) -> int:
    from . import store
    if getattr(a, "undo", False):
        out = undo_drop(store.connect(), venue_ids=a.venue or None, apply=bool(a.apply))
    else:
        out = drop_non_us(store.connect(), apply=bool(a.apply), sample=a.sample)
    print(json.dumps(out, default=str, ensure_ascii=False))
    return 0
