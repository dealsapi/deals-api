"""Offline tests for the recorded refusal causes (2026-12-04, atlas/fetch_cause.py, schema 20 table fetch_cause;
docs/DECISIONS.md "Refusal causes recorded"): verify._get notes why each fetch did not give a page (livefetch.note_cause),
the verdict writers (site check, watch.save, the refresh's refused rows) store it, `jobs refusal-causes` counts it by
cause and area, and nothing about the fetch itself changes. Also the robots.txt cache's ATLAS_ROBOTS_TTL_S.

No network: every request goes through verify._get on an httpx MockTransport. Each test has its own DB and rest file;
data/atlas.db and the machine's shared rest file are never touched.

    .venv/bin/python tests/atlas/test_fetch_cause.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_cause_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_ROBOTS_TTL_S", None)
sys.path.insert(0, str(ROOT))

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import fetch_cause, store, verify, watch  # noqa: E402

_n = [0]


def reset():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    for x in (lf.CACHE.pages, lf.CACHE.robots, lf._NEXT, lf._REST, lf._LADDER, lf.CAUSES, lf.CAUSES_HOST,
              lf.ROBOTS_NET):
        x.clear()
    lf._SHARED.update(sig=None, rests={})
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    return store.connect()


ASKED: list = []
CF = {"server": "cloudflare", "cf-ray": "8f00000000000000-EWR", "content-type": "text/html"}


def _dns_error(req):
    e = lf.httpx.ConnectError("cannot resolve dead.test", request=req)
    e.__cause__ = socket.gaierror(8, "nodename nor servname provided")
    return e


def handler(req):
    h, p = req.url.host, req.url.path
    ASKED.append(str(req.url))
    if p == "/robots.txt":
        if h == "robo.test":
            return lf.httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if h == "dead.test":
            raise _dns_error(req)
        if h == "r503.test":
            return lf.httpx.Response(503)
        if h == "sg202.test":     # SiteGround's anti-bot wall on robots.txt (2026-12-11)
            return lf.httpx.Response(202, text='<html><head><meta http-equiv="refresh" content="0;'
                                               '/.well-known/sgcaptcha/?r=%2Frobots.txt"></head></html>',
                                     headers={"sg-captcha": "challenge", "content-type": "text/html"})
        return lf.httpx.Response(404)
    if h == "cf403.test":
        return lf.httpx.Response(403, text="<html><title>Attention Required! | Cloudflare</title>"
                                           "<div id='cf-error-details'>blocked</div></html>", headers=CF)
    if h == "cfmit.test":
        return lf.httpx.Response(403, text="<html><title>Just a moment...</title></html>",
                                 headers={**CF, "cf-mitigated": "challenge"})
    if h == "plain403.test":
        return lf.httpx.Response(403, text="Forbidden", headers={"server": "nginx", "content-type": "text/plain"})
    if h == "wall.test":
        return lf.httpx.Response(503, text="<html><title>Just a moment...</title></html>", headers=CF)
    if h == "akamai.test":
        return lf.httpx.Response(403, text="<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY><H1>Access Denied</H1>"
                                           "You don't have permission. Reference&#32;&#35;18.abc</BODY></HTML>",
                                 headers={"server": "AkamaiGHost", "content-type": "text/html"})
    if h == "slow.test":
        raise lf.httpx.ConnectTimeout("connect timed out", request=req)
    if h == "tls.test":
        e = lf.httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]", request=req)
        e.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
        raise e
    if h == "refused.test":
        e = lf.httpx.ConnectError("All connection attempts failed", request=req)
        e.__cause__ = ConnectionRefusedError(61, "Connection refused")
        raise e
    if h == "shell.test":
        return lf.httpx.Response(200, text="<html><head><script src='/app.js'></script></head><body><div id=\"root\">"
                                           "</div></body></html>", headers={"content-type": "text/html"})
    if h == "empty.test":
        return lf.httpx.Response(200, text="", headers={"content-type": "text/html"})
    if h == "gone.test":
        return lf.httpx.Response(404, text="<html><title>Not found</title></html>", headers={"content-type": "text/html"})
    return lf.httpx.Response(200, text=f"<html><body><p>Happy hour 4-6 pm, $5 drafts at {h}. " + "words " * 60 +
                                       "</p></body></html>", headers={"content-type": "text/html"})


def get(*urls, budget=5.0):
    async def go():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as c:
            return await asyncio.gather(*(verify._get(c, lf, u, time.monotonic() + budget, cache=False) for u in urls))
    return asyncio.run(go())


ALL = ["https://cf403.test/", "https://cfmit.test/", "https://plain403.test/", "https://wall.test/",
       "https://akamai.test/", "https://robo.test/about", "https://dead.test/", "https://r503.test/", "https://slow.test/",
       "https://tls.test/", "https://refused.test/", "https://shell.test/", "https://empty.test/", "https://gone.test/",
       "https://fine.test/", "https://www.doordash.com/store/x"]


def test_each_kind_of_failure_gets_its_cause():
    reset()
    get(*ALL)
    c = {u: lf.cause_of(u, host=False) for u in ALL}
    assert c["https://cf403.test/"]["status"] == 403 and c["https://cf403.test/"]["edge"] == "cloudflare", c
    assert c["https://cf403.test/"]["server"] == "cloudflare" and c["https://cf403.test/"]["challenge"] == "cloudflare"
    assert c["https://cfmit.test/"]["challenge"] == "cloudflare" and c["https://cfmit.test/"]["status"] == 403
    p = c["https://plain403.test/"]
    assert p["status"] == 403 and p["server"] == "nginx" and p["edge"] is None and p["challenge"] is None, p
    assert p["robots"] == "allowed" and p["content_type"] == "text/plain", p
    w = c["https://wall.test/"]
    assert w["stage"] == "challenge" and w["challenge"] == "cloudflare" and w["status"] == 503, w
    assert c["https://akamai.test/"]["edge"] == "akamai" and c["https://akamai.test/"]["challenge"] == "akamai", c
    assert c["https://robo.test/about"]["stage"] == "robots" and c["https://robo.test/about"]["robots"] == "disallowed"
    d = c["https://dead.test/"]
    assert d["stage"] == "robots" and d["robots"] == "unreachable" and d["net_error"] == "dns", d
    assert c["https://r503.test/"]["robots"] == "http_503", c["https://r503.test/"]
    assert c["https://slow.test/"]["net_error"] == "connect_timeout", c["https://slow.test/"]
    assert c["https://tls.test/"]["net_error"] == "tls", c["https://tls.test/"]
    assert c["https://refused.test/"]["net_error"] == "connect_refused", c["https://refused.test/"]
    assert c["https://shell.test/"]["body"] == "js_shell" and c["https://shell.test/"]["status"] == 200
    assert c["https://empty.test/"]["body"] == "empty"
    assert c["https://gone.test/"]["status"] == 404 and c["https://gone.test/"]["stage"] == "http"
    f = c["https://fine.test/"]
    assert f["status"] == 200 and f["body"] is None and f["challenge"] is None and f["error"] is None, f
    assert c["https://www.doordash.com/store/x"]["stage"] == "blocked_host"
    # a second ask of a refused host is answered from its rest: that is the cause then
    get("https://plain403.test/other")
    r = lf.cause_of("https://plain403.test/other", host=False)
    assert r["stage"] == "resting" and r["status"] == 403 and r["robots"] == "not_checked", r
    assert fetch_cause.label({**r, "basis": "fetch"}) == "resting from an earlier HTTP 403"
    # labels the report prints
    lab = {u: fetch_cause.label({**c[u], "basis": "fetch"}) for u in ALL}
    assert lab["https://plain403.test/"] == "HTTP 403", lab
    assert lab["https://cf403.test/"] == "wall: firewall page (cloudflare, HTTP 403)", lab
    assert lab["https://dead.test/"] == "network: dns (at robots.txt)", lab
    assert lab["https://robo.test/about"] == "robots.txt disallows", lab
    assert lab["https://shell.test/"] == "script-only page", lab


def _snapshot(urls):
    """What the fetch path did: every result's fields, the requests sent in order, the rests set."""
    reset()
    ASKED.clear()
    got = get(*urls)
    got += get(*urls)            # (the second round meets the rests the first set)
    res = [(p.url, p.status, p.text, p.content_type, p.error, p.final_url, p.cut) for p in got]
    rests = sorted((k, v[1], v[2]) for k, v in lf._REST.items())
    return res, list(ASKED), rests, sorted(lf.CACHE.robots)


