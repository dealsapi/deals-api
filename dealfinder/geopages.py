"""NYC neighborhood pages on dealsapi.dev: static, crawlable lists of current food deals (lunch specials, food specials,
then happy hours and drinks: SECTIONS) that people, search engines and AI search can use.

  .venv/bin/python -m dealfinder.geopages build      # devsite build + /nyc pages into data/bot-site/ (needs network)
  .venv/bin/python -m dealfinder.geopages stats      # what a build would write, from the store alone (no network)
  zsh ops/site-deploy.sh                             # build, check, then `wrangler deploy` (after the morning job)

Where the rows come from: the store (data/atlas.db, or DEALFINDER_ATLAS_DB), read only. A deal is listed when the ask
path serves it (`objects.serving`: status, serving tier, holds, owner decisions, closed and out-of-scope venues, chain
copies), it is a deal and not a plain menu price (`menu_prices.kind_of`), it is a venue's own deal (not a chain-wide offer), it is redeemed at the venue (not online, delivery, pickup or
app-only), and one of its sources is the venue's own website (that link is shown). Venues are placed in New York
City's 2020 Neighborhood Tabulation Areas (data/seed/nyc_nta.json, ops/seeds/build_nyc_nta.py); parts of one area
("Harlem (North)", "Harlem (South)") share a page.

Pages (paths without .html; the Worker's auto-trailing-slash serves the .html files):
  /nyc                    the map (site/assets/map.js, self-hosted MapLibre GL JS, OpenFreeMap tiles) over
                          /nyc/deals.json, /nyc/areas.json and /nyc/landmarks.json; under it, for readers without
                          script and for crawlers, deals on today per neighborhood, linking to the pages
  /nyc/<borough>          the borough's neighbourhood pages, and every listed deal in its thinner areas
  /nyc/<neighbourhood>    every listed deal in a neighbourhood with at least MIN_VENUES venues that have one
  /nyc/<topic>            lunch specials, Taco Tuesday, ... (dealfinder/topicpages.py)
  /<state>/<city>, /cities  other US cities that clear the bar of dealfinder/citypages.py (built here too)

No doorway pages: a neighbourhood below MIN_VENUES gets no page of its own (its deals are on the borough page). No
request, demand or usage data is read or shown: only venue deal facts. No ratings, no ranking, no endorsement.
The map filters, sorts and measures distance in the visitor's browser; their position is never sent to us.
docs/DECISIONS.md "NYC neighbourhood pages on dealsapi.dev" and "The /nyc map".
"""
from __future__ import annotations

import json
import math
import multiprocessing
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from . import devsite as D
from . import receipt as R
from . import todayten as TT
from .atlas import conditions as _conditions
from .geo import haversine_m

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
BORO_TEN = 3             # of each borough's ten, shown on /nyc
HUB_ROWS = {"lunch": 2, "food": 2, "happy-hours": 2, "drinks": 1}           # deals on today shown per neighborhood on /nyc
BORO_ROWS = {"lunch": 10, "food": 10, "happy-hours": 10, "drinks": 10}      # and per borough on its page; all are counted
TITLE_MIN = 3            # a page's title names a kind of deal only with this many of them on the page
NO_PRICE = "See deal"    # what a row shows when its page states no price or discount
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
        out.append({**a, "base": base, "boxes": boxes(a["rings"])})
    return out


def boxes(rings: list) -> list[tuple]:
    return [(min(p[1] for p in r), max(p[1] for p in r), min(p[0] for p in r), max(p[0] for p in r)) for r in rings]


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
    return NO_PRICE


def is_happy_hour(row: dict) -> bool:
    return row.get("deal_type") == "happy_hour" or "happy hour" in (
        f"{row.get('title') or ''} {row.get('summary') or ''}").lower()


_LUNCH = re.compile(r"\blunch(es)?\b(?! bags?\b)", re.I)
_DRINKS = r"(?:drinks?|wines?|beers?|cocktails?)"
_LUNCH_DRINKS = re.compile(rf"\blunch(?: hour| specials?)? {_DRINKS}\b|\b{_DRINKS}\b.{{0,20}}\bwith lunch\b", re.I)
KIDS_FREE = re.compile(r"\b(?:kids?|child(?:ren)?)\b[^.;:]{0,25}\b(?:eat )?free\b|"
                   r"\bfree (?:kid'?s?'?|child(?:ren)?'?s?) (?:meals?|entr[eé]es?|box)\b", re.I)
_ADD_ON = re.compile(r"^add\b|^with any\b|\badd[- ]?ons?\b|^[^$]*\badded (?:for|to)\b", re.I)
_BRUNCH = re.compile(r"\b(brunch|breakfast)\b", re.I)
SECTIONS = (("lunch", "Lunch specials"), ("food", "Food specials"), ("happy-hours", "Happy hours"),
            ("drinks", "Drink specials and other offers"))      # every page's order: food first, drinks after


_EXCLUDED = re.compile(r"\b(?:exclud(?:es?|ing)|except(?:ing)?|not including|not valid)\b[^,;.)|]*|"
                       r"[^,;.()|]*\b(?:not included|excluded)\b", re.I)
_CLAUSE = re.compile(r"([^,;:|]*?(?:, ?)?)\b(?:with|when|if you|added to)\b([^,;:.|]*)", re.I)


def offered(title: str) -> str:
    """The title without what is not on offer: items named as excluded, and what a drink has to be bought with
    ("half-off wine with dinner" is a drink offer)."""
    return _CLAUSE.sub(lambda m: m[1] if _DRINK.search(m[1]) and not names_food(m[1]) and "$" not in m[2] else m[0],
                       _EXCLUDED.sub(" ", title))


def names_drink(text: str) -> bool:
    return bool(_DRINK.search(text))


def names_food(text: str) -> bool:
    """A dish, or a meal ("brunch", "combo") that is not one of drinks: "$8 shot combos" is, "dinner with a drink" is not."""
    meal = text.split(" with ")[0]
    return bool(_FOOD.search(text) or (_MEAL.search(meal) and not _DRINK.search(meal)))


def section_of(d: dict) -> str:
    """Which of SECTIONS a deal goes in, from its own title and hours. A deal that names no food is never called food."""
    if is_happy_hour(d):
        return "happy-hours"
    s, t = d.get("start_time") or "", d.get("end_time") or ""
    if _ADD_ON.search(d["title"]):
        return "drinks"
    title = offered(d["title"])
    drink = _DRINK.search(title)
    lunch = _LUNCH.search(title)
    if lunch and not _LUNCH_DRINKS.search(title) and (_FOOD.search(title) or not names_drink(title[:lunch.start()])):
        return "lunch"
    food = names_food(_LUNCH.sub(" ", title)) or ("food" in kinds(d) and not drink)      # a drink in the title leads
    if (food and not drink and not KIDS_FREE.search(title.replace("’", "'")) and not _BRUNCH.search(title)
            and "10:00" <= s < "15:00" and s < t <= "16:30"):          # s < t: "noon-2am" is not lunch
        return "lunch"
    return "food" if food else "drinks"


def by_section(ds: list[dict]) -> dict:
    out: dict = {k: [] for k, _ in SECTIONS}
    for d in ds:
        out[section_of(d)].append(d)
    return out


def kinds_text(ds: list[dict]) -> str:
    """What a title may promise: "lunch specials, food specials and happy hours", each only with TITLE_MIN on the page."""
    by = by_section(ds)
    ks = [label.lower() for k, label in SECTIONS[:3] if len(by[k]) >= TITLE_MIN]
    return _and(ks) or "food and drink deals"


DESC_MAX = 155           # characters of a page's description a results page shows before it cuts


def meta_desc(*sentences: str) -> str:
    """A page's description: the first sentence, then each next one while the whole stays within DESC_MAX."""
    out = sentences[0]
    for s in sentences[1:]:
        if len(out) + 1 + len(s) > DESC_MAX:
            break
        out += " " + s
    return out


def _and(xs: list[str]) -> str:
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1] if xs else ""


def count_text(ds: list[dict]) -> str:
    """"12 lunch specials, 40 food specials, 30 happy hours and 9 drink specials and other offers"."""
    by = by_section(ds)
    return _and([f"{len(by[k]):,} {label.lower() if len(by[k]) != 1 else label.lower().replace('specials', 'special').replace('hours', 'hour').replace('offers', 'offer')}"
                 for k, label in SECTIONS if by[k]])


def on_day(row: dict, day: date) -> bool:
    days = row.get("days")
    if days is not None and day.weekday() not in days:
        return False
    iso = day.isoformat()
    return not ((row.get("valid_from") and row["valid_from"] > iso) or (row.get("valid_to") and row["valid_to"] < iso))


def todays(ds: list[dict], day: date) -> list[dict]:
    """The deals on that day. THE count of a place: its page's headline (today_text) and its number on the home page's map
    (near.us_doc) are both the length of this list."""
    return [d for d in ds if on_day(d, day)]


