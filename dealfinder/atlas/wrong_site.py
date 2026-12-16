"""(2026-12-04, board #102) `jobs wrong-site`: served venue rows read from a site whose stored pages place it in
another town than the venue (tiers.far_site: a ZIP or "<city>, <ST>" the site prints, far from the venue, nothing near
it, no phone of the venue's area). Store-only: no fetch, no model.

New rows are judged by the same rule at ingest (tiers.tier_deal -> site_identity -> classify 'contradicts' /
'far_site': stored, never served). This job finds the rows stored before the rule:

  --dry-run (default)  report only: rows, venues and sites found, each with the places the site states;
  --apply --log F      each row found is written unserved with reason site_contradicts (deal_tier, as `jobs tiers`
                       would; features.without_far_site keeps the tier it had). No identity row is written (it would
                       be read from snapshots without JSON-LD, which `jobs tiers` never stores; review). A row whose
                       deal_tier changed between the plan and the lock is left alone. Every row written is logged to
                       F with its whole row before and after. Morning lock + refresh lock; a backup first;
  --undo --log F       puts back the logged rows that nothing changed since (a row re-judged since is left alone).

Pages read: for each (venue, site) of a served row, the newest stored snapshot of every page of that site the store
holds (page_snapshot), and the site's saved home / contact pages (site_page). Rows with an owner decision are skipped
(the owner's decision wins). A later `jobs tiers` reads the same rule, so it keeps what --apply wrote (and an --undo
only lasts until the next re-judgment of the row while the rule is on). ATLAS_FAR_SITE=0 serves the rows this job
took out as they were at once (tiers.load reads without_far_site); rows ingest stored unserved by far_site come back
at their next read (tier_deal reads a stored far_site identity again)."""
from __future__ import annotations

import json
import os

from . import store, tiers


def _owner_rows(con) -> set:
    try:
        return {r[0] for r in con.execute("SELECT DISTINCT deal_id FROM deal_override")}
    except Exception:  # noqa: BLE001 - no table: no owner decisions
        return set()


def _snapshots_by_site(con, sites: set[str]) -> dict[str, dict[str, str]]:
    """{site: {url: text}} of the newest stored snapshot of every page of these sites."""
    from . import lineage
    newest: dict[str, tuple[str, str]] = {}
    for u, h, at in con.execute("SELECT url, hash, at FROM page_snapshot WHERE url IS NOT NULL"):
        if tiers.site_key(u) in sites and (u not in newest or str(at or "") >= newest[u][1]):
            newest[u] = (h, str(at or ""))
    out: dict[str, dict[str, str]] = {}
    for u, (h, _at) in newest.items():
        t = lineage.snapshot_text(con, h)
        if t:
            out.setdefault(tiers.site_key(u), {})[u] = t
    return out


