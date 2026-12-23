#!/usr/bin/env python3
"""Page-set re-extraction (atlas/page_set.py, ATLAS_PAGE_SET; docs/DECISIONS.md "Page-set re-extraction").

A deal page whose offer text changes is read whole, as one set of offers, and the set is reconciled against the page's
stored rows: matched and equal -> confirmed; matched and different -> rewritten; stored and not in the set -> held,
then retired on a later absent read unless a stored sibling page carries its quote; new -> a new row; duplicates of
one offer collapse; owner decisions always win. Quotes must be on the page word for word; titles come from the
structured fields; per-day windows go straight to time_window. The model is never called: its answers are recorded-
shape fakes. Offline (a socket guard), invented venues, temp DBs, no date dependence.

    .venv/bin/python tests/atlas/test_page_set.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_pageset_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_PAGE_SET", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, page_set as P, refresh, site_pages, store, windows as W  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
SNIPPET_CALLS: list = []
discover._extract_rows = lambda snips, label, now, key, second_read=None: (SNIPPET_CALLS.append(snips) or [],
                                                                            {"cost_usd": 0.0})
VERDICTS: list = []
refresh.ask_verdicts = lambda *a, **k: (VERDICTS.append(a) and None, {"cost_usd": 0.0})
ANSWER: dict = {"offers": []}
ASKED: list = []


def fake_ask(venue, url, part, today, note=""):
    """The model's answer, in its recorded shape (page_set.schema)."""
    ASKED.append((url, part))
    return json.loads(json.dumps(ANSWER)), {"cost_usd": 0.01}


_real_ask = P.ask        # (review of #81) the real call, for the tests that check it refuses
P.ask = fake_ask

URL = "https://lantern.test/specials"
NOW = "2026-03-10T15:00:00+00:00"           # decisions in these tests are made at fixed times (no date dependence)
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu. Gift cards are sold at the host stand.</p><p>Our bartenders "
        "pour local beers and natural wines, and the patio opens when the weather turns warm. Ask about the tasting "
        "flights, the seasonal cocktail list and the late-night kitchen on weekends.</p>")


def offer(label, items, windows, quotes, kind="happy_hour", deal_type="happy_hour", **kw):
    return {"label": label, "kind": kind, "deal_type": deal_type,
            "items": [{"name": n, "price": p, "regular_price": None} for n, p in items],
            "windows": [{"days": d, "start": s, "end": e} for d, s, e in windows], "valid_from": kw.get("vf"),
            "valid_to": kw.get("vt"), "gates": [], "conditions": None, "locations": kw.get("locations", []),
            "quotes": quotes}


HH = offer("$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)],
           [([0, 1, 2, 3], "16:00", "18:00"), ([4], "14:00", "19:00")],
           ["happy hour", "monday - thursday 4pm - 6pm", "friday 2pm - 7pm", "$5 drafts, $7 margaritas"])
TACO = offer("Taco Tuesday $2 street tacos", [("street tacos", 2)], [([1], None, None)],
             ["taco tuesday", "$2 street tacos all day"], kind="day_special", deal_type="price_point")
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
        "<p>Friday 2pm - 7pm</p><p>$5 drafts, $7 margaritas</p><h2>Taco Tuesday</h2><p>$2 street tacos all day</p>"
        "<h2>Trivia Night</h2><p>Wednesdays at 8pm</p><h2>Menu</h2><p>Cheeseburger $14</p>" + FILL +
        "</main></body></html>")
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    for vid, lat, lon, addr in (("node/1", 40.7845, -73.9775, "442 Amsterdam Ave"),
                                ("node/2", 41.8819, -87.6278, "100 W Madison St")):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                    "VALUES (?, 'The Brass Lantern', 'brass lantern', 'bar', ?, ?, ?, 'https://lantern.test/', ?, "
                    "'osm')", (vid, lat, lon, store.cell_of(lat, lon), addr))
    con.commit()
    return con


def add_deal(con, did, title, items, days, st, en, quote, vid="node/1", url=URL, status="active"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', ?, ?, ?, 'happy_hour', ?, ?, ?, "
                "'confirmed', ?, '2026-03-01', '2026-03-01', '2026-03-01')",
                (did, vid, title, json.dumps([{"name": n, "price": p} for n, p in items]),
                 json.dumps(days) if days is not None else None, st, en, status))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'lantern.test', 'venue_site', ?, 1, '2026-03-01')", (did, url, quote))
    con.commit()


def blocks_of(html=PAGE):
    return P.page_blocks(html)


def cleaned(ans=None, html=PAGE):
    return P.clean_set(ans or {"offers": [HH, TACO]}, blocks_of(html))["offers"]


# ------------------------------------------------------------------------------------------------ the new set
def test_quotes_must_be_on_the_page_and_non_offers_are_dropped():
    bad_quote = offer("Half-price burgers", [], [([0], None, None)], ["half-price burgers every monday"],
                      kind="discount", deal_type="percent_off")
    times_only = offer("Happy hour", [], [([0, 1, 2, 3], "16:00", "18:00")], ["monday - thursday 4pm - 6pm"])
    event = offer("Trivia", [], [([2], "20:00", None)], ["wednesdays at 8pm"], kind="event_only", deal_type="special")
    menu = offer("Cheeseburger", [("cheeseburger", 14)], [], ["cheeseburger $14"], kind="regular_menu",
                 deal_type="price_point")
    got = P.clean_set({"offers": [HH, TACO, bad_quote, times_only, event, menu]}, blocks_of())
    assert [o["label"] for o in got["offers"]] == [HH["label"], TACO["label"]], got
    assert got["dropped"] == {"quote_not_found": 1, "no_terms": 1, "not_offer:event_only": 1,
                              "not_offer:regular_menu": 1}, got["dropped"]
    # punctuation-only differences are the page's own words; other words are not
    idx = P.page_index(blocks_of())
    assert P.quote_on("Monday-Thursday 4pm-6pm", idx) and P.quote_on("$5 drafts,  $7 MARGARITAS", idx)
    assert not P.quote_on("$5 drafts, $8 margaritas", idx) and not P.quote_on("tacos", idx)
    # one offer listed twice (two parts of a long page) is one offer with both quotes
    twice = P.clean_set([{"offers": [HH]}, {"offers": [dict(HH, quotes=["$5 drafts, $7 margaritas"])]}], blocks_of())
    assert len(twice["offers"]) == 1 and twice["dropped"] == {"listed_twice": 1}, twice


def test_titles_come_from_the_structured_fields():
    hh, taco = cleaned()
    assert hh["title"] == "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", hh["title"]
    assert taco["title"] == "Taco Tuesday $2 street tacos, Tue", taco["title"]
    # day and hour words in the label never reach the title: the fields say them
    o = P.clean_set({"offers": [offer("$5 drafts Mon-Fri 4-7pm", [("drafts", 5)], [([0, 1, 2, 3], "16:00", "18:00")],
                                      ["monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"])]},
                    blocks_of())["offers"][0]
    assert o["title"] == "$5 drafts, Mon-Thu 4-6pm", o["title"]
    # (review of #81) days and hours no quote (or heading above it) states are not kept: Mon-Fri 4-7pm resting on
    # "$5 drafts, $7 margaritas" alone keeps only what the page gives around it
    o = P.clean_set({"offers": [offer("$5 drafts", [("drafts", 5)], [([0, 1, 2, 3, 4], "16:00", "19:00")],
                                      ["$5 drafts, $7 margaritas"])]}, blocks_of())["offers"][0]
    assert o["windows"] != [{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "19:00"}] and o["window_notes"], o
    one_off = P.title_of({"label": "$10 wings", "windows": [{"days": None, "start": "19:00", "end": "22:00"}],
                          "valid_from": "2026-03-14", "valid_to": "2026-03-14"})
    assert one_off == "$10 wings, Sat Mar 14 7-10pm", one_off
    none = P.title_of({"label": "$3 off wine", "windows": [{"days": None, "start": None, "end": None}]})
    assert none == "$3 off wine", none
    # a window with stated hours and no days next to the same hours with days: the named one wins
    assert P.norm_windows([{"days": None, "start": "16:00", "end": "18:00"},
                           {"days": [0, 1], "start": "16:00", "end": "18:00"}]) == \
        [{"days": [0, 1], "start": "16:00", "end": "18:00"}]


def test_long_pages_go_by_sections_with_their_headings():
    lines = ["the brass lantern"]
    for d in ("monday", "tuesday", "wednesday", "thursday", "friday"):
        lines.append(f"{d} specials")
        lines += [f"{d} plate {i}: braised greens, toasted grains and a long story about the farm" for i in range(70)]
        lines.append(f"$6 {d} burgers until 9pm")
    lines.append("our story")
    lines += ["we opened our doors in a former firehouse and have kept the brass pole ever since" for _ in range(40)]
    ch = P.chunks(lines, cap=12000, max_chunks=4)
    assert not ch["too_long"] and len(ch["parts"]) >= 2, (len(ch["parts"]), ch["too_long"])
    assert ch["dropped"] >= 1                         # "our story": no offer signal at all
    assert not any("firehouse" in p for p in ch["parts"])
    # a section cut in pieces: each later piece opens with its heading, and every day's offer is sent
    for d in ("monday", "tuesday", "wednesday", "thursday", "friday"):
        holding = [p for p in ch["parts"] if f"$6 {d} burgers" in p]
        assert holding, d
        for p in holding:
            assert f"{d} specials" in p, (d, p[:200])
    # a stored row's quote keeps its section even without a price signal
    ch2 = P.chunks(lines, keep_quotes=["kept the brass pole ever since"], cap=12000, max_chunks=6)
    assert any("firehouse" in p for p in ch2["parts"])
    # too many parts: not read at all (no truncation), the page's rows left as they are
    tight = P.chunks(lines, cap=3000, max_chunks=4)
    assert tight["too_long"] and tight["parts"] == [] and tight["would_need"] > 4, tight["would_need"]
    # a short page is one part, whole
    assert P.chunks(blocks_of())["parts"] == ["\n".join(blocks_of())]


def test_read_asks_once_per_part_and_any_failed_part_decides_nothing():
    calls = []

    def asker(v, u, part, today, note=""):
        calls.append(part)
        return ({"offers": [HH]} if len(calls) == 1 else None), {"cost_usd": 0.02, "error": "boom"}
    lines = [f"line {i} $5 drafts happy hour monday - thursday 4pm - 6pm with words to pad it out" for i in range(600)]
    spent = []
    cs, meta = P.read({"name": "x"}, URL, lines, datetime(2026, 3, 10), asker=asker, spend=spent.append)
    assert cs is None and meta["calls"] == 2 and meta["error"] == "boom" and spent == [0.02, 0.02], meta
    # (2026-12-04) the page's tokens and the model ids that answered are summed into the read's meta (page-set log)
    cs, meta = P.read({"name": "x"}, URL, blocks_of(), datetime(2026, 3, 10), asker=lambda *a, **k: (
        {"offers": [HH]}, {"cost_usd": 0.03, "cache_write_tok": 4800, "out_tok": 1200, "model_ids": ["claude-sonnet-5-5"]}))
    assert meta["cache_write_tok"] == 4800 and meta["out_tok"] == 1200 and meta["model_ids"] == ["claude-sonnet-5-5"], meta
    # ... summed over the parts of a long page, the model ids merged
    n = iter(range(99))
    cs, meta = P.read({"name": "x"}, URL, lines, datetime(2026, 3, 10), asker=lambda *a, **k: (
        {"offers": [HH]}, {"out_tok": 100, "cache_write_tok": True,
                           "model_ids": ["claude-haiku-5-5" if next(n) == 0 else "claude-sonnet-5-5"]}))
    assert meta["calls"] >= 2 and meta["out_tok"] == 100 * meta["calls"] and "cache_write_tok" not in meta, meta
    assert meta["model_ids"] == ["claude-haiku-5-5", "claude-sonnet-5-5"], meta
    # no room before a part: nothing asked, nothing decided
    cs, meta = P.read({"name": "x"}, URL, blocks_of(), datetime(2026, 3, 10), room=lambda: "run limit $2.00 reached")
    assert cs is None and meta["calls"] == 0 and "run limit" in meta["error"], meta


