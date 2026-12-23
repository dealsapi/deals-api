"""City pages on dealsapi.dev: "<city> food deals today", food first (geopages.SECTIONS), for every onboarded US city that clears the
bar below, and a /cities index. Static, rebuilt with the NYC pages every morning (dealfinder/geopages.py builds both).

  .venv/bin/python -m dealfinder.citypages stats     # which cities clear the bar, from the store alone (no network)

Paths: /<state>/<city> (two-letter state code, lower case: /ca/san-diego, /tx/austin), and /cities. A city whose own
neighborhood boundaries are on file (data/seed/*_areas.json, keyed by Census place: San Diego today) also gets
/<state>/<city>/<neighborhood> for each with geopages.MIN_VENUES places, and any city read widely enough gets the topic
pages of dealfinder/topicpages.py. New York City has
its own hub (/nyc, its boroughs and neighbourhoods), so it gets no city page; /cities links to /nyc.

Rows: the same rules as the NYC pages (geopages.collect), plus freshness and the menu-price split. A deal is listed
when the ask path serves it (`objects.serving`), it is a venue's own deal (not a chain-wide offer), it is redeemed at
the venue, one of its sources is the venue's own website (that link is shown), its page was read in the last
FRESH_DAYS days, and it is a deal rather than a plain menu price (`menu_prices.kind_of`). A venue is in a city when
the onboarding boundary covers it (`onboard.Area.covers`, the same test the coverage report uses). Branches of a
national chain are labelled "chain"; chain-wide offers (scope brand) are not listed, because they would be the same
rows on every city page.

The bar (BAR; docs/DECISIONS.md "City pages and the For AI assistants block"): a city gets a page only with at least
MIN_VENUES venues and MIN_DEALS deals that pass the rules above, and MIN_TODAY of those deals on today. Thinner
cities get no page (they stay on /coverage); a page is never padded with other places' rows, chain-wide offers or
menu prices. The bar is on the whole week's rows plus a today floor, so a page does not come and go by weekday.
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import devsite as D
from . import geopages as G
from . import receipt as R
from . import todayten as TT
from .atlas import conditions as _conditions
from . import topicpages as T

# The ten cities (2026-12-22, owner: "keep it to 10 big cities for now", chosen by how likely people there are to use AI
# assistants). THE one list: these pages carry Today's 10 and their own ref tag (city_ref; dealfinder/channels.json).
# Every other city keeps the pages it has, without the ten. New York's ten are per borough (geopages.picks).
BIG = ("/ca/san-francisco", "/ca/oakland", "/ca/san-jose", "/nyc", "/ca/los-angeles", "/il/chicago", "/fl/miami",
       "/ca/san-diego", "/az/phoenix", "/az/tucson")
# pages with the map. It needs nothing but our rows; site/worker.js lets the same paths run its script (tests compare)
MAPS = ("/nyc", "/ca/san-francisco", "/ca/san-diego", "/ma/boston")
OTHER_CITY_PAGES = True  # the switch for every other city's page: False stops building them
MIN_VENUES = 15          # venues with a listed deal (above the NYC neighbourhood floor, geopages.MIN_VENUES = 10)
MIN_DEALS = 30           # listed deals, any day of the week
MIN_TODAY = 10          # of those, on today in the city's own time zone
FRESH_DAYS = 7           # a row's page read within this many days
GROUP_CAP = {"lunch": 50, "food": 80, "happy-hours": 60, "drinks": 30, "other-days": 60}   # rows a section shows; the
#                        rest are counted (page size: see docs/DECISIONS.md)
FLOOR_CITIES = 5         # fewer cities clearing the bar than this: the store looks wrong; refuse to build
NYC_KEY = "census:3651000"
BAR = {"min_venues": MIN_VENUES, "min_deals": MIN_DEALS, "min_today": MIN_TODAY, "fresh_days": FRESH_DAYS}
STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico"}
e = D.e


def city_ref(path: str) -> str:
    """The ref tag of a city page's search link: its own for the ten cities (/nyc keeps site-hub)."""
    return "site-hub" if path == "/nyc" else "site-" + path.rsplit("/", 1)[1] if path in BIG else "site-city"


