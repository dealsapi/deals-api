"""A/B of a map reload from the local OSM extract (docs/DECISIONS.md 2026-11-27 "Monthly OSM extract"), store-only.

Run every phase on a COPY of a store, never data/atlas.db; set DEALFINDER_ATLAS_DB to that copy and ATLAS_OSM_EXTRACT
to the extract under test (run from the repo root with the server's .venv python; each phase in its own process,
since the store path binds at import). Every phase runs inside netguard.store_only (no socket, no model call); run it
under `sandbox-exec -p '(version 1)(allow default)(deny network*)'` too for an outer guard.

    snapshot OUT.json        the onboarded areas' OSM venues (id -> name, lat, lon), tile ages, deal rows per venue
    reload [--due]           every onboarded area's tile reloaded from the extract (venues.reload_from_extract, all
                             tiles: B-forced), or with --due only the tiles the production path would reload (B)
    asks OUT.json            24 fixed asks (2 per area) in-process at a fixed moment, ask-time map loading off
    report A.json B.json asksA.json asksB.json     the per-area table, held venues, answers same or not
    detail A.json B.json     deletes and what hung on them (must be nothing), held venues and rows, serving counts
"""
import json
import os
import sys
import time

os.environ.setdefault("ATLAS_ASK_MAP", "0")      # A and B answer from what is stored; no ask-time load in either
os.environ.setdefault("ATLAS_THIRD_PARTY_DB", "off")
from dealfinder.atlas import netguard, store, venues as V  # noqa: E402

# (area, lat, lon): a busy point in each onboarded city; asks at a fixed local moment (a Friday)
POINTS = [("New York, NY", 40.7549, -73.9840), ("San Diego, CA", 32.7115, -117.1597),
          ("Washington, DC", 38.9096, -77.0434), ("Houston, TX", 29.7420, -95.3780),
          ("Boston, MA", 42.3505, -71.0760), ("Chicago, IL", 41.8925, -87.6340),
          ("Philadelphia, PA", 39.9500, -75.1650), ("Atlanta, GA", 33.7810, -84.3830),
          ("Miami, FL", 25.7617, -80.1918), ("Dallas, TX", 32.8000, -96.8000),
          ("Phoenix, AZ", 33.4484, -112.0740), ("Los Angeles, CA", 34.0430, -118.2530)]
ASKS = [("happy hour", "2026-11-27T17:30"), ("lunch deals", "2026-11-27T12:15")]
NOW = "2026-11-27T22:00:00+00:00"


def areas(con):
    return [(r[0], json.loads(r[1] or "[]")) for r in con.execute("SELECT name, tiles FROM onboarded_area ORDER BY name")]


def snapshot(out):
    con = store.connect()
    res = {"areas": {}, "deals": {}, "tiles": {}}
    for name, tiles in areas(con):
        vs = {}
        for t in tiles:
            s, w, n, e = V.tile_bounds(t)
            for r in con.execute("SELECT venue_id, name, lat, lon FROM venues WHERE source='osm' AND lat>=? AND lat<? "
                                 "AND lon>=? AND lon<?", (s, n, w, e)):
                vs[r[0]] = [r[1], r[2], r[3], t]
        res["areas"][name] = vs
        st = {}
        for t in tiles:
            r = con.execute("SELECT status, fetched_at FROM venue_tiles WHERE tile=?", (t,)).fetchone()
            k = "none" if not r else f"{r[0]}:{'extract-1117' if (r[1] or '').startswith('2026-11-17T21:24') else (r[1] or '')[:7]}"
            st[k] = st.get(k, 0) + 1
        res["tiles"][name] = st
    for vid, n, a in con.execute("SELECT venue_id, COUNT(*), SUM(status='active') FROM deals WHERE venue_id IS NOT NULL "
                                 "GROUP BY venue_id"):
        res["deals"][vid] = [n, a or 0]
    res["held"] = V.map_gone(con)
    # (2026-11-27, Geofabrik A/B) the whole store: every venue id and what hangs on it (venues._HOLD_REFS + website),
    # so a reload's deletes can be checked for orphans; venue_facts rows with no venue; the held venues' active rows,
    # their hold and whether they would be served with the hold off
    ids = {r[0] for r in con.execute("SELECT venue_id FROM venues")}
    refs = {}
    for table, col, label in V._HOLD_REFS:
        refs[label] = sorted({r[0] for r in con.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL")}
                             & ids)
    refs["website"] = sorted(r[0] for r in con.execute("SELECT venue_id FROM venues WHERE TRIM(COALESCE(website,''))<>''"))
    res["store"] = {"venues": sorted(ids), "refs": refs,
                    "facts_orphans": con.execute("SELECT COUNT(DISTINCT venue_id) FROM venue_facts WHERE venue_id NOT IN "
                                                 "(SELECT venue_id FROM venues)").fetchone()[0],
                    "active_rows": con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0],
                    "venues_with_deals": con.execute("SELECT COUNT(DISTINCT d.venue_id) FROM deals d JOIN venues v ON "
                                                     "v.venue_id=d.venue_id").fetchone()[0]}
    from dealfinder.atlas import doubt, tiers
    hv = [h["venue_id"] for h in res["held"]]
    rows = [r for i in range(0, len(hv), 500) for r in con.execute(
        f"SELECT deal_id, venue_id, title FROM deals WHERE status='active' AND venue_id IN ({','.join('?' * len(hv[i:i + 500]))})",
        hv[i:i + 500])] if hv else []
    dids = [r[0] for r in rows]
    got = doubt.doubts(con, dids, NOW) if dids else {}
    base = tiers.load(con, dids, NOW, hold=False) if dids else {}
    res["held_rows"] = [{"deal_id": d, "venue_id": v, "title": t, "hold": got.get(d),
                         "served_otherwise": (base.get(d) or {}).get("tier") not in (None, "unserved")}
                        for d, v, t in rows]
    res["doubt_counts"] = doubt.counts(con, NOW)
    json.dump(res, open(out, "w"))
    print(json.dumps({"areas": {k: len(v) for k, v in res["areas"].items()}, "held": len(res["held"]),
                      "venues": len(ids)}))


