"""Change detection for the pages Atlas already reads (docs/SEEDED-COVERAGE.md "Freshness").

Re-reading and re-extracting every page every day costs an LLM call per page. Most pages do not change from one day
to the next, so this job asks each page cheaply whether it changed and only a real change reaches the extraction:

1. a conditional GET through the production fetch function (`verify._get`: honest User-Agent, robots.txt on every
   hop, public addresses only), with the page's last ETag / Last-Modified as If-None-Match / If-Modified-Since.
   A 304 is "unchanged" without a body;
2. otherwise the page's main text is normalised (`normalise`: scripts, navigation, footer, forms and
   rotating junk such as copyright years, timestamps and tokens removed; one block per line) and hashed per block;
   the same page hash is "unchanged";
3. a changed page records which blocks are new (`changed_blocks`). Only new blocks that state an offer
   (`discover.deal_signal`) or touch a stored row's quote go to extraction; the rest of the page is never sent.

State lives in the `page_watch` table (store.SCHEMA). Pacing: one request at a time per host, `GAP_S` apart (or the
host's robots.txt Crawl-delay when longer), and a host that refuses (401/403/451) is not asked again in the
run (a 429, or a 503 with Retry-After, is a throttle: the host rests for the time asked, the page stays due); a brand page in its rest period (meta `brandblock:`) is never fetched. Nothing here touches fetch internals:
the conditional headers and the response validators travel through httpx event hooks on the client handed to
`verify._get`.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import json
import math
import os
from ..switches import switch as _switch
import re
import time
from datetime import datetime, timedelta, timezone


from . import store, verify

HOST_PARALLEL = 12          # requests in flight at once (one host's pages are spaced by livefetch.turn)
# (2026-12-11, docs/DECISIONS.md "robots.txt spaced like pages") every request start to one /24, robots.txt included,
# at least NET_GAP_S apart while watch.fetch runs (livefetch.NET_PACE_S, as the rescreen and a parallel onboarding
# set it). Before, robots.txt took a network slot but no spacing, so a slice's first look at many sites of one /24
# sent their robots.txt in a burst: every throttle of the 12-10 tolerance ramp (9, both Squarespace /24s) was a
# robots.txt 429. False: robots.txt unspaced, as before
SPACE_ROBOTS = True
# ... and with every start spaced, a page can wait behind its network's robots.txt and redirect hops: our own queue
# (the 12-11 re-ramp at 24 in flight: 20-35% of Squarespace pages ran out of a 20 s budget in it, nothing sent). The
# default page budget is this long while SPACE_ROBOTS is on, so the wait is ours and the page is still read
SPACED_BUDGET_S = 60.0
NET_GAP_S = 0.5             # between two requests to one shared network (/24): Squarespace serves ~20% of local
                            # sites from one /24 and answers 429 to bursts across sites (2026-11-19 measurement)
PAGE_BUDGET_S = 20.0        # per page, robots.txt included
MIN_CHARS = 200             # less main text than this: a script-rendered shell, hash is blind ("thin")
# (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") 429 is no longer a refusal here: it is a throttle
# (livefetch.throttle), reported as {"throttled": True, "skipped": True} and asked again on a later run
REFUSED = (401, 403, 406, 451)
REFUSED_REST_H = 72         # a host (or shared-platform path) that refused this job is not asked again for this long
# a page that changes this often needs no faster check; one that never changes is checked at most this rarely
MIN_INTERVAL_H, MAX_INTERVAL_H = 12, 24 * 7
FULL_EVERY = 7              # every 7th check is unconditional: a server that answers 304 (or keeps one ETag) while
                            # its page changes is caught within a week
NORM_V = 2                  # normaliser version stored with the hash; a new version re-baselines, never extracts
# (2026-11-27, "Pacing limits removed") was 50 min (the chain watch's wall): a pass reads every due page. Per-host
# pacing, robots.txt and the refusal ladder are unchanged. LOCK_STALE_S: a lock older than this is a crashed pass
MAX_RUN_S = float("inf")
LOCK_STALE_S = 6 * 3600.0
SCREENED_NONE_H = 30 * 24   # (local screen, atlas/screen.py) a site read once that posts nothing is not read for 30 days

# ------------------------------------------------------------------------------------------- normalised main text
# <header>, <aside> and <button> stay: promo banners and "happy hour 5-close" cards live there (2026-11-19: on 60
# stored evidence pages, dropping them lost 2 more of 106 stored deal quotes; trafilatura lost 34, 42 with favor_precision)
# (review of PR #37) <form> is NOT dropped whole: ASP.NET sites wrap the whole body in one form (news.dairyqueen.com:
# the form spans bytes 8,361-42,659 of 44,514), which made the page "thin" forever. Its controls carry no text.
_DROP_ELEMS = re.compile(r"<(script|style|noscript|svg|template|iframe|nav|footer|select|textarea|head)\b[^>]*>.*?</\1\s*>",
                         re.S | re.I)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_BLOCK_END = re.compile(r"</?(?:p|div|li|ul|ol|tr|td|th|h[1-6]|br|section|article|table|dd|dt|blockquote|pre|"
                        r"main)\b(?:[^<>\"']|\"[^\"<]*\"|'[^'<]*')*>", re.I)   # quoted values may hold '>' 
_ALT = re.compile(r"<img\b[^<>]*?\balt=(?:\"([^\"<]*)\"|'([^'<]*)')[^<>]*>", re.I)
_TAG = re.compile(r"<[^>]{0,4000}>")
# rotating junk inside visible text: never a deal term
_JUNK = [
    re.compile(r"(?:©|\(c\)|copyright)\s*(?:\d{4}\s*[-–]\s*)?\d{4}.*$", re.I),     # copyright line tail
    re.compile(r"\ball rights reserved\b.*$", re.I),
    re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b"),                                        # clock with seconds (render time)
    re.compile(r"\b1[6-9]\d{8}(?:\d{3})?\b"),                                       # epoch seconds / milliseconds
    re.compile(r"\b\d+\s+(?:seconds?|minutes?|mins?|hours?|days?|weeks?)\s+ago\b", re.I),
    re.compile(r"\b[A-Za-z0-9_\-]{28,}\b"),                                         # tokens, hashes, nonces
    re.compile(r"\b(?:loading|please wait)\.{0,3}", re.I),
    re.compile(r"\[email(?:&#160;|\s)protected\]", re.I),
    # "last updated nov 19, 2026 at 3:04 pm" / "updated 11/19/2026": a render or edit stamp, not a deal term
    re.compile(r"\b(?:last\s+)?(?:updated|modified|generated|as of)(?:\s+on)?:?\s+(?:[a-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|"
               r"\d{1,2}/\d{1,2}/\d{2,4})(?:,?\s+(?:at\s+)?\d{1,2}:\d{2}\s*(?:[ap]\.?m\.?)?)?", re.I),
]
_LINE_JUNK = re.compile(r"^(?:skip to (?:main )?content|menu|close|search|cart|sign in|log in|toggle navigation|"
                        r"accept(?: all)?(?: cookies)?|we use cookies.*|this (?:web)?site uses cookies.*)$", re.I)


_CODE_CH = re.compile(r"[{}\[\]\\;=<>\"]")


def _code_like(s: str) -> bool:
    """A line of script or data that leaked into the text (an unclosed tag, inline JSON): never offer words."""
    return (len(_CODE_CH.findall(s)) > max(4, 0.06 * len(s)) or '":' in s or "function(" in s or "=>" in s
            or bool(re.match(r"<[a-z/!]", s)))


SHORT_DUPE = 24     # normalise(verdict=True): repeated blocks shorter than this are all kept
_PRICE_ONLY = re.compile(r"^\$\d$")
# (2026-11-26, op69) normalise(verdict=True) also keeps a repeated block that follows another line than each earlier
# copy did: the same offer listed under another day ("saturday football / bucket of sun cruiser for $34.00" after
# Thursday's bucket; Condado's "wednesday / pair a $4 house marg ..." after Monday's identical text). Kept once, the
# verdict saw the later day heading with nothing under it and called both offers "changed", and refresh.together
# found no day beside the quote (3 of the 5 wrong retirements that morning). A mobile / desktop copy of a whole menu
# repeats each block after the same line as before, so it is still kept once (only its first block comes back).
# Change detection (verdict=False: page and block hashes) is untouched. ATLAS_VERDICT_REPEATS=0 turns it off.
VERDICT_REPEATS = _switch("ATLAS_VERDICT_REPEATS")


def normalise(raw: str, verdict: bool = False, every_copy: bool = False) -> list[str]:
    """The page's main text as blocks (one per line), lower-cased and folded, rotating junk removed, duplicate
    blocks kept once (mobile and desktop copies of one menu), order kept. Prices, days and times are kept: they are
    what a deal is. verdict=True (the retirement verdict's text, refresh.verdict_blocks) keeps every price (review of
    #54): a repeated block shorter than SHORT_DUPE characters each time it appears (Maya's "$10.16" beside each lunch
    special, kept once, left the list with no prices and the verdict called it "changed"), and a one-digit price on
    its own line ("$5" under "tecate can", dropped as too short, made Toro Loco's happy hour read "changed").
    every_copy=True (with verdict; refresh.together's second look only) keeps every repeated block: a page with two
    versions of one happy hour under the same heading and day line (bar Ella, 2026-12-15) lost the second copy's day
    line, so its prices stood with no day beside them."""
    t = _COMMENT.sub(" ", raw or "")
    t = verify._SCRIPT.sub("\n", t)
    t = _DROP_ELEMS.sub("\n", t)
    t = _ALT.sub(lambda m: f"\n{m.group(1) or m.group(2) or ''}\n", t)
    t = _BLOCK_END.sub("\n", t)
    t = _html.unescape(_TAG.sub(" ", verify._TAG_Q.sub(" ", t)))
    out, seen = [], set()
    after: set[tuple[str, str]] = set()     # (line before, block) pairs seen (VERDICT_REPEATS)
    prev = ""
    for line in t.split("\n"):
        if not line or line.isspace():      # (2026-12-21) nine lines in ten: dropped below anyway, after ten regexes
            continue
        s = verify._fold(line)
        for rx in _JUNK:
            s = rx.sub(" ", s)
        s = re.sub(r"\s+", " ", s).strip(" |·•-")
        if (len(s) < 3 and not (verdict and _PRICE_ONLY.match(s))) or _LINE_JUNK.match(s) or _code_like(s):
            continue
        last, prev = prev, s
        if s in seen and not (verdict and every_copy) and not (verdict and len(s) < SHORT_DUPE) and \
                not (verdict and VERDICT_REPEATS and (last, s) not in after):
            continue
        after.add((last, s))
        seen.add(s)
        out.append(s)
    return out


def block_hash(block: str) -> str:
    return hashlib.blake2b(block.encode("utf-8"), digest_size=6).hexdigest()


def page_hash(blocks: list[str]) -> str:
    """Hash of the SET of blocks: a carousel or a "featured" list that only reorders its cards is not a change."""
    return hashlib.blake2b("\n".join(sorted(set(blocks))).encode("utf-8"), digest_size=10).hexdigest()


def changed_blocks(old_hashes: list[str] | set[str] | None, blocks: list[str]) -> tuple[list[str], int]:
    """(new blocks, number of old blocks gone). With no previous state every block is new."""
    old = set(old_hashes or ())
    new = [b for b in blocks if block_hash(b) not in old]
    gone = len(old - {block_hash(b) for b in blocks})
    return new, gone


def relevant_text(new_blocks: list[str], all_blocks: list[str], quotes: list[str]) -> str | None:
    """What of a changed page goes to extraction: the new blocks that state an offer (with one block of context on
    each side) or that hold a stored row's quote; None when the change states no offer (a new photo caption, a
    reworded About section): no LLM call."""
    from . import discover
    if not new_blocks:
        return None
    idx = {b: i for i, b in enumerate(all_blocks)}
    qs = [verify._fold(q)[:60] for q in quotes or [] if q and len(q) >= 12]
    keep: set[int] = set()
    for b in new_blocks:
        i = idx.get(b)
        if i is None:
            continue
        window = " ".join(all_blocks[max(0, i - 1): i + 2])
        if discover.deal_signal(window) or any(q in window for q in qs):
            keep.update(range(max(0, i - 1), min(len(all_blocks), i + 2)))
    if not keep:
        return None
    return "\n".join(all_blocks[i] for i in sorted(keep))[: discover.SNIPPET_CHARS]


# --------------------------------------------------------------------------------------------- conditional fetch
def wait_cause(url: str, p) -> str:
    """Why a page we never sent waited past its budget (verify._P.own_wait): 'net_rest' (its shared network rests
    after the platform's 429s: livefetch.net_resting, NET_REST_S), 'paced' (the host's own turn, Crawl-delay),
    'robots_queue' / 'slot_queue' (the queue for its network's NET_CONCURRENCY slots, at robots.txt or the page)."""
    from .. import livefetch as lf
    hit = lf._NET_OF.get(lf.host_of(url))
    if hit and lf.net_resting(hit[1]):
        return "net_rest"
    err = str(getattr(p, "error", "") or "")
    if err.startswith("paced"):
        return "paced"
    return "robots_queue" if lf.NET_BUSY_WHY in err else "slot_queue"


def fetch(items: list[dict], gap_s: float | None = None, host_parallel: int = HOST_PARALLEL,
          page_budget_s: float = PAGE_BUDGET_S, skip=None, net_cap: int | None = None,
          net_count: dict | None = None, net_caps: dict | None = None) -> dict[str, dict]:
    """Conditional GETs for [{url, etag, last_modified}] -> {url: {status, text, etag, last_modified, bytes, error,
    final_url, wall_s, refused, skipped}}. Every request is one `verify._get` (PR #35: honest User-Agent, robots.txt
    per hop, the host's pace GAP_S / Crawl-delay, the shared network's slot, and a refusal rests the host, or on a
    shared platform the path, so the host's other pages are answered from the rest without a request). On top, page
    requests to one shared network (/24) start NET_GAP_S apart (Squarespace answers 429 to bursts). skip(url) ->
    reason or None: never fetched (persistent rest periods, `rest_skip`). gap_s (optional) only ever SLOWS one host
    further than livefetch's pace (the Wayback CDX server answered 429 at 1 request/s); the default is livefetch's
    pace alone (review of PR #37: no second pacing path). net_cap (refresh, 2026-11-20): at most this many page
    requests to one shared network (/24) per run, counted in net_count (pass the same dict to every slice of a run);
    pages past it are not sent ({"skipped": True, "capped": True}) and stay due for the next run. net_caps
    (2026-12-10, docs/DECISIONS.md "Limits lifted for recall"): {network: cap} for the networks the tolerance ramp
    sized apart (refresh.NET_CAPS, rescreen.NET_CAPS); every other network gets net_cap."""
    from .. import livefetch as lf

    cond = {it["url"]: it for it in items}
    for it in items:            # (review of PR #46) as httpx spells it: "http://Www.x.com/" goes out as "http://www.x.com/"
        try:
            cond.setdefault(str(lf.httpx.URL(it["url"])), it)
        except Exception:  # noqa: BLE001
            pass
    seen_hdr: dict[str, dict] = {}

    async def on_request(request):
        it = cond.get(str(request.url))
        if it:
            if it.get("etag"):
                request.headers["If-None-Match"] = it["etag"]
            if it.get("last_modified"):
                request.headers["If-Modified-Since"] = it["last_modified"]

    async def on_response(response):
        h = response.headers
        seen_hdr[str(response.request.url)] = {"etag": h.get("etag"), "last_modified": h.get("last-modified"),
                                               "length": h.get("content-length"), "status": response.status_code}

    out: dict[str, dict] = {}
    net_next: dict = {}
    net_lock = asyncio.Lock()

    counts = net_count if net_count is not None else {}

    async def net_wait(u):
        keys = [(await lf._net_key(lf.host_of(u)), NET_GAP_S)]
        if net_cap and keys[0][0] is not None:
            cap = (net_caps or {}).get(keys[0][0], net_cap)
            async with net_lock:
                if counts.get(keys[0][0], 0) >= cap:
                    return False
                counts[keys[0][0]] = counts.get(keys[0][0], 0) + 1
        if gap_s:
            keys.append(("host:" + lf.site_of(u), gap_s))
        for key, gap in keys:
            if key is None:
                continue
            async with net_lock:
                now = time.monotonic()
                at = max(now, net_next.get(key, 0.0))
                net_next[key] = at + gap
            if at > now:
                await asyncio.sleep(at - now)
        return True

    async def one(client, sem, u):
        why = skip(u) if skip else None
        if why:
            out[u] = {"status": 0, "error": why, "skipped": True}
            return
        async with sem:
            r = lf.resting(u)
            if r:                        # another page of this host (or path) refused us in this run: never sent
                out[u] = {"status": 0, "error": f"host resting ({r[0]})", "skipped": True,
                          "throttled": lf.throttle_error(r[1])}
                return
            if not await net_wait(u):     # this run's cap for the page's shared network is used up: stays due
                out[u] = {"status": 0, "error": "shared network capped for this run", "skipped": True, "capped": True}
                return
            t0 = time.monotonic()
            it = cond.get(u) or {}
            p = await verify._get(client, lf, u, time.monotonic() + (it.get("budget_s") or page_budget_s), cache=False,
                                  robots_timeout_s=12.0, req_timeout_s=it.get("req_timeout_s"))
        fu = getattr(p, "final_url", u) or u
        hdr = seen_hdr.get(fu) or seen_hdr.get(u) or {}
        if "(host resting)" in (p.error or "") and not hdr:
            out[u] = {"status": 0, "error": p.error, "skipped": True}      # (refused while it waited for its turn)
            return
        st = p.status or hdr.get("status") or 0
        if getattr(p, "throttled", False) or st == 429:
            # (2026-12-06) a throttle (429, 503 with Retry-After, or a rest one set): not the page's answer and not a
            # refusal; nothing is judged, the page stays due (judge: 'skipped')
            out[u] = {"status": st, "error": p.error or f"{lf.THROTTLE_WHY}: HTTP {st}", "skipped": True,
                      "throttled": True, "refused": False, "final_url": fu,
                      "wall_s": round(time.monotonic() - t0, 2)}
            return
        out[u] = {"status": st, "text": p.text if st == 200 else "", "error": p.error if st not in (200, 304) else None,
                  "etag": hdr.get("etag"), "last_modified": hdr.get("last_modified"),
                  "bytes": len((p.text or "").encode("utf-8", "ignore")), "final_url": fu,
                  "wall_s": round(time.monotonic() - t0, 2), "refused": st in REFUSED, "cut": bool(getattr(p, "cut", False)),
                  # (2026-12-06) nothing was sent: our own queue for its shared network or its pace turn ran past
                  # the page budget (verify._P.own_wait). Not the site's answer, and not a sign our network is out
                  "own_wait": not st and bool(getattr(p, "own_wait", False)),
                  # (2026-12-07, fixes4) why our own wait ran out: the network resting after the platform's 429s
                  # (livefetch.net_resting), the host's turn (Crawl-delay), or the queue for its network's slots
                  "wait_cause": wait_cause(u, p) if not st and getattr(p, "own_wait", False) else None,
                  "ctype": getattr(p, "content_type", "") or ""}

    async def go():
        sem = asyncio.Semaphore(host_parallel)
        async with lf.client(headers={"User-Agent": lf.UA, "Accept": "text/html,*/*;q=0.5",
                                      "Accept-Language": "en-US,en;q=0.8"}, cookies=None,
                             event_hooks={"request": [on_request], "response": [on_response]}) as client:
            await asyncio.gather(*(one(client, sem, it["url"]) for it in items))

    if items:
        pace0 = lf.NET_PACE_S
        if SPACE_ROBOTS:
            lf.NET_PACE_S = max(pace0, NET_GAP_S)
            if page_budget_s == PAGE_BUDGET_S:
                page_budget_s = SPACED_BUDGET_S
        try:
            lf.run(go())
        finally:
            lf.NET_PACE_S = pace0
    return out


def rest_skip(con):
    """skip(url) for fetch: a page or host in a persistent rest period is never asked. Rests come from the brand job's
    `brandblock:<url>` rows (discover.brand_page_resting) and from this job's own refusals (page_watch outcome
    'refused' within REFUSED_REST_H). Decision (c), 2026-11-19: a refusal rests the HOST that refused (www. folded),
    not the registrable domain (about.starbucks.com refusing does not rest www.starbucks.com); on a shared platform
    (livefetch.SHARED_HOSTS) only the refused path rests, as livefetch.rest does in memory."""
    from .. import livefetch as lf
    from . import discover
    try:
        ladder_sync(con)            # (2026-11-23) the refusal ladder: backfilled once per DB, file and DB copy merged
    except Exception:  # noqa: BLE001 - a locked DB must not stop a job; the file's ladder still holds
        pass
    resting: dict[str, str] = {}
    for (k,) in con.execute("SELECT k FROM meta WHERE k LIKE 'brandblock:%'"):
        u = k[len("brandblock:"):]
        until = discover.brand_page_resting(con, u)
        if until:
            h, path = lf._rest_keys(u)
            resting[path or h] = until
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=REFUSED_REST_H)).isoformat(timespec="seconds")
    # (review of PR #39) the local screen's refusals too (outcome 'screened_none', error 'refused')
    for r in con.execute("SELECT url, checked_at FROM page_watch WHERE (outcome='refused' OR (outcome='screened_none' "
                         "AND error='refused')) AND checked_at >= ?", (cutoff,)):
        h, path = lf._rest_keys(r["url"])
        until = (datetime.fromisoformat(r["checked_at"]) + timedelta(hours=REFUSED_REST_H)).strftime("%Y-%m-%d")
        resting.setdefault(path or h, until)
    # (2026-11-23 "Site identity pages") and the identity reads' refusals (table site_page)
    from . import site_pages
    for u, at in con.execute("SELECT url, checked_at FROM site_page WHERE status='refused' AND checked_at >= ?", (cutoff,)):
        h, path = lf._rest_keys(u)
        resting.setdefault(path or h, (datetime.fromisoformat(at) + timedelta(hours=site_pages.REST_H)).strftime("%Y-%m-%d"))
    # (local precision, 2026-11-20) and the sweep's refused sites: code 'x' in meta sweep:<cell>, 7 days from the day
    # recorded (the PR #39 review's fetcher added these by hand; the stored-row repair reads thousands of pages)
    today = int(datetime.now(timezone.utc).timestamp() // 86400)
    sites: set[str] = set()
    for _k, v in store.meta_prefix(con, "sweep:"):
        try:
            st = json.loads(v).get("v") or {}
        except (ValueError, AttributeError):
            continue
        sites.update(vid for vid, s in st.items() if s and len(s) > 1 and s[1] == "x" and today - int(s[0]) < 7)
    for i in range(0, len(sites), 500):
        chunk = list(sites)[i:i + 500]
        for (w,) in con.execute(f"SELECT website FROM venues WHERE venue_id IN ({','.join('?' * len(chunk))}) AND "
                                "website != ''", chunk):
            h, path = lf._rest_keys(w if w.startswith("http") else "https://" + w)
            resting.setdefault(path or h, "the sweep's refusal (7 days)")

    def skip(url):
        dna = lf.do_not_ask(url)
        if dna:
            return f"do not ask: refused {dna.get('n') or 3} times (jobs hosts --clear {dna['key']})"
        h, path = lf._rest_keys(url)
        until = discover.brand_page_resting(con, url) or (resting.get(path) if path else None) or resting.get(h)
        if not until:
            r = lf.resting(url)         # the ladder's rest (this process's or the shared file's)
            if r:
                return f"resting: {r[1]}"
        return f"resting until {until}" if until else None
    return skip


# ---- (2026-11-23, op55) the refusal ladder's DB side (livefetch LADDER_S: 72 h, 30 days, do not ask). The ladder
# itself lives in the machine's shared rest file, which every fetch reads; the DB keeps a copy (meta `ladder:<key>`)
# so a lost or quarantined file, or a new machine, does not forget a host that said no, and the first sync on a DB
# backfills the ladder from the refusals it recorded before the ladder existed.
LADDER_META = "ladder:"
BACKFILL_MAX_LEVEL = 2      # history alone never marks a host "do not ask": the third refusal must be seen


def backfill_states(con) -> dict[str, dict]:
    """Ladder states implied by the refusals this DB recorded before the ladder (2026-11-23):
      page_watch outcome 'refused'     the refresh / watch: interval_h 72 is one refusal, more is two (watch's
                                       next_interval_h doubles it per refusal: 72, 144, 168 capped)
      page_watch screened_none/refused the local screen: one
      site_page status 'refused'       the identity reads: one
      meta brandblock:<url>            a brand page's refusals (n), keyed by the page
    Several pages of one host refused in one run are one refusal; the host takes its pages' highest count and latest
    time. Capped at BACKFILL_MAX_LEVEL. Pure read."""
    from .. import livefetch as lf
    from . import discover

    def ep(iso):
        try:
            return datetime.fromisoformat(iso).timestamp()
        except (TypeError, ValueError):
            return None
    found: dict[str, dict] = {}

    def add(key, level, at, status, why, kind="refusal"):
        if not key or at is None:
            return
        level = min(BACKFILL_MAX_LEVEL, max(1, int(level)))
        s = found.get(key)
        if s and (s["level"], s["at"]) >= (level, at):
            return
        step = lf.LADDER_S[level - 1]
        found[key] = {"level": level, "at": round(at, 1), "until": round(at + step, 1), "status": int(status or 403),
                      "why": why, "n": level, "first": round(at, 1), "kind": kind, "cleared": None,
                      "by": "backfill from the DB's refusal history"}
    for r in con.execute("SELECT url, checked_at, interval_h, status, error FROM page_watch WHERE outcome='refused'"):
        h, path = lf._rest_keys(r["url"])
        add(path or h, 1 if float(r["interval_h"] or 0) <= REFUSED_REST_H else 2, ep(r["checked_at"]), r["status"],
            f"{r['error'] or 'refused'} (refresh, backfilled)")
    for r in con.execute("SELECT url, checked_at, status FROM page_watch WHERE outcome='screened_none' AND error='refused'"):
        h, path = lf._rest_keys(r["url"])
        add(path or h, 1, ep(r["checked_at"]), r["status"], "refused (local screen, backfilled)")
    for u, at in con.execute("SELECT url, checked_at FROM site_page WHERE status='refused'"):
        h, path = lf._rest_keys(u)
        add(path or h, 1, ep(at), 403, "refused (identity read, backfilled)")
    for k, _v in store.meta_prefix(con, "brandblock:"):
        u = k[len("brandblock:"):]
        st = discover._block_state(con, u) or {}
        # (review of #57) a brand page's refusal is an HTTP 401 / 403 / 429 / 451 (discover._refused), which
        # livefetch.rest keys on the HOST (a shared platform's path for its 401 / 403 / 451): the backfill keys it the
        # same way, so a chain whose site refused us on its deals page climbs the host's ladder and is not asked again
        # on its other pages because its history was filed under the page (as it was before this review)
        h, path = lf._rest_keys(u)
        status = int(st.get("status") or 403)
        add((path if path and status != 429 else None) or h, int(st.get("n") or 1), ep(st.get("at")), status,
            "brand page refused (backfilled)")
    return found


def ladder_sync(con, write: bool = True) -> dict:
    """Bring the shared file's ladder and this DB's copy together, newest state of each key winning; on a DB's first
    sync, backfill from its refusal history first (meta `ladder:backfilled`). write=False (dry runs): the file is
    updated, the DB is not. Returns counts."""
    from .. import livefetch as lf
    out = {"backfilled": 0, "to_db": 0, "to_file": 0}
    db = {k[len(LADDER_META):]: json.loads(v) for k, v in store.meta_prefix(con, LADDER_META)
          if k != LADDER_META + "backfilled" and v and v.startswith("{")}
    if write and not con.execute("SELECT 1 FROM meta WHERE k=?", (LADDER_META + "backfilled",)).fetchone():
        put = {}
        for k, s in backfill_states(con).items():
            cur = lf.ladder_get(k) or db.get(k)
            if cur and lf._stamp(cur) >= s["at"]:
                continue
            if cur:
                s = {**s, "level": max(int(cur.get("level") or 0), s["level"]), "n": max(int(cur.get("n") or 0), s["n"])}
                step = lf.LADDER_S[s["level"] - 1]
                s["until"] = lf.FOREVER if step is None else round(s["at"] + step, 1)
            put[k] = db[k] = s
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (LADDER_META + k, json.dumps(s)))
        lf.ladder_put(put)
        out["backfilled"] = len(put)
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (LADDER_META + "backfilled", store.now_iso()))
    if write and not con.execute("SELECT 1 FROM meta WHERE k=?", (LADDER_META + "never",)).fetchone():
        # (2026-12-22, owner decisions) once per DB: walls on record wait (livefetch.wall_kind); a host at its second step
        # that itself, by no wall, refused a page once more, a first rest or longer after it, refused three times (the rest was lost
        # from the file, so the ladder did not count it). From then on the ladder counts. The log undoes it.
        from . import fetch_cause
        now, put, walls, log = time.time(), {}, {}, []
        groups = fetch_cause.refusals(con, held_only=True, walls=walls)
        for u, at, *cause in con.execute("SELECT p.url, p.checked_at, f.status, f.error, f.challenge, f.edge, f.body FROM page_watch p "
                                         "JOIN fetch_cause f ON f.url=p.url AND f.at=p.checked_at AND f.stage='http' WHERE p.outcome='refused'"):
            if fetch_cause._refusal(int(cause[0] or 0), cause[1] or "", *cause[2:]) != ("blocked", None):
                continue                                     # (a wall is no refusal)
            h, path = lf._rest_keys(u)
            s = lf.ladder_get(path or h) or db.get(path or h) or {}
            if s.get("level") == len(lf.LADDER_S) - 1 and s.get("kind") == "refusal" and \
                    datetime.fromisoformat(at).timestamp() > float(s["at"]) + lf.LADDER_S[0]:
                groups[path or h] = min(groups.get(path or h, "told"), "told", key=fetch_cause.GROUPS.index)
        for k, g in groups.items():
            old = lf.ladder_get(k) or db.get(k) or {}
            if g not in ("wall", "told") or float(old.get("until") or 0) >= lf.FOREVER:
                continue
            lvl = len(lf.LADDER_S) if g == "told" else int(old.get("level") or 0)
            put[k] = {"n": lvl, "first": round(now, 1), "status": 403, **old, "level": lvl, "at": round(now, 1),
                      "until": lf.FOREVER, **({"kind": "wall", "why": f"{lf.WALL_WHY} ({walls[k]})"} if g == "wall" else
                                              {"kind": "never", "why": "refused three times (on record)"})}
            log.append(json.dumps({"kind": "ladder", "key": k, "before": old or {"level": 0, "until": 0, "status": 0}, "after": put[k]}))
            out["walls" if g == "wall" else "stopped"] = out.get("walls" if g == "wall" else "stopped", 0) + 1
        if log:
            out["log"] = str(store.DB.parent / "logs" / f"ladder-marks-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl")
            os.makedirs(os.path.dirname(out["log"]), exist_ok=True)
            with open(out["log"], "w") as fh:
                fh.write("\n".join(log))
        lf.ladder_put(put)
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (LADDER_META + "never", store.now_iso()))
    have = lf.ladder_all()
    for k, s in have.items():
        if lf._stamp(s) > lf._stamp(db.get(k)) and write:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (LADDER_META + k, json.dumps(s)))
            out["to_db"] += 1
    back = {k: s for k, s in db.items() if lf._stamp(s) > lf._stamp(have.get(k))}
    lf.ladder_put(back)
    out["to_file"] = len(back)
    if write:
        con.commit()
    return out


