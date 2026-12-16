#!/usr/bin/env python3
"""The typed query (atlas/query.py, public.query_deals; docs/ONTOLOGY.md step 3): an ask as ontology ids, run by the
one engine. Offline: the fixtures and stubs of test_search.py (a temp graph DB, no network, no model), plus one small
area of its own.

  .venv/bin/python tests/atlas/test_query.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import objects as O, query as Q  # noqa: E402

I, R, S = T.I, T.R, T.S
KS = (38.0000, -97.0000)             # an area of this file's own
NEAR = {"lat": KS[0], "lon": KS[1]}
AT = T.on_weekday(KS, 1, 17)         # the coming Tuesday, 5pm, on the place's clock


def raises(fn, *a, **k) -> str | None:
    try:
        fn(*a, **k)
    except (ValueError, V.BadInput) as e:
        return str(e) or "error"
    return None


# ---- one small area: a cheeseburger (confirmed), a plain burger at a chain branch (stated), a cheeseburger that
# is on late only, one only a blog reports (never served: no page of the venue's own states it), and a beer deal
T.con.execute("INSERT OR IGNORE INTO brands (brand_key, name, domains, n_venues) VALUES ('tapco', 'Tap Co', '[]', 1)")
V_PUB = T.venue(KS, 100, 0, "Patty Pub", website="https://pattypub.example")
ID_CB = T.deal(V_PUB, "$9 cheeseburger and fries", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00",
               deal_type="price_point", items=[{"name": "cheeseburger and fries", "price": 9}])
V_TAP = T.venue(KS, -150, 100, "Tap Co Main St", brand="tapco", website="https://tapco.example")
ID_B = T.deal(V_TAP, "$8 burger and a beer", dayparts=("dinner",), cats=("food", "drinks"), start="11:00", end="22:00",
              deal_type="price_point", items=[{"name": "burger and a beer", "price": 8}])
V_OWL = T.venue(KS, 200, -200, "Night Owl", website="https://nightowl.example")
ID_LATE = T.deal(V_OWL, "Late night: $7 cheeseburger", dayparts=("late_night",), cats=("food",), start="22:00", end="23:30",
                 deal_type="price_point", items=[{"name": "cheeseburger", "price": 7}])
V_BLOG = T.venue(KS, -250, -250, "Rumor Grill", website="https://rumorgrill.example")
ID_REP = T.deal(V_BLOG, "$6 cheeseburger special", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00",
                trust="reported", deal_type="price_point", items=[{"name": "cheeseburger", "price": 6}])
V_DRAFT = T.venue(KS, -350, 350, "Drafts & Co", website="https://drafts.example")
ID_BEER = T.deal(V_DRAFT, "$5 drafts and $6 wells", start="11:00", end="22:00")
V_WED = T.venue(KS, 400, -400, "Midweek Tavern", website="https://midweek.example")
ID_WED = T.deal(V_WED, "Wednesday: $4 oysters", dayparts=("dinner",), cats=("food",), start="16:00", end="20:00", days=[2],
                deal_type="price_point", items=[{"name": "oysters", "price": 4}])
ID_WED2 = T.deal(V_WED, "Wednesday: $9 mussels and frites", dayparts=("dinner",), cats=("food",), start="16:00", end="20:00",
                 days=[2], deal_type="price_point", items=[{"name": "mussels and frites", "price": 9}])
for did, tier in ((ID_CB, "confirmed"), (ID_B, "stated"), (ID_LATE, "confirmed"), (ID_REP, "stated"), (ID_BEER, "confirmed"),
                  (ID_WED, "confirmed"), (ID_WED2, "confirmed")):
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, ?, ?, ?)",
                  (did, tier, T.store.now_iso(), T.store.now_iso()))
T.con.commit()


# ---- a second area (review of step 3): three coffee offers on another day and one plain menu price for coffee
CO = (39.5000, -105.5000)
for n in range(3):
    T.deal(T.venue(CO, 100 + 60 * n, 0, f"Bean Bar {n}", oh="Mo-Su 07:00-23:00"), f"Wednesday: ${2 + n} coffee", dayparts=("breakfast",),
           cats=("coffee",), start="07:00", end="11:00", days=[2], deal_type="price_point", tag_items=("coffee",),
           items=[{"name": "coffee", "price": 2 + n}])
ID_MENU = T.deal(T.venue(CO, 150, 80, "Plain Cup", oh="Mo-Su 07:00-23:00"), "$4 Drip coffee", dayparts=("breakfast", "lunch", "dinner"),
                 cats=("coffee",), start=None, end=None, deal_type="price_point",
                 basis=("menu_price", "days_unstated", "hours_unstated"), tag_items=("coffee",),
                 items=[{"name": "drip coffee", "price": 4}], price=4, summary="Drip coffee: $4 on the menu.")
T.con.commit()


def ask(q, **kw):
    return S.search(*KS, when=AT, intent=q, radius_m=1600, limit=25, **kw)


ALL = list(Q.RELATIONS)              # every relation an ask in words takes (the typed default is exact + narrower)


def typed(**kw):
    return V.query_deals({"near": NEAR, "at": AT, "radius_m": 1600, "limit": 25, **kw})


def ids(r, k="deals"):
    return [x["id"] for x in r.get(k) or []]


def test_validate_says_what_is_wrong_in_words():
    q = Q.validate({"near": {"lat": "38.0", "lon": -97}, "dish": "Cheeseburger, taco", "relation": ["narrower", "exact"],
                    "max_price": "10", "tier": ["stated", "confirmed"], "style": ["cheap"], "limit": "5",
                    "exclude": {"dish": ["pizza"], "diet": ["vegan"], "venue": ["node/1"]}, "everyday": "include"})
    assert q == {"near": {"lat": 38.0, "lon": -97.0}, "dish": ["cheeseburger", "taco"], "relation": ["exact", "narrower"],
                 "max_price": 10.0, "exclude": {"dish": ["pizza"], "cuisine": ["vegan"], "venue": ["node/1"]},
                 "style": ["cheap"], "limit": 5}, q
    assert Q.validate(q) == q, "a normalised query validates to itself"
    assert Q.validate({"near": {"place": " East Village "}}) == {"near": {"place": "East Village"}}
    for bad, want in (
            ("tacos", "JSON object"), ({}, "near is required"), ({"near": {}}, "near is required"),
            ({"near": {"lat": 38}}, "both lat and lon"), ({"near": {"lat": 99, "lon": 0}}, "near.lat is between"),
            ({"near": {"lat": 38, "lon": -97, "radius_m": 500}}, "radius_m is a key of the query"),
            ({"near": NEAR, "dishes": ["taco"]}, "Did you mean dish?"),
            ({"near": NEAR, "q": "tacos"}, "Words go to deals_near_me"),
            ({"near": NEAR, "dish": ["cheezburger"]}, "closest: cheeseburger"),
            ({"near": NEAR, "dish": ["zzzz"]}, "section=dishes"),
            ({"near": NEAR, "cuisine": ["vegan"]}, "unknown cuisine id"),
            ({"near": NEAR, "daypart": ["teatime"]}, "happy_hour"),
            ({"near": NEAR, "relation": ["exact"]}, "it needs dish"),
            ({"near": NEAR, "dish": ["taco"], "relation": ["same"]}, "one of exact, narrower"),
            ({"near": NEAR, "max_price": -1}, "max_price is between"), ({"near": NEAR, "max_price": True}, "is a number"),
            ({"near": NEAR, "max_price_strict": True}, "goes with max_price"),
            ({"near": NEAR, "tier": ["gold"]}, "one of confirmed, stated"),
            ({"near": NEAR, "exclude": ["pizza"]}, "exclude is an object"),
            ({"near": NEAR, "exclude": {"dishes": ["pizza"]}}, "its keys are dish"),
            ({"near": NEAR, "limit": 26}, "limit is between 1 and 25"), ({"near": NEAR, "limit": 2.5}, "whole number"),
            ({"near": NEAR, "dish": ["taco"] * 13}, "at most 12"), ({"near": NEAR, "venue": [7]}, "plain strings"),
            ({"near": NEAR, "dish": ["slider sandwich"], "filling": {"taco": "pork"}}, "not in dish"),
            ({"near": NEAR, "dish": ["taco"], "filling": {"taco": "pork"}}, "differ by filling"),
            ({"near": NEAR, "open_only": "maybe"}, "true or false"), ({"near": NEAR, "everyday": "never"}, "everyday is"),
            ({"near": NEAR, "at": 5}, "at is a time")):
        got = raises(Q.validate, bad)
        assert got and want in got, (bad, got)
        assert "Traceback" not in got and "SELECT" not in got
    # the schema an agent reads names every key validate takes, and every enumeration is the vocabulary's own
    sch = Q.schema()
    assert set(sch["keys"]) == set(Q.KEYS) and sch["keys"]["near"]["required"] is True
    assert sch["keys"]["relation"]["ids"] == list(Q.RELATIONS) and "happy_hour" in sch["keys"]["daypart"]["ids"]
    d = O.describe()
    assert set(d["query"]["keys"]) == set(Q.KEYS) and d["query"]["keys"]["cuisine"]["ids_in"] == "facets.cuisine"
    assert "ids" not in d["query"]["keys"]["cuisine"] and "mexican" in d["facets"]["cuisine"]
    assert next(f for f in d["functions"] if f["id"] == "deals_on_at")["exposed_as"].startswith("MCP query_deals")


def test_a_typed_query_is_the_intent_the_words_were_read_into():
    """from_intent(parse(words)) -> validate -> to_intent gives the parser's own dict back (every key the ranker
    reads), so the typed tool and the ask run one reading."""
    now = datetime(2026, 12, 1, 17, 0)
    same = ("items", "cuisines", "categories", "dayparts", "daypart_source", "max_price", "max_price_strict", "cheap",
            "channels", "deal_types", "audiences", "quick", "sit_down", "group", "couple", "by_slice", "deal_words", "meal",
            "mode", "exclude", "fillings")
    for words in ("cheeseburger", "tacos under $10", "vegan burger", "happy hour", "cheap lunch", "half price wine",
                  "slice of pizza", "pulled pork sliders", "sushi for delivery", "kids eat free", "bogo burritos",
                  "brunch for two", "something quick for lunch", "dinner for the family", "anything but sushi",
                  "tacos but not fish", "gluten free pizza up to $15", "student discount", "late night food",
                  "margarita deals", "oysters and wine", "date night italian", "mexican", "coffee", "dessert", "",
                  "breakfast burrito specials", "ipa", "wings under 12 bucks", "no bars"):
        p = I.parse(words, now)
        q = Q.from_intent(p, 38.0, -97.0)
        assert Q.validate(json.loads(json.dumps(q))) == q, (words, q)
        back = Q.to_intent(q, now)
        diff = {k: (p.get(k), back.get(k)) for k in same if p.get(k) != back.get(k)}
        assert not diff, (words, q, diff)
    q = Q.from_intent(I.parse("vegan burger under $10", now), 38.0, -97.0, radius_m=800, limit=5, everyday="exclude",
                      not_brands={"mcdonalds"}, venues={"node/9"})
    assert q == {"near": {"lat": 38.0, "lon": -97.0}, "radius_m": 800, "dish": ["burger"], "relation": ALL,
                 "diet": ["vegan"], "max_price": 10.0, "max_price_strict": True, "venue": ["node/9"],
                 "exclude": {"brand": ["mcdonalds"]}, "everyday": "exclude", "limit": 5}, q
    # a typed dish with no relation is the dish itself; an ask's query says outright that it takes more
    assert Q.validate({"near": NEAR, "dish": ["burger"]})["relation"] == ["exact", "narrower"]
    assert "relation" not in Q.validate({"near": NEAR, "cuisine": ["mexican"]})


def test_an_ask_says_its_typed_query_and_the_query_returns_its_rows():
    """understood.query is the ask's reading; sent to query_deals it returns every row the ask returned, and the
    rows the ask set aside (not on then) with them: the typed query is a filter over the same reading, read in the
    engine's paging order with no first-page curation."""
    for words in ("cheeseburger", "burger", "cheeseburger under $8", "happy hour", "beer", "", "late night food",
                  "cheeseburger not tap co", "oysters"):
        r = ask(words)
        q = r["understood"]["query"]
        assert q["near"] == NEAR and q["radius_m"] == 1600 and q["limit"] == 25 and q["at"].startswith(AT[:16]), (words, q)
        t = V.query_deals(q)
        mine = set(ids(r)) | set(ids(r, "chains"))
        theirs = set(ids(t)) | set(ids(t, "chains"))
        aside = {a["id"] for a in r.get("alternatives") or []} | {a["id"] for a in r.get("also") or []}
        assert mine <= theirs and theirs - mine <= aside | {ID_WED, ID_WED2}, (words, q, sorted(mine), sorted(theirs))
        assert t["query"] == q, (words, t["query"], q)
        for k in ("also", "alternatives", "nearby_other", "places", "nearby_venues", "again", "farther"):
            assert k not in t, (words, k)
    # an ask sets a row that is not on then aside as an alternative; the typed query keeps it in `deals` with its
    # `when` (review of step 3: it was dropped, and the answer said nothing fits)
    r = ask("oysters")
    assert ids(r) == [] and [a["id"] for a in r["alternatives"]] == [ID_WED], (ids(r), r.get("alternatives"))
    t = V.query_deals(r["understood"]["query"])
    assert ids(t) == [ID_WED] and t["deals"][0]["when"]["status"] not in V.ON_STATUS, t["deals"]
    assert ask("cheeseburger", everyday="exclude")["understood"]["query"]["everyday"] == "exclude"
    q = ask("cheeseburger")["understood"]["query"]
    assert {k: v for k, v in q.items() if k not in ("near", "radius_m", "limit", "at")} == {"dish": ["cheeseburger"], "relation": ALL}, q
    q = ask("cheeseburger not tap co")["understood"]["query"]
    assert q["exclude"] == {"brand": ["tapco"]} and ID_B not in ids(V.query_deals(q)), q
    # what the caller did not set is not in the query, so sending it again later means the same ask then
    bare = S.search(*KS, intent="cheeseburger", _now=AT)["understood"]["query"]
    assert bare == {"near": NEAR, "dish": ["cheeseburger"], "relation": ALL}, bare
    # a paged ask says which rows were shown, so its query is that page
    first = S.search(*KS, when=AT, intent="cheeseburger", radius_m=1600, limit=1)
    second = S.search(*KS, when=AT, intent="cheeseburger", radius_m=1600, limit=1, exclude=first["next"]["exclude"])
    q2 = second["understood"]["query"]
    assert q2["exclude_ids"] == first["next"]["exclude"] and ids(V.query_deals(q2)) == ids(second) != ids(first), q2
    # a venue the words name is the venue's id
    named = ask("patty pub")["understood"]["query"]
    assert named.get("venue") == [V_PUB], named
    assert ids(V.query_deals(named)) == [ID_CB]
    # an ask that names a venue shows its rows whatever else the words say, and so does its query (review 2)
    r = ask("patty pub drinks")
    assert ids(r)[:1] == [ID_CB] and "category" not in r["understood"]["query"] and r["understood"]["query"]["venue"] == [V_PUB]


