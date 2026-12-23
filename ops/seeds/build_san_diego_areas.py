"""Write data/seed/san_diego_areas.json: the City of San Diego's community planning areas, simplified, for the
neighborhood pages under /ca/san-diego (dealfinder/citypages.py; docs/DECISIONS.md "Food-first pages").

    .venv/bin/python ops/seeds/build_san_diego_areas.py RAW_GEOJSON --downloaded YYYY-MM-DD

RAW_GEOJSON is https://geo.sandag.org/server/rest/directories/downloads/Community_Plan_SD.geojson, linked from
https://data.sandiego.gov/datasets/community-planning-district-boundaries/ (Open Data Commons Public Domain Dedication
and License, read 2026-12-22). Same simplification as the NYC areas (build_nyc_nta.py). No network use.

CALLED gives the everyday name where the plan's name is not the one people use; a plan area that holds a better known
district carries both names. Areas that are not neighborhoods are dropped.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_nyc_nta import ROOT, TOL, simplify  # noqa: E402

SEED = ROOT / "data" / "seed" / "san_diego_areas.json"
URL = "https://geo.sandag.org/server/rest/directories/downloads/Community_Plan_SD.geojson"
DROP = {"MILITARY FACILITIES", "RESERVE AREA-Not a community plan"}
CALLED = {"UPTOWN": "Hillcrest and Uptown", "UNIVERSITY": "University City", "KEARNY MESA": "Kearny Mesa and Convoy",
          "CLAIREMONT MESA": "Clairemont", "OLD TOWN SAN DIEGO": "Old Town"}


def name_of(raw: str) -> str:
    raw = raw.strip()
    return CALLED.get(raw) or raw.removeprefix("MID-CITY:").title()


def main(argv: list[str]) -> None:
    raw = json.loads(Path(argv[0]).read_text())
    areas = []
    for f in raw["features"]:
        p, g = f["properties"], f["geometry"]
        if p["CPNAME"].strip() in DROP:
            continue
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        rings = [[[round(x, 5), round(y, 5)] for x, y in simplify([(float(q[0]), float(q[1])) for q in poly[0]])]
                 for poly in polys]
        areas.append({"code": str(p["CPCODE"]), "name": name_of(p["CPNAME"]), "rings": [r for r in rings if len(r) >= 4]})
    doc = {"place": "census:0666000", "source": "City of San Diego, Community Planning District Boundaries",
           "url": URL, "terms": "Open Data Commons PDDL 1.0", "downloaded": argv[argv.index("--downloaded") + 1],
           "simplified_deg": TOL, "areas": sorted(areas, key=lambda a: (a["name"], a["code"]))}
    SEED.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
    print(f"{len(areas)} areas -> {SEED} ({SEED.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main(sys.argv[1:])
