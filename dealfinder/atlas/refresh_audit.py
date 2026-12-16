"""The refresh audit: a sampled check of the morning refresh that does not trust it (`jobs refresh-audit`;
docs/DECISIONS.md 2026-11-20 "Refresh audit").

`jobs refresh` is cheap because it trusts two things: a stored quote still on the page means the deal is still on,
and a page whose offer blocks did not change (after the noise filter) has no new offer. Both can fail silently. Once
a week this job takes a seeded random sample of pages and checks them the expensive way:

1. **Sample** (`sample`): N pages (default 150) in five strata: enrolled pages the refresh saw change in the last
   CHANGED_DAYS (`changed`: the change checker's own test, whether it sent the change to the LLM or judged it noise;
   review of PR #48), enrolled offer pages with active stored deals (`offer`), enrolled pages with none (`none`), held
   "offer words, nothing stored" sites (`held`, page_watch screened_none / no_offer_stored), and pages of deals
   retired for being absent in the last RETIRED_DAYS (`retired`). Inside each
   stratum the draw is spread over cities in proportion (gazetteer boxes, else a 1-degree square). The site platform
   (Squarespace, Wix, WordPress ...) is read off the fetched HTML and reported per platform (post-stratified: nothing
   stored says a page's platform before it is read).
2. **Read fresh** through `watch.fetch` -> `verify._get` (honest User-Agent, robots.txt on every hop, per-host pace,
   the shared rest file, `watch.rest_skip`): unconditional, never around a refusal. A refused, failed, thin or cut read
   is reported and left out of every rate.
3. **Extract as if never seen**: the page's visible blocks (up to AUDIT_CHARS; a longer page sends its offer windows,
   `discover.deal_signal`) go to the production extraction call (`discover._extract_rows`, `claude -p`), under the
   upkeep budget class: `jobs.upkeep_room` before every call, '@upkeep' ledger rows keyed `refresh-audit`, and a
   per-run `usd` ceiling. Stored rows, quotes and the refresh's verdicts are never shown to the model.
4. **Compare** with the store (`compare`), with the matchers the store already uses, no new one: a fresh row is a
   stored deal when ingest's slot matcher (`discover.same_slot`, the score `assign_id` maps a reworded re-read onto the
   stored slot with) reaches its threshold, or when one quote holds the other (`refresh._covered`, the noise filter's
   "already stored" rule). Each page is classed: agrees; **silent miss** (an offer on the page that no stored row of
   the venue matches; with its cause: `checker` (the change detector cannot see it: the page was never hashed, or the
   offer is not in its blocks), `noise_filter` (the block was on the page at the last read and the filter drops it),
   `extraction` (the block was there and passes the filter: the trigger fired and the extraction did not store it, or
   it was there at the baseline, where the trigger never fires), `since_last_read` (the block is newer than the last
   read; the next run decides), and its blame: `refresh` (the refresh had a chance) or `coverage` (the original read
   missed it); a fresh row the store's basis reads as a menu price is never a miss (`deal_reading`)); **stale keep**
   (an active stored deal no fresh row matches and the refresh's matchers no longer find); **wrong retire** (a
   retired deal a fresh row matches); **drift** (matched, but the price, days or hours differ).
5. **Report**: data/reports/refresh-audit-<day>.md and .jsonl, rates with 95% intervals (Wilson per stratum; the
   page-level silent-miss rate weighted by stratum size with a seeded stratified bootstrap), the disagreements with
   their page quotes, and a one-line verdict against the thresholds. The LLM read is itself noisy, so every
   disagreement is a **candidate for a reader**, never a fact: a blind packet (<day>.packet.jsonl, the page text in
   <day>.pages.sqlite) asks one neutral question per item, with controls drawn from agreeing deals; the key (which
   side said what) is in <day>.key.jsonl. `score` turns readers' answers into true rates and the audit's false-alarm
   rate.

Writes nothing to deals or page_watch. `apply=True` only asks the refresh's next run to re-read the disagreeing pages
(refresh.request_reread: page_reread, plus page_watch.needs_extract). Holds the refresh's lock (meta `refresh:lock`) while it runs, so it
never overlaps a refresh; the last audit's date and verdict are meta `refresh_audit:last` (`jobs refresh-status`).
"""
from __future__ import annotations

import json
import math
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import refresh, store, verify, watch

N_PAGES = 150
# share of the sample per stratum. (review of PR #48) `changed`: enrolled pages the refresh saw change in the last
# CHANGED_DAYS, whether it sent them to the LLM or judged the change noise. Without it the change checker is tested
# only on the few sampled pages that happen to have changed (8 of 150 on the first run, 2 of them extracted).
MIX = {"offer": 0.45, "changed": 0.15, "none": 0.10, "held": 0.20, "retired": 0.10}
CHANGED_DAYS = 7            # a page changed this recently is in the `changed` stratum (the week since the last audit)
RETIRED_DAYS = 30           # a deal retired this recently counts for the wrong-retire check
AUDIT_CHARS = 14000   # page text per extraction call
RUN_USD = float("inf")      # (2026-11-27) was $3.00 an audit: no ceiling unless `--usd` is given by hand
# (2026-11-27) model calls at once (was 4): atlas/modelpool.workers(); the audit's fetch is done before, apart
PARALLEL = None
# silent_miss: the refresh's own misses (blame 'refresh') per offer page; coverage: every silent miss (the original
# reads' gap) is OVER only above this ceiling or when it rose by coverage_rise since the last audit; coverage_goal is
# the product's aim, printed for reference. (A rise of 10 points is about 1.8 standard errors of the week-to-week
# difference at ~90 offer pages a run: a chance alarm about one week in 25.)
THRESHOLDS = {"silent_miss": 0.05, "stale_keep": 0.03, "wrong_retire": 0.10, "coverage": 0.30, "coverage_rise": 0.10,
              "coverage_goal": 0.05}
MIN_N = 10                  # a rate over fewer units than this is reported, never judged
SLOT_MIN = 0.4              # discover.assign_id's threshold for "the same stored slot"
EXCERPT = 1500              # characters of page text around an item's quote in the reader packet
CONTROL_SHARE = 0.15        # agreeing deals mixed into the packet as controls
LEDGER_KEY = "refresh-audit"
_ROOT = Path(__file__).resolve().parents[2]

_PLATFORMS = [
    ("squarespace", re.compile(r"squarespace", re.I)),
    ("wix", re.compile(r"wixstatic|wix\.com|_wixCIDX|wix-warmup", re.I)),
    ("bentobox", re.compile(r"getbento|bentobox", re.I)),
    ("spothopper", re.compile(r"spothopper", re.I)),
    ("popmenu", re.compile(r"popmenu", re.I)),
    ("toast", re.compile(r"toasttab|toast-sites", re.I)),
    ("shopify", re.compile(r"cdn\.shopify|myshopify", re.I)),
    ("godaddy", re.compile(r"img1\.wsimg\.com|godaddy", re.I)),
    ("weebly", re.compile(r"weebly", re.I)),
    ("webflow", re.compile(r"webflow", re.I)),
    ("wordpress", re.compile(r"wp-content|wp-includes|wordpress", re.I)),
]


def platform_of(raw: str | None) -> str:
    head = (raw or "")[:400_000]
    for name, rx in _PLATFORMS:
        if rx.search(head):
            return name
    return "other" if raw else "unread"


_BOXES: dict | None = None


def city_of(lat, lon) -> str:
    """A gazetteer box (nyc, san-diego, ...), else the 1-degree square ('sq:40,-74')."""
    global _BOXES
    if _BOXES is None:
        try:
            _BOXES = json.loads((_ROOT / "data/seed/live_gazetteer.json").read_text()).get("boxes") or {}
        except (OSError, ValueError):
            _BOXES = {}
    if lat is None or lon is None:
        return "unknown"
    for name, (s, n, w, e) in _BOXES.items():
        if s <= lat <= n and w <= lon <= e:
            return name
    return f"sq:{math.floor(lat)},{math.floor(lon)}"


