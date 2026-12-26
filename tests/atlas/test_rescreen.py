"""Offline tests for the rescreen of no-offer sites (dealfinder/atlas/rescreen.py, `jobs rescreen`, the step inside
`jobs refresh`).

No network: home pages are served by an httpx MockTransport through the production fetch (`watch.fetch` ->
`verify._get`), so robots.txt, conditional requests, refusals and the rests take the real path; every other socket
is refused by a guard. No LLM: the onboarding screen (`discover.read_venue_sites`) is replaced by a fake that answers
a verdict per site. Times are relative to now (no fixed date). Each test runs on its own temporary atlas DB.

    .venv/bin/python tests/atlas/test_rescreen.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import socket
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_rescreen_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ.pop("DEALFINDER_PUBLIC", None)
for k in [k for k in os.environ if k.startswith("ATLAS_RESCREEN")]:
    os.environ.pop(k)
sys.path.insert(0, str(ROOT))

# no socket leaves this process: unix sockets and loopback only; names do not resolve
_real_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, (str, bytes)) or str(addr[0]).startswith("127.") or str(addr[0]) == "::1":
        return _real_connect(self, addr)
    raise OSError(f"test: network blocked ({addr})")


def _no_dns(host, *a, **k):
    raise socket.gaierror(8, f"test: no DNS for {host}")


socket.socket.connect = _guard
socket.getaddrinfo = _no_dns

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, rescreen, store, watch  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))

FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")


def home(name, extra=""):
    return f"<html><body><main><h1>{name}</h1>{FILL}{extra}<p>12 Main St</p></main></body></html>"


OFFER = "<p>Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas and half-price oysters</p>"
NEWS = "<p>We are now open on Sundays from noon, with brunch plates and a new patio out back.</p>"
LINK = '<p><a href="/happy-hour">Happy Hour</a></p>'
_n = [0]


def now_minus(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


class Web:
    """Fake sites by host: {host: {path: body | status}}; ETag on every 200; a log of requests."""

    def __init__(self, sites, robots=None):
        self.sites, self.robots, self.log = sites, robots or {}, []

    def handler(self, req):
        h, p = req.url.host, req.url.path
        self.log.append((h, p, req.headers.get("if-none-match"), req.headers.get("user-agent")))
        if p == "/robots.txt":
            body = self.robots.get(h)
            return lf.httpx.Response(200, text=body) if body else lf.httpx.Response(404)
        body = (self.sites.get(h) or {}).get(p)
        if body is None:
            return lf.httpx.Response(404)
        if body == "conn":
            raise lf.httpx.ConnectError("test: no route", request=req)
        if isinstance(body, int):
            return lf.httpx.Response(body)
        if isinstance(body, tuple):      # (review of #75) (status, location): a redirect
            return lf.httpx.Response(body[0], headers={"location": body[1]})
        tag = '"' + watch.page_hash(watch.normalise(body)) + '"'
        if req.headers.get("if-none-match") == tag:
            return lf.httpx.Response(304, headers={"etag": tag})
        return lf.httpx.Response(200, html=body, headers={"etag": tag})

    def pages(self):
        return [x for x in self.log if x[1] != "/robots.txt"]


class Screen:
    """The onboarding screen, faked: per host a verdict code ('n' nothing, 'd' offers (stores a deal), 'f' a failed
    read, 'x' refused); records each call and whether the home page was handed over."""

    def __init__(self, codes):
        self.codes, self.calls = codes, []

    def __call__(self, venue_ids, key, today, now, label, centre, wall_s=40.0, check_wall_s=None, parallel=1,
                 sites_out=None, deep=False):
        con = store.connect()
        res = {"sites": 0, "pages": 0, "n_found": 0, "n_stored": 0, "deal_ids": [], "cost_usd": 0.0, "calls": 0}
        rows = [dict(r) for r in con.execute(f"SELECT venue_id, website FROM venues WHERE venue_id IN "
                                             f"({','.join('?' * len(venue_ids))})", venue_ids)]
        by_site: dict = {}
        for v in rows:
            by_site.setdefault(discover._site_key(v["website"]), (v["website"], []))[1].append(v["venue_id"])     # (as the reader)
        for url, vids in by_site.values():
            host = url.split("://")[1].split("/")[0]
            primed = url in discover._HOME_KEPT
            self.calls.append({"url": url, "venue_ids": vids, "key": key, "label": label, "primed": primed,
                               "deep": deep})
            code = self.codes.get(host, "n")
            s = {"url": url, "venue_ids": vids, "code": "f" if code == "dead" else code,
                 "error": "refused" if code == "x" else "ConnectError" if code == "dead" else None,
                 "unusable": "fail:dead" if code == "dead" else None, "pages_seen": [(url, "h-" + host, 900, [])],
                 "pages": []}
            if code == "d":
                did = "deal-" + host
                con.execute("INSERT OR REPLACE INTO deals (deal_id, scope, venue_id, title, trust, status, first_seen, "
                            "found_by) VALUES (?, 'venue', ?, 'Happy hour', 'confirmed', 'active', ?, ?)",
                            (did, vids[0], store.now_iso(), key))
                con.commit()
                res["deal_ids"].append(did)
                res["n_stored"] += 1
                res["calls"] += 1
                res["cost_usd"] += 0.005
                s["pages"] = [{"url": url + "happy-hour", "stated": 1, "covered": 1}]
            res["sites"] += 1
            if sites_out is not None:
                sites_out.append(s)
        return res


def fresh_db(sites, ages=None, cities=None):
    """A DB whose venues' sites were screened `ages` days ago with no offer (as onboarding records them)."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    discover._HOME_KEPT.clear()
    con = store.connect()
    tiles: dict = {}
    for i, (host, body) in enumerate(sites.items()):
        lat, lon = (40.70 + i * 0.001, -73.95) if not cities or cities[i] == "NYC" else (32.70 + i * 0.001, -117.15)
        vid = f"node/{i + 1}"
        url = f"https://{host}/"
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?, ?, ?, 'bar', ?, ?, ?, ?, 'osm')", (vid, host, host, lat, lon, store.cell_of(lat, lon), url))
        h = watch.page_hash(watch.normalise(body)) if isinstance(body, str) else None
        age = (ages or {}).get(host, 31)
        watch.save(con, url, "venue", vid, "screened_none",
                   {"checked_at": now_minus(age), "status": 200, "page_hash": h, "chars": 900, "norm_v": watch.NORM_V,
                    "error": "no_offers"}, None)
        tiles.setdefault("New York, NY" if not cities or cities[i] == "NYC" else "San Diego, CA", set()).add(
            _venues.tile_of(lat, lon))
    for name, ts in tiles.items():
        con.execute("INSERT INTO onboarded_area (area_key, name, tiles, status, last_run_at) VALUES (?,?,?,?,?)",
                    (name, name, json.dumps(sorted(ts)), "partial", now_minus(31)))
    con.commit()
    return con


def run_with(web, screen, **kw):
    real_client, real_sites, real_req = lf.client, discover.read_venue_sites, rescreen._requests_now

    def client(limits=None, **k):
        k.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(web.handler), **k)
    lf.client = client
    discover.read_venue_sites = screen
    rescreen._requests_now = lambda: len(web.log)      # a fake client is not counted in livefetch.STATS
    try:
        return rescreen.run(store.connect(), **kw)
    finally:
        lf.client, discover.read_venue_sites, rescreen._requests_now = real_client, real_sites, real_req


def row(con, url):
    return dict(con.execute("SELECT * FROM page_watch WHERE url=?", (url,)).fetchone())


def rs(con, url):
    r = con.execute("SELECT * FROM rescreen_site WHERE url=?", (url,)).fetchone()
    return dict(r) if r else None


# ------------------------------------------------------------------------------------------------------- tests
def test_unchanged_home_is_screened_with_one_read_then_conditionally():
    body = home("Quiet Bistro")
    con = fresh_db({"quiet.test": body})
    old = row(con, "https://quiet.test/")["checked_at"]
    web, scr = Web({"quiet.test": {"/": body}}), Screen({})
    out = run_with(web, scr, sites=10)
    r = row(con, "https://quiet.test/")
    assert out["screened"] == 1 and out["unchanged"] == 1 and out["escalated"] == 0, out
    assert not scr.calls, "an unchanged home page with no sign goes no further"
    assert r["outcome"] == "screened_none" and r["error"] == "no_offers" and r["checked_at"] > old, r
    assert r["etag"] and r["blocks"], "validators and blocks kept for the next rescreen"
    # (2026-12-14) the home page, then its sitemap (no robots.txt Sitemap: line: /sitemap.xml; none here)
    assert [p[1] for p in web.pages()] == ["/", "/sitemap.xml"] and all(x[3] == lf.UA for x in web.log), web.log
    assert any(x[1] == "/robots.txt" for x in web.log), "robots.txt asked first"
    s = rs(con, "https://quiet.test/")
    assert s["cycles"] == 1 and s["fails"] == 0 and s["last_result"] == "precheck:unchanged", s
    # next cycle (screen made old again): a conditional request, a 304, screened again with no body
    con.execute("UPDATE page_watch SET checked_at=? WHERE url='https://quiet.test/'", (now_minus(31),))
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    web.log.clear()
    out = run_with(web, scr, sites=10)
    assert out["unchanged"] == 1 and web.pages()[0][2], (out, web.log)
    assert row(con, "https://quiet.test/")["status"] == 304


def test_changed_home_without_an_offer_sign_is_screened_and_kept():
    con = fresh_db({"news.test": home("News Bar")})
    web, scr = Web({"news.test": {"/": home("News Bar", NEWS)}}), Screen({})
    out = run_with(web, scr, sites=10)
    assert out["changed_no_sign"] == 1 and out["escalated"] == 0 and not scr.calls, out
    r = row(con, "https://news.test/")
    assert r["page_hash"] == watch.page_hash(watch.normalise(home("News Bar", NEWS))) and r["error"] == "no_offers"
    assert rs(con, "https://news.test/")["home_changes"] == 1


def test_offer_words_escalate_to_the_screen_with_the_home_page_handed_over():
    con = fresh_db({"hh.test": home("Happy Tap")})
    web, scr = Web({"hh.test": {"/": home("Happy Tap", OFFER)}}), Screen({"hh.test": "d"})
    out = run_with(web, scr, sites=10, usd=1.0)
    assert out["escalated"] == 1 and "offer_words" in out["escalate_why"], out
    assert scr.calls and scr.calls[0]["primed"] and scr.calls[0]["deep"] and scr.calls[0]["key"] == rescreen.KEY
    assert scr.calls[0]["label"] == "New York, NY", "the city's name labels the extraction (no geocoder call)"
    assert len(web.pages()) == 1, "the screen did not fetch the home page again (it was handed over)"
    r = row(con, "https://hh.test/")
    assert r["outcome"] == "new" and out["verdicts"] == {"offers": 1} and out["n_stored"] == 1, (r, out)
    assert row(con, "https://hh.test/happy-hour")["outcome"] == "new", "its offer page is watched by the refresh"
    led = con.execute("SELECT COUNT(*) FROM meta WHERE k LIKE 'spend:%:rescreen@upkeep'").fetchone()[0]
    assert led == 1 and out["cost_usd"] > 0, "spend in upkeep's ledger"
    assert not discover._HOME_KEPT, "nothing left in the handed-over pages"


