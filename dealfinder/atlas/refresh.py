"""The morning refresh: one refresh link per stored local deal, one read per page (`jobs refresh`; docs/DECISIONS.md
2026-11-20 "Morning refresh").

Answers come from the store, so every stored local deal must be re-read on its own page every morning, and LLM spend
must follow real change on a page, not the number of venues. Before this, three jobs fetched the same pages
(`jobs watch --enrolled`, upkeep's per-deal `recheck`, `jobs tiers`), only 45% of active local deals cited a page the
watch re-read, and the watch never retired an offer a page dropped. Here:

1. **Link.** Every active venue deal is linked (table `deal_refresh`) to the page its tier is judged on
   (`tiers.cited`: its own-site evidence page). A page not yet in `page_watch` is enrolled (outcome `linked`); a page
   the local screen called `no_offers` / `no_offer_stored` is enrolled too (a deal we store rests on it). A page the
   screen found refusing, dead or not the venue's own is recorded as `blocked` (that deal stays on upkeep's per-deal
   recheck); a deal with no own-site page at all is reported (`no_link`).
2. **One read per due page** through `watch.fetch` -> `verify._get` (honest User-Agent, robots.txt on every hop,
   per-host pace, the shared rest file, the persistent rests of `watch.rest_skip`), conditional with the stored
   ETag / Last-Modified, which are saved from every 200. Shared networks are capped per crawl day (livefetch.NET_DAY_CAP); a page past
   the cap stays due.
3. **Each deal on the page, no LLM.** Its stored quote and every price the quote states are still on the page ->
   confirmed with the read date (`deals.last_checked` / `last_confirmed`, the evidence row's `checked_at`, the tier
   re-judged on the text just read). Absent -> a second, normalised match (the quote against the change detector's
   blocks, then one spelling of times / days / "til" (`canon`), then `verify.facts_on_page`); still absent -> a miss
   with its reason. A quote found only inside a past dated listing ("tuesday, march 22, 2022") is a miss too
   (`past_dated`). A second miss on a later run, at least MISS_GAP_H after the first, makes the deal 'expiring', and
   (review of PR #46: blind readers found 5 of 30 expired deals still on their page, reworded) one extraction over
   the page's uncovered offer blocks may store it again; otherwise (2026-11-23 "Retirement fails safe") it is retired
   only on an explicit verdict call, on the page text just read, that the offer is gone or its terms changed
   (`ask_verdicts`, `settle`), with that text saved (table refresh_retirement). No verdict (budget, wall, extraction
   off, an error, "unclear", "less detail") -> nothing retired: the deal stays 'expiring', served as a lead at most
   and unserved after EXPIRING_UNSERVE_DAYS (tiers.load). `jobs refresh-reeval` re-judges past retirements. Never a miss on a thin, failed, refused, skipped, 304 or deadline-cut read. A 304, or the same
   page hash, carries a deal found on that same page version forward ("carried") without reading it again.
4. **New offer text on a changed page -> one extraction call for those blocks only** (each with the three blocks
   above it, where the days and hours sit, and one below), after the noise filter (`noise_filter`): rolling
   calendar dates, social-feed embeds, widget chrome and blocks whose text is already a stored quote of that page
   never reach the LLM.
5. **Sites the screen read with offer wording but nothing stored** (`screened_none` / `no_offer_stored`) are held
   from the cell sweep's weekly LLM re-read (discover.SCREEN_HOLD_SQL) and re-checked here weekly by hash: an LLM
   call when a real offer block appears, and (2026-11-20 "Refresh audit": a reviewer found ~16% of them post an
   offer we miss, which a page that never changes never triggers) every HELD_REREAD_H (14 days) one extraction over
   the site's offer blocks whatever changed. The clock is page_watch.extracted_at (when the site was never re-read,
   the screen's read: its checked_at at the first hash check); at most HELD_REREAD_CAP re-reads a run (a site past
   the cap is not read that run and stays due), under the same ceilings.

6. **A re-read someone asked for** (table `page_reread`: `jobs reread`, the refresh audit's and `jobs tiers`'
   queued pages, a verdict whose new terms could not be stored) is read in full first and its offer blocks go to one
   extraction call even when stored quotes cover them (2026-11-26, op68: the automatic retry mark,
   page_watch.needs_extract, skips covered blocks, so 11 of 32 rows an operator queued for wrong terms were never
   re-read). Done once per ask; an unreadable page or a run out of room leaves it pending with the reason. (review
   of #71) A page that answered but could not be read (failed / thin, or its extraction errored) REREAD_MAX_FAILS
   times closes the ask as `gave up`; a host that refused or rests sends nothing and does not count. A row the owner
   holds (`jobs deal-override ... unserved`) stays held after the re-read: the ask records whether its terms changed
   (page_reread.held) and `jobs refresh-status` lists those for review (`jobs deal-override <id> restore`).

7. **The rescreen of no-offer sites** (atlas/rescreen.py, 2026-11-26; off unless ATLAS_RESCREEN=1): last, a slice of
   the screen's `no_offers` sites (about pool / 30 a run, oldest screen first) has its home page read once; an
   unchanged or sign-less page is screened with no further read, and only an offer-like sign sends the site through
   the onboarding screen (its own bounds; `jobs rescreen` runs it alone).

Spend is upkeep's class: '@upkeep' ledger rows (key `refresh`), `jobs.upkeep_room` before every call, and a per-run
`usd` ceiling. One run at a time (meta `refresh:lock`); the last run's summary is meta `refresh:last` (read by
`jobs refresh-status`).
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
import time
from datetime import datetime, timedelta, timezone

from . import dead_pages, doubt, layers, lineage, modelpool, page_set, page_store, plain, render, rolling, siblings, site_pages, store, verify, watch, writer

DAILY_H = 20.0              # a page that supports a stored deal is due again this soon: the next morning's run sees it
RUN_H = 6.0                # about as long as a morning's run: a page due within it is read in it (12-24: 5.5 h)
HELD_CHECK_H = 24 * 7       # hash-only re-check of a no_offer_stored site
HELD_HOLD_H = 24 * 30       # ... which keeps it out of the cell sweep this long after each check
HELD_REREAD_H = 24 * 14.0   # LLM re-read of a held site
# (2026-11-27, "Pacing limits removed") was 150 a run, a model budget: every held site due its fortnightly re-read is
# read in the run it falls due (one page each, so no host is asked more often; the per-/24 cap still binds)
HELD_REREAD_CAP: int | None = None
# (review of #75) a held site's last weekly check, read or not. checked_at is its last READ (coverage.freshness counts
# it as screened), so a check that read nothing no longer moves it; that check's time is then next_due less
# HELD_HOLD_H (each check sets next_due to its time plus HELD_HOLD_H). The weekly schedule is kept on this, so a site
# whose checks fail is still asked weekly, not every morning. A row whose last check read the page (status 200 / 304:
# all 4,098 held rows on the 11-26 copy) is scheduled on checked_at exactly as before
HELD_TRIED_SQL = (f"(CASE WHEN status IN (200, 304) THEN checked_at ELSE COALESCE(strftime('%Y-%m-%dT%H:%M:%S+00:00', "
                  f"next_due, '-{int(HELD_HOLD_H)} hours'), checked_at) END)")
MISS_GAP_H = float(os.environ.get("ATLAS_REFRESH_MISS_GAP_H") or 20)   # second miss must come this much later
# (2026-11-27, "Pacing limits removed") no default wall (was 3 h; the morning script set 90 min) and no default
# per-run LLM ceiling (was $2.00): a run reads every due page and extracts every queued one. `--wall` / `--usd` remain
# for an operator bounding one run by hand. The lock is kept alive by a heartbeat (lock_beat) and is stale only after
# LOCK_STALE_S without one, so a long run is never taken over.
MAX_RUN_S = float("inf")
# (review of #84) the holder's heartbeat (LockBeat, every LOCK_BEAT_S from its own thread) keeps the lock fresh, so a
# lock not refreshed for 30 min is a crashed job's (a holder whose process is gone is taken over at once)
LOCK_STALE_S = 30 * 60.0
# (2026-12-23) what a network's cap leaves for tomorrow is last in line: a page with a deal or unread offer text goes
# before one with neither that is up to this many days longer overdue (a head start: every page still gets its turn)
DEAL_HEAD_START_D = 3
RUN_USD = float("inf")
ABOVE, BELOW = 3, 1         # context blocks sent with each new offer block
ENROL_FROM = ("no_offers", "no_offer_stored")   # screen verdicts a stored deal's page overrides
OVERDUE_H = 26              # a page past due by this long is overdue (the service level: re-read within 26 h)
# (2026-11-20 "Change checker recall") a venue's linked happy-hour / specials page is watched too: an offer moved off a
# watched page onto one was never read. The same links the onboarding screen's deep read follows (discover.deal_links,
# tier 3), same registrable domain only, read through watch.fetch -> verify._get like every other page.
SUBPAGES_PER_SITE = 3   # per site over all runs: what one host is asked for -- unchanged
# (2026-11-27, "Pacing limits removed") was 300 new enrolments a run ("the first run's catch-up spreads over several
# mornings"): no run cap; each site still gets at most SUBPAGES_PER_SITE
SUBPAGE_RUN_CAP = float("inf")
SLICE = 200                 # pages fetched together in a run with a wall
WRITE_SLICE = 20              # (2026-12-26) pages a commit: 200 held the store for 11 to 35 s, and the national job writes beside this
# (2026-12-21, docs/DECISIONS.md "A faster crawl and morning") pages fetched together: a slice waits for its slowest
# page, so 193 slices of 200 spent most of their 53 s each with a few requests in flight. The 9% timeouts seen at 500
# in November came from pages waiting for their network inside their own time budget; since watch.HOST_PARALLEL at most
# 12 pages' budgets run at once, whatever the slice's size. Still 12 in flight, same pace per host and per /24
FETCH_SLICE = 1000

# ------------------------------------------------------------------------------------------------ noise filter
_WD = r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?\.?"
_MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
# a calendar date as rolling widgets print it, with the weekday / "today" / "N events on" that leads it: "4 events on
# thursday, november 19th, 2026", "today 11/20", "thursday 11/26", "2026-11-20". A weekday ALONE is never masked:
# "tuesday $1 oysters" -> "wednesday $1 oysters" is an offer change, not a date roll.
_DATE = re.compile(
    r"(?:\b\d+\s+events?\s+(?:on|for)\s+)?(?:\b(?:today|tonight|tomorrow|" + _WD + r")[,:]?\s+)?"
    r"(?:\b" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON +
    r"|(?<![\d$.:])\d{1,2}/\d{1,2}(?:/(?:20)?\d\d)?(?![\d/]))(?:,?\s+20\d\d\b)?"
    r"|\b20\d\d-\d\d-\d\d(?:t[\d:.]+(?:z|[+-]\d\d:?\d\d)?)?\b|\b(?:america|us|pacific|europe)/[a-z_]+\b", re.I)
_DATE_STOP = {"on", "the", "at", "and", "of", "for", "events", "event", "upcoming", "no", "d", "from", "until"}
# widget chrome around feeds and galleries ("+30 more", "view on instagram")
_CHROME = re.compile(r"^(?:\+\s?\d+\s+more|load more|see more|show more|view (?:on |more on )?instagram|"
                     r"follow (?:us )?(?:on )?instagram|instagram|@[\w.]+)$", re.I)
# social-feed widgets whose captions re-render daily (Smash Balloon `sbi_`, Avada `instagram-posts`, Elfsight,
# Juicer, Curator, Taggbox, Flockler, Behold, SociableKit, embedded Instagram / TikTok / Twitter / Facebook feeds).
# Generic carousels are NOT dropped: The Deck's weekday happy hour lives in a Squarespace gallery slide.
_EMBED_OPEN = re.compile(
    r"<(div|section|ul|blockquote|aside|article)\b[^>]{0,600}?\b(?:class|id)\s*=\s*[\"'][^\"']{0,300}?"
    r"(?:\bsbi\b|sbi_|sb_instagram|instagram-(?:posts?|media|feed|gallery|widget)|\belfsight|eapps-instagram|"
    r"\bjuicer|curator-feed|taggbox|flockler|behold-|sk-instagram|sk-ww-|tiktok-embed|twitter-timeline|"
    r"\bfb-page\b|facebook-feed|\bcff-|\bctf-|wpzoom-instagram|insta-gallery|instagram-feed|zoom-instagram)"
    r"[^\"']{0,300}[\"'][^>]{0,600}>", re.I)


def mask_dates(block: str) -> str:
    return _DATE.sub(" <d> ", block)


def date_only(block: str) -> bool:
    """The block says nothing but a calendar date (and the words a calendar widget puts around it)."""
    m = mask_dates(block)
    if m == block:
        return False
    toks = [t for t in re.split(r"[^a-z0-9]+", m.replace("<d>", " ")) if t]
    return not [t for t in toks if t not in _DATE_STOP]


def strip_embeds(raw: str) -> str:
    """The page with every social-feed widget element removed (balanced on its own tag name)."""
    out, pos = [], 0
    for _ in range(50):
        m = _EMBED_OPEN.search(raw, pos)
        if not m:
            break
        name, depth, end = m.group(1).lower(), 1, None
        for t in re.finditer(rf"<(/?){name}\b[^>]*>", raw[m.end(): m.end() + 400_000], re.I):
            depth += -1 if t.group(1) else (0 if t.group(0).endswith("/>") else 1)
            if depth == 0:
                end = m.end() + t.end()
                break
        out.append(raw[pos:m.start()])
        pos = end if end else m.end()
    out.append(raw[pos:])
    return "".join(out)


def _covered(block: str, quotes: list[str]) -> bool:
    """The block's text is already stored for this page: it holds a stored quote, or sits inside the stored quotes."""
    if not quotes:
        return False
    if any(verify.quote_on_page(q, block) for q in quotes):
        return True
    return verify.quote_on_page(block, " ".join(quotes))


# ---- the trigger's "is this an offer" rule (2026-11-20 "Change checker recall"). The page-level `discover.deal_signal`
# (an offer word with a price AND a day or time near it, over the block and its two neighbours) dropped offers that
# venues word or lay out otherwise: "All bottles of wine 50% off", "75 cents a wing", and menus that put "Taco Tuesday
# / 3 each / choice of ..." on separate lines. offer_block adds, for a CHANGED block only, the forms below. The sweep
# and the screen keep deal_signal as it is (they judge a whole page, not one new block).
_WDAY = r"(?:mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?s?"
# a discount stated on its own needs no day: "50% off all sake", "1/2 price bottles", "$2 off drafts", "50 cents off"
_DISCOUNT = re.compile(r"\b\d{1,2}\s?% off\b|\bhalf[\s-]?(?:off|price)|\b1/2[\s-]?(?:off|price)\b|"
                       r"\$\s?\d{1,2}(?:\.\d\d)?\s?off\b|\b\d{1,3}\s?(?:¢|cents?)\s?off\b|\b2[- ]for[- ]1\b|"
                       r"\btwo[- ]for[- ]one\b|\bbogo\b|\bbuy one,? get one\b|"
                       # "buy any large pie, get a margherita free" (review of #49)
                       r"\bbuy\b[^.;]{0,40}\bget\b[^.;]{0,40}\b(?:free|half|\d{1,2}\s?% off)\b", re.I)
# ... unless it (or a block beside it) is an online, app, card or sign-up promotion (not a venue's in-house offer)
_DISCOUNT_NOT = re.compile(r"\b(?:online|code|coupons?|(?:first|your|any|an) orders?|orders? (?:over|of)|download|app\b|new users?|gift ?cards?|delivery|"
                           r"shipping|sign ?up|newsletter|e-?mail|subscribe|members?(?:hip)?|loyalty|rewards?|"
                           r"points|tickets?|merch)", re.I)
# price forms deal_signal does not count: "75 cents", "99¢", "3 each", "1.50 ea", a price alone on its line ("$18",
# "12.50"), "6 per bucket"
_PRICE_X = re.compile(r"\b\d{1,3}\s?(?:¢|cents?\b)|(?:^|[\s$])\d{1,3}(?:\.\d\d)?\s?(?:each|ea\.?)(?:\b|$)|"
                      r"^\$?\s?\d{1,3}(?:\.\d\d)?$|\b\d{1,3}\s+per\s+(?:bucket|pitcher|dozen|person|glass)\b", re.I)
# a named day special as a heading: "Taco Tuesday", "Margarita Tuesday", "Wine Wednesday", "Tuesday tacos"
_DAY_FOOD = (r"(?:tacos?|margaritas?|margs?|wines?|wings?|burgers?|oysters?|pizzas?|beers?|pints?|sushi|pasta|steaks?|"
             r"tequila|mimosas?|martinis?|whiske?ys?|crabs?|lobsters?|ribs?|sake|bourbon|cocktails?|sangria|mussels?|"
             r"shrimp|nachos?|slices?|drafts?|bottles?|burritos?|fajitas?|bbq|brisket|ramen|dumplings?|tiki|mezcal|"
             r"ros[eé]|champagne|bubbles|crawfish|clams?|lobster rolls?|fish fry|prime rib|bubbly|tapas|bingo wings)")
_NAMED_DAY = re.compile(r"^(?:the\s+)?(?:[\w'&]+\s+)?(?:" + _DAY_FOOD + r"\s+" + _WDAY + r"|" + _WDAY + r"\s+" +
                        _DAY_FOOD + r")\b.{0,20}$", re.I)
# a menu's own section heading ends the carry-down of an offer heading above it ("happy hour" in the navigation,
# then "appetizers", then a dish and its price)
_SECTION = re.compile(r"^(?:our\s+)?(?:appetizers?|apps|starters?|small plates|shareables?|share plates|entr[eé]es?|mains?|"
                      r"sides?|desserts?|sweets|salads?|soups?|sandwich(?:es)?|handhelds|burgers?|pizzas?|tacos?|"
                      r"drinks?|cocktails?|beers?|wines?|beverages?|kids|breakfast|lunch|dinner|brunch|menus?|food|"
                      r"bites|raw bar|seafood|pasta|vegetables|bowls|large plates|plates|specialties|bar|spirits|"
                      r"non-alcoholic|coffee|tea)(?:\s+menu)?$", re.I)
_WEEKDAY = re.compile(r"\b" + _WDAY + r"\b", re.I)
_SERVICE_HOURS = re.compile(r"\b(?:served|serving|open|opens|hours|kitchen|closed|close|dine[- ]in|delivery|pick ?up)\b", re.I)
_CARRY_PRICE = re.compile(r"[$£€]\s?\d")      # a price the carried line states ("gluten free" is not one)
# (review of #49, a second blind-written set) a promotional price stated on its own: "only $32.99", "for just $15"
# (three misses over two blind sets: a "pick-up special" / "game day special" combo, "burgers + brews ... for just $15")
_PROMO_PRICE = re.compile(r"\b(?:only|just)\s+[$£€]\s?\d", re.I)
# ... and a block that is never a venue's offer, whatever prices and weekdays it holds: a job posting ("$18-$22/hr,
# apply monday - friday 2-4 pm") or an event's admission ("tickets $15 advance / $20 at the door"), unless it also
# states a discount ("show your ticket for 20% off")
_NEVER_OFFER = re.compile(r"\b(?:(?:we'?re|now|are) hiring|hiring!|apply (?:in person|online|now|today|here)|careers?|"
                          r"job openings?|per hour)\b|[$£€]\s?\d+(?:\.\d\d)?(?:\s?-\s?[$£€]?\d+)?\s?/\s?(?:hr|hour)\b|"
                          r"\btickets?\s+(?:are\s+)?(?:[$£€]|available|on sale)|"
                          r"[$£€]\s?\d+(?:\.\d\d)?\s+(?:advance|tickets?|admission|cover|at the door)\b|\badmission\b|"
                          r"\bcover charge\b", re.I)
# a short heading that names one special or deal: "pick-up special", "game day special", "lunch deal" (singular: a
# plural "seasonal specials" is a navigation or menu section label)
_ONE_SPECIAL = re.compile(r"\b(?:special|deal)!?$", re.I)
CARRY_ABOVE = 3             # an offer heading carries down to the short lines at most this many blocks below it
CARRY_LINE = 120            # ... each at most this long


def _heading(b: str) -> bool:
    """A block that heads a group of offer lines: a named day special, a happy hour, a short weekday line ("Monday",
    "Saturday & Sunday from 12pm to 3pm"), a daily / weekly specials heading."""
    from . import discover
    if len(b) > 60:
        return False
    if _SERVICE_HOURS.search(b):
        return False            # "served daily 5pm-11pm", "kitchen open until 10": a menu's hours, not an offer
    if discover._DATE_RX.search(b):
        return False            # "friday november 27 · dueling pianos": an event calendar's dated line (review of #49)
    return bool(_NAMED_DAY.match(b) or _WEEKDAY.search(b) or re.search(r"(?:daily|weekly|nightly) specials", b)
                or _ONE_SPECIAL.search(b.strip())
                or any(discover._HINT_C[w][0].search(b) for w in discover._SIG_STRONG if w in discover._HINT_C))


def offer_block(blocks: list[str], i: int) -> str | None:
    """Why the new block blocks[i] states an offer, or None (the trigger's not_offer rule; the one place it is
    decided). Blocks that are only a calendar date are left out of every window. Pure.
      signal      discover.deal_signal over the block and its two neighbours (unchanged)
      discount    the block states a discount on its own (_DISCOUNT), and is not an online / app / card promotion
      named_day   the block is a named day special's heading ("Taco Tuesday", "Wine Wednesday")
      priced      the block and its neighbours hold an offer word and a day or time, with a price deal_signal does
                  not count ("75 cents a wing", "$1.50 each")
      carried     the block (or the next one) states a price and an offer heading sits at most CARRY_ABOVE short
                  lines above it, with no menu section heading between ("Taco Tuesday / 3 each / choice of ...")."""
    from . import discover
    b = blocks[i]
    if _NEVER_OFFER.search(b) and not _DISCOUNT.search(b):
        return None             # a job posting or an event's ticket price (review of #49)
    lo, hi = max(0, i - 1), i + 2
    window = " ".join(x for x in blocks[lo:hi] if not date_only(x))
    if discover.deal_signal(window):
        return "signal"
    if (_DISCOUNT.search(b) or _PROMO_PRICE.search(b)) and not _DISCOUNT_NOT.search(window):
        return "discount"
    if _NAMED_DAY.match(b):
        return "named_day"
    if _PRICE_X.search(b) and discover._SIG_WHEN.search(window) and \
            any(rx.search(window) for rx, _ in discover._HINT_C.values()):
        return "priced"

    def priced(x: str) -> bool:
        return bool(_CARRY_PRICE.search(x) or _PRICE_X.search(x) or _DISCOUNT.search(x))
    if len(b) <= CARRY_LINE and (priced(b) or (i + 1 < len(blocks) and len(blocks[i + 1]) <= CARRY_LINE
                                                and priced(blocks[i + 1]))):
        for j in range(i - 1, max(-1, i - 1 - CARRY_ABOVE), -1):
            x = blocks[j]
            if date_only(x):
                continue
            if _SECTION.match(x):
                break
            if _heading(x):
                return "carried"
            if len(x) > CARRY_LINE:
                break
    return None


def noise_filter(new_blocks: list[str], blocks: list[str], raw: str, old_mblocks, quotes: list[str]) -> tuple[list[int], dict]:
    """The indexes of new blocks that state an offer and are not noise, and the counts of what was dropped and why:
    not_offer (no offer words around it, as watch.relevant_text), date_only, date_roll (the same block as before with
    another date: its date-masked hash was on the page last time), embed (inside a social-feed widget), chrome
    ("+30 more"), stored (a stored quote of this page). The not_offer test is offer_block's. Pure."""
    idx = {b: i for i, b in enumerate(blocks)}
    old_m = set(old_mblocks or ())
    embed_set = set(watch.normalise(strip_embeds(raw))) if raw and _EMBED_OPEN.search(raw) else None
    kept: list[int] = []
    why: dict[str, int] = {}

    def drop(k):
        why[k] = why.get(k, 0) + 1
    for b in new_blocks:
        i = idx.get(b)
        if i is None:
            continue
        if _CHROME.match(b):
            drop("chrome")
            continue
        if date_only(b):
            drop("date_only")
            continue
        m = mask_dates(b)
        if m != b and old_m and watch.block_hash(m) in old_m:
            drop("date_roll")
            continue
        if embed_set is not None and b not in embed_set:
            drop("embed")
            continue
        if not offer_block(blocks, i):
            drop("not_offer")
            continue
        if _covered(b, quotes):
            drop("stored")
            continue
        kept.append(i)
    return kept, why


def snippet(kept: list[int], blocks: list[str]) -> str:
    """The new offer blocks with ABOVE blocks of context above each (headings with days and hours) and BELOW below."""
    from . import discover
    keep: set[int] = set()
    for i in kept:
        keep.update(range(max(0, i - ABOVE), min(len(blocks), i + BELOW + 1)))
    return "\n".join(blocks[i] for i in sorted(keep))[: discover.SNIPPET_CHARS]


def mblock_hashes(blocks: list[str]) -> list[str]:
    return [watch.block_hash(mask_dates(b)) for b in blocks]


# ------------------------------------------------------------------------------------------------ subpages
def subpage_links(raw: str, url: str) -> list[str]:
    """Same-site pages this page links as its happy-hour / specials page: discover.deal_links' tier 3 (the links the
    onboarding screen's deep read follows), on the page's own registrable domain (no builder host, no PDF, no image),
    best first. Pure."""
    from . import discover
    if not raw:
        return []
    site = verify.reg_domain(verify.host_of(url))
    pages, _files = discover.deal_links(raw, url, scored=True)
    return [u for t, u in pages if t >= 3 and verify.reg_domain(verify.host_of(u)) == site]


