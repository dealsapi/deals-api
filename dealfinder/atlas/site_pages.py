"""Saved home and contact pages of venue sites: the evidence venue identity reads (tiers.site_identity, rule v5;
docs/DECISIONS.md 2026-11-23 "Site identity pages").

PR #51 confirms a local deal only when the venue's site states this venue's street or phone, read from the saved pages
of that site. The live tier cache held only cited pages, so 252 rows that were otherwise good lost `confirmed` for
want of a saved home or contact page. Here:

1. **Saved when read anyway.** The morning refresh already reads a home or contact page for most watched sites; it now
   keeps that page's visible text (and its JSON-LD address / telephone after tiers.LD_MARK) in table `site_page`,
   with the read date. Text is bounded (TEXT_MAX: the head and the tail, where a footer prints the address) and
   stored compressed.
2. **Enrolled when nothing reads one.** A site that a tier row cites, with no home or contact page saved or watched,
   gets its home page enrolled (src 'identity'), and on that first read one linked contact / locations page of the
   same site (PER_SITE pages at most). They are read at the end of a refresh run, at most RUN_CAP a run (the first
   catch-up spreads over mornings), and again every REREAD_D days. Every read is watch.fetch -> verify._get (honest
   User-Agent, robots.txt, per-host pace, the shared rest file, the persistent rests of watch.rest_skip), inside the
   run's wall and per-network cap. A refusal rests the page REST_H and counts as a rest for every job
   (watch.rest_skip). No LLM call ever reads these pages.
3. **Read with no fetch.** `jobs tiers` and tiers.tier_deal read these pages for the site's identity
   (`texts_for_sites`); `jobs refresh-status` reports the tier sites still without identity evidence (`coverage`).

One storage path: the table in the atlas database, nothing else.
"""
from __future__ import annotations

import re
import time
import zlib
from datetime import datetime, timedelta, timezone

from . import store

TEXT_MAX = 20_000           # visible characters kept per page (median home page 3.2k, p99 25k on the 2026-11-20 caches)
TAIL = 8_000                # ... of which the last TAIL when the page is longer (the footer prints the address)
LD_MAX = 2_000              # JSON-LD address / telephone (tiers.ld_contact caps it the same)
REREAD_D = 30               # an enrolled identity page is read again this often (a venue's address rarely changes)
FAILED_D = 7                # a failed / thin first read is tried again after this long
REST_H = 72                 # a refusal: not asked again for this long (watch.REFUSED_REST_H)
# (2026-11-27, "Pacing limits removed") was 300 identity requests a refresh run (a throughput spread over mornings):
# no run cap. Each site is still asked for at most PER_SITE pages every REREAD_D days, under the refresh's per-/24 cap
RUN_CAP = float("inf")
PER_SITE = 2                # enrolled pages per site: its home page and one linked contact / locations page
_CONTACT = re.compile(r"contact|locations?|find-?us|visit-?us|directions|where", re.I)
_SKIP_LINK = re.compile(r"\.(?:pdf|jpe?g|png|gif|webp|svg)(?:$|\?)|mailto:|tel:|javascript:|/wp-admin|/cart|/login|"
                        r"/account|/careers?|/jobs?\b|/gift|/order|/reserv", re.I)


def _now() -> str:
    return store.now_iso()


def bound(text: str) -> str:
    """At most TEXT_MAX characters: the whole page, or its head and its last TAIL (the footer's address)."""
    t = text or ""
    if len(t) <= TEXT_MAX:
        return t
    return t[:TEXT_MAX - TAIL] + " ... " + t[-TAIL:]


def page_body(raw: str) -> str:
    """The saved form of a page (what `jobs tiers` saves for a page it fetches): visible text, bounded, then the
    JSON-LD address and telephone after tiers.LD_MARK."""
    from . import tiers, verify
    ld = tiers.ld_contact(raw)[:LD_MAX]
    return bound(verify.page_text(raw)) + (tiers.LD_MARK + ld if ld else "")


def _pack(s: str) -> bytes:
    return zlib.compress(s.encode("utf-8", "ignore"), 6)


def _unpack(b) -> str:
    if b is None:
        return ""
    if isinstance(b, str):
        return b
    try:
        return zlib.decompress(b).decode("utf-8", "ignore")
    except zlib.error:
        return ""


