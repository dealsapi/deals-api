"""The same health check for every onboarded area, a part of the coverage report (docs/DECISIONS.md 2026-12-22 "Every area
gets the same health check"). Stored data only.

Each area's independent venues go through one funnel (STAGES), and each stage's pass rate is compared with what the same mix
of venues (type, and size of area) passes everywhere else. A stage well under that is named with its likely cause and the
command that repairs it. Cities marked `promised` in data/seed/national_first.json are always listed.

    report(con, areas, per, est)   every area's funnel and findings (national.coverage calls it with its own venue rows)
    jobs city-health --area X      one area: its funnel, and why its sites show no deal (table site_reason, PR #397)"""
from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict

from . import national

STAGES = ("website known", "reachable", "readable", "deal wording", "stored", "checked", "shown")
UNREACHED = ("dead", "unreached", "failed")
LOW, Z, MIN_N = 0.7, -3.0, 30        # a stage is out of line under LOW of its expected rate, beyond chance, on MIN_N venues
LOW_IN_AREA = 0.85                   # ... in an area already out of line or promised, so its smaller leaks are named too
AREA_LOW = 0.6                       # an area is out of line when it shows under this share of what similar areas show
MAP_LOW = 0.7                        # ... and its map when it holds under this share of what areas of its size hold
PEERS = 40                           # areas closest in size a map is compared with (map_typical)
SIZES = (100, 300, 1000)
TOP = 25                             # areas listed
DEAD = 0.35                          # an area with this share of its sites marked dead is named, out of line or not


# ------------------------------------------------------------------------------------------------ the funnel
def venue_flags(con, rows: list[dict]) -> None:
    """Set r["f"], how many STAGES in a row the venue passes, and r["why"], the verdict that stopped its site."""
    from . import row_check, venue_state
    hosts, waiting = venue_state.host_index(force=True), set(row_check.pending(con))
    for r in rows:
        ds = r["deals"]
        e = hosts.get(venue_state._host(r["url"]), {}) if r["url"] else {}
        read = bool(ds or e.get("offer") or e.get("wording") or e.get("none"))
        why = r["why"] = None if read else (e.get("bad") or (None,))[0]
        passed = (r["site"] or ds, read or (why and why not in UNREACHED), read, e.get("offer") or e.get("wording") or ds, ds,
                  any(d not in waiting for d in ds), r["shown"])
        # a site nobody has tried yet is neither reachable nor not: it is left out of every later stage
        r["untried"] = bool(r["site"] and not e and not ds)
        r["f"] = next((i for i, p in enumerate(passed) if not p), len(STAGES))


def _cells(ind: list[dict]) -> dict:
    """{(stage, venue type, size of area): [venues that got there, venues that passed]}; stage "all": shown at the end."""
    out: dict = defaultdict(lambda: [0, 0])
    band = sum(len(ind) >= x for x in SIZES)
    for r in ind:
        last = 0 if r["untried"] else min(r["f"], len(STAGES) - 1)
        for i, ok in [(i, r["f"] > i) for i in range(last + 1)] + [("all", r["f"] == len(STAGES))]:
            c = out[(i, r["amenity"], band)]
            c[0] += 1
            c[1] += ok
    return out


def _against(cells: dict, nat: dict, stage) -> dict:
    """have / n of one stage, what the same mix of venues passes elsewhere, their ratio and z."""
    n = have = exp = var = 0.0
    for k, (cn, ck) in cells.items():
        if k[0] == stage:
            tn, tk = nat[k]
            p = (tk - ck) / (tn - cn) if tn > cn else ck / cn        # everywhere else
            n, have, exp, var = n + cn, have + ck, exp + cn * p, var + cn * p * (1 - p)
    return {"n": int(n), "have": int(have), "expected": round(exp, 1), "ratio": round(have / exp, 2) if exp else None,
            "z": round((have - exp) / math.sqrt(var), 1) if var else 0.0}


