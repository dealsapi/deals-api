"""A chain named in an ask's words ("McDonald's deals near me", "olive garden", "deals at Five Guys"): which brand, and
what the rest of the words ask for (docs/DECISIONS.md, 2026-12-10: "Brand and venue names in deals_near").

The catalogue is the chain seed list (data/seed/chain_seed.json, servable entries, their aliases), the store's
`brands` rows with enough branches to be a chain (BRAND_MIN_VENUES; a one-word name needs ONE_WORD_MIN_VENUES and must
not read as ask vocabulary: "Burrata", "Love" and "Lemonade" stay words), and a few nicknames (NICKNAMES). A name is
matched on its letters and digits only, so "McDonald's", "mcdonalds" and "Mc Donalds" are one name; a possessive
("Olive Garden's") and the name without its own possessive ("McDonald", from six letters: "chili" and "wendy" stay
words) are read too.

The brand wins over a dish when the words match a brand's whole name: "Wingstop" is the chain, "wings" the dish,
"Five Guys" the chain, "burger" the dish. A name after a place word ("happy hour near Starbucks") or a negation
("burgers not McDonald's") is not a brand ask; search.venue_negation reads the second.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

BRAND_MIN_VENUES = 10          # a `brands` row (not on the seed list) is a chain from this many branches
ONE_WORD_MIN_VENUES = 25       # ... and a one-word name from this many ("Paul", "Noir", "Bodega" are 10 to 12)
MAX_SPAN = 6                   # words in the longest name read
NICKNAMES = {                  # squashed nickname -> squashed name of the chain
    "mickeyds": "mcdonalds", "mickeyd": "mcdonalds", "mcds": "mcdonalds", "mcd": "mcdonalds", "maccas": "mcdonalds",
    "bk": "burgerking", "dq": "dairyqueen", "bww": "buffalowildwings", "bdubs": "buffalowildwings",
    "chickfila": "chickfila", "cfa": "chickfila", "dunkindonuts": "dunkin", "kfc": "kfc",
    "papajohn": "papajohns", "timhortons": "timhortons", "timmies": "timhortons",
}
# words around a name that ask nothing ("any deals at", "what are ... running today" keeps "today": the engine reads it)
FILLER = frozenset(
    "a an the any some all and or of for in on at to me my us our here near nearby around close by local area right "
    "currently current good best great top find show list get give what whats what's are is there place places spot "
    "spots stuff options option please thanks deal deals special specials offer offers promo promos promotion "
    "promotions coupon coupons discount discounts sale sales from have has got do does running going happening "
    "anything something going on can could you i we want looking look for know tell about with going latest new "
    "this that these those location locations branch branches store stores restaurant restaurants".split())
_PLACE_BEFORE = frozenset("near around by outside beside behind opposite across past nearby".split())
_NEG_BEFORE = frozenset("not no except excluding besides without skip but".split())
_TOKEN = re.compile(r"[a-z0-9][a-z0-9'’&.\-]*")

_LOCK = threading.Lock()
_CACHE: dict = {"key": None, "names": None}


def _fold(s) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower().replace("’", "'")


def squash(s) -> str:
    """A name as its letters and digits ("McDonald's" -> "mcdonalds", "Chick-fil-A" -> "chickfila"); & is "and"."""
    return re.sub(r"[^a-z0-9]", "", _fold(s).replace("&", "and"))


def _vocab(word: str) -> bool:
    """The word alone reads as ask vocabulary (a dish, cuisine, category, deal kind, or a daypart in words)."""
    from . import intent as _intent
    try:
        p = _intent.parse(word, datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001 - a parser hiccup never blocks a brand
        return False
    return bool(p.get("items") or p.get("cuisines") or p.get("categories") or p.get("deal_types")
                or (p.get("dayparts") and p.get("daypart_source") == "text"))


def _seed() -> list[dict]:
    p = Path(__file__).resolve().parents[2] / "data" / "seed" / "chain_seed.json"
    try:
        return [c for c in json.loads(p.read_text()).get("chains") or [] if c.get("brand_key") and c.get("servable", True)]
    except (OSError, ValueError):
        return []


def _build(con) -> dict[str, dict]:
    """{squashed name: {"name": shown name, "keys": brand keys the store and the chain table use}}."""
    from .. import store as _keys
    names: dict[str, dict] = {}

    def add(sq, name, keys, sure):
        if len(sq) < 3 and sq not in NICKNAMES:
            return
        e = names.setdefault(sq, {"name": name, "keys": [], "sure": sure})
        if sure and not e["sure"]:
            e.update(name=name, sure=True)
        for k in keys:
            if k and k not in e["keys"]:
                e["keys"].append(k)

    for c in _seed():
        keys = [c["brand_key"], _keys.brand_key(c.get("name"))]
        for n in [c.get("name"), *(c.get("aliases") or [])]:
            if n and not re.search(r"\d{3,}|building|terminal", n, re.I):
                add(squash(n), c["name"], keys, True)
    try:
        rows = con.execute("SELECT brand_key, name, n_venues FROM brands WHERE n_venues >= ?", (BRAND_MIN_VENUES,)).fetchall()
    except sqlite3.Error:
        rows = []
    for bk, name, n in rows:
        if not name or not str(name).isascii():
            continue
        one_word = len(_TOKEN.findall(_fold(name))) == 1
        if one_word and (n or 0) < ONE_WORD_MIN_VENUES:
            continue
        sq = squash(name)
        if sq in names:
            add(sq, names[sq]["name"], [bk, _keys.brand_key(name)], True)
        elif not _vocab(name):
            add(sq, name, [bk, _keys.brand_key(name)], False)
    # the name without its own possessive ("McDonald"), from six letters ("chili", "wendy" stay words) and unless it is
    # a word of the ask
    for sq, e in list(names.items()):
        bare = re.sub(r"['’]s$", "", _fold(e["name"]).strip())
        bsq = squash(bare)
        if bsq != sq and bsq not in names and len(bsq) >= 6 and not _vocab(bare):
            names[bsq] = e
    for nick, sq in NICKNAMES.items():
        if sq in names and nick not in names:
            names[nick] = names[sq]
    return names


def catalogue(con=None) -> dict[str, dict]:
    """The names, built once per store file (and again within the hour it changes)."""
    from . import store
    path = str(store.DB)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = None
    key = (path, os.environ.get("DEALFINDER_ATLAS_DB"), mt // 3600 if mt else None)
    with _LOCK:
        if _CACHE["key"] == key and _CACHE["names"] is not None:
            return _CACHE["names"]
    names = _build(con or store.connect())     # (the store's per-thread connection: never closed here)
    with _LOCK:
        _CACHE.update(key=key, names=names)
    return names


def reset() -> None:
    with _LOCK:
        _CACHE.update(key=None, names=None)


def brand_in_words(q: str | None, con=None) -> dict | None:
    """The chain the words name, or None: {"name", "keys", "said": the words that are the name, "rest": the other words
    (None when they ask nothing more), "asks": those words without filler, for saying}. The longest name wins; a name after a place word or a negation is not one."""
    if not q or not str(q).strip():
        return None
    toks = _TOKEN.findall(_fold(q))
    if not toks or len(toks) > 20:
        return None
    names = catalogue(con)
    best = None
    for i in range(len(toks)):
        for j in range(min(len(toks), i + MAX_SPAN), i, -1):
            span = toks[i:j]
            sq = squash("".join(span))
            e = names.get(sq)
            if e is None and re.search(r"['’]s$", span[-1]):
                e = names.get(squash("".join(span)[:-2]))       # a possessive: "Olive Garden's"
            if e is None:
                continue
            if best is None or (j - i) > (best[1] - best[0]):
                best = (i, j, e)
            break
    if best is None:
        return None
    i, j, e = best
    before = toks[i - 1] if i else ""
    if before in _PLACE_BEFORE or before in _NEG_BEFORE or (i >= 2 and toks[i - 2:i] in (["next", "to"], ["close", "to"],
                                                                                       ["other", "than"], ["instead", "of"])):
        return None
    head = toks[:i]
    while head and head[-1] in ("at", "from", "the", "of", "for", "in"):
        head = head[:-1]                                  # "deals at", "specials from", "anything at the"
    rest = head + toks[j:]
    asks = [t for t in rest if t.strip("'") not in FILLER]
    return {"name": e["name"], "keys": list(e["keys"])[:12], "said": " ".join(toks[i:j]),
            "rest": " ".join(rest) if asks else None, "asks": " ".join(asks) if asks else None}


def nearest_branch(con, keys: list[str], lat: float, lon: float, max_m: float) -> dict | None:
    """The brand's nearest mapped branch within max_m metres: {"name", "addr", "distance_m"}, else None."""
    from . import chain_offers, store
    if not keys:
        return None
    dlat = max_m / 111_000.0
    import math
    dlon = max_m / (111_000.0 * max(0.2, math.cos(math.radians(lat))))
    marks = ",".join("?" * len(keys))
    try:
        rows = con.execute(f"SELECT venue_id, name, addr, lat, lon FROM venues WHERE brand_key IN ({marks}) AND lat BETWEEN ? AND ? "
                           "AND lon BETWEEN ? AND ?", (*keys, lat - dlat, lat + dlat, lon - dlon, lon + dlon)).fetchall()
    except sqlite3.Error:
        return None
    best = None
    ghosts = chain_offers.ghost_branches(con) if rows else {}
    for vid, name, addr, vlat, vlon in rows:
        if vlat is None or vlon is None or vid in ghosts:
            continue
        d = store.haversine_m(lat, lon, vlat, vlon)
        if d <= max_m and (best is None or d < best["distance_m"]):
            best = {"name": name, "addr": addr, "distance_m": int(d)}
    return best
