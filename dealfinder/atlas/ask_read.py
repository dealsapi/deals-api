"""Read on ask (2026-12-14; docs/DECISIONS.md "Read on ask").

An ask is still answered from the store alone, at once. What changes: when an ask (deals_near, /v2/deals, the MCP
tools, get_object on a Venue) touches a venue whose own website we have not read (venue state `not_yet_checked`), or
read longer ago than DAYS (`checked_none`, or `unreadable` because our read failed), and that has no stored deal, a
background read of that site is queued. The answer says so (trace `read_on_ask`, and `say` when the ask named the
venue) and the next ask serves what the read stored: new rows join the graph read through the store's change marker
(search._changed_since), and the site-read indexes are rebuilt when a read ends.

The read is the onboarding screen for those venues (screen.run, deep: home page plus its happy-hour / specials /
menu pages from the links and the sitemap, the stated-vs-stored check, ingest's checks, the row check), so every crawl
rule holds exactly as for `jobs onboard` (docs/CRAWL-RULES.md: honest User-Agent, robots.txt on every hop, the opt-out
list, per-host pace and Crawl-delay, the per-/24 slot, the refusal ladder, no challenge solving). Its verdicts are
onboarding's (page_watch rows), so the morning refresh keeps a site that posts offers fresh from then on.

Bounds: at most PER_ASK new sites queued per ask (a venue the ask names first, then the nearest), QUEUE_MAX waiting,
LANES sites read at once by one worker thread, a site tried in the last RETRY_H hours never queued again (in memory
and in table ask_read, so a restart does not re-read), and upkeep's daily ceilings (jobs.upkeep_room) and the model's
usage latch as for every screen. While another fetching job holds the morning lock or refresh:lock
(onboard.morning_busy) nothing is fetched: the queue waits, polled every POLL_S, and the answer says so. The lock is
not taken (a read on ask must never keep the morning job from starting).

On only in a serving process (serve.start_atlas or the stdio MCP server calls serve()), so a library call, a test
or an eval run never fetches: ATLAS_ASK_READ (default on; off in public mode, DEALFINDER_PUBLIC=1, where it also
needs DEALFINDER_LLM_BACKGROUND=1: without model calls a read could only fetch, never extract). Tunables:
ATLAS_ASK_READ_DAYS (30), ATLAS_ASK_READ_NAMED_DAYS (7: a venue the ask names), ATLAS_ASK_READ_PER_ASK (3),
ATLAS_ASK_READ_LANES (2), ATLAS_ASK_READ_RETRY_H (6).

No synchronous wait: measured on 2026-12-14 a single site whose read stored a deal took 23 s (fetch, extraction, row
check); reads that store nothing take 1-4 s and have nothing to show. A wait of up to 8 s would delay asks and
never return the rows it waited for (DECISIONS entry).
"""
from __future__ import annotations

import contextvars
import os
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from ..switches import switch as _switch
from . import store


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


DAYS = _num("ATLAS_ASK_READ_DAYS", 30)                 # a read older than this is read again when an ask touches it
NAMED_DAYS = _num("ATLAS_ASK_READ_NAMED_DAYS", 7)      # the same for a venue the ask names
PER_ASK = int(_num("ATLAS_ASK_READ_PER_ASK", 3))       # new sites queued by one ask
LANES = int(_num("ATLAS_ASK_READ_LANES", 2))           # sites read at once
RETRY_H = _num("ATLAS_ASK_READ_RETRY_H", 6)            # a site tried this recently is not queued again
QUEUE_MAX = 40
BATCH = 6                     # sites one screen run takes from the queue
POLL_S = 60.0                 # while another fetching job holds the lock
ETA_S = 60                    # said in the answer: "ask again in about a minute"
SLUG = "ask-read"             # screen status meta `screen:ask-read`, upkeep ledger key
LABEL = "read on ask"
RETRY_WHY = ("failed",)       # an `unreadable` venue whose old read failed on our side is read again when due

