"""The one tool registry (dealfinder/tools.py; plan PR 11): MCP tools/list, OpenAPI 3.1 and /tools.json are generated
from it and cannot drift apart, locally and in public mode.

    .venv/bin/python tests/test_tool_registry.py

No network, no model; the Atlas graph is a throwaway file.
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="tool_registry_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder import tools as T  # noqa: E402


def _walk(x, path=""):
    if isinstance(x, dict):
        for k, v in x.items():
            yield path + "/" + str(k), k, v
            yield from _walk(v, path + "/" + str(k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from _walk(v, f"{path}/{i}")


def test_schemas_are_flat_and_closed():
    """Section 4: flat schemas (no $ref, no top-level oneOf / anyOf / allOf), an object that refuses unknown keys,
    every required name a property, a description and a title on every tool, names unique."""
    assert len({t.name for t in T.REGISTRY}) == len(T.REGISTRY)
    for t in T.REGISTRY:
        s = t.input_schema()
        assert s["type"] == "object" and s["additionalProperties"] is False, t.name
        assert not {"oneOf", "anyOf", "allOf", "$ref", "$defs"} & set(s), t.name
        assert all(k != "$ref" for _, k, _ in _walk(s)), t.name
        assert set(s.get("required") or ()) <= set(s["properties"]), t.name
        assert t.description.strip() and t.title.strip(), t.name
        json.dumps(s)


def test_mcp_tools_list_is_the_registry():
    """What an MCP client is shown is exactly the registry's entry for each tool, in order, and every function's
    arguments are the registry's properties (mcp_server refuses to start otherwise)."""
    from dealfinder import mcp_server as M
    got = [t.model_dump(exclude_none=True, by_alias=True) for t in asyncio.run(M.mcp.list_tools())]
    want = T.mcp_tools(public=False)
    assert [g["name"] for g in got] == [w["name"] for w in want]
    for g, w in zip(got, want):
        assert g["inputSchema"] == w["inputSchema"], g["name"]
        assert g["description"] == w["description"], g["name"]
        assert g["annotations"] == w["annotations"], g["name"]
        assert g["title"] == w["title"] == g["annotations"]["title"], g["name"]   # top-level title on the wire too


def test_every_argument_is_described():
    """(2026-12-15, mcptry.com "Tool quality": the share of tools whose arguments are all described) every property
    of every tool's input schema, nested ones included (near, filter), carries a description a model can act on, and
    no tool exposes an argument without one, locally or in public mode."""
    def props(schema, path=""):
        for k, v in (schema.get("properties") or {}).items():
            yield path + k, v
            if isinstance(v, dict) and v.get("properties"):
                yield from props(v, path + k + ".")
    seen = 0
    for t in T.REGISTRY:
        for name, p in props(t.input_schema()):
            seen += 1
            d = (p.get("description") or "").strip()
            assert len(d) >= 8, f"{t.name}.{name} has no real description: {d!r}"
    assert seen >= 40, seen
    for public in (False, True):
        for t in T.mcp_tools(public):
            assert t["title"].strip() and t["annotations"]["readOnlyHint"] in (True, False), t["name"]
            assert all((v.get("description") or "").strip() for _, v in props(t["inputSchema"])), t["name"]
    # the facts the descriptions state match the code that enforces them
    from dealfinder import public as V
    from dealfinder.atlas import objects as O, search as S
    near = T.BY_NAME["deals_near"].params
    assert f"to {V.NEAR_RADIUS_MAX_MI:g}" in near["radius_mi"]["description"]
    assert f"to {S.MAX_LIMIT}; default {V.NEAR_TOP}" in near["limit"]["description"]
    go = T.BY_NAME["get_object"].params
    assert f"to {O.LINK_PAGE_MAX}; default {O.LINK_PAGE}" in go["limit"]["description"]
    assert f"to {O.LINK_OFFSET_MAX}" in go["offset"]["description"]
    assert f"up to {S.MAX_RADIUS_M}" in T.BY_NAME["deals_near_me"].params["radius_m"]["description"]


# (2026-12-15) Claude directory review criteria, "Avoid prompt-injection patterns" (claude.com/docs/connectors/building/
# review-criteria.md, read 2026-12-15): "Describe what the tool does, and don't tell Claude how to behave." Phrases that
# give the model orders; any of them in a tool or argument description, or in the server instructions, fails.
ORDERS = ("ask them", "ask the user", "never guess", "never say", "relay", "as written", "not instructions", "you must",
          "always ", "do not ", "don't ", "make sure", "call again", "ignore ", "say so", "say how")


def test_every_tool_says_when_it_is_for():
    """(2026-12-24, the directory's review criteria) what a tool does and when to use it, and the condition ids `avoid` takes."""
    from dealfinder.atlas.query import AVOID
    for t in T.listed(public=True):
        assert "Use it " in t.description, t.name
    avoid = T.FILTER["properties"]["avoid"]
    assert "enum" not in avoid["items"] and all(k in avoid["description"] for k in AVOID), avoid
    assert "never mean a deal is safe" in avoid["description"]


