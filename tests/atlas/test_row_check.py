"""Offline tests for the row check of new rows (2026-12-09; atlas/row_check.py, the class-bound ticketed rule in
atlas/not_deal.py, the staging step in writer.write_local, discover.read_venue_sites' settle, the #211 should-fixes in
atlas/unit_read.py; docs/DECISIONS.md "Row check for new rows").

Fixture rows and pages are invented. No network (sockets refused), no model: the checker's model call is a stub.

    .venv/bin/python tests/atlas/test_row_check.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import subprocess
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

from dealfinder.atlas import doubt, lineage, modelpool, national, not_deal as N, one_day, row_check as RC, store, unit_check as C  # noqa: E402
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


def _write(con, title, quote, items=None, days=None, deal_id=None, page=PAGE):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title,
           "items": items or [{"name": "tacos", "price": 2.0}], "deal_type": "special", "days": days,
           "start_time": None, "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store"}
    if deal_id:
        row["deal_id"] = deal_id
    ev = [{"url": SITE, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": AT}]
    did = writer.write_local(con, row, {}, ev, source="screen:" + SITE, page_text=page, page_url=SITE, fetched_at=AT)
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


def answer(cls="deal", stated=True, prices=True, days=True, hours=True, cond=None, foreign=None, current=True, real=True):
    calls = []

    def ask(prompt, schema, model):
        calls.append(prompt)
        return ({"stated": stated, "class": cls, "prices_right": prices, "days_right": days, "hours_right": hours,
                 "missing_condition": cond, "foreign_condition": foreign, "current": current, "real": real, "note": "ok"}, {"cost_usd": 0.0})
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
    RC.settle = lambda con_, ids, dry_run=False, workers=None, **_: real(con_, ids, asker=answer(cls="menu_price"),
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


def test_a_new_row_is_held_until_its_check_passes_and_a_read_that_changes_nothing_is_not_staged():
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
        assert m["class"] == RC.FAILED and m["by"] == RC.SOURCE and "hours do not match" in m["why"], m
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


def test_a_failing_model_stops_the_check_and_leaves_the_rows_queued():
    """(2026-12-22: 557 rows spent on calls that failed with an expired login, `stopped` null, exit 0.)"""
    import argparse
    login = "LLMError: success: Failed to authenticate. API Error: 401 OAuth access token has expired. Re-authenticate to continue."
    RC.RETRY_PAUSE_S = 0
    for error, most, word in ((login, 1, "login"), ("LLMError: timeout", 8, "in a row")):
        con = fresh_db()
        with On(), RC.staged() as ids:
            for n in range(20):
                _write(con, f"$2 tacos {n}", "taco tuesday $2 tacos all day long", days=[1], deal_id=f"d{n:015d}")
        assert len(ids) == 20, ids
        calls = []

        def ask(prompt, schema, model):
            calls.append(1)
            return None, {"error": error}
        real = RC.settle
        RC.settle = lambda con_, ids_, dry_run=False, workers=None: real(con_, ids_, asker=ask, workers=1)
        try:
            rc = RC.cli(argparse.Namespace(ids=None, since=None, dry_run=False, workers=1, exit_zero=True))
        finally:
            RC.settle = real
        tries = 1 if word == "login" else 2                                   # a run of failures gets one more try
        assert len(calls) == most * tries and rc == 3, (error, len(calls), rc)
        assert len(RC.pending(con)) == 20                                    # every row still held and queued
        res = RC.settle(con, None, asker=ask, workers=1)
        assert word in res["stopped"] and res["none"] == most and res["not_run"] == 20 - most, res
        good = RC.settle(con, None, asker=answer(), workers=4)               # the next run takes them
        assert good["pass"] == 20 and good["stopped"] is None and not RC.pending(con), good


def _staged(n):
    con = fresh_db()
    with On(), RC.staged() as ids:
        for k in range(n):
            _write(con, f"$2 tacos {k}", "taco tuesday $2 tacos all day long", days=[1], deal_id=f"d{k:015d}")
    assert len(ids) == n, ids
    return con


def test_a_short_run_of_failures_does_not_end_the_check():
    con = _staged(68)
    good, calls, pauses = answer(), [], []

    def ask(prompt, schema, model):
        calls.append(1)
        return (None, {"error": "LLMError: timeout"}) if len(calls) <= 8 else good(prompt, schema, model)
    real = RC.time.sleep
    RC.RETRY_PAUSE_S, RC.time.sleep = 120, pauses.append
    try:
        res = RC.settle(con, None, asker=ask, workers=1)
    finally:
        RC.time.sleep = real
    assert res["pass"] == 68 and res["not_run"] == 0 and res["stopped"] is None and pauses == [120], res | {"rows": []}


def test_a_login_error_among_other_failures_is_not_tried_again():
    g = modelpool.Guard(limit=2)
    g.fail("timeout"), g.fail("timeout")
    assert g.passing
    g.fail("Failed to authenticate. API Error: 401")                              # a call that was still in flight
    assert not g.passing and "login" in g.stopped


def test_a_store_that_cannot_be_read_for_one_row_keeps_the_other_verdicts():
    con = _staged(60)
    real = RC.check_row

    def check_row(c, did, **k):
        if did.endswith("30"):
            raise sqlite3.OperationalError("disk I/O error")
        return real(c, did, **k)
    RC.check_row = check_row
    try:
        res = RC.settle(con, None, asker=answer(), workers=4)
    finally:
        RC.check_row = real
    assert res["pass"] == 59 and res["none"] == 1 and len(RC.pending(con)) == 1, res | {"rows": []}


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
    for t in ("Half-off wine on Wednesdays", "Kids eat free on Mondays", "25% off pizza", "Buy one, get one tacos",
              "2-for-1 margaritas on Fridays", "2-4-1 draft beer daily", "Two-for-one burgers on Mondays", "2x1 house wine",
              "Buy-one-get-one pizza", "2 house liquors for the price of 1", "2-for-1s on Fridays", "Tacos: 4 for 3"):
        assert RC.priced({"title": t, "items": [{"name": "x", "price": None}]}), t
    for t in ("Happy hour 2-4 on Mondays", "Dinner for two", "Trivia night 2-4pm, 1 team per table",
              "Happy hour 2-4 1 drink minimum"):
        assert not RC.priced({"title": t, "items": []}), t


def test_a_row_failed_as_unpriced_is_checked_again_once_the_code_reads_its_saving():
    from unittest.mock import patch
    con = fresh_db()
    a = _write(con, "2-for-1 tacos on Tuesdays", "taco tuesday $2 tacos all day long", items=[{"name": "tacos", "price": None}], days=[1])
    b = _write(con, "Taco night on Tuesdays", "taco tuesday $2 tacos all day long", items=[{"name": "tacos", "price": None}], days=[1])
    with patch.object(RC, "priced", lambda x: False):
        RC.settle(con, [a, b], asker=answer(), workers=1)
    assert mark(con, a)["class"] == mark(con, b)["class"] == RC.FAILED
    assert RC.facts_failed(con) == RC.facts_failed(con, reason=RC.UNPRICED) == [a]
    assert RC.facts_failed(con, reason=RC.FACTS_FAIL) == []


def test_a_reason_without_recheck_facts_is_refused_before_anything_is_checked():
    import argparse
    from unittest.mock import patch
    p = argparse.ArgumentParser()
    RC.add_parser(p.add_subparsers())
    with patch.object(store, "connect", side_effect=AssertionError("the store was opened")):
        for more in ([], ["--dry-run"], ["--recheck-held", "--log", "x"]):
            try:
                RC.cli(p.parse_args(["row-check", "--reason", "states no price", *more]))
            except SystemExit as e:
                assert "--reason needs --recheck-facts" in str(e), e
            else:
                raise AssertionError(more)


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

    def check(c, did, asker=None, model=None, note=None):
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


def _held_for(con, reason, page=PAGE):
    """The happy hour row, held as `reason` says."""
    with On():
        with RC.staged():
            did = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                         items=[{"name": "drafts", "price": 5.0}], page=page)
    N._mark(con, did, {"class": RC.FAILED, "why": "row check: " + reason}, RC.SOURCE, at=AT)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"row_check:{did}", json.dumps(
        {"verdict": "fail", "reason": reason, "class": "deal", "by": "check:x", "at": AT})))
    con.commit()
    return did


def _own_location_page(con, street="9 River Rd"):
    """The venue's website is its own location page, whose stored text prints `street`."""
    from dealfinder.atlas import site_pages
    url = "https://kettle.test/locations/uptown/"
    con.execute("UPDATE venues SET website=?, addr='9 River Rd'", (url,))
    site_pages.save(con, url, f"<html><body>the copper kettle uptown {street}, springfield</body></html>")


