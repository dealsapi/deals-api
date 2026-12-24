"""How many areas the national crawl reads at once: as many as this Mac has room for (LIMITS B63; docs/DECISIONS.md
"The crawl reads as many areas as the Mac has room for").

Every STEP_S the crawl reads what can run short (`readings`) and `step` answers up, stay or down. `Slots` is the gate
the areas pass: a step down starts no new area until enough have ended, and stops none being read, but the sites read or
checked at once (livefetch.SITES_MAX) fall with it, so the running areas go on slower at once. None of this touches
the pace to a site: the limits per host and per /24 (livefetch) are the process's, whatever number of areas is read."""
from __future__ import annotations

import http.client
import os
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from .. import livefetch as lf
from . import store

STEP_S = 90.0
# reading -> (room below this, short above this), each "higher is shorter"; between the two the number stays
LIMITS = {"load": (0.7, 1.0),        # 1-minute load a core
          "memory": (0.6, 0.8),      # share of the memory in use
          "lock_s": (1.0, 5.0),      # wait for the store's write lock
          "model": (0.9, None),      # share of the model places in use: full is no reason to do less
          "api_s": (0.7, 1.0)}       # a new ask of the live API (the owner's bar: under 1 s)
# After a step down, of the sites the areas left would read. At 1.0 a replay stood right at half of the requests, with no
# room for one more: a site let in has its request open more of the time once fewer sites wait for the same network
SITES_SHARE = 0.75
API = f"http://127.0.0.1:{os.environ.get('ATLAS_PUBLIC_PORT') or 8792}/v2/deals?"


def _api_s() -> float:
    """The middle one of three new asks, each for the cuisine of a random venue in the densest US map cells: a repeated
    ask comes from a cache and the big cities are the slowest. The header marks them as our own, not counted as demand
    (ops/atlas-public-check.sh)."""
    took = []
    for r in store.connect().execute(
            "SELECT lat, lon, cuisine q FROM venues WHERE cuisine > '' AND cell IN (SELECT cell FROM venues WHERE lat "
            "BETWEEN 24 AND 50 AND lon BETWEEN -125 AND -66 GROUP BY cell ORDER BY COUNT(*) DESC LIMIT 200) "
            "ORDER BY RANDOM() LIMIT 3").fetchall():
        t = time.monotonic()
        try:
            urllib.request.urlopen(urllib.request.Request(API + urllib.parse.urlencode(dict(r)),
                                                          headers={"X-Dealsapi-Internal": "1"}), timeout=10).read()
            took.append(time.monotonic() - t)
        except (OSError, http.client.HTTPException):
            took.append(10.0)        # no answer: the API is short of room, not fine
    return sorted(took)[1]


def _lock_s() -> float:
    con, t = store.connect(), time.monotonic()
    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        pass                         # never got it: the whole wait counts
    con.rollback()
    return time.monotonic() - t


def readings() -> dict:
    from . import discover
    free = int(subprocess.run(["sysctl", "-n", "kern.memorystatus_level"], capture_output=True, text=True).stdout)
    return {"load": os.getloadavg()[0] / os.cpu_count(), "memory": 1 - free / 100, "lock_s": _lock_s(),
            "model": 1 - discover._extract_sem._value / discover.EXTRACT_PARALLEL, "api_s": _api_s()}


def step(now: dict) -> tuple[int, str]:
    """(1, 0 or -1, the reading that decided)."""
    for k, (_, short) in LIMITS.items():
        if short is not None and now[k] > short:
            return -1, k
    return next(((0, k) for k, (room, _) in LIMITS.items() if now[k] >= room), (1, "room"))


class Slots:
    """`with slots:` one area reads sites. `start` places, then 1 to `high`; `follow` moves the number."""

    def __init__(self, start: int, high: int):
        self.high, self.n, self._used = high, min(start, high), 0
        self._c = threading.Condition()
        # (places, sites read at once) before the first step down, until those places are back
        self._full: tuple[int, float] | None = None

    def __enter__(self):
        with self._c:
            self._c.wait_for(lambda: self._used < self.n)
            self._used += 1

    def __exit__(self, *_):
        with self._c:
            self._used -= 1
            self._c.notify_all()

    def follow(self, ended: threading.Event, log) -> None:
        """Until `ended`: up by 2, down by half, never outside 1..high. What cannot be read changes nothing."""
        while (sites := self._sites(ended)) is not None:
            try:
                now = readings()
            except Exception as ex:  # noqa: BLE001 - a reading that fails is no reason to stop the crawl
                log(f"  areas at once: {self.n}, not read ({type(ex).__name__}: {str(ex)[:120]})")
                continue
            way, why = step(now)
            with self._c:
                was, self.n = self.n, {1: min(self.high, self.n + 2), 0: self.n, -1: max(1, self.n // 2)}[way]
                self._c.notify_all()
            if self.n < was:
                self._full = self._full or (was, sites)
            elif self._full and self.n >= self._full[0]:
                self._full = None
            lf.SITES_MAX = max(self.n, int(SITES_SHARE * self._full[1] * self.n / self._full[0])) if self._full else None
            if self.n != was:
                log(f"  areas at once: {was} -> {self.n}, sites at once: {lf.SITES_MAX or 'free'} ({why}; "
                    + ", ".join(f"{k} {v:.2f}" for k, v in now.items()) + ")")

    @staticmethod
    def _sites(ended: threading.Event) -> float | None:
        """The sites being read at once, on average over the next STEP_S; None once `ended`."""
        seen, end = [], time.monotonic() + STEP_S
        while time.monotonic() < end:
            if ended.wait(STEP_S / 90):
                return None
            seen.append(lf.sites_reading())
        return sum(seen) / len(seen)
