"""Offline tests for the hold on doubt (2026-11-27; dealfinder/atlas/doubt.py, docs/DECISIONS.md "Hold on doubt").

A row the refresh itself doubts is held from serving: a first miss still open, a verdict of changed / gone / unclear not
applied, a rewrite the guard could not locate, a cited page that is dead. The hold is derived at read time
(tiers.load), never written to deal_override, and clears by itself when a later read confirms or rewrites the row.

No network (httpx MockTransport through the production fetch), no LLM, own temporary DB; no test depends on today's date.

    .venv/bin/python tests/atlas/test_hold_on_doubt.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_doubt_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_REFRESH_HOLD", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, doubt, refresh, site_pages, store, tiers, writer  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket


async def _no_dns(host):
    return None


lf._net_key = _no_dns
discover._extract_rows = lambda snips, *a, **k: ([], {"cost_usd": 0.0})

_n = [0]
QUOTE = "happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")


def page(offer="Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas"):
    return (f"<html><body><main><h1>The Gin Mill</h1><h2>Specials</h2><p>{offer}</p>{FILL}"
            f"<p>442 Amsterdam Ave, New York, NY 10024</p></main></body></html>")


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', 40.7845, -73.9775, ?, 'https://bar.test/', 'osm')",
                (store.cell_of(40.7845, -73.9775),))
    con.commit()
    return con


def add_deal(con, did="d1", url="https://bar.test/hh", verdict="present", how="quote", misses=0, confirmed=None):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'happy_hour', "
                "'[0,1,2,3,4]', '16:00', '19:00', 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01')",
                (did, "Happy hour Mon-Fri 4-7pm: $5 drafts", json.dumps([{"name": "drafts", "price": 5},
                                                                         {"name": "margaritas", "price": 7}])))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'bar.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, QUOTE))
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, confirmed_at) VALUES "
                "(?,?,?,?,?,?,?)", (did, url, verdict, how, misses, ago(days=1) if misses else None, confirmed or ago(hours=2)))
    tiers.write(con, did, "confirmed", [], {}, url, ago(hours=2))
    con.commit()


class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(404) if body is None else lf.httpx.Response(200, html=body)


def run(site):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        return refresh.run(due_only=False)
    finally:
        lf.client = real


def test_each_doubt_reason_and_what_is_not_held():
    con = fresh_db()
    cases = {
        "a_first": ("absent", "quote", 1, "open_miss"),
        "a_noverdict": ("expiring", "quote", 1, "open_miss"),
        "a_less": ("expiring", "kept:less_detail", 1, "open_miss"),
        "u_unclear": ("expiring", "kept:unclear", 1, "verdict_unapplied"),
        "u_invalid": ("expiring", "kept:changed_invalid", 1, "verdict_unapplied"),
        "u_dated": ("expiring", "kept:changed_dated", 1, "verdict_unapplied"),
        "u_split": ("expiring", "kept:changed_split", 1, "verdict_unapplied"),
        "u_together": ("expiring", "kept:together_hold", 1, "verdict_unapplied"),
        "x_dead": ("expiring", "kept:dead_page", 1, "dead_page"),
        "n_rotating": ("expiring", "kept:rotating", 1, None),
        "n_present": ("present", "quote", 0, None),
        "n_carried": ("present", "carried", 0, None),
    }
    for did, (v, how, m, _want) in cases.items():
        add_deal(con, did, f"https://bar.test/{did}", v, how, m)
    got = doubt.doubts(con, list(cases))
    assert got == {d: w for d, (_v, _h, _m, w) in cases.items() if w}, got
    served = tiers.load(con, list(cases))
    for did, (_v, _h, _m, want) in cases.items():
        if want:
            assert served[did]["tier"] == "unserved" and served[did]["hold"] == want and \
                f"hold:{want}" in served[did]["reasons"], (did, served[did])
        else:
            assert served[did]["tier"] != "unserved" and "hold" not in served[did], (did, served[did])
    assert tiers.load(con, ["a_first"], decay=False)["a_first"]["tier"] == "confirmed", "the stored tier is untouched"
    assert con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0] == 0, "not an owner decision"
    c = doubt.counts(con)
    assert (c["open_miss"], c["verdict_unapplied"], c["dead_page"], c["rewrite_unlocated"], c["total"]) == (3, 5, 1, 0, 9), c
    # (merge of #78) both figures: every doubted row, and those the hold keeps out of answers (an owner's unserve
    # already does for one of them)
    assert c["served_otherwise"]["total"] == 9, c
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES (?, 'u_split', 'node/1', "
                "'unserved', 'terms wrong', 'owner')", (ago(hours=1),))
    con.commit()
    c = doubt.counts(con)
    assert c["total"] == 9 and c["served_otherwise"]["total"] == 8 and c["served_otherwise"]["verdict_unapplied"] == 4, c
    line = refresh._hold_line(c)
    assert "9 doubted active rows" in line and "8 would otherwise be served" in line, line


def test_a_cited_page_answering_404_on_three_reads_holds_its_rows():
    con = fresh_db()
    add_deal(con, "old", "https://bar.test/gone", confirmed=ago(days=4))
    add_deal(con, "recent", "https://bar.test/gone2", confirmed=ago(hours=30))
    add_deal(con, "two", "https://bar.test/gone3", confirmed=ago(days=4))
    for u, checks in (("https://bar.test/gone", 5), ("https://bar.test/gone2", 5), ("https://bar.test/gone3", 2)):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checks) VALUES (?, 'venue', 'node/1', "
                    "'failed', 404, ?)", (u, checks))
    con.commit()
    assert doubt.doubts(con, ["old", "recent", "two"]) == {"old": "dead_page"}, \
        "confirmed within DEAD_H, or read fewer than DEAD_READS times: not yet"


def test_an_unverified_rewrite_holds_until_a_newer_record_settles_it():
    con = fresh_db()
    add_deal(con, "r1")
    t = writer.terms_of(con, "r1")
    writer.log_change(con, "r1", "rewritten", "refresh", t, t, "https://bar.test/r1")
    writer.log_change(con, "r1", "unverified", "refresh", t, t, "https://bar.test/r1",
                      reason="unlocated: days [1]: not stated for this offer on the page")
    assert doubt.doubts(con, ["r1"]) == {"r1": "rewrite_unlocated"}
    for status in ("merged", "dated_unverified", "flagged"):          # not a settlement
        writer.log_change(con, "r1", status, "refresh", t, t, "https://bar.test/r1")
        assert doubt.doubts(con, ["r1"]) == {"r1": "rewrite_unlocated"}, status
    writer.log_change(con, "r1", "repointed", "refresh", t, t, "https://bar.test/other")
    assert doubt.doubts(con, ["r1"]) == {}
    writer.log_change(con, "r1", "held", "refresh", t, t, "https://bar.test/r1", reason="days_erased")
    assert doubt.doubts(con, ["r1"]) == {"r1": "rewrite_unlocated"}
    con.execute("UPDATE deal_refresh SET verdict='expiring', how='kept:dead_page' WHERE deal_id='r1'")
    assert doubt.doubts(con, ["r1"]) == {"r1": "dead_page"}, "a dead page outranks the rewrite doubt"


def test_the_switch_turns_the_hold_off():
    con = fresh_db()
    add_deal(con, "a1", verdict="absent", misses=1)
    doubt.ON = False
    try:
        assert doubt.doubts(con, ["a1"]) == {} and tiers.load(con, ["a1"])["a1"]["tier"] == "confirmed"
        assert "off" in refresh._hold_line({})
    finally:
        doubt.ON = True


def test_held_rows_clear_by_themselves_when_a_later_read_confirms_them():
    # an expiring `kept:unclear` row and a `kept:dead_page` row: the page reads again with the offer, the matcher
    # confirms both, and both are served again with nothing written to clear them
    con = fresh_db()
    add_deal(con, "u1", "https://bar.test/hh", "expiring", "kept:unclear", 1)
    add_deal(con, "x1", "https://bar.test/hh2", "expiring", "kept:dead_page", 1)
    assert doubt.doubts(con, ["u1", "x1"]) == {"u1": "verdict_unapplied", "x1": "dead_page"}
    run(Site({"/hh": page(), "/hh2": page()}))
    assert doubt.doubts(con, ["u1", "x1"]) == {}
    served = tiers.load(con, ["u1", "x1"])
    assert all(t["tier"] != "unserved" for t in served.values()), served


def test_refresh_status_shows_rows_held_by_reason():
    con = fresh_db()
    add_deal(con, "a1", verdict="absent", misses=1)
    add_deal(con, "u1", "https://bar.test/u1", "expiring", "kept:unclear", 1)
    s = refresh.status(con)
    assert s["held_on_doubt"]["open_miss"] == 1 and s["held_on_doubt"]["verdict_unapplied"] == 1, s["held_on_doubt"]
    line = refresh.status_text(s)
    assert "held from serving on doubt: 2 doubted active rows (dead page 0, verdict not applied 1, rewrite not located 0, " \
        "open miss 1, still on page (absent twice, quote on the page: review of #88) 0, no stated offer 0, map gone 0, " \
        "map renamed 0, notice 0, terms the page does not state (row_terms) 0); of these 2 would otherwise be served" \
        in line, line


def test_review77_the_tiers_report_counts_held_rows_apart():
    con = fresh_db()
    add_deal(con, "a1", verdict="absent", misses=1)
    add_deal(con, "n1", "https://bar.test/n1")
    got = tiers.backfill(con, pages={}, fetch=False, dry_run=True)
    assert got["held_on_doubt"]["open_miss"] == 1 and got["held_on_doubt"]["total"] == 1, got.get("held_on_doubt")


def test_review77_only_an_unverified_rewrite_with_days_found_nowhere_holds_by_default():
    # (review of #77) on the 11-27 reads the other unverified kinds were right 27 times against 8 wrong
    con = fresh_db()
    reasons = {
        "k_days": ("unlocated: days [1, 3]: not stated for this offer on the page", True),
        "k_days_hours": ("unlocated: days [0]: not stated for this offer on the page; unlocated: hours 16:00-19:00: "
                         "not stated for this offer on the page (found near: '04:00 pm - 07:00 pm')", True),
        "k_days_near": ("unlocated: days [1, 2, 3, 4, 5]: not stated for this offer on the page (found near: "
                        "'tuesday-saturday')", False),
        "k_days_none": ("unlocated: days None: not stated for this offer on the page", False),
        "k_hours": ("unlocated: hours 10:30-20:00: not stated for this offer on the page (found near: '10:30 am')", False),
        "k_price": ("contradicted: price $2 for 'beer': the page prints another price beside it", False),
        "k_date": ("unlocated: valid_from 2026-05-17: not named by the quote", False),
    }
    for did, (why, _held) in reasons.items():
        add_deal(con, did, f"https://bar.test/{did}")
        t = writer.terms_of(con, did)
        writer.log_change(con, did, "rewritten", "refresh", t, t, f"https://bar.test/{did}")
        writer.log_change(con, did, "unverified", "refresh", t, t, f"https://bar.test/{did}", reason=why)
    con.commit()
    assert doubt.doubts(con, list(reasons)) == {d: "rewrite_unlocated" for d, (_w, h) in reasons.items() if h}
    doubt.ALL_UNVERIFIED = True
    try:
        assert doubt.doubts(con, list(reasons)) == {d: "rewrite_unlocated" for d in reasons}, "ATLAS_REFRESH_HOLD=all"
    finally:
        doubt.ALL_UNVERIFIED = False


def test_review77_owner_decisions_win_over_the_hold_both_ways():
    from dealfinder.atlas import overrides
    con = fresh_db()
    add_deal(con, "o1", "https://bar.test/o1", "absent", "quote", 1)
    add_deal(con, "o2", "https://bar.test/o2", "absent", "quote", 1)
    assert set(doubt.doubts(con, ["o1", "o2"])) == {"o1", "o2"}
    # unserved by the owner: the owner's reason, whatever the hold says
    overrides.decide(con, "o1", "unserved", "checked by hand")
    t = tiers.load(con, ["o1"])["o1"]
    assert t["tier"] == "unserved" and t.get("override") == "unserved" and t["src"] == "owner", t
    # restored by the owner after the doubt began: served again, the hold lifted
    overrides.decide(con, "o1", "restore", None)
    assert doubt.doubts(con, ["o1"]) == {} and tiers.load(con, ["o1"])["o1"]["tier"] != "unserved"
    assert doubt.counts(con)["total"] == 1, "o2 only"
    # a doubt that begins after the restore holds again (a newer miss)
    con.execute("UPDATE deal_refresh SET first_miss_at=? WHERE deal_id='o1'",
                ((datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds"),))
    assert doubt.doubts(con, ["o1"]) == {"o1": "open_miss"}
    assert con.execute("SELECT COUNT(*) FROM deal_override WHERE deal_id='o2'").fetchone()[0] == 0


def test_a_store_that_cannot_be_read_is_an_error_not_a_store_without_holds():
    """(2026-12-22) Only a missing table or column means "no holds"; a locked or damaged store raises, so no held row is
    served because its hold could not be read."""
    import sqlite3
    from dealfinder.atlas import not_deal, other_location, row_terms
    readers = (doubt.unpriced_holds, doubt.map_holds, row_terms.holds, not_deal.holds, other_location.holds)

    class Broken:
        def __init__(self, ex):
            self.ex = ex

        def execute(self, *a):
            raise self.ex
    env = {k: os.environ.get(k) for k in ("ATLAS_NOT_DEAL",)}
    os.environ.update(ATLAS_NOT_DEAL="1")
    try:
        for read in readers:
            for ex in (sqlite3.OperationalError("no such table: hold"), sqlite3.OperationalError("no such column: g.why")):
                assert read(Broken(ex), ["d1"]) == {}, read
            for ex in (sqlite3.OperationalError("database is locked"), sqlite3.OperationalError("disk I/O error"),
                       sqlite3.DatabaseError("database disk image is malformed")):
                try:
                    got = read(Broken(ex), ["d1"])
                except sqlite3.Error as e:
                    assert e is ex
                else:
                    raise AssertionError((read.__module__, read.__name__, str(ex), got))
    finally:
        for k, v in env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_a_deal_only_on_days_the_venues_own_site_calls_closed_is_held():
    """"$3 drafts on Tuesdays" on a site whose hours say "Tuesday: closed": the site contradicts itself, not served
    until the hours or the deal's days change. Hours in doubt (another room's, a bike shop's) or the map's hold nothing."""
    con = fresh_db()
    add_deal(con, "d1")

    def held(days, start="16:00", once=None, **mark):
        con.execute("UPDATE deals SET days=?, start_time=?, valid_from=?, valid_to=?", (days, start, once, once))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('hours:node/1', ?)", (json.dumps(mark),))
        con.commit()
        return doubt.doubts(con, ["d1"]).get("d1")
    site = {"src": "site", "url": "u", "at": ago(days=1), "closed": [0, 1], "closed_own": True}
    assert held("[1]", **site) == held("[0, 1]", None, **site) == "closed_day"
    assert doubt.counts(con)["closed_day"] == 1 and "closed day 1" in refresh._hold_line(doubt.counts(con))
    assert tiers.load(con, ["d1"])["d1"]["tier"] == "unserved"
    assert held("[1]", **{**site, "src": "osm", "agree": "site"}) == "closed_day", "the map's hours, backed by the site"
    assert held("[1, 2]", **site) is None, "one open day left: the answer names that one (rank.open_days_only)"
    assert held(None, **site) is None, "no days stated"
    assert held("[1]", "00:00", **site) is None, "after midnight: the evening before"
    assert held("[1]", once="2026-12-22", **site) is None, "a dated event keeps its date"
    assert held("[1]", **{**site, "src": "site_doubt", "doubt": True}) is None
    assert held("[1]", src="osm", closed=[1], closed_own=True) is None, "the map alone"
    assert held("[1]", **{**site, "closed_own": None}) is None, "a list read before the page's other hours counted"
    assert held("[1]", **site) == "closed_day"
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, by) VALUES (?, 'd1', 'node/1', 'restore', "
                "'owner')", (ago(hours=2),))
    assert held("[1]", **{**site, "at": ago(hours=1)}) is None, "an owner's restore outlasts the next read of the hours"
    con.execute("DELETE FROM deal_override")
    assert held("[1]", **{**site, "closed": [0]}) is None, "the hours changed: the hold is gone"


SPAM = "<html><body><h1>Situs slot gacor</h1>" + "".join(
    f"<p>Daftar slot online {i}, judi dan togel resmi nomor {i}, deposit pulsa tanpa potongan {i} hari ini.</p>" for i in range(20)) + "</body></html>"


def test_a_page_is_hijacked_only_when_nothing_of_the_restaurant_is_left():
    from dealfinder.atlas import layers
    assert layers.hijacked("canadian betting sites: casino bonus, deposit today")
    assert layers.hijacked("jovis 金刚王者信用 儿童游乐设备厂家"), "one foreign phrase is enough"
    assert not layers.hijacked("our tavern menu. order a slot gacor togel casino deposit"), "spam hidden in its own page"
    assert not layers.hijacked("casino night on friday, casino games"), "one word, however often"
    assert not layers.hijacked("steakburgers at the oyo hotel & casino. pay with bitcoin"), "two words"
    assert not layers.hijacked("") and not layers.hijacked(None)


def test_a_hijacked_page_holds_its_deals_until_it_reads_normally_again():
    con = fresh_db()
    add_deal(con, "here")
    add_deal(con, "there", "https://bar.test/menu")
    held = lambda: doubt.doubts(con, ["here", "there"])
    site = Site({"/hh": page(), "/menu": page()})
    run(site)
    assert not held(), held()
    # the page a deal cites: that deal only, and it is neither missed nor retired
    outcome = lambda: con.execute("SELECT outcome FROM page_watch WHERE url='https://bar.test/hh'").fetchone()[0]
    for spam in ("<html><body><p>Situs slot gacor, judi togel</p></body></html>", SPAM, SPAM):
        site.pages["/hh"] = spam
        run(site)
        assert (outcome() == "thin") == (len(spam) < 100), outcome()       # (a short page too)
        assert held() == {"here": "hijacked"}, held()
    assert tiers.load(con, ["here"])["here"]["tier"] == "unserved"
    assert con.execute("SELECT misses FROM deal_refresh WHERE deal_id='here'").fetchone()[0] == 0
    assert "hijacked site 1" in refresh._hold_line(doubt.counts(con))
    site.pages["/hh"] = page()
    run(site)
    assert not held(), held()
    # the home page: every deal of the site, also one on a page that still reads normally
    site_pages.save(con, "https://bar.test/", SPAM, "identity", "node/1")
    assert held() == {"here": "hijacked", "there": "hijacked"}, held()
    site_pages.save(con, "https://bar.test/", page(), "identity", "node/1")
    assert not held(), held()
    # a mark on another home address of the site, one that may never be read again, goes too; a cited page's mark stays
    for u in ("http://www.bar.test/", "https://bar.test/hh", "https://other.test/"):
        site_pages.note_hijack(con, u, "slot gacor togel casino", "2026-12-25T00:00:00+00:00")
    assert held() == {"here": "hijacked", "there": "hijacked"}, held()
    site_pages.save(con, "https://bar.test/", page(), "identity", "node/1")
    assert held() == {"here": "hijacked"}, held()
    assert con.execute("SELECT 1 FROM meta WHERE k='hijacked:https://other.test/'").fetchone(), "another site's mark stays"


def test_home_pages_saved_before_the_rule_are_judged_once():
    from dealfinder.atlas import layers
    con = fresh_db()
    add_deal(con, "d1")
    site_pages.save(con, "https://bar.test/", SPAM, "identity", "node/1")
    con.execute("DELETE FROM meta WHERE k LIKE 'hijack%'")
    assert not doubt.doubts(con, ["d1"])
    con.commit()
    judge, locked = layers.hijacked, []
    layers.hijacked = lambda t: locked.append(con.in_transaction) or judge(t)
    try:
        site_pages.enrol(con)
    finally:
        layers.hijacked = judge
    assert locked and not any(locked), "the scan holds no write lock"
    assert doubt.doubts(con, ["d1"]) == {"d1": "hijacked"}
    con.execute("DELETE FROM meta WHERE k LIKE 'hijacked:%'")
    site_pages.note_saved(con)
    assert not doubt.doubts(con, ["d1"]), "the same rule is not run over them twice"


def test_the_first_read_verdict_and_the_guard_modes_are_gone():
    assert not hasattr(refresh, "FIRST_READ") and not hasattr(refresh, "first_read_due")
    assert not hasattr(writer, "REWRITE_GUARD")


if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
            failed += 1
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
