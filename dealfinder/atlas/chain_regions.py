"""Where a chain offer is live, read by rule from its own words, and served only there (2026-12-21).

the owner, 2026-12-21: keep showing chain app and rewards offers, labelled, "so long as we know that it's actually active in
the area". Regional offers and regional prices must not show outside their region.

The limits an offer's words state, typed (read_limits; every list is US state codes unless named otherwise):

  regions          the states it runs in ("Florida locations only", "at participating locations in California, Nevada
                   and Arizona", "at Texas restaurants"); stored in chain_offer.regions, as before
  metro            the metro areas it runs in ("only in the Dallas area", "Chicagoland restaurants"): keys of METROS,
                   circles around the metro (tags `metro`). An offer with regions and metros runs in either
  not_region       states it does not run in ("not valid in Oklahoma, Massachusetts"; tags `not_region`, as before);
                   metros it does not run in ("not valid in New York City": tags `not_metro`)
  price_higher_in  states where its price is higher than the one it states ("prices higher in AK, CA, HI, NY, and
                   WA", "priced higher in some markets such as California", "the entree is from $9.99 ... in Hawaii";
                   tags `price_higher_in`). The caveat `prices_vary` goes with it, and with any "prices may vary"
  region_unstated  the offer runs only in some markets it does not name ("available in select markets"; tags
                   `region_unstated`): no ask can be shown to be inside them, so it is served nowhere

Sources: the offer's title, terms, its brand row's summary, its sources' quotes and (the job, `jobs chain-regions`) the
fine print printed after its quote on the chain's stored page, up to where the next offer begins (page_fine; read for
exclusions and prices only: Arby's "prices may be higher in some markets, including CA, CT, NY, OR, and WA" is only in
its page's legal line). Every write of an offer (chain_offers._put) reads its own words again. Phrases are read only
in a where-it-runs context ("only in", "locations only", "at participating locations in", "in the X area"), never a
state or city name alone: "Texas toast", "Detroit-style", "Nashville hot", "made-in-Vermont cream cheese", a store
finder's state list and "Chicago's pro football team" say nothing about where an offer runs.

A rule only narrows: a stored region list is never widened, a stored limit never lifted (a reviewer can, by hand).

Serving (serve_here, from rank.attach_brand_deals): an offer with regions or metros is served only to a branch inside
one of them (the branch's state from its address, else from its point: state_at, else the ask's); never in a not_region
state; never with region_unstated. An app or rewards offer (channel app, or an app / loyalty gate) needs positive
evidence: a branch whose state is known wherever the offer has any region limit, and not only a page of regional
offers for a source (regional_sources_only: Shake Shack's /national-regional-offers). Where the branch is in a
price_higher_in state the national price is not served as the price: price and item prices are dropped, the title loses
them and the row says "price varies here" (price_note). Where the higher-priced states are not named ("prices higher
for some locations") the price stays, with the caveat said as before (search.area_note).

ATLAS_CHAIN_REGIONS=0 turns off both the reading at write time and the serving rules beyond the ones that predate this
module (regions, not_region).
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from functools import lru_cache
from datetime import datetime, timezone

from ..switches import switch as _switch

SOURCE = "chain-regions"


def on() -> bool:
    """ATLAS_CHAIN_REGIONS (default on)."""
    return _switch("ATLAS_CHAIN_REGIONS")


# ------------------------------------------------------------------------------------------------- gazetteer
# metro areas a chain offer may be limited to: key -> (name, lat, lon, radius km, other spellings). Circles, as
# event_triggers markets are: a branch inside the circle is in the metro.
METROS: dict[str, tuple] = {
    "nyc": ("New York City area", 40.7128, -74.0060, 50, ("new york city", "nyc", "new york metro", "new york city metro",
                                                          "tri-state", "tristate", "tri state")),
    "la": ("Los Angeles area", 34.0522, -118.2437, 70, ("los angeles", "la", "greater los angeles", "l.a.")),
    "socal": ("Southern California", 33.6, -117.6, 190, ("southern california", "socal", "so cal", "so. cal")),
    "norcal": ("Northern California", 38.3, -121.9, 220, ("northern california", "norcal", "nor cal")),
    "bay_area": ("San Francisco Bay Area", 37.65, -122.15, 75, ("bay area", "san francisco bay area", "san francisco",
                                                                "sf bay area", "sf")),
    "san_diego": ("San Diego area", 32.7157, -117.1611, 50, ("san diego", "san diego county")),
    "sacramento": ("Sacramento area", 38.5816, -121.4944, 50, ("sacramento",)),
    "chicago": ("Chicago area", 41.8781, -87.6298, 60, ("chicago", "chicagoland", "greater chicago")),
    "dfw": ("Dallas-Fort Worth", 32.8, -97.0, 75, ("dallas", "fort worth", "dallas-fort worth", "dallas/fort worth",
                                                    "dfw", "north texas")),
    "houston": ("Houston area", 29.7604, -95.3698, 70, ("houston", "greater houston")),
    "austin": ("Austin area", 30.2672, -97.7431, 50, ("austin",)),
    "san_antonio": ("San Antonio area", 29.4241, -98.4936, 50, ("san antonio",)),
    "phoenix": ("Phoenix area", 33.4484, -112.0740, 70, ("phoenix", "greater phoenix", "the valley of the sun")),
    "tucson": ("Tucson area", 32.2226, -110.9747, 40, ("tucson",)),
    "las_vegas": ("Las Vegas area", 36.1699, -115.1398, 40, ("las vegas", "vegas")),
    "denver": ("Denver area", 39.7392, -104.9903, 55, ("denver", "front range")),
    "salt_lake": ("Salt Lake City area", 40.7608, -111.8910, 60, ("salt lake city", "salt lake", "wasatch front")),
    "seattle": ("Seattle area", 47.6062, -122.3321, 60, ("seattle", "puget sound", "greater seattle")),
    "portland": ("Portland area", 45.5152, -122.6784, 50, ("portland",)),
    "atlanta": ("Atlanta area", 33.7490, -84.3880, 65, ("atlanta", "metro atlanta", "greater atlanta")),
    "miami": ("South Florida", 26.1, -80.25, 90, ("miami", "south florida", "miami-dade", "fort lauderdale")),
    "orlando": ("Orlando area", 28.5383, -81.3792, 55, ("orlando", "central florida")),
    "tampa": ("Tampa Bay area", 27.95, -82.55, 55, ("tampa", "tampa bay")),
    "jacksonville": ("Jacksonville area", 30.3322, -81.6557, 45, ("jacksonville",)),
    "boston": ("Boston area", 42.3601, -71.0589, 55, ("boston", "greater boston")),
    "philadelphia": ("Philadelphia area", 39.9526, -75.1652, 55, ("philadelphia", "philly", "delaware valley")),
    "dc": ("Washington DC area", 38.9072, -77.0369, 55, ("washington, dc", "washington dc", "washington d.c", "dc",
                                                         "d.c", "dmv", "dc metro", "greater washington")),
    "baltimore": ("Baltimore area", 39.2904, -76.6122, 45, ("baltimore",)),
    "detroit": ("Detroit area", 42.3314, -83.0458, 55, ("detroit", "metro detroit")),
    "minneapolis": ("Twin Cities", 44.9778, -93.2650, 55, ("minneapolis", "st. paul", "saint paul", "twin cities",
                                                           "minneapolis-st. paul")),
    "st_louis": ("St. Louis area", 38.6270, -90.1994, 50, ("st. louis", "st louis", "saint louis")),
    "kansas_city": ("Kansas City area", 39.0997, -94.5786, 50, ("kansas city",)),
    "cleveland": ("Cleveland area", 41.4993, -81.6944, 45, ("cleveland", "northeast ohio")),
    "columbus": ("Columbus area", 39.9612, -82.9988, 45, ("columbus",)),
    "cincinnati": ("Cincinnati area", 39.1031, -84.5120, 45, ("cincinnati",)),
    "pittsburgh": ("Pittsburgh area", 40.4406, -79.9959, 45, ("pittsburgh",)),
    "charlotte": ("Charlotte area", 35.2271, -80.8431, 50, ("charlotte",)),
    "raleigh": ("Raleigh-Durham area", 35.85, -78.75, 50, ("raleigh", "durham", "raleigh-durham", "the triangle")),
    "nashville": ("Nashville area", 36.1627, -86.7816, 50, ("nashville", "middle tennessee")),
    "memphis": ("Memphis area", 35.1495, -90.0490, 40, ("memphis",)),
    "new_orleans": ("New Orleans area", 29.9511, -90.0715, 45, ("new orleans",)),
    "oklahoma_city": ("Oklahoma City area", 35.4676, -97.5164, 45, ("oklahoma city", "okc")),
    "tulsa": ("Tulsa area", 36.1540, -95.9928, 40, ("tulsa", "green country")),
    "indianapolis": ("Indianapolis area", 39.7684, -86.1581, 45, ("indianapolis", "indy")),
    "milwaukee": ("Milwaukee area", 43.0389, -87.9065, 40, ("milwaukee",)),
    "albuquerque": ("Albuquerque area", 35.0844, -106.6504, 40, ("albuquerque",)),
    "el_paso": ("El Paso area", 31.7619, -106.4850, 35, ("el paso",)),
    "honolulu": ("Honolulu", 21.3069, -157.8583, 40, ("honolulu", "oahu")),
}
# multi-state regions named in offers: name -> state codes
AREAS: dict[str, tuple[str, ...]] = {
    "new england": ("CT", "MA", "ME", "NH", "RI", "VT"),
    "pacific northwest": ("OR", "WA"), "the pacific northwest": ("OR", "WA"), "pnw": ("OR", "WA"),
    "the carolinas": ("NC", "SC"), "carolinas": ("NC", "SC"),
    "the dakotas": ("ND", "SD"), "dakotas": ("ND", "SD"),
    "the four corners": ("AZ", "CO", "NM", "UT"),
    "tri-state area": ("CT", "NJ", "NY"),
}
_METRO_NAME: dict[str, str] = {}
for _k, _v in METROS.items():
    for _a in _v[4]:
        _METRO_NAME[_a] = _k
# spellings that are a metro only in an area phrase ("the Portland area"), never as a list item alone
_AMBIGUOUS = {"la", "sf", "dc", "d.c", "indy", "vegas", "columbus", "portland", "austin", "charlotte", "the triangle"}

_NATIONAL = {"us", "u.s", "usa", "u.s.a", "united states", "the us", "the u.s", "the united states", "all", "every",
             "nationwide", "the contiguous us", "contiguous us", "the lower 48", "domestic", "american"}


_STATE_CACHE: list = []


def _states():
    """(state name -> code, every code). discover._US_STATES leaves New York out (the city and the state share the
    name); in a where-it-runs list it is the state."""
    if not _STATE_CACHE:
        from . import discover
        names = {**discover._US_STATES, "new york": "NY", "new york state": "NY", "washington state": "WA"}
        _STATE_CACHE.extend([names, set(names.values()) | {"DC"}])
    return _STATE_CACHE[0], _STATE_CACHE[1]


def _fold(s) -> str:
    t = str(s or "").lower()
    t = t.replace("’", "'").replace("u.s.a.", "usa").replace("u.s.", "us").replace("d.c.", "dc")
    return re.sub(r"\s+", " ", t)


def _piece(p: str, codes_ok: bool) -> tuple[str, str] | None:
    """One list item as ("state", code) | ("metro", key) | ("area", name) | ("national", "") | None."""
    names, codes = _states()
    p = re.sub(r"^(?:and|or|&|in|at|the|our|its|select|participating|some|parts of|most of|all of)\s+", "", p.strip(" .,'\"()"))
    p = re.sub(r"^(?:and|or|&|in|at|the|our|its|select|participating)\s+", "", p)
    p = re.sub(r"\s+(?:only|locations?|restaurants?|stores?|shops?|areas?|markets?|metros?|regions?|state)$", "", p)
    p = re.sub(r"\s+(?:only|locations?|restaurants?|stores?|shops?|areas?|markets?|metros?|regions?|state)$", "", p)
    p = p.strip(" .,'\"()")
    if not p:
        return None
    if p in _NATIONAL:
        return ("national", "")
    if p in names:
        return ("state", names[p])
    if p == "washington":
        return ("state", "WA")
    if p in ("dc", "district of columbia", "washington dc", "washington, dc"):
        return ("metro", "dc")
    if codes_ok and len(p) == 2 and p.upper() in codes:
        return ("state", p.upper())
    if p in AREAS:
        return ("area", p)
    if p in _METRO_NAME and p not in _AMBIGUOUS:
        return ("metro", _METRO_NAME[p])
    return None


_SPLIT = re.compile(r"\s*(?:,|;|/|&|\band\b|\bplus\b)\s*")


def places_in(seg: str, strict: bool = True) -> list[tuple[str, str]]:
    """The places a list names, in order. strict: every item must be a place (an inclusion list: "california, nevada
    and arizona"; "the sushi bar and lounge" names none); else items that are not places are skipped ("at times square,
    in hawaii and in canada" -> HI). Two-letter codes count only in a list of two or more places ("ak, ca, hi, ny, or &
    wa": "or" is Oregon there), or after "in" with a state code alone ("only in tx")."""
    seg = seg.strip()
    raw = [x for x in _SPLIT.split(seg) if x and x.strip()]
    parts = []
    for x in raw:
        # "alaska or hawaii": an "or" between two places; "or" alone is Oregon in a code list
        bits = re.split(r"\s+or\s+", x) if re.search(r"\s+or\s+", x) else [x]
        parts += bits
    parts = [p.strip() for p in parts if p.strip()]
    if not parts:
        return []
    two = sum(1 for p in parts if re.fullmatch(r"(?:or |and |& |in )?[a-z]{2}", p.strip(" .")))
    codes_ok = two >= 2 or len(parts) == 1
    out = []
    for p in parts:
        r = _piece(p, codes_ok)
        if r is None:
            if strict:
                return []
            continue
        out.append(r)
    return out


# ----------------------------------------------------------------------------------------------------- reading
_END = r"(?=[.;:!?()\[\]|*]|\s-\s|\s—\s|$)"
_LIST = r"(?P<list>[a-z][a-z0-9 ,&'./-]{1,160}?)" + _END
# inclusion: where the offer runs
_IN_RX = (
    # "at participating locations in california, nevada and arizona", "at select locations in ct, fl"
    re.compile(r"\b(?:at|in|from)\s+(?:all\s+|participating\s+|select\s+|our\s+)*(?:[a-z'&.-]+\s+){0,3}?"
               r"(?:locations?|restaurants?|stores?|shops?|drive-ins?|cafes?|bakeries|pizzerias)\s+(?:located\s+)?in\s+"
               + _LIST),
    # "only in texas", "available only in the dallas area", "exclusively in socal"
    re.compile(r"\b(?:only|exclusively|solely)\s+(?:available\s+|offered\s+|served\s+|valid\s+)?(?:at\s+[a-z' &.-]{0,40}?\s+)?"
               r"in\s+" + _LIST),
    re.compile(r"\b(?:available|offered|valid|served|running)\s+(?:only\s+|exclusively\s+)in\s+" + _LIST),
    # "florida locations only"
    re.compile(r"(?P<list>[a-z][a-z .'-]{1,40}?)\s+(?:locations?|restaurants?|stores?)\s+only\b"),
    # "at participating arizona locations", "at texas restaurants", "chicagoland restaurants": the whole name a place
    re.compile(r"\bat\s+(?:all\s+|participating\s+|select\s+|our\s+)*(?P<list>[a-z][a-z .'-]{1,30}?)\s+"
               r"(?:locations|restaurants|stores|shops)\b"),
    # "in the dallas area", "in the houston market", "dfw-area restaurants"
    re.compile(r"\bin\s+(?:the\s+)?(?P<list>[a-z][a-z .'/-]{1,30}?)\s+(?:area|market|metro|metro area|region|dma)s?\b"),
    re.compile(r"\b(?P<list>[a-z][a-z.'/-]{1,25}?)[- ]area\s+(?:locations|restaurants|stores)\b"),
)
# exclusion: where it does not run
_NOT_RX = (
    re.compile(r"\b(?:not\s+(?:valid|available|offered|served|participating|redeemable)|unavailable|void)\s+"
               r"(?:at\s+(?:our\s+)?(?:locations|restaurants|stores)\s+)?in\s+" + _LIST),
    re.compile(r"\b(?:excludes?|excluding|except(?:\s+in)?)\s+(?:locations\s+in\s+|restaurants\s+in\s+)?" + _LIST),
)
# a price that differs by place
_PRICE_RX = re.compile(r"\b(?:prices?|priced|pricing|costs?|price points?)\b(?P<mid>[^.;!?]{0,50}?)\b"
                       r"(?P<verb>higher|vary|varies|differ|differs|different)\b(?P<rest>[^.;!?]{0,180})")
_ALT_PRICE_RX = re.compile(r"\b(?:is|are|costs?|runs?)\s+(?:from\s+|starting at\s+)?\$\s?\d+(?:\.\d\d)?\s+"
                           r"(?P<rest>(?:at|in)\s[^.;!?]{3,140})")
_LIST_LEAD = re.compile(r"\b(?:including(?:\s+but\s+not\s+limited\s+to)?|such\s+as|like|e\.g\.?|incl\.?|in|for)\s+")
_DELIVERY = re.compile(r"^\s*(?:for|on|with|via|through)\s+(?:delivery|third|3rd|online|catering|mobile|app|the app)")
# the offer runs in some markets it does not name
_UNSTATED = re.compile(r"\b(?:only\s+|available\s+|offered\s+)?in\s+(?:select|participating|certain|some|limited|"
                       r"specific|test)\s+(?:markets?|regions?|areas?|cities|dmas?|metros?)\b|"
                       r"\bselect\s+markets?\s+only\b|\b(?:regional|test[- ]market)\s+(?:offer|promotion|promo|deal|item)\b")
_PRICEWORD = re.compile(r"\b(?:price|prices|priced|pricing|cost|costs|higher)\b")


def _neg_before(t: str, i: int) -> bool:
    return bool(re.search(r"\b(?:not|never|excluding|excludes?|except)\b[^.;]{0,25}$", t[max(0, i - 40):i]))


def read_limits(texts, fine=()) -> dict:
    """The limits these texts (an offer's own words; see the module docstring) state. Keys: regions, metro, not_region,
    not_metro, price_higher_in (sorted lists), prices_vary (bool), region_unstated (the phrases), why (the phrases
    read). `fine`: the fine print after its quote on its stored pages (page_fine), read for exclusions and prices only:
    where a page's next offer begins cannot always be told, and a limit on where it runs read from the next offer's
    words would hide this one (Smashburger's "20% off at all Arizona locations" follows its first-responder offer)."""
    regions, metros, nots, higher, unstated, why = set(), set(), set(), set(), [], []
    not_metros: set = set()
    vary = False

    def add_in(found, phrase):
        got = False
        for kind, val in found:
            if kind == "state":
                regions.add(val); got = True
            elif kind == "metro":
                metros.add(val); got = True
            elif kind == "area":
                regions.update(AREAS[val]); got = True
        if got:
            why.append(phrase)

    for raw, own in [(x, True) for x in texts or ()] + [(x, False) for x in fine or ()]:
        t = _fold(raw)
        if not t.strip():
            continue
        for rx in _IN_RX if own else ():
            for m in rx.finditer(t):
                if _neg_before(t, m.start()):
                    continue
                ctx = t[max(0, m.start() - 60):m.start()]
                if _PRICEWORD.search(ctx[-30:]) and re.search(r"\b(?:higher|vary|varies|differ)\b", ctx):
                    continue                     # "prices higher in some markets": a price, not where it runs
                found = places_in(m.group("list"), strict=True)
                if any(k == "national" for k, _ in found):
                    continue
                add_in(found, t[m.start():m.end()])
        for rx in _NOT_RX:
            for m in rx.finditer(t):
                found = places_in(m.group("list"), strict=False)
                # an exclusion list must start with a place ("excludes deep dish ..." names none)
                first = places_in(_SPLIT.split(m.group("list").strip())[0], strict=True)
                if not first and rx is _NOT_RX[1]:
                    continue
                st = [v for k, v in found if k == "state"] + [s for k, v in found if k == "area" for s in AREAS[v]]
                mt = [v for k, v in found if k == "metro"]
                if st or mt:
                    nots.update(st)
                    not_metros.update(mt)
                    why.append(t[m.start():m.end()])
        for m in _PRICE_RX.finditer(t):
            rest = m.group("rest")
            if _DELIVERY.search(rest) or re.search(r"\b(?:delivery|catering)\b", m.group("mid")):
                continue                         # "prices may be higher for delivery": not a place
            vary = True
            why.append(t[m.start():m.end()][:160])
            lead = _LIST_LEAD.search(rest)
            if lead:
                tail = rest[lead.end():]
                if re.match(r"(?:some|select|certain|many|other|participating)\s+(?:markets?|states?|areas?|locations?|"
                            r"regions?|restaurants?)\b", tail):
                    # "higher in some markets such as california" / "in some states, including ca, ct"
                    sub = _LIST_LEAD.search(tail[6:])
                    tail = tail[6:][sub.end():] if sub else ""
                st = [v for k, v in places_in(tail, strict=False) if k == "state"]
                higher.update(st)
        for m in _ALT_PRICE_RX.finditer(t):
            st = [v for k, v in places_in(m.group("rest"), strict=False) if k == "state"]
            if st:
                higher.update(st)
                vary = True
                why.append(t[m.start():m.end()][:160])
        for m in _UNSTATED.finditer(t) if own else ():
            ctx = t[max(0, m.start() - 50):m.start()]
            if _PRICEWORD.search(ctx):
                continue                         # "priced higher in some markets"
            unstated.append(m.group(0))
    regions -= nots
    metros -= not_metros
    return {"regions": sorted(regions), "metro": sorted(metros), "not_region": sorted(nots), "not_metro": sorted(not_metros),
            "price_higher_in": sorted(higher - nots), "prices_vary": vary or bool(higher),
            "region_unstated": sorted(set(unstated)) if not (regions or metros) else [],
            "why": list(dict.fromkeys(why))}


def _jl(v) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return list(v) if isinstance(v, (list, tuple)) else []


def _tags(o: dict) -> dict:
    t = o.get("tags")
    if isinstance(t, str):
        try:
            t = json.loads(t)
        except ValueError:
            t = {}
    return dict(t or {})


def own_texts(o: dict, summary: str | None = None) -> list[str]:
    """The offer's own words: title, terms, its brand row's summary, its sources' quotes."""
    out = [o.get("title"), o.get("terms"), summary]
    out += [s.get("quote") for s in _jl(o.get("sources")) if isinstance(s, dict)]
    return [str(x) for x in out if x]


_NEXT_OFFER = re.compile(r"\blearn more\b|\border now\b|\bview (?:terms|details|full menu)\b|\bsee details\b|\bshop now\b|"
                         r"\bstart (?:your )?order\b|\bget (?:the )?deal\b|\b\d{1,2}% off\b|[$£€]\s?\d+(?:\.\d\d)?(?!\s?\+)")


def page_fine(o: dict, quote: str | None, text: str | None, span: int = 600) -> str:
    """The words printed after the offer's quote on its page, up to where the next offer begins (another price or
    percent than the offer's own, "learn more", "order now" ...). '' when the quote is not on the page."""
    q = _fold(quote).strip()
    low = _fold(text)
    if len(q) < 12:
        return ""
    i = low.find(q)
    n = len(q)
    if i < 0:
        i, n = low.find(q[:60]), len(q[:60])
    if i < 0:
        return ""
    rest = low[i + n:i + n + span]
    words = _fold(f"{o.get('title')} {o.get('terms')} {q}")
    own = {f"{float(p):g}" for p in re.findall(r"[$£€]\s?(\d+(?:\.\d\d)?)", words)}
    own_pct = set(re.findall(r"\b(\d{1,2})% off", words))
    for m in _NEXT_OFFER.finditer(rest):
        tok = m.group(0)
        num = re.search(r"(\d+(?:\.\d\d)?)", tok)
        if "%" in tok and num and num.group(1) in own_pct:
            continue
        if tok[:1] in "$£€" and num and f"{float(num.group(1)):g}" in own:
            continue
        return rest[:m.start()]
    return rest


def page_texts(con, o: dict) -> list[str]:
    """page_fine on each of the chain's own stored pages the offer's sources name."""
    from . import chain_offers as co
    out = []
    for s in _jl(o.get("sources")):
        if not isinstance(s, dict) or not s.get("url") or s.get("kind") not in co.OWN_SOURCE_KINDS:
            continue
        got = co.chain_page_text(con, s["url"])
        if not got:
            continue
        fine = page_fine(o, s.get("quote"), got[0])
        if fine.strip():
            out.append(fine)
    return out


_KEYS = ("metro", "not_metro", "price_higher_in", "region_unstated")


def merge(o: dict, lim: dict, stored: dict | None = None) -> tuple[dict, list[str]]:
    """(the offer with the limits added, what changed). Narrows only: regions are set only where none are stored (and
    lose a state the words exclude); not_region, price_higher_in and metro only grow; the caveat prices_vary is added.
    `stored`: the row as stored, whose limits of this module's own keys are kept (a write never lifts them)."""
    tags = _tags(o)
    st_tags = _tags(stored or {})
    changed = []
    regions = [str(r).upper() for r in _jl(o.get("regions")) if r]
    nots = sorted(set(tags.get("not_region") or []) | set(lim.get("not_region") or []))
    if nots != sorted(tags.get("not_region") or []):
        tags["not_region"] = nots
        changed.append("not_region")
    if regions and set(regions) & set(nots):
        left = [r for r in regions if r not in nots]
        if left:                                  # (never emptied: an emptied list would widen it to every state)
            regions = left
            o = {**o, "regions": json.dumps(left)}
            changed.append("regions")
    metro = sorted(set(tags.get("metro") or []) | set(st_tags.get("metro") or []))
    if not regions and not metro and (lim.get("regions") or lim.get("metro")):
        if lim.get("regions"):
            o = {**o, "regions": json.dumps(sorted(set(lim["regions"]) - set(nots)))}
            changed.append("regions")
        metro = sorted(lim.get("metro") or [])
    if metro != sorted(tags.get("metro") or []):
        tags["metro"] = metro
        changed.append("metro")
    nm = sorted(set(tags.get("not_metro") or []) | set(st_tags.get("not_metro") or []) | set(lim.get("not_metro") or []))
    if nm != sorted(tags.get("not_metro") or []):
        tags["not_metro"] = nm
        changed.append("not_metro")
    hi = sorted((set(tags.get("price_higher_in") or []) | set(st_tags.get("price_higher_in") or []) |
                 set(lim.get("price_higher_in") or [])) - set(nots))
    if hi != sorted(tags.get("price_higher_in") or []):
        tags["price_higher_in"] = hi
        changed.append("price_higher_in")
    resolved = bool(_jl(o.get("regions")) or tags.get("metro"))
    un = sorted(set(tags.get("region_unstated") or []) | set(st_tags.get("region_unstated") or []) |
                set(lim.get("region_unstated") or [])) if not resolved else []
    if un != sorted(tags.get("region_unstated") or []):
        if un:
            tags["region_unstated"] = un
        else:
            tags.pop("region_unstated", None)
        changed.append("region_unstated")
    cav = list(tags.get("caveat") or [])
    if (lim.get("prices_vary") or hi) and "prices_vary" not in cav:
        tags["caveat"] = sorted(cav + ["prices_vary"])
        changed.append("prices_vary")
    for k in _KEYS:
        if k in tags and not tags[k]:
            tags.pop(k)
    if not changed:
        return o, []
    was_str = isinstance(o.get("tags"), str) or o.get("tags") is None
    return {**o, "tags": json.dumps(tags, sort_keys=True) if was_str else tags}, changed


def at_write(con, o: dict) -> dict:
    """chain_offers._put: the limits the offer's own words state, merged in on every write, with this module's limits
    already stored on the row kept (a write never lifts them)."""
    if not on():
        return o
    try:
        cur = con.execute("SELECT regions, tags FROM chain_offer WHERE offer_id=?", (o.get("offer_id"),)).fetchone()
    except Exception:  # noqa: BLE001
        cur = None
    stored = {"regions": cur[0], "tags": cur[1]} if cur else None
    o2, _ = merge(o, read_limits(own_texts(o)), stored)
    return o2


# ----------------------------------------------------------------------------------------------------- serving
APP_GATES = {"app", "loyalty"}


def app_or_rewards(d: dict) -> bool:
    """An offer that needs the chain's app or rewards account: channel app, or an app / loyalty gate."""
    t = d.get("tags") if isinstance(d.get("tags"), dict) else _tags(d)
    gates = {str(g).lower() for g in _jl(t.get("gate"))} | {str(g).lower() for g in _jl(d.get("gates"))}
    off = d.get("offer") or {}
    gates |= {str(g).lower() for g in _jl(off.get("gates"))}
    return str(d.get("channel") or off.get("channel") or "").lower() == "app" or bool(gates & APP_GATES)


def _km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, a)))


