"""Offline tests for the row check of new rows (2026-12-09; atlas/row_check.py, the class-bound ticketed rule in
atlas/not_deal.py, the staging step in writer.write_local, discover.read_venue_sites' settle, the #211 should-fixes in
atlas/unit_read.py; docs/DECISIONS.md "Row check for new rows").

Fixture rows and pages are invented. No network (sockets refused), no model: the checker's model call is a stub.

    .venv/bin/python tests/atlas/test_row_check.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_rowcheck_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_ROW_CHECK", None)
os.environ["ATLAS_NOT_DEAL"] = "1"
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import doubt, lineage, not_deal as N, row_check as RC, store, unit_check as C  # noqa: E402
from dealfinder.atlas import unit_read as R, writer  # noqa: E402

SITE = "https://kettle.test/specials"
AT = "2031-11-28T10:00:00+00:00"
FILLER = ("our kitchen serves seasonal plates from local farms and walk-ins are welcome at the bar, groups of eight "
          "or more please call ahead. ") * 4
PAGE = ("specials | the copper kettle " + FILLER + "taco tuesday $2 tacos all day long. " + FILLER +
        "happy hour monday - friday 4pm - 7pm $5 drafts $7 margaritas *bar seating only " + FILLER +
        "kids menu cheeseburger $7 chicken fingers $6 " + FILLER + "100 main st")
_n = [0]


def fresh_db(page=PAGE):
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, ?, '100 Main St', 'osm')",
                (store.cell_of(40.7845, -73.9775), "https://kettle.test/"))
    if page:
        h = lineage.put_snapshot(con, page, None, AT)
        con.execute("INSERT OR REPLACE INTO page_read (url, hash, owner, read_at, first_read, job, chars) VALUES "
                    "(?,?,?,?,?,?,?)", (SITE, h, "node/7", AT, AT, "refresh", len(page)))
    con.commit()
    return con


def _write(con, title, quote, items=None, days=None, deal_id=None):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title,
           "items": items or [{"name": "tacos", "price": 2.0}], "deal_type": "special", "days": days,
           "start_time": None, "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store"}
    if deal_id:
        row["deal_id"] = deal_id
    ev = [{"url": SITE, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": AT}]
    did = writer.write_local(con, row, {}, ev, source="screen:" + SITE, page_text=PAGE, page_url=SITE, fetched_at=AT)
    con.commit()
    return did


class On:
    def __init__(self, name="ATLAS_ROW_CHECK", value="1"):
        self.name, self.value = name, value

    def __enter__(self):
        self.was = os.environ.get(self.name)
        os.environ[self.name] = self.value

    def __exit__(self, *a):
        if self.was is None:
            os.environ.pop(self.name, None)
        else:
            os.environ[self.name] = self.was


def answer(cls="deal", stated=True, prices=True, days=True, hours=True, cond=None):
    calls = []

    def ask(prompt, schema, model):
        calls.append(prompt)
        return ({"stated": stated, "class": cls, "prices_right": prices, "days_right": days, "hours_right": hours,
                 "missing_condition": cond, "note": "ok"}, {"cost_usd": 0.0})
    ask.calls = calls
    return ask


def mark(con, did):
    from dealfinder.atlas import holds
    v = holds.get(con, N.HOLD_KEY, did)
    return json.loads(v) if v else None


# ------------------------------------------------------------------------------------------------ scope rule (pure)
def C_(title, summary=None):
    c = N.classify({"title": title, "summary": summary or title}, {}, [])
    return c["class"] if c else None


def test_class_bound_food_and_drink_is_ticketed():
    for t, s in (("$5 glasses of house wine on Wednesdays during paint-and-sip classes", None),
                 ("$5 wine at the Van Gogh's Starry Christmas Eve class, Dec 22", None),
                 ("$10 espresso martinis at the Snowtini class, Jan 7", None),
                 ("$4 you-call-it drinks during the Dec 17 paint & sip session", None),
                 ("10% off purchases made during the wine tasting class, Thu from 7pm", None),
                 ("$10 margaritas all night", "Margaritas are $10 for guests of the Sunset Palms painting class")):
        assert C_(t, s) == "ticketed", t


def test_offers_during_open_events_after_class_and_free_classes_are_left_alone():
    for t in ("$5 drafts during trivia, Wednesdays 8pm",
              "$3 tacos during the game, Sundays",
              "Friday after class: 2 for $12 mix & match rails, Fri 8pm-2am",
              "Free Latin dance lessons, Thu 8:30-9:30pm",
              "10% off draft beer after the free Saturday workout class",
              "World-class wings, 75 cents on Mondays",
              "$6 burgers at the bar, Mondays"):
        assert C_(t) is None, t


# ------------------------------------------------------------------------------------------------ the unit
def test_unit_for_cuts_the_page_around_the_rows_quotes_and_none_without_text():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    u = RC.unit_for(con, did)
    assert u and "taco tuesday $2 tacos" in u["body"] and u["url"] == SITE, u
    assert "copper kettle" in " ".join(u["breadcrumb"]), u
    assert C.facts(u, C.stored_listing(con, did)) == []          # its price and day word are in the text
    con2 = fresh_db(page=None)
    did2 = _write(con2, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    con2.execute("DELETE FROM page_snapshot")                    # no stored text of the page at all
    con2.commit()
    assert RC.unit_for(con2, did2) is None
    assert RC.check_row(con2, did2, asker=answer())["verdict"] == "none"


# ------------------------------------------------------------------------------------------------ staging
def test_switch_off_nothing_is_staged():
    con = fresh_db()
    with On(value="0"):
        with RC.staged() as ids:
            did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
        assert ids == [] and mark(con, did) is None and doubt.doubts(con, [did]) == {}
        # ... nor outside a staged run
        d2 = _write(con, "Wing Wednesday: $1 wings", "wing wednesday $1 wings all day long", days=[2])
        assert mark(con, d2) is None and doubt.doubts(con, [d2]) == {}


def test_2026_12_10_on_by_default_and_a_new_row_outside_a_staged_run_is_held_for_the_job():
    con = fresh_db()
    assert "ATLAS_ROW_CHECK" not in os.environ and RC.on()           # unset: on
    for v in ("0", "false", "off", "no", ""):
        with On(value=v):
            assert not RC.on(), v
    # a row the morning's refresh / page-set reader creates (no staged() around it) is held pending, not collected
    did = _write(con, "$7 cheeseburger", "kids menu cheeseburger $7", items=[{"name": "cheeseburger", "price": 7.0}])
    assert not RC.staging() and mark(con, did)["class"] == RC.PENDING
    assert doubt.doubts(con, [did]) == {did: "not_a_deal"} and did in RC.pending(con)
    # the morning's `jobs row-check --exit-zero` settles every pending row; a fail stays held (the human-read hold)
    # and the step still exits 0
    import argparse
    real = RC.settle
    RC.settle = lambda con_, ids, dry_run=False, workers=None: real(con_, ids, asker=answer(cls="menu_price"),
                                                                    dry_run=dry_run, workers=1)
    try:
        ns = dict(ids=None, since=None, dry_run=False, workers=1)
        assert RC.cli(argparse.Namespace(exit_zero=True, **ns)) == 0
        assert mark(con, did)["class"] == RC.FAILED and doubt.doubts(con, [did]) == {did: "not_a_deal"}
        d2 = _write(con, "$6 chicken fingers", "chicken fingers $6", items=[{"name": "chicken fingers", "price": 6.0}])
        assert RC.cli(argparse.Namespace(exit_zero=False, **ns)) == 1        # without the flag a fail exits 1
        assert mark(con, d2)["class"] == RC.FAILED
    finally:
        RC.settle = real
    # the morning script runs the step, after catch-up and before the graph build
    sh = (ROOT / "ops" / "atlas-morning.sh").read_text()
    assert "step row-check row-check --exit-zero" in sh
    assert sh.index("step catch-up") < sh.index("step row-check") < sh.index("step graph-build")


def test_a_new_row_is_held_until_its_check_passes_and_a_rewrite_is_not_staged():
    con = fresh_db()
    with On():
        with RC.staged() as ids:
            did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
            again = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
        assert again == did and ids == [did], ids                # the second write is a rewrite: staged once
        m = mark(con, did)
        assert m["class"] == RC.PENDING and m["by"] == RC.SOURCE, m
        assert doubt.doubts(con, [did]) == {did: "not_a_deal"}   # never served while pending
        # a later write (the morning refresh) does not lift the pending mark
        _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
        assert mark(con, did)["class"] == RC.PENDING
        res = RC.settle(con, ids, asker=answer(), workers=1)
    assert res["pass"] == 1 and mark(con, did) is None, res
    assert doubt.doubts(con, [did]) == {}
    assert json.loads(con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone()[0])["verdict"] == "pass"


def test_a_failed_row_stays_held_for_a_human_and_no_verdict_stays_pending():
    con = fresh_db()
    with On():
        with RC.staged() as ids:
            bad = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                         items=[{"name": "drafts", "price": 5.0}])
            later = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
        r = RC.settle(con, [bad], asker=answer(hours=False, cond="bar seating only"), workers=1)
        assert r["fail"] == 1, r
        m = mark(con, bad)
        assert m["class"] == RC.FAILED and m["by"] == RC.SOURCE and "bar seating only" in m["why"], m
        assert bad in doubt.doubts(con, [bad])                   # held (this reason or an earlier one in doubt.py)
        assert N.holds(con, [bad])[bad][0] == RC.FAILED
        # neither a rewrite at the write point nor a second settle lifts it: only a human
        _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
               items=[{"name": "drafts", "price": 5.0}])
        assert mark(con, bad)["class"] == RC.FAILED
        assert RC.settle(con, [bad], asker=answer(), workers=1)["checked"] == 0
        assert N.holds(con, [bad])[bad][0] == RC.FAILED

        def limit(prompt, schema, model):
            return None, {"error": "usage_limit: weekly", "usage_limit": True}
        r2 = RC.settle(con, [later], asker=limit, workers=1)
    assert r2["none"] == 1 and r2["stopped"] == "usage_limit", r2
    assert mark(con, later)["class"] == RC.PENDING and RC.pending(con) == [later]


def test_owner_restore_lifts_a_failed_row_and_settle_never_touches_other_holds():
    con = fresh_db()
    with On():
        with RC.staged() as ids:
            did = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                         items=[{"name": "drafts", "price": 5.0}])
        RC.settle(con, ids, asker=answer(days=False), workers=1)
        assert did in doubt.doubts(con, [did])
        con.execute("INSERT INTO deal_override (at, deal_id, status, reason, by) VALUES (?, ?, 'restore', 'read: right', "
                    "'owner')", ("2099-01-01T00:00:00+00:00", did))
        con.commit()
        assert doubt.doubts(con, [did]) == {}                    # the owner's later word wins
        # a hold the write point's rules set is not staged, and settle leaves it alone
        with RC.staged() as ids2:
            pu = _write(con, "Free taco when you sign up for rewards", "sign up for rewards and get a free taco")
        assert ids2 == [] and mark(con, pu)["by"] == "write"
        RC.settle(con, [pu], asker=answer(), workers=1)
        assert mark(con, pu)["class"] == "per_user"


def test_a_cheap_menu_price_stays_a_deal_and_a_dearer_one_fails():
    con = fresh_db()
    with On():
        with RC.staged() as ids:
            cheap = _write(con, "$2 tacos", "taco tuesday $2 tacos all day long")
            kid = _write(con, "$7 cheeseburger", "kids menu cheeseburger $7", items=[{"name": "cheeseburger", "price": 7.0}])
        r = RC.settle(con, ids, asker=answer(cls="menu_price"), workers=1)
    by = {x["deal_id"]: x for x in r["rows"]}
    assert by[cheap]["verdict"] == "pass" and by[cheap]["class"] == "deal_under_5", by
    assert by[kid]["verdict"] == "fail" and mark(con, kid)["class"] == RC.FAILED, by


def test_a_row_with_no_price_or_discount_fails_without_a_model_call():
    con = fresh_db()
    did = _write(con, "Burger Monday: smash burger special on Mondays", "taco tuesday $2 tacos all day long",
                 items=[{"name": "smash burger", "price": None}], days=[0])
    ask = answer()
    got = RC.check_row(con, did, asker=ask)
    assert got["verdict"] == "fail" and got["facts"] == ["no_price_or_discount"] and not ask.calls, got
    for t in ("Half-off wine on Wednesdays", "Kids eat free on Mondays", "25% off pizza", "Buy one, get one tacos"):
        assert RC.priced({"title": t, "items": [{"name": "x", "price": None}]}), t


def test_the_checker_prompt_carries_the_scope_and_day_rules():
    for words in ("paint-and-sip class's wine", "kids' menu dish", "an event's date is not a weekly day",
                  "a price per touchdown"):
        assert words in C.PROMPT, words


def test_a_site_read_settles_its_staged_rows():
    from datetime import datetime
    from dealfinder.atlas import discover
    con = fresh_db()

    def fake_read(venue_ids, key, today, now, label, centre, **k):
        return {"deal_ids": [_write(store.connect(), "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long",
                                    days=[1])]}
    was_read, was_settle = discover._read_venue_sites, RC.settle
    discover._read_venue_sites = fake_read
    RC.settle = lambda c, ids, **k: was_settle(c, ids, asker=answer(days=False), workers=1)
    try:
        args = (["node/7"], "screen:test", "2031-11-28", datetime(2031, 11, 28), "test", (40.78, -73.97))
        with On():
            res = discover.read_venue_sites(*args)
        did = res["deal_ids"][0]
        assert res["row_check"]["fail"] == 1 and mark(con, did)["class"] == RC.FAILED, res
        res2 = discover.read_venue_sites(*args)                     # switch off: nothing staged
        assert "row_check" not in res2
    finally:
        discover._read_venue_sites, RC.settle = was_read, was_settle


def test_overlapping_reads_check_each_new_row_once():
    """(2026-12-21) one staged list for the process: every finishing read checked every open read's rows again."""
    import threading
    import time
    from datetime import datetime, timezone
    from dealfinder.atlas import discover
    con = fresh_db()
    calls, lock, gate = [], threading.Lock(), threading.Barrier(4)
    real_read, real_check = discover._read_venue_sites, RC.check_row

    def read(ids, *a, **k):
        gate.wait(10)                                   # all four reads are open together
        for j in range(3):
            _write(store.connect(), f"$2 tacos {ids[0]} {j}", "taco tuesday $2 tacos all day long", deal_id=f"d{ids[0]}{j}")
            time.sleep(0.02 * int(ids[0]))
        return {}

    def check(c, did, asker=None, model=None):
        with lock:
            calls.append(did)
        time.sleep(0.15)
        return {"verdict": "pass", "reason": "", "class": None, "by": "stub"}
    discover._read_venue_sites, RC.check_row = read, check
    try:
        now = datetime.now(timezone.utc)
        ts = [threading.Thread(target=discover.read_venue_sites, args=([str(n)], "k", "2031-11-28", now, "L", (40.78, -73.97)))
              for n in range(4)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        n = con.execute("SELECT COUNT(*) FROM deals").fetchone()[0]
        assert n > 1 and len(calls) == len(set(calls)) == n, (n, len(calls), len(set(calls)))
        assert RC.pending(store.connect()) == []
    finally:
        discover._read_venue_sites, RC.check_row = real_read, real_check


def test_take_leaves_a_row_another_read_has_not_committed():
    con = fresh_db()
    with RC.staged() as ids:
        did = _write(con, "$2 tacos", "taco tuesday $2 tacos all day long")
        ids.append("not-committed-yet")
        assert RC.take(store.connect(), ids) == [did] and ids == ["not-committed-yet"], ids
        assert RC.take(store.connect(), ids) == []
        assert RC.pending(store.connect()) == [did]     # taken, not settled: still held, and the morning step takes it


def test_the_job_is_registered_store_only_with_model_calls():
    from dealfinder.atlas import jobs
    assert "row-check" in jobs.STORE_ONLY


# ------------------------------------------------------------------------------------------------ #211 should-fixes
def test_review211_opening_hours_do_not_admit_a_menu_price_on_a_weekday():
    o = {"items": [{"name": "burger", "price": 14}], "windows": [{"days": [0, 1, 2, 3, 4, 5], "start": None, "end": None}],
         "quotes": ["classic burger $14"], "valid_from": None, "valid_to": None}
    hours_unit = {"breadcrumb": ["menu | the copper kettle"], "hours": "mon - sat 11am - 9pm"}
    assert R.unit_admit(o, hours_unit, {}, "2026-12-09") is None
    hh_unit = {"breadcrumb": ["happy hour"], "hours": "mon - fri 4 - 7pm"}
    o2 = dict(o, windows=[{"days": [0, 1, 2, 3, 4], "start": None, "end": None}], quotes=["burger $14"])
    assert R.unit_admit(o2, hh_unit, {}, "2026-12-09") == {"rewrite": False, "evidence": ["unit:weekday"]}


def test_review211_an_orphan_staged_row_is_swept():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, misses) VALUES "
                "(?,?,?,?,?,?,0)", (did, SITE, AT, "absent", R.STAGED_HOW, AT))
    kept = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                  items=[{"name": "drafts", "price": 5.0}])
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, misses) VALUES "
                "(?,?,?,?,?,?,0)", (kept, SITE, AT, "absent", R.STAGED_HOW, AT))
    con.execute("INSERT INTO meta VALUES (?, '{}')", (f"unit_row:{kept}",))
    con.commit()
    assert R.sweep_staged(con) == [did]
    assert con.execute("SELECT 1 FROM deals WHERE deal_id=?", (did,)).fetchone() is None
    assert con.execute("SELECT 1 FROM deals WHERE deal_id=?", (kept,)).fetchone() is not None


