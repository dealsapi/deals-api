"""Offline tests for the site finder (dealfinder/atlas/site_finder.py). No network: DNS (site_finder.resolves) and the
fetcher (layers._factory) are fakes, the Overture cache is a temporary file, the store is a throwaway file.

    .venv/bin/python tests/atlas/test_site_finder.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_sitefinder_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")      # never the machine's shared rests
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import layers as L, site_finder as F, store, verify, venues as V  # noqa: E402

LAT, LON = 40.70, -73.95
GOOD = getattr(F, "KNOWN_GOOD", ())         # the names the finder tests its own DNS with
_FILL = " ".join(["Fresh food and good company in the neighbourhood since 1998."] * 6)


def _page(title, body):
    return f"<html><head><title>{title}</title></head><body><p>{body}</p><p>{_FILL}</p></body></html>"


def _fake_factory(pages, calls):
    @contextlib.asynccontextmanager
    async def factory():
        async def get(url, deadline):
            calls.append(url)
            status, final, html = pages.get(url, (0, url, ""))
            p = verify._P(url, status, html if status == 200 else "", "text/html",
                          None if status == 200 else f"HTTP {status}" if status else "ConnectError")
            p.final_url = final
            return p
        yield get
    return factory


_n = [0]


def fresh(venues, overture=(), dns=()):
    """A new store holding `venues` [(id, name, lat, lon, website, addr)], an Overture cache file of `overture`
    [(id, name, lat, lon, [sites], status)] for the block of (LAT, LON), and DNS answering for `dns` hosts only."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    for vid, name, lat, lon, web, addr in venues:
        row = {"venue_id": vid, "name": name, "norm_name": name.lower(), "brand_key": None, "amenity": "restaurant",
               "cuisine": None, "lat": lat, "lon": lon, "cell": store.cell_of(lat, lon), "website": web,
               "opening_hours": None, "addr": addr, "source": "osm", "fetched_at": store.now_iso()}
        con.execute(V._INSERT, [row[c] for c in V._COLS])
    con.commit()
    L.CACHE = TMP / f"cache{_n[0]}"
    L.CACHE.mkdir()
    s, w, n, e = L.region_of(V.tile_of(LAT, LON))
    with open(L.CACHE / f"overture_food_2026-10-21.0_{s}_{w}_{n}_{e}.geojsonseq", "w") as f:
        for oid, name, lat, lon, sites, status in overture:
            f.write(json.dumps({"id": oid, "geometry": {"type": "Point", "coordinates": [lon, lat]},
                                "properties": {"names": {"primary": name}, "websites": sites,
                                               "operating_status": status, "confidence": 0.9}}) + "\n")
    F._OVT.clear()
    F.resolves = lambda host: host in {*dns, *GOOD}
    return con


def _rows(con, ids, why="none"):
    out = []
    for r in con.execute(f"SELECT venue_id, name, addr, lat, lon, amenity, cuisine, brand_key, website, NULL AS phone "
                         f"FROM venues WHERE venue_id IN ({','.join('?' * len(ids))})", ids):
        out.append({**dict(r), "why": why})
    return out


def test_guesses_and_short():
    g = F.guesses("The Coupe", "New York, NY")
    assert g[0] == "coupe.com" and "thecoupe.com" in g and "coupenyc.com" in g, g
    assert len(g) <= F.MAX_GUESSES
    assert F.guesses("Slowpokes - Memorial", "Houston, TX")[0] == "slowpokes.com"
    assert F.guesses("Café Ñandú", "Miami")[0] == "cafenandu.com"
    assert F.guesses("Bo", "Boston") == []                    # under 4 letters: nothing to guess
    assert F.guesses("Theory Bar")[0] == "theorybar.com"      # (review of #108) 'the' the word, not the letters
    assert F.short_guess("pearl.com") and not F.short_guess("unclelouieg.com")
    assert not F.short_guess("alibinyc.com", "New York, NY")  # carries the city


def test_overture_site_found_with_street_and_written_on_apply_then_undone():
    """An Overture record 120 m away (beyond the layer's 80 m match) with the venue's own site: fetched, the page
    names it and gives its street -> found; dry run writes nothing; apply writes website + provenance + check; undo
    puts the old (dead) address back."""
    con = fresh([("node/1", "Marani", LAT, LON, "http://maranidead.com", "97-26 63rd Road, Rego Park")],
                overture=[("ovt1", "Marani Restaurant", LAT + 0.00108, LON, ["http://www.maraninyc.com/"], "open")])
    pages = {"http://www.maraninyc.com/": (200, "https://www.maraninyc.com/",
                                           _page("HOME | MARANINYC", "Kosher steakhouse. 97-26 63rd Road, Rego Park NY"))}
    calls = []
    L._factory = _fake_factory(pages, calls)
    res = F.find(con, _rows(con, ["node/1"], "dead"), "New York, NY", wall_s=30)
    assert res["counts"]["found"] == 1, res["counts"]
    f = res["found"][0]
    assert f["url"] == "https://www.maraninyc.com/" and f["evidence"] == "street" and f["method"].startswith("overture")
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "http://maranidead.com"
    assert not con.execute("SELECT 1 FROM venue_facts WHERE layer='sitefinder'").fetchone()
    assert F.apply(con, res["found"])["written"] == 1
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://www.maraninyc.com/"
    facts = {(r[0], r[1]): r[2] for r in con.execute("SELECT field, layer, value FROM venue_facts WHERE venue_id='node/1'")}
    assert facts[("website", "sitefinder")] == "https://www.maraninyc.com/"
    assert facts[("website_prev", "sitefinder")] == "http://maranidead.com"
    assert facts[("site_check", "sitecheck")] == "ok"
    # the sweep may read it (UNCHECKED_SQL finds the ok check for this exact address)
    assert not con.execute(f"SELECT 1 FROM venues WHERE venue_id='node/1' AND {L.UNCHECKED_SQL}").fetchone()
    assert F.undo(con)["restored"] == 1
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "http://maranidead.com"
    assert not con.execute("SELECT 1 FROM venue_facts WHERE layer='sitefinder' OR field='site_check'").fetchone()


def test_apply_skips_a_venue_whose_website_changed_meanwhile():
    con = fresh([("node/1", "Marani", LAT, LON, None, "97-26 63rd Road")])
    found = [{"venue_id": "node/1", "old": "", "url": "https://maraninyc.com/", "method": "guess", "evidence": "street",
              "ref": "maraninyc.com", "status": 200}]
    con.execute("UPDATE venues SET website='https://other.example' WHERE venue_id='node/1'")
    con.commit()
    assert F.apply(con, found)["written"] == 0