def same_site(url: str, final_url: str | None) -> bool:
    """(review of #53) The page answered from the site it was asked of (a redirect to another site, e.g. a group's
    site, is not this site's own statement of where it is)."""
    from . import tiers
    return not final_url or tiers.site_key(final_url) == tiers.site_key(url)


def is_identity_page(url: str | None) -> bool:
    """A page venue identity reads as the site's own statement of where it is: its home or contact page."""
    from . import tiers
    return tiers.page_role(url) in ("home", "contact")


def save(con, url: str, raw: str, src: str = "watch", venue_id: str | None = None, at: str | None = None) -> bool:
    """Keep one page read with status 200 (raw HTML). src 'watch' (read anyway by the refresh) or 'identity'
    (enrolled here; due again in REREAD_D days). A page already enrolled keeps its src. Writes; caller commits.
    Returns False for a page with no visible text."""
    from . import tiers
    body = page_body(raw)
    if not body.strip():
        return False
    at = at or _now()
    note_hijack(con, url, body, at)
    due = _plus(at, days=REREAD_D)
    con.execute("INSERT INTO site_page (url, site, role, venue_id, text, chars, read_at, due_at, src, status, tries) "
                "VALUES (?,?,?,?,?,?,?,?,?, 'ok', 0) ON CONFLICT(url) DO UPDATE SET text=excluded.text, "
                "chars=excluded.chars, read_at=excluded.read_at, status='ok', tries=0, "
                "venue_id=COALESCE(site_page.venue_id, excluded.venue_id), "
                "due_at=CASE WHEN site_page.src='identity' THEN excluded.due_at ELSE NULL END",
                (url, tiers.site_key(url), _role(url), venue_id, _pack(body), len(body), at,
                 due if src == "identity" else None, src))
    return True


HIJACKED = "hijacked:"        # meta hijacked:<url> = when it was read so; doubt.py holds the deals (reason `hijacked`)


def note_hijack(con, url: str, text: str, at: str) -> bool:
    """Mark or clear a page as spam now (layers.hijacked), by the text just read. A home page that reads normally clears
    the site's other home addresses too: they may never be read again. Writes; the caller commits."""
    from . import layers, tiers
    bad = layers.hijacked(text)
    if bad:
        con.execute("INSERT OR IGNORE INTO meta VALUES (?,?)", (HIJACKED + url, at))
    else:
        con.execute("DELETE FROM meta WHERE k=?", (HIJACKED + url,))
        if _role(url) == "home":
            con.executemany("DELETE FROM meta WHERE k=?", [(k,) for k, _v in store.meta_prefix(con, HIJACKED).fetchall()
                            if _role(k[len(HIJACKED):]) == "home" and tiers.site_key(k[len(HIJACKED):]) == tiers.site_key(url)])
    return bad


def note_saved(con) -> None:
    """The saved pages judged once by a new rule: a home page that no watched page covers is read again only after REREAD_D."""
    from . import layers
    rule = f"{layers._HIJACK.pattern}{layers._HIJACK_PHRASE.pattern}"
    if con.execute("SELECT 1 FROM meta WHERE k='hijack_rule' AND v=?", (rule,)).fetchone():
        return
    bad = [(HIJACKED + u, at) for u, b, at in con.execute("SELECT url, text, read_at FROM site_page WHERE text IS NOT NULL")
           if layers.hijacked(_unpack(b))]
    con.executemany("INSERT OR IGNORE INTO meta VALUES (?,?)", bad)
    con.execute("INSERT OR REPLACE INTO meta VALUES ('hijack_rule', ?)", (rule,))


def touch(con, url: str, at: str | None = None) -> None:
    """The page answered 304 (not modified): the saved text still stands, read today."""
    at = at or _now()
    con.execute("UPDATE site_page SET read_at=?, due_at=CASE WHEN src='identity' THEN ? ELSE due_at END WHERE url=? "
                "AND text IS NOT NULL", (at, _plus(at, days=REREAD_D), url))


def _role(url: str) -> str:
    from . import tiers
    r = tiers.page_role(url)
    if r == "other" and "/" in tiers.site_key(url):       # a shared host's site root (popmenu.com/<venue>) is its home
        from urllib.parse import urlparse
        if len([s for s in urlparse(url).path.split("/") if s]) <= 1:
            return "home"
    return r


