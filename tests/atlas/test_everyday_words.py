#!/usr/bin/env python3
"""An everyday word is no venue's and no chain's name unless the ask says so, and a place it may have meant stays on the page
(atlas/everyday.py; docs/DECISIONS.md, 2026-12-24). Offline.

  .venv/bin/python tests/atlas/test_everyday_words.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import brand_ask as B, everyday as E  # noqa: E402

AT_PLACE = (37.9000, -97.6000)
NEAR = {"lat": AT_PLACE[0], "lon": AT_PLACE[1]}
WHEN = T.on_weekday(AT_PLACE, 2, 17)


def ask(q):
    return V.deals_near_v2(near=NEAR, q=q, at=WHEN)


def seed():
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('friendlys', 'Friendly''s', 95)")
    T.con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('chipotle', 'Chipotle', 3000)")
    T.venue(AT_PLACE, 0, 50, "Nice Ash", website="https://niceash.example")                   # no deal known
    T.venue(AT_PLACE, 0, 60, "The Nice Bar", website="https://nicebar.example")               # nor here
    garden = T.venue(AT_PLACE, 0, 100, "Garden Sports Bar", website="https://garden.example")
    market = T.venue(AT_PLACE, 0, 120, "The Market Bar", website="https://market.example")
    pickle = T.venue(AT_PLACE, 0, 900, "The Pickle", website="https://pickle.example")
    rustic = T.venue(AT_PLACE, 0, 950, "The Rustic - Post Oak", website="https://rustic.example")
    fresh = T.venue(AT_PLACE, 0, 500, "Fresh Kitchen", website="https://freshk.example")
    riki = T.venue(AT_PLACE, 0, 300, "Rikimo Sushi", website="https://rikimo.example")
    T.venue(AT_PLACE, 0, 400, "Friendly's", brand="friendlys")
    fr = T.deal(None, "$6 sundae happy hour", scope="brand", brand="friendlys", start=None, end=None, dayparts=("happy_hour",), cats=("food",), items=[{"name": "sundae", "price": 6}])
    out = {k: T.deal(v, f"$5 {k} plate", start="16:00", end="19:00", dayparts=("happy_hour",), items=[{"name": f"{k} plate", "price": 5}])
           for k, v in (("garden", garden), ("fresh", fresh), ("riki", riki), ("market", market), ("pickle", pickle), ("rustic", rustic))}
    for m, name in ((900, "Zora Lounge"), (1000, "Quill Room"), (1200, "Taco Verde Social")):
        T.deal(T.venue(AT_PLACE, 0, m, name, website=f"https://{name.split()[0].lower()}.example"), "$3 tacos", start="16:00", end="19:00",
               dayparts=("happy_hour",), items=[{"name": "tacos", "price": 3}])
    for i in range(12):                                                                            # a full ordinary page
        v = T.venue(AT_PLACE, 100, 20 * i, f"Zorvex{i} Tavern", website=f"https://zorvex{i}.example")
        T.deal(v, f"$3 draft beer {i}", start="16:00", end="19:00", dayparts=("happy_hour",), items=[{"name": "draft beer", "price": 3}])
    for d in (*out.values(), fr):
        T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)", (d, T.store.now_iso(), T.store.now_iso()))
    T.con.commit()
    B.reset()
    return {**out, "friendlys": fr}


ID = seed()


def test_what_says_a_word_is_a_name():
    for q, w in (("nice dinner", "nice"), ("Nice dinner", "nice"), ("NICE DINNER", "nice"), ("Fresh", "fresh"), ("lunch at cozy places", "cozy"),
                 ("happy hour at local bars", "local"), ("Best Cozy Dinner", "cozy"), ("lazy sunday brunch", "lazy"), ("proper sunday roast", "proper"), ("friendly bar happy hour", "friendly"), ("garden happy hour", "garden")):
        assert E.describes(q, w), q
    for q, w in (("happy hour at Garden", "garden"), ("deals at the pickle", "pickle"), ("does garden have specials", "garden"), ("Garden's happy hour", "gardens"),
                 ("tonight Garden happy hour", "garden"), ("rikimo dinner", "rikimo"), ("chipotle lunch", "chipotle")):
        assert not E.describes(q, w), q


def test_a_describing_word_gets_the_ordinary_answer():
    plain = ask("happy hour")
    for q in ("nice happy hour", "Nice happy hour", "cozy happy hour"):
        r = ask(q)
        assert not r.get("match") and "Nice Ash" not in r["say"] and "No venue called" not in r["say"], (q, r["say"])
        assert [d["id"] for d in r["deals"]] == [d["id"] for d in plain["deals"]], q
    for q in ("healthy", "something healthy"):
        r = ask(q)
        assert not r.get("match") and "No venue called" not in r["say"], r["say"]
    assert ask("Zanzibarro")["match"]["unknown"]                    # a word nobody uses is still a name we do not know


def test_the_place_it_may_have_meant_is_on_the_page():
    for q, k, name in (("garden happy hour", "garden", "Garden Sports Bar"), ("Fresh happy hour", "fresh", "Fresh Kitchen"), ("friendly bar happy hour", "friendlys", "Friendly's")):
        r = ask(q)
        assert not r.get("match") and r["deals"], (q, r.get("match"))
        rows = r["deals"] + r.get("chains", []) + r.get("also", [])
        assert [d["id"] for d in rows].count(ID[k]) == 1, (q, name, [d["title"] for d in rows])
        for d in r.get("also", []):
            assert d["alt"] == "if_you_meant" and d["label"].startswith("if you meant "), d


def test_its_own_deal_that_fits_the_ask_is_the_second_row():
    plain = [d["id"] for d in ask("happy hour")["deals"]]
    r = ask("garden happy hour")
    got = [d["id"] for d in r["deals"]]
    assert got[1] == ID["garden"] and r["deals"][1]["label"] == "if you meant Garden Sports Bar", r["deals"][1]
    assert got[0] == next(i for i in plain if i != ID["garden"]) and len(got) == len(set(got)) == len(plain), got
    assert "If you meant Garden Sports Bar: $5 garden plate." in r["say"] and any("Garden Sports Bar" in g for g in r["guidance"]), r["say"]
    tacos = [d["venue"]["name"] for d in ask("taco shop")["deals"]]                        # a word of food: nothing moves
    assert tacos == ["Zora Lounge", "Quill Room", "Taco Verde Social"], tacos
    T.con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?, 'gate', 'membership')", (ID["garden"],))
    T.con.commit()
    try:
        assert "if_you_meant" not in [d.get("alt") for d in ask("garden happy hour")["deals"]]        # for members only
    finally:
        T.con.execute("DELETE FROM tags WHERE deal_id=? AND value='membership'", (ID["garden"],))
        T.con.commit()
    assert ID["garden"] not in [d["id"] for d in ask("garden breakfast").get("deals", [])[:2]]          # no breakfast of its own


def test_a_name_that_is_said_as_one_leads():
    for q in ("happy hour at garden", "deals at Garden", "does garden have specials", "Garden Sports Bar", "tonight Garden happy hour"):
        assert ask(q)["match"]["venue"] == "Garden Sports Bar", q
    assert ask("rikimo happy hour")["match"]["venue"] == "Rikimo Sushi"
    assert B.brand_in_words("friendly's happy hour")["name"] == B.brand_in_words("deals at Friendly's")["name"] == "Friendly's"
    assert B.brand_in_words("friendly bar happy hour") is None and B.brand_in_words("chipotle lunch")["name"] == "Chipotle"


def test_the_place_the_ask_is_made_at_leads():
    for q, name in (("market deals", "The Market Bar"), ("the market happy hour", "The Market Bar"), ("the pickle deals", "The Pickle"),
                    ("the rustic happy hour", "The Rustic - Post Oak")):          # its branch is no part of the name
        assert (ask(q).get("match") or {}).get("venue") == name, q
    for q in ("pickle happy hour", "rustic happy hour", "the garden bars happy hour"):     # 900 m off and no article; a kind of place
        assert not ask(q).get("match"), q


def test_a_page_keeps_its_length():
    r = ask("garden happy hour")
    for n in (1, 2, 5):
        p = V.deals_near_v2(near=NEAR, q="garden happy hour", at=WHEN, limit=n)
        rows = p["deals"] + p.get("chains", [])
        assert len(rows) == n and rows[0]["id"] == r["deals"][0]["id"], (n, [d["title"] for d in rows])
        assert (ID["garden"] in [d["id"] for d in rows]) == (n > 1) and [d["id"] for d in rows + p.get("also", [])].count(ID["garden"]) == 1, n


def test_the_answer_says_whom_it_may_have_meant():
    say = V.deals_near(lat=NEAR["lat"], lon=NEAR["lon"], q="garden happy hour", when=WHEN)["say"]      # /v2/deals too, once
    assert say.count("If you meant Garden Sports Bar: $5 garden plate.") == ask("garden happy hour")["say"].count("If you meant") == 1, say
    assert "If you meant Friendly's: $6 sundae happy hour." in ask("friendly bar happy hour")["say"]


def test_an_unknown_name_of_two_everyday_words_is_said_as_such():
    assert "No venue called" in ask("blue door")["say"]


def test_the_word_list_is_words_only():
    ws = E.words()
    assert len(ws) > 1000 and all(w.isascii() and w.isalpha() and w.islower() and len(w) <= 20 for w in ws)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