def test_guess_needs_name_and_place():
    """Guessed domains: one with the name and the street is found, a long one whose page names the city is found; a
    namesake far away (page prints another region's address) and a short generic domain whose page only mentions the
    city are not."""
    con = fresh([("node/1", "Casa Yari", LAT, LON, None, "3268 West Fullerton Avenue"),
                 ("node/2", "The Pearl", LAT + 0.01, LON, None, ""),
                 ("node/3", "Hong Kong Harvard", LAT + 0.02, LON, None, ""),
                 ("node/4", "Uncle Louie G's", LAT + 0.005, LON, None, ""),
                 ("node/9", "Neighbour Deli", LAT + 0.001, LON, "https://deli.example", "5 Main St, New York, NY 10001")],
                dns={"casayari.com", "pearl.com", "hongkongharvard.com", "unclelouieg.com"})
    pages = {"https://casayari.com": (200, "https://casayari.com", _page("CASA YARI - Latin Restaurant",
                                                                          "Find us at 3268 West Fullerton Avenue")),
             "https://pearl.com": (200, "https://www.pearl.com/", _page("The Pearl | Agents for professionals",
                                                                        "Offices in New York and Miami. Dine with us.")),
             "https://hongkongharvard.com": (200, "https://hongkongharvard.com", _page(
                 "Hong Kong Harvard Restaurant", "1238 Massachusetts Avenue, Cambridge, MA 02138. (617) 555-0121")),
             "https://unclelouieg.com": (200, "https://unclelouieg.com", _page("Uncle Louie G's Italian Ice",
                                                                               "Italian ice made in New York since 1959"))}
    L._factory = _fake_factory(pages, [])
    assert "new york" in L.place_terms(LAT, LON)["names"]           # the area's name, from a neighbour's address
    res = F.find(con, _rows(con, ["node/1", "node/2", "node/3", "node/4"]), "New York, NY", wall_s=30)
    got = {f["venue_id"]: (f["url"], f["evidence"]) for f in res["found"]}
    # pearl.com prints "New York" but is a short guess: it would need the street; (2026-12-07, fixes4) so does every
    # guess now: unclelouieg.com names only the city ('placed') and is not taken
    assert got == {"node/1": ("https://casayari.com", "street")}, (got, res["counts"])


def test_guide_page_and_unresolving_and_ambiguous():
    """A guide's venue page from Overture (deep path, the name only in its title) is not the venue's site; a guess
    that does not resolve is never fetched; two different domains that both pass: ambiguous, nothing chosen."""
    con = fresh([("node/1", "Sullivans Tap", LAT, LON, None, "168 Canal Street"),
                 ("node/2", "Blue Heron Tavern", LAT + 0.001, LON + 0.001, None, "1 Test St")],
                overture=[("o1", "Sullivans Tap", LAT, LON, ["https://www.thrillist.com/venue/drink/bar/sullivans-tap"], "open")],
                dns={"blueheron.com", "blueherontavern.com"})
    pages = {"https://www.thrillist.com/venue/drink/bar/sullivans-tap": (200, "https://www.thrillist.com/venue/drink/bar/sullivans-tap",
                                                                        _page("Sullivans Tap: A Bar", "168 Canal Street")),
             "https://blueheron.com": (200, "https://blueheron.com", _page("Blue Heron Tavern", "1 Test St, happy hour")),
             "https://blueherontavern.com": (200, "https://blueherontavern.com", _page("Blue Heron Tavern", "1 Test St"))}
    calls = []
    L._factory = _fake_factory(pages, calls)
    res = F.find(con, _rows(con, ["node/1", "node/2"]), "Boston, MA", wall_s=30)
    assert res["found"] == [], res
    assert res["counts"]["ambiguous"] == 1, res["counts"]
    assert not any("sullivanstap" in c for c in calls), calls      # no DNS answer: never fetched


def test_overture_closed_record_reported_not_used():
    con = fresh([("node/1", "Rai Rai Ken", LAT, LON, None, "")],
                overture=[("o1", "Rai Rai Ken", LAT, LON, ["http://rairaiken.com"], "permanently_closed")])
    calls = []
    L._factory = _fake_factory({}, calls)
    res = F.find(con, _rows(con, ["node/1"]), "New York, NY", wall_s=10, use_guess=False)
    assert res["counts"]["overture_closed"] == 1 and res["counts"]["no_candidate"] == 1 and not calls, res["counts"]


def test_city_suffix_guess_does_not_place_itself():
    """(review of #108) pearlhouston.com carries the city we put in it: the page itself must say where the venue is."""
    con = fresh([("node/1", "Pearl Lounge", LAT, LON, None, "")], dns={"pearlhouston.com"})
    L._factory = _fake_factory({"https://pearlhouston.com": (200, "https://pearlhouston.com",
                                                             _page("Pearl Lounge | Cocktails", "Cocktails and small plates"))}, [])
    res = F.find(con, _rows(con, ["node/1"]), "Houston, TX", wall_s=30)
    assert not res["found"], res


def test_wall_cut_leaves_venue_undecided():
    """(review of #108) when the wall stops the fetching before every candidate is read, nothing is chosen (a second
    passing domain could be among the unread)."""
    import asyncio
    con = fresh([("node/2", "Blue Heron Tavern", LAT, LON, None, "1 Test St")], dns={"blueheron.com", "blueherontavern.com"})
    pages = {"https://blueheron.com": (200, "https://blueheron.com", _page("Blue Heron Tavern", "1 Test St")),
             "https://blueherontavern.com": (200, "https://blueherontavern.com", _page("Blue Heron Tavern", "1 Test St"))}
    inner = _fake_factory(pages, [])

    @contextlib.asynccontextmanager
    async def slow():
        async with inner() as get:
            async def g(url, deadline):
                await asyncio.sleep(1.2)
                return await get(url, deadline)
            yield g
    L._factory = slow
    old = F.CONCURRENCY
    F.CONCURRENCY = 1
    try:
        res = F.find(con, _rows(con, ["node/2"]), "Boston, MA", wall_s=2.0)
    finally:
        F.CONCURRENCY = old
    assert not res["found"] and res["counts"]["incomplete"] == 1, res["counts"]