# ---- places ---------------------------------------------------------------------------------------------------------

_CALLED = {"Urban Honolulu": "Honolulu", "Nashville-Davidson": "Nashville", "San Buenaventura (Ventura)": "Ventura",
           "Macon-Bibb County": "Macon"}


def city_name(full: str) -> tuple[str, str]:
    """The name people use, and the state: ("San Diego", "CA") from "San Diego, CA"; "Urban Honolulu CDP, HI" ->
    ("Honolulu", "HI"); "Athens-Clarke County unified government (balance), GA" -> ("Athens", "GA")."""
    name, _, st = full.rpartition(",")
    name = re.sub(r"\s+CDP$", "", name.strip())
    name = re.sub(r"\s*\(balance\)$", "", name)
    name = re.sub(r"[-/][\w .]+ County (unified|metro|metropolitan|consolidated) government$", "", name)
    name = re.sub(r"\s+(unified|metro|metropolitan|consolidated) government$", "", name)
    return _CALLED.get(name, name).strip(), st.strip().upper()


def path_of(state: str, slug_: str) -> str:
    return f"/{state.lower()}/{slug_}"


def onboarded_areas(con: sqlite3.Connection) -> list[dict]:
    """The onboarded Census-place areas (atlas.national.onboarded), but New York City, with their boundary."""
    from .atlas import national, onboard as O
    ok = national.onboarded(con)
    out = []
    for r in con.execute("SELECT area_key, name, tiles FROM onboarded_area WHERE area_key LIKE 'census:%' "
                         "ORDER BY area_key"):
        key, full, tiles = r[0], r[1], r[2]
        if key not in ok or key == NYC_KEY:
            continue
        try:
            area = O.resolve(key, fetch=False)
        except FileNotFoundError as ex:       # the Census place file: without it half the cities would silently vanish
            raise RuntimeError(f"cannot place {full}: {ex}") from ex
        except (ValueError, OSError):
            continue
        name, st = city_name(area.name or full)
        if st not in STATE_NAMES:
            continue
        out.append({"key": key, "name": name, "state": st, "slug": G.slug(name), "area": area,
                    "tiles": json.loads(tiles or "[]") or area.tiles()})
    return out


def city_areas(key: str) -> list[dict]:
    """The city's own neighborhood boundaries (data/seed/*_areas.json with this Census place), or []."""
    for path in sorted(glob.glob(os.path.join(os.path.dirname(G.SEED), "*_areas.json"))):
        with open(path) as f:
            doc = json.load(f)
        if doc.get("place") == key:
            return [{**a, "boxes": G.boxes(a["rings"])} for a in doc["areas"]]
    return []


# ---- collect --------------------------------------------------------------------------------------------------------

def _tz(lat: float, lon: float) -> ZoneInfo:
    from .atlas import venues as V
    try:
        return ZoneInfo(V.tz_of(lat, lon))
    except Exception:
        return ZoneInfo("America/New_York")


def _zone_label(tz: ZoneInfo) -> str:
    """"Pacific" for America/Los_Angeles; the city part of the zone name otherwise."""
    return {"America/Los_Angeles": "Pacific", "America/Denver": "Mountain", "America/Phoenix": "Arizona",
            "America/Chicago": "Central", "America/New_York": "Eastern", "America/Anchorage": "Alaska",
            "Pacific/Honolulu": "Hawaii"}.get(str(tz), str(tz).split("/")[-1].replace("_", " ") + " local")


