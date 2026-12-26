"""Re-extraction rewrites that made a row wrong (2026-11-24, op59; docs/DECISIONS.md "Sibling pages before a
retirement", Fault 2): the ingest day and date rules, the locator's excluded days, and the writer's rewrite guard
(writer.rewrite_check; 2026-11-27: one behaviour, the row held from serving by atlas/doubt.py). Cases are the op59
rows, page words cut to what the rule reads.
Offline: a temp DB, no fetch, no LLM.

    .venv/bin/python tests/atlas/test_rewrite_guard.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_rewrite_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ["ATLAS_ROW_CHECK"] = "0"   # (2026-12-10) the row check is on by default; its own tests are test_row_check.py
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import discover, lineage as L, store, tiers, verify, writer as W  # noqa: E402

_n = [0]
# High Side (3994f64eabe276ab): the house white is $3.99; $2.99 is the Coors Light's and the jello shot's
HIGH_SIDE = ("happy hour drinks house red wine $3.99 house white wine $3.99 well liquor $3.99 draft microbrews $4.50 "
             "coors light $2.99 rafters delight pbr + jello shot $2.99 monday-thursday: 2-5 pm sunday: 11 am-9 pm "
             "all day happy hour contact 300 west sackett ave. salida, co 81201 " + "our patio on the river. " * 30)
HS_QUOTE = "happy hour drinks house red wine $3.99 house white wine $2.99 rafters delight pbr + jello shot monday-thursday: 2-5 pm"
# Sbicca (540cda5ef02b0393): an every-day offer with excluded holidays
SBICCA = ("happy hour 03:00 pm - 11:30 pm half off all bottles of wine, open to close! (not available on valentine's day, "
          "thanksgiving, christmas eve or new year's eve) " + "ocean views from every table in del mar. " * 30)
SB_QUOTE = ("half off all bottles of wine, open to close! (not available on valentine's day, thanksgiving, christmas eve "
            "or new year's eve)")
# World Famous (b889f9554a365667): "weekend" is the brunch's, in the sentence before a today's-specials widget
WORLD = ("join us for breakfast, lunch, dinner, happy hour and weekend brunch. read more about us today's happy hour "
         "$3 shrimp tacos 04:00 pm - 09:30 pm all specials special events " + "fresh seafood on the beach. " * 30)
WF_QUOTE = "today's happy hour $3 shrimp tacos 04:00 pm - 09:30 pm"


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                "('node/1', 'High Side', 'high side', 'bar', 38.53, -105.99, ?, 'https://hs.test/', 'osm')",
                (store.cell_of(38.53, -105.99),))
    con.commit()
    return con


def row(**kw):
    r = {"deal_id": "r1", "scope": "venue", "venue_id": "node/1", "title": "Mon-Thu 2-5pm happy hour: $3.99 house white",
         "items": [{"name": "house white wine", "price": 3.99, "regular_price": None}], "deal_type": "happy_hour",
         "days": [0, 1, 2, 3], "start_time": "14:00", "end_time": "17:00", "price": 3.99, "trust": "confirmed",
         "status": "active", "channel": "in_store"}
    r.update(kw)
    return r


EV = [{"url": "https://hs.test/hh", "host": "hs.test", "kind": "venue_site", "quote": HS_QUOTE, "page_confirmed": 1,
       "checked_at": "2026-11-24T16:00:00+00:00"}]


def write(con, r, text, quote=HS_QUOTE, tags=None):
    ev = [dict(EV[0], quote=quote)]
    did = W.write_local(con, r, tags or {"basis": ["time_limited"]}, ev, source="refresh", page_text=text,
                        page_url=ev[0]["url"], fetched_at=ev[0]["checked_at"])
    con.commit()
    return did


# ---------------------------------------------------------------------------------------------- ingest rules
def test_days_read_from_emphasis_exclusions_and_product_names():
    assert discover.days_from_text("every single day (yes, even weekends!)") is None, "every day, not Sat-Sun"
    assert discover.days_from_text("daily 3-6pm, including weekends") is None
    assert discover.days_from_text("happy hour 3-6pm excluding saturday and sunday") == [0, 1, 2, 3, 4]
    assert discover.days_from_text("half off wine except weekends") == [0, 1, 2, 3, 4], "was Sat-Sun"
    assert discover.days_from_text("it's happy hour! sun cruiser vodka iced tea $7, samuel adams draft $7") is None, \
        "a folded 'sun cruiser' is a drink, not Sunday (Rumours, b72c391f90cdb7d1)"
    for s, want in (("sat & sun 11-3", [5, 6]), ("sun brunch", [6]), ("sun 4-7pm", [6]), ("fri-sun", [4, 5, 6]),
                    ("brunch sat and sun", [5, 6]), ("weekends only", [5, 6]), ("Sun Cruiser $7", None)):
        assert discover.days_from_text(s) == want, (s, discover.days_from_text(s))


def test_review65_a_sun_in_a_day_list_is_sunday_and_blackout_wednesday_is_an_event():
    # (review of #65) the lower-case "sun" rule read Saturday only on 13 active rows' quotes
    for s, want in (("kids eat free every sat & sun enjoy 1 free kids box", [5, 6]),
                    ("le parisien bistrot 0 sat & sun prix fixe brunch $22.95 with coffee.", [5, 6]),
                    ("join us daily from 3-5 pm mon-fri & 12-3 sat & sun for happy hour specials", list(range(7))),
                    ("brunch available sat & sun. daily specials $ 10 soup", [5, 6]),
                    ("fri, sat, sun cruiser buckets", [4, 5, 6])):
        assert discover.days_from_text(s) == want, (s, discover.days_from_text(s))
    assert 6 in discover.days_from_text("happy hour mon fri sat sun seven days a week 4pm 2am")
    assert discover.days_from_text("$5 white claws & sun cruisers") is None, "the product rule still holds"
    t = "$1.50 whole wings and extended happy hour 4:30-9pm, Blackout Wednesday Nov 25"   # 2d865ab547a40a04
    assert discover.one_off_dates(t, "2026-11-24")[:2] == ("2026-11-25", "2026-11-25"), discover.one_off_dates(t, "2026-11-24")
    assert discover.one_off_dates("half off wine (blackout dates: christmas eve)", "2026-11-24") == (None, None, None)


def test_review65_the_day_before_closed_is_the_closed_one():
    # "tuesday closed wednesday local craft pints", "tues - closed mon,wed - fri - 4p": the run after is open
    for text, run in (("tuesday closed wednesday local craft pints - $3.50", "wednesday"),
                      ("fall hours: tues - closed mon,wed - fri - 4p - 9:00p.", "mon,wed"),
                      ("tuesday: closed monday , wednesday, thursday, friday: 4pm - 7pm", "monday")):
        assert not L.day_excluded(text, text.index(run)), text
    assert L.day_excluded("mon-fri, closed on sunday", 23) and L.day_excluded("happy hour, closed sundays", 19)


def test_excluded_holidays_are_not_the_offers_dates():
    t = "Half off all bottles of wine, 3pm-11:30pm (not on Thanksgiving, Valentine's, Christmas Eve or NYE)"
    assert discover.one_off_dates(t, "2026-11-24") == (None, None, None), "Sbicca was stored valid on Dec 24 only"
    assert discover.one_off_dates("Christmas Eve prix fixe, not available for takeout", "2026-11-24")[:2] == \
        ("2026-12-24", "2026-12-24")
    assert discover.one_off_dates("Thanksgiving dinner $45", "2026-11-24")[2] == "event"


def test_the_locator_never_takes_excluded_days_as_the_days():
    text = "half off wine all day, excluding saturday and sunday. " + "views. " * 40
    fs = L.locate({"title": "Half off wine", "items": [], "days": [5, 6]}, "half off wine all day, excluding saturday and sunday",
                  text, {"basis": []})
    d = [f for f in fs if f["field"] == "days"][0]
    assert d["how"] == "none" and not d["agrees"], d
    assert L.day_excluded("mon-fri, closed on sunday", 23) and not L.day_excluded("sat & sun 11-3", 0)
    assert L.LOCATOR_V == 2


# ---------------------------------------------------------------------------------------------- the rewrite guard
def test_rewrite_check_names_contradicted_and_unlocated_terms():
    before = W._terms_row(row())
    bad = W.rewrite_check(before, row(items=[{"name": "house white wine", "price": 2.99}], price=2.99,
                                      title="Mon-Thu 2-5pm happy hour: $2.99 house white"), {}, HS_QUOTE, HIGH_SIDE)
    assert [k for k, _w in bad] == ["contradicted"] and "another price beside it" in bad[0][1], bad
    assert W.price_bound("house white wine", 3.99, HIGH_SIDE) is True and W.price_bound("house white wine", 2.99, HIGH_SIDE) is False
    sb = W.rewrite_check(W._terms_row(row(days=None, items=[], price=None)),
                         row(days=None, items=[{"name": "bottles of wine", "price": None}], price=None,
                             valid_from="2026-12-24", valid_to="2026-12-24", start_time="15:00", end_time="23:30"),
                         {"basis": ["days_unstated"]}, SB_QUOTE, SBICCA)
    assert ("contradicted", "valid_from 2026-12-24: named only in an exclusion (a day the offer is not on)") in sb, sb
    wf = W.rewrite_check(W._terms_row(row(days=None, items=[], price=None, start_time="16:00", end_time="21:30")),
                         row(days=[5, 6], items=[{"name": "shrimp taco", "price": 3}], price=3, start_time="16:00",
                             end_time="21:30"), {}, WF_QUOTE, WORLD)
    assert [k for k, w in wf if w.startswith("days")] == ["unlocated"] and "weekend" in wf[0][1], wf
    ok = W.rewrite_check(W._terms_row(row(end_time="16:00")), row(), {}, HS_QUOTE.replace("$2.99", "$3.99"), HIGH_SIDE)
    assert ok == [], "a moved term the quote states passes"
    assert W.rewrite_check(before, row(end_time="18:00"), {}, HS_QUOTE, None) == \
        [("unlocated", "hours: the cited page was not read in this run")]


def test_a_flagged_rewrite_is_written_and_held_from_serving_until_a_later_read_locates_it():
    # (2026-11-27) the guard has one behaviour: the rewrite is written with a deal_change `unverified` row, and serving
    # holds the row (atlas/doubt.py rewrite_unlocated) until a later read locates the moved terms (`verified`) or a
    # later rewrite passes. No mode keeps the stale terms any more
    from dealfinder.atlas import doubt
    assert not hasattr(W, "REWRITE_GUARD")
    con = fresh()
    did = write(con, row(), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    new = row(items=[{"name": "house white wine", "price": 2.99}], price=2.99, title="Mon-Thu 2-5pm happy hour: $2.99 house white")
    write(con, new, HIGH_SIDE)
    assert con.execute("SELECT price FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == 2.99, "written"
    ch = con.execute("SELECT status, reason FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,)).fetchall()
    assert [c[0] for c in ch] == ["created", "rewritten", "unverified"] and ch[2][1].startswith("contradicted: price $2.99"), \
        [tuple(c) for c in ch]
    assert not new.get("_held")
    # (review of #77) by default only an unverified rewrite whose new days were found nowhere near the offer holds; a
    # price the page prints beside another item does not (wrong 8 / right 27 on the 11-27 reads). Under
    # ATLAS_REFRESH_HOLD=all every unverified rewrite holds, and clears as below
    assert doubt.doubts(con, [did]) == {}
    doubt.ALL_UNVERIFIED = True
    try:
        _flag_then_verify(con, did, doubt)
    finally:
        doubt.ALL_UNVERIFIED = False


def _flag_then_verify(con, did, doubt):
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    # a later read of the same page (still $3.99 beside the house white) does not verify it; carried never rechecks
    assert not doubt.recheck(con, did, HIGH_SIDE, EV[0]["url"], "quote")
    assert not doubt.recheck(con, did, HIGH_SIDE.replace("house white wine $3.99", "house white wine $2.99"),
                             EV[0]["url"], "carried")
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    # a later read of a page that now prints $2.99 beside it: verified, the hold clears by itself
    assert doubt.recheck(con, did, HIGH_SIDE.replace("house white wine $3.99", "house white wine $2.99"), EV[0]["url"], "quote")
    assert doubt.doubts(con, [did]) == {}
    assert con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0] == 0, "not an owner decision"
    # a later rewrite that passes the guard clears a doubt too
    write(con, row(end_time="16:00"), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    write(con, row(items=[{"name": "house white wine", "price": 2.99}], price=2.99), HIGH_SIDE)
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    write(con, row(), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    assert doubt.doubts(con, [did]) == {}


def test_a_rewrite_that_erases_stated_days_is_held_and_the_row_held_from_serving():
    # (2026-11-27) from stated days to none is never written, even when the new row is marked days_unstated: 77 refresh
    # rewrites did that from 11-24 to 11-27
    from dealfinder.atlas import doubt
    con = fresh()
    did = write(con, row(), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    assert W.days_erased(W._terms_row(row()), W._terms_row(row(days=None)))
    assert not W.days_erased(W._terms_row(row(days=None)), W._terms_row(row(days=[1])))
    bad = W.rewrite_check(W._terms_row(row()), row(days=None), {"basis": ["days_unstated"]}, HS_QUOTE, HIGH_SIDE)
    assert ("unlocated", "days_erased: days [0, 1, 2, 3] -> none") in bad, bad
    new = row(days=None)
    write(con, new, HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"), tags={"basis": ["days_unstated"]})
    assert new.get("_held", "").startswith("days_erased"), new.get("_held")
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id=?", (did,)).fetchone()[0]) == [0, 1, 2, 3]
    ch = [r[0] for r in con.execute("SELECT status FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,))]
    assert ch == ["created", "held"], ch
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    # a later read of a page that states the stored days verifies them
    assert doubt.recheck(con, did, HIGH_SIDE, EV[0]["url"], "quote")
    assert doubt.doubts(con, [did]) == {}


def test_review77_a_days_rewrite_the_page_does_not_state_holds_until_a_new_version_states_it():
    from dealfinder.atlas import doubt
    con = fresh()
    did = write(con, row(), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    fri_q = "house white wine $3.99 friday: 2-5 pm"
    write(con, row(days=[4], title="Friday 2-5pm happy hour: $3.99 house white"), HIGH_SIDE, fri_q)
    ch = con.execute("SELECT status, reason FROM deal_change WHERE old_deal_id=? ORDER BY at", (did,)).fetchall()
    assert [c[0] for c in ch][-2:] == ["rewritten", "unverified"] and "days [4]: not stated" in ch[-1][1], \
        [tuple(c) for c in ch]
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    assert not doubt.recheck(con, did, HIGH_SIDE, EV[0]["url"], "quote"), "the same page says no Friday"
    fri_page = HIGH_SIDE.replace("monday-thursday: 2-5 pm", fri_q)
    assert not doubt.recheck(con, did, fri_page, EV[0]["url"], "carried"), "a carried read never rechecks"
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    assert doubt.recheck(con, did, fri_page, EV[0]["url"], "quote")
    assert doubt.doubts(con, [did]) == {}


def test_review77_a_rewrite_to_every_day_the_quote_states_is_written():
    # every day is stored as no days: a page that moved its Mon-Thu happy hour to "daily" is a change, not an erasure
    from dealfinder.atlas import doubt
    con = fresh()
    did = write(con, row(), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    daily_q = "happy hour daily 2-5 pm house white wine $3.99"
    page = HIGH_SIDE.replace("monday-thursday: 2-5 pm", daily_q)
    assert not W.days_erased(W._terms_row(row()), W._terms_row(row(days=None)), daily_q)
    assert W.days_erased(W._terms_row(row()), W._terms_row(row(days=None)), HS_QUOTE)
    new = row(days=None, title="Daily 2-5pm happy hour: $3.99 house white")
    write(con, new, page, daily_q)
    assert not new.get("_held"), new.get("_held")
    assert con.execute("SELECT days FROM deals WHERE deal_id=?", (did,)).fetchone()[0] is None
    assert doubt.doubts(con, [did]) == {}, "served"


def test_a_merge_never_erases_stored_days():
    # (2026-11-27) writer.fold_into: a priced second row with no days replaces the title and prices, never the days
    con = fresh()
    did = write(con, row(items=[{"name": "house white wine", "price": None}], price=None), HIGH_SIDE,
                HS_QUOTE.replace("$2.99", "$3.99"))
    con.execute("UPDATE deals SET items='[]', title='Happy hour Mon-Thu 2-5pm'")   # no offer stored: the second row's title replaces the first's
    W.fold_into(con, did, {"title": "House white $3.99", "items": [{"name": "house white wine", "price": 3.99}],
                           "price": 3.99, "days": None, "_dayparts": [], "_categories": [], "_gates": []}, [], "confirmed")
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id=?", (did,)).fetchone()[0]) == [0, 1, 2, 3]


def test_a_merge_never_mixes_two_schedules():
    """(2026-12-22) the title that replaces the stored one brings its whole schedule: "4-5-6 every day" landed on an early
    bird's Mon-Fri, and a cocktail night of Dec 28 on a happy hour's days without its date."""
    def fold(**d):
        con = fresh()
        did = write(con, row(items=[{"name": "house white wine", "price": None}], price=None), HIGH_SIDE,
                    HS_QUOTE.replace("$2.99", "$3.99"))
        con.execute("UPDATE deals SET items='[]', title='Happy hour Mon-Thu 2-5pm'")
        W.fold_into(con, did, {"title": "Pints $5", "items": [{"name": "pint", "price": 5}], "price": 5, "days": None,
                               "_dayparts": [], "_categories": [], "_gates": [], **d}, [], "confirmed")
        r = con.execute("SELECT days, start_time, end_time, valid_to FROM deals WHERE deal_id=?", (did,)).fetchone()
        return (*r, bool(con.execute("SELECT 1 FROM tags WHERE deal_id=? AND value='days_unstated'", (did,)).fetchone()))
    assert fold(_markers=[]) == (None, None, None, None, False), "every day"
    assert fold(start_time="21:00", _markers=["days_unstated"]) == (None, "21:00", None, None, True)
    assert fold(valid_from="2026-12-28", valid_to="2026-12-28", _markers=["days_unstated"])[3] == "2026-12-28"


# ---- (2026-12-25) one row, offers of two pages: 6 of 60 served merged rows had lost one
HH, EVENTS = "https://hs.test/hh", "https://hs.test/events"
EV_PAGE = "events monday-thursday: 2-5 pm margaritas $7 " + "live music on the river. " * 30


def _item(name, price):
    return {"name": name, "price": price, "regular_price": None}


def _folded(con, first, second, **d):
    did = write(con, row(**first), HIGH_SIDE, HS_QUOTE.replace("$2.99", "$3.99"))
    W.fold_into(con, did, {"days": None, "_dayparts": [], "_categories": [], "_gates": [], **second, **d},
                [dict(EV[0], url=EVENTS, quote="margaritas $7")], "confirmed", "screen:https://hs.test/")
    return did


def _row(con, did):
    r = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    return r, [(i["name"], i["price"]) for i in json.loads(r["items"] or "[]")]


def _page_of(con, did, item):
    return [r[0] for r in con.execute("SELECT url FROM deal_field WHERE deal_id=? AND field='item' AND value=?", (did, item))]


def test_a_merge_adds_to_an_offer_without_a_price_and_never_replaces_it():
    con = fresh()
    did = _folded(con, dict(title="Half-price oysters, Mon-Thu 2-5pm", items=[_item("oysters", None)], price=None),
                  dict(title="$7 margaritas at happy hour", items=[_item("margaritas", 7)], price=7))
    r, items = _row(con, did)
    assert r["title"] == "Half-price oysters, Mon-Thu 2-5pm; $7 margaritas at happy hour", r["title"]
    assert items == [("oysters", None), ("margaritas", 7)] and json.loads(r["days"]) == [0, 1, 2, 3], items


def test_a_merge_keeps_the_first_title_when_both_do_not_fit_and_every_item_it_had():
    con = fresh()
    first = "Half-price oysters, Mon-Thu 2-5pm, " + "at the bar and on the river patio " * 2
    full = [_item(f"half-price oyster kind {n}", None) for n in range(W.ITEMS_MAX)]
    did = _folded(con, dict(title=first, items=full, price=None),
                  dict(title="$7 margaritas at happy hour, served by the river", items=[_item("margaritas", 7)], price=7))
    r, items = _row(con, did)
    assert r["title"] == first and items == [(i["name"], None) for i in full], (r["title"], items)


def test_a_merge_gives_the_same_offer_its_price_without_saying_it_twice():
    con = fresh()
    did = _folded(con, dict(title="Kids eat free on Mondays", items=[_item("kids meal", None)], price=None),
                  dict(title="Kids eat free Mondays from 4pm", items=[_item("kids meal", 0.0)], price=0.0))
    r, items = _row(con, did)
    assert r["title"] == "Kids eat free Mondays from 4pm" and items == [("kids meal", 0.0)], (r["title"], items)


def test_a_merge_records_the_page_of_each_item_it_adds():
    con = fresh()
    did = _folded(con, {}, dict(title="$7 margaritas", items=[_item("margaritas", 7)], price=7), _tier_texts={EVENTS: EV_PAGE})
    f = con.execute("SELECT url, exact FROM deal_field WHERE deal_id=? AND value='margaritas'", (did,)).fetchone()
    assert tuple(f) == (EVENTS, "margaritas") and _page_of(con, did, "house white wine") == [HH], f and tuple(f)
    assert W.relocate(con, did, HIGH_SIDE, HH, "2026-11-25T00:00:00+00:00")
    assert _page_of(con, did, "margaritas") == [EVENTS], "the row's own page read again"


def test_ingest_skips_a_held_rewrite():
    # ingest's write loop counts a held rewrite (days_erased) as dropped `rewrite_held`, not as stored again: the
    # refresh's gate must not confirm the old terms on it
    import inspect
    src = inspect.getsource(discover.ingest)
    assert 'row.get("_held")' in src and '_bump(drops, "rewrite_held")' in src


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("PASS", fn.__name__)
            ok += 1
        except Exception:
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print(f"{ok}/{len(fns)} passed")
    sys.exit(0 if ok == len(fns) else 1)
