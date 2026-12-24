"""A chain's own list of its branches decides whether the chain's offers reach a venue (2026-12-22).

Tagged venues with no branch behind them were served the chain's offers: 17 of 36 read had closed. Some 33 chains publish
every branch's address in their sitemap (data/seed/chain_lists.json: the sitemap or its index, robots.txt permitting).
read_due reads a list about monthly; judge compares it with our venues and marks those that are not on it (venue_facts
field 'chain_list', value 'absent'); chain_offers.ghost_branches keeps the chain's offers from them. The place and its own
deals stay.

A venue is marked only if its house number is on no listed branch of its state, its own page is not on the list and does
not name the place without a number (an airport), no listed branch is known within AT_M of its point, and no listed branch
we cannot place shares its street nearby. Everything else is as before. A list says nothing (its chain has no marks) while it is cut or unreadable at its first read, shorter than
MIN_SHARE of our own branches, older than STALE_D, or has just lost more than a fifth (held until a second read agrees).
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import store

SEED = Path(__file__).resolve().parents[2] / "data" / "seed" / "chain_lists.json"
FIELD, LAYER = "chain_list", "chainlist"
REREAD_D, STALE_D = 30, 60
MIN_SHARE = 0.8                 # of our venues of the chain: a shorter list is not the whole list
KEEP_SHARE = 0.8                # of the list's last length: a list that lost more is held for a second read
AT_M, NEAR_DEG = 300, 0.2
GAP_S = 2.0
MAX_FILES = 40
_STATES = dict(zip(
    "alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois indiana "
    "iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska "
    "nevada new-hampshire new-jersey new-mexico new-york north-carolina north-dakota ohio oklahoma oregon pennsylvania "
    "rhode-island south-carolina south-dakota tennessee texas utah vermont virginia washington west-virginia wisconsin "
    "wyoming district-of-columbia".split(),
    "al ak az ar ca co ct de fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm ny nc nd oh ok or pa ri sc "
    "sd tn tx ut vt va wa wv wi wy dc".split()))
_CODES = set(_STATES.values())
_SAME = {"first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5"}
_WEAK = set("street st avenue ave road rd boulevard blvd drive dr lane ln highway hwy parkway pkwy north n south s east e west "
            "w ne nw se sw place pl court ct the us route rte state sr interstate i unit ste suite space spc plz plaza ctr "
            "center way ter cir fwy expy old new of at and saint th nd rd".split())


@lru_cache(maxsize=1)
def seeds() -> dict[str, str]:
    return json.loads(SEED.read_text())


def words(s: str | None) -> set[str]:
    """What tells one street from another: "N Alexander Dr" -> {alexander}."""
    got = (_SAME.get(w, w) for w in re.findall(r"[a-z]+|\d+", (s or "").lower().replace("'", "")))
    return {w for w in got if w not in _WEAK}


def _in_state(url: str | None) -> tuple[str, list[str]] | None:
    """(state, the path after it) of a page under a state's name, or None."""
    try:
        parts = [x for x in unquote(urlparse((url or "").lower()).path).replace(".html", "").split("/") if x]
    except ValueError:
        return None
    for i, x in enumerate(parts[:-1]):
        st = _STATES.get(x) or (x if x in _CODES else None)
        if st:
            return st, parts[i + 1:]
    return None


def entry(url: str | None, inner: bool = False) -> tuple[str, str, str, str] | None:
    """(state, town, house number, street) a branch page's address spells out, or None. inner: also "n-2114-pines-rd"; for a
    list's own entries only (a venue whose page reads so is left alone)."""
    st, rest = _in_state(url) or (None, [])
    for q in rest:
        m = re.match((r"(?:.*?-)??" if inner else "") + r"(\d+)[a-z]?-(.+)$", q)
        if m:
            return st, next((c for c in rest if c != q and not c.isdigit()), ""), m.group(1), m.group(2)
    return None


# ------------------------------------------------------------------------------------------------- reading a list
async def _read(get, root: str) -> tuple[set, str | None]:
    """(entries, None), or (set(), why) when any file of the list could not be read whole."""
    todo, seen, out = [root], set(), set()
    while todo:
        u = todo.pop(0)
        if u in seen:
            continue
        if len(seen) >= MAX_FILES:
            return set(), "too many files"
        if seen:
            await asyncio.sleep(GAP_S)
        seen.add(u)
        p = await get(u, time.monotonic() + 60)
        text = re.sub(r"(\s*<!--.*?-->)+\s*$", "", p.text or "", flags=re.S).strip()
        if u.endswith("/robots.txt") and not p.error:           # (Subway names the parts of its list only there)
            todo += re.findall(r"(?im)^sitemap:\s*(\S+)", text)
            continue
        if p.error or not text.endswith(("</urlset>", "</sitemapindex>")):
            return set(), f"{u}: {p.error or 'cut'}"[:200]
        # (escaped in the file: Wendy's "d&#39;iberville")
        locs = [html.unescape(x) for x in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)", text)]
        if text.endswith("</sitemapindex>"):
            todo += locs
        else:
            out |= {entry(x, inner=True) for x in locs} - {None}
    return out, None if out else "no branch addresses"


