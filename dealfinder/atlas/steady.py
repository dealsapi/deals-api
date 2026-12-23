"""One way to handle a failure, for every job (docs/RELIABILITY.md).

A result is one of four: it WORKED; try it LATER; the thing is GONE; or the fault is OURS. The rules:
  - An error alone never says GONE. Only an answer we read can (a 404 page, "permanently closed").
  - OURS stops the job: nothing is judged, the work stays for the next run, and the exit code is 3.
  - A batch of failures is checked before it is believed (check_batch).
  - What is to be tried LATER is parked with a date and comes back by itself; no person looks at it.
Every run leaves a row in data/runs.db, also one that was killed. `python -m dealfinder.atlas.steady` shows them (for
ops/healthcheck.sh and the status script).
runs.db is its own file so that it never waits for the store's lock; losing it only means some things are retried early.
"""
from __future__ import annotations

import errno
import json
import os
import random
import re
import sqlite3
import sys
import time
from contextlib import closing, contextmanager

WORKED, LATER, GONE, OURS = "worked", "later", "gone", "ours"
EXIT = {WORKED: 0, LATER: 1, OURS: 3}
SILENT_S = 3600               # a live process that noted nothing for this long is reported as hanging
KEEP_S = 90 * 86400           # how long a finished run stays in the table
_OUR_ERRNO = {errno.EMFILE, errno.ENFILE, errno.ENOSPC, errno.EDQUOT, errno.ENETDOWN, errno.ENETUNREACH, errno.EROFS}
_OUR_WORDS = re.compile(r"usage_limit|failed to authenticate|API Error: 401|please run /login|keychain.*locked|"
                        r"disk is full|disk I/O error|readonly database|malformed", re.I)


class Ours(RuntimeError):
    """The fault is on this side (network, disk, login, key, open files): stop, and judge nothing."""


def classify(ex: BaseException) -> str:
    """LATER for one slow or refused answer or a busy lock; OURS for the rest, a bug included. Never GONE."""
    if isinstance(ex, Ours) or getattr(ex, "errno", None) in _OUR_ERRNO or _OUR_WORDS.search(f"{type(ex).__name__}: {ex}"):
        return OURS
    if isinstance(ex, (TimeoutError, ConnectionError)) or type(ex).__name__ == "Busy" or "database is locked" in str(ex):
        return LATER
    return OURS


def check_batch(missed: list, ask, known_good, until: float = float("inf"), most: int = 500, limit: int = 3) -> bool:
    """True: the batch's failures can be believed. False: the time ran out first (until, by time.monotonic()), so the
    batch is unjudged. Raises Ours when they cannot be believed. ask(x) -> True when x answers.
    known_good: things that always answer; more than half must. Then the failures (`most` of them, drawn at random) are
    asked once more, ONE AT A TIME, so that the job's own load is out of the way: when `limit` of them answer now, the
    failures were not theirs. Measured with name lookups, 2026-12-22 (docs/RELIABILITY.md): on a healthy Mac 0 of 8,383
    changed their answer; a sample of 20, or asking 8 at a time, missed most batches spoiled by too few file handles."""
    if not missed:
        return True
    good = again = 0
    for x in known_good:
        if time.monotonic() >= until:
            return False
        good += ask(x)
    if good * 2 <= len(known_good):
        raise Ours(f"self-test: {good} of {len(known_good)} known good names answer")
    for x in random.sample(list(missed), min(most, len(missed))):
        if time.monotonic() >= until:
            return False
        again += ask(x)
        if again >= limit:
            raise Ours(f"{again} of {len(missed)} failures answer when asked again")
    return True


# ------------------------------------------------------------------------------------------------ runs.db
# It never stops or holds up a job that would have worked: a read or write that fails is printed, and the job goes on as
# if nothing were parked. It waits for the lock LOCK_WAIT_S once; after a failure not at all, until a use works again.
LOCK_WAIT_S = 1.0
_failed = False


