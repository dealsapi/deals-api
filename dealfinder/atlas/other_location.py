"""Another location's page or PDF read as this venue's (2026-12-07, docs/DECISIONS.md "Other-location pages").

The 12-06 evening gate and the 12-07 sd-quality read found served rows whose cited page or PDF belongs to another
location of the venue's business, or to another outlet on its site: Duff's "Duffs-Depew-Menu" PDF (a Depew, NY menu)
for the Austin branch; the "BR-Menu" PDF (Baja Rick's, a sister restaurant on the same site) for Rockin Baja Lobster;
the "amaya happy hour" page of a hotel for its other outlet, Club M; Hooleys' "rancho san diego - specials" page for
the La Mesa pub. None of them prints an address or phone of either place, so the existing branch checks never fired:
venue_facts.branch_doubt needs a printed address with a ZIP, tiers rule v11 (sibling_branch_page) runs only on a site
classed `sibling_site`, and identity_ctx drops a co-located outlet (under 150 m: "the same place mapped twice").

The rule (judge, pure): the cited page prints NONE of this venue's identity (its street address or phone; nor, for
the branch marks, its name's location label or a place of its own that no sibling branch shares: such a page lists
this branch too and speaks for the brand) AND it names another location or outlet:
  outlet_name       another business on the same site IN THE SAME BUILDING (under 150 m: a hotel's other outlet): its
                    distinctive name word is in the page's path / file name or heading, or twice in its text; never
                    when the page names the venue itself, never a sibling of the same brand or family (a name that
                    starts with the venue's first distinctive word: "Stout NYC Financial District" for Stout NYC FiDi),
                    never a name the site's host carries
  branch_place      the page's path / file name names a sibling branch's town that is not the venue's, or a Census
                    place far from the venue (places.py: every place of the name beyond its radius plus FAR_KM;
                    longest names first, one-word hamlets and menu words left out): "/Duffs-Depew-Menu.pdf" for a
                    venue in Austin; only for a venue with a stored street, never a place its street names
  other_address     (venue_facts.branch_doubt) another location's address with state and ZIP on a page without this
                    venue's street number; only for a business with several places
  sibling_contact   exactly one other stored location's street or phone on the page: judged, but OFF by default
                    (DEFAULT_CAUSES; `--cause sibling_contact` only): read A found it a brand page's footer or
                    flagship contact in 10 to 12 of 29 held rows
Read A (2026-12-07) of the first version FAILED (18 of 54 held rows wrong by both readers): sibling contacts in
footers, sibling towns in a heading's location menu, the same place under two names. docs/DECISIONS.md has the
measurements of the shipped version.

The hold (doubt.py reason `other_location`): hold hold_branch:<id> (holds.py) = {cause, why, url, at, by, rules}, set at
the write point (writer.write_local, after the row is stored) or by `jobs hold-other-location --apply`. It applies
while the row still cites the marked page (tiers.cited): a row re-pointed to another page is judged again there.
An owner restore after the mark wins (doubt.doubts). ATLAS_HOLD_BRANCH=0: off at once (read time and write point).
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
import time
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from . import holds as _holds

SOURCE = "hold-other-location"
HOLD_KEY = "hold_branch:"               # hold kind (holds.py; was the meta key prefix)
REASON = "other_location"
CAUSES = ("sibling_contact", "outlet_name", "branch_place", "other_address")
# (read A, 2026-12-07) one other location's street or phone on a page was a brand page's footer or flagship contact in
# 10 to 12 of 29 held rows read (10 wrong by both readers, 2 split): the cause is kept for `--cause sibling_contact` and off by default (write point and job)
DEFAULT_CAUSES = ("outlet_name", "branch_place", "other_address")
RULES = 1                      # bump when judge() changes what it returns (recorded in each mark)
FAR_KM = 25.0                  # a Census place this far beyond its radius from the venue is another branch's town
HEAD_CHARS = 200               # an HTML page's heading: the first characters of its visible text (title, logo, nav)
ONE_WORD_R_KM = 1.5           # a one-word Census place smaller than this is read as a word, not a town
OUTLET_TEXT_MIN = 2            # an outlet's name this many times in the page's text names the page for it


def on() -> bool:
    return _switch("ATLAS_HOLD_BRANCH")


def _fold(s: str | None) -> str:
    from . import verify
    return verify._fold(s or "")


def _flat(s: str) -> str:
    """Folded text with apostrophes dropped and punctuation as spaces: "baja rick's" -> "baja ricks"."""
    s = re.sub(r"[’'`]", "", s.lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9$]+", " ", s)).strip()


# words that name a kind of place, not one business: never an outlet's distinctive word
GENERIC = {"the", "and", "at", "of", "on", "in", "by", "a", "an", "bar", "bars", "grill", "grille", "restaurant",
           "restaurants", "cafe", "caffe", "kitchen", "lounge", "pub", "tavern", "cantina", "house", "room", "club",
           "bistro", "brasserie", "eatery", "diner", "deli", "bakery", "pizzeria", "pizza", "taqueria", "tacos", "taco",
           "sushi", "steakhouse", "steak", "seafood", "oyster", "wine", "beer", "brewing", "brewery", "company", "co",
           "coffee", "espresso", "tea", "market", "hall", "garden", "terrace", "rooftop", "patio", "lobby", "pool",
           "poolside", "hotel", "resort", "inn", "suites", "spa", "golf", "express", "food", "foods", "court",
           "american", "mexican", "italian", "chinese", "japanese", "thai", "indian", "french", "grand", "new", "old",
           "north", "south", "east", "west", "downtown", "midtown", "uptown", "location", "street", "avenue", "social",
           "public", "craft", "cocktail", "cocktails", "kitchens", "bbq", "burger", "burgers", "wings", "chicken",
           "fish", "tap", "taproom", "saloon", "cocina", "trattoria", "osteria", "ristorante", "shop", "station",
           "corner", "place", "spot", "joint", "plaza", "center", "centre", "lane", "square", "park", "beach",
           "happy", "hour", "menu", "menus", "drinks", "specials", "dining", "events", "private", "fine", "family",
           "modern", "great", "noodles", "noodle", "veggie", "vegan", "acai", "bowls", "fajita", "salmon", "music",
           "organic", "fresh", "famous", "original", "classic", "authentic", "gourmet", "prime", "local", "urban",
           "little", "big", "best", "good", "real", "true", "royal", "golden", "lucky", "sweet", "spicy", "hot"}
# path / heading words that are also Census place names but say something else on a menu
NOT_PLACE = {"menu", "menus", "happy", "hour", "drink", "drinks", "dinner", "lunch", "brunch", "breakfast", "dessert",
             "specials", "special", "events", "event", "spring", "summer", "winter", "fall", "autumn", "holiday",
             "wine", "beer", "cocktail", "bar", "food", "kids", "catering", "party", "parties", "uploads", "content",
             "files", "assets", "images", "media", "sites", "default", "static", "documents", "download", "wp",
             "page", "pages", "home", "index", "about", "contact", "location", "locations", "online", "order",
             "dine", "takeout", "weekly", "daily", "late", "night", "prime", "rib", "steak", "taco", "tuesday",
             "monday", "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february", "march",
             "april", "june", "july", "august", "september", "october", "november", "december", "sept", "season",
             "seasonal", "cafe", "grill", "kitchen", "tavern", "cantina", "pub", "house", "lounge", "flight", "draft",
             "pizza", "wings", "burger", "sushi", "ramen", "pasta", "seafood", "oyster", "lobster", "crab", "fish",
             "chicken", "pork", "beef", "vegan", "gluten", "free", "full", "new", "old", "main", "center", "plaza",
             "village", "harbor", "beach", "park", "garden", "square", "union", "liberty", "commerce", "paradise",
             "enterprise", "social", "media", "price", "orange", "mobile", "local", "summit", "university",
             "central", "market", "front", "island", "lake", "river", "ocean", "valley", "hills", "springs", "grove",
             "ranch", "falls", "rose", "magnolia", "cherry", "lemon", "pepper", "olive", "sage", "basil", "honey",
             "sugar", "salt", "ginger", "lime", "mint", "berry", "apple", "peach", "plum", "date", "fig", "rum",
             "tequila", "vodka", "whiskey", "bourbon", "brandy", "sherry", "champagne", "margarita", "manhattan",
             "bloody", "mary", "martini", "mimosa", "negroni", "spritz", "texas", "american", "mexican", "italian",
             "irish", "french", "greek", "boston", "buffalo", "philly", "nashville", "memphis", "detroit", "chicago",
             "brooklyn", "york", "jersey", "orleans", "carolina", "california", "kansas", "hawaii", "hawaiian",
             "georgia", "virginia", "washington", "lincoln", "franklin", "jackson", "madison", "monroe", "clinton",
             "grant", "hamilton", "marion", "salem", "auburn", "dover", "milton", "newport", "oxford", "cambridge",
             "bristol", "chester", "windsor", "kingston", "manchester", "portland", "richmond", "columbia", "aurora",
             "eureka", "phoenix", "glendale", "pasadena", "burbank", "arlington", "fairfax", "alexandria", "athens",
             "rome", "florence", "naples", "venice", "milan", "paris", "london", "dublin", "berlin", "vienna",
             "havana", "lima", "cuba", "canton", "shanghai", "hong", "kong", "sonoma", "napa", "cabernet", "malbec",
             "power", "black", "white", "golden", "industry", "tiger", "strawberry", "welcome", "story", "register",
             "reserve", "start", "friendly", "toast", "lucky", "green", "earth", "circle", "tower", "christmas",
             "between", "arcade", "bunch", "nectar", "mission", "english", "sellers", "cathedral", "imperial", "walnut",
             "cypress", "chili", "florida", "mexico", "tennessee", "rapids", "worth", "collins"}


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", s)


def path_words(url: str | None) -> str:
    """The page address's path as words, the file name included: "/wp-content/uploads/2026/09/Duffs-Depew-Menu-Sept-26
    .pdf" -> "wp content uploads 2026 09 duffs depew menu sept 26 pdf". Pure."""
    p = unquote(urlsplit(url or "").path or "").lower()
    p = re.sub(r"[’'`]", "", p)
    return " ".join(_words(p))


