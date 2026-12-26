"""The typed query: an ask as ontology ids instead of words (docs/ONTOLOGY.md step 3; 2026-12-04).

A natural-language ask is read by rule into an intent (intent.parse) and run by search.search. This module is the
same ask as data an agent can read, correct and send back: every value is an id `describe_ontology` lists.

    {"near": {"lat": 40.7265, "lon": -73.9815} | {"place": "East Village, New York"},  "radius_m": 1600,
     "at": "2026-12-10T17:00",                  the moment the answer is for (ISO, or "thu 5pm"); default now
     "open_only": true,                         only offers on at that moment
     "dish": ["cheeseburger"],                  Dish ids; "relation" keeps rows by how they relate to the asked dish
     "relation": ["exact", "narrower"],         (the default: the dish itself; add "broader" for what an ask also takes)
     "filling": {"slider sandwich": "pulled pork"},   the filling said with a dish whose kinds differ by it
     "cuisine": [...], "diet": [...], "category": [...], "daypart": [...], "deal_type": [...], "channel": [...],
     "audience": [...],                         facet ids
     "max_price": 10, "max_price_strict": false,
     "venue": ["node/1"], "brand": ["mcdonalds"],          only these places / chains
     "exclude": {"dish": [...], "cuisine": [...], "category": [...], "venue": [...], "brand": [...],
                 "offers": [dish ids]},        dish: the ask is not for it (a row only on it goes); offers: no row
                                                that offers it at all
     "tier": ["confirmed"], "trust": ["confirmed", "corroborated"],
     "style": ["cheap", "quick"],               the parser's soft readings ("cheap", "something quick", "a slice")
     "everyday": "exclude", "limit": 10, "exclude_ids": [...]}

    schema()                     the shape above as data, with every enumeration (served in describe_ontology)
    validate(q)                  a caller's query -> the normalised one; ValueError in plain words otherwise
    to_intent(q, local_now)      -> the intent dict search.search runs (the same dict intent.parse makes)
    from_intent(intent, ...)     -> the typed query of a natural-language ask: `understood.query`
    hints(unread)                for words the rules did not read: the nearest vocabulary ids, and what to do

One engine: nothing here ranks or filters. to_intent builds the dict the parser would have built and search.search
runs it; the few typed-only filters (venue, brand, tier, trust, relation, open_only) are applied inside search.search
(`_typed`), so a typed query and the ask it came from cannot drift apart. No model call, no I/O.
"""
from __future__ import annotations

import difflib
import re
from datetime import datetime

from .. import who as _who
from . import ontology as _onto, store

RELATIONS = ("exact", "narrower", "broader", "contains", "near")
RELATION_DEFAULT = ("exact", "narrower")        # a typed dish is the dish itself; broader is the caller's next step
TIERS = ("confirmed", "stated")
TRUST = ("confirmed", "corroborated", "reported")
# the parser's soft readings ("cheap", "something quick", "for the family", "a slice", "deals" said outright),
# with the effect the words have in an ask: most only order what fits; `cheap` also leaves out what costs more than
# cheap eats do, `by_slice` whole pies, `offers_only` plain everyday prices (review of step 3: they were documented
# as "never a filter", and cheap took 19 pizza rows to 12).
STYLE = {"cheap": "cheap", "quick": "quick", "sit_down": "sit_down", "group": "group", "couple": "couple",
         "by_slice": "by_slice", "offers_only": "deal_words"}
MEALS = ("breakfast", "brunch", "lunch", "dinner")
MAX_IDS = 12                    # ids per list
MAX_LIMIT = 25
MAX_EXCLUDE_IDS = 600           # search.MAX_EXCLUDE: a `next` of this tool is never refused by the tool itself
_ID = re.compile(r"[\w ./:'&+,()!-]{1,120}")       # ids as the store writes them: no markup, no control characters


def _ids(facet: str) -> list[str]:
    if facet == "dish":
        return list(_onto.DISH)
    if facet == "diet":
        return list(_onto.DIETS)
    if facet == "cuisine":
        return [e["id"] for e in _onto.entries("cuisine") if e["id"] not in _onto.DIETS]
    if facet == "daypart":
        return list(store.DAYPARTS)
    if facet == "category":
        return list(store.CATEGORIES)
    return [e["id"] for e in _onto.entries(facet)]


