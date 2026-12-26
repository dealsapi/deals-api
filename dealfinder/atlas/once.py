"""One reader for a cache of a whole-store read (2026-12-24: eight searches at once each read the whole store for itself,
and none was done in 85 s; docs/DECISIONS.md)."""
import threading


def read_once(box: dict, current, usable, fill) -> None:
    """Make the cache `box` current. One thread runs `fill()`; meanwhile the others go on with the value in `box` when
    `usable()` (an earlier read of the same store), and wait for the read when not. `current()`: nothing to read."""
    if current():
        return
    lock = box.get("lock") or box.setdefault("lock", threading.RLock())
    if not lock.acquire(blocking=not usable()):
        return
    try:
        if not current():
            fill()
    finally:
        lock.release()
