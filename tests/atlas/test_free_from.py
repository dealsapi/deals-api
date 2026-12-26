"""Diet and allergy words of an ask (atlas/free_from.py): run with .venv/bin/python tests/atlas/test_free_from.py"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["DEALFINDER_ATLAS_DB"] = str(Path(tempfile.mkdtemp()) / "atlas.db")
from dealfinder.atlas import free_from as F, store  # noqa: E402

PHRASES = ("{} free lunch", "{}-free lunch", "lunch no {}", "lunch without {}", "{} allergy lunch", "allergic to {} lunch",
           "I have a {} allergy, lunch", "lunch free of {}", "alergic to {}, lunch", "severe allergies to: {}, lunch", "{}-safe lunch",
           "my son can't have {}, lunch", "lunch for someone who can't eat {}", "{} intolerance lunch", "w/o {} lunch")


def test_every_allergen_is_taken_out_of_the_words_in_every_phrasing():
    for a in F.ALLERGENS:
        for p in PHRASES:
            for w in (a, f"{a}s") if a.endswith(("nut", "egg")) else (a,):
                free, unread, rest = F.words(p.format(w))
                want = ([], "gluten free") if a == "gluten" else ([a], "")
                assert (free, (rest or "").replace(",", "").replace("lunch", "").strip()) == want and not unread, (p.format(w), free, rest)
    assert F.words("I'm allergic to nuts and dairy, tacos") == (["nut", "dairy"], [], "tacos")
    assert F.words("nut and egg free dessert under $9") == (["nut", "egg"], [], "dessert under $9")
    assert F.words("I am vegan, lunch") == ([], [], "vegan, lunch") and F.words("I'm a vegetarian") == ([], [], "vegetarian")
    assert F.words("halal-friendly lunch") == ([], [], "halal lunch") and F.words("coeliac friendly lunch") == ([], [], "gluten free lunch")
    assert F.words("dairyfree") == (["dairy"], [], None)


def test_an_allergy_to_any_food_is_read_and_one_we_do_not_know_is_kept_as_said():
    for q, want in (("allergic to shrimp dinner", (["shrimp"], [], "dinner")), ("shrimp allergy lunch", (["shrimp"], [], "lunch")),
                    ("allergic to shrimp, chilis", (["shrimp"], [], "chilis")), ("allergic to almonds", (["almond"], [], None)),
                    ("Wendy's allergic to cheese", (["cheese"], [], "Wendy's")), ("corn allergy tacos", (["corn"], [], "tacos")),
                    ("allergic to nuts, pizza", (["nut"], [], "pizza")), ("allergic to red dye lunch", ([], ["red dye"], "lunch")),
                    ("food allergies lunch", ([], ["allergies"], "lunch")), ("burger, allergy friendly", ([], ["allergies"], "burger")),
                    ("shellfish gives me hives, lunch", (["shellfish"], [], "lunch")), ("steer clear of shellfish", (["shellfish"], [], None)),
                    ("eggless pancakes", (["egg"], [], "pancakes")), ("diary free lunch", (["dairy"], [], "lunch")),
                    ("peanut anaphylaxis thai food", (["peanut"], [], "thai food")),
                    ("cows milk protein allergy, breakfast", (["dairy"], [], "breakfast")), ("no pork, lunch special", (["pork"], [], "lunch special")),
                    ("one kid is allergic to eggs, the other to nuts, brunch", (["egg", "nut"], [], "brunch")),
                    ("alpha gal so no red meat, dinner deals", (["red meat"], [], "dinner deals")),
                    ("no crab please im allergic", (["crab"], [], "please"))):
        assert F.words(q) == want, (q, F.words(q))


def test_other_asks_are_left_as_they_are():
    for q in ("fish tacos", "free fish tacos", "no egg rolls", "wheat beer", "buy one get one fish free", "Dairy Queen", "bogo fish free fries",
              "gluten free burger", "vegan pizza", "no vegan", "kids eat free", "without fish tacos", "", None, "no wait",
              "no cover", "without reservations", "free dessert", "no onions burger", "2 eggs free coffee", "allergic to crowds lunch",
              "sugar free drinks", "algerian food", "allergy season drinks", "can't eat after 9", "avoid crowds", "no butter chicken",
              "mac and cheese free with burger", "smoke free patio", "seafood", "pollen allergy patio lunch",
              "i'm intolerant of long waits, quick lunch", "spring allergies are killing me, patio lunch", "pork belly tacos"):
        assert F.words(q) == ([], [], q), (q, F.words(q))


def test_one_signal_rules_out_every_allergen_in_the_ask():
    """However the foods are joined, wherever they stand, and whatever says it: never searched for, never dropped."""
    signals = ("i'm allergic to {}, dinner", "{} allergy, dinner", "allergic too {}, dinner", "{} makes my throat close, dinner", "i swell up if i eat {}, dinner",
               "{} could kill my kid, dinner", "my son went to the er after eating {}, dinner", "i can't eat {}, dinner", "neither {}, i'm allergic, dinner",
               "{} gives me hives, dinner")
    joins = ("{} and {}", "{} as well as {}", "{} + {}", "{}, {}", "{} but also {}", "{} nor {}", "{}/{}", "{}. also to {}", "{}, another to {}")
    foods = [a for a in F.ALLERGENS if a not in ("gluten", "pork", "beef", "red meat")]
    for s in signals:
        for j in joins:
            for a, b in zip(foods, foods[1:] + foods[:1]):
                free, _unread, rest = F.words(s.format(j.format(a, b)))
                assert {a, b} <= set(free) and "dinner" in rest and a not in rest and b not in rest, (s.format(j.format(a, b)), free, rest)
    for q, want in (("allergic to cow's milk, brunch", ["dairy"]), ("allergic to mammal meat, dinner", ["red meat"]),
                    ("allergic to crustacean shellfish, dinner", ["shellfish"]), ("Dairy Queen, my kid is allergic to milk", ["dairy"])):
        assert [x for x in F.words(q)[0] if x != "crustacean"] == want, (q, F.words(q))
    assert F.words("Dairy Queen, nut allergy") == (["nut"], [], "Dairy Queen")          # a chain's name is no food
    assert F.words("i have a bunch of allergies, lunch") == ([], ["allergies"], "lunch")
    # no signal: today's answer
    for q in ("don't skip the cheese, pizza deals", "allergic to mondays, brunch deals", "i'm allergic to cooking, takeout deals tonight", "no allergies, crab legs",
              "my dog has allergies, dog friendly patio brunch", "i can't eat before 9, oyster happy hour", "the wait kills me, crab legs"):
        assert F.words(q) == ([], [], q), (q, F.words(q))


def test_harm_and_leaving_out_and_what_takes_them_back():
    """What a food did to a person, or an ask to leave it out, rules it out; a food wished for does not."""
    for q, want in (("nuts send me to the hospital, dessert", ["nut"]), ("i can't breathe if i eat cashews, thai dinner", ["cashew"]),
                    ("eggs make me throw up, breakfast deals", ["egg"]), ("soy is a no, dairy is a no, allergic to both, lunch", ["soy", "dairy"]),
                    ("anything not made with soy for lunch", ["soy"]), ("no bacon or ham, breakfast", ["bacon", "ham"]),
                    ("no allergies except shellfish, dinner", ["shellfish"]), ("not allergic to milk, only to eggs, brunch", ["dairy", "egg"]),
                    ("i'm not allergic to shrimp but my wife is allergic to nuts, thai", ["shrimp", "nut"])):
        got = F.words(q)[0]
        assert sorted(got) == sorted(want), (q, got)
    for q in ("allergic to nothing, seafood dinner", "allergist appointment downtown, lunch near me", "don't hold the cheese, burger deals", "can't live without cheese, mac and cheese",
              "never have enough shrimp", "my cat gives me hives, need oysters", "hives of activity, lively oyster bar", "half off cheese boards",
              "my mouth waters for crab legs, dinner"):
        assert F.words(q) == ([], [], q), (q, F.words(q))


def test_every_food_tied_to_an_allergy_counts_and_a_denial_cancels_none():
    """Foods named before "allergic to both", a second person's, and a denied one: words cannot settle whose allergy is denied."""
    for q, want in (("crab and soy, allergic to the pair, dinner", ["crab", "soy"]), ("garlic, corn, allergic to all of them, tacos", ["garlic", "corn"]),
                    ("dad allergic to wheat, mom to mushrooms, lunch", ["wheat", "mushroom"]), ("friend is allergic to soy, me kiwi, brunch", ["soy", "kiwi"]),
                    ("i outgrew the milk allergy, now it's sesame, bakery deals", ["dairy", "sesame"]), ("not allergic to eggs, she is, brunch", ["egg"]),
                    ("no allergy to peanuts for me, yes for my kid, dessert", ["peanut"]), ("used to be allergic to shrimp, dinner", ["shrimp"]),
                    ("no allergies except shellfish, dinner", ["shellfish"]),
                    ("can't live without cheese, allergic to nuts, pizza", ["cheese", "nut"]), ("never have brunch without eggs hurting me, allergic", ["egg"])):
        free, unread, _rest = F.words(q)
        assert sorted(free) == sorted(want) and not unread, (q, free, unread)
    for q in ("no allergies, crab legs", "no food allergies, seafood dinner", "allergic to mondays, just shrimp and beer"):
        assert F.words(q) == ([], [], q), (q, F.words(q))


