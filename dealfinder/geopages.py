"""NYC neighbourhood pages on dealsapi.dev: static, crawlable lists of current happy hours and specials that search
engines and AI search can cite ("happy hours in the East Village"), each linking to the API, MCP and quickstart.

  .venv/bin/python -m dealfinder.geopages build      # devsite build + /nyc pages into data/bot-site/ (needs network)
  .venv/bin/python -m dealfinder.geopages stats      # what a build would write, from the store alone (no network)
  zsh ops/site-deploy.sh                             # build, check, then `wrangler deploy` (after the morning job)

Where the rows come from: the store (data/atlas.db, or DEALFINDER_ATLAS_DB), read only. A deal is listed when the ask
path serves it (`objects.serving`: status, serving tier, holds, owner decisions, closed and out-of-scope venues, chain
copies), it is a venue's own deal (not a chain-wide offer), it is redeemed at the venue (not online, delivery, pickup or
app-only), and one of its sources is the venue's own website (that link is shown). Venues are placed in New York
City's 2020 Neighborhood Tabulation Areas (data/seed/nyc_nta.json, ops/seeds/build_nyc_nta.py); parts of one area
("Harlem (North)", "Harlem (South)") share a page.

Pages (paths without .html; the Worker's auto-trailing-slash serves the .html files):
  /nyc                    the map (site/assets/map.js, self-hosted MapLibre GL JS, OpenFreeMap tiles) over
                          /nyc/deals.json, /nyc/areas.json and /nyc/landmarks.json; under it, for readers without
                          script and for crawlers, the happy hours on today per neighbourhood, linking to the pages
  /nyc/<borough>          the borough's neighbourhood pages, and every listed deal in its thinner areas
  /nyc/<neighbourhood>    every listed deal in a neighbourhood with at least MIN_VENUES venues that have one
  /<state>/<city>, /cities  other US cities that clear the bar of dealfinder/citypages.py (built here too)

No doorway pages: a neighbourhood below MIN_VENUES gets no page of its own (its deals are on the borough page). No
request, demand or usage data is read or shown: only venue deal facts. No ratings, no ranking, no endorsement.
The map filters, sorts and measures distance in the visitor's browser; their position is never sent to us.
docs/DECISIONS.md "NYC neighbourhood pages on dealsapi.dev" and "The /nyc map".
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import devsite as D

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED = os.path.join(REPO, "data", "seed", "nyc_nta.json")
TZ = ZoneInfo("America/New_York")
MIN_VENUES = 10          # a neighbourhood page needs this many venues with a listed deal (else: borough page only)
FLOOR = 300              # fewer listed NYC deals than this: refuse to build (a broken store must not blank the pages)
BOROUGHS = ("Manhattan", "Brooklyn", "Queens", "Bronx", "Staten Island")
NYC_BBOX = (40.49, 40.92, -74.26, -73.69)      # lat lo, lat hi, lon lo, lon hi; the NTA polygons decide
OFF_PREMISES = {"online", "delivery", "pickup", "app"}
CONDITION_KINDS = ("audience", "min_spend", "with_purchase", "dine_in_only", "location_in_venue", "limit")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
BORO_EXAMPLE = 5         # happy hours on today shown per neighbourhood on /nyc
ELSEWHERE_CAP = 400      # rows of thinner areas on a borough page
AGE_LINE = ("Drink deals are for people aged 21 or older; venues check ID and may refuse service. Please drink "
            "responsibly, and never drink and drive.")
_PART = re.compile(r"\s*\((?:North|South|East|West|Central)\)")
_JOINED = {"Bedford-Stuyvesant"}       # NTA names with a hyphen inside one neighbourhood's own name


# ---- places ---------------------------------------------------------------------------------------------------------

def slug(s: str) -> str:
    s = s.lower().replace("'", "").replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def display_name(base: str) -> str:
    """'Midtown South-Flatiron-Union Square' -> 'Midtown South, Flatiron and Union Square' (NTA names join areas
    with hyphens; a hyphen inside one name, 'Bedford-Stuyvesant', is kept)."""
    for j in _JOINED:
        base = base.replace(j, j.replace("-", "‑"))
    parts = [p.replace("‑", "-") for p in base.split("-")]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def load_areas(path: str = SEED) -> list[dict]:
    """NTAs with their page group: parts of one neighbourhood ('Harlem (North)') share the group 'Harlem'."""
    with open(path) as f:
        doc = json.load(f)
    out = []
    for a in doc["areas"]:
        base = _PART.sub("", a["name"]).strip()
        boxes = [(min(p[1] for p in r), max(p[1] for p in r), min(p[0] for p in r), max(p[0] for p in r))
                 for r in a["rings"]]
        out.append({**a, "base": base, "boxes": boxes})
    return out


def _inside(lon: float, lat: float, ring: list) -> bool:
    c, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def area_of(lat: float, lon: float, areas: list[dict]) -> dict | None:
    for a in areas:
        for box, ring in zip(a["boxes"], a["rings"]):
            if box[0] <= lat <= box[1] and box[2] <= lon <= box[3] and _inside(lon, lat, ring):
                return a
    return None


# ---- deal facts -----------------------------------------------------------------------------------------------------

def _clock(t: str | None) -> str:
    if not t or not re.match(r"^\d{1,2}:\d{2}", t):
        return ""
    h, m = int(t[:2].rstrip(":")), int(t.split(":")[1][:2])
    if h in (0, 24) and m == 0:
        return "midnight"
    if h == 12 and m == 0:
        return "noon"
    suf = "am" if h % 24 < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}{':%02d' % m if m else ''} {suf}"


def hours_text(start: str | None, end: str | None) -> str:
    s, e = _clock(start), _clock(end)
    if s and e:
        return f"{s}–{e}"
    if s:
        return f"from {s}"
    if e:
        return f"until {e}"
    return "During opening hours"


def days_text(days) -> str:
    if days is None or (isinstance(days, list) and sorted(set(days)) == list(range(7))):
        return "Every day"
    ds = sorted({int(d) for d in days if 0 <= int(d) <= 6})
    if not ds:
        return "Every day"
    runs, cur = [], [ds[0]]
    for d in ds[1:]:
        if d == cur[-1] + 1:
            cur.append(d)
        else:
            runs.append(cur)
            cur = [d]
    runs.append(cur)
    bits = [f"{DAYS[r[0]]}–{DAYS[r[-1]]}" if len(r) > 2 else ", ".join(DAYS[x] for x in r) for r in runs]
    return ", ".join(bits)


def _money(p: float) -> str:
    return f"${p:,.0f}" if float(p).is_integer() else f"${p:,.2f}"


def price_text(row: dict) -> str:
    items = row.get("items") or []
    prices = sorted({float(i["price"]) for i in items if isinstance(i, dict) and isinstance(i.get("price"), (int, float))
                     and i["price"] > 0})
    if row.get("deal_type") == "free_item" or (row.get("price") == 0 and not prices):
        return "Free"
    if len(prices) > 1:
        return f"{_money(prices[0])}–{_money(prices[-1])}"
    p = prices[0] if prices else row.get("price")
    if isinstance(p, (int, float)) and p > 0:
        return _money(p)
    if row.get("savings_pct"):
        pct = row["savings_pct"] * 100 if 0 < row["savings_pct"] < 1 else row["savings_pct"]   # some rows hold 0.15
        return f"{pct:g}% off"
    if row.get("savings_abs"):
        return f"{_money(row['savings_abs'])} off"
    return "See deal"


def is_happy_hour(row: dict) -> bool:
    return row.get("deal_type") == "happy_hour" or "happy hour" in (
        f"{row.get('title') or ''} {row.get('summary') or ''}").lower()


def on_day(row: dict, day: date) -> bool:
    days = row.get("days")
    if days is not None and day.weekday() not in days:
        return False
    iso = day.isoformat()
    return not ((row.get("valid_from") and row["valid_from"] > iso) or (row.get("valid_to") and row["valid_to"] < iso))


def _start_key(row: dict) -> str:
    return row.get("start_time") or "99:99"


# ---- collect from the store -----------------------------------------------------------------------------------------

def _json(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None


def collect(con: sqlite3.Connection, now: datetime | None = None, areas: list[dict] | None = None,
            serving=None) -> dict:
    """Every listed NYC deal, placed in its neighbourhood. serving: {deal_id: {"served": bool}} for tests; default
    objects.serving (the ask path's own pool rules). Reads only."""
    now = (now or datetime.now(timezone.utc)).astimezone(TZ)
    areas = areas if areas is not None else load_areas()
    con.row_factory = sqlite3.Row
    lo, hi, wlo, whi = NYC_BBOX
    rows = [dict(r) for r in con.execute(
        "SELECT d.deal_id, d.venue_id, d.title, d.summary, d.items, d.deal_type, d.days, d.start_time, d.end_time, "
        "d.valid_from, d.valid_to, d.channel, d.price, d.savings_abs, d.savings_pct, d.last_checked, "
        "v.name AS venue_name, v.addr, v.lat, v.lon, v.amenity, v.website "
        "FROM deals d JOIN venues v ON v.venue_id = d.venue_id "
        "WHERE d.status = 'active' AND d.scope = 'venue' AND v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ?",
        (lo, hi, wlo, whi))]
    rows = [r for r in rows if (r.get("channel") or "any") not in OFF_PREMISES]
    placed = []
    cache: dict = {}
    for r in rows:
        key = (r["lat"], r["lon"])
        if key not in cache:
            cache[key] = area_of(r["lat"], r["lon"], areas)
        if cache[key] is not None:
            r["area"] = cache[key]
            placed.append(r)
    ids = [r["deal_id"] for r in placed]
    if serving is None:
        from .atlas import objects
        serving = objects.serving(con, ids)
    placed = [r for r in placed if (serving.get(r["deal_id"]) or {}).get("served")]
    ev: dict = defaultdict(list)
    cond: dict = defaultdict(list)
    keep = [r["deal_id"] for r in placed]
    for i in range(0, len(keep), 800):
        chunk = keep[i:i + 800]
        qs = ",".join("?" * len(chunk))
        for e in con.execute(f"SELECT deal_id, url, kind, page_confirmed, checked_at FROM evidence WHERE deal_id IN "
                             f"({qs}) AND kind = 'venue_site'", chunk):
            ev[e["deal_id"]].append(dict(e))
        for c in con.execute(f"SELECT deal_id, kind, text FROM deal_condition WHERE deal_id IN ({qs}) ORDER BY ord",
                             chunk):
            if c["kind"] in CONDITION_KINDS and c["text"]:
                cond[c["deal_id"]].append(c["text"])
    deals = []
    for r in placed:
        srcs = sorted(ev.get(r["deal_id"]) or [], key=lambda e: (-(e["page_confirmed"] or 0), e["url"]))
        srcs = [e for e in srcs if str(e["url"]).startswith(("https://", "http://"))]
        if not srcs:
            continue                                  # the venue's own page is the promise: no such link, no row
        a = r.pop("area")
        days = _json(r.get("days"))
        r.update(items=_json(r.get("items")) or [], days=days if isinstance(days, list) else None,
                 source=srcs[0]["url"], checked=(r.get("last_checked") or srcs[0].get("checked_at") or "")[:10],
                 conditions=list(dict.fromkeys(cond.get(r["deal_id"]) or []))[:2],
                 group=(a["borough"], a["base"]), nta=a["name"])
        deals.append(r)
    if len(deals) < FLOOR:
        raise RuntimeError(f"only {len(deals)} listed NYC deals (floor {FLOOR}): the store looks wrong; not building")
    return model(deals, now)


def dedupe(deals: list[dict]) -> list[dict]:
    """One row per deal as a person sees it: the map can hold one venue twice ('11th St. Bar' and '11th Street Bar'
    at one address, both with the deal read off the same page). Same words, same source page, same days and hours:
    keep the record with an address (then the longer name, then the id, so the choice is stable)."""
    best: dict = {}
    for d in deals:
        k = (re.sub(r"\s+", " ", d["title"].lower()).strip(), d["source"].rstrip("/"),
             tuple(d["days"]) if d["days"] is not None else None, d.get("start_time"), d.get("end_time"))
        rank = (1 if d.get("addr") else 0, len(d["venue_name"]), d["venue_id"])
        if k not in best or rank > best[k][0]:
            best[k] = (rank, d)
    return [d for _, d in best.values()]


def model(deals: list[dict], now: datetime) -> dict:
    """Group listed deals into neighbourhood pages (MIN_VENUES or more venues) and borough pages."""
    now = now.astimezone(TZ)
    deals = dedupe(deals)
    by_group: dict = defaultdict(list)
    for d in deals:
        by_group[d["group"]].append(d)
    pages, thin = {}, defaultdict(list)
    used: set = set()
    for (boro, base), ds in sorted(by_group.items()):
        venues = {d["venue_id"] for d in ds}
        if len(venues) < MIN_VENUES:
            thin[boro] += ds
            continue
        s = slug(base)
        if s in used or s in {slug(b) for b in BOROUGHS}:
            s = f"{s}-{slug(boro)}"
        used.add(s)
        lat = sum(d["lat"] for d in ds) / len(ds)
        lon = sum(d["lon"] for d in ds) / len(ds)
        pages[s] = {"slug": s, "base": base, "name": display_name(base), "borough": boro, "deals": ds,
                    "venues": len(venues), "lat": round(lat, 4), "lon": round(lon, 4),
                    "ntas": sorted({d["nta"] for d in ds})}
    return {"now": now, "today": now.date(), "pages": pages, "thin": dict(thin),
            "deals": len(deals), "venues": len({d["venue_id"] for d in deals})}


# ---- the map's data (/nyc/deals.json, /nyc/areas.json, /nyc/landmarks.json) --------------------------------------
# Built each morning with the pages; the browser filters, measures distance and sorts on its own, so where a visitor is
# never reaches us. Only venue deal facts go in (an allowlist of keys, tests/test_geopages.py); nothing about requests.

LANDMARKS = os.path.join(REPO, "data", "seed", "nyc_landmarks.json")
MAP_DATA_VERSION = 1
MAP_MAX_BYTES = 3_000_000     # deals.json above this: split per borough before shipping (Workers' cap is 25 MiB a file)
_DRINK = re.compile(r"\b(beers?|drafts?|draughts?|pints?|wines?|cocktails?|margaritas?|sangria|mimosas?|bellinis?|"
                    r"shots?|wells?|spirits|sake|soju|martinis?|prosecco|champagne|bubbles|whiske?y|bourbon|tequila|"
                    r"mezcal|vodka|rum|gin|spritz(es)?|ipa|lagers?|ciders?|seltzers?|drinks?|bottles?|buckets?|"
                    r"pitchers?|negronis?|mules?|frozen|rosé|rose|boozy|bottomless|happy hour)\b", re.I)
_FOOD = re.compile(r"\b(food|wings?|oysters?|clams?|mussels|tacos?|burgers?|sliders?|pizzas?|slices?|fries|nachos|"
                   r"dumplings?|sushi|rolls?|brunch|lunch|dinner|breakfast|appetizers?|apps|bites|snacks?|plates?|"
                   r"sandwich(es)?|bagels?|chicken|steak|bao|ramen|noodles?|tapas|fish|shrimp|pasta|entr[eé]es?|"
                   r"desserts?|salads?|soups?|kitchen|menu|hot dogs?|pretzels?|quesadillas?|empanadas?|pierogi|"
                   r"meatballs?|half-off food|bar bites|platters?|crudo|ceviche|calamari|flatbreads?|pancakes?)\b",
                   re.I)


def kinds(d: dict) -> list[str]:
    """What the map's type filters match: 'hh' (a happy hour), 'food', 'drink'. Read from the deal's own words; a
    happy hour that names neither is counted as drinks."""
    text = " ".join([d.get("title") or "", d.get("summary") or ""] +
                    [str(i.get("name") or "") for i in d.get("items") or [] if isinstance(i, dict)])
    out = ["hh"] if is_happy_hour(d) else []
    food = bool(_FOOD.search(text))
    drink = bool(_DRINK.search(text.replace("happy hour", ""))) or (is_happy_hour(d) and not food)
    return out + (["food"] if food else []) + (["drink"] if drink else [])


def _min_price(d: dict):
    ps = [float(i["price"]) for i in d.get("items") or [] if isinstance(i, dict)
          and isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    if isinstance(d.get("price"), (int, float)) and d["price"] > 0:
        ps.append(float(d["price"]))
    if not ps and (d.get("deal_type") == "free_item" or d.get("price") == 0):
        return 0
    return round(min(ps), 2) if ps else None


def _days_mask(days) -> int:
    return 127 if days is None else sum(1 << int(x) for x in set(days) if 0 <= int(x) <= 6) or 127


def map_data(m: dict) -> dict:
    """One record per venue, its listed deals inside. Keys are short because the file ships to phones:
    areas  [name, borough index, page slug or ""] per neighbourhood group (every group with a listed deal)
    venues [name, lat, lon, address, area index, deals]; a deal {t title, k kinds, d days bitmask (Mon = 1),
           s start, e end ("HH:MM" or ""), p lowest stated price (null: none stated), pt price text, h days and
           hours text, c conditions, u the venue's own page, ck last checked, vf/vt valid from/to}."""
    groups: dict = {}
    slug_of = {(p["borough"], p["base"]): p["slug"] for p in m["pages"].values()}
    every = [d for p in m["pages"].values() for d in p["deals"]] + [d for ds in m["thin"].values() for d in ds]
    by_v: dict = defaultdict(list)
    for d in every:
        by_v[d["venue_id"]].append(d)
    areas, venues = [], []
    for vid, ds in sorted(by_v.items(), key=lambda kv: (kv[1][0]["venue_name"].lower(), kv[0])):
        v = ds[0]
        g = v["group"]
        if g not in groups:
            groups[g] = len(areas)
            areas.append([display_name(g[1]), BOROUGHS.index(g[0]), slug_of.get(g, "")])
        deals = []
        for d in sorted(ds, key=lambda x: (_start_key(x), x["title"])):
            x = {"t": d["title"], "k": kinds(d), "d": _days_mask(d["days"]), "s": d.get("start_time") or "",
                 "e": d.get("end_time") or "", "p": _min_price(d), "pt": price_text(d),
                 "h": f"{days_text(d['days'])}, {hours_text(d.get('start_time'), d.get('end_time'))}",
                 "u": d["source"], "ck": d["checked"]}
            if d["conditions"]:
                x["c"] = "; ".join(d["conditions"])
            if d.get("valid_from"):
                x["vf"] = d["valid_from"]
            if d.get("valid_to"):
                x["vt"] = d["valid_to"]
            deals.append(x)
        venues.append([v["venue_name"], round(v["lat"], 5), round(v["lon"], 5), v.get("addr") or "", groups[g], deals])
    return {"v": MAP_DATA_VERSION, "as_of": m["now"].isoformat(timespec="minutes"), "tz": "America/New_York",
            "boroughs": list(BOROUGHS), "areas": areas, "venues": venues,
            "counts": {"deals": sum(len(v[5]) for v in venues), "venues": len(venues)},
            "note": "Venue deal facts read from each venue's own website; the venue's page is the final word. "
                    "Drink deals are for people aged 21 or older.",
            "source": D.SITE + "/data"}


def _simplify(pts: list, tol: float) -> list:
    """Douglas-Peucker on [lon, lat] points (degrees; fine at this scale). A closed ring is cut at the point farthest
    from its start, so the two halves have a real chord."""
    if len(pts) < 4:
        return pts
    if pts[0] == pts[-1]:
        far = max(range(len(pts)), key=lambda i: (pts[i][0] - pts[0][0]) ** 2 + (pts[i][1] - pts[0][1]) ** 2)
        if 0 < far < len(pts) - 1:
            return _simplify(pts[:far + 1], tol)[:-1] + _simplify(pts[far:], tol)
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        n = (dx * dx + dy * dy) ** 0.5 or 1e-12
        best, idx = 0.0, -1
        for i in range(a + 1, b):
            x0, y0 = pts[i]
            dist = abs(dy * x0 - dx * y0 + x2 * y1 - y2 * x1) / n
            if dist > best:
                best, idx = dist, i
        if best > tol and idx > 0:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(pts, keep) if k]


def areas_geojson(path: str = SEED, tol: float = 0.0002) -> dict:
    """Neighbourhood outlines for hover and tap (NYC Department of City Planning NTAs, simplified further). One
    feature per NTA; parts of one neighbourhood share the name and group key g."""
    feats = []
    for a in load_areas(path):
        rings = []
        for r in a["rings"]:
            s = _simplify(r, tol)
            if len(s) >= 4:
                rings.append([[round(x, 5), round(y, 5)] for x, y in s])
        if not rings:
            continue
        feats.append({"type": "Feature", "properties": {"n": display_name(a["base"]), "b": a["borough"],
                                                         "g": f"{a['borough']}|{a['base']}"},
                      "geometry": {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}})
    return {"type": "FeatureCollection", "features": feats,
            "attribution": "Neighbourhood boundaries: NYC Department of City Planning, 2020 Neighborhood "
                           "Tabulation Areas (NYC Open Data)"}


def landmarks(path: str = LANDMARKS) -> dict:
    with open(path) as f:
        doc = json.load(f)
    return {"attribution": "Landmark positions: Wikidata (CC0)", "landmarks": doc["landmarks"]}


def map_files(m: dict) -> dict:
    """The data files the map page loads, keyed by their path in the site."""
    def dump(x):
        return json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode()
    data = dump(map_data(m))
    if len(data) > MAP_MAX_BYTES:
        raise RuntimeError(f"nyc/deals.json is {len(data)} bytes (cap {MAP_MAX_BYTES}): split it per borough")
    return {"nyc/deals.json": data, "nyc/areas.json": dump(areas_geojson()), "nyc/landmarks.json": dump(landmarks())}


# ---- rendering ------------------------------------------------------------------------------------------------------

e = D.e


def asof_html(now: datetime, zone: str = "New York") -> str:
    return (f'<time datetime="{now.isoformat(timespec="minutes")}">'
            f'{e(now.strftime("%A, %B %-d, %Y, %-I:%M %p"))} {e(zone)} time</time>')


def path_of(m: dict, slug_: str | None = None, boro: str | None = None) -> str:
    if slug_:
        return f"/nyc/{slug_}"
    if boro:
        return f"/nyc/{slug(boro)}"
    return "/nyc"


def _host(url: str) -> str:
    h = urlsplit(url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def deal_table(ds: list[dict], today: date, venue_col: bool = True) -> str:
    rows = []
    for d in sorted(ds, key=lambda x: (x["venue_name"].lower(), x["venue_id"], _start_key(x), x["title"])):
        cond = "".join(f"<br><small>{e(c)}</small>" for c in d["conditions"])
        today_mark = " <span class=on>on today</span>" if on_day(d, today) else ""
        dates = ""
        if d.get("valid_to"):
            dates = f"<br><small>until {e(d['valid_to'])}</small>"
        venue = (f"<td><strong>{e(d['venue_name'])}</strong>"
                 + (f"<br><small>{e(d['addr'])}</small>" if d.get("addr") else "") + "</td>") if venue_col else ""
        rows.append(f"<tr>{venue}<td data-l=Deal>{e(d['title'])}{cond}</td><td data-l=Price>{e(price_text(d))}</td>"
                    f"<td data-l=Days>{e(days_text(d['days']))}{today_mark}{dates}</td>"
                    f"<td data-l=Hours>{e(hours_text(d['start_time'], d['end_time']))}</td>"
                    f"<td data-l=\"Last checked\">{e(d['checked'])}</td><td data-l=\"Venue's page\"><a "
                    f"href=\"{e(d['source'])}\">{e(_host(d['source']))}</a></td></tr>")
    head = ("<tr>" + ("<th>Venue</th>" if venue_col else "") + "<th>Deal</th><th>Price</th><th>Days</th><th>Hours</th>"
            "<th>Last checked</th><th>Venue's page</th></tr>")
    return f"<table class=stack><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def map_link(q: str, label: str) -> str:
    """The way from a static page into the map, centred on that place (/nyc?n=<slug> or ?b=<borough>)."""
    return f'<p><a class="button hot" href="/nyc?{q}">{e(label)}</a></p>'


def _names(vs: list[str], n: int = 8) -> str:
    vs = sorted(dict.fromkeys(vs), key=str.lower)
    if not vs:
        return ""
    head = ", ".join(vs[:n])
    return head + (f" and {len(vs) - n} more" if len(vs) > n else "")


def faq(name: str, ds: list[dict], now: datetime, zone: str = "New York") -> list[tuple[str, str]]:
    """Questions people ask, answered from the listed rows themselves."""
    today = now.date()
    hh = [d for d in ds if is_happy_hour(d)]
    timed = [d for d in hh if d.get("start_time")]
    out = []
    if timed:
        starts = Counter(_clock(d["start_time"]) for d in timed)
        ends = Counter(_clock(d["end_time"]) for d in timed if d.get("end_time"))
        late = {d["venue_name"] for d in timed if d["start_time"] >= "21:00" or d["start_time"] < "04:00"}
        a = (f"Of the {len(timed)} happy hours listed here with a start time, the most common start is "
             f"{starts.most_common(1)[0][0]} ({starts.most_common(1)[0][1]} of them)")
        if ends:
            a += f" and the most common end is {ends.most_common(1)[0][0]}"
        a += "."
        if late:
            a += f" {len(late)} place{'s' if len(late) != 1 else ''} also list{'s' if len(late) == 1 else ''} a late-night happy hour (from 9 pm on): {_names(list(late), 6)}."
        out.append((f"What time is happy hour in {name}?", a))
    daily = [d["venue_name"] for d in hh if d["days"] is None or len(set(d["days"])) == 7]
    if daily:
        out.append((f"Which places in {name} have a happy hour every day?",
                    f"{len(set(daily))} list one every day: {_names(daily)}. Hours vary; see the table above."))
    wk = [d["venue_name"] for d in hh if d["days"] is None or {5, 6} & set(d["days"])]
    out.append((f"Are there weekend happy hours in {name}?",
                f"Yes: {len(set(wk))} place{'s' if len(set(wk)) != 1 else ''} list a happy hour on Saturday or Sunday, "
                f"including {_names(wk, 6)}." if wk else
                "None of the places listed here gives a Saturday or Sunday happy hour on its own page."))
    on = [d for d in ds if on_day(d, today)]
    out.append((f"What deals are on in {name} today ({DAY_NAMES[today.weekday()]})?",
                f"{len(on)} of the {len(ds)} deals listed here run on {DAY_NAMES[today.weekday()]}s, at "
                f"{len({d['venue_id'] for d in on})} places; they are marked \"on today\" in the tables. "
                f"Each one links to the venue's own page."))
    out.append(("How current is this list?",
                f"It was built {now.strftime('%A, %B %-d, %Y at %-I:%M %p')} {zone} time from deals our crawler "
                f"read on each venue's own website. We re-read venue pages regularly and drop deals that are "
                f"gone; \"last checked\" is the day we last found the deal on that page. Deals change without "
                f"notice, so the venue's page is the final word. The list is not complete: a place missing here "
                f"may still have a deal."))
    out.append(("Do I need to be 21?", "For alcohol, yes. " + AGE_LINE))
    out.append(("How can my AI assistant find happy hours near me right now?",
                f"Connect it to the free Deals API MCP server at {D.MCP_URL} (no key, no account), or have it call "
                f"POST {D.API}/v2/tools/deals_near with where you are. It answers from the same store as this page, "
                f"for the time you ask about. Setup for Claude, ChatGPT, Cursor and VS Code is on {D.SITE}/quickstart."))
    out.append(("I run one of these places. How do I correct or remove a deal?",
                f"Write to {D.SUPPORT} with your website's address, or block our crawler (dealfinder-live) in your "
                f"robots.txt; see {D.SITE}/data#opt-out. Listing is free, no venue pays to be here, and a listing is "
                f"not an endorsement."))
    return out


def faq_html(items: list[tuple[str, str]]) -> str:
    return "<h2 id=faq>Questions</h2>" + "".join(f"<h3>{e(q)}</h3><p>{e(a)}</p>" for q, a in items)


def faq_ld(items: list[tuple[str, str]]) -> dict:
    return {"@context": "https://schema.org", "@type": "FAQPage",
            "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
                           for q, a in items]}


def crumbs(trail: list[tuple[str, str]]) -> tuple[str, dict]:
    vis = " › ".join(f'<a href="{p}">{e(n)}</a>' if i < len(trail) - 1 else e(n)
                         for i, (p, n) in enumerate(trail))
    ld = {"@context": "https://schema.org", "@type": "BreadcrumbList",
          "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": n, "item": D.SITE + p}
                              for i, (p, n) in enumerate(trail)]}
    return f'<p class=crumbs><small>{vis}</small></p>', ld


