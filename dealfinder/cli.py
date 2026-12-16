"""dealfinder CLI.

  dealfinder near <lat> <lon> | "<place>" [--q "happy hour"] [--when ISO] [--wait s] [--json]   (Atlas, docs/ATLAS.md)

Onboarding, the morning refresh and the maintenance commands: python -m dealfinder.atlas.jobs --help.
"""
import argparse, json, sys


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dealfinder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    nr = sub.add_parser("near", help="Atlas: best deals near a point or a typed place (docs/ATLAS.md)")
    nr.add_argument("where", nargs="+", help='lat lon, or a place name ("North Park, San Diego")')
    nr.add_argument("--q", help='plain words: "happy hour", "cheap breakfast", "tacos under $10"')
    nr.add_argument("--when"); nr.add_argument("--radius", type=int); nr.add_argument("--limit", type=int, default=10)
    nr.add_argument("--full", action="store_true", help="every stored field per deal (fields=full)")
    nr.add_argument("--wait", type=float, default=25, help="seconds to hold while a new area is searched (default 25, max 90)")
    nr.add_argument("--exclude", help="comma list of deal ids already shown"); nr.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from . import public as V
    kw = dict(q=args.q, when=args.when, radius_m=args.radius, limit=args.limit, wait=min(args.wait, 90),
              exclude=args.exclude, fields="full" if args.full else None)
    try:
        if len(args.where) == 2 and all(w.replace(".", "", 1).lstrip("-").isdigit() for w in args.where):
            res = V.deals_near(lat=args.where[0], lon=args.where[1], **kw)
        else:
            res = V.deals_near(place=" ".join(args.where), **kw)
    except V.BadInput as e:
        print(f"error: {e}", file=sys.stderr); sys.exit(2)
    if args.json:
        print(json.dumps(res, indent=1)); return
    loc, cov = res["location"], res["coverage"]
    print(f"{loc.get('label') or ''}  ({loc['lat']}, {loc['lon']})  r={loc['radius_m']}m  for {loc['local_time']} {loc['tz']}"
          + (f"  (asked at {loc['asked_at']})" if loc.get("asked_at") else ""))
    print(f"coverage: {cov['status']}" + (f"  [{cov['note']}]" if cov.get("note") else ""))
    print(f"\n{res['say']}\n")
    def show(rows, start=1):
        from .atlas.search import distance_text
        for i, d in enumerate(rows, start):
            v = d["venue"]
            print(f"{i:2}. {d['title']}" + ("  [chain offer]" if d.get("chain") else "") + (f"  [{d['note']}]" if d.get("note") else "")
                  + f"\n    {v['name']} · {distance_text(v['distance_m'], loc['tz'])} · {d['when']['text']}"
                  + (f" ({d['when']['schedule']})" if d["when"].get("schedule") else "")
                  + (f" · {', '.join(d['gates'])}" if d.get("gates") else ""))
            print(f"    {d['trust_label']} · score {d['score']} · {(d.get('sources') or ['no source'])[0]}")
    if res.get("match"):
        print(f"Matched venue: {res['match']['venue']} ({res['match']['deals']} deals)\n")
    show(res["deals"])
    n = len(res["deals"])
    if res.get("chains"):
        print("\nChain offers at stores nearby:")
        show(res["chains"], n + 1)
        n += len(res["chains"])
    if res.get("also"):
        print("\nAlso (not what was asked for):")
        show(res["also"], n + 1)
    if res.get("farther"):
        print("\nFarther away:")
        show([res["farther"]], n + len(res.get("also") or []) + 1)
    if res.get("hint"):
        print(f"\nhint: {res['hint']}")


if __name__ == "__main__":
    main()