def _summary(con, did):
    return con.execute("SELECT summary FROM deals WHERE deal_id=?", (did,)).fetchone()[0]


def test_2026_12_22_a_limit_left_out_holds_no_row_and_is_added():
    from dealfinder.atlas import conditions
    con = fresh_db()
    with On():
        for n, (limit, shown) in enumerate((("bar seating only", "(bar seating only)"), ("rooftop swing seats only", ""),
                                            ("limit 3 per person", ""), ("the listing leaves out a page remark", ""))):
            with RC.staged() as ids:       # the last three: not in the page's words, or no limit
                did = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                             items=[{"name": "drafts", "price": 5.0}], deal_id=f"d{n}")
            r = RC.settle(con, list(ids), asker=answer(cond=limit), workers=1)
            assert r["pass"] == 1 and mark(con, did) is None and _summary(con, did).endswith(shown or "drafts"), (limit, r)
            assert bool(shown) == ("bar seating only" in str([c["text"] for c in conditions.of(con, did)]).lower())


def _shown(con, did):
    from dealfinder.atlas import conditions
    return {c.get("value") for c in conditions.lean(conditions.of(con, did)) or [] if c["kind"] == "audience"}


def test_2026_12_22_a_group_that_alone_can_get_the_deal_is_shown_or_the_row_stays_held():
    """Owner's rule: going there knowing only what we show, can they get it?"""
    from dealfinder.atlas import conditions
    page = PAGE + " for teachers, veterans, seniors, club members and hotel guests with coupon"
    for cond, want in (("teachers only", {"teachers"}), ("teachers", {"teachers"}), ("must show military id", {"military"}),
                       ("rewards members only; dine-in only", {"members"}), ("must present the coupon before ordering", {"coupon holders"}),
                       ("educators and hotel guests", {"teachers", "hotel guests"})):
        con = fresh_db()
        did = _held_for(con, "x", page)
        RC.requeue(con, [did])
        assert RC.settle(con, [did], asker=answer(cond=cond), workers=1)["pass"] == 1, cond
        assert _shown(con, did) == want, (cond, _summary(con, did))
    # every group of a list is named, or "only" would shut out the ones left off; a badge is not a second group
    page = PAGE + " 15% off for military, police, nurses with a health care employee badge"
    con = fresh_db()
    did = _held_for(con, "x", page)
    con.execute("UPDATE deals SET summary='Happy hour: $5 drafts (military only)' WHERE deal_id=?", (did,))
    RC.requeue(con, [did])
    con.commit()
    RC.settle(con, [did], asker=answer(cond="military, police and nurses with a health care employee badge"), workers=1)
    assert "for military or first responders or healthcare workers only" in _summary(con, did), _summary(con, did)
    con = fresh_db(PAGE)            # the page's stored words name no such group: it cannot be added, so the row is held
    did = _held_for(con, "x")
    RC.requeue(con, [did])
    r = RC.settle(con, [did], asker=answer(cond="nurses only"), workers=1)
    assert r["fail"] == 1 and mark(con, did)["class"] == RC.FAILED and "healthcare workers" in r["rows"][0]["reason"]
    assert RC.condition_failed(con) == []
    for cond in ("bar only", "dine-in only", "limit 2 per person", "app only", "with purchase of an entree", "one per table",
                 "not valid with other offers, discounts, promotions or coupons", "cannot be combined with military discount"):
        con = fresh_db(PAGE)
        did = _held_for(con, "x")
        RC.requeue(con, [did])
        assert RC.settle(con, [did], asker=answer(cond=cond), workers=1)["pass"] == 1 and not _shown(con, did), cond
    for aid, name in conditions.AUDIENCE_NAMES.items():
        if aid != "kids":
            row = conditions.with_note({"title": "Half-price wings", "summary": "Half-price wings"}, conditions.groups_note([aid]))
            assert name in conditions.shown_groups(row), (aid, row)


def test_2026_12_22_a_reread_keeps_the_group_a_deal_is_for():
    from dealfinder.atlas import conditions
    page = PAGE + " for teachers"
    con = fresh_db()
    did = _held_for(con, "x", page)
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(cond="teachers only; bar seating only"), workers=1)
    assert _shown(con, did) == {"teachers"}

    def reread(text):
        _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
               items=[{"name": "drafts", "price": 5.0}], deal_id=did, page=text)
        return _shown(con, did)
    assert reread(page) == {"teachers"}, "the new summary leaves it out: added again"
    assert reread(page) == {"teachers"} and _summary(con, did).count("teachers") == 1
    assert reread(None) == {"teachers"}, "no page read: kept"
    assert reread(PAGE) == set(), "the page no longer names the group"


def test_2026_12_22_a_group_word_followed_by_not_included_is_no_group():
    from dealfinder.atlas import conditions
    for t in ("locals tower not included", "tickets not included", "ticket is not included", "locals tower excluded", "coupons are excluded"):
        assert conditions.groups_in(t) == [], t
    for t, want in (("locals only", ["locals"]), ("members only, tax not included", ["members"]), ("members only tax not included", ["members"]),
                    ("tickets not included; locals only", ["locals"]), ("ticket holders only", ["ticket_holder"])):
        assert conditions.groups_in(t) == want, (t, conditions.groups_in(t))


def test_2026_12_22_a_reread_that_names_another_group_is_not_given_the_old_one():
    """Three stored rows: the new read was the next offer on the page, the seniors' one."""
    from dealfinder.atlas import conditions
    con = fresh_db()
    did = _write(con, "20% off every day for military members and first responders", "20% off", items=[])
    con.execute("UPDATE deals SET summary='20% off (for military or first responders only)' WHERE deal_id=?", (did,))
    conditions.write_conditions(con, did)
    page = "20% off for military and first responders. 20% off for guests 62 and older, daily"
    for title in ("20% off for guests 62 and older, daily", "10% off for seniors (65 or older)", "20% off every day for guests 62 and older",
                  "15% off on Wednesdays for guests 55+", "20% off for teachers"):
        row = {"title": title, "summary": title}
        conditions.keep_groups(con, did, row, [], page)
        assert row["summary"] == title, row
    for title in ("20% off every day", "20% off for guests 21 and older", "20% off orders of $55+"):
        row = {"title": title, "summary": title}
        conditions.keep_groups(con, did, row, [], page)
        assert "military or first responders" in row["summary"], row


def test_2026_12_22_the_check_reads_the_schedule_an_answer_says():
    """"Mon-Fri 4-7pm, Sun all day" was shown as "Sunday hours not listed", beside a headline schedule no answer says."""
    con = fresh_db()
    did = _held_for(con, "x")
    con.execute("UPDATE deals SET title='Happy hour: $5 drafts, Mon-Fri 4-7pm, Sun all day', summary=NULL, days='[0,1,2,3,4,6]', "
                "start_time='16:00', end_time='19:00' WHERE deal_id=?", (did,))
    from dealfinder.atlas import windows
    sig = windows.row_sig(windows._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0])
    con.execute("DELETE FROM time_window WHERE deal_id=?", (did,))
    for n, (days, a, b, h) in enumerate((("[0,1,2,3,4]", "16:00", "19:00", "stated"), ("[6]", None, None, "all_day"))):
        con.execute("INSERT INTO time_window (deal_id, ord, days, days_basis, start_time, end_time, hours_basis, crosses_midnight, "
                    "source, sig) VALUES (?,?,?,'stated',?,?,?,0,'row',?)", (did, n, days, a, b, h, sig))
    li = C.listing(C.stored_listing(con, did))
    assert "Friday 4pm to 7pm | Sunday all day" in li and "headline" not in li, li
    con.execute("UPDATE time_window SET sig='old'")      # windows of another version of the row: an answer says the headline
    assert "headline schedule" in C.listing(C.stored_listing(con, did))


def test_2026_12_22_a_limit_of_another_offer_is_taken_out():
    con = fresh_db()
    did = _held_for(con, "leaves out a condition: x")
    con.execute("UPDATE deals SET summary='Happy hour: $5 drafts (dine-in only; one per guest)' WHERE deal_id=?", (did,))
    con.commit()
    RC.requeue(con, [did])
    assert RC.settle(con, [did], asker=answer(foreign="dine-in only"), workers=1)["pass"] == 1
    assert _summary(con, did) == "Happy hour: $5 drafts (one per guest)"


