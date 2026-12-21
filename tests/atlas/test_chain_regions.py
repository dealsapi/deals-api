"""Offline tests for where chain offers run and where their price is higher (dealfinder/atlas/chain_regions.py).

No network, no model. The store tests run on their own temporary atlas DB.

    .venv/bin/python tests/atlas/test_chain_regions.py
"""
import _nomodel  # noqa: F401  (first: no test reaches a model)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_regions_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import chain_offers as C  # noqa: E402
from dealfinder.atlas import chain_regions as G  # noqa: E402
from dealfinder.atlas import rank as R  # noqa: E402
from dealfinder.atlas import store  # noqa: E402

C.seed_chains = lambda: {k: {"brand_key": k, "name": k.title()} for k in
                         ("pizza hut", "ruby tuesday", "examplechain", "buffalo wild wings")}

_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def lim(*texts, fine=()):
    r = G.read_limits(texts, fine)
    return {k: v for k, v in r.items() if v and k != "why"}


# points with no state in the address (Overture's "134 Delancey Street"): the state is read from the point
ONTARIO_CA = (34.0633, -117.6509)
BROKEN_ARROW_OK = (36.0526, -95.7908)
GASLAMP_SD = (32.7115, -117.1597)
EAST_VILLAGE_NYC = (40.7265, -73.9815)
TAMPA_FL = (27.9506, -82.4572)
ATLANTA_GA = (33.7490, -84.3880)
HOUSTON_TX = (29.7604, -95.3698)
DALLAS_TX = (32.7767, -96.7970)
OKC_OK = (35.4676, -97.5164)


def branch(brand, at, addr="100 Main Street", vid="n/1"):
    return {"venue_id": vid, "name": brand.title(), "brand_key": brand, "branch_of": brand, "distance_m": 300,
            "addr": addr, "lat": at[0], "lon": at[1]}


PIZZA_HUT = {"offer_id": "03031d0fd86e9e99", "brand_key": "pizza hut",
             "title": "Triple Treat Box Holiday Edition: 2 medium pizzas, breadsticks, cinnamon sticks from $21.99",
             "terms": "Limited-time holiday box with two medium one-topping pizzas, breadsticks and cinnamon sticks, "
                      "starting at $21.99 at participating locations, Nov 16 to Dec 28, 2026. Order on PizzaHut.com, "
                      "the app or in person. Prices and toppings may vary",
             "price": 21.99, "items": json.dumps([{"name": "triple treat box holiday edition", "price": 21.99}]),
             "windows": "[]", "gates": '["select_locations"]', "audience": "[]", "channel": "any", "participating": 1,
             "regions": None, "status": "active", "confidence": "medium", "offer_kind": "lto", "deal_type": "bundle",
             "sources": json.dumps([{"url": "https://www.prnewswire.com/x", "kind": "press", "quote": "pizza hut brings "
                                     "back the triple treat box holiday edition"}]),
             "tags": json.dumps({"caveat": ["participating_locations"], "item": ["pizza"]})}
# the brand row's summary: the only place the California price is said
PIZZA_HUT_SUMMARY = ("Two medium 1-topping pizzas, breadsticks and cinnamon sticks in a holiday triple-tier box for "
                     "$21.99, Nov 16 to Dec 28, 2026 at participating locations; priced higher in some markets such as "
                     "California.")


def stored_pizza_hut():
    o, changed = G.merge(PIZZA_HUT, G.read_limits(G.own_texts(PIZZA_HUT, PIZZA_HUT_SUMMARY)))
    assert "price_higher_in" in changed, changed
    return o


# ------------------------------------------------------------------------------------------------- reading

