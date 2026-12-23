"""The visible text of every venue page the refresh, the rescreen and the sweep / screen read (table page_read).

Why (2026-12-07, docs/DECISIONS.md "Venue page store"): the evening gate of 2026-12-06 dropped 97 of 157 drawn recall
pages because 65.8% of the pages read had no stored text, and the re-check jobs (unpriced-fill, hold-other-location,
price-terms) could only look again at rows whose page text happened to be kept by a decision or an evidence span.

What is kept: the page's visible text exactly as a refresh decision stores it (still_on_page.full_text: verify.page_text
of the body, JSON-LD left out, at most CHARS characters) as a page_snapshot (content-addressed, zlib), and one
page_read row per (url, text) naming it, with the first and the newest read of that text. A 304 (not modified) answer
moves the newest read of the url's current text forward when page_watch still has the version it was stored at.

Bounds (docs/LIMITS.md "Venue page store"): the KEEP newest distinct texts of a url; a text not read again for
RETAIN_D days is dropped (prune: end of every refresh, and `jobs housekeep`); `jobs page-store` prints the size. A
read with less main text than watch.MIN_CHARS (a script shell, an error stub) or a refused / failed answer is not
kept, and the readers never let a stored text replace a snapshot more than twice its length (prefer). A snapshot is deleted with its last page_read row unless something else names it (lineage.drop_orphan).

The snapshot is written with NO url, as chain_offers.store_pages does (review of #153): the venue-row readers
(page_set.stored_text, still_on_page, tiers, siblings, rolling ...) find a page's newest snapshot by page_snapshot.url,
and refresh decisions must not change because this store exists. Only page_read names the url. The audit and
re-check readers read it here: eval_gate.Store.page_text, offer_terms._Pages (price-terms, unpriced-fill,
hold-unpriced), other_location._snapshots (hold-other-location), unpriced_fill.stored_pages.

Legal (an internal note (not published), docs/ONTOLOGY.md step 10): these are full copies of public venue pages,
kept for audit and re-extraction only, never served (no route, MCP tool or object reads page_read). The owner
decided on 2026-12-07 that such copies may be kept (compressed, bounded, never served): the store is on by default
since 2026-12-08; ATLAS_PAGE_STORE=0 turns it off.
"""
from __future__ import annotations

import os
from ..switches import switch as _switch
from datetime import datetime, timedelta, timezone

from . import store, watch


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


KEEP = _int_env("ATLAS_PAGE_STORE_KEEP", 3)          # newest distinct texts kept per url
RETAIN_D = _int_env("ATLAS_PAGE_STORE_DAYS", 30)     # a text not read again for this many days is dropped


def chars_cap() -> int:
    """At most this many characters of a page (ATLAS_PAGE_STORE_CHARS); never more than refresh.DECISION_CHARS, so a
    text a decision also keeps hashes the same and is stored once."""
    from . import refresh
    return min(_int_env("ATLAS_PAGE_STORE_CHARS", refresh.DECISION_CHARS), refresh.DECISION_CHARS)


def on() -> bool:
    """ATLAS_PAGE_STORE (on by default since 2026-12-08, after the owner's decision of 12-07): `0` stores no page text."""
    return _switch("ATLAS_PAGE_STORE")


def _has_table(con) -> bool:
    try:
        con.execute("SELECT 1 FROM page_read LIMIT 0")
        return True
    except Exception:  # noqa: BLE001
        return False


def text_of(body: str | None) -> str:
    """The text kept of a fetched body (HTML or a saved visible text). Pure."""
    from .still_on_page import full_text
    return full_text(body)[:chars_cap()] if body else ""


def _watch(con, url: str) -> tuple[str | None, str | None]:
    try:
        r = con.execute("SELECT owner, page_hash FROM page_watch WHERE url=?", (url,)).fetchone()
    except Exception:  # noqa: BLE001
        r = None
    return (r[0], r[1]) if r else (None, None)


