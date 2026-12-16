"""graph_query runs in worker processes with a hard memory limit and a hard kill at the time cap (red team
2026-12-09, board #540). DuckDB checks its interrupt only between chunks, so one runaway scalar call or hash table
can run past an in-process timer and take the host's memory; a separate process can always be killed.

- A small pool of spawned workers (ATLAS_GRAPH_QUERY_WORKERS, default 2), each with one locked read-only connection
  per graph build (conn.connect_query: no files, no ATTACH, config locked, 1 GB buffer cap, no spill).
- Per request the worker loads the bound into TEMP tables near_venue / near_offer on a fresh cursor and shadows every
  located graph table with a TEMP view cut to the circle (venue -> near_venue; offer and everything hanging off an
  offer -> near_offer; location, adjacency, brand presence and areas -> the circle's cells). So a query cannot read
  anything outside the circle even through a subquery, EXISTS or a LIMIT expression: the bound is enforced on every
  read, not only on the rows returned (finding 4). The dish vocabulary is not located and stays whole.
- The parent waits at most TIMEOUT_S + KILL_GRACE_S and polls the worker's resident memory; past either limit it
  SIGKILLs the worker and starts a fresh one. RLIMIT_AS is set in the worker where the OS enforces it (Linux; macOS
  ignores it, so the RSS watch is the limit there).
"""
from __future__ import annotations

import os
import queue
import subprocess
import threading
import time

from . import grammar as Q

KILL_GRACE_S = 0.5
MEM_LIMIT_MB = int(os.environ.get("ATLAS_GRAPH_QUERY_MEM_MB") or 1536)
POLL_S = 0.05
QUEUE_WAIT_S = float(os.environ.get("ATLAS_GRAPH_QUERY_QUEUE_S") or 10)
RECYCLE_FRACTION = 0.5     # an idle worker above this share of MEM_LIMIT_MB is retired
OFFER_TABLES = ("offer", "time_window", "window_slot", "offers_dish", "offer_item", "offer_tag", "offer_condition",
                "evidence")


class Limit(Exception):
    """The worker was killed: over the time cap or the memory limit. The message is for the caller."""


def _views(db: str) -> list[str]:
    """TEMP views that shadow each located table with its rows inside the circle."""
    b = lambda t: f'"{db}".main.{t}'  # noqa: E731
    cells = f"(SELECT DISTINCT cell FROM {b('venue')} WHERE venue_id IN (SELECT venue_id FROM near_venue))"
    out = [f"CREATE OR REPLACE TEMP VIEW venue AS SELECT * FROM {b('venue')} "
           f"WHERE venue_id IN (SELECT venue_id FROM near_venue)"]
    out += [f"CREATE OR REPLACE TEMP VIEW {t} AS SELECT * FROM {b(t)} WHERE offer_id IN (SELECT offer_id FROM near_offer)"
            for t in OFFER_TABLES]
    out += [
        f"CREATE OR REPLACE TEMP VIEW offer_at AS SELECT * FROM {b('offer_at')} a WHERE EXISTS "
        f"(SELECT 1 FROM near_offer n WHERE n.offer_id = a.offer_id AND n.venue_id = a.venue_id)",
        f"CREATE OR REPLACE TEMP VIEW location AS SELECT * FROM {b('location')} WHERE cell IN {cells} OR cell IN "
        f"(SELECT parent FROM {b('location')} WHERE cell IN {cells}) OR cell IN (SELECT l6.parent FROM {b('location')} "
        f"l6 WHERE l6.cell IN (SELECT parent FROM {b('location')} WHERE cell IN {cells}))",
        f"CREATE OR REPLACE TEMP VIEW location_adj AS SELECT * FROM {b('location_adj')} WHERE cell IN {cells}",
        f"CREATE OR REPLACE TEMP VIEW brand_cell AS SELECT * FROM {b('brand_cell')} WHERE cell IN {cells}",
        f"CREATE OR REPLACE TEMP VIEW brand AS SELECT * FROM {b('brand')} WHERE brand_key IN "
        f"(SELECT brand_key FROM {b('brand_cell')} WHERE cell IN {cells})",
        f"CREATE OR REPLACE TEMP VIEW area_cell AS SELECT * FROM {b('area_cell')} WHERE cell IN {cells}",
        f"CREATE OR REPLACE TEMP VIEW area AS SELECT * FROM {b('area')} WHERE area_key IN "
        f"(SELECT area_key FROM {b('area_cell')} WHERE cell IN {cells})",
    ]
    return out