def test_recording_changes_nothing_the_fetch_does():
    """Byte-identical results, requests and rests with the note on, off, and failing in every helper. (2026-12-22:
    challenge_of, edge_of and body_kind also tell a wall from a plain refusal, so they are no recorders any more.)"""
    on = _snapshot(ALL)
    real = (lf.note_cause, lf.net_error_kind)
    try:
        lf.note_cause = None                              # (getattr(lf, "note_cause") is None: nothing noted)
        off = _snapshot(ALL)

        def boom(*_a, **_k):
            raise RuntimeError("recording broke")
        lf.note_cause = boom
        lf.net_error_kind = boom
        broken = _snapshot(ALL)
    finally:
        lf.note_cause, lf.net_error_kind = real
    assert on == off, "recording changed the fetch"
    assert on == broken, "a failing recorder changed the fetch"


def test_verdict_writers_store_the_cause():
    con = reset()
    get("https://plain403.test/", "https://dead.test/", "https://fine.test/")
    now = store.now_iso()
    # the screen: a refused site (watch.save hook) and a read site with nothing (no row)
    from dealfinder.atlas import screen
    screen._write(con, "X", {"url": "https://plain403.test/", "venue_ids": ["node/1"]}, "refused", {}, now)
    screen._write(con, "X", {"url": "https://fine.test/", "venue_ids": ["node/2"]}, "no_offers", {}, now)
    # the refresh: a failed page
    watch.save(con, "https://dead.test/", "venue", "node/3", "failed", {"checked_at": now, "status": 0,
                                                                         "error": "robots.txt unreachable (ConnectError)"},
               None)
    rows = {r["url"]: dict(r) for r in con.execute("SELECT * FROM fetch_cause")}
    assert set(rows) == {"https://plain403.test/", "https://dead.test/"}, rows
    a = rows["https://plain403.test/"]
    assert (a["source"], a["verdict"], a["owner"], a["basis"], a["status"], a["server"]) == \
        ("screen", "refused", "node/1", "fetch", 403, "nginx"), a
    b = rows["https://dead.test/"]
    assert (b["source"], b["verdict"], b["net_error"], b["robots"]) == ("refresh", "failed", "dns", "unreachable"), b
    # the page_watch rows themselves are as before (the hook adds a row elsewhere, never edits this one)
    pw = con.execute("SELECT outcome, error, status FROM page_watch WHERE url='https://plain403.test/'").fetchone()
    assert tuple(pw) == ("screened_none", "refused", 0), tuple(pw)
    # a reused site-check verdict (no fetch in this process): the site check's row is the basis
    lf.CAUSES.clear()
    lf.CAUSES_HOST.clear()
    fetch_cause.record(con, "https://old.test", "site_check", "fail:blocked", "node/9",
                       cause={"stage": "robots", "robots": "disallowed"})
    screen._record_unread(con, "X", {"_url": "https://old.test", "venue_id": "node/9"}, "refused", now)
    r = dict(con.execute("SELECT * FROM fetch_cause WHERE url='https://old.test' AND source='screen'").fetchone())
    assert r["basis"] == "reused:site_check" and r["robots"] == "disallowed" and r["verdict"] == "refused", r
    # nothing at all known: still a row, basis none
    screen._record_unread(con, "X", {"_url": "https://never.test", "venue_id": "node/8"}, "dead", now)
    r = dict(con.execute("SELECT * FROM fetch_cause WHERE url='https://never.test'").fetchone())
    assert r["basis"] == "none" and r["stage"] is None, r
    # the refresh's own refused rows (refresh-reeval --fetch, siblings): only when there was a row to mark
    from dealfinder.atlas import refresh
    get("https://cf403.test/p")
    refresh._refused_row(con, "https://cf403.test/p", now)          # no page_watch row: nothing
    assert con.execute("SELECT COUNT(*) FROM fetch_cause WHERE url='https://cf403.test/p'").fetchone()[0] == 0
    watch.save(con, "https://cf403.test/p", "venue", "node/4", "unchanged_hash", {"checked_at": now, "status": 200}, None)
    refresh._refused_row(con, "https://cf403.test/p", now)
    r = dict(con.execute("SELECT * FROM fetch_cause WHERE url='https://cf403.test/p'").fetchone())
    assert (r["verdict"], r["owner"], r["edge"]) == ("refused", "node/4", "cloudflare"), r


