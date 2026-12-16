#!/usr/bin/env python3
"""(2026-12-07, sd-quality) The offer rule on the screen (onboarding) and cell keys (still_on_page.row_refusal), the
idempotent `jobs hold-unpriced` the morning job now runs (log, undo, an owner restore is never undone). The read-time
hold plain_menu_price it added is retired (owner decision 2026-12-07: plain menu prices get their own list,
atlas/menu_prices.py). docs/DECISIONS.md "Onboarding rows: the offer rule on the screen path, a daily unpriced hold,
plain staples held".

Offline (a socket guard), invented venues, temp DBs, fixed dates; the model is never called.

    .venv/bin/python tests/atlas/test_sd_quality.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_sdq_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_OFFER_RULE", "ATLAS_HOLD_UNPRICED", "ATLAS_OFFER_RULE_KEYS",
          "ATLAS_OFFER_ROW_KEYS", "ATLAS_NOT_DEAL"):
    os.environ.pop(k, None)
os.environ["ATLAS_NOT_DEAL"] = "0"      # (2026-12-08) on by default now; these tests read the off path
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, doubt, jobs, still_on_page as S, store  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
from dealfinder.atlas import verify  # noqa: E402
PAGES: dict = {}
verify._fetch_pages = lambda urls, budget_s=8.0, **_kw: {
    u: (verify._P(u, 200, PAGES[u], "text/html") if u in PAGES else verify._P(u, error="HTTP 404")) for u in urls}

URL = "https://lantern.test/specials"
NOW = "2026-03-10T15:00:00+00:00"
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Brass Lantern', 'brass lantern', 'bar', 40.7845, -73.9775, ?, 'https://lantern.test/', "
                "'442 Amsterdam Ave', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.commit()
    return con


def add_deal(con, did, title, items, quote, found_by="screen:onboard-test", basis=(), family=None):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed, found_by) VALUES (?, 'venue', 'node/1', ?, ?, "
                "'special', NULL, NULL, NULL, 'confirmed', 'active', '2026-03-01', '2026-03-01', '2026-03-01', ?)",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]), found_by))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'lantern.test', 'venue_site', ?, 1, '2026-03-01')", (did, URL, quote))
    # a stated tier, as every stored row has one (served_ids serves a row with no tier without asking the holds)
    con.execute("INSERT INTO deal_tier (deal_id, tier, src, rule_v, at) VALUES (?, 'stated', 'page', 11, ?)",
                (did, "2026-03-01"))
    for b in basis:
        con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, 'basis', ?)", (did, b))
    if family:
        con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, 'family', ?)", (did, family))
    con.commit()


# ------------------------------------------------------------------------------------------------ the write point
def test_row_rule_keys():
    assert S.row_rule_applies("screen:onboard-san-diego-ca") and S.row_rule_applies("cell:2189_-6569:sweep")
    # the quote-line rule already covers these keys; the row rule never doubles it
    for k in ("pageset:https://x.test/hh", "rolling:x.test/specials", "refresh", "watch:x", "menu:read", "meal:reread",
              "brand:x", None, ""):
        assert not S.row_rule_applies(k), k
    os.environ["ATLAS_OFFER_ROW_KEYS"] = "0"
    try:
        assert not S.row_rule_applies("screen:onboard-x")
    finally:
        os.environ.pop("ATLAS_OFFER_ROW_KEYS")
    os.environ["ATLAS_OFFER_RULE"] = "0"
    try:
        assert not S.row_rule_applies("screen:onboard-x")
    finally:
        os.environ.pop("ATLAS_OFFER_RULE")


def test_row_refusal_times_only_refused_priced_items_kept():
    # a times-only happy hour and a "specials" line with no price anywhere: refused (the 12-06 gate's P360 / P315)
    assert S.row_refusal(None, {"title": "Friday happy hour 3pm-6pm", "items": []},
                         [{"quote": "join us from 3pm to 6pm for happy hour featuring discounted draft beers"}], None)
    assert S.row_refusal(None, {"title": "Taco Tuesday tacos and beer specials", "items": [],
                                "_quotes": "taco tuesday tacos & beer specials"}, [], None)
    # the model quoted only the header but the row's own items carry the prices: kept (write_refusal would refuse it
    # without the price on a line beside the quote; that is why the screen key gets the row-level test)
    d = {"title": "Happy hour Mon-Fri 3-6pm", "items": [{"name": "drafts", "price": 5}]}
    ev = [{"quote": "happy hour mon-fri 3-6pm"}]
    assert S.row_refusal(None, d, ev, None) is None
    assert S.write_refusal(None, dict(d), ev, None) is not None
    # a discount in the title, a free item
    assert S.row_refusal(None, {"title": "Half-price wings Tuesdays", "items": []}, [{"quote": "tuesday wings"}],
                         None) is None
    assert S.row_refusal(None, {"title": "Kids eat free", "items": [{"name": "free kids meal", "price": 0}]},
                         [{"quote": "kids eat free"}], None) is None


def test_row_refusal_marks_the_stored_row_it_would_rewrite():
    con = fresh()
    add_deal(con, "hh", "Happy hour 3-6pm", [], "happy hour 3-6pm")
    assert S.row_refusal(con, {"title": "Happy hour 3-6pm", "items": []}, [{"quote": "happy hour 3-6pm"}], "hh")
    con.commit()
    assert doubt.doubts(con, ["hh"], NOW) == {"hh": "no_stated_offer"}


def _raw(title, items, quote):
    return {"venue_name": "The Brass Lantern", "address": "442 Amsterdam Ave", "venue_website": "https://lantern.test/",
            "named_location": None, "named_venue": None, "title": title, "summary": title, "items": items,
            "deal_type": "happy_hour", "dayparts": [], "categories": [], "days": [0, 1, 2, 3, 4], "start_time": "15:00",
            "end_time": "18:00", "when_quote": None, "valid_from": None, "valid_to": None, "gates": [], "code": None,
            "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
            "evidence": [{"url": URL, "kind": "venue_site", "quote": quote, "source_date": None}],
            "_venue_id": "node/1", "_from_page": True}


def test_ingest_on_a_screen_key_refuses_the_times_only_row_and_keeps_the_priced_one():
    page = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Friday 3pm - 6pm</p>"
            "<p>$5 drafts</p><p>$7 margaritas</p><p>Our kitchen serves seasonal plates from local farms, with a raw "
            "bar and wood-fired flatbreads. Walk-ins welcome at the bar; groups of eight or more please call ahead."
            "</p></main></body></html>")

    def run(key, rows):
        con = fresh()
        PAGES[URL] = page
        got = discover.ingest(key, rows, scope="venue", today="2026-03-10", centre=(40.7845, -73.9775), expire=False,
                              capture=False)
        titles = [r[0] for r in con.execute("SELECT title FROM deals WHERE status='active'")]
        return got, titles

    times_only = _raw("Happy hour Mon-Fri 3-6pm", [], "happy hour monday - friday 3pm - 6pm")
    priced = _raw("Happy hour Mon-Fri 3-6pm: $5 drafts, $7 margaritas",
                  [{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}],
                  "happy hour monday - friday 3pm - 6pm")
    got, titles = run("screen:onboard-test", [times_only])
    assert titles == [] and (got.get("dropped") or {}).get("no_stated_offer") == 1, (got, titles)
    got, titles = run("screen:onboard-test", [priced])
    assert titles == ["Happy hour Mon-Fri 3-6pm: $5 drafts, $7 margaritas"], (got, titles)
    # (review) a header-only re-read of the stored priced row is refused but counts as re-found, not as a miss
    import sqlite3
    con = sqlite3.connect(str(store.DB))
    rows_before = con.execute("SELECT deal_id FROM deals WHERE status='active'").fetchall()
    got2 = discover.ingest("screen:onboard-test", [_raw("Happy hour Mon-Fri 3-6pm", [],
                                                        "happy hour monday - friday 3pm - 6pm")],
                           scope="venue", today="2026-03-10", centre=(40.7845, -73.9775), expire=True, capture=False)
    assert (got2.get("dropped") or {}).get("no_stated_offer") == 1, got2
    assert got2.get("missed", 0) == 0 and got2.get("rechecked", 0) == 0 and got2.get("expired", 0) == 0, got2
    assert con.execute("SELECT deal_id FROM deals WHERE status='active'").fetchall() == rows_before
    # the switch off: the old behaviour (stored)
    os.environ["ATLAS_OFFER_ROW_KEYS"] = "0"
    try:
        got, titles = run("screen:onboard-test", [_raw("Happy hour Mon-Fri 3-6pm", [],
                                                       "happy hour monday - friday 3pm - 6pm")])
        assert (got.get("dropped") or {}).get("no_stated_offer") is None, got
    finally:
        os.environ.pop("ATLAS_OFFER_ROW_KEYS")


# ------------------------------------------------------------------------------------------------ the daily hold
def test_hold_unpriced_is_idempotent_logs_and_undoes_and_never_undoes_an_owner_restore():
    con = fresh()
    add_deal(con, "hh", "Happy hour Mon-Fri 3-6pm", [], "happy hour mon-fri 3-6pm")
    add_deal(con, "hh2", "Happy hour daily 4-7pm", [], "happy hour daily 4-7pm")
    add_deal(con, "tacos", "$3 tacos, Tue", [("tacos", 3)], "tuesday: $3 tacos all night")
    log = str(TMP / f"hu{_n[0]}.jsonl")
    r = S.hold_unpriced(con, apply=True, log=log, now="2026-03-10T10:00:00+00:00")
    assert r["held"] == 2 and r["already_marked"] == 0, r
    assert len(open(log).read().splitlines()) == 2
    assert doubt.doubts(con, ["hh", "hh2", "tacos"], NOW) == {"hh": "no_stated_offer", "hh2": "no_stated_offer"}
    # the owner restores hh after the mark: served again, and the next morning's run must not re-date the mark
    con.execute("INSERT INTO deal_override (deal_id, status, at) VALUES ('hh', 'restore', '2026-03-10T11:00:00+00:00')")
    con.commit()
    assert "hh" not in doubt.doubts(con, ["hh"], NOW)
    r2 = S.hold_unpriced(con, apply=True, log=log, now="2026-03-11T10:00:00+00:00")
    assert r2["held"] == 0 and r2["already_marked"] == 1, r2
    assert "hh" not in doubt.doubts(con, ["hh"], NOW)
    # undo takes back the run's marks (only the ones still dated as that run wrote them)
    u = S.undo_unpriced(con, log)
    assert u["undone"] == 2, u
    assert doubt.doubts(con, ["hh2"], NOW) == {}
    # the CLI: --undo needs --log, and a missing log is an error, not a traceback
    assert jobs.main(["hold-unpriced", "--undo"]) == 2
    assert jobs.main(["hold-unpriced", "--undo", "--log", str(TMP / "nope.jsonl")]) == 2


def test_write_point_never_redates_a_mark_over_an_owner_restore():
    con = fresh()
    add_deal(con, "hh", "Happy hour 3-6pm", [], "happy hour 3-6pm")
    S.mark_unpriced(con, "hh", "first", "2026-03-10T10:00:00+00:00")
    con.execute("INSERT INTO deal_override (deal_id, status, at) VALUES ('hh', 'restore', '2026-03-10T11:00:00+00:00')")
    con.commit()
    assert doubt.doubts(con, ["hh"], NOW) == {}
    # a later screen re-read refuses the same unpriced reading: the mark keeps its date, the restore stands
    assert S.row_refusal(con, {"title": "Happy hour 3-6pm", "items": []}, [{"quote": "happy hour 3-6pm"}], "hh")
    con.commit()
    assert json.loads(holds.row_key(con, 'hold_unpriced:hh')[0])["why"] == "first"
    assert doubt.doubts(con, ["hh"], NOW) == {}


def test_morning_job_runs_hold_unpriced_after_not_deals():
    sh = (ROOT / "ops" / "atlas-morning.sh").read_text()
    # (#163) both take the morning lock themselves, so they run after the script releases it, before catch-up
    r = sh.index('rm -rf "$LOCK"\ntrap - EXIT INT TERM')
    i, j, k = sh.index("step not-deals"), sh.index("step hold-unpriced hold-unpriced --apply --log"), sh.index("step catch-up")
    assert r < i < j < k


# ------------------------------------------------------------------------------------------------ plain staples
def _row(con, did):
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    d["tags"] = {}
    for dim, v in con.execute("SELECT dim, value FROM tags WHERE deal_id=?", (did,)):
        d["tags"].setdefault(dim, []).append(v)
    d["evidence"] = [{"url": u, "quote": q} for u, q in con.execute("SELECT url, quote FROM evidence WHERE deal_id=?", (did,))]
    return d


def test_plain_staples_are_not_held_but_listed_apart():
    """(2026-12-07, owner decision 2) the read-time hold plain_menu_price is retired: a plain staple is served, under
    `menu_prices` (atlas/menu_prices.py), and a single item under $5 stays a deal."""
    from dealfinder.atlas import menu_prices
    con = fresh()
    st = ("everyday_value", "days_unstated", "hours_unstated")
    add_deal(con, "burrito", "$8.65 chorizo burrito", [("chorizo burrito", 8.65)], "chorizo burrito $8.65", basis=st)
    add_deal(con, "taco", "$4 birria taco", [("birria taco", 4)], "birria taco $4", basis=st)
    add_deal(con, "menu", "$1.50 slice", [("cheese slice", 1.5)], "cheese slice 1.50", found_by=discover.MENU_KEY,
             basis=("everyday_value",))
    add_deal(con, "deal", "$9 tacos Tuesdays", [("tacos", 9)], "tuesday $9 tacos", basis=("special_price",
                                                                                            "time_limited"))
    add_deal(con, "mixed", "$9 taco, 20% off", [("taco", 9)], "taco $9 20% off", basis=("everyday_value",
                                                                                          "percent_off"))
    ids = ["burrito", "taco", "menu", "deal", "mixed"]
    assert "plain_menu_price" not in doubt.REASONS and not hasattr(doubt, "staple_holds")
    assert doubt.doubts(con, ids, NOW) == {}
    assert "plain_menu_price" not in doubt.counts(con, NOW)
    got = {i: menu_prices.kind(_row(con, i)) for i in ids}
    assert got == {"burrito": "staple", "taco": None, "menu": None, "deal": None, "mixed": None}, got



def test_a_happy_hours_menu_price_line_does_not_make_it_priced():
    """(2026-12-09, Cinque Terre) a times-only happy hour whose second quote is a menu line ("Taittinger by the bottle
    at $72 | by the glass at $18") is not priced; a happy-hour price line, even without the words, still counts."""
    from dealfinder.atlas import still_on_page as SOP
    hh = {"title": "Daily happy hour 3-6:30pm", "deal_type": "happy_hour", "items": "[]"}
    times = "cinque terre ristorante bar happy hour daily from 3-6:30pm & 9-10pm"
    menu = "taittinger 'la francaise' champagne by the bottle at $72 | by the glass at $18"
    assert not SOP.row_offer_stated(hh, [times, menu])
    for priced in ("$5 draft beers, house wines, well drinks", "$10.00 handmade mexican martini $12.00",
                   "every day | 3 pm - 6 pm bites mini flauta rolls $10.00", "royale hour everyday $2 oysters",
                   "monday - friday, 4-6pm $ 8 guinness", "wine $18 a glass, half off bottles"):
        assert SOP.row_offer_stated(hh, [times, priced]), priced
    special = {"title": "Steak night", "deal_type": "special", "items": "[]"}
    assert SOP.row_offer_stated(special, [menu])          # only happy-hour rows read menu lines this way
    with_items = {**hh, "items": [{"name": "wells", "price": 5}]}
    assert SOP.row_offer_stated(with_items, [times])

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} sd-quality tests passed")