def test_2026_12_22_a_deal_that_is_over_or_no_deal_stays_held_also_when_the_check_cannot_tell():
    con = fresh_db()
    did = _held_for(con, "leaves out a condition: x")
    for bad in ({"current": False}, {"current": None}, {"real": False}, {"real": None}, {"cls": "other_location"}):
        assert RC.check_row(con, did, asker=answer(**bad))["verdict"] == "fail", bad
    ask = answer()
    assert RC.check_row(con, did, asker=ask)["verdict"] == "pass"
    assert "Today is 20" in ask.calls[0]


def test_2026_12_22_recheck_conditions_takes_only_rows_held_for_a_limit_alone():
    con = fresh_db()
    did = _held_for(con, "leaves out a condition: bar seating only (The listing omits it.)")
    assert RC.condition_failed(con) == [did] and RC.condition_failed(con, "2031-12-01") == []
    ask, was = answer(cond="bar seating only"), RC._kept(con, did)
    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "log")
        r = RC.recheck_conditions(con, [did], log, asker=ask, workers=1)
        assert r["pass"] == 1 and len(ask.calls) == 1 and mark(con, did) is None, r
        assert RC.undo_recheck(con, log) == {"undone": 1, "changed_since": 0} and RC._kept(con, did) == was
        logged = [[json.loads(x) for x in r] for r in con.execute(
            "SELECT old_terms, new_terms FROM deal_change WHERE old_deal_id=? AND status='repaired' ORDER BY at", (did,))]
        assert [[x["summary"] == was["summary"] for x in r] for r in logged] == [[True, False], [False, True]], logged
        assert all(x["valid_from"] is None and x["title"] for r in logged for x in r), "the whole row, as every other change"
        # a row something else changed since is left as it is
        RC.recheck_conditions(con, [did], log + "2", asker=ask, workers=1)
        con.execute("UPDATE deals SET summary='new words' WHERE deal_id=?", (did,))
        assert RC.undo_recheck(con, log + "2") == {"undone": 0, "changed_since": 1} and mark(con, did) is None
    con = fresh_db()
    _held_for(con, "hours do not match the text; leaves out a condition: bar seating only")
    assert RC.condition_failed(con) == [], "another objection too"


def test_2026_12_22_recheck_conditions_skips_a_row_the_readers_judged_otherwise_since():
    from dealfinder.atlas import adjudicate as ADJ
    con, omits = fresh_db(), "leaves out a condition: bar seating only"
    did = _held_for(con, omits)
    con.execute("CREATE TABLE IF NOT EXISTS adjudication (deal_id TEXT PRIMARY KEY, reason TEXT, verdict TEXT, why TEXT, url TEXT, "
                "page_hash TEXT, a_verdict TEXT, a_reason TEXT, b_verdict TEXT, b_reason TEXT, b_quote TEXT, by TEXT, at TEXT)")
    for a, why, b, kept in (("fail", omits, "wrong_terms", True), ("fail", omits, None, True), ("pass", "ok", "show", False),
                            ("fail", "days do not match the text; " + omits, None, False),
                            *(("fail", omits, b, False) for b in ADJ.B_REJECT if b != "wrong_terms")):
        con.execute("INSERT OR REPLACE INTO adjudication (deal_id, verdict, a_verdict, a_reason, b_verdict, at) VALUES (?,?,?,?,?,?)",
                    (did, "split", a, why, b, AT))
        assert (did in RC.condition_failed(con)) == kept, (a, why, b)


def test_2026_12_22_recheck_conditions_commits_each_batch_and_never_runs_beside_the_morning():
    from dealfinder.atlas import onboard
    con = fresh_db()
    did = _held_for(con, "leaves out a condition: bar seating only")
    batch, RC.BATCH = RC.BATCH, 1
    try:
        with tempfile.TemporaryDirectory() as tmp:
            RC.recheck_conditions(con, [did, "no such row"], os.path.join(tmp, "log"), asker=answer(), workers=1)
        assert False, "the second batch should stop the run"
    except TypeError:
        con.rollback()
        assert mark(con, did) is None, "the first batch is kept"
    finally:
        RC.BATCH = batch
    lock, onboard.morning_lock = onboard.morning_lock, lambda con: (_ for _ in ()).throw(onboard.Busy("held"))
    try:
        r = RC.recheck_conditions(con, [did], os.devnull, workers=1)
        assert r["stopped"] == "busy: held" and r["not_run"] == 1 and r["checked"] == 0, r
    finally:
        onboard.morning_lock = lock


def test_2026_12_22_days_or_hours_left_out_are_shown_as_left_out_not_as_every_day():
    row = {"title": "Half-price wings", "windows": [], "headline": {"days": None, "start": None, "end": None}, "stored": True}
    assert "days not listed, hours not listed" in C.listing(row)
    row["windows"] = [{"days": [0], "start": None, "end": None}]
    assert "Monday hours not listed" in C.listing(row)
    for t in ("every day", "all day"):
        assert t not in C.listing(row)
    assert "no days listed" not in C.PROMPT and "no hours" not in C.PROMPT
    con = fresh_db()
    did = _held_for(con, "days do not match the text")
    ask = answer(days=None, hours=None, cond="monday - friday 4pm - 7pm only")
    RC.requeue(con, [did])
    assert RC.settle(con, [did], asker=ask, workers=1)["pass"] == 1
    assert "monday - friday 4pm - 7pm only" in _summary(con, did), "and what was left out is added"
    row = {"title": "Happy hour", "summary": "Happy hour"}
    assert RC._new_limits(row, {"body": PAGE}, "Mon-Fri 4pm-7pm only") and not RC._new_limits(row, {"body": PAGE}, "Sat 4pm-7pm only")


def test_2026_12_22_a_title_that_says_all_day_beside_hours_the_page_keeps_it_to_fails():
    con = fresh_db()
    did = _held_for(con, "hours do not match the text")
    con.execute("UPDATE deals SET title='$5 draft beers, Mon-Fri all day', summary='$5 draft beers, Mon-Fri all day' WHERE deal_id=?", (did,))
    out = RC.check_row(con, did, asker=answer(hours=None, cond="monday - friday 4pm - 7pm only"))
    assert out["verdict"] == "fail" and out["reason"].startswith("hours do not match the text")
    assert RC.check_row(con, did, asker=answer(hours=None, cond="dine-in only; 21 and over"))["verdict"] == "pass"


def test_2026_12_22_the_block_holds_a_heading_far_above_the_quote():
    page = "monday to friday 3pm - 6pm happy hour menu " + "small plate of the kitchen, " * 90 + "house wings $6 basket"
    con = fresh_db()
    did = _held_for(con, "x")
    con.execute("UPDATE evidence SET quote='house wings $6 basket' WHERE deal_id=?", (did,))
    from dealfinder.atlas import page_store
    real, page_store.stored_text = page_store.stored_text, lambda c, u: (page, AT)
    try:
        assert "monday to friday 3pm - 6pm happy hour" in RC.unit_for(con, did)["body"]
    finally:
        page_store.stored_text = real


def test_2026_12_22_a_failed_row_corrected_since_is_checked_again_once_and_never_shown_unchecked():
    con = fresh_db()
    did = _held_for(con, "x")
    con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))         # never checked before
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    assert RC.corrected(con) == [], "as it was judged"
    con.execute("UPDATE deals SET title='Happy hour: $5 draft beers' WHERE deal_id=?", (did,))
    con.commit()
    assert RC.corrected(con) == [did]
    RC.requeue(con, RC.corrected(con))
    assert mark(con, did)["class"] == RC.PENDING, "held until its new check"
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    assert mark(con, did)["class"] == RC.FAILED and RC.corrected(con) == [], "once per correction"


