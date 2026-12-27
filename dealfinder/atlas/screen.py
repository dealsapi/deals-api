"""The one-time local screen (docs/SEEDED-COVERAGE.md "A2" and build-order step 6; run by `jobs onboard`).

Local deals cannot be picked in advance (the kind of place lifts the odds only from 23% to 35%), so every independent
venue with a website in a city's pool (`local_pool_*.jsonl`, ops/seeds/build_local.py) is read ONCE, and only the
sites that post offers are kept fresh afterwards by change detection (`jobs refresh`). Nothing here fetches
or extracts by itself: each slice of venues goes through `discover.read_venue_sites`, the sweep's reader (`_sweep_site`:
home page plus its deal pages, one `verify._get` per request with the honest User-Agent, robots.txt on every hop,
per-host pace and Crawl-delay, the per-/24 slot, shared-platform path rests, stop on refusal) and the sweep's
extraction (`_extract_rows` with the stated-vs-stored check, `ingest` with the window check).

What is stored per site, in `page_watch` (scope 'venue', one row per page, hashes only):
  * a site that posts offers we store: its home page and each page that stated them, outcome 'new' (watched daily
    from then on by `jobs refresh`), with offers_stated / offers_found per page;
  * a site with nothing: one row for its home address, outcome 'screened_none', `error` = why (no_offers,
    no_offer_stored, unreached, dead, parked, script_only, unreadable, closed, refused, robots, not_own_site, failed), next_due
    30 days ahead. The cell sweep skips it until then (`discover.screened_none_keys`): one clock, not two.
A venue already holding such a row from the last 30 days is not read again (the run is resumable), nor is a site in
a rest period (a persistent rest, `watch.rest_skip`, or the sweep's refusal code 'x' from the last 7 days), nor a
website the website check failed recently (its verdict is reused). A fetch that failed for our own reasons (time ran
out, our own queue) leaves no row and is tried again on a later pass; a site that told us nothing (a timeout, a 5xx)
or to wait (a 429, a 503 with Retry-After) too, and is recorded as 'failed' by the run's last pass, to be asked again
on the schedule AGAIN_D.

Progress, cost and request counts are in meta `screen:<city>`. Spend is upkeep's (its '@upkeep' ledger rows, never
the queue's daily discovery ceiling), capped by usd_cap per run and by jobs.UPKEEP_DAILY_USD / UPKEEP_DAILY_STARTS
per day (review of #42).
"""
from __future__ import annotations

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import llm
from . import modelpool, store

POOL = Path.home() / "Library" / "Application Support" / "deals-api-data" / "seeds" / "local_pool_2026-11-19.jsonl"
SCREEN_DAYS = 30
REST_X_DAYS = 7               # the sweep's refusal code 'x' rests a site to its 7-day refresh
CHUNK_WALL_S = 420.0          # fetching per slice (sites left when it runs out are tried again on the next pass)
CHECK_WALL_S = 90.0           # the website check of a slice's unchecked addresses
PASSES = 2
LOCK_RETRIES = 2       # times a slice the store's lock cut off is taken again at once
# website-check verdicts (venue_facts site_check) reused as a screen reason, no fetch
_VERDICT_REASON = {"fail:dead": "dead", "fail:unreached": "unreached",
                   "fail:parked": "parked", "fail:spam": "parked", "fail:empty": "script_only",
                   "fail:blocked": "refused", "fail:closed": "closed", "fail:not_venue": "not_own_site",
                   "fail:elsewhere": "not_own_site", "fail:moved": "not_own_site", "fail:excluded_host": "not_own_site"}
_UNUSABLE_REASON = dict(_VERDICT_REASON)


def load_pool(city: str, path: str | Path | None = None) -> list[dict]:
    out = []
    with open(path or POOL) as f:
        for ln in f:
            if ln.strip():
                p = json.loads(ln)
                if p.get("city") == city:
                    out.append(p)
    return out


def _slug(city: str) -> str:
    return "".join(ch for ch in city.lower().split(",")[0] if ch.isalnum())


