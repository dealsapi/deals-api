#!/usr/bin/env python3
"""deals_near, the location-first tool (public.deals_near_v2, MCP deals_near; docs/GRAPH-ARCHITECTURE.md section 4,
plan PR 13). Offline: the fixtures and stubs of test_search.py (a temp graph DB, no network, no model), plus one small
area of its own.

  .venv/bin/python tests/atlas/test_deals_near.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import intent, ontology, store  # noqa: E402

S = T.S
HERE = (37.2000, -93.3000)           # an area of this file's own
NEAR = {"lat": HERE[0], "lon": HERE[1]}
AT = T.on_weekday(HERE, 1, 17)       # the coming Tuesday, 5pm, on the place's clock

V_BURG = T.venue(HERE, 100, 0, "Patty Place", amenity="restaurant", cuisine="american", website="https://patty.example")
ID_BURG = T.deal(V_BURG, "$9 cheeseburger and fries", dayparts=("dinner",), cats=("food",), start="11:00", end="22:00",
                 deal_type="price_point", items=[{"name": "cheeseburger and fries", "price": 9}])
V_THAI = T.venue(HERE, -120, 80, "Siam Garden", amenity="restaurant", cuisine="thai", website="https://siam.example")
ID_THAI = T.deal(V_THAI, "$12 pad thai lunch", dayparts=("lunch",), cats=("food",), start="11:00", end="22:00",
                 deal_type="price_point", items=[{"name": "pad thai", "price": 12}])
V_NOC = T.venue(HERE, 150, -150, "Corner Kitchen", amenity="restaurant", website="https://corner.example")
ID_NOC = T.deal(V_NOC, "$10 lunch special", dayparts=("lunch",), cats=("food",), start="11:00", end="22:00",
                deal_type="price_point", items=[{"name": "lunch special", "price": 10}])
V_BAR = T.venue(HERE, -200, -100, "Tap Room", amenity="bar", website="https://taproom.example")
ID_MIN = T.deal(V_BAR, "$5 drafts with a $20 minimum", gates=("min_spend",), start="15:00", end="18:00",
                items=[{"name": "drafts", "price": 5}])
ID_HH = T.deal(V_BAR, "$4 wells and $6 wine", start="16:00", end="19:00", items=[{"name": "wells", "price": 4}])
# (plan PR 14) a social hour stored as `special`, a late-night price point stored as `price_point`, a lunch combo
KIND = (37.6000, -93.9000)
V_LOUNGE = T.venue(KIND, 100, 100, "Velvet Lounge", amenity="bar", website="https://velvet.example")
ID_SOCIAL = T.deal(V_LOUNGE, "Social hour: $6 wines and $7 cocktails", dayparts=(), deal_type="special", start="16:00",
                   end="18:00", items=[{"name": "wines", "price": 6}, {"name": "cocktails", "price": 7}])
V_NIGHT = T.venue(KIND, -100, 100, "Owl Bar", amenity="bar", website="https://owl.example")
ID_LATEPP = T.deal(V_NIGHT, "10after10: $10 cocktails", dayparts=(), deal_type="price_point", start="22:00", end="23:59",
                   items=[{"name": "cocktails", "price": 10}])
V_DELI = T.venue(KIND, 100, -100, "Midday Deli", amenity="restaurant", website="https://deli.example")
ID_LUNCH = T.deal(V_DELI, "Lunch combo: sandwich and soda $9", dayparts=("lunch",), cats=("food",), deal_type="combo",
                  start="11:00", end="14:00", items=[{"name": "sandwich and soda", "price": 9}])
V_BOGO = T.venue(KIND, -100, -100, "Two Taps", amenity="bar", website="https://twotaps.example")
ID_BOGO = T.deal(V_BOGO, "Buy one get one free drafts", dayparts=(), deal_type="bogo", start="12:00", end="15:00",
                 items=[{"name": "drafts"}])
for did in (ID_BURG, ID_THAI, ID_NOC, ID_MIN, ID_HH, ID_SOCIAL, ID_LATEPP, ID_LUNCH, ID_BOGO):
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (did, T.store.now_iso(), T.store.now_iso()))
T.con.commit()


def test_an_allergy_word_is_answered_never_dropped_in_silence():
    for run in (lambda q: V.deals_near_v2(near=NEAR, q=q, at=AT), lambda q: V.deals_near(lat=HERE[0], lon=HERE[1], q=q, when=AT)):
        plain, out = run("dinner"), run("dairy free dinner")
        assert out["say"].startswith("None of these deals is said to be dairy free; deals that name dairy, or a dish usually made with it, are left out."), out["say"]
        rows = [d for k in ("deals", "chains", "also") for d in out.get(k) or []]
        assert rows and all("not said to be dairy free" in d["label"] and d["not_said"] for d in rows)
        assert ID_BURG[:8] in str(plain["deals"]) and ID_BURG[:8] not in str(rows)          # the cheeseburger
        assert not out.get("match") and "diet_note" not in plain
        odd = run("allergic to pad thai dinner"), run("dinner, nickel allergy")
        assert ID_THAI[:8] not in str(odd[0].get("deals")) and "pad thai free" in odd[0]["say"], odd[0]["say"]
        assert odd[1]["say"].startswith("We could not check these deals for nickel.") and odd[1]["deals"][0]["not_said"]
    n = V.deals_near_v2(near=NEAR, q="dairy free dinner", at=AT, limit=1)
    assert n["next"]["q"] == "dairy free dinner"                                            # page 2 says it too
    assert "not said to be dairy free" in V.deals_near_v2(next_=n["next"])["deals"][0]["label"]


def test_asking_for_something_else_is_told_we_only_hold_food_and_drink():
    """(plan S5) first in `say`, on both entries; the rows are those of the same ask without it. A food ask, a venue's name
    and a place named with the subject are not told."""
    off = ("free museum days", "free museum days in New York", "haircut specials", "zoo tickets", "cheap oil change",
           "gym membership deals", "where can I get a cheap pedicure", "theater tickets for Saturday", "airfare to Denver",
           "amusement park discounts")
    food = ("lunch near the Museum of Modern Art", "happy hour in the Museum District, Houston", "brunch at the zoo",
            "bowling alley food specials", "kids eat free", "free coffee", "Zoo Bar", "Museum Cafe", "Cafe Sevilla", "", None,
            "museum days and lunch deals", "tacos under $10", "family deal", "Taco Bell", "cheap dinner for two tonight",
            "free food near me", "drinks at the Hotel Congress", "Hotel Zaza", "pizza deals near Bowling Green", "date night",
            "bowling deals near me", "cheap hotels in Chicago", "discount movie tickets tonight")     # (we hold some of these)
    now = datetime.now(timezone.utc)
    for q in off:
        assert intent.off_topic(q, now), q
    for q in food:
        assert not intent.off_topic(q, now), q
    assert not intent.off_topic("Sudsy's car wash", now, "Sudsy's Car Wash")      # a place of that name, asked for
    for run in (lambda q: V.deals_near_v2(near=NEAR, q=q, at=AT), lambda q: V.deals_near(lat=HERE[0], lon=HERE[1], q=q, when=AT)):
        ids = lambda out: [d["id"] for k in ("deals", "chains", "also") for d in out.get(k) or []]
        out, zoo = run("haircut specials"), run("zoo tickets")
        for o in (out, zoo):
            assert o["say"].startswith(intent.NOT_FOOD_SAY) and o["say"].count(intent.NOT_FOOD_SAY) == 1, o["say"]
            assert "No venue called" not in o["say"], o["say"]
        assert ids(out) == ids(zoo) and ids(out)
        assert intent.NOT_FOOD_SAY not in run("lunch")["say"]


def test_a_page_joined_from_several_engine_answers_is_near_first_as_a_whole():
    """(#557) with on_now the engine is read again and again: a far row leading one answer stood above the next one's near
    rows. An asked radius keeps the engine's order."""
    real = S.search

    def search(*a, **k):
        out = real(*a, **k)
        d = (out["deals"] or [{}])[0]
        if d.get("id") == ID_HH:                 # an answer that leads with it holds only it, twelve miles away
            out = {**out, "deals": [{**d, "venue": {**d["venue"], "distance_m": 20000}}]}
        return out
    S.search = search
    try:
        got = []
        for k in ({}, {"radius_mi": 25}):
            ids = [d["id"] for d in V.deals_near_v2(near=NEAR, at=AT, filter={"on_now": True}, **k)["deals"]]
            assert len(ids) > 1, ids
            got.append(ids.index(ID_HH))
    finally:
        S.search = real
    assert got == [len(ids) - 1, 0], got


def test_a_diet_tag_copied_from_the_venue_never_makes_a_deal_fit():
    # the map says the place has gluten free food; its half-price pizza does not. Every way to ask, now and on another day
    here = (38.4000, -95.3000)
    v = T.venue(here, 100, 50, "Pizzeria Tag", amenity="restaurant", website="https://tag.example")
    at = T.on_weekday(here, 1, 17)
    ids_ = [T.deal(v, "Half-price pizza", cats=("food",), start="11:00", end="22:00"),
            T.deal(v, "$19 touchdown favorites", cats=("food",), days=[3], start="11:00", end="22:00")]
    T.con.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", [(i, "diet", x) for i in ids_ for x in ontology.DIETS] + [(i, "onto", "1") for i in ids_])
    T.con.commit()
    near_ = {"lat": here[0], "lon": here[1]}
    for diet in ontology.DIETS:
        outs = [V.deals_near_v2(near=near_, at=at, filter={"diet": [diet]}), V.deals_near_v2(near=near_, at=at, q="pizza", filter={"diet": [diet]}),
                V.deals_near_v2(near=near_, at=at, q=f"{diet} lunch"), V.deals_near_v2(near=near_, at=at, q=f"{diet} deals"),
                V.deals_near(lat=here[0], lon=here[1], q=f"{diet} dinner", when=at), V.query_deals({"near": near_, "diet": [diet], "at": at})]
        assert any(o.get("deals") for o in outs[:2]), diet
        for n, o in enumerate(outs):
            for k in ("deals", "chains", "also", "alternatives"):
                for d in o.get(k) or []:
                    assert f"the deal is not said to be {diet}" in d["label"], (diet, n, d)
            assert diet not in str([g["label"] for g in o.get("groups") or []]).lower(), (diet, n, o["groups"])
            said = o["say"].lower()
            assert re.match(rf"no(ne)? .*{diet}", said), (diet, n, said)
            assert not re.search(rf"(?<!be )(?<!no )(?<!known )\b{diet}\b(?! deals? (known|on))", said.split(". ", 1)[-1]), (diet, n, said)


def test_filter_audience_is_the_group_ask():
    here = (37.9000, -94.6000)
    v = [T.venue(here, 100 * i, 50, f"Group Place {i}", amenity="restaurant", website=f"https://g{i}.example") for i in range(4)]
    mil = {T.deal(v[0], "20% off for military members", gates=("military",), cats=("food",), start="11:00", end="22:00"),
           T.deal(v[1], "10% off for veterans on Sundays", gates=("military",), cats=("food",), days=[6], start="11:00", end="22:00")}
    teach = T.deal(v[2], "15% off for teachers", gates=("teacher",), cats=("food",), start="11:00", end="22:00")
    T.deal(v[3], "$9 cheeseburger", cats=("food",), start="11:00", end="22:00")
    for did in (*mil, teach):
        g = "teacher" if did == teach else "military"
        T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                      (did, T.store.now_iso(), T.store.now_iso()))
        T.con.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", [(did, "audience", g), (did, "onto", "1")])
    T.con.commit()
    at = {"near": {"lat": here[0], "lon": here[1]}, "at": T.on_weekday(here, 1, 17)}
    q, f = V.deals_near_v2(q="military discount", **at), V.deals_near_v2(filter={"audience": ["military"]}, **at)
    assert set(ids(q)) == set(ids(f)) == mil, (ids(q), ids(f))
    assert set(ids(V.deals_near_v2(filter={"audience": ["military", "teacher"]}, **at))) == mil | {teach}
    assert all("military only" in d["when"]["text"] for d in q["deals"])
    assert "app or rewards" not in q["say"] and "military" in q["say"].lower(), q["say"]
    # what is logged about the asks above names no group
    from dealfinder.atlas import search as S
    T.S.flush_writes()
    kept = " ".join(str(tuple(r)) for t in ("requests", "demand_cell", "seen") for r in T.con.execute(f"SELECT * FROM {t}")).lower()
    assert "milit" not in kept and "teacher" not in kept, kept
    msg = err(filter={"audience": ["plumbers"]}, **at)
    assert "plumbers" in msg and "first_responder" in msg, msg


