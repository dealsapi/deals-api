"""A happy hour's prices from the menu PDF its page links (2026-12-15; docs/DECISIONS.md "Refresh false retirements and
holds; happy-hour prices from linked menu PDFs").

Why (docs/eval/RECALL-2026-12-15.md, the real-use funnel): many venues print their happy hour's times on the page and its
prices in a linked PDF. We stored the times ("Happy hour 4pm-6pm daily"), which the owner's rule does not serve (a
times-only happy hour is not a deal: hold no_stated_offer), or the page-set reader rightly left it out and the refresh
retired it. The priced offer sat one link away and was never read:
  - Linda's Tavern (Seattle): "Happy hour 4pm-6pm daily" held unpriced; "The Happy Meal, cheeseburger & small fry $12"
    is in /s/Lindas_Menu.pdf (Squarespace).
  - Romeo's (NYC): its specials page says "happy hour! check out our happy hour menu! 04:00 pm - 07:00 pm"; the prices
    are in a SpotHopper PDF (static.spotapps.co, a builder host we did not count as the venue's own).
  - Culinary Dropout Del Mar, Root Down, Poquitos: the same shape, the times-only row retired by the page-set read.
`jobs unpriced-fill` (atlas/unpriced_fill.py) already fills a held happy hour from its STORED pages; it never fetches.

What this module does (`jobs menu-pdf-fill`, dry run by default; --apply --log F; --undo --log F):
  targets     the rows under the unpriced hold now (unpriced_fill.current_holds), and with --retired-since ISO the
              happy-hour rows the refresh retired since then (deal_change `expired` by source refresh or rolling, no
              write after it, no other path's rejection mark, no owner decision) that state no offer either
  read        each target's cited pages ON THE VENUE'S OWN SITE (its website's registrable domain; a site several
              venue records share is skipped: a group's or a chain's) are fetched once (watch.fetch -> verify._get: our honest User-Agent,
              robots.txt on every hop, the host's pace and rests; nothing else), the PDFs they link that
              discover.deal_links keeps (a happy-hour / specials / menu link, the site's own host or its builder's file
              host) are fetched the same way and read as text (verify.pdf_text: pdftotext; this job's cap
              MAX_PDF_BYTES), at most PDFS_PER_PAGE per page, best link first; a PDF whose URL names another
              neighbourhood (discover.url_names_other_place) or dated more than 18 months back (discover.menu_stale)
              is not used. An image-only PDF gives no text and decides nothing. Hosts and pages resting from a
              refusal are never asked (watch.rest_skip). With --stored-pdfs (off: blind-read 79%) the site's PDFs the
              store already holds are used too
  keep page   a retired row is a candidate only while its cited page, as fetched now, still carries its quote
              (still_on_page.still_on): the venue still states the happy hour there
  fill        unpriced_fill.candidates -> the page-set reader over the PDF text (unpriced_fill.read_page, `claude -p`)
              -> unpriced_fill.offer_fill (the happy-hour offer whose window is the row's, every price printed in the
              PDF, the row's days and hours stated in its lines)
  apply       per filled row: the PDF's text is kept (page_store), the fill written (unpriced_fill.write_fill: items,
              price, conditions, the hold lifted, a deal_change `repaired`), the PDF added as the row's evidence with
              the reader's quote, and the row's refresh link points at the PDF (deal_refresh present
              `restored:menu-pdf`; the PDF watched for the venue), so a page-set read of the HTML page that left the
              times-only row out does not hold the priced row again; a retired row is also restored (status active,
              the retirement marked restored). --apply and --undo take the morning lock and the refresh lock, after a
              backup. Every write goes to the log first; --undo takes back each row still as --apply left it: run it
              the SAME DAY, before the next morning refresh (a row the refresh rewrote since is left as it is).
ATLAS_MENU_PDF_FILL=0: the morning step does nothing."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from ..switches import switch as _switch

SOURCE = "menu-pdf-fill"
RESTORED_HOW = "restored:menu-pdf"
PDFS_PER_PAGE = 3
_PDF = re.compile(r"\.pdf(?:\?|$)", re.I)
# a PDF link worth reading for a happy hour: its words (path or link text are both in deal_links' tier) or a menu
_PDF_WORDS = re.compile(r"happy|hh\b|_hh|-hh|drink|bar|cocktail|special|deal|menu|food|bites", re.I)


def on() -> bool:
    return _switch("ATLAS_MENU_PDF_FILL")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pdf_links(raw: str, base: str) -> list[str]:
    """The PDFs a venue page links that are worth reading for its happy hour, best first: discover.deal_links' unread
    PDFs (the site's own host or its builder's file host; a happy-hour / specials link, or a menu), then by our words.
    Pure."""
    from . import discover
    try:
        _pages, unread = discover.deal_links(raw or "", base, scored=True)
    except Exception:  # noqa: BLE001 - a page whose links cannot be read links nothing
        return []
    out = []
    for tier, u in sorted(unread, key=lambda x: (-x[0], not _PDF_WORDS.search(x[1]))):
        if _PDF.search(u) and u not in out:
            out.append(u)
    return out


# (Linda's Tavern) a happy-hour menu page of a PDF often prints only its window ("EVERYDAY 4PM - 6PM") as the heading,
# the words "happy hour" being a picture: the row's own window is an anchor too
MAX_PDF_BYTES = 25_000_000      # this job's PDF cap (verify.MENU_PDF_MAX_BYTES; 10 MB elsewhere): Linda's is 11.3 MB


def menu_pdf_urls(con) -> set:
    """The PDFs rows were filled from (deal_change `repaired` by this job, not undone) that a row's refresh link
    still points at: the refresh reads them with verify.MENU_PDF_MAX_BYTES. Reads only."""
    try:
        return {r[0] for r in con.execute(
            "SELECT DISTINCT r.url FROM deal_refresh r JOIN deal_change c ON c.old_deal_id=r.deal_id AND c.url=r.url "
            "WHERE c.source=? AND c.status='repaired'", (SOURCE,)) if r[0]}
    except Exception:  # noqa: BLE001 - a store without the tables: none
        return set()


def _clock(hm: str | None) -> tuple[int, int] | None:
    try:
        h, m = (int(x) for x in str(hm).split(":")[:2])
        return h, m
    except (TypeError, ValueError):
        return None


_HH_PDF = re.compile(r"happy[-_ ]?hour|happyhour|[-_/]hh[-_.]|[-_]hh\b", re.I)
_BARE_PRICE = re.compile(r"(?:[$]\s?\d{1,3}(?:\.\d\d)?|(?<![\d:/.-])\b\d{1,2}(?:\.\d\d)?\b(?![\d:%/]|\s?(?:am|pm|oz|cal)))")


def window_rx(row: dict):
    """A regex for the row's clock window as a menu prints it ("4pm - 6pm", "4-6pm", "4:00 to 6:00 p.m."), or None
    when the row has no start and end. Pure."""
    a, b = _clock(row.get("start_time")), _clock(row.get("end_time"))
    if not a or not b:
        return None

    def one(hm):
        h, m = hm
        h12 = h % 12 or 12
        mm = rf"(?::{m:02d})?" if m == 0 else rf":{m:02d}"
        ap = "(?:am|a\\.m\\.?)" if h < 12 else "(?:pm|p\\.m\\.?)"
        return rf"{h12}{mm}\s?{ap}?"
    return re.compile(rf"\b{one(a)}\s?(?:-|–|—|to|til|till|until)\s?{one(b)}(?!\d)", re.I)


def candidates(row: dict, quotes: list[str], pages: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """unpriced_fill.candidates, plus a PDF whose text prints the row's window with a priced entry in the block under
    it (window_rx). Pure."""
    from . import still_on_page as sop, unpriced_fill as uf
    out = list(uf.candidates(row, quotes, pages))
    if not uf.is_hh_row(row, quotes) or not sop.unpriced(row, quotes):
        return out
    rx = window_rx(row)
    have = {u for u, _t in out}
    for url, text in pages:
        if url in have or not text:
            continue
        ft = uf.page_text(text)
        if (_HH_PDF.search(url) or uf.HH_RX.search(ft)) and len(_BARE_PRICE.findall(ft)) >= 3:
            # a happy-hour PDF (its name or its words) that prints prices, bare ones too ("jardiniera ... 14",
            # "select beer 6"): the reader decides, and offer_fill's gates (the row's window, every price printed)
            out.append((url, text))
            continue
        if not rx:
            continue
        for m in list(rx.finditer(ft))[:uf.CAND_HEADS]:
            ents = uf.entries_of(uf.block_of(ft, (m.start(), m.end())))
            if ents and ents[0]["at"] <= (m.end() - m.start()) + uf.FIRST_NEAR:
                out.append((url, text))
                break
    return out


def targets(con, retired_since: str | None = None, ids: list[str] | None = None) -> dict[str, str]:
    """{deal_id: 'held' | 'retired'}: the held unpriced happy hours, and with retired_since the times-only happy hours
    the refresh retired since then (see the module doc). Reads only."""
    from . import rolling, still_on_page as sop, unpriced_fill as uf
    out: dict[str, str] = {}
    held = uf.current_holds(con) if ids is None else [d for d in ids if con.execute(
        "SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (d,)).fetchone()]
    for did in held:
        out[did] = "held"
    if retired_since:
        rows = con.execute(
            "SELECT d.deal_id, MAX(c.at) FROM deals d JOIN deal_change c ON c.old_deal_id=d.deal_id "
            "WHERE d.status='expired' AND d.scope='venue' AND c.status='expired' AND c.source IN ('refresh','rolling') "
            "AND c.at >= ? GROUP BY d.deal_id", (retired_since,)).fetchall()
        for did, at in rows:
            if ids is not None and did not in ids:
                continue
            later = con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND at > ? AND status != 'expired'",
                                (did, at)).fetchone()
            rej = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{did}",)).fetchone()
            if later or (rej and not str(rej[0]).startswith("refresh_absent:")):
                continue
            r = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
            qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
            if uf.is_hh_row(r, qs) and sop.unpriced(r, qs):
                out[did] = "retired"
    owner = rolling.overridden(con, list(out))
    return {d: k for d, k in out.items() if d not in owner}


FETCH_CHUNK = 40        # urls per watch.fetch call: the wall-time limit is checked between calls


def _fetch(urls: list[str], fetch=None, con=None, deadline: float | None = None, state: dict | None = None
           ) -> dict[str, dict]:
    """watch.fetch (or a test's fetch) for these urls in chunks of FETCH_CHUNK, the persistent rests honoured
    (watch.rest_skip: a host or page resting from a refusal is never asked). Past `deadline` (time.monotonic) no new
    chunk is started: state['stopped'] = 'max_s' and the urls not asked are counted in state['not_fetched']."""
    import time
    from . import watch
    out: dict[str, dict] = {}
    skip = watch.rest_skip(con) if (fetch is None and con is not None) else None
    for i in range(0, len(urls), FETCH_CHUNK):
        if deadline is not None and time.monotonic() > deadline:
            if state is not None:
                state["stopped"] = "max_s"
                state["not_fetched"] = state.get("not_fetched", 0) + len(urls) - i
            break
        chunk = [{"url": u, "etag": None, "last_modified": None} for u in urls[i:i + FETCH_CHUNK]]
        try:
            got = watch.fetch(chunk, skip=skip) if fetch is None else fetch(chunk)
        except Exception:  # noqa: BLE001 - a failed fetch reads nothing
            got = {}
        out.update(got or {})
    return out


def _text(g: dict | None) -> tuple[str | None, bool]:
    """(visible text, is_pdf) of one fetch answer; (None, False) when it gave no page."""
    from . import verify
    if not g or g.get("skipped") or g.get("refused") or g.get("error") or (g.get("status") or 0) != 200:
        return None, False
    raw = g.get("text") or ""
    is_pdf = "<pre>" in raw[:200] and "from=pdf" in str(g.get("content_type") or "from=pdf")
    return (verify.page_text(raw) if raw else None), is_pdf


def _shared(con, site: str | None) -> bool:
    """Several venue records have this registrable domain as their website (a group's or a chain's site)."""
    if not site:
        return True
    return con.execute("SELECT COUNT(DISTINCT venue_id) FROM venues WHERE website LIKE ?",
                       (f"%{site}%",)).fetchone()[0] > 1


STORED_PDF_D = 45       # a PDF of the venue's own site that a sweep or the refresh read and stored this recently


def stored_pdfs(con, sites: set[str], max_n: int = 4) -> list[tuple[str, str]]:
    """[(url, text)] PDFs of these sites (registrable domains) whose text the store holds (page_read, read within
    STORED_PDF_D days), happy-hour names first. Reads only."""
    from datetime import timedelta
    from . import page_store, verify
    if not sites:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=STORED_PDF_D)).isoformat(timespec="seconds")
    out = []
    for site in sorted(sites):
        # (blind read of 12-15: 4 of 30 fills were another branch's PDF) a site several venue records share is a
        # group's or a chain's: which branch a stored PDF is for is not known without the page that links it
        if _shared(con, site):
            continue
        rows = con.execute("SELECT url, MAX(read_at) FROM page_read WHERE url LIKE ? AND url LIKE '%.pdf%' AND "
                           "read_at >= ? GROUP BY url", (f"%{site}%", since)).fetchall()
        for u, _at in sorted(rows, key=lambda r: not _HH_PDF.search(r[0])):
            if verify.reg_domain(verify.host_of(u)) != site or not _PDF.search(u):
                continue
            got = page_store.newest(con, u)
            if got and got[0]:
                out.append((u, got[0]))
    return out[:max_n]


def plan(con, retired_since: str | None = None, ids: list[str] | None = None, *, model: bool = True,
         workers: int = 3, fetch=None, limit: int | None = None, log_reads: str | None = None,
         no_fetch: bool = False, stored: bool = False, max_s: float | None = None) -> dict:
    """Every target whose cited page links a menu PDF that states its priced happy hour: {rows: [{deal_id, kind,
    title, before, fill, pdf, pdf_text}], counts}. Fetches (robots-honouring, see the module doc) and asks the reader;
    writes nothing."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from . import discover, still_on_page as sop, unpriced_fill as uf, verify
    deadline = time.monotonic() + max_s if max_s else None     # --max-s: no new fetch past it; what was read is used
    tg = targets(con, retired_since, ids)
    if limit:
        tg = dict(list(tg.items())[:limit])
    out = {"targets": len(tg), "held": sum(k == "held" for k in tg.values()),
           "retired": sum(k == "retired" for k in tg.values()), "pages_fetched": 0, "pdfs_fetched": 0,
           "pdfs_text": 0, "pdfs_stale": 0, "retired_quote_gone": 0, "candidates": 0, "reads": 0, "read_failed": 0,
           "fill": 0, "rows": []}
    rows: dict[str, dict] = {}
    by_page: dict[str, list[str]] = {}
    for did, kind in tg.items():
        r = dict(con.execute("SELECT d.*, v.name AS v_name, v.addr AS v_addr, v.website AS v_site, v.lat AS v_lat, "
                             "v.lon AS v_lon FROM deals d LEFT JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                             (did,)).fetchone())
        ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=?", (did,)).fetchall()
        urls = [u for u in dict.fromkeys(u for u, _q in ev if u) if not _PDF.search(u)]
        # (review of #268) only the venue's own site, never a page of another domain, and not a site several venue
        # records share (a group's or a chain's: which branch a linked PDF is for is not known)
        site = verify.reg_domain(verify.host_of(r.get("v_site") or ""))
        own = [u for u in urls if site and verify.reg_domain(verify.host_of(u)) == site]
        if not own or _shared(con, site):
            out["skipped_shared_or_offsite"] = out.get("skipped_shared_or_offsite", 0) + 1
            continue
        rows[did] = {"row": r, "kind": kind, "quotes": [q for _u, q in ev if q], "urls": own[:2]}
        for u in own[:2]:
            by_page.setdefault(u, []).append(did)
    got = {} if no_fetch else _fetch(list(by_page), fetch, con, deadline, out)
    out["pages_fetched"] = sum(1 for g in got.values() if _text(g)[0])
    pdfs_of: dict[str, list[str]] = {}
    page_text: dict[str, str] = {}
    for u, g in got.items():
        t, _p = _text(g)
        if not t:
            continue
        page_text[u] = t
        pdfs_of[u] = pdf_links(g.get("text") or "", g.get("final_url") or u)[:PDFS_PER_PAGE]
    want = list(dict.fromkeys(p for ps in pdfs_of.values() for p in ps))
    keep_urls = set(verify.MENU_PDF_URLS)
    verify.MENU_PDF_URLS = keep_urls | set(want)        # this job's PDFs read up to MAX_PDF_BYTES (verify.pdf_cap)
    try:
        gp = {} if no_fetch else _fetch(want, fetch, con, deadline, out)
    finally:
        verify.MENU_PDF_URLS = keep_urls
    out["pdfs_fetched"] = len(want)
    pdf_text: dict[str, str] = {}
    for u, g in gp.items():
        t, _p = _text(g)
        if not t or len(re.sub(r"\s+", "", t)) < verify.PDF_MIN_CHARS:
            continue
        if discover.menu_stale(discover.menu_date(u, t, True)):
            out["pdfs_stale"] += 1
            continue
        pdf_text[u] = t
    out["pdfs_text"] = len(pdf_text)
    cand: dict[str, dict] = {}
    for did, c in rows.items():
        r = c["row"]
        vll = {"lat": r.get("v_lat"), "lon": r.get("v_lon")}
        pages = [(p, pdf_text[p]) for u in c["urls"] for p in pdfs_of.get(u, []) if p in pdf_text
                 and not discover.url_names_other_place(p, vll)]       # another branch's PDF ("/soho-menu.pdf")
        # the site's PDFs the store already holds (a sweep or the refresh read them): no request at all
        have = {u for u, _t in pages}
        for u, t in (stored_pdfs(con, {verify.reg_domain(verify.host_of(x)) for x in c["urls"]}) if stored else []):
            if u not in have and not discover.menu_stale(discover.menu_date(u, t, True)) and \
                    not discover.url_names_other_place(u, vll):
                pages.append((u, t))
                out["stored_pdf_pages"] = out.get("stored_pdf_pages", 0) + 1
        if not pages:
            continue
        if c["kind"] == "retired" and not any(u in page_text for u in c["urls"]):
            # no fresh read of its cited page (store-only run): its newest stored text stands in
            from . import page_store
            for u in c["urls"]:
                got_t = page_store.newest(con, u)
                if got_t:
                    page_text[u] = got_t[0]
        if c["kind"] == "retired":
            forms = [f for u in c["urls"] if u in page_text for f in sop.page_forms(u, None, page_text[u])]
            # its times line itself, on purpose: still_on skips a times-only quote as not distinctive, and that line
            # is the happy hour this row is
            if not any(sop.quote_on(q, idx) for q in c["quotes"] if q for _u, idx in forms):
                out["retired_quote_gone"] += 1
                continue            # the venue's page no longer states the happy hour it was stored from
        cp = candidates(r, c["quotes"], pages)
        if cp:
            cand[did] = dict(c, pages=cp, venue={"name": r.get("v_name"), "addr": r.get("v_addr")})
    out["candidates"] = len(cand)
    out["candidate_ids"] = sorted(cand)
    if not (model and cand):
        return out
    need = {u: (c["venue"], t) for c in cand.values() for u, t in c["pages"]}
    answers: dict[str, list | None] = {}

    def one(u):
        v, t = need[u]
        return u, *uf.read_page(v, u, t)

    with ThreadPoolExecutor(max(1, workers)) as ex:
        for u, offers, meta in ex.map(one, list(need)):
            answers[u] = offers
            out["reads"] += 1
            out["read_failed"] += offers is None
            if log_reads:
                with open(log_reads, "a") as f:
                    f.write(json.dumps({"url": u, "offers": offers, "meta": meta}, default=str) + "\n")
    for did, c in cand.items():
        for u, t in c["pages"]:
            g = uf.offer_fill(c["row"], c["quotes"], answers.get(u) or [], c["venue"], u, uf.page_text(t)) \
                if answers.get(u) else None
            if g:
                out["rows"].append({"deal_id": did, "kind": c["kind"], "title": c["row"]["title"],
                                    "venue": c["row"].get("v_name"), "cited": c["urls"],
                                    "before": {"items": c["row"]["items"], "price": c["row"]["price"],
                                               "status": c["row"]["status"]},
                                    "fill": g, "pdf": u, "pdf_text": t})
                break
    out["fill"] = len(out["rows"])
    return out


def _restore(con, did: str, url: str, now: str) -> dict:
    """A retired row back to serving: status active, deal_refresh present (RESTORED_HOW), its open retirement marked
    restored. Returns what undo needs. Caller commits."""
    from . import writer
    rr = con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    rej = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{did}",)).fetchone()
    ret = [r[0] for r in con.execute("SELECT retired_at FROM refresh_retirement WHERE deal_id=? AND restored_at IS NULL",
                                     (did,))]
    writer.set_status(con, did, "active", source=SOURCE, reason="its happy hour's prices are in the menu PDF its "
                      "page links, and the page still states the happy hour", url=url, checked_at=now)
    con.execute("DELETE FROM meta WHERE k=?", (f"rej:{did}",))
    con.execute("UPDATE deal_refresh SET verdict='present', how=?, confirmed_at=?, checked_at=?, misses=0, "
                "first_miss_at=NULL, last_miss_at=NULL, reason=?, verdict_at=NULL WHERE deal_id=?",
                (RESTORED_HOW, now, now, f"menu-pdf-fill: priced from {url}"[:400], did))
    con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND restored_at IS NULL",
                (now, SOURCE, did))
    return {"refresh": dict(rr) if rr else None, "rej": rej[0] if rej else None, "retirements": ret}


def _link_pdf(con, did: str, pdf: str, now: str) -> bool:
    """(review of #268) the filled row is checked from now on against the PDF its prices come from: deal_refresh
    points at the PDF (present, RESTORED_HOW), and the PDF is watched for the row's venue (enrolled when not watched),
    so a page-set read of the HTML page that left the times-only row out does not hold the priced row again. Returns
    True when the PDF was enrolled here (undo removes it). Caller commits."""
    from . import refresh, watch
    vid = (con.execute("SELECT venue_id FROM deals WHERE deal_id=?", (did,)).fetchone() or [None])[0]
    new = not con.execute("SELECT 1 FROM page_watch WHERE url=?", (pdf,)).fetchone()
    if new:
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, changes, norm_v) "
                    "VALUES (?, 'venue', ?, 'linked', ?, ?, 0, 0, ?)", (pdf, vid, now, refresh.DAILY_H, watch.NORM_V))
    con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, pdf, now))
    con.execute("UPDATE deal_refresh SET url=?, linked_at=?, verdict='present', how=?, confirmed_at=?, checked_at=?, "
                "misses=0, first_miss_at=NULL, last_miss_at=NULL, page_hash=NULL, verdict_at=NULL, reason=? "
                "WHERE deal_id=?", (pdf, now, RESTORED_HOW, now, now, f"{SOURCE}: priced from {pdf}"[:400], did))
    return new