def hosts_report(con=None, sync: bool = True) -> dict:
    """`jobs hosts`: every key on the refusal ladder, by state: do not ask, resting (until when, which step), and
    rested before (a step remembered, nothing resting now); with the active deals each key's pages carry."""
    from .. import livefetch as lf
    con = con or store.connect()
    if sync:
        ladder_sync(con)
    now = time.time()
    rows = []
    for k, s in lf.ladder_all().items():
        lvl = int(s.get("level") or 0)
        until = float(s.get("until") or 0)
        state = "waiting: wall" if s.get("kind") == "wall" and until > now else "do_not_ask" if lvl >= len(lf.LADDER_S) else "resting" if lvl and until > now else \
            "cleared" if not lvl else "rested"
        rows.append({"key": k, "state": state, "level": lvl, "n": s.get("n"), "status": s.get("status"),
                     "why": s.get("why"), "kind": s.get("kind"),
                     "last": datetime.fromtimestamp(float(s.get("at") or 0), timezone.utc).isoformat(timespec="minutes"),
                     "until": None if state != "resting" else
                     datetime.fromtimestamp(until, timezone.utc).isoformat(timespec="minutes"),
                     "cleared": s.get("cleared"), "by": s.get("by")})
    host_keys = {r["key"] for r in rows if r["state"] in ("do_not_ask", "waiting: wall", "resting")}
    deals: dict[str, int] = {}
    if host_keys:
        for u, n in con.execute("SELECT r.url, COUNT(*) FROM deal_refresh r JOIN deals d USING(deal_id) WHERE "
                                "d.status='active' AND r.url IS NOT NULL GROUP BY r.url"):
            h, path = lf._rest_keys(u)
            for k in (h, path, lf.page_key(u)):
                if k in host_keys:
                    deals[k] = deals.get(k, 0) + n
                    break
    for r in rows:
        r["active_deals"] = deals.get(r["key"], 0)
    order = {"do_not_ask": 0, "waiting: wall": 1, "resting": 2, "rested": 3, "cleared": 4}
    rows.sort(key=lambda r: (order[r["state"]], -(r["level"] or 0), r["key"]))
    counts: dict = {}
    for r in rows:
        c = counts.setdefault(r["state"], {"keys": 0, "active_deals": 0})
        c["keys"] += 1
        c["active_deals"] += r["active_deals"]
        if r["state"] == "resting":
            c.setdefault("by_level", {})
            c["by_level"][str(r["level"])] = c["by_level"].get(str(r["level"]), 0) + 1
    return {"counts": counts, "hosts": rows}


