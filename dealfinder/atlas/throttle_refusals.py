"""(2026-12-06, board #290/#301; docs/DECISIONS.md "A throttle is not a refusal") `jobs throttle-refusals`: refusals
recorded from an HTTP 429 (a platform's rate limit, Squarespace's above all) taken back, so those sites return to the
pool.

Until this change an HTTP 429 on a page or on its robots.txt was a refusal: the site left the pool ('refused') and its
host climbed the refusal ladder (72 h, 30 days, do not ask). A 429 says "not now", and on a shared platform it is about
our pace across its tenants, not the venue: livefetch.throttle now rests the host for the time asked, off the ladder,
and no caller records a refusal for it. This job repairs what was recorded before.

Evidence (all in the store): the fetch cause written beside each refused / failed verdict (table fetch_cause, #106):
HTTP status 429, a robots.txt outcome 'http_429', or an error naming HTTP 429 / a throttle (a rest a 429 set). A cause
counts only for the verdict it was written with (same url, written within CAUSE_SLACK_H of it).

  A1. rescreen refusals: page_watch screened_none 'refused' whose site the rescreen had (rescreen_site row): back to
      error 'no_offers' (the rescreen pool it came from), checked_at = the site's last real screen (rescreen_site
      screened_at) or, when it never had one recorded, the refusal's time less the rescreen period (due now; its
      freshness stays honest: not read since). rescreen_site.last_result 'cleared:throttle'; last_try_at kept, so
      the rescreen's RETRY_GAP_H holds before it asks again.
  A2. onboarding screen refusals (no rescreen row): the page_watch row deleted, so the next `jobs onboard` of its
      area reads the site (screen._pending); a 'complete' area holding one is set 'partial'.
  B.  the website check's verdict 'fail:blocked' with 429 evidence (venue_facts site_check): 'fail:busy' (the check
      asks a busy site again after layers.BUSY_RETRY_S; the screen no longer reuses it as 'refused').
  C.  the refresh's page_watch outcome 'refused' with 429 evidence: outcome 'failed', due now.
  D.  brand pages resting from a 429 (meta brandblock:<url> status 429): the rest removed.
  E.  the refusal ladder: every key whose last counted step was a 429 (kind 'refusal') steps back one level, its rest
      ending now (livefetch.ladder_forgive), in the DB copy (meta ladder:<key>) and the machine's shared rest file.

  (default)          dry run: counts per class and the urls / keys; writes nothing.
  --apply [--log F]  under the morning lock and the refresh lock (backup first): chosen again inside the locks, every
                     row / state before the change written to F (JSON lines; refused if F exists), then changed.
  --undo --log F     puts back each logged row or state that is still as --apply left it.

The evidence of a screen refusal is the screen's own cause row; the website check's row stands in only when the
screen has none of its own. A live throttle rest of a host is kept when its ladder step is taken back. The shared rest
file is edited before the DB commits: a run that fails half way leaves those file changes, undoable from the log.

Store-only: no fetch, no model. The sweep's per-venue code 'x' (meta sweep:<cell>) does not say why; a robots.txt 429
recorded there before this change rests that site for at most its 7 days and is left alone."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from . import store

CAUSE_SLACK_H = 6.0                 # fetch_cause.CAUSE_MAX_AGE_S: a cause further from its verdict is not its fetch
BY = "throttle-refusals"
_CAUSE = ("(f.status=429 OR f.robots='http_429' OR COALESCE(f.error,'') LIKE '%HTTP 429%' OR "
          "COALESCE(f.error,'') LIKE '%throttled%')")
_NEAR = f"ABS(julianday(f.at) - julianday({{t}})) * 24 <= {CAUSE_SLACK_H}"


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _period_d() -> float:
    from . import rescreen
    try:
        return float(rescreen.settings()["period_d"])
    except Exception:  # noqa: BLE001
        return 30.0


def _ladder_429(con) -> dict[str, dict]:
    """{key: state} of ladder keys whose last counted step was a 429 refusal (file and DB copy, newest wins)."""
    from .. import livefetch as lf
    from . import watch
    have = dict(lf.ladder_all())
    for k, v in store.meta_prefix(con, watch.LADDER_META):
        if k == watch.LADDER_META + "backfilled" or not v or not v.startswith("{"):
            continue
        key = k[len(watch.LADDER_META):]
        s = json.loads(v)
        if lf._stamp(s) > lf._stamp(have.get(key)):
            have[key] = s
    return {k: s for k, s in have.items() if int(s.get("status") or 0) == 429 and
            (s.get("kind") or "refusal") == "refusal" and int(s.get("level") or 0) >= 1 and s.get("by") != BY}


def _brand_rest_key(meta_key: str) -> str:
    """The shared rest file's key of a brand page's rest (discover._note_brand_page: site + path)."""
    from urllib.parse import urlparse
    from .. import livefetch as lf
    url = meta_key[len("brandblock:"):]
    return lf.site_of(url) + (urlparse(url).path or "/")


def _pop_rest(key: str, status: int) -> list | None:
    """Remove the shared rest file's entry for `key` when it holds this status; returns it (for the undo)."""
    from .. import livefetch as lf
    got: list = [None]

    def edit(d):
        v = d.get(key)
        if isinstance(v, list) and len(v) > 1 and int(v[1] or 0) == status:
            got[0] = d.pop(key)
    lf._file_edit(edit)
    with lf._PACE_LOCK:
        hit = lf._REST.get(key)
        if hit and int(hit[1] or 0) == status:
            lf._REST.pop(key, None)
    return got[0]


