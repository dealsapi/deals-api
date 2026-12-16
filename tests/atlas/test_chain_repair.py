"""Offline tests for chain offers' stored terms and holds (dealfinder/atlas/chain_repair.py; the chain write path in
chain_offers._put / propose). No network, no model; each test on its own temporary atlas DB.

    .venv/bin/python tests/atlas/test_chain_repair.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_repair_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_CHAIN_HOLDS", None)
os.environ["ATLAS_CHAIN_TERMS"] = "1"   # the change rules ship off; these tests run them on (one test checks off)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import chain_offers as C  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)
from dealfinder.atlas import chain_repair as R  # noqa: E402
from dealfinder.atlas import store  # noqa: E402

C.seed_chains = lambda: {"examplechain": {"brand_key": "examplechain", "name": "Example Chain"}}
URL = "https://www.examplechain.test/deals"
_n = [0]

DOMINOS = ("mix & match offer details you must choose this limited time offer. prices, participation, delivery area, "
           "and charges may vary by store. 2-item minimum.")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def row(**kw):
    o = {"offer_id": "o1", "brand_key": "examplechain", "title": "Mix & match any 2 items for $6.99 each", "terms": "",
         "price": 6.99, "participating": 0, "channel": "any", "gates": "[]", "tags": "{}", "status": "active",
         "sources": json.dumps([{"url": URL, "quote": "mix & match any 2 or more for $6.99 each", "kind": "brand_site"}]),
         "windows": "[]", "checked_at": "2026-12-01T00:00:00+00:00", "first_seen": "2026-11-20T00:00:00+00:00"}
    o.update(kw)
    return o


def put(con, **kw):
    o = row(**kw)
    cols = [c for c in C._COLS if c in o]
    con.execute(f"INSERT INTO chain_offer ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [o[c] for c in cols])
    con.commit()
    return o


# ---------------------------------------------------------------- pure rules
def test_vary_reads_a_list_that_names_participation_and_not_a_site_disclaimer():
    """The blind read's top fault: Domino's pages say "prices, participation, delivery area, and charges may vary by
    store" and the row stored only "prices higher for some locations" (6 of 6 pairs terms_wrong)."""
    v = R.vary_of(row(), DOMINOS)
    assert v and v["set"] == {"participating": 1}, v
    assert R.vary_of(row(), "menu items vary by location. select your nearest store")["set"] == {"participating": 1}
    assert R.vary_of(row(), "offer valid at participating locations only")["set"] == {"participating": 1}
    for t in ("some information on this site may vary slightly by location and in stadium, event venues",
              "happy hour times vary by location", "hours may vary", "results vary. the offers below are great"):
        assert R.vary_of(row(), t) is None, t
    # prices only: a caveat, never participating
    v = R.vary_of(row(), "prices may vary by location and will be slightly higher online")
    assert v["set"] == {"caveat+": "prices_vary"}, v
    # already carried: nothing
    assert R.vary_of(row(participating=1), DOMINOS) is None
    assert R.vary_of(row(tags=json.dumps({"caveat": ["participating_locations"]})), DOMINOS) is None


def test_vary_from_the_rows_own_words_without_a_page():
    o = row(terms="Score this classic combo, limited time only. U.S. price and participation may vary.")
    assert R.vary_of(o, None)["set"] == {"participating": 1}


def test_dine_in_only_from_own_words_never_from_a_neighbouring_block():
    o = row(title="$4.99 entree with a $25+ Power Card purchase (Play & Eat combo), dine-in")
    assert R.dine_in_of(o)["set"] == {"channel": "in_store", "gate+": "dine_in"}
    assert R.dine_in_of(row(terms="Valid for dine-in only.")) is not None
    for t in ("buy one, get one free; dine-in, or takeout and delivery", "dine-in or to-go", "our dine-in menu"):
        assert R.dine_in_of(row(terms=t)) is None, t
    assert R.dine_in_of(row(terms="dine-in only", channel="online")) is None, "a row's own channel is not overridden"
    assert R.dine_in_of(row(terms="dine-in only", gates='["dine_in"]')) is None