def hosts_clear(con, key: str, by: str = "jobs hosts --clear") -> dict | None:
    """A human clears a key (a host such as example.com, or a shared platform's path): its ladder starts again and
    its rest ends, in the file and in this DB's copy. Returns the old state (None: the key was not on the ladder)."""
    from .. import livefetch as lf
    key = key.strip().lower()
    if key.startswith("http"):
        key = lf.site_of(key)
    key = key.removeprefix("www.")
    old = lf.ladder_clear(key, by)
    s = lf.ladder_get(key)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (LADDER_META + key, json.dumps(s)))
    con.commit()
    return old


# ------------------------------------------------------------------------------------------------------- state
def _row(con, url: str) -> dict | None:
    r = con.execute("SELECT * FROM page_watch WHERE url=?", (url,)).fetchone()
    return dict(r) if r else None


def judge(prev: dict | None, got: dict) -> tuple[str, dict]:
    """Outcome of one check and the state to store. Outcomes: new (first look), unchanged_304, unchanged_hash,
    changed, thin (too little main text to hash: a script-rendered shell), refused, failed, skipped."""
    st = got.get("status") or 0
    now = store.now_iso()
    base = {"checked_at": now, "status": st}
    if got.get("skipped"):
        return "skipped", {**base, "error": (got.get("error") or "")[:120]}
    if got.get("refused"):
        return "refused", {**base, "error": f"HTTP {st}"}
    if st == 304 and prev and prev.get("page_hash"):
        return "unchanged_304", base
    if st != 200 or not got.get("text"):
        return "failed", {**base, "error": (got.get("error") or f"HTTP {st}")[:120]}
    blocks = normalise(got["text"])
    h = page_hash(blocks)
    state = {**base, "etag": got.get("etag"), "last_modified": got.get("last_modified"), "page_hash": h,
             "blocks": json.dumps([block_hash(b) for b in blocks]), "chars": sum(len(b) for b in blocks),
             "bytes": got.get("bytes"), "norm_v": NORM_V}
    if state["chars"] < MIN_CHARS:
        return "thin", state
    if not prev or not prev.get("page_hash"):
        return "new", state
    if int(prev.get("norm_v") or 1) != NORM_V:
        return "rebaselined", state            # the normaliser changed, not the page: new baseline, no extraction
    if h == prev["page_hash"]:
        return "unchanged_hash", state
    return "changed", state


