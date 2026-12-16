#!/usr/bin/env python3
"""Plain-language asks and how the ask reader parses them (atlas/intent.py), kept as a test (2026-11-23, panel 57).

Live, "need to feed 6 people cheap" was a group ask with no food in it: its 8 rows were happy-hour drinks and no group
note was said. Writing 72 plain asks out and reading each parse found these classes wrong, now fixed:
- a food ask with no food word: "feed 6 people", "feed 10 kids", "catering for 20", "I'm starving", "a big order for
  the crew" (food; at a meal hour, that meal);
- a head count after a meal word: "lunch for 8", "dinner for 3" (were one person's asks);
- who it is for: "for the office", "for the team", "with friends", "for the kids" (were one person's asks);
- "5 dollar lunch" (no price cap read; "dollars" only);
- "party" corrected to "patty" and "friends" to "frieds" as misspellings (who-words are now filler).
Left as they are, on purpose: "party of 7 tonight" and "table for 4 at 7pm" (a group, food or drinks not said),
"takeout for a group of 6" (a find ask by its channel), price asks ("2 for $6", "for 5 dollars") are never head counts,
and two people are a couple, not a group (review of #56).

    .venv/bin/python tests/atlas/test_plain_asks.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import intent  # noqa: E402

NOW = datetime(2026, 11, 24, 18, 30, tzinfo=ZoneInfo("America/New_York"))     # a Tuesday, 6:30pm

# (ask, expected): food = a food ask (the food category, a meal, a food item or a cuisine); group / couple; mode; the
# meal, price cap and cheap flag when set (absent = not set)
ASKS = [
    ('need to feed 6 people cheap', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'cheap': True}),
    ('cheap dinner to feed 6 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'cheap': True}),
    ('feed a family of four for under $40', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'max_price': 40.0}),
    ('how do I feed 10 kids on a budget', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'cheap': True}),
    ('gotta feed the team tonight', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('feeding 5 hungry teenagers', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('where can 4 of us eat cheap', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('somewhere to eat for 6 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('eat for cheap with friends', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('food for 8 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('meal for a family of 5', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('dinner for 6', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('lunch for 8', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'lunch'}),
    ('lunch for the office', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'lunch'}),
    ('office lunch for 12', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'lunch'}),
    ('catering for 20 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('takeout for a group of 6', {'food': False, 'group': True, 'couple': False, 'mode': 'find'}),
    ('something to eat for the whole family', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('grab food for the kids', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ("we're 5 people looking for dinner", {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('party of 7 tonight', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('table for 4 at 7pm', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('family dinner deal', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('family meal deal nearby', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('group dinner deals', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('a big order for the crew', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('pizza for 10 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('wings for the game, 6 of us', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('tacos for a group', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('cheap eats for two', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'cheap': True}),
    ('dinner for two', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'meal': 'dinner'}),
    ('date night dinner', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'meal': 'dinner'}),
    ('two of us happy hour', {'food': False, 'group': True, 'couple': True, 'mode': 'best'}),
    ('drinks for 6 people', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('happy hour for a group of 8', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('beers with the team after work', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('where can we get drinks', {'food': False, 'group': False, 'couple': False, 'mode': 'best'}),
    ('cheap breakfast for 4', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'breakfast', 'cheap': True}),
    ('brunch for 6 people saturday', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'brunch'}),
    ('kids eat free', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('somewhere to grab a bite', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('hungry', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ("i'm starving", {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('anything to eat around here', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('cheap food', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('good eats near me', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ("what's good to eat", {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('need something to eat fast', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('quick bite before the movie', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('a meal under $10', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'max_price': 10.0}),
    ('dinner under 15 bucks', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'max_price': 15.0}),
    ('cheap lunch', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'lunch', 'cheap': True}),
    ('lunch special', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'lunch'}),
    ('food deals right now', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('late night food', {'food': True, 'group': False, 'couple': False, 'mode': 'best'}),
    ('late night eats for 4', {'food': True, 'group': True, 'couple': False, 'mode': 'best'}),
    ('coffee for the office', {'food': False, 'group': True, 'couple': False, 'mode': 'find'}),
    ('dessert for 6', {'food': False, 'group': True, 'couple': False, 'mode': 'find'}),
    ('snacks for the game', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('appetizers for a group', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('cheap dinner', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'cheap': True}),
    ('5 dollar lunch', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'lunch', 'max_price': 5.0}),
    ('2 for $6', {'food': False, 'group': False, 'couple': False, 'mode': 'best', 'max_price': 6.0}),
    ('3 tacos for $10', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'max_price': 10.0}),
    ('for 5 dollars', {'food': False, 'group': False, 'couple': False, 'mode': 'best', 'max_price': 5.0}),
    ('2 people deal', {'food': False, 'group': True, 'couple': True, 'mode': 'best'}),
    ('dinner for 3', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('feed 3 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('eat on a budget', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('supper for the family', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('a cheap meal for my family of 6', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('food for the team, 15 people', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),

]


def facets(ask: str) -> dict:
    p = intent.parse(ask, NOW)
    food = bool("food" in p["categories"] or p["meal"] or p["cuisines"] or
                [i for i in p["items"] if i not in intent.DRINK_ITEMS and i != "coffee"])
    out = {"food": food, "group": p["group"], "couple": p["couple"], "mode": p["mode"]}
    if p["meal"]:
        out["meal"] = p["meal"]
    if p["max_price"] is not None:
        out["max_price"] = p["max_price"]
    if p["cheap"]:
        out["cheap"] = True
    return out


def test_plain_asks_parse_as_listed():
    assert len(ASKS) >= 60
    bad = [(a, facets(a), want) for a, want in ASKS if facets(a) != want]
    assert not bad, "\n".join(f"{a!r}: got {g}, want {w}" for a, g, w in bad)


def test_who_words_are_never_corrected_or_left_for_a_venue_name():
    for ask in ("party of 7 tonight", "eat for cheap with friends", "need to feed 6 people cheap", "food for 8 people"):
        p = intent.parse(ask, NOW)
        assert not any(a in ("party", "friends") for a, _b in p["read_as"]), (ask, p["read_as"])
        assert p["leftover"] == "", (ask, p["leftover"])


def test_price_asks_are_not_head_counts():
    for ask in ("2 for $6", "3 tacos for $10", "for 5 dollars", "lunch for $8", "dinner for 10 bucks", "5 dollar lunch"):
        assert not intent.parse(ask, NOW)["group"], ask


# (review of #58) 40 more plain asks the builder did not write: drinks for a group, head counts after a drinks word, who
# it is for ("with the girls", "6 guys"), a couple said as "me and my wife", and prices in words ("ten dollar lunch").
# 8 of the 40 parsed wrong before the review's fixes: "late night drinks for 5", "bottle service for 10", "wings for the
# game, 6 guys" and "cocktails with the girls tonight" were one person's asks; "me and my wife want sushi" was not a
# couple; "ten dollar lunch", "lunch under ten dollars" and "two dollar tacos" read no price.
ASKS_REVIEW58 = [
    ('drinks for 6', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('beers for the crew', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('happy hour for 8 coworkers', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('round of drinks for a bachelorette party', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('cocktails with the girls tonight', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('pitchers for a group', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('bottle service for 10', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('wine night for 4', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('drinks after work with the team', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('where can 12 of us watch the game and drink', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('pizza for 10 kids', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('wings for the game, 6 guys', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('tacos for a crowd', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('breakfast for the crew of 8', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'breakfast'}),
    ('bagels for the office', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('feed my family tonight', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('dinner for two', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'meal': 'dinner'}),
    ('date night dinner', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'meal': 'dinner'}),
    ('me and my wife want sushi', {'food': True, 'group': True, 'couple': True, 'mode': 'find'}),
    ('kids eat free tonight', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('table for 6 tomorrow', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('4 of us want burgers', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('reservation for eight', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('dinner for 4 under $60', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'max_price': 60.0}),
    ('under 20 bucks for two', {'food': False, 'group': True, 'couple': True, 'mode': 'best', 'max_price': 20.0}),
    ('$10 dinner', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'dinner', 'max_price': 10.0}),
    ('ten dollar lunch', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'lunch', 'max_price': 10.0}),
    ('lunch under ten dollars', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'meal': 'lunch', 'max_price': 10.0}),
    ('two dollar tacos', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'max_price': 2.0}),
    ('half price apps', {'food': True, 'group': False, 'couple': False, 'mode': 'find'}),
    ('cheapest pizza near me', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('meal for under 12', {'food': True, 'group': False, 'couple': False, 'mode': 'find', 'max_price': 12.0}),
    ('dinner for 2 for $25', {'food': True, 'group': True, 'couple': True, 'mode': 'find', 'meal': 'dinner', 'max_price': 25.0}),
    ('something for the 3 of us', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('food for a birthday party of 10', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('cheap eats for a group of students', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'cheap': True}),
    ('feed 2 adults and 3 kids', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'dinner'}),
    ('late night drinks for 5', {'food': False, 'group': True, 'couple': False, 'mode': 'best'}),
    ('coffee and donuts for the team', {'food': True, 'group': True, 'couple': False, 'mode': 'find'}),
    ('grab lunch with coworkers', {'food': True, 'group': True, 'couple': False, 'mode': 'find', 'meal': 'lunch'}),
]


def test_review58_plain_asks_parse_as_listed():
    assert len(ASKS_REVIEW58) == 40
    bad = [(a, facets(a), want) for a, want in ASKS_REVIEW58 if facets(a) != want]
    assert not bad, "\n".join(f"{a!r}: got {g}, want {w}" for a, g, w in bad)


def test_review58_five_guys_is_a_chain_not_a_head_count():
    for ask in ("five guys near me", "five guys burgers deal", "5 guys burger deal"):
        p = intent.parse(ask, NOW)
        assert not p["group"], ask


if __name__ == "__main__":
    failed = 0
    for name, fn in [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {name}: {e}")
    sys.exit(1 if failed else 0)
