"""Input validation for the MCP tools and the GET API, and the one entry to the Atlas search (deals_near).

Every value an internet caller can send passes through here before it reaches atlas/search.py: strings have length
caps, numbers have ranges, enums are checked. Bad input raises BadInput, which the HTTP layer turns into a 400 JSON
body and the MCP layer into a tool error; neither shows a stack trace.
"""
import contextvars
import json
import math
import os
import re
import time
from datetime import datetime

from . import directory
from . import who
from .atlas import plain as _plain

_WORDS_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar("near_words_only", default=False)   # no town lookup (_then_words)
WITH_ALTERNATIVES: contextvars.ContextVar[bool] = contextvars.ContextVar("with_alternatives", default=False)   # the website draws them

MAX_STR = 200
MAX_MONEY = 1000.0


class BadInput(ValueError):
    def __init__(self, message: str, place_text: str | None = None, **extra):
        super().__init__(message)
        self.extra = extra
        self.place_text = place_text  # the place the caller sent, for the unsupported-area say (never echoed raw)

    def body(self) -> dict:
        b = {"error": "bad_input", "message": str(self), **self.extra}
        if is_unsupported(self):
            b.update(unsupported_answer(self))
        return b


def _one_market_event(fn):
    """(2026-12-15, atlas/market.py) one outer ask banks one demand event, however many searches it runs (radius
    backoff, page fills): the last search's, when the call ends."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        from .atlas import market
        with market.ask():
            return fn(*a, **kw)
    return wrapper


def is_unsupported(e: Exception) -> bool:
    return str(e).startswith("unsupported")


def unsupported_answer(e: BadInput, place_text: str | None = None) -> dict:
    """An unsupported place gets an answer the agent can relay (UX review 7.9), not just an error: mode and error code
    `unsupported_area` and a one-line `say`: what was not found and what to send."""
    where = " ".join((place_text or getattr(e, "place_text", None) or "").split())[:40]
    say = (f"We couldn't find {chr(39) + where + chr(39) if where else 'that place'}. Add its city and state, or send a ZIP code or lat and "
           "lon.")
    return {"mode": "unsupported_area", "error": "unsupported_area", "say": say, "message": str(e)}


class NoLocation(BadInput):
    """The ask said nowhere to search (none sent, or "near me" without a position): GET /v2/deals adds an example link."""


def text(v, name: str, maxlen: int = MAX_STR, required: bool = False) -> str | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise BadInput(f"{name} is required")
        return None
    if not isinstance(v, str):
        raise BadInput(f"{name} must be a string")
    v = v.strip()
    if len(v) > maxlen:
        raise BadInput(f"{name} is longer than {maxlen} characters")
    if any(ord(c) < 32 for c in v):
        raise BadInput(f"{name} contains control characters")
    return v


def number(v, name: str, lo: float, hi: float, integer: bool = False):
    if v is None or v == "":
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise BadInput(f"{name} must be a number") from None
    if not math.isfinite(x) or x < lo or x > hi:
        raise BadInput(f"{name} must be between {lo:g} and {hi:g}")
    if integer:
        if x != int(x):
            raise BadInput(f"{name} must be a whole number")
        return int(x)
    return x


def money(v, name: str):
    return number(v, name, 0, MAX_MONEY)


def enum(v, name: str, allowed: set, default: str) -> str:
    v = text(v, name, 40)
    if v is None:
        return default
    v = v.lower()
    if v not in allowed:
        raise BadInput(f"unknown {name}; allowed: {', '.join(sorted(allowed))}")
    return v


_NOT_A_PLACE = re.compile(r"[<>{}\[\]|\\^`\"=;$%*~]|://|\bjavascript:", re.I)
_VAGUE_PLACE = re.compile(r"^(?:(?:near|around|close to|by)\s+)?(?:me|us|here|my (?:current )?(?:location|place|area|"
                          r"neighbou?rhood)|current location|nearby|around here|home|work|my (?:home|house|office|work)|"
                          r"where i am|this area|the area)$", re.I)


# ---------------------------------------------------------------- Atlas (docs/ATLAS.md): /v2/deals, deals_near_me

def geocoding_enabled() -> bool:
    """Typed places may be looked up on the map geocoder unless this server runs without outbound calls
    (DEALFINDER_PUBLIC=1 without DEALFINDER_LLM_BACKGROUND=1). A server that starts no deal search (none
    does since 2026-11-24) still understands "North Park, San Diego"."""
    # (2026-12-08, plan PR 17; owner decision item 13 default) a public server resolves places offline only: the
    # public Nominatim allows at most one request a second and warns commercial use off
    # (https://operations.osmfoundation.org/policies/nominatim/, read 2026-12-08), and a public tool can exceed that
    return os.environ.get("DEALFINDER_PUBLIC") != "1"


NEAR_PLACE_KM = 150      # a place= sent together with lat/lon: among several readings, the one within this of the caller


def resolve_place(v, name: str = "place", near: tuple[float, float] | None = None,
                  info: dict | None = None) -> tuple[float, float, str]:
    """A typed place -> (lat, lon, label). Order: reject what is not a place ("near me", markup), the built-in
    gazetteer (offline), then the map geocoder (atlas.venues.geocode_place: one cached, throttled Nominatim search;
    `near` = the caller's position as a bias, when known) unless this server runs without outbound calls
    (geocoding_enabled). A place the geocoder calls ambiguous: when its first reading is far more prominent than
    the others (atlas.search.prominent_alternative: "West Village" is New York's) that one is used and `info`
    (when given) receives {"text", "alternatives"} so the answer can say which was chosen and what else it could
    be; a true toss-up ("Springfield") is a BadInput listing the alternatives (error "ambiguous_place"). Never a
    silent pick."""
    t = text(v, name, 120, required=True)
    if _NOT_A_PLACE.search(t):
        raise BadInput(f"{name} is not a place name: use letters, digits, spaces and , . ' - # & / only")
    if _VAGUE_PLACE.match(t.strip(" .!?")):
        raise NoLocation(f"{name} must name a place. For 'near me', send the device's lat and lon (we cannot know where "
                       "the user is).")
    from .atlas import zcta as _zcta
    zip5 = _zcta.zip_ask(t)
    if zip5 is not None:
        # (2026-11-29) a typed ZIP: the Census ZCTA file, offline (atlas/zcta.py), on every server (no outbound call)
        # and never Nominatim. A ZIP the file does not have is an honest "not found", never a guess
        where = _zcta.out_of_scope(zip5)
        if where:
            # (review of #86) the territories' and military ZIP ranges: out of scope, said as such (atlas/scope.py)
            from .atlas import scope as _scope
            raise BadInput(f"ZIP {zip5} is {where} ZIP code. {_scope.SAY.replace('this point is', 'it is')}",
                           error="out_of_scope", place_text=t)
        from .atlas import search as S
        got = S.geocode(t, near=near)
        if not got or got.get("lat") is None or got.get("unavailable"):
            raise BadInput(f"could not find ZIP {zip5}: it is not a ZIP code area in the 50 states or DC in the Census "
                           "ZIP file (a PO-box-only or new ZIP has none, and words naming another state or city do "
                           "not match); send a neighbourhood and city, or lat and lon",
                           error="zip_not_found", place_text=t)
        if info is not None:
            # (review of #86) the ask searches the ZIP's own extent, and the answer says the area is the ZIP
            hit = _zcta.lookup(zip5)
            info["zip"] = {"zip": zip5, "r_km": hit[2] if hit else None, "radius_m": _zcta.search_radius_m(zip5)}
        return float(got["lat"]), float(got["lon"]), str(got.get("label") or t)
    if _zcta.zip_unclear(t):
        # (review of #86) "10001 Westheimer", "123 Main 92104": a ZIP-shaped number that is neither a ZIP ask nor a
        # full street address. Never sent to Nominatim and never guessed: asked
        z = _zcta.zip_tokens(t)
        raise BadInput(f"'{t}' could be a ZIP code ({', '.join(z[:2])}) or part of a street address. Send the ZIP alone "
                       "(\"ZIP " + z[0] + "\")" + (", or the full address with its street type and city (\"10001 "
                       "Westheimer Rd, Houston, TX\")" if geocoding_enabled() else "") + ", or lat and lon", error="zip_or_address", place_text=t)
    from .atlas import places as _pl
    abroad = _pl.abroad(t)
    if abroad:
        # (2026-11-30) words that name a place abroad ("Toronto, ON", "Paris, France", "London" alone): out of scope,
        # said as such, offline, never sent to Nominatim (its US-only search would answer London, KY)
        raise BadInput(f"'{t[:60]}' is outside the United States. Atlas covers the 50 US states and DC only, so no "
                       "deals are served there. For a US place of that name, add its state (\"London, KY\").",
                       error="out_of_scope", place_text=t)
    city = _pl.read_loose(t)        # (review of #97) also "near Las Vegas", "the Las Vegas area", "greater Boston"
    st_only = _pl.state_named(t)
    if st_only and not (city and city["place"] is not None):
        # (review of #97) a whole state ("Indiana", "Delaware", "Washington State") is no place to search, and the
        # town that shares its name (Indiana, PA) is not what was meant: asked, never guessed ("New York" and
        # "Washington" alone still read as the far larger city)
        big = max((p for ps in _pl._table()["by_name"].values() for p in ps if p["state"] == st_only and p["pop"]),
                  key=lambda p: p["pop"], default=None)
        eg = f" (\"{_pl.label(big)}\")" if big else ""
        raise BadInput(f"'{t[:60]}' is a whole state. Name a city, town, neighbourhood or ZIP code in it{eg}, or send lat "
                       "and lon.", error="whole_state", place_text=t)
    got = _in_new_york(t, city, info)
    if got is not None:
        return got
    if not (city and city["place"]) and _pl.bare(t).split()[-1:] == ["airport"]:
        # never the one airfield of that name ("Sky Harbor Airport" is Anchorage's), nor a city in the words
        raise BadInput(f"'{t[:60]}' needs its city, as in \"Sky Harbor Airport, Phoenix, AZ\"; or send lat and lon", place_text=t)
    if city and city["place"] is not None and not city["head"] and \
            (city["place"].get("alias") or city["place"].get("kind") == "a" or
             city["state"] and city["place"]["kind"] in ("i", "c")):
        # (and a city named with its state, "Long Beach, CA": the Census place, offline, before the gazetteer, whose
        # hit would cost a Nominatim refinement)
        # (2026-11-30, the owner: "if someone puts Vegas, it should know") a nickname or short form ("Vegas", "NYC",
        # "Philly", "the Strip", "Brooklyn"): atlas/places.py ALIASES, before the gazetteer, labelled with the full
        # name it was read as ("Las Vegas, NV")
        return _city_answer(city["place"], info)
    if city and city["place"] is not None and city["head"]:
        # "Las Vegas Strip, Las Vegas, NV": the head inside that city, else the city's centre (never a 400). (2026-12-22)
        # before the gazetteer below, which finds a name anywhere in the words: "Oakland Zoo, Oakland, CA" was answered
        # as Oakland and "4545 La Jolla Village Dr, San Diego, CA" as La Jolla, neither saying so
        return _head_in_city(t, city, info)
    try:
        from .geo import _landmark
        hit = _landmark(t)
    except ValueError:
        hit = None
    if hit and city and city["place"] and city["place"]["kind"] == "t":
        from .geo import whole_name
        if not whole_name(_pl.split(t)[0][-1], t):
            hit = None                   # "North Hollywood, CA" is a town, not the Hollywood inside its name
    if hit and near is not None:
        from .atlas import store as _st
        if _st.haversine_m(near[0], near[1], float(hit[0]), float(hit[1])) > NEAR_PLACE_KM * 1000:
            hit = None                   # the built-in gazetteer knows another city's place by this name: ask the map
    if hit and not geocoding_enabled() and near is None and not (city and city["place"]):
        return _offline_city(t, None, info, hit=hit)
    if hit:
        # The gazetteer gives an area's centroid, which can sit away from where its venues are ("Pacific Beach,
        # San Diego" is 1.3 km inland of the bar strip). When geocoding is on, let the map geocoder refine it:
        # its answer is used only when it is the same place (within 5 km of the gazetteer point).
        # (atlas.search.refine_place: the one path for place= and for a place named inside q)
        try:
            from .atlas import search as S
            la, lo = S.refine_place(t, float(hit[0]), float(hit[1]))
            return float(la), float(lo), str(hit[2])
        except Exception:  # noqa: BLE001 - geocoder down: the gazetteer point still answers
            return float(hit[0]), float(hit[1]), str(hit[2])
    # (2026-11-30) a US city or town, offline (atlas/places.py: every Census place, with a centre): "Las Vegas, NV",
    # "Las Vegas, Nevada", "las vegas nv", and "Las Vegas" alone (a benchmark city far larger than its namesakes).
    # Never Nominatim, so a city answers past its 10-a-minute / 50-a-day ceiling and with geocoding off
    if city and city["place"] is not None:
        return _city_answer(city["place"], info)
    if not geocoding_enabled():
        got = _offline_city(t, city, info, near) if "," not in t else None
        if got is not None:
            return got
        if _pl.misspelt(t) is not None:
            return _city_answer(_pl.misspelt(t), info)
        # (2026-12-16) ZIPs and US cities answer here too (above): said
        raise BadInput(f"unsupported {name}: we could not find it; a spot or street address needs its city and "
                       "state (\"Union Station, Chicago, IL\"); or send lat and lon, a US ZIP code (\"92130\") or "
                       "a US city (\"San Diego, CA\")", place_text=t)
    try:
        from .atlas import search as S
        got = S.geocode(t, near=near)       # {"lat","lon","label","ambiguous","alternatives"} from either geocoder shape
    except Exception:  # noqa: BLE001 - geocoder down or module missing: a clear 400, never a 500
        got = None
    if got and got.get("unavailable") and city and not city["head"]:
        return _offline_city(t, city, info)
    if city and not city["head"] and _skip_reason() and got and got.get("lat") is not None and \
            S.store.haversine_m(S.MARKET[0], S.MARKET[1], float(got["lat"]), float(got["lon"])) > S.MARKET_KM * 1000:
        # (2026-11-30) Nominatim was not asked, so the only reading is the committed metro gazetteer's neighbourhood
        # of that name ("Springfield" -> a Springfield in Washington, DC), outside the target market: US places of
        # that name exist, so ask which one rather than answer a neighbourhood nobody meant
        return _offline_city(t, city, info)
    if got and got.get("unavailable") and _pl.misspelt(t) is not None:
        return _city_answer(_pl.misspelt(t), info)
    if got and got.get("unavailable"):
        # the geocoder did not answer (after one retry): say so, never "could not find that place"
        raise BadInput("the place lookup is not answering right now; try again in a few seconds, or send lat and lon",
                       error="place_lookup_unavailable", place_text=t, retry_after_s=5)
    if got and got.get("ambiguous") and got.get("alternatives"):
        # one policy for place= and for a place in q (atlas.search.choose_place): the reading near the caller, else
        # one in the target market, else a far more prominent one; a true toss-up is a question
        pick = S.choose_place(got, near, NEAR_PLACE_KM)
        if pick is None:
            # a true toss-up: never pick one silently ("Capitol Hill" is in Seattle and in DC; "Springfield")
            e = S.ambiguous_error(t, got)
            raise BadInput(str(e), **e.extra)
        if info is not None:        # one reading is far more prominent: use it, and let the answer say so
            info["text"] = t
            info["alternatives"] = [{k: a.get(k) for k in ("label", "lat", "lon")} for a in got["alternatives"][:5]]
        return float(pick["lat"]), float(pick["lon"]), str(pick["label"])
    if not got or got.get("lat") is None:
        if city and not city["head"]:
            return _offline_city(t, city, info)
        typo = _pl.misspelt(t)
        if typo is not None:
            # (review of #97) "Pheonix, AZ", "San Fransisco, CA": nothing read the words, and one benchmark city in
            # that state is one letter off: that city, labelled with what was read
            return _city_answer(typo, info)
        if _skip_reason() == "lookup_limit":
            # (2026-11-30) Nominatim was not asked (its 10-a-minute / 50-a-day ceiling, thirdparty.CEILING): said as
            # such, never "could not find that place" for a place nobody looked up
            raise BadInput("the lookup for names and addresses is at its limit for now; send a US city and state "
                           "(\"Las Vegas, NV\"), a ZIP code, or lat and lon, or try again later",
                           error="place_lookup_limit", place_text=t)
        raise BadInput(f"could not find that {name}; add a city and state (\"North Park, San Diego\") or send lat and lon")
    return float(got["lat"]), float(got["lon"]), str(got.get("label") or t)


def _skip_reason() -> str | None:
    """Why the last place lookup on this thread did not ask Nominatim: "lookup_limit" (its run cap or its ceiling),
    "lookup_off" (not allowed here: its policy, robots, a store-only job, a refusal rest), None (it asked)."""
    try:
        from .atlas import venues as V
        why = V.lookup_skipped()
    except Exception:  # noqa: BLE001 - a stubbed or missing module: nothing known
        return None
    return None if not why else "lookup_limit" if why == "Capped" else "lookup_off"


def _city_answer(p: dict, info: dict | None, note: dict | None = None) -> tuple[float, float, str]:
    """A city's centre (atlas/places.py). `info` gets {"city": {"label", "radius_m", "r_km"}}, so the ask searches the
    city's own extent (places.radius_m) and the answer says it is for the city's centre; and, for "X, City, ST" whose
    X was not placed, {"fallback": {"text": X, "city", "why"}}."""
    from .atlas import places as _pl
    if info is not None:
        info["city"] = {"label": _pl.label(p), "radius_m": _pl.radius_m(p), "r_km": round(p["r_km"], 1)}
        if note:
            info["fallback"] = note
    return p["lat"], p["lon"], _pl.label(p)


def _offline_city(t: str, city: dict | None, info: dict | None, near=None, hit=None) -> tuple[float, float, str] | None:
    """A bare name, read offline from our own tables (places.readings). With the caller's position, the reading near
    it. Else the one far likelier than the rest ("West Village": New York's), the others in info["alternatives"], so
    the answer says which was used; several like ones are a "which one?" question ("Springfield", "Koreatown").
    hit: the point the built-in gazetteer reads the name as; it stands, its rivals are said. None: no table has it."""
    from .atlas import places as _pl
    cands = city["candidates"] if city else []
    got = _pl.readings(t) or (_pl.readings(cands[0]["name"]) if cands else [])
    pick = None
    if near is not None:
        pick = min((r for r in got if _pl.km(*near, r["lat"], r["lon"]) <= NEAR_PLACE_KM),
                   key=lambda r: _pl.km(*near, r["lat"], r["lon"]), default=None)
    elif hit:
        pick = {"lat": float(hit[0]), "lon": float(hit[1]), "label": str(hit[2])}
        got = [r for r in got if r["sure"] and r["kind"] != "town"]
    else:
        pick = _pl.far_likelier(got)
        if not pick and len({c["state"] for c in cands}) == 1 and got and not any(r["kind"] == "city" for r in got) and \
                not _pl.rivals(got, cands[0]):
            others = [r for r in got if r["kind"] != "town"]
            if info is not None and others:
                info.update(text=t, alternatives=[{k: r[k] for k in ("label", "lat", "lon")} for r in others[:5]])
            return _city_answer(cands[0], info)
    others = [{k: r[k] for k in ("label", "lat", "lon")} for r in got
              if not pick or _pl.km(pick["lat"], pick["lon"], r["lat"], r["lon"]) > 8]
    if pick:
        if info is not None and others and near is None:
            info.update(text=t, alternatives=others[:5])
        return pick["lat"], pick["lon"], pick["label"]
    if not got:
        return None
    raise BadInput(f"'{t[:60]}' could be {'more than one place' if len(got) > 1 else 'this place'}: "
                   f"{'; '.join(a['label'] for a in others[:6])}. Say which one (add the state or the city), or send lat and "
                   "lon.", error="ambiguous_place", place_text=t, alternatives=others[:6])


FAR_VILLAGE_KM = 3             # "<neighbourhood> Village" on the map farther than this from the neighbourhood: another place


def _hood_at_start(head: str, p: dict, hoods: list[dict], near_city) -> tuple[float, float, str] | None:
    """The neighbourhood the words start with ("La Jolla Village": La Jolla), the longest one: from the built-in
    gazetteer, or a name of two words or more on the map (`hoods`; one word, "Central" or "Fairfield", starts too many
    names elsewhere). None for a street or a corner, whose name says nothing of where it is, and for the city's own."""
    import re as _re
    from .atlas import places as _pl, spots
    from .geo import whole_name
    first = head.split(",")[0]
    if spots.street(first)[2] or _re.search(r"[&/@]|\b(?:and|at)\b", first, _re.I):
        return None
    lab, ws = _pl.label(p), _pl.norm(first).split()
    for n in range(len(ws) - 1, 0, -1):
        x = " ".join(ws[:n])
        if x == _pl.norm(p["name"]):
            return None
        hit = whole_name(x, f"{x}, {lab}")
        if hit and near_city(hit[0], hit[1]):
            return float(hit[0]), float(hit[1]), str(hit[2])
        for q in hoods if n > 1 else ():
            if _pl.norm(q["name"]) == x:
                return float(q["lat"]), float(q["lon"]), f"{q['name']}, {lab}"
    return None


TOWN_WIDE_KM = 1.5       # a town of New York State this wide outweighs a neighbourhood of the map (we hold no population)


def _in_new_york(t: str, city: dict | None, info: dict | None) -> tuple[float, float, str] | None:
    """"X, New York" (or NY, or "X in New York"): the state and its big city share the name. A town here is a Census
    place: a township or a postal name (places.py "towns") is no rival of what the city or its metro has. X is the city's
    neighbourhood or spot, unless a town of the state has the name and the city has no neighbourhood of it (Ithaca), or
    the town is clearly larger (Rochester; Middletown). With both, info["alternatives"] lists the other. None when X
    is neither, or is the city itself."""
    from .atlas import places as _pl, spots, venues, zcta as _zcta
    m = re.match(r"(?i)(.+?)(?:\s*,\s*|\s+(in)\s+|\s+)(?:new york|n\.?y\.?)\W*$", t)
    if not m or not (city is None or m[2] or (city["state"] == "NY" and not city["head"])):
        return None
    x, big = _pl.bare(m[1]), _pl.alias("nyc")
    town, near = next((p for p in _pl.find(x, "NY") if p["kind"] in ("i", "c")), None), _pl.metro_town(x, big)
    if near and (near["pop"] or not town):       # Hoboken; Newark is New Jersey's, not the village upstate
        town = near
    if _pl.alias(x) or (town and town["name"] == big["name"]):
        return None
    note: dict = {}
    la, lo, lab = _head_in_city(f"{m[1]}, New York, NY", {"place": big, "head": m[1]}, note, towns=False)
    if not "100" <= _zcta.nearest(la, lo) < "15":              # not New York's ZIPs: Newport is Jersey City's
        note = {"fallback": x}
    if not town and not note.get("fallback"):
        return la, lo, lab
    # the city's neighbourhoods of that name, the built-in ones first (one at its edge, "Inwood", is not found above)
    hoods = sorted((r for r in _pl.readings(x) if r["kind"] in ("hood", "spot") and _pl.km(
        r["lat"], r["lon"], big["lat"], big["lon"]) <= _pl.reach_km(big)), key=lambda r: r["kind"])
    hoods = [r for r in hoods if "100" <= _zcta.nearest(r["lat"], r["lon"]) < "15"]
    if note.get("fallback") and hoods:
        note, (la, lo, lab) = {}, (hoods[0][k] for k in ("lat", "lon", "label"))
        twins = [] if hoods[0]["kind"] == "hood" else [s for s in spots.named(x) if s[3] and _pl.km(
            *s[:2], big["lat"], big["lon"]) <= _pl.reach_km(big) and "100" <= _zcta.nearest(*s[:2]) < "15"]
        twins.sort(key=lambda s: -venues.count_near(*s[:2], 800))
        far = [s for s in twins if _pl.km(*s[:2], *twins[0][:2]) > 2]
        if far and not town:                     # Morris Park, the Bronx, and Morris Park in Queens: told apart by ZIP
            both = [{"label": f"{s[2]}, {_pl.label(big)} {_zcta.nearest(*s[:2])}", "lat": s[0], "lon": s[1]}
                    for s in (twins[0], far[0])]
            if info is not None:
                info.update(text=t, alternatives=both)
            return both[0]["lat"], both[0]["lon"], both[0]["label"]
    if not town:
        return None if note.get("fallback") else (la, lo, lab)
    hood = hoods and (hoods[0]["kind"] == "hood" or any(
        q["kind"] != "gazetteer" and _pl.norm(q["name"]) == x for q in venues.places_near(la, lo, 3000)))
    if town["state"] != "NY" and not note.get("fallback"):
        hood = True                              # the city's own, however small (Prospect Park)
    town_first = not hood or town["state"] == "NY" and (bool(town["pop"]) or hoods[0]["kind"] == "spot" and town["r_km"] > TOWN_WIDE_KM)
    if hood and info is not None:
        both = [{"label": lab, "lat": la, "lon": lo}, {"label": _pl.label(town), "lat": town["lat"], "lon": town["lon"]}]
        info.update(text=t, alternatives=both[::-1] if town_first else both)
    return _city_answer(town, info) if town_first else (la, lo, lab)


def _head_in_city(t: str, city: dict, info: dict | None, towns: bool = True) -> tuple[float, float, str]:
    """(2026-11-30) "X, City, ST" with the city known offline: X is placed inside that city by, in order, the built-in
    gazetteer (a name that is all of X), the map's own neighbourhood names and its named spots, addresses and corners
    (atlas/spots.py; all offline), then, where allowed, one Nominatim search under its usual limits
    (venues.geocode_place, biased to the city). A reading farther than the city's radius plus 15 km is not in that
    city. When X cannot be placed (not found, the lookup not asked or not answering, a reading elsewhere), the city's
    centre answers and info["fallback"] says why; for a street address naming a ZIP in that city, the ZIP's middle; for
    words that start with a neighbourhood known there, that neighbourhood (_hood_at_start), also when the map's
    "<neighbourhood> Village" lies far from it (docs/DECISIONS.md "Named spots").
    A town of the city's metro ("Mesa, Phoenix": places.metro_town; not with towns=False) answers when no neighbourhood
    of the city has its name, before a mere spot in the same state (Berwyn, a station and a town); the other is listed.
    Never a 400 for a city that exists."""
    from .atlas import places as _pl, zcta as _zcta
    p, head = city["place"], city["head"]
    reach = _pl.reach_km(p) * 1000
    lab = _pl.label(p)

    def near_city(la, lo) -> bool:
        return _pl.km(p["lat"], p["lon"], float(la), float(lo)) * 1000 <= reach
    a = _pl.alias(head) or _pl.alias(_pl.bare(head)) or _pl.alias("the " + _pl.bare(head))      # "near The Strip"
    if a is not None and a.get("kind") == "a" and near_city(a["lat"], a["lon"]):
        return float(a["lat"]), float(a["lon"]), _pl.label(a)       # "Las Vegas Strip, Las Vegas, NV": the Strip
    want = {_pl.norm(x) for x in (head, f"{head} {p['name']}", _pl.bare(head),
                                    _pl.bare(head).removesuffix(" district"))}
    from .geo import whole_name
    hit = whole_name(head, t)
    town = _pl.metro_town(head, p) if towns else None

    def both(got: tuple, town_first: bool = False) -> tuple[float, float, str]:
        if town and _pl.km(*got[:2], town["lat"], town["lon"]) > max(5, town["r_km"] + 2) and info is not None:
            two = [dict(zip(("lat", "lon", "label"), x)) for x in (got, (town["lat"], town["lon"], _pl.label(town)))]
            info.update(text=t, alternatives=two[::-1] if town_first else two)
        return _city_answer(town, info) if town_first else got
    if hit and near_city(hit[0], hit[1]):
        return both((float(hit[0]), float(hit[1]), str(hit[2])))
    hood = None

    def in_hood(why: str) -> tuple[float, float, str]:
        if info is not None:
            info["city"] = {"label": hood[2]}                 # no radius: a neighbourhood's own search, not the city's
            info["fallback"] = {"text": head, "city": lab, "why": why, "hood": hood[2]}
        return hood
    try:
        from .atlas import spots, venues as V
        hoods = V.places_near(p["lat"], p["lon"], min(reach, 12_000))
        hood = _hood_at_start(head, p, hoods, near_city)
        got = next(((float(q["lat"]), float(q["lon"]), q["name"]) for cut in ("", " district") for q in hoods
                    if _pl.norm(q.get("name")).removesuffix(cut) in want), None)       # "Richmond": the Richmond District
        own, got = bool(got), got or spots.find(head, p, _zcta.address_zip(t))
        if town and got:
            as_typed = _pl.norm(got[2]) == _pl.norm(head) != _pl.bare(head)         # "The Broadmoor" is no Broadmoor
            own = own or as_typed or town["state"] != p["state"] or any(
                q["kind"] != "gazetteer" and _pl.norm(q["name"]) == _pl.bare(head) for q in V.places_near(*got[:2], 3000))
            return both((got[0], got[1], f"{got[2]}, {lab}"), town_first=not own)
        if town:
            return _city_answer(town, info)
        village = whole_name(_pl.bare(head).removesuffix(" village"), t) if hood and got else None
        if village and _pl.km(*village[:2], *got[:2]) > FAR_VILLAGE_KM:
            return in_hood("two_places")
        if got:
            return got[0], got[1], f"{got[2]}, {lab}"
        # an earlier lookup of X alone, from the cache (no request): "Las Vegas Strip" was looked up, "Las Vegas
        # Strip, Las Vegas, NV" found only the boulevard
        near = [c for c in V.cached_places(head) if near_city(c["lat"], c["lon"])]
        if near:
            c = max(near, key=lambda c: float(c.get("importance") or 0))
            return float(c["lat"]), float(c["lon"]), str(c.get("label") or f"{head}, {lab}")
    except Exception:  # noqa: BLE001 - the map's names and the cache are extras; Nominatim or the centre answer
        pass
    why = "lookup_off"
    if geocoding_enabled():
        got = None
        try:
            from .atlas import search as S
            got = S.geocode(t, near=(p["lat"], p["lon"]))
        except Exception:  # noqa: BLE001 - geocoder down: the centre answers
            got = None
        if got and got.get("unavailable"):
            why = "unavailable"
        elif got and got.get("lat") is not None:
            pick = got
            if got.get("ambiguous") and got.get("alternatives"):
                pick = S.choose_place(got, (p["lat"], p["lon"]), _pl.reach_km(p))
            if pick and pick.get("lat") is not None and near_city(pick["lat"], pick["lon"]):
                return float(pick["lat"]), float(pick["lon"]), str(pick.get("label") or t)
            why = "elsewhere"
        else:
            why = _skip_reason() or "not_found"
    note = {"text": head, "city": lab, "why": why}
    z = _zcta.address_zip(t)
    zp = _zcta.lookup(z) if z else None
    if zp and near_city(zp[0], zp[1]):
        note["zip"] = z
        _city_answer(p, info, note)
        return float(zp[0]), float(zp[1]), f"{lab} {z}"
    if hood:
        return in_hood(why)
    return _city_answer(p, info, note)


@_one_market_event
def deals_near(lat=None, lon=None, place=None, q=None, when=None, radius_m=None, limit=None, exclude=None,
               client=None, wait=None, default_wait: float = 0, fields=None, everyday=None, context=None,
               _max_radius_m: float | None = None, group=None, group_size=None, family=None) -> dict:
    """_deals_near (below), and (2026-12-14, atlas/ask_read.py) when it is the outer call of an ask in a serving
    process, the reads it queued of venue sites due one: `read_on_ask` (and a sentence in `say` when the ask named
    that venue)."""
    from .atlas import ask_read as _AR, free_from as _FF
    h = _AR.begin()
    try:
        with _FF.asking() as free:
            out = _FF.told(_deals_near(lat, lon, place, q, when, radius_m, limit, exclude, client, wait, default_wait,
                                       fields, everyday, context, _max_radius_m, group, group_size, family), free)
    except BaseException:
        if h is not None:
            _AR.SEEN.reset(h[0])
        raise
    _read_on_ask(out, _AR.end(h))
    if free is not None:        # the outer ask: an inner search of deals_near_v2 is not told apart from it
        _say_food_only(out, q)
    return out


def _read_on_ask(out: dict, note: dict | None, trace: dict | None = None) -> None:
    """Put read on ask's note in an answer: in `trace` (deals_near_v2) or at the top (/v2/deals), and in `say` when
    the venue the ask named has no row in it and its site is being read."""
    if not note:
        return
    if trace is not None:
        trace["read_on_ask"] = note
    else:
        out["read_on_ask"] = note
    m = out.get("match") or {}
    if m.get("venue") and not m.get("deals") and any(v.get("named") for v in note["venues"]):
        eta = int(note.get("eta_s") or 60)
        add = ("Its website has not been read lately: it is queued to be read once another reading job ends."
               if note.get("waiting_for") else
               "Its website has not been read lately: reading it now; ask again in about a minute." if eta <= 60 else
               f"Its website has not been read lately: reading it shortly; ask again in about {round(eta / 60)} minutes.")
        out["say"] = f"{out.get('say') or ''} {add}".strip()


def _say_food_only(out: dict, q) -> None:
    """(2026-12-26, plan S5) `say` starts with "We only hold food and drink deals." when the words ask for something
    else (intent.off_topic), in place of "No venue called 'zoo tickets' ...": the words were no name. Rows and their
    order are as they were."""
    from datetime import timezone
    from .atlas import intent as I
    m = out.get("match") or {}
    if isinstance(q, str) and I.off_topic(q, datetime.now(timezone.utc), f"{m.get('venue') or ''} {m.get('brand') or ''}"):
        say = out.get("say") or ""
        if m.get("unknown"):
            say = say.replace(f"No venue called '{m['unknown']}' is known near here.", "").strip()
        out["say"] = f"{I.NOT_FOOD_SAY} {say}".strip()     # (not cut to SAY_MAX: no row's words are lost)


def _who_for(*sent, **err) -> dict:
    try:
        return who.read(*sent)
    except ValueError as e:
        raise BadInput(str(e), **err) from None


def _venue_named(words: str, spot: str, p: dict) -> str | None:
    """Is `spot`, a part of `words`, a venue in or near the city p? "same": one has that very name; "longer": one's name
    is those words and more of `words` ("Cartel Coffee Lab"); None."""
    from .atlas import places as _pl, store as _st
    d, said, name = _pl.reach_km(p) / 111, f" {_pl.norm(words)} ", _pl.norm(spot)
    names = {_pl.norm(r[0]) for r in _st.connect().execute(
        "SELECT name FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND name LIKE ?",
        (p["lat"] - d, p["lat"] + d, p["lon"] - d * 1.3, p["lon"] + d * 1.3, f"%{max(spot.split(), key=len)}%"))}
    names = {n for n in names if f" {name} " in f" {n} " and f" {n} " in said}
    return "longer" if names - {name} else "same" if names else None


def _place_in_ask(q: str) -> tuple[str | None, str | None]:
    """The place an ask names, as place= would take it, and the ask without its words, so "happy hour in Pacific Beach"
    is a happy-hour ask there and never a venue-name match on "Pacific Beach Fish Shop". Read as typed: spelling is
    corrected in what is left. A spot said before "in <city>" with no "near" ("happy hour Skyline Country Club area in
    Tucson") is the place too, when our map has it, and also when it only ends like a spot ("Nosuch Plaza"), so the
    answer says it was not placed. Never a dish or a venue, whose words stay in the ask."""
    from datetime import timezone
    from .atlas import brand_ask as B, intent as I, places as _pl
    parsed = I.parse(q, datetime.now(timezone.utc), fuzzy=False)
    ptxt, prep = parsed.get("place"), parsed.get("place_prep") or ""
    tail = None if ptxt else re.search(r"(?s)^(.*?),\s*([^,]+(?:,[^,]+)?)$", q)
    named = _pl.read_loose(tail[2]) if tail else None
    if named and named["place"] and not named["head"]:       # "oysters at 4pm, San Francisco, CA"
        return _place_in_ask(f"{tail[1]} in {tail[2]}")      # ("happy hour Evanston, Chicago" too)
    if not ptxt:
        if parsed.get("near_me"):
            raise NoLocation("'near me' needs the device's coordinates: send lat and lon, or name a place")
        return None, q
    city = _pl.read_loose(ptxt)
    if prep == "at" and city and city["place"] and city["head"]:
        # "deals at Panda Express in Tucson": a venue's name, not a spot, unless the map has it ("a la carte" reads as "at")
        info: dict = {}
        resolve_place(ptxt, info=info)
        if info.get("fallback") and (not re.search(r"(?i)\bat\b", q) or B.brand_in_words(city["head"]) or _venue_named(city["head"], city["head"], city["place"])):
            ptxt = ptxt[len(city["head"]):].strip(" ,").removeprefix("in ")
            return ptxt, re.sub(rf"(?i)[\s,]+(?:in\s+)?{re.escape(ptxt)}", "", q, count=1).strip()
    m = re.search(rf"(?i)\b{re.escape(prep)}\s+{re.escape(ptxt)}", q)
    if not m:                                    # (the words were rewritten: "ten dollar" is "10 dollar")
        return ptxt, I.strip_phrase(q, ptxt) or None
    before, after = q[:m.start()], q[m.end():]
    left = I.leftover(before, fuzzy=False).lower().split() if city and city["place"] and not city["head"] else []
    if left:
        p, ws, brand = city["place"], before.split(), B.brand_in_words(before)
        odd = [w.strip(" ,.;:!?()\"'-").lower() in left for w in ws]

        def dish_next(j: int) -> bool:
            return any(I._things(" ".join(ws[j:j + 2]).lower()))

        def use(i: int, j: int, venue: str | None) -> tuple[str, str | None]:
            rest = before if venue else " ".join(ws[:i] + ws[j:])
            return f"{' '.join(ws[i:j])} in {ptxt}", f"{rest} {after}".strip() or None
        spans = []
        for i in range(len(ws)):
            for j in range(i + 1, min(len(ws), i + 6) + 1):
                spot = " ".join(ws[i:j])
                if not any(odd[i:j]) or (j < len(ws) and odd[j]) or not _pl.norm(ws[i]) or _pl.plain(spot) or \
                        _pl.norm(spot) == _pl.norm(p["name"]) or (brand and B.squash(spot) != B.squash(brand["said"])):
                    continue                     # (a chain's name is a spot only whole: "The Grove")
                if j - i == 1 and ((i and odd[i - 1]) or dish_next(j)):
                    continue                     # one word of more, or of a dish: "mission margarita", "wedge salad"
                spans.append((i, j))
        for i, j in sorted(spans, key=lambda s: s[0] - s[1]):
            info = {}
            try:
                resolve_place(f"{' '.join(ws[i:j])} in {ptxt}", info=info)
            except BadInput:
                continue
            if not info.get("fallback"):
                venue = _venue_named(before, " ".join(ws[i:j]), p)
                if venue == "longer" or (venue and brand):
                    return ptxt, f"{before}{after}".strip() or None
                return use(i, j, venue)
        # none is on the map: words that end as a spot does are still a place, and resolve_place says it has not got it
        for i, j in sorted(spans, key=lambda s: s[0] - s[1]):
            spot = " ".join(ws[i:j])
            if (odd[i] or _pl.norm(ws[i]) == "university") and not (i and odd[i - 1]) and not brand and not dish_next(j) and re.search(
                    rf"\s{_pl.SPOT_KIND}\W*$|\buniversity of \w+\W*$", spot, re.I) and not _venue_named(before, spot, p):
                return use(i, j, None)
    return ptxt, f"{before}{after}".strip() or None


def _deals_near(lat=None, lon=None, place=None, q=None, when=None, radius_m=None, limit=None, exclude=None,
                client=None, wait=None, default_wait: float = 0, fields=None, everyday=None, context=None,
                _max_radius_m: float | None = None, group=None, group_size=None, family=None) -> dict:
    """The one entry to atlas.search for the HTTP API and the MCP tool: validates, resolves a typed place (or, with
    no position at all, the place named inside q) and runs the search (store only: the per-client cap on searches of
    never-searched cells went with ask-time discovery on 2026-11-24). With lat/lon AND a place inside q ("lunch in FiDi") the search itself resolves the place
    near the caller (atlas.search.place_in_words) and moves there; an ambiguous place is a BadInput with the
    alternatives, and no search is started for it.
    fields: "full" for everything stored (default: the lean answer).
    everyday: "include" (default) or "exclude" (2026-11-29: leave out everyday deals and everyday prices; an everyday
    row carries `deal_class`).
    context: the previous ask's q, when q is a follow-up to it ("what about drinks"; atlas.search `context`). With
    no position and no place in q, the place the previous ask named is where to search.
    Blocking (a store read, and a place lookup when q or place names one): call it off the event loop. Raises
    BadInput."""
    from .atlas import search as S, places as _places
    from .atlas import intent as I, free_from as _FF
    q = text(q, "q", 300)
    context = _FF.take(text(context, "context", 300))
    lat, lon = number(lat, "lat", -90, 90), number(lon, "lon", -180, 180)
    if (lat is None) != (lon is None):
        raise BadInput("pass both lat and lon, or neither")
    q = _FF.take(q, lat, lon)
    about = _who_for(group, group_size, family)
    intent, label = None, None
    place_note: dict = {}
    from .atlas import zcta as _zcta
    zq = _zcta.zip_in_words(q) if q and not text(place, "place", 120) else None
    if zq:
        # (review of #86) a ZIP in the words ("happy hour in 92104", "92104 tacos") is where to search, from the Census
        # ZCTA file like place=92104 (intent.parse does not read ZIPs); the rest of the words are the ask
        place, q = zq[0], (zq[1] or None)
    in_q = False
    if lat is None:
        ptxt = text(place, "place", 120)
        if not ptxt and q:
            in_q = True
            ptxt, q = _place_in_ask(q)
        if not ptxt and context:
            from datetime import timezone
            # a follow-up with no position: the place the previous ask named ("tacos in East Village", then "and drinks?")
            ptxt = I.parse(context, datetime.now(timezone.utc), fuzzy=False).get("place")
        if not ptxt:
            raise NoLocation("pass lat and lon, or place (a neighbourhood, city or ZIP)")
        lat, lon, label = resolve_place(ptxt, info=place_note)
    elif text(place, "place", 120):
        # a position AND a place: the place is where to search, and the position says which place of that name is
        # meant (round 5: place=Ocean Beach alone lists five, Australia's among them). A place that cannot be found
        # near the position never fails the request: the position answers
        try:
            lat, lon, label = resolve_place(text(place, "place", 120), info=place_note, near=(lat, lon))
        except BadInput as e:
            place_note = {"text": text(place, "place", 120), "unresolved": True,
                          "alternatives": [a for a in (e.extra.get("alternatives") or []) if isinstance(a, dict)][:5]}
    wait_s = number(wait, "wait", 0, S.MAX_WAIT_S)
    zinfo = place_note.get("zip") if place_note else None
    if zinfo and zinfo.get("radius_m") and radius_m in (None, ""):
        # (review of #86) a ZIP ask with no radius searches the ZIP's own extent (zcta.search_radius_m: its equivalent
        # radius, 2.5 to 8 km); the Census point is the area's middle, which in a large ZIP can be km from the venues
        radius_m = zinfo["radius_m"]
        zinfo["radius_set"] = True
    cinfo = place_note.get("city") if place_note else None
    if cinfo and cinfo.get("radius_m") and radius_m in (None, ""):
        # (2026-11-30) a city ask with no radius searches the city's own extent from its centre (places.radius_m:
        # its equivalent radius, 2.5 to 8 km), as a ZIP ask does
        radius_m = cinfo["radius_m"]
        cinfo["radius_set"] = True
    try:
        w = text(when, "when", 40)
        out = S.search(lat, lon, when=w, intent=intent if intent is not None else (q or None),
                       radius_m=radius_m, limit=limit if limit not in (None, "") else None, exclude=exclude,
                       client=text(client, "client", 128), wait_s=default_wait if wait_s is None else wait_s,
                       label=label,
                       fields=enum(fields, "fields", {"lean", "full"}, "lean"),
                       everyday=enum(everyday, "everyday", {"include", "exclude"}, "include"),
                       context=context, _place_note=place_note or None, _max_radius_m=_max_radius_m, _for=about)
    except S.BadRequest as e:
        raise BadInput(str(e), **(getattr(e, "extra", None) or {})) from None
    # a name in the ask nobody knows may be the spot meant: said, also when the sentences left the hint no room
    lost = (out.get("understood") or {}).get("unread") or ""
    if in_q and out.get("say") and lost.lower() not in out["say"].lower() and re.search(rf"\b{_places.SPOT_KIND}$", lost, re.I):
        bit = f"We do not know '{lost}'; this is for {out['location'].get('label') or label}."
        say = S._cut(out["say"], S.SAY_MAX - len(bit) - 2).rstrip(" ,;:(")
        out["say"] = f"{say}{'' if say[-1:] in '.!?)' else '.'} {bit}"
    return out


# ---------------------------------------------------------------- the typed query (docs/ONTOLOGY.md step 3)
TYPED_SAY_MAX = 420
TYPED_FILL_RUNS = 4            # engine runs read to fill one page (each leaves out what was shown or passed over)
TYPED_MAX_READ = 500           # rows shown or passed over in one paging chain: past it the answer says it is cut
ON_STATUS = ("on_now", "on_then")


def _say_where(say: str | None, loc: dict) -> str | None:
    """`say` starting with places.not_near when the spot asked for was not placed, whatever wrote the sentences,
    and cut to the length of the engine's own."""
    from .atlas import search as S
    note = (loc.get("city") or {}).get("note")
    if not note or (say or "").startswith(note):
        return say
    room = S.SAY_MAX - len(note) - 2
    say = say or ""
    return f"{note} {say if len(say) <= room else S._cut(say, room).rstrip(' ,;:(.') + '.'}".strip()


def _typed_say(rows: list[dict], chains: list[dict], loc: dict, cov: dict, more: bool, paging: bool = False,
               cut: bool = False) -> str:
    """One or two plain sentences over the rows a typed query returned: how many are shown (and whether more fit),
    the first of them with their place and `when` as served (hedges included), and, with none, what the coverage of
    the area is. cut: the paging chain reached TYPED_MAX_READ rows and stops here."""
    area = loc.get("label") or "this point"
    r = loc.get("radius_m") or 0
    within = f"{r / 1000:g} km" if r else "the circle"
    n = len(rows) + len(chains)
    tail = (f" This query's rows end here: {TYPED_MAX_READ} rows of the circle were read. Narrow it (a smaller "
            "radius_m, a filter) to see the rest.") if cut else ""
    if not n and more:
        return "None of the rows read for this page fits; more are left to read (next)."
    if not n and (paging or cut):
        return ("No more offers fit this query: that is all of them." if not cut else
                "No offer among the rows read for this page fits." + tail)
    if not n:
        note = cov.get("note")
        return (f"No stored offer fits this query within {within} of {area}." + (f" {note}" if note else ""))[:TYPED_SAY_MAX]
    bits = []
    for d in (rows + chains)[:3]:
        w = (d.get("when") or {}).get("text")
        bits.append(f"{d.get('title')} at {(d.get('venue') or {}).get('name') or d.get('brand') or 'a branch'}"
                    + (f" ({w})" if w else ""))
    head = (f"{n} more offer{'s' if n != 1 else ''} that fit{'s' if n == 1 else ''}" + (" (more: next)" if more else "") + ": "
            if paging else
            f"The first {n} offers that fit within {within} of {area} (more: next): " if more and n > 1 else
            f"One offer that fits within {within} of {area} (more: next): " if more else
            f"{n} offer{'s' if n != 1 else ''} fit{'s' if n == 1 else ''} within {within} of {area}: ")
    say = head
    for b_ in bits:
        if len(say) + len(b_) + 2 > TYPED_SAY_MAX - len(tail) and say != head:
            break
        say += ("" if say == head else "; ") + b_
    return say[:TYPED_SAY_MAX - len(tail)].rstrip(" ;:") + "." + tail


def _row_fits(d: dict, q: dict) -> bool:
    """The two filters of a typed query that are judged on a row as served, by the row's own fields (so a caller can
    check them): `relation` on match.relation (all five relations: everything an ask takes, a row with no dish link
    included), `open_only` on when.status (on_now / on_then: a lead whose times are not confirmed, status
    "unconfirmed", is never "on")."""
    rel = q.get("relation")
    if rel and len(rel) < 5 and (d.get("match") or {}).get("relation") not in rel:
        return False
    return not q.get("open_only") or (d.get("when") or {}).get("status") in ON_STATUS


@_one_market_event
def query_deals(query, default_wait: float = 0, _now=None, _max_radius_m: float = 8000) -> dict:
    """_query_deals (below), its rows that do not state an asked diet labelled (atlas/free_from.py)."""
    from .atlas import free_from as _FF
    with _FF.asking() as free:
        return _FF.told(_query_deals(query, default_wait, _now, _max_radius_m), free)


def _query_deals(query, default_wait: float = 0, _now=None, _max_radius_m: float = 8000) -> dict:
    """The typed query tool (MCP query_deals, GET /v2/query): a query in ontology ids (atlas/query.py: place or point,
    moment, dish ids with a relation filter, facets, price cap, venues and chains to keep or leave out, tier, trust),
    validated and run by atlas.search, the one engine. Returns only rows that fit, and every row that fits:
    {"query" (as run), "say", "location", "coverage", "deals", "chains"?, "objects" (the typed objects behind the
    rows: Deal / ChainOffer, Venue, Dish, each with provenance), "links" (how they join, by ref), "next"? (the query
    for the next page), "menu_prices"? (2026-12-07, owner decision: plain menu prices that fit, never deals; first page
    only)}. Nothing else an ask adds beside its answer (also, alternatives, places) is returned: broadening
    is the caller's next query. `relation` and `open_only` are judged on the served rows: the engine's pages are
    read on (at most TYPED_FILL_RUNS) until the page is full or nothing is left, so a page is of the filtered set.
    Blocking (a store read; a place lookup when near names one). Raises BadInput."""
    import json as _json
    from .atlas import objects as O, query as Q, search as S
    if isinstance(query, str):
        if len(query) > 12000:
            raise BadInput("query is longer than 12000 characters")
        try:
            query = _json.loads(query)
        except (ValueError, RecursionError):
            raise BadInput("query is a JSON object, e.g. {\"near\": {\"lat\": 40.73, \"lon\": -73.98}, \"dish\": "
                           "[\"burger\"]}; describe_ontology lists the keys under `query`") from None
    try:
        q = Q.validate(query, max_radius_m=_max_radius_m)
    except ValueError as e:
        raise BadInput(str(e), error="bad_query", valid=list(Q.KEYS)) from None
    near, place_note, label = q["near"], {}, None
    if "lat" in near:
        lat, lon = near["lat"], near["lon"]
    else:
        lat, lon, label = resolve_place(near["place"], "near.place", info=place_note)
    radius_m = q.get("radius_m")
    for kind in ("zip", "city"):                 # a ZIP or a city with no radius searches its own extent, as place= does
        info = place_note.get(kind)
        if info and info.get("radius_m") and radius_m is None:
            radius_m = info["radius_m"]
            info["radius_set"] = True
    late = bool((q.get("relation") and len(q["relation"]) < 5) or q.get("open_only"))

    def run(exclude, limit, probe=False):
        try:
            return S.search(lat, lon, when=q.get("at"), radius_m=radius_m, limit=limit, exclude=exclude[-S.MAX_EXCLUDE:],
                            wait_s=0 if probe else default_wait, label=label, everyday=q.get("everyday") or "include",
                            _place_note=place_note or None, _now=_now, _typed=q, _probe=probe,
                            _max_radius_m=_max_radius_m)
        except S.BadRequest as e:
            raise BadInput(str(e).replace("when must", "at must"), **(getattr(e, "extra", None) or {})) from None

    def page(exclude: list, want: int | None):
        """(first engine answer, deal rows, chain rows, ids shown or passed over, whether a row that fits may be
        left, whether the chain is cut). The engine is read in its paging order, run after run, each time leaving
        out what was shown or passed over, until `want` rows fit and it is known whether one more does, or a run
        returns nothing. One run answers a full page the engine says has a `next`; a short or last page costs one
        more, because the engine lists one row a venue in a group at a time and a venue's other rows come up only
        once its first is left out. Two bounds, both said in the answer: at most TYPED_FILL_RUNS runs a page (then
        `next` is offered and the page may be short or empty), and at most TYPED_MAX_READ rows shown or passed over
        in one chain of pages (the engine remembers 600 shown ids; past that rows would come round again), after
        which there is no `next` and the answer is marked `truncated`."""
        first, rows, chains = None, [], []
        for i in range(TYPED_FILL_RUNS):
            if len(exclude) >= TYPED_MAX_READ:
                return first, rows, chains, exclude, False, True
            full = want is not None and len(rows) + len(chains) >= want
            out = run(exclude, S.MAX_LIMIT if late else 1 if full else (want or q.get("limit")), i > 0)
            first = first or out
            if want is None:
                want = q.get("limit") or (S.FIND_LIMIT if out.get("mode") == "find" else S.DEFAULT_LIMIT)
            got = [(d, "deals") for d in out.get("deals") or []] + [(d, "chains") for d in out.get("chains") or []]
            if not got:
                return first, rows, chains, exclude, False, False
            for n, (d, k) in enumerate(got):
                if len(rows) + len(chains) >= want:
                    if any(_row_fits(x, q) for x, _ in got[n:]):
                        return first, rows, chains, exclude, True, False   # (the rest of this engine page is not passed)
                    exclude = exclude + [x["id"][:8] for x, _ in got[n:]]
                    break
                exclude = [*exclude, d["id"][:8]]
                if _row_fits(d, q):
                    (rows if k == "deals" else chains).append(d)
            if not late and len(rows) + len(chains) >= want and out.get("next"):
                return first, rows, chains, exclude, len(exclude) < TYPED_MAX_READ, len(exclude) >= TYPED_MAX_READ
        return first, rows, chains, exclude, len(exclude) < TYPED_MAX_READ, len(exclude) >= TYPED_MAX_READ

    start = list(q.get("exclude_ids") or ())
    if len(start) >= TYPED_MAX_READ:
        raise BadInput(f"exclude_ids holds {len(start)} ids: a typed query pages through at most {TYPED_MAX_READ} rows of "
                       "a circle. Narrow the query (a smaller radius_m, a filter) instead of paging further.",
                       error="bad_query")
    out, rows, chains, shown, more, cut = page(start, None)
    if not (S.FAR_OK.get() or q.get("venue") or q.get("brand") or (out.get("match") or {}).get("venue")):
        # (the page can join several engine answers, each near first on its own)
        of = lambda w: {"at_status": w.get("status"),  # noqa: E731
                        "rank_tier": S._rank.TIER_OTHER_DAY if w.get("window") == "other" else None}
        rows = [x["row"] for x in S._rank.near_first([{**d, **of(d.get("when") or {}), "row": d} for d in rows])]
    want = q.get("limit") or (S.FIND_LIMIT if out.get("mode") == "find" else S.DEFAULT_LIMIT)
    ran = out["understood"]["query"]
    res = {"query": ran, "say": _say_where(
        _typed_say(rows, chains, out["location"], out["coverage"], more, bool(start), cut), out["location"]),
           "location": out["location"], "coverage": out["coverage"], "deals": rows}
    if out.get("mode"):
        # find mode's groups. Under a filter judged on the served rows the whole-answer totals are not known: only
        # this page's counts are stated then
        res["mode"] = out["mode"]
        if late:
            res["groups"] = [{"group": g["group"], "label": g["label"], "n": n} for g in out.get("groups") or []
                             for n in [sum(1 for d in rows if d.get("group") == g["group"])] if n]
        else:
            res["groups"] = out.get("groups") or []
    if chains:
        res["chains"] = chains
    # (2026-12-07, owner decision 2) plain menu prices that fit the query: apart from `deals`, on the first page only
    menu = [d for d in (out.get("menu_prices") or []) if _row_fits(d, q)] if not start else []
    if menu:
        res["menu_prices"] = menu
    if cut:
        res["truncated"] = {"rows_read": len(shown), "max": TYPED_MAX_READ,
                            "note": "more rows of this circle may fit; narrow the query to reach them"}
    # the typed objects behind the rows, each once, and the links between them (by ref; only links the store holds)
    public = os.environ.get("DEALFINDER_PUBLIC") == "1"
    refs, links, offers = [], [], []
    for d in rows + chains + menu:
        r, v = d.get("ref"), (d.get("venue") or {}).get("ref")
        if not r:
            continue
        refs.append(r)
        if v:
            refs.append(v)
            if r["type"] == "Deal":
                links.append({"link": "at_venue", "from": r, "to": v})
        m = d.get("match")
        if m and m.get("dish"):
            refs.append({"type": "Dish", "id": m["dish"]})
            if r["type"] == "Deal":
                offers.append((r["id"], m["dish"], m.get("relation"), m.get("asked")))
    refs += [{"type": "Dish", "id": d} for d in ran.get("dish") or []]
    res["objects"], brands = O.fetch(refs, public=public)
    stored = O.linked_pairs("offers", [(a, b) for a, b, _, _ in offers])
    for a, b, rel, asked in offers:
        if (a, b) in stored:
            links.append({"link": "offers", "from": {"type": "Deal", "id": a}, "to": {"type": "Dish", "id": b},
                          "relation": rel, "asked": asked})
    for (kind, key), bk in brands.items():
        links.append({"link": "branch_of" if kind == "Venue" else "offered_by", "from": {"type": kind, "id": key},
                      "to": {"type": "Brand", "id": bk}})
    res["links"] = links
    if more:
        loc = out["location"]
        res["next"] = {**{k: v for k, v in ran.items() if k != "exclude_ids"}, "radius_m": int(loc["radius_m"]),
                       "limit": want, "exclude_ids": shown[-S.MAX_EXCLUDE:],
                       **({"at": (out.get("next") or {}).get("when") or q["at"]} if q.get("at") else {})}
    res["data_note"], res["attribution"] = out["data_note"], out["attribution"]
    return res


# ---------------------------------------------------------------- deals_near: the location-first tool (plan PR 13)
MILE_M = 1609.344
NEAR_TOP = 10                  # the owner's answer size (2026-12-07 item 6): ten ranked rows; `next` for the rest
NEAR_RADIUS_MAX_MI = 25        # (owner, 2026-12-08) the widest step; the older surfaces keep the engine's 8 km cap
RADIUS_LADDER_MI = (3, 5, 10, 25)   # default 3 miles, then these steps while fewer than RADIUS_MIN_OPTIONS fit
RADIUS_MIN_OPTIONS = 10
COVERAGE_MIN = 0.80            # docs/eval/FILTER-COVERAGE-2026-12-08.md: a field under this is not a strict filter
# deal_kind -> the typed query keys it sets (plan PR 14: code-owned, said in trace.filter_notes)
DEAL_KINDS = {"happy_hour": {"daypart": ["happy_hour", "late_night"], "style": ["offers_only"]},
              "bogo": {"deal_type": ["bogo"]}, "free": {"deal_type": ["free"]},
              "percent_off": {"deal_type": ["percent_off"]}, "amount_off": {"deal_type": ["amount_off"]},
              "price_point": {"deal_type": ["price_point"]}, "combo": {"deal_type": ["combo"]},
              "special": {"deal_type": ["special"]}}
DEAL_KIND_SAY = {"happy_hour": "happy_hour: any offer running in a happy-hour or late-night window (social hours and "
                               "late-night price points included), read by our code, not the stored deal type",
                 "free": "free: a free item, a BOGO included"}
FILTER_KEYS = ("food", "drinks", "broader", "max_price", "daypart", "on_now", "deal_kind", "diet", "venue_kind",
               "channel", "avoid", "chain", "trust", "audience", *who.KEYS)
# words that say nothing about what the user wants: a q made only of these is dropped and said in trace.ignored, so an
# open ask is an open ask (docs/GRAPH-ARCHITECTURE.md section 4). (review of #194) Words the engine reads are NOT here:
# drink(s) and food(s) are a category, deal(s) asks for offers only (deals_near_me reads "deals" so), tonight is
# 19:00, today and now are the moment; "drink deals" keeps category drinks and "deals tonight" is asked for 19:00.
# special(s), offer(s), discount(s), promo(s) ask for offers only and eat(s), restaurant(s) for food, as deals_near_me
# reads them; test_deals_near checks that every word left here, sent alone, is read as an open ask
_FILLER = frozenset("a an the any some all and or of for in on at to me my us our here near nearby around close by "
                    "local area right currently good best great top find show list get give what whats what's are "
                    "is there place places spot spots stuff options option please thanks".split())
# food AND drink together is every category: the phrase is an open ask (Haiku sent "food and drink deals near me" on
# 12 of 12 open asks in the plan's baseline, which the parser read as a two-category ask). Taken out of q; the rest
# of q keeps its meaning ("food and drink deals tonight" -> "deals tonight")
_BOTH = re.compile(r"\b(?:foods?|eats|bites)\s*(?:and|&|or|n|'n'|,|/|\+)\s*(?:drinks?|beverages?)\b|"
                   r"\b(?:drinks?|beverages?)\s*(?:and|&|or|n|'n'|,|/|\+)\s*(?:foods?|eats|bites)\b", re.I)
NEAR_ASK_USER = ("near is missing: deals_near needs the user's location and none was sent. If you know where they "
                 "are, call again with near = {\"lat\": <number>, \"lon\": <number>} (their device position) or "
                 "near = {\"place\": \"<neighbourhood, city or ZIP>\"}. If you do not know: Ask the user "
                 "where they are. Never guess a location and never use a default city.")


_SCHEMA_KEYS = frozenset({"type", "value", "description", "items", "enum", "default", "title"})


def plain(v):
    """A caller's argument with small models' schema echoes taken out (plan PR 13; Qwen2.5 7B sent `at` as
    {"type": "string", "value": "monday 6pm"} and list items as {"type": "string"}): {"value": x} -> x, a bare
    {"type": ...} -> nothing, recursively. A real value passes unchanged."""
    if isinstance(v, dict):
        if v and set(v) <= _SCHEMA_KEYS:
            return plain(v.get("value")) if "value" in v else None
        return {k: plain(x) for k, x in v.items() if plain(x) is not None}
    if isinstance(v, list):
        out = []
        for x in v:
            x = plain(x)
            if isinstance(x, list):
                out += [y for y in x if y is not None]
            elif x is not None:
                out.append(x)
        return out
    return v


def is_filler(q: str | None) -> bool:
    words = re.findall(r"[a-z']+", (q or "").lower())
    return bool(words) and all(w in _FILLER for w in words)


def open_words(q: str | None) -> tuple[str | None, list[str]]:
    """q with what says nothing taken out: (q to run or None, what was ignored for trace.ignored). The "food and
    drink" phrase is taken out first (every category); then a q left with filler only is dropped whole. A q with
    any word the engine reads is kept as sent, minus the phrase."""
    if not q:
        return q, []
    ignored = []
    rest = q
    m = _BOTH.search(q)
    before = re.findall(r"[a-z']+", q[:m.start()].lower()) if m else []
    # only a bare phrase: a word before it that is not filler qualifies it ("bar food and drinks", "fast food and
    # drinks", "soul food and drinks"), and the engine reads the whole q
    if m and (not before or before[-1] in _FILLER or before[-1] in ("deal", "deals")):
        rest = re.sub(r"\s{2,}", " ", q[:m.start()] + " " + q[m.end():]).strip(" ,.;:-!?")
        ignored.append(f"\"{m.group(0)}\" in q (food and drink together is every category: an open ask)")
    if not re.search(r"[a-z]", rest.lower()) or is_filler(rest):
        return None, [f"q \"{q[:60]}\" (no wish in it: an open ask)"]
    return rest, ignored


_LATLON_TEXT = re.compile(r"^\s*\(?\s*(-?\d{1,2}(?:\.\d+)?)\s*[, ]\s*(-?\d{1,3}(?:\.\d+)?)\s*\)?\s*$")
_NEAR_ALIASES = {"latitude": "lat", "lng": "lon", "long": "lon", "longitude": "lon", "location": "place",
                 "address": "place", "city": "place", "zip": "place", "postcode": "place"}


def _in_us(lat: float, lon: float) -> bool:
    """Inside the box of the US states and territories we could serve (Hawaii and Alaska included)."""
    return 17.5 <= lat <= 72.0 and (-180.0 <= lon <= -64.0 or 172.0 <= lon <= 180.0)


def _pair_order(a, b, shape: str, notes: list) -> dict:
    """Two numbers sent without names ([a, b] or "a, b"), read as lat, lon. When that point is outside the US and
    the reversed one is inside, the pair was sent lon, lat: swapped and said. When neither is, an error naming the
    order, never a point in France or a silent empty answer."""
    try:
        x, y = float(a), float(b)
    except (TypeError, ValueError):
        raise BadInput(f"near as {shape} is two numbers, latitude first: [40.75, -73.99]") from None
    if _in_us(x, y):
        notes.append(f"near {shape} read as lat, lon")
        return {"lat": x, "lon": y}
    if _in_us(y, x):
        notes.append(f"near {shape} read as lon, lat (the other order is outside the US): swapped to lat {y:g}, lon {x:g}")
        return {"lat": y, "lon": x}
    raise BadInput(f"near {shape} [{a}, {b}] is not a point in the US either way round. Send latitude first, then "
                   "longitude, e.g. {\"lat\": 40.75, \"lon\": -73.99}, or {\"place\": \"...\"}", error="bad_location")


def _near_arg(near, notes: list | None = None) -> dict:
    import json as _json
    notes = [] if notes is None else notes
    if near in (None, "", {}):
        raise BadInput(NEAR_ASK_USER, error="location_needed")
    if isinstance(near, (list, tuple)) and len(near) == 2:
        near = _pair_order(near[0], near[1], "list", notes)
    if isinstance(near, str):
        m = _LATLON_TEXT.match(near)
        if m:
            near = _pair_order(m.group(1), m.group(2), "text", notes)
        elif near.strip().startswith("{"):
            try:
                near = _json.loads(near)
            except ValueError:
                raise BadInput("near is an object: {\"lat\": .., \"lon\": ..}, {\"place\": \"...\"} or {\"here\": \"...\"}") from None
            notes.append("near sent as JSON text, read as the object")
        else:
            near = {"place": near}
            notes.append("near sent as text, read as near.place")
    if not isinstance(near, dict):
        raise BadInput("near is an object: {\"lat\": .., \"lon\": ..}, {\"place\": \"...\"} or {\"here\": \"...\"}")
    # the same location under another common name ({"latitude", "longitude"}, {"lng"}, {"address"}): read and said
    renamed = {str(k): _NEAR_ALIASES[str(k).strip().lower()] for k in near if str(k).strip().lower() in _NEAR_ALIASES}
    if renamed:
        notes.append("near." + ", near.".join(f"{k} read as {v}" for k, v in renamed.items()))
    near = {_NEAR_ALIASES.get(str(k).strip().lower(), k): v for k, v in near.items()}
    if isinstance(near.get("place"), str) and _LATLON_TEXT.match(near["place"]) and near.get("lat") is None:
        m = _LATLON_TEXT.match(near.pop("place"))               # {"place": "32.797, -117.252"} is a point
        near.update(_pair_order(m.group(1), m.group(2), "place text", notes))
    bad = sorted(str(k)[:20] for k in near if k not in ("lat", "lon", "place", "here"))
    if bad:
        raise BadInput(f"near does not take {', '.join(bad[:4])}: it is {{lat, lon}}, {{place}} or {{here}}")
    if near.get("here") not in (None, ""):
        from . import here as H
        try:
            got = H.read(near["here"])
        except ValueError as e:
            raise BadInput(str(e), error="bad_here") from None
        return {"lat": got["lat"], "lon": got["lon"], "_here": True, **({"_label": got["label"]} if got.get("label") else {})}
    lat, lon = number(near.get("lat"), "near.lat", -90, 90), number(near.get("lon"), "near.lon", -180, 180)
    place = text(near.get("place"), "near.place", 120)
    if (lat is None) != (lon is None):
        raise BadInput("near takes both lat and lon, or place")
    if lat is None and not place:
        raise BadInput(NEAR_ASK_USER, error="location_needed")
    return {"lat": lat, "lon": lon} if lat is not None else {"place": place}


def _ids_list(v, name: str) -> list[str]:
    if v in (None, "", []):
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v) or len(v) > 12:
        raise BadInput(f"filter.{name} is a list of at most 12 ids (strings)")
    return [x.strip().lower().replace("-", " ") if name in ("food", "drinks", "diet") else x.strip().lower()
            for x in v if x.strip()]


def near_filter(f) -> tuple[dict, dict]:
    """deals_near's `filter` -> (the typed query keys it sets, notes for the trace). Food is a cuisine, a diet or a
    dish id; drinks are dish ids under drinks, or "any". Unknown ids are an error naming the closest ones."""
    import json as _json
    from .atlas import ontology as O, query as Q
    if f in (None, "", {}):
        return {}, {}
    if isinstance(f, str):
        try:
            f = _json.loads(f)
        except ValueError:
            raise BadInput("filter is a JSON object, e.g. {\"food\": [\"taco\"], \"max_price\": 10}") from None
    if not isinstance(f, dict):
        raise BadInput("filter is an object, e.g. {\"food\": [\"taco\"], \"max_price\": 10}")
    bad = sorted(str(k)[:30] for k in f if k not in FILTER_KEYS)
    if bad:
        import difflib
        close = [c for b in bad for c in difflib.get_close_matches(b, FILTER_KEYS, n=1, cutoff=0.6)]
        raise BadInput(f"filter does not take {', '.join(bad[:4])}. Filter keys: {', '.join(FILTER_KEYS)}."
                       + (f" Did you mean {close[0]}?" if close else ""), error="bad_filter")
    out: dict = {}
    notes: dict = {}
    cuis, diets, dishes = Q._ids("cuisine"), Q._ids("diet"), Q._ids("dish")
    for x in _ids_list(f.get("food"), "food"):
        if x in ("any", "all", "food", "foods", "everything"):
            out.setdefault("category", []).append("food")       # any food: the category, as drinks "any" is
        elif x in cuis:
            out.setdefault("cuisine", []).append(x)
        elif x in diets:
            out.setdefault("diet", []).append(x)
        elif x in O.DISH:
            out.setdefault("dish", []).append(x)
        elif x.endswith("s") and x[:-1] in O.DISH:
            out.setdefault("dish", []).append(x[:-1])          # "tacos" -> taco
        else:
            close = Q._near_ids(x, cuis + dishes)
            raise BadInput(f"unknown food '{x[:40]}': a cuisine ({', '.join(cuis[:8])} ...) or a dish id"
                           + (f"; closest: {', '.join(close)}" if close else "") + ". Dish ids: describe_ontology "
                           "section=dishes", error="bad_filter")
    for x in _ids_list(f.get("drinks"), "drinks"):
        if x in ("any", "drinks", "bar drinks", "alcohol"):
            out.setdefault("category", []).append("drinks")
        elif x == "coffee":
            out.setdefault("category", []).append("coffee")
        elif x in O.DISH or (x.endswith("s") and x[:-1] in O.DISH):
            out.setdefault("dish", []).append(x if x in O.DISH else x[:-1])
        else:
            close = Q._near_ids(x, dishes)
            raise BadInput(f"unknown drink '{x[:40]}': \"any\", or a drink id such as beer, wine, cocktail, margarita, "
                           "sake" + (f"; closest: {', '.join(close)}" if close else ""), error="bad_filter")
    if out.get("dish") and f.get("broader") in (True, "true", 1):
        out["relation"] = ["exact", "narrower", "broader"]
    # (plan PR 14) deal_kind is a function our code owns, never a stored column a model filters on: "happy_hour" is
    # read as the words "happy hour" are, by the time window (a happy-hour or late-night window, item class checked:
    # rank.daypart_match), so a "social hour" stored as `special` and a late-night price point ("10after10") are
    # happy hours here; the other kinds are the deal-type facet (its words, its column, its basis), where a BOGO is
    # also a free item (rank.deal_type_fit)
    kinds = _ids_list(f.get("deal_kind"), "deal_kind")
    badk = [k for k in kinds if k.replace(" ", "_") not in DEAL_KINDS]
    if badk:
        raise BadInput(f"unknown deal_kind '{badk[0][:40]}'; one of {', '.join(DEAL_KINDS)}", error="bad_filter")
    for k in kinds:
        k = k.replace(" ", "_")
        for key, ids in DEAL_KINDS[k].items():
            out[key] = list(dict.fromkeys([*(out.get(key) or []), *ids]))
    if kinds:
        notes["deal_kind"] = "; ".join(DEAL_KIND_SAY[k.replace(" ", "_")] for k in kinds if k.replace(" ", "_") in DEAL_KIND_SAY)
    for k_in, k_q in (("daypart", "daypart"), ("diet", "diet"), ("venue_kind", "venue_kind"),
                      ("channel", "channel"), ("avoid", "avoid")):
        ids = _ids_list(f.get(k_in), k_in)
        if ids:
            out[k_q] = list(dict.fromkeys([*(out.get(k_q) or []), *[i.replace(" ", "_") if k_q != "diet" else i for i in ids]]))
    aud = [x.replace(" ", "_") for x in _ids_list(f.get("audience"), "audience")]
    if set(aud) - set(Q._ids("audience")):
        raise BadInput(f"unknown audience '{next(x for x in aud if x not in Q._ids('audience'))[:40]}'; one of "
                       f"{', '.join(Q._ids('audience'))}", error="bad_filter")
    if aud:
        out["audience"] = aud
    if f.get("max_price") not in (None, ""):
        out["max_price"] = f["max_price"]
    if f.get("on_now") in (True, "true", 1):
        out["open_only"] = True
        notes["on_now"] = ("on at `at` (default now) by our code: the offer's stated hours, else the venue's opening "
                           "hours; a row with when.status unconfirmed is left out; when.holiday: it may not run that day")
    if f.get("chain") not in (None, "", "any"):
        out["chain"] = f["chain"]
    about = _who_for(*(f.get(k) for k in who.KEYS), error="bad_filter")
    out.update(about)
    notes.update({k: who.SAY[k] for k in about})
    if f.get("group_size") not in (None, "") and "group_size" not in about:
        notes["group_size"] = f"not read: a whole number from 1 to {who.SIZE_MAX}"
    if f.get("trust") not in (None, "", "any"):
        if f["trust"] != "confirmed":
            raise BadInput("filter.trust is \"confirmed\" (read on the venue's own page by us) or \"any\"", error="bad_filter")
        out["tier"] = ["confirmed"]
    for k in ("cuisine", "diet", "dish", "category"):
        if out.get(k):
            out[k] = list(dict.fromkeys(out[k]))
    if out.get("cuisine"):
        notes["food_group"] = ("below the coverage bar (52% of served deals state a cuisine): rows that match come "
                               "first; when fewer than the page match, rows whose cuisine is not stated follow, "
                               "labelled")
    if out.get("diet"):
        notes["diet"] = "rows the deal's words or the place's map entry tag with the diet; a row whose own words do not state it says so in its label"
    if out.get("avoid"):
        notes["avoid"] = "rows that state the condition are left out; a row that states none is kept"
    return out, notes


def _cuisine_unstated(ids: list[str]) -> set[str]:
    """Of these deal ids, the ones with no cuisine or diet value the engine could test (no cuisine / diet tag on the
    row and no map cuisine on its venue): the rows a cuisine filter cannot judge."""
    from .atlas import store as A
    if not ids:
        return set()
    con = A.connect()
    marks = ",".join("?" * len(ids))
    has = {r[0] for r in con.execute(f"SELECT DISTINCT deal_id FROM tags WHERE dim IN ('cuisine','diet') AND deal_id IN ({marks})", ids)}
    has |= {r[0] for r in con.execute(f"SELECT d.deal_id FROM deals d JOIN venues v ON v.venue_id = d.venue_id WHERE "
                                      f"d.deal_id IN ({marks}) AND COALESCE(v.cuisine, '') != ''", ids)}
    return set(ids) - has


def _quotes(rows: list[dict]) -> None:
    """Each venue deal's quote from its first source page (the evidence the row stands on), in place."""
    from .atlas import store as A
    want = {d["id"]: (d.get("sources") or [None])[0] for d in rows if d.get("id") and (d.get("ref") or {}).get("type") == "Deal"}
    if not want:
        return
    con = A.connect()
    marks = ",".join("?" * len(want))
    got: dict = {}
    for did, url, quote in con.execute(f"SELECT deal_id, url, quote FROM evidence WHERE deal_id IN ({marks}) AND "
                                       "COALESCE(quote, '') != ''", list(want)):
        if did not in got or url == want[did]:
            got[did] = quote
    for d in rows:
        q = got.get(d.get("id"))
        if q:
            d["quote"] = " ".join(str(q).split())[:240]


_ROW_DROP = ("score", "why", "rank_tier", "shown_before")


def _slim(rows: list[dict] | None) -> list[dict]:
    return [{k: v for k, v in d.items() if k not in _ROW_DROP and v is not None} for d in rows or []]


def client_hint_near(hint) -> dict | None:
    """Ladder step 2 (docs/GRAPH-ARCHITECTURE.md section 4): a location the client itself attached to the call.
    Only ChatGPT documents one (`_meta["openai/userLocation"]`: coarse; https://developers.openai.com/apps-sdk/reference,
    read 2026-12-07 for the plan). Coordinates when it sends them, else its city and region as place text. None when
    there is nothing usable. Never stored."""
    if not isinstance(hint, dict):
        return None
    lat, lon = hint.get("latitude", hint.get("lat")), hint.get("longitude", hint.get("lon"))
    try:
        if lat is not None and lon is not None and -90 <= float(lat) <= 90 and -180 <= float(lon) <= 180:
            return {"lat": float(lat), "lon": float(lon)}
    except (TypeError, ValueError):
        pass
    words = ", ".join(str(hint[k]).strip()[:60] for k in ("city", "region") if isinstance(hint.get(k), str) and hint[k].strip())
    return {"place": words} if words else None


_ID_LIKE = re.compile(r"[0-9a-f]{8,16}|r[0-9a-f]{7,15}|nm[0-9a-f]{6,14}")
_OTHER_KEY = (("daypart", ("breakfast", "brunch", "lunch", "dinner", "happy_hour", "late_night")),
              ("deal_kind", tuple(DEAL_KINDS)), ("venue_kind", ("bar", "pub", "brewery", "restaurant", "cafe",
                                                                 "fast_food", "nightclub")),
              ("diet", ("vegan", "vegetarian", "gluten free", "halal", "kosher")))
_ALLERGY_KEYS = ("allergies", "allergy", "allergens", "allergen", "intolerances", "allergic_to")
_ISO_Z = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?:Z|[+-]00:?00)$", re.I)


def _mend_args(q, filter, at, exclude, notes: list) -> tuple:
    """Slips any model makes, read as what they say instead of refused (each said in trace.read_as). What cannot be
    read stays an error naming the valid values (an unknown filter key, deal_kind or trust value). (2026-12-09, phase 1 close: Qwen2.5 7B lost most of its deals_near calls on
    these, and an error it cannot act on costs every model a turn.)
    - the user's words or the moment inside the filter: filter.q / query / keywords / text -> q; when / time / day -> at
    - a food or drink value that is a value of another filter key ("happy_hour", "fast_food", "vegetarian") -> that key
    - a food or drink value no vocabulary has: its one close id when there is exactly one ("tacoz" -> taco), else it
      stays and near_filter refuses it with the valid ids (never dropped: that would widen the ask to no filter);
      "any" / "all" for food -> the food category
    - exclude entries that are not ids from a previous answer: a condition name -> filter.avoid; the rest dropped
    - an ISO moment in UTC ("...T18:00:00Z") -> the same wall-clock time at the place: the caller is told the user's
      local time and models add the Z by habit (15 of Qwen's 80 calls); an explicit non-zero offset is kept."""
    from .atlas import ontology as O, query as Q
    words = [q] if isinstance(q, str) and q.strip() else []
    if isinstance(filter, dict):
        filter = dict(filter)
        for k, v in filter.items():                  # a list sent as its JSON text ('["lunch"]': 28 of Haiku's 208 calls)
            if isinstance(v, str) and v.lstrip().startswith("["):
                try:
                    filter[k] = plain(json.loads(v))
                    notes.append(f"filter.{k} sent as JSON text, read as the list")
                except ValueError:
                    pass
        for k in ("q", "query", "keywords", "keyword", "text", "words", "search"):
            v = filter.pop(k, None)
            if isinstance(v, list):
                v = " ".join(str(x) for x in v)
            if isinstance(v, str) and v.strip() and v.strip() not in words:
                words.append(v.strip())
                notes.append(f"filter.{k} read as q")
        for k in ("when", "time", "day", "moment", "datetime"):
            v = filter.pop(k, None)
            if v not in (None, "") and at in (None, ""):
                at = v
                notes.append(f"filter.{k} read as at")
        cuis, diets = set(Q._ids("cuisine")), set(Q._ids("diet"))
        # an allergy sent as ids: `allergies`, or "nut free" as a diet or a food -> avoid (never the closest diet)
        out_ = []
        for k in [k for k in filter if str(k).strip().lower() in _ALLERGY_KEYS]:
            v = ["allergies"] if filter[k] is True else re.split(r",|\band\b", filter[k]) if isinstance(filter[k], str) else filter[k] or []
            if not isinstance(v, list) or any(x is not None and not isinstance(x, str) for x in v):
                continue                             # a shape we do not read is refused, never dropped
            del filter[k]
            got = [x.strip() for x in v if x and x.strip().lower() not in ("", "none", "no", "nothing", "n/a", "false")]
            if got:
                out_ += got
                notes.append(f"filter.{k} read as avoid")
        from .atlas import free_from as _FF
        for k in ("diet", "food"):
            v = [x.strip() for x in filter[k].split(",")] if isinstance(filter.get(k), str) else filter.get(k)
            free = [x for x in v if isinstance(x, str) and re.search(r"(?i)[ _-]free$", x.strip())
                    and re.sub(r"[_-]", " ", x.strip().lower()) not in diets
                    and _FF.words("allergic to " + re.sub(r"[_-]", " ", x.strip())[:-5])[0]] if isinstance(v, list) else []
            if free:
                filter[k] = [x for x in v if x not in free]
                out_ += [re.sub(r"(?i)[\s_-]*free$", "", x.strip()) for x in free]
                notes += [f"{k} \"{x}\" read as avoid" for x in free]
        if out_:
            cur = filter.get("avoid")
            filter["avoid"] = list(dict.fromkeys([*([x.strip() for x in cur.split(",")] if isinstance(cur, str) else (cur or [])), *out_]))
        for key, extra in (("food", ("any", "all", "food", "foods", "everything")), ("drinks", ())):
            vals = filter.get(key)
            if isinstance(vals, str):
                vals = [x.strip() for x in vals.split(",")]
            if not isinstance(vals, list):
                continue
            keep = []
            for x in vals:
                if not isinstance(x, str) or not x.strip():
                    continue
                n = x.strip().lower().replace("-", " ")
                n_ = n.replace(" ", "_")
                if key == "food" and n in extra:
                    keep.append("any")                       # near_filter reads it as the food category
                    continue
                known = (n in cuis or n in diets or n in O.DISH or (n.endswith("s") and n[:-1] in O.DISH)) \
                    if key == "food" else (n in ("any", "drinks", "bar drinks", "alcohol", "coffee") or n in O.DISH
                                           or (n.endswith("s") and n[:-1] in O.DISH))
                if known:
                    keep.append(x)
                    continue
                other = next((k2 for k2, vals2 in _OTHER_KEY if n_ in vals2 or n in vals2), None)
                if other:
                    cur = filter.get(other)
                    cur = [cur] if isinstance(cur, str) else list(cur or [])
                    filter[other] = list(dict.fromkeys([*cur, n if other == "diet" else n_]))
                    notes.append(f"{key} \"{x}\" read as {other}")
                else:
                    # (review of #218) never widen: an unknown value becomes its one close id, said, or stays and is
                    # refused by near_filter with the valid ids. Words in q would drop the constraint silently
                    pool = (sorted(cuis) + sorted(diets) + list(O.DISH)) if key == "food" else list(O.DISH)
                    close = [c for c in Q._near_ids(n.replace("_", " "), pool, cutoff=0.8)]
                    if len(close) == 1:
                        keep.append(close[0])
                        notes.append(f"{key} \"{x}\" read as the id \"{close[0]}\" (the one close id)")
                    else:
                        keep.append(x)
            if keep:
                filter[key] = keep
            else:
                filter.pop(key, None)
    if isinstance(exclude, list):
        bad = [x for x in exclude if not (isinstance(x, str) and _ID_LIKE.fullmatch(x.strip().lower()))]
        if bad:
            exclude = [x for x in exclude if x not in bad]
            avoid = [str(x).strip().lower() for x in bad if str(x).strip().lower() in
                     ("min_spend", "membership", "app", "code", "purchase_required", "dine_in_only", "new_customer",
                      "restricted_audience")]
            if avoid and isinstance(filter, dict):
                cur = filter.get("avoid")
                filter["avoid"] = list(dict.fromkeys([*([cur] if isinstance(cur, str) else (cur or [])), *avoid]))
                notes.append("exclude: condition names read as filter.avoid")
            notes.append(f"exclude: {len(bad)} entr{'y' if len(bad) == 1 else 'ies'} that are not deal ids dropped "
                         "(exclude takes ids from a previous answer)")
    if isinstance(at, str) and _ISO_Z.match(at.strip()):
        notes.append(f"at \"{at}\" read as {_ISO_Z.match(at.strip()).group(1)} local time at the place")
        at = _ISO_Z.match(at.strip()).group(1)
    q = " ".join(words) if words else q
    return q, filter, at, exclude


def _foods_out(f, q, notes: list):
    """`filter` without the foods in its `avoid`, which free_from leaves out as if the words had said them ("gluten", a diet,
    joins the words `q`). A condition id, or a slip of one, stays for near_filter; `filter` itself is kept as sent, for `next`."""
    from .atlas import free_from as _FF, query as Q
    if not isinstance(f, dict) or not f.get("avoid"):
        return f, q
    vals = _ids_list(f["avoid"], "avoid")
    foods = [x for x in vals if x not in Q.AVOID and (set(_FF.words(f"allergic to {x}")[0]) - {*Q.AVOID} or    # ("cod" is no slip of "code")
                                                      not Q._near_ids(re.sub(r"[ -]", "_", x), list(Q.AVOID), cutoff=0.8))]
    if not foods:
        return f, q
    q = " ".join([*([q] if q else []), *_FF.leave_out(foods)]) or None
    notes.append(f"avoid {', '.join(foods)} read as food to leave out")
    return {**f, "avoid": [x for x in vals if x not in foods]}, q


def guidance(out: dict, first: bool = True) -> list:
    """(2026-12-15, Claude directory review criteria) how a deals_near result's fields are meant to be read, in the
    result rather than the tool description: tool descriptions say what a tool does and give no behavioural orders, and
    an agent reads its results anyway. Only the lines that apply to this answer, so a plain answer stays small.
    first: a first page, which also says how to report a deal or an empty answer (feedback.invite)."""
    from . import feedback
    rows = [d for k in ("deals", "also") for d in (out.get(k) or []) if isinstance(d, dict)]
    g = ["`say` is a complete answer in plain language, ready to show as is: the rows' prices, hours and "
         "sources, the radius, coverage and any substitution. The rows hold the same facts as fields."]
    if (out.get("coverage") or {}).get("status") == "partial":
        g.append("coverage.status is partial: some places here have not been read, so this answer cannot show that "
                 "there are no deals; coverage.note says what is unread.")
    if any((d.get("when") or {}).get("status") == "unconfirmed" or (d.get("when") or {}).get("hedged")
           for d in rows if isinstance(d.get("when"), dict)):
        g.append("when.status \"unconfirmed\" or when.hedged: the page leaves something out, a holiday, or a detail our "
                 "check did not match.")
    is_meant = lambda d: isinstance(d, dict) and d.get("alt") == "if_you_meant"  # noqa: E731
    if not all(map(is_meant, out.get("also") or [])):
        g.append("`also` rows are other places' offers, labelled alternatives, not offers of the chain or venue in q.")
    if meant := [d["label"] for d in (out.get("deals") or []) + (out.get("also") or []) if is_meant(d)]:
        g.append(f"Rows labelled \"{meant[0]}\" are that place's own deals: the word in q also names it. Use them when the user meant the place.")
    if out.get("menu_prices") or out.get("places"):
        g.append("menu_prices (what a thing costs) and places (no known deal) are not deals or savings.")
    if out.get("next"):
        g.append("More rows: deals_near with the `next` object as its arguments.")
    ask = feedback.invite(out) if first else None
    if ask:
        g.append(ask)
    return g


@_one_market_event
def deals_near_v2(near=None, q=None, filter=None, radius_mi=None, at=None, limit=None, exclude=None,
                  ignored: list | None = None, default_wait: float = 0, _now=None, hint=None,
                  lat=None, lon=None, place=None, here=None, location=None, when=None, next_=None,
                  loose_filter: dict | None = None) -> dict:
    """deals_near (docs/GRAPH-ARCHITECTURE.md section 4; plan PRs 13 and 16): location first, then the typed `filter`
    and/or plain words `q`, then the top ten rows ranked by the engine (deal quality and closeness), each complete
    (price, when, terms, conditions, source URL and quote), with a `trace` that says how the ask was run.

    near: {lat, lon} | {place} | {here} (here: PR 17). Missing -> BadInput telling the agent to ask the user.
    q: plain words; filler only ("food and drink deals") is dropped and said in the trace. filter: near_filter keys.
    radius_mi: the caller's radius (0.1 to 25), kept as sent: no backoff, and the answer offers the next step when
    fewer than RADIUS_MIN_OPTIONS fit. Not sent: the owner's rule (2026-12-08), 3 miles, backing off to 5, 10 and 25
    while fewer than RADIUS_MIN_OPTIONS options fit, said in `radius_note`, `say` and trace.radius.
    at: the moment (ISO or words). limit: 1-25, default 10. exclude: ids already shown (`next` fills it, with the
    radius the first page used). ignored: argument names an older caller sent (wait, wait_s, discover).
    Tier `rule` when only words (or nothing) are sent: the same engine run deals_near_me makes; `typed` when a filter
    is sent: the typed query (query_deals' path), the words read into it first. Blocking. Raises BadInput."""
    from .atlas import search as S
    # (review of 2026-12-09) the trace says which read served the ask: graph.db's, or the store's own when the graph
    # read fell back, and why (search.READ_NOTES, one note per read)
    from .atlas import ask_read as _AR, free_from as _FF
    notes: list = []
    tok = S.READ_NOTES.set(notes)
    tok_rings = S.RINGS.set({})        # (2026-12-22) a wider circle reads only what it adds
    tok_here = S.ALSO_HERE.set(True)   # (2026-12-14) a place's other offers on at the moment ride on its row
    h = _AR.begin()            # (2026-12-14) read on ask: the venues every search of this ask touched, queued at the end
    try:
        with _FF.asking() as free:
            out = _FF.told(_deals_near_v2(near, q, filter, radius_mi, at, limit, exclude, ignored, default_wait, _now,
                                          hint, lat, lon, place, here, location, when, next_, loose_filter), free)
    except BaseException:
        if h is not None:
            _AR.SEEN.reset(h[0])
        raise
    finally:
        S.READ_NOTES.reset(tok)
        S.RINGS.reset(tok_rings)
        S.ALSO_HERE.reset(tok_here)
    rd = S.read_note(notes)
    if rd and isinstance(out.get("trace"), dict):
        out["trace"]["read"] = rd
    g = guidance(out, first=not exclude and not next_)
    if g:
        out["guidance"] = g
    t0 = time.monotonic()
    note = _AR.end(h)
    if isinstance(out.get("trace"), dict):
        _read_on_ask(out, note, out["trace"])
        if h is not None:
            out["trace"]["ms"] = out["trace"].get("ms", 0) + int((time.monotonic() - t0) * 1000)
    if free is not None:
        _say_food_only(out, q if q not in (None, "") else (next_ or {}).get("q") if isinstance(next_, dict) else None)
    return out


def _deals_near_v2(near, q, filter, radius_mi, at, limit, exclude, ignored, default_wait, _now, hint, lat, lon, place,
                   here, location, when, next_, loose_filter) -> dict:
    import time as _t
    from .atlas import search as S
    t0 = _t.monotonic()
    near, q, filter, radius_mi, at, limit, exclude = (plain(x) for x in (near, q, filter, radius_mi, at, limit, exclude))
    lat, lon, place, here, location, when = (plain(x) for x in (lat, lon, place, here, location, when))
    read_as: list = []
    if near in (None, "", {}):
        # the location sent beside near instead of in it (lat/lon/place/here at the top level, or `location`): read
        top = {k: v for k, v in (("lat", lat), ("lon", lon), ("place", place), ("here", here)) if v not in (None, "")}
        if top:
            near = top
            read_as.append(f"{', '.join(top)} read as near")
        elif location not in (None, "", {}):
            near = location
            read_as.append("location read as near")
    if at in (None, "") and when not in (None, ""):
        at = when
        read_as.append("when read as at")
    if isinstance(next_, dict) and next_:
        # the previous answer's `next` object sent as one argument: its fields are the call
        near = near if near not in (None, "", {}) else next_.get("near")
        q = q if q not in (None, "") else next_.get("q")
        filter = filter if filter not in (None, "", {}) else next_.get("filter")
        radius_mi = radius_mi if radius_mi not in (None, "") else next_.get("radius_mi")
        at = at if at not in (None, "") else next_.get("at")
        exclude = exclude if exclude not in (None, "", []) else next_.get("exclude")
        read_as.append("next read as the call it holds")
    elif next_ not in (None, False, "", {}):
        read_as.append("next ignored: it is the object a previous answer returned (send its fields), not a flag")
    if loose_filter:
        # filter keys sent beside filter instead of in it ({"daypart": ["lunch"]} at the top level)
        loose_filter = {k: plain(v) for k, v in loose_filter.items()}
        filter = {**(filter if isinstance(filter, dict) else {}), **{k: v for k, v in loose_filter.items() if v is not None}}
        read_as.append(f"{', '.join(sorted(loose_filter))} read as filter")
    if isinstance(filter, str) and filter.strip().startswith("{"):
        import json as _json
        try:
            filter = _json.loads(filter)
        except ValueError:
            pass
    q, filter, at, exclude = _mend_args(q, filter, at, exclude, read_as)
    if isinstance(filter, dict):
        # slips a weaker model makes, read rather than refused: the moment put inside the filter, a daypart or a
        # deal kind sent as its own key ({"happy_hour": true}), a one-item list for a single-valued key
        filter = dict(filter)
        if "at" in filter:
            lifted = filter.pop("at")
            at = at if at not in (None, "") else lifted
        for k in [k for k in filter if isinstance(k, str) and k not in FILTER_KEYS]:
            key = k.strip().lower().replace(" ", "_")
            into = "daypart" if key in ("breakfast", "brunch", "lunch", "dinner", "late_night") else \
                "deal_kind" if key in ("happy_hour", "bogo", "free", "percent_off", "amount_off", "price_point", "combo",
                                       "special") else None
            if into and filter[k] not in (False, None, "", "false", 0):
                filter.pop(k)
                filter[into] = list(dict.fromkeys([*(filter.get(into) or []), key]))
        for k in ("chain", "trust", *who.KEYS):
            if isinstance(filter.get(k), list) and len(filter[k]) == 1:
                filter[k] = filter[k][0]
    source = "near"
    if near in (None, "", {}) and client_hint_near(hint):
        near, source = client_hint_near(hint), "client hint (approximate)"
    loc_in = _near_arg(near, read_as)
    if loc_in.pop("_here", False):
        source = "here handle"
    loc_label = loc_in.pop("_label", None)
    q = text(q, "q", 300)
    trace: dict = {"ignored": list(ignored or []), "location_source": source}
    q, dropped = open_words(q)
    trace["ignored"] += dropped
    r_mi = number(radius_mi, "radius_mi", 0.1, NEAR_RADIUS_MAX_MI)
    want = number(limit, "limit", 1, S.MAX_LIMIT, integer=True) or NEAR_TOP
    if isinstance(exclude, str):
        exclude = [x for x in exclude.split(",") if x.strip()]
    exclude = list(exclude or [])
    q_sent = q
    asked, q = _foods_out(filter, q, read_as)
    typed, notes = near_filter(asked)
    if read_as:
        trace["read_as"] = read_as
    at_sent = at = text(at, "at", 40)
    cap = int(NEAR_RADIUS_MAX_MI * MILE_M) + 1
    # (2026-12-10, brand asks) a chain named in the words ("McDonald's deals", "olive garden", "deals at Five Guys") is
    # the ask: that chain's offers at its nearest branches (the typed `brand` key), the other words read on top
    # ("Chili's happy hour"); never nearby deals of other places in its stead (docs/DECISIONS.md, 2026-12-10: "Brand
    # and venue names in deals_near")
    from .atlas import free_from as _FF
    brand = chain = None
    q = _FF.take(q, loc_in.get("lat"), loc_in.get("lon"))
    if q and not typed.get("brand") and typed.get("chain") != "local":
        from .atlas import brand_ask as _B
        brand = _B.brand_in_words(q)
        # its branches by key or by their own website (docs/DECISIONS.md 2026-12-24: the table)
        from .atlas import places as _places, store as _store, verify as _V
        at_ = brand and (loc_in if loc_in.get("lat") is not None else (_places.read(loc_in.get("place")) or {}).get("place"))
        near_ = _B.branches(_store.connect(), brand["keys"], at_["lat"], at_["lon"], (r_mi or RADIUS_LADDER_MI[-1]) * MILE_M) if at_ else []
        if brand and q == q.lower() and not S._own_words(brand["said"], S._name_tokens(brand["said"]), fuzzy=False):
            near_, brand["wish"] = [b for b in near_ if b["keyed"]], True       # ("margaritas", "bbq": as before)
        own, said = brand and _own_place(q, loc_in), S._name_tokens(brand["said"]) if brand else []
        # (row 1: with no branch of the chain near, a place whose name is the start of the chain's: "Ninety Nine" of "Ninety Nine Restaurant & Pub")
        starts = own and 1 < len(own[1]) and said[:len(own[1])] == own[1] and not _V.listed_chain(own[0]["brand_key"]) and not (
            near_ and near_[0]["distance_m"] <= RADIUS_LADDER_MI[0] * MILE_M)
        if own and (starts or set(own[1]) >= set(said)):
            brand = None if _place_wins(own, brand) else _with_branch(brand, own)
    town = in_town = None
    if q and not typed and loc_in.get("place") and not _WORDS_ONLY.get():
        # (2026-12-24, atlas/town.py) a place's whole name asked in a town: looked up in the whole town, whatever the words say
        from .atlas import town as _town
        town = in_town = _town.named(q, loc_in["place"], brand["keys"] if brand else ())
        if town and brand and not any(_place_wins((v, town["toks"]), brand) for v in town["hits"]):
            v, toks = town["hits"][0], set(town["toks"])
            if v["served"] and v["brand_key"] not in brand["keys"] and toks >= set(S._name_tokens(brand["said"])):
                brand = _with_branch(brand, ({**v, "distance_m": S.store.haversine_m(town["lat"], town["lon"], v["lat"], v["lon"])}, toks))
            town = None
        if town:
            far = max(S.store.haversine_m(town["lat"], town["lon"], v["lat"], v["lon"]) for v in town["hits"]) + 500
            town = {**town, "load_m": int((r_mi or RADIUS_LADDER_MI[0]) * MILE_M)}
            if r_mi is None or far <= r_mi * MILE_M:
                brand, cap = None, max(cap, int(far) + 1)
            else:
                town = in_town = None                      # (the caller's own radius does not reach it)
    if not brand and not typed and not town:
        from .atlas import brand_ask as _B
        chain = _B.brand_in_words(q, named=True)         # "friendly bar": no chain, but Friendly's own offers after the answer
    if brand:
        # beside the chain's offers: the asked place, then the nearest branches only their website tells that have a deal
        from .atlas import query as _Q
        extra = [b["venue_id"] for b in near_ if not b["keyed"]]
        extra = [v for v in extra if _store.connect().execute("SELECT 1 FROM deals WHERE venue_id=? AND status='active' LIMIT 1", (v,)).fetchone()]
        extra = list(dict.fromkeys([*([brand["own"]["venue_id"]] if brand.get("own") else []), *extra]))[:_Q.MAX_IDS]
        brand["who"] = [*brand["keys"], *extra]
        brand["near"] = [b for b in [*near_, *([brand["own"]] if brand.get("own") else [])] if b["distance_m"] <= RADIUS_LADDER_MI[0] * MILE_M]
        brand["filtered"] = bool(typed)
        typed = {**typed, "brand": brand["keys"], **({"venue": extra} if extra else {})}
        q = brand["rest"]
        trace["brand"] = {"said": brand["said"], "brand": brand["name"], "keys": brand["keys"],
                          **({"other_words": brand["asks"]} if brand.get("asks") else {})}

    def run(radius_m: int, fill: bool = False) -> dict:
        tr: dict = {}
        if not typed:
            out = deals_near(lat=loc_in.get("lat"), lon=loc_in.get("lon"), place=loc_in.get("place"), q=q, when=at,
                             radius_m=radius_m, limit=want, exclude=exclude or None, default_wait=default_wait,
                             _max_radius_m=cap)
            und = out.get("understood") or {}
            tr.update(tier="rule", query=und.get("query"))
            if und.get("unread"):
                tr["unread"] = und["unread"]
            return {"out": out, "trace": tr, "next": (out.get("next") or {}).get("exclude"),
                    "meant": [d for d in out.get("also") or [] if d.get("alt") == "if_you_meant"],
                    "res": {"say": out.get("say"), "deals": out.get("deals") or [], "chains": out.get("chains") or [],
                            "menu_prices": out.get("menu_prices"), "places": out.get("places"),
                            "alternatives": _slim(out.get("alternatives")) if WITH_ALTERNATIVES.get() else None}}
        tq: dict = {}
        if q:
            # the words read into the typed query first (the same reading deals_near_me gives them), then the
            # filter on top: a filter key replaces what the words said for that key
            probe = deals_near(lat=loc_in.get("lat"), lon=loc_in.get("lon"), place=loc_in.get("place"), q=q, when=at,
                               radius_m=radius_m, limit=1, _max_radius_m=cap)
            und = probe.get("understood") or {}
            tq = {k: v for k, v in (und.get("query") or {}).items() if k not in ("near", "radius_m", "limit", "exclude_ids", "at")}
            if not at and (und.get("query") or {}).get("at"):
                tq["at"] = und["query"]["at"]   # a moment the words state ("tonight" -> 19:00), unless `at` was sent
            if und.get("unread"):
                tr["unread"] = und["unread"]
        tq.update(typed)
        if tq.get("relation") and not tq.get("dish"):
            tq.pop("relation")
        tq["near"] = loc_in
        for k, v in (("radius_m", radius_m), ("at", at), ("limit", want), ("exclude_ids", exclude or None)):
            if v not in (None, "", []):
                tq[k] = v
        tok = S.ROWS_LAST.set(frozenset(brand["who"]) - {*brand["keys"], (brand.get("own") or {}).get("venue_id")} if brand else frozenset())
        try:
            out = query_deals(tq, default_wait, _now=_now, _max_radius_m=cap)
        finally:
            S.ROWS_LAST.reset(tok)
        rows, chains = out.get("deals") or [], out.get("chains") or []
        filled = 0
        if fill and tq.get("cuisine") and not out.get("next") and len(rows) + len(chains) < want:
            # (coverage rule) a cuisine filter keeps the rows it can judge first, then fills with rows whose cuisine
            # is not stated, labelled: 48% of served deals state none (docs/eval/FILTER-COVERAGE-2026-12-08.md)
            shown = {d["id"] for d in rows + chains}
            loose = {k: v for k, v in tq.items() if k not in ("cuisine", "limit", "exclude_ids")}
            loose["limit"] = S.MAX_LIMIT
            more = query_deals(loose, default_wait, _now=_now, _max_radius_m=cap).get("deals") or []
            cand = [d for d in more if d["id"] not in shown and d["id"] not in exclude]
            blank = _cuisine_unstated([d["id"] for d in cand])
            for d in cand:
                if len(rows) + len(chains) >= want:
                    break
                if d["id"] in blank:
                    rows.append({**d, "label": "cuisine not stated"})
                    filled += 1
        tr.update(tier="typed", query=out.get("query"))
        if filled:
            tr["not_stated"] = {"food_group": filled}
        return {"out": out, "trace": tr, "next": (out.get("next") or {}).get("exclude_ids"),
                "res": {"say": out.get("say"), "deals": rows, "chains": chains, "menu_prices": out.get("menu_prices")}}

    # ---- the radius rule (owner, 2026-12-08; plan PR 16). A brand ask backs off until one offer of the brand fits (its
    # offers all sit on its nearest branch); a local venue named in the words and not found in the circle widens too
    steps = [r_mi] if r_mi is not None else [max(RADIUS_LADDER_MI[0], far / MILE_M)] if town else list(RADIUS_LADDER_MI)
    need = 1 if brand else min(want, RADIUS_MIN_OPTIONS)
    tried, got, n_last, first, named_at, meant, word = [], None, 0, None, 0, [], "options"
    for mi in steps:
        rm = int(round(mi * MILE_M))
        tok = S.NEEDED.set(0 if brand or mi == steps[-1] else need)
        tok_t = S._town.ASKED.set(town)
        tok_f = S.FAR_OK.set(bool(brand) or r_mi is not None)
        try:
            got = run(rm)
        finally:
            S.FAR_OK.reset(tok_f)
            S._town.ASKED.reset(tok_t)
            S.NEEDED.reset(tok)
        meant = meant or got.get("meant") or []
        n_last = len(got["res"]["deals"]) + len(got["res"]["chains"])     # the rows of the answer: nothing else is counted
        if not tried and n_last >= need and r_mi is None and not brand and typed.get("chain") != "chain" \
                and (got["out"]["coverage"].get("local_deals") or 0) < S._rank.CHAIN_FILL_LOCALS:
            # a sparse area's page full of chain rows (rank.locals_first): fewer than SHORT local ones that day, one circle more
            n = sum(not d.get("chain") and (d.get("when") or {}).get("window") != "other" for d in got["res"]["deals"])
            n_last, word = (n, "local options") if n < S._rank.SHORT else (n_last, word)
        tried.append({"mi": mi, "options": n_last if n_last < need or brand else f"{need}+"})
        unknown = (got["out"].get("match") or {}).get("unknown") if not typed else None
        if unknown and r_mi is None:
            first = first or (got, n_last, len(tried))
            continue
        if (got["out"].get("match") or {}).get("venue"):
            named_at = len(tried)
            break                       # (a venue the words name is in the circle: a wider one adds none of its deals)
        if n_last >= need:
            break
    if brand and brand["rest"] and not n_last and S.chain_in_reach(brand["who"], int(round(steps[-1] * MILE_M))):
        # (2026-12-24) the chain has nothing that fits the other words ("Bareburger lunch combo"): what it does have, said as
        # such, before other places. The words' day and hour stay
        at0, q, at = at, None, at or (got["trace"].get("query") or {}).get("at")
        for mi in steps:
            own = run(int(round(mi * MILE_M)))
            if own["res"]["deals"] or own["res"]["chains"]:
                brand = {**brand, "missed_mi": tried[-1]["mi"]}
                got, n_last, tried = own, len(own["res"]["deals"]) + len(own["res"]["chains"]), [*tried, {"mi": mi, "options": 0}]
                break
        else:
            q, at = brand["rest"], at0
    if first and (got["out"].get("match") or {}).get("unknown"):
        # the name is not a venue anywhere within the widest circle: the first circle's answer, which says so
        got, n_last, k = first
        tried = tried[:k]
        trace["named_not_found_mi"] = steps[-1]
    used_mi = tried[-1]["mi"]
    if brand and n_last and S.ALLERGY.search(brand.get("asks") or ""):
        brand = {"missed_mi": used_mi, **brand}         # "Wendy's nut allergy": read by no filter, so nothing here is known to fit
    enough = n_last >= need or bool((got["out"].get("match") or {}).get("venue"))
    if typed.get("cuisine") and n_last < want and not got["next"]:
        # the coverage fill (rows whose cuisine is not stated) only once the radius is settled: a filled row is not
        # an option that fits, so it never stops the backoff
        got = run(int(round(used_mi * MILE_M)), fill=True)
    out, res = got["out"], got["res"]
    trace.update(got["trace"])
    rad = {"asked_mi": r_mi, "used_mi": used_mi, "rule": "caller's radius" if r_mi is not None else
           f"default {RADIUS_LADDER_MI[0]} mi, backing off to {', '.join(f'{x:g}' for x in RADIUS_LADDER_MI[1:])} mi "
           + (f"until an offer of {brand['name']} fits" if brand else
              f"while fewer than {RADIUS_MIN_OPTIONS} options fit"),
           "tried": tried}
    note = None
    if brand:
        note = _brand_answer(brand, res, out, rad, r_mi, used_mi, n_last, brand["rest"] if brand.get("missed_mi") else q, at,
                             default_wait, cap, exclude)
    elif r_mi is None and len(tried) > 1:
        mv = (out.get("match") or {}).get("venue")
        note = (f"{mv} is not within {RADIUS_LADDER_MI[0]:g} miles, so this looks out to {used_mi:g} miles."
                if mv and named_at > 1 else
                f"Fewer than {RADIUS_MIN_OPTIONS} {word} within {RADIUS_LADDER_MI[0]:g} miles, so this looks out to "
                f"{used_mi:g} miles.")
    if not enough and not brand:
        wider = next((x for x in RADIUS_LADDER_MI if x > used_mi), None)
        if wider and r_mi is not None:
            rad["next_step_mi"] = wider
            note = (f"Only {n_last} option{'s' if n_last != 1 else ''} within {used_mi:g} miles; ask again with "
                    f"radius_mi {wider:g} for more.")
        elif not wider:
            note = (f"No options within {used_mi:g} miles, the widest this searches." if not n_last and _plain.on() else
                    f"Only {n_last} option{'s' if n_last != 1 else ''} within {used_mi:g} miles, the widest this "
                    "searches.")
    if not brand and not typed:
        _venue_answer(res, out)
        if chain and not exclude and not (out.get("match") or {}).get("venue"):
            tq = {"near": loc_in, "brand": chain["keys"], "radius_m": int(round(used_mi * MILE_M)), "limit": S.MEANT_ROWS, **({"at": at} if at else {})}
            theirs = query_deals(tq, default_wait, _now=_now, _max_radius_m=cap)
            meant = meant + [{**d, "alt": "if_you_meant", "label": f"if you meant {chain['name']}"}
                             for d in (theirs.get("deals") or []) + (theirs.get("chains") or [])][:S.MEANT_ROWS]
        here = {d["id"] for d in res["deals"] + res["chains"]}
        if meant := [d for d in meant if d["id"] not in here]:
            res["also"] = (res.get("also") or []) + meant
        res["say"] = S.say_meant(res.get("say"), res["deals"] + meant)
    if in_town and (town or brand and brand.get("own")):
        # (2026-12-24) the words may be no name ("daily grind"): what they find without the town's place follows, as other places
        tok = _WORDS_ONLY.set(True)
        try:
            words = _deals_near_v2(loc_in, q_sent, filter, r_mi, at_sent, want, exclude, None, default_wait, _now, *[None] * 8, {})
        finally:
            _WORDS_ONLY.reset(tok)
        mine = _then_words(res, words, in_town["hits"][0]["name"])
        more = (words.get("next") or {}).get("exclude")
        got["next"] = [*mine, *more] if more else got["next"] if len(mine) >= want else None
    if note:
        res["radius_note"] = note
        if not brand:
            say = (res.get("say") or "").strip()
            # (2026-12-21, plain wording) the answer first, how far it looked after it (nothing found already says so)
            res["say"] = f"{note} {say}".strip() if not _plain.on() or not say else \
                say if not n_last else f"{say} {note}"
    loc = out.get("location") or {}
    res["deals"], res["chains"] = _slim(res["deals"]), _slim(res["chains"])
    if res.get("also"):
        res["also"] = _slim(res["also"])
        _quotes(res["also"])
    _quotes(res["deals"])
    rad["used_m"] = loc.get("radius_m")
    trace["radius"] = rad
    if notes:
        trace["filter_notes"] = notes
    trace["ms"] = int((_t.monotonic() - t0) * 1000)
    if not trace["ignored"]:
        trace.pop("ignored")
    cov = out.get("coverage") or {}
    res["say"] = _say_where(res.get("say"), loc)
    if loc_label and not loc.get("label"):
        loc = {**loc, "label": loc_label}
    res.update(location={k: loc.get(k) for k in ("label", "lat", "lon", "radius_m", "local_time") if loc.get(k) is not None},
               coverage={k: cov.get(k) for k in ("status", "note") if cov.get(k)}, trace=trace,
               data_note=out.get("data_note"), attribution=out.get("attribution"))
    if got["next"]:
        # the next page is of the same circle: the radius this page used is sent as the caller's
        res["next"] = {"near": near if isinstance(near, dict) and near.get("here") else loc_in,
                       **({"q": q_sent} if q_sent else {}), **({"filter": filter} if filter else {}),
                       **({} if town and r_mi is None else {"radius_mi": used_mi}), **({"at": at} if at else {}), "exclude": list(got["next"])[-S.MAX_EXCLUDE:]}
    return {k: v for k, v in res.items() if v not in (None, [], {})}


def _then_words(res: dict, words: dict, name: str) -> list[str]:
    """The rows the same ask finds as words, after the asked place's own (their ids are returned) and labelled as other places."""
    mine = [d["id"] for d in res["deals"] + res["chains"]]
    rows = [d for k in ("deals", "chains", "also") for d in words.get(k) or [] if d["id"] not in mine]
    res["also"] = _others(rows, f"not {name}: a nearby alternative")
    if rows and not mine:
        res["say"] = f"{(res.get('say') or '').split(' Nearby instead: ')[0]} Nearby instead: " + "; ".join(
            f"{d.get('title')} at {(d.get('venue') or {}).get('name') or d.get('brand') or 'a branch'}" for d in rows[:2]) + "."
    return mine


def _others(rows: list[dict], label: str) -> list[dict]:
    """Rows that are not what the ask named, kept as labelled nearby alternatives (`also`, alt "other_place")."""
    return [{**d, "alt": "other_place", "label": label} for d in rows]


def _venue_answer(res: dict, out: dict) -> None:
    """(2026-12-10) An ask that names a local venue answers with that venue's deals: rows of other places move to
    `also`, labelled, and `match` says what was matched. A name not known near here: every row is an alternative."""
    from .atlas import rank as R
    m = out.get("match") or {}
    if m.get("venue"):
        mine = lambda d: d.get("rank_tier") == R.TIER_FOCUS  # noqa: E731
        name = m["venue"]
        others = [d for d in res["deals"] if not mine(d)] + [d for d in res["chains"] if not mine(d)]
        res["deals"], res["chains"] = [d for d in res["deals"] if mine(d)], [d for d in res["chains"] if mine(d)]
        res["match"] = {k: v for k, v in m.items() if k in ("venue", "deals", "venues", "asked", "site")}
        label = f"not {name}: a nearby alternative"
    elif m.get("unknown"):
        others = res["deals"] + res["chains"]
        res["deals"], res["chains"] = [], []
        res["match"] = {"unknown": m["unknown"], "deals": 0}
        label = f"not '{m['unknown']}' (no venue of that name is known near here): a nearby alternative"
    else:
        return
    if others:
        res["also"] = _others(others, label)


BRAND_SAY_MAX = 420


def _own_place(q: str, near: dict) -> tuple[dict, list[str]] | None:
    """The venue at the point whose whole name the words hold (search.own_name), and those words."""
    from .atlas import search as S, store as A
    lat, lon = near.get("lat"), near.get("lon")
    if lat is None or lon is None:
        return None
    d = S.OWN_NAME_M / 111_000
    return S.own_name(q, [{**dict(r), "distance_m": A.haversine_m(lat, lon, r["lat"], r["lon"])} for r in A.connect().execute(
        "SELECT venue_id, name, addr, brand_key, website, lat, lon FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
        (lat - d, lat + d, lon - 2 * d, lon + 2 * d))])


def _with_branch(brand: dict, own: tuple[dict, list[str]]) -> dict:
    """The chain ask with the branch its words name (rows 1 and 2): that place's own deals are shown beside the chain's."""
    from .atlas import search as S
    rest, asks = (" ".join(w for w in (brand[k] or "").split() if not set(S._name_tokens(w)) <= set(own[1])) for k in ("rest", "asks"))
    return {**brand, "own": own[0], "rest": asks and rest or None, "asks": asks or None}


def _place_wins(own: tuple[dict, list[str]], brand: dict) -> bool:
    """Its name holds all the chain's words and more, and it is not the chain's (docs/DECISIONS.md 2026-12-24: the table, row 3)."""
    from .atlas import search as S, verify
    return set(own[1]) > set(S._name_tokens(brand["said"])) and not verify.is_chains(own[0], brand["keys"])


def _holds_unserved(venues: list[dict], asks: str) -> bool:
    """The store has an active deal of one of these places that says the asked words and that our checks hold back (tiers.load)."""
    from .atlas import search as S, store as A, tiers
    con, rows = A.connect(), {}
    for v in venues:
        for i, title, kind, dim, val in con.execute("SELECT d.deal_id, d.title, d.deal_type, t.dim, t.value FROM deals d LEFT JOIN tags t USING (deal_id) "
                                                    "WHERE d.venue_id=? AND d.status='active'", (v["venue_id"],)):
            rows.setdefault(i, {"title": title, "tags": {"deal_type": [kind]}})["tags"].setdefault(dim, []).append(val)
    fit = [i for i, d in rows.items() if S.says_words(d, asks)]
    return any(t["tier"] == "unserved" for t in tiers.load(con, fit).values())


def _brand_answer(brand: dict, res: dict, out: dict, rad: dict, r_mi, used_mi: float, n: int, rest, at, default_wait,
                  cap: int, exclude=()) -> str | None:
    """(2026-12-10) The answer to a brand ask: its offers (the typed rows as they are), or, with none in the circle,
    a plain "no current <brand> offer within N miles", the brand's nearest mapped branch when one is, and up to three
    nearby alternatives in `also`, each labelled as not the brand. Returns the radius note, if any."""
    from .atlas import brand_ask as B, free_from as _FF, search as S, store as A
    name = brand["name"]
    ruled = [*_FF.ASK.get()["free"], *_FF.ASK.get()["unread"]]
    # (never "none" of a branch at hand whose deal for these words is held back: docs/DECISIONS.md 2026-12-24)
    held = (" and" if ruled else "") + " that we could verify" if (not n or used_mi > RADIUS_LADDER_MI[0] or brand.get("missed_mi")) and _holds_unserved(
        brand["near"], brand.get("asks") or "") else ""
    words = _FF.split_diets(brand.get("asks") or "")[1]           # (free_from.told says of a diet what the offers do not)
    what = f"{name} offer" + (f" for '{words}'" if words else "") + (" that fits your filters" if brand["filtered"] else "") + \
        (f" that does not name {' or '.join(ruled)}" if ruled else "") + held
    loc = out.get("location") or {}
    first_mi = RADIUS_LADDER_MI[0]
    res["match"] = {"brand": name, "said": brand["said"], "offers": n}
    lat, lon = loc.get("lat"), loc.get("lon")

    def alternatives() -> list[dict]:
        """Up to three offers of other places for the words beside the name; what they do not say of an allergy is said (free_from.told)."""
        if lat is None:
            return []
        try:
            alt = deals_near(lat=lat, lon=lon, q=rest, when=at, radius_m=int(round((r_mi or first_mi) * MILE_M)),
                             limit=3, default_wait=default_wait, _max_radius_m=cap)
        except BadInput:
            return []
        keys = set(brand["who"])
        return [d for d in (alt.get("deals") or []) + (alt.get("chains") or []) if d.get("brand") != name
                and not keys & {d.get("brand_key"), (d.get("venue") or {}).get("brand_key"), ((d.get("venue") or {}).get("ref") or {}).get("id")}][:3]
    if n and brand.get("missed_mi"):
        near = S.asked_in(brand["who"], brand["asks"])      # a row that carries an asked word is never said not to fit
        diet, words = _FF.split_diets(brand["asks"])        # (free_from.told says of the diet what the rows do not)
        close = near if not diet else S.asked_in(brand["who"], words) if words else set()
        order = lambda d: (d["id"] not in near, d["id"] not in close)  # noqa: E731
        res["deals"].sort(key=order)
        res["chains"].sort(key=order)
        rows = sorted(res["deals"] + res["chains"], key=order)
        for d in rows:
            if d["id"] not in near:
                d["label"] = "; ".join(x for x in (f"does not fit '{brand['asks']}' exactly", d.get("label")) if x)
        has = "; ".join(f"{d.get('title')}, {(d.get('venue') or {}).get('distance_m', 0) / MILE_M:.1f} miles away"
                        + (f" ({t})" if (t := (d.get("when") or {}).get("text")) else "") for d in rows[:2])
        fits = rows[0]["id"] in near | close
        say = f"{name} does have: {has}." if not words else ("Closest" if fits else ("No other" if exclude else "No") + (f" {diet}" if diet else "")) + f" {name} offer" + (
            f"{'s' if len(rows) > 1 else ''} to '{words}': {has}." if fits else
            f"{held} fits '{words}' exactly within {brand['missed_mi']:g} miles. {name} does have: {has}.")
        if alts := alternatives():
            res["also"] = _others(alts, f"not {name}: a nearby alternative")
        res["say"] = say if len(say) <= BRAND_SAY_MAX else say[:BRAND_SAY_MAX - 1].rsplit(" ", 1)[0] + "."
        return None
    if n:
        if r_mi is None and used_mi > first_mi:
            note = f"No {what} within {first_mi:g} miles, so this looks out to {used_mi:g} miles."
            res["say"] = f"{note} {res.get('say') or ''}".strip()
            return note
        return None
    own = brand.get("own")                      # (asked by the chain's name alone, no place is meant: the nearest branch, as ever)
    own = own and set(S._name_tokens(own["name"])) != set(S._name_tokens(brand["said"])) and S.says_chain(own, brand["keys"]) and {
        "name": own["name"], "addr": own["addr"], "distance_m": int(own["distance_m"])}
    branch = own or (B.nearest_branch(A.connect(), brand["keys"], lat, lon, used_mi * MILE_M, keyed=bool(brand.get("wish"))) if lat is not None else None)
    say = f"No {'other ' if exclude else ''}current {what} is known within {used_mi:g} miles"
    if branch:
        res["match"]["nearest_branch"] = branch
        say += (f"; the nearest {name} is {branch['distance_m'] / MILE_M:.1f} miles away"
                + (f" ({branch['addr']})" if branch.get("addr") else ""))
    elif branch is None:
        say += f", and no {name} location is mapped that close"
    say += "."
    wider = next((x for x in RADIUS_LADDER_MI if x > used_mi), None) if r_mi is not None else None
    if wider:
        rad["next_step_mi"] = wider
        say += f" Ask again with radius_mi {wider:g} to look farther."
    alts = alternatives()
    res["deals"], res["chains"] = [], []
    if alts:
        res["also"] = _others(alts, f"not {name}: a nearby alternative")
        say += f" Closest alternatives, not {name}: " + "; ".join(
            f"{d.get('title')} at {(d.get('venue') or {}).get('name') or d.get('brand') or 'a branch'}"
            for d in alts[:2]) + "."
    res["say"] = say if len(say) <= BRAND_SAY_MAX else say[:BRAND_SAY_MAX - 1].rsplit(" ", 1)[0] + "."
    return None


# ---------------------------------------------------------------- locate (plan PR 17)
LOCATE_RADIUS_MI = 3
LOCATE_TOP = 8


def locate(place=None, lat=None, lon=None) -> dict:
    """locate: a place in words (or a point) -> where it is, a `here` handle for deals_near (valid HERE_TTL_S, never
    logged), other readings of the words, and what exists within LOCATE_RADIUS_MI miles: coverage, and counts of the
    served offers by dish, cuisine, deal kind and daypart, so an agent can say what is around before it asks. Public
    mode resolves the words offline only (geocoding_enabled). Never the caller's IP. Blocking. Raises BadInput."""
    from collections import Counter
    from . import here as H
    from .atlas import menu_prices as MP, rank as R, search as S
    lat, lon = number(lat, "lat", -90, 90), number(lon, "lon", -180, 180)
    if (lat is None) != (lon is None):
        raise BadInput("pass both lat and lon, or place")
    note: dict = {}
    ptxt = text(place, "place", 120)
    if lat is None:
        if not ptxt:
            raise BadInput("locate needs a place (a neighbourhood, city or ZIP) or lat/lon. If you do not know "
                           "where the user is, ask them.", error="location_needed")
        lat, lon, label = resolve_place(ptxt, info=note)
    else:
        label = None
    r_m = LOCATE_RADIUS_MI * MILE_M
    _, rows = S.read_graph(lat, lon, r_m)
    rows = [d for d in S._within(rows, r_m) if not MP.is_menu_price(d)]
    dish, cuis, kind, dpt = Counter(), Counter(), Counter(), Counter()
    for d in rows:
        f = R.facets(d)
        for x in f["item"]:
            dish[x] += 1
        for x in f["cuisine"] | f["diet"]:
            cuis[x] += 1
        for x in f["deal_type"]:
            kind[x] += 1
        for x in set((d.get("tags") or {}).get("daypart") or ()):
            dpt[x] += 1
    top = lambda c: [{"id": k, "n": n} for k, n in c.most_common(LOCATE_TOP)]  # noqa: E731
    probe = S.search(lat, lon, radius_m=min(r_m, S.MAX_RADIUS_M), limit=1)
    cov = probe.get("coverage") or {}
    label = label or (probe.get("location") or {}).get("label")
    alts = [a for a in (note.get("alternatives") or []) if isinstance(a, dict)][:5]
    miss = note.get("fallback")          # words that could not be placed: the city's centre (or the ZIP's middle) answers
    if miss:
        from .atlas import places as _pl
        miss = _pl.not_near(miss)
    if directory.ON.get():                                   # no alcohol among what is around
        dish = Counter({k: n for k, n in dish.items() if not directory.alcohol_id(k)})
        cuis = Counter({k: n for k, n in cuis.items() if not directory.alcohol_id(k)})
    return {**({"note": miss} if miss else {}),
            "here": H.issue(lat, lon, label), "expires_in_s": H.HERE_TTL_S, "label": label,
            **({"other_readings": alts} if alts else {}),
            "around": {"radius_mi": LOCATE_RADIUS_MI, "offers": len(rows), "dishes": top(dish), "cuisines": top(cuis),
                       "deal_kinds": top(kind), "dayparts": top(dpt)},
            "coverage": {k: cov.get(k) for k in ("status", "note") if cov.get(k)},
            "next": "deals_near with near = {\"here\": <this handle>}; the handle is valid "
                    f"{H.HERE_TTL_S // 60} minutes",
            "data_note": S.DATA_NOTE, "attribution": S.ATTRIBUTION}


# ---------------------------------------------------------------- graph_query (plan PR 29): local or keyed only
def graph_query(sql=None, near=None, radius_mi=None, at=None) -> dict:
    """One SELECT an agent wrote over graph.db (dealfinder/atlas/graph/query.py): checked by the firewall, bounded to
    the circle around `near` by our code, the selected ids served by the ask path. Never offered by a public server
    (tools.py public=False; owner 2026-12-08). Raises BadInput with the rule broken."""
    from .atlas.graph import firewall as _fw, query as _gq
    loc = _near_arg(near)
    if loc.get("place"):
        raise BadInput("graph_query takes near {lat, lon} or {here} (locate turns a place into a here handle)")
    r_mi = number(radius_mi, "radius_mi", 0.1, NEAR_RADIUS_MAX_MI)
    try:
        return _gq.run(text(sql, "sql", 4000), loc["lat"], loc["lon"], radius_m=(r_mi * MILE_M) if r_mi else None,
                       at=text(at, "at", 40))
    except _fw.Refused as e:
        raise BadInput(str(e), error="query_refused") from None
    except FileNotFoundError:
        raise BadInput("graph_query is not available yet on this server (no graph build)", error="no_graph") from None
