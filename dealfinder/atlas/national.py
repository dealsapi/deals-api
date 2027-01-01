"""National onboarding and coverage (`jobs national plan|run|status`, `jobs coverage`; docs/DECISIONS.md
"2026-12-14: Foursquare OS Places layer and the national onboarding loop").

The goal is every restaurant and bar venue in the US on the map with its deals kept current. `jobs onboard` already
reads one area at a time (its boundary, map tiles from the local OSM extract with the Overture and Foursquare layers,
every own website screened once, offer pages enrolled for the morning refresh). This module decides which areas, in
what order, and runs them without a person:

* **Queue** (`build_queue`): every Census 2024 place (cities, towns and CDPs; 32,000 boundaries in the national file
  onboard.census_file already uses), counted with the food and drink venues of the local OSM extract and the
  Foursquare US extract that fall inside it; then the ground no place covers, as 0.12-degree blocks (layers.region_of)
  with venues in them. (2026-12-15) Every place of 100,000+ people comes first, largest first (data/seed/
  place_pop_100k.json: Census Vintage 2024 estimates, 342 places; the owner's bar is any random US city of that size).
  The rest is ordered by expected venue websites (max of the two sources' counts), most first: venue counts
  are measured where the venues are; the Census cartographic file carries no population, and population only stands
  in for venue density. (2026-12-22) The areas of the largest metros come before all of that (`metro_rank`), and an
  area never read before one already read (`to_read`). Written to QUEUE (data/cache/national/queue.json), rebuilt when
  older than QUEUE_MAX_AGE_D.
* **Loop** (`run`): the areas not yet complete, in queue order, PARALLEL at a time through onboard.run_parallel (one
  process, every crawl rule of livefetch / verify._get unchanged: robots.txt, honest User-Agent, per-host pace and
  Crawl-delay, per-/24 slots and spacing, the refusal ladder). No batch starts in the QUIET window
  (2026-12-21: a finished area is replaced at once from the queue, onboard.run_parallel's feed). (2026-12-26) It runs
  beside the morning job: its own lock, and the limits per host and per /24 are shared between processes (livefetch);
  a job that needs the store alone goes between two slices (onboard.alone). The store is
  backed up (jobs.backup_db) once a UTC day. Runs until the queue, `--hours` (default DEFAULT_HOURS) or
  `--max-areas` is done, or the model's usage limit answers (a model failure is never a verdict).
* **Maintenance** (`maintain`, 2026-12-15): once every queue area is onboarded, a run spends at most MAINT_HOURS a
  UTC day on the rescreen slice, the stale-site finder and the areas whose map gained venues, then ends.
* **Coverage** (`coverage`, `jobs coverage`): national and per onboarded area: venues on the map, with an own website,
  sites screened, venues with active deals, and the freshness of their deals; the national line against the US
  universe the queue counts. data/reports/coverage-<day>.md and .json.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import llm
from ..switches import switch as _switch
from . import onboard as O, room, store, venues as V

ROOT = V.ROOT
QUEUE = Path(os.environ.get("ATLAS_NATIONAL_QUEUE") or ROOT / "data" / "cache" / "national" / "queue.json")
BIG_CITIES = ROOT / "data" / "seed" / "place_pop_100k.json"   # Census places of 100k+ (ops/seeds/build_place_pop.py)
# (2026-12-16) areas the queue takes before the 100k+ places, in file order (cities a test or the owner named, and the
# metros picked to onboard next); the metros of its `priority` cities lead the queue (metro_rank). An entry already
# onboarded is skipped like any other
FIRST = Path(os.environ.get("ATLAS_NATIONAL_FIRST") or ROOT / "data" / "seed" / "national_first.json")
# (2026-12-22, the owner: a city is its metro area, not its city limits) Census metropolitan areas, most people first
METROS = ROOT / "data" / "seed" / "metros.json"               # (ops/seeds/build_metros.py)
TOP_METROS = 100                # the queue takes this many first, after those of the priority cities (FIRST)
QUEUE_MAX_AGE_D = 35
MAINT_HOURS = float(os.environ.get("ATLAS_NATIONAL_MAINT_HOURS") or 3)   # maintenance mode's budget a UTC day
# shares of that budget: the rescreen's daily slice, then the stale-site finder, then the areas with new venues
MAINT_SHARES = {"rescreen": 0.45, "find_sites": 0.2}
DONE_SHARE = 0.95               # an area with this share of its sites screened counts as onboarded
RETRY_D = 7                     # ... and the loop takes it again (its leftover sites) after this many days
LEFTOVER_EVERY = 4               # one area in so many is one opened before, while there are areas never opened
# (2026-12-16) an area whose last run read its whole pool uncut and found next to nothing left to read (at most this
# many sites, or SETTLED_SHARE of its sites) is "settled": its leftovers are refused, dead or resting sites, and it
# also waits RETRY_D days. On 12-16, 76 areas under 95% had ended their last run uncut; each run took them again
# first (Jacksonville: 336 s for 1 site read) before any new city
SETTLED_READ = 5
SETTLED_SHARE = 0.02            # the OSM extract is rebuilt every ~18-24 days and Foursquare monthly
BLOCK_MIN_VENUES = 5            # a block outside every Census place joins the queue with this many (in a top metro: any)
PARALLEL = 4                    # areas at once to start with; more while the Mac has room (room.Slots, LIMITS B63)
LANES = 4                       # slices in flight per area (2 until 2026-12-21; the fetch ceilings B24, B62-B64 are
                                # process-wide and apart, so more lanes overlap model waits, not requests to a host)
FEED = _switch("ATLAS_NATIONAL_FEED")    # a finished area is replaced at once (off: a batch waits for its slowest area)
BATCH = None                    # areas handed to one run_parallel call (default: PARALLEL, one area per lane of it)
DEFAULT_HOURS = 6.0             # a run without --hours stops after this
# local hours no batch starts in (and a batch's stop time stays before): around the morning run (03:00 template)
QUIET = os.environ.get("ATLAS_NATIONAL_QUIET", "02:30-06:00")
FOOD = O.FOOD


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------------------------------------ the queue
class _PlaceIndex:
    """Census places bucketed by the map tiles (venues.TILE_DEG) their bounding box touches: place_of(lat, lon)."""

    def __init__(self, recs):
        self.areas: list = []
        self.by_tile: dict[str, list[int]] = {}
        T = V.TILE_DEG
        for d, rings in recs:
            if not rings:
                continue
            try:
                a = O.Area(rings, d.get("NAME") or "", f"census:{d.get('GEOID')}", "census")
            except ValueError:
                continue
            a.state = d.get("STUSPS") or O._FIPS.get(d.get("STATEFP", ""), "")
            a.lsad = d.get("NAMELSAD") or ""
            i = len(self.areas)
            self.areas.append(a)
            s, w, n, e = a.bbox
            for y in range(math.floor(s / T), math.floor(n / T) + 1):
                for x in range(math.floor(w / T), math.floor(e / T) + 1):
                    self.by_tile.setdefault(f"{y}_{x}", []).append(i)

    def place_of(self, lat: float, lon: float) -> int | None:
        for i in self.by_tile.get(V.tile_of(lat, lon), ()):
            if self.areas[i].contains(lat, lon):
                return i
        return None


def _osm_points(path: str | None = None):
    """(lat, lon, has_website) of every food and drink venue of the local OSM extract."""
    con = sqlite3.connect(f"file:{path or V.EXTRACT}?mode=ro", uri=True)
    try:
        for lat, lon, tags in con.execute("SELECT lat, lon, tags FROM el"):
            t = json.loads(tags or "{}")
            if t.get("place") or not t.get("name"):
                continue
            if t.get("amenity") not in V.AMENITIES and t.get("craft") not in V.CRAFTS:
                continue
            yield lat, lon, bool(t.get("website") or t.get("contact:website"))
    finally:
        con.close()


def _fsq_points(release: str | None):
    from . import fsq
    if not release:
        return
    con = sqlite3.connect(f"file:{fsq.extract_path(release)}?mode=ro", uri=True)
    try:
        yield from ((lat, lon, bool(w)) for lat, lon, w in con.execute("SELECT lat, lon, website FROM place"))
    finally:
        con.close()


def _block_spec(lat: float, lon: float) -> tuple[str, tuple]:
    from . import layers
    s, w, n, e = (round(x, 2) for x in layers.region_of(V.tile_of(lat, lon)))
    return f"bbox:{s},{w},{n},{e}", (s, w, n, e)


def build_queue(osm_path: str | None = None, fsq_release: str | None = None, census_path: Path | None = None,
                out: Path | None = None, log=_log) -> dict:
    """Count both sources' venues per Census place and per uncovered block; write the ordered queue."""
    from . import fsq
    t0 = time.monotonic()
    fsq_release = fsq_release if fsq_release is not None else fsq.latest_local()
    idx = _PlaceIndex(O.census_records(path=census_path))
    log(f"  national: {len(idx.areas):,} Census places indexed ({time.monotonic() - t0:.0f} s)")
    counts: dict[str, dict] = {}

    def add(src: str, lat: float, lon: float, site: bool) -> None:
        i = idx.place_of(lat, lon)
        if i is None:
            spec, box = _block_spec(lat, lon)
            key = "bbox:" + ",".join(str(float(x)) for x in box)
            c = counts.setdefault(key, {"spec": spec, "key": key, "name": f"block {spec[5:]}", "kind": "block"})
        else:
            a = idx.areas[i]
            c = counts.setdefault(a.key, {"spec": a.key, "key": a.key, "name": f"{a.name}, {a.state}",
                                          "kind": "place", "lsad": a.lsad})
        c[src] = c.get(src, 0) + 1
        c["_lat"], c["_lon"] = c.get("_lat", 0) + lat, c.get("_lon", 0) + lon
        if site:
            c[src + "_site"] = c.get(src + "_site", 0) + 1

    n = {"osm": 0, "fsq": 0}
    for lat, lon, site in _osm_points(osm_path):
        add("osm", lat, lon, site)
        n["osm"] += 1
    log(f"  national: {n['osm']:,} OSM venues placed ({time.monotonic() - t0:.0f} s)")
    for lat, lon, site in _fsq_points(fsq_release):
        add("fsq", lat, lon, site)
        n["fsq"] += 1
    log(f"  national: {n['fsq']:,} Foursquare venues placed ({time.monotonic() - t0:.0f} s)")
    rows = []
    for c in counts.values():
        m = c.get("osm", 0) + c.get("fsq", 0)
        c["at"] = [round(c.pop("_lat") / m, 4), round(c.pop("_lon") / m, 4)]      # where its venues are (metro_rank)
        for k in ("osm", "osm_site", "fsq", "fsq_site"):
            c.setdefault(k, 0)
        c["venues_est"] = max(c["osm"], c["fsq"])
        c["sites_est"] = max(c["osm_site"], c["fsq_site"])
        rows.append(c)
    # places first within equal counts: a named city's report reads better than a block's
    rows.sort(key=lambda c: (-c["sites_est"], -c["venues_est"], c["kind"] != "place", c["key"]))
    # the largest metros, then 100k+ places by population, then the rest
    rows = [c for c in order(rows) if c["kind"] != "block" or c["venues_est"] >= BLOCK_MIN_VENUES or c["metro"] is not None]
    q = {"built_at": store.now_iso(), "osm_extract": V._extract_date(osm_path), "fsq_release": fsq_release,
         "points": n, "areas": len(rows), "places": sum(c["kind"] == "place" for c in rows),
         "blocks": sum(c["kind"] == "block" for c in rows),
         "venues_est": sum(c["venues_est"] for c in rows), "sites_est": sum(c["sites_est"] for c in rows),
         "queue": rows}
    path = out or QUEUE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(q))
    tmp.replace(path)
    q["wall_s"] = round(time.monotonic() - t0, 1)
    return q