# the venues one request's searches touched (deals_near_v2 runs several: the radius ladder, the typed probe)
SEEN: "contextvars.ContextVar[list | None]" = contextvars.ContextVar("atlas_ask_read_seen", default=None)

_serving = False
_cond = threading.Condition()
_queue: "OrderedDict[str, dict]" = OrderedDict()      # site key -> item, waiting
_running: dict[str, dict] = {}                         # site key -> item, being read
_tried: dict[str, float] = {}                          # site key -> time.time() of its last try
_loaded = [False]
_waiting: list = [None]                                # why the worker is waiting (another job's lock), or None
_worker: list = [None]
STATS = {"queued": 0, "read": 0, "deals_new": 0, "batches": 0, "waits": 0, "errors": 0}

SCHEMA = ("CREATE TABLE IF NOT EXISTS ask_read (site_key TEXT PRIMARY KEY, venue_id TEXT, name TEXT, asked_at TEXT, "
          "started_at TEXT, finished_at TEXT, result TEXT, deals_new INTEGER, wall_s REAL)")


def serve(on: bool = True) -> bool:
    """Called by the serving process: read on ask is on there unless ATLAS_ASK_READ is off (default off in public
    mode; set there, it still stays off unless DEALFINDER_LLM_BACKGROUND=1). Returns whether it is on."""
    global _serving
    public = os.environ.get("DEALFINDER_PUBLIC") == "1"
    # a replay run (ATLAS_REPLAY=1: the evals, the gate, recall measurements) and a no-model run never fetch
    quiet = _switch("ATLAS_REPLAY", default=False) or _switch("ATLAS_NO_MODEL", default=False)
    want = bool(on) and not quiet and _switch("ATLAS_ASK_READ", default=not public)
    # (2026-12-15, an internal note (not published) finding H1) a public server makes no model call unless
    # DEALFINDER_LLM_BACKGROUND=1 (llm.run), so a read there fetched the site and could never extract it: an anonymous
    # caller made this machine fetch a third-party site from its own address, for nothing, and the try was recorded
    # as a failed read. ATLAS_ASK_READ=1 alone no longer turns it on in public mode
    if want and public and os.environ.get("DEALFINDER_LLM_BACKGROUND") != "1":
        print("atlas: read on ask stays OFF in public mode (ATLAS_ASK_READ is set, but a public server makes no "
              "model call without DEALFINDER_LLM_BACKGROUND=1, so a read could fetch and never extract; "
              "an internal note (not published))", file=sys.stderr)
        want = False
    _serving = want
    return _serving


def enabled() -> bool:
    return _serving and _switch("ATLAS_ASK_READ", default=True)


def site_key(website: str | None) -> str | None:
    from . import discover
    w = (website or "").strip()
    if not w:
        return None
    w = w if w.lower().startswith("http") else "https://" + w
    k = discover._site_key(w)
    return k or None