def collect(con: sqlite3.Connection, now: datetime | None = None, areas: list[dict] | None = None,
            serving=None, menu_kind=None, chain_of=None) -> dict:
    """Every city's listed deals and which cities clear the bar. Reads only. serving / menu_kind / chain_of are for
    tests: {deal_id: {"served": bool}}, deal_id -> kind or None, brand_key -> is a national chain."""
    now = now or datetime.now(timezone.utc)
    areas = areas if areas is not None else onboarded_areas(con)
    con.row_factory = sqlite3.Row
    since = (now - timedelta(days=FRESH_DAYS)).astimezone(timezone.utc).isoformat(timespec="seconds")
    from .atlas import venues as V
    T = V.TILE_DEG
    by_tile: dict = defaultdict(list)
    for i, a in enumerate(areas):
        for t in a["tiles"]:
            by_tile[t].append(i)
    rows = [dict(r) for r in con.execute(
        "SELECT d.deal_id, d.venue_id, d.title, d.summary, d.items, d.deal_type, d.days, d.start_time, d.end_time, "
        "d.valid_from, d.valid_to, d.channel, d.price, d.savings_abs, d.savings_pct, d.last_checked, "
        "v.name AS venue_name, v.addr, v.lat, v.lon, v.amenity, v.website, v.brand_key "
        "FROM deals d JOIN venues v ON v.venue_id = d.venue_id "
        "WHERE d.status = 'active' AND d.scope = 'venue' AND d.last_checked >= ?", (since,))]
    placed = []
    for r in G.one_place(con, [r for r in rows if (r.get("channel") or "any") not in G.OFF_PREMISES and
                               r["lat"] is not None]):
        t = f"{math.floor(r['lat'] / T)}_{math.floor(r['lon'] / T)}"
        hit = [i for i in by_tile.get(t, ()) if areas[i]["area"].covers(r["lat"], r["lon"])]
        if hit:
            r["cities"] = hit
            placed.append(r)
    ev: dict = defaultdict(list)
    cond: dict = defaultdict(list)
    ids = [r["deal_id"] for r in placed]
    for i in range(0, len(ids), 800):
        chunk = ids[i:i + 800]
        qs = ",".join("?" * len(chunk))
        for x in con.execute(f"SELECT deal_id, url, kind, page_confirmed, checked_at FROM evidence WHERE deal_id IN "
                             f"({qs}) AND kind = 'venue_site'", chunk):
            ev[x["deal_id"]].append(dict(x))
    placed = [r for r in placed if any(str(x["url"]).startswith(("https://", "http://")) for x in ev[r["deal_id"]])]
    placed = G._served(placed, serving, menu_kind)
    if chain_of is None:
        from .atlas import onboard as O
        chain_of = O._national
    ids = [r["deal_id"] for r in placed]
    who = _conditions.groups_only(con, ids)
    for i in range(0, len(ids), 800):
        chunk = ids[i:i + 800]
        qs = ",".join("?" * len(chunk))
        for c in con.execute(f"SELECT deal_id, kind, text FROM deal_condition WHERE deal_id IN ({qs}) ORDER BY ord",
                             chunk):
            if c["kind"] in G.CONDITION_KINDS and c["text"]:
                cond[c["deal_id"]].append(c["text"])
    per: dict = defaultdict(list)
    chains: dict = {}
    for r in placed:
        srcs = sorted((x for x in ev[r["deal_id"]] if str(x["url"]).startswith(("https://", "http://"))),
                      key=lambda x: (-(x["page_confirmed"] or 0), x["url"]))
        days = G._json(r.get("days"))
        bk = r.get("brand_key")
        if bk and bk not in chains:
            chains[bk] = bool(chain_of(bk))
        cities = r.pop("cities")
        r.update(items=G._json(r.get("items")) or [], days=days if isinstance(days, list) else None,
                 source=srcs[0]["url"], checked=(r.get("last_checked") or "")[:10],
                 conditions=list(dict.fromkeys([*who.get(r["deal_id"], []), *(cond.get(r["deal_id"]) or [])]))[:2], chain=bool(bk and chains[bk]))
        for i in cities:
            per[i].append(r)
    return model(areas, per, now)