def test_a_new_happy_hour_link_escalates_once():
    con = fresh_db({"link.test": home("Link Pub", LINK)})
    web, scr = Web({"link.test": {"/": home("Link Pub", LINK)}}), Screen({"link.test": "n"})
    out = run_with(web, scr, sites=10)
    assert out["escalated"] == 1 and out["escalate_why"].get("new_deal_link") == 1, out
    assert row(con, "https://link.test/")["error"] == "no_offers" and out["screened"] == 1
    assert json.loads(rs(con, "https://link.test/")["deal_links"]) == ["https://link.test/happy-hour"]
    con.execute("UPDATE page_watch SET checked_at=?, etag=NULL WHERE url='https://link.test/'", (now_minus(31),))
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    out = run_with(web, scr, sites=10)
    assert out["escalated"] == 0 and out["unchanged"] == 1, ("the same link is not new the second time", out)


def test_refused_and_robots_leave_the_pool_and_rest():
    con = fresh_db({"no.test": home("No Bar"), "bots.test": home("Bots Bar")})
    web = Web({"no.test": {"/": 403}, "bots.test": {"/": home("Bots Bar")}},
              robots={"bots.test": "User-agent: dealfinder-live\nDisallow: /\n"})  # (for us: CRAWL-RULES.md)
    scr = Screen({})
    out = run_with(web, scr, sites=10)
    assert out["out"] == {"refused": 1, "robots": 1} and not scr.calls, out
    assert row(con, "https://no.test/")["error"] == "refused" and row(con, "https://bots.test/")["error"] == "robots"
    assert lf.resting("https://no.test/other"), "the host that refused rests on the ladder"
    assert not [x for x in web.log if x[0] == "bots.test" and x[1] != "/robots.txt"], "a disallowed page is never asked"
    assert rescreen.pool_count(con) == 0


def test_resting_hosts_are_skipped_and_not_counted_as_screened():
    con = fresh_db({"rest.test": home("Rest Bar"), "ok.test": home("Ok Bar")})
    old = row(con, "https://rest.test/")["checked_at"]
    lf.rest("https://rest.test/", 429, "HTTP 429")
    web, scr = Web({"rest.test": {"/": home("Rest Bar")}, "ok.test": {"/": home("Ok Bar")}}), Screen({})
    out = run_with(web, scr, sites=10)
    assert out["skipped_resting"] == 1 and out["screened"] == 1, out
    assert not [x for x in web.log if x[0] == "rest.test"], "a resting host gets no request"
    assert row(con, "https://rest.test/")["checked_at"] == old and rs(con, "https://rest.test/") is None


def test_two_failed_reads_record_failed_and_keep_the_old_screen_until_then():
    con = fresh_db({"down.test": home("Down Bar")})
    old = row(con, "https://down.test/")["checked_at"]
    web, scr = Web({"down.test": {"/": 503}}), Screen({"down.test": "f"})
    out = run_with(web, scr, sites=10)
    assert out["escalated"] == 1 and out["failures"] == 1 and "read_failed" in out["escalate_why"], out
    r = row(con, "https://down.test/")
    assert r["checked_at"] == old and r["error"] == "no_offers", "a failed read is not a screen"
    assert rs(con, "https://down.test/")["fails"] == 1
    out = run_with(web, scr, sites=10)
    assert out["picked"] == 0, "not tried again inside the retry gap"
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    out = run_with(web, scr, sites=10)
    assert out["out"] == {"failed": 1} and row(con, "https://down.test/")["error"] == "failed", out
    assert rescreen.pool_count(con) == 0


def test_a_dead_domain_needs_two_failed_reads():
    con = fresh_db({"gone.test": home("Gone Bar")})
    web, scr = Web({"gone.test": {"/": "conn"}}), Screen({"gone.test": "dead"})
    out = run_with(web, scr, sites=10)
    assert out["failures"] == 1 and not out["out"] and row(con, "https://gone.test/")["error"] == "no_offers", out
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    out = run_with(web, scr, sites=10)
    assert out["out"] == {"dead": 1} and row(con, "https://gone.test/")["error"] == "dead", out


def test_no_answer_from_a_whole_slice_stops_the_run_and_judges_nothing():
    sites = {f"n{i}.test": home(f"N{i}") for i in range(10)}
    con = fresh_db(sites)
    before = {u: row(con, u)["checked_at"] for u in (f"https://n{i}.test/" for i in range(10))}
    web, scr = Web({h: {"/": "conn"} for h in sites}), Screen({h: "dead" for h in sites})
    out = run_with(web, scr, sites=10)
    assert out["stopped"].startswith("no answer from 10 of 10") and not scr.calls, out
    assert out["deferred"] == {"no_answer": 10} and out["failures"] == 0, out
    assert {u: row(con, u)["checked_at"] for u in before} == before
    assert con.execute("SELECT COUNT(*) FROM rescreen_site").fetchone()[0] == 0, "nothing counted against the sites"


def test_every_third_rescreen_reads_the_whole_site():
    body = home("Steady Grill")
    con = fresh_db({"steady.test": body})
    con.execute("INSERT INTO rescreen_site (url, owner, cycles, deal_links) VALUES ('https://steady.test/', 'node/1', "
                "2, '[]')")
    con.commit()
    web, scr = Web({"steady.test": {"/": body}}), Screen({"steady.test": "n"})
    out = run_with(web, scr, sites=10)
    assert out["escalate_why"] == {"full_cycle": 1} and scr.calls, out
    assert web.pages()[0][2] is None, "a full cycle sends no validators"
    assert rs(con, "https://steady.test/")["cycles"] == 3


def test_slice_order_hosts_cities_recent_and_quota():
    sites = {f"s{i}.test": home(f"S{i}") for i in range(8)}
    ages = {"s0.test": 40, "s1.test": 39, "s2.test": 38, "s3.test": 37, "s4.test": 36, "s5.test": 35,
            "s6.test": 3, "s7.test": 20}
    con = fresh_db(sites, ages, cities=["NYC", "NYC", "NYC", "NYC", "SD", "SD", "SD", "SD"])
    picked, counts = rescreen.pick(con, 4, None)
    # (review of #75) all six are past their deadline: oldest first, whatever the city
    assert [p["url"] for p in picked] == [f"https://s{i}.test/" for i in range(4)], ("overdue: oldest first", picked)
    assert counts["eligible"] == 7, "a site screened 3 days ago is not rescreened"
    # none due yet: half from each city, oldest first
    for i, d in enumerate((25, 24, 23, 22, 21, 20.5)):
        con.execute("UPDATE page_watch SET checked_at=? WHERE url=?", (now_minus(d), f"https://s{i}.test/"))
    con.commit()
    picked, counts = rescreen.pick(con, 4, None)
    assert [p["url"] for p in picked] == ["https://s0.test/", "https://s1.test/", "https://s4.test/",
                                          "https://s5.test/"], ("half from each city, oldest first", picked)
    for i, d in enumerate((40, 39, 38, 37, 36, 35)):
        con.execute("UPDATE page_watch SET checked_at=? WHERE url=?", (now_minus(d), f"https://s{i}.test/"))
    con.commit()
    picked, _ = rescreen.pick(con, 7, None)
    assert [p["url"] for p in picked][-1] == "https://s7.test/" and len(picked) == 7
    # one host's many sites: at most HOST_PER_RUN a run
    # (2026-11-27) no hard site cap any more: an operator's number is taken as given
    assert rescreen.quota(con, 5) == 5 and rescreen.quota(con, 99999) == 99999
    os.environ["ATLAS_RESCREEN_DAYS"] = "30"
    try:
        n = rescreen.quota(con)
        assert n == 6, ("six sites are past their 30-day deadline: the catch-up takes them all", n)
    finally:
        os.environ.pop("ATLAS_RESCREEN_DAYS")


def test_many_sites_on_one_host_are_spread_over_runs():
    con = fresh_db({"group.test": home("Group")})
    for i in range(2, 8):
        vid = f"node/{i}"
        url = f"https://group.test/loc{i}"
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?, ?, ?, 'bar', 40.7, -73.95, ?, ?, 'osm')", (vid, vid, vid, store.cell_of(40.7, -73.95), url))
        watch.save(con, url, "venue", vid, "screened_none", {"checked_at": now_minus(31), "status": 200,
                                                             "page_hash": "x", "error": "no_offers"}, None)
    con.commit()
    picked, counts = rescreen.pick(con, 10, None)
    assert len(picked) == rescreen.HOST_PER_RUN and counts["same_host_later"] == 7 - rescreen.HOST_PER_RUN, counts


def test_request_cap_stops_and_the_next_run_resumes():
    sites = {f"c{i}.test": home(f"C{i}") for i in range(6)}
    con = fresh_db(sites, {f"c{i}.test": 40 - i for i in range(6)})
    web, scr = Web({h: {"/": b} for h, b in sites.items()}), Screen({})
    real = rescreen.SLICE
    rescreen.SLICE = 2
    try:
        out = run_with(web, scr, sites=6, max_requests=12)
        assert out["stopped"] == "request cap" and out["screened"] == 2, out
        assert len(web.log) <= 12
        left = [u for u in (f"https://c{i}.test/" for i in range(6)) if row(con, u)["checked_at"] < now_minus(20)]
        assert left == [f"https://c{i}.test/" for i in range(2, 6)], ("the oldest unread stay first in line", left)
        out = run_with(web, scr, sites=6, max_requests=100)
        assert out["screened"] == 4 and out["picked"] == 4, out
    finally:
        rescreen.SLICE = real


def test_spend_and_extract_limits_defer_escalations():
    con = fresh_db({"a.test": home("A"), "b.test": home("B")})
    web = Web({"a.test": {"/": home("A", OFFER)}, "b.test": {"/": home("B", OFFER)}})
    scr = Screen({"a.test": "d", "b.test": "d"})
    out = run_with(web, scr, sites=10, extract=False)
    assert out["deferred"] == {"no_extract": 2} and not scr.calls, out
    assert row(con, "https://a.test/")["error"] == "no_offers" and rs(con, "https://a.test/")["last_result"] == \
        "deferred:no_extract"
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    out = run_with(web, scr, sites=10, usd=0.0)
    assert out["deferred"].get("usd") == 2 and not scr.calls, out


def test_dry_run_writes_nothing_and_fetches_nothing():
    con = fresh_db({"dry.test": home("Dry")})
    web, scr = Web({"dry.test": {"/": home("Dry")}}), Screen({})
    before = row(con, "https://dry.test/")
    out = run_with(web, scr, dry_run=True, sites=5)
    assert out["dry_run"] and out["picked"] == 1 and not web.log and not scr.calls, out
    assert row(con, "https://dry.test/") == before and con.execute("SELECT COUNT(*) FROM rescreen_site").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k='rescreen:last'").fetchone()[0] == 0


def test_status_line_and_coverage_read_the_new_screen():
    body = home("Cov Bar")
    con = fresh_db({"cov.test": body, "old.test": home("Old")}, {"cov.test": 31, "old.test": 40})
    s = rescreen.status(con)
    assert s["due"] == 2 and s["overdue"] == 1 and s["on"] is False, s
    run_with(Web({"cov.test": {"/": body}, "old.test": {"/": 403}}), Screen({}), sites=10)
    s = refresh.status(con)
    line = refresh.status_text(s)
    assert "rescreen of no-offer sites (off" in line and "screened in the last 26 h 1" in line, line
    assert s["rescreen"]["due"] == 0 and s["rescreen"]["last_run"]["out"] == {"refused": 1}, s["rescreen"]
    from dealfinder.atlas import search
    search._READS["until"] = 0.0
    idx = search._read_index()
    assert idx["hosts"].get("cov.test") == row(con, "https://cov.test/")["checked_at"], idx["hosts"]
    assert "old.test" not in idx["hosts"], "a refused site is not a read"


