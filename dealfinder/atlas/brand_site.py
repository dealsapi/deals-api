"""(2026-12-06, board #226) `jobs brand-site`: rows held as `site_contradicts` / `other_venue` on a brand's OWN site.

Rule v4's `other_venue` ("another stored venue's street or phone on a site that prints one place") was written for a
venue whose website is another business's. On 2026-12-06, 373 of its 406 active rows (128 venues) were on a site
whose "other venue" is a branch of the same business: the brand's own site. Rule v11 (tiers.classify 'sibling_site',
tiers.sibling_page) lets the cited page decide: a page tied to one other branch stays unserved
(`sibling_branch_page`), a page tied to no one place speaks for the brand and is served as stated at each branch.
New reads are judged by rule v11 at ingest; this job re-judges the rows stored before it. Store-only: no fetch, no
model.

  --dry-run (default)  report only: the rows the rule would move, by outcome;
  --apply --log F      each row of the class is judged again exactly as its next read would judge it
                       (tiers.tier_deal): the stored (venue, site) identity classified again from the two venue
                       records (no page is read for it), and tiers.judge on the stored text of the cited page (the
                       newest page_snapshot under any spelling of its address). Its deal_tier row and the
                       reclassified identity row are written. A row whose deal_tier or identity changed between
                       the plan and the lock is left alone. Every row written is logged to F whole, before and
                       after. Morning lock + refresh lock; a backup first;
  --undo --log F       puts back the logged rows that nothing changed since.

Rows with an owner decision are skipped. ATLAS_BRAND_SITE=0 serves every row the rule released as unserved again at
once (tiers.load reads features.without_brand_site), without an undo."""
from __future__ import annotations

import json
import os

from . import page_set, store, tiers
from .wrong_site import _ident_row, _owner_rows, _put, _snapshots_by_site, _tier_row


def class_ids(con) -> list[str]:
    """Active venue rows unserved for `site_contradicts` whose stored identity says `other_venue`."""
    return [r[0] for r in con.execute(
        "SELECT d.deal_id FROM deals d JOIN deal_tier t ON t.deal_id=d.deal_id WHERE d.status='active' AND "
        "d.scope='venue' AND t.tier='unserved' AND t.reasons LIKE '%site_contradicts%' AND "
        "json_extract(t.features,'$.identity_why')='other_venue' ORDER BY d.deal_id")]


def plan(con) -> dict:
    """What rule v11 makes of each row of the class. Each row is judged exactly as its next read would judge it
    (tiers.tier_deal): the STORED (venue, site) identity, classified again from the two venue records
    (tiers._sibling_ident; no page is read again for the identity), and tiers.judge on the stored text of the cited
    page. Reads only."""
    from . import siblings
    ids = class_ids(con)
    ev = store.deal_evidence(con, ids)
    owner = _owner_rows(con)
    rows_of: dict[tuple[str, str], list[tuple[str, tuple]]] = {}
    out = {"class_rows": len(ids), "rows": [], "owner_skipped": 0, "no_page": 0, "other_business": 0,
           "no_identity": 0, "by_outcome": {}, "released": 0, "released_venues": 0, "released_sites": 0}

    def bump(k, n=1):
        out["by_outcome"][k] = out["by_outcome"].get(k, 0) + n
    for did in ids:
        if did in owner:
            out["owner_skipped"] += 1
            continue
        got = tiers._row(con, did)
        u = (tiers.cited(ev.get(did, [])) or {}).get("url")
        if not got or not u:
            out["no_page"] += 1
            bump("no_page")
            continue
        rows_of.setdefault((got[3]["venue_id"], tiers.site_key(u)), []).append((did, got))
    sites = {s for _v, s in rows_of}
    snaps = _snapshots_by_site(con, sites)
    sidx = tiers.site_index(con)
    fields = tiers._fields(con, ids)
    ven, sit = set(), set()
    for (vid, site), items in sorted(rows_of.items()):
        v = items[0][1][3]
        stored = tiers.load_identity(con, vid, site)
        if not stored or stored.get("why") != "other_venue" or not stored.get("other_venue"):
            out["no_identity"] += len(items)         # judged `other_venue` by a read whose identity was not kept
            bump("no_identity", len(items))
            continue
        sig = tiers._sibling_ident(con, v, stored)
        if sig.get("why") != "sibling_site":
            out["other_business"] += len(items)
            bump("other_business", len(items))
            continue
        bctx = tiers.branch_ctx(con, v, tiers.identity_ctx(con, v, site, sidx))
        branch = tiers.multi_branch(con, v)
        before_ident = _ident_row(con, vid, site)
        for did, (d, tags, evs, _v) in items:
            u = (tiers.cited(evs) or {}).get("url")
            text = (snaps.get(site) or {}).get(u)
            if not text:
                # the same page under another spelling (http / https, www., a trailing slash): the row cites
                # "http://www.x.com/specials", its snapshot is kept under "https://www.x.com/specials"
                cu = siblings.canon_url(u)
                text = next((t for x, t in sorted((snaps.get(site) or {}).items()) if siblings.canon_url(x) == cu),
                            None) or page_set.stored_text(con, u)[0]
            if not text:
                out["no_page"] += 1
                bump("no_page")
                continue
            tier, reasons, f = tiers.judge(d, tags, evs, v, text, branch, ident=sig, fields=fields.get(did), bctx=bctx)
            f["brand_site_job"] = {"at": store.now_iso()}
            if tier != "unserved":
                # (review) every row the job releases goes back with ATLAS_BRAND_SITE=0, also one whose cited page
                # prints the venue's own street (judge marks only `sibling_site` rows)
                f.setdefault("without_brand_site", ["unserved", ["site_contradicts"]])
            bump(tier if tier != "unserved" else "unserved:" + ",".join(reasons))
            if tier != "unserved":
                ven.add(vid)
                sit.add(site)
            out["rows"].append({"deal_id": did, "venue_id": vid, "venue": v.get("name"), "addr": v.get("addr"),
                                "site": site, "url": u, "title": d.get("title"), "tier": tier, "reasons": reasons,
                                "features": f, "sig": sig, "ident_before": before_ident,
                                "tier_row": _tier_row(con, did), "sibling": sig.get("other_venue")})
    out["released"] = sum(1 for r in out["rows"] if r["tier"] != "unserved")
    out["released_venues"], out["released_sites"] = len(ven), len(sit)
    return out


