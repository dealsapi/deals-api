#!/usr/bin/env python3
"""A replayable page-set log (2026-11-30; atlas/page_set.py read_page's log entry, atlas/page_set_replay.py `--log`,
`jobs page-set-replay --log`; docs/DECISIONS.md "A replayable page-set log").

Offline (a socket guard), invented venue, temp DBs, fixed dates; the model is never called (fake answers).

    .venv/bin/python tests/atlas/test_page_set_replay_log.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_pslog_"))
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
from dealfinder.atlas import discover, page_set as P, page_set_replay as R, refresh, store  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
discover._extract_rows = lambda *a, **k: ([], {"cost_usd": 0.0})
refresh.ask_verdicts = lambda *a, **k: (None, {"cost_usd": 0.0})
P.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be asked"))

URL = "https://lantern.test/specials"
NOW = "2031-03-10T15:00:00+00:00"
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar and wood-fired flatbreads. Walk-ins "
        "welcome at the bar; groups of eight or more please call ahead.</p><p>Private events: the back room seats "
        "forty, with a dedicated host and a custom menu.</p>")
PAGE = ("<html><body><main><h1>The Brass Lantern</h1><h2>Happy Hour</h2><p>Monday - Thursday 4pm - 6pm</p>"
        "<p>$5 drafts, $7 margaritas</p><h2>Specials</h2><p>Taco tuesday $2 tacos 5pm - 9pm</p>" + FILL +
        "</main></body></html>")
HH = {"label": "$5 drafts and $7 margaritas", "kind": "happy_hour", "deal_type": "happy_hour",
      "items": [{"name": "drafts", "price": 5, "regular_price": None},
                {"name": "margaritas", "price": 7, "regular_price": None}],
      "windows": [{"days": [0, 1, 2, 3], "start": "16:00", "end": "18:00"}], "valid_from": None, "valid_to": None,
      "gates": [], "conditions": None, "locations": [],
      "quotes": ["happy hour", "monday - thursday 4pm - 6pm", "$5 drafts, $7 margaritas"]}
TACO = {"label": "$2 tacos", "kind": "day_special", "deal_type": "price_point",
        "items": [{"name": "tacos", "price": 2, "regular_price": None}],
        "windows": [{"days": [1], "start": "17:00", "end": "21:00"}], "valid_from": None, "valid_to": None,
        "gates": [], "conditions": None, "locations": [], "quotes": ["taco tuesday $2 tacos 5pm - 9pm"]}
_n = [0]


def fresh(name=None):
    _n[0] += 1
    store.DB = TMP / (name or f"atlas{_n[0]}.db")
    store.DB.parent.mkdir(parents=True, exist_ok=True)
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Brass Lantern', 'brass lantern', 'bar', 40.7845, -73.9775, ?, 'https://lantern.test/', "
                "'442 Amsterdam Ave', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES ('hh', 'venue', 'node/1', '$5 drafts and $7 "
                "margaritas, Mon-Thu 4-6pm', ?, 'happy_hour', '[0, 1, 2, 3]', '16:00', '18:00', 'confirmed', 'active', "
                "'2031-03-01', '2031-03-01', '2031-03-01')", (json.dumps([{"name": "drafts", "price": 5},
                                                                         {"name": "margaritas", "price": 7}]),))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('hh', ?, 'lantern.test', 'venue_site', '$5 drafts, $7 margaritas', 1, '2031-03-01')", (URL,))
    con.execute("INSERT INTO page_watch (url, owner, page_hash) VALUES (?, 'node/1', 'h1')", (URL,))
    con.commit()
    return con


def copy_of(con, name):
    dst = TMP / name
    if dst.exists():
        dst.unlink()
    con.commit()
    con.execute("VACUUM INTO ?", (str(dst),))
    return dst


def open_at(path):
    store.DB = Path(path)
    os.environ["DEALFINDER_ATLAS_DB"] = str(path)
    lf.CACHE.clear()
    return store.connect()


def asker_of(answer):
    calls = []

    def asker(venue, url, part, today, note):
        calls.append(part)
        return json.loads(json.dumps(answer)), {"cost_usd": 0.0}
    return asker, calls


def state(con):
    return ([tuple(r) for r in con.execute("SELECT deal_id, status, title, items, days, start_time, end_time FROM deals "
                                           "ORDER BY deal_id")],
            [tuple(r) for r in con.execute("SELECT deal_id, verdict FROM deal_refresh ORDER BY deal_id")])


def morning(con, log):
    """The morning read on `con`: the page body kept (page_raw), one page-set read with a fake model, logged."""
    os.environ["ATLAS_PAGE_SET_LOG"] = str(log)
    try:
        P.save_raw(con, URL, "node/1", PAGE, "h1", NOW)
        asker, calls = asker_of({"offers": [HH, TACO]})
        r = P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(NOW), now=NOW,
                        page_hash="h1", res=R._new_res(), asker=asker)
        con.commit()
    finally:
        os.environ["ATLAS_PAGE_SET_LOG"] = "0"
    return r, calls


def test_the_log_carries_what_a_replay_needs_and_the_read_is_unchanged():
    con = fresh()
    pre = copy_of(con, "pre1.db")
    log = TMP / "log1.jsonl"
    r, calls = morning(con, log)
    assert r.get("counts") and calls, r
    e = [json.loads(x) for x in open(log)][-1]
    assert e["status"] == "ok" and e["today"] == "2031-03-10" and e["skip_ids"] == [], e.keys()
    assert e["raw_sha256"] == R._th(PAGE) and e["raw_bytes"] == len(PAGE)
    assert [p["part_hash"] for p in e["parts"]] == [R._th(c) for c in calls]
    assert e["parts"][0]["answer"] == {"offers": [HH, TACO]}, "the answer is logged exactly as the model gave it"
    # the same read without the log (ATLAS_PAGE_SET_LOG=0) ends in the same store: the record changes nothing
    con2 = open_at(pre)
    P.save_raw(con2, URL, "node/1", PAGE, "h1", NOW)
    asker, _c = asker_of({"offers": [HH, TACO]})
    P.read_page(con2, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(NOW), now=NOW,
                page_hash="h1", res=R._new_res(), asker=asker)
    con2.commit()
    assert state(con2) == state(open_at(TMP / f"atlas{_n[0]}.db"))


def test_a_morning_log_replays_onto_a_copy_with_no_model_and_no_fetch():
    con = fresh()
    pre = copy_of(con, "pre2.db")
    log = TMP / "log2.jsonl"
    morning(con, log)
    after = state(con)
    post = copy_of(con, "post2.db")             # (a copy taken after the morning: its page_raw has the bodies)
    # onto the pre-morning copy, the bodies read from the post-morning copy (read-only)
    c = open_at(pre)
    dry = R.run(c, None, apply=False, log_file=str(log), raw_db=str(post))
    assert dry["outcomes"] == {"dry_run": 1} and dry["log"]["replayable_entries"] == 1, dry
    s = R.run(c, None, apply=True, log_file=str(log), raw_db=str(post))
    assert s["outcomes"] == {"replayed": 1}, s
    got = state(c)
    assert got[0] == after[0], (got[0], after[0])          # the same rows, with the same terms, as the morning wrote
    # no body (no --raw-db, the pre copy's page_raw lacks it): nothing is decided
    pre3 = copy_of(open_at(TMP / "pre2.db"), "pre3.db")
    c3 = open_at(pre3)
    c3.execute("DELETE FROM page_raw")
    c3.commit()
    for f in Path(P.bodies_dir(str(log))).glob("*.html.gz"):     # (review of #95) nor the body kept beside the log
        f.unlink()
    s3 = R.run(c3, None, apply=True, log_file=str(log))
    assert s3["outcomes"] == {"skipped:raw_missing": 1}, s3
    # a body that is another version (sha256 differs): not this read's
    con4 = open_at(post)
    con4.execute("UPDATE page_raw SET raw=?", (__import__("zlib").compress((PAGE + "<p>new</p>").encode()),))
    con4.commit()
    assert R.run(open_at(pre3), None, apply=False, log_file=str(log), raw_db=str(post))["outcomes"] == \
        {"skipped:raw_missing": 1}


def test_old_log_lines_and_error_reads_are_left_out_and_counted():
    log = TMP / "log3.jsonl"
    with open(log, "w") as f:
        f.write(json.dumps({"at": NOW, "url": URL, "offers": [], "decisions": []}) + "\n")      # an 11-30 line
        f.write(json.dumps({"at": NOW, "url": URL, "status": "error", "parts": [], "raw_sha256": "x",
                            "today": "2031-03-10"}) + "\n")
        f.write("not json\n")
    entries, why = R.log_entries(str(log))
    assert entries == [] and why == {"not_replayable_log": 1, "error_read": 1, "unreadable_line": 1}, why


def test_a_page_decided_since_the_logged_read_is_skipped():
    con = fresh()
    log = TMP / "log4.jsonl"
    morning(con, log)
    post = copy_of(con, "post4.db")
    c = open_at(post)                            # replaying onto the store the morning already wrote, later on:
    from dealfinder.atlas import writer
    writer.log_change(c, "hh", "rewritten", "refresh", None, None, URL, reason="a later read",
                      at="2031-03-10T23:00:00+00:00")
    c.commit()
    s = R.run(c, None, apply=False, log_file=str(log))
    assert s["outcomes"] == {"skipped:newer_decision:row_changed_since": 1}, s


def test_the_job_refuses_the_live_file_unless_allowed():
    live = TMP / "data" / "atlas.db"
    live.parent.mkdir(exist_ok=True)
    con = fresh("data/atlas.db")
    con.commit()
    log = TMP / "log5.jsonl"
    log.write_text("")
    from dealfinder.atlas import jobs
    try:
        jobs.main(["page-set-replay", "--log", str(log), "--dry-run"])
        raise AssertionError("the live file was not refused")
    except SystemExit as ex:
        assert "live store" in str(ex), ex
    assert jobs.main(["page-set-replay", "--log", str(log), "--dry-run", "--allow-live"]) == 0


def test_review95_the_recorder_passes_answers_and_exceptions_through_untouched():
    """The wrapper read_page puts around the asker returns the very objects the asker returned, and an exception the
    asker raises reaches the caller as the same exception (the usage-limit path, a timeout); the record is a copy."""
    con = fresh()
    seen = {}
    orig_read = P.read
    sentinel_meta = {"cost_usd": 0.0, "error": None}
    answer = {"offers": [HH]}

    def spy_read(venue, url, blocks, today, keep_quotes=(), room=None, spend=None, asker=None):
        got, m = asker(venue, url, "part one", today, "")
        seen["same"] = got is answer and m is sentinel_meta
        got["offers"].append({"mutated": True})       # the cleaner downstream must not change the record
        try:
            asker(venue, url, "boom", today, "")
        except RuntimeError as ex:
            seen["exc"] = str(ex)
        return None, {"error": "stop here"}

    def asker(venue, url, part, today, note):
        if part == "boom":
            raise RuntimeError("usage_limit: stub")
        return answer, sentinel_meta
    os.environ["ATLAS_PAGE_SET_LOG"] = str(TMP / "log6.jsonl")
    try:
        P.read = spy_read
        P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(NOW), now=NOW,
                    page_hash="h1", res=R._new_res(), asker=asker)
    finally:
        P.read = orig_read
        os.environ["ATLAS_PAGE_SET_LOG"] = "0"
    assert seen == {"same": True, "exc": "usage_limit: stub"}, seen
    e = [json.loads(x) for x in open(TMP / "log6.jsonl")][-1]
    assert e["status"] == "error" and e["parts"][0]["answer"] == {"offers": [HH]}, e["parts"]


def test_review95_a_logging_failure_never_reaches_the_read():
    """An entry json cannot write, or a log path that cannot be written (a full disk), changes nothing: log_read never
    raises, and the read ends in the same store as with the log off."""
    loop = {}
    loop["self"] = loop
    os.environ["ATLAS_PAGE_SET_LOG"] = "/dev/null/no/such/dir/log.jsonl"
    try:
        P.log_read({"x": loop})                      # circular: json raises ValueError
        P.log_read({("tuple", "key"): 1})            # json raises TypeError
        P.log_body("<p>x</p>", R._th("<p>x</p>"))
        con = fresh()
        pre = copy_of(con, "pre7.db")
        asker, _c = asker_of({"offers": [HH, TACO]})
        P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(NOW), now=NOW,
                    page_hash="h1", res=R._new_res(), asker=asker)
        con.commit()
        after = state(con)
    finally:
        os.environ["ATLAS_PAGE_SET_LOG"] = "0"
    con2 = open_at(pre)
    asker, _c = asker_of({"offers": [HH, TACO]})
    P.read_page(con2, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(NOW), now=NOW,
                page_hash="h1", res=R._new_res(), asker=asker)
    con2.commit()
    assert state(con2) == after


def _writer(path, n, size, tag):
    os.environ["ATLAS_PAGE_SET_LOG"] = path
    for i in range(n):
        P.log_read({"tag": tag, "i": i, "pad": "x" * size})


def test_review95_parallel_writers_never_interleave_lines():
    import multiprocessing as mp
    path = str(TMP / "log8.jsonl")
    ctx = mp.get_context("fork")
    ps = [ctx.Process(target=_writer, args=(path, 40, 70_000 + k * 1000, k)) for k in range(6)]
    for p in ps:
        p.start()
    for p in ps:
        p.join()
    lines = open(path).read().split("\n")[:-1]
    got = [json.loads(x) for x in lines]                 # every line is one whole entry
    assert len(got) == 240 and {(e["tag"], e["i"]) for e in got} == {(k, i) for k in range(6) for i in range(40)}


def test_review95_bodies_kept_beside_the_log_and_as_read_matches_the_morning():
    """The refresh prunes page_raw for every page it decided, so the body is kept beside the log; a replay finds it
    there with no page_raw anywhere. --as-read decides each logged read as the read it was: a first absence the
    morning made is made again (a default replay never newly holds a row)."""
    con = fresh()
    first = TMP / "log9a.jsonl"
    morning(con, first)                               # day 1: both offers
    con.execute("DELETE FROM page_raw")
    con.commit()
    pre = copy_of(con, "pre9.db")
    log = TMP / "log9.jsonl"
    os.environ["ATLAS_PAGE_SET_LOG"] = str(log)
    day2 = "2031-03-11T15:00:00+00:00"
    try:
        asker, _c = asker_of({"offers": [TACO]})      # day 2: the happy hour left out
        P.read_page(con, {"url": URL, "owner": "node/1"}, PAGE, today_dt=datetime.fromisoformat(day2), now=day2,
                    page_hash="h2", res=R._new_res(), asker=asker)
        con.commit()
    finally:
        os.environ["ATLAS_PAGE_SET_LOG"] = "0"
    morning_state = state(con)
    assert ("hh", "absent") in morning_state[1], morning_state[1]
    bodies = Path(P.bodies_dir(str(log)))
    assert (bodies / f"{R._th(PAGE)}.html.gz").exists()
    c = open_at(pre)
    assert c.execute("SELECT COUNT(*) FROM page_raw").fetchone()[0] == 0
    s = R.run(c, None, apply=True, log_file=str(log))
    assert s["outcomes"] == {"replayed": 1}, s
    assert ("hh", "absent") not in state(c)[1], "a default replay never newly holds"
    pre2 = copy_of(open_at(pre), "pre9b.db")
    c2 = open_at(pre2)
    s = R.run(c2, None, apply=True, log_file=str(log), as_read=True)
    assert s["outcomes"] == {"replayed": 1}, s
    assert state(c2) == morning_state, (state(c2), morning_state)
    s = R.run(c2, None, apply=True, log_file=str(log), as_read=True)
    assert s["outcomes"] == {"skipped:applied_as_read": 1}, s
    assert state(c2) == morning_state
    # with the body file gone too: raw_missing
    for f in bodies.glob("*.html.gz"):
        f.unlink()
    assert R.run(open_at(pre), None, apply=False, log_file=str(log))["outcomes"] == {"skipped:raw_missing": 1}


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