def map_typical(sizes: dict[str, tuple[int, int]]) -> dict[str, float]:
    """{area: the median mapped / estimated venues of the PEERS areas closest to it in size}. The estimate is a raw count
    of map records, closed and doubled ones too, and holds more of those in a big city: New York's full map is 61% of it,
    a small town's 96%. So a map is only compared with maps of its size."""
    by = sorted(sizes, key=lambda k: sizes[k][1])
    out = {}
    for i, k in enumerate(by):
        near = [x for x in by[max(0, i - PEERS):i + PEERS + 1] if x != k]
        near = sorted(near, key=lambda x: abs(math.log(sizes[x][1] / sizes[k][1])))[:PEERS]
        out[k] = statistics.median(sizes[x][0] / sizes[x][1] for x in near) if near else 1.0
    return out


def cause(stage: str, why: Counter) -> tuple[str, str | None]:
    """(likely cause, the `jobs` command that repairs it or None) of a flagged stage. why: verdicts of the area's sites."""
    theirs = why["refused"] + why["robots"] >= why["not_own_site"] + why["parked"]      # a refusal is never worked around
    return {
        "on the map": ("map tiles missing, or loaded before all venue sources were added", "relay-tiles"),
        "website known": ("no website found for these venues", "find-sites"),
        "reachable": ("sites gave no answer when tried", "unreached --backlog"),
        "readable": ("sites answer but cannot be used: " + ", ".join(f"{k} {n}" for k, n in why.most_common()
                                                                     if k not in UNREACHED)[:90],
                     None if theirs else "find-sites --stale"),
        "deal wording": ("sites were read and show few deals: real, or read badly", None),
        "stored": ("pages with deal wording have no stored deal: most have none", None),
        "checked": ("new deals wait for the row check: the morning settles them", None),
        "shown": ("stored deals are held from answers: the morning judges them", None)}[stage]


def report(con, areas: list[dict], per: list[list[dict]], est: dict[str, int]) -> list[dict]:
    """One row an area, those listed first (`listed`: promised, then out of line by venues missing). areas, per:
    national.area_venues over rows venue_flags has marked. est: {area key: venues the map sources hold there}."""
    promised = [a["key"] for a in national.first_areas() if a.get("promised")]
    named = [(a, vs) for a, vs in zip(areas, per) if not a["area_key"].startswith("bbox:")]    # a box doubles its city
    areas, per = [a for a, _ in named], [vs for _, vs in named]
    inds = [[v for v in vs if not v["chain"]] for vs in per]
    cells = [_cells(ind) for ind in inds]
    nat: dict = defaultdict(lambda: [0, 0])
    for c in cells:
        for k, (n, h) in c.items():
            nat[k][0] += n
            nat[k][1] += h
    typical = map_typical({a["area_key"]: (len(vs), est[a["area_key"]]) for a, vs in zip(areas, per)
                           if est.get(a["area_key"], 0) >= MIN_N})
    out = []
    for a, vs, ind, c in zip(areas, per, inds, cells):
        key, end = a["area_key"], _against(c, nat, "all")
        off = bool(end["n"] >= MIN_N and end["expected"] and end["ratio"] < AREA_LOW and end["z"] < Z)
        low = LOW_IN_AREA if off or key in promised else LOW
        stages = {s: _against(c, nat, i) for i, s in enumerate(STAGES)}
        found = [{"stage": s, **x} for s, x in stages.items()
                 if x["n"] >= MIN_N and x["expected"] and x["ratio"] < low and x["z"] < Z]
        want = round(typical.get(key, 0) * est.get(key, 0))
        if len(vs) < MAP_LOW * want:
            found.append({"stage": "on the map", "have": len(vs), "n": est[key], "expected": want,
                          "ratio": round(len(vs) / want, 2)})
        why = Counter(v["why"] for v in ind if v["why"])
        for f in found:
            f["cause"], job = cause(f["stage"], why)
            f["repair"] = f'jobs {job} --area {key} --apply' if job else None
        found.sort(key=lambda f: f["ratio"])
        out.append({"key": key, "name": a["name"], "independents": len(ind), "shown": end["have"], "expected": end["expected"],
                    "ratio": end["ratio"], "sites": sum(v["site"] for v in ind), "dead": sum(why[k] for k in UNREACHED), "stages": stages, "findings": found, "out_of_line": off,
                    "promised": key in promised, "listed": off or key in promised})
    return sorted(out, key=lambda r: (promised.index(r["key"]) if r["promised"] else len(promised), not r["out_of_line"],
                                      r["shown"] - r["expected"]))


