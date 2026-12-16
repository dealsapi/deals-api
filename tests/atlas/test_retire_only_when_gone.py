#!/usr/bin/env python3
"""Retire only when the offer's text is gone; the offer rule at the write point; the derived hold
no_stated_offer (2026-11-29; atlas/still_on_page.py; docs/DECISIONS.md "Retire only when the offer's text is gone").

Offline (a socket guard), invented venues, temp DBs, fixed dates; the model is never called.

    .venv/bin/python tests/atlas/test_retire_only_when_gone.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_still_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_PAGE_SET", "ATLAS_RETIRE_ONLY_GONE", "ATLAS_OFFER_RULE",
          "ATLAS_HOLD_UNPRICED", "ATLAS_OFFER_RULE_KEYS", "ATLAS_PAGE_SET_SECOND_LOOK"):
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
from dealfinder.atlas import discover, doubt, page_set as P, refresh, still_on_page as S, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
P.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))

URL = "https://lantern.test/specials"
NOW = "2026-03-10T15:00:00+00:00"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu.</p>")
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
        "<p>$5 drafts</p><p>$7 margaritas</p><h2>Weekly</h2><p>Tuesday: $3 tacos all night</p>"
        "<p>Sunday brunch 11am-3pm</p><h2>Menu</h2><p>Cheeseburger $14</p><p>Fries $6</p>" + FILL + "</main></body></html>")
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


def add_deal(con, did, title, items, days, st, en, quote, status="active", url=URL):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'special', ?, ?, "
                "?, 'confirmed', ?, '2026-03-01', '2026-03-01', '2026-03-01')",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]),
                 json.dumps(days) if days is not None else None, st, en, status))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'lantern.test', 'venue_site', ?, 1, '2026-03-01')", (did, url, quote))
    con.commit()


def absent_once(con, did, at=NOW):
    con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, URL, at))
    con.execute("UPDATE deal_refresh SET verdict='absent', how=?, misses=1, first_miss_at=?, last_miss_at=? "
                "WHERE deal_id=?", (P.ABSENT_HOW, at, at, did))
    con.commit()


# ------------------------------------------------------------------------------------------------ pure helpers
def test_stated_offer_and_condition():
    assert S.offer_stated("$5 drafts") and S.offer_stated("half-price wings") and S.offer_stated("40¢ wings")
    assert S.offer_stated("sunday buy-one-get-one omakase") and S.offer_stated("kids eat free")
    assert S.offer_stated("lunch special 40.00 sashimi sampler")
    assert S.offer_stated("margaritas 8", prices=[8.0])               # an item's own price as a bare number
    assert not S.offer_stated("happy hour monday - friday 4:00pm - 7:00pm")
    assert not S.offer_stated("happy hour 4-7", prices=[7.0])         # a clock time is not the $7 price
    assert not S.offer_stated("gluten free pasta") and not S.offer_stated("free trivia at 8pm")
    assert not S.offer_stated("nfl specials running all day!")
    assert S.condition_stated("tuesday: $3 tacos") and S.condition_stated("happy hour $5 drafts")
    assert S.condition_stated("with any entree") and S.condition_stated("4-7pm")
    assert not S.condition_stated("dessert pies $3.49 baked fresh daily by the slice")
    assert not S.condition_stated("half dozen oysters with a pint of guinness $20")


def test_rule_one_finds_a_quote_still_on_the_page_folded():
    idx = S.index_of(blocks=P.page_blocks(PAGE))
    got = S.still_on(["TUESDAY:  $3 tacos all night"], [(URL, idx)])
    assert got == {"url": URL, "quote": "TUESDAY:  $3 tacos all night"}, got
    assert S.still_on(["tuesday $3 tacos, all night!"], [(URL, idx)])       # punctuation only differs
    assert S.still_on(["wednesday $2 wings"], [(URL, idx)]) is None
    assert S.still_on(["tuesday"], [(URL, idx)]) is None                      # under 8 letters: never counts


def test_offer_rule_quote_lines_and_the_line_beside():
    pg = S.page_of(URL, blocks=P.page_blocks("<html><body><p>Lunch specials</p><p>1 cheese slice & soda - lunch</p>"
                                              "<p>$9.38</p>" + FILL + "</body></html>"))
    q = ["1 cheese slice & soda - lunch"]
    assert not S.quote_lines_offer(q, [9.38])                                  # its own lines: no price
    assert S.quote_lines_offer(q, [9.38], S.near_lines(q, pg))                 # its own price on the next line
    assert not S.quote_lines_offer(["happy hour 4-6pm"], [], ["$5 drafts"])    # times-only stays times-only
    assert S.rule_applies("pageset:https://x.test/") and S.rule_applies("refresh") and S.rule_applies("rolling:x")
    assert not S.rule_applies("sweep:cell") and not S.rule_applies("agent")


def test_row_offer_stated_for_the_derived_hold():
    assert not S.row_offer_stated({"title": "Happy hour Mon-Fri 3-6pm", "items": []}, ["happy hour mon-fri 3-6pm"])
    assert S.row_offer_stated({"title": "Wings", "items": [{"name": "wings", "price": 8}]}, ["wings"])
    assert S.row_offer_stated({"title": "Party hour: 50% off food", "items": []}, ["mon-fri 4pm-5pm"])
    assert not S.row_offer_stated({"title": "NFL specials, Sun", "items": [{"name": "nfl specials", "price": None}]},
                                  ["nfl specials running all day!"])


# ------------------------------------------------------------------------------------------------ reconcile + apply
def _decide(con, offers, now, still=None):
    rows = P.page_rows(con, URL)
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    return {d["deal_id"]: d for d in P.reconcile(con, URL, "node/1", offers, rows, now, venues,
                                                 page_idx=P.page_index(P.page_blocks(PAGE)), still_check=still)
            if d.get("deal_id")}


def test_second_absence_holds_when_the_quote_is_still_on_the_page():
    con = fresh()
    add_deal(con, "tacos", "$3 tacos, Tue", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    add_deal(con, "gone", "$2 wings, Wed", [("wings", 2)], [2], None, None, "wednesday: $2 wings all night")
    absent_once(con, "tacos")
    absent_once(con, "gone")
    later = (datetime.fromisoformat(NOW) + timedelta(hours=refresh.MISS_GAP_H + 1)).isoformat()
    still = S.checkers(con, URL, "node/1", P.page_blocks(PAGE), None, "2026-03-11")
    got = _decide(con, [], later, still=still)
    assert got["tacos"]["action"] == "hold_on_page", got["tacos"]
    assert got["gone"]["action"] == "retire", got["gone"]
    # the switch off: the rule of #81 (retired on the second absence)
    os.environ["ATLAS_RETIRE_ONLY_GONE"] = "0"
    try:
        assert _decide(con, [], later, still=still)["tacos"]["action"] == "retire"
    finally:
        os.environ.pop("ATLAS_RETIRE_ONLY_GONE")
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [], list(got.values()), raw=PAGE, page_text=None, page_hash="h2", now=later,
            today="2026-03-11", res=res, rows=P.page_rows(con, URL))
    con.commit()
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st == {"tacos": "active", "gone": "expired"}, st
    r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='tacos'").fetchone()
    assert tuple(r) == ("absent", S.STILL_ON_PAGE), tuple(r)
    assert doubt.doubts(con, ["tacos"], later) == {"tacos": "still_on_page"}      # held: not served
    # a later read while the quote stays: held again, never retired by age
    much_later = (datetime.fromisoformat(NOW) + timedelta(days=30)).isoformat()
    got = _decide(con, [], much_later, still=still)
    assert got["tacos"]["action"] == "hold_on_page", got["tacos"]


def test_unretire_job_moves_retired_rows_whose_quote_stays_to_held():
    con = fresh()
    add_deal(con, "tacos", "$3 tacos, Tue", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    add_deal(con, "gone", "$2 wings, Wed", [("wings", 2)], [2], None, None, "wednesday: $2 wings all night")
    add_deal(con, "owned", "$5 drafts", [("drafts", 5)], None, None, None, "$5 drafts")
    from dealfinder.atlas import lineage, overrides, writer
    lineage.put_snapshot(con, "\n".join(P.page_blocks(PAGE)), URL, NOW)
    for did in ("tacos", "gone", "owned"):
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses) VALUES (?,?, 'absent', ?, 1)",
                    (did, URL, P.ABSENT_HOW))
        refresh.save_retirement(con, did, {"url": URL, "reason": "pageset:absent"}, {"verdict": "gone"},
                                {"text": "x", "kind": "page_set"}, NOW, "sonnet")
        refresh.expire(con, did, URL, "absent on two page-set reads", "h", NOW, {"deals": {"expired": 0}})
    overrides.decide(con, "owned", "unserved", "owner: not this one")
    con.commit()
    dry = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=False)
    assert (dry["candidates"], dry["moved"], dry["owner_decision"], dry["gone"]) == (3, 1, 1, 1), dry
    assert con.execute("SELECT status FROM deals WHERE deal_id='tacos'").fetchone()[0] == "expired"   # dry run
    got = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=True)
    assert got["moved"] == 1 and got["moves"][0]["deal_id"] == "tacos", got
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st == {"tacos": "active", "gone": "expired", "owned": "expired"}, st
    r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='tacos'").fetchone()
    assert tuple(r) == ("absent", S.STILL_ON_PAGE), tuple(r)
    assert con.execute("SELECT status FROM deal_change WHERE old_deal_id='tacos' AND source=? ",
                       (S.UNRETIRE_SOURCE,)).fetchone()[0] == "restored"
    assert con.execute("SELECT restored_by FROM refresh_retirement WHERE deal_id='tacos'").fetchone()[0]
    assert doubt.doubts(con, ["tacos"], NOW) == {"tacos": "still_on_page"}        # nothing becomes served
    # run again: nothing left to move (idempotent)
    assert S.unretire(con, "2026-03-10T00:00:00+00:00", apply=True)["moved"] == 0
    assert writer is not None


def test_hold_unpriced_marks_served_unpriced_rows_and_clears_by_itself():
    con = fresh()
    add_deal(con, "hh", "Happy hour Mon-Fri 3-6pm", [], [0, 1, 2, 3, 4], "15:00", "18:00", "happy hour mon-fri 3-6pm")
    add_deal(con, "tacos", "$3 tacos, Tue", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    dry = S.hold_unpriced(con, apply=False)
    assert dry["served"] == 2 and dry["held"] == 1 and dry["sample"][0]["deal_id"] == "hh", dry
    S.hold_unpriced(con, apply=True)
    assert doubt.doubts(con, ["hh", "tacos"], NOW) == {"hh": "no_stated_offer"}
    os.environ["ATLAS_HOLD_UNPRICED"] = "0"
    try:
        assert doubt.doubts(con, ["hh"], NOW) == {}
    finally:
        os.environ.pop("ATLAS_HOLD_UNPRICED")
    # (2026-12-15) a later read gives it a priced quote only: a happy hour is judged by what it is served with, so it
    # stays held (unpriced-fill reads its page for the price)
    con.execute("UPDATE evidence SET quote='happy hour mon-fri 3-6pm $5 drafts' WHERE deal_id='hh'")
    con.commit()
    assert doubt.doubts(con, ["hh"], NOW) == {"hh": "no_stated_offer"}
    # ... and once the row itself states the price (a fill, a re-read), the hold lifts by itself
    con.execute("""UPDATE deals SET items='[{"name": "drafts", "price": 5}]' WHERE deal_id='hh'""")
    con.commit()
    assert doubt.doubts(con, ["hh"], NOW) == {}
    assert S.hold_unpriced(con, apply=False)["held"] == 0


def test_write_point_refuses_an_unpriced_page_set_offer():
    con = fresh()
    hh = {"label": "happy hour", "kind": "happy_hour", "deal_type": "happy_hour", "items": [],
          "windows": [{"days": [0, 1, 2, 3], "start": "16:00", "end": "18:00"}], "valid_from": None, "valid_to": None,
          "gates": [], "conditions": None, "locations": [], "quotes": ["happy hour", "monday - thursday 4pm - 6pm"]}
    tacos = {"label": "$3 tacos", "kind": "day_special", "deal_type": "special", "items": [{"name": "tacos", "price": 3}],
             "windows": [{"days": [1], "start": None, "end": None}], "valid_from": None, "valid_to": None,
             "gates": [], "conditions": None, "locations": [], "quotes": ["tuesday: $3 tacos all night"]}
    # the cleaner drops a price-less offer already; the write point is the one rule for every path, so it is checked
    # here with the offer as the cleaner would pass it
    offers = [dict(hh, title="Happy hour, Mon-Thu 4-6pm", window_notes=[]), dict(tacos, title="$3 tacos, Tue",
                                                                                   window_notes=[])]
    venues = {"node/1": dict(con.execute("SELECT * FROM venues").fetchone())}
    ds = P.reconcile(con, URL, "node/1", offers, [], NOW, venues, page_idx=P.page_index(P.page_blocks(PAGE)))
    assert [d["action"] for d in ds] == ["new", "new"], ds
    res = {"deals": {"confirmed": {}, "expired": 0}}
    out = P.apply(con, URL, "node/1", offers, ds, raw=PAGE, page_text=None, page_hash="h", now=NOW, today="2026-03-10",
                  res=res, rows=[])
    con.commit()
    by = {r["offer"]: r["outcome"] for r in out["results"]}
    assert "no_stated_offer" in by[0], by
    titles = [r[0] for r in con.execute("SELECT title FROM deals")]
    assert titles and all("Happy hour" not in t for t in titles), titles
    assert S.write_refusal(con, {"items": [], "_quotes": ["happy hour"]}, [{"quote": "happy hour 4-6pm"}], None)
    assert S.write_refusal(con, {"items": [{"name": "tacos", "price": 3}]}, [{"quote": "tuesday $3 tacos"}], None) is None


def test_jobs_are_store_only():
    from types import SimpleNamespace as ns
    from dealfinder.atlas import jobs
    assert jobs.store_only_job(ns(cmd="unretire-still-on-page")) == "unretire-still-on-page"
    assert jobs.store_only_job(ns(cmd="hold-unpriced")) == "hold-unpriced"


# ------------------------------------------------------------------------------------------------ review of #88
def test_review88_a_quote_needs_distinctive_content():
    # times-only and bare happy-hour lines never keep a row held; a priced or worded line does
    for q in ("happy hour", "happy hour monday - friday 3:00 - 6:00pm", "join us for happy hour mon-thurs from 4-6pm",
              "hours | mon-fri 4pm-7:30pm sunday 12pm-4pm at bar only", "4pm-7pm daily"):
        assert not S.distinctive(q), q
    for q in ("monday $5 margaritas 11:00 am - 02:00 am", "tuesday: $3 tacos all night",
              "taco tuesday beef, chicken, potato, turkey, or fried fish tacos."):
        assert S.distinctive(q), q
    idx = P.page_index(P.page_blocks("<p>Happy hour monday - friday 3:00 - 6:00pm</p>" + FILL))
    assert S.still_on(["happy hour monday - friday 3:00 - 6:00pm"], [(URL, idx)]) is None


def test_review88_offer_pattern_freebies_n_for_1_percent_kids():
    yes = ("ten free wings with every pitcher", "every tuesday free wine tasting a new winery every week.",
           "kids eat free with the purchase of an adult meal!", "kids eat free must purchase 1 entree to redeem",
           "mon - thur happy hour 2-4-1 rail cocktails and pints 5pm-8pm", "happy hour in empanadas 2x1",
           "all martinis step into the limelight, offered at 50%.", "fries and a draft for 15$!",
           "burger night! buy a burger, get a beer", "five dollar margaritas",
           "order a large bites item or burger and enjoy a happy hour beer on us!", "bogo entree", "half price wine")
    no = ("gluten free pasta", "free wifi", "free live music", "100% agave tequila", "5% abv lager", "free parking",
          "happy hour 4-7pm", "call (718) 555-0120", "you can count on us")
    for q in yes:
        assert S.offer_stated(q), q
    for q in no:
        assert not S.offer_stated(q), q
    # one pattern for both rules: the write point and the derived hold agree
    assert S.quote_lines_offer(["kids eat free with the purchase of an adult meal!"], [])
    assert S.row_offer_stated({"title": "Kids eat free", "items": []}, ["kids eat free with the purchase of an adult meal!"])


def test_review88_unpriced_rows_retire_and_other_retirements_stay():
    con = fresh()
    add_deal(con, "hh", "Happy hour Tue 5-7pm", [], [1], "17:00", "19:00", "tuesday: $3 tacos all night")
    con.execute("UPDATE evidence SET quote='taco tuesday beef, chicken, potato, turkey, or fried fish tacos' "
                "WHERE deal_id='hh'")
    add_deal(con, "dup", "$3 tacos, Tue", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    add_deal(con, "tacos", "$3 tacos, Tue (2)", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    from dealfinder.atlas import lineage
    lineage.put_snapshot(con, "\n".join(P.page_blocks(PAGE)), URL, NOW)
    for did in ("hh", "dup", "tacos"):
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses) VALUES (?,?, 'absent', ?, 1)",
                    (did, URL, P.ABSENT_HOW))
        refresh.save_retirement(con, did, {"url": URL, "reason": "pageset:absent"}, {"verdict": "gone"},
                                {"text": "x", "kind": "page_set"}, NOW, "sonnet")
        refresh.expire(con, did, URL, "absent on two page-set reads", "h", NOW, {"deals": {"expired": 0}})
    # a later path marked "dup" a duplicate: not this job's to undo
    con.execute("INSERT OR REPLACE INTO meta VALUES ('rej:dup', 'pageset_duplicate:tacos')")
    con.commit()
    got = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=True)
    assert (got["moved"], got["no_offer"], got["other_reason"]) == (1, 1, 1), got
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st == {"hh": "expired", "dup": "expired", "tacos": "active"}, st
    assert con.execute("SELECT v FROM meta WHERE k='rej:dup'").fetchone()[0] == "pageset_duplicate:tacos"
    # rule 1 at read time: the unpriced row is not held (retires on the second absence as before)
    still = S.checkers(con, URL, "node/1", P.page_blocks(PAGE), None, "2026-03-11")
    r = dict(con.execute("SELECT * FROM deals WHERE deal_id='hh'").fetchone(), r_quote=None)
    assert still(r) is None


def test_review88_replay_keeps_still_on_page_held_and_a_later_read_clears_it():
    con = fresh()
    add_deal(con, "tacos", "$3 tacos, Tue", [("tacos", 3)], [1], None, None, "tuesday: $3 tacos all night")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at) VALUES "
                "(?,?, 'absent', ?, 1, ?, ?)", ("tacos", URL, S.STILL_ON_PAGE, NOW, NOW))
    con.commit()
    later = (datetime.fromisoformat(NOW) + timedelta(days=3)).isoformat()
    rows = P.page_rows(con, URL)
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    # a replay of a saved answer that leaves it out: never retired, left exactly as held
    ds = P.reconcile(con, URL, "node/1", [], rows, later, venues, page_idx=P.page_index(P.page_blocks(PAGE)),
                     replay=True, still_check=lambda r: None)
    assert [d["action"] for d in ds if d.get("deal_id") == "tacos"] == ["absent"], ds
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [], ds, raw=PAGE, page_text=None, page_hash="h2", now=later, today="2026-03-13",
            res=res, rows=rows, replay=True)
    con.commit()
    assert con.execute("SELECT status FROM deals WHERE deal_id='tacos'").fetchone()[0] == "active"
    assert tuple(con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='tacos'").fetchone()) == \
        ("absent", S.STILL_ON_PAGE)
    # a later read that has the offer again: matched and confirmed, the hold clears (served)
    tacos = {"label": "$3 tacos", "kind": "day_special", "deal_type": "special", "items": [{"name": "tacos", "price": 3}],
             "windows": [{"days": [1], "start": None, "end": None}], "valid_from": None, "valid_to": None,
             "gates": [], "conditions": None, "locations": [], "quotes": ["tuesday: $3 tacos all night"],
             "title": "$3 tacos, Tue", "window_notes": []}
    rows = P.page_rows(con, URL)
    ds = P.reconcile(con, URL, "node/1", [tacos], rows, later, venues, page_idx=P.page_index(P.page_blocks(PAGE)))
    acts = [d["action"] for d in ds if d.get("deal_id") == "tacos"]
    assert acts and acts[0] in ("confirm", "rewrite"), ds
    P.apply(con, URL, "node/1", [tacos], ds, raw=PAGE, page_text=None, page_hash="h3", now=later, today="2026-03-13",
            res={"deals": {"confirmed": {}, "expired": 0}}, rows=rows)
    con.commit()
    v, how = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='tacos'").fetchone()
    assert v == "present" and how != S.STILL_ON_PAGE, (v, how)
    assert doubt.doubts(con, ["tacos"], later) == {}


if __name__ == "__main__":
    fns =[v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} retire-only-when-gone tests passed")