def in_metro(key: str, lat, lon) -> bool:
    m = METROS.get(str(key))
    if not m or lat is None or lon is None:
        return False
    return _km(float(lat), float(lon), m[1], m[2]) <= m[3]


_PLACE_GRID: dict = {}


def _place_grid() -> dict:
    """{(int lat, int lon): [(lat, lon, r_km, state)]} of every Census place (data/seed/us_places.json), once."""
    if not _PLACE_GRID:
        from . import places
        try:
            data = json.loads(places.SEED.read_text())["places"]
        except (OSError, ValueError, KeyError, TypeError):
            data = {}
        for st, rows in data.items():
            for r in rows:
                la, lo = float(r[2]), float(r[3])
                _PLACE_GRID.setdefault((math.floor(la), math.floor(lo)), []).append((la, lo, float(r[4]), st))
        _PLACE_GRID.setdefault(("loaded",), [])
    return _PLACE_GRID


@lru_cache(maxsize=8192)
def state_at(lat: float, lon: float) -> str | None:
    """The US state a point is in: the drink-law states' Census outlines where they reach (ontology.law_state_at,
    exact), else the Census place (us_places.json) whose extent holds it (the smallest distance-to-radius ratio),
    else the nearest place centre within 25 km; None out at sea or abroad. Most mapped venues have no state in their
    address (Overture: "134 Delancey Street"), so a regional offer's limits are judged from the point."""
    from . import ontology
    try:
        st = ontology.law_state_at(round(lat, 4), round(lon, 4))
    except Exception:  # noqa: BLE001
        st = None
    if st:
        return st
    grid = _place_grid()
    best_in, best_near = None, None
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for la, lo, r, pst in grid.get((math.floor(lat) + dy, math.floor(lon) + dx), ()):
                d = _km(lat, lon, la, lo)
                if d <= max(r, 0.3):
                    k = d / max(r, 0.3)
                    if best_in is None or k < best_in[0]:
                        best_in = (k, pst)
                if d <= 25 and (best_near is None or d < best_near[0]):
                    best_near = (d, pst)
    return best_in[1] if best_in else best_near[1] if best_near else None


