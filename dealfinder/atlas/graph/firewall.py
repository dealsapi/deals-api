"""The graph_query firewall: "models decide, code enforces" (docs/GRAPH-ARCHITECTURE.md section 4; plan PR 29).

First lock, here: the query is parsed to a syntax tree (sqlglot, MIT; pinned in pyproject) and allowed only if it is
one SELECT (or a set operation of SELECTs; WITH allowed, never RECURSIVE) that
- reads only the graph tables grammar.TABLES, the bound tables grammar.BOUND and its own CTEs (no schema or
  catalog prefix, no table function, no file, no CTE named like a real table);
- calls only the functions in grammar.FUNCTIONS (plus CASE/IF/EXISTS/CAST forms);
- reads at least one bound table (the location bound code injects);
- names offer_id or venue_id as its first column;
- is at most grammar.MAX_CHARS characters;
- uses no PIVOT/UNPIVOT (red team 2026-12-09, second pass): PIVOT runs a query while binding and turns stored values
  into column names (a channel into Binder errors, which are passed through); it was the one form that pushed a
  worker past its memory limit inside the circle;
- cannot grow a string past a small multiple of what is stored (red team 2026-12-09): replace() only with literal
  search and replacement words, the replacement no longer than the search; concat() and || together take at most
  grammar.MAX_CONCAT_OPERANDS operands that are not literals. DuckDB checks its interrupt between chunks, not inside
  one scalar call, so nested replace() or a chain of x || x CTEs built a multi-GB value and ran past the 3 s cap.
Second lock: the connection it runs on (conn.connect_query): read-only, external access off, configuration locked,
so a query that slipped past this parser still cannot read a file, attach evidence.db or the store, or write.
It checks safety, not meaning: a query with a dropped filter is a confident wrong answer, so the trace echoes it.
"""
from __future__ import annotations

import functools

from . import grammar as Q

_ROOTS = ("Select", "Union", "Intersect", "Except")
# syntax that is a Func subclass in sqlglot but is a plain SQL form
_FORMS = frozenset({"case", "if", "exists", "cast", "trycast", "coalesce", "paren", "distinct", "window", "filter",
                    "ignorenulls", "respectnulls", "order", "ordered"})


class Refused(ValueError):
    """The query broke a rule; the message names the rule and the nearest valid name, so a model can fix it."""


@functools.lru_cache(maxsize=1)
def allowed_keys() -> frozenset:
    """The sqlglot node keys the names in grammar.FUNCTIONS parse to (lower -> 'lower', ifnull -> 'coalesce',
    strlen -> 'anonymous:strlen' ...), found by parsing each with one, two, then three arguments."""
    import sqlglot
    from sqlglot import exp
    keys = set(_FORMS)
    # plain SQL operators and forms that sqlglot models as function nodes (AND, NOT, CASE, CAST, comparisons ...)
    ops = sqlglot.parse_one(
        "SELECT a AND b, a OR b, NOT a, a = b, a <> b, a < b, a <= b, a > b, a >= b, a + b, a - b, a * b, a / b, "
        "a % b, a || b, a LIKE b, a ILIKE b, a NOT LIKE b, a IS NULL, a IN (b), a BETWEEN b AND c, -a, "
        "CASE WHEN a THEN b ELSE c END, a IS DISTINCT FROM b, EXISTS (SELECT 1), CAST(a AS INT), a::INT, "
        "TRY_CAST(a AS INT), COUNT(DISTINCT a), COUNT(*), a IN (SELECT 1) FROM t ORDER BY a NULLS LAST", read="duckdb")
    keys |= {n.key for n in ops.walk() if isinstance(n, exp.Func) and not isinstance(n, exp.Anonymous)}
    for f in Q.FUNCTIONS:
        if f in ("cast", "try_cast"):
            continue
        for args in ("x", "x, y", "x, y, z"):
            try:
                node = sqlglot.parse_one(f"SELECT {f}({args}) FROM t", read="duckdb").selects[0]
            except Exception:  # noqa: BLE001 - try with more arguments
                continue
            while isinstance(node, exp.Alias):
                node = node.this
            keys.add(f"anonymous:{node.name.lower()}" if isinstance(node, exp.Anonymous) else node.key)
            break
    return frozenset(keys)


def _near(names, allowed):
    import difflib
    got = difflib.get_close_matches(names, sorted(allowed), n=1)
    return f" (did you mean {got[0]}?)" if got else ""