def test_typed_filters_return_only_what_fits():
    # a typed dish is the dish itself (exact or narrower); the broader one an ask also takes is asked for outright
    strict = typed(dish=["cheeseburger"])
    assert set(ids(strict)) == {ID_CB, ID_LATE} and strict["query"]["relation"] == ["exact", "narrower"], (ids(strict), strict["query"])
    r = typed(dish=["cheeseburger"], relation=ALL)
    assert ids(r)[:1] == [ID_CB] and set(ids(r)) == {ID_CB, ID_B, ID_LATE}, (ids(r), r["say"])
    assert ID_REP not in {d["deal_id"] for d in S.read_graph(*KS, 1600)[1]}, "a row the search does not serve"
    rel = {d["id"]: d["match"]["relation"] for d in r["deals"]}
    assert rel == {ID_CB: "exact", ID_B: "broader", ID_LATE: "exact"}, rel
    assert "also" not in r and "alternatives" not in r and "nearby_other" not in r and "places" not in r
    # relation: the dish itself, never the broader one an ask would add
    assert set(ids(typed(dish=["cheeseburger"], relation=["exact", "narrower"]))) == {ID_CB, ID_LATE}
    assert ids(typed(dish=["cheeseburger"], relation=["broader"])) == [ID_B]
    # open at the moment asked
    on = typed(dish=["cheeseburger"], relation=ALL, open_only=True)
    assert ids(on) == [ID_CB], "a lead whose times are not confirmed is never on"
    assert all(d["when"]["status"] in ("on_now", "on_then") for d in on["deals"])
    # every row of a venue, whatever its hour or day (review of step 3: a venue's rows that were not on were lost)
    assert ids(typed(venue=[V_OWL])) == [ID_LATE] and set(ids(typed(venue=[V_WED]))) == {ID_WED, ID_WED2}
    # ... and a venue's second row is reached at any page size (review 2: rows of a shown venue or chain were lost)
    q, got = {"near": NEAR, "at": AT, "radius_m": 1600, "venue": [V_WED], "limit": 1}, []
    while q and len(got) < 5:
        page = V.query_deals(q)
        got += ids(page)
        q = page.get("next")
    assert sorted(got) == sorted([ID_WED, ID_WED2]), got
    assert ids(typed(venue=[V_WED], open_only=True)) == [] and ids(typed(venue=[V_OWL, V_WED], tier=["confirmed"])) != []
    # best mode (a drinks ask) takes the same filters
    beer = typed(dish=["beer"], relation=ALL)
    assert beer.get("mode") != "find" and set(ids(beer)) == {ID_B, ID_BEER}, (beer.get("mode"), ids(beer))
    rel = {d["id"]: (d.get("match") or {}).get("relation") for d in beer["deals"]}
    assert rel[ID_B] == "exact" and rel[ID_BEER] == "narrower", rel
    assert ids(typed(dish=["beer"], relation=["exact"])) == [ID_B] and ids(typed(dish=["beer"], relation=["narrower"])) == [ID_BEER]
    assert ids(typed(dish=["beer"], open_only=True)) == [ID_BEER], "the stated burger-and-beer row is a lead"
    assert ids(typed(dish=["beer"], tier=["stated"])) == [ID_B]
    late = T.on_weekday(KS, 1, 22, 30)
    assert ids(V.query_deals({"near": NEAR, "at": late, "radius_m": 1600, "dish": ["cheeseburger"], "open_only": True,
                              "relation": ["exact"]})) == [ID_LATE]
    # tier and trust
    assert set(ids(typed(dish=["cheeseburger"], tier=["confirmed"]))) == {ID_CB, ID_LATE}
    assert set(ids(typed(dish=["cheeseburger"], relation=ALL, tier=["stated"]))) == {ID_B}
    assert ids(typed(dish=["cheeseburger"], trust=["reported"])) == [] and ids(typed(trust=["corroborated", "reported"])) == []
    assert set(ids(typed(dish=["cheeseburger"], relation=ALL, trust=["confirmed"]))) == {ID_CB, ID_B, ID_LATE}
    # price cap, inclusive unless strict
    assert set(ids(typed(dish=["cheeseburger"], relation=["exact"], max_price=9))) == {ID_CB, ID_LATE}
    assert set(ids(typed(dish=["cheeseburger"], relation=["exact"], max_price=9, max_price_strict=True))) == {ID_LATE}
    # only these places or chains; never these
    assert ids(typed(venue=[V_PUB])) == [ID_CB] and ids(typed(brand=["tapco"])) == [ID_B]
    assert set(ids(typed(venue=[V_PUB], brand=["tapco"]))) == {ID_CB, ID_B}
    assert ids(typed(dish=["cheeseburger"], venue=[V_DRAFT])) == []
    out = typed(dish=["cheeseburger"], relation=ALL, exclude={"venue": [V_PUB], "brand": ["tapco"]})
    assert set(ids(out)) == {ID_LATE}, ids(out)
    # a dish no row may offer at all; a category; several filters at once
    assert ID_B not in ids(typed(category=["food"], exclude={"offers": ["burger"]}))
    assert ids(typed(dish=["beer"], exclude={"venue": [V_TAP]})) == [ID_BEER]
    both = typed(dish=["cheeseburger"], relation=["exact"], tier=["confirmed"], open_only=True, max_price=10)
    assert ids(both) == [ID_CB] and both["query"]["relation"] == ["exact"] and both["query"]["tier"] == ["confirmed"]
    # nothing fits: an empty list and a plain sentence, never the area's other deals
    none = typed(dish=["ramen"])
    assert none["deals"] == [] and none["say"].startswith("No stored offer fits this query within 1.6 km"), none["say"]
    assert "next" not in none and [(o["type"], o["id"]) for o in none["objects"]] == [("Dish", "ramen")]
    # nothing beyond the circle is added (an ask would look farther: the far ring)
    assert ids(typed(dish=["cheeseburger"], radius_m=120)) == [ID_CB] and ids(typed(dish=["beer"], radius_m=120)) == []


