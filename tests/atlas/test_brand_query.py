#!/usr/bin/env python3
"""Brand and venue names in deals_near's words (docs/DECISIONS.md, 2026-12-10): "McDonald's deals near me",
"olive garden", "deals at Five Guys" answer with that chain's offers at its nearest branch (radius backing off 3 / 5 /
10 / 25 mi until one fits), or say plainly that it has none, with labelled alternatives in `also`; a named local venue
answers with its own deals. Dish asks ("burger", "wings") stay item-strict. Offline: test_search.py's temp DB and
stubs, plus one area of this file's own.

  .venv/bin/python tests/atlas/test_brand_query.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import brand_ask as B  # noqa: E402

HERE = (36.1500, -95.9500)           # an area of this file's own
NEAR = {"lat": HERE[0], "lon": HERE[1]}
AT = T.on_weekday(HERE, 2, 17)       # the coming Wednesday, 5pm, on the place's clock

# chains of the real seed list (data/seed/chain_seed.json), so the brand catalogue knows them
V_MCD = T.venue(HERE, 400, 0, "McDonald's", brand="mcdonalds", amenity="fast_food", addr="1 Arch Rd")
ID_MCD1 = T.deal(None, "$5 McDouble meal", scope="brand", brand="mcdonalds", start=None, end=None, dayparts=(),
                 cats=("food",), deal_type="price_point", items=[{"name": "McDouble meal", "price": 5}])
ID_MCD2 = T.deal(None, "Free medium fries with a $1 app purchase", scope="brand", brand="mcdonalds", start=None,
                 end=None, dayparts=(), cats=("food",), gates=("app",), deal_type="free_item")
V_FIVE = T.venue(HERE, -300, 0, "Five Guys", brand="five guys", amenity="fast_food", addr="5 Guy St")   # no offer
V_WING = T.venue(HERE, 0, 900, "Wingstop", brand="wingstop", amenity="fast_food", addr="9 Wing Way")
ID_WING = T.deal(None, "10 boneless wings for $9.99", scope="brand", brand="wingstop", start=None, end=None,
                 dayparts=(), cats=("food",), tag_items=("wings",), deal_type="price_point",
                 items=[{"name": "boneless wings", "price": 9.99}])
V_OG = T.venue(HERE, 9600, 0, "Olive Garden", brand="olive garden", amenity="restaurant", addr="6 Garden Blvd")  # ~6 mi
ID_OG = T.deal(None, "Take-home entree for $6 with any entree", scope="brand", brand="olive garden", start=None,
               end=None, dayparts=(), cats=("food",), deal_type="price_point", items=[{"name": "take-home entree", "price": 6}])
# local places
V_BURG = T.venue(HERE, 200, -200, "Burger Den", amenity="restaurant", website="https://burgerden.example")
ID_BURG = T.deal(V_BURG, "$8 burger and fries", dayparts=("lunch", "dinner"), cats=("food",), start="11:00", end="22:00",
                 tag_items=("burger",), deal_type="price_point", items=[{"name": "burger and fries", "price": 8}])
V_TAV = T.venue(HERE, -200, 300, "Wing Night Tavern", website="https://wingnight.example")
ID_WINGS = T.deal(V_TAV, "Half-off wings", dayparts=("happy_hour",), cats=("food",), start="15:00", end="20:00",
                  tag_items=("wings",), deal_type="percent_off", items=[{"name": "wings"}])
V_LAN = T.venue(HERE, 500, 500, "Lucky Lantern", website="https://lantern.example")
ID_LAN = T.deal(V_LAN, "$5 drafts and $6 wells", start="16:00", end="19:00", items=[{"name": "drafts", "price": 5}])
V_QUIET = T.venue(HERE, -500, -500, "Quiet Corner", amenity="restaurant", website="https://quiet.example")   # no deals
V_FAR = T.venue(HERE, -6500, 0, "Harborview Oyster Grill", amenity="restaurant", website="https://harborview.example")  # 4 mi
ID_FAR = T.deal(V_FAR, "$1 oysters at the bar", cats=("food",), start="15:00", end="18:00", tag_items=("oysters",),
                items=[{"name": "oysters", "price": 1}])
# a chain by itself, a degree north: an add-on for lunch, and a breakfast deal with no breakfast hours
THERE = (37.1500, -95.9500)
V_CHK = T.venue(THERE, 400, 0, "Checkers", brand="checkers", amenity="fast_food", addr="7 Flag St")
ID_ADD, ID_BRK = (T.deal(None, title, scope="brand", brand="checkers", start=None, end=None, dayparts=part, cats=("food",), deal_type=kind,
                         items=[{"name": item, "price": p}]) for title, part, kind, item, p in (
    ("$1 side and fountain drink with any burger, weekday lunch", ("lunch",), "bundle", "side and fountain drink add-on with any burger", 1),
    ("$8 breakfast & brew", (), "price_point", "bagel and iced coffee", 8)))
for bk, name in (("checkers", "Checkers"), ("mcdonalds", "McDonald's"), ("five guys", "Five Guys"), ("wingstop", "Wingstop"),
                 ("olive garden", "Olive Garden")):
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?, ?, 500)", (bk, name))
for did in (ID_BURG, ID_WINGS, ID_LAN, ID_FAR):
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (did, T.store.now_iso(), T.store.now_iso()))
T.con.commit()
B.reset()


def near(**kw):
    return V.deals_near_v2(**{"near": NEAR, "at": AT, **kw})


def rows(r, *keys):
    return [d for k in (keys or ("deals", "chains")) for d in r.get(k) or []]


def ids(r, *keys):
    return [d["id"] for d in rows(r, *keys)]


def test_brand_in_words_spellings_possessives_and_dishes():
    for q in ("mcdonalds", "McDonald's", "McDonalds", "mc donalds", "McDonald's deals near me", "deals at McDonald's",
              "any mcdonald's specials?", "mcdonald", "mickey d's", "what's on at mcdonalds"):
        got = B.brand_in_words(q)
        assert got and got["name"] == "McDonald's" and "mcdonalds" in got["keys"] and got["rest"] is None, (q, got)
    assert B.brand_in_words("Olive Garden's specials")["name"] == "Olive Garden"
    assert B.brand_in_words("deals at Five Guys")["name"] == "Five Guys"
    got = B.brand_in_words("five guys burger")
    assert got["name"] == "Five Guys" and got["rest"] == "burger", got          # the brand wins; the dish is read on top
    assert B.brand_in_words("Chili's happy hour")["asks"] == "happy hour"
    assert B.brand_in_words("Wingstop")["name"] == "Wingstop" and B.brand_in_words("wingstop wings")["rest"] == "wings"
    assert B.brand_in_words("buffalo wild wings")["name"] == "Buffalo Wild Wings"
    for q in ("burger", "burgers", "wings", "buffalo wings", "tacos", "pizza", "coffee", "chili", "happy hour",
              "five dollar burgers", "sushi", "love", "bodega"):
        assert B.brand_in_words(q) is None, (q, B.brand_in_words(q))
    # a name after a place word or a negation is not the ask
    for q in ("happy hour near Starbucks", "burgers not McDonald's", "pizza except Domino's", "tacos close to taco bell"):
        assert B.brand_in_words(q) is None, q


def test_brand_ask_serves_only_that_brands_offers():
    for q in ("mcdonalds", "McDonald's deals", "deals at mcdonald's", "mickey d's", "McDonald's deals near me"):
        r = near(q=q)
        got = rows(r)
        assert got and all(d.get("brand") == "McDonald's" for d in got), (q, [(d.get("brand"), d.get("title")) for d in got])
        assert {ID_MCD1, ID_MCD2} <= set(ids(r)), (q, ids(r))
        assert ID_BURG not in ids(r, "deals", "chains", "also") and ID_LAN not in ids(r, "deals", "chains", "also")
        assert r["match"]["brand"] == "McDonald's" and r["match"]["offers"] >= 2
        assert r["trace"]["brand"]["brand"] == "McDonald's" and r["trace"]["tier"] == "typed"
        assert r["trace"]["query"]["brand"] == ["mcdonalds"] and r["trace"]["radius"]["used_mi"] == 3
    w = near(q="Wingstop")
    assert ids(w) == [ID_WING] and ID_WINGS not in ids(w, "deals", "chains", "also"), ids(w)


def test_brand_far_away_widens_to_its_nearest_branch_with_an_offer():
    r = near(q="olive garden")
    assert ids(r) == [ID_OG], ids(r)
    rad = r["trace"]["radius"]
    assert rad["used_mi"] == 10 and [t["mi"] for t in rad["tried"]] == [3, 5, 10], rad
    assert "until an offer of Olive Garden fits" in rad["rule"]
    assert r["say"].startswith("No Olive Garden offer within 3 miles, so this looks out to 10 miles."), r["say"]
    # a radius the caller sent is kept: none inside it, said, with the next step
    c = near(q="Olive Garden", radius_mi=3)
    assert not rows(c) and c["trace"]["radius"]["used_mi"] == 3 and c["trace"]["radius"]["next_step_mi"] == 5
    assert "No current Olive Garden offer is known within 3 miles" in c["say"] and "radius_mi 5" in c["say"], c["say"]


def test_words_that_miss_still_name_what_the_brand_has():
    """(2026-12-24) "Bareburger lunch combo" said no current offer while the chain had one"""
    for q in ("Olive Garden sushi", "olive garden oysters deal"):
        r = near(q=q)
        asked = r["trace"]["brand"]["other_words"]
        assert ids(r) == [ID_OG] and r["match"]["offers"] == 1, (ids(r), r["match"])
        assert r["say"].startswith(f"No Olive Garden offer fits '{asked}' exactly within 25 miles. Olive Garden does have: "
                                   "Take-home entree for $6 with any entree, 6.0 miles away"), r["say"]
        assert rows(r)[0]["label"].startswith(f"does not fit '{asked}' exactly"), rows(r)[0]["label"]
    r = near(q="Olive Garden sushi", radius_mi=3)               # the caller's radius is kept
    assert not rows(r) and "No current Olive Garden offer for 'sushi' is known within 3 miles" in r["say"], r["say"]
    # the second search runs only for a chain with a deal in the circle already read
    from dealfinder.atlas import search as S
    real, saw = S.chain_in_reach, []
    try:
        S.chain_in_reach = lambda *a: saw.append(real(*a)) or saw[-1]
        near(q="Olive Garden sushi"), near(q="Five Guys burger"), near(q="Olive Garden sushi", radius_mi=3)
        assert saw == [True, False, False], saw
    finally:
        S.chain_in_reach = real


def test_a_fit_is_never_denied():
    """(2026-12-24, review of #527) A chain's add-on answers when the chain is named ("Bareburger lunch combo"); a deal whose own
    title holds the asked word is the closest one, not one that does not fit; an excluded deal that fits is not denied."""
    at = {"lat": THERE[0], "lon": THERE[1]}
    r = near(near=at, q="Checkers lunch", at=T.on_weekday(THERE, 2, 12))
    assert ID_ADD in ids(r) + ids(r, "chains") and "does not fit" not in str(rows(r)) + r["say"], r["say"]
    r = near(near=at, q="Checkers brew")
    assert r["say"].startswith("Closest Checkers offers to 'brew': $8 breakfast & brew") and rows(r)[0]["id"] == ID_BRK, r["say"]
    assert [("does not fit" in (d.get("label") or "")) for d in rows(r)] == [False, True], rows(r)
    # (2026-12-24, with #529) an allergy or diet word: every row says that the deal does not state it (free_from.told)
    for q, no in (("gluten free brew", "gluten free"), ("vegan brew", "vegan"), ("nut free brew", "nut free"), ("nut allergy", "nut free"),
                  ("no dairy", "dairy free"), ("shellfish allergy", "shellfish free"), ("gluten free", "gluten free")):
        r = near(near=at, q="Checkers " + q)
        assert rows(r) and all(f"not said to be {no}" in (d.get("label") or "") for d in rows(r)), (q, rows(r))
        assert r["say"].startswith(f"None of these deals is said to be {no}") and "''" not in r["say"], (q, r["say"])
        assert "allergy" not in q or not r.get("also"), r.get("also")
    # a diet alone: nothing more is said of it; with other words, what those do not fit is said
    assert "exactly" not in near(near=at, q="Checkers gluten free")["say"]
    assert "No gluten free Checkers offer fits 'happy hour' exactly" in (r := near(near=at, q="Checkers gluten free happy hour"))["say"], r["say"]
    r = near(near=at, q="Checkers brew", exclude=[ID_BRK])
    assert r["say"].startswith("No other Checkers offer fits 'brew' exactly"), r["say"]


def test_brand_with_no_offer_says_so_and_labels_alternatives():
    r = near(q="five guys")
    assert not r.get("deals") and not r.get("chains"), r.get("deals")
    assert r["say"].startswith("No current Five Guys offer is known within 25 miles; the nearest Five Guys is 0.2 miles "
                               "away (5 Guy St)."), r["say"]
    assert "Closest alternatives, not Five Guys:" in r["say"]
    assert r["match"]["offers"] == 0 and 250 <= r["match"]["nearest_branch"]["distance_m"] <= 350, r["match"]
    alts = r.get("also") or []
    assert 1 <= len(alts) <= 3 and all(d["label"] == "not Five Guys: a nearby alternative" and d["alt"] == "other_place"
                                       for d in alts), alts
    assert [t["mi"] for t in r["trace"]["radius"]["tried"]] == [3, 5, 10, 25]
    # the other words are kept: "Five Guys burger" is a burger at Five Guys; none, and a burger nearby is offered
    b = near(q="Five Guys burger")
    assert not rows(b) and "No current Five Guys offer for 'burger'" in b["say"], b["say"]
    assert ID_BURG in ids(b, "also"), ids(b, "also")


def test_dish_asks_stay_item_strict():
    r = near(q="burger")
    assert "brand" not in r["trace"] and "match" not in r and ID_BURG in ids(r), (r["trace"], ids(r))
    assert r["trace"]["query"].get("dish") == ["burger"]
    w = near(q="wings")
    assert "brand" not in w["trace"] and ID_WINGS in ids(w), (w["trace"], ids(w))
    n = near(q="burgers not McDonald's")
    assert "brand" not in n["trace"] and ID_MCD1 not in ids(n), (n["trace"], ids(n))


def test_named_local_venue_answers_with_its_own_deals():
    r = near(q="deals at Lucky Lantern")
    assert ids(r) == [ID_LAN] and r["match"]["venue"] == "Lucky Lantern" and r["match"]["deals"] == 1, (ids(r), r.get("match"))
    assert all(d["label"] == "not Lucky Lantern: a nearby alternative" for d in r.get("also") or []), r.get("also")
    q = near(q="Quiet Corner")
    # (2026-12-16) its website is on file and was never read: said so, never "No deals known"
    assert not rows(q) and q["match"] == {"venue": "Quiet Corner", "deals": 0, "site": {"state": "not_yet_checked"}}, \
        q.get("match")
    assert q["say"].startswith("We haven't read Quiet Corner's website yet, so we don't know its deals."), q["say"]
    assert q.get("also") and all(d["label"].startswith("not Quiet Corner") for d in q["also"])
    assert q["trace"]["radius"]["used_mi"] == 3, q["trace"]["radius"]       # found in the circle: no backoff for it
    # a named venue outside the first circle: the circle widens until it is in it
    f = near(q="Harborview Oyster Grill")
    assert ids(f) == [ID_FAR] and f["match"]["venue"] == "Harborview Oyster Grill", (ids(f), f.get("match"), f["say"])
    assert f["trace"]["radius"]["used_mi"] == 5 and f["say"].endswith(
        "Harborview Oyster Grill is not within 3 miles, so this looks out to 5 miles."), f["say"]
    # a name known nowhere near: said, the first circle's rows are labelled alternatives
    u = near(q="Cafe Sevillana")
    assert not rows(u) and u["match"]["unknown"] and u["trace"]["radius"]["used_mi"] == 3, (u.get("match"), u["trace"]["radius"])
    assert u.get("also") and all("no venue of that name is known near here" in d["label"] for d in u["also"])


def test_a_venues_whole_name_at_the_point_beats_a_chain_and_a_dish():
    """"Wasabi Sushi and Teriyaki" was read as the chain Wasabi, "Bites & Pints" as a wish for bites."""
    at = (36.6000, -95.4000)
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('wasabi', 'Wasabi', 60)")
    was = T.venue(at, 0, 0, "Wasabi Sushi and Teriyaki", website="https://wst.example")
    bites = T.venue(at, 0, 60, "Bites & Pints", website="https://bitespints.example")
    buona = T.venue(at, 60, 0, "Buona Pasta - Claremore", website="https://buona.example")
    bare = T.venue(at, 0, 90, "Wasabi Noodle Den", website="https://wnd.example")                 # no deals
    tav = T.venue(at, 300, 0, "Elm Tavern", website="https://elm.example")
    want = {v: T.deal(v, t, start="11:00", end="21:00", dayparts=("lunch", "dinner"), items=[{"name": n, "price": 9}], tag_items=tags)
            for v, t, n, tags in ((was, "$9 lunch box", "lunch box", ()), (bites, "$9 burger", "burger", ("burger",)),
                                  (buona, "$9 lasagna", "lasagna", ()), (tav, "$9 bites plate", "bites plate", ()))}
    for did in want.values():
        T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                      (did, T.store.now_iso(), T.store.now_iso()))
    T.con.commit()
    B.reset()
    first = lambda q, p=at: next(iter(ids(near(near={"lat": p[0], "lon": p[1]}, q=q))), None)  # noqa: E731
    for v, asks in ((was, ("Wasabi Sushi and Teriyaki", "wasabi sushi & teriyaki", "The Wasabi Sushi and Teriyaki", "Wasabi Sushi and Teriyaki "
                           "Restaurant", "deals at Wasabi Sushi and Teriyaki", "Wasabi Sushi and Teriyaki Claremore")),
                    (bites, ("Bites & Pints", "Bites and Pints", "Bites & Pints happy hour")),
                    (buona, ("Buona Pasta - Claremore", "Buona Pasta"))):
        for q in asks:
            assert first(q) == want[v], q
    # a name that is a chain's word for word, on a venue not mapped as that chain: its own deal, else the chain's answer
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('china wok', 'China Wok', 300)")
    wok = T.venue(at, 0, -80, "China Wok", website="https://chinawok.example")
    did = T.deal(wok, "$8 lunch combo", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "lunch combo", "price": 8}])
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)", (did, T.store.now_iso(), T.store.now_iso()))
    T.con.commit()
    B.reset()
    assert first("China Wok") == did and near(q="McDonald's")["match"]["brand"] == "McDonald's"
    # a venue whose name is only a part of the chain's, or stands beside it in the ask, does not take the chain's ask
    T.con.executemany("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?, ?, 300)", [("olive garden", "Olive Garden"), ("papa johns", "Papa John's"),
                      ("buffalo wild wings", "Buffalo Wild Wings")])
    T.venue(at, 0, 120, "The Garden Restaurant", website="https://garden.example")
    T.venue(at, 0, 130, "John's", website="https://johns.example")
    T.venue(at, 0, 140, "The Wild", website="https://wild.example")
    T.venue(at, 0, 150, "Javi's China Wok", website="https://javis.example")
    T.venue(at, 0, 160, "Buffalo Wild Wings", website="https://bww.example")                      # a branch mapped without its chain
    T.con.commit()
    B.reset()
    for q, chain in (("Olive Garden", "Olive Garden"), ("Olive Garden lunch", "Olive Garden"), ("Papa John's", "Papa John's"), ("Buffalo Wild Wings", "Buffalo Wild Wings"),
                     ("Olive Garden near Elm Tavern", "Olive Garden")):
        assert near(near={"lat": at[0], "lon": at[1]}, q=q)["match"].get("brand") == chain, q
    assert near(near={"lat": at[0], "lon": at[1]}, q="Javi's China Wok")["match"].get("venue") == "Javi's China Wok"
    # what a place IS comes from its key or its own website, never from words: a branch with more in its name keeps the
    # chain's offers, beside its own deals; without either, one sentence for the chain
    for i in range(3):
        T.venue(at, 3000 + i * 50, 0, "China Wok", brand="china wok", website=f"https://www.chinawok-us.example/{i}")
    from dealfinder.atlas import verify
    verify.chain_domains.cache_clear()
    shop = T.venue(at, 0, 170, "China Wok Shop 2", website="https://chinawok-us.example/shop-2")
    mine = T.deal(shop, "$7 soup", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "soup", "price": 7}])
    T.con.commit()
    r = near(near={"lat": at[0], "lon": at[1]}, q="China Wok Shop 2")
    assert r["match"]["brand"] == "China Wok" and mine in ids(r), r
    r = near(near={"lat": at[0], "lon": at[1]}, q="China Wok Shop 2 oysters")      # its own deal is named, never "none"
    assert mine in ids(r) and r["say"].startswith("No China Wok offer fits 'oysters' exactly"), r["say"]
    # the branch asked has no deal, another has: said, never passed off as this one's
    a = T.venue(at, 0, 180, "Pasta Italia Uno", addr="1 First Ave", website="https://pi.example")
    b = T.venue(at, 2000, 0, "Pasta Italia Uno", addr="9 Ninth Ave, Claremore", website="https://pi.example")
    did = T.deal(b, "$9 penne", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "penne", "price": 9}])
    T.con.commit()
    r = near(near={"lat": at[0], "lon": at[1]}, q="Pasta Italia Uno")
    assert first("Pasta Italia Uno") == did and r["say"].startswith("No deal known at 1 First Ave; this is the 9 Ninth Ave branch. "), r["say"]
    r = near(near={"lat": at[0], "lon": at[1]}, q="Wasabi Noodle Den")
    assert (r["match"]["venue"], r["match"]["deals"]) == ("Wasabi Noodle Den", 0) and "we don't know its deals. Nearby instead: " in r["say"], r["say"]
    # a longer whole name farther off is not a shorter one at the point
    vs = [{"venue_id": "e", "name": "Efeste Wine Tasting Room", "lat": at[0] + .03, "lon": at[1], "distance_m": 3300},
          {"venue_id": "t", "name": "The Tasting Room", "lat": at[0], "lon": at[1], "distance_m": 100}]
    assert T.S.venue_focus("Efeste Wine Tasting Room", vs, [])["venues"] == {"e"} and T.S.venue_focus("The Tasting Room", vs, [])["venues"] == {"t"}
    # the dish, the chain, and a place farther off than the point itself stay what they were
    vs = [{"venue_id": "b", "name": "Bites & Pints", "lat": at[0], "lon": at[1], "distance_m": 10}]
    assert T.S.own_name("Bites & Pints", vs) and not T.S.own_name("bites and pints", vs) and not T.S.own_name("bites", vs)
    assert not T.S.own_name("Bites & Pints", [{**vs[0], "distance_m": 400}]) and not T.S.own_name("Bites & Pints", [{**vs[0], "name": "Bites & Pints Too"}])
    assert near(near={"lat": at[0], "lon": at[1]}, q="Wasabi")["match"]["brand"] == "Wasabi"


def test_a_whole_name_asked_by_town_is_looked_up_in_the_whole_town():
    """A city ask looked a few km around the centre: a place at the edge of town was read as a chain, a dish or nothing."""
    from dealfinder.atlas import places, town
    p = places.read("Omaha, NE")["place"]
    at = (p["lat"], p["lon"])
    T.con.executemany("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?, ?, 300)", [("margaritas", "Margaritas"), ("olive garden", "Olive Garden")])
    v = {k: T.venue(at, n, e, name, website=f"https://{k}.example") for k, n, e, name in (
        ("edge", 0, -11000, "Las Margaritas"), ("near", 0, 300, "The Tasting Room"), ("far", 0, -9000, "Efeste Wine Tasting Room"),
        ("cafe", 0, -9500, "Sushi Cafe"), ("one", 0, 500, "Doggi's Arepa Bar"), ("two", 0, -10000, "Doggis Arepa Bar"),
        ("garden", 0, 700, "The Garden Restaurant"), ("bare", 0, -10500, "Kitchen 67"), ("gone", 0, -200000, "Faraway Grill Room"), ("shop", 0, -10700, "Taco Shop"))}
    did = {k: T.deal(v[k], f"$9 plate {k}", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "plate", "price": 9}])
           for k in v if k not in ("one", "garden", "bare", "shop")}
    T.con.executemany("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                      [(d, T.store.now_iso(), T.store.now_iso()) for d in did.values()])
    T.con.commit()
    B.reset()
    ask = lambda q, place="Omaha, NE": near(near={"place": place}, q=q)  # noqa: E731
    # no index (the live store, or a copy made before it): never a scan, read as before
    assert town.named("Las Margaritas", "Omaha, NE") is None and ask("Las Margaritas")["match"].get("brand") == "Margaritas"
    T.con.execute("CREATE INDEX venues_norm ON venues(norm_name)")        # (made by ops/atlas-public-snapshot.sh)
    for k, q in (("edge", "Las Margaritas"), ("edge", "las margaritas happy hour"), ("far", "Efeste Wine Tasting Room"),
                 ("two", "Doggi's Arepa Bar"), ("two", "Doggi's Arepa Bar Omaha")):
        r = ask(q)
        assert ids(r)[:1] == [did[k]], (q, r.get("say"))
    r = ask("Doggi's Arepa Bar")                                         # two of them: said, the one with a deal first
    assert r["say"].startswith("2 places of this name in or near Omaha, NE") and len(r["match"]["venues"]) == 2, r["say"]
    # the suburb's one, asked under the metro's city: shown, with its town; the city's own comes first when it has a deal
    ph, te = places.read("Phoenix, AZ")["place"], places.read("Tempe, AZ")["place"]
    sub = T.venue((te["lat"], te["lon"]), 0, 0, "Copper Kettle Yard", website="https://ck.example")
    d1 = T.deal(sub, "$9 plate", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "plate", "price": 9}])
    T.con.commit()
    r = ask("Copper Kettle Yard", "Phoenix, AZ")
    assert ids(r)[:1] == [d1] and r["say"].startswith("Copper Kettle Yard is in Tempe, AZ, not Phoenix, AZ. "), r["say"]
    own = T.venue((ph["lat"], ph["lon"]), 0, 9000, "Copper Kettle Yard", website="https://ck2.example")
    r = ask("Copper Kettle Yard", "Phoenix, AZ")
    assert ids(r)[:1] == [d1] and "2 places of this name in or near Phoenix, AZ" in r["say"] and "Tempe, AZ" in r["say"], r["say"]
    d2 = T.deal(own, "$8 plate", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "plate", "price": 8}])
    T.con.commit()
    assert ids(ask("Copper Kettle Yard", "Phoenix, AZ")) == [d2]
    r = ask("Kitchen 67")
    assert r["match"]["venue"] == "Kitchen 67" and "Kitchen 67" in r["say"] and not ids(r), r["say"]
    # the words may be no name: what they find without the place follows, as other places, and nothing main finds is lost
    from dealfinder import public as P
    for q, first in (("Kitchen 67", []), ("Efeste Wine Tasting Room", [did["far"]])):
        tok = P._WORDS_ONLY.set(True)
        words = ask(q)
        P._WORDS_ONLY.reset(tok)
        r = ask(q)
        old = [i for k in ("deals", "chains", "also") for i in ids(words, k)]
        assert old and ids(r) == first and [i for i in old if i not in first] == ids(r, "also"), (q, old, r)
        assert all(d["label"].startswith("not ") and d["alt"] == "other_place" for d in r["also"]), r["also"]
        assert "no other deals" not in r["say"].lower(), r["say"]
        assert first or "Kitchen 67" in r["say"].split("Nearby")[0] and "Nearby instead: " in r["say"], r["say"]
    # a dish, a chain, a part of a name, another name beside it, a place out of town: read as before
    for q in ("sushi", "sushi cafe", "Sushi Cafe", "taco shop", "Taco Shop", "tasting", "Olive Garden", "Sushi Cafe and Blue Moon", "Faraway Grill Room", "happy hour"):
        got = town.named(q, "Omaha, NE")
        assert not got or q == "Olive Garden", (q, got)
    og = T.deal(T.venue(at, 0, -8000, "Olive Garden", website="https://og.example"), "$7 soup", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "soup", "price": 7}])
    T.con.commit()                                     # a branch mapped without its chain: the chain's ask, its own deal shown
    assert ask("Olive Garden")["match"]["brand"] == "Olive Garden" and og in ids(ask("Olive Garden"))
    assert ask("Margaritas")["match"]["brand"] == "Margaritas"
    assert town.named("Las Margaritas", "Tempe, AZ") is None and not town.named("Las Margaritas", "Old Market, Omaha, NE")
    # words the deals of other places say, or longer names hold, are no name in a whole town; a name nobody else says stays one
    for i, name in enumerate(("Early Riser", "Zebra Court", "Quiet Heron")):
        T.venue(at, 0, -9000 - 300 * i, name, website=f"https://w{i}.example")
    T.con.commit()
    T.venue(at, 0, -9900, "Zogo Express", website="https://zogo.example"); T.con.commit()
    assert town.named("Zogo Express", "Omaha, NE")                       # its own word before a kind of place is a name, no dish
    assert all(town.named(q, "Omaha, NE") for q in ("early riser plates", "Zebra Court", "Quiet Heron"))
    for i in range(town.SAID_AT[1]):
        T.deal(T.venue(at, 90000, 500 * i, f"Diner {chr(65 + i)}", website=f"https://d{i}.example"), "Early riser plate $6", start="06:00", end="09:00")
    for i in range(town.NAMED_AT):
        T.venue(at, 95000, 500 * i, f"Stop{chr(65 + i)} Zebra Court", website=f"https://z{i}.example")
    T.con.commit()
    assert not town.named("early riser plates", "Omaha, NE") and not town.named("Zebra Court", "Omaha, NE") and town.named("Quiet Heron", "Omaha, NE")
    assert places.named_metro("Phoenix", "AZ") and not places.named_metro("Tempe", "AZ")


def test_a_chains_own_site_is_the_registrys_or_most_of_its_branches():
    """A franchise owner's, an ordering platform's, a mall's, a hotel's or a co-branded store's site is not the chain's own."""
    from dealfinder.atlas import verify
    at = (36.9, -96.4)
    sites = ["https://noodlebarn.example/a", "https://noodlebarn.example/b", "https://noodlebarn.example/c", "https://noodlebarn.example/d", "https://noodlebarn.example/e", "https://noodlebarn.example/f",
             "https://barnowners.example/x", "https://barnowners.example/y", "https://barnowners.example/z", "https://bigmall.example/food", "https://grandhotel.example/eat"]
    platforms = ["https://order.toasttab.com/online/barn", "https://barn.square.site/", "https://www.clover.com/online-ordering/barn", "https://orders.co/barn"]
    for i, u in enumerate(sites + platforms * 5):
        T.venue(at, 60 * i, 0, "Noodle Barn", brand="noodle barn", website=u)
    for i in range(2):                               # two branches are too few to tell a chain's site by
        T.venue(at, 60 * i, 90, "Gioia Deli", brand="gioia deli", website="https://sandwichgiant.example/")
    T.con.commit()
    verify.chain_domains.cache_clear()
    assert verify.chain_domains("noodle barn") == {"noodlebarn.example"} and not verify.chain_domains("gioia deli")
    is_ = lambda u, k="noodle barn", **v: verify.is_chains({"name": "Noodle Barn Two", "website": u, **v}, [k])
    assert is_("https://www.noodlebarn.example/two") and is_("", brand_key="noodle barn")
    assert not any(is_(u) for u in ("", None, *platforms, *sites[6:]))
    assert is_("https://www.rallys.com/1", "checkers") and not is_("https://www.tacobell.com/1", "kfc")


def test_a_branch_only_its_website_tells_answers_the_chains_ask():
    """(2026-12-24) "Hook & Reel" beside "Hook & Reel Cajun Seafood & Bar", mapped without its key: said to have no offer and no location."""
    from dealfinder.atlas import verify
    at = (36.2, -97.4)
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('hook and reel', 'Hook & Reel', 30)")
    for i in range(3):
        T.venue(at, 90000 + 90 * i, 0, "Hook & Reel", brand="hook and reel", website="https://hookreel.example/")
    v = {n: T.venue(at, 1800 + 200 * i, 0, n, website=u) for i, (n, u) in enumerate((
        ("Hook & Reel Cajun Seafood", "https://www.hookreel.example/x"), ("Hook Lounge", "https://hookreel.example/y"), ("Hook & Reel Bait", "https://bait.example")))}
    did = {n: T.deal(i, "$9 shrimp", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "shrimp", "price": 9}]) for n, i in v.items()}
    T.con.commit(); B.reset(); verify.chain_domains.cache_clear()
    r = near(near={"lat": at[0], "lon": at[1]}, q="Hook & Reel")
    assert ids(r) == [did["Hook & Reel Cajun Seafood"]], r["say"]                # its website and its name; never one of the two alone
    more = [T.venue(at, 3000 + 150 * i, 0, "Hook & Reel Cajun Seafood", website="https://hookreel.example/") for i in range(30)]    # more than a query takes
    T.con.commit()
    assert did["Hook & Reel Cajun Seafood"] in ids(near(near={"lat": at[0], "lon": at[1]}, q="Hook & Reel"))
    for i in more:
        T.deal(i, "$8 crab", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "crab", "price": 8}])
    T.con.commit()
    assert did["Hook & Reel Cajun Seafood"] in ids(near(near={"lat": at[0], "lon": at[1]}, q="Hook & Reel", radius_mi=10))
    T.con.execute("UPDATE deals SET status='expired' WHERE venue_id IN (SELECT venue_id FROM venues WHERE website LIKE '%hookreel%')"); T.con.commit()
    r = near(near={"lat": at[0], "lon": at[1]}, q="Hook & Reel")
    assert r["match"]["nearest_branch"]["name"] == "Hook & Reel Cajun Seafood", r["say"]


def test_a_chains_bare_name_is_answered_from_its_nearest_mapped_branch():
    """A place with the chain's bare name and no proof that it is the chain's never stands in for the nearest branch."""
    at = (36.7000, -95.1000)
    T.venue(at, 120, 0, "Five Guys", brand="five guys", addr="1 Mapped St")
    T.venue(at, 50, 0, "Five Guys", addr="9 Elsewhere Rd")
    T.con.commit(); B.reset()
    got = near(near={"lat": at[0], "lon": at[1]}, q="Five Guys")["match"]["nearest_branch"]
    assert got["addr"] == "1 Mapped St" and isinstance(got["distance_m"], int), got


def test_a_sentence_never_names_a_branch_of_another_name():
    """(2026-12-24) "PJ's Coffee", filed under Papa John's, was called the nearest Papa John's."""
    at = (38.9000, -98.1000)
    T.venue(at, 60, 0, "Guy's Coffee", brand="five guys", addr="7 Wrong St"); T.con.commit(); B.reset()
    ask = lambda q: near(near={"lat": at[0], "lon": at[1]}, q=q)  # noqa: E731
    r = ask("Five Guys")
    # the chain's website proves a slip of its name, and another name only when two of its branches bear it
    v = {"name": "St. Louis Bread Co.", "website": "https://locations.panerabread.com/mo/1"}
    says = lambda name: T.S.says_chain({**v, "name": name}, ["panera"])  # noqa: E731
    assert says("Panerra Bred") and not says("Wok Chi Kitchen") and not says(v["name"])
    for i in (1, 2):
        T.venue(at, 90000 + 500 * i, 0, "St. Louis Bread Co." if i == 1 else "St. Louis Bread Company", brand="panera", website=f"https://locations.panerabread.com/mo/{i}")
    T.con.commit()
    assert says(v["name"]) and not says("Wok Chi Kitchen") and not T.S.says_chain({"name": v["name"], "website": "https://bread.example"}, ["panera"])
    assert "nearest" not in r["say"] and "Wrong" not in r["say"] and "is mapped" not in r["say"] and not r["match"].get("nearest_branch"), r["say"]
    T.venue(at, 900, 0, "Five Guys", brand="five guys", addr="8 Right St"); T.con.commit(); B.reset()
    assert ask("Five Guys")["match"]["nearest_branch"]["addr"] == "8 Right St"
    # and asked by its own name, the chain's branches and deals are not its own
    did = T.deal(T.venue(at, 950, 0, "Five Guys", brand="five guys"), "$9 burger lunch", start="11:00", end="15:00", dayparts=("lunch",), items=[{"name": "burger", "price": 9}])
    T.con.commit(); B.reset()
    r = ask("Guy's Coffee")
    assert r["match"]["venue"] == "Guy's Coffee" and did not in ids(r) and did in ids(ask("Five Guys")), r["say"]


def test_no_offer_is_not_said_of_a_branch_whose_deal_is_held_back():
    at = (36.8000, -95.0000)
    v = T.venue(at, 50, 0, "Five Guys", brand="five guys", addr="1 Held St")
    say = lambda: near(near={"lat": at[0], "lon": at[1]}, q="Five Guys happy hour")["say"]  # noqa: E731
    B.reset(); assert say().startswith("No ") and "that we could verify" not in say()
    def hold(title, **kw):
        did = T.deal(v, title, **kw)
        T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'unserved', ?, ?)", (did, T.store.now_iso(), T.store.now_iso()))
        T.con.commit(); B.reset()
    hold("Weekday lunch combo $9", start="11:00", end="15:00", dayparts=("lunch",), cats=("food",), deal_type="bundle", items=[{"name": "lunch combo", "price": 9}])
    assert say().startswith("No ") and "that we could verify" not in say(), say()               # a held lunch deal says nothing about a happy hour
    hold("Happy hour: $2 off drafts", start="15:00", end="19:00", items=[{"name": "drafts", "price": 2}])
    assert "offer for 'happy hour' that we could verify" in say(), say()


def test_with_no_branch_near_the_start_of_the_chains_name_is_a_place():
    """(2026-12-24) "Ninety Nine", mapped without key or website, asked as "Ninety Nine Restaurant & Pub"."""
    at = (36.4, -98.4)
    T.con.executemany("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?, ?, 30)", [("quiet elk restaurant and pub", "Quiet Elk Restaurant & Pub"), ("elk lake house", "Elk Lake House")])
    v = [T.venue(at, 0, 40 * i, n) for i, n in enumerate(("Quiet Elk", "Lake House", "Elk"))]
    did = [T.deal(i, "$9 stew", start="11:00", end="21:00", dayparts=("lunch",), items=[{"name": "stew", "price": 9}]) for i in v]
    T.con.commit(); B.reset()
    ask = lambda q: near(near={"lat": at[0], "lon": at[1]}, q=q)  # noqa: E731
    for q in ("Quiet Elk Restaurant & Pub", "Quiet Elk Restaurant & Pub happy hour"):
        assert ids(ask(q)) == [did[0]], ask(q)["say"]
    assert not ids(ask("Elk Lake House"))                                      # the end of a name, or one word of it, is another place
    T.venue(at, 2500, 0, "Quiet Elk Restaurant & Pub", brand="quiet elk restaurant and pub"); T.con.commit()
    assert not ids(ask("Quiet Elk Restaurant & Pub"))                          # its own branch is near: the chain, as before


def test_a_chains_own_rows_come_before_a_branch_only_its_website_tells():
    """(2026-12-25) Granite City: its own Saturday deal came after another branch's taco, on that day."""
    from dealfinder.atlas import verify
    at = (38.4, -98.4)
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('birch hollow', 'Birch Hollow', 30)")
    vs = [T.venue(at, 900 + i * 50, 0, "Birch Hollow", brand="birch hollow", website=f"https://birchhollow.example/{i}") for i in range(3)]
    other = T.venue(at, 300, 0, "Birch Hollow Food & Brewery", website="https://birchhollow.example/9")
    own = T.deal(vs[0], "$9 stew", start="11:00", end="13:00", dayparts=("lunch",), items=[{"name": "stew", "price": 9}])
    now = T.deal(other, "$10 taco", start="15:00", end="21:00", dayparts=("dinner",), items=[{"name": "taco", "price": 10}])
    T.con.commit(); B.reset(); verify.chain_domains.cache_clear()
    ask = lambda q, **kw: near(near={"lat": at[0], "lon": at[1]}, q=q, at=T.on_weekday(at, 2, 17), **kw)  # noqa: E731
    r = ask("Birch Hollow")
    assert ids(r) == [own, now] and r["say"].index("$9 stew") < r["say"].index("$10 taco"), r["say"]
    one = ask("Birch Hollow", limit=1)
    assert ids(one) == [own] and ids(V.deals_near_v2(next_=one["next"], at=T.on_weekday(at, 2, 17))) == [now], one.get("next")
    assert ids(ask("Birch Hollow Food & Brewery"))[0] == now                    # the place asked for is never moved back


def test_alternatives_beside_an_allergy_say_what_is_not_stated():
    """(2026-12-25) "Sweetgreen gluten free" had none, "Sweetgreen nut free" three."""
    at = (38.4, -97.4)
    T.venue(at, 300, 0, "Five Guys", brand="five guys", amenity="fast_food")
    T.deal(T.venue(at, 0, 90, "Slice Barn", cuisine="pizza;gluten_free"), "Half-price pizza", start="11:00", end="22:00", dayparts=("dinner",), cats=("food",), tag_items=("pizza",))
    T.con.commit()
    for w in ("gluten free", "nut free"):
        also = near(near={"lat": at[0], "lon": at[1]}, q=f"Five Guys {w}").get("also")
        assert also and all(f"not said to be {w}" in d["label"] for d in also), (w, also)
        assert "''" not in near(near={"lat": at[0], "lon": at[1]}, q=f"Five Guys {w}")["say"]


def test_a_filter_that_removes_a_chains_offers_never_denies_them():
    """(2026-12-25) "Wendy's" with the diet filter said "No current Wendy's offer is known" above eight of them."""
    assert rows(near(q="Olive Garden", radius_mi=25))
    for f in ({"diet": ["gluten free"]}, {"max_price": 0.5}):
        r = near(q="Olive Garden", radius_mi=25, filter=f)
        assert not rows(r) and "No current Olive Garden offer that fits your filters is known" in r["say"], (f, r["say"])


def test_every_chain_name_with_an_ampersand_is_read():
    """(2026-12-24) "Dave & Buster's" was read as no chain, even alone: the "&" was dropped before the look-up, which knows it as "and"."""
    names = sorted({e["name"] for e in B.catalogue(None).values() if "&" in e["name"]})
    assert len(names) > 40 and "Dave & Buster's" in names, names
    for n in names:
        for q in (n, n.replace("&", "and"), n.replace(" & ", " &")):
            got = B.brand_in_words(q)
            assert got and got["name"] == n and got["rest"] is None, (q, got)
        got = B.brand_in_words(f"{n} burger & fries")
        assert got["name"] == n and got["rest"] == "burger fries", got                 # the words around it as before
    for q in ("burger & fries", "fish & chips", "mac & cheese", "wings & beer", "bar & grill", "surf & turf", "salt & pepper"):
        assert B.brand_in_words(q) is None, q


def test_brand_paging_keeps_the_brand():
    r = near(q="mcdonalds", limit=1)
    assert len(rows(r)) == 1 and r["next"]["q"] == "mcdonalds", r.get("next")
    r2 = V.deals_near_v2(next_=r["next"], at=AT)
    assert rows(r2) and all(d.get("brand") == "McDonald's" for d in rows(r2)) and not set(ids(r2)) & set(ids(r))


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", n, "->", type(e).__name__, str(e)[:600])
            traceback.print_exc(limit=4)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
