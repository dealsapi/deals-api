"""Build of the local OSM extract (venues.EXTRACT) from a Geofabrik PBF and its .poly boundary.

Standard library plus pyosmium only, so it runs in the side environment that has pyosmium (ops/README.md "Local OSM
extract"; ATLAS_OSM_PYTHON) without the server's dependencies. (2026-11-27) It was part of venues.py, which since #80
imports thirdparty -> livefetch -> httpx: `python -m dealfinder.atlas.venues extract-build` then failed in the side
environment (ModuleNotFoundError: httpcore2). venues.py imports the kinds and the tile grid from here, so both read
the same definitions.

    python -m dealfinder.atlas.osm_build --pbf us-YYMMDD.osm.pbf --poly us.poly --out osm_extract-YYMMDD.sqlite
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import spots

# ---- what we load (venues.py re-exports these) ----
AMENITIES = ("fast_food", "restaurant", "cafe", "bar", "pub", "food_court", "ice_cream", "biergarten", "nightclub")
# craft=brewery: many taprooms (prime happy-hour venues) carry only this tag. shop=bakery / shop=coffee were considered
# and left out: they are mostly retail counters and bean shops (cafes proper are amenity=cafe) and add lead noise.
CRAFTS = ("brewery",)
# Named place nodes ride along in the same tile query (no extra request): they name the neighbourhoods for area_label.
PLACE_KINDS = ("suburb", "neighbourhood", "quarter")
TILE_DEG = 0.03
EXTRACT_TAGS = ("amenity", "craft", "place", "name", "name:en", "brand", "brand:wikidata", "brand:wikipedia",
                "brand:website", "cuisine", "website", "contact:website", "opening_hours", "addr:housenumber",
                "addr:street", "addr:city", "happy_hours", "opening_hours:happy_hour", "check_date:happy_hours")


def wrap_lon(lon: float) -> float:
    return ((lon + 180.0) % 360.0) - 180.0


def tile_of(lat: float, lon: float) -> str:
    return f"{math.floor(lat / TILE_DEG)}_{math.floor(wrap_lon(lon) / TILE_DEG)}"


def read_poly(path: str) -> list[list[tuple[float, float]]]:
    """Rings of an Osmosis .poly file (Geofabrik's boundary files), as (lon, lat) pairs; a '!' section is a hole and
    is kept as a ring (even-odd)."""
    rings, cur = [], None
    for line in Path(path).read_text().splitlines()[1:]:
        s = line.strip()
        if not s:
            continue
        if s == "END":
            if cur is not None:
                rings.append(cur)
            cur = None
        elif cur is None:
            cur = []
        else:
            x, y = s.split()[:2]
            cur.append((round(float(x), 5), round(float(y), 5)))
    return rings


def build_extract(pbf: str, poly: str, out: str) -> dict:
    """Write the local extract from an OSM PBF file (e.g. Geofabrik's us-YYMMDD.osm.pbf) and its .poly boundary: the
    named amenity / craft venues and place nodes venues.overpass_query asks for, ways and closed ways as their
    bounding-box centre (Overpass `out center`), only the tags venues.py reads. Two passes over the file, no LLM, no
    network. Needs pyosmium, which is not a package dependency (ops/README.md)."""
    import osmium                                            # noqa: PLC0415 - optional, only for this build
    t0 = time.monotonic()
    pairs = [("amenity", a) for a in AMENITIES] + [("craft", c) for c in CRAFTS] + [("place", p) for p in PLACE_KINDS]
    keep = lambda tags: {k: v for k, v in tags if k in EXTRACT_TAGS or k.startswith("diet:")}  # noqa: E731
    rows, ways, need, n_rel = [], {}, set(), 0
    for o in osmium.FileProcessor(pbf).with_filter(osmium.filter.KeyFilter("name")) \
            .with_filter(osmium.filter.TagFilter(*pairs)):
        if o.is_node():
            if o.location.valid():
                rows.append(("node", o.id, o.location.lat, o.location.lon, keep(o.tags)))
        elif o.is_way():
            if o.tags.get("amenity") in AMENITIES or o.tags.get("craft") in CRAFTS:     # place areas: nodes only
                refs = [n.ref for n in o.nodes]
                ways[o.id] = (refs, keep(o.tags))
                need.update(refs)
        elif o.tags.get("amenity") in AMENITIES or o.tags.get("craft") in CRAFTS:
            n_rel += 1                                       # multipolygon venues: rare, not in the extract
    loc = {}
    for o in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(need)):
        if o.location.valid():
            loc[o.id] = (o.location.lat, o.location.lon)
    for wid, (refs, tags) in ways.items():
        pts = [loc[r] for r in refs if r in loc]
        if pts:
            la, lo = [p[0] for p in pts], [p[1] for p in pts]
            rows.append(("way", wid, (min(la) + max(la)) / 2, (min(lo) + max(lo)) / 2, tags))
    rd = osmium.io.Reader(pbf, osmium.osm.osm_entity_bits.NOTHING)
    osm_date = rd.header().get("osmosis_replication_timestamp") or ""
    rd.close()
    write_extract(out, rows, read_poly(poly), read_spots(pbf), source=os.path.basename(pbf), osm_date=osm_date)
    return {"elements": len(rows), "ways": len(ways), "relations_skipped": n_rel, "osm_date": osm_date,
            "bytes": os.path.getsize(out), "wall_s": round(time.monotonic() - t0, 1)}


def read_spots(pbf: str):
    """The `spot` rows (spots.py) of a PBF: named malls, parks, venues ... at the middle of their outline, and one
    address per block and 0.02-degree square of each street. osmium-tool first cuts the file down to those objects, so
    the node positions of their outlines fit in memory."""
    import osmium                                            # noqa: PLC0415 - optional, only for this build
    want = ["nwr/addr:housenumber"] + [f"nwr/{k}" + ("" if v is True else "=" + ",".join(sorted(v)))
                                       for k, v in spots.KINDS.items()]
    tool = os.environ.get("ATLAS_OSMIUM") or shutil.which("osmium") or "/opt/homebrew/bin/osmium"
    outline = lambda way: [(n.lat, n.lon) for n in way.nodes if n.location.valid()]  # noqa: E731
    seen: set[int] = set()
    with tempfile.TemporaryDirectory() as d:
        cut, at = os.path.join(d, "spots.osm.pbf"), "sparse_file_array," + os.path.join(d, "nodes")   # not in memory
        subprocess.run([tool, "tags-filter", pbf, *want, "-o", cut, "--no-progress"], check=True)
        member = {m.ref: [] for o in osmium.FileProcessor(cut, osmium.osm.RELATION) for m in o.members
                  if m.type == "w" and m.role in ("outer", "")}
        for o in osmium.FileProcessor(cut, osmium.osm.NODE | osmium.osm.WAY).with_locations(at + "1") \
                .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY)).with_filter(osmium.filter.IdFilter(member)):
            member[o.id] = outline(o)
        for o in osmium.FileProcessor(cut).with_locations(at + "2") \
                .with_filter(osmium.filter.KeyFilter("name", "addr:housenumber")):
            tags = dict(o.tags)
            if o.is_node():
                pts = [(o.location.lat, o.location.lon)]
            elif o.is_way():                # (one corner of a house is enough: the whole outline of 37 million is slow)
                pts = outline(o) if spots.is_named(tags) else [(x.lat, x.lon) for x in (o.nodes[0],) if x.location.valid()]
            else:
                pts = [x for m in o.members if m.type == "w" for x in member.get(m.ref, ())]
            if not pts:
                continue
            la, lo = [x[0] for x in pts], [x[1] for x in pts]
            for r in spots.spot_rows(tags, (min(la) + max(la)) / 2, (min(lo) + max(lo)) / 2):
                h = hash((r[0], r[1], r[2] // 200, r[3] // 200, r[4]))      # (addresses: one per block and square)
                if r[1] < 0 or h not in seen:
                    seen.add(h)
                    yield r


def write_extract(out: str, rows, rings, named=(), **meta) -> None:
    """The extract file: rows (type, id, lat, lon, tags) indexed by tile, the spots.py rows,
    the boundary rings and `meta`; written to a .part file and moved into place, so a server never reads half a file."""
    tmp = out + ".part"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    with con:
        con.execute("CREATE TABLE el (type TEXT, id INTEGER, lat REAL, lon REAL, tile TEXT, tags TEXT)")
        con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        con.executemany("INSERT INTO el VALUES (?,?,?,?,?,?)",
                        [(ty, i, round(la, 7), round(lo, 7), tile_of(la, lo), json.dumps(tg, ensure_ascii=False))
                         for ty, i, la, lo, tg in rows])
        con.execute("CREATE INDEX el_tile ON el(tile)")
        con.execute(spots.SCHEMA)
        con.execute("CREATE TEMP TABLE t AS SELECT * FROM spot")
        con.executemany("INSERT INTO t VALUES (?,?,?,?,?,?,?)", named)
        con.execute("INSERT OR IGNORE INTO spot SELECT * FROM t ORDER BY k, n, lat, lon")
        built = datetime.now(timezone.utc).isoformat(timespec="seconds")
        con.executemany("INSERT INTO meta VALUES (?,?)", list({**meta, "built_at": built, "rings": json.dumps(rings),
                                                              "licence": "ODbL 1.0, (c) OpenStreetMap contributors"}.items()))
    con.close()
    os.replace(tmp, out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.osm_build", description=__doc__.split("\n\n")[0])
    ap.add_argument("--pbf", required=True)
    ap.add_argument("--poly", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    print(json.dumps(build_extract(a.pbf, a.poly, a.out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