def next_interval_h(prev: dict | None, outcome: str) -> float:
    """Per-page cadence: halve after a change, grow by half after a quiet check, within [MIN, MAX] hours."""
    if outcome == "screened_none":
        return SCREENED_NONE_H                 # (local screen) read once, posts nothing: the sweep skips it this long
    cur = float((prev or {}).get("interval_h") or 24)
    if outcome == "changed":
        cur /= 2
    elif outcome.startswith("unchanged"):
        cur *= 1.5
    elif outcome == "refused":
        cur = max(cur * 2, REFUSED_REST_H)     # asked again no sooner than the rest period, doubling per refusal
    return max(MIN_INTERVAL_H, min(MAX_INTERVAL_H, cur))


# (2026-11-26, op68) a page never read (no page_hash) whose read says it does not exist: nothing an extraction could
# read. 140 of the 158 pages "waiting for extraction" after the 11-26 refresh were such links (happy-hour / specials
# subpages enrolled from a menu page's numeric links, 404 on every read). One SQL form for the status page.
DEAD_UNREAD_SQL = ("(page_hash IS NULL AND outcome='failed' AND (status IN (404, 410) OR "
                   "COALESCE(error, '') LIKE 'InvalidURL%'))")


def dead_unread(prev: dict | None, outcome: str, state: dict) -> bool:
    return (outcome == "failed" and not (prev or {}).get("page_hash") and
            (state.get("status") in (404, 410) or str(state.get("error") or "").startswith("InvalidURL")))