def _keep(con, bk: str, got: set, now: str) -> str:
    """Store a list read whole: 'ok', or 'held' when it lost more than a fifth since the last read. What came and went goes
    into place_change; a branch has left the list only when a second read misses it too. That is not "closed"."""
    old = con.execute("SELECT n, held, entries, missing FROM chain_list WHERE brand_key=?", (bk,)).fetchone()
    held = int(bool(old) and len(got) < KEEP_SHARE * old[0])      # (a held list's own length is what the second must match)
    was, gone = ({tuple(e) for e in json.loads(x or "[]")} for x in (old[2:] if old else ("", "")))
    # the same state, town and house number under another street spelling is the same branch
    new = got - was - gone
    respelled = {e for e in (was | gone) - got if e[:3] in {x[:3] for x in new}}
    new = {e for e in new if e[:3] not in {x[:3] for x in respelled}}
    was, gone = was - respelled, gone - respelled
    left, missing = set() if held else gone - got, was - got
    if not was or min(len(new), len(missing)) > (1 - KEEP_SHARE) * len(was):       # the first read, or the chain spells its pages anew
        new, left, gone, missing = set(), set(), set(), set()
    for e in sorted(new | left):
        store.place_change(con, bk, "branch", e if e in left else None, None if e in left else e, seeds()[bk], now)
    con.execute("INSERT OR REPLACE INTO chain_list (brand_key, n, held, entries, read_at, tried_at, missing) VALUES (?,?,?,?,?,?,?)",
                (bk, len(got), held, json.dumps(sorted(got)), now, now, json.dumps(sorted((missing | gone) - got - left))))
    return "held" if held else "ok"


def load(con, path) -> dict[str, str]:
    """Store lists read before, {chain: {read_at, entries}}, under the time they were read. A newer stored read stays."""
    at, res = dict(con.execute("SELECT brand_key, read_at FROM chain_list").fetchall()), {}
    for bk, x in json.loads(Path(path).read_text()).items():
        res[bk] = "not on the seed" if bk not in seeds() else "a newer read is stored" if at.get(bk, "") >= x["read_at"] \
            else _keep(con, bk, {tuple(e) for e in x["entries"]}, x["read_at"])
    return res


def due(con, now: datetime | None = None) -> list[str]:
    """The seed chains whose list is unread, held or REREAD_D old, longest untried first (one that fails waits its turn)."""
    cut = ((now or datetime.now(timezone.utc)) - timedelta(days=REREAD_D)).isoformat()
    at = {r[0]: ("" if r[1] else r[2], r[3]) for r in con.execute("SELECT brand_key, held, read_at, tried_at FROM chain_list")}
    return sorted((k for k in seeds() if at.get(k, ("",))[0] < cut), key=lambda k: (at.get(k, ("", ""))[1], k))


def read_due(con, limit: int = 3) -> dict[str, str]:
    """{chain: 'ok' | 'held' | why not} for the next `limit` lists that are due. One request at a time, GAP_S apart."""
    from .. import livefetch as lf
    from . import verify
    res = {}

    async def go():
        async with lf.client() as client:
            async def get(url, deadline):
                return await verify._get(client, lf, url, deadline, max_bytes=lf.SITEMAP_BYTES, req_timeout_s=30.0, cache=False,
                                         robots_timeout_s=10.0)
            for bk in due(con)[:limit]:
                got, why = await _read(get, seeds()[bk])
                now = store.now_iso()
                res[bk] = why or _keep(con, bk, got, now)
                if why:
                    con.execute("INSERT INTO chain_list (brand_key, n, entries, read_at, tried_at) VALUES (?, 0, '[]', '', ?) ON CONFLICT(brand_key) DO UPDATE SET "
                                "tried_at=excluded.tried_at", (bk, now))
                con.commit()
                await asyncio.sleep(GAP_S)
    lf.run(go())
    return res