def test_2026_12_22_recheck_held_takes_the_rows_of_the_old_rules_and_undoes():
    for why, kept in (("hours do not match the text (x)", True), ("days do not match the text; leaves out a condition: a; b (x)", True),
                      ("not in the unit's text: hours_not_in_unit:16:00", True), ("leaves out a condition: a", False),
                      ("the text's offer is menu_price, not a deal; days do not match the text", False)):
        con = fresh_db()
        did = _held_for(con, why)
        assert (RC.held_by_old_rules(con) == [did]) == kept, why
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    assert RC.held_by_old_rules(con) == [], "failed under the new rules: read once, never again"
    # a row out of the answers by its tier alone: held while its check runs, dropped from hold on a pass, undone whole
    con = fresh_db()
    did = _held_for(con, "x")
    from dealfinder.atlas import holds
    holds.drop(con, N.HOLD_KEY, did)
    con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))
    _own_location_page(con)
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, url) VALUES (?,?,?,?)", (did, "unserved", "site_contradicts", SITE))
    con.commit()
    assert RC.held_by_old_rules(con) == [did]
    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "log")
        assert RC.recheck_conditions(con, [did], log, asker=answer(cls="other_location"), workers=1)["fail"] == 1
        assert mark(con, did)["class"] == RC.FAILED
        assert RC.held_by_old_rules(con) == [], "read once: the next slice leaves it"
        assert RC.undo_recheck(con, log)["undone"] == 1 and mark(con, did) is None
        assert con.execute("SELECT 1 FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone() is None


def test_2026_12_22_an_own_location_row_is_released_by_tiers_only_after_a_pass_under_the_new_rules():
    from dealfinder.atlas import holds, tiers
    con = fresh_db()
    did = _held_for(con, "x")
    holds.drop(con, N.HOLD_KEY, did)
    _own_location_page(con)
    text = PAGE + " call 410-555-0101 or 734-555-0102"

    def tier():
        return tiers.tier_deal(con, did, text)
    real, tiers.load_identity = tiers.load_identity, lambda c, v, s: {
        "identity": "contradicts", "why": "other_area", "pages": 1, "matched": [], "other_area": True}
    try:
        for old in (None, {"verdict": "pass", "reason": "ok"}, {"verdict": "fail", "reason": "x"}):
            con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))
            if old:
                con.execute("INSERT INTO meta VALUES (?,?)", (f"row_check:{did}", json.dumps(old)))
            assert tier() == "unserved", ("deploy, then tiers: still held", old)
        for ask, served in ((answer(cls="other_location"), False), (answer(), True)):
            RC.requeue(con, [did])
            con.commit()
            RC.settle(con, [did], asker=ask, workers=1)
            assert (tier() != "unserved") == served
        _own_location_page(con, "44 Hill St")
        assert tier() == "unserved", "its location page prints another street: another store"
    finally:
        tiers.load_identity = real


def test_2026_12_22_recheck_held_reads_the_own_location_rows_first():
    con = fresh_db()
    first = "zzz"
    held = _held_for(con, "hours do not match the text")
    cols = [r[1] for r in con.execute("PRAGMA table_info(deals)") if r[1] != "deal_id"]
    con.execute(f"INSERT INTO deals (deal_id, {', '.join(cols)}) SELECT ?, {', '.join(cols)} FROM deals WHERE deal_id=?", (first, held))
    _own_location_page(con)
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, url) VALUES (?,?,?,?)", (first, "unserved", "site_contradicts", SITE))
    con.commit()
    assert held < first and RC.held_by_old_rules(con) == [first, held]
    _own_location_page(con, "44 Hill St")
    assert RC.held_by_old_rules(con) == [held], "another street on its location page: not read again"
    _own_location_page(con)
    # one of them the two readers serve since its page read is live (adjudicate.tier_lifts): left out
    con.execute("UPDATE deal_tier SET reasons='other_branch_page', page_checked='2031-11-28T10:00:00+00:00' WHERE deal_id=?", (first,))
    for at, want in (("2031-11-28T09:00:00+00:00", [first, held]), ("2031-11-28T11:00:00+00:00", [held])):
        con.execute("INSERT OR REPLACE INTO adjudication (deal_id, verdict, at) VALUES (?, 'serve', ?)", (first, at))
        assert RC.held_by_old_rules(con) == want, at


def test_2026_12_22_a_row_the_readers_serve_is_live_and_never_put_back_on_hold():
    con = fresh_db()
    did = _held_for(con, "hours do not match the text")
    for at, held in (("2031-11-28T09:00:00+00:00", True), ("2031-11-28T11:00:00+00:00", False)):     # before, after the mark
        con.execute("INSERT OR REPLACE INTO adjudication (deal_id, verdict, at) VALUES (?, 'serve', ?)", (did, at))
        assert (RC.held_by_old_rules(con) == [did]) == held, at
        assert (did in dict(RC._failed(con))) == held


def test_2026_12_22_each_batch_leaves_a_row_that_no_longer_qualifies():
    con = fresh_db()
    did = _held_for(con, "hours do not match the text")
    picked = RC.held_by_old_rules(con)
    from dealfinder.atlas import holds
    holds.drop(con, N.HOLD_KEY, did)                # released by something else after the list was picked
    con.commit()
    ask = answer(prices=False)
    with tempfile.TemporaryDirectory() as tmp:
        r = RC.recheck_conditions(con, picked, os.path.join(tmp, "log"), asker=ask, workers=1, pick=RC.held_by_old_rules)
        assert picked == [did] and mark(con, did) is None and not ask.calls and r["checked"] == 0
        assert open(os.path.join(tmp, "log")).read() == ""


def test_2026_12_22_a_row_whose_words_flip_gets_two_paid_checks_in_30_days_at_most():
    con = fresh_db()
    did = _held_for(con, "x")
    con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))         # never checked before
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    n = 0
    for i in range(6):
        con.execute("UPDATE deals SET title=? WHERE deal_id=?", (f"Happy hour: $5 {('drafts', 'beers')[i % 2 == 0]}", did))
        for d in RC.corrected(con):
            n += 1
            RC.requeue(con, [d])
            RC.settle(con, [d], asker=answer(prices=False), workers=1)
    assert n == 1, n
    v = json.loads(con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone()[0])
    con.execute("UPDATE deals SET title='Happy hour: $5 pints' WHERE deal_id=?", (did,))
    con.execute("UPDATE meta SET v=? WHERE k=?", (json.dumps({**v, "paid": ["2020-01-01T00:00:00+00:00", v["at"]]}), f"row_check:{did}"))
    assert RC.corrected(con) == [did]
    # a check before this rule counts as well: it is the row's first, the re-check its second
    con = fresh_db()
    did = _held_for(con, "x")
    old = {"verdict": "fail", "reason": "x", "by": "check:x", "at": store.now_iso()}
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"row_check:{did}", json.dumps(old)))
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    con.execute("UPDATE deals SET title='Happy hour: $5 pints' WHERE deal_id=?", (did,))
    assert RC.corrected(con) == []


def test_2026_12_22_a_new_wording_of_the_check_makes_no_row_look_corrected():
    con = fresh_db()
    did = _held_for(con, "x")
    RC.requeue(con, [did])
    RC.settle(con, [did], asker=answer(prices=False), workers=1)
    real, C.listing = C.listing, lambda o: "said otherwise: " + real(o)
    try:
        assert RC.corrected(con) == []
    finally:
        C.listing = real


def test_2026_12_22_recheck_held_leaves_what_an_owner_decided():
    con = fresh_db()
    did = _held_for(con, "hours do not match the text")
    real = N._owner_decided
    try:
        N._owner_decided = lambda c, ids: {did}
        assert RC.held_by_old_rules(con) == []
    finally:
        N._owner_decided = real
    assert RC.held_by_old_rules(con) == [did]