_THIS_RUN = re.compile(r"^- This run: (\d+) sites read.*; stopped: (.+)$", re.M)
_MAX_SITES = re.compile(r"; max sites (\S+)")


def settled(report: str | None, sites: int | None) -> bool:
    """(2026-12-16) The area's last onboard report says its screen ran to the end (not stopped, no site cap) and read
    next to nothing (SETTLED_READ sites, or SETTLED_SHARE of the area's): another run now would read the same
    refused, dead and resting sites again. A run cut short, or one that still read sites, is not settled."""
    try:
        t = Path(report).read_text(errors="replace") if report else ""
    except OSError:
        return False
    m, cap = _THIS_RUN.search(t), _MAX_SITES.search(t)
    if not m or m.group(2).strip() != "no" or (cap and cap.group(1) not in ("none", "0")):
        return False
    return int(m.group(1)) <= max(SETTLED_READ, SETTLED_SHARE * (sites or 0))


def reopened(con) -> set[str]:
    """(2026-12-22) Areas `jobs unreached` found due sites in (meta reopen:<area_key>, when) and no run took since; a time
    ahead: from then on."""
    return {k for k, in con.execute("SELECT area_key FROM onboarded_area a JOIN meta m ON m.k='reopen:' || a.area_key "
                                    "WHERE m.v > COALESCE(a.last_run_at, '') AND m.v <= ?", (store.now_iso(),))}


def next_crawl_day() -> str:
    from ..livefetch import NET_DAY_H
    t = datetime.now().astimezone()
    t = t.replace(hour=NET_DAY_H, minute=0, second=0, microsecond=0) + timedelta(days=t.hour >= NET_DAY_H)
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def weakest_first(con, q: dict) -> dict[str, int]:
    """(2026-12-25) {reopened area: its turn}: the metros marked `weak` in FIRST, in the file's order, then the queue's
    other metros by the share of their sites made due and not read yet, most first. A reopened area in no such metro has
    no turn. `run` asks once, and reopens again an area with a turn that was cut short: the next run takes it first too."""
    metro = {c["key"]: c["metro"] for c in q["queue"] if c.get("metro") is not None}
    of_tile, sites, due = {}, Counter(), Counter()
    for key, n, tiles in con.execute("SELECT area_key, sites, tiles FROM onboarded_area"):
        if key in metro:
            sites[metro[key]] += n or 0
            of_tile.update(dict.fromkeys(json.loads(tiles or "[]"), metro[key]))
    for lat, lon in con.execute("SELECT v.lat, v.lon FROM page_watch p JOIN venues v ON v.venue_id=p.owner WHERE "
                                "p.scope='venue' AND p.outcome='screened_none' AND p.interval_h=0"):
        due[of_tile.get(V.tile_of(lat, lon))] += 1
    weak = [metro[a["key"]] for a in first_areas() if a.get("weak") and a["key"] in metro]
    turn = list(dict.fromkeys(weak + sorted(sites, key=lambda m: -due[m] / max(sites[m], 1))))
    return {k: turn.index(metro[k]) for k in reopened(con) if k in metro}


