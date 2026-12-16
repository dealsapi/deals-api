#!/usr/bin/env python3
"""locate, the `here` handle and the location ladder (dealfinder/here.py, public.locate, MCP deals_near; plan PR 17).
Offline: the fixtures and stubs of test_search.py (a temp graph DB, no network, no model).

  .venv/bin/python tests/atlas/test_locate.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_search as T  # noqa: E402

from dealfinder import here as H, public as V  # noqa: E402

PT = (35.4000, -97.5000)
AT = T.on_weekday(PT, 1, 17)
V_A = T.venue(PT, 100, 0, "Here Tavern", amenity="bar", website="https://heretavern.example")
ID_A = T.deal(V_A, "$5 drafts and $6 wings", start="15:00", end="19:00", items=[{"name": "drafts", "price": 5}])
T.con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at, page_checked) VALUES (?, 'confirmed', ?, ?)",
              (ID_A, T.store.now_iso(), T.store.now_iso()))
T.con.commit()


def err(fn, *a, **k) -> str:
    try:
        fn(*a, **k)
    except (ValueError, V.BadInput) as e:
        return str(e)
    raise AssertionError("no error")


def test_here_handle_is_signed_stateless_and_expires():
    h = H.issue(PT[0], PT[1], "Testville")
    assert H.read(h) == {"lat": PT[0], "lon": PT[1], "label": "Testville"}
    pre, payload, sig = h.split(".")
    assert "not a handle this server issued" in err(H.read, f"{pre}.{payload}.{'A' * len(sig)}")
    assert "expired" in err(H.read, h, now=time.time() + H.HERE_TTL_S + 5) and "30 minutes" in err(H.read, h, now=time.time() + 99999)
    assert "not a handle" in err(H.read, "abc") and "not a handle" in err(H.read, None)
    assert H.HERE_TTL_S == 1800


def test_locate_gives_a_handle_and_what_is_around():
    r = V.locate(lat=PT[0], lon=PT[1])
    assert H.read(r["here"])["lat"] == PT[0] and r["expires_in_s"] == 1800
    assert r["around"]["offers"] >= 1 and r["around"]["radius_mi"] == 3 and "coverage" in r
    assert "ask them" in err(V.locate)


def test_deals_near_takes_the_handle_and_pages_with_it():
    h = V.locate(lat=PT[0], lon=PT[1])["here"]
    a = V.deals_near_v2(near={"here": h}, at=AT, limit=1)
    b = V.deals_near_v2(near={"lat": PT[0], "lon": PT[1]}, at=AT, limit=1)
    assert [d["id"] for d in a["deals"]] == [d["id"] for d in b["deals"]] == [ID_A]
    assert a["trace"]["location_source"] == "here handle" and b["trace"]["location_source"] == "near"
    if a.get("next"):
        assert a["next"]["near"] == {"here": h}
    assert "expired" in err(V.deals_near_v2, near={"here": H.issue(PT[0], PT[1], now=time.time() - 4000)})


def test_client_hint_and_elicitation_ladder():
    """Step 2: the client's own coarse hint is used when near is missing, labelled approximate. Step 3: a client that
    declared elicitation is asked for a typed place. Otherwise the tool error tells the agent to ask the user."""
    r = V.deals_near_v2(at=AT, hint={"latitude": PT[0], "longitude": PT[1], "city": "Testville"})
    assert r["trace"]["location_source"] == "client hint (approximate)" and ID_A in [d["id"] for d in r["deals"]]
    assert V.client_hint_near({"city": "Boise", "region": "ID"}) == {"place": "Boise, ID"}
    assert V.client_hint_near({"latitude": "x"}) is None and V.client_hint_near(None) is None
    from dealfinder import mcp_server as M
    meta = SimpleNamespace(model_extra={M.HINT_KEY: {"latitude": PT[0], "longitude": PT[1]}})
    assert M._client_hint(SimpleNamespace(request_context=SimpleNamespace(meta=meta)))["latitude"] == PT[0]

    class Ctx:
        client_capabilities = SimpleNamespace(elicitation=SimpleNamespace())
        request_context = SimpleNamespace(meta=None)

        async def elicit(self, message, schema):
            assert "Where are you" in message
            return SimpleNamespace(action="accept", data=schema(place="Testville"))

    real = V.resolve_place
    V.resolve_place = lambda *a, **k: (PT[0], PT[1], "Testville")
    try:
        r = asyncio.run(M.deals_near(at=AT, ctx=Ctx()))
    finally:
        V.resolve_place = real
    body = json.loads(r.content[0].text)
    assert not r.is_error and body["trace"]["location_source"] == "asked the user (elicitation)"

    class NoElicit(Ctx):
        client_capabilities = SimpleNamespace(elicitation=None)
    r = asyncio.run(M.deals_near(at=AT, ctx=NoElicit()))
    assert r.is_error and "Ask the user" in r.content[0].text


def test_handle_and_place_text_are_never_logged():
    h = V.locate(lat=PT[0], lon=PT[1])["here"]
    V.deals_near_v2(near={"here": h}, at=AT)
    from dealfinder.atlas import search as S
    S.flush_writes()
    con = T.store.connect()
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        cols = [c[1] for c in con.execute(f"PRAGMA table_info({name})")]
        for c in cols:
            hit = con.execute(f"SELECT COUNT(*) FROM {name} WHERE CAST({c} AS TEXT) LIKE ?", (f"%{h[:20]}%",)).fetchone()[0]
            assert hit == 0, (name, c)
    rows = con.execute("SELECT * FROM requests ORDER BY rowid DESC LIMIT 5").fetchall() if \
        con.execute("SELECT name FROM sqlite_master WHERE name='requests'").fetchone() else []
    for r in rows:
        for v in r:
            if isinstance(v, float) and abs(v) > 1:
                assert round(v, 2) == v, r                          # coordinates kept to 2 decimals, as before


def test_public_mode_resolves_places_offline_only():
    for env in ({"DEALFINDER_PUBLIC": "1"}, {"DEALFINDER_PUBLIC": "1", "DEALFINDER_LLM_BACKGROUND": "1"}):
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            assert V.geocoding_enabled() is False, env
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert V.geocoding_enabled() is True


def test_locate_tool_is_listed_and_answers():
    from dealfinder import mcp_server as M
    names = [t.name for t in asyncio.run(M.mcp.list_tools())]
    assert "locate" in names
    r = asyncio.run(M.mcp.call_tool("locate", {"lat": PT[0], "lon": PT[1]}))
    assert not r.is_error and json.loads(r.content[0].text)["here"].startswith("h1.")
    bad = asyncio.run(M.mcp.call_tool("locate", {}))
    assert bad.is_error and "ask them" in bad.content[0].text


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", n, "->", type(e).__name__, str(e)[:400])
            traceback.print_exc(limit=4)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
