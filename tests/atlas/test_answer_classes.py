#!/usr/bin/env python3
"""Three classes of bad answer (2026-12-21; docs/DECISIONS.md): a source dated in the past, free entry on a food ask, a
general chain offer on a meal ask. Hermetic: pure functions, the ranker, and a throwaway store.

    python3 tests/atlas/test_answer_classes.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
os.environ["DEALFINDER_ATLAS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
from dealfinder.atlas import answer_fit as F  # noqa: E402
from dealfinder.atlas import intent as I  # noqa: E402
from dealfinder.atlas import past_dated as P  # noqa: E402
from dealfinder.atlas import rank as R  # noqa: E402
from dealfinder.atlas import search as S  # noqa: E402
from dealfinder.atlas import store, tiers  # noqa: E402
from test_rank import D  # noqa: E402

TODAY = date(2026, 12, 21)
NOON = datetime(2026, 12, 22, 12, 15, tzinfo=ZoneInfo("America/New_York"))


class off:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        os.environ[self.name] = "0"

    def __exit__(self, *a):
        os.environ.pop(self.name, None)


def judge(title="Happy hour", summary="", quote="", url="https://v.com/menu", valid_to="", today=TODAY):
    got = P.judge(title, summary, quote, url, valid_to, today)
    return got and (got[0], got[1])


def test_past_dated_sources():
    D, O = P.DATED, P.OVER
    assert judge(url="https://v.com/wp-content/uploads/Happy-Hour-Syrah-Menu-2025-v4.pdf") == (D, "menu dated 2025")
    assert judge(url="https://v.com/s/Lunch_8.12.25.pdf") == (D, "menu dated 2025")
    assert judge(url="https://v.com/s/HH-Menu-Summer-26.pdf") == (D, "menu dated summer 2026")
    assert judge(summary="Tacos $3. The menu is labelled 2024.") == (D, "menu dated 2024")
    assert judge(summary="$30 off with code x, exp 5/31/25")[0] == O
    assert judge(summary="$11 per a post dated 2013-10-13, so it may be out of date")[0] == O
    # the same post, but the offer's own words say it recurs: a lead, not dropped
    assert judge(title="$3 tacos every Tuesday", summary="per a post dated 2013-10-13")[0] == D


def test_past_dated_is_not_a_copyright_vintage_or_upload_year():
    for kw in ({"summary": "the page carries a 2023 copyright"}, {"quote": "© 2019 v. all rights reserved"},
               {"quote": "2022 merlot $9, family owned since 2011"}, {"url": "https://v.com/uploads/2025/08/menu.pdf"},
               {"url": "https://v.com/menu-2022"}, {"url": "https://v.com/s/2025-2026-menu.pdf"},
               {"url": "https://v.com/uploads/2026/10/Lunch-07.26.2024.pdf"}, {"summary": "valid 12/01/25 to 12/31/26"},
               {"url": "https://v.com/s/HH-2025.pdf", "valid_to": "2027-01-31"},
               {"url": "https://v.com/s/Winter-2026.pdf"}, {"title": "Happy hour until 6pm", "summary": "pick 5/6 items"}):
        assert judge(**kw) is None, (kw, judge(**kw))
    # a "2026" menu does not turn old on New Year's Day
    u = "https://v.com/s/HH-2026.pdf"
    assert judge(url=u, today=date(2027, 1, 5)) is None and judge(url=u, today=date(2027, 7, 5))


def _store_row(con, i, url, summary="", quote="happy hour $5 drafts mon-fri 3-6pm"):
    now = store.now_iso()
    con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES (?,?,?,?,?)",
                (f"v{i}", f"Bar {i}", 32.7, -117.1, store.cell_of(32.7, -117.1)))
    con.execute("INSERT INTO deals (deal_id, venue_id, scope, title, summary, status, first_seen, last_checked, trust) "
                "VALUES (?,?,'venue','Happy hour $5 drafts',?,'active',?,?,'confirmed')", (f"d{i}", f"v{i}", summary, now, now))
    con.execute("INSERT INTO evidence (deal_id, url, kind, quote, page_confirmed, checked_at) VALUES (?,?,'venue_site',?,1,?)",
                (f"d{i}", url, quote, now))
    con.execute("INSERT INTO deal_tier (deal_id, tier, page_checked, src, reasons) VALUES (?,'confirmed',?,'site','')",
                (f"d{i}", now))


def test_past_dated_at_read_time():
    con = store.connect()
    _store_row(con, 1, "https://bar1.com/s/HH-2020.pdf")
    _store_row(con, 2, "https://bar2.com/happy-hour")
    _store_row(con, 3, "https://bar3.com/specials", summary="$5 drafts, exp 5/31/20", quote="$5 drafts")
    _store_row(con, 4, "https://bar4.com/events/2020/7/12/daily-specials")     # no stored text: the address is not enough
    con.commit()
    ids = ["d1", "d2", "d3", "d4"]
    t = tiers.load(con, ids)
    assert (t["d1"]["tier"], t["d1"]["past_dated"]) == ("stated", "menu dated 2020"), t["d1"]
    assert t["d2"]["tier"] == "confirmed" and "past_dated" not in t["d2"], t["d2"]
    assert t["d3"]["tier"] == "unserved" and P.OVER in t["d3"]["reasons"], t["d3"]
    assert t["d4"]["tier"] == "confirmed", t["d4"]
    assert con.execute("SELECT COUNT(*) FROM deal_tier WHERE tier='confirmed'").fetchone()[0] == 4      # nothing written
    assert not S.page_times({"tier_reasons": t["d1"]["reasons"], "start_time": "15:00"})
    with off(P.SWITCH):
        assert {x["tier"] for x in tiers.load(con, ids).values()} == {"confirmed"}
    con.close()


def ev(title, *items):
    return F.event_only({"title": title, "items": [{"name": n} for n in items]})


def test_event_only():
    for t in ("Free pool, Mon & Sun", "No cover with guest list sign-up", "Free pool with food or drink purchase, Thu",
              "Half-off all games, daily 2-7pm", "20% off lane reservations with code TURKEY20", "Free jukebox, Mon",
              "Free games in the game hall with no cover", "Ladies free entry early, Sat until 10pm",
              "15% off parties & events with code CHEER15", "Free show ticket with a toy donation"):
        assert ev(t), t
    # anything to eat or drink beside it keeps the row
    for t in ("Free pool and $5 Modelo drafts", "$1 wings and free cover for all ladies", "Free popcorn at movie night",
              "Free pool with any lunch purchase", "Happy hour & free pool all day", "Free food during Packer games",
              "Specials! $6.99 cheeseburger & fries | free pool", "Free Sunday day party entry with brunch",
              "Buy 6 wings, get 6 free during football games", "Kids eat free on Tuesdays", "$5 off a party platter"):
        assert not ev(t), t
    assert not ev("Free entry, Thu", "welcome drink")


def sv(title, *items):
    return F.service_only({"title": title, "items": [{"name": n} for n in items]})


def test_service_only():
    """(2026-12-22) a healer above a cafe, a massage, a hotel rate: nothing to eat or drink, said by the row's items."""
    for t, i in (("15% off sessions with Chad, Wed 8am-4pm", "session with chad"), ("15-minute massage for $20", "15-minute massage"),
                 ("Free 1-hour session for two", "1-hour session for two"), ("Book early and save up to 20%", "best available room rates"),
                 ("Free oracle reading with Sunday Reset session", "oracle reading"), ("Free gift wrapping", "gift wrapping")):
        assert sv(t, i) and F.not_food({"title": t, "items": [{"name": i}]}), t
    for t, *i in (("$4 Founders All Day session IPA", "session ipa"), ("$3 sessions on Mondays", "session"),
                  ("Free parking and $5 burgers", "parking", "burger"), ("$5 burgers with free parking", "burger with free parking"),
                  ("Students eat free with a $20 day pass", "meal with $20 day pass"), ("$20 off your visit",)):
        assert not sv(t, *i), t
    assert not ev("Two complimentary drink tickets, Thu", "two drink tickets")