def plan(con) -> dict:
    """What would change, with the evidence (read-only)."""
    sn = [dict(r) for r in con.execute(
        "SELECT DISTINCT p.*, r.url AS rs_url, r.screened_at AS rs_screened_at, r.last_result AS rs_last_result "
        "FROM page_watch p JOIN fetch_cause f ON f.url=p.url LEFT JOIN rescreen_site r ON r.url=p.url "
        f"WHERE p.scope='venue' AND p.outcome='screened_none' AND p.error='refused' AND {_CAUSE} AND "
        f"{_NEAR.format(t='p.checked_at')} AND (f.source='screen' OR (f.source='site_check' AND NOT EXISTS ("
        "SELECT 1 FROM fetch_cause g WHERE g.url=p.url AND g.source='screen' AND COALESCE(g.basis, '') NOT LIKE "
        "'reused:%')))")]
    seen: set = set()
    a1, a2 = [], []
    for r in sn:
        if r["url"] in seen:
            continue
        seen.add(r["url"])
        (a1 if r.get("rs_url") else a2).append(r)
    b = [dict(r) for r in con.execute(
        "SELECT DISTINCT v.* FROM venue_facts v JOIN fetch_cause f ON f.owner=v.venue_id AND f.source='site_check' "
        "AND (f.url=v.release OR substr(COALESCE(v.ref, ''), instr(COALESCE(v.ref, ''), ' ') + 1)=f.url) "
        f"WHERE v.field='site_check' AND v.value='fail:blocked' AND {_CAUSE} AND {_NEAR.format(t='v.at')}")]
    c = [dict(r) for r in con.execute(
        "SELECT DISTINCT p.* FROM page_watch p JOIN fetch_cause f ON f.url=p.url AND f.source='refresh' "
        f"WHERE p.outcome='refused' AND {_CAUSE} AND {_NEAR.format(t='p.checked_at')}")]
    d = []
    for k, v in store.meta_prefix(con, "brandblock:"):
        try:
            if int(json.loads(v).get("status") or 0) == 429:
                d.append({"k": k, "v": v})
        except (ValueError, AttributeError, TypeError):
            continue
    e = _ladder_429(con)
    from . import unread_verdicts
    areas = unread_verdicts._areas_of(con, {r["owner"] for r in a2 if r.get("owner")})
    names = {r["area_key"]: (r["name"], r["status"]) for r in
             con.execute("SELECT area_key, name, status FROM onboarded_area")}
    by_day: dict[str, int] = {}
    for r in a1 + a2:
        by_day[str(r["checked_at"])[:10]] = by_day.get(str(r["checked_at"])[:10], 0) + 1
    return {"rescreen_refused_to_pool": len(a1), "screen_refused_to_unscreened": len(a2),
            "refused_by_day": dict(sorted(by_day.items())),
            "site_check_blocked_to_busy": len(b), "refresh_refused_to_failed": len(c),
            "brand_page_rests_removed": len(d),
            "ladder_steps_taken_back": len(e),
            "ladder_by_level": {str(lv): sum(1 for s in e.values() if int(s["level"]) == lv)
                                for lv in sorted({int(s["level"]) for s in e.values()})},
            "areas_complete_to_partial": sorted(names[x][0] for x in areas if names.get(x, (0, ""))[1] == "complete"),
            "urls_to_pool": [r["url"] for r in a1], "urls_unscreened": [r["url"] for r in a2],
            "_a1": a1, "_a2": a2, "_b": b, "_c": c, "_d": d, "_e": e, "_areas": sorted(areas)}


