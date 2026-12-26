"""The rescreen of no-offer sites (2026-11-26; docs/DECISIONS.md "Rescreen of no-offer sites").

`jobs onboard` reads every independent venue website of a city once (atlas/screen.py). The ~4,100 sites that showed
offer words are kept by the morning refresh; the ~15,200 that showed none (page_watch outcome `screened_none`, error
`no_offers`) were never read again, so a venue that starts a happy hour was never noticed, and the "other sites" half
of the freshness label (`coverage.freshness`, review of #74) turns `stale` about 35 days after each onboarding.

Here, each run re-reads a slice of those sites, oldest screen first, so each is screened about every PERIOD days
(`ATLAS_RESCREEN_DAYS`, 30): at today's size about 500 sites a run. Per site, deterministic screens first:

1. **Pre-check**: the home page once, through `watch.fetch` -> `verify._get` (the one fetch path: honest User-Agent,
   robots.txt on every hop, per-host pace and Crawl-delay, the shared /24's slot, the refusal ladder), conditional
   with the ETag / Last-Modified saved by the last rescreen. A host resting or marked do-not-ask is never asked and the
   site is not counted as screened (`watch.rest_skip`, checked when the slice is picked and again by the fetch).
2. **Unchanged** (304, or the same normalised text hash as the screen's) and no new sign below -> screened: no
   further read, no model call. Changed text with no offer-like sign -> screened too (the new hash is kept).
3. **Escalate** to the onboarding screen for that one site (`discover.read_venue_sites`, deep, the home page handed
   over so it is not fetched twice) only when the home page now states an offer (`discover.deal_signal`), a changed
   part of it is an offer block (`refresh.noise_filter`, the refresh's own test), it links a happy-hour / specials
   page (link tier 3) not seen at the last rescreen, it forwards to another site, it looks parked / closed / blank, or
   it could not be read (the screen tries the other addresses and says dead / failed); and every FULL_EVERY-th
   rescreen of a site (`ATLAS_RESCREEN_FULL_EVERY`, 3: a page linked from the home page may change while the home page
   does not). The screen's verdict is written as onboarding writes it (`screen.reason_of`, `screen._write`): offers ->
   its pages are watched daily by the refresh; offer words but nothing stored -> the held weekly check; refused /
   robots / dead / parked / not the venue's own site -> out of the pool. Extraction, ingest and tiering are the
   screen's (ingest checks of #66-#72 apply), under this run's `ATLAS_RESCREEN_USD` and upkeep's daily ceiling.

Bookkeeping: page_watch.checked_at of the site's row is the last screen (what `coverage.freshness` reads); it moves
only when a screen ends in a verdict. Table rescreen_site keeps per site the rescreens done (`cycles`), consecutive
failures (`fails`: the second ends as `failed`, out of the pool, as in onboarding), the last try and its result, and
the tier-3 links seen. A run that stops (wall, request cap, crash) leaves the sites it did not reach oldest, so the
next run takes them first; a site tried in the last RETRY_GAP_H is not tried again in that time.

Bounds per run: sites (auto PERIOD share, at most SITES_MAX), requests (`ATLAS_RESCREEN_MAX_REQUESTS`, at most
REQUESTS_HARD, counted from livefetch.STATS: pages and robots.txt alike), wall (`ATLAS_RESCREEN_WALL_S`, at most
WALL_HARD), per /24 requests (NET_CAP, counted together with the refresh's own per-/24 count when inside it, the
screen's requests included: review of #75). The screen's chunks are sized by their worst case (EST_SWEEP_MAX a site)
so the request cap holds when escalations fan out. Off unless `ATLAS_RESCREEN=1` (inside `jobs refresh`); `jobs
rescreen` runs it by hand.
"""
from __future__ import annotations

import json
import re
import math
import os
import time
from datetime import datetime, timedelta, timezone

from .. import llm
from . import modelpool, store, watch

POOL_ERROR = "no_offers"        # the screen verdict this rescreens (no_offer_stored has the refresh's held check)
# (2026-11-27, docs/DECISIONS.md "Pacing limits removed") the run-level caps were self-imposed pacing: 1,500 sites,
# 4,000 (hard 8,000) requests in all, 1,800 s (hard 3,600) and $0.50 a run. None by default now; each stays settable by
# hand (ATLAS_RESCREEN_SITES / _MAX_REQUESTS / _WALL_S / _USD, or the command's flags). What protects the sites is
# unchanged: each site at most once per ATLAS_RESCREEN_DAYS (the slice is the pool's share of the period, plus the
# catch-up of sites past it) and never within MIN_AGE_D of its last screen, HOST_PER_RUN sites of one host a run,
# NET_CAP requests per shared /24, robots.txt, per-host pacing and the refusal ladder.
SITES_MAX = float("inf")
REQUESTS_HARD = float("inf")
WALL_HARD = float("inf")
RETRY_GAP_H = 20.0              # a site tried (and not screened) is not tried again sooner
MAX_FAILS = 2                   # failed reads in a row before the site is recorded `failed` (onboarding's two passes)
SLICE = 40                      # home pages fetched together
NET_CAP = 300                   # pre-check requests per shared /24 per run (one in five sites is on Squarespace's)
# (2026-12-10, docs/DECISIONS.md "Limits lifted for recall", docs/LIMITS.md L2) per-network caps from the tolerance
# ramp (ops/net_ramp.py): the page volume each busy /24 answered after that day's refresh with no throttle, 5xx,
# refusal or latency signal, rounded down to 50 (the five below it ran out of due pages, not out of tolerance).
# 198.49.23.0/24 throttled at 1,200 (600 kept); 198.185.159.0/24 throttled at 300 and keeps NET_CAP; untested
# networks keep NET_CAP. Same pace (NET_PACE_S, livefetch slots); the run reads more of a network's sites, not faster
# (2026-12-11, "robots.txt spaced like pages") the rescreen spaces every start (NET_PACE_S 1 s, robots.txt included)
# since 12-07; the robots-spaced ramp answered 1,082 / 1,192 more pages on the two Squarespace /24s with no signal
NET_CAPS: dict[str, int] = {"198.185.159.0/24": 1050, "198.49.23.0/24": 1150, "146.75.93.0/24": 650,
                            "172.66.3.0/24": 550, "162.159.143.0/24": 500, "141.193.213.0/24": 400, "23.227.38.0/24": 350}
MIN_AGE_D = 7.0                 # a site screened more recently than this is never rescreened
NEED_HORIZON_D = 14             # days ahead the catch-up looks (need)
HOST_PER_RUN = 3                # sites of one host a run (a group's location pages; livefetch paces them anyway)
CITY_SHARE = 0.5                # no city takes more than this share of a run while another city has sites due
DUE_AHEAD_H = 26                # (review of #75) a site whose deadline falls within this is taken before any city share
EST_PRECHECK = 3                # requests budgeted per pre-check (robots.txt, the page, a redirect)
EST_SWEEP = 10                  # ... per escalated site (onboarding: 83,243 requests for 10,726 sites, 7.8 a site)
# (review of #75) the worst case of one escalated site, which sizes the screen's chunks against the request cap: the
# home page and up to 3 other addresses, 2 sitemap files, up to 5 + 3 deep pages and an hours page (discover.
# _sweep_site: 15 pages), robots.txt of each host and a redirect hop on some. A site past it is possible (many hops)
# but bounded by the screen's 24 s per site; the request cap is then passed by at most that excess, never by a chunk
# (2026-12-06) plus discover.SWEEP_BRANCH_EXTRA (6) own pages of the branches sharing the site; a host with a
# Crawl-delay has up to discover.SWEEP_SLOW_S (120 s then), at its own delay per request (12 requests at 10 s)
# (2026-12-10, L3) +3: discover.SWEEP_SUBPAGES_OFFER 5 -> 8; the slow-host deadline is now discover.SWEEP_SLOW_S (180 s)
EST_SWEEP_MAX = 34
NO_ANSWER_MIN = 8               # a slice where at least this many requests went out ...
NO_ANSWER_SHARE = 0.8           # ... and this share got no HTTP answer at all, on this share of its networks, ...
OUTAGE_NETS_MIN = 3             # ... spread over at least this many shared networks (/24s), and the canary reaches
#                                 none of them either, stops the run (our network is out). (2026-12-06, board #273:
#                                 a slice of 37 Squarespace sites on two /24s tripped the old site-count test twice)
NET_MUTE_MIN = 3                # sites of one shared network with no answer in a slice, none of its sites answering:
#                                 that network is set aside for the rest of the run (its sites deferred, not judged)
CANARY_HOSTS = 3                # quiet hosts (distinct networks) the canary tries: a TCP connect to 443, no request
CANARY_TIMEOUT_S = 4.0
# (2026-12-07, docs/DECISIONS.md "Rescreen shares a capped network fairly") sites of one shared network in one slice of
# SLICE: at most this many, so their pre-checks fit the page budget at the network's pace (watch.NET_GAP_S 0.5 s,
# PAGE_BUDGET_S 20 s: 10 sites x EST_PRECHECK = 30 requests = 15 s). A slice of 30 Squarespace sites left 484 of them
# 'shared network busy' on 12-07 (our own queue ran past the budget; nothing asked). Pace unchanged; only the order
SLICE_NET = 10
RESERVE_SHARE = 1.0             # (fixes4) extra sites planned past the run's n, read only in place of a resting network's
NET_PRECHECK = 1                # what a pre-check counts against its network's NET_CAP (watch.fetch: one per page asked)
NET_LOOKUP_BATCH = 256          # hosts resolved together while the slice is planned (a name lookup, no request)
ESC_RESERVE = 0.25             # share of the request cap kept for escalations when pre-checks stop
ESC_CHUNK = 30                  # sites per screen call (one area label)
OVERDUE_EXTRA_D = 5             # past PERIOD + this: overdue (the freshness label's 35 days)
READ_VERDICTS = (POOL_ERROR, "offers", "no_offer_stored")    # a screen that read the site (coverage counts it)
KEY = "screen:rescreen"         # the screen's job key (deals' found_by) for rows this finds
LEDGER = "rescreen"             # upkeep ledger key


def _env(name: str, default: float) -> float:
    try:
        v = os.environ.get(name, "").strip()
        return float(v) if v else default
    except ValueError:
        return default


def enabled() -> bool:
    """The switch for the step inside `jobs refresh` (default off: the first live run is a hand-watched step)."""
    return os.environ.get("ATLAS_RESCREEN", "0").strip() == "1"


def settings() -> dict:
    period = max(1.0, _env("ATLAS_RESCREEN_DAYS", 30))
    return {"period_d": period,
            "sites": int(max(0, _env("ATLAS_RESCREEN_SITES", 0))),              # 0: pool / period
            "max_requests": min(REQUESTS_HARD, max(0, _env("ATLAS_RESCREEN_MAX_REQUESTS", float("inf")))),
            "wall_s": min(WALL_HARD, max(0.0, _env("ATLAS_RESCREEN_WALL_S", float("inf")))),
            "usd": max(0.0, _env("ATLAS_RESCREEN_USD", float("inf"))),
            "full_every": int(max(0, _env("ATLAS_RESCREEN_FULL_EVERY", 3)))}


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def pool_count(con) -> int:
    return con.execute("SELECT COUNT(*) FROM page_watch WHERE scope='venue' AND outcome='screened_none' AND error=? "
                       "AND owner IS NOT NULL", (POOL_ERROR,)).fetchone()[0]


def need(con, now: datetime | None = None, cfg: dict | None = None) -> int:
    """Sites a run must take so that none passes its deadline (its screen plus the period) when the runs keep this
    pace: the largest (sites whose deadline falls within h days, overdue ones included) / h over the next
    NEED_HORIZON_D days. Screens come in clumps (a city is onboarded in one night: 5,201 on 11-25), so the pool's
    even share alone, started late, leaves the end of a clump overdue (simulated: 1,644 overdue on 12-31)."""
    cfg = cfg or settings()
    now = now or datetime.now(timezone.utc)
    cuts = [_iso(now + timedelta(days=h) - timedelta(days=cfg["period_d"])) for h in range(1, NEED_HORIZON_D + 1)]
    row = con.execute("SELECT " + ", ".join("SUM(checked_at <= ?)" for _ in cuts) +
                      " FROM page_watch WHERE scope='venue' AND outcome='screened_none' AND error=? AND owner IS NOT "
                      "NULL", (*cuts, POOL_ERROR)).fetchone()
    return max([math.ceil(int(n or 0) / h) for h, n in enumerate(row, 1)] or [0])


def quota(con, sites: int | None = None, cfg: dict | None = None, now: datetime | None = None) -> int:
    """Sites this run: the operator's number, else the setting, else the pool's even share of one day of the period
    or, when more is coming due, what keeps every site inside its deadline (need); at most SITES_MAX."""
    cfg = cfg or settings()
    if sites is not None and sites > 0:
        n = sites
    elif cfg["sites"]:
        n = cfg["sites"]
    else:
        n = max(math.ceil(pool_count(con) / cfg["period_d"]), need(con, now, cfg))
    return int(max(0, min(SITES_MAX, n)))   # SITES_MAX: none by default