def _db() -> sqlite3.Connection:
    from . import store
    con = sqlite3.connect(store.DB.parent / "runs.db", timeout=0 if _failed else LOCK_WAIT_S)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY, job TEXT, pid INTEGER, started REAL, beat REAL, ended REAL,
                                        outcome TEXT, why TEXT, counts TEXT);
        CREATE TABLE IF NOT EXISTS parked (job TEXT, item TEXT, tries INTEGER, next_try REAL, why TEXT,
                                           PRIMARY KEY (job, item));""")
    return con


def _try(fn, otherwise=None):
    """fn(connection) in one transaction: all of it or none."""
    global _failed
    try:
        with closing(_db()) as con, con:
            got = fn(con)
        _failed = False
        return got
    except (sqlite3.Error, OSError) as ex:
        _failed = True
        print(f"steady: runs.db not used ({type(ex).__name__}: {ex})", file=sys.stderr, flush=True)
        return otherwise


def _write(sql: str, args: tuple) -> int | None:
    return _try(lambda con: con.execute(sql, args).lastrowid)


class Run:
    def __init__(self, job: str):
        now = time.time()
        self.outcome, self.why, self.counts = WORKED, None, {}
        _write("DELETE FROM run WHERE started < ?", (now - KEEP_S,))
        self.id = _write("INSERT INTO run (job, pid, started, beat) VALUES (?,?,?,?)", (job, os.getpid(), now, now))

    @property
    def code(self) -> int:
        return EXIT[self.outcome]

    def note(self, **counts: int) -> None:
        """Add to the counts, and say that the run is alive."""
        for k, n in counts.items():
            self.counts[k] = self.counts.get(k, 0) + n
        _write("UPDATE run SET beat=?, counts=? WHERE id=?", (time.time(), json.dumps(self.counts), self.id))


@contextmanager
def run(job: str):
    """`with run("find-sites") as r: ...` then `return r.code`. An error inside ends the block and is recorded: one that
    is LATER or OURS by classify() is printed in one line; an unknown one is raised as well, for its traceback."""
    r = Run(job)
    try:
        yield r
    except BaseException as ex:
        r.outcome, r.why = classify(ex), f"{type(ex).__name__}: {ex}"[:300]
        known = r.outcome == LATER or isinstance(ex, (Ours, sqlite3.Error, OSError)) or _OUR_WORDS.search(r.why)
        if not (known and isinstance(ex, Exception)):
            raise
        print(json.dumps({"error": r.why, "outcome": r.outcome}), flush=True)
    finally:
        _write("UPDATE run SET ended=?, outcome=?, why=?, counts=? WHERE id=?",
               (time.time(), r.outcome, r.why, json.dumps(r.counts), r.id))


# ------------------------------------------------------------------------------------------------ parked work
def park(job: str, items, why: str, first_h: float = 20, tries: int = 3) -> list[str]:
    """Try these LATER: after first_h hours, then twice as long each time. Returns (and forgets) those that have now
    failed `tries` times: the caller gives them its normal long rest. Never park what refused us."""
    def go(con):
        done = []
        for i in items:
            n = (con.execute("SELECT tries FROM parked WHERE job=? AND item=?", (job, i)).fetchone() or (0,))[0] + 1
            if n >= tries:
                done.append(i)
            else:
                con.execute("INSERT OR REPLACE INTO parked VALUES (?,?,?,?,?)",
                            (job, i, n, time.time() + first_h * 3600 * 2 ** (n - 1), why))
        con.executemany("DELETE FROM parked WHERE job=? AND item=?", [(job, i) for i in done])
        return done
    return _try(go, [])


def unpark(job: str, items) -> None:
    _try(lambda con: con.executemany("DELETE FROM parked WHERE job=? AND item=?", [(job, i) for i in items]) and None)


def waiting(job: str) -> set[str]:
    """The parked items whose time has not come."""
    return _try(lambda con: {r[0] for r in con.execute(
        "SELECT item FROM parked WHERE job=? AND next_try > ?", (job, time.time()))}, set())


# ------------------------------------------------------------------------------------------------ the health view
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def health() -> list[dict]:
    """Each job's last run: worked, later, ours, running, died (no end, process gone) or silent (no sign for SILENT_S)."""
    from . import store
    db = store.DB.parent / "runs.db"
    if not db.exists():
        return []
    now, out = time.time(), []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=LOCK_WAIT_S)) as con:
        for job, pid, beat, ended, outcome, why, counts in con.execute(
                "SELECT job, pid, beat, ended, outcome, why, counts FROM run WHERE id IN (SELECT MAX(id) FROM run GROUP BY job)"):
            state = outcome if ended else "died" if not _alive(pid) else "silent" if now - beat > SILENT_S else "running"
            good = con.execute("SELECT MAX(ended) FROM run WHERE job=? AND outcome=?", (job, WORKED)).fetchone()[0]
            out.append({"job": job, "state": state, "why": why, "counts": json.loads(counts or "{}"),
                        "last_good_h": round((now - good) / 3600, 1) if good else None,
                        "parked": con.execute("SELECT COUNT(*) FROM parked WHERE job=?", (job,)).fetchone()[0]})
    return out