def enrol_subpages(con, url: str, owner: str | None, raw: str, room: list[int]) -> list[str]:
    """Enrol for the refresh the happy-hour / specials pages `url` links (subpage_links) that are not watched yet, up
    to SUBPAGES_PER_SITE per site over all runs and room[0] in this run (decremented). Each new page is due now and
    marked needs_extract: its first read sends its offer blocks to the extraction, since no extraction has ever read
    it. Returns the new URLs. Writes; the caller commits."""
    if not owner or room[0] <= 0:
        return []
    site = verify.reg_domain(verify.host_of(url))
    have = con.execute("SELECT COUNT(*) FROM watch_subpage WHERE site=?", (site,)).fetchone()[0]
    if have >= SUBPAGES_PER_SITE:
        return []           # the site is full: its links are not parsed again (every watched page, every morning)
    links = subpage_links(raw, url)
    if not links:
        return []
    now = store.now_iso()
    out = []
    for u in links:
        if have >= SUBPAGES_PER_SITE or room[0] <= 0:
            break
        alt = u[:-1] if u.endswith("/") else u + "/"
        if con.execute("SELECT 1 FROM page_watch WHERE url IN (?, ?)", (u, alt)).fetchone():
            continue
        con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, changes, "
                    "needs_extract, norm_v) VALUES (?, 'venue', ?, 'linked', ?, ?, 0, 0, 1, ?)",
                    (u, owner, now, DAILY_H, watch.NORM_V))
        con.execute("INSERT OR IGNORE INTO watch_subpage (url, site, parent, owner, enrolled_at) VALUES (?,?,?,?,?)",
                    (u, site, url, owner, now))
        have += 1
        room[0] -= 1
        out.append(u)
    return out


# ------------------------------------------------------------------------------------------------ per deal
_QPRICE = re.compile(r"[$£€]\s?(\d{1,4}(?:[.,]\d{1,2})?)(?![\d])")


def _prices_in(s: str) -> set[float]:
    """Currency-marked prices as numbers: "$2.5" and "$2.50" are one price, "$29/person" is 29."""
    out = set()
    for x in _QPRICE.findall(s):
        try:
            out.add(round(float(x.replace(",", ".")), 2))
        except ValueError:
            pass
    return out


def _missing_prices(quote: str, text: str) -> list[str]:
    """Prices the quote states that the text no longer carries (one changed price hides inside a matching quote)."""
    have = _prices_in(text)
    return [f"{p:g}" for p in sorted(_prices_in(verify._fold(quote or ""))) if p not in have]


_PER_HEAD = re.compile(r"(\d)\s?/\s?(person|pp|pax|guest|head|ppl|people)\b")


def _menu_items_on(deal: dict, text: str) -> bool:
    """(review of PR #46, blind read: Davelle's "$7 cold brew", its quote line re-laid-out) A row with no days and no
    times whose every item states a price: each item's name is on the page with that price (bare or signed) within 40
    characters after it. Such rows are menu prices the re-read's deal extractor never stores, so the matcher must
    find them itself. Never for a timed or dated offer (a happy-hour price can match the menu's)."""
    if deal.get("days") not in (None, "", "null") or deal.get("start_time") or deal.get("end_time") or deal.get("valid_to"):
        return False
    items = verify._items(deal)
    if not items or any(not isinstance(i.get("price"), (int, float)) or i["price"] <= 0 for i in items):
        return False
    for i in items:
        name = canon(re.sub(r"\([^)]*\)", " ", str(i.get("name") or ""))).strip(" ,.-")
        if len(name) < 4:
            return False
        p = float(i["price"])
        ok = False
        for m in re.finditer(re.escape(name), text):
            tail = text[m.end(): m.end() + 40]
            if p in _prices_in(tail) or _bare_on(f"{p:g}", tail):
                ok = True
                break
        if not ok:
            return False
    return True


def _bare_on(price: str, text: str) -> bool:
    """A quoted price the page writes without its currency sign, beside the quote. (review of PR #46) "29/person" is
    "29 per person": verify's bare-price pattern refuses a number followed by '/', so Boqueria's brunch feast, still on
    its page, was expired."""
    return bool(re.search(verify._bare_price_pat(float(price)), _PER_HEAD.sub(r"\1 per \2", text)))


# (review of PR #46) spellings of one fact that a re-typed page swaps ("til 7pm" -> "until 7 pm"): both the quote and the
# page are rewritten to one form before the third match. Prices are never rewritten.
_CANON = [
    (re.compile(r"\b(\d{1,2})(?::00)?\s*([ap])\.?\s*m\b\.?"), r"\1\2m"),
    (re.compile(r"\b(\d{1,2}):(\d\d)\s*([ap])\.?\s*m\b\.?"), r"\1:\2\3m"),
    (re.compile(r"(?:\b|')(?:till?|until|untill)\b"), " until "),
    (re.compile(r"\b(?:thru|through)\b"), " through "),
    (re.compile(r"\s*&\s*|\s+\+\s+"), " and "),
    (re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)(?:day|sday|nesday|rsday|urday|s|\.)?s?\b"), r"\1"),
    (re.compile(r"\b(?:tues|thur|thurs)\b"), lambda m: m.group(0)[:3]),
    (re.compile(r"\b(?:half[\s-]?off|half[\s-]price|1/2[\s-]?off|50\s?%\s?off)\b"), " halfoff "),
    (re.compile(r"\b(?:2|two)\s?-?\s?(?:for|4)\s?-?\s?(?:1|one)\b|\bbuy one,? get one(?: free)?\b|\bbogo\b"), " 2for1 "),
    (re.compile(r"\s*[-–]\s*"), "-"),
]


def canon(s: str) -> str:
    s = verify._fold(s or "")
    for rx, rep in _CANON:
        s = rx.sub(rep, s)
    return re.sub(r"\s+", " ", s).strip()


_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_FULL_DATE = re.compile(r"\b(?P<m>" + _MON + r")\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y>20\d\d)\b|"
                        r"\b(?P<d2>\d{1,2})(?:st|nd|rd|th)?\s+(?P<m2>" + _MON + r"),?\s+(?P<y2>20\d\d)\b|"
                        r"\b(?P<mo>\d{1,2})/(?P<da>\d{1,2})/(?P<ye>20\d\d)\b|\b(?P<iy>20\d\d)-(?P<im>\d\d)-(?P<id>\d\d)\b", re.I)
_MD = re.compile(r"\b(?P<m>" + _MON + r")\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?\b(?!,?\s+20\d\d)", re.I)
PAST_DAYS = 30              # every dated entry around the quote ended this long ago: a past listing, not a live offer
# (2026-11-23 "Retirement fails safe") dates that are not the offer's: an image's file name, which page_text keeps as
# alt text ("screen shot 2022-08-26 at 12.23.54.png" beside Gnocco's standing happy hour, "screenshot 2025-11-19 at
# 6.00.56 pm.png" on Encanto's), a URL or upload path ("/wp-content/uploads/2015/05/"). Removed before dates are read.
_FILE_TOKEN = re.compile(
    r"\bscreen ?shot[\s_-]*\d{4}-\d\d-\d\d(?:[\s_-]+at[\s_-]+\d{1,2}[.:]\d\d(?:[.:]\d\d)?(?:\s?[ap]m)?)?[^\s]*|"
    r"\b(?:img|image|photo|dsc|pxl|wp|whatsapp image)[\s_-]*\d{4}-?\d\d-?\d\d[^\s]*|"
    r"(?:https?://|www\.)[^\s]+|[^\s]*/[^\s]*\d{4}/\d\d/[^\s]*|"
    r"[^\s/]+\.(?:png|jpe?g|gif|webp|svg|heic|avif|bmp|tiff?|pdf|mp4|mov)\b", re.I)
# a date is the offer's own only when the text says so: a weekday printed with it (an event calendar's listing:
# "tuesday, march 22, 2022", "fri, mar 25, 2022"), an end marker before it ("through dec 31, 2024", "ends 9/30/2025",
# "nov 1 - dec 31, 2024"), or a review's date (a customer review quoting a deal: "11/02/2019 5 star rating"). A blog
# post's date ("by admin / september 28, 2026" above California Wild Ales' standing happy hour), a menu's print date
# ("october 9, 2026" on Proper Food's fall menu) or a copyright line is not.
_OFFER_DATE_BEFORE = re.compile(
    r"(?:\b" + _WD + r",?\s*|\b(?:through|thru|until|untill|till|til|ends?|ending|ended|expires?|expired|expiring|"
    r"valid(?:\s+(?:through|thru|until|till|to))?|good (?:through|thru|until|till)|last day(?:\s+is)?|"
    r"offer ends|runs? (?:through|thru|until|till)|now through|on)\s*:?\s*|\d\s*[-–]\s*|\bto\s+)$", re.I)
_POST_DATE_BEFORE = re.compile(r"(?:\bby\s+[\w.@-]+(?:\s+[\w.@-]+)?\s*/?|\bposted(?:\s+on)?|\bpublished(?:\s+on)?|"
                               r"\bupdated(?:\s+on)?|\blast (?:updated|modified)(?:\s+on)?|©|\bcopyright|\bwritten(?:\s+on)?)"
                               r"\s*:?\s*$", re.I)
_REVIEW_DATE_AFTER = re.compile(r"^\s*(?:\d(?:\.\d)?\s*)?(?:star|stars|★)|^\s*(?:\d+\s+)?(?:reviews?|via yelp|on yelp|"
                                r"on google|read more)\b", re.I)
_REVIEW_DATE_BEFORE = re.compile(r"(?:\bavatar\b|\breviewed\b|\breview\b|\byelp\b)[^.]{0,40}$", re.I)


_GRID = re.compile(r"\b(?P<m>" + _MON + r")\s+(?P<y>20\d\d)\s+(?:[a-z' ]{0,40}\s)?sun\s+mon\s+tue\b", re.I)


def _offer_date(win: str, m) -> bool:
    """The full date `m` (a _FULL_DATE match in win) is plainly the dated listing's own date (see _OFFER_DATE_BEFORE)."""
    before = win[max(0, m.start() - 40): m.start()]
    if _POST_DATE_BEFORE.search(before):
        return False
    if _OFFER_DATE_BEFORE.search(before):
        return True
    return bool(_REVIEW_DATE_AFTER.search(win[m.end(): m.end() + 30]) or _REVIEW_DATE_BEFORE.search(before))


def past_dated(quote: str | None, text: str, today=None) -> str | None:
    """(review of PR #46: stale event calendars, "dyke beer happy hour! tuesday, march 22, 2022", were confirmed every
    morning) The date the quote's listing is past, when every offer date (_offer_date: a calendar listing's weekday
    date, an end date, a review's date; never a file name, a URL, a post's or a menu's print date) within 300
    characters of the quote on the page is more than PAST_DAYS old and no other calendar date (a yearless "november
    24" that is not one of those days) sits there; None otherwise, or when the quote cannot be placed. Pure.
    (2026-11-23 "Retirement fails safe": 6 of 15 past_dated retirements on the first live morning were standing offers
    beside a screenshot's file name, a blog post's date or a menu's print date.)"""
    from datetime import date
    q = verify._fold(quote or "")
    words = q.split()
    pos = -1
    for i in range(max(1, len(words) - 2)):
        pos = text.find(" ".join(words[i:i + 3]))
        if pos >= 0:
            break
    if pos < 0:
        return None
    win = _FILE_TOKEN.sub(" ", text[max(0, pos - 300): pos + len(q) + 300])
    full: list = []
    # a month calendar's grid ("june 2008 ... sun mon tue wed ..."): its entries are that month's (Billie's Black)
    for m in _GRID.finditer(text[max(0, pos - 1500): pos + 1]):
        try:
            y, mo = int(m.group("y")), _MONTHS[m.group("m")[:3].lower()]
            full.append((date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)))
        except (ValueError, KeyError):
            continue
    for m in _FULL_DATE.finditer(win):
        if not _offer_date(win, m):
            continue
        try:
            if m.group("y"):
                full.append(date(int(m.group("y")), _MONTHS[m.group("m")[:3].lower()], int(m.group("d"))))
            elif m.group("y2"):
                full.append(date(int(m.group("y2")), _MONTHS[m.group("m2")[:3].lower()], int(m.group("d2"))))
            elif m.group("ye"):
                full.append(date(int(m.group("ye")), int(m.group("mo")), int(m.group("da"))))
            else:
                full.append(date(int(m.group("iy")), int(m.group("im")), int(m.group("id"))))
        except (ValueError, KeyError):
            continue
    if not full:
        return None
    today = today or datetime.now(timezone.utc).date()
    if max(full) >= today - timedelta(days=PAST_DAYS):
        return None
    for m in _MD.finditer(win):
        try:
            mo, da = _MONTHS[m.group("m")[:3].lower()], int(m.group("d"))
            if not any(abs((date(x.year, mo, da) - x).days) <= 14 for x in full):
                return None         # another calendar day sits by the quote ("date: tuesday november 24")
        except (ValueError, KeyError):
            return None
    return max(full).isoformat()


def judge_deal(deal: dict, quote: str | None, raw: str, text: str, tight: str, norm: str,
               vblocks: list[str] | None = None, fields: list[dict] | None = None) -> tuple[bool, str | None, str | None]:
    """(present, how, reason) for one stored deal on the page just read. how: quote | normalised | canonical |
    facts:<match>. reason (absent): what failed; a quote found only inside a past dated listing (past_dated) is a
    miss, 'past_dated:<date>'; (2026-11-23, op55) a match whose prices, item and day words are not together in one
    place on the page is a miss, 'not_together:<what>' (together). vblocks: the page's verdict_blocks (computed
    when not given). fields: the deal's evidence v2 (lineage.fields_for; None for a row extracted before it):
    (2026-11-23, evidence v2) a match also needs each located field's own text (price, item, days, hours,
    conditions) still on the page, else a miss 'field_changed:<field>:<text>' (lineage.check_fields). Pure."""
    ok, how, reason = _judge(deal, quote, raw, text, tight, norm)
    if ok and MATCH_LEVEL and how != "items":
        if vblocks is None:
            vblocks = page_blocks(raw)
        miss = together(deal, quote, vblocks)
        if miss == "days" and EVERY_COPY and raw and "<" in raw[:5000]:
            # (2026-12-15, bar Ella) the day line was dropped as a repeat of another copy's: read again with every
            # copy kept, so a second version of the offer keeps its own heading and day line
            miss = together(deal, quote, [canon(b) for b in watch.normalise(
                _FOOTER_TAG.sub(lambda m: f"<{m.group(1)}div", raw), verdict=True, every_copy=True)])
        if miss:
            return False, None, f"not_together:{miss}; found by {how}"
    if ok:
        past = past_dated(quote, text)
        if past:
            return False, None, f"past_dated:{past}; found by {how}"
    if ok and fields and FIELD_CHECK:
        miss = lineage.check_fields(fields, text)
        if miss:
            return False, None, f"field_changed:{miss}; found by {how}"
    return ok, how, reason


# ---- (2026-11-23, op55) "together". On the review of #54's held-out set the matcher confirmed 13 of 29 removed or
# changed offers before any verdict ran: a price check over the whole page ("$19" printed for every other sandwich), one
# price within 260 characters of one item word anywhere (facts:price_item), a 70% quote match whose one changed price
# sat in the next block. A confirmation now also needs the offer's facts in one place, as they were when it was stored
# (page_blocks: footer and every price line kept):
#   - where the saved quote's words sit (its three-word runs, read across block breaks; clusters TOGETHER_GAP blocks
#     apart), every price the quote states, inside that span or the block just after it (the block just before too,
#     when the quote starts with its price);
#   - no words of the quote on the page (a facts match): every price the quote states (else every stored item price)
#     beside one of the offer's item words (that block, the one before or the one after);
#   - MATCH_LEVEL >= 2: every weekday the quote names, in the span or up to TOGETHER_ABOVE blocks above it (where
#     headings put the days).
# A miss is only a miss: on the second, the verdict decides (sonnet). MATCH_LEVEL 0 turns it off (the rule before).
# Measured settings and the reasons for this one: docs/DECISIONS.md 2026-11-23 "Refusals back off for good ...".
MATCH_LEVEL = int(os.environ.get("ATLAS_REFRESH_MATCH_LEVEL") or 2)
# (2026-12-15, docs/DECISIONS.md "Refresh false retirements and holds") a `days` miss is read again on the page's
# blocks with every repeated block kept (watch.normalise every_copy): bar Ella's /our-menu/ prints its happy hour twice
# under the same "be happy / 4-6 mon - thurs || 4 - 7pm friday" lines, with other prices in the second copy; the day
# line was kept once, so the matching copy stood without days and the row was held on one read.
# ATLAS_TOGETHER_EVERY_COPY=0 turns it off
EVERY_COPY = _switch("ATLAS_TOGETHER_EVERY_COPY")
# (review of #61) the evidence-v2 per-field check in judge_deal; ATLAS_REFRESH_FIELD_CHECK=0 turns it off (a v2 row is
# then judged as an older row is). On by default: docs/DECISIONS.md "Review of #61" has the measurements
FIELD_CHECK = _switch("ATLAS_REFRESH_FIELD_CHECK")
# (2026-12-10, docs/DECISIONS.md "Thin pages: match the plain text, render the rest") a thin read (a script shell to
# the change checker, under watch.MIN_CHARS of hashed text) confirms the deals the full matcher still finds on it: on a
# 150-page sample of thin deal pages 171 of 258 active deals were on the plain HTML (footer, nav, JSON data), and all
# went unread every morning. ATLAS_THIN_MATCH=0 turns it off
THIN_MATCH = _switch("ATLAS_THIN_MATCH")
# (2026-12-10, docs/DECISIONS.md "Carried-deal audit") a deal on a page whose hash is unchanged is confirmed only when
# the full matcher (judge_deal) still finds it on the text just read, not on the hash alone. The hash drops footer,
# nav, iframes and repeated / moved blocks that the matcher reads, so a deal changed there was carried as confirmed
# for ever. CPU only, no model call. ATLAS_CARRY_MATCH=0 restores the hash-only carry
CARRY_MATCH = _switch("ATLAS_CARRY_MATCH")
CARRIED_VERDICT = "carried:verdict"


def matcher_how(how: str | None) -> bool:
    """The deal's last confirmation was the quote matcher's (so a full match may overrule the hash), not a model
    read's or another page's (sibling:*): quote, normalised, canonical, facts:*, items, carried, thin (the matcher on
    a thin body, THIN_MATCH). Pure."""
    h = str(how or "")
    return h in ("carried", "quote", "normalised", "canonical", "items", "thin") or h.startswith("facts:")
TOGETHER_GAP = 4
TOGETHER_ABOVE = 3
_QDAY = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)\b")
# (review of #72) the days above a span are read down from the NEAREST day heading only (a short block naming a
# weekday, no price), not from a previous day's heading higher in the window. With ATLAS_VERDICT_REPEATS an offer
# listed under several days comes back under each, and on a day-by-day list ("sat november 28th / 10am-04am / sun
# november 29th / free shot ...") the copy under Sunday found Saturday's bare heading 3 blocks up: an offer dropped
# from Saturday was still confirmed for Saturday. On the 2026-11-26 saved pages and the 11-23 / 11-24 audit pages
# (1,460 rows) it changes no decision of main or of #72. ATLAS_TOGETHER_NEAREST_DAY=0 turns it off.
NEAREST_DAY = _switch("ATLAS_TOGETHER_NEAREST_DAY")
def page_blocks(raw: str | None) -> list[str]:
    """The blocks `together` reads, in canon spelling: verdict_blocks of an HTML page, the lines of a saved visible
    text."""
    if raw and "<" in raw[:5000] and re.search(r"<(?:html|body|div|p|span|head|meta)\b", raw[:20000], re.I):
        bs = verdict_blocks(raw)
    else:
        bs = [b for b in (x.strip() for x in (raw or "").split("\n")) if b]
    return [canon(b) for b in bs]


def _has_price(p: float, s: str) -> bool:
    return p in _prices_in(s) or _bare_on(f"{p:g}", s)


def together(deal: dict, quote: str | None, blocks: list[str], level: int | None = None) -> str | None:
    """None when the offer's facts sit together on the page (see above), else what is missing: 'price:<p>' | 'days'.
    blocks: page_blocks (canon spelling). Pure."""
    level = MATCH_LEVEL if level is None else level
    q = canon(quote or "")
    qprices = sorted(_prices_in(verify._fold(quote or "")))
    days = sorted(set(_QDAY.findall(q))) if level >= 2 else []
    w = q.split()
    runs = [" ".join(w[i:i + 3]) for i in range(max(0, len(w) - 2)) if len(" ".join(w[i:i + 3])) >= 8]
    clusters: list[list[int]] = []
    for i in sorted(_flat_hits(blocks, runs)):
        if clusters and i - clusters[-1][1] <= TOGETHER_GAP:
            clusters[-1][1] = i
        else:
            clusters.append([i, i])
    price_first = bool(re.match(r"^\W*[$£€]\s?\d", q))

    def days_ok(lo, hi):
        top = max(0, lo - TOGETHER_ABOVE)
        if days and NEAREST_DAY:
            for k in range(lo - 1, top - 1, -1):
                if len(blocks[k]) <= 40 and _QDAY.search(blocks[k]) and not _prices_in(blocks[k]):
                    top = k             # the nearest day heading above: nothing above it counts
                    break
        win = " ".join(blocks[top: hi + 1])
        return all(re.search(rf"\b{d}\b", win) for d in days)

    why = None
    for lo, hi in clusters:
        span = " ".join(blocks[max(0, lo - (1 if price_first else 0)): hi + 2])
        miss = [p for p in qprices if not _has_price(p, span)]
        if miss:
            why = why or "price:" + ",".join("$" + format(p, "g") for p in miss)
            continue
        if not days_ok(lo, hi):
            why = "days"
            continue
        return None
    if clusters:
        return why
    # no words of the quote on the page (a facts match): every price beside one of the offer's item words
    words = verify._words(deal)
    prices = qprices or sorted({round(float(i["price"]), 2) for i in verify._items(deal)
                                if isinstance(i.get("price"), (int, float)) and i["price"] > 0})
    if not prices:
        return None
    for j, b in enumerate(blocks):
        if words and not any(x in b for x in words):
            continue
        near = " ".join(blocks[max(0, j - 1): j + 2])
        if all(_has_price(p, near) for p in prices) and days_ok(j, j + 1):
            return None
    return "price:" + ",".join("$" + format(p, "g") for p in prices)


def _judge(deal, quote, raw, text, tight, norm):
    q = quote or ""
    on = verify.quote_on_page(q, text, tight)
    miss = _missing_prices(q, text)
    if on and miss:     # a menu that drops the currency sign ("brunch feast 29/person"): the bare number is the price
        miss = [x for x in miss if not _bare_on(x, text)]
    if on and not miss:
        return True, "quote", None
    on2 = verify.quote_on_page(q, norm)            # the second normaliser: block text, junk lines dropped
    miss2 = _missing_prices(q, norm)
    if on2 and miss2:
        miss2 = [x for x in miss2 if not _bare_on(x, norm)]
    if on2 and not miss2:
        return True, "normalised", None
    ctext = canon(text)
    on3 = verify.quote_on_page(canon(q), ctext)    # the third: one spelling of times, days, "til", "&", "half off"
    if on3 and not [x for x in _missing_prices(q, ctext) if not _bare_on(x, ctext)]:
        return True, "canonical", None
    if _menu_items_on(deal, ctext):
        return True, "items", None
    f = verify.facts_on_page(deal, q, raw)
    if f in verify.STRONG and not miss:            # a quoted price the page no longer states is not rescued by others
        return True, f"facts:{f}", None
    why = ("price_changed:" + ",".join("$" + x for x in miss)) if miss and (on or on2 or f in verify.STRONG) else "quote_gone"
    return False, None, f"{why}; normalised={'yes' if on2 else 'no'}; facts={f or 'none'}"


# ------------------------------------------------------------------------------------------------ links
def link(con, dry_run: bool = False) -> dict:
    """Give every active venue deal its refresh link (see the module doc). Idempotent. Returns counts: deals, linked
    (refreshable), coverage_before (deals whose page page_watch already re-read), enrolled_new, enrolled_from_screen,
    blocked {reason: n}, no_link (deal ids, first 50 kept)."""
    from . import tiers
    now = store.now_iso()
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                     "COALESCE(found_by,'') != ?", (tiers.OSM_FOUND_BY,))]
    ev = store.deal_evidence(con, ids)
    venue_of = {r[0]: r[1] for r in con.execute("SELECT deal_id, venue_id FROM deals WHERE status='active' AND scope='venue'")}
    pw = {r[0]: (r[1], r[2]) for r in con.execute("SELECT url, outcome, error FROM page_watch")}
    have = {r[0]: (r[1], r[2]) for r in con.execute("SELECT deal_id, url, blocked FROM deal_refresh")}
    # (f66) a row part-way through a miss (absent / expiring) keeps its link while that page is still one of its own
    # confirmed pages: tiers.cited now prefers the most recently read page, and moving the link would wipe the miss
    # record (an expiring row would be served again as if never missed). It moves once the miss is settled.
    missing = {r[0] for r in con.execute("SELECT deal_id FROM deal_refresh WHERE verdict IN ('absent','expiring') OR "
                                         "COALESCE(misses, 0) > 0")}
    # (2026-12-06, atlas/source_page.py) a row linked to its source page (relinked in-run or by the job) stays on it
    # until that page's own read has judged it (then the read's dates make tiers.cited pick it anyway)
    from . import source_page
    # (review) also after the source page's first page-set absence (how no longer RELINK_HOW): the link stays where the
    # newest relink put it, so the row retires there on two absences, not back on the page it was moved from
    sourced = {r[0]: r[1] for r in con.execute(
        "SELECT r.deal_id, r.url FROM deal_refresh r WHERE r.how=? OR (r.url=(SELECT c.url FROM deal_change c WHERE "
        "c.old_deal_id=r.deal_id AND c.status='relinked' ORDER BY c.at DESC LIMIT 1) AND (r.verdict IN ('absent',"
        "'expiring') OR COALESCE(r.misses, 0) > 0))", (source_page.RELINK_HOW,))}
    out = {"deals": len(ids), "linked": 0, "coverage_before": 0, "enrolled_new": 0, "enrolled_from_screen": 0,
           "blocked": {}, "no_link": 0, "no_link_ids": []}
    enrol: dict[str, str] = {}
    writes: list[tuple] = []        # (2026-12-26) at the end: the national job writes beside this, and waits 90 s at most
    for did in ids:
        e = tiers.cited(ev.get(did, []))
        if not e:
            out["no_link"] += 1
            if len(out["no_link_ids"]) < 50:
                out["no_link_ids"].append(did)
            continue
        u = e["url"]
        old_u = (have.get(did) or (None,))[0]
        if did in missing and old_u and old_u != u and any(
                x.get("url") == old_u and x.get("page_confirmed") and x.get("kind") == "venue_site" for x in ev.get(did, [])):
            u = old_u
        if did in sourced and sourced[did] in pw:
            u = sourced[did]
        p = pw.get(u)
        blocked = None
        if p and p[0] != "screened_none":
            out["coverage_before"] += 1
        elif p and p[0] == "screened_none" and (p[1] or "") not in ENROL_FROM:
            blocked = p[1] or "screened_none"
        elif u not in enrol:
            enrol[u] = venue_of.get(did) or ""
            out["enrolled_from_screen" if p else "enrolled_new"] += 1
        if blocked:
            out["blocked"][blocked] = out["blocked"].get(blocked, 0) + 1
        else:
            out["linked"] += 1
        if dry_run:
            continue
        old = have.get(did)
        if not old:
            writes.append(("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at, blocked) VALUES (?,?,?,?)", (did, u, now, blocked)))
        elif old != (u, blocked):
            # another cited page: the old page's verdict says nothing about this one
            writes.append((
                        "UPDATE deal_refresh SET url=?, blocked=?, linked_at=?, verdict=CASE WHEN url=? THEN verdict END, "
                        "how=CASE WHEN url=? THEN how END, page_hash=CASE WHEN url=? THEN page_hash END, "
                        "misses=CASE WHEN url=? THEN misses ELSE 0 END, first_miss_at=CASE WHEN url=? THEN first_miss_at END, "
                        "last_miss_at=CASE WHEN url=? THEN last_miss_at END WHERE deal_id=?",
                        (u, blocked, now, u, u, u, u, u, u, did)))
    if not dry_run:
        for sql, args in writes:
            con.execute(sql, args)
        # a deal found again after the refresh expired it starts with a clean record
        con.execute("UPDATE deal_refresh SET verdict=NULL, how=NULL, misses=0, first_miss_at=NULL, last_miss_at=NULL "
                    "WHERE verdict='expired' AND deal_id IN (SELECT deal_id FROM deals WHERE status='active')")
        for u, owner in enrol.items():
            if u in pw:     # a screen verdict (no offers / nothing stored) a stored deal's page overrides
                con.execute("UPDATE page_watch SET outcome='linked', error=NULL, next_due=? WHERE url=?", (now, u))
            else:
                con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, "
                            "changes, norm_v) VALUES (?, 'venue', ?, 'linked', ?, ?, 0, 0, ?)",
                            (u, owner or None, now, DAILY_H, watch.NORM_V))
        con.commit()
    return out


