"""Offline tests for the saved home / contact pages venue identity reads (dealfinder/atlas/site_pages.py; the morning
refresh saves and enrols them, `jobs tiers` and tiers.tier_deal read them; docs/DECISIONS.md 2026-11-23 "Site
identity pages").

No network: pages are served by an httpx MockTransport through the production fetch (`watch.fetch` ->
`verify._get`), as in test_refresh.py, whose helpers this file reuses. No LLM. Each test has its own temporary DB.

    .venv/bin/python tests/atlas/test_site_pages.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_refresh as R  # noqa: E402  (sets the temporary DB, the rest file and the path first)

from dealfinder.atlas import refresh, site_pages, store, tiers, watch  # noqa: E402

HOME = ("<html><head><script type=\"application/ld+json\">{\"@type\":\"BarOrPub\",\"telephone\":\"+1 212-555-0121\"}"
        "</script></head><body><main><h1>The Gin Mill</h1><p>Cocktails, burgers and the game on every screen.</p>"
        "<a href=\"/menu\">Menu</a> <a href=\"/contact-us\">Contact</a> <a href=\"/about\">About</a>"
        f"{R.FILL}</main><footer>442 Amsterdam Ave, New York, NY 10024</footer></body></html>")
CONTACT = f"<html><body><main><h1>Contact</h1><p>Call (212) 555-0121</p>{R.FILL}</main></body></html>"
HH = ("<html><body><main><h1>Specials</h1><p>Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas</p>"
      f"{R.FILL}</main></body></html>")


def db(addr="442 Amsterdam Avenue"):
    con = R.fresh_db()
    con.execute("UPDATE venues SET addr=? WHERE venue_id='node/1'", (addr,))
    con.commit()
    tiers._STREETS.clear()
    return con


def tier_of(con, did="d1"):
    r = con.execute("SELECT tier, reasons, features FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    import json
    return (r[0], r[1], json.loads(r[2]).get("identity"), json.loads(r[2]).get("identity_why")) if r else None


def test_bound_keeps_head_and_the_footer():
    t = "a" * 30_000 + " 442 amsterdam ave, new york, ny 10024"
    b = site_pages.bound(t)
    assert len(b) <= site_pages.TEXT_MAX + 10 and b.endswith("ny 10024") and b.startswith("aaa"), len(b)
    assert site_pages.bound("short") == "short"


def test_refresh_saves_a_watched_home_page_it_reads_anyway():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    refresh.link(con)
    # the site's home page is watched (the screen read it): the refresh reads it anyway and now keeps its text
    watch.save(con, "https://bar.test/", "venue", "node/1", "screened_none",
               {"checked_at": "2026-11-01T00:00:00+00:00", "status": 200, "error": "no_offer_stored"}, None)
    con.commit()
    site = R.Site({"/hh": HH, "/": HOME, "/contact-us": CONTACT}, etag=True)
    out = R.run(site, extract=False, identity_cap=0)
    assert out["identity"]["saved_from_watch"] == 1, out["identity"]
    txt = site_pages.texts_for_sites(con, ["bar.test"])
    assert list(txt) == ["https://bar.test/"], txt
    body = txt["https://bar.test/"][0]
    assert "442 amsterdam ave" in body and tiers.LD_MARK + "+1 212-555-0121" in body, body[-200:]
    # nothing enrolled or fetched for identity with the cap at 0
    assert [p for p, _e, _u in site.log if p == "/contact-us"] == [], site.log
    assert con.execute("SELECT COUNT(*) FROM site_page WHERE src='identity'").fetchone()[0] == 0


def test_tier_site_without_a_home_page_is_enrolled_read_and_its_contact_page_followed():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    site = R.Site({"/hh": HH, "/": HOME, "/contact-us": CONTACT})
    out = R.run(site, extract=False)
    idn = out["identity"]
    assert idn["enrolled_new"] == 1 and idn["read"] == 2 and idn["saved"] == 2 and idn["contact_enrolled"] == 1, idn
    rows = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT url, role, src, status FROM site_page")}
    assert rows == {"https://bar.test/": ("home", "identity", "ok"),
                    "https://bar.test/contact-us": ("contact", "identity", "ok")}, rows
    # read through verify._get: robots.txt first, our User-Agent, each page once
    paths = [p for p, _e, _u in site.log]
    assert paths.count("/") == 1 and paths.count("/contact-us") == 1 and "/robots.txt" in paths, paths
    assert {u for _p, _e, u in site.log} == {R.lf.UA}, {u for _p, _e, u in site.log}
    # due again in a month, not tomorrow
    due = con.execute("SELECT MIN(due_at) FROM site_page").fetchone()[0]
    assert due >= site_pages._plus(store.now_iso(), days=site_pages.REREAD_D - 1), due
    # a second run the same morning reads nothing more for identity
    out2 = R.run(site, extract=False)
    assert out2["identity"]["read"] == 0 and out2["identity"]["enrolled_new"] == 0, out2["identity"]
    assert sum(1 for p, _e, _u in site.log if p in ("/", "/contact-us")) == 2


def test_identity_reads_respect_the_run_cap_and_refusals_rest_the_host():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    site = R.Site({"/hh": HH, "/": 403})
    out = R.run(site, extract=False, identity_cap=1)
    assert out["identity"]["read"] == 1 and out["identity"]["refused"] == 1, out["identity"]
    r = con.execute("SELECT status, text, due_at FROM site_page").fetchone()
    assert r[0] == "refused" and r[1] is None and r[2] > store.now_iso(), tuple(r)
    # the refusal rests the host for every job (watch.rest_skip), and the page is not asked again this run or next
    assert watch.rest_skip(con)("https://bar.test/") is not None
    n = sum(1 for p, _e, _u in site.log if p == "/")
    R.run(site, extract=False)
    assert sum(1 for p, _e, _u in site.log if p == "/") == n


class _GroupRedirect(R.Site):
    """bar.test/ redirects to a restaurant group's site, which prints the address (not bar.test's own page)."""

    def handler(self, req):
        if req.url.host == "bar.test" and req.url.path == "/":
            self.log.append((req.url.path, None, req.headers.get("user-agent")))
            return R.lf.httpx.Response(301, headers={"location": "https://group.test/bar"})
        if req.url.host == "group.test" and req.url.path == "/bar":
            self.log.append(("group:/bar", None, req.headers.get("user-agent")))
            return R.lf.httpx.Response(200, html=HOME)
        return super().handler(req)


def test_identity_read_redirected_off_the_site_is_not_saved():
    # (review of #53) the saved text must be the site's own page: an off-site redirect is a failed read, not evidence
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    site = _GroupRedirect({"/hh": HH})
    out = R.run(site, extract=False)
    assert out["identity"]["read"] == 1 and out["identity"]["saved"] == 0 and out["identity"]["failed"] == 1, out["identity"]
    r = con.execute("SELECT status, text, error FROM site_page").fetchone()
    assert r[0] == "failed" and r[1] is None and "off the site" in r[2], tuple(r)
    assert site_pages.texts_for_sites(con, ["bar.test"]) == {}
    assert out["identity"]["contact_enrolled"] == 0


def test_a_refused_reread_of_a_saved_page_rests_the_host():
    # (review of #53) a page saved before and refused at its monthly re-read keeps its text, and the refusal rests
    # the host for every job (rest_skip reads status 'refused')
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    site_pages.enrol(con)
    site_pages.save(con, "https://bar.test/", HOME, "identity", "node/1", "2026-10-01T00:00:00+00:00")
    con.commit()
    assert watch.rest_skip(con)("https://bar.test/") is None
    out = R.run(R.Site({"/hh": HH, "/": 403}), extract=False)
    assert out["identity"]["refused"] == 1, out["identity"]
    r = con.execute("SELECT status, text IS NOT NULL FROM site_page WHERE url='https://bar.test/'").fetchone()
    assert tuple(r) == ("refused", 1), tuple(r)
    assert "https://bar.test/" in site_pages.texts_for_sites(con, ["bar.test"])
    assert watch.rest_skip(con)("https://bar.test/") is not None


def test_jobs_tiers_reads_saved_pages_for_identity_with_no_fetch():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    pages = {"https://bar.test/hh": (site_pages.page_body(HH), store.now_iso())}
    got = tiers.backfill(con, pages=pages, fetch=False)
    assert tier_of(con)[:1] == ("stated",) and tier_of(con)[2:] == ("unknown", "no_home_or_contact_page_saved"), tier_of(con)
    site_pages.save(con, "https://bar.test/", HOME, "watch", "node/1")
    con.commit()
    got = tiers.backfill(con, pages=pages, fetch=False)
    assert got["site_pages_saved"] == 1 and got["fetched"] == 0, got
    assert tier_of(con) == ("confirmed", "", "matches", "street_or_phone"), tier_of(con)
    r = con.execute("SELECT identity FROM venue_site_identity WHERE venue_id='node/1'").fetchone()
    assert r[0] == "matches"


def test_tier_deal_reads_saved_pages_for_a_new_site_and_after_an_unknown():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    text = site_pages.page_body(HH)
    # no identity stored and no page saved: the cited page alone (as before)
    assert tiers.tier_deal(con, "d1", text) == "stated" and tier_of(con)[2] == "unknown"
    assert con.execute("SELECT COUNT(*) FROM venue_site_identity").fetchone()[0] == 0
    # (review of #51) a new site is read with its saved home page too, not from the cited page alone
    site_pages.save(con, "https://bar.test/", HOME, "watch", "node/1")
    con.commit()
    assert tiers.tier_deal(con, "d1", text) == "confirmed", tier_of(con)
    assert con.execute("SELECT identity FROM venue_site_identity").fetchone()[0] == "matches"
    # a stored `unknown` is read again once a home / contact page is saved after it
    con.execute("DELETE FROM site_page")
    tiers.write_identity(con, "node/1", "bar.test", tiers.site_identity({"addr": "442 Amsterdam Avenue"},
                                                                       [("https://bar.test/hh", text)]), None)
    con.execute("UPDATE venue_site_identity SET at='2026-11-01T00:00:00+00:00'")
    con.commit()
    assert tiers.tier_deal(con, "d1", text) == "stated"
    # (the contact page prints only the phone, which a city layer gives the venue)
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer) VALUES ('node/1', 'phone', '+12125550121', 'test')")
    site_pages.save(con, "https://bar.test/contact-us", CONTACT, "identity", "node/1")
    con.commit()
    assert tiers.tier_deal(con, "d1", text) == "confirmed", tier_of(con)
    # a stored `matches` / `contradicts` is never re-read here (only unknown moves)
    tiers.write_identity(con, "node/1", "bar.test", {**tiers.load_identity(con, "node/1", "bar.test"),
                                                     "identity": "contradicts", "why": "other_venue"}, None)
    con.commit()
    assert tiers.tier_deal(con, "d1", text) == "unserved"


def test_known_streets_cache_is_rebuilt_after_its_ttl():
    con = db()
    tiers._STREETS.clear()
    assert "amsterdam ave" in tiers.known_streets(con)
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, addr, source) VALUES "
                "('node/7', 'Other', 'other', 'bar', 40.78, -73.97, ?, '12 Columbus Avenue', 'osm')",
                (store.cell_of(40.78, -73.97),))
    con.commit()
    assert "columbus ave" not in tiers.known_streets(con)          # cached
    k = str(store.DB)
    tiers._STREETS[k] = (time.monotonic() - tiers.STREETS_TTL_S - 1, tiers._STREETS[k][1])
    assert "columbus ave" in tiers.known_streets(con)              # rebuilt after the TTL


def test_refresh_status_reports_sites_lacking_identity_evidence():
    con = db()
    R.add_deal(con, "d1", "https://bar.test/hh")
    refresh.link(con)
    c = site_pages.coverage(con)
    assert c["tier_sites"] == 1 and c["lacking"] == 1 and c["none"] == 1, c
    site_pages.enrol(con)
    con.commit()
    assert site_pages.coverage(con)["enrolled_not_read_yet"] == 1
    site_pages.save(con, "https://bar.test/", HOME, "identity", "node/1")
    con.commit()
    c = site_pages.coverage(con)
    assert c["with_saved_page"] == 1 and c["lacking"] == 0, c
    s = refresh.status(con)
    assert "venue identity: 1 of 1 tier sites" in refresh.status_text(s), refresh.status_text(s)


def test_restaurants_on_one_ordering_platform_are_separate_sites():
    """(2026-12-22) Taibat was judged on Grand Wok's text: all of hiraccoon.com was one site. A chain stays one site."""
    from dealfinder.atlas import verify
    a, b = "https://taibat-artesia.hiraccoon.com/", "https://grandwok-brooklyn.hiraccoon.com/"
    con = R.fresh_db()
    site_pages.save(con, b, "<p>Grand Wok, 1 Main St, Brooklyn, NY 11201</p>")
    # both kinds of row stored while the platform was one site are put right by the morning's enrol
    con.execute("UPDATE site_page SET site='hiraccoon.com'")
    con.execute("INSERT INTO venue_site_identity (venue_id, site, identity) VALUES ('node/1', 'hiraccoon.com', 'contradicts')")
    site_pages.enrol(con)
    assert not site_pages.texts_for_sites(con, {tiers.site_key(a)})
    assert list(site_pages.texts_for_sites(con, {tiers.site_key(b)})) == [b]
    assert not con.execute("SELECT 1 FROM venue_site_identity").fetchone()
    for u in ("https://x.kwickmenu.com/m", "https://y.cloveronline.com", "http://z.menutoeat.com/"):
        assert tiers.site_key(u) == verify.host_of(u), u
    assert tiers.site_key("https://locations.carrabbas.com/x") == tiers.site_key("https://www.carrabbas.com/")
    # a tenant's site lent to another venue far away must still show its place; another tenant far away says nothing
    from dealfinder.atlas import layers
    con.execute("UPDATE venues SET website=?, lat=40.7, lon=-74.0 WHERE venue_id='node/1'", (b,))
    assert layers.far_twin(con, "x", 33.8, -118.1, b) and not layers.far_twin(con, "x", 33.8, -118.1, a)
    assert len(set(verify.SHARED_HOSTS)) == len(verify.SHARED_HOSTS)


def test_contact_link_same_site_only():
    raw = ('<a href="https://other.test/contact">x</a><a href="/locations">Locations</a><a href="/contact">Contact</a>'
           '<a href="/contact.pdf">pdf</a><a href="mailto:a@bar.test">mail</a>')
    assert site_pages.contact_link(raw, "https://bar.test/") == "https://bar.test/contact"
    assert site_pages.contact_link('<a href="/menu">m</a>', "https://bar.test/") is None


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
