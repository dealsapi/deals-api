"""Re-point rows held on a dead cited page (2026-11-27; docs/DECISIONS.md "Dead cited pages re-pointed by quote").

The hold on doubt (#77, atlas/doubt.py) keeps a row off the answers while its cited page is dead (404 / 410 on
refresh.DEAD_READS reads, or `kept:dead_page`). On the 11-27 copy 48 rows were held so, 33 of them otherwise served,
and a blind read found 19 of the 32 read right: mostly chain branches whose own location page is gone while another
page of the same site that the refresh already holds still carries the row's words. Waiting does not clear such a
hold: the dead page is never read again as alive, and the refresh's sibling check runs only on a fresh miss.

repoint(con) moves such a row's citation to a page of the SAME site that
  - we hold the text of, read within FRESH_D days (siblings.held_text: site_page or a v2 snapshot, not older than the
    page's last recorded change; or an older text the refresh read unchanged within a day of the window's end),
  - is alive by its own watch record (not refused / skipped, not failed 404 / 410) and the refresh can read
    (refresh._repointable),
  - contains the row's own quote (its evidence quote on the dead page) word for word, case and spacing aside, and at
    least MIN_QUOTE characters of it, and on which the refresh's matcher agrees (refresh.judge_deal: a quote-level
    match, prices with their words, not inside a past dated listing). No facts matching: a page that says the offer
    in other words is not enough;
  - does not belong to a different branch: not a branch path (/locations/<x>, /location/<x> ...) held under another
    venue record that is not this place (siblings.kin), and not a page siblings.unusable turns down (template URL,
    only past dates, unrelated text, a page that names the business's branches and none where this venue is).
The move is refresh.keep_on_sibling's (writer.repoint: the new page becomes the row's confirmed own-site evidence, a
deal_change `repointed`; deal_refresh and page_watch follow; the tier is judged again on the new page), so the hold
clears by itself (doubt reads the refresh link). Store only: no fetch, no LLM. Runs in the morning refresh after the
reads (refresh.run) and as `jobs repoint-dead [--dry-run | --apply]`. An owner decision on the row is never touched.
ATLAS_REPOINT_DEAD=0 turns the refresh step off."""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
from datetime import date, datetime, timezone

ON = _switch("ATLAS_REPOINT_DEAD")
FRESH_D = 7
MIN_QUOTE = 16
_BRANCH_PATH = re.compile(r"/(?:locations?|stores?|restaurants?|branch(?:es)?|store-locator|find-a-[a-z-]+)/[^/]+",
                          re.I)


# (review of #79) a dead BRANCH page may mean the branch closed: a page that states the offer for the business is
# enough only when it also names this branch (Pink Taco's DC page is dead and its home page shows only Boston; the
# New York and Chicago pages are dead too). Words that never name a branch:
SAME_BRANCH_M = 400.0
_GENERIC = set("""location locations restaurant restaurants bar bars grill tapas kitchen cafe home index html htm page
menu menus street avenue road drive boulevard place plaza square park north south east west northwest northeast
southwest southeast city downtown suite floor market""".split())


def _words(s: str | None) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _fold(s)))


def branch_words(venue: dict, dead_url: str) -> set[str]:
    """Words that name THIS branch: the dead page's last path segment ('logan-square', 'fulton-market') and the
    venue's street (before the first comma), less the business's own name, the site's name, the city and generic
    words. Pure."""
    from urllib.parse import urlparse
    path = [p for p in urlparse(dead_url if "://" in dead_url else "https://" + dead_url).path.split("/") if p]
    addr = str(venue.get("addr") or "")
    street, _, city = addr.partition(",")
    host = (urlparse(dead_url if "://" in dead_url else "https://" + dead_url).hostname or "").removeprefix("www.")
    cand = _words(path[-1] if path else "") | _words(street)
    # the business's own name, not the branch part of a record's name ("Small Cheval - Riverside")
    brand = re.split(r"\s+[-–—|@]\s+", str(venue.get("name") or ""))[0]
    drop = _words(brand) | _words(venue.get("brand_key")) | _words(host.split(".")[0]) | _words(city) | _GENERIC
    return {w for w in cand - drop if (len(w) >= 4 and not w.isdigit()) or (re.search(r"\d", w) and re.search(r"[a-z]", w))}


def names_branch(page_text: str, words: set[str]) -> bool:
    """The page names one of the branch's words, as a whole word. Pure."""
    t = _fold(page_text)
    return any(re.search(rf"\b{re.escape(w)}\b", t) for w in words)