def test_2026_12_22_a_row_beside_one_refused_as_another_places_is_read_again_with_that_finding():
    """Pizza Pasta, Edison: three rows of the Manville page were refused as another place's, the fourth passed and was shown."""
    con = fresh_db()
    a = _write(con, "$2 tacos on Tuesday", "taco tuesday $2 tacos all day long", days=[1])
    b = _write(con, "$5 drafts happy hour", "happy hour monday - friday 4pm - 7pm $5 drafts", items=[{"name": "drafts", "price": 5.0}])
    ok = answer()
    RC.settle(con, [a, b], asker=ok, workers=1)
    assert RC.beside_elsewhere(con) == [] and not any("refused as another place's" in x for x in ok.calls)
    RC.requeue(con, [a])
    not_here = answer(cls="other_location")
    N._mark(con, a, {"class": RC.PENDING, "why": "again"}, RC.SOURCE)
    RC.settle(con, [a], asker=not_here, workers=1)
    assert mark(con, a)["class"] == RC.FAILED and RC.beside_elsewhere(con) == RC.beside_elsewhere(con, new=True) == [b]
    # read with the finding: a pass keeps it shown, and it is not read again
    with tempfile.TemporaryDirectory() as tmp:
        told, log = answer(), os.path.join(tmp, "log")
        assert RC.recheck_conditions(con, [b], log, asker=told, workers=1, pick=RC.beside_elsewhere)["pass"] == 1
        assert "refused as another place's" in told.calls[0] and mark(con, b) is None and RC.beside_elsewhere(con) == []
        assert RC.undo_recheck(con, log)["undone"] == 1 and RC.beside_elsewhere(con) == [b]
        # refused for anything but the place: it stays shown, with the verdict it had, and is not asked again
        old = con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{b}",)).fetchone()[0]
        r = RC.recheck_conditions(con, [b], log + "2", asker=answer(prices=False), workers=1, pick=RC.beside_elsewhere)
        assert (r["kept"], r["fail"]) == (1, 0) and mark(con, b) is None and RC.beside_elsewhere(con) == []
        now = json.loads(con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{b}",)).fetchone()[0])
        assert now == {**json.loads(old), "told": True}
        RC.undo_recheck(con, log + "2")
        assert con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{b}",)).fetchone()[0] == old
        r = RC.recheck_conditions(con, [b], log + "3", asker=not_here, workers=1, pick=RC.beside_elsewhere)
        assert r["fail"] == 1 and mark(con, b)["class"] == RC.FAILED, "another place's: down"
        RC.undo_recheck(con, log + "3")
    # another page of the venue, or a row refused for its price, says nothing of this one
    con.execute("UPDATE evidence SET url='https://kettle.test/menu' WHERE deal_id=?", (b,))
    assert RC.beside_elsewhere(con) == []
    con.execute("UPDATE evidence SET url='http://www.kettle.test/specials/' WHERE deal_id=?", (b,))
    assert RC.beside_elsewhere(con) == [b], "the same page in another spelling"
    con.execute("UPDATE meta SET v=json_set(v,'$.class','deal') WHERE k=?", (f"row_check:{a}",))
    assert RC.beside_elsewhere(con) == []


def test_2026_12_22_a_shown_row_stays_shown_when_the_model_stops_before_its_turn():
    """Review of #424: of 12 shown rows queued for their neighbour's sake, 11 were never asked and stayed hidden."""
    def stop(prompt, schema, model):
        return None, {"cost_usd": 0.0, "usage_limit": True, "error": "usage limit"}
    for repair in (True, False):
        con = fresh_db()
        ids = [_write(con, "$5 drafts happy hour", "happy hour monday - friday 4pm - 7pm $5 drafts",
                      items=[{"name": "drafts", "price": 5.0}], deal_id=f"d{n}") for n in range(12)]
        RC.settle(con, ids, asker=answer(), workers=1)
        first = _write(con, "$2 tacos on Tuesday", "taco tuesday $2 tacos all day long", days=[1])
        RC.settle(con, [first], asker=answer(cls="other_location"), workers=1)
        beside = RC.beside_elsewhere(con)
        assert len(beside) > 1 and set(beside) <= set(ids)
        if repair:
            with tempfile.TemporaryDirectory() as tmp:
                r = RC.recheck_conditions(con, beside, os.path.join(tmp, "log"), asker=stop, workers=1, pick=RC.beside_elsewhere)
        else:
            RC.requeue(con, beside, why=RC.BESIDE)
            r = RC.settle(con, asker=stop, workers=1)
        assert r["stopped"] and r["not_run"], r
        assert not any(mark(con, d) for d in beside) and RC.beside_elsewhere(con) == beside, "shown, and asked again next time"


def test_2026_12_22_a_banner_about_a_new_branch_is_not_cut_into_the_pages_heading():
    """LaRosa's offers page, 11 branches' own: cut at 70 characters its first words read as the Pleasant Ridge branch's page."""
    page = ("pizza deals & specials | larosa's pizzeria larosa's pleasant ridge-highland ave is now open at 3410 highland ave. "
            "we can't wait to serve you! " + PAGE)
    con = fresh_db(page)
    did = _write(con, "$2 tacos on Tuesday", "taco tuesday $2 tacos all day long", days=[1], page=page)
    assert "pleasant ridge-highland ave is now open at 3410" in RC.unit_for(con, did)["breadcrumb"][0]


def test_2026_12_22_a_page_that_prints_the_venues_own_address_says_so_beside_the_finding():
    """Danny's Cafe: the web address named the old street, the page "now open at our new location! 2461 South Church"."""
    for page, own in ((PAGE, True), (PAGE.replace("100 main st", "7 elm st"), False)):
        con = fresh_db(page)
        a = _write(con, "$2 tacos on Tuesday", "taco tuesday $2 tacos all day long", days=[1], page=page)
        b = _write(con, "$5 drafts happy hour", "happy hour monday - friday 4pm - 7pm $5 drafts",
                   items=[{"name": "drafts", "price": 5.0}], page=page)
        RC.settle(con, [a], asker=answer(cls="other_location"), workers=1)
        told = answer()
        RC.check_row(con, b, asker=told)
        assert "refused as another place's" in told.calls[0] and ("own address too" in told.calls[0]) == own
        assert not own or "100 main st" in told.calls[0]


def test_2026_12_22_quotes_the_page_holds_in_another_spelling_are_found():
    page = P_fold("weekly specials | saturday soft pretzels & beer $1 off | $7 pretzels and beer cheese! | $5 burgers "
                  "all day | $6.50 house wine | mon-fri 3pm-6pm: $8 cocktails | tacos $5.50 | tacos $50 | $3 beers | $3 beers")
    at = lambda q: (lambda s: page[s[0]:s[1]] if s[0] >= 0 else None)(RC._find(page, P_fold(q)))    # noqa: E731
    assert at("$5 burgers") == "$5 burgers"
    assert at("saturday $7 pretzels and beer cheese!") == "$7 pretzels and beer cheese"
    assert at("Mon - Fri 3 pm - 6 pm $8 cocktails") == "mon-fri 3pm-6pm: $8 cocktails"
    # still not found: words that are not there, a short quote whose place is a guess, a price that is part of another
    for q in ("$4 burgers", "$3 beers", "tacos $5", "$6 house wine", "$50 off everything on the menu", "$6", "house wine tacos $5",
              "sunday brunch buffet for the whole family only $7 pretzels"):
        assert at(q) is None, (q, at(q))


def P_fold(s):
    from dealfinder.atlas import page_set
    return page_set._fold(s)


def _unplaced(con, **watch):
    """A held row whose quote is on no stored text of its page, and that page as the refresh watches it."""
    with On():
        did = _write(con, "Oysters $1", "one dollar oysters on the patio every sunday", items=[{"name": "oysters", "price": 1.0}])
    w = {"url": SITE, "scope": "venue", "owner": "node/7", "outcome": "unchanged_hash", "error": None, "checked_at": AT, **watch}
    con.execute(f"INSERT OR REPLACE INTO page_watch ({','.join(w)}) VALUES ({','.join('?' * len(w))})", tuple(w.values()))
    con.commit()
    return did


def _status(con, did):
    return con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0]


def _asks(con):
    return con.execute("SELECT count(*) FROM page_reread WHERE done_at IS NULL").fetchone()[0]


def test_2026_12_22_both_readers_read_every_page_the_row_cites():
    """A home page gives the happy hour's times, the site's menu page its prices: good rows failed as "price not in the text"."""
    from dealfinder.atlas import adjudicate as AD
    home = "the copper kettle happy hour monday - friday 4pm - 7pm 100 main st"
    con = fresh_db(home)
    menu = "https://kettle.test/happy-hour"
    did = _write(con, "Happy hour Mon-Fri 4-7pm: $6 mules", "happy hour monday - friday 4pm - 7pm", [{"name": "mules", "price": 6.0}], [0, 1, 2, 3, 4], page=home)
    seen, ask = [], answer()

    def b(prompt, schema, model):
        seen.append(prompt)
        return {"verdict": "show", "words": "happy hour mules $6", "why": "ok"}
    assert RC.check_row(con, did, asker=answer())["facts"] == ["price_not_in_unit:6"]
    h = lineage.put_snapshot(con, FILLER + "happy hour mules $6 at the bar", None, AT)
    con.execute("INSERT INTO page_read (url, hash, owner, read_at, first_read, job, chars) VALUES (?,?,?,?,?,?,?)", (menu, h, "node/7", AT, AT, "refresh", 99))
    con.execute("INSERT INTO evidence (deal_id, url, quote, page_confirmed) VALUES (?,?,?,0)", (did, menu, "a line no longer there"))
    assert RC.check_row(con, did, asker=answer())["facts"], "a page that no longer holds its quote says nothing for the row"
    con.execute("UPDATE evidence SET quote='happy hour mules $6' WHERE url=?", (menu,))
    con.commit()
    got = AD.adjudicate_row(con, did, "not_a_deal", asker_a=ask, asker_b=lambda *x: (b(*x), {}))
    assert got["verdict"] == "serve", got
    assert len(seen + ask.calls) == 2 and all(menu in p and "mules $6 at the bar" in p for p in seen + ask.calls)


