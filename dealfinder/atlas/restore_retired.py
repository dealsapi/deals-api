"""Restore page-set retirements whose offer two machine readers find still on (2026-12-15; docs/DECISIONS.md "Refresh
false retirements and holds; happy-hour prices from linked menu PDFs").

Why: the refresh retires a row the page-set reader left out of two reads when none of its quote lines is on the page
(still_on_page rule 1). `jobs unretire-still-on-page` puts such a row back only as HELD (held:still_on_page), where
the adjudicator's two readers may later serve it. A blind read of 16 such retirements on the 12-15 store found 3 right
today (2 with no other row serving the offer); 9 of the 16 were times-only happy hours, rightly not served.

`jobs restore-retired --since ISO` (dry run by default; --apply --log F; --undo --log F):
  candidates  still_on_page.unretire's moves, computed without writing (pageset:absent retirements since ISO, the
              row states an offer, its quote on its page or an own-record page in a text READ within TEXT_FRESH_D
              days (unretire's text_since),
              no write after the retirement, no other path's rejection mark, no owner decision)
  confirm     adjudicate.adjudicate_row on each (row check + reader B over the stored page text, `claude -p`): only a
              `serve` verdict restores; drop / split / none leave the row retired (counted)
  apply       the row active again, deal_refresh held:still_on_page (unretire's state), its retirement marked restored,
              and the serve verdict recorded (adjudication, at now): doubt.doubts lifts the hold, so the row serves.
              The log first, one line per row with everything undo needs; --undo puts each row still as --apply left it
              back to retired (status, deal_refresh, rejection mark, retirement, the earlier adjudication row or none).
              Run --undo the SAME DAY, before the next morning refresh: a row the refresh judged since is left as it is.
              --apply and --undo take the morning lock and the refresh lock, after a backup.
ATLAS_RESTORE_RETIRED=0: --apply does nothing."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from ..switches import switch as _switch

SOURCE = "restore-retired"


def on() -> bool:
    return _switch("ATLAS_RESTORE_RETIRED")


TEXT_FRESH_D = 7        # (review of #268) only page texts read this recently count for a candidate


def plan(con, since: str, *, model: bool = True, workers: int = 4, limit: int | None = None, asker_a=None,
         asker_b=None, text_since: str | None = None) -> dict:
    """{candidates, serve, drop, split, none, rows: [{deal_id, title, url, quote, verdict, why, a, b, page_hash}]}.
    text_since (default TEXT_FRESH_D days back): only page texts read since then decide a candidate (an old snapshot of
    a page restructured since never restores a row). Reads only (and the readers' model calls)."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from . import adjudicate, still_on_page, store
    if text_since is None:
        text_since = (datetime.now(timezone.utc) - timedelta(days=TEXT_FRESH_D)).isoformat(timespec="seconds")
    u = still_on_page.unretire(con, since, apply=False, text_since=text_since or None)
    moves = u["moves"][:limit] if limit else u["moves"]
    out = {"since": since, "text_since": text_since, "no_fresh_text": u.get("no_fresh_text", 0), "retired_seen": u["candidates"], "no_offer": u["no_offer"], "gone": u["gone"],
           "candidates": len(moves), "serve": 0, "drop": 0, "split": 0, "none": 0, "rows": []}
    if not model:
        out["rows"] = [dict(m, verdict=None) for m in moves]
        return out

    def one(m):
        # store.connect() is the worker thread's own connection, reused for its next rows: never closed here
        try:
            g = adjudicate.adjudicate_row(store.connect(), m["deal_id"], "still_on_page", asker_a=asker_a,
                                          asker_b=asker_b)
        except Exception as ex:  # noqa: BLE001 - no verdict
            g = {"verdict": "none", "why": f"{type(ex).__name__}: {str(ex)[:160]}"}
        return m, g

    with ThreadPoolExecutor(max(1, workers)) as ex:
        for m, g in ex.map(one, moves):
            v = g.get("verdict") or "none"
            out[v] = out.get(v, 0) + 1
            out["rows"].append(dict(m, verdict=v, why=str(g.get("why") or "")[:300], a=g.get("a") or {},
                                    b=g.get("b") or {}, page_hash=g.get("page_hash"), page_url=g.get("url")))
    return out


def _snapshot(con, did: str) -> dict:
    rr = con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    adj = con.execute("SELECT * FROM adjudication WHERE deal_id=?", (did,)).fetchone()
    rej = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{did}",)).fetchone()
    st = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()
    return {"status": st[0] if st else None, "refresh": dict(rr) if rr else None, "adjudication": dict(adj) if adj else None,
            "rej": rej[0] if rej else None}


def _put_row(con, table: str, row: dict | None, did: str) -> None:
    con.execute(f"DELETE FROM {table} WHERE deal_id=?", (did,))
    if row:
        cols = list(row)
        con.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [row[k] for k in cols])