# ------------------------------------------------------------------------------------------------ reconcile
def decide(con, offers, now=NOW, sibling_check=None, owner="node/1"):
    rows = P.page_rows(con, URL)
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    return {(d.get("deal_id") or f"offer{d.get('offer')}"): d
            for d in P.reconcile(con, URL, owner, offers, rows, now, venues, sibling_check=sibling_check)}


def test_reconcile_confirms_rewrites_collapses_and_adds():
    con = fresh()
    # the happy hour stored right (two windows) ...
    add_deal(con, "hh", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas")
    hh, taco = cleaned()
    P.write_schedule(con, "hh", hh)
    # ... a copy of it stored as "every day" from another quote line, and the taco special stored on the wrong day
    add_deal(con, "hh_copy", "Happy hour $5 drafts, $7 margaritas", [("drafts", 5), ("margaritas", 7)], None, "16:00",
             "18:00", "happy hour monday - thursday 4pm - 6pm friday 2pm - 7pm $5 drafts, $7 margaritas")
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    con.commit()
    got = decide(con, [hh, taco])
    assert got["hh"]["action"] == "confirm", got["hh"]
    # (review of #81) one to one: the "every day" copy states other terms than the offer "hh" matched, so it is an
    # absence (held, retired on a second page-set read), never collapsed or rewritten onto the offer
    assert got["hh_copy"]["action"] == "absent", got["hh_copy"]
    # an exact copy (the same terms) of the matched offer is a duplicate, retired as such
    add_deal(con, "hh_twin", "Happy hour: $5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "happy hour monday - thursday 4pm - 6pm friday 2pm - 7pm $5 drafts, $7 margaritas")
    P.write_schedule(con, "hh_twin", hh)
    con.commit()
    got = decide(con, [hh, taco])
    assert got["hh"]["action"] == "confirm", got["hh"]
    assert got["hh_twin"]["action"] == "duplicate" and got["hh_twin"]["keep"] == "hh", got["hh_twin"]
    con.execute("DELETE FROM deals WHERE deal_id='hh_twin'")
    con.commit()
    got = decide(con, [hh, taco])
    assert got["taco"]["action"] == "rewrite" and "schedule" in got["taco"]["why"], got["taco"]
    assert "title days" in got["taco"]["why"] or "Wed" in got["taco"]["why"], got["taco"]["why"]
    assert not any(d["action"] == "new" for d in got.values()), got
    # a new offer nothing matches -> a new row with a stable id
    wings = offer("50 cent wings", [("wings", 0.5)], [([2], "17:00", None)], ["trivia night"], kind="day_special",
                  deal_type="price_point")
    o3 = P.clean_set({"offers": [HH, TACO, dict(wings, quotes=["wednesdays at 8pm"])]}, blocks_of())["offers"]
    got = decide(con, o3)
    new = [d for d in got.values() if d["action"] == "new"]
    assert len(new) == 1 and new[0]["deal_id"] == P.new_id("node/1", URL, o3[2]), new


def test_absent_rows_are_held_then_retired_unless_a_stored_sibling_has_the_quote():
    con = fresh()
    add_deal(con, "gone", "$4 well drinks, Sun", [("well drinks", 4)], [6], None, None, "sunday $4 well drinks")
    add_deal(con, "moved", "$12 burger and a beer, Thu", [("burger and a beer", 12)], [3], None, None,
             "thursday $12 burger and a beer")
    hh, taco = cleaned()
    got = decide(con, [hh, taco])
    assert got["gone"]["action"] == "absent" and got["moved"]["action"] == "absent", got
    # (applied: first absence = an open miss, held from serving)
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [hh, taco], list(got.values()), raw=PAGE, page_text=None, page_hash="h1", now=NOW,
            today="2026-03-10", res=res, rows=P.page_rows(con, URL))
    con.commit()
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["gone", "moved"], NOW) == {"gone": "open_miss", "moved": "open_miss"}
    # too soon for a second read: still held, no retirement
    soon = (datetime.fromisoformat(NOW) + timedelta(hours=2)).isoformat()
    got = decide(con, [hh, taco], now=soon)
    assert got["gone"]["action"] == "absent" and got["gone"].get("again"), got["gone"]
    # a day later: retired, unless the venue's own stored page (read within 7 days) has its quote word for word
    later = (datetime.fromisoformat(NOW) + timedelta(hours=refresh.MISS_GAP_H + 1)).isoformat()
    sib_html = "<html><body><h1>The Brass Lantern events</h1><p>Thursday $12 burger and a beer</p>" + FILL + "</body></html>"
    site_pages.save(con, "https://lantern.test/events", sib_html, "watch", "node/1",
                    datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con.commit()
    check = P.sibling_checker(con, URL, "node/1", None, datetime.now(timezone.utc).date())
    got = decide(con, [hh, taco], now=later, sibling_check=check)
    assert got["gone"]["action"] == "retire", got["gone"]
    assert got["moved"]["action"] == "keep_sibling" and got["moved"]["sibling"] == "https://lantern.test/events", \
        got["moved"]
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [hh, taco], list(got.values()), raw=PAGE, page_text=None, page_hash="h2", now=later,
            today="2026-03-11", res=res, rows=P.page_rows(con, URL))
    con.commit()
    st = dict(con.execute("SELECT deal_id, status FROM deals WHERE deal_id IN ('gone','moved')").fetchall())
    assert st == {"gone": "expired", "moved": "active"}, st
    # confirmed on the sibling (refresh.keep_on_sibling: an unwatched saved page is not re-pointed to, the link stays)
    r = con.execute("SELECT verdict, how, misses FROM deal_refresh WHERE deal_id='moved'").fetchone()
    assert r[0] == "present" and str(r[1]).startswith("sibling") and r[2] == 0, tuple(r)
    r = con.execute("SELECT verdict, text_kind FROM refresh_retirement WHERE deal_id='gone'").fetchone()
    assert tuple(r) == ("gone", "page_set"), tuple(r)
    # (review of #81) a deterministic quote miss is not a page-set read: a row at its first miss is only held by the
    # first page-set read that leaves it out (the clock starts there); two page-set reads must agree before retiring
    con2 = fresh()
    add_deal(con2, "facts", "$4 well drinks, Sun", [("well drinks", 4)], [6], None, None, "sunday $4 well drinks")
    site_pages.save(con2, "https://lantern.test/events",
                    "<html><body><h1>The Brass Lantern</h1><p>well drinks are $4 every sunday</p>" + FILL +
                    "</body></html>", "watch", "node/1", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con2.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, verdict, misses, first_miss_at, last_miss_at) "
                 "VALUES ('facts', ?, 'absent', 1, ?, ?)", (URL, NOW, NOW))
    con2.execute("UPDATE deal_refresh SET misses=1, first_miss_at=?, last_miss_at=?, verdict='absent' WHERE deal_id='facts'",
                 (NOW, NOW))
    con2.commit()
    check = P.sibling_checker(con2, URL, "node/1", None, datetime.now(timezone.utc).date())
    terms = P.sibling_terms_checker(con2, URL, "node/1", None)
    got = decide(con2, [hh, taco], now=later, sibling_check=check)
    assert got["facts"]["action"] == "absent" and not got["facts"].get("again"), got["facts"]
    # ... after a page-set absence a day earlier: a facts-only match on the sibling (other words, same price and day)
    # keeps nothing word for word; it holds the row (not served, not retired) instead of retiring it
    con2.execute("UPDATE deal_refresh SET how=? WHERE deal_id='facts'", (P.ABSENT_HOW,))
    con2.commit()
    got = decide(con2, [hh, taco], now=later, sibling_check=check)
    assert got["facts"]["action"] == "retire", got["facts"]         # (no sibling-terms check given)
    rows = P.page_rows(con2, URL)
    venues = {r[0]: dict(r) for r in con2.execute("SELECT * FROM venues")}
    got = {d["deal_id"]: d for d in P.reconcile(con2, URL, "node/1", [hh, taco], rows, later, venues,
                                                  sibling_check=check, sibling_terms=terms) if d.get("deal_id")}
    assert got["facts"]["action"] == "hold_sibling" and got["facts"]["sibling"] == "https://lantern.test/events", \
        got["facts"]
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con2, URL, "node/1", [hh, taco], list(got.values()), raw=PAGE, page_text=None, page_hash="h3", now=later,
            today="2026-03-11", res=res, rows=rows)
    con2.commit()
    assert con2.execute("SELECT status FROM deals WHERE deal_id='facts'").fetchone()[0] == "active"
    assert doubt.doubts(con2, ["facts"], later) == {"facts": "open_miss"}
    # the sibling page no longer states the terms: the next page-set read retires it
    con2.execute("DELETE FROM site_page")
    con2.commit()
    rows = P.page_rows(con2, URL)
    got = {d["deal_id"]: d for d in P.reconcile(con2, URL, "node/1", [hh, taco], rows,
                                                  (datetime.fromisoformat(later) + timedelta(days=2)).isoformat(),
                                                  venues, sibling_check=check, sibling_terms=terms) if d.get("deal_id")}
    assert got["facts"]["action"] == "retire", got["facts"]


def test_owner_decisions_always_win_and_held_offers_never_return_under_a_new_id():
    from dealfinder.atlas import overrides
    con = fresh()
    add_deal(con, "unserved", "$2 tacos, Wed", [("street tacos", 2)], [2], None, None, "$2 street tacos all day")
    add_deal(con, "rejected", "$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)], None, None, None,
             "$5 drafts, $7 margaritas")
    add_deal(con, "kept_off", "$9 nachos, Sun", [("nachos", 9)], [6], None, None, "sunday $9 nachos")
    overrides.decide(con, "unserved", "unserved", "owner: wrong day")
    overrides.decide(con, "rejected", "rejected", "owner: not an offer")
    overrides.decide(con, "kept_off", "unserved", "owner: check later")
    con.execute("UPDATE deal_refresh SET misses=1, first_miss_at=?, last_miss_at=? WHERE deal_id='kept_off'", (NOW, NOW))
    con.commit()
    hh, taco = cleaned()
    later = (datetime.fromisoformat(NOW) + timedelta(days=2)).isoformat()
    got = decide(con, [hh, taco], now=later)
    assert got["unserved"]["action"] == "owner_kept" and got["unserved"]["diff"], got["unserved"]     # not rewritten
    assert got["rejected"]["action"] == "owner_kept", got["rejected"]
    assert got["kept_off"]["action"] == "owner_kept", got["kept_off"]                                 # not retired
    assert not any(d["action"] == "new" for d in got.values()), got                                    # no new ids
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [hh, taco], list(got.values()), raw=PAGE, page_text=None, page_hash="h", now=later,
            today="2026-03-12", res=res, rows=P.page_rows(con, URL))
    con.commit()
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st == {"unserved": "active", "rejected": "rejected", "kept_off": "active"}, st
    t = con.execute("SELECT title FROM deals WHERE deal_id='unserved'").fetchone()[0]
    assert t == "$2 tacos, Wed", t


