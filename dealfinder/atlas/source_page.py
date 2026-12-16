"""A row is judged on the page its offer is read from (2026-12-06; docs/DECISIONS.md "Absent from a page that is not
its source").

Why (recall2, board #224, 12-06 truth set): four NYC happy hours (Krupa Grocery, Ottava, 390 Social, Pete's Candy
Store) were retired `pageset:absent` from a read of the venue's HOME page while the dedicated happy-hour page that
carries the offer is watched and reads unchanged. The path, reproduced on a `.backup` copy:
  1. the row has two own-site evidence quotes: the home page's times line ("happy hour: monday through thursday 4pm
     to 6pm") and the subpage's priced lines ("... tiny arugula salad 5 bucks!"). `tiers.cited` picks the evidence
     read most recently, and the home page's was re-confirmed last, so `refresh.link` links the row to the home page;
  2. the home page's page-set read finds no priced happy hour there (it states only the times) and leaves the row out
     twice; the retire check (still_on_page rule 1, sibling rules) then looks for the row's quotes on the home page and
     on the venue's other pages *whose text is in hand*;
  3. the subpage's text is not in hand: a page read unchanged stores no text (only changed / queued pages keep a body
     or a snapshot), and `siblings.held_text` looked a page up under its own spelling only, so a snapshot stored under
     `https://www.` for a page watched as `https://` (or the reverse) was never found. The row retired;
  4. the subpage itself never feeds the row: no row is linked to it, so it never gets a page-set read; an unchanged
     page with no linked row is only read for change, and its first-read extraction (if any) found the offer already
     stored under the home page's row.

What this module does:
  source_pages(row, url)   the row's OWN other cited pages on the same site that the refresh watches (any spelling)
  checker(...)             for page_set.reconcile, on a row absent twice from `url` whose stored terms state an
                           offer: when one of those pages has no text in hand (read this run, or saved and fresh / read
                           unchanged since, any spelling) or carries the row's own quote for it -> 'relink': the row is
                           not retired; it is linked to that page, held (verdict 'absent', how RELINK_HOW: not served)
                           and the page is asked for one re-read (refresh.request_reread: the next refresh reads it
                           whole as a page set, since a row is now linked to it). Its text in hand and the quote gone ->
                           None (the ordinary rules decide). A row stating no offer retires as before, and its unlinked,
                           never-model-read source page is asked for one read ('reread').
  restore(...)             `jobs restore-source-retired`: the same rule after the fact, store-only; nothing served.

Reads only, except restore(apply=True / undo) which writes and commits."""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import zlib
from datetime import datetime, timedelta, timezone

RELINK_HOW = "pageset:relinked_source"       # deal_refresh.how: linked to its source page, held until that page is read
SOURCE = "restore-source-retired"            # deal_change source of the job's writes
READABLE = ("new", "unchanged_hash", "unchanged_304", "changed", "rebaselined", "linked")
FRESH_H = 24.0 * 7                           # a watch read this recent counts (siblings.HELD_FRESH_H)


def on() -> bool:
    """ATLAS_SOURCE_PAGE=0 turns the in-run rule off (the rule of 2026-11-30 decides alone)."""
    return _switch("ATLAS_SOURCE_PAGE")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def watch_of(con, url: str) -> dict | None:
    """The page_watch row the refresh reads for this page under any spelling (siblings.url_alts), venue scope, last
    read readable; the spelling given first, then the most recently checked. Reads only."""
    from . import siblings
    best = None
    for i, u in enumerate(siblings.url_alts(url)):
        r = con.execute("SELECT url, owner, outcome, status, checked_at, changed_at, page_hash FROM page_watch WHERE url=? "
                        "AND scope='venue'", (u,)).fetchone()
        if not r or r[2] not in READABLE:
            continue
        w = {"url": r[0], "owner": r[1], "outcome": r[2], "status": r[3], "checked_at": r[4], "changed_at": r[5],
             "page_hash": r[6], "exact": i == 0}
        if best is None or (w["exact"] and not best["exact"]) or (
                not best["exact"] and str(w["checked_at"] or "") > str(best["checked_at"] or "")):
            best = w
    return best


