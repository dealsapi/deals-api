"""Today's 10 on the city and borough pages: up to ten deals that are on that day, one per place, chosen by plain code
from what is stored. No model call, no network.

Which deals qualify and how they compare comes from the ask path's own ranking (atlas/rank.py: profile, trust_kind,
freshness_factor, best_score); nothing is scored here. A page has no asker, so the two factors that need one (distance,
words) are left out. A deal qualifies when it states its days and its terms, is a real saving (rank.REAL_DEAL_VALUE), and
is not an everyday price, a sign-up reward, or good only when something else is true.

Which places: not a nightclub, a strip club, a bowling alley or a golf range that also serves food (not_dining).

Which ten: food first (FOOD_FIRST of the ten), then food with drinks, then drinks, and shown in that order. A place shown in the last
REST_DAYS waits until the others have had a turn, except that FOOD_MIN food deals are always there; then the place shown
longest ago comes first, one deal per area on each pass, best score first. What was shown is kept beside the
built site (<out>.ten.json, like seo.py's state). A date that is already in it keeps its ten, less any deal that is
gone. Fewer than ten qualify: fewer are shown.
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from urllib.parse import quote

SIZE = 10
FOOD_FIRST = 7           # places for food deals before happy hours and drinks get theirs (left-over places go to either)
FOOD = 2                 # `level` of an offer of food alone (geopages.offer_level: 1 food and drinks, 0 drinks)
# Foursquare listing categories of a place people go to for something else, whatever it serves
NOT_DINING = ("Arts and Entertainment > Strip Club", "Arts and Entertainment > Bowling Alley", "Sports and Recreation > Golf")
SAME_PLACE_M = 150
FOOD_MIN = 3             # food deals kept in the ten even when they were shown a few days ago
REST_DAYS = 7
KEEP_DAYS = 120          # days of history kept: past the longest round of any city


def signals(con: sqlite3.Connection, ids: list[str], now: datetime) -> dict[str, float]:
    """{deal_id: score} for the deals that qualify. Reads only."""
    from .atlas import rank, store, tiers
    out: dict = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        qs = ",".join("?" * len(chunk))
        cur = con.execute(f"SELECT * FROM deals WHERE deal_id IN ({qs})", chunk)
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur]
        tags: dict = defaultdict(lambda: defaultdict(list))
        for did, dim, value in con.execute(f"SELECT deal_id, dim, value FROM tags WHERE deal_id IN ({qs})", chunk):
            tags[did][dim].append(value)
        evidence = store.deal_evidence(con, chunk)
        tier = tiers.load(con, chunk) or {}
        for d in rows:
            d["tags"], d["evidence"] = dict(tags.get(d["deal_id"], {})), evidence.get(d["deal_id"], [])
            prof = rank.profile(d)
            if (prof["never"] or prof["signup"] or prof["standing"] or prof["cond"] or not prof["terms"]
                    or prof["value"] < rank.REAL_DEAL_VALUE or rank.days_unstated(d) or rank.menu_price_of(d)
                    or rank.everyday_of(d, prof) or (tier.get(d["deal_id"]) or {}).get("past_dated")):
                continue
            out[d["deal_id"]] = rank.best_score({"value": min(1.0, prof["value"]),
                                                 "trust": rank.TRUST_FACTOR[rank.trust_kind(d)],
                                                 "freshness": rank.freshness_factor(d, now)})
    return out


@lru_cache(maxsize=2)
def _listed(path: str) -> list[tuple]:
    con = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)
    try:
        return [r for r in con.execute("SELECT id, name, lat, lon, cats FROM place WHERE " + " OR ".join(["cats LIKE ?"] * len(NOT_DINING)),
                                       [f'%"{c}%' for c in NOT_DINING])]
    finally:
        con.close()


def not_dining(con: sqlite3.Connection, venue_ids: list[str]) -> set[str]:
    """Venues that are not mainly somewhere to eat or drink, by kind and never by name: a nightclub on the map, a place
    whose Foursquare listing (the local extract, atlas/fsq.py; skipped when there is none) also says strip club, bowling
    or golf, or one whose own offers sell time by the hour or the game."""
    from .atlas import fsq, rank, store, venues
    from .geopages import TIME_SOLD
    release = fsq.latest_local()
    listed = _listed(str(fsq.extract_path(release))) if release else []
    ids, near = {"fsq/" + r[0] for r in listed}, defaultdict(list)
    for r in listed:
        near[store.norm(r[1])].append(r)
    out: set = set()
    for i in range(0, len(venue_ids), 500):
        chunk = venue_ids[i:i + 500]
        qs = ",".join("?" * len(chunk))
        for vid, name, amenity, lat, lon in con.execute(
                f"SELECT venue_id, name, amenity, lat, lon FROM venues WHERE venue_id IN ({qs})", chunk):
            if rank.venue_kind({"amenity": amenity, "name": name}) == "nightclub" or vid in ids or any(
                    venues._dist_m(lat, lon, r[2], r[3]) <= SAME_PLACE_M for r in near.get(store.norm(name), ())):
                out.add(vid)
        out |= {vid for vid, title in con.execute(
            f"SELECT venue_id, title FROM deals WHERE status = 'active' AND venue_id IN ({qs})", chunk) if TIME_SOLD.search(title)}
    return out


def pool(ds: list[dict], score: dict[str, float], level) -> list[dict]:
    """The best qualifying deal of each place (branches of one name count as one), food before drinks. level: deal ->
    FOOD for something to eat, lower for the rest."""
    from .atlas import store
    best: dict = {}
    for d in ds:
        if d["deal_id"] in score:
            k = (level(d), score[d["deal_id"]], d["deal_id"])
            place = store.norm(d["venue_name"])
            if place not in best or k > best[place][0]:
                best[place] = (k, d)
    return [d for _, d in sorted(best.values(), key=lambda x: (-x[0][0], -x[0][1], x[0][2]))]


def _take(cands: list[dict], n: int, area, used: Counter, last: dict) -> list[dict]:
    """n of cands: least recently shown first, and inside one such group one per area on each pass."""
    out: list = []
    groups: dict = defaultdict(list)
    for d in cands:
        groups[last.get(d["venue_id"], "")].append(d)
    for g in sorted(groups):
        left = groups[g]
        while left and len(out) < n:
            low = min(used[area(d)] for d in left)
            d = next(d for d in left if used[area(d)] == low)
            left.remove(d)
            used[area(d)] += 1
            out.append(d)
    return out


def pick(cands: list[dict], today: date, shown: dict[str, list[str]], level, area) -> list[dict]:
    """Up to SIZE of `cands` (pool's rows) for `today`. shown: {iso day: venue ids}; today's entry is written."""
    iso = today.isoformat()
    by_venue = {d["venue_id"]: d for d in cands}
    kept = [by_venue[v] for v in shown.get(iso, []) if v in by_venue]
    if kept:
        return kept
    last: dict = {}
    for day in sorted(k for k in shown if k < iso):
        last.update(dict.fromkeys(shown[day], day))
    since = (today - timedelta(days=REST_DAYS)).isoformat()
    used: Counter = Counter()
    out: list = []

    def take(n: int, ok) -> None:
        out.extend(_take([d for d in cands if d not in out and ok(d)], min(n, SIZE) - len(out), area, used, last))

    def rested(d: dict) -> bool:
        return last.get(d["venue_id"], "") < since
    take(FOOD_FIRST, lambda d: level(d) == FOOD and rested(d))
    take(FOOD_MIN, lambda d: level(d) == FOOD)
    for lv in (1, 0, FOOD):
        take(SIZE, lambda d: level(d) == lv and rested(d))
    take(SIZE, lambda d: True)
    out.sort(key=level, reverse=True)
    shown[iso] = [d["venue_id"] for d in out]
    return out


# ---- what was shown -------------------------------------------------------------------------------------------------

def state_path(out_dir: str) -> str:
    return out_dir.rstrip("/") + ".ten.json"


def load(out_dir: str) -> dict:
    """{page path: {iso day: venue ids}}"""
    try:
        with open(state_path(out_dir)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save(out_dir: str, st: dict, today: date) -> None:
    since = (today - timedelta(days=KEEP_DAYS)).isoformat()
    st = {p: {d: v for d, v in days.items() if d >= since} for p, days in st.items()}
    tmp = state_path(out_dir) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, state_path(out_dir))
