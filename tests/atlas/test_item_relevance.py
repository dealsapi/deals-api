#!/usr/bin/env python3
"""Strict item relevance and follow-ups (2026-12-04; docs/DECISIONS.md "Strict item relevance"). Offline: the
fixtures and stubs of test_search.py (a temp graph DB, no network, no model), plus one small area of its own.

  .venv/bin/python tests/atlas/test_item_relevance.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

I, R, S, O = T.I, T.R, T.S, T._ONT
NOW = "2026-11-17T17:00:00"          # a Tuesday, 5pm
NEB = (41.0000, -100.0000)           # an area of this file's own


def _dishes(text, brand=None):
    return [d for d, _ in O.dishes_in(text, brand=brand)]


def test_a_filled_slider_is_no_burger_and_a_bare_one_still_is():
    for t in ("$14 pulled pork sliders", "short rib sliders", "birria sliders $10", "meatball sliders", "crab cake sliders"):
        got = _dishes(t)
        assert got[0] == "slider sandwich" and "slider" not in got and "burger" not in got, (t, got)
        assert O.distance("burger", got[0]) is None and O.distance("sandwich", got[0]) == 1, t
    assert _dishes("fried chicken sliders")[0] == "chicken slider" and O.distance("chicken", "chicken slider") == 1
    for t in ("$3 sliders", "beef sliders (2)", "wagyu sliders"):
        assert _dishes(t) == ["slider"] and O.distance("burger", "slider") == 1, t
    assert "slider" in _dishes("steak burger sliders") and "cheeseburger" in _dishes("cheeseburger sliders")
    assert O.dish_problems() == []


def test_a_cheeseburger_ask_takes_a_plain_burger_and_never_a_slider():
    reach = O.parent_reach("cheeseburger")
    assert "burger" in reach and "whopper" in reach and "dave's single" in reach
    assert not reach & {"slider", "veggie burger", "patty melt", "slider sandwich", "cheeseburger"}
    assert O.parent_reach("burger") == frozenset()
    d = lambda title, items=(): {"deal_id": title, "title": title, "items": [{"name": n} for n in items]}  # noqa: E731
    assert R.dish_fit(d("$12 oysters, $14 pulled pork sliders"), "cheeseburger") is None
    assert R.dish_fit(d("Happy hour: half off drinks and $3 sliders"), "cheeseburger") is None
    assert R.dish_fit(d("$22 veggie burger"), "cheeseburger") is None
    assert R.dish_fit(d("Happy hour: half off drinks and $3 sliders"), "burger")[1:] == ("slider", 1)
    assert R.dish_fit(d("$14 pulled pork sliders"), "burger") is None
    assert R.dish_fit(d("$11 burger and fries"), "cheeseburger")[1:] == ("burger", -1)
    assert R.dish_fit(d("Cheeseburger and a pint $15"), "cheeseburger")[1:] == ("cheeseburger", 0)
    # (review of #107) an IPA ask takes IPAs only: a Bud Light deal led it as "beer (asked for IPA)"
    assert R.dish_fit(d("$5 drafts"), "ipa") is None and R.dish_fit(d("$6 hazy IPAs"), "ipa")[1:] == ("ipa", 0)
    assert I.parse("IPA deals", datetime(2026, 11, 17, 17))["items"] == ["ipa"]
    assert I.parse("it's hazy out, any soup", datetime(2026, 11, 17, 17))["items"] == ["soup"]
    # (review of #107) "sliders" reaches every slider; a filled one is still no burger, and keeps its filling's link
    assert R.dish_fit(d("$14 pulled pork sliders"), "slider")[1:] == ("slider sandwich", 0)
    assert _dishes("crab cake sliders") == ["slider sandwich", "crab cake"]
    assert _dishes("wings, catfish or sliders with fries")[:3] == ["wing", "catfish", "slider"]
    # asked words that used to be synonyms of a broader dish are dishes of their own
    for t, want in (("$10 espresso martini", "espresso martini"), ("hard cider $6", "cider"), ("$5 spiked seltzers", "hard seltzer")):
        assert _dishes(t) == [want], (t, _dishes(t))
    assert R.dish_fit(d("$8 limoncello spritz"), "espresso martini") is None and R.dish_fit(d("$5 beer cans"), "cider") is None
    # (round 2) a seltzer by its name is its own dish under hard seltzer
    assert _dishes("$5 white claws") == ["white claw"] and R.dish_fit(d("$5 white claws"), "hard seltzer")[1:] == ("white claw", 1)


def test_words_that_only_look_like_the_dish():
    assert _dishes("black truffle beef slices") == [] and _dishes("2 cheese slices $5") == ["pizza"]
    # a bar's "adult happy meal" answers a "happy meal" ask, but is no chain bundle that holds a cheeseburger
    bar = {"deal_id": "hm", "title": "$24 adult happy meal: fish tacos, fries, mini cocktail"}
    assert R.dish_fit(bar, "happy meal")[1:] == ("happy meal", 0) and R.dish_fit(bar, "cheeseburger") is None
    mcd = {"deal_id": "hm2", "title": "$3 Happy Meal", "brand_key": "mcdonalds"}
    assert R.dish_fit(mcd, "cheeseburger")[1:] == ("happy meal", -2)
    assert _dishes("slices of brisket") == ["brisket"] and "pizza" not in _dishes("prime rib slices")


def test_follow_up_readings():
    now = datetime(2026, 11, 17, 17)
    f = lambda q, c: I.follow_up(q, c, now)  # noqa: E731
    text, info = f("what about drinks", "cheeseburger thursday 5pm")
    assert (text, info["follow_up"], info["carried"]) == ("drinks", "new", ["when"]), (text, info)
    text, info = f("how about beer instead?", "wings")
    assert (text, info["follow_up"], info["carried"]) == ("beer", "new", []), (text, info)
    text, info = f("and dessert?", "pizza in Little Italy")
    assert text == "dessert" and info["carried"] == ["place"], (text, info)      # (search appends the place)
    text, info = f("anything else?", "sushi")
    assert (text, info["follow_up"]) == ("no sushi", "else"), (text, info)
    assert I.parse(text, now)["exclude"] == {"items": ["sushi"]}
    text, info = f("under $8", "tacos")
    assert (text, info["follow_up"]) == ("tacos under $8", "refine"), (text, info)
    assert f("", "tacos") is None and f("tacos", "") is None and f("tacos", None) is None
    # (review of #107) a condition is not a new thing; more of the same is not "else"; a past moment is not carried
    for q, c, want in (("for delivery", "pizza", "pizza for delivery"), ("with fries", "cheeseburger", "cheeseburger with fries"),
                       ("is there a vegan one", "burger", "burger a vegan one"), ("on friday", "wings thursday 5pm", "wings thursday 5pm on friday")):
        text, info = f(q, c)
        assert (text, info["follow_up"]) == (want, "refine"), (q, text, info["follow_up"])
    for q in ("more", "show me more", "next", "any other taco deals", "other taco places"):
        text, info = f(q, "tacos")
        assert (text, info["follow_up"]) == ("tacos", "more") and "next" in info["note"], (q, text, info)
    assert f("what about brunch", "tacos tonight")[1]["carried"] == [], "a meal named in q is its own moment"
    assert f("what about drinks", "cheeseburger last night")[1]["carried"] == [], "yesterday is not carried"
    assert f("anything else?", "happy hour")[1].get("note"), "nothing to rule out is said"


# ---- one small area: a cheeseburger, a plain burger, sliders of both kinds, and another deal at the burger place
v = T.venue(NEB, 100, 0, "Patty Pub", website="https://pattypub.example")
ID_CB = T.deal(v, "$9 cheeseburger and fries", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00",
               deal_type="price_point", items=[{"name": "cheeseburger and fries", "price": 9}])
v = T.venue(NEB, -150, 100, "Corner Tap", website="https://cornertap.example")
ID_B = T.deal(v, "$8 burger and a beer", dayparts=("dinner",), cats=("food", "drinks"), start="11:00", end="22:00",
              deal_type="price_point", items=[{"name": "burger and a beer", "price": 8}])
v = T.venue(NEB, 200, -200, "Summit Bar", website="https://summitbar.example")
ID_PORK = T.deal(v, "$12 half-dozen oysters, $12 hummus platter, $14 pulled pork sliders", cats=("food",), start="11:00",
                 end="22:00", items=[{"name": "half-dozen oysters", "price": 12}, {"name": "hummus platter", "price": 12},
                                     {"name": "pulled pork sliders", "price": 14}])
v = T.venue(NEB, -250, -250, "Dog Hair", website="https://doghair.example")
ID_SL = T.deal(v, "Happy hour: half off drinks and $3 sliders", cats=("drinks", "food"), start="11:00", end="22:00",
               items=[{"name": "all drinks"}, {"name": "slider", "price": 3}])
v = T.venue(NEB, 300, 300, "Le Burger", cuisine="burger", amenity="restaurant", website="https://leburger.example")
ID_LUNCH = T.deal(v, "Lunch special: soup, salad and a main for $19.95", dayparts=("lunch", "dinner"), cats=("food",),
                  start="11:00", end="22:00", deal_type="bundle", items=[{"name": "lunch special", "price": 19.95}])
v = T.venue(NEB, -350, 350, "Drafts & Co", website="https://drafts.example")
ID_BEER = T.deal(v, "$5 drafts and $6 wells", start="11:00", end="22:00")
T.con.commit()


def _ask(q, **kw):
    return S.search(*NEB, when=NOW, intent=q, radius_m=1600, limit=25, **kw)


def _ids(r, k="deals"):
    return [x["id"] for x in r.get(k) or []]


def test_a_cheeseburger_ask_returns_cheeseburgers_then_labelled_burgers_and_nothing_else():
    r = _ask("cheeseburger")
    ids = _ids(r)
    assert ids[:2] == [ID_CB, ID_B], (ids, r["say"])
    assert set(ids) == {ID_CB, ID_B}, ("no slider, no pulled pork, no lunch special in deals", ids)
    assert r["deals"][1].get("matched_dish") == "burger (asked for cheeseburger)", r["deals"][1]
    other = r.get("nearby_other") or []
    assert _ids(r, "nearby_other") == [ID_LUNCH] and other[0]["label"].startswith("does not name cheeseburger: "), other
    assert "group" not in other[0] and not any(g["group"] == "venue_match" for g in r.get("groups") or []), r.get("groups")
    assert ID_PORK not in _ids(r, "also") + _ids(r, "alternatives"), "pulled pork sliders are no burger either"
    for x in r.get("also") or []:
        assert x.get("note"), ("every `also` row of an item ask says what it is", x)
    assert ID_LUNCH not in (r.get("next") or {}).get("exclude", []) and ID_LUNCH[:8] not in (r.get("next") or {}).get("exclude", [])


def test_a_burger_ask_takes_the_bare_slider_and_a_cuisine_ask_keeps_venue_rows():
    ids = _ids(_ask("burgers"))
    assert {ID_CB, ID_B, ID_SL} <= set(ids) and ID_PORK not in ids and ID_LUNCH not in ids, ids
    assert ID_PORK in _ids(_ask("pulled pork sliders")), "the filled slider answers its own ask"


def test_a_follow_up_changes_the_thing_and_keeps_the_moment():
    r = _ask("what about drinks", context="cheeseburger")
    c = r["understood"]["context"]
    assert (c["follow_up"], c["from"], c["read_as"]) == ("new", "cheeseburger", "drinks"), c
    assert ID_BEER in _ids(r) and ID_CB not in _ids(r), _ids(r)
    assert r["understood"]["facets"] == {"category": ["drinks"]}, r["understood"]
    r = S.search(*NEB, intent="how about beer", context="cheeseburger thursday 5pm", radius_m=1600, _now=NOW)
    assert r["location"]["local_time"].startswith("2026-11-19T17:00"), r["location"]
    assert r["understood"]["context"]["carried"] == ["when"] and r["understood"]["facets"] == {"item": ["beer"]}
    # (review of #107) when= sent outright wins over the previous words; "now" and a day that is today mean now;
    # a day alone keeps the previous hour
    r = S.search(*NEB, intent="how about beer", context="cheeseburger thursday 5pm", radius_m=1600, _now=NOW,
                 when="2026-11-20T20:00")
    assert r["location"]["local_time"].startswith("2026-11-20T20:00") and "carried" not in r["understood"]["context"], r["location"]
    for q in ("how about now", "on tuesday"):
        r = S.search(*NEB, intent=q, context="cheeseburger thursday 5pm", radius_m=1600, _now=NOW)
        assert r["location"]["local_time"].startswith("2026-11-17T17:00"), (q, r["location"])
    r = S.search(*NEB, intent="actually make it saturday", context="cheeseburger friday 8pm", radius_m=1600, _now=NOW)
    assert r["location"]["local_time"].startswith("2026-11-21T20:00"), r["location"]
    r = _ask("anything else?", context="cheeseburger")
    assert r["understood"]["context"]["follow_up"] == "else" and r["understood"]["negations"] == {"item": ["cheeseburger"]}
    assert ID_CB not in _ids(r) and _ids(r), ("the previous thing is ruled out; something else answers", _ids(r))
    assert ID_B in _ids(_ask("anything else?", context="oysters")), "a burger answers 'anything else' after oysters"
    assert ID_PORK not in _ids(_ask("anything else?", context="oysters")) , "no row on the previous item at all"
    r = _ask("under $8.50", context="cheeseburger")
    assert r["understood"]["context"]["follow_up"] == "refine" and r["understood"]["max_price"] == 8.5
    assert _ids(r) == [ID_B], _ids(r)
    plain = _ask("what about drinks")
    assert "context" not in plain["understood"], "no context, no follow-up reading"
    for bad in (123, "x" * 301):
        try:
            _ask("drinks", context=bad)
        except S.BadRequest:
            continue
        raise AssertionError(f"context={bad!r} should be a BadRequest")


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {n}: {e!r}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