def near(**kw):
    return V.deals_near_v2(**{"near": NEAR, "at": AT, **kw})


def ids(r, k="deals"):
    return [d["id"] for d in r.get(k) or []]


def err(**kw) -> str:
    try:
        V.deals_near_v2(**kw)
    except V.BadInput as e:
        return str(e)
    raise AssertionError(f"no error for {kw}")


def test_no_location_tells_the_agent_to_ask_the_user():
    for kw in ({}, {"near": {}}, {"near": None}, {"q": "tacos"}, {"near": {"lat": 1}}):
        msg = err(**kw)
        assert "ask the user" in msg.lower() or "both lat and lon" in msg, (kw, msg)
    assert "never guess" in err().lower() and "default city" in err()
    assert "near does not take flavour" in err(near={"flavour": "Austin"})
    assert "near is missing" in err(q="tacos") and "\"lat\"" in err(q="tacos")      # names the field, with its shape
    assert "locate" in err(near={"here": "abc"})


def test_open_ask_needs_only_near_and_filler_words_are_dropped():
    a, b = near(), near(q="food and drinks near me")
    assert ids(a) and ids(a) == ids(b)
    assert a["trace"]["tier"] == b["trace"]["tier"] == "rule"
    assert any("no wish" in x for x in b["trace"]["ignored"]) and "ignored" not in a["trace"]
    assert len(a["deals"]) <= 10
    for q in ("near me please", "drinks and food", "food & drink", "any good places around here"):
        assert V.open_words(q)[0] is None, q
    # (review of #194) the food-and-drink phrase is every category, but the rest of q keeps its meaning
    c = near(q="food and drink deals near me")
    assert any("every category" in x for x in c["trace"]["ignored"]), c["trace"]
    assert "category" not in (c["trace"]["query"] or {}) and c["trace"]["query"].get("style") == ["offers_only"], c["trace"]


