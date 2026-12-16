"""(2026-12-06) Two store-only repairs for junk served after the venue-layer relay and the 12-06 gate. No fetch, no
model. Each is a dry run by default; --apply --log F writes and logs every row before and after; --undo --log F puts
back the logged rows that nothing changed since. Morning lock + refresh lock; a backup first (as `jobs wrong-site`).

`jobs relay-swaps` (board #270): the venue layers (`jobs relay-tiles`, the #124 rule "a social or directory page on
file is replaced") swapped a venue's website to an Overture site that is another business's: a San Diego food truck
"Taco Time Food Truck" got tacotimecanada.com (TacoTime, the Canadian chain) and its Canadian promotions were served.
A swap is a venue whose website is the Overture `website` fact and that has an Overture `website_prev` fact (the page
the relay replaced). It is wrong when the new site is the name's brand for another country or a foreign country
domain (layers.foreign_site), or its stored pages place it far from the venue (layers.far_by_pages, the rule of
`jobs wrong-site`), or it is named with --venue after a reading by hand (wausaumandarin.com, Wausau, Wisconsin, lent to
a "Mandarin Chinese Restaurant" in Somerville, Massachusetts: a far town in the host was tried as a rule and dropped,
docs/DECISIONS.md "Relay website swaps"). --apply puts website_prev back as the website, drops the two Overture facts, and writes the
venue's served rows read from the wrong site unserved with the site's identity (tiers.site_identity on the stored
pages: contradicts), and stores the site as website_refused (layer 'repair') so a later relay never lends it again
(layers.apply_overture reads it; a by-hand --venue repair has no rule of its own to keep it).

`jobs non-venues` (gate 12-06 P315): served rows of a venue that is an organisation, not a place to eat or drink
(layers.non_venue_org: a district or business association, a chamber of commerce, a tourism office, a restaurant
week, a food festival). "Gaslamp Quarter Association" (Overture, filed as a restaurant) served nine served rows (11 active) read from
gaslamp.org/specials/, the district's bars' happy hours. --apply writes them unserved, reason not_a_venue, as `jobs
tiers` now judges them (tiers.features not_a_venue); ATLAS_NON_VENUE=0 serves them again at once."""
from __future__ import annotations

import json
import os

from . import store, tiers
from .wrong_site import _ident_row, _owner_rows, _put, _tier_row


# ------------------------------------------------------------------------------------------------- relay swaps
def swaps(con) -> list[dict]:
    """Every venue whose website the Overture layer swapped from a page on file (website_prev) and still holds."""
    out = []
    for vid, prev, new, at, name, lat, lon, addr, web in con.execute(
            "SELECT p.venue_id, p.value, w.value, p.at, v.name, v.lat, v.lon, v.addr, v.website FROM venue_facts p "
            "JOIN venue_facts w ON w.venue_id=p.venue_id AND w.field='website' AND w.layer='overture' "
            "JOIN venues v ON v.venue_id=p.venue_id WHERE p.field='website_prev' AND p.layer='overture'"):
        if web == new and prev and prev != new:
            out.append({"venue_id": vid, "name": name, "lat": lat, "lon": lon, "addr": addr, "prev": prev,
                        "new": new, "at": at})
    return out


def _prev_class(url: str) -> str:
    from . import layers
    h = layers.host_of(url if "//" in url else "http://" + url)
    for name, hosts in (("social", layers.SOCIAL_HOSTS), ("directory", layers.DIRECTORY_HOSTS),
                        ("deal_listing", layers.DEAL_LISTING_HOSTS), ("blocked", layers.BLOCKED_HOSTS),
                        ("generated", layers.GENERATED_HOSTS), ("link_page", ("linktr.ee",))):
        if any(h == x or h.endswith("." + x) for x in hosts):
            return name
    return "own_or_malformed"


def _rows_on_site(con, vid: str, site: str) -> list[str]:
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE venue_id=? AND status='active'", (vid,))]
    ev = store.deal_evidence(con, ids)
    return [i for i in ids if tiers.site_key((tiers.cited(ev.get(i, [])) or {}).get("url") or "") == site]


def plan_swaps(con, named: set | None = None) -> dict:
    """The relay's swaps and the wrong ones among them; `named`: venue ids judged wrong by hand (--venue), taken
    only when they are relay swaps still in place. Reads only."""
    named = set(named or ())
    from . import layers
    all_ = swaps(con)
    out = {"swaps": len(all_), "by_prev": {}, "by_day": {}, "rows": [], "wrong": 0, "served_rows": 0}
    owner = _owner_rows(con)
    for s in all_:
        out["by_prev"][_prev_class(s["prev"])] = out["by_prev"].get(_prev_class(s["prev"]), 0) + 1
        out["by_day"][str(s["at"])[:10]] = out["by_day"].get(str(s["at"])[:10], 0) + 1
        new = s["new"] if "//" in s["new"] else "http://" + s["new"]
        why = "foreign_site" if layers.foreign_site(new, s) else "far_site" if layers.far_by_pages(con, s, new) else \
            "named" if s["venue_id"] in named else None
        if not why:
            continue
        site = tiers.site_key(new)
        dids = _rows_on_site(con, s["venue_id"], site)
        cur = tiers.load(con, dids) if dids else {}
        served = [i for i in dids if (cur.get(i) or {}).get("tier") in ("confirmed", "stated") and i not in owner]
        out["rows"].append({**s, "why": why, "site": site, "deal_ids": served,
                            "tier_rows": {i: _tier_row(con, i) for i in served},
                            "titles": [r[0] for i in served for r in
                                       con.execute("SELECT title FROM deals WHERE deal_id=?", (i,))]})
        out["served_rows"] += len(served)
    out["wrong"] = len(out["rows"])
    return out