def test_2026_12_22_an_unplaced_row_gets_its_page_read_again_then_is_retired_never_shown():
    from dealfinder.atlas import refresh
    con = fresh_db()
    did = _unplaced(con)
    with On():
        ok = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    for n in range(RC.REREADS):
        assert RC.settle_unplaced(con)["pages_asked"] == 1 and _asks(con) == 1, n
        # asked for already: nothing is asked twice, however often the job runs
        assert RC.settle_unplaced(con) == {"rows": 1, "pages_asked": 0, "waiting": 1, "retired": 0}
        assert mark(con, did)["class"] == RC.PENDING and _status(con, did) == "active"
        refresh._reread_done(con, SITE, "confirmed 1")
    assert RC.settle_unplaced(con) == {"rows": 1, "pages_asked": 0, "waiting": 0, "retired": 1}
    assert _status(con, did) == "expired" and _asks(con) == 0
    assert mark(con, did)["class"] == RC.PENDING, "held still, should a later read store it again"
    why = con.execute("SELECT reason FROM deal_change WHERE old_deal_id=? AND status='expired'", (did,)).fetchone()[0]
    assert "never judged" in why and str(RC.REREADS) in why
    assert _status(con, ok) == "active" and mark(con, ok)["class"] == RC.PENDING, "a row that can be judged is left to the check"


def test_2026_12_22_a_reread_that_brings_the_quote_ends_in_a_check():
    from dealfinder.atlas import refresh
    con = fresh_db()
    did = _unplaced(con)
    RC.settle_unplaced(con)
    h = lineage.put_snapshot(con, PAGE + " one dollar oysters on the patio every sunday $1", None, AT)
    con.execute("UPDATE page_read SET hash=?, read_at='2031-11-29T10:00:00+00:00'", (h,))
    refresh._reread_done(con, SITE, "confirmed 1")
    assert RC.settle_unplaced(con)["rows"] == 0 and _status(con, did) == "active"
    assert RC.settle(con, [did], asker=answer(), workers=1)["checked"] == 1


def test_2026_12_22_a_page_that_refused_or_opted_out_is_never_asked_again():
    from dealfinder import crawl_rules
    for outcome, error in (("refused", "HTTP 403"), ("skipped", "resting: HTTP 403 (refresh, 12-20)"),
                           ("failed", "disallowed by robots.txt"), ("screened_none", "out_of_scope")):
        con = fresh_db()
        did = _unplaced(con, outcome=outcome, error=error)
        assert RC.settle_unplaced(con) == {"rows": 1, "pages_asked": 0, "waiting": 0, "retired": 1}, outcome
        assert (_asks(con), _status(con, did)) == (0, "expired")
    # refused after it was asked for: the ask is withdrawn
    con = fresh_db()
    did = _unplaced(con)
    RC.settle_unplaced(con)
    con.execute("UPDATE page_watch SET outcome='refused', error='HTTP 403'")
    assert RC.settle_unplaced(con)["retired"] == 1 and _asks(con) == 0
    # a host that only rests is left for later; it has cost the row no try
    con = fresh_db()
    did = _unplaced(con, outcome="skipped", error="resting until 2031-12-24")
    assert RC.settle_unplaced(con)["waiting"] == 1 and _asks(con) == 0
    real = crawl_rules.opted_out
    crawl_rules.opted_out = lambda u: True
    try:
        assert RC.settle_unplaced(con)["retired"] == 1 and _asks(con) == 0 and _status(con, did) == "expired"
    finally:
        crawl_rules.opted_out = real


def _passed(con, title="Happy hour Mon-Fri 4-7pm: $5 drafts", items=None):
    did = _write(con, title, QUOTE, items=items or [{"name": "drafts", "price": 5.0}], days=[0, 1, 2, 3, 4])
    assert RC.settle(con, [did], asker=answer(), workers=1)["pass"] == 1
    return did


QUOTE = "happy hour monday - friday 4pm - 7pm $5 drafts $7 margaritas"


def _cleared(con):
    """A row its check failed and the two readers then served, so it is shown."""
    did = _write(con, "Happy hour Mon-Fri 4-7pm: $5 drafts", QUOTE, items=[{"name": "drafts", "price": 5.0}], days=[0, 1, 2, 3, 4])
    assert RC.settle(con, [did], asker=answer(prices=False), workers=1)["fail"] == 1
    con.execute("INSERT INTO adjudication (deal_id, reason, verdict, url, at) VALUES (?, 'not_a_deal', 'serve', ?, ?)",
                (did, SITE, store.now_iso()))
    con.commit()
    assert doubt.doubts(con, [did]) == {}
    return did


def _unchecked(con, n):
    """Served rows of before the row check, on one page: no verdict, no mark."""
    from dealfinder.atlas import tiers
    out = []
    with On(value="0"):
        for k in range(n):
            did = _write(con, "Happy hour Mon-Fri 4-7pm: $5 drafts", QUOTE, items=[{"name": "drafts", "price": 5.0}],
                         days=[0, 1, 2, 3, 4], deal_id=f"old{k}")
            tiers.tier_deal(con, did, PAGE)
            out.append(did)
    con.commit()
    return out


def test_2026_12_25_a_served_row_is_checked_while_shown_and_held_only_when_it_fails():
    con = fresh_db()
    ids = _unchecked(con, 3)
    assert RC.never_checked(con, ids[::-1]) == ids[::-1], "served, unchecked, in the order given"
    log = str(TMP / "served.jsonl")
    seen = []

    def ask(prompt, schema, model):
        seen.append(doubt.doubts(store.connect(), ids))
        return answer(prices=len(seen) != 1)(prompt, schema, model)
    was, RC.BATCH, quiet = RC.BATCH, 2, national.in_quiet
    national.in_quiet = lambda *a: False
    try:
        res = RC.check_served(con, ids, log, asker=ask, workers=1)
    finally:
        RC.BATCH, national.in_quiet = was, quiet
    assert (res["pass"], res["fail"]) == (2, 1) and seen[0] == {} and doubt.doubts(con, ids) == {ids[0]: "not_a_deal"}, (res, seen)
    assert RC.never_checked(con, ids) == [], "run again, nothing is paid twice"
    assert RC.undo_served(con, log) == {"undone": 3, "changed_since": 0} and RC.never_checked(con, ids) == ids


def _served(con, ids, log, ask):
    quiet, national.in_quiet = national.in_quiet, lambda *a: False
    try:
        return RC.check_served(con, ids, log, asker=ask, workers=1)
    finally:
        national.in_quiet = quiet


def test_2026_12_25_a_served_row_without_an_answer_changed_or_decided_meanwhile_stays_as_it_was():
    con = fresh_db()
    one, two, three = _unchecked(con, 3)
    log = str(TMP / "served2.jsonl")

    def meanwhile(sql, *args):
        def ask(prompt, schema, model):
            c2 = store.connect()
            c2.execute(sql, args)
            c2.commit()
            return answer(prices=False)(prompt, schema, model)
        return ask
    _served(con, [one], log, lambda *a: (None, {}))
    _served(con, [two], log, meanwhile("UPDATE deals SET summary='new words' WHERE deal_id=?", two))
    real, N._owner_decided = N._owner_decided, lambda c, ids: set(ids) & decided
    decided = set()
    try:
        _served(con, [three], log, lambda *a: (decided.add(three), answer(prices=False)(*a))[1])
    finally:
        N._owner_decided = real
    assert doubt.doubts(con, [one, two, three]) == {} and RC.never_checked(con, [one, two, three]) == [one, two, three]
    assert RC.undo_served(con, log) == {"undone": 0, "changed_since": 0}
    assert con.execute("SELECT summary FROM deals WHERE deal_id=?", (two,)).fetchone()[0] == "new words"