# typed key -> the intent key it fills (cuisine and diet share one, as the parser has it)
FACETS = {"dish": "items", "cuisine": "cuisines", "diet": "cuisines", "category": "categories", "daypart": "dayparts",
          "deal_type": "deal_types", "channel": "channels", "audience": "audiences"}
EXCLUDE = {"dish": "items", "cuisine": "cuisines", "category": "categories"}       # what intent `exclude` holds
# (2026-12-08, plan PR 13: deals_near's typed filter) what kind of place, chain or local, conditions to avoid: judged on
# each row before ranking (search.search `_typed`), like venue / brand
VENUE_KINDS = {"bar": ("bar", "pub", "biergarten", "brewery", "nightclub"), "pub": ("pub",), "brewery": ("brewery",),
               "restaurant": ("restaurant", "food_court"), "cafe": ("cafe", "ice_cream"), "fast_food": ("fast_food",),
               "nightclub": ("nightclub",)}
CHAIN = ("chain", "local")
# a condition to avoid -> the gates (tags) and typed condition kinds (atlas/conditions.py) that state it
AVOID = {"min_spend": (("min_spend",), ("min_spend",)), "membership": (("membership", "loyalty", "card"), ()),
         "app": (("app",), ()), "code": (("code",), ()), "purchase_required": ((), ("with_purchase",)),
         "dine_in_only": (("dine_in",), ("dine_in_only",)), "new_customer": (("new_customer",), ()),
         "restricted_audience": (("student", "senior", "military", "kids"), ("audience",)),
         "takeout_only": (("pickup_only", "delivery_only"), ())}        # (and the channel column: search._typed_ok)
KEYS = ("near", "radius_m", "at", "open_only", *FACETS, "relation", "filling", "max_price", "max_price_strict", "venue", "brand",
        "exclude", "tier", "trust", "style", "everyday", "limit", "exclude_ids", "venue_kind", "chain", "avoid",
        *_who.KEYS)


