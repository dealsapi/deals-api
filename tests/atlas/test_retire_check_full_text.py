#!/usr/bin/env python3
"""The page-set retirement check reads the full stored text (2026-11-30; atlas/still_on_page.py full_text, checkers;
docs/DECISIONS.md "Retire check reads the stored text").

On the 2026-11-30 refresh the #88 rule retired 161 rows on a second page-set absence; the quote of 71 holdable ones
was in the very text the run stored for the page it read (decision_page, role cited). The in-run check read only the
page-set reader's blocks (watch.normalise, verdict=True), which drop what the stored text keeps:
  - a bare price in its own tag, one or two characters ("krombacher pints | 6" at Gale Street Inn; "lobster madness
    monday | 55" at Sea Wolf)
  - a block repeated after the same line as before ("white sauce (garlic lemon butter)" in SideCar's happy-hour menu,
    a copy of the main menu's lines)
  - whole <nav> / <footer> sections (Mellow Mushroom's "join the shroom room and get free pretzel bites!"; Indo Mix's
    "15% off your first app order")
These are rebuilt here as invented pages with the same shapes. Offline (a socket guard), temp DBs, fixed dates; the
model is never called (a fake asker answers the page-set read).

    .venv/bin/python tests/atlas/test_retire_check_full_text.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import zlib
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_fulltext_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_PAGE_SET", "ATLAS_RETIRE_ONLY_GONE", "ATLAS_OFFER_RULE",
          "ATLAS_HOLD_UNPRICED", "ATLAS_OFFER_RULE_KEYS", "ATLAS_PAGE_SET_SECOND_LOOK", "ATLAS_DECISION_PAGES",
          "ATLAS_DECISION_CHARS", "ATLAS_VERDICT_REPEATS"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, lineage, page_set as P, refresh, siblings, still_on_page as S, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
P.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))
S.ask_release = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))

URL = "https://harbortap.test/menus"
SIB = "https://harbortap.test/brunch"
T1 = "2026-03-09T15:00:00+00:00"           # the first page-set absence
T2 = "2026-03-10T15:00:00+00:00"           # the second read (> MISS_GAP_H later)
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu.</p>")
PAGE = (
    "<html><head><title>The Harbor Tap</title></head><body>"
    "<nav><a href='/order'>order now</a> join the shroom room and get free pretzel bites!</nav>"
    "<main><h1>The Harbor Tap</h1>"
    "<h2>Happy hour</h2><p>Monday - Friday 4pm - 6pm</p><p>$5 house wine</p>"
    "<ul><li><div>krombacher pints</div><div>6</div></li><li><div>centenario tequila shots</div><div>5</div></li>"
    "<li><div>house vodka or gin martinis</div><div>10</div></li></ul>"
    "<h2>Weekly lineup</h2><p>monday · 4pm to close</p><h3>lobster madness monday</h3><span>55</span>"
    "<p>pick one: 1/2 lobster, lobster roll (cold or hot), lobster mac &amp; cheese or lobster scampi.</p>"
    "<h2>Menu</h2><p>white sauce (garlic lemon butter)</p><p>mussels 16</p><p>red sauce (marinara)</p>"
    "<p>white sauce (garlic lemon butter)</p><p>add linguini pasta 3</p>"
    "<h2>Happy hour menu</h2><p>white sauce (garlic lemon butter)</p><p>mussels 10 (4-6 hh only)</p>"
    "<p>red sauce (marinara)</p><p>white sauce (garlic lemon butter)</p><p>add linguini pasta 3</p>"
    + FILL + "</main><footer><p>15% off your first app order</p>"
    "<p>get 15% off your first order with our mobile app!</p></footer></body></html>")
SIB_PAGE = ("<html><body><main><h1>Brunch at The Harbor Tap</h1><h2>Sunday brunch</h2>"
            "<div>bottomless mimosas with any entree</div><div>25</div>"
            "<h2>Happy hour drinks</h2><div>well drinks</div><div>$7</div>" + FILL + "</main></body></html>")
# (deal id, title, items, quote): each quote is on the page's full text and NOT on the reader's blocks
ON_PAGE = [
    ("gale", "Happy hour drinks $5-$10", [("krombacher pints", 6), ("centenario tequila shots", 5)],
     "krombacher pints 6 centenario tequila shots 5 house vodka or gin martinis 10"),
    ("lobster", "Lobster Madness Monday $55", [("lobster entree", 55)],
     "lobster madness monday 55 pick one: 1/2 lobster, lobster roll (cold or hot)"),
    ("mussels", "Happy hour mussels $10, 4-6pm", [("mussels", 10)],
     "white sauce (garlic lemon butter) mussels 10 (4-6 hh only) red sauce (marinara) white sauce (garlic lemon butter) "
     "add linguini pasta 3"),
    ("app", "15% off your first app order", [],
     "15% off your first app order get 15% off your first order with our mobile app!"),
    ("pretzel", "Free pretzel bites for joining the Shroom Room", [],
     "join the shroom room and get free pretzel bites!"),
]
_n = [0]


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Harbor Tap', 'harbor tap', 'bar', 40.7845, -73.9775, ?, 'https://harbortap.test/', "
                "'1 Pier St', 'osm')", (store.cell_of(40.7845, -73.9775),))
    for u in (URL, SIB):
        con.execute("INSERT INTO page_watch (url, scope, owner, status, outcome, checked_at) VALUES "
                    "(?, 'venue', 'node/1', 200, 'unchanged_hash', ?)", (u, T2))
    con.commit()
    return con


def add_deal(con, did, title, items, quote, url=URL, status="active"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, trust, status, first_seen, "
                "last_checked, last_confirmed) VALUES (?, 'venue', 'node/1', ?, ?, 'special', 'confirmed', ?, "
                "'2026-03-01', '2026-03-01', '2026-03-01')",
                (did, title, json.dumps([{"name": n, "price": p} for n, p in items]), status))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'harbortap.test', 'venue_site', ?, 1, '2026-03-01')", (did, url, quote))
    con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, url, T1))
    con.execute("UPDATE deal_refresh SET verdict='absent', how=?, misses=1, first_miss_at=?, last_miss_at=? "
                "WHERE deal_id=?", (P.ABSENT_HOW, T1, T1, did))
    con.commit()


def seed(con):
    for did, title, items, q in ON_PAGE:
        add_deal(con, did, title, items, q)
    add_deal(con, "brunch", "Bottomless mimosas $25 with an entree, Sun", [("bottomless mimosas", 25)],
             "bottomless mimosas with any entree 25")
    add_deal(con, "gone", "$2 wings, Wed", [("wings", 2)], "wednesday: $2 wings all night")
    add_deal(con, "kept", "$5 house wine, Mon-Fri 4-6pm", [("house wine", 5)], "$5 house wine")
    # (gate read 11-30) a priced row whose only quote is its times line (not distinctive): held when its items are
    # listed at their prices on the venue's pages (the sibling here), retired when they are not
    add_deal(con, "wells", "$7 well drinks, Mon-Fri 4-6pm", [("well drinks", 7)], "monday - friday 4pm - 6pm")
    add_deal(con, "nowells", "$4 pickle shots, Mon-Fri 4-6pm", [("pickle shots", 4)], "monday - friday 4pm - 6pm")
    # (review of #92) rows stating no offer still retire, whatever form of the page their quote is on: a times-only
    # row (its times line is on the full text) and an unpriced row whose distinctive quote is on the full text
    add_deal(con, "timesonly", "Happy hour, Mon-Fri 4-6pm", [], "monday - friday 4pm - 6pm")
    add_deal(con, "unpriced", "Lobster night, Mon", [("lobster roll", None)],
             "pick one: 1/2 lobster, lobster roll (cold or hot), lobster mac & cheese or lobster scampi")


# the model's set: only the house wine (every other row is left out: its second page-set absence)
ANSWER = {"offers": [{"title": "$5 house wine", "kind": "happy_hour", "items": [{"name": "house wine", "price": 5}],
                      "windows": [{"days": [0, 1, 2, 3, 4], "start": "16:00", "end": "18:00"}], "window_notes": "",
                      "valid_from": None, "valid_to": None, "gates": [], "locations": [],
                      "quotes": ["monday - friday 4pm - 6pm", "$5 house wine"]}]}


def run_pages():
    return {siblings.canon_url(SIB): (SIB, zlib.compress(SIB_PAGE.encode("utf-8"), 1))}


def read(con, rp=None):
    res = {"deals": {"confirmed": {}, "expired": 0}}
    out = P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime(2026, 3, 10), now=T2,
                      page_hash="h2", res=res, run_pages=rp, asker=lambda *a, **k: (json.loads(json.dumps(ANSWER)),
                                                                                    {"cost_usd": 0.0}))
    con.commit()
    assert "error" not in out, out
    return out


# ------------------------------------------------------------------------------------------------ the cause
def test_the_readers_blocks_lose_each_reproduced_quote_and_the_full_text_keeps_it():
    blocks_idx = P.page_index(P.page_blocks(PAGE))
    text = S.full_text(PAGE)
    for did, _t, _i, q in ON_PAGE:
        assert S.distinctive(q), did
        assert not P.quote_on(q, blocks_idx), (did, "now on the blocks: the fixture no longer shows the fault")
        assert S.quote_on(q, S.text_index(text)), (did, q)
    # the full text is the string the retirement record stores (refresh.keep_pages over verify.page_text)
    from dealfinder.atlas import verify
    assert text == S.as_stored(verify.page_text(PAGE))
    assert S.quote_on(SIB_PAGE and "bottomless mimosas with any entree 25", S.text_index(S.full_text(SIB_PAGE)))
    assert not P.quote_on("bottomless mimosas with any entree 25", P.page_index(P.page_blocks(SIB_PAGE)))


def test_still_check_reads_the_full_text_and_without_it_misses():
    con = fresh()
    seed(con)
    rows = {r["deal_id"]: r for r in P.page_rows(con, URL)}
    old = S.checkers(con, URL, "node/1", P.page_blocks(PAGE), run_pages(), "2026-03-10")
    new = S.checkers(con, URL, "node/1", P.page_blocks(PAGE), run_pages(), "2026-03-10", text=S.full_text(PAGE))
    for did, *_ in ON_PAGE:
        assert old(rows[did]) is None, did                      # the 11-30 fault: blocks only
        got = new(rows[did])
        assert got and got["url"] == URL, (did, got)
    # the sibling page read in this run (raw body): found on its full text (its blocks lose the bare "25": the first
    # test), whether or not the cited page's text is given
    assert (new(rows["brunch"]) or {}).get("url") == SIB, new(rows["brunch"])
    assert (old(rows["brunch"]) or {}).get("url") == SIB, old(rows["brunch"])
    assert new(rows["gone"]) is None                             # gone from every text: retired
    w = new(rows["wells"])
    assert w and w["url"] == URL and "items at their prices" in w["how"], w
    assert old(rows["wells"]) is None                            # needs the full text of the cited page
    assert new(rows["nowells"]) is None                          # its item is listed nowhere: retired
    # (review of #92) no stated offer: never held, though its quote (or times line) is on the full text
    assert S.quote_on(S.row_quotes(con, "unpriced")[0], S.text_index(S.full_text(PAGE)))
    assert new(rows["timesonly"]) is None and new(rows["unpriced"]) is None
    assert [u for u, role, t in new.searched(rows["gone"])] == [SIB]


# ------------------------------------------------------------------------------------------------ the morning path
def test_read_page_holds_rows_whose_quote_is_on_the_stored_text_and_records_what_it_read():
    con = fresh()
    seed(con)
    read(con, run_pages())
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st["gone"] == "expired" and st["nowells"] == "expired", st
    assert st["timesonly"] == "expired" and st["unpriced"] == "expired", st        # (review of #92) no stated offer
    for did in [x[0] for x in ON_PAGE] + ["brunch", "wells"]:
        assert st[did] == "active", (did, st)
        r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
        assert tuple(r) == ("absent", S.STILL_ON_PAGE), (did, tuple(r))      # held, not served
    # the retirement's evidence: the cited page's full text (the exact string rule 1 read) and each sibling text it
    # searched, as decision_page snapshots (never pruned); the audit finds the gone row's quote on none of them
    dps = con.execute("SELECT role, url, hash FROM decision_page WHERE deal_id='gone' AND kind='retired' ORDER BY role"
                      ).fetchall()
    assert [(r[0], r[1]) for r in dps] == [("cited", URL), ("sibling", SIB)], dps
    assert dps[0][2] == lineage.snapshot_hash(S.full_text(PAGE))
    assert lineage.snapshot_text(con, dps[1][2]) == S.full_text(SIB_PAGE)
    note = con.execute("SELECT verdict_note FROM refresh_retirement WHERE deal_id='gone'").fetchone()[0]
    assert "1 sibling text" in note, note
    # (gate read 11-30) the retirement's excerpt is that same full text, not the reader's blocks cut at 9,000
    exc = con.execute("SELECT excerpt FROM refresh_retirement WHERE deal_id='gone'").fetchone()[0]
    assert zlib.decompress(exc).decode() == S.full_text(PAGE)
    for _r, _u, h in dps:
        assert not S.still_on(S.row_quotes(con, "gone"), [(URL, S.text_index(lineage.snapshot_text(con, h)))])
    # a later prune never drops a retirement's snapshot
    assert lineage.drop_unreferenced(con, [h for *_x, h in dps]) == 0


def test_switch_off_restores_the_rule_of_81():
    con = fresh()
    seed(con)
    os.environ["ATLAS_RETIRE_ONLY_GONE"] = "0"
    try:
        read(con, run_pages())
    finally:
        os.environ.pop("ATLAS_RETIRE_ONLY_GONE")
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert all(st[d] == "expired" for d in [x[0] for x in ON_PAGE] + ["brunch", "gone"]), st


# ------------------------------------------------------------------------------------------------ the job
def _retire_all_blocks_only(con, at):
    """The 11-30 path: the rows retired by a blocks-only check, with the run's text kept as their decision page."""
    for did in [x[0] for x in ON_PAGE] + ["gone"]:
        refresh.save_retirement(con, did, {"url": URL, "reason": "pageset:absent"}, {"verdict": "gone"},
                                {"text": "\n".join(P.page_blocks(PAGE)), "kind": "page_set"}, at, "sonnet")
        refresh.keep_pages(con, did, at, "retired", [(URL, "cited", S.full_text(PAGE))])
        refresh.expire(con, did, URL, "absent on two page-set reads", "h", at, {"deals": {"expired": 0}})
    con.commit()


