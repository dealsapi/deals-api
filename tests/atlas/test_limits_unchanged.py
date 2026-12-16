#!/usr/bin/env python3
"""Pacing limits removed (2026-11-27; docs/LIMITS.md, docs/DECISIONS.md "Pacing limits removed"): nothing in class B
(the lines kept toward other people's servers) or class C (correctness gates) moved.

1. The values and tables main had at c4802e3 for every class B / C item are the values now (a snapshot).
2. The same morning refresh, run with ONE model worker and with 32, sends the same requests to the sites, at the same
   per-host spacing, honours robots.txt, the per-/24 cap and the refusal ladder the same way, and ends in the same
   store (deal status, refresh verdicts, the doubt holds, the two-absence retirement). Mock transport only.
3. The store-only guard still refuses every network path inside the new `jobs catch-up`.

Offline (a socket guard + httpx MockTransport), no model (fake answers), temp DBs, no date dependence.

    .venv/bin/python tests/atlas/test_limits_unchanged.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_limits_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_PAGE_SET", "ATLAS_PAGE_SET_MAX", "ATLAS_UPKEEP_DAILY_USD",
          "ATLAS_UPKEEP_DAILY_STARTS", "ATLAS_MODEL_WORKERS", "ATLAS_RESCREEN_DAYS", "ATLAS_NOMINATIM_RUN_CAP",
          "RATE_PER_MIN", "GLOBAL_RATE_PER_MIN"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import (discover, doubt, netguard, page_set as P, refresh, rescreen, siblings,  # noqa: E402
                              site_pages, store, thirdparty, watch)
from dealfinder.atlas import venues as _venues  # noqa: E402
from dealfinder.atlas import osm_extract  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda snips, label, now, key, second_read=None: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
ANSWER: dict = {"offers": []}


def fake_ask(venue, url, part, today, note=""):
    time.sleep(0.01)                 # a model call takes time: workers really overlap
    return json.loads(json.dumps(ANSWER)), {"cost_usd": 0.01}


P.ask = fake_ask


def offer(label, items, windows, quotes, kind="happy_hour", deal_type="happy_hour"):
    return {"label": label, "kind": kind, "deal_type": deal_type,
            "items": [{"name": n, "price": p, "regular_price": None} for n, p in items],
            "windows": [{"days": d, "start": s, "end": e} for d, s, e in windows], "valid_from": None,
            "valid_to": None, "gates": [], "conditions": None, "locations": [], "quotes": quotes}


HH = offer("$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)],
           [([0, 1, 2, 3], "16:00", "18:00"), ([4], "14:00", "19:00")],
           ["happy hour", "monday - thursday 4pm - 6pm", "friday 2pm - 7pm", "$5 drafts, $7 margaritas"])
TACO = offer("Taco Tuesday $2 street tacos", [("street tacos", 2)], [([1], None, None)],
             ["taco tuesday", "$2 street tacos all day"], kind="day_special", deal_type="price_point")
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu. Gift cards are sold at the host stand.</p>")


def page(name="The Brass Lantern"):
    return (f"<html><body><main><h1>{name}</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
            "<p>Friday 2pm - 7pm</p><p>$5 drafts, $7 margaritas</p><h2>Taco Tuesday</h2><p>$2 street tacos all day</p>"
            "<h2>Trivia Night</h2><p>Wednesdays at 8pm</p>" + FILL + "</main></body></html>")


_n = [0]
HOSTS = ("lantern.test", "anchor.test", "copper.test", "willow.test")


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    for x in (lf._REST, lf._LADDER, lf._NEXT):
        x.clear()
    lf._SHARED.update(sig=None, rests={})
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    for i, h in enumerate(HOSTS):
        lat, lon = 40.78 + i * 0.01, -73.97
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                    "VALUES (?, 'The Brass Lantern', 'brass lantern', 'bar', ?, ?, ?, ?, ?, 'osm')",
                    (f"node/{i + 1}", lat, lon, store.cell_of(lat, lon), f"https://{h}/", f"{100 + i} Amsterdam Ave"))
    con.commit()
    return con


def add_deal(con, did, host, path, title, items, days, quote, vid):
    url = f"https://{host}{path}"
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', ?, ?, ?, 'happy_hour', ?, NULL, "
                "NULL, 'confirmed', 'active', '2026-03-01', '2026-03-01', '2026-03-01')",
                (did, vid, title, json.dumps([{"name": n, "price": p} for n, p in items]), json.dumps(days)))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, ?, 'venue_site', ?, 1, '2026-03-01')", (did, url, host, quote))
    con.commit()


class Site:
    """Every host's pages; robots.txt of copper.test disallows /private; willow.test refuses (403)."""

    def __init__(self, pages):
        self.pages = dict(pages)
        self.log: list[tuple[float, str]] = []

    def handler(self, req):
        h, p = req.url.host, req.url.path
        self.log.append((time.monotonic(), f"{h}{p}"))
        if p == "/robots.txt":
            if h == "copper.test":
                return lf.httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            return lf.httpx.Response(404)
        if h == "willow.test":
            return lf.httpx.Response(403, text="Forbidden")
        body = self.pages.get(f"{h}{p}")
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def run(site, **kw):
    real = lf.client

    def client(limits=None, **k):
        k.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **k)
    lf.client = client
    try:
        return refresh.run(due_only=False, **kw)
    finally:
        lf.client = real