def schema() -> dict:
    """The typed query as data for agents (describe_ontology `query`): each key, what it means, its allowed ids."""
    en = lambda f: {"type": "list", "of": f"{f} id", "ids": _ids(f)}  # noqa: E731
    return {
        "tool": "query_deals(query) / GET /v2/query?query=<JSON>",
        "note": "Every key is optional except near. A natural-language ask (deals_near_me, /v2/deals) answers with "
                "understood.query: the typed query its words were read into; edit it and send it here. Returns only "
                "rows that fit: no `also`, no alternatives. Dish ids: describe_ontology section=dishes.",
        "keys": {
            "near": {"type": "object", "one_of": [{"lat": "number", "lon": "number"}, {"place": "a neighbourhood, "
                     "city or ZIP (resolved as place= of /v2/deals)"}], "required": True},
            "radius_m": {"type": "number", "range": [100, 8000],
                         "default": "1600, widened once to 2500 when thin; nothing beyond the circle is returned"},
            "at": {"type": "string", "description": "the moment the answer is for: ISO 8601 or words (\"thu 5pm\"); "
                                                    "default now"},
            "open_only": {"type": "boolean",
                          "description": "only rows whose when.status is on_now / on_then at that moment (a row "
                                         "with status unconfirmed is left out). Default: "
                                         "every row that fits, on-now first, each labelled with when it runs"},
            "dish": {"type": "list", "of": "Dish id", "count": len(_onto.DISH),
                     "description": "an offer on the dish or a narrower one; ids: section=dishes"},
            "relation": {"type": "list", "ids": list(RELATIONS), "default": list(RELATION_DEFAULT),
                         "description": "keep rows by match.relation to the asked dish: exact (the dish itself), "
                                        "narrower (a kind of it), broader (the dish it is a kind of or a sibling "
                                        "kind, where an ask takes it: a plain or a smash burger for cheeseburger), "
                                        "contains (a bundle holding it), near (its diet only nearly said). Default: "
                                        "exact and narrower. All five: everything an ask in words takes (each row "
                                        "labelled), which is what understood.query states"},
            "filling": {"type": "object", "description": "{dish id: words}: the filling said with a dish whose kinds "
                        "differ by it (\"pulled pork\" sliders); only rows whose line for the dish holds the words"},
            **{f: en(f) for f in ("cuisine", "diet", "category", "daypart", "deal_type", "channel", "audience")},
            "max_price": {"type": "number", "range": [0, 500], "description": "price cap for the asked thing"},
            "max_price_strict": {"type": "boolean", "description": "true: below the cap; false (default): at or below"},
            "venue": {"type": "list", "of": "Venue id", "description": "only offers at these venues (`venue.ref.id`)"},
            "brand": {"type": "list", "of": "Brand id", "description": "only offers of or at these chains"},
            "exclude": {"type": "object", "keys": {
                "dish": "Dish ids the ask is not for: a row whose only dish is one of them is left out (\"not pizza\")",
                "offers": "Dish ids: no row that offers one of them at all (\"anything else?\" after sushi)",
                "cuisine": "cuisine or diet ids", "category": "category ids", "venue": "Venue ids", "brand": "Brand ids"}},
            "tier": {"type": "list", "ids": list(TIERS),
                     "description": "Deal.tier as served: confirmed (on the venue's own page, read by us) or stated "
                                    "(a lead). A chain offer has no tier and is left out when this is set"},
            "trust": {"type": "list", "ids": list(TRUST), "description": "how the offer was established"},
            "style": {"type": "list", "ids": list(STYLE),
                      "description": "the parser's soft readings, with the effect the words have in an ask: quick, "
                                     "sit_down, group and couple order what fits; cheap also leaves out what is "
                                     "not cheap, by_slice whole pies, offers_only plain everyday prices"},
            "everyday": {"type": "string", "ids": ["include", "exclude"], "description": "exclude: no always-on rows"},
            "venue_kind": {"type": "list", "ids": list(VENUE_KINDS),
                           "description": "only offers at these kinds of place (the map's amenity; bar includes pubs, "
                                          "breweries, beer gardens and nightclubs)"},
            "chain": {"type": "string", "ids": list(CHAIN),
                      "description": "chain: national chain offers and chain branches only; local: neither"},
            "avoid": {"type": "list", "ids": list(AVOID),
                      "description": "leave out offers that STATE this condition; an offer that states none is kept "
                                     "(its conditions are not known to be absent)"},
            **{k: {"type": "integer" if k == "group_size" else "boolean", "description": _who.SAY[k]} for k in _who.KEYS},
            "limit": {"type": "integer", "range": [1, MAX_LIMIT]},
            "exclude_ids": {"type": "list", "of": "deal id", "description": "rows already shown (the answer's `next`)"},
        },
        "returns": "{query, say, location, coverage, deals[], chains[], objects[], links[], next?}: deals and chains "
                   "are the rows of /v2/deals (with ref, venue.ref, match, when); objects are the typed objects "
                   "behind them (Deal / ChainOffer, Venue, Dish) with provenance; links join them by ref",
    }


def _near_ids(word: str, pool: list[str], n: int = 4, cutoff: float = 0.72) -> list[str]:
    w = word.lower().strip()
    if w.endswith("free"):                           # "nut free" is an allergy, never a slip for "gluten free"
        pool = [p for p in pool if not p.endswith("free") or p == w]
    # the id itself, or a word of it that is this word but for an ending ("burrito" for "burritos"); then close
    # spellings. Kept tight: "free" is no "Misty Freeze", "chain" no "chai" (review of step 3)
    got = [p for p in pool if w and (w == p or any(x == w or (len(w) >= 5 and x.startswith(w) and len(x) - len(w) <= 2)
                                                  for x in p.split()))][:n]
    for p in difflib.get_close_matches(w, pool, n=n, cutoff=cutoff):
        if p not in got:
            got.append(p)
    return got[:n]


def _key(k) -> str:
    """A caller's key as it may be said back in an error: its plain characters, at most 40."""
    return re.sub(r"[^\w.-]", "?", str(k))[:40] or "?"