def test_2026_12_20_recheck_facts_requeues_only_code_fact_fails_that_now_pass():
    from dealfinder.atlas import holds
    con = fresh_db()
    with On():
        with RC.staged():
            ok = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
            still = _write(con, "Happy hour: $4 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                           items=[{"name": "drafts", "price": 4.0}])
            model = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                           items=[{"name": "drafts", "price": 5.0}])
            old = _write(con, "Kids cheeseburger $7", "kids menu cheeseburger $7",
                         items=[{"name": "cheeseburger", "price": 7.0}])
    # as the 12-20 morning left them: failed by row-check, three on the code facts (one long ago), one by the model
    for did, reason, at in ((ok, "not in the unit's text: hours_not_in_unit:16:00", "2031-12-20T08:00:00+00:00"),
                            (still, "not in the unit's text: price_not_in_unit:4", "2031-12-20T08:00:00+00:00"),
                            (model, "hours do not match the text", "2031-12-20T08:00:00+00:00"),
                            (old, "not in the unit's text: hours_not_in_unit:16:00", "2031-12-01T08:00:00+00:00")):
        N._mark(con, did, {"class": RC.FAILED, "why": "row check: " + reason}, RC.SOURCE, at=at)
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"row_check:{did}", json.dumps(
            {"verdict": "fail", "reason": reason, "class": None, "by": "check:x", "at": at})))
    con.commit()
    assert RC.facts_failed(con, "2031-12-20") == [ok]
    assert sorted(RC.facts_failed(con)) == sorted([ok, old])
    # a hold someone else wrote is not ours
    holds.put(con, N.HOLD_KEY, old, json.dumps({"class": "per_user", "why": "x", "by": "owner"}))
    assert RC.facts_failed(con) == [ok]
    assert RC.requeue(con, [ok, still, old]) == 2 and mark(con, ok)["class"] == RC.PENDING
    assert mark(con, old)["by"] == "owner"
    r = RC.settle(con, [ok], asker=answer(), workers=1)
    assert r["pass"] == 1, r
    assert mark(con, ok) is None and mark(con, model)["class"] == RC.FAILED
    v = con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{ok}",)).fetchone()[0]
    assert json.loads(v)["verdict"] == "pass"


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
