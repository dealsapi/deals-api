"""`jobs catch-up` (2026-11-27; docs/DECISIONS.md "Pacing limits removed"; docs/LIMITS.md).

The owner, 2026-11-27: "I'd rather run out of usage on my fixed price subscription than stall progress for 5 to 6
weeks." Before this, every model reading a refresh run did not reach (past `--usd`, the wall, the page-set cap, a
failed call) waited for the NEXT morning's run, which had its own caps: a backlog moved N pages a morning. This job
drains it from page text already stored, with many model calls at once, until nothing is left, and never fetches.

What it reads (each only while the stored body is the page's CURRENT version: page_raw.page_hash =
page_watch.page_hash, and the site last showed that version (page_watch.checked_at) at most MAX_AGE_H ago, so nothing
is decided on a page the site has since changed or on a stale read):
  1. page-set reads (atlas/page_set.py) of deal pages that wait for one: needs_extract (carried over at a cap, a failed
     or malformed answer), a requested re-read (page_reread), a page-set absence whose second read is due, and with
     --all-pages every deal page whose current version no page-set read has judged (whole-store re-extraction; needs
     ATLAS_PAGE_RAW=all on the refresh to have every page's body);
  2. snippet extractions of watched pages with no stored deal that wait for one (needs_extract / a re-read): the
     refresh's own noise-filtered offer blocks, then discover.ingest, as the refresh does;
  3. rolling specials lists read on the venue's own today (atlas/rolling.py), whose entries never read on their site
     get their model reading (the parser's own cache makes a second pass over the same read cost nothing);
  4. then `tiers --no-fetch` (store only).
Each page is decided by the refresh's own code (refresh._page_set_read, page_set.read_page, rolling.run), so every
correctness gate is the refresh's: the doubt holds, two page-set absences a gap apart before a retirement, the
sibling checks, owner decisions, the page-set trial while one is armed (page_set.max_pages), and the store-only guard
(no socket, no networked subprocess; model calls allowed).

(review of #84) A page-set decision made here is dated when the site last showed the body (page_watch.checked_at),
not when catch-up runs, and a second read is due only if that time is MISS_GAP_H after the first absence: the two
absences of a retirement are two looks at the site a gap apart, never one stored body read twice.

Concurrency: the model calls of a batch are made first, modelpool.workers() at once, with no lock held; then the batch
is written page by page under refresh:lock (marked by="catch-up"), each page checked first to be still the version
that was read and still waiting for this reading. A job that wants the lock meanwhile (a refresh, the audit, a hand
rescreen) sets meta refresh:want and catch-up yields after the page it is writing (refresh.take_lock); catch-up never
takes the lock while such a want stands. So catch-up runs beside the morning refresh or an onboarding: it sends no
request to any site, so the one-fetching-job rule and every per-host limit are untouched.

Stops: nothing left (one run) or, with --loop, sleeps idle_s and looks again; modelpool.Guard (FAIL_STOP failed or
malformed answers in a row, or the subscription's usage limit) ends the run, loop or not, with no retry spin; an
operator's --max-pages; upkeep's hand-set daily ceilings if any. Resumable: every page's state is in the store, so a
stopped run simply leaves pages for the next one. (C41, 2026-11-30) A page decided is read at most once per run (one
run: by URL; --loop: by URL and stored body hash, so a page is read again only once its body changed); (review of #96)
a page whose read failed is tried once more in the same run (FAILED_TRIES 2 reads in all), then waits for the next run
(before: also every FAILED_RETRY_S in --loop, removed)."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

from . import modelpool, page_set, store

MAX_AGE_H = page_set.RAW_KEEP_H   # a body the site last showed longer ago than this (72 h) is not decided on
BATCH_PER_WORKER = 4      # pages a batch per model worker (the write window stays short)
LOCK_WAIT_S = 1800.0      # one run: a batch waits this long at most for a running refresh's lock, then the run stops
FAILED_TRIES = 2          # (review of #96, C41) a page whose read failed is tried once more in the same run, no more


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _second_read_due(d: dict, seen_at: str) -> bool:
    """refresh._page's rule: a row a page-set read left out is read again once MISS_GAP_H has passed. (review of #84)
    Measured at seen_at, the time the stored body was last confirmed on the site (page_watch.checked_at), not at the
    clock: a body last fetched at the first absence is not a second look at the page, however late it is read. Pure."""
    from . import refresh
    if not (str(d.get("r_how") or "") in page_set.HELD_HOWS and d.get("r_verdict") == "absent"):
        return False
    if d.get("r_how") == page_set.ABSENT_HOW:
        return page_set._gap_ok({"r_misses": d.get("r_misses"), "r_last_miss": d.get("r_last_miss"),
                                 "r_first_miss": d.get("r_first_miss")}, seen_at, refresh.MISS_GAP_H)
    if d.get("r_how") == page_set.HELD_EMPTY_HOW:
        return page_set._gap_ok({"r_misses": 1, "r_last_miss": d.get("r_verdict_at")}, seen_at, refresh.MISS_GAP_H)
    return False


_ROWS_SQL = ("SELECT w.url, w.owner, w.page_hash, w.needs_extract, w.checked_at, t.ps_hash, t.read_at, "
             "(t.page_hash = w.page_hash) AS current FROM page_watch w JOIN page_raw t ON t.url = w.url "
             "WHERE w.scope='venue' AND w.owner IS NOT NULL AND COALESCE(w.outcome, '') != 'screened_none'")
_LINKED_SQL = ("SELECT d.*, r.url AS r_url, r.verdict AS r_verdict, r.how AS r_how, r.page_hash AS r_hash, "
               "r.misses AS r_misses, r.first_miss_at AS r_first_miss, r.last_miss_at AS r_last_miss, "
               "r.verdict_at AS r_verdict_at FROM deal_refresh r JOIN deals d USING(deal_id) "
               "WHERE d.status='active' AND r.blocked IS NULL AND r.url = ?")


def _classify(r, deals: list, forced: bool, ps_on: bool, all_pages: bool, cut: str):
    """("ps" | "sn", why) for a page catch-up reads now, ("wait", why) for one it leaves, None for nothing to do."""
    seen_at = str(r["checked_at"] or "")
    due2 = ps_on and bool(seen_at) and any(_second_read_due(d, seen_at) for d in deals)
    want_all = all_pages and ps_on and deals and r["ps_hash"] != r["page_hash"]
    if not (r["needs_extract"] or forced or due2 or want_all):
        return None
    if not r["current"]:
        return ("wait", "page_changed_since")         # its newer read queued its own extraction (kept by that run)
    if seen_at < cut:
        return ("wait", "read_too_old")
    if deals and ps_on:
        return ("ps", "reread" if forced else "needs_extract" if r["needs_extract"] else
                "second_read" if due2 else "all_pages")
    if not deals and (r["needs_extract"] or forced):
        return ("sn", "reread" if forced else "needs_extract")
    return None


def _local_date(lat, lon, iso: str | None = None):
    """The venue's local date now (iso None) or at the time `iso`. Offline (venues.tz_of)."""
    try:
        from zoneinfo import ZoneInfo
        from . import venues
        tz = ZoneInfo(venues.tz_of(lat, lon))
    except Exception:  # noqa: BLE001 - as discover._local_today: a UTC offset from the longitude
        tz = timezone(timedelta(hours=round(float(lon) / 15)))
    t = _now() if not iso else datetime.fromisoformat(str(iso))
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return t.astimezone(tz).date()


