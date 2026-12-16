"""Where the graph files live, the query connection, and the reopen rule (docs/GRAPH-ARCHITECTURE.md section 3.5).

- The query connection is DuckDB, read-only, with external access off and the configuration locked: it can read the
  graph file it was opened on and nothing else (no ATTACH, no read_csv/read_text/read_blob of another file, no
  extension install or load). So it cannot open evidence.db or the ingest store; tests/atlas/test_graph.py tries.
- Swap with open handles: the build renames a new file into place; a process that has the old one open keeps it.
  Reader keeps the build it opened; before each request (`current()`) it stats the path, and when the file changed it
  opens the new one for new requests, lets requests in flight finish on the old one, then closes it.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

GRAPH_FILE, EVIDENCE_FILE = "graph.db", "evidence.db"
MAX_AGE_H = 36.0            # proposal (section 3.5): past it the build is stale


def graph_dir() -> Path:
    """DEALFINDER_GRAPH_DIR, else a `graph/` folder beside the store (data/graph/ for the live store)."""
    d = os.environ.get("DEALFINDER_GRAPH_DIR")
    if d:
        return Path(d)
    from .. import store
    return Path(str(store.DB)).resolve().parent / "graph"


def graph_path() -> Path:
    return graph_dir() / GRAPH_FILE


def evidence_path() -> Path:
    return graph_dir() / EVIDENCE_FILE


QUERY_CONFIG = {"access_mode": "READ_ONLY", "enable_external_access": False, "autoinstall_known_extensions": False,
                "autoload_known_extensions": False, "allow_community_extensions": False,
                # (red team 2026-12-09) a cross join's hash table or sort reached 3-4 GB inside the 3 s cap; cap the
                # buffer pool and never spill (a spill would write <graph>.tmp beside the file)
                "memory_limit": "1GB", "temp_directory": "", "lock_configuration": True}


def connect_query(path: Path | str | None = None, threads: int = 2):
    """The connection every graph read and graph_query uses. Read-only, no external access, configuration locked."""
    import duckdb
    cfg = {**QUERY_CONFIG, "threads": int(threads)}
    return duckdb.connect(str(path or build_file(graph_path())), read_only=True, config=cfg)


def meta(con) -> dict:
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM build_meta").fetchall()}


def build_file(path: Path) -> Path:
    """The live graph's own name (graph.<build_id>.db, a hard link build._swap leaves), found by inode; the path itself
    when there is none (a graph copied by hand). DuckDB keeps one database instance per path in a process, so opening
    `graph.db` again after a swap would hand back the old build; its build name is new on every build."""
    ino = os.stat(path).st_ino
    for p in sorted(path.parent.glob("graph.*.db")):
        if p.name != path.name and os.stat(p).st_ino == ino:
            return p
    return path


class _Handle:
    __slots__ = ("con", "build_id", "built_at", "stat", "users", "retired", "lock", "path")

    def __init__(self, path: Path):
        self.path = str(path)
        self.stat = _stat(path)
        self.con = connect_query(build_file(path))
        m = meta(self.con)
        self.build_id, self.built_at = m.get("build_id"), m.get("built_at")
        self.users, self.retired, self.lock = 0, False, threading.Lock()

    def close_if_idle(self):
        if self.retired and self.users == 0 and self.con is not None:
            self.con.close()
            self.con = None


def _stat(path: Path):
    st = os.stat(path)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


class Reader:
    """One per process. `with reader.use() as (con, build_id):` gives the current build's connection for one
    request; DuckDB connections are not shared across threads, so each use takes a cursor of the handle."""

    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else None
        self._h: _Handle | None = None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or graph_path()

    def current(self, lease: bool = False) -> _Handle | None:
        """The handle for new requests, reopened when the file on disk changed. None when there is no graph.
        lease: count one user on it before the lock is released, so a swap by another thread cannot close it between
        here and the request's first statement (it closes when its last user is done)."""
        p = self.path
        try:
            st = _stat(p)
        except FileNotFoundError:
            # the file went away under us: keep serving the build we have open, unless the graph folder itself
            # changed (DEALFINDER_GRAPH_DIR), where there is no graph
            with self._lock:
                h = self._h if self._h is not None and self._h.path == str(p) else None
                if h is not None and lease:
                    with h.lock:
                        h.users += 1
                return h
        with self._lock:
            h = self._h
            if h is None or h.stat != st or h.path != str(p):
                new = _Handle(p)
                if h is not None:
                    with h.lock:
                        h.retired = True
                        h.close_if_idle()
                self._h = h = new
            if lease:
                with h.lock:
                    h.users += 1
            return h

    @contextmanager
    def use(self):
        h = self.current(lease=True)
        if h is None:
            raise FileNotFoundError(f"no graph at {self.path} (run: jobs graph-build)")
        try:
            with h.lock:
                cur = h.con.cursor()
        except BaseException:
            with h.lock:
                h.users -= 1
                h.close_if_idle()
            raise
        try:
            yield cur, h.build_id
        finally:
            cur.close()
            with h.lock:
                h.users -= 1
                h.close_if_idle()

    def age_h(self) -> float | None:
        h = self.current()
        if h is None or not h.built_at:
            return None
        return (time.time() - float(h.built_at)) / 3600.0

    def stale(self) -> bool:
        a = self.age_h()
        return a is None or a > MAX_AGE_H

    def close(self):
        with self._lock:
            if self._h is not None:
                self._h.retired = True
                self._h.close_if_idle()
            self._h = None


_READER: Reader | None = None
_reader_lock = threading.Lock()


def reader() -> Reader:
    global _READER
    with _reader_lock:
        if _READER is None:
            _READER = Reader()           # path resolved on every request: graph_path() follows the environment
        return _READER