BOUNDED = frozenset({"venue", "offer_at", "location", "location_adj", "brand_cell", "brand", "area_cell", "area",
                     *OFFER_TABLES})


def run_bounded(cur, job: dict) -> list:
    """In a worker (or a test): load the bound, shadow the located tables, run the checked SQL, first MAX_ROWS rows."""
    cur.execute("CREATE OR REPLACE TEMP TABLE near_venue AS SELECT unnest(?::VARCHAR[]) AS venue_id, "
                "unnest(?::INTEGER[]) AS distance_m", [job["venues"], job["dists"]])
    cur.execute("CREATE OR REPLACE TEMP TABLE near_offer AS SELECT unnest(?::VARCHAR[]) AS offer_id, "
                "unnest(?::VARCHAR[]) AS venue_id, unnest(?::INTEGER[]) AS distance_m",
                [job["offers"], job["ovenues"], job["odists"]])
    db = cur.execute("SELECT current_database()").fetchone()[0]
    for v in _views(db):
        cur.execute(v)
    timer = threading.Timer(Q.TIMEOUT_S, cur.interrupt)       # the soft stop; the parent's kill is the hard one
    timer.start()
    try:
        cur.execute(job["sql"])
        return [r[0] for r in cur.fetchmany(Q.MAX_ROWS)]
    finally:
        timer.cancel()


def _serve(inp, out) -> None:  # pragma: no cover - runs in the child
    """The worker loop: one JSON job per line on stdin, one JSON answer per line on stdout."""
    import json
    try:
        import resource
        lim = MEM_LIMIT_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (lim * 2, lim * 2))   # address space > RSS: generous; Linux only
    except Exception:  # noqa: BLE001 - not enforced on this OS: the parent's RSS watch is the limit
        pass
    from . import conn as C
    cons: dict = {}
    for line in inp:
        job = json.loads(line)
        try:
            con = cons.get(job["path"])
            if con is None:
                for old in cons.values():
                    old.close()
                cons = {job["path"]: C.connect_query(job["path"])}
                con = cons[job["path"]]
            cur = con.cursor()
            try:
                rows = run_bounded(cur, job)
            finally:
                cur.close()
            ans = {"rows": [r if isinstance(r, str) else None for r in rows]}
        except Exception as e:  # noqa: BLE001 - the parent words it (query._error_words)
            ans = {"error": str(e), "type": type(e).__name__}
        out.write(json.dumps(ans) + "\n")
        out.flush()


def _rss_mb(pid: int) -> float:
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=1).stdout
        return int(out.strip() or 0) / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0


