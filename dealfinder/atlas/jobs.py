"""Atlas operator commands (docs/ATLAS.md "Upkeep"): the morning refresh, onboarding, the chain cycle and the
maintenance commands over the stored graph, with the upkeep budget class they share.

    python -m dealfinder.atlas.jobs --help                  every command
    python -m dealfinder.atlas.jobs status                  the jobs table by status, upkeep's spend and limits
    python -m dealfinder.atlas.jobs windows | dishes [--llm-usd N] [--dry-run]   (typed time windows, dish links)
    python -m dealfinder.atlas.jobs housekeep [--apply] [--keep-days 30]     (the operator's DB tidy-up)
    python -m dealfinder.atlas.jobs retag [--llm-usd N] [--dims D] [--add-only] [--dry-run]
    python -m dealfinder.atlas.jobs only-alcohol [--usd N] [--dry-run]   (is each offer alcohol only? stored once)
    python -m dealfinder.atlas.jobs drop-non-us [--dry-run | --apply] [--sample N] [--undo [--venue ID]]   (US-only scope; no fetch)
    python -m dealfinder.atlas.jobs page-set (--url U | --deal D) [--file F] [--answer A.json | --ask] --dry-run
                                            (one page's stored rows, its new set and the reconcile decisions; no writes)
    python -m dealfinder.atlas.jobs page-set-replay --answers DIR (--dry-run | --apply) [--url U] [--urls-file F]
                                            [--second-look --second-look-answers DIR2]   (saved answers, today's rules)
    python -m dealfinder.atlas.jobs page-set-replay --log data/logs/page-set-<day>.jsonl (--dry-run | --apply)
                                            [--raw-db COPY] [--as-read] [--allow-live]   (a morning's logged reads,
                                                                                          store-only)
    python -m dealfinder.atlas.jobs unretire-still-on-page --since ISO [--text-since ISO] (--dry-run | --apply)
    python -m dealfinder.atlas.jobs restore-source-retired [--since ISO] [--deal ID ...] [--relink-unread] [--reread-sources] [--apply --log F | --undo F]
                                                                                             (store only)
    python -m dealfinder.atlas.jobs hold-unpriced (--dry-run | --apply)                      (store only)
    python -m dealfinder.atlas.jobs unpriced-fill [--apply --log F [--plan REPORT] | --undo --log F] [--report F]
                                            [--no-model]   (stored pages; the page-set reader, no fetch)
    python -m dealfinder.atlas.jobs restore-retired [--since ISO] [--apply --log F [--plan REPORT] | --undo --log F]
                                            [--report F]   (stored pages; the adjudicator's two readers, no fetch)
    python -m dealfinder.atlas.jobs menu-pdf-fill [--retired-since ISO] [--apply --log F [--plan REPORT] | --undo --log F]
                                            [--report F]   (fetches the cited page and the menu PDFs it links: robots,
                                            our UA; the page-set reader)
    python -m dealfinder.atlas.jobs evidence-units [--apply] [--url U | --urls-file F | --area NAME] [--report] [--show]
                                            (store only; ATLAS_EVIDENCE_UNITS=1 to write)
    python -m dealfinder.atlas.jobs unit-read [--apply --log F | --undo --log F] [--url U | --urls-file F | --area NAME]
                                            [--no-check] [--report] [--queue]   (stored pages; model, no fetch)
    python -m dealfinder.atlas.jobs unit-check [--scan] [--limit N]             (exit 0 pass / 1 fail / 2 no verdict)
    python -m dealfinder.atlas.jobs hold-other-location [--apply --log F | --undo --log F] [--cause C ...] [--report F]
                                            (store only; another location's page or PDF cited for this venue)
    python -m dealfinder.atlas.jobs repair-row-terms (--dry-run | --apply) [--kind K ...] [--undo] [--report F]
                                            (store only; code / channel from the row's own words, closure start dates)
    python -m dealfinder.atlas.jobs hold-row-terms (--dry-run | --apply) [--cause C ...] [--report F]   (store only;
                                            served rows whose days / start date / channel the page does not state)
    python -m dealfinder.atlas.jobs quote-times (--dry-run | --apply --log F | --undo --log F) [--report F]
                                            (store only; empty days / hours from the row's own quote lines)
    python -m dealfinder.atlas.jobs window-fixes --fix dates|all-night|windows (--dry-run | --apply --log F |
                                            --undo --log F) [--report F]; wrong-branch-report --report F (store only)
    python -m dealfinder.atlas.jobs brand-site [--dry-run | --apply --log F | --undo --log F] [--report F]
                                            (store only; rows unserved as site_contradicts on a brand's own site
                                            that names a sibling branch, judged again by tier rule v11)
    python -m dealfinder.atlas.jobs wrong-site [--dry-run | --apply --log F | --undo --log F] [--report F]
                                            (store only; served rows from a site whose stored pages place it in
                                            another town than the venue: tiers.far_site)
    python -m dealfinder.atlas.jobs unread-verdicts [--dry-run | --apply [--log F] | --undo --log F] [--urls F]
                                            (store only; verdicts written while the model's usage limit held)
    python -m dealfinder.atlas.jobs throttle-refusals [--dry-run | --apply [--log F] | --undo --log F] [--urls F]
                                            (store only; refusals recorded from an HTTP 429 taken back: sites to the
                                            pool, ladder steps undone; the shared rest file too)
    python -m dealfinder.atlas.jobs eval-recall --old A.json[,B.json] --new A.json[,B.json] [--exclude F]
                                            (result files only; the change test's recall half: paired, by venue)

(2026-11-24, docs/DECISIONS.md "Ask-time discovery removed") This module was also the ask-time job queue: an ask in
an area nobody had read queued cell jobs that a worker process ran (`request`, `wait`, `run_job`, `jobs work`,
`jobs warm`). That path is gone: an ask is answered from the store, and a city has data only after `jobs onboard`
and the morning `jobs refresh`. The `jobs` table is no longer a queue. Its old rows stay as they are (search still
reads a cell's `done` rows as "searched"), and the brand jobs and screen slices of the commands below still write
one row per run with kind 'upkeep' (UPKEEP_KIND), their record and cost.

The upkeep ledger (2026-11-20; review of #42): every command that spends (`jobs refresh`, `refresh-audit`,
`refresh-reeval`, `brands-refresh` and the chain watch's brand jobs, `chain-review`, `onboard`'s screen, `catch-up`)
records its model cost under '@upkeep' in the ledger (meta 'spend:<utc date>:<run>:<key>@upkeep') and its runs started
(meta 'upkeep_starts:<date>'); `status` reports both. (2026-11-27, docs/DECISIONS.md "Pacing limits removed") Model
calls run on the owner's fixed-price subscription, so these are bookkeeping: there is no daily ceiling and no per-run
--usd unless an operator sets one by hand (ATLAS_UPKEEP_DAILY_USD / ATLAS_UPKEEP_DAILY_STARTS, or a command's --usd;
unset = none). The runaway-loop stop is atlas/modelpool.Guard (consecutive model failures), not a spend cap. Nothing
here calls an LLM directly except `catch-up` (atlas/catchup.py), which reads stored page text with the model and
never fetches.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from . import store

# (review of #42) upkeep's ledger, per UTC day: its spend ('@upkeep' rows: chain cycles, `jobs watch` extraction,
# `jobs onboard`'s screen, the refresh, the reviewer, catch-up) and its runs started (brand jobs, screen slices,
# reviewer calls, extraction calls), counted in meta 'upkeep_starts:<date>'.
# (2026-11-27, "Pacing limits removed") no default ceiling on either: the calls run on the fixed-price subscription and
# a ceiling only stalled the backlog (the 03:00 job's $8 and the 2,000 starts were reached by catch-up days). An
# operator may still bound a day by hand: a positive ATLAS_UPKEEP_DAILY_USD / ATLAS_UPKEEP_DAILY_STARTS. Unset, empty
# or 0: none. A loop that keeps failing is stopped by atlas/modelpool.Guard instead.


def _cap_env(name: str, kind=float):
    try:
        v = kind(os.environ.get(name, "").strip() or 0)
    except ValueError:
        return None
    return v if v > 0 else None


UPKEEP_DAILY_USD = _cap_env("ATLAS_UPKEEP_DAILY_USD")
UPKEEP_DAILY_STARTS = _cap_env("ATLAS_UPKEEP_DAILY_STARTS", int)
UPKEEP_KIND = "upkeep"             # jobs rows of the upkeep class's runs (brand jobs, screen slices)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def starts_last_hour(con, upkeep: bool = True) -> int:
    """Runs of the upkeep class started in the last hour (jobs rows of kind UPKEEP_KIND)."""
    return con.execute(f"SELECT COUNT(*) FROM jobs WHERE started_at IS NOT NULL AND started_at > ? AND "
                       f"COALESCE(kind,'') = '{UPKEEP_KIND}'", (_iso(_now() - timedelta(hours=1)),)).fetchone()[0]


def upkeep_room(con, start: bool = False) -> str | None:
    """None when upkeep may start another run today (UTC), else why not (its daily spend ceiling, or its daily run
    count). start=True also counts the run that is about to start (only when there is room)."""
    day = _now().date().isoformat()
    usd_cap, starts_cap = UPKEEP_DAILY_USD, UPKEEP_DAILY_STARTS
    if usd_cap is not None:
        spent = spend_by_day(con, upkeep=True).get(day, 0.0)
        if spent >= usd_cap:
            return f"upkeep daily ceiling ${usd_cap:.2f} reached (${spent:.2f} spent today; set by hand)"
    if starts_cap is not None:
        row = con.execute("SELECT v FROM meta WHERE k=?", (f"upkeep_starts:{day}",)).fetchone()
        n = int(row[0]) if row and str(row[0]).isdigit() else 0
        if n >= starts_cap:
            return f"upkeep daily run limit {starts_cap} reached (set by hand)"
    if start:
        con.execute("INSERT INTO meta VALUES (?, '1') ON CONFLICT(k) DO UPDATE SET v=CAST(CAST(v AS INTEGER) + 1 AS TEXT)",
                    (f"upkeep_starts:{day}",))
        con.execute("DELETE FROM meta WHERE k >= 'upkeep_starts:' AND k < ?",
                    (f"upkeep_starts:{(_now() - timedelta(days=8)).date().isoformat()}",))
        con.commit()
    return None


def record_upkeep_spend(con, key: str, usd: float, run: str | None = None) -> None:
    """One upkeep ledger row (spend_by_day(upkeep=True)) for a run that has no jobs row of its own (a screen slice)."""
    import uuid
    if usd and usd > 0:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    (f"spend:{_now().date().isoformat()}:{run or uuid.uuid4().hex}:{key}@upkeep", str(float(usd))))
        con.commit()


def status() -> dict:
    """The jobs table by status (no queue: these are past runs and the upkeep class's records), upkeep's limits and
    the spend ledger by day."""
    con = store.connect()
    by = {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM jobs GROUP BY 1")}
    today = _now().date().isoformat()
    days = spend_by_day(con)
    return {"jobs": by,
            "upkeep": {"starts_last_hour": starts_last_hour(con),
                       "spend_today_usd": round(spend_by_day(con, upkeep=True).get(today, 0.0), 4),
                       "day_ceiling_usd": UPKEEP_DAILY_USD,
                       "runs_today": int((con.execute("SELECT v FROM meta WHERE k=?",
                                                      (f"upkeep_starts:{today}",)).fetchone() or [0])[0] or 0),
                       "day_run_limit": UPKEEP_DAILY_STARTS},
            "spend_usd_by_day": {d: round(v, 4) for d, v in sorted(days.items())},
            "spend_usd_ledger_total": round(sum(days.values()), 4),
            "last_run_finished": con.execute("SELECT MAX(finished_at) FROM jobs").fetchone()[0]}


# ---------------- the operator's tidy-up, the backup and the backfills (docs/ATLAS.md "Upkeep") ----------------
BACKUP_KEEP_DAYS = 7
# (review of #71) operator-list actions that mean "re-read this row's page" (`jobs reread --file`)
REREAD_ACTIONS = ("re_extract", "reread", "unserve_reread")


def spent_today(con) -> float:
    """Recorded LLM cost (list-price equivalent) of jobs finished since UTC midnight: the day's ledger."""
    return spend_by_day(con).get(_now().date().isoformat(), 0.0)


def spend_by_day(con, upkeep: bool | None = None) -> dict[str, float]:
    """{UTC date: USD} from the spend ledger (meta 'spend:<utc date>:<run>:<key>', one row per run of a job:
    discover._finish), the single source of reported spend. The jobs table keeps only each key's LAST run (a re-run
    overwrites its cost_usd), so its sum under-reports a day with re-runs; it is never added up for spend. The
    ledger keeps 8 days. upkeep: None every row; True only upkeep's (keys ending '@upkeep'); False only the rest."""
    out: dict[str, float] = {}
    for k, v in con.execute("SELECT k, v FROM meta WHERE k >= 'spend:' AND k < 'spend;'"):
        if upkeep is not None and k.endswith("@upkeep") != upkeep:
            continue
        try:        # a negative row is never spend: it cannot buy headroom under the daily ceiling (review of #28)
            out[k[6:16]] = round(out.get(k[6:16], 0.0) + max(0.0, float(v)), 6)
        except (TypeError, ValueError):
            continue
    return out


# (2026-11-23, bloat cleanup) meta families nothing reads: 'robotsx:' and 'geo2:' (old caches, no reader since
# their readers changed), 'jobres:' (discover._finish's last-run phases, written for measuring, never read back) and
# 'repaired10:' (the round-10 menu repair's change log, never read back)
# (2026-11-26) 'ask:' (the removed ask-time discovery's per-ask kind notes; nothing writes or reads them since 11-24)
HOUSEKEEP_META = ("robotsx:", "geo2:", "jobres:", "repaired10:", "ask:")
# (2026-11-26) `jobs` rows of the removed ask-time discovery: 'cell:<cell>:<topic>' and 'map:<...>' (1,546 + 86 on the
# 11-26 copy, the newest finished 11-23). Nothing writes them since 2026-11-24 and nothing reads them since coverage and
# the landing page's area list moved to the sites read. Brand jobs keep their 'brand:' rows (run_brand writes its own;
# starts_last_hour counts kind 'upkeep').
HOUSEKEEP_JOBS = ("cell:", "map:")
HOUSEKEEP_KEEP_DAYS = 30           # `seen` / `requests` older than this go (ranking reads `seen` for 72 h at most)


def prune_request_log(con, keep_days: int = HOUSEKEEP_KEEP_DAYS, dry_run: bool = False) -> dict:
    """`jobs request-log-prune`: delete `requests` rows older than keep_days and `seen` rows last shown more than
    keep_days ago, and `demand_cell` days past venue_state.DEMAND_KEEP_DAYS. Only these three tables: the retention
    the privacy page states (https://dealsapi.dev/privacy, docs/DECISIONS.md 2026-12-15 "Request log kept 30 days,
    deleted every morning"). A morning step on the live store; the public server's snapshot is a copy of the live
    store made after the morning job, so it carries no older row either. No network, no LLM."""
    from . import venue_state
    cut = _iso(_now() - timedelta(days=keep_days))
    dcut = (_now() - timedelta(days=venue_state.DEMAND_KEEP_DAYS)).date().isoformat()
    q = {"requests": ("requests", "COALESCE(at, '') < ?", cut),
         "seen": ("seen", "COALESCE(last_shown, '') < ?", cut),
         "demand_cell": ("demand_cell", "day < ?", dcut)}
    out = {"keep_days": keep_days, "cut": cut, "dry_run": dry_run}
    for k, (table, where, arg) in q.items():
        try:
            out[k] = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (arg,)).fetchone()[0]
            if not dry_run and out[k]:
                con.execute(f"DELETE FROM {table} WHERE {where}", (arg,))
        except sqlite3.OperationalError as ex:  # a store without the table
            out[k] = f"skipped: {ex}"
    if not dry_run:
        con.commit()
    return out


