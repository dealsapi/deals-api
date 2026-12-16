#!/usr/bin/env python3
"""(2026-12-07, fixes4) Windowless twins (atlas/window_twins.py): a venue's copy of an offer with no days and no hours
beside the same offer stored with its window (City Silo's home-page teaser of its "weekdays 3-5pm" smoothie-bowl
BOGO, board #456). The rule, the write path in discover.ingest (both orders, a stored teaser, the switch) and the
store-only job `jobs window-twins` (dry run, --apply log, --undo, owner decisions). docs/DECISIONS.md "Windowless
twins".

Offline (a socket guard), invented venues, temp DBs; the model is never called.

    .venv/bin/python tests/atlas/test_window_twins.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_wtw_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_WINDOW_TWINS", "ATLAS_OFFER_RULE", "ATLAS_OFFER_ROW_KEYS"):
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
from dealfinder.atlas import discover, store, window_twins as W  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
from dealfinder.atlas import verify  # noqa: E402
PAGES: dict = {}
verify._fetch_pages = lambda urls, budget_s=8.0, **_kw: {
    u: (verify._P(u, 200, PAGES[u], "text/html") if u in PAGES else verify._P(u, error="HTTP 404")) for u in urls}

HOME = "https://silo.test/"
OFFERS = "https://silo.test/seasonal-offers"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with fresh juices, grain bowls and baked goods. "
        "Walk-ins welcome; groups of eight or more please call ahead. Catering available for events.</p>")
PAGES[HOME] = (f"<html><body><main><h1>Silo Table</h1><p>Buy one smoothie bowl, get one 50% off* *some restrictions "
               f"apply. see offer page for details.</p>{FILL}</main></body></html>")
PAGES[OFFERS] = (f"<html><body><main><h1>Seasonal offers</h1><p>Valid weekdays 3-5 pm for a limited time only. Buy one "
                 f"smoothie bowl, get a second smoothie bowl of equal or lesser value 50% off.</p>{FILL}"
                 "</main></body></html>")
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'Silo Table', 'silo table', 'restaurant', 34.7465, -92.2896, ?, 'https://silo.test/', "
                "'1 Main St', 'osm')", (store.cell_of(34.7465, -92.2896),))
    con.commit()
    return con


def _raw(title, url, quote, days=None, start=None, end=None):
    return {"venue_name": "Silo Table", "address": "1 Main St", "venue_website": "https://silo.test/",
            "named_location": None, "named_venue": None, "title": title, "summary": title,
            "items": [{"name": "smoothie bowl", "price": None}], "deal_type": "bogo", "dayparts": [], "categories": [],
            "days": days, "start_time": start, "end_time": end, "when_quote": None, "valid_from": None,
            "valid_to": None, "gates": [], "code": None, "channel": "in_store", "condition": None,
            "ended_or_uncertain": False, "prev_ref": None,
            "evidence": [{"url": url, "kind": "venue_site", "quote": quote, "source_date": None}],
            "_venue_id": "node/1", "_from_page": True}


TEASER = lambda: _raw("Buy one smoothie bowl, get one 50% off", HOME, "buy one smoothie bowl, get one 50% off")  # noqa: E731
WINDOWED = lambda: _raw("Buy one smoothie bowl, get a second 50% off, weekdays 3-5pm", OFFERS,  # noqa: E731
                        "buy one smoothie bowl, get a second smoothie bowl of equal or lesser value 50% off",
                        days=[0, 1, 2, 3, 4], start="15:00", end="17:00")


def ingest(rows, key="screen:onboard-test"):
    return discover.ingest(key, rows, scope="venue", today="2026-03-10", centre=(34.7465, -92.2896), expire=False,
                           capture=False)


def active(con):
    return [dict(r) for r in con.execute("SELECT deal_id, title, days, start_time FROM deals WHERE status='active'")]


# ------------------------------------------------------------------------------------------------ the rule (pure)
def row(title, days=None, start=None, end=None, basis=("hours_unstated", "days_unstated"), items=(), did=None, **kw):
    return {"deal_id": did or title, "scope": "venue", "venue_id": "v", "title": title, "days": days,
            "start_time": start, "end_time": end, "_basis": list(basis), "_items": list(items),
            "items": [{"name": n, "price": p} for n, p in kw.pop("itemlist", [])], "status": "active", **kw}


def test_rule_city_silo_and_kin():
    a = row("Buy one smoothie bowl, get one 50% off", items=["smoothie"])
    b = row("Buy one smoothie bowl, get a second 50% off, weekdays 3-5pm, in-store only", days=[0, 1, 2, 3, 4],
            start="15:00", end="17:00", basis=("percent_off",), items=["smoothie"])
    assert W.windowless(a) and W.windowed(b) and not W.windowless(b)
    assert W.twin_score(a, b) == 1.0
    assert W.twin_score(b, a) is None                       # only the windowless one folds
    assert W.twin_of(a, [a, b]) is b and W.twins_of(b, [a]) == [a]
    # "$16.95 lunch special, daily": nothing but an amount and a daypart, both stated by the windowed row
    a2 = row("$16.95 lunch special, daily", basis=("hours_unstated",))
    b2 = row("$16.95 lunch special with soup, salad or soft drink, daily 12-4pm", start="12:00", end="16:00",
             basis=())
    assert W.twin_score(a2, b2) == 1.0


def test_rule_refuses_other_offers():
    win = dict(days=[2], basis=("special_price",))
    # a row that claims every day is not the Wednesday one
    assert W.twin_score(row("$4 drink specials daily", basis=("hours_unstated",)),
                        row("$4 drink specials every Wednesday", **win)) is None
    # ... but its source naming no days fits any
    assert W.twin_score(row("$4 drink specials"), row("$4 drink specials every Wednesday", **win)) is not None
    # who / on what occasion
    assert W.twin_score(row("Students save $6 on any large or XL pizza"),
                        row("Late night: $6 off any large or XL pizza, from 9pm", start="21:00", basis=())) is None
    assert W.twin_score(row("$2 off Founders Solid Gold Lager drafts on Liberty home games"),
                        row("$2 off Founders Solid Gold Lager drafts on Nets home games, Wed 5-10pm", start="17:00",
                            end="22:00", **win)) is None
    # a component of a bigger offer (b states two more amounts)
    assert W.twin_score(row("$2 off specialty mocktails"),
                        row("$8 beers, $9 wells, $2 off mocktails, Mon-Fri 3-6pm", days=[0, 1, 2, 3, 4],
                            start="15:00", end="18:00", basis=())) is None
    # an amount the windowed row does not state; nothing but boilerplate words
    assert W.twin_score(row("Lunch special entrees $7-$12"), row("Sunday lunch specials $7-$10", days=[6])) is None
    assert W.twin_score(row("Half-off happy hour"), row("Half off all games, daily 2-7pm", start="14:00",
                                                         end="19:00", basis=())) is None
    # a row that states its hours (all day) or has a window is not windowless; other venue; other class
    assert W.twin_score(row("Buy one smoothie bowl, get one 50% off", basis=()),
                        row("Buy one smoothie bowl, get one 50% off, weekdays", days=[0, 1, 2, 3, 4])) is None
    other = row("Buy one smoothie bowl, get one 50% off, weekdays", days=[0, 1, 2, 3, 4])
    other["venue_id"] = "w"
    assert W.twin_score(row("Buy one smoothie bowl, get one 50% off"), other) is None
    # different dayparts
    assert W.twin_score(row("$12 lunch combo burger"), row("$12 brunch combo burger, weekends", days=[5, 6])) is None
    assert W.twin_score(row("$12 combo burger"), row("$12 brunch combo burger, weekends", days=[5, 6])) is not None
    # the kept row must state its window in its own words, and state one offer
    assert W.twin_score(row("Beer buckets starting at $20"), row("Beer buckets from $20 during games", days=[0])) is None
    assert W.twin_score(row("Beer buckets starting at $20"), row("Beer buckets from $20 Mondays", days=[0])) is not None
    assert W.twin_score(row("10% off when ordering from the website"),
                        row("Lunch $12.95 Mon-Fri; 10% off when ordering from the website", days=[0, 1, 2, 3, 4])) is None
    # one more amount is allowed, two are a bigger offer
    assert W.twin_score(row("$5 margaritas, house tacos"), row("$5 margaritas, $3 house tacos, Mondays", days=[0])) \
        is not None
    assert W.twin_score(row("$5 margaritas, house tacos"),
                        row("$5 margaritas, $3 house tacos, $4 beers, Mondays", days=[0])) is None
    # different codes, different end dates
    assert W.twin_score(row("Buy one bowl get one 50% off smoothie", code="A1"),
                        row("Buy one bowl get one 50% off smoothie, weekdays", days=[0, 1], code="B2")) is None


# ------------------------------------------------------------------------------------------------ the write path
def test_ingest_windowed_then_teaser_one_row():
    con = fresh()
    got = ingest([WINDOWED(), TEASER()])
    rows = active(con)
    assert len(rows) == 1 and rows[0]["start_time"] == "15:00", (rows, got)
    assert (got.get("dropped") or {}).get("window_twin") == 1, got
    urls = {r[0] for r in con.execute("SELECT url FROM evidence WHERE deal_id=?", (rows[0]["deal_id"],))}
    assert urls == {HOME, OFFERS}, urls


def test_review_the_kept_row_keeps_citing_its_windowed_page():
    """(review) the teaser's evidence goes on unconfirmed: tiers.cited (newest confirmed own page) stays on the offers
    page that states the window, not the home page."""
    from dealfinder.atlas import store as st, tiers
    con = fresh()
    ingest([WINDOWED()])
    ingest([TEASER()], key="screen:onboard-test2")
    did = active(con)[0]["deal_id"]
    ev = [dict(r) for r in con.execute("SELECT * FROM evidence WHERE deal_id=?", (did,))]
    assert {e["url"]: e["page_confirmed"] for e in ev} == {OFFERS: 1, HOME: 0}, ev
    assert (tiers.cited(ev) or {}).get("url") == OFFERS


def test_review_a_stored_teaser_is_folded_when_its_reread_is_skipped():
    """(review) the stored windowless row X a teaser re-read would have rewritten is folded into the windowed twin
    there and then, not left active."""
    os.environ["ATLAS_WINDOW_TWINS"] = "0"
    try:
        con = fresh()
        ingest([WINDOWED(), TEASER()])
    finally:
        os.environ.pop("ATLAS_WINDOW_TWINS")
    assert len(active(con)) == 2
    got = ingest([TEASER()], key="screen:onboard-test2")
    assert [r["start_time"] for r in active(con)] == ["15:00"], (active(con), got)


def test_ingest_teaser_then_windowed_folds_the_teaser():
    con = fresh()
    got = ingest([TEASER(), WINDOWED()])
    rows = active(con)
    assert len(rows) == 1 and rows[0]["start_time"] == "15:00", (rows, got)
    gone = con.execute("SELECT deal_id FROM deals WHERE status='rejected'").fetchall()
    assert len(gone) == 1
    assert con.execute("SELECT v FROM meta WHERE k=?", ("dup:" + gone[0][0],)).fetchone()[0] == rows[0]["deal_id"]
    ch = con.execute("SELECT status FROM deal_change WHERE old_deal_id=? ORDER BY at DESC", (gone[0][0],)).fetchone()
    assert ch and ch[0] == "rejected", ch


def test_ingest_stored_teaser_folded_by_a_later_run_and_not_recreated():
    con = fresh()
    ingest([TEASER()])
    assert len(active(con)) == 1 and active(con)[0]["start_time"] is None
    ingest([WINDOWED()], key="screen:onboard-test2")
    rows = active(con)
    assert len(rows) == 1 and rows[0]["start_time"] == "15:00", rows
    # the teaser read again later: no row comes back
    got = ingest([TEASER()], key="screen:onboard-test3")
    assert [r["start_time"] for r in active(con)] == ["15:00"], (active(con), got)


def test_switch_off_keeps_both():
    os.environ["ATLAS_WINDOW_TWINS"] = "0"
    try:
        con = fresh()
        ingest([WINDOWED(), TEASER()])
        assert len(active(con)) == 2
    finally:
        os.environ.pop("ATLAS_WINDOW_TWINS")


# ------------------------------------------------------------------------------------------------ the store job
def test_job_dry_run_apply_undo_and_owner_decisions():
    os.environ["ATLAS_WINDOW_TWINS"] = "0"
    try:
        con = fresh()
        ingest([WINDOWED(), TEASER()])
    finally:
        os.environ.pop("ATLAS_WINDOW_TWINS")
    assert len(active(con)) == 2
    p = W.plan(con)
    assert p["rows_planned"] == 1, p
    teaser, keep = p["rows"][0]["deal_id"], p["rows"][0]["keep"]
    assert con.execute("SELECT start_time FROM deals WHERE deal_id=?", (keep,)).fetchone()[0] == "15:00"
    log = str(TMP / f"wt-{_n[0]}.jsonl")
    assert W.apply(con, p, log) == {"folded": 1}
    assert [r["deal_id"] for r in active(con)] == [keep]
    assert W.plan(con)["rows_planned"] == 0                      # idempotent
    assert W.undo(con, log) == {"undone": 1}
    assert {r["deal_id"] for r in active(con)} == {teaser, keep}
    assert con.execute("SELECT 1 FROM meta WHERE k=?", ("dup:" + teaser,)).fetchone() is None
    # an owner decision on either row leaves the pair alone
    con.execute("INSERT INTO deal_override (at, deal_id, status, by) VALUES ('2026-03-10', ?, 'restore', 'owner')",
                (teaser,))
    con.commit()
    p2 = W.plan(con)
    assert p2["rows_planned"] == 0 and p2["skipped"] == {"owner_decided": 1}, p2
    # a fold changed since is not undone
    con.execute("DELETE FROM deal_override")
    W.apply(con, W.plan(con), log + "2")
    con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (teaser,))
    con.commit()
    assert W.undo(con, log + "2") == {"changed_since": 1}


def test_job_cli_dry_run_writes_nothing():
    os.environ["ATLAS_WINDOW_TWINS"] = "0"
    try:
        con = fresh()
        ingest([WINDOWED(), TEASER()])
    finally:
        os.environ.pop("ATLAS_WINDOW_TWINS")
    a = types.SimpleNamespace(apply=False, undo=False, log=None, report=None, no_backup=True)
    assert W.cli(a) == 0
    assert len(active(con)) == 2


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} window-twin tests passed")