def today_text(on: list[dict], day: date, name: str) -> str:
    """"189 deals on today, Tuesday, in San Francisco: 16 lunch specials, ...": the total, then each group's count."""
    return (f"{len(on):,} deal{'s' if len(on) != 1 else ''} on today, {DAY_NAMES[day.weekday()]}, in {name}"
            + (f": {count_text(on)}." if on else "."))


def _start_key(row: dict) -> str:
    return row.get("start_time") or "99:99"


# ---- collect from the store -----------------------------------------------------------------------------------------

def _json(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None


def one_place(con, rows: list[dict]) -> list[dict]:
    """Rows of a place the map holds twice go under one record of it (venues.one_place): one pin, one block of deals.
    Changes the rows given, never the store."""
    from .atlas import venues as V
    recs = {r["venue_id"]: {**r, "name": r["venue_name"]} for r in rows}
    same = V.one_place(con, list(recs.values()))
    for vid, v in same.items():
        v["addr"] = v["addr"] or recs[vid]["addr"]
    keep = {v["venue_id"]: v for v in same.values()}
    for r in rows:
        v = same.get(r["venue_id"]) or keep.get(r["venue_id"])
        if v:
            r.update({k: v[k] for k in ("venue_id", "venue_name", "addr", "lat", "lon", "amenity", "website")})
    return rows


WORKERS = 4              # processes that decide the rows
CHUNK = 400


def _worker(db: str) -> None:
    """A worker reads the store through a read-only connection, also where the ask path opens its own. Without the graph
    build: a circle of one venue is read five times faster straight from the store."""
    from .atlas import store
    os.environ["ATLAS_GRAPH_READ"] = "0"
    store.DB = Path(db)
    store._local.con, store._local.path = sqlite3.connect(f"file:{quote(db)}?mode=ro", uri=True, timeout=60), db
    store._local.con.row_factory = sqlite3.Row


def _decide(ids: list[str]) -> set[str]:
    from .atlas import menu_prices, objects, store
    con = store.connect()
    served = objects.serving(con, ids)
    return {d for d in ids if served[d]["served"] and not menu_prices.kind_of(con, d)}


def listed(rows: list[dict]) -> set[str]:
    """The deal ids of `rows` that the ask path serves as deals (objects.serving, menu_prices.kind_of), venue by venue. A row's
    answer comes from its own venue's circle alone, so the split changes nothing. A worker that fails fails the build."""
    from .atlas import store
    ids = [r["deal_id"] for r in sorted(rows, key=lambda r: (r["venue_id"], r["deal_id"]))]
    parts = [ids[i:i + CHUNK] for i in range(0, len(ids), CHUNK)]
    with ProcessPoolExecutor(WORKERS, multiprocessing.get_context("spawn"), _worker, (str(store.DB),)) as ex:
        return set().union(*ex.map(_decide, parts))


def _served(rows: list[dict], serving, menu_kind) -> list[dict]:
    """The rows to list: never one with nothing to eat or drink (search's own rule: free pool, a massage). serving,
    menu_kind: a test's own rules, both or neither."""
    from .atlas import answer_fit
    rows = [r for r in rows if not (answer_fit.event_rule_on() and answer_fit.not_food(r))]
    if serving is None and menu_kind is None:
        ok = listed(rows)
        return [r for r in rows if r["deal_id"] in ok]
    return [r for r in rows if (serving.get(r["deal_id"]) or {}).get("served") and not menu_kind(r["deal_id"])]


def collect(con: sqlite3.Connection, now: datetime | None = None, areas: list[dict] | None = None,
            serving=None, menu_kind=None) -> dict:
    """Every listed NYC deal, placed in its neighbourhood. serving: {deal_id: {"served": bool}} and menu_kind: deal_id ->
    kind or None, for tests; default objects.serving and menu_prices.kind_of (the ask path's own rules). Reads only."""
    now = (now or datetime.now(timezone.utc)).astimezone(TZ)
    areas = areas if areas is not None else load_areas()
    con.row_factory = sqlite3.Row
    lo, hi, wlo, whi = NYC_BBOX
    rows = [dict(r) for r in con.execute(
        "SELECT d.deal_id, d.venue_id, d.title, d.summary, d.items, d.deal_type, d.days, d.start_time, d.end_time, "
        "d.valid_from, d.valid_to, d.channel, d.price, d.savings_abs, d.savings_pct, d.last_checked, "
        "v.name AS venue_name, v.addr, v.lat, v.lon, v.amenity, v.website, v.brand_key "
        "FROM deals d JOIN venues v ON v.venue_id = d.venue_id "
        "WHERE d.status = 'active' AND d.scope = 'venue' AND v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ?",
        (lo, hi, wlo, whi))]
    rows = one_place(con, [r for r in rows if (r.get("channel") or "any") not in OFF_PREMISES])
    placed = []
    cache: dict = {}
    for r in rows:
        key = (r["lat"], r["lon"])
        if key not in cache:
            cache[key] = area_of(r["lat"], r["lon"], areas)
        if cache[key] is not None:
            r["area"] = cache[key]
            placed.append(r)
    placed = _served(placed, serving, menu_kind)
    ev: dict = defaultdict(list)
    cond: dict = defaultdict(list)
    keep = [r["deal_id"] for r in placed]
    who = _conditions.groups_only(con, keep)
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
                 conditions=list(dict.fromkeys([*who.get(r["deal_id"], []), *(cond.get(r["deal_id"]) or [])]))[:2],
                 group=(a["borough"], a["base"]), nta=a["name"])
        deals.append(r)
    if len(deals) < FLOOR:
        raise D.ThinStore(f"only {len(deals)} listed NYC deals (floor {FLOOR}): the store looks wrong; not building")
    return model(deals, now)


_NOT_OFFER = re.compile(r"\bfree (?:[\w'-]+ ){0,2}program(?:me)?s?\b|"            # a public or loyalty programme
                        r"\boff (?:your |the |hotel |any )*(?:stays?|rooms?)\b|\broom (?:rates?|accommodations?)\b|\bbunk rooms?\b|"
                        r"\bbook direct\b|\b\d+ nights\b|\b20\d\d review\b", re.I)            # a hotel stay; an old review's word
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DATED = re.compile(rf"\b({'|'.join(_MONTHS)})[a-z]*\.? (?:(\d{{1,2}})(?:st|nd|rd|th)?,? )?(20\d\d)\b", re.I)
_SUPER_BOWL = re.compile(r"\bsuper bowl ([LXVI]+)\b", re.I)


def _past(title: str, today: date) -> bool:
    """The title names a date with its year, or a numbered Super Bowl (LV: February 2021), that is over."""
    for mon, day, year in _DATED.findall(title):
        if (int(year), _MONTHS.index(mon.lower()) + 1, int(day or 31)) < (today.year, today.month, today.day):
            return True
    for n in _SUPER_BOWL.findall(title):
        v = [{"I": 1, "V": 5, "X": 10, "L": 50}[c] for c in n.upper()]
        if today > date(1966 + sum(-a if a < b else a for a, b in zip(v, v[1:] + [0])), 2, 28):
            return True
    return False


def listable(deals: list[dict], today: date) -> list[dict]:
    """The rows that are an offer a customer can still take, by their own words."""
    return [d for d in deals if not _NOT_OFFER.search(d["title"]) and not _past(d["title"], today)]


def dedupe(deals: list[dict]) -> list[dict]:
    """One row per deal as a person sees it: the map can hold one venue twice ('11th St. Bar' and '11th Street Bar'
    at one address, both with the deal read off the same page). Same words, same source page, same days and hours:
    keep the record with an address (then the longer name, then the id, so the choice is stable). Then a venue's offer
    read twice in two wordings: the one that adds nothing goes (discover.says_no_more; of two that say the same, the
    shorter title stays). A happy hour never goes for a row that is not one: it would leave the happy-hour lists."""
    from .atlas.discover import says_no_more
    repeats = lambda s, d: says_no_more(s, d) and (is_happy_hour(s) or not is_happy_hour(d))   # noqa: E731
    best: dict = {}
    for d in deals:
        k = (re.sub(r"\s+", " ", d["title"].lower()).strip(), d["source"].rstrip("/"),
             tuple(d["days"]) if d["days"] is not None else None, d.get("start_time"), d.get("end_time"))
        rank = (1 if d.get("addr") else 0, len(d["venue_name"]), d["venue_id"])
        if k not in best or rank > best[k][0]:
            best[k] = (rank, d)
    by_venue: dict = defaultdict(list)
    for _, d in best.values():
        by_venue[d["venue_id"]].append(d)
    size = lambda d: (len(d["title"]), d["deal_id"])   # noqa: E731
    return [d for _, d in best.values() if not any(
        s is not d and repeats(s, d) and (size(s) < size(d) or not repeats(d, s)) for s in by_venue[d["venue_id"]])]