def _linked(con) -> dict[str, list[dict]]:
    """{url: [deal rows with their stored quote and refresh state]} for active, refreshable linked deals."""
    out: dict[str, list[dict]] = {}
    for r in con.execute(
            "SELECT d.*, r.url AS r_url, r.verdict AS r_verdict, r.how AS r_how, r.page_hash AS r_hash, r.misses AS r_misses, "
            "r.first_miss_at AS r_first_miss, r.last_miss_at AS r_last_miss, r.verdict_at AS r_verdict_at, "
            "(SELECT e.quote FROM evidence e WHERE e.deal_id=d.deal_id AND e.url=r.url) AS r_quote "
            "FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.status='active' AND r.blocked IS NULL"):
        out.setdefault(r["r_url"], []).append(dict(r))
    return out


def served_on_verdict(con) -> set[str]:
    """(2026-12-31) Deals held as still on the page that are served all the same, on the machine readers' `serve` verdict
    (atlas/adjudicate.py), when that verdict was made on the page version we have now: an unchanged read confirms
    them. A verdict on another page, or from before the page last changed, does not count. Reads only."""
    from . import tiers
    ids = [r[0] for r in con.execute(
        "SELECT r.deal_id FROM deal_refresh r JOIN page_watch p ON p.url=r.url AND p.page_hash=r.page_hash "
        "JOIN adjudication a ON a.deal_id=r.deal_id AND a.url=r.url AND a.verdict='serve' "
        "AND a.at >= COALESCE(p.changed_at, '') WHERE r.verdict='absent' AND r.how=?", (page_set.STILL_ON_PAGE_HOW,))]
    return {d for d, t in tiers.load(con, ids).items() if t["tier"] != "unserved"}


def held_reread_cut(now: datetime) -> str:
    """A held site last read by the LLM before this is due its fortnightly re-read (half a weekly check of slack, so
    the second weekly check after a re-read is the one that re-reads)."""
    return (now - timedelta(hours=HELD_REREAD_H - HELD_CHECK_H / 2)).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------------ requested re-reads
def request_reread(con, urls, by: str, reason: str | None = None, deal_id: str | None = None) -> dict:
    """Ask the next refresh to re-read these pages with one extraction call each (page_reread; see the module doc,
    step 6). Only watched venue pages the refresh reads: a URL not in page_watch, or one a screen verdict other than
    `no_offer_stored` holds, is returned unasked. Asking again re-opens a done request. The page is marked
    needs_extract too (so the audit's and the status page's counts see it). Writes; the caller commits."""
    now = store.now_iso()
    out: dict = {"asked": 0, "not_watched": [], "screen_verdict": []}
    for u in dict.fromkeys(x for x in urls if x):
        r = con.execute("SELECT outcome, error, owner FROM page_watch WHERE url=? AND scope='venue'", (u,)).fetchone()
        if not r or not r[2]:
            out["not_watched"].append(u)
            continue
        if r[0] == "screened_none" and (r[1] or "") != "no_offer_stored":
            out["screen_verdict"].append(u)
            continue
        con.execute("INSERT INTO page_reread (url, asked_at, asked_by, reason, deal_id) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(url) DO UPDATE SET asked_at=excluded.asked_at, asked_by=excluded.asked_by, "
                    "reason=excluded.reason, deal_id=COALESCE(excluded.deal_id, page_reread.deal_id), done_at=NULL, "
                    "result=NULL, tries=0, fails=0, last_try_at=NULL, last_try=NULL, held=NULL",
                    (u, now, by, (reason or "")[:300] or None, deal_id))
        con.execute("UPDATE page_watch SET needs_extract=1 WHERE url=?", (u,))
        out["asked"] += 1
    return out


REREAD_MAX_FAILS = 3        # (review of #71) the page's own failures before an ask is closed as "gave up"


def _reread_try(con, url: str, why: str, fail: bool = False) -> None:
    """A run that did not do the ask: why. fail: the page itself failed (it answered, unreadable; its extraction
    errored): the REREAD_MAX_FAILS-th such run closes the ask (`gave up`), so a dead page is not fetched out of its
    turn every morning for ever. No room, a resting / refusing host or a skipped read is not the page's fault."""
    con.execute("UPDATE page_reread SET tries=tries+1, fails=COALESCE(fails, 0)+?, last_try_at=?, last_try=? "
                "WHERE url=? AND done_at IS NULL", (int(fail), store.now_iso(), why[:200], url))
    if fail:
        con.execute("UPDATE page_reread SET done_at=?, result='gave up after ' || fails || ' failed reads: ' || last_try "
                    "WHERE url=? AND done_at IS NULL AND fails >= ?", (store.now_iso(), url, REREAD_MAX_FAILS))


def _reread_done(con, url: str, result: str, held: list | None = None) -> None:
    con.execute("UPDATE page_reread SET tries=tries+1, done_at=?, result=?, last_try=NULL, held=? WHERE url=? AND "
                "done_at IS NULL", (store.now_iso(), result[:200], json.dumps(held) if held else None, url))


def _held_on_page(con, owner: str | None, url: str) -> dict[str, dict]:
    """(review of #71) {deal_id: terms} of the venue's rows on this page that an owner's decision holds (unserved):
    what a requested re-read is usually for (an operator unserved a row for wrong terms and asked for the re-read)."""
    if not owner:
        return {}
    from . import overrides
    ids = [r[0] for r in con.execute(
        "SELECT d.deal_id FROM deals d WHERE d.venue_id=? AND d.scope='venue' AND (d.deal_id IN (SELECT deal_id FROM "
        "deal_refresh WHERE url=?) OR d.deal_id IN (SELECT deal_id FROM evidence WHERE url=?))", (owner, url, url))]
    held = overrides.in_force(con, ids)
    out = {}
    for did in held:
        r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        if r:
            out[did] = {k: v for k, v in _terms(dict(r)).items() if k != "quote"}
    return out


def _held_after(con, before: dict[str, dict], new_ids: set[str]) -> list[dict]:
    """What the re-read did to the held rows: [{deal_id, changed (its stored terms differ now)}] plus any new row that
    took over a held row's decision (overrides.on_upsert: the same page line under another id)."""
    from . import overrides
    out = []
    for did, terms in before.items():
        r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        now = {k: v for k, v in _terms(dict(r)).items() if k != "quote"} if r else None
        out.append({"deal_id": did, "changed": now != terms})
    if before and new_ids:
        force = overrides.in_force(con, [i for i in new_ids if i not in before])
        for did in force:
            src = con.execute("SELECT inherited_from FROM deal_override WHERE deal_id=? ORDER BY change_id DESC LIMIT 1",
                              (did,)).fetchone()
            if src and src[0] in before:
                out.append({"deal_id": did, "changed": True, "inherited_from": src[0]})
    return out


def rereads_pending(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT url FROM page_reread WHERE done_at IS NULL")}


def targets(con, due_only: bool = True, now: datetime | None = None) -> list[dict]:
    """Pages to read this run: every enrolled or linked venue page (due by its next_due within RUN_H, or all; one
    that rests after a refusal not before it is due: asked in its rest it would wait another), most overdue first,
    with a head start (DEAL_HEAD_START_D) for one that carries an active deal or waits for its extraction; then the
    held no_offer_stored sites whose weekly hash check or fortnightly LLM re-read is due (re-reads capped at
    HELD_REREAD_CAP a run: a site past the cap waits for a later run). Pages with a requested re-read (page_reread)
    come first, due or not, marked `forced`."""
    now = now or datetime.now(timezone.utc)
    until = (now + timedelta(hours=RUN_H)).isoformat(timespec="seconds")
    pages = [dict(r) for r in con.execute(
        "SELECT url, owner, next_due FROM page_watch WHERE scope='venue' AND outcome != 'screened_none' AND owner IS NOT NULL "
        + ("AND (COALESCE(next_due, '') <= ? OR next_due <= ? AND outcome NOT IN ('refused', 'skipped')) " if due_only
           else "") + "ORDER BY julianday(next_due) - "
        f"{DEAL_HEAD_START_D} * (COALESCE(needs_extract, 0) OR EXISTS (SELECT 1 FROM deal_refresh r JOIN deals d "
        "USING(deal_id) WHERE r.url=page_watch.url AND d.status='active'))",
        (now.isoformat(timespec="seconds"), until) if due_only else ())]
    cut = (now - timedelta(hours=HELD_CHECK_H)).isoformat(timespec="seconds")
    rcut = held_reread_cut(now)
    held, n_reread = [], 0
    for r in con.execute(
            "SELECT url, owner, next_due, (checked_at IS NOT NULL AND COALESCE(extracted_at, checked_at) <= ?) AS reread "
            "FROM page_watch WHERE outcome='screened_none' AND error='no_offer_stored' AND owner IS NOT NULL AND "
            f"(checked_at IS NULL OR {HELD_TRIED_SQL} <= ? OR COALESCE(extracted_at, checked_at) <= ?) "
            "ORDER BY COALESCE(checked_at, ''), url", (rcut, cut, rcut)):
        p = dict(r)
        p["reread"] = bool(p["reread"])
        if p["reread"]:
            if HELD_REREAD_CAP is not None and n_reread >= HELD_REREAD_CAP:
                continue                    # past this run's cap: not read now, due again at the next run
            n_reread += 1
        held.append(p)
    asked = sorted(rereads_pending(con))
    forced = []
    for i in range(0, len(asked), 500):
        q = asked[i:i + 500]
        forced += [{"url": r[0], "owner": r[1], "next_due": r[2], "scope": "venue", "held": r[3] == "screened_none",
                    "reread": False, "forced": True}
                   for r in con.execute(f"SELECT url, owner, next_due, outcome FROM page_watch WHERE url IN "
                                        f"({','.join('?' * len(q))}) AND scope='venue' AND owner IS NOT NULL AND "
                                        "(outcome != 'screened_none' OR error='no_offer_stored') ORDER BY url", q)]
    have = {p["url"] for p in forced}
    return (forced + [{**p, "scope": "venue", "held": False, "reread": False} for p in pages if p["url"] not in have] +
            [{**p, "scope": "venue", "held": True} for p in held if p["url"] not in have])


# ------------------------------------------------------------------------------------------------ the job
def lock_beat(con, key: str = "refresh:lock") -> None:
    """(2026-11-27) Keep this process's lock fresh: a run with no wall is never mistaken for a crashed one."""
    r = con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    try:
        if r and json.loads(r[0]).get("pid") == os.getpid():
            con.execute("UPDATE meta SET v=? WHERE k=?", (json.dumps({**json.loads(r[0]), "at": store.now_iso()}), key))
            con.commit()
    except (ValueError, TypeError, AttributeError):
        pass


LOCK_KEY = "refresh:lock"
WANT_KEY = "refresh:want"    # (review of #84) a job waiting for a catch-up write window: catch-up yields between pages
LOCK_BEAT_S = 60.0           # LockBeat: the holder's heartbeat


def lock_holder(con) -> dict | None:
    r = con.execute("SELECT v FROM meta WHERE k=?", (LOCK_KEY,)).fetchone()
    try:
        return json.loads(r[0]) if r else None
    except (ValueError, TypeError):
        return {}


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError, OSError):
        return True
    return True


def _clear_dead_holder(con) -> None:
    """(review of #84) A lock whose process is gone (this machine runs every job) is a crashed job's: removed."""
    h = lock_holder(con)
    if h and h.get("pid") and not _pid_alive(h["pid"]):
        con.execute("DELETE FROM meta WHERE k=? AND v=?", (LOCK_KEY, json.dumps(h)))
        con.commit()


def take_lock(con, wait_s: float | None = None, by: str | None = None) -> bool:
    """refresh:lock for a refresh (or the audit, a hand rescreen, rolling-rebuild: `by`). A catch-up (atlas/catchup.py)
    holds it only while it writes one batch: a job that finds it so asks it to yield (meta refresh:want; catch-up stops
    after the page it is writing) and waits for it, up to wait_s (default 15 min), instead of giving up. A lock held
    by a process that is gone is taken over at once; any other holder: False."""
    deadline = time.monotonic() + (900.0 if wait_s is None else wait_s)
    wanted = None
    try:
        while True:
            _clear_dead_holder(con)
            if watch._lock(con, LOCK_KEY, stale_s=LOCK_STALE_S, by=by):
                return True
            h = lock_holder(con) or {}
            if h.get("by") != "catch-up" or time.monotonic() > deadline:
                return False
            if wanted is None:
                wanted = json.dumps({"pid": os.getpid(), "at": store.now_iso()})
                con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (WANT_KEY, wanted))
                con.commit()
            time.sleep(0.5)
    finally:
        if wanted is not None:
            con.execute("DELETE FROM meta WHERE k=? AND v=?", (WANT_KEY, wanted))
            con.commit()


def release_lock(con) -> None:
    """Remove refresh:lock if this process holds it (never another job's)."""
    h = lock_holder(con)
    if h is not None and (not h or h.get("pid") == os.getpid()):
        con.execute("DELETE FROM meta WHERE k=?", (LOCK_KEY,))
    con.commit()


class LockBeat:
    """(review of #84) Keeps this process's refresh:lock fresh every LOCK_BEAT_S from a thread of its own (its own
    connection), whatever the job is doing: a run with no wall is never taken for a crashed one, and a crashed one
    goes stale after LOCK_STALE_S."""

    def __init__(self, key: str = LOCK_KEY, every: float = LOCK_BEAT_S):
        import threading
        self.key, self.every, self.stop = key, every, threading.Event()
        self.th = threading.Thread(target=self._loop, daemon=True, name="refresh-lock-beat")

    def _loop(self):
        import sqlite3
        while not self.stop.wait(self.every):
            try:
                c = sqlite3.connect(str(store.DB), timeout=15)
                try:
                    r = c.execute("SELECT v FROM meta WHERE k=?", (self.key,)).fetchone()
                    v = json.loads(r[0]) if r else None
                    if v and v.get("pid") == os.getpid():
                        c.execute("UPDATE meta SET v=? WHERE k=? AND v=?",
                                  (json.dumps({**v, "at": store.now_iso()}), self.key, r[0]))
                        c.commit()
                finally:
                    c.close()
            except Exception:  # noqa: BLE001 - a missed beat; the next one comes in LOCK_BEAT_S
                pass

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.th.join(timeout=5)
        return False


from contextlib import contextmanager  # noqa: E402


@contextmanager
def held_lock(con, by: str | None = None, wait_s: float | None = None):
    """`with held_lock(con, by) as ok:` refresh:lock taken (take_lock), kept fresh (LockBeat) and released (own lock
    only). ok False: another job holds it."""
    if not take_lock(con, wait_s=wait_s, by=by):
        yield False
        return
    try:
        with LockBeat():
            yield True
    finally:
        release_lock(con)


def run(due_only: bool = True, extract: bool = True, usd: float = RUN_USD, max_run_s: float = MAX_RUN_S,
        dry_run: bool = False, report: str | None = None, save_pages: str | None = None,
        identity_cap: int | None = None,
        page_set_max: int | None = None) -> dict:
    """One morning run (see the module doc). dry_run: link counts and due pages only (no network, no writes).
    report: JSON lines of every deal found absent or expired (deal, page, quote, reason). save_pages: a SQLite file of
    the visible text of pages where a deal was absent (for hand reading). Returns the run summary (also meta
    refresh:last). identity_cap: identity page requests this run (site_pages.RUN_CAP; 0: none)."""
    con = store.connect()
    # (2026-12-15, review of #268) the PDFs filled rows are checked against are read up to verify.MENU_PDF_MAX_BYTES
    from . import menu_pdf as _menu_pdf
    verify.MENU_PDF_URLS = _menu_pdf.menu_pdf_urls(con)
    if dry_run:
        lk = link(con, dry_run=True)
        return {"dry_run": True, "link": lk, "due": len(targets(con, due_only))}
    with held_lock(con) as ok, store.patient(con):
        if not ok:
            return {"error": "another refresh is running (meta refresh:lock)"}
        return _run(con, due_only, extract, usd, max_run_s, report, save_pages,
                    site_pages.RUN_CAP if identity_cap is None else identity_cap,
                    page_set.max_pages(con) if page_set_max is None else page_set_max)


