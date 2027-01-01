#!/usr/bin/env python3
"""One /24 pace over every process: two processes, a local server that notes when each request arrives. Offline.

  .venv/bin/python tests/atlas/test_shared_pace.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACE = 0.3

# a process that reads 4 pages of its own hosts, all on one /24, the way a paced job does
CHILD = """
import asyncio, fcntl, json, sys, time, urllib.request
sys.path.insert(0, sys.argv[1])
from dealfinder import livefetch as lf
lf.GAP_S = 0.0
if sys.argv[2] != "-":
    lf.NET_PACE_S = float(sys.argv[2])
class Client:                       # net_slot gates only a client that goes to the network; nothing is resolved here
    class _transport:
        class _pool:
            _network_backend = lf.PublicOnlyBackend()
booked, real = [], lf._shared_start
def shared(gaps, net=None):
    wait = real(gaps, net)
    if not wait and lf.rest_file():
        with open(lf.rest_file() + ".pace") as f:           # (under the lock: the other process rewrites it)
            fcntl.flock(f, fcntl.LOCK_SH)
            booked.append(json.load(f)["192.0.2.0/24"])
    return wait
lf._shared_start = shared
async def main():
    for n in range(4):
        host = f"{sys.argv[4]}{n}.example"
        lf._NET_OF[host] = (time.time(), "192.0.2.0/24")
        async with lf.net_slot(Client, f"https://{host}/", time.monotonic() + 20) as ok:
            assert ok
            if not lf.rest_file():
                booked.append(time.time())
            urllib.request.urlopen(sys.argv[3], timeout=5).read()
asyncio.run(main())
print(json.dumps(booked))
"""


def starts(rest_file: str, pace: str = str(PACE)) -> list[list[float]]:
    """Two processes, four requests each to a local server: the booked start times of each."""
    seen: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    env = dict(os.environ, ATLAS_REST_FILE=rest_file)
    kids = [subprocess.Popen([sys.executable, "-c", CHILD, str(ROOT), pace, url, name], env=env, stdout=subprocess.PIPE)
            for name in "ab"]
    got = [json.loads(k.communicate(timeout=60)[0]) for k in kids]
    srv.shutdown()
    assert [k.returncode for k in kids] == [0, 0] and len(seen) == 8, seen
    return got


def gaps_of(times: list[float]) -> list[float]:
    times = sorted(times)
    return [round(b - a, 4) for a, b in zip(times, times[1:])]


def test_two_processes_share_one_network_pace():
    a, b = starts(str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json"))
    assert len(a + b) == 8 and min(gaps_of(a + b)) > PACE - 0.001, gaps_of(a + b)


def test_no_shared_file_leaves_each_process_its_own_pace():
    a, b = starts("off")
    assert len(a) == len(b) == 4 and min(gaps_of(a) + gaps_of(b)) > PACE - 0.05, (gaps_of(a), gaps_of(b))


def test_a_job_that_sets_no_pace_holds_the_rule_too():
    a, b = starts(str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json"), "-")
    assert len(a + b) == 8 and min(gaps_of(a + b)) > 0.5 - 0.001, gaps_of(a + b)


def booking(text: str):
    """_shared_start on a pace file that holds `text`: (first answer, answer after that wait, answer right after)."""
    sys.path.insert(0, str(ROOT))
    from dealfinder import livefetch as lf
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    Path(path + ".pace").write_text(text)
    saved, os.environ["ATLAS_REST_FILE"] = os.environ.get("ATLAS_REST_FILE"), path
    try:
        first = lf._shared_start({"net": PACE})
        time.sleep(first + 0.01)
        return first, lf._shared_start({"net": PACE}) if first else 0.0, lf._shared_start({"net": PACE})
    finally:
        os.environ.pop("ATLAS_REST_FILE") if saved is None else os.environ.update(ATLAS_REST_FILE=saved)


def test_a_start_time_in_the_future_holds_a_network_for_one_pace_only():
    first, second, third = booking('{"net": %f}' % (time.time() + 3600))     # the clock was set back an hour
    assert 0 < first <= PACE and second == 0.0 and third > 0, (first, second, third)


def test_an_unusable_file_stops_every_start_and_is_said_once():
    import contextlib, io
    sys.path.insert(0, str(ROOT))
    from dealfinder import livefetch as lf
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    os.mkdir(path + ".pace")                                              # a folder where the file should be
    saved, os.environ["ATLAS_REST_FILE"] = os.environ.get("ATLAS_REST_FILE"), path
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            assert [lf._shared_start({"net": PACE}), lf._shared_start({"net": PACE})] == [float("inf")] * 2
        assert lf.PACE_LOST and said.getvalue().count("nothing is sent") == 1, said.getvalue()
        os.rmdir(path + ".pace")
        assert lf._shared_start({"net": PACE}) == 0.0 and not lf.PACE_LOST, "usable again"
    finally:
        os.environ.pop("ATLAS_REST_FILE") if saved is None else os.environ.update(ATLAS_REST_FILE=saved)


# a process that holds as many requests open on one /24 as it can get, or that is told 429
HOLDER = """
import asyncio, os, sys, time
sys.path.insert(0, sys.argv[1])
from dealfinder import livefetch as lf
lf.GAP_S, lf.NET_PACE_S, KEY = 0.0, 0.02, "192.0.2.0/24"
class Client:
    class _transport:
        class _pool:
            _network_backend = lf.PublicOnlyBackend()