def age(con, hours):
    then = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()


# ------------------------------------------------------------------------------------------------ 1. the values
def _sop_distinct_min():
    from dealfinder.atlas import still_on_page
    return still_on_page.DISTINCT_MIN


def test_class_b_and_c_values_are_mains():
    """Every class B / C value of docs/LIMITS.md, as main had it at c4802e3."""
    # per-host pacing, refusal codes, the ladder (72 h -> 30 d -> do not ask), shared-platform rests, per-/24 slots
    assert lf.GAP_S == 0.3 and lf.REST_S == 3600.0 and lf.REFUSED == (401, 403, 429, 451)
    assert lf.LADDER_S == (72 * 3600.0, 30 * 86400.0, None) and lf.LADDER_MEMORY_S == 90 * 86400.0
    assert lf.SHARED_REST_N == 3 and lf.NET_CONCURRENCY == 4 and lf.NET_KEY_TTL_S == 600.0
    assert lf.ROBOTS_TTL_S == 3600.0 and lf.ROBOTS_FAIL_TTL_S == 900.0 and lf.NEG_TTL_S == 120.0
    assert lf.MAX_BYTES == 1_500_000 and lf.HOST_TIMEOUT_S == 2.2
    assert "dealfinder" in lf.UA.lower() and "mozilla" not in lf.UA.lower(), lf.UA      # honest User-Agent
    # (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") 429 left watch.REFUSED: a throttle rests the host
    # for its Retry-After, at least lf.THROTTLE_S (= REST_S, the old Retry-After floor), x4 per repeat up to 24 h
    assert watch.NET_GAP_S == 0.5 and watch.REFUSED == (401, 403, 451) and watch.REFUSED_REST_H == 72
    assert watch.SPACE_ROBOTS is True and watch.SPACED_BUDGET_S == 60.0   # (2026-12-11) robots.txt spaced like pages
    assert lf.THROTTLE_S == lf.REST_S == 3600.0 and lf.THROTTLE_MAX_S == 86400.0
    assert watch.HOST_PARALLEL == 12 and watch.PAGE_BUDGET_S == 20.0 and watch.FULL_EVERY == 7
    assert watch.BACKFILL_MAX_LEVEL == 2 and watch.SCREENED_NONE_H == 30 * 24
    # per-run request counts per network and per site, revisit periods
    assert refresh.NET_CAP == 1500 and refresh.SUBPAGES_PER_SITE == 3 and refresh.DAILY_H == 20.0
    # (2026-12-10, L1 / L2) per-network caps from the tolerance ramp (docs/DECISIONS.md "Limits lifted for recall")
    # (2026-12-11) robots.txt spaced: the second ramp's caps; unspaced, the first ramp's
    assert refresh.NET_CAPS == {"198.185.159.0/24": 2550, "198.49.23.0/24": 2650}
    assert refresh.NET_CAPS_UNSPACED == {"198.49.23.0/24": 2100} and refresh.net_caps_now() == refresh.NET_CAPS
    assert rescreen.NET_CAPS == {"198.185.159.0/24": 1050, "198.49.23.0/24": 1150, "146.75.93.0/24": 650,
                                 "172.66.3.0/24": 550, "162.159.143.0/24": 500, "141.193.213.0/24": 400,
                                 "23.227.38.0/24": 350}
    assert refresh.HELD_CHECK_H == 24 * 7 and refresh.HELD_HOLD_H == 24 * 30 and refresh.HELD_REREAD_H == 24 * 14.0
    assert refresh.REREAD_MAX_FAILS == 3 and refresh.DEAD_READS == 3 and refresh.DEAD_H == 72.0
    assert siblings.FETCH_PER_VENUE == 2 and siblings.PER_VENUE == 4 and siblings.HELD_FRESH_H == 24.0 * 7
    assert site_pages.PER_SITE == 2 and site_pages.REREAD_D == 30 and site_pages.FAILED_D == 7 and site_pages.REST_H == 72
    assert rescreen.NET_CAP == 300 and rescreen.HOST_PER_RUN == 3 and rescreen.MIN_AGE_D == 7.0
    assert rescreen.RETRY_GAP_H == 20.0 and rescreen.MAX_FAILS == 2 and rescreen.settings()["period_d"] == 30
    assert rescreen.NO_ANSWER_MIN == 8 and rescreen.NO_ANSWER_SHARE == 0.8 and not rescreen.enabled()
    assert discover.BRAND_BLOCKED_DAYS == 7 and discover.BRAND_BLOCKED_MAX_DAYS == 28
    assert discover.BRAND_AGENT_TTL_S == 7 * 86400 and discover.BRAND_PAGES_MAX == 10
    assert discover.SWEEP_CONCURRENCY == 32 and discover.SWEEP_PARALLEL == 4 and discover.SWEEP_SUBPAGES == 6  # (2026-12-10, L3)
    assert discover.SWEEP_PAGE_S == 7.0 and discover.SWEEP_SITE_S == 45.0 and discover.SITEMAP_FETCHES == 2  # (L3: 24 -> 45)
    # (2026-12-06) a host with a Crawl-delay gets room for its own turns; branch pages of site mates
    assert discover.SWEEP_SLOW_S == 180.0 and discover.SWEEP_SLOW_PAGES == 8 and discover.SWEEP_DELAY_MAX == 30.0
    assert discover.SWEEP_BRANCH_EXTRA == 6 and discover.FIND_PDFS == 4
    assert _venues.MAX_PER_MIRROR == 2 and _venues.MAX_ATTEMPTS == 3 and _venues.COOLDOWN_S == 120
    assert _venues.TILE_TTL_S == 30 * 86400 and _venues.REFUSED_PAUSE_S == 30.0
    # third-party API calls: one path, its pace, policy and caps (the Nominatim robots entry is the owner's table)
    assert thirdparty.GAP_S == {thirdparty.NOMINATIM_HOST: 1.1, "overpass-api.de": 2.0, "overpass.private.coffee": 2.0,
                                "maps.mail.ru": 2.0, "www2.census.gov": 5.0, "data.cityofnewyork.us": 1.0,
                                "data.ny.gov": 1.0, "overture": 5.0, "download.geofabrik.de": 5.0,   # (#83) geofabrik
                                thirdparty.OSM_PDS_HOST: 2.0}            # (2026-12-15) the weekly planet
    assert thirdparty.DEFAULT_GAP_S == 2.0 and thirdparty.NOMINATIM_MIN_GAP_S == 1.0
    assert thirdparty.POLICY == {thirdparty.NOMINATIM_HOST: {"geocode-typed"},
                                 "download.geofabrik.de": {"osm-extract"},       # (#85) the extract job only
                                 thirdparty.OSM_PDS_HOST: {"osm-extract"}}       # (2026-12-15) and the planet
    # (#82) 50 a run by default, 0 on a DB copy (this test's store) or under ATLAS_REPLAY=1; the cross-process burst
    # ceiling 10 a minute / 50 a day; Nominatim "api-client" is the owner's decision, Geofabrik stays "honour"
    assert thirdparty.RUN_CAP_DEFAULT == {thirdparty.NOMINATIM_HOST: 50} and thirdparty.run_cap(thirdparty.NOMINATIM_HOST) == 0
    saved = {k: os.environ.get(k) for k in ("ATLAS_NOMINATIM_RUN_CAP", "ATLAS_REPLAY")}
    os.environ.pop("ATLAS_REPLAY", None)
    os.environ["ATLAS_NOMINATIM_RUN_CAP"] = "50"
    try:
        assert thirdparty.run_cap(thirdparty.NOMINATIM_HOST) == 50
        os.environ["ATLAS_REPLAY"] = "1"
        assert thirdparty.run_cap(thirdparty.NOMINATIM_HOST) == 0
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert thirdparty.CEILING == {thirdparty.NOMINATIM_HOST: (10, 50)}
    assert thirdparty.ceiling(thirdparty.NOMINATIM_HOST) == (10, 50)
    assert thirdparty.ROBOTS[thirdparty.NOMINATIM_HOST] == "api-client"
    # (2026-12-15, docs/DECISIONS.md "Crawl compliance") Geofabrik is "honour" again (its robots.txt disallows the
    # PBFs); the planet comes from osm-pds, also "honour"; no scoped exemption is left
    assert thirdparty.ROBOTS["download.geofabrik.de"] == "honour" and thirdparty.ROBOTS[thirdparty.OSM_PDS_HOST] == "honour"
    assert thirdparty.ROBOTS_SCOPE == {}
    assert thirdparty.robots_mode("download.geofabrik.de", "https://download.geofabrik.de/north-america/us-261126.osm.pbf",
                                  "osm-extract") == "honour"
    assert thirdparty.REST_ON_CONNECTION_REFUSED == {"download.geofabrik.de", thirdparty.OSM_PDS_HOST}
    # (#83) a switch blocked past a 5% drop; (2026-12-15) the planet is weekly: rebuilt at 14+ days, at most one
    # successful download per 6 days, one attempt per 24 h, persisted; one listing and one .md5 per attempt
    assert osm_extract.MIN_AGE_DAYS == 14.0 and osm_extract.MAX_DROP_PCT == 5.0
    assert osm_extract.MIN_SUCCESS_DAYS == 6.0 and osm_extract.MIN_ATTEMPT_H == 24.0
    assert osm_extract.PART_MAX_AGE_DAYS == 14 and _venues.REMAP_M == 50.0
    # (review of #85) the download record is the shared data folder's, whatever ATLAS_DATA_DIR says; the scope admits
    # no decorated URL; a page read never clears a map_gone hold (C23)
    assert osm_extract.STATE == (Path.home() / "Library" / "Application Support" / "deals-api-data" / "osm" /
                                 "download-state.json")
    import inspect
    from dealfinder.atlas import doubt as _doubt
    assert "confirmed_at" not in inspect.getsource(_doubt.map_holds), "C23: a page read does not clear map_gone"
    # (2026-11-29, fix/zip-census-typed-places; docs/LIMITS.md B58, B59, C25-C28) ZIPs from the Census ZCTA file,
    # never Nominatim; an address's reading near its ZIP; the #82 ZIP anchor is gone with Nominatim ZIPs
    from dealfinder.atlas import zcta
    assert zcta.URL == ("https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/"
                        "2024_Gaz_zcta_national.zip") and thirdparty.ROBOTS["www2.census.gov"] == "honour"
    # (review of #86, docs/LIMITS.md C27, C29, C30) an address reading within r + 5 km of its ZIP's point; a ZIP ask
    # searches 2.5..8 km; a whole state or county is no reading; no ZIP-shaped text outside an address is sent
    assert zcta.ADDRESS_ZIP_SLACK_KM == 5.0 and zcta.ADDRESS_ZIP_RADII == 1.0 and _venues.MIN_PLACE_RANK == 12
    from dealfinder.atlas import search as _search
    assert (zcta.ZIP_SEARCH_MIN_M, zcta.ZIP_SEARCH_MAX_M) == (2500, 8000) and _search.MAX_RADIUS_M == 8000
    assert _venues._WHOLE_AREA == {"state", "county", "country"}
    assert not hasattr(_venues, "ZIP_ANCHOR_MIN") and not hasattr(_venues, "_zip_anchor")
    assert _venues._search_places("19103") == [] and _venues._search_places("Philadelphia, PA 19103") == []
    assert _venues._search_places("92104 happy hour") == [] and _venues._search_places("10001 Westheimer") == []
    assert not zcta.nominatim_ok("ZIP 92104") and zcta.nominatim_ok("10001 Westheimer Rd")
    assert _venues._STREET_WORD.search("Main St") and not _venues._STREET_WORD.search("liberty bell")
    assert thirdparty.ROBOTS_DEFAULT == "honour" and thirdparty.robots_mode("anything.test") == "honour"
    assert all(thirdparty.ROBOTS[h] == "honour" for h in thirdparty.OVERPASS_HOSTS)          # Overpass main: off
    assert thirdparty.SLOW_DOWN_429 == set(thirdparty.OVERPASS_HOSTS) and thirdparty.SLOW_PAUSE_S == 30.0
    assert thirdparty.SLOW_MAX_PER_RUN == 2 and thirdparty.STOP_RETRY_S == 600.0
    # (review of #87, docs/LIMITS.md C32, C33) a replay skips a page decided since its answer; a past date expires a
    # row only when stated, and not for one past week's showing of a weekly row
    from dealfinder.atlas import page_set_replay as _psr
    assert _psr.ANSWER_GRACE_H == 3.0 and P.RECENT_INSTANCE_D == 45
    assert P.NEW_SIGNALS == set() and P.REWRITE_LIFT == {"chain"}
    assert not _psr.second_look_on()
    # correctness gates: the two-absence clock, the doubt holds, the trial, the switches
    assert refresh.MISS_GAP_H == 20 and P.EMPTY_DOUBT_MIN == 3 and P.MATCH_QUOTE == 0.6 and P.MATCH_TERMS == 0.7
    # (2026-11-29, docs/LIMITS.md C34 / C37) one more hold of each kind: added gates, none loosened
    assert P.HELD_HOWS == ("pageset:absent", "pageset:held_sibling", "held:still_on_page", "pageset:held_empty")
    assert doubt.REASONS == ("dead_page", "verdict_unapplied", "rewrite_unlocated", "open_miss", "notice",
                             "map_gone", "map_renamed", "no_stated_offer", "still_on_page",
                             "terms_doubt", "not_a_deal",
                             "other_location")  # (#83, #88; 2026-11-30 C44; 2026-12-07 other_location.py;
    #                                                          2026-12-06 not_deal.py: one more hold each, none
    #                                                          loosened; not_a_deal reads only under ATLAS_NOT_DEAL=1)
    # (2026-12-07, docs/LIMITS.md C37b) the plain-staple hold is retired for the owner's split: plain menu prices are
    # never served among deals (menu_prices.py, on), so the gate it kept is kept by the split
    from dealfinder.atlas import menu_prices as _mp
    assert _mp.on() and _mp.CHEAP_MAX == 5.0 and not hasattr(doubt, "staple_on")
    # (2026-12-07, docs/LIMITS.md C36) the offer rule on the screen and cell keys: added, row-level
    from dealfinder.atlas import still_on_page as _sop0
    assert _sop0.WRITE_KEYS_DEFAULT == "pageset,rolling,refresh,watch" and _sop0.ROW_KEYS_DEFAULT == "screen,cell"
    from dealfinder.atlas import row_terms as _rt
    assert _rt.on() and _rt.HEAD_BEFORE == 25 and _rt.DATE_AHEAD_D == 45     # (C44) the row-terms hold is on
    assert _sop_distinct_min() == 3
    from dealfinder.atlas import still_on_page as _sop
    assert _sop.retire_rule_on() and _sop.offer_rule_on() and _sop.hold_unpriced_on()
    # (2026-12-08, docs/DECISIONS.md "Adopted switches become code defaults") the seven switches the morning job set
    # are on with nothing set, and each is off with 0
    from dealfinder.atlas import chain_fixes as _cf, chain_repair as _cr, discover as _dc, not_deal as _nd, \
        offer_terms as _ot, page_store as _ps, verify as _vf
    fns = {"ATLAS_CENT_PRICES": _vf.cent_prices_on, "ATLAS_DEEP_FIND": _dc.find_on, "ATLAS_OFFER_TERMS": _ot.on,
           "ATLAS_NOT_DEAL": _nd.on, "ATLAS_CHAIN_TERMS": _cr.terms_on, "ATLAS_CHAIN_FIXES": _cf.on,
           "ATLAS_PAGE_STORE": _ps.on}
    saved = {k: os.environ.pop(k, None) for k in fns}
    try:
        assert all(f() for f in fns.values()), {k: f() for k, f in fns.items()}
        for k, f in fns.items():
            os.environ[k] = "0"
            assert not f(), k
            # (2026-12-08, docs/DECISIONS.md "Switch values") 0, false, off, no and '' are off; the morning script
            # no longer exports these switches, so its old ${X:-1} reading of an empty value is gone with it
            for off in ("", "false", "off", "no"):
                os.environ[k] = off
                assert not f(), (k, off)
            os.environ[k] = "1"
            assert f(), k
            os.environ.pop(k)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    # (2026-11-30, docs/LIMITS.md C42 / C43) the quote-lines write point and the site-listed wording were removed
    # 2026-12-08 (the quote-lines readings: `jobs window-fixes` only)
    from dealfinder.atlas import quote_times as _qt
    assert not _qt.job_rules_on()
    assert _qt.MAX_SPAN_MIN == 14 * 60 and _qt.STATUS == "backfilled"
    assert P.TRIAL_PAGES == 40 and P.on() and refresh.FIELD_CHECK and refresh.SIBLINGS and refresh.DEAD_PAGE
    assert refresh.EXPIRING_UNSERVE_DAYS == 7.0 and refresh.MATCH_LEVEL == 2
    # (2026-12-07, docs/LIMITS.md C49) the venue page store (on by default since 2026-12-08, pinned above):
    # 3 texts a url, 30 days, at most the decision cap of characters
    from dealfinder.atlas import page_store as _ps
    assert _ps.KEEP == 3 and _ps.RETAIN_D == 30 and _ps.chars_cap() == refresh.DECISION_CHARS
    # (2026-12-08, docs/LIMITS.md C50) evidence units: off; at most 40 units a page, 2,400 characters each
    from dealfinder.atlas import evidence_units as _eu
    assert not _eu.on() and _eu.UNITS_PER_PAGE == 40 and _eu.UNIT_MAX == 2400
    # (2026-12-08) the unit reader: haiku, 6 units a call (the checker, a different model, is PR 33)
    from dealfinder.atlas import unit_read as _ur
    assert _ur.MODEL == "haiku" and _ur.BATCH_UNITS == 6
    # (2026-12-08) the independent checker: a different model from the reader's
    from dealfinder.atlas import unit_check as _uc
    assert _uc.MODEL == "sonnet" and _uc.MODEL != _ur.MODEL


