"""Offline tests for the venue's other pages before a retirement (atlas/siblings.py, refresh.sibling_gate,
writer.repoint; docs/DECISIONS.md 2026-11-24 "Sibling pages before a retirement").

The 2026-11-24 morning retired 5 still-offered deals the same way: the deal cited a home page whose specials widget
lists only the coming days, the verdict said "gone", and the venue's own specials page still stated the offer.

No network: pages are served by an httpx MockTransport through the production fetch (watch.fetch -> verify._get).
No LLM: the verdict is faked. Own temporary DB.

    .venv/bin/python tests/atlas/test_siblings.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import sys
import tempfile
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_siblings_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_PAGE_SET"] = "0"   # (2026-11-27) these tests exercise the old snippet + verdict gate (atlas/page_set.py is on by default)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket       # nothing below may open a connection (the mock transport needs none)

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, siblings, store, tiers, watch  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket


async def _no_dns(host):         # (review of #65) the /24 key resolved beaver.test through the system resolver
    return None


lf._net_key = _no_dns

LAT, LON = 32.7480, -117.1290                # North Park, San Diego
_n = [0]
FILL = ("<p>Our brewers are experienced, love trying new styles and are strict on quality. We have fun in what we do, "
        "and we hope this shows in our locations. We truly grew organically, and all our owners work at the brewery "
        "every day. We've never taken on investors, so we answer to no one but our customers.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")
QUOTE = "$2 off select pints from 12pm-2pm!"


def today_local() -> date:
    return discover._local_today(LAT, LON).date()


def head(d: date) -> str:
    sfx = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{d.strftime('%A').lower()} {d.strftime('%B').lower()} {d.day}{sfx}"


def widget(days: list[date], lines: dict[int, str]) -> str:
    """A SpotHopper-style specials list: a dated head per coming day and the day's lines."""
    out = ["<h2>specials</h2>"]
    for d in days:
        out.append(f"<div><h4>{head(d)}</h4><p>{lines.get(d.weekday(), '')}</p></div>")
    return "".join(out)


def home(extra: str = "") -> str:
    return (f"<html><body><main><h1>Belching Beaver Tasting Room</h1><h2>Specials</h2><p>check them out</p>{extra}"
            f"{FILL}<p>4223 30th St, San Diego, CA 92104</p></main></body></html>")


def specials(lines: str) -> str:
    return (f"<html><body><main><h1>Belching Beaver Tasting Room</h1>{lines}{FILL}"
            f"<p>4223 30th St, San Diego, CA 92104</p></main></body></html>")


class Site:
    def __init__(self, pages):
        self.pages, self.log = dict(pages), []

    def handler(self, req):
        self.log.append(req.url.path)
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        if body is None:
            return lf.httpx.Response(404)
        return lf.httpx.Response(200, html=body)


def with_site(site, fn):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        return fn()
    finally:
        lf.client = real


VERDICT = {"answer": "gone", "calls": []}


def fake_verdicts(venue, url, rows, text, kind, today):
    VERDICT["calls"].append([r["deal_id"] for r in rows])
    return {r["deal_id"]: {"verdict": VERDICT["answer"], "quote": "", "note": "test", "new": None} for r in rows}, \
        {"cost_usd": 0.001}


refresh.ask_verdicts = fake_verdicts
discover._extract_rows = lambda snips, *a, **k: ([], {"cost_usd": 0.0})


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    VERDICT.update(answer="gone", calls=[])
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/1', 'Belching Beaver Tasting Room', 'belching beaver tasting room', 'bar', ?, ?, ?, "
                "'https://beaver.test/', 'osm')", (LAT, LON, store.cell_of(LAT, LON)))
    con.commit()
    return con


def add_deal(con, did, url, quote, title, days=None, start="12:00", end="14:00", valid_to=None, items=None):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed, valid_to) VALUES (?, 'venue', 'node/1', ?, ?, "
                "'special', ?, ?, ?, 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01', ?)",
                (did, title, json.dumps(items or [{"name": "select pints", "price": None}]),
                 json.dumps(days) if days else None, start, end, valid_to))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'beaver.test', 'venue_site', ?, 1, '2026-11-01')", (did, url, quote))
    con.commit()