def is_pdf(url: str | None) -> bool:
    return (urlsplit(url or "").path or "").lower().endswith(".pdf")


def own_name_on(venue: dict, flat_text: str, pw: str) -> bool:
    """The venue's own name (its words in order, the generic ones kept) is on the page or in its address. A
    one-word name of under 5 letters counts only as a whole phrase with a generic word ("club m" needs "club m")."""
    nm = _flat(_fold(venue.get("name")))
    nm = re.sub(r"^the ", "", nm)
    if not nm:
        return False
    if len(nm.replace(" ", "")) < 4:
        return False
    rx = rf"(?<![a-z0-9]){re.escape(nm)}(?![a-z0-9])"
    if re.search(rx, flat_text) or re.search(rx, pw):
        return True
    sq = nm.replace(" ", "")
    return len(sq) >= 8 and (sq in pw.replace(" ", "") or sq in flat_text.replace(" ", ""))


def distinctive(name: str | None, own: set[str]) -> str | None:
    """The first word of another outlet's name that is neither generic nor one of the venue's own name words
    ("Amaya at Fairmont Grand Del Mar" -> "amaya"; "Baja Rick's Cantina" for Rockin Baja Lobster -> "ricks"). Pure."""
    for w in _words(_flat(_fold(name))):
        if len(w) >= 4 and not w.isdigit() and w not in GENERIC and w not in own:
            return w
    return None