def _pw_row(r: dict) -> dict:
    return {k: v for k, v in r.items() if not k.startswith("rs_")}


def apply(con, log: str) -> dict:
    """Make the planned changes (chosen again here: the caller holds the locks), each logged before it is made.
    Commits."""
    from .. import livefetch as lf
    from . import watch
    p = plan(con)
    now = datetime.now(timezone.utc)
    period = _period_d()
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)     # never over an earlier run's log
    out = {k: 0 for k in ("to_pool", "unscreened", "site_check_busy", "refresh_failed", "brandblock_removed",
                          "ladder_stepped_back", "areas_set_partial")}
    with os.fdopen(fd, "w") as fh:
        def w(e):
            fh.write(json.dumps(e, default=str) + "\n")
        w({"kind": "run", "at": store.now_iso(), **{k: v for k, v in p.items() if not k.startswith(("_", "urls"))}})
        for r in p["_a1"]:
            rs = con.execute("SELECT * FROM rescreen_site WHERE url=?", (r["url"],)).fetchone()
            w({"kind": "pool", "row": _pw_row(r), "rescreen_site": dict(rs) if rs else None})
            back = r.get("rs_screened_at") or _iso(datetime.fromisoformat(r["checked_at"]) - timedelta(days=period))
            con.execute("UPDATE page_watch SET error='no_offers', checked_at=?, status=0 WHERE url=? AND "
                        "outcome='screened_none' AND error='refused'", (back, r["url"]))
            con.execute("UPDATE rescreen_site SET last_result='cleared:throttle' WHERE url=?", (r["url"],))
            out["to_pool"] += 1
        for r in p["_a2"]:
            w({"kind": "unscreened", "row": _pw_row(r)})
            con.execute("DELETE FROM page_watch WHERE url=?", (r["url"],))
            out["unscreened"] += 1
        for a in p["_areas"]:
            st = con.execute("SELECT status FROM onboarded_area WHERE area_key=?", (a,)).fetchone()
            if st and st[0] == "complete":
                w({"kind": "area", "area_key": a, "before": "complete", "after": "partial"})
                con.execute("UPDATE onboarded_area SET status='partial' WHERE area_key=?", (a,))
                out["areas_set_partial"] += 1
        for r in p["_b"]:
            w({"kind": "site_check", "row": r})
            con.execute("UPDATE venue_facts SET value='fail:busy' WHERE venue_id=? AND field=? AND layer=? AND "
                        "value='fail:blocked'", (r["venue_id"], r["field"], r["layer"]))
            out["site_check_busy"] += 1
        for r in p["_c"]:
            w({"kind": "refresh", "row": r})
            con.execute("UPDATE page_watch SET outcome='failed', error='throttled: HTTP 429 (cleared)', next_due=?, "
                        "interval_h=MIN(COALESCE(interval_h, 24), 24) WHERE url=? AND outcome='refused'",
                        (_iso(now), r["url"]))
            out["refresh_failed"] += 1
        for r in p["_d"]:
            rest_entry = _pop_rest(_brand_rest_key(r["k"]), 429)
            w({"kind": "brandblock", **r, "rest": rest_entry})
            con.execute("DELETE FROM meta WHERE k=?", (r["k"],))
            out["brandblock_removed"] += 1
        for key, s in p["_e"].items():
            if lf._stamp(s) > lf._stamp(lf.ladder_get(key)):
                lf.ladder_put({key: s})         # (a state only the DB copy holds, or holds newer: the file first)
            old, rest_entry = lf.ladder_forgive(key, BY)
            w({"kind": "ladder", "key": key, "state": old or s, "rest": rest_entry})
            new = lf.ladder_get(key)
            if new:
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (watch.LADDER_META + key, json.dumps(new)))
            out["ladder_stepped_back"] += 1
    con.commit()
    return {**out, "log": log}


