"""Serving holds, typed (2026-12-09, graph plan PR 21; docs/ONTOLOGY.md migration step 4).

A hold keeps a stored row out of answers until its cause clears. Until PR 21 each kind was JSON under a meta key
('hold_terms:<deal_id>' ...); PR 20 copied them into the `hold` table by triggers; from PR 21 the table is the only
place a hold is written or read. The kinds keep their old meta prefix as their name in code (`still_on_page.UNPRICED_KEY`,
`row_terms.HOLD_KEY` ...), so every caller says which family it means; this module maps a prefix to (subject, kind).
The value is the same JSON text the meta row held (`detail`); its why / cause / url / at / by are copied into columns.

    put(con, prefix, id, value, ignore=False)   write one hold (ignore: keep an existing one as it is)
    drop(con, prefix, id) -> bool               lift one
    drop_subject(con, subject, id)              lift every hold of one row (a row purged by its writer)
    get(con, prefix, id) -> str | None          the value
    many(con, prefix, ids) -> {id: value}       the values of these rows
    every(con, prefix) -> {id: value}           every row of the kind
    exists_sql(prefix, id_expr) -> str          an SQL EXISTS term: the row id_expr has this hold

Writes; callers commit. Never writes meta (a test fails if anything still writes a hold into meta).
"""
from __future__ import annotations

import json

from . import store

# meta prefix -> (subject, kind), from the typed families of store.py
KINDS = {p: kv for p, table, kc, kv in store.TYPED_FAMILIES if table == "hold"}
_COLS = ("why", "cause", "url", "at", "by")


def _kind(prefix: str) -> tuple[str, str]:
    if prefix not in KINDS:
        raise ValueError(f"no hold kind {prefix!r}; one of {', '.join(KINDS)}")
    return KINDS[prefix]


def _typed(value: str) -> tuple:
    """(why, cause, url, at, by) read from a hold's JSON value, as the PR 20 triggers read them."""
    try:
        v = json.loads(value)
    except (TypeError, ValueError):
        return (None,) * 5
    if not isinstance(v, dict):
        return (None,) * 5

    def s(x):
        return x if x is None or isinstance(x, (str, int, float)) else json.dumps(x)
    cause = next((v[k] for k in ("cause", "class", "kind") if v.get(k) is not None), None)
    return s(v.get("why")), s(cause), s(v.get("url")), s(v.get("at")), s(v.get("by"))


def put(con, prefix: str, sid: str, value, ignore: bool = False) -> None:
    """Write one hold. value: the JSON text (or a dict, dumped). ignore=True keeps an existing hold as it is (as
    INSERT OR IGNORE kept the meta row)."""
    subject, kind = _kind(prefix)
    value = value if isinstance(value, str) else json.dumps(value)
    con.execute(f"INSERT OR {'IGNORE' if ignore else 'REPLACE'} INTO hold (subject, subject_id, kind, why, cause, url, "
                f"at, by, detail) VALUES (?,?,?,?,?,?,?,?,?)", (subject, sid, kind, *_typed(value), value))


def drop(con, prefix: str, sid: str) -> bool:
    subject, kind = _kind(prefix)
    return bool(con.execute("DELETE FROM hold WHERE subject=? AND kind=? AND subject_id=?",
                            (subject, kind, sid)).rowcount)


def drop_subject(con, subject: str, sid: str) -> int:
    return con.execute("DELETE FROM hold WHERE subject=? AND subject_id=?", (subject, sid)).rowcount


def get(con, prefix: str, sid: str) -> str | None:
    subject, kind = _kind(prefix)
    r = con.execute("SELECT detail FROM hold WHERE subject=? AND kind=? AND subject_id=?", (subject, kind, sid)).fetchone()
    return r[0] if r else None


def many(con, prefix: str, ids) -> dict[str, str]:
    subject, kind = _kind(prefix)
    ids = list(dict.fromkeys(ids))
    out = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        out.update(con.execute(f"SELECT subject_id, detail FROM hold WHERE subject=? AND kind=? AND subject_id IN "
                               f"({','.join('?' * len(chunk))})", (subject, kind, *chunk)).fetchall())
    return out


def every(con, prefix: str) -> dict[str, str]:
    subject, kind = _kind(prefix)
    return dict(con.execute("SELECT subject_id, detail FROM hold WHERE subject=? AND kind=?", (subject, kind)).fetchall())


def exists_sql(prefix: str, id_expr: str) -> str:
    subject, kind = _kind(prefix)
    return (f"EXISTS (SELECT 1 FROM hold h WHERE h.subject='{subject}' AND h.kind='{kind}' "
            f"AND h.subject_id = {id_expr})")


def counts(con) -> dict[str, int]:
    """{meta prefix: holds} per kind: the 'no hold lost' count of plan PR 21."""
    have = {(s, k): n for s, k, n in con.execute("SELECT subject, kind, COUNT(*) FROM hold GROUP BY subject, kind")}
    return {p: have.get(kv, 0) for p, kv in KINDS.items()}


# A job's undo log names a hold by its old meta key ('hold_branch:<deal_id>'): these take that key.
def split(key: str) -> tuple[str, str]:
    for p in KINDS:
        if key.startswith(p) and len(key) > len(p):
            return p, key[len(p):]
    raise ValueError(f"not a hold key: {key[:60]!r}")


def get_key(con, key: str) -> str | None:
    return get(con, *split(key))


def put_key(con, key: str, value, ignore: bool = False) -> None:
    p, sid = split(key)
    put(con, p, sid, value, ignore)


def drop_key(con, key: str) -> bool:
    return drop(con, *split(key))


def row_key(con, key: str):
    """(value,) or None: the shape a `SELECT v FROM meta WHERE k=?` row had, for callers that kept it."""
    v = get_key(con, key)
    return None if v is None else (v,)