def keep(con, url: str, body: str | None, job: str, owner: str | None = None, at: str | None = None,
         force: bool = False, watch_now: bool = False) -> bool:
    """Store the visible text of one page read. True when a row was written or refreshed. Never raises; the caller
    commits. force: store with the switch off (tests). watch_now: page_watch already records THIS read (the refresh
    calls after _page), so its page_hash is kept as watch_hash and a later 304 may re-date the text; other readers
    (rescreen, sweep) write page_watch after or never, so their texts are never re-dated by a 304."""
    if not (force or on()) or not url or not body:
        return False
    from . import lineage
    try:
        text = text_of(str(body))
        if len(text.strip()) < watch.MIN_CHARS:      # (review of #164) a script shell or an error stub: not kept
            return False
        at = at or store.now_iso()
        w_owner, w_hash = _watch(con, url)
        w_hash = w_hash if watch_now else None
        h = lineage.put_snapshot(con, text, None, at)
        con.execute("INSERT INTO page_read (url, hash, owner, read_at, first_read, job, watch_hash, chars) "
                    "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(url, hash) DO UPDATE SET read_at=excluded.read_at, "
                    "job=excluded.job, watch_hash=COALESCE(excluded.watch_hash, page_read.watch_hash), "
                    "owner=COALESCE(excluded.owner, page_read.owner)",
                    (url, h, owner or w_owner, at, at, job, w_hash, len(text)))
        old = [r[0] for r in con.execute("SELECT hash FROM page_read WHERE url=? ORDER BY read_at DESC, "
                                          "first_read DESC, rowid DESC LIMIT -1 OFFSET ?", (url, max(1, KEEP)))]
        for oh in old:
            con.execute("DELETE FROM page_read WHERE url=? AND hash=?", (url, oh))
            lineage.drop_orphan(con, oh)
        # (2026-12-08, atlas/evidence_units.py; ATLAS_EVIDENCE_UNITS, default off) the page's evidence units, cut
        # while the raw page is in memory (layout units: heading paths, whole tables); the raw HTML is not kept
        from . import evidence_units
        evidence_units.at_read(con, url, str(body), text, owner or w_owner, at)
        return True
    except Exception:  # noqa: BLE001 - a record, never a condition of the job that read the page
        return False


def touch(con, url: str, at: str | None = None) -> bool:
    """A 304 answer: the url's newest stored text is read again now, when page_watch still has the version that text
    was stored at (a text stored before a change the store did not see is never re-dated). Never raises."""
    if not on() or not url:
        return False
    try:
        r = con.execute("SELECT rowid, watch_hash FROM page_read WHERE url=? ORDER BY read_at DESC, first_read DESC, "
                        "rowid DESC LIMIT 1", (url,)).fetchone()
        if not r or not r[1] or r[1] != _watch(con, url)[1]:
            return False
        con.execute("UPDATE page_read SET read_at=? WHERE rowid=?", (at or store.now_iso(), r[0]))
        return True
    except Exception:  # noqa: BLE001
        return False


def keep_fetched(con, got: dict | None, job: str, owners: dict | None = None, watch_now: bool = False) -> int:
    """Store every page of a watch.fetch answer ({url: {status, text, final_url, skipped ...}}): a 200 with text is
    kept, a 304 re-dates the current text (touch). Returns the pages stored or re-dated. Never raises; the caller
    commits. watch_now: as keep."""
    if not on() or not got or not _has_table(con):
        return 0
    n, at = 0, store.now_iso()
    for u, g in got.items():
        try:
            if not g or g.get("skipped") or g.get("refused") or g.get("throttled") or g.get("capped"):
                continue
            st = int(g.get("status") or 0)
            if st == 200 and g.get("text"):
                n += keep(con, u, g["text"], job, (owners or {}).get(u), at, watch_now=watch_now)
            elif st == 304:
                n += touch(con, u, at)
        except Exception:  # noqa: BLE001
            continue
    return n


def prune(con, now: datetime | None = None, retain_d: int | None = None) -> int:
    """Drop texts not read for RETAIN_D days (and their snapshots when nothing else names them). Returns rows
    dropped. Runs with the switch off too (turning the store off lets it age out). Caller commits."""
    if not _has_table(con):
        return 0
    from . import lineage
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(days=RETAIN_D if retain_d is None else retain_d)).isoformat(timespec="seconds")
    gone = con.execute("SELECT url, hash FROM page_read WHERE read_at < ?", (cut,)).fetchall()
    for u, h in gone:
        con.execute("DELETE FROM page_read WHERE url=? AND hash=?", (u, h))
    for h in {h for _u, h in gone}:
        lineage.drop_orphan(con, h)
    # (2026-12-22) a page's text also goes once only ended deals or decisions older than the limit name it; the short
    # quotes stay (deal_field)
    con.execute("DELETE FROM page_snapshot WHERE at < ? AND hash NOT IN (SELECT hash FROM page_read) AND hash NOT IN "
                "(SELECT hash FROM chain_page) AND NOT EXISTS (SELECT 1 FROM decision_page p WHERE p.hash=page_snapshot.hash "
                "AND p.at >= ?) AND NOT EXISTS (SELECT 1 FROM deal_field f JOIN deals d USING(deal_id) WHERE "
                "f.page_hash=page_snapshot.hash AND d.status='active')", (cut, cut))
    try:        # (2026-12-08) evidence units go with their page text (their bounds are this store's bounds)
        from . import evidence_units
        evidence_units.prune(con)
    except Exception:  # noqa: BLE001
        pass
    return len(gone)