def test_undo_after_two_writes_restores_the_original_and_its_check():
    """(review of #108) dead.com -> a.com -> b.com, then undo: the venue is back on dead.com with its old verdict."""
    con = fresh([("node/1", "Marani", LAT, LON, "http://dead.com", "97-26 63rd Road")])
    con.execute("INSERT INTO venue_facts VALUES ('node/1','site_check','fail:dead','sitecheck','http://dead.com','0 x','2026-11-01T00:00:00')")
    con.commit()
    mk = lambda old, url: {"venue_id": "node/1", "old": old, "url": url, "method": "guess", "evidence": "street",
                           "ref": url, "status": 200}
    assert F.apply(con, [mk("http://dead.com", "https://a.com/")]) ["written"] == 1
    assert F.apply(con, [mk("https://a.com/", "https://b.com/")]) ["written"] == 1
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://b.com/"
    assert F.undo(con)["restored"] == 1
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "http://dead.com"
    assert [tuple(r) for r in con.execute("SELECT value, release FROM venue_facts WHERE venue_id='node/1' AND "
                                          "field='site_check'")] == [("fail:dead", "http://dead.com")]
    assert not con.execute("SELECT 1 FROM venue_facts WHERE layer='sitefinder'").fetchone()


def test_job_registered():
    from dealfinder.atlas import jobs
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    F.add_parser(sub)
    a = ap.parse_args(["find-sites", "--area", "San Diego, CA", "--limit", "5"])
    assert not a.apply and not a.undo and a.limit == 5           # dry run unless --apply
    assert "find-sites" in open(jobs.__file__).read()


def test_find_sites_fetches_under_the_morning_lock():
    """(2026-12-07, board #426) find-sites fetches venue sites, a dry run too: it holds the morning lock and
    refresh:lock while it fetches, and fetches nothing while another job holds the lock."""
    import argparse
    import subprocess
    from dealfinder.atlas import onboard, refresh
    con = fresh([("osm/1", "Lock Test Cafe", LAT, LON, None, "1 Main St")])
    saved = (onboard.LOCK, onboard.resolve, F.find, F.targets, onboard.CATCHUP_WAIT_S)
    onboard.LOCK = TMP / f"morning{_n[0]}.lock"
    onboard.CATCHUP_WAIT_S = 0.0
    seen = []

    class _Area:
        name = "Test Area"

    def find(con_, rows, area, **kw):
        h = con_.execute("SELECT v FROM meta WHERE k='refresh:lock'").fetchone()
        seen.append(((onboard.LOCK / "pid").read_text().strip() if onboard.LOCK.exists() else None,
                     json.loads(h[0]).get("by") if h else None))
        return {"found": [], "fetched": 0}
    onboard.resolve = lambda q, fetch=False: _Area()
    F.targets = lambda con_, area, limit: []
    F.find = find
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    F.add_parser(sub)
    try:
        for argv in (["find-sites", "--area", "x"], ["find-sites", "--area", "x", "--apply", "--no-backup"]):
            seen.clear()
            assert F.cli(ap.parse_args(argv)) == 0
            assert seen == [(str(os.getpid()), "find-sites")], seen          # fetched with both locks held
            assert not onboard.LOCK.exists()                                    # and released after
            assert con.execute("SELECT v FROM meta WHERE k='refresh:lock'").fetchone() is None
        # another live process holds the morning lock: Busy, nothing fetched
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            onboard.LOCK.mkdir()
            (onboard.LOCK / "pid").write_text(str(holder.pid))
            seen.clear()
            assert F.cli(ap.parse_args(["find-sites", "--area", "x"])) == 1 and seen == []
            assert onboard.LOCK.exists()                                        # the holder's lock is left alone
        finally:
            holder.kill()
            holder.wait()
            import shutil
            shutil.rmtree(onboard.LOCK, ignore_errors=True)
        # a refresh holds refresh:lock: nothing fetched, and the morning lock is let go
        assert refresh.take_lock(con, by="refresh")
        try:
            assert F.cli(ap.parse_args(["find-sites", "--area", "x"])) == 1 and seen == []
            assert not onboard.LOCK.exists()
        finally:
            refresh.release_lock(con)
    finally:
        onboard.LOCK, onboard.resolve, F.find, F.targets, onboard.CATCHUP_WAIT_S = saved


def test_fixes4_a_guess_needs_the_street_or_phone_an_overture_site_does_not():
    """12-07 (board #453): coyotecafe.com (Santa Fe NM) was written for Vista's Coyote Cafe on a place word alone. A
    guessed domain now needs the venue's street or phone; an Overture record's site placed by its town still counts."""
    v = {"name": "Coyote Cafe"}
    placed_guess = {"url": "https://coyotecafe.com", "method": "guess", "verdict": "ok", "evidence": "placed",
                    "final": "https://www.coyotecafe.com/"}
    street_guess = dict(placed_guess, evidence="street")
    placed_ovt = dict(placed_guess, method="overture:2026-11-18.0", url="https://coyotecafevista.com",
                      final="https://coyotecafevista.com/")
    assert F.choose(v, [placed_guess]) == (None, "none_verified")
    assert F.choose(v, [street_guess])[1] == "street"
    assert F.choose(v, [placed_ovt]) == (placed_ovt, "placed")
    assert F.guess_ok(street_guess) and not F.guess_ok(placed_guess) and F.guess_ok(placed_ovt)