def reload(due_only=False):
    """B: every tile of the onboarded areas reloaded (forced), or with due_only the production path (only the tiles
    venues.reload_due says are due: older than the extract's data and past their refresh age, or never loaded)."""
    con = store.connect()
    tiles = sorted({t for _, ts in areas(con) for t in ts})
    t0 = time.monotonic()
    r = V.reload_from_extract(tiles, due_only=due_only)
    print(json.dumps({**r, "asked_tiles": len(tiles), "wall_s": round(time.monotonic() - t0, 1),
                      "overpass_calls": sum(v for k, v in V.STATS.items() if k != "extract ok")}))


def asks(out):
    from dealfinder.atlas import search
    res = []
    for name, lat, lon in POINTS:
        for q, when in ASKS:
            r = search.search(lat, lon, when=when, intent=q, discover=False, _now=NOW)
            rows = [(d.get("id"), (d.get("venue") or {}).get("name"), d.get("title"))
                    for d in (r.get("deals") or []) + (r.get("chains") or [])]
            res.append({"area": name, "q": q, "when": when, "rows": rows, "coverage": r.get("coverage", {}).get("status"),
                        "venues": r.get("coverage", {}).get("venues")})
    json.dump(res, open(out, "w"), indent=1)
    print(json.dumps({"asks": len(res), "rows": sum(len(x["rows"]) for x in res)}))


def report(a_path, b_path, qa_path, qb_path):
    a, b = json.load(open(a_path)), json.load(open(b_path))
    print("| Area | Venues A | Venues B | Added | Removed | Renamed | Moved >50 m | Removed with active deals |")
    print("|---|---|---|---|---|---|---|---|")
    gone_active = []
    tot = [0] * 7
    for name in sorted(a["areas"]):
        va, vb = a["areas"][name], b["areas"].get(name, {})
        held = {h["venue_id"] for h in b["held"]}
        # B keeps held venues as rows: "removed" = not in the reloaded data (held or deleted)
        rem = [k for k in va if k not in vb or k in held]
        add = [k for k in vb if k not in va]
        both = [k for k in va if k in vb and k not in held]
        ren = sum(1 for k in both if va[k][0] != vb[k][0])
        mov = sum(1 for k in both if abs(va[k][1] - vb[k][1]) + abs(va[k][2] - vb[k][2]) > 0.0005)
        act = [k for k in rem if (a["deals"].get(k) or [0, 0])[1]]
        gone_active += [(name, k, va[k][0], a["deals"][k]) for k in act]
        row = [len(va), len(vb) - len([k for k in vb if k in held]), len(add), len(rem), ren, mov, len(act)]
        tot = [x + y for x, y in zip(tot, row)]
        print(f"| {name} | " + " | ".join(str(x) for x in row) + " |")
    print("| **All 12** | " + " | ".join(str(x) for x in tot) + " |")
    print(f"\nheld in B (venue_map_gone): {len(b['held'])}; with active deals: {sum(1 for h in b['held'] if h['deals_active'])}")
    print("tiles A:", json.dumps(a["tiles"]))
    print("tiles B:", json.dumps(b["tiles"]))
    deals_lost = sum(1 for k in a["deals"] if k not in b["deals"])
    print(f"venues with deal rows in A that have no deal rows in B: {deals_lost}")
    print("\nremoved venues with active deals (up to 30):")
    for name, k, nm, d in gone_active[:30]:
        print(f"  {name} | {k} | {nm} | deals {d[0]} (active {d[1]})")
    qa, qb = json.load(open(qa_path)), json.load(open(qb_path))
    same = 0
    print("\n| Area | Ask | Rows A | Rows B | Same rows |")
    print("|---|---|---|---|---|")
    for x, y in zip(qa, qb):
        s = x["rows"] == y["rows"]
        same += s
        print(f"| {x['area']} | {x['q']} | {len(x['rows'])} | {len(y['rows'])} | {'yes' if s else 'NO'} |")
        if not s:
            ia, ib = [r[0] for r in x["rows"]], [r[0] for r in y["rows"]]
            print(f"|  | only A: {[r for r in x['rows'] if r[0] not in ib][:5]} only B: "
                  f"{[r for r in y['rows'] if r[0] not in ia][:5]} | | | |")
    print(f"\nsame rows: {same} of {len(qa)}")
    json.dump(gone_active, open(os.path.splitext(b_path)[0] + "-gone-active.json", "w"))