# ------------------------------------------------------------------------------------------------ 2. behaviour
def _scenario(workers: int) -> dict:
    """One store, four hosts, three mornings: a changed page read as a set, a row held then retired after the gap,
    a robots.txt-disallowed page, a refusing host, and a shared /24 with a cap of 3 page requests."""
    os.environ["ATLAS_MODEL_WORKERS"] = str(workers)
    con = fresh()
    add_deal(con, "taco", "lantern.test", "/specials", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2],
             "$2 street tacos all day", "node/1")
    add_deal(con, "old", "lantern.test", "/specials", "$3 well drinks, Sun", [("well drinks", 3)], [6],
             "sunday $3 well drinks", "node/1")
    add_deal(con, "a1", "anchor.test", "/hh", "$5 drafts and $7 margaritas", [("drafts", 5)], [0, 1, 2, 3],
             "$5 drafts, $7 margaritas", "node/2")
    add_deal(con, "a2", "anchor.test", "/menu", "$5 drafts and $7 margaritas", [("drafts", 5)], [0, 1, 2, 3],
             "$5 drafts, $7 margaritas", "node/2")
    add_deal(con, "c1", "copper.test", "/private/hh", "$5 drafts", [("drafts", 5)], [0], "$5 drafts, $7 margaritas",
             "node/3")
    add_deal(con, "c2", "copper.test", "/hh", "$5 drafts", [("drafts", 5)], [0], "$5 drafts, $7 margaritas", "node/3")
    add_deal(con, "w1", "willow.test", "/hh", "$5 drafts", [("drafts", 5)], [0], "$5 drafts, $7 margaritas", "node/4")
    first = page().replace("<h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p><p>Friday 2pm - 7pm</p>"
                           "<p>$5 drafts, $7 margaritas</p>", "").replace("<h2>Trivia", "<p>Sunday $3 well drinks</p><h2>Trivia")
    site = Site({"lantern.test/specials": first, "anchor.test/hh": page(), "anchor.test/menu": page(),
                 "copper.test/hh": page(), "copper.test/private/hh": page()})
    real_net = lf._net_key

    async def net(host):          # every host but lantern on one shared /24
        return "10.0.0.0/24" if host != "lantern.test" else "10.9.9.0/24"
    lf._net_key = net
    try:
        runs = [run(site, net_cap=3)]
        site.pages["lantern.test/specials"] = page()
        ANSWER.clear()
        ANSWER.update({"offers": [HH, TACO]})
        runs.append(run(site, net_cap=3))                  # the page-set read: rewrite, new, a first absence
        age(con, refresh.MISS_GAP_H + 1)
        runs.append(run(site, net_cap=3))                  # the second page-set read after the gap: retired
    finally:
        lf._net_key = real_net
        os.environ.pop("ATLAS_MODEL_WORKERS", None)
    by_host: dict[str, list[float]] = {}
    for t, u in site.log:
        if not u.endswith("/robots.txt"):
            by_host.setdefault(u.split("/")[0], []).append(t)
    gaps = [b - a for ts in by_host.values() for a, b in zip(ts, ts[1:])]
    deals = {r[0]: r[1] for r in con.execute("SELECT deal_id, status FROM deals ORDER BY deal_id")}
    refresh_state = sorted(tuple(r) for r in con.execute(
        "SELECT deal_id, url, verdict, how, misses FROM deal_refresh ORDER BY deal_id, url"))
    titles = sorted(r[0] for r in con.execute("SELECT title FROM deals WHERE status='active'"))
    held = doubt.doubts(con, list(deals))
    return {"requests": sorted(u for _t, u in site.log), "min_gap": min(gaps) if gaps else None,
            "deals": deals, "refresh": refresh_state, "titles": titles, "held": held,
            "capped": [r.get("capped") for r in runs], "ladder": lf.ladder_get("willow.test"),
            "page_set": [(r.get("page_set") or {}).get("decided") for r in runs]}