def _host(url: str) -> str:
    from . import verify
    return (verify.host_of(url) or "").lower().removeprefix("www.")


def _city_of_tiles(con) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for r in con.execute("SELECT name, tiles FROM onboarded_area ORDER BY last_run_at"):
            for t in json.loads(r["tiles"] or "[]"):
                out[t] = r["name"]
    except Exception:  # noqa: BLE001 - an older store: no city spread
        pass
    return out


def candidates(con, now: datetime | None = None, cfg: dict | None = None) -> list[dict]:
    """Every no-offer site old enough to rescreen (screened at least MIN_AGE_D days ago, or half a period when that is
    shorter), oldest screen first, with its owner's place and city; sites tried in the last RETRY_GAP_H are left out.
    The runs take the oldest at a steady pace, so each site comes round again after about pool / pace days."""
    from . import venues
    cfg = cfg or settings()
    now = now or datetime.now(timezone.utc)
    min_age = _iso(now - timedelta(days=min(MIN_AGE_D, cfg["period_d"] / 2)))
    retry = _iso(now - timedelta(hours=RETRY_GAP_H))
    tiles = _city_of_tiles(con)
    out = []
    for r in con.execute(
            "SELECT p.url, p.owner, p.checked_at, p.error, v.lat, v.lon, v.website, r.cycles, r.fails FROM page_watch p "
            "LEFT JOIN venues v ON v.venue_id=p.owner LEFT JOIN rescreen_site r ON r.url=p.url "
            "WHERE p.scope='venue' AND p.outcome='screened_none' AND p.error IN (?, 'robots') AND p.owner IS NOT NULL "
            "AND p.checked_at IS NOT NULL AND p.checked_at <= ? AND (r.last_try_at IS NULL OR r.last_try_at <= ?) "
            "ORDER BY p.checked_at, p.url", (POOL_ERROR, min_age, retry)):
        d = dict(r)
        if d.get("error", POOL_ERROR) == "robots" and not _reopenable(d["url"]):
            continue
        d["city"] = tiles.get(venues.tile_of(d["lat"], d["lon"])) if d.get("lat") is not None else None
        out.append(d)
    return out


def _reopenable(url: str) -> bool:
    """(2026-12-11, docs/CRAWL-RULES.md rule 4) A site that left the pool for robots.txt comes back when the robots.txt
    exception may cover its page (a venue's own home / menu / specials / events page, not a platform, not opted out,
    the crawl log on); its robots.txt decides again at the read (a group naming us still refuses it)."""
    from .. import crawl_rules
    from .. import livefetch as lf
    return crawl_rules.override_on() and bool(crawl_rules.log_path()) and not lf.blocked(url) and crawl_rules.override_page(url) and \
        not crawl_rules.third_party(url)


def expects_sweep(c: dict, cfg: dict) -> bool:
    """A site whose pre-check will send it to the screen whatever its home page says: its full cycle (every
    full_every-th rescreen; every one with ATLAS_RESCREEN_FULL_EVERY=1, as the 12-05 re-sweep and the 12-07 runs)."""
    fe = int(cfg.get("full_every") or 0)
    return bool(fe) and int(c.get("cycles") or 0) % fe == fe - 1


def site_cost(c: dict, cfg: dict) -> int:
    """Requests one site is planned at on its shared network's count: the pre-check's (NET_PRECHECK, as watch.fetch
    counts it), plus the screen's (EST_SWEEP, the room _sweep asks for) when expects_sweep."""
    return NET_PRECHECK + (EST_SWEEP if expects_sweep(c, cfg) else 0)


def pick(con, n: int, skip, now: datetime | None = None, cfg: dict | None = None, net_of=None,
         room=None) -> tuple[list[dict], dict]:
    """This run's slice: oldest screen first, at most HOST_PER_RUN sites per host, no city above CITY_SHARE of the
    slice while another city has sites waiting (a second pass fills the slice from any city), resting / do-not-ask
    hosts left out (not counted as screened). (review of #75) First, before any city share, every site whose deadline
    (its screen plus the period) comes before the next run (DUE_AHEAD_H): the share used to fill the slice with other
    cities' sites not yet due while a clump of one city passed its deadline (simulated on the live copy: 544 Los
    Angeles sites rescreened up to 2.4 days late on 12-25 / 12-26).

    (2026-12-07, docs/DECISIONS.md "Rescreen shares a capped network fairly") net_of(url) -> the url's shared network
    (/24) and room(net) -> requests that network has left in this run (NET_CAP, less what the refresh and this run
    already sent): a network's sites are taken oldest first only while their planned requests (site_cost) fit its
    room, ESC_RESERVE of it kept for unforeseen screens; the rest are not picked (untouched, so still the oldest: the next run takes them first) and the slice fills
    from other networks. Before, the slice took sites whatever their network, the capped ones were pre-checked and then
    found no room for the screen (deferred:net_cap), and the next run pre-checked the same oldest sites again: 3,106
    of 3,188 sites past their week (mostly Squarespace's /24s) went round that way on 12-05 and 12-07. Without net_of
    (a dry run: no name lookups) the slice is planned as before."""
    cfg = cfg or settings()
    now = now or datetime.now(timezone.utc)
    cands = candidates(con, now, cfg)
    counts = {"eligible": len(cands), "skipped_resting": 0, "same_host_later": 0, "net_later": 0}
    spent: dict = {}                # planned requests per network
    net_later: set[str] = set()
    cities = {c["city"] for c in cands}
    cap = n if len(cities) <= 1 else max(1, math.ceil(n * CITY_SHARE))
    due_cut = _iso(now + timedelta(hours=DUE_AHEAD_H) - timedelta(days=cfg["period_d"]))
    picked: list[dict] = []
    hosts: dict[str, int] = {}
    taken: set[str] = set()
    resting: set[str] = set()
    later: set[str] = set()
    for stage in ("due", "capped", "any"):
        per_city: dict = {}
        for p in picked:
            per_city[p["city"]] = per_city.get(p["city"], 0) + 1
        for c in cands:
            if len(picked) >= n or (stage == "due" and c["checked_at"] > due_cut):
                break                       # (cands are oldest first: past the cut, none is due)
            if c["url"] in taken or c["url"] in resting:
                continue
            why = skip(c["url"]) if skip else None
            if why:
                resting.add(c["url"])
                continue
            h = _host(c["url"])
            if hosts.get(h, 0) >= HOST_PER_RUN:
                later.add(c["url"])
                continue
            if stage == "capped" and per_city.get(c["city"], 0) >= cap:
                continue
            k = net_of(c["url"]) if net_of else None
            if k is not None and room is not None:
                cost, r = site_cost(c, cfg), room(k)
                # a site planned for its pre-check only leaves ESC_RESERVE of the room for the screens of the sites
                # whose home page turns out to need one (taken oldest first by _sweep; any left over wait, deferred,
                # for the next run); a full-cycle site brings its screen's room with it
                if spent.get(k, 0) + cost + (0 if expects_sweep(c, cfg) else math.floor(ESC_RESERVE * r)) > r:
                    net_later.add(c["url"])
                    continue
                spent[k] = spent.get(k, 0) + cost
            net_later.discard(c["url"])
            picked.append(c)
            taken.add(c["url"])
            hosts[h] = hosts.get(h, 0) + 1
            per_city[c["city"]] = per_city.get(c["city"], 0) + 1
        if len(picked) >= n:
            break
    counts["skipped_resting"] = len(resting)
    counts["same_host_later"] = len(later)
    counts["net_later"] = len(net_later - taken)
    counts["due_now"] = sum(1 for c in cands if c["checked_at"] <= due_cut)
    counts["net_planned"] = {k: v for k, v in sorted(spent.items(), key=lambda kv: -kv[1])[:5]}
    return picked, counts


def slices(picked: list[dict], net_of=None) -> list[list[dict]]:
    """The run's slices of at most SLICE sites, oldest first, no more than SLICE_NET of one shared network in a slice
    (round robin over the networks: a network's later sites wait for a later slice of the same run, not for a later
    run). Without net_of: plain runs of SLICE."""
    if not net_of:
        return [picked[i:i + SLICE] for i in range(0, len(picked), SLICE)]
    left = list(picked)
    out: list[list[dict]] = []
    while left:
        part: list[dict] = []
        per: dict = {}
        rest: list[dict] = []
        for c in left:
            k = net_of(c["url"])
            if len(part) < SLICE and (k is None or per.get(k, 0) < SLICE_NET):
                part.append(c)
                if k is not None:
                    per[k] = per.get(k, 0) + 1
            else:
                rest.append(c)
        out.append(part)
        left = rest
    return out


class _NetLookup:
    """net_of for pick / slices: the shared network livefetch resolves for a url's host (lf._net_key: a name lookup,
    no request to the site; cached NET_KEY_TTL_S), looked up NET_LOOKUP_BATCH hosts at a time, in the candidates'
    order, the first time one of them is asked. A failed lookup: None (that site is planned without a network, as
    before; its pre-check's own per-/24 count still holds)."""

    def __init__(self, urls: list[str]):
        self.urls, self.at, self.keys = urls, 0, {}

    def _batch(self) -> None:
        import asyncio
        from .. import livefetch as lf
        hosts = list(dict.fromkeys(lf.host_of(u) for u in self.urls[self.at:self.at + NET_LOOKUP_BATCH]))
        self.at += NET_LOOKUP_BATCH

        async def go():
            sem = asyncio.Semaphore(32)

            async def one(h):
                async with sem:
                    return h, await lf._net_key(h)
            return dict(await asyncio.gather(*(one(h) for h in hosts)))
        try:
            self.keys.update({h: None if k == lf.UNKNOWN_NET else k for h, k in lf.run(go()).items()})
        except Exception:  # noqa: BLE001 - no lookup: planned without networks
            self.keys.update({h: None for h in hosts})
        # (review) a failed lookup is cached as None for NET_KEY_TTL_S, and watch.fetch gives a None network no
        # per-/24 cap, pace or slot: forget it, so the pre-check looks the host up again
        for h in hosts:
            hit = lf._NET_OF.get(h)
            if hit is not None and hit[1] is None:
                lf._NET_OF.pop(h, None)

    def __call__(self, url: str):
        from .. import livefetch as lf
        h = lf.host_of(url)
        while h not in self.keys and self.at < len(self.urls):
            self._batch()
        if h not in self.keys:
            self.keys[h] = _net_of(url)
        return self.keys[h]


def _dry_skip(url: str) -> str | None:
    """skip() for a dry run: the refusal ladder's file and do-not-ask marks only (no DB write; rest_skip syncs)."""
    from .. import livefetch as lf
    dna = lf.do_not_ask(url)
    if dna:
        return "do not ask"
    r = lf.resting(url)
    return f"resting: {r[1]}" if r else None


# ------------------------------------------------------------------------------------------------ the pre-check
def tier3_links(raw: str, base: str) -> list[str]:
    """The happy-hour / specials / deals pages and PDFs (link tier 3) the page links, as the screen's link reader
    finds them (discover.deal_links)."""
    from . import discover
    try:
        links, files = discover.deal_links(raw or "", base, None, scored=True)
    except Exception:  # noqa: BLE001
        return []
    return sorted({u for t, u in list(links) + list(files) if t >= 3})[:30]