def housekeep(con, dry_run: bool = True, keep_days: int = HOUSEKEEP_KEEP_DAYS) -> dict:
    """`jobs housekeep`: the operator's DB tidy-up (docs/ATLAS.md "Upkeep"; no network, no LLM; dry run unless told).
    - meta rows of HOUSEKEEP_META;
    - `jobs` rows of HOUSEKEEP_JOBS (the removed ask-time discovery's cell and map jobs; brand rows stay);
    - deal_tier rows of a deal that is gone, or rejected or expired more than keep_days ago (by last_checked), with no
      owner decision (deal_override) and no saved refresh retirement (a restore or refresh-reeval may need those);
    - rows left from the removed OpenStreetMap happy-hours leads (found_by tiers.OSM_FOUND_BY): expired, tier dropped;
    - `seen` rows last shown more than keep_days ago (rank.novelty_factor recovers in 72 h, shown_before is 24 h) and
      `requests` rows older than keep_days (a request log nothing reads);
    - `demand_cell` rows older than venue_state.DEMAND_KEEP_DAYS (90; the serving process also drops them once a day).
    Returns counts per item; a dry run counts and writes nothing."""
    from . import page_set, tiers
    cut = _iso(_now() - timedelta(days=keep_days))
    out: dict = {"dry_run": dry_run, "keep_days": keep_days, "meta": {}}
    for p in HOUSEKEEP_META:
        rng = (p, p[:-1] + chr(ord(p[-1]) + 1))
        out["meta"][p] = con.execute("SELECT COUNT(*) FROM meta WHERE k >= ? AND k < ?", rng).fetchone()[0]
        if not dry_run:
            con.execute("DELETE FROM meta WHERE k >= ? AND k < ?", rng)
    out["jobs"] = {}
    for p in HOUSEKEEP_JOBS:
        rng = (p, p[:-1] + chr(ord(p[-1]) + 1))
        out["jobs"][p] = con.execute("SELECT COUNT(*) FROM jobs WHERE key >= ? AND key < ?", rng).fetchone()[0]
        if not dry_run:
            con.execute("DELETE FROM jobs WHERE key >= ? AND key < ?", rng)
    gone = ("SELECT t.deal_id FROM deal_tier t LEFT JOIN deals d ON d.deal_id = t.deal_id WHERE d.deal_id IS NULL "
            "OR ((d.status = 'rejected' OR (d.status = 'expired' AND COALESCE(d.last_checked, '') < ?)) AND t.deal_id "
            "NOT IN (SELECT deal_id FROM deal_override) AND t.deal_id NOT IN (SELECT deal_id FROM refresh_retirement))")
    ids = [r[0] for r in con.execute(gone, (cut,))]
    osm = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE found_by = ? AND status = 'active'",
                                     (tiers.OSM_FOUND_BY,))]
    out["tier_rows_inactive"], out["osm_leads_expired"] = len(ids), len(osm)
    out["seen"] = con.execute("SELECT COUNT(*) FROM seen WHERE COALESCE(last_shown, '') < ?", (cut,)).fetchone()[0]
    out["requests"] = con.execute("SELECT COUNT(*) FROM requests WHERE COALESCE(at, '') < ?", (cut,)).fetchone()[0]
    from . import venue_state
    dcut = (_now() - timedelta(days=venue_state.DEMAND_KEEP_DAYS)).date().isoformat()
    out["demand_cell"] = con.execute("SELECT COUNT(*) FROM demand_cell WHERE day < ?", (dcut,)).fetchone()[0]
    # (2026-11-27) stored page bodies (page_raw) of a version the page no longer has: catch-up never reads them
    # (review of #84) also a body whose page was not confirmed for page_set.RAW_KEEP_H (72 h): page_set.prune_raw, also
    # run at the end of every refresh and catch-up
    cut_raw = (datetime.now(timezone.utc) - timedelta(hours=page_set.RAW_KEEP_H)).isoformat(timespec="seconds")
    out["page_raw_stale"] = con.execute(
        "SELECT COUNT(*) FROM page_raw t LEFT JOIN page_watch w ON w.url = t.url WHERE w.url IS NULL OR "
        "COALESCE(w.page_hash, '') != COALESCE(t.page_hash, '') OR COALESCE(w.checked_at, '') < ?", (cut_raw,)).fetchone()[0]
    # (2026-12-07, atlas/page_store.py) venue page texts not read for page_store.RETAIN_D days
    from . import page_store
    try:
        pcut = (datetime.now(timezone.utc) - timedelta(days=page_store.RETAIN_D)).isoformat(timespec="seconds")
        out["page_read_stale"] = con.execute("SELECT COUNT(*) FROM page_read WHERE read_at < ?", (pcut,)).fetchone()[0]
    except Exception:  # noqa: BLE001 - a store without the table
        out["page_read_stale"] = 0
    if not dry_run:
        page_set.prune_raw(con)
        page_store.prune(con)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            con.execute(f"DELETE FROM deal_tier WHERE deal_id IN ({','.join('?' * len(chunk))})", chunk)
        for did in osm:
            con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id=?", (store.now_iso(), did))
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", "osm_lead_removed"))
            con.execute("DELETE FROM deal_tier WHERE deal_id=?", (did,))
        con.execute("DELETE FROM seen WHERE COALESCE(last_shown, '') < ?", (cut,))
        con.execute("DELETE FROM requests WHERE COALESCE(at, '') < ?", (cut,))
        con.execute("DELETE FROM demand_cell WHERE day < ?", (dcut,))
        con.commit()
    return out


# (2026-12-22) every atlas-*.db copy in data/backups rotates with its -shm and -wal, an operator's named copy too. Daily is
# the morning's copy before the refresh (atlas-pre-refresh-<date>.db: the gate's `pre`); every other name is "other"
BACKUP_KEEP_DAILY = 3
BACKUP_KEEP_OTHER = 2
_BACKUP_FILE = re.compile(r"(atlas-.*\.db)(-shm|-wal)?")
_BACKUP_DAILY = re.compile(r"atlas-pre-refresh-\d{4}-\d\d-\d\d\.db")
LSOF = "/usr/sbin/lsof"


def old_backups(d) -> list:
    """The files backup_db's rotation removes from folder d (deletes nothing): all but the newest BACKUP_KEEP_DAILY daily
    and BACKUP_KEEP_OTHER other copies, and any past BACKUP_KEEP_DAYS but the newest daily one. Never a copy with a file
    that is open or younger than a day, and nothing at all when lsof cannot say what is open."""
    import subprocess
    now, copies, kept, old = _now().timestamp(), {}, {True: 0, False: 0}, []
    for f in d.glob("atlas-*.db*"):
        if m := _BACKUP_FILE.fullmatch(f.name):
            try:
                at = f.stat().st_mtime
            except FileNotFoundError:       # sqlite removed its -wal/-shm since the listing: in use just now, so young
                if not m[2]:
                    continue                # the copy itself: another run's rotation took it, it holds no place
                at = now
            copies.setdefault(d / m[1], {})[f] = at
    for db, files in sorted(copies.items(), key=lambda c: -c[1].get(c[0], 0)):
        daily, days = bool(_BACKUP_DAILY.fullmatch(db.name)), (now - files.get(db, 0)) / 86400
        keep = db in files and kept[daily] < (BACKUP_KEEP_DAILY if daily else BACKUP_KEEP_OTHER) and (
            days <= BACKUP_KEEP_DAYS or (daily and not kept[daily]))
        kept[daily] += db in files
        if not keep and now - max(files.values()) > 86400:
            old.append(files)
    if not old:
        return []
    try:
        r = subprocess.run([LSOF, "-Fn", "--", *(str(f.resolve()) for fs in old for f in fs)], capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.stderr.strip():
        return []
    used = {x[1:] for x in r.stdout.splitlines() if x.startswith("n")}
    return sorted(f for fs in old if not any(str(f.resolve()) in used for f in fs) for f in fs)


def backup_db(tag: str | None = None) -> str:
    """Copy the graph with sqlite's online backup (safe while the server writes) to data/backups/atlas-<date>.db and
    delete what old_backups names. Returns the path written.

    (2026-12-06, board #241) The FIRST copy of a UTC day is never replaced: a later run that day writes
    atlas-<date>T<HHMMSS>Z.db beside it. Before, a second run
    replaced the day's file, so a store-only job run after the morning refresh overwrote the copy of the store
    before the refresh, which the daily gate reads as its `pre` copy. tag='pre-refresh' (jobs.refresh_prelude)
    names the copy atlas-pre-refresh-<date>.db, the name docs/eval/README.md gives, whatever ran earlier that day;
    the same first-copy rule holds for it."""
    import sqlite3
    if tag not in (None, "pre-refresh"):
        raise ValueError(f"backup_db: unknown tag {tag!r}")
    d = store.DB.parent / "backups"
    d.mkdir(exist_ok=True)
    now = _now()
    today = now.date()
    stem = f"atlas-{tag + '-' if tag else ''}{today.isoformat()}"
    dest = d / f"{stem}.db"
    if dest.exists():
        dest = d / f"{stem}T{now.strftime('%H%M%S')}Z.db"
    tmp = dest.with_suffix(".db.part")
    tmp.unlink(missing_ok=True)          # (review of #62) a copy a crashed run left half-written
    try:
        dst = sqlite3.connect(tmp)
        try:
            with dst:
                store.connect().backup(dst)
        finally:
            dst.close()
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)      # a failed copy (disk full) never stays behind taking the space
        raise
    for f in old_backups(d):
        f.unlink(missing_ok=True)
    return str(dest)


def windows_backfill(con, dry_run: bool = False) -> dict:
    """Every deal's time windows (atlas/windows.py), from its stored row: rows any write path changed since are
    brought back in line (until then search serves their packed fields)."""
    from . import windows
    return windows.backfill(con, dry_run=dry_run)


def dishes_backfill(con, dry_run: bool = False, llm_usd: float = 0.0) -> dict:
    """Every deal's dish links (atlas/dishes.py), from its stored row (rules, curated links, stored model verdicts);
    idempotent. With llm_usd > 0, then the model pass for item names the rules leave unlinked (at most that spend)."""
    from . import dishes
    out = dishes.backfill(con, dry_run=dry_run)
    if llm_usd > 0:
        out["llm"] = dishes.llm_place(con, llm_usd, dry_run=dry_run)
    return out


def refresh_prelude() -> dict:
    """What `jobs refresh` does first (2026-11-24: moved here from the removed `jobs upkeep`, so both still run every
    morning with the morning job's refresh): the day's backup of the graph (backup_db), then deals past their stated
    end date expired (discover.expire_past_end; rank already hides them, this keeps the table honest). No network, no
    LLM. (review of #62) The backup comes before any write, and a failed backup stops everything: `stopped` is True,
    nothing is expired and the refresh does not run (`jobs refresh` exits 2, and ops/atlas-morning.sh then runs no
    later step), so no morning writes without that day's copy. A failed expiry is only reported in `errors`.
    Returns {"backup", "expired_past_end", "stated_end", "chain_offers_ended", "errors", "stopped"}."""
    from . import discover
    out: dict = {"backup": None, "expired_past_end": None, "stated_end": None, "chain_offers_ended": None, "errors": [],
                 "stopped": False}
    try:
        out["backup"] = backup_db(tag="pre-refresh")
    except Exception as ex:  # noqa: BLE001 - reported; nothing below runs
        out["errors"].append(f"backup: {type(ex).__name__}: {ex}"[:300])
        out["stopped"] = True
        return out
    try:
        r = discover.expire_past_end()
        out["expired_past_end"], out["stated_end"] = r["expired"], r["stated_end"]
    except Exception as ex:  # noqa: BLE001
        out["errors"].append(f"expire_past_end: {type(ex).__name__}: {ex}"[:300])
    try:
        # (2026-12-15) a chain set to `stop` (atlas/brand_policy.py) is withdrawn the next morning
        out["brand_policy_withdrawn"] = discover.withdraw_stopped_brands()
        # (2026-12-15) and rows that rest only on an archive copy of a site that refused us
        out["archive_after_refusal"] = discover.withdraw_archive_after_refusal()
    except Exception as ex:  # noqa: BLE001
        out["errors"].append(f"withdraw_stopped_brands: {type(ex).__name__}: {ex}"[:300])
    try:
        # (2026-11-27, after #78) the chain table agrees with `deals` every morning: an offer whose brand row is
        # expired, or that only third parties state, is ended (chain_offers.agree_with_deals; store only)
        from . import chain_offers
        con = store.connect()
        out["chain_offers_ended"] = chain_offers.agree_with_deals(con)["ended"]
        con.commit()
    except Exception as ex:  # noqa: BLE001
        out["errors"].append(f"chain agree_with_deals: {type(ex).__name__}: {ex}"[:300])
    return out


OPEN_FILES = 8192