def test_the_refresh_runs_it_only_when_switched_on():
    fresh_db({"sw.test": home("Switch")})
    calls = []
    real = rescreen.run
    rescreen.run = lambda con=None, **kw: calls.append(kw) or {"picked": 0}
    try:
        out = refresh.run(extract=False, identity_cap=0)
        assert not calls and "rescreen" not in out, out.keys()
        os.environ["ATLAS_RESCREEN"] = "1"
        out = refresh.run(extract=False, identity_cap=0)
        assert len(calls) == 1 and out["rescreen"] == {"picked": 0} and callable(calls[0].get("skip")), out.get("rescreen")
        assert calls[0].get("extract") is False, "a --no-extract refresh runs pre-checks only"
        last = json.loads(store.connect().execute("SELECT v FROM meta WHERE k='refresh:last'").fetchone()[0])
        assert last["rescreen"] == {"picked": 0}
    finally:
        rescreen.run = real
        os.environ.pop("ATLAS_RESCREEN", None)


def test_jobs_rescreen_dry_run_command():
    fresh_db({"cmd.test": home("Cmd")})
    import contextlib
    import io
    from dealfinder.atlas import jobs
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = jobs.main(["rescreen", "--dry-run", "--sites", "3"])
    out = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert rc == 0 and out["dry_run"] and out["picked"] == 1 and out["settings"]["sites_this_run"] == 3, out


# ------------------------------------------------------------------------------- review of #75: the fetching rules
def _net(key="10.9.8.0/24"):
    """lf._net_key answering one shared network for every host (DNS is blocked here, so none would resolve)."""
    async def k(host):
        return key
    return k


def test_review75_redirect_to_a_resting_host_is_never_asked_and_the_site_stays():
    con = fresh_db({"fwd.test": home("Fwd Bar")})
    old = row(con, "https://fwd.test/")["checked_at"]
    lf.rest("https://rested.test/", 403, "HTTP 403")
    web = Web({"fwd.test": {"/": (301, "https://rested.test/")}, "rested.test": {"/": home("Rested")}})
    out = run_with(web, Screen({}), sites=10)
    assert not [x for x in web.log if x[0] == "rested.test"], ("a resting host is never asked, even by a redirect",
                                                               web.log)
    assert out["skipped_resting"] == 1 and not out["out"] and out["screened"] == 0, out
    r = row(con, "https://fwd.test/")
    assert r["error"] == "no_offers" and r["checked_at"] == old, "this site did not refuse: still in the pool, unscreened"


def test_review75_do_not_ask_hosts_and_their_site_mates_are_never_asked():
    con = fresh_db({"dna.test": home("Dna"), "mate.test": home("Mate")})
    lf.ladder_put({"dna.test": {"level": 3, "at": time.time(), "until": lf.FOREVER, "status": 403, "why": "HTTP 403",
                                "n": 3, "first": time.time(), "kind": "refusal", "cleared": None, "by": "test"}})
    # a second pool site on the do-not-ask host, and a site whose home page forwards there
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/9', 'Dna2', 'dna2', 'bar', 40.7, -73.95, ?, 'https://dna.test/two', 'osm')",
                (store.cell_of(40.7, -73.95),))
    watch.save(con, "https://dna.test/two", "venue", "node/9", "screened_none",
               {"checked_at": now_minus(31), "status": 200, "page_hash": "x", "error": "no_offers"}, None)
    con.commit()
    web = Web({"dna.test": {"/": home("Dna"), "/two": home("Dna2")}, "mate.test": {"/": (302, "https://dna.test/x")}})
    out = run_with(web, Screen({}), sites=10)
    assert not [x for x in web.log if x[0] == "dna.test"], web.log
    assert out["skipped_resting"] == 3 and out["screened"] == 0, out
    assert rescreen.pool_count(con) == 3, "none of them leaves the pool or counts as screened"


def test_review75_robots_is_read_on_every_hop_and_every_request_says_who_we_are():
    con = fresh_db({"hop.test": home("Hop")})
    web = Web({"hop.test": {"/": (301, "https://other.test/menu")}, "other.test": {"/menu": home("Hop", OFFER)}},
              robots={"other.test": "User-agent: dealfinder-live\nDisallow: /menu\n"})  # (for us)
    out = run_with(web, Screen({}), sites=10)
    asked = [(h, p) for h, p, _e, _u in web.log]
    assert ("hop.test", "/robots.txt") in asked and ("other.test", "/robots.txt") in asked, asked
    assert ("other.test", "/menu") not in asked, "a page robots.txt disallows is never asked, after a redirect too"
    assert out["out"] == {"robots": 1}, out
    assert {x[3] for x in web.log} == {lf.UA} and "dealfinder" in lf.UA, "the honest User-Agent on every request"


def test_review75_a_403_rests_the_host_once_and_no_page_of_it_is_asked_again_in_the_run():
    con = fresh_db({"no.test": home("No")})
    for i in (2, 3):
        vid, url = f"node/{i + 10}", f"https://no.test/loc{i}"
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?, ?, ?, 'bar', 40.7, -73.95, ?, ?, 'osm')", (vid, vid, vid, store.cell_of(40.7, -73.95), url))
        watch.save(con, url, "venue", vid, "screened_none", {"checked_at": now_minus(40), "status": 200,
                                                             "page_hash": "x", "error": "no_offers"}, None)
    con.commit()
    web = Web({"no.test": {"/": 403, "/loc2": 403, "/loc3": 403}})
    out = run_with(web, Screen({}), sites=10)
    pages = [x for x in web.log if x[1] != "/robots.txt"]
    assert len(pages) == 1, ("one refusal, then the host's other pages are answered from the rest", web.log)
    st = lf.ladder_get("no.test")
    assert st and st["level"] == 1 and 71 * 3600 < st["until"] - time.time() <= 72 * 3600 + 5, st
    # the refused site left the pool; the two never asked stay in it unscreened (skipped, resting)
    assert out["out"] == {"refused": 1} and out["skipped_resting"] == 2 and out["screened"] == 0, out
    assert row(con, f"https://no.test{pages[0][1]}")["error"] == "refused"
    # the ladder's DB copy is written by the run (a lost rest file does not forget it)
    assert con.execute("SELECT v FROM meta WHERE k='ladder:no.test'").fetchone(), "ladder copied to the DB"
    # a later run and onboarding's own pending list leave the host alone while it rests
    skip = watch.rest_skip(con)
    assert skip("https://no.test/loc2") and skip("https://no.test/")
    from dealfinder.atlas import screen
    todo, why = screen._pending(con, [{"venue_id": f"node/{i}"} for i in (1, 12, 13)], {}, skip)
    assert not todo, ("onboarding does not read the host again while it rests", why)


def test_review75_a_304_never_screens_a_site_never_read():
    body = home("Never Read")
    con = fresh_db({"nr.test": body})
    tag = '"' + watch.page_hash(watch.normalise(body)) + '"'
    con.execute("UPDATE page_watch SET page_hash=NULL, etag=? WHERE url='https://nr.test/'", (tag,))
    con.commit()
    web = Web({"nr.test": {"/": body}})
    out = run_with(web, Screen({"nr.test": "n"}), sites=10)
    assert web.pages()[0][2] == tag, "the request was conditional"
    assert out["unchanged"] == 0 and out["escalate_why"].get("read_failed") == 1, out


def test_review75_the_per_network_cap_is_shared_with_the_refresh():
    sites = {f"q{i}.test": home(f"Q{i}") for i in range(4)}
    con = fresh_db(sites)
    web = Web({h: {"/": b} for h, b in sites.items()})
    real = lf._net_key
    lf._net_key = _net()
    try:
        shared = {"10.9.8.0/24": 1498}          # what the refresh already sent to this network this run
        out = run_with(web, Screen({}), sites=10, net_count=shared, net_cap=1500)
        assert len(web.pages()) == 2 and shared["10.9.8.0/24"] == 1500, (web.pages(), shared)
        # (2026-12-07) the two sites with no room are not picked (net_later: untouched, still the oldest), not
        # pre-checked and deferred
        assert out["net_later"] == 2 and not out["deferred"].get("net_cap"), out
        # and on its own (a hand run) at most NET_CAP a network
        con2 = fresh_db(sites)
        web2 = Web({h: {"/": b} for h, b in sites.items()})
        cap = rescreen.NET_CAP
        rescreen.NET_CAP = 3
        try:
            run_with(web2, Screen({}), sites=10)
        finally:
            rescreen.NET_CAP = cap
        assert len(web2.pages()) == 3, web2.pages()
        del con2
    finally:
        lf._net_key = real


def test_review75_escalations_count_against_the_shared_network_cap():
    sites = {f"e{i}.test": home(f"E{i}") for i in range(3)}
    con = fresh_db(sites)
    web = Web({h: {"/": home(h, OFFER)} for h in sites})
    real_key = lf._net_key
    lf._net_key = _net()
    lf._NET_OF.update({h: (time.time(), "10.9.8.0/24") for h in sites})
    try:
        shared = {"10.9.8.0/24": 1500 - 3 - rescreen.EST_SWEEP + 1}     # room for the pre-checks, not the screens
        out = run_with(web, Screen({h: "n" for h in sites}), sites=10, net_count=shared, net_cap=1500)
        assert out["deferred"].get("net_cap") == 3 and out["escalated"] == 0, out
    finally:
        lf._net_key = real_key
        for h in sites:
            lf._NET_OF.pop(h, None)


def test_review75_a_quiet_network_stops_the_run_before_any_screen():
    real = rescreen.SLICE
    rescreen.SLICE = 10
    sites = {f"o{i}.test": home(f"O{i}") for i in range(10)}
    sites.update({f"m{i}.test": home(f"M{i}") for i in range(10)})
    ages = {h: 40 if h.startswith("o") else 35 for h in sites}       # the offer sites' slice first
    con = fresh_db(sites, ages)
    web = Web({**{h: {"/": home(h, OFFER)} for h in sites if h.startswith("o")},
               **{h: {"/": "conn"} for h in sites if h.startswith("m")}})
    scr = Screen({h: "dead" for h in sites})
    try:
        out = run_with(web, scr, sites=20)
    finally:
        rescreen.SLICE = real
    assert out["stopped"].startswith("no answer") and not scr.calls, ("no screen on a quiet network", out)
    assert out["deferred"] == {"no_answer": 20} and out["failures"] == 0, out
    assert con.execute("SELECT COUNT(*) FROM rescreen_site").fetchone()[0] == 0


def test_review75_a_city_clump_coming_due_is_not_displaced_by_other_cities():
    # NYC: six sites whose 30-day deadline falls before the next run; SD: six eligible sites not due for weeks
    sites = {f"c{i}.test": home(f"C{i}") for i in range(12)}
    ages = {f"c{i}.test": 29.5 for i in range(6)} | {f"c{i}.test": 10 + i for i in range(6, 12)}
    con = fresh_db(sites, ages, cities=["NYC"] * 6 + ["SD"] * 6)
    picked, counts = rescreen.pick(con, 6, None)
    assert {p["city"] for p in picked} == {"New York, NY"} and counts["due_now"] == 6, (picked, counts)


class FanOut(Screen):
    """A screen that sends `per` requests for each site it reads (counted in the Web's log), as a deep read does."""

    def __init__(self, codes, web, per):
        super().__init__(codes)
        self.web, self.per = web, per

    def __call__(self, venue_ids, *a, **k):
        res = super().__call__(venue_ids, *a, **k)
        for c in self.calls[-res["sites"]:] if res["sites"] else []:
            self.web.log += [(c["url"], "/deep", None, lf.UA)] * self.per
        return res