def source_pages(con, row: dict, url: str) -> list[dict]:
    """[{url, quote, watch}] the row's own other cited pages (evidence kind venue_site, a quote) on `url`'s site, not
    `url` itself under any spelling, that the refresh watches (watch_of). Offer-stating quotes first. Reads only."""
    from . import siblings, still_on_page, tiers
    site = tiers.site_key(url)
    me = siblings.canon_url(url)
    out = []
    seen = set()
    prices = still_on_page.item_prices(row)
    for u, q in con.execute("SELECT url, quote FROM evidence WHERE deal_id=? AND kind='venue_site' AND quote IS NOT NULL "
                            "AND quote != '' ORDER BY checked_at DESC, url", (row["deal_id"],)):
        k = siblings.canon_url(u)
        if k == me or k in seen or tiers.site_key(u) != site:
            continue
        w = watch_of(con, u)
        if not w:
            continue
        seen.add(k)
        out.append({"url": u, "quote": q, "watch": w, "offer": still_on_page.offer_stated(q, prices)})
    out.sort(key=lambda s: 0 if s["offer"] else 1)
    return out


def quote_on_text(q: str | None, text: str | None) -> bool:
    """The quote, word for word (folded, or with only punctuation differing: page_set.quote_on), on a page's full text
    or its blocks. Pure."""
    from . import still_on_page
    if not q or not text:
        return False
    body = text
    forms = still_on_page.page_forms(None, still_on_page.blocks_of(body), still_on_page.full_text(body))
    return any(still_on_page.quote_on(q, idx) for _u, idx in forms)


def found_on(con, row: dict, c: dict, body: str, src: str, today) -> tuple[dict, dict] | None:
    """(candidate, page) when the row's own quote for that page is on its text: word for word (quote_on_text), or by
    the matcher the refresh confirms a row with on its cited page every morning (refresh.sibling_decide, verdict
    'changed': this quote only, a quote-level match, never inside past dated entries nor on an unusable page). An
    evidence quote stitched from two places of the page (Pony Bar's "... 6:20pm happy hour taco 3 dine in only")
    is found by the matcher, not word for word. Reads only."""
    from . import refresh, siblings
    cand = {"url": c["watch"]["url"], "outcome": c["watch"]["outcome"], "status": c["watch"]["status"], "rel": "own",
            "linked": 0}
    pg = siblings.page_of(body)
    if row.get("valid_to") and str(row["valid_to"])[:10] < today.isoformat():
        return None
    if quote_on_text(c["quote"], body):
        return cand, pg
    dec = refresh.sibling_decide(con, row, c["quote"], [(cand, src, pg)], [], today, verdict="changed")
    if dec and dec.get("how") in siblings.SIBLING_HOW:
        return cand, pg
    return None


def in_hand(con, url: str, run_pages: dict | None, since: str) -> tuple[str, str] | None:
    """(body, source) of a page's text in hand for a decision now: read in this run (run_pages, any spelling), else a
    saved text fresh since `since` or read unchanged since it was saved (siblings.held_text, any spelling). Reads
    only."""
    from . import siblings
    if run_pages:
        e = run_pages.get(siblings.canon_url(url))
        if e:
            try:
                return zlib.decompress(e[1]).decode("utf-8", "ignore"), "run"
            except zlib.error:
                pass
    h = siblings.held_text(con, url, since)
    return (h[0], h[1]) if h else None