def test_rows_of_other_venue_records_follow_the_offers_meant_for_them():
    con = fresh()
    add_deal(con, "ny", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas", vid="node/1")
    add_deal(con, "chi", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas", vid="node/2")
    hh, taco = cleaned()
    hh_ny = dict(hh, locations=["Amsterdam Ave"])
    got = decide(con, [hh_ny, taco])
    assert got["ny"]["action"] in ("confirm", "rewrite"), got["ny"]
    # the Chicago record's row: the page's happy hour is limited to the other location, so it is absent for it
    assert got["chi"]["action"] == "absent", got["chi"]
    # a new offer is the page owner's only
    assert [d["venue_id"] for d in got.values() if d["action"] == "new"] == ["node/1"], got


def test_moved_offers_other_days_titles_and_times_only_rows():
    page = ("<html><body><main><h1>The Brass Lantern</h1><h2>Weekly</h2><p>every wednesday 1/2 off growler fills</p>"
            "<h2>Happy Hour</h2><p>2pm - 5pm half off all drinks</p><p>monday only</p>" + FILL + "</main></body></html>")
    growler = offer("half off growler fills", [("growler fills", None)], [([2], None, None)],
                    ["every wednesday 1/2 off growler fills"], kind="discount", deal_type="percent_off")
    hh_mon = offer("half off all drinks", [("all drinks", None)], [([0], "14:00", "17:00")],
                   ["2pm - 5pm half off all drinks", "monday only"])
    offers = P.clean_set({"offers": [growler, hh_mon]}, P.page_blocks(page))["offers"]
    assert len(offers) == 2, offers
    con = fresh()
    # an offer that moved to another day matches by its items and terms, and is rewritten (not dropped and re-added)
    add_deal(con, "tue", "50% off 32oz or 64oz growler fills every Tuesday", [("32oz growler fill", None)], [1], None,
             None, "every tuesday receive 50% off your growler fills")
    # the Monday happy hour, and a Friday row sharing its quote: not a duplicate of the Monday offer (other day)
    add_deal(con, "mon", "Half off all drinks, Mon 2-5pm", [("all drinks", None)], [0], "14:00", "17:00",
             "2pm - 5pm half off all drinks")
    add_deal(con, "fri", "Friday happy hour 2-5pm: half off all drinks", [("all drinks", None)], [4], "14:00", "17:00",
             "2pm - 5pm half off all drinks")
    # a times-only row: absent twice, and its words on a stored sibling page do not keep it (it states no term)
    add_deal(con, "bare", "Happy hour 4-6pm", [], None, "16:00", "18:00", "happy hour 4-6pm")
    site_pages.save(con, "https://lantern.test/about", "<html><body><h1>The Brass Lantern</h1><p>happy hour 4-6pm</p>" +
                    FILL + "</body></html>", "watch", "node/1", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, verdict, how, misses, first_miss_at, last_miss_at) "
                "VALUES ('bare', ?, 'absent', ?, 1, ?, ?)", (URL, P.ABSENT_HOW, NOW, NOW))   # page-set absent once
    con.commit()
    later = (datetime.fromisoformat(NOW) + timedelta(days=1)).isoformat()
    check = P.sibling_checker(con, URL, "node/1", None, datetime.now(timezone.utc).date())
    got = decide(con, offers, now=later, sibling_check=check)
    assert got["tue"]["action"] == "rewrite" and got["tue"]["match"][1] == "terms", got["tue"]
    assert got["mon"]["action"] == "confirm", got["mon"]
    assert got["fri"]["action"] == "absent", got["fri"]           # held, then judged on its own (sibling or retire)
    assert got["bare"]["action"] == "retire", got["bare"]
    # a stored title naming other things than the offer it is matched to is rewritten (its title regenerated)
    con2 = fresh()
    add_deal(con2, "odd", "Lunch appetizers with purchase of an entree", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas")
    hh, _taco = cleaned()
    got = decide(con2, [hh])
    assert got["odd"]["action"] == "rewrite" and "title names other things" in got["odd"]["why"], got["odd"]


# ------------------------------------------------------------------------------------------------ writing
def test_apply_writes_one_row_with_per_day_windows_into_time_window():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    hh, taco = cleaned()
    got = decide(con, [hh, taco])
    res = {"deals": {"confirmed": {}, "expired": 0}}
    out = P.apply(con, URL, "node/1", [hh, taco], list(got.values()), raw=PAGE, page_text=None, page_hash="h",
                  now=NOW, today="2026-03-10", res=res, rows=P.page_rows(con, URL))
    con.commit()
    assert out["counts"].get("rewritten") == 1 and out["counts"].get("new_stored") == 1, out
    t = dict(con.execute("SELECT title, days, start_time, end_time FROM deals WHERE deal_id='taco'").fetchone())
    assert t["title"] == "Taco Tuesday $2 street tacos, Tue" and json.loads(t["days"]) == [1], t
    new_id = P.new_id("node/1", URL, hh)
    row = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (new_id,)).fetchone())
    assert row["title"] == hh["title"] and json.loads(row["days"]) == [0, 1, 2, 3, 4], row["days"]
    ws = W.load(con, [new_id])[new_id]
    assert [(w["days"], w["start_time"], w["end_time"]) for w in ws] == [([0, 1, 2, 3], "16:00", "18:00"),
                                                                       ([4], "14:00", "19:00")], ws
    assert ws[0]["source_text"].startswith("page_set:") and ws[0]["sig"] == W.row_sig(W._with_tags(con, [row])[0])
    # the windows are kept by every later derivation while the row is unchanged ...
    W.write_windows(con, new_id)
    W.backfill(con)
    assert len(W.load(con, [new_id])[new_id]) == 2
    # ... and search reads them (attach: the signature matches)
    d = dict(row)
    W.attach([d], W.load(con, [new_id]))
    assert len(d.get("windows") or []) == 2
    # a write by any other path changes the row: its windows are derived again from the packed fields
    con.execute("UPDATE deals SET title='Happy hour $5 drafts' WHERE deal_id=?", (new_id,))
    W.write_windows(con, new_id)
    assert len(W.load(con, [new_id])[new_id]) == 1
    # the deal_refresh state of a rewritten row: confirmed by the page set
    r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='taco'").fetchone()
    assert tuple(r) == ("present", "pageset:rewritten"), tuple(r)


def test_a_rewrite_ingest_refuses_is_held_not_served_with_old_terms():
    con = fresh()
    add_deal(con, "hh", "$5 drafts, Mon-Fri 4-6pm", [("drafts", 5)], [0, 1, 2, 3, 4], "16:00", "18:00",
             "$5 drafts, $7 margaritas")
    hh, _taco = cleaned()
    got = decide(con, [hh])
    assert got["hh"]["action"] == "rewrite", got["hh"]
    real = discover.ingest
    discover.ingest = lambda *a, **k: {"deal_ids": [], "dropped": {"no_basis": 1}}
    try:
        res = {"deals": {"confirmed": {}, "expired": 0}}
        out = P.apply(con, URL, "node/1", [hh], [got["hh"]], raw=PAGE, page_text=None, page_hash="h", now=NOW,
                      today="2026-03-10", res=res, rows=P.page_rows(con, URL))
    finally:
        discover.ingest = real
    con.commit()
    assert out["counts"] == {"rewrite_not_stored": 1}, out
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["hh"], NOW) == {"hh": "verdict_unapplied"}


# ------------------------------------------------------------------------------------------------ the morning refresh
class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def run(site, **kw):
    real = lf.client

    def client(limits=None, **k):
        k.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **k)
    lf.client = client
    try:
        return refresh.run(due_only=False, **kw)
    finally:
        lf.client = real


def age(con, hours):
    then = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con.execute("UPDATE deal_refresh SET first_miss_at=?, last_miss_at=? WHERE misses >= 1", (then, then))
    con.commit()


def test_refresh_reads_a_changed_page_as_one_set_and_a_footer_change_makes_no_call():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    add_deal(con, "old", "$3 well drinks, Sun", [("well drinks", 3)], [6], None, None, "sunday $3 well drinks")
    # the page before: no happy hour yet, and a Sunday drinks line
    first = PAGE.replace("<h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p><p>Friday 2pm - 7pm</p>"
                         "<p>$5 drafts, $7 margaritas</p>", "").replace("<h2>Trivia", "<p>Sunday $3 well drinks</p><h2>Trivia")
    assert first != PAGE and "$5 drafts" not in first
    site = Site({"/specials": first})
    ASKED.clear()
    run(site)                                   # the first read: a baseline, nothing changed, no call
    assert ASKED == [], ASKED
    # a footer / date stamp change: no offer text touched, no call
    site.pages["/specials"] = first.replace("</main>", "<footer>Updated March 9 · (c) 2026</footer></main>")
    run(site)
    assert ASKED == [], ASKED
    # the offer text changes: the whole page, one call; the set rewrites the taco day, adds the happy hour and holds
    # the Sunday drinks the page dropped
    site.pages["/specials"] = PAGE
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    SNIPPET_CALLS.clear()
    VERDICTS.clear()
    out = run(site)
    assert len(ASKED) == 1 and "monday - thursday 4pm - 6pm" in ASKED[0][1] and "cheeseburger $14" in ASKED[0][1], ASKED
    assert SNIPPET_CALLS == [] and VERDICTS == [], (SNIPPET_CALLS, VERDICTS)
    assert out["page_set"]["queued"] == {"offer_text_changed": 1} and out["page_set"]["decided"] == 1, out["page_set"]
    assert out["calls"] >= 1 and out["cost_usd"] >= 0.01, (out["calls"], out["cost_usd"])
    t = con.execute("SELECT title, days FROM deals WHERE deal_id='taco'").fetchone()
    assert t[0] == "Taco Tuesday $2 street tacos, Tue" and json.loads(t[1]) == [1], tuple(t)
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status='active' AND title LIKE '$5 drafts%'").fetchone()[0] == 1
    r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='old'").fetchone()
    assert tuple(r) == ("absent", P.ABSENT_HOW), tuple(r)
    # the next morning, same page: the held row is not confirmed by the quote matcher; once the gap has passed the
    # page is read again as a set (the second read), and the row is retired
    ASKED.clear()
    run(site)
    assert ASKED == [], "too soon for the second read"
    age(con, refresh.MISS_GAP_H + 1)
    out = run(site)
    assert len(ASKED) == 1 and out["page_set"]["queued"] == {"second_read": 1}, out.get("page_set")
    assert con.execute("SELECT status FROM deals WHERE deal_id='old'").fetchone()[0] == "expired"
    assert con.execute("SELECT status FROM deals WHERE deal_id='taco'").fetchone()[0] == "active"


def test_no_room_decides_nothing_and_the_page_is_sent_again():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    site = Site({"/specials": PAGE.replace("$5 drafts", "$4 drafts")})
    run(site)
    site.pages["/specials"] = PAGE
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    ASKED.clear()
    out = run(site, usd=0.0)
    assert ASKED == [] and "run limit" in str(out.get("extract_skipped")), out.get("extract_skipped")
    assert con.execute("SELECT days FROM deals WHERE deal_id='taco'").fetchone()[0] == "[2]"
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1
    out = run(site)                              # the next run, with room: sent (needs_extract), decided
    assert len(ASKED) == 1 and out["page_set"]["queued"] == {"needs_extract": 1}, out.get("page_set")
    assert con.execute("SELECT days FROM deals WHERE deal_id='taco'").fetchone()[0] == "[1]"


def test_switch_off_is_the_old_path():
    os.environ["ATLAS_PAGE_SET"] = "0"
    try:
        con = fresh()
        add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
                 "$2 street tacos all day")
        site = Site({"/specials": PAGE.replace("$5 drafts", "$4 drafts")})
        run(site)
        site.pages["/specials"] = PAGE
        ASKED.clear()
        SNIPPET_CALLS.clear()
        out = run(site)
        assert ASKED == [] and len(SNIPPET_CALLS) == 1 and "page_set" not in out, (ASKED, len(SNIPPET_CALLS))
    finally:
        os.environ.pop("ATLAS_PAGE_SET", None)