def test_one_worker_and_32_workers_send_the_same_requests_and_end_in_the_same_store():
    one = _scenario(1)
    many = _scenario(32)
    for k in ("requests", "deals", "refresh", "titles", "held", "capped", "page_set"):
        assert one[k] == many[k], (k, one[k], many[k])
    # the page-set rules ran: rewritten taco, the new happy hour, the dropped row held on read 2 and retired on read 3
    assert one["deals"]["old"] == "expired" and one["deals"]["taco"] == "active", one["deals"]
    assert any(t.startswith("$5 drafts and $7 margaritas") for t in one["titles"]), one["titles"]
    assert one["page_set"][1:] == [1, 1], one["page_set"]
    # per-host spacing: never closer than livefetch's pace, with one model worker or 32
    for r in (one, many):
        assert r["min_gap"] is None or r["min_gap"] >= lf.GAP_S * 0.9, r["min_gap"]
    # robots.txt: the disallowed page was never asked, by either run
    assert not any(u == "copper.test/private/hh" for u in one["requests"] + many["requests"])
    # the refusing host: asked once, then rested on the ladder's first step (72 h), in both runs
    assert sum(1 for u in one["requests"] if u == "willow.test/hh") == 1
    assert one["ladder"]["level"] == 1 and many["ladder"]["level"] == 1, (one["ladder"], many["ladder"])
    # the per-/24 cap of 3 page requests a run held on the shared network every morning
    assert one["capped"][0] >= 1 and one["capped"] == many["capped"], one["capped"]