def _wish(r) -> dict:
    return {k: v for k, v in (r.get("query") or {}).items() if k not in ("near", "radius_m", "limit", "exclude_ids")}


def test_every_filler_word_alone_is_an_open_ask_to_the_engine():
    """(review of #194) the filler list holds only words deals_near_me reads nothing from: each, sent alone, gets the
    same reading as no words at all."""
    base = _wish(V.deals_near(lat=HERE[0], lon=HERE[1], when=AT, limit=1).get("understood") or {})
    read = {w: _wish(V.deals_near(lat=HERE[0], lon=HERE[1], q=w, when=AT, limit=1).get("understood") or {})
            for w in sorted(V._FILLER)}
    bad = {w: r for w, r in read.items() if {k: v for k, v in r.items() if k != "at"} != {k: v for k, v in base.items() if k != "at"}}
    assert not bad, bad
    for q in ("specials", "discounts", "promo", "restaurants", "eat", "places to eat"):
        assert V.open_words(q) == (q, []), q
    # a word before the phrase that qualifies "food" keeps the whole q; punctuation alone is no q
    for q in ("bar food and drinks", "pub food & drinks", "fast food and drinks", "soul food and drinks"):
        assert V.open_words(q) == (q, []), (q, V.open_words(q))
    assert V.open_words("good food and drinks deals")[0] == "good deals"
    for q in ("food and drink!", "foods and drinks?", "food & drinks..."):
        assert V.open_words(q)[0] is None, (q, V.open_words(q))


def test_words_the_engine_reads_are_not_filler():
    """(review of #194, blocker) drink(s), food(s), deal(s), tonight, today and now were on the filler list, so "drink
    deals" lost category drinks and "deals tonight" was answered for now: each is read as deals_near_me reads it."""
    for q in ("drink deals", "drinks", "food deals", "deals", "deals tonight", "food deals tonight", "drinks tonight",
              "deals today", "deals now", "tonight"):
        assert V.open_words(q) == (q, []), q
        r = V.deals_near_v2(near=NEAR, q=q)
        old = V.deals_near(lat=HERE[0], lon=HERE[1], q=q, limit=10)
        assert "ignored" not in r["trace"], (q, r["trace"])
        assert _wish(r["trace"]) == _wish(old.get("understood") or {}), (q, _wish(r["trace"]), old.get("understood"))
    r = V.deals_near_v2(near=NEAR, q="drink deals", at=AT)
    assert r["trace"]["query"]["category"] == ["drinks"] and r["trace"]["query"]["style"] == ["offers_only"]
    assert ID_HH in ids(r) and ID_BURG not in ids(r) and ID_THAI not in ids(r), ids(r)
    # "tonight" is 19:00 on the place's clock; said from 17:00 (intent.MOMENT_NOW_WITHIN before it, 2026-12-14) up to
    # 6 h after it means now, so no `at` is read; so does "tonight" before the night ends (intent.NIGHT_ENDS_H)
    hour = int(V.deals_near(lat=HERE[0], lon=HERE[1], limit=1)["location"]["local_time"][11:13])
    evening = hour >= 17 or hour < intent.NIGHT_ENDS_H
    for q, cat in (("deals tonight", None), ("food deals tonight", ["food"])):
        for flt in (None, {"deal_kind": ["happy_hour"]}):
            r = V.deals_near_v2(near=NEAR, q=q, filter=flt)
            at = str(r["trace"]["query"].get("at"))
            assert ("T19:00" in at) != evening or (evening and at == "None"), (q, flt, r["trace"]["query"])
            assert cat is None or r["trace"]["query"]["category"] == cat, r["trace"]


def test_rows_are_complete_and_lean():
    r = near()
    row = r["deals"][0]
    for k in ("id", "title", "venue", "when", "sources", "trust"):
        assert k in row, k
    assert "quote" in row
    for k in ("score", "why", "rank_tier"):
        assert k not in row, k
    assert r["trace"]["radius"]["rule"].startswith("default 3 mi") and "ms" in r["trace"]


def test_filter_food_dish_cuisine_and_coverage_fill():
    r = near(filter={"food": ["cheeseburger"]})
    assert r["trace"]["tier"] == "typed" and ids(r) == [ID_BURG]
    assert near(filter={"food": ["burgers"]})["trace"]["query"]["dish"] == ["burger"]    # plural read as the dish
    # cuisine is under the coverage bar: the matching row first, then rows whose cuisine is not stated, labelled
    t = near(filter={"food": ["thai"]})
    assert ids(t)[0] == ID_THAI and ID_NOC in ids(t), ids(t)
    assert ID_BURG not in ids(t)                       # a stated other cuisine is not "not stated"
    lab = {d["id"]: d.get("label") for d in t["deals"]}
    assert lab[ID_NOC] == "cuisine not stated" and lab[ID_THAI] != "cuisine not stated"
    assert t["trace"]["not_stated"]["food_group"] >= 1 and "food_group" in t["trace"]["filter_notes"]


def test_filter_place_kind_chain_avoid_and_errors():
    bars = near(filter={"venue_kind": ["bar"]})
    assert set(ids(bars)) <= {ID_MIN, ID_HH} and ids(bars)
    no_min = near(filter={"venue_kind": ["bar"], "avoid": ["min_spend"]})
    assert ID_MIN not in ids(no_min) and ID_HH in ids(no_min)
    assert no_min["trace"]["query"]["avoid"] == ["min_spend"]
    assert ID_BURG in ids(near(filter={"chain": "local"}))
    tz = near(filter={"food": ["tacoz"]})              # (2026-12-09) not an id: its one close id, said
    assert any("tacoz" in x and "\"taco\"" in x for x in tz["trace"]["read_as"]), tz["trace"]
    assert tz["trace"]["query"].get("dish") == ["taco"], tz["trace"]
    assert "Did you mean food" in err(near=NEAR, filter={"foood": ["taco"]})
    assert "unknown venue_kind" in err(near=NEAR, filter={"venue_kind": ["casino"]})
    assert "radius_mi must be between 0.1 and 25" in err(near=NEAR, radius_mi=30)