def _rolling_items(con, now: datetime, skip: set) -> list[dict]:
    """Rolling specials lists (and home-page today blocks) whose stored body is current and was read on the venue's
    own today. (review of #84) The day is the VENUE's local date, not the UTC date: a list read at 21:00 in San Diego
    is stored on the next UTC day and must not be taken for that day's list, nor one read at 20:00 UTC (a list read
    in New York before the UTC day turns) missed."""
    since = (now - timedelta(hours=36)).isoformat(timespec="seconds")
    out = []
    for r in con.execute("SELECT p.url, p.owner, t.page_hash, t.read_at, v.lat, v.lon FROM rolling_page p "
                         "JOIN page_raw t ON t.url = p.url JOIN page_watch w ON w.url = p.url "
                         "JOIN venues v ON v.venue_id = p.owner WHERE p.kind IN ('list', 'today') AND "
                         "t.page_hash = w.page_hash AND COALESCE(t.read_at, '') >= ?", (since,)):
        if (r[0], r[2]) in skip or (r[0], r[2], r[3]) in skip or r[4] is None:
            continue
        if _local_date(r[4], r[5], r[3]) == _local_date(r[4], r[5]):
            out.append({"url": r[0], "owner": r[1], "page_hash": r[2], "read_at": r[3], "why": "rolling",
                        "forced": False})
    return out


