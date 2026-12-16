#!/usr/bin/env python3
"""(m67, 2026-11-24) Regular menu prices served as deals: the shared service-hours check (discover.service_window,
read by time_limited, meal_special, the strong-name test and the format exception), tier rule v9 (`service_hours`:
stored rows re-judged from their stored terms, unserved, reversible), and everyday staple prices withheld from
"deals" / "specials" asks (rank.everyday_withheld). Offline: a temp DB, no fetch, no LLM.

    .venv/bin/python tests/atlas/test_service_hours.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-service-hours-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_SERVICE_HOURS", None)
os.environ.pop("ATLAS_EVERYDAY_DEAL_ASKS", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import discover as D, intent as I, overrides, rank, store, tiers as T  # noqa: E402

# the three rule paths the brief named (op61 / f66 / r66 rows, terms as stored)
RIVAS = {"title": "Rivas garden melt $9, 8am-12pm daily", "deal_type": "price_point",
         "summary": "Rivas garden melt sandwich for $9, listed on the breakfast menu served every day 8am-12pm.",
         "items": [{"name": "rivas garden melt", "price": 9.0}], "start_time": "08:00", "end_time": "12:00", "price": 9.0}
RIVAS_Q = "rivas garden melt $9.00 sweet garden ciabatta with sauteed peppers, zucchini, and caramelized onions"
VERDE = {"title": "Weekday lunch 11am-3pm: $18 trio or burrito bowl, $20 tampiqueña, $22 tacos al carbon",
         "summary": "Lunch menu Monday through Friday 11am-3pm with set prices on the Verde trio, burrito bowl and tampiqueña.",
         "items": [{"name": "verde trio", "price": 18.0}, {"name": "burrito bowl", "price": 18.0},
                   {"name": "tampiqueña", "price": 20.0}, {"name": "tacos al carbon", "price": 22.0}],
         "days": [0, 1, 2, 3, 4], "start_time": "11:00", "end_time": "15:00", "price": 18.0, "deal_type": "price_point"}
VERDE_Q = "lunch monday-friday 11am-3pm verde trio $18 enchilada choose 3 tostada select chicken fajita or prime beef"
FIRE = {"title": "Weekend brunch $28.99 Sat-Sun 11am-3pm; kids (4-11) $18.99, with unlimited steak & shrimp",
        "summary": "Weekend brunch Saturday and Sunday 11:00-15:00 at $28.99 per adult and $18.99 for kids aged 4-11",
        "items": [{"name": "brunch", "price": 28.99}, {"name": "kids (4-11) brunch", "price": 18.99}],
        "days": [5, 6], "start_time": "11:00", "end_time": "15:00", "price": 28.99, "deal_type": "price_point"}
FIRE_Q = "brunch sat + sun: 11am - 3pm $28.99 / kids (4-11) $18.99 *now with unlimited steak & shrimp!*"


def row(title, summary="", items=None, days=None, st=None, en=None, price=None, deal_type="special", **kw):
    return {"title": title, "summary": summary, "items": items or [], "days": days, "start_time": st, "end_time": en,
            "price": price, "deal_type": deal_type, **kw}


def test_service_window_reads_the_three_paths_as_menu_hours():
    assert D.service_window(RIVAS, RIVAS_Q)
    assert D.service_window(VERDE, VERDE_Q)
    assert D.service_window(FIRE, FIRE_Q)
    assert D.service_window(row("$10 grilled cheese sandwich, weekday lunch hours Wed-Fri 11:30am-1:30pm",
                                items=[{"name": "grilled cheese sandwich", "price": 10.0}], days=[2, 3, 4],
                                st="11:30", en="13:30", price=10.0))
    assert D.service_window(row("Friday lunch 11am-5pm: cobb salad $20, burger $18, chicken sandwich $16",
                                items=[{"name": "cobb salad", "price": 20.0}, {"name": "burger", "price": 18.0}],
                                days=[4], st="11:00", en="17:00", price=16.0))


def test_service_window_keeps_real_offers():
    # a special word, a set price, a drink at the meal, a named day, a short window, a price far under the usual
    keep = [
        row("Lunch special $12.95, 11am-3pm Mon-Fri: entree + soup + rice", days=[0, 1, 2, 3, 4], st="11:00", en="15:00",
            price=12.95),
        row("$12 shrimp or fish tacos on Tuesday", "Taco Tuesday: shrimp or fish tacos for $12, at lunch hours 11am-3pm.",
            days=[1], st="11:00", en="15:00", price=12.0),
        row("Sunday brunch 11am-3pm: $5 drafts", items=[{"name": "draft beer", "price": 5.0}], days=[6], st="11:00",
            en="15:00", price=5.0),
        row("Two plain slices for $5, weekday lunch 11:30am-3:30pm", days=[0, 1, 2, 3, 4], st="11:30", en="15:30",
            price=5.0),
        row("Weekday lunch: any 2 rolls $13 or 3 rolls $16", days=[0, 1, 2, 3, 4], price=13.0),
        row("Weekday lunch hotpot $29.99, Mon-Fri 12pm-1pm", days=[0, 1, 2, 3, 4], st="12:00", en="13:00", price=29.99),
        row("Saturday dinner: seafood enchilada and taco al carbon $23.99", days=[5], price=23.99,
            items=[{"name": "seafood enchilada and taco al carbon", "price": 23.99}]),
        row("$20 steak sandwich and $1 wings, weekday lunch 12-3pm", days=[0, 1, 2, 3, 4], st="12:00", en="15:00",
            items=[{"name": "steak sandwich", "price": 20.0}, {"name": "wings", "price": 1.0}], price=1.0),
        row("Weekday lunch 11am-3pm: soup and sandwich $14", days=[0, 1, 2, 3, 4], st="11:00", en="15:00",
            regular_price=18.0, price=14.0),
        row("$13 weekday lunch with burger, bucatini or Caesar, Mon-Fri 12-4pm", days=[0, 1, 2, 3, 4], st="12:00",
            en="16:00", price=13.0),
    ]
    for r in keep:
        assert not D.service_window(r), r["title"]
    # no window: nothing to misread
    assert not D.service_window(row("$9 breakfast menu melt", price=9.0))


def test_the_three_paths_reject_the_menu_and_the_switch_restores_them():
    for r, q in ((RIVAS, RIVAS_Q), (VERDE, VERDE_Q), (FIRE, FIRE_Q)):
        basis, why = D.discount_basis(r, "venue", None, q)
        assert why is not None, (r["title"], basis)
        with D.service_check(False):
            basis_off, why_off = D.discount_basis(r, "venue", None, q)
        assert why_off is None and basis_off, (r["title"], why_off)
    # each path by name: (a) time_limited, (b) meal_special, (c) the format exception
    assert not D.time_limited(RIVAS, None, RIVAS_Q)
    assert D.meal_special(VERDE, VERDE_Q) is None
    assert D.discount_basis(FIRE, "venue", None, FIRE_Q)[1] == "menu_price"
    os.environ["ATLAS_SERVICE_HOURS"] = "0"
    try:
        assert D.discount_basis(RIVAS, "venue", None, RIVAS_Q)[1] is None
        assert D.meal_special(VERDE, VERDE_Q) == "lunch_special"
    finally:
        os.environ.pop("ATLAS_SERVICE_HOURS", None)
    # bottomless brunch DRINKS stay an offer (the format exception is for them)
    mim = row("Weekend brunch: $25 bottomless mimosas", items=[{"name": "bottomless mimosas", "price": 25.0}],
              days=[5, 6], st="10:00", en="15:00", price=25.0)
    assert D.discount_basis(mim, "venue", None, "")[1] is None


VENUE = {"venue_id": "node/9", "name": "Rivas Coffee", "addr": "1 Main St", "amenity": "cafe",
         "website": "https://rivas.example/", "lat": 29.76, "lon": -95.36}
PAD = " " + "-" * 600


def _put(con, d, quote, basis, vid="node/9"):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) VALUES "
                "(?,?,?,?,?,?,?,?,?,'osm')", (vid, VENUE["name"], store.norm(VENUE["name"]), "cafe", VENUE["lat"],
                                              VENUE["lon"], store.cell_of(VENUE["lat"], VENUE["lon"]), VENUE["website"],
                                              VENUE["addr"]))
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", **d},
                            {"basis": basis, "category": ["food"]},
                            [{"url": "https://rivas.example/menu/breakfast-menu/", "kind": "venue_site", "quote": quote,
                              "page_confirmed": 1}])
    con.commit()
    return did


def test_tier_rule_v9_unserves_stored_rows_reversibly_and_owner_overrides_win():
    con = store.connect()
    did = _put(con, RIVAS, RIVAS_Q, ["special_price", "time_limited"])
    page = f"rivas coffee 1 main st breakfast menu {RIVAS_Q} served every day 8am-12pm" + PAD
    assert T.tier_deal(con, did, page) == "unserved"
    reasons, feat = con.execute("SELECT reasons, features FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    assert reasons == "service_hours", reasons
    without = json.loads(feat)["without_service_hours"]
    assert without[0] in ("stated", "confirmed"), without
    assert T.load(con, [did])[did]["tier"] == "unserved"
    # the off switch serves the tier it had without the check, at once, with no re-tier
    os.environ["ATLAS_SERVICE_HOURS"] = "0"
    try:
        t = T.load(con, [did])[did]
        assert t["tier"] == without[0] and "service_hours_off" in t["reasons"], t
        # (review of #67) and debug.withheld does not list a row the switch serves again
        from dealfinder.atlas import search as SR
        assert did not in SR.withheld_rows(con, [], [{"venue_id": "node/9", "distance_m": 10}])
    finally:
        os.environ.pop("ATLAS_SERVICE_HOURS", None)
    from dealfinder.atlas import search as SR
    assert SR.withheld_rows(con, [], [{"venue_id": "node/9", "distance_m": 10}])[did]["reason"] == "service_hours"
    # a row whose page this run did not read is re-judged from its stored terms too (`jobs tiers --no-fetch`)
    did2 = _put(con, VERDE, VERDE_Q, ["lunch_special", "special_price", "time_limited"], vid="node/10")
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?, 'confirmed', '', '{}', ?, '2026-11-24T10:00:00+00:00', 'page', 8, '2026-11-24')",
                (did2, "https://rivas.example/menu/breakfast-menu/"))
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, dry_run=True)
    assert got["by_reason"].get("service_hours", 0) >= 1, got
    T.backfill(con, pages={}, fetch=False)
    t2 = T.load(con, [did2])[did2]
    assert t2["tier"] == "unserved" and t2["reasons"] == "service_hours", t2
    # menu rows are never touched; a real special is never touched
    assert not D.service_hours_drop(RIVAS, ["everyday_value"], RIVAS_Q)
    hh = row("Happy hour Mon-Fri 4-7pm: $5 drafts", days=[0, 1, 2, 3, 4], st="16:00", en="19:00", price=5.0)
    assert not D.service_hours_drop(hh, ["special_price", "time_limited"], "happy hour mon-fri 4-7pm $5 drafts")
    # the owner's decision holds whatever the rule says
    overrides.decide(con, did, "unserved", "owner test", commit=True)
    T.tier_deal(con, did, page)
    assert con.execute("SELECT reasons FROM deal_tier WHERE deal_id=?", (did,)).fetchone()[0] == overrides.REASON


def _ev(title, url="https://cafe.example/menu", quote=None, basis=("everyday_value",)):
    return {"deal_id": "x", "scope": "venue", "title": title, "tags": {"basis": list(basis)},
            "evidence": [{"url": url, "quote": quote or title.lower()}]}


def test_everyday_prices_are_withheld_from_deal_asks_only():
    now = datetime(2026, 11, 24, 12, 0)
    deals = I.parse("lunch deals near me", now)
    specials = I.parse("dinner specials nearby tonight", now)
    cheap = I.parse("cheapest lunch around here", now)
    under = I.parse("breakfast under $10 near me", now)
    item = I.parse("any wings specials around here?", now)
    plain = I.parse("late night food near me", now)
    assert deals["deal_words"] and specials["deal_words"] and not plain["deal_words"]
    slice_ = _ev("$3.25 cheese pizza slice")
    assert rank.everyday_withheld(slice_, deals) and rank.everyday_withheld(slice_, specials)
    for i in (cheap, under, item, plain):
        assert not rank.everyday_withheld(slice_, i), i
    # the row's own page or words call it an offer: kept
    assert not rank.everyday_withheld(_ev("$9.99 square value meal: pizza + wings"), deals)
    assert not rank.everyday_withheld(_ev("$1 hot dogs", url="https://bar.example/specials"), deals)
    # (review of #67) offers the panel replay withheld: a BOGO, a "for only $6" add-on combo, a happenings page
    assert not rank.everyday_withheld(_ev("$7.00 chicken wing", quote="chicken wing $7.00 chicken wing buy 1 get 1 free"), deals)
    assert not rank.everyday_withheld(_ev("$6 sandwich combo", quote="add chips and any drink to a sandwich for only $6"), deals)
    assert not rank.everyday_withheld(_ev("$5 burgers", url="https://pub.example/happenings"), deals)
    # a chain's value menu and any discount row: never withheld
    assert not rank.everyday_withheld(_ev("Luxe value menu from $1.39", basis=("standing_value_menu",)), deals)
    assert not rank.everyday_withheld(_ev("$5 drafts", basis=("special_price", "time_limited")), deals)
    os.environ["ATLAS_EVERYDAY_DEAL_ASKS"] = "1"
    try:
        assert not rank.everyday_withheld(slice_, deals)
    finally:
        os.environ.pop("ATLAS_EVERYDAY_DEAL_ASKS", None)


def test_rank_all_leaves_withheld_rows_out_and_says_so():
    now = datetime(2026, 11, 24, 12, 0).astimezone()
    v = {"venue_id": "node/5", "name": "Slice Shop", "lat": 40.7, "lon": -74.0, "distance_m": 100, "amenity": "restaurant",
         "opening_hours": "Mo-Su 10:00-22:00"}
    d = {"deal_id": "ev1", "scope": "venue", "venue_id": "node/5", "title": "$3.25 cheese pizza slice", "deal_type": "price_point",
         "price": 3.25, "items": [{"name": "cheese pizza slice", "price": 3.25}], "trust": "confirmed", "venue": v,
         "tags": {"basis": ["everyday_value"], "family": ["slice"], "item": ["pizza", "slice"], "category": ["food"]},
         "evidence": [{"url": "https://slice.example/menu", "quote": "cheese slice 3.25", "kind": "venue_site"}]}
    res = rank.rank_all([d], {"now": now, "intent": I.parse("lunch deals near me", now)})
    assert not res["deals"] and res["withheld"] == ["ev1"], res
    res = rank.rank_all([d], {"now": now, "intent": I.parse("cheap lunch near me", now)})
    assert res["withheld"] == [], res


def test_review_67_lunch_specials_heading_and_pre_fix_spelling_keep_the_offer():
    # La Fisheria (both blind readers: a real lunch special): the "lunch specials" heading sits right above the quote
    tacos = row("Weekday lunch tacos $14.95-$17.95 (two per order), Mon-Fri 11am-3pm", days=[0, 1, 2, 3, 4],
                st="11:00", en="15:00", items=[{"name": "tacos de pescado", "price": 15.95}], price=14.95)
    q = "tacos de pescado (*gf) $15.95 beer battered fish, coleslaw, chipotle mayo"
    page = ("monday-friday 11:00 am - 3:00 pm " + "x " * 60 + "tacos lunch specials|with refried black beans and mexican "
            "style rice (two tacos per order) " + q)
    head = D.service_heading(page, q)
    assert head == "lunch specials", head
    assert D.service_hours_drop(tacos, ["lunch_special", "special_price", "time_limited"], q)
    assert not D.service_hours_drop(tacos, ["lunch_special", "special_price", "time_limited"], f"{q} {head}")
    # a "breakfast special" far from the quote (an FAQ, a menu link) does not count
    assert D.service_heading("breakfast special " + "y " * 400 + q, q) == ""
    # "pre fix" is the page's spelling of a prix fixe
    assert not D.service_window(row("Pre-fix lunch $20.95, Tue-Thu until 3pm", days=[1, 2, 3], en="15:00", price=20.95))


def test_extraction_prompt_says_menu_hours_are_not_offer_hours():
    assert "A meal's own menu is NOT a special" in D.EXTRACT_PROMPT
    assert "The hours a menu is served" in D.EXTRACT_PROMPT


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