def _list(q: dict, key: str, where: str = "") -> list[str]:
    v = q.get(key)
    if v is None or v == "" or v == []:
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")] if key not in ("venue", "brand", "exclude_ids") or "," in v else [v]
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"{where}{key} is a list of ids")
    cap = MAX_EXCLUDE_IDS if key == "exclude_ids" else MAX_IDS
    if len(v) > cap:
        raise ValueError(f"{where}{key} takes at most {cap} ids")
    out = []
    for x in v:
        if not isinstance(x, str) or not _ID.fullmatch(x.strip() or "\x00"):
            raise ValueError(f"{where}{key} is a list of ids (plain strings)")
        if x.strip() not in out:
            out.append(x.strip())
    return out


def _enum(q: dict, key: str, facet: str, where: str = "") -> list[str]:
    got = _list(q, key, where)
    pool = _ids(facet)
    low = {p.lower(): p for p in pool}
    out = []
    for x in got:
        hit = low.get(x.lower())
        if hit is None:
            close = _near_ids(x, pool)
            raise ValueError(f"unknown {facet} id '{x[:40]}' in {where}{key}"
                             + (f"; closest: {', '.join(close)}" if close else "")
                             + (". Dish ids: describe_ontology section=dishes" if facet == "dish" else
                                f". {facet} ids: {', '.join(pool[:30])}" if len(pool) <= 30 else ""))
        if hit not in out:
            out.append(hit)
    return out


def _flag(q: dict, key: str) -> bool | None:
    v = q.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
        return v.strip().lower() in ("true", "1", "yes")
    raise ValueError(f"{key} is true or false")


def _num(v, key: str, lo: float, hi: float, integer: bool = False):
    if v is None or v == "":
        return None
    try:
        if isinstance(v, bool):
            raise ValueError
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{key} is a number") from None
    if x != x or x < lo or x > hi:
        raise ValueError(f"{key} is between {lo:g} and {hi:g}")
    if integer:
        if x != int(x):
            raise ValueError(f"{key} is a whole number")
        return int(x)
    return x