def save(con, url: str, scope: str, owner: str | None, outcome: str, state: dict, prev: dict | None,
         new_blocks: int = 0, gone_blocks: int = 0, needs_extract: bool = False) -> None:
    """Write one page's check. state may carry offers_stated / offers_found (the local screen's stated-vs-stored
    counts); otherwise the stored ones are kept. A pending extraction (needs_extract) survives a read with no new body,
    except on a page never read that does not exist (dead_unread): it is not waiting for anything."""
    iv = next_interval_h(prev, outcome)
    dead = dead_unread(prev, outcome, state)
    if dead:
        # (review of #71) a link that has never answered with a page is asked half as often after each 404 / 410 (its
        # interval doubles: 20 h -> 40, 80, 160, then weekly): 154 such links were fetched every morning. A page
        # that supports a stored deal is still read each morning (refresh._page pulls its next_due back to DAILY_H)
        iv = min(MAX_INTERVAL_H, max(iv, float((prev or {}).get("interval_h") or 12) * 2))
    due = (datetime.now(timezone.utc) + timedelta(hours=iv)).isoformat(timespec="seconds")
    p = prev or {}
    keep = outcome in ("unchanged_304", "refused", "failed", "skipped")   # no new body: keep the last good state
    pend = bool(p.get("needs_extract")) and keep and not dead
    con.execute(
        "INSERT OR REPLACE INTO page_watch (url, scope, owner, etag, last_modified, page_hash, blocks, chars, bytes,"
        " status, outcome, checked_at, changed_at, checks, changes, new_blocks, gone_blocks, needs_extract,"
        " extracted_hash, extracted_at, interval_h, next_due, error, norm_v, offers_stated, offers_found, mblocks)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (url, scope, owner,
         p.get("etag") if keep else state.get("etag"), p.get("last_modified") if keep else state.get("last_modified"),
         p.get("page_hash") if keep else state.get("page_hash"), p.get("blocks") if keep else state.get("blocks"),
         p.get("chars") if keep else state.get("chars"), state.get("bytes") if not keep else p.get("bytes"),
         state.get("status"), outcome, state["checked_at"],
         state["checked_at"] if outcome == "changed" else p.get("changed_at"),
         int(p.get("checks") or 0) + 1, int(p.get("changes") or 0) + (outcome == "changed"),
         new_blocks, gone_blocks, int(bool(needs_extract) or pend),
         p.get("extracted_hash"), p.get("extracted_at"), iv, due, state.get("error"),
         p.get("norm_v") if keep else state.get("norm_v", p.get("norm_v")),
         state.get("offers_stated", p.get("offers_stated")), state.get("offers_found", p.get("offers_found")),
         p.get("mblocks") if keep or "mblocks" not in state else state.get("mblocks")))
    # (2026-12-04, atlas/fetch_cause.py) a refused / failed read records its fetch's cause beside it (record only)
    from . import fetch_cause
    fetch_cause.on_watch_save(con, url, owner, outcome, state)


