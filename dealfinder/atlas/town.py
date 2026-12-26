"""(2026-12-24) A place asked by its whole name in a town: near={"place": "Omaha, NE"}, q="Westend Cocktails and Appetizers".

A city ask looks a few km around the centre, so a place on the edge of town was never seen and its name was read as a
chain or a dish. Here the whole name is looked up in the whole town first (venues.norm_name is indexed): one hit is the
place, several are its branches, all listed. Only a whole name counts, and only when the ask holds nothing else that
could be a name."""
from __future__ import annotations

import contextvars
import re

from .. import brands as _brands
from . import places, store

ASKED: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar("atlas_town_asked", default=None)
CIRCLE_X = 1.5              # a town without a stored outline: its equivalent radius times this, at least CIRCLE_MIN_M
CIRCLE_MIN_M = 4000
AT_M = 200                  # one place on two map entries this near is one place
SAID_AT, NAMED_AT = (10, 3), 10    # (one word, more words), names: measured in docs/DECISIONS.md 2026-12-24
OUTLINE_M = 300             # (onboard.EDGE_M) the Census outlines are simplified: this far outside still counts


def _scopes(p: dict) -> list:
    """[test(lat, lon)], the town first, then the metro of a city that gives a metro its name ("Phoenix" for Tempe)."""
    outline = places.outline(p["name"], p["state"])
    reach = max(CIRCLE_MIN_M, p["r_km"] * 1000 * CIRCLE_X)
    near = lambda la, lo: store.haversine_m(p["lat"], p["lon"], la, lo) <= reach  # noqa: E731
    d, dx = OUTLINE_M / 111_000, OUTLINE_M / 85_000
    inside = (lambda la, lo: any(places._inside(outline, la + a, lo + b) for a, b in ((0, 0), (d, 0), (-d, 0), (0, dx), (0, -dx)))) \
        if outline else near
    rings = places.named_metro(p["name"], p["state"])
    return [_boxed(inside, outline, d, dx) if outline else inside, *([_boxed(lambda la, lo: places._inside(rings, la, lo), rings)] if rings else [])]


def _boxed(test, rings: list, d: float = 0, dx: float = 0):
    """The test, asked only of points in the rings' box: a chain has thousands of branches in the country."""
    xs, ys = [x for r in rings for x, _ in r], [y for r in rings for _, y in r]
    s, n, w, e = min(ys) - d, max(ys) + d, min(xs) - dx, max(xs) + dx
    return lambda la, lo: s <= la <= n and w <= lo <= e and test(la, lo)


def _candidates(q: str) -> list[dict]:
    """Venues whose name starts as some run of the ask's words does (two words, or the whole of a one-word name)."""
    from .search import _fold
    toks, spans = _brands.norm_name(_fold(q)).split()[:12], set()
    for i, t in enumerate(toks):
        for a in {t, t + "s", t[:-1] if t.endswith("s") else t}:    # ("Joey's" is kept as "joey", "Joeys" as "joeys")
            for the in ("", "the "):
                spans.add((the + a, the + a + "\0"))                 # that word alone
                if i + 1 < len(toks):
                    b = toks[i + 1]
                    b = b[:-1] if len(b) > 3 and b.endswith("s") else b
                    spans.add((f"{the}{a} {b}", f"{the}{a} {b}{{"))
    con, out = store.connect(), {}
    for lo, hi in spans:
        for r in con.execute("SELECT venue_id, name, brand_key, website, lat, lon, addr FROM venues WHERE norm_name >= ? AND norm_name < ?", (lo, hi)):
            out[r["venue_id"]] = dict(r)
    return list(out.values())


def _ordinary(con, toks: list[str]) -> bool:
    """The words are said of other places too, so in a whole town they are no name ("all you can eat", "early bird"): the deals of
    SAID_AT places not called so say them, or NAMED_AT longer names hold them ("Costco Food Court")."""
    from . import search as S
    like, at = "%".join(re.sub(r"s$", "%s", t) for t in toks) + "%", lambda s: S._find(S._name_tokens(s), toks)  # noqa: E731
    said, longer = set(), set()
    for r in con.execute("SELECT deal_id, quote AS said FROM evidence WHERE quote LIKE ?1 UNION ALL SELECT deal_id, title FROM deals WHERE title LIKE ?1", ("%" + like,)):
        if at(r["said"]) >= 0:
            v = con.execute("SELECT v.venue_id, v.name FROM deals d JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?", (r["deal_id"],)).fetchone()
            if v and at(v["name"]) < 0:
                said.add(v["venue_id"])
                if len(said) >= SAID_AT[len(toks) > 1]:
                    return True
    for r in con.execute("SELECT norm_name FROM venues WHERE norm_name LIKE ?", ("%_" + like,)) if len(toks) > 1 else ():
        name = r["norm_name"].removeprefix("the ")
        if at(name) > 0:
            longer.add(name)
    return len(longer) >= NAMED_AT