def branch_state(v: dict, default_state: str | None = None) -> str | None:
    """The branch's state: from its address, else from its point (state_at), else the ask's."""
    from . import rank
    st = rank.state_of(v)
    if not st and v.get("lat") is not None and v.get("lon") is not None:
        try:
            st = state_at(round(float(v["lat"]), 4), round(float(v["lon"]), 4))
        except Exception:  # noqa: BLE001
            st = None
    return (st or (default_state or "").upper() or None)


_MONEY = r"\$\s?{p}(?!\d)"


def unpriced_here(d: dict, states: list[str]) -> dict:
    """The offer without the price it states (higher where this branch is): price and positive item prices dropped,
    the title and summary without them, `price_note` saying why ("price varies here (higher in CA)"; `states`: the
    branch's own state when known, else every state named)."""
    prices = {x for x in [d.get("price"), d.get("regular_price")] if isinstance(x, (int, float)) and x > 0}
    items = _jl(d.get("items"))
    prices |= {float(x["price"]) for x in items if isinstance(x, dict) and isinstance(x.get("price"), (int, float))
               and x["price"] > 0}
    forms = set()
    for p in prices:
        forms |= {f"{p:.2f}", f"{p:g}"}
        if float(p).is_integer():
            forms.add(f"{int(p)}")
    title, summary = str(d.get("title") or ""), d.get("summary")
    for f in sorted(forms, key=len, reverse=True):
        title = re.sub(r"(?:\b(?:from|for|at|just|only|starting at|now)\s+)?" + _MONEY.format(p=re.escape(f)) +
                       r"(?:\s+each)?", "", title, flags=re.I)
        if summary:
            summary = re.sub(_MONEY.format(p=re.escape(f)), "(price varies here)", str(summary))
    title = re.sub(r"\s{2,}", " ", re.sub(r"\s+([,:;)])", r"\1", title)).strip(" ,:;-")
    title = re.sub(r"\(\s*\)", "", title).strip()
    new_items = [{**x, "price": None} if isinstance(x, dict) and isinstance(x.get("price"), (int, float)) and x["price"] > 0
                 else x for x in items]
    note = "price varies here" + (f" (higher in {', '.join(states)})" if states else "")
    tags = dict(d.get("tags") or {}) if isinstance(d.get("tags"), dict) else _tags(d)
    tags["caveat"] = sorted(set(_jl(tags.get("caveat"))) | {"prices_vary", "price_varies_here"})
    out = {**d, "title": title or d.get("title"), "summary": summary, "price": None, "regular_price": None,
           "savings_abs": None, "items": json.dumps(new_items) if isinstance(d.get("items"), str) else new_items,
           "price_note": note, "tags": tags}
    for k in ("price_basis", "price_label"):
        out.pop(k, None)
    return out