def test_review106_a_readable_page_or_another_tenant_is_never_the_cause():
    """(review of #106) The host's last note stands in only for a host-wide stage, never a 200 read of another page,
    never on a shared platform host; the address's own 200 note is no cause, except for a script-only verdict."""
    con = reset()
    get("https://fine.test/ok")
    assert fetch_cause.record(con, "https://fine.test/never", "refresh", "failed") == "none"
    assert fetch_cause.record(con, "https://fine.test/ok", "screen", "refused") == "none"     # (its own 200 read)
    get("https://shell.test/")
    assert fetch_cause.record(con, "https://shell.test/", "screen", "script_only") == "fetch"
    get("https://dead.test/a")                                      # robots.txt: a host-wide stage
    assert fetch_cause.record(con, "https://dead.test/b", "refresh", "failed") == "host"
    r = dict(con.execute("SELECT * FROM fetch_cause WHERE url='https://dead.test/b'").fetchone())
    assert r["net_error"] == "dns" and r["basis"] == "host", r
    lf.note_cause("https://s3.amazonaws.com/a/menu.pdf", {"stage": "resting", "status": 403})
    assert fetch_cause.record(con, "https://s3.amazonaws.com/b/menu.pdf", "refresh", "refused") == "none"
    assert fetch_cause.label({"stage": "robots", "robots": "other", "basis": "fetch"}) == "robots.txt: other"