def mark_extracted(con, url: str) -> None:
    con.execute("UPDATE page_watch SET needs_extract=0, extracted_hash=page_hash, extracted_at=? WHERE url=?",
                (store.now_iso(), url))


# ---------------------------------------------------------------------------------------------------- targets
BRAND_PAGE_BUDGET_S = 32.0     # a chain page: robots.txt and the page from a slow host (olivegarden.com: ~9 s each)


def brand_item(url: str, **kw) -> dict:
    """A fetch item for a chain's own page: the brand job's per-request cap (discover.BRAND_REQ_TIMEOUT_S) and a
    page budget that fits a slow host's robots.txt and page (2026-12-10, chain audit)."""
    from .discover import BRAND_REQ_TIMEOUT_S
    return {"url": url, **kw, "budget_s": BRAND_PAGE_BUDGET_S, "req_timeout_s": BRAND_REQ_TIMEOUT_S}


def _refused_us(con, brand_key: str) -> bool:
    """The chain's last brand job (meta `brandpages:<key>`) met a refusal, a bot wall or a robots.txt it may not pass."""
    r = con.execute("SELECT v FROM meta WHERE k=?", (f"brandpages:{brand_key}",)).fetchone()
    try:
        pages = json.loads(r[0]).get("pages") or [] if r else []
    except ValueError:
        pages = []
    return any(re.match(r"blocked:|resting:refused", str(p.get("outcome") or "")) for p in pages)