def test_reads_where_a_price_is_higher():
    assert lim(PIZZA_HUT_SUMMARY) == {"price_higher_in": ["CA"], "prices_vary": True}
    assert lim("ordered via the app; prices higher in AK, CA, HI, NY, and WA.")["price_higher_in"] == \
        ["AK", "CA", "HI", "NY", "WA"]
    # "or" is Oregon in a list of codes
    assert lim("prices higher in ak, ca, hi, ny, or & wa")["price_higher_in"] == ["AK", "CA", "HI", "NY", "OR", "WA"]
    assert lim("prices may vary, including in alaska and hawaii.")["price_higher_in"] == ["AK", "HI"]
    # another price named for places: "the entree is from $9.99 at Times Square, in Hawaii and in Canada"
    assert lim("the entrée is from $9.99 at Times Square, in Hawaii and in Canada; may not be offered at every store.") \
        == {"price_higher_in": ["HI"], "prices_vary": True}
    # unnamed places: the caveat only; delivery is no place
    assert lim("Prices higher for some locations.") == {"prices_vary": True}
    assert lim("U.S. price and participation may vary.") == {"prices_vary": True}
    assert lim("prices may be higher for delivery.") == {}


def test_reads_where_an_offer_runs_and_does_not():
    assert lim("$6 Tito's martinis every Monday, Florida locations only") == {"regions": ["FL"]}
    assert lim("happy hour at participating locations in California, Nevada and Arizona: $5 chips") == \
        {"regions": ["AZ", "CA", "NV"]}
    assert lim("expanded double happy hour at Texas restaurants: $2.50 margaritas") == {"regions": ["TX"]}
    assert lim("Available at participating Sonic Drive-Ins in Oklahoma and Texas.") == {"regions": ["OK", "TX"]}
    assert lim("New England restaurants only") == {"regions": ["CT", "MA", "ME", "NH", "RI", "VT"]}
    assert lim("Offer valid only at participating McDonald's restaurants in Southern California") == {"metro": ["socal"]}
    assert lim("available only in the Dallas area") == {"metro": ["dfw"]}
    assert lim("not valid in Oklahoma, Massachusetts, North Carolina, or Gwinnett and Fulton.") == \
        {"not_region": ["MA", "NC", "OK"]}
    assert lim("Not available in Hawaii or Alaska.") == {"not_region": ["AK", "HI"]}
    assert lim("Not valid in New York City.") == {"not_metro": ["nyc"]}
    assert lim("available in select markets") == {"region_unstated": ["available in select markets"]}


def test_a_place_name_alone_is_no_limit():
    for t in ("Texas toast and Nashville hot chicken at participating US locations",
              "Personal Detroit-style parmesan crust pizza $5.99", "two tubs of made-in-vermont cream cheese",
              "on a chicago pro football game day, or an arizona game day at an arizona location",
              "do florida georgia hawaii maine nevada ohio pennsylvania tennessee texas utah virginia or search by zip",
              "excludes deep dish and detroit-style pizza", "available in the sushi bar and lounge for dine-in only",
              "at participating u.s. locations for a limited time", "50-cent wings at select locations",
              "only at participating locations in apple valley, prescott, az",     # a city list: chain_repair holds it
              "priced higher in some markets such as california"):                 # a price, not where it runs
        got = lim(t)
        assert not any(got.get(k) for k in ("regions", "metro", "not_region", "region_unstated")), (t, got)


def test_page_fine_print_stops_at_the_next_offer_and_reads_only_exclusions_and_prices():
    page = ("bring some heat to your meat & 3 box with the newly added buffalo ranch chicken sandwich. yours for just "
            "$7.99. legal terms and conditions - buffalo ranch meat & 3 at participating u.s. locations for a limited "
            "time. tax & fees extra. prices may be higher in some markets, including ca, ct, ny, or, and wa. view full "
            "menu any size fries for $1 at all arizona locations")
    o = {"title": "Buffalo ranch meat & 3 for $7.99", "terms": "", "price": 7.99}
    fine = G.page_fine(o, "bring some heat to your meat & 3 box with the newly added buffalo ranch chicken sandwich. "
                          "yours for just $7.99.", page)
    assert "including ca, ct, ny" in fine and "arizona" not in fine, fine
    assert lim(fine=[fine]) == {"price_higher_in": ["CA", "CT", "NY", "OR", "WA"], "prices_vary": True}
    # where a page's next offer begins cannot always be told: a where-it-runs limit is never read from a page
    assert lim(fine=["at all arizona locations only; florida locations only"]) == {}


