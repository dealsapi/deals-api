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
for bk, name in (("mcdonalds", "McDonald's"), ("five guys", "Five Guys"), ("wingstop", "Wingstop"),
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
    assert f["trace"]["radius"]["used_mi"] == 5 and f["say"].startswith(
        "Harborview Oyster Grill is not within 3 miles, so this looks out to 5 miles."), f["say"]
    # a name known nowhere near: said, the first circle's rows are labelled alternatives
    u = near(q="Cafe Sevillana")
    assert not rows(u) and u["match"]["unknown"] and u["trace"]["radius"]["used_mi"] == 3, (u.get("match"), u["trace"]["radius"])
    assert u.get("also") and all("no venue of that name is known near here" in d["label"] for d in u["also"])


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