def multi_branch(con, venue: dict, dead_url: str, owners: set[str], kin: set[str]) -> bool:
    """The business has several branches as far as we can tell: the dead page is a branch path (/locations/<x> ...),
    or the candidate page is held by another venue record farther than SAME_BRANCH_M away (not a record of this
    place). Reads only."""
    from . import store
    if _BRANCH_PATH.search(dead_url):
        return True
    if venue.get("lat") is None:
        return bool(owners - kin - {venue.get("venue_id")})
    for o in owners - kin - {venue.get("venue_id")}:
        r = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (o,)).fetchone()
        if r and r[0] is not None and store.haversine_m(float(venue["lat"]), float(venue["lon"]), float(r[0]),
                                                        float(r[1])) > SAME_BRANCH_M:
            return True
    return False


def _fold(s: str | None) -> str:
    from . import verify
    return re.sub(r"\s+", " ", verify._fold(s or "")).strip()


def _owners(con, url: str) -> set[str]:
    """The venue records that hold a page (page_watch owner, site_page venue, watch_subpage owner), any spelling."""
    out: set[str] = set()
    for u in {url, url.rstrip("/"), url.rstrip("/") + "/"}:
        for q in ("SELECT owner FROM page_watch WHERE url=? AND scope='venue'",
                  "SELECT venue_id FROM site_page WHERE url=?", "SELECT owner FROM watch_subpage WHERE url=?"):
            for (o,) in con.execute(q, (u,)):
                if o:
                    out.add(o)
    return out


def _watch(con, url: str) -> tuple | None:
    for u in (url, url.rstrip("/"), url.rstrip("/") + "/"):
        r = con.execute("SELECT url, outcome, status FROM page_watch WHERE url=?", (u,)).fetchone()
        if r:
            return tuple(r)
    return None


def site_pages_of(con, url: str) -> list[str]:
    """Every page of the cited page's site we hold or watch (site_page, page_watch, snapshots), one per spelling, the
    cited page left out. Reads only."""
    from . import siblings, tiers
    site = tiers.site_key(url)
    if not site:
        return []
    host = site.split("/")[0]
    me = siblings.canon_url(url)
    seen: dict[str, str] = {}
    for q, a in (("SELECT url FROM site_page WHERE site=? AND status='ok'", (site,)),
                 ("SELECT url FROM page_watch WHERE url LIKE ?", (f"%{host}%",)),
                 ("SELECT url FROM page_snapshot WHERE url LIKE ? GROUP BY url ORDER BY MIN(rowid)", (f"%{host}%",))):
        for (u,) in con.execute(q, a):
            if not u or tiers.site_key(u) != site:
                continue
            k = siblings.canon_url(u)
            if k != me and k not in seen:
                seen[k] = u
            elif k in seen and _watch(con, u) and not _watch(con, seen[k]):
                seen[k] = u                     # the spelling the refresh watches
    return sorted(seen.values())