def chain_targets(con, brand_keys: list[str] | None = None) -> list[dict]:
    """Every registry page of every chain (or of `brand_keys`), archive-only pages left out (never fetched from the
    site), the standing offer pages of the seed chains the registry lacks (chain_offers.seed_offer_pages), plus brand
    evidence pages on the chain's own domains."""
    from . import chain_offers
    src = verify._brand_sources()
    out, seen = [], set()
    for sq, b in src["pages"].items():
        bk = src["keys"].get(sq, sq)
        if brand_keys and bk not in brand_keys:
            continue
        for p in b.get("pages") or []:
            if p.get("archive") or p["url"] in seen:
                continue
            seen.add(p["url"])
            out.append({"url": p["url"], "scope": "brand", "owner": bk, "kind": p.get("kind")})
    for bk, urls in chain_offers.seed_offer_pages().items():
        if _refused_us(con, bk):        # its last read was turned away: not asked again by this route
            continue
        for u in urls:
            if u not in seen and (not brand_keys or bk in brand_keys):
                seen.add(u)
                out.append({"url": u, "scope": "brand", "owner": bk, "kind": "deals"})
    for r in con.execute("SELECT DISTINCT d.brand_key, e.url FROM evidence e JOIN deals d USING(deal_id) "
                         "WHERE d.scope='brand' AND e.kind='brand_site' AND d.status='active'"):
        if r["url"] not in seen and not verify.archived(r["url"]) and (not brand_keys or r["brand_key"] in brand_keys):
            seen.add(r["url"])
            out.append({"url": r["url"], "scope": "brand", "owner": r["brand_key"], "kind": "evidence"})
    return out


def _quotes(con, scope: str, owner: str, url: str) -> list[str]:
    col = "brand_key" if scope == "brand" else "venue_id"
    return [r[0] for r in con.execute(
        f"SELECT e.quote FROM evidence e JOIN deals d USING(deal_id) WHERE d.{col}=? AND e.url=? AND "
        "d.status='active' AND e.quote IS NOT NULL", (owner, url))]


# ------------------------------------------------------------------------------------------------------- the job
REREAD_DAYS = 7.0          # a chain with no brand job for this long gets one even when no page changed (2026-12-10)
REREAD_PER_PASS = 25       # ... at most this many per pass, or the chains' daily share of REREAD_DAYS when that is more,
#                            the longest unread first (about 0.2 cents each: 169 brand jobs, 12-15 to 12-22)


def reread_due(con, brand_keys: list[str], now: datetime, days: float = REREAD_DAYS) -> list[str]:
    """(2026-12-10, chain audit) The chains among `brand_keys` whose last brand job (meta `brandpages:<key>`) is older
    than `days`, longest first, at most REREAD_PER_PASS (or their daily share, if more). A page whose hash never
    changes is never extracted again, so an offer one extraction dropped stayed dropped (TGI Fridays' 50-cent wings Mondays: on its page since November,
    extracted on the 12-10 re-read), and a chain read only from archived copies (McDonald's: its pages are never
    fetched by the watch) kept a capture past ARCHIVE_MAX_DAYS and the sweep ended its offers."""
    due = []
    for bk in dict.fromkeys(brand_keys):
        r = con.execute("SELECT v FROM meta WHERE k=?", (f"brandpages:{bk}",)).fetchone()
        try:
            at = datetime.fromisoformat(json.loads(r[0])["at"]) if r else None
        except (ValueError, KeyError, TypeError):
            at = None
        if at is None or (now - at).total_seconds() >= days * 86400:
            due.append((at.isoformat() if at else "", bk))
    return [bk for _, bk in sorted(due)[:max(REREAD_PER_PASS, math.ceil(len(set(brand_keys)) / days))]]


def run(targets: list[dict], dry_run: bool = False, extract: bool = False, due_only: bool = False,
        max_run_s: float = MAX_RUN_S, reread: bool = False) -> dict:
    """Check each target page once and record what changed. extract=True feeds real changes to the existing
    extraction: a chain with a changed page gets one brand job (`discover.run_brand`: its pages, one extraction,
    then the page-text lifecycle `page_status`); a local page whose change states an offer sends its WHOLE normalised
    main text (capped at SNIPPET_CHARS) to one extraction call (`discover._extract_rows` + `ingest`): the changed
    lines alone lose the heading that says the days and hours (review of PR #37; the PR #36 loss measurement). A page
    is marked extracted only when its extraction ran. One pass at a time (meta `watch:lock`); a pass stops starting
    pages after max_run_s and leaves the rest due. Returns counts, outcomes and the extraction cost."""
    con = store.connect()
    now = datetime.now(timezone.utc)
    if not dry_run and not _lock(con):
        return {"pages": 0, "error": "another watch pass is running (meta watch:lock)", "outcomes": {}}
    try:
        return _run(con, now, targets, dry_run, extract, due_only, max_run_s, reread)
    finally:
        if not dry_run:
            con.execute("DELETE FROM meta WHERE k='watch:lock'")
            con.commit()


def _lock(con, key: str = "watch:lock", stale_s: float = LOCK_STALE_S, by: str | None = None) -> bool:
    """One pass at a time: a pass that overruns into the next schedule slot makes the next one return at once (its
    pages stay due). A lock older than stale_s (LOCK_STALE_S) is a crashed pass and is taken over. `jobs refresh`
    holds its own key (refresh:lock) and keeps it fresh (refresh.lock_beat). by: who holds it (catch-up marks its
    short write windows so a refresh waits for them)."""
    import os
    # (review of #84) read and write in one IMMEDIATE transaction: with catch-up taking this lock for every batch, two
    # processes that both read "free" and both wrote would both have run
    if con.in_transaction:
        con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        r = con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        if r:
            try:
                at = datetime.fromisoformat(json.loads(r[0])["at"])
                if (datetime.now(timezone.utc) - at).total_seconds() < stale_s:
                    con.rollback()
                    return False
            except (ValueError, KeyError, TypeError):
                pass
        v = {"at": store.now_iso(), "pid": os.getpid()}
        if by:
            v["by"] = by
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(v)))
        con.commit()
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise
    return True