SAY = {WORKED: ("ok", "worked"), LATER: ("wait", "will try again"), "running": ("wait", "is running"),
       OURS: ("RED", "stopped by a fault on our side"), "died": ("RED", "was cut off"),
       "silent": ("RED", "gives no sign of life")}


CRASH_H, CRASH_ROWS, CRASH_SHARE = 6, 20, 0.05     # more rows and a larger share than this: the rule is broken, not the rows


def write_checks() -> list[str]:
    """One line on the checks of a stored row (writer.RULES): a crash holds the row, so a broken rule would take a whole
    night's rows out of the answers without a word. Only reads."""
    from . import store, writer
    if not store.DB.exists():
        return []
    try:
        with closing(sqlite3.connect(store.DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=LOCK_WAIT_S)) as con:
            since = "at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)"
            rows = con.execute(f"SELECT COUNT(DISTINCT old_deal_id) FROM deal_change WHERE {since} AND status IN "
                               "('created','rewritten',?)", (f"-{CRASH_H} hours", writer.CRASHED)).fetchone()[0]
            crashed = con.execute(f"SELECT substr(reason, 1, instr(reason, ':') - 1), COUNT(DISTINCT old_deal_id) FROM deal_change "
                                  f"WHERE {since} AND status=? GROUP BY 1", (f"-{CRASH_H} hours", writer.CRASHED)).fetchall()
    except sqlite3.Error as ex:
        return [f"wait write-checks cannot be read; {type(ex).__name__}: {ex}"]
    bad = [f"{rule} on {n} of {rows} rows" for rule, n in crashed if n > CRASH_ROWS and n > CRASH_SHARE * rows]
    if bad:
        return [f"RED write-checks crash on our side; {', '.join(bad)} written in {CRASH_H} h: those rows are held, fix the rule"]
    return [f"ok write-checks worked; {sum(n for _r, n in crashed)} crashes on {rows} rows written in {CRASH_H} h"]


def report() -> list[str]:
    """One line a job, `<ok|wait|RED> <job> <what>; <details>`. wait: neither good nor bad news. Only reads."""
    out = write_checks()
    try:
        rows = health()
    except (sqlite3.Error, OSError) as ex:
        return [*out, f"RED run-record cannot be read; {type(ex).__name__}: {ex}"]
    for h in rows:
        colour, what = SAY[h["state"]]
        good = "no good run on record" if h["last_good_h"] is None else f"last good {h['last_good_h']} h ago"
        out.append(" ".join(f"{colour} {h['job']} {what}; {h['why'] + '; ' if h['why'] else ''}{good}, {h['parked']} parked".split()))
    return out


if __name__ == "__main__":
    lines = report()
    print("\n".join(lines), end="\n" if lines else "")
    sys.exit(any(ln.startswith("RED ") for ln in lines))