def model(areas: list[dict], per: dict, now: datetime) -> dict:
    """Each city with its rows, its local time and whether it clears the bar."""
    by_path: dict = {}
    for i, a in enumerate(areas):
        # copied: a row near a border is in two cities, and each marks it with its own neighborhood (place_areas)
        ds = [dict(d) for d in G.dedupe(G.listable(per.get(i) or [], now.date()))]
        if not ds:
            continue
        lat = sum(d["lat"] for d in ds) / len(ds)
        lon = sum(d["lon"] for d in ds) / len(ds)
        tz = _tz(lat, lon)
        local = now.astimezone(tz)
        today = G.todays(ds, local.date())
        venues = {d["venue_id"] for d in ds}
        path = path_of(a["state"], a["slug"])
        ok = (len(venues) >= MIN_VENUES and len(ds) >= MIN_DEALS and len(today) >= MIN_TODAY) or (
            path in BIG and bool(today))         # the ten are the owner's choice: a thin one says how few it has
        c = {"key": a["key"], "name": a["name"], "state": a["state"], "slug": a["slug"],
             "path": path, "deals": ds, "today": today, "venues": len(venues),
             "lat": round(lat, 4), "lon": round(lon, 4), "tz": tz, "zone": _zone_label(tz), "now": local, "ok": ok}
        c["areas"] = place_areas(c) if ok else []
        # two Census places with one everyday name in one state (Louisville, KY: the city and the metro government's
        # balance): one page, the one with more rows
        old = by_path.get(c["path"])
        if old is None or (len(ds), c["key"]) > (len(old["deals"]), old["key"]):
            by_path[c["path"]] = c
    cities = sorted(by_path.values(), key=lambda c: c["path"])
    return {"now": now, "cities": cities, "areas": len(areas),
            "pages": [c for c in cities if c["ok"] and (OTHER_CITY_PAGES or c["path"] in BIG)]}


def place_areas(c: dict) -> list[dict]:
    """Marks each of the city's deals with its neighborhood (place_area: name, page path or None) and returns the
    neighborhoods with a page: geopages.MIN_VENUES places or more, the NYC floor."""
    shapes = city_areas(c["key"])
    by: dict = defaultdict(list)
    for d in c["deals"]:
        a = G.area_of(d["lat"], d["lon"], shapes)
        by[a["name"] if a else None].append(d)
    out = []
    for name, ds in sorted(by.items(), key=lambda kv: kv[0] or ""):
        path = None
        if name and len({d["venue_id"] for d in ds}) >= G.MIN_VENUES:
            path = f"{c['path']}/{G.slug(name)}"
            out.append({"name": name, "path": path, "deals": ds, "lat": sum(d["lat"] for d in ds) / len(ds),
                        "lon": sum(d["lon"] for d in ds) / len(ds)})
        for d in ds:
            d["place_area"] = (name if path else f"Elsewhere in {c['name']}" if shapes else c["name"], path)
    return out


def topic_place(c: dict) -> dict:
    """The city as topicpages takes a place."""
    return {"name": c["name"], "path": c["path"], "deals": c["deals"], "listed": len(c["deals"]), "now": c["now"],
            "zone": c["zone"], "locality": c["name"], "region": c["state"], "trail": _trail(c), "first": c.get("first")}


def _trail(c: dict) -> list[tuple[str, str]]:
    return [("/", "Home"), ("/cities", "Cities"), (c["path"], f"{c['name']}, {c['state']}")]


# ---- grouping -------------------------------------------------------------------------------------------------------

def _by_start(d: dict) -> tuple:
    return (G._start_key(d), d["venue_name"].lower(), d["title"])


# ---- pages ----------------------------------------------------------------------------------------------------------