def status(city: str, con=None, slug: str | None = None) -> dict:
    con = con or store.connect()
    r = con.execute("SELECT v FROM meta WHERE k=?", (f"screen:{slug or _slug(city)}",)).fetchone()
    return json.loads(r[0]) if r else {}


def _save_status(con, city: str, st: dict, slug: str | None = None) -> None:
    st["updated"] = store.now_iso()
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"screen:{slug or _slug(city)}", json.dumps(st, default=str)))
    con.commit()


def reason_of(s: dict, stored: int) -> str | None:
    """The screen's verdict on one read site (a read_venue_sites summary): 'offers', a screened_none reason, or None
    when the read failed for our own reasons (time ran out, rate limit, timeout: try again).
    (2026-12-06, docs/DECISIONS.md "A model failure is never a verdict") a site whose pages the model did not read
    (s["model_error"]: the usage limit, a rate limit, a timeout, no or a malformed answer) gets None unless rows were
    stored from its other pages: on 2026-12-04 the weekly usage limit turned ~3,100 unread sites into
    'no_offer_stored'."""
    from .. import livefetch as lf
    code, err, bad = s.get("code"), str(s.get("error") or ""), s.get("unusable")
    if (s.get("model_error") or s.get("own_wait")) and not stored:      # (own_wait: we did not read all of it)
        return None
    if code in ("x", "f", "z") and lf.throttle_error(err):
        # (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") a 429 / 503 Retry-After (page or robots.txt)
        # or a rest one set: the platform asks us to slow down; asked again later, never 'refused'
        return None
    if code == "d":
        return "offers" if stored else "no_offer_stored"
    if code in ("n", "l"):
        return "not_own_site" if "another site" in err else "no_offers" if not stored else "offers"
    if code == "u":
        return "unreadable"                       # the deal page is an image, a scan or a script menu
    if code == "z":
        return _UNUSABLE_REASON.get(bad or "", "dead")
    if code == "x":
        if "disallowed by robots" in err:
            return "robots"
        if "ordering marketplace" in err:
            return "not_own_site"
        return "refused"
    if code == "f":
        return _UNUSABLE_REASON.get(bad or "")
    return None


def throttled(s: dict) -> bool:
    """(2026-12-06) A read_venue_sites summary whose home page could not be read because of a throttle (429 / 503
    with Retry-After, page or robots.txt, or a rest one set): not the site's doing."""
    from .. import livefetch as lf
    return s.get("code") in ("x", "f", "z") and lf.throttle_error(s.get("error"))


def limit_error(err) -> bool:
    """(2026-12-06) A model failure that says nothing about the site: the subscription's usage limit or a rate limit
    (llm's own classes). Such a read is retried without counting towards 'failed'; any other failed read (a timeout,
    a malformed or missing answer, a lost write) counts as a failed read does, so a page that always times out ends
    after two (review of the fix)."""
    e = str(err or "")
    if e.startswith("AnswerError"):
        return False
    return "usage_limit" in e[:60] or bool(llm.RATE_RX.search(e))


# (2026-12-22, docs/DECISIONS.md "Only the site's own word is a refusal") THE rule for a site that told us nothing or
# told us to wait: asked again after AGAIN_D[n - 1] days (+-20%, so a bad night's sites do not come back together), n the
# failures in a row, then every AGAIN_D[-1] days for good. Never an end. page_watch.checks counts them; `jobs unreached`
# takes the due ones and makes them readable (interval_h 0). A host's rest (a Retry-After) holds in the fetcher whatever
# the date here. 'unreached' is called 'dead' from the DEAD_AFTER-th time: only a word, on the same clock.
AGAIN = ("unreached", "dead", "failed", "script_only")
AGAIN_D = (1, 3, 9, 27, 30)
REFUSED_D = 30                # a site that refused us once or twice; the third is for good (livefetch.LADDER_S)
from .fetch_cause import DEAD_AFTER  # noqa: E402 - kept there so the public server can read it without the model code
# page_watch rows whose site the screen does not read again now: a verdict of the last SCREEN_DAYS (? the cutoff)
SCREENED_SQL = ("scope='venue' AND checked_at >= ? AND outcome IN ('screened_none','new','unchanged_304',"
                "'unchanged_hash','changed','thin','rebaselined') AND NOT (outcome='screened_none' AND "
                "COALESCE(interval_h, 1)=0)")


