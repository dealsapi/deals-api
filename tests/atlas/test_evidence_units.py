"""Offline tests for evidence units, page-type routing, the extraction ledger and the independent checker
(atlas/evidence_units.py, extraction_ledger.py, unit_read.py, unit_check.py). No network, no model: the reader and the
checker are stubs.

    .venv/bin/python tests/atlas/test_evidence_units.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_units_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_PAGE_STORE", None)
os.environ.pop("ATLAS_EVIDENCE_UNITS", None)
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import evidence_units as E  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)
from dealfinder.atlas import extraction_ledger as L  # noqa: E402
from dealfinder.atlas import lineage, page_store as PS, store, unit_check as C, unit_read as R  # noqa: E402

URL = "https://www.gin.test/specials"
_n = [0]
TODAY = datetime(2026, 12, 8, 12, 0)

FILLER = ("our kitchen serves seasonal plates from local farms with a long list of natural wines by the glass and "
          "walk-ins are welcome at the bar, groups of eight or more please call ahead to book a table. ") * 3
FLAT = ("specials | the gin mill skip to main content home menu specials contact " + FILLER +
        "happy hour monday - friday 4pm - 7pm $5 drafts $7 margaritas $6 house wine *bar seating only " + FILLER +
        "trivia night every wednesday 8pm with prizes for the top three teams. " + FILLER +
        "taco tuesday $2 tacos all day long. " + FILLER + "join our email list and get 10% off your first order. " +
        FILLER + "442 amsterdam ave new york ny")


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', 40.78, -73.98, ?, 'https://www.gin.test/', "
                "'442 Amsterdam Ave', 'osm')", (store.cell_of(40.78, -73.98),))
    con.commit()
    return con


class On:
    def __init__(self, *names):
        self.names = names or ("ATLAS_EVIDENCE_UNITS",)

    def __enter__(self):
        for n in self.names:
            os.environ[n] = "1"

    def __exit__(self, *a):
        for n in self.names:
            os.environ.pop(n, None)


def put_page(con, text=FLAT, url=URL):
    h = lineage.put_snapshot(con, text, None, "2026-12-08T10:00:00+00:00")
    con.execute("INSERT OR REPLACE INTO page_read (url, hash, owner, read_at, first_read, job, chars) VALUES "
                "(?,?,?,?,?,?,?)", (url, h, "node/1", "2026-12-08T10:00:00+00:00", "2026-12-08T10:00:00+00:00",
                                    "refresh", len(text)))
    con.commit()
    return {"url": url, "owner": "node/1", "hash": h, "text": text}


# ------------------------------------------------------------------------------------------------ routing (pure)
def test_page_type_routes_by_path_title_and_text():
    assert E.page_type("https://x.test/menu.pdf", "anything") == "pdf"
    assert E.page_type("https://x.test/happy-hour/", "x") == "happy_hour"
    assert E.page_type("https://x.test/weekly-specials", "x") == "specials"
    assert E.page_type("https://x.test/events", "x") == "events"
    assert E.page_type("https://x.test/dinner", "x") == "menu"
    prices = " ".join(f"dish {i} ${i + 10}" for i in range(20))
    assert E.page_type("https://x.test/p", prices) == "menu"            # a price list with few offer words
    assert E.page_type("https://x.test/", "the gin mill | neighborhood bar on the upper west side") == "home"
    img = "specials | bar see our happy-hour-flyer.jpg for this week. welcome"
    assert E.page_type("https://x.test/", img) == "image"               # the offer is in a picture
    assert E.page_type("https://x.test/about-us", "our story") == "other"


# ------------------------------------------------------------------------------------------------ flat cutter (pure)
def test_flat_units_keep_their_heading_hours_and_fine_print():
    us = E.cut_flat(FLAT, URL)
    assert us and all(u["layout"] == "flat" for u in us), us
    hh = next(u for u in us if "$5 drafts" in u["text"])
    assert "happy hour monday - friday 4pm - 7pm" in hh["text"], hh
    assert any("bar seating only" in f for f in hh["footnotes"]), hh
    assert hh["breadcrumb"][0].startswith("specials | the gin mill"), hh["breadcrumb"]
    assert "specials" in hh["breadcrumb"]                                    # the URL's path words
    tt = [u for u in us if "$2 tacos" in u["text"]]
    assert tt, us
    assert FLAT[hh["start"]:hh["end"]].strip() == hh["text"]                 # offsets into the stored text


def test_flat_hours_line_above_a_block_is_carried():
    t = ("happy hour menu - the bar | monday-friday 3pm-6pm " + "about our cocktails and our bar team, made fresh. " * 4 +
         "food $5 sliders $6 fries $7 wings drinks $4 wells $5 drafts")
    us = E.cut_flat(t, "https://x.test/happy-hour")
    u = next(u for u in us if "$5 sliders" in u["text"])
    assert u["hours"] or "monday-friday 3pm-6pm" in u["text"], u


def test_a_block_repeated_on_the_page_is_one_unit_and_long_blocks_are_split():
    block = "taco tuesday $2 tacos all day at the bar. "
    t = "tacos | x " + block + "lorem ipsum dolor sit amet " * 20 + block
    assert len([u for u in E.cut_flat(t) if "$2 tacos" in u["text"]]) == 1
    long = " ".join(f"monday special {i} ${i} plates" for i in range(400))
    us = E.cut_flat(long)
    assert us and all(len(u["text"]) <= E.UNIT_MAX for u in us), max(len(u["text"]) for u in us)
    assert len(us) <= E.UNITS_PER_PAGE


def test_a_page_with_no_offer_has_no_unit():
    assert E.cut_flat("about us | we are a family restaurant since 1972. call us to book a table.") == []


# ------------------------------------------------------------------------------------------------ html cutter (pure)
HTML = ("<html><head><title>Specials | The Gin Mill</title><script>var x='$9 off';</script></head><body>"
        "<nav><a>Home</a><a>Happy hour $1 off everything</a></nav><main>"
        "<h1>The Gin Mill</h1><h2>Happy Hour</h2><p>Monday - Friday 4pm - 7pm</p>"
        "<table><caption>Drinks</caption><tr><td>Drafts</td><td>$5</td></tr><tr><td>Margaritas</td><td>$7</td></tr>"
        "</table><p>*Bar seating only</p><h2>Taco Tuesday</h2><p>$2 tacos all day</p>"
        "<h2>About</h2><p>We cook from scratch.</p></main><footer>Happy hour $3 wells (footer)</footer></body></html>")


def test_html_units_have_heading_paths_whole_tables_and_no_chrome():
    us = E.cut_html(HTML, URL)
    assert us and all(u["layout"] == "html" for u in us), us
    hh = next(u for u in us if "drafts" in u["text"])
    assert "happy hour" in hh["breadcrumb"], hh["breadcrumb"]
    assert "drafts | $5" in hh["text"] and "margaritas | $7" in hh["text"], hh["text"]   # the table kept whole
    assert "monday - friday 4pm - 7pm" in hh["text"] or hh["hours"], hh
    tt = next(u for u in us if "$2 tacos" in u["text"])
    assert "taco tuesday" in tt["breadcrumb"], tt
    joined = " ".join(u["text"] for u in us)
    assert "footer" not in joined and "$1 off everything" not in joined and "$9 off" not in joined, joined
    assert not any("we cook from scratch" in u["text"] for u in us)


# ------------------------------------------------------------------------------------------------ storage
def test_switch_off_by_default_the_page_store_cuts_nothing():
    con = fresh()
    assert not E.on()
    with On("ATLAS_PAGE_STORE"):
        assert PS.keep(con, URL, HTML, "refresh", owner="node/1")
    assert not E.has_table(con)


def test_at_read_stores_layout_units_and_never_the_raw_html():
    con = fresh()
    with On("ATLAS_PAGE_STORE", "ATLAS_EVIDENCE_UNITS"):
        assert PS.keep(con, URL, HTML, "refresh", owner="node/1")
    rows = [dict(r) for r in con.execute("SELECT * FROM evidence_unit")]
    assert rows and all(r["layout"] == "html" for r in rows), rows
    h = con.execute("SELECT hash FROM page_read").fetchone()[0]
    units = E.units_of(con, h, URL)
    assert any("drafts | $5" in (u["body"] or "") for u in units), units
    # nothing in the store holds markup: the raw page is used in memory only
    for t, cols in (("evidence_unit", ("text", "breadcrumb", "hours", "footnotes")), ("page_snapshot", ("text",))):
        for r in con.execute(f"SELECT {', '.join(cols)} FROM {t}"):
            for v in r:
                s = v if isinstance(v, str) else (__import__("zlib").decompress(v).decode() if v else "")
                assert not re.search(r"<(?:p|td|table|h2|script|nav)\b", s or "", re.I), (t, s[:200])


def test_build_is_idempotent_and_a_layout_cut_replaces_a_flat_one():
    con = fresh()
    pg = put_page(con, E._fold("happy hour mon-fri 4-7pm drafts $5 margaritas $7 *bar seating only. "
                                "taco tuesday $2 tacos all day"))
    a = E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
    assert a and E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"]) == a
    b = E.build(con, URL, pg["text"], "node/1", raw=HTML, page_hash=pg["hash"])
    assert b != a and {r[0] for r in con.execute("SELECT layout FROM evidence_unit")} == {"html"}
    assert E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"]) == b   # never back to flat
    con.execute("DELETE FROM page_read")
    con.execute("DELETE FROM page_snapshot")
    assert E.prune(con) == len(b)


def test_two_urls_with_the_same_text_keep_their_own_units():
    con = fresh()
    pg = put_page(con)
    with On():
        a = E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
        b = E.build(con, "https://gin.test/specials", pg["text"], "node/1", page_hash=pg["hash"])
    assert a and b and not set(a) & set(b)
    assert len(E.units_of(con, pg["hash"], URL)) == len(a)


def test_building_units_never_commits_the_callers_transaction():
    con = fresh()
    pg = put_page(con)
    con.execute("INSERT INTO meta VALUES ('probe', '1')")       # the caller's pending write
    with On():
        assert E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
    con.rollback()
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k='probe'").fetchone()[0] == 0


TABLES = ("evidence_unit", "extraction_ledger", "extraction_offer")


def test_nothing_served_reads_the_unit_or_ledger_tables():
    # owner rule "page copies never served": no route, MCP tool, search path or declared object names these tables
    for f in ("webapp.py", "search.py", "rank.py", "objects.py", "query.py", "intent.py"):
        src = (ROOT / "dealfinder" / "atlas" / f).read_text()
        for t in TABLES:
            assert t not in src, (f, t)
    for f in (ROOT / "dealfinder").glob("*.py"):
        src = f.read_text()
        for t in TABLES:
            assert t not in src, (f.name, t)



# ------------------------------------------------------------------------------------------------ the ledger
def _unit(uid="u1", h="h1"):
    return {"unit_id": uid, "page_hash": h, "url": URL, "owner": "node/1", "page_type": "specials", "pipeline_v": 1}


def test_per_user_offers_keep_no_offer_fields():
    con = fresh()
    L.record_offer(con, _unit(), 0, "per_user", "sign up reward", {"title": "10% off your first order",
                   "items": [{"name": "order", "price": None}], "quotes": ["get 10% off your first order"]},
                   action="written", deal_id="x")
    r = dict(con.execute("SELECT * FROM extraction_offer").fetchone())
    assert r["offer"] is None and r["deal_id"] is None and r["reason"] == "per_user", r
    assert r["quote_key"] and "first" not in r["quote_key"], r
    assert L.queue(con) == []


def test_owner_exclusions_are_final_and_follow_the_quote_across_page_versions():
    con = fresh()
    L.record_unit(con, _unit("u1"), "times_only_hh", "reader: times only", "t")
    L.record_offer(con, _unit("u1"), 0, "times_only_hh", "x", None, quotes=["happy hour 4-7pm daily"])
    L.record_unit(con, _unit("u2"), "unread", "model error", "t")
    assert L.final(con, ["u1", "u2"]) == {"u1": "times_only_hh"}
    assert L.excluded(con, ["u1", "u2"]) == {"u1"}
    # a failed read never overwrites a verdict
    L.record_unit(con, _unit("u1"), "unread", "model error", "t")
    assert L.final(con, ["u1"]) == {"u1": "times_only_hh"}
    # the same words on a new page version (another unit id): the exclusion is found
    assert L.prior_exclusion(con, "node/1", L.quote_key(["Happy hour 4-7pm daily!"]), "u9") == "times_only_hh"
    assert L.prior_exclusion(con, "node/2", L.quote_key(["happy hour 4-7pm daily"]), "u9") is None
    rep = L.report(con)
    assert rep["units_by_verdict"] == {"times_only_hh": 1, "unread": 1}, rep


# ------------------------------------------------------------------------------------------------ the checker (pure)
UNIT = {"unit_id": "u", "url": URL, "body": "happy hour monday - friday 4pm - 7pm $5 drafts $7 margaritas",
        "breadcrumb": ["specials | the gin mill"], "hours": None, "footnotes": ["bar seating only"]}
OFFER = {"label": "$5 drafts, $7 margaritas", "items": [{"name": "drafts", "price": 5}, {"name": "margaritas", "price": 7}],
         "windows": [{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "19:00"}], "gates": [], "conditions": "bar only"}


def test_checker_facts_fail_without_a_model_call():
    assert C.facts(UNIT, OFFER) == []
    bad = dict(OFFER, items=[{"name": "drafts", "price": 4}])
    assert C.facts(UNIT, bad) == ["price_not_in_unit:4"]
    late = dict(OFFER, windows=[{"days": [0], "start": "21:00", "end": None}])
    assert C.facts(UNIT, late) == ["hours_not_in_unit:21:00"]
    calls = []
    out = C.check({"name": "The Gin Mill"}, UNIT, bad, asker=lambda *a: calls.append(a) or ({}, {}))
    assert out["verdict"] == "fail" and not calls, out


def test_2026_12_20_facts_read_zero_padded_hours_dotted_minutes_m_f_and_hyphened_cents():
    # a site builder's specials widget prints every window as "04:00 pm - 09:00 pm": 1,238 hour misses on 12-20 were
    # these, the padding read as part of a longer number
    unit = dict(UNIT, body="taco tuesday $2 tacos 04:00 pm - 09:00 pm | fish fry $15.99 11:00 am - 02:00 am "
                           "lunch special $9.99 11:00 am - 02:30 pm | late 00:30")
    for hm in ("16:00", "21:00", "11:00", "02:00", "14:30", "00:30"):
        assert C._hour_in(hm, C.unit_words(unit)), hm
    for hm in ("19:00", "15:00", "22:00", "01:00", "18:00"):        # hours the text does not give still miss
        assert not C._hour_in(hm, C.unit_words(unit)), hm
    assert C._hour_in("14:30", "lunch bento 11am-2.30pm") and not C._hour_in("14:30", "lunch $2.30 pm")
    hh = dict(OFFER, windows=[{"days": [0, 1, 2, 3, 4], "start": "17:00", "end": "19:00"}],
              items=[{"name": "beer & seltzer", "price": 6}])
    assert C.facts(dict(UNIT, body="bar happy hour m-f 5-7 pm beer & seltzer $6"), hh) == []
    assert C.facts(dict(UNIT, body="bar happy hour 5-7 pm beer & seltzer $6"), hh) == ["days_not_in_unit"]
    assert C.facts(dict(UNIT, body="pm-f 5-7 pm beer & seltzer $6"), hh) == ["days_not_in_unit"]
    wings = dict(OFFER, items=[{"name": "wings", "price": 0.25}], windows=[])
    assert C.facts(dict(UNIT, body="wednesday 25-cent wings line dancing 7pm"), wings) == []
    assert C.facts(dict(UNIT, body="wednesday 35-cent wings"), wings) == ["price_not_in_unit:0.25"]


def test_checker_judge_and_no_verdict():
    ok = {"stated": True, "class": "deal", "prices_right": True, "days_right": True, "hours_right": True,
          "missing_condition": None, "foreign_condition": None, "current": True, "real": True, "note": "ok"}
    assert C.judge(ok) == ("pass", "ok")
    assert C.judge(dict(ok, **{"class": "times_only_hh"}))[0] == "fail"
    assert C.judge(dict(ok, missing_condition="dine-in only"))[0] == "pass", "a limit left out is not wrong (2026-12-22)"
    for k in ("current", "real"):
        assert C.judge(dict(ok, **{k: False}))[0] == C.judge(dict(ok, **{k: None}))[0] == "fail", k
    out = C.check({"name": "x"}, UNIT, OFFER, asker=lambda p, s, m: (None, {"error": "limit", "usage_limit": True}))
    assert out["verdict"] == "none" and out["usage_limit"], out
    out = C.check({"name": "x"}, UNIT, OFFER, asker=lambda p, s, m: (ok, {}))
    assert out["verdict"] == "pass", out
    assert "Monday, Tuesday, Wednesday, Thursday, Friday 4pm to 7pm" in C.listing(OFFER)


# ------------------------------------------------------------------------------------------------ reading a page
def _hh(quotes, items, label="$5 drafts, $7 margaritas", unit=0, kind="happy_hour", windows=None):
    return {"unit": unit, "label": label, "kind": kind, "deal_type": "happy_hour" if kind == "happy_hour" else "special",
            "items": items, "windows": windows if windows is not None else
            [{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "19:00"}],
            "valid_from": None, "valid_to": None, "gates": [], "conditions": None, "locations": [], "quotes": quotes}


def asker_for(answer_by_text):
    """A stub reader: for each unit in the batch, the offers answer_by_text gives for the first key in its body."""
    calls = []

    def ask(venue, url, ptype, units, today, hint=None):
        calls.append({"units": len(units), "hint": hint})
        offers, said = [], []
        for i, u in enumerate(units):
            got = next((v for k, v in answer_by_text.items() if k in (u.get("body") or "")), None)
            if got is None:
                said.append({"unit": i, "verdict": "not_an_offer"})
                continue
            if isinstance(got, str):
                said.append({"unit": i, "verdict": got})
                continue
            for o in got:
                offers.append(dict(o, unit=i))
            said.append({"unit": i, "verdict": "offer"})
        return {"offers": offers, "units": said}, {"cost_usd": 0.0}
    ask.calls = calls
    return ask


def passing(venue, unit, offer):
    return {"verdict": "pass", "reason": "ok", "by": "stub", "at": "now", "class": "deal"}


HH_ITEMS = [{"name": "drafts", "price": 5, "regular_price": None}, {"name": "margaritas", "price": 7, "regular_price": None}]


def test_times_only_and_per_user_get_their_verdicts_and_nothing_is_written():
    con = fresh()
    text = E._fold("happy hour | the gin mill happy hour monday - friday 4pm - 7pm at the bar, every week. "
                   + "our kitchen cooks from scratch with local produce every single day of the week. " * 3 +
                   "join our email list and get 10% off your first order today")
    pg = put_page(con, text)
    ask = asker_for({"happy hour monday": [_hh(["happy hour monday - friday 4pm - 7pm"], [], label="happy hour",
                                               kind="times_only")],
                     "10% off": [dict(_hh(["get 10% off your first order"], [{"name": "first order", "price": None}],
                                          label="10% off your first order", kind="per_user"), windows=[])]})
    with On():
        r = R.read_page(con, pg, apply=True, asker=ask, checker=passing, today_dt=TODAY)
    con.commit()
    vs = {o["verdict"] for o in r["offers"]}
    assert "times_only_hh" in vs and "per_user" in vs, r
    assert not r["written"] and con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 0
    pu = dict(con.execute("SELECT * FROM extraction_offer WHERE verdict='per_user'").fetchone())
    assert pu["offer"] is None, pu
    # a second run reads nothing again: every unit has a final verdict
    ask2 = asker_for({})
    with On():
        r2 = R.read_page(con, pg, asker=ask2, checker=passing, today_dt=TODAY)
    assert r2["skipped_final"] == r["units"] and not ask2.calls, r2


def test_a_failed_read_is_unread_and_a_usage_limit_stops():
    con = fresh()
    pg = put_page(con)

    def broken(*a, **k):
        return None, {"error": "usage limit", "usage_limit": True}
    with On():
        r = R.read_page(con, pg, asker=broken, checker=passing, today_dt=TODAY)
    assert r["error"] == "usage_limit" and r["verdicts"].get("unread"), r
    assert set(L.report(con)["units_by_verdict"]) == {"unread"}
    assert L.final(con, [x[0] for x in con.execute("SELECT unit_id FROM extraction_ledger")]) == {}


def test_a_checked_new_offer_is_written_and_an_unchecked_one_is_not():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=None, today_dt=TODAY)
    assert not r["written"] and any(o["action"] == "dry_run" for o in r["offers"]), r
    con2 = fresh()
    pg2 = put_page(con2)
    with On():
        r = R.read_page(con2, pg2, apply=True, asker=asker_for(ans), checker=passing, today_dt=TODAY)
    assert len(r["written"]) == 1, r
    did = r["written"][0]["deal_id"]
    row = dict(con2.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    assert row["status"] == "active" and row["venue_id"] == "node/1", row
    assert con2.execute("SELECT 1 FROM meta WHERE k=?", (f"unit_row:{did}",)).fetchone()
    o = dict(con2.execute("SELECT * FROM extraction_offer WHERE deal_id=?", (did,)).fetchone())
    assert o["action"] == "written" and o["check_verdict"] == "pass", o


def test_a_failed_check_gets_one_repair_then_the_queue():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    ask = asker_for(ans)
    seen = []

    def failing(venue, unit, offer):
        seen.append(offer)
        return {"verdict": "fail", "reason": "leaves out a condition: bar seating only", "by": "stub", "class": "deal"}
    with On():
        r = R.read_page(con, pg, apply=True, asker=ask, checker=failing, today_dt=TODAY)
    assert len(seen) == 2 and sum(1 for c in ask.calls if c["hint"]) == 1, (seen, ask.calls)
    assert not r["written"] and r["needs_human"] == 1, r
    q = L.queue(con)
    assert len(q) == 1 and "check_failed" in (q[0]["reason"] or ""), q


def test_no_check_verdict_writes_nothing_and_stays_unread():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), today_dt=TODAY,
                        checker=lambda v, u, o: {"verdict": "none", "reason": "timeout", "by": "stub"})
    assert not r["written"] and any(o["verdict"] == "unread" for o in r["offers"]), r


def test_a_reread_never_releases_a_held_row():
    con = fresh()
    pg = put_page(con)
    # the stored row of the happy hour, held as unpriced (the hold-unpriced rule's mark)
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, "
                "trust, status, first_seen, last_checked, last_confirmed, found_by) VALUES ('d1', 'venue', 'node/1', "
                "'Happy hour', '[]', 'happy_hour', '[0,1,2,3,4]', '16:00', '19:00', 'confirmed', 'active', "
                "'2026-03-01', '2026-03-01', '2026-03-01', 'screen:test')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('d1', ?, 'gin.test', 'venue_site', 'happy hour monday - friday 4pm - 7pm', 1, '2026-03-01')", (URL,))
    con.execute("INSERT INTO deal_tier (deal_id, tier, src, rule_v, at) VALUES ('d1', 'stated', 'page', 11, '2026-03-01')")
    from dealfinder.atlas import still_on_page as sop
    holds.put_key(con, sop.UNPRICED_KEY + "d1", json.dumps({"at": "2026-12-07"}))
    con.commit()
    held_before = L.snapshot_holds(con, ["node/1"])
    assert held_before.get("d1") == "held:no_stated_offer", held_before
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    with On():
        res = R.run(con, [pg], apply=True, asker=asker_for(ans), checker=passing)
    assert res["holds_released"] == 0, res
    # the offer is the held row: a person decides; nothing is written over it or beside it
    assert res["written"] == 0 and res["needs_human"] >= 1, res
    assert any("matches_hold" in (q["reason"] or "") for q in L.queue(con)), L.queue(con)
    assert dict(con.execute("SELECT items FROM deals WHERE deal_id='d1'").fetchone())["items"] == "[]"
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1
    assert L.snapshot_holds(con, ["node/1"]) == held_before


def test_twin_of_finds_a_held_offer_under_another_id():
    hh_row = {"title": "Happy hour 4:30-6pm, Wed-Sun", "deal_type": "happy_hour", "start_time": "16:30", "items": "[]",
              "r_quote": "happy hour 4:30-6:00 wed-sun"}
    priced = {"title": "Happy hour: $1.75 oysters", "kind": "happy_hour", "deal_type": "happy_hour",
              "windows": [{"days": None, "start": "16:30", "end": "18:00"}], "quotes": ["half shell oyster 1pcs $1.75"],
              "items": [{"name": "half shell oyster", "price": 1.75}]}
    assert L.twin_of(priced, hh_row)
    late = dict(priced, windows=[{"days": None, "start": "22:00", "end": None}])
    assert not L.twin_of(late, hh_row)                                    # another window is another offer
    bowl = {"title": "Buy one smoothie bowl, get one 50% off", "deal_type": "bogo", "items": "[]", "r_quote": None}
    assert L.twin_of({"title": "BOGO smoothie bowl 50% off", "quotes": ["buy one smoothie bowl, get one 50% off*"]},
                     dict(bowl, r_quote="buy one smoothie bowl, get one 50% off"))
    assert not L.twin_of({"title": "Taco Tuesday $2 tacos", "quotes": ["taco tuesday $2 tacos"],
                          "items": [{"name": "tacos", "price": 2}]}, bowl)


def test_the_priced_twin_of_an_unpriced_held_happy_hour_is_not_written():
    con = fresh()
    pg = put_page(con)
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, "
                "trust, status, first_seen, last_checked, last_confirmed, found_by) VALUES ('d2', 'venue', 'node/1', "
                "'Happy hour 4-7pm weekdays', '[]', 'happy_hour', NULL, '16:00', '19:00', 'confirmed', 'active', "
                "'2026-03-01', '2026-03-01', '2026-03-01', 'screen:test')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('d2', 'https://www.gin.test/hours', 'gin.test', 'venue_site', 'happy hour weekdays 4 to 7', 1, "
                "'2026-03-01')")
    from dealfinder.atlas import still_on_page as sop
    holds.put_key(con, sop.UNPRICED_KEY + "d2", json.dumps({"at": "2026-12-07"}))
    con.commit()
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    with On():
        res = R.run(con, [pg], apply=True, asker=asker_for(ans), checker=passing)
    assert res["written"] == 0 and res["holds_released"] == 0, res
    q = L.queue(con)
    assert q and q[0]["deal_id"] == "d2" and ("twin_of_hold" in q[0]["reason"] or "matches_hold" in q[0]["reason"]), q
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1

def test_review_a_reread_never_overrides_an_owner_exclusion():
    # review 2026-12-08: --reread read a times-only unit again and served the priced answer
    con = fresh()
    pg = put_page(con)
    with On():
        r1 = R.read_page(con, pg, apply=True, asker=asker_for({"$5 drafts": "times_only"}), checker=passing,
                         today_dt=TODAY)
        hh = next(u for u in E.units_of(con, pg["hash"], URL) if "$5 drafts" in (u["body"] or ""))
        assert L.final(con, [hh["unit_id"]]).get(hh["unit_id"]) in ("times_only_hh", "not_a_deal"), r1
        L.record_unit(con, hh, "times_only_hh", "pinned for the test", "t")
        ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
        r2 = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=passing, today_dt=TODAY, reread=True)
    assert not r2["written"], r2
    assert L.final(con, [hh["unit_id"]])[hh["unit_id"]] == "times_only_hh"


def test_review_an_exclusion_follows_any_shared_quote_line():
    con = fresh()
    L.record_offer(con, _unit("u1"), 0, "times_only_hh", "x", None, quotes=["happy hour 4-7pm daily"])
    later = L.quote_key(["Happy hour 4-7pm daily", "$5 drafts and $7 wine"])
    assert L.prior_exclusion(con, "node/1", later) == "times_only_hh"
    assert L.prior_exclusion(con, "node/1", L.quote_key(["$5 drafts and $7 wine"])) is None


def test_review_a_layout_recut_keeps_the_verdicts_of_a_read_page():
    con = fresh()
    pg = put_page(con)
    with On():
        flat = E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
        u = E.units_of(con, pg["hash"], URL)[0]
        L.record_unit(con, u, "times_only_hh", "x", "t")
        again = E.build(con, URL, pg["text"], "node/1", raw=HTML, page_hash=pg["hash"])
    assert again == flat


def test_review_a_dry_run_candidate_is_read_again():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    with On():
        r = R.read_page(con, pg, apply=False, asker=asker_for(ans), checker=passing, today_dt=TODAY)
        assert not r["written"]
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=passing, today_dt=TODAY)
    assert len(r["written"]) == 1, r


def test_one_offer_stated_by_two_units_is_written_once():
    con = fresh()
    pg = put_page(con)
    off = _hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)
    ans = {"$5 drafts": [off], "$2 tacos": [dict(off)]}
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=passing, today_dt=TODAY)
    assert len(r["written"]) == 1, r

def test_scan_leaves_out_owner_exclusions():
    con = fresh()
    pg = put_page(con)
    with On():
        ids = E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
    units = E.units_of(con, pg["hash"], URL)
    hh = next(u for u in units if "$5 drafts" in (u["body"] or ""))
    tt = next(u for u in units if "$2 tacos" in (u["body"] or ""))
    L.record_unit(con, hh, "times_only_hh", "reader: times only", "t")
    L.record_unit(con, tt, "not_a_deal", "reader: not an offer", "t")
    for u in units:
        if u["unit_id"] not in (hh["unit_id"], tt["unit_id"]):
            L.record_unit(con, u, "not_a_deal", "x", "t")
    asked = []

    def ask(prompt, schema, model):
        asked.append(prompt)
        return {"states_deal": True, "words": "taco tuesday $2 tacos"}, {}
    res = C.scan(con, asker=ask)
    assert ids and res["sees_offer"] >= 1, res
    assert not any("$5 drafts" in p for p in asked), asked                # the times-only verdict is final
    assert con.execute("SELECT state FROM extraction_ledger WHERE unit_id=?", (tt["unit_id"],)).fetchone()[0] == \
        "needs_human"

def test_review_recheck_never_empties_the_needs_human_queue():
    con = fresh()
    pg = put_page(con)
    with On():
        E.build(con, URL, pg["text"], "node/1", page_hash=pg["hash"])
    u = next(x for x in E.units_of(con, pg["hash"], URL) if "$5 drafts" in (x["body"] or ""))
    L.record_offer(con, u, 0, "deal", "matches_hold:held:no_stated_offer", OFFER, needs_human=True)
    before = L.queue(con)
    res = C.recheck(con, asker=lambda p, s, m: ({"stated": True, "class": "deal", "prices_right": True,
                                                  "days_right": True, "hours_right": True,
                                                  "missing_condition": None, "foreign_condition": None, "current": True, "real": True, "note": "ok"}, {}))
    assert res["checked"] == 0 and len(L.queue(con)) == len(before) == 1, res


# ------------------------------------------------------------------------------------------------ round 2 (2026-12-09)
def test_round2_the_checker_judges_the_stored_row_held_until_it_passes():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    seen = []

    def stored_check(venue, unit, listing):
        did = con.execute("SELECT deal_id FROM deals").fetchone()[0]
        seen.append({"listing": listing, "served": L.served(con, [did]),
                     "how": con.execute("SELECT how FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[0]})
        return passing(venue, unit, listing)
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=stored_check, today_dt=TODAY)
    assert len(seen) == 1 and seen[0]["listing"].get("stored"), seen
    assert seen[0]["how"] == R.STAGED_HOW and not seen[0]["served"], seen      # never served before the pass
    assert seen[0]["listing"]["title"] == con.execute("SELECT title FROM deals").fetchone()[0]
    assert len(r["written"]) == 1, r
    did = r["written"][0]["deal_id"]
    assert con.execute("SELECT how FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[0] == "pageset"
    o = dict(con.execute("SELECT * FROM extraction_offer WHERE deal_id=?", (did,)).fetchone())
    assert o["action"] == "written" and o["check_verdict"] == "pass", o


def test_round2_a_stored_row_that_fails_is_deleted_with_every_trace():
    con = fresh()
    pg = put_page(con)
    ans = {"$5 drafts": [_hh(["happy hour monday - friday 4pm - 7pm", "$5 drafts $7 margaritas"], HH_ITEMS)]}
    n = []

    def failing(venue, unit, listing):
        n.append(listing)
        return {"verdict": "fail", "reason": "leaves out a condition: bar seating only", "by": "stub", "class": "deal"}
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for(ans), checker=failing, today_dt=TODAY)
    assert len(n) == 2 and all(x.get("stored") for x in n), n                  # first write and the repaired one
    assert not r["written"] and r["needs_human"] == 1, r
    for t in ("deals", "deal_refresh", "evidence", "time_window", "tags"):
        assert con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
    assert "check_failed" in (L.queue(con)[0]["reason"] or "")


def test_round2_write_drift_catches_terms_the_write_path_lost():
    off = {"items": [{"name": "tacos", "price": 2}], "windows": [{"days": [1], "start": None, "end": None}]}
    same = {"items": [{"name": "tacos", "price": 2.0}], "windows": [{"days": [1], "start": None, "end": None}],
            "headline": {"days": [1], "start": None, "end": None}}
    assert R.write_drift(off, same) == []
    everyday = dict(same, headline={"days": list(range(7)), "start": None, "end": None})
    assert any(x.startswith("days (headline)") for x in R.write_drift(off, everyday))
    lost_win = dict(same, windows=[{"days": None, "start": None, "end": None}])
    assert any(x.startswith("days (windows)") for x in R.write_drift(off, lost_win))
    hh = dict(off, windows=[{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "19:00"}])
    no_hours = {"items": off["items"], "windows": [{"days": [0, 1, 2, 3, 4], "start": None, "end": None}],
                "headline": {"days": [0, 1, 2, 3, 4], "start": None, "end": None}}
    assert any(x.startswith("hours") for x in R.write_drift(hh, no_hours))
    assert any(x.startswith("prices lost") for x in R.write_drift(off, dict(same, items=[{"name": "tacos", "price": 3}])))


def test_round2_stored_listing_reads_the_row_not_the_offer():
    con = fresh()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, days, start_time, "
                "end_time, trust, status, first_seen, last_checked, last_confirmed, found_by) VALUES ('d9', 'venue', "
                "'node/1', 'Taco Tuesday: $2 tacos', 'Taco Tuesday: $2 tacos (dine-in only)', "
                "'[{\"name\": \"tacos\", \"price\": 2}]', 'special', NULL, NULL, NULL, 'confirmed', 'active', "
                "'2026-12-01', '2026-12-01', '2026-12-01', 'test')")
    con.commit()
    s = C.stored_listing(con, "d9")
    assert s["stored"] and s["headline"]["days"] is None, s       # NULL days: left out, not "every day" (2026-12-22)
    li = C.listing(s)
    assert "days not listed" in li and "dine-in only" in li, li
    assert any(x.startswith("days (headline)") for x in R.write_drift({"windows": [{"days": [1]}]}, s)), "a day lost at the write still shows"


def test_round2_unit_admit_weekday_specials_and_savings_only():
    unit = {"breadcrumb": [], "hours": None}
    tt = {"items": [{"name": "tacos", "price": 2}], "windows": [{"days": [1], "start": None, "end": None}],
          "quotes": ["taco tuesday $2 tacos all day long"], "valid_from": None, "valid_to": None}
    assert R.unit_admit(tt, unit, {}, "2026-12-09") == {"rewrite": False, "evidence": ["unit:weekday"]}
    burger = {"items": [{"name": "burger", "price": 14}], "windows": [{"days": None, "start": None, "end": None}],
              "quotes": ["burger $14"], "valid_from": None, "valid_to": None}
    assert R.unit_admit(burger, unit, {}, "2026-12-09") is None                 # a plain price stays a menu price
    daily = dict(burger, windows=[{"days": list(range(7)), "start": None, "end": None}], quotes=["burger $14 daily"])
    assert R.unit_admit(daily, unit, {}, "2026-12-09") is None
    unpriced = dict(tt, items=[{"name": "happy hour", "price": None}], quotes=["happy hour tuesday 4-7pm"])
    assert R.unit_admit(unpriced, unit, {}, "2026-12-09") is None                # times only: never admitted
    bogo = {"items": [{"name": "beers", "price": None}], "windows": [{"days": [1], "start": None, "end": None}],
            "quotes": ["2 for 1 tuesdays", "2 beers for the price of 1"], "valid_from": None, "valid_to": None}
    assert R.unit_admit(bogo, unit, {}, "2026-12-09")["evidence"] == ["unit:saving"]
    wrong_price = dict(tt, items=[{"name": "tacos", "price": 3}])
    assert R.unit_admit(wrong_price, unit, {}, "2026-12-09") is None             # its price is not in its words


def test_round2_wrong_pair_and_cited_context():
    bogo3 = {"label": "Buy 2 pizzas, get the 3rd pizza free", "items": [{"name": "3rd pizza", "price": 0}]}
    half = {"title": "Buy one pizza, get a second of equal or lesser value for 50% off", "items": "[]"}
    assert R.wrong_pair(bogo3, half)                                        # free vs 50%: another offer
    same = {"label": "Buy 1 pizza, get a 2nd 50% off", "items": []}
    assert R.wrong_pair(same, half) is None
    moved = {"label": "Taco Tuesday $3 tacos", "items": [{"name": "tacos", "price": 3}]}
    assert R.wrong_pair(moved, {"title": "Taco Tuesday $2.50 tacos", "items": "[]"}) is None   # a price change
    text = ("daily lunch specials thursday chicken filet sandwich breaded and fried chicken breast with swiss cheese. "
            "choice of fries or potato salad. 8.50 friday grilled buffalo chicken sandwich")
    unit = {"body": "daily lunch specials thursday chicken filet sandwich breaded and fried chicken breast"}
    off = {"quotes": ["thursday chicken filet sandwich", "potato salad. 8.50"]}
    c = R.cited_context(text, unit, off)
    assert c and "8.50" in c and "8.5" in C.unit_words(R.with_context(text, unit, off)), c
    assert R.cited_context(text, unit, {"quotes": ["thursday chicken filet sandwich"]}) is None


def test_round2_a_days_part_of_a_served_row_is_that_row_not_a_new_one():
    con = fresh()
    text = E._fold("specials | the gin mill daily lunch specials monday tater-time dirtburger and tater tots $6.00 "
                   "tuesday tater-time dirtburger and tater tots $6.00 wednesday tater-time dirtburger and tater tots "
                   "$6.00 " + FILLER)
    pg = put_page(con, text)
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, "
                "trust, status, first_seen, last_checked, last_confirmed, found_by) VALUES ('d5', 'venue', 'node/1', "
                "'$6 dirtburger with tater tots, Monday to Wednesday', '[{\"name\": \"dirtburger and tater tots\", "
                "\"price\": 6}]', 'special', '[0,1,2]', NULL, NULL, 'confirmed', 'active', '2026-12-01', "
                "'2026-12-01', '2026-12-01', 'test')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('d5', ?, 'gin.test', 'venue_site', 'monday tater-time dirtburger and tater tots $6.00', 1, "
                "'2026-12-01')", (URL,))
    con.commit()
    tue = {"unit": 0, "label": "Tater-time dirtburger and tater tots $6", "kind": "day_special",
           "deal_type": "special", "items": [{"name": "tater-time dirtburger and tater tots", "price": 6}],
           "windows": [{"days": [1], "start": None, "end": None}], "valid_from": None, "valid_to": None, "gates": [],
           "conditions": None, "locations": [], "quotes": ["tuesday tater-time dirtburger and tater tots $6.00"]}
    mon = dict(tue, windows=[{"days": [0], "start": None, "end": None}],
               quotes=["monday tater-time dirtburger and tater tots $6.00"])
    with On():
        r = R.read_page(con, pg, apply=True, asker=asker_for({"tater-time": [mon, tue]}), checker=passing,
                        today_dt=TODAY)
    assert not r["written"], r
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1
    assert {o["action"] for o in r["offers"]} == {"already_stored"}, r["offers"]


def test_round2_a_list_of_separate_deals_is_split_and_a_same_page_twin_is_one_offer():
    combos = {"label": "Pizza deals", "deal_type": "bundle", "windows": [{"days": None, "start": None, "end": None}],
              "valid_from": None, "valid_to": None, "conditions": None, "gates": [],
              "items": [{"name": "small 10\" pepperoni pizza & can of soda", "price": 10.4},
                        {"name": "two large 2-topping pizzas & 2 liter soda", "price": 28.1},
                        {"name": "large 2-topping pizza, 10 pieces wings & 2 liter soda", "price": 31.2}],
              "quotes": ["pizza deals small 10\" pepperoni pizza & can of soda $10.40",
                         "two large 2-topping pizzas & 2 liter soda $28.10",
                         "large 2-topping pizza, 10 pieces wings & 2 liter soda $31.20"]}
    parts = R.split_deals(combos)
    assert len(parts) == 3 and [p["items"][0]["price"] for p in parts] == [10.4, 28.1, 31.2], parts
    assert parts[1]["quotes"] == ["two large 2-topping pizzas & 2 liter soda $28.10"], parts[1]
    hh = dict(combos, windows=[{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "19:00"}])
    assert len(R.split_deals(hh)) == 1                                    # a timed list stays one offer
    drinks = dict(combos, items=[{"name": "drafts", "price": 5}, {"name": "wine", "price": 7},
                                 {"name": "wells", "price": 6}])
    assert len(R.split_deals(drinks)) == 1                                # single things: one offer's choices
    a = {"label": "Dinner special: chicken pot pie", "items": [{"name": "chicken pot pie", "price": 37}],
         "windows": [{"days": [6], "start": None, "end": None}]}
    b = {"label": "Dinner special Sunday: chicken pot pie $37", "items": [{"name": "chicken pot pie", "price": 37}],
         "windows": [{"days": [6], "start": "17:00", "end": "22:00"}]}
    assert R._same_offer(a, b) and R._detail(b) > R._detail(a)
    assert not R._same_offer(a, dict(b, items=[{"name": "chicken pot pie", "price": 39}]))


def test_round2_split_parts_are_not_duplicates_and_a_percent_banner_is_a_unit():
    assert E.cut_flat("pizza place - order 5% off online only home our menu " + FILLER, "https://p.test/")
    con = fresh()
    text = E._fold("pizza deals two large 2-topping pizzas & 2 liter soda $28.10 large 2-topping pizza, 10 pieces "
                   "wings & 2 liter soda $31.20 x-large 2-topping pizza, 14 pieces wings & 2 liter soda $40.55 "
                   + FILLER)
    pg = put_page(con, text)
    lumped = {"unit": 0, "label": "Pizza deals", "kind": "bundle", "deal_type": "bundle",
              "items": [{"name": "two large 2-topping pizzas & 2 liter soda", "price": 28.1},
                        {"name": "large 2-topping pizza, 10 pieces wings & 2 liter soda", "price": 31.2},
                        {"name": "x-large 2-topping pizza, 14 pieces wings & 2 liter soda", "price": 40.55}],
              "windows": [{"days": None, "start": None, "end": None}], "valid_from": None, "valid_to": None,
              "gates": [], "conditions": None, "locations": [],
              "quotes": ["pizza deals two large 2-topping pizzas & 2 liter soda $28.10 large 2-topping pizza, 10 "
                         "pieces wings & 2 liter soda $31.20 x-large 2-topping pizza, 14 pieces wings & 2 liter soda "
                         "$40.55"]}
    with On():
        r = R.read_page(con, pg, apply=False, asker=asker_for({"pizza deals": [lumped]}), checker=passing,
                        today_dt=TODAY)
    assert sum(1 for o in r["offers"] if o["action"] == "dry_run") == 3, r["offers"]


def test_round2_a_sold_out_offer_is_not_written():
    text = "pick up specials pickup only medium cheese pizza $9.99 out of stock cheese burger $12.99"
    assert R.sold_out(text, {"quotes": ["medium cheese pizza $9.99"]})
    assert not R.sold_out(text, {"quotes": ["cheese burger $12.99"]})


def test_jobs_refuse_to_write_with_the_switch_off():
    from dealfinder.atlas import jobs
    con = fresh()
    put_page(con)
    con.close()
    assert jobs.main(["evidence-units", "--apply"]) == 2
    assert jobs.main(["unit-read", "--url", URL]) == 2
    assert jobs.main(["unit-check"]) == 2


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print("ok", name)
    print(f"{n} tests passed")