def test_typed_answer_carries_objects_links_and_next():
    r = V.query_deals({"near": NEAR, "at": AT, "radius_m": 1600, "dish": ["cheeseburger"], "relation": ALL, "limit": 2})
    assert len(r["deals"]) == 2 and r["say"].startswith("The first 2 offers that fit within 1.6 km") and "(more: next)" in r["say"]
    assert typed(dish=["cheeseburger"], relation=ALL)["say"].startswith("3 offers fit within 1.6 km")
    assert r["location"]["radius_m"] == 1600 and r["coverage"]["status"] and r["data_note"] and r["attribution"]
    by = {(o["type"], o["id"]): o for o in r["objects"]}
    for d in r["deals"]:
        deal, venue = by[("Deal", d["id"])], by[("Venue", d["venue"]["ref"]["id"])]
        assert deal["served"] is True and deal["provenance"]["as_of"] and deal["provenance"]["attribution"].startswith("http")
        assert deal["properties"]["venue_id"] == venue["id"] and venue["provenance"]["attribution"] == "osm"
        assert "links" not in deal
        assert {"link": "at_venue", "from": d["ref"], "to": d["venue"]["ref"]} in r["links"]
        assert O.get_object("Deal", d["id"])["title"] == deal["title"]
    assert ("Dish", "cheeseburger") in by
    offers = [l for l in r["links"] if l["link"] == "offers"]
    assert {(l["from"]["id"], l["to"]["id"]) for l in offers} == O.linked_pairs(
        "offers", [(l["from"]["id"], l["to"]["id"]) for l in offers]), "every stated link is a stored one"
    assert O.linked_pairs("offers", [(ID_CB, "ramen")]) == set()
    assert {(l["from"]["id"], l["to"]["id"], l["relation"]) for l in offers} <= {
        (ID_CB, "cheeseburger", "exact"), (ID_B, "burger", "broader"), (ID_LATE, "cheeseburger", "exact")} \
        and len(offers) == 2
    if ID_B in ids(r):                      # the chain branch: its Brand object and the link to it
        assert ("Brand", "tapco") in by
        assert {"link": "branch_of", "from": {"type": "Venue", "id": V_TAP}, "to": {"type": "Brand", "id": "tapco"}} in r["links"]
    # next is the query for the next page: the same query with what was shown excluded, the circle pinned
    nxt = r["next"]
    assert nxt["dish"] == ["cheeseburger"] and nxt["radius_m"] == 1600 and len(nxt["exclude_ids"]) == 2 and nxt["limit"] == 2
    seen = set(ids(r))
    for _ in range(4):
        page = V.query_deals(nxt)
        assert not seen & set(ids(page)), "no row twice"
        seen |= set(ids(page))
        if "next" not in page:
            break
        nxt = page["next"]
    assert seen == {ID_CB, ID_B, ID_LATE}, seen
    # filters judged after ranking (relation, open_only, exclude.offers): `next` only when the next page holds a row
    for extra, want in (({"relation": ["broader"]}, [ID_B]), ({"relation": ["exact"]}, [ID_CB, ID_LATE]),
                        ({"open_only": True}, [ID_CB]), ({"exclude": {"offers": ["beer"]}}, [ID_CB, ID_LATE])):
        q, got, pages = {"near": NEAR, "at": AT, "radius_m": 1600, "dish": ["cheeseburger"], "limit": 1, **extra}, [], 0
        while q and pages < 6:
            page = V.query_deals(q)
            pages += 1
            assert page["deals"], ("never a page with no row", extra, pages, page["say"])
            got += ids(page)
            q = page.get("next")
        assert sorted(got) == sorted(want) and pages == len(want), (extra, got, pages)
    done = V.query_deals({"near": NEAR, "at": AT, "radius_m": 1600, "dish": ["cheeseburger"], "exclude_ids": [ID_CB, ID_B, ID_LATE]})
    assert done["deals"] == [] and done["say"] == "No more offers fit this query: that is all of them." and "next" not in done
    second = V.query_deals(V.query_deals({"near": NEAR, "at": AT, "radius_m": 1600, "dish": ["cheeseburger"], "limit": 1})["next"])
    assert second["say"].startswith("1 more offer that fits"), second["say"]
    # a chain of pages reads at most TYPED_MAX_READ rows of a circle (the engine remembers 600 shown ids: past that
    # rows would come round again); the answer then says it is cut, offers no `next`, and a longer list is refused
    cap = V.TYPED_MAX_READ
    V.TYPED_MAX_READ = 2
    try:
        cut = V.query_deals({"near": NEAR, "at": AT, "radius_m": 1600, "limit": 2})
        assert len(cut["deals"]) == 2 and "next" not in cut and cut["truncated"]["rows_read"] == 2, cut.get("truncated")
        assert "rows end here" in cut["say"] and "Narrow it" in cut["say"], cut["say"]
        got = raises(V.query_deals, {"near": NEAR, "exclude_ids": [ID_CB, ID_B]})
        assert got and "pages through at most 2 rows" in got, got
    finally:
        V.TYPED_MAX_READ = cap
    assert "truncated" not in typed()
    # a place by name resolves as place= does (the built-in gazetteer; no network here)
    r = V.query_deals({"near": {"place": "East Village, New York"}, "dish": ["cheeseburger"]})
    assert r["location"]["label"] and r["query"]["near"].keys() == {"lat", "lon"}
    assert Q.MAX_EXCLUDE_IDS == S.MAX_EXCLUDE, "a next of this tool is never refused by the tool"
    many = V.query_deals({"near": NEAR, "at": AT, "dish": ["cheeseburger"], "exclude_ids": [f"{n:08x}" for n in range(450)]})
    assert len(many["query"]["exclude_ids"]) == 450 and set(ids(many)) == {ID_CB, ID_LATE}
    huge = int("9" * 400)
    for bad in ({"near": {"place": "near me"}}, {"near": {"place": "<script>"}}, "{not json", {"near": NEAR, "at": "32 o'clock"},
                {"near": NEAR, "dish": ["nope"]}, None, 7, "x" * 13000, {"near": NEAR, "radius_m": huge},
                {"near": NEAR, "max_price": huge}, {"near": NEAR, "limit": huge}, {"near": {"lat": huge, "lon": 1}},
                {"near": NEAR, "exclude_ids": ["not-an-id"]}, "[" * 100000):
        got = raises(V.query_deals, bad)
        assert got and "Traceback" not in got, (bad, got)


