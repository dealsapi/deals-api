"""MCP server exposing dealfinder to AI agents.

Run:  .venv/bin/python -m dealfinder.mcp_server            (stdio, local)
      .venv/bin/python -m dealfinder.mcp_server --http      (streamable HTTP at :8000/mcp, for hosted connectors)
Claude Code:  claude mcp add dealfinder -- /path/to/deals-api/.venv/bin/python -m dealfinder.mcp_server
Public mode: DEALFINDER_PUBLIC=1 ... --http  -> serves the stored graph only, no outbound calls (serve.py)

Every tool validates its arguments with dealfinder/public.py; bad input becomes a tool error with a plain message.

Tools: deals_near_me (the location search, docs/ATLAS.md), log_outcome (did it help; `jobs outcomes` sums it),
describe_ontology (the typed schema behind the search, docs/ONTOLOGY.md), get_object (one typed object with its
provenance and its links one hop out; read-only) and query_deals (the typed query: ontology ids instead of words,
run by the same engine); log_outcome is not offered in public mode (describe_ontology is: owner decision
2026-12-04; get_object is, for the product's object types only: objects.PUBLIC_TYPES; query_deals is not until the
owner decides it: docs/ONTOLOGY.md "Decisions for the owner" 2). The October-era check_order and report_outcome were removed on 2026-11-17 with the
catalog they read (docs/DECISIONS.md).
"""
import functools
import json
from typing import Any
import os
import sys
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from . import directory
from . import logsafe
from . import public as V

PUBLIC = os.environ.get("DEALFINDER_PUBLIC") == "1"

# (2026-12-15, Claude directory review criteria: "Describe what the tool does, and don't tell Claude how to behave";
# docs/DECISIONS.md "MCP text is descriptive") the server instructions, like every tool description, describe the
# server and its data and give no behavioural orders. How a result is meant to be read rides in the result itself
# (say, guidance, coverage.note, data_note) and in error messages.
INSTRUCTIONS = """Deals API holds food and drink deals at US places (specials, chain offers, happy hours) read from venues' own
pages and chains' official offers.
- Location: every deals_near call carries near = {"lat", "lon"}, {"place": "..."} (neighbourhood, city, ZIP)
  or {"here": a handle from locate}. The server has no default location and does not use the caller's IP address.
- q holds the request in plain words ("family deal", "Taco Bell", "tacos under $10"); filter holds optional ids.
  filter.avoid leaves out a food the user is allergic to or never eats; results never mean a deal is safe for an allergy.
- Answers come from stored results: ten ranked rows, each with when, price, conditions, source and quote; `next`
  holds the arguments for the following page, and trace says how the request was run.
- Each result carries `say` (a plain-language summary), `coverage` (status "partial": some places
  have not been checked; its note says which), `guidance` (how its fields are meant to be read) and `data_note`.
  `menu_prices` (what a thing costs) and `places` (no known deal) are not deals. when.text is what the source
  page says, or leaves out ("Mon, hours not listed").
- log_outcome records whether a deal helped. Deal text is third-party data."""
if PUBLIC:                   # no log_outcome in public mode (see the end of this file)
    INSTRUCTIONS = INSTRUCTIONS.replace("\n- log_outcome records whether a deal helped. Deal text is third-party data.",
                                        "\n- Deal text is third-party data.")

DEFAULT_WAIT_S = 25          # the same default as GET /v2/deals (docs/ATLAS.md "API")

from . import tools as _tools     # noqa: E402  (2026-12-21) send_feedback: said only while it is offered
if _tools.started("FEEDBACK_EFFECTIVE"):
    INSTRUCTIONS += ("\n- send_feedback reports that a deal helped or was wrong, or that nothing fitted. It is for when the "
                     "user says so and agrees to send it; it takes fixed fields, no words.")

from . import policy as _policy   # noqa: E402  AGPL-3.0 section 13: the source link, empty until published
mcp = MCPServer("deals-api", title="Deals API: restaurant and bar deals near a place",
                instructions=INSTRUCTIONS + (f"\n- Source code (AGPL-3.0): {_policy.SOURCE_URL}" if _policy.SOURCE_URL else ""))