def test_avoid_takes_foods_as_the_words_do():
    """A food in filter.avoid is left out as "allergic to X" is: same rows, same note; an allergy never becomes another diet."""
    pick = lambda a: (ids(a), a.get("diet_note"), [d.get("not_said") for d in a.get("deals") or []])  # noqa: E731
    for food in ("dairy", "peanuts", "beef", "shellfish", "okra", "milk products"):
        got = near(filter={"avoid": [food]})
        assert got.get("diet_note") and pick(got) == pick(near(q=f"allergic to {food}")), (food, pick(got))
        assert any(food in x for x in got["trace"]["read_as"]), got["trace"]
    assert pick(near(filter={"avoid": ["gluten"]})) == pick(near(q="gluten free"))
    assert ID_BURG in ids(near()) and ID_BURG not in ids(near(filter={"avoid": ["beef"]}))
    for q in ("burger bus", "dinner"):                 # beside a name or a wish, and `next` sends back what was sent
        got = near(q=q, filter={"avoid": ["gluten"]}, limit=1)
        assert pick(got) == pick(near(q=f"{q} gluten free", limit=1)), q
        assert "next" not in got or (got["next"]["q"], got["next"]["filter"]) == (q, {"avoid": ["gluten"]}), got["next"]
    for f in ({"diet": ["nut free"]}, {"diet": "nut-free"}, {"food": ["nut free"]}, {"allergies": ["nuts"]}, {"allergies": "nuts"}):
        got = near(filter=f)
        assert pick(got) == pick(near(filter={"avoid": ["nut"]})), (f, pick(got))
        assert "gluten" not in str(got["trace"]) + got["say"] and any("read as avoid" in x for x in got["trace"]["read_as"]), got["trace"]
    assert "could not check these deals for okra" in near(filter={"avoid": ["okra"]})["say"]
    assert pick(near(filter={"allergies": ["none"]})) == pick(near(filter={}))
    both = near(filter={"avoid": ["min_spend", "dairy"]})
    assert both["trace"]["query"]["avoid"] == ["min_spend"] and ID_MIN not in ids(both) and "dairy free" in both["diet_note"]
    assert "unknown avoid" in err(near=NEAR, filter={"avoid": ["min_spendd"]})
    # (review of #542) a shape we do not read is refused, never dropped; a food is no slip of a condition
    for v in ({"peanuts": True}, [{"name": "peanuts"}], ["peanuts", {"name": "milk"}], 3):
        assert "allergies" in err(near=NEAR, filter={"allergies": v}), v
    for f in ({"avoid": ["cod"]}, {"allergies": ["cod"]}):
        assert pick(near(filter=f)) == pick(near(q="allergic to cod")), f
    assert near(filter={"avoid": ["code"]})["trace"]["query"]["avoid"] == ["code"] and "unknown avoid" in err(near=NEAR, filter={"avoid": ["codes"]})
    from dealfinder.atlas import query as Q
    try:
        Q.validate({"near": {"lat": HERE[0], "lon": HERE[1]}, "diet": ["nut free"]})
        raise AssertionError("nut free is no diet id")
    except ValueError as e:
        assert "closest" not in str(e), e


def test_a_food_to_avoid_is_never_logged():
    """/privacy: the request log holds a fixed list's words and nothing on a person's health. No table keeps the food."""
    for f in ({"avoid": ["zzlupin", "peanut"]}, {"allergies": ["zzlupin"]}, {"avoid": ["gluten"]}):
        near(filter=f)
    T.S.flush_writes()
    con = store.connect()
    assert con.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    rows = [r[0] or "" for r in con.execute("SELECT intent FROM requests")]
    assert not [r for r in rows if "peanut" in r or "gluten" in r], rows
    assert not [x for x in con.iterdump() if "zzlupin" in x]

def test_a_list_sent_as_text_is_read_as_the_list():
    """(2026-12-24, Haiku 5.5) '["lunch"]' beside filter or in it: read, not refused, and said."""
    for k, v in (("daypart", ["dinner"]), ("food", ["cheeseburger"]), ("avoid", ["min_spend", "dairy"]), ("diet", ["vegan"])):
        want = near(filter={k: v})
        for got in (near(filter={k: json.dumps(v)}), near(loose_filter={k: json.dumps(v)})):
            assert (ids(got), got["trace"]["query"].get(k), got.get("diet_note")) == (ids(want), want["trace"]["query"].get(k), want.get("diet_note")), k
            assert any("JSON text" in x for x in got["trace"]["read_as"]), got["trace"]


def test_weaker_models_slips_are_read_not_refused():
    """(Qwen2.5 7B, 2026-12-08 phase-end run) schema echoes ({"type": "string", "value": x}), the moment inside the
    filter, a deal kind as its own key and one-item lists for single-valued keys are read; a real mistake is still
    an error in words."""
    a = V.deals_near_v2(near={"lat": str(HERE[0]), "lon": str(HERE[1])}, at={"type": "string", "value": AT},
                        filter={"daypart": [{"type": "string"}, ["dinner"]], "food": ["cheeseburger"], "trust": ["any"]})
    assert ids(a) == [ID_BURG] and a["trace"]["query"]["daypart"] == ["dinner"]
    b = V.deals_near_v2(near=NEAR, filter={"at": AT, "food": ["cheeseburger"]})
    assert ids(b) == [ID_BURG] and b["location"]["local_time"].startswith(AT[:13])
    c = V.deals_near_v2(near=NEAR, at=AT, filter={"happy_hour": True, "venue_kind": ["bar"]})
    cq = c["trace"]["query"]
    assert "happy_hour" in (cq.get("deal_type") or []) + (cq.get("daypart") or []), cq
    assert "filter does not take flavour" in err(near=NEAR, filter={"flavour": "x"})
    assert V.plain({"type": "string"}) is None and V.plain({"lat": 1}) == {"lat": 1}


