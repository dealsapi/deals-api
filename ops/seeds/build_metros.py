#!/usr/bin/env python3
"""data/seed/metros.json: every US metropolitan statistical area, most people first, with its boundary, for the national
queue's order (atlas/national.py, docs/DECISIONS.md "Metros, not city limits").

Sources (both U.S. Government works, public domain, no account; read 2026-12-22):
  * Census Bureau, Vintage 2024 population estimates for metropolitan areas, cbsa-est2024-alldata.csv
    https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/metro/totals/cbsa-est2024-alldata.csv
  * Census 2024 cartographic boundary file of metropolitan / micropolitan areas (1:500,000), simplified to TOL
    https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_cbsa_500k.zip

    python3 ops/seeds/build_metros.py cbsa-est2024-alldata.csv cb_2024_us_cbsa_500k.zip
"""
import csv
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dealfinder.atlas.onboard import read_dbf, read_shp, simplify_ring  # noqa: E402

TOL = 0.005                     # degrees, ~500 m: a metro is whole counties, and an area is placed by its venues' centre
SOURCES = ["https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/metro/totals/cbsa-est2024-alldata.csv",
           "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_cbsa_500k.zip"]


def build(csv_path: str, shp_zip: str) -> list[dict]:
    z = zipfile.ZipFile(shp_zip)
    base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
    shapes = {d["GEOID"]: rings for d, rings in zip(read_dbf(z.read(base + ".dbf")), read_shp(z.read(base + ".shp")))}
    rows = [r for r in csv.DictReader(open(csv_path, encoding="latin-1"))
            if r["LSAD"] == "Metropolitan Statistical Area" and not r["MDIV"] and not r["STCOU"]]
    out = [{"cbsa": r["CBSA"], "name": r["NAME"], "pop2024": int(r["POPESTIMATE2024"]),
            "rings": [[(round(x, 3), round(y, 3)) for x, y in s]
                      for s in (simplify_ring(ring, TOL) for ring in shapes[r["CBSA"]]) if s]} for r in rows]
    return sorted(out, key=lambda m: (-m["pop2024"], m["cbsa"]))


if __name__ == "__main__":
    ms = build(sys.argv[1], sys.argv[2])
    lines = ",\n".join(json.dumps(m, separators=(",", ":")) for m in ms)
    (ROOT / "data" / "seed" / "metros.json").write_text(
        '{"sources": %s, "read": "2026-12-22", "metros": [\n%s\n]}\n' % (json.dumps(SOURCES), lines))
    print(len(ms), "metros")
