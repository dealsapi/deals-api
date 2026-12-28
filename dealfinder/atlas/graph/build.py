"""`jobs graph-build`: the store -> graph.db (DuckDB, servable public rows) + evidence.db (SQLite, the rest).

docs/GRAPH-ARCHITECTURE.md sections 3.2-3.5, plan PR 24; engine DuckDB by the owner's decision of 2026-12-08
(docs/ENGINE-REPROOF-2026-12-08.md). Supersedes the PR #177 prototype loader (proto/sqlite_graph/load.py).

- Never writes the store. It reads a `.backup` snapshot it makes itself (or one it is given), through the product's
  own serving code (tiers.load, search._closed_venues, scope.keep, chain_offers.served / chain_copies / is_branch /
  ghost_branches, rank.attach_brand_deals, menu_prices.kind), so the graph holds exactly the offers the ask path could
  answer and nothing here re-implements a serving rule.
- Writes graph.<build_id>.db and evidence.<build_id>.db in the graph folder (conn.graph_dir), runs the checks, then
  renames both into place (graph.db, evidence.db). A failed check leaves the old files serving and the new ones
  removed. A running server picks the new build up on its next request (conn.Reader).
- The ask path takes its candidate set from graph.db (plan PR 25; on by default since plan PR 27, ATLAS_GRAPH_READ=0
  turns it off); rows are still read from the store at answer time. With no build, a stale one, or a failed check
  (the old build kept) the store's own read serves.
"""
from __future__ import annotations

import csv
import datetime as _dt
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import conn as C
from .schema import (EVIDENCE_COPY, EVIDENCE_DDL, FORBIDDEN_COLS, GRAPH_TABLES, INDEXES, SORT_BY, columns, ddl)

RES = 8
PARENTS = (6, 4)
PAD = 2                 # rings of empty cells kept around every occupied cell, so adjacency can cross a gap
TAG_DIMS = ("daypart", "category", "cuisine", "deal_type", "diet", "audience", "gate", "channel", "item", "family",
            "caveat", "basis")
TEXT_CAP = 500          # objects.TEXT_CAP: a served text property is cut here
KEEP_BUILDS = 2         # older graph.<id>.db / evidence.<id>.db left behind by failed swaps are removed


def h3_cell(lat, lon, res: int = RES) -> str | None:
    """store.h3_cell (plan PR 19): the rule venues.h3 is written with; used only for a row whose h3 is NULL."""
    from .. import store
    return store.h3_cell(lat, lon, res)


def _live_paths() -> list[Path]:
    here = Path(__file__).resolve()
    return [here.parents[3] / "data" / "atlas.db", Path.home() / "deals-api" / "data" / "atlas.db",
            Path.home() / "Desktop" / "deals-api" / "data" / "atlas.db"]