def test_a_family_covers_its_members_and_what_a_box_holds():
    for a, t in (("whey", "$3 latte"), ("casein", "Bagel with cream cheese"), ("beef", "Luxe Box $5 Classic, $7 Supreme"), ("shellfish", "$1 oysters"),
                 ("clam", "$1 oysters"), ("almond", "Pecan pie $4"), ("nut", "$6 carrot cake sundae"), ("tree nut", "Macaron ice cream $3.50"), ("salmon", "$8 sushi rolls"),
                 ("tuna", "Poke bowl $12"), ("red meat", "Luxe Box $5 Classic")):
        with F.asking() as ask:
            ask["free"].append(a)
            assert F.names_it({"title": t}), (a, t)


def test_a_deal_fits_only_when_its_own_words_say_so():
    assert F._says("dairy", "Dairy-free pizza $9") and F._says("lactose", "dairy free scoop") and F._says("nut", "Nut-free cookie")
    assert not F._says("dairy", "vegan bowl") and not F._says("dairy", "not dairy free") and not F._says("nut", "donut free")
    assert not F._says("fish", "Buy one, get one fish free") and not F._says("peanut", "nut free")
    assert F._says("vegan", "plant-based burger") and not F._says("vegan", "non-vegan") and not F._says("vegetarian", "falafel")
    assert F._says("gluten free", "GF pizza $12") and not F._says("gluten free", "corn tacos") and F._says("halal", "halal gyro")