_SCHEMA_TYPE = {"bar": "BarOrPub", "pub": "BarOrPub", "biergarten": "BarOrPub", "nightclub": "BarOrPub",
                "cafe": "CafeOrCoffeeShop", "fast_food": "FastFoodRestaurant"}


def venues_ld(ds: list[dict], page: str, locality: str = "New York", region: str = "NY") -> list[dict]:
    """One Restaurant / BarOrPub per venue, its listed deals as Offers. Facts only: no rating, no review."""
    by_v: dict = defaultdict(list)
    for d in ds:
        by_v[d["venue_id"]].append(d)
    out = []
    for vid, vd in sorted(by_v.items(), key=lambda kv: kv[1][0]["venue_name"].lower()):
        v = vd[0]
        offers = []
        for d in sorted(vd, key=lambda x: (_start_key(x), x["title"])):
            o = {"@type": "Offer", "name": d["title"],
                 "description": f"{days_text(d['days'])}, {hours_text(d['start_time'], d['end_time'])}"
                                + "".join(f"; {c}" for c in d["conditions"]),
                 "url": d["source"]}
            p = d.get("price")
            if isinstance(p, (int, float)) and p > 0 and price_text(d) == _money(p):
                o.update(price=f"{p:.2f}", priceCurrency="USD")
            if d.get("valid_from"):
                o["validFrom"] = d["valid_from"]
            if d.get("valid_to"):
                o["validThrough"] = d["valid_to"]
            offers.append(o)
        item = {"@type": _SCHEMA_TYPE.get(v.get("amenity") or "", "Restaurant"), "name": v["venue_name"],
                "geo": {"@type": "GeoCoordinates", "latitude": round(v["lat"], 5), "longitude": round(v["lon"], 5)},
                "makesOffer": offers}
        if v.get("addr"):
            item["address"] = {"@type": "PostalAddress", "streetAddress": v["addr"], "addressLocality": locality,
                               "addressRegion": region, "addressCountry": "US"}
        if v.get("website") and str(v["website"]).startswith(("https://", "http://")):
            item["url"] = v["website"]
        out.append(item)
    return [{"@type": "ListItem", "position": i + 1, "item": x} for i, x in enumerate(out)]


