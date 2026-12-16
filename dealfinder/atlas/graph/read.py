"""Reads over graph.db that code owns (docs/GRAPH-ARCHITECTURE.md section 3.4): the location set and the candidate
pool for one circle. Geometry is code: the cell set comes from h3 (h3_disk) and the exact distance from
store.haversine_m, so the circle is the same one search._nearby draws.

Wide circles use a lat/lon box instead of the cell disk: the re-proof found the cell form degrades at 25 miles
(docs/ENGINE-REPROOF-2026-12-08.md, "serve the box form") and both select the same rows before the exact distance.
"""
from __future__ import annotations

import math

RES = 8
RING_M = 600.0          # a res-8 ring is at least this far out (edges 0.47-0.58 km measured; centre spacing >= 0.81 km)
CELL_K_MAX = 12         # past this many rings the box form is used

VENUE_COLS = ("venue_id", "name", "brand_key", "cuisine", "lat", "lon", "cell", "opening_hours", "addr", "website",
              "amenity", "state")


def rings_for(radius_m: float) -> int:
    return int(math.ceil(float(radius_m) / RING_M)) + 1


def h3_disk(lat: float, lon: float, k: int) -> list[str]:
    import h3
    return list(h3.grid_disk(h3.latlng_to_cell(float(lat), float(lon), RES), int(k)))


def _rows(cur, sql: str, params) -> list[dict]:
    cur.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def venues_near(cur, lat: float, lon: float, radius_m: float) -> list[dict]:
    """Venues of the graph within radius_m, nearest first, each with distance_m rounded to the metre (search._nearby's
    contract). `branch_of` is the graph's brand_key (chain_offers.is_branch with ghosts removed, at build time)."""
    from .. import store
    k = rings_for(radius_m)
    cols = ", ".join(VENUE_COLS)
    if k <= CELL_K_MAX:
        rows = _rows(cur, f"SELECT {cols} FROM venue WHERE cell IN (SELECT unnest(?::VARCHAR[]))",
                     [h3_disk(lat, lon, k)])
    else:
        dlat = radius_m / 111_000
        dlon = radius_m / (111_000 * max(0.01, math.cos(math.radians(lat))))
        rows = _rows(cur, f"SELECT {cols} FROM venue WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                     [lat - dlat, lat + dlat, lon - dlon, lon + dlon])
    out = []
    for v in rows:
        d = store.haversine_m(lat, lon, v["lat"], v["lon"])
        if d <= radius_m:
            v["distance_m"] = round(d)
            v["branch_of"] = v["brand_key"]
            out.append(v)
    out.sort(key=lambda x: (x["distance_m"], x["venue_id"]))
    return out


def offers_at(cur, venue_ids: list[str]) -> list[tuple]:
    """(offer_id, venue_id, kind) of every offer_at row at these venues."""
    if not venue_ids:
        return []
    cur.execute("SELECT offer_id, venue_id, kind FROM offer_at WHERE venue_id IN (SELECT unnest(?::VARCHAR[]))",
                [list(venue_ids)])
    return cur.fetchall()


def pool(cur, lat: float, lon: float, radius_m: float) -> tuple[list[dict], set[tuple]]:
    """(venues in the circle, {(offer_id, venue_id)}): the candidate pool the ask path would read for this circle,
    from the graph alone. A chain offer is placed at the branch rank.branch_pick chooses among the chain's branches
    in the circle (the product's rule), and only if the offer holds there (offer_at)."""
    from .. import rank
    vs = venues_near(cur, lat, lon, radius_m)
    rows = offers_at(cur, [v["venue_id"] for v in vs])
    pairs = {(o, v) for o, v, kind in rows if kind == "venue_deal"}
    chain_at: dict = {}
    for o, v, kind in rows:
        if kind == "chain_offer":
            chain_at.setdefault(v, []).append(o)
    by_brand: dict = {}
    for v in vs:
        if v.get("branch_of"):
            by_brand.setdefault(v["branch_of"], []).append(v)
    for bk, b in by_brand.items():
        pick = rank.branch_pick(b)
        if pick:
            pairs |= {(o, pick["venue_id"]) for o in chain_at.get(pick["venue_id"], [])}
    return vs, pairs