def _run(con, due_only, extract, usd, max_run_s, report, save_pages,
         identity_cap: int = site_pages.RUN_CAP, page_set_max: int | None = None) -> dict:
    from .. import livefetch as lf
    from . import discover, jobs, tiers
    t_start = time.monotonic()
    started = store.now_iso()
    for d in lf.STATS.values():
        d.clear()
    res: dict = {"started": started, "link": link(con)}
    tg = targets(con, due_only)
    linked = _linked(con)
    on_verdict = served_on_verdict(con)
    for d in (d for ds in linked.values() for d in ds):
        d["_on_verdict"] = d["deal_id"] in on_verdict
    prevs = {t["url"]: watch._row(con, t["url"]) or {} for t in tg}
    skip = watch.rest_skip(con)
    res.update(pages_targeted=len(tg), pages=0, left_due=0, capped=0, outcomes={}, status={}, conditional=0,
               not_modified=0, bytes=0, validators_saved=0,
               deals={"confirmed": {}, "absent_first": 0, "absent_again": 0, "expired": 0, "unread": 0, "pages_with_deals": 0},
               triggers={"pages_changed": 0, "before": 0, "after": 0, "dropped": {}, "pending_retry": 0},
               held={"checked": 0, "baseline": 0, "changed": 0, "triggers": 0, "enrolled": 0, "reread": 0,
                     "reread_no_offer_block": 0},
               subpages={"enrolled": 0, "read": 0},
               identity={"saved_from_watch": 0},
               rereads={"asked": sum(1 for t in tg if t.get("forced")), "queued": 0, "done": 0, "unreadable": 0,
                        "not_done": 0, "held_changed": 0},
               calls=0, cost_usd=0.0, n_stored=0, extract_failed=0, extract_skipped=None,
               _sub_new=[], _sub_room=[SUBPAGE_RUN_CAP], _rolling=[])
    # (2026-11-24, op59) the pages of venues with a deal that may reach the gate this run (one miss already): kept
    # (zlib) as read, so the gate can look for the offer on the venue's other pages without asking for them again
    res["_sib_owners"] = sib_owners(con) if SIBLINGS else set()
    res["_sib_sites"] = sib_sites(con) if SIBLINGS and siblings.OTHER_RECORDS else set()
    res["_sib_pages"] = {}
    res["_dead"] = []           # (review of #72) rows whose cited page is persistently dead: handled after the fetch
    rep = open(report, "a") if report else None
    pc = None
    if save_pages:
        import sqlite3
        pc = sqlite3.connect(save_pages)
        pc.execute("CREATE TABLE IF NOT EXISTS page (url TEXT PRIMARY KEY, text TEXT, blocks TEXT, at TEXT)")
    waited: list[dict] = []          # pages our own queue held back (nothing sent): tried once more at the end
    queue: list[tuple] = []          # (target, text for extraction, second-miss deals waiting on it or None, raw page)
    now_dt = datetime.now(timezone.utc)

    def item(t):
        p = prevs[t["url"]]
        full = int(p.get("checks") or 0) % watch.FULL_EVERY == watch.FULL_EVERY - 1
        # a deal not found on this very page version needs the body: no conditional request
        if any(not (d["_on_verdict"] or d["r_verdict"] == "present" and d["r_hash"] and d["r_hash"] == p.get("page_hash"))
               for d in linked.get(t["url"], [])):
            full = True
        if p.get("needs_extract") or (not p.get("blocks") and not t["held"]) or t.get("reread") or t.get("forced"):
            full = True
        if not full and (p.get("etag") or p.get("last_modified")):
            res["conditional"] += 1
        return {"url": t["url"], "etag": None if full else p.get("etag"),
                "last_modified": None if full else p.get("last_modified")}

    def read(chunk):
        if lf.PACE_LOST:
            raise RuntimeError("the shared pace file cannot be used: no page is read")
        lock_beat(con)
        got = watch.fetch([item(t) for t in chunk], skip=skip)
        if render.ON:
            # (2026-12-10, atlas/render.py) a page that carries a stored deal and answered 200 with a script shell is
            # rendered once in headless Chromium (robots.txt per request, our User-Agent, the host's pace) and read
            # as rendered: its deals can be confirmed instead of going unread every morning
            # (only where the plain body lacks a stored quote: THIN_MATCH confirms the others from it)
            want = {t["url"] for t in chunk if linked.get(t["url"]) and not t["held"]}
            render.upgrade(got, want, res, quotes={u: [d.get("r_quote") or "" for d in linked[u]] for u in want})
        for i in range(0, len(chunk), WRITE_SLICE):
            lock_beat(con)
            write(chunk[i:i + WRITE_SLICE], got)

    def write(chunk, got):
        for t in chunk:
            g = got.get(t["url"]) or {"status": 0, "error": "not fetched", "skipped": True}
            if g.get("own_wait") and not t.get("waited"):
                waited.append({**t, "waited": True})
                continue
            if g.get("capped") or g.get("own_wait"):
                res["capped"] += 1
                res["left_due"] += 1
                continue                         # never sent: stays due, its state untouched
            res["pages"] += 1
            _page(con, t, g, prevs[t["url"]], linked.get(t["url"], []), res, queue, rep, pc, tiers)
        # (2026-12-07, "Venue page store", switch ATLAS_PAGE_STORE) every page read, its visible text kept (after
        # _page, so a 304 is checked against the version page_watch now has)
        res["page_store"] = res.get("page_store", 0) + page_store.keep_fetched(
            con, {t["url"]: got.get(t["url"]) for t in chunk}, "refresh", {t["url"]: t.get("owner") for t in chunk},
            watch_now=True)
        con.commit()

    size = max(SLICE, FETCH_SLICE) if max_run_s == float("inf") else SLICE      # a wall is checked between slices
    for i in range(0, len(tg), size):
        if time.monotonic() - t_start > max_run_s:
            res["left_due"] += len(tg) - i
            break
        read(tg[i:i + size])
    # happy-hour / specials pages enrolled during this run's reads: read now, so an offer that moved there is seen
    # the same morning (the run's ceilings apply; a page not read stays due for the next run)
    new_sub = res.pop("_sub_new")
    res.pop("_sub_room")
    for i in range(0, len(new_sub), SLICE):
        if time.monotonic() - t_start > max_run_s:
            res["left_due"] += len(new_sub) - i
            break
        chunk = [{"url": u, "owner": o, "next_due": None, "scope": "venue", "held": False, "reread": False, "sub": True}
                 for u, o in new_sub[i:i + SLICE]]
        for t in chunk:
            prevs[t["url"]] = watch._row(con, t["url"]) or {}
        res["pages_targeted"] += len(chunk)
        res["subpages"]["read"] += len(chunk)
        read(chunk)
    for i in range(0, len(waited), SLICE):
        if time.monotonic() - t_start > max_run_s:
            res["left_due"] += len(waited) - i
            break
        read(waited[i:i + SLICE])
    res["fetch_wall_s"] = round(time.monotonic() - t_start, 1)
    if PAGE_RAW != "0":
        # (2026-11-27, "Pacing limits removed") every page queued for a model reading this run, and every rolling list
        # read, as it was read: what this run does not reach (an operator's cap, a failed call, a crash) `jobs catch-up`
        # reads from here with no second request to the site
        # (review of #84) read_at is the read's time: catch-up's rolling step reads a list only on the day (the venue's
        # local day) it was read, and orders its backlog by it
        at = store.now_iso()
        for q in queue:
            page_set.save_raw(con, q[0]["url"], q[0].get("owner"), q[3], (q[4] or {}).get("page_hash"), at)
        for _roll, _raw in res.get("_rolling") or ():
            page_set.save_raw(con, _roll["url"], _roll.get("owner"), _raw, None, at)
        con.commit()
    # (2026-11-24, op59) the pages read this run of venues whose deals may reach the gate: a "gone" verdict is checked
    # against the venue's other pages of the same site before it retires anything (sibling_gate)
    sib_pages = res.pop("_sib_pages")
    res.pop("_sib_owners")
    res.pop("_sib_sites")
    def sib_fetch(items):
        con.commit()            # (2026-12-26) never a write lock held across a request or a model call
        g = watch.fetch(items, skip=skip)
        page_store.keep_fetched(con, g, "refresh_sibling")       # (2026-12-07) the sibling pages read, kept too
        return g
    sib_state = sib_fetch_state()       # (review of #65) the caps are per venue and per run, across all its pages
    dead_rows = res.pop("_dead")
    if dead_rows:
        dead_page_gate(con, dead_rows, sib_pages, res, rep, tiers, sib_fetch, t_start + max_run_s, sib_state)
        con.commit()
    if dead_pages.ON:
        # (2026-11-27, after #78) a row held for a dead cited page whose quote, word for word, is on a live page of the
        # same site read within 7 days is cited there from now on (atlas/dead_pages.py; store only, after the reads)
        try:
            rp = dead_pages.repoint(con, apply=True)
            res["repoint_dead"] = {k: rp[k] for k in ("held_dead", "repointed", "left")}
        except Exception as ex:  # noqa: BLE001 - a refinement: the rows stay held
            con.rollback()
            res["repoint_dead"] = {"error": f"{type(ex).__name__}: {str(ex)[:160]}"}
    # extraction: new offer blocks, and the second-miss gate's re-reads, under the run's and upkeep's ceilings
    done = 0

    guard = modelpool.Guard()

    def room(start: bool = True) -> str | None:
        if guard.room():
            # (2026-11-27) the runaway stop instead of a spend cap: consecutive failed / malformed model answers
            return guard.room()
        if res["cost_usd"] >= usd:
            return f"run limit ${usd:.2f} reached"
        if time.monotonic() - t_start > max_run_s:
            # (review of #49) no call starts after the run's wall either: the morning job's 90-minute stop held
            # for fetching only, and a subpage catch-up adds up to SUBPAGE_RUN_CAP first-read calls (~7 s each).
            # The queue is in read order (changed pages first, new subpages last); a page not extracted stays
            # needs_extract and is sent on its next read
            return f"run wall {max_run_s:.0f} s reached"
        return jobs.upkeep_room(con, start=start)

    # (2026-11-27, rolling specials; atlas/rolling.py) the day-by-day specials lists read this run: their offers
    # written from the page's own structure (a model call only for an entry never read on its site)
    rolls = res.pop("_rolling")
    if rolls:
        def spend(c):
            res["cost_usd"] += c
            jobs.record_upkeep_spend(con, "refresh", c)
        res["rolling"] = rolling.run(con, rolls, room=room, spend=spend, extract=extract)
        res["calls"] += res["rolling"]["calls"]
        con.commit()
    # requested re-reads first, so the run's caps never leave an ask behind an automatic trigger (stable otherwise)
    queue.sort(key=lambda q: not q[0].get("forced"))
    if not extract:
        for q in queue:
            if q[0].get("forced"):
                _reread_try(con, q[0]["url"], "no extraction this run (--no-extract)")
                res["rereads"]["not_done"] += 1
    def spend_one(c):
        res["cost_usd"] += c
        jobs.record_upkeep_spend(con, "refresh", c)

    # (2026-11-27, "Pacing limits removed") the model calls of the queued page-set reads and snippet extractions are
    # made first, modelpool.workers() at once (atlas/modelpool.py; no fetch among them, so no host sees a faster
    # rate); the loop below then writes each page in order, exactly as before, from the answers already in hand
    pre = _prefetch(con, queue, room, page_set_max, guard) if extract and queue else {}
    if extract and queue:
        for qi, (t, text, pending, raw, gate) in enumerate(queue):
            lock_beat(con)
            why = room()
            if why:
                res["extract_skipped"] = why
                for q in queue[qi:]:
                    if q[0].get("forced"):
                        _reread_try(con, q[0]["url"], f"no room: {why}")
                        res["rereads"]["not_done"] += 1
                break
            done += 1
            if gate and gate.get("page_set") and page_set_max is not None and \
                    res.get("page_set", {}).get("pages", 0) >= page_set_max:
                # (review of #81) past the run's page-set cap (--page-set-max / ATLAS_PAGE_SET_MAX): not read, nothing
                # held or retired for it; the page keeps needs_extract and is sent again next run
                ps = res.setdefault("page_set", {})
                ps["capped"] = ps.get("capped", 0) + 1
                con.execute("UPDATE page_watch SET needs_extract=1 WHERE url=?", (t["url"],))
                if t.get("forced"):
                    _reread_try(con, t["url"], f"page-set cap {page_set_max} reached this run")
                    res["rereads"]["not_done"] += 1
                continue
            if gate and gate.get("page_set"):
                po = _page_set_read(con, t, raw, gate, res, rep, tiers, room, spend_one, sib_pages,
                                    asker=pre.get(qi, {}).get("asker"))
                _guard_note(guard, po)
                con.commit()
                continue
            v = con.execute("SELECT * FROM venues WHERE venue_id=?", (t["owner"],)).fetchone()
            if not v:
                if t.get("forced"):
                    _reread_try(con, t["url"], "the page's venue is not in the graph", fail=True)
                    res["rereads"]["not_done"] += 1
                if pending:
                    settle(con, pending, None, res, rep)
                continue
            local = discover._local_today(v["lat"], v["lon"])
            n, ids = 0, set()
            held = _held_on_page(con, t["owner"], t["url"]) if t.get("forced") else {}
            if text:
                sn = {"venue": dict(v), "venue_id": v["venue_id"], "url": t["url"], "text": text}
                # (2026-11-27) the venue is on file: its area name offline (cached label or the map), never a lookup
                if qi in pre and "rows" in pre[qi]:
                    rows, meta = pre[qi]["rows"]
                else:
                    rows, meta = discover._extract_rows([sn], discover._area_label(v["lat"], v["lon"], network=False),
                                                        local, "refresh")
                (guard.fail(meta.get("error")) if meta.get("error") else guard.ok())
                res["calls"] += 1
                cost = float(meta.get("cost_usd") or 0)
                res["cost_usd"] += cost
                jobs.record_upkeep_spend(con, "refresh", cost)
                if meta.get("error"):
                    res["extract_failed"] += 1       # stays needs_extract: retried next run
                    if t.get("forced"):
                        _reread_try(con, t["url"], f"extraction error: {meta.get('error')}", fail=True)
                        res["rereads"]["not_done"] += 1
                    if pending:
                        settle(con, pending, None, res, rep)    # no verdict from the re-read: nothing is retired
                    con.commit()
                    continue
                if rows:
                    if raw:     # ingest confirms each row on its page: the text this run just read, not a second request
                        lf.CACHE.put(lf.Page(t["url"], 200, t["url"], raw, time.time(), 0.0, content_type="text/html"))
                    con.commit()
                    ing = discover.ingest("refresh", rows, scope="venue", today=local.strftime("%Y-%m-%d"),
                                          centre=(v["lat"], v["lon"]), expire=False, capture=False)
                    n = int(ing.get("n_stored") or 0)
                    ids = set(ing.get("deal_ids") or ())
                    res["n_stored"] += n
                watch.mark_extracted(con, t["url"])
                if t.get("forced"):          # before any verdict below, which may ask for the page again
                    hd = _held_after(con, held, ids)
                    _reread_done(con, t["url"], f"extracted: {len(rows or [])} rows, {n} stored", hd)
                    res["rereads"]["held_changed"] += sum(1 for h in hd if h["changed"])
                    res["rereads"]["done"] += 1
                if t["held"] and n:                  # the site now posts an offer we store: an enrolled offer page
                    con.execute("UPDATE page_watch SET outcome='linked', error=NULL, next_due=? WHERE url=?",
                                (store.now_iso(), t["url"]))
                    res["held"]["enrolled"] += 1
            if pending:
                # (2026-11-23 "Retirement fails safe") the deals the re-read did not store again are retired only on
                # an explicit verdict on the page text just read; no room for the call -> they wait (no verdict)
                # (review of #54) the deals it did store again are asked too, as now stored: on the first live
                # morning's pages the re-read stored 4 offers again from a 2022 and a 2024 event calendar and from two
                # customer reviews, and each was confirmed. For them only "gone" retires (settle)
                rest = [p for p in pending if p["deal_id"] not in ids]
                again = [p for p in pending if p["deal_id"] in ids]
                verdicts = None
                if pending and gate and not room():
                    con.commit()
                    asked = [p["row"] for p in rest] + [_stored_row(con, p) for p in again]
                    verdicts, vm = ask_verdicts(dict(v), t["url"], asked, gate["text"], gate["kind"], local)
                    (guard.ok() if verdicts is not None else guard.fail(vm.get("error") or "no verdict"))
                    res["calls"] += 1
                    res["verdict_calls"] = res.get("verdict_calls", 0) + 1
                    cost = float(vm.get("cost_usd") or 0)
                    res["cost_usd"] += cost
                    jobs.record_upkeep_spend(con, "refresh", cost)
                    if verdicts is None:
                        res["verdict_failed"] = res.get("verdict_failed", 0) + 1
                if verdicts and SIBLINGS:
                    # (2026-11-24, op59) a "gone" on this page is checked against the venue's other pages of the site
                    # first: found there -> kept and cited there
                    # (2026-11-27) a "changed" too, before any replacement is built: on 2026-11-27 5 of the 14 wrong
                    # retirements were "changed" verdicts on a page that dropped or re-laid-out the offer while the
                    # venue's own event / menu page still stated it as stored (Mavericks, Las Fuentes x2, Millie's,
                    # Arthouse). A row the re-read stored again is retired only on "gone" (settle), so only that
                    # verdict sends it here
                    at_risk = [p for p in pending if (verdicts.get(p["deal_id"]) or {}).get("verdict") in
                               (("gone",) if p["deal_id"] in ids else RETIRE_VERDICTS)]
                    for p in at_risk:
                        p["_verdict"] = verdicts[p["deal_id"]].get("verdict")
                    if at_risk:
                        kept_ids = sibling_gate(con, t, raw, at_risk, sib_pages, res, rep, tiers, fetch=sib_fetch,
                                                deadline=t_start + max_run_s, today=local.date(), state=sib_state)
                        pending = [p for p in pending if p["deal_id"] not in kept_ids]
                        rest = [p for p in rest if p["deal_id"] not in kept_ids]
                settle(con, pending, ids, res, rep, verdicts, gate)
            con.commit()
    elif queue:
        res["extract_skipped"] = "extraction off"
    for _t, _text, pending, _raw, _gate in queue[done:]:
        if pending:                              # the re-read did not run: the deal waits for the next run's gate
            settle(con, pending, None, res, rep)
    con.commit()
    # (2026-11-23 "Site identity pages") last, inside the same wall and network caps: the home page (and one linked
    # contact page) of tier sites that no watched page covers, at most identity_cap requests (no LLM)
    if identity_cap > 0:
        res["identity"].update(site_pages.enrol(con))
        con.commit()
        res["identity"].update(site_pages.read_due(con, skip, t_start + max_run_s, cap=identity_cap))
    res["cost_usd"] = round(res["cost_usd"], 4)
    res["requests"] = sum((lf.STATS.get("net") or {}).values())
    res["refusals"] = sum((lf.STATS.get("refused") or {}).values())
    res["wall_s"] = round(time.monotonic() - t_start, 1)
    res["finished"] = store.now_iso()
    if rep:
        rep.close()
    if pc:
        pc.commit()
        pc.close()
    # (2026-11-26) the rescreen of no-offer sites (atlas/rescreen.py): a slice of the screen's `no_offers` sites read
    # again, oldest first, with its own request, wall and spend bounds (not this run's), counted apart from the
    # refresh's own numbers above. Off unless ATLAS_RESCREEN=1
    from . import rescreen
    if rescreen.enabled():
        try:
            # --no-extract: pre-checks only
            res["rescreen"] = rescreen.run(con, skip=skip, extract=extract)
        except Exception as ex:  # noqa: BLE001 - the refresh's own work is written; the rescreen resumes next run
            res["rescreen"] = {"error": f"{type(ex).__name__}: {str(ex)[:160]}"}
    # (review of #58) the owner's decisions hold over whatever this run re-activated or re-tiered (overrides.reapply:
    # status and tier only, idempotent, no fetch)
    from . import overrides
    res["owner_overrides"] = overrides.reapply(con, commit=False)
    # (review of #84) stored bodies catch-up can no longer use (superseded, or the page not confirmed for 72 h)
    try:
        res["page_raw_pruned"] = page_set.prune_raw(con)
    except Exception as ex:  # noqa: BLE001 - housekeep prunes too
        res["page_raw_pruned"] = f"{type(ex).__name__}: {str(ex)[:80]}"
    # (2026-12-07, "Venue page store") texts not read for page_store.RETAIN_D days (also with the switch off)
    try:
        res["page_store_pruned"] = page_store.prune(con)
    except Exception as ex:  # noqa: BLE001 - housekeep prunes too
        res["page_store_pruned"] = f"{type(ex).__name__}: {str(ex)[:80]}"
    keep = {k: v for k, v in res.items() if k != "link"}
    keep["link"] = {k: v for k, v in res["link"].items() if k != "no_link_ids"}
    con.execute("INSERT OR REPLACE INTO meta VALUES ('refresh:last', ?)", (json.dumps(keep, default=str),))
    con.commit()
    return res


def _guard_note(guard, out: dict | None) -> None:
    """A page-set read's outcome for the run's failure guard: an answer used -> ok; an error from the model or a
    malformed answer -> a failure; a read that never asked (no room, too long, empty page, no venue) -> nothing."""
    if not out:
        return
    err = str(out.get("error") or "")
    if not err:
        guard.ok()
    elif not err.startswith(("no room", "too_long", "empty page", "page set: the page's venue")):
        guard.fail(err)


def _prefetch(con, queue: list, room, page_set_max, guard) -> dict:
    """{queue index: {"asker": replaying asker} | {"rows": (rows, meta)}}: the model answers of the queue's page-set
    reads and snippet extractions, made modelpool.workers() at once before the queue is written. A page-set read's
    asker replays each part's answer when read_page asks it (a part the page no longer has asks the model again).
    Nothing here writes or fetches. Only the first page_set_max page-set reads (an operator's cap) are asked."""
    from . import discover
    if modelpool.workers() <= 1:
        return {}
    jobs_ = []
    n_ps = 0
    for qi, (t, text, pending, raw, gate) in enumerate(queue):
        v = con.execute("SELECT * FROM venues WHERE venue_id=?", (t.get("owner"),)).fetchone() if t.get("owner") else None
        if not v:
            continue
        local = discover._local_today(v["lat"], v["lon"])
        if gate and gate.get("page_set"):
            if page_set_max is not None and n_ps >= page_set_max:
                continue
            n_ps += 1
            if not raw:
                continue
            skip = set(gate.get("skip") or ())
            rows = [r for r in page_set.page_rows(con, t["url"]) if r["deal_id"] not in skip]
            keep = [r.get("r_quote") for r in rows if r.get("status") == "active"]
            jobs_.append((qi, "ps", (dict(v), t["url"], page_set.page_blocks(raw), local, keep)))
        elif text:
            sn = {"venue": dict(v), "venue_id": v["venue_id"], "url": t["url"], "text": text}
            jobs_.append((qi, "sn", ([sn], discover._area_label(v["lat"], v["lon"], network=False), local)))

    def one(job):
        qi, kind, args = job
        if kind == "sn":
            return {"rows": discover._extract_rows(*args, "refresh")}
        venue, url, blocks, local, keep = args
        cache = page_set.recording_asker()
        page_set.read(venue, url, blocks, local, keep, asker=cache)
        return {"asker": cache.replay}

    got = modelpool.map_calls(one, jobs_, guard=guard, before=lambda _j: room(start=False))
    out = {}
    for (qi, _k, _a), r in zip(jobs_, got):
        if isinstance(r, dict):
            out[qi] = r
    return out


def _page_set_read(con, t: dict, raw: str | None, gate: dict, res: dict, rep, tiers, room, spend, sib_pages,
                   asker=None, seen_at: str | None = None) -> dict | None:
    """(2026-11-27, atlas/page_set.py) One queued page-set read: the whole page as one set, reconciled against its
    stored rows. Nothing decided (an error, too long, no room) -> the page keeps needs_extract (sent again next run)
    and a requested re-read stays open. Writes; the caller commits. seen_at (review of #84; catch-up): when the body
    was last confirmed on the site; the decision is dated then, not now, so an absence (and the two-absence gap)
    rests on what the site showed at that time."""
    from . import discover
    ps = res.setdefault("page_set", {})
    for k in ("pages", "calls", "decided", "failed", "too_long"):
        ps.setdefault(k, 0)
    ps["pages"] += 1
    v = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (t.get("owner"),)).fetchone()
    if not v or not raw:
        ps["failed"] += 1
        if t.get("forced"):
            _reread_try(con, t["url"], "page set: the page's venue is not in the graph", fail=True)
            res["rereads"]["not_done"] += 1
        return {"error": "page set: the page's venue is not in the graph"}
    local = discover._local_today(v["lat"], v["lon"])
    out = page_set.read_page(con, t, raw, today_dt=local, now=seen_at or store.now_iso(), page_hash=gate.get("page_hash"),
                             res=res, rep=rep, tiers=tiers, room=room, spend=spend, run_pages=sib_pages,
                             skip_ids=gate.get("skip") or (), asker=asker)
    meta = out["read"]
    res["calls"] += meta.get("calls") or 0
    ps["calls"] += meta.get("calls") or 0
    if meta.get("parts", 0) > 1:
        ps["sectioned"] = ps.get("sectioned", 0) + 1
    if out.get("error"):
        ps["failed"] += 1
        ps["too_long"] += bool(meta.get("too_long"))
        errs = ps.setdefault("errors", {})
        k = str(out["error"]).split(":")[0][:40]
        errs[k] = errs.get(k, 0) + 1
        con.execute("UPDATE page_watch SET needs_extract=1 WHERE url=?", (t["url"],))
        if t.get("forced"):
            _reread_try(con, t["url"], f"page set: {out['error']}", fail=not str(out["error"]).startswith("no room"))
            res["rereads"]["not_done"] += 1
        return out
    ps["decided"] += 1
    for k, n in (out.get("counts") or {}).items():
        d = ps.setdefault("decisions", {})
        d[k] = d.get(k, 0) + n
    watch.mark_extracted(con, t["url"])
    if t.get("forced"):
        _reread_done(con, t["url"], "page set: " + ", ".join(f"{k} {n}" for k, n in sorted(out["counts"].items())), [])
        res["rereads"]["done"] += 1
    return out


def fields_on_page(fmap: dict[str, list[dict]], url: str) -> dict[str, list[dict]]:
    """(review of #66) {deal_id: its v2 spans located on `url`}: the spans the refresh checks on that page's text."""
    return {k: [x for x in v if x.get("url") == url] for k, v in fmap.items()}