def collection_ld(path: str, title: str, desc: str, now: datetime, place: str, items: list) -> dict:
    return {"@context": "https://schema.org", "@type": "CollectionPage", "@id": D.SITE + path, "url": D.SITE + path,
            "name": title, "description": desc, "dateModified": now.isoformat(timespec="minutes"),
            "isPartOf": {"@id": D.SITE + "/#site"}, "publisher": {"@id": D.SITE + "/#org"},
            "about": {"@type": "Place", "name": place},
            "mainEntity": {"@type": "ItemList", "numberOfItems": len(items), "itemListElement": items}}


FOOT = (f"<p><small>Deals are facts read from each venue's own public website by our crawler and linked to that page. "
        f"Listing is free and automatic: no venue pays to be here, nothing is ranked, and a listing is not an "
        f"endorsement by us or by the venue. Venue names belong to their owners. Corrections and opt-out: "
        f"<a href=\"/data#opt-out\">Data &amp; sources</a>. {AGE_LINE}</small></p>")


def page_area(m: dict, p: dict) -> tuple:
    now, today = m["now"], m["today"]
    ds = p["deals"]
    hh = [d for d in ds if is_happy_hour(d)]
    other = [d for d in ds if not is_happy_hour(d)]
    on = [d for d in ds if on_day(d, today)]
    path = path_of(m, p["slug"])
    full = f"{p['name']}, {p['borough']}"
    trail = [("/", "Home"), ("/nyc", "NYC happy hours"), (path_of(m, boro=p["borough"]), p["borough"]), (path, p["name"])]
    cr, cr_ld = crumbs(trail)
    near = sorted((q for s, q in m["pages"].items() if s != p["slug"]),
                  key=lambda q: (q["lat"] - p["lat"]) ** 2 + ((q["lon"] - p["lon"]) * 0.76) ** 2)[:8]
    items = faq(p["name"], ds, now)
    also = "" if len(p["ntas"]) < 2 and p["ntas"][0] == p["base"] else \
        f" The page covers the city's neighbourhood areas {_names(p['ntas'], 6)}."
    body = f"""{cr}
<h1>Happy hours and specials in {e(full)}</h1>
<p class=lead>{len(hh)} happy hours and {len(other)} other food and drink specials at {p['venues']} bars and restaurants
in {e(full)}, each read from the venue's own website. {len(on)} run today, {DAY_NAMES[today.weekday()]}.</p>
<p>As of {asof_html(now)}. Rebuilt every morning; each row says when we last found it on the venue's page.{e(also)}</p>
{map_link("n=" + p["slug"], f"See {p['name']} on the map")}
{D.agent_line("site-neighbourhood")}
<h2 id=happy-hours>Happy hours in {e(p['name'])}</h2>
{deal_table(hh, today) if hh else "<p>No happy hour is listed here today; see the specials below.</p>"}
{D.agent_block("site-neighbourhood", p["lat"], p["lon"])}
<h2 id=specials>Other specials in {e(p['name'])}</h2>
{deal_table(other, today) if other else "<p>None listed.</p>"}
{faq_html(items)}
<h2>Nearby</h2>
<p>{" · ".join(f'<a href="{path_of(m, q["slug"])}">{e(q["name"])}</a>' for q in near)} ·
<a href="{path_of(m, boro=p['borough'])}">All of {e(p['borough'])}</a> · <a href="/nyc">NYC happy hours today</a></p>
{D.recall_note()}
{FOOT}"""
    title = f"Happy hours in {p['name']}, {p['borough']} (NYC): {len(hh)} listed, updated daily — Deals API"
    desc = (f"{len(hh)} happy hours and {len(other)} specials at {p['venues']} bars and restaurants in {full}, with "
            f"prices, days and hours, each linked to the venue's own page. Updated {now.strftime('%b %-d, %Y')}.")
    ld = [collection_ld(path, title, desc, now, f"{full}, New York, NY", venues_ld(ds, path)), cr_ld, faq_ld(items)]
    return path, path.lstrip("/") + ".html", title, desc, body, ld


