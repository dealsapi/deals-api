#!/usr/bin/env python3
"""Redirects: a page and its robots.txt follow as many as livefetch.MAX_REDIRECTS, every hop under robots.txt and the
rests of the host it lands on, and a loop ends. No network (httpx MockTransport).

  .venv/bin/python tests/atlas/test_redirects.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-redirects-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import verify  # noqa: E402

lf.DEFAULT_GAP_S = 0.0
ASKED = []


def handler(req):
    h, p = req.url.host, req.url.path
    ASKED.append(str(req.url))
    if p == "/robots.txt":
        if h == "robots-loop.test":
            return _hop("/robots.txt")
        if h == "closed.test":
            return lf.httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return lf.httpx.Response(404)
    if h == "loop.test":
        return _hop("/b" if p == "/a" else "/a")
    if p.startswith("/hop"):                               # /hopN -> ... -> /hop0 -> /page
        n = int(p[4:])
        return _hop(f"/hop{n - 1}" if n else "/page")
    if p == "/to-closed":
        return _hop("https://closed.test/page")
    return lf.httpx.Response(200, text="<html><body>happy hour</body></html>", headers={"content-type": "text/html"})


def _hop(to):
    return lf.httpx.Response(301, headers={"location": to})


def get(url):
    async def go():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as c:
            return await verify._get(c, lf, url, time.monotonic() + 30, cache=False)
    ASKED.clear()
    return asyncio.run(go())


def test_five_redirects_reach_the_page():
    p = get("https://rebrand.test/hop4")                   # /hop4 .. /hop0, then /page: five redirects
    assert p.status == 200 and p.final_url == "https://rebrand.test/page", (p.status, p.error)


def test_a_loop_ends():
    p = get("https://loop.test/a")
    assert p.error == "too many redirects"
    assert [u for u in ASKED if not u.endswith("robots.txt")] == ["https://loop.test/a", "https://loop.test/b"]


def test_a_looping_robots_txt_is_asked_once():
    assert "too many redirects" in get("https://robots-loop.test/").error
    assert ASKED == ["https://robots-loop.test/robots.txt"]


def test_one_past_the_limit_is_refused():
    assert get(f"https://long.test/hop{lf.MAX_REDIRECTS - 1}").status == 200
    assert get(f"https://long2.test/hop{lf.MAX_REDIRECTS}").error == "too many redirects"


def test_every_hop_obeys_the_landing_host():
    p = get("https://open.test/to-closed")
    assert "robots" in p.error and "https://closed.test/page" not in ASKED, (p.error, ASKED)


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