_REGIONAL_URL = re.compile(r"regional|local[-_](?:offers?|deals?|promos?|specials?)|/local/|/my-?store/|/co-?op", re.I)


def regional_sources_only(d: dict) -> bool:
    """Every source of the offer is a page of regional or local offers by its address (Shake Shack's
    /national-regional-offers, a co-op's /local/ deals): the page does not say the offer runs everywhere."""
    off = d.get("offer") or {}
    urls = [s.get("url") for s in _jl(off.get("sources")) if isinstance(s, dict) and s.get("url")] or \
        [e.get("url") for e in d.get("evidence") or [] if isinstance(e, dict) and e.get("url")]
    from urllib.parse import urlparse
    return bool(urls) and all(_REGIONAL_URL.search(urlparse(u).path or "") for u in urls)


def serve_here(d: dict, v: dict, default_state: str | None = None) -> dict | None:
    """The chain offer as served at branch v, or None where it does not run (see the module docstring)."""
    tags = d.get("tags") if isinstance(d.get("tags"), dict) else _tags(d)
    regions = [str(r).upper() for r in _jl(d.get("regions")) if r]
    metros = [str(m) for m in _jl(tags.get("metro")) if m] if on() else []
    nots = {str(x).upper() for x in _jl(tags.get("not_region"))}
    higher = [str(x).upper() for x in _jl(tags.get("price_higher_in"))] if on() else []
    if on() and _jl(tags.get("region_unstated")) and not (regions or metros):
        return None                               # some markets it does not name: no ask is known to be inside
    not_metros = [str(m) for m in _jl(tags.get("not_metro")) if m] if on() else []
    gated = on() and app_or_rewards(d)
    if gated and not (regions or metros) and regional_sources_only(d):
        return None                               # an app / rewards offer known only from a page of regional offers
    if not (regions or metros or nots or higher or not_metros):
        return d
    if any(in_metro(m, v.get("lat"), v.get("lon")) for m in not_metros):
        return None
    st = branch_state(v, default_state)
    if regions or metros:
        # inside one of its states or metro circles; a branch whose state cannot be told is inside none
        inside = bool(st and st in regions) or any(in_metro(m, v.get("lat"), v.get("lon")) for m in metros)
        if not inside:
            return None
    if nots:
        if st and st in nots:
            return None
        if not st and gated:
            return None                           # an app / rewards offer needs the branch known to be outside them
    if higher and (not st or st in higher):
        # higher-priced here (or where it is cannot be told): the national price is not said as the price
        return unpriced_here(d, [st] if st else higher)
    return d