def test_activity_ask():
    ask = lambda q: F.activity_ask(I.parse(q, NOON))  # noqa: E731
    for q in ("free events tonight", "live music tonight", "wings and free pool", "bowling deals", "massage deals", "golf simulator", "mechanical bull"):
        assert ask(q), q
    for q in ("lunch special", "food deals", "tacos", "hot dogs", "red bull and vodka", "free food", "deals", "drinks", "happy hour"):
        assert not ask(q), q


def chain(title, items=(), **kw):
    return {"title": title, "scope": "brand", "brand_key": "x", "items": [{"name": n} for n in items], **kw}


def test_general_chain():
    for t in ("20% off regular menu-price items, limited time", "Take-home classic entrée for $6 with any entrée purchase",
              "Free guac on create-your-own entrées", "Kids eat free on Mondays", "Free small chili with $5 qualifying purchase",
              "10% off appetizers and desserts", "$5 martinis and margaritas on Mondays", "Baker's dozen bagels for $9",
              "$4.99 entrée with a $25+ Power Card purchase"):
        assert F.general_chain(chain(t), "lunch"), t
    for t in ("Lunch specials from $9.99, daily 11am-4pm", "$7.99 dave's single, small fry and small soft drink combo",
              "Luxe Box $5 Classic, $7 Supreme", "Papa Pairings: two or more eligible items from $6.99 each",
              "BOGO pizzas, flatbreads & calzones every Wednesday", "3-course meal from $30 per person",
              "$1 off premium combo for breakfast, lunch or dinner", "Fish & chips with free soup or salad for $13.49"):
        assert not F.general_chain(chain(t), "lunch"), t
    lunch = chain("Lunch specials from $9.99, daily 11am-4pm", start_time="11:00", end_time="16:00")
    assert F.general_chain(chain("Pizza $6.99, Hot-N-Ready", start_time="16:00", end_time="20:00"), "lunch")
    assert F.general_chain(lunch, "dinner") and not F.general_chain(lunch, None)
    assert not F.general_chain({**chain("20% off everything"), "scope": "venue"}, "lunch")     # a local row is not judged
    with off("ATLAS_CHAIN_MEAL_FIT"):
        assert not F.general_chain(chain("Kids eat free on Mondays"), "lunch")