def find(con, did: str, today: date | None = None, now: datetime | None = None) -> dict:
    """{deal_id, url, quote, verdict: 'repoint' | why not, new (the page), how, src, at, page} for one held row.
    Reads only."""
    from . import refresh, siblings, tiers
    r = con.execute("SELECT d.*, r.url AS r_url FROM deals d JOIN deal_refresh r USING(deal_id) WHERE d.deal_id=?",
                    (did,)).fetchone()
    if not r:
        return {"deal_id": did, "verdict": "no_refresh_link"}
    d = dict(r)
    url = d["r_url"]
    q = None
    for u in (url, url.rstrip("/"), url.rstrip("/") + "/"):
        x = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=? AND quote IS NOT NULL AND quote<>''",
                        (did, u)).fetchone()
        if x:
            q = x[0]
            break
    out = {"deal_id": did, "venue_id": d.get("venue_id"), "title": d.get("title"), "url": url, "quote": q}
    if not q or len(_fold(q)) < MIN_QUOTE:
        return {**out, "verdict": "quote_too_short" if q else "no_quote"}
    today = today or date.today()
    since = siblings.since_iso(FRESH_D * 24.0, now)
    kin = set(siblings.kin(con, d.get("venue_id"), tiers.site_key(url)))
    vr = con.execute("SELECT * FROM venues WHERE venue_id=?", (d.get("venue_id"),)).fetchone()
    venue = dict(vr) if vr else None
    fq = _fold(q)
    why_not: dict[str, int] = {}

    def no(k):
        why_not[k] = why_not.get(k, 0) + 1

    cands = site_pages_of(con, url)

    # this venue's own pages first, then those of no record, then the rest; offer-like paths first within each
    def order(u):
        own = _owners(con, u)
        return (0 if d["venue_id"] in own or own & kin else 1 if not own else 2,
                0 if siblings._OFFERISH.search(u.split("/", 3)[-1] if u.count("/") >= 3 else "") else 1, u)
    for u in sorted(cands, key=order):
        if siblings.past_dated_url(u, today) or siblings.template_url(u):
            no("dated_or_template_url")
            continue
        w = _watch(con, u)
        if w and (w[1] in ("refused", "skipped") or (w[1] == "failed" and (w[2] or 0) in (404, 410))):
            no("not_alive")
            continue
        held = siblings.held_text(con, w[0] if w else u, since)
        if not held:
            no("no_fresh_text")
            continue
        text, src, at = held
        if fq not in _fold(text):
            no("quote_not_on_page")
            continue
        page = siblings.page_of(text)
        ok, how, _why = refresh.judge_deal(d, q, page["raw"], page["text"], page["tight"], page["norm"],
                                           page["pblocks"], None)
        if not ok or how not in siblings.SIBLING_HOW:
            no(f"matcher:{how or _why}")
            continue
        owners = _owners(con, u)
        if owners and d["venue_id"] not in owners and not owners & kin and _BRANCH_PATH.search(u):
            no("other_branch_page")
            continue
        bad = siblings.unusable(con, d, u, page, today)
        if bad:
            no(bad.split(":")[0])
            continue
        if venue is not None and multi_branch(con, venue, url, owners, kin) and \
                not names_branch(page["text"], branch_words(venue, url)):
            # (review of #79) the page states the offer but not that this branch still exists
            no("branch_not_named")
            continue
        c = {"url": w[0] if w else u, "outcome": (w[1] if w else None) or "linked", "status": w[2] if w else None}
        if not refresh._repointable(c, "held", page):
            no("not_readable_by_the_refresh")
            continue
        return {**out, "verdict": "repoint", "new": c["url"], "cand": c, "how": how, "src": src, "at": at,
                "page": page, "owners": sorted(owners)}
    return {**out, "verdict": "none", "why_not": why_not, "pages": len(cands)}


def held_dead(con, now: str | None = None) -> list[str]:
    """The active venue rows held for a dead cited page (doubt.doubts reason dead_page), owner decisions left out."""
    from . import doubt
    ids = [r[0] for r in con.execute(
        "SELECT d.deal_id FROM deals d JOIN deal_refresh r USING(deal_id) WHERE d.status='active' AND d.scope='venue' "
        "AND NOT EXISTS (SELECT 1 FROM deal_override o WHERE o.deal_id=d.deal_id)")]
    return sorted(i for i, why in doubt.doubts(con, ids, now).items() if why == "dead_page")


def repoint(con, apply: bool = False, report: str | None = None, now: str | None = None,
            today: date | None = None, source: str = "repoint-dead") -> dict:
    """Every row held for a dead cited page: re-pointed where find() finds a page (apply=True writes it through
    refresh.keep_on_sibling and commits), else left held. Returns counts (and the decisions under `rows`)."""
    from . import refresh
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    nowdt = datetime.fromisoformat(now)
    ids = held_dead(con, now)
    out = {"held_dead": len(ids), "repointed": 0, "left": 0, "why_not": {}, "rows": [], "dry_run": not apply}
    rep = open(report, "a") if report else None
    try:
        for did in ids:
            f = find(con, did, today=today or nowdt.date(), now=nowdt)
            row = {k: v for k, v in f.items() if k not in ("page", "cand")}
            out["rows"].append(row)
            if rep:
                rep.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
            if f["verdict"] != "repoint":
                out["left"] += 1
                for k, n in (f.get("why_not") or {f["verdict"]: 1}).items():
                    out["why_not"][k] = out["why_not"].get(k, 0) + n
                continue
            out["repointed"] += 1
            if apply:
                d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
                p = {"deal_id": did, "url": f["url"], "venue_id": d.get("venue_id"), "title": d.get("title"),
                     "quote": f["quote"], "row": d, "reason": "dead_page", "page_text": None}
                dec = {"cand": f["cand"], "src": "held", "page": f["page"], "how": f["how"], "quote": f["quote"]}
                res: dict = {}
                refresh.keep_on_sibling(con, p, dec, now, res, source=source,
                                        why=f"the cited page {f['url']} is dead; the row's quote is on the same site's "
                                            f"page {f['new']} (read {str(f['at'])[:10]}, {f['src']})")
        if apply:
            con.commit()
    finally:
        if rep:
            rep.close()
    return out
