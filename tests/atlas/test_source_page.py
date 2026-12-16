#!/usr/bin/env python3
"""A row is judged on the page its offer is read from (2026-12-06; atlas/source_page.py, siblings.url_alts /
held_text, page_set.reconcile `relink_source`, refresh.link; docs/DECISIONS.md "Absent from a page that is not its
source").

Offline (a socket guard), an invented venue, temp DBs; the model is never called.

    .venv/bin/python tests/atlas/test_source_page.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_source_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_PAGE_SET", None)
os.environ.pop("ATLAS_SOURCE_PAGE", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, page_set as P, refresh, siblings, source_page as S, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
P.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))

HOME = "https://krupa.test"
SUB = "https://www.krupa.test/happy-hour"          # cited under www.
SUB_WATCHED = "https://krupa.test/happy-hour"      # watched (enrolled) without www.
NOW_DT = datetime.now(timezone.utc).replace(microsecond=0)
NOW = NOW_DT.isoformat()
TODAY = NOW[:10]
LONG_AGO = (NOW_DT - timedelta(hours=refresh.MISS_GAP_H + 30)).isoformat()
HOME_TEXT = ("krupa grocery\nhappy hour: monday through thursday 4pm to 6pm\nwine bar and kitchen in windsor terrace. "
             + "our story is long and full of farms. " * 30)
SUB_TEXT = ("happiest hours\nsnack sized\nblistered shishitos spicy boiled peanuts tiny arugula salad 5 bucks!\n"
            "monday through thursday 4pm to 6pm\n" + "our bartenders pour local beers and natural wines. " * 30)
HH_QUOTE = "blistered shishitos spicy boiled peanuts tiny arugula salad 5 bucks!"
_n = [0]


def fresh(sub_text: str | None = SUB_TEXT):
    """A venue whose happy hour row cites the home page (times line, read last: the link) and the happy-hour page
    (priced lines), absent once from the home page's page set long ago (the second read is due)."""
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'Krupa', 'krupa', 'bar', 40.65, -73.97, ?, ?, '231 Prospect Park W', 'osm')",
                (store.cell_of(40.65, -73.97), HOME))
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES ('hh', 'venue', 'node/1', "
                "'Happy hour: $5 boiled peanuts, $5 arugula salad, Mon-Thu 4-6pm', ?, 'happy_hour', '[0,1,2,3]', "
                "'16:00', '18:00', 'confirmed', 'active', '2026-11-10', '2026-11-27', '2026-11-27')",
                (json.dumps([{"name": "spicy boiled peanuts", "price": 5}, {"name": "tiny arugula salad", "price": 5}]),))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('hh', ?, 'krupa.test', 'venue_site', 'happy hour: monday through thursday 4pm to 6pm', 1, "
                "'2026-11-27T15:43:45+00:00')", (HOME,))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('hh', ?, 'krupa.test', 'venue_site', ?, 1, '2026-11-20T02:11:25+00:00')", (SUB, HH_QUOTE))
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, misses, first_miss_at, last_miss_at) "
                "VALUES ('hh', ?, '2026-11-20', 'absent', ?, 1, ?, ?)", (HOME, P.ABSENT_HOW, LONG_AGO, LONG_AGO))
    for u in (HOME, SUB_WATCHED):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checked_at, page_hash, norm_v) VALUES "
                    "(?, 'venue', 'node/1', 'unchanged_hash', 200, ?, 'h', 1)", (u, NOW))
    con.execute("INSERT INTO watch_subpage (url, site, parent, owner, enrolled_at) VALUES (?, 'krupa.test', ?, 'node/1', ?)",
                (SUB_WATCHED, HOME, NOW))
    if sub_text is not None:
        # the evidence snapshot of the subpage, stored under the www. spelling 3 days ago (the page never changed)
        con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES ('s1', ?, ?, ?, ?)",
                    (zlib.compress(sub_text.encode()), len(sub_text), SUB, (NOW_DT - timedelta(days=3)).isoformat()))
    con.commit()
    return con