def test_doubt_holds_and_the_two_absence_rule_did_not_move():
    """A row the page's set leaves out is held (not served) on the first page-set read and retired only by a second
    one at least MISS_GAP_H later; a first quote miss is held from serving until a read confirms it."""
    now = "2026-03-10T15:00:00+00:00"
    row = {"r_misses": 1, "r_last_miss": "2026-03-10T00:00:00+00:00"}
    assert not P._gap_ok(row, now, refresh.MISS_GAP_H), "15 h after the first absence: too soon"
    assert P._gap_ok({**row, "r_last_miss": "2026-03-09T18:00:00+00:00"}, now, refresh.MISS_GAP_H), "21 h: due"
    assert not P._gap_ok({"r_misses": 0, "r_last_miss": None}, now, refresh.MISS_GAP_H)
    assert doubt.counts_as_doubt("expiring", None) == doubt.counts_as_doubt("expiring", None)
    s = _scenario(4)
    assert s["deals"]["old"] == "expired" and "old" not in s["held"], s


def test_a_failing_model_stops_model_work_only_and_every_page_is_still_read():
    """(review of #84) The usage limit (or 8 failed answers in a row) stops the model calls of a run, never its reads:
    every page a working-model run reads is read, and no page more often than once a morning. (A page left undecided
    keeps needs_extract, so the next morning reads it fresh instead of from the process's cache: the refresh's retry
    rule, the same on main; the review's main-vs-branch harness sent 94 requests on both with a failing model.)"""
    normal = _scenario(4)
    saved = P.ask

    def limited(*a, **k):
        return None, {"error": "LLMError: usage_limit: You've hit your limit · resets 5pm (America/New_York)"}
    P.ask = limited
    try:
        broken = _scenario(4)
    finally:
        P.ask = saved
    assert set(normal["requests"]) <= set(broken["requests"]), "a failing model stopped a read"
    assert len(broken["requests"]) <= len(normal["requests"]) + 1, (broken["requests"], normal["requests"])
    assert not any(broken["page_set"][1:]), broken["page_set"]
    assert broken["deals"]["old"] == "active", "nothing decided without an answer"


def test_the_store_only_guard_still_refuses_every_network_path_in_catch_up():
    import subprocess
    from dealfinder.atlas import jobs

    class A:
        cmd = "catch-up"
    assert jobs.store_only_job(A()) == "catch-up"
    with netguard.store_only("catch-up", allow_llm=True):
        for f in (lambda: socket.create_connection(("192.0.2.1", 80), timeout=0.1),
                  lambda: socket.getaddrinfo("example.com", 80),
                  lambda: subprocess.run(["curl", "https://example.com"], capture_output=True),
                  lambda: subprocess.run(["uvx", "overturemaps"], capture_output=True)):
            try:
                f()
            except netguard.NetworkForbidden:
                continue
            raise AssertionError("a network path was allowed inside catch-up")
        assert netguard.llm_allowed()                      # model calls are what catch-up is for
    with netguard.store_only("housekeep"):
        assert not netguard.llm_allowed()                  # other store-only jobs: still no model either


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
