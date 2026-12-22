"""City pages on dealsapi.dev: "happy hours and deals in <city> today" for every onboarded US city that clears the
bar below, and a /cities index. Static, rebuilt with the NYC pages every morning (dealfinder/geopages.py builds both).

  .venv/bin/python -m dealfinder.citypages stats     # which cities clear the bar, from the store alone (no network)

Paths: /<state>/<city> (two-letter state code, lower case: /ca/san-diego, /tx/austin), and /cities. New York City has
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

import json
import math
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import devsite as D
from . import geopages as G

MIN_VENUES = 15          # venues with a listed deal (above the NYC neighbourhood floor, geopages.MIN_VENUES = 10)
MIN_DEALS = 30           # listed deals, any day of the week
MIN_TODAY = 10          # of those, on today in the city's own time zone
FRESH_DAYS = 7           # a row's page read within this many days
GROUP_CAP = {"happy-hours": 100, "lunch": 40, "dinner": 40, "all-day": 40, "other-days": 40}   # rows a section shows;
#                        the rest are counted and left to the API (page size: see docs/DECISIONS.md)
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
_LUNCH = re.compile(r"\blunch(es)?\b", re.I)
_DINNER = re.compile(r"\b(dinner|supper|late[- ]night|after[- ]?dark)\b", re.I)
e = D.e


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
    for r in rows:
        if (r.get("channel") or "any") in G.OFF_PREMISES or r["lat"] is None:
            continue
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
    ids = [r["deal_id"] for r in placed]
    if serving is None:
        from .atlas import objects
        serving = objects.serving(con, ids)
    placed = [r for r in placed if (serving.get(r["deal_id"]) or {}).get("served")]
    if menu_kind is None:
        from .atlas import menu_prices
        menu_kind = lambda did: menu_prices.kind_of(con, did)   # noqa: E731
    placed = [r for r in placed if not menu_kind(r["deal_id"])]
    if chain_of is None:
        from .atlas import onboard as O
        chain_of = O._national
    ids = [r["deal_id"] for r in placed]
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
                 conditions=list(dict.fromkeys(cond.get(r["deal_id"]) or []))[:2], chain=bool(bk and chains[bk]))
        for i in cities:
            per[i].append(r)
    return model(areas, per, now)


def model(areas: list[dict], per: dict, now: datetime) -> dict:
    """Each city with its rows, its local time and whether it clears the bar."""
    by_path: dict = {}
    for i, a in enumerate(areas):
        ds = G.dedupe(per.get(i) or [])
        if not ds:
            continue
        lat = sum(d["lat"] for d in ds) / len(ds)
        lon = sum(d["lon"] for d in ds) / len(ds)
        tz = _tz(lat, lon)
        local = now.astimezone(tz)
        today = [d for d in ds if G.on_day(d, local.date())]
        venues = {d["venue_id"] for d in ds}
        ok = len(venues) >= MIN_VENUES and len(ds) >= MIN_DEALS and len(today) >= MIN_TODAY
        c = {"key": a["key"], "name": a["name"], "state": a["state"], "slug": a["slug"],
             "path": path_of(a["state"], a["slug"]), "deals": ds, "today": today, "venues": len(venues),
             "lat": round(lat, 4), "lon": round(lon, 4), "tz": tz, "zone": _zone_label(tz), "now": local, "ok": ok}
        # two Census places with one everyday name in one state (Louisville, KY: the city and the metro government's
        # balance): one page, the one with more rows
        old = by_path.get(c["path"])
        if old is None or (len(ds), c["key"]) > (len(old["deals"]), old["key"]):
            by_path[c["path"]] = c
    cities = sorted(by_path.values(), key=lambda c: c["path"])
    return {"now": now, "cities": cities, "pages": [c for c in cities if c["ok"]], "areas": len(areas)}


# ---- grouping -------------------------------------------------------------------------------------------------------

GROUPS = (("happy-hours", "Happy hours today"), ("lunch", "Lunch deals today"),
          ("dinner", "Dinner and late-night deals today"), ("all-day", "All-day and other deals today"))


def group_of(d: dict) -> str:
    """Which of today's sections a deal goes in: its own words first (happy hour, lunch, dinner), then its hours."""
    words = f"{d.get('title') or ''} {d.get('summary') or ''}"
    if G.is_happy_hour(d):
        return "happy-hours"
    if _LUNCH.search(words):
        return "lunch"
    if _DINNER.search(words):
        return "dinner"
    s, t = d.get("start_time") or "", d.get("end_time") or ""
    if s and "10:00" <= s < "15:00" and (not t or t <= "16:30"):
        return "lunch"
    if s and (s >= "16:00" or s < "04:00"):
        return "dinner"
    return "all-day"


