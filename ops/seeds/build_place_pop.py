#!/usr/bin/env python3
"""data/seed/place_pop_100k.json: the Census places of 100,000 people or more, for the national queue's order
(atlas/national.py, docs/DECISIONS.md "100k+ cities first in the national queue").

Sources (both U.S. Government works, public domain, no account):
  * Census Bureau, Vintage 2024 population estimates for cities and towns, sub-est2024.csv
    https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/cities/totals/sub-est2024.csv (read 2026-12-15)
  * the Census 2024 cartographic place file the queue already uses (onboard.CENSUS_URL)
Rows of summary level 162 (incorporated place) and 170 (consolidated city), joined on state FIPS + place code = the
place file's GEOID; POPESTIMATE2024 >= 100,000; the same join as docs/eval/top10-random-cities-2026-12-15/pick.py.

    python3 ops/seeds/build_place_pop.py sub-est2024.csv [cb_2024_us_place_500k.zip]
"""
import csv
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dealfinder.atlas.onboard import _FIPS, read_dbf  # noqa: E402

MIN_POP = 100_000
SOURCE = "https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/cities/totals/sub-est2024.csv"


def build(csv_path: str, place_zip: str) -> dict:
    z = zipfile.ZipFile(place_zip)
    dbf = next(n for n in z.namelist() if n.endswith(".dbf"))
    places = {d["GEOID"]: d for d in read_dbf(z.read(dbf))}
    pop = {}
    for r in csv.DictReader(open(csv_path, encoding="latin-1")):
        if r["SUMLEV"] in ("162", "170"):
            pop[r["STATE"] + r["PLACE"]] = int(r["POPESTIMATE2024"])
    rows = [{"geoid": g, "name": places[g].get("NAME"),
             "state": places[g].get("STUSPS") or _FIPS.get(places[g].get("STATEFP", ""), ""), "pop2024": p}
            for g, p in pop.items() if p >= MIN_POP and g in places]
    rows.sort(key=lambda r: (-r["pop2024"], r["geoid"]))
    return {"source": SOURCE, "read": "2026-12-15", "min_pop": MIN_POP, "join": "SUMLEV 162/170, STATE+PLACE = GEOID",
            "places": rows}


if __name__ == "__main__":
    zp = sys.argv[2] if len(sys.argv) > 2 else str(ROOT / "data" / "cache" / "census" / "cb_2024_us_place_500k.zip")
    out = build(sys.argv[1], zp)
    (ROOT / "data" / "seed" / "place_pop_100k.json").write_text(json.dumps(out, indent=1) + "\n")
    print(len(out["places"]), "places")
