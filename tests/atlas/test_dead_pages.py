"""Offline tests for re-pointing rows held on a dead cited page (atlas/dead_pages.py, `jobs repoint-dead`, the step in
refresh.run; docs/DECISIONS.md 2026-11-27 "Dead cited pages re-pointed by quote").

Invented chain and pages; every time is fixed (the run's `now` is passed in), so no test depends on the day it runs.
No network (sockets refused), no LLM. Own temporary DB.

    .venv/bin/python tests/atlas/test_dead_pages.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import io
import json
import os
import socket
import sys
import tempfile
import zlib
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_dead_pages_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_REPOINT_DEAD", None)
sys.path.insert(0, str(ROOT))


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket
socket.getaddrinfo = _no_socket

from dealfinder.atlas import dead_pages, doubt, jobs, store  # noqa: E402

NOW = "2031-03-07T15:00:00+00:00"
T = datetime.fromisoformat(NOW)
SITE = "tacotest.example"
DEAD = f"https://{SITE}/locations/riverside"
HOME = f"https://{SITE}/"
QUOTE = "join us for draft beer and cocktail specials every weekday from 3-5pm."
FILLER = ("tacotest - tacos, burgers and shakes since 1999. order now catering and events. our menu has tacos, "
          "burgers, salads and shakes, made fresh daily at every location. ")


def iso(dt):
    return dt.isoformat(timespec="seconds")


_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    for vid, name, lat, lon, addr in (("node/1", "Taco Test - Riverside", 41.8835, -87.6380, "150 N Riverside Plaza"),
                                      ("node/2", "Taco Test - Lake", 41.8856, -87.6620, "1352 W Lake St")):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell, website, addr, "
                    "source) VALUES (?,?,?,?,?,?,?,?,?,?,'osm')", (vid, name, store.norm(name), "taco test", "restaurant",
                                                                    lat, lon, store.cell_of(lat, lon), HOME, addr))
    return con


def held_row(con, did="hh1", quote=QUOTE, title="Weekday 3-5pm happy hour on draft beer and cocktail specials"):
    """A row whose cited page answered 404 on its last 3 reads and that was last confirmed 10 days ago."""
    old = iso(T - timedelta(days=10))
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, "
                "trust, status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, '[]', "
                "'happy_hour', '[0, 1, 2, 3, 4]', '15:00', '17:00', 'confirmed', 'active', ?, ?, ?)",
                (did, title, old, old, old))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, ?, 'venue_site', ?, 1, ?)", (did, DEAD, SITE, quote, old))
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, confirmed_at, checked_at) VALUES "
                "(?, ?, ?, 'expiring', 'kept:dead_page', ?, ?)", (did, DEAD, old, old, iso(T - timedelta(hours=5))))
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, status, outcome, checked_at, checks) VALUES "
                "(?, 'venue', 'node/1', 404, 'failed', ?, 4)", (DEAD, iso(T - timedelta(hours=5))))
    con.execute("INSERT INTO deal_tier (deal_id, tier, page_checked, src, rule_v, at) VALUES (?, 'stated', ?, 'page', "
                "10, ?)", (did, old, old))
    con.commit()


def page(con, url, text, owner=None, read=None, watched=True):
    read = read or iso(T - timedelta(hours=6))
    con.execute("INSERT OR REPLACE INTO site_page (url, site, role, venue_id, text, chars, read_at, src, status) VALUES "
                "(?, ?, 'other', ?, ?, ?, ?, 'watch', 'ok')",
                (url, SITE, owner, zlib.compress(text.encode()), len(text), read))
    if watched:
        con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, status, outcome, checked_at, changed_at, "
                    "checks) VALUES (?, 'venue', ?, 200, 'unchanged_hash', ?, ?, 5)",
                    (url, owner or "node/2", read, iso(T - timedelta(days=20))))
    con.commit()


def test_a_dead_page_row_moves_to_a_live_page_of_the_site_that_carries_its_quote():
    con = fresh_db()
    held_row(con)
    # (review of #79) a dead BRANCH page may mean the branch closed: the chain's home page stating the offer "at all
    # locations" is not enough unless it names this branch (Pink Taco's DC page is dead and its home page shows only
    # Boston). Held, reason branch_not_named
    page(con, HOME, FILLER * 3 + "happy hour " + QUOTE.upper() + " available at all locations. " + FILLER * 2,
         owner="node/2")                         # the chain's home page, held under another branch's record
    no = dead_pages.repoint(con, apply=True, now=NOW)
    assert no["repointed"] == 0 and no["why_not"] == {"branch_not_named": 1}, no
    assert doubt.doubts(con, ["hh1"], NOW) == {"hh1": "dead_page"}
    assert dead_pages.branch_words({"name": "Taco Test - Riverside", "addr": "150 N Riverside Plaza"}, DEAD) == \
        {"riverside"}
    page(con, HOME, FILLER * 3 + "happy hour " + QUOTE.upper() + " available at all locations. our locations: "
         "riverside, lake. " + FILLER * 2, owner="node/2")      # ... and the same page listing the branch
    assert doubt.doubts(con, ["hh1"], NOW) == {"hh1": "dead_page"}
    dry = dead_pages.repoint(con, apply=False, now=NOW)
    assert dry["held_dead"] == 1 and dry["repointed"] == 1, dry
    assert con.execute("SELECT url FROM deal_refresh WHERE deal_id='hh1'").fetchone()[0] == DEAD, "a dry run writes"
    out = dead_pages.repoint(con, apply=True, now=NOW)
    assert out["repointed"] == 1, out
    r = con.execute("SELECT url, verdict, how FROM deal_refresh WHERE deal_id='hh1'").fetchone()
    assert tuple(r) == (HOME, "present", "sibling:quote"), tuple(r)
    ev = {u: (q, c) for u, q, c in con.execute("SELECT url, quote, page_confirmed FROM evidence WHERE deal_id='hh1'")}
    assert ev[HOME] == (QUOTE, 1) and ev[DEAD][1] == 0, ev
    ch = con.execute("SELECT status, reason FROM deal_change WHERE old_deal_id='hh1'").fetchone()
    assert ch[0] == "repointed" and "is dead" in ch[1] and DEAD in ch[1], tuple(ch)
    assert doubt.doubts(con, ["hh1"], NOW) == {}, "the hold clears"
    assert dead_pages.repoint(con, apply=True, now=NOW)["held_dead"] == 0


def test_only_the_quote_word_for_word_on_a_fresh_live_page_not_another_branch():
    con = fresh_db()
    held_row(con)
    # the offer in other words (facts only): not enough
    page(con, HOME, FILLER * 3 + "happy hour: draft beer & cocktail specials, weekdays 3pm to 5pm. " + FILLER * 2)
    # the quote on another branch's own location page
    other = f"https://{SITE}/locations/lake"
    page(con, other, FILLER * 3 + "lake street 1352 w lake st. " + QUOTE + " " + FILLER * 2, owner="node/2")
    # the quote on a page read 10 days ago
    stale = f"https://{SITE}/happy-hour"
    page(con, stale, FILLER * 3 + QUOTE + " " + FILLER * 2, read=iso(T - timedelta(days=10)))
    # the quote on a page that now answers 404
    gone = f"https://{SITE}/specials"
    page(con, gone, FILLER * 3 + QUOTE + " " + FILLER * 2)
    con.execute("UPDATE page_watch SET status=404, outcome='failed' WHERE url=?", (gone,))
    con.commit()
    out = dead_pages.repoint(con, apply=True, now=NOW)
    assert out["repointed"] == 0 and out["left"] == 1, out
    why = out["why_not"]
    assert why.get("quote_not_on_page") == 1 and why.get("other_branch_page") == 1, why
    assert why.get("no_fresh_text") == 1 and why.get("not_alive") == 1, why
    assert doubt.doubts(con, ["hh1"], NOW) == {"hh1": "dead_page"}
    # a quote too short to stand for the offer is not matched anywhere
    con2 = fresh_db()
    held_row(con2, quote="$5 drafts")
    page(con2, HOME, FILLER * 3 + "$5 drafts " + FILLER * 2)
    assert dead_pages.repoint(con2, apply=True, now=NOW)["why_not"] == {"quote_too_short": 1}


def test_an_owner_decision_is_never_touched_and_the_job_and_the_refresh_step_exist():
    con = fresh_db()
    held_row(con)
    page(con, HOME, FILLER * 3 + QUOTE + " " + FILLER * 2)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, url, quote) VALUES "
                "('2031-03-01', 'hh1', 'node/1', 'unserved', 'checked by hand', 'owner', ?, ?)", (DEAD, QUOTE))
    con.commit()
    assert dead_pages.repoint(con, apply=True, now=NOW)["held_dead"] == 0
    assert con.execute("SELECT url FROM deal_refresh WHERE deal_id='hh1'").fetchone()[0] == DEAD
    # the CLI: a dry run by default (real clock; the fixture's hold is then older still)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert jobs.main(["repoint-dead"]) == 0
    assert json.loads(buf.getvalue())["dry_run"] is True
    assert jobs.store_only_job(type("A", (), {"cmd": "repoint-dead"})()) == "repoint-dead"
    from dealfinder.atlas import refresh
    assert refresh.dead_pages is dead_pages and dead_pages.ON


def test_review79_the_hold_returns_when_the_new_page_drops_the_quote():
    """(review of #79) After a re-point, the morning refresh reads the new page; once it no longer carries the quote
    the row is held again (a first miss: open_miss) rather than served on the old words. Real clock (refresh.run reads
    it); the production fetch through httpx's MockTransport, no socket."""
    from dealfinder import livefetch as lf
    from dealfinder.atlas import discover, refresh

    async def _no_dns(host):
        return None
    lf._net_key = _no_dns
    discover._extract_rows = lambda snips, *a, **k: ([], {"cost_usd": 0.0})
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    con = fresh_db()
    held_row(con)
    now = datetime.now(T.tzinfo)
    home_text = FILLER * 3 + "happy hour " + QUOTE + " available at all locations. our locations: riverside, lake. " + \
        FILLER * 2
    page(con, HOME, home_text, owner="node/2", read=iso(now - timedelta(hours=6)))
    con.execute("UPDATE page_watch SET changed_at=? WHERE url=?", (iso(now - timedelta(days=20)), HOME))
    con.execute("UPDATE deal_refresh SET checked_at=? WHERE deal_id='hh1'", (iso(now - timedelta(hours=5)),))
    con.execute("UPDATE page_watch SET checked_at=? WHERE url=?", (iso(now - timedelta(hours=5)), DEAD))
    con.commit()
    nowi = iso(now)
    assert dead_pages.repoint(con, apply=True, now=nowi)["repointed"] == 1
    assert doubt.doubts(con, ["hh1"], nowi) == {}

    pages = {"/": "<html><body><main><p>" + FILLER * 5 + " happy hour is back soon.</p></main></body></html>"}

    def handler(req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = pages.get(req.url.path)
        return lf.httpx.Response(404) if body is None else lf.httpx.Response(200, html=body)
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler), **kw)
    lf.client = client
    try:
        refresh.run(due_only=False, extract=False)
    finally:
        lf.client = real
    r = con.execute("SELECT url, verdict FROM deal_refresh WHERE deal_id='hh1'").fetchone()
    assert r[0] == HOME and r[1] in ("absent", "expiring"), tuple(r)
    assert doubt.doubts(con, ["hh1"]) == {"hh1": "open_miss"}, doubt.doubts(con, ["hh1"])


if __name__ == "__main__":
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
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
