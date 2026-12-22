"""The venue's other pages (2026-11-24, op59; docs/DECISIONS.md "Sibling pages before a retirement").

On the 2026-11-24 morning 5 of 44 retirements were wrong, all for one reason: the deal cited a home page whose
specials widget lists only the coming days (SpotHopper-style), so the offer was absent there that morning and the
verdict said "gone", while the venue's own specials / events page still stated it. Before a deal the refresh missed
twice goes to the verdict, it is now matched against the venue's other known pages of the same site (the pages
the refresh already watches for that venue, its enrolled specials subpages, its saved identity pages). Found there ->
kept, and its citation moves there (refresh.keep_on_sibling, through writer.repoint). No new crawling: only pages
the pipeline already knows for the venue. (The "upcoming days" widget rule, `kept:rotating`, was removed on
2026-11-27: the vendor's day-by-day lists are read by atlas/rolling.py and never reach the verdict.)

Pure helpers here; the DB lookups take a connection and only read."""
from __future__ import annotations

import math
import os
from ..switches import switch as _switch
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

PER_VENUE = 4            # known pages of the site that may be read now, per venue (the offer-like ones first)
IN_HAND_MAX = int(os.environ.get("ATLAS_SIBLINGS_IN_HAND_MAX") or 16)   # known pages of the site matched when their
                                                                         # text is already in hand (no request); 4 = before op69
FETCH_PER_VENUE = 2      # ... of which not read this run and not held fresh: read now, at most this many a venue
# (2026-11-27, "Pacing limits removed") was 60 a run, which left later venues' retirements without their sibling check:
# no run cap now. FETCH_PER_VENUE (2 a venue: what one venue's host is asked for) is unchanged
FETCH_RUN_CAP = float("inf")
HELD_FRESH_H = 24.0 * 7  # a saved page text (site_page / page_snapshot) this fresh counts as read, unless the page
                         # changed after it was saved (2026-11-27; 26 h before: refresh.OVERDUE_H)
UNCHANGED_CHECK_H = 26.0  # _held_unchanged: the page was read unchanged within this long (refresh.OVERDUE_H)
QUOTE_MAX = 160          # evidence.quote

_OFFERISH = re.compile(r"special|happy|hh\b|deal|event|calendar|weekly|promo|offer|drink|menu|brunch|lunch|bar", re.I)
_MON_RX = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|" \
          r"nov(?:ember)?|dec(?:ember)?)"


def canon_url(u: str | None) -> str:
    """One spelling of a page: no scheme, no www., lower-case host, no trailing slash, no fragment."""
    p = urlparse(str(u or "") if re.match(r"^https?://", str(u or ""), re.I) else f"https://{u or ''}")
    host = (p.hostname or "").lower().removeprefix("www.")
    path = re.sub(r"/+$", "", p.path or "")
    return host + path + (f"?{p.query}" if p.query else "")


def url_alts(url: str) -> list[str]:
    """(2026-12-06) The same page under the other scheme, with / without "www." and the trailing slash, the spelling
    given first (still_on_page._alts' rule). Pure."""
    import re as _re
    m = _re.match(r"(https?)://(www\.)?(.*)$", url or "")
    alts = [url]
    if m:
        for sch in ("https", "http"):
            for w in ("www.", ""):
                alts.append(f"{sch}://{w}{m.group(3)}")
    return list(dict.fromkeys(a2 for a in alts for a2 in (a, a.rstrip("/"), a.rstrip("/") + "/")))


_URL_DATE = re.compile(r"/(20\d\d)[/-](0[1-9]|1[0-2])(?:[/-](0[1-9]|[12]\d|3[01]))?(?=[/-]|$)")


def past_dated_url(u: str | None, today: date) -> bool:
    """(review of #65) A page whose path carries a date before today: one past event of a series
    ("/event/thirsty-thursdays-2-2-2/2026-11-19/", which says the event has passed) or a dated news post
    ("/about/news-reviews/2024/01/19/..."). Such a page is an archive: it is never a sibling that keeps an offer. Pure."""
    for m in _URL_DATE.finditer(urlparse(str(u or "")).path or ""):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3) or 28)
        try:
            if date(y, mo, d) < today - timedelta(days=0 if m.group(3) else 31):
                return True
        except ValueError:
            continue
    return False


