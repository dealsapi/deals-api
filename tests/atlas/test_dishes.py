#!/usr/bin/env python3
"""Typed dish links (atlas/dishes.py) and queries through the Dish taxonomy (ontology.json item facet + branded;
rank.dish_fit). Offline: a temp graph filled through store.upsert_deal, plus plain deal dicts for the ask table.

  .venv/bin/python tests/atlas/test_dishes.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import random
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-dishes-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
sys.path.insert(0, str(ROOT))

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import dishes as DD, intent as I, ontology as O, rank as R, search as S, store  # noqa: E402

NOW = datetime(2026, 11, 18, 12, 30, tzinfo=ZoneInfo("America/Los_Angeles"))


def put(title, items=(), vid="node/1", **kw) -> str:
    con = store.connect()
    d = {"scope": "venue", "venue_id": vid, "title": title, "deal_type": kw.pop("deal_type", "special"),
         "items": [{"name": n, "price": None, "regular_price": None} for n in items], "trust": "confirmed", **kw}
    did = store.upsert_deal(con, d, kw.pop("tags", {}), [{"url": "https://v.example/d", "page_confirmed": 1}])
    con.commit()
    return did


def reset():
    con = store.connect()
    for t in ("deals", "tags", "evidence", "time_window", "deal_dish", "venues", "brands"):
        con.execute(f"DELETE FROM {t}")
    con.execute("DELETE FROM meta WHERE k LIKE 'dishllm:%'")
    con.commit()


def add_venue(vid, name, brand=None):
    con = store.connect()
    con.execute("INSERT OR REPLACE INTO venues (venue_id, name, lat, lon, cell, brand_key, source) VALUES (?,?,?,?,?,?,?)",
                (vid, name, 32.7, -117.1, store.cell_of(32.7, -117.1), brand, "osm"))
    con.commit()


def links(did) -> list[tuple]:
    return sorted((r["ord"], r["dish_id"], r["via"]) for r in DD.load(store.connect(), [did]).get(did, []))


# ---------------------------------------------------------------- the taxonomy itself

def test_a_menu_label_links_the_dish_its_summary_names_after_its_price():
    """2026-11-18 chain precision, Fort Worth "breakfast sandwiches": McDonald's $4 Sausage McMuffin meal was stored as
    the item "breakfast meal deal" (its menu label) and never matched. The one item whose words link only to a
    structural label takes the dishes the summary names right after that item's price; never another item's."""
    mc = {"scope": "brand", "brand_key": "mcdonalds", "title": "Value menu: $4 breakfast meal deal, $5 McChicken meal deal",
          "summary": "a $4 Sausage McMuffin or Sausage Biscuit with hash browns and small coffee, and $5 McChicken meal deals",
          "items": [{"name": "breakfast meal deal", "price": 4.0}, {"name": "mcchicken meal deal", "price": 5.0}]}
    got = DD.ids(DD.derive(mc, None, "mcdonalds"))
    assert "egg mcmuffin" in got and "hash brown" in got and "coffee" not in got, got
    assert R.dish_fit({**mc, "dishes": got}, "breakfast sandwich") is not None
    # the summary's next dish after another price, or a dish of another listed item, is not this item's
    irish = {"scope": "venue", "title": "Brunch: Irish breakfast $22, French toast $19",
             "summary": "entrees include Irish breakfast $22 and French toast $19.",
             "items": [{"name": "traditional irish breakfast", "price": 22.0}, {"name": "reilly's 3 egg omelet", "price": 19.0}]}
    assert not any(r["ord"] == 0 and r["dish_id"] == "french toast" for r in DD.derive(irish)), DD.derive(irish)
    two = {**mc, "items": [{"name": "breakfast meal deal", "price": 4.0}, {"name": "breakfast platter", "price": 4.0}]}
    assert "egg mcmuffin" not in DD.ids(DD.derive(two, None, "mcdonalds")), "two labels: the summary cannot tell them apart"


def test_taxonomy_integrity_no_cycles_and_extension_rule():
    """Every parent exists, only food / drinks / dessert are roots, no dish is its own ancestor (traversal ends),
    every node has synonyms and its own name reads as itself; every branded node has a known brand list."""
    assert O.dish_problems() == [], O.dish_problems()
    for d in O.DISH:
        assert d not in O.ancestors(d) and d not in O.descendants(d)
        assert O.path(d)[0] in O.ROOTS, (d, O.path(d))
        for a in O.ancestors(d):
            assert d in O.descendants(a)
    branded = [d for d, e in O.DISH.items() if e.get("brand")]
    assert len(branded) >= 100 and len({O.DISH[d]["brand"] for d in branded}) >= 40, (len(branded),)
    # the owner's chain: food > sandwich ... burger > cheeseburger; burger takes the named chain burgers
    assert O.path("cheeseburger") == ["food", "burger", "cheeseburger"]
    assert {"quarter pounder", "big mac", "whopper", "baconator", "slider"} <= O.descendants("burger")
    assert {"mcchicken", "mccrispy"} <= O.descendants("chicken sandwich") and "egg mcmuffin" in O.descendants("breakfast sandwich")
    assert "birria taco" in O.descendants("taco") and "margarita" in O.descendants("cocktail") <= O.descendants("drinks")
    assert "burger" not in O.descendants("sandwich") and "sandwich" in O.DISH["burger"]["loose"], "a burger is loosely a sandwich"
    assert O.distance("burger", "quarter pounder") == 1 and O.distance("food", "quarter pounder") == 2
    assert O.distance("quarter pounder", "burger") is None


def test_rules_longest_reading_brands_venue_names_and_event_nights():
    f = lambda t, **k: [d for d, _ in O.dishes_in(t, **k)]       # noqa: E731
    assert f("chicken fried steak or chicken") == ["chicken-fried steak", "chicken"]
    assert f("$12 chicken sandwich") == ["chicken sandwich"]
    assert f("Taco Tuesday trivia night") == [] and f("Taco Tuesday: $2 tacos") == ["taco"]
    assert f("Docks Oyster Bar happy hour") == [] and f("beer-battered fish tacos") == ["fish taco"]
    assert f("double double", brand="in n out") == ["double-double"] and f("double double", brand="tim hortons") == \
        ["tim hortons double double"] and f("double double") == [], "a shared name only with its brand"
    assert f("Blizzard warning happy hour") == [] and f("$3 Blizzard", brand="dairy queen") == ["blizzard"]
    assert f("Burger Lounge: $5 drafts", skip="Burger Lounge") == ["draft beer"], "the venue's name is never read"
    assert f("bacon & cheese whataburger jr.", brand="whataburger", skip="Whataburger") == ["whataburger"]
    assert f("$2 shrimp cocktail") == ["shrimp cocktail"] and f("crab cakes and cheesecake") == ["crab cake", "cheesecake"]
    assert f("Mexican Pizza $5") == ["mexican pizza"], "Taco Bell's Mexican Pizza is no pizza"


# ---------------------------------------------------------------- links in the store (property tests)

def test_ingest_writes_links_with_provenance_and_unlinked_is_explicit():
    reset()
    add_venue("node/1", "Golden Arches Test", brand="mcdonalds")
    a = put("$8 Quarter Pounder with Cheese meal with medium fries and medium drink",
            ["quarter pounder with cheese meal", "medium fries"])
    b = put("Happy hour 4-7pm")
    rows = links(a)
    assert (-1, "quarter pounder", "rule") in rows and (0, "quarter pounder", "rule") in rows and (1, "fries", "rule") in rows, rows
    assert links(b) == [(-1, None, "none")], "no dish named: one explicit unlinked row"
    # a menu row links to its family too; the extraction model's dish fills a deal whose words name none
    c = put("$2.50 Plain bagel", tags={"family": ["bagel"]})
    assert (-2, "bagel", "rule") in links(c)
    # ... unless its words name a dish only FILED under that price family (a breakfast burrito is no sandwich)
    e = put("$7 Breakfast burrito", tags={"family": ["breakfast sandwich"]})
    assert "breakfast sandwich" not in {x[1] for x in links(e)} and (-1, "breakfast burrito", "rule") in links(e)
    f = put("$17 Chipotle grilled chicken breast sandwich", tags={"family": ["chicken sandwich"]})
    assert (-2, "chicken sandwich", "rule") in links(f), links(f)
    d = put("Chef's whim", tags={"onto_llm": ["item:dumpling"]})
    assert links(d) == [(-3, "dumpling", "model"), (-1, None, "none")]


def test_property_backfill_is_idempotent_and_every_active_deal_is_linked_or_explicitly_unlinked():
    reset()
    add_venue("node/1", "Testville Tavern")
    add_venue("node/2", "BK 12", brand="burger king")
    rnd = random.Random(7)
    words = ["$5 Whopper", "Taco Tuesday trivia", "half off wings", "$6 margaritas and $4 Modelo", "20% off your bill",
             "birria tacos", "chicken fried steak", "Happy hour 3-6pm", "$3 elotes", "free dessert with entree",
             "$1 oysters", "$9 pad thai lunch", "bottomless mimosas", "kids eat free", "$2 off Jameson"]
    for k in range(120):
        put(f"{rnd.choice(words)} #{k}", [rnd.choice(words) for _ in range(rnd.randint(0, 3))], vid=rnd.choice(["node/1", "node/2"]))
    con = store.connect()
    first = DD.backfill(con)
    snap = sorted(tuple(r) for r in con.execute("SELECT * FROM deal_dish"))
    second = DD.backfill(con)
    assert second["changed"] == 0 and sorted(tuple(r) for r in con.execute("SELECT * FROM deal_dish")) == snap, second
    assert first["active"] == first["linked"] + first["kind_only"] + first["unlinked"] == 120
    # every active deal: every name (title, each item) has at least one row; a NULL dish is via 'none' or 'curated'
    for d in con.execute("SELECT deal_id, items FROM deals WHERE status='active'"):
        got = DD.load(con, [d[0]])[d[0]]
        ords = {r["ord"] for r in got}
        assert {-1, *range(len(json.loads(d[1])))} <= ords, (d[0], ords)
        assert all((r["dish_id"] is None) == (r["via"] == "none") for r in got if r["via"] != "curated")
        assert all(r["dish_id"] is None or r["dish_id"] in O.DISH for r in got)
    # a row changed by another write path is stale (sig) and read by deriving, never served from old links
    did = con.execute("SELECT deal_id FROM deals LIMIT 1").fetchone()[0]
    con.execute("UPDATE deals SET title='$4 street tacos', items='[]' WHERE deal_id=?", (did,))
    con.commit()
    row = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    row["tags"], row["venue"] = {}, {"name": "x"}
    DD.attach([row], DD.load(con, [did]))
    assert "dishes" not in row and R.dish_links(row) == {"street taco"}


def test_curated_and_model_links_win_where_rules_cannot_and_are_kept_by_the_backfill():
    reset()
    add_venue("node/1", "Testville Tavern")
    a = put("$7 Ole Gangalee")                                  # a house cocktail no rule knows
    assert links(a) == [(-1, None, "none")]
    con = store.connect()
    seen = []

    def stub(prompt, schema, *, model="haiku", timeout=180, meta=None, offpath=False):
        seen.append(prompt)
        if meta is not None:
            meta["cost_usd"] = 0.01
        names = [ln.split(". ", 1)[1] for ln in prompt.split("Names:\n", 1)[1].split("\n") if ". " in ln]
        return {"rows": [{"n": n, "w": k.split()[0], "dish": "cocktail" if "gangalee" in k else "not-a-dish"} for n, k in enumerate(names)]}

    from dealfinder import llm
    old, llm.extract = llm.extract, stub
    try:
        assert DD.llm_place(con, 0.0)["calls"] == 0, "no budget, no call"
        out = DD.llm_place(con, 1.0)
        assert out["calls"] == 1 and out["placed"] == 1 and out["deals_relinked"] == 1, out
        assert links(a) == [(-1, "cocktail", "model")]
        assert DD.llm_place(con, 1.0)["candidates"] == 0, "a name is sent once"
    finally:
        llm.extract = old
    DD.backfill(con)
    assert links(a) == [(-1, "cocktail", "model")], "the backfill applies the stored verdict"
    # curated beats rules and model
    DD._CURATED["$7 ole gangalee"] = "margarita"
    try:
        DD.write_links(con, a)
        assert links(a) == [(-1, "margarita", "curated")]
    finally:
        DD._CURATED.pop("$7 ole gangalee")


# ---------------------------------------------------------------- queries resolve through the links

def deal(title, items=(), brand=None, venue="Some Place", scope="venue"):
    return {"deal_id": f"t{abs(hash((title, brand, venue))) % 10**8}", "scope": scope, "title": title, "summary": "",
            "items": [{"name": n, "price": None} for n in items], "brand_key": brand if scope == "brand" else None,
            "venue": {"name": venue, "distance_m": 200, "brand_key": brand}, "tags": {}, "days": None,
            "start_time": None, "end_time": None, "deal_type": "special", "trust": "confirmed"}


# (ask, deal title, items, brand, venue name, should match). The owner's example first.
ASKS = [
    ("burger deals", "$8 Quarter Pounder with Cheese meal with medium fries and medium drink", (), "mcdonalds", "McDonald's", True),
    ("quarter pounder near me", "$8 Quarter Pounder with Cheese meal", (), "mcdonalds", "McDonald's", True),
    ("cheeseburger", "$5 Quarter Pounder with Cheese", (), "mcdonalds", "McDonald's", True),
    ("cheeseburger", "$6 burger and fries", (), None, "Joe's", True),
    ("burgers near me", "$12 Whopper Wednesday", (), "burger king", "Burger King", True),
    ("burger", "BOGO Baconzilla and Big Buford", (), "checkers", "Checkers", True),
    ("big mac", "$5 Quarter Pounder", (), "mcdonalds", "McDonald's", False),
    ("whopper", "$5 Whopper Jr.", (), "burger king", "Burger King", True),
    ("sandwich", "$9 Whopper meal", (), "burger king", "Burger King", False),
    ("sandwich", "$7 chicken sandwich", (), None, "Joe's", True),
    ("sandwich", "2 for $6 McChicken", (), "mcdonalds", "McDonald's", True),
    ("sandwich", "Filet-O-Fish 2 for $6", (), "mcdonalds", "McDonald's", True),
    ("chicken sandwich", "$5 Spicy McCrispy", (), "mcdonalds", "McDonald's", True),
    ("chicken", "$9.99 chicken fried steak", (), None, "Diner", False),
    ("chicken", "$1 wings Wednesday", (), None, "Pub", True),
    ("chicken", "10 pc McNuggets for $5", (), "mcdonalds", "McDonald's", True),
    ("chicken tenders", "10 pc McNuggets for $5", (), "mcdonalds", "McDonald's", True),
    ("wings", "$8 chicken tenders", (), None, "Pub", False),
    ("steak", "$9.99 chicken fried steak", (), None, "Diner", True),
    ("taco", "Taco Tuesday trivia night", (), None, "Pub", False),
    ("tacos", "Taco Tuesday: $2 tacos", (), None, "Pub", True),
    ("tacos", "$3 birria tacos", (), None, "Taqueria", True),
    ("birria", "$3 birria tacos", (), None, "Taqueria", True),
    ("birria tacos", "$2 street tacos", (), None, "Taqueria", False),
    ("tacos de birria", "Birria tacos 3 for $10", (), None, "Taqueria", True),
    ("tacos al pastor", "$2 al pastor tacos", (), None, "Taqueria", True),
    ("taco", "$4 Doritos Locos Tacos", (), "taco bell", "Taco Bell", True),
    ("breakfast sandwich", "$4 Egg McMuffin", (), "mcdonalds", "McDonald's", True),
    ("egg mcmuffin", "2 for $5 Egg McMuffin", (), "mcdonalds", "McDonald's", True),
    ("breakfast burrito", "$8 breakfast burritos", (), None, "Cafe", True),
    ("burritos", "$8 breakfast burritos", (), None, "Cafe", True),
    ("breakfast sandwich", "$8 breakfast burritos", (), None, "Cafe", False),
    ("burrito", "California burrito $9", (), None, "Taco Shop", True),
    ("chimichanga", "$10 chimichanga plate", (), None, "Cantina", True),
    ("carne asada fries", "$9 carne asada fries", (), None, "Taco Shop", True),
    ("fries", "$9 carne asada fries", (), None, "Taco Shop", True),
    ("papas fritas", "$3 fries", (), None, "Diner", True),
    ("sonoran hot dog", "$4 Sonoran dogs", (), None, "Stand", True),
    ("hot dog", "$4 Sonoran dogs", (), None, "Stand", True),
    ("elote", "$4 elotes", (), None, "Stand", True),
    ("pozole", "Menudo Sundays $10", (), None, "Cocina", False),
    ("margarita", "$6 margaritas", (), None, "Cantina", True),
    ("cocktails", "$6 margaritas", (), None, "Cantina", True),
    ("cocktails", "$2 shrimp cocktail", (), None, "Oyster Spot", False),
    ("beer", "$6 margaritas", (), None, "Cantina", False),
    ("beer", "$5 micheladas", (), None, "Cantina", True),
    ("cerveza", "$4 Modelo", (), None, "Cantina", True),
    ("wine", "$8 glass of pinot grigio", (), None, "Bistro", True),
    ("wine", "$10 prosecco", (), None, "Bistro", True),
    ("tequila", "$5 Patron shots", (), None, "Bar", True),
    ("whiskey", "$6 Jameson", (), None, "Bar", True),
    ("vodka", "$6 Jameson", (), None, "Bar", False),
    ("hamburguesa", "$10 burger and fries", (), None, "Diner", True),
    ("hamburguesas con queso", "$5 cheeseburgers", (), None, "Diner", True),
    ("pollo", "$10 pollo asado plate", (), None, "Cocina", True),
    ("alitas", "$1 wings", (), None, "Pub", True),
    ("camarones", "$12 shrimp tacos", (), None, "Mariscos", True),
    ("pizza", "$10 medium Stuffed Crust", (), "pizza hut", "Pizza Hut", True),
    ("pizza", "Mexican Pizza $5", (), "taco bell", "Taco Bell", False),
    ("ice cream", "$3 Blizzard", (), "dairy queen", "Dairy Queen", True),
    ("ice cream", "Blizzard warning happy hour: $5 drafts", (), None, "Pub", False),
    ("burger", "Double-Double combo $8", (), "in n out", "In-N-Out Burger", True),
    ("coffee", "Double-Double and a Timbit $3", (), "tim hortons", "Tim Hortons", True),
    ("burger", "Double-Double $2", (), "tim hortons", "Tim Hortons", False),
    ("milkshake", "$3 Frosty", (), "wendys", "Wendy's", True),
    ("pancakes", "Rooty Tooty Fresh 'N Fruity $8", (), "ihop", "IHOP", True),
    ("fish", "Filet-O-Fish 2 for $6", (), "mcdonalds", "McDonald's", True),
    ("burger", "Burger Lounge: $5 drafts", (), None, "Burger Lounge", False),
    ("oysters", "$5 wine", (), None, "Docks Oyster Bar", False),
    ("noodles", "$12 pad thai", (), None, "Thai Spot", True),
    ("ramen", "$12 pad thai", (), None, "Thai Spot", False),
    ("dumplings", "$8 pork wontons", (), None, "Noodle House", True),
    ("shellfish", "$1 oysters", (), None, "Raw Bar", True),
    ("cake", "$5 cheesecake", (), None, "Diner", True),
    ("cookies", "$5 cheesecake", (), None, "Diner", False),
    ("cheesburger", "$5 cheeseburgers", (), None, "Diner", True),             # misspellings
    ("buritos", "$9 burritos", (), None, "Taco Shop", True),
    ("quesadila", "$7 quesadillas", (), None, "Cantina", True),
    ("margaritta", "$6 margaritas", (), None, "Cantina", True),
    ("burger", "$5 drafts", ("$12 Big Mac combo",), None, "Pub", True),       # the dish is in the item list
]


def test_ask_table_resolves_through_the_links():
    assert len(ASKS) >= 60
    bad = []
    for q, title, items, brand, venue, want in ASKS:
        it = I.parse(q, NOW)
        got = R.match_detail(deal(title, items, brand, venue), it, NOW)["matched"]
        if got != want:
            bad.append((q, title, it.get("items"), got))
    assert not bad, bad


def test_rank_reflects_distance_and_understood_names_the_dish():
    it = I.parse("burger", NOW)
    exact = R.match_detail(deal("$6 burgers"), it, NOW)
    child = R.match_detail(deal("$8 Quarter Pounder", brand="mcdonalds", venue="McDonald's"), it, NOW)
    assert exact["matched"] and child["matched"] and exact["fit"] > child["fit"], (exact, child)
    assert child["dish"] == {"asked": "burger", "linked": "quarter pounder", "label": "Quarter Pounder", "distance": 1}
    cb = R.match_detail(deal("$6 burgers"), I.parse("cheeseburger", NOW), NOW)
    assert cb["matched"] and cb["fit"] < exact["fit"] and cb["dish"]["distance"] == -1, cb
    assert S._dish_note(child["dish"]) == "Quarter Pounder (a burger)"
    u = S.understood(I.parse("cheap burgers near me", NOW))
    assert u["facets"]["item"] == ["burger"] and u["dishes"][0]["dish"] == "burger" and u["dishes"][0]["is_a"] == "food", u
    assert "Quarter Pounder" in str(O.label("quarter pounder")) and u["dishes"][0]["includes"] >= 30
    u = S.understood(I.parse("quarter pounder", NOW))
    assert u["dishes"][0]["brand"] == "mcdonalds" and u["dishes"][0]["is_a"] == "food > burger", u
    assert I.parse("chicken sandwich", NOW)["items"] == ["chicken sandwich"], "only the narrowest of a chain"
    assert I.parse("chicken wings", NOW)["items"] == ["wing"] and I.parse("birria tacos", NOW)["items"] == ["birria taco"]


def test_exclusions_traverse_the_links_too():
    it = I.parse("anything but burgers", NOW)
    assert R.excluded_by(deal("$8 Quarter Pounder", brand="mcdonalds", venue="McDonald's"), it["exclude"])
    assert not R.excluded_by(deal("$7 chicken sandwich"), it["exclude"])


def test_review_bundles_are_contains_links_ranked_after_the_dish():
    """Review of #24: a bundle links to the dishes it holds by a `contains` link (part-of, not is-a): an ask for a
    burger is answered by a Biggie Bag after every burger offer, labelled; its item facet stays what it is."""
    it = I.parse("burger", NOW)
    bag = deal("4 for $4 Biggie Bag", brand="wendys", venue="Wendy's")
    m = R.match_detail(bag, it, NOW)
    direct = R.match_detail(deal("$6 burgers"), it, NOW)
    assert m["matched"] and m["dish"]["distance"] == -2 and m["fit"] < direct["fit"], m
    assert S._dish_note(m["dish"]) == "Biggie Bag (includes a burger)"
    assert "burger" not in R.facets(bag)["item"], "a bundle is not a burger"
    for q in ("chicken sandwich", "nuggets", "fries"):
        assert R.match_detail(bag, I.parse(q, NOW), NOW)["matched"], q
    assert not R.match_detail(bag, I.parse("pizza", NOW), NOW)["matched"]
    assert R.match_detail(deal("Happy Meal $4", brand="mcdonalds", venue="McDonald's"), {"items": ["kids meal"]},
                          NOW)["matched"], "Happy Meal is-a kids meal"
    assert all(c in O.DISH for cs in O.CONTAINS.values() for c in cs) and not O.dish_problems()


def test_review_read_path_reads_words_with_the_links_matcher():
    """Review of #24: the positional checks (head of the title, the asked item's price) read the words through the
    links' own matcher (intent.DishRx over ontology.dish_spans), never a second synonym regex."""
    chick = I.pattern_for("chicken")
    assert isinstance(chick, I.DishRx) and chick.search("$15 chicken-fried steak") is None
    assert chick.search("$5 chicken sandwich").group(0) == "chicken sandwich"
    assert I.pattern_for("burger").search("$6 Quarter Pounder with Cheese").group(0).lower().startswith("quarter pounder")
    assert I.pattern_for("burger").search("Biggie Bag $5") is not None, "a bundle holding the dish"
    assert I.pattern_for("oyster").search("Docks Oyster Bar: $5 wine") is None
    assert I.pattern_for("oyster").unguarded().search("Docks Oyster Bar") is not None
    assert R.venue_is({"name": "Taco Shack"}, "taco", I.pattern_for("taco"))
    assert I.pattern_for("taco").fullmatch("tacos") and not I.pattern_for("taco").fullmatch("taco salad")
    assert I.pattern_for("cafe con leche") is None and I.pattern_for("mexican") is not None, "cuisines stay patterns"
    s = "Café con leche $2"                       # positions are the text's own, accents and all
    h = I.pattern_for("coffee").search(s)
    assert h and s[h.start():h.end()] == "Café con leche", h and h.group(0)