def checker(con, url: str, owner: str | None, run_pages: dict | None, today):
    """check(row) -> {action: 'relink', url, quote, ev_url, why} | {action: 'reread', url, why} | None, for a row
    absent from `url`'s page set twice (see the module doc). Reads only.
      relink   the row's stored terms state an offer, it cites a watched page of the site that is not `url`, and that
               page's text is not in hand or carries the row's quote: linked there, held (never served by this rule:
               the 12-06 blind read of 17 such rows found 10 of 15 judgeable right as stored, below the 80% bar), and
               that page asked for one re-read, which confirms, rewrites or (after two absences there) retires it
      reread   the row states no offer (a times-only happy hour): it retires as before (the same read: 21 of 23 such
               rows were never an offer), but its cited source page, watched with no active row linked and never
               sent to the model, is asked for one read so the page's own offers are read at least once
      None     the ordinary rules decide (the source's text is in hand and the quote is gone, or no such page)"""
    from . import siblings, still_on_page

    def check(r: dict):
        if not on():
            return None
        try:
            cands = source_pages(con, r, url)
            if not cands:
                return None
            if not still_on_page.row_offer_stated(r, []):
                for c in cands:
                    u = c["watch"]["url"]
                    if unread_source(con, u):
                        return {"action": "reread", "url": u,
                                "why": f"its own cited page {u} is watched, has no row linked and was never read by "
                                       "the model: asked for one read"}
                return None
            if con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND status='relinked' LIMIT 1",
                           (r["deal_id"],)).fetchone():
                return None     # (review) relinked once already: judged on that page from now on, never moved again
            since = siblings.since_iso()
            unread = None
            for c in [x for x in cands if x["offer"]]:     # (review) only a page whose own quote states the offer
                got = in_hand(con, c["url"], run_pages, since)
                if got is None:
                    unread = unread or c
                    continue
                body, src = got
                if found_on(con, r, c, body, "run" if src == "run" else "snapshot", today) is None:
                    continue
                return {"action": "relink", "url": c["watch"]["url"], "quote": c["quote"], "ev_url": c["url"],
                        "why": f"its own quote for {c['url']} is on that page (text {src}): linked there, held until "
                               "that page's own read"}
            if unread is not None:
                return {"action": "relink", "url": unread["watch"]["url"], "quote": unread["quote"],
                        "ev_url": unread["url"],
                        "why": f"its own cited page {unread['url']} is watched but its text is not in hand: linked "
                               "there, held, and that page asked for a read"}
        except Exception as ex:  # noqa: BLE001 - no source rule: the ordinary rules decide (counted, logged)
            check.errors.append(f"{r.get('deal_id')}: {type(ex).__name__}: {str(ex)[:120]}")
            import sys
            print(f"source_page.checker error {check.errors[-1]}", file=sys.stderr, flush=True)
            return None
        return None
    check.errors = []
    return check


def unread_source(con, u: str) -> bool:
    """A watched source page with no active row linked, no open re-read request and never sent to the model
    (page_watch.extracted_at empty): the page whose own offers have never been read. Reads only."""
    if con.execute("SELECT 1 FROM deal_refresh x JOIN deals d USING(deal_id) WHERE x.url=? AND d.status='active' LIMIT 1",
                   (u,)).fetchone():
        return False
    if con.execute("SELECT 1 FROM page_reread WHERE url=? AND done_at IS NULL", (u,)).fetchone():
        return False
    ex = con.execute("SELECT extracted_at FROM page_watch WHERE url=?", (u,)).fetchone()
    return not (ex and ex[0])


def relink(con, did: str, old_url: str, new_url: str, ev_url: str | None, now: str, why: str,
           source: str = "refresh", quote: str | None = None) -> None:
    """Link the row to its source page (new_url, the spelling page_watch reads), held there (verdict 'absent', how
    RELINK_HOW: doubt.py open_miss, not served; misses reset: no page-set read of that page has left it out yet), and
    ask that page for one re-read (refresh.request_reread). The row's quote for that page is copied under the watched
    spelling when its evidence uses another (refresh._linked reads the quote of the linked URL). Writes; the caller
    commits."""
    from . import refresh, writer
    if ev_url and ev_url != new_url:
        con.execute("INSERT OR IGNORE INTO evidence (deal_id, url, host, kind, quote, source_date, page_confirmed, "
                    "checked_at) SELECT deal_id, ?, host, kind, quote, source_date, page_confirmed, checked_at FROM "
                    "evidence WHERE deal_id=? AND url=?", (new_url, did, ev_url))
        if quote:   # (review) the quote matched, not an older one the watched spelling had
            con.execute("UPDATE evidence SET quote=? WHERE deal_id=? AND url=?", (quote, did, new_url))
    con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, new_url, now))
    con.execute("UPDATE deal_refresh SET url=?, linked_at=?, verdict='absent', how=?, page_hash=NULL, checked_at=?, "
                "misses=0, first_miss_at=NULL, last_miss_at=NULL, verdict_at=NULL, reason=? WHERE deal_id=?",
                (new_url, now, RELINK_HOW, now, f"source page: {why}"[:400], did))
    t = writer.terms_of(con, did)
    writer.log_change(con, did, "relinked", source, t, t, new_url, reason=f"from {old_url}: {why}", at=now)
    refresh.request_reread(con, [new_url], by=source if source != "refresh" else "source_page",
                           reason=f"source page of {did}", deal_id=did)