def test_any_models_slips_are_mended_and_said():
    """(2026-12-09, phase 1 close) the location beside near, the user's words or moment inside the filter, a value of
    another key sent as food, a food no vocabulary has, condition names in exclude and a UTC ISO moment are read as
    what they say, each listed in trace.read_as; nothing is special to one model."""
    base = ids(near(filter={"food": ["cheeseburger"]}))
    assert base == [ID_BURG]
    top = V.deals_near_v2(lat=HERE[0], lon=HERE[1], at=AT, filter={"food": ["cheeseburger"]})
    assert ids(top) == base and "lat, lon read as near" in top["trace"]["read_as"]
    txt = V.deals_near_v2(near=f"{HERE[0]}, {HERE[1]}", at=AT, filter={"food": ["cheeseburger"]})
    assert ids(txt) == base
    for alias in ({"latitude": HERE[0], "longitude": HERE[1]}, {"place": f"{HERE[0]},{HERE[1]}"}, [HERE[0], HERE[1]]):
        assert ids(V.deals_near_v2(near=alias, at=AT, filter={"food": ["cheeseburger"]})) == base, alias
    w = V.deals_near_v2(when=AT, near=NEAR, filter={"q": "cheeseburger", "venue_kind": ["restaurant"]})
    assert ID_BURG in ids(w) and "filter.q read as q" in w["trace"]["read_as"] and "when read as at" in w["trace"]["read_as"]
    fk = near(filter={"food": ["fast_food", "vegetarian"]})
    assert fk["trace"]["query"].get("venue_kind") == ["fast_food"] and "diet" in fk["trace"]["query"], fk["trace"]
    # (review of #218) an unknown value never widens to no filter: no close id -> an error listing the ids
    assert "unknown drink 'wien'" in err(near=NEAR, at=AT, filter={"drinks": ["wien"]})
    assert "unknown food" in err(near=NEAR, at=AT, filter={"food": ["kids_eat_free"]})
    anyf = near(filter={"food": ["any"]})
    assert "food" in (anyf["trace"]["query"].get("category") or []), anyf["trace"]
    ex = near(exclude=["min_spend", "menu_prices"], filter={"venue_kind": ["bar"]})
    assert ID_MIN not in ids(ex) and ID_HH in ids(ex) and ex["trace"]["query"]["avoid"] == ["min_spend"]
    lf = V.deals_near_v2(near=NEAR, at=AT, loose_filter={"food": ["cheeseburger"]}, next_=True)
    assert ids(lf) == base and "food read as filter" in lf["trace"]["read_as"], lf["trace"]
    nx = near(limit=1)
    page2 = V.deals_near_v2(next_={**nx["next"], "at": AT}, limit=1)
    assert ids(page2) and ids(page2) != ids(nx) and "next read as the call it holds" in page2["trace"]["read_as"]
    z = V.deals_near_v2(near=NEAR, at=AT[:16] + ":00Z", filter={"food": ["cheeseburger"]})
    assert ids(z) == base and z["location"]["local_time"].startswith(AT[:13]), (z["location"], AT)


def test_location_shapes_are_said_and_a_reversed_point_is_swapped_or_refused():
    """(review of #218) a point sent as a list or text in the wrong order is swapped only when the other order is in
    the US, and said; when neither is, an error naming the order (never a point abroad or a silent empty answer).
    Every location shape that is not the plain object is listed in trace.read_as."""
    base = ids(near(filter={"food": ["cheeseburger"]}))
    rev = V.deals_near_v2(near=[HERE[1], HERE[0]], at=AT, filter={"food": ["cheeseburger"]})
    assert ids(rev) == base and any("swapped" in x for x in rev["trace"]["read_as"]), rev["trace"]
    revt = V.deals_near_v2(near=f"{HERE[1]}, {HERE[0]}", at=AT, filter={"food": ["cheeseburger"]})
    assert ids(revt) == base and any("swapped" in x for x in revt["trace"]["read_as"])
    assert "latitude first" in err(near=[48.85, 2.35], at=AT)          # Paris either way round: refused
    assert "latitude first" in err(near="48.85, 2.35", at=AT)
    for shape, said in (([HERE[0], HERE[1]], "near list read as lat, lon"),
                        (f"{HERE[0]}, {HERE[1]}", "near text read as lat, lon"),
                        ({"latitude": HERE[0], "longitude": HERE[1]}, "near.latitude read as lat"),
                        ({"place": f"{HERE[0]},{HERE[1]}"}, "near place text read as lat, lon")):
        r = V.deals_near_v2(near=shape, at=AT, filter={"food": ["cheeseburger"]})
        assert ids(r) == base and any(said in x for x in r["trace"]["read_as"]), (shape, r["trace"].get("read_as"))
    plain_obj = near(filter={"food": ["cheeseburger"]})
    assert "read_as" not in plain_obj["trace"]


def test_words_and_filter_together_and_paging():
    r = near(q="cheap", filter={"venue_kind": ["restaurant"]})
    assert r["trace"]["tier"] == "typed" and r["trace"]["query"].get("style") == ["cheap"]
    first = near(limit=2)
    assert len(first["deals"]) == 2 and first["next"]["exclude"]
    second = V.deals_near_v2(**{**first["next"], "at": AT, "limit": 2})
    assert not set(ids(first)) & set(ids(second))
    assert first["next"]["near"] == NEAR


def test_alternatives_come_only_when_the_website_asks():
    """(2026-12-22) the website draws the alternatives `say` names; an agent's answer does not change."""
    ask = {"near": NEAR, "q": "sushi", "at": AT}
    plain = V.deals_near_v2(**ask)
    tok = V.WITH_ALTERNATIVES.set(True)
    try:
        web = V.deals_near_v2(**ask)
    finally:
        V.WITH_ALTERNATIVES.reset(tok)
    assert "alternatives" not in plain and web["alternatives"][0]["alt"], web.get("alternatives")
    same = lambda r: {k: v for k, v in r.items() if k not in ("alternatives", "trace")}  # noqa: E731
    assert same(web) == same(plain)


def test_radius_is_the_callers():
    r = near(radius_mi=0.5)
    assert r["trace"]["radius"]["asked_mi"] == 0.5 and r["trace"]["radius"]["used_m"] == 805
    assert r["trace"]["radius"]["rule"] == "caller's radius"
    # a caller's radius is kept (no backoff); with fewer than 10 options the answer offers the next step
    assert [t["mi"] for t in r["trace"]["radius"]["tried"]] == [0.5]
    assert r["trace"]["radius"]["next_step_mi"] == 3 and "radius_mi 3" in r["radius_note"] and r["radius_note"] in r["say"]
    # (2026-12-21, plain wording) the answer leads, how far it looked follows
    assert not r["say"].startswith("Only") and r["say"].endswith(r["radius_note"]), r["say"]


# (plan PR 16) the radius rule: twelve deals within 1 mile of DENSE; six within 2 miles of RING and six more 4 miles out
DENSE = (36.5000, -94.5000)
for n in range(12):
    vid = T.venue(DENSE, 60 * n, 40 * n, f"Dense Bar {n}", amenity="bar", website=f"https://dense{n}.example")
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (T.deal(vid, f"${3 + n % 4} drafts at bar {n}", start="15:00", end="19:00",
                          items=[{"name": "drafts", "price": 3 + n % 4}]), T.store.now_iso(), T.store.now_iso()))