def deal_table(ds: list[dict], today) -> str:
    """geopages.deal_table with a "chain" label on branches of national chains, sorted by start time."""
    rows = []
    for d in sorted(ds, key=lambda x: (G._start_key(x), x["venue_name"].lower(), x["title"])):
        cond = "".join(f"<br><small>{e(c)}</small>" for c in d["conditions"])
        chain = " <small class=tag>chain</small>" if d.get("chain") else ""
        until = f"<br><small>until {e(d['valid_to'])}</small>" if d.get("valid_to") else ""
        rows.append(f"<tr><td><strong>{e(d['venue_name'])}</strong>{chain}"
                    + (f"<br><small>{e(d['addr'])}</small>" if d.get("addr") else "") + "</td>"
                    f"<td data-l=Deal>{e(d['title'])}{cond}</td><td data-l=Price>{e(G.price_text(d))}</td>"
                    f"<td data-l=Hours>{e(G.hours_text(d['start_time'], d['end_time']))}</td>"
                    f"<td data-l=Days>{e(G.days_text(d['days']))}{until}</td>"
                    f"<td data-l=\"Last checked\">{e(d['checked'])}</td><td data-l=\"Venue's page\"><a "
                    f"href=\"{e(d['source'])}\">{e(G._host(d['source']))}</a></td></tr>")
    head = ("<tr><th>Venue</th><th>Deal</th><th>Price</th><th>Hours</th><th>Days</th><th>Last checked</th>"
            "<th>Venue's page</th></tr>")
    return f"<table class=stack><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


# ---- pages ----------------------------------------------------------------------------------------------------------