# ------------------------------------------------------------------------------------------------ the store-only job
def _text_time(where: str | None) -> str:
    """The time inside still_on_page.current_page's `where` ('page_snapshot <at>', 'site_page <at>'); '' for the
    current body (page_raw: the version page_watch has)."""
    w = str(where or "")
    if w.startswith("page_raw"):
        return "9999"
    return w.split(" ", 1)[-1] if " " in w else ""


def stored_source_text(con, url: str, w: dict, now: str) -> tuple[str | None, str]:
    """(text, why) of a source page as stored now, only when it is the page as the refresh reads it: the page read
    within FRESH_H, and its stored text (still_on_page.current_page: the current body, else the newest snapshot /
    saved page under any spelling) not older than the page's last recorded change. Reads only."""
    from . import still_on_page
    cut = (datetime.fromisoformat(now) - timedelta(hours=FRESH_H)).isoformat(timespec="seconds")
    if str(w.get("checked_at") or "") < cut:
        return None, "source_not_read_recently"
    _b, text, where = still_on_page.current_page(con, w["url"])
    if not text and url != w["url"]:
        _b, text, where = still_on_page.current_page(con, url)
    if not text:
        return None, "no_stored_text"
    at = _text_time(where)
    if w.get("changed_at") and at != "9999" and str(w["changed_at"]) > at:
        return None, "stored_text_older_than_change"
    return text, str(where)


def candidates(con, since: str | None = None, ids: list[str] | None = None) -> list[dict]:
    """The page-set second-absence retirements (refresh_retirement rule 'pageset', reason pageset:absent, not
    restored, the row still expired, venue scope). Reads only."""
    sql = ("SELECT d.*, t.deal_id, t.retired_at, t.url, "
           "(SELECT v FROM meta WHERE k='rej:' || t.deal_id) AS rej, (SELECT COUNT(*) FROM deal_change c WHERE "
           "c.old_deal_id=t.deal_id AND c.at > t.retired_at AND c.status != 'expired') AS later FROM refresh_retirement t "
           "JOIN deals d USING(deal_id) WHERE t.rule='pageset' AND t.reason LIKE 'pageset:absent%' AND t.restored_at IS "
           "NULL AND d.status='expired' AND d.scope='venue'")
    args: list = []
    if since:
        sql += " AND t.retired_at >= ?"
        args.append(since)
    if ids:
        sql += f" AND t.deal_id IN ({','.join('?' * len(ids))})"
        args += list(ids)
    sql += " ORDER BY t.retired_at DESC, t.deal_id"
    out, seen = [], set()
    for r in con.execute(sql, args):
        r = dict(r)
        if r["deal_id"] in seen:
            continue
        seen.add(r["deal_id"])
        out.append(r)
    return out