def decide(con, run_pages=None):
    rows = P.page_rows(con, HOME)
    other = {"label": "Wine bar", "kind": "day_special", "deal_type": "special", "title": "Tuesday $30 wine bottles",
             "items": [{"name": "wine bottles", "price": 30}], "windows": [{"days": [1], "start": None, "end": None}],
             "quotes": ["tuesday $30 wine bottles"], "locations": []}
    ds = P.reconcile(con, HOME, "node/1", [other], rows, NOW, {"node/1": None}, page_idx=P.page_index(
        P.page_blocks(P.text_to_raw(HOME_TEXT))), source_check=S.checker(con, HOME, "node/1", run_pages,
                                                                        NOW_DT.date()))
    return {d.get("deal_id"): d for d in ds}, [other], rows


def apply(con, ds, offers, rows):
    res = {"deals": {"confirmed": {}, "expired": 0}}
    out = P.apply(con, HOME, "node/1", offers, [d for d in ds.values() if d.get("deal_id")], raw=None,
                  page_text=HOME_TEXT, page_hash="h", now=NOW, today=TODAY, res=res, rows=rows)
    con.commit()
    return out


def link_of(con, did="hh"):
    return tuple(con.execute("SELECT d.status, r.url, r.verdict, r.how FROM deals d JOIN deal_refresh r USING(deal_id) "
                             "WHERE deal_id=?", (did,)).fetchone())


def test_held_text_finds_a_page_under_another_spelling():
    con = fresh()
    assert siblings.url_alts(SUB_WATCHED)[0] == SUB_WATCHED and SUB in siblings.url_alts(SUB_WATCHED)
    got = siblings.held_text(con, SUB_WATCHED, siblings.since_iso())
    assert got and HH_QUOTE in got[0], got           # the www. snapshot, the page read unchanged since


def test_a_row_absent_from_a_page_that_is_not_its_source_is_linked_to_its_source_not_retired():
    con = fresh()
    ds, offers, rows = decide(con)
    assert ds["hh"]["action"] == "relink_source", ds["hh"]      # its source page still states it: not retired
    apply(con, ds, offers, rows)
    assert link_of(con) == ("active", SUB_WATCHED, "absent", S.RELINK_HOW), link_of(con)
    assert not con.execute("SELECT 1 FROM refresh_retirement WHERE deal_id='hh'").fetchone()


def test_a_times_only_row_retires_and_its_unread_source_is_asked_for_one_read():
    con = fresh()
    con.execute("UPDATE deals SET title='Happy hour Mon-Thu 4-6pm', items='[]' WHERE deal_id='hh'")
    con.execute("UPDATE evidence SET quote='monday through thursday 4pm to 6pm' WHERE url=?", (SUB,))
    con.commit()
    ds, offers, rows = decide(con)
    assert ds["hh"]["action"] == "retire" and ds["hh"]["reread_source"] == SUB_WATCHED, ds["hh"]
    apply(con, ds, offers, rows)
    assert link_of(con)[0] == "expired"
    assert con.execute("SELECT 1 FROM page_reread WHERE url=? AND done_at IS NULL", (SUB_WATCHED,)).fetchone()
    assert S.restore(con)["by_outcome"] == {"no_offer": 1}      # the job leaves it retired
    # --reread-sources: a source page already asked (above) is not asked again; once that ask is done and the page was
    # read by the model, never again
    assert S.restore(con, reread_sources=True)["reread_asked"] == 0
    con.execute("DELETE FROM page_reread")
    con.execute("UPDATE page_watch SET needs_extract=0")
    con.commit()
    log = str(TMP / f"reread{_n[0]}.jsonl")
    got = S.restore(con, reread_sources=True, apply=True, log_path=log)
    assert got["reread_asked"] == 1 and link_of(con)[0] == "expired", got
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (SUB_WATCHED,)).fetchone()[0] == 1
    S.undo(con, log)
    assert not con.execute("SELECT 1 FROM page_reread").fetchone()
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (SUB_WATCHED,)).fetchone()[0] == 0