def test_site_check_records_fetch_failures_only():
    from dealfinder.atlas import layers as L
    con = reset()
    rows = [("o/1", "Blocked Bar", 40.001, -75.0, "https://plain403.test"),
            ("o/2", "Dead Diner", 40.0012, -75.0, "https://dead.test"),
            ("o/3", "Fine Cafe", 40.0014, -75.0, "https://fine.test")]
    with con:
        for vid, name, lat, lon, site in rows:
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) "
                        "VALUES (?,?,?,?,?,?,?,?,'overture')", (vid, name, name.lower(), "restaurant", lat, lon,
                                                               store.cell_of(lat, lon), site))
    real = L._factory

    @__import__("contextlib").asynccontextmanager
    async def factory():
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler)) as client:
            async def g(url, deadline):
                return await verify._get(client, lf, url, deadline, max_bytes=L.SITE_PAGE_BYTES, req_timeout_s=8.0,
                                         cache=False)
            yield g
    L._factory = factory
    try:
        out = L.check_sites(con, (40.0, -75.001, 40.002, -74.999), time.monotonic() + 10)
    finally:
        L._factory = real
    assert out["fail"].get("blocked") == 1 and out["fail"].get("unreached") == 1, out
    got = {r["owner"]: dict(r) for r in con.execute("SELECT * FROM fetch_cause")}
    assert set(got) == {"o/1", "o/2"}, got            # (Fine Cafe's verdict is a page read: no cause row)
    assert got["o/1"]["verdict"] == "fail:blocked" and got["o/1"]["status"] == 403 and got["o/1"]["source"] == "site_check"
    assert got["o/2"]["verdict"] == "fail:unreached" and got["o/2"]["net_error"] == "dns", got["o/2"]


def test_report_by_cause_and_area_and_the_job_is_store_only():
    con = reset()
    with con:
        con.execute("INSERT INTO onboarded_area (area_key, name, bbox) VALUES ('a1', 'Testville, ZZ', ?)",
                    (json.dumps([39.9, -75.1, 40.1, -74.9]),))
        for vid, lat in (("v1", 40.0), ("v2", 40.01), ("v3", 45.0)):
            con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES (?,?,?,?,?)",
                        (vid, vid, lat, -75.0, store.cell_of(lat, -75.0)))
    fetch_cause.record(con, "https://a/", "screen", "refused", "v1", cause={"stage": "http", "status": 403,
                                                                            "edge": "cloudflare"})
    fetch_cause.record(con, "https://b/", "screen", "refused", "v2", cause={"stage": "robots", "robots": "disallowed"})
    fetch_cause.record(con, "https://c/", "refresh", "failed", "v3", cause={"stage": "exception", "net_error": "dns"})
    con.commit()
    rep = fetch_cause.report(con)
    assert rep["rows"] == 3, rep
    assert rep["by_area"]["Testville, ZZ"] == {"HTTP 403 (cloudflare)": 1, "robots.txt disallows": 1}, rep
    assert rep["by_area"]["other"] == {"network: dns": 1}, rep
    assert rep["http_403_by_edge"] == {"cloudflare": 1}, rep
    assert fetch_cause.report(con, source="refresh")["rows"] == 1
    from dealfinder.atlas import jobs
    import argparse
    assert jobs.store_only_job(argparse.Namespace(cmd="refusal-causes")) == "refusal-causes"
    p = subprocess.run([sys.executable, "-m", "dealfinder.atlas.jobs", "refusal-causes"], cwd=ROOT, capture_output=True,
                       text=True, env={**os.environ, "DEALFINDER_ATLAS_DB": str(store.DB)}, timeout=120)
    assert p.returncode == 0 and "HTTP 403 (cloudflare)" in p.stdout and "Testville, ZZ" in p.stdout, p.stdout + p.stderr