def judge(con, r: dict, now: str, owners: set[str], relink_unread: bool = False) -> dict:
    """One retired row: {deal_id, outcome, ...}. outcome
      relink         the row's stored terms state an offer, its own quote for a watched page of the same site is on
                     that page's current stored text, and no served row of the venue covers it: restored HELD,
                     linked there, that page asked for a re-read (nothing is served before that read)
      relink_unread  (relink_unread only) the same, but no watched source page of the row has a current stored text
                     (and none has one without the quote)
      no_offer       its stored terms state no offer (a times-only happy hour): stays retired (the 12-06 blind read:
                     21 of 23 such rows were never an offer)
    or why not. Reads only."""
    from . import still_on_page
    did = r["deal_id"]
    base = {"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "retired_at": r["retired_at"],
            "retired_from": r["url"]}
    if did in owners:
        return base | {"outcome": "owner_decision"}
    if r["rej"] is not None and not str(r["rej"]).startswith("refresh_absent:"):
        return base | {"outcome": "other_reason"}
    if r["later"]:
        return base | {"outcome": "changed_since"}
    cands = source_pages(con, r, r["url"])
    if not cands:
        return base | {"outcome": "no_watched_source_page"}
    if not still_on_page.row_offer_stated(r, []):
        return base | {"outcome": "no_offer", "sources": [c["watch"]["url"] for c in cands]}
    if con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND status='relinked' LIMIT 1", (did,)).fetchone():
        return base | {"outcome": "relinked_before"}
    cands = [c for c in cands if c["offer"]]
    if not cands:
        return base | {"outcome": "no_offer_stating_source_quote"}
    others = still_on_page.served_others(con, r["venue_id"], did)
    cov = still_on_page.covered(dict(r, _quotes=still_on_page.row_quotes(con, did)), others)
    if cov:
        return base | {"outcome": "covered_by_served_row", "covered_by": cov["deal_id"]}
    why, unread, gone = None, None, False
    for c in cands:
        text, where = stored_source_text(con, c["url"], c["watch"], now)
        if text is None:
            why = why or where
            unread = unread or c
            continue
        if found_on(con, r, c, text, "snapshot", datetime.fromisoformat(now).date()) is None:
            why = "quote_not_on_source_text"
            gone = True
            continue
        return base | {"outcome": "relink", "source": c["watch"]["url"], "ev_url": c["url"],
                       "quote": c["quote"], "text_from": where, "source_outcome": c["watch"]["outcome"],
                       "source_checked": c["watch"]["checked_at"]}
    if relink_unread and unread is not None and not gone:
        return base | {"outcome": "relink_unread", "source": unread["watch"]["url"], "ev_url": unread["url"],
                       "quote": unread["quote"], "text_from": why, "source_outcome": unread["watch"]["outcome"],
                       "source_checked": unread["watch"]["checked_at"]}
    return base | {"outcome": why or "quote_not_on_source_text"}


def _state(con, did: str, src: str) -> dict:
    """Everything the job changes for one row, as it stands (the undo log's 'before')."""
    def rows(sql, *a):
        cur = con.execute(sql, a)
        cols = [x[0] for x in cur.description]
        return [dict(zip(cols, v)) for v in cur.fetchall()]
    return {"deal": rows("SELECT deal_id, status, last_checked, last_confirmed FROM deals WHERE deal_id=?", did),
            "deal_refresh": rows("SELECT * FROM deal_refresh WHERE deal_id=?", did),
            "evidence": rows("SELECT deal_id, url, checked_at, quote FROM evidence WHERE deal_id=?", did),
            "evidence_urls": [u for (u,) in con.execute("SELECT url FROM evidence WHERE deal_id=?", (did,))],
            "deal_field": rows("SELECT rowid AS rid, checked_at FROM deal_field WHERE deal_id=?", did),
            "meta_rej": rows("SELECT k, v FROM meta WHERE k=?", f"rej:{did}"),
            "retirements": rows("SELECT retired_at, restored_at, restored_by FROM refresh_retirement WHERE deal_id=?", did),
            "deal_tier": rows("SELECT * FROM deal_tier WHERE deal_id=?", did),
            "page_reread": rows("SELECT * FROM page_reread WHERE url=?", src),
            "needs_extract": rows("SELECT url, needs_extract FROM page_watch WHERE url=?", src)}