def model(deals: list[dict], now: datetime) -> dict:
    """Group listed deals into neighbourhood pages (MIN_VENUES or more venues) and borough pages."""
    now = now.astimezone(TZ)
    deals = dedupe(listable(deals, now.date()))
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


def every_deal(m: dict) -> list[dict]:
    return [d for p in m["pages"].values() for d in p["deals"]] + [d for ds in m["thin"].values() for d in ds]


# ---- Today's 10 (dealfinder/todayten.py) --------------------------------------------------------------------------

def cands_of(con: sqlite3.Connection, on: list[dict], now: datetime) -> list[dict]:
    """The best qualifying deal of each place to eat or drink, best first."""
    away = TT.not_dining(con, sorted({d["venue_id"] for d in on}))
    on = [d for d in on if d["venue_id"] not in away]
    return TT.pool(on, TT.signals(con, [d["deal_id"] for d in on], now), offer_level)


def ten_of(con: sqlite3.Connection, path: str, on: list[dict], now: datetime, state: dict, area, over: str) -> dict:
    """One page's ten from its deals on today. state: todayten.load's, updated. over: what they are spread over, in words."""
    cands = cands_of(con, on, now)
    ds = TT.pick(cands, now.date(), state.setdefault(path, {}), offer_level, area)
    return {"deals": [{**d, "title": food_first(d["title"])} for d in ds], "of": len(cands), "over": over}


def picks(m: dict, con: sqlite3.Connection, state: dict) -> None:
    """Today's 10 of each borough, spread over its neighborhoods. /nyc shows the first few of each."""
    on = todays(every_deal(m), m["today"])
    m["ten"] = {}
    for b in BOROUGHS:
        p = path_of(m, boro=b)
        m["ten"][p] = ten_of(con, p, [d for d in on if d["group"][0] == b], m["now"], state, lambda d: d["group"][1],
                             "its neighborhoods")
    from . import topicpages as T
    place, topics = topics_of(m)
    place["first"] = T.best_today(place, topics, con)


# ---- the map's data (/nyc/deals.json, /nyc/areas.json, /nyc/landmarks.json) --------------------------------------
# Built each morning with the pages; the browser filters, measures distance and sorts on its own, so where a visitor is
# never reaches us. Only venue deal facts go in (an allowlist of keys, tests/test_geopages.py); nothing about requests.

LANDMARKS = os.path.join(REPO, "data", "seed", "nyc_landmarks.json")
MAP_DATA_VERSION = 1
MAP_MAX_BYTES = 3_000_000     # deals.json above this: split per borough before shipping (Workers' cap is 25 MiB a file)
_DRINK = re.compile(r"\b(beers?|drafts?|draughts?|pints?|wines?|cocktails?|margaritas?|sangria|mimosas?|bellinis?|"
                    r"shots?|wells?|spirits|sake|soju|martinis?|prosecco|champagne|bubbles|whiske?y|bourbon|tequila|"
                    r"mezcal|vodka|rum|gin|spritz(es)?|ipa|lagers?|ciders?|seltzers?|drinks?|bottles?|buckets?|"
                    r"pitchers?|negronis?|mules?|frozen|rosé|rose|boozy|bottomless|happy hour|mojitos?|pickle ?backs?|stout|"
                    r"guinness|merlot|pinot|pilsners?|highballs?)\b", re.I)
_FOOD = re.compile(r"\b(food|wings?|oysters?|clams?|mussels|tacos?|burgers?|sliders?|pizzas?|slices?|fries|nachos|"
                   r"dumplings?|sushi|nigiri|sashimi|rolls?|appetizers?|apps|bites|plates?|"
                   r"sandwich(es)?|bagels?|chicken|steak|bao|ramen|noodles?|tapas|fish|shrimp|pasta|entr[eé]es?|"
                   r"desserts?|salads?|soups?|hot dogs?|pretzels?|quesadillas?|empanadas?|pierogi|"
                   r"meatballs?|half-off food|bar bites|platters?|crudo|ceviche|calamari|flatbreads?|pancakes?|burritos?|"
                   r"ribs?|ribeye|prime rib|oxtail|crab|lobster|seafood|gyoza|waffles?|curry|curries|rice|pho|udon|"
                   r"dish(es)?|courses?|prix[- ]fixe|all[- ]you[- ]can[- ]eat|hot ?pot|bbq|gyros?|kebabs?|falafel|paella|risotto|lasagna|"
                   r"brisket|pork|turkey|salmon|eggs?|omelettes?|cookies?|cannoli|ice cream|kids eat free)\b",
                   re.I)
_MEAL = re.compile(r"\b(brunch|lunch|dinner|breakfast|snacks?|kitchen|menu|combos?)\b", re.I)


def kinds(d: dict) -> list[str]:
    """What the map's type filters match: 'hh' (a happy hour), 'food', 'drink'. Read from the deal's own words; a
    happy hour that names neither is counted as drinks."""
    text = " ".join([d.get("title") or "", d.get("summary") or ""] +
                    [str(i.get("name") or "") for i in d.get("items") or [] if isinstance(i, dict)])
    out = ["hh"] if is_happy_hour(d) else []
    food = names_food(text)
    drink = bool(_DRINK.search(text.replace("happy hour", ""))) or (is_happy_hour(d) and not food)
    return out + (["food"] if food else []) + (["drink"] if drink else [])


# ---- food or drink, read from the offer itself -------------------------------------------------------------------

# what an offer hangs on ("with a sandwich or salad purchase", "with any drink"), not what it is
_WITH = re.compile(r"\b(?:with|when you (?:buy|order|purchase)) (?:the |an? |any |your |each |every )?[^,.;:]*?\b(?:purchase|order)\b(?: of [^,.;:]*)?|"
                   r"\bwith (?:an? |any |each |every )(?:\w+ )?(?:drinks?|beverages?|entr[eé]es?|meals?)\b", re.I)
_SOFT = re.compile(r"\b(?:soft|fountain|non-alcoholic) (?:drinks?|beverages?)\b|\bcan(?:ned)? drinks?\b|"
                   r"\b(?:with|and|plus|includ\w+) (?:a |an |one )?free (?:\w+ )?(?:drink|beverage)s?\b", re.I)
# the name of a day, not something to eat ("Taco Tuesday: $2.50 beer")
_OCCASION = re.compile(r"\b(?:taco|wing|burger|pizza|oyster) (?:mon|tues|wednes|thurs|fri|satur|sun)days?\b", re.I)
_SNACKS = re.compile(r"\bsnacks?\b", re.I)
_DRINK_TOO = re.compile(r"\b(?:taps?|pours?|domestics?|imports?|beverages?|mocktails?|margs?|mixers?|daiquiris?|palomas?|micheladas?|aperol|tecate|modelo|corona)\b", re.I)
TIME_SOLD = re.compile(r"\$\s?\d[\d.,]*\s?(?:/|per )\s?(?:half[- ]?)?(?:hr|hour|game|lane|bay|player|bowler)s?\b", re.I)


def offers(text: str) -> tuple[bool, bool]:
    """(food, drink): what a piece of an offer sells. Its conditions and a soft drink with a meal do not count."""
    text = offered(_SOFT.sub(" ", _WITH.sub(" ", text)))
    drink = bool(_DRINK.search(re.sub(r"happy hour", " ", text, flags=re.I)) or _DRINK_TOO.search(text))
    return names_food(_OCCASION.sub(" ", text) if drink else text) or bool(_SNACKS.search(text)), drink


FOOD_ONLY, MIXED, DRINKS = 2, 1, 0


def offer_level(d: dict) -> int:
    """Food, food and drinks, or drinks and the rest. The title decides; the item names only when it names neither."""
    food, drink = offers(d["title"])
    if not (food or drink):
        food, drink = offers("; ".join(str(i.get("name") or "") for i in d.get("items") or [] if isinstance(i, dict)))
    return DRINKS if not food else MIXED if drink else FOOD_ONLY


_PRICED = re.compile(r"(?:and |& )?(?:\$\s?\d|half[- ](?:off|price)|1/2 (?:off|price)|\d+% off|free\b)", re.I)
_HEAD = re.compile(r"^((?:[^:$]|:(?=\d\d)){3,60}: )(.+)$")
_WHEN = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun|daily|until|from|am|pm|\d+[ap]m)\b", re.I)


def priced_list(title: str) -> tuple[str, list[str], list[str]] | None:
    """(heading, offers, the rest) of a title that is plainly a list of priced offers, each with its own words:
    "Happy hour: " / "$5 beer", "$4 bites" / "daily 4-6pm". None for any other title."""
    m = _HEAD.match(title)
    head, body = m.groups() if m else ("", title)
    if re.search(r"[();|]", body):
        return None
    parts = body.split(", ")
    n = next((i for i, p in enumerate(parts) if not _PRICED.match(p)), len(parts))
    offer, tail = [re.sub(r"^(?:and|&) ", "", p) for p in parts[:n]], parts[n:]
    if n < 2 or any(_PRICED.match(p) for p in tail) or any(_WHEN.search(p) or not re.search(r"[a-z]{3}", p, re.I) for p in offer):
        return None
    return head, offer, tail