def test_review75_the_request_cap_bounds_a_run_whose_escalations_fan_out():
    sites = {f"f{i}.test": home(f"F{i}") for i in range(60)}
    con = fresh_db(sites)
    web = Web({h: {"/": home(h, OFFER)} for h in sites})
    scr = FanOut({h: "n" for h in sites}, web, 25)      # a deep read at its page budget
    out = run_with(web, scr, sites=60, max_requests=500)
    assert len(web.log) <= 500, (len(web.log), out)
    assert out["stopped"] == "request cap" and out["deferred"].get("request cap"), out
    left = con.execute("SELECT COUNT(*) FROM rescreen_site WHERE last_result='deferred:request cap'").fetchone()[0]
    assert left == out["deferred"]["request cap"] and left + out["escalated"] <= 60, (left, out)


def test_review75_a_held_site_whose_weekly_check_fails_keeps_its_last_read():
    con = fresh_db({"held.test": home("Held")})
    url = "https://held.test/"
    read_at = now_minus(9)
    con.execute("UPDATE page_watch SET error='no_offer_stored', checked_at=?, next_due=? WHERE url=?",
                (read_at, (datetime.fromisoformat(read_at) + timedelta(hours=refresh.HELD_HOLD_H)).isoformat(
                    timespec="seconds"), url))
    con.commit()
    assert [t["url"] for t in refresh.targets(con) if t["held"]] == [url]
    real_client = lf.client
    web = Web({"held.test": {"/": 503}})
    lf.client = lambda limits=None, **k: lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(web.handler),
                                                             **{x: v for x, v in k.items() if x != "limits"})
    try:
        refresh.run(extract=False, identity_cap=0)
        r = row(con, url)
        assert web.pages(), "the weekly check was sent"
        assert r["checked_at"] == read_at and r["error"] == "no_offer_stored", ("a failed check is not a read", r)
        assert not [t for t in refresh.targets(con) if t["held"]], "a failed check still waits a week, not a day"
        from dealfinder.atlas import search
        search._READS["until"] = 0.0
        assert search._read_index()["hosts"].get("held.test") == read_at
        # a check that reads the page moves it
        con.execute("UPDATE page_watch SET next_due=? WHERE url=?", (now_minus(-30 + 8), url))
        con.commit()
        web.sites["held.test"]["/"] = home("Held")
        refresh.run(extract=False, identity_cap=0)
        assert row(con, url)["checked_at"] > read_at
    finally:
        lf.client = real_client


def test_a_model_failure_defers_the_site_and_the_usage_limit_stops_the_run():
    """(2026-12-06, board #208/#209) An escalated site whose pages the model did not read (here the subscription's
    usage limit) keeps its no_offers row as it was: no verdict, no failure counted (two failures end a site as
    'failed'), deferred to a later run. The usage limit stops the run: the next chunk is deferred, not screened."""
    from dealfinder import llm

    class Limited(Screen):
        def __call__(self, venue_ids, key, today, now, label, centre, sites_out=None, **kw):
            mine: list = []
            res = super().__call__(venue_ids, key, today, now, label, centre, sites_out=mine, **kw)
            llm._note_usage("You've hit your weekly limit · resets 9am")
            for s in mine:       # offer words read, sent to the model, which never answered: 'd' with no row
                s.update(code="d", model_error="LLMError: usage_limit: You've hit your weekly limit · resets 9am")
                sites_out.append(s)
            return res

    llm.reset_usage_limit()
    con = fresh_db({"one.test": home("One Tap"), "two.test": home("Two Tap")}, cities=["NYC", "SD"])
    before = {u: row(con, u) for u in ("https://one.test/", "https://two.test/")}
    web = Web({"one.test": {"/": home("One Tap", OFFER)}, "two.test": {"/": home("Two Tap", OFFER)}})
    scr = Limited({})
    try:
        out = run_with(web, scr, sites=10, usd=1.0)
    finally:
        llm.reset_usage_limit()
    assert len(scr.calls) == 1, "the usage limit stopped the run after the first chunk"
    assert out["deferred"].get("model_error") == 1 and out["deferred"].get("usage_limit") == 1, out
    assert out["stopped"] == "usage_limit" and not out["verdicts"] and out["failures"] == 0, out
    for u, b in before.items():
        r = row(con, u)
        assert r["error"] == "no_offers" and r["checked_at"] == b["checked_at"], (u, r)
        assert (rs(con, u) or {}).get("fails", 0) == 0, rs(con, u)
    assert screen_reason({"code": "d", "model_error": "x"}) is None


def screen_reason(s, stored=0):
    from dealfinder.atlas import screen
    return screen.reason_of(s, stored)


# ------------------------------------------------------------------ (2026-12-06, board #273) the outage guard per network
def _nets(keys):
    """lf._net_key answering keys[host] (DNS is blocked here), and noting it in lf._NET_OF as the real one does."""
    async def k(host):
        key = keys.get(host)
        lf._NET_OF[host] = (time.time(), key)
        return key
    return k


def _g(status=0, error=None, **kw):
    return {"status": status, "error": error, **kw}


def test_quiet_judges_per_network_not_per_site():
    real = dict(lf._NET_OF)
    try:
        got = {}
        for i in range(37):                         # one platform's two /24s, no answer from any of its sites
            h = f"sq{i}.test"
            lf._NET_OF[h] = (time.time(), "198.49.23.0/24" if i % 2 else "198.185.159.0/24")
            got[f"https://{h}/"] = _g(error="timeout")
        for i in range(3):
            h = f"ok{i}.test"
            lf._NET_OF[h] = (time.time(), f"10.0.{i}.0/24")
            got[f"https://{h}/"] = _g(200)
        q = rescreen.quiet(got)
        assert q["sent"] == 40 and q["mute"] == 37 and q["nets"] == 5 and q["mute_nets"] == 2, q
        assert not q["suspect"], "37 of 40 sites quiet on 2 of 5 networks is a platform, not our network"
        assert sorted(q["set_aside"]) == ["198.185.159.0/24", "198.49.23.0/24"], q
        # our own queue (a resting /24, its robots.txt never asked, a page that never got a slot) is not a silence
        own = {f"https://sq{i}.test/": _g(error=lf.NET_BUSY_WHY if i % 2 else "timeout", own_wait=not i % 2)
               for i in range(37)}
        own.update({u: g for u, g in got.items() if "ok" in u})
        q = rescreen.quiet(own)
        assert q["sent"] == 3 and q["mute"] == 0 and not q["suspect"] and not q["set_aside"], q
        # quiet on many networks at once: suspect (the canary decides)
        many = {}
        for i in range(10):
            lf._NET_OF[f"m{i}.test"] = (time.time(), f"10.1.{i}.0/24")
            many[f"https://m{i}.test/"] = _g(error="ConnectError")
        q = rescreen.quiet(many)
        assert q["suspect"] and len(q["quiet_hosts"]) == 10 and not q["set_aside"], q
        # robots.txt rules, refusals, skips: not silences
        q = rescreen.quiet({**many, **{f"https://r{i}.test/": _g(error="disallowed by robots.txt") for i in range(30)}})
        assert q["mute"] == 10 and q["sent"] == 40 and not q["suspect"], q
    finally:
        lf._NET_OF.clear()
        lf._NET_OF.update(real)


def test_a_quiet_shared_platform_is_set_aside_and_the_run_goes_on():
    real_slice, real_gap, real_key = rescreen.SLICE, watch.NET_GAP_S, lf._net_key
    quiet_hosts = [f"sq{i}.test" for i in range(18)]
    later_hosts = [f"sl{i}.test" for i in range(4)]
    ok_hosts = [f"ok{i}.test" for i in range(3)]
    sites = {h: home(h) for h in quiet_hosts + ok_hosts + later_hosts + ["ok9.test"]}
    ages = {h: 40 for h in quiet_hosts + ok_hosts} | {h: 35 for h in later_hosts + ["ok9.test"]}
    con = fresh_db(sites, ages)
    keys = {h: "198.49.23.0/24" for h in quiet_hosts + later_hosts}
    keys.update({h: f"10.0.{i}.0/24" for i, h in enumerate(ok_hosts + ["ok9.test"])})
    web = Web({**{h: {"/": "conn"} for h in quiet_hosts + later_hosts},
               **{h: {"/": sites[h]} for h in ok_hosts + ["ok9.test"]}})
    scr = Screen({h: "dead" for h in sites})
    rescreen.SLICE, watch.NET_GAP_S, lf._net_key = 21, 0.0, _nets(keys)
    try:
        out = run_with(web, scr, sites=40)
    finally:
        rescreen.SLICE, watch.NET_GAP_S, lf._net_key = real_slice, real_gap, real_key
        for h in keys:
            lf._NET_OF.pop(h, None)
    # the old guard stopped here: 18 of 21 sites gave no answer
    assert not out["stopped"], out
    assert out["set_aside_nets"] == ["198.49.23.0/24"], out
    assert out["deferred"].get("network_quiet") == 22 and out["failures"] == 0 and not scr.calls, out
    assert out["screened"] == 4, "the other networks' sites are screened as usual"
    assert not [x for x in web.pages() if x[0] in later_hosts], "a set-aside network is asked nothing more this run"
    for h in quiet_hosts + later_hosts:
        r = rs(con, f"https://{h}/")
        assert r["fails"] == 0 and r["cycles"] == 0 and r["last_result"] == "deferred:network_quiet", \
            ("tried, nothing counted against a quiet platform's sites", r)
        assert row(con, f"https://{h}/")["error"] == "no_offers"


def test_our_own_queue_never_reads_as_an_outage():
    # a /24 resting after a burst of 429s (livefetch._net_429) answers every page from our own queue: robots.txt not
    # read, or no slot before the budget. On 12-06 that stopped `jobs rescreen` ("no answer from 36 of 40")
    sites = {f"q{i}.test": home(f"Q{i}") for i in range(12)} | {"fine.test": home("Fine Bar")}
    con = fresh_db(sites)
    real_fetch = watch.fetch

    def fetch(items, **kw):
        got = real_fetch([it for it in items if "fine" in it["url"]], **kw)
        for it in items:
            if "fine" not in it["url"]:
                i = int(it["url"].split("//q")[1].split(".")[0])
                got[it["url"]] = {"status": 0, "text": "", "error": lf.NET_BUSY_WHY if i % 2 else "timeout",
                                  "refused": False, "own_wait": not i % 2}
        return got
    watch.fetch = fetch
    try:
        out = run_with(Web({"fine.test": {"/": sites["fine.test"]}}), Screen({}), sites=20)
    finally:
        watch.fetch = real_fetch
    assert not out["stopped"] and out["deferred"] == {"shared network busy": 12}, out
    assert out["screened"] == 1 and out["failures"] == 0, out
    assert all(rs(con, f"https://q{i}.test/") is None for i in range(12))