def test_purchase_step_and_minimum_from_own_words():
    assert R.purchase_of(row(title="Free small chili with $5 qualifying purchase"))["set"] == \
        {"gate+": "min_spend", "min_spend": 5.0}
    assert R.purchase_of(row(title="Free cookie with the purchase of any sandwich"))["set"] == {"gate+": "with_purchase"}
    assert R.purchase_of(row(title="Free cookie with the purchase of any sandwich", gates='["with_purchase"]')) is None
    assert R.purchase_of(row(title="$6.99 mix and match")) is None


def test_one_restaurant_view_needs_every_cited_page():
    page = "fleming's prime steakhouse your fleming's: san diego, ca 380 k street change location social hour $10"
    o = row()
    assert R.one_view_of(o, {URL: page})["hold"] == "one_view"
    assert R.one_view_of(o, {}) is None, "no stored text: undecided"
    assert R.one_view_of(o, {URL: "social hour at participating restaurants nationwide"}) is None


def test_region_list_holds_an_excluded_state_and_a_city_list():
    o = row(regions='["IL"]', terms="Through 1/29/27 at participating locations (not Illinois); order online with code.")
    assert R.region_list_of(o, None)["hold"] == "region_list"
    o = row(regions='["AZ", "CA", "NV"]', terms="Happy hour at participating locations. only available at")
    assert R.region_list_of(o, None)["hold"] == "region_list"
    assert R.region_list_of(row(regions='["TX"]', terms="at Texas restaurants"), None) is None
    assert R.region_list_of(row(), "only available at these cities") is None, "a national offer is never held here"


def test_duplicates_keep_the_offer_confirmed_last():
    a = row(offer_id="a", title="$9.99 gameday deal: 10 boneless wings and fries on gamedays",
            checked_at="2026-12-02T00:00:00+00:00")
    b = row(offer_id="b", title="$9.99 Gameday Deal - 10 boneless wings and fries on gamedays",
            checked_at="2026-12-01T00:00:00+00:00")
    c = row(offer_id="c", title="$5 drink of the month")
    d = R.duplicates_of([a, b, c])
    assert set(d) == {"b"} and d["b"]["kept"] == "a", d


# ---------------------------------------------------------------- write path
def test_put_stores_the_limits_the_offers_own_words_state():
    con = fresh_db()
    C._put(con, row(terms="Get it now. Prices, participation, delivery area and charges may vary.",
                    title="$7 meal, dine-in only"))
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='o1'").fetchone())
    assert o["participating"] == 1 and o["channel"] == "in_store" and "dine_in" in json.loads(o["gates"]), o
    os.environ["ATLAS_CHAIN_TERMS"] = "0"
    try:
        C._put(con, row(offer_id="o2", terms="Prices and participation may vary."))
        assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='o2'").fetchone()[0] == 0
        assert [k for k in R.plan(con)["kinds"]] == list(R.KINDS), "plan's own kinds are the caller's"
    finally:
        os.environ["ATLAS_CHAIN_TERMS"] = "1"


def test_put_moves_an_excluded_state_out_of_regions():
    con = fresh_db()
    C._put(con, row(regions='["IL"]', terms="At participating locations (not Illinois)."))
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='o1'").fetchone())
    assert o["regions"] is None and json.loads(o["tags"])["not_region"] == ["IL"], o


def test_propose_folds_the_same_title_and_excludes_a_one_restaurant_page():
    con = fresh_db()
    put(con, offer_id="hh1", title="Happy hour: $3 sake, $6 rolls", status="active",
        sources=json.dumps([{"url": URL, "quote": "happy hour $3 sake"}]))
    page = "<html><body><p>Happy hour: $3 sake, $6 rolls every weekday 3-6pm.</p></body></html>"
    for _ in range(3):
        C.propose(con, "examplechain", [{"title": "Happy Hour - $3 sake, $6 rolls", "price": 3.0,
                                         "sources": [{"url": URL, "quote": "happy hour: $3 sake, $6 rolls"}]}],
                  {URL: page}, "page_reader")
    n = con.execute("SELECT COUNT(*) FROM chain_offer WHERE brand_key='examplechain'").fetchone()[0]
    assert n == 1, n
    view = ("<html><body><p>your fleming's: san diego, ca 380 k street</p><p>Social hour: $10 cocktails and bites "
            "nightly.</p></body></html>")
    r = C.propose(con, "examplechain", [{"title": "Social hour $10 cocktails and bites", "price": 10.0,
                                         "sources": [{"url": URL + "/social", "quote": "social hour: $10 cocktails"}]}],
                  {URL + "/social": view}, "page_reader")
    st = con.execute("SELECT status FROM chain_offer WHERE title LIKE 'Social hour%'").fetchone()[0]
    assert st == "excluded" and r["applied"] == 1, (st, r)


