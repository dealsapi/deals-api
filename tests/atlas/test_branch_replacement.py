#!/usr/bin/env python3
"""Rows of one page held by two branches of one name (2026-11-26; review of #73).

On 2026-11-26 the morning refresh read Condado Tacos' chain-wide specials page once, under its page owner (the
Columbus record), and the Pittsburgh record's "changed" Wednesday row was "replaced" by a rewrite of Columbus's Monday
row. The replacement path (refresh.replace_changed, split_offers) was removed on 2026-11-27 with the page-set
re-extraction (atlas/page_set.py reconciles each branch's rows against the offers that apply to it). What stays here:
a row pinned to one venue is never written to another record, and a first-miss field change waits for the second read,
held from serving. Offline: temp DBs, pages served by an httpx MockTransport through the production fetch, no LLM.

    .venv/bin/python tests/atlas/test_branch_replacement.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_branchrepl_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_PAGE_SET"] = "0"   # (2026-11-27) these tests exercise the old snippet + verdict gate (atlas/page_set.py is on by default)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, store, verify, writer as W  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda snips, label, now, key, second_read=None: ([], {"cost_usd": 0.0})
ANSWER: dict = {}       # deal id -> (verdict, new terms)
ASKED: list = []


def fake_verdicts(venue, url, rows, text, kind, today):
    ASKED.append(sorted(r["deal_id"] for r in rows))
    return ({r["deal_id"]: {"verdict": ANSWER[r["deal_id"]][0], "quote": "", "note": "test",
                            "new": ANSWER[r["deal_id"]][1]} for r in rows if r["deal_id"] in ANSWER} or None,
            {"cost_usd": 0.0})


refresh.ask_verdicts = fake_verdicts

QUOTE = "happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
FILL = ("<p>Our kitchens serve seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>"
        "<p>Gift cards are sold at the host stand of each bar. Follow us for the weekly playlist and the trivia "
        "night schedule; prices and hours may vary by bar, so ask your bartender.</p>")
NEW = {"title": "Happy hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas",
       "items": [{"name": "drafts", "price": 6}, {"name": "margaritas", "price": 8}], "days": [0, 1, 2, 3, 4],
       "start_time": "16:00", "end_time": "19:00", "deal_type": "happy_hour",
       "quote": "happy hour mon-fri 4-7pm: $6 drafts, $8 margaritas", "when_quote": None}
_n = [0]


def page(offer):
    return f"<html><body><main><h1>The Gin Mill</h1><h2>Specials at every location</h2><p>{offer}</p>{FILL}</main></body></html>"


class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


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


def fresh():
    """Two branches of one name and site: node/1 in New York (the page's owner), node/2 in Chicago."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    for vid, lat, lon, addr in (("node/1", 40.7845, -73.9775, "442 Amsterdam Ave"),
                                ("node/2", 41.8819, -87.6278, "100 W Madison St")):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                    "VALUES (?, 'The Gin Mill', 'gin mill', 'bar', ?, ?, ?, 'https://bar.test/', ?, 'osm')",
                    (vid, lat, lon, store.cell_of(lat, lon), addr))
    con.commit()
    return con


def add_deal(con, did, vid, quote=QUOTE):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', ?, ?, ?, 'happy_hour', "
                "'[0,1,2,3,4]', '16:00', '19:00', 'confirmed', 'active', '2026-11-01', '2026-11-01', '2026-11-01')",
                (did, vid, "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas",
                 json.dumps([{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}])))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, 'https://bar.test/specials', 'bar.test', 'venue_site', ?, 1, '2026-11-01')", (did, quote))
    con.commit()


def age_misses(con, hours):
    then = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()


def second_read(con, answer):
    """Two reads of the changed page, the second a day later, the gate's verdict answering `answer`."""
    site = Site({"/specials": page("Happy Hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas")})
    ANSWER.clear()
    run(site)
    age_misses(con, refresh.MISS_GAP_H + 1)
    ANSWER.update(answer)
    ASKED.clear()
    try:
        return run(site)
    finally:
        ANSWER.clear()


def active(con):
    return {r[0]: (r[1], r[2]) for r in con.execute("SELECT deal_id, venue_id, title FROM deals WHERE status='active'")}