# ------------------------------------------------------------------------------------------------- judging our venues
def _median(pts: list) -> tuple[float, float]:
    return sorted(a for a, _ in pts)[len(pts) // 2], sorted(b for _, b in pts)[len(pts) // 2]


def absent(con, now: datetime | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """({venue_id: chain} not on their chain's list, {chain: why its list says nothing})."""
    from . import chain_offers, chain_regions
    cut = ((now or datetime.now(timezone.utc)) - timedelta(days=STALE_D)).isoformat()
    lists, silent = {}, {}
    for bk, held, entries, at in con.execute("SELECT brand_key, held, entries, read_at FROM chain_list").fetchall():
        if held or at < cut:
            silent[bk] = "held" if held else "stale"
        elif bk in seeds():
            lists[bk] = {tuple(e) for e in json.loads(entries)}
    ours = defaultdict(list)
    for r in con.execute("SELECT venue_id, name, brand_key, addr, website, lat, lon FROM venues WHERE brand_key != ''"):
        v = dict(r)
        bk = chain_offers.is_branch(v)
        if bk in lists:
            v["st"] = (chain_regions.state_at(v["lat"], v["lon"]) or "").lower()
            if v["st"]:
                ours[bk].append(v)
    placed, towns, left = {}, defaultdict(list), []
    for bk, vs in ours.items():
        if len(lists[bk]) < MIN_SHARE * len(vs):
            silent[bk] = f"short: {len(lists[bk])} listed, {len(vs)} on our map"
            continue
        by = defaultdict(list)
        for e in lists[bk]:
            by[e[0], e[2]].append(e)
        for v in vs:
            m = re.match(r"\s*(\d+)[a-z]?(?:\s*-\s*\d+)?\s+(.+)", (v["addr"] or "").split(",")[0], re.I)
            same = by.get((v["st"], m.group(1)), []) if m else []
            street = words(m.group(2)) if m else set()
            hit = [e for e in same if words(e[3]) & street]
            if len(hit) == 1:
                placed.setdefault((bk, hit[0]), []).append((v["lat"], v["lon"]))
                towns[hit[0][:2]].append((v["lat"], v["lon"]))
            own = entry(v["website"])
            if m and street and not same and own not in lists[bk] and (own or not _in_state(v["website"])):
                left.append((bk, v, street))
    centre = {t: _median(p) for t, p in towns.items()}
    grid = defaultdict(list)
    for bk in {b for b, _, _ in left}:
        for e in lists[bk]:
            known = (bk, e) in placed
            p = _median(placed[bk, e]) if known else centre.get(e[:2])
            if p:
                grid[bk, int(p[0] / NEAR_DEG), int(p[1] / NEAR_DEG)].append((e, p, known))
    out = {}
    for bk, v, street in left:
        a, b = int(v["lat"] / NEAR_DEG), int(v["lon"] / NEAR_DEG)
        near = [x for i in (-1, 0, 1) for j in (-1, 0, 1) for x in grid.get((bk, a + i, b + j), ())]
        if not any(store.haversine_m(v["lat"], v["lon"], *p) <= AT_M if known else words(e[3]) & street for e, p, known in near):
            out[v["venue_id"]] = bk
    return out, silent


def judge(con, dry_run: bool = False) -> dict:
    """Mark the venues that are not on their chain's list, and take back every mark that no longer holds. Caller commits."""
    got, silent = absent(con)
    have = {r[0] for r in con.execute("SELECT venue_id FROM venue_facts WHERE field=? AND layer=?", (FIELD, LAYER))}
    if not dry_run:
        now = store.now_iso()
        con.executemany("DELETE FROM venue_facts WHERE venue_id=? AND field=? AND layer=?", [(i, FIELD, LAYER) for i in have - set(got)])
        con.executemany("INSERT INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                        [(i, FIELD, "absent", LAYER, None, seeds()[got[i]], now) for i in set(got) - have])
    return {"absent": len(got), "new": len(set(got) - have), "taken_back": len(have - set(got)), "silent": silent}


def marks(con) -> dict[str, str]:
    """{venue_id: the list it is not on}: read by chain_offers.ghost_branches."""
    return dict(con.execute("SELECT venue_id, ref FROM venue_facts WHERE field=? AND layer=?", (FIELD, LAYER)).fetchall())


def add_parser(sub) -> None:
    x = sub.add_parser("chain-lists", help="(2026-12-22, atlas/chain_lists.py) read the chains' own branch lists that are due "
                                           "and mark the venues not on them: no chain offers there (no LLM)")
    x.add_argument("--limit", type=int, default=3, help="lists to read (0: only judge)")
    x.add_argument("--load", default=None, help="store the lists of this JSON file (read before) instead of reading any")
    x.add_argument("--dry-run", action="store_true", help="read nothing, write nothing: count what the stored lists would mark")


def cli(a) -> int:
    con = store.connect()
    read = {} if a.dry_run else load(con, a.load) if a.load else read_due(con, a.limit) if a.limit else {}
    out = judge(con, a.dry_run)
    con.commit()
    print(json.dumps({"read": read, **out}))
    return 0
