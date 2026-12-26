#!/usr/bin/env python3
"""Serving review of 2026-12-14 (docs/DECISIONS.md "What 'best' means, and how the ranking is measured"; "Serving
review: misses that were stored but not returned"): what "best" is (rank.best_score and the tier order), two
different offers in one window are not one offer (rank._superseded), a place's other offers on at the moment ride on
its row (search.also_here), a venue asked by another name (search.site_name_match, asked_name), and the ranking
metric of tests/agent_eval/rank_quality.py. Offline: the fixtures and stubs of test_search.py (a temp graph DB, no
network, no model).

  .venv/bin/python tests/atlas/test_serving_review.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent_eval"))
import test_search as T  # noqa: E402  (its stubs and helpers; registers the temp DB before atlas is imported)

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import rank as R  # noqa: E402

S = T.S
NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 10, 17, 0, tzinfo=NY)          # a Tuesday, 5pm

HERE = (37.9000, -94.1000)                               # an area of this file's own
NEAR = {"lat": HERE[0], "lon": HERE[1]}
AT = T.on_weekday(HERE, 1, 17)                           # the coming Tuesday, 5pm, on the place's clock
V_TAP = T.venue(HERE, 120, 40, "North Taproom", website="https://northtaproom.example")
ID_TAP_HH = T.deal(V_TAP, "$2 off drafts, house wine and wells", start="15:00", end="18:00",
                   items=[{"name": "drafts", "price": None}], deal_type="happy_hour")
ID_TAP_TACO = T.deal(V_TAP, "Taco Tuesday: $2 tacos and $5 margaritas", days=[1], start="11:00", end="22:00",
                     dayparts=("dinner",), cats=("food", "drinks"), deal_type="special",
                     items=[{"name": "tacos", "price": 2}, {"name": "margaritas", "price": 5}])
ID_TAP_SUN = T.deal(V_TAP, "Sunday brunch: $15 bottomless mimosas", days=[6], start="11:00", end="15:00",
                    dayparts=("brunch",), deal_type="special", items=[{"name": "bottomless mimosas", "price": 15}])
V_PIE = T.venue(HERE, -150, 60, "Solana Hills Pizza", amenity="restaurant", addr="124 S Solana Hills Dr",
                website="https://www.crustandbrew.example/")
ID_PIE = T.deal(V_PIE, "$8 pizza and a pint", start="15:00", end="20:00", dayparts=("happy_hour",),
                cats=("food", "drinks"), deal_type="combo", items=[{"name": "pizza and a pint", "price": 8}])
AREA2 = (38.3000, -94.6000)
AT2 = T.on_weekday(AREA2, 1, 17)
V_CRUST = T.venue(AREA2, 300, -200, "Crust Pizzeria", amenity="restaurant", addr="9 Main St",
                  website="https://crustpizzeria.example/")
ID_CRUST = T.deal(V_CRUST, "$1 off slices", start="15:00", end="20:00", deal_type="amount_off",
                  items=[{"name": "slices"}])
for did in (ID_TAP_HH, ID_TAP_TACO, ID_TAP_SUN, ID_PIE, ID_CRUST):
    T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
                  (did, T.store.now_iso(), T.store.now_iso()))
T.con.commit()


def near(**kw):
    return V.deals_near_v2(**{"near": NEAR, "at": AT, **kw})


# ------------------------------------------------------------------ what "best" is

def W(**kw):
    return {"value": 0.6, "trust": 1.0, "freshness": 1.0, "time_fit": 1.0, "distance": 0.8, "intent_fit": 1.0,
            "novelty": 1.0, **kw}


def test_best_score_is_the_product_of_the_declared_factors():
    assert [k for k, _ in R.BEST_FACTORS] == ["value", "trust", "freshness", "time_fit", "distance", "intent_fit", "novelty"]
    w = W()
    prod = 1.0
    for k, _ in R.BEST_FACTORS:
        prod *= w[k]
    assert abs(R.best_score(w) - prod) < 1e-12
    assert R.best_score({}) == 1.0, "a factor not given counts 1.0"
    assert abs(R.best_score(W(value=0.4), cheap=True) - R.best_score(W(value=0.4)) * 0.7) < 1e-12


def test_best_score_moves_the_right_way_on_each_factor():
    base = R.best_score(W())
    assert R.best_score(W(value=0.9)) > base, "a bigger saving"
    assert R.best_score(W(distance=0.9)) > base, "nearer"
    assert R.best_score(W(time_fit=R.FIT["on_now"])) > R.best_score(W(time_fit=R.FIT["starts_soon"])) > \
        R.best_score(W(time_fit=R.FIT["later_today"])) > R.best_score(W(time_fit=R.FIT["other_day"])), "on now first"
    assert R.best_score(W(trust=R.TRUST_FACTOR["confirmed"])) > R.best_score(W(trust=R.TRUST_FACTOR["reported"])), \
        "the venue's own page over a third party"
    assert R.best_score(W(freshness=1.0)) > R.best_score(W(freshness=0.6)), "read recently"
    assert R.best_score(W(intent_fit=1.0)) > R.best_score(W(intent_fit=0.85)), "what was asked for"
    # a weak factor cannot be rescued by the others (a product, not a sum)
    assert R.best_score(W(value=1.0, distance=0.05)) < R.best_score(W(value=0.5, distance=0.5))


def D(i, title, venue=None, dist=300, **kw):
    v = {"venue_id": venue or f"node/{i}", "name": f"Venue {venue or i}", "distance_m": dist}
    d = {"deal_id": f"{i:016x}", "scope": "venue", "title": title, "trust": "confirmed", "status": "active",
         "last_checked": datetime(2026, 11, 9, 12, 0, tzinfo=NY).isoformat(), "start_time": "16:00", "end_time": "19:00",
         "venue": v, "tags": {}}
    d.update(kw)
    d["value"] = R.value_of(d)
    return d


def test_tier_order_on_now_before_later_and_other_days_whatever_the_value():
    on = D(1, "$1 off drafts", dist=600)                                             # weak, but on now
    later = D(2, "$1 oysters and $5 martinis", start_time="20:00", end_time="23:00")  # strong, later today
    other = D(3, "Half-price bottles of wine", days=[3])                              # strong, another day
    out = R.rank_all([other, later, on], {"now": NOW, "paging": True})["deals"]
    assert [d["deal_id"] for d in out] == [on["deal_id"], later["deal_id"], other["deal_id"]], [d["title"] for d in out]
    near_ = D(4, "$5 drafts and $6 wine", dist=200)
    far = D(5, "$5 drafts and $6 wine", dist=1500, venue="far")
    out = R.rank([far, near_], {"now": NOW})
    assert out[0]["deal_id"] == near_["deal_id"], "the same offer nearer first"


# ------------------------------------------------------------------ two offers in one window are two offers

def test_a_priced_happy_hour_is_not_a_copy_of_another_offer_in_its_window():
    # Locksmith Bar (Washington Heights, truth f1204:nyc-washhts-09): its priced happy hour (stated) was dropped as a
    # weaker copy of its "$20 Girl Dinner" (confirmed), both Mon-Fri 4-7pm, read off one page
    wk = [0, 1, 2, 3, 4]
    hh = D(1, "Happy hour: $6 beer, $7 wine, $10 frozen margaritas, food from $5, Mon-Fri 4-7pm", venue="lock",
           days=wk, deal_type="happy_hour", serve_tier="stated")
    gd = D(2, "$20 Girl Dinner: martini, caesar salad and parm truffle fries, Mon-Fri 4-7pm", venue="lock",
           days=wk, deal_type="happy_hour", serve_tier="confirmed")
    assert R._superseded([hh, gd]) == set()
    out = R.rank_all([hh, gd], {"now": NOW, "paging": True})
    assert {d["deal_id"] for d in out["deals"]} == {hh["deal_id"], gd["deal_id"]}
    # a real second version still gives way: the same prices and words, one firmer
    a = D(3, "$19 lunch special Mon-Fri 12-5pm: boss burger, steak & eggs, or grilled chicken caesar", venue="b",
          days=wk, start_time="12:00", end_time="17:00", serve_tier="stated")
    b = D(4, "$19 lunch special, Mon-Fri 12-5pm, also available for takeout", venue="b", days=wk,
          start_time="12:00", end_time="17:00", serve_tier="confirmed")
    assert R._superseded([a, b]) == {a["deal_id"]}
    # ... and a one-night special inside the wider window is its own offer
    wine = D(5, "Wine Wednesday: $10 off our house wines and beer", venue="c", days=[2], start_time="17:00",
             end_time="21:00", serve_tier="stated")
    hh2 = D(6, "Happy hour Tue-Sat 4-7pm: $6 bottled beer, $8 draft beer, $10 house wine", venue="c",
            days=[1, 2, 3, 4, 5], deal_type="happy_hour", serve_tier="confirmed")
    assert R._superseded([wine, hh2]) == set()


def test_content_tokens_leave_the_schedule_out():
    t = R._content_tokens({"title": "Happy hour: $6.00 beer, Mon-Fri 4-7pm"})
    assert t == frozenset({"$6", "beer"}), t


def test_a_days_unlisted_deal_next_door_beats_a_sure_deal_beyond_a_20_minute_walk():
    # real-use eval, 2026-12-14: "Happy hour 4-6pm" 200 m away (days not listed) sat under 100+ on-now rows 2-5 km out
    un = D(1, "Happy hour: $5 pints, $10 wines", tags={"basis": ["days_unstated"]}, dist=200)
    far = D(2, "$7 drafts and $9 wine", days=[1], dist=3000)
    near_sure = D(3, "$6 drafts", days=[1], dist=1200)
    out = R.rank_all([far, un], {"now": NOW, "paging": True})["deals"]
    assert [d["deal_id"] for d in out] == [un["deal_id"], far["deal_id"]], [(d["title"], d["rank_tier"]) for d in out]
    assert out[0]["rank_tier"] == R.TIER_NOW and out[0]["when"]["status"] == "unconfirmed" and out[0]["when"]["hedged"]
    out = R.rank_all([far, un, near_sure], {"now": NOW, "paging": True})["deals"]
    assert [d["deal_id"] for d in out] == [near_sure["deal_id"], un["deal_id"], far["deal_id"]], \
        "within the walk a stated deal still comes first"
    gone = D(4, "Happy hour: $5 pints", tags={"basis": ["days_unstated"]}, dist=2500)
    assert R.rank_all([gone], {"now": NOW, "paging": True})["deals"][0]["rank_tier"] == R.TIER_UNCONFIRMED


def test_a_priced_title_outranks_a_stale_no_prices_marker():
    d = D(1, "Happy hour 3-6pm Mon-Fri: $5 cheese quesadilla, $7 smashburger", tags={"basis": ["no_prices"]})
    assert R.has_terms(d)
    assert not R.has_terms(D(2, "Happy hour 3-6pm Mon-Fri", tags={"basis": ["no_prices"]}))
    assert not R.has_terms(D(3, "$5 drafts", tags={"quality": ["no_terms"]})), "ingest's quality marker still decides"


def test_tonight_said_in_the_evening_means_now():
    from dealfinder.atlas import intent as I
    ny = ZoneInfo("America/New_York")
    at = datetime(2026, 12, 16, 17, 30, tzinfo=ny)
    p = I.parse("dollar oysters tonight", at)
    assert p.get("when") is None and p.get("when_source") == "now", p.get("when")
    p = I.parse("dollar oysters tonight", datetime(2026, 12, 16, 12, 0, tzinfo=ny))
    assert p.get("when") is not None and p["when"].hour == 19, "said at noon, tonight is still 7pm"


def test_a_deal_is_never_on_on_a_day_the_venues_hours_say_it_is_closed():
    # 12-15 precision read: Dziupla "Happy hour Mon-Fri 4-7pm" at a place whose hours say closed Monday and Tuesday
    dz = {"opening_hours": "Mo-Tu off; We-Su 12:00-22:00", "amenity": "restaurant"}
    hh = {"title": "Happy hour Mon-Fri 4-7pm: $4 beer, $5 wine", "days": [0, 1, 2, 3, 4], "start_time": "16:00",
          "end_time": "19:00"}
    mon = datetime(2026, 12, 14, 17, 0, tzinfo=NY)
    s = R.time_status(hh, dz, mon)
    assert s["status"] == "other_day" and s["text"].startswith("Wed"), s        # not "likely on now" on a closed day
    assert R.time_status(hh, dz, mon + timedelta(days=2))["status"] == "on_now"
    assert R.schedule_text(hh, dz) == "Wed-Fri 4-7pm"
    assert R.title_open_days(hh["title"], hh, dz) == "Happy hour Wed-Fri 4-7pm: $4 beer, $5 wine"
    # every stated day closed: one of the two is wrong, hedged as before (not dropped)
    tue = {"title": "Tuesday: $5 tacos", "days": [1]}
    assert R.open_days_only(tue, dz) is tue
    # hours unknown: unchanged
    assert R.open_days_only(hh, {"opening_hours": None}) is hh


# ------------------------------------------------------------------ a place's other offers ride on its row

def test_a_place_with_two_offers_on_now_lists_the_other_on_its_row():
    r = near()
    rows = {d["id"]: d for d in r["deals"]}
    tap = [d for d in r["deals"] if d["venue"]["name"] == "North Taproom"]
    assert len(tap) == 1, [d["title"] for d in r["deals"]]
    other = ID_TAP_TACO if tap[0]["id"] == ID_TAP_HH else ID_TAP_HH
    here = tap[0].get("also_here") or []
    assert [x["id"] for x in here][:1] == [other], here
    assert here[0]["title"] and here[0].get("when"), here
    sun = [x for x in here if x["id"] == ID_TAP_SUN]
    assert not sun or (sun == here[1:] and "Sun" in sun[0]["when"]), "Sunday's brunch comes after what is on, and says its day"
    assert all(x["id"] not in rows for x in here), "never a row of the page twice"


def test_also_here_is_pure_and_bounded():
    page = [{"deal_id": "a", "title": "Happy hour", "when": {}, "venue": {"venue_id": "v1"}}, {"deal_id": "b", "title": "b", "venue": {"venue_id": "v2"}, "chain": True}]
    pool = [{"deal_id": x, "venue": {"venue_id": "v1"}, "at_status": "on_now", "intent_matched": True, "score": s,
             "title": t, "when": {"text": "on now"}} for x, t, s in (("c", "$2 tacos", 0.2), ("d", "$3 soup", 0.9), ("e", "$4 fries", 0.5))]
    pool += [{"deal_id": "f", "venue": {"venue_id": "v1"}, "at_status": "other_day", "intent_matched": True, "title": "f"},
             {"deal_id": "g", "venue": {"venue_id": "v2"}, "at_status": "on_now", "intent_matched": True},
             {"deal_id": "h", "venue": {"venue_id": "v1"}, "at_status": "on_now", "intent_matched": True, "title": "h"}]
    got = S.also_here(page, pool, lambda x: {"id": x["deal_id"], "title": x["title"], "when": x["when"]})
    assert [x["id"] for x in got["a"]] == ["d", "e"], got          # best first, at most ALSO_HERE_MAX
    assert "b" not in got, "a chain's national offer gets none"


def test_also_here_orders_by_when_then_food_and_hides_what_needs_a_condition():
    def x(i, st, cat, **kw):
        return {"deal_id": i, "title": i, "venue": {"venue_id": "v1"}, "at_status": st, "score": 0.5, "tags": {"category": [cat]},
                "when": {"text": st}, **kw}
    page = [{"deal_id": "a", "title": "a", "venue": {"venue_id": "v1"}}]
    pool = [x("wine wed", "other_day", "drinks", score=0.9), x("tacos tue", "other_day", "food"), x("beer", "later_today", "drinks"),
            x("$5 wings on game days", "on_now", "food"), x("app", "on_now", "food", needs="the app"), x("odd", "conditional", "food"), x("said", "on_now", "food")]
    def ids(shown=()):
        return [l["id"] for l in S.also_here(page, pool, lambda d: {**d, "id": d["deal_id"]}, shown)["a"]]
    assert ids([pool[-1]]) == ["beer", "tacos tue"] and ids() == ["said", "beer"]
    # another day: the soonest first, and not the shown offer's own hours on that day
    pool = [x("$3 fish", "other_day", "food", days=[1]), x("$4 soup", "other_day", "food", days=[4]),
            x("$2 tacos again", "other_day", "food", days=[3])]
    pool[2]["title"] = "$2 tacos"
    got = S.also_here([{**page[0], "title": "$2 tacos", "days": [2]}], pool, lambda d: {**d, "id": d["deal_id"]}, (), 2)["a"]
    assert [l["id"] for l in got] == ["$4 soup", "$3 fish"], got


def test_also_here_leaves_out_a_restricted_offer_on_another_day():
    """(review of #411) rank gives another day's row the other-day tier, whatever condition it has."""
    x = lambda t, **kw: {"deal_id": t, "title": t, "venue": {"venue_id": "v1"}, "at_status": "other_day", **kw}   # noqa: E731
    pool = [x("10% off entrees for seniors 65"), x("Military monday! 10% off w/ a valid military id"), x("$6 beer", gates=["industry"]),
            x("$5 bloody marys", summary="Only during NFL Sunday Ticket games"), x("$4 soup")]
    got = S.also_here([x("$9 burger")], pool, lambda d: {**d, "id": d["deal_id"]})
    assert [l["id"] for l in got["$9 burger"]] == ["$4 soup"], got


def test_also_here_keeps_to_the_asks_daypart_and_day():
    """(review of #411) "lunch special" got "$10 Fireball, Wed, hours not listed"."""
    x = lambda t, st="other_day", **kw: {"deal_id": t, "title": t, "venue": {"venue_id": "v1"}, "at_status": st, **kw}   # noqa: E731
    pool = [x("$10 whiskey", days=[2], tags={"basis": ["hours_unstated"]}), x("$24 weekend brunch", start_time="12:00", end_time="15:00"),
            x("$12 lunch box"), x("$9 sandwiches", "on_now", start_time="11:00", end_time="15:00")]
    ids = lambda *a: [l["id"] for l in S.also_here([x("$5 soup")], pool, lambda d: {**d, "id": d["deal_id"]}, (), 1, *a).get("$5 soup", ())]   # noqa: E731
    assert ids(["lunch"]) == ["$9 sandwiches", "$12 lunch box"]
    assert ids(["lunch"], True) == ["$9 sandwiches"], "a named day: nothing from another one"


TACO = {"title": "$2.99 single tacos (carnitas, carne asada or chicken) on Tuesdays 10am-2pm, dine-in only", "days": [1],
        "start_time": "10:00", "end_time": "14:00"}
TACO_AGAIN = {**TACO, "title": "Taco tuesday$2.99 single taco, carnitas, carne asada or chicken. dine-in only, Tue 10am-2pm"}


def test_a_repeat_says_no_more_and_another_offer_does():
    from dealfinder.atlas.discover import says_no_more as says
    t = lambda title, **kw: {"title": title, "days": [2], "start_time": None, "end_time": None, **kw}   # noqa: E731
    assert says(TACO, TACO_AGAIN) and says(TACO_AGAIN, TACO)
    assert says(t("$6 mimosas and $7 bloody marys, Wed & Thu", days=[2, 3]), t("$6 mimosas, Wed"))
    for a, b in (("$4 beers, Wed", "$4 beers and $7 margaritas, Wed"), ("Senior menu: 3 courses $39", "Military menu: 3 courses $39"),
                 ("20% off bottles of wine", "25% off bottles of wine"), ("$20 off a party", "20% off a party"),
                 ("$20 raw bar special: martini and three oysters", "Martini hour: martinis"),
                 ("Happy hour: $10 cocktails, $7 drinks, Tue, Wed-Fri 4-6pm", "All-day happy hour: $10 cocktails, Tue"),
                 ("$5 house wines, free kids pasta", "$5 house wines, pasta free with any wine"),
                 ("Hot dogs or italian beef with fries, $5.95-$14.95", "Hot dog & fries $5.95"),
                 ("$2.50 wells, Tue 4-7pm", "$2.50 wells, Tue 4-7pm, 10pm-12am"),
                 ("Raw 2 roll special, tier 3", "Raw 2 roll special, tier 2"), ("$8 margaritas, Wed", "$8 margaritas all night Wed")):
        assert not says(t(a), t(b)), (a, b)
    assert not says(t("$5 drafts"), t("$5 drafts", days=[3])), "another day"
    assert not says(t("$5 drafts"), t("$5 drafts", days=None)), "every day, or days not listed, is not Wednesday"
    assert not says(t("$5 drafts", start_time="15:00"), t("$5 drafts", start_time="21:00")), "another time"


def test_also_here_never_repeats_the_row_or_itself():
    row = lambda i, d, s: {**d, "deal_id": i, "venue": {"venue_id": "v1"}, "at_status": "on_now", "score": s,   # noqa: E731
                           "when": {"text": "on now"}}
    soup = {**TACO, "title": "$4 soup of the day"}
    pool = [row("b", TACO_AGAIN, 0.9), row("c", soup, 0.8), row("d", {**soup, "title": "Soup of the day $4"}, 0.7),
            row("e", {**TACO, "title": "$3 horchata"}, 0.6)]
    got = S.also_here([row("a", TACO, 1.0)], pool, lambda x: {"id": x["deal_id"], "title": x["title"], "when": x["when"]})
    assert [x["id"] for x in got["a"]] == ["c", "e"], got
    # (review of #411) the same offer in other words, at other hours or on another day, is a repeat too
    for a, b in (("$2 oysters at happy hour", "$2 oysters at happy hour, all night Monday"),
                 ("$5 call drinks, $6 mini martinis, $15 pitchers, $20 app platters", "Happy hour: $5 you-call-it drinks, $15 pitchers, $6 mini martinis, $20 apps")):
        again = {**row("z", {"title": b, "days": [0], "start_time": "21:00", "end_time": None}, 0.9), "at_status": "other_day"}
        got = S.also_here([row("a", {**TACO, "title": a}, 1.0)], [again], lambda x: {"id": x["deal_id"], "title": x["title"]})
        assert not got, got


def test_typed_and_paged_answers_carry_no_also_here():
    r = near(filter={"deal_kind": ["happy_hour"]})
    assert not any(d.get("also_here") for d in r.get("deals") or []), "the typed path lists every row already"
    r1 = near()
    nxt = r1.get("next")
    if nxt:
        r2 = V.deals_near_v2(**{k: v for k, v in nxt.items()})
        assert not any(d.get("also_here") for d in r2.get("deals") or [])
    # /v2/deals (deals_near_me) is unchanged
    old = V.deals_near(lat=HERE[0], lon=HERE[1], when=AT)
    assert not any(d.get("also_here") for d in old.get("deals") or [])


# ------------------------------------------------------------------ a venue asked by another name

def test_site_label_and_site_name_match():
    assert S.site_label("https://www.crustandbrew.com/") == "crustandbrew"
    assert S.site_label("https://crustpizzeria.com/carmel-valley") is None, "a location page under a path"
    assert S.site_label("https://order.toast.com/") is None and S.site_label("https://abc.com") is None
    vs = [{"name": "Solana Hills Pizza", "website": "https://www.crustandbrew.com/", "distance_m": 50},
          {"name": "Taco Place", "website": "https://tacotuesday.com", "distance_m": 9}]
    for q in ("Crust and Brew", "crust n brew happy hour", "Crust & Brew"):
        got = S.site_name_match(q, vs)
        assert got and got[0]["name"] == "Solana Hills Pizza", (q, got)
    assert S.site_name_match("taco tuesday", vs) is None, "ask vocabulary alone is never a name"
    assert S.site_name_match("crust", vs) is None, "one word is the name matcher's job"


def test_asked_name_reads_the_name_as_typed():
    assert S.asked_name("does Crust & Brew have happy hour", "crust") == "Crust & Brew"
    assert S.asked_name("happy hour at the Crust and Brew tonight", "crust") == "Crust and Brew"
    assert S.asked_name("Crust and Brew Thursday", "crust") == "Crust and Brew"
    assert S.asked_name("crust and brew", "crust") is None, "not capitalised: nothing to quote"


def test_a_renamed_venue_is_found_by_its_website_and_the_answer_says_so():
    r = near(q="Crust and Brew happy hour")
    m = r.get("match") or {}
    assert m.get("venue") == "Solana Hills Pizza", (m, r.get("say"))
    assert [d["id"] for d in r["deals"]] == [ID_PIE], [d["title"] for d in r["deals"]]
    assert r["say"].startswith("'Crust and Brew' read as Solana Hills Pizza (124 S Solana Hills Dr), whose website"), r["say"]


def test_a_variant_name_says_which_venue_it_was_read_as():
    # the map's "Crust Pizzeria"; asked as "Crust and Brew" ("brew" is a beer word, so the name matched on "crust")
    r = V.deals_near_v2(near={"lat": AREA2[0], "lon": AREA2[1]}, at=AT2, q="Crust and Brew")
    m = r.get("match") or {}
    assert m.get("venue") == "Crust Pizzeria" and m.get("asked") == "Crust and Brew", (m, r.get("say"))
    assert r["say"].startswith("'Crust and Brew' read as Crust Pizzeria (9 Main St), the closest name we hold."), r["say"]
    for q in ("Crust Pizzeria", "deals at Crust", "Crust", "crust and brew"):   # the name, part of it, or not capitalised: nothing to say
        r = V.deals_near_v2(near={"lat": AREA2[0], "lon": AREA2[1]}, at=AT2, q=q)
        named = (r.get("match") or {}).get("venue") == "Crust Pizzeria"           # (2026-12-24: "crust" alone is an everyday word)
        assert named == (q in ("Crust Pizzeria", "deals at Crust")) and "read as" not in r["say"], (q, r["say"])
        assert "Crust Pizzeria" in {d["venue"]["name"] for d in r.get("deals", []) + r.get("also", [])}, q


# ------------------------------------------------------------------ the ranking metric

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