def _plus(iso: str, days: float = 0, hours: float = 0) -> str:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        d = datetime.now(timezone.utc)
    return (d + timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------------ read side
def texts_for_sites(con, sites) -> dict[str, tuple[str, str]]:
    """{url: (text, read_at)} of every saved page of these sites (the `pages` form `jobs tiers` reads). No fetch."""
    out: dict[str, tuple[str, str]] = {}
    sites = [s for s in set(sites or ()) if s]
    for i in range(0, len(sites), 500):
        chunk = sites[i:i + 500]
        for u, b, at in con.execute(f"SELECT url, text, read_at FROM site_page WHERE text IS NOT NULL AND site IN "
                                    f"({','.join('?' * len(chunk))})", chunk):
            t = _unpack(b)
            if t:
                out[u] = (t, at or "")
    return out


# ------------------------------------------------------------------------------------------------ enrolment
def tier_sites(con) -> dict[str, dict]:
    """{site: {venue_id, website, cited, deals, unknown}} for every site an active venue deal cites (tiers.cited);
    unknown: rows whose stored tier misses `confirmed` only for want of identity evidence (read first)."""
    from . import tiers
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                     "COALESCE(found_by,'') != ?", (tiers.OSM_FOUND_BY,))]
    ev = store.deal_evidence(con, ids)
    vid = dict(con.execute("SELECT deal_id, venue_id FROM deals WHERE status='active' AND scope='venue'").fetchall())
    only_unknown = {r[0] for r in con.execute("SELECT deal_id FROM deal_tier WHERE reasons='identity_unknown'")}
    out: dict[str, dict] = {}
    for did in ids:
        e = tiers.cited(ev.get(did, []))
        if not e:
            continue
        s = tiers.site_key(e["url"])
        if not s:
            continue
        x = out.setdefault(s, {"venue_id": vid.get(did), "cited": e["url"], "deals": 0, "unknown": 0})
        x["deals"] += 1
        x["unknown"] += did in only_unknown
    if out:
        web = {}
        for v, w in con.execute("SELECT venue_id, website FROM venues WHERE website IS NOT NULL AND website != ''"):
            web[v] = w
        for s, x in out.items():
            w = web.get(x["venue_id"])
            x["website"] = w if w and tiers.site_key(w) == s else None
    return out


def _watched(con) -> set[str]:
    """Sites whose home or contact page the refresh reads anyway (its targets: owned venue pages, held sites too)."""
    from . import tiers
    out = set()
    for (u,) in con.execute("SELECT url FROM page_watch WHERE scope='venue' AND owner IS NOT NULL AND "
                            "(outcome != 'screened_none' OR error='no_offer_stored')"):
        if is_identity_page(u):
            out.add(tiers.site_key(u))
    return out


def home_url(site: str, website: str | None, cited: str) -> str:
    """The site's home page: the venue's website on file when it is a root of the site, else the cited page's root
    (https://host/, or https://host/<venue> on a shared host)."""
    from urllib.parse import urlparse
    if website:
        w = website if re.match(r"^https?://", website, re.I) else "https://" + website
        if _role(w) == "home":
            return w
    u = urlparse(cited)
    seg = site.split("/", 1)[1] if "/" in site else ""
    return f"{u.scheme or 'https'}://{u.netloc}/" + (seg if seg else "")