def test_unread_words_come_with_the_nearest_ids():
    h = Q.hints("chimichangaz burito like")
    assert h["unread"] == ["chimichangaz", "burito"], h
    assert {"facet": "dish", "id": "chimichanga"} in h["candidates"]["chimichangaz"]
    assert {"facet": "dish", "id": "burrito"} in h["candidates"]["burito"] and "describe_ontology" in h["next"]
    assert Q.hints("") is None and Q.hints(None) is None and Q.hints("like 12 a") is None
    assert "candidates" not in Q.hints("xyzzyq")
    r = ask("cheeseburger xyzzyq")
    u = r["understood"]
    assert u.get("unread") and u["hints"]["unread"] == ["xyzzyq"], u
    assert u["query"]["dish"] == ["cheeseburger"], "what was read is still the query"
    assert "hints" not in ask("cheeseburger")["understood"]


def test_tool_and_endpoint():
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from dealfinder import mcp_server as M, web

    def call(args):
        got = asyncio.run(M.mcp.call_tool("query_deals", args))
        return got, (got.content if hasattr(got, "content") else got[0])[0].text

    tools = {t.name: t for t in M.mcp._tool_manager.list_tools()}      # (callable; not listed since plan PR 13)
    assert tools["query_deals"].annotations.read_only_hint is True
    q = {"near": NEAR, "at": AT, "radius_m": 1600, "dish": ["cheeseburger"], "relation": ["exact"], "tier": ["confirmed"]}
    got, text = call({"query": q})
    body = json.loads(text)
    assert not got.is_error and set(ids(body)) == {ID_CB, ID_LATE} and body["query"]["dish"] == ["cheeseburger"]
    assert set(ids(json.loads(call({"query": json.dumps(q)})[1]))) == {ID_CB, ID_LATE}        # a JSON string too
    for bad in ({}, {"query": {"near": NEAR, "dish": ["zzzz"]}}, {"query": "tacos"}, {"q": "tacos"},
                {"query": {"near": {"place": "Springfield"}}}):
        got, text = call(bad)
        assert got.is_error and "Traceback" not in text and "Error executing tool" not in text, (bad, text)
    with TestClient(Starlette(routes=[Route("/v2/query", web.api_v2_query)])) as c:
        r = c.get("/v2/query?query=" + quote(json.dumps({**q, "limit": 1})))
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        page = r.json()
        assert len(page["deals"]) == 1 and page["next"]["exclude_ids"] and page["next_url"].startswith(web.BASE + "/v2/query?query=")
        nxt = c.get(page["next_url"].split(web.BASE)[1]).json()
        assert set(ids(page)) | set(ids(nxt)) == {ID_CB, ID_LATE} and "next" not in nxt
        for bad, err in (("/v2/query", "bad_input"), ("/v2/query?query=tacos", "bad_input"),
                         ("/v2/query?query=" + quote(json.dumps({"near": NEAR, "dishes": ["taco"]})), "bad_query"),
                         ("/v2/query?dish=taco", "unknown_parameter")):
            r = c.get(bad)
            assert r.status_code == 400 and r.json()["error"] == err, (bad, r.text)