def run(site):
    return with_site(site, lambda: refresh.run(due_only=False))


def two_mornings(con, site):
    """Morning 1 (first miss), then a later morning (second miss -> gate)."""
    run(site)
    then = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()
    return run(site)


def state(con, did):
    d = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0]
    r = dict(con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone())
    return d, r


def friday_after(t: date) -> date:
    return t + timedelta(days=(4 - t.weekday()) % 7 or 7)


def spec_site(t):
    """Home page with an empty specials widget; the specials page lists the coming days, Friday's line included."""
    fri = friday_after(t)
    days = [fri - timedelta(days=2), fri - timedelta(days=1), fri]
    sp = specials(widget(days, {fri.weekday(): QUOTE, (fri - timedelta(days=2)).weekday(): "$2 off select pints 3pm-5pm!"}))
    return Site({"/": home(), "/specials": sp, "/beer": specials("<p>our beer list: no worries ipa, peanut butter stout</p>")})


# ---------------------------------------------------------------------------------------------- pure helpers
def test_quote_core_and_canon_url():
    assert siblings.quote_core("nov 19 6:00 pm $4 thirsty thursdays") == "$4 thirsty thursdays"
    assert siblings.quote_core("thursday, november 26 $4 thirsty thursdays") == "$4 thirsty thursdays"
    assert siblings.quote_core("$4 thirsty thursdays") is None
    assert siblings.canon_url("https://www.Beaver.test/specials/") == siblings.canon_url("http://beaver.test/specials")


def test_candidates_are_the_venues_known_pages_of_the_cited_site():
    con = fresh_db()
    for u, o, st in (("https://beaver.test/", "unchanged_hash", 200), ("https://www.beaver.test/specials/", "new", 200),
                     ("https://beaver.test/menu", "failed", 404), ("https://beaver.test/events", "refused", 403),
                     ("https://other.test/specials", "new", 200)):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status) VALUES (?, 'venue', 'node/1', ?, ?)", (u, o, st))
    con.execute("INSERT INTO watch_subpage (url, site, parent, owner) VALUES ('https://beaver.test/happy-hour', 'beaver.test', "
                "'https://beaver.test/', 'node/1')")
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome) VALUES ('https://beaver.test/x', 'venue', 'node/2', 'new')")
    con.commit()
    got = [c["url"] for c in siblings.candidates(con, "node/1", "https://www.beaver.test")]
    assert got == ["https://beaver.test/happy-hour", "https://www.beaver.test/specials/"], got


# ---------------------------------------------------------------------------------------------- the morning gate
def test_a_gone_verdict_on_a_widget_home_page_keeps_the_offer_its_specials_page_states_and_cites_it_there():
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    add_deal(con, "d2", "https://beaver.test/specials", "$2 off select pints 3pm-5pm!", "$2 off select pints, 3-5pm",
             days=None, start="15:00", end="17:00")
    site = spec_site(t)
    out = two_mornings(con, site)
    st, r = state(con, "d1")
    assert st == "active" and r["verdict"] == "present" and r["how"] == "sibling:quote", (st, r)
    assert r["url"] == "https://beaver.test/specials" and r["misses"] == 0, r
    assert out["siblings"]["found"] == 1 and out["siblings"]["repointed"] == 1 and out["siblings"]["pages_fetched"] == 0, \
        out["siblings"]
    ev = dict(con.execute("SELECT url, page_confirmed FROM evidence WHERE deal_id='d1'").fetchall())
    assert ev == {"https://beaver.test/": 0, "https://beaver.test/specials": 1}, ev
    assert tiers.cited([dict(x) for x in con.execute("SELECT * FROM evidence WHERE deal_id='d1' ORDER BY page_confirmed DESC")])["url"] \
        == "https://beaver.test/specials"
    ch = con.execute("SELECT status, url, reason FROM deal_change WHERE old_deal_id='d1' ORDER BY at").fetchall()
    assert [c[0] for c in ch] == ["repointed"] and "found on the venue's page" in ch[0][2], [tuple(c) for c in ch]
    assert con.execute("SELECT COUNT(*) FROM deal_field WHERE deal_id='d1' AND url='https://beaver.test/specials'").fetchone()[0]
    assert not con.execute("SELECT 1 FROM refresh_retirement WHERE deal_id='d1'").fetchone(), "nothing retired"
    assert site.log.count("/specials") == 2, "the sibling text is the run's own read: no second request"
    # the next morning reads the specials page for it: confirmed there, its link kept
    out3 = run(site)
    st, r = state(con, "d1")
    assert st == "active" and r["url"] == "https://beaver.test/specials" and r["verdict"] == "present", r
    assert out3["deals"]["confirmed"].get("quote", 0) + out3["deals"]["confirmed"].get("carried", 0) >= 2, out3["deals"]