def test_review_taxonomy_additions_from_the_adversarial_asks():
    def m(q, title, brand=None, venue="Some Place"):
        return R.match_detail(deal(title, brand=brand, venue=venue), I.parse(q, NOW), NOW)["matched"]
    assert m("waffles", "$5 Belgian waffles") and not m("waffles", "$5 pancakes") and not m("pancakes", "$5 waffles")
    assert not m("waffles", "$4 waffle fries") and m("fries", "$4 waffle fries")
    assert m("chicken and waffles", "$14 chicken & waffles") and not m("chicken and waffles", "$8 fried chicken")
    assert m("chicken", "$14 chicken and waffles") and m("waffle", "$14 chicken and waffles")
    assert m("grinder", "$9 meatball grinder") and m("sandwich", "$12 shrimp po' boy") and m("sandwich", "$12 reuben")
    assert m("pop", "$1 pop") and m("pop", "$1 sodas") and not m("soda", "Pop-up dinner $40")
    assert m("shakes", "Half price shakes", venue="Sonic") and not m("shake", "$5 drafts", venue="Shake Shack")
    assert I.parse("shake", NOW)["items"] == ["milkshake"], "never sake"
    assert m("pie", "$5 apple pie") and not m("pie", "$12 large pie") and m("pizza", "$12 large pie")
    assert I.parse("pizza pie", NOW)["items"] == ["pizza"] and I.parse("pot pie", NOW)["items"] == ["pot pie"]
    assert m("soft drinks", "$1 soft drinks") and I.parse("soft drinks", NOW)["categories"] == []
    assert m("mussels", "$12 mussels") and not m("mussels", "$1 oysters") and m("shellfish", "$1 clams")
    assert m("veggie burger", "Impossible Whopper $5", "burger king", "Burger King")
    assert m("whopper", "Impossible Whopper $5", "burger king", "Burger King")
    assert m("dessert", "$3 churros") and not m("beer", "$8 root beer float") and not m("cookies", "$5 cookies and cream milkshake")
    assert m("slushie", "$1 slushes", "sonic", "Sonic") and m("soju", "$10 soju bottles") and m("curry", "$14 chicken tikka masala")
    assert R.dish_links(deal("$6 snack wrap", venue="Pub")) == {"wrap"}, "a chain item needs its brand"
    assert "snack wrap" in R.dish_links(deal("$6 Snack Wrap", brand="mcdonalds", venue="McDonald's"))


def test_review_links_follow_the_venue_and_every_write_path():
    reset()
    a = put("$5 drafts", ["draft beer"], vid="node/9")
    con = store.connect()
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (a,)).fetchone())
    assert DD.row_sig(d) != DD.row_sig({**d, "venue_id": "node/10"}), "a moved deal's rows are stale"
    con.execute("UPDATE deals SET items=?, title=? WHERE deal_id=?", (json.dumps([{"name": "$1 oysters"}]), "$1 oysters", a))
    assert DD.relink(con, [a]) >= 1
    con.commit()
    assert {r["dish_id"] for r in DD.load(con, [a])[a]} >= {"oyster"}
    assert DD.backfill(con)["changed"] == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {e!r}")
            import traceback
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