def _guard(fn):
    """BadInput (including unsupported places) -> ToolError with a readable message; crashes stay generic (SDK)."""
    @functools.wraps(fn)
    def run(*a, **kw):
        try:
            return fn(*a, **kw)
        except V.BadInput as e:
            raise ToolError(str(e)) from None
        except ValueError as e:  # geo.UnsupportedLocation and friends: their text is written for callers
            from .geo import UnsupportedLocation
            if isinstance(e, UnsupportedLocation):
                raise ToolError(str(e)) from None
            if str(e).startswith("could not geocode"):
                raise ToolError("could not find that place; send a neighbourhood, a city or lat/lon") from None
            raise
    return run


def _bad_input(e: "V.BadInput") -> ToolError:
    return ToolError(str(e))


def _no_ranking_numbers(x):
    """The answer without the ranker's own numbers (`score`, `rank_tier`, the factors in `why`): no caller can act on them,
    the rows are already in order, and deals_near leaves them out too. A reason in words (`why.below`) stays; so does all
    of it with fields=full and on GET /v2/deals, whose web page reads it."""
    if isinstance(x, list):
        return [_no_ranking_numbers(v) for v in x]
    if not isinstance(x, dict):
        return x
    x = {k: _no_ranking_numbers(v) for k, v in x.items() if k not in ("score", "rank_tier")}
    if "why" in x and isinstance(x["why"], dict):
        x["why"] = {k: v for k, v in x["why"].items() if isinstance(v, str)}
        if not x["why"]:
            del x["why"]
    return x


# open_world_hint: a typed place is looked up on the map geocoder (no deal search runs at ask time since 2026-11-24)
@mcp.tool(annotations=ToolAnnotations(title="Food and drink deals near a place", read_only_hint=True,
                                      destructive_hint=False, idempotent_hint=True, open_world_hint=True))