# ------------------------------------------------------------------------------------------------ readers (read only)
def prefer(store_chars, snap_chars) -> bool:
    """(review of #164) May a newer stored text replace a snapshot of the same url? Not when it is less than half
    the snapshot's length: a 200 that is an error page or a cookie wall must not stand in for the page (hold-other-
    location would lift a mark on it, the gate would show it). Pure."""
    try:
        return not snap_chars or int(store_chars or 0) * 2 >= int(snap_chars)
    except (TypeError, ValueError):
        return True


def index(con) -> dict[str, tuple[str, str, str, int]]:
    """{url: (hash, read_at, first_read, chars)} of each url's newest stored text; {} without the table."""
    out: dict[str, tuple[str, str, str, int]] = {}
    try:
        rows = con.execute("SELECT url, hash, read_at, first_read, chars FROM page_read").fetchall()
    except Exception:  # noqa: BLE001
        return out
    for u, h, at, first, ch in rows:
        if u not in out or str(at or "") > str(out[u][1] or ""):
            out[u] = (h, at, first, ch)
    return out


def versions(con) -> list[tuple[str, str, str, str]]:
    """[(url, hash, read_at, first_read)] every stored text; [] without the table."""
    try:
        return [tuple(r) for r in con.execute("SELECT url, hash, read_at, first_read FROM page_read")]
    except Exception:  # noqa: BLE001
        return []


def newest(con, url: str) -> tuple[str, str] | None:
    """(text, read_at) of the newest stored text of a page, any spelling of its url; None."""
    from . import lineage
    from .still_on_page import _alts
    us = list(dict.fromkeys(_alts(url) + [url.rstrip("/"), url.rstrip("/") + "/"]))
    try:
        r = con.execute(f"SELECT hash, read_at FROM page_read WHERE url IN ({','.join('?' * len(us))}) "
                        f"ORDER BY read_at DESC, rowid DESC LIMIT 1", us).fetchone()
    except Exception:  # noqa: BLE001
        return None
    t = lineage.snapshot_text(con, r[0]) if r else None
    return (t, r[1]) if t else None


def stored_text(con, url: str) -> tuple[str | None, str | None]:
    """page_set.stored_text, or this store's text of the page when it is newer: (text, where)."""
    from . import page_set
    t, where = page_set.stored_text(con, url)
    p = newest(con, url)
    if p and (not t or (str(p[1]) > str(where or "").split(" ", 1)[-1] and prefer(len(p[0]), len(t)))):
        return p[0], f"page_read {p[1]}"
    return t, where


def training_text(con, url: str) -> str | None:
    """The only text a training set may use (the bot page promises it): the page's newest stored text, when that copy was
    first read on or after policy.TRAINING_TEXT_FROM. None otherwise, and always None while that date is empty."""
    from .. import policy
    from . import lineage
    if not policy.TRAINING_TEXT_FROM or not _has_table(con):
        return None
    r = con.execute("SELECT hash, first_read FROM page_read WHERE url=? ORDER BY read_at DESC, rowid DESC LIMIT 1",
                    (url,)).fetchone()
    return lineage.snapshot_text(con, r[0]) if r and str(r[1] or "") >= policy.TRAINING_TEXT_FROM else None


def report(con) -> dict:
    """The store's size: rows, urls, distinct texts, compressed bytes (all, and of the texts only this store names),
    characters, oldest / newest read, rows by job."""
    out = {"on": on(), "keep": KEEP, "retain_d": RETAIN_D, "chars_cap": chars_cap()}
    if not _has_table(con):
        return dict(out, table=False)
    r = con.execute("SELECT COUNT(*), COUNT(DISTINCT url), COUNT(DISTINCT hash), MIN(read_at), MAX(read_at) "
                    "FROM page_read").fetchone()
    out.update(rows=r[0], urls=r[1], texts=r[2], oldest=r[3], newest=r[4])
    s = con.execute("SELECT COALESCE(SUM(LENGTH(s.text)), 0), COALESCE(SUM(s.chars), 0), "
                    "COALESCE(SUM(CASE WHEN s.url IS NULL AND NOT EXISTS (SELECT 1 FROM deal_field f WHERE "
                    "f.page_hash=s.hash) AND NOT EXISTS (SELECT 1 FROM decision_page d WHERE d.hash=s.hash) "
                    "THEN LENGTH(s.text) ELSE 0 END), 0) FROM page_snapshot s WHERE s.hash IN "
                    "(SELECT DISTINCT hash FROM page_read)").fetchone()
    out.update(bytes=s[0], chars=s[1], bytes_only_here=s[2],
               mb=round(s[0] / 1e6, 1), mb_only_here=round(s[2] / 1e6, 1))
    out["by_job"] = {j or "": n for j, n in con.execute("SELECT job, COUNT(*) FROM page_read GROUP BY job")}
    return out