def test_fixes4_recheck_reverts_a_failing_guess_and_unserves_its_rows_then_undo():
    con = fresh([("node/1", "Coyote Cafe", LAT, LON, "http://old.example", "1450 N Santa Fe Ave"),
                 ("node/5", "Casa Yari", LAT + 0.01, LON, None, "3268 West Fullerton Avenue"),
                 ("node/2", "Neighbour One", LAT + 0.001, LON, "https://n1.example", "1470 North Santa Fe Avenue, Santa")])
    F.apply(con, [{"venue_id": "node/1", "old": "http://old.example", "url": "https://www.coyotecafe.com/",
                   "method": "guess", "evidence": "placed", "ref": "coyotecafe.com", "status": 200},
                  {"venue_id": "node/5", "old": "", "url": "https://casayari.com/", "method": "guess",
                   "evidence": "placed", "ref": "casayari.com", "status": 200}])
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status) VALUES ('d1', 'venue', 'node/1', "
                "'Happy hour $5 margaritas', 'confirmed', 'active')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed) VALUES ('d1', "
                "'https://www.coyotecafe.com/specials', 'www.coyotecafe.com', 'venue_site', '$5 margaritas', 1)")
    con.execute("INSERT INTO deal_tier (deal_id, tier, reasons, src, at) VALUES ('d1', 'stated', '', 'page', 'x')")
    con.commit()
    pages = {"https://www.coyotecafe.com/": (200, "https://www.coyotecafe.com/", _page(
                 "Coyote Cafe", "Coyote Cafe, Santa Fe's landmark restaurant since 1987")),
             "https://casayari.com/": (200, "https://casayari.com/", _page(
                 "CASA YARI", "Find us at 3268 West Fullerton Avenue"))}
    L._factory = _fake_factory(pages, [])
    rows = F.recheck_targets(con)
    assert {r["venue_id"] for r in rows} == {"node/1", "node/5"}
    got = F.recheck(con, rows, wall_s=30)
    assert [x["venue_id"] for x in got["revert"]] == ["node/1"] and [x["venue_id"] for x in got["keep"]] == ["node/5"], got
    log = str(TMP / f"recheck{_n[0]}.jsonl")
    assert F.recheck_apply(con, got["revert"], log)["venues_reverted"] == 1
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "http://old.example"
    assert not con.execute("SELECT 1 FROM venue_facts WHERE venue_id='node/1' AND layer='sitefinder'").fetchone()
    assert con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0] == "expired"
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/5'").fetchone()[0] == "https://casayari.com/"
    assert [r["venue_id"] for r in F.recheck_targets(con)] == ["node/5"]
    # a venue whose website changed since the plan is left alone
    assert F.recheck_apply(con, [{"venue_id": "node/5", "url": "https://elsewhere.example/"}],
                           log + "b")["changed_since"] == 1
    u = F.recheck_undo(con, log)
    assert u["venues_restored"] == 1 and u["rows_restored"] == 1, u
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://www.coyotecafe.com/"
    assert con.execute("SELECT status FROM deals WHERE deal_id='d1'").fetchone()[0] == "active"
    assert F.recheck_undo(con, log)["changed_since"] == 2          # a second undo changes nothing
    assert con.execute("SELECT value FROM venue_facts WHERE venue_id='node/1' AND field='website_prev' AND "
                       "layer='sitefinder'").fetchone()[0] == "http://old.example"



# ---------------------------------------------------------------------------------- (2026-12-14) rebrands and pins
CRUST_ADDR = "4653 Carmel Mountain Road, San Diego"


def test_ampersand_name_is_guessed_spelled_out():
    g = F.guesses("Crust & Brew", "San Diego, CA")
    assert g[0] == "crustandbrew.com", g          # (brands.norm_name spells the '&' out)


def test_rebrand_found_under_the_new_name_renames_and_pins_and_undo_restores():
    """Crust & Brew: the map's "Crust Pizzeria" holds a stale site (another branch's page); Overture's record at the
    same spot is "Crust & Brew" with the same stale site. The new name's domain is guessed, its page names the new name
    and prints the venue's street: found, applied with a rename. A map reload that still gives the old name and old
    site keeps the new ones (keep_pins); undo gives both back."""
    con = fresh([("way/1", "Crust Pizzeria", LAT, LON, "http://crustpizzeria.com/carmel-valley", CRUST_ADDR)],
                overture=[("ovt-c", "Crust & Brew", LAT + 0.00005, LON, ["http://crustpizzeria.com/carmel-valley"], "open")],
                dns=["crustandbrew.com", "crustpizzeria.com"])
    pages = {"https://crustandbrew.com": (200, "https://crustandbrew.com/",
                                          _page("Crust & Brew | Pizza and Beer", "Visit us at 4653 Carmel Mountain Rd, "
                                                "San Diego, CA 92130"))}
    calls = []
    L._factory = _fake_factory(pages, calls)
    rows = _rows(con, ["way/1"], "not_own_site")
    for r in rows:
        r["phone"] = "8585550121"
    res = F.find(con, [dict(r) for r in rows], "San Diego, CA", wall_s=30)
    assert res["counts"]["found"] == 1, (res["counts"], calls)
    f = res["found"][0]
    # (review of #256) the default ('phone'): the street alone finds the site but does not rename the venue
    assert f["method"] == "guess:rebrand" and f["new_name"] is None and f["evidence"] == "street", f
    pages["https://crustandbrew.com"] = (200, "https://crustandbrew.com/", _page(
        "Crust & Brew | Pizza and Beer", "Visit us at 4653 Carmel Mountain Rd, San Diego, CA 92130. (858) 555-0121"))
    F._OVT.clear()
    res = F.find(con, [dict(r) for r in rows], "San Diego, CA", wall_s=30)
    f = res["found"][0]
    assert f["new_name"] == "Crust & Brew" and f["phone_ok"], f
    assert F.find(con, [dict(r) for r in rows], "San Diego, CA", wall_s=30, renames="off")["found"][0]["new_name"] is None
    assert not any("crustpizzeria.com" in c for c in calls), "the stale host is never a candidate"
    assert F.apply(con, res["found"]) == {"written": 1, "renamed": 1, "enrolled": 1}
    v = con.execute("SELECT name, norm_name, website FROM venues WHERE venue_id='way/1'").fetchone()
    assert (v[0], v[2]) == ("Crust & Brew", "https://crustandbrew.com/") and v[1], tuple(v)
    # an OSM reload that still gives the old name and the stale site: the finder's stay
    row = {"venue_id": "way/1", "name": "Crust Pizzeria", "norm_name": "crust pizzeria",
           "website": "http://crustpizzeria.com/carmel-valley"}
    assert F.keep_pins(con, [row]) == 2 and row["name"] == "Crust & Brew" and row["website"] == "https://crustandbrew.com/"
    # a map that gives a NEW website wins
    row2 = {"venue_id": "way/1", "name": "Crust Pizzeria", "website": "https://crustbrewsd.com"}
    F.keep_pins(con, [row2])
    assert row2["website"] == "https://crustbrewsd.com"
    F.undo(con)
    assert tuple(con.execute("SELECT name, website FROM venues WHERE venue_id='way/1'").fetchone()) == \
        ("Crust Pizzeria", "http://crustpizzeria.com/carmel-valley")