RING = (36.9000, -95.2000)
RING_FAR = []
PUBS = ("Anchor", "Bramble", "Copper", "Drover", "Ember", "Falcon", "Garnet", "Harrow", "Indigo", "Juniper", "Kestrel", "Larch")
for n in range(12):
    far = n >= 6
    vid = T.venue(RING, (6500 if far else 300) + 50 * n, 30 * n, f"{PUBS[n]} Pub", amenity="pub", website=f"https://ring{n}.example")
    did = T.deal(vid, f"${4 + n % 3} wells at pub {n}", start="15:00", end="19:00", items=[{"name": "wells", "price": 4 + n % 3}])
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (did, T.store.now_iso(), T.store.now_iso()))
    if far:
        RING_FAR.append(did)
LATE = (37.3000, -96.0000)          # three kitchens open late on Wednesdays; the other nine places are done for the day by 9pm
for n in range(12):
    vid = T.venue(LATE, 200 + 90 * n, 30 * n, f"{PUBS[n]} Grill", amenity="restaurant", website=f"https://late{n}.example")
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (T.deal(vid, f"${5 + n} {PUBS[n].lower()} burger and fries", start="17:00", end="02:00" if n < 3 else "21:00",
                          days=[2, 3] if n < 3 else [2, 3 + n % 2], items=[{"name": "burger and fries", "price": 5 + n}]),
                   T.store.now_iso(), T.store.now_iso()))
UNSURE = (37.3000, -94.0000)        # Wednesday rows late on a Wednesday: hours over, no hours listed, a start only; and a Friday row
for n, (title, days, st, en) in enumerate((("$5 anchor burger", [2], "17:00", "21:00"), ("$6 bramble burger", [2], None, None),
                                           ("$7 copper burger", [2], "18:00", None), ("$8 drover burger", [4], None, None))):
    vid = T.venue(UNSURE, 200 + 90 * n, 30 * n, f"{PUBS[n]} Grill", amenity="restaurant", website=f"https://unsure{n}.example")
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (T.deal(vid, title, dayparts=(), cats=("food",), start=st, end=en, days=days, deal_type="special",
                          items=[{"name": "burger", "price": 5 + n}]), T.store.now_iso(), T.store.now_iso()))
SUBURB = (36.1000, -96.4000)        # eleven chains within 2 miles, one local place there and three more about 4 miles out
for n, (key, name) in enumerate(list(T._TEST_CHAINS.items())[:11]):
    T.con.execute("INSERT OR IGNORE INTO brands (brand_key, name, n_venues) VALUES (?,?,1)", (key, name))
    T.venue(SUBURB, 300 + 200 * n, 0, name, brand=key, amenity="fast_food", oh="24/7")
    T.deal(None, f"${5 + n} burger meal", scope="brand", brand=key, start=None, end=None, dayparts=(), cats=("food",),
           deal_type="special", items=[{"name": "burger meal", "price": 5 + n}])
