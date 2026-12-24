"""Offline tests of the chains' own branch lists (dealfinder/atlas/chain_lists.py). No network, no LLM.

    .venv/bin/python tests/atlas/test_chain_lists.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import asyncio
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_lists_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))
from dealfinder.atlas import chain_lists as L, chain_offers as C, search, store  # noqa: E402

L.GAP_S = 0
BASE = "https://restaurants.subway.com/united-states/ca/oakland/"
NOW = datetime.now(timezone.utc)
_n = [0]


def db(venues):
    """A store with Subways in Oakland: (id, address, metres/111 north of 37.80, website)."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    for vid, addr, d, site in venues:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, addr, lat, lon, cell, website, source) VALUES "
                    "(?,'Subway','subway','subway',?,?,?,?,?,'osm')",
                    (vid, addr, 37.80 + d, -122.27, store.cell_of(37.80 + d, -122.27), site))
    con.commit()
    return con


def keep(con, pages, at=NOW):
    got = {L.entry(BASE + p) for p in pages}
    assert None not in got
    return L._keep(con, "subway", got, at.isoformat())


LISTED = ["100-broadway", "200-first-st", "300-grand-ave", "400-oak-st"]


def test_entry_reads_the_address_out_of_a_branch_page():
    for url, want in (
            (BASE + "1410-7th-st", ("ca", "oakland", "1410", "7th-st")),
            ("https://www.arbys.com/locations/us/ak/anchorage/2850-c-st/store-7183/", ("ak", "anchorage", "2850", "c-st")),
            ("https://locations.tacobell.com/ak/anchorage/1231-muldoon-road/lunch.html", ("ak", "anchorage", "1231", "muldoon-road")),
            ("https://logansroadhouse.com/locations/us/al/athens-alabama/16132-athens-limestone-boulevard/",
             ("al", "athens-alabama", "16132", "athens-limestone-boulevard")),
            (BASE + "n-2114-pines-rd", ("ca", "oakland", "2114", "pines-rd")),
            (BASE + "first-floor-567-king-street", ("ca", "oakland", "567", "king-street")),
            (BASE + "638-us-highway-51-byp-w", ("ca", "oakland", "638", "us-highway-51-byp-w")),
            (BASE + "205-12-northern-blvd", ("ca", "oakland", "205", "12-northern-blvd")),
            (BASE + "7549-%26-7551-n-paulina", L.entry(BASE + "7549-&-7551-n-paulina")),
            ("https://www.dunkindonuts.com/locations/us/co/denver/denver-intl-airport/store-351353/", None),
            (BASE, None), ("https://restaurants.subway.com/austria/bu/parndorf/gewerbestr-4", None), (None, None)):
        assert L.entry(url, inner=True) == want, (url, L.entry(url, inner=True))
    assert L.entry(BASE + "n-2114-pines-rd") is None and L.entry(BASE + "638-us-highway-51-byp-w")[2] == "638"


def test_a_branch_not_on_its_chains_list_gets_no_chain_offers():
    con = db([("on", "100 Broadway", 0, None), ("gone", "1410 7th St", 0.01, "https://www.subway.com"),
              ("moved_in", "9 Food Court", 0.0005, None),       # (55 m from a listed branch: the same place, other number)
              ("street", "210 1st Street", 0.012, None),        # (a listed branch we cannot place is on its street)
              ("page", "77 Pine St", 0.03, BASE + "400-oak-st"),  # (its own page is on the list)
              ("no_number", "Lakeside Mall", 0.04, None),
              ("airport", "1 Airport Dr", 0.05, BASE + "oakland-intl-airport"),
              ("corner", "101 S 38th St", 0.06, BASE + "s-101-38th-st")])   # (a list of numbered addresses cannot tell)
    keep(con, LISTED + ["500-elm-st", "600-elm-st", "700-elm-st"])
    assert L.judge(con, dry_run=True)["absent"] == 1 and not L.marks(con), "a dry run writes nothing"
    C.ghost_branches(con)                                       # (the answer kept from before the marks)
    out = L.judge(con)
    con.commit()
    assert set(L.marks(con)) == {"gone"}, (out, L.marks(con))
    got = {v["venue_id"]: v["branch_of"] for v in search._nearby(37.80, -122.27, 8000)}
    assert got["gone"] is None and len(got) == 8, "the place stays on the map, without the chain's offers"
    assert all(b == "subway" for i, b in got.items() if i != "gone"), got
    # back on the list: the mark goes and the offers return
    keep(con, LISTED + ["500-elm-st", "600-elm-st", "700-elm-st", "1410-7th-st"])
    assert L.judge(con)["taken_back"] == 1
    con.commit()
    assert not L.marks(con) and "gone" not in C.ghost_branches(con)