def test_propose_stores_participation_the_page_states_on_a_known_offer():
    con = fresh_db()
    put(con, offer_id="d1", title="Mix & match any 2 items for $6.99 each",
        sources=json.dumps([{"url": URL, "quote": "mix & match any 2 or more for $6.99 each"}]))
    page = f"<html><body><p>Mix & match any 2 or more for $6.99 each.</p><p>{DOMINOS}</p></body></html>"
    r = C.propose(con, "examplechain", [{"offer_id": "d1", "title": "Mix & match any 2 items for $6.99 each",
                                         "price": 6.99, "participating": 0,
                                         "sources": [{"url": URL, "quote": "mix & match any 2 or more for $6.99 each"}]}],
                  {URL: page}, "page_reader")
    assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == 1, r


# ---------------------------------------------------------------- the job and the read path
def test_holds_are_not_served_and_the_switch_serves_them_again():
    con = fresh_db()
    put(con, offer_id="h1", title="$9.99 gameday deal")
    put(con, offer_id="h2", title="$5 drink of the month")
    holds.put_key(con, R.HOLD_PREFIX + "h1", json.dumps({"kind": "duplicate"}))
    con.commit()
    assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"h2"}
    assert {d["deal_id"] for d in C.served(con, ["examplechain"], with_holds=False)} == {"h1", "h2"}
    os.environ["ATLAS_CHAIN_HOLDS"] = "0"
    try:
        assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"h1", "h2"}
    finally:
        os.environ.pop("ATLAS_CHAIN_HOLDS")


def test_plan_apply_undo_round_trip_and_a_row_changed_since_is_left_alone():
    con = fresh_db()
    put(con, offer_id="d1", title="Perfect combo $19.99", terms="Prices, participation and charges may vary.")
    put(con, offer_id="g1", title="$9.99 gameday deal: 10 boneless wings", checked_at="2026-12-02T00:00:00+00:00")
    put(con, offer_id="g2", title="$9.99 Gameday Deal: 10 boneless wings")
    put(con, offer_id="ok", title="$5 drink of the month", terms="Every day.")
    # a saved page file (--pages) speaks for a fourth offer
    put(con, offer_id="p1", title="Personal pizza $5.99", sources=json.dumps([{"url": URL + "/p", "quote": "personal $5.99", "kind": "brand_site"}]))
    pages = TMP / f"pages{_n[0]}.sqlite"
    sv = sqlite3.connect(pages)
    sv.execute("CREATE TABLE page (url TEXT PRIMARY KEY, text TEXT, at TEXT, status INTEGER)")
    sv.execute("INSERT INTO page VALUES (?,?,?,200)", (URL + "/p", f"<html><body><p>personal $5.99</p><p>{DOMINOS}</p></body></html>",
                                                        "2026-12-07T00:00:00+00:00"))
    sv.commit()
    sv.close()
    p = R.plan(con, pages=[str(pages)])
    got = {o["offer_id"]: (o.get("hold") or {}).get("kind") or [c["kind"] for c in o["changes"]] for o in p["rows"]}
    assert got == {"d1": ["vary"], "g2": "duplicate", "p1": ["vary"]}, got
    before = {r["offer_id"]: dict(r) for r in con.execute("SELECT * FROM chain_offer")}
    log = str(TMP / f"log{_n[0]}.jsonl")
    res = R.apply(con, p, log)
    assert res["rows"] == 3 and res["hold:duplicate"] == 1, res
    assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == 1
    assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"d1", "g1", "ok", "p1"}
    assert R.plan(con, pages=[str(pages)])["counts"].get("rows", 0) == 0, "a second plan finds nothing to do"
    # another writer changes p1 after the apply: undo leaves it alone
    con.execute("UPDATE chain_offer SET channel='app' WHERE offer_id='p1'")
    con.commit()
    u = R.undo(con, log)
    assert u == {"undone": 2, "changed_since": 1}, u
    after = {r["offer_id"]: dict(r) for r in con.execute("SELECT * FROM chain_offer")}
    for oid in ("d1", "g2"):
        assert {k: after[oid][k] for k in R._STATE} == {k: before[oid][k] for k in R._STATE}, oid
    assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"d1", "g1", "g2", "ok", "p1"}