# ------------------------------------------------------------------------------------------------- storing

def test_merge_only_narrows():
    o = {"regions": '["AZ", "CA", "NV"]', "tags": "{}"}
    new, ch = G.merge(o, G.read_limits(["Florida locations only"]))
    assert ch == [] and new["regions"] == '["AZ", "CA", "NV"]', "a stored region list is never widened"
    new, ch = G.merge(o, G.read_limits(["not valid in Nevada"]))
    assert json.loads(new["regions"]) == ["AZ", "CA"] and json.loads(new["tags"])["not_region"] == ["NV"]
    # a stored limit of this module is kept on a write whose words no longer say it
    stored = {"tags": json.dumps({"price_higher_in": ["CA"]})}
    new, ch = G.merge({"tags": "{}"}, G.read_limits(["$5 box"]), stored)
    assert json.loads(new["tags"])["price_higher_in"] == ["CA"]


def test_a_write_reads_the_offers_own_words_and_keeps_stored_limits():
    con = fresh_db()
    o = {**PIZZA_HUT, "offer_id": "rt1", "brand_key": "ruby tuesday", "title": "$6 Tito's martinis every Monday",
         "terms": "At Florida locations only, $6 Tito's martinis every Monday, dine-in only.", "price": 6.0,
         "tags": "{}", "sources": "[]"}
    C._put(con, o)
    r = con.execute("SELECT regions FROM chain_offer WHERE offer_id='rt1'").fetchone()
    assert json.loads(r[0]) == ["FL"], r[0]
    # the job stored a higher-price state read from a page; a later write of the offer keeps it
    con.execute("UPDATE chain_offer SET tags=? WHERE offer_id='rt1'", (json.dumps({"price_higher_in": ["FL"]}),))
    C._put(con, {**o, "tags": "{}"})
    t = json.loads(con.execute("SELECT tags FROM chain_offer WHERE offer_id='rt1'").fetchone()[0])
    assert t["price_higher_in"] == ["FL"], t


def test_job_plans_applies_and_undoes():
    con = fresh_db()
    now = store.now_iso()
    con.execute("INSERT INTO deals (deal_id, scope, brand_key, title, summary, price, trust, status, first_seen, "
                "last_checked) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (PIZZA_HUT["offer_id"], "brand", "pizza hut", PIZZA_HUT["title"], PIZZA_HUT_SUMMARY, 21.99, "confirmed",
                 "active", now, now))
    row = {**PIZZA_HUT, "from_deal": PIZZA_HUT["offer_id"], "checked_at": now, "first_seen": now, "updated_at": now}
    con.execute(f"INSERT INTO chain_offer ({','.join(C._COLS)}) VALUES ({','.join('?' * len(C._COLS))})",
                [row.get(c) for c in C._COLS])
    con.commit()
    p = G.plan(con)
    assert p["counts"]["rows"] == 1 and p["rows"][0]["changed"] == ["price_higher_in", "prices_vary"], p
    log = str(TMP / f"apply{_n[0]}.jsonl")
    assert G.apply(con, p, log) == {"rows": 1}
    t = json.loads(con.execute("SELECT tags FROM chain_offer WHERE offer_id=?", (PIZZA_HUT["offer_id"],)).fetchone()[0])
    assert t["price_higher_in"] == ["CA"] and "prices_vary" in t["caveat"]
    assert con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE proposed_by='chain-regions'").fetchone()[0] == 1
    assert G.plan(con)["counts"]["rows"] == 0, "a second run changes nothing"
    assert G.undo(con, log) == {"undone": 1}
    t = json.loads(con.execute("SELECT tags FROM chain_offer WHERE offer_id=?", (PIZZA_HUT["offer_id"],)).fetchone()[0])
    assert "price_higher_in" not in t


# ------------------------------------------------------------------------------------------------- serving