def test_a_list_that_may_not_be_whole_hides_nothing():
    con = db([(f"v{i}", f"{i}00 Broadway", i / 100, None) for i in range(1, 10)])
    keep(con, LISTED)                                           # 4 listed, 9 on our map
    assert L.judge(con)["absent"] == 0 and "short" in L.judge(con)["silent"]["subway"]
    many = [f"{i}00-broadway" for i in range(1, 9)]
    keep(con, many + ["900-elm-st", "950-elm-st"])
    n = L.judge(con)["absent"]
    con.commit()
    assert n == 0, "900 is listed under another street: not told apart, so left alone"
    keep(con, many)
    assert set(L.absent(con)[0]) == {"v9"}
    keep(con, many, NOW - timedelta(days=61))
    assert L.absent(con) == ({}, {"subway": "stale"})


def test_a_list_that_lost_more_than_a_fifth_waits_for_a_second_read():
    con = db([("on", "100 Broadway", 0, None), ("x", "1410 7th St", 0.05, None)])
    ten = [f"{i}00-broadway" for i in range(1, 11)]
    assert keep(con, ten) == "ok" and L.judge(con)["absent"] == 1
    assert keep(con, ten[:7]) == "held"
    out = L.judge(con)
    assert out["silent"] == {"subway": "held"} and out["taken_back"] == 1 and not L.marks(con)
    assert "subway" in L.due(con), "read again at the next run, not in a month"
    assert keep(con, ten[:7]) == "ok" and L.judge(con)["absent"] == 1
    assert "subway" not in L.due(con) and "subway" in L.due(con, NOW + timedelta(days=31))


def test_a_list_is_read_whole_or_not_at_all():
    page = lambda text, error=None: types.SimpleNamespace(text=text, error=error)  # noqa: E731
    urls = lambda *p: "<urlset>" + "".join(f"<url><loc>{BASE}{x}</loc></url>" for x in p) + "</urlset>"  # noqa: E731
    index = "<sitemapindex><sitemap><loc>u:/a.xml</loc></sitemap><sitemap><loc>u:/b.xml</loc></sitemap></sitemapindex>\n<!-- Yoast -->"
    site = {"u:/robots.txt": page("User-agent: *\nSitemap: u:/i.xml\n"), "u:/i.xml": page(index),
            "u:/a.xml": page(urls("1-a-st")), "u:/b.xml": page(urls("2-b-st"))}

    def read(**change):
        async def get(u, _deadline):
            return {**site, **{f"u:/{k}.xml": v for k, v in change.items()}}[u]
        return asyncio.run(L._read(get, "u:/robots.txt"))
    got, why = read()
    assert len(got) == 2 and why is None
    odd = urls("2-b-st", "7549-&amp;-7551-n-paulina").replace("oakland/2-b-st", "d&#39;iberville/2-b-st")
    got, why = read(b=page(odd))
    assert why is None and {("ca", "d'iberville", "2", "b-st"), L.entry(BASE + "7549-&-7551-n-paulina")} <= got, got
    for bad in (page(urls("2-b-st")[:-5]), page("", "HTTP 503"), page("<html>Sorry</html>")):
        got, why = read(b=bad)
        assert got == set() and "b.xml" in why, (got, why)