def test_a_claim_about_something_else_is_not_the_deals():
    for what, own in (("gluten free", "Pizza $12, gluten free crust +$3"), ("gluten free", "Burger $9 (not gluten free)"),
                      ("gluten free", "Fries aren't certified gluten free"), ("nut", "Cookie $2, may contain nuts"),
                      ("dairy", "Shake $4, contains dairy"), ("vegan", "Lunch special $10, vegan options available"),
                      ("dairy", "Cheeseburger $9 with dairy-free cheese options"), ("gluten free", "Ask about gluten free items"),
                      ("egg", "Tofu stew with or without egg"), ("nut", "Sundae $3, no nuts"), ("kosher", "Sub with kosher dill pickle"),
                      ("vegetarian", "Prime rib with grilled veggies"), ("vegan", "Can be made vegan"), ("gluten free", "Cupcakes $3 (gluten-free cupcakes not included)"),
                      ("gluten free", "50% off pizzas; gluten-free pizzas carry a $5 charge"),
                      ("gluten free", "Pizza $20; gluten free add $5"), ("gluten free", "$2 charge for gluten-free bread"),
                      ("gluten free", "Lunch $19; adding gluten free costs $2 more"), ("gluten free", "Pork chop (gluten-free friendly)"),
                      ("gluten free", "$10 pizza. Gluten free crust $3"), ("gluten free", "Any pizza $10, gluten free $2"),
                      ("dairy", "$5 latte, dairy free milk 50c"), ("gluten free", "$10 pasta - gluten free if asked"),
                      ("egg", "Two eggs any style, an extra egg free"), ("gluten free", "No substitutions, gluten free or requests"),
                      ("vegetarian", "$10.99 chicken with fried rice and a veggie roll")):
        assert not F._says(what, own), (what, own)
    # the page's quote: another line, a menu's legend; only a claim for the whole counts
    for what, page in (("gluten free", "burger $9 ... gluten free crust +$3"), ("dairy", "df - dairy free | gf - gluten free"),
                       ("vegan", "vegan options available"), ("halal", "halal carts nearby"), ("halal", "not 100% halal")):
        assert not F._says(what, "Burger $9", page), (what, page)
    assert F._says("vegetarian", "$26.95 lunch special (non-vegetarian or vegetarian)")
    assert F._says("halal", "Wing night $19.99", "never fried. 100% halal. wednesdays")
    assert F._says("gluten free", "$2 off gluten-free crust pizzas") and F._says("vegan", "$1 wings, $1.50 vegan tenders")


