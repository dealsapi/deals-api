#!/usr/bin/env python3
"""(2026-12-24) Every cache of a whole-store read is read by one thread at a time (atlas/once.py): eight searches at once
each read the whole store for itself and none was done in 85 s. Counted reads, not clock time. Offline, on test_search's
temp store.

  .venv/bin/python tests/atlas/test_read_once.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs; registers the temp DB before atlas is imported)

from dealfinder.atlas import brand_ask, chain_offers, menu_items, scope, store, venue_state as VS  # noqa: E402

S, N = T.S, 6
con = store.connect()
con.execute("INSERT OR REPLACE INTO meta VALUES (?, 'x')", (menu_items.STAMP,))
con.commit()


class Slow:
    """A connection of the calling thread's own that takes its time, and writes down each statement run on it."""
    def __init__(self, seen):
        self.seen = seen

    def execute(self, sql, params=()):
        self.seen.append(f"{sql} {tuple(params)}")
        time.sleep(0.02)
        return REAL().execute(sql, params)

    def __getattr__(self, name):
        return getattr(REAL(), name)


REAL = store.connect


def clear():
    S._CLOSED_DAYS.update(at=0.0), S._CLOSED_VENUES.update(at=0.0), S._SITE_HOURS.update(at=0.0), scope.forget_marks()
    chain_offers._GHOSTS.update(key=None), chain_offers._COPY_INDEX.update(key=None), menu_items._CACHE.update(stamp=None)
    brand_ask.reset(), S._READS.update(until=0.0), VS._IDX.update(until=0.0), VS._NEAR.update(until=0.0)


# name -> (the ask, words only its whole-store statement holds)
CACHES = {"closed_days": (lambda c: S._closed_days(c), "closed_days:"),
          "closed_venues": (lambda c: S._closed_venues(c), "PRAGMA table_info(venues)"),
          "site_hours": (lambda c: S._site_hours(c), "'hours:"),
          "marked": (lambda c: scope.marked(c), f"SELECT venue_id FROM {scope.TABLE}"),
          "ghosts": (lambda c: chain_offers.ghost_branches(c), "website LIKE '%/%-%'"),
          "copy_index": (lambda c: chain_offers.copy_index(c), "SELECT offer_id, brand_key, status"),
          "menu": (lambda c: menu_items._load(c), "FROM price_seen"),
          "catalogue": (lambda c: brand_ask.catalogue(), "FROM brands WHERE n_venues"),
          "read_index": (lambda c: S._read_index(), "outcome IN"),
          "host_index": (lambda c: VS.host_index(), "EXCEPT SELECT url FROM evidence"),
          "grid": (lambda c: VS._grid(), "SELECT DISTINCT v.venue_id")}


def together(ask) -> list:
    """`ask` in N threads at once; the statements run."""
    seen, gate, out = [], threading.Barrier(N), []

    def go():
        gate.wait()
        out.append(ask(Slow(seen)))
    threads = [threading.Thread(target=go) for _ in range(N)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert len(out) == N, "a thread failed or hung"
    return seen


SEEN: list = []                          # what store.connect()'s own connection ran (brand_ask, the indexes)


def test_many_asks_at_once_read_the_store_once():
    store.connect = lambda *a, **k: Slow(SEEN)
    try:
        for name, (ask, mark) in CACHES.items():
            clear()
            SEEN.clear()
            n = sum(mark in s for s in together(ask) + SEEN)
            assert n == 1, (name, n)
            SEEN.clear()
            assert sum(mark in s for s in together(ask) + SEEN) == 0, (name, "read again while current")
    finally:
        store.connect = REAL


def test_an_old_value_is_served_while_one_thread_reads_and_a_write_is_seen():
    clear()
    assert "v1" not in S._site_hours(store.connect())
    store.connect().execute("INSERT OR REPLACE INTO meta VALUES ('hours:v1', '{\"src\": \"site\"}')")
    store.connect().commit()
    S._SITE_HOURS["at"] -= 61                                        # its minute is over
    reading, go = threading.Event(), threading.Event()

    class Held(Slow):
        def execute(self, sql, params=()):
            reading.set()
            assert go.wait(20)
            return REAL().execute(sql, params)
    t = threading.Thread(target=lambda: S._site_hours(Held([])))
    t.start()
    assert reading.wait(20)
    assert "v1" not in S._site_hours(store.connect())                # the old value, without waiting
    go.set()
    t.join(20)
    assert "v1" in S._site_hours(store.connect())                    # the write is seen


def test_the_refresher_reads_what_is_about_to_expire():
    clear()
    S.fill_caches()
    for box in (S._CLOSED_DAYS, S._CLOSED_VENUES, S._SITE_HOURS, scope._MARKED):
        box["at"] -= 45                                              # under a minute old: an ask would still take it
    VS._NEAR["until"] = 1e-9
    S.refresh_indexes()
    seen: list = []
    store.connect = lambda *a, **k: Slow(seen)
    try:
        for name, (ask, mark) in CACHES.items():
            ask(Slow(seen))
            assert not any(mark in s for s in seen), (name, "left for an ask to read")
    finally:
        store.connect = REAL
    now = time.monotonic()
    assert all(now - box["at"] < 40 for box in (S._CLOSED_DAYS, S._CLOSED_VENUES, S._SITE_HOURS, scope._MARKED))


def test_the_warm_up_reads_every_cache():
    clear()
    S.fill_caches()
    seen: list = []
    store.connect = lambda *a, **k: Slow(seen)
    try:
        for name, (ask, mark) in CACHES.items():
            ask(Slow(seen))
            assert not any(mark in s for s in seen), (name, "read by the first ask after the warm-up")
    finally:
        store.connect = REAL


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", n, "->", type(e).__name__, str(e)[:400])
            traceback.print_exc(limit=4)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