def test_unretire_text_since_uses_only_texts_read_since_and_dates_a_snapshot_by_its_decisions():
    con = fresh()
    seed(con)
    # an old text of the page (stored 03-01) that still carries the wings line; the page dropped it since
    old_text = S.full_text(PAGE.replace("</main>", "<p>wednesday: $2 wings all night</p></main>"))
    lineage.put_snapshot(con, old_text, URL, "2026-03-01T12:00:00+00:00")
    # the run's text equals a text first stored on 03-02 (content-addressed: `at` stays 03-02)
    lineage.put_snapshot(con, S.full_text(PAGE), URL, "2026-03-02T12:00:00+00:00")
    _retire_all_blocks_only(con, T2)
    # no text restriction: the newest stored snapshot by `at` (the 03-02 one) is read, in both forms
    plain = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=False)
    assert plain["moved"] == len(ON_PAGE) and plain["gone"] == 1, plain
    # --text-since the run: the run's text counts (dated by the 03-10 decision that rested on it, not its 03-02 `at`)
    got = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=False, text_since="2026-03-10T00:00:00+00:00")
    assert got["moved"] == len(ON_PAGE) and got["gone"] == 1 and got["no_fresh_text"] == 0, got
    assert all("read 2026-03-10" in m["text_from"] for m in got["moves"]), got["moves"]
    # the old snapshot alone would restore the wings row; restricted to texts read since the run it does not
    con.execute("DELETE FROM decision_page")
    con.execute("UPDATE page_snapshot SET at='2026-03-01T12:00:00+00:00'")
    con.commit()
    stale = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=False, text_since="2026-03-10T00:00:00+00:00")
    assert stale["moved"] == 0 and stale["no_fresh_text"] == len(ON_PAGE) + 1, stale
    loose = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=False)
    assert "gone" in {m["deal_id"] for m in loose["moves"]}, loose      # what the restriction is there to stop