def test_a_neighbour_of_another_name_is_not_a_rebrand():
    """The Overture record's name is another venue of ours next door (a mall's tenants share the street address):
    no rebrand guess; a name with nothing in common and no shared phone gives none either."""
    con = fresh([("way/1", "Crust Pizzeria", LAT, LON, "http://crustpizzeria.com/carmel-valley", CRUST_ADDR),
                 ("node/2", "Crust Bakery", LAT + 0.0002, LON, None, CRUST_ADDR)],
                overture=[("o1", "Crust Bakery", LAT + 0.0002, LON, [], "open"),
                          ("o2", "Golden Dragon", LAT + 0.0001, LON, [], "open")])
    v = _rows(con, ["way/1"], "not_own_site")[0]
    assert F.rebrand_names(con, v) == []
    v["phone"] = "8585550121"
    F._OVT.clear()
    assert F.rebrand_names(con, v) == []       # (no phone on the record: Golden Dragon does not resemble)


def test_the_pin_survives_a_map_tile_reload():
    """venues._store_tiles writes the map's rows through keep_pins: the map's old name and stale site do not come back."""
    con = fresh([("way/1", "Crust Pizzeria", LAT, LON, "http://crustpizzeria.com/carmel-valley", CRUST_ADDR)])
    F.apply(con, [{"venue_id": "way/1", "old": "http://crustpizzeria.com/carmel-valley", "url": "https://crustandbrew.com/",
                   "method": "guess:rebrand", "evidence": "street", "ref": "crustandbrew.com", "status": 200,
                   "new_name": "Crust & Brew"}])
    rows = [{"venue_id": "way/1", "name": "Crust Pizzeria", "norm_name": "crust pizzeria", "brand_key": None,
             "amenity": "restaurant", "cuisine": "pizza", "lat": LAT, "lon": LON, "cell": store.cell_of(LAT, LON),
             "website": None, "opening_hours": None, "addr": CRUST_ADDR, "source": "osm", "fetched_at": store.now_iso()}]
    V._keep_known_websites(con, rows)
    F.keep_pins(con, rows)
    con.executemany(V._INSERT, [[r[c] for c in V._COLS] for r in rows])
    assert tuple(con.execute("SELECT name, website FROM venues WHERE venue_id='way/1'").fetchone()) == \
        ("Crust & Brew", "https://crustandbrew.com/")


def test_a_location_page_forwarding_to_another_branch_is_not_the_venues_site():
    """(2026-12-14, discover.moved_to_other_location) crustpizzeria.com/carmel-valley now lands on the chain's home
    page, which places it in Carlsbad (760): the sweep records 'not_own_site' (the finder's target) instead of "no
    offers". The venue's own street on the page, or an address asked at the site's root, is not a move."""
    from dealfinder.atlas import discover
    v = {"venue_id": "way/1", "name": "Crust Pizzeria", "lat": 32.7157, "lon": -117.1611, "addr": CRUST_ADDR,
         "phone": "8585550121", "places": {"names": ["san diego"], "zips": ["92130"], "codes": ["619", "858"]}}
    raw = ("<html><title>Crust Pizzeria</title><body>Crust Pizzeria Carlsbad. 1234 Main St, Carlsbad, CA 92008. "
           "Call (760) 555-0120. " + "x " * 200 + "</body></html>")
    site = {"url": "http://crustpizzeria.com/carmel-valley", "venues": [v]}
    owners = {"7605550120": {"node/451964742"}}         # the Carlsbad branch is a venue of ours
    assert discover.moved_to_other_location(site, raw, "https://crustpizzeria.com/", owners)
    # (review of #256) the landing page's branch is not one of ours (or the phone is the venue's own): not proof
    assert not discover.moved_to_other_location(site, raw, "https://crustpizzeria.com/", {})
    assert not discover.moved_to_other_location(site, raw, "https://crustpizzeria.com/", {"7605550120": {"way/1"}})
    assert not discover.moved_to_other_location(site, raw.replace("1234 Main St", "4653 Carmel Mountain Rd"),
                                                "https://crustpizzeria.com/", owners)
    assert not discover.moved_to_other_location({**site, "url": "http://crustpizzeria.com/"}, raw,
                                                "https://crustpizzeria.com/", owners)
    assert not discover.moved_to_other_location(site, raw, "https://crustpizzeria.com/carmel-valley/", owners)
    assert not discover.moved_to_other_location(site, "<html><title>Crust</title><body>" + "x " * 200 + "</body></html>",
                                                "https://crustpizzeria.com/", owners)


def test_a_site_under_another_name_needs_the_venues_street_or_phone():
    """(2026-12-14, San Diego dry run) "Bay Park Coffee" -> bayparkfishcompany.com on its city alone: a site judged under
    another name is kept only with the venue's street or phone; under the venue's own name 'placed' still counts."""
    alt = {"verdict": "ok", "evidence": "placed", "final": "https://bayparkfish.com/", "method": "overture:x",
           "alt_name": "Bay Park Fish Company"}
    assert F.choose({}, [alt]) == (None, "none_verified")
    assert F.choose({}, [dict(alt, evidence="street")])[0]["final"] == "https://bayparkfish.com/"
    assert F.choose({}, [{k: v for k, v in alt.items() if k != "alt_name"}])[0] is not None


def test_toast_file_pages_are_read_as_the_venues_own_pdfs():
    """(2026-12-14) Crust & Brew's /happy-hour and /daily-specials are Toast "file pages": the PDF path sits only in
    the page JSON (no <a>), served from the CDN host the page's own images use. Catering files are skipped."""
    from dealfinder.atlas import discover
    raw = ('<script>{"__typename":"CardImage","src":"https:\\u002F\\u002Fd28f3w0x9i80nq.cloudfront.net\\u002FrestaurantImages'
           '\\u002Fx.jpg"} {"__typename":"FilePage","pageContentType":"filePage","filePath":"restaurantImages\\u002Fab12'
           '\\u002FMenuHappyHour2026.pdf","name":"Happy Hour"} {"__typename":"FilePage","pageContentType":"filePage",'
           '"filePath":"restaurantImages/ab12/CateringMenuWeb.pdf","name":"Catering"}</script>'
           '<meta property="og:image" content="https://d1w7312wesee68.cloudfront.net/restaurantImages/y.jpg">')
    assert discover.toast_file_links(raw) == [
        (3, "https://d28f3w0x9i80nq.cloudfront.net/restaurantImages/ab12/MenuHappyHour2026.pdf")], \
        discover.toast_file_links(raw)
    assert discover.toast_file_links("<html>no storefront</html>") == []