def test_no_text_of_the_source_in_hand_relinks_and_asks_for_a_read():
    con = fresh(sub_text=None)
    ds, offers, rows = decide(con)
    assert ds["hh"]["action"] == "relink_source", ds["hh"]
    apply(con, ds, offers, rows)
    assert link_of(con) == ("active", SUB_WATCHED, "absent", S.RELINK_HOW), link_of(con)
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["hh"], NOW) == {"hh": "open_miss"}            # held: not served until that read
    assert con.execute("SELECT needs_extract FROM page_watch WHERE url=?", (SUB_WATCHED,)).fetchone()[0] == 1
    assert con.execute("SELECT 1 FROM page_reread WHERE url=? AND done_at IS NULL", (SUB_WATCHED,)).fetchone()
    # the quote of the linked spelling is there for the quote matcher (refresh._linked)
    q = refresh._linked(con)[SUB_WATCHED][0]["r_quote"]
    assert q == HH_QUOTE, q
    # refresh.link keeps it there (tiers.cited alone would move it back to the home page, read last)
    refresh.link(con)
    assert link_of(con)[1] == SUB_WATCHED, link_of(con)


def test_the_source_read_without_the_quote_retires_as_before_and_the_switch_turns_it_off():
    con = fresh(sub_text="happiest hours\nwe are updating our specials\n" + "local wines. " * 40)
    ds, offers, rows = decide(con)
    assert ds["hh"]["action"] == "retire", ds["hh"]
    con = fresh(sub_text=None)
    os.environ["ATLAS_SOURCE_PAGE"] = "0"
    try:
        ds, _o, _r = decide(con)
    finally:
        os.environ.pop("ATLAS_SOURCE_PAGE")
    assert ds["hh"]["action"] == "retire", ds["hh"]


def _retire(con):
    ds, offers, rows = decide(con)
    ds["hh"] = dict(ds["hh"], action="retire")          # retired by the old rule (before this fix)
    apply(con, ds, offers, rows)
    assert link_of(con)[0] == "expired"


def test_restore_job_dry_run_apply_idempotent_and_undo():
    con = fresh()
    _retire(con)
    before = ([tuple(r) for r in con.execute("SELECT * FROM deals")],
              [tuple(r) for r in con.execute("SELECT * FROM deal_refresh")],
              [tuple(r) for r in con.execute("SELECT * FROM evidence ORDER BY url")],
              [tuple(r) for r in con.execute("SELECT * FROM meta WHERE k LIKE 'rej:%'")],
              [tuple(r) for r in con.execute("SELECT deal_id, retired_at, restored_at FROM refresh_retirement")],
              [tuple(r) for r in con.execute("SELECT url, needs_extract FROM page_watch ORDER BY url")])
    dry = S.restore(con)
    assert dry["by_outcome"] == {"relink": 1}, dry
    assert link_of(con)[0] == "expired"                  # a dry run writes nothing
    log = str(TMP / f"restore{_n[0]}.jsonl")
    got = S.restore(con, apply=True, log_path=log)
    assert got["relinked"] == 1, got
    assert link_of(con) == ("active", SUB_WATCHED, "absent", S.RELINK_HOW), link_of(con)
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["hh"], NOW) == {"hh": "open_miss"}     # held: never served by the job
    assert con.execute("SELECT 1 FROM page_reread WHERE url=? AND done_at IS NULL", (SUB_WATCHED,)).fetchone()
    assert con.execute("SELECT restored_at FROM refresh_retirement WHERE deal_id='hh'").fetchone()[0]
    assert S.restore(con, apply=True, log_path=log)["candidates"] == 0      # nothing left to restore
    refresh.link(con)
    assert link_of(con)[1] == SUB_WATCHED
    S.undo(con, log)
    after = ([tuple(r) for r in con.execute("SELECT * FROM deals")],
             [tuple(r) for r in con.execute("SELECT * FROM deal_refresh")],
             [tuple(r) for r in con.execute("SELECT * FROM evidence ORDER BY url")],
             [tuple(r) for r in con.execute("SELECT * FROM meta WHERE k LIKE 'rej:%'")],
             [tuple(r) for r in con.execute("SELECT deal_id, retired_at, restored_at FROM refresh_retirement")],
             [tuple(r) for r in con.execute("SELECT url, needs_extract FROM page_watch ORDER BY url")])
    assert after == before, (before, after)
    assert S.restore(con)["by_outcome"] == {"relink": 1}     # a candidate again after the undo


