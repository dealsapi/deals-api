"""graph_query: one SELECT an agent writes over graph.db, behind the firewall (plan PR 29; owner 2026-12-08: local or
keyed only, never on a public server).

    run(sql, lat, lon, radius_m=None, at=None) -> the answer

1. firewall.check: one SELECT, allow-listed tables and functions, reads a bound table, first column offer_id/venue_id.
2. The location bound is code's: the venues and offers inside the circle (read.pool, the ask path's own rules).
3. The query runs in a worker process (worker.py): the bound in TEMP tables near_venue / near_offer, every located
   table shadowed by a TEMP view cut to the circle, the locked read-only connection; killed at the time cap or the
   memory limit; first MAX_ROWS rows, only the first column kept.
4. The model selects, code serves: the ids (a venue id stands for the offers there) are cut to the bound, then served
   by search.search with every pool read narrowed to them (search.ONLY_OFFERS): the store's live row, servable now,
   ranked, top 10, with sources. Held rows, page text and other columns cannot come out whatever the query says.
   A row no longer servable is dropped without a count (a count would be a yes/no probe).
The trace echoes the query as run, the bound, the build and the tier `agent_query`.
"""
from __future__ import annotations

import time

from . import conn as C
from . import firewall as F
from . import grammar as Q
from . import read as R

MILE_M = 1609.344
DEFAULT_RADIUS_M = 3 * MILE_M
MAX_RADIUS_M = 25 * MILE_M


def _bound(cur, lat: float, lon: float, radius_m: float) -> tuple[dict, set, dict]:
    """The circle's venues and offers (read.pool, the ask path's own rules) as the worker's job fields."""
    vs, pairs = R.pool(cur, lat, lon, radius_m)
    dist = {v["venue_id"]: int(v["distance_m"]) for v in vs}
    po = sorted(pairs)
    job = {"venues": list(dist), "dists": list(dist.values()), "offers": [o for o, _ in po],
           "ovenues": [v for _, v in po], "odists": [dist.get(v, 0) for _, v in po]}
    return dist, set(pairs), job


# errors raised before any row is read name only the query's own words and the schema; every other DuckDB error can
# quote a stored value ("Could not convert string '<title>' to INT32", "Malformed JSON ... Input: <quote>"), which made
# CAST((SELECT max(code) FROM offer) AS INT) read any column of any row, outside the circle (red team 2026-12-09)
_SCHEMA_ERRORS = ("Parser Error", "Binder Error", "Catalog Error")


def _error_words(e: Exception) -> str:
    msg = str(e).splitlines()[0] if str(e) else ""
    up = msg.upper()
    if "INTERRUPT" in up:
        return f"the query took longer than {Q.TIMEOUT_S:g} s; narrow it"
    if "OUT OF MEMORY" in up:
        return "the query needed too much memory (a join with no condition?); narrow it"
    if msg.startswith(_SCHEMA_ERRORS):
        return f"the query failed: {msg[:200]}"
    kind = msg.split(":", 1)[0][:40] if ":" in msg else type(e).__name__
    return (f"the query failed while running ({kind}); the value is not shown. Check casts and JSON paths "
            "(try_cast gives NULL instead of failing)")


def select_ids(sql: str, lat: float, lon: float, radius_m: float) -> dict:
    """Steps 1-3: {"checked", "offer_ids", "bound": {...}, "build_id", "ms"}; raises firewall.Refused."""
    from . import worker as W
    checked = F.check(sql)
    t0 = time.perf_counter()
    r = C.reader()
    with r.use() as (cur, build_id):
        venues, pairs, job = _bound(cur, lat, lon, radius_m)
        path = str(C.build_file(r.path))
    # the agent's SQL runs in a worker process: killed at the time cap or the memory limit (worker.py)
    try:
        got = W.pool().run({**job, "path": path, "sql": checked["sql"]})
    except W.Limit as e:
        raise F.Refused(str(e)) from None
    if "error" in got:
        raise F.Refused(_error_words(Exception(got["error"])))
    ids = [x for x in got["rows"] if isinstance(x, str)]
    if checked["id_column"] == "venue_id":
        keep = set(ids) & set(venues)
        offer_ids = [o for o, v in sorted(pairs) if v in keep]
    else:
        inside = {o for o, _ in pairs}
        offer_ids = [o for o in dict.fromkeys(ids) if o in inside]
    return {"checked": checked, "offer_ids": offer_ids, "ids_returned": len(ids), "build_id": build_id,
            "bound": {"venues": len(venues), "offers": len(pairs)}, "ms": round((time.perf_counter() - t0) * 1000, 1)}