def test_a_quiet_slice_with_the_canary_through_is_deferred_not_judged():
    sites = {f"n{i}.test": home(f"N{i}") for i in range(10)}
    con = fresh_db(sites)
    before = {u: row(con, u)["checked_at"] for u in (f"https://n{i}.test/" for i in range(10))}
    web, scr = Web({h: {"/": "conn"} for h in sites}), Screen({h: "dead" for h in sites})
    tried = []
    real = rescreen.canary
    rescreen.canary = lambda hosts: tried.append(list(hosts)) or True
    try:
        out = run_with(web, scr, sites=10)
    finally:
        rescreen.canary = real
    assert len(tried) == 1 and len(tried[0]) == rescreen.CANARY_HOSTS, tried
    assert not out["stopped"] and out["canary_reached"] == 1, out
    assert out["deferred"] == {"quiet_slice": 10} and out["failures"] == 0 and not scr.calls, out
    assert {u: row(con, u)["checked_at"] for u in before} == before
    assert con.execute("SELECT COUNT(*) FROM rescreen_site WHERE fails=0 AND last_result='deferred:quiet_slice'"
                       ).fetchone()[0] == 10, "tried, no failure counted"
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    # and with the canary unreached too, the run stops as before (our network is out)
    rescreen.canary = lambda hosts: False
    try:
        out = run_with(web, scr, sites=10)
    finally:
        rescreen.canary = real
    assert out["stopped"].startswith("no answer from 10 of 10 sites on 10 of 10 networks"), out
    assert rescreen.canary([]) is False, "no host to try: the silence stands"


def test_watch_fetch_passes_on_a_wait_in_our_own_queue():
    from dealfinder.atlas import verify
    real = verify._get

    async def get(client, lf_, u, deadline, **kw):
        out = verify._P(u, error="timeout")
        out.own_wait = "slot" in u
        return out
    verify._get = get
    try:
        got = run_fetch([{"url": "https://slot.test/"}, {"url": "https://slow.test/"}])
    finally:
        verify._get = real
    assert got["https://slot.test/"]["own_wait"] is True and got["https://slow.test/"]["own_wait"] is False, got
    assert rescreen.assess({"url": "https://slot.test/"}, None, got["https://slot.test/"], False)["kind"] == "deferred"


def run_fetch(items):
    real_client = lf.client

    def client(limits=None, **k):
        k.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(lambda r: lf.httpx.Response(404)), **k)
    lf.client = client
    try:
        return watch.fetch(items)
    finally:
        lf.client = real_client


def test_review_a_quiet_slice_on_two_networks_is_deferred_whole():
    # 38 sites of one /24 and 2 of another, all silent: not our network (2 networks), and no site of the small one
    # may be judged on that slice either (the review's repro)
    real_key, real_gap = lf._net_key, watch.NET_GAP_S
    hosts = [f"a{i}.test" for i in range(12)] + ["b0.test", "b1.test"]
    sites = {h: home(h) for h in hosts}
    con = fresh_db(sites)
    keys = {h: ("198.185.159.0/24" if h.startswith("a") else "1.2.3.0/24") for h in hosts}
    web, scr = Web({h: {"/": "conn"} for h in hosts}), Screen({h: "dead" for h in hosts})
    lf._net_key, watch.NET_GAP_S = _nets(keys), 0.0
    try:
        out = run_with(web, scr, sites=20)
    finally:
        lf._net_key, watch.NET_GAP_S = real_key, real_gap
        for h in hosts:
            lf._NET_OF.pop(h, None)
    assert not out["stopped"] and out["failures"] == 0 and not scr.calls, out
    assert out["deferred"] == {"network_quiet": 12, "quiet_slice": 2}, out
    # a robots.txt 429 / 5xx is an answer, not silence
    assert not rescreen._mute({"status": 0, "error": "robots.txt HTTP 429"})
    assert not rescreen._mute({"status": 0, "error": "too many redirects"})
    assert rescreen._mute({"status": 0, "error": "ConnectError"})




# ------------------------------------------------------------------------- `jobs rescreen --reread` (2026-12-06)
def _watched_db():
    """Three read sites: off.test is watched (its home page and /happy-hour, as the refresh keeps an `offers` site),
    held.test was screened `no_offer_stored` 40 days ago, none.test `no_offers` (the rescreen's own pool)."""
    con = fresh_db({"off.test": home("Off"), "held.test": home("Held"), "none.test": home("None")},
                   ages={"held.test": 40, "none.test": 40})
    h = watch.page_hash(watch.normalise(home("Off")))
    for u, par in (("https://off.test/", None), ("https://off.test/happy-hour", "https://off.test/")):
        watch.save(con, u, "venue", "node/1", "unchanged_hash",
                   {"checked_at": now_minus(0.5), "status": 200, "page_hash": h, "chars": 900, "etag": '"e1"',
                    "norm_v": watch.NORM_V, "offers_stated": 2, "offers_found": 2}, None)
        if par:
            con.execute("INSERT INTO watch_subpage (url, site, parent, owner, enrolled_at) VALUES (?,?,?,?,?)",
                        (u, "off.test", par, "node/1", now_minus(9)))
    con.execute("UPDATE page_watch SET error='no_offer_stored' WHERE url='https://held.test/'")
    con.commit()
    return con


class Reread(Screen):
    """Screen, with the pages a real read reports (rows per page, the venue each page was read for)."""

    def __init__(self, codes, pages=None):
        super().__init__(codes)
        self.pages_of = pages or {}

    def __call__(self, venue_ids, key, today, now, label, centre, **kw):
        out: list = kw["sites_out"]
        self.known = {k: set(v) for k, v in discover._KNOWN_PAGES.items()}
        res = super().__call__(venue_ids, key, today, now, label, centre, **kw)
        for s in out:
            host = s["url"].split("://")[1].split("/")[0]
            if host in self.pages_of:
                s["pages"] = [{"url": u, "venue_id": vid, "stated": 1, "covered": 1, "rows_final": n}
                              for u, vid, n in self.pages_of[host]]
                s["pages_seen"] += [(u, "h-" + u, 500, []) for u, _v, _n in self.pages_of[host]]
        return res


def reread_with(scr, **kw):
    real = discover.read_venue_sites
    discover.read_venue_sites = scr
    try:
        return rescreen.reread(store.connect(), **kw)
    finally:
        discover.read_venue_sites = real


def test_reread_picks_watched_sites_least_recently_read_first():
    con = _watched_db()
    c = rescreen.read_candidates(con)
    # a deal page of a watched site is not a site; the no-offer pool is the rescreen's own; a held site is not taken
    assert [(x["url"], x["keep"]) for x in c] == [("https://off.test/", True)], c
    rescreen._note(con, "https://off.test/", "node/1", now_minus(3), "reread:gained", screened=True)
    con.commit()
    assert rescreen.read_candidates(con) == [], "read in full 3 days ago: its turn comes after `days`"
    assert [x["url"] for x in rescreen.read_candidates(con, days=2)] == ["https://off.test/"]
    assert [x["url"] for x in rescreen.read_candidates(con, urls=["https://off.test", "https://held.test/"])] == \
        ["https://off.test/"], "a measurement's list: whatever its age, still watched sites only"
    rescreen._note(con, "https://off.test/", "node/1", now_minus(0.1), "reread:read failed")
    con.commit()
    assert rescreen.read_candidates(con, days=2) == [], "tried in the last RETRY_GAP_H"
    con = _watched_db()
    before = con.execute("SELECT COUNT(*), MAX(checked_at) FROM page_watch").fetchone()[:]
    out = rescreen.reread(con, sites=5, dry_run=True)
    assert out["dry_run"] and out["picked"] == 1 and out["eligible"] == 1, out
    assert con.execute("SELECT COUNT(*), MAX(checked_at) FROM page_watch").fetchone()[:] == before
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k='rescreen:reread:last'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM rescreen_site").fetchone()[0] == 0


def test_reread_of_a_named_list_keeps_its_order_and_takes_the_first_n():
    """(2026-12-22) `--urls-file`: the sites most likely to hold a missed deal are read first, however recently each
    was read, and --sites takes that many from the top."""
    con = _watched_db()
    con.execute("UPDATE page_watch SET error='no_offer_stored' WHERE url='https://none.test/'")
    con.commit()
    kw = dict(screened=("no_offer_stored",), urls=["https://none.test", "https://off.test/", "https://held.test/"])
    scr = Reread({"off.test": "n", "held.test": "n", "none.test": "n"})
    assert rescreen.reread(con, dry_run=True, **kw)["picked"] == 3
    assert reread_with(scr, sites=1, **kw)["picked"] == 1
    assert [r[0] for r in con.execute("SELECT url FROM rescreen_site")] == ["https://none.test/"]


def test_reread_of_a_watched_site_only_adds_rows_and_pages():
    con = _watched_db()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/9', 'Off - Uptown', 'off', 'bar', 40.71, -73.95, ?, 'http://www.off.test', 'osm')",
                (store.cell_of(40.71, -73.95),))
    con.commit()
    home0, hh0 = row(con, "https://off.test/"), row(con, "https://off.test/happy-hour")
    scr = Reread({"off.test": "d", "held.test": "n"},
                 {"off.test": [("https://off.test/happy-hour", "node/1", 2), ("https://off.test/uptown", "node/9", 1),
                               ("https://off.test/menu", "node/1", 0)]})
    out = reread_with(scr, sites=1)
    assert out["picked"] == 1 and out["kept"] == {"gained": 1, "pages_enrolled": 1} and not out["verdicts"], out
    # the pages the refresh already reads are named to the screen (fetched for their links, not extracted again)
    assert scr.known == {"off.test": {"off.test", "off.test/happy-hour"}} and not discover._KNOWN_PAGES, scr.known
    assert scr.calls[0]["deep"] and set(scr.calls[0]["venue_ids"]) == {"node/1", "node/9"}, scr.calls
    # the pages the refresh already watches are as they were: validators, hash, last check, outcome
    assert row(con, "https://off.test/") == home0 and row(con, "https://off.test/happy-hour") == hh0
    new = row(con, "https://off.test/uptown")
    assert new["outcome"] == "new" and new["owner"] == "node/9", "the page that stated an offer, for its own branch"
    assert con.execute("SELECT 1 FROM page_watch WHERE url='https://off.test/menu'").fetchone() is None, "no row, no watch"
    r = rs(con, "https://off.test/")
    assert r["screened_at"] and r["last_result"] == "reread:gained" and not r["fails"], r
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='rescreen:reread:last'").fetchone()[0])["n_stored"] == 1
    assert reread_with(scr, sites=1)["picked"] == 0, "read in full: its turn comes after `days`"


def test_reread_takes_screened_sites_only_when_named_and_only_older_than_before():
    """(2026-12-09, recall-gaps) --reread-screened: a site the screen read and stored nothing from is re-read only when
    its verdict is named; --read-before keeps the sites last read in full before the reader changed."""
    con = _watched_db()
    assert [x["url"] for x in rescreen.read_candidates(con)] == ["https://off.test/"], "default unchanged"
    got = {x["url"]: (x["outcome"], x["error"]) for x in rescreen.read_candidates(con, screened=("no_offer_stored",))}
    assert got == {"https://off.test/": ("unchanged_hash", None),
                   "https://held.test/": ("screened_none", "no_offer_stored")}, got
    got = [x["url"] for x in rescreen.read_candidates(con, screened=rescreen.SCREENED_REREAD)]
    assert set(got) == {"https://off.test/", "https://held.test/", "https://none.test/"}, got
    # held.test and none.test were screened 40 days ago; off.test's checked_at (12 h ago) is the refresh's daily read
    # of its offer pages, not a full read: a reader change 10 days ago takes all three, until each is read in full
    cut = now_minus(10)
    got = [x["url"] for x in rescreen.read_candidates(con, screened=rescreen.SCREENED_REREAD, before=cut)]
    assert set(got) == {"https://off.test/", "https://held.test/", "https://none.test/"}, got
    rescreen._note(con, "https://off.test/", "node/1", now_minus(3), "reread:nothing new", screened=True)
    rescreen._note(con, "https://none.test/", "node/3", now_minus(5), "sweep:no_offers", screened=True)
    con.commit()
    got = [x["url"] for x in rescreen.read_candidates(con, screened=rescreen.SCREENED_REREAD, before=cut, days=1)]
    assert got == ["https://held.test/"], got
    try:
        rescreen.read_candidates(con, screened=("refused",))
        raise AssertionError("a refused site is never re-read")
    except ValueError:
        pass
    out = rescreen.reread(con, sites=5, dry_run=True, screened=("no_offer_stored",))
    assert out["picked"] == 1 and out["screened_verdicts"] == ["no_offer_stored"], out   # off.test read 3 days ago


