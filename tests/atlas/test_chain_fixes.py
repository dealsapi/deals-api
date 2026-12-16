"""Offline tests for chain offers' not-a-deal holds, breakfast meal period and channel (dealfinder/atlas/chain_fixes.py;
the kinds not_deal / meal_period / channel of `jobs chain-repair`). No network, no model; each test on its own
temporary atlas DB.

    .venv/bin/python tests/atlas/test_chain_fixes.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_fixes_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
for k in ("ATLAS_CHAIN_HOLDS", "ATLAS_CHAIN_TERMS", "ATLAS_CHAIN_FIXES"):
    os.environ.pop(k, None)
os.environ["ATLAS_CHAIN_TERMS"] = "0"      # (2026-12-08) on by default now; these tests read the off path
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import chain_fixes as F  # noqa: E402
from dealfinder.atlas import chain_offers as C  # noqa: E402
from dealfinder.atlas import chain_repair as R  # noqa: E402
from dealfinder.atlas import rank, store  # noqa: E402

URL = "https://www.examplechain.test/deals"
_n = [0]
MCD_PAGE = ("order now free medium fries with $1 minimum purchase. get a free medium fries in the app breakfast? make it "
            "an extra value meal your wallet just said thanks! get a $5 sausage mcmuffin with egg meal with hash browns "
            "and a small premium roast coffee-for a limited time only. *price and participation vary.")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def row(**kw):
    o = {"offer_id": "o1", "brand_key": "examplechain", "title": "$6.99 soup of the day", "terms": "", "price": 6.99,
         "items": json.dumps([{"name": "soup of the day", "price": 6.99}]), "participating": 0, "channel": "any",
         "gates": "[]", "tags": "{}", "status": "active", "dayparts": "[]",
         "sources": json.dumps([{"url": URL, "quote": "$6.99 soup of the day", "kind": "brand_site"}]),
         "windows": json.dumps([{"days": None, "start_time": None, "end_time": None}]),
         "checked_at": "2026-12-01T00:00:00+00:00", "first_seen": "2026-11-20T00:00:00+00:00"}
    o.update(kw)
    return o


def put(con, **kw):
    o = row(**kw)
    cols = [c for c in C._COLS if c in o]
    con.execute(f"INSERT INTO chain_offer ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [o[c] for c in cols])
    con.commit()
    return o


# ---------------------------------------------------------------- not_deal
def test_not_deal_classes_from_the_full_read():
    """The full read's not-a-deal rows (read1, both readers): a soup of the day (Subway's meal of the day was here until 2026-12-09), The Human Bean's points
    redemptions, Taco Bell's $0.00 app reward, McDonald's under-$3 menu with no item priced."""
    assert F.not_deal_of(row())["class"] == "everyday_price"
    # (2026-12-09, owner rule) a chain's priced meal / combo of the day is a named daily special: a deal
    meal = row(title="$6.99 meal of the day", items=json.dumps([{"name": "meal of the day", "price": 6.99}]),
               sources=json.dumps([{"url": URL, "quote": "$6.99 meal of the day", "kind": "brand_site"}]))
    assert F.not_deal_of(meal) is None, F.not_deal_of(meal)
    assert F.not_deal_of(row(title="combo of the day $8.49", price=8.49))  is None
    assert F.not_deal_of(row(title="meal of the day", price=None, items="[]"))["class"] in ("everyday_price", "no_price")
    hb = row(title="$3 off food or drink order with 300 app beans", price=None, items="[]",
             terms="App rewards members can redeem 300 beans for $3 off a qualifying food and drink order.")
    assert F.not_deal_of(hb)["class"] == "per_user"
    tb = row(title="Chips and nacho supreme dip for $0.00 as an app-only rewards item", price=0.0,
             terms="Shows at $0.00 and is redeemable only as an exclusive reward in the app", gates='["app","loyalty"]')
    assert F.not_deal_of(tb)["class"] == "per_user"
    u3 = row(title="Under $3 menu: sausage McMuffin, hash browns, McDouble, McChicken", price=None,
             items=json.dumps([{"name": "mcdouble", "price": None}, {"name": "mcchicken", "price": None}]),
             terms="Standing under-$3 value menu.", sources=json.dumps([{"url": URL, "quote": "under $3 menu", "kind": "brand_site"}]))
    # (2026-12-10, owner direction) a menu at a price ceiling is a deal at the ceiling, not held
    assert F.not_deal_of(u3) is None and F.ceiling_price(u3) == 3.0
    from dealfinder.atlas import chain_offers as CO
    d = CO.as_deal({**u3, "offer_id": "u3", "brand_key": "mcdonalds", "status": "active", "confidence": "high",
                    "tags": "{}", "windows": "[]", "gates": "[]"})
    assert d["price"] == 3.0 and d["price_label"] == "under $3", d
    assert F.ceiling_price(row(title="$5 and under value menu", price=None, items="[]")) == 5.0
    assert F.ceiling_price(row(title="$7.99 dave's single combo", price=7.99)) is None
    assert F.not_deal_of(row(title="Unlimited refills on bottomless items when you dine in", price=None, items="[]",
                             sources=json.dumps([{"url": URL, "quote": "bottomless refills", "kind": "brand_site"}])))["class"] == "no_price"


def test_not_deal_leaves_real_offers_alone():
    for kw in ({"title": "Taco Tuesday: $2 tacos", "price": 2.0},
               {"title": "Soup of the day $3 off on Mondays", "price": None},
               {"title": "$6 margarita of the month, available all day, every day", "price": 6.0},
               {"title": "Rewards members: free chips and salsa with every visit", "price": None},
               {"title": "Free 24 oz iced tea with $5 minimum on Tuesdays for loyalty members", "price": None},
               {"title": "$23 beer or cider, cheeseburger & movie ticket on Wednesday nights", "price": 23.0},
               {"title": "Under $3 menu: McDouble $2.79, McChicken $2.49", "price": 2.49},
               {"title": "Free drink with any meal on Fridays", "price": None},
               {"title": "2 tacos for 5 bucks every Tuesday", "price": 5.0},
               {"title": "Redeem 2 for $5 Whoppers in the app", "price": 5.0},
               {"title": "Soup of the day and half sandwich combo $7.99 value", "price": 7.99}):
        o = row(items="[]", **kw)
        o["sources"] = json.dumps([{"url": URL, "quote": kw["title"].lower(), "kind": "brand_site"}])
        assert F.not_deal_of(o) is None, (kw, F.not_deal_of(o))


def test_a_not_deal_hold_lifts_when_the_row_is_reworded_and_the_switch_reads_none():
    con = fresh_db()
    put(con)
    p = R.plan(con, kinds=R.FIX_KINDS, served_only=False)
    assert [o["hold"]["kind"] for o in p["rows"]] == ["not_deal"], p
    log = str(TMP / f"log{_n[0]}.jsonl")
    R.apply(con, p, log)
    assert R.held(con) == {"o1": "not_deal"}
    assert not [d for d in C.served(con, ["examplechain"])], "a held row is not served"
    os.environ["ATLAS_CHAIN_FIXES"] = "0"
    try:
        assert R.held(con) == {} and C.served(con, ["examplechain"])
    finally:
        os.environ.pop("ATLAS_CHAIN_FIXES")
    con.execute("UPDATE chain_offer SET title='$6.99 soup of the day on Mondays' WHERE offer_id='o1'")
    assert R.held(con) == {}, "a reworded row no class fits is served again"
    con.execute("UPDATE chain_offer SET title='$6.99 soup of the day' WHERE offer_id='o1'")
    assert R.undo(con, log) == {"undone": 1} and R.held(con) == {}


def test_the_write_point_never_marks_and_an_owner_decision_lifts_a_hold():
    """(review) a write-point mark had no change record and came back after --undo: the job alone marks."""
    con = fresh_db()
    C._put(con, row())
    assert R.held(con) == {}
    p = R.plan(con, kinds=R.FIX_KINDS, served_only=False)
    R.apply(con, p, str(TMP / f"log{_n[0]}.jsonl"))
    assert R.held(con) == {"o1": "not_deal"}
    C.log_change(con, "o1", "examplechain", "override", {}, {"status": "active"}, "owner", None, "owner", "approved", "owner")
    assert R.held(con) == {}, "an owner decision after the mark wins"


def test_a_lapsed_not_deal_mark_never_blocks_a_later_change():
    con = fresh_db()
    put(con, brand_key="mcdonalds")
    R.apply(con, R.plan(con, kinds=R.FIX_KINDS, served_only=False), str(TMP / f"log{_n[0]}a.jsonl"))
    con.execute("UPDATE chain_offer SET title='$4 breakfast meal', items='[]', terms='excludes delivery.' WHERE offer_id='o1'")
    assert R.held(con) == {}
    p = R.plan(con, kinds=R.FIX_KINDS, served_only=False)
    res = R.apply(con, p, str(TMP / f"log{_n[0]}b.jsonl"))
    assert res.get("lapsed_mark_removed") == 1 and res.get("change:meal_period") == 1, res


# ---------------------------------------------------------------- meal_period
def test_breakfast_meal_from_its_own_words_or_the_pages_heading():
    mcd = dict(brand_key="mcdonalds", dayparts='["breakfast"]', price=5.0, items="[]",
               title="$5 Sausage McMuffin with Egg meal with hash browns and a small coffee",
               sources=json.dumps([{"url": URL, "kind": "brand_site", "quote": "get a $5 sausage mcmuffin with egg meal "
                                                                               "with hash browns and a small premium roast coffee"}]))
    assert F.meal_period_of(row(**mcd)) is None, "no page: the title names no meal"
    m = F.meal_period_of(row(**mcd), {URL: MCD_PAGE})
    assert m and m["set"] == {"meal_period": "breakfast"} and "heading" in m["why"], m
    assert F.meal_period_of(row(brand_key="mcdonalds", title="$4 breakfast meal: sausage McMuffin", items="[]"))["set"] == \
        {"meal_period": "breakfast"}


def test_meal_period_left_alone():
    # an all-day breakfast chain (registry kind breakfast / coffee / bakery), hours stored, "all day", another meal
    assert F.meal_period_of(row(brand_key="ihop", title="Breakfast combo for $7")) is None
    assert F.meal_period_of(row(brand_key="dunkin", title="$6 breakfast meal deal")) is None
    assert F.meal_period_of(row(brand_key="mcdonalds", title="$4 breakfast meal",
                                windows=json.dumps([{"start_time": "05:00", "end_time": "10:30"}]))) is None
    assert F.meal_period_of(row(brand_key="mcdonalds", title="$4 breakfast meal, all day")) is None
    assert F.meal_period_of(row(brand_key="wendys", title="$1 off premium combo for breakfast, lunch or dinner")) is None
    assert F.meal_period_of(row(brand_key="tacojohn", title="$3.59 breakfast burrito on Wednesdays")) is None, \
        "a dish named breakfast is not a meal period"
    # a heading with another price or meal between it and the quote is another offer's
    page = "breakfast? try our menu. $6 lunch combos all day. get a $5 sausage mcmuffin with egg meal with hash browns"
    o = row(brand_key="mcdonalds", title="$5 Sausage McMuffin with Egg meal", items="[]",
            sources=json.dumps([{"url": URL, "quote": "get a $5 sausage mcmuffin with egg meal with hash browns"}]))
    assert F.meal_period_of(o, {URL: page}) is None


def test_a_meal_period_is_served_as_breakfast_hours_and_a_day_part_condition():
    o = row(brand_key="mcdonalds", title="$5 Sausage McMuffin with Egg meal", items="[]",
            tags=json.dumps({"basis": ["bundle_price", "hours_unstated"], "meal_period": ["breakfast"]}),
            dayparts='["breakfast"]')
    d = C.as_deal(dict(o))
    assert d["chain_conditions"] == [F.condition("breakfast")]
    v = {"venue_id": "x", "name": "McDonald's"}
    assert "breakfast hours" in rank.time_status(d, v, datetime(2026, 12, 8, 8, 0))["text"]
    assert rank.time_status(d, v, datetime(2026, 12, 8, 19, 0))["status"] != "on_now"
    os.environ["ATLAS_CHAIN_FIXES"] = "0"
    try:
        d0 = C.as_deal(dict(o))
        assert "chain_conditions" not in d0 and "meal_period" not in d0["tags"]
        assert rank.unlisted_hours(d0) == "hours not listed"
    finally:
        os.environ.pop("ATLAS_CHAIN_FIXES")


# ---------------------------------------------------------------- channel
def test_channel_from_the_offers_own_words():
    o = row(title="12 wings for $11.99 on Wednesdays with code wingwed", items="[]",
            terms="one discounted wings order per online order, not combined with other promotions.")
    assert F.channel_of(o)["set"] == {"channel": "online"}
    assert F.channel_of(row(title="$5 bowls, app only", items="[]"))["set"] == {"channel": "app"}
    assert F.channel_of(row(title="$4 breakfast meal", items="", terms="prices and participation may vary. excludes "
                                                                       "delivery."))["set"] == {"channel": "in_store"}
    assert F.channel_of(row(title="$5 meal for pickup only", items="[]"))["set"] == {"channel": "pickup"}


def test_channel_left_alone():
    # the chain's release states it walk-in (ontology.json chain_offer_terms), a channel already narrow, in-store
    # named beside the app, delivery excluded but online named
    qpc = row(brand_key="mcdonalds", title="$8 Quarter Pounder with Cheese meal with medium fries and a drink",
              price=8.0, items="[]", channel="",
              sources=json.dumps([{"url": URL, "quote": "get it with a coke and medium fries for $8 today in the app."}]))
    assert F.channel_of(qpc) is None
    assert F.channel_of(row(title="$5 bowls, app only", channel="online", items="[]")) is None
    assert F.channel_of(row(title="$5 bowls in store or in the app", items="[]")) is None
    assert F.channel_of(row(title="$4 meal", terms="excludes delivery. order online for pickup.", items="[]")) is None


def test_job_plans_the_new_kinds_without_the_terms_switch_and_round_trips():
    con = fresh_db()
    put(con, offer_id="a", brand_key="mcdonalds", title="$4 breakfast meal: sausage McMuffin", items="[]", price=4.0,
        terms="excludes delivery.")
    put(con, offer_id="b")
    before = {r[0]: tuple(r[1:]) for r in con.execute("SELECT offer_id, channel, tags FROM chain_offer")}
    p = R.plan(con, kinds=R.HOLD_KINDS + R.FIX_KINDS, served_only=False)
    kinds = {o["offer_id"]: (o.get("hold") or {}).get("kind") or ",".join(c["kind"] for c in o["changes"]) for o in p["rows"]}
    assert kinds == {"a": "meal_period,channel", "b": "not_deal"}, kinds
    log = str(TMP / f"log{_n[0]}.jsonl")
    R.apply(con, p, log)
    a = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='a'").fetchone())
    assert a["channel"] == "in_store" and json.loads(a["tags"])["meal_period"] == ["breakfast"], a
    assert R.plan(con, kinds=R.HOLD_KINDS + R.FIX_KINDS, served_only=False)["counts"].get("rows", 0) == 0
    R.undo(con, log)
    assert {r[0]: tuple(r[1:]) for r in con.execute("SELECT offer_id, channel, tags FROM chain_offer")} == before
    assert R.held(con) == {}


if __name__ == "__main__":
    only = sys.argv[1:]
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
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