def test_2026_12_25_a_row_rewritten_while_it_waits_its_turn_gets_no_verdict():
    con = fresh_db()
    one, two = _unchecked(con, 2)
    log = str(TMP / "served5.jsonl")

    def ask(prompt, schema, model):
        c2 = store.connect()
        c2.execute("UPDATE deals SET summary='new words' WHERE deal_id=?", (two,))
        c2.commit()
        return answer(prices=False)(prompt, schema, model)
    _served(con, [one, two], log, ask)
    assert RC.never_checked(con, [one, two]) == [two]
    assert RC.undo_served(con, log) == {"undone": 1, "changed_since": 0}
    assert con.execute("SELECT summary FROM deals WHERE deal_id=?", (two,)).fetchone()[0] == "new words"


def test_2026_12_25_the_undo_leaves_a_row_alone_that_changed_since():
    con = fresh_db()
    one, two = _unchecked(con, 2)
    log = str(TMP / "served3.jsonl")
    assert _served(con, [one, two], log, answer(prices=False))["fail"] == 2
    con.execute("UPDATE deals SET days='[1]' WHERE deal_id=?", (one,))
    con.execute("DELETE FROM time_window WHERE deal_id=?", (one,))
    assert RC.undo_served(con, log) == {"undone": 1, "changed_since": 1} and mark(con, one) and mark(con, two) is None


def test_2026_12_25_the_served_check_stops_in_the_mornings_hours():
    con = fresh_db()
    ids = _unchecked(con, 1)
    quiet, national.in_quiet = national.in_quiet, lambda *a: True
    try:
        res = RC.check_served(con, ids, str(TMP / "served4.jsonl"), asker=answer(), workers=1)
    finally:
        national.in_quiet = quiet
    assert res["not_run"] == 1 and res["stopped"] and not res["checked"], res


def test_2026_12_25_the_morning_script_is_seen_by_the_lock_it_holds():
    was, national.O.LOCK = national.O.LOCK, TMP / "lock"
    national.O.LOCK.mkdir()
    run = subprocess.Popen(["/bin/sh", "-c", "sleep 30; : atlas-morning.sh"])
    try:
        assert not national.morning_runs(), "no pid"
        for pid, seen in ((run.pid, True), (os.getpid(), False)):
            (national.O.LOCK / "pid").write_text(str(pid))
            assert national.morning_runs() == seen
    finally:
        run.kill()
        national.O.LOCK = was


def test_2026_12_25_a_change_of_terms_drops_the_two_readers_clearance():
    """Ember & Eagle: cleared at $8 wine and $10 cocktails, rewritten the next day to $5 for both, and still shown."""
    con = fresh_db()
    did = _cleared(con)
    old = dict(items=[{"name": "drafts", "price": 5.0}], days=[0, 1, 2, 3, 4], deal_id=did)
    _write(con, "Mon-Fri 4-7pm happy hour: $5 drafts", QUOTE, **old)
    assert doubt.doubts(con, [did]) == {}, "other words, the same terms"
    _write(con, "Mon-Fri 4-7pm happy hour: $7 drafts", QUOTE, **{**old, "items": [{"name": "drafts", "price": 7.0}]})
    assert mark(con, did)["class"] == RC.PENDING and doubt.doubts(con, [did]) == {did: "not_a_deal"}
    assert RC.settle(con, None, asker=answer(), workers=1)["pass"] == 1 and doubt.doubts(con, [did]) == {}


def test_2026_12_25_a_clearance_older_than_the_failed_check_counts_for_nothing():
    con = fresh_db()
    did = _cleared(con)
    con.execute("UPDATE adjudication SET at='2026-12-01T00:00:00+00:00'")
    assert doubt.doubts(con, [did]) == {did: "not_a_deal"}
    _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=[0, 1, 2, 3, 4], deal_id=did)
    assert mark(con, did)["class"] == RC.FAILED, "not in the check again, so never shown because the model was not asked"


def test_2026_12_25_a_cleared_row_the_model_was_not_asked_about_is_asked_next_time():
    con = fresh_db()
    did = _cleared(con)
    con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))         # served by a clearance alone
    _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=[0, 1, 2, 3, 4], deal_id=did)
    real = modelpool.map_calls
    modelpool.map_calls = lambda fn, xs, *a, **k: [None for _ in xs]
    try:
        RC.settle(con, None, workers=1)
    finally:
        modelpool.map_calls = real
    assert mark(con, did) is None and RC.moved(con) == [did]


def test_2026_12_22_a_passed_row_whose_terms_change_goes_back_to_the_check():
    for change in ({"items": [{"name": "drafts", "price": 7.0}]}, {"days": [0, 1]},
                   {"title": "Happy hour Mon-Fri 4-7pm: half off drafts"}):
        con = fresh_db()
        did = _passed(con)
        kw = {"title": "Happy hour Mon-Fri 4-7pm: $5 drafts", "items": [{"name": "drafts", "price": 5.0}],
              "days": [0, 1, 2, 3, 4], **change}
        _write(con, kw.pop("title"), QUOTE, deal_id=did, **kw)
        assert mark(con, did)["class"] == RC.PENDING and did in doubt.doubts(con, [did]), change
        assert RC.settle(con, None, asker=answer(), workers=1)["pass"] == 1 and mark(con, did) is None


def test_2026_12_22_a_passed_row_stays_shown_when_only_words_change_and_after_two_paid_checks():
    con = fresh_db()
    did = _passed(con)
    five, days = [{"name": "drafts", "price": 5.0}], [0, 1, 2, 3, 4]
    _write(con, "Weekday happy hour: $5 drafts", QUOTE, items=[{"name": "draft beers", "price": 5.0}], days=days, deal_id=did)
    assert mark(con, did) is None                                # another wording of the same terms
    _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=days, deal_id=did)
    assert RC.settle(con, None, asker=answer(), workers=1)["pass"] == 1
    _write(con, "$5 drafts", QUOTE, items=five, days=days, deal_id=did)
    assert mark(con, did) is None                                # RC.PAID_MAX checks in 30 days: no third one


def test_2026_12_22_a_changed_row_the_check_does_not_reach_is_shown_again_and_asked_next_time():
    from dealfinder.atlas import jobs
    seven = [{"name": "drafts", "price": 7.0}]
    for stopped in ("not run", "no answer"):
        con = fresh_db()
        did = _passed(con)
        _write(con, "$7 drafts", QUOTE, items=seven, days=[0, 1, 2, 3, 4], deal_id=did)
        assert mark(con, did)["why"] == RC.MOVED
        real = modelpool.map_calls
        if stopped == "not run":
            modelpool.map_calls = lambda fn, xs, *a, **k: [None for _ in xs]
        else:
            modelpool.map_calls = lambda fn, xs, *a, **k: [{"verdict": "none", "reason": "timeout", "by": "check:x"} for _ in xs]
        try:
            RC.settle(con, None, workers=1)
        finally:
            modelpool.map_calls = real
        assert doubt.doubts(con, [did]) == {}, stopped              # not a day out of the answers for our own limit
        assert RC.moved(con) == [did]
        real, RC.settle = RC.settle, lambda con, ids, **k: real(con, ids, **{**k, "asker": answer()})
        try:
            assert jobs.main(["row-check", "--exit-zero"]) == 0
        finally:
            RC.settle = real
        v = json.loads(con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone()[0])
        assert len(v["paid"]) == 2 and RC.moved(con) == [] and doubt.doubts(con, [did]) == {}, v


def test_2026_12_22_a_changed_row_is_settled_by_the_read_that_changed_it():
    con = fresh_db()
    did = _passed(con)
    with RC.staged() as ids:
        _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=[0, 1, 2, 3, 4], deal_id=did)
    assert RC.take(con, ids) == [did]                            # what discover.read_venue_sites settles when its read ends


def test_2026_12_22_the_next_date_of_a_listed_special_is_no_new_term():
    a = {"title": "x", "valid_from": "2031-12-01", "valid_to": "2031-12-01"}
    b = {**a, "valid_from": "2031-12-08", "valid_to": "2031-12-08"}
    assert writer.terms_moved(a, b, {}) and not writer.terms_moved(a, b, {"basis": [one_day.LISTED]})