def test_reread_of_a_screened_site_only_adds_and_writes_no_verdict():
    con = _watched_db()
    held0 = row(con, "https://held.test/")
    scr = Reread({"off.test": "n", "held.test": "d"}, {"held.test": [("https://held.test/specials", "node/2", 1)]})
    rescreen._note(con, "https://off.test/", "node/1", now_minus(3), "reread:nothing new", screened=True)
    con.commit()
    out = reread_with(scr, sites=5, screened=("no_offer_stored",), before=now_minus(10), days=1)
    assert out["picked"] == 1 and out["kept"] == {"gained": 1, "pages_enrolled": 1} and not out["verdicts"], out
    assert row(con, "https://held.test/") == held0, "its screen verdict stays as it was"
    new = row(con, "https://held.test/specials")
    assert new["outcome"] == "new" and new["owner"] == "node/2", new


def test_review224_reread_converges_and_validates_read_before():
    """(review of #224) an unreadable / dead read is a full read (out of --read-before's pool); a failed read counts
    a failure and MAX_FAILS ends it; a bad --read-before is refused."""
    con = _watched_db()
    cut = now_minus(10)
    p = {"url": "https://held.test/", "owner": "node/2"}
    res = {"escalated": 1, "kept": {}}
    rescreen._kept(con, p, {"url": "https://held.test/", "venue_ids": ["node/2"], "code": "u", "error": ""}, {},
                   now_minus(0.01), res)
    con.commit()
    got = [x["url"] for x in rescreen.read_candidates(con, screened=("no_offer_stored",), before=cut, days=1)]
    assert "https://held.test/" not in got, "an unreadable verdict is a full read"
    con = _watched_db()
    for _ in range(rescreen.MAX_FAILS):
        rescreen._kept(con, p, {"url": "https://held.test/", "venue_ids": ["node/2"], "code": "f",
                                "error": "sweep time ran out"}, {}, now_minus(1), {"escalated": 1, "kept": {}})
    con.commit()
    got = [x["url"] for x in rescreen.read_candidates(con, screened=("no_offer_stored",), before=cut, days=1)]
    assert "https://held.test/" not in got, "MAX_FAILS failed reads end it on this pass"
    con = _watched_db()
    rescreen._kept(con, p, {"url": "https://held.test/", "venue_ids": ["node/2"], "code": "d",
                            "model_error": "usage limit"}, {}, now_minus(1), {"escalated": 1, "kept": {}})
    con.commit()
    r = rs(con, "https://held.test/")
    assert not r["screened_at"] and not r["fails"] and "#" not in r["last_result"], "a model failure is never a verdict nor a failure"
    try:
        rescreen.read_candidates(con, before="last tuesday")
        raise AssertionError("a non-ISO --read-before is refused")
    except ValueError:
        pass


def test_review224_plain_menu_prices_from_the_reread_are_held():
    """(review of #224) the blind read's wrong rows: plain menu prices of $5 or more with no saving or offer words."""
    pp = rescreen.plain_price
    assert pp({"title": "$6.35 cream cheese bagel on Saturdays", "price": 6.35}, ["cream cheese bagel 6.35"])
    assert pp({"title": "Avocado toast combo $14.99", "price": 14.99}, ["avocado toast combo $14.99"])
    assert pp({"title": "Breakfast special: chorizo burrito $8.25", "price": 8.25}, ["breakfast specials chorizo burrito $8.25"])
    for t, price, q in (("Tuesday happy hour: $6 drafts", 6.0, "happy hour $6 drafts"),
                        ("$8 margarita night, Wednesdays", 8.0, "margarita night $8"),
                        ("$3 hand rolls", 3.0, "hand rolls $3"),
                        ("Free fries with any $15 order", 15.0, "free fries over $15"),
                        ("Burger $12 (reg. $16)", 12.0, "burger $12 reg. $16"),
                        ("Taco Tuesday $10 platter", 10.0, "taco tuesday platter $10")):
        assert not pp({"title": t, "price": price}, [q]), t
    assert not pp({"title": "$5 mimosas, 11:30am-3pm", "price": 5.0, "start_time": "11:30", "end_time": "15:00"}, ["$5 mimosas"])
    assert not pp({"title": "Sat & Sun: $9 22oz Miller Lites and $11 Bloody Marys", "price": 9.0, "days": "[5, 6]"},
                  ["available on saturday & sunday only $9 22oz miller lites $11 bloody marys"])
    assert pp({"title": "Weekend menudo $12.95", "price": 12.95, "days": "[5, 6]"}, ["menudo (weekends) 12.95"])
    con = _watched_db()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, trust, status, first_seen) VALUES "
                "('d-plain', 'venue', 'node/2', 'Caesar salad \u0024 7.50', '[{\"name\": \"caesar salad\", \"price\": 7.5}]', "
                "'page', 'active', ?), ('d-old', 'venue', 'node/2', 'Pasta $14', '[{\"name\": \"pasta\", \"price\": 14}]', "
                "'page', 'active', '2026-01-01T00:00:00+00:00')", (now_minus(0),))
    con.commit()
    assert rescreen.hold_plain_prices(con, ["d-plain", "d-old"], now_minus(0.01)) == 1, "only rows this run created"
    from dealfinder.atlas import not_deal
    assert set(not_deal.holds(con, ["d-plain", "d-old"])) == {"d-plain"}, "held at serve time though no class fits"
    not_deal.mark_at_write(con, "d-plain", dict(con.execute("SELECT * FROM deals WHERE deal_id='d-plain'").fetchone()), {}, [])
    assert set(not_deal.holds(con, ["d-plain"])) == {"d-plain"}, "a later write does not lift the re-read's mark"


def test_reread_names_every_watched_page_of_the_site_to_the_screen():
    """(review 2) The pages held under a site mate count too, however its website is written (www., http, no slash)."""
    con = _watched_db()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/8', 'Off Two', 'off two', 'bar', 40.71, -73.95, ?, 'http://www.off.test', 'osm')",
                (store.cell_of(40.71, -73.95),))
    watch.save(con, "https://off.test/two", "venue", "node/8", "unchanged_hash",
               {"checked_at": now_minus(0.5), "status": 200, "page_hash": "h2", "chars": 900, "norm_v": watch.NORM_V}, None)
    con.commit()
    scr = Reread({"off.test": "n"})
    reread_with(scr, sites=1)
    assert scr.known == {"off.test": {"off.test", "off.test/happy-hour", "off.test/two"}}, scr.known


def test_reread_never_writes_a_verdict_or_a_failure_over_a_watched_site():
    for code in ("n", "f", "x", "dead"):
        con = _watched_db()
        home0 = row(con, "https://off.test/")
        out = reread_with(Reread({"off.test": code}), sites=1)
        assert row(con, "https://off.test/") == home0, (code, row(con, "https://off.test/"))
        assert not out["verdicts"] and not out["out"] and not out["failures"], (code, out)
        r = rs(con, "https://off.test/")
        assert not r["fails"] and r["last_result"].startswith("reread:"), (code, r)
        assert "failed" not in r["last_result"], "the status line counts '%failed' as out of the pool"
        assert out["escalated"] == (1 if code == "n" else 0), (code, out)
        # a read that got an answer counts as read (review of #224: a dead site is an answer, out of --read-before's
        # pool); a failed or refused one is tried again after RETRY_GAP_H, numbered, up to MAX_FAILS
        assert bool(r["screened_at"]) == (code in ("n", "dead")) and out["kept"] == ({"nothing new": 1, "pages_enrolled": 0}
                                                                         if code == "n" else {"unread": 1}), (code, out)
        assert not rescreen.read_candidates(con) or rescreen.read_candidates(con)[0]["url"] != "https://off.test/"
    # the website check failed the address (no site read): still nothing written over it
    con = _watched_db()
    home0 = row(con, "https://off.test/")

    def nothing(venue_ids, key, today, now, label, centre, **kw):
        return {"sites": 0, "n_stored": 0, "deal_ids": [], "cost_usd": 0.0, "calls": 0}
    out = reread_with(nothing, sites=1)
    assert row(con, "https://off.test/") == home0 and out["kept"] == {"unread": 1} and not out["failures"], out


def test_reread_leaves_held_and_no_offer_sites_alone_and_spreads_hosts():
    con = _watched_db()
    held0, none0 = row(con, "https://held.test/"), row(con, "https://none.test/")
    scr = Reread({"off.test": "d", "held.test": "d", "none.test": "d"})
    out = reread_with(scr, sites=10)
    assert out["picked"] == 1 and [c["url"] for c in scr.calls] == ["https://off.test/"], (out, scr.calls)
    assert row(con, "https://held.test/") == held0 and row(con, "https://none.test/") == none0
    # a resting host is left out and not counted as read
    con = _watched_db()
    out = reread_with(Reread({}), sites=10, skip=lambda u: "resting: HTTP 403" if "off.test" in u else None)
    assert out["picked"] == 0 and out["skipped_resting"] == 1 and rs(con, "https://off.test/") is None, out


def _watch_home(con, vid, url, lat=40.72):
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "(?, ?, ?, 'bar', ?, -73.95, ?, ?, 'osm')", (vid, vid, vid, lat, store.cell_of(lat, -73.95), url))
    watch.save(con, url, "venue", vid, "unchanged_hash",
               {"checked_at": now_minus(0.5), "status": 200, "page_hash": "h" + vid, "chars": 900, "norm_v": watch.NORM_V},
               None)


def test_reread_bounds_sites_hosts_networks_and_requests():
    """(review) --sites is the run's size, HOST_PER_RUN sites of one host, a shared network's sites within NET_CAP,
    a zero request cap or wall reads nothing; refused / failed / linked rows are no candidates."""
    con = _watched_db()
    for n in range(5):
        _watch_home(con, f"node/g{n}", f"https://grp.test/loc{n}/")
    for n in range(4):
        _watch_home(con, f"node/s{n}", f"https://solo{n}.test/")
    for u, oc in (("https://solo0.test/", "refused"), ("https://solo1.test/", "failed")):
        con.execute("UPDATE page_watch SET outcome=? WHERE url=?", (oc, u))
    con.commit()
    urls = [c["url"] for c in rescreen.read_candidates(con)]
    assert "https://solo0.test/" not in urls and "https://solo1.test/" not in urls and len(urls) == 8, urls
    scr = Reread({})
    out = reread_with(scr, sites=6)
    got = [c["url"] for c in scr.calls]
    assert out["picked"] == 6 and len(got) == 6 and sum("grp.test" in u for u in got) == rescreen.HOST_PER_RUN, got
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='rescreen:reread:last'").fetchone()[0])["picked"] == 6
    left = [c["url"] for c in rescreen.read_candidates(con)]
    assert sorted(left) == ["https://grp.test/loc3/", "https://grp.test/loc4/"], left
    for kw in ({"max_requests": 0}, {"wall_s": 0}):
        scr = Reread({})
        out = reread_with(scr, sites=5, **kw)
        assert not scr.calls and out["picked"] == 2 and rs(con, "https://grp.test/loc3/") is None, (kw, out)
    # one shared network: no more of its sites than its per-run request count allows, the rest untouched
    real_cap, real_net = rescreen.NET_CAP, dict(lf._NET_OF)
    rescreen.NET_CAP = rescreen.EST_SWEEP          # room for one site of a network
    try:
        con = _watched_db()
        for n in range(3):
            _watch_home(con, f"node/q{n}", f"https://sq{n}.test/")
        con.commit()
        real_key = lf._net_key

        async def key(host):
            lf._NET_OF[host] = (time.time(), "10.9.8.0/24" if host.startswith("sq") else None)
            return lf._NET_OF[host][1]
        lf._net_key = key
        scr = Reread({})
        out = reread_with(scr, sites=10)
        assert sum("sq" in c["url"] for c in scr.calls) == 1 and out["deferred"].get("net_cap") == 2, (out, scr.calls)
        assert len([c for c in rescreen.read_candidates(con) if "sq" in c["url"]]) == 2, "not tried: first next run"
    finally:
        rescreen.NET_CAP = real_cap
        lf._net_key = real_key
        lf._NET_OF.clear()
        lf._NET_OF.update(real_net)