def snapshot(src: Path, dst: Path) -> Path:
    """A consistent copy of the store through SQLite's backup API (reads only; the store is never written)."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        d = sqlite3.connect(dst)
        s.backup(d)
        d.close()
    finally:
        s.close()
    return dst


def row_mark_seq(path: Path) -> tuple[int | None, str | None]:
    """(the highest row_mark seq, the row_mark epoch) of the store file the build reads, read before anything migrates
    it; (None, None) when that store lacks a trigger of the current body: then no row of this build can be vouched
    unchanged and the serving read re-reads every row from the store (search._deal_content; GRAPH-ARCHITECTURE 3.5)."""
    from .. import store
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        if not store.row_mark_ready(c):
            return None, None
        epoch = store.row_mark_epoch(c)
        if not epoch:
            return None, None
        return int(c.execute("SELECT coalesce(max(seq), 0) FROM row_mark").fetchone()[0]), epoch
    finally:
        c.close()


@contextmanager
def _reading(src: Path):
    """Point the product modules at the snapshot for the build, and back after."""
    from .. import store
    old_db, old_env = store.DB, os.environ.get("DEALFINDER_ATLAS_DB")
    saved = {k: os.environ.get(k) for k in ("ATLAS_REPLAY", "ATLAS_NOMINATIM_RUN_CAP")}
    store.DB = Path(src)
    os.environ["DEALFINDER_ATLAS_DB"] = str(src)
    os.environ.setdefault("ATLAS_REPLAY", "1")           # no network from anything the product modules touch
    os.environ.setdefault("ATLAS_NOMINATIM_RUN_CAP", "0")
    try:
        yield store.connect()
    finally:
        try:
            store.connect().close()
        except Exception:  # noqa: BLE001
            pass
        store._local.__dict__.clear() if hasattr(store, "_local") else None
        store.DB = old_db
        if old_env is None:
            os.environ.pop("DEALFINDER_ATLAS_DB", None)
        else:
            os.environ["DEALFINDER_ATLAS_DB"] = old_env
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _hm(s) -> int | None:
    try:
        h, m = str(s).split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:  # noqa: BLE001 - an unreadable time is "not stated"
        return None


def slots(w: dict) -> list[tuple]:
    """One typed window -> (dow, start_min, end_min, hours_stated, days_stated) rows, a window that crosses midnight
    split in two. Unstated hours are the whole day with hours_stated = 0: function on_at then uses the venue's
    opening hours (rank.open_at), never this row."""
    days = w.get("days")
    if isinstance(days, str):
        days = json.loads(days) if days else None
    days_stated = int(bool(days))
    days = [int(d) for d in days] if days else list(range(7))
    a, b = _hm(w.get("start_time")), _hm(w.get("end_time"))
    stated = int(a is not None or b is not None)
    a = 0 if a is None else a
    b = 1440 if b is None else b
    out = []
    for d in days:
        if b <= a and stated:                      # 22:00 to 02:00
            out.append((d, a, 1440, stated, days_stated))
            if b > 0:
                out.append(((d + 1) % 7, 0, b, stated, days_stated))
        else:
            out.append((d, a, b, stated, days_stated))
    return out


def _cap(v):
    return v if not isinstance(v, str) or len(v) <= TEXT_CAP else v[:TEXT_CAP]


def _past(valid_to, cutoff: str) -> bool:
    return bool(valid_to) and str(valid_to)[:10] < cutoff


def collect(con, build_date: str | None = None) -> dict:
    """Every graph row and every held row, from the store `con` is open on, by the product's serving code.
    Returns {"graph": {table: rows}, "held": rows, "pages": rows, "counts": {...}}."""
    import h3
    from .. import chain_offers, dishes, menu_prices, objects, rank, scope, search, tiers, windows
    from .. import venues as venues_mod
    build_date = build_date or _dt.date.today().isoformat()
    # a row past its valid_to is still loaded: "servable" depends on the moment asked (servable(offer, at)), which
    # only the answer knows; the ranker drops it then. It is counted (offers_past_valid_to), not hidden here
    cutoff = build_date
    q: dict = {}                                     # quality counts
    held: list[tuple] = []                           # (offer_id, kind, venue_id, brand_key, cell, reason, title, status)

    # ---- venues: on the map, not closed for good, in scope (search._nearby's rules, the whole map at once)
    vcols = [r[1] for r in con.execute("PRAGMA table_info(venues)")]
    want = ["venue_id", "name", "brand_key", "cuisine", "lat", "lon", "cell", "opening_hours", "addr", "website",
            "amenity", "source", "fetched_at"] + (["h3"] if "h3" in vcols else [])   # venues.h3 (plan PR 19)
    allv = [dict(zip(want, r)) for r in con.execute(f"SELECT {','.join(want)} FROM venues")]
    gone = search._closed_venues(con)
    open_ = [v for v in allv if v["venue_id"] not in gone]
    vs = scope.keep(con, open_)
    kept = {v["venue_id"] for v in vs}
    q["venues_store"], q["venues_closed"], q["venues_out_of_scope"] = len(allv), len(allv) - len(open_), len(open_) - len(vs)
    hours_src = {}
    for k, val in con.execute("SELECT k, v FROM meta WHERE k LIKE 'hours:%'"):
        try:
            hours_src[k[6:]] = json.loads(val).get("src")
        except Exception:  # noqa: BLE001
            pass
    ghosts = chain_offers.ghost_branches(con)
    no_cell = h3_computed = 0
    for v in vs:
        if not v.get("h3"):                      # the column is the cell; a NULL (not backfilled) is computed, counted
            v["h3"] = h3_cell(v["lat"], v["lon"])
            h3_computed += 1
        no_cell += v["h3"] is None
        b = chain_offers.is_branch(v) if v.get("brand_key") else None
        v["branch_of"] = None if (b and v["venue_id"] in ghosts) else b
        v["state"] = rank.state_of(v)
    q["venues_no_cell"], q["venues_h3_computed"] = no_cell, h3_computed
    vs = [v for v in vs if v["h3"]]
    by_id = {v["venue_id"]: v for v in vs}
    venue_rows = [(v["venue_id"], v["name"], v["amenity"], v["cuisine"], v["lat"], v["lon"], v["h3"], v["addr"],
                   v["state"], v["website"], v["opening_hours"], v["branch_of"], v["source"], v["fetched_at"],
                   hours_src.get(v["venue_id"])) for v in vs]

    # ---- venue deals: active, at a venue on the map, a served tier, not a copy of a chain offer
    dcols = [r[1] for r in con.execute("PRAGMA table_info(deals)")]
    own = []
    for r in con.execute("SELECT * FROM deals WHERE scope='venue'"):
        d = dict(zip(dcols, r))
        v = by_id.get(d["venue_id"])
        cell = v["h3"] if v else None
        if d["status"] != "active":
            held.append((d["deal_id"], "venue_deal", d["venue_id"], None, cell, "status:" + str(d["status"]),
                         d["title"], d["status"]))
        elif v is None:
            why = "venue_closed" if d["venue_id"] in gone else "venue_out_of_scope" if d["venue_id"] not in kept \
                else "venue_no_cell"
            held.append((d["deal_id"], "venue_deal", d["venue_id"], None, None, why, d["title"], d["status"]))
        else:
            own.append({**d, "venue": v})
    tier = tiers.load(con, [d["deal_id"] for d in own])
    keep = []
    for d in own:
        t = tier.get(d["deal_id"])
        if t and (t["tier"] == "unserved" or t["src"] == "osm"):
            held.append((d["deal_id"], "venue_deal", d["venue_id"], None, d["venue"]["h3"],
                         "tier_unserved" if t["tier"] == "unserved" else "osm_lead", d["title"], d["status"]))
        else:
            keep.append(d)
    own = keep
    from ..store import SHOWN_DIMS
    ids = [d["deal_id"] for d in own]
    tags: dict = {}
    evid: dict = {}
    conds: dict = {}
    has_cond = con.execute("SELECT 1 FROM sqlite_master WHERE name='deal_condition'").fetchone()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for a, dim, val in con.execute(f"SELECT deal_id, dim, value FROM tags WHERE deal_id IN ({marks}) AND {SHOWN_DIMS}", chunk):
            tags.setdefault(a, {}).setdefault(dim, []).append(val)
        for row in con.execute("SELECT deal_id, url, host, kind, quote, source_date, page_confirmed, checked_at "
                               f"FROM evidence WHERE deal_id IN ({marks})", chunk):
            evid.setdefault(row[0], []).append(dict(zip(("deal_id", "url", "host", "kind", "quote", "source_date",
                                                         "page_confirmed", "checked_at"), row)))
        if has_cond:
            for row in con.execute("SELECT deal_id, ord, kind, value, amount, applies_to, text FROM deal_condition "
                                   f"WHERE deal_id IN ({marks})", chunk):
                conds.setdefault(row[0], []).append(row)
    for d in own:
        d["tags"], d["evidence"] = tags.get(d["deal_id"], {}), evid.get(d["deal_id"], [])
    copies = chain_offers.chain_copies(con, own)
    keep = []
    for d in own:
        if d["deal_id"] in copies:
            held.append((d["deal_id"], "venue_deal", d["venue_id"], None, d["venue"]["h3"], "chain_copy", d["title"],
                         d["status"]))
        else:
            keep.append(d)
    own = keep
    ids = [d["deal_id"] for d in own]
    wins = windows.load(con, ids)
    dlinks = dishes.load(con, ids)
    n_menu = 0
    G = {t: [] for t in GRAPH_TABLES}
    for d in own:
        v, oid = d["venue"], d["deal_id"]
        dd = {**d, "days": rank._jlist(d["days"]) if isinstance(d.get("days"), str) else d.get("days")}
        try:
            mk = menu_prices.kind(dd) if menu_prices.on() else None
        except Exception:  # noqa: BLE001 - the split is a read-time label; a row it cannot read stays a deal
            mk = None
        n_menu += bool(mk)
        ev = search._owner_first(d, d["evidence"])
        t = (tier.get(oid) or {}).get("tier")
        G["offer"].append((oid, "venue_deal", v["venue_id"], None, _cap(d["title"]), _cap(d["summary"]),
                           d["deal_type"], d["price"], d["regular_price"], d["savings_abs"], d["savings_pct"],
                           d["valid_from"], d["valid_to"], d["channel"], d["code"], None, t, d["trust"],
                           "menu_price" if mk else "deal", d["last_checked"], ev[0]["url"] if ev else None,
                           t or d["trust"]))
        G["offer_at"].append((oid, v["venue_id"], "venue_deal", v["h3"], v["lat"], v["lon"]))
        for w in wins.get(oid, []):
            G["time_window"].append((oid, w["ord"], json.dumps(w["days"]) if w["days"] else None, w["days_basis"],
                                     w["start_time"], w["end_time"], w["hours_basis"], w["crosses_midnight"]))
            G["window_slot"] += [(oid, *s) for s in slots(w)]
        seen: dict = {}
        for x in dlinks.get(oid, []):
            if x.get("dish_id"):
                k = x["dish_id"]
                seen[k] = (max(seen.get(k, (0, None))[0], int(x["ord"] >= 0)), x["via"])
        G["offers_dish"] += [(oid, k, n, via) for k, (n, via) in seen.items()]
        for n, it in enumerate(rank._jlist(d.get("items")) or []):
            if isinstance(it, dict):
                G["offer_item"].append((oid, n, _cap(it.get("name")), it.get("price"), it.get("regular_price")))
        G["offer_tag"] += [(oid, dim, val) for dim, vals in d["tags"].items() if dim in TAG_DIMS for val in set(vals)]
        G["evidence"] += [(oid, e["url"], e["host"], e["kind"], _cap(e["quote"]), e["page_confirmed"], e["checked_at"],
                           v["h3"]) for e in {e["url"]: e for e in ev if e.get("url")}.values()]
        G["offer_condition"] += [(oid, o, k, val, am, ap, _cap(tx)) for (_, o, k, val, am, ap, tx) in conds.get(oid, [])]
    q["venue_deals_served"], q["menu_price_rows"] = len(own), n_menu

    # ---- chain offers, and every branch each one holds at (rank.attach_brand_deals, one branch at a time)
    bks = [r[0] for r in con.execute("SELECT DISTINCT brand_key FROM chain_offer")]
    served = chain_offers.served(con, bks)
    served_ids = {o["deal_id"] for o in served}
    for oid, bk, title, status in con.execute("SELECT offer_id, brand_key, title, status FROM chain_offer"):
        if oid not in served_ids:
            held.append((oid, "chain_offer", None, bk, None, "chain_not_served:" + str(status), title, status))
    by_brand: dict = {}
    for o in served:
        by_brand.setdefault(o["brand_key"], []).append(o)
    branches: dict = {}
    for v in vs:
        if v["branch_of"]:
            branches.setdefault(v["branch_of"], []).append(v)
    at_chain = []
    for bk, os_ in by_brand.items():
        for v in branches.get(bk, []):
            for d in rank.attach_brand_deals(os_, [{**v, "distance_m": 0}]):
                at_chain.append((d["deal_id"], v["venue_id"], "chain_offer", v["h3"], v["lat"], v["lon"]))
    placed = {r[0] for r in at_chain}
    n_chain = 0
    for bk, os_ in by_brand.items():
        for o in os_:
            oid = o["deal_id"]
            if oid not in placed:
                held.append((oid, "chain_offer", None, bk, None, "chain_no_branch_on_map", o["title"], o.get("status")))
                continue
            n_chain += 1
            ev = o.get("evidence") or []
            G["offer"].append((oid, "chain_offer", None, bk, _cap(o["title"]), _cap(o.get("summary")),
                               o.get("deal_type"), o.get("price"), o.get("regular_price"), o.get("savings_abs"),
                               o.get("savings_pct"), o.get("valid_from"), o.get("valid_to"), o.get("channel"),
                               o.get("code"), o.get("regions") if isinstance(o.get("regions"), str) or o.get("regions") is None
                               else json.dumps(o.get("regions")), None, o.get("trust"), "deal", o.get("last_checked"),
                               ev[0]["url"] if ev else None, o.get("trust")))
            for n, w in enumerate(o.get("windows") or []):
                G["time_window"].append((oid, n, json.dumps(w.get("days")) if w.get("days") else None,
                                         w.get("days_basis"), w.get("start_time"), w.get("end_time"),
                                         w.get("hours_basis"), int(bool(w.get("crosses_midnight")))))
                G["window_slot"] += [(oid, *s) for s in slots(w)]
            if not o.get("windows"):
                G["window_slot"] += [(oid, d, 0, 1440, 0, 0) for d in range(7)]
            G["offers_dish"] += [(oid, k, 1, "chain") for k in dict.fromkeys(o.get("dishes") or [])]
            for n, it in enumerate(rank._jlist(o.get("items")) or []):
                if isinstance(it, dict):
                    G["offer_item"].append((oid, n, _cap(it.get("name")), it.get("price"), it.get("regular_price")))
            G["offer_tag"] += [(oid, dim, str(val)) for dim, vals in (o.get("tags") or {}).items() if dim in TAG_DIMS
                               for val in set(vals or [])]
            G["evidence"] += [(oid, e["url"], e.get("host"), e.get("kind"), _cap(e.get("quote")),
                               e.get("page_confirmed"), e.get("checked_at"), None)
                              for e in {e["url"]: e for e in ev if e.get("url")}.values()]
    G["offer_at"] += list({(r[0], r[1]): r for r in at_chain}.values())
    q["chain_offers_served"], q["chain_offer_at_rows"] = n_chain, len(at_chain)

    # ---- vocabulary, brands
    nodes, broader, contains = objects._dish_rows()
    G["dish"] = [n[:7] for n in nodes]
    G["dish_broader"] = list({(c, p): (c, p, lo) for c, p, lo in broader}.values())
    G["dish_contains"] = list(dict.fromkeys(contains))
    # the engine's own dish reach, materialised: a query cannot recurse, and 428 is-a links are two or more levels
    # deep, so one dish_broader hop under-reads an ask (review of #209)
    from .. import ontology as _onto
    G["dish_reach"] = [(a, d, _onto.distance(a, d)) for a in _onto.DISH for d in sorted(_onto.reach(a))]
    names = dict(con.execute("SELECT brand_key, name FROM brands"))
    G["brand"] = [(bk, names.get(bk) or bk, len(b)) for bk, b in branches.items()]
    bc: dict = {}
    for bk, b in branches.items():
        for v in b:
            bc[(bk, v["h3"])] = bc.get((bk, v["h3"]), 0) + 1
    G["brand_cell"] = [(bk, c, n) for (bk, c), n in bc.items()]
    G["venue"] = venue_rows

    # ---- locations: occupied cells, PAD rings of empty ones, parents, adjacency, time zone; areas
    occ: dict = {}
    for v in vs:
        occ[v["h3"]] = occ.get(v["h3"], 0) + 1
    n_off: dict = {}
    for row in G["offer_at"]:
        n_off[row[3]] = n_off.get(row[3], 0) + 1
    cells = set(occ)
    for c in list(occ):
        cells.update(h3.grid_disk(c, PAD))
    tz_cache: dict = {}

    def tz(c6: str) -> str:
        if c6 not in tz_cache:
            la, lo = h3.cell_to_latlng(c6)
            tz_cache[c6] = venues_mod.tz_of(la, lo)
        return tz_cache[c6]

    parents: dict = {}
    for c in cells:
        la, lo = h3.cell_to_latlng(c)
        p6 = h3.cell_to_parent(c, PARENTS[0])
        parents[p6] = h3.cell_to_parent(p6, PARENTS[1])
        G["location"].append((c, RES, la, lo, p6, tz(p6), occ.get(c, 0), n_off.get(c, 0)))
        G["location_adj"] += [(c, n) for n in h3.grid_ring(c, 1) if n in cells]
    agg6: dict = {}
    for c, n in occ.items():
        p6 = h3.cell_to_parent(c, PARENTS[0])
        a = agg6.setdefault(p6, [0, 0])
        a[0] += n
    for c, n in n_off.items():
        agg6.setdefault(h3.cell_to_parent(c, PARENTS[0]), [0, 0])[1] += n
    for p6, p4 in parents.items():
        la, lo = h3.cell_to_latlng(p6)
        G["location"].append((p6, PARENTS[0], la, lo, p4, tz(p6), *agg6.get(p6, (0, 0))))
    for p4 in set(parents.values()):
        la, lo = h3.cell_to_latlng(p4)
        G["location"].append((p4, PARENTS[1], la, lo, None, None, 0, 0))
    tile_area: dict = {}
    has_area = con.execute("SELECT 1 FROM sqlite_master WHERE name='onboarded_area'").fetchone()
    for key, name, status, tiles_, nv, nd, at in (con.execute(
            "SELECT area_key, name, status, tiles, venues, deals, last_run_at FROM onboarded_area") if has_area else []):
        G["area"].append((key, name, status, nv, nd, at))
        for tl in json.loads(tiles_ or "[]"):
            tile_area.setdefault(tl, []).append(key)
    ac = set()
    for c in occ:
        la, lo = h3.cell_to_latlng(c)
        for key in tile_area.get(venues_mod.tile_of(la, lo), []):
            ac.add((key, c))
    G["area_cell"] = sorted(ac)
    q["cells_occupied"], q["cells_with_offer"], q["cells_total"] = len(occ), len(n_off), len(cells)

    # ---- pages (evidence.db only): which page was read for which venue; no text is copied
    pages: dict = {}
    for url, owner, at, chars, hsh in con.execute(
            "SELECT url, owner, MAX(read_at), MAX(chars), MAX(hash) FROM page_read GROUP BY url") \
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='page_read'").fetchone() else []:
        v = by_id.get(owner)
        pages[url] = (url, owner, v["h3"] if v else None, at, chars, "page_read", hsh)
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='site_page'").fetchone():
        for url, vid, at, chars in con.execute("SELECT url, venue_id, read_at, chars FROM site_page"):
            if url not in pages:
                v = by_id.get(vid)
                pages[url] = (url, vid, v["h3"] if v else None, at, chars, "site_page", None)

    # ---- quality counts (section 3.5: tracked, and the hard ones fail the build in check())
    offer_ids = {r[0] for r in G["offer"]}
    with_win = {r[0] for r in G["window_slot"]}
    with_ev = {r[0] for r in G["evidence"]}
    with_dish = {r[0] for r in G["offers_dish"]}
    stated = {r[0] for r in G["window_slot"] if r[4] or r[5]}
    q["offers"] = len(offer_ids)
    q["offers_no_window"] = len(offer_ids - with_win)
    q["offers_no_evidence"] = len(offer_ids - with_ev)
    q["offers_no_dish"] = len(offer_ids - with_dish)
    q["offers_days_and_hours_unstated"] = len(offer_ids - stated)
    q["offers_no_location"] = len(offer_ids - {r[0] for r in G["offer_at"]})
    q["offers_past_valid_to"] = sum(1 for r in G["offer"] if _past(r[12], cutoff))
    q["held_rows"] = len(held)
    q["held_by_reason"] = {}
    for h in held:
        r = h[5].split(":")[0]
        q["held_by_reason"][r] = q["held_by_reason"].get(r, 0) + 1
    return {"graph": G, "held": held, "pages": list(pages.values()), "counts": q, "build_date": build_date,
            "cutoff": cutoff}


def _write_duck(path: Path, G: dict, meta: dict, tmp: Path) -> None:
    """graph.db through CSV files (DuckDB's own reader; no extension, no pyarrow), each table sorted for pruning."""
    import duckdb
    con = duckdb.connect(str(path))
    try:
        for t, rows in G.items():
            if t == "build_meta":
                continue
            f = tmp / f"{t}.csv"
            with open(f, "w", newline="") as fh:
                w = csv.writer(fh, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
                for r in rows:
                    w.writerow(["\\N" if x is None else x for x in r])
            cols = GRAPH_TABLES[t]["cols"]
            spec = "{" + ", ".join(f"'{c}': '{ty}'" for c, ty, _ in cols) + "}"
            order = f" ORDER BY {SORT_BY[t]}" if t in SORT_BY else ""
            con.execute(ddl(t))
            if rows:
                con.execute(f"INSERT INTO {t} SELECT * FROM read_csv('{f}', header=false, columns={spec}, "
                            f"nullstr='\\N', quote='\"', escape='\"', auto_detect=false, strict_mode=false){order}")
            f.unlink()
        con.execute(ddl("build_meta"))
        con.executemany("INSERT INTO build_meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])
        for ix in INDEXES:
            con.execute(ix)
        con.execute("CHECKPOINT")
    finally:
        con.close()


def _write_evidence(path: Path, src_con, held: list, pages: list, meta: dict) -> dict:
    e = sqlite3.connect(path)
    e.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + EVIDENCE_DDL)
    e.executemany("INSERT OR IGNORE INTO held_offer VALUES (?,?,?,?,?,?,?,?)", held)
    e.executemany("INSERT OR IGNORE INTO page VALUES (?,?,?,?,?,?,?)", pages)
    copied = {}
    for tb in EVIDENCE_COPY:
        row = src_con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tb,)).fetchone()
        if not row:
            continue
        e.execute(row[0])
        cur = src_con.execute(f"SELECT * FROM {tb}")
        n = len(cur.description)
        rows = cur.fetchall()
        e.executemany(f"INSERT INTO {tb} VALUES ({','.join('?' * n)})", rows)
        copied[tb] = len(rows)
    e.executemany("INSERT INTO meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in {**meta, "copied": copied}.items()])
    e.commit()
    e.close()
    return copied


def check(graph: Path, held: list, counts: dict, cutoff: str) -> list[str]:
    """The checks before the swap (section 3.5, SQL counts). Returns the failures; empty = the build may go live."""
    fails = []
    con = C.connect_query(graph)
    try:
        one = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
        if one("SELECT COUNT(*) FROM offer") == 0:
            fails.append("no offers")
        if one("SELECT COUNT(*) FROM venue WHERE cell IS NULL"):
            fails.append("venue without a cell")
        if one("SELECT COUNT(*) FROM offer_at WHERE cell IS NULL"):
            fails.append("offer_at without a cell")
        n = one("SELECT COUNT(*) FROM offer o WHERE NOT EXISTS (SELECT 1 FROM offer_at a WHERE a.offer_id = o.offer_id)")
        if n:
            fails.append(f"{n} offers with no location")
        n = one("SELECT COUNT(*) FROM offer o WHERE NOT EXISTS (SELECT 1 FROM window_slot w WHERE w.offer_id = o.offer_id)")
        if n:
            fails.append(f"{n} offers with no window slot")
        n = one("SELECT COUNT(*) FROM offer_at a WHERE NOT EXISTS (SELECT 1 FROM venue v WHERE v.venue_id = a.venue_id)")
        if n:
            fails.append(f"{n} offer_at rows at a venue not in the graph")
        held_ids = sorted({h[0] for h in held})
        if held_ids:
            hits = 0
            for i in range(0, len(held_ids), 5000):
                hits += con.execute("SELECT COUNT(*) FROM offer WHERE offer_id IN (SELECT unnest(?::VARCHAR[]))",
                                    [held_ids[i:i + 5000]]).fetchone()[0]
            # a chain offer held at one branch can be served at another; only venue deals are one row = one place
            vd_held = sorted({h[0] for h in held if h[1] == "venue_deal"})
            vhits = 0
            for i in range(0, len(vd_held), 5000):
                vhits += con.execute("SELECT COUNT(*) FROM offer WHERE kind='venue_deal' AND offer_id IN "
                                     "(SELECT unnest(?::VARCHAR[]))", [vd_held[i:i + 5000]]).fetchone()[0]
            if vhits:
                fails.append(f"{vhits} held venue deals in graph.db")
        cols = con.execute("SELECT table_name, column_name FROM information_schema.columns").fetchall()
        bad = [f"{t}.{c}" for t, c in cols if c.lower() in FORBIDDEN_COLS]
        if bad:
            fails.append("forbidden columns in graph.db: " + ", ".join(bad))
        tables = {t for t, _ in cols}
        extra = tables - set(GRAPH_TABLES)
        if extra:
            fails.append("undeclared tables in graph.db: " + ", ".join(sorted(extra)))
    finally:
        con.close()
    return fails


def _swap(d: Path, build_id: str) -> None:
    """Put the new pair live in one rename each. graph.<build_id>.db stays as a second name (hard link) of the live
    graph: DuckDB keeps one database instance per path in a process, so a reader opens the build by its own name
    (conn.Reader finds it by inode) and a swap never hands it the old instance. evidence.db is never read by a
    request, so the order between the two renames does not matter."""
    nxt = d / f".graph.{build_id}.next"
    os.link(d / f"graph.{build_id}.db", nxt)
    os.replace(nxt, d / C.GRAPH_FILE)
    os.replace(d / f"evidence.{build_id}.db", d / C.EVIDENCE_FILE)


def _tidy(d: Path) -> None:
    """Drop the build names past the newest KEEP_BUILDS, never the live one (a process may still have an old one
    open: unlinking a name does not close it)."""
    try:
        live = os.stat(d / C.GRAPH_FILE).st_ino
    except FileNotFoundError:
        live = None
    olds = sorted((p for p in d.glob("graph.*.db") if os.stat(p).st_ino != live), key=lambda p: p.stat().st_mtime)
    for p in olds[:-KEEP_BUILDS] if len(olds) > KEEP_BUILDS else []:
        p.unlink(missing_ok=True)
        (d / p.name.replace("graph.", "evidence.", 1)).unlink(missing_ok=True)


def build(src: Path | str | None = None, out_dir: Path | str | None = None, snapshot_first: bool = True,
          build_date: str | None = None, swap: bool = True, parity: str = "off") -> dict:
    """Build both files from the store (default store.DB) into out_dir (default conn.graph_dir()), check, swap.
    snapshot_first: copy the store with the backup API first and read the copy (the morning job's way); False reads
    `src` as given (it must not be a live store). parity: off | sample | full (parity.py) before the swap."""
    from .. import store
    src = Path(src or store.DB).resolve()
    out = Path(out_dir or C.graph_dir())
    out.mkdir(parents=True, exist_ok=True)
    build_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
    t0 = time.perf_counter()
    tmp = Path(tempfile.mkdtemp(prefix="graph-build-", dir=out))
    steps: dict = {}
    try:
        if snapshot_first:
            snap = snapshot(src, tmp / "snapshot.db")
            steps["snapshot_s"] = round(time.perf_counter() - t0, 1)
        else:
            if any(src == p.resolve() for p in _live_paths() if p.exists()):
                raise SystemExit(f"refused: {src} is a live store; build from a .backup copy or use the snapshot")
            snap = src
        from .. import ontology as _onto
        mark_seq, mark_epoch = row_mark_seq(snap)
        with _reading(snap) as con:
            t = time.perf_counter()
            got = collect(con, build_date)
            steps["collect_s"] = round(time.perf_counter() - t, 1)
            meta = {"build_id": build_id, "built_at": time.time(), "build_date": got["build_date"],
                    "ontology_hash": _onto.ONTO_HASH, "h3_res": RES, "pad_rings": PAD,
                    "engine": "duckdb " + __import__("duckdb").__version__, "source": src.name,     # the file name only: no local path in an agent-readable file
                    "counts": got["counts"], "row_mark_seq": mark_seq,
                    "row_mark_epoch": mark_epoch}
            g, e = out / f"graph.{build_id}.db", out / f"evidence.{build_id}.db"
            t = time.perf_counter()
            _write_duck(g, got["graph"], meta, tmp)
            steps["write_graph_s"] = round(time.perf_counter() - t, 1)
            t = time.perf_counter()
            meta["evidence_copied"] = _write_evidence(e, con, got["held"], got["pages"], meta)
            steps["write_evidence_s"] = round(time.perf_counter() - t, 1)
            fails = check(g, got["held"], got["counts"], got["cutoff"])
            par = None
            if parity != "off" and not fails:
                from . import parity as P
                t = time.perf_counter()
                par = P.run(g, mode=parity)
                steps["parity_s"] = round(time.perf_counter() - t, 1)
                if par["differ_cells"]:
                    fails.append(f"parity: {par['differ_cells']} of {par['cells']} cells differ")
        info = {"build_id": build_id, "graph": str(out / C.GRAPH_FILE), "evidence": str(out / C.EVIDENCE_FILE),
                "counts": got["counts"], "steps": steps, "fails": fails, "parity": par,
                "size_mb": {"graph": round(g.stat().st_size / 1e6, 1), "evidence": round(e.stat().st_size / 1e6, 1)}}
        if fails:
            g.unlink(missing_ok=True)
            e.unlink(missing_ok=True)
            info["swapped"] = False
        elif swap:
            _swap(out, build_id)
            info["swapped"] = True
        else:
            info["swapped"] = False
            info["graph"], info["evidence"] = str(g), str(e)
        _tidy(out)
        info["seconds"] = round(time.perf_counter() - t0, 1)
        return info
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