def candidates(con, venue_id: str | None, url: str, extra: list[str] | tuple = ()) -> list[dict]:
    """The venue's other known pages on the cited page's site: pages the refresh watches for this venue, its enrolled
    specials subpages, its saved identity pages, (2026-11-27) `extra`: the other pages the rows being checked already
    cite as evidence, and (OTHER_RECORDS) the same site's pages held under another record of the same place (kin); one
    per spelling, the cited page itself left out; the venue's own pages first; within each, offer-like paths and pages
    carrying other linked deals. [{url, outcome, status, linked, rel}] (rel 'own' | 'place'). Reads only."""
    from . import tiers
    if not venue_id:
        return []
    site = tiers.site_key(url)
    me = canon_url(url)
    rows: dict[str, dict] = {}

    def add(u, outcome=None, status=None, linked=0):
        if not u or tiers.site_key(u) != site:
            return
        k = canon_url(u)
        if k == me:
            return
        r = rows.get(k)
        if r is None:
            rows[k] = {"url": u, "outcome": outcome, "status": status, "linked": linked or 0}
        else:   # the spelling the refresh reads wins (it holds the page's watch state)
            if outcome and not r.get("outcome"):
                r.update(url=u, outcome=outcome, status=status)
            r["linked"] = max(r["linked"], linked or 0)

    owners = {venue_id: "own"}
    if OTHER_RECORDS:
        owners.update(kin(con, venue_id, site))
    for owner, rel in owners.items():
        n0 = len(rows)
        for u, outcome, status, n in con.execute(
                "SELECT p.url, p.outcome, p.status, (SELECT COUNT(*) FROM deal_refresh r JOIN deals d USING(deal_id) WHERE "
                "r.url=p.url AND d.status='active') FROM page_watch p WHERE p.owner=? AND p.scope='venue'", (owner,)):
            add(u, outcome, status, n)
        for (u,) in con.execute("SELECT url FROM watch_subpage WHERE owner=?", (owner,)):
            add(u)
        for (u,) in con.execute("SELECT url FROM site_page WHERE venue_id=? AND status='ok'", (owner,)):
            add(u)
        if rel == "own":
            for u in extra or ():
                k = canon_url(u)
                new = k not in rows
                w = con.execute("SELECT outcome, status FROM page_watch WHERE url=?", (u,)).fetchone()
                add(u, w[0] if w else None, w[1] if w else None)
                if new and k in rows:
                    rows[k]["extra"] = True     # matched when its text is in hand, never fetched for (no new reads)
        for k in list(rows)[n0:]:
            rows[k]["rel"] = rel
    today = date.today()
    out = [r for r in rows.values()
           if r.get("outcome") not in ("refused", "skipped") and not (r.get("outcome") == "failed" and
                                                                     (r.get("status") or 0) in (404, 410))
           and not past_dated_url(r["url"], today)]
    out.sort(key=lambda r: (0 if r.get("rel", "own") == "own" else 1,
                            0 if _OFFERISH.search(urlparse(r["url"]).path or "") else 1, -r["linked"],
                            0 if tiers.page_role(r["url"]) != "home" else 1, r["url"]))
    return out


# ---- (2026-11-26, op69) the same site's pages held under another venue record. On the 2026-11-26 morning one of the
# five wrong retirements had its offer on a page of the same site that the refresh had read that morning, but under
# another venue record: Patterson Park's specials page belongs to a duplicate record of the same place (same name,
# same point). candidates() looked only at the cited page's own owner. Now it also takes the pages of a record of the
# same place: same site, same name or brand, within SAME_PLACE_M of the owner's point (all its pages).
# ATLAS_SIBLINGS_OTHER_RECORDS=0 turns this off (the owner's own pages only, as before).
# (2026-11-27) The other-branch relation (chain-wide pages of another branch, ATLAS_SIBLINGS_OTHER_BRANCHES, off by
# default since the review of #72: the path rule did not tell a chain-wide page from a branch's own) is deleted.
OTHER_RECORDS = _switch("ATLAS_SIBLINGS_OTHER_RECORDS")
SAME_PLACE_M = 150.0