def test_jobs_page_set_dry_run_writes_nothing_and_reaches_no_network():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    page = TMP / "page.html"
    page.write_text(PAGE)
    ans = TMP / "answer.json"
    ans.write_text(json.dumps({"offers": [HH, TACO]}))
    before = [tuple(r) for r in con.execute("SELECT deal_id, title, days, status FROM deals")]
    n_change = con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0]
    from dealfinder.atlas import jobs
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert jobs.main(["page-set", "--url", URL, "--file", str(page), "--answer", str(ans), "--now", NOW,
                          "--dry-run"]) == 0
    out = json.loads(buf.getvalue())
    acts = {d.get("deal_id") or d.get("offer_title"): d["action"] for d in out["decisions"]}
    assert acts.get("taco") == "rewrite" and "new" in acts.values(), acts
    assert [r["deal_id"] for r in out["old_rows"]] == ["taco"] and len(out["new_set"]) == 2, out
    assert [tuple(r) for r in con.execute("SELECT deal_id, title, days, status FROM deals")] == before
    assert con.execute("SELECT COUNT(*) FROM deal_change").fetchone()[0] == n_change
    assert jobs.store_only_job(jobs.argparse.Namespace(cmd="page-set", ask=False)) == "page-set"
    assert jobs.store_only_job(jobs.argparse.Namespace(cmd="page-set", ask=True)) == "page-set --ask"
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            jobs.main(["page-set", "--url", URL, "--answer", str(ans)])
        raise AssertionError("page-set without --dry-run must refuse")
    except SystemExit as ex:
        assert ex.code == 2


# ------------------------------------------------------------------------------------------------ review of #81
LF_PAGE = ("<html><body><main><h1>Las Lanternas</h1><h2>Happy hour everyday!</h2><p>3pm to 5pm - drinks: lime marg $8, "
           "paloma $8</p><p>queso fundido chorizo $10</p><p>guacamole $10</p><p>chorizo taco $5</p>" + FILL +
           "</main></body></html>")
LF_HH = offer("Happy hour: $8 margs and palomas, $5-$10 food", [("lime marg", 8), ("paloma", 8),
                                                               ("queso fundido chorizo", 10), ("guacamole", 10),
                                                               ("chorizo taco", 5)],
              [([0, 1, 2, 3, 4, 5, 6], "15:00", "17:00")],
              ["happy hour everyday!", "3pm to 5pm - drinks: lime marg $8, paloma $8", "queso fundido chorizo $10",
               "guacamole $10", "chorizo taco $5"])


def test_review_a_day_special_is_never_rewritten_into_a_larger_offer_and_matching_is_one_to_one():
    """Las Fuentes: a Thursday "$10 queso fundido" special (stated on the food menu page) beside a daily happy hour that
    also lists the queso at $10. The happy hour must not swallow the Thursday row (no rewrite); the row is an absence."""
    con = fresh()
    add_deal(con, "thu", "$10 chorizo queso fundido with tortillas on Thursdays", [("chorizo queso fundido", 10)], [3],
             None, None, "$10 chorizo queso fundido(includes tortillas)")
    add_deal(con, "guac", "$10 guacamole on Thursdays", [("guacamole", 10)], [3], None, None,
             "$10 guacamole( onion cilantro and tomato)- $20 beer buckets")
    offers = P.clean_set({"offers": [LF_HH]}, P.page_blocks(LF_PAGE))["offers"]
    assert len(offers) == 1 and offers[0]["windows"] == [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "15:00",
                                                          "end": "17:00"}], offers
    rows = P.page_rows(con, URL)
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    ds = P.reconcile(con, URL, "node/1", offers, rows, NOW, venues)
    got = {d["deal_id"]: d for d in ds if d["action"] != "new"}
    assert got["thu"]["action"] == "absent" and got["guac"]["action"] == "absent", got
    assert [d["action"] for d in ds if d.get("offer") == 0] == ["new"], ds    # the happy hour itself is a new row
    # one to one: two stored rows of one offer, the second with other terms, are never both matched to it
    con2 = fresh()
    add_deal(con2, "a", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas")
    add_deal(con2, "b", "$5 drafts and $7 margaritas daily", [("drafts", 5), ("margaritas", 7)], None, None, None,
             "$5 drafts, $7 margaritas")
    hh, taco = cleaned()
    P.write_schedule(con2, "a", hh)
    con2.commit()
    got = decide(con2, [hh, taco])
    acts = sorted([got["a"]["action"], got["b"]["action"]])
    assert acts == ["absent", "confirm"], got
    g, how, dup = P.match([hh, taco], P.page_rows(con2, URL),
                          {r["deal_id"]: P.row_windows(con2, r) for r in P.page_rows(con2, URL)})
    assert len(set(g.values())) == len(g), g                 # no offer matched twice


def test_review_absence_needs_two_page_set_reads_and_bad_answers_decide_nothing():
    con = fresh()
    for i in range(3):
        add_deal(con, f"r{i}", f"$5 drafts and $7 margaritas copy {i}", [("drafts", 5), ("margaritas", 7)],
                 [0, 1, 2, 3], "16:00", "18:00", "$5 drafts, $7 margaritas")
    # a deterministic first miss is not a page-set read: the first page-set absence holds (clock starts there)
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, misses, first_miss_at, last_miss_at) VALUES "
                "('r0', ?, 'absent', 1, ?, ?)", (URL, NOW, NOW))
    con.commit()
    later = (datetime.fromisoformat(NOW) + timedelta(hours=refresh.MISS_GAP_H + 1)).isoformat()
    blocks = P.page_blocks(PAGE)
    # an empty set while three stored offers' quotes are still on the page: held, no retirement clock
    rows = P.page_rows(con, URL)
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    ds = P.reconcile(con, URL, "node/1", [], rows, later, venues, page_idx=P.page_index(blocks))
    assert {d["deal_id"]: d["action"] for d in ds} == {"r0": "held_empty", "r1": "held_empty", "r2": "held_empty"}, ds
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", [], ds, raw=PAGE, page_text=None, page_hash="h", now=later, today="2026-03-11",
            res=res, rows=rows)
    con.commit()
    r = con.execute("SELECT verdict, how, misses, last_miss_at FROM deal_refresh WHERE deal_id='r0'").fetchone()
    assert tuple(r) == ("absent", P.HELD_EMPTY_HOW, 1, NOW), tuple(r)          # held; clock not moved
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["r1"], later) == {"r1": "open_miss"}
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0] == 3
    # asked once more (a day later) and empty again: an ordinary first page-set absence from here (the clock starts)
    later2 = (datetime.fromisoformat(later) + timedelta(hours=refresh.MISS_GAP_H + 1)).isoformat()
    ds2 = P.reconcile(con, URL, "node/1", [], P.page_rows(con, URL), later2, venues, page_idx=P.page_index(blocks))
    assert {d["action"] for d in ds2} == {"absent"} and not any(d.get("again") for d in ds2), ds2
    # the same empty set on a page that lost the offer words: an ordinary first absence for each
    page2 = PAGE.replace("<p>$5 drafts, $7 margaritas</p>", "")
    ds = P.reconcile(con, URL, "node/1", [], P.page_rows(con, URL), later, venues,
                     page_idx=P.page_index(P.page_blocks(page2)))
    assert {d["action"] for d in ds} == {"absent"}, ds
    # a malformed answer (offers whose quotes are not on the page), a failed call, too long: nothing decided
    hh_bad = dict(HH, quotes=["five dollar drafts all week long"])
    cs, meta = P.read({"name": "x"}, URL, blocks, datetime(2026, 3, 10),
                      asker=lambda *a, **k: ({"offers": [hh_bad, dict(TACO, quotes=["tacos for two bucks"])]},
                                             {"cost_usd": 0.0}))
    assert cs is None and "malformed" in meta["error"], meta
    cs, meta = P.read({"name": "x"}, URL, blocks, datetime(2026, 3, 10),
                      asker=lambda *a, **k: (None, {"error": "LLMError: refusal"}))
    assert cs is None and "refusal" in meta["error"], meta
    big = ["the brass lantern"] + [f"plate {i} braised greens and toasted grains with a long story $1{i % 10}"
                                   for i in range(4000)]
    # (2026-11-27, "Pacing limits removed") no part limit by default: the long page is read in parts ...
    cs, meta = P.read({"name": "x"}, URL, big, datetime(2026, 3, 10), asker=lambda *a, **k: ({"offers": []}, {}))
    assert cs is not None and not meta["too_long"] and meta["calls"] == meta["parts"] > 4, meta
    # ... and an operator's hand-set limit (ATLAS_PAGE_SET_MAX_PARTS) still refuses it, deciding nothing
    saved = P.MAX_CHUNKS
    P.MAX_CHUNKS = 4
    try:
        cs, meta = P.read({"name": "x"}, URL, big, datetime(2026, 3, 10), asker=lambda *a, **k: ({"offers": []}, {}))
    finally:
        P.MAX_CHUNKS = saved
    assert cs is None and meta["too_long"], meta


def test_review_read_page_failure_changes_no_row_and_metered_api_is_refused():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    before = [tuple(r) for r in con.execute("SELECT * FROM deals")]
    real = P.ask
    try:
        P.ask = _real_ask
        os.environ["DEALFINDER_LLM"] = "api"
        out = P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime(2026, 3, 10), now=NOW,
                          page_hash="h", res={"deals": {"confirmed": {}, "expired": 0}})
        assert "subscription path only" in out["error"], out
        os.environ.pop("DEALFINDER_LLM", None)
        out = P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime(2026, 3, 10), now=NOW,
                          page_hash="h", res={"deals": {"confirmed": {}, "expired": 0}})
        assert "test mode" in out["error"], out               # ATLAS_NO_MODEL=1: the real call refuses
    finally:
        P.ask = real
        os.environ.pop("DEALFINDER_LLM", None)
    con.commit()
    assert [tuple(r) for r in con.execute("SELECT * FROM deals")] == before
    assert con.execute("SELECT COUNT(*) FROM deal_refresh WHERE verdict='absent'").fetchone()[0] == 0


def test_review_fields_are_checked_against_their_quotes():
    blocks = P.page_blocks(PAGE + "<p>late night 10pm - 2am $3 wells</p><p>saturday nov 29 $20 bottomless brunch</p>"
                           "<p>every day 2-6pm $4 drafts</p>")
    idx = P.page_index(blocks)

    def one(o):
        return P.clean_offer(o, idx)
    # a 12-hour slip (02:00-06:00 for "2-6pm") is caught: no hours, never small-hours hours
    c, _ = one(offer("$4 drafts", [("drafts", 4)], [([0, 1, 2, 3, 4, 5, 6], "02:00", "06:00")], ["every day 2-6pm $4 drafts"]))
    assert c["windows"] == [{"days": [0, 1, 2, 3, 4, 5, 6], "start": None, "end": None}], c["windows"]
    c, _ = one(offer("$4 drafts", [("drafts", 4)], [([0, 1, 2, 3, 4, 5, 6], "14:00", "18:00")], ["every day 2-6pm $4 drafts"]))
    assert c["windows"] == [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "14:00", "end": "18:00"}], c["windows"]
    # an overnight window stated with its am is kept; an end before the start otherwise is not a window
    c, _ = one(offer("$3 wells", [("wells", 3)], [(None, "22:00", "02:00")], ["late night 10pm - 2am $3 wells"]))
    assert c["windows"] == [{"days": None, "start": "22:00", "end": "02:00"}], c["windows"]
    c, _ = one(offer("$3 wells", [("wells", 3)], [(None, "14:00", "10:00")], ["late night 10pm - 2am $3 wells"]))
    assert c["windows"][0]["start"] is None and c["windows"][0]["end"] is None, c["windows"]
    # days no quote names are not kept; "daily" only when stated
    c, _ = one(offer("$5 drafts", [("drafts", 5)], [([0, 1, 2, 3, 4, 5, 6], None, None)], ["$5 drafts, $7 margaritas"]))
    assert c["windows"][0]["days"] in (None, [0, 1, 2, 3], [4], [0, 1, 2, 3, 4]) and c["window_notes"], c
    c, _ = one(offer("$2 street tacos", [("street tacos", 2)], [([1, 4], None, None)], ["taco tuesday", "$2 street tacos all day"],
                     kind="day_special"))
    assert c["windows"][0]["days"] == [1], c["windows"]
    # a one-off: its date in the quotes and no dates given -> dropped; with its date -> that date's weekday
    c, why = one(offer("$20 bottomless brunch", [("bottomless brunch", 20)], [([5, 6], None, None)],
                       ["saturday nov 29 $20 bottomless brunch"], kind="other_offer"))
    assert c is None and why == "undated_one_off", (c, why)
    c, why = one(offer("$20 bottomless brunch", [("bottomless brunch", 20)], [([5, 6], None, None)],
                       ["saturday nov 29 $20 bottomless brunch"], kind="other_offer", vf="2026-11-29", vt="2026-11-29"))
    assert c["windows"][0]["days"] == [6] and c["title"].startswith("$20 bottomless brunch, Sun Nov 29"), c
    # a fraction is not a date ("1/2 off"), and a price / discount is required
    c, why = one(offer("1/2 off drafts", [("drafts", None)], [([1], None, None)], ["taco tuesday", "$2 street tacos all day"]))
    assert why != "undated_one_off", why
    c, why = one(offer("happy hour", [("drafts", None)], [([0], "16:00", "18:00")], ["monday - thursday 4pm - 6pm"]))
    assert c is None and why == "no_terms", why
    for k in ("regular_menu", "event_only", "times_only", "not_an_offer"):
        assert one(dict(HH, kind=k))[1] == f"not_offer:{k}"