def apply(con, rows: list[dict], log: str) -> dict:
    """Write each planned row's tier and its (venue, site) identity as classified again, logging both whole, before
    and after, to `log` (JSON lines). Caller holds the locks. Commits."""
    n_t = n_i = n_skip = 0
    done: set[tuple[str, str]] = set()
    with open(log, "a") as fh:
        for r in rows:
            before = _tier_row(con, r["deal_id"])
            ib = _ident_row(con, r["venue_id"], r["site"])
            key = (r["venue_id"], r["site"])
            if before != r.get("tier_row") or (key not in done and ib != r.get("ident_before")):
                n_skip += 1                  # the row or its site's identity was judged again since the plan: left alone
                continue
            if key not in done:
                done.add(key)
                w = con.execute("SELECT website FROM venues WHERE venue_id=?", (r["venue_id"],)).fetchone()
                tiers.write_identity(con, r["venue_id"], r["site"], r["sig"], w[0] if w else None)
                fh.write(json.dumps({"kind": "identity", "key": list(key), "before": ib,
                                     "after": _ident_row(con, *key)}, default=str) + "\n")
                n_i += 1
            tiers.write(con, r["deal_id"], r["tier"], r["reasons"], r["features"], r["url"],
                        (before or {}).get("page_checked"), src=(before or {}).get("src") or "page")
            fh.write(json.dumps({"kind": "tier", "deal_id": r["deal_id"], "before": before,
                                 "after": _tier_row(con, r["deal_id"])}, default=str) + "\n")
            n_t += 1
    con.commit()
    return {"tiers_written": n_t, "identities_written": n_i, "changed_since_plan": n_skip, "log": log}


def undo(con, log: str) -> dict:
    from . import wrong_site
    return wrong_site.undo(con, log)


def add_parser(sub) -> None:
    x = sub.add_parser("brand-site", help="(2026-12-06, atlas/brand_site.py) rows unserved as site_contradicts on a "
                                          "brand's own site that names a sibling branch, judged again by rule v11 "
                                          "from stored pages; dry run by default; --apply --log F, --undo --log F; "
                                          "store-only")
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
    if mode != "undo" and not tiers.brand_site_on():
        print(json.dumps({"error": "ATLAS_BRAND_SITE=0: the rule is off"}))
        return 2
    res: dict = {"mode": mode}
    if mode != "undo":
        res.update(plan(con))
    if mode in ("apply", "undo") and (mode == "undo" or res["rows"]):
        if not a.no_backup:
            from .jobs import backup_db
            res["backup"] = backup_db()
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="brand-site") as ok:
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                res[mode] = apply(con, res["rows"], a.log) if mode == "apply" else undo(con, a.log)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
    if a.report:
        open(a.report, "w").write(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: v for k, v in res.items() if k != "rows"}, indent=1, default=str))
    for r in [x for x in res.get("rows", []) if x["tier"] != "unserved"][:20]:
        print(f"  {r['tier']:<9} {str(r['venue'])[:28]:<28} {r['site'][:30]:<30} | {str(r['title'])[:50]}")
    return 0