class _Worker:
    """One worker process: `python -m dealfinder.atlas.graph.worker`, JSON lines over its pipes (a plain subprocess,
    not multiprocessing: nothing of the parent's main module is re-imported in it)."""

    def __init__(self):
        import sys
        from pathlib import Path
        root = str(Path(__file__).resolve().parents[3])
        env = {**os.environ, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}
        self.proc = subprocess.Popen([sys.executable, "-m", "dealfinder.atlas.graph.worker"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                     env=env, cwd=root)
        self.sel = __import__("selectors").DefaultSelector()
        self.sel.register(self.proc.stdout, __import__("selectors").EVENT_READ)

    def kill(self):
        try:
            self.proc.kill()
            self.proc.wait(2)
        except Exception:  # noqa: BLE001
            pass
        for close in (self.sel.close, self.proc.stdin.close, self.proc.stdout.close):   # no fd left to the GC
            try:
                close()
            except Exception:  # noqa: BLE001
                pass

    def ask(self, job: dict) -> dict:
        import json
        try:
            self.proc.stdin.write(json.dumps(job) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self.kill()
            raise Limit("the query worker was not running; try again") from None
        deadline = time.monotonic() + Q.TIMEOUT_S + KILL_GRACE_S
        next_mem = 0.0
        while True:
            if self.sel.select(POLL_S):
                line = self.proc.stdout.readline()
                if not line:
                    self.kill()
                    raise Limit("the query stopped the worker; narrow it")
                return json.loads(line)
            now = time.monotonic()
            if now >= deadline:
                self.kill()
                raise Limit(f"the query took longer than {Q.TIMEOUT_S:g} s; narrow it")
            if now >= next_mem:
                next_mem = now + 0.2
                if _rss_mb(self.proc.pid) > MEM_LIMIT_MB:
                    self.kill()
                    raise Limit("the query needed too much memory (a join with no condition?); narrow it")
            if self.proc.poll() is not None:
                raise Limit("the query stopped the worker; narrow it")


class Pool:
    """At most `size` workers. A request waits at most QUEUE_WAIT_S for one (red team #2, 2026-12-09: a waiter used
    to block in idle.get() forever when every worker in use was killed, since a killed worker is never put back and
    nothing woke the waiter; and 12 slow queries made a fast one wait 18 s with no cap)."""

    def __init__(self, size: int | None = None):
        self.size = int(size or os.environ.get("ATLAS_GRAPH_QUERY_WORKERS") or 2)
        self.idle: "queue.Queue[_Worker]" = queue.Queue()
        self.made = 0
        self.lock = threading.Lock()

    def _drop(self, w: "_Worker | None" = None) -> None:
        if w is not None:
            w.kill()
        with self.lock:
            self.made -= 1

    def _take(self) -> _Worker:
        deadline = time.monotonic() + QUEUE_WAIT_S
        w = None
        while True:
            if w is None:
                try:
                    w = self.idle.get_nowait()
                except queue.Empty:
                    pass
            if w is not None:
                if w.proc.poll() is None:
                    return w
                self._drop(w)                   # died while idle: never hand a dead worker to a request
                w = None
                continue
            spawn = False
            with self.lock:
                if self.made < self.size:
                    self.made += 1
                    spawn = True
            if spawn:
                try:
                    return _Worker()
                except BaseException:
                    self._drop()
                    raise
            left = deadline - time.monotonic()
            if left <= 0:
                raise Limit("graph_query is busy (every query worker is in use); try again in a few seconds")
            try:                                # wake on a returned worker, or re-check for a free slot soon
                w = self.idle.get(timeout=min(POLL_S * 2, left))
            except queue.Empty:
                w = None

    def run(self, job: dict) -> dict:
        w = self._take()
        try:
            out = w.ask(job)
        except Limit:
            self._drop()                        # killed in ask: the next request starts a fresh one
            raise
        except BaseException:
            self._drop(w)
            raise
        # a worker that kept its memory after a large query (DuckDB holds freed buffers) would push the next,
        # ordinary query over the limit: retire it now instead
        if _rss_mb(w.proc.pid) > MEM_LIMIT_MB * RECYCLE_FRACTION:
            self._drop(w)
        else:
            self.idle.put(w)
        return out

    def close(self):
        while True:
            try:
                self.idle.get_nowait().kill()
            except queue.Empty:
                break
        with self.lock:
            self.made = 0


_POOL: Pool | None = None
_pool_lock = threading.Lock()


def pool() -> Pool:
    global _POOL
    with _pool_lock:
        if _POOL is None:
            _POOL = Pool()
        return _POOL


if __name__ == "__main__":  # pragma: no cover - the worker process
    import sys
    _serve(sys.stdin, sys.stdout)