def _page(con, t, g, prev, deals, res, queue, rep, pc, tiers) -> None:
    """One page's read: change state, the deals on it, the noise-filtered trigger. Writes; the caller commits."""
    from . import source_page
    u = t["url"]
    outcome, state = watch.judge(prev or None, g)
    res["outcomes"][outcome] = res["outcomes"].get(outcome, 0) + 1
    st = g.get("status") or 0
    res["status"][str(st)] = res["status"].get(str(st), 0) + 1
    res["not_modified"] += st == 304
    res["bytes"] += g.get("bytes") or 0
    raw = g.get("text") if st == 200 else None
    if raw and (t.get("owner") in (res.get("_sib_owners") or ()) or
                (res.get("_sib_sites") and tiers.site_key(u) in res["_sib_sites"])) and \
            site_pages.same_site(u, g.get("final_url")):
        import zlib
        res["_sib_pages"][siblings.canon_url(u)] = (u, zlib.compress(raw.encode("utf-8", "ignore"), 1))
    blocks = watch.normalise(raw) if raw else []
    if raw:
        state["mblocks"] = json.dumps(mblock_hashes(blocks))
        res["validators_saved"] += bool(g.get("etag") or g.get("last_modified"))
    readable = outcome in ("new", "unchanged_hash", "changed", "rebaselined") and bool(raw)
    quotes = [d["r_quote"] for d in deals if d.get("r_quote")]
    # (2026-11-27, rolling specials; atlas/rolling.py, ATLAS_ROLLING_PARSER) a vendor's day-by-day specials list, or a
    # home page's today-only block, is read by its own structure after the fetch (rolling.run): its entries never
    # reach the change trigger or a verdict, and the deals it holds (roll["skip"]) are not judged here
    roll = rolling.on_read(con, t, raw) if readable and not t["held"] and rolling.on() else None
    if roll and "_rolling" in res:
        res["_rolling"].append((roll, raw))
    # (2026-11-27, page-set re-extraction; atlas/page_set.py, ATLAS_PAGE_SET) a deal page that is not a rolling list:
    # when its offer text changes (the trigger below), on a requested re-read, on a second miss and on the read after a
    # page-set absence, the WHOLE page is read as one set of offers in one model call and reconciled against its rows
    # (queued as a gate entry {"page_set": why}); the snippet extraction and the verdict call are not used for it
    ps_on = page_set.on() and bool(deals) and not t["held"] and readable and not (roll and roll.get("kind") == "list")
    ps_why = None
    # ---- trigger (changed pages only, never on a first look or a re-baseline)
    new_b, gone, needs = [], 0, False
    if outcome == "changed" and prev.get("blocks"):
        new_b, gone = watch.changed_blocks(json.loads(prev["blocks"]), blocks)
        res["triggers"]["pages_changed"] += 1
        before = watch.relevant_text(new_b, blocks, quotes) is not None
        kept, why = noise_filter(new_b, blocks, raw, json.loads(prev.get("mblocks") or "[]"), quotes)
        if roll:
            n0 = len(kept)
            kept = rolling.outside(roll, kept, blocks)
            why["rolling"] = why.get("rolling", 0) + n0 - len(kept)
        for k, n in why.items():
            res["triggers"]["dropped"][k] = res["triggers"]["dropped"].get(k, 0) + n
        res["triggers"]["before"] += before
        res["triggers"]["after"] += bool(kept)
        if t["held"]:
            res["held"]["changed"] += 1
            res["held"]["triggers"] += bool(kept)
        if kept:
            needs = True
            if ps_on:
                ps_why = "offer_text_changed"
            else:
                queue.append((t, snippet(kept, blocks), None, raw, None))
    elif readable and (prev.get("needs_extract") or (
            outcome == "new" and not prev.get("extracted_at") and
            con.execute("SELECT 1 FROM watch_subpage WHERE url=?", (u,)).fetchone())):
        # an earlier run's extraction did not run: the page's offer blocks that no stored quote covers. (2026-11-26) A
        # watched subpage first read now, after its link was dead (watch.save drops the mark of a never-read page that
        # answers 404 / 410), is sent as on enrolment
        kept, _ = noise_filter(blocks, blocks, raw, None, quotes)
        kept = rolling.outside(roll, kept, blocks)
        if kept or (ps_on and prev.get("needs_extract")):
            needs = True
            res["triggers"]["pending_retry"] += 1
            if ps_on:
                ps_why = "needs_extract"
            else:
                queue.append((t, snippet(kept, blocks), None, raw, None))
    reread_empty = False
    if t.get("reread") and readable:
        # the fortnightly LLM re-read of a held site: all its offer blocks, whatever changed (it replaces this page's
        # change trigger, whose blocks it holds); no offer block at all -> no call, and the clock restarts
        kept, _ = noise_filter(blocks, blocks, raw, None, quotes)
        if needs and queue and queue[-1][0] is t:
            queue.pop()
        needs = bool(kept)
        if kept:
            res["held"]["reread"] += 1
            queue.append((t, snippet(kept, blocks), None, raw, None))
        else:
            reread_empty = True
            res["held"]["reread_no_offer_block"] += 1
    if t.get("forced"):
        # (2026-11-26, op68) a re-read someone asked for: every offer block, covered by a stored quote or not (the
        # stored row's terms are what is in doubt), else the page's text; one call, whatever changed
        if readable and roll and roll["kind"] == "list":
            # (rolling specials) the list is read in full by its parser this run: the ask is answered by it
            if needs and queue and queue[-1][0] is t:
                queue.pop()
            needs = False
            res["rereads"]["done"] += 1
            _reread_done(con, u, "read by the rolling specials parser (atlas/rolling.py)", [])
        elif readable and ps_on:
            needs = True
            reread_empty = False
            ps_why = "reread"
            res["rereads"]["queued"] += 1
        elif readable:
            if needs and queue and queue[-1][0] is t:
                queue.pop()
            kept, _ = noise_filter(blocks, blocks, raw, None, [])
            kept = rolling.outside(roll, kept, blocks)
            needs = True
            reread_empty = False
            res["rereads"]["queued"] += 1
            queue.append((t, snippet(kept or list(range(len(blocks))), blocks), None, raw, None))
        else:
            res["rereads"]["unreadable"] += 1
            _reread_try(con, u, f"not read: {outcome} {state.get('error') or ''}".strip(),
                        fail=outcome in ("failed", "thin"))
    if t["held"]:
        res["held"]["checked"] += 1
        res["held"]["baseline"] += outcome in ("new", "rebaselined") or (outcome == "changed" and not prev.get("blocks"))
    watch.save(con, u, "venue", t.get("owner"), outcome, state, prev or None, len(new_b), gone, needs)
    if readable and deals and not t["held"] and PAGE_RAW == "all":
        # (2026-11-27, "Pacing limits removed") ATLAS_PAGE_RAW=all: every deal page's body, for `jobs catch-up
        # --all-pages` (whole-store page-set reads from stored text); by default only queued pages are kept (_run)
        page_set.save_raw(con, u, t.get("owner"), raw, page_hash_of(state, prev), state.get("checked_at"))
    if outcome == "thin" and raw and layers.hijacked(verify.page_text(raw)):
        site_pages.note_hijack(con, u, verify.page_text(raw), state["checked_at"])      # (a short one; a shell clears nothing)
    if site_pages.is_identity_page(u):
        # (2026-11-23 "Site identity pages") a home or contact page read anyway: its text is the site's own statement
        # of where it is, kept for venue identity (no second read, no LLM)
        if readable and site_pages.same_site(u, g.get("final_url")):
            res["identity"]["saved_from_watch"] += site_pages.save(con, u, raw, "watch", t.get("owner"),
                                                                   state.get("checked_at"))
        elif outcome == "unchanged_304":
            site_pages.touch(con, u, state.get("checked_at"))
    if readable and not t["held"] and not t.get("sub") and "_sub_room" in res:
        for v in enrol_subpages(con, u, t.get("owner"), raw, res["_sub_room"]):
            res["_sub_new"].append((v, t.get("owner")))
            res["subpages"]["enrolled"] += 1
    now = state["checked_at"]
    if t["held"]:
        # stays a screen verdict (the cell sweep holds it), re-checked here by hash weekly. The re-read clock
        # (extracted_at) starts at the screen's own read (its checked_at) for a site never re-read, restarts when a
        # re-read found no offer block to send, and otherwise when the extraction ran (watch.mark_extracted)
        # (review of #75) checked_at is the site's last read (coverage.freshness counts it as screened then): a weekly
        # check that read nothing (failed, refused, skipped) keeps the last read's time, and its status is never left
        # at 200 / 304 (an empty 200 is a failed read), which is what schedules the next check from this one
        # (HELD_TRIED_SQL)
        unread = outcome in ("failed", "refused", "skipped")
        con.execute("UPDATE page_watch SET outcome='screened_none', error='no_offer_stored', next_due=?, "
                    "extracted_at=CASE WHEN ? THEN ? ELSE COALESCE(extracted_at, ?) END, "
                    "checked_at=CASE WHEN ? AND ? IS NOT NULL THEN ? ELSE checked_at END, "
                    "status=CASE WHEN ? AND status IN (200, 304) THEN 0 ELSE status END WHERE url=?",
                    ((datetime.now(timezone.utc) + timedelta(hours=HELD_HOLD_H)).isoformat(timespec="seconds"),
                     int(reread_empty), now, prev.get("checked_at") or now,
                     int(unread), prev.get("checked_at"), prev.get("checked_at"), int(unread), u))
    elif [d for d in deals if d.get("_on_verdict") or
          not (d.get("r_how") == page_set.STILL_ON_PAGE_HOW and d.get("r_verdict") == "absent")] \
            and outcome not in ("refused", "skipped"):
        # a page that supports a stored deal is read every morning, whatever its change rate. (review of #88) A row
        # held as still on the page (absent twice, its quote still there) does not count unless it is served
        # (served_on_verdict): its page keeps the interval its change rate gives, and a read that finds the quote gone
        # retires the row then
        due = (datetime.now(timezone.utc) + timedelta(hours=DAILY_H)).isoformat(timespec="seconds")
        con.execute("UPDATE page_watch SET next_due=MIN(COALESCE(next_due, ?), ?), interval_h=MIN(COALESCE(interval_h, ?), ?) "
                    "WHERE url=?", (due, due, DAILY_H, DAILY_H, u))
    if not deals:
        return
    res["deals"]["pages_with_deals"] += 1
    page_hash = state.get("page_hash") or prev.get("page_hash")
    if not readable:
        dead = dead_read(outcome, st, prev)
        thin = THIN_MATCH and outcome == "thin" and bool(raw) and not g.get("cut")
        if thin:
            ttext = verify.page_text(raw)
            ttight, tnorm, tvb = verify._tight(ttext), "\n".join(blocks), page_blocks(raw) if MATCH_LEVEL else None
            tfmap = fields_on_page(lineage.fields_for(con, [d["deal_id"] for d in deals]), u)
        for d in deals:
            if outcome == "unchanged_304" and d["r_verdict"] == "present" and d["r_hash"] == prev.get("page_hash"):
                _present(con, d, u, "carried", page_hash, now, None, res, tiers)
            elif outcome == "unchanged_304" and d.get("_on_verdict"):
                _redate(con, d, u, now, res)
            elif thin and d.get("r_verdict") in (None, "present") and \
                    judge_deal(d, d.get("r_quote"), raw, ttext, ttight, tnorm, tvb, tfmap.get(d["deal_id"]))[0]:
                # (2026-12-10, THIN_MATCH) a script shell to the change checker can still carry the deal's own words
                # (a footer, a nav menu, the page's JSON data): the full matcher finding them confirms the deal, not
                # re-tiered on the thin text. Not found is still never a miss
                _present(con, d, u, "thin", page_hash, now, None, res, tiers)
            elif dead and dead_due(con, d["deal_id"], now):
                res["_dead"].append((t, d, f"dead_page:{st}"))
            else:
                res["deals"]["unread"] += 1
        return
    text = verify.page_text(raw)
    if site_pages.note_hijack(con, u, text, state["checked_at"]):
        res["deals"]["unread"] += len(deals)        # (2026-12-25) spam says nothing about the offers: held (doubt.py)
        return
    if UNRELATED:
        vn = con.execute("SELECT name FROM venues WHERE venue_id=?", (t.get("owner"),)).fetchone() if t.get("owner") else None
        odd = siblings.unrelated_page(text, vn[0] if vn else None)
        if odd:
            # (2026-11-25, op63-read: Tenzan's /menu served slot-gambling spam and its three lunch rows were retired as
            # gone) a page whose text no longer relates to the venue says nothing about its offers: no miss, no
            # retirement; its rows are flagged (deal_change `flagged`, once per page version) and never served as
            # confirmed while it reads so (tier capped at stated, reason page_unrelated)
            unrelated_flag(con, deals, u, page_hash_of(state, prev), odd, state["checked_at"], res)
            return
    tight = verify._tight(text)
    norm = "\n".join(blocks)
    # (review of #51) with the page's JSON-LD address / telephone after LD_MARK, as `jobs tiers` saves a page it reads
    ld = tiers.ld_contact(raw)
    tier_text = text[:300_000] + (tiers.LD_MARK + ld if ld else "")
    vb = None                   # page_blocks, once per page (together)
    fmap = lineage.fields_for(con, [d["deal_id"] for d in deals])    # (evidence v2) rows that have it
    # (review of #66) only the spans located on THIS page are checked against it. A row's v2 spans sit on the page its
    # terms were read from, which need not be its refresh link (a link moved to the new tiers.cited page, or a row
    # re-stored from a second page): another page's span checked here misses by layout alone. On the live copy 26 of
    # the 439 links f66 moves would miss on their first read for that reason, 25 of them `field_changed`
    fmap = fields_on_page(fmap, u)
    absent_any, still, pending, pend_rows = False, [], [], []
    for d in deals:
        if roll and d["deal_id"] in roll["skip"]:
            # (rolling specials) the parser's own rows are on the page as it lists them (rolling.run may still retire
            # one whose weekday came round without it); the change checker's rows it replaces are left to it
            if d["deal_id"] in roll["owned"]:
                _present(con, d, u, "rolling", page_hash, now, tier_text, res, tiers)
                still.append(d.get("r_quote") or "")
            else:
                res["deals"]["rolling_left"] = res["deals"].get("rolling_left", 0) + 1
            continue
        if ps_on and d.get("r_how") == source_page.RELINK_HOW and d.get("r_verdict") == "absent":
            # (2026-12-06, atlas/source_page.py; review) a row linked to its source page is judged by that page's own
            # page-set read, never confirmed by the quote matcher meanwhile (a quote on the page is the test the
            # rejected first design served on): held until that read, which is queued now
            res["deals"]["pageset_held"] = res["deals"].get("pageset_held", 0) + 1
            ps_why = ps_why or "source_relinked"
            continue
        if ps_on and str(d.get("r_how") or "") in page_set.HELD_HOWS and d.get("r_verdict") == "absent":
            # (page-set) a row the page's set left out on its last read: held, and judged only by the next page-set
            # read (never confirmed by the quote matcher meanwhile: the two would undo each other), which is due once
            # MISS_GAP_H has passed since that absence. (review of #81) A row held because the venue's other page
            # states its terms (pageset:held_sibling) waits for the page's next change: no read of its own each morning
            if outcome == "unchanged_hash" and d.get("_on_verdict") and not past_dated(d.get("r_quote"), text):
                _redate(con, d, u, now, res)
                continue
            res["deals"]["pageset_held"] = res["deals"].get("pageset_held", 0) + 1
            if d.get("r_how") == page_set.ABSENT_HOW and page_set._gap_ok(
                    {"r_misses": d.get("r_misses"), "r_last_miss": d.get("r_last_miss"),
                     "r_first_miss": d.get("r_first_miss")}, now, MISS_GAP_H):
                ps_why = ps_why or "second_read"
            elif d.get("r_how") == page_set.HELD_EMPTY_HOW and page_set._gap_ok(
                    {"r_misses": 1, "r_last_miss": d.get("r_verdict_at")}, now, MISS_GAP_H):
                ps_why = ps_why or "second_read"        # (review of #81) an empty answer is asked once more
            continue
        carry = outcome == "unchanged_hash" and d["r_verdict"] == "present" and d["r_hash"] == page_hash and \
            not past_dated(d.get("r_quote"), text)
        if carry and not CARRY_MATCH:
            _present(con, d, u, "carried", page_hash, now, tier_text, res, tiers)
            still.append(d.get("r_quote") or "")
            continue
        if vb is None and MATCH_LEVEL:
            vb = page_blocks(raw)
        ok, how, reason = judge_deal(d, d.get("r_quote"), raw, text, tight, norm, vb, fmap.get(d["deal_id"]))
        if ok:
            # (2026-12-10, CARRY_MATCH) a deal on an unchanged page is still labelled carried, but only once the full
            # matcher found it on the text just read
            _present(con, d, u, "carried" if carry else how, page_hash, now, tier_text, res, tiers)
            still.append(d.get("r_quote") or "")
            continue
        if carry and not matcher_how(d.get("r_how")):
            # a deal a model read confirmed (llm_verdict, the page-set reader) though its quote is not on the page:
            # the hash alone carries it, as before (carried:verdict keeps that origin for the next run)
            _present(con, d, u, CARRIED_VERDICT, page_hash, now, tier_text, res, tiers)
            still.append(d.get("r_quote") or "")
            continue
        if carry:
            # the page hashes as it did when the matcher found the deal, but the deal is not on it: it changed where
            # the hash does not look (footer, nav, an iframe, a repeated or moved block). Judged as any miss from here
            res["deals"]["carry_unmatched"] = res["deals"].get("carry_unmatched", 0) + 1
        if len(text) < tiers.THIN_PAGE or g.get("cut"):
            # (hand check of run 1) a script shell under the tier rule's thin-page bound ("powered by toast"): the
            # page did not load for us, so it says nothing about the deal; (review of PR #46) nor does a body our own
            # deadline cut off
            res["deals"]["unread"] += 1
            continue
        absent_any = True
        # (2026-11-27) a first miss waits for the second read's gate, held from serving meanwhile (atlas/doubt.py:
        # open_miss); the first-read verdict of the review of #72 is gone
        if _absent(con, d, u, reason, page_hash, now, tier_text, res, tiers, rep) != "expiring":
            continue
        if d.get("r_verdict") == "expiring" and str(d.get("r_how") or "").startswith("kept:") and \
                d.get("r_hash") == page_hash:
            if not reask_due(d.get("r_verdict_at")):
                # an earlier verdict kept it ("unclear", "less detail") on this same page version: nothing new to
                # judge, so no call; it stays expiring (held from serving or a lead: atlas/doubt.py)
                res["deals"]["expiring_same_page"] = res["deals"].get("expiring_same_page", 0) + 1
                continue
            # (2026-11-23, op55) ... but not for ever: once that verdict is HELD_REREAD_H (14 days) old it is asked
            # again on the page as read now, as held sites are re-read fortnightly. Before, such a deal went
            # unserved after 7 days and stayed so, silently, until its page changed
            res["deals"]["kept_reasked"] = res["deals"].get("kept_reasked", 0) + 1
        d["_miss"] = reason
        pend_rows.append(d)
        pending.append({"deal_id": d["deal_id"], "url": u, "reason": reason, "page_hash": page_hash, "at": now,
                        "first_miss": d.get("r_first_miss"), "title": d.get("title"), "quote": d.get("r_quote"),
                        "venue_id": d.get("venue_id"), "row": d, "page_text": tier_text})
    if pending and ps_on:
        # (page-set) a second miss: the page's set decides (reconcile: matched -> confirmed or rewritten; not in the
        # set -> retired unless a stored sibling page carries its quote); meanwhile the rows stay expiring (held)
        ps_why = ps_why or "second_miss"
        res["triggers"]["second_miss_reread"] = res["triggers"].get("second_miss_reread", 0) + 1
        pending = []
    if ps_why:
        res.setdefault("page_set", {}).setdefault("queued", {})
        res["page_set"]["queued"][ps_why] = res["page_set"]["queued"].get(ps_why, 0) + 1
        queue.append((t, None, None, raw, {"page_set": ps_why, "page_hash": page_hash,
                                           "skip": sorted(roll["skip"]) if roll else []}))
    if pending:
        # the gate on a second miss: the page's offer blocks no surviving quote covers go to one extraction (with the
        # new-block trigger's blocks, when there are any), which may store a reworded offer again; the rest get one
        # verdict call on the page text just read (verdict_text), and only a verdict of gone or changed retires
        # (settle). (2026-11-23) A page with no offer block no longer retires without a call: the verdict still runs.
        stillq = [q for q in still if q]
        sn = gate_snippet(pend_rows, blocks, raw, stillq)
        vt, kind = verdict_text(pend_rows, blocks, raw, stillq)
        gate = {"text": vt, "kind": kind, "chars": len(norm)}
        res["triggers"]["second_miss_reread"] = res["triggers"].get("second_miss_reread", 0) + 1
        if needs and queue and queue[-1][0] is t:          # one call per page: merge with the change trigger
            prev_t, prev_sn, _, _, _ = queue.pop()
            from . import discover
            sn = (prev_sn + ("\n" + sn if sn else ""))[: 2 * discover.SNIPPET_CHARS]
        queue.append((t, sn, pending, raw, gate))
    if absent_any and pc is not None:
        pc.execute("INSERT OR REPLACE INTO page VALUES (?,?,?,?)", (u, text[:300_000], norm[:300_000], now))


# (2026-11-27) page bodies kept for `jobs catch-up` (page_raw): "queued" (default: pages queued for a model reading,
# and rolling lists), "all" (every readable deal page too), "0" (none)
PAGE_RAW = os.environ.get("ATLAS_PAGE_RAW", "queued").strip() or "queued"
UNRELATED = _switch("ATLAS_REFRESH_UNRELATED")
# (review of #72, from the review of #71) A cited page that answers 404 / 410 on its DEAD_READS-th read or later, for a
# row not confirmed for DEAD_H, says the offer can no longer be checked where it was read. Before, such a read was only
# `unread`: 14 active rows on 12 pages that had answered 404 on all 5 reads were served `stated` for ever. Now the row
# gets the sibling check (the venue's other pages of the site, as a "gone" verdict does; found -> kept and cited
# there); not found -> it is NOT retired (a moved page is not a gone offer) but kept `expiring` (`kept:dead_page`): a
# lead at most, unserved EXPIRING_UNSERVE_DAYS after that first mark unless a read confirms it again. No LLM call.
# ATLAS_REFRESH_DEAD_PAGE=0 turns it off.
DEAD_PAGE = _switch("ATLAS_REFRESH_DEAD_PAGE")
DEAD_READS = 3
DEAD_H = 72.0
# (2026-12-15, docs/DECISIONS.md "Refresh false retirements and holds") DEAD_READS counted every read the page ever
# had, so ONE 404 on a page read 13 times before (Dunedin's /menus/happy-hour, a site rebuilt that night) held its rows
# at once. A dead page now needs two reads in a row that answer 404 / 410: this one and the one before.
# ATLAS_DEAD_TWICE=0: one 404 is enough again
DEAD_TWICE = _switch("ATLAS_DEAD_TWICE")


def dead_read(outcome: str, st: int, prev: dict | None) -> bool:
    """This read makes the cited page dead (DEAD_PAGE): a 404 / 410 on its DEAD_READS-th read or later and, with
    DEAD_TWICE, the read before it answered 404 / 410 too. prev: the page's watch row before this read. Pure."""
    prev = prev or {}
    return DEAD_PAGE and outcome == "failed" and st in (404, 410) and \
        int(prev.get("checks") or 0) + 1 >= DEAD_READS and \
        (not DEAD_TWICE or int(prev.get("status") or 0) in (404, 410))


def dead_due(con, did: str, now: str) -> bool:
    """A row on a dead page not confirmed within DEAD_H (or never)."""
    r = con.execute("SELECT confirmed_at FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    if not r or not r[0]:
        return True
    try:
        return (datetime.fromisoformat(now) - datetime.fromisoformat(str(r[0]))).total_seconds() >= DEAD_H * 3600
    except ValueError:
        return True


def dead_page_gate(con, rows: list, run_pages: dict, res: dict, rep, tiers, fetch, deadline, state) -> None:
    """The rows of persistently dead cited pages (see DEAD_PAGE): the sibling check, then `kept:dead_page`."""
    dc = res["deals"].setdefault("dead_page", {"rows": 0, "kept_on_sibling": 0, "expiring": 0})
    by_page: dict[str, list] = {}
    for t, d, why in rows:
        by_page.setdefault(t["url"], []).append((t, d, why))
    for u, items in by_page.items():
        t = items[0][0]
        now = store.now_iso()
        gate = [{"deal_id": d["deal_id"], "url": u, "reason": why, "page_hash": None, "at": now,
                 "first_miss": d.get("r_first_miss"), "title": d.get("title"), "quote": d.get("r_quote"),
                 "venue_id": d.get("venue_id"), "row": d, "page_text": None} for _t, d, why in items]
        dc["rows"] += len(gate)
        kept: set = set()
        if SIBLINGS:
            kept = sibling_gate(con, t, None, gate, run_pages, res, rep, tiers, fetch=fetch, deadline=deadline,
                                state=state)
        dc["kept_on_sibling"] += len(kept)
        for p in gate:
            if p["deal_id"] in kept:
                continue
            was = con.execute("SELECT verdict, how FROM deal_refresh WHERE deal_id=?", (p["deal_id"],)).fetchone()
            first_dead = not (was and was[0] == "expiring" and was[1] == "kept:dead_page")
            con.execute("UPDATE deal_refresh SET verdict='expiring', how='kept:dead_page', checked_at=?, "
                        "misses=MAX(COALESCE(misses,0), 1), first_miss_at=COALESCE(first_miss_at, ?), "
                        "last_miss_at=?, reason=?, verdict_at=? WHERE deal_id=?",
                        (now, now, now, f"{p['reason']}: the cited page no longer exists; not found on the venue's "
                                        f"other pages", now, p["deal_id"]))
            dc["expiring"] += 1
            if MOVED_REREAD and first_dead:
                # (review of #268) asked once, when the row first becomes kept:dead_page, not every morning after
                got = moved_offer_reread(con, p.get("venue_id") or (p.get("row") or {}).get("venue_id"), u,
                                         p.get("title"), now)
                dc["moved_reread"] = dc.get("moved_reread", 0) + len(got)
            if rep:
                rep.write(json.dumps({"deal_id": p["deal_id"], "venue_id": p.get("venue_id"), "title": p.get("title"),
                                      "url": u, "quote": p.get("quote"), "verdict": "expiring_dead_page",
                                      "reason": p["reason"], "at": now}) + "\n")


# (2026-12-15, docs/DECISIONS.md "Refresh false retirements and holds") a dead cited page whose offer is not found word
# for word on a sibling page (Dunedin: /menus/happy-hour answered 404 after a rebuild; the home page now prints the
# happy hour, in new words and at new prices) was held and nothing read the page that carries it now. Now the venue's
# own pages of the same site read within MOVED_FRESH_D days whose stored text names the row's offer (its lead words,
# "happy hour", "taco tuesday" ...) beside a price are enrolled and asked for one page-set re-read
# (request_reread): the next refresh stores the offer as the site states it today. ATLAS_DEAD_MOVED_REREAD=0: off
MOVED_REREAD = _switch("ATLAS_DEAD_MOVED_REREAD")
MOVED_FRESH_D = 7
MOVED_MAX = 2
MOVED_REASK_D = 14      # a page asked by this rule is not asked again (nor its tries reset) within this many days
_MOVED_KIND = re.compile(r"happy hour|reverse happy hour|late night|brunch|lunch special|lunch|taco tuesday|"
                         r"oyster|wing|trivia|industry|prix fixe|special|deal", re.I)


def moved_offer_reread(con, venue_id: str | None, dead_url: str, title: str | None, now: str) -> list[str]:
    """The venue's own other pages of the dead page's site that state the row's kind of offer with a price (see
    MOVED_REREAD): enrolled in page_watch when not watched, and asked for one re-read. Returns the urls asked. Writes;
    the caller commits.
    (review of #268) Only this venue's own pages: a page read for this venue (page_read.owner) or watched for it
    (page_watch.owner), never one owned by another record, and never on a site several venue records share (a group's
    or a chain's domain: Anthony's Fish Bar and anthonys.com/.../bell-street-diner/). A page asked by this rule within
    MOVED_REASK_D days is not asked again."""
    if not venue_id:
        return []
    site0 = verify.reg_domain(verify.host_of(dead_url))
    if not site0 or con.execute("SELECT COUNT(DISTINCT venue_id) FROM venues WHERE website LIKE ?",
                                (f"%{site0}%",)).fetchone()[0] > 1:
        return []
    m = _MOVED_KIND.search(title or "")
    if not m:
        return []
    kind = m.group(0).lower()
    site = verify.reg_domain(verify.host_of(dead_url))
    since = (datetime.now(timezone.utc) - timedelta(days=MOVED_FRESH_D)).isoformat(timespec="seconds")
    urls = [r[0] for r in con.execute(
        "SELECT r.url, MAX(r.read_at) FROM page_read r LEFT JOIN page_watch w ON w.url=r.url WHERE r.read_at >= ? AND "
        "r.url LIKE ? AND (r.owner=? OR w.owner=?) GROUP BY r.url ORDER BY MAX(r.read_at) DESC",
        (since, f"%{site}%", venue_id, venue_id))]
    reask = (datetime.now(timezone.utc) - timedelta(days=MOVED_REASK_D)).isoformat(timespec="seconds")
    dead_alts = set(siblings.url_alts(dead_url)) | {dead_url}
    asked: list[str] = []
    seen_text: set[str] = set()
    for url in urls:
        if len(asked) >= MOVED_MAX:
            break
        if url in dead_alts or verify.reg_domain(verify.host_of(url)) != site or re.search(r"\.pdf(?:\?|$)", url, re.I):
            continue
        w = con.execute("SELECT owner, scope, status, outcome FROM page_watch WHERE url=?", (url,)).fetchone()
        if w and ((w[0] and w[0] != venue_id) or w[1] != "venue" or w[2] in (404, 410)):
            continue
        if con.execute("SELECT 1 FROM page_reread WHERE url=? AND asked_by='dead_page_moved' AND asked_at >= ?",
                       (url, reask)).fetchone():
            continue
        got = page_store.newest(con, url)
        text = verify._fold(got[0]) if got else ""
        if text in seen_text:
            continue            # the same text under another path (a one-page site answers every path alike)
        seen_text.add(text)
        i = text.find(kind)
        if i < 0 or not re.search(r"[$]\s?\d|\d\s?% off|half[- ]?(?:off|price)", text[max(0, i - 300): i + 900]):
            continue
        if not w:
            con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, "
                        "changes, norm_v) VALUES (?, 'venue', ?, 'linked', ?, ?, 0, 0, ?)",
                        (url, venue_id, now, DAILY_H, watch.NORM_V))
        r = request_reread(con, [url], by="dead_page_moved", reason=f"offer of dead page {dead_url} may have moved here")
        if r.get("asked"):
            asked.append(url)
    return asked
def page_hash_of(state: dict, prev: dict | None) -> str | None:
    return state.get("page_hash") or (prev or {}).get("page_hash")


def unrelated_flag(con, deals: list[dict], url: str, page_hash, why: str, now: str, res: dict) -> None:
    """The rows citing a page that no longer relates to the venue (siblings.unrelated_page): counted unread, flagged once
    per page version (deal_change `flagged`), and a confirmed tier capped at stated (reason page_unrelated) while the
    page reads so. Nothing is retired on it. Writes; the caller commits."""
    for d in deals:
        did = d["deal_id"]
        res["deals"]["unread"] += 1
        res["deals"]["unrelated_page"] = res["deals"].get("unrelated_page", 0) + 1
        seen = con.execute("SELECT 1 FROM deal_change WHERE old_deal_id=? AND status='flagged' AND page_hash IS ? "
                           "AND url=?", (did, page_hash, url)).fetchone()
        if not seen:
            t = writer.terms_of(con, did)
            writer.log_change(con, did, "flagged", "refresh", t, t, url, reason=why, page_hash=page_hash)
        con.execute("UPDATE deal_tier SET tier='stated', reasons=CASE WHEN COALESCE(reasons,'')='' THEN 'page_unrelated' "
                    "ELSE reasons || ',page_unrelated' END WHERE deal_id=? AND tier='confirmed'", (did,))
        writer.touch(con, did, now)


def reask_due(verdict_at: str | None, now: datetime | None = None) -> bool:
    """A kept deal's verdict is old enough (HELD_REREAD_H) to be asked again on an unchanged page (or was never
    dated: a deal kept before verdict_at existed)."""
    if not verdict_at:
        return True
    try:
        return (now or datetime.now(timezone.utc)) - datetime.fromisoformat(verdict_at) >= timedelta(hours=HELD_REREAD_H)
    except ValueError:
        return True