def page_borough(m: dict, boro: str) -> tuple:
    now, today = m["now"], m["today"]
    path = path_of(m, boro=boro)
    mine = sorted((p for p in m["pages"].values() if p["borough"] == boro), key=lambda p: p["name"].lower())
    thin = m["thin"].get(boro, [])
    cr, cr_ld = crumbs([("/", "Home"), ("/nyc", "NYC happy hours"), (path, boro)])
    rows = "".join(
        f"<tr><td><a href=\"{path_of(m, p['slug'])}\">{e(p['name'])}</a></td><td>{p['venues']}</td>"
        f"<td>{sum(is_happy_hour(d) for d in p['deals'])}</td><td>{len(p['deals'])}</td>"
        f"<td>{sum(on_day(d, today) for d in p['deals'])}</td></tr>" for p in mine)
    all_ds = [d for p in mine for d in p["deals"]] + thin
    n_hh = sum(is_happy_hour(d) for d in all_ds)
    by_area: dict = defaultdict(list)
    for d in thin:
        by_area[d["group"][1]].append(d)
    shown, parts = 0, []
    for base, ds in sorted(by_area.items(), key=lambda kv: (-len({d['venue_id'] for d in kv[1]}), kv[0])):
        if shown >= ELSEWHERE_CAP:
            break
        ds = sorted(ds, key=lambda x: (x["venue_name"].lower(), _start_key(x)))[:ELSEWHERE_CAP - shown]
        shown += len(ds)
        parts.append(f"<h3>{e(display_name(base))}</h3>{deal_table(ds, today)}")
    rest = len(thin) - shown
    items = faq(boro, all_ds, now) if all_ds else []
    body = f"""{cr}
<h1>Happy hours and specials in {e(boro)}, New York City</h1>
<p class=lead>{n_hh} happy hours and {len(all_ds) - n_hh} other specials at
{len({d['venue_id'] for d in all_ds})} bars and restaurants in {e(boro)}, each read from the venue's own website.</p>
<p>As of {asof_html(now)}.</p>
{map_link("b=" + slug(boro), f"See {boro} on the map")}
{D.agent_line("site-borough") if all_ds else ""}
{"<h2>Neighbourhoods</h2><table><thead><tr><th>Neighbourhood</th><th>Places</th><th>Happy hours</th><th>All deals</th><th>On today</th></tr></thead><tbody>" + rows + "</tbody></table>" if mine else ""}
{"<h2 id=elsewhere>Elsewhere in " + e(boro) + "</h2><p>Areas with fewer than " + str(MIN_VENUES) + " places listed have no page of their own; their deals are here." + (f" {rest} more rows are not shown; ask the API for them." if rest > 0 else "") + "</p>" + "".join(parts) if parts else ""}
{D.agent_block("site-borough", sum(d["lat"] for d in all_ds) / len(all_ds), sum(d["lon"] for d in all_ds) / len(all_ds)) if all_ds else ""}
{faq_html(items) if items else ""}
<p><a href="/nyc">NYC happy hours today</a> · {" · ".join(f'<a href="{path_of(m, boro=b)}">{e(b)}</a>' for b in BOROUGHS if b != boro)}</p>
{D.recall_note()}
{FOOT}"""
    title = f"Happy hours in {boro}, NYC: {n_hh} listed by neighbourhood, updated daily — Deals API"
    desc = (f"{n_hh} happy hours and specials in {boro} by neighbourhood, with prices, days and hours, each linked to "
            f"the venue's own page. Updated {now.strftime('%b %-d, %Y')}.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + path_of(m, p["slug"]), "name": p["name"]}
           for i, p in enumerate(mine)]
    ld = [collection_ld(path, title, desc, now, f"{boro}, New York, NY", lst), cr_ld] + ([faq_ld(items)] if items else [])
    return path, path.lstrip("/") + ".html", title, desc, body, ld


