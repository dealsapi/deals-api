"""Offline tests: third-party-only local rows are not served (2026-11-27, owner's decision; dealfinder/atlas/own_source.py,
docs/DECISIONS.md "Third-party-only rows are not served anywhere").

A local row whose trust is not `confirmed` and none of whose sources is the venue's (or its brand's) own page, read
with the deal's facts on it, is held at read time (tiers.load); an own source added later serves it again by itself;
an owner decision wins; nothing is retired. `jobs own-source` adds the venue's own held page as the source where the
row's quote is on it word for word (store only).

No network, no model, own temporary DB; no test depends on today's date or reads the local OSM extract.

    .venv/bin/python tests/atlas/test_third_party_local.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import socket
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_tp_local_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_THIRD_PARTY_DB"] = "off"
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_THIRD_PARTY_LOCAL", None)
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))


def _no_net(*a, **k):
    raise AssertionError("a real network call in a unit test")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = _no_net

from dealfinder.atlas import jobs, own_source, overrides, search, site_pages, store, tiers  # noqa: E402

LAT, LON = 33.8361, -117.9143
HALL = "https://www.hall.test/post/best-lunch-specials"
QUOTE = "tuesday - any dog, plain side and soda for $9.99"
_n = [0]


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    for vid, name, web, dlat in (("node/1", "Sumo Dog", None, 0.0), ("node/2", "Kroft Kitchen", "https://www.kroftkitchen.test/", 0.0005),
                                 ("node/3", "Gin Mill", "https://ginmill.test/", 0.001)):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "(?,?,?,?,?,?,?,?, 'osm')", (vid, name, name.lower(), "restaurant", LAT + dlat, LON,
                                                 store.cell_of(LAT + dlat, LON), web))
    con.commit()
    return con


def add(con, did, vid, trust, sources, tier="stated"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, deal_type, trust, status, first_seen, last_checked) "
                "VALUES (?, 'venue', ?, ?, 'lunch_special', ?, 'active', '2026-11-01', '2026-11-01')",
                (did, vid, f"Lunch special {did}: $9.99", trust))
    for url, kind, pc in sources:
        con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                    "(?,?,?,?,?,?,?)", (did, url, url.split("/")[2], kind, QUOTE, pc, ago(hours=3)))
    if tier:
        tiers.write(con, did, tier, [], {}, sources[0][0] if sources else None, ago(hours=2))
    con.commit()


def served(con, ids):
    t = tiers.load(con, ids)
    return {i for i in ids if (t.get(i) or {}).get("tier") != "unserved"}


def test_third_party_only_rows_are_held_and_others_are_not():
    con = fresh_db()
    add(con, "hall", "node/1", "reported", [(HALL, "venue_site", 1)])                     # a food hall's blog: held
    add(con, "edit", "node/3", "reported", [("https://eater.test/x", "editorial", 1)])    # an editorial: held
    add(con, "own", "node/3", "reported", [("https://ginmill.test/specials", "venue_site", 1)])   # own site: served
    add(con, "conf", "node/1", "confirmed", [(HALL, "venue_site", 1)])     # confirmed by verify: never judged here
    add(con, "unread", "node/3", "reported", [("https://ginmill.test/hh", "venue_site", 0)])     # own page, facts not read
    add(con, "nosrc", "node/3", "reported", [])                            # no source at all: not judged (as for chains)
    add(con, "notier", "node/1", "reported", [(HALL, "venue_site", 1)], tier=None)       # no tier row yet: held too
    add(con, "named", "node/2", "corroborated", [("https://kroftkitchen-anaheim.test/menu", "other", 1)])  # named host
    ids = ["hall", "edit", "own", "conf", "unread", "nosrc", "notier", "named"]
    assert served(con, ids) == {"own", "conf", "nosrc", "named"}, served(con, ids)
    t = tiers.load(con, ["hall", "notier"])
    assert t["hall"]["third_party_only"] and "third_party_only" in t["hall"]["reasons"], t
    assert t["notier"]["tier"] == "unserved"
    # the answer itself: the held rows are not in the graph the ranker reads
    _, deals = search._read_graph(LAT, LON, 2000)
    got = {d["deal_id"] for d in deals}
    assert got >= {"own", "conf", "named"} and not got & {"hall", "edit", "unread", "notier"}, got
    # nothing is retired or written: status, tier and override tables are unchanged
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status<>'active'").fetchone()[0] == 0
    assert con.execute("SELECT tier FROM deal_tier WHERE deal_id='hall'").fetchone()[0] == "stated"
    assert con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0] == 0
    assert own_source.affected(con) == ["edit", "hall", "notier", "unread"]


def test_a_customers_remark_and_a_generated_page_are_not_the_venues_word():
    """(2026-12-22) both came in as `confirmed`: the facts are on the page, but the venue did not say them."""
    con = fresh_db()
    own = ("https://ginmill.test/", "venue_site", 1)
    for did, vid, src, summary in (
            ("diner", "node/3", own, "$1 tacos every Tuesday, per a customer review quoted on the page"),
            ("old", "node/3", own, "Customer reviews on the page mention $1.50 wings after 9pm; the reviews are 3-4 years old"),
            ("mirror", "node/1", ("http://sumo-dog.cafes-city.com/", "venue_site", 1), "Dogs from $3"),
            ("asks", "node/3", own, "10% off when you leave a Google review"),
            ("preview", "node/3", own, "Preview menu: two tacos and a drink for $9"),
            ("plain", "node/3", own, "$5 drafts")):
        add(con, did, vid, "confirmed", [src])
        con.execute("UPDATE deals SET summary=? WHERE deal_id=?", (summary, did))
    con.commit()
    ids = ["diner", "old", "mirror", "asks", "preview", "plain"]
    assert served(con, ids) == {"asks", "preview", "plain"}, served(con, ids)
    # the venue's own page beside the copy: served
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('mirror', 'https://sumodog.test/', 'sumodog.test', 'venue_site', ?, 1, ?)", (QUOTE, ago(hours=1)))
    con.commit()
    assert served(con, ["mirror"]) == {"mirror"}


def test_a_deal_directory_the_map_gives_as_a_bars_website_is_never_its_word_and_never_read():
    """2026-12-22: the map names a New York bar directory as the bar Drink's website: 265 other bars' deals were its own."""
    from dealfinder import livefetch
    from dealfinder.atlas import layers
    con = fresh_db()
    web = "https://nyc.thedrinknation.com"
    con.execute("UPDATE venues SET name='Drink', website=? WHERE venue_id='node/1'", (web,))
    add(con, "listed", "node/1", "confirmed", [(web + "/specials/Monday", "venue_site", 1)])
    add(con, "bare", "node/1", "confirmed", [("https://thedrinknation.com/specials", "venue_site", 1)])
    add(con, "own", "node/3", "confirmed", [("https://ginmill.test/specials", "venue_site", 1), (web + "/x", "other", 1)])
    add(con, "near", "node/2", "confirmed", [("https://drinknation.test/hh", "venue_site", 1)])
    assert served(con, ["listed", "bare", "own", "near"]) == {"own", "near"}
    assert not layers._own_site(web), "the map's website is replaced when a real one is found"
    assert livefetch.blocked(web + "/specials/") and livefetch.blocked("https://www.gotime.com/x"), "the refresh reads it no more"
    assert livefetch.blocked("https://ginmill.test/specials") is None


def test_an_own_source_serves_it_again_by_itself():
    con = fresh_db()
    add(con, "kroft", "node/2", "reported", [(HALL, "venue_site", 1)])
    assert served(con, ["kroft"]) == set()
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('kroft', 'https://kroftkitchen.test/specials', 'kroftkitchen.test', 'venue_site', ?, 1, ?)",
                (QUOTE, ago(hours=1)))
    con.commit()
    assert served(con, ["kroft"]) == {"kroft"}, "the venue's own page is a source now: served, nothing else done"
    # a chain branch's row confirmed on its brand's page counts as own, as for chain offers
    add(con, "brand", "node/1", "reported", [(HALL, "venue_site", 1), ("https://brand.test/deals", "brand_site", 1)])
    assert served(con, ["brand"]) == {"brand"}


def test_owner_decisions_win_and_the_switch():
    con = fresh_db()
    add(con, "a", "node/1", "reported", [(HALL, "venue_site", 1)])
    add(con, "b", "node/3", "reported", [("https://ginmill.test/specials", "venue_site", 1)])
    overrides.decide(con, "a", "unserved", "test hold")
    overrides.decide(con, "a", "restore", None)
    assert served(con, ["a"]) == {"a"}, "the owner's latest word (restore) lifts the third-party hold"
    overrides.decide(con, "b", "unserved", "wrong")
    assert served(con, ["b"]) == set(), "an owner unserved decision still wins over an own source"
    add(con, "c", "node/1", "reported", [(HALL, "venue_site", 1)])
    try:
        own_source.ON = False
        assert served(con, ["c"]) == {"c"}, "ATLAS_THIRD_PARTY_LOCAL=0: served as before"
    finally:
        own_source.ON = True
    assert served(con, ["c"]) == set()


def _hold_page(con, url, vid, text, at):
    site_pages.save(con, url, f"<html><body><main><h1>Menu</h1><p>{text}</p><p>{'Fresh food daily. ' * 40}</p>"
                              f"</main></body></html>", src="watch", venue_id=vid, at=at)
    con.commit()


def test_own_source_job_adds_a_word_for_word_own_page_only():
    con = fresh_db()
    add(con, "match", "node/2", "reported", [(HALL, "venue_site", 1)])
    add(con, "other", "node/2", "reported", [(HALL, "venue_site", 1)])
    con.execute("UPDATE evidence SET quote='wednesday - all hot dogs $4.99' WHERE deal_id='other'")
    add(con, "old", "node/3", "reported", [(HALL, "venue_site", 1)])
    add(con, "owner", "node/2", "reported", [(HALL, "venue_site", 1)])
    overrides.decide(con, "owner", "unserved", "owner says no")
    add(con, "nosite", "node/1", "reported", [(HALL, "venue_site", 1)])
    _hold_page(con, "https://kroftkitchen.test/specials", "node/2", "Tuesday - Any Dog, plain side and   soda for $9.99!",
               ago(days=1))
    _hold_page(con, "https://ginmill.test/menu", "node/3", "Tuesday - any dog, plain side and soda for $9.99",
               ago(days=30))                                # too old to say what the venue states now
    _hold_page(con, HALL, "node/1", "Tuesday - any dog, plain side and soda for $9.99", ago(hours=1))
    dry = own_source.run(con, apply=False)
    v = {r["deal_id"]: r["verdict"] for r in dry["rows"]}
    assert v == {"match": "add", "other": "not_on_own_pages", "old": "no_own_pages", "owner": "owner_decision",
                 "nosite": "no_own_pages"}, v
    assert dry["added"] == 1 and served(con, ["match"]) == set(), "a dry run writes nothing"
    out = own_source.run(con, apply=True)
    assert out["added"] == 1
    e = con.execute("SELECT kind, page_confirmed FROM evidence WHERE deal_id='match' AND "
                    "url='https://kroftkitchen.test/specials'").fetchone()
    assert tuple(e) == ("venue_site", 1), e
    assert con.execute("SELECT status FROM deal_change WHERE old_deal_id='match'").fetchone()[0] == "own_source"
    assert served(con, ["match", "other", "old", "owner", "nosite"]) == {"match"}
    again = own_source.run(con, apply=True)
    assert again["held"] == 4 and again["added"] == 0, again       # (the owner-held row is counted, not touched)


def test_own_source_is_a_store_only_job():
    assert jobs.store_only_job(type("A", (), {"cmd": "own-source"})()) == "own-source"
    assert "own-source" in jobs.STORE_ONLY


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print("ok", name)
    print(f"{n}/{n} passed")
