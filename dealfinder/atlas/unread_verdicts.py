"""(2026-12-06, board #208/#209; docs/DECISIONS.md "A model failure is never a verdict") `jobs unread-verdicts`: screen
verdicts written from a model read that never happened, put back to "not screened" so the next screen reads them.

From about 17:48 local on 2026-12-04 the subscription's weekly usage limit failed every model call. The screen
(`jobs onboard`, its re-runs and the rescreen's escalations) kept fetching sites, and every site whose pages state
offer words (code 'd': its pages were sent to the extraction) got page_watch outcome `screened_none`, error
`no_offer_stored`, with nothing stored: a verdict that holds the site out of the screen for 30 days, although the model
never read it. `screen.reason_of` no longer does this (a model failure is no verdict); this job repairs the rows
written before.

Which rows (evidence, all in the store): page_watch scope 'venue', outcome 'screened_none', error 'no_offer_stored',
checked_at inside the window (default 2026-12-05T01:00Z to 11:00Z, i.e. 12-04 17:00 to 12-05 03:00 Pacific), and
offers_stated NULL. offers_stated is the stated-vs-stored count `discover._stated_vs_stored` writes after the model's
answer is taken, so a 'd' site whose extraction call failed has none. The converse does not hold in general (review):
a read the model answered can leave it NULL too (a page with no blocks: 64 such rows on 12-04 22:13-23:48 UTC, 62 with
chars 0). It holds in the default window because every read failed there after 01:48:09 UTC (no row with a count
after it, checked minute by minute), so the rule only separates the 98 reads of 17:35-17:48 Pacific, made before the
limit (their deals were stored the same minutes), from the 3,088 after. A window other than the default is refused
unless --any-window is given. The report shows the split by hour and by the sweep code the read left (meta
sweep:<cell>, 'd' = sent to the model).

  (default)            dry run: counts, by hour, by onboarded area, the rows left alone and why; writes nothing.
  --apply [--log F]    under the morning lock and the refresh lock (the db-write convention; a backup first): the rows
                       are chosen again inside the lock, each whole page_watch row is written to F (JSON lines; refused
                       if F exists) and deleted, so the site is "not screened" again: the next `jobs onboard` of its
                       area reads it (screen._pending counts only rows from the last 30 days). An onboarded area that
                       holds such a site and was marked 'complete' is set 'partial' (logged) so `jobs onboard --queue`
                       does not skip it. Commits.
  --undo --log F       puts back each logged row whose url has no page_watch row now (a site read again since keeps
                       its new verdict) and each area status still as --apply left it.

Store-only: no fetch, no model. The rescreen pool (error no_offers) is not touched: a row the rescreen had turned from
no_offers into no_offer_stored in the window is deleted too and read by the next onboard of its area."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from . import store

SINCE = "2026-12-05T01:00:00+00:00"     # 2026-12-04 17:00 America/Los_Angeles
UNTIL = "2026-12-05T11:00:00+00:00"     # 2026-12-05 03:00 America/Los_Angeles

_SELECT = ("SELECT * FROM page_watch WHERE scope='venue' AND outcome='screened_none' AND error='no_offer_stored' "
           "AND checked_at >= ? AND checked_at < ?")


def _day(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() // 86400)


def _sweep_codes(con, days: set[int]) -> dict[str, str]:
    """{venue_id: sweep code} of the reads made on these UTC days (meta sweep:<cell>)."""
    out: dict[str, str] = {}
    for _k, v in store.meta_prefix(con, "sweep:"):
        try:
            for vid, x in (json.loads(v).get("v") or {}).items():
                if x and int(x[0]) in days:
                    out[vid] = x[1]
        except (ValueError, TypeError, IndexError):
            continue
    return out


def _areas_of(con, owners: set[str]) -> dict[str, list[str]]:
    """{area_key: [venue_id]} of the onboarded areas whose tiles hold these venues."""
    from . import venues
    tile_area: dict[str, list[str]] = {}
    for r in con.execute("SELECT area_key, tiles FROM onboarded_area"):
        for t in json.loads(r["tiles"] or "[]"):
            tile_area.setdefault(t, []).append(r["area_key"])
    out: dict[str, list[str]] = {}
    ids = list(owners)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in con.execute(f"SELECT venue_id, lat, lon FROM venues WHERE venue_id IN ({','.join('?' * len(part))})",
                             part):
            for a in tile_area.get(venues.tile_of(r["lat"], r["lon"]), []):
                out.setdefault(a, []).append(r["venue_id"])
    return out


def plan(con, since: str = SINCE, until: str = UNTIL) -> dict:
    """The rows to put back and the evidence (read-only)."""
    rows = [dict(r) for r in con.execute(_SELECT, (since, until))]
    take = [r for r in rows if r.get("offers_stated") is None]
    left = [r for r in rows if r.get("offers_stated") is not None]
    codes = _sweep_codes(con, {_day(since), _day(until)})
    by_hour: dict[str, list[int]] = {}
    for r in rows:
        h = by_hour.setdefault(r["checked_at"][:13], [0, 0])
        h[0 if r.get("offers_stated") is None else 1] += 1
    by_code: dict[str, int] = {}
    for r in take:
        k = codes.get(r["owner"] or "", "none")
        by_code[k] = by_code.get(k, 0) + 1
    areas = _areas_of(con, {r["owner"] for r in take if r.get("owner")})
    names = {r["area_key"]: (r["name"], r["status"]) for r in con.execute("SELECT area_key, name, status FROM onboarded_area")}
    return {"window": [since, until], "no_offer_stored_in_window": len(rows), "to_reset": len(take),
            "left_alone_model_answered": len(left),
            "left_alone_span": [min((r["checked_at"] for r in left), default=None),
                                max((r["checked_at"] for r in left), default=None)],
            "by_hour_utc": {h: {"reset": v[0], "left": v[1]} for h, v in sorted(by_hour.items())},
            "reset_by_sweep_code": by_code,
            "reset_by_area": {names.get(a, (a, None))[0]: len(v) for a, v in
                              sorted(areas.items(), key=lambda x: -len(x[1]))},
            "areas_complete_to_partial": sorted(names[a][0] for a in areas if names.get(a, (0, ""))[1] == "complete"),
            "urls": [r["url"] for r in take], "_rows": take, "_areas": sorted(areas)}


def apply(con, log: str, since: str = SINCE, until: str = UNTIL) -> dict:
    """Delete the planned rows (chosen again here: the caller holds the locks), logging each whole row first; set the
    'complete' areas holding them to 'partial'. Commits."""
    p = plan(con, since, until)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)     # never over an earlier run's log
    n = 0
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"kind": "run", "at": store.now_iso(), "window": [since, until],
                             "to_reset": p["to_reset"]}) + "\n")
        for r in p["_rows"]:
            fh.write(json.dumps({"kind": "page_watch", "row": r}, default=str) + "\n")
            con.execute("DELETE FROM page_watch WHERE url=?", (r["url"],))
            n += 1
        areas = 0
        for a in p["_areas"]:
            st = con.execute("SELECT status FROM onboarded_area WHERE area_key=?", (a,)).fetchone()
            if st and st[0] == "complete":
                fh.write(json.dumps({"kind": "area", "area_key": a, "before": "complete", "after": "partial"}) + "\n")
                con.execute("UPDATE onboarded_area SET status='partial' WHERE area_key=?", (a,))
                areas += 1
    con.commit()
    return {"deleted": n, "areas_set_partial": areas, "log": log}


def undo(con, log: str) -> dict:
    """Put back each logged row whose url has no row now, and each area still 'partial'. Commits."""
    out = {"restored": 0, "read_again_since": 0, "areas_restored": 0, "areas_changed_since": 0}
    for e in (json.loads(x) for x in open(log) if x.strip()):
        if e.get("kind") == "page_watch":
            r = e["row"]
            if con.execute("SELECT 1 FROM page_watch WHERE url=?", (r["url"],)).fetchone():
                out["read_again_since"] += 1
                continue
            cols = list(r)
            con.execute(f"INSERT INTO page_watch ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [r[c] for c in cols])
            out["restored"] += 1
        elif e.get("kind") == "area":
            cur = con.execute("UPDATE onboarded_area SET status=? WHERE area_key=? AND status=?",
                              (e["before"], e["area_key"], e["after"]))
            out["areas_restored" if cur.rowcount else "areas_changed_since"] += 1
    con.commit()
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("unread-verdicts", help="(2026-12-06, atlas/unread_verdicts.py) screen verdicts "
                                               "'no_offer_stored' written while the model's usage limit failed every "
                                               "read (2026-12-04 17:00 to 12-05 03:00 Pacific by default): dry run by "
                                               "default; --apply deletes them (logged) so the next onboard reads the "
                                               "sites; --undo --log F puts them back; store-only")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--since", default=SINCE, help=f"window start, ISO with offset (default {SINCE})")
    x.add_argument("--until", default=UNTIL, help=f"window end, exclusive (default {UNTIL})")
    x.add_argument("--log", default=None, help="JSON lines of every row deleted (--apply: new file, default "
                                               "data/logs/unread-verdicts-<UTC time>.jsonl; --undo reads it)")
    x.add_argument("--urls", default=None, help="write the urls to reset to this file (dry run included)")
    x.add_argument("--no-backup", action="store_true")
    x.add_argument("--any-window", action="store_true", help="allow a window other than the default (the evidence "
                   "rule holds only where every model call failed; see the module doc)")


def cli(a) -> int:
    from . import onboard, refresh
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" /
                       f"unread-verdicts-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: it holds an earlier run's rows; pass a new --log"}))
        return 2
    if (a.since, a.until) != (SINCE, UNTIL) and not a.any_window and mode != "undo":
        print(json.dumps({"error": "a window other than the default needs --any-window (offers_stated NULL marks an "
                                   "unread verdict only where every model call failed)"}))
        return 2
    res: dict = {"mode": mode}
    if mode == "dry-run":
        p = plan(con, a.since, a.until)
        if a.urls:
            open(a.urls, "w").write("".join(u + "\n" for u in p["urls"]))
        res.update({k: v for k, v in p.items() if not k.startswith("_") and k != "urls"})
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by="unread-verdicts") as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update(apply(con, log, a.since, a.until))
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