MAP_HEAD = ('\n<meta name="theme-color" content="#2a0e17">'
            '\n<link rel="stylesheet" href="/assets/maplibre-gl-6.20.0.css">'
            '\n<link rel="stylesheet" href="/assets/map.css">'
            '\n<link rel="modulepreload" href="/assets/maplibre-gl-6.20.0.mjs">'
            '\n<link rel="preload" href="/nyc/deals.json" as="fetch" crossorigin>'
            '\n<script type="module" src="/assets/map.js"></script>')


def map_shell(m: dict) -> str:
    """The map app's markup. Its controls carry `hidden` until /assets/map.js runs, so a reader without script (or a
    crawler) gets the heading, the as-of time and the static lists under it; with script those lists are hidden and
    the map and its filters show."""
    today = m["today"]
    days = "".join(f'<option value="{i}">{DAY_NAMES[i]}</option>' for i in range(7))
    return f"""<div class=app id=app>
<div id=map class=map role=region aria-label="Map of happy hours and deals in New York City" hidden></div>
<div id=hint class=hint role=status hidden></div>
<aside class=panel id=panel aria-labelledby=ptitle>
<button type=button class=grab id=grab aria-expanded=false aria-controls=results hidden><span class=bar aria-hidden=true></span><span id=grabtext>Show list</span></button>
<div class=phead>
<h1 id=ptitle>NYC happy hours <span class=sub>{e(DAY_NAMES[today.weekday()])}, {e(today.strftime('%B %-d, %Y'))}</span></h1>
<p class=asof>As of {asof_html(m["now"])}. {m['deals']:,} deals at {m['venues']:,} bars and restaurants, each read on the venue's own website.</p>
{D.agent_line("site-hub")}
</div>
<form id=filters class=filters role=search aria-label="Filter deals" hidden>
<div class=searchrow><label for=q class=vh>Search by venue name</label><input id=q type=search placeholder="Search a venue" autocomplete=off enterkeyhint=search>
<button type=button id=locate class=pill aria-describedby=lochelp>Use my location</button></div>
<fieldset class=seg><legend class=vh>When</legend>
<input type=radio name=when id=w-now value=now checked><label for=w-now>On now</label>
<input type=radio name=when id=w-later value=later><label for=w-later>Later today</label>
<input type=radio name=when id=w-any value=any><label for=w-any>Any time</label></fieldset>
<fieldset class=chips><legend class=vh>Kind of deal</legend>
<input type=checkbox id=k-hh value=hh checked><label for=k-hh>Happy hour</label>
<input type=checkbox id=k-food value=food><label for=k-food>Food</label>
<input type=checkbox id=k-drink value=drink><label for=k-drink>Drinks</label></fieldset>
<div class=selects>
<label>Day <select id=day disabled><option value="" selected>Any day</option>{days}</select></label>
<label>Price <select id=price><option value="">Any price</option><option value=5>$5 or less</option><option value=8>$8 or less</option><option value=12>$12 or less</option></select></label>
<label>Go to <select id=area><option value="">All of NYC</option></select></label>
</div>
<p id=lochelp class=small>Your location stays in this browser: it is not sent to us or stored. You can also <button type=button id=pick class=linkish aria-pressed=false>tap the map to set your spot</button>.</p>
</form>
<div id=results class=results>
<p id=count class=count aria-live=polite hidden></p>
<ol id=list class=list aria-label="Deals in the map view" hidden></ol>
</div>
<div class=pfoot>
<p><small>{AGE_LINE}</small></p>
{D.agent_block("site-hub", 40.7306, -73.9866)}
<p><small>Venues: <a href="/data#opt-out">corrections and opt-out</a>.
Listing is free: nothing is ranked or paid for. <a href="/privacy#map">Privacy</a>: your location stays in your
browser.</small></p>
<p><small>Venue data © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a> (ODbL), Overture
Maps Foundation and Foursquare OS Places (<a href="/data#notices">notices</a>). Map © <a
href="https://openfreemap.org">OpenFreeMap</a>, <a href="https://www.openmaptiles.org/">OpenMapTiles</a>, data from <a
href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>. Neighbourhoods: NYC Department of City Planning.
Landmark positions: <a href="https://www.wikidata.org/">Wikidata</a> (CC0); their shapes are sketches.</small></p>
</div>
</aside>
</div>"""


