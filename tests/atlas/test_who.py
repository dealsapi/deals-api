#!/usr/bin/env python3
"""group, group_size and family (dealfinder/who.py; docs/DECISIONS.md "Group and family"). Offline: the fixtures and
stubs of test_deals_near.py, plus one area of its own.

  .venv/bin/python tests/atlas/test_who.py  (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import sys

import test_deals_near as N  # noqa: E402  (registers the temp store before atlas is imported)

from dealfinder import who  # noqa: E402
from dealfinder.atlas import intent as I, rank  # noqa: E402

T, V = N.T, N.V
HERE = (37.9000, -94.6000)
NEAR = {"lat": HERE[0], "lon": HERE[1]}
AT = T.on_weekday(HERE, 1, 18)
FOOD = {"dayparts": ("dinner",), "cats": ("food",), "deal_type": "price_point", "start": "11:00", "end": "23:00"}


def _deal(dx, dy, name, amenity, title, price, **kw):
    v = T.venue(HERE, dx, dy, name, amenity=amenity, website=f"https://{name.split()[0].lower()}.example")
    did = T.deal(v, title, items=[{"name": title, "price": price}], **{**FOOD, **kw})
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (did, T.store.now_iso(), T.store.now_iso()))
    T.con.commit()
    return did


COUNTER = _deal(30, 0, "Quick Counter", "fast_food", "$8 rice plate", 8)
PLAIN = _deal(150, 50, "Oak Table", "restaurant", "$18 roast chicken dinner", 18)
TWO = _deal(-150, 50, "Fuego Room", "restaurant", "$12 per person taco bar (minimum 2 people)", 12)
SIX = _deal(100, -150, "Small Room", "restaurant", "$20 pasta supper", 20,
            summary="Pasta supper for $20; not available for parties of 7 or more.")
FEAST = _deal(-100, -200, "Hearth House", "restaurant", "$45 family meal: feeds four", 45)
KIDS = _deal(-90, 90, "Kid Corner", "restaurant", "Kids eat free with an adult dinner", 0)
SHARE = _deal(200, 200, "Long Table", "restaurant", "$60 sharing platter for 4 people", 60)
TOGO = _deal(-200, 200, "Box Place", "restaurant", "$9 noodle box, carryout only", 9, gates=("pickup_only",), channel="pickup")


# a second place: an offer for two, a plain one, and a drinks offer nearest
THERE = {"lat": 39.9, "lon": -94.6}
_h, HERE = HERE, (39.9, -94.6)
BEER = _deal(20, 0, "Hop Room", "bar", "$4 draft beer", 4, cats=("drink",))
ROAST = _deal(120, 0, "Elm Table", "restaurant", "$18 roast chicken dinner", 18)
PAIR = _deal(300, 0, "Pair Room", "restaurant", "$149 dinner for two menu", 149)
HERE = _h


def rows(**filter):
    r = V.deals_near_v2(near=NEAR, at=AT, radius_mi=1, limit=25, filter={"food": ["any"], **filter})
    return {d["id"]: d for d in r["deals"]}, r


def test_what_the_terms_say_about_group_size():
    for text, want in (
            ("Brunch for groups of 8+, daily", (8, None)), ("Complimentary dessert for tables of four or more", (4, None)),
            ("Taco bar (minimum 2 people)", (2, None)), ("Lunch for $34, for parties of up to 10", (1, 10)),
            ("Fondue; not valid on parties of 8 or more or on holidays", (1, 7)),
            ("not available for groups larger than 8 guests", (1, 8)), ("parties of 6 or less only", (1, 6)),
            ("Dinner; valid for tables of 2 only", (1, 2)),
            # a fee, a reservation, another price or a dish for sharing excludes nobody
            ("Lunch $20 (21% gratuity added to parties of 5 or more)", (1, None)), ("Dinner for two $70", (1, None)),
            ("Brunch; reservations recommended for groups of four or more", (1, None)),
            ("$16 hookah (max of two guests per hookah)", (1, None)), ("$5 margaritas", (1, None))):
        assert who.party_range({"title": "", "summary": text}) == want or \
            who.party_range({"title": text}) == want, (text, who.party_range({"summary": text}))
    # in the terms, a price for a larger party is not a condition of the offer
    assert who.party_range({"title": "$30 lunch", "summary": "$35 per person for parties of 6 or more"}) == (1, None)


def test_group_family_and_both():
    base, r0 = rows()
    assert {TWO, SIX, FEAST, PLAIN, SHARE, KIDS} <= set(base) and not any(d.get("fits") for d in base.values())
    order = lambda r: [d["id"] for d in r["deals"]]  # noqa: E731
    g, rg = rows(group=True)
    assert order(rg)[:2] == [SHARE, FEAST] and g[SHARE]["fits"] == "made for several people" and g[FEAST]["fits"] == "a family meal"
    assert not g[KIDS].get("fits"), "a kids' offer is not a group's"
    f, rf = rows(family=True)
    assert order(rf)[:3] == [KIDS, FEAST, SHARE] and f[KIDS]["fits"] == "a kids' offer", order(rf)
    b, rb = rows(family=True, group=True)
    assert order(rb)[:3] == [FEAST, KIDS, SHARE], order(rb)
    assert set(g) == set(f) == set(b) == set(base)                          # order only
    # plain words set the same things
    for q, want in (("food for a group", order(rg)), ("dinner with kids", order(rf)), ("group dinner with kids", order(rb))):
        got = V.deals_near_v2(near=NEAR, at=AT, radius_mi=1, limit=25, q=q)
        assert [d["id"] for d in got["deals"]][:3] == want[:3], (q, [d["title"] for d in got["deals"]])


def test_a_couple_is_answered_as_before():
    """An offer for two leads a couple's ask, as a family meal does; neither is named a group's."""
    got = V.deals_near_v2(near=THERE, at=AT, radius_mi=1, limit=25, q="dinner for two")["deals"]
    assert got[0]["id"] == PAIR and not any(d.get("fits") for d in got), [d["title"] for d in got]


def test_a_family_ask_does_not_lead_with_drinks():
    for q in ("deals for the family", "what is on with kids"):
        got = [d["id"] for d in V.deals_near_v2(near=THERE, at=AT, radius_mi=1, limit=25, q=q)["deals"]]
        assert BEER in got and got[-1] == BEER, got
    assert BEER in [d["id"] for d in V.deals_near_v2(near=THERE, at=AT, radius_mi=1, limit=25, filter={"family": True})["deals"]]


def test_whom_a_title_is_for():
    made = lambda t: set(rank.profile({"title": t})["made"])  # noqa: E731
    for t in ("Half-price wine bottles on Tuesdays, limit 2 bottles per table", "Free pretzel basket on Mondays, one per table"):
        assert "group" not in made(t), t
    assert made("$60 sharing platter for 4 people") == {"group"} and made("$45 family meal") == {"group", "family"}
    assert made("$10 kids meal") == {"kids"} and who.feeds_say({"kids"}, {"family": True}) == "a kids' offer"


def test_group_size():
    base, r0 = rows()
    ids = lambda r: [d["id"] for d in r["deals"]]  # noqa: E731
    one, r1 = rows(group_size=1)
    assert TWO not in one and {SIX, PLAIN} <= set(one)
    assert ids(r1) == [i for i in ids(r0) if i != TWO], "1 and 2 leave the order alone"
    two, r2 = rows(group_size=2)
    assert ids(r2) == ids(r0) and "group" not in r2["trace"]["query"]
    eight, r8 = rows(group_size="8")
    assert SIX not in eight and {TWO, PLAIN} <= set(eight) and ids(r8)[0] == SHARE
    assert r8["trace"]["query"]["group"] is True and r8["trace"]["filter_notes"]["group_size"] == who.SAY["group_size"]
    for bad in ("a few", 0, -3, 2.5, True, 10**400, "1e999", 1000):                                  # never an error
        got, r = rows(group_size=bad)
        assert ids(r) == ids(r0) and "not read" in r["trace"]["filter_notes"]["group_size"], bad
        assert V.deals_near(lat=HERE[0], lon=HERE[1], when=AT, group_size=bad)["deals"]
    off, ro = rows(group=False, family="false")
    assert ids(ro) == ids(r0) and not {"group", "family"} & set(ro["trace"]["query"])


def test_the_words_of_an_ask():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 22, 18, tzinfo=timezone.utc)
    for q, want in (("for 8 of us", (True, 8, False)), ("dinner for a group", (True, None, False)), ("dinner with kids", (False, None, True)),
                    ("something for the family", (False, None, True)), ("family of 5 dinner", (True, 5, True)),
                    ("2 adults and 3 kids", (True, None, True)), ("party of 6 with kids", (True, 6, True)), ("dinner for two", (False, None, False)),
                    ("family owned diner", (False, None, False)), ("tacos", (False, None, False)), ("food for the kids at 6", (False, None, True)),
                    ("dinner, no kids", (False, None, False)), ("brunch without the kids", (False, None, False)), ("my son is 21", (False, None, False)),
                    ("sour patch kids martini", (False, None, False))):
        p = I.parse(q, now)
        assert (p["several"], p.get("group_size"), p["family"]) == want, (q, p["several"], p.get("group_size"), p["family"])


def test_dine_in_is_avoid_takeout_only():
    base, _ = rows()
    got, _ = rows(avoid=["takeout_only"])
    assert TOGO in base and TOGO not in got and PLAIN in got


def test_bad_values_are_named_and_the_two_ways_in_agree():
    for f in ({"group": "maybe"}, {"family": "x"}):
        assert "is true or false" in N.err(near=NEAR, filter=f), f
        try:
            V.deals_near(lat=HERE[0], lon=HERE[1], **f)
        except V.BadInput as e:
            assert "is true or false" in str(e)
        else:
            raise AssertionError(f)
    # GET /v2/deals: the same fields beside words; a head count sent replaces the one in the words
    out = V.deals_near(lat=HERE[0], lon=HERE[1], when=AT, q="dinner for two", group_size="8", family="true")
    q = out["understood"]["query"]
    assert (q["group"], q["group_size"], q["family"]) == (True, 8, True) and "couple" not in q.get("style", []), q
    assert SIX not in [d["id"] for d in out["deals"]]


def test_neither_field_nor_a_diet_reaches_the_request_log():
    """Until policy lets them be counted, the fixed-word summary holds no group, size or family; a diet never."""
    from datetime import datetime, timezone
    now = datetime(2026, 12, 22, 18, tzinfo=timezone.utc)
    p = who.apply(I.parse("vegan halal tacos under $10", now), True, 6, True)
    assert I.summary(p) == "taco,<=$10", I.summary(p)
    for q in ("veggie burger", "impossible whopper", "plant-based burger", "halal guys chicken over rice", "kosher deli", "gluten free pizza"):
        got = I.summary(I.parse(q, now))
        assert not any(w in got for w in ("veg", "impossible", "plant", "halal", "kosher", "gluten")), (q, got)


def test_totals_start_30_days_after_the_notice_and_hold_only_separate_counts():
    import json, os, tempfile  # noqa: E401
    from datetime import datetime, timedelta, timezone
    from pathlib import Path
    from dealfinder import growth, policy
    from dealfinder.atlas import market
    now, d = datetime(2027, 3, 10, 18, tzinfo=timezone.utc), tempfile.mkdtemp()
    day = lambda n: (now + timedelta(days=n)).date().isoformat()  # noqa: E731
    was, env = policy.ASK_TOTALS_NOTICE, os.environ.get("ATLAS_GROWTH_DIR")
    ask, plain = I.parse("vegan tacos happy hour for 8 of us, with kids", now), I.parse("tacos", now)

    def note(surface="api", n=3, flag=None, at=0, what=ask):
        toks = [(growth.SURFACE, growth.SURFACE.set(surface))] + ([(flag, flag.set(True))] if flag else [])
        try:
            return growth.note_words(what, n, now + timedelta(days=at))
        finally:
            for v, t in toks:
                v.reset(t)
    files = lambda: {p.name: json.loads(p.read_text()) for p in Path(d).iterdir()}  # noqa: E731
    os.environ["ATLAS_GROWTH_DIR"] = d
    try:
        policy.ASK_TOTALS_NOTICE = ""
        assert not note(), "off with no notice"
        policy.ASK_TOTALS_NOTICE = day(-29)
        assert not note()
        policy.ASK_TOTALS_NOTICE = day(-30)
        assert note() and note("site-tool", n=0)
        for kw in ({"surface": "mcp"}, {"surface": "web"}, {"surface": None}, {"surface": growth.FOLLOW_UP}, {"flag": market.VIA_MCP},
                   {"flag": market.INTERNAL}, {"what": I.parse("xyzzy blorp", now)}):
            assert not note(**kw), kw
        two = {"word|happy_hour": 2, "word|taco": 2, "nothing|happy_hour": 1, "nothing|taco": 1, "group": 2, "family": 2, "size|5+": 2}
        assert files() == {"totals-open.json": {"first": day(0), "last": day(0), "searches": 2, "counts": two}}, files()
        for _ in range(growth.TOTALS_MIN - 3):
            note(at=3, what=plain)
        note(at=4, what=plain)                      # 9 before it: the days so far stay one period
        assert list(files()) == ["totals-open.json"]
        note(at=5, what=plain)                      # 10 before it: that period is closed
        got = files()
        closed, now_open = got[f"totals-{day(0)}_{day(4)}.json"], got["totals-open.json"]
        assert (closed["first"], closed["last"], closed["searches"]) == (day(0), day(4), 10) and len(got) == 2, got
        assert closed["counts"] == {**two, "word|taco": 10}
        assert now_open == {"first": day(5), "last": day(5), "searches": 1, "counts": {"word|taco": 1}}, now_open
        growth.prune(d, now + timedelta(days=4000))
        assert files() == got, "no time limit"
        Path(d, "totals-open.json").write_text("{broken")
        assert note(at=6) and Path(d, f"totals-bad-{day(6)}.json").read_text() == "{broken", "set aside, and counting goes on"
        assert json.loads(Path(d, "totals-open.json").read_text())["searches"] == 1
        assert [who.counted({"group_size": n}) for n in (1, 2, 3, 4, 5, 50)] == [[f"size|{b}"] for b in ("1", "2", "3-4", "3-4", "5+", "5+")]
    finally:
        policy.ASK_TOTALS_NOTICE = was
        os.environ.pop("ATLAS_GROWTH_DIR") if env is None else os.environ.update(ATLAS_GROWTH_DIR=env)


def test_a_next_page_is_not_another_search():
    from dealfinder import growth
    from dealfinder.atlas import search as S
    got, was = [], growth.note_words
    growth.note_words = lambda intent, n, now=None: got.append(n)
    try:
        first = V.deals_near_v2(near=NEAR, at=AT, radius_mi=1, limit=2, q="dinner")
        S.search(*HERE, when=AT, intent="dinner", exclude=[x["id"] for x in first["deals"]])
        S.search(51.5, -0.12, intent="dinner")
    finally:
        growth.note_words = was
    assert len(got) == 1 and got[0], got


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", n, "->", type(e).__name__, str(e)[:600])
            traceback.print_exc(limit=3)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