def test_undo_one_venue_reverts_site_name_and_pins_and_the_site_is_never_proposed_again():
    """(2026-12-14, review of #256) `find-sites --undo --venue ID`: a wrong rebrand find (Bar Hugo -> Felix Roasting,
    a separate cafe in the same hotel) is taken back alone: the old address and its check, the map name, no pin left,
    and the site refused for the venue, so the next run does not find it again. Other venues' finds stay."""
    con = fresh([("way/1", "Crust Pizzeria", LAT, LON, "http://crustpizzeria.com/carmel-valley", CRUST_ADDR),
                 ("node/2", "Marani", LAT + 0.01, LON, "http://maranidead.com", "97-26 63rd Road")],
                overture=[("ovt-c", "Crust & Brew", LAT + 0.00005, LON, ["http://crustpizzeria.com/carmel-valley"], "open")],
                dns=["crustandbrew.com"])
    con.execute("INSERT INTO venue_facts VALUES ('way/1','site_check','fail:elsewhere','sitecheck',"
                "'http://crustpizzeria.com/carmel-valley','200 x','2026-12-06')")
    con.commit()
    F.apply(con, [{"venue_id": "way/1", "old": "http://crustpizzeria.com/carmel-valley", "url": "https://crustandbrew.com/",
                   "method": "guess:rebrand", "evidence": "street", "ref": "x", "status": 200, "new_name": "Crust & Brew"},
                  {"venue_id": "node/2", "old": "http://maranidead.com", "url": "https://maraninyc.com/",
                   "method": "overture:x", "evidence": "street", "ref": "y", "status": 200}])
    r = F.undo_venue(con, "way/1")
    assert r == {"restored": True, "renamed_back": True, "refused": "crustandbrew.com"}, r
    assert tuple(con.execute("SELECT name, website FROM venues WHERE venue_id='way/1'").fetchone()) == \
        ("Crust Pizzeria", "http://crustpizzeria.com/carmel-valley")
    assert con.execute("SELECT value FROM venue_facts WHERE venue_id='way/1' AND field='site_check'").fetchone()[0] == \
        "fail:elsewhere"
    assert not F.pinned(con, ["way/1"]) and F.pinned(con, ["node/2"]), "only that venue's pins go"
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/2'").fetchone()[0] == "https://maraninyc.com/"
    pages = {"https://crustandbrew.com": (200, "https://crustandbrew.com/", _page("Crust & Brew", "4653 Carmel Mountain Rd"))}
    calls = []
    L._factory = _fake_factory(pages, calls)
    res = F.find(con, _rows(con, ["way/1"], "not_own_site"), "San Diego, CA", wall_s=30)
    assert res["counts"]["found"] == 0 and not calls, (res["counts"], calls)


def test_all_areas_rotation_skips_venues_tried_within_the_gap():
    """(2026-12-14) the morning step's rotation: a venue looked at is left alone for TRY_GAP_D days; the marks are not
    the finder's facts (no pin, undo leaves them)."""
    con = fresh([("node/1", "A Bar", LAT, LON, None, ""), ("node/2", "B Bar", LAT, LON + 0.01, None, "")])
    F._mark_tried(con, ["node/1"])
    assert F._tried_recently(con, ["node/1", "node/2"]) == {"node/1"}
    assert F._tried_recently(con, ["node/1"], days=-1) == set()
    assert not F.pinned(con, ["node/1"])


def test_a_written_site_enters_the_rescreen_pool_due_at_once_with_a_full_screen():
    """(2026-12-15) Crust & Brew's new site was refused on its first read and nothing would have read it again: a site
    the finder writes is enrolled in the rescreen pool (due at once, full-cycle position), so the normal schedule reads
    it once its host's rest is over. A venue the screen already read is left as it is; enroll_written covers finds
    written before enrolment existed; enrolling twice does nothing."""
    from dealfinder.atlas import rescreen
    con = fresh([("way/1", "Crust Pizzeria", LAT, LON, "http://crustpizzeria.com/carmel-valley", CRUST_ADDR),
                 ("node/2", "Marani", LAT + 0.01, LON, "http://maranidead.com", "97-26 63rd Road")])
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, checked_at) VALUES "
                "('https://maraninyc.com/', 'venue', 'node/2', 'unchanged_hash', '2026-12-15T00:00:00+00:00')")
    con.commit()
    r = F.apply(con, [{"venue_id": "way/1", "old": "http://crustpizzeria.com/carmel-valley", "url": "https://crustandbrew.com/",
                       "method": "guess:rebrand", "evidence": "street", "ref": "x", "status": 200},
                      {"venue_id": "node/2", "old": "http://maranidead.com", "url": "https://maraninyc.com/",
                       "method": "overture:x", "evidence": "street", "ref": "y", "status": 200}])
    assert r["enrolled"] == 1, r          # Marani's site was read already
    pw = con.execute("SELECT outcome, error, checked_at FROM page_watch WHERE url='https://crustandbrew.com/'").fetchone()
    assert tuple(pw) == ("screened_none", "no_offers", F.NEVER_SCREENED), tuple(pw)
    c = [x for x in rescreen.candidates(con) if x["url"] == "https://crustandbrew.com/"]
    assert c and rescreen.expects_sweep(c[0], rescreen.settings()), c
    assert F.enroll(con, [("way/1", "https://crustandbrew.com")]) == 0, "the same site twice: nothing"
    # finds applied before enrolment existed
    con.execute("DELETE FROM page_watch WHERE url='https://crustandbrew.com/'")
    con.execute("DELETE FROM rescreen_site WHERE url='https://crustandbrew.com/'")
    con.commit()
    assert F.enroll_written(con) == 1
    assert con.execute("SELECT cycles, last_result FROM rescreen_site WHERE url='https://crustandbrew.com/'").fetchone()[1] \
        == "enrolled:sitefinder"


def _job(con, areas=("A",), wall=600.0, why="dead", stale=True, area=None, limit=0):
    """The morning step over `areas` ({name: rows} or names whose rows are every venue), without locks or backup."""
    from types import SimpleNamespace
    from dealfinder.atlas import onboard, refresh
    con.execute("DELETE FROM onboarded_area")
    for i, k in enumerate(areas):
        con.execute("INSERT INTO onboarded_area (area_key, name, last_run_at) VALUES (?,?,?)", (k, k, f"2026-12-{20 - i}"))
    con.commit()
    keep = onboard.resolve, onboard.morning_lock, refresh.held_lock, F.targets
    onboard.resolve = lambda n, fetch=False: SimpleNamespace(name=n)
    onboard.morning_lock = lambda c: contextlib.nullcontext()
    refresh.held_lock = lambda c, by=None: contextlib.nullcontext(True)
    ids = [r[0] for r in con.execute("SELECT venue_id FROM venues ORDER BY venue_id")]
    F.targets = lambda c, area, limit=0: _rows(c, areas[area.name] if isinstance(areas, dict) else ids, why)
    try:
        return F._cli_all_areas(con, SimpleNamespace(wall=wall, apply=True, limit=limit, renames="phone", no_backup=True,
                                                      stale=stale, area=area))
    finally:
        onboard.resolve, onboard.morning_lock, refresh.held_lock, F.targets = keep