def backlog(con, all_pages: bool = False, now: datetime | None = None, failed: set | None = None) -> dict:
    """{"ps": [item], "sn": [item], "rolling": [item], "waiting": {why: n}}: what catch-up would read now, oldest read
    first. An item: {url, owner, why, forced, page_hash, read_at, checked_at}. failed: urls or (url, page_hash) pairs
    this run leaves alone. Reads only."""
    from . import refresh, rolling
    now = now or _now()
    cut = (now - timedelta(hours=MAX_AGE_H)).isoformat(timespec="seconds")
    linked = refresh._linked(con)
    rereads = refresh.rereads_pending(con)
    failed = failed or set()
    out: dict = {"ps": [], "sn": [], "rolling": [], "waiting": {}}

    def wait(why):
        out["waiting"][why] = out["waiting"].get(why, 0) + 1
    ps_on = page_set.on()
    for r in con.execute(_ROWS_SQL + " ORDER BY COALESCE(t.read_at, '')").fetchall():
        u = r["url"]
        if u in failed or (u, r["page_hash"]) in failed:
            wait("read_this_run")
            continue
        c = _classify(r, linked.get(u, []), u in rereads, ps_on, all_pages, cut)
        if c is None:
            continue
        if c[0] == "wait":
            wait(c[1])
            continue
        out[c[0]].append({"url": u, "owner": r["owner"], "forced": u in rereads, "page_hash": r["page_hash"],
                          "read_at": r["read_at"], "checked_at": r["checked_at"], "why": c[1]})
    if rolling.on():
        out["rolling"] = _rolling_items(con, now, failed)
    return out


def _still_wanted(con, item: dict, all_pages: bool) -> bool:
    """(review of #84) Just before a page is written: is it still waiting for what it was taken for, at the same
    version? A refresh (or an earlier batch) that decided the page meanwhile, or a newer read, makes the answer moot."""
    if item.get("kind") == "rolling":
        r = con.execute("SELECT t.page_hash = w.page_hash, v.lat, v.lon FROM page_raw t JOIN page_watch w ON "
                        "w.url = t.url JOIN venues v ON v.venue_id = ? WHERE t.url = ? AND t.page_hash = ?",
                        (item["owner"], item["url"], item["page_hash"])).fetchone()
        return bool(r and r[0] and _local_date(r[1], r[2], item.get("read_at")) == _local_date(r[1], r[2]))
    r = con.execute(_ROWS_SQL + " AND w.url = ?", (item["url"],)).fetchone()
    if not r or r["page_hash"] != item["page_hash"]:
        return False
    deals = [dict(x) for x in con.execute(_LINKED_SQL, (item["url"],))]
    forced = con.execute("SELECT 1 FROM page_reread WHERE url=? AND done_at IS NULL", (item["url"],)).fetchone()
    cut = (_now() - timedelta(hours=MAX_AGE_H)).isoformat(timespec="seconds")
    c = _classify(r, deals, bool(forced), page_set.on(), all_pages, cut)
    return bool(c and c[0] == item.get("kind"))


def _still_current(con, item: dict) -> str | None:
    raw = page_set.current_raw(con, item["url"])
    if raw is None:
        return None
    r = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (item["url"],)).fetchone()
    return raw if r and r[0] == item["page_hash"] else None


