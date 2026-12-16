"""Write data/seed/nyc_nta.json: New York City's 2020 Neighborhood Tabulation Areas (NTAs), simplified, for the
neighbourhood pages on dealsapi.dev (dealfinder/geopages.py; docs/DECISIONS.md "NYC neighbourhood pages").

    .venv/bin/python ops/seeds/build_nyc_nta.py [RAW_GEOJSON] [--downloaded YYYY-MM-DD]

RAW_GEOJSON is the NYC Open Data export of "2020 Neighborhood Tabulation Areas (NTAs)" (NYC Department of City
Planning; dataset 9nt8-h7nd): https://data.cityofnewyork.us/resource/9nt8-h7nd.geojson?$limit=1000 . Without it the
file is downloaded once through atlas/thirdparty.py (robots.txt honoured, the pace, the refusal ladder, the request
log) into data/cache/nyc/. NYC Open Data is free to use under the NYC Open Data Terms of Use
(https://opendata.cityofnewyork.us/overview/#termsofuse, read 2026-12-15). No other network use.

Kept per area: the NTA code, name, borough, NTA type (0 = residential; 5-9 = parks, cemeteries, airports and other
special areas) and its outer rings, simplified to about 5 m (Douglas-Peucker) with 5-decimal coordinates (about 1 m).
Holes are dropped: NYC's NTAs have none that matter for placing a venue.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

URL = "https://data.cityofnewyork.us/resource/9nt8-h7nd.geojson?$limit=1000"
CACHE = ROOT / "data" / "cache" / "nyc" / "nta2020.geojson"
SEED = ROOT / "data" / "seed" / "nyc_nta.json"
TOL = 0.00005   # degrees, about 5 m


def _perp(p, a, b) -> float:
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == dy == 0:
        return ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
    return ((x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2) ** 0.5


def simplify(pts: list, tol: float = TOL) -> list:
    """Douglas-Peucker, iterative (rings run to thousands of points)."""
    if len(pts) < 4:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        best, k = 0.0, None
        for m in range(i + 1, j):
            d = _perp(pts[m], pts[i], pts[j])
            if d > best:
                best, k = d, m
        if k is not None and best > tol:
            keep[k] = True
            stack += [(i, k), (k, j)]
    return [p for p, f in zip(pts, keep) if f]


def build(raw: dict) -> list[dict]:
    out = []
    for f in raw["features"]:
        p, g = f["properties"], f["geometry"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        rings = []
        for poly in polys:
            r = simplify([(float(x), float(y)) for x, y in poly[0]])
            if len(r) >= 4:
                rings.append([[round(x, 5), round(y, 5)] for x, y in r])
        out.append({"code": p["nta2020"], "name": p["ntaname"], "borough": p["boroname"],
                    "type": int(p.get("ntatype") or 0), "rings": rings})
    return sorted(out, key=lambda a: a["code"])


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    day = next((argv[i + 1] for i, a in enumerate(argv) if a == "--downloaded" and i + 1 < len(argv)), None)
    path = Path(args[0]) if args else CACHE
    if not path.exists():
        from dealfinder.atlas import thirdparty as tp
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        with open(part, "wb") as f:
            tp.request(URL, "nyc-nta", timeout=120, sink=f)
        part.rename(path)
    raw = json.loads(path.read_text())
    areas = build(raw)
    day = day or date.fromtimestamp(path.stat().st_mtime).isoformat()
    doc = {"source": "NYC Department of City Planning, 2020 Neighborhood Tabulation Areas (NYC Open Data 9nt8-h7nd)",
           "url": URL, "terms": "https://opendata.cityofnewyork.us/overview/#termsofuse", "downloaded": day,
           "simplified_deg": TOL, "areas": areas}
    SEED.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
    print(f"{path} ({path.stat().st_size:,} bytes): {len(areas)} NTAs -> {SEED} ({SEED.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main(sys.argv[1:])