def test_a_failing_list_does_not_hold_up_the_others():
    con = db([])
    first = L.due(con)[0]

    async def dead(client, lf, url, deadline, **kw):
        return types.SimpleNamespace(text="", error="HTTP 503")
    from dealfinder.atlas import verify
    real, verify._get = verify._get, dead
    try:
        assert "503" in L.read_due(con, 1)[first]
    finally:
        verify._get = real
    assert L.due(con)[-1] == first and L.absent(con)[1] == {first: "stale"}


def test_lists_read_before_are_loaded_with_the_time_they_were_read():
    con = db([("on", "100 Broadway", 0, None), ("x", "1410 7th St", 0.05, None)])
    got = [L.entry(BASE + p) for p in LISTED]
    t0, t1 = ((NOW - timedelta(days=d)).isoformat() for d in (40, 1))
    f = TMP / "lists.json"
    f.write_text(json.dumps({"subway": {"read_at": t1, "entries": got}, "not a seed": {"read_at": t1, "entries": got}}))
    assert L.load(con, f) == {"subway": "ok", "not a seed": "not on the seed"}
    assert con.execute("SELECT brand_key, n, read_at FROM chain_list").fetchall()[0][:] == ("subway", 4, t1)
    assert "subway" not in L.due(con) and L.judge(con)["absent"] == 1, "it counts from the first day"
    f.write_text(json.dumps({"subway": {"read_at": t0, "entries": got[:1]}}))
    assert L.load(con, f) == {"subway": "a newer read is stored"}, "loading twice, or an old file, changes nothing"
    assert con.execute("SELECT n FROM chain_list").fetchone()[0] == 4


def test_a_branch_has_left_the_list_when_two_reads_miss_it():
    con = db([])
    ten = [f"{n}-broadway" for n in range(100, 110)]

    def log():
        got = [tuple(json.loads(x)[2] if x else None for x in r) for r in con.execute(
            "SELECT before, after FROM place_change WHERE place_id='subway' AND field='branch' ORDER BY change_id")]
        con.execute("DELETE FROM place_change")
        return got
    keep(con, ten)
    assert log() == [], "the first read is where it starts"
    keep(con, ten[1:] + ["200-first-st"])
    assert log() == [(None, "200")], "added at once; missed once is not gone"
    keep(con, ten + ["200-first-st"])
    assert log() == [], "it was back"
    keep(con, ten[1:])
    keep(con, ten[1:])
    assert log() == [("100", None), ("200", None)]
    # a list that lost more than a fifth says nothing until the next read agrees
    assert keep(con, ten[1:6]) == "held" and log() == []
    assert keep(con, ten[1:6]) == "ok" and log() == [(str(n), None) for n in range(106, 110)]
    keep(con, ["102-broadway-ave"] + ten[3:6])
    keep(con, ["102-broadway-ave"] + ten[3:6])
    assert log() == [("101", None)], "102 is spelled another way, the same branch"
    keep(con, [f"{n}-other-st" for n in range(1, 7)])
    assert log() == [], "every branch new and every branch gone: the chain changed its pages"


def test_only_a_sitemap_may_be_larger_than_a_page():
    from dealfinder import livefetch as lf
    from dealfinder.atlas import verify
    for u, big in (("https://a.test/sitemap.xml", 1), ("https://a.test/sitemap.xml.0", 1), ("https://a.test/menu", 0)):
        assert (verify._cap(lf, u, lf.SITEMAP_BYTES) == lf.SITEMAP_BYTES) == bool(big), u
        assert verify._cap(lf, u, None) == lf.MAX_BYTES, "without asking, the usual size"


def test_every_seed_is_a_seed_chain_with_a_list_on_its_own_site():
    from urllib.parse import urlparse
    from dealfinder.atlas import chain_email, verify
    chains = chain_email.seed_chains()
    for bk, url in L.seeds().items():
        assert url.startswith("https://") and bk in chains, bk
        doms = set(chains[bk]["domains"]) | set((verify.brand_info(bk) or {}).get("domains") or ())
        assert verify.reg_domain(urlparse(url).netloc) in doms, (bk, url, doms)


if __name__ == "__main__":
    failed = 0
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