def _prepare(con, item: dict) -> dict | None:
    """What the model call of one page needs, read in the main thread (venue, page body, quotes, the rolling skip)."""
    from . import discover, refresh, rolling
    raw = _still_current(con, item)
    if raw is None:
        return None
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (item["owner"],)).fetchone()
    if not v:
        return None
    local = discover._local_today(v["lat"], v["lon"])
    t = {"url": item["url"], "owner": item["owner"], "held": False, "reread": False, "forced": item["forced"],
         "scope": "venue"}
    prep = {"item": item, "t": t, "venue": dict(v), "raw": raw, "local": local}
    if item.get("kind") == "rolling":
        roll = rolling.on_read(con, t, raw)
        if not roll:
            return None
        prep["roll"] = roll
        return prep
    roll = rolling.on_read(con, t, raw) if rolling.on() else None
    if roll and roll.get("kind") == "list":
        prep["skip_rolling_list"] = True      # the parser reads it (refresh._page: no page-set read of a list)
        return prep
    if item.get("kind") == "sn":
        nb = refresh.watch.normalise(raw)
        quotes = [d["r_quote"] for d in refresh._linked(con).get(item["url"], []) if d.get("r_quote")]
        if item["forced"]:
            kept, _ = refresh.noise_filter(nb, nb, raw, None, [])
            kept = rolling.outside(roll, kept, nb) or list(range(len(nb)))
        else:
            kept, _ = refresh.noise_filter(nb, nb, raw, None, quotes)
            kept = rolling.outside(roll, kept, nb)
        if not kept:
            prep["nothing"] = True
            return prep
        prep["snippet"] = refresh.snippet(kept, nb)
        prep["label"] = discover._area_label(v["lat"], v["lon"], network=False)
        return prep
    skip = sorted(roll["skip"]) if roll else []
    rows = [r for r in page_set.page_rows(con, item["url"]) if r["deal_id"] not in set(skip)]
    prep["gate"] = {"page_set": item["why"], "page_hash": item["page_hash"], "skip": skip}
    prep["keep"] = [r.get("r_quote") for r in rows if r.get("status") == "active"]
    prep["blocks"] = page_set.page_blocks(raw)
    return prep


def _model(prep: dict):
    """The model calls of one prepared page (a worker thread; no DB, no write, no fetch)."""
    from . import discover
    if prep.get("nothing") or prep.get("skip_rolling_list") or prep.get("roll") is not None:
        return None
    if "snippet" in prep:
        sn = {"venue": prep["venue"], "venue_id": prep["venue"]["venue_id"], "url": prep["item"]["url"],
              "text": prep["snippet"]}
        return {"rows": discover._extract_rows([sn], prep["label"], prep["local"], "refresh")}
    cache = page_set.recording_asker()
    page_set.read(prep["venue"], prep["item"]["url"], prep["blocks"], prep["local"], prep["keep"], asker=cache)
    return {"asker": cache.replay}


def _new_res() -> dict:
    """The counters the refresh's write paths add to (refresh._run's res). (review of #84) With `deals` empty, every
    page-set write that confirmed or retired a row raised KeyError('confirmed') and was rolled back."""
    return {"calls": 0, "cost_usd": 0.0, "n_stored": 0, "extract_failed": 0,
            "rereads": {"asked": 0, "queued": 0, "done": 0, "unreadable": 0, "not_done": 0, "held_changed": 0},
            "deals": {"confirmed": {}, "absent_first": 0, "absent_again": 0, "expired": 0, "unread": 0,
                      "pages_with_deals": 0},
            "triggers": {"pages_changed": 0, "before": 0, "after": 0, "dropped": {}, "pending_retry": 0},
            "held": {"checked": 0, "baseline": 0, "changed": 0, "triggers": 0, "enrolled": 0, "reread": 0,
                     "reread_no_offer_block": 0},
            "page_set": {}}


def _write(con, prep: dict, got, res: dict, room, spend, guard, out: dict) -> bool:
    """Write one page from its answers (the refresh's own code paths). True when the page's reading was done."""
    from .. import livefetch as lf
    from . import discover, refresh, rolling, tiers, watch
    item, t, raw = prep["item"], prep["t"], prep["raw"]
    if prep.get("roll") is not None:
        r = rolling.run(con, [(prep["roll"], raw)], room=room, spend=spend, extract=True)
        out["rolling"] = out.get("rolling", 0) + 1
        res["calls"] += r.get("calls", 0)
        return True
    if prep.get("skip_rolling_list"):
        out["skipped_rolling_list"] = out.get("skipped_rolling_list", 0) + 1
        return True
    if prep.get("nothing"):
        watch.mark_extracted(con, item["url"])
        if item["forced"]:
            refresh._reread_done(con, item["url"], "catch-up: no offer block on the stored read", [])
        out["no_offer_block"] = out.get("no_offer_block", 0) + 1
        return True
    if "snippet" in prep:
        rows, meta = (got or {}).get("rows") or discover._extract_rows(
            [{"venue": prep["venue"], "venue_id": prep["venue"]["venue_id"], "url": item["url"],
              "text": prep["snippet"]}], prep["label"], prep["local"], "refresh")
        res["calls"] += 1
        spend(float(meta.get("cost_usd") or 0))
        if meta.get("error"):
            guard.fail(meta.get("error"))
            if item["forced"]:
                refresh._reread_try(con, item["url"], f"catch-up extraction error: {meta.get('error')}", fail=True)
            return False
        guard.ok()
        n, ids = 0, set()
        if rows:
            lf.CACHE.put(lf.Page(item["url"], 200, item["url"], raw, time.time(), 0.0, content_type="text/html"))
            con.commit()
            v = prep["venue"]
            ing = discover.ingest("refresh", rows, scope="venue", today=prep["local"].strftime("%Y-%m-%d"),
                                  centre=(v["lat"], v["lon"]), expire=False, capture=False)
            n = int(ing.get("n_stored") or 0)
            ids = set(ing.get("deal_ids") or ())
            res["n_stored"] += n
        watch.mark_extracted(con, item["url"])
        if item["forced"]:
            refresh._reread_done(con, item["url"], f"catch-up extracted: {len(rows or [])} rows, {n} stored", [])
        out["snippet_done"] = out.get("snippet_done", 0) + 1
        return True
    po = refresh._page_set_read(con, t, raw, prep["gate"], res, None, tiers, room, spend, {},
                                asker=(got or {}).get("asker"), seen_at=item.get("checked_at"))
    refresh._guard_note(guard, po)
    if po and not po.get("error"):
        out["page_set_done"] = out.get("page_set_done", 0) + 1
        return True
    out.setdefault("page_set_errors", {})
    k = str((po or {}).get("error") or "none").split(":")[0][:40]
    out["page_set_errors"][k] = out["page_set_errors"].get(k, 0) + 1
    return False