def _old(checked: str | None, days: float, now: datetime) -> bool:
    if not checked:
        return True
    try:
        d = datetime.fromisoformat(str(checked)[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return now - d > timedelta(days=days)


def due(state: dict | None, named: bool = False, now: datetime | None = None) -> bool:
    """A venue an ask touched is read when its own website was never read, or its last read (no offers shown, or a
    read that failed on our side) is older than DAYS (NAMED_DAYS for a venue the ask names). A venue with a served,
    held or watched offer, a chain branch, no website, or a site that refused / is dead / not its own: never."""
    if not state:
        return False
    now = now or datetime.now(timezone.utc)
    s = state.get("state")
    if s == "not_yet_checked":
        return True
    days = NAMED_DAYS if named else DAYS
    if s == "checked_none" or (s == "unreadable" and state.get("why") in RETRY_WHY):
        return _old(state.get("checked"), days, now)
    return False


def readable(v: dict) -> bool:
    """A venue onboarding would screen: not a national chain's branch, and an own website (not a social or
    directory page, an ordering marketplace's storefront or a link-in-bio page: onboard._site)."""
    from . import onboard
    if onboard._national(v.get("brand_key")):
        return False
    return onboard._site(v.get("website"))[1] is not None


def collect(venues: list[dict], vstate: dict | None, focus_ids=()) -> None:
    """Called by search.search with the circle's venues (nearest first) and their states: the venues due a read are
    noted for this request (SEEN), the named ones first. Store only, a few dict lookups; nothing when the request
    did not open SEEN (ask_read off, or a call that is not an ask)."""
    seen = SEEN.get()
    if seen is None or not vstate or not venues:
        return
    focus = set(focus_ids or ())
    now = datetime.now(timezone.utc)
    want = PER_ASK * 3                     # room for sites in their retry gap
    named = [v for v in venues if v.get("venue_id") in focus] if focus else []
    n = 0
    for v in named + venues:
        if n >= want + len(named):
            break
        vid = v.get("venue_id")
        is_named = vid in focus
        st = vstate.get(vid)
        if not due(st, is_named, now) or not readable(v):
            continue
        seen.append({"venue_id": vid, "name": v.get("name"), "lat": v.get("lat"), "lon": v.get("lon"),
                     "amenity": v.get("amenity"), "website": v.get("website"), "named": is_named,
                     "state": (st or {}).get("state"), "distance_m": v.get("distance_m")})
        n += 1


def begin():
    """Open SEEN for one ask (deals_near, /v2/deals). Returns a handle for end(), or None when read on ask is off or
    an outer ask already opened it (deals_near_v2 calls deals_near)."""
    if not enabled() or SEEN.get() is not None:
        return None
    seen: list = []
    return SEEN.set(seen), seen


def end(handle) -> dict | None:
    """Close what begin() opened and queue the reads: the trace note, or None."""
    if handle is None:
        return None
    tok, seen = handle
    SEEN.reset(tok)
    try:
        return request(seen)
    except Exception as e:  # noqa: BLE001 - an extra, never a reason to fail the answer
        print(f"ask_read: not queued ({type(e).__name__}: {e})", file=sys.stderr)
        return None


def _load_tried() -> None:
    """The sites tried in the last RETRY_H, from table ask_read (once per process; a missing table: none)."""
    if _loaded[0]:
        return
    _loaded[0] = True
    cut = (datetime.now(timezone.utc) - timedelta(hours=RETRY_H)).isoformat(timespec="seconds")
    try:
        for k, at in store.connect().execute("SELECT site_key, coalesce(finished_at, started_at) FROM ask_read "
                                             "WHERE coalesce(finished_at, started_at) >= ?", (cut,)):
            try:
                _tried[k] = datetime.fromisoformat(at).timestamp()
            except (TypeError, ValueError):
                pass
    except Exception:  # noqa: BLE001 - no table yet
        pass


def request(cands: list[dict]) -> dict | None:
    """Queue the reads of an ask's candidates (collect's notes, or get_object's venue): at most PER_ASK new sites,
    one per site, none tried in the last RETRY_H. Returns the trace note {"venues": [{venue_id, name, status:
    queued | reading, named?}], "note", "eta_s", "waiting_for"?} for the sites queued or being read, or None."""
    if not enabled() or not cands:
        return None
    _load_tried()
    now = time.time()
    out, keys, new = [], set(), 0
    order = sorted(range(len(cands)), key=lambda i: (not cands[i].get("named"), i))
    with _cond:
        for k in [k for k, t in _tried.items() if now - t > RETRY_H * 3600]:
            del _tried[k]
        for i in order:
            c = cands[i]
            key = site_key(c.get("website"))
            if not key or key in keys:
                continue
            keys.add(key)
            if key in _running:
                out.append({**_public(c), "status": "reading"})
                continue
            if key in _queue:
                if c.get("named") and not _queue[key].get("named"):
                    _queue[key]["named"] = True
                    _queue.move_to_end(key, last=False)          # a named venue jumps the queue
                out.append({**_public(c), "status": "queued"})
                continue
            if key in _tried or new >= PER_ASK:
                continue
            if len(_queue) >= QUEUE_MAX:
                spare = next((k for k in reversed(_queue) if not _queue[k].get("named")), None) if c.get("named") else None
                if spare is None:
                    continue
                del _queue[spare]                                # a named venue displaces the newest circle venue
            item = {**c, "site_key": key, "asked_at": store.now_iso()}
            _queue[key] = item
            if c.get("named"):
                _queue.move_to_end(key, last=False)
            new += 1
            STATS["queued"] += 1
            out.append({**_public(c), "status": "queued"})
        if new:
            _start()
            _cond.notify_all()
        waiting = _waiting[0]
        pos = list(_queue)
        # sites read before the last of these: the batch being read, then the queue ahead of it in batches of BATCH
        last = max((pos.index(k) for k in keys if k in _queue), default=-1)
        batches = (1 if _running else 0) + (last // BATCH + 1 if last >= 0 else 0)
    if not out:
        return None
    names = [x["name"] for x in out if x.get("name")]
    who = f" ({', '.join(names[:3])}{', ...' if len(names) > 3 else ''})" if names else ""
    n = len(out)
    sites = "1 venue's site" if n == 1 else f"{n} venues' sites"
    what = "it posts" if n == 1 else "they post"
    eta = ETA_S * max(1, batches)
    if waiting:
        note = (f"{sites[0].upper()}{sites[1:]}{who} {'is' if n == 1 else 'are'} queued to be read once another "
                f"reading job ends ({waiting}); ask again later for what {what}.")
    elif eta <= ETA_S:
        note = f"Reading {sites} now{who}; ask again in about a minute for any deals {what}."
    else:
        note = (f"Reading {sites} shortly{who}, after the reads queued before {'it' if n == 1 else 'them'}; ask "
                f"again in about {round(eta / 60)} minutes for any deals {what}.")
    return {"venues": out, "note": note, "eta_s": eta, **({"waiting_for": waiting} if waiting else {})}


def _public(c: dict) -> dict:
    return {"venue_id": c.get("venue_id"), "name": c.get("name"), **({"named": True} if c.get("named") else {})}


def for_venue(venue_id: str, con=None) -> dict | None:
    """get_object on a Venue: queue its site's read when it is due (the same rule as an ask that names it)."""
    if not enabled():
        return None
    from . import venue_state as VS
    con = con or store.connect()
    r = con.execute("SELECT venue_id, name, lat, lon, amenity, website, brand_key FROM venues WHERE venue_id=?",
                    (venue_id,)).fetchone()
    if not r or not readable(dict(r)):
        return None
    v = dict(r)
    st = VS.states([v], [], con).get(venue_id)
    if not due(st, named=True):
        return None
    return request([{**v, "named": True, "state": (st or {}).get("state")}])


def _start() -> None:
    """The worker thread, started on the first queued read (caller holds _cond)."""
    t = _worker[0]
    if t is None or not t.is_alive():
        t = threading.Thread(target=_loop, name="atlas-ask-read", daemon=True)
        _worker[0] = t
        t.start()


def _busy() -> str | None:
    from .. import llm
    from . import onboard
    why = onboard.morning_busy(store.connect())
    if why:
        return why
    if llm.usage_latched():
        return "the model's usage limit"
    return None


def _loop() -> None:
    while True:
        with _cond:
            while not _queue:
                _cond.wait()
        try:
            why = _busy()
        except Exception as e:  # noqa: BLE001 - cannot tell: wait as if busy
            why = f"the lock could not be read ({type(e).__name__})"
        with _cond:
            _waiting[0] = why
            if why:
                STATS["waits"] += 1
                _cond.wait(POLL_S)
                continue
            batch = []
            while _queue and len(batch) < BATCH:
                key, item = _queue.popitem(last=False)
                _running[key] = item
                batch.append(item)
        try:
            read(batch)
        except Exception as e:  # noqa: BLE001 - one batch's failure never stops the worker
            STATS["errors"] += 1
            print(f"ask_read: read failed ({type(e).__name__}: {str(e)[:160]})", file=sys.stderr)
        finally:
            with _cond:
                t = time.time()
                for it in batch:
                    _running.pop(it["site_key"], None)
                    _tried[it["site_key"]] = t


def _active(con, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    return {r[0] for r in con.execute(f"SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND venue_id "
                                      f"IN ({','.join('?' * len(ids))})", ids)}


def read(batch: list[dict], con=None) -> dict:
    """Read these venues' sites now through the onboarding screen (see the module doc), tier and link what it
    stored, record each site's try in table ask_read and rebuild the serving indexes. Returns a summary."""
    from . import rescreen, screen
    con = con or store.connect()
    con.execute(SCHEMA)
    con.commit()
    t0 = time.monotonic()
    started = store.now_iso()
    ids = list(dict.fromkeys(it["venue_id"] for it in batch))
    before = _active(con, ids)
    rows = [{"venue_id": it["venue_id"], "name": it.get("name"), "lat": it.get("lat"), "lon": it.get("lon"),
             "amenity": it.get("amenity"), "p_kind": 1.0 if it.get("named") else 0.5, "rank": i, "city": LABEL,
             "website_from": "read on ask"} for i, it in enumerate(batch, 1)]
    days = min(NAMED_DAYS if it.get("named") else DAYS for it in batch)
    print(f"ask_read: reading {len(batch)} site(s): {', '.join(str(it.get('name')) for it in batch)}", file=sys.stderr)
    st = screen.run([LABEL], pools={LABEL: rows}, slug=SLUG, ledger_key=SLUG, deep=True, lanes=max(1, LANES),
                    chunk=1, screen_days=days).get(LABEL) or {}
    con = store.connect()
    new = sorted(_active(con, ids) - before)
    res: dict = {"deal_ids": new}
    if new:
        rescreen._after_new(con, res)                 # a tier for each new row, and its refresh link
    finished = store.now_iso()
    wall = round(time.monotonic() - t0, 1)
    by_venue: dict[str, int] = {}
    if new:
        for vid, n in con.execute(f"SELECT venue_id, count(*) FROM deals WHERE deal_id IN ({','.join('?' * len(new))}) "
                                  f"GROUP BY venue_id", new):
            by_venue[vid] = n
    for it in batch:
        n = by_venue.get(it["venue_id"], 0)
        r = con.execute("SELECT outcome, error FROM page_watch WHERE scope='venue' AND owner=? AND checked_at >= ? "
                        "ORDER BY checked_at DESC LIMIT 1", (it["venue_id"], started)).fetchone()
        result = f"stored {n}" if n else (f"{r[0]}:{r[1]}" if r and r[1] else r[0] if r else "no verdict")
        con.execute("INSERT OR REPLACE INTO ask_read VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (it["site_key"], it["venue_id"], it.get("name"), it.get("asked_at"), started, finished, result, n,
                     wall))
    con.commit()
    STATS["batches"] += 1
    STATS["read"] += len(batch)
    STATS["deals_new"] += len(new)
    try:                                              # the next ask sees the new reads and states at once
        from . import search, venue_state
        search._read_index(force=True)
        venue_state.host_index(force=True)
    except Exception:  # noqa: BLE001 - they expire on their own within minutes
        pass
    out = {"sites": len(batch), "deals_new": len(new), "deal_ids": new, "wall_s": wall, "stopped": st.get("stopped")}
    print(f"ask_read: done in {wall} s: {len(new)} new deal(s)", file=sys.stderr)
    return out


def status() -> dict:
    """What the worker holds now (for an operator)."""
    with _cond:
        return {"on": enabled(), "queued": [it.get("name") for it in _queue.values()],
                "reading": [it.get("name") for it in _running.values()], "waiting_for": _waiting[0],
                "stats": dict(STATS)}