def test_state_from_the_point():
    assert G.state_at(*ONTARIO_CA) == "CA" and G.state_at(*BROKEN_ARROW_OK) == "OK"
    assert G.state_at(*GASLAMP_SD) == "CA" and G.state_at(*EAST_VILLAGE_NYC) == "NY"
    assert G.state_at(40.7178, -74.0431) == "NJ" and G.state_at(27.0, -90.0) is None     # Jersey City; the Gulf


def test_pizza_hut_in_ontario_ca_is_not_served_at_21_99():
    d = C.as_deal(stored_pizza_hut())
    out = R.attach_brand_deals([d], [branch("pizza hut", ONTARIO_CA, "1520 N Mountain Ave")])
    assert len(out) == 1, "still served, labelled"
    x = out[0]
    assert x["price"] is None and "21.99" not in x["title"] and "21.99" not in str(x["summary"]), x
    assert all(i.get("price") is None for i in json.loads(x["items"]) if isinstance(x["items"], str)) if \
        isinstance(x["items"], str) else all(i.get("price") is None for i in x["items"])
    assert x["price_note"] == "price varies here (higher in CA)"
    from dealfinder.atlas import search as S
    assert S.area_note(x).startswith("price varies here (higher in CA)")
    # Gaslamp, San Diego: California too
    assert R.attach_brand_deals([d], [branch("pizza hut", GASLAMP_SD)])[0]["price"] is None
    # Broken Arrow, OK and the East Village: the stated price, "prices may vary"
    for at in (BROKEN_ARROW_OK, EAST_VILLAGE_NYC):
        y = R.attach_brand_deals([d], [branch("pizza hut", at)])[0]
        assert y["price"] == 21.99 and "21.99" in y["title"] and not y.get("price_note"), y


def test_bww_bundle_price_not_said_in_new_york():
    o = {**PIZZA_HUT, "offer_id": "bw1", "brand_key": "buffalo wild wings", "price": 21.99,
         "title": "New pickle sauce bundle: 20 bone-in wings, large fries & 4 dips for $21.99 (limited time)",
         "terms": "via the app or website; prices higher in AK, CA, HI, NY, and WA.", "tags": "{}"}
    d = C.as_deal(G.merge(o, G.read_limits(G.own_texts(o)))[0])
    x = R.attach_brand_deals([d], [branch("buffalo wild wings", EAST_VILLAGE_NYC)])[0]
    assert x["price"] is None and x["title"] == "New pickle sauce bundle: 20 bone-in wings, large fries & 4 dips " \
                                                "(limited time)", x["title"]
    assert x["price_note"] == "price varies here (higher in NY)"
    assert R.attach_brand_deals([d], [branch("buffalo wild wings", BROKEN_ARROW_OK)])[0]["price"] == 21.99


def test_a_state_limited_offer_in_and_out_of_its_state():
    o = {**PIZZA_HUT, "offer_id": "rt2", "brand_key": "ruby tuesday", "title": "$6 Tito's martinis every Monday",
         "terms": "Florida locations only.", "price": 6.0, "tags": "{}", "gates": "[]"}
    d = C.as_deal(G.merge(o, G.read_limits(G.own_texts(o)))[0])
    assert d["regions"] == '["FL"]'
    assert len(R.attach_brand_deals([d], [branch("ruby tuesday", TAMPA_FL)])) == 1, "Tampa: in"
    assert R.attach_brand_deals([d], [branch("ruby tuesday", ATLANTA_GA)]) == [], "Atlanta: out"
    assert R.attach_brand_deals([d], [branch("ruby tuesday", ATLANTA_GA, "1 Peachtree St, Atlanta, GA 30303")]) == []
    # the address's state wins over the point's
    assert len(R.attach_brand_deals([d], [branch("ruby tuesday", ATLANTA_GA, "1 Main St, Tampa, FL 33602")])) == 1
    # where the state cannot be told (no address state, no point): inside none
    assert R.attach_brand_deals([d], [{**branch("ruby tuesday", TAMPA_FL), "lat": None, "lon": None}]) == []