def _wanted_by_other(con) -> bool:
    """A job waiting for refresh:lock (refresh.take_lock's meta refresh:want, from a live process)."""
    from . import refresh
    r = con.execute("SELECT v FROM meta WHERE k=?", (refresh.WANT_KEY,)).fetchone()
    if not r:
        return False
    try:
        w = json.loads(r[0])
    except (TypeError, ValueError):
        return False
    return w.get("pid") != os.getpid() and refresh._pid_alive(w.get("pid"))


def _write_lock(con, wait_s: float | None = LOCK_WAIT_S) -> bool:
    """refresh:lock for one batch's writes (by="catch-up"), waiting while another job holds it or wants it. wait_s
    None (--loop): as long as that job runs (its lock is kept fresh by its heartbeat; a crashed one goes stale)."""
    from . import refresh, watch
    deadline = None if wait_s is None else time.monotonic() + wait_s
    while True:
        refresh._clear_dead_holder(con)
        if not _wanted_by_other(con) and watch._lock(con, refresh.LOCK_KEY, stale_s=refresh.LOCK_STALE_S,
                                                     by="catch-up"):
            return True
        if deadline is not None and time.monotonic() > deadline:
            return False
        time.sleep(5.0 if deadline is None or deadline - time.monotonic() > 5 else 0.2)


def _unlock(con) -> None:
    r = con.execute("SELECT v FROM meta WHERE k='refresh:lock'").fetchone()
    try:
        mine = r and json.loads(r[0]).get("by") == "catch-up" and json.loads(r[0]).get("pid") == os.getpid()
    except (TypeError, ValueError, AttributeError):
        mine = False
    if mine:
        con.execute("DELETE FROM meta WHERE k='refresh:lock'")
    con.commit()


def run(con=None, all_pages: bool = False, workers: int | None = None, max_pages: int | None = None,
        do_rolling: bool = True, do_tiers: bool = True, dry_run: bool = False, loop: bool = False,
        idle_s: float = 300.0, lock_wait_s: float = LOCK_WAIT_S, max_idle: int | None = None) -> dict:
    """Drain the backlogs (module doc). Returns the run's counts (also meta catchup:last). max_idle (tests): with
    loop, stop after this many idle sleeps."""
    from . import jobs, refresh
    con = con or store.connect()
    # (review of #84) one catch-up at a time: a one-off run (the morning script's step) beside a live `--loop` would ask
    # the model for the same pages twice (the second write is refused by _still_wanted, the calls are wasted)
    r = con.execute("SELECT v FROM meta WHERE k='catchup:running'").fetchone()
    try:
        other = json.loads(r[0]).get("pid") if r else None
    except (TypeError, ValueError):
        other = None
    if not dry_run and other and other != os.getpid() and refresh._pid_alive(other):
        return {"stopped": f"another catch-up is running (pid {other})", "pages": 0}
    if not dry_run:
        con.execute("INSERT OR REPLACE INTO meta VALUES ('catchup:running', ?)",
                    (json.dumps({"pid": os.getpid(), "at": store.now_iso(), "loop": loop}),))
        con.commit()
    try:
        return _run(con, all_pages, workers, max_pages, do_rolling, do_tiers, dry_run, loop, idle_s, lock_wait_s,
                    max_idle)
    finally:
        if not dry_run:
            con.execute("DELETE FROM meta WHERE k='catchup:running' AND json_extract(v, '$.pid') = ?", (os.getpid(),))
            con.commit()