SUBURB_LOCAL = [T.deal(T.venue(SUBURB, -m, 0, f"{name} Kitchen", amenity="restaurant", website=f"https://{name.lower()}.example"),
                       f"${m // 100} {name.lower()} burger plate", start="11:00", end="22:00", cats=("food",),
                       items=[{"name": "burger plate", "price": m // 100}]) for name, m in (("Maple", 900), ("Nettle", 6300), ("Oak", 6600), ("Poplar", 6900))]
T.con.commit()


def test_chain_rows_do_not_fill_the_count_of_the_nearby_circle():
    """(2026-12-26, owner) ten chain offers within 3 miles are no reason to stop there: the search goes on to 5 miles for
    local ones, which stand first; not for an ask about chains, or one with a radius."""
    at = T.on_weekday(SUBURB, 1, 17)
    ask = lambda **k: V.deals_near_v2(near={"lat": SUBURB[0], "lon": SUBURB[1]}, at=at, **k)  # noqa: E731
    for k in ({"q": "burger"}, {}, {"filter": {"food": ["burger"]}}):
        r = ask(**k)
        assert set(ids(r)[:4]) == set(SUBURB_LOCAL) and all(d.get("chain") for d in r["deals"][4:]), (k, [d["title"] for d in r["deals"]])
        assert len(r["deals"]) == 10 and r["trace"]["radius"]["used_mi"] == 5, r["trace"]
        assert r["radius_note"].startswith("Fewer than 10 local options within 3 miles"), r["radius_note"]
    for k in ({"filter": {"food": ["burger"], "chain": "chain"}}, {"q": "burger", "radius_mi": 3}):
        assert ask(**k)["trace"]["radius"]["used_mi"] == 3, k


def test_a_filled_row_is_called_over_only_when_it_is():
    """(review of #521) a closing time we assumed never becomes "not on for the rest of today" """
    from dealfinder.atlas import search as S
    real = S.search
    try:
        S.search = lambda *a, **k: real(*a, **{**k, "_now": T.on_weekday(UNSURE, 2, 23, 50)})
        o = V.deals_near_v2(near={"lat": UNSURE[0], "lon": UNSURE[1]}, radius_mi=1)
        got = {d["title"].split()[1]: d.get("label") for d in o["deals"]}
        over, unsure = "not on for the rest of today", "hours not fully listed"
        assert got == {"anchor": over, "bramble": unsure, "copper": unsure, "drover": over}, (got, o["say"])
        assert "not on for the rest of today, or their hours are not fully listed" in o["say"], o["say"]
    finally:
        S.search = real


def test_asks_for_now_name_a_time():
    from datetime import datetime
    now = lambda q: intent.parse(q, datetime(2031, 1, 8, 23, 8))  # noqa: E731
    for q in ("open now", "still open", "anything open", "what's open", "what is open", "this evening", "tacos rn", "currently on"):
        assert now(q)["says_now"], q
    assert not now("anything still open")["leftover"] and not now("tacos rn")["leftover"]     # not the bar "The Still"
    for q in ("dinner", "open bar", "rn discount", "happy hour", "the still"):
        assert not now(q)["says_now"], q


def test_a_couples_ask_is_a_closed_list():
    from datetime import datetime
    two = lambda q: intent.parse(q, datetime(2026, 12, 28, 18))["for_two"]  # noqa: E731
    for q in ("date night", "date night dinner", "romantic dinner", "romantic dinner for two", "romantic meal tonight", "anniversary dinner", "table for two", "dinner for 2",
              "dinner with my wife", "dinner with my partner near me", "date night deals", "date night dinner in Greensboro"):
        assert two(q), q
    for q in ("a couple of tacos", "pizza for two", "Candlelight Tavern", "not romantic, just dinner", "date night for 6", "dinner for 2 or more",
              "dinner for two under $40", "table for two and a high chair", "dinner for two hours", "dinner with my wife and kids", "date night sushi",
              "drinks date night", "lunch for two, cheap", "2 for $20", "date shake", "date night at Applebee's", "candlelit dinner", "dinner"):
        assert not two(q), q


def test_a_couples_ask_moves_only_plainly_wrong_rows_down():
    from datetime import datetime
    from dealfinder.atlas import rank as R, search as S
    row = lambda t, k=None: {"title": t, "brand_key": k, "venue": {"name": "X"}, "tags": {}}  # noqa: E731
    assert [R.wrong_for_two(r) for r in (row("Kids eat free on Mondays"), row("Family feast for 4 for $40"), row("$64.99 fall family deal", "chuck e cheese"),
            row("$5 burger", "mcdonalds"), row("Two entrees for $25"), row("Dinner for two for $45"), row("$5 burger", "applebees"))] == \
        [True, True, True, True, False, False, False]
    # (review of #541) real dinners for two that went last
    for t in ("Sunday 3-course family-style dinner for 2 for $70; bottle of Il Fornaio wine add-on $30", "Date night combo for $21.75: 2 slices, 2 drinks",
              "Sunday family-style dinner for two $68, four $136 or six $204, with a bottle of wine", "Family-style Sunday supper $30"):
        assert not R.wrong_for_two(row(t)), t
    assert not R.wrong_for_two(row("Date night: 2 burgers, 2 shakes $12", "mcdonalds"))
    assert R.wrong_for_two(row("Family deal: $30 for 2 large pizzas")) and R.wrong_for_two(row("Kids meals for 2 hours, $5"))
    real, moved = R.wrong_for_two, "ABC"
    pt, now = {"lat": LATE[0], "lon": LATE[1]}, T.on_weekday(LATE, 2, 18)
    run, S.search = S.search, lambda *a, **k: run(*a, **{**k, "_now": now})
    try:
        for q, on in (("dinner", False), ("date night dinner", True), ("romantic dinner", True)):
            R.wrong_for_two = lambda d: False
            was = V.deals_near_v2(near=pt, q=q)
            R.wrong_for_two = lambda d: d["venue"]["name"][0] in moved
            o = V.deals_near_v2(near=pt, q=q)
            ids, before = [d["id"] for d in o["deals"]], [d["id"] for d in was["deals"]]
            wrong = {d["id"] for d in was["deals"] if d["venue"]["name"][0] in moved}
            assert wrong and ids == (sorted(before, key=lambda i: i in wrong) if on else before), (q, before, ids)
            assert on or o["say"] == was["say"]
            assert not on or not o["say"].startswith("No ") and "The last" not in o["say"], o["say"]
    finally:
        S.search, R.wrong_for_two = run, real


def test_a_late_evening_is_filled_with_other_days():
    """(2026-12-23, owner) ten rows at every hour. What is on leads; when the ask names no day or hour, the empty slots hold
    other days' deals, labelled, and `say` never leads with one. An ask for now lists none of them, looks farther, and says so."""
    from datetime import datetime, timedelta
    from dealfinder.atlas import search as S
    real, t0 = S.search, datetime.fromisoformat(T.on_weekday(LATE, 2, 18))      # Wednesday 6pm, by the place's clock
    pt, dense = {"lat": LATE[0], "lon": LATE[1]}, (S._rank.FIND_DENSE_VENUES, S._rank.FIND_NEAR_M)
    try:
        for h in range(9):
            now = (t0 + timedelta(hours=h)).isoformat()
            S.search = lambda *a, **k: real(*a, **{**k, "_now": now})
            for q in (None, "dinner") if h < 6 else (None,):
                o = V.deals_near_v2(near=pt, q=q)
                off = [d.get("label") == "not on for the rest of today" for d in o["deals"]]
                assert len(off) == 10 and o["trace"]["radius"]["used_mi"] == 3 and off == sorted(off), (now, q, off, o["trace"])
                assert sum(off) == (0 if h < 3 else 7 if h < 6 else 3) and o["deals"][0]["venue"]["name"][0] in ("ABC" if h > 2 else "ABCDEFGHIJKL"), (now, q, off)
                assert (f"The last {sum(off)} listed are not on for the rest of today" in o["say"]) == any(off), o["say"]
                assert not any(off) or all(d["when"]["text"] for d in o["deals"]) and (" (on now" if h < 8 else "Later: ") in o["say"][:120], o["say"]
            few = V.deals_near_v2(near=pt, q="open now")
            assert len(few["deals"]) == (10 if h < 3 else 3 if h < 6 else 7) and not any(d.get("label") == "not on for the rest of today" for d in few["deals"]), (now, few["deals"])
            assert h < 3 or (f"Only {len(few['deals'])} options within 25 miles" in few["say"] and few["trace"]["radius"]["used_mi"] == 25), few["say"]
        o = V.deals_near_v2(near=pt, limit=5)                 # a caller's own short page is full at its own length
        assert len(o["deals"]) == 5 and o["trace"]["radius"]["used_mi"] == 3, o["trace"]
        # an item in a dense area: its other days past the near circle fill the page too, once no wider circle is left
        S._rank.FIND_DENSE_VENUES, S._rank.FIND_NEAR_M = 1, 400.0
        now = (t0 + timedelta(hours=4)).isoformat()
        o = V.deals_near_v2(near=pt, q="burger")
        assert len(o["deals"]) == 10 and o["trace"]["radius"]["used_mi"] == 25, (o["trace"], o["say"])
        far = [d["venue"]["distance_m"] for d in o["deals"] if d.get("label") == "not on for the rest of today"]
        assert len(far) >= 5 and far == sorted(far), far
    finally:
        S.search, (S._rank.FIND_DENSE_VENUES, S._rank.FIND_NEAR_M) = real, dense


def test_radius_rule_default_three_miles_and_backoff():
    """Owner, 2026-12-08: default 3 miles; fewer than 10 options backs off to 5, 10 and 25 miles, and says so."""
    d = V.deals_near_v2(near={"lat": DENSE[0], "lon": DENSE[1]}, at=T.on_weekday(DENSE, 1, 17))
    assert d["trace"]["radius"]["used_mi"] == 3 and len(d["trace"]["radius"]["tried"]) == 1
    assert d["trace"]["radius"]["used_m"] == 4828 and "radius_note" not in d and len(d["deals"]) == 10
    assert d["next"]["radius_mi"] == 3                                # the next page is of the same circle
    r = V.deals_near_v2(near={"lat": RING[0], "lon": RING[1]}, at=T.on_weekday(RING, 1, 17))
    assert [t["mi"] for t in r["trace"]["radius"]["tried"]] == [3, 5] and r["trace"]["radius"]["used_mi"] == 5
    assert set(RING_FAR) & set(ids(r)) and r["radius_note"].startswith("Fewer than 10 options within 3 miles")
    assert r["say"].endswith(r["radius_note"]) and not r["say"].startswith(r["radius_note"]), r["say"]
    h = near()                                       # five deals, and nothing else within 25 miles
    assert [t["mi"] for t in h["trace"]["radius"]["tried"]] == [3, 5, 10, 25]
    assert "the widest this searches" in h["radius_note"]
    # the older surfaces keep their 8 km cap
    try:
        V.deals_near(lat=DENSE[0], lon=DENSE[1], radius_m=20000)
        raise AssertionError("old cap not kept")
    except V.BadInput as e:
        assert "between 100 and 8000" in str(e)


def test_deal_kind_is_owned_by_code():
    """(plan PR 14) deal_kind happy_hour is read by time window as the words "happy hour" are: a social hour stored as
    `special` and a late-night price point stored as `price_point` are in it, a lunch combo is not. The stored column
    alone (the typed query's raw deal_type, which models wrote in the prototypes) loses both. free includes a BOGO."""
    at = T.on_weekday(KIND, 1, 17)
    hh = V.deals_near_v2(near={"lat": KIND[0], "lon": KIND[1]}, at=at, filter={"deal_kind": ["happy_hour"]})
    got = set(ids(hh))
    assert {ID_SOCIAL, ID_LATEPP} <= got and ID_LUNCH not in got, got
    assert "late-night" in hh["trace"]["filter_notes"]["deal_kind"]
    raw = V.query_deals({"near": {"lat": KIND[0], "lon": KIND[1]}, "at": at, "deal_type": ["happy_hour"]})
    assert ID_SOCIAL not in ids(raw) and ID_LATEPP not in ids(raw)        # why the model never writes this filter
    free = set(ids(V.deals_near_v2(near={"lat": KIND[0], "lon": KIND[1]}, at=at, filter={"deal_kind": ["free"]})))
    assert ID_BOGO in free and ID_LUNCH not in free
    assert "unknown deal_kind" in err(near=NEAR, filter={"deal_kind": ["happy hours!"]})


def test_on_now_is_owned_by_code():
    at = T.on_weekday(KIND, 1, 17)
    on = set(ids(V.deals_near_v2(near={"lat": KIND[0], "lon": KIND[1]}, at=at, filter={"on_now": True})))
    assert ID_SOCIAL in on and ID_LUNCH not in on and ID_LATEPP not in on, on
    r = V.deals_near_v2(near={"lat": KIND[0], "lon": KIND[1]}, at=at, filter={"on_now": True})
    assert "opening hours" in r["trace"]["filter_notes"]["on_now"]


def test_mcp_tool_old_arguments_and_alias():
    """deals_near answers on MCP; wait / wait_s / discover from older callers are accepted and said in the trace;
    deals_near_me and query_deals stay callable but are not listed; an unknown argument is refused in words."""
    from dealfinder import mcp_server as M
    names = [t.name for t in asyncio.run(M.mcp.list_tools())]
    assert "deals_near" in names and "deals_near_me" not in names and "query_deals" not in names
    r = asyncio.run(M.mcp.call_tool("deals_near", {"near": NEAR, "wait": 25, "discover": True, "at": AT}))
    body = json.loads(r.content[0].text)
    assert not r.is_error and body["trace"]["ignored"][:2] == ["wait", "discover"]
    old = asyncio.run(M.mcp.call_tool("deals_near_me", {"lat": HERE[0], "lon": HERE[1], "when": AT}))
    assert not old.is_error and json.loads(old.content[0].text)["deals"]
    bad = asyncio.run(M.mcp.call_tool("deals_near", {"near": NEAR, "radius_m": 900}))
    assert bad.is_error and "does not take radius_m" in bad.content[0].text
    top = asyncio.run(M.mcp.call_tool("deals_near", {"lat": HERE[0], "lon": HERE[1], "when": AT}))
    assert not top.is_error and json.loads(top.content[0].text)["trace"]["read_as"] == ["lat, lon read as near",
                                                                                        "when read as at"]
    tl = asyncio.run(M.mcp.call_tool("deals_near", {"near": NEAR, "at": AT, "food": ["cheeseburger"], "next": True}))
    assert not tl.is_error and "food read as filter" in json.loads(tl.content[0].text)["trace"]["read_as"]
    miss = asyncio.run(M.mcp.call_tool("deals_near", {}))
    assert miss.is_error and "Ask the user" in miss.content[0].text


def test_an_ask_for_chains_is_not_a_venue_name():
    """(2026-12-22, live in 85004) "chain deals" was answered "No venue called 'chain deals' is known near here", 0 rows."""
    here = (41.3000, -101.7000)
    ids = {}
    for name, dx, kw in (("Maple Diner", 60, {}), ("Burger King", -60, {"brand": "burgerking"}), ("Ball & Chain", 120, {}), ("The Independent", 180, {})):
        v = T.venue(here, dx, 0, name, amenity="restaurant", website=f"https://{name.split()[0].lower()}.example", **kw)
        ids[name] = T.deal(v, f"$9 {name.split()[0].lower()} dinner plate", dayparts=("dinner",), cats=("food",), deal_type="price_point",
                           start="11:00", end="23:00")
    def ask(q):
        r = V.deals_near_v2(near={"lat": here[0], "lon": here[1]}, at=T.on_weekday(here, 1, 18), radius_mi=1, q=q)
        assert "No venue called" not in r["say"], (q, r["say"])
        return {d["id"] for d in r.get("deals") or []}, r["trace"].get("query") or {}
    for q in ("chain deals", "chain restaurant deals", "national chain deals", "big chains", "dinner at chain restaurants"):
        got, query = ask(q)
        assert query.get("chain") == "chain" and got == {ids["Burger King"]}, (q, got, query)
        assert "local" not in V.deals_near_v2(near={"lat": here[0], "lon": here[1]}, at=T.on_weekday(here, 1, 18), q=q)["say"], q
    for q in ("no chains", "independent restaurants", "dinner, not a chain", "deals not at chains"):
        got, query = ask(q)
        assert query.get("chain") == "local" and got == set(ids.values()) - {ids["Burger King"]}, (q, got, query)
    for q in ("drive-thru deals", "local deals", "restaurant deals"):
        assert len(ask(q)[0]) == 4, q
    for q, name in (("Ball & Chain", "Ball & Chain"), ("ball and chain deals", "Ball & Chain"), ("the independent", "The Independent"),
                    ("independent happy hour", "The Independent")):         # a place of that name is found by name
        got, query = ask(q)
        assert (ids[name] in got or query.get("venue")) and "chain" not in query, (q, got, query)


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
            print("FAIL", n, "->", type(e).__name__, str(e)[:400])
            traceback.print_exc(limit=4)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