def enrol(con, dry_run: bool = False) -> dict:
    """Enrol the home page of every tier site with no home or contact page saved, enrolled or watched. Writes; the
    caller commits. Returns counts."""
    from . import tiers, verify
    if not dry_run:
        note_saved(con)                  # before the first write: its scan takes seconds and must not hold the write lock
        # rows stored before their platform was in SHARED_HOSTS: one site per tenant
        q = ",".join("?" * len(verify.SHARED_HOSTS))
        con.executemany("UPDATE site_page SET site=? WHERE url=?", [(tiers.site_key(u), u) for (u,) in con.execute(
            f"SELECT url FROM site_page WHERE site IN ({q})", verify.SHARED_HOSTS).fetchall()])
        con.execute(f"DELETE FROM venue_site_identity WHERE site IN ({q})", verify.SHARED_HOSTS)
    ts = tier_sites(con)
    have = {r[0] for r in con.execute("SELECT DISTINCT site FROM site_page WHERE role IN ('home','contact')")}
    watched = _watched(con)
    out = {"tier_sites": len(ts), "saved_or_enrolled": 0, "watched": 0, "enrolled_new": 0}
    now = _now()
    for s, x in ts.items():
        if s in have:
            out["saved_or_enrolled"] += 1
            continue
        if s in watched:
            out["watched"] += 1          # saved when the refresh next reads it (0 extra requests)
            continue
        out["enrolled_new"] += 1
        if dry_run:
            continue
        u = home_url(s, x.get("website"), x["cited"])
        con.execute("INSERT OR IGNORE INTO site_page (url, site, role, venue_id, due_at, src, status, tries, prio) "
                    "VALUES (?,?, 'home', ?, ?, 'identity', 'enrolled', 0, ?)",
                    (u, s, x.get("venue_id"), now, int(x["unknown"]) * 1000 + int(x["deals"])))
    return out


def due(con, cap: int, now: str | None = None) -> list[dict]:
    """Enrolled identity pages to read now: never read first (most rows waiting on identity first), then re-reads."""
    now = now or _now()
    return [dict(r) for r in con.execute(
        "SELECT url, site, venue_id, role, read_at, tries FROM site_page WHERE src='identity' AND COALESCE(due_at,'') <= ? "
        "ORDER BY (read_at IS NOT NULL), COALESCE(prio, 0) DESC, COALESCE(due_at, ''), url LIMIT ?", (now, cap))]


def contact_link(raw: str, url: str) -> str | None:
    """One same-site contact / locations / find-us page the home page links, best first (shortest path)."""
    from urllib.parse import urljoin, urlparse
    from . import discover, tiers, verify
    site = tiers.site_key(url)
    best = None
    for href, _label in discover._LINK_RX_ENT.findall((raw or "")[:1_600_000]):
        href = verify._html.unescape(href.strip()).split("#")[0]
        if not href or _SKIP_LINK.search(href):
            continue
        full = urljoin(url, href)
        p = urlparse(full)
        if p.scheme not in ("http", "https") or tiers.site_key(full) != site:
            continue
        last = "/".join(p.path.strip("/").split("/")[-1:])
        if not _CONTACT.search(last) or tiers.page_role(full) != "contact" or p.query:
            continue
        key = (0 if re.search(r"contact|location", last, re.I) else 1, len(p.path), full)
        if best is None or key < best[0]:
            best = (key, full)
    return best[1] if best else None


def read_due(con, skip, deadline: float, net_cap=None, net_count=None, cap: int = RUN_CAP, slice_n: int = 100,
             net_caps=None) -> dict:
    """Read the due identity pages (at most `cap` requests, none started after `deadline`, time.monotonic()), save
    their text, and enrol one linked contact page per site from a home page read. Writes and commits."""
    from . import watch
    res = {"read": 0, "saved": 0, "failed": 0, "refused": 0, "skipped": 0, "capped": 0, "contact_enrolled": 0}
    left = int(min(cap, 10 ** 9))      # (2026-11-27) RUN_CAP is unlimited by default: a count, not inf
    rounds = 0
    seen: set[str] = set()
    while left > 0 and time.monotonic() < deadline and rounds < 3:
        rounds += 1             # (a home page read enrols its contact page: the next round reads it)
        rows = [r for r in due(con, left + len(seen)) if r["url"] not in seen][:left]
        seen.update(r["url"] for r in rows)
        if not rows:
            break
        for i in range(0, len(rows), slice_n):
            if time.monotonic() >= deadline or left <= 0:
                break
            chunk = rows[i:i + min(slice_n, left)]
            got = watch.fetch([{"url": r["url"]} for r in chunk], skip=skip, net_cap=net_cap, net_count=net_count,
                              net_caps=net_caps)
            for r in chunk:
                g = got.get(r["url"]) or {"status": 0, "error": "not fetched", "skipped": True}
                if g.get("capped"):
                    res["capped"] += 1
                    continue                     # never sent: stays due
                now = _now()
                if g.get("skipped"):
                    res["skipped"] += 1          # resting: not sent; try again after the rest
                    con.execute("UPDATE site_page SET due_at=? WHERE url=?", (_plus(now, hours=REST_H), r["url"]))
                    continue
                left -= 1
                res["read"] += 1
                st = g.get("status") or 0
                if st == 200 and not same_site(r["url"], g.get("final_url")):
                    st, g = 0, {**g, "error": f"redirected off the site ({str(g.get('final_url'))[:120]})"}
                if st == 200 and g.get("text") and save(con, r["url"], g["text"], "identity", r.get("venue_id"), now):
                    res["saved"] += 1
                    if r.get("role") == "home" and not g.get("cut"):
                        res["contact_enrolled"] += _enrol_contact(con, r, g["text"], now)
                    continue
                refused = bool(g.get("refused"))
                res["refused" if refused else "failed"] += 1
                # (a refusal rests REST_H; a failure is tried again in FAILED_D days, monthly after three)
                again = _plus(now, hours=REST_H) if refused else \
                    _plus(now, days=FAILED_D if int(r.get("tries") or 0) < 2 else REREAD_D)
                # (review of #53) a refusal is recorded as one even on a page saved before, so rest_skip rests its
                # host for every job; a failure keeps a saved page's status (its text still stands)
                con.execute("UPDATE site_page SET status=CASE WHEN ? OR text IS NULL THEN ? ELSE status END, "
                            "tries=COALESCE(tries,0)+1, checked_at=?, error=?, due_at=? WHERE url=?",
                            (refused, "refused" if refused else "failed", now, str(g.get("error") or st)[:200], again,
                             r["url"]))
            con.commit()
    return res