# ------------------------------------------------------------------------------------------------ statistics
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n <= 0:
        return None, None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)


def weighted_ratio(groups: dict[str, list[tuple[int, int]]], weights: dict[str, float], seed: int = 7,
                   reps: int = 2000) -> tuple[float | None, float | None, float | None]:
    """A stratified ratio estimate sum_h W_h * mean(num_h) / sum_h W_h * mean(den_h) over units (num, den) per stratum,
    with a seeded within-stratum bootstrap 95% interval. Pure."""
    def est(g):
        num = den = 0.0
        for h, units in g.items():
            if not units:
                continue
            w = weights.get(h, 0.0) / len(units)
            num += w * sum(u[0] for u in units)
            den += w * sum(u[1] for u in units)
        return num / den if den else None
    point = est(groups)
    if point is None:
        return None, None, None
    rnd = random.Random(seed)
    vals = []
    for _ in range(reps):
        b = {h: [u[rnd.randrange(len(u))] for _ in u] if u else [] for h, u in ((h, units) for h, units in groups.items())}
        v = est(b)
        if v is not None:
            vals.append(v)
    vals.sort()
    if not vals:
        return round(point, 4), None, None
    return round(point, 4), round(vals[int(0.025 * len(vals))], 4), round(vals[min(len(vals) - 1, int(0.975 * len(vals)))], 4)


# ------------------------------------------------------------------------------------------------ sample
def populations(con) -> dict[str, list[dict]]:
    """{stratum: [{url, owner}]} for the five strata (module doc). A page is in one stratum:
    changed > offer > retired > none; held apart."""
    ccut = (datetime.now(timezone.utc) - timedelta(days=CHANGED_DAYS)).isoformat(timespec="seconds")
    changed = {r[0]: r[1] for r in con.execute(
        "SELECT url, owner FROM page_watch WHERE scope='venue' AND outcome != 'screened_none' AND owner IS NOT NULL "
        "AND changed_at >= ?", (ccut,))}
    offer = {r[0]: r[1] for r in con.execute(
        "SELECT r.url, MIN(d.venue_id) FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.status='active' AND "
        "r.blocked IS NULL GROUP BY r.url") if r[0] not in changed}
    cut = (datetime.now(timezone.utc) - timedelta(days=RETIRED_DAYS)).isoformat(timespec="seconds")
    retired: dict[str, str] = {}
    for u, vid, rej in con.execute(
            "SELECT COALESCE(r.url, e.url), d.venue_id, m.v FROM deals d LEFT JOIN deal_refresh r USING(deal_id) "
            "LEFT JOIN evidence e ON e.deal_id=d.deal_id AND e.kind='venue_site' LEFT JOIN meta m ON m.k='rej:'||d.deal_id "
            "WHERE d.status='expired' AND d.scope='venue' AND COALESCE(d.last_checked, '') >= ? AND "
            "COALESCE(r.url, e.url) IS NOT NULL", (cut,)):
        if u not in offer and u not in changed and absence_retired(rej):
            retired.setdefault(u, vid)
    none = {r[0]: r[1] for r in con.execute(
        "SELECT url, owner FROM page_watch WHERE scope='venue' AND outcome != 'screened_none' AND owner IS NOT NULL")
        if r[0] not in offer and r[0] not in retired and r[0] not in changed}
    held = {r[0]: r[1] for r in con.execute(
        "SELECT url, owner FROM page_watch WHERE outcome='screened_none' AND error='no_offer_stored' AND owner IS NOT NULL")
        if r[0] not in offer and r[0] not in retired and r[0] not in changed}
    return {"changed": [{"url": u, "owner": o} for u, o in sorted(changed.items())],
            "offer": [{"url": u, "owner": o} for u, o in sorted(offer.items())],
            "none": [{"url": u, "owner": o} for u, o in sorted(none.items())],
            "held": [{"url": u, "owner": o} for u, o in sorted(held.items())],
            "retired": [{"url": u, "owner": o} for u, o in sorted(retired.items())]}


def _alloc(total: int, sizes: dict[str, int]) -> dict[str, int]:
    """Largest-remainder split of `total` over keys in proportion to sizes, never more than a key's size."""
    tot = sum(sizes.values())
    if not tot or total <= 0:
        return {k: 0 for k in sizes}
    raw = {k: total * v / tot for k, v in sizes.items()}
    out = {k: min(sizes[k], int(raw[k])) for k in sizes}
    for k in sorted(sizes, key=lambda k: -(raw[k] - int(raw[k]))):
        if sum(out.values()) >= min(total, tot):
            break
        if out[k] < sizes[k]:
            out[k] += 1
    while sum(out.values()) < min(total, tot):        # the rounding left room: fill where pages remain
        k = max((k for k in sizes if out[k] < sizes[k]), key=lambda k: sizes[k] - out[k])
        out[k] += 1
    return out


def sample(con, n: int = N_PAGES, seed: int = 20261120, mix: dict | None = None) -> tuple[list[dict], dict]:
    """The audit's pages: n split over the strata by `mix` (a stratum with fewer pages gives its room to the others),
    each stratum's share spread over cities in proportion, a seeded draw inside each city. Returns (pages, info) with
    info {stratum: {population, drawn}}. Pure but for reads."""
    mix = dict(mix or MIX)
    pops = populations(con)
    vrow = {}
    owners = {p["owner"] for ps in pops.values() for p in ps if p["owner"]}
    ol = list(owners)
    for i in range(0, len(ol), 500):
        chunk = ol[i:i + 500]
        for r in con.execute(f"SELECT venue_id, lat, lon FROM venues WHERE venue_id IN ({','.join('?' * len(chunk))})", chunk):
            vrow[r[0]] = (r[1], r[2])
    want = {h: min(len(pops[h]), int(round(n * mix.get(h, 0)))) for h in pops}
    room = n - sum(want.values())
    for h in sorted(pops, key=lambda h: -mix.get(h, 0)):        # a short stratum's room goes to the others
        if room <= 0:
            break
        add = min(room, len(pops[h]) - want[h])
        want[h] += add
        room -= add
    rnd = random.Random(seed)
    pages: list[dict] = []
    info = {}
    for h, ps in pops.items():
        by_city: dict[str, list[dict]] = {}
        for p in ps:
            lat, lon = vrow.get(p["owner"], (None, None))
            by_city.setdefault(city_of(lat, lon), []).append(p)
        take = _alloc(want[h], {c: len(v) for c, v in by_city.items()})
        for c in sorted(by_city):
            for p in rnd.sample(by_city[c], take[c]):
                pages.append({**p, "stratum": h, "city": c})
        info[h] = {"population": len(ps), "drawn": want[h]}
    return pages, info


