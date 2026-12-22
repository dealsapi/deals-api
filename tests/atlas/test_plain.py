#!/usr/bin/env python3
"""Plain wording (atlas/plain.py; owner, 2026-12-21): the page's days and hours said as they are, what a page leaves out
said once, no blanket hedge, the machine fields unchanged; the switch; and the daily figure that checks it. Offline.

  .venv/bin/python tests/atlas/test_plain.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-plain-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_PLAIN_WORDING", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import plain as P, rank as R, refresh, search as S, store, tiers  # noqa: E402

HEDGE = re.compile(r"check before|check this branch|check the|confirmed|verified|likely|possibly|leads to check|times not",
                   re.I)
BROKEN = re.compile(r"\s[,;:.)]|\(\s|  |[,;:]\s*[,;:.)]|\.\.(?!\.)|\(\)|: *$|\bNone\b|\bon now[^;]*\bnot listed")
VENUE = {"venue_id": "node/1", "name": "The Gin Mill", "lat": 40.7845, "lon": -73.9775, "amenity": "bar"}
TUE = datetime(2026, 12, 15)


def test_every_schedule_reads_as_a_sentence_and_never_claims_what_the_page_leaves_out():
    days = [None, [1], [0, 1, 2, 3, 4], [5, 6], list(range(7))]
    hours = [(None, None), ("16:00", "19:00"), ("22:00", "02:00"), ("16:00", None), (None, "18:00"), ("11:00", "02:00")]
    basis = [[], ["hours_unstated"], ["days_unstated"], ["days_unstated", "hours_unstated"]]
    opening = [None, {"opening_hours": "Mo-Su 11:00-23:00"}, {"opening_hours": "Mo-Su 17:00-02:00"}]
    seen = set()
    for d, (a, b), bs, oh, h, late in itertools.product(days, hours, basis, opening, (1, 9, 17, 22), (0, 1)):
        deal = {"title": "$5 drafts", "days": d, "start_time": a, "end_time": b, "tags": {"basis": bs}}
        now = TUE + timedelta(hours=h, minutes=20)
        w = R.time_status(deal, oh, now + timedelta(days=late), now)
        for text in filter(None, (w["text"], (w.get("shown") or {}).get("text"))):
            assert not HEDGE.search(text) and not BROKEN.search(f"at Bar ({text}, 3 min walk)."), (deal, h, text)
            if "days_unstated" in bs and not d or ("hours_unstated" in bs and not a and not b):
                assert not P.said_on({"text": text}), (deal, h, text)
            seen.add(re.sub(r"\d+(?::\d+)?", "#", text))
    assert len(seen) > 25, len(seen)


def test_stated_text_says_the_page_and_at_most_one_doubt():
    row = {"start_time": "16:00", "end_time": "19:00"}
    say = lambda said, d=row, sched="Mon-Fri 4-7pm", days="Mon-Fri", price=False: P.stated_text(said, d, sched, days, price)  # noqa: E731
    assert say("on now until 7pm") == "on now until 7pm, Mon-Fri 4-7pm"
    assert say("on now until 11:59pm", {}, "Mon all day") == "on now, Mon all day"
    assert say("on now until 7pm; may not run on Christmas") == "on now until 7pm, Mon-Fri 4-7pm; may not run on Christmas"
    assert say("on now until 7pm; may not run on Christmas", {**row, "past_dated": 2025}) == "on now until 7pm, Mon-Fri 4-7pm"
    conflict = {**row, "tier_reasons": "several_windows,schedule_conflict"}
    assert say("on now until 7pm", conflict) == "on now until 7pm, Mon-Fri 4-7pm; the page also lists other hours"
    assert say("Mon, hours not listed", {"tier_reasons": "schedule_conflict"}, None) == "Mon, hours not listed"
    assert say("on now", {"start_time": "23:00", "end_time": "18:00"}, None, "Wed") == "Wed, hours unclear on the page"
    assert say("days and hours not listed", {}, None, "", True) == "price as listed"
    assert P.stand({"text": "Mon, hours not listed", "status": "on_now"}) == "maybe"


def test_a_stated_row_keeps_its_machine_fields_in_both_modes():
    prog = ("import sys, json; sys.path.insert(0, %r); from dealfinder.atlas import search as S\n"
            "d = {'deal_id': 'a', 'title': '$5 drafts', 'scope': 'venue', 'trust': 'confirmed', 'venue': %r, 'when': {'text': "
            "'on now until 7pm', 'status': 'on_now', 'minutes': 90, 'schedule': 'Mon-Fri 4-7pm'}, 'why': {'value': 0.6}, "
            "'score': 0.6, 'serve_tier': 'stated', 'page_checked': '2026-12-19T04:00:00+00:00', 'tier_src': 'page', "
            "'evidence': [{'url': 'https://g.example/', 'page_confirmed': 1, 'kind': 'venue_site'}]}\n"
            "print(json.dumps(S._shape(d, d['evidence'], {}, tz=None)))") % (str(ROOT), {**VENUE, "distance_m": 240})
    got = {}
    for v in ("1", "0"):
        out = subprocess.run([sys.executable, "-c", prog], env={**os.environ, "ATLAS_PLAIN_WORDING": v}, capture_output=True,
                             text=True, check=True).stdout
        got[v] = json.loads(out.strip().split("\n")[-1])
    new, old = got["1"], got["0"]
    assert new["when"]["text"].startswith("on now until 7pm") and "check before you go" in old["when"]["text"], (new, old)
    assert not HEDGE.search(json.dumps([new["when"]["text"], new["trust_label"], new.get("label")])), new
    for x in (new, old):
        x["when"].pop("text"), x.pop("trust_label", None), x.pop("label", None)
    assert new == old, "only words differ"


def test_a_row_that_is_on_leads_only_when_it_answers_the_ask_as_well():
    row = lambda i, text, status="unconfirmed", window="now", **k: {  # noqa: E731
        "id": i, "title": i, "rank_tier": 2, "when": {"text": text, "status": status, "window": window}, **k}
    wine, wings = row("wine", "from 4pm; may not run on Christmas Eve"), row("wings", "on now until 7pm")
    lead = lambda ds, raws: S._plain_lead(ds, "wine", "right now", False, None, False, 1, "fresh", raws)  # noqa: E731
    fit = {"wine": {"why": {"intent_fit": 1.0}}, "wings": {"why": {"intent_fit": 0.6}}}
    words, head, rest = lead([wine, wings, row("x", "Mon, hours not listed")], fit)
    assert (words, head["id"], [d["id"] for d in rest]) == ("Nearby: ", "wine", ["wings", "x"])
    words, head, _ = lead([wine, wings, row("x", "Mon, hours not listed")], {})       # both answer it: the one that is on
    assert (words, head["id"]) == ("", "wings")


def test_a_row_from_the_owners_own_page_is_never_another_sites_report():
    from dealfinder.atlas import chain_offers as C, own_source as O
    src = lambda kind, host: {"kind": kind, "url": f"https://{host}/x", "quote": "q", "page_confirmed": 1}  # noqa: E731
    news = src("editorial", "blog.example")
    said = re.compile(r"another site|other sites?|reported", re.I)
    offer = {"offer_id": "o1", "brand_key": "zz", "title": "BOGO sandwich", "offer_kind": "deal", "status": "uncertain",
             "confidence": "medium", "checked_at": "2026-12-19T00:00:00+00:00"}
    venue = {**VENUE, "website": "https://ginmill.example/", "distance_m": 240}
    row = {"deal_id": "v1", "scope": "venue", "title": "$5 drafts", "trust": "reported"}
    cases = [(C.as_deal({**offer, **k, "sources": json.dumps(s)}), other) for k, s, other in (
        ({}, [src("brand_site", "zz.example")], False),                                      # its own page, uncertain
        ({"status": "active", "confidence": "low"}, [src("brand_site", "zz.example")], False),   # its own page, low confidence
        ({}, [src("brand_site", "zz.example"), news], False),                                # its own page and a blog
        ({}, [src("press", "zz.example")], False), ({}, [src("email", "zz.example")], False),
        ({}, [news], True), ({"status": "active", "confidence": "low"}, [news, src("other", "b.example")], True))]
    cases += [({**row, "evidence": [src("venue_site", "ginmill.example")]}, False),
              ({**row, "evidence": [{**src("venue_site", "ginmill.example"), "page_confirmed": 0}]}, False),
              ({**row, "evidence": [news]}, True),
              ({**row, "evidence": [news, {**src("venue_site", "ginmill.example"), "page_confirmed": 0}]}, True),
              ({**row, "name_row": True, "evidence": [src("map_name", "openstreetmap.org")]}, False)]
    for d, other in cases:
        d = {**d, "venue": venue, "when": {"text": "every day, all day", "status": "on_now"}, "why": {"value": 0.6}, "score": 0.5,
             "third_party": R.third_party_only(d)}
        assert d["third_party"] is True, "the ranker's flag is unchanged: it follows trust"
        assert O.other_site(d) is other, d
        out = S._shape(d, d["evidence"], {}, tz=None)
        assert out.get("other_site") is (True if other else None) and out["trust"] in ("reported", "corroborated"), out
        words = [S._one(out, d, "America/New_York", f) for f in (True, False)] + [S._reported(d), out["trust_label"]]
        if other:
            assert any(said.search(w) for w in words[:3]), words
        else:
            assert not any(said.search(w) for w in words), words
            assert not any("lately" in w or "not seen" in w.lower() for w in words), "never a claim that its page dropped it"
    # "own site" only for a page of its own, read live, that holds the offer
    label = lambda *s: S.trust_label({"scope": "brand", "trust": "reported"}, list(s))      # noqa: E731
    page = src("brand_site", "zz.example")
    assert label(page).startswith("From the brand's own site")
    assert label(src("press", "newswire.example")).startswith("From the brand's press release")
    assert label({**page, "url": "https://web.archive.org/web/20261101000000/https://zz.example/x"}).startswith("From an archived copy")
    assert label({**page, "page_confirmed": 0}) == "See the linked source"
    js = (ROOT / "dealfinder/atlas/static/app.js").read_text()
    assert "third_party" not in js, "/app takes the words from other_site too"
    assert all("other_site" in ln for ln in js.split("\n") if "eported by" in ln)


def _graph():
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', 40.7845, -73.9775, ?, 'osm')", (store.cell_of(40.7845, -73.9775),))
    now = datetime.now(timezone.utc)
    ago = lambda h: (now - timedelta(hours=h)).isoformat(timespec="seconds")  # noqa: E731
    for did, start, status in (("a1", "16:00", "active"), ("a2", "16:00", "active"), ("a3", None, "active"),
                               ("a4", "16:00", "retired"), ("a5", "16:00", "active")):
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, deal_type, start_time, trust, status, first_seen, "
                    "last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', 'x', 'happy_hour', ?, 'confirmed', ?, "
                    "'2026-11-01', '2026-11-01', '2026-11-01')", (did, start, status))
        con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how, misses, checked_at) VALUES (?, 'u', 'present', "
                    "'quote', 0, ?)", (did, ago(3)))
        tiers.write(con, did, "stated", ["hours_not_in_quote"], {}, "u", ago(3))
    checks = {"a1": {"verdict": "pass", "at": ago(2)}, "a2": {"verdict": "fail", "at": ago(2), "had_hours": True, "times": True},
              "a3": {"verdict": "fail", "at": ago(2)},                               # no stated hours: not counted
              "a4": {"verdict": "fail", "at": ago(70), "had_hours": True, "times": True},     # retired since: still counts
              "a5": {"verdict": "fail", "at": ago(70), "had_hours": True, "times": False}}    # its price was wrong, not its hours
    for did, v in checks.items():
        con.execute("INSERT INTO meta (k, v) VALUES (?, ?)", (f"carried_check:{did}", json.dumps(v)))
    con.execute("INSERT INTO deal_change (at, old_deal_id, status, source, old_terms, new_terms) VALUES (?, 'a1', 'rewritten', "
                "'refresh', ?, ?)", (ago(3), json.dumps({"start_time": "16:00"}), json.dumps({"start_time": "15:00"})))
    con.execute("INSERT INTO outcome_log (at, deal_id, used, saved, note) VALUES (?, 'a1', 0, NULL, 'closed')", (ago(5),))
    con.commit()
    return con


def test_the_daily_figure_counts_rows_with_stated_hours_a_reread_found_wrong():
    con = _graph()
    r = P.hours_report(con)
    assert r["random_26h"] == {"checked": 2, "wrong": 1} and r["random_7d"] == {"checked": 4, "wrong": 2}, r
    assert r["reread_26h"] == {"read": 3, "changed": 1} and r["outcomes_7d"] == 1, r
    line = P.hours_line(r)
    assert "random re-check 1 of 2 wrong (50.0%) in the last 26 h, 2 of 4 wrong (50.0%) over 7 days" in line, line
    assert "HIGH" not in line, "too few rows to say so"
    assert "HIGH" in P.hours_line({**r, "random_7d": {"checked": 200, "wrong": 30}})
    s = refresh.status(con)
    assert s["plain_hours"] == r and line in refresh.status_text(s), "in the existing daily report"
    assert "unavailable" in P.hours_line({"error": "x"})


def test_which_notes_are_about_days_or_hours():
    for n in ("hours_not_in_unit:15:00", "days do not match the text", "Days differ: the page says weekdays", "Only the hours "
              "differ", "the page also lists Thursday happy hour 4-7pm"):
        assert P.times_note(n), n
    for n in ("prices do not match the text", "price_not_in_unit:7", "the row states no price, discount or freebie", "", None):
        assert not P.times_note(n), n


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {n}: {e!r}"[:900])
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