def test_review_100_generated_titles_agree_with_their_fields():
    import random
    from dealfinder.atlas import discover
    rnd = random.Random(81)
    items = ["drafts", "wings", "tacos", "margaritas", "oysters", "burgers", "wine", "wells"]
    for n in range(100):
        days = sorted(rnd.sample(range(7), rnd.randint(1, 7))) if rnd.random() < 0.8 else None
        st = rnd.choice([None, "11:00", "14:00", "15:30", "16:00", "17:00", "21:00"])
        en = None if st is None or rnd.random() < 0.2 else rnd.choice(["13:00", "18:00", "19:00", "23:00", "00:00"])
        if st and en and en < st and en != "00:00":
            en = None
        it = rnd.choice(items)
        lab_days = rnd.choice(["", " every Tuesday", " Mon-Fri", " daily", " Taco Tuesday", " 4-7pm"])
        o = {"label": f"${rnd.randint(1, 15)} {it}{lab_days}", "windows": [{"days": days, "start": st, "end": en}],
             "items": [{"name": it, "price": 5.0}], "valid_from": None, "valid_to": None}
        t = P.title_of(o)
        said = discover.days_from_text(t)
        want = days if days and len(days) < 7 else (list(range(7)) if days else None)
        if want is None:
            assert said is None, (n, o, t)
        else:
            assert said is not None and set(said) == set(want) or (len(want) == 7 and ("daily" in t.lower() or
                                                                                      "every day" in t.lower() or
                                                                                      set(said or []) == set(want))), \
                (n, o, t, said)
        if st:
            assert P.window_text(st, en) in t, (n, o, t)
        assert not any(x in t for x in ("4-7pm",)) or (st, en) == ("16:00", "19:00"), (n, o, t)


def _snap(con, did):
    out = {}
    for tbl in ("deals", "evidence", "time_window", "deal_override", "tags", "deal_refresh"):
        try:
            out[tbl] = [tuple(r) for r in con.execute(f"SELECT * FROM {tbl} WHERE deal_id=? ORDER BY 1", (did,))]
        except Exception:  # noqa: BLE001
            pass
    return out


def test_review_owner_overrides_are_byte_identical_and_never_return_reworded():
    from dealfinder.atlas import overrides
    con = fresh()
    add_deal(con, "uns", "$2 tacos, Wed", [("street tacos", 2)], [2], None, None, "$2 street tacos all day")
    add_deal(con, "rej", "$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)], [0, 1, 2, 3, 4], "16:00",
             "18:00", "$5 drafts, $7 margaritas", status="rejected")
    con.commit()
    overrides.decide(con, "uns", "unserved", "owner: test")
    overrides.decide(con, "rej", "rejected", "owner: test")
    con.commit()
    before = {d: _snap(con, d) for d in ("uns", "rej")}
    n0 = con.execute("SELECT COUNT(*) FROM deals").fetchone()[0]
    # reworded quotes, the same terms (and a changed taco day): nothing new, nothing rewritten
    hh2 = dict(HH, label="Happy hour: drafts $5, margs $7", quotes=["monday - thursday 4pm - 6pm", "friday 2pm - 7pm",
                                                                     "$5 drafts, $7 margaritas"])
    tc2 = dict(TACO, label="Street tacos for $2", quotes=["$2 street tacos all day", "taco tuesday"])
    for offers in (cleaned(), P.clean_set({"offers": [hh2, tc2]}, blocks_of())["offers"]):
        for now in (NOW, (datetime.fromisoformat(NOW) + timedelta(days=2)).isoformat()):
            got = decide(con, offers, now=now)
            assert not any(d["action"] == "new" for d in got.values()), got
            res = {"deals": {"confirmed": {}, "expired": 0}}
            P.apply(con, URL, "node/1", offers, list(got.values()), raw=PAGE, page_text=None, page_hash="h", now=now,
                    today="2026-03-10", res=res, rows=P.page_rows(con, URL))
            con.commit()
    assert {d: _snap(con, d) for d in ("uns", "rej")} == before
    assert con.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == n0


def test_review_branches_keep_their_own_rows_on_a_shared_page():
    """A chain page cited by two branch records (Pittsburgh row, Columbus owner): a rewrite is written under the row's
    own id and venue; a terms-only match is never rewritten across branches; an offer limited to a location goes only
    to the branch it names (chain name words do not place it); a new row is the page owner's only."""
    con = fresh()
    con.execute("UPDATE venues SET name='Condado Tacos', norm_name='condado tacos', addr='100 Main St, Columbus, OH' "
                "WHERE venue_id='node/1'")
    con.execute("UPDATE venues SET name='Condado Tacos', norm_name='condado tacos', addr='971 Liberty Ave, Pittsburgh, PA' "
                "WHERE venue_id='node/2'")
    page = ("<html><body><main><h1>Condado Tacos</h1><h2>Pittsburgh</h2><p>wednesday $2 off margaritas</p>"
            "<h2>Columbus</h2><p>monday $5 queso and chips</p><h2>All locations</h2><p>taco tuesday $3 tacos</p>" +
            FILL + "</main></body></html>")
    add_deal(con, "pit_wed", "$2 off margaritas, Wed", [("margaritas", None)], [2], None, None,
             "wednesday $2 off margaritas", vid="node/2")
    add_deal(con, "pit_tue", "$2.50 tacos on Tuesdays", [("tacos", 2.5)], [1], None, None, "taco tuesday $2.50 tacos",
             vid="node/2")
    add_deal(con, "col_mon", "$5 queso and chips, Mon", [("queso and chips", 5)], [0], None, None,
             "monday $5 queso and chips", vid="node/1")
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome) VALUES (?, 'venue', 'node/1', 'linked')",
                (URL,))
    con.commit()
    o_pit = offer("$2 off margaritas", [("margaritas", None)], [([2], None, None)], ["wednesday $2 off margaritas"],
                  kind="day_special", locations=["Condado Tacos Pittsburgh"])
    o_col = offer("$5 queso and chips", [("queso and chips", 5)], [([0], None, None)], ["monday $5 queso and chips"],
                  kind="day_special", locations=["Condado Tacos Columbus"])
    o_all = offer("$3 tacos", [("tacos", 3)], [([1], None, None)], ["taco tuesday $3 tacos"], kind="day_special")
    o_new = offer("$3 tacos", [("tacos", 3)], [([1], None, None)], ["taco tuesday $3 tacos"], kind="day_special",
                  locations=["Pittsburgh"])
    offers = P.clean_set({"offers": [o_pit, o_col, o_all]}, P.page_blocks(page))["offers"]
    assert len(offers) == 3, offers
    venues = {r[0]: dict(r) for r in con.execute("SELECT * FROM venues")}
    assert P.applies_to(offers[0], venues["node/2"]) and not P.applies_to(offers[0], venues["node/1"])
    rows = P.page_rows(con, URL)
    got = {d.get("deal_id") or f"o{d['offer']}": d for d in P.reconcile(con, URL, "node/1", offers, rows, NOW, venues,
                                                                         page_idx=P.page_index(P.page_blocks(page)))}
    assert got["pit_wed"]["action"] == "confirm" and got["col_mon"]["action"] == "confirm", got
    # the shared Tuesday offer matched the Pittsburgh row by its quote: rewritten under ITS id and venue
    assert got["pit_tue"]["action"] == "rewrite" and got["pit_tue"]["venue_id"] == "node/2", got["pit_tue"]
    assert not any(d["action"] == "new" for d in got.values()), got
    res = {"deals": {"confirmed": {}, "expired": 0}}
    P.apply(con, URL, "node/1", offers, list(got.values()), raw=page, page_text=None, page_hash="h", now=NOW,
            today="2026-03-10", res=res, rows=rows)
    con.commit()
    r = con.execute("SELECT venue_id, title, items FROM deals WHERE deal_id='pit_tue'").fetchone()
    assert r[0] == "node/2" and "$3" in r[1], tuple(r)
    assert con.execute("SELECT COUNT(*) FROM deals WHERE venue_id='node/1' AND title LIKE '%tacos%'").fetchone()[0] == 0
    # a Pittsburgh-only offer nobody holds: no new row for the Columbus owner
    offers2 = P.clean_set({"offers": [o_new]}, P.page_blocks(page))["offers"]
    got2 = P.reconcile(con, URL, "node/1", offers2, P.page_rows(con, URL), NOW, venues)
    assert not any(d["action"] == "new" for d in got2), got2
    # a terms-only match of the Columbus owner's offer against a Pittsburgh row stating other terms: never rewritten
    con.execute("DELETE FROM deals WHERE deal_id IN ('pit_wed','pit_tue','col_mon')")
    add_deal(con, "pit_q", "$6 queso and chips on Fridays", [("queso and chips", 6)], [4], None, None,
             "friday queso special", vid="node/2")
    add_deal(con, "col_x", "$4 wells, Mon", [("wells", 4)], [0], None, None, "monday $4 wells", vid="node/1")
    con.commit()
    o_q = offer("$5 queso and chips", [("queso and chips", 5)], [([0], None, None)], ["monday $5 queso and chips"],
                kind="day_special")
    got3 = {d.get("deal_id") or "n": d for d in P.reconcile(con, URL, "node/1", P.clean_set(
        {"offers": [o_q]}, P.page_blocks(page))["offers"], P.page_rows(con, URL), NOW, venues)}
    assert got3["pit_q"]["action"] in ("left", "absent"), got3["pit_q"]


def test_review_a_page_owned_by_the_wrong_branch_gets_no_rows_back():
    """Vin Sur Vingt: the E 51st St location page is owned by the Broadway record, whose rows of it were expired as
    `other_location`; the E 51st St record holds the active rows. The set must not revive the Broadway rows nor give
    the Broadway owner new rows of that page."""
    con = fresh()
    add_deal(con, "bway", "$5 drafts and $7 margaritas", [("drafts", 5), ("margaritas", 7)], [0, 1, 2, 3, 4], "16:00",
             "18:00", "$5 drafts, $7 margaritas", vid="node/1", status="expired")
    con.execute("INSERT INTO meta VALUES ('rej:bway', 'other_location: happy hour on page for the other address')")
    add_deal(con, "e51", "$5 drafts and $7 margaritas, Mon-Thu 4-6pm, Fri 2-7pm", [("drafts", 5), ("margaritas", 7)],
             [0, 1, 2, 3, 4], "16:00", "18:00", "$5 drafts, $7 margaritas", vid="node/2")
    con.commit()
    hh, taco = cleaned()
    P.write_schedule(con, "e51", hh)
    con.commit()
    got = decide(con, [hh, taco], owner="node/1")
    assert got["bway"]["action"] == "left" and "deliberately" in got["bway"]["why"], got["bway"]
    assert got["e51"]["action"] == "confirm", got["e51"]
    assert not any(d["action"] in ("new", "revive") for d in got.values()), got
    # an expiry the page undoes (absent on the refresh) is revived as before
    con.execute("UPDATE meta SET v='refresh_absent: gone' WHERE k='rej:bway'")
    con.commit()
    assert decide(con, [hh, taco], owner="node/1")["bway"]["action"] == "revive"