def page_city(c: dict, others: list[dict]) -> tuple:
    now, local = c["now"], c["now"]
    today = local.date()
    dayname = G.DAY_NAMES[today.weekday()]
    full = f"{c['name']}, {c['state']}"
    ds, on = c["deals"], c["today"]
    groups: dict = defaultdict(list)
    for d in on:
        groups[group_of(d)].append(d)
    rest = [d for d in ds if not G.on_day(d, today)]
    n_hh = len(groups["happy-hours"])
    n_chain = sum(1 for d in ds if d.get("chain"))
    secs, shown_all = [], []
    for gid, label in GROUPS:
        g = groups.get(gid) or []
        if not g:
            continue
        shown = sorted(g, key=lambda x: (G._start_key(x), x["venue_name"].lower()))[:GROUP_CAP[gid]]
        shown_all += shown
        more = (f"<p>{len(g) - len(shown)} more not shown here, latest start times last; ask the API for them.</p>"
                if len(shown) < len(g) else "")
        secs.append(f"<h2 id={gid}>{e(label)} in {e(c['name'])}</h2>" + deal_table(shown, today) + more)
        if len(secs) == 1:          # after the happy hours (or, with none on today, after the first section)
            secs[0] += "\n" + D.agent_block("site-city", c["lat"], c["lon"])
    rest_shown = sorted(rest, key=lambda x: (x["venue_name"].lower(), G._start_key(x)))[:GROUP_CAP["other-days"]]
    rest_html = ""
    if rest:
        rest_html = (f"<h2 id=other-days>Other days this week in {e(c['name'])}</h2><p>{len(rest)} listed deals do "
                     f"not run on {dayname}s.</p>" + deal_table(rest_shown, today)
                     + (f"<p>{len(rest) - len(rest_shown)} more not shown here; ask the API for them.</p>"
                        if len(rest_shown) < len(rest) else ""))
    cr, cr_ld = G.crumbs([("/", "Home"), ("/cities", "Cities"), (c["path"], full)])
    items = [(q, a if not q.startswith("What deals are on in") else
              f"{len(on)} of the {len(ds)} deals listed here run on {dayname}s, at {len({d['venue_id'] for d in on})} "
              f"places; they are in the sections above, by start time. Each one links to the venue's "
              f"own page.") for q, a in G.faq(c["name"], ds, now, c["zone"])]
    near = sorted((o for o in others if o["path"] != c["path"]),
                  key=lambda o: (o["lat"] - c["lat"]) ** 2 + ((o["lon"] - c["lon"]) * math.cos(math.radians(c["lat"]))) ** 2)[:8]
    chain_line = (f" {n_chain} of the {len(ds)} are at branches of national chains, marked \"chain\"." if n_chain else "")
    body = f"""{cr}
<h1>Happy hours and deals in {e(full)} today</h1>
<p class=lead>{len(on)} deals on today, {dayname}, in {e(c['name'])}: {n_hh} happy hour{'s' if n_hh != 1 else ''}
and {len(on) - n_hh} other food and drink specials. They come from {len(ds)} deals at {c['venues']} bars and
restaurants, each read on the venue's own website in the last {FRESH_DAYS} days.{chain_line}</p>
<p>As of {G.asof_html(local, c['zone'])}. Rebuilt every morning; each row says when we last found it on the venue's
page. Sorted by start time.</p>
{D.agent_line("site-city")}
{"".join(secs)}
{rest_html}
{G.faq_html(items)}
<h2>Nearby cities</h2>
<p>{" · ".join(f'<a href="{o["path"]}">{e(o["name"])}, {e(o["state"])}</a>' for o in near)} ·
<a href="/cities">All cities</a></p>
{D.recall_note()}
{G.FOOT}"""
    title = f"Happy hours and deals in {full} today ({dayname}): {len(on)} on — Deals API"
    desc = (f"{len(on)} happy hours and food and drink deals on today in {full}, from {len(ds)} deals at "
            f"{c['venues']} bars and restaurants, each linked to the venue's own page. Updated "
            f"{local.strftime('%b %-d, %Y')}.")
    ld = [G.collection_ld(c["path"], title, desc, local, full,
                          G.venues_ld(shown_all or rest_shown, c["path"], locality=c["name"], region=c["state"])),
          cr_ld, G.faq_ld(items)]
    return c["path"], c["path"].lstrip("/") + ".html", title, desc, body, ld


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
            links = '<a href="/nyc">New York City</a> (by neighbourhood), ' + links
        rows.append(f"<li><strong>{e(STATE_NAMES[st])}</strong>: {links}</li>")
    if "NY" not in by_state:
        rows.append('<li><strong>New York</strong>: <a href="/nyc">New York City</a> (by neighbourhood)</li>')
        rows.sort(key=lambda r: re.sub(r"<[^>]+>", "", r))
    cr, cr_ld = G.crumbs([("/", "Home"), ("/cities", "Cities")])
    body = f"""{cr}
<h1>Happy hours and deals by city</h1>
<p class=lead>{len(m['pages'])} US cities have a page of today's happy hours and deals, plus New York City by
neighbourhood. Each page lists only deals read on the venue's own website in the last {FRESH_DAYS} days.</p>
<p>A city gets a page when it has at least {MIN_VENUES} bars and restaurants with a listed deal, {MIN_DEALS} listed
deals, and {MIN_TODAY} of them on today. The other cities we have read do not clear that yet; they are on
<a href="/coverage">coverage</a>, and the API answers there too, saying where its coverage is partial.</p>
<p>Built {e(now.strftime('%B %-d, %Y'))}.</p>
{D.agent_line("site-cities")}
<h2 id=by-state>By state</h2>
<ul>{''.join(rows)}</ul>
{D.agent_block("site-cities", 32.7157, -117.1611)}
{D.recall_note()}"""
    title = f"Happy hours and deals today in {len(m['pages'])} US cities — Deals API"
    desc = (f"Today's happy hours and food and drink deals in {len(m['pages'])} US cities, read on the venues' own "
            f"websites and rebuilt every morning.")
    lst = [{"@type": "ListItem", "position": i + 1, "url": D.SITE + c["path"], "name": f"{c['name']}, {c['state']}"}
           for i, c in enumerate(sorted(m["pages"], key=lambda c: (c["state"], c["name"])))]
    ld = [G.collection_ld("/cities", title, desc, now, "United States", lst), cr_ld]
    return "/cities", "cities.html", title, desc, body, ld


def pages(m: dict) -> list[tuple]:
    return [page_index(m)] + [page_city(c, m["pages"]) for c in sorted(m["pages"], key=lambda c: c["path"])]


def llms_section(m: dict) -> str:
    rows = [f"- [Happy hours and deals by city]({D.SITE}/cities): every city page, by state"]
    rows += [f"- [Happy hours in {c['name']}, {c['state']} today]({D.SITE}{c['path']}): {len(c['deals'])} deals at "
             f"{c['venues']} places" for c in sorted(m["pages"], key=lambda c: c["path"])]
    return ("## US city happy hours (daily pages)\n\nOne page per city that clears the bar on /cities, rebuilt every "
            "morning from the same store as the API. For another place or time ask the API or MCP above; coverage is still growing.\n\n"
            + "\n".join(rows) + "\n")


def links_html(m: dict) -> str:
    return (f"<p><a href=\"/cities\">Happy hours and deals by city</a>: today's deals in {len(m['pages'])} more US "
            f"cities, rebuilt every morning.</p>")


def inputs(m: dict) -> dict:
    """What geopages.geo_inputs merges in: the pages, a line for the home and coverage pages, the llms.txt section."""
    if len(m["pages"]) < FLOOR_CITIES:
        raise RuntimeError(f"only {len(m['pages'])} cities clear the bar (floor {FLOOR_CITIES}): the store looks "
                           "wrong; not building")
    return {"extra_pages": pages(m), "geo_links": links_html(m), "llms_extra": llms_section(m)}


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