def test_menu_price_is_not_lost_behind_rows_set_aside():
    """(review of step 3) With menu prices last, a small page of an ask whose only offers are on another day was
    those rows, all set aside as alternatives, and an empty `deals` with no `next`: the menu price that main
    returned was cut off. The page is refilled with what follows the rows that left it."""
    import os
    w = T.on_weekday(CO, 1, 9)                    # Tuesday 9am: the Wednesday offers are another day's
    os.environ["ATLAS_MENU_SPLIT"] = "0"          # (the menu-price group in `deals`: the split switched off)
    try:
        for limit in (2, 3, None):
            r = S.search(*CO, when=w, intent="coffee", radius_m=1600, **({"limit": limit} if limit else {}))
            assert ids(r) == [ID_MENU] and r["deals"][0]["menu_price"] is True, (limit, ids(r), r["say"])
            assert r.get("alternatives") and all(a.get("alt") == "next_on" and "coffee" in a["title"] for a in r["alternatives"])
        # the typed query keeps all four, the offers first and the menu price last, marked
        t = V.query_deals({"near": {"lat": CO[0], "lon": CO[1]}, "at": w, "radius_m": 1600, "dish": ["coffee"]})
        assert len(t["deals"]) == 4 and ids(t)[-1] == ID_MENU and [d.get("menu_price") for d in t["deals"]] == [None, None, None, True]
    finally:
        os.environ.pop("ATLAS_MENU_SPLIT")
    # (2026-12-07, owner decision 2) with the split on, a $4 drip coffee is a single item under $5: it stays a deal, an
    # everyday price (never flagged a menu price), and leads the page
    r = S.search(*CO, when=w, intent="coffee", radius_m=1600)
    d0 = r["deals"][0]
    assert d0["id"] == ID_MENU and d0["group"] == "everyday" and not d0.get("menu_price") and \
        d0.get("deal_class") in (None, "everyday_price") and not r.get("menu_prices"), (ids(r), d0)