def done_areas(con, now: datetime | None = None) -> set[str]:
    """Areas the loop does not take again now: complete, or with DONE_SHARE of their sites screened and a run within
    RETRY_D days. An area stays 'partial' while a few sites are resting or failing; re-reading only those every run
    would keep the loop on the same cities (the 12-15 store: 52 of the 100k+ places partial, most 98-99% screened).
    (2026-12-16) A `settled` area (its last run read its pool to the end and found next to nothing) also waits
    RETRY_D days, whatever its share."""
    now = now or datetime.now(timezone.utc)
    out = set()
    for key, status, sites, screened, last, report in con.execute(
            "SELECT area_key, status, sites, screened, last_run_at, last_report FROM onboarded_area"):
        if status == "complete":
            out.add(key)
            continue
        try:
            recent = last and (now - datetime.fromisoformat(last)).total_seconds() < RETRY_D * 86400
        except ValueError:
            recent = False
        if recent and sites and ((screened or 0) >= DONE_SHARE * sites or settled(report, sites)):
            out.add(key)
    return out - reopened(con)


def onboarded(con) -> set[str]:
    """Areas counted as onboarded: complete, or DONE_SHARE of their sites screened (whenever)."""
    return {k for k, st, sites, scr in con.execute("SELECT area_key, status, sites, screened FROM onboarded_area")
            if st == "complete" or (sites and (scr or 0) >= DONE_SHARE * sites)}


def big_cities(path: Path | None = None) -> list[dict]:
    """The Census places of 100,000+ people (data/seed/place_pop_100k.json, Vintage 2024 estimates), largest first."""
    try:
        return json.loads((path or BIG_CITIES).read_text())["places"]
    except (OSError, ValueError, KeyError):
        return []


def first_areas(path: Path | None = None) -> list[dict]:
    """The areas to take first (FIRST: {"areas": [{"key": "census:<GEOID>", "name": ..., "why": ...}]}), in order."""
    try:
        return [a for a in json.loads((path or FIRST).read_text())["areas"] if str(a.get("key", "")).startswith("census:")]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def metros(path: Path | None = None) -> list:
    """The Census metropolitan areas (METROS) as onboard.Area, most people first."""
    try:
        return [O.Area(m["rings"], m["name"], m["name"], "metro") for m in json.loads((path or METROS).read_text())["metros"]]
    except (OSError, ValueError, KeyError) as ex:
        _log(f"  ! national: no metro order ({type(ex).__name__}: {ex})")
        return []


def metro_rank(rows: list[dict], first: list[dict]) -> dict[str, int]:
    """{area key: its metro's place in the queue}: the metros of the `priority` cities in FIRST's order, then those of
    its `next` areas in its order (2026-12-27: the weakest first), then the TOP_METROS by
    population. An area, a block too, is in the metro its venues are in (their mean position, `at`)."""
    ms = metros()
    of = {c["key"]: next((i for i, m in enumerate(ms) if m.contains(*c["at"])), None) for c in rows if c.get("at")}
    lead = [of.get(a["key"]) for flag in ("priority", "next") for a in first if a.get(flag)]
    turn = dict.fromkeys([m for m in lead if m is not None] + list(range(len(ms))[:TOP_METROS]))
    rank = {m: n for n, m in enumerate(turn)}
    return {k: rank[m] for k, m in of.items() if m in rank}


def order(rows: list[dict], big: list[dict] | None = None, first: list[dict] | None = None) -> list[dict]:
    """(2026-12-15, owner's bar: 10 real deals in the first 10 in a random US city of 100k+) every place of 100,000+
    people first, largest first, each with its population; then the rest in their own order (expected websites). A
    100k+ place the counts never saw (no venue in either source) still gets a row. (2026-12-16) The FIRST areas
    (data/seed/national_first.json) go ahead of all of them. (2026-12-22) Ahead of that whole order the areas of the
    largest metros (`metro_rank`), one metro after the other, each in the same order inside. Each row gets its metro's
    place (`metro`, or None) and whether that metro is a priority city's (`lead`)."""
    big = sorted(big if big is not None else big_cities(), key=lambda b: (-b["pop2024"], b["geoid"]))
    rank = {f"census:{b['geoid']}": i for i, b in enumerate(big)}
    have = {c["key"] for c in rows}
    extra = [{"spec": f"census:{b['geoid']}", "key": f"census:{b['geoid']}", "name": f"{b['name']}, {b['state']}",
              "kind": "place", "osm": 0, "osm_site": 0, "fsq": 0, "fsq_site": 0, "venues_est": 0, "sites_est": 0}
             for b in big if f"census:{b['geoid']}" not in have]
    pop = {f"census:{b['geoid']}": b["pop2024"] for b in big}
    out = []
    for c in rows + extra:
        if c["key"] in pop:
            c = {**c, "pop2024": pop[c["key"]]}
        out.append(c)
    out = sorted((c for c in out if c["key"] in rank), key=lambda c: rank[c["key"]]) + \
        [c for c in out if c["key"] not in rank]
    # (2026-12-16) the FIRST areas ahead of all, in their file's order (a row of their own if the counts never saw one)
    first = first_areas() if first is None else first
    pos = {a["key"]: i for i, a in enumerate(first)}
    have = {c["key"] for c in out}
    out += [{"spec": a["key"], "key": a["key"], "name": a.get("name") or a["key"], "kind": "place", "osm": 0,
             "osm_site": 0, "fsq": 0, "fsq_site": 0, "venues_est": 0, "sites_est": 0}
            for a in first if a["key"] not in have]
    metro = metro_rank(out, first)
    lead = {metro.get(a["key"]) for a in first if a.get("priority")} - {None}
    out = [{**c, "metro": metro.get(c["key"]), "lead": metro.get(c["key"]) in lead} for c in out]
    return sorted(out, key=lambda c: (metro.get(c["key"], math.inf), pos.get(c["key"], len(pos))))


def load_queue(path: Path | None = None, build: bool = True, log=_log) -> dict:
    """The queue file, rebuilt when older than QUEUE_MAX_AGE_D or from before 2026-12-22 (no `at`: 10 s, once);
    always in `order` (a file written before the 100k+ order is read in it too)."""
    path = path or QUEUE
    try:
        q = json.loads(path.read_text())
        age = datetime.now(timezone.utc) - datetime.fromisoformat(q["built_at"])
        if age <= timedelta(days=QUEUE_MAX_AGE_D) and any("at" in c for c in q["queue"]) or not build:
            q["queue"] = order(q["queue"])
            q["areas"] = len(q["queue"])
            return q
    except (OSError, ValueError, KeyError):
        if not build:
            raise
    return build_queue(out=path, log=log)


