"""Offline tests for the three general faults behind wrong NYC listings found in the 2026-12-16 outreach review
(docs/DECISIONS.md "Wrong listings found before the NYC venue emails").

  1. a host named for the venue on a free hosting platform (commonwealth-bar.vercel.app) was taken as the venue's own
     site while its website on file is another site (verify.name_host_owned, classify, own_source.is_own_page);
  2. a price-first list ("$6 well drinks $8 frozens") stored with the amount printed after an item's name
     (price_terms.price_side_of, at the write point and `jobs price-terms`);
  3. "every day from 4pm - 7pm *(all day monday)" read as a 4-7pm window with no days and a Monday window with no
     hours, titled "4-7pm, Mon" (page_set.check_windows, write_schedule, title_of).

Invented venues, sites and prices shaped like the rows found. No network (sockets refused), no model, own temp DB.

    .venv/bin/python tests/atlas/test_listing_fixes_1216.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_listingfix_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_PRICE_TERMS", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import own_source, page_set as PS, price_terms as PT, store, verify  # noqa: E402


# ---------------------------------------------------------------- 1. a free-hosting tenant is not the venue's site
def test_shared_platform_tenant_is_not_own_when_the_venue_has_its_own_site():
    v = {"name": "Larkspur Tavern", "website": "https://larkspurtavern.com"}
    assert verify.classify("https://larkspur-tavern.vercel.app/", v) == "other"
    assert not own_source.is_own_page("https://larkspur-tavern.vercel.app/", v)
    assert verify.classify("https://larkspur-tavern.netlify.app/menu", v) == "other"
    # its own site still is
    assert verify.classify("https://larkspurtavern.com/?page_id=19", v) == "venue_site"
    assert own_source.is_own_page("https://www.larkspurtavern.com/happy-hour", v)


def test_shared_platform_tenant_stays_own_when_it_is_the_website_or_there_is_none():
    # the venue's website on file IS the tenant: own
    v = {"name": "Larkspur Tavern", "website": "https://larkspur-tavern.vercel.app"}
    assert verify.classify("https://larkspur-tavern.vercel.app/drinks", v) == "venue_site"
    # no website on file: a host named for the business is still taken, as before
    assert verify.classify("https://larkspur-tavern.vercel.app/", {"name": "Larkspur Tavern", "website": None}) == \
        "venue_site"
    # a website on a social host does not count as another own site
    assert verify.classify("https://larkspur-tavern.vercel.app/",
                           {"name": "Larkspur Tavern", "website": "https://instagram.com/larkspur"}) == "venue_site"
    # a non-shared host named for the business keeps its old reading (two own domains happen)
    assert verify.classify("https://larkspurtavernnyc.com/", {"name": "Larkspur Tavern",
                                                               "website": "https://larkspurtavern.com"}) == "venue_site"


def test_free_hosting_platforms_are_one_site_per_tenant():
    from dealfinder.atlas import tiers
    assert tiers.site_key("https://a-bar.vercel.app/x") != tiers.site_key("https://b-bar.vercel.app/x")
    assert verify._in("x.pages.dev", verify.SHARED_HOSTS) and verify._in("y.netlify.app", verify.SHARED_HOSTS)


# ---------------------------------------------------------------- 2. price-first lists
def _row(title, items, price=None, summary=None):
    return {"deal_id": "r", "scope": "venue", "title": title, "summary": summary,
            "items": json.dumps([{"name": n, "price": p, "regular_price": None} for n, p in items]),
            "price": price}


def test_price_first_list_misread_is_put_right():
    r = _row("Happy hour Mon-Fri 5-8pm: $6 Lager + whiskey shot, $6 Pils + tequila shot, $8 well drinks",
             [("lager + whiskey shot", 6), ("pils + tequila shot", 6), ("well drinks", 8)], price=6.0,
             summary="Weekday happy hour: $6 lager with a whiskey shot, $6 pils with a tequila shot, and $8 well drinks.")
    q = "happy hour mon-fri 5pm-8pm $6 lager + whiskey shot $6 pils + tequila shot $6 well drinks $8 frozens"
    got = PT.price_side_of(r, [q])
    assert got, "the misread is found"
    st, why = got
    assert [i["price"] for i in st["items"]] == [6, 6, 6], st
    assert st["title"].endswith("$6 well drinks"), st["title"]
    assert "$6 well drinks" in st["summary"], st["summary"]
    assert "price" not in st                     # the headline was the first item's, already right
    assert "well drinks $8 -> $6" in why
    # in the default kinds: the write point and the job run it
    assert "price_side" in PT.DEFAULT_KINDS and "price_side" in PT.PRICE_KINDS
    ch = PT.changes_of(r, [q], [], [])
    assert [c["kind"] for c in ch] == ["price_side"], ch


def test_price_first_misread_mid_list_and_headline():
    r = _row("Weekday happy hour: $20 bottle, $10 rony, $10 margherita, $3 cheese slice, $3 lager",
             [("happy hour bottle", 20), ("rony", 10), ("margherita", 10), ("cheese slice", 3), ("lager", 3)],
             price=3.0)
    q = "happy hour weekdays 2-5 pm $20 happy hour bottle $10 rony $10 margherita $10 cheese slice $3 lager"
    st, _why = PT.price_side_of(r, [q])
    assert [i["price"] for i in st["items"]] == [20, 10, 10, 10, 3], st
    assert "$10 cheese slice" in st["title"] and "$3 lager" in st["title"], st["title"]
    assert "price" not in st                     # $3 is also the lager's: the headline stays


def test_price_after_name_lists_and_ambiguous_quotes_are_left_alone():
    # name-first layout ("well drinks $8"): the stored prices are right, nothing changes
    r = _row("$6 lager, $6 pils, $8 well drinks", [("lager", 6), ("pils", 6), ("well drinks", 8)])
    assert PT.price_side_of(r, ["lager $6 pils $6 well drinks $8 frozens $10"]) is None
    # an item not found right after an amount: not a price-first list
    assert PT.price_side_of(r, ["$6 lager $6 pils and well drinks $8"]) is None
    # two items only: too little to call the layout
    r2 = _row("$6 lager, $8 well drinks", [("lager", 6), ("well drinks", 8)])
    assert PT.price_side_of(r2, ["$6 lager $6 well drinks $8 frozens"]) is None
    # the misread would be the majority: unknown which reading is right
    r3 = _row("$6 a, $8 b, $8 c", [("lager", 6), ("pils", 8), ("well drinks", 8)])
    assert PT.price_side_of(r3, ["$6 lager $6 pils $6 well drinks $8 frozens"]) is None
    # an amount off after the name is not the next entry's price
    r4 = _row("$5 lager, $5 pils, $2 wine", [("lager", 5), ("pils", 5), ("wine", 2)])
    assert PT.price_side_of(r4, ["$5 lager $5 pils $9 wine $2 off cocktails"]) is None


def test_price_side_job_apply_and_undo_keep_title():
    con = store.connect()
    vid = "node/1"
    con.execute("INSERT OR REPLACE INTO venues (venue_id, name, lat, lon, cell, website) VALUES (?,?,?,?,?,?)",
                (vid, "Arcade Bar", 40.7, -73.9, "c", "https://arcadebar.test/"))
    did = "pside1"
    title = "Happy hour: $6 lager + shot, $6 pils + shot, $8 well drinks"
    con.execute("INSERT OR REPLACE INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, days, "
                "start_time, end_time, price, trust, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, "venue", vid, title, None,
                 json.dumps([{"name": "lager + shot", "price": 6.0}, {"name": "pils + shot", "price": 6.0},
                             {"name": "well drinks", "price": 8.0}]),
                 "happy_hour", json.dumps([0, 1, 2, 3, 4]), "17:00", "20:00", 6.0, "confirmed", "active"))
    con.execute("INSERT INTO evidence (deal_id, url, quote, page_confirmed, kind) VALUES (?,?,?,?,?)",
                (did, "https://arcadebar.test/bar", "happy hour $6 lager + shot $6 pils + shot $6 well drinks $8 frozens",
                 1, "venue_site"))
    con.commit()
    p = PT.plan(con, kinds=("price_side",), ids=[did])
    assert p["rows_changed"] == 1, p
    log = str(TMP / "pside.log")
    PT.apply(con, p, log)
    r = con.execute("SELECT title, items FROM deals WHERE deal_id=?", (did,)).fetchone()
    assert r["title"].endswith("$6 well drinks"), r["title"]
    assert [i["price"] for i in json.loads(r["items"])] == [6, 6, 6]
    PT.undo(con, log)
    r = con.execute("SELECT title, items FROM deals WHERE deal_id=?", (did,)).fetchone()
    assert r["title"] == title and json.loads(r["items"])[2]["price"] == 8.0, dict(r)


# ---------------------------------------------------------------- 3. "every day 4-7pm (all day Monday)"
_QUOTES = ["happy hour every day from 4pm - 7pm *(all day monday) $1 oysters * minimum order of 6",
           "select draft beer $6 select wine $8 happy hour cocktails $8"]


def test_all_day_and_every_day_are_kept():
    for given in ([{"days": None, "start": "16:00", "end": "19:00"}, {"days": [0], "start": None, "end": None}],
                  [{"days": list(range(7)), "start": "16:00", "end": "19:00"}, {"days": [0], "start": None, "end": None}]):
        wins, notes = PS.check_windows(PS.norm_windows(given), _QUOTES)
        assert wins == [{"days": list(range(7)), "start": "16:00", "end": "19:00"},
                        {"days": [0], "start": None, "end": None, "all_day": True}], (wins, notes)
        t = PS.title_of({"label": "$6 select drafts, $8 select wine", "windows": wins})
        assert t.endswith("daily 4-7pm, Mon all day"), t


def test_all_day_and_daily_need_their_words():
    # a day with no hours and no "all day": hours not stated, as before
    wins, _ = PS.check_windows(PS.norm_windows([{"days": [0], "start": None, "end": None}]), ["monday $5 burgers"])
    assert wins == [{"days": [0], "start": None, "end": None}], wins
    # "every day" beside OTHER hours does not make a dayless late-night window daily
    wins, _ = PS.check_windows(PS.norm_windows([{"days": None, "start": "22:00", "end": "00:00"}]),
                               ["happy hour every day 4-7pm, late night 10pm-12am $5 shots"])
    assert wins == [{"days": None, "start": "22:00", "end": "00:00"}], wins
    # "all day" for another day: not this window's
    wins, _ = PS.check_windows(PS.norm_windows([{"days": [4], "start": None, "end": None}]),
                               ["$5 drafts all day monday, friday $6 wings"])
    assert not wins[0].get("all_day"), wins


def test_all_day_window_is_stored_all_day():
    con = store.connect()
    con.execute("INSERT OR REPLACE INTO venues (venue_id, name, lat, lon, cell, website) VALUES (?,?,?,?,?,?)",
                ("node/2", "Oyster Alley", 40.7, -73.9, "c", "https://oysteralley.test/"))
    con.execute("INSERT OR REPLACE INTO deals (deal_id, scope, venue_id, title, items, deal_type, trust, status, "
                "start_time, end_time) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("ad1", "venue", "node/2", "$6 drafts, daily 4-7pm, Mon all day", json.dumps([{"name": "drafts",
                 "price": 6.0}]), "happy_hour", "confirmed", "active", "16:00", "19:00"))
    con.commit()
    wins, _ = PS.check_windows(PS.norm_windows([{"days": None, "start": "16:00", "end": "19:00"},
                                                {"days": [0], "start": None, "end": None}]), _QUOTES)
    PS.write_schedule(con, "ad1", {"windows": wins, "quotes": _QUOTES[:1], "label": "$6 drafts"})
    rows = [dict(r) for r in con.execute("SELECT days, days_basis, start_time, end_time, hours_basis FROM time_window "
                                         "WHERE deal_id='ad1' ORDER BY ord")]
    assert rows[0]["days_basis"] == "daily" and rows[0]["hours_basis"] == "stated", rows
    assert rows[1]["days"] == "[0]" and rows[1]["hours_basis"] == "all_day", rows


if __name__ == "__main__":
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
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