def assess(prev: dict, rs: dict | None, g: dict, full: bool) -> dict:
    """What one pre-check read says (pure but for the page parsing). Returns {kind, state, why, t3} with kind:
    capped / deferred (not sent or not ours to judge: untouched), resting (skipped: not screened), refused / robots /
    not_own_site (out of the pool, as onboarding records them), screened (unchanged or no offer-like sign), escalate
    (the onboarding screen reads the site; why: the signs)."""
    from .. import livefetch as lf
    from . import discover, layers, refresh, verify
    url = prev["url"]
    st = int(g.get("status") or 0)
    err = str(g.get("error") or "")
    if g.get("capped"):
        return {"kind": "capped"}
    if g.get("throttled") or lf.throttle_error(err):
        # (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") a 429 (page or robots.txt), a 503 with
        # Retry-After, or a rest one of those set: the platform asks us to slow down. Not the site refusing us: never
        # out of the pool, never on the ladder; tried again on a later run
        return {"kind": "deferred", "why": "throttled"}
    if g.get("skipped"):
        return {"kind": "resting", "why": err[:80]}
    if lf.NET_BUSY_WHY in err or g.get("own_wait"):
        # (2026-12-06) our own queue for its shared network or its pace turn ran past the budget: nothing was asked
        return {"kind": "deferred", "why": "shared network busy"}
    if "(host resting)" in err or "redirect to a resting host" in err:
        # (review of #75) the home page forwards to a host resting on the refusal ladder: verify._get answered from
        # the rest (nothing sent) with the rest's status, which watch.fetch reports as a refusal. This site did not
        # refuse us: skipped, not counted as screened, asked again once the rest is over
        return {"kind": "resting", "why": err[:80]}
    if g.get("refused") or "bot wall" in err:
        # (review of #75) a bot wall rests the host on the ladder as a page's 401 / 403 / 451 does (livefetch): the
        # site leaves the pool the same way, never escalated to a screen that would only be answered from the rest
        return {"kind": "refused", "why": f"HTTP {st}" if g.get("refused") else err[:80]}
    if "disallowed by robots" in err:
        return {"kind": "robots", "why": err[:80]}
    if err.startswith("blocked:") and "bot wall" not in err:
        return {"kind": "not_own_site", "why": err[:80]}
    if st == 304 and prev.get("page_hash"):
        # bytes unchanged since the last rescreen: links too (a full cycle sends no validators, so gets no 304)
        return {"kind": "escalate" if full else "screened", "why": ["full_cycle"] if full else [], "unchanged": True,
                "state": {"status": 304}, "t3": None}
    outcome, state = watch.judge(prev, g)
    if outcome not in ("new", "unchanged_hash", "changed", "rebaselined", "thin"):
        return {"kind": "escalate", "why": ["read_failed"], "state": None, "t3": None}
    raw = g.get("text") or ""
    final = g.get("final_url") or url
    blocks = watch.normalise(raw)
    state["mblocks"] = json.dumps(refresh.mblock_hashes(blocks))
    unchanged = outcome == "unchanged_hash"
    why: list[str] = []
    if discover.deal_signal(discover._visible(raw)):
        why.append("offer_words")
    t3 = tier3_links(raw, final)
    known = None
    if rs and rs.get("deal_links") is not None:
        try:
            known = set(json.loads(rs["deal_links"]))
        except ValueError:
            known = None
    if [u for u in t3 if known is None or u not in known]:
        why.append("new_deal_link")
    if not unchanged:
        # (a forward or a parked page the screen already saw would have given the same text: only a change counts)
        if verify.reg_domain(verify.host_of(final)) != verify.reg_domain(verify.host_of(url)):
            why.append("forwards_elsewhere")
        page = lf.Page(url, st or 200, final, raw, time.time(), 0.0, content_type="text/html")
        bad = layers.unusable(page, final)
        if bad and bad not in ("fail:busy", "fail:excluded_host"):
            why.append("unusable:" + bad[5:])
        old = None
        if prev.get("blocks"):
            try:
                old = json.loads(prev["blocks"])
            except ValueError:
                old = None
        new_b = watch.changed_blocks(old, blocks)[0] if old and outcome == "changed" else blocks
        old_m = None
        if prev.get("mblocks"):
            try:
                old_m = json.loads(prev["mblocks"])
            except ValueError:
                old_m = None
        kept, _ = refresh.noise_filter(new_b, blocks, raw, old_m, [])
        if kept:
            why.append("offer_block")
    if full:
        why.append("full_cycle")
    return {"kind": "escalate" if why else "screened", "why": why, "state": state, "t3": t3,
            "unchanged": unchanged, "outcome": outcome, "raw": raw, "final": final}


# ------------------------------------------------------------------------------------------------ the sitemap probe
# (2026-12-14, docs/DECISIONS.md "No-offer sites: the rescreen reads the sitemap") a site screened "no offers" whose
# home page does not link its happy-hour page (Crust & Brew: /happy-hour and /daily-specials are in its sitemap only)
# stayed "no offers": the screen reads a sitemap only when the home page links no deal page at all, and the pre-check
# reads the home page only. Before a pre-check concludes "screened" (no sign), the site's sitemap (the robots.txt
# Sitemap: lines, else /sitemap.xml; an index followed into its page / event / location maps: discover._sitemap_links,
# at most discover.SITEMAP_FETCHES files) is read once per rescreen, and the deal-shaped pages it lists (happy hour,
# specials, deals, events, menus, drinks: discover.deal_links, tiers 1-3) that the home page does not link and the
# last probe did not list send the site to the screen with those pages handed over (discover._SITEMAP_LINKS: read
# first, within the screen's page budget). ATLAS_RESCREEN_SITEMAP=0 turns it off.
SITEMAP_PROBE = __import__("dealfinder.switches", fromlist=["switch"]).switch("ATLAS_RESCREEN_SITEMAP")
SITEMAP_PROBE_S = 20.0          # per site (one request at a time to its host, at the host's pace)
SITEMAP_LINKS_MAX = 6           # pages handed to the screen per site (best tier first)


def sitemap_new(listed: list, home_raw: str, base: str, before) -> list:
    """[(tier, url)] the sitemap's deal-shaped pages worth a screen: not linked from the home page (any tier) and not
    listed at the last probe (before: the URLs then, or None), best tier first, at most SITEMAP_LINKS_MAX. Pure."""
    from . import discover
    try:
        links, files = discover.deal_links(home_raw or "", base, None, scored=True)
    except Exception:  # noqa: BLE001
        links, files = [], []
    linked = {discover._site_key(u) for _t, u in list(links) + list(files)}
    seen = {discover._site_key(u) for u in (before or ())}
    out, keys = [], set()
    for t, u in sorted(listed, key=lambda x: -x[0]):
        k = discover._site_key(u)
        if t < 1 or k in linked or k in seen or k in keys or k == discover._site_key(base):
            continue
        keys.add(k)
        out.append((t, u))
    return out[:SITEMAP_LINKS_MAX]


def probe_sitemaps(items: list[tuple[str, str]], deadline: float) -> dict[str, dict]:
    """{url: {"links": [(tier, url)], "requests": n, "error": str|None}} for each (site url, base) (network: the
    sweep's fetcher, verify._get: honest User-Agent, robots.txt on every hop, pace, the refusal ladder)."""
    import asyncio
    from .. import livefetch as lf
    from . import discover

    from . import verify

    async def go():
        out: dict[str, dict] = {}
        sem = asyncio.Semaphore(8)
        # the sweep's fetcher (discover._fetch_factory): verify._get, the honest User-Agent (lf.client sets it whatever
        # the caller passes; named here too)
        async with lf.client(lf.httpx.Limits(max_connections=16), headers={"User-Agent": lf.UA}) as client:
            async def get(u: str, dl: float):
                return await verify._get(client, lf, u, dl, max_bytes=discover.SWEEP_PAGE_BYTES * 2,
                                         req_timeout_s=discover.SWEEP_PAGE_S, cache=False)

            async def one(url, base):
                async with sem:
                    if time.monotonic() > deadline - 2.0:
                        return
                    end = min(deadline, time.monotonic() + SITEMAP_PROBE_S)
                    try:
                        links, n = await discover._sitemap_links(get, base, end, set())
                        out[url] = {"links": [(int(t), u) for t, u in links], "requests": n, "error": None}
                    except Exception as ex:  # noqa: BLE001 - a probe that fails concludes nothing
                        out[url] = {"links": [], "requests": 0, "error": f"{type(ex).__name__}: {str(ex)[:80]}"}
            await asyncio.gather(*(one(u, b) for u, b in items), return_exceptions=True)
        return out
    return lf.run(go()) if items else {}


def _net_keys(urls: list[str]) -> dict[str, str | None]:
    """{url: its shared network key} as watch.fetch counts it (livefetch._net_key: cached from the pre-check)."""
    import asyncio
    from .. import livefetch as lf

    async def go():
        ks = await asyncio.gather(*(lf._net_key(lf.host_of(u)) for u in urls), return_exceptions=True)
        return {u: (k if isinstance(k, str) else None) for u, k in zip(urls, ks)}
    return lf.run(go()) if urls else {}


def _chain_branch(con, owner: str | None) -> bool:
    """(2026-12-14) The site's venue is a chain's branch (brand_key): on the 400-site sample its sitemap's deal pages
    were the chain's own offers (Habit Burger, Panera: 6 of 9 rows), which the chain table reads already."""
    if not owner:
        return False
    r = con.execute("SELECT brand_key FROM venues WHERE venue_id=?", (owner,)).fetchone()
    return bool(r and r[0])


def _sitemap_read(con, url: str, handed: list, read_order) -> int:
    """(review of #256) The handed sitemap pages the screen actually asked for (its read_order) join the site's seen
    list; the others stay new. Returns how many were added."""
    from . import discover
    asked = {discover._site_key(x[0] if isinstance(x, (list, tuple)) else x) for x in (read_order or ())}
    got = [u for _t, u in handed if discover._site_key(u) in asked]
    if not got:
        return 0
    r = con.execute("SELECT sitemap_links FROM rescreen_site WHERE url=?", (url,)).fetchone()
    try:
        have = set(json.loads(r[0])) if r and r[0] else set()
    except ValueError:
        have = set()
    con.execute("UPDATE rescreen_site SET sitemap_links=? WHERE url=?", (json.dumps(sorted(have | set(got))[:200]), url))
    return len(got)


def discover_sitemap_cost() -> int:
    """Requests one probe may send (its sitemap files), checked against the site's shared-network room first."""
    from . import discover
    return int(discover.SITEMAP_FETCHES)


def _sitemap_note(con, url: str, owner: str | None, links: list, now: str) -> None:
    con.execute("INSERT OR IGNORE INTO rescreen_site (url, owner) VALUES (?, ?)", (url, owner))
    con.execute("UPDATE rescreen_site SET sitemap_at=?, sitemap_links=? WHERE url=?",
                (now, json.dumps(sorted({u for _t, u in links})[:200]), url))


# ------------------------------------------------------------------------------------------------ the outage guard
def lf_host(url: str) -> str:
    from .. import livefetch as lf
    return lf.host_of(url)


def _mute(g: dict) -> bool:
    """A pre-check that went out and got no HTTP answer at all (a timeout, no connection, no name), not one our own
    queue kept back (own_wait, the shared network's queue), not a robots.txt rule, not skipped or refused."""
    from .. import livefetch as lf
    err = str(g.get("error") or "")
    return not g.get("status") and not g.get("skipped") and not g.get("refused") and not g.get("own_wait") and \
        lf.NET_BUSY_WHY not in err and "disallowed by robots" not in err and not err.startswith("blocked:") and \
        not err.startswith("robots.txt HTTP") and "too many redirects" not in err   # (review: those were answers)


def quiet(got: dict[str, dict]) -> dict:
    """What one slice's pre-checks say about our own network, per shared network (/24, as livefetch resolved it; a
    host that did not resolve counts as its own network). Returns {sent, mute, nets, mute_nets, suspect, quiet_hosts,
    set_aside}: suspect when at least NO_ANSWER_MIN went out and NO_ANSWER_SHARE of them, on NO_ANSWER_SHARE of at
    least OUTAGE_NETS_MIN networks, got no answer (then the canary decides); set_aside: the resolved networks where
    NET_MUTE_MIN or more sites got no answer and none answered (a platform that is quiet to us, not our network).
    (2026-12-06, board #273) The old test counted sites: a slice of 37 Squarespace sites on two /24s, deferred
    by our own per-/24 queue or quiet to us, read as 'our network is out' and stopped every run in its first slice."""
    from .. import livefetch as lf
    by: dict[str, list] = {}            # network -> [sent, mute, hosts]
    sent = mute = answered = 0
    for u, g in got.items():
        err = str(g.get("error") or "")
        if g.get("skipped") or g.get("refused") or g.get("own_wait") or lf.NET_BUSY_WHY in err:
            continue
        key = _net_of(u)
        k = key or ("host:" + lf.host_of(u))
        b = by.setdefault(k, [0, 0, [], key])
        b[0] += 1
        sent += 1
        answered += bool(int(g.get("status") or 0))
        if _mute(g):
            b[1] += 1
            b[2].append(lf.host_of(u))
            mute += 1
    mute_nets = [k for k, b in by.items() if b[1] and b[1] == b[0]]
    heavy = sent >= NO_ANSWER_MIN and mute >= NO_ANSWER_SHARE * sent
    suspect = heavy and len(by) >= OUTAGE_NETS_MIN and len(mute_nets) >= NO_ANSWER_SHARE * len(by)
    hosts = [by[k][2][0] for k in sorted(mute_nets, key=lambda k: -by[k][1])]       # one per network, biggest first
    return {"sent": sent, "mute": mute, "answered": answered, "nets": len(by), "mute_nets": len(mute_nets),
            "heavy": heavy, "suspect": suspect,
            "quiet_hosts": hosts, "set_aside": [by[k][3] for k in mute_nets if by[k][3] and by[k][1] >= NET_MUTE_MIN]}