# ------------------------------------------------------------------------------------------------ throughput
_RUN = re.compile(r"Run: (\S+) -> (\S+), wall (\d+) s")
_READ = re.compile(r"This run: (\d+) sites read")
_REQ = re.compile(r"requests (\d+)")


def throughput(report_dir: Path | None = None, since: str | None = None, min_sites: int = 300) -> dict:
    """Measured onboarding speed from the onboard reports: runs that overlap in time are one batch (parallel areas);
    sites read per wall hour and requests a second for each batch of at least min_sites, newest last."""
    d = report_dir or ROOT / "data" / "reports"
    runs = []
    for f in sorted(d.glob("onboard-*.md")):
        t = f.read_text(errors="replace")
        m, s, r = _RUN.search(t), _READ.search(t), _REQ.search(t)
        if not (m and s):
            continue
        a, b = datetime.fromisoformat(m.group(1)), datetime.fromisoformat(m.group(2))
        if since and a.isoformat() < since:
            continue
        runs.append((a, b, int(s.group(1)), int(r.group(1)) if r else 0))
    runs.sort()
    batches: list[dict] = []
    for a, b, s, r in runs:
        if batches and a <= batches[-1]["_end"]:
            x = batches[-1]
            x["_end"] = max(x["_end"], b)
            x["sites"] += s
            x["requests"] += r
            x["areas"] += 1
        else:
            batches.append({"_start": a, "_end": b, "sites": s, "requests": r, "areas": 1})
    out = []
    for x in batches:
        w = max(1.0, (x["_end"] - x["_start"]).total_seconds())
        if x["sites"] >= min_sites:
            out.append({"start": x["_start"].isoformat(timespec="minutes"), "areas": x["areas"], "sites": x["sites"],
                        "wall_h": round(w / 3600, 2), "sites_per_h": round(x["sites"] / w * 3600),
                        "requests_per_s": round(x["requests"] / w, 2)})
    rates = [b["sites_per_h"] for b in out]
    # a batch of fresh areas (1,000+ sites read) measures the speed; a re-run over an area's leftovers reads the slow
    # and failing sites a first pass left, so it is slower by construction
    big = [b["sites_per_h"] for b in out if b["sites"] >= 1000]
    return {"batches": out, "median_sites_per_h": round(statistics.median(rates)) if rates else None,
            "recent_sites_per_h": round(statistics.median(big[-4:])) if big else None}


def plan(con=None, queue: dict | None = None, sites_per_h: float | None = None) -> dict:
    """What is left and how long it takes at the measured speed."""
    con = con or store.connect()
    q = queue or load_queue()
    onb = {r[0]: dict(r) for r in con.execute("SELECT area_key, status, venues, sites, screened FROM onboarded_area")}
    ok = onboarded(con)
    left = [c for c in q["queue"] if c["key"] not in ok]
    done_sites = sum(c["sites_est"] for c in q["queue"] if (onb.get(c["key"]) or {}).get("status") == "complete")
    # calibration: the independent own sites onboarding found in an area against the queue's count for it (the queue
    # counts chain branches' and duplicate records' websites too)
    pairs = [(onb[c["key"]]["sites"], c["sites_est"]) for c in q["queue"]
             if c["key"] in onb and onb[c["key"]]["sites"] and c["sites_est"]]
    ratio = round(sum(a for a, _ in pairs) / sum(b for _, b in pairs), 3) if pairs else 1.0
    tp = throughput()
    rate = sites_per_h or tp["recent_sites_per_h"] or tp["median_sites_per_h"] or 2000
    sites_left = sum(c["sites_est"] for c in left)
    # an area onboarded in part has its screened sites behind it
    screen_left = sum(max(0, round(c["sites_est"] * ratio) - int((onb.get(c["key"]) or {}).get("screened") or 0))
                      for c in left)
    return {"queue_built": q["built_at"], "areas": q["areas"], "areas_left": len(left),
            "us_venues_est": q["venues_est"], "us_sites_est": q["sites_est"], "sites_left_est": sites_left,
            "sites_done_est": done_sites, "screen_ratio": ratio, "screen_ratio_areas": len(pairs),
            "sites_to_screen_est": screen_left, "sites_per_h": rate, "hours_left": round(screen_left / rate, 1),
            "days_left_24h": round(screen_left / rate / 24, 1), "throughput": tp,
            "big_cities": big_status(con),
            "next": [{k: c.get(k) for k in ("spec", "name", "pop2024", "venues_est", "sites_est")} for c in left[:15]]}


# ------------------------------------------------------------------------------------------------ the loop
def _hhmm(x: str) -> int:
    h, m = x.strip().split(":")
    return int(h) * 60 + int(m)


def quiet_window(spec: str | None = None) -> tuple[int, int] | None:
    """(start, end) minutes of the local day the loop starts nothing in (QUIET; "" or "off": none)."""
    spec = QUIET if spec is None else spec
    if not spec or spec.strip().lower() in ("off", "0", "none"):
        return None
    try:
        a, b = spec.split("-")
        return _hhmm(a), _hhmm(b)
    except ValueError:
        return None


def in_quiet(now: datetime | None = None, spec: str | None = None) -> bool:
    w = quiet_window(spec)
    if not w:
        return False
    now = now or datetime.now()
    m = now.hour * 60 + now.minute
    a, b = w
    return a <= m < b if a <= b else (m >= a or m < b)


def minutes_to_quiet(now: datetime | None = None, spec: str | None = None) -> float | None:
    w = quiet_window(spec)
    if not w:
        return None
    now = now or datetime.now()
    m = now.hour * 60 + now.minute + now.second / 60
    return (w[0] - m) % 1440


def morning_runs() -> bool:
    """The morning script holds the lock now (it runs on for hours after QUIET). Reads only."""
    try:
        pid = int((O.LOCK / "pid").read_text().strip())
    except (OSError, ValueError):
        return False
    return "atlas-morning" in subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout


def _backup_once_a_day(con, log) -> str:
    """jobs.backup_db at most once a UTC day for this loop (a restart does not copy the store again)."""
    from . import jobs
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r = con.execute("SELECT v FROM meta WHERE k='national:backup_day'").fetchone()
    if r and r[0] == day:
        return f"kept: today's copy was taken ({day})"
    path = jobs.backup_db()
    con.execute("INSERT OR REPLACE INTO meta VALUES ('national:backup_day', ?)", (day,))
    con.commit()
    log(f"  national: backup {path}")
    return path


# ------------------------------------------------------------------------------------------------ maintenance
def first_pass_done(con, q: dict) -> bool:
    """Every area of the queue onboarded once (`onboarded`), or resting as `settled` (`done_areas`): else a queue of
    only settled areas would end every run 'queue done' and never reach maintenance."""
    ok = (onboarded(con) | done_areas(con)) - reopened(con)
    return all(c["key"] in ok for c in q["queue"])