def kin(con, venue_id: str | None, site: str) -> dict[str, str]:
    """{other venue_id: 'place'} of the records whose pages share the cited page's site and are a record of the same
    place (same normalised name or brand key, within SAME_PLACE_M). Records with no point are left out. Reads
    only."""
    from . import store
    if not venue_id or not site:
        return {}
    me = con.execute("SELECT venue_id, name, norm_name, brand_key, lat, lon FROM venues WHERE venue_id=?",
                     (venue_id,)).fetchone()
    if not me or me[4] is None or me[5] is None:
        return {}
    like = f"%{site.split('/')[0]}%"
    others: set[str] = set()
    # (2026-12-21) only the owners near the venue (a box a little wider than SAME_PLACE_M, which every record kept
    # below must be within): the same answer as every owner of the site, without reading all of page_watch per page
    dy = SAME_PLACE_M * 1.2 / 111_000
    dx = dy / max(0.01, math.cos(math.radians(float(me[4]))))
    for (o,) in con.execute("SELECT DISTINCT p.owner FROM venues v CROSS JOIN page_watch p ON p.owner=v.venue_id WHERE "
                            "v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ? AND p.scope='venue' AND p.url LIKE ? AND "
                            "p.owner<>?", (me[4] - dy, me[4] + dy, me[5] - dx, me[5] + dx, like, venue_id)):
        others.add(o)
    for (o,) in con.execute("SELECT DISTINCT venue_id FROM site_page WHERE site=? AND venue_id IS NOT NULL AND venue_id<>?",
                            (site, venue_id)):
        others.add(o)
    for (o,) in con.execute("SELECT DISTINCT owner FROM watch_subpage WHERE site=? AND owner IS NOT NULL AND owner<>?",
                            (site, venue_id)):
        others.add(o)
    out: dict[str, str] = {}
    for o in sorted(x for x in others if x):
        v = con.execute("SELECT venue_id, name, norm_name, brand_key, lat, lon, website FROM venues WHERE venue_id=?",
                        (o,)).fetchone()
        if not v or v[4] is None or v[5] is None:
            continue
        same_name = bool(me[2] and v[2] and me[2] == v[2]) or bool(me[1] and _name(me[1]) == _name(v[1]))
        same_brand = bool(me[3] and v[3] and me[3] == v[3])
        if not (same_name or same_brand):
            continue
        if store.haversine_m(float(me[4]), float(me[5]), float(v[4]), float(v[5])) <= SAME_PLACE_M:
            out[o] = "place"
    return out


def _name(s: str | None) -> str:
    from . import verify
    return re.sub(r"[^a-z0-9]+", " ", verify._fold(s or "")).strip()


def _changed_at(con, url: str) -> str:
    """When the refresh last saw the page change ('' when never, or not watched)."""
    best = ""
    # (review of the 2026-12-06 fix) every spelling, as held_text now searches every spelling's saved text
    for u in url_alts(url):
        w = con.execute("SELECT changed_at FROM page_watch WHERE url=?", (u,)).fetchone()
        if w and w[0] and str(w[0]) > best:
            best = str(w[0])
    return best


def held_text(con, url: str, since: str) -> tuple[str, str, str] | None:
    """(visible text, source, read time) of a page we already hold, read at or after `since` (since_iso: HELD_FRESH_H,
    7 days) and not before the page's last recorded change (page_watch.changed_at: an older text is not the page as it
    reads now): the site's saved page (site_page, the refresh saves the identity pages it reads) or an evidence-v2
    snapshot of that URL (a PDF's stored text too). None when neither is that fresh. Reads only."""
    from . import site_pages
    best = None
    window = str(since)
    since = max(window, _changed_at(con, url))
    # (2026-12-06, "Absent from a page that is not its source") every spelling of the page: a snapshot stored under
    # https://www. for a page watched as https:// (Pony Bar's happy-hour menu) was never found
    for u in url_alts(url):
        r = con.execute("SELECT text, read_at FROM site_page WHERE url=? AND status='ok' AND read_at>=?", (u, since)).fetchone()
        if r and r[0] is not None and (best is None or str(r[1]) > best[2]):
            best = (site_pages._unpack(r[0]), "site_page", str(r[1]))
        s = con.execute("SELECT text, at FROM page_snapshot WHERE url=? AND at>=? ORDER BY at DESC LIMIT 1",
                        (u, since)).fetchone()
        if s and (best is None or str(s[1]) > best[2]):
            import zlib
            try:
                best = (zlib.decompress(s[0]).decode("utf-8", "ignore"), "snapshot", str(s[1]))
            except zlib.error:
                pass
    if (best is None or not best[0].strip()) and HELD_UNCHANGED:
        best = _held_unchanged(con, url, unchanged_since(window))
    return best if best and best[0].strip() else None