def raise_open_files(want: int = OPEN_FILES) -> int:
    """(2026-12-16) Lift this process's soft open-file limit to `want` (at most the hard limit) and return it. launchd
    starts jobs at a soft 256; the national loop's 4 areas x 2 lanes of fetches ran out mid-run (Errno 24 on 5
    areas' reports, 4,617 event loops that could not open their socket pair, so those slices fetched nothing)."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = want if hard == resource.RLIM_INFINITY else min(want, hard)
        if soft != resource.RLIM_INFINITY and soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        return resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (ImportError, ValueError, OSError):
        return -1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.jobs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="the jobs table by status, upkeep's spend and limits (read-only)")
    x = sub.add_parser("usage", help="(2026-12-21, dealfinder/usage.py) the subscription's weekly limit: %% used (the "
                                     "CLI's own reading), split by job and step from the call ledger (estimate), the "
                                     "reset time and the projection; --estimate NAME --n N: a run's %% of the week")
    x.add_argument("--week", action="store_true", help="also the last 7 days by day and job")
    x.add_argument("--estimate", default=None, help="row-check-recheck | row-check | adjudicate | carried-recheck | "
                                                    "any ledger step name (then --n is model calls)")
    x.add_argument("--n", type=int, default=None, help="rows (or calls) for --estimate")
    x.add_argument("--today", action="store_true", help="write deals-api-data/usage/today.json, print the one line")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-probe", action="store_true", help="no fresh reading (one tiny Haiku call) when the ledger's "
                                                           "newest is older than 15 minutes")
    o = sub.add_parser("outcomes", help="what log_outcome recorded: helped / did not help / saved (no LLM, no network)")
    o.add_argument("--days", type=int, default=30)
    x = sub.add_parser("housekeep", help="the operator's DB tidy-up (housekeep()): meta families nothing reads, tier rows "
                                         "of long-inactive deals, leftover OSM lead rows, `seen` / `requests` past "
                                         "--keep-days; a dry run (counts only) unless --apply (no LLM, no network)")
    x.add_argument("--apply", action="store_true")
    x.add_argument("--keep-days", type=int, default=HOUSEKEEP_KEEP_DAYS)
    x = sub.add_parser("request-log-prune", help="(2026-12-15) delete `requests` / `seen` rows older than --keep-days "
                                                 "(30) and `demand_cell` past 90 days: the privacy page's retention, "
                                                 "a morning step (no LLM, no network)")
    x.add_argument("--keep-days", type=int, default=HOUSEKEEP_KEEP_DAYS)
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("market-export", help="(2026-12-15, atlas/market.py) aggregate the public server's market-data "
                                             "bank (area x UTC hour-of-week x kind) with cells under --k asks "
                                             "suppressed, to a local file or stdout; releases nothing (no LLM, no "
                                             "network, no store)")
    x.add_argument("--bank", default=os.environ.get("ATLAS_MARKET_BANK") or "/opt/dealsapi-public/data/market",
                   help="the bank folder (default $ATLAS_MARKET_BANK, else /opt/dealsapi-public/data/market)")
    x.add_argument("--out", default="-", help="output file ('-' = stdout)")
    x.add_argument("--k", type=int, default=10, help="minimum asks per published cell (default 10)")
    x.add_argument("--policy-version", default=None, help="only events banked under this policy_version")
    x.add_argument("--since", default=None, help="first UTC hour included, e.g. 2026-12-18T00:00Z")
    x.add_argument("--until", default=None, help="first UTC hour excluded")
    x.add_argument("--format", choices=("csv", "json"), default="csv")
    x = sub.add_parser("page-store", help="(2026-12-07, atlas/page_store.py) the venue page store (table page_read; "
                                          "switch ATLAS_PAGE_STORE, default on): its size, and with --prune the "
                                          "texts not read for ATLAS_PAGE_STORE_DAYS dropped (no LLM, no network)")
    x.add_argument("--prune", action="store_true")
    x = sub.add_parser("h3-backfill", help="(2026-12-09, graph plan PR 19) set venues.h3, the venue's H3 cell at "
                                           "store.H3_RES, where it is NULL or stale; idempotent, batched commits "
                                           "(no LLM, no network). Take the morning lock and db-write on the live file")
    x.add_argument("--batch", type=int, default=5000)
    x = sub.add_parser("typed-facts", help="(2026-12-09, graph plan PR 20) compare the serving holds and venue facts in "
                                           "meta with their typed tables (hold, venue_hours, venue_closure, "
                                           "venue_closed_days, venue_closed); --apply first copies meta into them. "
                                           "Exit 1 when a difference is left (no LLM, no network)")
    x.add_argument("--apply", action="store_true")
    x = sub.add_parser("windows", help="derive every deal's typed time windows (time_window) from its stored row and "
                                       "its own words; idempotent (no LLM, no network)")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("dishes", help="link every deal's title and items to Dish objects (deal_dish) by the ontology's "
                                      "rules, curated links and stored model verdicts; idempotent (no network)")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--llm-usd", type=float, default=0.0, help="then send item names the rules leave unlinked to the "
                   "extraction model (at most this spend); verdicts are kept in meta dishllm:<name>")
    x = sub.add_parser("retag", help="recompute every tag of every active deal from its own fields (no LLM, no network)")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--llm-usd", type=float, default=0.0, help="then send rows the tagger left without an item "
                   "or a specific kind of deal to the extraction model, many rows a call, up to this many USD")
    x.add_argument("--dims", default="", help="only these tag dimensions, comma-separated (e.g. 'item' after "
                   "new ontology items: a full retag also re-derives dayparts, categories and bases)")
    x.add_argument("--add-only", action="store_true", help="add tags the tagger now finds, remove none (tags "
                   "the extraction model or an older tagger set stay)")
    x.add_argument("--log", default="", help="append one JSON line per changed deal and dimension (old, new) to this file")
    x = sub.add_parser("only-alcohol", help="store whether each offer is alcohol only (dealfinder/directory.py): the "
                       "offers with no answer or new words, many rows a call")
    x.add_argument("--usd", type=float, default=2.0, help="spend at most this much (default 2)")
    x.add_argument("--dry-run", action="store_true", help="count only")
    x = sub.add_parser("revalidate", help="re-validate stored venue deals against the page each cites with today's "
                                          "ingest rules (page_checks) and expire what the page rules out: another "
                                          "country's site, a footnote keeping it from this branch, a passed date or "
                                          "season; --llm-usd adds the page-backed row check (network through the "
                                          "polite fetcher, rests honoured; idempotent)")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--report", default="", help="write the changed rows as JSON lines to this file")
    x.add_argument("--limit", type=int, default=20000, help="at most this many distinct pages")
    x.add_argument("--venues", default="", help="only these venue ids, comma-separated")
    x.add_argument("--llm-usd", type=float, default=0.0, help="then check each page's rows with one no-web call "
                   "(discover.verify_rows, sonnet) until this much is spent; it only expires rows it finds another "
                   "location's, not an offer, or over")
    x.add_argument("--llm-since", default="", help="send only rows first seen on or after this ISO time")
    x = sub.add_parser("graph-build", help="(plan PR 24, docs/GRAPH-ARCHITECTURE.md 3.5) snapshot the store, build "
                                           "graph.db (DuckDB, servable public rows) and evidence.db (the rest), run "
                                           "the checks, swap atomically; reads the store only")
    x.add_argument("--out", default="", help="graph folder (default DEALFINDER_GRAPH_DIR, else graph/ beside the store)")
    x.add_argument("--parity", default="sample", choices=("off", "sample", "full"),
                   help="parity with the old read before the swap (full: every occupied cell, minutes)")
    x.add_argument("--no-swap", action="store_true", help="build and check, leave graph.<id>.db beside the live one")
    x = sub.add_parser("tiers", help="serving tier of every active venue deal (atlas/tiers.py: confirmed / stated / "
                                     "unserved) from its cited page, read once through the polite fetcher (rests "
                                     "honoured) or from --pages; idempotent")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--report", default="", help="write every row's tier, reasons and features as JSON lines")
    x.add_argument("--pages", default="", help="a page cache (SQLite table page: url, text, at) read instead of fetching")
    x.add_argument("--no-fetch", action="store_true", help="never fetch; a row whose page is not in --pages keeps its tier")
    x.add_argument("--snapshots", action="store_true", help="read a cited page not in --pages from the text stored with "
                                                            "the rows (page_snapshot), unless older than the row's last read; "
                                                            "such a row changes only when rule v10 / v9 takes it out")
    x.add_argument("--save-pages", default="", help="write the pages read to this SQLite file (table page), for a later "
                                                    "run with --pages FILE --no-fetch (dry run first, then the real run "
                                                    "without asking any site again)")
    x = sub.add_parser("registry-gaps", help="chains on the map (3+ venues, 2+ cells, US) with no brand-registry entry, "
                                             "most venues first (read-only; no LLM, no network)")
    x.add_argument("--top", type=int, default=40)
    x = sub.add_parser("brands", help="give brand_key to multi-branch names the map does not tag (no LLM, no network)")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("hours-check", help="stored opening hours against the deals each venue's own page confirms: mark "
                                           "doubtful hours, take explicitly closed days off deals (no LLM, no network)")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("brands-refresh", help="expire chain offers that are over, then read each chain's own pages "
                                              "(data/seed/brand_pages.json; network + one cheap extraction a chain)")
    x.add_argument("brand_keys", nargs="*", help="brand keys; default: the --top chains by branches in --box")
    x.add_argument("--top", type=int, default=60)
    x.add_argument("--box", default="nyc", help="'nyc' or 'south,west,north,east'")
    x.add_argument("--agent", action="store_true", help="allow the web-search agent for a chain none of whose pages "
                                                        "could be read (at most once a week per chain; costs 10-20 cents)")
    x.add_argument("--force-agent", action="store_true",
                   help="(2026-12-11) with --agent and named brand keys only: run the agent for these chains now, "
                        "whatever its weekly clock says (a re-read after a prompt or rule fix); use with --no-expire")
    x.add_argument("--parallel", type=int, default=3)
    x.add_argument("--source", choices=("both", "deals", "press"), default="both",
                   help="deals: the chain's deals / offers pages only; press: its newsroom releases only (and, with "
                        "--agent, its releases on press wires); both (default)")
    x.add_argument("--seed-top", type=int, default=0, help="also the top N chains of data/seed/chain_seed.json (a "
                                                           "chain the registry lacks is read from its probed pages)")
    x.add_argument("--usd", type=float, default=float("inf"), help="stop starting brand jobs once this run spent this "
                                                                    "much (default: no ceiling; was $10)")
    x.add_argument("--no-expire", action="store_true",
                   help="skip the first step, discover.expire_brand_stale (store-wide: expires chain offers that "
                        "are over AND repairs stored rows: dedupe, foreign quotes, regions, trust): read the chains only")
    x.add_argument("--seed-unread", type=int, default=0,
                   help="also up to N seed chains never read by the chain cycle that have a branch in an onboarded "
                        "area, most branches first (chain_offers.unread_seed; with --dry-run: the list only)")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("chain-brands", help="a `brands` row for every chain a chain offer is stored under and that "
                                            "has none (the seed's key is not always the map's); store-only, dry run "
                                            "by default")
    x.add_argument("--apply", action="store_true")
    x.add_argument("--undo", action="store_true", help="delete the rows the --log file names (only rows still as "
                                                       "written)")
    x.add_argument("--log", default="", help="JSON file of the rows written (--apply writes it, --undo reads it)")
    x = sub.add_parser("chain-review", help="the chain offer table's daily settle: the page check (no LLM), then an "
                                            "independent agent (claude -p, no tools) on the review queue, then the "
                                            "owner's diff file <db dir>/reports/chain-diff-<day>.md")
    x.add_argument("--max", type=int, default=None, help="queued items sent to the reviewer this run (default: all; "
                                                         "was 60)")
    x.add_argument("--usd", type=float, default=None, help="stop starting reviewer calls once this much is spent "
                                                           "(default: no ceiling; was $1)")
    x.add_argument("--model", default=None, help="reviewer model (default chain_offers.REVIEW_MODEL)")
    x.add_argument("--no-recheck", action="store_true", help="skip the page check")
    x.add_argument("--no-llm", action="store_true", help="page check and diff file only")
    x.add_argument("--reconsider-excluded", action="store_true",
                   help="queue once, for the reviewer, offers the agent excluded with no sign-up / first-order / paid "
                        "gate (free-rewards and app offers are served labelled)")
    x.add_argument("--retry-held", action="store_true", help="send verdicts held back by the quote checks to the "
                                                               "reviewer once more")
    x.add_argument("--report-dir", help="where the diff file goes (default: reports/ beside the DB)")
    x = sub.add_parser("chain-revalidate", help="every served chain offer through the proposal rules again on its own "
                                                "pages (who it feeds, hand-read terms, app / rewards gates its words "
                                                "state); each change logged; idempotent (also the first step of "
                                                "chain-review)")
    x.add_argument("--no-fetch", action="store_true", help="the offers' stored quotes only, no page reads")
    x = sub.add_parser("chain-override", help="the owner's decision on one chain offer, never changed by later runs")
    x.add_argument("offer_id")
    x.add_argument("status", choices=("active", "uncertain", "excluded", "ended", "rejected"))
    x.add_argument("--note")
    x = sub.add_parser("deal-override", help="the owner's decision on one local (venue) deal, recorded with the time and "
                                             "reason and never undone by later runs (refresh, tiers, re-extraction): "
                                             "rejected | unserved | restore (atlas/overrides.py; no network)")
    x.add_argument("deal_id")
    x.add_argument("status", choices=("rejected", "unserved", "restore"))
    x.add_argument("--reason", default="", help="why (required for rejected and unserved)")
    x = sub.add_parser("deal-overrides", help="list the owner's decisions on local deals in force (--all: the whole "
                                              "change log); --reapply puts them back on their deals (idempotent)")
    x.add_argument("--all", action="store_true")
    x.add_argument("--json", action="store_true")
    x.add_argument("--reapply", action="store_true")
    x.add_argument("--inherited", action="store_true", help="(2026-11-29) the inherited decisions in force with the "
                                                           "decided row's and their own terms, and which the same-terms "
                                                           "rule would lift (would_lift); read-only, lifts nothing")
    x = sub.add_parser("menu-repair", help="round 10: re-judge stored menu rows (own-domain page, branch URL, seasonal "
                                           "items, head-noun family, item ceilings, 'from' prices, brunch-menu items, "
                                           "shared_menu caveat); no fetching, no LLM")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("menu-items", help="regular menu prices of one city from held pages (atlas/menu_items.py); "
                                          "no fetching; without --apply only counts, with it Haiku reads up to --usd")
    x.add_argument("--apply", action="store_true")
    x.add_argument("--recheck", action="store_true", help="only compare the stored items, of every city, with the newest held "
                                                          "pages; no model")
    x.add_argument("--city", help="whose pages to read, as data/seed/national_first.json names it (\"San Francisco, CA\")")
    x.add_argument("--undo", metavar="RUN", help="take one run back, by the run time it printed")
    x.add_argument("--usd", type=float, default=2.6, help="stop reading at this list-price cost (0.1%% of a week)")
    x.add_argument("--limit", type=int, help="read at most this many pages")
    x = sub.add_parser("menu-takedown", help="hold one menu price out of the answers, or put it back (atlas/menu_items.py); the "
                                             "public server follows at the next ops/public-switch.sh --data")
    x.add_argument("venue_id")
    x.add_argument("dish", help="its name as the answer lists it")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--reason")
    g.add_argument("--restore", action="store_true")
    x = sub.add_parser("venue-layers", help="Overture places, NYC DOHMH inspections and NY SLA licences over the box's "
                                            "venues: websites, phones, new venues, possibly-closed and alcohol flags "
                                            "(network: bulk open data, no LLM; downloads cached in data/cache)")
    x.add_argument("--box", default="nyc", help="'nyc' or 'south,west,north,east'")
    x.add_argument("--undo", choices=("overture", "dohmh", "sla"), help="reverse one layer's last run and stop")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("relay-tiles", help="(2026-12-04) the venue layers again over an area's loaded map tiles from "
                                           "CACHED Overture blocks and city pulls only (no network, no LLM). Dry run "
                                           "by default (the real change, rolled back); --apply snapshots the tiles "
                                           "to --log first; --undo restores that snapshot (point in time: undo "
                                           "promptly, before other jobs write those tiles)")
    x.add_argument("--area", required=True, help="an onboarded area (as `jobs onboard`)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true", help="restore the snapshot in --log")
    x.add_argument("--log", help="snapshot file (default data/logs/relay-tiles-<area>-<UTC time>.json; --apply "
                                 "refuses an existing file, --undo needs it)")
    x.add_argument("--no-backup", action="store_true")
    x = sub.add_parser("watch", help="change detection: conditional GET + normalised main-text hash of the chain and local "
                                     "pages we read; only a changed offer block goes to extraction (atlas/watch.py)")
    x.add_argument("--chains", action="store_true", help="every brand-registry page (archive-only pages left out)")
    x.add_argument("--urls", help="JSON file of extra targets [{url, scope, owner}]")
    x.add_argument("--due", action="store_true", help="only pages whose per-page cadence says they are due")
    x.add_argument("--extract", action="store_true", help="feed real offer changes to extraction (LLM)")
    x.add_argument("--summary", action="store_true", help="print page_watch counts and exit")
    x.add_argument("--dry-run", action="store_true")
    x = sub.add_parser("refresh", help="the morning refresh (atlas/refresh.py): link every stored local deal to its "
                                       "page, read each due page once (conditional GET, rests honoured), confirm each "
                                       "deal by its quote (no LLM), expire one only on a second miss on a later run, "
                                       "and send only new offer blocks that pass the noise filter to extraction; a real "
                                       "run first backs up the graph and expires deals past their stated end date")
    x.add_argument("--all", action="store_true", help="every enrolled page, not only those due")
    x.add_argument("--usd", type=float, default=float("inf"), help="stop starting extraction calls once this run "
                                                                    "spent this much (default: no ceiling; was $2)")
    x.add_argument("--no-extract", action="store_true", help="no LLM: new offer blocks stay queued (needs_extract)")
    x.add_argument("--wall", type=float, default=0, help="stop starting pages and calls after this many seconds "
                                                         "(default: none, every due page is read; was 3 h)")
    x.add_argument("--report", default="", help="append every deal found absent or expired as JSON lines")
    x.add_argument("--save-pages", default="", help="SQLite file: visible text of pages where a deal was absent")
    x.add_argument("--identity-cap", type=int, default=None,
                   help="identity page requests this run: home / contact pages of tier sites no watched page covers "
                        "(default: no cap, was 300; 0: none)")
    x.add_argument("--page-set-max", type=int, default=None,
                   help="(review of #81) page-set page reads this run (default ATLAS_PAGE_SET_MAX, unset: no cap, or "
                        "what is left of a 40-read trial armed with `jobs page-set-trial --arm`; 0: none): a page past "
                        "the cap is not read and keeps needs_extract; nothing is held or retired")
    x.add_argument("--link-only", action="store_true", help="only give every deal its refresh link (no network)")
    x.add_argument("--dry-run", action="store_true", help="link counts and due pages only (no network, no writes)")
    x = sub.add_parser("rescreen", help="the rescreen of no-offer sites by hand (atlas/rescreen.py): the oldest-screened "
                                        "`no_offers` sites' home pages read once (conditional, robots.txt, pacing and "
                                        "rests honoured); only an offer-like sign sends a site through the onboarding "
                                        "screen. Runs whatever ATLAS_RESCREEN says (the switch is for the step inside "
                                        "`jobs refresh`); holds the morning lock and refresh:lock")
    x.add_argument("--sites", type=int, default=None, help="sites this run (default: ATLAS_RESCREEN_SITES, else pool / "
                                                          "ATLAS_RESCREEN_DAYS plus the catch-up of sites near their "
                                                          "deadline; no hard cap)")
    x.add_argument("--max-requests", type=int, default=None, help="requests this run, pages and robots.txt (default "
                                                                  "ATLAS_RESCREEN_MAX_REQUESTS, unset: no cap; per-host "
                                                                  "and per-/24 limits always apply)")
    x.add_argument("--wall", type=float, default=None, help="seconds (default ATLAS_RESCREEN_WALL_S, unset: none)")
    x.add_argument("--usd", type=float, default=None, help="screen extraction spend this run (default "
                                                           "ATLAS_RESCREEN_USD, unset: no ceiling)")
    x.add_argument("--no-extract", action="store_true", help="pre-checks only: sites with an offer-like sign are left "
                                                            "for a later run (no screen, no LLM)")
    x.add_argument("--dry-run", action="store_true", help="the slice and its counts only (no network, no writes)")
    x.add_argument("--reread", action="store_true",
                   help="(2026-12-06) instead of the no-offer pool: the full screen again over watched (`offers`) "
                        "sites, which nothing reads in full since their screen. A site only gains: rows from pages "
                        "not watched yet, which are then watched. Least recently read first. Needs --sites")
    x.add_argument("--reread-screened", default="", help="(2026-12-09) with --reread: also sites the screen read and "
                                                         "stored nothing from, by verdict, comma-separated: no_offers, "
                                                         "no_offer_stored, unreadable (rescreen.SCREENED_REREAD); "
                                                         "they only gain, as a watched site does")
    x.add_argument("--read-before", default=None, help="with --reread: only sites last read in full before this ISO "
                                                       "date (the reader's last change)")
    x.add_argument("--days", type=float, default=30.0, help="with --reread: leave out a site read in full in the last "
                                                            "N days (default 30)")
    x.add_argument("--urls-file", default="", help="(2026-12-22) with --reread: only the home addresses in this file, "
                                                   "one a line, in its order (a ranked list; --sites takes the first N)")
    x = sub.add_parser("rolling-rebuild", help="one-off: rebuild the stored rows of every rolling day-by-day specials "
                                               "page from its newest stored text (atlas/rolling.py; no fetch): the "
                                               "parser's rows written, the rows they replace retired, never a row "
                                               "under an owner decision. A dry run unless --apply")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="the plan and its counts only (the default; no writes)")
    g.add_argument("--apply", action="store_true", help="write it (take a .backup first)")
    x.add_argument("--sites", default=None, help="comma-separated sites (tiers.site_key) only")
    x.add_argument("--limit", type=int, default=None, help="at most this many pages")
    x.add_argument("--report", default=None, help="JSON lines of every page's plan to this file")
    x.add_argument("--classify", action="store_true", help="with --apply: ask the model about entries no stored row "
                                                           "quotes (else they wait for the next morning's refresh)")
    x.add_argument("--usd", type=float, default=float("inf"), help="with --classify: spend ceiling (default: none)")
    x = sub.add_parser("chain-agree", help="(review of #79) end the servable chain offers the `deals` table disagrees "
                                           "with: brand row expired, or no source of the chain's own "
                                           "(chain_offers.agree_with_deals; also in the morning prelude). Store only; "
                                           "a dry run unless --apply")
    x.add_argument("--apply", action="store_true", help="end them (default: list them only)")
    x = sub.add_parser("own-source", help="(2026-11-27) local rows not served because none of their sources is the "
                                          "venue's own page (atlas/own_source.py): look for each row's quote, word for "
                                          "word, in the venue's own pages we already hold and add that page as its "
                                          "source; the row is then served again (store only, no fetch, no LLM). A dry "
                                          "run unless --apply")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="the decisions and counts only (the default)")
    g.add_argument("--apply", action="store_true", help="add the own-page sources found")
    x.add_argument("--report", default=None, help="JSON lines of every held row's decision to this file")
    x = sub.add_parser("repoint-dead", help="rows held for a dead cited page (atlas/dead_pages.py): cite instead a "
                                            "live page of the same site read within 7 days that carries the row's quote "
                                            "word for word and is not another branch's; the hold then clears (store "
                                            "only, no fetch, no LLM). A dry run unless --apply")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="the decisions and counts only (the default)")
    g.add_argument("--apply", action="store_true", help="re-point them")
    x.add_argument("--report", default=None, help="JSON lines of every held row's decision to this file")
    x = sub.add_parser("refresh-reeval", help="judge past refresh retirements again with the current rules and (with "
                                              "--apply) restore those the current rules would not retire (dry run by "
                                              "default; atlas/refresh.py reevaluate)")
    x.add_argument("--since", default="", help="retirements at or after this ISO time (e.g. 2026-11-23T15)")
    x.add_argument("--ids", default="", help="JSON file: a list of deal ids (default: every refresh retirement)")
    x.add_argument("--pages", default="", help="SQLite file with table page(url, text): saved pages to judge on")
    x.add_argument("--fetch", action="store_true", help="read pages not in --pages through watch.fetch (robots.txt, "
                                                         "pacing and rests honoured)")
    x.add_argument("--no-llm", action="store_true", help="no verdict calls: what the matcher does not find is "
                                                          "restored as expiring")
    x.add_argument("--usd", type=float, default=float("inf"), help="stop starting verdict calls after this much "
                                                                    "(default: no ceiling)")
    x.add_argument("--report", default="", help="write every decision as JSON lines")
    x.add_argument("--apply", action="store_true", help="write: restore, and save each retirement's evidence")
    x = sub.add_parser("hosts", help="the refusal ladder (livefetch.LADDER_S: 72 h, then 30 days, then do not ask): "
                                     "hosts resting or marked do not ask, with counts and the active deals their pages "
                                     "carry (no network); --clear lets a human clear one")
    x.add_argument("--clear", action="append", default=[], metavar="HOST",
                   help="clear this host (or shared-platform path) so it may be asked again; repeatable")
    x.add_argument("--all", action="store_true", help="also list keys that rested before and are not resting now")
    x.add_argument("--json", action="store_true")
    sub.add_parser("closed-sites", help="venues whose own stored pages say they closed for good, on the closed list search obeys")
    x = sub.add_parser("refresh-status", help="one page: links, pages due / overdue, refusals, verdicts, the last "
                                              "refresh run's reads, LLM calls and ledger cost")
    x.add_argument("--json", action="store_true")
    x = sub.add_parser("reread", help="ask the next morning refresh to re-read pages with one LLM extraction each, even "
                                      "when stored quotes cover them (page_reread; no fetch, no LLM now)")
    x.add_argument("--url", action="append", default=[], help="a watched page; repeatable")
    x.add_argument("--deal", action="append", default=[], help="a deal id: the page its refresh link reads; repeatable")
    x.add_argument("--file", help="JSON lines with `urls` (or `url`, or `reread_mark`) and/or `deal_id` per line (an "
                                  "operator list); a line whose reviewed_action (else action) is set and is not one of "
                                  f"{', '.join(sorted(REREAD_ACTIONS))} is skipped")
    x.add_argument("--by", default="operator", help="who asks (recorded)")
    x.add_argument("--reason", default=None)
    x.add_argument("--dry-run", action="store_true", help="say what would be asked; write nothing")
    x.add_argument("--list", action="store_true", help="list the pending requests and stop")
    x = sub.add_parser("page-set", help="one page through the page-set reconcile (atlas/page_set.py) without writing: "
                                        "its stored rows, the new set (from --answer, a JSON file in the model's answer "
                                        "shape, or with --ask one model call per part) and each decision; the page "
                                        "text is --file or the page's newest stored text (no fetch)")
    x.add_argument("--url", default=None, help="the page")
    x.add_argument("--deal", default=None, help="a deal id: the page its refresh link reads")
    x.add_argument("--file", default=None, help="the page's text (HTML, or a visible text, one block per line)")
    x.add_argument("--answer", default=None, help='the new set: JSON {"offers": [...]} in page_set.schema() shape')
    x.add_argument("--ask", action="store_true", help="read the new set with the model (one call per part; no socket "
                                                      "of the job's own)")
    x.add_argument("--now", default=None, help="the time the decisions are made at (ISO; default now)")
    x.add_argument("--dry-run", action="store_true", help="required: this job never writes")
    x = sub.add_parser("refresh-audit", help="weekly sampled audit of the morning refresh (atlas/refresh_audit.py): "
                                             "read N pages fresh, extract each as if never seen, compare with the "
                                             "store; report silent misses, stale keeps, wrong retires (no deal writes)")
    x.add_argument("--n", type=int, default=150, help="pages in the sample")
    x.add_argument("--seed", type=int, default=None, help="sample seed (default: the day, YYYYMMDD)")
    x.add_argument("--usd", type=float, default=float("inf"), help="LLM ceiling for this audit (default: none; was $3)")
    x.add_argument("--max-silent", type=float, default=None,
                   help="limit for silent misses the refresh had a chance to catch, share of offer pages (0.05)")
    x.add_argument("--max-stale", type=float, default=None, help="stale-keep limit, share of stored deals (0.03)")
    x.add_argument("--max-wrong-retire", type=float, default=None, help="wrong-retire limit (0.10)")
    x.add_argument("--report-dir", default="", help="where the report goes (default data/reports)")
    x.add_argument("--apply", action="store_true", help="queue the disagreeing pages for the refresh's normal extraction")
    x.add_argument("--score", nargs="+", default=None, metavar="FILE",
                   help="score readers' answers: KEY.jsonl ANSWERS.jsonl... (no network, no LLM)")
    x = sub.add_parser("catch-up", help="(2026-11-27, atlas/catchup.py) drain every model backlog from STORED page "
                                        "text, many model calls at once, until none is left: pages waiting for "
                                        "extraction (carried over at a cap, failed), requested re-reads, page-set "
                                        "second reads, rolling-list entries never classified, then tiers with no "
                                        "fetch. Never fetches (store-only guard, model calls allowed); resumable; "
                                        "runs beside a fetching job")
    x.add_argument("--all-pages", action="store_true", help="also page-set read every deal page whose current text is "
                                                            "stored and that no page-set read has judged at this version "
                                                            "(whole-store re-extraction)")
    x.add_argument("--workers", type=int, default=None, help="model calls at once (default ATLAS_MODEL_WORKERS, 12)")
    x.add_argument("--loop", action="store_true", help="keep going: when nothing is left, wait --idle-s and look again "
                                                       "(around the clock between refreshes)")
    x.add_argument("--idle-s", type=float, default=300.0)
    x.add_argument("--max-pages", type=int, default=None, help="an operator's bound on pages this run (default: all)")
    x.add_argument("--no-rolling", action="store_true")
    x.add_argument("--no-tiers", action="store_true")
    x.add_argument("--dry-run", action="store_true", help="the backlog counts only (no model call, no write)")
    x = sub.add_parser("page-set-replay", help="(2026-11-29, atlas/page_set_replay.py) re-run the page-set reconcile "
                                               "from SAVED model answers under today's rules, for pages decided "
                                               "before (no fetch, no model; idempotent; a held row is never retired "
                                               "by a replay); --second-look: one model call per page that still has "
                                               "held rows (model, no fetch)")
    src = x.add_mutually_exclusive_group(required=True)
    src.add_argument("--answers", help="directory of saved page-set answers (one JSON file per page)")
    src.add_argument("--log", help="(2026-11-30) a morning's page-set log (data/logs/page-set-<day>.jsonl, written with "
                                   "the parts' answers since 2026-12-01), replayed in log order; store-only, no model")
    x.add_argument("--raw-db", default=None, help="with --log: a read-only store copy whose page_raw holds that "
                                                  "morning's page bodies (matched by sha256); default the store's own")
    x.add_argument("--as-read", action="store_true", help="(review of #95) with --log: decide each logged read again "
                                                           "as the read it was (first absences, holds and retirements "
                                                           "as that morning made them, dated at the logged time), not "
                                                           "as a replay (which never newly holds or retires)")
    x.add_argument("--allow-live", action="store_true", help="with --log: allow the live store (refused by default: "
                                                              "replay onto a .backup copy)")
    x.add_argument("--answer-grace-h", type=float, default=None,
                   help="(review of #87) a page decided later than an answer's time plus this many hours (default 3: "
                        "the saving read's own apply) is skipped as decided since (page_set_replay.newer_decision)")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="the decisions per page; nothing written")
    g.add_argument("--apply", action="store_true", help="write the decisions")
    x.add_argument("--url", action="append", default=[], help="only this page (repeatable)")
    x.add_argument("--urls-file", default=None, help="only the pages listed (one URL per line)")
    x.add_argument("--limit", type=int, default=None, help="at most this many pages")
    x.add_argument("--second-look", action="store_true", help="then one model call per page with page-set-held rows")
    x.add_argument("--second-look-answers", default=None, help="directory where second-look answers are saved and "
                                                               "reused (same text and held rows: no new call)")
    x.add_argument("--second-look-only", action="store_true", help="no reconcile: only the second look of the pages' "
                                                                   "held rows (pages whose answer still matches)")
    x.add_argument("--workers", type=int, default=4, help="second-look model calls at once")
    x.add_argument("--report", default=None, help="JSON-lines file of every decision")
    x.add_argument("--summary", default=None, help="write the run's summary (with per-page results) here as JSON")
    x = sub.add_parser("page-set-trial", help="(2026-11-27) the page-set read's one-time trial (review of #81): its count "
                                              "and state. Cleared by default (review of #84: the 2026-11-27 blind A/B, "
                                              "page_set.TRIAL_EVIDENCE). --arm starts a new trial of 40 page-set reads in "
                                              "all (a model or prompt change); --clear records that its blind read passed "
                                              "(store only)")
    x.add_argument("--clear", action="store_true")
    x.add_argument("--arm", action="store_true")
    x.add_argument("--by", default="owner")
    x.add_argument("--note", default="")
    x = sub.add_parser("unretire-still-on-page", help="(2026-11-29, atlas/still_on_page.py) rows the page-set second-"
                                                      "absence path retired since --since whose stored quote is still "
                                                      "on their page (or a sibling page read within 7 days) go from "
                                                      "retired to held (held:still_on_page; nothing is served); "
                                                      "store-only, no model, no fetch; owner decisions never touched")
    x.add_argument("--since", required=True, help="ISO time: retirements at or after it")
    x.add_argument("--text-since", default=None,
                   help="(2026-11-30) ISO time: only page texts read at or after it count (a page_raw body, a saved "
                        "page, or a snapshot dated by the newest decision resting on it); older snapshots never "
                        "restore a row")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    x.add_argument("--limit", type=int, default=None)
    x.add_argument("--report", default=None, help="JSON-lines file of every move")
    x = sub.add_parser("restore-source-retired", help="(2026-12-06, atlas/source_page.py) rows the page-set second-"
                                                      "absence path retired from a page that is not their source, "
                                                      "while their own quote for a watched page of the same site is on "
                                                      "that page's current stored text: back to active, linked there "
                                                      "held (never served by the job), that page "
                                                      "asked for a re-read; store-only; dry run unless --apply")
    x.add_argument("--since", default=None, help="ISO time: retirements at or after it (default: all)")
    x.add_argument("--deal", action="append", default=None, help="only these deal ids (repeatable)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", default=None, metavar="LOG", help="put back every row a --apply LOG names")
    x.add_argument("--log", default=None, help="JSON-lines undo log (required with --apply)")
    x.add_argument("--report", default=None, help="JSON-lines file of every candidate and its outcome")
    x.add_argument("--limit", type=int, default=None)
    x.add_argument("--relink-unread", action="store_true",
                   help="also rows whose watched source page has no current stored text (none without the quote): "
                        "restored HELD (never served before that page's next read), linked there, page asked for a "
                        "re-read")
    x.add_argument("--reread-sources", action="store_true",
                   help="for retired rows that state no offer (they stay retired): ask their watched source page, "
                        "never read by the model and with no row linked, for one re-read")
    x = sub.add_parser("hold-unpriced", help="(2026-11-29, atlas/still_on_page.py) served rows with no price, discount "
                                             "or freebie in any quote line or structured item get the derived hold "
                                             "no_stated_offer (clears by itself when a read gives them one); "
                                             "store-only")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true", help="(2026-12-07) take back the marks the --log run made")
    x.add_argument("--log", default=None, help="JSONL of the marks made (--apply) / to take back (--undo)")
    x = sub.add_parser("hold-row-terms", help="(2026-11-30, atlas/row_terms.py) served rows whose days, start date or "
                                              "channel the page does not state (a today-only block's read-days, a "
                                              "start date after a closure not yet begun or not named, days that "
                                              "disagree with the weekday words beside the quote, an online price or a "
                                              "code served as in-store) get the hold terms_doubt; never rewritten; "
                                              "store-only")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="list them; nothing written")
    g.add_argument("--apply", action="store_true", help="hold them (hold hold_terms:<id> (holds.py))")
    x.add_argument("--cause", action="append", default=[],
                   choices=["today_box", "start_date", "days", "days_quote", "days_dated", "channel"],
                   help="only this cause / rule (repeatable; `days` = days_quote + days_dated; `channel` = a code the "
                        "page contradicts; default all)")
    x.add_argument("--all-active", action="store_true", help="every active row, not only the served ones")
    x.add_argument("--report", default=None, help="write every row found (with why) to this JSON file")
    x.add_argument("--sample", type=int, default=5, help="rows per cause printed (default 5)")
    x = sub.add_parser("repair-row-terms", help="(2026-11-30, atlas/row_terms.py) store-only repair: a code / online / "
                                                "app channel the row's own title or summary states is filled in, a "
                                                "start date set by a closure not yet begun is put back; each change "
                                                "logged (deal_change `repaired`, before / after) and undoable; owner-"
                                                "decided rows skipped")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="list the repairs; nothing written")
    g.add_argument("--apply", action="store_true", help="write them")
    x.add_argument("--kind", action="append", default=[], choices=["code", "channel", "start_date"],
                   help="only this repair (repeatable; default all)")
    x.add_argument("--undo", action="store_true", help="put back this job's repairs (rows not changed since)")
    x.add_argument("--all-active", action="store_true", help="every active row, not only the served ones")
    x.add_argument("--report", default=None, help="write every row found to this JSON file")
    x.add_argument("--sample", type=int, default=5, help="rows per kind printed (default 5)")
    from . import onboard
    onboard.add_parser(sub)
    from . import scope
    scope.add_parser(sub)
    from . import eval_gate
    eval_gate.add_parser(sub)       # (2026-11-30) eval-packets, eval-score, eval-anchors, eval-spotcheck, eval-ab
    from . import quote_times
    quote_times.add_parser(sub)     # (2026-11-30) quote-times: empty days / hours from the row's own quote lines
    from . import conditions as _conditions
    _conditions.add_parser(sub)     # (2026-12-06) conditions: each deal's typed conditions from its own words and gates
    from . import window_fixes
    window_fixes.add_parser(sub)    # (2026-11-30) window-fixes (dates, all-night, windows), wrong-branch-report
    from . import venue_facts
    venue_facts.add_parser(sub)     # (2026-11-30) venue-facts: hours, temporary and dated closures from own pages
    from . import not_deal
    not_deal.add_parser(sub)        # (2026-12-06) not-deals: marks rows of the non-deal classes; store-only
    from . import other_location
    other_location.add_parser(sub)  # (2026-12-07) hold-other-location: another location's page or PDF; store-only
    from . import window_twins
    window_twins.add_parser(sub)    # (2026-12-07) window-twins: a windowless copy of a windowed offer folded; store-only
    from . import site_finder
    site_finder.add_parser(sub)     # (2026-12-04) find-sites: a current own website for venues with none / a dead one
    site_finder.add_recheck_parser(sub)     # (2026-12-07) sitefinder-recheck: 'placed' guesses judged again (fetches)
    from . import wrong_site
    wrong_site.add_parser(sub)      # (2026-12-04) wrong-site: served rows from a site placed in another town (far_site)
    from . import junk_fixes
    junk_fixes.add_parser(sub)      # (2026-12-06) relay-swaps, non-venues: wrong relay website swaps; organisations
    from . import brand_site
    brand_site.add_parser(sub)      # (2026-12-06) brand-site: rows held on a brand's own site, judged by rule v11
    from . import fetch_cause
    fetch_cause.add_parser(sub)     # (2026-12-04) refusal-causes: why refused / failed fetch verdicts were refused
    from . import eval_recall
    eval_recall.add_parser(sub)     # (2026-12-04) eval-recall: the change test's recall half
    from . import unread_verdicts
    unread_verdicts.add_parser(sub)     # (2026-12-06) unread-verdicts: verdicts written while the model was limited
    from . import unreached
    unreached.add_parser(sub)       # (2026-12-22) unreached: sites that gave no answer, looked up and made due again
    from . import walls
    walls.add_parser(sub)
    from . import throttle_refusals
    throttle_refusals.add_parser(sub)   # (2026-12-06) throttle-refusals: refusals recorded from a 429 taken back
    from . import offer_terms
    offer_terms.add_parser(sub)     # (2026-12-06) offer-terms: one-date / weekday / pickup / online terms repaired
    from . import price_terms
    price_terms.add_parser(sub)     # (2026-12-06) price-terms: price ranges, missing prices, meal hours repaired
    from . import unpriced_fill
    unpriced_fill.add_parser(sub)   # (2026-12-07) unpriced-fill: held happy hours whose stored page states the prices
    from . import menu_pdf
    menu_pdf.add_parser(sub)        # (2026-12-15) menu-pdf-fill: their prices from the menu PDF the page links (fetches)
    from . import restore_retired
    restore_retired.add_parser(sub)  # (2026-12-15) restore-retired: page-set retirements two readers serve, restored
    from . import evidence_units
    evidence_units.add_parser(sub)  # (2026-12-08) evidence-units: stored pages cut into offer blocks; store-only
    from . import unit_read
    unit_read.add_parser(sub)       # (2026-12-08) unit-read: a ledger verdict per unit, checked new offers; no fetch
    from . import unit_check
    unit_check.add_parser(sub)      # (2026-12-08) unit-check: the independent checker; exit code pass / fail
    from . import row_check
    row_check.add_parser(sub)       # (2026-12-09) row-check: new rows checked as stored; staged rows settled
    from . import one_day
    one_day.add_parser(sub)         # (2026-12-21) one-day: held rows their page lists under a date, stored for it
    from . import holiday_end
    holiday_end.add_parser(sub)     # (2026-12-22) holiday-end: a holiday's offer with no end ends that day
    from . import adjudicate
    adjudicate.add_parser(sub)      # (2026-12-11) adjudicate: held rows read by two machine readers, no human step
    x = sub.add_parser("carried-audit", help="(2026-12-10, atlas/carried_audit.py) N random carried served deals: page "
                                             "read fresh (polite fetch), refresh matcher + blind model read; stale "
                                             "rate with a 95%% interval. Writes only the report")
    x.add_argument("--n", type=int, default=100)
    x.add_argument("--seed", type=int, default=20261210)
    x.add_argument("--out", default=None, help="report folder (default data/reports)")
    x = sub.add_parser("carried-recheck", help="(2026-12-10, atlas/carried_audit.py) a rotating slice of carried "
                                               "served rows read on their stored page text by two readers (blind "
                                               "reader, then row-check); both against -> the page is queued for the "
                                               "refresh's re-read (--hold: held instead). Dry run unless --apply")
    x.add_argument("--n", type=int, default=300)
    x.add_argument("--apply", action="store_true")
    x.add_argument("--hold", action="store_true", help="hold failing rows (carried_check) instead of a re-read")
    x.add_argument("--workers", type=int, default=4)
    x.add_argument("--seed", type=int, default=None)
    from . import fsq
    fsq.add_parser(sub)             # (2026-12-14) fsq: Foursquare OS Places layer (download, extract, backfill, counts)
    from . import national
    national.add_parser(sub)        # (2026-12-14) national / coverage: the national onboarding loop and coverage report
    from . import city_health
    city_health.add_parser(sub)     # (2026-12-22) city-health --area: one area of the coverage report
    from . import chain_repair
    chain_repair.add_parser(sub)    # (2026-12-06) chain-repair: chain offers' terms repaired / held from stored text
    from . import chain_regions
    chain_regions.add_parser(sub)   # (2026-12-21) chain-regions: where chain offers run / cost more, from stored text
    from . import chain_lists
    chain_lists.add_parser(sub)     # (2026-12-22) chain-lists: the chains' own branch lists against our map
    from . import growth_report
    growth_report.add_parser(sub)   # (2026-12-21) growth: external clients, asks, channels; reads Cloudflare analytics
    a = ap.parse_args(argv)
    from .. import usage as _usage
    _usage.set_step(a.cmd)          # (2026-12-21) the call ledger's step label when ATLAS_USAGE_STEP is not set
    raise_open_files()
    # (review of #82) every `jobs` command is a batch job: none may ask Nominatim (typed places in asks only; its usage
    # policy bans systematic and bulk use). thirdparty.run_cap is 0 under ATLAS_REPLAY=1, whatever any cap says, so a
    # job that reaches the geocoder through a search falls back to the offline gazetteer before a request is built
    # (restored on return, for callers that run a job in-process)
    was = os.environ.get("ATLAS_REPLAY")
    os.environ["ATLAS_REPLAY"] = "1"
    try:
        job = store_only_job(a)
        if job:
            # (2026-11-27) a store-only job cannot reach the network or a model (atlas/netguard.py)
            from . import netguard
            with netguard.store_only(job, allow_llm=job in ("rolling-rebuild --classify", "page-set --ask", "catch-up",
                                                            "page-set-replay --second-look", "unit-read",
                                                            "unit-check", "row-check", "one-day", "carried-recheck",
                                                            "adjudicate", "restore-retired", "menu-items")):
                return _usage_exit(a, _go(a, ap))
        return _usage_exit(a, _go(a, ap))
    finally:
        if was is None:
            os.environ.pop("ATLAS_REPLAY", None)
        else:
            os.environ["ATLAS_REPLAY"] = was


# (2026-12-26) the national job waits between two slices of sites until these are done (onboard.alone), as for every holder
# of the morning lock. tiers: it judges a row by a list it loaded at its start. The morning's other steps may run beside
# it: chain pages, chain-review and chain-lists write chain rows and their own marks, menu-items its own table,
# closed-sites its own list; catch-up and row-check look at the row's version again before they write; adjudicate's verdict
# never lifts a hold put on a row after its run began; carried-recheck only asks for re-reads
ALONE = ("tiers",)


def _go(a, ap) -> int:
    from . import onboard
    if a.cmd not in ALONE:
        return _run(a, ap)
    with onboard.alone():
        return _run(a, ap)


def _usage_exit(a, rc) -> int:
    """(2026-12-06, docs/DECISIONS.md "A model failure is never a verdict") a command during which the subscription's
    usage limit answered ends with exit code 3 (as `catch-up` always has) and says so on stderr, whatever it returned:
    the run stopped early and the operator restarts it after the reset. Its partial work is written; the sites the
    model did not read hold no verdict."""
    from .. import llm
    msg = llm.usage_limited()
    if not msg:
        return rc
    print(f"jobs {a.cmd}: STOPPED: the model's usage limit was reached ({msg[:200]}). No verdict was written for "
          "what the model did not read; run again after the limit resets.", file=sys.stderr, flush=True)
    return rc if rc not in (None, 0) else 3


# (2026-11-27, docs/DECISIONS.md "Store-only jobs cannot reach the network") the commands documented as working from
# the graph alone run inside netguard.store_only: no socket, no model call, no networked subprocess
STORE_ONLY = ("rolling-rebuild", "drop-non-us", "housekeep", "request-log-prune", "refresh-status", "coverage", "closed-sites",
              "deal-override", "deal-overrides", "repoint-dead", "own-source", "chain-agree", "hosts", "status", "outcomes",
              "windows", "registry-gaps", "brands", "hours-check", "menu-repair", "reread", "catch-up",
              "page-set-trial", "unretire-still-on-page", "restore-source-retired", "hold-unpriced",
              "hold-row-terms", "repair-row-terms",
              # (2026-11-30, atlas/eval_gate.py, eval_ab.py) the evaluation gate: read-only copies, no model
              "eval-packets", "eval-score", "eval-anchors", "eval-spotcheck", "eval-ab",
              # (2026-11-30, atlas/quote_times.py) fills from stored quote lines only
              "quote-times", "window-fixes", "wrong-branch-report", "short-hours-report", "venue-facts",
              # (2026-12-04, atlas/fetch_cause.py) counts from table fetch_cause only
              "refusal-causes",
              # (2026-12-04, atlas/wrong_site.py) stored pages and rows only
              "wrong-site",
              # (2026-12-06, atlas/junk_fixes.py) stored pages and rows only
              "relay-swaps", "non-venues",
              # (2026-12-06, atlas/brand_site.py) stored pages and rows only
              "brand-site",
              # (2026-12-04, atlas/eval_recall.py) the recall runner's result files only
              "eval-recall",
              # (2026-12-06, atlas/unread_verdicts.py) page_watch rows only
              "unread-verdicts",
              # (2026-12-06, atlas/throttle_refusals.py) stored rows and the shared rest file only
              "throttle-refusals",
              # (2026-12-06, atlas/offer_terms.py) stored pages and rows only
              "offer-terms",
              # (2026-12-06, atlas/price_terms.py) stored pages and rows only
              "price-terms",
              # (2026-12-06, atlas/chain_repair.py) stored chain offers and pages only
              "chain-repair",
              # (2026-12-21, atlas/chain_regions.py) stored chain offers and pages only
              "chain-regions",
              # (2026-12-06, atlas/not_deal.py) stored rows only
              "not-deals",
              # (2026-12-07, atlas/other_location.py) stored pages and rows only
              "hold-other-location",
              # (2026-12-07, atlas/window_twins.py) stored rows only
              "window-twins",
              # (2026-12-07, atlas/page_store.py) table page_read only
              "page-store",
              # (2026-12-08, atlas/evidence_units.py, unit_read.py, unit_check.py) stored pages only; unit-read and
              # unit-check ask the model (allowed above), still no socket of their own
              "evidence-units", "unit-read", "unit-check",
              # (2026-12-09, atlas/row_check.py) stored rows and page texts; asks the model, no socket of its own
              "row-check",
              # (2026-12-21, atlas/one_day.py) stored rows and page texts; --apply runs the row check
              "one-day",
              # (2026-12-22, atlas/holiday_end.py) stored rows only
              "holiday-end",
              # (2026-12-10, atlas/carried_audit.py) stored rows and page texts; asks the model, no socket of its own
              "carried-recheck",
              # (2026-12-11, atlas/adjudicate.py) stored rows and page texts; asks the model, no socket of its own
              "adjudicate",
              # (2026-12-15, atlas/restore_retired.py) the same, for page-set retirements
              "restore-retired",
              # (2026-12-15, atlas/market.py) the market-data bank's files only; not even the store
              "market-export",
              # (2026-12-23, atlas/menu_items.py) stored page texts; asks the model, no socket of its own
              "menu-items", "menu-takedown")


def store_only_job(a) -> str | None:
    """The name the store-only guard runs this command under, or None for a command that may use the network:
    STORE_ONLY, plus `tiers --no-fetch`, `chain-revalidate --no-fetch`, `retag` / `dishes` without --llm-usd, and
    `refresh --link-only` / `refresh --dry-run`. `rolling-rebuild --apply --classify` asks the model by design: it runs
    as 'rolling-rebuild --classify' (model calls allowed, still no socket of its own). Pure."""
    c = a.cmd
    if c == "rolling-rebuild":
        return "rolling-rebuild --classify" if getattr(a, "apply", False) and getattr(a, "classify", False) else c
    if c in STORE_ONLY:
        return c
    if c == "page-set":         # (2026-11-27) never writes; --ask asks the model, still no socket of its own
        return "page-set --ask" if getattr(a, "ask", False) else c
    if c == "page-set-replay":  # (2026-11-29) from saved answers; --second-look asks the model, still no socket
        return "page-set-replay --second-look" if getattr(a, "second_look", False) or \
            getattr(a, "second_look_only", False) else c
    if c in ("tiers", "chain-revalidate") and getattr(a, "no_fetch", False):
        return f"{c} --no-fetch"
    if c in ("retag", "dishes") and not getattr(a, "llm_usd", 0):
        return c
    if c == "refresh" and (getattr(a, "link_only", False) or getattr(a, "dry_run", False)):
        return "refresh --link-only" if a.link_only else "refresh --dry-run"
    # (review of #79) also documented as no network: the rescreen's dry run, the audit's scoring
    if c == "rescreen" and getattr(a, "dry_run", False):
        return "rescreen --dry-run"
    if c == "city-health":
        return c
    if c == "refresh-audit" and getattr(a, "score", None):
        return "refresh-audit --score"
    return None


def usage_cli(a) -> int:
    """`jobs usage` (2026-12-21, dealfinder/usage.py): the weekly meter, a run's estimate, the morning's line."""
    from .. import usage
    if a.estimate:
        n = a.n
        if n is None:
            print("jobs usage --estimate needs --n", file=sys.stderr)
            return 2
        print(json.dumps(usage.estimate(a.estimate, n), indent=1))
        return 0
    m = usage.meter(do_probe=not a.no_probe, week=a.week)
    if a.today:
        p = usage.write_today(m)
        print(usage.line(m) + (f" ({p})" if p else ""))
        return 0
    if a.json:
        print(json.dumps(m, indent=1, default=str))
        return 0
    used = m["used_pct"]
    print(f"weekly limit: {used if used is not None else '?'}% used ({m['used_source']}, read {m['reading_at']})")
    print(f"  resets {m['resets_at']} (in {m['hours_to_reset']} h); burn {m['burn_pct_per_h']} pts/h "
          f"({m['burn_source']}); projected at reset: {m['projected_pct']}%"
          + (f"; limit hit at about {m['projected_limit_at']}" if m.get("projected_limit_at") else ""))
    print(f"  split (estimate: ledger cost x {m['pct_per_usd']} %/USD, {m['pct_per_usd_source']}):")
    for k, v in m["by_job"].items():
        print(f"    {k:<28} {v['pct']:>6.2f}%  ${v['cost_usd']:>9.2f}  {v['calls']:>6} calls")
    if m["interactive_other_pct"] is not None:
        print(f"    {'interactive/other':<28} {m['interactive_other_pct']:>6.2f}%  (the real total minus the pipeline)")
    print("  by step:")
    for k, v in list(m["by_step"].items())[:20]:
        print(f"    {k:<40} {v['pct']:>6.2f}%  ${v['cost_usd']:>9.2f}  {v['calls']:>6} calls")
    if m["local_calls"]["calls"]:
        print(f"  local model calls (no subscription use): {m['local_calls']['calls']}")
    if a.week:
        print("  last 7 days, % of a week by day and job (estimate):")
        for d, v in m.get("last_7_days_pct_by_day", {}).items():
            print(f"    {d}  " + ", ".join(f"{j} {p:.1f}%" for j, p in sorted(v.items(), key=lambda kv: -kv[1])))
    return 0


def _run(a, ap) -> int:
    from . import onboard, scope
    if a.cmd == "usage":
        return usage_cli(a)
    if a.cmd == "onboard":
        return onboard.cli(a)
    if a.cmd == "eval-recall":      # (2026-12-04) the change test's recall half: result files only
        from . import eval_recall
        return eval_recall.cli(a)
    if a.cmd.startswith("eval-"):
        from . import eval_gate
        return eval_gate.cli(a)
    if a.cmd == "catch-up":
        from . import catchup
        return catchup.cli(a)
    if a.cmd == "refusal-causes":
        from . import fetch_cause
        return fetch_cause.cli(a)
    if a.cmd == "not-deals":
        from . import not_deal
        return not_deal.cli(a)
    if a.cmd == "window-twins":
        from . import window_twins
        return window_twins.cli(a)
    if a.cmd == "hold-other-location":
        from . import other_location
        return other_location.cli(a)
    if a.cmd == "offer-terms":
        from . import offer_terms
        return offer_terms.cli(a)
    if a.cmd == "price-terms":
        from . import price_terms
        return price_terms.cli(a)
    if a.cmd == "unpriced-fill":
        from . import unpriced_fill
        return unpriced_fill.cli(a)
    if a.cmd == "menu-pdf-fill":
        from . import menu_pdf
        return menu_pdf.cli(a)
    if a.cmd == "restore-retired":
        from . import restore_retired
        return restore_retired.cli(a)
    if a.cmd == "evidence-units":
        from . import evidence_units
        return evidence_units.cli(a)
    if a.cmd == "unit-read":
        from . import unit_read
        return unit_read.cli(a)
    if a.cmd == "unit-check":
        from . import unit_check
        return unit_check.cli(a)
    if a.cmd == "row-check":
        from . import row_check
        return row_check.cli(a)
    if a.cmd == "one-day":
        from . import one_day
        return one_day.cli(a)
    if a.cmd == "holiday-end":
        from . import holiday_end
        return holiday_end.cli(a)
    if a.cmd == "adjudicate":
        from . import adjudicate
        return adjudicate.cli(a)
    if a.cmd == "carried-audit":
        from . import carried_audit
        print(json.dumps(carried_audit.run(store.connect(), a.n, a.seed, a.out), indent=1, default=str))
        return 0
    if a.cmd == "carried-recheck":
        from . import carried_audit
        r = carried_audit.recheck(store.connect(), a.n, apply=a.apply, workers=a.workers, seed=a.seed,
                                  hold=a.hold)
        print(json.dumps({k: v for k, v in r.items() if k != "rows"}, indent=1))
        for x in r["rows"]:
            if x.get("verdict") == "fail":
                print(f"  fail {x['deal_id']}: {x.get('blind_note', '')[:120]} | {x.get('rc_reason', '')[:120]}")
        return 0
    if a.cmd == "chain-repair":
        from . import chain_repair
        return chain_repair.cli(a)
    if a.cmd == "growth":
        from . import growth_report
        return growth_report.cli(a)
    if a.cmd == "menu-items":
        from . import menu_items
        try:
            area = None if a.undo or a.recheck else menu_items.city(a.city)
        except ValueError as e:
            print(f"--city: {e}")
            return 2
        con = store.connect()
        print(json.dumps(menu_items.undo(con, a.undo) if a.undo else
                         menu_items.run(con, area, apply=a.apply, usd=a.usd, limit=a.limit, recheck_only=a.recheck), indent=1))
        return 0
    if a.cmd == "menu-takedown":
        from . import menu_items
        try:
            print(json.dumps(menu_items.takedown(store.connect(), a.venue_id, a.dish, a.reason)))
        except ValueError as e:
            print(e)
            return 2
        return 0
    if a.cmd == "chain-lists":
        from . import chain_lists
        return chain_lists.cli(a)
    if a.cmd == "chain-regions":
        from . import chain_regions
        return chain_regions.cli(a)
    if a.cmd == "quote-times":
        from . import quote_times
        return quote_times.cli(a)
    if a.cmd == "typed-facts":
        rep = store.typed_facts(store.connect(), apply=a.apply)
        print(json.dumps(rep, indent=1))
        return 1 if rep["differences"] else 0
    if a.cmd == "h3-backfill":
        print(json.dumps(store.fill_h3(store.connect(), batch=a.batch)))
        return 0
    if a.cmd == "conditions":
        from . import conditions as _conditions
        return _conditions.cli(a)
    if a.cmd == "venue-facts":
        from . import venue_facts
        return venue_facts.cli(a)
    if a.cmd == "sitefinder-recheck":
        from . import site_finder
        return site_finder.recheck_cli(a)
    if a.cmd == "find-sites":
        from . import site_finder
        return site_finder.cli(a)
    if a.cmd == "fsq":
        from . import fsq
        return fsq.cli(a)
    if a.cmd == "city-health":
        from . import city_health
        return city_health.cli(a)
    if a.cmd in ("national", "coverage"):
        from . import national
        return national.cli(a)
    if a.cmd == "wrong-site":
        from . import wrong_site
        return wrong_site.cli(a)
    if a.cmd in ("relay-swaps", "non-venues"):
        from . import junk_fixes
        return junk_fixes.cli(a)
    if a.cmd == "brand-site":
        from . import brand_site
        return brand_site.cli(a)
    if a.cmd == "unread-verdicts":
        from . import unread_verdicts
        return unread_verdicts.cli(a)
    if a.cmd == "unreached":
        from . import unreached
        return unreached.cli(a)
    if a.cmd == "walls":
        from . import walls
        return walls.cli(a)
    if a.cmd == "throttle-refusals":
        from . import throttle_refusals
        return throttle_refusals.cli(a)
    if a.cmd in ("window-fixes", "wrong-branch-report", "short-hours-report"):
        from . import window_fixes
        return window_fixes.cli(a)
    if a.cmd == "page-set-trial":
        from . import page_set
        con = store.connect()
        if a.clear or a.arm:
            if not a.note.strip():
                print(json.dumps({"error": "--clear / --arm need --note: what the blind read found, or why a new "
                                           "trial starts (review of #81 step 3)"}))
                return 2
            print(json.dumps(page_set.trial_clear(con, a.by, a.note) if a.clear else page_set.trial_arm(con, a.by, a.note)))
            return 0
        t = page_set.trial_state(con)
        print(json.dumps({**t, "trial_pages": page_set.TRIAL_PAGES, "cap_now": page_set.max_pages(con)}))
        return 0
    if a.cmd == "drop-non-us":
        return scope.cli(a)
    if a.cmd in ("deal-override", "deal-overrides"):
        from . import overrides
        con = store.connect()
        if a.cmd == "deal-override":
            try:
                r = overrides.decide(con, a.deal_id, a.status, a.reason)
            except (KeyError, ValueError) as e:
                print(json.dumps({"error": str(e).strip("'")}))
                return 1
            print(json.dumps(r, default=str))
            return 0
        if a.reapply:
            print(json.dumps(overrides.reapply(con)))
        if getattr(a, "inherited", False):
            rev = overrides.inherited_review(con)
            print(json.dumps({"inherited_in_force": len(rev), "would_lift": sum(1 for r in rev if r["would_lift"]),
                              "rows": rev}, default=str, ensure_ascii=False, indent=1))
            return 0
        rows = overrides.listing(con, a.all)
        if a.json:
            print(json.dumps(rows, default=str, ensure_ascii=False))
        else:
            for r in rows:
                print(f"{r['at'][:16]}  {r['status']:9} {r['deal_id']}  {(r.get('venue') or '')[:28]:28}  "
                      f"{(r.get('title') or '')[:60]}  -- {r.get('reason') or ''}"
                      + (f"  (from {r['inherited_from']})" if r.get("inherited_from") else ""))
            print(f"{len(rows)} {'decisions' if a.all else 'in force'}")
        return 0
    if a.cmd in ("chain-review", "chain-override", "chain-revalidate"):
        from pathlib import Path
        from . import chain_offers
        con = store.connect()
        if a.cmd == "chain-revalidate":
            r = chain_offers.revalidate(con, fetch=not a.no_fetch)
            r.pop("texts", None)
            print(json.dumps(r, default=str, ensure_ascii=False, indent=1))
            return 0
        if a.cmd == "chain-override":
            chain_offers.override(con, a.offer_id, a.status, a.note)
            print(json.dumps({"offer_id": a.offer_id, "status": a.status, "by": "owner"}))
            return 0
        out = {}
        if a.reconsider_excluded:
            out["reconsider_queued"] = chain_offers.reconsider_exclusions(con)
        if not a.no_recheck:
            rv = chain_offers.revalidate(con)
            out["revalidate"] = {"changed": rv["changed"], "offers": rv["offers"]}
            out["recheck"] = chain_offers.recheck(con, page_texts=rv["texts"])
        if not a.no_llm:
            out["review"] = chain_offers.review(con, model=a.model or chain_offers.REVIEW_MODEL, max_items=a.max,
                                                usd=a.usd, retry_held=a.retry_held)
        day = store.now_iso()[:10]
        folder = Path(a.report_dir) if a.report_dir else Path(store.DB).parent / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"chain-diff-{day}.md").write_text(chain_offers.daily_diff(con, day) + "\n")
        out["diff"] = str(folder / f"chain-diff-{day}.md")
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "refresh-audit":
        from . import refresh_audit
        if a.score:
            print(json.dumps(refresh_audit.score(a.score[0], a.score[1:]), default=str))
            return 0
        th = {k: v for k, v in (("silent_miss", a.max_silent), ("stale_keep", a.max_stale),
                                ("wrong_retire", a.max_wrong_retire)) if v is not None}
        out = refresh_audit.run(n=a.n, seed=a.seed, usd=a.usd, apply=a.apply, thresholds=th,
                                report_dir=a.report_dir or None)
        print(json.dumps({k: v for k, v in out.items() if k != "rates"}, default=str))
        return 1 if out.get("error") else 0
    if a.cmd == "hosts":
        from . import watch
        con = store.connect()
        watch.ladder_sync(con)
        for k in a.clear:
            old = watch.hosts_clear(con, k)
            print(f"cleared {k}: " + (f"was refusal {old.get('level')} ({old.get('why')})" if old else "was not on the ladder"))
        rep = watch.hosts_report(con)
        if a.json:
            print(json.dumps(rep, default=str))
            return 0
        c = rep["counts"]
        print("refusal ladder: " + ", ".join(f"{s} {v['keys']} ({v['active_deals']} active deals)" for s, v in c.items())
              + (f"; resting by step {c['resting']['by_level']}" if "resting" in c else ""))
        for r in rep["hosts"]:
            if r["state"] in ("rested", "cleared") and not a.all:
                continue
            print(f"  {r['state']:10} step {r['level']}  {r['key']:40} last {r['last']}  "
                  + (f"until {r['until']}  " if r["until"] else "") + f"deals {r['active_deals']}  {r['why'] or ''}")
        return 0
    if a.cmd == "refresh-reeval":
        from . import refresh
        if a.no_llm and a.apply:
            # (review of #54) with no verdict, every retirement the matcher does not find would be restored, real
            # departures included: --no-llm is for dry runs only
            print(json.dumps({"error": "--no-llm --apply would restore every real departure the matcher misses; "
                                       "use --no-llm for dry runs only"}))
            return 2
        out = refresh.reevaluate(store.connect(), since=a.since or None,
                                 ids=json.load(open(a.ids)) if a.ids else None, pages=a.pages or None, fetch=a.fetch,
                                 use_llm=not a.no_llm, apply=a.apply, usd=a.usd, report=a.report or None)
        print(json.dumps({k: v for k, v in out.items() if k != "decisions"}, default=str))
        return 0
    if a.cmd == "page-set-replay":
        from . import page_set_replay
        if (a.second_look or a.second_look_only) and not page_set_replay.second_look_on():
            print(json.dumps({"error": "the second look is off (the 2026-11-29 blind A/B: 63% of the rows it released were "
                                       "right); set ATLAS_PAGE_SET_SECOND_LOOK=1 to run it for a measurement"}))
            return 2
        urls = list(a.url or [])
        if a.urls_file:
            with open(a.urls_file) as f:
                urls += [x.strip() for x in f if x.strip()]
        if a.log and not a.allow_live:
            from . import eval_gate
            eval_gate.refuse_live(str(store.DB))    # (2026-11-30) a morning's replay goes onto a copy
        if a.log and (a.second_look or a.second_look_only):
            print(json.dumps({"error": "--log replays the logged answers only (no second look: no model)"}))
            return 2
        con = store.connect()
        if a.answer_grace_h is not None:
            page_set_replay.ANSWER_GRACE_H = a.answer_grace_h
        s = page_set_replay.run(con, a.answers, apply=a.apply, urls=urls or None,
                                second_look=a.second_look or a.second_look_only, replay=not a.second_look_only,
                                second_dir=a.second_look_answers, workers=a.workers, report=a.report, limit=a.limit,
                                progress=lambda p: print(json.dumps(p), file=sys.stderr, flush=True),
                                log_file=a.log, raw_db=a.raw_db, as_read=bool(a.log and a.as_read))
        if a.summary:
            with open(a.summary, "w") as f:
                json.dump(s, f, indent=1, default=str)
        print(json.dumps({k: v for k, v in s.items() if k != "per_page"}, indent=1, default=str))
        return 0
    if a.cmd == "unretire-still-on-page":
        from . import still_on_page
        rep = open(a.report, "w") if a.report else None
        try:
            s = still_on_page.unretire(store.connect(), a.since, apply=a.apply, limit=a.limit, report=rep,
                                       text_since=a.text_since)
        finally:
            if rep:
                rep.close()
        print(json.dumps({k: v for k, v in s.items() if k != "moves"} | {"moves_sample": s["moves"][:10]}, indent=1,
                         default=str))
        return 0
    if a.cmd == "restore-source-retired":
        from . import source_page
        con = store.connect()
        if a.undo:
            print(json.dumps(source_page.undo(con, a.undo), indent=1))
            return 0
        if a.apply and not a.log:
            print(json.dumps({"error": "--apply needs --log FILE (the undo log)"}))
            return 2
        s = source_page.restore(con, apply=a.apply, since=a.since, ids=a.deal, log_path=a.log, limit=a.limit,
                                relink_unread=a.relink_unread, reread_sources=a.reread_sources)
        if a.report:
            with open(a.report, "w") as f:
                for r in s["rows"]:
                    f.write(json.dumps(r, default=str) + "\n")
        print(json.dumps({k: v for k, v in s.items() if k != "rows"} |
                         {"sample": [r for r in s["rows"] if r["outcome"] in ("relink", "relink_unread")][:10]},
                         indent=1, default=str))
        return 0
    if a.cmd == "hold-unpriced":
        from . import still_on_page
        if a.undo:
            if not a.log:
                print("--undo needs --log", file=sys.stderr)
                return 2
            u = still_on_page.undo_unpriced(store.connect(), a.log)
            print(json.dumps(u, indent=1, default=str))
            return 2 if u.get("error") else 0
        print(json.dumps(still_on_page.hold_unpriced(store.connect(), apply=a.apply, log=a.log), indent=1, default=str))
        return 0
    if a.cmd == "hold-row-terms":
        from . import row_terms
        causes = tuple(dict.fromkeys(c2 for c in a.cause for c2 in (row_terms.DAYS_RULES if c == "days" else (c,))))
        s = row_terms.hold_job(store.connect(), apply=a.apply, causes=causes or row_terms.CAUSES,
                               served_only=not a.all_active)
        if a.report:
            with open(a.report, "w") as f:
                json.dump(s, f, indent=1, default=str)
        print(json.dumps({k: v for k, v in s.items() if k != "rows"} |
                         {"sample": {c: rs[:a.sample] for c, rs in s["rows"].items()}}, indent=1, default=str))
        return 0
    if a.cmd == "repair-row-terms":
        from . import row_terms
        s = row_terms.repair_job(store.connect(), apply=a.apply, kinds=tuple(a.kind) or row_terms.REPAIR_KINDS,
                                 served_only=not a.all_active, undo=a.undo)
        if a.report:
            with open(a.report, "w") as f:
                json.dump(s, f, indent=1, default=str)
        print(json.dumps({k: v for k, v in s.items() if k != "rows"} |
                         {"sample": {c: rs[:a.sample] for c, rs in (s.get("rows") or {}).items()}
                          if isinstance(s.get("rows"), dict) else s.get("sample")}, indent=1,
                         default=str))
        return 0
    if a.cmd == "page-set":
        from . import page_set
        if not a.dry_run:
            ap.error("page-set: only --dry-run exists (the morning refresh writes page-set decisions)")
        con = store.connect()
        print(json.dumps(page_set.dry_run(con, url=a.url, deal=a.deal, file=a.file, answer=a.answer, ask_model=a.ask,
                                          now=a.now), indent=1, default=str))
        return 0
    if a.cmd == "reread":
        from . import refresh
        con = store.connect()
        if a.list:
            for r in con.execute("SELECT url, asked_at, asked_by, deal_id, tries, fails, last_try FROM page_reread WHERE "
                                 "done_at IS NULL ORDER BY asked_at"):
                print(json.dumps(dict(r), default=str))
            return 0
        asks: list[tuple[str, str | None, str | None]] = [(u, None, a.reason) for u in a.url]
        lines = [{"deal_id": d} for d in a.deal]
        if a.file:
            with open(a.file) as f:
                lines += [json.loads(x) for x in f if x.strip()]
        unknown = []
        skipped = 0
        for ln in lines:
            # (review of #71) an operator list carries other decisions too (restore, reject, leave alone): only its
            # re-read lines are asked. `reviewed_action` (dl68 lists) wins over `action` (op69 lists)
            act = ln.get("reviewed_action") or ln.get("action")
            if act is not None and act not in REREAD_ACTIONS:
                skipped += 1
                continue
            urls = list(ln.get("urls") or ([ln["url"]] if ln.get("url") else []) or
                        ([ln["reread_mark"]] if ln.get("reread_mark") else []))
            did = ln.get("deal_id")
            if not urls and did:
                r = con.execute("SELECT url FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
                urls = [r[0]] if r else []
                if not urls:
                    unknown.append(did)
            asks += [(u, did, ln.get("reason") or a.reason) for u in urls]
        out = {"asked": 0, "not_watched": [], "screen_verdict": [], "deal_without_link": unknown,
               "lines_skipped": skipped}
        for u, did, why in asks:
            got = refresh.request_reread(con, [u], a.by, why, did)
            out["asked"] += got["asked"]
            out["not_watched"] += got["not_watched"]
            out["screen_verdict"] += got["screen_verdict"]
        if a.dry_run:
            con.rollback()
            out["dry_run"] = True
        else:
            con.commit()
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "rolling-rebuild":
        from . import onboard, rolling, watch
        con = store.connect()
        sites = [s.strip() for s in a.sites.split(",") if s.strip()] if a.sites else None
        if not a.apply:
            print(json.dumps(rolling.rebuild(con, dry_run=True, sites=sites, limit=a.limit, report=a.report),
                             default=str))
            return 0
        spent = [0.0]

        def ask(venue, entries):
            if spent[0] >= a.usd or upkeep_room(con, start=True):
                return None, {}
            got, meta = rolling.classify(venue, entries)
            spent[0] += float(meta.get("cost_usd") or 0)
            record_upkeep_spend(con, "rolling", float(meta.get("cost_usd") or 0))
            return got, meta
        try:
            from . import refresh
            with onboard.morning_lock(con), refresh.held_lock(con, by="rolling-rebuild") as ok:
                # (review of #84) waits for a catch-up write window; kept fresh by a heartbeat; own lock released
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                out = rolling.rebuild(con, dry_run=False, sites=sites, limit=a.limit, report=a.report,
                                      classify_fn=ask if a.classify else None)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "chain-agree":
        from . import chain_offers
        con = store.connect()
        out = chain_offers.agree_with_deals(con, dry_run=not a.apply)
        if a.apply:
            con.commit()
        out["dry_run"] = not a.apply
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "own-source":
        from . import own_source
        out = own_source.run(store.connect(), apply=a.apply, report=a.report)
        out["rows"] = [{k: r.get(k) for k in ("deal_id", "venue", "verdict", "url", "pages", "read")} for r in out["rows"]]
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "repoint-dead":
        from . import dead_pages
        out = dead_pages.repoint(store.connect(), apply=a.apply, report=a.report)
        out["rows"] = [{k: r.get(k) for k in ("deal_id", "verdict", "url", "new", "how")} for r in out["rows"]]
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "rescreen":
        from . import onboard, rescreen, watch
        con = store.connect()
        kw = dict(sites=a.sites, max_requests=a.max_requests, wall_s=a.wall, usd=a.usd, extract=not a.no_extract)
        if a.reread:
            if not a.sites or a.sites <= 0 or a.no_extract:
                print(json.dumps({"error": "--reread needs --sites N (and reads with the model: no --no-extract)"}))
                return 2
            from pathlib import Path
            kw = dict(sites=a.sites, days=a.days, max_requests=a.max_requests, wall_s=a.wall, usd=a.usd,
                      screened=tuple(x.strip() for x in a.reread_screened.split(",") if x.strip()),
                      before=a.read_before,
                      urls=Path(a.urls_file).read_text().split() if a.urls_file else None)
            try:        # (review of #224) a bad --read-before or verdict list is refused before anything runs
                rescreen.read_candidates(con, urls=[], screened=kw["screened"], before=kw["before"])
            except ValueError as ex:
                print(json.dumps({"error": str(ex)}))
                return 2
            run_ = rescreen.reread
        else:
            run_ = rescreen.run
        if a.dry_run:
            print(json.dumps(run_(con, dry_run=True, **kw), default=str))
            return 0
        try:
            from . import refresh
            with onboard.morning_lock(con), refresh.held_lock(con, by="rescreen") as ok:
                # (review of #84) no wall by default now: the heartbeat keeps the lock fresh however long it runs
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                out = run_(con, **kw)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        print(json.dumps(out, default=str))
        return 0
    if a.cmd in ("refresh", "refresh-status"):
        from . import refresh
        con = store.connect()
        if a.cmd == "refresh-status":
            s = refresh.status(con)
            print(json.dumps(s, default=str) if a.json else refresh.status_text(s))
            return 0
        if a.link_only:
            print(json.dumps(refresh.link(con, dry_run=a.dry_run), default=str))
            return 0
        pre = None if a.dry_run else refresh_prelude()    # the day's backup, then deals past their end date
        if pre is not None and pre["stopped"]:
            # (review of #62) no backup, no writes: the refresh does not run; exit 2 stops the morning script too
            print(json.dumps({"error": "backup failed: nothing was written and the refresh did not run",
                              "prelude": pre}, default=str))
            return 2
        reports = None
        if not a.dry_run:                                 # (2026-12-21) pages of reported deals, read first
            from .. import feedback
            try:
                reports = feedback.queue_rechecks(con)
            except Exception as ex:  # noqa: BLE001 - never stops the refresh
                reports = {"error": f"{type(ex).__name__}: {ex}"}
        out = refresh.run(due_only=not a.all, extract=not a.no_extract, usd=a.usd, dry_run=a.dry_run,
                          max_run_s=a.wall or refresh.MAX_RUN_S, report=a.report or None,
                          save_pages=a.save_pages or None,
                          identity_cap=a.identity_cap, page_set_max=a.page_set_max)
        if pre is not None:
            out["prelude"] = pre
        if reports:
            out["reports"] = reports
        print(json.dumps(out, default=str))
        return 1 if out.get("error") else 0
    if a.cmd == "watch":
        from . import watch
        con = store.connect()
        if a.summary:
            print(json.dumps(watch.summary(con)))
            return 0
        targets = watch.chain_targets(con) if a.chains else []
        if a.urls:
            have = {t["url"] for t in targets}
            targets += [t for t in json.load(open(a.urls)) if t["url"] not in have]
        out = watch.run(targets, dry_run=a.dry_run, extract=a.extract, due_only=a.due,
                        reread=bool(a.chains)) if targets else {}
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "windows":
        print(json.dumps(windows_backfill(store.connect(), a.dry_run)))
        return 0
    if a.cmd == "dishes":
        print(json.dumps(dishes_backfill(store.connect(), a.dry_run, a.llm_usd)))
        return 0
    if a.cmd == "relay-tiles":
        from pathlib import Path as _Path
        from . import layers, onboard, refresh
        con = store.connect()
        area = onboard.resolve(a.area, fetch=False)
        log = _Path(a.log) if a.log else \
            store.DB.parent / "logs" / f"relay-tiles-{area.slug}-{_now():%Y%m%dT%H%M%S}.json"
        if a.apply and log.exists():
            print(json.dumps({"error": f"{log} exists: it holds an earlier snapshot; pass a new --log"}))
            return 2
        if a.undo and not (a.log and log.exists()):
            print(json.dumps({"error": "--undo needs --log <the snapshot file --apply wrote>"}))
            return 2
        if not (a.apply or a.undo):
            print(json.dumps({"mode": "dry-run", "area": area.name, **layers.relay(con, area.tiles())}))
            return 0
        out = {"mode": "apply" if a.apply else "undo", "area": area.name, "log": str(log)}
        if not a.no_backup:
            out["backup"] = backup_db()
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="relay-tiles") as ok:
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                if a.undo:
                    out.update(layers.restore(con, json.loads(log.read_text())))
                    con.commit()
                else:
                    log.parent.mkdir(parents=True, exist_ok=True)
                    log.write_text(json.dumps(layers.snapshot(con, area.tiles())))
                    out.update(layers.relay(con, area.tiles(), apply=True))
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        print(json.dumps(out))
        return 0
    if a.cmd == "venue-layers":
        from . import discover, layers
        if a.undo:
            con = store.connect()
            out = layers.undo(con, a.undo)
            con.commit()
        else:
            out = layers.run(discover.NYC_BOX if a.box == "nyc" else tuple(float(v) for v in a.box.split(",")),
                             dry_run=a.dry_run)
        print(json.dumps(out))
        return 0
    if a.cmd == "menu-repair":
        from . import discover
        mr = discover.menu_repair(dry_run=a.dry_run)
        mr["ids"] = {k: len(v) for k, v in mr.get("ids", {}).items()}
        mr.pop("sample", None)
        print(json.dumps(mr, default=str))
        return 0
    if a.cmd == "registry-gaps":
        from . import discover
        out = discover.registry_gaps()
        for m in out["unregistered"][:a.top]:
            print(f"  {m['venues']:5} venues {m['cells']:4} cells  {m['brand_key']:32} {m['name']!r} brand_deals={m['brand_deals']}")
        out["unregistered"] = len(out["unregistered"])
        print(json.dumps(out))
        return 0
    if a.cmd == "chain-brands":
        from pathlib import Path as _Path
        from . import chain_offers
        con = store.connect()
        if a.undo:
            if not (a.log and _Path(a.log).exists()):
                print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
                return 2
            n = 0
            for r in json.loads(_Path(a.log).read_text())["rows"]:
                n += con.execute("DELETE FROM brands WHERE brand_key=? AND name IS ? AND domains IS ? AND deals_url IS ? "
                                 "AND n_venues IS ?", (r["brand_key"], r["name"], r["domains"], r["deals_url"],
                                                       r["n_venues"])).rowcount
            con.commit()
            print(json.dumps({"mode": "undo", "deleted": n}))
            return 0
        if a.apply and not a.log:
            print(json.dumps({"error": "--apply needs --log <file> (the rows written, for --undo)"}))
            return 2
        if a.apply and _Path(a.log).exists():
            print(json.dumps({"error": f"{a.log} exists; pass a new --log"}))
            return 2
        out = chain_offers.brand_rows(con, dry_run=not a.apply)
        if a.apply:
            _Path(a.log).write_text(json.dumps(out, indent=1))
            con.commit()
        for r in out["rows"]:
            print(f"  {r['brand_key']:36} {r['name']!r} venues={r['n_venues']} {r['deals_url'] or ''}")
        out["rows"] = len(out["rows"])
        print(json.dumps(out))
        return 0
    if a.cmd == "brands-refresh":
        from . import discover
        box = discover.NYC_BOX if a.box == "nyc" else tuple(float(v) for v in a.box.split(","))
        keys = a.brand_keys or None
        if a.seed_top:
            from . import chain_offers
            top = list(dict.fromkeys(c["brand_key"] for c in sorted(chain_offers.seed_chains().values(),
                                                                      key=lambda c: c.get("rank") or 9e9)))[:a.seed_top]
            keys = list(dict.fromkeys((keys or []) + top))
        if a.seed_unread:
            from . import chain_offers
            unread = chain_offers.unread_seed(store.connect(), a.seed_unread)
            for c in unread:
                print(f"  unread {c['branches']:4} branches  rank {c['rank']}  {'deals' if c['deals_page'] else 'home '}  "
                      f"{c['brand_key']}  {c['pages'][0]}")
            keys = list(dict.fromkeys((keys or []) + [c["brand_key"] for c in unread]))
            if not keys:        # (nothing left to read: never fall back to the default top chains of the box)
                print(json.dumps({"brands": [], "seed_unread": 0}))
                return 0
        out = discover.brands_refresh(keys, box=box, top=a.top, agent=a.agent, parallel=a.parallel,
                                      dry_run=a.dry_run, source=a.source, usd=a.usd, expire=not a.no_expire,
                                      force_agent=bool(getattr(a, "force_agent", False) and a.brand_keys))
        for bk, r in out["results"].items():
            print(f"  {bk:22} {r.get('status')} found={r.get('n_found')} stored={r.get('n_stored')} "
                  f"readable={r.get('readable')} cost={r.get('cost_usd')} {r.get('error') or ''}")
            for p in r.pop("pages", [])[:12]:
                print("      " + p)
        for u in out.get("robots_disallowed") or []:   # (2026-11-19) skipped, never fetched: drop it from the registry
            print(f"  REGISTRY URL DISALLOWED BY robots.txt (skipped; drop it from data/seed/brand_pages.json): {u}")
        print(json.dumps(out, default=str))
        return 0
    if a.cmd == "brands":
        from . import venues
        out = venues.assign_brand_keys(dry_run=a.dry_run)
        for x in out.pop("examples")[:60]:
            print("  " + x)
        print(json.dumps(out))
        return 0
    if a.cmd == "hours-check":
        from . import discover
        con = store.connect()
        out = discover.hours_vs_deals(con, dry_run=a.dry_run)
        if not a.dry_run:
            con.commit()
        for x in out.pop("rows")[:80]:
            print("  " + x)
        print(json.dumps(out))
        return 0
    if a.cmd == "revalidate":
        from . import discover
        out = discover.page_repair(dry_run=a.dry_run, limit=a.limit, report=a.report or None,
                                   venue_ids=[v for v in a.venues.split(",") if v] or None, llm_usd=a.llm_usd,
                                   llm_since=a.llm_since or None)
        for x in out.pop("rows"):
            print("  " + x)
        print(json.dumps(out))
        return 0
    if a.cmd == "graph-build":
        from .graph import build as _gb
        info = _gb.build(out_dir=a.out or None, parity=a.parity, swap=not a.no_swap)
        par = info.get("parity") or {}
        print(json.dumps({**{k: info[k] for k in ("build_id", "swapped", "fails", "seconds", "size_mb", "steps")},
                          "counts": info["counts"], "parity": {k: par.get(k) for k in
                                                               ("cells", "differ_cells", "parity_pct")} if par else None}))
        return 0 if info["swapped"] or (a.no_swap and not info["fails"]) else 1
    if a.cmd == "tiers":
        from . import tiers
        pages = None
        if a.pages:
            import sqlite3
            pc = sqlite3.connect(f"file:{a.pages}?mode=ro", uri=True)
            pages = {u: (t, at) for u, t, at in pc.execute("SELECT url, text, at FROM page WHERE text IS NOT NULL")}
        con = store.connect()
        print(json.dumps(tiers.backfill(con, pages=pages, dry_run=a.dry_run, report=a.report or None,
                                        fetch=not a.no_fetch, save_pages=a.save_pages or None,
                                        snapshots=a.snapshots)))
        return 0
    if a.cmd == "retag":
        from . import discover
        out = discover.retag(dry_run=a.dry_run, dims=[d.strip() for d in a.dims.split(",") if d.strip()] or None,
                             add_only=a.add_only, log=a.log)
        for x in out.pop("examples"):
            print("  " + x)
        if a.llm_usd > 0:
            out["llm"] = discover.llm_retag(a.llm_usd, dry_run=a.dry_run)
        if not a.dry_run:
            # (review of #24) this rewrites tags in bulk: the dish links follow at once
            # (idempotent; only changed deals are rewritten)
            d = dishes_backfill(store.connect())
            out["dishes"] = {k: d.get(k) for k in ("changed", "linked", "kind_only", "unlinked", "orphans_removed")}
        print(json.dumps(out))
        return 0
    if a.cmd == "only-alcohol":
        from . import discover
        print(json.dumps(discover.llm_only_alcohol(a.usd, dry_run=a.dry_run)))
        return 0
    if a.cmd == "closed-sites":
        from . import offer_checks
        print(json.dumps(offer_checks.closed_sites(store.connect(), datetime.now(timezone.utc).strftime("%Y-%m-%d"))))
        return 0
    if a.cmd == "housekeep":
        print(json.dumps(housekeep(store.connect(), dry_run=not a.apply, keep_days=a.keep_days)))
        return 0
    if a.cmd == "market-export":
        from . import market
        print(json.dumps(market.export(a.bank, out=a.out, k=a.k, policy=a.policy_version, since=a.since,
                                       until=a.until, fmt=a.format)), file=sys.stderr if a.out in (None, "-") else sys.stdout)
        return 0
    if a.cmd == "request-log-prune":
        print(json.dumps(prune_request_log(store.connect(), keep_days=a.keep_days, dry_run=a.dry_run)))
        return 0
    if a.cmd == "page-store":
        from . import page_store
        con = store.connect()
        out = {}
        if a.prune:
            out["pruned"] = page_store.prune(con)
            con.commit()
        out.update(page_store.report(con))
        print(json.dumps(out, indent=1))
        return 0
    if a.cmd == "outcomes":
        print(json.dumps(store.outcomes_summary(a.days), indent=1))
        return 0
    if a.cmd == "status":
        print(json.dumps(status(), indent=1))
        return 0
    ap.error(f"unknown command {a.cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