def page_city(c: dict, others: list[dict], topics: str = "") -> tuple:
    """topics: the links to the city's topic pages (topicpages.links_html)."""
    local = c["now"]
    today = local.date()
    dayname = G.DAY_NAMES[today.weekday()]
    full = f"{c['name']}, {c['state']}"
    ds, on = c["deals"], c["today"]
    groups = G.by_section(on)
    rest = [d for d in ds if not G.on_day(d, today)]
    rest_by = G.by_section(rest)
    n_chain = sum(1 for d in ds if d.get("chain"))
    secs, shown_all, jump = [], [], []
    for gid, label in G.SECTIONS:
        g = groups[gid]
        if not g:
            continue
        shown = sorted(g, key=_by_start)[:GROUP_CAP[gid]]
        shown_all += shown
        jump.append((gid, label, g))
        more = (f"<p>{G.n_(sorted(g, key=_by_start)[len(shown):])} more, with later start times, are not shown here.</p>" if len(shown) < len(g) else "")
        secs.append((f"<section {G.shares(g)}><h2 id={gid}>{e(label)} today in {e(c['name'])}</h2>"
                     + G.deal_table(shown, today, key=_by_start, mark=False) + more + "</section>", len(shown)))
    rest_shown = [d for k, _ in G.SECTIONS for d in sorted(rest_by[k], key=lambda x: (min(x["days"] or [0]),) + _by_start(x))]
    rest_shown = rest_shown[:GROUP_CAP["other-days"]]
    if rest:
        jump.append(("other-days", "Other days", rest))
        more = f"<p>{G.n_([d for d in rest if d not in rest_shown])} more are not shown here.</p>" if len(rest_shown) < len(rest) else ""
        secs.append((f"<h2 id=other-days>Other days this week in {e(c['name'])}</h2><p>{len(rest)} listed deals do "
                    f"not run on {dayname}s.</p>" + G.deal_table(rest_shown, today, key=lambda x: 0, mark=False) + more, len(rest_shown)))
    cr, cr_ld = G.crumbs(_trail(c))
    near = G.nearest([o for o in others if o["path"] != c["path"]], c["lat"], c["lon"])
    chain_line = (f" {n_chain} of the {len(ds)} are at branches of national chains, marked \"chain\"." if n_chain else "")
    hoods = ("<p class=jump><strong>By neighborhood:</strong> " + " ".join(
        f'<a href="{a["path"]}">{e(a["name"])}</a>' for a in sorted(c["areas"], key=lambda a: -len(a["deals"]))) + "</p>"
        if c["areas"] else "")
    what, ref = G.kinds_text(ds), city_ref(c["path"])
    mapped = c["path"] in MAPS
    body = f"""<div class=paper>{cr}
<h1>{e(full)} food deals today</h1>
<p class=lead>{e(G.today_text(on, today, c['name']))} They come from {len(ds)} deals at
{c['venues']} restaurants and bars, each read on the place's own website in the last {FRESH_DAYS} days.{chain_line}</p>
<p class=asof>As of {G.asof_html(local, c['zone'])}. Sorted by start time.</p>
{D.agent_line("site-city")}
{G.switches(on)}</div>
{G.map_block(c["path"], c["name"]) if mapped else ""}
<div class=paper>{G.ten_html(c.get("ten"), on, today, c["name"])}
{G.search_link(c["name"], full, ref) if c["path"] in BIG else ""}
{topics}
{hoods}
{G.jump_html(jump)}
{R.key()}</div>
{R.strips(secs)}
<div class=paper>{D.agent_block("site-city", c["lat"], c["lon"])}
{G.faq_html(G.faq(c["name"], ds, local, c["zone"]))}
<h2>Nearby cities</h2>
<p class=links>{" · ".join(f'<a href="{o["path"]}">{e(o["name"])}, {e(o["state"])}</a>' for o in near)} ·
<a href="/cities">All cities</a></p>
{G.FOOT}</div>"""
    title = f"{full} food deals today: {what}"
    desc = (f"{G.count_text(on)} on today in {full}, with prices and hours, each linked to the place's own page. "
            f"Updated {local.strftime('%b %-d, %Y')}.")
    ld = [G.collection_ld(c["path"], title, desc, local, full,
                          G.venues_ld(shown_all or rest_shown, c["path"], locality=c["name"], region=c["state"])), cr_ld]
    return (c["path"], c["path"].lstrip("/") + ".html", title, desc, body, ld,
            {"body_class": "mapped" if mapped else ""})