def test_area_is_the_boundary_that_holds_the_venue_not_the_first_box():
    """(board #103) Jersey City lies inside New York's box: its causes went to 'New York, NY' because the first
    onboarded box that held the venue won. The area is now the one whose boundary holds it (bundled Census outlines,
    no fetch), the most specific first; a box-only area counts only when no boundary holds the point."""
    from dealfinder.atlas import onboard
    con = reset()
    b = onboard._bundled()
    nyc, jc = b["3651000"], b["3436000"]

    def box(c):
        lats = [y for r in c["rings"] for _x, y in r]
        lons = [x for r in c["rings"] for x, _y in r]
        return json.dumps([min(lats), min(lons), max(lats), max(lons)])
    with con:
        # New York first (the old code took the first box), then Jersey City; a box-only area over both; two drawn
        # boxes, one inside the other, in open country
        con.execute("INSERT INTO onboarded_area (area_key, name, geoid, bbox, first_at) VALUES "
                    "('census:3651000', 'New York, NY', '3651000', ?, '2026-11-20T00:00:00')", (box(nyc),))
        con.execute("INSERT INTO onboarded_area (area_key, name, geoid, bbox, first_at) VALUES "
                    "('census:3436000', 'Jersey City, NJ', '3436000', ?, '2026-12-04T23:00:00')", (box(jc),))
        con.execute("INSERT INTO onboarded_area (area_key, name, source, bbox) VALUES ('file:x', 'Hudson box', 'file', ?)",
                    (json.dumps([40.5, -74.3, 41.0, -73.6]),))
        con.execute("INSERT INTO onboarded_area (area_key, name, source, bbox) VALUES "
                    "('bbox:44.0,-100.0,45.0,-99.0', 'bbox 44.0,-100.0,45.0,-99.0', 'bbox', '[44.0, -100.0, 45.0, -99.0]')")
        con.execute("INSERT INTO onboarded_area (area_key, name, source, bbox) VALUES "
                    "('bbox:44.4,-99.6,44.6,-99.4', 'bbox 44.4,-99.6,44.6,-99.4', 'bbox', '[44.4, -99.6, 44.6, -99.4]')")
        for vid, lat, lon in (("jc", 40.7238, -74.0489), ("mid", 40.758, -73.9855), ("hud", 40.95, -73.7),
                              ("inner", 44.5, -99.5), ("outer", 44.1, -99.9), ("far", 30.0, -90.0)):
            con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES (?,?,?,?,?)",
                        (vid, vid, lat, lon, store.cell_of(lat, lon)))
    for vid in ("jc", "mid", "hud", "inner", "outer", "far"):
        fetch_cause.record(con, f"https://{vid}.test/", "screen", "refused", vid, cause={"stage": "http", "status": 403})
    con.commit()
    areas = fetch_cause._areas(con)
    assert {a["name"]: a["area"] is not None for a in areas} == {
        "New York, NY": True, "Jersey City, NJ": True, "Hudson box": False, "bbox 44.0,-100.0,45.0,-99.0": True,
        "bbox 44.4,-99.6,44.6,-99.4": True}, areas
    got = {vid: fetch_cause.area_of(lat, lon, areas) for vid, lat, lon in
           con.execute("SELECT venue_id, lat, lon FROM venues")}
    assert got == {"jc": "Jersey City, NJ", "mid": "New York, NY", "hud": "Hudson box",
                   "inner": "bbox 44.4,-99.6,44.6,-99.4", "outer": "bbox 44.0,-100.0,45.0,-99.0", "far": "other"}, got
    rep = fetch_cause.report(con)
    assert {a: sum(d.values()) for a, d in rep["by_area"].items()} == {
        "Jersey City, NJ": 1, "New York, NY": 1, "Hudson box": 1, "bbox 44.4,-99.6,44.6,-99.4": 1,
        "bbox 44.0,-100.0,45.0,-99.0": 1, "other": 1}, rep["by_area"]
    # two boundaries of one size holding the point: the newest onboarded
    a1 = {"name": "old", "bbox": [0, 0, 1, 1], "area": None, "size": 1.0, "at": "2026-11-01T00:00:00"}
    a2 = {**a1, "name": "new", "at": "2026-12-01T00:00:00"}
    assert fetch_cause.area_of(0.5, 0.5, [a1, a2]) == "new" == fetch_cause.area_of(0.5, 0.5, [a2, a1])