def test_a_pinned_row_is_never_written_to_another_record():
    con = fresh()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                "VALUES ('node/3', 'Little Gin Room', 'little gin room', 'bar', 40.7846, -73.9776, ?, "
                "'https://bar.test/little', '444 Amsterdam Ave', 'osm')", (store.cell_of(40.7846, -73.9776),))
    con.commit()
    v1 = dict(con.execute("SELECT * FROM venues WHERE venue_id='node/1'").fetchone())
    t = "Little Gin Room happy hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas"
    row = {"venue_name": v1["name"], "address": v1["addr"], "venue_website": v1["website"], "named_location": None,
           "named_venue": None, "title": t, "summary": t, "items": NEW["items"], "deal_type": "happy_hour",
           "dayparts": [], "categories": [], "days": NEW["days"], "start_time": NEW["start_time"],
           "end_time": NEW["end_time"], "when_quote": None, "valid_from": None, "valid_to": None, "gates": [],
           "code": None, "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
           "evidence": [{"url": "https://bar.test/specials", "kind": "venue_site", "quote": NEW["quote"],
                         "source_date": None}]}
    assert discover._sibling_named(con, {"title": row["title"]}, v1)["venue_id"] == "node/3", "the title names a sister"
    lf.CACHE.put(lf.Page("https://bar.test/specials", 200, "https://bar.test/specials",
                         page("Little Gin Room happy hour Mon-Fri 4-7pm: $6 drafts, $8 margaritas"), 0.0, 0.0,
                         content_type="text/html"))
    con.commit()
    got = discover.ingest("refresh", [dict(row, _venue_id="node/1", _pin_venue=True)], scope="venue",
                          today="2026-11-26", centre=(v1["lat"], v1["lon"]), expire=False, capture=False)
    assert not got.get("deal_ids") and (got.get("dropped") or {}).get("other_venue") == 1, got
    assert con.execute("SELECT COUNT(*) FROM deals WHERE venue_id='node/3'").fetchone()[0] == 0


# ---- first read on a shared page (evidence v2 rows: a located hours span that changed)
ROW = {"scope": "venue", "title": "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", "deal_type": "happy_hour",
       "days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00",
       "items": [{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}], "trust": "confirmed"}
TAGS = {"daypart": ["happy_hour"], "category": ["drinks"], "basis": ["time_limited"]}
EV = [{"url": "https://bar.test/specials", "host": "bar.test", "kind": "venue_site", "quote": QUOTE,
       "page_confirmed": 1, "checked_at": "2026-11-20T09:00:00+00:00"}]
TEXT = verify.page_text(page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas, at the bar only"))


def test_a_first_miss_field_change_waits_for_the_second_read_and_is_held_from_serving():
    """(2026-11-27, hold on doubt) the review of #72's first-read verdict is gone: a first-miss field_changed row gets
    no verdict call on that read (no rewrite, no retirement); it stays a first miss, held from serving (atlas/doubt.py
    open_miss), on a page two records cite as on one only one cites."""
    from dealfinder.atlas import doubt, tiers
    later = Site({"/specials": page("Happy Hour Mon-Fri 4-8pm: $5 drafts, $7 margaritas, at the bar only")})
    con = fresh()
    ids = {}
    for vid in ("node/1", "node/2"):
        ids[vid] = W.write_local(con, dict(ROW, venue_id=vid), TAGS, EV, source="t", page_text=TEXT,
                                 page_url=EV[0]["url"], fetched_at=EV[0]["checked_at"], extractor="extract:abcd1234:haiku")
        tiers.write(con, ids[vid], "confirmed", [], {}, EV[0]["url"], EV[0]["checked_at"])
    con.commit()
    ANSWER.clear()
    ANSWER.update({d: ("changed", NEW) for d in ids.values()})
    ASKED.clear()
    out = run(later)
    ANSWER.clear()
    assert not ASKED, ("no verdict call on a first read", ASKED)
    assert "first_read" not in out["deals"] and "first_read_waits" not in out["deals"], out["deals"]
    ch = con.execute("SELECT COUNT(*) FROM deal_change WHERE status IN ('updated','replaced','invalid','split')").fetchone()[0]
    assert ch == 0, ch
    for did in ids.values():
        r = con.execute("SELECT verdict, misses FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
        assert tuple(r) == ("absent", 1), tuple(r)
    assert doubt.doubts(con, list(ids.values())) == {d: "open_miss" for d in ids.values()}
    got = tiers.load(con, list(ids.values()))
    assert all(t["tier"] == "unserved" and t["hold"] == "open_miss" for t in got.values()), got


if __name__ == "__main__":
    import time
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