def test_review_page_set_cap_carries_pages_over_without_holding_rows():
    con = fresh()
    add_deal(con, "taco", "$2 street tacos on Wednesdays", [("street tacos", 2)], [2], None, None,
             "$2 street tacos all day")
    add_deal(con, "old", "$3 well drinks, Sun", [("well drinks", 3)], [6], None, None, "sunday $3 well drinks")
    site = Site({"/specials": PAGE.replace("$5 drafts", "$4 drafts")})
    run(site)
    site.pages["/specials"] = PAGE
    ANSWER.clear()
    ANSWER.update({"offers": [HH, TACO]})
    ASKED.clear()
    out = run(site, page_set_max=0)
    assert ASKED == [] and out["page_set"].get("capped") == 1, out.get("page_set")
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (URL,)).fetchone()[0] == 1
    assert con.execute("SELECT days FROM deals WHERE deal_id='taco'").fetchone()[0] == "[2]"
    assert con.execute("SELECT COUNT(*) FROM deal_refresh WHERE how LIKE 'pageset%'").fetchone()[0] == 0
    os.environ["ATLAS_PAGE_SET_MAX"] = "1"
    try:
        out = run(site)
    finally:
        os.environ.pop("ATLAS_PAGE_SET_MAX", None)
    assert len(ASKED) == 1 and out["page_set"]["decided"] == 1, out.get("page_set")
    # every decision of the read is in the page-set log (for the blind read before the cap is lifted)
    lines = [json.loads(x) for x in Path(P.log_path()).read_text().splitlines()]
    assert lines and lines[-1]["url"] == URL and {d["action"] for d in lines[-1]["decisions"]} >= {"rewrite", "new"}, \
        lines[-1]


def test_a_day_without_hours_never_takes_the_other_days_hours():
    """(2026-12-23, 10 of 40 rows read) "Mon-Fri 3-6pm, all day Sunday" was answered "Sun 3-6pm": the window had no hours,
    and our title's were the other days'. The page's "all day" beside those hours is stored; else "hours not listed"."""
    from dealfinder.atlas import rank as R, window_fixes as F
    con, week = fresh(), [0, 1, 2, 3, 4]
    wins = [{"days": week, "start": "15:00", "end": "18:00"}, {"days": [6], "start": None, "end": None}]
    pages = {"said": ("happy hour monday - friday 3pm - 6pm, all day sunday. queso bacon fries $5", "Mon-Fri 3-6pm; Sun all day"),
             "night": ("happy hour monday - friday 3pm - 6pm, sunday all night. queso bacon fries $5", "Mon-Fri 3-6pm; Sun, hours not listed"),
             "other": ("brunch buffet all day sunday. " + "our cocktails are made by hand. " * 9 +
                       "happy hour monday - friday 3pm - 6pm queso bacon fries $5", "Mon-Fri 3-6pm; Sun, hours not listed"),
             "silent": ("happy hour monday - friday 3pm - 6pm queso bacon fries $5", "Mon-Fri 3-6pm; Sun, hours not listed")}
    for did, (page, want) in pages.items():
        con.execute("DELETE FROM page_snapshot")
        con.execute("INSERT INTO page_snapshot (url, hash, at, text) VALUES (?, 'h', '2026-03-01', ?)", (URL, page.encode()))
        add_deal(con, did, "Happy hour bites $4-$8, Mon-Fri 3-6pm, Sun", [("fries", 5)], [*week, 6], "15:00", "18:00", "queso bacon fries $5")
        P.write_schedule(con, did, {"windows": wins, "quotes": ["queso bacon fries $5"]})

        def says():
            d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
            W.attach([d], W.load(con, [did]))
            return R.schedule_text(d)
        assert says() == want, (did, says())
        con.execute("UPDATE time_window SET hours_basis='unstated' WHERE deal_id=? AND ord=1", (did,))      # as stored before the rule
        con.commit()
        before, log = F._state(con, did), str(TMP / f"hourless-{did}.jsonl")
        assert F.run(con, "window-hours", "dry-run")["fill"] == (did == "said") and F._state(con, did) == before
        F.run(con, "window-hours", "apply", log=log)
        assert says() == want
        if did == "said":
            assert F.run(con, "window-hours", "undo", log=log)["undone"] == 1
        assert F._state(con, did) == before
        con.execute("UPDATE deals SET status='expired'")
        con.commit()
    # a window with neither days nor hours never hides the one that has them
    add_deal(con, "undated", "Free pool with purchase, Fri & Sat until 7pm", [("pool", 0)], [4, 5], None, "19:00", "queso bacon fries $5")
    P.write_schedule(con, "undated", {"windows": [{"days": None, "start": None, "end": None}, {"days": [4, 5], "start": None, "end": "19:00"}],
                                      "quotes": ["queso bacon fries $5"]})
    d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id='undated'").fetchone())])[0]
    W.attach([d], W.load(con, ["undated"]))
    assert len(d["windows"]) == 2
    view = R.open_at(d, None, datetime.fromisoformat("2026-03-14T16:30:00"))[3]        # a Saturday
    assert (view["days"], view["end_time"]) == ([4, 5], "19:00"), view


def test_a_page_read_without_days_never_makes_a_one_day_deal_run_every_day():
    """(2026-12-22, 160 served rows) the page read gave no days on a row that stores some, and the answer said "every
    day". The row's own words decide; without them the answer is "days not listed"."""
    from dealfinder.atlas import rank as R, window_fixes as F
    now = datetime.fromisoformat("2026-03-11T13:00:00")            # a Wednesday
    rows = {"wed": ("$8 cheeseburger on Wednesdays", [2], [2], "Wed, hours not listed"),
            "not_fri": ("Shot and slice for $8, every day except Friday", [0, 1, 2, 3, 5, 6], [0, 1, 2, 3, 5, 6],
                        "Sat-Thu, hours not listed"),
            "both": ("$12 spritz, Mon-Fri 4-8pm and weekends 12-8pm", [0, 1, 2, 3, 4], None, "days and hours not listed"),     # two schedules: not for code
            "any": ("3 tacos and a pitcher for $25, any night", [1, 6], None, "every day"),
            "weeknight": ("Weeknight happy hour, $6 drinks", [0, 1, 2, 3, 4], None, "Mon-Fri, hours not listed"),
            "online": ("10% off when you order online", [0, 1, 2, 3, 4], None, "days and hours not listed"),
            "from": ("$15 chicken sandwich, starting Monday 11/23", [0], None, "days and hours not listed")}
    con = fresh()

    def says(did):
        d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
        W.attach([d], W.load(con, [did]))
        return d["windows"][0]["days"], R.time_status(d, None, now)["text"]

    for did, (title, days, want, text) in rows.items():
        add_deal(con, did, title, [("deal", 8)], days, None, None, title)
        P.write_schedule(con, did, {"windows": [{"days": None, "start": None, "end": None, "all_day": False}],
                                    "quotes": [title]})
        got = says(did)
        assert got[0] == want and text in got[1], (did, got)
    # the repair: windows stored before the rule, then the undo
    con.execute("DELETE FROM tags WHERE value='days_unstated'")
    for did, (title, days, _, _) in rows.items():
        wins = W.load(con, [did])[did]
        con.execute("UPDATE deals SET days=? WHERE deal_id=?", (json.dumps(days), did))
        W._store(con, did, wins)
    for did in rows:
        d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
        con.execute("UPDATE time_window SET days=NULL, days_basis='unstated', sig=? WHERE deal_id=?", (W.row_sig(d), did))
    con.commit()

    def stored():
        return [[tuple(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3")] for t in ("time_window", "deals", "tags")]

    before = stored()
    assert "every day" not in says("online")[1], "the read side alone never says every day"
    log = str(TMP / "window_days.log")
    assert not F.run(con, "window-hours", "dry-run")["decisions"], "every change here is of days"
    out = F.run(con, "window-days", "apply", log=log)
    assert out["fill"] == 3 and out["cleared"] == 2, out
    assert all(says(k)[0] == v[2] and v[3] in says(k)[1] for k, v in rows.items())
    # a day the words do not bear out is cleared from the row too: an edit, or windows derived again, cannot bring it back
    con.execute("UPDATE deals SET summary='Order on our site' WHERE deal_id='online'")
    d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id='online'").fetchone())])[0]
    assert "days and hours not listed" in R.time_status(d, None, now)["text"]
    W.write_windows(con, "online")
    assert says("online") == (None, R.time_status(d, None, now)["text"])
    con.execute("UPDATE deals SET summary=NULL WHERE deal_id='online'")
    F.run(con, "window-days", "undo", log=log)
    assert F.run(con, "window-days", "dry-run")["fill"] == 3 and stored() == before


def test_days_the_page_reading_does_not_find_are_not_cleared():
    """(2026-12-23) "Not found" was taken for "the page does not say": five rows whose own words name their days, and whose
    page says them in a heading further up, in Spanish, before an address or after the quote, lost them. Cleared are days
    the page speaks against, or that no words of ours name."""
    con, real = fresh(), P.stored_text
    menu = "take-out menu. seasonal cocktails and sides. " * 9
    cases = (   # title, days, page (the quote between | |), the row's days after
        ("$45 pitchers on Wednesdays", [2], "tequila tuesdays 50% off all tequila pitcher mié |miércoles $45 pitchers all day| thirsty thursdays", [2]),
        ("Tuesdays: $2 tacos and $2 tequila shots", [1], "weekly specials tuesdays hookahs and margaritas get 1 hookah + 1 margarita for $20 |$2 tacos + $2 tequilla shots| get 2 snowcrabs", [1]),
        ("Tuesdays: 2 snow crab clusters for $15", [1], "weekly specials tuesdays hookahs and margaritas for $20 $2 tacos + $2 tequilla shots |get 2 snowcrabs clusters $15| get hookah", [1]),
        ("Lunch boxes $11, weekdays", [0, 1, 2, 3, 4], "monday - friday 11 am to 3 pm (lunch) saturday and sunday 12pm-5pm (lunch) henry st vegetarian lunch box |served with rice, salad, and naan $11|", [0, 1, 2, 3, 4]),
        ("Half-price slices, Mon-Fri", [0, 1, 2, 3, 4], "hphr 30 nov |daily happy hour half-price slices.| the best deal on the trading floor. 3:00 pm - 6:00 pm mon-fri $ wine", [0, 1, 2, 3, 4]),
        ("$25 bottomless mimosas, listed under brunch specials", [5, 6], "brunch specials $60 carafe |$25 bottomless mimosas| $10 bloody mary", [5, 6]),
        ("Bottomless brunch $25 per person", [5, 6], "|bottomless boozie brunch $25.00/pp weekend wake up| aegean dream", [5, 6]),
        ("Sunday Supper family meals $13", [6], "bring home |a sunday supper any day of the week, $13| for the family", None),
        ("$26 any two pizzas", [1, 2], menu + "|any two pizzas $26| party rooms", None))
    try:
        for i, (title, days, page, want) in enumerate(cases):
            before, quote, after = page.split("|")
            add_deal(con, f"n{i}", title, [("deal", 8)], days, None, None, quote)
            P.stored_text = lambda c, u, _t=before + quote + after: (_t, None)
            d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (f"n{i}",)).fetchone())])[0]
            W.put(con, d, [W.window(None, None, None) | {"deal_id": f"n{i}", "ord": 0, "source": "text", "source_text": W.PAGE_SET_MARK + " x"}])
            got = con.execute("SELECT days FROM deals WHERE deal_id=?", (f"n{i}",)).fetchone()[0]
            assert (json.loads(got) if got else None) == want, (title, got)
    finally:
        P.stored_text = real