def again(reason: str, n: int) -> tuple[str, float]:
    """(the label, hours until it is asked again) of a site's n-th failure in a row."""
    h = (REFUSED_D if reason == "refused" else AGAIN_D[min(max(n, 1), len(AGAIN_D)) - 1]) * 24 * random.uniform(0.8, 1.2)
    return "dead" if reason == "unreached" and n >= DEAD_AFTER else reason, round(h, 3)


def save_none(con, url: str, owner: str | None, state: dict) -> None:
    """Write a screened_none row (state["error"]: why). A reason of AGAIN is counted and spaced as above."""
    from . import watch
    prev = watch._row(con, url)
    if state.get("error") not in (*AGAIN, "refused"):
        watch.save(con, url, "venue", owner, "screened_none", state, prev)
        return
    had = int((prev or {}).get("checks") or 0) if (prev or {}).get("error") in AGAIN else 0
    label, h = again(state["error"], had + 1)
    watch.save(con, url, "venue", owner, "screened_none", {**state, "error": label}, {**(prev or {}), "checks": had})
    con.execute("UPDATE page_watch SET interval_h=?, next_due=? WHERE url=?", (h, (
        datetime.fromisoformat(state["checked_at"]) + timedelta(hours=h)).isoformat(timespec="seconds"), url))


def _rest_key(url: str) -> str:
    """The rest key of a site address: its host (www. folded), or on a shared platform the path (livefetch.rest)."""
    from .. import livefetch as lf
    h, path = lf._rest_keys(url)
    return path or h