def restore(con, *, apply: bool = False, since: str | None = None, ids: list[str] | None = None,
            log_path: str | None = None, now: str | None = None, limit: int | None = None,
            relink_unread: bool = False, reread_sources: bool = False) -> dict:
    """`jobs restore-source-retired [--since ISO] [--deal ID ...] [--relink-unread] [--apply --log F]` (store-only: no
    model, no fetch). Rows the page-set second-absence path retired from a page that is not their source (judge):
    'relink' (and, with relink_unread, 'relink_unread') rows go back to active HELD, linked to their source page
    (relink: verdict 'absent', how RELINK_HOW, not served), the retirement marked restored, a deal_change `restored`
    and `relinked` record, and that page asked for one re-read: the next refresh reads it whole as a page set, which
    confirms (served), rewrites or, after two absences there, retires the row on its own source. Nothing is served by
    this job (the 12-06 blind read of the 17 rows it would have served: 10 of 15 judgeable right, under the 80% bar).
    Owner decisions, rows written since their retirement and rows retired by another path are never touched; a row
    another served row of the venue already carries is left retired. With apply, every row's state before the change
    goes to the log (JSON lines) for `--undo`. Returns counts and the rows."""
    from . import writer
    now = now or _now()
    owners = {r[0] for r in con.execute("SELECT DISTINCT deal_id FROM deal_override")}
    out = {"apply": apply, "since": since, "candidates": 0, "by_outcome": {}, "relinked": 0, "reread_asked": 0,
           "refused": 0, "rows": []}
    log = open(log_path, "a") if (apply and log_path) else None
    asked: set[str] = set()
    try:
        for r in candidates(con, since, ids):
            out["candidates"] += 1
            j = judge(con, r, now, owners, relink_unread)
            out["by_outcome"][j["outcome"]] = out["by_outcome"].get(j["outcome"], 0) + 1
            out["rows"].append(j)
            if reread_sources and j["outcome"] == "no_offer":
                # (--reread-sources) the row stays retired (it states no offer), but its source page, never read by
                # the model, is asked for one read so the page's own offers are read at least once
                u = next((x for x in j["sources"] if x not in asked and unread_source(con, x)), None)
                if u:
                    asked.add(u)
                    j["reread"] = u
                    out["reread_asked"] += 1
                    if apply:
                        before = {"page_reread": [dict(zip([c[0] for c in cur.description], v)) for cur in
                                                  [con.execute("SELECT * FROM page_reread WHERE url=?", (u,))]
                                                  for v in cur.fetchall()],
                                  "needs_extract": [{"url": u, "needs_extract": x[0]} for x in con.execute(
                                      "SELECT needs_extract FROM page_watch WHERE url=?", (u,))]}
                        from . import refresh
                        refresh.request_reread(con, [u], by=SOURCE, reason=f"source page of retired {j['deal_id']}")
                        if log:
                            log.write(json.dumps({"at": now, "kind": "reread", "deal_id": j["deal_id"], "source": u,
                                                  "before": before}, default=str) + "\n")
                continue
            if not apply or j["outcome"] not in ("relink", "relink_unread"):
                continue
            did, src = j["deal_id"], j["source"]
            before = _state(con, did, src)
            why = (f"retired on two page-set absences from {j['retired_from']}, but its own quote for {src} is on "
                   f"that page's stored text ({j['text_from']})") if j["outcome"] != "relink_unread" else (
                   f"retired on two page-set absences from {j['retired_from']}, which is not its source; its own "
                   f"cited page {src} is watched but no current text of it is stored ({j['text_from']})")
            writer.set_status(con, did, "active", source=SOURCE, reason=why, url=src)
            st = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()
            if not st or st[0] != "active":
                j["refused"] = "the writer kept it expired (out of scope)"
                out["refused"] += 1
                continue
            con.execute("DELETE FROM meta WHERE k=? AND v LIKE 'refresh_absent:%'", (f"rej:{did}",))
            relink(con, did, j["retired_from"], src, j["ev_url"], now, why, source=SOURCE, quote=j["quote"])
            out["relinked"] += 1
            con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND retired_at=?",
                        (now, f"{SOURCE}: {j['outcome']} on {src}"[:200], did, j["retired_at"]))
            if log:
                log.write(json.dumps({"at": now, "deal_id": did, "outcome": j["outcome"], "source": src,
                                      "before": before}, default=str) + "\n")
            if limit and out["relinked"] >= limit:
                break
        if apply:
            con.commit()
    finally:
        if log:
            log.close()
    return out