def test_apply_skips_a_row_that_moved_between_plan_and_apply():
    con = fresh_db()
    put(con, offer_id="d1", title="Perfect combo $19.99", terms="Prices and participation may vary.")
    p = R.plan(con)
    con.execute("UPDATE chain_offer SET gates='[\"app\"]' WHERE offer_id='d1'")
    con.commit()
    res = R.apply(con, p, str(TMP / f"log{_n[0]}b.jsonl"))
    assert res == {"changed_since": 1}, res


def test_owner_decided_offers_are_left_alone():
    con = fresh_db()
    put(con, offer_id="d1", title="Perfect combo $19.99", terms="Prices and participation may vary.")
    C.override(con, "d1", "active", "owner keeps it")
    assert R.plan(con)["rows"] == []


# ---------------------------------------------------------------- review of #149
def test_review_false_positives_of_the_hold_rules():
    o = row()
    for t in ("join my rewards: earn points on every order, at participating", "selected items: burgers and fries, or shakes",
              "current specials: wings and beer, on tap"):
        assert R.one_view_of(o, {URL: t}) is None, t
    reg = row(regions='["CA"]')
    for t in ("offer only valid at participating locations", "only available at select restaurants"):
        assert R.region_list_of(reg, t) is None, t
    a = row(offer_id="a", title="Happy Hour", regions='["CA"]', windows=json.dumps([{"days": [0, 1, 2, 3, 4], "start_time": "15:00"}]))
    b = row(offer_id="b", title="Happy Hour!", regions='["TX"]', windows=json.dumps([{"days": [5, 6], "start_time": "20:00"}]))
    assert R.duplicates_of([a, b]) == {}
    old = row(offer_id="old", title="$5 deal", first_seen="2026-11-01T00:00:00+00:00")
    new = row(offer_id="new", title="$5 Deal", first_seen="2026-11-20T00:00:00+00:00")
    assert set(R.duplicates_of([new, old])) == {"new"}, "same check and sources: the row seen first is kept"


def test_a_duplicate_hold_lapses_when_its_kept_row_ends_and_undo_drops_a_hold_after_a_field_change():
    con = fresh_db()
    put(con, offer_id="g1", title="$9.99 gameday deal: 10 boneless wings", checked_at="2026-12-02T00:00:00+00:00")
    put(con, offer_id="g2", title="$9.99 Gameday Deal: 10 boneless wings")
    p = R.plan(con, kinds=R.HOLD_KINDS)
    log = str(TMP / f"log{_n[0]}d.jsonl")
    R.apply(con, p, log)
    assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"g1"}
    con.execute("UPDATE chain_offer SET status='ended' WHERE offer_id='g1'")
    con.commit()
    assert {d["deal_id"] for d in C.served(con, ["examplechain"])} == {"g2"}, "the offer is never dropped altogether"
    con.execute("UPDATE chain_offer SET status='active', tags='{\"x\": [1]}' WHERE offer_id IN ('g1', 'g2')")
    con.commit()
    assert R.undo(con, log) == {"undone": 1}
    assert R.held(con) == {}


def test_a_held_offer_never_stands_in_for_the_branchs_own_row():
    con = fresh_db()
    put(con, offer_id="h1", title="$9.99 gameday deal")
    assert any(o["offer_id"] == "h1" for o in C.copy_index(con)["examplechain"]["offers"])
    holds.put_key(con, R.HOLD_PREFIX + "h1", json.dumps({"kind": "one_view"}))
    con.commit()
    assert not any(o["offer_id"] == "h1" for o in C.copy_index(con).get("examplechain", {}).get("offers", []))


def test_an_excluded_state_never_widens_the_offer_even_after_regions_of():
    con = fresh_db()
    o = row(regions='["IL"]', terms="At participating locations (not Illinois).")
    o["regions"] = C.regions_of(o)          # revalidate's order: regions_of first, then _put
    C._put(con, o)
    r = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='o1'").fetchone())
    assert r["regions"] is None and json.loads(r["tags"])["not_region"] == ["IL"], r