def page_hub(m: dict) -> tuple:
    """/nyc: the map (map_shell, /assets/map.js and /nyc/deals.json), and under it, for readers without script and
    for crawlers, the happy hours on today per neighbourhood, borough links, the FAQ and structured data."""
    now, today = m["now"], m["today"]
    dayname = DAY_NAMES[today.weekday()]
    cr, cr_ld = crumbs([("/", "Home"), ("/nyc", "NYC happy hours")])
    secs, all_on = [], 0
    every = [d for p in m["pages"].values() for d in p["deals"]] + [d for ds in m["thin"].values() for d in ds]
    for boro in BOROUGHS:
        mine = sorted((p for p in m["pages"].values() if p["borough"] == boro), key=lambda p: p["name"].lower())
        if not mine and not m["thin"].get(boro):
            continue
        sub = []
        for p in mine:
            on = sorted((d for d in p["deals"] if is_happy_hour(d) and on_day(d, today)),
                        key=lambda d: (_start_key(d), d["venue_name"].lower()))
            all_on += len(on)
            rows = "".join(f"<tr><td>{e(d['venue_name'])}</td><td data-l=\"Happy hour\">{e(d['title'])}</td>"
                           f"<td data-l=Hours>{e(hours_text(d['start_time'], d['end_time']))}</td>"
                           f"<td data-l=\"Venue's page\"><a href=\"{e(d['source'])}\">{e(_host(d['source']))}</a></td></tr>"
                           for d in on[:BORO_EXAMPLE])
            more = f' <a href="{path_of(m, p["slug"])}">All {len(p["deals"])} deals in {e(p["name"])}</a>'
            sub.append(f"<h4><a href=\"{path_of(m, p['slug'])}\">{e(p['name'])}</a></h4>"
                       f"<p>{len(on)} happy hour{'s' if len(on) != 1 else ''} on today.{more}</p>"
                       + (f"<table class=stack><thead><tr><th>Venue</th><th>Happy hour</th><th>Hours</th><th>Venue's page</th>"
                          f"</tr></thead><tbody>{rows}</tbody></table>" if rows else ""))
        secs.append(f"<h3 id={slug(boro)}><a href=\"{path_of(m, boro=boro)}\">{e(boro)}</a></h3>" + "".join(sub)
                    + (f"<p>Other {e(boro)} neighbourhoods: <a href=\"{path_of(m, boro=boro)}#elsewhere\">on the "
                       f"{e(boro)} page</a>.</p>" if m["thin"].get(boro) else ""))
    items = faq("New York City", every, now)
    boros = " · ".join(f'<a href="{path_of(m, boro=b)}">{e(b)}</a>' for b in BOROUGHS
                       if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b))
    body = f"""{map_shell(m)}
<section class=fallback id=lists aria-labelledby=bytoday>
{cr}
<h2 id=bytoday>Happy hours on today, {e(dayname)}, by neighbourhood</h2>
<p class=lead>{all_on} happy hours on today across {len(m['pages'])} New York City neighbourhoods, from
{m['deals']} current deals at {m['venues']} bars and restaurants that we read on the venues' own websites. A few per
neighbourhood are shown here, earliest first; each neighbourhood page lists them all, with prices, days and hours.</p>
<p>If the time above is not today, this page has not been rebuilt since; ask the API instead.</p>
<p><strong>By borough:</strong> {boros}</p>
{"".join(secs)}
{faq_html(items)}
{D.recall_note()}
{FOOT}
</section>"""
    title = f"NYC happy hours today ({dayname}): {all_on} on, on a map — Deals API"
    desc = (f"Happy hours on today in New York City on a map, filtered by time, price and neighbourhood: {m['deals']} "
            f"current deals at {m['venues']} bars and restaurants, each linked to the venue's own page. Updated daily.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + path_of(m, p["slug"]),
            "name": f"{p['name']}, {p['borough']}"}
           for i, p in enumerate(sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"])))]
    ld = [collection_ld("/nyc", title, desc, now, "New York, NY", lst), cr_ld, faq_ld(items)]
    return "/nyc", "nyc.html", title, desc, body, ld, {"head": MAP_HEAD, "body_class": "mapped"}


def pages(m: dict) -> list[tuple]:
    out = [page_hub(m)]
    out += [page_borough(m, b) for b in BOROUGHS if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b)]
    out += [page_area(m, p) for p in sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"]))]
    return out


def links_html(m: dict) -> str:
    """The block the home and coverage pages carry (devsite: inp["geo_links"])."""
    by = defaultdict(list)
    for p in sorted(m["pages"].values(), key=lambda p: p["name"].lower()):
        by[p["borough"]].append(f'<a href="{path_of(m, p["slug"])}">{e(p["name"])}</a>')
    lines = "".join(f"<li><a href=\"{path_of(m, boro=b)}\"><strong>{e(b)}</strong></a>: {', '.join(by[b])}</li>"
                    for b in BOROUGHS if by.get(b) or m["thin"].get(b))
    return (f"<h2 id=nyc>NYC happy hours by neighbourhood</h2><p><a href=\"/nyc\">NYC happy hours today</a>: "
            f"{m['deals']} current deals at {m['venues']} bars and restaurants, read on the venues' own websites and "
            f"rebuilt every morning.</p><ul>{lines}</ul>")


def llms_section(m: dict) -> str:
    rows = [f"- [NYC happy hours today]({D.SITE}/nyc): happy hours on today, by neighbourhood"]
    rows += [f"- [{b}]({D.SITE}{path_of(m, boro=b)}): neighbourhoods and all listed deals" for b in BOROUGHS
             if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b)]
    rows += [f"- [Happy hours in {p['name']}, {p['borough']}]({D.SITE}{path_of(m, p['slug'])}): {len(p['deals'])} deals "
             f"at {p['venues']} places" for p in sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"]))]
    return ("## NYC happy hours (daily pages)\n\nStatic pages rebuilt every morning from the same store as the API: each "
            "deal with venue, price, days, hours, last-checked date and the venue's own page. For live answers use the "
            "API or MCP above.\n\n" + "\n".join(rows) + "\n")


def geo_inputs(m: dict, cities: dict | None = None) -> dict:
    """What devsite.write_pages takes: the pages, the home/coverage block, the llms.txt section and which pages'
    text goes into llms-full.txt (the hub, boroughs and /cities; neighbourhood and city pages are listed in
    llms.txt). cities: a citypages.collect model, whose pages (dealfinder/citypages.py) are added."""
    ps = pages(m)
    out = {"extra_pages": ps, "geo_links": links_html(m), "llms_extra": llms_section(m), "extra_files": map_files(m),
           "extra_full": [p[0] for p in ps if p[0].count("/") == 1 or p[0][5:] in {slug(b) for b in BOROUGHS}]}
    if cities is not None:
        from . import citypages as C
        c = C.inputs(cities)
        out["extra_pages"] = ps + c["extra_pages"]
        out["geo_links"] += c["geo_links"]
        out["llms_extra"] += "\n" + c["llms_extra"]
        out["extra_full"].append("/cities")
    return out


# ---- build ----------------------------------------------------------------------------------------------------------

def stats(m: dict) -> dict:
    ps = pages(m)
    return {"pages": len(ps), "neighbourhoods": len(m["pages"]),
            "boroughs": sum(1 for p in ps if p[0][5:] in {slug(b) for b in BOROUGHS}),
            "deals": m["deals"], "venues": m["venues"], "as_of": m["now"].isoformat(timespec="minutes"),
            "thin_rows": sum(len(v) for v in m["thin"].values()),
            "largest": sorted(((p["slug"], len(p["deals"])) for p in m["pages"].values()), key=lambda x: -x[1])[:5]}


def clear(out_dir: str) -> None:
    """Drop the previous build's NYC pages, so a neighbourhood that fell below MIN_VENUES (or a renamed slug) is not
    left online with yesterday's rows."""
    import shutil
    shutil.rmtree(os.path.join(out_dir, "nyc"), ignore_errors=True)
    try:
        os.remove(os.path.join(out_dir, "nyc.html"))
    except FileNotFoundError:
        pass


def _connect_ro() -> sqlite3.Connection:
    from .atlas import store
    return store.connect()


def build(out_dir: str | None = None, created: int | None = None, api: str = D.API, reports: str = D.REPORTS,
          now: datetime | None = None) -> dict:
    """devsite's build with the NYC pages in it: the store is read first (so a bad store stops the build before
    anything is written), then the live API documents, then every page is written into out_dir."""
    from . import citypages as C
    from .atlas import objects
    m = collect(_connect_ro(), now)
    con = objects.connect_ro()
    try:
        cm = C.collect(con, now)
    finally:
        con.close()
    inp = D.fetch_inputs(api)
    D.REST_TAKES_REF = D.rest_takes_ref(api)
    inp.update(geo_inputs(m, cm))
    clear(out_dir or D.webbotauth.SITE_DIR)
    C.clear(out_dir or D.webbotauth.SITE_DIR)
    r = D.build(out_dir, created, api, inputs=inp, reports=reports)
    r["geo"] = stats(m)
    r["cities"] = C.stats(cm)
    return r


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m dealfinder.geopages", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="devsite build plus the NYC pages, into data/bot-site")
    b.add_argument("--out", default=None)
    b.add_argument("--created", type=int, default=None)
    b.add_argument("--api", default=D.API)
    b.add_argument("--reports", default=D.REPORTS)
    sub.add_parser("stats", help="what a build would write (store only, no network, writes nothing)")
    a = ap.parse_args(argv)
    if a.cmd == "stats":
        print(json.dumps(stats(collect(_connect_ro())), indent=1))
        return 0
    r = build(a.out, a.created, a.api, a.reports)
    print(f"wrote {r['dir']}: {len(r['files'])} files; NYC pages {r['geo']['pages']} "
          f"({r['geo']['neighbourhoods']} neighbourhoods), {r['geo']['deals']} deals at {r['geo']['venues']} venues; "
          f"city pages {r['cities']['pages']} of {r['cities']['areas']} onboarded cities")
    return 0


if __name__ == "__main__":
    sys.exit(main())