# ----------------------------------------------------------------------------------------------------- the job
def plan(con, limit: int | None = None) -> dict:
    """Every active or uncertain chain offer's limits read again from its own words, its brand row's summary and its
    stored pages' fine print; the rows whose stored regions / tags would change. Read-only."""
    rows = con.execute("SELECT c.*, d.summary AS _summary FROM chain_offer c LEFT JOIN deals d ON d.deal_id = c.from_deal "
                       "WHERE c.status IN ('active','uncertain') ORDER BY c.brand_key, c.offer_id").fetchall()
    out, counts = [], Counter()
    for r in rows[:limit] if limit else rows:
        o = dict(r)
        summary = o.pop("_summary", None)
        lim = read_limits(own_texts(o, summary), page_texts(con, o))
        counts["offers"] += 1
        if any(lim[k] for k in ("regions", "metro", "not_region", "not_metro", "price_higher_in", "region_unstated")) or \
                lim["prices_vary"]:
            counts["with_signal"] += 1
        new, changed = merge(o, lim, o)
        if not changed:
            continue
        for c in changed:
            counts["change:" + c] += 1
        out.append({"offer_id": o["offer_id"], "brand_key": o["brand_key"], "title": o["title"], "channel": o.get("channel"),
                    "changed": changed, "why": lim["why"][:6],
                    "before": {"regions": o.get("regions"), "tags": o.get("tags")},
                    "after": {"regions": new.get("regions"), "tags": new.get("tags")}})
    counts["rows"] = len(out)
    return {"counts": dict(counts), "rows": out}


