#!/usr/bin/env python3
"""Relevance, round 2 (2026-12-04; docs/DECISIONS.md "Relevance, round 2"): what the review of #107 left open. A
diet word or a filling said with a dish, a venue or chain ruled out by name, words that were only synonyms inside a
broader dish (now dishes of their own), the follow-ups "cheaper" and "besides X", and `next` on a page that holds a
rolling-entry deal. Offline: the fixtures and stubs of test_search.py, plus one small area of its own.

  .venv/bin/python tests/atlas/test_relevance_round2.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

I, R, S, O = T.I, T.R, T.S, T._ONT
NOW = "2026-11-17T17:00:00"          # a Tuesday, 5pm
KS = (38.5000, -98.5000)             # an area of this file's own
AT = datetime(2026, 11, 17, 17)


def _dishes(text, brand=None):
    return [d for d, _ in O.dishes_in(text, brand=brand)]


def test_words_that_were_synonyms_of_a_broader_dish_are_dishes():
    d = lambda title: {"deal_id": title, "title": title}  # noqa: E731
    for text, want, parent in (("$7 Guinness", "guinness", "beer"), ("$5 lagers", "lager", "beer"), ("$4 drafts", "draft beer", "beer"),
                               ("$6 Modelo", "modelo", "beer"), ("matcha latte $5", "matcha", "tea"), ("$10 old fashioneds", "old fashioned", "cocktail"),
                               ("aperol spritz $9", "spritz", "cocktail"), ("$8 prosecco", "prosecco", "wine"), ("house red $7", "red wine", "wine"),
                               ("$6 mozzarella sticks", "mozzarella sticks", "appetizer"), ("salmon $18", "salmon", "fish"),
                               ("$6 gyoza", "gyoza", "dumpling"), ("$12 spaghetti", "spaghetti", "pasta"), ("$9 mezcal", "mezcal", "spirit"),
                               ("smash burger $10", "smash burger", "burger"), ("$5 guac", "guacamole", "appetizer")):
        assert _dishes(text) == [want], (text, _dishes(text))
        assert O.distance(parent, want) is not None, (parent, want)
        assert R.dish_fit(d(text), parent) is not None, ("the broader ask still takes it", text, parent)
    # the narrow ask takes only the narrow thing
    assert R.dish_fit(d("$5 Bud Light drafts"), "guinness") is None and R.dish_fit(d("$7 Guinness"), "guinness")[1:] == ("guinness", 0)
    assert R.dish_fit(d("$8 well drinks and green tea shots"), "matcha") is None and _dishes("green tea shots") == ["shot"]
    assert R.dish_fit(d("$9 hummus plate"), "mozzarella sticks") is None
    assert R.dish_fit(d("$9 mezcal"), "tequila") is not None and R.dish_fit(d("$9 tequila"), "mezcal") is None
    assert I.parse("guinness", AT)["items"] == ["guinness"] and I.parse("matcha latte", AT)["items"] == ["matcha"]
    assert _dishes("draft cocktails $9") == ["cocktail"] and _dishes("pint of ice cream") == ["ice cream"]
    # (review of #114) a pour named with a beer is that beer's ask, not also every draft
    assert I.parse("discounted draft IPA", AT)["items"] == ["ipa"] and I.parse("guinness on draft", AT)["items"] == ["guinness"]
    assert I.parse("draft beer", AT)["items"] == ["draft beer"] and set(I.parse("wings and drafts", AT)["items"]) == {"wing", "draft beer"}
    assert _dishes("general tso's chicken") == ["general tso's chicken"] and R.dish_fit(d("orange chicken $9"), "general tso's chicken") is None
    # a smash burger is a burger one orders with cheese: a cheeseburger ask still takes it, labelled; never a slider
    assert R.dish_fit(d("smash burger and fries $12"), "cheeseburger")[1:] == ("smash burger", -1)
    # (review of #114) the new dishes are never what a typo is corrected to: "chain" was chai, "larger" lager
    assert I.parse("carona", AT)["items"] == [] and not {"miller", "chai", "lager", "prime", "matcha", "stout"} & I._fuzzy_vocab()
    for q in ("sushi not at a chain", "larger portions of pasta", "best price tacos", "watch the match with wings", "salon lunch"):
        p = I.parse(q, AT)
        assert not {"chai", "lager", "prime rib", "matcha", "salmon"} & set(p["items"]) and not p["read_as"], (q, p["items"], p["read_as"])
    assert I.parse("guiness", AT)["items"] == ["guinness"] and I.parse("proseco", AT)["items"] == ["prosecco"]
    # (review of #114) words that only look like the new dishes
    assert "rose wine" not in _dishes("Four Roses manhattan $12") and _dishes("Four Roses $9") == ["bourbon"]
    assert _dishes("Cape Cod chips") == ["chips"] and "stella" not in _dishes("stella rosa $9")
    assert "rose wine" not in _dishes("rose & elderflower cocktail") and _dishes("rosé all day $8") == ["rose wine"]
    assert O.dish_problems() == []


def test_a_pitcher_is_its_own_dish_and_keeps_what_is_in_it():
    assert _dishes("pitcher of margaritas $25") == ["pitcher", "margarita"]
    assert _dishes("domestic pitchers $12") == ["pitcher", "beer"] and _dishes("$20 pitchers") == ["pitcher", "beer"]
    assert I.parse("pitcher", AT)["items"] == ["pitcher"], "a bare pitcher ask is not also a beer ask"
    # (review of #114) a pitcher of something else is no beer, in a deal's words or in an ask
    assert _dishes("margarita pitchers $20") == ["pitcher", "margarita"] and _dishes("sangria pitchers") == ["pitcher", "sangria"]
    assert set(I.parse("margarita pitchers", AT)["items"]) == {"pitcher", "margarita"}
    assert set(I.parse("pitchers of margaritas", AT)["items"]) == {"pitcher", "margarita"}
    d = {"deal_id": "p", "title": "$5 drafts, $25 pitcher of margaritas"}
    assert R.dish_fit(d, "pitcher") and R.dish_fit(d, "margarita") and R.dish_fit(d, "beer")
    assert R.dish_fit({"deal_id": "q", "title": "$5 drafts and wells"}, "pitcher") is None
    # the read path sees the dish inside the span, as the links do
    assert I.pattern_for("margarita").search("pitcher of margaritas $25") is not None


def test_diet_words_and_fillings_are_read_about_the_dish():
    p = I.parse("vegan burger", AT)
    assert p["items"] == ["burger"] and p["cuisines"] == ["vegan"] and p["item_words"]["burger"] == "vegan burger"
    p = I.parse("vegetarian tacos", AT)
    assert p["items"] == ["taco"] and p["item_words"]["taco"] == "vegetarian taco"
    assert I.parse("pulled pork sliders", AT)["fillings"] == {"slider sandwich": "pulled pork"}
    assert I.parse("sliders", AT)["fillings"] == {} and I.parse("tacos", AT)["fillings"] == {}
    assert O.diet_says("vegan", "vegan burger") == "yes" and O.diet_says("vegan", "veggie burger") == "near"
    assert O.diet_says("vegan", "mcdouble") is None and O.diet_says("vegan", "burger", {"plant-based burger"}) == "yes"
    assert O.diet_says("vegetarian", "beef, chicken or veggie taco") == "yes" and O.diet_says("halal", "chicken over rice") is None

    def md(q, title, items=(), venue=None):
        deal = {"deal_id": title, "title": title, "items": [{"name": n, "price": 5} for n in items], "venue": venue or {"name": "Bar"}}
        return R.match_detail(deal, I.parse(q, AT))
    m = md("vegetarian tacos", "Taco Tuesday: $3 tacos", ["carne asada tacos", "cauliflower tacos"])
    assert m["matched"] and not m.get("narrow"), m
    m = md("vegetarian tacos", "Taco Tuesday: $3 tacos", ["carne asada tacos", "fish tacos"])
    assert not m["matched"] and m["narrow"] and m["note"] == "a taco deal, not said to be vegetarian", m
    m = md("gluten free pizza", "2 large cheese pizzas for $30")
    assert not m["matched"] and m["note"] == "a pizza deal, not said to be gluten free", m
    assert md("gluten free pizza", "$16 gluten free cheese pie")["matched"]
    assert md("halal chicken", "$8 grilled chicken plate", venue={"name": "The Halal Guys"})["matched"], "the venue says it"
    assert md("vegan tacos", "$4 tacos", venue={"name": "Taco Spot", "cuisine": "vegan;mexican"})["matched"], "the map says it"
    # (review of #114) a diet after another cuisine is an options tag, not the kind of place
    for cui in ("burger;vegan;vegetarian", "pizza;sandwich;halal;vegan", "mexican;vegan"):
        assert not md("vegan burger", "$17 lunch tray: burger, side and cookie", venue={"name": "Burgers & Beer", "cuisine": cui})["matched"], cui
    assert not md("gluten free pizza", "second deep dish 50% off", ["deep dish pizza"], venue={"name": "Uno", "cuisine": "pizza;gluten_free"})["matched"]
    # (review of #114) a diet word elsewhere in the title says nothing about the asked dish; a heading does
    assert not md("vegetarian pizza", "$12 falafel, vegetable, chicken or merguez platter, or pizza")["matched"]
    assert md("vegan burger", "Vegan Mondays: $10 burgers and $5 fries")["matched"]
    assert md("vegetarian tacos", "$4 veggie tacos and $5 margaritas")["matched"]
    p = I.parse("gf pizza", AT)
    assert p["items"] == ["pizza"] and p["cuisines"] == ["gluten free"], p
    assert I.parse("pizza for me and my gf", AT)["cuisines"] == [], "a girlfriend is no diet"
    m = md("vegan burger", "Happy hour bites $12", ["mini special blend burger", "mini beyond burger"])
    assert m["matched"] and m["item"]["name"] == "mini beyond burger", m
    # nearly said: an answer, labelled as what it is
    m = md("vegan burger", "$15 veggie burger and fries")
    assert m["matched"] and m["dish"]["distance"] == -1 and m["dish"]["label"] == "veggie burger and fries", m
    assert not md("vegan burger", "$6 McDouble meal")["matched"]
    # a filling
    m = md("pulled pork sliders", "$12 oysters, $14 pulled pork sliders")
    assert m["matched"], m
    m = md("pulled pork sliders", "Tuesday: $10 short rib sliders")
    assert not m["matched"] and m["note"] == "a slider deal, not pulled pork", m
    assert md("chicken sliders", "$9 buffalo chicken sliders")["matched"]
    # a kind of the dish ruled out: a row whose only taco is that kind is no answer; one that has another stays
    assert not md("tacos but not fish", "Happy hour: $6 drafts, half-off oysters", ["a la carte fish taco"])["matched"]
    assert not md("tacos but not fish", "$3 fish tacos on Tuesdays")["matched"]
    assert md("tacos but not fish", "Taco Tuesday: $3 tacos", ["carne asada tacos", "fish tacos"])["matched"]
    assert md("tacos but not fish", "$5 tacos and fish and chips")["matched"]
    # no diet word, no filling: nothing changes
    assert md("tacos", "Taco Tuesday: $3 tacos", ["carne asada tacos"])["matched"]


def test_follow_up_cheaper_and_besides():
    f = lambda q, c: I.follow_up(q, c, AT)  # noqa: E731
    for q in ("cheaper", "anything cheaper?", "something cheaper", "any cheaper ones", "less expensive", "what about something cheaper"):
        text, info = f(q, "tacos")
        assert (text, info["follow_up"]) == ("tacos", "cheaper"), (q, text, info["follow_up"])
    text, info = f("cheaper than $8", "tacos")
    assert info["follow_up"] == "refine" and I.parse(text, AT)["max_price"] == 8.0, (text, info)
    text, info = f("besides pizza", "lunch deals")
    assert (text, info["follow_up"]) == ("lunch deals besides pizza", "refine"), (text, info)
    p = I.parse(text, AT)
    assert p["exclude"] == {"items": ["pizza"]} and p["meal"] == "lunch", p
    for q in ("anything besides pizza", "besides pizza", "not pizza", "anything but pizza"):
        text, info = f(q, "pizza")
        assert (text, info["follow_up"]) == ("no pizza", "else"), (q, text, info)
    text, info = f("no mexican", "cheap dinner")
    assert info["follow_up"] == "refine" and I.parse(text, AT)["exclude"] == {"cuisines": ["mexican"]}, (text, info)
    # the readings of round 1 stand
    assert f("what about drinks", "cheeseburger")[1]["follow_up"] == "new"
    assert f("anything else?", "sushi")[0] == "no sushi" and f("under $8", "tacos")[1]["follow_up"] == "refine"
    assert I.parse("burgers besides sliders", AT)["exclude"] == {"items": ["slider"]}


def test_venue_negation_reads_names_not_words():
    V = [{"venue_id": "a", "name": "McDonald's", "brand_key": "mcdonalds"}, {"venue_id": "b", "name": "Dunkin'", "brand_key": "dunkin"},
         {"venue_id": "c", "name": "Next"}, {"venue_id": "d", "name": "Rice"}, {"venue_id": "e", "name": "Starbucks", "brand_key": "starbucks"}]
    N = {"mcdonalds": "McDonald's", "dunkin": "Dunkin'", "starbucks": "Starbucks"}

    def peel(q):
        out = []
        while True:
            got = S.venue_negation(q, V, N)
            if not got:
                return q, out
            q = got[0]
            out.append(got[1]["name"])
    assert peel("coffee not Starbucks or Dunkin") == ("coffee", ["Starbucks", "Dunkin'"])
    assert peel("coffee not starbucks, dunkin, or mcdonalds") == ("coffee", ["Starbucks", "Dunkin'", "McDonald's"])
    assert peel("not Starbucks or Dunkin")[0] == ""
    assert peel("burgers that aren't mcdonalds") == ("burgers", ["McDonald's"])
    # a dish after "and" is still asked for; an everyday word that is a venue's whole name is the word
    assert peel("coffee not starbucks and donuts") == ("coffee and donuts", ["Starbucks"])
    for q in ("lunch not next week", "burrito no rice", "no pizza", "nothing fancy", "not too far", "not spicy"):
        assert peel(q) == (q, []), q
    assert peel("dessert not Next") == ("dessert", ["Next"]), "written as a name, it is the name"
    # a name written as a name that is no venue here: ruled out as a name, its dish words never read
    q, names = peel("wings not Joe's Crab Shack")
    assert (q, names) == ("wings", ["Joe's Crab Shack"]) and I.parse(q, AT)["items"] == ["wing"]


def test_a_negated_food_dish_rules_out_its_places_and_the_deals_that_lead_with_it():
    ex = {"items": ["pizza"]}
    d = lambda title, name="Bar", **kw: {"deal_id": title, "title": title, "venue": {"name": name}, **kw}  # noqa: E731
    assert R.excluded_by(d("Large 1-topping pizza, 8-pc wings and a 2-liter for $19.99", "Domino's Pizza"), ex), "a pizza place"
    assert R.excluded_by(d("Pizza night: $10 pies, $5 wings"), ex), "leads with it"
    assert not R.excluded_by(d("$5 wings, $8 burger, $9 flatbread"), ex)
    assert R.excluded_by(d("Taco Tuesday: street tacos, $5 margaritas"), {"items": ["taco"]})
    # drinks keep the old rule: a list that also has wine still answers "drinks but no beer"
    assert not R.excluded_by(d("$5 drafts, $6 house wine, $8 wells"), {"items": ["beer"]})


def test_rows_say_how_they_relate_to_the_asked_dish_from_the_ontology():
    r = _ask("cheeseburger")
    by = {x["id"]: x for x in r["deals"]}
    assert by[ID_B]["match"] == {"relation": "exact", "asked": "cheeseburger", "dish": "cheeseburger", "label": "cheeseburger"}, by[ID_B]["match"]
    assert by[ID_MCD]["match"]["relation"] == "narrower" and by[ID_MCD]["match"]["dish"] == "mcdouble" and by[ID_MCD]["match"]["link"] == "broader"
    assert r["understood"]["broader"] == [{"dish": "burger", "label": "burger", "of": "cheeseburger", "link": "broader",
                                           "rows": "labelled (match.relation broader), ranked after the exact ones"}], r["understood"]
    assert "broader" not in _ask("burger")["understood"] and "match" not in (_ask("happy hour")["deals"] or [{}])[0]
    d = lambda title: {"deal_id": title, "title": title, "venue": {"name": "Bar"}}  # noqa: E731
    it = I.parse("cheeseburger", AT)
    for title, rel, dish in (("$11 burger and fries", "broader", "burger"), ("smash burger and fries $12", "broader", "smash burger"),
                             ("Cheeseburger and a pint $15", "exact", "cheeseburger")):
        m = S._match_info(R.match_detail(d(title), it).get("rel"))
        assert (m["relation"], m["dish"]) == (rel, dish), (title, m)
    m = S._match_info(R.match_detail(d("$15 veggie burger and fries"), I.parse("vegan burger", AT)).get("rel"))
    assert m["relation"] == "near" and m["diet"] == "vegan", m
    assert R.match_detail(d("$6 McDouble meal"), I.parse("vegan burger", AT)).get("rel") is None
    # every relation is one of the ontology's own link types (docs/ONTOLOGY.md: broader, contains)
    assert S._match_info({"asked": "burger", "linked": "biggie bag", "distance": -2})["link"] == "contains"


def test_exclude_takes_every_id_an_answer_can_hold():
    assert S.clean_exclude("d53b5567,r1441ae9,nm0a1b2c") == ["d53b5567", "r1441ae9", "nm0a1b2c"]
    assert S.clean_exclude(["r1441ae915c4a7ed", "D53B55672D8CA755"]) == ["r1441ae915c4a7ed", "d53b55672d8ca755"]
    for bad in ("r123", "x1441ae9", "rzzzzzzz", "nm12", "1; drop table"):
        try:
            S.clean_exclude(bad)
        except S.BadRequest:
            continue
        raise AssertionError(f"{bad!r} was accepted")


# ---- one small area: a burger chain and two local burgers, a vegan one, sliders of two fillings, a rolling-entry row
v = T.venue(KS, 80, 0, "McDonald's", brand="mcdonalds", amenity="fast_food", cuisine="burger", website="https://mcd.example")
ID_MCD = T.deal(v, "$3 McDouble", dayparts=("lunch", "dinner"), cats=("food",), start="10:00", end="23:00", deal_type="price_point",
                items=[{"name": "McDouble", "price": 3}])
v = T.venue(KS, -120, 90, "Corner Tap", website="https://cornertap2.example")
ID_B = T.deal(v, "$8 cheeseburger and a beer", dayparts=("dinner",), cats=("food", "drinks"), start="11:00", end="22:00",
              deal_type="price_point", items=[{"name": "cheeseburger and a beer", "price": 8}])
v = T.venue(KS, 180, -160, "Green Room", website="https://greenroom.example")
ID_VEG = T.deal(v, "$11 vegan burger and fries", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00",
                deal_type="price_point", items=[{"name": "vegan burger and fries", "price": 11}])
v = T.venue(KS, -220, -230, "Summit Bar", website="https://summit2.example")
ID_PORK = T.deal(v, "$12 hummus platter, $14 pulled pork sliders", cats=("food",), start="11:00", end="22:00",
                 items=[{"name": "hummus platter", "price": 12}, {"name": "pulled pork sliders", "price": 14}])
v = T.venue(KS, 260, 280, "Jackdaw", website="https://jackdaw.example")
ID_RIB = T.deal(v, "$10 short rib sliders", cats=("food",), start="11:00", end="22:00", items=[{"name": "short rib sliders", "price": 10}])
v = T.venue(KS, -300, 320, "Old Harp", website="https://oldharp.example")
ID_GUIN = T.deal(v, "$6 Guinness pints", start="11:00", end="22:00", items=[{"name": "Guinness pint", "price": 6}])
v = T.venue(KS, 340, -60, "Drafts & Co", website="https://drafts2.example")
ID_BEER = T.deal(v, "$4 Bud Light drafts", start="11:00", end="22:00", items=[{"name": "Bud Light draft", "price": 4}])
v = T.venue(KS, -60, -380, "Patty Shack", website="https://pattyshack.example")
ID_CHEAP = T.deal(v, "$5 cheeseburger", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00", deal_type="price_point",
                  items=[{"name": "cheeseburger", "price": 5}])
T.con.commit()


def _ask(q, **kw):
    return S.search(*KS, when=NOW, intent=q, radius_m=1600, limit=25, **kw)


def _ids(r, k="deals"):
    return [x["id"] for x in r.get(k) or []]


def test_a_chain_ruled_out_by_name_is_not_in_the_answer():
    assert ID_MCD in _ids(_ask("cheeseburger")), "the control: it is there when not ruled out"
    for q in ("cheeseburger not mcdonalds", "cheeseburger but not at McDonald's", "cheeseburgers, no mcdonald's", "cheeseburger except mcdonalds"):
        r = _ask(q)
        every = [x for k in ("deals", "also", "alternatives", "nearby_other", "chains") for x in r.get(k) or []]
        assert every and not [x for x in every if x["venue"]["name"] == "McDonald's"], (q, [(x["venue"]["name"], x["title"]) for x in every])
        assert ID_B in _ids(r) and r["understood"]["facets"]["item"] == ["cheeseburger"], (q, r["understood"])
        assert r["understood"]["negations"]["venue"] == ["McDonald's"] and "Leaving out McDonald's" in r["hint"], (q, r.get("hint"))
        assert not r["understood"].get("unread"), (q, r["understood"])
    # (review of #114) "not X or Y": both are ruled out; the second was read as the venue ASKED for
    for q in ("cheeseburger not Corner Tap or McDonald's", "cheeseburger excluding McDonald's and Corner Tap", "cheeseburger, no mcdonalds, corner tap"):
        r = _ask(q)
        every = [x for k in ("deals", "also", "alternatives", "nearby_other", "chains") for x in r.get(k) or []]
        assert not [x for x in every if x["venue"]["name"] in ("McDonald's", "Corner Tap")], (q, [(x["venue"]["name"]) for x in every])
        assert ID_CHEAP in _ids(r) and not r["understood"].get("venue") and sorted(r["understood"]["negations"]["venue"]) == ["Corner Tap", "McDonald's"], (q, r["understood"])
    r = _ask("not McDonald's or Corner Tap", context="cheeseburger")
    assert ID_CHEAP in _ids(r) and not {ID_MCD, ID_B} & set(_ids(r)) and not r["understood"].get("venue"), r["understood"]
    r = _ask("cheeseburger not mcdonalds and fries")
    assert set(r["understood"]["facets"]["item"]) == {"cheeseburger", "fries"}, ("a dish after 'and' is still asked for", r["understood"])
    # as a follow-up, alone: the previous ask minus the place (never "not taco": the words are a name first)
    r = _ask("not mcdonalds", context="cheeseburger")
    assert ID_MCD not in _ids(r) and ID_B in _ids(r) and r["understood"]["context"]["follow_up"] == "refine", r["understood"]
    # a dish word is the dish, and a name that is no venue here changes nothing
    r = _ask("burgers no sliders")
    assert r["understood"]["negations"] == {"item": ["slider"]}, r["understood"]
    assert ID_MCD in _ids(_ask("cheeseburger not zzyzx"))


def test_a_diet_word_or_a_filling_on_an_item_ask_filters_the_rows():
    r = _ask("vegan burger")
    assert _ids(r) == [ID_VEG], ([(x["venue"]["name"], x["title"]) for x in r["deals"]], r["say"])
    side = [x for k in ("also", "alternatives", "nearby_other") for x in r.get(k) or []]
    assert all(x.get("label") or x.get("note") for x in side), side
    r = _ask("pulled pork sliders")
    assert _ids(r) == [ID_PORK], ([(x["venue"]["name"], x["title"]) for x in r["deals"]], r["say"])
    rib = [x for k in ("also", "alternatives") for x in r.get(k) or [] if x["id"] == ID_RIB]
    assert not rib or "not pulled pork" in (rib[0].get("label") or rib[0].get("note") or ""), rib
    assert set(_ids(_ask("sliders"))) >= {ID_PORK, ID_RIB}, "the plain ask still reaches every filling"


def test_a_narrow_drink_ask_returns_only_it_and_offers_the_broader_one_labelled():
    r = _ask("guinness")
    assert _ids(r) == [ID_GUIN], ([(x["venue"]["name"], x["title"]) for x in r["deals"]], r["say"])
    beer = [x for x in r.get("also") or [] if x["id"] == ID_BEER]
    assert not beer or (beer[0].get("label") or beer[0].get("note")), beer
    assert set(_ids(_ask("beer"))) >= {ID_GUIN, ID_BEER}


def test_cheaper_is_cheaper_than_the_first_answer():
    first = _ask("cheeseburger")
    lead = S.lead_price(first["deals"][0], I.parse("cheeseburger", AT))
    assert lead is not None, first["deals"][0]
    r = _ask("cheaper", context="cheeseburger")
    c = r["understood"]["context"]
    assert c["follow_up"] == "cheaper" and r["understood"]["max_price"] == lead and f"under ${lead:g}" in c["note"], r["understood"]
    assert r["deals"], r["say"]
    for x in r["deals"]:
        p = S.lead_price(x, I.parse("cheeseburger", AT))
        assert p is not None and p < lead, (x["title"], p, lead)
    assert first["deals"][0]["id"] not in _ids(r)
    # (review of #114) no item in the previous ask: nothing is capped (it was capped at the cheapest line of the row)
    r = _ask("cheaper", context="happy hour")
    assert r["understood"]["context"]["follow_up"] == "cheaper" and r["understood"].get("max_price") is None, r["understood"]
    assert S.lead_price({"title": "Happy hour", "items": [{"name": "oysters", "price": 2}]}, I.parse("happy hour", AT)) is None
    assert not r.get("next") or r["next"].get("context") == "cheeseburger"


def test_next_follows_a_page_that_holds_a_rolling_entry_row():
    r = _ask("cheeseburger")
    ex = [x["id"][:8] for x in r["deals"]] + ["r1441ae9"]           # (a rolling-entry id among the ids already shown)
    r2 = S.search(*KS, when=NOW, intent="cheeseburger", radius_m=1600, limit=25, exclude=ex)
    assert not set(_ids(r2)) & set(_ids(r)), (_ids(r2), _ids(r))


def test_the_consumer_page_shows_nearby_other_under_its_own_heading():
    from dealfinder.atlas import webapp
    html = webapp.page_html()
    js = (Path(webapp.__file__).parent / "static" / "app.js").read_text()
    assert 'id="other-head"' in html and 'id="other"' in html and "Other deals at places that serve it" in html
    assert "res.nearby_other" in js and "els.other.appendChild" in js and "ids(res.nearby_other)" in js
    # never among the results: the list is its own element, after the alternatives
    assert html.index('id="results"') < html.index('id="alts"') < html.index('id="other"')


def test_a_request_scores_a_row_once_and_never_takes_another_rows_score():
    memo: dict = {}
    it = I.parse("cheeseburger", AT)
    _v, deals = S.read_graph(*KS, 1600)
    ctx = {"now": datetime.fromisoformat(NOW).astimezone(), "intent": it, "row_memo": memo, "near_m": 1200}
    a = R.rank_find(deals, ctx)
    n = len(memo)
    b = R.rank_find(deals, {**ctx, "paging": True})
    assert n and len(memo) == n and [x["deal_id"] for x in a["deals"]] == [x["deal_id"] for x in b["deals"]]
    assert all(hit[0] is d for d in deals for hit in [memo.get((id(d), id(it)))] if hit), "the memo holds the row itself"
    other = I.parse("guinness", AT)
    c = R.rank_find(deals, {**ctx, "intent": other})
    assert [x["deal_id"] for x in c["deals"]] == [ID_GUIN], "another intent is scored on its own"


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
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
