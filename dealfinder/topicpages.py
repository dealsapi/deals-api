"""Topic pages on dealsapi.dev: "lunch specials in New York City", "Taco Tuesday in San Diego". One page per topic and
place, built with the NYC and city pages (geopages.build) from the same rows.

Which topics (TOPICS): only ones people type into Google with a city or a neighborhood (evidence and dates:
docs/GROWTH-SEO-GEO.md "Food-first pages"). A topic is a rule over a deal's own title, days and hours, so a deal is on a
page because of what its source says, never because a name was put on a list.

Which places: a page is made only when it is worth opening on its own.
- The place has MIN_PLACE_DEALS listed deals or more: it has been read widely enough that the list means something.
- MIN_PLACES different places have a deal on the topic with a stated price or discount, on a page read in the last
  FRESH_DAYS days. Ten is the owner's bar for a useful answer (ten real deals) and the neighborhood pages' own floor.
  Branches of one name count once.
Below either, there is no page: nothing is padded and nothing thin is published. A page that falls below sends its links to
the city's page (site/worker.js).

Not doorway pages: every page lists its own deals in full (price, days, hours, address, the venue's page), a topic gets
one page per place, not one per wording or per weekday, and neighborhoods get a lunch section, not a lunch page.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

from . import devsite as D
from . import geopages as G
from . import receipt as R
from .atlas import menu_prices

MIN_PLACE_DEALS = 1000   # listed deals in the city, all kinds
MIN_PLACES = 10          # different places with a priced deal on the topic
FRESH_DAYS = 7           # a row's page read within this many days
CAP_AREA = 6             # places shown per neighborhood; the rest are one click away on its own page
MAX_DEALS = 3            # deals shown per place; the count of the rest is
CAP_DAY = 40             # places shown per weekday on a by-day page
# The answer-first test (docs/GROWTH-SEO-GEO.md): half of these pages open with today's best deal and half do not, so that
# citations can be compared. Taco Tuesday is not in it: it would have a sentence one day in seven
TEST_CITIES = ("/ca/san-diego", "/il/chicago", "/nyc", "/tx/houston")
TEST_TOPICS = ("lunch-specials", "food-specials-by-day", "kids-eat-free", "wing-specials", "oyster-deals")
ANSWER_FIRST = frozenset(f"{c}/{t}" for i, t in enumerate(TEST_TOPICS) for j, c in enumerate(TEST_CITIES) if (i + j) % 2 == 0)
e = D.e

_TACO = re.compile(r"\btacos?\b(?! (?:salads?|bowls?|pizzas?)\b)", re.I)
_TACO_TUESDAY = re.compile(r"\btaco tuesdays?\b", re.I)
_TUESDAY = re.compile(r"\btuesdays?\b", re.I)
_WINGS = re.compile(r"\bwings?\b", re.I)
_OYSTERS = re.compile(r"\boysters?\b(?! (?:bars?|stout|house)\b)", re.I)
_BY_AGE = re.compile(r"\bhalf[- ](?:price|off)\b|\d% off\b|\$[\d.]+ (?:per|x|each)\b", re.I)      # a buffet's price by age or height
_OFFER_WORD = re.compile(r"\b(?:specials?|deals?|coupons?|promo\w*|code|free|off|half|unlimited|all[- ]you[- ]can|lunch|happy hour|"
                         r"nights?|weekly|game ?(?:day|time)|football|super bowl)\b", re.I)
_DISH = re.compile(r"\b(?:wings?|oysters?|tacos?|pizzas?|pies?|burgers?|sandwich(?:es)?|shrimp|fish|ribs|calzones?|rolls?|knots|"
                   r"pasta|nuggets|tenders|sliders?|sticks|clams)\b", re.I)
# A weekly page is for deals that come round again: not one date or holiday (an end date is fine), and not one told by an old review.
_ONE_OFF = re.compile(r"(?<!through )(?<!thru )(?<!until )(?<!till )\b(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)"
                      r"[a-z]*\.? \d{1,2}\b|\bnew year|\bchristmas\b|\bthanksgiving\b|\beaster\b|\bhalloween\b|\bvalentine|\breview\b", re.I)


def _runs(d: dict, dow: int) -> bool:
    return d["days"] is None or dow in d["days"]


def _taco_tuesday(d: dict) -> bool:
    """Tacos on offer ("$2.50 beer on Taco Tuesday" is a beer deal), for Tuesday: not a daily menu that also runs then."""
    title = G.offered(d["title"])
    rest = _TACO_TUESDAY.sub(" ", title)
    tacos = _TACO.search(rest) or (rest != title and any(_TACO.search(str(i.get("name") or "")) for i in d["items"]))
    return bool(tacos) and (_TUESDAY.search(title) is not None if d["days"] is None else 1 in d["days"] and len(set(d["days"])) <= 2)


def _kids_free(d: dict) -> bool:
    title = d["title"].replace("’", "'")
    return bool(G.KIDS_FREE.search(title)) and not _BY_AGE.search(title)


def _names(rx: re.Pattern) -> Callable[[dict], bool]:
    return lambda d: bool(rx.search(G.offered(d["title"])))


def _menu_price(d: dict) -> bool:
    """A dish at its everyday price, not a deal: no day, hour, saving or word of an offer, and one dish (with its sides)."""
    if (d["days"] is not None or d["start_time"] or d["end_time"] or d.get("savings_abs") or d.get("savings_pct")
            or d["deal_type"] not in ("price_point", "bundle") or _OFFER_WORD.search(d["title"])
            or (menu_prices.cheap(d) and "la carte" not in d["title"].lower())):
        return False
    return d["deal_type"] == "price_point" or not G.names_drink(d["title"]) and len(_DISH.findall(d["title"].split(" with ")[0])) < 2


def _day_food(d: dict) -> bool:
    return (bool(d["days"]) and len(set(d["days"])) <= 2 and G.section_of(d) in ("lunch", "food")
            and not G.KIDS_FREE.search(d["title"].replace("’", "'")))


@dataclass(frozen=True)
class Topic:
    slug: str
    name: str                       # heading: "<name> in <place>"
    match: Callable[[dict], bool]
    title: str                      # in a title, after the place's name
    lead: str                       # what is on the page, after "<n> places"
    day_head: str = ""              # headings of a page with a section per weekday (else: per neighborhood)
    section: str = "food"         # the section of a neighborhood page the "more" link goes to
    on_home: bool = False           # the home page links to it

    @property
    def by_day(self) -> bool:
        return bool(self.day_head)


TOPICS = (
    Topic("lunch-specials", "Lunch specials", lambda d: G.section_of(d) == "lunch", "lunch specials",
          "with a lunch special", section="lunch", on_home=True),
    Topic("taco-tuesday", "Taco Tuesday deals", _taco_tuesday, "Taco Tuesday deals",
          "with a taco deal for Tuesday", on_home=True),
    Topic("food-specials-by-day", "Food specials by day", _day_food, "food specials by day of the week",
          "with a food special that runs on just one or two days of the week", day_head="{day} food specials"),
    Topic("kids-eat-free", "Kids eat free", _kids_free, "restaurants where kids eat free",
          "where kids eat free", day_head="Kids eat free on {day}", on_home=True),
    Topic("wing-specials", "Wing specials", _names(_WINGS), "wing specials",
          "with a deal on wings"),
    Topic("oyster-deals", "Oyster deals", _names(_OYSTERS), "oyster deals and happy hours",
          "with a deal on oysters",
          section="happy-hours"),
)


# ---- one entry per place ------------------------------------------------------------------------------------------

_STOP = set("a an the of on at in and or with for to from any all your day days every daily only until till per "
            "mon tue wed thu fri sat sun monday tuesday wednesday thursday friday saturday sunday am pm special".split())


def _words(title: str) -> set[str]:
    ws = (w.rstrip("s") for w in re.findall(r"[a-zé]+", title.lower()))
    return {w for w in ws if len(w) > 1 and w not in _STOP}


def _same(a: dict, b: dict) -> bool:
    """One offer in two wordings: same price, days and hours, and most of the shorter title's words are in the other."""
    if any(x(a) != x(b) for x in (G.price_text, lambda d: G.days_text(d["days"]), lambda d: (d["start_time"], d["end_time"]))):
        return False
    x, y = _words(a["title"]), _words(b["title"])
    return not x or not y or len(x & y) / min(len(x), len(y)) > 0.5