def validate(q, max_radius_m: float = 8000) -> dict:
    """A caller's typed query -> the normalised one (only the keys that say something, ids in their canonical
    spelling). ValueError with a plain message for anything else: an unknown key names the valid ones, an unknown id
    names the closest ones. `near` is checked for shape only (public.query_deals resolves a place)."""
    if not isinstance(q, dict):
        raise ValueError("query is a JSON object, e.g. {\"near\": {\"lat\": 40.73, \"lon\": -73.98}, \"dish\": [\"burger\"]}")
    unknown = sorted(_key(k) for k in q if k not in KEYS)
    if unknown:
        tip = ""
        for k in unknown:
            close = difflib.get_close_matches(k, KEYS, n=1, cutoff=0.6)
            if close:
                tip = f" Did you mean {close[0]}?"
                break
        if {"q", "words", "text"} & set(unknown):
            tip = " Words go to deals_near_me (its answer's understood.query is the typed query)."
        raise ValueError(f"query does not take {', '.join(unknown[:5])}. Keys: {', '.join(KEYS)}.{tip}")
    near = q.get("near")
    if not isinstance(near, dict) or not near:
        raise ValueError("near is required: {\"lat\": .., \"lon\": ..} or {\"place\": \"a neighbourhood, city or ZIP\"}")
    bad = sorted(_key(k) for k in near if k not in ("lat", "lon", "place"))
    if bad:
        raise ValueError(f"near does not take {', '.join(bad[:5])}: it is {{lat, lon}} or {{place}} (radius_m is a key "
                         "of the query)")
    out: dict = {"near": {}}
    lat, lon = _num(near.get("lat"), "near.lat", -90, 90), _num(near.get("lon"), "near.lon", -180, 180)
    if (lat is None) != (lon is None):
        raise ValueError("near takes both lat and lon, or place")
    if lat is not None:
        out["near"].update(lat=lat, lon=lon)
    place = near.get("place")
    if place not in (None, ""):
        if lat is not None:
            raise ValueError("near takes lat and lon, or place, not both")
        if not isinstance(place, str) or len(place) > 120:
            raise ValueError("near.place is a place name of at most 120 characters")
        out["near"]["place"] = place.strip()
    if not out["near"]:
        raise ValueError("near is required: {\"lat\": .., \"lon\": ..} or {\"place\": \"a neighbourhood, city or ZIP\"}")
    r = _num(q.get("radius_m"), "radius_m", 100, max_radius_m)
    if r is not None:
        out["radius_m"] = r
    at = q.get("at")
    if at not in (None, ""):
        if not isinstance(at, str) or len(at) > 40:
            raise ValueError("at is a time: ISO 8601 (\"2026-12-10T17:00\") or words (\"thu 5pm\")")
        out["at"] = at.strip()
    if _flag(q, "open_only"):
        out["open_only"] = True
    for f in FACETS:
        ids = _enum(q, f, f)
        if ids:
            out[f] = ids
    rel = _list(q, "relation")
    if rel:
        badr = [x for x in rel if x not in RELATIONS]
        if badr:
            raise ValueError(f"unknown relation '{badr[0][:40]}'; one of {', '.join(RELATIONS)}")
        if not out.get("dish"):
            raise ValueError("relation filters how a row relates to an asked dish: it needs dish")
    if out.get("dish"):
        out["relation"] = [x for x in RELATIONS if x in rel] if rel else list(RELATION_DEFAULT)
    fill = q.get("filling")
    if fill not in (None, "", {}):
        if not isinstance(fill, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in fill.items()):
            raise ValueError("filling is an object {dish id: words}, e.g. {\"slider sandwich\": \"pulled pork\"}")
        got = {}
        for k, v in fill.items():
            if k not in (out.get("dish") or ()):
                raise ValueError(f"filling names '{_key(k)}', which is not in dish")
            if _onto.DISH[k].get("inner") is not True:
                raise ValueError(f"'{k}' is not a dish whose kinds differ by filling; say the kind as its own dish id")
            if not re.fullmatch(r"[a-zñáéíóúü' -]{2,40}", v.strip(), re.I):
                raise ValueError("a filling is one or a few plain words")
            got[k] = v.strip().lower()
        out["filling"] = got
    p = _num(q.get("max_price"), "max_price", 0.01, 500)
    if p is not None:
        out["max_price"] = p
        if _flag(q, "max_price_strict"):
            out["max_price_strict"] = True
    elif _flag(q, "max_price_strict") is not None:
        raise ValueError("max_price_strict goes with max_price")
    for k in ("venue", "brand"):
        ids = _list(q, k)
        if ids:
            out[k] = ids
    ex = q.get("exclude")
    if ex not in (None, "", {}):
        if not isinstance(ex, dict):
            raise ValueError("exclude is an object: {dish, cuisine, category, venue, brand}, each a list of ids "
                             "(rows already shown go in exclude_ids)")
        bad = sorted(_key(k) for k in ex if k not in (*EXCLUDE, "offers", "diet", "venue", "brand"))
        if bad:
            raise ValueError(f"exclude does not take {', '.join(bad[:5])}: its keys are dish, offers, cuisine, diet, "
                             "category, venue, brand")
        got = {}
        for k, f in (("dish", "dish"), ("offers", "dish"), ("category", "category")):
            ids = _enum(ex, k, f, "exclude.")
            if ids:
                got[k] = ids
        both = {x.lower(): x for x in [*_ids("cuisine"), *_ids("diet")]}
        cu = []
        for x in [*_list(ex, "cuisine", "exclude."), *_list(ex, "diet", "exclude.")]:
            if x.lower() not in both:
                close = _near_ids(x, list(both.values()))
                raise ValueError(f"unknown cuisine or diet id '{x[:40]}' in exclude"
                                 + (f"; closest: {', '.join(close)}" if close else ""))
            cu.append(both[x.lower()])
        if cu:
            got["cuisine"] = list(dict.fromkeys(cu))
        for k in ("venue", "brand"):
            ids = _list(ex, k, "exclude.")
            if ids:
                got[k] = ids
        if got:
            out["exclude"] = got
    for k, allowed in (("tier", TIERS), ("trust", TRUST), ("style", tuple(STYLE))):
        ids = _list(q, k)
        badv = [x for x in ids if x not in allowed]
        if badv:
            raise ValueError(f"unknown {k} '{badv[0][:40]}'; one of {', '.join(allowed)}")
        if ids and (k == "style" or set(ids) != set(allowed)):
            out[k] = [x for x in allowed if x in ids]
    ev = q.get("everyday")
    if ev not in (None, "", "include"):
        if ev != "exclude":
            raise ValueError("everyday is \"include\" (default) or \"exclude\"")
        out["everyday"] = "exclude"
    for k, allowed in (("venue_kind", tuple(VENUE_KINDS)), ("avoid", tuple(AVOID))):
        ids = _list(q, k)
        badv = [x for x in ids if x not in allowed]
        if badv:
            raise ValueError(f"unknown {k} '{badv[0][:40]}'; one of {', '.join(allowed)}")
        if ids:
            out[k] = [x for x in allowed if x in ids]
    ch = q.get("chain")
    if ch not in (None, "", "any"):
        if ch not in CHAIN:
            raise ValueError("chain is \"chain\" or \"local\"")
        out["chain"] = ch
    out.update(_who.read(*(q.get(k) for k in _who.KEYS)))
    lim = _num(q.get("limit"), "limit", 1, MAX_LIMIT, integer=True)
    if lim is not None:
        out["limit"] = lim
    ids = _list(q, "exclude_ids")
    if ids:
        out["exclude_ids"] = ids
    return out