def detail(a_path, b_path):
    """(2026-11-27, Geofabrik A/B) What the reload deleted and whether anything hung on it, the held venues (by area,
    why, old name, refs, active rows), the held rows that would otherwise be served, and the store-wide counts."""
    a, b = json.load(open(a_path)), json.load(open(b_path))
    sa, sb = a["store"], b["store"]
    gone = sorted(set(sa["venues"]) - set(sb["venues"]))
    hung = {}
    for label, vs in sa["refs"].items():
        for v in set(vs) & set(gone):
            hung.setdefault(v, []).append(label)
    area_of = {vid: name for name, vs in a["areas"].items() for vid in vs}
    held_new = [h for h in b["held"] if h["venue_id"] not in {x["venue_id"] for x in a["held"]}]
    print(json.dumps({"venues_A": len(sa["venues"]), "venues_B": len(sb["venues"]), "deleted": len(gone),
                      "deleted_with_refs": len(hung), "deleted_with_refs_ids": sorted(hung)[:20],
                      "facts_orphans_A": sa["facts_orphans"], "facts_orphans_B": sb["facts_orphans"],
                      "active_rows_A": sa["active_rows"], "active_rows_B": sb["active_rows"],
                      "venues_with_deals_A": sa["venues_with_deals"], "venues_with_deals_B": sb["venues_with_deals"],
                      "held_A": len(a["held"]), "held_B": len(b["held"]), "held_new_in_B": len(held_new)}, indent=1))
    by = {}
    for h in held_new:
        k = (area_of.get(h["venue_id"], "?"), h.get("why") or "gone")
        by[k] = by.get(k, 0) + 1
    print("held in B (new) by area and why:", json.dumps({f"{k[0]} / {k[1]}": n for k, n in sorted(by.items())}))
    print("\nheld venues with deal rows (B):")
    for h in b["held"]:
        if h.get("deals_total"):
            print(f"  {area_of.get(h['venue_id'], '?')} | {h['venue_id']} | {h['name']} | why {h.get('why')} | "
                  f"old {h.get('old_name')} | active {h['deals_active']} of {h['deals_total']} | refs {h.get('refs')}")
    hr = b["held_rows"]
    print(f"\nactive rows on held venues: {len(hr)}; held by map_*: "
          f"{sum(1 for r in hr if (r['hold'] or '').startswith('map_'))}; of those served with the hold off: "
          f"{sum(1 for r in hr if (r['hold'] or '').startswith('map_') and r['served_otherwise'])}")
    for r in hr:
        print(f"  {r['venue_id']} | {r['deal_id']} | {r['hold']} | served otherwise {r['served_otherwise']} | "
              f"{(r['title'] or '')[:70]}")
    for k in ("A", "B"):
        d = (a if k == "A" else b)["doubt_counts"]
        print(f"doubt counts {k}: map_gone {d.get('map_gone')} map_renamed {d.get('map_renamed')} total {d.get('total')}; "
              f"served otherwise: map_gone {d['served_otherwise'].get('map_gone')} map_renamed "
              f"{d['served_otherwise'].get('map_renamed')} total {d['served_otherwise'].get('total')}")
    json.dump({"held_new": held_new, "deleted": gone}, open(os.path.splitext(b_path)[0] + "-detail.json", "w"), indent=1)


if __name__ == "__main__":
    cmd = sys.argv[1]
    with netguard.store_only(f"extract-ab {cmd}"):
        if cmd == "snapshot":
            snapshot(sys.argv[2])
        elif cmd == "reload":
            reload(due_only="--due" in sys.argv[2:])
        elif cmd == "detail":
            detail(*sys.argv[2:4])
        elif cmd == "asks":
            asks(sys.argv[2])
        elif cmd == "report":
            report(*sys.argv[2:6])