def test_code_fills_or_clears_hours_only_where_nothing_else_could_own_them():
    """(2026-12-23, three blind reads) "$25 steak frites on Mondays, 4:30-6pm": 4:30-6 was the happy hour's, and our title
    confirmed itself. One offer, one day set, one range in the quote; else the row keeps its hours, "not listed"."""
    con, a, b = fresh(), "16:30", "18:00"
    cases = (("Mondays 4:30-6pm: $25 steak frites", "mondays 4:30 pm - 6 pm $25 steak frites", a, a),
             ("Steak frites, Mondays 4:30-6pm", "steak frites $25", a, None),                    # our title alone
             ("Steak frites", "steak frites $25 mondays 5 pm - 9 pm", None, None),               # the page says otherwise
             ("Steak frites", "steak frites $25", a, None),                                      # the page is silent
             # another offer, another price, an event, a second range or time, other days: whose hours?
             ("Half off wine and wings, 4:30-6pm", "monday 1/2 off all bottled wine + 1/2 off wings happy hour specials 4:30pm-6pm", a, None),
             ("$20 burger & a beer 4:30-6pm", "monday $20 burger & a beer happy hour specials 4:30pm-6pm", a, None),
             ("$2 off whiskey", "$2 off all whiskey all night long, plus happy hour from 4:30-6pm with $2 off beer", a, None),
             ("Brunch with free sparkling", "free every monday, live jazz 4:30-6pm, then brunch after, with sparkling on any entree", a, None),
             ("$4 thirsty mondays 4:30-6pm", "4:30 pm $4 thirsty mondays 6:00 pm", a, None),
             ("$35 pizza & bottle", "food special monday monday - friday (4:30pm - 6pm) $35 pizza & bottle", a, None),
             ("$1 off whiskey", "monday $1 off all whiskey. free pool 4:30pm - 6pm.", a, None),
             ("Half off all wine", "half off all wine", a, None))                                # the page has them behind the quote
    for i, (title, quote, row, window) in enumerate(cases):
        add_deal(con, f"u{i}", title, [("x", 25)], [0], a, b, quote)
        P.write_schedule(con, f"u{i}", {"windows": [{"days": [0], "start": None, "end": None, "all_day": False}], "quotes": [quote]})
        got = [con.execute(f"SELECT start_time FROM {t} WHERE deal_id=?", (f"u{i}",)).fetchone()[0] for t in ("deals", "time_window")]
        assert got == [row, window], (title, quote, got)
    # "2-4-1" is no time
    add_deal(con, "bogo", "2-4-1 burgers", [("x", 10)], [0], "14:00", "16:00", "2-4-1 burgers mondays $10")
    assert W._lone(con, dict(con.execute("SELECT * FROM deals WHERE deal_id='bogo'").fetchone())) == ({0}, None)