def to_intent(q: dict, local_now: datetime) -> dict:
    """The intent dict search.search runs for a validated typed query: exactly what intent.parse builds for the same
    ask said in words (its defaults come from parsing no words at `local_now`). The moment (`at`) is not in it: the
    caller passes it as search's `when`."""
    from . import intent as _intent
    out = _intent.parse("", local_now)
    for f, k in FACETS.items():
        if f == "daypart" or not q.get(f):
            continue
        out[k] = list(dict.fromkeys([*out[k], *q[f]]))
    if q.get("daypart"):
        out["dayparts"], out["daypart_source"] = list(q["daypart"]), "text"
        meal = [d for d in q["daypart"] if d in MEALS]
        out["meal"] = meal[0] if meal else None
    if q.get("max_price") is not None:
        out["max_price"], out["max_price_strict"] = float(q["max_price"]), bool(q.get("max_price_strict"))
    ex = q.get("exclude") or {}
    got = {k: list(ex[f]) for f, k in EXCLUDE.items() if ex.get(f)}
    if got:
        out["exclude"] = got
    if q.get("chain"):
        out["chain"] = q["chain"]
    if q.get("filling"):
        out["fillings"] = dict(q["filling"])
    for s in q.get("style") or ():
        out[STYLE[s]] = True
    _who.apply(out, q.get("group") or out.get("group"), q.get("group_size"), q.get("family"))
    if out["by_slice"] and "pizza" not in out["items"]:
        out["by_slice"] = False
    # a diet said with a dish is said back with it, as the parser does ("no vegan burger deals")
    diets = [c for c in out["cuisines"] if c in _onto.DIETS]
    for c in out["items"] if diets else ():
        out["item_words"][c] = f"{diets[0]} {c}"
    out["mode"] = _intent.mode_of(out)
    return out


