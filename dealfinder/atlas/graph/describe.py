"""describe_ontology, generated from the graph schema (plan PR 28; docs/GRAPH-ARCHITECTURE.md section 4).

Everything here is read off schema.GRAPH_TABLES (each column's meaning comes from the property objects.py declares
for it) and grammar.py (the graph_query rules, the bound tables, three worked examples). Nothing is written by hand
twice, so the description cannot drift from the tables. The budget is 3,000 tokens (characters / 4, the harness's
estimate); tests/atlas/test_graph_describe.py holds it.
"""
from __future__ import annotations

import json

from . import grammar as Q
from .schema import GRAPH_TABLES

BUDGET_TOKENS = 3000
DESC_MAX = 100           # a column's meaning is cut here: the name carries most of it
# columns whose name says it all (no meaning text spent on them)
PLAIN = {"lat", "lon", "name", "title", "summary", "price", "regular_price", "label", "url", "host", "quote", "ord",
         "addr", "website", "venue_id", "offer_id", "dish_id", "cell", "area_key", "as_of", "source",
         "confidence", "start_time", "end_time", "days", "n_venues", "n_offers", "n_branches", "savings_abs",
         "savings_pct", "valid_from", "valid_to", "opening_hours", "amenity", "cuisine", "state", "status", "venues",
         "deals", "last_run_at", "checked_at", "page_confirmed", "kind", "value", "amount", "applies_to", "cond_text"}


def _props() -> dict:
    from .. import objects
    return {f"{t['id']}.{p['name']}": p["description"] for t in objects.OBJECT_TYPES for p in t["properties"]}


def _meaning(col: str, what: str, props: dict) -> str | None:
    if col in PLAIN:
        return None
    text = what[len("graph: "):] if what.startswith("graph: ") else props.get(what, "")
    text = text.split(" (")[0].split("; ")[0].strip()
    return text[:DESC_MAX] if text else None


def _table(name: str, spec: dict, props: dict) -> dict:
    cols = []
    for c, _ty, what in spec["cols"]:
        m = _meaning(c, what, props)
        cols.append(f"{c}: {m}" if m else c)
    out = {"is": spec["doc"], "cols": cols}
    if spec.get("key"):
        out["key"] = spec["key"]
    return out


def describe(counts: dict | None = None) -> dict:
    """The graph schema an agent writes queries against, with the grammar and three examples."""
    props = _props()
    tables = {t: _table(t, GRAPH_TABLES[t], props) for t in Q.TABLES}
    if counts:
        for t, n in counts.items():
            if t in tables:
                tables[t]["rows"] = n
    bound = {t: {"is": b["doc"], "cols": [f"{c}: {d}" for c, _, d in b["cols"]]} for t, b in Q.BOUND.items()}
    joins = ["offer_at.offer_id=offer.offer_id", "offer_at.venue_id=venue.venue_id", "venue.cell=location.cell",
             "venue.brand_key=brand.brand_key", "window_slot/time_window/offer_item/offer_tag/offer_condition/"
             "evidence/offers_dish .offer_id=offer.offer_id", "offers_dish.dish_id=dish.dish_id", "dish_reach.dish_id=offers_dish.dish_id (ask=the asked dish)",
             "dish_broader.child->parent (is-a)", "location.parent: res 8->6->4"]
    return {
        "graph": "atlas-deals location-linked graph (DuckDB SQL, read-only)",
        "rules": [
            f"graph_query takes ONE SELECT (WITH allowed, not recursive), at most {Q.MAX_CHARS} characters.",
            "It must read near_offer or near_venue: the server fills them for your near/radius, and every located "
            "table is cut to that circle (the dish tables are whole).",
            f"The first column is offer_id or venue_id. The server re-serves those ids from the live store "
            f"(servable now, ranked, with sources), at most {Q.MAX_ROWS}; other columns are not returned.",
            "On now / at a time: send `at`, the server applies opening hours (hours_stated=0 slots follow the venue's "
            "hours). Deal kind and ranking are code: use deals_near's filter for them.",
            "Allowed functions: " + " ".join(sorted(Q.FUNCTIONS)) + "; no files, ATTACH, PRAGMA or writes. replace() "
            f"takes literal words (replacement no longer); concat and || take at most {Q.MAX_CONCAT_OPERANDS} "
            "non-literal parts in all.",
            f"Times out after {Q.TIMEOUT_S:g} s. Dish ids: describe_ontology section=dishes. For a dish ask join dish_reach (ask = the asked id): every "
            "narrower dish at any depth, as deals_near reads it; never filter on one dish_id or one dish_broader hop.",
        ],
        "bound_tables": bound,
        "tables": tables,
        "joins": joins,
        "values": {k: list(v) for k, v in Q.ENUMS.items()},
        "examples": [{"ask": a, "sql": s} for a, s in Q.EXAMPLES],
    }


def tokens(doc: dict) -> int:
    return len(json.dumps(doc, separators=(",", ":"), ensure_ascii=False)) // 4


def counts_from_graph() -> dict | None:
    """Row counts per table from the live graph build, or None when there is none."""
    from . import conn as C
    try:
        if not C.graph_path().exists():
            return None
        con = C.connect_query()
    except Exception:  # noqa: BLE001 - no graph: the schema still describes itself
        return None
    try:
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in Q.TABLES}
    finally:
        con.close()