def canary(hosts: list[str]) -> bool:
    """Is our own network up? A TCP connect to port 443 of each host (its public address only), nothing sent and
    closed at once; True as soon as one connects. No host to try: False (the slice's own silence stands)."""
    import asyncio
    import ipaddress
    import socket

    async def one(h: str) -> bool:
        try:
            loop = asyncio.get_running_loop()
            infos = await asyncio.wait_for(loop.getaddrinfo(h, 443, type=socket.SOCK_STREAM), CANARY_TIMEOUT_S)
            ip = next((i[4][0] for i in infos if ipaddress.ip_address(i[4][0]).is_global), None)
            if not ip:
                return False
            _r, w = await asyncio.wait_for(asyncio.open_connection(ip, 443), CANARY_TIMEOUT_S)
            w.close()
            return True
        except (OSError, ValueError, asyncio.TimeoutError):
            return False

    async def go() -> bool:
        return any(await asyncio.gather(*(one(h) for h in hosts)))

    if not hosts:
        return False
    from .. import livefetch as lf
    try:
        return bool(lf.run(go()))
    except Exception:  # noqa: BLE001 - the slice's silence stands
        return False


def _rs_rows(con, urls: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(urls), 500):
        q = urls[i:i + 500]
        for r in con.execute(f"SELECT * FROM rescreen_site WHERE url IN ({','.join('?' * len(q))})", q):
            out[r["url"]] = dict(r)
    return out


def _note(con, url: str, owner: str | None, now: str, result: str, screened: bool = False, failed: bool = False,
          escalated: bool = False, changed: bool = False, t3: list[str] | None = None) -> None:
    """One rescreen_site row's update: a screen that read the site counts a cycle, clears failures and is the site's
    screened_at; a failed read adds a failure; t3 None keeps the links seen before."""
    con.execute("INSERT OR IGNORE INTO rescreen_site (url, owner) VALUES (?, ?)", (url, owner))
    con.execute(
        "UPDATE rescreen_site SET owner=?, last_try_at=?, last_result=?, "
        "cycles=COALESCE(cycles,0)+?, "
        "fails=CASE WHEN ? THEN 0 WHEN ? THEN COALESCE(fails,0)+1 ELSE COALESCE(fails,0) END, "
        "screened_at=CASE WHEN ? THEN ? ELSE screened_at END, escalations=COALESCE(escalations,0)+?, "
        "home_changes=COALESCE(home_changes,0)+?, deal_links=COALESCE(?, deal_links) WHERE url=?",
        (owner, now, result[:120], int(screened), int(screened), int(failed), int(screened), now, int(escalated),
         int(changed), json.dumps(t3) if t3 is not None else None, url))


def _screened(con, prev: dict, a: dict, now: str) -> None:
    """The site was screened and still shows no offer: its row keeps error no_offers with a new checked_at, and the
    pre-check's validators, hash and blocks (the next rescreen's conditional request and change test)."""
    s = dict(a.get("state") or {})
    if s.get("status") == 304:      # no body: the stored state stands
        s = {k: prev.get(k) for k in ("etag", "last_modified", "page_hash", "blocks", "chars", "bytes", "mblocks")}
        s["status"] = 304
    s.pop("checked_at", None)
    state = {**s, "checked_at": now, "error": POOL_ERROR, "norm_v": watch.NORM_V}
    if not state.get("page_hash"):
        state["page_hash"] = prev.get("page_hash")
    watch.save(con, prev["url"], "venue", prev.get("owner"), "screened_none", state, prev)


def _out(con, prev: dict, reason: str, now: str, city: str | None) -> None:
    from . import screen
    screen._record_unread(con, city or "", {"_url": prev["url"], "venue_id": prev.get("owner")}, reason, now)


# ------------------------------------------------------------------------------------------------ the run
def _requests_now() -> int:
    from .. import livefetch as lf
    with lf._NET_LOCK:
        return sum((lf.STATS.get("net") or {}).values())


class _NetCount:
    """(review of #75) The per-/24 request count watch.fetch keeps (net_count / net_cap), shared with the refresh that
    runs this step: every request is counted in this run's own dict AND in the refresh's (`shared`, capped at
    `shared_cap`), so a shared network gets at most the refresh's cap from both together and at most NET_CAP from the
    rescreen. watch.fetch compares get(k) with the cap it is given (NET_CAP) and then sets get(k) + 1."""

    def __init__(self, own_cap: int, shared: dict | None = None, shared_cap: int | None = None,
                 own_caps: dict | None = None, shared_caps: dict | None = None):
        self.own, self.own_cap = {}, own_cap
        self.shared, self.shared_cap = (shared if shared is not None else {}), shared_cap or None
        # (2026-12-10, docs/DECISIONS.md "Limits lifted for recall") per-network caps the tolerance ramp sized apart
        # (NET_CAPS here, refresh.NET_CAPS for the shared count); every other network: own_cap / shared_cap
        self.own_caps, self.shared_caps = dict(own_caps or {}), dict(shared_caps or {})

    def cap(self, k) -> int:
        return self.own_caps.get(k, self.own_cap)

    def get(self, k, d=0):
        v = self.own.get(k, d)
        if self.shared_cap:
            v = max(v, self.shared.get(k, 0) - (self.shared_caps.get(k, self.shared_cap) - self.cap(k)))
        return v

    def add(self, k, n: int = 1) -> None:
        self.own[k] = self.own.get(k, 0) + n
        self.shared[k] = self.shared.get(k, 0) + n

    def __setitem__(self, k, _v) -> None:
        self.add(k, 1)

    def full(self, k, more: int = 0) -> bool:
        return k is not None and self.get(k) + more > self.cap(k)


def run(*a, **kw) -> dict:
    """One rescreen run (_run). (2026-12-07, fixes4; docs/DECISIONS.md "Rescreen passes over a resting network")
    every request start to one shared network (robots.txt included) is at least ATLAS_RESCREEN_NET_PACE_S (default
    NET_PACE_S, 1 s) apart for the run (livefetch.NET_PACE_S, as a parallel onboarding sets it; restored after; 0:
    no spacing, as before). Measured on 12-07: without it Squarespace's two /24s answered 429 within the first slices
    and rested 15 minutes (half of every pass deferred); with it, 688 of 704 sites read, no throttle."""
    from .. import livefetch as lf
    pace = net_pace()
    if pace <= 0 or kw.get("dry_run"):
        return _run(*a, **kw)
    pace0, lf.NET_PACE_S = lf.NET_PACE_S, max(lf.NET_PACE_S, pace)
    try:
        return _run(*a, **kw)
    finally:
        lf.NET_PACE_S = pace0


NET_PACE_S = 1.0               # (fixes4) default ATLAS_RESCREEN_NET_PACE_S: s between request starts to one /24


def net_pace() -> float:
    return max(0.0, _env("ATLAS_RESCREEN_NET_PACE_S", NET_PACE_S))