# (2026-11-26, op69) an older saved text of a page the refresh read within HELD_FRESH_H and found unchanged since that
# text was saved (page_watch: checked since `since`, outcome unchanged, changed_at not after the saved text) is the
# page as it reads now. Rosa Mexicano's lunch-combo page was read unchanged at 15:34 that morning; its saved text
# was older than a day and was not used. ATLAS_SIBLINGS_HELD_UNCHANGED=0 turns this off.
HELD_UNCHANGED = _switch("ATLAS_SIBLINGS_HELD_UNCHANGED")
UNCHANGED_MAX_D = 7


def _held_unchanged(con, url: str, since: str) -> tuple[str, str, str] | None:
    from . import site_pages
    import zlib
    alts = url_alts(url)
    for u in alts:
        w = con.execute("SELECT checked_at, changed_at, outcome FROM page_watch WHERE url=?", (u,)).fetchone()
        if not w or not w[0] or str(w[0]) < since or w[2] not in ("unchanged_hash", "unchanged_304"):
            continue
        # never changed since the refresh first watched it: a saved text of the last UNCHANGED_MAX_D days only
        # (review of the 2026-12-06 fix) the latest change any spelling's watch saw bounds the saved text too
        changed = max(str(w[1] or ""), _changed_at(con, url)) or (
            datetime.fromisoformat(since) - timedelta(days=UNCHANGED_MAX_D)).isoformat(timespec="seconds")
        # (2026-12-06) the saved text under any spelling of the page (the watch row's own spelling first)
        q = ",".join("?" * len(alts))
        s = con.execute(f"SELECT text, at FROM page_snapshot WHERE url IN ({q}) AND at>=? ORDER BY url=? DESC, at DESC "
                        "LIMIT 1", alts + [changed, u]).fetchone()
        if s:
            try:
                return zlib.decompress(s[0]).decode("utf-8", "ignore"), "snapshot_unchanged", str(s[1])
            except zlib.error:
                pass
        r = con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({q}) AND status='ok' AND read_at>=? "
                        "ORDER BY url=? DESC LIMIT 1", alts + [changed, u]).fetchone()
        if r and r[0] is not None:
            return site_pages._unpack(r[0]), "site_page_unchanged", str(r[1])
    return None


def since_iso(hours: float = HELD_FRESH_H, now: datetime | None = None) -> str:
    return ((now or datetime.now(timezone.utc)) - timedelta(hours=hours)).isoformat(timespec="seconds")


def unchanged_since(window: str) -> str:
    """The read-unchanged rule's own bound for a held_text window of HELD_FRESH_H: read within UNCHANGED_CHECK_H of
    the same moment."""
    try:
        return (datetime.fromisoformat(window) + timedelta(hours=HELD_FRESH_H - UNCHANGED_CHECK_H)).isoformat(
            timespec="seconds")
    except ValueError:
        return window


def is_html(raw: str | None) -> bool:
    return bool(raw) and "<" in raw[:5000] and bool(re.search(r"<(?:html|body|div|p|span|head|meta)\b", raw[:20000], re.I))


def page_of(raw: str) -> dict:
    """The forms the matcher reads, from raw HTML or a saved visible text."""
    from . import refresh, tiers, verify, watch
    if is_html(raw):
        text = verify.page_text(raw)
        blocks = watch.normalise(raw)
        vblocks = refresh.verdict_blocks(raw)
        ld = tiers.ld_contact(raw)
    else:
        text = verify._fold(raw or "")
        blocks = [b for b in (x.strip() for x in (raw or "").split("\n")) if b]
        vblocks = blocks
        ld = ""
    return {"raw": raw, "text": text, "tight": verify._tight(text), "norm": "\n".join(blocks), "blocks": blocks,
            "vblocks": vblocks, "pblocks": refresh.page_blocks(raw), "tier_text": text[:300_000] + (tiers.LD_MARK + ld if ld else "")}


SIBLING_HOW = ("quote", "normalised", "canonical")   # the matches a sibling page may confirm with
_LEAD_DATE = re.compile(r"^\s*(?:(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,?\s+)?" + _MON_RX +
                        r"\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d\d)?[\s,|-]*"
                        r"(?:\d{1,2}(?::\d\d)?\s?(?:am|pm)(?:\s?[-–]\s?\d{1,2}(?::\d\d)?\s?(?:am|pm))?[\s,|-]*)?", re.I)