def apply(con, p: dict, log: str) -> dict:
    """Write each planned fill (see the module doc), the log first. A row whose items, price or status moved since the
    plan is left alone. Commits."""
    from collections import Counter
    from . import page_store, rolling, store, unpriced_fill as uf, verify
    done = Counter()
    f = open(log, "x")
    owner = rolling.overridden(con, [o["deal_id"] for o in p["rows"]])
    with f:
        for o in p["rows"]:
            did, now = o["deal_id"], store.now_iso()
            r = con.execute("SELECT items, price, status FROM deals WHERE deal_id=?", (did,)).fetchone()
            if did in owner:
                done["owner_decided"] += 1
                continue
            if r is None or {"items": r["items"], "price": r["price"], "status": r["status"]} != o["before"]:
                done["changed_since"] += 1
                continue
            page_store.keep(con, o["pdf"], o.get("pdf_text"), SOURCE)
            rr0 = con.execute("SELECT * FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
            rr0 = dict(rr0) if rr0 else None
            restored = _restore(con, did, o["pdf"], now) if o["kind"] == "retired" else None
            watched_new = _link_pdf(con, did, o["pdf"], now)
            e = uf.write_fill(con, did, o["fill"], source=SOURCE)
            had_ev = con.execute("SELECT 1 FROM evidence WHERE deal_id=? AND url=?", (did, o["pdf"])).fetchone()
            if not had_ev:
                q = str(o["fill"].get("block") or "").split(" || ")[0][:160]
                con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) "
                            "VALUES (?,?,?,?,?,1,?)", (did, o["pdf"], verify.host_of(o["pdf"]), "venue_site", q, now))
            f.write(json.dumps(dict(e, kind="apply", restored=restored, evidence_added=not had_ev, pdf=o["pdf"],
                                    status_before=o["before"]["status"], refresh_before=rr0,
                                    watch_added=watched_new), default=str) + "\n")
            done["restored" if restored else "filled"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Take back every row of `log` still as --apply left it: the fill (unpriced_fill.undo_entry), the evidence added,
    and for a restored row its status, refresh record, rejection mark and retirement. Commits."""
    from collections import Counter
    from . import store, unpriced_fill as uf, writer
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") != "apply":
            continue
        did = e["deal_id"]
        if not uf.undo_entry(con, e):
            done["changed_since"] += 1
            continue
        if e.get("evidence_added"):
            con.execute("DELETE FROM evidence WHERE deal_id=? AND url=?", (did, e["pdf"]))
        if "refresh_before" in e:
            con.execute("DELETE FROM deal_refresh WHERE deal_id=?", (did,))
            rb = e.get("refresh_before")
            if rb:
                cols = list(rb)
                con.execute(f"INSERT INTO deal_refresh ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [rb[k] for k in cols])
        if e.get("watch_added") and not con.execute("SELECT 1 FROM deal_refresh WHERE url=?", (e["pdf"],)).fetchone():
            con.execute("DELETE FROM page_watch WHERE url=? AND checks=0", (e["pdf"],))
        rs = e.get("restored")
        if rs:
            writer.set_status(con, did, e.get("status_before") or "expired", source=f"{SOURCE} --undo",
                              reason=f"undo of {SOURCE} {str(e.get('at', ''))[:19]}")
            if rs.get("refresh") and "refresh_before" not in e:
                cols = list(rs["refresh"])
                con.execute(f"INSERT OR REPLACE INTO deal_refresh ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [rs["refresh"][k] for k in cols])
            if rs.get("rej") is not None:
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", rs["rej"]))
            for at in rs.get("retirements") or []:
                con.execute("UPDATE refresh_retirement SET restored_at=NULL, restored_by=NULL WHERE deal_id=? AND "
                            "retired_at=? AND restored_by=?", (did, at, SOURCE))
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def _locked(con, fn, *args):
    """fn(con, *args) under the morning job's lock and the refresh lock (review of #268: no write beside a running
    morning or refresh), after a backup of the store unless ATLAS_NO_BACKUP=1. Returns (result, error)."""
    from . import onboard, refresh
    if os.environ.get("ATLAS_NO_BACKUP") != "1":
        from .jobs import backup_db
        backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                return None, "a refresh is running (meta refresh:lock)"
            return fn(con, *args), None
    except onboard.Busy as ex:
        return None, f"busy: {ex}"


def add_parser(sub) -> None:
    x = sub.add_parser("menu-pdf-fill", help="(2026-12-15, atlas/menu_pdf.py) held / retired times-only happy hours "
                                             "whose page links a menu PDF stating the prices: fetched (robots, our UA), "
                                             "read, filled; dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--retired-since", default=None, help="also the times-only happy hours the refresh retired since "
                                                        "this ISO time")
    x.add_argument("--ids", default=None, help="only these deal ids (comma-separated)")
    x.add_argument("--limit", type=int, default=None)
    x.add_argument("--report", default=None, help="write the plan (each fill and its PDF) to this JSON file")
    x.add_argument("--plan", default=None, help="--apply: apply this saved --report instead of reading again")
    x.add_argument("--workers", type=int, default=3)
    x.add_argument("--max-s", type=float, default=None, help="wall-time limit for fetching (seconds): no new fetch is "
                                                             "started past it; the pages and PDFs read so far are used")
    x.add_argument("--no-model", action="store_true", help="fetch and find the candidates only; no reader call")
    x.add_argument("--stored-pdfs", action="store_true", help="also the site PDFs the store already holds (not linked from "
                                                              "the row's page: blind-read 79%%, below the bar; off)")
    x.add_argument("--no-fetch", action="store_true", help="no request (with --stored-pdfs: the stored PDFs only)")


def cli(a) -> int:
    from . import store
    con = store.connect()
    if a.undo:
        if not (a.log and os.path.exists(a.log)):
            print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
            return 2
        got, err = _locked(con, undo, a.log)
        print(json.dumps({"error": err} if err else got, indent=1))
        return 1 if err else 0
    if a.apply and not on():
        print(json.dumps({"skipped": "ATLAS_MENU_PDF_FILL=0"}))
        return 0
    log = a.log or str(store.DB.parent / "logs" / f"menu-pdf-fill-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if a.apply and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    if a.plan:
        p = json.load(open(a.plan))
    else:
        ids = [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None
        p = plan(con, a.retired_since, ids, workers=a.workers, limit=a.limit, model=not a.no_model,
                 no_fetch=a.no_fetch, stored=a.stored_pdfs, max_s=a.max_s)
    if a.report and not a.plan:
        with open(a.report, "w") as f:
            json.dump(p, f, indent=1, default=str)
    res = {k: v for k, v in p.items() if k != "rows"} | {
        "fills": [{"deal_id": o["deal_id"], "kind": o["kind"], "venue": o.get("venue"), "title": o["title"],
                   "pdf": o["pdf"], "items": o["fill"]["items"][:6]} for o in p["rows"][:40]]}
    if a.apply:
        got, err = _locked(con, apply, p, log)
        if err:
            print(json.dumps({"error": err}))
            return 1
        res["applied"] = got
        res["log"] = log
    print(json.dumps(res, indent=1, default=str))
    return 0