if sys.argv[2] == "429":
    lf._net_429(KEY)
    print(int(lf.net_resting(KEY)), flush=True)
    sys.exit()
async def one(n):
    host = f"{os.getpid()}-{n}.example"
    lf._NET_OF[host] = (time.time(), KEY)
    async with lf.net_slot(Client, f"https://{host}/", time.monotonic() + float(sys.argv[3])) as ok:
        if ok:
            print("open", flush=True)
            await asyncio.sleep(60)
async def main():
    await asyncio.gather(*(one(n) for n in range(int(sys.argv[2]))))
asyncio.run(main())
print("end", flush=True)
"""


def holder(path: str, *args):
    return subprocess.Popen([sys.executable, "-c", HOLDER, str(ROOT), *map(str, args)], stdout=subprocess.PIPE, text=True,
                            env=dict(os.environ, ATLAS_REST_FILE=path))


# a process that asks for its own hosts on one /24 until it gets no more, with a day's cap of 5
ASKER = """
import asyncio, os, sys, time
sys.path.insert(0, sys.argv[1])
from dealfinder import livefetch as lf
lf.GAP_S, lf.NET_PACE_S, lf.NET_DAY_CAP, KEY = 0.0, 0.02, 5, "192.0.2.0/24"
class Client:
    class _transport:
        class _pool:
            _network_backend = lf.PublicOnlyBackend()
async def main():
    sent = 0
    for n in range(4):
        host = f"{sys.argv[2]}{n}.example"
        lf._NET_OF[host] = (time.time(), KEY)
        async with lf.net_slot(Client, f"https://{host}/", time.monotonic() + 20) as ok:
            sent += bool(ok)
            if ok and n == 0:
                lf.note_status(f"https://{host}/", 503)
    print(sent, await lf.site_slot(f"https://{host}/", time.monotonic() + 20))