def _low(d: dict) -> float:
    p = G.food_price(d)
    return 1e9 if p is None else p


def _area_rank(a: tuple) -> tuple:
    return (a[0].startswith("Elsewhere"), a[0])          # a named neighborhood before "Elsewhere in ..."


def places(ds: list[dict]) -> list[dict]:
    """Deals grouped by place: branches that share a name and a website are one entry with its addresses, and one offer
    worded twice is listed once. Lowest stated price first; discounts without a dollar figure after them."""
    by: dict = defaultdict(list)
    for d in ds:
        by[(G._host(d["source"]), re.sub(r"[^a-z0-9]+", "", d["venue_name"].lower()))].append(d)
    out = []
    for group in by.values():
        kept: list[dict] = []
        for d in sorted(group, key=lambda d: (_low(d), -len(d["title"]), d["title"], d["venue_id"])):
            if not any(_same(d, k) for k in kept):
                kept.append(d)
        out.append({"name": group[0]["venue_name"], "deals": kept, "chain": any(d.get("chain") for d in group),
                    "addrs": sorted({d["addr"] for d in group if d.get("addr")}),
                    "area": min((d["place_area"] for d in group), key=_area_rank)})
    return sorted(out, key=lambda g: (_low(g["deals"][0]), g["name"].lower()))