def test_a_metro_limited_offer():
    o = {**PIZZA_HUT, "offer_id": "m1", "brand_key": "examplechain", "title": "$3 tacos", "price": 3.0,
         "terms": "Available only in the Dallas area.", "tags": "{}"}
    d = C.as_deal(G.merge(o, G.read_limits(G.own_texts(o)))[0])
    assert len(R.attach_brand_deals([d], [branch("examplechain", DALLAS_TX)])) == 1
    assert R.attach_brand_deals([d], [branch("examplechain", HOUSTON_TX)]) == []
    from dealfinder.atlas import search as S
    assert "only in Dallas-Fort Worth" in S.area_note(d)


def test_an_app_offer_with_a_regional_limit():
    app = {**PIZZA_HUT, "offer_id": "a1", "brand_key": "examplechain", "title": "$1 any size fries in the app",
           "price": 1.0, "channel": "app", "gates": '["app", "loyalty"]', "tags": "{}",
           "terms": "Rewards members, in the app, at participating restaurants in Texas only."}
    d = C.as_deal(G.merge(app, G.read_limits(G.own_texts(app)))[0])
    assert d["regions"] == '["TX"]' and G.app_or_rewards(d)
    x = R.attach_brand_deals([d], [branch("examplechain", HOUSTON_TX)])
    assert len(x) == 1 and x[0]["channel"] == "app", "inside its region: served, still the app offer"
    assert R.attach_brand_deals([d], [branch("examplechain", OKC_OK)]) == [], "outside it: not served"
    # an app offer with states it excludes: never where the branch's state cannot be told
    ex = C.as_deal(G.merge({**app, "terms": "In the app. Not valid in Oklahoma."}, G.read_limits(["Not valid in Oklahoma."]))[0])
    assert R.attach_brand_deals([ex], [branch("examplechain", OKC_OK)]) == []
    assert len(R.attach_brand_deals([ex], [branch("examplechain", HOUSTON_TX)])) == 1
    assert R.attach_brand_deals([ex], [{**branch("examplechain", HOUSTON_TX), "lat": None, "lon": None}]) == []
    walk_in = {**ex, "channel": "any", "tags": {**ex["tags"], "gate": []}, "offer": {**ex["offer"], "gates": "[]",
                                                                                      "channel": "any"}}
    assert len(R.attach_brand_deals([walk_in], [{**branch("examplechain", HOUSTON_TX), "lat": None, "lon": None}])) == 1
    # national, no limits: served (labelled by the ranker as before)
    nat = C.as_deal({**app, "terms": "Rewards members, in the app.", "regions": None})
    assert len(R.attach_brand_deals([nat], [branch("examplechain", OKC_OK)])) == 1
    # known only from a page of regional offers: no evidence it runs here
    reg = C.as_deal({**app, "terms": "In the app.", "regions": None, "sources": json.dumps(
        [{"url": "https://shakeshack.com/national-regional-offers", "kind": "brand_site", "quote": "$2 sodas"}])})
    assert R.attach_brand_deals([reg], [branch("examplechain", OKC_OK)]) == []


def test_select_markets_unnamed_is_served_nowhere():
    o = {**PIZZA_HUT, "offer_id": "u1", "brand_key": "examplechain", "title": "$5 test burger", "price": 5.0,
         "terms": "Available in select markets for a limited time.", "tags": "{}"}
    d = C.as_deal(G.merge(o, G.read_limits(G.own_texts(o)))[0])
    for at in (HOUSTON_TX, ONTARIO_CA, EAST_VILLAGE_NYC):
        assert R.attach_brand_deals([d], [branch("examplechain", at)]) == []


def test_switch_off_keeps_only_the_older_rules():
    d = C.as_deal(stored_pizza_hut())
    os.environ["ATLAS_CHAIN_REGIONS"] = "0"
    try:
        assert R.attach_brand_deals([d], [branch("pizza hut", ONTARIO_CA)])[0]["price"] == 21.99
    finally:
        os.environ.pop("ATLAS_CHAIN_REGIONS")


if __name__ == "__main__":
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
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