asyncio.run(main())
"""


def test_two_processes_share_one_networks_requests_of_the_day():
    import sqlite3
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    env = dict(os.environ, ATLAS_REST_FILE=path)
    kids = [subprocess.Popen([sys.executable, "-c", ASKER, str(ROOT), name], stdout=subprocess.PIPE, text=True, env=env)
            for name in "ab"]
    got = [k.communicate(timeout=60)[0].split() for k in kids]
    assert sum(int(n) for n, _ in got) == 5, got
    con = sqlite3.connect(path + ".days")
    con.execute("DELETE FROM net_wait")
    con.commit()
    t0 = time.time()
    out = subprocess.run([sys.executable, "-c", ASKER, str(ROOT), "c"], capture_output=True, text=True, timeout=60, env=env)
    assert out.stdout.split() == ["0", "False"] and time.time() - t0 < 15, (out, "said at once, not at the deadline")
    assert con.execute("SELECT requests, e429 FROM net_day").fetchall() == [(5, 0)]
    assert 1 <= con.execute("SELECT e5xx FROM net_day").fetchone()[0] <= 2
    assert con.execute("SELECT count(*) FROM net_wait").fetchone()[0] == 4, "the sites that wait"
    con.execute("UPDATE net_day SET day='2000-01-01'")          # the next day
    con.commit()
    out = subprocess.run([sys.executable, "-c", ASKER, str(ROOT), "c"], capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, ATLAS_REST_FILE=path)).stdout.split()
    assert out[0] == "4", out


def test_a_networks_day_grows_from_its_best_clean_day_and_stops_at_a_complaint():
    from datetime import date, timedelta
    from dealfinder import livefetch as lf
    net, cap, grow, real = "192.0.2.0/24", lf.NET_DAY_CAP, lf.NET_DAY_GROW, os.environ.get("ATLAS_REST_FILE")
    day = lambda n: str(date.fromisoformat(lf.crawl_day()) - timedelta(days=n))  # noqa: E731
    try:
        for rows, want in (
                ([], cap),
                ([(1, cap, 0, 0, 0)], grow * cap),                                  # a clean day: grown from that
                ([(1, cap, 0, 0, 0), (0, cap, 0, 0, 0)], (grow - 1) * cap),         # ... less what went out today
                ([(1, 100, 0, 0, 0)], cap),                                         # never under the start
                ([(1, 2 * cap, 0, 0, 0), (0, 3 * cap, 1, 0, 0)], 0),                # a 429 today: nothing more
                ([(3, cap, 0, 0, 0), (2, 2 * cap, 1, 0, 0)], cap),                  # a 429 this fortnight: no growth
                ([(3, 2 * cap, 0, 0, 0), (1, 2 * cap, 0, 0, cap)], 2 * cap),        # refusals past the share: the same
                ([(1, cap, 0, 9, 9)], grow * cap),                                    # a few broken sites are no complaint
                ([(lf.NET_DAY_BACK + 1, 9 * cap, 1, 0, 0)], cap)):                  # forgotten after the window
            os.environ["ATLAS_REST_FILE"] = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
            assert lf.net_left(net) == cap
            for ago, *n in rows:
                lf._day_sql("INSERT INTO net_day (day, net, requests, e429, e5xx, refused) VALUES (?,?,?,?,?,?)", day(ago), net, *n)
            assert lf.net_left(net) == want, (rows, lf.net_left(net), want)
    finally:
        os.environ.pop("ATLAS_REST_FILE") if real is None else os.environ.update(ATLAS_REST_FILE=real)


def test_two_processes_share_the_four_places_of_a_network_and_a_killed_one_gives_its_back():
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    a = holder(path, 3, 20)
    assert [a.stdout.readline().strip() for _ in range(3)] == ["open"] * 3
    b = holder(path, 3, 30)
    try:
        assert b.stdout.readline().strip() == "open"
        c = holder(path, 1, 1.5)
        assert c.communicate(timeout=20)[0].strip() == "end", "four are open: a fifth is not sent"
        a.kill()
        assert b.stdout.readline().strip() == "open", "the killed process's places are free"
    finally:
        a.kill(), b.kill()


def test_three_429s_in_three_processes_rest_the_network_for_all():
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    assert [holder(path, "429").communicate(timeout=20)[0].strip() for _ in range(3)] == ["0", "0", "1"]
    assert holder(path, 1, 1.5).communicate(timeout=20)[0].strip() == "end", "another process sends nothing to it"


def test_a_render_keeps_a_pace_with_no_file_and_asks_no_resting_network():
    sys.path.insert(0, str(ROOT))
    from dealfinder import livefetch as lf
    saved, os.environ["ATLAS_REST_FILE"] = os.environ.get("ATLAS_REST_FILE"), "off"
    real = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **kw: [(2, 1, 6, "", ("192.0.2.7", 443))]
    try:
        url, far = "https://render.example/a", time.monotonic() + 9
        t0 = time.monotonic()
        assert lf.wait_start(url, far) == 0.0 and lf.wait_start(url, far) > 0
        assert time.monotonic() - t0 >= lf.NET_PACE_S - 0.01
        lf._NET_REST["192.0.2.0/24"] = time.time() + 60                        # it just answered 429
        assert lf.wait_start(url, far) is None
    finally:
        lf._NET_REST.pop("192.0.2.0/24", None)
        socket.getaddrinfo = real
        os.environ.pop("ATLAS_REST_FILE") if saved is None else os.environ.update(ATLAS_REST_FILE=saved)


def test_a_file_of_another_shape_is_written_anew():
    for text in ("null", "[1]", '{"net": "soon"}', "{half"):
        first, _, third = booking(text)
        assert first == 0.0 and third > 0, (text, first, third)


if __name__ == "__main__":
    fns = [f for n, f in list(globals().items()) if n.startswith("test_")]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", f.__name__)
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
