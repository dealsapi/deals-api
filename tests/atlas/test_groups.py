"""Discounts for a group (military, students, seniors, teachers, first responders, healthcare, industry): how an ask
and an offer name one (ontology.json audience), and that an ask for a group gets its offers (rank.rank_find). Offline.

    .venv/bin/python tests/atlas/test_groups.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["ATLAS_OSM_EXTRACT"] = "0"
from dealfinder.atlas import conditions as C, intent as I, ontology as O, rank as R  # noqa: E402

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=ZoneInfo("America/New_York"))       # a Tuesday


def D(i, title, dist=300, **kw):
    aud = O.tag(title)["audience"]
    return {"deal_id": f"{i:016x}", "scope": "venue", "title": title, "summary": "", "status": "active", "trust": "confirmed",
            "tags": {"onto": [O.VERSION], "audience": aud, "gate": aud, **kw.pop("tags", {})},
            "venue": {"venue_id": f"v{i}", "name": f"Place {i}", "distance_m": dist, "amenity": "restaurant",
                      "opening_hours": "Mo-Su 08:00-23:00"}, **kw}


def find(q, *rows, near_m=1200.0):
    p = I.parse(q, NOW)
    return R.rank_find(list(rows), {"now": NOW, "intent": p, "near_m": near_m})["deals"], p


def test_an_ask_names_its_group_in_any_of_its_words():
    for aud, asks in {
            "military": ("veteran discount", "deals for active duty", "army discount", "navy discount", "marines deals"),
            "first_responder": ("police discount", "EMT discount", "food deals for cops", "paramedic discount", "fire fighter discount"),
            "student": ("college discount", "deals with a university ID", "student ID discount"),
            "senior": ("55+ specials", "65+ discount", "60 and over discount", "senior citizen discount", "AARP discount"),
            "teacher": ("educator discount", "school employee discount"), "healthcare": ("nurse discount", "hospital worker deals"),
            "industry": ("hospitality worker discount", "industry night")}.items():
        for q in asks:
            assert aud in I.parse(q, NOW)["audiences"], q
    for q in ("navy bean soup", "deals near navy pier", "burgers near college ave", "50+ beers on tap", "tacos under $10"):
        assert not I.parse(q, NOW)["audiences"], q


def test_an_ask_for_a_group_gets_every_offer_for_it():
    anyone = D(9, "$5 tacos", tags={"category": ["food"]})
    rows, _ = find("military discount",
                   D(1, "20% off for military members"),                                   # names no food
                   D(2, "10% off for military with ID", days=[1], start_time="11:00", end_time="15:00"),
                   D(3, "15% off for veterans on Sundays", dist=4000, days=[6]),           # another day, beyond the near circle
                   D(4, "10% off for teachers with ID"), anyone)
    assert {int(x["deal_id"], 16) for x in rows} == {1, 2, 3}, [(x["title"], x["group"]) for x in rows]
    by = {int(x["deal_id"], 16): x for x in rows}
    assert by[2]["at_status"] == "on_now" and by[2]["group"] == "match_now"               # the asker meets the condition
    assert all(x["group"] != "gated" for x in rows)


def test_another_ask_still_has_the_condition():
    rows, _ = find("tacos", D(1, "$2 tacos for military members", tags={"item": ["taco"], "category": ["food"]}),
                   D(2, "$3 tacos", tags={"item": ["taco"], "category": ["food"]}, days=[1]))
    assert [int(x["deal_id"], 16) for x in rows][:1] == [2]
    assert all(x["group"] == "gated" for x in rows if "military" in x["title"])


def test_who_asks_is_not_what_is_asked():
    lunch = [D(20 + i, f"${8 + i} lunch plate with soup", dist=100 + i, tags={"category": ["food"], "daypart": ["lunch"]},
               days=[1], start_time="11:00", end_time="15:00") for i in range(14)]
    for q, aud in (("I'm a teacher, what's good for lunch", "teachers"), ("as a nurse, any lunch deals?", "nurses"),
                   ("we're college students, lunch specials", "students"), ("I'm a veteran looking for lunch", "veterans"),
                   ("I am a retired police officer, lunch deals", "police"), ("I'm in the military, lunch near here", "military")):
        rows, p = find(q, *lunch, D(1, f"20% off for {aud} with ID", dist=900))
        assert p["member_of"] and not p["audiences"], (q, p["member_of"], p["audiences"])
        ids = [int(x["deal_id"], 16) for x in rows[:10]]
        assert 1 in ids and len([i for i in ids if i >= 20]) >= 7, (q, ids)
    assert I.parse("I'm a teacher, any teacher discounts?", NOW)["audiences"] == ["teacher"]


def test_the_words_say_who_it_is_for_whoever_asks():
    row = D(1, "$2 tacos on Tuesdays", tags={"item": ["taco"], "category": ["food"], "audience": ["military", "teacher"]}, days=[1])
    for q in ("tacos", "I'm a teacher, tacos", "military discount"):
        p = I.parse(q, NOW)
        rows = R.rank([dict(row)], {"now": NOW, "intent": p}) if q == "tacos" else find(q, row)[0]
        assert "military and teachers only" in rows[0]["when"]["text"], (q, rows[0]["when"])


def test_no_log_keeps_the_group():
    from dealfinder.atlas import market, venue_state
    for q in ("military discount", "I'm a teacher, what's good for lunch", "senior discount"):
        p = I.parse(q, NOW)
        kept = f"{I.summary(p)} {venue_state.demand_kind(p)} {market.event(32.7, -117.1, p, 3, 'fresh')}".lower()
        assert not any(w in kept for w in ("milit", "teach", "senior", "discount", "audience")), kept


def test_the_asker_and_the_mention_are_told_apart():
    read = lambda q: (I.parse(q, NOW)["audiences"], I.parse(q, NOW)["member_of"])  # noqa: E731
    for q in ("industry specials tonight", "I work in a restaurant, any industry specials tonight"):
        assert read(q) == (["industry"], []), q
    assert read("I work at a bar, what's good for dinner") == ([], ["industry"])
    for q in ("army wife looking for lunch deals", "veteran looking for lunch"):
        assert read(q) == ([], ["military"]), q
    for q in ("not a student, dinner", "dinner at 1900 military time", "senior chef tasting menu", "I want to work in peace, coffee"):
        assert read(q) == ([], []), q


def test_only_a_clear_ask_for_a_groups_offers_hides_the_others():
    read = lambda q: (I.parse(q, NOW)["audiences"], I.parse(q, NOW)["member_of"])  # noqa: E731
    for q, aud in (("military discount", "military"), ("lunch deals for local teachers", "teacher"), ("veterans eat free", "military"),
                   ("student lunch specials", "student"), ("nurse, any discounts?", "healthcare"), ("meals with a student id", "student")):
        assert read(q) == ([aud], []), (q, read(q))
    for q, aud in (("lunch with my veteran dad", "military"), ("a bar where cops go", "first_responder"),
                   ("meeting a teacher for happy hour", "teacher"), ("taking a nurse to happy hour", "healthcare"),
                   ("my student wants free food", "student"), ("good deals for dinner with students", "student"), ("seniors, tacos nearby", "senior")):
        assert read(q) == ([], [aud]), (q, read(q))                    # unclear: everyone's offers, theirs added
    anyone = [D(30 + i, f"${3 + i} tacos", tags={"item": ["taco"], "category": ["food"]}, days=[1]) for i in range(3)]
    rows, _ = find("tacos with my veteran dad", *anyone, D(1, "10% off for veterans", dist=900))
    assert {int(x["deal_id"], 16) for x in rows} >= {1, 30, 31, 32}


def test_a_place_a_verb_or_a_no_is_not_a_group():
    for q in ("veterans park tacos", "cop a deal on wings", "police station nearby pizza", "deals near the army base", "student union lunch deals",
              "quiet place to work at a bar", "places to work at a bar with wifi", "where can i work in a restaurant",
              "I'm not military, tacos", "we are not seniors, lunch", "not students, tacos", "not for students, dinner deals",
              "not a veteran, lunch deals"):
        p = I.parse(q, NOW)
        assert not p["audiences"] and not p["member_of"], (q, p["audiences"], p["member_of"])


def test_a_cheap_ask_for_a_group_keeps_its_offers():
    rows, p = find("cheap food with student id", D(1, "Free meal with a $20 day pass for students", tags={"category": ["food"]}))
    assert len(rows) == 1 and R.ask_what(p) == "student"


def test_a_bare_gate_from_another_days_line_is_no_condition():
    def row(quote, days=None):
        return {"title": "Happy hour 4-6pm", "summary": "", "days": days, "tags": {"gate": ["industry"]}, "evidence": [{"quote": quote}]}
    assert R.condition_of(row("happy hour 4-6pm daily monday - industry night - 20% off for restaurant workers")) is None
    assert R.condition_of(row("happy hour m-f 4pm-6pm monday: industry night (30% off for bar employees)", [0, 1, 2, 3, 4])) is None
    assert R.condition_of(row("wednesday $6 whiskey, service industry monday", [2])) is None
    assert R.condition_of(row("monday: industry night, happy hour 4-6pm", [0])), "its own day"
    assert R.condition_of(row("happy hour 4-6pm for restaurant workers")), "no day beside it"
    unsaid = row("happy hour 4-6pm; monday: industry night")
    unsaid["tags"]["basis"] = ["days_unstated"]
    assert R.condition_of(unsaid), "its days are not known: it may be that day's"


def test_every_wording_of_a_served_row_says_who_it_is_for():
    from dealfinder.atlas import search as S
    d = {**D(1, "$10.14 hamburger, fries and a drink", tags={"audience": ["student"]}), "tier": "stated", "standing": True,
         "when": {"text": "on now", "status": "on_now"}, "why": {"value": 0.5}, "score": 0.5, "items": [], "offer_row": None}
    assert "students only" in S._shape(d, [], {}, full=True)["when"]["text"]


def test_say_names_the_group_and_never_calls_it_an_app_offer():
    from dealfinder.atlas import search as S
    assert R.ask_what(I.parse("first responder discount", NOW)) == "first responder"
    assert R.ask_what(I.parse("military discount on burgers", NOW)) == "burger"
    assert "app" not in " ".join(S._FIND_COUNT_WORDS["gated"])


def test_an_offer_names_every_group_of_its_list():
    tag = lambda t, s="": set(O.tag(t, s)["audience"])  # noqa: E731
    assert tag("10% off for first responders, health care providers, students, educators and seniors") >= {
        "first_responder", "healthcare", "student", "teacher", "senior"}
    assert tag("Wednesday: 20% off tabs for local law enforcement, fire, EMT, nurses, military and teachers") >= {
        "first_responder", "healthcare", "military", "teacher"}
    for t, a in (("Senior 65+ 3-course menu, $39, daily until 6pm", "senior"), ("Seniors 55+ salad bar $12.99", "senior"),
                 ("Military menu: 3 courses for $39", "military"), ("Senior early-bird buffet $12.99", "senior"),
                 ("20% off every day for guests 62 and older", "senior"), ("10% off for AARP members", "senior"),
                 ("Veterans 10% off", "military"), ("First responders get 20% off", "first_responder")):
        assert tag(t) == {a}, (t, tag(t))


def test_a_group_the_words_only_mention_is_not_the_offers():
    tag = lambda t, s="": set(O.tag(t, s)["audience"])  # noqa: E731
    assert not tag("$3.50 slices, daily until 6pm", "listed after the Military Monday special, so its relation is unclear")
    assert not tag("Happy hour: 50% off apps", "Dine in only; cannot be combined with military discount")
    assert not tag("$10 off your check", "Present your [ride share] receipt to bar staff for $10 off")       # who to show it to
    assert not tag("Free dessert", "show this text to the restaurant staff")
    for t in ("20% off, open to bar staff", "We give 25% off to all restaurant staff", "Half off to restaurant workers with a pay stub"):
        assert tag(t) == {"industry"}, t
    assert not tag("Senior chef's tasting menu $90") and not tag("Nurse Bettie: $4 well drinks")
    assert not tag("Weekday buffet $15.99 adults, $14.99 seniors")                         # a price for everyone
    assert not tag("Sunday brunch buffet | adult brunch buffet | senior brunch buffet | kids brunch buffet")
    slip = {"title": "$6 off any large pizza after 9pm", "summary": "", "tags": {"gate": ["student"]}}         # a bare gate
    assert R.condition_of(slip) == "students only"
    assert R.condition_of({**slip, "evidence": [{"quote": "late night $6 off any large pizza"}]}) is None, "the page's words are held"
    card = {"title": "50% off drinks", "tags": {"gate": ["card"]}, "evidence": [{"quote": "50% off drinks"}]}
    assert R.condition_of(card) == R.AUDIENCE_GATES["card"], "a gate that is no group is not judged by the group's words"
    row = {"title": "$3.50 slices, daily until 6pm", "summary": "listed after the Military Monday special"}
    assert not [c for c in C.derive(row) if c["kind"] == "audience"]


if __name__ == "__main__":
    fns, bad = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)], 0
    for fn in fns:
        try:
            fn()
            print("ok", fn.__name__)
        except AssertionError as e:
            bad += 1
            print("FAILED", fn.__name__, str(e)[:300])
    print(f"{len(fns) - bad}/{len(fns)} passed")
    sys.exit(1 if bad else 0)