def _named(word: str, hay: str) -> bool:
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", hay))


def far_places(hay: str, venue: dict, own_places: set[str]) -> str | None:
    """A Census place named in `hay` (path words or a heading, folded) whose every namesake lies FAR_KM beyond its own
    radius from the venue: another branch's town ("depew" for an Austin venue). 1-3 word names, 5+ letters, none of
    NOT_PLACE, none of the venue's own name words or places. Pure but for the bundled place table."""
    from . import places
    try:
        lat, lon = float(venue["lat"]), float(venue["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    own_words = set(_words(_flat(_fold(venue.get("name")))))
    ws = _words(hay)
    used = [False] * len(ws)
    # longest names first, and a word read as part of a longer place name (near or far: "fort collins", "grand
    # rapids", "new rochelle") is not read again alone ("collins", "rapids")
    for n in (4, 3, 2, 1):
        for i in range(len(ws) - n + 1):
            if any(used[i:i + n]):
                continue
            g = ws[i:i + n]
            name = " ".join(g)
            if len(name.replace(" ", "")) < 5 or any(w.isdigit() for w in g):
                continue
            if name in own_places:
                used[i:i + n] = [True] * n
                continue
            if (n == 1 and (name in NOT_PLACE or name in own_words)) or \
                    all(w in NOT_PLACE or w in GENERIC or w in own_words for w in g):
                continue
            cands = places.find(name)
            if not cands:
                continue
            used[i:i + n] = [True] * n
            if n == 1 and max(c["r_km"] for c in cands) < ONE_WORD_R_KM:
                continue                   # a one-word hamlet ("story", "welcome", "register"): a word, not a branch
            if all(places.km(lat, lon, c["lat"], c["lon"]) > c["r_km"] + FAR_KM for c in cands):
                return name
    return None


def own_label(name: str | None) -> str | None:
    """The location label a branch's own name carries: "Big City Wings - Copperfield" -> "copperfield". Pure."""
    m = re.search(r"\s[-–—|@]\s*([a-z][a-z .'&-]{3,40})$", _fold(name))
    return m.group(1).strip() if m else None


def judge(text: str | None, url: str | None, venue: dict, ctx: dict,
          causes: tuple = DEFAULT_CAUSES) -> tuple[str, str] | None:
    """(cause, why) when the cited page names another location or outlet and none of this venue's identity, else None.
    text: the page's visible text (folded or not); venue: {name, addr, lat, lon, phones}; ctx (context()): {others:
    [{name, addr, phones, same, kin, near, towns}], own_places, own_distinct, branchy}. Pure but for the bundled place
    table. causes: the marks judged (a cause left out is skipped, so it never hides a later one)."""
    from . import tiers, venue_facts
    t = _fold(text)
    if not t or not url:
        return None
    addr, phones = venue.get("addr"), list(venue.get("phones") or [])
    if tiers.street_on(t, addr) or tiers.phone_on(t, phones):
        return None
    flat = _flat(t)
    pw = path_words(url)
    head = "" if is_pdf(url) else flat[:HEAD_CHARS]
    others = list(ctx.get("others") or ())
    own_places = {p for p in ctx.get("own_places") or () if len(p) >= 4}
    # this location named anywhere on the page (its name's label, or a place of its own no sibling shares): the page
    # lists this branch among others (the readers' brand-wide rule), so no branch mark below applies
    mine = {x for x in [own_label(venue.get("name"))] + list(ctx.get("own_distinct") or ()) if x and len(x) >= 4}
    here = any(_named(x, flat) or _named(x, pw) for x in mine)
    branches = [o for o in others if not o.get("near")]
    # 1. ONE other location's street or phone on the page (two or more: a list of locations, the brand's page); only
    # for a venue whose own street or phone is known (else its own record may be the "other")
    if "sibling_contact" in causes and not here and (addr or phones):
        hit = [o for o in branches
               if (o.get("addr") and tiers.street_on(t, o["addr"])) or tiers.phone_on(t, o.get("phones") or [])]
        if len(hit) == 1:
            o = hit[0]
            return "sibling_contact", f"another location's contact on the page: {o.get('name')} {o.get('addr') or ''}"[:160]
    # 2. another business on the site (a co-located outlet, a sister restaurant) named for the page; never the same
    # brand or the same family under another label ("Tocaya Modern Mexican" for Tocaya Organica, "Stout NYC Financial
    # District" for Stout NYC FiDi): those are branches, read by their places
    own_words = set(_words(_flat(_fold(venue.get("name")))))
    if "outlet_name" in causes and not own_name_on(venue, flat, pw):
        host = re.sub(r"[^a-z0-9]", "", (urlsplit(url).hostname or "").lower())
        for o in others:
            # (read B, 2026-12-07) only an outlet in the same building (a hotel's restaurants, a venue's upstairs
            # bar): a sister restaurant elsewhere on the site was a brand label in 8 of 13 held rows ("Beerknurd" for
            # the Flying Saucer, "Tappo" beside Brado); nor one whose name the site's own host carries (the brand)
            if o.get("same") or o.get("kin") or not o.get("near"):
                continue
            w = distinctive(o.get("name"), own_words)
            if w and w in host:
                continue
            if w and (_named(w, pw) or _named(w, head) or len(re.findall(
                    rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", flat)) >= OUTLET_TEXT_MIN):
                return "outlet_name", f"the page is another outlet's: '{w}' ({o.get('name')})"[:160]
    if here:
        return None
    # 3. a branch place in the page's address or heading, and none of the venue's own places there; a heading that
    # names two or more sibling towns is a locations menu, not one branch's title
    # (read A, 2026-12-07: a sibling town in the page's heading was a brand menu's location nav 4 times in 7, so the
    # page's address only)
    hay = pw
    other_place = None
    for o in branches:
        for tw in o.get("towns") or ():
            if len(tw) >= 5 and tw not in own_places and _named(tw, hay):
                other_place = (tw, o.get("name"))
                break
        if other_place:
            break
    if "branch_place" not in causes:
        other_place = False
    if other_place is None:
        # (the page's address only: a heading's words ("welcome", "story", "white") read as far towns 677 times on the
        # gate copy's served rows)
        fp = far_places(pw, venue, own_places)
        if fp:
            other_place = (fp, None)
    if other_place and (not addr or _named(other_place[0], _flat(_fold(addr)))):
        other_place = None                 # (read B) no stored street to tell the branch by, or the place is its own
    if other_place:
        masked = re.sub(rf"(?<![a-z0-9]){re.escape(other_place[0])}(?![a-z0-9])", " ", hay)
        if not any(_named(p, masked) for p in own_places):
            via = f" (location {other_place[1]})" if other_place[1] else ""
            return "branch_place", f"the page's address or heading names another place: {other_place[0]}{via}"[:160]
    # 4. another location's located address (venue_facts.branch_doubt's no-own-number reading), several places only
    if "other_address" in causes and ctx.get("branchy") and addr:
        b = venue_facts.branch_doubt(t, [ctx.get("quote") or ""] if ctx.get("quote") else [], venue | {"cited": url})
        if b and b.startswith("another location's address"):
            return "other_address", b[:160]
    return None


# ------------------------------------------------------------------------------------------------ the store's context
_SITE: dict[tuple, tuple[float, list[dict]]] = {}
SITE_TTL_S = 3600.0
SITE_MAX = 6000


def _site_venues(con, site: str) -> list[dict]:
    """Every stored venue whose website (venues.website or a venue_facts website) is on `site`: [{venue_id, name, addr,
    lat, lon, brand_key, phones}]. Kept per (database, site) for SITE_TTL_S."""
    from . import store, tiers
    k = (str(store.DB), site)
    got = _SITE.get(k)
    if got is not None and time.monotonic() - got[0] <= SITE_TTL_S:
        return got[1]
    if len(_SITE) > SITE_MAX:
        _SITE.clear()
    # (2026-12-21) the venues of the site from tiers' index of every website on file (both tables, rebuilt when a venue
    # or website is added), in the old query's order; it read both tables whole for each site (0.3 s a site)
    out = []
    for vid in sorted({x[0] for x in tiers.site_index_cached(con).get(site, ())}):
        r = con.execute("SELECT venue_id, name, addr, lat, lon, brand_key FROM venues WHERE venue_id=?", (vid,)).fetchone()
        if r is None:
            continue
        ph = [x[0] for x in con.execute("SELECT value FROM venue_facts WHERE venue_id=? AND field='phone'", (r[0],))]
        out.append({"venue_id": r[0], "name": r[1], "addr": r[2], "lat": r[3], "lon": r[4], "brand_key": r[5],
                    "phones": tiers.phones_of(*ph)})
    _SITE[k] = (time.monotonic(), out)
    return out


def context(con, venue: dict, url: str | None) -> dict:
    """What judge() needs from the store (offline): the other venues on the cited page's site (each a different place
    or a different business: the same place mapped twice is left out), with whether it is the same brand and its
    towns; the venue's own places; whether the business has several places (branchy). Reads only."""
    from . import layers, store, tiers, venues
    site = tiers.site_key(url)
    vid = venue.get("venue_id")
    mine = venues._addr_key(venue.get("addr"))
    try:
        lat, lon = float(venue["lat"]), float(venue["lon"])
    except (KeyError, TypeError, ValueError):
        lat = lon = None
    others = []
    for o in (_site_venues(con, site) if site else []):
        if o["venue_id"] == vid:
            continue
        same = tiers.same_brand(venue, o)
        k = venues._addr_key(o.get("addr"))
        near = lat is not None and o.get("lat") is not None and store.haversine_m(lat, lon, o["lat"], o["lon"]) <= 150
        if same and ((mine and k and k == mine) or near):
            continue                       # the same place mapped twice (OSM and Overture)
        if not same and not near and lat is not None and o.get("lat") is not None and \
                store.haversine_m(lat, lon, o["lat"], o["lon"]) > 400_000:
            continue                       # another hotel of a group in another region: says nothing of this page
        towns = []
        if (same or distinctive(o["name"], set()) == distinctive(venue.get("name"), set())) and o.get("lat") is not None:
            towns = tiers.venue_towns(float(o["lat"]), float(o["lon"]), o.get("addr"))
            m = re.search(r"\s[-–—|]\s*([a-z][a-z .'-]{3,40})$", _fold(o.get("name")))
            if m:
                towns = sorted(set(towns) | {m.group(1).strip()})
        kin = same or distinctive(o["name"], set()) == distinctive(venue.get("name"), set())
        if kin and near:
            continue                       # the same place under two names ("Stout NYC FiDi" / "... Financial District")
        others.append({"venue_id": o["venue_id"], "name": o["name"], "addr": o.get("addr"), "phones": o["phones"],
                       "same": same, "kin": kin, "towns": towns, "near": near})
    own: set[str] = set()
    if lat is not None:
        own |= set(tiers.venue_towns(lat, lon, venue.get("addr")))
        try:
            own |= {n for n in layers.place_terms(lat, lon, venue.get("addr")).get("names") or () if n}
        except Exception:  # noqa: BLE001 - an older map layer: the towns alone
            pass
    # the venue's own places no sibling branch shares: naming one names this branch
    shared = {x for o in others for x in o["towns"]}
    own_distinct = sorted(x for x in own if x not in shared and len(x) >= 5)
    # the sibling towns that are also the venue's own are not another place
    for o in others:
        o["towns"] = [x for x in o["towns"] if x not in own]
    branchy = bool(any(o["same"] for o in others) or tiers.multi_branch(con, venue))
    return {"others": others, "own_places": sorted(own), "own_distinct": own_distinct, "branchy": branchy}


def venue_of(con, venue_id: str) -> dict:
    from . import tiers
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    v = dict(v) if v else {"venue_id": venue_id}
    ph = [r[0] for r in con.execute("SELECT value FROM venue_facts WHERE venue_id=? AND field='phone'", (venue_id,))]
    v["phones"] = tiers.phones_of(*ph)
    return v


_CTX: dict[tuple, tuple[float, dict]] = {}


def _context_memo(con, venue: dict, url: str | None) -> dict:
    """context() kept per (database, venue, site, address) for SITE_TTL_S: one ingest writes many rows of one venue."""
    from . import store, tiers
    k = (str(store.DB), venue.get("venue_id"), tiers.site_key(url), venue.get("addr"))
    got = _CTX.get(k)
    if got is None or time.monotonic() - got[0] > SITE_TTL_S:
        if len(_CTX) > SITE_MAX:
            _CTX.clear()
        _CTX[k] = got = (time.monotonic(), context(con, venue, url))
    return got[1]


def judge_stored(con, did: str, text: str | None, url: str | None, venue: dict | None = None,
                 quote: str | None = None, causes: tuple = DEFAULT_CAUSES) -> tuple[str, str] | None:
    """judge() for a stored row on a page text. Reads only."""
    if venue is None:
        r = con.execute("SELECT venue_id FROM deals WHERE deal_id=?", (did,)).fetchone()
        if not r or not r[0]:
            return None
        venue = venue_of(con, r[0])
    ctx = dict(_context_memo(con, venue, url))
    ctx["quote"] = quote
    return judge(text, url, venue, ctx, causes)


# ------------------------------------------------------------------------------------------------ marks and holds
def _mark_of(v) -> dict:
    """A stored mark as a dict ({} when it is not one)."""
    try:
        m = json.loads(v)
    except (TypeError, ValueError):
        return {}
    return m if isinstance(m, dict) else {}


def _mark(con, did: str, cause: str, why: str, url: str, by: str, at: str | None = None) -> str:
    from . import store
    v = json.dumps({"cause": cause, "why": why[:200], "url": url, "at": at or store.now_iso(), "by": by,
                    "rules": RULES})
    _holds.put(con, HOLD_KEY, did, v)                     # (plan PR 21) the typed hold table
    return v


MARKED = {"n": 0, "last": None}     # rows the write point held in this process


def after_write(con, did: str, page_text: str | None, page_url: str | None, quote: str | None = None) -> str | None:
    """The write point's step, after the row is stored from `page_url`: a row whose cited page (tiers.cited) is this
    page and names another location gets the mark; a row judged again on this page and found the venue's loses it.
    A row with an owner decision on file is left alone. Returns the cause, or None. Writes meta only; the caller
    commits."""
    from . import not_deal, store, tiers
    if not on() or not did or not page_text or not page_url:
        return None
    k = HOLD_KEY + did
    prev = _holds.row_key(con, k)
    pm = _mark_of(prev[0]) if prev is not None else {}
    e = tiers.cited(store.deal_evidence(con, [did]).get(did, [])) or {}
    if e.get("url") != page_url:
        if prev is not None and pm.get("url") != e.get("url"):
            _holds.drop_key(con, k)     # (review) the row cites another page now: re-judged
        return None                                              # there when it is next written from it
    got = judge_stored(con, did, page_text, page_url, quote=quote or e.get("quote"))
    if got is None:
        # (review) a mark the job set for a cause the write point does not judge (--cause sibling_contact) is kept
        if prev is not None and pm.get("url") == page_url and pm.get("cause") in DEFAULT_CAUSES:
            _holds.drop_key(con, k)
        return None
    if not_deal._owner_decided(con, [did]):
        return None
    if pm.get("url") != page_url:
        _mark(con, did, got[0], got[1], page_url, "write")
        MARKED["n"] += 1
        MARKED["last"] = f"{did}: {got[0]}: {got[1][:120]}"
    return got[0]


def holds(con, deal_ids: list[str]) -> dict[str, tuple[str, str]]:
    """{deal_id: (cause, when marked)} of the marked rows that still cite the marked page. {} when off. Reads only."""
    from . import store, tiers
    if not on() or not deal_ids:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        try:
            marks = _holds.many(con, HOLD_KEY, chunk)                    # (plan PR 21) the typed hold table
        except Exception as e:  # noqa: BLE001 - a store without the hold table: no such hold
            if not store.absent(e):
                raise                   # (2026-12-22) unread holds are not "no holds": a held row could be served
            return {}
        if not marks:
            continue
        ev = store.deal_evidence(con, list(marks))
        for did, v in marks.items():
            m = _mark_of(v)
            if not m:
                continue
            if (tiers.cited(ev.get(did, [])) or {}).get("url") != m.get("url"):
                continue
            out[did] = (str(m.get("cause") or ""), str(m.get("at") or ""))
    return out


# ------------------------------------------------------------------------------------------------ the store-only job
def _snapshots(con, urls: set[str]) -> dict[str, str]:
    """{url: text} the newest stored text of each url: its page_snapshot, or (2026-12-07, "Venue page store") the
    page store's text (page_read) when that was read later. Reads only."""
    from . import lineage, page_store
    newest: dict[str, str] = {}
    when: dict[str, str] = {}
    chars: dict[str, int] = {}
    for u, h, at, ch in con.execute("SELECT url, hash, at, chars FROM page_snapshot WHERE url IS NOT NULL ORDER BY at"):
        if u in urls:
            newest[u], when[u], chars[u] = h, str(at or ""), ch
    for u, (h, at, _first, ch) in page_store.index(con).items():
        if u in urls and str(at or "") > when.get(u, "") and page_store.prefer(ch, chars.get(u)):
            newest[u], when[u] = h, str(at or "")
    out = {}
    for u, h in newest.items():
        try:
            t = lineage.snapshot_text(con, h)
        except Exception:  # noqa: BLE001 - an unreadable snapshot: the row is not judged
            t = None
        if t:
            out[u] = t
    return out


def _cache_pages(paths: list[str] | None) -> dict[str, str]:
    """{url: text} of --pages caches (tables `page (url, text, at)`, the shape `jobs tiers --save-pages` writes)."""
    import sqlite3
    out: dict[str, str] = {}
    for p in paths or ():
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        for u, t in c.execute("SELECT url, text FROM page"):
            if u and t and u not in out:
                out[u] = t
        c.close()
    return out


def plan(con, ids: list[str] | None = None, pages: list[str] | None = None, causes: tuple = DEFAULT_CAUSES) -> dict:
    """Every active venue row whose cited page (tiers.cited; its newest stored snapshot, or a --pages cache) names
    another location and none of the venue's identity, and no mark holds yet: {rows: [{deal_id, venue_id, title,
    url, cause, why, served, pdf}], counts, counts_served, ...}. `served`: served today (a tier other than unserved,
    no other hold). Rows with an owner decision on file are skipped (counted). Reads only."""
    from collections import Counter
    from . import doubt, not_deal, store, tiers
    where = "" if not ids else f" AND deal_id IN ({','.join('?' * len(ids))})"
    rows = {r["deal_id"]: dict(r) for r in con.execute(
        f"SELECT deal_id, venue_id, title FROM deals WHERE status='active' AND scope='venue' AND "
        f"COALESCE(found_by,'') != ?{where}", [tiers.OSM_FOUND_BY] + list(ids or []))}
    ev = store.deal_evidence(con, list(rows))
    cit = {did: (tiers.cited(ev.get(did, [])) or {}) for did in rows}
    urls = {c.get("url") for c in cit.values() if c.get("url")}
    texts = _cache_pages(pages)
    texts.update({u: t for u, t in _snapshots(con, urls - set(texts)).items()})
    marked = {d: _mark_of(v) for d, v in _holds.every(con, HOLD_KEY).items()}
    vmemo: dict[str, dict] = {}
    cmemo: dict[tuple, dict] = {}
    hits: dict[str, tuple[str, str]] = {}
    no_page = 0
    for did, r in rows.items():
        c = cit[did]
        u = c.get("url")
        if not u or u not in texts:
            no_page += 1
            continue
        v = vmemo.get(r["venue_id"])
        if v is None:
            v = vmemo[r["venue_id"]] = venue_of(con, r["venue_id"])
        ck = (r["venue_id"], tiers.site_key(u))
        ctx = cmemo.get(ck)
        if ctx is None:
            ctx = cmemo[ck] = context(con, v, u)
        got = judge(texts[u], u, v, {**ctx, "quote": c.get("quote")}, causes)
        if got and got[0] in causes:
            hits[did] = got
    owner = not_deal._owner_decided(con, hits)
    base = tiers.load(con, list(hits), hold=False) if hits else {}
    served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
    other = doubt.doubts(con, list(served)) if served else {}
    served -= {d for d, why in other.items() if why != REASON}
    out, skipped, already = [], Counter(), 0
    for did, (cause, why) in hits.items():
        if did in owner:
            skipped["owner_decided"] += 1
            continue
        if did in marked:
            already += 1
            continue
        u = cit[did]["url"]
        out.append({"deal_id": did, "venue_id": rows[did]["venue_id"], "title": rows[did]["title"], "url": u,
                    "cause": cause, "why": why, "served": did in served, "pdf": is_pdf(u)})
    # (review) a mark on a row the rules no longer hold on the page it cites (the page now names the venue, a rules
    # change), or on a page the row no longer cites: lifted by --apply (logged, undone by --undo). A mark of a cause
    # this run does not judge is left
    lifts = []
    for did, m in marked.items():
        if did not in rows or did in hits or m.get("cause") not in causes:
            continue
        u = cit[did].get("url")
        if u == m.get("url") and u not in texts:
            continue                       # no stored text to judge it on: left as it is
        lifts.append({"deal_id": did, "cause": m.get("cause"), "url": m.get("url"),
                      "why": "page no longer cited" if u != m.get("url") else "the rules no longer hold it"})
    cnt = Counter(o["cause"] for o in out)
    cnt_s = Counter(o["cause"] for o in out if o["served"])
    return {"rows": out, "counts": dict(cnt), "counts_served": dict(cnt_s), "rows_marked": len(out),
            "rows_marked_served": sum(cnt_s.values()), "served_pdf": sum(1 for o in out if o["served"] and o["pdf"]),
            "marked_already": already, "lifts": lifts, "rows_lifted": len(lifts), "skipped": dict(skipped),
            "no_page": no_page,
            "active_venue_rows": len(rows)}


def apply(con, p: dict, log: str) -> dict:
    """Mark every planned row (meta HOLD_KEY + id), one JSON line each to `log` (a new file). The row, its evidence,
    tags and deal_change history are not touched. Caller holds the locks; commits."""
    from collections import Counter
    from . import store
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            did, k = o["deal_id"], HOLD_KEY + o["deal_id"]
            if _holds.get_key(con, k) is not None:
                done["marked_since"] += 1
                continue
            v = _mark(con, did, o["cause"], o["why"], o["url"], SOURCE)
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": did, "key": k, "before": None,
                                "after": v, "cause": o["cause"], "served": o["served"]}) + "\n")
            done[o["cause"]] += 1
            done["rows"] += 1
        for o in p.get("lifts") or ():
            k = HOLD_KEY + o["deal_id"]
            prev = _holds.row_key(con, k)
            if prev is None or _mark_of(prev[0]).get("url") != o["url"]:
                continue
            _holds.drop_key(con, k)
            f.write(json.dumps({"kind": "lift", "at": store.now_iso(), "deal_id": o["deal_id"], "key": k,
                                "before": prev[0], "after": None, "why": o["why"]}) + "\n")
            done["lifted"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Remove every mark of `log` that is still the one --apply wrote (a mark replaced since is left, counted), and put
    back every mark it lifted (unless one has been set since). Commits."""
    from collections import Counter
    from . import store
    done = Counter()
    with open(log) as f:
        entries = [json.loads(x) for x in f if x.strip()]
    for e in reversed(entries):
        if e.get("kind") == "lift":
            if _holds.get_key(con, e["key"]) is None:
                _holds.put_key(con, e["key"], e["before"])
                done["relifted"] += 1
            else:
                done["changed_since"] += 1
            continue
        if e.get("kind") != "apply":
            continue
        now = _holds.row_key(con, e["key"])
        if now is None or now[0] != e["after"]:
            done["changed_since"] += 1
            continue
        _holds.drop_key(con, e["key"])
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("hold-other-location", help="(2026-12-07, atlas/other_location.py) store-only: hold rows whose "
                                                   "cited page or PDF is another location's or outlet's and prints "
                                                   "none of this venue's identity; dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--cause", dest="causes", action="append", choices=CAUSES, help="only these causes (repeatable)")
    x.add_argument("--pages", action="append", default=None, help="a stored page cache (table page(url, text, at)) "
                                                                  "read before the snapshots (repeatable)")
    x.add_argument("--report", default=None, help="write every planned row to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    causes = tuple(a.causes or DEFAULT_CAUSES)
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"other-location-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "causes": list(causes), "switch_on": on()}
    if mode == "dry-run":
        p = plan(con, pages=a.pages, causes=causes)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res.update({k: v for k, v in p.items() if k not in ("rows", "lifts")})
        res["sample"] = [{"deal_id": o["deal_id"], "title": str(o["title"])[:70], "cause": o["cause"],
                          "why": o["why"][:120]} for o in p["rows"][:15]]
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
                p = plan(con, pages=a.pages, causes=causes)                 # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "planned_served": p["counts_served"],
                            "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