def test_the_off_switches_retire_it_as_before():
    con = fresh_db()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    add_deal(con, "d2", "https://beaver.test/specials", "$2 off select pints 3pm-5pm!", "$2 off select pints, 3-5pm",
             start="15:00", end="17:00")
    refresh.SIBLINGS = False
    try:
        two_mornings(con, spec_site(today_local()))
    finally:
        refresh.SIBLINGS = True
    st, r = state(con, "d1")
    assert st == "expired" and r["verdict"] == "expired", (st, r)
    assert con.execute("SELECT verdict FROM refresh_retirement WHERE deal_id='d1'").fetchone()[0] == "gone"


def test_a_known_page_not_read_this_run_is_read_once_at_the_gate():
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    con.execute("INSERT INTO watch_subpage (url, site, parent, owner) VALUES ('https://beaver.test/specials', "
                "'beaver.test', 'https://beaver.test/', 'node/1')")
    con.commit()
    site = spec_site(t)
    run(site)
    assert site.log.count("/specials") == 0, "a subpage nobody watches is not read on a first miss"
    then = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=?", (then, then))
    con.commit()
    out = run(site)
    st, r = state(con, "d1")
    assert st == "active" and r["url"] == "https://beaver.test/specials", (st, r)
    assert site.log.count("/specials") == 1 and out["siblings"]["pages_fetched"] == 1, (site.log, out["siblings"])
    assert con.execute("SELECT outcome FROM page_watch WHERE url='https://beaver.test/specials'").fetchone()[0] == "linked", \
        "enrolled, so the next morning reads it"


def test_a_facts_match_or_an_ended_offer_on_another_page_is_not_kept():
    con = fresh_db()
    t = today_local()
    # the menu prints "$15 pitchers" (a regular price); the game-day offer said "$15 michelob ultra & bud light pitchers"
    add_deal(con, "d1", "https://beaver.test/", "eagles vs steelers sunday $15 michelob ultra & bud light pitchers",
             "$15 Michelob Ultra and Bud Light pitchers, game day", days=[6],
             items=[{"name": "michelob ultra pitcher", "price": 15}])
    add_deal(con, "d2", "https://beaver.test/specials", QUOTE, "$2 off select pints, 12pm-2pm", days=[4],
             valid_to=(t - timedelta(days=2)).isoformat())
    con.execute("UPDATE evidence SET url='https://beaver.test/' WHERE deal_id='d2'")
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status) VALUES ('https://beaver.test/menu', 'venue', "
                "'node/1', 'new', 200)")
    con.commit()
    site = spec_site(t)
    site.pages["/menu"] = specials("<p>drinks</p><p>pitchers: michelob ultra $15, bud light $15</p>")
    two_mornings(con, site)
    assert state(con, "d1")[0] == "expired", "a facts match on a page it was never read from does not keep it"
    assert state(con, "d2")[0] == "expired", "an offer whose own end date passed is never kept elsewhere"


def test_a_thin_sibling_confirms_without_moving_the_link():
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    fri = friday_after(t)
    nav = "".join(f"<nav><a href='/{x}'>{x}</a></nav>" for x in ("home", "beer", "events", "specials", "store"))
    filler = "<footer>" + FILL + "</footer>"
    thin = (f"<html><body>{nav}<h4>{head(fri - timedelta(days=1))}</h4><p>3pm</p><h4>{head(fri)}</h4>"
            f"<p>{QUOTE}</p>{filler}</body></html>")
    con.execute("INSERT INTO watch_subpage (url, site, parent, owner) VALUES ('https://beaver.test/specials', "
                "'beaver.test', 'https://beaver.test/', 'node/1')")
    con.commit()
    site = spec_site(t)
    site.pages["/specials"] = thin
    out = two_mornings(con, site)
    st, r = state(con, "d1")
    assert st == "active" and r["url"] == "https://beaver.test/" and r["how"] == "sibling_kept:quote", (st, r, out["siblings"])
    assert con.execute("SELECT status FROM deal_change WHERE old_deal_id='d1'").fetchone()[0] == "sibling_confirmed"