def _day(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def maint_used(con, day: str) -> float:
    r = con.execute("SELECT v FROM meta WHERE k=?", (f"national:maint:{day}",)).fetchone()
    try:
        return float(json.loads(r[0]).get("used_s", 0)) if r else 0.0
    except (ValueError, TypeError, AttributeError):
        return 0.0


def _maint_note(con, day: str, step: str, secs: float, result=None) -> None:
    r = con.execute("SELECT v FROM meta WHERE k=?", (f"national:maint:{day}",)).fetchone()
    try:
        m = json.loads(r[0]) if r else {}
    except ValueError:
        m = {}
    m["used_s"] = round(float(m.get("used_s", 0)) + secs, 1)
    m.setdefault("steps", {})[step] = {"s": round(secs, 1), "at": store.now_iso(),
                                      "result": result if isinstance(result, (int, str, type(None))) else str(result)[:300]}
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"national:maint:{day}", json.dumps(m)))
    con.commit()


def _step_done_today(con, day: str, step: str) -> bool:
    r = con.execute("SELECT v FROM meta WHERE k=?", (f"national:maint:{day}",)).fetchone()
    try:
        return bool(r) and step in json.loads(r[0]).get("steps", {})
    except ValueError:
        return False


def refreshed_areas(con, q: dict) -> list[dict]:
    """Onboarded areas with a map tile loaded or re-layered (OSM extract, Overture, Foursquare) since the area's last
    run: their new venues' sites are not screened yet. Queue order."""
    tile_at: dict[str, str] = {}
    for t, at in con.execute("SELECT tile, fetched_at FROM venue_tiles WHERE status='ok'"):
        tile_at[t] = at or ""
    for k, v in con.execute("SELECT k, v FROM meta WHERE k LIKE 'layers:%'"):
        try:
            at = json.loads(v).get("at") or ""
        except (ValueError, AttributeError):
            continue
        t = k.split(":", 1)[1]
        tile_at[t] = max(tile_at.get(t, ""), at)
    rows = {r[0]: r for r in con.execute("SELECT area_key, tiles, last_run_at FROM onboarded_area")}
    ok = onboarded(con)
    out = []
    for c in q["queue"]:
        r = rows.get(c["key"])
        if not r or c["key"] not in ok or not r[2]:
            continue
        try:
            tiles = json.loads(r[1] or "[]")
        except ValueError:
            continue
        if any(tile_at.get(t, "") > r[2] for t in tiles):
            out.append(c)
    return out


def _job(args: list[str], wall_s: float, log=_log) -> dict:
    """One `jobs` command in its own process (it takes the morning lock itself), its JSON answer if it printed one."""
    import subprocess
    cmd = [sys.executable, "-m", "dealfinder.atlas.jobs", *args]
    log("  national: maintenance: " + " ".join(args))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=wall_s + 900, cwd=str(ROOT))
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    tail = (p.stdout or "").strip().splitlines()
    for ln in [ "\n".join(tail)] + tail[::-1]:
        try:
            return {"rc": p.returncode, **json.loads(ln)}
        except (ValueError, TypeError):
            continue
    return {"rc": p.returncode, "out": (p.stdout or "")[-300:], "err": (p.stderr or "")[-300:]}


def maintain(con, q: dict, budget_h: float | None = None, parallel: int = PARALLEL, lanes: int = LANES,
             log=_log, now=None, hours_s: float | None = None) -> dict:
    """Maintenance once the first pass is done, within MAINT_HOURS a UTC day (meta national:maint:<day>): the
    rescreen's daily slice of no-offer sites (`jobs rescreen`: pool / ATLAS_RESCREEN_DAYS, 30, plus the catch-up of
    sites near their deadline), the stale-website finder over the onboarded areas (`jobs find-sites --all-areas
    --stale --apply`, its own 30-day rotation), then the onboarded areas whose map gained venues since their last run
    (a new OSM extract, Overture or Foursquare release), each step once a day. Stops when the day's budget is used."""
    now = now or datetime.now
    day = _day()
    budget = (MAINT_HOURS if budget_h is None else budget_h) * 3600
    if hours_s is not None:
        budget = min(budget, maint_used(con, day) + hours_s)
    out: dict = {"mode": "maintenance", "day": day, "budget_h": round(budget / 3600, 2), "steps": {}}

    def left() -> float:
        return budget - maint_used(con, day)
    for step, share in MAINT_SHARES.items():
        if _step_done_today(con, day, step):
            out["steps"][step] = "done today"
            continue
        wall = min(left(), budget * share)
        if wall < 60:
            break
        t0 = time.monotonic()
        if step == "rescreen":
            r = _job(["rescreen", "--wall", str(int(wall))], wall, log)
        else:
            r = _job(["find-sites", "--all-areas", "--stale", "--apply", "--no-backup", "--wall", str(int(wall))],
                     wall, log)
        out["steps"][step] = r
        _maint_note(con, day, step, time.monotonic() - t0, r.get("error") or r.get("rc"))
    areas = refreshed_areas(con, q) if not _step_done_today(con, day, "new_venues") else []
    out["new_venue_areas"] = len(areas)
    if areas and left() >= 60:
        t0 = time.monotonic()
        stop_at = (now() + timedelta(seconds=left())).strftime("%H:%M")
        r = O.run_parallel([c["spec"] for c in areas[:parallel * 2]], parallel=parallel, log=log, lanes=lanes,
                           stop_at=stop_at)
        out["steps"]["new_venues"] = {"areas": len(r.get("areas") or {}), "sites_read": r.get("sites_read"),
                                      "stopped": r.get("stopped")}
        # done for the day only once every refreshed area was taken (otherwise the next run of the day goes on)
        _maint_note(con, day, "new_venues" if len(areas) <= parallel * 2 else "new_venues_part",
                    time.monotonic() - t0, r.get("stopped"))
    out["used_today_h"] = round(maint_used(con, day) / 3600, 2)
    out["stopped"] = "maintenance budget used today" if left() < 60 else "maintenance done today"
    return out


def weekly_share_stop(out: dict, log=_log, meter=None) -> bool:
    """(2026-12-21, docs/DECISIONS.md "Usage meter, weekly share and local fallback") before each batch: once the
    week's total use of the subscription (the CLI's own seven-day reading, dealfinder/usage.py) is at or past
    ATLAS_NATIONAL_WEEKLY_SHARE (default 60%), the loop does no more Claude work, so the rest of the week stays for
    the morning job (never gated by the share) and the interactive sessions. With ATLAS_LOCAL_FALLBACK=1 it goes on:
    Claude calls are paused in this process (each refused as a usage limit: no verdict, the row check waits for the
    morning), and the first-pass page reads go to the local model (their rows carry 'local:<model>' and stay held
    until the row check passes them). Without it the run ends with stopped 'weekly_share'. True: stop now.
    A meter that cannot be read never stops the loop (the usage-limit answer still does)."""
    from .. import usage
    try:
        why = usage.share_passed(usage.share_setting(), meter() if meter else None)
    except Exception as ex:  # noqa: BLE001 - a meter failure is not a reason to stop or to go on blind: logged
        log(f"  national: weekly share not checked ({type(ex).__name__}: {str(ex)[:120]})")
        return False
    if not why:
        if llm.claude_paused():         # a new week (the reset) or a raised share: Claude again
            llm.resume_claude()
            log("  national: under the weekly share again: Claude calls resumed")
        return False
    if llm.fallback_on():
        if not llm.claude_paused():
            llm.pause_claude(why)
            log(f"  national: {why}: Claude calls paused; first-pass reads go to the local model "
                f"({llm.fallback_model()}), checks wait for the morning")
        out["weekly_share"] = why + " (local fallback on)"
        return False
    out["weekly_share"] = why
    out["stopped"] = "weekly_share"
    log(f"  national: {why}: no more model work this run (ATLAS_LOCAL_FALLBACK=1 would go on with the local model)")
    return True