def _present(con, d, u, how, page_hash, now, text, res, tiers) -> None:
    did = d["deal_id"]
    c = res["deals"]["confirmed"]
    c[how] = c.get(how, 0) + 1
    writer.seen_present(con, did, u, now)       # (evidence v2) the deal's read dates, through the one writer
    con.execute("UPDATE deal_refresh SET verdict='present', how=?, page_hash=?, confirmed_at=?, checked_at=?, misses=0, "
                "first_miss_at=NULL, last_miss_at=NULL, reason=NULL WHERE deal_id=?", (how, page_hash, now, now, did))
    if how != "carried":
        # (2026-11-27, atlas/doubt.py) a rewrite the guard could not locate stays held until a later read of a new page
        # version locates its moved terms (deal_change `verified`)
        doubt.recheck(con, did, text, u, how)
    if text is not None:
        tiers.tier_deal(con, did, text, now, url=u)
    else:       # the same page version as the read that tiered it: only the read date moves
        # (rule v7) a tier of RULE_V_ACCEPT or later is still valid under the current rule (tiers.RULE_V_ACCEPT)
        con.execute("UPDATE deal_tier SET page_checked=? WHERE deal_id=? AND src='page' AND rule_v>=?",
                    (now, did, tiers.RULE_V_ACCEPT))


def _redate(con, d, u, now, res) -> None:
    """An unchanged read of a row served_on_verdict: its dates move as a carried row's do, its hold stays as it is."""
    c = res["deals"]["confirmed"]
    c["on_verdict"] = c.get("on_verdict", 0) + 1
    writer.seen_present(con, d["deal_id"], u, now)
    # (never a row its tier alone keeps out: a verdict older than page_checked no longer lifts it, adjudicate.tier_lifts)
    con.execute("UPDATE deal_tier SET page_checked=? WHERE deal_id=? AND src='page' AND tier!='unserved'",
                (now, d["deal_id"]))


# ---- the gate's verdict (2026-11-23 "Retirement fails safe"). The first live morning retired 143 deals; blind readers
# found about a third of them still on their page. The gate retired whatever its extraction re-read did not store again
# (a heading cut off from its split lines, a row ingest rejects, an empty excerpt with no call at all). Now a deal is
# retired only on an explicit LLM verdict, made on the page text just read, that the stored offer is gone or its terms
# changed. Anything else (no call, an error, the budget or the wall, "unclear", "less detail") keeps it: it stays
# 'expiring', which serving reads as a lead (tiers.load: never `confirmed`; `unserved` after EXPIRING_UNSERVE_DAYS),
# and the next morning asks again. Every retirement saves the text the verdict was made on (refresh_retirement), so it
# can be audited and undone (`jobs refresh-reeval`) with no fetch.
# (measured on the 143, two blind readers: haiku retired 5 of 83 decidable still-offered deals, sonnet 1 of 80; sonnet
# costs ~$0.016 a call against ~$0.001, about $1.4 on the first live morning's 92 verdict pages)
RETIRE_MODEL = os.environ.get("ATLAS_MODEL_RETIRE") or "sonnet"
RETIRE_VERDICTS = ("gone", "changed")       # the verdicts that retire a deal; every other answer keeps it
KEEP_VERDICTS = ("less_detail", "unclear")
VERDICTS = ("present",) + RETIRE_VERDICTS + KEEP_VERDICTS
VERDICT_CHARS = 9000   # page text per verdict call (and stored)
EXPIRING_UNSERVE_DAYS = 7.0   # kept expiring this long: unserved
VERDICT_WIN = (5, 4)                        # blocks above / below each place the deal's words sit

VERDICT_PROMPT = """You check whether offers that a restaurant or bar's own web page advertised before are still \
advertised on that page today. Today is {weekday} {today}.

Venue: {venue} | address: {addr} | page: {url}

STORED OFFERS (what we stored earlier, and the page words we saved when we stored it):
{offers}

TEXT OF THE PAGE AS READ TODAY ({kind}; visible text blocks, lower-cased, one per line; '...' separates excerpts):
{text}

For each stored offer, judge from today's page text only, and answer one verdict:
- present: today's text still states this offer as stored, or with small differences that would not mislead \
(reworded, re-laid-out, words split over several lines, prices or times under a heading, one minor item off).
- less_detail: today's text still names the same offer as an offer (the same happy hour, the same named special) but \
states none of its terms, and nothing in it contradicts the stored terms. If a price, a tier, an item or a discount \
the stored offer states is no longer stated for it, answer changed, not less_detail.
- changed: today's text states the same offer with a materially different term: another headline price, other days \
or hours, a price no longer given, items or tiers dropped or replaced, so that the stored offer would mislead. Say \
what changed.
- gone: today's text has real content but does not state this offer or anything substantially like it; or it states \
it only as an entry of an event calendar or a dated listing whose dates have all passed (an entry headed "sunday, \
march 27, 2022 ... every sunday" is a 2022 entry: gone, unless the page also lists it for a date after today); or it \
appears only inside a customer's review; or the page is now another business's (another restaurant, a car dealer, a \
parked or spam page).
- unclear: the text cannot decide it: the offer's section did not load, the text is an error, login, cookie or \
near-empty page, or it is cut off where the offer would be.
A date that is only part of a file or image name, a link, a blog post's or publication date, or a menu's print date \
never makes an offer past. A standing offer stated on its own ("every tuesday", "mon-fri 3-6pm"), outside a dated \
calendar entry, is not past because of a date nearby.
Give the id, the verdict, a quote of at most 200 characters copied from today's text that decides it ('' when none), \
and a one-line note."""

# (2026-11-27, page-set re-extraction) the verdict no longer carries a changed offer's new terms (`new`, op55): a
# deal page's new terms come from its page-set read (atlas/page_set.py); with ATLAS_PAGE_SET=0 a "changed" verdict
# retires the row and marks the page for extraction, as it did when no new terms were stated
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {"offers": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "verdict": {"type": "string", "enum": list(VERDICTS)},
                       "quote": {"type": "string"}, "note": {"type": "string"}},
        "required": ["id", "verdict", "quote", "note"]}}},
    "required": ["offers"]}


def _flat_hits(blocks: list[str], phrase_runs: list[str]) -> set[int]:
    """Indexes of the blocks where any of the runs (three folded words) sits, read across block breaks ("happy / h o
    ur / mon-fri / 2pm-6pm": a Wix page puts each word in its own span)."""
    if not phrase_runs:
        return set()
    starts, pos = [], 0
    for b in blocks:
        starts.append(pos)
        pos += len(b) + 1
    flat = " ".join(blocks)
    out: set[int] = set()
    import bisect
    for r in phrase_runs:
        for m in re.finditer(re.escape(r), flat):
            i = bisect.bisect_right(starts, m.start()) - 1
            j = bisect.bisect_right(starts, m.end() - 1) - 1
            out.update(range(max(0, i), j + 1))
    return out


_FOOTER_TAG = re.compile(r"<(/?)(?:footer|nav)\b", re.I)


def verdict_blocks(raw: str) -> list[str]:
    """watch.normalise's blocks with the page's <footer> and <nav> kept: the verdict must see all the visible text the
    matcher (verify.page_text) reads, and a site footer often carries the standing specials. Every price is kept
    (watch.normalise verdict=True, review of #54: repeated and one-digit price lines were dropped, and the verdict
    called two standing offers "changed"). Pure."""
    return watch.normalise(_FOOTER_TAG.sub(lambda m: f"<{m.group(1)}div", raw or ""), verdict=True)


def verdict_text(deal_rows: list[dict], blocks: list[str], raw: str, quotes: list[str]) -> tuple[str, str]:
    """(the page text the gate's verdict is made on, 'whole page' | 'excerpts'). The whole page's blocks when they fit
    VERDICT_CHARS; else, in this order until it is full, the blocks around (VERDICT_WIN) every place the missed deals'
    quotes sit (three-word runs, across block breaks), the blocks carrying their words (gate_snippet's trace), and the
    page's offer blocks no surviving quote covers. Never empty for a readable page: with no trace at all, the page's
    first blocks (the verdict then sees a page that does not state the offer). With the raw page, the blocks are read
    again with its <footer> and <nav> kept (verdict_blocks): Azur's weekly specials sit in its site footer, which
    watch.normalise drops. Pure."""
    if raw:
        blocks = verdict_blocks(raw)
    whole = "\n".join(blocks)
    if len(whole) <= VERDICT_CHARS:
        return whole, "whole page"
    runs: list[str] = []
    words: set[str] = set()
    for d in deal_rows:
        q = re.sub(r"\s+", " ", verify._fold(d.get("r_quote") or ""))
        w = q.split()
        runs += [" ".join(w[i:i + 3]) for i in range(max(0, len(w) - 2)) if len(" ".join(w[i:i + 3])) >= 8]
        words |= set(verify._words(d)) | {x for x in re.findall(r"[a-z]{4,}", q) if x not in verify._WORD_STOP}
    from . import discover
    quote_at = _flat_hits(blocks, runs)
    score = {i: sum(w in b for w in words) for i, b in enumerate(blocks)}
    trace = [i for i, b in enumerate(blocks) if score[i] >= 2 or (score[i] == 1 and discover._SIG_WHEN.search(b))]
    kept, _ = noise_filter(blocks, blocks, raw, None, quotes)
    order = (sorted(quote_at) + sorted(trace, key=lambda i: (-score[i], i)) + sorted(kept))
    take: set[int] = set()
    size = 0
    for i in order:
        rng = [k for k in range(max(0, i - VERDICT_WIN[0]), min(len(blocks), i + VERDICT_WIN[1] + 1)) if k not in take]
        add = sum(len(blocks[k]) + 1 for k in rng)
        if take and size + add > VERDICT_CHARS:
            continue
        take.update(rng)
        size += add
    if not take:
        return whole[:VERDICT_CHARS], "excerpts (the page's first blocks: none carries this offer's words)"
    out, last = [], None
    for k in sorted(take):
        if last is not None and k != last + 1:
            out.append("...")
        out.append(blocks[k])
        last = k
    return "\n".join(out)[: VERDICT_CHARS + 200], "excerpts"


def _offer_line(n: int, d: dict) -> str:
    DN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    try:
        days = json.loads(d.get("days") or "null")
    except ValueError:
        days = None
    when = ", ".join(DN[i] for i in days if isinstance(i, int) and 0 <= i < 7) if days else "no days stored"
    hours = f"{d.get('start_time') or '?'}-{d.get('end_time') or '?'}" if (d.get("start_time") or d.get("end_time")) else "no hours stored"
    dates = f" | valid {d.get('valid_from') or '?'} to {d.get('valid_to')}" if d.get("valid_to") else ""
    m = re.search(r"past_dated:(\d{4}-\d\d-\d\d)", d.get("_miss") or "")
    hint = (f"\n     (a date check found these words on the page inside a listing dated {m.group(1)}; judge whether "
            f"that date is this offer's own)") if m else ""
    return (f"[o{n}] {d.get('title') or ''} | days: {when} | hours: {hours}{dates}\n"
            f"     saved page words: \"{(d.get('r_quote') or '')[:400]}\"{hint}")


def _stored_row(con, p: dict) -> dict:
    """The deal of a gate entry as stored now (after the re-read's ingest updated it), with its quote on that page."""
    r = con.execute("SELECT d.*, (SELECT e.quote FROM evidence e WHERE e.deal_id=d.deal_id AND e.url=?) AS r_quote FROM "
                    "deals d WHERE d.deal_id=?", (p["url"], p["deal_id"])).fetchone()
    return {**p["row"], **(dict(r) if r else {}), "_miss": p["row"].get("_miss")}


def ask_verdicts(venue: dict, url: str, deal_rows: list[dict], text: str, kind: str, today: datetime) -> tuple[dict | None, dict]:
    """One LLM call: {deal_id: {verdict, quote, note}} for the missed deals of one page, judged on `text` (verdict_text);
    (None, meta) when the call fails or answers for none of them (the gate then retires nothing)."""
    from .. import llm
    from . import discover
    ids = {f"o{n + 1}": d["deal_id"] for n, d in enumerate(deal_rows)}
    prompt = VERDICT_PROMPT.format(
        weekday=today.strftime("%A"), today=today.strftime("%Y-%m-%d"), venue=venue.get("name") or "?",
        addr=venue.get("addr") or "unknown", url=url, kind=kind, text=text,
        offers="\n".join(_offer_line(n + 1, d) for n, d in enumerate(deal_rows)))
    meta: dict = {}
    try:
        got = llm.extract(prompt, VERDICT_SCHEMA, model=RETIRE_MODEL, timeout=discover.EXTRACT_TIMEOUT_S, meta=meta,
                          offpath=True)
    except Exception as ex:  # noqa: BLE001 - no verdict: nothing is retired
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return None, meta
    out: dict = {}
    offers = got.get("offers") if isinstance(got, dict) else None     # (review of #54) any other shape: no verdict
    for o in offers if isinstance(offers, list) else []:
        if not isinstance(o, dict) or not isinstance(o.get("id"), str) or o["id"] not in ids or \
                not isinstance(o.get("verdict"), str) or o["verdict"] not in VERDICTS:
            continue
        out[ids[o["id"]]] = {"verdict": o["verdict"], "quote": str(o.get("quote") or "")[:300],
                             "note": str(o.get("note") or "")[:300]}
    return (out or None), meta


def _terms(d: dict) -> dict:
    """The stored row's terms, for the change log."""
    try:
        items = json.loads(d.get("items") or "[]") if isinstance(d.get("items"), str) else d.get("items") or []
    except ValueError:
        items = []
    return {k: d.get(k) for k in ("title", "days", "start_time", "end_time", "deal_type", "valid_to")} | \
        {"items": items, "quote": d.get("r_quote")}


# (2026-11-25, op63-read: 14 of 40 retirements kept only an excerpt of their page, so nobody could judge them later)
# every retirement, page-set rewrite, re-point and sibling confirmation keeps the full visible text of
# the page(s) it rested on (decision_page -> page_snapshot, content-hashed: a page behind several decisions is stored
# once), at most DECISION_CHARS characters each. ATLAS_DECISION_PAGES=0 turns it off.
DECISION_PAGES = _switch("ATLAS_DECISION_PAGES")
DECISION_CHARS = int(os.environ.get("ATLAS_DECISION_CHARS") or 200_000)


def keep_pages(con, did: str, at: str, kind: str, pages: list[tuple]) -> int:
    """Store the full text of the pages a decision rested on: pages [(url, role, text)] (text: a tier text or a saved
    visible text; JSON-LD after LD_MARK is left out). Returns how many rows it wrote. Writes; the caller commits; never
    raises (the decision does not depend on its record)."""
    if not DECISION_PAGES:
        return 0
    n = 0
    for url, role, text in pages or ():
        try:
            t = lineage.visible(text or "")[:DECISION_CHARS]
            if not url or not t.strip():
                continue
            h = lineage.put_snapshot(con, t, url, at)
            con.execute("INSERT OR IGNORE INTO decision_page (deal_id, at, kind, url, role, hash, chars) VALUES "
                        "(?,?,?,?,?,?,?)", (did, at, kind, url, role, h, len(t)))
            n += 1
        except Exception:  # noqa: BLE001 - a record, never a condition
            continue
    return n


PAST_LEAD = "kept:past_dated"      # deal_refresh.how of an expiring row whose only support is past-dated (tiers.load)


def past_lead(con, p: dict, now: str) -> bool:
    """(2026-11-25, dated listings) An expiring row (kept by the gate: no verdict, less detail, unclear, (an old
    together hold), an invalid or dated-slot replacement) whose words sit on its page only inside dated entries that
    have all passed (dated.past_only: an abandoned events calendar, a 2023 "fri - yay drink specials" entry), with no
    standing mention of the offer: not served as a lead at all (tiers.load serves PAST_LEAD rows `unserved`, reason
    `refresh_past_dated`). The verdict was asked whether the offer is gone; this answers whether anything on the page
    says it is current. True when marked. ATLAS_DATED_EXPIRING=0 turns it off. Writes; the caller commits."""
    from . import dated
    if not dated.switch("EXPIRING"):
        return False
    try:
        from datetime import date as _date
        t0 = _date.fromisoformat(str(p.get("at") or now)[:10])
        when = dated.past_only(p.get("quote"), verify._fold(lineage.visible(p.get("page_text") or "")), t0)
    except Exception:  # noqa: BLE001 - a lead as before
        return False
    if not when:
        return False
    con.execute("UPDATE deal_refresh SET how=?, reason=substr(COALESCE(reason,'') || ?, 1, 400) WHERE deal_id=?",
                (PAST_LEAD, f" | only past-dated support on the page (newest {when}): not served", p["deal_id"]))
    return True


def _rule_of(reason: str | None) -> str:
    """The matcher rule a miss reason names: past_dated | quote_gone | price_changed | ..."""
    return re.split(r"[:;]", reason or "")[0].strip() or "unknown"


def _refused_row(con, url: str, at: str) -> None:
    """A watched page that refused a read outside watch.save: its row marked refused (as before), and (2026-12-04,
    atlas/fetch_cause.py) the fetch's cause recorded beside it when there was a row to mark (record only)."""
    cur = con.execute("UPDATE page_watch SET outcome='refused', error='refused', checked_at=? WHERE url=?", (at, url))
    if cur.rowcount:
        from . import fetch_cause
        owner = con.execute("SELECT owner FROM page_watch WHERE url=?", (url,)).fetchone()
        fetch_cause.record(con, url, "refresh", "refused", owner[0] if owner else None, at=at)


def save_retirement(con, did: str, p: dict, v: dict | None, gate: dict | None, now: str, model: str | None) -> None:
    """The evidence of one retirement (table refresh_retirement): the page text the verdict was made on (zlib), the
    verdict, the rule that missed, the time and the refresh state before it, so `jobs refresh-reeval` can audit and
    undo it with no fetch. Writes; the caller commits."""
    import zlib
    prior = con.execute("SELECT verdict, how, misses, first_miss_at, last_miss_at, confirmed_at, reason FROM deal_refresh "
                        "WHERE deal_id=?", (did,)).fetchone()
    text = (gate or {}).get("text") or ""
    con.execute("INSERT OR REPLACE INTO refresh_retirement (deal_id, retired_at, url, rule, reason, verdict, verdict_quote, "
                "verdict_note, model, page_hash, text_kind, page_chars, excerpt, prior) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, now, p.get("url"), _rule_of(p.get("reason")), (p.get("reason") or "")[:400],
                 (v or {}).get("verdict"), (v or {}).get("quote"), (v or {}).get("note"), model, p.get("page_hash"),
                 (gate or {}).get("kind"), (gate or {}).get("chars"),
                 zlib.compress(text.encode("utf-8"), 9) if text else None,
                 json.dumps(dict(prior) if prior else {}, default=str)))


def expire(con, did: str, u: str, why: str, page_hash, now: str, res: dict) -> None:
    """Retire one linked deal (after the second miss and the gate's verdict, `settle`), through the one writer
    (logged in deal_change with the reason and the page)."""
    writer.set_status(con, did, "expired", source="refresh", reason=why, url=u, checked_at=now)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", f"refresh_absent:{why}"[:300]))
    con.execute("UPDATE deal_refresh SET verdict='expired', page_hash=COALESCE(?, page_hash), checked_at=?, "
                "misses=misses+1, last_miss_at=?, reason=? WHERE deal_id=?", (page_hash, now, now, why[:400], did))
    res["deals"]["expired"] += 1


def settle(con, pending: list[dict], stored_ids: set[str] | None, res: dict, rep=None,
           verdicts: dict | None = None, gate: dict | None = None) -> None:
    """The gate on a second miss. pending: [{deal_id, url, reason, page_hash, at, title, quote, venue_id}] of one page.
    stored_ids: the deal ids the extraction re-read of the page's offer blocks stored again (ingest maps a reworded
    offer to the stored slot, discover.assign_id); None when that re-read failed: nothing is decided then.
    verdicts: ask_verdicts' answers for the rest ({deal_id: {verdict, quote, note}}; None when no verdict call ran or
    it failed). gate: {text, kind, chars} the verdict was made on (saved with each retirement).
      stored again, or verdict present  -> confirmed ('llm')
      verdict gone or changed           -> retired, with its evidence (save_retirement); a deal stored again is
                                           retired only on "gone" (review of #54: re-read from a past calendar
                                           entry or a review); "changed" with no row stored in its place marks the
                                           page for extraction (changed_unreplaced)
      anything else                     -> stays 'expiring' (served as a lead at most; asked again next run)
      (2026-11-27) a "changed" verdict's new terms are no longer built here: a deal page's terms come from its page-set
      read (atlas/page_set.py); on the old path (ATLAS_PAGE_SET=0) a changed row is retired and its page re-extracted"""
    for p in pending:
        did, now = p["deal_id"], store.now_iso()
        v = (verdicts or {}).get(did) if stored_ids is not None else None
        # (review of #54) stored again by the re-read but judged gone (a past calendar entry, a customer's review): retired
        again_gone = stored_ids is not None and did in stored_ids and (v or {}).get("verdict") == "gone"
        if not again_gone and stored_ids is not None and (did in stored_ids or (v or {}).get("verdict") == "present") \
                and con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone():
            c = res["deals"]["confirmed"]
            how = "llm" if did in stored_ids else "llm_verdict"
            c[how] = c.get(how, 0) + 1
            # (2026-11-23, op55) a verdict of present on this page version carries the deal while the page is
            # unchanged (as a matcher confirmation does), so a deal the stricter matcher (together) misses is not
            # asked again every second morning
            said = (v or {}).get("verdict") == "present"
            con.execute("UPDATE deal_refresh SET verdict='present', how=?, confirmed_at=?, checked_at=?, misses=0, "
                        "first_miss_at=NULL, last_miss_at=NULL, reason=NULL, page_hash=?, verdict_at=? WHERE deal_id=?",
                        (how, now, now, p.get("page_hash") if said else None, now if v else None, did))
            if said and did not in stored_ids:
                # (review of #61) a v2 row the verdict kept: its spans are located again on this page version (a row
                # the re-read stored again got them from ingest), so the next change of the page does not miss it again
                writer.relocate(con, did, p.get("page_text"), p["url"], now)
            doubt.recheck(con, did, p.get("page_text"), p["url"], how)    # (2026-11-27) as refresh._present
            verdict = "kept_by_reread"
        elif v and v["verdict"] in RETIRE_VERDICTS:
            why = (f"absent on two reads ({p.get('first_miss') or '?'} and {p['at'][:16]}); re-read verdict "
                   f"{v['verdict']}: {v.get('note') or ''} [{p['reason']}]")
            save_retirement(con, did, p, v, gate, now, RETIRE_MODEL)
            keep_pages(con, did, now, "retired",
                       [(p["url"], "cited", p.get("page_text"))] +
                       [(u, "sibling", tx) for u, tx in p.get("_sib_texts") or ()])
            expire(con, did, p["url"], why, p.get("page_hash"), now, res)
            verdict = "expired"
            if v["verdict"] == "changed" and not (set(stored_ids) - {q["deal_id"] for q in pending}):
                # (review of #54) the offer is still on the page with new terms, and this run's re-read stored no row
                # in its place: the stored terms must not be served, but the offer must not be lost either. The page
                # is marked for extraction, so the next run sends its uncovered offer blocks (the new terms) again
                con.execute("UPDATE page_watch SET needs_extract=1 WHERE url=?", (p["url"],))
                res["deals"]["changed_unreplaced"] = res["deals"].get("changed_unreplaced", 0) + 1
                verdict = "expired_changed_unreplaced"
        else:
            # no verdict, or one that does not say the offer is gone: the deal stays expiring (fails safe)
            kept = (v or {}).get("verdict") or "no_verdict"
            k = res["deals"].setdefault("expiring_kept", {})
            k[kept] = k.get(kept, 0) + 1
            res["deals"]["expiry_waiting"] = res["deals"].get("expiry_waiting", 0) + 1
            if v:
                con.execute("UPDATE deal_refresh SET how=?, reason=?, verdict_at=? WHERE deal_id=?",
                            (f"kept:{kept}", f"{p['reason']} | re-read verdict {kept}: {v.get('note') or ''}"[:400], now,
                             did))
            verdict = f"expiring_{kept}"
            if past_lead(con, p, now):
                verdict = f"expiring_{kept}_past_dated"
        if rep:
            rep.write(json.dumps({"deal_id": did, "venue_id": p.get("venue_id"), "title": p.get("title"), "url": p["url"],
                                  "quote": p.get("quote"), "verdict": verdict, "reason": p["reason"], "at": now,
                                  "reread": v}) + "\n")


def gate_snippet(deal_rows: list[dict], blocks: list[str], raw: str, quotes: list[str]) -> str:
    """The page's offer blocks no surviving quote covers (noise-filtered), plus every block that still carries the
    missed deals' own words (two of them, or one beside a day or time: "taco tuesday offers on select epic tacos" has
    no price, so no offer signal, but it is the deal's trace), those sharing the most words first, with their
    context; '' when the page holds neither (the deal is gone without a doubt)."""
    from . import discover
    kept, _ = noise_filter(blocks, blocks, raw, None, quotes)
    words: set[str] = set()
    for d in deal_rows:
        q = verify._fold(d.get("r_quote") or "")
        words |= set(verify._words(d)) | {w for w in re.findall(r"[a-z]{4,}", q) if w not in verify._WORD_STOP}
    score = {i: sum(w in b for w in words) for i, b in enumerate(blocks)}
    trace = [i for i, b in enumerate(blocks) if score[i] >= 2 or (score[i] == 1 and discover._SIG_WHEN.search(b))]
    kept = sorted(set(kept) | set(trace))
    if not kept:
        return ""
    order = sorted(kept, key=lambda i: (-score[i], i))
    pick, size = [], 0
    for i in order:
        size += sum(len(b) + 1 for b in blocks[max(0, i - ABOVE): i + BELOW + 1])
        if pick and size > discover.SNIPPET_CHARS:
            break
        pick.append(i)
    return snippet(sorted(pick), blocks)