# ------------------------------------------------------------------------------------------------ the store's side
def _quotes_of(con, ids: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for did, evs in store.deal_evidence(con, ids).items():
        out[did] = {e["url"]: e.get("quote") or "" for e in evs}
    return out


def stored_side(con, url: str, owner: str | None) -> dict:
    """What the store says about one page: active deals on it, deals retired in the last RETIRED_DAYS on it, and every
    non-rejected row of the venue (the silent-miss check: an offer stored from another page of the venue is no miss)
    in the shape `discover._existing` gives `assign_id`."""
    from . import discover
    cut = (datetime.now(timezone.utc) - timedelta(days=RETIRED_DAYS)).isoformat(timespec="seconds")
    on_page = {r[0] for r in con.execute(
        "SELECT deal_id FROM deal_refresh WHERE url=? UNION SELECT deal_id FROM evidence WHERE url=?", (url, url))}
    venue_rows = discover._existing(con, "venue", owner) if owner else []
    have = {r["deal_id"] for r in venue_rows}
    extra = [i for i in on_page if i not in have]
    if extra:       # a page shared by sister venues or branches: their rows on this page count too
        for r in con.execute(f"SELECT DISTINCT venue_id FROM deals WHERE deal_id IN ({','.join('?' * len(extra))}) "
                             "AND scope='venue' AND status != 'rejected'", extra):
            if r[0] and r[0] != owner:
                venue_rows += [x for x in discover._existing(con, "venue", r[0]) if x["deal_id"] in on_page]
    ids = [r["deal_id"] for r in venue_rows]
    q = _quotes_of(con, ids)
    ref = {}
    if ids:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in con.execute(f"SELECT * FROM deal_refresh WHERE deal_id IN ({','.join('?' * len(chunk))})", chunk):
                ref[r["deal_id"]] = dict(r)
    for r in venue_rows:
        r["_quote"] = q.get(r["deal_id"], {}).get(url) or next(iter(q.get(r["deal_id"], {}).values()), "")
        r["_quotes"] = [x for x in q.get(r["deal_id"], {}).values() if x]
        r["_ref"] = ref.get(r["deal_id"]) or {}
        r["_on_page"] = r["deal_id"] in on_page
    for r in venue_rows:
        if r["status"] == "expired":
            row = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{r['deal_id']}",)).fetchone()
            r["_rej"] = row[0] if row else None
    active = [r for r in venue_rows if r["status"] == "active" and r["_on_page"] and r.get("scope") == "venue"]
    retired = [r for r in venue_rows if r["status"] == "expired" and r["_on_page"] and (r.get("last_checked") or "") >= cut
               and absence_retired(r.get("_rej"))]
    return {"active": active, "retired": retired, "venue_rows": venue_rows}


# (measured 2026-11-20: 31 of 37 recently retired deals on sampled pages were retired by a RULE (a menu row replaced, a
# plain menu price, a past end date, another branch), which no page read can call wrong) a retirement is judged only
# when it rests on the page no longer stating the deal: the refresh's own, upkeep's recheck against the owner page, a
# menu no longer found, or a re-read that did not find it again (no reason recorded: ingest's expiry pass)
ABSENCE_REASONS = ("refresh_absent", "not_on_owner_page", "not_confirmed_by_own_fetch", "menu_gone", "no_owner_page")


def absence_retired(rej: str | None) -> bool:
    return rej is None or str(rej).split(":", 1)[0] in ABSENCE_REASONS


# ------------------------------------------------------------------------------------------------ not a deal
def deal_reading(d: dict, quote: str, hours=None) -> tuple[bool, str | None]:
    """(review of PR #48: 18 of the first run's 19 silent-miss false alarms were plain menu prices the fresh read
    called deals) How the store's own rules read a fresh row, no new copy: (is_deal, ingest_reject).
    is_deal: ingest's basis (`discover.deal_basis`), as serving reads it (`rank._basis`, which turns a row whose only
    limit is when the meal is served into a menu price, `rank.meal_hours_only`), names a reason this is a deal
    (`rank.DISCOUNT_BASIS`: below regular, time-limited, percent or amount off, free with purchase, bundle, the
    venue's own special). A plain menu price or a cheap staple (`everyday_value`) is not: the menu path stores those,
    and the blind readers called every such candidate a menu price. ingest_reject: the reason ingest would still not
    store it (`deal_basis`'s no-basis reason, `discover.upsell_or_included`), or None: a re-read would store it.
    Measured on the first run's 44 candidates: 12 of 19 false alarms dropped, 2 of 25 real misses lost. Pure."""
    from . import discover, rank
    try:
        basis, why = discover.deal_basis(d, "venue", hours, quote or "", None)
        why = why or discover.upsell_or_included(d, quote or "")
        seen = rank._basis({**d, "tags": {"basis": list(basis)}})
    except Exception:  # noqa: BLE001 - a malformed row: count it, a reader decides
        return True, None
    return bool(seen & rank.DISCOUNT_BASIS), why


# ------------------------------------------------------------------------------------------------ matching
def _fresh_quote(f: dict) -> str:
    return next((e.get("quote") or "" for e in f.get("_evidence") or f.get("evidence") or [] if isinstance(e, dict)
                 and e.get("quote")), "")


def match_score(f: dict, s: dict) -> float:
    """Is the fresh row f the stored row s? The store's own matchers: ingest's slot score (`discover.same_slot`, f
    given s's label class so a menu or everyday row is compared as one), and one quote inside the other
    (`refresh._covered`). 1.0 for a quote match."""
    from . import discover
    fq = _fresh_quote(f)
    if fq and any(refresh._covered(fq, [q]) for q in s.get("_quotes") or [s.get("_quote") or ""] if q):
        return 1.0
    f2 = {**f, "_basis": list(s.get("_basis") or []), "_menu_class": discover.menu_class_of(s)}
    try:
        return float(discover.same_slot(f2, s))
    except Exception:  # noqa: BLE001 - a malformed stored row: no match by slot
        return 0.0


def _days(v) -> set[int] | None:
    if v in (None, "", "null"):
        return None
    try:
        v = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None
    return set(v) if v else None


def drift(f: dict, s: dict) -> list[str]:
    """The stated details that differ between a fresh row and the stored row it matched: price, days, hours (each only
    when both sides state it). Pure."""
    out = []
    fp, sp = f.get("price"), s.get("price")
    if fp is not None and sp is not None and abs(float(fp) - float(sp)) > 0.01:
        fi = {round(float(i["price"]), 2) for i in f.get("items") or [] if isinstance(i, dict) and isinstance(i.get("price"), (int, float))}
        try:
            si = {round(float(i["price"]), 2) for i in json.loads(s.get("items") or "[]") if isinstance(i, dict)
                  and isinstance(i.get("price"), (int, float))}
        except ValueError:
            si = set()
        if not (fi and si and fi & si):
            out.append(f"price {sp:g} -> {fp:g}")
    fd, sd = _days(f.get("days")), _days(s.get("days"))
    if fd is not None and sd is not None and fd != sd:
        out.append(f"days {sorted(sd)} -> {sorted(fd)}")
    from . import discover
    for k in ("start_time", "end_time"):
        a, b = discover._mins(f.get(k)), discover._mins(s.get(k))
        if a is not None and b is not None and min(abs(a - b), 1440 - abs(a - b)) > 15:
            out.append(f"{k} {s.get(k)} -> {f.get(k)}")
    return out


def _block_of(quote: str, blocks: list[str]) -> int | None:
    if not quote:
        return None
    for i, b in enumerate(blocks):
        if verify.quote_on_page(quote, b) or (len(b) >= 12 and verify.quote_on_page(b, quote)):
            return i
    # a quote spanning two blocks: the first block holding most of its words
    q = set(re.findall(r"[a-z0-9$]{3,}", verify._fold(quote)))
    best, score = None, 0.0
    for i, b in enumerate(blocks):
        w = set(re.findall(r"[a-z0-9$]{3,}", b))
        s = len(q & w) / len(q) if q else 0
        if s > score:
            best, score = i, s
    return best if score >= 0.6 else None


def miss_cause(f: dict, blocks: list[str], raw: str, prev: dict | None, quotes: list[str]) -> dict:
    """Why the refresh did not store an offer the page states (module doc). prev: the page_watch row as the audit
    found it (the refresh's last read). (review of PR #48) `blame` sorts the cause for the verdict: 'refresh' (the
    change checker or the trigger's extraction had the chance and missed: a block outside the normalised blocks, a
    block the filter drops on a page changed since its baseline, a trigger that fired and stored nothing), 'coverage'
    (no chance by design: never hashed, or present since the baseline, which the original screen or sweep read
    missed), 'pending' (newer than the last read, or extraction queued) or 'unplaced' (the quote is not on the page).
    The 'noise_filter' blame is a candidate: block history is not kept, so the block may predate the change. Pure."""
    q = _fresh_quote(f)
    i = _block_of(q, blocks)
    prev = prev or {}
    if not prev.get("blocks"):
        return {"cause": "checker", "blame": "coverage", "detail": "page never hashed by the refresh (no baseline blocks)"}
    if i is None:
        txt = verify.page_text(raw)
        if q and verify.quote_on_page(q, txt):
            return {"cause": "checker", "blame": "refresh", "detail": "quote on the visible page but in no normalised block"}
        return {"cause": "extraction", "blame": "unplaced",
                "detail": "the fresh row's quote is not on the page (extraction noise?)"}
    b = blocks[i]
    old = set(json.loads(prev["blocks"]))
    kept, why = refresh.noise_filter([b], blocks, raw, json.loads(prev.get("mblocks") or "[]"), quotes)
    if watch.block_hash(b) not in old:
        nxt = "would trigger" if kept else f"would be dropped ({','.join(why) or 'filter'})"
        return {"cause": "since_last_read", "blame": "pending",
                "detail": f"block newer than the last read ({prev.get('checked_at')}); next run {nxt}", "block": b[:300]}
    kept0, why0 = refresh.noise_filter([b], blocks, raw, None, quotes)
    ch, ex = prev.get("changed_at"), prev.get("extracted_at")
    if not ch:
        # the page never changed since its baseline: the block was there at the first look, where no trigger fires
        return {"cause": "extraction", "blame": "coverage",
                "detail": "block present since the baseline (no change recorded); the original read missed it"
                          + (f" (the filter would also drop it: {','.join(why0)})" if not kept0 else ""), "block": b[:300]}
    if not kept0:
        return {"cause": "noise_filter", "blame": "refresh", "detail": f"block on the page at the last read; the filter "
                                                                        f"drops it ({','.join(why0)})", "block": b[:300]}
    if prev.get("needs_extract"):
        return {"cause": "extraction", "blame": "pending", "detail": "trigger fired; extraction still pending",
                "block": b[:300]}
    if ex and ex >= ch:
        return {"cause": "extraction", "blame": "refresh", "detail": f"trigger fired (changed {ch}, extracted {ex}); "
                                                                      "extraction stored no matching row", "block": b[:300]}
    return {"cause": "extraction", "blame": "coverage",
            "detail": f"block present since the baseline or an untracked change (changed {ch}); the trigger never "
                      "fires on a first look: the original read missed it", "block": b[:300]}


def _brief(d: dict) -> dict:
    items = d.get("items")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            items = []
    return {"title": d.get("title"), "days": sorted(_days(d.get("days")) or []) or None, "start": d.get("start_time"),
            "end": d.get("end_time"), "price": d.get("price"),
            "items": [{"name": i.get("name"), "price": i.get("price")} for i in items or [] if isinstance(i, dict)][:8]}


def compare(page: dict, raw: str, fresh: list[dict], side: dict, prev: dict | None, today: str, hours=None) -> dict:
    """One page's classification (module doc). fresh: rows from the extraction call (raw model rows; normalised
    here as ingest does, `discover.normalize_all`). hours: the venue's open span (discover.open_span), for ingest's
    basis. A fresh row the store's basis reads as a menu price is never a silent miss (deal_reading; counted as
    not_deal). Pure but for the discover helpers."""
    from . import discover
    rows = []
    for r in fresh:
        for d in discover.normalize_all(r, today) or []:
            if discover.junk_reason(d["title"], d.get("summary"), "venue"):
                continue                     # sweepstakes, gift cards, loyalty ...: ingest never stores them
            if d.get("valid_to") and d["valid_to"] < today:
                continue
            rows.append(d)
    blocks = watch.normalise(raw)
    active, retired, allv = side["active"], side["retired"], side["venue_rows"]
    quotes = [s["_quote"] for s in active if s.get("_quote")]
    reading = {id(f): deal_reading(f, _fresh_quote(f), hours) for f in rows}
    out = {"fresh_rows": len(rows), "fresh_deals": sum(1 for v in reading.values() if v[0]), "active": len(active),
           "retired": len(retired), "agree": 0, "agree_absent": 0, "not_deal": 0, "disagreements": [], "controls": []}
    matched_active: dict[str, tuple[float, dict]] = {}
    for f in rows:
        best, bs = None, 0.0
        for s in allv:
            sc = match_score(f, s)
            if sc > bs or (sc == bs and best is not None and s["status"] == "active"):
                best, bs = s, sc
            if sc >= SLOT_MIN and s["status"] == "active":
                if sc > matched_active.get(s["deal_id"], (0, None))[0]:
                    matched_active[s["deal_id"]] = (sc, f)
        if best is not None and bs >= SLOT_MIN and best["status"] == "active":
            continue
        if any(s["status"] == "active" and match_score(f, s) >= SLOT_MIN for s in allv):
            continue
        rid = {s["deal_id"] for s in retired}
        old = [s for s in allv if s["status"] == "expired" and match_score(f, s) >= SLOT_MIN]
        if any(s["deal_id"] in rid for s in old):
            continue                         # judged below, from the retired deal's side
        is_deal, reject = reading[id(f)]
        if not is_deal:
            out["not_deal"] += 1             # a menu price or staple by the store's own basis: never a missed deal
            continue
        out["disagreements"].append({"kind": "silent_miss", "offer": _brief(f), "quote": _fresh_quote(f),
                                     "matches_old_retired": [s["deal_id"] for s in old][:3] or None,
                                     "ingest_reject": reject,
                                     **miss_cause(f, blocks, raw, prev, quotes)})
    text = verify.page_text(raw)
    tight = verify._tight(text)
    norm = "\n".join(blocks)
    for s in active:
        m = matched_active.get(s["deal_id"])
        ok, how, reason = refresh.judge_deal(s, s.get("_quote"), raw, text, tight, norm)
        checker = {"refresh_verdict": s["_ref"].get("verdict"), "refresh_how": s["_ref"].get("how"),
                   "confirmed_at": s["_ref"].get("confirmed_at"), "matcher_now": how if ok else f"absent ({reason})"}
        if m:
            dr = drift(m[1], s)
            if dr:
                out["disagreements"].append({"kind": "drift", "deal_id": s["deal_id"], "offer": _brief(s),
                                             "fresh": _brief(m[1]), "quote": _fresh_quote(m[1]) or s.get("_quote"),
                                             "differs": dr, **checker})
            else:
                out["agree"] += 1
                out["controls"].append({"deal_id": s["deal_id"], "offer": _brief(s), "quote": s.get("_quote")})
            continue
        if s["_ref"].get("verdict") in ("absent", "expiring"):
            out["agree_absent"] += 1         # the refresh already counts it missing
            continue
        # (measured 2026-11-20: blind readers found all 36 stored deals the fresh read left out, with their quote still
        # on the page, still stated: the LLM's omission, not a stale keep) a stored deal whose quote is still on the
        # page is listed for the readers as 'keep_unextracted' (it keeps the quote rule itself under check) and is not
        # counted as a stale keep; one the page no longer carries by any of the refresh's matches is
        kind = "keep_unextracted" if ok and how in ("quote", "normalised", "canonical") else "stale_keep"
        out["disagreements"].append({"kind": kind, "deal_id": s["deal_id"], "offer": _brief(s),
                                     "quote": s.get("_quote"), **checker})
    for s in retired:
        hits = [f for f in rows if match_score(f, s) >= SLOT_MIN]
        if hits:
            f = max(hits, key=lambda f: match_score(f, s))
            out["disagreements"].append({"kind": "wrong_retire", "deal_id": s["deal_id"], "offer": _brief(s),
                                         "fresh": _brief(f), "quote": _fresh_quote(f) or s.get("_quote"),
                                         "retired_by": "refresh" if s["_ref"].get("verdict") == "expired" else
                                         (str(s.get("_rej")).split(":", 1)[0] if s.get("_rej") else "re-read (no reason)"),
                                         "retired_at": s.get("last_checked")})
        else:
            out["agree_absent"] += 1
    return out


# ------------------------------------------------------------------------------------------------ the job
def _extract(page: dict, venue: dict, blocks: list[str]) -> tuple[list[dict], dict]:
    from . import discover
    text = "\n".join(blocks)
    if len(text) > AUDIT_CHARS:
        text = discover.deal_signal(text, cap=AUDIT_CHARS) or text[:AUDIT_CHARS]
    local = discover._local_today(venue["lat"], venue["lon"])
    sn = {"venue": venue, "venue_id": venue["venue_id"], "url": page["url"], "text": text}
    return discover._extract_rows([sn], discover._area_label(venue["lat"], venue["lon"], network=False), local,
                                  LEDGER_KEY)


def run(n: int = N_PAGES, seed: int | None = None, usd: float = RUN_USD, apply: bool = False,
        thresholds: dict | None = None, report_dir: str | None = None, mix: dict | None = None,
        parallel: int = PARALLEL, net_cap: int | None = refresh.NET_CAP) -> dict:
    """One audit (module doc). seed defaults to the day (a new sample each week, reproducible from the report).
    Returns the summary (also meta refresh_audit:last)."""
    con = store.connect()
    # (review of #84) refresh.held_lock: waits for a catch-up write window, a heartbeat keeps it fresh (no spend cap
    # bounds the audit's length now), and only this process's own lock is released
    with refresh.held_lock(con, by="refresh-audit") as ok:
        if not ok:
            return {"error": "a refresh or audit is running (meta refresh:lock)"}
        return _run(con, n, seed, usd, apply, thresholds, report_dir, mix, parallel, net_cap)


def change_seen(prev: dict | None, now: datetime | None = None) -> str | None:
    """What the refresh did with this page's last change, as the audit found it: None (no change in CHANGED_DAYS),
    'triggered' (offer blocks went, or are queued, to the LLM: extracted_at at or after changed_at, or needs_extract)
    or 'noise' (the noise filter dropped every new block). Pure."""
    prev = prev or {}
    ch = prev.get("changed_at")
    cut = ((now or datetime.now(timezone.utc)) - timedelta(days=CHANGED_DAYS)).isoformat(timespec="seconds")
    if not ch or ch < cut:
        return None
    if prev.get("needs_extract") or (prev.get("extracted_at") or "") >= ch:
        return "triggered"
    return "noise"


def _run(con, n, seed, usd, apply, thresholds, report_dir, mix, parallel, net_cap) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    from .. import livefetch as lf
    from . import discover, jobs
    t0 = time.monotonic()
    day = store.now_iso()[:10]
    seed = int(seed if seed is not None else day.replace("-", ""))
    th = {**THRESHOLDS, **(thresholds or {})}
    folder = Path(report_dir) if report_dir else Path(store.DB).parent / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"refresh-audit-{day}"
    for d in lf.STATS.values():
        d.clear()
    pages, info = sample(con, n, seed, mix)
    prevs = {p["url"]: watch._row(con, p["url"]) for p in pages}
    got = watch.fetch([{"url": p["url"], "etag": None, "last_modified": None} for p in pages],
                      skip=watch.rest_skip(con), net_cap=net_cap, net_count={},
                      net_caps=refresh.net_caps_now() if net_cap == refresh.NET_CAP else None)
    fetch_s = round(time.monotonic() - t0, 1)
    import sqlite3
    pc = sqlite3.connect(str(stem) + ".pages.sqlite")
    pc.execute("CREATE TABLE IF NOT EXISTS page (url TEXT PRIMARY KEY, venue TEXT, text TEXT, blocks TEXT, at TEXT)")
    work = []
    for p in pages:
        g = got.get(p["url"]) or {"status": 0, "error": "not fetched"}
        raw = g.get("text") if g.get("status") == 200 else None
        p["status"], p["platform"] = g.get("status") or 0, platform_of(raw)
        blocks = watch.normalise(raw) if raw else []
        if not raw or g.get("cut") or sum(len(b) for b in blocks) < watch.MIN_CHARS or \
                len(verify.page_text(raw)) < 500:
            p["readable"] = False
            p["why_unread"] = ("refused" if g.get("refused") else "skipped" if g.get("skipped") else
                               "cut" if g.get("cut") else "failed" if not raw else "thin")
            p["error"] = (g.get("error") or "")[:120]
            continue
        v = con.execute("SELECT * FROM venues WHERE venue_id=?", (p["owner"],)).fetchone()
        if not v:
            p["readable"], p["why_unread"] = False, "no venue"
            continue
        p["readable"], p["venue"] = True, v["name"]
        pc.execute("INSERT OR REPLACE INTO page VALUES (?,?,?,?,?)",
                   (p["url"], v["name"], verify.page_text(raw)[:300_000], "\n".join(blocks)[:300_000], store.now_iso()))
        work.append((p, dict(v), raw, blocks))
    pc.commit()
    # extraction: under this run's ceiling and upkeep's daily class, a few calls at once
    res = {"calls": 0, "cost_usd": 0.0, "failed": 0, "skipped": None}
    results: dict[str, tuple] = {}
    v_of = {p["url"]: v for p, v, _raw, _b in work}
    i = 0
    if not parallel:
        from . import modelpool
        parallel = modelpool.workers()
    with ThreadPoolExecutor(max(1, parallel)) as ex:
        while i < len(work):
            if res["cost_usd"] >= usd:
                res["skipped"] = f"run limit ${usd:.2f} reached"
                break
            wave = []
            for p, v, raw, blocks in work[i:i + parallel]:
                why = jobs.upkeep_room(con, start=True)
                if why:
                    res["skipped"] = why
                    break
                wave.append((p, raw, ex.submit(_extract, p, v, blocks)))
            for p, raw, fut in wave:
                try:
                    rows, meta = fut.result()
                except Exception as e:  # noqa: BLE001
                    rows, meta = [], {"error": f"{type(e).__name__}: {e}"[:120]}
                cost = float(meta.get("cost_usd") or 0)
                res["calls"] += 1
                res["cost_usd"] += cost
                jobs.record_upkeep_spend(con, LEDGER_KEY, cost)
                if meta.get("error"):
                    res["failed"] += 1
                    p["extract_error"] = meta["error"]
                    continue
                results[p["url"]] = (rows, raw, v_of[p["url"]])
            if res["skipped"]:
                break
            i += parallel
    llm_s = round(time.monotonic() - t0 - fetch_s, 1)
    # compare
    page_out, dis = [], []
    for p in pages:
        if p["url"] not in results:
            if p.get("readable"):
                p["readable"], p["why_unread"] = False, "not extracted (" + (p.get("extract_error") or res["skipped"] or "?") + ")"
            page_out.append(p)
            continue
        rows, raw, v = results[p["url"]]
        side = stored_side(con, p["url"], p["owner"])
        c = compare(p, raw, rows, side, prevs.get(p["url"]), day, discover.open_span(v.get("opening_hours")))
        p.update({k: c[k] for k in ("fresh_rows", "fresh_deals", "not_deal", "active", "retired", "agree", "agree_absent")})
        p["offer_page"] = bool(c["fresh_deals"] or c["active"])
        p["change"] = change_seen(prevs.get(p["url"]))
        p["n_dis"] = {k: sum(1 for d in c["disagreements"] if d["kind"] == k)
                      for k in ("silent_miss", "stale_keep", "wrong_retire", "drift", "keep_unextracted")}
        p["n_dis"]["silent_miss_refresh"] = sum(1 for d in c["disagreements"]
                                                if d["kind"] == "silent_miss" and d.get("blame") == "refresh")
        for d in c["disagreements"]:
            d.update(url=p["url"], venue=p.get("venue"), owner=p["owner"], stratum=p["stratum"], city=p["city"],
                     platform=p["platform"], needs_read=True)
            dis.append(d)
        p["_controls"] = c["controls"]
        p["_stored"] = [{"title": r.get("title"), "quote": (r.get("_quote") or "")[:200]}
                        for r in side["venue_rows"] if r.get("status") == "active"][:30]
        page_out.append(p)
    rates = _rates(page_out, dis, info)
    verdict = _verdict(rates, th, last(con))
    summary = {"day": day, "seed": seed, "n": n, "strata": info, "pages_fetched": len(pages),
               "pages_readable": sum(1 for p in page_out if p.get("readable")),
               "unreadable": _count(p.get("why_unread") for p in page_out if not p.get("readable")),
               "requests": sum((lf.STATS.get("net") or {}).values()),
               "refusals": sum((lf.STATS.get("refused") or {}).values()),
               "calls": res["calls"], "cost_usd": round(res["cost_usd"], 4), "extract_failed": res["failed"],
               "extract_skipped": res["skipped"], "fetch_s": fetch_s, "llm_s": llm_s,
               "wall_s": round(time.monotonic() - t0, 1), "rates": rates, "thresholds": th, "verdict": verdict,
               "disagreements": _count(d["kind"] for d in dis),
               "silent_miss_causes": _count(d.get("cause") for d in dis if d["kind"] == "silent_miss"),
               "silent_miss_blame": _count(d.get("blame") for d in dis if d["kind"] == "silent_miss"),
               "not_deal_rows": sum(p.get("not_deal", 0) for p in page_out),
               "ingest_would_store": _count("yes" if not d.get("ingest_reject") else d["ingest_reject"]
                                            for d in dis if d["kind"] == "silent_miss"),
               "report": str(stem) + ".md"}
    packet(dis, page_out, pc, stem, seed)
    pc.close()
    with open(str(stem) + ".jsonl", "w") as f:
        f.write(json.dumps({"type": "summary", **summary}, default=str) + "\n")
        for p in page_out:
            f.write(json.dumps({"type": "page", **{k: v for k, v in p.items() if not k.startswith("_")}}, default=str) + "\n")
        for d in dis:
            f.write(json.dumps({"type": "disagreement", **d}, default=str) + "\n")
    Path(str(stem) + ".md").write_text(report_md(summary, page_out, dis))
    if apply:
        summary["applied"] = queue_pages(con, {d["url"] for d in dis})
    con.execute("INSERT OR REPLACE INTO meta VALUES ('refresh_audit:last', ?)",
                (json.dumps({k: summary[k] for k in ("day", "seed", "verdict", "rates", "cost_usd", "wall_s",
                                                     "pages_readable", "report")}, default=str),))
    con.commit()
    return summary


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


def _rates(pages: list[dict], dis: list[dict], info: dict) -> dict:
    """Candidate rates (before any reader): silent miss per readable offer page (per stratum, and weighted by stratum
    size), stale keep per active stored deal, wrong retire per retired deal, drift per matched deal."""
    rd = [p for p in pages if p.get("readable")]
    out: dict = {"by_stratum": {}, "by_platform": {}, "by_city": {}}
    groups: dict[str, list] = {}
    for h in info:
        ps = [p for p in rd if p["stratum"] == h]
        op = [p for p in ps if p.get("offer_page")]
        k = sum(1 for p in op if p["n_dis"]["silent_miss"])
        groups[h] = [(int(bool(p["n_dis"]["silent_miss"])), int(bool(p.get("offer_page")))) for p in ps]
        out["by_stratum"][h] = {"readable": len(ps), "offer_pages": len(op), "silent_miss_pages": k,
                                "silent_miss_rate": round(k / len(op), 4) if op else None, "ci95": wilson(k, len(op))}
    w = {h: info[h]["population"] for h in info}
    pt, lo, hi = weighted_ratio(groups, w)
    op = [p for p in rd if p.get("offer_page")]
    k = sum(1 for p in op if p["n_dis"]["silent_miss"])
    out["silent_miss"] = {"pages": k, "of": len(op), "rate_sample": round(k / len(op), 4) if op else None,
                          "ci95_sample": wilson(k, len(op)), "rate_weighted": pt, "ci95_weighted": [lo, hi]}
    # (review of PR #48) the misses the refresh had a chance to catch (miss_cause blame 'refresh'): the checker's own
    # rate; the rest are the coverage gap of the original reads, which a change-driven refresh never sees by design
    gr = {h: [(int(bool(p["n_dis"].get("silent_miss_refresh"))), int(bool(p.get("offer_page"))))
              for p in rd if p["stratum"] == h] for h in info}
    pt2, lo2, hi2 = weighted_ratio(gr, w)
    k2 = sum(1 for p in op if p["n_dis"].get("silent_miss_refresh"))
    out["silent_miss_refresh"] = {"pages": k2, "of": len(op), "rate_weighted": pt2, "ci95_weighted": [lo2, hi2]}
    ch = [p for p in rd if p.get("change")]
    trig = [p for p in ch if p["change"] == "triggered"]
    out["changed"] = {"pages": len(ch), "triggered": len(trig), "noise": len(ch) - len(trig),
                      "offer_pages": sum(1 for p in ch if p.get("offer_page")),
                      "miss_pages": sum(1 for p in ch if p["n_dis"]["silent_miss"]),
                      "refresh_miss_pages": sum(1 for p in ch if p["n_dis"].get("silent_miss_refresh")),
                      "refresh_miss_on_noise": sum(1 for p in ch if p["change"] == "noise" and p["n_dis"].get("silent_miss_refresh")),
                      "ci95": wilson(sum(1 for p in ch if p["n_dis"].get("silent_miss_refresh")), len(ch))}
    na = sum(p.get("active", 0) for p in rd)
    ks = sum(p["n_dis"]["stale_keep"] for p in rd)
    out["stale_keep"] = {"deals": ks, "of": na, "rate": round(ks / na, 4) if na else None, "ci95": wilson(ks, na)}
    ku = sum(p["n_dis"].get("keep_unextracted", 0) for p in rd)
    out["keep_unextracted"] = {"deals": ku, "of": na}
    nr = sum(p.get("retired", 0) for p in rd)
    kr = sum(p["n_dis"]["wrong_retire"] for p in rd)
    out["wrong_retire"] = {"deals": kr, "of": nr, "rate": round(kr / nr, 4) if nr else None, "ci95": wilson(kr, nr)}
    nm = sum(p.get("agree", 0) + p["n_dis"]["drift"] for p in rd)
    kd = sum(p["n_dis"]["drift"] for p in rd)
    out["drift"] = {"deals": kd, "of": nm, "rate": round(kd / nm, 4) if nm else None, "ci95": wilson(kd, nm)}
    for key, field in (("by_platform", "platform"), ("by_city", "city")):
        for v in sorted({p[field] for p in rd}):
            ps = [p for p in rd if p[field] == v and p.get("offer_page")]
            k = sum(1 for p in ps if p["n_dis"]["silent_miss"])
            na_ = sum(p.get("active", 0) for p in rd if p[field] == v)
            ks_ = sum(p["n_dis"]["stale_keep"] for p in rd if p[field] == v)
            out[key][v] = {"offer_pages": len(ps), "silent_miss_pages": k, "active": na_, "stale_keep": ks_}
    return out


def _verdict(rates: dict, th: dict, last: dict | None = None) -> str:
    """One line: PASS / OVER per threshold, on candidate rates before a reader (an upper bound on the true rates: the
    LLM read is noisy). (review of PR #48: as first shipped it said OVER on every run, for a coverage gap that is known
    and not the refresh's doing) OVER is only for what the refresh does: its own silent misses (blame 'refresh'),
    stale keeps and wrong retires, each judged only on MIN_N or more units. The coverage gap (every silent miss, most
    of them in the original reads) is reported with the last audit's value and is OVER only when it rose by more
    than th['coverage_rise'] or passed th['coverage']."""
    parts, over = [], []
    for key, label, field, n_key in (("silent_miss", "refresh misses", "rate_weighted", "of"),
                                     ("stale_keep", "stale keeps", "rate", "of"),
                                     ("wrong_retire", "wrong retires", "rate", "of")):
        src = rates["silent_miss_refresh"] if key == "silent_miss" else rates[key]
        r, n = src.get(field), src.get(n_key) or 0
        lim = th[key]
        if r is None or n < MIN_N:
            parts.append(f"{label} n/a (n={n})")
            continue
        parts.append(f"{label} {r:.1%} (limit {lim:.0%}, n={n})")
        if r > lim:
            over.append(label)
    cov = rates["silent_miss"].get("rate_weighted")
    prev = ((last or {}).get("rates") or {}).get("silent_miss", {}).get("rate_weighted")
    if cov is not None:
        parts.append(f"coverage gap {cov:.1%} of offer pages (last audit {'n/a' if prev is None else f'{prev:.1%}'}, "
                     f"product goal {th['coverage_goal']:.0%})")
        if cov > th["coverage"] or (prev is not None and cov - prev > th["coverage_rise"]):
            over.append("coverage gap grew")
    ch = rates.get("changed") or {}
    if ch.get("pages"):
        parts.append(f"changed pages {ch['refresh_miss_pages']} of {ch['pages']} with a refresh miss "
                     f"({ch['triggered']} sent to the LLM, {ch['noise']} judged noise)")
    head = "OVER: " + ", ".join(over) if over else "PASS"
    return f"{head} -- candidate rates before a reader: " + "; ".join(parts)


# ------------------------------------------------------------------------------------------------ reader packet
def _describe(o: dict) -> str:
    days = o.get("days")
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    bits = [o.get("title") or "(untitled)"]
    if days:
        bits.append("days: " + ", ".join(names[d] for d in days if 0 <= d < 7))
    if o.get("start") or o.get("end"):
        bits.append(f"hours: {o.get('start') or '?'}-{o.get('end') or '?'}")
    if o.get("price") is not None:
        bits.append(f"price: {o['price']:g}")
    if o.get("items"):
        bits.append("items: " + "; ".join(f"{i['name']}" + (f" {i['price']:g}" if isinstance(i.get("price"), (int, float)) else "")
                                          for i in o["items"]))
    return " | ".join(bits)


def _excerpt(text: str, quote: str | None, offer: dict) -> str:
    pos = -1
    q = verify._fold(quote or "")
    words = q.split()
    for k in range(max(1, len(words) - 2)):
        pos = text.find(" ".join(words[k:k + 3]))
        if pos >= 0:
            break
    if pos < 0:
        terms = [w for w in re.findall(r"[a-z]{4,}", verify._fold(offer.get("title") or "")) if w not in verify._WORD_STOP]
        hits = [m.start() for t in terms for m in re.finditer(re.escape(t), text)]
        pos = sorted(hits)[len(hits) // 2] if hits else 0
    lo = max(0, pos - EXCERPT // 2)
    return text[lo: lo + EXCERPT]


def packet(dis: list[dict], pages: list[dict], pc, stem, seed: int) -> None:
    """The blind packet (one neutral question per item, the source of the claim hidden, controls mixed in, shuffled)
    and its key. Every item asks: does the page, as read today, state this offer with these details?"""
    rnd = random.Random(seed + 1)
    stored = {p["url"]: p.get("_stored") or [] for p in pages}
    items = [("dis", d) for d in dis]
    ctrl = [(p, c) for p in pages for c in p.get("_controls") or []]
    k = max(3, int(round(CONTROL_SHARE * len(dis)))) if dis else 0
    for p, c in rnd.sample(ctrl, min(k, len(ctrl))):
        items.append(("control", {"kind": "control_agree", "url": p["url"], "venue": p.get("venue"), "stratum": p["stratum"],
                                  "deal_id": c["deal_id"], "offer": c["offer"], "quote": c["quote"]}))
    rnd.shuffle(items)
    texts = {r[0]: r[1] for r in pc.execute("SELECT url, text FROM page")}
    with open(str(stem) + ".packet.jsonl", "w") as fp, open(str(stem) + ".key.jsonl", "w") as fk:
        for n, (_src, d) in enumerate(items, 1):
            iid = f"a{n:03d}"
            # for drift the stored version is asked; for the rest the offer in question
            offer = d["offer"]
            fp.write(json.dumps({
                "item": iid, "venue": d.get("venue"), "url": d["url"], "offer": _describe(offer),
                # (review of PR #48: 3-4 of 30 re-judged "missed" offers were already stored under other wording,
                # which readers shown no stored rows could not see) every item lists the venue's active rows
                "store_has_for_this_venue": stored.get(d["url"], []),
                "question": "Read the page text (excerpt; the full text is in the pages file under this url). As the "
                            "page reads today, does it state this offer? Answer stated: yes_same (stated, and the "
                            "listed price, days and hours match what the page says, where the page says them) | "
                            "yes_different (the offer is there but a listed detail differs: say which) | no (not on "
                            "the page, or only as a past or ended listing) | cannot_tell (the page text does not show "
                            "the relevant section). Answer is_deal: yes (a walk-in offer better than the everyday "
                            "menu: happy hour, weekday special, discount, combo, cheap staple) | no (a regular menu "
                            "price, an event, a policy) | unsure. Answer stored_as: the title of the row in "
                            "store_has_for_this_venue that is this same offer (other wording or a different split "
                            "counts), or none. One sentence of reason quoting the page.",
                "excerpt": _excerpt(texts.get(d["url"], ""), d.get("quote"), offer)}) + "\n")
            fk.write(json.dumps({"item": iid, "kind": d["kind"], "url": d["url"], "deal_id": d.get("deal_id"),
                                 "cause": d.get("cause"), "blame": d.get("blame"), "ingest_reject": d.get("ingest_reject"),
                                 "differs": d.get("differs"), "stratum": d.get("stratum"),
                                 "platform": d.get("platform"), "fresh": d.get("fresh")}, default=str) + "\n")


def score(key_path: str, answer_paths: list[str]) -> dict:
    """True rates from readers' answers ({item, stated, is_deal, stored_as}) against the key. A disagreement is real
    when every reader agrees it is (strict) or when any does (lenient); the audit's false-alarm rate is the share of
    candidates the readers do not support. A silent miss a reader says is already stored (stored_as names a row) is
    not real. (review of PR #48) `stale_keep_total` folds in the keep_unextracted items readers find gone: the
    counted stale keep needs the refresh's own quote match to fail too, so on its own it cannot catch a quote the
    refresh still matches on a page that no longer offers the deal. Pure but for reads."""
    key = {}
    for line in open(key_path):
        r = json.loads(line)
        key[r["item"]] = r
    ans: dict[str, list[dict]] = {}
    for pth in answer_paths:
        for line in open(pth):
            line = line.strip()
            if line:
                r = json.loads(line)
                ans.setdefault(r["item"], []).append(r)

    def real(kind, a):
        st, deal = a.get("stated"), a.get("is_deal")
        if st == "cannot_tell":
            return None
        if kind == "silent_miss":
            return st in ("yes_same", "yes_different") and deal != "no" and \
                str(a.get("stored_as") or "none").strip().lower() in ("none", "", "null", "no")
        if kind in ("stale_keep", "keep_unextracted"):
            return st == "no"
        if kind == "wrong_retire":
            return st in ("yes_same", "yes_different") and deal != "no"
        if kind == "drift":
            return st == "yes_different"
        if kind == "control_agree":
            return st != "yes_same"           # a control the reader does NOT support: the reader's own error / drift
        return None
    out: dict = {}
    for kind in ("silent_miss", "stale_keep", "wrong_retire", "drift", "keep_unextracted", "control_agree"):
        its = [i for i, k in key.items() if k["kind"] == kind]
        strict = lenient = undecided = split = 0
        for i in its:
            v = [real(kind, a) for a in ans.get(i, [])]
            v = [x for x in v if x is not None]
            if not v:
                undecided += 1
                continue
            strict += all(v)
            lenient += any(v)
            split += any(v) and not all(v)
        dec = len(its) - undecided
        out[kind] = {"candidates": len(its), "decided": dec, "real_strict": strict, "real_lenient": lenient,
                     "split": split, "undecided": undecided,
                     "false_alarm_rate": round(1 - lenient / dec, 4) if dec else None,
                     "false_alarm_ci95": wilson(dec - lenient, dec)}
    sk, ku = out["stale_keep"], out["keep_unextracted"]
    out["stale_keep_total"] = {"real_strict": sk["real_strict"] + ku["real_strict"],
                               "real_lenient": sk["real_lenient"] + ku["real_lenient"],
                               "candidates": sk["candidates"] + ku["candidates"]}
    return out


def queue_pages(con, urls: set[str], by: str = "refresh-audit") -> int:
    """--apply: the disagreeing pages get a requested re-read on the refresh's next run (refresh.request_reread: one
    extraction call over all their offer blocks, even those a stored quote covers; before 2026-11-26 only the
    automatic retry mark, which skipped covered blocks). Deals are never touched. Returns the pages asked."""
    n = refresh.request_reread(con, sorted(urls), by)["asked"]
    con.commit()
    return n


# ------------------------------------------------------------------------------------------------ report
def _pct(x) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _ci(c) -> str:
    return "" if not c or c[0] is None else f" (95% CI {c[0]:.1%}-{c[1]:.1%})"


def report_md(s: dict, pages: list[dict], dis: list[dict]) -> str:
    r = s["rates"]
    sm = r["silent_miss"]
    L = [f"# Refresh audit {s['day']}", "", f"**Verdict:** {s['verdict']}", "",
         "Candidate rates: each disagreement below is the fresh LLM read against the store, and the LLM read is itself "
         "noisy. None is a fact until a reader judges it (packet: `" + Path(s['report']).stem + ".packet.jsonl`, page "
         "text `.pages.sqlite`, key `.key.jsonl`; `jobs refresh-audit --score KEY ANSWERS...`).", "",
         f"Seed {s['seed']}; {s['pages_fetched']} pages fetched, {s['pages_readable']} readable "
         f"(unreadable {s['unreadable']}); {s['requests']} requests, {s['refusals']} refusals; {s['calls']} extraction "
         f"calls, ledger ${s['cost_usd']:.4f}{' (stopped: ' + s['extract_skipped'] + ')' if s['extract_skipped'] else ''}; "
         f"wall {s['wall_s']} s (fetch {s['fetch_s']} s, LLM {s['llm_s']} s).", "",
         "| measure | candidates | of | rate | 95% CI | limit |", "|---|---|---|---|---|---|",
         f"| silent miss the refresh had a chance to catch (weighted) | {r['silent_miss_refresh']['pages']} | "
         f"{r['silent_miss_refresh']['of']} | {_pct(r['silent_miss_refresh']['rate_weighted'])} | "
         f"{_ci(r['silent_miss_refresh']['ci95_weighted']).strip(' ()')} | {s['thresholds']['silent_miss']:.0%} |",
         f"| coverage gap: any silent miss, offer pages (weighted by stratum) | {sm['pages']} | {sm['of']} | "
         f"{_pct(sm['rate_weighted'])} | {_ci(sm['ci95_weighted']).strip(' ()')} | rise > "
         f"{s['thresholds']['coverage_rise']:.0%} or > {s['thresholds']['coverage']:.0%} |",
         f"| coverage gap (sample) | {sm['pages']} | {sm['of']} | {_pct(sm['rate_sample'])} | "
         f"{_ci(sm['ci95_sample']).strip(' ()')} | |"]
    for key, label in (("stale_keep", "stale keep, active stored deals"), ("wrong_retire", "wrong retire, retired deals"),
                       ("drift", "detail drift, matched deals")):
        x = r[key]
        L.append(f"| {label} | {x['deals']} | {x['of']} | {_pct(x['rate'])} | {_ci(x['ci95']).strip(' ()')} | "
                 f"{('%.0f%%' % (100 * s['thresholds'][key])) if key in s['thresholds'] else ''} |")
    ku = r.get("keep_unextracted") or {}
    ch = r.get("changed") or {}
    L += ["", f"Stored deals the fresh read left out while the refresh still finds their quote (`keep_unextracted`, "
              f"in the packet, not counted as stale keeps): {ku.get('deals', 0)} of {ku.get('of', 0)}.", "",
          "## The change checker on changed pages", "",
          f"Pages the refresh saw change in the last {CHANGED_DAYS} days (stratum `changed`, plus any drawn elsewhere): "
          f"{ch.get('pages', 0)} read; {ch.get('triggered', 0)} sent to the LLM, {ch.get('noise', 0)} judged noise. "
          f"Offer pages among them: {ch.get('offer_pages', 0)}. With a silent miss the refresh had a chance to catch: "
          f"{ch.get('refresh_miss_pages', 0)}{_ci(ch.get('ci95'))}, of them on pages judged noise: "
          f"{ch.get('refresh_miss_on_noise', 0)}. With any silent miss: {ch.get('miss_pages', 0)}. A synthetic recall "
          "test (tests/atlas/test_refresh_recall.py) measures the checker on seeded changes without waiting for real ones."]
    L += ["", "## By stratum", "", "| stratum | population | drawn | readable | offer pages | silent-miss pages | rate (95% CI) |",
          "|---|---|---|---|---|---|---|"]
    for h, x in r["by_stratum"].items():
        L.append(f"| {h} | {s['strata'][h]['population']} | {s['strata'][h]['drawn']} | {x['readable']} | {x['offer_pages']} | "
                 f"{x['silent_miss_pages']} | {_pct(x['silent_miss_rate'])}{_ci(x['ci95'])} |")
    L += ["", f"Silent-miss causes: {s['silent_miss_causes']}; blame: {s.get('silent_miss_blame')}; would ingest store "
              f"it on a re-read: {s.get('ingest_would_store')}; fresh rows the store's basis reads as a menu price or "
              f"staple (never a miss): {s.get('not_deal_rows')}", "", "## By platform (post-stratified)", "",
          "| platform | offer pages | silent-miss pages | active deals | stale keeps |", "|---|---|---|---|---|"]
    for v, x in r["by_platform"].items():
        L.append(f"| {v} | {x['offer_pages']} | {x['silent_miss_pages']} | {x['active']} | {x['stale_keep']} |")
    L += ["", "## By city", "", "| city | offer pages | silent-miss pages | active deals | stale keeps |", "|---|---|---|---|---|"]
    for v, x in r["by_city"].items():
        L.append(f"| {v} | {x['offer_pages']} | {x['silent_miss_pages']} | {x['active']} | {x['stale_keep']} |")
    L += ["", "## Disagreements (each needs a reader)", ""]
    for kind in ("silent_miss", "stale_keep", "wrong_retire", "drift", "keep_unextracted"):
        ds = [d for d in dis if d["kind"] == kind]
        if not ds:
            continue
        L.append(f"### {kind} ({len(ds)})")
        L.append("")
        for d in ds:
            extra = d.get("cause") and f" -- cause **{d['cause']}**: {d.get('detail')}" or ""
            if kind in ("stale_keep", "drift", "keep_unextracted"):
                extra = f" -- refresh verdict {d.get('refresh_verdict')} ({d.get('refresh_how')}), matcher now: {d.get('matcher_now')}"
                if d.get("differs"):
                    extra += f"; differs: {', '.join(d['differs'])}"
            if kind == "wrong_retire":
                extra = f" -- retired by {d.get('retired_by')} at {d.get('retired_at')}"
            L.append(f"- {d.get('venue')} <{d['url']}> [{d['stratum']}, {d['platform']}]: {_describe(d['offer'])}{extra}")
            if d.get("quote"):
                L.append(f"  > {str(d['quote'])[:200]}")
        L.append("")
    return "\n".join(L) + "\n"


def last(con) -> dict:
    try:
        return json.loads((con.execute("SELECT v FROM meta WHERE k='refresh_audit:last'").fetchone() or ["{}"])[0])
    except ValueError:
        return {}