STATUS_ORDER = {"on_now": 0, "on_then": 0, "later_today": 1, "likely": 1, "conditional": 2, "other_day": 3}


def serve_ids(offer_ids: list, lat: float, lon: float, radius_m: float, at: str | None = None,
              limit: int = 10) -> dict:
    """Find mode for an agent's selection (review of #210): EVERY selected id that is servable now, each with its time
    status, nearest-first within a status group, up to `limit` (then `next_exclude`). The rows come from the ask
    path's own pool read (search.read_graph narrowed by search.ONLY_OFFERS: the location bound and the staleness rule
    are unchanged) and are scored and shaped by the same code as any answer (rank._score_row, search._shape), but no
    ask-relevance rule drops one: the agent's query is the relevance. A row the scorer refuses (not active, ended,
    never served) is dropped without a count."""
    from datetime import datetime
    from .. import rank as Rk, search as S, store
    tz_name = S.tz_for(lat, lon)
    tz = tz_name if not isinstance(tz_name, str) else __import__("zoneinfo").ZoneInfo(tz_name)
    now = datetime.now(tz)
    when = S.parse_when(at, tz, now) if at else None
    moment = when or now
    token = S.ONLY_OFFERS.set(frozenset(offer_ids))
    try:
        _, pool = S.read_graph(lat, lon, radius_m)
    finally:
        S.ONLY_OFFERS.reset(token)
    rows = []
    for d in pool:
        r = Rk._score_row(dict(d), moment, now, {}, set(), (), {}, set(), set(), {}, {}, set(), now, None)
        if r is not None:
            rows.append(r)
    rows.sort(key=lambda r: (STATUS_ORDER.get((r.get("when") or {}).get("status"), 4),
                             (r.get("venue") or {}).get("distance_m") or 0, r.get("deal_id") or ""))
    con = store.connect()
    bks = sorted({r.get("brand_key") for r in rows if r.get("brand_key")})
    names = dict(con.execute(f"SELECT brand_key, name FROM brands WHERE brand_key IN ({','.join('?' * len(bks))})",
                             bks).fetchall()) if bks else {}
    shown = [S._shape(r, r.get("evidence") or [], names, tz=tz, now=now, at=when) for r in rows[:limit]]
    out = {"mode": "find", "deals": shown, "servable_selected": len(rows),
           "location": {"lat": lat, "lon": lon, "radius_m": round(radius_m), "local_time": moment.isoformat(timespec="minutes")}}
    if len(rows) > limit:
        out["next_exclude"] = [r.get("deal_id") for r in rows[:limit]]
    return out


def run(sql: str, lat: float, lon: float, radius_m: float | None = None, at: str | None = None,
        limit: int | None = None) -> dict:
    """Steps 1-4: the served answer for an agent-written query (search.search's shape) with `trace`."""
    from .. import search as S
    radius = float(radius_m or DEFAULT_RADIUS_M)
    if not 0 < radius <= MAX_RADIUS_M:
        raise F.Refused(f"radius_m is at most {int(MAX_RADIUS_M)} (25 miles)")
    got = select_ids(sql, lat, lon, radius)
    out = serve_ids(got["offer_ids"], lat, lon, radius, at=at, limit=limit or 10) if got["offer_ids"] else \
        {"mode": "find", "deals": [], "servable_selected": 0}
    out["trace"] = {**(out.get("trace") or {}), "tier": "agent_query", "query_as_run": got["checked"]["sql"],
                    "tables": got["checked"]["tables"], "bound": {"radius_m": round(radius), **got["bound"]},
                    "ids_selected_in_bound": len(got["offer_ids"]), "graph_build": got["build_id"],
                    "query_ms": got["ms"]}
    return out
