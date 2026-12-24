"""Offline tests of atlas/room.py: the number of areas read at once follows the Mac's room.

    .venv/bin/python tests/atlas/test_room.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["DEALFINDER_ATLAS_DB"] = str(Path(tempfile.mkdtemp(prefix="atlas_room_")) / "atlas.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dealfinder.atlas import room  # noqa: E402

FREE = {k: v[0] / 2 for k, v in room.LIMITS.items()}


def test_up_only_with_room_everywhere_down_when_any_is_short():
    assert room.step(FREE) == (1, "room")
    for k, (enough, short) in room.LIMITS.items():
        assert room.step({**FREE, k: enough}) == (0, k), "between the two limits nothing moves: no flapping"
        assert room.step({**FREE, k: (short or 99) + 1}) == (0 if short is None else -1, k)


def test_an_api_that_does_not_answer_is_no_room():
    from dealfinder.atlas import store
    con = store.connect()
    for i in range(3):
        con.execute("INSERT INTO venues (venue_id, name, cuisine, lat, lon, cell) VALUES (?, 'x', 'pizza', 40, -100, 'c')", (f"n{i}",))
    con.commit()
    real, room.API = room.API, "http://127.0.0.1:9/?"
    try:
        assert room.step({**FREE, "api_s": room._api_s()}) == (-1, "api_s")
    finally:
        room.API = real


def test_the_places_move_inside_their_bounds_and_a_step_down_stops_no_area():
    real, room.STEP_S = (room.readings, room.STEP_S), 0.01
    now, seen, ended, s = dict(FREE), [], threading.Event(), room.Slots(2, 8)
    room.readings = lambda: seen.append(s.n) or dict(now)
    t = threading.Thread(target=s.follow, args=(ended, lambda m: None))
    try:
        t.start()
        while len(seen) < 10:
            time.sleep(0.01)
        assert s.n == 8 and max(seen) == 8 and seen[0] == 2, seen
        for _ in range(8):
            s.__enter__()
        now["load"] = 99.0
        while s.n != 1:
            time.sleep(0.01)
        got = threading.Event()
        threading.Thread(target=lambda: (s.__enter__(), got.set()), daemon=True).start()
        for _ in range(7):
            s.__exit__()
        assert not got.wait(0.1), "one is still read: no place"
        s.__exit__()
        assert got.wait(2)
        room.readings = lambda: 1 / 0
        time.sleep(0.05)
        assert s.n == 1 and t.is_alive(), "a reading that fails changes nothing"
    finally:
        ended.set()
        t.join(2)
        room.readings, room.STEP_S = real
        room.lf.SITES_MAX = None


def test_a_step_down_slows_what_is_running_and_a_step_up_gives_it_back():
    """(2026-12-23) areas in progress went on at full load after a step down. The sites being read or checked now follow
    the areas: half as many areas, half as many sites as before the first step; a site that waits is not a failed one."""
    import asyncio
    from dealfinder import livefetch as lf
    real = room.readings, room.STEP_S, lf._net_key
    s, now, logs, ended, stop = room.Slots(8, 8), dict(FREE), [], threading.Event(), threading.Event()

    async def key(host):
        return host

    async def site(i):
        while not stop.is_set():
            k = await lf.site_slot(f"https://s{i}.test/", time.monotonic() + 60)
            assert k, "it waits: never told that its time ran out"
            await asyncio.sleep(0.01)
            lf.site_slot_release(k)
            await asyncio.sleep(0)

    async def all_sites():
        await asyncio.gather(*map(site, range(40)))

    def until(what, secs=10):
        end = time.monotonic() + secs
        while not what():
            assert time.monotonic() < end, (s.n, lf.SITES_MAX, lf.sites_reading(), logs)
            time.sleep(0.005)
    room.readings, room.STEP_S, lf._net_key = (lambda: dict(now)), 0.3, key
    web = threading.Thread(target=lambda: asyncio.run(all_sites()))
    t = threading.Thread(target=s.follow, args=(ended, logs.append))
    try:
        web.start()
        until(lambda: lf.sites_reading() > 20)
        assert lf.SITES_MAX is None, "no number of its own before a step down"
        t.start()
        now["api_s"] = 99.0
        until(lambda: s.n == 4)
        until(lambda: lf.SITES_MAX)
        half = lf.SITES_MAX
        assert 5 <= half <= 20, half
        until(lambda: lf.sites_reading() <= half)
        until(lambda: s.n == 2)
        until(lambda: lf.SITES_MAX <= (half + 1) // 2 and lf.sites_reading() <= lf.SITES_MAX)
        now["api_s"] = 0.0
        until(lambda: s.n == 8)
        until(lambda: lf.SITES_MAX is None and lf.sites_reading() > 20)
    finally:
        stop.set()
        ended.set()
        lf.SITES_MAX = None
        web.join(5)
        if t.ident:
            t.join(5)
        room.readings, room.STEP_S, lf._net_key = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
