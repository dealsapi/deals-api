"""Model-call throughput (2026-11-27; docs/DECISIONS.md "Pacing limits removed"; docs/LIMITS.md).

The owner, 2026-11-27: "anything that's stalling our progress, whether that be a per day refresh or a page limit or
whatever, shouldn't be something that we adhere to if it's limiting us". Model calls run on his fixed-price
subscription (`claude -p`), so a dollar figure in this code is bookkeeping, not money. What a job needs instead of a
spend cap is (1) enough model calls in flight at once and (2) a guard that stops a job looping on a broken model or a
malformed answer. This module is both:

- WORKERS (`ATLAS_MODEL_WORKERS`, default 12 on this 14-core / 48 GB machine: each `claude -p` child is one Node
  process): model calls a job keeps in flight. It is ONLY about model calls. No page fetch goes through here, so
  raising it cannot raise a request rate to any venue's or third party's site: fetching keeps its own per-host pace,
  per-/24 slots and refusal ladder (dealfinder.livefetch, atlas/watch.py, atlas/thirdparty.py), unchanged.
- Guard: stops a job from STARTING more model calls after FAIL_STOP (`ATLAS_MODEL_FAIL_STOP`, 8) failed or malformed
  answers in a row, or at once when the service says the subscription's usage limit is reached (dealfinder.llm raises
  "usage_limit: ...") or its login has expired. A success resets the count. This replaces every per-run and per-day dollar ceiling as the
  runaway-loop stop.
- Rate-limit back-off lives in dealfinder.llm.run (shared by every caller): a rate-limited or overloaded answer waits
  and retries with exponential back-off, all threads of the process pausing together.

`map_calls(fn, items)` runs fn over items with WORKERS threads, in order, and stops submitting when the guard trips.
Pure apart from what fn does."""
from __future__ import annotations

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor


def _int_env(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, "").strip() or default)
        return v if v > 0 else default
    except ValueError:
        return default


WORKERS = _int_env("ATLAS_MODEL_WORKERS", 12)
FAIL_STOP = _int_env("ATLAS_MODEL_FAIL_STOP", 8)


def workers() -> int:
    """The current setting (read at call time, so a test or an operator can set it after import)."""
    return _int_env("ATLAS_MODEL_WORKERS", WORKERS)


# (2026-12-22) the `claude` CLI's words when the subscription's login has expired: every call fails until it is renewed
# ("Failed to authenticate. API Error: 401 OAuth access token has expired. Re-authenticate to continue.")
LOGIN_RX = re.compile(r"Failed to authenticate|API Error: 401|Please run /login")


class Guard:
    """Consecutive model failures in one job. `ok()` after an answer that was used, `fail(why)` after an error or a
    malformed answer; `stopped` is None while the job may start another call, else why not."""

    def __init__(self, limit: int | None = None):
        self.limit = limit or _int_env("ATLAS_MODEL_FAIL_STOP", FAIL_STOP)
        self.run = 0
        self.failures = 0
        self.stopped: str | None = None
        self.passing = False       # stopped by a run of failures alone, which may pass; never a usage limit or a login
        self._lock = threading.Lock()

    def ok(self) -> None:
        with self._lock:
            self.run = 0

    def fail(self, why: str | None = None) -> None:
        with self._lock:
            self.run += 1
            self.failures += 1
            w = str(why or "")
            hard = None
            if w.startswith("usage_limit") or "usage_limit" in w[:40]:
                hard = f"model usage limit reached: {w[:160]}"
            elif LOGIN_RX.search(w):
                hard = f"model login failed: {w[:160]}"
            if hard:       # also after a run of failures stopped the job: a call still in flight says why it must stay so
                if self.passing or not self.stopped:
                    self.stopped, self.passing = hard, False
            elif self.run >= self.limit and not self.stopped:
                self.passing = True
                self.stopped = f"{self.run} model failures in a row (ATLAS_MODEL_FAIL_STOP {self.limit}); last: {w[:160]}"

    def room(self) -> str | None:
        return self.stopped


def map_calls(fn, items: list, n_workers: int | None = None, guard: Guard | None = None, before=None) -> list:
    """[fn(item) or None] in the order of items, with n_workers threads (default workers()). before(item) -> a reason
    string stops submitting (e.g. a run limit an operator set); a tripped guard stops submitting too. Items never
    submitted come back as None. An exception in fn is returned as the exception object (the caller decides)."""
    n = max(1, n_workers or workers())
    out: list = [None] * len(items)
    if not items:
        return out
    with ThreadPoolExecutor(min(n, len(items))) as ex:
        futs = {}
        i = 0
        while i < len(items) or futs:
            while i < len(items) and len(futs) < n:
                if (guard and guard.room()) or (before and before(items[i])):
                    i = len(items)
                    break
                futs[ex.submit(fn, items[i])] = i
                i += 1
            if not futs:
                break
            done = next(iter(_wait_first(futs)))
            k = futs.pop(done)
            try:
                out[k] = done.result()
            except Exception as e:  # noqa: BLE001 - handed back to the caller
                out[k] = e
    return out


def _wait_first(futs):
    from concurrent.futures import FIRST_COMPLETED, wait
    done, _ = wait(list(futs), return_when=FIRST_COMPLETED)
    return done