def test_unretire_text_since_apply_and_the_cli_flag():
    con = fresh()
    seed(con)
    _retire_all_blocks_only(con, T2)
    from dealfinder.atlas import jobs
    assert jobs.main(["unretire-still-on-page", "--since", "2026-03-10T00:00:00+00:00", "--text-since",
                      "2026-03-10T00:00:00+00:00", "--dry-run"]) == 0
    con = store.connect()
    assert con.execute("SELECT status FROM deals WHERE deal_id='gale'").fetchone()[0] == "expired"   # dry run
    got = S.unretire(con, "2026-03-10T00:00:00+00:00", apply=True, text_since="2026-03-10T00:00:00+00:00")
    assert got["moved"] == len(ON_PAGE), got
    st = dict(con.execute("SELECT deal_id, status FROM deals").fetchall())
    assert st["gone"] == "expired" and all(st[d] == "active" for d in [x[0] for x in ON_PAGE]), st
    r = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id='lobster'").fetchone()
    assert tuple(r) == ("absent", S.STILL_ON_PAGE), tuple(r)                  # held, nothing served


def test_gate_read_offer_pattern_and_a_long_page():
    # T138: "five (5) domestic bottled beers for the price of 4" states an offer (holdable, not retired as no offer)
    assert S.offer_stated("weekend hangover bucket specials! five (5) domestic bottled beers for the price of 4")
    assert not S.offer_stated("for the price of admission you get live music")
    # a page whose offer sits past 9,000 characters: the full text (and so rule 1 and the record) still has it
    long_page = PAGE.replace("<h2>Weekly lineup</h2>", FILL * 80 + "<h2>Weekly lineup</h2>")
    t = S.full_text(long_page)
    assert len(t) > 20_000 and t.find("lobster madness monday 55") > 9_000
    assert S.quote_on(ON_PAGE[1][3], S.text_index(t))


def test_text_read_since_prefers_the_newest_read():
    con = fresh()
    lineage.put_snapshot(con, "old text of the page", URL, "2026-03-01T00:00:00+00:00")
    P.save_raw(con, URL, "node/1", PAGE, "h2")
    con.execute("UPDATE page_raw SET read_at=?", ((datetime.fromisoformat(T2) + timedelta(hours=1)).isoformat(),))
    con.commit()
    t, where, at = S.text_read_since(con, URL, "2026-03-05T00:00:00+00:00")
    assert where.startswith("page_raw") and t == S.full_text(PAGE), where
    assert S.text_read_since(con, URL, "2026-04-01T00:00:00+00:00") is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} retire-check-full-text tests passed")