def run(parallel: int = PARALLEL, lanes: int = LANES, batch: int | None = None, hours: float | None = None,
        max_areas: int | None = None, min_venues: int = 0, backup: bool = True, log=_log, report: bool = True,
        now=None, quiet: str | None = None, mode: str = "auto",
        maint_hours: float | None = None) -> dict:
    """The national loop (see the module doc). Returns what it did; `stopped` says why it ended.
    No batch starts inside the quiet window (QUIET, local time, around the start of the morning run) or reads into it, and
    a run without `hours` stops after DEFAULT_HOURS. (2026-12-26) It runs beside the morning job, under its own lock; a job
    that needs the store alone goes between two slices of sites (onboard.alone)."""
    try:
        with O.national_lock():
            return _loop(parallel, lanes, batch, hours, max_areas, min_venues, backup, log, report, now, quiet, mode,
                         maint_hours)
    except O.Busy as ex:
        return {"started": store.now_iso(), "batches": 0, "areas": {}, "sites_read": 0, "stopped": f"busy: {ex}"}


def _loop(parallel, lanes, batch, hours, max_areas, min_venues, backup, log, report, now, quiet, mode, maint_hours) -> dict:
    now = now or datetime.now
    con = store.connect()
    q = load_queue(log=log)
    hours = DEFAULT_HOURS if hours is None else hours
    batch = batch or parallel
    deadline = time.monotonic() + hours * 3600
    out: dict = {"started": store.now_iso(), "batches": 0, "areas": {}, "sites_read": 0, "parallel": parallel,
                 "lanes": lanes, "hours": hours}
    qspec = QUIET if quiet is None else quiet
    if in_quiet(now(), qspec):
        return {**out, "stopped": f"quiet window {qspec}"}
    if weekly_share_stop(out, log):
        return out
    if backup:
        out["backup"] = _backup_once_a_day(con, log)
    # (2026-12-15) once every queue area is onboarded the loop maintains instead: a bounded daily budget, then it ends
    # (the scheduled windows shrink by themselves)
    if mode == "maintenance" or (mode == "auto" and first_pass_done(con, q)):
        m = maintain(con, q, maint_hours, parallel, lanes, log, now, hours_s=hours * 3600)
        out.update(m)
        _progress(con, {**out, "areas": {}}, time.monotonic())
        return out
    t0 = time.monotonic()
    q["turn"] = weakest_first(con, q)
    slots = room.Slots(parallel, O.PARALLEL_MAX)      # one for the run: a new batch goes on where the last was
    tried: set[str] = set()
    locked: set[str] = set()
    while True:
        left_s = deadline - time.monotonic()
        if left_s <= 0:
            out["stopped"] = "hours"
            break
        if max_areas is not None and len(tried) >= max_areas:
            out["stopped"] = "max_areas"
            break
        if in_quiet(now(), qspec):
            out["stopped"] = f"quiet window {qspec}"
            break
        if weekly_share_stop(out, log):
            break
        todo = to_read(con, q, tried, min_venues)
        if not todo:
            out["stopped"] = "queue done"
            break
        take = todo[:min(batch, max_areas - len(tried)) if max_areas is not None else batch]
        tried.update(c["key"] for c in take)
        # the batch's stop time: the run's end or the quiet window, whichever is first
        until_quiet = minutes_to_quiet(now(), qspec)
        span = min(left_s, until_quiet * 60 if until_quiet is not None else float("inf"))
        stop_at = (now() + timedelta(seconds=max(60.0, span))).strftime("%H:%M")
        log(f"  national: batch {out['batches'] + 1} (until {stop_at}, {open_files()}): "
            + "; ".join(c["name"] for c in take))
        fed: list[dict] = []

        def feed():
            """(2026-12-21) the next queue area while this batch lasts (run_parallel asks one caller at a time), under
            the same conditions a batch starts on; None ends the batch's intake."""
            if (max_areas is not None and len(tried) >= max_areas) or deadline - time.monotonic() <= 0 or \
                    in_quiet(now(), qspec) or weekly_share_stop(out, log):
                return None
            c = next(iter(to_read(store.connect(), q, tried, min_venues)), None)
            if c is None:
                return None
            tried.add(c["key"])
            fed.append(c)
            log(f"  national: next area {c['name']} (until {stop_at}, {open_files()})")
            return c["spec"]

        def share_stop() -> str | None:
            """(2026-12-22) The share is asked during a batch too: once passed, no slice and no Claude call starts."""
            if not weekly_share_stop(out, log):
                return None
            llm.pause_claude(out["weekly_share"])
            return out["stopped"]

        r = O.run_parallel([c["spec"] for c in take], parallel=parallel, log=log, lanes=lanes, stop_at=stop_at, lock=False,
                           feed=feed if FEED else None, stop_if=share_stop, slots=slots if FEED else None)
        take = take + fed
        out["batches"] += 1
        if r.get("error"):
            out["stopped"] = r["error"]
            break
        for spec, got in (r.get("areas") or {}).items():
            out["areas"][spec] = got
            key = next((c["key"] for c in take if c["spec"] == spec), None)
            if key in q["turn"] and ((got or {}).get("stopped") or (got or {}).get("error")):
                # (2026-12-25) not read to its end: reopened again, so the next run gives it its turn too
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"reopen:{key}", store.now_iso()))
            elif key and ((got or {}).get("screen") or {}).get("net_day"):
                # (2026-12-26) sites whose network had its requests of the day: due the next crawl day, not in RETRY_D days
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"reopen:{key}", next_crawl_day()))
            if (got or {}).get("stopped") in ("wall", "stop time (after mapping)") or \
                    (got or {}).get("not_started") == "wall" or \
                    (store.lock_error((got or {}).get("error")) and spec not in locked):
                if (got or {}).get("error"):        # (2026-12-21) the store's lock, not the area: once more this run
                    locked.add(spec)
                tried.discard(key)                 # resumes next batch
        out["sites_read"] += int(r.get("sites_read") or 0)
        _progress(con, out, t0)
        why = out.get("stopped") or r.get("stopped")       # (set here only by the share: its pause reads as a usage limit)
        if why in ("weekly_share", "usage_limit", "upkeep_daily", "interrupted", "names_down", "pace_file"):
            out["stopped"] = why
            break
    out["wall_s"] = round(time.monotonic() - t0, 1)
    out["sites_per_h"] = round(out["sites_read"] / max(out["wall_s"], 1) * 3600)
    _progress(con, out, t0)
    if report:
        try:
            out["coverage_report"] = write_coverage(con)
        except Exception as ex:  # noqa: BLE001 - the loop's work is done; the report can be run again
            out["coverage_report"] = f"failed: {type(ex).__name__}: {ex}"[:200]
    return out


