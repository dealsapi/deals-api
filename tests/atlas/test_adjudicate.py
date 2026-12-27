"""Offline tests for the held-row adjudicator (2026-12-11; atlas/adjudicate.py, the lift in doubt.doubts_since;
docs/DECISIONS.md "Held rows adjudicated by machine readers").

Fixture rows and pages are invented. No network (sockets refused), no model: both readers are stubs.

    .venv/bin/python tests/atlas/test_adjudicate.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_adjudicate_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_ADJUDICATE", None)
os.environ["ATLAS_ROW_CHECK"] = "0"           # rows written here are not staged by the row check
os.environ["ATLAS_NOT_DEAL"] = "1"
os.environ["ATLAS_ADJ_SKIP_B"] = "0"          # both readers asked, as the older tests expect; its own test turns it on
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import adjudicate as A, doubt, holds, lineage, not_deal as N, store, writer  # noqa: E402
from dealfinder.atlas import still_on_page as SOP  # noqa: E402

SITE = "https://kettle.test/specials"
AT = "2031-11-28T10:00:00+00:00"
PAST = "2026-01-01T00:00:00+00:00"   # when a hold began: before any verdict a run writes now
FILLER = ("our kitchen serves seasonal plates from local farms and walk-ins are welcome at the bar, groups of eight "
          "or more please call ahead. ") * 4
PAGE = ("specials | the copper kettle " + FILLER + "taco tuesday $2 tacos all day long. " + FILLER +
        "happy hour monday - friday 4pm - 7pm $5 drafts $7 margaritas *bar seating only " + FILLER +
        "sign up for rewards and get a free taco. " + FILLER + "100 main st")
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


def _write(con, title, quote, items=None, days=None, valid_to=None):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title,
           "items": items or [{"name": "tacos", "price": 2.0}], "deal_type": "special", "days": days,
           "start_time": None, "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store",
           "valid_to": valid_to}
    ev = [{"url": SITE, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": AT}]
    did = writer.write_local(con, row, {}, ev, source="screen:" + SITE, page_text=PAGE, page_url=SITE, fetched_at=AT)
    con.commit()
    return did


def still_on_page(con, did, at=PAST):
    con.execute("INSERT OR REPLACE INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, misses, "
                "first_miss_at) VALUES (?,?,?,?,?,?,2,?)", (did, SITE, at, "absent", SOP.STILL_ON_PAGE, at, at))
    con.commit()


def ask_a(verdict="pass"):
    def ask(prompt, schema, model):
        ok = verdict == "pass"
        return ({"stated": ok, "class": "deal" if ok else "menu_price", "prices_right": True, "days_right": True,
                 "hours_right": True, "missing_condition": None, "foreign_condition": None, "current": True, "real": True, "note": "ok"}, {})
    return ask


def ask_b(verdict="show", words="taco tuesday $2 tacos all day long"):
    calls = []

    def ask(prompt, schema, model):
        calls.append((prompt, model))
        return ({"verdict": verdict, "words": words, "why": "stub"}, {})
    ask.calls = calls
    return ask


# ------------------------------------------------------------------------------------------------ pure
def test_decide_serves_only_when_both_readers_serve_with_words_on_the_page():
    assert A.decide({}, {"verdict": "pass"}, {"verdict": "show", "words_located": True})[0] == "serve"
    assert A.decide({}, {"verdict": "pass"}, {"verdict": "show", "words_located": False})[0] == "split"
    assert A.decide({}, {"verdict": "fail"}, {"verdict": "show", "words_located": True})[0] == "split"
    assert A.decide({}, {"verdict": "pass"}, {"verdict": "not_offered"})[0] == "split"
    for bv in A.B_REJECT:
        assert A.decide({}, {"verdict": "fail"}, {"verdict": bv})[0] == "drop", bv
    assert A.decide({}, {"verdict": "fail"}, {"verdict": "unclear"})[0] == "split"
    assert A.decide({}, {"verdict": "none"}, {"verdict": "show", "words_located": True})[0] == "none"
    assert A.decide({}, {"verdict": "pass"}, {"verdict": "none"})[0] == "none"
    assert A.decide({"past": True}, {}, {})[0] == "drop"


def test_words_on_page_and_past_dates():
    page = A._fold("Happy Hour Monday – Friday 4PM-7PM: $5 drafts, $7 margaritas")
    assert A.words_on_page("happy hour monday - friday 4pm-7pm: $5 drafts", page)
    assert not A.words_on_page("half price wings all night", page)
    assert not A.words_on_page("", page)
    assert A.past_dated("2026-12-01", "2026-12-11") and not A.past_dated("2026-12-11", "2026-12-11")
    assert not A.past_dated(None, "2026-12-11")


def test_a_row_without_a_stated_amount_is_dropped_for_a_reread():
    assert A.stated_amount({"title": "$2 off pints at happy hour", "items": "[]"})
    assert A.stated_amount({"title": "Happy hour", "items": json.dumps([{"name": "drafts", "price": 5}])})
    assert A.stated_amount({"title": "Sunday happy hour: 25% off any bottle of wine"})
    assert A.stated_amount({"title": "Kids eat free on Sundays"})
    assert not A.stated_amount({"title": "Happy hour bites and drinks from $3-$10", "items": "[]"})
    assert not A.stated_amount({"title": "Weekday happy hour 4-7pm: discounted bites, beer, wine and cocktails"})
    assert A.decide({"no_amount": True}, {"verdict": "pass"}, {"verdict": "show", "words_located": True})[0] == "drop"


def test_reread_is_asked_when_a_reader_says_the_terms_differ():
    assert A.wants_reread({"verdict": "pass"}, {"verdict": "wrong_terms"})
    assert A.wants_reread({"verdict": "fail", "reason": "hours do not match the text"}, {"verdict": "not_offered"})
    assert not A.wants_reread({"verdict": "fail", "reason": "the text's offer is menu_price, not a deal"},
                              {"verdict": "not_a_deal"})


def test_reader_b_is_another_framing_than_the_checker():
    # (2026-12-21) reader B moved from Opus to Sonnet for usage (the owner), so it may share the checker's model; its
    # independence now rests on the framing alone. ATLAS_ADJ_MODEL_B=opus restores a second model.
    from dealfinder.atlas import unit_check
    assert A.PROMPT_B != unit_check.PROMPT and "Today is" in A.PROMPT_B
    assert A.MEASURE_PROMPT not in (A.PROMPT_B, unit_check.PROMPT)


def test_2026_12_22_reader_b_rejects_a_left_out_limit_only_when_it_is_for_a_group():
    """5 of 10 good rows stayed held because reader B called "dine-in only" or "no holidays" left out a wrong term."""
    from dealfinder.atlas import unit_check
    assert A.LEFT_OUT in A.PROMPT_B
    # reader A only reports it: row_check._groups then adds the group to the row, or fails the row
    assert "A limit left out is not wrong: report it in 6." in unit_check.PROMPT
    assert "leaving out a limit" not in A.PROMPT_B and 'a missing "dine-in only"' not in A.PROMPT_B


def test_reader_b_is_not_asked_when_a_fails_and_the_row_stays_held():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    asked = []
    def b(prompt, schema, model):
        asked.append(1)
        return ask_b()(prompt, schema, model)
    os.environ["ATLAS_ADJ_SKIP_B"] = "1"
    try:
        r = A.run(con, asker_a=ask_a("fail"), asker_b=b, workers=1, apply=True, servable_only=False)
        assert r["split"] == 1 and not asked and "B not asked" in r["rows"][0]["why"], r
        assert A.run(con, asker_a=ask_a(), asker_b=b, workers=1, apply=False, redo=True, servable_only=False)["serve"] == 1
        assert asked, "a row A passes still needs B"
    finally:
        os.environ["ATLAS_ADJ_SKIP_B"] = "0"


def test_run_limit_reads_never_read_rows_first():
    keep = A.targets, A._verdicts, A.adjudicate_row
    A.targets = lambda con, now=None, **k: [{"deal_id": d, "reason": "still_on_page", "began": None} for d in "abc"]
    A._verdicts = lambda con, ids: {"a": {"verdict": "split", "at": "2026-12-20"}, "b": {"verdict": "split", "at": "2026-12-01"}} if ids else {}
    A.adjudicate_row = lambda con, did, reason=None, **k: {"deal_id": did, "reason": reason, "verdict": "none"}
    os.environ["ATLAS_ADJ_RUN_LIMIT"] = "2"
    try:
        r = A.run(fresh_db(), workers=1)
        assert [x["deal_id"] for x in r["rows"]] == ["c", "b"] and r["run_limit_deferred"] == 1, r
    finally:
        A.targets, A._verdicts, A.adjudicate_row = keep
        del os.environ["ATLAS_ADJ_RUN_LIMIT"]


# ------------------------------------------------------------------------------------------------ the job and the lift
def test_a_still_on_page_row_both_readers_serve_is_lifted_and_a_newer_miss_holds_it_again():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}
    assert [t["deal_id"] for t in A.targets(con, servable_only=False)] == [did]
    b = ask_b()
    res = A.run(con, asker_a=ask_a(), asker_b=b, workers=1, apply=True, servable_only=False)
    assert res["serve"] == 1 and res["targets"] == 1, res
    assert b.calls and b.calls[0][1] == A.MODEL_B and "Copper Kettle" in b.calls[0][0]
    row = con.execute("SELECT verdict, a_verdict, b_verdict, page_hash FROM adjudication WHERE deal_id=?", (did,)).fetchone()
    assert tuple(row[:3]) == ("serve", "pass", "show") and row[3], tuple(row)
    assert doubt.doubts(con, [did]) == {}                     # served
    assert A.targets(con, servable_only=False) == []          # nothing left to read
    # a newer doubt (a later miss) began after the verdict: held again, and read again
    still_on_page(con, did, at="2099-01-01T00:00:00+00:00")
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}
    assert [t["deal_id"] for t in A.targets(con, servable_only=False)] == [did]


def test_a_hold_another_job_puts_on_the_row_while_it_is_read_stands():
    """(2026-12-26) the national job writes beside this one: its hold is newer than what the readers read."""
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    b = ask_b()

    def held_meanwhile(prompt, schema, model):
        time.sleep(1.1)                                     # (the store's times are whole seconds)
        still_on_page(store.connect(), did, at=store.now_iso())
        time.sleep(1.1)
        return b(prompt, schema, model)
    assert A.run(con, asker_a=ask_a(), asker_b=held_meanwhile, workers=1, apply=True, servable_only=False)["serve"] == 1
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}


def test_a_lifted_row_still_meets_the_content_rules():
    con = fresh_db()
    did = _write(con, "Free taco when you sign up for rewards", "sign up for rewards and get a free taco",
                 items=[{"name": "free taco", "price": None}])
    still_on_page(con, did)
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}
    A.run(con, ids=[did], asker_a=ask_a(), asker_b=ask_b(), workers=1, apply=True, servable_only=False)
    got = doubt.doubts(con, [did])
    assert got == {did: "not_a_deal"}, (got, holds.get(con, N.HOLD_KEY, did))    # the owner's rule still holds it


def test_both_reject_is_dropped_held_with_its_reason_and_a_dry_run_writes_nothing():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    r0 = A.run(con, asker_a=ask_a("fail"), asker_b=ask_b("not_a_deal", ""), workers=1, apply=False, servable_only=False)
    assert r0["drop"] == 1 and con.execute("SELECT COUNT(*) FROM adjudication").fetchone()[0] == 0
    A.run(con, asker_a=ask_a("fail"), asker_b=ask_b("not_a_deal", ""), workers=1, apply=True, servable_only=False)
    v = con.execute("SELECT verdict, why FROM adjudication WHERE deal_id=?", (did,)).fetchone()
    assert v[0] == "drop" and "both readers reject" in v[1], tuple(v)
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}
    assert A.targets(con, servable_only=False) == []          # same page text, within RECHECK_D: not read again
    assert [t["deal_id"] for t in A.targets(con, servable_only=False, now="2099-01-01T00:00:00+00:00")] == [did]


def test_disagreement_stays_held_and_a_usage_limit_records_nothing():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    A.run(con, asker_a=ask_a("fail"), asker_b=ask_b(), workers=1, apply=True, servable_only=False)
    assert con.execute("SELECT verdict FROM adjudication WHERE deal_id=?", (did,)).fetchone()[0] == "split"
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}

    def limit(prompt, schema, model):
        return None, {"error": "usage_limit: weekly", "usage_limit": True}
    con.execute("DELETE FROM adjudication")
    r = A.run(con, asker_a=limit, asker_b=ask_b(), workers=1, apply=True, servable_only=False)
    assert r["stopped"] == "usage_limit" and r["none"] == 1, r
    assert doubt.doubts(con, [did]) == {did: "still_on_page"}


def test_a_past_end_date_is_dropped_without_a_model_call():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1], valid_to="2020-01-01")
    still_on_page(con, did)

    def boom(prompt, schema, model):
        raise AssertionError("no model call for a past-dated row")
    g = A.adjudicate_row(con, did, "still_on_page", asker_a=boom, asker_b=boom)
    assert g["verdict"] == "drop" and "dates over" in g["why"], g


def test_a_job_mark_is_eligible_and_lifted_but_a_rule_class_and_the_pending_mark_are_not():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    holds.put(con, N.HOLD_KEY, did, {"class": "row_check", "why": "row check: x", "at": PAST, "by": "row-check"})
    pend = _write(con, "Happy hour $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                  items=[{"name": "drafts", "price": 5.0}])
    holds.put(con, N.HOLD_KEY, pend, {"class": "row_check_pending", "why": "new", "at": PAST, "by": "row-check"})
    pu = _write(con, "Free taco when you sign up for rewards", "sign up for rewards and get a free taco")
    con.commit()
    assert doubt.doubts(con, [pu]) == {pu: "not_a_deal"}       # the write point's rule class
    assert [t["deal_id"] for t in A.targets(con, servable_only=False)] == [did]
    A.run(con, asker_a=ask_a(), asker_b=ask_b(), workers=1, apply=True, servable_only=False)
    assert doubt.doubts(con, [did]) == {}                      # the job's mark: lifted by both readers
    assert holds.get(con, N.HOLD_KEY, did) is not None         # nothing deleted: the mark stays on file
    got = doubt.doubts(con, [pend, pu])
    assert pend in got and got[pu] == "not_a_deal", got


def test_switch_off_no_lift_and_no_run():
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    still_on_page(con, did)
    A.run(con, asker_a=ask_a(), asker_b=ask_b(), workers=1, apply=True, servable_only=False)
    assert doubt.doubts(con, [did]) == {}
    os.environ["ATLAS_ADJUDICATE"] = "0"
    try:
        assert doubt.doubts(con, [did]) == {did: "still_on_page"}
        assert A.run(con, asker_a=ask_a(), asker_b=ask_b(), workers=1, servable_only=False).get("off")
    finally:
        os.environ.pop("ATLAS_ADJUDICATE", None)


def test_verdicts_read_on_a_copy_carry_only_for_the_same_page_text_and_a_still_eligible_row():
    import shutil
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    other = _write(con, "Happy hour: $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts",
                   items=[{"name": "drafts", "price": 5.0}])
    still_on_page(con, did)
    still_on_page(con, other)
    con.execute("PRAGMA wal_checkpoint(FULL)")
    src = str(store.DB) + ".copy"
    shutil.copy(store.DB, src)
    import sqlite3
    c2 = sqlite3.connect(src)
    c2.executescript(store.ADJ_DDL)
    h = A._current_hash(con, SITE)
    for d, hh in ((did, h), (other, "0000")):
        c2.execute("INSERT INTO adjudication (deal_id, reason, verdict, why, url, page_hash, at) VALUES "
                   "(?, 'still_on_page', 'serve', 'x', ?, ?, '2026-12-11T00:00:00+00:00')", (d, SITE, hh))
    c2.commit()
    c2.close()
    r = A.import_verdicts(con, src, apply=True, now="2026-12-11T01:00:00+00:00", servable_only=False)
    assert r["carried"] == 1 and r["page_changed"] == 1, r
    assert doubt.doubts(con, [did, other]) == {other: "still_on_page"}


def test_registered_store_only_with_model_calls_and_in_the_morning_after_row_check():
    from dealfinder.atlas import jobs
    assert "adjudicate" in jobs.STORE_ONLY
    sh = (ROOT / "ops" / "atlas-morning.sh").read_text()
    i, j = sh.find("step row-check"), sh.find("step adjudicate adjudicate")
    assert 0 < i < j, (i, j)
    assert "--apply" in sh[j:sh.find("\n", j)] and "--exit-zero" in sh[j:sh.find("\n", j)]


# ------------------------------------------------------------------------------------------------ tier gates (2026-12-14)
def _tier(con, did, tier, reasons, page_checked=PAST):
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, at, page_checked, src) VALUES (?,?,?,?,?,'page')",
                (did, tier, reasons, page_checked, page_checked))
    con.commit()


def test_tier_gate_names_only_rows_the_gate_alone_keeps_out():
    assert A.tier_gate("sibling_site_terms,days_not_in_quote,several_windows") == "sibling_site_terms"
    assert A.tier_gate("other_branch_page") == "other_branch_page"
    assert A.tier_gate("other_branch_page,quote_not_on_page") is None, "another reason unserves it too"
    assert A.tier_gate("site_contradicts") is None and A.tier_gate(None) is None
    assert set(A.TIER_REASONS) <= set(A.ELIGIBLE)


def test_a_sibling_site_row_both_readers_serve_is_served_as_stated():
    from dealfinder.atlas import tiers
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    _tier(con, did, "unserved", "sibling_site_terms,days_not_in_quote")
    assert tiers.load(con, [did])[did]["tier"] == "unserved"
    tg = A.targets(con)
    assert [(t["deal_id"], t["reason"]) for t in tg] == [(did, "tier:sibling_site_terms")], tg
    r0 = A.run(con, asker_a=ask_a(), asker_b=ask_b(), workers=1, apply=False)
    assert r0["serve"] == 1 and tiers.load(con, [did])[did]["tier"] == "unserved", "a dry run writes nothing"
    A.run(con, asker_a=ask_a(), asker_b=ask_b(), workers=1, apply=True)
    t = tiers.load(con, [did])[did]
    assert t["tier"] == "stated" and "adjudicated_serve" in t["reasons"], t
    assert A.targets(con) == [], "served: nothing left to read"
    # the page read again (a later read): the gate is decided again on the new read
    _tier(con, did, "unserved", "sibling_site_terms,days_not_in_quote", page_checked="2099-01-01T00:00:00+00:00")
    assert tiers.load(con, [did])[did]["tier"] == "unserved"
    assert [t["deal_id"] for t in A.targets(con)] == [did]
    with_switch_off = os.environ.get("ATLAS_ADJUDICATE")
    os.environ["ATLAS_ADJUDICATE"] = "0"
    try:
        _tier(con, did, "unserved", "sibling_site_terms")
        assert tiers.load(con, [did])[did]["tier"] == "unserved", "switch off: no lift"
    finally:
        os.environ.pop("ATLAS_ADJUDICATE", None) if with_switch_off is None else os.environ.update(ATLAS_ADJUDICATE=with_switch_off)


def test_another_branch_page_both_readers_reject_stays_unserved():
    from dealfinder.atlas import tiers
    con = fresh_db()
    did = _write(con, "Taco Tuesday: $2 tacos", "taco tuesday $2 tacos all day long", days=[1])
    _tier(con, did, "unserved", "other_branch_page")
    res = A.run(con, asker_a=ask_a("fail"), asker_b=ask_b("other_location", ""), workers=1, apply=True)
    assert res["drop"] == 1 and res["by_reason"]["tier:other_branch_page"]["drop"] == 1, res
    assert tiers.load(con, [did])[did]["tier"] == "unserved"
    # a row another rule unserves is never a target, whatever the gate
    did2 = _write(con, "Happy hour $5 drafts", "happy hour monday - friday 4pm - 7pm $5 drafts", days=[0, 1, 2, 3, 4])
    _tier(con, did2, "unserved", "other_branch_page,quote_not_on_page")
    assert did2 not in {t["deal_id"] for t in A.targets(con, redo=True)}


def test_measure_reads_by_questions_v3():
    p = A.measure_questions("v3")
    assert "Version 3" in p["text"] and set(p["right"]) == {"ok", "ok_minor"} and "wrong_time" in p["labels"]
    assert set(A.measure_questions("v2")["right"]) == {"correct", "everyday_deal"}


# ------------------------------------------------------------------------------------------------ restore-retired (2026-12-15)
def _retire(con, did, at="2031-11-29T19:00:00+00:00"):
    con.execute("UPDATE deals SET status='expired' WHERE deal_id=?", (did,))
    con.execute("INSERT OR REPLACE INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, misses, "
                "first_miss_at, last_miss_at, reason) VALUES (?,?,?,?,?,?,2,?,?,?)",
                (did, SITE, PAST, "expired", "pageset:absent", at, "2031-11-28T13:00:00+00:00", at,
                 "absent on two page-set reads"))
    con.execute("INSERT INTO refresh_retirement (deal_id, retired_at, url, rule, reason, verdict) VALUES "
                "(?,?,?,'pageset','pageset:absent','gone')", (did, at, SITE))
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", "refresh_absent:" + at))
    con.commit()


def test_restore_retired_serves_only_what_both_readers_serve_and_undoes():
    from dealfinder.atlas import jobs, restore_retired as R
    assert "restore-retired" in jobs.STORE_ONLY
    con = fresh_db()
    did = _write(con, "$2 tacos on Tuesday", "taco tuesday $2 tacos all day long", days=[1])
    _retire(con, did)
    p = R.plan(con, "2031-11-01", asker_a=ask_a(), asker_b=ask_b(), workers=1)
    assert p["candidates"] == 1 and p["serve"] == 1, {k: v for k, v in p.items() if k != "rows"}
    p0 = R.plan(con, "2031-11-01", asker_a=ask_a("fail"), asker_b=ask_b("not_a_deal", ""), workers=1)
    assert p0["serve"] == 0 and p0["drop"] == 1
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "expired"  # dry run
    log = str(TMP / f"restore-{_n[0]}.jsonl")
    assert R.apply(con, p, log) == {"restored": 1}
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "active"
    assert doubt.doubts(con, [did]) == {}, doubt.doubts(con, [did])          # served: the verdict lifts the hold
    assert con.execute("SELECT restored_by FROM refresh_retirement WHERE deal_id=?", (did,)).fetchone()[0] == R.SOURCE
    assert R.apply(con, p, log + ".2") == {"changed_since": 1}               # a second apply moves nothing
    assert R.undo(con, log) == {"undone": 1}
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "expired"
    assert con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[:] == \
        ("expired", "pageset:absent")
    assert con.execute("SELECT restored_at FROM refresh_retirement WHERE deal_id=?", (did,)).fetchone()[0] is None
    assert not con.execute("SELECT 1 FROM adjudication WHERE deal_id=?", (did,)).fetchone()
    assert con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{did}",)).fetchone()[0].startswith("refresh_absent:")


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
