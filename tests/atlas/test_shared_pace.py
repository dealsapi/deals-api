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
def shared(gaps):
    wait = real(gaps)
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


def test_an_unusable_file_is_said_once():
    import contextlib, io
    sys.path.insert(0, str(ROOT))
    from dealfinder import livefetch as lf
    path = str(Path(tempfile.mkdtemp(prefix="atlas-pace-")) / "rests.json")
    os.mkdir(path + ".pace")                                              # a folder where the file should be
    saved, os.environ["ATLAS_REST_FILE"] = os.environ.get("ATLAS_REST_FILE"), path
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            assert [lf._shared_start({"net": PACE}), lf._shared_start({"net": PACE})] == [0.0, 0.0]
    finally:
        os.environ.pop("ATLAS_REST_FILE") if saved is None else os.environ.update(ATLAS_REST_FILE=saved)
    assert said.getvalue().count("within this process only") == 1, said.getvalue()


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