def _tried(con):
    return {r[0] for r in con.execute("SELECT venue_id FROM venue_facts WHERE layer=? AND field='tried'", (F.TRY_LAYER,))}


def _bars(n):
    return [(f"node/{i:02d}", f"Quillby{i:02d} Tavern", LAT, LON + i / 1000, f"http://dead{i:02d}.example", "") for i in range(n)]


def test_no_dns_on_our_side_marks_no_venue_as_tried():
    """DNS down (or no free file handle: the same answer on this Mac): before, every venue rested for 30 days."""
    con, calls = fresh(_bars(5)), []
    L._factory = _fake_factory({}, calls)
    F.resolves = lambda host: False
    assert _job(con) == 3
    assert not _tried(con) and not calls
    F.resolves = lambda host: host in GOOD          # the network is back: the same venues are looked at
    assert _job(con) == 0 and len(_tried(con)) == 5


def test_half_the_lookups_failing_stops_the_batch_and_keeps_what_was_done_before():
    """Lookups that fail now and then: the known good names answer, but so do the failures when asked again."""
    import random
    con = fresh(_bars(8))
    L._factory = _fake_factory({}, [])
    asked, rnd = {}, random.Random(3)

    def flaky(host):                                        # the second area's names exist; half of their lookups fail
        if host in GOOD:
            return True
        asked[host] = asked.get(host, 0) + 1
        return any(f"quillby0{i}" in host for i in range(4, 8)) and rnd.random() < .5
    F.resolves = flaky
    ids = [v[0] for v in _bars(8)]
    assert _job(con, {"A": ids[:4], "B": ids[4:]}) == 3
    assert _tried(con) == set(ids[:4]), "the first area was judged; the second one was not"
    assert max(asked.values()) == 2, "a failure is asked again once, not over and over"


def test_a_venue_whose_site_gave_no_answer_comes_back_within_days_and_rests_after_three():
    from dealfinder.atlas import steady
    con = fresh(_bars(2), dns=["quillby00tavern.com"])      # it resolves, but nothing answers there
    L._factory = _fake_factory({}, [])
    assert _job(con) == 0
    assert _tried(con) == {"node/01"} and steady.waiting("find-sites") == {"node/00"}
    clock, real = [time.time()], time.time
    try:
        time.time = lambda: clock[0]
        clock[0] += 21 * 3600
        assert not steady.waiting("find-sites"), "due again after 20 hours"
        assert _job(con) == 0 and steady.waiting("find-sites") == {"node/00"}
        clock[0] += 21 * 3600
        assert steady.waiting("find-sites"), "twice as long the second time"
        clock[0] += 20 * 3600
        assert _job(con) == 0
    finally:
        time.time = real
    assert _tried(con) == {"node/00", "node/01"} and not steady.waiting("find-sites"), "three times: the usual 30 days"


def test_only_venues_looked_at_to_the_end_count_as_tried():
    """The wall cuts the first venue off; the others have no candidate. Before, the FIRST rows were marked, whichever
    had been finished: the unread venue rested for 30 days and a finished one was done again."""
    con = fresh(_bars(3), dns=["quillby00tavern.com"])
    L._factory = _fake_factory({}, [])
    real, F._verify_all = F._verify_all, None

    async def cut(pairs, deadline):
        return {}
    F._verify_all = cut
    try:
        assert _job(con) == 0
    finally:
        F._verify_all = real
    assert _tried(con) == {"node/01", "node/02"}


def test_a_broken_run_record_does_not_stop_the_job():
    con = fresh(_bars(3))
    L._factory = _fake_factory({}, [])
    (store.DB.parent / "runs.db").write_bytes(b"not a database " * 500)
    try:
        assert _job(con) == 0 and len(_tried(con)) == 3
    finally:
        (store.DB.parent / "runs.db").unlink()


def test_a_venue_with_a_site_that_refused_us_is_not_parked():
    """One candidate refuses (403), the other gives no answer: parked, the refusing site was asked again in a day."""
    from dealfinder.atlas import steady
    con, calls = fresh(_bars(2), dns=["quillby00tavern.com", "quillbytavern.com", "quillby00tavernnyc.com"]), []
    real = F._verify_all

    async def verdicts(pairs, deadline):
        calls.extend(c["url"] for _v, c in pairs)
        kinds = [("fail:blocked", 403), ("fail:dead", 0)]
        return {(v["venue_id"], c["url"]): {"verdict": k, "status": st, "evidence": None, "final": c["url"], "phone_ok": False,
                                            "old_name_ok": False} for (v, c), (k, st) in zip(pairs, kinds * len(pairs))}
    F._verify_all = verdicts
    guesses, F.guesses = F.guesses, lambda name, city, *a, **k: (
        ["quillby00tavern.com", "quillbytavern.com"] if "00" in name else [])
    try:
        assert _job(con) == 0
    finally:
        F._verify_all, F.guesses = real, guesses
    assert len(calls) >= 2, calls
    assert "node/00" in _tried(con) and not steady.waiting("find-sites")


def test_lookups_that_take_seconds_end_with_the_jobs_time_and_judge_nothing():
    con, asked = fresh(_bars(4)), []
    L._factory = _fake_factory({}, [])
    clock, real, first = [1000.0], time.monotonic, set()

    def slow(host):
        if host in first or host in GOOD:        # the first round is parallel and quick; the second one hangs
            asked.append(host)
            clock[0] += 5
        first.add(host)
        return host in GOOD
    F.resolves = slow
    time.monotonic = lambda: clock[0]
    try:
        assert _job(con, wall=100.0) == 0
    finally:
        time.monotonic = real
    assert len(asked) <= 21 and not _tried(con), (len(asked), _tried(con))