def _facts(con, vid: str) -> list[list]:
    return [list(r) for r in con.execute("SELECT * FROM venue_facts WHERE venue_id=? AND layer='overture' AND field IN "
                                         "('website','website_prev')", (vid,))]


def _pages(con, site: str) -> list[tuple[str, str]]:
    from . import site_pages
    from .wrong_site import _snapshots_by_site
    pages = {u: t for u, (t, _at) in site_pages.texts_for_sites(con, [site]).items()}
    pages.update(_snapshots_by_site(con, {site}).get(site, {}))
    return [(u, pages[u]) for u in sorted(pages, key=tiers._site_order(None))[:tiers.SITE_PAGES_MAX]]


def apply_swaps(con, rows: list[dict], log: str) -> dict:
    """Put each wrong swap's website_prev back and write its served rows from the wrong site unserved. Commits."""
    from . import layers
    out = {"websites_restored": 0, "tiers_written": 0, "changed_since_plan": 0, "identity_not_contradicts": 0}
    with open(log, "a") as fh:
        for r in rows:
            vid = r["venue_id"]
            now = con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()
            if not now or now[0] != r["new"]:
                out["changed_since_plan"] += 1
                continue
            fh.write(json.dumps({"kind": "venue", "venue_id": vid, "before": {"website": r["new"], "facts": _facts(con, vid)},
                                 "after": {"website": r["prev"], "facts": []}}) + "\n")
            con.execute("UPDATE venues SET website=? WHERE venue_id=?", (r["prev"], vid))
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND layer='overture' AND field IN "
                        "('website','website_prev')", (vid,))
            # the relay never lends it again (layers.apply_overture reads website_refused)
            con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                        (vid, "website_refused", layers.refused_key(r["new"]), "repair", "relay-swaps", r["why"],
                         store.now_iso()))
            out["websites_restored"] += 1
            if not r["deal_ids"]:
                continue
            v = dict(zip([c[0] for c in con.execute("SELECT * FROM venues LIMIT 0").description],
                         con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()))
            sig = tiers.site_identity(v, _pages(con, r["site"]), tiers.identity_ctx(con, v, r["site"]))
            if sig["identity"] != "contradicts":
                out["identity_not_contradicts"] += 1      # (left served: the stored pages do not say it is another's)
                continue
            before_i = _ident_row(con, vid, r["site"])
            tiers.write_identity(con, vid, r["site"], sig, r["prev"])
            fh.write(json.dumps({"kind": "identity", "key": [vid, r["site"]], "before": before_i,
                                 "after": _ident_row(con, vid, r["site"])}, default=str) + "\n")
            for did in r["deal_ids"]:
                before = _tier_row(con, did)
                if before != (r.get("tier_rows") or {}).get(did):
                    out["changed_since_plan"] += 1        # (review) re-judged since the plan: left alone
                    continue
                feat = json.loads((before or {}).get("features") or "{}")
                feat.update(identity="contradicts", identity_why=sig["why"], relay_swaps_job={"at": store.now_iso()})
                tiers.write(con, did, "unserved", ["site_contradicts"], feat, (before or {}).get("url"),
                            (before or {}).get("page_checked"), src=(before or {}).get("src") or "page")
                fh.write(json.dumps({"kind": "tier", "deal_id": did, "before": before,
                                     "after": _tier_row(con, did)}, default=str) + "\n")
                out["tiers_written"] += 1
    con.commit()
    return out


# ------------------------------------------------------------------------------------------------- non-venues
def plan_non_venues(con) -> dict:
    """Served rows of venues whose name is an organisation's (layers.non_venue_org), and every such venue. Reads only."""
    from . import layers
    vs = [dict(zip(("venue_id", "name", "source", "website"), r)) for r in
          con.execute("SELECT venue_id, name, source, website FROM venues") if layers.non_venue_org(r[1])]
    owner = _owner_rows(con)
    out = {"venues": len(vs), "venue_list": vs, "rows": [], "owner_skipped": 0}
    for v in vs:
        ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE venue_id=? AND status='active'",
                                         (v["venue_id"],))]
        cur = tiers.load(con, ids) if ids else {}
        for i in ids:
            if i in owner:                 # (the owner's decision wins; it may itself serve the row)
                out["owner_skipped"] += 1
                continue
            if (cur.get(i) or {}).get("tier") not in ("confirmed", "stated"):
                continue
            t = con.execute("SELECT title FROM deals WHERE deal_id=?", (i,)).fetchone()
            out["rows"].append({"deal_id": i, "venue_id": v["venue_id"], "venue": v["name"], "title": t[0] if t else None,
                                "tier": cur[i]["tier"], "tier_row": _tier_row(con, i)})
    out["served_rows"] = len(out["rows"])
    return out