# ---------------------------------------------------------------- switch-on preconditions (after the full read)
def test_the_full_reads_false_positives_of_vary_and_dine_in():
    for t in ("hidden promo code offers validity varies. please", "fresh seasonal fruit (selection may vary.) $4.29",
              "for one (1) classic roll for $1.25 in person only at participating bakeries. other text"):
        assert R.vary_of(row(), t) is None, t
    assert R.vary_of(row(), "menu prices may vary by location")["set"] == {"caveat+": "prices_vary"}
    assert R.vary_of(row(), "$5 off. offer valid at participating locations only.")["set"] == {"participating": 1}
    assert R.dine_in_of(row(terms="available for takeout, dine in, delivery")) is None


def test_put_logs_what_it_narrows_and_never_puts_back_a_limit_a_reviewer_lifted():
    con = fresh_db()
    put(con, offer_id="d1", title="Perfect combo $19.99", terms="Prices and participation may vary.")
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='d1'").fetchone())
    C._put(con, o)
    assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == 1
    n = con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='d1' AND proposed_by='rules'").fetchone()[0]
    assert n == 1
    C._put(con, dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='d1'").fetchone()))
    assert con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='d1'").fetchone()[0] == 1, "no change: no log"
    cid = C.log_change(con, "d1", "examplechain", "update", {"participating": 1}, {"participating": 0}, "page_reader",
                       None, "caveat removed (review)", "queued")
    assert C.decide(con, cid, "approved", "agent")
    assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == 0
    C._put(con, dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='d1'").fetchone()))
    assert con.execute("SELECT participating FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == 0, \
        "a limit the reviewer lifted is not put back"


# ---------------------------------------------------------------- review of the terms re-measure
def test_review_vary_is_linear_and_reads_sentences_right():
    page = " ".join(f"item {i} $5.{i % 100:02d} at participating locations" for i in range(3000))   # ~130k chars
    t0 = time.time()
    assert R.vary_of(row(), page) is None
    assert time.time() - t0 < 2.0, time.time() - t0
    assert R.vary_of(row(), "$5 burgers 4-6 p.m. at participating locations") is None, "a.m./p.m. is no sentence end"
    v = R.vary_of(row(), "pizza $5.99, items may vary by store. other text. prices and participation may vary.")
    assert v and v["set"] == {"participating": 1}, v
    for t in ("valid for dine-in. not valid online", "valid for dine in. excludes delivery"):
        assert R.dine_in_of(row(terms=t)) is not None, t


def test_review_lifts_follow_the_latest_decision_and_rejected_adds():
    con = fresh_db()
    put(con, offer_id="d1", title="Perfect combo $19.99", terms="Prices and participation may vary. Dine-in only.")
    def ch(b, a, v):
        cid = C.log_change(con, "d1", "examplechain", "update", b, a, "page_reader", None, "x", "queued")
        con.execute("UPDATE chain_offer_change SET verdict=?, reviewer='agent' WHERE change_id=?", (v, cid))
    ch({"participating": 1}, {"participating": 0}, "approved")
    assert R.reviewer_lifted(con, "d1") == {"vary"}
    ch({"participating": 0}, {"participating": 1}, "approved")
    assert R.reviewer_lifted(con, "d1") == set(), "put back by a later decision"
    ch({"gates": []}, {"gates": ["dine_in"]}, "rejected")
    assert R.reviewer_lifted(con, "d1") == {"dine_in"}, "a rejected add is turned down"


def test_review_the_put_log_records_only_what_the_rules_changed():
    con = fresh_db()
    put(con, offer_id="d1", title="Combo", terms="Dine in only.", gates="[]")
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='d1'").fetchone())
    C._put(con, {**o, "gates": '["app"]'})
    a = json.loads(con.execute("SELECT before, after FROM chain_offer_change WHERE offer_id='d1'").fetchone()[1])
    b = json.loads(con.execute("SELECT before FROM chain_offer_change WHERE offer_id='d1'").fetchone()[0])
    assert b["gates"] == ["app"] and a["gates"] == ["app", "dine_in"], (b, a)


if __name__ == "__main__":
    only = sys.argv[1:]
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