def test_one_schedule_value():
    """(2026-12-22) days are weekdays, times HH:MM; every day, some days and not stated are three things."""
    assert [W.window(d, None, None)["days_basis"] for d in ([2], range(7), None, [])] == \
        ["stated", "daily", "unstated", "unstated"]
    assert [W.window(None, a, b)["crosses_midnight"] for a, b in (("16:00", "18:00"), ("22:00", "02:00"), ("22:00", "00:00"))] \
        == [0, 1, 0]
    for bad in (([7], None, None), (["mon"], None, None), ([1, 1], None, None), ([1], "4pm", None), (None, None, "25:00")):
        try:
            W.window(*bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_the_row_and_its_windows_agree_after_every_write():
    con = fresh()
    add_deal(con, "said", "Monday happy hour: $5 burger, 3-6pm", [("burger", 5)], [0], "15:00", "18:00", "$5 burger")
    add_deal(con, "other", "Half-price wings", [("wings", 5)], [1], "10:00", "15:00", "half-price wings")
    add_deal(con, "moved", "$6 tacos", [("tacos", 6)], [0, 1], None, None, "$6 tacos")

    def get(did):
        d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())])[0]
        w = W.load(con, [did])[did]
        assert w[0]["sig"] == W.row_sig(d), did
        return d["days"], d["start_time"], [(x["days"], x["start_time"]) for x in w]

    def read(did, days, st=None, en=None):
        P.write_schedule(con, did, {"windows": [{"days": days, "start": st, "end": en, "all_day": False}], "quotes": ["q"]})
        return get(did)
    # the page read states no hours: the row's stay, not listed
    assert read("said", [0]) == ("[0]", "15:00", [([0], None)])
    assert read("other", [1]) == ("[1]", "10:00", [([1], None)])
    # the page read moved the days: the row's too
    assert read("moved", [3]) == ("[3]", None, [([3], None)])
    # a change of words keeps the page's windows; a change of days makes them again
    W.set_row(con, "moved", {"summary": "Dine in only."})
    assert W.load(con, ["moved"])["moved"][0]["source_text"].startswith(W.PAGE_SET_MARK) and get("moved")[2] == [([3], None)]
    W.set_row(con, "moved", {"days": [4, 5]})
    assert get("moved") == ("[4, 5]", None, [([4, 5], None)])
    for bad in ({"days": [9]}, {"start_time": "4pm"}):
        try:
            W.set_row(con, "moved", bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_the_words_that_fill_a_window():
    """(review of #416) the summary counts on a row without days; "daily specials" is a name; the page itself must say
    every day; several windows get each their own hours."""
    con = fresh()

    def filled(title, summary=None, days=None, st=None, en=None, wins=((None, None),), quote="q"):
        did = f"r{con.execute('SELECT count(*) FROM deals').fetchone()[0]}"
        add_deal(con, did, title, [("x", 5)], days, st, en, quote)
        con.execute("UPDATE deals SET summary=? WHERE deal_id=?", (summary, did))
        P.write_schedule(con, did, {"windows": [{"days": w[0], "start": None, "end": None, "all_day": False} for w in wins],
                                    "quotes": [quote]})
        return [(w["days"], w["days_basis"], w["start_time"], w["end_time"]) for w in W.load(con, [did])[did]]
    every = [(None, "daily", None, None)]
    no = [(None, "unstated", None, None)]
    assert filled("2 cheese pizzas for $34.95", "Any day: two pizzas.", quote="double deal any time any day") == every
    assert filled("$25 prix-fixe lunch", "Served daily.", quote="ope n - 4 pm d a i ly $ 25") == every
    # with the page stored: the whole quote counts, and the line above it, not the lines below
    page = "Burgers. Double duo deal any time any day (dine-in, pick-up) 2 cheese pizzas. Lunch $20. Open daily."
    con.execute("INSERT INTO page_snapshot (url, hash, at, text) VALUES (?, 'h', '2026-03-01', ?)", (URL, page.encode()))
    assert filled("2 pizzas", "Any day.", quote="double duo deal any time any day (dine-in, pick-up) 2 cheese pizzas") == every
    con.execute("UPDATE page_snapshot SET text=?", (b"Burgers. Lunch $20 until the kitchen closes. Open daily.",))
    assert filled("$20 lunch", "Every day.", quote="lunch $20 until the kitchen closes") == no
    con.execute("DELETE FROM page_snapshot")
    assert filled("Half-price pizzas on daily food and drink specials", quote="our daily food and drink specials") == no
    assert filled("$1 off beer", "Every day.", quote="monday tuesday wednesday thursday friday saturday sunday $1 off beer") == no
    assert filled("$1 off beer", "Every day.", quote="$1 off beer, sunday - saturday") == every
    assert filled("15% off daily specials", quote="15% off daily specials") == no
    assert filled("$20 lunch specials daily", quote="our lunch specials | $20") == no, "the page does not say daily"
    two = (None, [0, 1, 2, 3, 4], "17:00", "21:00", (([0, 1, 2, 3],), ([4],)))
    for title in ("$6 beers, Mon-Thu 5-9pm, Fri 5-8pm", "$6 beers, Mon-Thu 5-9pm, Fri all day"):
        assert filled(title, *two, "$6 beers mon-thu 5-9pm, fri 5-8pm") == [([0, 1, 2, 3], "stated", None, None), ([4], "stated", None, None)], "two ranges"


def test_the_page_outranks_our_own_title():
    """(2026-12-22, two dinners) the page said "every day except saturday"; the model once read Friday, title_of wrote
    ", Fri" behind the title, and the repair took that title for proof."""
    con = fresh()

    def days(page, quote, title, stored, summary=None):
        did = f"p{con.execute('SELECT count(*) FROM deals').fetchone()[0]}"
        add_deal(con, did, title, [("dinner", 30)], stored, None, None, quote)
        con.execute("UPDATE deals SET summary=? WHERE deal_id=?", (summary, did))
        con.execute("DELETE FROM page_snapshot")
        con.execute("INSERT INTO page_snapshot (url, hash, at, text) VALUES (?, 'h', '2026-03-01', ?)", (URL, page.encode()))
        P.write_schedule(con, did, {"windows": [{"days": None, "start": None, "end": None, "all_day": False}],
                                    "quotes": [quote]})
        w = W.load(con, [did])[did][0]
        return None if w["days_basis"] == "unstated" else w["days"] or list(range(7))
    q = "three-tier dinner tower with a drink $30"
    assert days(f"A dinner for you! Everyday except Saturdays. {q}", q, "$30 dinner tower, Fri", [4]) is None, "above the quote: not for code"
    assert days(f"Tower available every day but Monday! {q}", q, "$30 dinner tower, daily", None) is None
    assert days(f"Closed Mondays. Served daily: {q}", q, "$30 dinner tower, daily", None) is None
    assert days("Slices 4-7pm daily $5", "slices 4-7pm daily $5", "Slices $5, Mon-Fri", [0, 1, 2, 3, 4]) is None
    assert days(f"Happy hour daily. {q}", q, "$30 dinner tower, Fri", [4]) is None, "the two disagree"
    assert days(f"Friday night only: {q}", q, "$30 dinner tower, Fri", [4]) is None
    assert days("friday " + q, "friday " + q, "$30 dinner tower, Fri", [4]) == [4]
    assert days(q, q, "$30 dinner tower, Fri", [4]) is None, "only our title names one"
    assert days(f"Taco Tuesday $2 tacos. {q}", q, "$30 dinner tower, Fri", [4]) is None, "a neighbour's day"
    # days beside the quote are the offer's only when their own words name it; when that is unclear, none
    pie = "pizza and a pitcher $10"
    assert days(f"Happy hour every day except Sunday. {pie}", pie, "$10 pizza and pitcher, Fri", [4]) is None
    assert days(f"Happy hour every day except Sunday. {pie}", pie, "$10 pizza and pitcher, daily", None) is None
    assert days(f"Happy hour every day except Sunday. Friday {pie}", f"friday {pie}", "$10 pizza and pitcher, Fri", [4]) == [4]
    assert days(f"Happy hour every day except Sunday. Friday: {pie}", pie, "$10 pizza and pitcher, Fri", [4]) is None, "its heading"
    assert days(f"Burger Mondays. Full metal Friday {pie}", pie, "$10 pizza and pitcher, Fri", [4]) is None
    off = "10% off for seniors with valid id"
    assert days(f"Sunday brunch: soul food favorites. No live music on Sundays. {off}", off, "10% off Sunday brunch for seniors", [6]) is None
    buffet = "college student discount 10% off monday - friday"         # the days open the lunch line
    assert days(f"Senior discount 10% off {buffet} | lunch 11:00 am - 3:30 pm adult - $13.99", buffet,
                "10% off buffet for college students, Monday to Friday", [0, 1, 2, 3, 4]) is None
    assert days(f"{buffet} | 11:00 am - 3:30 pm", buffet, "10% off for students, Mon-Fri", [0, 1, 2, 3, 4]) == [0, 1, 2, 3, 4]
    for word, stored in (("wedneday special", [2]), ("wings wensday", [2]), ("thurday night", [3])):
        assert days(f"Happy hour Wed-Fri 4-6pm! {word}: {pie}", f"{word}: {pie}", f"{word}: $10 pizza", stored) == stored, word
    assert days(f"Our holiday and birthday parties. {pie}", pie, "$10 pizza and pitcher, Fri", [4]) is None, "no misspelt days"
    assert days(f"Closed daily at 10pm. {pie}", pie, "$10 pizza and pitcher, Fri", [4]) is None
    two = "monday to friday: 4 pm - 8 pm weekends: 12 pm - 8 pm spritz $12"
    assert days(two, two, "$12 spritz, Mon-Fri", [0, 1, 2, 3, 4]) is None, "one of the two it states"
    game = "weekdays aren't so bad with baseball across the street! try our $18 beer + shot"
    assert days(game, game, "$18 beer + shot", [0, 1, 2, 3, 4],
                "A combo for $18, mentioned on weekdays; the excerpt does not clearly limit it to weekdays.") is None
    assert days(f"{q}, available every evening", f"{q}, available every evening", "$30 dinner tower", None, "Every evening.") == list(range(7))
    half = "saturday bottomless brunch $35"
    assert days(f"{half}. sunday bottomless brunch $35", half, "$35 bottomless brunch, Sat-Sun", [5, 6]) is None, "a part of them"


def test_every_day_but_one():
    for t, want in (("$5 pints daily except Saturday", [0, 1, 2, 3, 4, 6]), ("$5 pints every day but Monday", [1, 2, 3, 4, 5, 6]),
                    ("$5 pints daily. Closed Mondays", [1, 2, 3, 4, 5, 6]), ("Everyday except Saturdays: $30 dinner", [0, 1, 2, 3, 4, 6]),
                    ("Happy hour daily 3-6pm, closed Monday", [1, 2, 3, 4, 5, 6]), ("Any night but Friday, 3 tacos $5", [0, 1, 2, 3, 5, 6]),
                    ("$5 pints every evening but Sunday", [0, 1, 2, 3, 4, 5]),
                    ("$5 pints daily, not valid Friday or Saturday", [0, 1, 2, 3, 6]),
                    ("50% off every day (not good on Fridays)", [0, 1, 2, 3, 5, 6]),
                    ("Happy hour 4-6pm daily (except Fri & Sat)", [0, 1, 2, 3, 6])):
        assert discover.days_from_text(t) == want == W.own_days({"title": t, "days": None}), (t, W.own_days({"title": t}))
        assert all(w["days"] in ((), None, tuple(want)) for w in W.text_windows(t)), (t, W.text_windows(t))


def test_a_day_an_offer_leaves_out():
    """days_from_text read "not valid Fridays" as Friday: eight live rows ran only on the day they leave out."""
    from dealfinder.atlas import window_fixes as F
    for t, want in (("2 pizzas $30, not valid for Fridays", [0, 1, 2, 3, 5, 6]), ("Lunch $11, not available Friday to Sunday", [0, 1, 2, 3]),
                    ("Mon-Fri oysters $2 *not available Thursday, December 24th", [0, 1, 2, 3, 4]),
                    ("$6 beer Sun-Fri (not available holiday weekends)", [0, 1, 2, 3, 4, 6]), ("Sun-dried tomato wrap $5", None),
                    ("$5 pints Mon-Fri, not valid on Friday the 25th", [0, 1, 2, 3, 4])):
        assert discover.days_from_text(t) == want, (t, discover.days_from_text(t))
    assert W.own_days({"title": "Oysters $2 every day, not available Thursday, December 24th", "days": None}) == list(range(7))
    con = fresh()
    add_deal(con, "left", "2 pizzas $30; not valid Fridays", [("pizza", 30)], [4], None, None, "2 pizzas not valid for fridays $30")
    add_deal(con, "right", "Free beer on Mondays", [("beer", 0)], [0], None, None, "free beer on mondays. open every day but monday")
    # days of their own ("all day Monday", "except Tuesdays 3-9pm") or already the days it does run: not a day left out
    for i, (days, q) in enumerate((([1, 2, 3, 4, 5, 6], "happy hour 4-6pm, all day monday"), ([0, 1, 2, 3, 4], "free wine, not valid on weekends"),
                                   ([1], "happy hour daily 3-6pm except tuesdays, 3-9pm"),
                                   ([4], "wings $9, not valid on friday the 25th"),
                                   ([0, 1, 2, 3, 4], "breakfast $8, monday-friday. sorry, not available on weekday holidays"))):
        add_deal(con, f"kept{i}", q, [("wine", 5)], days, None, None, q)
    con.commit()
    assert [r["deal_id"] for r in F.plan(con, "window-days") if r.get("rule") == "left_out"] == ["left"]
    F.run(con, "window-days", "apply", log=str(TMP / "left.log"))
    get = lambda: dict(con.execute("SELECT deal_id, days FROM deals WHERE deal_id NOT LIKE 'kept%'").fetchall())
    assert get() == {"left": "[0, 1, 2, 3, 5, 6]", "right": "[0]"}
    F.run(con, "window-days", "undo", log=str(TMP / "left.log"))
    assert get()["left"] == "[4]"


def test_days_the_summary_and_the_page_both_state():
    """A row on fewer days than its own summary and its page give it gets those; a row whose days nothing states loses them."""
    from dealfinder.atlas import page_set, window_fixes as F
    con, pages, want = fresh(), {}, {}
    def row(did, title, summary, days, page, quote, new, hours=("11:00", "15:00")):
        add_deal(con, did, title, [("dish", 9)], days, *hours, quote, url=f"https://lantern.test/{did}")
        con.execute("UPDATE deals SET summary=? WHERE deal_id=?", (summary, did))
        W.write_windows(con, did)
        pages[f"https://lantern.test/{did}"] = page
        if new != days:
            want[did] = new
    row("sat", "Weekday lunch specials", "Lunch served daily Monday through Saturday, 11am-3pm", [0, 1, 2, 3, 4],
        "our menu. lunch specials daily, monday to saturday, 11 am to 3 pm. pizza 2 slices $9", "lunch specials daily, monday to saturday, 11 am to 3 pm. pizza 2 slices $9", [0, 1, 2, 3, 4, 5])
    row("fri", "Bar hour", "Bar hour runs daily Sunday to Friday", [0, 1, 2, 3, 4, 6], "bar hour daily sunday - friday 3-6", "bar hour daily sunday - friday 3-6", [0, 1, 2, 3, 4, 6])
    row("night", "Wednesday martinis $5", "Wednesday nightly special of $5 martinis", [2], "nightly specials! $5 martinis", "nightly specials! $5 martinis", [2])
    row("named", "Sunday mimosas $5", "Sunday weekend special of $5 mimosas", [6], "weekend specials! $5 mimosas", "weekend specials! $5 mimosas", [6])
    row("mid", "Midweek dinners $25", "Midweek dinners at $25", [2], "midweek $25 dinner", "midweek $25 dinner", [2])
    row("shut", "Oysters $15", "Oysters every day 5-7pm", [0, 2, 3, 4, 5, 6], "everyday oysters $15. closed tuesdays", "everyday oysters $15", [0, 2, 3, 4, 5, 6])
    row("page", "Tacos $4", "Tacos every day", [1], "tuesday tacos $4", "tuesday tacos $4", [1])
    row("split", "Wings and pitchers", "Wings and pitchers every day", [0], "wings and pitchers every day", "wings and pitchers every day", [0])
    row("rest", "Wings and pitchers, late", "Late wings", [1, 2, 3, 4, 5, 6], "", "late wings and pitchers", [1, 2, 3, 4, 5, 6])
    none = (None, None)
    row("made", "Tomato hero $5", "A hero at $5", [6], "sun-dried tomato hero $5", "sun-dried tomato hero $5", None, none)
    row("near", "Buckets $15", "Buckets at $15", [6], "sat & sun only: buckets $15", "buckets $15", [6], none)
    row("brunch", "Two dips $20", "Two dips for $20", [6], "brunch menu. two dips $20", "two dips $20", [6], none)
    row("title", "Brunch prix fixe $25", "Brunch at $25", [5], "b runch prix fixe $25", "prix fixe $25", [5], none)
    con.commit()
    old, page_set.stored_text = page_set.stored_text, lambda c, u: (pages.get(u), None)
    try:
        got = {r["deal_id"]: r["patch"]["days"] for r in F.plan(con, "window-days")}
        assert got == want, got
        F.run(con, "window-days", "apply", log=str(TMP / "sum.log"))
        assert not F.plan(con, "window-days")
        assert con.execute("SELECT days_basis FROM time_window WHERE deal_id='made'").fetchone()[0] == "unstated"
        assert con.execute("SELECT days FROM time_window WHERE deal_id='sat'").fetchall()[0][0] == "[0, 1, 2, 3, 4, 5]"
        F.run(con, "window-days", "undo", log=str(TMP / "sum.log"))
        assert {r["deal_id"]: r["patch"]["days"] for r in F.plan(con, "window-days")} == want
    finally:
        page_set.stored_text = old


def test_the_row_takes_the_page_days_its_window_takes():
    con = fresh()
    add_deal(con, "x", "Lunch combo $9, daily 11am-4pm", [("combo", 9)], None, "11:00", "16:00", "lunch combo $9 every day except wednesday")
    d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals").fetchone())])[0]
    W.put(con, d, [W.window(None, "11:00", "16:00") | {"deal_id": "x", "ord": 0, "source": "text", "source_text": W.PAGE_SET_MARK + " lunch combo"}])
    days = [0, 1, 3, 4, 5, 6]
    assert json.loads(con.execute("SELECT days FROM deals").fetchone()[0] or "null") == days == json.loads(con.execute("SELECT days FROM time_window").fetchone()[0])


def test_page_days_against_a_name_and_a_closed_day():
    """"Sunday Supper" is a name when the page says any day; days the page adds are those the place opens."""
    for title, days, quote, hours, want in (
            ("Sunday Supper family meals $13", [6], "bring home a sunday supper any day of the week, $13", None, None),
            ("Ladies drink free every night", [1, 2, 3, 4, 5, 6], "ladies drink free every night", "Mo off; Tu-Su 16:00-23:00", [1, 2, 3, 4, 5, 6])):
        con = fresh()
        add_deal(con, "x", title, [("meal", 13)], days, None, None, quote)
        con.execute("UPDATE venues SET opening_hours=?", (hours,))
        d = W._with_tags(con, [dict(con.execute("SELECT * FROM deals").fetchone())])[0]
        W.put(con, d, [W.window(None, None, None) | {"deal_id": "x", "ord": 0, "source": "text", "source_text": W.PAGE_SET_MARK + " x"}])
        got = [json.loads(con.execute(f"SELECT days FROM {t}").fetchone()[0] or "null") for t in ("deals", "time_window")]
        assert got == [want, want], (title, got)


def test_no_writer_leaves_old_windows_beside_a_new_schedule():
    """The store drops a row's windows when anything changes its days or hours; only store.py adds deals,
    only windows.py writes time_window."""
    import re
    con = fresh()
    add_deal(con, "x", "$6 tacos", [("tacos", 6)], [0, 1], None, None, "$6 tacos")
    W.write_windows(con, "x")
    con.execute("UPDATE deals SET title='$6 street tacos', days='[0, 1]' WHERE deal_id='x'")
    assert W.load(con, ["x"])
    con.execute("""update deals
                   set days='[4]' where deal_id='x'""")
    assert not W.load(con, ["x"])
    for f in sorted((ROOT / "dealfinder").rglob("*.py")):
        t = re.sub(r"[\"'\s]+", " ", f.read_text())
        assert f.name == "store.py" or not re.search(r"\b(?:insert (?:or \w+ )?|replace )into deals\b", t, re.I), f.name
        assert f.name in ("windows.py", "store.py") or not re.search(
            r"\b(?:(?:insert (?:or \w+ )?|replace )into time_window|update time_window set|delete from time_window)", t, re.I), f.name


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} page-set tests passed")