def test_reread_enrols_only_pages_the_model_read_and_links_the_new_rows():
    con = _watched_db()

    class Failing(Reread):
        def __call__(self, venue_ids, key, today, now, label, centre, **kw):
            res = super().__call__(venue_ids, key, today, now, label, centre, **kw)
            for s in kw["sites_out"]:
                for pg in s["pages"]:
                    if pg["url"].endswith("/late"):
                        pg["model_error"] = "LLMError: timeout"
            return res
    scr = Failing({"off.test": "d"}, {"off.test": [("https://off.test/new", "node/1", 1), ("https://off.test/late", "node/1", 1)]})
    seen = []
    real = rescreen._after_new
    rescreen._after_new = lambda con_, res: (seen.append(list(res["deal_ids"])), real(con_, res))[1]
    try:
        out = reread_with(scr, sites=1)
    finally:
        rescreen._after_new = real
    assert out["kept"] == {"gained": 1, "pages_enrolled": 1} and seen == [["deal-off.test"]], (out, seen)
    assert row(con, "https://off.test/new")["outcome"] == "new"
    assert con.execute("SELECT 1 FROM page_watch WHERE url='https://off.test/late'").fetchone() is None
    # the venue's website moved to another address: the old home page's rows stay, nothing is enrolled
    con = _watched_db()
    con.execute("UPDATE venues SET website='https://moved.test/' WHERE venue_id='node/1'")
    con.commit()
    home0 = row(con, "https://off.test/")
    assert rescreen.read_candidates(con) == [], "its home address is no longer the venue's website"
    out = reread_with(Reread({"moved.test": "d"}, {"moved.test": [("https://moved.test/hh", "node/1", 1)]}),
                      sites=1, urls=["https://off.test/"])
    assert row(con, "https://off.test/") == home0 and out["picked"] == 0, out


def test_jobs_rescreen_reread_needs_a_site_count():
    import contextlib
    import io
    from dealfinder.atlas import jobs
    _watched_db()
    for argv, rc in ((["rescreen", "--reread"], 2), (["rescreen", "--reread", "--sites", "2", "--no-extract"], 2),
                     (["rescreen", "--reread", "--sites", "2", "--dry-run"], 0)):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            got = jobs.main(argv)
        assert got == rc, (argv, got, buf.getvalue())
    assert json.loads(buf.getvalue().strip().splitlines()[-1])["picked"] == 1

# ------------------------------------------------- (2026-12-07, board #426) a capped shared network shared fairly
class SweepCost(Screen):
    """The fake screen, charging each site's read (EST_SWEEP requests) to its network as livefetch would count it."""

    def __call__(self, venue_ids, *a, **k):
        con = store.connect()
        for (web,) in con.execute(f"SELECT DISTINCT website FROM venues WHERE venue_id IN "
                                  f"({','.join('?' * len(venue_ids))})", venue_ids):
            key = rescreen._net_of(web)
            with lf._NET_LOCK:
                lf.STATS["net"][key] = lf.STATS["net"].get(key, 0) + rescreen.EST_SWEEP
        return super().__call__(venue_ids, *a, **k)


def test_a_capped_network_is_reached_oldest_first_within_bounded_runs():
    """12-07: full cycles on (every site goes to the screen), one shared network with room for the screens of only a
    few sites a run. Before, every run pre-checked the same oldest sites, found no room left for their screens
    (deferred:net_cap) and the next run did the same: nothing past the first few was ever read. Now each run takes
    only the sites whose pre-check AND screen fit (oldest first) and leaves the rest untouched for the next run: every
    site is read within ceil(sites / per_run) runs, none is pre-checked twice, other networks fill the slice."""
    hosts = [f"sq{i}.test" for i in range(7)]
    other = [f"ot{i}.test" for i in range(3)]
    sites = {h: home(h) for h in hosts + other}
    ages = {h: 40 - i for i, h in enumerate(hosts)} | {h: 20 for h in other}     # sq0 oldest
    con = fresh_db(sites, ages=ages)
    keys = {h: "198.185.159.0/24" for h in hosts} | {h: f"10.2.{i}.0/24" for i, h in enumerate(other)}
    web = Web({h: {"/": home(h, OFFER)} for h in sites})        # every site states an offer: all escalate
    real_key, real_cap, real_caps = lf._net_key, rescreen.NET_CAP, rescreen.NET_CAPS
    rescreen.NET_CAPS = {}              # (2026-12-11) the real Squarespace /24 has a ramp-sized cap: NET_CAP here
    lf._net_key = _nets(keys)
    rescreen.NET_CAP = 2 * (rescreen.NET_PRECHECK + rescreen.EST_SWEEP) + 1        # room for 2 sites a run
    os.environ["ATLAS_RESCREEN_FULL_EVERY"] = "1"
    order, prechecks = [], {}
    try:
        for run_no in range(1, 6):
            with lf._NET_LOCK:
                lf.STATS["net"].clear()
            n0 = len(web.pages())
            out = run_with(web, SweepCost({h: "n" for h in sites}), sites=20)
            for x in web.pages()[n0:]:
                prechecks[x[0]] = prechecks.get(x[0], 0) + 1
            done = [h for h in hosts if row(con, f"https://{h}/")["checked_at"] > now_minus(1)]
            order.append(sorted(set(done) - {h for d in order for h in d}, key=hosts.index))
            assert not out["deferred"].get("net_cap"), (run_no, out["deferred"])
            # the deferred and untouched sites are tried again at the next run (RETRY_GAP_H is a day: move it back)
            con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
            con.commit()
            if run_no == 1:
                assert out["net_later"] == 5 and set(order[0]) == {"sq0.test", "sq1.test"}, (out, order)
                assert all(row(con, f"https://{h}/")["checked_at"] > now_minus(1) for h in other), "others fill"
        assert order[:4] == [["sq0.test", "sq1.test"], ["sq2.test", "sq3.test"], ["sq4.test", "sq5.test"],
                             ["sq6.test"]], order          # oldest first, ceil(7 / 2) = 4 runs
        assert max(prechecks.values()) == 1, prechecks       # no home page asked twice
    finally:
        lf._net_key, rescreen.NET_CAP, rescreen.NET_CAPS = real_key, real_cap, real_caps
        os.environ.pop("ATLAS_RESCREEN_FULL_EVERY", None)
        for h in keys:
            lf._NET_OF.pop(h, None)


def test_slices_round_robin_over_networks_and_keep_every_site():
    picked = [{"url": f"https://a{i}.test/"} for i in range(25)] + [{"url": f"https://b{i}.test/"} for i in range(30)]
    net_of = lambda u: "A" if "//a" in u else "B" if "//b" in u else None      # noqa: E731
    parts = rescreen.slices(picked, net_of)
    flat = [c["url"] for p in parts for c in p]
    assert sorted(flat) == sorted(c["url"] for c in picked) and len(flat) == len(set(flat))
    for p in parts:
        assert len(p) <= rescreen.SLICE
        for k in ("A", "B"):
            assert sum(net_of(c["url"]) == k for c in p) <= rescreen.SLICE_NET, [c["url"] for c in p]
    a_order = [u for u in flat if "//a" in u]
    assert a_order == [f"https://a{i}.test/" for i in range(25)]        # each network's own order is kept
    assert len(parts) == 3 and [len(p) for p in parts] == [20, 20, 15]
    assert rescreen.slices(picked) == [picked[i:i + rescreen.SLICE] for i in range(0, 55, rescreen.SLICE)]


def test_pick_plans_each_network_by_its_room_and_the_expected_screens():
    sites = {f"p{i}.test": home(f"P{i}") for i in range(6)}
    con = fresh_db(sites, ages={f"p{i}.test": 40 - i for i in range(6)})
    con.execute("INSERT INTO rescreen_site (url, owner, cycles) VALUES ('https://p0.test/', 'node/1', 2)")
    con.commit()
    cfg = rescreen.settings()            # full_every 3: p0's third rescreen is a full one
    net_of = lambda u: "N"      # noqa: E731
    got, counts = rescreen.pick(con, 10, None, cfg=cfg, net_of=net_of, room=lambda k: 20)
    # p0 is planned with its screen (1 + 10); the others at their pre-check (1) each while 5 (ESC_RESERVE of 20) stays
    # free for the screens their home pages may ask for: p1-p4, then p5 waits
    assert [c["url"] for c in got] == [f"https://p{i}.test/" for i in range(5)], got
    assert counts["net_later"] == 1 and counts["net_planned"] == {"N": 15}, counts
    got2, c2 = rescreen.pick(con, 10, None, cfg=cfg)          # no lookups (a dry run): as before
    assert len(got2) == 6 and c2["net_later"] == 0


def test_screens_beyond_a_networks_room_wait_oldest_first_and_a_chunk_counts_together():
    """Default full cycles: the home pages unexpectedly all ask for the screen. The screens one network has room for
    are taken oldest first, counted together within a chunk (before, all 30 of a chunk passed when one fit), and the
    rest wait for the next run, which takes them first."""
    hosts = [f"es{i}.test" for i in range(7)]
    con = fresh_db({h: home(h) for h in hosts}, ages={h: 40 - i for i, h in enumerate(hosts)})
    web = Web({h: {"/": home(h, OFFER)} for h in hosts})
    real_key, real_cap, real_caps = lf._net_key, rescreen.NET_CAP, rescreen.NET_CAPS
    lf._net_key = _nets({h: "198.49.23.0/24" for h in hosts})
    rescreen.NET_CAP = 40               # 7 pre-checks, then room for 3 screens (7 + 3 x 10 = 37)
    rescreen.NET_CAPS = {}              # (2026-12-10) this /24 has a ramp-sized cap of its own: NET_CAP here
    order = []
    try:
        for run_no in range(3):
            with lf._NET_LOCK:
                lf.STATS["net"].clear()
            out = run_with(web, SweepCost({h: "n" for h in hosts}), sites=20)
            done = [h for h in hosts if row(con, f"https://{h}/")["checked_at"] > now_minus(1)]
            order.append(sorted(set(done) - {h for d in order for h in d}, key=hosts.index))
            con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
            con.commit()
            if run_no == 0:
                assert out["deferred"].get("net_cap") == 4, out["deferred"]
        assert order == [hosts[:3], hosts[3:6], hosts[6:]], order
    finally:
        lf._net_key, rescreen.NET_CAP, rescreen.NET_CAPS = real_key, real_cap, real_caps
        for h in hosts:
            lf._NET_OF.pop(h, None)