_N = [0]


def row(title, name, brand=None, dist=300, **kw):
    _N[0] += 1
    kw = {"start_time": None, "end_time": None, "items": [{"name": title.lower(), "price": kw.get("price")}], **kw}
    return D(_N[0], title, dist=dist, brand=brand, venue=name if brand else None, scope="brand" if brand else "venue",
             brand_key=brand, tags={"basis": ["time_limited"]},
             venue_extra={"name": name, "opening_hours": "Mo-Su 07:00-23:00"}, **kw)


def find(rows, q="lunch special"):
    return R.rank_find(rows, {"now": NOON, "near_m": 1600, "intent": I.parse(q, NOON)})["deals"]


def test_general_chain_ranks_after_the_meal_and_still_fills():
    off20 = row("20% off regular menu-price items, limited time", "Papa John's", "papa johns", 200, kind="percent")
    meal = row("$7.99 single, small fry and small drink combo", "Wendy's", "wendys", 1900, price=7.99)
    got = find([off20, meal])
    assert [d["deal_id"] for d in got] == [meal["deal_id"], off20["deal_id"]], [(d["title"], d["label"]) for d in got]
    assert "general chain offer, not a lunch deal" in got[1]["label"] and "general" not in got[0]["label"]
    assert "_general" not in got[1]
    only = find([off20])                                  # nothing else: it is shown
    assert [d["deal_id"] for d in only] == [off20["deal_id"]], only
    assert "general" not in find([off20], "food deals")[0]["label"]          # no meal asked: not judged
    with off("ATLAS_CHAIN_MEAL_FIT"):
        assert find([off20, meal])[0]["deal_id"] == off20["deal_id"]


def test_a_chains_own_meal_stands_for_it():
    off20 = row("20% off regular menu-price items, limited time", "Papa John's", "papa johns", 200, kind="percent")
    pie = {**row("Large 1-topping pizza $8.99, carryout", "Papa John's", "papa johns", 200, price=8.99), "venue": off20["venue"]}
    assert [d["deal_id"] for d in find([off20, pie])][:1] == [pie["deal_id"]]


def test_past_dated_ranks_after_current_rows_of_its_group():
    kw = dict(price=12, start_time="11:00", end_time="15:00")
    old = {**row("$12 lunch special: turkey club sandwich", "Old Cafe", dist=100, **kw), "past_dated": "menu dated 2025"}
    new = row("$11 lunch special: chicken pasta bowl", "New Grill", dist=900, **kw)
    assert [d["deal_id"] for d in find([old, new])] == [new["deal_id"], old["deal_id"]]
    ctx = {"now": NOON, "intent": I.parse("", NOON), "paging": True}      # no words: rank_all
    both = [{**old, "past_dated": "menu dated 2025"}, new]
    assert [d["deal_id"] for d in R.rank_all(both, ctx)["deals"]] == [new["deal_id"], old["deal_id"]]
    both[0].pop("past_dated")
    assert R.rank_all(both, ctx)["deals"][0]["deal_id"] == old["deal_id"]


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    bad = 0
    for k, f in fns:
        try:
            f()
            print("ok", k)
        except Exception as e:  # noqa: BLE001
            bad += 1
            print("FAIL", k, repr(e)[:600])
    print(f"{len(fns) - bad}/{len(fns)} passed")
    sys.exit(1 if bad else 0)