def check(sql: str) -> dict:
    """Parse and check one query. Returns {"sql": the query as it will run, "tables": [...], "id_column": ...}.
    Raises Refused with the rule broken."""
    import sqlglot
    from sqlglot import exp
    if not isinstance(sql, str) or not sql.strip():
        raise Refused("send one SELECT over the graph tables (describe_ontology section=graph)")
    if len(sql) > Q.MAX_CHARS:
        raise Refused(f"the query is {len(sql)} characters; at most {Q.MAX_CHARS}")
    try:
        stmts = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except Exception as e:  # noqa: BLE001 - a parse error is the caller's to fix
        raise Refused(f"not valid SQL: {str(e).splitlines()[0][:160]}") from None
    if len(stmts) != 1:
        raise Refused("one statement only")
    root = stmts[0]
    if type(root).__name__ not in _ROOTS:
        raise Refused(f"only SELECT is allowed (got {type(root).__name__.upper()})")
    ctes = set()
    for w in root.find_all(exp.With):
        if w.args.get("recursive"):
            raise Refused("WITH RECURSIVE is not allowed")
    for c in root.find_all(exp.CTE):
        name = c.alias_or_name.lower()
        if name in Q.TABLES or name in Q.BOUND:
            raise Refused(f"a CTE may not be named {name}: that is a table")
        ctes.add(name)
    allowed_tables = set(Q.TABLES) | set(Q.BOUND)
    used, bound_used, concat_operands = [], False, 0
    keys = allowed_keys()
    for node in root.walk():
        if isinstance(node, exp.Replace):
            find, repl = node.args.get("expression"), node.args.get("replacement")
            if not (isinstance(find, exp.Literal) and find.is_string and find.this and isinstance(repl, exp.Literal)
                    and repl.is_string and len(repl.this) <= len(find.this)):
                raise Refused("replace() takes literal words, the replacement no longer than the word it replaces")
        elif isinstance(node, (exp.Concat, exp.DPipe)):
            parts = node.expressions if isinstance(node, exp.Concat) else [node.this, node.expression]
            for part in parts:
                part = part.unnest() if isinstance(part, exp.Paren) else part
                if not isinstance(part, (exp.Literal, exp.Concat, exp.DPipe)):
                    concat_operands += 1
            if concat_operands > Q.MAX_CONCAT_OPERANDS:
                raise Refused(f"concat() and || take at most {Q.MAX_CONCAT_OPERANDS} columns or expressions in all "
                              "(literal words do not count)")
        if isinstance(node, (exp.Command, exp.Pragma, exp.Attach, exp.Detach, exp.Set, exp.Use, exp.Insert,
                             exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Copy, exp.Alter, exp.Placeholder,
                             exp.Parameter, exp.Pivot)):
            raise Refused(f"{type(node).__name__.upper()} is not allowed")
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                raise Refused("table functions and files are not allowed; read the graph tables")
            if node.args.get("db") or node.args.get("catalog"):
                raise Refused("write table names bare (no schema or database prefix)")
            name = node.name.lower()
            if node.this.quoted and name not in allowed_tables and name not in ctes:
                raise Refused(f"unknown table {node.name[:60]}")
            if name in ctes:
                continue
            if name not in allowed_tables:
                raise Refused(f"unknown table {name[:60]}{_near(name, allowed_tables)}")
            used.append(name)
            bound_used |= name in Q.BOUND
        elif isinstance(node, exp.Func):
            k = f"anonymous:{node.name.lower()}" if isinstance(node, exp.Anonymous) else node.key
            if k not in keys:
                shown = node.name.lower() if isinstance(node, exp.Anonymous) else node.key
                raise Refused(f"function {shown[:40]} is not allowed; allowed: {' '.join(sorted(Q.FUNCTIONS))}")
    if not bound_used:
        raise Refused("read near_offer or near_venue: they hold what is inside the caller's circle, and every query "
                      "must start from them")
    first = root
    while not isinstance(first, exp.Select):
        first = first.this if isinstance(first, (exp.Union, exp.Intersect, exp.Except)) else first.args.get("this")
        if first is None:
            raise Refused("could not read the query's first column")
    sel = first.selects
    if not sel or isinstance(sel[0], exp.Star) or sel[0].alias_or_name.lower() not in Q.ID_COLUMNS:
        raise Refused("the first column must be offer_id or venue_id (the server serves those ids)")
    return {"sql": root.sql(dialect="duckdb"), "tables": sorted(set(used)), "id_column": sel[0].alias_or_name.lower()}