def _run(con, all_pages, workers, max_pages, do_rolling, do_tiers, dry_run, loop, idle_s, lock_wait_s, max_idle):
    from . import jobs
    n_workers = max(1, workers or modelpool.workers())
    guard = modelpool.Guard()
    done: set = set()         # (url, page_hash[, read_at]) handled with nothing left to do here (a rolling list...)
    idles = 0
    out: dict = {"started": store.now_iso(), "workers": n_workers, "passes": 0, "pages": 0, "stopped": None,
                 "calls": 0, "cost_usd": 0.0, "n_stored": 0, "idle_sleeps": 0}
    res = _new_res()

    def spend(c):
        res["cost_usd"] += c
        jobs.record_upkeep_spend(con, "catch-up", c)

    def room(start: bool = True):
        return guard.room() or jobs.upkeep_room(con, start=start)

    def key(it):
        return (it["url"], it["page_hash"], it["read_at"]) if it.get("kind") == "rolling" else (it["url"], it["page_hash"])
    # (C41, 2026-11-30) a page is read at most once per run (one run: by URL; --loop: by URL and stored body hash, so
    # a page is read again only when its body changed). Before, a page whose read left a linked row alone (a row
    # deal_refresh links here whose evidence is elsewhere, or "its refresh link is another page") stayed "second read
    # due" and was read again on every pass: 506 reads of one page in the review of #95's harness.
    # (review of #96) ... except that a read that FAILED (no usable answer: a timeout, a malformed answer, an error
    # in the call) gets one more try in the same run, as before C41: a transient failure does not wait a day for the
    # next refresh. At most FAILED_TRIES reads of a page a run (a body hash in --loop); a page decided is done at once.
    read_once: set = set()
    tries: dict = {}

    def once(it):
        return key(it) if loop else ((it["url"], it["read_at"]) if it.get("kind") == "rolling" else it["url"])

    def failed_try(it):
        k = once(it)
        tries[k] = tries.get(k, 0) + 1
        if tries[k] >= FAILED_TRIES:
            read_once.add(k)
    while True:
        bl = backlog(con, all_pages=all_pages, failed=done | read_once)
        cap = page_set.max_pages(con)
        ps = bl["ps"] if cap is None else bl["ps"][:cap]
        items = ([dict(i, kind="ps") for i in ps] + [dict(i, kind="sn") for i in bl["sn"]] +
                 ([dict(i, kind="rolling") for i in bl["rolling"]] if do_rolling else []))
        # the hard guard, whatever backlog's own exclusions do
        items = [i for i in items if once(i) not in read_once]
        if max_pages is not None:
            items = items[:max(0, max_pages - out["pages"])]
        if dry_run:
            return {"dry_run": True, "page_set": len(bl["ps"]), "page_set_now": len(ps), "page_set_cap": cap,
                    "snippet": len(bl["sn"]), "rolling": len(bl["rolling"]), "waiting": bl["waiting"],
                    "trial": page_set.trial_state(con)}
        out["waiting"] = bl["waiting"]
        if not items:
            if not loop or (max_pages is not None and out["pages"] >= max_pages):
                out["stopped"] = out["stopped"] or ("nothing left" if not loop else "--max-pages reached")
                break
            if max_idle is not None and idles >= max_idle:
                out["stopped"] = "idle limit (tests)"
                break
            page_set.prune_raw(con)
            con.commit()
            idles += 1
            out["idle_sleeps"] = idles
            time.sleep(idle_s)
            continue
        out["passes"] += 1
        progress = 0
        for i in range(0, len(items), n_workers * BATCH_PER_WORKER):
            why = room(start=False)
            if why:
                out["stopped"] = why
                break
            batch = []
            for it in items[i:i + n_workers * BATCH_PER_WORKER]:
                p = _prepare(con, it)
                if p is None:
                    done.add(key(it))
                    continue
                batch.append(p)
            con.commit()
            answers = modelpool.map_calls(_model, batch, n_workers, guard=guard, before=lambda _p: room(start=False))
            if not _write_lock(con, None if loop else lock_wait_s):
                out["stopped"] = "a refresh held refresh:lock past the wait"
                break
            try:
                for p, a in zip(batch, answers):
                    if _wanted_by_other(con):
                        # (review of #84) a refresh (or the audit, a rescreen) is waiting: yield after this page; the
                        # rest of the batch stays in the backlog with its answers unused
                        out["yielded"] = out.get("yielded", 0) + 1
                        break
                    if isinstance(a, Exception):
                        guard.fail(f"{type(a).__name__}: {a}")
                        if once(p["item"]) not in read_once:
                            failed_try(p["item"])     # (review of #96) a call that raised is a failed read, not "never asked"
                        continue
                    if a is None and not (p.get("nothing") or p.get("skip_rolling_list") or p.get("roll") is not None):
                        # never asked (the guard or a hand cap stopped it): left for the next run
                        continue
                    if once(p["item"]) in read_once:
                        out["reread_refused"] = out.get("reread_refused", 0) + 1   # C41: never reached by design
                        continue
                    raw_now = _still_current(con, p["item"])
                    if raw_now is None or raw_now != p["raw"] or not _still_wanted(con, p["item"], all_pages):
                        read_once.add(once(p["item"]))     # its answer is spent: not taken again this run
                        out["changed_meanwhile"] = out.get("changed_meanwhile", 0) + 1
                        continue
                    try:
                        ok = _write(con, p, a, res, room, spend, guard, out)
                    except Exception as ex:  # noqa: BLE001 - one page's write; the rest of the batch goes on
                        con.rollback()
                        ok = False
                        out.setdefault("write_errors", {})
                        k = f"{type(ex).__name__}: {str(ex)[:80]}"
                        out["write_errors"][k] = out["write_errors"].get(k, 0) + 1
                        print(f"  ! catch-up write {p['item']['url']}: {k}", flush=True)
                    con.commit()
                    out["pages"] += 1
                    if ok:
                        read_once.add(once(p["item"]))     # decided: never read again this run (C41)
                    else:
                        failed_try(p["item"])
                    if ok:
                        progress += 1
                        if p.get("skip_rolling_list") or p.get("roll") is not None:
                            done.add(key(p["item"]))   # nothing here changes such a page's state: not taken again
            finally:
                _unlock(con)
            if guard.room():
                out["stopped"] = guard.room()
                break
        if out["stopped"]:
            break
        if not progress and not loop and not out.get("yielded") and all(k in read_once for k in tries):
            # (review of #96) a pass whose pages all failed still gives each its one retry (one more pass at most)
            out["stopped"] = "no progress this pass (every page left failed or changed)"
            break
    if not dry_run:
        try:
            out["page_raw_pruned"] = page_set.prune_raw(con)
            con.commit()
        except Exception as ex:  # noqa: BLE001 - reported
            out["page_raw_pruned"] = f"{type(ex).__name__}: {str(ex)[:80]}"
    if do_tiers and not dry_run:
        from . import tiers
        try:
            t = tiers.backfill(con, fetch=False)
            out["tiers"] = {k: t.get(k) for k in ("deals", "changed")}
        except Exception as ex:  # noqa: BLE001 - reported
            out["tiers"] = {"error": f"{type(ex).__name__}: {str(ex)[:160]}"}
    out.update(calls=res["calls"], cost_usd=round(res["cost_usd"], 4), n_stored=res["n_stored"],
               page_set=res.get("page_set"), rereads=res.get("rereads"), model_failures=guard.failures,
               finished=store.now_iso())
    con.execute("INSERT OR REPLACE INTO meta VALUES ('catchup:last', ?)", (json.dumps(out, default=str),))
    con.commit()
    return out


def cli(a) -> int:
    out = run(all_pages=a.all_pages, workers=a.workers, max_pages=a.max_pages, do_rolling=not a.no_rolling,
              do_tiers=not a.no_tiers, dry_run=a.dry_run, loop=a.loop, idle_s=a.idle_s)
    print(json.dumps(out, default=str))
    # exit 3: stopped by the subscription's usage limit or a lock wait (restart later); 0 otherwise (another catch-up
    # running is not a failure)
    return 0 if not str(out.get("stopped") or "").startswith(("model usage limit", "a refresh held")) else 3