def apply_non_venues(con, rows: list[dict], log: str) -> dict:
    """Write each planned row unserved, reason not_a_venue (the tier it had kept for ATLAS_NON_VENUE=0). Commits."""
    n = skip = 0
    with open(log, "a") as fh:
        for r in rows:
            before = _tier_row(con, r["deal_id"])
            if before != r.get("tier_row"):
                skip += 1
                continue
            feat = json.loads((before or {}).get("features") or "{}")
            feat.update(not_a_venue=True, non_venues_job={"at": store.now_iso()},
                        without_not_a_venue=[(before or {}).get("tier") or "stated", (before or {}).get("reasons") or ""])
            tiers.write(con, r["deal_id"], "unserved", ["not_a_venue"], feat, (before or {}).get("url"),
                        (before or {}).get("page_checked"), src=(before or {}).get("src") or "page")
            fh.write(json.dumps({"kind": "tier", "deal_id": r["deal_id"], "before": before,
                                 "after": _tier_row(con, r["deal_id"])}, default=str) + "\n")
            n += 1
    con.commit()
    return {"tiers_written": n, "changed_since_plan": skip, "log": log}


# ------------------------------------------------------------------------------------------------- undo, CLI
def undo(con, log: str) -> dict:
    """Put back every logged row whose current state is still what --apply wrote (either job's log). Commits."""
    out = {"restored": 0, "changed_since": 0}
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e["kind"] == "venue":
            r = con.execute("SELECT website FROM venues WHERE venue_id=?", (e["venue_id"],)).fetchone()
            if not r or r[0] != e["after"]["website"] or _facts(con, e["venue_id"]):
                out["changed_since"] += 1
                continue
            con.execute("UPDATE venues SET website=? WHERE venue_id=?", (e["before"]["website"], e["venue_id"]))
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='website_refused' AND layer='repair'",
                        (e["venue_id"],))
            con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                            [tuple(f) for f in e["before"]["facts"]])
            out["restored"] += 1
            continue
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
    for cmd, hlp in (("relay-swaps", "(2026-12-06, atlas/junk_fixes.py) websites the venue-layer relay swapped to "
                                     "another business's site (a foreign brand site or one placed far away): dry run "
                                     "by default; --apply --log F restores website_prev and unserves the rows read "
                                     "from it; --undo --log F; store-only"),
                     ("non-venues", "(2026-12-06, atlas/junk_fixes.py) served rows of venues that are organisations "
                                    "(associations, chambers, tourism offices, restaurant weeks, festivals): dry run "
                                    "by default; --apply --log F writes them unserved (not_a_venue); --undo --log F; "
                                    "store-only")):
        x = sub.add_parser(cmd, help=hlp)
        g = x.add_mutually_exclusive_group()
        g.add_argument("--dry-run", action="store_true")
        g.add_argument("--apply", action="store_true")
        g.add_argument("--undo", action="store_true")
        x.add_argument("--log", default=None, help="JSON lines of every row written (--apply appends, --undo reads)")
        x.add_argument("--report", default=None, help="the full plan as JSON")
        x.add_argument("--no-backup", action="store_true")
        if cmd == "relay-swaps":
            x.add_argument("--venue", action="append", default=[], help="a venue id judged a wrong swap by hand "
                                                                         "(repeatable; only a relay swap in place)")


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
    swaps_job = a.cmd == "relay-swaps"
    res: dict = {"mode": mode, "job": a.cmd}
    if mode != "undo":
        res.update(plan_swaps(con, set(a.venue)) if swaps_job else plan_non_venues(con))
    if mode == "undo" or (mode == "apply" and res["rows"]):
        if not a.no_backup:
            from .jobs import backup_db
            res["backup"] = backup_db()
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by=a.cmd) as ok:
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                if mode == "undo":
                    res["undo"] = undo(con, a.log)
                elif swaps_job:
                    res["apply"] = apply_swaps(con, res["rows"], a.log)
                else:
                    res["apply"] = apply_non_venues(con, res["rows"], a.log)
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
    if a.report:
        open(a.report, "w").write(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: v for k, v in res.items() if k not in ("rows", "venue_list")}, indent=1, default=str))
    for r in res.get("rows", [])[:30]:
        if swaps_job:
            print(f"  {r['why']:<12} {str(r['name'])[:28]:<28} {r['new'][:34]:<34} <- {r['prev'][:40]}  rows {len(r['deal_ids'])}")
        else:
            print(f"  {r['tier']:<9} {str(r['venue'])[:30]:<30} | {str(r['title'])[:60]}")
    for v in res.get("venue_list", [])[:30]:
        print(f"  venue {v['venue_id'][:40]:<40} {str(v['name'])[:40]:<40} {v['website'] or ''}")
    return 0