def map_data(c: dict) -> dict:
    """/<state>/<city>/deals.json: geopages.map_data's schema for a city with a map. Its areas are the city's own
    neighborhoods where their boundaries are on file, else one, the city."""
    groups: dict = {}
    for d in c["deals"]:
        name, path = d.get("place_area") or (c["name"], None)
        d["map_area"] = groups.setdefault(name, (len(groups), [name, 0, (path or "").rsplit("/", 1)[-1]]))[0]
    return G.map_doc(c["deals"], lambda d: d["map_area"], [a for _, a in groups.values()], [c["name"]], c["now"], c["path"],
                     c["name"], str(c["tz"]))


def picks(m: dict, con, state: dict) -> None:
    """Today's 10 of each of the ten cities, and the first sentence of the topic pages that have one."""
    for c in m["pages"]:
        if c["path"] in T.TEST_CITIES:
            place = topic_place(c)
            c["first"] = T.best_today(place, T.live(place), con)
        if c["path"] in BIG:
            areas = {(d.get("place_area") or ("",))[0] for d in c["today"]}
            c["ten"] = G.ten_of(con, c["path"], c["today"], c["now"], state, lambda d: (d.get("place_area") or ("",))[0],
                                "its neighborhoods" if len(areas) > 1 else "")


def page_area(c: dict, a: dict, topics: str = "") -> tuple:
    near = G.nearest([q for q in c["areas"] if q["path"] != a["path"]], a["lat"], a["lon"])
    return G.area_page(
        a["path"], a["name"], c["name"], a["deals"], c["now"], trail=_trail(c), zone=c["zone"], locality=c["name"],
        region=c["state"], ref="site-neighbourhood", links=topics,
        near="".join(f'<a href="{q["path"]}">{e(q["name"])}</a> · ' for q in near)
        + f'<a href="{c["path"]}">All of {e(c["name"])}</a>')


def page_index(m: dict) -> tuple:
    now = m["now"]
    by_state: dict = defaultdict(list)
    for c in m["pages"]:
        by_state[c["state"]].append(c)
    rows = []
    for st in sorted(by_state, key=lambda s: STATE_NAMES[s]):
        links = ", ".join(f'<a href="{c["path"]}">{e(c["name"])}</a> ({len(c["today"])} today)'
                          for c in sorted(by_state[st], key=lambda c: c["name"].lower()))
        if st == "NY":
            links = '<a href="/nyc">New York City</a> (by neighborhood), ' + links
        rows.append(f"<li><strong>{e(STATE_NAMES[st])}</strong>: {links}</li>")
    if "NY" not in by_state:
        rows.append('<li><strong>New York</strong>: <a href="/nyc">New York City</a> (by neighborhood)</li>')
        rows.sort(key=lambda r: re.sub(r"<[^>]+>", "", r))
    cr, cr_ld = G.crumbs([("/", "Home"), ("/cities", "Cities")])
    body = f"""<div class=paper>{cr}
<h1>Food deals by city</h1>
<p class=lead>{len(m['pages'])} US cities have a page of today's lunch specials, food specials and happy hours, plus New
York City by neighborhood. Each page lists only deals read on the venue's own website in the last {FRESH_DAYS} days.</p>
<p>A city gets a page when it has at least {MIN_VENUES} bars and restaurants with a listed deal, {MIN_DEALS} listed
deals, and {MIN_TODAY} of them on today, or when it is one of the {len(BIG)} we lead with. The API answers for the other
<a href="/coverage">cities we have read</a> too.</p>
<p>Built {e(now.strftime('%B %-d, %Y'))}.</p>
{D.agent_line("site-cities")}</div>
<div class=strips><div class=strip><h2 id=by-state>By state</h2>
<ul class=links>{''.join(rows)}</ul></div></div>
<div class=paper>{D.agent_block("site-cities", 32.7157, -117.1611)}</div>"""
    title = f"Food deals today in {len(m['pages'])} US cities: lunch specials and happy hours"
    desc = (f"Today's lunch specials, food specials and happy hours in {len(m['pages'])} US cities, read on the venues' own "
            f"websites and rebuilt every morning.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + c["path"], "name": f"{c['name']}, {c['state']}"}
           for i, c in enumerate(sorted(m["pages"], key=lambda c: (c["state"], c["name"])))]
    ld = [G.collection_ld("/cities", title, desc, now, "United States", lst), cr_ld]
    return "/cities", "cities.html", title, desc, body, ld