def quote_core(q: str | None) -> str | None:
    """A dated calendar entry's quote without its leading date and time ("nov 19 6:00 pm $4 thirsty thursdays" ->
    "$4 thirsty thursdays"): the same weekly entry is listed under another date on the page today. None when the
    quote does not start with a date, or too little is left."""
    m = _LEAD_DATE.match(q or "")
    if not m or not m.group(0).strip():
        return None
    rest = (q or "")[m.end():].strip()
    return rest if len(rest) >= 12 else None


_PLURAL = re.compile(r"\b([a-z]{3,}[^s\W])s\b")


def loose(s: str | None) -> str:
    """(2026-11-27) refresh.canon's one spelling (times "4 pm" / "4:00pm" -> "4pm", "til" / "till" -> "until", day
    names, "&", dashes) plus plurals folded ("tacos" -> "taco", "drinks" -> "drink"; never "glass"): the trivial
    wording differences between two pages of one venue. Prices are never rewritten. Pure."""
    from . import refresh
    return _PLURAL.sub(r"\1", refresh.canon(s or ""))


def _loose_page(page: dict) -> dict:
    if "_loose" not in page:
        from . import verify
        text = loose(page["text"])
        page["_loose"] = {"raw": text, "text": text, "tight": verify._tight(text),
                          "norm": "\n".join(loose(b) for b in page["blocks"]),
                          "pblocks": [loose(b) for b in page["pblocks"]]}
    return page["_loose"]


def find_on(deal: dict, quotes: list[str], page: dict, own: bool = False) -> tuple[str, str] | None:
    """(how, quote) when the matcher (refresh.judge_deal, the same rule as on the cited page: prices together with
    the words, not inside a past dated listing; without the cited page's v2 spans) finds the deal's own words on
    this page under one of its quotes (or a dated entry's quote without its date, quote_core); None otherwise. A
    quote-level match (SIBLING_HOW) counts on any candidate page. On a page of the venue's own record (own=True,
    2026-11-27) also: the quote after loose() on both sides ('loose'). (A third way, a priced facts match on the
    venue's own page, ATLAS_SIBLINGS_OWN_FACTS, measured 4 right of 8 and was removed on 2026-12-08: tag
    parked/siblings-own-facts.)"""
    from . import refresh, tiers
    if len(page["text"]) < tiers.THIN_PAGE:
        return None
    qs = []
    for x in quotes:
        if x:
            qs.append(x)
            c = quote_core(x)
            if c:
                qs.append(c)
    for q in dict.fromkeys(qs):
        ok, how, _why = refresh.judge_deal(deal, q, page["raw"], page["text"], page["tight"], page["norm"],
                                           page["pblocks"], None)
        if ok and how in SIBLING_HOW:
            return how, q
    if not own:
        return None
    lp = _loose_page(page)
    for q in dict.fromkeys(qs):
        ok, how, _why = refresh.judge_deal(deal, loose(q), lp["raw"], lp["text"], lp["tight"], lp["norm"],
                                           lp["pblocks"], None)
        if ok and how in SIBLING_HOW:
            return "loose", q
    return None


# ---- (2026-11-25, op63-read) citation hygiene: pages a row must never be re-pointed to
# a URL with an unrendered template placeholder ("tenzannewyork.net/{{offerFinance.learnMoreCta.href}}", a link the
# site's script never filled in): not a page of the venue's at all
_TEMPLATE_URL = re.compile(r"\{\{|\}\}|%7b%7b|%7d%7d|\$\{|%24%7b|<%|%3c%25|\[\[|%5b%5b", re.I)
# a page whose text is not about the venue any more: spam vocabulary of a hijacked site (Tenzan's /menu served
# Indonesian slot-gambling text), with next to no food / drink words and not the venue's name
_SPAM = re.compile(r"\b(?:slot|slots|gacor|togel|judi|casino|poker|baccarat|roulette|jackpot|maxwin|betting|sportsbook|"
                   r"bandar|deposit|viagra|cialis|porn|xxx|escort|payday loans?|crypto(?:currency)?|bitcoin|forex|"
                   r"replica watches)\b", re.I)