def test_reeval_finds_a_retired_offer_on_the_venues_other_page_and_cites_it_there():
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='d1'")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, misses, checked_at, reason) VALUES ('d1', "
                "'https://beaver.test/', 'expired', 2, ?, 'quote_gone; normalised=no; facts=none')", (store.now_iso(),))
    con.execute("INSERT INTO meta VALUES ('rej:d1', 'refresh_absent:gone')")
    con.execute("INSERT INTO refresh_retirement (deal_id, retired_at, url, rule, reason, verdict) VALUES ('d1', ?, "
                "'https://beaver.test/', 'quote_gone', 'x', 'gone')", (store.now_iso(),))
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status) VALUES ('https://beaver.test/specials', "
                "'venue', 'node/1', 'unchanged_hash', 200)")
    con.commit()
    site = spec_site(t)
    pages = TMP / f"pages{_n[0]}.sqlite"
    pc = sqlite3.connect(pages)
    pc.execute("CREATE TABLE page (url TEXT PRIMARY KEY, text TEXT)")
    for p in ("/", "/specials"):
        pc.execute("INSERT INTO page VALUES (?,?)", ("https://beaver.test" + p, site.pages[p]))
    pc.commit()
    dry = refresh.reevaluate(con, pages=str(pages), use_llm=False)
    assert [d["action"] for d in dry["decisions"]] == ["restore_present"], dry["decisions"]
    assert "found on the venue's page https://beaver.test/specials" in dry["decisions"][0]["why"]
    assert state(con, "d1")[0] == "expired", "a dry run writes nothing"
    out = refresh.reevaluate(con, pages=str(pages), use_llm=False, apply=True)
    st, r = state(con, "d1")
    assert st == "active" and r["url"] == "https://beaver.test/specials" and out["repointed"] == 1, (st, r, out)
    rs = con.execute("SELECT text_from, excerpt FROM refresh_restoration WHERE deal_id='d1'").fetchone()
    assert rs[0] == "sibling:run" and QUOTE.lower() in zlib.decompress(rs[1]).decode(), rs[0]


def test_review65_a_past_dated_page_is_never_a_sibling():
    t = date(2026, 11, 24)
    assert siblings.past_dated_url("https://gossipgrill.com/event/thirsty-thursdays-2-2-2/2026-11-19/", t)
    assert siblings.past_dated_url("https://poplarstreetpub.com/about/news-reviews/2024/01/19/pizza-night!/", t)
    assert siblings.past_dated_url("https://x.test/blog/2026/09/happy-hour", t)
    assert not siblings.past_dated_url("https://x.test/event/trivia/2026-11-26/", t), "an upcoming date"
    assert not siblings.past_dated_url("https://x.test/blog/2026/11/happy-hour", t), "this month"
    assert not siblings.past_dated_url("https://x.test/san-diego-x-happy-hours-specials", t)
    con = fresh_db()
    old = (date.today() - timedelta(days=5)).isoformat()
    for u in ("https://beaver.test/specials", f"https://beaver.test/event/pint-night/{old}/"):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status) VALUES (?, 'venue', 'node/1', 'new', 200)", (u,))
    con.commit()
    assert [c["url"] for c in siblings.candidates(con, "node/1", "https://beaver.test/")] == ["https://beaver.test/specials"]