def test_migration_adds_the_table_and_keeps_every_row():
    """A schema-19 copy (no fetch_cause): the first connect of this code adds the table, bumps the version to 20 and
    changes no other row; an older reader opening it afterwards is unaffected (the table is simply extra)."""
    path = TMP / "v19.db"
    reset()
    store.DB = path
    con = store.connect()
    with con:
        con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES ('v1','A',1,1,'c')")
        con.execute("DROP TABLE fetch_cause")
        con.execute("UPDATE meta SET v='19' WHERE k='schema_version'")
    con.close()
    store._local.con = None
    store._inited.discard(str(path))
    before = sqlite3.connect(path)
    dump = list(before.iterdump())
    before.close()
    con = store.connect()
    assert con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == str(store.SCHEMA_VERSION) == "21"
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='fetch_cause'").fetchone()
    after = [x for x in sqlite3.connect(path).iterdump() if "fetch_cause" not in x and "schema_version" not in x]
    assert after == [x for x in dump if "schema_version" not in x], "migration changed an existing row or table"


def test_robots_ttl_env():
    def ttl(v):
        env = {k: x for k, x in os.environ.items() if k != "ATLAS_ROBOTS_TTL_S"}
        if v is not None:
            env["ATLAS_ROBOTS_TTL_S"] = v
        return float(subprocess.run([sys.executable, "-c", "from dealfinder import livefetch as l; print(l.ROBOTS_TTL_S)"],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60).stdout)
    assert ttl(None) == 3600.0 and ttl("") == 3600.0 and ttl("abc") == 3600.0 and ttl("0") == 3600.0
    assert ttl("-5") == 3600.0 and ttl("nan") == 3600.0 and ttl("inf") == 3600.0
    assert ttl("86400") == 86400.0 and ttl("7200") == 7200.0 and ttl("999999") == 86400.0
    # the cache honours the value: a robots.txt read 2 h ago is fresh under 24 h, stale under 1 h
    reset()
    ASKED.clear()
    get("https://fine.test/a")
    h = "fine.test"
    ts, rp = lf.CACHE.robots[h]
    lf.CACHE.robots[h] = (ts - 7200, rp)
    old = lf.ROBOTS_TTL_S
    try:
        lf.ROBOTS_TTL_S = 86400.0
        get("https://fine.test/b")
        assert sum(u.endswith("/robots.txt") for u in ASKED) == 1, ASKED
        lf.ROBOTS_TTL_S = 3600.0
        get("https://fine.test/c")
        assert sum(u.endswith("/robots.txt") for u in ASKED) == 2, ASKED
    finally:
        lf.ROBOTS_TTL_S = old


def test_net_error_kinds_and_signatures():
    k = lf.net_error_kind
    e = lf.httpcore.ConnectError("cannot resolve x.test")
    assert k(e) == "dns"
    assert k(lf.httpcore.ConnectError("x.test resolves to a non-public address")) == "non_public"
    assert k(lf.httpx.ReadTimeout("slow")) == "read_timeout"
    assert k(lf.httpx.RemoteProtocolError("bad")) == "protocol"
    assert k(ValueError("x")) == "other:ValueError" and k(None) is None
    assert lf.edge_of({"Server": "cloudflare"}) == "cloudflare" and lf.edge_of({"x-amz-cf-id": "1"}) == "cloudfront"
    assert lf.edge_of({"server": "Sucuri/Cloudproxy"}) == "sucuri" and lf.edge_of({"server": "nginx"}) is None
    assert lf.challenge_of(403, {"x-datadome": "1"}, "") == "datadome"
    assert lf.challenge_of(200, {}, "<html><title>Please verify you are human</title></html>") == "other"
    assert lf.challenge_of(200, {}, "<html><title>Joe's Bar</title><p>Happy hour</p></html>") is None
    assert lf.body_kind("   ") == "empty" and lf.body_kind("%PDF-1.4", "application/pdf") is None
    assert lf.body_kind("<html><body><noscript>Please enable JavaScript</noscript></body></html>") == "js_shell"
    # the in-memory note is bounded
    reset()
    old = lf.CAUSE_MAX
    try:
        lf.CAUSE_MAX = 8
        for i in range(30):
            lf.note_cause(f"https://h{i}.test/", {"stage": "http"})
        assert len(lf.CAUSES) <= 8 and lf.cause_of("https://h29.test") is not None
    finally:
        lf.CAUSE_MAX = old