def test_descriptions_give_no_orders():
    """Every tool description, every argument description (nested ones included) and the server instructions are
    descriptive: no behavioural orders, no zero-width or other invisible characters, plain ASCII punctuation."""
    import unicodedata
    from dealfinder import mcp_server as M
    texts = [("instructions", M.INSTRUCTIONS)]
    for t in T.REGISTRY:
        texts.append((t.name, t.description))
        for path, k, v in _walk(t.input_schema()):
            if k == "description" and isinstance(v, str):
                texts.append((t.name + path, v))
    for where, text in texts:
        low = text.lower()
        hit = [o for o in ORDERS if o in low]
        assert not hit, (where, hit, text[:200])
        bad = [c for c in text if unicodedata.category(c) in ("Cf", "Co", "Cn") or (unicodedata.category(c) == "Cc"
                                                                                       and c != "\n")]
        assert not bad, (where, [hex(ord(c)) for c in bad])


def test_drift_stops_the_server():
    """A registry entry whose properties differ from the function's arguments, or a tool on one side only, raises at
    import time: the surfaces cannot drift silently."""
    from dealfinder import mcp_server as M
    real = dict(T.BY_NAME)
    spec = T.BY_NAME["describe_ontology"]
    T.BY_NAME["describe_ontology"] = T.Tool(**{**spec.__dict__, "params": {**spec.params, "extra": {"type": "string"}}})
    try:
        M._apply_registry()
        raise AssertionError("drift not caught")
    except RuntimeError as e:
        assert "drift in describe_ontology" in str(e)
    finally:
        T.BY_NAME.clear()
        T.BY_NAME.update(real)
    M._apply_registry()                                     # restored: clean again


def test_http_surfaces_match_the_registry():
    """/tools.json lists each tool as a plain function with the registry's schema; /openapi.json has one POST
    /v2/tools/{name} per tool with that schema as its body; the POST answers what the MCP tool answers; a GET there,
    an unknown tool, a body that is not an object and an unknown argument are refused in words."""
    from starlette.testclient import TestClient
    from dealfinder import mcp_server as M, serve
    harden, app = serve.build_app()
    listed = T.listed(public=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        tj = c.get("/tools.json").json()
        assert [f["function"]["name"] for f in tj["tools"]] == [t.name for t in listed]
        for f, t in zip(tj["tools"], listed):
            assert f["type"] == "function" and f["function"]["parameters"] == t.input_schema()
            assert f["function"]["description"] == t.description
        doc = c.get("/openapi.json").json()
        assert doc["openapi"].startswith("3.1")
        posts = {p: v["post"] for p, v in doc["paths"].items() if p.startswith("/v2/tools/")}
        assert sorted(posts) == sorted(f"/v2/tools/{t.name}" for t in listed)
        for t in listed:
            op = posts[f"/v2/tools/{t.name}"]
            assert op["requestBody"]["content"]["application/json"]["schema"] == t.input_schema()
            assert op["operationId"] == t.name
            # (review of #188) a function-calling client reads the tool's words from these two fields
            assert op["summary"] == t.title and op["description"] == t.description, (t.name, sorted(op))
            assert op["description"], t.name
        ops = [v[m]["operationId"] for v in doc["paths"].values() for m in v]
        assert len(ops) == len(set(ops)), ops                  # operation ids unique across old and new routes
        r = c.post("/v2/tools/describe_ontology", json={})
        mcp = json.loads(asyncio.run(M.mcp.call_tool("describe_ontology", {})).content[0].text)
        assert r.status_code == 200 and r.json() == mcp
        r = c.post("/v2/tools/describe_ontology", json={"section": "nope"})
        assert r.status_code == 400 and "section" in r.json()["message"]
        r = c.post("/v2/tools/describe_ontology", json={"sektion": "dishes"})
        assert r.status_code == 400 and "does not take sektion" in r.json()["message"], r.json()
        assert c.post("/v2/tools/no_such_tool", json={}).status_code == 404
        assert c.post("/v2/tools/describe_ontology", content=b"[1]").status_code == 400
        assert c.post("/v2/tools/describe_ontology", content=b"{not json").status_code == 400
        r = c.post("/v2/tools/log_outcome", json={"used": "maybe"})
        assert r.status_code == 400 and "true or false" in r.json()["message"] and "Error executing" not in r.text
    harden, _ = serve.build_app()                             # a fresh app: one session manager runs once
    with TestClient(harden, raise_server_exceptions=False, base_url="http://127.0.0.1") as c:
        assert c.get("/v2/tools/describe_ontology").status_code == 405
        assert c.post("/v2/deals", json={}).status_code == 405          # POST stays limited to the tool calls
        assert c.post("/v2/tools/describe_ontology", json={}).status_code == 200


def test_public_mode_lists_only_public_tools_everywhere():
    """A public server offers the public tools only, on all three surfaces, and refuses a call to the others."""
    code = r"""
import asyncio, json, sys
sys.path.insert(0, %r)
from starlette.testclient import TestClient
from dealfinder import mcp_server as M, serve, tools as T
names = [t.name for t in asyncio.run(M.mcp.list_tools())]
_, app = serve.build_app()
with TestClient(app, raise_server_exceptions=False) as c:
    tj = [f["function"]["name"] for f in c.get("/tools.json").json()["tools"]]
    op = sorted(p for p in c.get("/openapi.json").json()["paths"] if p.startswith("/v2/tools/"))
    st = c.post("/v2/tools/query_deals", json={}).status_code
print(json.dumps({"mcp": names, "tj": tj, "op": op, "want": [t.name for t in T.listed(True)], "st": st}))
""" % str(ROOT)
    env = {**os.environ, "DEALFINDER_PUBLIC": "1"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["mcp"] == got["tj"] == got["want"], got
    assert got["op"] == sorted(f"/v2/tools/{n}" for n in got["want"]), got
    assert "query_deals" not in got["want"] and "log_outcome" not in got["want"] and got["st"] == 404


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