def from_intent(intent: dict, lat: float, lon: float, *, radius_m: float | None = None, at: datetime | None = None,
                venues=(), brands=(), not_venues=(), not_brands=(), not_offers=(), everyday: str | None = None,
                limit: int | None = None, exclude_ids=()) -> dict:
    """The typed query of a parsed ask (`understood.query`): what to_intent turns back into the same intent. radius_m,
    at and limit only when the caller (or the words) set them, so sending the query again means the same ask, now.
    venues / brands: a venue or chain the words named; not_venues / not_brands: the ones they ruled out;
    not_offers: dishes no row may offer at all ("anything else?" after an item)."""
    q: dict = {"near": {"lat": round(float(lat), 5), "lon": round(float(lon), 5)}}
    if radius_m:
        q["radius_m"] = int(radius_m)
    if at is not None:
        q["at"] = at.isoformat(timespec="minutes")
    items = [i for i in intent.get("items") or [] if i in _onto.DISH]
    if items:
        q["dish"] = items
        q["relation"] = list(RELATIONS)          # an ask takes every relation, each row labelled
    fill = {k: v for k, v in (intent.get("fillings") or {}).items() if k in items and v}
    if fill:
        q["filling"] = fill
    cu = list(intent.get("cuisines") or [])
    if [c for c in cu if c not in _onto.DIETS]:
        q["cuisine"] = [c for c in cu if c not in _onto.DIETS]
    if [c for c in cu if c in _onto.DIETS]:
        q["diet"] = [c for c in cu if c in _onto.DIETS]
    if intent.get("categories"):
        q["category"] = list(intent["categories"])
    if intent.get("daypart_source") == "text" and intent.get("dayparts"):
        q["daypart"] = list(intent["dayparts"])
    for f in ("deal_type", "channel", "audience"):
        if intent.get(FACETS[f]):
            q[f] = list(intent[FACETS[f]])
    if intent.get("max_price") is not None:
        q["max_price"] = intent["max_price"]
        if intent.get("max_price_strict"):
            q["max_price_strict"] = True
    if venues:
        q["venue"] = sorted(venues)[:MAX_IDS]
    if brands:
        q["brand"] = sorted(brands)[:MAX_IDS]
    ex = intent.get("exclude") or {}
    got = {f: list(ex[k]) for f, k in EXCLUDE.items() if ex.get(k)}
    if not_offers:
        got["offers"] = [d for d in not_offers if d in _onto.DISH][:MAX_IDS]
    if not_venues:
        got["venue"] = sorted(not_venues)[:MAX_IDS]
    if not_brands:
        got["brand"] = sorted(not_brands)[:MAX_IDS]
    if got:
        q["exclude"] = got
    style = [s for s, k in STYLE.items() if intent.get(k) and k != "group"]        # (a group is its own key, who.py)
    if style:
        q["style"] = style
    q.update({k: v for k, v in (("group", intent.get("several")), ("group_size", intent.get("group_size")),
                                ("family", intent.get("family"))) if v})
    if intent.get("chain"):
        q["chain"] = intent["chain"]
    if everyday == "exclude":
        q["everyday"] = "exclude"
    if limit:
        q["limit"] = int(limit)
    if exclude_ids:
        q["exclude_ids"] = list(exclude_ids)[-MAX_EXCLUDE_IDS:]     # a paged ask: the rows already shown
    return q


_NO_HINT = frozenset("like kind sort type really very maybe stuff thing things style such also just some kinda "
                     "sorta pretty quite basically literally actually similar same way".split())
_WORD = re.compile(r"[a-zñáéíóúü][a-zñáéíóúü'’-]{2,}", re.I)


def hints(unread: str | None, typed_tool: bool = True) -> dict | None:
    """For words the rules did not read (docs/ONTOLOGY.md "When the rules do not read the ask", option A): the words,
    the nearest ids of the vocabulary for each (by spelling only: no model, no meaning), and what to do with them.
    None when nothing was unread. typed_tool: whether this server offers query_deals (a public one does not)."""
    words = [w for w in dict.fromkeys(w.lower() for w in _WORD.findall(unread or "")) if w not in _NO_HINT][:6]
    if not words:
        return None
    pools = {"dish": _ids("dish"), "cuisine": [*_ids("cuisine"), *_ids("diet")], "audience": _ids("audience"),
             "deal_type": _ids("deal_type")}
    cands = {}
    for w in words:
        got = [{"facet": f, "id": i, **({"label": _onto.label(i)} if f == "dish" and _onto.label(i) != i else {})}
               for f, pool in pools.items() for i in _near_ids(w, pool, 3, cutoff=0.9)][:4]
        if got:
            cands[w] = got
    return {"unread": words, **({"candidates": cands} if cands else {}),
            "next": "Not read into the query. For a dish, cuisine or condition, pick its id (describe_ontology; "
                    "section=dishes) and re-ask with " + ("understood.query edited (query_deals) or with " if typed_tool
                                                          else "") +
                    "the id's label in q; for a venue or place, say it with 'at' or 'near', or send place=."}