def test_siteground_wall_recorded_as_its_own_vendor():
    """(2026-12-11, docs/VERIFIED-BOT.md "Measured") SiteGround's HTTP 202 `sg-captcha` challenge on robots.txt: still
    "do not crawl" (nothing about the fetch changes), now recorded as edge / challenge 'siteground' (was a bare
    http_202, 553 rows on 2026-12-11)."""
    reset()
    ASKED.clear()
    p, = get("https://sg202.test/specials")
    assert p.status == 0 and "robots.txt HTTP 202" in (p.error or "") and lf.SG_CHALLENGE_WHY in p.error, p.error
    assert ASKED == ["https://sg202.test/robots.txt"], ASKED          # the page itself was never asked
    c = lf.cause_of("https://sg202.test/specials", host=False)
    assert c["stage"] == "robots" and c["robots"] == "http_202", c
    assert c["edge"] == "siteground" and c["challenge"] == "siteground", c
    assert lf.edge_of({"sg-captcha": "challenge"}) == "siteground"
    assert lf.challenge_of(202, {"sg-captcha": "challenge"}, "") == "siteground"
    assert lf.challenge_of(202, {}, '<meta http-equiv="refresh" content="0;/.well-known/sgcaptcha/?r=%2F">') == "siteground"
    assert lf.challenge_of(202, {}, "<html>accepted</html>") is None


# (2026-12-22, City Bob Evans) Imperva's block page answers 200: a page that is nothing but its frame or its script
IMPERVA_FRAME = ('<html><head><META NAME="ROBOTS" CONTENT="NOINDEX, NOFOLLOW"></head><body style="margin:0px">'
                 '<iframe id="main-iframe" src="/_Incapsula_Resource?SWUDNSAI=30&xinfo=1-2" frameborder=0>Request '
                 'unsuccessful. Incapsula incident ID: 123-456</iframe></body></html>')
IMPERVA_SCRIPT = ('<html><head><META NAME="ROBOTS" CONTENT="NOINDEX, NOFOLLOW"><script src="/_Incapsula_Resource?'
                  'SWJIYLWA=719d34d31c8e3a6e"></script></head><body></body></html>')
MENU = ('<html><head><script src="/_Incapsula_Resource?SWJIYLWA=719d"></script></head><body><h1>Happy hour</h1><p>'
        + "Monday to Friday 3 to 6, five dollar drafts and six dollar wells at the bar. " * 3 + "</p></body></html>")
APP_SHELL = ('<html><head><script src="/app.js"></script><script src="/_Incapsula_Resource?SWJIYLWA=719d"></script>'
             '</head><body><div id="root"></div></body></html>')


def test_an_imperva_block_page_at_200_is_a_refusal():
    for body in (IMPERVA_FRAME, IMPERVA_SCRIPT):
        got = lf.hold_of(200, {}, body, "text/html")
        assert got and got[0] == "wall", got
        assert lf.said(200, "blocked: bot wall") == "stop"
    front = IMPERVA_SCRIPT.replace("<body></body>", "<body>%s</body>")
    real = [front % x for x in ('<img src="/home.jpg">', '<a href="/menu"></a>', '<iframe src="/menu.html"></iframe>')]
    real += [IMPERVA_SCRIPT.replace("<head>", "<head>" + x) for x in
             ('<meta http-equiv="refresh" content="0;url=/home">', '<link rel="canonical" href="/">')]
    real.append(IMPERVA_SCRIPT.replace("<body></body>", '<frameset><frame src="/main.html"></frameset>'))
    for body in (MENU, APP_SHELL, *real):
        assert lf.hold_of(200, {}, body, "text/html") is None, body[:60]


if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