def refused_keys(con) -> set:
    """Hosts (or shared-platform paths) the screen recorded as refusing it (page_watch screened_none 'refused') in
    the last REST_X_DAYS days. Review of PR #39: livefetch's in-memory rest lasts an hour, so in the 3-hour NYC run 8
    hosts that had answered 403 were asked again (another venue's address on the same host, in a later slice) and
    refused again. These rest like the sweep's refusal code 'x': for 7 days, and from the moment they refuse."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REST_X_DAYS)).isoformat(timespec="seconds")
    return {_rest_key(r[0]) for r in con.execute(
        "SELECT url FROM page_watch WHERE outcome='screened_none' AND error='refused' AND checked_at >= ?", (cutoff,))}


def _pending(con, pool: list[dict], st: dict, skip, refused: set | None = None,
             screen_days: float | None = None) -> tuple[list[dict], dict]:
    """Pool venues still to read, and counts of those not read here and why (already screened, resting, verdict).
    screen_days: a site read this recently is not read again (default SCREEN_DAYS; read on ask passes its own)."""
    from . import discover, layers
    refused = refused if refused is not None else refused_keys(con)
    days = SCREEN_DAYS if screen_days is None else screen_days
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    done = {discover._site_key(r[0]) for r in con.execute(
        f"SELECT url FROM page_watch WHERE {SCREENED_SQL}", (cutoff,))}
    today_day = int(time.time() // 86400)
    sweep: dict[str, list] = {}
    for _k, v in store.meta_prefix(con, "sweep:"):
        try:
            sweep.update(json.loads(v).get("v") or {})
        except (ValueError, TypeError):
            pass
    ids = [p["venue_id"] for p in pool]
    venues: dict[str, dict] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in con.execute(f"SELECT venue_id, name, website, lat, lon, cell, brand_key, ({layers.NO_SITE_RECENT_SQL}) "
                             f"AS recent_fail, (SELECT value FROM venue_facts z WHERE z.venue_id=venues.venue_id AND "
                             f"z.field='site_check' AND z.release=venues.website ORDER BY z.at DESC LIMIT 1) AS verdict "
                             f"FROM venues WHERE venue_id IN ({','.join('?' * len(part))})", part):
            venues[r["venue_id"]] = dict(r)
    from . import scope
    marked = scope.marked(con)
    todo, why = [], {}
    for p in pool:
        v = venues.get(p["venue_id"])
        if not v or not (v.get("website") or "").strip():
            why["not_in_map"] = why.get("not_in_map", 0) + 1
            continue
        if p["venue_id"] in marked or not scope.in_us(v["lat"], v["lon"]):
            # (review of #76) a venue outside the 50 states and DC is never screened: a re-onboard of a border city
            # 30+ days on would otherwise read its site again and put its pages back on the refresh
            why["outside_us"] = why.get("outside_us", 0) + 1
            continue
        url = v["website"].strip()
        url = url if url.lower().startswith("http") else "https://" + url
        key = discover._site_key(url)
        if key in done:
            why["screened_already"] = why.get("screened_already", 0) + 1
            continue
        sw = sweep.get(p["venue_id"])
        if sw and sw[1] == "x" and today_day - int(sw[0]) < REST_X_DAYS:
            why["resting_sweep_refusal"] = why.get("resting_sweep_refusal", 0) + 1
            continue
        if skip(url):
            why["resting"] = why.get("resting", 0) + 1
            continue
        if _rest_key(url) in refused:
            why["resting_refused_host"] = why.get("resting_refused_host", 0) + 1
            continue
        todo.append({**p, "_url": url, "_key": key, "_cell": _area_key(v["lat"], v["lon"]),
                     "_lat": v["lat"], "_lon": v["lon"], "_verdict": v["verdict"] if v["recent_fail"] else None})
    return todo, why


def _write(con, city: str, s: dict, reason: str, stored_by_venue: dict, now_iso: str) -> None:
    """page_watch rows for one read site (see the module doc), and why it gave no deal (site_reason)."""
    from . import site_reason, watch
    site_reason.keep(con, s, now_iso)
    owner = s["venue_ids"][0]
    pages = {p[0]: p for p in s.get("pages_seen") or []}
    counts = {p["url"]: p for p in s.get("pages") or []}
    if reason == "offers":
        urls = [s["url"]] + [u for u in counts if u != s["url"]]
        for u in urls:
            pg = pages.get(u) or (u, None, None, None)
            c = counts.get(u) or {}
            unread = bool(c.get("model_error"))     # (review) a page the model did not read: extracted later
            state = {"checked_at": now_iso, "status": 200, "page_hash": pg[1], "chars": pg[2],
                     "blocks": json.dumps(pg[3]) if pg[3] is not None else None, "norm_v": watch.NORM_V,
                     "offers_stated": c.get("stated"), "offers_found": c.get("covered")}
            watch.save(con, u, "venue", owner, "new", state, watch._row(con, u), needs_extract=unread)
        return
    pg = pages.get(s["url"]) or (next(iter(pages.values())) if pages else (s["url"], None, None, None))
    c = counts.get(s["url"]) or (next(iter(counts.values())) if counts else {})
    state = {"checked_at": now_iso, "status": 200 if pg[1] else 0, "page_hash": pg[1], "chars": pg[2],
             "norm_v": watch.NORM_V, "error": reason, "why": s.get("error"), "offers_stated": c.get("stated"), "offers_found": c.get("covered")}
    save_none(con, s["url"], owner, state)


def _record_unread(con, city: str, item: dict, reason: str, now_iso: str) -> None:
    from . import watch
    state = {"checked_at": now_iso, "status": 0, "norm_v": watch.NORM_V, "error": reason}
    save_none(con, item["_url"], item["venue_id"], state)


AREA_DEG = 0.06                # slices group venues of one ~6 km square: one town-level label fits them all


def _area_key(lat: float, lon: float) -> str:
    return f"{int(lat // AREA_DEG)}_{int(lon // AREA_DEG)}"


def _chunks(todo: list[dict], size: int) -> list[list[dict]]:
    """Slices of at most `size` venues, each inside one ~6 km square (AREA_DEG), so one town-level label goes into
    the extraction prompt for all of them (as the old re-extraction did: the town, not one venue's neighbourhood, or
    the model rules other neighbourhoods' pages out); venues sharing one site stay in one slice."""
    by_cell: dict[str, list[dict]] = {}
    first: dict[str, int] = {}
    for i, p in enumerate(todo):
        by_cell.setdefault(p["_cell"], []).append(p)
        first.setdefault(p["_cell"], i)
    out = []
    for cell in sorted(by_cell, key=lambda c: first[c]):
        group = sorted(by_cell[cell], key=lambda p: p["_key"])
        cur: list[dict] = []
        for p in group:
            if len(cur) >= size and p["_key"] != cur[-1]["_key"]:
                out.append(cur)
                cur = []
            cur.append(p)
        if cur:
            out.append(cur)
    return out


def run(cities: list[str], pool_path: str | None = None, sample: int = 0, seed: int = 7, limit: int = 0,
        wall_s: float = 0, usd_cap: float = float("inf"), chunk: int = 60, lanes: int = 2, extract_parallel: int = 0,
        log_path: str | None = None, pools: dict | None = None, slug: str | None = None,
        ledger_key: str | None = None, max_sites: int = 0, deep: bool = False, after_slice=None,
        halt_if=None, screen_days: float | None = None, piece=nullcontext) -> dict:
    """Screen each city's pool (see the module doc). Returns per city: pool size, venues not read and why, sites
    read by verdict, deals stored, LLM calls and cost, the stated-vs-stored counts, window verdicts, wall time and
    request counts per shared network (from livefetch.STATS).
    (2026-11-20, `jobs onboard`) pools: {city: pool rows} given in memory instead of the pool file; slug: the meta
    record `screen:<slug>` and the job key; ledger_key: the upkeep ledger key (default `screen:<slug>`); max_sites:
    at most this many distinct sites read this run (a later pass only retries those); deep: always read a site's
    linked happy-hour / specials pages and its menu page (discover.read_venue_sites); after_slice(result, sites):
    called in this thread after each slice is read (onboard keeps the pages its new deals cite).
    (2026-12-07, onboard.run_parallel) halt_if() -> a stop label or None, asked before each slice starts: several
    areas screened at once stop together (the usage limit, an operator's ceiling, the stop time).
    (2026-12-14, atlas/ask_read.py) screen_days: a site read this recently is not read again (default SCREEN_DAYS).
    piece: a context each slice runs in."""
    from .. import livefetch as lf
    from . import discover, layers, site_reason, watch
    con = store.connect()
    t0 = time.monotonic()
    spent = [0.0]
    lock = threading.Lock()
    log = open(log_path, "a") if log_path else None
    out: dict = {}
    for city in cities:
        sl = slug or _slug(city)
        pool = list((pools or {}).get(city) or []) if pools is not None else load_pool(city, pool_path)
        n_pool = len(pool)
        if sample:
            pool = random.Random(seed).sample(pool, min(sample, len(pool)))
        else:   # likelier offer posters first (bars and pubs before cafes): drinks asks improve first
            pool.sort(key=lambda p: (-(p.get("p_kind") or 0), p.get("rank") or 0))
        st = status(city, con, sl) or {"city": city, "started": store.now_iso()}
        # (2026-11-26, op68) the stored status is an earlier run's: its stop label is not this run's (LA's 11-25 "wall"
        # was printed again for a run that read its pool to the end)
        st.pop("stopped", None)
        st.pop("failed", None)      # (2026-12-22) an older run's strikes: two kept a site out for good
        res = st.setdefault("totals", {})
        res["pool"] = n_pool
        allowed: set | None = None       # (max_sites) the sites this run may read: chosen on the first pass
        city_t0 = time.monotonic()
        wall_base = float(res.get("wall_s") or 0)
        _load_missing(con, pool)
        for pass_no in range(PASSES):
            refused = refused_keys(con)     # grows as hosts refuse during the pass (read by the slices before fetching)
            todo, why = _pending(con, pool, st, watch.rest_skip(con), refused, screen_days)
            st["not_read"] = why
            if limit:
                todo = todo[:limit]
            if max_sites:
                if allowed is None:
                    allowed = set()
                    for p in todo:
                        if len(allowed) >= max_sites and p["_key"] not in allowed:
                            continue
                        allowed.add(p["_key"])
                todo = [p for p in todo if p["_key"] in allowed]
            # a recent failing website-check verdict is the screen's verdict too: no fetch
            now_iso = store.now_iso()
            fresh = []
            for p in todo:
                r = _VERDICT_REASON.get(p.get("_verdict") or "")
                if r:
                    _record_unread(con, city, p, r, now_iso)
                    res.setdefault("reasons", {})[r] = res.setdefault("reasons", {}).get(r, 0) + 1
                    res["verdict_reused"] = res.get("verdict_reused", 0) + 1
                else:
                    fresh.append(p)
            con.commit()
            if not fresh:
                break
            parts = _chunks(fresh, chunk)
            stop = threading.Event()
            why_stop: list[str] = []         # the limit that stopped the slices, named when it is hit

            def halt(why: str) -> None:
                with lock:
                    if not why_stop:
                        why_stop.append(why)
                stop.set()

            def work(part):
                with piece():            # (2026-12-26, onboard.beside) a job that needs the store alone goes between slices
                    return read(part)

            def read(part):
                if stop.is_set():
                    return None
                if llm.usage_latched():
                    # (2026-12-06) every later model call fails the same way: no slice is fetched for nothing
                    halt("usage_limit")
                    return None
                if lf.names_down():
                    halt("names_down")      # (2026-12-22) no site can be read or judged: all stay due
                    return None
                if lf.PACE_LOST:
                    halt("pace_file")
                    return None
                why_all = halt_if() if halt_if else None
                if why_all:
                    halt(str(why_all))
                    return None
                if wall_s and time.monotonic() - t0 > wall_s:
                    halt("wall")
                    return None
                if spent[0] >= usd_cap:
                    halt("usd_cap")
                    return None
                from . import jobs      # (review of #42) upkeep's own daily ceiling and run count, across runs
                if jobs.upkeep_room(store.connect(), start=True):
                    halt("upkeep_daily")
                    return None
                with lock:      # a host that refused an earlier slice is not asked again (refused_keys)
                    part = [p for p in part if _rest_key(p["_url"]) not in refused]
                if not part:
                    return None
                lat = sum(p["_lat"] for p in part) / len(part)
                lon = sum(p["_lon"] for p in part) / len(part)
                # (2026-11-27) only "City, ST" is used: from the cached labels around the point when they name it
                # (venues.area_city, offline), else the offline area label (review of #80: never a Nominatim lookup)
                try:
                    from . import venues as _venues
                    label = _venues.area_city(lat, lon)
                except Exception:  # noqa: BLE001 - the offline label below still answers
                    label = None
                if not label:
                    bits = [x.strip() for x in discover._area_label(lat, lon).split(",") if x.strip()]
                    label = ", ".join(bits[-2:]) if len(bits) >= 2 else (bits[0] if bits else city)
                now = discover._local_today(lat, lon)
                for left in range(LOCK_RETRIES, -1, -1):
                    sites: list[dict] = []
                    try:
                        r = discover.read_venue_sites([p["venue_id"] for p in part], f"screen:{sl}",
                                                      now.strftime("%Y-%m-%d"), now, label, (lat, lon), wall_s=CHUNK_WALL_S,
                                                      check_wall_s=CHECK_WALL_S, parallel=extract_parallel or modelpool.workers(), sites_out=sites,
                                                      deep=deep)
                        break
                    except Exception as ex:  # noqa: BLE001 - a failed slice is read again on the next pass or run
                        # (2026-12-21) nothing stays open on this thread's connection, and a slice the store's lock cut
                        # off is taken again now (before its model calls: ingest's own lock errors are retried there)
                        store.connect().rollback()
                        again = left and store.lock_error(ex) and not stop.is_set() and not (halt_if and halt_if())
                        print(f"  ! screen slice: {store.err(ex)}" + (": taken again" if again else ""), flush=True)
                        if not again:
                            return None
                with lock:
                    # refusals rest their host before the next slice starts (ex.map runs slices ahead of the
                    # loop that records them)
                    refused.update(_rest_key(s["url"]) for s in sites if reason_of(s, 0) == "refused")
                    spent[0] += r.get("cost_usd") or 0.0
                    # (review of #42) in the ledger as upkeep's spend, so it is reported and its daily ceiling sees it
                    from . import jobs
                    jobs.record_upkeep_spend(store.connect(), ledger_key or f"screen:{sl}", r.get("cost_usd") or 0.0)
                    print(f"  screen {city}: slice of {len(part)} venues, {r.get('sites')} sites, fetch {r.get('fetch_s')} s, "
                          f"{r.get('calls')} calls, {r.get('n_stored')} stored, ${spent[0]:.3f} so far, "
                          f"{time.monotonic() - t0:.0f} s", file=__import__('sys').stderr, flush=True)
                return part, r, sites

            with ThreadPoolExecutor(max(1, lanes)) as ex:
                for got in ex.map(work, parts):
                    if not got:
                        continue
                    part, r, sites = got
                    if after_slice:
                        after_slice(r, sites)
                    c = store.connect()
                    stored_by_venue: dict[str, int] = {}
                    ids = r.get("deal_ids") or []
                    for i in range(0, len(ids), 500):
                        q = ids[i:i + 500]
                        for row in c.execute(f"SELECT venue_id, COUNT(*) FROM deals WHERE deal_id IN "
                                             f"({','.join('?' * len(q))}) AND status='active' GROUP BY venue_id", q):
                            stored_by_venue[row[0]] = row[1]
                    now_iso = store.now_iso()
                    read_keys = set()
                    for s in sites:
                        key = discover._site_key(s["url"])
                        read_keys.add(key)
                        stored = sum(stored_by_venue.get(v, 0) for v in s["venue_ids"])
                        reason = reason_of(s, stored)
                        if reason is None and s.get("model_error"):
                            res["model_retry"] = res.get("model_retry", 0) + 1
                        if reason is None and limit_error(s.get("model_error")):
                            # the usage or a rate limit: not the site's doing, retried on a later pass or run and
                            # never counted towards 'failed' (two of those end a site's screen)
                            pass
                        elif reason is None and str(s.get("model_error") or "").startswith("ingest_error: OperationalError"):
                            # (2026-12-21) read, but our own store was locked when its rows were written: retried later,
                            # never counted towards 'failed'
                            res["store_locked"] = res.get("store_locked", 0) + 1
                        elif reason is None and s.get("own_wait"):
                            # (2026-12-07, review) its shared network had no room before the slice ended (our own
                            # queue; nothing was sent): read on a later pass or run, never counted towards 'failed'
                            res["own_wait"] = res.get("own_wait", 0) + 1
                            if lf.net_waits(s["url"]):         # (2026-12-26) ... or has had its requests of the day
                                res["net_day"] = res.get("net_day", 0) + 1
                        elif reason is None:
                            # the site told us nothing, or to wait: tried once more by this run's last pass, then
                            # asked again on the one schedule (AGAIN_D)
                            if throttled(s):
                                res["throttled"] = res.get("throttled", 0) + 1
                            if pass_no == PASSES - 1:
                                reason = "failed"
                        if reason == "refused":
                            with lock:
                                refused.add(_rest_key(s["url"]))
                        if reason:
                            _write(c, city, s, reason, stored_by_venue, now_iso)
                            res.setdefault("reasons", {})[reason] = res.setdefault("reasons", {}).get(reason, 0) + 1
                            res["sites_read"] = res.get("sites_read", 0) + 1
                        else:
                            site_reason.keep(c, s, now_iso)
                            res["retry"] = res.get("retry", 0) + 1
                        if log:
                            log.write(json.dumps({"city": city, "url": s["url"], "venues": s["venue_ids"],
                                                  "code": s["code"], "error": (s.get("error") or "")[:80],
                                                  "reason": reason, "stored": stored, "at": now_iso,
                                                  "pages": [{k: x for k, x in pg.items() if k != "blocks"}
                                                            for pg in s.get("pages") or []]}) + "\n")
                    # venues of the slice no site read covered: their website check failed (or none was due in time)
                    for p in part:
                        if p["_key"] in read_keys:
                            continue
                        v = c.execute("SELECT (SELECT value FROM venue_facts z WHERE z.venue_id=venues.venue_id AND "
                                      "z.field='site_check' AND z.release=venues.website ORDER BY z.at DESC LIMIT 1) "
                                      ", website FROM venues WHERE venue_id=?", (p["venue_id"],)).fetchone()
                        rr = _VERDICT_REASON.get((v[0] if v else None) or "")
                        if rr:
                            _record_unread(c, city, p, rr, now_iso)
                            res.setdefault("reasons", {})[rr] = res.setdefault("reasons", {}).get(rr, 0) + 1
                        elif p["venue_id"] in layers.OWN_WAITS:
                            # (2026-12-07) its website check was never sent (our own queue for its shared network):
                            # asked again later, never counted towards 'failed'
                            layers.OWN_WAITS.discard(p["venue_id"])
                            res["own_wait"] = res.get("own_wait", 0) + 1
                            if v and v[1] and lf.net_waits(v[1]):
                                res["net_day"] = res.get("net_day", 0) + 1
                        elif v and v[0] == "fail:busy" and pass_no == PASSES - 1:     # throttled or slow: as above
                            _record_unread(c, city, p, "failed", now_iso)
                            res.setdefault("reasons", {})["failed"] = res.setdefault("reasons", {}).get("failed", 0) + 1
                        else:                                   # no check, no read: nothing was asked
                            res["unchecked_retry"] = res.get("unchecked_retry", 0) + 1
                    for k in ("calls", "n_found", "n_stored", "pages", "stated", "covered_first", "covered",
                              "deep_pages"):
                        res[k] = res.get(k, 0) + int(r.get(k) or 0)
                    res["cost_usd"] = round(res.get("cost_usd", 0.0) + (r.get("cost_usd") or 0.0), 4)
                    for k, n in (r.get("windows") or {}).items():
                        res.setdefault("windows", {})[k] = res.setdefault("windows", {}).get(k, 0) + n
                    for k, n in (r.get("dropped") or {}).items():
                        res.setdefault("dropped", {})[k] = res.setdefault("dropped", {}).get(k, 0) + n
                    res["wall_s"] = round(wall_base + time.monotonic() - city_t0, 1)
                    st["requests"] = _net_report(lf)
                    _save_status(c, city, st, sl)
                    if log:
                        log.flush()
                    if llm.usage_latched():
                        halt("usage_limit")
            if stop.is_set():
                st["stopped"] = why_stop[0] if why_stop else "stopped"
                break
        st["requests"] = _net_report(lf)
        _save_status(con, city, st, sl)
        out[city] = st
        if (wall_s and time.monotonic() - t0 > wall_s) or spent[0] >= usd_cap or llm.usage_latched():
            break
    if log:
        log.close()
    return out


def _load_missing(con, pool: list[dict]) -> int:
    """Pool venues the graph does not hold yet: load the map tiles around them from the local OSM extract
    (venues.ensure_venues; no Overpass wait beyond its timeout). Overture-only venues come with the layers, not here."""
    from . import venues
    ids = [p["venue_id"] for p in pool]
    have: set[str] = set()
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        have.update(r[0] for r in con.execute(f"SELECT venue_id FROM venues WHERE venue_id IN ({','.join('?' * len(part))})",
                                              part))
    tiles: dict[str, dict] = {}
    for p in pool:
        if p["venue_id"] not in have and p["venue_id"].split("/")[0] in ("node", "way", "relation"):
            tiles.setdefault(venues.tile_of(p["lat"], p["lon"]), p)
    for p in tiles.values():
        try:
            venues.ensure_venues(p["lat"], p["lon"], 100, timeout_s=10)
        except Exception as ex:  # noqa: BLE001 - the venue stays "not in map"
            print(f"  ! screen map load: {type(ex).__name__}: {str(ex)[:100]}", flush=True)
    return len(tiles)


def _net_report(lf) -> dict:
    """Requests per shared network (the busiest 12 /24s), the busiest hosts, and refusals by network and status."""
    with lf._NET_LOCK:
        net = dict(lf.STATS["net"])
        host = dict(lf.STATS["host"])
        ref = dict(lf.STATS["refused"])
        thr = dict(lf.STATS.get("throttled") or {})
    top = sorted(net.items(), key=lambda x: -x[1])[:12]
    return {"total": sum(net.values()), "networks": len(net), "top_networks": top,
            "hosts": len(host), "max_per_host": max(host.values(), default=0),
            "top_hosts": sorted(host.items(), key=lambda x: -x[1])[:5], "refused": ref,
            "throttled": thr}