_FOOD = re.compile(r"\b(?:menu|food|drinks?|happy hour|dinner|lunch|brunch|breakfast|beer|wine|cocktails?|pizza|tacos?|"
                   r"burgers?|sushi|appetizers?|entrees?|dessert|restaurant|bar|kitchen|chef|reservations?|order online|"
                   r"specials?|cafe|coffee|grill|bistro|pub|tavern|eatery|cuisine)\b", re.I)


def template_url(u: str | None) -> bool:
    """A URL carrying an unrendered template placeholder. Pure."""
    return bool(_TEMPLATE_URL.search(str(u or "")))


def unrelated_page(text: str | None, venue_name: str | None) -> str | None:
    """Why a page's text no longer relates to the venue (a hijacked site), or None. Deliberately conservative: at least
    five spam words, more spam words than food / drink words, and none of the venue's name words (4+ letters) on the
    page. Only ever flags (no retirement rests on it). Pure."""
    t = (text or "")[:200_000]
    if len(t) < 300:
        return None
    spam = len(_SPAM.findall(t))
    if spam < 5:
        return None
    food = len(_FOOD.findall(t))
    if food >= spam:
        return None
    from . import verify
    words = [w for w in re.findall(r"[a-z]{4,}", verify._fold(venue_name or "")) if w not in
             {"restaurant", "grill", "kitchen", "cafe", "pizza", "pizzeria", "tavern", "lounge", "bistro", "house", "japanese",
              "italian", "mexican", "chinese", "indian", "thai", "sushi", "cocktail", "the"}]
    if any(re.search(rf"\b{re.escape(w)}\b", t) for w in words):
        return None
    return f"unrelated page: {spam} spam words, {food} food / drink words, venue name absent"


def other_branch(con, venue_id: str | None, url: str, text: str | None) -> bool:
    """(rule v8 for re-points) The page names this business's branches and none where the venue is (tiers.branch_listing
    on a venue with several places that the page's text does not place by street or phone). Reads only; fails open."""
    from . import tiers
    if not venue_id or not text:
        return False
    try:
        v = con.execute("SELECT * FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
        if not v:
            return False
        v = dict(v)
        multi = tiers.multi_branch(con, v)
        ident = tiers.load_identity(con, venue_id, tiers.site_key(url)) or {}
        if not multi and ident.get("identity") != "multi_location":
            return False
        bl = tiers.branch_listing(text, url, v, tiers.branch_ctx(con, v))
        return bool(bl.get("fires"))
    except Exception:  # noqa: BLE001 - a refinement
        return False


def unusable(con, deal: dict, url: str, page: dict, today: date) -> str | None:
    """Why a sibling page may not keep (or receive) a row, or None: a template placeholder URL, a page whose every dated
    head is past (an abandoned events calendar; its URL carries no date for past_dated_url), a page unrelated to the
    venue, or another branch's page. Reads only."""
    from . import dated
    if template_url(url):
        return "template_url"
    text = page.get("text") or ""
    when = dated.page_only_past(text, today)
    if when:
        return f"only_past_dates:{when}"
    vn = None
    if deal.get("venue_id") and con is not None:
        r = con.execute("SELECT name FROM venues WHERE venue_id=?", (deal["venue_id"],)).fetchone()
        vn = r[0] if r else None
    if unrelated_page(text, vn or deal.get("venue_name")):
        return "unrelated_page"
    if con is not None and other_branch(con, deal.get("venue_id"), url, text):
        return "other_branch"
    return None


def quote_from(deal: dict, how: str, quote: str, page: dict) -> str:
    """The evidence quote for the page the deal was found on: its saved quote when that is on the page as written
    (a quote / normalised / canonical match), else the page's own words where the deal's words sit most (that block
    and the next, at most QUOTE_MAX characters)."""
    from . import verify
    if how in ("quote", "normalised", "canonical", "standing"):
        return quote[:QUOTE_MAX]
    # a loose / facts / items match: the stored quote is not on the page as written, so the page's own words
    words = set(verify._words(deal)) | {w for w in re.findall(r"[a-z]{4,}", verify._fold(quote or ""))
                                        if w not in verify._WORD_STOP}
    bs = page["vblocks"] or page["blocks"]
    best, score = None, 0
    for i, b in enumerate(bs):
        s = sum(w in b for w in words) + (1 if re.search(r"[$£€]\s?\d", b) else 0)
        if s > score:
            best, score = i, s
    if best is None:
        return quote[:QUOTE_MAX]
    return " ".join(bs[best: best + 2])[:QUOTE_MAX]