def test_restore_job_leaves_a_gone_quote_and_an_owner_decision():
    con = fresh(sub_text="happiest hours\nwe are updating our specials\n" + "local wines. " * 40)
    _retire(con)
    assert S.restore(con)["by_outcome"] == {"quote_not_on_source_text": 1}
    assert S.restore(con, relink_unread=True)["by_outcome"] == {"quote_not_on_source_text": 1}
    con = fresh(sub_text=None)
    _retire(con)
    assert S.restore(con)["by_outcome"] == {"no_stored_text": 1}
    r = S.restore(con, relink_unread=True, apply=True, log_path=str(TMP / "ru.jsonl"))
    assert r["relinked"] == 1 and link_of(con) == ("active", SUB_WATCHED, "absent", S.RELINK_HOW), (r, link_of(con))
    con = fresh()
    _retire(con)
    con.execute("INSERT INTO deal_override (deal_id, status, reason, at) VALUES ('hh', 'unserved', 'owner', ?)", (NOW,))
    con.commit()
    assert S.restore(con)["by_outcome"] == {"owner_decision": 1}


def test_a_relinked_row_retires_on_its_source_after_two_absences_and_is_never_moved_back():
    con = fresh(sub_text=None)
    ds, offers, rows = decide(con)
    apply(con, ds, offers, rows)
    assert link_of(con)[3] == S.RELINK_HOW
    # the source page's own page-set reads leave it out twice (the home page's text is in hand and has its quote)
    con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES ('h0', ?, ?, ?, ?)",
                (zlib.compress(HOME_TEXT.encode()), len(HOME_TEXT), HOME, NOW))
    other = {"label": "Wine", "kind": "day_special", "deal_type": "special", "title": "Tuesday $30 wine bottles",
             "items": [{"name": "wine bottles", "price": 30}], "windows": [{"days": [1], "start": None, "end": None}],
             "quotes": ["tuesday $30 wine bottles"], "locations": []}
    for k, when in enumerate((LONG_AGO, NOW)):
        rws = P.page_rows(con, SUB_WATCHED)
        d = {x.get("deal_id"): x for x in P.reconcile(con, SUB_WATCHED, "node/1", [other], rws, when, {"node/1": None},
                                                      page_idx=P.page_index(P.page_blocks("<p>x</p>")),
                                                      source_check=S.checker(con, SUB_WATCHED, "node/1", None,
                                                                             NOW_DT.date()))}
        assert d["hh"]["action"] == ("absent" if k == 0 else "retire"), (k, d["hh"])
        res = {"deals": {"confirmed": {}, "expired": 0}}
        P.apply(con, SUB_WATCHED, "node/1", [other], [x for x in d.values() if x.get("deal_id")], raw=None,
                page_text="x", page_hash="h", now=when, today=TODAY, res=res, rows=rws)
        con.commit()
        if k == 0:
            refresh.link(con)       # the link stays on the source page while the clock runs
            assert link_of(con)[1] == SUB_WATCHED, link_of(con)
    assert link_of(con)[0] == "expired"


def test_held_text_freshness_reads_every_spelling():
    con = fresh()
    # the www. spelling's watch saw the page change after the snapshot: not the page as it reads now
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checked_at, changed_at, page_hash, norm_v) "
                "VALUES (?, 'venue', 'node/1', 'changed', 200, ?, ?, 'h2', 1)", (SUB, NOW, NOW))
    con.commit()
    assert siblings.held_text(con, SUB_WATCHED, siblings.since_iso()) is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} source-page tests passed")