def undo(con, log_path: str) -> dict:
    """`jobs restore-source-retired --undo LOG`: every row the log names is put back exactly as it was before the job
    (deal status and read dates, deal_refresh, evidence read dates and any evidence row the job added, v2 field read
    dates and quotes, the retirement mark, meta rej, deal_tier, the page's re-read request), and the job's own
    deal_change rows are removed (the row is then a candidate again, for this job and for unretire-still-on-page).
    Writes and commits."""
    out = {"undone": 0, "missing": 0}
    entries = [json.loads(x) for x in open(log_path) if x.strip()]
    for e in reversed(entries):
        did, b = e["deal_id"], e["before"]
        if e.get("kind") == "reread":
            con.execute("DELETE FROM page_reread WHERE url=?", (e["source"],))
            for r in b.get("page_reread") or []:
                con.execute(f"INSERT INTO page_reread ({','.join(r)}) VALUES ({','.join('?' * len(r))})",
                            list(r.values()))
            for r in b.get("needs_extract") or []:
                con.execute("UPDATE page_watch SET needs_extract=? WHERE url=?", (r["needs_extract"], r["url"]))
            out["undone"] += 1
            continue
        if not b.get("deal"):
            out["missing"] += 1
            continue
        d = b["deal"][0]
        con.execute("UPDATE deals SET status=?, last_checked=?, last_confirmed=? WHERE deal_id=?",
                    (d["status"], d["last_checked"], d["last_confirmed"], did))
        con.execute("DELETE FROM deal_refresh WHERE deal_id=?", (did,))
        for r in b["deal_refresh"]:
            con.execute(f"INSERT INTO deal_refresh ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
        keep = set(b.get("evidence_urls") or [])
        for (u,) in con.execute("SELECT url FROM evidence WHERE deal_id=?", (did,)).fetchall():
            if u not in keep:
                con.execute("DELETE FROM evidence WHERE deal_id=? AND url=?", (did, u))
        for r in b["evidence"]:
            con.execute("UPDATE evidence SET checked_at=?, quote=? WHERE deal_id=? AND url=?",
                        (r["checked_at"], r.get("quote"), did, r["url"]))
        for r in b["deal_field"]:
            con.execute("UPDATE deal_field SET checked_at=? WHERE rowid=?", (r["checked_at"], r["rid"]))
        con.execute("DELETE FROM meta WHERE k=?", (f"rej:{did}",))
        for r in b["meta_rej"]:
            con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (r["k"], r["v"]))
        for r in b["retirements"]:
            con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND retired_at=?",
                        (r["restored_at"], r["restored_by"], did, r["retired_at"]))
        con.execute("DELETE FROM deal_tier WHERE deal_id=?", (did,))
        for r in b["deal_tier"]:
            con.execute(f"INSERT INTO deal_tier ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
        src = e.get("source")
        if src:
            con.execute("DELETE FROM page_reread WHERE url=?", (src,))
            for r in b.get("page_reread") or []:
                con.execute(f"INSERT INTO page_reread ({','.join(r)}) VALUES ({','.join('?' * len(r))})",
                            list(r.values()))
            for r in b.get("needs_extract") or []:
                con.execute("UPDATE page_watch SET needs_extract=? WHERE url=?", (r["needs_extract"], r["url"]))
        # (review) the job's own deal_change rows go too (restored / relinked): left in place they made the row
        # `changed_since` for this job and for unretire-still-on-page, and `restored` clears rewrite holds
        con.execute("DELETE FROM deal_change WHERE old_deal_id=? AND source=? AND at>=?", (did, SOURCE, e["at"]))
        out["undone"] += 1
    con.commit()
    return out
