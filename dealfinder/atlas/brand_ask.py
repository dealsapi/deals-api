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
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import everyday
from .once import read_once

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
_TOKEN = re.compile(r"&|[a-z0-9][a-z0-9'’&.\-]*")         # "&" is a word of a name ("Dave & Buster's")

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
    """{squashed name: {"name": shown name, "keys": brand keys the store and the chain table use, "size": mapped branches}}."""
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
        one_word = len([t for t in _TOKEN.findall(_fold(name)) if t != "&"]) == 1
        if one_word and (n or 0) < ONE_WORD_MIN_VENUES:
            continue
        sq = squash(name)
        if sq in names:
            add(sq, names[sq]["name"], [bk, _keys.brand_key(name)], True)
        elif not _vocab(name):
            add(sq, name, [bk, _keys.brand_key(name)], False)
    try:
        size = dict(con.execute("SELECT brand_key, n_venues FROM brands").fetchall())
    except sqlite3.Error:
        size = {}
    for e in names.values():
        e["size"] = max((size.get(k) or 0 for k in e["keys"]), default=0)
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
    # (the store's per-thread connection: never closed here)
    fill = lambda: _CACHE.update(key=key, names=_build(con or store.connect()))  # noqa: E731
    read_once(_CACHE, lambda: _CACHE["key"] == key and _CACHE["names"] is not None,
              lambda: _CACHE["names"] is not None and _CACHE["key"][:2] == key[:2], fill)
    return _CACHE["names"]


def reset() -> None:
    _CACHE.update(key=None, names=None)


BIG_CHAIN, BIG_CHAIN_DISH = 50, 200      # branches from which an everyday word, or a dish, is first of all the chain (Chipotle, CAVA)


def big_chain(word: str) -> bool:
    """The word is, letter for letter, the name of a chain with many branches: Chipotle, not Friendly's for "friendly"."""
    e = catalogue().get(word)
    return bool(e) and squash(e["name"]) == word and e["size"] >= (BIG_CHAIN_DISH if _vocab(word) else BIG_CHAIN)


def brand_in_words(q: str | None, con=None, named: bool = False) -> dict | None:
    """The chain the words name, or None: {"name", "keys", "said": the words that are the name, "rest": the other words
    (None when they ask nothing more), "asks": those words without filler, for saying}. named: an everyday word counts too
    ("friendly" as Friendly's; everyday.describes). The longest name wins; a name after a place word or a negation is not one."""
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
    if j - i == 1 and not named:
        word = squash(toks[i])
        if everyday.describes(q, word) and (len(toks) > 1 or squash(e["name"]) != word or _vocab(word)):
            return None
    before = toks[i - 1] if i else ""
    if before in _PLACE_BEFORE or before in _NEG_BEFORE or (i >= 2 and toks[i - 2:i] in (["next", "to"], ["close", "to"],
                                                                                       ["other", "than"], ["instead", "of"])):
        return None
    head = toks[:i]
    while head and head[-1] in ("at", "from", "the", "of", "for", "in"):
        head = head[:-1]                                  # "deals at", "specials from", "anything at the"
    rest = [t for t in head + toks[j:] if t != "&"]
    asks = [t for t in rest if t.strip("'") not in FILLER]
    return {"name": e["name"], "keys": list(e["keys"])[:12], "said": " ".join(toks[i:j]),
            "rest": " ".join(rest) if asks else None, "asks": " ".join(asks) if asks else None}


def branches(con, keys: list[str], lat: float, lon: float, max_m: float) -> list[dict]:
    """The brand's mapped branches within max_m metres, nearest first: those with its key, and those on its own website under
    another key or none whose name agrees with it ("DQ Grill & Chill"; verify.is_chains). Each says whether it is `keyed`."""
    import math
    from . import chain_offers, rank, store, verify
    if not keys:
        return []
    dlat = max_m / 111_000.0
    dlon = max_m / (111_000.0 * max(0.2, math.cos(math.radians(lat))))
    sites = sorted(set().union(*(verify.chain_domains(k) for k in keys)))
    where = " OR ".join([f"brand_key IN ({','.join('?' * len(keys))})", *["website LIKE ?"] * len(sites)])
    try:
        rows = con.execute("SELECT venue_id, name, addr, brand_key, website, lat, lon FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                           f"AND ({where})", (lat - dlat, lat + dlat, lon - dlon, lon + dlon, *keys, *(f"%{d}%" for d in sites))).fetchall()
    except sqlite3.Error:
        return []
    names = [n for k in keys for n in chain_offers.chain_names(k)]
    ghosts, out = chain_offers.ghost_branches(con) if rows else {}, []
    for r in map(dict, rows):
        keyed = r["brand_key"] in keys
        if r["venue_id"] in ghosts or not keyed and not (verify.is_chains(r, keys) and rank.brand_name_agrees(r["name"], names)):
            continue
        d = store.haversine_m(lat, lon, r["lat"], r["lon"])
        if d <= max_m:
            out.append({**r, "keyed": keyed, "distance_m": int(d)})
    return sorted(out, key=lambda r: r["distance_m"])


def nearest_branch(con, keys: list[str], lat: float, lon: float, max_m: float, keyed: bool = False) -> dict | None:
    """The brand's nearest mapped branch of its name within max_m metres, one with its key first (`keyed`: only such): {"name", "addr",
    "distance_m"}; {} when only places of other names are filed under it; None when there is none."""
    from .search import says_chain
    near = [r for r in branches(con, keys, lat, lon, max_m) if r["keyed"] or not keyed]
    mine = sorted((r for r in near if says_chain(r, keys)), key=lambda r: not r["keyed"])
    return {k: mine[0][k] for k in ("name", "addr", "distance_m")} if mine else {} if near else None