def slice_net() -> int:
    """Sites of one network in a slice: SLICE_NET, fewer when a network pace is set (a site is about two requests,
    robots.txt and the page, and all of a slice's must start within the page budget)."""
    from .. import livefetch as lf
    pace = max(net_pace(), lf.NET_PACE_S)
    if pace <= 0:
        return SLICE_NET
    return max(1, min(SLICE_NET, int(watch.PAGE_BUDGET_S * 0.6 // (2 * pace))))


def _run(con=None, sites: int | None = None, max_requests: int | None = None, wall_s: float | None = None,
         usd: float | None = None, extract: bool = True, dry_run: bool = False, skip=None,
         net_count: dict | None = None, net_cap: int | None = None) -> dict:
    """One rescreen run (see the module doc). extract=False: pre-checks only (sites that would be escalated are left
    as they are, tried again on a later run). dry_run: the slice and counts only (no network, no writes). Returns
    the run summary (also meta rescreen:last on a real run). net_count / net_cap: the refresh's per-/24 count and cap,
    when this runs inside it (review of #75: the rescreen's requests count against the refresh's cap too)."""
    con = con or store.connect()
    cfg = settings()
    t0 = time.monotonic()
    now_dt = datetime.now(timezone.utc)
    n = quota(con, sites, cfg)
    max_req = min(REQUESTS_HARD, max_requests if max_requests is not None else cfg["max_requests"])
    wall = float(min(WALL_HARD, wall_s if wall_s is not None else cfg["wall_s"]))
    usd = float(usd if usd is not None else cfg["usd"])
    shown = lambda v: None if v == float("inf") else v      # noqa: E731 - "no cap" in the JSON summary
    res: dict = {"started": store.now_iso(), "settings": {**{k: shown(v) for k, v in cfg.items()},
                                                         "sites_this_run": n, "max_requests": shown(max_req),
                                                         "wall_s": shown(wall), "usd": shown(usd), "extract": extract},
                 "pool": pool_count(con), "picked": 0, "prechecked": 0, "screened": 0, "unchanged": 0,
                 "changed_no_sign": 0, "escalated": 0, "escalate_why": {}, "verdicts": {}, "out": {},
                 "skipped_resting": 0, "deferred": {}, "failures": 0, "requests": 0, "precheck_requests": 0,
                 "calls": 0, "cost_usd": 0.0, "n_stored": 0, "deal_ids": [], "stopped": None, "by_city": {}}
    if dry_run:
        picked, counts = pick(con, n, skip or _dry_skip, now_dt, cfg)
        res.update(dry_run=True, picked=len(picked), **counts,
                   by_city=_count([p["city"] or "other" for p in picked]),
                   oldest=picked[0]["checked_at"] if picked else None,
                   newest=picked[-1]["checked_at"] if picked else None)
        return res
    if n <= 0 or max_req <= 0 or wall <= 0:
        res["stopped"] = "nothing to do (sites, requests or wall is 0)"
        return _finish(con, res, t0)
    skip = skip or watch.rest_skip(con)
    from . import refresh as _refresh
    nets = _NetCount(NET_CAP, net_count, net_cap, own_caps=NET_CAPS,
                     shared_caps={k: max(1, int(v * net_cap / _refresh.NET_CAP)) for k, v in _refresh.net_caps_now().items()}
                     if net_cap else None)
    # (2026-12-07) each shared network's room in this run plans the slice (pick) and its order (slices)
    net_of = _NetLookup([c["url"] for c in candidates(con, now_dt, cfg)])
    # (2026-12-07, fixes4; docs/DECISIONS.md "Rescreen passes over a resting network") planned with a reserve: a
    # shared network the platform rests (3 throttles in 10 minutes: livefetch.NET_REST_S, 15 minutes, longer than a
    # pass) answers every later site of it "busy" with nothing sent. 384 of 385 such deferrals of a 12-07 pass were
    # Squarespace's two /24s. Its sites not yet reached are passed over (untouched: still the oldest, the next run
    # takes them first) and the run's other networks' next-oldest sites take their place, up to n sites read
    picked, counts = pick(con, n, skip, now_dt, cfg, net_of=net_of,
                          room=lambda k: max(0, nets.cap(k) - nets.get(k)))
    planned_net: dict = {}
    for c in picked:
        k = net_of(c["url"])
        planned_net[k] = planned_net.get(k, 0) + site_cost(c, cfg)
    chosen, chosen_hosts = {c["url"] for c in picked}, {_host(c["url"]) for c in picked}
    # the reserve: the same pick over what is left (the planned sites, their hosts and their networks' planned
    # requests taken out), so the planned slice, its city shares and its order are what they were
    reserve, _ = pick(con, math.ceil(n * RESERVE_SHARE) if picked else 0,
                      lambda u: "planned" if u in chosen or _host(u) in chosen_hosts else (skip(u) if skip else None),
                      now_dt, cfg, net_of=net_of,
                      room=lambda k: max(0, nets.cap(k) - nets.get(k) - planned_net.get(k, 0)))
    n = len(picked)
    res["reserve"] = len(reserve)
    res["by_city"] = _count([p["city"] or "other" for p in picked])     # (review) the planned sites only
    picked = picked + reserve
    res["picked"] = n
    res["eligible"] = counts["eligible"]
    res["skipped_resting"] = counts["skipped_resting"]
    res["net_later"] = counts["net_later"]
    res["net_planned"] = counts["net_planned"]
    base = _requests_now()
    deadline = t0 + wall
    muted: set[str] = set()         # shared networks set aside for this run (quiet)
    alive: list[str] = []           # hosts that answered in this run (the canary tries two of them too)
    escalate: list[tuple[dict, dict]] = []

    def used() -> int:
        return _requests_now() - base

    taken = {"n": 0, "rested": 0, "reserve": 0}
    queue = list(picked)
    first = {c["url"] for c in picked[:n]}

    def next_part() -> list[dict]:
        """The next slice: SLICE sites at most, SLICE_NET of one network, none of a network resting now, no more
        than the n sites the run reads; a reserve site only in place of a planned site its network's rest keeps out
        (so with no rest the run reads exactly the planned sites, in the old order); sites passed over stay in the
        queue (a rest can end within the run)."""
        nonlocal queue
        resting = lambda c: bool(net_of) and lf.net_resting(net_of(c["url"]))  # noqa: E731
        allowance = taken["rested"] + sum(1 for c in queue if c["url"] in first and resting(c)) - taken["reserve"]
        part, per, rest = [], {}, []
        room, per_net = n - taken["n"], slice_net()
        for c in queue:
            k = net_of(c["url"]) if net_of else None
            spare = c["url"] not in first
            if len(part) >= min(SLICE, room) or (k is not None and (per.get(k, 0) >= per_net or resting(c))) or \
                    (spare and allowance <= 0):
                rest.append(c)
                continue
            part.append(c)
            if spare:
                allowance -= 1
                taken["reserve"] += 1
            if k is not None:
                per[k] = per.get(k, 0) + 1
        queue = rest
        return part

    from .. import livefetch as lf
    while True:
        part = next_part()
        if not part:
            break
        if time.monotonic() > deadline:
            res["stopped"] = "wall"
            break
        if used() + EST_PRECHECK * len(part) > max_req * (1 - ESC_RESERVE):
            res["stopped"] = "request cap"
            break
        prevs = {p["url"]: (watch._row(con, p["url"]) or {"url": p["url"], "owner": p["owner"]}) for p in part}
        rss = _rs_rows(con, [p["url"] for p in part])
        fulls = {u: bool(cfg["full_every"]) and int((rss.get(u) or {}).get("cycles") or 0) % cfg["full_every"] ==
                 cfg["full_every"] - 1 for u in prevs}
        bare = fulls
        items = [{"url": u, "etag": None if bare[u] else prevs[u].get("etag"),
                  "last_modified": None if bare[u] else prevs[u].get("last_modified")} for u in prevs]
        b0 = used()
        got = watch.fetch(items, skip=skip, net_cap=NET_CAP, net_count=nets, net_caps=NET_CAPS)
        res["precheck_requests"] += used() - b0
        from . import page_store
        if page_store.keep_fetched(con, got, "rescreen", {p["url"]: p.get("owner") for p in part}):  # (2026-12-07)
            con.commit()        # (only these rows are pending here: the slice before committed; no write held below)
        now = store.now_iso()
        # (no answer from most of a slice: our own network is out, not the sites. Onboarding's screen would have
        # recorded such sites dead or failed, as the review of #62 saw on a blocked network; here nothing is judged
        # and the run stops.) (2026-12-06, docs/DECISIONS.md "Rescreen outage guard per network") judged per shared
        # network, not per site, and confirmed by a canary: one platform's quiet /24 is set aside, not an outage
        q = quiet(got)
        out_now = False
        if q["suspect"] and not q["answered"]:
            # (review) the canary also tries hosts that answered earlier in this run: a platform dropping our
            # connections on three of its /24s must not read as our network out
            res["canary"] = res.get("canary", 0) + 1
            out_now = not canary(list(dict.fromkeys(alive[-2:] + q["quiet_hosts"][:CANARY_HOSTS])))
            if not out_now:
                res["canary_reached"] = res.get("canary_reached", 0) + 1
        if out_now:
            res["deferred"]["no_answer"] = res["deferred"].get("no_answer", 0) + len(part)
            res["stopped"] = (f"no answer from {q['mute']} of {q['sent']} sites on {q['mute_nets']} of {q['nets']} "
                              f"networks in a slice, canary unreached (our network out?)")
            if escalate:
                # (review of #75) the sites earlier slices escalated are not sent to the screen on a network that just
                # went quiet (their reads would fail and count against them: two such mornings record them failed /
                # dead). Untouched: their pre-check wrote nothing, so the next run takes them first
                res["deferred"]["no_answer"] += len(escalate)
                escalate = []
            break
        for key in q["set_aside"]:
            # this run asks that network nothing more (its sites stay oldest: the next run takes them first). Its own
            # count only: the refresh's shared count is not raised
            muted.add(key)
            nets.own[key] = max(nets.own.get(key, 0), nets.cap(key) + 1)
        res["set_aside_nets"] = sorted(muted)
        alive += [lf_host(u) for u, g in got.items() if int(g.get("status") or 0)][:5]
        alive = alive[-10:]
        rested_now = 0
        probe_q: list = []
        for p in part:
            u = p["url"]
            g = got.get(u) or {"status": 0, "error": "not fetched", "skipped": True}
            if _net_of(u) in muted and (g.get("capped") or _mute(g)):
                res["deferred"]["network_quiet"] = res["deferred"].get("network_quiet", 0) + 1
                # (review) tried: not picked again inside RETRY_GAP_H; no failure counted
                _note(con, u, p["owner"], now, "deferred:network_quiet")
                continue
            if q["heavy"] and _mute(g):
                # (review) most of the slice got no answer, but not our network (other sites or the canary answered,
                # or it is one or two platforms): not judged on a read this doubtful, not counted as a failure
                res["deferred"]["quiet_slice"] = res["deferred"].get("quiet_slice", 0) + 1
                _note(con, u, p["owner"], now, "deferred:quiet_slice")
                continue
            a = assess(prevs[u], rss.get(u), g, fulls[u])
            k = a["kind"]
            if k == "capped":
                res["deferred"]["net_cap"] = res["deferred"].get("net_cap", 0) + 1
                continue
            if k == "resting":
                res["skipped_resting"] += 1
                continue
            if k == "deferred":
                res["deferred"][a["why"]] = res["deferred"].get(a["why"], 0) + 1
                if a["why"] == "shared network busy" and g.get("wait_cause") == "net_rest":
                    rested_now += 1         # (its network began to rest during this slice: nothing sent)
                if a["why"] == "shared network busy":
                    # (2026-12-07, fixes4) which wait, on which network: the deferrals' causes in the run's result
                    wc, nk = g.get("wait_cause") or "unknown", _net_of(u) or "?"
                    bc, bn = res.setdefault("busy_causes", {}), res.setdefault("busy_nets", {})
                    bc[wc] = bc.get(wc, 0) + 1
                    bn[nk] = bn.get(nk, 0) + 1
                if a["why"] == "throttled":
                    # tried: not picked again inside RETRY_GAP_H (its host rests anyway); no failure counted
                    _note(con, u, p["owner"], now, "deferred:throttled")
                continue
            res["prechecked"] += 1
            if k in ("refused", "robots", "not_own_site"):
                _out(con, prevs[u], k, now, p["city"])
                _note(con, u, p["owner"], now, f"precheck:{k}")
                res["out"][k] = res["out"].get(k, 0) + 1
                continue
            if k == "screened" and SITEMAP_PROBE and not _chain_branch(con, p["owner"]):
                probe_q.append((p, a, g))       # (a chain's branch page: its offers are the chain table's)
                continue
            if k == "screened":
                _screened(con, prevs[u], a, now)
                _note(con, u, p["owner"], now, "precheck:unchanged" if a.get("unchanged") else "precheck:changed",
                      screened=True, changed=not a.get("unchanged"), t3=a.get("t3"))
                res["screened"] += 1
                res["unchanged" if a.get("unchanged") else "changed_no_sign"] += 1
                _city(res, p["city"], "screened")
                continue
            for w in a.get("why") or []:
                w = w.split(":")[0]
                res["escalate_why"][w] = res["escalate_why"].get(w, 0) + 1
            escalate.append((p, {**a, "g": g, "prev": prevs[u], "rs": rss.get(u)}))
        if probe_q:
            # (2026-12-14) the sitemap probe of the slice's no-sign sites, then each one's verdict as above. A site
            # whose shared network has no room left for the probe's files is concluded as before, with no probe
            keys = _net_keys([p["url"] for p, _a, _g in probe_q])
            room = []
            for p, a, g in probe_q:
                k_ = keys.get(p["url"])
                if nets.full(k_, discover_sitemap_cost()):
                    res["sitemap_net_full"] = res.get("sitemap_net_full", 0) + 1
                else:
                    room.append((p, a))
                    if k_ is not None:
                        nets.add(k_, discover_sitemap_cost())      # its room held before the probe goes out
            b1 = used()
            got_sm = probe_sitemaps([(p["url"], a.get("final") or p["url"]) for p, a in room], deadline)
            res["sitemap_requests"] = res.get("sitemap_requests", 0) + used() - b1
            now = store.now_iso()
            for p, a, g in probe_q:
                u = p["url"]
                sm = got_sm.get(u)
                res["sitemap_probed"] = res.get("sitemap_probed", 0) + bool(sm)
                if sm and not sm.get("error"):
                    try:
                        before = json.loads((rss.get(u) or {}).get("sitemap_links") or "null")
                    except ValueError:
                        before = None
                    new_links = sitemap_new(sm["links"], a.get("raw") or g.get("text") or "", a.get("final") or u, before)
                    # (review of #256) the pages handed to the screen are noted as seen only once the screen read
                    # them (_sweep, from its read_order); a screen that never ran leaves them new for the next probe
                    _sitemap_note(con, u, p["owner"], [x for x in sm["links"] if x not in new_links], now)
                    if new_links:
                        res["sitemap_listed"] = res.get("sitemap_listed", 0) + 1
                        res["escalate_why"]["sitemap_deal_page"] = res["escalate_why"].get("sitemap_deal_page", 0) + 1
                        escalate.append((p, {**a, "kind": "escalate", "why": ["sitemap_deal_page"], "g": g,
                                             "prev": prevs[u], "rs": rss.get(u), "sitemap_links": new_links}))
                        continue
                _screened(con, prevs[u], a, now)
                _note(con, u, p["owner"], now, "precheck:unchanged" if a.get("unchanged") else "precheck:changed",
                      screened=True, changed=not a.get("unchanged"), t3=a.get("t3"))
                res["screened"] += 1
                res["unchanged" if a.get("unchanged") else "changed_no_sign"] += 1
                _city(res, p["city"], "screened")
        taken["n"] += len(part) - rested_now
        taken["rested"] += rested_now
        con.commit()
    res["passed_over_resting"] = sum(1 for c in queue if c["url"] in first and net_of and
                                     lf.net_resting(net_of(c["url"])))
    res["reserve_used"] = taken["reserve"]
    res["picked"] = len(picked) - len(queue)        # sites this run took into a slice
    if escalate:
        if not extract:
            now = store.now_iso()
            for p, a in escalate:
                _note(con, p["url"], p["owner"], now, "deferred:no_extract")
            res["deferred"]["no_extract"] = res["deferred"].get("no_extract", 0) + len(escalate)
            con.commit()
        else:
            _sweep(con, escalate, res, deadline, max_req, used, usd, nets)
    if res["deal_ids"]:
        _after_new(con, res)
    try:
        # (review of #75) the refusals this run met climb the ladder in the shared rest file (livefetch.rest); the
        # DB's copy is brought up to date now, not at the next job's rest_skip, so a lost file cannot forget them
        watch.ladder_sync(con)
    except Exception:  # noqa: BLE001 - a locked DB: the file holds the ladder; the next job's sync copies it
        pass
    return _finish(con, res, t0, used())


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


def _city(res: dict, city: str | None, k: str) -> None:
    c = res["by_city_done"] = res.get("by_city_done") or {}
    c.setdefault(city or "other", {})[k] = c.setdefault(city or "other", {}).get(k, 0) + 1


def _site_url(website: str | None) -> str | None:
    w = (website or "").strip()
    if not w:
        return None
    return w if w.lower().startswith(("http://", "https://")) else "https://" + w


def _spellings(web: str) -> list[str]:
    """A website as the map may write it for a sister branch (http or https or neither, www. or not, a slash or not;
    2026-12-24: 973 of 1,426 small groups with a branch without deals write theirs in more than one way)."""
    bare = web.split("://", 1)[1].rstrip("/")
    bare = bare[4:] if bare.lower().startswith("www.") else bare
    return list(dict.fromkeys([web] + [f"{a}{b}{bare}{c}" for a in ("https://", "http://", "") for b in ("", "www.")
                                       for c in ("", "/")]))


def _net_of(url: str) -> str | None:
    """The shared network (/24) livefetch resolved for the url's host in this process (the pre-check asked it)."""
    from .. import livefetch as lf
    return (lf._NET_OF.get(lf.host_of(url)) or (0, None))[1]


def _sweep(con, escalate: list[tuple[dict, dict]], res: dict, deadline: float, max_req: int, used, usd: float,
           nets: _NetCount | None = None) -> None:
    """The onboarding screen of each escalated site (discover.read_venue_sites, deep), in chunks of one area, with the
    pre-check's home page handed over (discover._home_keep: no second request for it). Verdicts as onboarding's.
    (review of #75) A chunk starts only when its sites' worst case (EST_SWEEP_MAX each) fits under the request cap,
    so the cap bounds the run even when every escalated site reads its whole page budget; a site whose shared network
    has no room left in this run's per-/24 count (the refresh's and this run's together) waits for a later run, and
    the screen's requests are added to that count per network as livefetch counted them."""
    from .. import livefetch as lf
    from . import discover, jobs, layers, screen
    from .screen import _area_key
    nets = nets or _NetCount(NET_CAP, own_caps=NET_CAPS)
    groups: dict[tuple, list] = {}
    for p, a in escalate:
        if nets.full(_net_of(p["url"]), EST_SWEEP):
            _note(con, p["url"], p["owner"], store.now_iso(), "deferred:net_cap")
            res["deferred"]["net_cap"] = res["deferred"].get("net_cap", 0) + 1
            continue
        key = (p["city"] or "", _area_key(p["lat"], p["lon"]) if p.get("lat") is not None else "")
        groups.setdefault(key, []).append((p, a))
    con.commit()
    chunks = [g[i:i + ESC_CHUNK] for g in groups.values() for i in range(0, len(g), ESC_CHUNK)]
    for ci, chunk in enumerate(chunks):
        why = None
        left = max_req - used()
        if llm.usage_latched():
            why = "usage_limit"      # (2026-12-06) every later model call fails the same way: stop, defer the rest
        elif time.monotonic() > deadline - 30:
            why = "wall"
        elif res["cost_usd"] >= usd:
            why = "usd"
        elif left < EST_SWEEP_MAX:
            why = "request cap"
        else:
            why = jobs.upkeep_room(con, start=True)
            why = "upkeep_daily" if why else None
        if not why and left < EST_SWEEP_MAX * len(chunk):
            keep = max(1, int(left // EST_SWEEP_MAX))   # what fits now, at its worst case; the rest waits for a later run
            chunks.insert(ci + 1, chunk[keep:])
            chunk = chunk[:keep]
        if why:
            now = store.now_iso()
            for c in chunks[ci:]:
                for p, _a in c:
                    _note(con, p["url"], p["owner"], now, f"deferred:{why}")
                res["deferred"][why] = res["deferred"].get(why, 0) + len(c)
            con.commit()
            res["stopped"] = res["stopped"] or why
            return
        # (2026-12-07) counted together per network: a chunk of 30 sites on one /24 all passed when one screen fit
        full, more = [], {}
        for p, a in chunk:
            k = _net_of(p["url"])
            if nets.full(k, EST_SWEEP * (more.get(k, 0) + 1)):
                full.append((p, a))
            elif k is not None:
                more[k] = more.get(k, 0) + 1
        if full:
            now = store.now_iso()
            for p, _a in full:
                _note(con, p["url"], p["owner"], now, "deferred:net_cap")
            res["deferred"]["net_cap"] = res["deferred"].get("net_cap", 0) + len(full)
            con.commit()
            chunk = [x for x in chunk if x not in full]
            if not chunk:
                continue
        with lf._NET_LOCK:
            net_before = dict(lf.STATS.get("net") or {})
        owners = [p["owner"] for p, _ in chunk]
        # site-mates: other venues listing the same website (a group's branches), as onboarding read them together
        webs = {p["url"]: _site_url(p.get("website")) or p["url"] for p, _ in chunk}
        vids = list(dict.fromkeys(owners))
        for w in set(webs.values()):
            q = _spellings(w)
            vids += [r[0] for r in con.execute(f"SELECT venue_id FROM venues WHERE website IN "
                                               f"({','.join('?' * len(q))})", q) if r[0] not in vids]
        for p, a in chunk:
            if a.get("sitemap_links"):      # (2026-12-14) the sitemap's deal pages, read first by the screen
                discover._SITEMAP_LINKS[discover._site_key(webs[p["url"]])] = list(a["sitemap_links"])
            g = a.get("g") or {}
            if int(g.get("status") or 0) == 200 and g.get("text"):
                page = lf.Page(webs[p["url"]], 200, g.get("final_url") or p["url"], g["text"], time.time(), 0.0,
                               content_type="text/html")
                discover._home_keep(webs[p["url"]], page, None)
        for p, a in chunk:
            if a.get("keep"):
                # (reread) the pages the refresh already reads for this site: fetched for their links, not extracted
                w = webs[p["url"]]
                k = discover._site_key(w)
                host = k.split("/", 1)[0]
                # every watched page of this site's host held under a venue whose website is this site (www. or
                # not, http or https, with or without the slash)
                own = [r[0] for r in con.execute("SELECT venue_id, website FROM venues WHERE website LIKE ?",
                                                 (f"%{host}%",)) if discover._site_key(_site_url(r[1]) or "") == k]
                own = list(dict.fromkeys(own + [p["owner"]]))
                discover._KNOWN_PAGES[k] = {
                    discover._site_key(r[0]) for i in range(0, len(own), 500) for r in con.execute(
                        f"SELECT url FROM page_watch WHERE scope='venue' AND outcome != 'screened_none' AND owner IN "
                        f"({','.join('?' * len(own[i:i + 500]))})", own[i:i + 500])}
        placed = [p for p, _ in chunk if p.get("lat") is not None] or [{"lat": 0.0, "lon": 0.0}]
        lat = sum(p["lat"] for p in placed) / len(placed)
        lon = sum(p["lon"] for p in placed) / len(placed)
        city = chunk[0][0]["city"]
        label = city or discover._area_label(lat, lon)
        local = discover._local_today(lat, lon)
        sites: list[dict] = []
        try:
            r = discover.read_venue_sites(vids, KEY, local.strftime("%Y-%m-%d"), local, label, (lat, lon),
                                          wall_s=min(screen.CHUNK_WALL_S, max(30.0, deadline - time.monotonic())),
                                          check_wall_s=screen.CHECK_WALL_S, parallel=modelpool.workers(), sites_out=sites, deep=True)
        except Exception as ex:  # noqa: BLE001 - our failure, not the sites': they are tried again on a later run
            now = store.now_iso()
            for p, _a in chunk:
                _note(con, p["url"], p["owner"], now, f"deferred:screen error {type(ex).__name__}")
            res["deferred"]["screen_error"] = res["deferred"].get("screen_error", 0) + len(chunk)
            con.commit()
            continue
        finally:
            for p, _a in chunk:
                discover._HOME_KEPT.pop(webs[p["url"]], None)
                discover._KNOWN_PAGES.pop(discover._site_key(webs[p["url"]]), None)
            with lf._NET_LOCK:
                net_after = dict(lf.STATS.get("net") or {})
            for k, n in net_after.items():      # the screen's requests, pages and robots.txt, per shared network
                if k is not None and n > net_before.get(k, 0):
                    nets.add(k, n - net_before.get(k, 0))
        cost = float(r.get("cost_usd") or 0.0)
        res["cost_usd"] = round(res["cost_usd"] + cost, 4)
        res["calls"] += int(r.get("calls") or 0)
        res["n_stored"] += int(r.get("n_stored") or 0)
        res["deal_ids"] += list(r.get("deal_ids") or [])
        jobs.record_upkeep_spend(con, LEDGER, cost)
        stored_by_venue: dict[str, int] = {}
        ids = list(r.get("deal_ids") or [])
        for i in range(0, len(ids), 500):
            q = ids[i:i + 500]
            for row in con.execute(f"SELECT venue_id, COUNT(*) FROM deals WHERE deal_id IN ({','.join('?' * len(q))}) "
                                   "AND status='active' GROUP BY venue_id", q):
                stored_by_venue[row[0]] = row[1]
        now = store.now_iso()
        for p, a in chunk:
            res["escalated"] += 1
            prev = a["prev"]
            s = next((x for x in sites if p["owner"] in (x.get("venue_ids") or [])), None)
            if a.get("keep"):
                # (2026-12-06, reread) a site the refresh already watches: this read only adds (rows, and the pages
                # that stated them when not watched yet). No verdict is written over it and no failure is counted
                _kept(con, p, s, stored_by_venue, now, res)
                continue
            if s is None:
                # no site read for it: the website check failed it, or the map no longer lists a website
                v = con.execute("SELECT (SELECT value FROM venue_facts z WHERE z.venue_id=venues.venue_id AND "
                                "z.field='site_check' AND z.release=venues.website ORDER BY z.at DESC LIMIT 1) "
                                "FROM venues WHERE venue_id=?", (p["owner"],)).fetchone()
                reason = screen._VERDICT_REASON.get((v[0] if v else None) or "")
                if not reason and v and v[0] == "fail:busy":
                    # (2026-12-06, "A throttle is not a refusal") the website check was throttled or slow: no verdict, no
                    # failure counted, as in the screen
                    res["escalated"] -= 1
                    _note(con, p["url"], p["owner"], now, "deferred:throttled")
                    res["deferred"]["throttled"] = res["deferred"].get("throttled", 0) + 1
                    continue
                if not reason and p["owner"] in layers.OWN_WAITS:
                    # (2026-12-22) its website check was never sent (our own queue, or our name lookup failed)
                    layers.OWN_WAITS.discard(p["owner"])
                    res["escalated"] -= 1
                    _note(con, p["url"], p["owner"], now, "deferred:own_wait")
                    res["deferred"]["own_wait"] = res["deferred"].get("own_wait", 0) + 1
                    continue
                if reason:
                    _out(con, prev, reason, now, p["city"])
                    _note(con, p["url"], p["owner"], now, f"sweep:{reason}", escalated=True)
                    res["out"][reason] = res["out"].get(reason, 0) + 1
                else:
                    _failed(con, p, prev, res, now)
                continue
            stored = sum(stored_by_venue.get(v, 0) for v in s["venue_ids"])
            reason = screen.reason_of(s, stored)
            if reason is None and screen.limit_error(s.get("model_error")):
                # (2026-12-06, docs/DECISIONS.md "A model failure is never a verdict") the usage or a rate limit kept
                # the model from its pages: not the site's doing. No verdict, no failure counted; tried again on a
                # later run (another model failure goes to _failed below: no verdict, but counted, MAX_FAILS)
                res["escalated"] -= 1       # (review) deferred, not screened
                _note(con, p["url"], p["owner"], now, f"deferred:model {str(s['model_error'])[:80]}")
                res["deferred"]["model_error"] = res["deferred"].get("model_error", 0) + 1
                continue
            if reason is None and screen.throttled(s):
                # (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") the platform asked us to slow down
                # (429 / 503 Retry-After): no verdict, no failure counted; tried again on a later run
                res["escalated"] -= 1
                _note(con, p["url"], p["owner"], now, "deferred:throttled")
                res["deferred"]["throttled"] = res["deferred"].get("throttled", 0) + 1
                continue
            if reason is None and s.get("own_wait"):
                # (2026-12-22) our own queue, or our name lookup, kept the site from being asked: nothing counted
                res["escalated"] -= 1
                _note(con, p["url"], p["owner"], now, "deferred:own_wait")
                res["deferred"]["own_wait"] = res["deferred"].get("own_wait", 0) + 1
                continue
            if reason is None or (reason in ("dead", "unreached") and
                                  int((a.get("rs") or {}).get("fails") or 0) + 1 < MAX_FAILS):
                # (a dead domain is a verdict only on the second failed read in a row: one night's name-lookup trouble
                # must not drop a site from the pool)
                _failed(con, p, prev, res, now, s, why=reason)
                continue
            same = discover._site_key(s["url"]) == discover._site_key(p["url"])
            if same:
                screen._write(con, p["city"] or "", {**s, "url": p["url"]} if s["url"] != p["url"] else s, reason,
                              stored_by_venue, now)
            else:
                # the map now gives the venue another address: the verdict is that address's; the old one is no longer
                # the venue's own site
                screen._write(con, p["city"] or "", s, reason, stored_by_venue, now)
                _out(con, prev, "not_own_site", now, p["city"])
            if reason == POOL_ERROR and same:
                # the pre-check's read of the home page (the one the screen was handed): its validators, hash and
                # blocks, for the next rescreen's conditional request and change test
                st = a.get("state") or {}
                if st.get("page_hash") or st.get("etag") or st.get("last_modified"):
                    con.execute("UPDATE page_watch SET etag=?, last_modified=?, page_hash=COALESCE(?, page_hash), "
                                "chars=COALESCE(?, chars), blocks=COALESCE(?, blocks), mblocks=COALESCE(?, mblocks) "
                                "WHERE url=?", (st.get("etag"), st.get("last_modified"), st.get("page_hash"),
                                                st.get("chars"), st.get("blocks"), st.get("mblocks"), p["url"]))
            _note(con, p["url"], p["owner"], now, f"sweep:{reason}", screened=reason in READ_VERDICTS, escalated=True,
                  changed=not a.get("unchanged"), t3=a.get("t3"))
            if a.get("sitemap_links"):
                _sitemap_read(con, p["url"], a["sitemap_links"], s.get("read_order"))
            if reason == POOL_ERROR:
                res["screened"] += 1
                _city(res, p["city"], "screened")
            res["verdicts"][reason] = res["verdicts"].get(reason, 0) + 1
            if reason not in (POOL_ERROR, "offers", "no_offer_stored"):
                res["out"][reason] = res["out"].get(reason, 0) + 1
        con.commit()
        _tier_new(con, ids, res)


# (review of #224) answers about the site itself: a full read for --read-before (a refusal or robots.txt is the ladder's
# and the retry count's, as is a read that failed for our own reasons)
READ_ANSWERS = ("unreadable", "dead", "parked", "script_only", "closed", "not_own_site")
_REREAD_FAILS = re.compile(r"^reread:retry .*#(\d+)$")


def _reread_failed(con, url: str, why: str) -> str:
    """(review of #224) The note of a re-read that failed for our own reasons, numbered: "reread:retry (why) #n".
    Kept in last_result, not in `fails`, which is the rescreen's own count toward a `failed` verdict."""
    r = con.execute("SELECT last_result FROM rescreen_site WHERE url=?", (url,)).fetchone()
    m = _REREAD_FAILS.match(str(r[0] or "")) if r else None
    return f"reread:retry ({why[:60]}) #{int(m.group(1)) + 1 if m else 1}"


def _kept(con, p: dict, s: dict | None, stored_by_venue: dict, now: str, res: dict) -> None:
    """The outcome of a re-read of a watched (`offers`) site: its page_watch rows stay as the refresh keeps them, and
    the pages it already reads were not extracted again (discover._KNOWN_PAGES, set in _sweep). When the read stored
    a row, each page the model read an offer on that is not watched yet is enrolled (outcome 'new', owner the venue
    the page was read for), so the refresh keeps it from tomorrow. A read with no usable answer (the website check
    failed it, a throttle, a model failure, a failed fetch) is only noted, and tried again after RETRY_GAP_H: no
    page_watch or rescreen failure is written. (The screen's own records are written as by any screen: a parked or
    dead answer is a `site_check` fact on the venue, and the cell's sweep code.)"""
    from . import discover, screen
    if s is None:
        # (review of #224) the website check's answer is a full read when it is a verdict (dead, parked, not the
        # venue's own...): the site leaves --read-before's pool. Otherwise a failure is counted (MAX_FAILS ends it), so
        # a run over the pool converges to eligible 0 instead of retrying the same sites every RETRY_GAP_H
        v = con.execute("SELECT (SELECT value FROM venue_facts z WHERE z.venue_id=venues.venue_id AND "
                        "z.field='site_check' AND z.release=venues.website ORDER BY z.at DESC LIMIT 1) "
                        "FROM venues WHERE venue_id=?", (p["owner"],)).fetchone()
        verdict = screen._VERDICT_REASON.get((v[0] if v else None) or "")
        verdict = verdict if verdict in READ_ANSWERS else None
        res["escalated"] -= 1
        _note(con, p["url"], p["owner"], now, f"reread:no site read ({verdict})" if verdict else
              _reread_failed(con, p["url"], "no site read"), screened=bool(verdict))
        res["kept"]["unread"] = res["kept"].get("unread", 0) + 1
        return
    stored = sum(stored_by_venue.get(v, 0) for v in s["venue_ids"])
    reason = screen.reason_of(s, stored)
    if reason is None or reason not in READ_VERDICTS or discover._site_key(s["url"]) != discover._site_key(p["url"]):
        transient = bool(s.get("model_error")) or screen.throttled(s)
        why = "model" if s.get("model_error") else "throttled" if screen.throttled(s) else (reason or "not read")
        res["escalated"] -= 1
        # (review of #224) a verdict (unreadable, dead, parked, robots, another site) is a full read: out of the
        # --read-before pool; a read that failed for our own reasons is counted as a failure (MAX_FAILS); a model
        # failure or a throttle is neither (never a verdict: tried again, and the usage latch stops the run)
        read = reason in READ_ANSWERS and not transient
        _note(con, p["url"], p["owner"], now, f"reread:unread ({why})"[:120] if read or transient
              else _reread_failed(con, p["url"], why), screened=read)
        res["kept"]["unread"] = res["kept"].get("unread", 0) + 1
        return
    seen = {x[0]: x for x in s.get("pages_seen") or []}
    new = 0
    for c in (s.get("pages") or []) if stored else []:
        u = c["url"]
        alt = u[:-1] if u.endswith("/") else u + "/"
        if c.get("model_error") or not c.get("rows_final") or \
                con.execute("SELECT 1 FROM page_watch WHERE url IN (?, ?)", (u, alt)).fetchone():
            continue
        pg = seen.get(u) or (u, None, None, None)
        state = {"checked_at": now, "status": 200, "page_hash": pg[1], "chars": pg[2],
                 "blocks": json.dumps(pg[3]) if pg[3] is not None else None, "norm_v": watch.NORM_V,
                 "offers_stated": c.get("stated"), "offers_found": c.get("covered")}
        watch.save(con, u, "venue", c.get("venue_id") or p["owner"], "new", state, None)
        new += 1
    how = "gained" if stored else "nothing new"         # (the screen's `reason` is about the pages not yet watched)
    _note(con, p["url"], p["owner"], now, f"reread:{how}", screened=True, escalated=True)
    res["kept"][how] = res["kept"].get(how, 0) + 1
    res["kept"]["pages_enrolled"] = res["kept"].get("pages_enrolled", 0) + new


# (2026-12-09, recall-gaps) screen verdicts a re-read may also take, by hand (`--reread-screened`): sites read once by
# an older reader that stored nothing. On the 12-09 truth misses, 39 truth deals sat on sites read once and never
# again; today's reader (deep, run on those sites with no extraction) reaches 20 of their pages and sends 14 to the
# model. The no-offer pool is otherwise the rescreen's, which escalates only on a NEW tier-3 link (a deal page the old
# reader saw and could not read is never read again); `no_offer_stored` and `unreadable` sites are read by nothing.
SCREENED_REREAD = ("no_offers", "no_offer_stored", "unreadable")


def read_candidates(con, now: datetime | None = None, days: float = 30.0, urls: list[str] | None = None,
                    screened: tuple | list = (), before: str | None = None) -> list[dict]:
    """(2026-12-06, docs/DECISIONS.md "Deal pages the sweep never reached") Watched (`offers`) sites: the refresh reads
    the pages that stated offers and enrols only the happy-hour / specials pages those link, so nothing reads the
    site in full again and a deal page that appeared later, or one the reader of the day could not reach, stays
    unread. Least recently read in full first: never by this job, then by its last read. A site read in full in the
    last `days` days, or tried in the last RETRY_GAP_H, is left out. urls: only these home addresses (a
    measurement's list), whatever their age. Not the `no_offers` pool (the rescreen's own) and not `no_offer_stored`
    sites (their re-read wrote rows 6 of 13 right in the blind read), unless named in `screened` (SCREENED_REREAD:
    by hand, a site the screen read and stored nothing from, re-read with today's reader; it only gains, as a watched
    site does: no verdict is written over it). before (ISO date): only sites whose last full read (this job's or the
    rescreen's; for a screened site, else its screen) is older, so a re-read after a reader change takes the sites
    the old reader read."""
    from . import discover, venues
    now = now or datetime.now(timezone.utc)
    cut, retry = _iso(now - timedelta(days=days)), _iso(now - timedelta(hours=RETRY_GAP_H))
    tiles = _city_of_tiles(con)
    only = {discover._site_key(u) for u in urls} if urls is not None else None
    if before:
        try:
            datetime.fromisoformat(str(before).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"--read-before is not an ISO date or time: {before!r}") from None
    bad = [x for x in screened if x not in SCREENED_REREAD]
    if bad:
        raise ValueError(f"not a screen verdict a re-read takes: {bad} (take {list(SCREENED_REREAD)})")
    marks = ",".join("?" * len(screened))
    also = f" OR (p.outcome = 'screened_none' AND p.error IN ({marks}))" if screened else ""
    out = []
    for r in con.execute(
            "SELECT p.url, p.owner, p.checked_at, p.outcome, p.error, v.lat, v.lon, v.website, r.cycles, r.fails, "
            "r.screened_at, r.last_try_at, r.last_result FROM page_watch p JOIN venues v ON v.venue_id=p.owner "
            "LEFT JOIN rescreen_site r ON r.url=p.url WHERE p.scope='venue' AND v.website IS NOT NULL AND "
            f"(p.outcome NOT IN ('screened_none', 'linked', 'refused', 'failed'){also}) AND "
            "p.url NOT IN (SELECT url FROM watch_subpage)", tuple(screened)):
        d = dict(r)
        # the last full read: this job's or the rescreen's; for a screened site, else its screen. (A watched site's
        # checked_at is the refresh's daily read of its offer pages, not a full read.)
        last_full = d["screened_at"] or (d["checked_at"] if d["outcome"] == "screened_none" else None) or ""
        if before and last_full >= before:
            continue                    # read in full since the reader changed
        m = _REREAD_FAILS.match(str(d.get("last_result") or ""))
        if before and m and int(m.group(1)) >= MAX_FAILS:
            continue                    # (review of #224) failed MAX_FAILS times in a row: the pool converges
        web = _site_url(d["website"]) or ""
        if discover._site_key(web) != discover._site_key(d["url"]):
            continue                    # a deal page of the site, not its home address
        d["keep"] = True
        if only is not None:
            if discover._site_key(d["url"]) not in only:
                continue
        elif (d["screened_at"] and d["screened_at"] > cut) or (d["last_try_at"] and d["last_try_at"] > retry):
            continue
        d["last_read"] = d["screened_at"] or ""
        d["city"] = tiles.get(venues.tile_of(d["lat"], d["lon"])) if d.get("lat") is not None else None
        out.append(d)
    out.sort(key=lambda d: (d["last_read"], d["url"]))
    return out


def _net_spread(picked: list[dict], res: dict) -> list[dict]:
    """(review) The re-read has no pre-check, so livefetch has not resolved these hosts and _sweep's per-/24 count
    would start blind. Each host's shared network is looked up first (a name lookup, no request), and no more sites
    of one network are taken than NET_CAP allows at EST_SWEEP requests each (one in five sites is on Squarespace's);
    the rest wait for a later run, untouched (still least recently read)."""
    import asyncio
    from .. import livefetch as lf
    hosts = list(dict.fromkeys(lf.host_of(c["url"]) for c in picked))

    async def look():
        sem = asyncio.Semaphore(32)

        async def one(h):
            async with sem:
                return await lf._net_key(h)
        return await asyncio.gather(*(one(h) for h in hosts))
    try:
        lf.run(look())
    except Exception:  # noqa: BLE001 - no lookup: _sweep counts each network from its first chunk on
        return picked
    per: dict = {}
    out = []
    for c in picked:
        k = _net_of(c["url"])
        if k is not None and (per.get(k, 0) + 1) * EST_SWEEP > NET_CAPS.get(k, NET_CAP):
            res["deferred"]["net_cap"] = res["deferred"].get("net_cap", 0) + 1
            continue
        per[k] = per.get(k, 0) + 1
        out.append(c)
    return out


# (review of #224) the re-read's own precision guard. On 634 random stale sites its new rows were 11 of 16 right blind:
# the wrong ones plain menu prices of $5 or more (Kossar's $6.35 bagel, Panini Kabob's $14.99 avocado-toast combo,
# Peppino's $7.50 Caesar) and single items under a "specials" heading. A NEW row this path writes is held (not_deal
# mark, class plain_menu_price, by 'reread': held until the adjudicator reads it, atlas/adjudicate.py) when it states no saving, every price is $5
# or more, none of its words or quotes is offer wording ("special(s)", "combo" or a weekday alone are not), it states
# no hours, and it is not drinks priced for set days.
PLAIN_MIN = 5.0
_OFFER_WORDS = re.compile(
    r"happy\s*hour|\bhh\b|\bfree\b|\boff\b|%|\bhalf\b|\bbogo\b|buy one|\b(?:2|two) for\b|\bdeals?\b|\bvalue\b|"
    r"\bbundle\b|\bdiscount|\bsave\b|\bsavings?\b|\breg(?:ular|\.)\s?(?:price\s?)?\$|\bwas \$|\bnight\b|"
    r"all[- ]you[- ]can|bottomless|unlimited|early[- ]bird|kids eat|\bindustry\b|ladies|\bpromo|\bcoupon|"
    r"\b(?:taco|wing|burger|pasta|pizza|oyster|sushi)s? (?:mon|tues|wednes|thurs|fri|satur|sun)day", re.I)


_DRINKS = re.compile(r"\b(?:beers?|drafts?|pints?|wines?|mimosas?|bloody marys?|margaritas?|cocktails?|sangria|"
                     r"spritz|well drinks?|shots?|lites?|ipas?|seltzers?|martinis?)\b", re.I)


def plain_price(row: dict, quotes: list[str]) -> bool:
    """A plain menu price by the guard above. Pure."""
    from . import menu_prices
    d = {**row, "evidence": [{"quote": q} for q in quotes]}
    if menu_prices.stated_saving(d) or row.get("regular_price"):
        return False
    ps = [p for p in menu_prices._prices(d) if p > 0]
    if not ps or min(ps) < PLAIN_MIN:
        return False
    words = " ".join([str(row.get("title") or ""), str(row.get("summary") or "")] + [str(q) for q in quotes])
    if _OFFER_WORDS.search(words):
        return False
    # a price tied to stated hours, or drinks priced for set days, is a limited offer (QUESTIONS_v2 section 1: brunch
    # mimosas 11:30-3, a weekend Bloody Mary special); food at its price on a weekday alone is not taken on its own
    if row.get("start_time") or row.get("end_time"):
        return False
    if row.get("days") not in (None, "", "[]") and _DRINKS.search(f"{row.get('title') or ''} {row.get('items') or ''}"):
        return False
    return True


def hold_plain_prices(con, deal_ids: list[str], since: str) -> int:
    """Hold the plain menu prices among the rows this run created (first_seen >= since; a row that existed before is
    left as it was). Writes not_deal marks; returns how many."""
    from . import not_deal
    n = 0
    for did in dict.fromkeys(deal_ids):
        r = con.execute("SELECT * FROM deals WHERE deal_id=? AND scope='venue' AND status='active' AND first_seen>=?",
                        (did, since)).fetchone()
        if r is None:
            continue
        qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
        if plain_price(dict(r), qs):
            not_deal._mark(con, did, {"class": "plain_menu_price",
                                      "why": "re-read: a plain menu price of $5 or more, no saving or offer wording"},
                           "reread")
            n += 1
    con.commit()
    return n


def reread(con=None, sites: int = 0, days: float = 30.0, max_requests: int | None = None, wall_s: float | None = None,
           usd: float | None = None, dry_run: bool = False, skip=None, urls: list[str] | None = None,
           screened: tuple | list = (), before: str | None = None) -> dict:
    """`jobs rescreen --reread`: the onboarding screen again (discover.read_venue_sites, deep) over `sites` of the
    read_candidates, HOST_PER_RUN per host, resting hosts left out. A watched site only gains (_kept): the pages the
    refresh already reads are fetched for their links but not extracted again; rows come from pages not watched yet,
    which are then enrolled. By hand only: nothing schedules it. Same bounds as run(): requests, wall, spend, NET_CAP
    per shared /24, robots.txt, pacing, the refusal ladder; the model's usage limit stops it at once. Returns the
    summary (meta rescreen:reread:last on a real run)."""
    con = con or store.connect()
    cfg = settings()
    t0 = time.monotonic()
    max_req = min(REQUESTS_HARD, max_requests if max_requests is not None else cfg["max_requests"])
    wall = float(min(WALL_HARD, wall_s if wall_s is not None else cfg["wall_s"]))
    usd = float(usd if usd is not None else cfg["usd"])
    cands = read_candidates(con, days=days, urls=urls, screened=screened, before=before)
    res: dict = {"started": store.now_iso(), "reread": True, "eligible": len(cands), "days": days, "picked": 0,
                 "screened_verdicts": list(screened), "before": before,
                 "screened": 0, "escalated": 0, "verdicts": {}, "out": {}, "kept": {},
                 "skipped_resting": 0, "deferred": {}, "failures": 0, "requests": 0, "calls": 0, "cost_usd": 0.0,
                 "n_stored": 0, "deal_ids": [], "stopped": None, "by_city": {}}
    skip = skip or (_dry_skip if dry_run else watch.rest_skip(con))
    if urls is not None:                # (2026-12-22) a named list keeps its own order: it may be ranked
        from .discover import _site_key
        at = {_site_key(u): i for i, u in reversed(list(enumerate(urls)))}
        cands.sort(key=lambda c: at[_site_key(c["url"])])
    picked, hosts = [], {}
    for c in cands:
        if len(picked) >= (sites if urls is None or sites else len(cands)):
            break
        if skip(c["url"]):
            res["skipped_resting"] += 1
            continue
        h = _host(c["url"])
        if hosts.get(h, 0) >= HOST_PER_RUN:
            continue
        hosts[h] = hosts.get(h, 0) + 1
        picked.append(c)
    res["picked"] = len(picked)
    res["by_city"] = _count([c["city"] or "other" for c in picked])
    if dry_run or not picked or max_req <= 0 or wall <= 0:
        res["dry_run"] = dry_run
        return res
    base = _requests_now()
    prevs = {c["url"]: (watch._row(con, c["url"]) or {"url": c["url"], "owner": c["owner"]}) for c in picked}
    rss = _rs_rows(con, [c["url"] for c in picked])
    nets = _NetCount(NET_CAP, own_caps=NET_CAPS)
    picked = _net_spread(picked, res)
    escalate = [(c, {"kind": "escalate", "why": ["reread"], "prev": prevs[c["url"]], "rs": rss.get(c["url"]),
                     "keep": True, "unchanged": True}) for c in picked]
    _sweep(con, escalate, res, t0 + wall, max_req, lambda: _requests_now() - base, usd, nets)
    if res["deal_ids"]:
        res["held_plain_price"] = hold_plain_prices(con, res["deal_ids"], res["started"])
        _after_new(con, res)
    try:
        watch.ladder_sync(con)
    except Exception:  # noqa: BLE001 - a locked DB: the file holds the ladder; the next job's sync copies it
        pass
    res["requests"] = _requests_now() - base
    res["deal_ids"] = res["deal_ids"][:50]
    res["wall_s"] = round(time.monotonic() - t0, 1)
    res["finished"] = store.now_iso()
    con.execute("INSERT OR REPLACE INTO meta VALUES ('rescreen:reread:last', ?)", (json.dumps(res, default=str),))
    con.commit()
    return res


def _failed(con, p: dict, prev: dict, res: dict, now: str, s: dict | None = None,
            why: str | None = None) -> None:
    """A read that failed for no verdict (time ran out, a timeout, a 5xx, no such domain): counted; the MAX_FAILS-th in
    a row records the site `failed` (out of the pool, as onboarding's second failure), or `why` when this read says
    (dead, unreached: no such domain or no connection)."""
    from . import screen
    r = con.execute("SELECT fails FROM rescreen_site WHERE url=?", (p["url"],)).fetchone()
    fails = int((r[0] if r else 0) or 0) + 1
    res["failures"] += 1
    if fails >= MAX_FAILS:
        why = why or "failed"
        if s is not None:
            screen._write(con, p["city"] or "", {**s, "url": p["url"]}, why, {}, now)
        else:
            _out(con, prev, why, now, p["city"])
        _note(con, p["url"], p["owner"], now, f"sweep:{why}", failed=True, escalated=True)
        res["out"][why] = res["out"].get(why, 0) + 1
    else:
        _note(con, p["url"], p["owner"], now, "sweep:read failed", failed=True, escalated=True)


def _tier_new(con, ids, res: dict) -> None:
    """Rows the screen stored that ingest left without a tier: tiered from the page text this run cached
    (livefetch.CACHE, 15 minutes). (review of #75) Called after each chunk, while its pages are still cached, not once
    after a sweep that can run 25 minutes (onboarding keeps the cited pages' text for this: onboard._page_saver)."""
    from .. import livefetch as lf
    from . import onboard, tiers
    new = sorted(set(ids or []))
    if not new:
        return
    try:
        marks = ",".join("?" * len(new))
        tiered = {r[0] for r in con.execute(f"SELECT deal_id FROM deal_tier WHERE deal_id IN ({marks})", new)}
        for did in new:
            if did in tiered:
                continue
            e = tiers.cited(store.deal_evidence(con, [did]).get(did, [])) or {}
            pg = lf.CACHE.get(e.get("url")) if e.get("url") else None
            tiers.tier_deal(con, did, onboard.lf_text(pg) if pg else None, url=e.get("url"))
            res["tiered_late"] = res.get("tiered_late", 0) + 1
        con.commit()
    except Exception as ex:  # noqa: BLE001 - `jobs tiers --no-fetch` (the morning's step 4) catches up
        res["after_error"] = f"{type(ex).__name__}: {str(ex)[:120]}"


def _after_new(con, res: dict) -> None:
    """Rows the screen stored: each has a tier (ingest tiers most on the page it read; _tier_new the rest, per chunk)
    and gets a refresh link, so tomorrow's refresh re-reads them (as `jobs onboard` does)."""
    from . import refresh
    try:
        _tier_new(con, res["deal_ids"], res)
        lk = refresh.link(con)
        con.commit()
        res["link"] = {k: lk.get(k) for k in ("linked", "enrolled_new", "enrolled_from_screen")}
    except Exception as ex:  # noqa: BLE001 - the morning's own link and `jobs tiers --no-fetch` catch up
        res["after_error"] = f"{type(ex).__name__}: {str(ex)[:120]}"


def _finish(con, res: dict, t0: float, used: int = 0) -> dict:
    from .. import livefetch as lf
    res["requests"] = used
    if lf.STATS.get("net_rest"):
        res["net_rests"] = dict(lf.STATS["net_rest"])    # (fixes4) networks rested after 3 throttles this process
    res["deal_ids"] = res["deal_ids"][:50]
    res["wall_s"] = round(time.monotonic() - t0, 1)
    res["finished"] = store.now_iso()
    con.execute("INSERT OR REPLACE INTO meta VALUES ('rescreen:last', ?)", (json.dumps(res, default=str),))
    con.commit()
    return res


# ------------------------------------------------------------------------------------------------ status
def status(con=None, now: datetime | None = None) -> dict:
    """`jobs refresh-status`'s line: the pool, screened in the last 26 h, due (screen older than the period), overdue
    (older than the period plus OVERDUE_EXTRA_D, the freshness label's limit), out of the pool by the rescreen, the
    switch, and the last run."""
    con = con or store.connect()
    cfg = settings()
    now = now or datetime.now(timezone.utc)
    due = _iso(now - timedelta(days=cfg["period_d"]))
    over = _iso(now - timedelta(days=cfg["period_d"] + OVERDUE_EXTRA_D))
    day = _iso(now - timedelta(hours=26))
    r = con.execute("SELECT COUNT(*), SUM(checked_at <= ?), SUM(checked_at <= ?), MIN(checked_at) FROM page_watch "
                    "WHERE scope='venue' AND outcome='screened_none' AND error=? AND owner IS NOT NULL",
                    (due, over, POOL_ERROR)).fetchone()
    try:
        rs = con.execute("SELECT SUM(screened_at >= ?), SUM(last_try_at >= ? AND last_result LIKE 'deferred%'), "
                         "SUM(last_result LIKE '%failed' OR last_result LIKE 'precheck:refused' OR last_result LIKE "
                         "'precheck:robots'), COUNT(*) FROM rescreen_site", (day, day)).fetchone()
    except Exception:  # noqa: BLE001
        rs = (0, 0, 0, 0)
    try:
        last = json.loads((con.execute("SELECT v FROM meta WHERE k='rescreen:last'").fetchone() or ["{}"])[0])
    except ValueError:
        last = {}
    return {"on": enabled(), "period_d": cfg["period_d"], "pool": int(r[0] or 0), "due": int(r[1] or 0),
            "overdue": int(r[2] or 0), "oldest_screen": r[3], "screened_26h": int(rs[0] or 0),
            "deferred_26h": int(rs[1] or 0), "out_by_rescreen": int(rs[2] or 0), "sites_ever": int(rs[3] or 0),
            "quota": quota(con, None, cfg),
            "last_run": {k: last.get(k) for k in ("started", "finished", "wall_s", "picked", "prechecked", "screened",
                                                  "unchanged", "changed_no_sign", "escalated", "verdicts", "out",
                                                  "skipped_resting", "deferred", "failures", "requests", "calls",
                                                  "cost_usd", "n_stored", "stopped")} if last else None}


def status_line(s: dict) -> str:
    lr = s.get("last_run") or {}
    last = (f"last run {lr.get('started')}: picked {lr.get('picked')}, screened {lr.get('screened')} (unchanged "
            f"{lr.get('unchanged')}, changed without an offer sign {lr.get('changed_no_sign')}), escalated to the "
            f"screen "
            f"{lr.get('escalated')} {lr.get('verdicts') or {}}, out {lr.get('out') or {}}, skipped resting "
            f"{lr.get('skipped_resting')}, deferred {lr.get('deferred') or {}}, requests {lr.get('requests')}, calls "
            f"{lr.get('calls')} ${lr.get('cost_usd')}" +
            (f", stopped: {lr.get('stopped')}" if lr.get("stopped") else "")
            if lr else "no run yet")
    return (f"  rescreen of no-offer sites ({'on' if s.get('on') else 'off'}: ATLAS_RESCREEN; every "
            f"{s.get('period_d'):g} days, ~{s.get('quota')} a run): pool {s.get('pool')}; screened in the last 26 h "
            f"{s.get('screened_26h')}; due (screen older than {s.get('period_d'):g} d) {s.get('due')}; overdue (older "
            f"than {s.get('period_d', 30) + OVERDUE_EXTRA_D:g} d) {s.get('overdue')}; oldest screen "
            f"{s.get('oldest_screen')}; {last}")