def to_read(con, q: dict, tried: set[str], min_venues: int) -> list[dict]:
    """The areas to take now, in queue order, but one already `onboarded` (only leftovers and re-reads, due again after
    RETRY_D) after every area that is not: each week the largest cities' leftovers went before all new ground. An area
    `reopened` for due sites keeps its place, and so does one in a priority city's metro (`lead`): only an area's own
    run maps and first reads its new venues. (2026-12-25) Ahead of all: the areas with a turn (`weakest_first`).
    (2026-12-31) An area never opened comes before all of these but every LEFTOVER_EVERY-th: the leftovers (sites that
    wait for a full network, a few an area) come due again each day and took nearly the whole run."""
    done, again = done_areas(con), onboarded(con) - reopened(con)
    left = [c for c in q["queue"] if c["key"] not in done and c["key"] not in tried and c["venues_est"] >= min_venues]
    turn = q.get("turn") or {}
    left.sort(key=lambda c: (turn.get(c["key"], math.inf), c["key"] in again and not c.get("lead")))
    opened = {k for k, in con.execute("SELECT area_key FROM onboarded_area")}
    new = [c for c in left if c["key"] not in opened]
    old = [c for c in left if c["key"] in opened]
    return old + new if len(tried) % LEFTOVER_EVERY == 0 else new + old


def open_files() -> str:
    """'fds N/limit': this process's open files against its soft limit (12-16: the loop hit launchd's 256)."""
    try:
        import resource
        return f"fds {len(os.listdir('/dev/fd'))}/{resource.getrlimit(resource.RLIMIT_NOFILE)[0]}"
    except (OSError, ImportError, ValueError):
        return "fds ?"


def _progress(con, out: dict, t0: float) -> None:
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("national:last_run", json.dumps(
        {"at": store.now_iso(), "areas": len(out["areas"]), "sites_read": out["sites_read"],
         "wall_s": round(time.monotonic() - t0, 1), "stopped": out.get("stopped")})))
    con.commit()


# ------------------------------------------------------------------------------------------------ coverage
def _site_keys_read(con) -> set[str]:
    from . import discover
    return {discover._site_key(r[0]) for r in con.execute(
        "SELECT url FROM page_watch WHERE scope='venue' AND checked_at IS NOT NULL")}


def _venue_rows(con) -> list[dict]:
    """Every food venue: its site, whether it was read, its active deals and those shown (tier confirmed or stated)."""
    from . import discover, tiers
    from .query import TIERS
    deals: dict[str, list] = {}
    for vid, did, last in con.execute("SELECT venue_id, deal_id, COALESCE(last_confirmed, last_checked) FROM deals WHERE "
                                      "status='active' AND scope='venue'"):
        deals.setdefault(vid, []).append((did, last or ""))
    tier = tiers.load(con, [d for ds in deals.values() for d, _ in ds])
    read = _site_keys_read(con)
    out = []
    for r in con.execute("SELECT venue_id, lat, lon, amenity, brand_key, website, source FROM venues"):
        if r["amenity"] not in FOOD:
            continue
        url, key = O._site(r["website"])
        ds = deals.get(r["venue_id"], ())
        shown = [at for d, at in ds if (tier.get(d) or {}).get("tier") in TIERS]
        out.append({"amenity": r["amenity"], "url": url, "deals": [d for d, _ in ds], "shown": len(shown),
                    "lat": r["lat"], "lon": r["lon"], "source": r["source"], "chain": O._national(dict(r)),
                    "site": bool(url), "read": bool(key and (key in read or discover._site_key(url) in read)),
                    "deal_at": max(shown, default=None)})
    return out


def _tally(vs, now: datetime) -> dict:
    ages = []
    for v in vs:
        if v["deal_at"]:
            try:
                ages.append((now - datetime.fromisoformat(v["deal_at"].replace("Z", "+00:00"))).total_seconds() / 86400)
            except ValueError:
                pass
    n = len(vs)
    site = sum(v["site"] for v in vs)
    ind_site = sum(v["site"] and not v["chain"] for v in vs)
    read = sum(v["read"] for v in vs if v["site"] and not v["chain"])
    deals = sum(bool(v["shown"]) for v in vs)
    return {"venues": n, "chain_branches": sum(v["chain"] for v in vs), "with_site": site,
            "independent_with_site": ind_site, "screened": read,
            "screened_pct": round(100 * read / ind_site, 1) if ind_site else None,
            "with_deals": deals,
            "deals_read_1d_pct": round(100 * sum(a <= 1.5 for a in ages) / len(ages), 1) if ages else None,
            "deals_read_7d_pct": round(100 * sum(a <= 7 for a in ages) / len(ages), 1) if ages else None,
            "deals_median_age_d": round(statistics.median(ages), 1) if ages else None,
            "by_source": {s: sum(v["source"] == s for v in vs) for s in sorted({v["source"] or "osm" for v in vs})}}


def area_venues(con, vs: list[dict]) -> tuple[list[dict], list[list[dict]]]:
    """The onboarded areas, and the venues (_venue_rows) inside each one's boundary. Raises without the Census place file
    (onboard.CENSUS_DIR)."""
    areas = [dict(r) for r in con.execute("SELECT area_key, name, status, tiles, last_run_at FROM onboarded_area")]
    T = V.TILE_DEG
    tile_areas: dict[str, list[int]] = {}
    objs = []
    for i, a in enumerate(areas):
        # no boundary, no report: whole map tiles instead moved 21 areas in or out of line unseen (2026-12-22)
        objs.append(O.resolve(a["area_key"], fetch=False))
        for t in json.loads(a.get("tiles") or "[]"):
            tile_areas.setdefault(t, []).append(i)
    per: list[list[dict]] = [[] for _ in areas]
    for v in vs:
        t = f"{math.floor(v['lat'] / T)}_{math.floor(v['lon'] / T)}"
        for i in tile_areas.get(t, ()):
            if objs[i].covers(v["lat"], v["lon"]):
                per[i].append(v)
    return areas, per


def coverage(con=None, now: datetime | None = None, queue: dict | None = None) -> dict:
    """National and per onboarded area coverage (see the module doc)."""
    return coverage_of(con, now, queue)[0]


def coverage_of(con=None, now: datetime | None = None, queue: dict | None = None) -> tuple[dict, dict[str, list[dict]]]:
    """(the coverage report with `health`, atlas/city_health.py; {area key: its venues})."""
    from . import city_health
    from .unreached import SAMPLE_KEY
    con = con or store.connect()
    now = now or datetime.now(timezone.utc)
    vs = _venue_rows(con)
    nat = _tally(vs, now)
    try:
        q = queue or load_queue(build=False)
    except (OSError, ValueError, KeyError):
        q = None
    if q:
        nat["us_venues_est"] = q["venues_est"]
        nat["us_sites_est"] = q["sites_est"]
        nat["map_pct_of_us"] = round(100 * nat["venues"] / q["venues_est"], 1) if q["venues_est"] else None
    areas, per = area_venues(con, vs)
    city_health.venue_flags(con, vs)
    health = city_health.report(con, areas, per, {c["key"]: c["venues_est"] for c in (q or {}).get("queue", ())})
    rows = []
    for a, pv in zip(areas, per):
        rows.append({"area": a["name"], "key": a["area_key"], "status": a["status"], "last_run": a["last_run_at"],
                     **{k: x for k, x in _tally(pv, now).items() if k != "by_source"}})
    rows.sort(key=lambda r: -r["venues"])
    in_areas = sum(len(p) for p in per)
    return {"at": now.isoformat(timespec="seconds"), "national": nat, "areas_onboarded": len(areas),
            "areas_complete": sum(a["status"] == "complete" for a in areas), "venue_area_rows": in_areas,
            "big_cities": big_status(con), "areas": rows, "health": health,
             "falsely_marked": [r[0] for r in con.execute("SELECT v FROM meta WHERE k=?", (SAMPLE_KEY,))]}, \
        {a["area_key"]: p for a, p in zip(areas, per)}