def apply(con, p: dict, log: str) -> dict:
    """Restore each `serve` row of the plan (see the module doc), the log first. A row no longer expired, or written
    since its retirement, is left alone. Commits."""
    from collections import Counter
    from . import rolling, store, writer
    done = Counter()
    rows = [r for r in p["rows"] if r.get("verdict") == "serve"]
    owner = rolling.overridden(con, [r["deal_id"] for r in rows])
    with open(log, "x") as f:
        for r in rows:
            did, now = r["deal_id"], store.now_iso()
            if did in owner:
                done["owner_decided"] += 1
                continue
            before = _snapshot(con, did)
            later = con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND at > ? AND status != 'expired'",
                                (did, r["retired_at"])).fetchone()
            if before["status"] != "expired" or later:
                done["changed_since"] += 1
                continue
            why = (f"retired on two page-set absences; its quote is still on {r['found_on']} and two machine readers "
                   f"serve it")
            writer.set_status(con, did, "active", source=SOURCE, reason=why, url=r["url"])
            if (con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone() or [None])[0] != "active":
                done["refused_by_writer"] += 1
                continue
            con.execute("DELETE FROM meta WHERE k=? AND v LIKE 'refresh_absent:%'", (f"rej:{did}",))
            con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, r["url"], now))
            con.execute("UPDATE deal_refresh SET verdict='absent', how='held:still_on_page', checked_at=?, "
                        "misses=MAX(COALESCE(misses,0),1), first_miss_at=COALESCE(first_miss_at, ?), reason=? "
                        "WHERE deal_id=?", (now, now, f"{SOURCE}: {why}"[:400], did))
            con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND retired_at=?",
                        (now, SOURCE, did, r["retired_at"]))
            a, b = r.get("a") or {}, r.get("b") or {}
            # the verdict is dated after the hold's start (first_miss_at, now at the latest): doubt.doubts lifts it
            at = max(now, str(con.execute("SELECT first_miss_at FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[0]
                              or ""))
            con.execute("INSERT OR REPLACE INTO adjudication (deal_id, reason, verdict, why, url, page_hash, a_verdict, "
                        "a_reason, b_verdict, b_reason, b_quote, by, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (did, "still_on_page", "serve", str(r.get("why") or "")[:400], r.get("page_url"),
                         r.get("page_hash"), a.get("verdict"), str(a.get("reason") or "")[:300], b.get("verdict"),
                         str(b.get("why") or "")[:300], str(b.get("words") or "")[:600],
                         f"{SOURCE}:{a.get('by') or '-'}+{b.get('by') or '-'}", at))
            f.write(json.dumps({"kind": "apply", "at": now, "deal_id": did, "retired_at": r["retired_at"],
                                "before": before, "after_status": "active"}, default=str) + "\n")
            done["restored"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Every row of `log` still active and held:still_on_page as --apply left it goes back to how it was. Commits."""
    from collections import Counter
    from . import store, writer
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") != "apply":
            continue
        did, b = e["deal_id"], e["before"]
        st = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()
        rr = con.execute("SELECT how FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
        if not st or st[0] != "active" or not rr or rr[0] != "held:still_on_page":
            done["changed_since"] += 1
            continue
        writer.set_status(con, did, b["status"] or "expired", source=f"{SOURCE} --undo",
                          reason=f"undo of {SOURCE} {str(e.get('at', ''))[:19]}")
        _put_row(con, "deal_refresh", b.get("refresh"), did)
        _put_row(con, "adjudication", b.get("adjudication"), did)
        if b.get("rej") is not None:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", b["rej"]))
        con.execute("UPDATE refresh_retirement SET restored_at=NULL, restored_by=NULL WHERE deal_id=? AND retired_at=? "
                    "AND restored_by=?", (did, e["retired_at"], SOURCE))
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def _locked(con, fn, *args):
    """fn(con, *args) under the morning job's lock and the refresh lock (review of #268: no write beside a running
    morning or refresh), after a backup of the store unless ATLAS_NO_BACKUP=1. Returns (result, error)."""
    from . import onboard, refresh
    if os.environ.get("ATLAS_NO_BACKUP") != "1":
        from .jobs import backup_db
        backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                return None, "a refresh is running (meta refresh:lock)"
            return fn(con, *args), None
    except onboard.Busy as ex:
        return None, f"busy: {ex}"


def add_parser(sub) -> None:
    x = sub.add_parser("restore-retired", help="(2026-12-15, atlas/restore_retired.py) page-set retirements whose quote "
                                               "is still on the page and that two machine readers serve: restored; "
                                               "dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--since", default="2026-11-01T00:00:00+00:00", help="retirements at or after this ISO time")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--report", default=None, help="write the plan to this JSON file")
    x.add_argument("--plan", default=None, help="--apply: apply this saved --report instead of reading again")
    x.add_argument("--limit", type=int, default=None)
    x.add_argument("--workers", type=int, default=4)
    x.add_argument("--no-model", action="store_true", help="the candidates only; no reader call")


def cli(a) -> int:
    from . import store
    con = store.connect()
    if a.undo:
        if not (a.log and os.path.exists(a.log)):
            print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
            return 2
        got, err = _locked(con, undo, a.log)
        print(json.dumps({"error": err} if err else got, indent=1))
        return 1 if err else 0
    if a.apply and not on():
        print(json.dumps({"skipped": "ATLAS_RESTORE_RETIRED=0"}))
        return 0
    log = a.log or str(store.DB.parent / "logs" / f"restore-retired-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if a.apply and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    p = json.load(open(a.plan)) if a.plan else plan(con, a.since, model=not a.no_model, workers=a.workers,
                                                    limit=a.limit)
    if a.report and not a.plan:
        with open(a.report, "w") as f:
            json.dump(p, f, indent=1, default=str)
    res = {k: v for k, v in p.items() if k != "rows"} | {
        "restore": [{"deal_id": r["deal_id"], "title": r["title"], "found_on": r.get("found_on"), "why": r.get("why")}
                    for r in p["rows"] if r.get("verdict") == "serve"][:40]}
    if a.apply:
        got, err = _locked(con, apply, p, log)
        if err:
            print(json.dumps({"error": err}))
            return 1
        res["applied"] = got
        res["log"] = log
    print(json.dumps(res, indent=1, default=str))
    return 0