def _absent(con, d, u, reason, page_hash, now, text, res, tiers, rep) -> str:
    """A miss. A second miss on a later run (at least MISS_GAP_H after the first) makes the deal 'expiring': it is
    retired only by `settle`, after the page's re-read did not state it again. Returns 'absent' or 'expiring'."""
    did = d["deal_id"]
    last = d.get("r_last_miss")
    gap_ok = False
    if (d.get("r_misses") or 0) >= 1 and last:
        try:
            gap_ok = (datetime.fromisoformat(now) - datetime.fromisoformat(last)).total_seconds() >= MISS_GAP_H * 3600
        except ValueError:
            gap_ok = False
    if gap_ok:
        writer.touch(con, did, now)
        con.execute("UPDATE deal_refresh SET verdict='expiring', page_hash=?, checked_at=?, reason=? WHERE deal_id=?",
                    (page_hash, now, reason[:400], did))
        res["deals"]["second_miss"] = res["deals"].get("second_miss", 0) + 1
        return "expiring"
    else:
        again = (d.get("r_misses") or 0) >= 1
        writer.touch(con, did, now)
        # a second miss inside the gap (a same-day re-run) does not count as the later read
        con.execute("UPDATE deal_refresh SET verdict='absent', page_hash=?, checked_at=?, "
                    "misses=CASE WHEN COALESCE(misses,0) >= 1 THEN misses ELSE 1 END, "
                    "first_miss_at=COALESCE(first_miss_at, ?), last_miss_at=COALESCE(last_miss_at, ?), reason=? "
                    "WHERE deal_id=?", (page_hash, now, now, now, reason[:400], did))
        tiers.tier_deal(con, did, text, now, url=u)
        res["deals"]["absent_again" if again else "absent_first"] += 1
        verdict = "absent"
    if rep:
        rep.write(json.dumps({"deal_id": did, "venue_id": d.get("venue_id"), "title": d.get("title"), "url": u,
                              "quote": d.get("r_quote"), "verdict": verdict, "reason": reason, "at": now}) + "\n")
    return verdict


# ---- (2026-11-24, op59) the venue's other pages before the verdict (atlas/siblings.py; docs/DECISIONS.md "Sibling
# pages before a retirement"). The morning of 2026-11-24 retired 44 deals; 5 were still offered, each cited a home page
# whose specials widget lists only the coming days, and each was stated on the venue's own specials / events page.
# ATLAS_REFRESH_SIBLINGS=0 turns the sibling match off (and with it the in-run page keeping and the sibling reads).
# (The upcoming-days widget rule, ATLAS_REFRESH_ROTATING / `kept:rotating`, was removed on 2026-11-27: those widgets
# are read by atlas/rolling.py.)
SIBLINGS = _switch("ATLAS_REFRESH_SIBLINGS")


def sib_owners(con) -> set[str]:
    """Venues with an active linked deal that has missed once already (it can reach the gate this run)."""
    return {r[0] for r in con.execute(
        "SELECT DISTINCT d.venue_id FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.status='active' AND "
        "r.blocked IS NULL AND d.venue_id IS NOT NULL AND (COALESCE(r.misses,0) >= 1 OR r.verdict IN ('absent','expiring'))")}


def sib_sites(con) -> set[str]:
    """(2026-11-26, op69) The sites of the pages those deals cite: a page of the same site read this run is kept for
    the gate whoever owns it (siblings.candidates also looks at the site's pages held under another record)."""
    from . import tiers
    return {tiers.site_key(r[0]) for r in con.execute(
        "SELECT DISTINCT r.url FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.status='active' AND "
        "r.blocked IS NULL AND r.url IS NOT NULL AND (COALESCE(r.misses,0) >= 1 OR r.verdict IN ('absent','expiring'))")} - {""}


def _sib_quotes(con, d: dict, quote: str | None, url: str) -> list[str]:
    """The deal's quotes to look for on a sibling page: its cited quote, then any quote it already has for that page."""
    q = [quote or ""]
    for u in {url, url.rstrip("/"), url.rstrip("/") + "/"}:
        r = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=?", (d["deal_id"], u)).fetchone()
        if r and r[0]:
            q.append(r[0])
    return [x for x in q if x]


def sibling_pages(con, owner: str | None, url: str, run_pages: dict, plan_fetch, since: str,
                  extra: list[str] | tuple = ()) -> list[tuple]:
    """[(candidate, source, raw-or-text or None)] for one cited page: the venue's other known pages of the site
    (with `extra`, the other pages its rows cite as evidence), each with the text this run read (`run`), a saved text
    at least as fresh as `since` and not older than the page's last change (site_page / snapshot), or queued for a read
    (`fetch`: plan_fetch(url) -> bool says whether the per-venue and per-run caps allow it)."""
    out = []
    # (2026-11-26, op69) every candidate whose text is already in hand (read this run, or saved) is matched, up to
    # siblings.IN_HAND_MAX; only the first PER_VENUE candidates may be read now (the fetch caps are unchanged). Before,
    # only the first PER_VENUE were looked at, in hand or not
    # (2026-11-27) the pages the rows cite as evidence (`extra`, not otherwise known) come after the venue's known pages
    # and are matched only when their text is in hand: the reads planned are the ones they were before
    cands = siblings.candidates(con, owner, url, extra)
    known = [c for c in cands if not c.get("extra")][:siblings.IN_HAND_MAX]
    for i, c in enumerate(known + [c for c in cands if c.get("extra")]):
        k = siblings.canon_url(c["url"])
        if k in run_pages:
            out.append((c, "run", None))
            continue
        h = siblings.held_text(con, c["url"], since)
        if h:
            out.append((c, h[1], h[0]))
            continue
        if i < siblings.PER_VENUE and not c.get("extra") and plan_fetch and plan_fetch(c["url"]):
            out.append((c, "fetch", None))
    return out


def _sib_raw(c: dict, src: str, text, run_pages: dict, got: dict) -> str | None:
    import zlib
    if src == "run":
        e = run_pages.get(siblings.canon_url(c["url"]))
        return zlib.decompress(e[1]).decode("utf-8", "ignore") if e else None
    if src == "fetch":
        g = got.get(c["url"]) or {}
        if g.get("status") == 200 and g.get("text") and site_pages.same_site(c["url"], g.get("final_url")):
            return g["text"]
        return None
    return text


def sibling_decide(con, d: dict, quote: str | None, pages: list[tuple], cited_blocks: list[str], today,
                   verdict: str = "gone") -> dict | None:
    """One missed deal against its venue's other pages: {kind: 'found', cand, src, page, how, quote} when the matcher
    finds it on one of them (on a page of the venue's own record a loose or facts match counts too: siblings.find_on);
    None otherwise (the verdict decides, as before). pages: [(candidate, source, page_of dict)]. Reads only (evidence
    quotes).
    (2026-11-27) verdict "changed" (the verdict read the offer on its page with other terms): only the row's cited
    quote counts (not another quote it once had for the sibling page), as written or loose, never a facts match. On
    the 11-27 replay the looser rules kept 3 changed offers both blind readers called rightly retired (Beckett's 3-9pm
    cocktails by the drinks page's own 4-8pm quote, Nalu Vida's and Solace's by facts alone)."""
    changed = verdict == "changed"
    if d.get("valid_to") and str(d["valid_to"])[:10] < today.isoformat():
        return None                     # an offer whose own end date has passed is never kept on another page
    from . import dated
    dsib = dated.switch("SIBLINGS")
    if SIBLINGS:
        usable = []
        best, rank = None, 9
        for c, src, pg in pages:
            bad = siblings.unusable(con, d, c["url"], pg, today) if dsib else None
            if bad:
                # (2026-11-25, dated listings and citation hygiene) never a page whose only dates are past, a template
                # placeholder URL, a page whose text is not this venue's any more, or another branch's page
                continue
            usable.append((c, src, pg))
            qs = [quote] if changed and quote else _sib_quotes(con, d, quote, c["url"])
            f = siblings.find_on(d, qs, pg, own=c.get("rel", "own") == "own")
            if f and dsib and dated.past_only(f[1], pg["text"], today, series_ok=False):
                continue                # found only inside past dated entries: not evidence that it is current
                                        # (review of #68: a recurrence under a passed date keeps nothing here)
            # (2026-11-27) the strongest match over all the pages wins, the first page within it: a quote-level match
            # anywhere, then a loose one, then the standing statement below, then a facts match (Mavericks' Friday
            # happy hour: "2pm - 5pm half off all drinks" on the Taco Tuesday page is a facts match; its own event
            # page has the quote)
            r = 9 if not f else 0 if f[0] in siblings.SIBLING_HOW else 1 if f[0] == "loose" else 3
            if r < rank:
                best, rank = {"kind": "found", "cand": c, "src": src, "page": pg, "how": f[0], "quote": f[1]}, r
        if rank <= 1:
            return best
        if dsib and not changed:
            # the offer stated in other words outside any dated entry ("happy hour tue-sun 4-7pm" for a stored
            # "Friday happy hour 4-7pm" whose own quote was a 2024 event): dated.standing_cover
            for c, src, pg in usable:
                sc = dated.standing_cover(d, pg["text"], today)
                if sc:
                    return {"kind": "found", "cand": c, "src": src, "page": pg, "how": "standing", "quote": sc}
        if best:
            return best
    return None


def _repointable(c: dict, src: str, pg: dict) -> bool:
    """The morning refresh can read the sibling as a page (a watch outcome that is not thin / failed, or raw HTML that
    would not be thin): a deal cited there is checked every morning. A thin page would leave it unread for good."""
    if c.get("outcome") in ("thin", "failed", "refused", "skipped"):
        return False
    if src in ("run", "fetch") and siblings.is_html(pg.get("raw")):
        return sum(len(b) for b in pg["blocks"]) >= watch.MIN_CHARS
    return c.get("outcome") in ("new", "unchanged_hash", "unchanged_304", "changed", "rebaselined", "linked")


def keep_on_sibling(con, p: dict, dec: dict, now: str, res: dict, rep=None, tiers=None, source: str = "refresh",
                    why: str | None = None) -> str:
    """A deal found on another page of its venue's site: kept, confirmed there. When the refresh can read that page
    every morning, the deal is cited there from now on (writer.repoint: evidence, v2 spans, a deal_change
    `repointed` row; deal_refresh and page_watch follow), so tomorrow's refresh reads the right page. Otherwise
    (a thin page) it is confirmed without moving its link (`sibling_kept`). Writes; the caller commits."""
    from . import tiers as _tiers
    tiers = tiers or _tiers
    did, c, pg = p["deal_id"], dec["cand"], dec["page"]
    old = p["url"]
    new = c["url"]
    q = siblings.quote_from(p["row"], dec["how"], dec["quote"], pg)
    sc = res.setdefault("siblings", {})
    why = why or f"missed twice on {old}; found on the venue's page {new} ({dec['how']}, text {dec['src']})"
    if _repointable(c, dec["src"], pg):
        # (review of #65) a saved sibling text (site_page / snapshot, under 26 h) is located on too: without it the old
        # page's spans stayed and the next morning checked them against the new page
        writer.repoint(con, did, old, new, q, source=source, reason=why, at=now, page_text=pg["tier_text"])
        writer.seen_present(con, did, new, now)
        ph = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (new,)).fetchone()
        con.execute("UPDATE deal_refresh SET url=?, linked_at=?, verdict='present', how=?, page_hash=?, confirmed_at=?, "
                    "checked_at=?, misses=0, first_miss_at=NULL, last_miss_at=NULL, reason=NULL, verdict_at=NULL "
                    "WHERE deal_id=?", (new, now, f"sibling:{dec['how']}", (ph[0] if ph and dec["src"] == "run" else None),
                                        now, now, did))
        due = (datetime.now(timezone.utc) + timedelta(hours=DAILY_H)).isoformat(timespec="seconds")
        if con.execute("SELECT 1 FROM page_watch WHERE url=?", (new,)).fetchone():
            con.execute("UPDATE page_watch SET next_due=MIN(COALESCE(next_due, ?), ?), interval_h=MIN(COALESCE(interval_h, ?), ?), "
                        "outcome=CASE WHEN outcome='screened_none' THEN 'linked' ELSE outcome END WHERE url=?",
                        (due, due, DAILY_H, DAILY_H, new))
        else:
            con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome, next_due, interval_h, checks, changes, "
                        "norm_v) VALUES (?, 'venue', ?, 'linked', ?, ?, 0, 0, ?)",
                        (new, p.get("venue_id") or p["row"].get("venue_id"), now, DAILY_H, watch.NORM_V))
        tiers.tier_deal(con, did, pg["tier_text"], now, url=new)
        verdict = "kept_on_sibling_repointed"
        sc["repointed"] = sc.get("repointed", 0) + 1
    else:
        writer.seen_present(con, did, old, now)
        t = writer.terms_of(con, did)
        writer.log_change(con, did, "sibling_confirmed", source, t, t, new,
                          reason=f"{why}; that page reads thin, so the link stays on {old}")
        con.execute("UPDATE deal_refresh SET verdict='present', how=?, confirmed_at=?, checked_at=?, misses=0, "
                    "first_miss_at=NULL, last_miss_at=NULL, reason=NULL, verdict_at=NULL WHERE deal_id=?",
                    (f"sibling_kept:{dec['how']}", now, now, did))
        verdict = "kept_on_sibling"
        sc["kept_not_repointed"] = sc.get("kept_not_repointed", 0) + 1
    keep_pages(con, did, now, "repointed" if verdict == "kept_on_sibling_repointed" else "sibling_confirmed",
               [(old, "cited", p.get("page_text")), (new, "sibling", pg.get("tier_text") or pg.get("text"))])
    sc["found"] = sc.get("found", 0) + 1
    c2 = res.setdefault("deals", {}).setdefault("confirmed", {})
    c2["sibling"] = c2.get("sibling", 0) + 1
    if rep:
        rep.write(json.dumps({"deal_id": did, "venue_id": p.get("venue_id"), "title": p.get("title"), "url": old,
                              "quote": p.get("quote"), "verdict": verdict, "reason": p.get("reason"), "at": now,
                              "sibling": new, "sibling_quote": q, "how": dec["how"], "text_from": dec["src"]}) + "\n")
    return verdict


def sib_fetch_state() -> dict:
    """(review of #65) One run's sibling reads: requests asked per venue and in all (every request sent counts, a
    refusal or a 404 too), and the pages already tried. Shared by every sibling_gate call of a run (a venue with two
    `gone` pages got 2 reads per page, not per venue, and a refused read did not count toward the run's cap)."""
    return {"by_venue": {}, "asked": 0, "tried": set()}


def _sib_plan(state: dict, venue_id, url: str, enabled: bool, deadline: float | None = None) -> bool:
    k = siblings.canon_url(url)
    if not enabled or k in state["tried"] or state["by_venue"].get(venue_id, 0) >= siblings.FETCH_PER_VENUE or \
            state["asked"] >= siblings.FETCH_RUN_CAP or (deadline is not None and time.monotonic() > deadline):
        return False
    state["tried"].add(k)
    state["by_venue"][venue_id] = state["by_venue"].get(venue_id, 0) + 1
    state["asked"] += 1
    return True


def _sib_keep_read(run_pages: dict, got: dict) -> None:
    """A sibling read this run is the run's own read for every later page of the venue: never asked twice."""
    import zlib
    for u, g in got.items():
        if g.get("status") == 200 and g.get("text") and site_pages.same_site(u, g.get("final_url")):
            run_pages[siblings.canon_url(u)] = (u, zlib.compress(g["text"].encode("utf-8", "ignore"), 1))


def sibling_gate(con, t: dict, raw: str | None, rows: list[dict], run_pages: dict, res: dict, rep=None, tiers=None,
                 fetch=None, deadline: float | None = None, today=None, state: dict | None = None) -> set[str]:
    """The gate's look at the venue's other pages for the deals of one page the verdict just called "gone" (rows:
    their gate entries), before anything is retired. Pages read this run come from run_pages; a saved text
    (site_page / snapshot) read within siblings.HELD_FRESH_H counts as read; any other known page of the site is read
    once now through `fetch` (watch.fetch -> verify._get: robots, pace, rests and the run's network cap as every
    refresh read), at most siblings.FETCH_PER_VENUE a venue (and FETCH_RUN_CAP a run, unlimited since 2026-11-27),
    and only inside the run's wall (none by default).
    (2026-11-27) saved texts up to siblings.HELD_FRESH_H (7 days) old count, and the other pages the rows already cite
    as evidence are candidates too; the fetch caps are unchanged. A row whose verdict was "changed" (p["_verdict"]) is
    kept only by its own cited quote (sibling_decide). Returns the ids kept (keep_on_sibling); the rest go to settle
    as before. Writes; caller commits."""
    sc = res.setdefault("siblings", {})
    for k in ("pages_gone", "venues", "pages_run", "pages_held", "pages_fetched", "fetch_refused", "found", "repointed",
              "kept_not_repointed"):
        sc.setdefault(k, 0)
    sc["pages_gone"] += 1
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (t.get("owner"),)).fetchone()
    if not v:
        return set()
    if today is None:
        from . import discover
        today = discover._local_today(v["lat"], v["lon"]).date()
    sc["venues"] += 1
    state = state if state is not None else sib_fetch_state()

    # (2026-11-27) a page whose at-risk rows were all judged "changed" is checked on texts in hand only: no new reads
    fetch_ok = fetch is not None and any(p.get("_verdict") != "changed" for p in rows)

    def plan_fetch(u):
        return _sib_plan(state, t.get("owner"), u, fetch_ok, deadline)
    extra = []
    for p in rows:
        for (u,) in con.execute("SELECT url FROM evidence WHERE deal_id=?", (p["deal_id"],)):
            if u and u not in extra:
                extra.append(u)
    ps = sibling_pages(con, t.get("owner"), t["url"], run_pages, plan_fetch, siblings.since_iso(), extra)
    want = [c["url"] for c, src, _x in ps if src == "fetch"]
    got: dict = {}
    if want:
        got = fetch([{"url": u, "etag": None, "last_modified": None} for u in want]) or {}
        _sib_keep_read(run_pages, got)
        at = store.now_iso()
        for u, g in got.items():
            if g.get("refused"):        # (as refresh-reeval --fetch) the host rests for the refresh's REFUSED_REST_H
                sc["fetch_refused"] += 1
                _refused_row(con, u, at)
            elif not g.get("skipped"):
                sc["pages_fetched"] += 1
    pages = []
    for c, src, text in ps:
        body = _sib_raw(c, src, text, run_pages, got)
        if body:
            if src == "run":
                sc["pages_run"] += 1
            elif src != "fetch":
                sc["pages_held"] += 1
            pages.append((c, src, siblings.page_of(body)))
    cited = verdict_blocks(raw) if raw else []
    kept: set[str] = set()
    now = store.now_iso()
    for p in rows:
        dec = sibling_decide(con, p["row"], p.get("quote"), pages, cited, today, verdict=p.get("_verdict") or "gone")
        if dec and dec["kind"] == "found":
            keep_on_sibling(con, p, dec, now, res, rep, tiers)
            kept.add(p["deal_id"])
        else:
            # the sibling pages looked at go with a retirement's evidence (keep_pages, in settle)
            p["_sib_texts"] = [(c["url"], pg.get("tier_text") or pg.get("text")) for c, _src, pg in pages]
    return kept


# ------------------------------------------------------------------------------------------------ re-evaluate
def _retired(con, since: str | None, ids: list[str] | None) -> list[dict]:
    """Deals the refresh retired (deal_refresh verdict expired, the deal still expired, meta rej refresh_absent), since
    a time or by id, with their stored quote, refresh state and the latest unrestored evidence row, if any."""
    q = ("SELECT d.*, r.url AS r_url, r.verdict AS r_verdict, r.how AS r_how, r.page_hash AS r_hash, r.misses AS r_misses, "
         "r.first_miss_at AS r_first_miss, r.last_miss_at AS r_last_miss, r.checked_at AS r_checked, r.reason AS r_reason, "
         "(SELECT e.quote FROM evidence e WHERE e.deal_id=d.deal_id AND e.url=r.url) AS r_quote "
         "FROM deal_refresh r JOIN deals d USING(deal_id) WHERE r.verdict='expired' AND d.status='expired' AND "
         "EXISTS (SELECT 1 FROM meta m WHERE m.k='rej:'||d.deal_id AND m.v LIKE 'refresh_absent:%')")
    args: list = []
    if since:
        q += " AND r.checked_at >= ?"
        args.append(since)
    rows = [dict(r) for r in con.execute(q + " ORDER BY r.url, d.deal_id", args)]
    if ids is not None:
        want = set(ids)
        rows = [r for r in rows if r["deal_id"] in want]
    for r in rows:
        e = con.execute("SELECT * FROM refresh_retirement WHERE deal_id=? AND restored_at IS NULL ORDER BY retired_at DESC "
                        "LIMIT 1", (r["deal_id"],)).fetchone()
        r["_evidence"] = dict(e) if e else None
    return rows


def _retired_rule(reason: str | None) -> str:
    """The matcher rule named in a retirement's recorded reason (old and new wording alike)."""
    m = re.search(r"\b(past_dated|quote_gone|price_changed)\b", reason or "")
    return m.group(1) if m else "unknown"


def _saved_pages(path: str | None) -> dict[str, str]:
    """{url: page} from a SQLite file with table page(url, text, ...): raw HTML (refresh --save-pages of the re-read
    script, the audit's pages) or visible text (`jobs tiers --save-pages`)."""
    if not path:
        return {}
    import sqlite3
    c = sqlite3.connect(path)
    return {u: t for u, t in c.execute("SELECT url, text FROM page") if t}