def test_review65_the_fetch_caps_hold_across_a_venues_pages_and_count_every_request():
    st = refresh.sib_fetch_state()
    # two `gone` pages of one venue: 2 reads in all, not 2 a page; a page tried once is not asked again
    assert refresh._sib_plan(st, "v1", "https://a.test/specials", True)
    assert not refresh._sib_plan(st, "v1", "https://www.a.test/specials/", True), "the same page"
    assert refresh._sib_plan(st, "v1", "https://a.test/events", True)
    assert not refresh._sib_plan(st, "v1", "https://a.test/menu", True), "the venue's 2 are used"
    assert not refresh._sib_plan(st, "v2", "https://b.test/menu", False), "no fetch: never planned"
    n = 0
    for i in range(200):
        n += refresh._sib_plan(st, f"w{i}", f"https://w{i}.test/x", True)
    # (2026-11-27, "Pacing limits removed") no run cap by default: every venue gets its own (per-venue cap above holds)
    assert n == 200 and st["asked"] == 202, (n, st["asked"])
    saved = siblings.FETCH_RUN_CAP
    siblings.FETCH_RUN_CAP = 60          # an operator's hand bound still binds, counting every request
    try:
        st2, n2 = refresh.sib_fetch_state(), 0
        for i in range(200):
            n2 += refresh._sib_plan(st2, f"w{i}", f"https://w{i}.test/x", True)
        assert n2 == 60 and st2["asked"] == 60, (n2, st2["asked"])
    finally:
        siblings.FETCH_RUN_CAP = saved
    # the morning gate shares one state across pages: a venue with two gone pages asks for its sibling once
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    add_deal(con, "d3", "https://beaver.test/beer", "$1 off growler fills all day sunday", "$1 off growler fills, Sundays",
             days=[6], start=None, end=None, items=[{"name": "growler fills", "price": None}])
    con.execute("UPDATE evidence SET url='https://beaver.test/beer' WHERE deal_id='d3'")
    for u in ("https://beaver.test/specials", "https://beaver.test/about", "https://beaver.test/news"):
        con.execute("INSERT INTO watch_subpage (url, site, parent, owner) VALUES (?, 'beaver.test', 'https://beaver.test/', "
                    "'node/1')", (u,))
    con.commit()
    site = spec_site(t)
    site.pages["/about"] = specials("<p>our story</p>")
    site.pages["/news"] = specials("<p>new taproom opening</p>")
    run(site)
    then = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=?", (then, then))
    con.commit()
    site.log.clear()
    out = run(site)
    asked = [p for p in site.log if p in ("/specials", "/about", "/news")]
    assert len(asked) == siblings.FETCH_PER_VENUE and len(asked) == len(set(asked)), (site.log, out.get("siblings"))
    assert out["siblings"]["pages_gone"] == 2, out["siblings"]      # both pages went to the gate: 2 reads, not 4
    assert state(con, "d1")[0] == "active", "found on the specials page, read once"


def test_review65_reeval_does_not_reopen_a_changed_retirement_on_another_page():
    con = fresh_db()
    t = today_local()
    add_deal(con, "d1", "https://beaver.test/", QUOTE, "$2 off select pints, 12pm-2pm", days=[4])
    con.execute("UPDATE deals SET status='expired' WHERE deal_id='d1'")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, misses, checked_at, reason) VALUES ('d1', "
                "'https://beaver.test/', 'expired', 2, ?, 'quote_gone')", (store.now_iso(),))
    con.execute("INSERT INTO meta VALUES ('rej:d1', 'refresh_absent:changed')")
    con.execute("INSERT INTO refresh_retirement (deal_id, retired_at, url, rule, reason, verdict) VALUES ('d1', ?, "
                "'https://beaver.test/', 'quote_gone', 'x', 'changed')", (store.now_iso(),))
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status) VALUES ('https://beaver.test/specials', "
                "'venue', 'node/1', 'unchanged_hash', 200)")
    con.commit()
    site = spec_site(t)
    pages = TMP / f"pages{_n[0]}.sqlite"
    pc = sqlite3.connect(pages)
    pc.execute("CREATE TABLE page (url TEXT PRIMARY KEY, text TEXT)")
    for p in ("/", "/specials"):
        pc.execute("INSERT INTO page VALUES (?,?)", ("https://beaver.test" + p, site.pages[p]))
    pc.commit()
    out = refresh.reevaluate(con, pages=str(pages), use_llm=False)
    assert out["sibling_pages"] >= 1 and not any("found on the venue's page" in (d.get("why") or "")
                                                 for d in out["decisions"]), out["decisions"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("PASS", fn.__name__)
            ok += 1
        except Exception:
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print(f"{ok}/{len(fns)} passed")
    sys.exit(0 if ok == len(fns) else 1)