def food_first(title: str) -> str:
    """A list of priced offers with its food in front: "Happy hour: $5 beer, $6 wine, $4 bites, daily 4-6pm" becomes
    "Happy hour: $4 bites, $5 beer, $6 wine, daily 4-6pm". Any other title stays as it is."""
    got = priced_list(title)
    if not got or not any(offers(p)[0] for p in got[1]):
        return title
    head, offer, tail = got
    new = sorted(offer, key=lambda p: {(True, False): 0, (False, True): 2}.get(offers(p), 1))
    return title if new == offer else head + ", ".join(new + tail)


_SAID = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)|(\d+(?:\.\d+)?)\s?(?=%)")
_LOOSE = re.compile(r"\b(?:from|starting|up to|half|free|bogo|save|off|\d-for-\d|under|or less|buy one|second)\b|\d\+|¢|\$[\d.]+\s?[-–/]\s?\d", re.I)   # an amount that is not the plain price


def shown_price(d: dict) -> str:
    """The price cell: price_text, or "" when that is not the whole of what the title says. It is for one kind of thing
    (food, or drinks), and its amounts are the very ones the title states."""
    text, title = price_text(d), d["title"]
    kinds_ = {offers(str(i.get("name") or "")) for i in d.get("items") or [] if isinstance(i, dict) and i.get("price")}
    nums = lambda t: {float((a or b).replace(",", "")) for a, b in _SAID.findall(t)}        # noqa: E731
    said = nums(title)
    if (text == NO_PRICE or ("–" in text and len(kinds_) > 1) or offer_level(d) == MIXED or TIME_SOLD.search(title)
            or (said and {min(said), max(said)} != nums(text))):
        return ""
    same = {"off", "save"} | ({"half"} if "50%" in text else set()) if "off" in text else {text.lower()}
    return "" if {w.lower() for w in _LOOSE.findall(title)} - same else text