def named(q: str | None, place: str | None, chain: list[str] = ()) -> dict | None:
    """{"hits": the venues of that whole name in the town, "toks": the words that are the name, "label"} or None.
    `chain`: the keys of the chain the words name; when every hit is a branch of it, the ask is the chain's and nothing is looked up."""
    from . import search as S, tiers
    got = places.read(place) if place else None
    p = got and not got["head"] and got["place"]
    qtoks = S._name_tokens(q)
    if not p or not 1 <= len(qtoks) <= 12 or not store.connect().execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='venues_norm'").fetchone():
        return None                          # (the index comes with the public copy: ops/atlas-public-snapshot.sh; never a scan)
    around = set(S._name_tokens(place)) | set(S._name_tokens(p["name"]))
    # (a dish word before a kind of place is no name here, "taco shop": a whole town has one of that name; "Sogo Express" is one)
    words = S._own_words(q, qtoks, fuzzy=False) - ({m[1] for m in S._DISH_PLACE.finditer(" ".join(qtoks))} - set(S._name_tokens(S._intent.leftover(q, fuzzy=False))))
    dish = lambda toks: S._menu_items.on() and tuple(toks) in S.dish_runs(store.connect())  # noqa: E731
    caps = {t for w in re.findall(r"\S+", S._fold(q)) if w[:1].isupper() or w[:1].isdigit() for t in S._name_tokens(w)} | {"and", "of", "the", "n"}
    named_, best = [], None
    for v in _candidates(q):
        toks = next((t for t in S.name_cuts(v["name"]) if t and S._find(qtoks, t) >= 0), None)
        if not toks or not words - set(toks) <= around or dish(toks):    # (another name beside it, or a dish: not this place)
            continue
        if words.isdisjoint(toks):
            continue                         # a name of ask words ("Sushi Cafe") counts close by only (search.own_name): a town is not close
        if len(toks) == 1 and (not caps.issuperset(toks) or [t for t in qtoks if t not in toks and t not in around and t != "restaurant"]):
            continue                         # a name of one word: only the whole ask, written as a name
        named_.append((v, toks))
        best = max(best or 0, len(toks))
    named_ = [(v, t) for v, t in named_ if len(t) == best]
    con, hits = store.connect(), []
    for test in _scopes(p) if named_ else ():
        hits += [v for v, _ in named_ if v not in hits and test(v["lat"], v["lon"])]
        if hits:
            ids = {r[0]: r[1] for r in con.execute("SELECT deal_id, venue_id FROM deals WHERE status='active' AND venue_id IN "
                                                   f"({','.join('?' * len(hits))})", [v["venue_id"] for v in hits])}
            tier = tiers.load(con, list(ids))
            served = {v for i, v in ids.items() if (tier.get(i) or {}).get("tier") != "unserved"}
            for v in hits:
                v["served"] = v["venue_id"] in served
            if served:
                break                                                # (none in town has a deal: the suburbs' branches too)
    if all(v["brand_key"] in chain for v in hits) or _ordinary(con, named_[0][1]):      # (also with no hit)
        return None
    for v in hits:
        v["town"] = places.town_of(v["addr"], v["lat"], v["lon"])
    label = places.label(p)
    hits.sort(key=lambda v: (not v["served"], bool(_away(v["town"], label)), store.haversine_m(p["lat"], p["lon"], v["lat"], v["lon"])))
    return {"hits": hits, "toks": named_[0][1], "label": label, "lat": p["lat"], "lon": p["lon"]}


def rows(town: dict, lat: float, lon: float, country, venues: list[dict], deals: list[dict]) -> tuple[list[dict], list[dict]]:
    """The circle's venues with the town's hits added, wherever in town they are, at their distance from it; of the deals only those
    of that name: other places' rows come from the ask as words (public._then_words), so nothing else is ranked here."""
    from . import search as S
    have, ids = {v["venue_id"] for v in venues}, {v["venue_id"] for v in town["hits"]}
    own = ids | {v["venue_id"] for v in venues if S._core(S._name_tokens(v["name"])) == S._core(town["toks"])}
    venues, deals = list(venues), [d for d in deals if (d.get("venue") or {}).get("venue_id") in own]
    for h in town["hits"]:
        if h["venue_id"] in have:
            continue
        vs, ds = S.read_graph(h["lat"], h["lon"], AT_M, country=country)
        mine = {v["venue_id"]: {**v, "distance_m": store.haversine_m(lat, lon, v["lat"], v["lon"])} for v in vs
                if v["venue_id"] not in have and (v["venue_id"] in ids or S._core(S._name_tokens(v["name"])) == S._core(town["toks"]))}
        have |= set(mine)
        venues += mine.values()
        deals += [{**d, "venue": mine[d["venue"]["venue_id"]]} for d in ds if (d.get("venue") or {}).get("venue_id") in mine]
    return venues, deals


def branches(venues: list[dict], with_deals) -> list[dict]:
    """The places of one name: those with deals first, the asked town's before another's, then the nearest; two map entries of
    one place are one."""
    asked = ASKED.get()
    town = {h["venue_id"]: h["town"] for h in asked["hits"]}
    away = lambda v: _away(town.get(v["venue_id"]), asked["label"])  # noqa: E731
    out: list = []
    for v in sorted(venues, key=lambda v: (not with_deals.get(v["venue_id"]), bool(away(v)), v.get("distance_m") or 0)):
        if not any(store.haversine_m(v["lat"], v["lon"], o["lat"], o["lon"]) <= AT_M for o in out):
            out.append(v)
    return [{"name": v.get("name"), "addr": ", ".join(filter(None, (str(v.get("addr") or "").split(",")[0], away(v)))) or None,
             "distance_m": int(v.get("distance_m") or 0)} for v in out]


def _away(town: str | None, label: str) -> str | None:
    """The town, when it is another one than the asked."""
    return town if town and places.norm(town) != places.norm(label) else None


def where(focus: dict) -> str:
    """The sentence before an answer: every place of the name, or the town of the one when it is not the asked town."""
    asked, spots = ASKED.get(), focus["places"]
    if len(spots) > 1:
        at = [x["addr"] for x in spots[:3] if x.get("addr")]
        more = " and others" if len(spots) > len(at) else ""
        return f"{len(spots)} places of this name in or near {asked['label']}{f' ({chr(59).join(at)}{more})' if at else ''}. ".replace(";", "; ")
    town = next((_away(h["town"], asked["label"]) for h in asked["hits"] if h["venue_id"] == focus["at"]["venue_id"]), None)
    return f"{focus['name']} is in {town}, not {asked['label']}. " if town else ""