def big_status(con, big: list[dict] | None = None) -> dict:
    """The 100k+ places (big_cities) by onboarding state: onboarded (`onboarded`: complete or DONE_SHARE of sites
    screened), started (some other row), not yet."""
    big = sorted(big if big is not None else big_cities(), key=lambda b: (-b["pop2024"], b["geoid"]))
    st = {r[0] for r in con.execute("SELECT area_key FROM onboarded_area WHERE area_key LIKE 'census:%'")}
    ok = onboarded(con)
    keys = [f"census:{b['geoid']}" for b in big]
    done = sum(k in ok for k in keys)
    started = sum(k in st and k not in ok for k in keys)
    nxt = next((f"{b['name']}, {b['state']}" for b in big if f"census:{b['geoid']}" not in ok), None)
    return {"total": len(big), "complete": done, "started": started, "not_started": len(big) - done - started,
            "next": nxt}


def status_line(c: dict) -> str:
    """One line for docs/STATUS.md and the morning log."""
    n = c["national"]
    us = f" of ~{n['us_venues_est']:,} US ({n['map_pct_of_us']}%)" if n.get("us_venues_est") else ""
    b = c.get("big_cities") or {}
    big = (f"; 100k+ cities onboarded: {b['complete']}/{b['total']} ({b['started']} started)" if b.get("total")
           else "")
    return (f"Coverage {c['at'][:10]}: {n['venues']:,} venues on the map{us}; {n['with_site']:,} with a website; "
            f"{n['screened']:,} of {n['independent_with_site']:,} independent sites screened ({n['screened_pct']}%); "
            f"{n['with_deals']:,} venues with active deals (read within 7 days: {n['deals_read_7d_pct']}%); "
            f"{c['areas_onboarded']} areas onboarded, {c['areas_complete']} complete{big}")


def write_coverage(con=None, out_dir: Path | None = None) -> str:
    c = coverage(con)
    d = out_dir or ROOT / "data" / "reports"
    d.mkdir(parents=True, exist_ok=True)
    day = c["at"][:10]
    (d / f"coverage-{day}.json").write_text(json.dumps(c, indent=1))
    n = c["national"]
    b = c.get("big_cities") or {}
    lines = [f"# Coverage, {day}", "", status_line(c), "",
             f"100k+ cities (Census Vintage 2024): {b.get('complete', 0)}/{b.get('total', 0)} onboarded (complete or "
             f"{DONE_SHARE:.0%} of sites screened), "
             f"{b.get('started', 0)} started, {b.get('not_started', 0)} not started; next: {b.get('next')}", "",
             *(x for line in c["falsely_marked"] for x in (line, "")), "| | national |", "|---|---|"]
    for k in ("us_venues_est", "us_sites_est", "venues", "map_pct_of_us", "chain_branches", "with_site",
              "independent_with_site", "screened", "screened_pct", "with_deals", "deals_read_1d_pct",
              "deals_read_7d_pct", "deals_median_age_d", "by_source"):
        if k in n:
            lines.append(f"| {k} | {n[k]} |")
    from . import city_health
    lines += city_health.text(c["health"])
    lines += ["", "| area | status | venues | with site | indep. sites | screened | % | with deals | read 7 d % | "
                  "median age d |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in c["areas"]:
        lines.append(f"| {r['area']} | {r['status']} | {r['venues']} | {r['with_site']} | {r['independent_with_site']} "
                     f"| {r['screened']} | {r['screened_pct']} | {r['with_deals']} | {r['deals_read_7d_pct']} | "
                     f"{r['deals_median_age_d']} |")
    p = d / f"coverage-{day}.md"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


# ------------------------------------------------------------------------------------------------ CLI
def add_parser(sub) -> None:
    p = sub.add_parser("national", help="(2026-12-14) the national onboarding loop: plan (queue + time left), run, "
                                        "queue (rebuild)")
    p.add_argument("action", choices=["plan", "run", "queue", "throughput"])
    p.add_argument("--parallel", type=int, default=PARALLEL)
    p.add_argument("--lanes", type=int, default=LANES)
    p.add_argument("--batch", type=int, default=BATCH, help="areas per batch (default: --parallel)")
    p.add_argument("--hours", type=float, default=None, help=f"stop starting areas after this many hours (default "
                                                                f"{DEFAULT_HOURS:g})")
    p.add_argument("--mode", choices=["auto", "first-pass", "maintenance"], default="auto",
                   help="auto: maintenance once every queue area is onboarded (default)")
    p.add_argument("--maint-hours", type=float, default=None, help=f"maintenance budget a UTC day (default "
                                                                   f"ATLAS_NATIONAL_MAINT_HOURS or {MAINT_HOURS:g})")
    p.add_argument("--quiet", default=None, help="HH:MM-HH:MM local hours no batch starts in, or 'off' (default "
                                                 "ATLAS_NATIONAL_QUIET or 02:30-06:00; the morning job passes off)")
    p.add_argument("--max-areas", type=int, default=None)
    p.add_argument("--min-venues", type=int, default=0)
    p.add_argument("--no-backup", action="store_true")
    c = sub.add_parser("coverage", help="(2026-12-14) national and per-area coverage report (data/reports/coverage-"
                                        "<day>.md); store-only")
    c.add_argument("--json", action="store_true", help="print the JSON instead of writing the report")


def cli(a) -> int:
    if a.cmd == "coverage":
        if a.json:
            print(json.dumps(coverage(), indent=1))
        else:
            path = write_coverage()
            print(path)
            print(status_line(json.loads(Path(path).with_suffix(".json").read_text())))
        return 0
    if a.action == "queue":
        q = build_queue()
        print(json.dumps({k: v for k, v in q.items() if k != "queue"} | {"top": q["queue"][:20]}, indent=1))
        return 0
    if a.action == "throughput":
        print(json.dumps(throughput(), indent=1))
        return 0
    if a.action == "plan":
        print(json.dumps(plan(), indent=1))
        return 0
    r = run(parallel=a.parallel, lanes=a.lanes, batch=a.batch, hours=a.hours, max_areas=a.max_areas,
            min_venues=a.min_venues, backup=not a.no_backup, quiet=a.quiet, mode=a.mode, maint_hours=a.maint_hours)
    print(json.dumps(r, indent=1, default=str))
    return 0