def test_2026_12_22_a_write_check_that_crashes_holds_the_row_and_is_counted():
    from dealfinder.atlas import other_location, refresh, row_terms

    def boom(*a, **k):
        raise RuntimeError("check bug")
    for rule, mod, name in (("not_deal", N, "mark_at_write"), ("row_check", RC, "again"),
                            ("terms", row_terms, "after_write"), ("branch", other_location, "after_write")):
        con = fresh_db()
        did = _passed(con)
        real = getattr(mod, name)
        setattr(mod, name, boom)
        try:
            _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=[0, 1, 2, 3, 4], deal_id=did)
        finally:
            setattr(mod, name, real)
        m = mark(con, did)
        assert m["class"] == RC.PENDING and doubt.doubts(con, [did]) == {did: "not_a_deal"}, (rule, m)
        s = refresh.status(con)
        assert s["write_checks_crashed"] == {rule: 1} and f"{rule} 1" in refresh.status_text(s), s["write_checks_crashed"]
        assert con.execute("SELECT title FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "$7 drafts"
        assert RC.settle(con, None, asker=answer(), workers=1)["pass"] == 1 and doubt.doubts(con, [did]) == {}


def _crashing(mod, name, fn):
    def boom(*a, **k):
        raise RuntimeError("check bug")
    real = getattr(mod, name)
    setattr(mod, name, boom)
    try:
        return fn()
    finally:
        setattr(mod, name, real)


def test_2026_12_22_a_rule_that_always_crashes_on_a_row_is_paid_for_twice_at_most():
    from dealfinder.atlas import row_terms
    con = fresh_db()
    did = _passed(con)
    asked = 0
    for _ in range(5):
        _crashing(row_terms, "after_write", lambda: _write(con, "Happy hour Mon-Fri 4-7pm: $5 drafts", QUOTE, deal_id=did,
                                                           items=[{"name": "drafts", "price": 5.0}], days=[0, 1, 2, 3, 4]))
        asked += RC.settle(con, None, asker=answer(), workers=1)["checked"]
    assert asked == 1 and mark(con, did) is None, asked          # the pass before was the first of RC.PAID_MAX
    n = con.execute("SELECT COUNT(*) FROM deal_change WHERE status=?", (writer.CRASHED,)).fetchone()[0]
    assert n == 5, "shown again, but every crash is still counted"


def test_2026_12_22_a_crash_beside_a_change_of_terms_keeps_the_row_held_when_the_check_stops():
    from dealfinder.atlas import other_location
    con = fresh_db()
    did = _passed(con)
    _crashing(other_location, "after_write", lambda: _write(con, "$7 drafts", QUOTE, deal_id=did, days=[0, 1, 2, 3, 4],
                                                            items=[{"name": "drafts", "price": 7.0}]))
    assert "branch" in mark(con, did)["why"], mark(con, did)
    real = modelpool.map_calls
    modelpool.map_calls = lambda fn, xs, *a, **k: [None for _ in xs]
    try:
        RC.settle(con, None, workers=1)
    finally:
        modelpool.map_calls = real
    assert doubt.doubts(con, [did]) == {did: "not_a_deal"}


def _fold(con, did, title, items):
    ev = [{"url": SITE, "host": "kettle.test", "kind": "venue_site", "quote": title, "page_confirmed": 1, "checked_at": AT}]
    writer.fold_into(con, did, {"title": title, "items": items, "_dayparts": [], "_categories": [], "_gates": []}, ev, "confirmed",
                     "screen:" + SITE)
    con.commit()


def test_2026_12_22_a_second_row_folded_into_a_passed_one_meets_the_same_checks():
    con = fresh_db()
    did = _passed(con)
    _fold(con, did, "$5 drafts", [{"name": "drafts", "price": 5.0}])
    assert mark(con, did) is None                                # the same item again: nothing changed
    _fold(con, did, "$7 margaritas", [{"name": "margaritas", "price": 7.0}])
    m = mark(con, did)
    assert m["class"] == RC.PENDING and m["why"] == RC.MOVED, m
    assert RC.settle(con, None, asker=answer(), workers=1)["pass"] == 1 and doubt.doubts(con, [did]) == {}
    _fold(con, did, "$4 cider", [{"name": "cider", "price": 4.0}])
    assert mark(con, did) is None                                # RC.PAID_MAX, as for a rewrite


def test_2026_12_22_a_fold_keeps_the_holds_of_the_first_read_and_classes_the_row_as_stored():
    from dealfinder.atlas import holds, row_terms
    con = fresh_db()
    did = _passed(con)
    holds.put(con, row_terms.HOLD_KEY, did, {"cause": "days", "why": "x", "by": "write"})
    _fold(con, did, "$7 margaritas", [{"name": "margaritas", "price": 7.0}])
    assert holds.get(con, row_terms.HOLD_KEY, did) is not None   # no page text here: the terms rule judges nothing
    con = fresh_db()
    title = "10% off your first order when you sign up"
    did = _write(con, title, title, items=[{"name": "order", "price": None}])
    assert mark(con, did)["class"] == "per_user"
    _fold(con, did, "drafts", [{"name": "drafts", "price": None}])
    assert mark(con, did)["class"] == "per_user"                 # judged on the whole row, not on the second one


def test_2026_12_22_a_row_whose_class_is_lifted_is_checked_when_it_never_was():
    seven = [{"name": "margaritas", "price": 7.0}]
    new = lambda con, did: _write(con, "$7 margaritas", QUOTE, items=seven, days=[0], deal_id=did)  # noqa: E731
    for lift in (lambda con, did: _fold(con, did, "$7 margaritas", seven), new):
        con = fresh_db()
        did = _write(con, "Private party package", "private party package", items=[{"name": "party", "price": None}])
        assert mark(con, did)["class"] == "private_event"
        lift(con, did)
        assert mark(con, did)["class"] == RC.PENDING, mark(con, did)
        assert did in doubt.doubts(con, [did])              # (the rewrite is also held for its days)


def test_2026_12_22_a_check_that_crashes_on_a_fold_holds_the_row():
    con = fresh_db()
    did = _passed(con)
    _crashing(N, "mark_at_write", lambda: _fold(con, did, "$7 margaritas", [{"name": "margaritas", "price": 7.0}]))
    assert "not_deal" in mark(con, did)["why"], mark(con, did)
    did = _passed(fresh_db())
    con = store.connect()
    con.execute("UPDATE deals SET scope='brand' WHERE deal_id=?", (did,))
    _crashing(N, "mark_at_write", lambda: _fold(con, did, "$7 margaritas", [{"name": "margaritas", "price": 7.0}]))
    assert mark(con, did) is None                                # a chain's offer has its own checks


def test_2026_12_22_a_crash_leaves_nothing_half_done_and_does_not_touch_an_owners_decision():
    con = fresh_db()
    did = _passed(con)
    con.execute("INSERT INTO deal_override (at, deal_id, status) VALUES (?,?,'restore')", (AT, did))
    real = N.mark_at_write

    def half(con, did, *a):
        con.execute("UPDATE deals SET title='half' WHERE deal_id=?", (did,))
        raise RuntimeError("check bug")
    N.mark_at_write = half
    try:
        _write(con, "$7 drafts", QUOTE, items=[{"name": "drafts", "price": 7.0}], days=[0, 1, 2, 3, 4], deal_id=did)
    finally:
        N.mark_at_write = real
    assert con.execute("SELECT title FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "$7 drafts"
    assert mark(con, did) is None


def test_2026_12_22_every_hold_of_the_write_names_its_rule():
    """The hold table's kind is the rule's id (writer.RULES), its cause what the rule found; the row check shares
    not_deal's kind and is told apart by its class."""
    from dealfinder.atlas import holds, other_location, row_terms
    kinds = {holds.KINDS[p][1] for p in (N.HOLD_KEY, row_terms.HOLD_KEY, other_location.HOLD_KEY)}
    assert [r for r, _check in writer.RULES] == ["not_deal", "row_check", "terms", "branch"]
    assert kinds == {"not_deal", "terms", "branch"}
    con = fresh_db()
    did = _write(con, "10% off your first order when you sign up", "10% off your first order when you sign up", items=[])
    did2 = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[4])
    got = {tuple(r) for r in con.execute("SELECT subject_id, kind, cause FROM hold")}
    assert (did, "not_deal", "per_user") in got and (did2, "not_deal", RC.PENDING) in got, got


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