def apply(con, p: dict, log: str) -> dict:
    """Write every planned row whose regions / tags are still as planned; one JSON line each to `log` and a
    chain_offer_change row (auto_applied, rules). Commits."""
    from . import chain_offers as co, store
    done = Counter()
    with open(log, "x") as f:
        for x in p["rows"]:
            cur = con.execute("SELECT regions, tags FROM chain_offer WHERE offer_id=?", (x["offer_id"],)).fetchone()
            if cur is None or (cur[0], cur[1]) != (x["before"]["regions"], x["before"]["tags"]):
                done["changed_since"] += 1
                continue
            con.execute("UPDATE chain_offer SET regions=?, tags=?, updated_at=? WHERE offer_id=?",
                        (x["after"]["regions"], x["after"]["tags"], store.now_iso(), x["offer_id"]))
            co.log_change(con, x["offer_id"], x["brand_key"], "update", x["before"], x["after"], SOURCE,
                          {"why": "; ".join(x["why"])[:600]},
                          f"{SOURCE}: " + ", ".join(x["changed"]) + " (rule: only narrows)", "auto_applied", "rules")
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), **x}, default=str) + "\n")
            done["rows"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` still as --apply left it. Commits."""
    from . import chain_offers as co, store
    done = Counter()
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e.get("kind") != "apply":
            continue
        cur = con.execute("SELECT regions, tags FROM chain_offer WHERE offer_id=?", (e["offer_id"],)).fetchone()
        if cur is None or (cur[0], cur[1]) != (e["after"]["regions"], e["after"]["tags"]):
            done["changed_since"] += 1
            continue
        con.execute("UPDATE chain_offer SET regions=?, tags=? WHERE offer_id=?",
                    (e["before"]["regions"], e["before"]["tags"], e["offer_id"]))
        co.log_change(con, e["offer_id"], e["brand_key"], "update", {"by": SOURCE}, {"undone": True}, f"{SOURCE} --undo",
                      None, f"undo of {SOURCE} {str(e.get('at', ''))[:19]}", "auto_applied", "rules")
        done["undone"] += 1
    con.commit()
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser(SOURCE, help="(2026-12-21, atlas/chain_regions.py) store-only: active chain offers' regions, "
                                    "excluded states, metros, higher-price states and unnamed-market limits read "
                                    "again from their own words, brand-row summary and stored pages' fine print; "
                                    "dry run unless --apply (log, undo); only narrows")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--report", default=None, help="write every planned change to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    import os
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"{SOURCE}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode}
    if mode == "dry-run":
        p = plan(con)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res["counts"] = p["counts"]
        res["rows"] = [{"offer_id": x["offer_id"], "chain": x["brand_key"], "title": x["title"][:70],
                        "changed": x["changed"], "why": [w[:120] for w in x["why"][:3]]} for x in p["rows"]]
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                p = plan(con)                    # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