def plan(con) -> dict:
    """The served venue rows whose site contradicts the venue's place by far_site. Reads only."""
    from . import site_pages
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                     "COALESCE(found_by,'') != ?", (tiers.OSM_FOUND_BY,))]
    cur = tiers.load(con, ids)
    served = [i for i in ids if (cur.get(i) or {}).get("tier") in ("confirmed", "stated")]
    ev = store.deal_evidence(con, served)
    owner = _owner_rows(con)
    groups: dict[tuple[str, str], list[str]] = {}
    vid_of = dict(con.execute(f"SELECT deal_id, venue_id FROM deals WHERE deal_id IN ({','.join('?' * len(served))})",
                              served).fetchall()) if served else {}
    for i in served:
        u = (tiers.cited(ev.get(i, [])) or {}).get("url")
        site = tiers.site_key(u) if u else ""
        if site and vid_of.get(i):
            groups.setdefault((vid_of[i], site), []).append(i)
    sites = {s for _v, s in groups}
    snaps = _snapshots_by_site(con, sites)
    saved = site_pages.texts_for_sites(con, sites)
    saved_by: dict[str, dict[str, str]] = {}
    for u, (t, _at) in saved.items():
        saved_by.setdefault(tiers.site_key(u), {})[u] = t
    sidx = tiers.site_index(con)
    out = {"served_rows": len(served), "venue_sites": len(groups), "rows": [], "flagged_rows": 0, "venues": 0,
           "sites": 0, "owner_skipped": 0, "no_page": 0, "other_contradicts_served": 0}
    venues_hit, sites_hit = set(), set()
    for (vid, site), dids in sorted(groups.items()):
        pages_d = {**saved_by.get(site, {}), **snaps.get(site, {})}
        if not pages_d:
            out["no_page"] += len(dids)
            continue
        got = tiers._row(con, dids[0])
        if not got:
            continue
        v = got[3]
        cited_u = (tiers.cited(ev.get(dids[0], [])) or {}).get("url")
        us = sorted(pages_d, key=tiers._site_order(cited_u))[:tiers.SITE_PAGES_MAX]
        try:
            lat, lon = float(v["lat"]), float(v["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not tiers.site_places([(u, pages_d[u]) for u in us], lat, lon)["far"]:
            # (far_site needs a far place stated: skip the store reads of identity_ctx, ~70 ms a venue)
            if any(x.get("identity") == "contradicts" for x in [tiers.load_identity(con, vid, site) or {}]):
                out["other_contradicts_served"] += len(dids)
            continue
        sig = tiers.site_identity(v, [(u, pages_d[u]) for u in us], tiers.identity_ctx(con, v, site, sidx))
        if sig["identity"] == "contradicts" and sig["why"] != "far_site":
            out["other_contradicts_served"] += len(dids)
            continue
        if sig["why"] != "far_site":
            continue
        for did in dids:
            if did in owner:
                out["owner_skipped"] += 1
                continue
            d = got[0] if did == dids[0] else (tiers._row(con, did) or [{}])[0]
            e = tiers.cited(ev.get(did, [])) or {}
            out["rows"].append({"deal_id": did, "venue_id": vid, "venue": v.get("name"), "addr": v.get("addr"),
                                "lat": v.get("lat"), "lon": v.get("lon"), "site": site, "title": d.get("title"),
                                "tier": cur[did]["tier"], "url": e.get("url"), "quote": e.get("quote"),
                                "far_site": sig["far_site"], "sig": sig, "tier_row": _tier_row(con, did)})
            venues_hit.add(vid)
            sites_hit.add(site)
    out["flagged_rows"], out["venues"], out["sites"] = len(out["rows"]), len(venues_hit), len(sites_hit)
    out["by_tier"] = {}
    for r in out["rows"]:
        out["by_tier"][r["tier"]] = out["by_tier"].get(r["tier"], 0) + 1
    return out


def _tier_row(con, did: str) -> dict | None:
    r = con.execute("SELECT * FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    return dict(r) if r else None


def _ident_row(con, vid: str, site: str) -> dict | None:
    r = con.execute("SELECT * FROM venue_site_identity WHERE venue_id=? AND site=?", (vid, site)).fetchone()
    return dict(r) if r else None


def _put(con, table: str, row: dict) -> None:
    cols = list(row)
    con.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [row[c] for c in cols])


def apply(con, rows: list[dict], log: str) -> dict:
    """Write each planned row unserved (reason site_contradicts) and its (venue, site) identity, logging both rows
    before and after to `log` (JSON lines). Caller holds the locks. Commits."""
    n_t = n_skip = 0
    with open(log, "a") as fh:
        for r in rows:
            before = _tier_row(con, r["deal_id"])
            if before != r.get("tier_row"):
                n_skip += 1                # (review) re-judged since the plan was read (outside the lock): left alone
                continue
            feat = json.loads((before or {}).get("features") or "{}")
            feat.update(identity="contradicts", far_site=r["far_site"], wrong_site_job={"at": store.now_iso()},
                        without_far_site=[(before or {}).get("tier") or "stated", (before or {}).get("reasons") or ""])
            tiers.write(con, r["deal_id"], "unserved", ["site_contradicts"], feat,
                        (before or {}).get("url") or r.get("url"), (before or {}).get("page_checked"),
                        src=(before or {}).get("src") or "page")
            fh.write(json.dumps({"kind": "tier", "deal_id": r["deal_id"], "before": before,
                                 "after": _tier_row(con, r["deal_id"])}, default=str) + "\n")
            n_t += 1
    con.commit()
    return {"tiers_written": n_t, "changed_since_plan": n_skip, "log": log}


def undo(con, log: str) -> dict:
    """Put back every logged row whose current state is still what --apply wrote. Commits."""
    if not log or not os.path.exists(log):
        raise SystemExit(f"refused: --undo needs the --log of the --apply run ({log!r} not found)")
    out = {"restored": 0, "changed_since": 0}
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e["kind"] == "tier":
            now, table, where = _tier_row(con, e["deal_id"]), "deal_tier", ("deal_id=?", (e["deal_id"],))
        elif e["kind"] == "identity":
            now, table, where = _ident_row(con, *e["key"]), "venue_site_identity", \
                ("venue_id=? AND site=?", tuple(e["key"]))
        else:
            continue
        if now != e["after"]:
            out["changed_since"] += 1
            continue
        if e["before"] is None:
            con.execute(f"DELETE FROM {table} WHERE {where[0]}", where[1])
        else:
            _put(con, table, e["before"])
        out["restored"] += 1
    con.commit()
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("wrong-site", help="(2026-12-04, atlas/wrong_site.py) served venue rows read from a site whose "
                                          "stored pages place it in another town than the venue (tiers.far_site); "
                                          "dry run by default; --apply --log F writes them unserved, --undo --log F "
                                          "puts them back; store-only")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="JSON lines of every row written (--apply appends, --undo reads)")
    x.add_argument("--report", default=None, help="the full plan as JSON")
    x.add_argument("--no-backup", action="store_true")


def cli(a) -> int:
    from . import onboard, refresh
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode in ("apply", "undo") and not a.log:
        print(json.dumps({"error": f"--{mode} needs --log"}))
        return 2
    if mode == "undo" and not os.path.exists(a.log):
        print(json.dumps({"error": f"--undo: log {a.log!r} not found"}))
        return 2
    res: dict = {"mode": mode}
    if mode != "undo":
        res.update(plan(con))
    if mode in ("apply", "undo") and (mode == "undo" or res["rows"]):
        if not a.no_backup:
            from .jobs import backup_db
            res["backup"] = backup_db()
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="wrong-site") as ok:
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                res[mode] = apply(con, res["rows"], a.log) if mode == "apply" else undo(con, a.log)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
    if a.report:
        open(a.report, "w").write(json.dumps({k: v for k, v in res.items()}, indent=1, default=str))
    print(json.dumps({k: v for k, v in res.items() if k != "rows"}, indent=1, default=str))
    for r in res.get("rows", [])[:20]:
        far = ", ".join(f"{x['what']} {x['km']:.0f} km" for x in r["far_site"]["far"][:2])
        print(f"  {r['tier']:<9} {str(r['venue'])[:28]:<28} {r['site'][:30]:<30} {far}  | {str(r['title'])[:50]}")
    return 0