def _min_price(d: dict):
    ps = [float(i["price"]) for i in d.get("items") or [] if isinstance(i, dict)
          and isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    if isinstance(d.get("price"), (int, float)) and d["price"] > 0:
        ps.append(float(d["price"]))
    if not ps and (d.get("deal_type") == "free_item" or d.get("price") == 0):
        return 0
    return round(min(ps), 2) if ps else None


def food_price(d: dict) -> float | None:
    """The lowest stated price of something to eat: a drink's price only when no other is stated."""
    ps = [float(i["price"]) for i in d.get("items") or [] if isinstance(i, dict) and not _DRINK.search(str(i.get("name") or ""))
          and isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    return min(ps) if ps else _min_price(d)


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
    every = every_deal(m)
    areas = []
    for g in sorted({d["group"] for d in every}):
        groups[g] = len(areas)
        areas.append([display_name(g[1]), BOROUGHS.index(g[0]), slug_of.get(g, "")])
    return map_doc(every, lambda d: groups[d["group"]], areas, list(BOROUGHS), m["now"], "/nyc", "New York City",
                   "America/New_York", center=[-73.982, 40.733], zoom=12.2, bounds=[[-74.42, 40.42], [-73.55, 41.02]],
                   bearing=29, landmarks=True, outlines=True,       # 29 degrees: Manhattan's avenues run up the screen
                   credit="Neighbourhoods: NYC Dept. of City Planning · Landmarks: Wikidata (CC0)")


def map_doc(every: list[dict], area_of_, areas: list, groups: list[str], now: datetime, path: str, name: str, tz: str,
            center=None, zoom: float = 12.2, bounds=None, bearing: float = 0, landmarks: bool = False,
            outlines: bool = False, credit: str = "") -> dict:
    """One city's map file. center / bounds: worked out from the venues when not given. landmarks / outlines: whether
    <path>/landmarks.json and <path>/areas.json exist for the script to load."""
    by_v: dict = defaultdict(list)
    for d in every:
        by_v[d["venue_id"]].append(d)
    venues = []
    for vid, ds in sorted(by_v.items(), key=lambda kv: (kv[1][0]["venue_name"].lower(), kv[0])):
        v = ds[0]
        deals = []
        for d in sorted(ds, key=lambda x: (_start_key(x), x["title"])):
            x = {"t": d["title"], "k": kinds(d), "d": _days_mask(d["days"]), "s": d.get("start_time") or "",
                 "e": d.get("end_time") or "", "p": _min_price(d), "pt": shown_price(d),
                 "h": f"{days_text(d['days'])}, {hours_text(d.get('start_time'), d.get('end_time'))}",
                 "u": d["source"], "ck": d["checked"]}
            if d["conditions"]:
                x["c"] = "; ".join(d["conditions"])
            if d.get("valid_from"):
                x["vf"] = d["valid_from"]
            if d.get("valid_to"):
                x["vt"] = d["valid_to"]
            deals.append(x)
        venues.append([v["venue_name"], round(v["lat"], 5), round(v["lon"], 5), v.get("addr") or "", area_of_(v), deals])
    if center is None:                       # the middle venue: a few far-off ones do not pull the view away
        lats, lons = sorted(v[1] for v in venues), sorted(v[2] for v in venues)
        center = [lons[len(lons) // 2], lats[len(lats) // 2]]
        bounds = [[round(lons[0] - .15, 3), round(lats[0] - .15, 3)], [round(lons[-1] + .15, 3), round(lats[-1] + .15, 3)]]
    return {"v": MAP_DATA_VERSION, "as_of": now.isoformat(timespec="minutes"), "tz": tz,
            "place": {"path": path, "name": name, "center": center, "zoom": zoom, "bounds": bounds, "bearing": bearing,
                      "landmarks": landmarks, "outlines": outlines, "credit": credit},
            "boroughs": groups, "areas": areas, "venues": venues,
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


def dump(x) -> bytes:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode()


def map_files(m: dict) -> dict:
    """The data files the map page loads, keyed by their path in the site."""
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


TABLE_HEAD = (f"<tr><th>Venue</th><th>Deal</th><th>Price</th><th>Days</th><th>Hours</th><th>Last checked</th>"
              "<th>Venue's page</th></tr>")


def _says(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower().replace("’", "'").replace("'s", ""))) - {
        "a", "an", "the", "of", "at", "in", "and", "or", "with", "for", "to", "from"}


# ---- the Food / Drinks switches: CSS alone (style.css), so the pages without a script have them too ----------------

def only(d: dict) -> str:
    """The class of a row that one switch hides: "of" food and no drink, "od" drink and no food. Both or neither: none."""
    k = kinds(d)
    return " of" if "food" in k and "drink" not in k else " od" if "drink" in k and "food" not in k else ""


def shares(ds: list[dict]) -> str:
    """How many of these stay with only Food on, and with only Drinks: a count shows it, and what has none left goes."""
    marks = Counter(map(only, ds))
    return f'data-f={len(ds) - marks[" od"]} data-d={len(ds) - marks[" of"]}'


def n_(ds: list[dict]) -> str:
    return f"<span class=n {shares(ds)}>{len(ds):,}</span>"


def switches(on: list[dict]) -> str:
    """All, Food or Drinks: three radio buttons and a label each. The words are drawn by the stylesheet, and the buttons
    are named for screen readers."""
    kinds = (("b", "Food and drinks"), ("f", "Food only"), ("d", "Drinks only"))
    radio = "".join(f'<input type=radio name=fd id=fd-{k} value={k} aria-label="{t}" autocomplete=off{" checked" if k == "b" else ""}>'
                    for k, t in kinds)
    label = "".join(f"<label for=fd-{k} aria-hidden=true></label>" for k, _ in kinds)
    count = f' data-n="{len(on):,} deals on today" {shares(on)}' if on else ""
    return f'<div class=fd role=radiogroup aria-label="Show"{count}>{radio}{label}</div>'


def deal_cells(d: dict, mark: str = "") -> str:
    """Every cell after the venue's: the one place that decides what a listed deal shows. mark: a label after its days."""
    said, cond = _says(d["title"]), ""
    for c in d["conditions"]:                         # a condition is shown when it adds a word or a number
        if not _says(c) <= said:
            cond += f"<br><small>{e(c)}</small>"
            said |= _says(c)
    until = f"<br><small>until {e(d['valid_to'])}</small>" if d.get("valid_to") else ""
    return (f"<td data-l=Deal>{e(d['title'])}{cond}</td><td data-l=Price>{e(shown_price(d))}</td>"
            f"<td data-l=Days>{e(days_text(d['days']))}{mark}{until}</td>"
            + f"<td data-l=Hours>{e(hours_text(d['start_time'], d['end_time']))}</td>"
            f"<td data-l=\"Last checked\">{e(d['checked'])}</td><td data-l=\"Venue's page\"><a "
            f"href=\"{e(d['source'])}\">{e(_host(d['source']))}</a></td>")


def deal_table(ds: list[dict], today: date, key=None, mark: bool = True) -> str:
    """One row per deal. Default order: on today first, then by venue. mark: label the rows on today, and set them apart
    from the others (the bands' words are in style.css). A row on today has the class `t`."""
    key = key or (lambda x: (not on_day(x, today), x["venue_name"].lower(), x["venue_id"], _start_key(x), x["title"]))
    rows: dict = {True: [], False: []}
    each: dict = {True: [], False: []}
    for d in sorted(ds, key=key):
        on = on_day(d, today)
        each[on or not mark].append(d)
        chain = " <small class=tag>chain</small>" if d.get("chain") else ""
        addr = f"<br><small>{e(d['addr'])}</small>" if d.get("addr") else ""
        rows[on or not mark].append(f"<tr class=\"{'t' if on else ''}{only(d)}\"><td><strong>{e(d['venue_name'])}</strong>{chain}{addr}</td>"
                                    + deal_cells(d, " <span class=on>on today</span>" if mark and on else "") + "</tr>")
    bodies = "".join(f"<tbody{f' class={c} data-n={len(rows[k])} {shares(each[k])}' if mark else ''}>{''.join(rows[k])}</tbody>"
                     for k, c in ((True, "now"), (False, "off")) if rows[k])
    return f"<table class=stack><thead>{TABLE_HEAD}</thead>{bodies}</table>"


def kinds_table(on: list[dict], cap: dict) -> str:
    """The first deals on today of each of SECTIONS, each group under its name and full count. cap: rows per group."""
    by, bodies = by_section(on), ""
    for k, label in SECTIONS:
        if by[k]:
            ds = sorted(by[k], key=lambda d: (price_text(d) == NO_PRICE, _start_key(d), d["venue_name"].lower()))[:cap[k]]
            bodies += (f"<tbody {shares(by[k])}><tr class=g><th colspan=4 scope=rowgroup>{e(label)} ({n_(by[k])})</th></tr>" + "".join(
                f"<tr class=\"t{only(d)}\"><td><strong>{e(d['venue_name'])}</strong></td><td data-l=Deal>{e(d['title'])}</td>"
                + f"<td data-l=Hours>{e(hours_text(d['start_time'], d['end_time']))}</td>"
                f"<td data-l=\"Venue's page\"><a href=\"{e(d['source'])}\">{e(_host(d['source']))}</a></td></tr>"
                for d in ds) + "</tbody>")
    return (f"<table class=stack {shares(on)}><thead><tr><th>Venue</th><th>Deal</th><th>Hours</th><th>Venue's page</th></tr>"
            f"</thead>{bodies}</table>" if bodies else "")


def jump_html(items: list[tuple[str, str, list | int]]) -> str:
    """Links to a page's sections with their counts: the deals themselves where the page has the switches, else a number."""
    if len(items) < 2:                    # one section: nothing to jump to
        return ""
    return ("<p class=\"jump" + (" sums" if len(items) < 8 else "") + "\">"
            + " ".join(f'<a href="#{i}">{e(t)} <span>({n})</span></a>' if isinstance(n, int) else
                       f'<a href="#{i}" {shares(n)}>{e(t)} <span>({n_(n)})</span></a>' for i, t, n in items) + "</p>")


def join_sections(secs: list[tuple[str, int]], ref: str) -> str:
    """The first section, the one line for AI assistants (devsite.agent_line), then the rest: a person's first screen is
    deals, and a reader whose fetch cuts a long page short still gets the line. secs: (html, rows), the rows so that a
    wide screen can lay them out in two strips (receipt.strips)."""
    if not secs:
        return D.agent_line(ref)
    return R.strips([(secs[0][0] + D.agent_line(ref), secs[0][1])] + secs[1:])


def picks_head(ds: list[dict], on: list[dict], today: date, name: str) -> str:
    """"Today's picks: 10 of 312": the second number is the place's one count (todays)."""
    return f"<h2 id=today>Today's picks: {n_(ds)} of {n_(on)} in {e(name)}, {DAY_NAMES[today.weekday()]}</h2>"


def ten_html(ten: dict | None, on: list[dict], today: date, name: str) -> str:
    """Today's 10 (dealfinder/todayten.py): what it is and how it was picked, said plainly."""
    if not ten or not ten["deals"]:
        return ""
    ds, n = ten["deals"], len(ten["deals"])
    how = (f"Picked by the size of the saving, who states it and how recently we read it, from the deals that state a "
           f"price or discount. One per place, food first"
           f"{', spread over ' + ten['over'] if ten['over'] else ''}. The places change from day to day." if ten["of"] > n else
           f"The only places here whose deal on today states its price or discount.")
    order = {id(d): i for i, d in enumerate(ds)}
    return (f"<section class=ten {shares(ds)}>{picks_head(ds, on, today, name)}<p>{e(how)}</p>"
            + deal_table(ds, today, key=lambda d: order[id(d)], mark=False) + "</section>")


def ten_boroughs(m: dict, on: list[dict]) -> str:
    """The city page's share of the boroughs' tens: the first BORO_TEN of each, and the way to the rest."""
    parts, picks = [], []
    for b in BOROUGHS:
        ten = (m.get("ten") or {}).get(path_of(m, boro=b)) or {"deals": []}
        ds = ten["deals"][:BORO_TEN]
        if not ds:
            continue
        picks += ds
        order = {id(d): i for i, d in enumerate(ds)}
        more = (f'<p><a href="{path_of(m, boro=b)}#today">{e(b)}: all {len(ten["deals"])} picks</a></p>'
                if len(ten["deals"]) > len(ds) else "")
        parts.append(f"<div {shares(ds)}><h3>{e(b)}</h3>" + deal_table(ds, m["today"], key=lambda d: order[id(d)], mark=False) + more + "</div>")
    if not parts:
        return ""
    return (f"<section class=ten>{picks_head(picks, on, m['today'], 'New York City')}"
            f"<p>The first {BORO_TEN} of today's {TT.SIZE} in each borough. Each borough's page says how they are picked; "
            f"the places change from day to day.</p>" + "".join(parts) + "</section>")


def search_link(name: str, place: str, ref: str) -> str:
    """The way to our search page with the place filled in. A link and not a form: a form would need the site's content
    security policy opened (form-action), and would put typed words in an address; this carries only the place."""
    q = urlencode({"place": place, "ref": ref})
    return f'<p><a class=button href="{D.API}/app?{e(q)}">Search deals near {e(name)}</a></p>'


def sections_html(ds: list[dict], today: date, name: str, ref: str) -> tuple[str, str]:
    """The deals of a neighborhood page: (links to its sections, the sections, food first)."""
    by = by_section(ds)
    have = [(k, label, by[k]) for k, label in SECTIONS if by[k]]
    return jump_html([(k, label, len(g)) for k, label, g in have]), join_sections(
        [(f"<h2 id={k}>{e(label)} in {e(name)}</h2>" + deal_table(g, today), len(g)) for k, label, g in have], ref)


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
    """Questions people ask, answered from the listed rows themselves. Food first."""
    today, by = now.date(), by_section(ds)
    out = []
    lunch = sorted((d for d in by["lunch"] if (food_price(d) or 0) > 0), key=lambda d: (food_price(d), d["venue_name"]))
    if len(lunch) >= TITLE_MIN:
        first = list({d["venue_name"]: d for d in reversed(lunch)}.values())[::-1][:3]
        out.append((f"Where is there a cheap lunch special in {name}?",
                    "The lowest stated prices here: " + "; ".join(
                        f"{d['venue_name']} from {_money(food_price(d))} ({days_text(d['days'])}, "
                        f"{hours_text(d['start_time'], d['end_time']).lower()})" for d in first) + "."))
    food = [d for k in ("lunch", "food") for d in by[k] if d["days"] and len(set(d["days"])) <= 2]
    per = Counter(x for d in food for x in set(d["days"]))
    if per:
        day, n = min(per.items(), key=lambda kv: (-kv[1], kv[0]))
        out.append((f"Which day has the most food specials in {name}?",
                    f"{DAY_NAMES[day]}: {n} of the food specials here run on that day and at most one other, at places "
                    f"like {_names([d['venue_name'] for d in food if day in d['days']], 5)}."))
    hh = by["happy-hours"]
    timed = [d for d in hh if d.get("start_time")]
    if timed:
        starts = Counter(_clock(d["start_time"]) for d in timed)
        ends = Counter(_clock(d["end_time"]) for d in timed if d.get("end_time"))
        a = (f"Of the {len(timed)} happy hours listed here with a start time, the most common start is "
             f"{starts.most_common(1)[0][0]} ({starts.most_common(1)[0][1]} of them)")
        if ends:
            a += f" and the most common end is {ends.most_common(1)[0][0]}"
        n_food = sum("food" in kinds(d) for d in hh)
        a += f". {n_food} of the {len(hh)} happy hours include food." if n_food else "."
        out.append((f"What time is happy hour in {name}?", a))
    on = [d for d in ds if on_day(d, today)]
    out.append((f"What deals are on in {name} today ({DAY_NAMES[today.weekday()]})?",
                f"{len(on)} of the {len(ds)} deals listed here run on {DAY_NAMES[today.weekday()]}s, at "
                f"{len({d['venue_id'] for d in on})} places."))
    out.append(("How current is this list?",
                f"It was built {now.strftime('%A, %B %-d, %Y at %-I:%M %p')} {zone} time from deals our crawler "
                f"read on each venue's own website. We re-read those pages and drop deals that are gone; \"last "
                f"checked\" is the day we last found the deal on its page."))
    out.append(("I run one of these places. How do I correct or remove a deal?",
                f"Write to {D.SUPPORT} with your website's address, or block our crawler (dealfinder-live) in your "
                f"robots.txt; see {D.SITE}/data#opt-out. Listing is free, no venue pays to be here, and a listing is "
                f"not an endorsement."))
    return out


def faq_html(items: list[tuple[str, str]]) -> str:
    return "<h2 id=faq>Questions</h2>" + "".join(f"<h3>{e(q)}</h3><p>{e(a)}</p>" for q, a in items)


# The photo behind a city's page, for people: (file in site/assets/city, with a -tall one for phones; the receipt's glass over
# it in site/style.css: clear, cool, warm or dark; alt text; and where the licence asks for a credit: title, page id on
# Wikimedia Commons, author, licence).
# CC0 or public domain: New York by Luca Bravo (Panorama_of_Brooklyn_bridge_and_Manhattan.jpg on Wikimedia Commons),
# San Francisco by Rainer Theuer (GoldenGateFeb2012.JPG there), Los Angeles by Levi Meir Clancy
# (A_motorcyclist_along_a_bike_lane_in_Downtown_Los_Angeles.jpg there), Tucson by the National Park Service, Todd M. Edgar
# (Saguaro_National_Park_Photo_by_NPS-Todd_M_Edgar there).
PHOTOS = {
    "/nyc": ("nyc", "warm", "Lower Manhattan skyline at dusk", None),
    "/ca/san-diego": ("san-diego", "clear", "San Diego skyline at night from Point Loma",
                      ("Downtown SD", 106198761, "Agha Zain", "2.0")),
    "/ca/san-francisco": ("san-francisco", "cool", "The Golden Gate Bridge at dusk", None),
    "/ca/oakland": ("oakland", "cool", "The Cathedral of Christ the Light beside Lake Merritt, Oakland",
                    ("Cathedral of Christ the Light", 128592792, "John Martinez Pavliga", "2.0")),
    "/il/chicago": ("chicago", "dark", "The Chicago River and the Wrigley Building at night",
                    ("Chicago", 53907792, "Conal Gallagher", "2.0")),
    "/fl/miami": ("miami", "dark", "Biscayne Boulevard and the Freedom Tower at night, Miami",
                  ("Biscayne Boulevard night", 12350293, "Marc Averette", "3.0")),
    "/az/phoenix": ("phoenix", "warm", "A saguaro on Camelback Mountain at sunset, above Phoenix",
                    ("Saguaro cactus on Camelback Mountain", 185564509, "Quintin Soloviev", "4.0")),
    "/az/tucson": ("tucson", "cool", "A saguaro under a cloudy sky in Saguaro National Park, Tucson", None),
    "/ca/los-angeles": ("los-angeles", "warm", "Palms and old buildings along a street in downtown Los Angeles", None),
    "/ca/san-jose": ("san-jose", "dark", "Lit palm trees at night in San Jose",
                     ("San Jose palm trees", 8927302, "Michael from San Jose", "2.0")),
}


def photo(path: str) -> str:
    if path not in PHOTOS:
        return ""
    name, glass, alt, by = PHOTOS[path]
    credit = by and (f'Photo: <a href="https://commons.wikimedia.org/?curid={by[1]}">{e(by[0])}</a> by {e(by[2])}, '
                     f'<a href="https://creativecommons.org/licenses/by/{by[3]}/">CC BY {by[3]}</a>, cropped')
    return (f'<figure class="photo {glass}"><picture><source media="(max-aspect-ratio:1/1)" srcset="/assets/city/{name}-tall.jpg">'
            f'<img src="/assets/city/{name}.jpg" alt="{e(alt)}" fetchpriority=high></picture>'
            + (f"<figcaption><small>{credit}</small></figcaption>" if credit else "") + "</figure>\n")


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
        f"Listing is free and automatic: no venue pays to be here or for its place in a list, and a listing is not an "
        f"endorsement by us or by the venue. Venue names belong to their owners. Corrections and opt-out: "
        f"<a href=\"/data#opt-out\">Data &amp; sources</a>. {AGE_LINE}</small></p>")


def area_page(path: str, name: str, inside: str, ds: list[dict], now: datetime, *, trail: list, near: str, ref: str,
              zone: str = "New York", locality: str = "New York", region: str = "NY", also: str = "", links: str = "",
              top: str = "") -> tuple:
    """A neighborhood page, in New York City or any other city: every listed deal in it, food first."""
    today = now.date()
    on = sum(on_day(d, today) for d in ds)
    n_v = len({d["venue_id"] for d in ds})
    cr, cr_ld = crumbs(trail + [(path, name)])
    what = kinds_text(ds)
    lat, lon = sum(d["lat"] for d in ds) / len(ds), sum(d["lon"] for d in ds) / len(ds)
    jump, secs = sections_html(ds, today, name, ref)
    body = f"""<div class=paper>{cr}
<h1>{e(name)}, {e(inside)}: {e(what)}</h1>
<p class=lead>{e(count_text(ds))} at {n_v} restaurants and bars in {e(name)}, {e(inside)}. {on} are on today,
{DAY_NAMES[today.weekday()]}. Each one links to the place's own page.</p>
<p class=asof>As of {asof_html(now, zone)}.{e(also)}</p>
{top}
{jump}</div>
{secs}
<div class=paper>{links}
{D.agent_block(ref, lat, lon)}
{faq_html(faq(name, ds, now, zone))}
<h2>Nearby</h2>
<p class=links>{near}</p>
{FOOT}</div>"""
    title = f"{name}, {inside}: {what}"
    desc = meta_desc(f"{len(ds):,} deals at {n_v} places in {name}, {inside}: {what}.",
                     "Prices, days and hours from each place's own page.")
    ld = [collection_ld(path, title, desc, now, f"{name}, {inside}", venues_ld(ds, path, locality, region)), cr_ld]
    return path, path.lstrip("/") + ".html", title, desc, body, ld


NEAR_M = 650              # metres from a landmark, in a straight line: 0.4 miles
NEAR_MIN, NEAR_ROWS = 5, 8


def near_html(m: dict) -> dict:
    """{page slug: its "Food deals near <landmark>" sections}: each of the map's landmarks once, on the page of the
    neighborhood that holds it. Any listed deal in the city counts, one a place, nearest place first, when it is on food and
    its page was read in the last topicpages.FRESH_DAYS days; no section below NEAR_MIN places. Not a park or a bridge: its
    one point is not where people are."""
    if "near" not in m:
        from .topicpages import FRESH_DAYS
        since, areas = (m["today"] - timedelta(days=FRESH_DAYS)).isoformat(), load_areas()
        slug_of = {(p["borough"], p["base"]): p["slug"] for p in m["pages"].values()}
        food = sorted((d for d in every_deal(m) if d["checked"] >= since and offer_level(d) != DRINKS), key=lambda d: (
            not on_day(d, m["today"]), -offer_level(d), price_text(d) == NO_PRICE, _start_key(d), d["title"], d["deal_id"]))
        m["near"] = defaultdict(str)
        for x in landmarks()["landmarks"]:
            a, by = area_of(x["lat"], x["lon"], areas), {}
            if x["kind"] in ("park", "bridge") or not a or (a["borough"], a["base"]) not in slug_of:
                continue
            for d in food:
                far = haversine_m(x["lat"], x["lon"], d["lat"], d["lon"])
                if far <= NEAR_M:
                    by.setdefault(d["venue_id"], {**d, "far": far, "addr": ", ".join(
                        filter(None, (f"{max(far / 1609.34, 0.1):.1f} mi", d.get("addr"))))})
            if len(by) >= NEAR_MIN:
                rows = sorted(by.values(), key=lambda d: (d["far"], d["venue_id"]))[:NEAR_ROWS]
                m["near"][slug_of[a["borough"], a["base"]]] += (
                    f"<h2 id=near-{slug(x['name'])}>Food deals near {e(x['name'])}</h2><p>Nearest first, in a straight line.</p>"
                    + deal_table(rows, m["today"], key=lambda d: d["far"], mark=False))
    return m["near"]


def nearest(places_: list[dict], lat: float, lon: float, n: int = 8) -> list[dict]:
    k = math.cos(math.radians(lat))
    return sorted(places_, key=lambda q: (q["lat"] - lat) ** 2 + ((q["lon"] - lon) * k) ** 2)[:n]


def page_area(m: dict, p: dict) -> tuple:
    near = nearest([q for q in m["pages"].values() if q["slug"] != p["slug"]], p["lat"], p["lon"])
    also = "" if len(p["ntas"]) < 2 and p["ntas"][0] == p["base"] else \
        f" This page covers {_names(p['ntas'], 6)}."
    return area_page(
        path_of(m, p["slug"]), p["name"], "NYC" if p["borough"] == "Manhattan" else f"{p['borough']}, NYC", p["deals"], m["now"],
        trail=[("/", "Home"), ("/nyc", "NYC food deals"), (path_of(m, boro=p["borough"]), p["borough"])],
        near=" · ".join(f'<a href="{path_of(m, q["slug"])}">{e(q["name"])}</a>' for q in near)
        + f' · <a href="{path_of(m, boro=p["borough"])}">All of {e(p["borough"])}</a> · <a href="/nyc">NYC food deals today</a>',
        ref="site-neighbourhood", also=also, top=map_link("n=" + p["slug"], f"See {p['name']} on the map"),
        links=near_html(m).get(p["slug"], "") + topic_links(m))


def topic_place(m: dict) -> dict:
    """New York City as topicpages takes a place."""
    slug_of = {(p["borough"], p["base"]): p["slug"] for p in m["pages"].values()}
    every = [d for p in m["pages"].values() for d in p["deals"]] + [d for ds in m["thin"].values() for d in ds]
    rows = [{**d, "place_area": (display_name(d["group"][1]), path_of(m, slug_of[d["group"]])) if d["group"] in slug_of
             else (f"Elsewhere in {d['group'][0]}", path_of(m, boro=d["group"][0]) + "#elsewhere")} for d in every]
    return {"name": "NYC", "path": "/nyc", "deals": rows, "listed": len(rows), "now": m["now"], "zone": "New York",
            "locality": "New York", "region": "NY", "trail": [("/", "Home"), ("/nyc", "NYC food deals")]}


def topics_of(m: dict) -> tuple[dict, list]:
    """(the place, its topic pages' topics and rows), worked out once per model."""
    if "topics" not in m:
        from . import topicpages as T
        p = topic_place(m)
        m["topics"] = (p, T.live(p))
    return m["topics"]


def topic_links(m: dict) -> str:
    from . import topicpages as T
    return T.links_html(*topics_of(m))


def page_borough(m: dict, boro: str) -> tuple:
    now, today = m["now"], m["today"]
    path = path_of(m, boro=boro)
    mine = sorted((p for p in m["pages"].values() if p["borough"] == boro), key=lambda p: p["name"].lower())
    thin = m["thin"].get(boro, [])
    cr, cr_ld = crumbs([("/", "Home"), ("/nyc", "NYC food deals"), (path, boro)])
    rows = "".join(
        f"<tr><td><a href=\"{path_of(m, p['slug'])}\">{e(p['name'])}</a></td><td>{p['venues']}</td>"
        f"<td>{len(by_section(p['deals'])['lunch'])}</td><td>{len(p['deals'])}</td>"
        f"<td>{sum(on_day(d, today) for d in p['deals'])}</td></tr>" for p in mine)
    all_ds = [d for p in mine for d in p["deals"]] + thin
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
    on = todays(all_ds, today)
    kinds_ = (f"<h2 id=on-today>On today in {e(boro)}, by kind</h2><p>The first {max(BORO_ROWS.values())} of each kind; each "
              f"neighborhood's page lists all of its own.</p>" + kinds_table(on, BORO_ROWS)) if on else ""
    what = kinds_text(all_ds)
    body = f"""<div class=paper>{cr}
<h1>{e(boro)} {e(what)}</h1>
<p class=lead>{e(today_text(on, today, boro))}</p>
<p>All week: {e(count_text(all_ds))} at {len({d['venue_id'] for d in all_ds})} restaurants and bars in {e(boro)}, each
read on the place's own website. Pick a neighborhood.</p>
<p class=asof>As of {asof_html(now)}.</p>
{switches(on)}
{map_link("b=" + slug(boro), f"See {boro} on the map")}
{D.agent_line("site-borough") if all_ds else ""}
{ten_html((m.get("ten") or {}).get(path), on, today, boro)}
{search_link(boro, boro + ", New York", "site-borough")}</div>
<div class=strips><div class=strip>{"<h2>Neighborhoods</h2><table class=sums><thead><tr><th>Neighborhood</th><th>Places</th><th>Lunch specials</th><th>All deals</th><th>On today</th></tr></thead><tbody>" + rows + "</tbody></table>" if mine else ""}{kinds_}</div>
<div class=strip>{"<h2 id=elsewhere>Elsewhere in " + e(boro) + "</h2><p>Areas with fewer than " + str(MIN_VENUES) + " places listed have no page of their own; their deals are here." + (f" {rest} more rows are not shown; ask the API for them." if rest > 0 else "") + "</p>" + "".join(parts) if parts else ""}</div></div>
<div class=paper>{topic_links(m)}
{D.agent_block("site-borough", sum(d["lat"] for d in all_ds) / len(all_ds), sum(d["lon"] for d in all_ds) / len(all_ds)) if all_ds else ""}
{faq_html(items) if items else ""}
<p class=links><a href="/nyc">NYC food deals today</a> · {" · ".join(f'<a href="{path_of(m, boro=b)}">{e(b)}</a>' for b in BOROUGHS if b != boro)}</p>
{FOOT}</div>"""
    title = f"{boro}, NYC: {what} by neighborhood"
    desc = meta_desc(f"{len(all_ds):,} deals in {boro}, NYC, by neighborhood: {what}.",
                     "Prices, days and hours from each place's own page.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + path_of(m, p["slug"]), "name": p["name"]}
           for i, p in enumerate(mine)]
    ld = [collection_ld(path, title, desc, now, f"{boro}, New York, NY", lst), cr_ld]
    return path, path.lstrip("/") + ".html", title, desc, body, ld


# with the map and not in <head>: the text above does not wait for them. The script gets the map program and the deals
# itself, once the page is up and the map on screen
MAP_CSS = '<link rel="stylesheet" href="/assets/map.css">\n'
MAP_JS = '\n<script type="module" src="/assets/map.js" fetchpriority=low></script>'


def map_block(path: str, name: str) -> str:
    """The map itself. Empty and out of the way until /assets/map.js runs, so a reader without script (or a crawler)
    gets the page's own words and lists, which stay visible beside the map too."""
    return MAP_CSS + f"""<div class=mapcol><div class=mapbox id=app data-base="{path}">
<div id=map class=map role=region aria-label="Map of food deals and happy hours in {e(name)}" hidden></div>
<div id=maphint class=hint role=status hidden></div>
</div></div>""" + MAP_JS


def map_tools() -> str:
    """The /nyc map's filters and list, folded away and `hidden` until the script runs."""
    days = "".join(f'<option value="{i}">{DAY_NAMES[i]}</option>' for i in range(7))
    return f"""<details class=tools id=tools hidden><summary>Filter the map</summary>
<form id=filters class=filters role=search aria-label="Filter deals" hidden>
<div class=searchrow><label for=q class=vh>Search by venue name</label><input id=q type=search placeholder="Search a venue" autocomplete=off enterkeyhint=search>
<button type=button id=locate class=pill aria-describedby=lochelp>Use my location</button></div>
<fieldset class=seg><legend class=vh>When</legend>
<input type=radio name=when id=w-now value=now checked><label for=w-now>On now</label>
<input type=radio name=when id=w-later value=later><label for=w-later>Later today</label>
<input type=radio name=when id=w-any value=any><label for=w-any>Any time</label></fieldset>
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
</div></details>"""


MAP_CREDITS = """<p><small>Venues: <a href="/data#opt-out">corrections and opt-out</a>.
Listing is free: no place and no rank is paid for. <a href="/privacy#map">Privacy</a>: your location stays in your browser.</small></p>
<p><small>Venue data © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a> (ODbL), Overture
Maps Foundation and Foursquare OS Places (<a href="/data#notices">notices</a>). Map © <a
href="https://openfreemap.org">OpenFreeMap</a>, <a href="https://www.openmaptiles.org/">OpenMapTiles</a>, data from <a
href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>. Neighbourhoods: NYC Department of City Planning.
Landmark positions: <a href="https://www.wikidata.org/">Wikidata</a> (CC0); their shapes are sketches.</small></p>"""


def page_hub(m: dict) -> tuple:
    """/nyc: what it is, the map (/assets/map.js and /nyc/deals.json), Today's 10, then deals on today per
    neighborhood, borough and topic links, the FAQ and structured data."""
    now, today = m["now"], m["today"]
    dayname = DAY_NAMES[today.weekday()]
    cr, cr_ld = crumbs([("/", "Home"), ("/nyc", "NYC food deals")])
    secs = []
    ref = "site-hub"
    every = every_deal(m)
    on_ = todays(every, today)
    for boro in BOROUGHS:
        mine = sorted((p for p in m["pages"].values() if p["borough"] == boro), key=lambda p: p["name"].lower())
        if not mine and not m["thin"].get(boro):
            continue
        sub, size = [], 0
        for p in mine:
            on = todays(p["deals"], today)
            more = f' <a href="{path_of(m, p["slug"])}">All {len(p["deals"])} deals in {e(p["name"])}</a>'
            sub.append(f"<h4><a href=\"{path_of(m, p['slug'])}\">{e(p['name'])}</a></h4>"
                       f"<p>{n_(on)} deal{'s' if len(on) != 1 else ''} on today.{more}</p>" + kinds_table(on, HUB_ROWS))
            size += 4 + sum(min(len(g), HUB_ROWS[k]) + 1 for k, g in by_section(on).items() if g)
        other = len(todays(m["thin"].get(boro, []), today))
        secs.append((f"<h3 id={slug(boro)}><a href=\"{path_of(m, boro=boro)}\">{e(boro)}</a></h3>" + "".join(sub)
                    + (f"<p>Other {e(boro)} neighborhoods: {other} deal{'s' if other != 1 else ''} on today, <a "
                       f"href=\"{path_of(m, boro=boro)}#elsewhere\">on the {e(boro)} page</a>.</p>" if m["thin"].get(boro) else ""), size))
    items = faq("New York City", every, now)
    boros = " · ".join(f'<a href="{path_of(m, boro=b)}">{e(b)}</a>' for b in BOROUGHS
                       if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b))
    body = f"""{photo("/nyc")}<div class=paper>{cr}
<h1 id=ptitle>NYC food deals <span class=sub>{e(dayname)}, {e(today.strftime('%B %-d, %Y'))}</span></h1>
<p class=lead>{e(today_text(on_, today, "New York City"))}</p>
<p class=asof>As of {asof_html(now)}. All week: {m['deals']:,} deals at {m['venues']:,} bars and restaurants, each read on the venue's own website.</p>
{D.agent_line(ref)}
{switches(on_)}</div>
{map_block("/nyc", "New York City")}
<div class=paper>{map_tools()}
{ten_boroughs(m, on_)}
{search_link("New York City", "New York, NY", ref)}
<h2 id=bytoday>Deals on today, {e(dayname)}, by neighborhood</h2>
<p>Food first, then happy hours and drinks, each kind with its count. A few of each are shown here; each neighborhood page
lists them all, with prices, days and hours.</p>
{topic_links(m)}
<p class=links><strong>By borough:</strong> {boros}</p>
</div>
{R.strips(secs)}
<div class=paper>{D.agent_block(ref, 40.7306, -73.9866)}
{faq_html(items)}
{FOOT}
{MAP_CREDITS}</div>"""
    title = "NYC food deals today: lunch specials, food specials and happy hours on a map"
    desc = meta_desc(f"{len(on_):,} food and drink deals on today in New York City, on a map you can filter by time, price and "
                     "neighborhood.", "Prices and hours from each place's own page.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + path_of(m, p["slug"]),
            "name": f"{p['name']}, {p['borough']}"}
           for i, p in enumerate(sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"])))]
    ld = [collection_ld("/nyc", title, desc, now, "New York, NY", lst), cr_ld]
    return "/nyc", "nyc.html", title, desc, body, ld, {"body_class": "mapped"}


def pages(m: dict) -> list[tuple]:
    out = [page_hub(m)]
    out += [page_borough(m, b) for b in BOROUGHS if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b)]
    out += [page_area(m, p) for p in sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"]))]
    from . import topicpages as T
    place, on = topics_of(m)
    return out + [T.page(place, t, ds, on) for t, ds in on]


def links_html(m: dict) -> str:
    """The block the coverage page carries (devsite: inp["geo_links"])."""
    by = defaultdict(list)
    for p in sorted(m["pages"].values(), key=lambda p: p["name"].lower()):
        by[p["borough"]].append(f'<a href="{path_of(m, p["slug"])}">{e(p["name"])}</a>')
    lines = "".join(f"<li><a href=\"{path_of(m, boro=b)}\"><strong>{e(b)}</strong></a>: {', '.join(by[b])}</li>"
                    for b in BOROUGHS if by.get(b) or m["thin"].get(b))
    return (f"<h2 id=nyc>NYC food deals by neighborhood</h2><p><a href=\"/nyc\">NYC food deals today</a>: "
            f"{m['deals']} current deals at {m['venues']} restaurants and bars, read on the places' own websites.</p>"
            f"{topic_links(m)}<ul class=links>{lines}</ul>")


def llms_section(m: dict) -> str:
    rows = [f"- [NYC food deals today]({D.SITE}/nyc): food deals on today, by neighborhood"]
    from . import topicpages as T
    rows += T.llms_lines(*topics_of(m))
    rows += [f"- [{b}]({D.SITE}{path_of(m, boro=b)}): neighborhoods and all listed deals" for b in BOROUGHS
             if any(p["borough"] == b for p in m["pages"].values()) or m["thin"].get(b)]
    rows += [f"- [Food deals in {p['name']}, {p['borough']}]({D.SITE}{path_of(m, p['slug'])}): {len(p['deals'])} deals "
             f"at {p['venues']} places" for p in sorted(m["pages"].values(), key=lambda p: (BOROUGHS.index(p["borough"]), p["name"]))]
    return ("## NYC food deals (daily pages)\n\nStatic pages rebuilt every morning from the same store as the API: each "
            "deal with venue, price, days, hours, last-checked date and the venue's own page. For live answers use the "
            "API or MCP above.\n\n" + "\n".join(rows) + "\n")


def geo_inputs(m: dict, cities: dict | None = None) -> dict:
    """What devsite.write_pages takes: the pages, the home/coverage block, the llms.txt section and which pages'
    text goes into llms-full.txt (the hub, boroughs and /cities; neighbourhood and city pages are listed in
    llms.txt). cities: a citypages.collect model, whose pages (dealfinder/citypages.py) are added."""
    ps = pages(m)
    out = {"extra_pages": ps, "geo_links": links_html(m), "llms_extra": llms_section(m), "extra_files": map_files(m),
           "geo_places": [("/nyc", "New York City")],
           "extra_full": [p[0] for p in ps if p[0].count("/") == 1 or p[0][5:] in {slug(b) for b in BOROUGHS}]}
    if cities is not None:
        from . import citypages as C
        c = C.inputs(cities)
        out["extra_pages"] = ps + c["extra_pages"]
        out["extra_files"].update(c["extra_files"])
        out["geo_links"] += c["geo_links"]
        out["geo_places"] += c["geo_places"]
        made = {p[0] for p in out["extra_pages"]}
        places_ = [("/nyc", "NYC")] + [(x["path"], x["name"]) for x in cities["pages"]]
        from . import topicpages as T
        out["home_topics"] = [(t.name, [(f"{p}/{t.slug}", n) for p, n in places_ if f"{p}/{t.slug}" in made])
                              for t in T.TOPICS if t.on_home]
        from . import near
        out["extra_files"][near.DATA.lstrip("/")] = dump(near.us_doc(m, cities))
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
    out = out_dir or D.webbotauth.SITE_DIR
    shown = TT.load(out)
    con = objects.connect_ro()
    try:
        cm = C.collect(con, now)
        picks(m, con, shown)
        C.picks(cm, con, shown)
    finally:
        con.close()
    inp = D.fetch_inputs(api)
    D.REST_TAKES_REF = D.rest_takes_ref(api)
    inp.update(geo_inputs(m, cm))
    clear(out_dir or D.webbotauth.SITE_DIR)
    C.clear(out_dir or D.webbotauth.SITE_DIR)
    r = D.build(out_dir, created, api, inputs=inp, reports=reports)
    TT.save(out, shown, m["today"])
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
    b.add_argument("--offline", action="store_true", help="a trial build: the API answers come from this checkout, not the live API")
    a = ap.parse_args(argv)
    if a.cmd == "build" and a.offline:
        D.answer_ourselves()
        a.created = a.created or int(datetime.now(timezone.utc).timestamp())
    if a.cmd == "stats":
        print(json.dumps(stats(collect(_connect_ro())), indent=1))
        return 0
    try:
        r = build(a.out, a.created, a.api, a.reports)
    except D.ThinStore as ex:
        print(ex, file=sys.stderr)
        return D.THIN_EXIT
    print(f"wrote {r['dir']}: {len(r['files'])} files; NYC pages {r['geo']['pages']} "
          f"({r['geo']['neighbourhoods']} neighbourhoods), {r['geo']['deals']} deals at {r['geo']['venues']} venues; "
          f"city pages {r['cities']['pages']} of {r['cities']['areas']} onboarded cities")
    return 0


if __name__ == "__main__":
    sys.exit(main())
