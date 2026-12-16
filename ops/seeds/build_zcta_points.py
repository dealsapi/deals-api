"""Write data/seed/zcta_points.json: the internal point of every Census ZIP Code Tabulation Area in the 50 states and
DC, for typed ZIP codes (atlas/zcta.py; docs/DECISIONS.md "ZIP codes from the Census ZCTA file").

    .venv/bin/python ops/seeds/build_zcta_points.py [RAW_FILE] [--downloaded YYYY-MM-DD]

RAW_FILE is the Census gazetteer file (zip as published, or its .txt). Without it the file in data/cache/census/ is
used, and when that folder has none it is downloaded once through atlas/thirdparty.py (robots.txt honoured, the pace,
the refusal ladder, the request log): https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/
2024_Gaz_zcta_national.zip (U.S. Census Bureau, 2024 Gazetteer Files; public domain). No other network use.
"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dealfinder.atlas import zcta  # noqa: E402


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    day = next((argv[i + 1] for i, a in enumerate(argv) if a == "--downloaded" and i + 1 < len(argv)), None)
    path = Path(args[0]) if args else zcta.zcta_file(fetch=True)
    raw = zcta.read_raw(path)
    every = zcta.parse(raw)
    kept = zcta.build(raw)
    day = day or date.fromtimestamp(path.stat().st_mtime).isoformat()
    zcta.write_seed(kept, zcta.SEED, day)
    print(f"{path} ({path.stat().st_size:,} bytes): {len(every):,} ZCTAs outside the territories' ranges, "
          f"{len(kept):,} in the 50 states and DC -> {zcta.SEED} ({zcta.SEED.stat().st_size:,} bytes)")
    dropped = sorted(set(every) - set(kept))
    if dropped:
        print(f"dropped by the point test: {len(dropped)}: {' '.join(dropped[:40])}")


if __name__ == "__main__":
    main(sys.argv[1:])