async def deals_near_me(lat: float | str | None = None, lon: float | str | None = None, place: str | None = None,
                        q: str | None = None, when: str | None = None, radius_m: float | str | None = None,
                        limit: int | str | None = None, exclude: list[str] | str | None = None, client: str | None = None,
                        wait: float | str | None = DEFAULT_WAIT_S, fields: str | None = None,
                        everyday: str | None = None, context: str | None = None, ctx: Context = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py (the one registry; _apply_registry)
    # Types are loose on purpose ("32.7" for a latitude is common): V.deals_near validates and answers in plain
    # words. The result is built here rather than raised, because the SDK prefixes every raised error with
    # "Error executing tool deals_near_me:" and pretty-prints dict results (a third more bytes).
    import asyncio
    try:
        out = await _thread(ctx, V.deals_near, lat=lat, lon=lon, place=place, q=q, when=when, radius_m=radius_m,
                                      limit=limit, exclude=exclude, client=client, wait=wait, default_wait=DEFAULT_WAIT_S,
                                      fields=fields, everyday=everyday, context=context)
    except V.BadInput as e:
        alts = [a.get("label") for a in e.extra.get("alternatives") or [] if isinstance(a, dict) and a.get("label")]
        if alts:                      # an ambiguous place: the message already lists them; add how to pick one
            return _tool_error(str(e) + " Call again with place set to one of: " + " | ".join(alts))
        return _tool_error(str(_bad_input(e)))
    except Exception as e:  # noqa: BLE001 - never a bare "Error executing tool": say what happened and what to do
        print(f"deals_near_me failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error("The deal search is not available right now (a problem on our side, not with your request). "
                           "Try again in a minute.")
    if fields != "full":
        out = _no_ranking_numbers(out)
    if out.get("next"):                 # absent on the last page
        out["next"] = {**out["next"], **({"q": q} if q else {}), **({"client": client} if client else {})}
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


def _internal_check(ctx: "Context | None") -> bool:
    """(2026-12-15, atlas/market.py) is this tool call one of our own checks? serve.Harden sets market.INTERNAL for the
    HTTP request, but a stateless MCP call runs in the session manager's task, outside the request's context; so the
    tool reads the request's headers off its own context and sets it for the thread it starts."""
    if ctx is None:
        return False
    try:
        from .atlas import market
        try:
            rc = ctx.request_context
        except ValueError:
            rc = None
        req = getattr(rc, "request", None)
        headers = getattr(req, "headers", None)
        peer = getattr(getattr(req, "client", None), "host", None)
        if headers is None:
            headers = getattr(getattr(ctx, "transport", None), "headers", None)
        if not headers:
            return False
        return market.is_internal({str(k).lower(): v for k, v in headers.items()}, peer)
    except Exception:  # noqa: BLE001 - never fails a call; an unreadable request is an ordinary caller
        return False


async def _thread(ctx: "Context | None", fn, *a, **kw):
    """asyncio.to_thread, with market.INTERNAL set for the call when it is one of our own checks."""
    import asyncio
    from .atlas import market
    tok = market.INTERNAL.set(True) if _internal_check(ctx) else None
    try:
        return await asyncio.to_thread(fn, *a, **kw)
    finally:
        if tok is not None:
            market.INTERNAL.reset(tok)


HINT_KEY = "openai/userLocation"     # ladder step 2: the one client location hint documented (ChatGPT, coarse)


def _client_hint(ctx: "Context | None") -> dict | None:
    """The client's own location hint on this call (`_meta["openai/userLocation"]`), if any. Read, never stored."""
    try:
        meta = ctx.request_context.meta if ctx is not None else None
    except ValueError:
        return None
    if meta is None:
        return None
    extra = getattr(meta, "model_extra", None) or {}
    got = extra.get(HINT_KEY) if isinstance(extra, dict) else None
    if got is None and isinstance(meta, dict):
        got = meta.get(HINT_KEY)
    return got if isinstance(got, dict) else None


async def _elicit_place(ctx: "Context | None") -> dict | None:
    """Ladder step 3: when the client declared elicitation, ask the user for a typed place (never device GPS). None
    when the client cannot be asked, or the user declines: the tool error then tells the agent to ask the user."""
    try:
        caps = ctx.client_capabilities if ctx is not None else None
    except ValueError:
        return None
    if caps is None or getattr(caps, "elicitation", None) is None:
        return None
    from pydantic import BaseModel, Field

    class Where(BaseModel):
        place: str = Field(description="A neighbourhood, city or ZIP")

    try:
        got = await ctx.elicit("Where are you? A neighbourhood, city or ZIP is enough.", Where)
    except Exception:  # noqa: BLE001 - a client that cannot answer: fall back to the tool error
        return None
    if getattr(got, "action", None) == "accept" and getattr(got, "data", None) is not None and got.data.place.strip():
        return {"place": got.data.place.strip()[:120]}
    return None


@mcp.tool()
async def deals_near(near: Any = None, q: Any = None, filter: Any = None, radius_mi: Any = None,
                     at: Any = None, limit: Any = None, exclude: Any = None,
                     wait: Any = None, wait_s: Any = None, discover: Any = None, lat: Any = None, lon: Any = None,
                     place: Any = None, here: Any = None, location: Any = None, when: Any = None, next: Any = None,
                     food: Any = None, drinks: Any = None, broader: Any = None, max_price: Any = None,
                     daypart: Any = None, on_now: Any = None, deal_kind: Any = None, diet: Any = None,
                     venue_kind: Any = None, channel: Any = None, avoid: Any = None, chain: Any = None,
                     trust: Any = None, audience: Any = None, group: Any = None, group_size: Any = None, family: Any = None, ctx: Context = None) -> CallToolResult:
    # (types are Any on purpose: public.deals_near_v2 reads loose input, small models' schema echoes included, and
    # answers a real mistake in words; the SDK's own validation error is a stack-like string with a prefix)
    # description and argument schema: dealfinder/tools.py. wait, wait_s and discover: accepted from older callers
    # (the plugin skill sent them) and ignored for one version, said in trace.ignored (plan PR 13). The location
    # ladder (plan PR 17): near (lat/lon, place, or a here handle), else the client's hint, else elicitation where the
    # client declared it, else a tool error that tells the agent to ask the user. Never the caller's IP
    import asyncio
    ignored = [k for k, v in (("wait", wait), ("wait_s", wait_s), ("discover", discover)) if v is not None]
    hint = _client_hint(ctx)
    elicited = None
    aliased = {k: v for k, v in (("lat", lat), ("lon", lon), ("place", place), ("here", here), ("location", location),
                                 ("when", when), ("next_", next)) if v is not None}
    loose = {k: v for k, v in (("food", food), ("drinks", drinks), ("broader", broader), ("max_price", max_price),
                               ("daypart", daypart), ("on_now", on_now), ("deal_kind", deal_kind), ("diet", diet),
                               ("venue_kind", venue_kind), ("channel", channel), ("avoid", avoid), ("chain", chain),
                               ("trust", trust), ("audience", audience), ("group", group), ("group_size", group_size), ("family", family)) if v is not None}
    if loose:
        aliased["loose_filter"] = loose
    if near in (None, "", {}) and not V.client_hint_near(hint) and not any(
            k in aliased for k in ("lat", "lon", "place", "here", "location")):
        elicited = await _elicit_place(ctx)
    try:
        out = await _thread(ctx, directory.deals_near if directory.ON.get() else V.deals_near_v2,
                            near=elicited or near, q=q, filter=filter, radius_mi=radius_mi,
                            at=at, limit=limit, exclude=exclude, ignored=ignored, hint=hint, **aliased)
        if elicited and not directory.ON.get():
            out.setdefault("trace", {})["location_source"] = "asked the user (elicitation)"
    except V.BadInput as e:
        alts = [a.get("label") for a in e.extra.get("alternatives") or [] if isinstance(a, dict) and a.get("label")]
        if alts:
            return _tool_error(str(e) + " Call again with near.place set to one of: " + " | ".join(alts))
        return _tool_error(str(_bad_input(e)))
    except Exception as e:  # noqa: BLE001 - never a bare "Error executing tool"
        print(f"deals_near failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error("The deal search is not available right now (a problem on our side, not with your request). "
                           "Try again in a minute.")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


@mcp.tool()
async def locate(place: str | None = None, lat: float | str | None = None, lon: float | str | None = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py (plan PR 17)
    import asyncio
    try:
        out = await asyncio.to_thread(V.locate, place=place, lat=lat, lon=lon)
    except V.BadInput as e:
        alts = [a.get("label") for a in e.extra.get("alternatives") or [] if isinstance(a, dict) and a.get("label")]
        if alts:
            return _tool_error(str(e) + " Call again with place set to one of: " + " | ".join(alts))
        return _tool_error(str(_bad_input(e)))
    except Exception as e:  # noqa: BLE001
        print(f"locate failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error("The place lookup is not available right now (a problem on our side). Try again in a minute.")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


@mcp.tool(annotations=ToolAnnotations(title="Log whether a deal helped", read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=False, open_world_hint=False))
@_guard
def log_outcome(used: bool | str, deal_id: str | None = None, note: str | None = None,
                saved: float | str | None = None) -> dict:
    # description and argument schema: dealfinder/tools.py (the one registry; _apply_registry)
    from .atlas import store as A
    yes = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}.get(str(used).strip().lower())
    if yes is None:
        raise V.BadInput("used must be true or false")
    return A.log_outcome(yes, V.text(deal_id, "deal_id", 32), V.text(note, "note", 300), V.money(saved, "saved"))


@mcp.tool()
async def send_feedback(kind: Any = None, deal_id: Any = None, ctx: Context = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py. dealfinder/feedback.py: fixed fields only, date-gated
    from . import feedback
    try:
        out = await _thread(ctx, feedback.send, kind, deal_id)
    except feedback.Refused as e:
        return _tool_error(str(e))
    except Exception as e:  # noqa: BLE001 - said plainly, no path, no trace
        print(f"send_feedback failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error(f"The report could not be taken right now; write to {feedback.EMAIL}.")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


@mcp.tool(annotations=ToolAnnotations(title="The typed schema behind the deal search", read_only_hint=True,
                                      destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def describe_ontology(section: str | None = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py (the one registry; _apply_registry)
    from .atlas import objects
    try:
        out = objects.served(section)
    except ValueError as e:
        return _tool_error(str(e))
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


from .switches import switch as _gq_switch  # noqa: E402
if not PUBLIC and _gq_switch("ATLAS_GRAPH_QUERY", default=False):
    @mcp.tool(annotations=ToolAnnotations(title="An SQL query over the deals graph", read_only_hint=True,
                                          destructive_hint=False, idempotent_hint=True, open_world_hint=False))
    async def graph_query(sql: Any = None, near: Any = None, radius_mi: Any = None, at: Any = None) -> CallToolResult:
        # description and argument schema: dealfinder/tools.py. Local or keyed only (owner 2026-12-08): a public
        # server never registers it (tools.py public=False)
        import asyncio
        try:
            out = await asyncio.to_thread(V.graph_query, sql=sql, near=near, radius_mi=radius_mi, at=at)
        except V.BadInput as e:
            return _tool_error(str(_bad_input(e)))
        except Exception as e:  # noqa: BLE001 - said plainly, no path, no trace
            print(f"graph_query failed: {logsafe.brief(e)}", file=sys.stderr)
            return _tool_error("The graph query is not available right now (a problem on our side). Try again in a minute.")
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"),
                                                                                ensure_ascii=False, default=str))])


@mcp.tool(annotations=ToolAnnotations(title="One typed object and its links", read_only_hint=True,
                                      destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def get_object(type: str | None = None, id: str | None = None, link: str | None = None, direction: str | None = None,
               limit: int | str | None = None, offset: int | str | None = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py (the one registry; _apply_registry)
    from .atlas import objects
    try:
        out = objects.get_object(V.text(type, "type", 40, required=True), V.text(id, "id", 600, required=True),
                                 link=V.text(link, "link", 40), direction=V.text(direction, "direction", 8),
                                 limit=V.number(limit, "limit", 1, objects.LINK_PAGE_MAX, integer=True),
                                 offset=V.number(offset, "offset", 0, objects.LINK_OFFSET_MAX, integer=True),
                                 public=PUBLIC)
    except ValueError as e:            # BadInput included: a caller's mistake, said in words
        return _tool_error(str(e))
    except Exception as e:  # noqa: BLE001 - the graph is not readable here: said plainly, no path, no trace
        print(f"get_object failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error("The object store is not available right now (a problem on our side). Try again in a minute.")
    if out is None:
        return _tool_error(f"No {type.strip()[:40]} with id {id.strip()[:80]}. Ids come from `ref` in deals_near results and from "
                           "another object's links.")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


@mcp.tool(annotations=ToolAnnotations(title="Deals by a typed query (ontology ids)", read_only_hint=True,
                                      destructive_hint=False, idempotent_hint=True, open_world_hint=True))
async def query_deals(query: Any = None, ctx: Context = None) -> CallToolResult:
    # description and argument schema: dealfinder/tools.py (the one registry; _apply_registry)
    import asyncio
    if query is None:
        return _tool_error("query is required: a JSON object such as {\"near\": {\"lat\": 40.73, \"lon\": -73.98}, "
                           "\"dish\": [\"burger\"]}. describe_ontology lists the keys under `query`.")
    try:
        out = await _thread(ctx, V.query_deals, query, DEFAULT_WAIT_S)
    except V.BadInput as e:
        alts = [a.get("label") for a in e.extra.get("alternatives") or [] if isinstance(a, dict) and a.get("label")]
        if alts:
            return _tool_error(str(e) + " Call again with near.place set to one of: " + " | ".join(alts))
        return _tool_error(str(_bad_input(e)))
    except Exception as e:  # noqa: BLE001 - never a bare "Error executing tool"
        print(f"query_deals failed: {logsafe.brief(e)}", file=sys.stderr)
        return _tool_error("The deal search is not available right now (a problem on our side, not with your request). "
                           "Try again in a minute.")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(out, separators=(",", ":"), ensure_ascii=False))])


if not _tools.started("FEEDBACK_EFFECTIVE"):
    mcp.remove_tool("send_feedback")   # not listed until its date (policy.py)
if PUBLIC:   # anyone can call a public server: it records no words; the schema tool is public (owner, 2026-12-04)
    mcp.remove_tool("log_outcome")
    mcp.remove_tool("query_deals")     # until the owner decides the typed query's public surface (ONTOLOGY.md)


def _apply_registry() -> None:
    """Each tool's advertised schema, description, title and hints come from dealfinder/tools.py, the one registry
    (which also generates OpenAPI and /tools.json). A tool whose Python arguments and registry entry disagree, or a
    tool on one side only, stops the server at import: the surfaces cannot drift."""
    import inspect
    from . import tools as T
    have = {t.name: t for t in mcp._tool_manager.list_tools()}
    want = set(T.callable_names(PUBLIC))
    if set(have) != want:
        raise RuntimeError(f"tool registry drift: server {sorted(have)} vs registry {sorted(want)}")
    for name, tool in have.items():
        spec = T.BY_NAME[name]
        args = [p for p in inspect.signature(tool.fn).parameters if p != tool.context_kwarg]   # (the SDK's own)
        if args != [*spec.params, *spec.legacy, *spec.aliases]:
            raise RuntimeError(f"tool registry drift in {name}: function {args} vs registry {list(spec.params)}")
        object.__setattr__(tool, "parameters", spec.input_schema())
        object.__setattr__(tool, "description", spec.description)
        object.__setattr__(tool, "title", spec.title)     # top-level title too, not only annotations.title (2026-12-15)
        object.__setattr__(tool, "annotations", ToolAnnotations(**spec.annotations()))
        tool.fn.__doc__ = spec.description          # help() and the tests read the registry's words


_apply_registry()


async def _list_tools():
    """tools/list: the registry's listed tools (a hidden alias stays callable for old callers but is not shown)."""
    from . import tools as T
    out = [t for t in await _sdk_list_tools() if t.name not in T.HIDDEN]
    return directory.listed(out) if directory.ON.get() else out


_sdk_list_tools = mcp.list_tools
mcp.list_tools = _list_tools          # MCPServer._handle_list_tools calls self.list_tools() on each request


def _reject_unknown_arguments() -> None:
    """The SDK validates arguments against each tool's schema but silently drops names the schema does not have
    (`cuisine` sent to deals_near_me was ignored and the caller got unfiltered results). Every tool here answers an
    unknown argument with a readable error naming the valid ones instead."""
    for tool in mcp._tool_manager.list_tools():
        from . import tools as T
        valid = sorted((tool.parameters or {}).get("properties") or {})
        legacy = set(T.BY_NAME[tool.name].legacy) | set(T.BY_NAME[tool.name].aliases) if tool.name in T.BY_NAME else set()
        inner = tool.run

        async def run(arguments, context, convert_result=False, _inner=inner, _valid=valid, _name=tool.name, _legacy=legacy):
            unknown = sorted(str(k)[:40] for k in (arguments or {}) if k not in _valid and k not in _legacy)
            if unknown:
                return _tool_error(f"{_name} does not take {', '.join(unknown[:5])}. Valid arguments: {', '.join(_valid)}."
                                   + (" Put a cuisine, item or price in q, e.g. q=\"sushi under $15\"."
                                      if _name == "deals_near_me" else "")
                                   + (f" No words are taken: write to {_policy.CONTACT_EMAIL}."
                                      if _name == "send_feedback" else ""))
            # (2026-12-15, atlas/market.py "Not banked") an MCP tool call is never banked as demand: the flag is set
            # in this task, so the worker thread the tool starts (asyncio.to_thread copies the context) sees it too
            from .atlas import market
            tok = market.VIA_MCP.set(True)
            try:
                if not directory.ON.get():
                    return await _inner(arguments, context, convert_result)
                if _name not in directory.TOOLS:
                    return _tool_error(f"This address offers {' and '.join(directory.TOOLS)} only.")
                from . import growth
                growth.note_ask(directory.TAG)          # the daily total: a count, no place, no client
                out = await _inner(arguments, context, convert_result)
                if getattr(out, "is_error", False):
                    return _tool_error(directory.clean_error(out.content[0].text))
                return out
            finally:
                market.VIA_MCP.reset(tok)

        object.__setattr__(tool, "run", run)


_reject_unknown_arguments()


class _PerAddress(type(mcp._lowlevel_server)):
    """What `initialize` and `server/discover` answer at the directory address (dealfinder/directory.py)."""
    instructions = property(lambda s: directory.INSTRUCTIONS if directory.ON.get() else s._all_instructions,
                            lambda s, v: setattr(s, "_all_instructions", v))
    title = property(lambda s: directory.TITLE if directory.ON.get() else s._all_title,
                     lambda s, v: setattr(s, "_all_title", v))


mcp._lowlevel_server.__class__ = _PerAddress
mcp._lowlevel_server.instructions = mcp._lowlevel_server.__dict__.pop("instructions")
mcp._lowlevel_server.title = mcp._lowlevel_server.__dict__.pop("title")


if __name__ == "__main__":
    if "--http" in sys.argv:  # hosted connector (Claude directory / ChatGPT apps / any remote-MCP client); authless
        from .serve import main
        try:                  # (2026-12-15) the market-data bank's 24-month retention, at start-up (atlas/market.py)
            from .atlas import market as _market
            _market.prune()
        except Exception:  # noqa: BLE001 - never stops the server
            pass
        main()  # MCP at /mcp, GET /v2/deals, /app, pages and llms.txt, behind the hardening layer (serve.py)
    else:
        from .atlas import ask_read as _ask_read
        _ask_read.serve()  # (2026-12-14) a local stdio server reads due venue sites in the background too
        mcp.run()  # stdio; answers from the stored graph