def _enrol_contact(con, row: dict, raw: str, now: str) -> int:
    n = con.execute("SELECT COUNT(*) FROM site_page WHERE site=? AND src='identity'", (row["site"],)).fetchone()[0]
    if n >= PER_SITE:
        return 0
    c = contact_link(raw, row["url"])
    if not c or con.execute("SELECT 1 FROM site_page WHERE url=?", (c,)).fetchone():
        return 0
    con.execute("INSERT OR IGNORE INTO site_page (url, site, role, venue_id, due_at, src, status, tries, prio) VALUES "
                "(?,?, 'contact', ?, ?, 'identity', 'enrolled', 0, 1000000)", (c, row["site"], row.get("venue_id"), now))
    return 1


# ------------------------------------------------------------------------------------------------ report
def coverage(con) -> dict:
    """`jobs refresh-status`: of the sites tier rows cite, how many have a saved home or contact page, how many wait
    for the refresh to read a watched one, how many wait for their first identity read, and how many have none."""
    ts = tier_sites(con)
    saved = {r[0] for r in con.execute("SELECT DISTINCT site FROM site_page WHERE text IS NOT NULL AND "
                                       "role IN ('home','contact')")}
    pend = {r[0]: r[1] for r in con.execute("SELECT site, MAX(status) FROM site_page WHERE text IS NULL AND "
                                            "src='identity' GROUP BY site")}
    watched = _watched(con)
    out = {"tier_sites": len(ts), "with_saved_page": 0, "watched_not_saved_yet": 0, "enrolled_not_read_yet": 0,
           "first_read_failed_or_refused": 0, "none": 0}
    for s in ts:
        if s in saved:
            out["with_saved_page"] += 1
        elif s in pend:
            out["enrolled_not_read_yet" if pend[s] == "enrolled" else "first_read_failed_or_refused"] += 1
        elif s in watched:
            out["watched_not_saved_yet"] += 1
        else:
            out["none"] += 1
    out["lacking"] = len(ts) - out["with_saved_page"]
    out["pages_saved"] = con.execute("SELECT COUNT(*) FROM site_page WHERE text IS NOT NULL").fetchone()[0]
    out["identity_rereads_due"] = con.execute("SELECT COUNT(*) FROM site_page WHERE src='identity' AND read_at IS NOT "
                                              "NULL AND due_at <= ?", (_now(),)).fetchone()[0]
    out["rows_waiting_on_identity"] = con.execute(
        "SELECT COUNT(*) FROM deal_tier t JOIN deals d USING(deal_id) WHERE d.status='active' AND t.reasons LIKE "
        "'%identity_unknown%' AND t.features LIKE '%\"identity_why\": \"no_home_or_contact_page_saved\"%'").fetchone()[0]
    return out