def undo(con, log: str) -> dict:
    """Put back each logged row or state still as --apply left it. Commits."""
    from .. import livefetch as lf
    from . import watch
    out = {"restored": 0, "changed_since": 0}

    def put_pw(r):
        cols = list(r)
        con.execute(f"INSERT OR REPLACE INTO page_watch ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [r[c] for c in cols])

    for e in (json.loads(x) for x in open(log) if x.strip()):
        k, ok = e.get("kind"), False
        if k == "pool":
            r = e["row"]
            cur = con.execute("SELECT error FROM page_watch WHERE url=?", (r["url"],)).fetchone()
            rs = con.execute("SELECT last_result FROM rescreen_site WHERE url=?", (r["url"],)).fetchone()
            if cur and cur[0] == "no_offers" and (not rs or rs[0] == "cleared:throttle"):
                put_pw(r)
                if e.get("rescreen_site"):
                    con.execute("UPDATE rescreen_site SET last_result=? WHERE url=?",
                                (e["rescreen_site"]["last_result"], r["url"]))
                ok = True
        elif k == "unscreened":
            if not con.execute("SELECT 1 FROM page_watch WHERE url=?", (e["row"]["url"],)).fetchone():
                put_pw(e["row"])
                ok = True
        elif k == "area":
            ok = bool(con.execute("UPDATE onboarded_area SET status=? WHERE area_key=? AND status=?",
                                  (e["before"], e["area_key"], e["after"])).rowcount)
        elif k == "site_check":
            r = e["row"]
            ok = bool(con.execute("UPDATE venue_facts SET value=? WHERE venue_id=? AND field=? AND layer=? AND "
                                  "value='fail:busy' AND at=?", (r["value"], r["venue_id"], r["field"], r["layer"],
                                                                 r["at"])).rowcount)
        elif k == "refresh":
            r = e["row"]
            cur = con.execute("SELECT outcome, error FROM page_watch WHERE url=?", (r["url"],)).fetchone()
            if cur and cur[0] == "failed" and cur[1] == "throttled: HTTP 429 (cleared)":
                put_pw(r)
                ok = True
        elif k == "brandblock":
            if not con.execute("SELECT 1 FROM meta WHERE k=?", (e["k"],)).fetchone():
                con.execute("INSERT INTO meta VALUES (?,?)", (e["k"], e["v"]))
                if e.get("rest"):
                    lf.share_rest(_brand_rest_key(e["k"]), float(e["rest"][0]), int(e["rest"][1]), str(e["rest"][2]))
                ok = True
        elif k == "ladder":
            cur, old = lf.ladder_get(e["key"]), e["state"] or {}
            # (review) only a state still as --apply left it: a new step since (a real refusal) is kept
            if cur and cur.get("by") == BY and int(cur.get("level") or 0) == int(old.get("level") or 0) - 1 and \
                    cur.get("at") == old.get("at"):
                lf.ladder_restore(e["key"], e["state"], e.get("rest"))
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                            (watch.LADDER_META + e["key"], json.dumps(lf.ladder_get(e["key"]))))
                ok = True
        else:
            continue
        out["restored" if ok else "changed_since"] += 1
    con.commit()
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("throttle-refusals", help="(2026-12-06, atlas/throttle_refusals.py) refusals recorded from an "
                                                 "HTTP 429 (a platform's rate limit) taken back: sites back to the "
                                                 "pool, ladder steps undone; dry run by default; --apply (logged); "
                                                 "--undo --log F; store-only")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="JSON lines of every row / state before the change (--apply: new "
                                               "file, default data/logs/throttle-refusals-<UTC time>.jsonl; --undo "
                                               "reads it)")
    x.add_argument("--urls", default=None, help="write the site urls returned to the pool / unscreened to this file")
    x.add_argument("--no-backup", action="store_true")


def cli(a) -> int:
    from . import onboard, refresh
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" /
                       f"throttle-refusals-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: it holds an earlier run's rows; pass a new --log"}))
        return 2
    res: dict = {"mode": mode}
    if mode == "dry-run":
        p = plan(con)
        if a.urls:
            open(a.urls, "w").write("".join(u + "\n" for u in p["urls_to_pool"] + p["urls_unscreened"]))
        res.update({k: v for k, v in p.items() if not k.startswith("_")})
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=BY) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update(apply(con, log))
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