def reevaluate(con=None, since: str | None = None, ids: list[str] | None = None, pages: str | None = None,
               fetch: bool = False, use_llm: bool = True, apply: bool = False, usd: float = 1.0,
               report: str | None = None) -> dict:
    """`jobs refresh-reeval`: judge past refresh retirements again with the current rules, and (apply) restore those
    the current rules would not retire. Dry run by default (no deal writes; the LLM verdicts are still asked unless
    use_llm is False). Page text, first found first: `pages` (a saved-pages SQLite file), a fetch through watch.fetch
    -> verify._get (fetch=True: robots.txt, pacing, rests honoured), the retirement's own saved excerpt.
      found again by the matcher (the quote, its prices, not past-dated) -> restore, present
      no readable text, or no verdict (LLM off, an error, the budget)   -> restore, expiring (the next morning's gate
                                                                           decides; served as a lead meanwhile)
      verdict present                                                    -> restore, present
      verdict less_detail / unclear                                      -> restore, expiring
      verdict gone / changed                                             -> stays retired (evidence saved on apply)
    A deal another active row of its venue now carries (same quote on the same page) is not restored (`replaced`).
    Returns counts by outcome and by the retirement's rule, and the decisions (also JSON lines to `report`)."""
    import zlib
    from . import discover, jobs, tiers
    con = con or store.connect()
    rows = _retired(con, since, ids)
    saved = _saved_pages(pages)
    got: dict = {}
    if fetch:
        want = sorted({r["r_url"] for r in rows if r["r_url"] not in saved})
        skip = watch.rest_skip(con)
        for i in range(0, len(want), SLICE):
            got.update(watch.fetch([{"url": u, "etag": None, "last_modified": None} for u in want[i:i + SLICE]], skip=skip))
        # (review of #54) a refusal rests the host for the refresh's REFUSED_REST_H, dry run or not: livefetch's
        # shared rest file holds it for an hour only, and the next morning's refresh must not ask that host again
        at = store.now_iso()
        for u, g in got.items():
            if g.get("refused"):
                _refused_row(con, u, at)
        con.commit()
    out = {"retired": len(rows), "apply": apply, "outcomes": {}, "by_rule": {}, "text_from": {}, "calls": 0,
           "cost_usd": 0.0, "decisions": [], "sibling_reads": 0, "sibling_pages": 0, "repointed": 0}
    import zlib as _z
    saved_z = {siblings.canon_url(k): (k, _z.compress(v.encode("utf-8", "ignore"), 1)) for k, v in saved.items()}
    sib_dec: dict[str, dict] = {}
    sib_state, sib_skip = sib_fetch_state(), [None]     # (review of #65) per venue and per run, across its pages
    rep = open(report, "w") if report else None
    by_url: dict[str, list[dict]] = {}
    for r in rows:
        by_url.setdefault(r["r_url"], []).append(r)
    now = store.now_iso()
    for u, ds in by_url.items():
        raw, src = None, None
        if u in saved:
            raw, src = saved[u], "saved_pages"
        elif (got.get(u) or {}).get("status") == 200 and got[u].get("text"):
            raw, src = got[u]["text"], "fetched"
        ev_text = next((zlib.decompress(r["_evidence"]["excerpt"]).decode("utf-8") for r in ds
                        if r["_evidence"] and r["_evidence"].get("excerpt")), None)
        if raw is None and ev_text:
            raw, src = ev_text, "retirement_evidence"
        is_html = bool(raw) and "<" in raw[:5000] and \
            bool(re.search(r"<(?:html|body|div|p|span|head|meta)\b", raw[:20000], re.I))
        if is_html:
            blocks = watch.normalise(raw)
            text = verify.page_text(raw)
        elif raw is not None:
            blocks = [b for b in (x.strip() for x in raw.split("\n")) if b]
            text = verify._fold(raw)
        else:
            blocks, text = [], ""
        out["text_from"][src or "none"] = out["text_from"].get(src or "none", 0) + len(ds)
        tight, norm = verify._tight(text), "\n".join(blocks)
        vb = page_blocks(raw) if raw is not None else []
        decided: dict[str, tuple[str, str, dict | None]] = {}
        undecided = []
        for d in ds:
            if len(text) < tiers.THIN_PAGE:
                decided[d["deal_id"]] = ("restore_expiring", "no readable page text", None)
                continue
            ok, how, reason = judge_deal(d, d.get("r_quote"), raw or text, text, tight, norm, vb)
            if ok:
                decided[d["deal_id"]] = ("restore_present", f"matcher: {how}", None)
            else:
                d["_reason"] = d["_miss"] = reason
                undecided.append(d)
        verdicts, gate, call_cost = None, None, 0.0
        vrow = con.execute("SELECT * FROM venues WHERE venue_id=?", (ds[0]["venue_id"],)).fetchone()
        vd = dict(vrow) if vrow else {"name": "?"}
        local = discover._local_today(vd["lat"], vd["lon"]) if vrow else datetime.now(timezone.utc)
        if undecided and SIBLINGS and vrow:
            # (2026-11-24, op59) the venue's other pages of the site, as the morning gate reads them: the saved pages
            # given (--pages), a saved text read since a day before the retirement, or (--fetch) one read now
            first = min(str((d["_evidence"] or {}).get("retired_at") or d.get("r_checked") or now) for d in undecided)
            try:
                since = siblings.since_iso(now=datetime.fromisoformat(first))
            except ValueError:
                since = siblings.since_iso()
            def plan_fetch(x, vid=ds[0]["venue_id"]):
                return _sib_plan(sib_state, vid, x, bool(fetch))
            ps = sibling_pages(con, ds[0]["venue_id"], u, saved_z, plan_fetch, since)
            want = [c["url"] for c, src, _x in ps if src == "fetch"]
            if want and sib_skip[0] is None:
                sib_skip[0] = watch.rest_skip(con)
            sgot = watch.fetch([{"url": x, "etag": None, "last_modified": None} for x in want],
                               skip=sib_skip[0]) if want else {}
            out["sibling_reads"] = sib_state["asked"]
            _sib_keep_read(saved_z, sgot)
            for x, g in sgot.items():
                if g.get("refused"):
                    _refused_row(con, x, store.now_iso())
            pages = [(c, src, siblings.page_of(b)) for c, src, t0 in ps
                     for b in [_sib_raw(c, src, t0, saved_z, sgot)] if b]
            out["sibling_pages"] += len(pages)
            cited_blocks = verdict_blocks(raw) if is_html else blocks
            left = []
            for d in undecided:
                if ((d["_evidence"] or {}).get("verdict")) == "changed":
                    # (review of #65) a `changed` retirement is not second-guessed by another page here (on a copy,
                    # reeval re-opened The Laurels' 3-7pm row beside its active 10am-7pm replacement). (2026-11-27) The
                    # morning gate now checks a "changed" verdict's sibling pages before any replacement is built
                    left.append(d)
                    continue
                dec = sibling_decide(con, d, d.get("r_quote"), pages, cited_blocks, local.date())
                if dec and dec["kind"] == "found":
                    sib_dec[d["deal_id"]] = dec
                    decided[d["deal_id"]] = ("restore_present", f"found on the venue's page {dec['cand']['url']} "
                                             f"({dec['how']}, text {dec['src']})", None)
                else:
                    left.append(d)
            undecided = left
        if undecided:
            vt, kind = verdict_text(undecided, blocks, raw if is_html else "", [])
            gate = {"text": vt, "kind": kind, "chars": len(norm)}
            # (2026-11-23, op55) the verdict's spend is upkeep's: on its ledger (key refresh_reeval), under its daily
            # ceiling (ATLAS_UPKEEP_DAILY_USD) as well as this run's --usd; a dry run's calls cost the same and are
            # recorded (op55's live run spent $0.42 that the ledger never saw)
            why_not = None if use_llm and out["cost_usd"] < usd else "off or --usd reached"
            if why_not is None:
                spent = jobs.spend_by_day(con, upkeep=True).get(jobs._now().date().isoformat(), 0.0)
                if jobs.UPKEEP_DAILY_USD is not None and spent >= jobs.UPKEEP_DAILY_USD:
                    why_not = out["llm_skipped"] = (f"upkeep daily ceiling ${jobs.UPKEEP_DAILY_USD:.2f} reached "
                                                    f"(${spent:.2f} spent today)")
            if why_not is None:
                verdicts, vm = ask_verdicts(vd, u, undecided, vt, kind, local)
                out["calls"] += 1
                call_cost = float(vm.get("cost_usd") or 0)
                out["cost_usd"] = round(out["cost_usd"] + call_cost, 6)
                jobs.record_upkeep_spend(con, "refresh_reeval", call_cost)
        else:
            # (2026-11-23, op55) the matcher decided every deal of the page: the restoration's evidence is the same
            # bounded page text a verdict would have read
            vt, kind = verdict_text(ds, blocks, raw if is_html else "", [])
            gate = {"text": vt, "kind": kind, "chars": len(norm)}
        for d in undecided:
            v = (verdicts or {}).get(d["deal_id"])
            if not v:
                decided[d["deal_id"]] = ("restore_expiring", "no verdict", None)
            elif v["verdict"] in RETIRE_VERDICTS:
                decided[d["deal_id"]] = ("keep_retired", f"verdict {v['verdict']}", v)
            elif v["verdict"] == "present":
                decided[d["deal_id"]] = ("restore_present", "verdict present", v)
            else:
                decided[d["deal_id"]] = ("restore_expiring", f"verdict {v['verdict']}", v)
        for d in ds:
            did = d["deal_id"]
            act, why, v = decided[did]
            if act != "keep_retired" and d.get("r_quote") and con.execute(
                    "SELECT 1 FROM evidence e JOIN deals x USING(deal_id) WHERE x.status='active' AND x.venue_id=? AND "
                    "e.url=? AND e.quote=? AND x.deal_id != ?", (d["venue_id"], u, d["r_quote"], did)).fetchone():
                act, why = "replaced", "an active row of the venue carries the same quote"
            rule = _retired_rule(d.get("r_reason"))
            out["outcomes"][act] = out["outcomes"].get(act, 0) + 1
            br = out["by_rule"].setdefault(rule, {})
            br[act] = br.get(act, 0) + 1
            rec = {"deal_id": did, "venue_id": d["venue_id"], "title": d["title"], "url": u, "rule": rule,
                   "action": act, "why": why, "verdict": v, "text_from": src, "retired_reason": d.get("r_reason"),
                   "matcher_now": d.get("_reason")}
            out["decisions"].append(rec)
            if rep:
                rep.write(json.dumps(rec, default=str) + "\n")
            if not apply or act == "replaced":
                continue
            p = {"url": u, "reason": d.get("_reason") or d.get("r_reason"), "page_hash": d.get("r_hash")}
            if not d["_evidence"]:
                # a retirement made before its evidence was kept: its record now, with the text it was judged on
                con.execute("INSERT OR IGNORE INTO refresh_retirement (deal_id, retired_at, url, rule, reason, prior) "
                            "VALUES (?,?,?,?,?,?)", (did, d.get("r_checked") or now, u, rule,
                                                     (d.get("r_reason") or "")[:400], json.dumps({"verdict": "expiring"})))
            ret_at = (d["_evidence"] or {}).get("retired_at") or d.get("r_checked") or now
            if act == "keep_retired":
                if not d["_evidence"] or not d["_evidence"].get("verdict"):
                    con.execute("UPDATE refresh_retirement SET verdict=?, verdict_quote=?, verdict_note=?, model=?, "
                                "text_kind=?, page_chars=?, excerpt=? WHERE deal_id=? AND retired_at=?",
                                (v["verdict"], v.get("quote"), v.get("note"), RETIRE_MODEL, (gate or {}).get("kind"),
                                 (gate or {}).get("chars"),
                                 zlib.compress(((gate or {}).get("text") or "").encode("utf-8"), 9), did, ret_at))
                continue
            writer.set_status(con, did, "active", source="refresh-reeval", reason=f"{act}: {why}", url=u)
            con.execute("DELETE FROM meta WHERE k=?", (f"rej:{did}",))
            sd = sib_dec.get(did)
            if act == "restore_present":
                con.execute("UPDATE deal_refresh SET verdict='present', how=?, confirmed_at=?, checked_at=?, misses=0, "
                            "first_miss_at=NULL, last_miss_at=NULL, reason=NULL WHERE deal_id=?",
                            ("reeval", now, now, did))
                if sd:      # (op59) cited from now on where it was found (writer.repoint), as the morning gate does
                    scratch: dict = {}
                    keep_on_sibling(con, {"deal_id": did, "url": u, "row": d, "venue_id": d["venue_id"],
                                          "title": d.get("title"), "quote": d.get("r_quote"), "reason": why},
                                    sd, now, scratch, None, tiers, source="refresh-reeval")
                    out["repointed"] += (scratch.get("siblings") or {}).get("repointed", 0)
            else:
                con.execute("UPDATE deal_refresh SET verdict='expiring', how=?, misses=MAX(COALESCE(misses,0)-1, 1), "
                            "first_miss_at=COALESCE(first_miss_at, ?), reason=? WHERE deal_id=?",
                            ((f"kept:{v['verdict']}" + ("_invalid" if v["verdict"] == "changed" else "")) if v else None,
                             now, f"restored by refresh-reeval: {why}"[:400], did))
            con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND retired_at=?",
                        (now, f"refresh-reeval: {act}: {why}"[:200], did, ret_at))
            # (2026-11-23, op55) a restoration keeps its evidence as a retirement does: the page text it was decided
            # on, where that text came from, the rule or verdict, the model and the call's cost (op55 restored 39 deals
            # with none, and re-took their pages to audit them)
            gtext = (gate or {}).get("text") or ""
            gkind, gsrc = (gate or {}).get("kind"), src
            if sd:          # the evidence of a sibling restoration is the sibling page's text it was found on
                gtext, gkind = "\n".join(sd["page"]["vblocks"])[:VERDICT_CHARS], f"sibling page {sd['cand']['url']}"
                gsrc = f"sibling:{sd['src']}"
            con.execute("INSERT OR REPLACE INTO refresh_restoration (deal_id, restored_at, retired_at, url, action, how, "
                        "verdict, verdict_quote, verdict_note, model, text_kind, text_from, page_chars, excerpt, cost_usd) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (did, now, ret_at, u, act, why[:300], (v or {}).get("verdict"), (v or {}).get("quote"),
                         (v or {}).get("note"), RETIRE_MODEL if v else None, gkind, gsrc,
                         (gate or {}).get("chars"), zlib.compress(gtext.encode("utf-8"), 9) if gtext else None,
                         round(call_cost / max(1, len(undecided)), 6) if v else 0.0))
            if sd:
                continue        # tiered on the sibling page by keep_on_sibling
            if text and len(text) >= tiers.THIN_PAGE and src != "retirement_evidence":
                tiers.tier_deal(con, did, text[:300_000], now, url=u)
        if apply:
            # (review of #58) a restoration never re-activates a deal the owner rejected (`jobs deal-override`)
            from . import overrides
            overrides.reapply(con, commit=False)
            con.commit()
    if rep:
        rep.close()
    return out


# ------------------------------------------------------------------------------------------------ status
def status(con=None) -> dict:
    """`jobs refresh-status`: links, pages due / overdue / never read, held sites due, verdicts, and the last run."""
    con = con or store.connect()
    now = datetime.now(timezone.utc)
    iso = now.isoformat(timespec="seconds")
    over = (now - timedelta(hours=OVERDUE_H)).isoformat(timespec="seconds")
    active = con.execute("SELECT COUNT(*) FROM deals WHERE status='active' AND scope='venue' AND "
                         "COALESCE(found_by,'') != 'osm:happy_hours'").fetchone()[0]
    lk = con.execute("SELECT SUM(r.blocked IS NULL), SUM(r.blocked IS NOT NULL) FROM deal_refresh r JOIN deals d "
                     "USING(deal_id) WHERE d.status='active'").fetchone()
    blocked = dict(con.execute("SELECT r.blocked, COUNT(*) FROM deal_refresh r JOIN deals d USING(deal_id) WHERE "
                               "d.status='active' AND r.blocked IS NOT NULL GROUP BY 1").fetchall())
    verdicts = dict(con.execute("SELECT COALESCE(r.verdict, 'not read yet'), COUNT(*) FROM deal_refresh r JOIN deals d "
                                "USING(deal_id) WHERE d.status='active' AND r.blocked IS NULL GROUP BY 1").fetchall())
    pg = con.execute(
        "SELECT COUNT(*), SUM(COALESCE(next_due,'') <= ?), SUM(COALESCE(next_due,'') <= ?), SUM(checked_at IS NULL), "
        f"SUM(needs_extract AND NOT {watch.DEAD_UNREAD_SQL}), SUM(etag IS NOT NULL OR last_modified IS NOT NULL), "
        f"SUM({watch.DEAD_UNREAD_SQL}), SUM(needs_extract AND page_hash IS NOT NULL AND outcome IN "
        "('new', 'unchanged_hash', 'changed', 'rebaselined')) FROM page_watch WHERE scope='venue' "
        "AND outcome != 'screened_none' AND owner IS NOT NULL", (iso, over)).fetchone()
    # (2026-11-26) requested re-reads (page_reread): asked, done, pending, and why the pending ones were not done
    rr = con.execute("SELECT COUNT(*), SUM(done_at IS NOT NULL AND result NOT LIKE 'gave up%'), SUM(done_at IS NULL), "
                     "SUM(result LIKE 'gave up%') FROM page_reread").fetchone()
    rr_why: dict = {}
    for (w,) in con.execute("SELECT last_try FROM page_reread WHERE done_at IS NULL"):
        k = re.sub(r":.*", "", w or "not tried yet")
        rr_why[k] = rr_why.get(k, 0) + 1
    # (review of #71) owner-held rows whose terms a done re-read changed, still held: the operator reads the new terms
    # and lifts the hold (`jobs deal-override <id> restore`), which then serves the tier judged on the new terms
    from . import overrides
    held_changed = []
    for (h,) in con.execute("SELECT held FROM page_reread WHERE done_at IS NOT NULL AND held IS NOT NULL"):
        held_changed += [x["deal_id"] for x in json.loads(h) if x.get("changed")]
    held_changed = sorted(overrides.in_force(con, held_changed))
    held_due = con.execute("SELECT COUNT(*) FROM page_watch WHERE outcome='screened_none' AND error='no_offer_stored' "
                           f"AND (checked_at IS NULL OR {HELD_TRIED_SQL} <= ?)",
                           ((now - timedelta(hours=HELD_CHECK_H)).isoformat(timespec="seconds"),)).fetchone()[0]
    held_reread = con.execute("SELECT COUNT(*) FROM page_watch WHERE outcome='screened_none' AND error='no_offer_stored' "
                              "AND checked_at IS NOT NULL AND COALESCE(extracted_at, checked_at) <= ?",
                              (held_reread_cut(now),)).fetchone()[0]
    from . import refresh_audit
    audit = refresh_audit.last(con)
    fresh = con.execute("SELECT COUNT(*) FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.status='active' AND "
                        "r.blocked IS NULL AND r.verdict='present' AND r.confirmed_at >= ?", (over,)).fetchone()[0]
    try:
        last = json.loads((con.execute("SELECT v FROM meta WHERE k='refresh:last'").fetchone() or ["{}"])[0])
    except ValueError:
        last = {}
    from . import jobs
    day = now.date().isoformat()
    ledger = sum(max(0.0, float(v)) for k, v in con.execute("SELECT k, v FROM meta WHERE k >= ? AND k < ?",
                                                            (f"spend:{day}:", f"spend:{day};"))
                 if k.endswith(":refresh@upkeep"))
    return {"active_local_deals": active, "linked": int(lk[0] or 0), "blocked": blocked,
            "without_link": active - int(lk[0] or 0) - int(lk[1] or 0),
            "confirmed_within_26h": fresh, "verdicts": verdicts,
            "pages": {"total": pg[0], "due": int(pg[1] or 0), "overdue_26h": int(pg[2] or 0), "never_read": int(pg[3] or 0),
                      "needs_extract": int(pg[4] or 0), "needs_extract_readable": int(pg[7] or 0),
                      "with_validators": int(pg[5] or 0), "dead_never_read": int(pg[6] or 0)},
            "rereads": {"asked": int(rr[0] or 0), "done": int(rr[1] or 0), "pending": int(rr[2] or 0),
                        "gave_up": int(rr[3] or 0), "pending_why": rr_why, "held_changed": held_changed},
            "held_no_offer_stored_due": held_due, "held_reread_due": held_reread,
            "subpages": con.execute("SELECT COUNT(*) FROM watch_subpage").fetchone()[0],
            "identity_pages": site_pages.coverage(con),
            "last_audit": {k: audit.get(k) for k in ("day", "verdict", "report", "cost_usd")} if audit else None,
            "last_run": {k: last.get(k) for k in ("started", "finished", "wall_s", "pages_targeted", "pages", "left_due",
                                                  "capped", "requests", "not_modified", "conditional", "refusals",
                                                  "outcomes", "deals", "triggers", "held", "subpages", "identity", "calls", "cost_usd",
                                                  "extract_skipped", "rereads")},
            "ledger_refresh_today_usd": round(ledger, 4),
            "upkeep_spend_today_usd": round(jobs.spend_by_day(con, upkeep=True).get(day, 0.0), 4),
            # (review of #65) the rows a human should read after a morning: re-pointed to another page of the site,
            # confirmed on one, and rewrites the page does not support (the rewrite guard's flags)
            "to_read_26h": dict(con.execute(
                "SELECT status, COUNT(*) FROM deal_change WHERE at >= ? AND status IN ('repointed', 'sibling_confirmed', "
                "'unverified', 'held', 'held_dated', 'dated_unverified', 'dated_slot', 'flagged') GROUP BY 1", (over,)).fetchall()),
            "write_checks_crashed": dict(con.execute(
                "SELECT substr(reason, 1, instr(reason, ':') - 1), COUNT(*) FROM deal_change WHERE at >= ? AND status=? "
                "GROUP BY 1", (over, writer.CRASHED)).fetchall()),
            # (2026-11-25) the full page texts kept with the last 26 h's decisions (decision_page), and the expiring rows
            # not served because their only support is past-dated
            "decision_pages_26h": tuple(con.execute("SELECT COUNT(*), COUNT(DISTINCT hash) FROM decision_page WHERE at >= ?",
                                                    (over,)).fetchone()),
            "past_dated_leads": con.execute("SELECT COUNT(*) FROM deal_refresh WHERE verdict='expiring' AND how=?",
                                            (PAST_LEAD,)).fetchone()[0],
            # (2026-11-27) active rows held from serving because the refresh itself doubts them (atlas/doubt.py)
            "held_on_doubt": doubt.counts(con, iso),
            "adjudicated": _adjudicated(con),
            "plain_hours": _plain_hours(con),
            "rescreen": _rescreen_status(con)}


def _rescreen_status(con) -> dict:
    try:
        from . import rescreen
        return rescreen.status(con)
    except Exception as ex:  # noqa: BLE001 - the status page never fails on this part
        return {"error": f"{type(ex).__name__}: {str(ex)[:120]}"}


def _rereads_line(r: dict, last: dict) -> str:
    why = ", ".join(f"{k} {n}" for k, n in sorted((r.get("pending_why") or {}).items(), key=lambda x: -x[1]))
    hc = r.get("held_changed") or []
    return (f"  requested re-reads (page_reread: always one LLM call): asked {r.get('asked', 0)}, done {r.get('done', 0)}, "
            f"pending {r.get('pending', 0)}{' (' + why + ')' if why else ''}, gave up {r.get('gave_up', 0)}; last run: "
            f"asked {last.get('asked', 0)}, done {last.get('done', 0)}, unreadable {last.get('unreadable', 0)}, not done "
            f"{last.get('not_done', 0)}" +
            (f"\n  owner-held rows a re-read changed, still unserved ({len(hc)}; read the new terms, then `jobs "
             f"deal-override <id> restore`): {', '.join(hc[:10])}{' ...' if len(hc) > 10 else ''}" if hc else ""))


def status_text(s: dict) -> str:
    """One page for the owner."""
    lr = s.get("last_run") or {}
    d = lr.get("deals") or {}
    tr = lr.get("triggers") or {}
    p = s["pages"]
    lines = [
        "Atlas morning refresh",
        f"  local deals: {s['active_local_deals']} active; {s['linked']} with a refresh link; "
        f"{sum(s['blocked'].values())} on a blocked page {s['blocked'] or ''}; {s['without_link']} without a link",
        f"  confirmed on their page within 26 h: {s['confirmed_within_26h']}; verdicts {s['verdicts']}",
        f"  pages: {p['total']} enrolled; due now {p['due']}; overdue >26 h {p['overdue_26h']}; never read {p['never_read']}; "
        f"waiting for extraction {p['needs_extract']} ({p.get('needs_extract_readable', 0)} readable at the last read); "
        f"dead links never read {p.get('dead_never_read', 0)} (404 / 410: not waiting); with validators {p['with_validators']}",
        _rereads_line(s.get("rereads") or {}, lr.get("rereads") or {}),
        f"  held 'offer words, nothing stored' sites due for the weekly hash check: {s['held_no_offer_stored_due']}; "
        f"for the fortnightly LLM re-read: {s.get('held_reread_due')}",
        _rescreen_line(s.get("rescreen") or {}),
        f"  happy-hour / specials subpages the refresh watches: {s.get('subpages')} (last run: "
        f"{(lr.get('subpages') or {}).get('enrolled', 0)} enrolled, {(lr.get('subpages') or {}).get('read', 0)} read)",
        _identity_line(s.get("identity_pages") or {}, lr.get("identity") or {}),
        f"  last run: {lr.get('started')} -> {lr.get('finished')} ({lr.get('wall_s')} s); pages {lr.get('pages')} of "
        f"{lr.get('pages_targeted')}, left due {lr.get('left_due')} (capped {lr.get('capped')}); requests {lr.get('requests')}; "
        f"304 {lr.get('not_modified')} of {lr.get('conditional')} conditional; refusals {lr.get('refusals')}",
        f"  deals: confirmed {d.get('confirmed')}; absent (first miss) {d.get('absent_first')}; absent again inside the "
        f"gap {d.get('absent_again')}; expired {d.get('expired')}; unread {d.get('unread')}",
        f"  LLM triggers on changed pages: {tr.get('before')} by the old rule -> {tr.get('after')} after the noise filter "
        f"(dropped {tr.get('dropped')}); calls {lr.get('calls')}, ${lr.get('cost_usd')}"
        + (f"; extraction stopped: {lr.get('extract_skipped')}" if lr.get("extract_skipped") else ""),
        f"  ledger today: refresh ${s['ledger_refresh_today_usd']}, all upkeep ${s['upkeep_spend_today_usd']}",
        "  last refresh audit: " + (f"{s['last_audit']['day']}: {s['last_audit']['verdict']} ({s['last_audit']['report']})"
                                    if s.get("last_audit") else "none yet (`jobs refresh-audit`)"),
        "  to read by hand (deal_change, last 26 h): " + (", ".join(f"{k} {v}" for k, v in sorted(s["to_read_26h"].items()))
                                                          if s.get("to_read_26h") else "none"),
        f"  decision pages kept (last 26 h): {(s.get('decision_pages_26h') or (0, 0))[0]} rows, "
        f"{(s.get('decision_pages_26h') or (0, 0))[1]} distinct texts; expiring rows not served (past-dated only): "
        f"{s.get('past_dated_leads', 0)}",
        "  write checks that crashed (last 26 h; each row held until its row check): " + (
            ", ".join(f"{k} {v}" for k, v in sorted(s["write_checks_crashed"].items())) or "none"),
        _hold_line(s.get("held_on_doubt") or {}),
        _adjudicated_line(s.get("adjudicated") or {}),
        plain.hours_line(s.get("plain_hours") or {}),
    ]
    return "\n".join(lines)


def _row_terms_on() -> bool:
    from . import row_terms
    return row_terms.on()


def _hold_line(h: dict) -> str:
    """Rows held from serving on the refresh's own doubt, by reason (atlas/doubt.py)."""
    if not doubt.ON:
        return "  held on doubt: off (ATLAS_REFRESH_HOLD=0)"
    sv = h.get("served_otherwise") or {}

    def by(x):
        return (f"dead page {x.get('dead_page', 0)}, verdict not applied {x.get('verdict_unapplied', 0)}, rewrite not "
                f"located {x.get('rewrite_unlocated', 0)}, open miss {x.get('open_miss', 0)}, still on page (absent twice, "
                f"quote on the page: review of #88) {x.get('still_on_page', 0)}, no stated offer "
                f"{x.get('no_stated_offer', 0)}, map gone {x.get('map_gone', 0)}, map renamed {x.get('map_renamed', 0)}, "
                f"notice {x.get('notice', 0)}" + (f", terms the page does not state (row_terms) {x.get('terms_doubt', 0)}"
                                                  if _row_terms_on() else "") +
                (f", not a deal by class (not_deal) {x.get('not_a_deal', 0)}" if x.get("not_a_deal") else "") +
                (f", closed day {x['closed_day']}" if x.get("closed_day") else "") +
                (f", hijacked site {x['hijacked']}" if x.get("hijacked") else ""))
    # (merge of #78) both figures: every doubted active row, and those the hold actually keeps out of answers (the rest
    # would be unserved anyway: an owner decision, an unserved tier, an expiring row past its bound)
    return (f"  held from serving on doubt: {h.get('total', 0)} doubted active rows ({by(h)}); of these "
            f"{sv.get('total', 0)} would otherwise be served ({by(sv)}); each clears when a later read confirms or "
            f"rewrites the row")


def _plain_hours(con) -> dict:
    """(2026-12-21, atlas/plain.py) of the rows an answer can call "on now", how many a re-read found wrong."""
    try:
        return plain.hours_report(con)
    except Exception as ex:  # noqa: BLE001 - the status page never fails on one figure
        return {"error": f"{type(ex).__name__}: {ex}"}


def _adjudicated(con) -> dict:
    try:
        from . import adjudicate
        return adjudicate.counts(con)
    except Exception as ex:  # noqa: BLE001 - the status page never fails on one figure
        return {"error": f"{type(ex).__name__}: {ex}"}


def _adjudicated_line(a: dict) -> str:
    """(2026-12-11, atlas/adjudicate.py) the machine verdicts on held rows that waited for a human read."""
    if a.get("error"):
        return f"  adjudicated held rows: unavailable ({a['error'][:80]})"
    return (f"  adjudicated held rows (two machine readers, no human step; active rows): served {a.get('serve', 0)}, "
            f"dropped {a.get('drop', 0)} (held, read again in 14 d or on a page change), readers split {a.get('split', 0)} "
            f"(held), no verdict yet {a.get('none', 0)}")


def _rescreen_line(s: dict) -> str:
    if not s or s.get("error"):
        return f"  rescreen of no-offer sites: status unavailable ({s.get('error') if s else 'none'})"
    from . import rescreen
    return rescreen.status_line(s)


def _identity_line(c: dict, last: dict) -> str:
    """Tier sites still without identity evidence (a saved home or contact page; site_pages.coverage)."""
    return (f"  venue identity: {c.get('with_saved_page')} of {c.get('tier_sites')} tier sites have a saved home / contact "
            f"page; lacking {c.get('lacking')} (watched, saved at its next read {c.get('watched_not_saved_yet')}; "
            f"enrolled, first read pending {c.get('enrolled_not_read_yet')}; first read failed or refused "
            f"{c.get('first_read_failed_or_refused')}; none {c.get('none')}); rows held back for it "
            f"{c.get('rows_waiting_on_identity')}; re-reads due {c.get('identity_rereads_due')} (last run: saved "
            f"{last.get('saved_from_watch', 0)} read anyway, {last.get('read', 0)} identity reads, "
            f"{last.get('enrolled_new', 0)} newly enrolled)")