def test_without_stale_the_job_takes_the_venues_with_no_website_and_goes_on_where_it_stopped():
    """The morning job (--stale) skipped them: about 10,000 in the ten priority cities (docs/BETTER-WAYS.md)."""
    con = fresh(_bars(5))
    L._factory = _fake_factory({}, [])
    assert _job(con, why="none") == 0 and not _tried(con), "the morning job stays as it is"
    assert _job(con, why="dead", stale=False) == 0 and not _tried(con), "the stale ones are the morning job's"
    assert _job(con, why="none", stale=False, limit=2) == 0
    assert _tried(con) == {"node/00", "node/01"}
    assert _job(con, why="social_or_directory", stale=False, limit=2) == 0
    assert _tried(con) == {"node/00", "node/01", "node/02", "node/03"}, "the next run takes the next ones"


def test_all_areas_with_area_takes_that_one_only():
    con = fresh(_bars(4))
    L._factory = _fake_factory({}, [])
    ids = [v[0] for v in _bars(4)]
    areas = {"A": ids[:2], "B": ids[2:]}
    assert _job(con, areas, why="none", stale=False, area="B") == 0
    assert _tried(con) == set(ids[2:])
    assert _job(con, areas, why="none", stale=False, area="Nowhere") == 3, "a name that is no onboarded area is an error"
    assert _tried(con) == set(ids[2:])


def test_a_yahoo_local_page_is_a_directory_not_a_website():
    """The finder wrote 21 of them as the venue's own site (2026-12-22)."""
    from dealfinder.atlas import venue_state
    url = "https://local.yahoo.com/info-21511256-happy-burrito-oakland/"
    con = fresh([("node/1", "Happy Burrito", LAT, LON, None, "")],
                overture=[("o1", "Happy Burrito", LAT, LON, [url], "open")])
    assert F.overture_candidates(_rows(con, ["node/1"])[0]) == ([], False)
    F.apply(con, [{"venue_id": "node/1", "old": "", "url": url, "method": "overture:x", "evidence": "street", "ref": "o1",
                   "status": 200}])
    row = dict(con.execute("SELECT * FROM venues").fetchone())
    assert venue_state.states([row], [], con)["node/1"]["state"] == "no_website_on_file"
    F.undo_venue(con, "node/1")
    assert con.execute("SELECT website FROM venues").fetchone()[0] is None


def test_undo_never_reverts_more_than_it_was_asked_to():
    """`--undo --area X` used to ignore the area and revert every find in every city."""
    import argparse
    from dealfinder.atlas import onboard
    ap = argparse.ArgumentParser()
    F.add_parser(ap.add_subparsers(dest="cmd"))
    con = fresh(_bars(2))
    F.apply(con, [{"venue_id": v[0], "old": v[4] or "", "url": f"https://new{i}.com/", "method": "guess",
                   "evidence": "street", "ref": "x", "status": 200} for i, v in enumerate(_bars(2))])

    def left():
        return con.execute("SELECT COUNT(*) FROM venue_facts WHERE layer='sitefinder' AND field='website'").fetchone()[0]
    saved, onboard.LOCK = onboard.LOCK, TMP / f"undo{_n[0]}.lock"
    try:
        for extra in ([], ["--area", "A"], ["--area", "A", "--all-areas"], ["--area", "A", "--venue", "node/00"],
                      ["--venue", ""]):
            assert F.cli(ap.parse_args(["find-sites", "--undo", "--no-backup", *extra])) == 2 and left() == 2, extra
        assert F.cli(ap.parse_args(["find-sites", "--undo", "--no-backup", "--venue", "node/00"])) == 0 and left() == 1
        assert F.cli(ap.parse_args(["find-sites", "--undo", "--no-backup", "--all-areas"])) == 0 and left() == 0
    finally:
        onboard.LOCK = saved

def test_a_name_that_only_says_the_kind_of_place_must_be_on_the_site_whole():
    """(2026-12-25) China A Go Go Chinese, Hawaiian & Sushi, at Sushi House's address, was taken for it on "sushi"."""
    ok = lambda name, url, title: F.name_agrees({"name": name}, url, url, f"<title>{title}</title>")
    assert not ok("Sushi House", "http://menus.example/gogoe/", "China A Go Go Chinese, Hawaiian & Sushi")
    assert ok("Sushi House", "http://menus.example/sushi/", "Sushi House | Las Vegas")
    assert ok("The Pizza House", "https://pizzahousenj.example/", "Home")
    assert not ok("Thai Kitchen", "https://bangkokthai.example/", "Bangkok Thai")
    for name in ("Sports Bar & Grill", "The Tacos + Beer"):                    # as written, and with "and"
        assert ok(name, "http://menus.example/x/", name) and ok(name, "http://menus.example/x/", name.replace("&", "and"))
    assert ok("Tacos & Beer", "https://tacosandbeer.example/", "Home")
    assert ok("Crust Pizzeria", "https://crustandbrew.example/", "Home")       # "crust" names it: as before


def test_a_foursquare_site_needs_the_name_and_the_street_or_phone():
    """(2026-12-25) The Southern Pecan's website was dead and Foursquare held the new one. Its site is taken with the
    street or phone on it (the record's own where the map has none), never on the town alone or for another name."""
    from dealfinder.atlas import fsq
    was = fsq.latest_local, fsq.places
    recs = [("Southern Pecan", "http://newpecan.com", "6706 Phillips Place Ct, Rego Park, NY 11374", "7045550142"),
            ("Hinoki", "http://hinoki.example.com", "9 Main St, Rego Park, NY 11374", None)]
    fsq.latest_local = lambda: "2026-11-17"
    fsq.places = lambda rel, tile: [dict(zip(("name", "website", "addr", "phone"), r), id=f"f{i}", lat=LAT, lon=LON)
                                    for i, r in enumerate(recs) if tile == V.tile_of(LAT, LON)]
    try:
        for body, addr, found in (("Oysters at 6706 Phillips Place Court", "", 1), ("Call 704-555-0142", None, 1),
                                  ("Oysters in Rego Park, NY 11374", "", 0), ("6706 Phillips Place Court", "12 Elm St", 0)):
            con = fresh([("node/1", "Southern Pecan", LAT, LON, "http://oldpecan.com", addr)])
            calls = []
            L._factory = _fake_factory({"http://newpecan.com": (200, "https://newpecan.com/",
                                                                _page("Southern Pecan", body))}, calls)
            res = F.find(con, _rows(con, ["node/1"], "dead"), "New York, NY", wall_s=30)
            assert res["counts"]["found"] == found, (body, addr, res["counts"])
            assert not any("hinoki" in u for u in calls)
            assert not found or res["found"][0]["method"] == "fsq:2026-11-17"
    finally:
        fsq.latest_local, fsq.places = was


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
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
