#!/usr/bin/env python3
"""graph_query (plan PR 29): the firewall's rules, the code-injected location bound, the ids-only contract, the
caps, and that a public server never offers it. Offline: a temp store filled through store.upsert_deal.

  .venv/bin/python tests/atlas/test_graph_query.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-graph-query-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import store  # noqa: E402
from dealfinder.atlas.graph import build as B, firewall as F, grammar as Q, query as GQ  # noqa: E402

T1 = "2026-12-01T00:00:00+00:00"
HERE = (40.7500, -73.9800)
OK = "SELECT n.offer_id FROM near_offer n"
HOG = ("SELECT a.offer_id FROM near_offer a, dish b, dish c, dish d, dish e "
       "GROUP BY a.offer_id, concat(b.dish_id, c.dish_id, d.dish_id, e.dish_id)")


def plant():
    con = store.connect()
    for vid, name, lat, lon in (("node/1", "Taco Uno", 40.7500, -73.9800), ("node/2", "Bar Dos", 40.7510, -73.9810),
                                ("node/9", "Far Away Grill", 40.9000, -73.5000)):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                    "addr, opening_hours) VALUES (?, ?, ?, 'restaurant', ?, ?, ?, 'https://x.example', 'osm', ?, "
                    "'1 Main St, New York, NY 10001', 'Mo-Su 00:00-24:00')", (vid, name, name.lower(), lat, lon,
                                                                            store.cell_of(lat, lon), T1))
    ids = {}
    for key, vid, title in (("taco", "node/1", "$2 tacos every day"), ("beer", "node/2", "$5 beer every day"),
                            ("far", "node/9", "$1 oysters every day"), ("held", "node/2", "Secret free shots")):
        ids[key] = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", "title": title,
                                           "deal_type": "price_point", "price": 2.0},
                                     {"basis": ["price_point"]},
                                     [{"url": f"https://x.example/{key}", "host": "x.example", "kind": "venue_site",
                                       "quote": title, "page_confirmed": 1}])
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at) VALUES (?, 'unserved', ?)", (ids["held"], T1))
    con.commit()
    assert B.build(parity="off")["swapped"]
    return ids


IDS = plant()


def refused(sql: str) -> str:
    try:
        F.check(sql)
    except F.Refused as e:
        return str(e)
    raise AssertionError(f"the firewall let through: {sql}")


def test_allows_the_grammar_and_examples():
    for _, sql in Q.EXAMPLES:
        F.check(sql)
    F.check(OK)
    F.check("WITH x AS (SELECT offer_id FROM near_offer) SELECT x.offer_id FROM x JOIN offer o ON o.offer_id = x.offer_id "
            "WHERE lower(o.title) LIKE '%taco%' ORDER BY o.price LIMIT 5")
    F.check("SELECT venue_id FROM near_venue UNION SELECT venue_id FROM near_offer")


def test_refuses():
    ev = str(TMP / "graph" / "evidence.db")
    cases = {
        "SELECT 1; SELECT 2": "one statement",
        "DELETE FROM offer": "only SELECT",
        "PRAGMA database_list": "only SELECT",
        f"ATTACH '{ev}' AS e": "only SELECT",
        "SELECT offer_id FROM offer": "near_offer",                       # no bound table
        "SELECT * FROM near_offer": "first column",
        "SELECT title FROM near_offer n JOIN offer o USING (offer_id)": "first column",
        f"SELECT offer_id FROM near_offer, read_csv('{ev}')": "table functions",
        f"SELECT offer_id FROM near_offer, '{ev}'": "unknown table",
        "SELECT offer_id FROM near_offer JOIN main.offer USING (offer_id)": "bare",
        "SELECT offer_id FROM near_offer JOIN held_offer USING (offer_id)": "unknown table",
        "SELECT offer_id FROM near_offer JOIN page USING (offer_id)": "unknown table",
        "SELECT offer_id FROM near_offer JOIN build_meta ON true": "unknown table",
        "SELECT offer_id FROM near_offer JOIN duckdb_settings() ON true": "table functions",
        "SELECT offer_id, read_text('x') FROM near_offer": "function",
        "SELECT offer_id, getenv('HOME') FROM near_offer": "function",
        "SELECT offer_id FROM near_offer WHERE regexp_matches(offer_id, 'a')": "function",
        "WITH RECURSIVE r AS (SELECT 1) SELECT offer_id FROM near_offer": "RECURSIVE",
        "WITH offer AS (SELECT * FROM near_offer) SELECT offer_id FROM offer": "CTE",
        "WITH near_offer AS (SELECT offer_id, venue_id FROM offer_at) SELECT offer_id FROM near_offer": "CTE",
        "SELECT offer_id FROM near_offer WHERE offer_id = ?": "PLACEHOLDER",
        "SELECT offer_id FROM near_offer WHERE offer_id = $1": "",
        "SELECT offer_id FROM near_offer " + "x" * Q.MAX_CHARS: "characters",
        "": "SELECT",
    }
    for sql, why in cases.items():
        msg = refused(sql)
        assert why.lower() in msg.lower(), (sql, msg)


def test_bound_and_ids_only():
    out = GQ.run("SELECT n.offer_id FROM near_offer n JOIN offer o ON o.offer_id = n.offer_id", *HERE, radius_m=2000)
    got = {d["id"] for d in out["deals"]}
    assert any(i and IDS["taco"].startswith(i[:8]) for i in got), got
    assert not any(i and IDS["far"].startswith(i[:8]) for i in got), "an offer outside the circle came back"
    assert out["trace"]["tier"] == "agent_query" and "near_offer" in out["trace"]["query_as_run"]
    assert out["trace"]["bound"]["venues"] == 2
    # ids-only: whatever the query selects beside the id is not returned; a forged id is not served
    out = GQ.run(f"SELECT '{IDS['far']}' AS offer_id FROM near_offer UNION SELECT '{IDS['held']}' FROM near_offer",
                 *HERE, radius_m=2000)
    assert out["deals"] == [] and out["trace"]["ids_selected_in_bound"] == 0
    # a held row is not in graph.db at all: a yes/no probe on its words finds nothing
    out = GQ.run("SELECT n.offer_id FROM near_offer n JOIN offer o ON o.offer_id = n.offer_id "
                 "WHERE lower(o.title) LIKE '%secret%'", *HERE, radius_m=2000)
    assert out["trace"]["ids_selected_in_bound"] == 0
    # venue ids stand for the offers there
    out = GQ.run("SELECT venue_id FROM near_venue WHERE distance_m < 50", *HERE, radius_m=2000)
    assert out["trace"]["ids_selected_in_bound"] == 1


def test_find_mode_serves_every_selected_id():
    """(review of #210) The selection is served in find mode: every selected id that is servable now, each with its
    time status, including rows an open ask would hide (another day, a restricted audience); a row ended since the
    build is dropped (the staleness rule), and nothing outside the selection comes back."""
    con = store.connect()
    extra = {}
    for key, title, days in (("sat", "Saturday brunch: $3 mimosas (reg $9)", [5]),
                             ("mil", "15% off for military with ID, daily", None),
                             ("gone", "$1 wings Monday (reg $2)", [0])):
        extra[key] = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/1", "trust": "confirmed", "title": title,
                                             "deal_type": "percent_off" if key == "mil" else "price_point",
                                             "price": 3.0, "regular_price": 9.0, "days": days},
                                       {"basis": ["below_regular"], **({"audience": ["military"]} if key == "mil" else {})},
                                       [{"url": f"https://x.example/{key}", "host": "x.example", "kind": "venue_site",
                                         "quote": title, "page_confirmed": 1}])
    con.commit()
    assert B.build(parity="off")["swapped"]
    con.execute("UPDATE deals SET status = 'expired' WHERE deal_id = ?", (extra["gone"],))     # ended since the build
    con.commit()
    sql = "SELECT n.offer_id FROM near_offer n WHERE n.venue_id = 'node/1'"
    import datetime as dt
    d = dt.date.today() + dt.timedelta(days=1)
    while d.weekday() != 2:                       # the next Wednesday: the engine answers for about now only
        d += dt.timedelta(days=1)
    out = GQ.run(sql, *HERE, radius_m=2000, at=f"{d.isoformat()}T12:00", limit=25)
    got = {d["id"][:8]: d for d in out["deals"]}
    for k in ("sat", "mil"):
        assert extra[k][:8] in got, (k, list(got))
        assert (got[extra[k][:8]].get("when") or {}).get("status"), got[extra[k][:8]]
    assert extra["gone"][:8] not in got and IDS["beer"][:8] not in got
    assert out["mode"] == "find" and out["servable_selected"] == len(out["deals"])


def test_bound_cuts_every_read():
    """Finding 4 (red team): the bound limits what a query can READ, not only the rows it returns. The far venue,
    its offer and its cell are invisible even inside EXISTS or a LIMIT expression."""
    for probe in ("SELECT n.offer_id FROM near_offer n WHERE EXISTS (SELECT 1 FROM venue WHERE venue_id = 'node/9')",
                  "SELECT n.offer_id FROM near_offer n WHERE (SELECT count(*) FROM offer) > (SELECT count(*) FROM near_offer)",
                  "SELECT n.offer_id FROM near_offer n WHERE (SELECT count(*) FROM offer_at) > (SELECT count(*) FROM near_offer)",
                  "SELECT n.offer_id FROM near_offer n WHERE EXISTS (SELECT 1 FROM evidence WHERE url LIKE '%far%')",
                  "SELECT n.offer_id FROM near_offer n LIMIT (SELECT count(*) FROM venue) - (SELECT count(*) FROM near_venue)"):
        out = GQ.select_ids(probe, *HERE, radius_m=2000)
        assert out["ids_returned"] == 0, (probe, out)
    out = GQ.select_ids("SELECT n.offer_id FROM near_offer n WHERE EXISTS (SELECT 1 FROM dish)", *HERE, radius_m=2000)
    assert out["ids_returned"] == out["bound"]["offers"], "the dish vocabulary is whole"


def test_worker_is_killed_past_the_caps():
    from dealfinder.atlas.graph import worker as W
    slow = ("SELECT a.offer_id FROM near_offer a, dish b, dish c, dish d, dish e "
            "WHERE substr(concat(b.dish_id, c.dish_id, d.dish_id, e.dish_id), 3, 4) = 'zz'")
    real_t, real_m = Q.TIMEOUT_S, W.MEM_LIMIT_MB
    try:
        Q.TIMEOUT_S = 0.2                 # the parent's deadline only: the worker's own soft stop stays at 3 s
        t = time.monotonic()
        try:
            GQ.select_ids(slow, *HERE, radius_m=2000)
        except F.Refused as e:
            assert "longer than" in str(e), e
        else:
            raise AssertionError("the worker was not stopped")
        assert time.monotonic() - t < 2.5, "killed by the parent, not stopped by the worker's own timer"
        Q.TIMEOUT_S = real_t
        W.MEM_LIMIT_MB = 1                # any worker is over 1 MB: killed at the first memory check
        try:
            GQ.select_ids(slow, *HERE, radius_m=2000)
        except F.Refused as e:
            assert "memory" in str(e), e
        else:
            raise AssertionError("the memory limit did not stop the worker")
    finally:
        Q.TIMEOUT_S, W.MEM_LIMIT_MB = real_t, real_m
    o = GQ.select_ids(OK, *HERE, radius_m=2000)
    assert o["ids_returned"] == o["bound"]["offers"] > 0, "a fresh worker answers the next query"


def test_caps():
    try:
        GQ.run("SELECT a.offer_id FROM near_offer a, dish b, dish c, dish d, dish e "
               "WHERE substr(concat(b.dish_id, c.dish_id, d.dish_id, e.dish_id), 3, 4) = 'zz'",
               *HERE, radius_m=2000)
    except F.Refused as e:
        assert "longer than" in str(e), e
    else:
        raise AssertionError("a query past the time cap ran to the end")
    try:
        GQ.run(OK, *HERE, radius_m=GQ.MAX_RADIUS_M * 2)
    except F.Refused as e:
        assert "25 miles" in str(e)
    else:
        raise AssertionError("a radius past 25 miles was accepted")


def test_public_server_never_offers_it():
    code = ("import os, sys; os.environ['DEALFINDER_PUBLIC']='1'; os.environ['ATLAS_GRAPH_QUERY']='1'; sys.path.insert(0, sys.argv[1]);"
            "from dealfinder import tools as T, mcp_server as M;"
            "names = {t.name for t in M.mcp._tool_manager.list_tools()};"
            "assert 'graph_query' not in names and 'graph_query' not in T.callable_names(True), names;"
            "print('ok')")
    r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True,
                       env={**os.environ, "DEALFINDER_PUBLIC": "1"})
    assert r.stdout.strip().endswith("ok"), r.stderr[-800:]
    from dealfinder import tools as T
    assert "graph_query" not in T.callable_names(False), "off by default"
    os.environ["ATLAS_GRAPH_QUERY"] = "1"
    try:
        assert "graph_query" in T.callable_names(False) and "graph_query" not in T.callable_names(True)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from dealfinder import mcp_server as M;"
                "assert 'graph_query' in {t.name for t in M.mcp._tool_manager.list_tools()}; print('ok')")
        r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True,
                           env={k: v for k, v in os.environ.items() if k != "DEALFINDER_PUBLIC"})
        assert r.stdout.strip().endswith("ok"), r.stderr[-800:]
    finally:
        os.environ.pop("ATLAS_GRAPH_QUERY", None)


def test_red_team_2026_12_09():
    """Attacks that worked on the first cut (board, topic graph-build): each must now be refused or harmless."""
    # 1. a run-time error quoted a stored value: any column of any row, outside the circle, came back in the message
    for sql in ("SELECT n.offer_id FROM near_offer n WHERE CAST((SELECT max(title) FROM offer) AS INT) = 1",
                "SELECT n.offer_id FROM near_offer n WHERE CAST((SELECT max(name) FROM venue) AS DATE) IS NULL",
                "SELECT n.offer_id FROM near_offer n WHERE json_extract((SELECT max(quote) FROM evidence), '$.a') "
                "IS NULL"):
        try:
            GQ.run(sql, *HERE, radius_m=2000)
        except F.Refused as e:
            for word in ("tacos", "oysters", "beer", "Far Away", "Taco Uno", "Bar Dos"):
                assert word.lower() not in str(e).lower(), (sql, str(e))
            assert "not shown" in str(e), str(e)
        else:
            raise AssertionError(f"expected a run-time error: {sql}")
    # schema errors still teach (they hold only the query's words)
    try:
        GQ.run("SELECT n.offer_id FROM near_offer n WHERE n.nope = 1", *HERE, radius_m=2000)
    except F.Refused as e:
        assert "nope" in str(e), e
    # 2. one scalar call is not interruptible: nested replace() or a chain of x || x built a multi-GB string and ran
    #    for minutes at ~10 GB resident, far past the 3 s cap
    bomb = "(SELECT max(quote) FROM evidence)"
    for _ in range(6):
        bomb = f"replace({bomb}, 'a', '{'a' * 50}')"
    assert "replace" in refused(f"SELECT n.offer_id FROM near_offer n WHERE length({bomb}) > 0")
    assert "replace" in refused("SELECT n.offer_id FROM near_offer n JOIN offer o USING (offer_id) "
                                "WHERE replace(o.title, 'a', o.title) = ''")
    ctes = ["c0 AS (SELECT max(quote) AS x FROM evidence)"] + [f"c{i} AS (SELECT x || x AS x FROM c{i - 1})"
                                                                for i in range(1, 21)]
    assert "concat" in refused(f"WITH {', '.join(ctes)} SELECT n.offer_id FROM near_offer n, c20 WHERE length(c20.x) > 0")
    assert "concat" in refused("SELECT n.offer_id FROM near_offer n, offer o WHERE length(concat(" +
                               ", ".join(["o.title"] * 9) + ")) > 0")
    F.check("SELECT n.offer_id FROM near_offer n JOIN offer o USING (offer_id) "
            "WHERE replace(o.title, '-', ' ') LIKE '%' || 'happy hour' || '%'")
    # 3. a cross join's hash table or sort reached 3-4 GB inside 3 s: the buffer pool is capped, the error says so
    from dealfinder.atlas.graph import conn as C
    assert C.QUERY_CONFIG["memory_limit"] and C.QUERY_CONFIG["temp_directory"] == ""


def test_a_runaway_query_is_stopped_in_the_public_servers_sandbox():
    """By our own watch (worker.Limit): DuckDB's 1 GB cap answers in the same words, later."""
    if sys.platform != "darwin":
        return
    code = f"""
from dealfinder.atlas.graph import firewall as F, query as GQ, worker as W
print(GQ.select_ids({OK!r}, *{HERE}, radius_m=2000)["ids_returned"] > 0, flush=True)
try:
    GQ.select_ids({HOG!r}, *{HERE}, radius_m=2000)
except F.Refused as e:
    print(type(e.__context__).__name__, e)
print(GQ.select_ids({OK!r}, *{HERE}, radius_m=2000)["ids_returned"] > 0)
W.pool().close()
"""
    data = Path(os.path.realpath(TMP))
    params = {"REPO": ROOT, "VENV": Path(sys.executable).parent.parent, "DATA": data, "TMP": data, "HOME_DIR": "/var/empty",
              "PY_PREFIX": os.path.realpath(sys.base_prefix)}
    r = subprocess.run(["/usr/bin/sandbox-exec", "-f", str(ROOT / "ops/atlas-public.sb"), *(x for k, v in params.items() for x in ("-D", f"{k}={v}")),
                        sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT,
                       env={**os.environ, "DEALFINDER_ATLAS_DB": str(data / "atlas.db"), "DEALFINDER_GRAPH_DIR": str(data / "graph"),
                            "TMPDIR": str(data), "PYTHONDONTWRITEBYTECODE": "1", "ATLAS_GRAPH_QUERY_MEM_MB": "300"})
    got = r.stdout.splitlines()
    assert got[::2] == ["True", "True"] and got[1].startswith("Limit ") and "too much memory" in got[1], (r.stdout, r.stderr[-1500:])


def test_red_team_2026_12_09_second_pass():
    """Second pass on the worker pool (board, topic graph-build)."""
    import threading
    import time
    from dealfinder.atlas.graph import worker as W
    # 1. every worker in use killed while others wait: the waiters used to block in idle.get() forever (a killed
    #    worker is never put back and nothing woke them); seen with the default 1.5 GB limit after two queries that
    #    left the workers holding ~1.2 GB, then 6 at once
    real_m, real_pool = W.MEM_LIMIT_MB, W._POOL
    W._POOL = W.Pool(size=2)
    done = []
    try:
        W.MEM_LIMIT_MB = 1                      # every query is killed at the first memory check
        ths = [threading.Thread(target=lambda: done.append(refused_run(OK)), daemon=True) for _ in range(5)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(30)
        assert not any(t.is_alive() for t in ths), "a request waited forever for a worker that had been killed"
        assert len(done) == 5 and all("memory" in m or "busy" in m for m in done), done
        assert W._POOL.made == 0
    finally:
        W.MEM_LIMIT_MB = real_m
        W._POOL.close()
        W._POOL = real_pool
    # 2. the wait for a worker is capped: a request behind slow ones is told the tool is busy, not held for minutes
    real_ask, real_wait = W._Worker.ask, W.QUEUE_WAIT_S
    W._POOL = W.Pool(size=1)
    W.QUEUE_WAIT_S = 0.3
    W._Worker.ask = lambda self, job: (time.sleep(1.0), {"rows": []})[1]
    out = []
    try:
        ths = [threading.Thread(target=lambda: out.append(refused_run(OK)), daemon=True) for _ in range(3)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(10)
        assert any("busy" in m for m in out), out
    finally:
        W._Worker.ask, W.QUEUE_WAIT_S = real_ask, real_wait
        W._POOL.close()
        W._POOL = real_pool
    # 3. PIVOT runs a query while binding and makes stored values into column names: refused
    assert "PIVOT" in refused("SELECT n.offer_id FROM near_offer n, (PIVOT offer ON title USING count(*)) p")
    o = GQ.select_ids(OK, *HERE, radius_m=2000)
    assert o["ids_returned"] == o["bound"]["offers"] > 0, "the shared pool still answers"


def refused_run(sql: str) -> str:
    try:
        GQ.select_ids(sql, *HERE, radius_m=2000)
    except F.Refused as e:
        return str(e)
    return "ok"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