def text(rows: list[dict]) -> list[str]:
    """The coverage report's lines on it."""
    off = [r for r in rows if r["out_of_line"]]
    L = ["", "## Areas against similar areas", "",
         f"{len(off)} of {len(rows)} areas are out of line, about {sum(r['expected'] - r['shown'] for r in off):.0f} venues with "
         "deals short. Expected: what the same mix of venues shows elsewhere. The promised cities, then the worst.", "",
         "| area | shown | expected | share | weakest stage | likely cause | repair |", "|---|---|---|---|---|---|---|"]
    for r in [r for r in rows if r["listed"]][:TOP + sum(r["promised"] for r in rows)]:
        f = (r["findings"] or [{}])[0]
        L.append(f"| {r['name']}{' (promised)' if r['promised'] else ''} | {r['shown']} | {r['expected']:.0f} | "
                 f"{r['ratio'] or 0:.0%} | {f.get('stage', '-')} | {f.get('cause', '-')} | {f.get('repair') or '-'} |")
    dead = sorted((r for r in rows if not r["out_of_line"] and r["sites"] >= MIN_N and r["dead"] >= DEAD * r["sites"]),
                  key=lambda r: -r["dead"])
    return L + ["", f"{len(dead)} more areas are in line but have {DEAD:.0%} or more of their sites marked dead: " + "; ".join(
        f"{r['name']} {r['dead']} of {r['sites']}" for r in dead)]


# ------------------------------------------------------------------------------------------------ one area
def reasons(con, ind: list[dict]) -> Counter:
    """Why the venues of an area show no deal, counted: the stage each stopped at, with the reason stored for its site
    (site_reason: the rule that dropped its rows) or its deals (the tier's reason)."""
    from . import discover, tiers
    kept = {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='site_reason'").fetchone():
        kept = {k: json.loads(d) for k, d in con.execute("SELECT key, detail FROM site_reason")}
    tier = tiers.load(con, [v["deals"][0] for v in ind if v["deals"] and not v["shown"]])
    n: Counter = Counter()
    for v in ind:
        if v["shown"]:
            n["shows a deal"] += 1
        elif v["deals"]:
            why = (tier.get(v["deals"][0]) or {}).get("reasons") or "no tier yet"
            n["held: " + re.split("[,;(]", why if isinstance(why, str) else why[0])[0].strip()] += 1
        elif not v["site"] or v["untried"] or v["why"]:
            n["no website known" if not v["site"] else "not tried yet" if v["untried"] else f"site {v['why']}"] += 1
        else:
            d = kept.get(discover._site_key(v["url"]))
            n["read, no reason kept" if d is None else
              "read, dropped by " + max(d["dropped"], key=d["dropped"].get) if d.get("dropped") else
              "read, no deal found"] += 1
    return n


def add_parser(sub) -> None:
    p = sub.add_parser("city-health", help="(2026-12-22) one area of the coverage report: its funnel against similar areas, "
                                           "and why its venues show no deal (reads the store only)")
    p.add_argument("--area", required=True, help='an onboarded area, "City, ST"')


def cli(a) -> int:
    from . import store
    con = store.connect()
    c, per = national.coverage_of(con)
    r = next((x for x in c["health"] if a.area in (x["name"], x["key"])), None)
    if not r:
        print(f"{a.area} is not an onboarded area")
        return 2
    print(f"{r['name']}: {r['shown']} venues show a deal, {r['expected']:.0f} expected")
    for s, x in r["stages"].items():
        print(f"  {s:14}{x['have']:>7} of {x['n']:<7}{x['ratio'] or 0:>5.0%} of similar areas")
    for f in r["findings"]:
        print(f"  low: {f['stage']}: {f['cause']}{'; ' + f['repair'] if f['repair'] else ''}")
    for why, n in reasons(con, [v for v in per[r["key"]] if not v["chain"]]).most_common():
        print(f"  {n:>6}  {why}")
    return 0