def _run(con, now, targets, dry_run, extract, due_only, max_run_s, reread=False) -> dict:
    from . import discover
    prevs = {t["url"]: _row(con, t["url"]) for t in targets}
    if due_only:
        targets = [t for t in targets if not prevs[t["url"]] or (prevs[t["url"]].get("next_due") or "") <= now.isoformat()]
    # most overdue first: when a pass runs out of time, what it leaves is the least overdue
    targets = sorted(targets, key=lambda t: (prevs[t["url"]] or {}).get("next_due") or "")

    def item(t):
        p = prevs[t["url"]] or {}
        full = int(p.get("checks") or 0) % FULL_EVERY == FULL_EVERY - 1      # unconditional now and then
        it = {"url": t["url"], "etag": None if full else p.get("etag"),
              "last_modified": None if full else p.get("last_modified")}
        return brand_item(**it) if t["scope"] == "brand" else it

    skip = rest_skip(con)
    t0 = time.monotonic()
    got: dict = {}
    done: list[dict] = []
    for i in range(0, len(targets), 200):          # slices, so a pass can stop on time
        if time.monotonic() - t0 > max_run_s:
            break
        chunk = targets[i:i + 200]
        got.update(fetch([item(t) for t in chunk], skip=skip))
        done += chunk
    fetch_s = time.monotonic() - t0
    res = {"pages": len(done), "left_due": len(targets) - len(done), "fetch_wall_s": round(fetch_s, 1), "outcomes": {},
           "bytes": 0, "to_extract": 0, "changed_no_offer": 0, "validators": {"etag": 0, "last_modified": 0, "either": 0},
           "by_scope": {}, "examples": [], "calls": 0, "cost_usd": 0.0, "brand_jobs": 0, "n_stored": 0,
           "extract_failed": 0}
    changed_brands: set[str] = set()
    local_snips = []
    for t in done:
        u = t["url"]
        g = got.get(u) or {"status": 0, "error": "not fetched"}
        if t["scope"] == "brand" and g.get("status") == 200 and g.get("text"):
            # (2026-12-10, chain audit) a chain page is hashed as the brand job reads it: its own embedded data
            # (verify.with_embedded: __NEXT_DATA__, JSON-LD, Next.js flight chunks) counted as its text. Read bare,
            # Sonic's deals page, BWW's promos page and Dunkin's deals page were "thin" (hash blind) on every pass, so
            # a change of their offers never reached a brand job.
            g = {**g, "text": verify.with_embedded(g["text"])}
        prev = prevs[u]
        if g.get("refused") and t["scope"] == "brand" and not dry_run:
            discover._note_brand_page(con, u, type("P", (), {"status": g.get("status"), "error": g.get("error")})())
        outcome, state = judge(prev, g)
        res["outcomes"][outcome] = res["outcomes"].get(outcome, 0) + 1
        sc = res["by_scope"].setdefault(t["scope"], {})
        sc[outcome] = sc.get(outcome, 0) + 1
        res["bytes"] += g.get("bytes") or 0
        if g.get("status") in (200, 304):
            e, lm = bool(g.get("etag")), bool(g.get("last_modified"))
            res["validators"]["etag"] += e
            res["validators"]["last_modified"] += lm
            res["validators"]["either"] += e or lm
        new_b, gone, needs = [], 0, False
        if outcome == "changed":
            blocks = normalise(g["text"])
            new_b, gone = changed_blocks(json.loads(prev.get("blocks") or "[]"), blocks)
            rel = relevant_text(new_b, blocks, _quotes(con, t["scope"], t["owner"], u))
            needs = rel is not None
            if needs:
                res["to_extract"] += 1
                if t["scope"] == "brand":
                    changed_brands.add(t["owner"])
                else:
                    local_snips.append((t, "\n".join(blocks)[: discover.SNIPPET_CHARS]))
            else:
                res["changed_no_offer"] += 1
            if len(res["examples"]) < 20:
                res["examples"].append({"url": u, "new_blocks": len(new_b), "gone": gone, "offer_change": needs,
                                        "sample": (new_b[0][:120] if new_b else "")})
        elif prev and prev.get("needs_extract"):          # an earlier extraction of this change did not run
            if t["scope"] == "brand":
                changed_brands.add(t["owner"])
            elif g.get("status") == 200 and g.get("text"):
                local_snips.append((t, "\n".join(normalise(g["text"]))[: discover.SNIPPET_CHARS]))
        if not dry_run:
            save(con, u, t["scope"], t["owner"], outcome, state, prev, len(new_b), gone, needs)
    if not dry_run:
        con.commit()
    if extract and not dry_run and reread:
        # (2026-12-10) chains not read for REREAD_DAYS get a brand job too (reread_due), archive-only ones included
        src = verify._brand_sources()
        keys = [src["keys"].get(sq, sq) for sq in src["pages"]] + [t["owner"] for t in targets if t["scope"] == "brand"]
        res["reread"] = [bk for bk in reread_due(con, keys, now) if bk not in changed_brands]
        changed_brands.update(res["reread"])
    if extract and not dry_run:
        today = now.strftime("%Y-%m-%d")
        for bk in sorted(changed_brands):
            r = discover.run_brand(bk, agent=False, upkeep=True)
            res["brand_jobs"] += 1
            res["cost_usd"] += float(r.get("cost_usd") or 0)
            res["n_stored"] += int(r.get("n_stored") or 0)
            if r.get("status") != "done":
                res["extract_failed"] += 1           # stays needs_extract: retried on the next pass
                continue
            for t in done:
                if t["scope"] == "brand" and t["owner"] == bk:
                    mark_extracted(con, t["url"])
        for t, text in local_snips:
            v = con.execute("SELECT * FROM venues WHERE venue_id=?", (t["owner"],)).fetchone()
            if not v:
                continue
            sn = {"venue": dict(v), "venue_id": v["venue_id"], "url": t["url"], "text": text}
            rows, meta = discover._extract_rows([sn], discover._area_label(v["lat"], v["lon"], network=False), now,
                                                "watch")
            res["calls"] += 1
            res["cost_usd"] += float(meta.get("cost_usd") or 0)
            if meta.get("error"):
                res["extract_failed"] += 1
                continue
            if rows:
                ing = discover.ingest("watch", rows, scope="venue", today=today, centre=(v["lat"], v["lon"]),
                                      expire=False, capture=False)
                res["n_stored"] += ing.get("n_stored") or 0
            mark_extracted(con, t["url"])
        con.commit()
    res["cost_usd"] = round(res["cost_usd"], 4)
    return res


def summary(con=None) -> dict:
    """Counts over page_watch: pages, checks, changes, share with validators, pages flagged for extraction."""
    con = con or store.connect()
    r = con.execute("SELECT COUNT(*) n, SUM(checks) checks, SUM(changes) changes, SUM(needs_extract) pending, "
                    "SUM(etag IS NOT NULL) etag, SUM(last_modified IS NOT NULL) lm FROM page_watch").fetchone()
    by = {o: n for o, n in con.execute("SELECT outcome, COUNT(*) FROM page_watch GROUP BY 1")}
    return {**dict(r), "last_outcome": by}