def rows_of(t: Topic, place: dict) -> list[dict]:
    since = (place["now"].date() - timedelta(days=FRESH_DAYS)).isoformat()
    today = place["now"].date().isoformat()
    return [d for d in place["deals"] if d["checked"] >= since and G.price_text(d) != G.NO_PRICE
            and not (d.get("valid_to") and d["valid_to"] < today) and not _ONE_OFF.search(d["title"])
            and not _menu_price(d) and t.match(d)]


def table(groups: list[dict], today: date) -> str:
    rows = []
    for g in groups:
        more = f" and {len(g['addrs']) - 2} more" if len(g["addrs"]) > 2 else ""
        addr = f"<br><small>{e('; '.join(g['addrs'][:2]) + more)}</small>" if g["addrs"] else ""
        chain = " <small class=tag>chain</small>" if g["chain"] else ""
        over = len(g["deals"]) - MAX_DEALS
        if over > 0:
            addr += f"<br><small>{MAX_DEALS} of its deals here; {over} more on its own page</small>"
        for i, d in enumerate(g["deals"][:MAX_DEALS]):
            venue = f"<strong>{e(g['name'])}</strong>{chain}{addr}" if i == 0 else ""
            cls = " ".join((["t"] if G.on_day(d, today) else []) + (["same"] if i else []))
            rows.append(f"<tr{f' class=\"{cls}\"' if cls else ''}><td>{venue}</td>" + G.deal_cells(d) + "</tr>")
    return f"<table class=stack><thead>{G.TABLE_HEAD}</thead><tbody>{''.join(rows)}</tbody></table>"


# ---- pages --------------------------------------------------------------------------------------------------------

def path_of(place: dict, t: Topic) -> str:
    return f"{place['path']}/{t.slug}"


def live(place: dict) -> list[tuple[Topic, list[dict]]]:
    """The topics that clear the bar in this place, with their rows."""
    if place["listed"] < MIN_PLACE_DEALS:
        return []
    out = [(t, rows_of(t, place)) for t in TOPICS]
    return [(t, ds) for t, ds in out if len(places(ds)) >= MIN_PLACES]


def best_today(place: dict, on: list, con) -> dict[str, dict]:
    """{path: the best food deal on today} of the ANSWER_FIRST pages, chosen as Today's picks are, with its price and hours."""
    out = {}
    for t, ds in on:
        if path_of(place, t) in ANSWER_FIRST:
            got = G.cands_of(con, [d for d in ds if G.on_day(d, place["now"].date()) and d["start_time"] and G.shown_price(d)
                                   and G.offer_level(d) == G.FOOD_ONLY], place["now"])
            if got:
                out[path_of(place, t)] = got[0]
    return out


def answer_html(place: dict, t: Topic) -> str:
    """The first sentence of such a page. The price is in the deal's own words, or added when they have none."""
    d, now = (place.get("first") or {}).get(path_of(place, t)), place["now"]
    if not d:
        return ""
    name = t.day_head.format(day=G.DAY_NAMES[now.weekday()]) if t.by_day else t.name
    price = "" if re.search(r"[$%]|\bfree\b|\bhalf\b", d["title"], re.I) else G.shown_price(d) + ", "
    return (f"<p class=lead>{e(name)} in {e(place['name'])} today, {now.strftime('%B %-d, %Y')}: <a href=\"{e(d['source'])}\">"
            f"{e(d['venue_name'])}</a>, {e(d['title'])} ({price}{e(G.hours_text(d['start_time'], d['end_time']))}).</p>\n")


