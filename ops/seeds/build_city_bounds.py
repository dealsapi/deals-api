"""Write data/seed/city_bounds.json: the Census place boundary of the 200 benchmark cities, for `jobs onboard`.

    python ops/seeds/build_city_bounds.py CITIES_JSON BOUNDS_JSON OUT_JSON

CITIES_JSON is the benchmark city list (audit folder roll/cities.json: name, state, Census GEOID, population, the old
screen circle's centre and radius_km). BOUNDS_JSON is roll/city_bounds.json, built by roll/build_city_bounds.py from
the U.S. Census Bureau 2024 cartographic boundary file of places, 1:500,000 (public domain;
https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip, downloaded 2026-11-19), each ring simplified
by Douglas-Peucker at 0.0003 degrees (about 30 m) and rounded to 5 decimals. The same file serves any other US place:
`jobs onboard` reads it with its own stdlib shapefile reader (atlas/onboard.py `census_area`), so this bundle is only
the offline copy for the cities we measure. Stdlib only; no network.
"""
import json
import sys


def main(cities_path: str, bounds_path: str, out_path: str) -> None:
    cities = json.load(open(cities_path))["cities"]
    b = json.load(open(bounds_path))
    out = {"source": b["source"], "downloaded": b["downloaded"], "simplify_tol_deg": b["simplify_tol_deg"],
           "licence": "U.S. Government work, no copyright (17 U.S.C. 105); cite as U.S. Census Bureau, "
                      "cb_2024_us_place_500k, 2024 Cartographic Boundary Files (docs/ATLAS.md 'Licences and attribution')",
           "note": "Generalised (1:500,000) and clipped to the shoreline: for choosing venues to read (jobs onboard, "
                   "with a 300 m edge allowance), not for precise boundary tests (Census file description, read "
                   "2026-11-20)",
           "format": "geoid -> {name, state, census_name, population_2024, circle: the 2026-11-19 screen disc "
                     "{lat, lon, radius_km}, rings: [[[lon, lat], ...], ...] (outer rings and holes; even-odd rule)}",
           "cities": {}}
    for c in cities:
        rings = b["bounds"].get(c["geoid"])
        if not rings:
            continue
        out["cities"][c["geoid"]] = {"name": c["name"], "state": c["state"], "census_name": c["census_name"],
                                     "population_2024": c["population_2024"],
                                     "circle": {"lat": c["lat"], "lon": c["lon"], "radius_km": c["radius_km"]},
                                     "rings": rings}
    with open(out_path, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"{len(out['cities'])} of {len(cities)} cities -> {out_path}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