def test_a_failed_network_lookup_is_not_kept_for_the_fetch():
    """(review) a host whose name lookup failed while the slice was planned is looked up again by the pre-check (a
    None network has no per-/24 cap or pace in watch.fetch)."""
    async def k(host):
        lf._NET_OF[host] = (time.time(), None if host == "miss.test" else "10.3.0.0/24")
        return lf._NET_OF[host][1]
    real = lf._net_key
    lf._net_key = k
    try:
        look = rescreen._NetLookup(["https://miss.test/", "https://hit.test/"])
        assert look("https://miss.test/") is None and look("https://hit.test/") == "10.3.0.0/24"
        assert "miss.test" not in lf._NET_OF and lf._NET_OF["hit.test"][1] == "10.3.0.0/24"
    finally:
        lf._net_key = real
        lf._NET_OF.pop("hit.test", None)


def _rest_setup():
    """4 old sites on a Squarespace-like /24 (A), 8 newer ones on other networks (B): a 4-site run plans A's."""
    a_hosts = [f"sqa{i}.test" for i in range(4)]
    b_hosts = [f"otb{i}.test" for i in range(8)]
    sites = {h: home(h) for h in a_hosts + b_hosts}
    ages = {h: 40 - i for i, h in enumerate(a_hosts)} | {h: 30 - i * 0.1 for i, h in enumerate(b_hosts)}
    con = fresh_db(sites, ages=ages)
    keys = {h: "198.49.23.0/24" for h in a_hosts} | {h: f"10.9.{i}.0/24" for i, h in enumerate(b_hosts)}
    return con, sites, a_hosts, b_hosts, keys


def _with_nets(keys, fn):
    real = lf._net_key
    lf._net_key = _nets(keys)
    try:
        return fn()
    finally:
        lf._net_key = real
        lf._NET_REST.pop("198.49.23.0/24", None)
        for h in keys:
            lf._NET_OF.pop(h, None)


def test_fixes4_a_resting_network_is_passed_over_and_the_reserve_reads_in_its_place():
    """12-07 (board #457): 384 of 385 'shared network busy' deferrals of a pass were sites of Squarespace's two /24s
    after livefetch rested them (3 throttles in 10 min: 15 min, longer than the pass). Now a resting network's planned
    sites are not sent to the fetch (untouched: still oldest) and the reserve's other networks read in their place."""
    con, sites, a_hosts, b_hosts, keys = _rest_setup()
    web = Web({h: {"/": home(h)} for h in sites})
    lf._NET_REST["198.49.23.0/24"] = time.time() + 900
    before = {h: row(con, f"https://{h}/")["checked_at"] for h in a_hosts}
    out = _with_nets(keys, lambda: run_with(web, Screen({}), sites=4))
    assert out["prechecked"] == 4 and out["passed_over_resting"] == 4 and out["reserve_used"] == 4, out
    assert not out["deferred"].get("shared network busy"), out["deferred"]
    assert not any(x[0] in a_hosts for x in web.log), "a resting network is asked nothing"
    assert {h: row(con, f"https://{h}/")["checked_at"] for h in a_hosts} == before
    assert all(rs(con, f"https://{h}/") is None for h in a_hosts), "untouched: the next run takes them first"
    assert sum(1 for h in b_hosts if row(con, f"https://{h}/")["checked_at"] > now_minus(1)) == 4


def test_fixes4_no_rest_reads_exactly_the_planned_sites():
    con, sites, a_hosts, b_hosts, keys = _rest_setup()
    web = Web({h: {"/": home(h)} for h in sites})
    out = _with_nets(keys, lambda: run_with(web, Screen({}), sites=4))
    assert out["prechecked"] == 4 and out["reserve_used"] == 0 and out["reserve"] >= 4, out
    assert {x[0] for x in web.pages()} == set(a_hosts), web.pages()


def test_fixes4_no_rest_never_reads_a_reserve_site_even_when_a_slice_has_room():
    """(review: surviving mutants) 8 planned sites on one /24, at most slice_net() (6 at the 1 s pace) of them a
    slice: the first slice has room the reserve must NOT fill; the run reads exactly the 8 planned sites."""
    a_hosts = [f"sqa{i}.test" for i in range(8)]
    b_hosts = [f"otb{i}.test" for i in range(8)]
    sites = {h: home(h) for h in a_hosts + b_hosts}
    ages = {h: 40 - i for i, h in enumerate(a_hosts)} | {h: 30 - i * 0.1 for i, h in enumerate(b_hosts)}
    con = fresh_db(sites, ages=ages)
    keys = {h: "198.49.23.0/24" for h in a_hosts} | {h: f"10.9.{i}.0/24" for i, h in enumerate(b_hosts)}
    web = Web({h: {"/": home(h)} for h in sites})
    assert rescreen.slice_net() == 6
    out = _with_nets(keys, lambda: run_with(web, Screen({}), sites=8))
    assert out["prechecked"] == 8 and out["reserve_used"] == 0 and out["reserve"] >= 1, out
    assert {x[0] for x in web.pages()} == set(a_hosts), web.pages()
    assert out["by_city"] == {"New York, NY": 8} or sum(out["by_city"].values()) == 8, out["by_city"]

def test_fixes4_a_rest_that_begins_in_a_slice_is_replaced_and_its_causes_counted():
    """The network begins to rest while its sites wait (watch.fetch: own_wait, wait_cause net_rest): those sites are
    deferred as before (nothing sent, nothing judged) and as many reserve sites read in their place."""
    con, sites, a_hosts, b_hosts, keys = _rest_setup()
    web = Web({h: {"/": home(h)} for h in sites})
    real_fetch = watch.fetch

    def fetch(items, **kw):
        mine = [it for it in items if lf.host_of(it["url"]) in a_hosts]
        got = real_fetch([it for it in items if it not in mine], **kw)
        for it in mine:
            got[it["url"]] = {"status": 0, "error": lf.NET_BUSY_WHY, "own_wait": True, "wait_cause": "net_rest"}
        if mine:
            lf._NET_REST["198.49.23.0/24"] = time.time() + 900
        return got
    watch.fetch = fetch
    try:
        out = _with_nets(keys, lambda: run_with(web, Screen({}), sites=4))
    finally:
        watch.fetch = real_fetch
    assert out["deferred"].get("shared network busy") == 4 and out["busy_causes"] == {"net_rest": 4}, out
    assert out["busy_nets"] == {"198.49.23.0/24": 4}, out
    assert out["prechecked"] == 4 and out["reserve_used"] == 4, out
    assert all(rs(con, f"https://{h}/") is None for h in a_hosts)


def test_fixes4_watch_fetch_names_the_wait_cause():
    class P:
        error = lf.NET_BUSY_WHY
    lf._NET_OF["wc.test"] = (time.time(), "10.77.0.0/24")
    try:
        assert watch.wait_cause("https://wc.test/", P()) == "robots_queue"
        P.error = "paced: next turn after the deadline (Crawl-delay 10 s)"
        assert watch.wait_cause("https://wc.test/", P()) == "paced"
        P.error = "timeout"
        assert watch.wait_cause("https://wc.test/", P()) == "slot_queue"
        lf._NET_REST["10.77.0.0/24"] = time.time() + 60
        assert watch.wait_cause("https://wc.test/", P()) == "net_rest"
    finally:
        lf._NET_REST.pop("10.77.0.0/24", None)
        lf._NET_OF.pop("wc.test", None)


SITEMAP = ("<?xml version='1.0'?><urlset><url><loc>https://maps.test/</loc></url><url><loc>https://maps.test/happy-hour"
           "</loc></url><url><loc>https://maps.test/daily-specials</loc></url><url><loc>https://maps.test/about</loc>"
           "</url><url><loc>https://maps.test/menu</loc></url></urlset>")


def test_sitemap_deal_pages_the_home_page_does_not_link_send_the_site_to_the_screen():
    """(2026-12-14) Crust & Brew: /happy-hour and /daily-specials are in the sitemap only. A no-sign home page is not
    concluded "no offers" before the sitemap (robots.txt's Sitemap: line) is read; its new deal pages go to the screen
    and are handed to it. The next rescreen, the same sitemap sends nothing (listed before)."""
    body = home("Maps Pizza", '<a href="/menu">Menu</a>')
    con = fresh_db({"maps.test": body})
    web = Web({"maps.test": {"/": body, "/site-map.xml": SITEMAP}},
              robots={"maps.test": "User-agent: *\nAllow: /\nSitemap: https://maps.test/site-map.xml\n"})
    discover._SITEMAP_LINKS.clear()
    scr = Screen({})
    out = run_with(web, scr, sites=10)
    assert out["escalate_why"].get("sitemap_deal_page") == 1 and len(scr.calls) == 1, out
    assert "/site-map.xml" in [p[1] for p in web.pages()] and "/sitemap.xml" not in [p[1] for p in web.pages()]
    handed = [u for _t, u in next(iter(discover._SITEMAP_LINKS.values()))]
    assert handed[:2] == ["https://maps.test/happy-hour", "https://maps.test/daily-specials"], handed
    assert "https://maps.test/menu" not in handed and "https://maps.test/about" not in handed, "linked / not deal-shaped"
    r = rs(con, "https://maps.test/")
    # (review of #256) the fake screen read no page: the handed pages are not noted as seen, so the next probe hands
    # them again; once a screen's read_order shows them read, they are
    assert r["sitemap_at"] and "https://maps.test/happy-hour" not in json.loads(r["sitemap_links"]), r
    assert rescreen._sitemap_read(con, "https://maps.test/", handed_pairs := [
        (3, "https://maps.test/happy-hour"), (3, "https://maps.test/daily-specials")],
        [("https://maps.test/happy-hour", 3)]) == 1 and handed_pairs
    con.commit()
    seen = json.loads(rs(con, "https://maps.test/")["sitemap_links"])
    assert "https://maps.test/happy-hour" in seen and "https://maps.test/daily-specials" not in seen, seen
    con.execute("UPDATE rescreen_site SET sitemap_links=? WHERE url='https://maps.test/'",
                (json.dumps(seen + ["https://maps.test/daily-specials"]),))
    # next cycle: nothing new in the sitemap, the home page unchanged -> screened, no screen call
    discover._SITEMAP_LINKS.clear()
    con.execute("UPDATE page_watch SET checked_at=?, outcome='screened_none', error='no_offers' WHERE url='https://maps.test/'",
                (now_minus(31),))
    con.execute("UPDATE rescreen_site SET last_try_at=?", (now_minus(2),))
    con.commit()
    scr2 = Screen({})
    out = run_with(web, scr2, sites=10)
    assert not scr2.calls and out["screened"] == 1 and not out["escalate_why"].get("sitemap_deal_page"), out


def test_sitemap_probe_off_switch_and_pure_filter():
    from dealfinder.atlas import rescreen as R
    listed = [(3, "https://a.test/happy-hour"), (1, "https://a.test/menu"), (2, "https://a.test/events"),
              (3, "https://a.test/happy-hour/")]
    got = R.sitemap_new(listed, '<a href="/menu">Menu</a>', "https://a.test/", None)
    assert got == [(3, "https://a.test/happy-hour"), (2, "https://a.test/events")], got
    assert R.sitemap_new(listed, "", "https://a.test/", ["https://a.test/happy-hour", "https://a.test/events",
                                                         "https://a.test/menu"]) == []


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
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed {failed}")
    sys.exit(1 if failed else 0)