def test_public_server_does_not_advertise_the_typed_tool():
    """The tool and route are not on a public server; nothing it serves may point an agent at them."""
    import os
    os.environ["DEALFINDER_PUBLIC"] = "1"
    try:
        d = O.describe()
        assert d["query"]["tool"] is None and "returns" not in d["query"] and "query_deals" not in json.dumps(d), d["query"]["note"]
        assert set(d["query"]["keys"]) == set(Q.KEYS), "understood.query is still described"
        u = ask("cheeseburger xyzzyq")["understood"]
        assert u["query"]["dish"] == ["cheeseburger"] and "query_deals" not in json.dumps(u["hints"]), u["hints"]
    finally:
        os.environ.pop("DEALFINDER_PUBLIC")
    assert "query_deals" in json.dumps(O.describe()) and "query_deals" in ask("cheeseburger xyzzyq")["understood"]["hints"]["next"]


def test_a_typed_query_changes_no_natural_language_answer():
    """`_typed` is None for every ask in words: the same rows whether or not this module is ever called."""
    import time
    before = ask("cheeseburger")
    time.sleep(1.0 - time.time() % 1.0 + 0.01)       # (2026-12-09) cross a second boundary on purpose: no answer
    typed(dish=["cheeseburger"], relation=["exact"], tier=["confirmed"], venue=[V_PUB])    # field may read the clock
    after = ask("cheeseburger")
    assert json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
    assert set(ids(before)) == {ID_CB, ID_B, ID_LATE}


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