def links_html(place: dict, on: list, skip: str = "") -> str:
    """The way to the place's topic pages, from its hub and its neighborhood pages ("" when it has none)."""
    ls = " ".join(f'<a href="{path_of(place, t)}">{e(t.name)}</a>' for t, _ in on if t.slug != skip)
    return f"<p class=jump><strong>In {e(place['name'])}:</strong> {ls}</p>" if ls else ""


def _sections(t: Topic, ds: list[dict]) -> list[dict]:
    """The page's parts: id, heading, short name for the links at the top, places shown, how many are left out, and the
    page that has them. Only a part with such a page is cut by area; a weekday is cut at CAP_DAY."""
    out = []
    if t.by_day:
        for i, day in enumerate(G.DAY_NAMES):
            gs = places([d for d in ds if _runs(d, i)])
            if gs:
                out.append({"id": day.lower(), "head": t.day_head.format(day=day), "short": day, "shown": gs[:CAP_DAY],
                            "left": max(0, len(gs) - CAP_DAY), "link": ""})
        return out
    by: dict = defaultdict(list)
    for g in places(ds):
        by[g["area"]].append(g)
    for a in sorted(by, key=lambda a: (_area_rank(a)[0], -len(by[a]), a[0])):
        n = CAP_AREA if a[1] else len(by[a])
        out.append({"id": G.slug(a[0]), "head": a[0], "short": a[0], "shown": by[a][:n], "left": len(by[a][n:]), "link": a[1] or ""})
    return out


def page(place: dict, t: Topic, ds: list[dict], on: list) -> tuple:
    now, path, n = place["now"], path_of(place, t), len(places(ds))
    secs, shown = [], []
    parts = _sections(t, ds)
    for p in parts:
        shown += [d for g in p["shown"] for d in g["deals"][:MAX_DEALS]]
        link, left = p["link"], p["left"]
        more = f"<p>The {len(p['shown'])} lowest prices; {left} more places have one.</p>" if left else ""
        if left and link:
            more = f'<p><a href="{link if "#" in link else link + "#" + t.section}">{left} more in {e(p["head"])}</a></p>'
        head = f'<a href="{link}">{e(p["head"])}</a>' if link else e(p["head"])
        secs.append((f"<h2 id={p['id']}>{head}</h2>" + table(p["shown"], now.date()) + more, len(p["shown"])))
    jump = G.jump_html([(p["id"], p["short"], len(p["shown"]) + p["left"]) for p in parts])
    cr, cr_ld = G.crumbs(place["trail"] + [(path, t.name)])
    body = f"""<div class=paper>{cr}
<h1>{e(t.name)} in {e(place['name'])}</h1>
{answer_html(place, t)}<p class=lead>{n} places in {e(place['name'])} {e(t.lead)}. Every one links to the restaurant's own page.</p>
<p class=asof>As of {G.asof_html(now, place['zone'])}. Every deal was on its restaurant's page in the last {FRESH_DAYS}
days. Lowest price first.</p>
{jump}
</div>
{R.strips(secs)}
<div class=paper>{links_html(place, on, skip=t.slug)}
<p><a href="{place['path']}">All food deals in {e(place['name'])}</a> · <a href="/cities">Other cities</a></p>
{G.FOOT}</div>"""
    title = f"{place['name']} {t.title}: prices, days and hours"          # no count: search engines re-read titles slowly
    desc = (f"{n} places in {place['name']} {t.lead}: price, days, hours and a link to each restaurant's own page. "
            f"Updated {now.strftime('%b %-d, %Y')}.")
    ld = [G.collection_ld(path, title, desc, now, f"{place['locality']}, {place['region']}",
                          G.venues_ld(shown, path, locality=place["locality"], region=place["region"])), cr_ld]
    return path, path.lstrip("/") + ".html", title, desc, body, ld


def pages(place: dict) -> list[tuple]:
    on = live(place)
    return [page(place, t, ds, on) for t, ds in on]


def llms_lines(place: dict, on: list) -> list[str]:
    return [f"- [{t.name} in {place['name']}]({D.SITE}{path_of(place, t)}): {len(places(ds))} places" for t, ds in on]
