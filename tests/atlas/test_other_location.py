#!/usr/bin/env python3
"""(2026-12-07, branch-pdf) Another location's page or PDF read as this venue's (atlas/other_location.py): the pure
rule (judge), the write point's mark, the read-time hold (doubt.py other_location), and the store-only job
`jobs hold-other-location` (dry run, --apply with a log, --undo). docs/DECISIONS.md "Other-location pages".

Offline (a socket guard), invented venues, temp DBs, fixed dates; the model is never called.

    .venv/bin/python tests/atlas/test_other_location.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_oloc_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_HOLD_BRANCH", "ATLAS_NOT_DEAL"):
    os.environ.pop(k, None)
os.environ["ATLAS_NOT_DEAL"] = "0"      # (2026-12-08) on by default now; these tests read the off path
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import doubt, lineage, other_location as OL, store, writer  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))

NOW = "2026-03-10T15:00:00+00:00"
AUSTIN = {"venue_id": "node/1", "name": "Wing Barn", "addr": "12233 FM 620 North", "lat": 30.4422, "lon": -97.8364,
          "phones": ["5125550101"]}
MENU = ("wings served with celery daily wing specials lunch specials monday thru friday 11am - 4pm | dine-in only | "
        "#1 5 wings + 1 side 12.99 #2 10 wings + 1 side 17.99 ") * 4
_n = [0]


def ctx(**kw):
    return {"others": [], "own_places": ["austin", "anderson mill"], "branchy": False} | kw


# ------------------------------------------------------------------------------------------------ the rule (pure)
def test_far_town_in_the_pdf_file_name():
    # the 12-06 gate's Duff's case: "Duffs-Depew-Menu" (Depew, NY) cited for the Austin branch; the PDF prints no
    # address or phone of either place
    got = OL.judge(MENU, "https://wingbarn.test/wp-content/uploads/2026/09/WingBarn-Depew-Menu-Sept-26.pdf", AUSTIN,
                   ctx())
    assert got and got[0] == "branch_place" and "depew" in got[1], got
    # the venue's own town in the file name, or a menu word that is also a town ("spring", "texas"): not held
    assert OL.judge(MENU, "https://wingbarn.test/uploads/WingBarn-Austin-Menu.pdf", AUSTIN, ctx()) is None
    assert OL.judge(MENU, "https://wingbarn.test/uploads/SPRING-Drink-Menu-2026.pdf", AUSTIN, ctx()) is None
    assert OL.judge(MENU, "https://wingbarn.test/uploads/texas-pints-menu.pdf", AUSTIN, ctx()) is None
    # (read B) no stored street, or the place is the venue's own street ("1001 W Fulton Market", "/fulton-market-menu")
    assert OL.judge(MENU, "https://wingbarn.test/uploads/WingBarn-Depew-Menu.pdf", dict(AUSTIN, addr=None), ctx()) is None
    assert OL.judge(MENU, "https://wingbarn.test/uploads/depew-menu.pdf", dict(AUSTIN, addr="10 Depew Ave"), ctx()) is None


def test_own_identity_on_the_page_wins():
    url = "https://wingbarn.test/uploads/WingBarn-Depew-Menu.pdf"
    assert OL.judge(MENU + " 12233 fm 620 north, austin, tx 78726", url, AUSTIN, ctx()) is None
    assert OL.judge(MENU + " call (512) 555-0101", url, AUSTIN, ctx()) is None


def test_sister_restaurant_named_by_the_pdf():
    # the BR-Menu case: Baja Rick's (a different business on the same site, in the next block) named all through the
    # PDF. Held only when the outlet shares the building (read B: a sister restaurant elsewhere on a site was the
    # brand's label in 8 of 13 held rows)
    v = {"venue_id": "node/2", "name": "Rockin Baja Lobster", "addr": "322 Fifth Ave", "lat": 32.71, "lon": -117.16,
         "phones": ["6195550100"]}
    others = [{"name": "Baja Rick's Cantina", "addr": "170 Sixth Avenue, San Diego", "phones": [], "same": False,
               "towns": [], "near": True}]
    text = "appetizers baja rick's favorite tacos ... mojitos $9 mon - fri 2pm - 4pm ... please ask baja rick's staff"
    got = OL.judge(text, "https://rockinbaja.test/uploads/BR-Menu.pdf", v, ctx(others=others, own_places=["san diego"]))
    assert got and got[0] == "outlet_name" and "ricks" in got[1], got
    assert OL.judge(text, "https://rockinbaja.test/uploads/BR-Menu.pdf", v,
                    ctx(others=[dict(others[0], near=False)])) is None
    # once only in the text, and not in the file name or heading: not enough
    assert OL.judge("appetizers baja rick's tacos mojitos $9", "https://rockinbaja.test/uploads/menu.pdf", v,
                    ctx(others=others)) is None
    # the venue's own name on it: its menu (the sister is only mentioned)
    assert OL.judge(text + " rockin baja lobster", "https://rockinbaja.test/uploads/BR-Menu.pdf", v,
                    ctx(others=others)) is None
    # a sibling of the SAME brand is never an "outlet"
    same = [dict(others[0], same=True)]
    assert OL.judge(text, "https://rockinbaja.test/uploads/BR-Menu.pdf", v, ctx(others=same)) is None


def test_hotel_outlet_page():
    v = {"venue_id": "node/3", "name": "Club M", "addr": None, "lat": 32.938, "lon": -117.197, "phones": []}
    others = [{"name": "Amaya at Fairmont Grand Del Mar", "addr": "", "phones": [], "same": False, "towns": [],
               "near": True}]
    text = "happy hour in san diego - fairmont grand del mar ... happy hour at amaya join us for happy hour at amaya " \
           "$8 beers $10 select wines and cocktails daily 5:00 pm - 6:00 pm"
    got = OL.judge(text, "https://hotel.test/en/hotels/san-diego/grand-del-mar/special-events/happy-hour.html", v,
                   ctx(others=others, own_places=["carmel valley"]))
    assert got and got[0] == "outlet_name", got
    # the same outlet elsewhere (not in the building) or named by the site's host: a brand label, not held (read B)
    assert OL.judge(text, "https://hotel.test/happy-hour.html", v, ctx(others=[dict(others[0], near=False)])) is None
    assert OL.judge(text, "https://amaya-hotel.test/happy-hour.html", v, ctx(others=others)) is None


def test_sibling_branch_town_in_the_heading():
    v = {"venue_id": "node/4", "name": "Hooleys Public House", "addr": "5500 Grossmont Center Dr", "lat": 32.777,
         "lon": -117.011, "phones": ["6195550111"]}
    others = [{"name": "Hooleys", "addr": "2955 Jamacha Road, El Cajon", "phones": [], "same": True,
               "towns": ["el cajon", "rancho san diego"]}]
    text = "hooleys public house specials menu drinks ... join us from 3pm to 6pm for happy hour"
    c = ctx(others=others, own_places=["la mesa", "grossmont", "san diego"], branchy=True)
    got = OL.judge(text, "https://hooleys.test/rancho-san-diego/specials", v, c)
    assert got and got[0] == "branch_place" and "rancho san diego" in got[1], got
    # "san diego" inside "rancho san diego" is not the venue's own place; "la mesa" in the page's address is
    assert OL.judge(text, "https://hooleys.test/rancho-san-diego-la-mesa/specials", v, c) is None
    # in the heading only: a brand page's location menu (read A), not held
    assert OL.judge("hooleys - rancho san diego - " + text, "https://hooleys.test/specials", v, c) is None
    # the page names one of this branch's own places no sibling shares: it lists this branch too
    c3 = dict(c, own_distinct=["grossmont"])
    assert OL.judge(text + " locations: rancho san diego, grossmont", "https://hooleys.test/rancho-san-diego/specials",
                    v, c3) is None
    # one sibling's phone on the page: sibling_contact (off by default: OL.DEFAULT_CAUSES); two: a locations list
    c2 = ctx(others=[dict(others[0], phones=["6195550199"])], own_places=["la mesa"], branchy=True)
    got = OL.judge("happy hour 3-6pm $5 drafts call 619-555-0199", "https://hooleys.test/hh", v, c2, OL.CAUSES)
    assert got and got[0] == "sibling_contact" and got[0] not in OL.DEFAULT_CAUSES, got
    c4 = ctx(others=[dict(others[0], phones=["6195550199"]), dict(others[0], phones=["6195550188"])], branchy=True)
    assert OL.judge("happy hour call 619-555-0199 or 619-555-0188", "https://hooleys.test/hh", v, c4, OL.CAUSES) is None


# ------------------------------------------------------------------------------------------------ store, write, hold
URL = "https://wingbarn.test/uploads/WingBarn-Depew-Menu.pdf"


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'Wing Barn', 'wing barn', 'restaurant', 30.4422, -97.8364, ?, 'https://wingbarn.test/', "
                "'12233 FM 620 North', 'osm')", (store.cell_of(30.4422, -97.8364),))
    con.commit()
    return con


def add_deal(con, did, url=URL, text=MENU):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, trust, status, first_seen, "
                "last_checked, found_by) VALUES (?, 'venue', 'node/1', 'Lunch specials $12.99', '[]', 'special', "
                "'confirmed', 'active', '2026-03-01', '2026-03-01', 'screen:onboard-austin-tx')", (did,))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'wingbarn.test', 'venue_site', 'monday thru friday 11am - 4pm | dine-in only', 1, "
                "'2026-03-01')", (did, url))
    con.execute("INSERT INTO deal_tier (deal_id, tier, src, rule_v, at) VALUES (?, 'stated', 'page', 11, ?)",
                (did, "2026-03-01"))
    lineage.put_snapshot(con, text, url, "2026-03-01T10:00:00+00:00")
    con.commit()


def test_write_point_marks_and_hold_follows_the_cited_page():
    con = fresh()
    add_deal(con, "d1")
    assert OL.after_write(con, "d1", MENU, URL) == "branch_place"
    con.commit()
    assert doubt.doubts(con, ["d1"], NOW) == {"d1": "other_location"}
    assert doubt.counts(con, NOW)["other_location"] == 1
    # a write from another page leaves the mark alone; the row re-pointed to another page: the hold lapses
    assert OL.after_write(con, "d1", MENU, "https://wingbarn.test/menu") is None
    con.execute("UPDATE evidence SET url='https://wingbarn.test/austin-menu' WHERE deal_id='d1'")
    con.commit()
    assert doubt.doubts(con, ["d1"], NOW) == {}
    # judged again on the marked page and found the venue's: the mark goes
    con.execute("UPDATE evidence SET url=? WHERE deal_id='d1'", (URL,))
    assert OL.after_write(con, "d1", MENU + " 12233 fm 620 north", URL) is None
    assert holds.row_key(con, 'hold_branch:d1') is None


def test_switch_off_and_owner_restore():
    con = fresh()
    add_deal(con, "d1")
    OL.after_write(con, "d1", MENU, URL)
    con.commit()
    os.environ["ATLAS_HOLD_BRANCH"] = "0"
    try:
        assert doubt.doubts(con, ["d1"], NOW) == {}
        assert OL.after_write(con, "d2", MENU, URL) is None
    finally:
        os.environ.pop("ATLAS_HOLD_BRANCH")
    con.execute("INSERT INTO deal_override (deal_id, status, at) VALUES ('d1', 'restore', '2099-01-01T00:00:00+00:00')")
    con.commit()
    assert doubt.doubts(con, ["d1"], NOW) == {}


def test_writer_calls_the_check():
    con = fresh()
    row = {"scope": "venue", "venue_id": "node/1", "title": "Lunch specials $12.99", "summary": "Lunch specials",
           "items": [{"name": "5 wings + 1 side", "price": 12.99}], "deal_type": "special", "days": [0, 1, 2, 3, 4],
           "start_time": "11:00", "end_time": "16:00", "trust": "confirmed", "status": "active", "channel": "in_store"}
    ev = [{"url": URL, "host": "wingbarn.test", "kind": "venue_site", "quote": "monday thru friday 11am - 4pm",
           "page_confirmed": 1, "checked_at": "2026-03-01T10:00:00+00:00"}]
    did = writer.write_local(con, row, {}, ev, source="screen:onboard-austin-tx", page_text=MENU, page_url=URL,
                             fetched_at="2026-03-01T10:00:00+00:00")
    con.commit()
    m = holds.row_key(con, "hold_branch:" + did)
    assert m and json.loads(m[0])["cause"] == "branch_place" and json.loads(m[0])["url"] == URL, m


def test_job_dry_run_apply_undo():
    con = fresh()
    add_deal(con, "d1")
    add_deal(con, "d2", url="https://wingbarn.test/uploads/WingBarn-Austin-Menu.pdf")
    p = OL.plan(con)
    assert [o["deal_id"] for o in p["rows"]] == ["d1"] and p["rows"][0]["served"] and p["rows"][0]["pdf"], p
    assert len(holds.every(con, 'hold_branch:')) == 0   # dry run
    log = str(TMP / f"apply{_n[0]}.jsonl")
    assert OL.apply(con, p, log)["rows"] == 1
    assert doubt.doubts(con, ["d1", "d2"], NOW) == {"d1": "other_location"}
    assert OL.plan(con)["marked_already"] == 1 and not OL.plan(con)["rows"]     # idempotent
    assert OL.undo(con, log)["undone"] == 1
    assert doubt.doubts(con, ["d1", "d2"], NOW) == {}
    # a marked row whose page now names the venue: the next run lifts the mark (logged, undone by --undo)
    OL.apply(con, OL.plan(con), str(TMP / f"apply{_n[0]}b.jsonl"))
    lineage.put_snapshot(con, MENU + " 12233 fm 620 north", URL, "2026-03-02T10:00:00+00:00")
    con.commit()
    p2 = OL.plan(con)
    assert not p2["rows"] and [x["deal_id"] for x in p2["lifts"]] == ["d1"], p2
    log2 = str(TMP / f"apply{_n[0]}c.jsonl")
    assert OL.apply(con, p2, log2)["lifted"] == 1 and doubt.doubts(con, ["d1"], NOW) == {}
    assert OL.undo(con, log2)["relifted"] == 1 and doubt.doubts(con, ["d1"], NOW) == {"d1": "other_location"}


def test_off_cause_never_hides_an_on_cause_and_job_marks_survive_writes():
    # (review) a page printing one sibling's phone AND named for a far town: branch_place, not a dropped sibling_contact
    sib = {"name": "Wing Barn", "addr": "6255 Transit Rd, Depew", "phones": ["7165550123"], "same": True, "towns": []}
    got = OL.judge(MENU + " call 716-555-0123", URL, AUSTIN, ctx(others=[sib], branchy=True))
    assert got and got[0] == "branch_place", got
    assert OL.judge(MENU + " call 716-555-0123", URL, AUSTIN, ctx(others=[sib], branchy=True),
                    causes=OL.CAUSES)[0] == "sibling_contact"
    # a mark the job set with --cause sibling_contact is not erased by the write point (which does not judge it)
    con = fresh()
    add_deal(con, "d1", url="https://wingbarn.test/specials")
    holds.put_key(con, 'hold_branch:d1', json.dumps(
        {"cause": "sibling_contact", "url": "https://wingbarn.test/specials", "at": NOW}))
    assert OL.after_write(con, "d1", MENU, "https://wingbarn.test/specials") is None
    assert holds.row_key(con, 'hold_branch:d1') is not None
    # a malformed mark never breaks the serving path
    holds.put_key(con, 'hold_branch:d1', '[1]')
    assert doubt.doubts(con, ["d1"], NOW) == {}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} other-location tests passed")