def _answer(*titles, free=(), unread=(), say="Lunch: a deal.", diet=()):
    with F.asking() as ask:
        ask["free"] += free
        ask["unread"] += unread
        return F.told({"say": say, "deals": [{"id": str(i), "title": t, "venue": {"name": f"V{i}"}, "label": "on now"}
                                             for i, t in enumerate(titles)], "trace": {"query": {"diet": list(diet)}}}, ask)


def test_say_and_rows_state_what_no_deal_says():
    out = _answer("Brownie $3", "Nut-free cookie $2", free=["nut"])
    assert [d["title"] for d in out["deals"]] == ["Nut-free cookie $2", "Brownie $3"]
    assert out["deals"][1]["label"] == "on now; the deal is not said to be nut free" and out["deals"][0]["label"] == "on now"
    assert out["say"].startswith("1 of these 2 deals mentions nut free: V1.")
    assert _answer("Brownie", free=["dairy"])["say"].startswith(
        "None of these deals is said to be dairy free; deals that name dairy, or a dish usually made with it, are left out.")
    assert _answer(free=["egg"])["say"].startswith("No deal we know here is said to be egg free.")
    odd = _answer("Curry", unread=["red dye"])
    assert odd["say"].startswith("We could not check these deals for red dye. Lunch")
    assert odd["deals"][0]["not_said"] == "we could not check it for red dye"
    assert _answer("Curry", diet=["halal"])["say"].startswith("None of these deals is said to be halal.")
    assert _answer("Curry", "Box", diet=["vegan"], say="Only 2 vegan deals known: Curry.")["say"] == \
        "None of these deals is said to be vegan. Only 2 deals known: Curry."
    assert _answer("Curry", diet=["vegan"], say="Vegan deals on now: Curry.")["say"].endswith("vegan. Deals on now: Curry.")
    assert "No vegan deals known" in _answer("Curry", diet=["vegan"], say="No vegan deals known near; farther: Curry.")["say"]
    assert _answer("Halal curry", diet=["halal"])["say"] == "This deal mentions halal. Lunch: a deal."
    assert _answer(diet=["halal"], say="No halal deals known near.")["say"] == "No halal deals known near."      # said already


def test_no_group_or_sentence_claims_a_diet_the_deal_does_not_state():
    # one gate for `say` and every row, whatever group made the text: the diet came from the venue's map tag
    for text, want in (("gluten free on another day, $19 favorites at Hudson & Nash", "on another day, $19 favorites at Hudson & Nash"),
                       ("Gluten free lunch deals: Pizza", "Lunch deals: Pizza"), ("not on now: gluten free, next Mon 3-6pm", "not on now: next Mon 3-6pm"),
                       ("farther, 2.1 km; gluten free, on now", "farther, 2.1 km; on now"), ("3 gluten free chain offers", "3 chain offers"),
                       ("No gluten free deals known; other gluten free offers: Pizza", "No gluten free deals known; other offers: Pizza")):
        for key in ("deals", "chains", "also", "alternatives", "menu_prices"):
            with F.asking() as ask:
                out = F.told({"say": text, key: [{"id": "1", "title": "Half-price pizza", "label": text, "say_tag": text}],
                              "query": {"diet": ["gluten free"]}}, ask)
            d = out[key][0]
            assert out["say"].endswith(want) and d["label"] == f"{want}; the deal is not said to be gluten free" and d["say_tag"] == want, (key, out)
    with F.asking() as ask:
        out = F.told({"say": "", "deals": [{"id": "1", "title": "Soup"}], "query": {"diet": ["vegan"]}, "groups": [{"group": "a", "label": "Vegan deals"}]}, ask)
    assert out["groups"][0]["label"] == "Deals"
    # a deal's own words and a place's name are quoted as they are; a row not in the lists (MCP names it only in `say`) is covered too
    assert "vegan options at" in _answer("Lunch, vegan options at $9", diet=["vegan"], say="Lunch, vegan options at $9.")["say"]
    assert _answer(diet=["vegan"], say="No deals here. Closest alternatives: vegan on another day, $9 bowl.")["say"] == \
        "No deal we know here is said to be vegan. No deals here. Closest alternatives: on another day, $9 bowl."
    assert _answer("Curry")["say"] == "Lunch: a deal."


def test_a_diet_no_filter_took_is_said_unless_it_is_the_venues_name():
    def run(q, venue):
        with F.asking() as ask:
            F.take(q)
            return F.told({"say": f"No deals known for {venue}.", "match": {"venue": venue}, "also": [{"title": "Soup $5"}]}, ask)
    out = run("Applebee's vegan", "Applebee's Grill + Bar")
    assert out["say"].startswith("No deal we know here is said to be vegan.") and out["also"][0]["not_said"].endswith("said to be vegan")
    for q, venue in (("Vegan Nom", "The Vegan Nom"), ("Applebee's no vegan", "Applebee's Grill + Bar")):
        assert "diet_note" not in run(q, venue), q