def pages(m: dict) -> list[tuple]:
    out = [page_index(m)]
    for c in sorted(m["pages"], key=lambda c: c["path"]):
        place = topic_place(c)
        on = T.live(place)
        links = T.links_html(place, on)
        out.append(page_city(c, m["pages"], links))
        out += [page_area(c, a, links) for a in c["areas"]] + [T.page(place, t, ds, on) for t, ds in on]
    return out


def llms_section(m: dict) -> str:
    rows = [f"- [Food deals by city]({D.SITE}/cities): every city page, by state"]
    for c in sorted(m["pages"], key=lambda c: c["path"]):
        rows.append(f"- [Food deals in {c['name']}, {c['state']} today]({D.SITE}{c['path']}): {len(c['deals'])} deals at "
                    f"{c['venues']} places")
        rows += [f"- [Food deals in {a['name']}, {c['name']}]({D.SITE}{a['path']}): {len(a['deals'])} deals" for a in c["areas"]]
        place = topic_place(c)
        rows += T.llms_lines(place, T.live(place))
    return ("## US city food deals (daily pages)\n\nOne page per city that clears the bar on /cities, rebuilt every "
            "morning from the same store as the API. For another place or time ask the API or MCP above.\n\n"
            + "\n".join(rows) + "\n")


def links_html(m: dict) -> str:
    return (f"<p><a href=\"/cities\">Food deals by city</a>: today's deals in {len(m['pages'])} more US "
            f"cities, rebuilt every morning.</p>")


def inputs(m: dict) -> dict:
    """What geopages.geo_inputs merges in: the pages, a line for the home and coverage pages, the llms.txt section."""
    if len(m["pages"]) < FLOOR_CITIES:
        raise RuntimeError(f"only {len(m['pages'])} cities clear the bar (floor {FLOOR_CITIES}): the store looks "
                           "wrong; not building")
    files = {c["path"].lstrip("/") + "/deals.json": G.dump(map_data(c)) for c in m["pages"] if c["path"] in MAPS}
    return {"extra_pages": pages(m), "extra_files": files, "geo_links": links_html(m), "llms_extra": llms_section(m),
            "geo_places": [(c["path"], c["name"]) for p in BIG for c in m["pages"] if c["path"] == p]}


def stats(m: dict) -> dict:
    return {"bar": BAR, "areas": m["areas"], "cities_with_rows": len(m["cities"]), "pages": len(m["pages"]),
            "largest": sorted(((c["path"], len(c["deals"]), len(c["today"])) for c in m["pages"]),
                              key=lambda x: -x[1])[:5],
            "near_miss": sorted(((c["path"], c["venues"], len(c["deals"]), len(c["today"])) for c in m["cities"]
                                 if not c["ok"]), key=lambda x: -x[2])[:10]}


def clear(out_dir: str) -> None:
    """Drop the previous build's city pages (state folders and /cities), so a city that fell under the bar is not
    left online with old rows."""
    import os
    import shutil
    for st in STATE_NAMES:
        shutil.rmtree(os.path.join(out_dir, st.lower()), ignore_errors=True)
    try:
        os.remove(os.path.join(out_dir, "cities.html"))
    except FileNotFoundError:
        pass


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m dealfinder.citypages", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats", help="which cities clear the bar (store only, no network, writes nothing)")
    ap.parse_args(argv)
    from .atlas import objects
    con = objects.connect_ro()
    try:
        print(json.dumps(stats(collect(con)), indent=1, default=str))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