def test_a_deal_that_names_the_food_is_left_out():
    assert not F.names_it({"title": "Cheeseburger $5"})
    for food, gone, stays in (("dairy", "Cheeseburger $5", "Tacos $2"), ("dairy", "Milkshake", "Dairy-free cheesecake"),
                              ("shrimp", "$12 prawn curry", "Tacos $2"), ("crab", "Seafood boil $30", "Tacos"), ("almond", "Almonds $2", "Apple pie"),
                              ("seafood", "Salmon kebab", "Beef kebab"), ("nightshade", "Tomato soup", "Tea"), ("pork", "Bacon roll", "Egg roll"), ("strawberry", "Strawberries $3", "Tacos"), ("red dye", "Red dye slush", "Tea")):
        with F.asking() as ask:
            ask["unread" if food == "red dye" else "free"] = [food]
            assert F.names_it({"title": gone}) and not F.names_it({"title": stays}), food
            with F.asking() as inner:
                assert inner is None
    for food, d, gone in (("parmesan", {"title": "$11.75 spaghetti", "_sibs": [{"deal": {"title": "$19 thin crust pizza"}}]}, True),     # joined when served
                          ("pork", {"title": "Half-price wine", "_sibs": [{"deal": {"title": "Dinner for $30", "items": '[{"name": "pork ribs"}]'}}]}, True),
                          ("wheat", {"title": "Gluten free, wheat free pizza $9", "_sibs": [{"deal": {"title": "$5 pretzel"}}]}, True),     # each alone
                          ("shellfish", {"title": "$3 wells", "_sibs": [{"deal": {"title": "$2 off fries"}}]}, False),
                          ("dairy", {"title": "Lunch combo", "items": '[{"name": "cheeseburger"}]'}, True),
                          ("beef", {"title": "$7.99 Dave's Single", "venue": {"name": "Wendy's"}}, True),       # the dish's own links
                          ("dairy", {"title": "$7.99 Dave's Single", "venue": {"name": "Wendy's"}}, True), ("dairy", {"title": "Thursday $5 shakes"}, True),
                          ("dairy", {"title": "$5 Biggie Bag", "venue": {"name": "Wendy's"}}, True), ("beef", {"title": "Chicken nuggets"}, False),
                          ("pork", {"title": "$2 cheese or pepperoni slices"}, True), ("dairy", {"title": "Mole tacos"}, False),
                          ("dairy", {"title": "Chicken parm $9"}, True), ("dairy", {"title": "$3 latte"}, True),
                          ("dairy", {"title": "$5 wings at chuckecheese.com", "venue": {"name": "Chuck E. Cheese"}}, False),
                          ("beef", {"title": "Free fries at Whataburger", "venue": {"name": "Whataburger"}}, False),
                          ("dairy", {"title": "Cream ale $4, milkfish, peanut butter cups, coconut milk curry"}, False),
                          ("peanut", {"title": "Peanut butter pie"}, True), ("crab", {"title": "Crab $9", "venue": {"name": "Crab"}}, True)):
        with F.asking() as ask:
            ask["free"] = [food]
            assert F.names_it(d) == gone, (food, d)


def test_a_way_of_eating_no_filter_knows_is_said_as_not_checked():
    with F.asking() as ask:
        assert F.take("keto lunch deals") == "keto lunch deals"
        out = F.told({"say": "Lunch.", "deals": [{"id": "1", "title": "Pasta"}, {"id": "2", "title": "Keto bowl"}]}, ask)
    assert out["say"].startswith("We could not check these deals for keto.")
    assert [d.get("not_said") for d in out["deals"]] == ["we could not check it for keto", None]


def test_a_venues_whole_name_is_not_an_allergy_ask():
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, cell, lat, lon) VALUES ('v1', 'Yoconut Dairy Free', "
                "'yoconut dairy free', 'x', 37.77, -122.42)")
    con.commit()
    with F.asking() as ask:
        for q in ("Yoconut Dairy Free", "deals at Yoconut Dairy Free"):
            assert F.take(q, 37.77, -122.42) == q and not ask["free"]
        assert F.take("dairy free lunch", 37.77, -122.42) == "lunch" and ask["free"] == ["dairy"]


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_")]
    for n, f in tests:
        f()
        print("PASS", n)
    print(f"{len(tests)}/{len(tests)} passed")
