"""Chain offers: stored terms and where they hold, repaired or held from stored text only (2026-12-06; docs/DECISIONS.md
"Chain table served precision").

The chain table's served precision had never been measured at the branches it already serves. The blind read of
2026-12-06 (audit folder judging/chain-precision-2026-12-06/) found the stored row, not the branch, to be the main
fault. Each rule here is pure (`*_of(row, texts)`), runs at the chain write path (chain_offers._put / propose read the
same functions) and as the store-only job `jobs chain-repair` (dry run by default; --apply --log F; --undo --log F).

Texts a rule reads, all stored: the row's own title and terms, the quotes of its sources, and the stored text of a
cited page when the store has one (page_raw, page_snapshot, site_page). No fetch, no model.

CHANGE rules (the row's fields are rewritten; a rule only ever narrows what the row claims):
  vary        the page or the row's own words say the offer's availability varies by location ("offers vary by
              location", "participation may vary", "at participating locations") -> participating = 1; prices only
              ("prices may vary", "prices higher in AK and HI") -> caveat `prices_vary`. A page-wide statement holds
              for every offer citing that page. Read by search.area_note as "at participating locations" / "prices
              may vary by location".
  dine_in     the offer's own words, quote or block on its page say dine-in only, and the row's channel is `any` or
              empty -> channel `in_store`, gate `dine_in`.
  purchase    the offer's own words or quote say "with (the) purchase of ..." / "with a $N purchase" / "minimum
              purchase", and the row has no `with_purchase` / `min_spend` gate -> the gate (min_spend with the amount
              in tags.min_spend when one is stated).

HOLD rules (the offer is not served: hold `chain_hold:<offer_id>` (holds.py), read by chain_offers.served):
  duplicate   a second servable row of one chain for the same offer (same title once folded, or discover.brand_twins
              on rows citing the same page): the copy last confirmed, else with fewer sources, is held.
  one_view    every page the offer cites was read in ONE restaurant's view ("your fleming's: san diego, ca", "my
              restaurant: ..."): the offer is that restaurant's, not the brand's.
  region_list the offer's regions come from a list of cities or one state's stores the row cannot place a branch in
              ("only available at" + named cities), or a state its own words name only to exclude ("not Illinois"):
              where it holds cannot be decided per branch.

ATLAS_CHAIN_HOLDS=0 serves held offers again at once (chain_offers.served), without an undo. The CHANGE rules are
on by default since 2026-12-08 (write path and job; the server and the morning job ran them; their registered read
missed its bar, 14/21 right, bar 85%, although no row they changed was made wrong). ATLAS_CHAIN_TERMS=0: the job
plans the HOLD rules only.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
from ..switches import switch as _switch
import re
from collections import Counter
from datetime import datetime, timezone

SOURCE = "chain-repair"
CHANGE_KINDS = ("vary", "dine_in", "purchase")
HOLD_KINDS = ("duplicate", "one_view", "region_list")
# (2026-12-06, chain-fixes2; atlas/chain_fixes.py) not-a-deal holds, breakfast meal period, app / online channel: on
# unless ATLAS_CHAIN_FIXES=0, whatever ATLAS_CHAIN_TERMS says
FIX_CHANGE_KINDS = ("meal_period", "channel")
FIX_HOLD_KINDS = ("not_deal",)
FIX_KINDS = FIX_CHANGE_KINDS + FIX_HOLD_KINDS
KINDS = CHANGE_KINDS + HOLD_KINDS + FIX_KINDS
HOLD_PREFIX = "chain_hold:"             # hold kind (holds.py; was the meta key prefix)


def holds_on() -> bool:
    """ATLAS_CHAIN_HOLDS (default on): `0` serves every held chain offer again."""
    return _switch("ATLAS_CHAIN_HOLDS")


_ONCE: contextvars.ContextVar[list | None] = contextvars.ContextVar("chain_held_once", default=None)


@contextlib.contextmanager
def held_once():
    """held() is worked out once in here: for a read of thousands of venues (objects.serving), each of which asks for it."""
    tok = _ONCE.set([])
    try:
        yield
    finally:
        _ONCE.reset(tok)


def held(con) -> dict[str, str]:
    """{offer_id: reason} of the chain offers the job holds (empty with ATLAS_CHAIN_HOLDS=0)."""
    once = _ONCE.get()
    if once is None:
        return _held(con)
    if not once:
        once.append(_held(con))
    return dict(once[0])


def _held(con) -> dict[str, str]:
    if not holds_on():
        return {}
    try:
        from . import holds
        rows = [(HOLD_PREFIX + o, v) for o, v in holds.every(con, HOLD_PREFIX).items()]     # (plan PR 21)
    except Exception:
        return {}
    out, kept, nd = {}, {}, []
    for k, v in rows:
        try:
            j = json.loads(v) or {}
        except ValueError:
            j = {}
        if j.get("kind") == "not_deal":
            nd.append(k[len(HOLD_PREFIX):])
            continue
        out[k[len(HOLD_PREFIX):]] = j.get("kind") or "held"
        if j.get("kind") == "duplicate" and j.get("kept"):
            kept[k[len(HOLD_PREFIX):]] = j["kept"]
    if kept:
        # (review of #149) a duplicate's hold lapses once the row it was folded into is no longer servable (ended,
        # rejected, excluded, gone, or held itself): the offer is never dropped altogether
        q = ",".join("?" * len(kept))
        live = {r[0] for r in con.execute(f"SELECT offer_id FROM chain_offer WHERE status IN ('active','uncertain') "
                                          f"AND offer_id IN ({q})", list(set(kept.values())))}
        for oid, k in kept.items():
            if k not in live or k in out:
                out.pop(oid, None)
    if nd:
        # (chain-fixes2) a not-a-deal mark is read again against the row as it is now: a row reworded so that no class
        # fits is served again; ATLAS_CHAIN_FIXES=0 reads no such mark
        from . import chain_fixes
        if chain_fixes.on():
            try:
                # (review) an owner decision made after the mark wins: the owner's offers are never held by a rule
                from . import chain_offers as _co
                locked = _co.owner_locked(con)
                nd = [x for x in nd if x not in locked]
                for i in range(0, len(nd), 500):
                    q = ",".join("?" * len(nd[i:i + 500]))
                    cur = con.execute(f"SELECT * FROM chain_offer WHERE offer_id IN ({q}) AND status IN "
                                      f"('active','uncertain')", nd[i:i + 500])
                    names = [c[0] for c in cur.description]
                    for r in cur:
                        row = dict(zip(names, tuple(r)))
                        if chain_fixes.not_deal_of(row):
                            out[row["offer_id"]] = "not_deal"
            except Exception:  # noqa: BLE001 - the read of marks fails open (serves the row)
                pass
    return out


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _fold(s: str | None) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("’", "'").replace("–", "-").replace("—", "-")).lower()


def _own(row: dict) -> str:
    """The row's own words: title, terms and its sources' quotes."""
    q = [str(s.get("quote") or "") for s in _jl(row.get("sources")) or [] if isinstance(s, dict)]
    return _fold(" | ".join([str(row.get("title") or ""), str(row.get("terms") or ""), *q]))


# ---------------------------------------------------------------- vary
# availability varies: participating; the words before "vary" name what varies (offers, participation, items ...)
_VARY_PART = re.compile(
    r"\b(?:participation|availability)\s+(?:is\s+)?(?:at\s+the\s+discretion|subject\s+to)\b|"
    r"\b(?:at|in|from)\s+(?:select|participating)\s+(?:[a-z'&.-]+\s+){0,2}(?:locations?|restaurants?|stores?|shops?|"
    r"units?|bakeries|cafes?)\b|\bparticipating\s+(?:[a-z'&.-]+\s+){0,2}(?:locations?|restaurants?|stores?|shops?)\b|"
    r"\b(?:not\s+(?:valid|available)\s+at\s+all\s+(?:locations|restaurants|stores))\b|"
    r"\b(?:offers?|deals?|promotions?|specials?)\s+var(?:y|ies)\s+by\s+(?:location|restaurant|store|market|franchise)\b")
# a list of things that "may vary" ("prices, participation, delivery area, and charges may vary by store"): availability
# varies when the list names participation, offers, items, the menu or availability
_VARY_WORD = re.compile(r"\b(?:may\s+|can\s+|will\s+|might\s+|could\s+)?(?:vary|varies|differ)\b")
# (2026-12-06, after the full read) "menu" alone and "selection" are not availability ("menu prices may vary",
# Denny's "seasonal fruit (selection may vary)")
_AVAIL_NOUN = re.compile(r"\b(?:participation|offers?|deals?|promotions?|promos?|coupons?|specials?|(?:menu\s+)?items?|"
                         r"availability|products?)\b")
_VARY_PRICE = re.compile(r"\bprices?\s+(?:and\s+[a-z]+\s+)?(?:may\s+|can\s+|will\s+)?(?:vary|differ|be\s+higher)\b|"
                         r"\bprices?\s+(?:are\s+)?higher\s+in\b|\bregional\s+pricing\b|\bplus\s+tax\b(?!\s+and)|"
                         r"\bexcludes?\s+(?:alaska|hawaii)\b")
# what does not count: a site disclaimer about information, nutrition or times
_VARY_NOT = re.compile(r"\b(?:information|nutrition(?:al)?|calories?|hours?|times?|validity|expiration|dates?)\s+(?:on\s+this\s+site\s+)?(?:may\s+)?"
                       r"(?:vary|varies)\b")


def _vary_lists(t: str):
    """Every "<list of things> may vary" whose list (the clause's last 6 words before it) names participation,
    offers, items or availability, in order."""
    for m in _VARY_WORD.finditer(t):
        before = " ".join(re.split(r"[.;:|!?()]", t[max(0, m.start() - 90):m.start()])[-1].split()[-6:])
        if _AVAIL_NOUN.search(before):
            yield m


_PRICED_RX = re.compile(r"[$£€]\s?\d")
_BOUND = re.compile(r"[;|!?]|\.(?!\d)")
_AMPM = re.compile(r"\b([ap])\.m\.")


class _Sentences:
    """The sentences of one text, split once (on ; | ! ? and a period not inside a number; "a.m." / "p.m." are not
    ends): the sentence around a position by bisection (review: re-scanning the text for each match was quadratic,
    100 s on a 100k-character page)."""
    def __init__(self, t: str):
        self.t, self.b = t, [m.start() for m in _BOUND.finditer(t)]

    def at(self, i: int) -> str:
        import bisect
        k = bisect.bisect_right(self.b, i - 1)
        a = self.b[k - 1] + 1 if k > 0 else 0
        e = self.b[k] if k < len(self.b) else len(self.t)
        return self.t[a:e]


def vary_of(row: dict, page: str | None) -> dict | None:
    """{"set": {...}, "why": words} when the row's own words or its page say where it holds varies and the row does
    not carry it; None otherwise. On a page, a statement inside another offer's priced sentence (Cinnabon's "$1.25 ...
    in person only at participating bakeries") is that offer's term, not the page's: the first statement in an
    unpriced sentence counts."""
    tags = _jl(row.get("tags")) or {}
    cav = {str(c) for c in tags.get("caveat") or []}
    gates = {str(g) for g in _jl(row.get("gates")) or []}
    has_part = bool(row.get("participating")) or "select_locations" in gates or "participating_locations" in cav
    if not has_part:
        for src, text in (("own words", _own(row)), ("page", _fold(page))):
            if not text:
                continue
            t = _VARY_NOT.sub(" ", _AMPM.sub(r"\1m", text))
            cands = sorted(list(_VARY_PART.finditer(t)) + list(_vary_lists(t)), key=lambda x: x.start())
            if src == "page":
                sent = _Sentences(t)
                cands = [x for x in cands if not _PRICED_RX.search(sent.at(x.start()))]
            if cands:
                m = cands[0]
                return {"set": {"participating": 1}, "why": f"{src}: {t[max(0, m.start() - 50):m.end() + 30].strip()}"}
    if has_part or "prices_vary" in cav:
        return None
    for src, text in (("own words", _own(row)), ("page", _fold(page))):
        m = _VARY_PRICE.search(text or "")
        if m:
            return {"set": {"caveat+": "prices_vary"},
                    "why": f"{src}: {text[max(0, m.start() - 50):m.end() + 30].strip()}"}
    return None


# ---------------------------------------------------------------- dine-in
_DINE_ONLY = re.compile(r"\bdine[- ]?in\s+only\b|\bfor\s+dine[- ]?in\s+(?:guests|orders|customers)?\s*only\b|"
                        r"\bonly\s+(?:for|with|on|at)\s+dine[- ]?in\b|\bvalid\s+(?:for|on|with)\s+dine[- ]?in\s+"
                        r"(?:orders\s+)?only\b|\bavailable\s+(?:for\s+)?dine[- ]?in\s+only\b|\bin[- ]restaurant\s+only\b|"
                        r"\bnot\s+(?:valid|available)\s+(?:for|on|with)\s+(?:to[- ]?go|take[- ]?out|carry[- ]?out|online|"
                        r"delivery|third[- ]party)[^.;|]{0,40}?(?:or|and)\s+(?:to[- ]?go|take[- ]?out|carry[- ]?out|online|"
                        r"delivery|third[- ]party)")
_DINE_OR = re.compile(r"\bdine[- ]?in\s*,?\s+(?:or|and|&|/)\s+(?:to[- ]?go|take[- ]?out|carry[- ]?out|pick[- ]?up|online|delivery)|"
                      r"\b(?:to[- ]?go|take[- ]?out|carry[- ]?out|pick[- ]?up|online|delivery)\s+(?:or|and|&|/)\s+dine[- ]?in")


_DINE_TERM = re.compile(r"(?:^|[,(;|]\s*|\b(?:for|when\s+you|valid|available|served)\s+)dine[- ]?in\b(?!\s+(?:or|and|&|/)\b)"
                        r"(?!\s+(?:menu|experience|seating|room|area))|\bwhen\s+you\s+dine\s+(?:in|with\s+us)\b")


_OTHER_CHANNEL = re.compile(r"\b(?:to[- ]?go|take[- ]?out|carry[- ]?out|pick[- ]?up|online|delivery|drive[- ]?thru|curbside)\b")


def dine_in_of(row: dict, block: str | None = None) -> dict | None:
    """Dine-in only in the offer's own words (title, terms, its quotes), on a row served for any channel. (The
    offer's block on its page was tried and dropped: a chain page's block often holds the next offer's fine print,
    Miller's Ale House's "kids eat free ... dine in only" beside six other offers.)"""
    if (row.get("channel") or "any") != "any":
        return None
    gates = {str(g) for g in _jl(row.get("gates")) or []}
    if "dine_in" in gates:
        return None
    for src, text in (("own words", _own(row)),):
        if not text or _DINE_OR.search(text):
            continue
        m = _DINE_ONLY.search(text) or _DINE_TERM.search(text)
        if m and not _DINE_ONLY.search(text) and _OTHER_CHANNEL.search(_Sentences(text).at(m.start())):
            continue                 # (review of #149) "takeout, dine in, delivery": one channel of several
        if m:
            return {"set": {"channel": "in_store", "gate+": "dine_in"},
                    "why": f"{src}: {text[max(0, m.start() - 50):m.end() + 20].strip()}"}
    return None


# ---------------------------------------------------------------- with purchase
_WITH_PURCHASE = re.compile(r"\bwith\s+(?:the\s+|any\s+|a\s+|your\s+)?(?:qualifying\s+)?purchase\s+of\b|"
                            r"\bwith\s+(?:any|a|the|your)\s+(?:qualifying\s+)?(?:[a-z-]+\s+){0,2}purchase\b|"
                            r"\bwhen\s+you\s+(?:buy|purchase|order)\s+(?:a|an|any|one|two|2)\b|"
                            r"\bpurchase\s+(?:of\s+)?(?:a|an|any|one)\s+[a-z-]+[^.;|]{0,30}\s+(?:required|to\s+get|and\s+get)\b")
_MIN = re.compile(r"\bwith\s+(?:a|any|the|your)?\s*\$\s?(\d+(?:\.\d\d)?)\s?\+?\s+(?:or\s+more\s+)?(?:qualifying\s+|minimum\s+)?"
                  r"(?:purchase|order)\b|\b(?:minimum|min\.?)\s+(?:purchase|order|spend)\s+(?:of\s+)?\$\s?(\d+(?:\.\d\d)?)|"
                  r"\b(?:purchase|order)s?\s+of\s+\$\s?(\d+(?:\.\d\d)?)\s?\+?\s*(?:or\s+more)?\b|"
                  r"\$\s?(\d+(?:\.\d\d)?)\s?\+\s+(?:qualifying\s+)?(?:purchase|order)\b")


def purchase_of(row: dict) -> dict | None:
    """A with-purchase step or a purchase minimum the offer's own words or quote state that its gates lack."""
    gates = {str(g) for g in _jl(row.get("gates")) or []}
    if gates & {"with_purchase", "min_spend"}:
        return None
    text = _own(row)
    m = _MIN.search(text)
    if m:
        amt = next(g for g in m.groups() if g)
        return {"set": {"gate+": "min_spend", "min_spend": float(amt)},
                "why": f"own words: {text[max(0, m.start() - 40):m.end() + 20].strip()}"}
    m = _WITH_PURCHASE.search(text)
    if m:
        return {"set": {"gate+": "with_purchase"}, "why": f"own words: {text[max(0, m.start() - 40):m.end() + 20].strip()}"}
    return None


# ---------------------------------------------------------------- one restaurant's view
_ONE_VIEW = re.compile(r"\b(?:your|my|selected|current)\s+(?:[a-z'&.-]+\s+){0,3}?[a-z'&.-]+\s*:\s*[a-z .'-]{2,40},\s*(?:(?:al|ak|az|ar|ca|co|ct|de|dc|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)(?=\s*(?:\d|$|[|.;)\-]|change|switch|view))|alabama|alaska|arizona|arkansas|california|"
                       r"colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|"
                       r"louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|"
                       r"nevada|new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|"
                       r"oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|"
                       r"washington|west virginia|wisconsin|wyoming)\b|"
                       r"\b(?:you(?:'re| are)\s+(?:viewing|ordering\s+from|shopping)|showing\s+(?:offers|menu)\s+for)\s+"
                       r"(?:the\s+)?[a-z .'-]{2,40},\s*(?:al|ak|az|ar|ca|co|ct|de|dc|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)(?=\s*(?:\d|$|[|.;)\-]))")


def one_view_of(row: dict, pages: dict[str, str]) -> dict | None:
    """Every cited page with stored text was read in one restaurant's view (and at least one was): the offer is that
    restaurant's. A page with no stored text leaves the rule undecided (None)."""
    urls = [s.get("url") for s in _jl(row.get("sources")) or [] if isinstance(s, dict) and s.get("url")]
    if not urls or any(u not in pages for u in urls):
        return None
    hits = []
    for u in urls:
        m = _ONE_VIEW.search(_fold(pages[u])[:6000])
        if not m:
            return None
        hits.append(m.group(0))
    return {"hold": "one_view", "why": "page read in one restaurant's view: " + "; ".join(dict.fromkeys(hits))}


# ---------------------------------------------------------------- regions the row cannot place a branch in
_CITY_LIST = re.compile(r"\bonly\s+(?:available|valid|offered|served)\s+at\b(?!\s+(?:participating|select|all|our|any|the\s+bar|"
                        r"dine|restaurants?\b|locations?\b|stores?\b))|\bat\s+the\s+following\s+(?:locations|restaurants)\b|"
                        r"\bparticipating\s+(?:locations|restaurants)\s*(?:include|are)\s*:")


def region_list_of(row: dict, page: str | None) -> dict | None:
    """A regional offer whose own words name a state only to exclude it ("(not Illinois)"), or whose words or page
    hand its limit to a list of named stores or cities."""
    regions = [str(r).upper() for r in _jl(row.get("regions")) or [] if r]
    if not regions:
        return None
    own = _own(row)
    ex = excluded_regions(regions, own)
    if ex:
        return {"hold": "region_list", "why": f"regions name {', '.join(ex)}, which the row's own words exclude"}
    for src, text in (("own words", own), ("page", _fold(page))):
        m = _CITY_LIST.search(text or "")
        if m:
            return {"hold": "region_list", "why": f"{src}: {text[max(0, m.start() - 60):m.end() + 80].strip()}"}
    return None


# ---------------------------------------------------------------- duplicates
def _norm_title(t: str | None) -> str:
    return re.sub(r"[^a-z0-9$%.]+", " ", _fold(t)).strip()


def duplicates_of(rows: list[dict]) -> dict[str, dict]:
    """{held offer_id: {"hold": "duplicate", "why": ...}} among one chain's servable rows: the same title once folded,
    or brand twins citing the same page. The kept row is the one confirmed last (checked_at), then with more
    sources, then seen first."""
    from . import chain_offers as co, discover
    out: dict[str, dict] = {}
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["brand_key"], []).append(r)

    for bk, rs in by.items():
        # confirmed last first, then more sources, then seen first (review of #149: a stable two-pass sort)
        rs = sorted(rs, key=lambda r: str(r.get("first_seen") or ""))
        rs = sorted(rs, key=lambda r: (str(r.get("checked_at") or ""), len(_jl(r.get("sources")) or [])), reverse=True)
        kept: list[dict] = []
        for r in rs:
            urls = {s.get("url") for s in _jl(r.get("sources")) or [] if isinstance(s, dict)}
            twin = None
            for k in kept:
                kurls = {s.get("url") for s in _jl(k.get("sources")) or [] if isinstance(s, dict)}
                if sorted(_jl(k.get("regions")) or []) != sorted(_jl(r.get("regions")) or []) or \
                        co._when(k) != co._when(r):
                    continue                 # (review of #149) another region's or another window's offer
                if _norm_title(k["title"]) == _norm_title(r["title"]) or \
                        (urls & kurls and discover.brand_twins(co._as_deal(k), co._as_deal(r))):
                    twin = k
                    break
            if twin is None:
                kept.append(r)
            else:
                out[r["offer_id"]] = {"hold": "duplicate", "why": f"same offer as {twin['offer_id']} ({twin['title'][:60]})",
                                      "kept": twin["offer_id"]}
    return out


# ---------------------------------------------------------------- stored text
def saved_pages(paths) -> list:
    """Read-only connections to saved page files (`--pages`: sqlite with a table page(url, text, at), as the audit
    reads save them); never fetched here."""
    import sqlite3
    out = []
    for p in paths or []:
        if p and os.path.exists(p):
            out.append(sqlite3.connect(f"file:{p}?mode=ro", uri=True))
    return out


def stored_page(con, url: str, cache: dict | None = None, saved: list | None = None) -> str | None:
    """The newest stored visible text of a page (page_raw body, page_snapshot, site_page, or a saved page file),
    or None."""
    if cache is not None and url in cache:
        return cache[url]
    from . import verify
    from .eval_gate import _alts, _unz
    us = _alts(url)
    q = ",".join("?" * len(us))
    cands = []
    for raw, at in con.execute(f"SELECT raw, read_at FROM page_raw WHERE url IN ({q})", us):
        cands.append((str(at or ""), "raw", raw))
    if cache is None:
        cache = {}
    if "\0snap" not in cache:            # page_snapshot has no index on url: one pass for the whole plan
        idx: dict = {}
        for h, u, at in con.execute("SELECT hash, url, at FROM page_snapshot WHERE url IS NOT NULL"):
            idx.setdefault(u, []).append((h, at))
        try:                            # (2026-12-06) chain pages: chain_page names the url, the snapshot has none
            for h, u, at in con.execute("SELECT hash, url, read_at FROM chain_page"):
                idx.setdefault(u, []).append((h, at))
        except Exception:  # noqa: BLE001
            pass
        cache["\0snap"] = idx
    for u in us:
        for h, at in cache["\0snap"].get(u, []):
            r = con.execute("SELECT text FROM page_snapshot WHERE hash=?", (h,)).fetchone()
            if r:
                cands.append((str(at or ""), "text", r[0]))
    for t, at in con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({q}) AND status='ok'", us):
        cands.append((str(at or ""), "text", t))
    for sv in saved or []:
        try:
            for t, at in sv.execute(f"SELECT text, at FROM page WHERE url IN ({q}) AND text IS NOT NULL", us):
                cands.append((str(at or ""), "text", t))
        except Exception:
            pass
    text = None
    for _, kind, blob in sorted(cands, key=lambda c: c[0], reverse=True):
        s = _unz(blob)
        if "<" in s[:5000] and re.search(r"<(?:html|head|body|div|p|span|script|meta)\b", s[:20000], re.I):
            s = verify.page_text(verify.with_embedded(s))
        if s.strip():
            text = s
            break
    cache[url] = text
    return text


# ---------------------------------------------------------------- plan / apply / undo
def rules_for(row: dict, pages: dict[str, str], kinds=KINDS) -> list[dict]:
    """Every rule's verdict on one row: changes ({"kind", "set", "why"}) and holds ({"kind", "hold", "why"})."""
    from . import chain_offers as co
    urls = [s.get("url") for s in _jl(row.get("sources")) or [] if isinstance(s, dict) and s.get("url")]
    page = " | ".join(pages[u] for u in urls if pages.get(u)) or None
    block = None
    if page and "dine_in" in kinds:
        for u in urls:
            if pages.get(u):
                own, card = co.offer_block(row, pages[u])
                block = " | ".join(x for x in (block, own) if x) or None
    out = []
    for k, fn in (("vary", lambda: vary_of(row, page)), ("dine_in", lambda: dine_in_of(row, block)),
                  ("purchase", lambda: purchase_of(row)), ("one_view", lambda: one_view_of(row, pages)),
                  ("region_list", lambda: region_list_of(row, page))):
        if k in kinds:
            r = fn()
            if r:
                out.append({"kind": k, **r})
    from . import chain_fixes
    if chain_fixes.on():
        if "not_deal" in kinds:
            c = chain_fixes.not_deal_of(row)
            if c:
                out.append({"kind": "not_deal", "hold": "not_deal", "class": c["class"], "why": f"{c['class']}: {c['why']}"})
        for k, fn in (("meal_period", chain_fixes.meal_period_of), ("channel", chain_fixes.channel_of)):
            if k in kinds:
                r = fn(row, pages)
                if r:
                    out.append({"kind": k, **r})
    return out


def apply_set(row: dict, sets: dict) -> dict:
    """The row with one rule's `set` applied (pure). `gate+` / `caveat+` add to the gates / tags caveat;
    `min_spend` goes to tags.min_spend."""
    r = dict(row)
    tags = _jl(r.get("tags")) or {}
    tags = dict(tags) if isinstance(tags, dict) else {}
    gates = list(_jl(r.get("gates")) or [])
    for k, v in sets.items():
        if k == "gate+":
            if v not in gates:
                gates.append(v)
        elif k == "caveat+":
            tags["caveat"] = sorted(set(tags.get("caveat") or []) | {v})
        elif k == "min_spend":
            tags["min_spend"] = [v]
        elif k == "meal_period":
            tags["meal_period"] = [v]
        else:
            r[k] = v
    r["gates"] = json.dumps(sorted(set(gates)))
    r["tags"] = json.dumps(tags)
    return r


def terms_on() -> bool:
    """ATLAS_CHAIN_TERMS: the CHANGE rules at the chain write path (chain_offers._put, propose) and in `jobs
    chain-repair`. On by default since 2026-12-08 (adopted; the registered blind read was 14 of 21 right by both, bar
    85%; docs/DECISIONS.md). `0`: offers are written as before and the job plans holds only."""
    return _switch("ATLAS_CHAIN_TERMS")


def narrow(row: dict, page: str | None = None, skip=()) -> tuple[dict, list[str]]:
    """(the row with every CHANGE rule applied, the rules that changed it); pure. The write path's entry point: the
    row's own words always, the page's words when the caller has the page. `skip`: rules not to apply (the limits a
    reviewer lifted from this offer, reviewer_lifted)."""
    kinds = []
    for k, fn in (("vary", lambda r: vary_of(r, page)), ("dine_in", lambda r: dine_in_of(r)),
                  ("purchase", lambda r: purchase_of(r))):
        if k in skip:
            continue
        c = fn(row)
        if c:
            row = apply_set(row, c["set"])
            kinds.append(k)
    return row, kinds


def reviewer_lifted(con, offer_id: str | None) -> set[str]:
    """(review of #149) The CHANGE rules a reviewer or the owner undid or turned down for this offer, by the latest
    decision on each limit (change_id order): an approved update that took `participating` 1 -> 0 or removed the
    dine_in / with_purchase / min_spend gate lifts it; a REJECTED update that would have added it turns it down; an
    approved update that puts it back clears both. A rule never puts back a limit a person lifted or turned down."""
    if not offer_id:
        return set()
    state: dict[str, bool] = {}
    for b, a, verdict in con.execute("SELECT before, after, verdict FROM chain_offer_change WHERE offer_id=? AND "
                                     "kind='update' AND verdict IN ('approved','rejected') AND reviewer IN "
                                     "('agent','owner') ORDER BY change_id", (offer_id,)):
        try:
            b, a = json.loads(b or "{}") or {}, json.loads(a or "{}") or {}
        except ValueError:
            continue
        ups, downs = set(), set()
        if "participating" in a:
            if b.get("participating") and not a.get("participating"):
                downs.add("vary")
            elif a.get("participating") and not b.get("participating"):
                ups.add("vary")
        if "gates" in a:
            gb, ga = set(b.get("gates") or []), set(a.get("gates") or [])
            for k, gs in (("dine_in", {"dine_in"}), ("purchase", {"with_purchase", "min_spend"})):
                if gs & (gb - ga):
                    downs.add(k)
                elif gs & (ga - gb):
                    ups.add(k)
        for k in downs:
            if verdict == "approved":
                state[k] = True          # lifted
        for k in ups:
            state[k] = verdict == "rejected"   # turned down, or put back
    return {k for k, v in state.items() if v}


def excluded_regions(regions, text: str) -> list[str]:
    """The states of `regions` the offer's own words name only to exclude ("participating locations (not Illinois)")."""
    from . import discover
    own = _fold(text)
    out = []
    for r in [str(x).upper() for x in regions or [] if x]:
        name = discover._STATE_NAME.get(r, "").lower()
        if name and re.search(rf"\b(?:not|except|excluding|excludes?)\s+(?:in\s+)?{re.escape(name)}\b", own) and \
                not re.search(rf"(?<!not )\bin\s+{re.escape(name)}\b", own):
            out.append(r)
    return out


_STATE = ("participating", "channel", "gates", "tags", "status")


def _state(con, oid: str) -> dict | None:
    r = con.execute(f"SELECT {', '.join(_STATE)} FROM chain_offer WHERE offer_id=?", (oid,)).fetchone()
    if r is None:
        return None
    from . import holds
    h = holds.row_key(con, HOLD_PREFIX + oid)
    return {k: r[k] for k in _STATE} | {"hold": h[0] if h else None}


def plan(con, kinds=KINDS, served_only: bool = True, pages: list | None = None) -> dict:
    """Every servable chain offer (active / uncertain; with served_only, also not in disagreement with `deals`, as
    chain_offers.served reads them) judged by the rules on stored text."""
    from . import chain_offers as co
    rows = [dict(r) for r in con.execute("SELECT * FROM chain_offer WHERE status IN ('active','uncertain') "
                                         "ORDER BY brand_key, offer_id")]
    if served_only:
        live = {d["deal_id"] for d in co.served(con, sorted({r["brand_key"] for r in rows}), with_holds=False)}
        rows = [r for r in rows if r["offer_id"] in live]
    locked = co.owner_locked(con)
    rows = [r for r in rows if r["offer_id"] not in locked]
    from . import holds
    already = set(held(con)) if holds_on() else set(holds.every(con, HOLD_PREFIX))
    cache: dict = {}
    saved = saved_pages(pages)
    out, counts = [], Counter()
    dups = duplicates_of([r for r in rows if r["offer_id"] not in already]) if "duplicate" in kinds else {}
    for r in rows:
        if r["offer_id"] in already:
            counts["already_held"] += 1
            continue
        urls = [s.get("url") for s in _jl(r.get("sources")) or [] if isinstance(s, dict) and s.get("url")]
        pages = {u: t for u in urls if (t := stored_page(con, u, cache, saved))}
        got = rules_for(r, pages, kinds)
        if r["offer_id"] in dups:
            got.append({"kind": "duplicate", **dups[r["offer_id"]]})
        if not got:
            continue
        hold = next((g for g in got if g.get("hold")), None)
        changes = [g for g in got if g.get("set")]
        o = {"offer_id": r["offer_id"], "brand_key": r["brand_key"], "title": r["title"],
             "before": {k: r[k] for k in _STATE} | {"hold": None}, "pages": sorted(pages)}
        if hold:
            o["hold"] = {"kind": hold["kind"], "why": hold["why"], **({"kept": hold["kept"]} if hold.get("kept") else {}),
                         **({"class": hold["class"]} if hold.get("class") else {})}
            counts["hold:" + hold["kind"]] += 1
        else:
            after = r
            for c in changes:
                after = apply_set(after, c["set"])
                counts["change:" + c["kind"]] += 1
            o["changes"] = changes
            o["after"] = {k: after[k] for k in _STATE}
        out.append(o)
    counts["rows"] = len(out)
    counts["servable_read"] = len(rows)
    return {"counts": dict(counts), "rows": out, "kinds": list(kinds)}


def _lapsed_not_deal(con, oid: str, mark: str) -> bool:
    try:
        if (json.loads(mark) or {}).get("kind") != "not_deal":
            return False
    except ValueError:
        return False
    from . import chain_fixes
    r = con.execute("SELECT * FROM chain_offer WHERE offer_id=?", (oid,))
    names = [c[0] for c in r.description]
    row = r.fetchone()
    return row is not None and chain_fixes.not_deal_of(dict(zip(names, tuple(row)))) is None


def apply(con, p: dict, log: str) -> dict:
    """Write every planned change or hold; one JSON line per row (before / after) to `log`; a chain_offer_change row
    each (proposed_by SOURCE, auto_applied). A row whose state moved since the plan is left alone. Caller holds the
    locks; commits."""
    from . import chain_offers as co, holds, store
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            oid = o["offer_id"]
            before = _state(con, oid)
            if before is not None and before["hold"] and not o.get("hold") and _lapsed_not_deal(con, oid, before["hold"]):
                # (review) a not_deal mark whose row no longer classes (served again by held()) no longer blocks a change
                holds.drop(con, HOLD_PREFIX, oid)
                f.write(json.dumps({"kind": "lapsed", "at": store.now_iso(), "offer_id": oid, "mark": before["hold"]}) + "\n")
                before = _state(con, oid)
                done["lapsed_mark_removed"] += 1
            if before is None or {k: before[k] for k in _STATE} != {k: o["before"][k] for k in _STATE} or before["hold"]:
                done["changed_since"] += 1
                continue
            if o.get("hold"):
                v = json.dumps({**o["hold"], "at": store.now_iso(), "job": SOURCE})
                holds.put(con, HOLD_PREFIX, oid, v)
                co.log_change(con, oid, o["brand_key"], "update", {"served": True}, {"served": False, "hold": o["hold"]["kind"]},
                              SOURCE, {"why": o["hold"]["why"]}, f"{SOURCE}: hold ({o['hold']['kind']})", "auto_applied", "rules")
                done["hold:" + o["hold"]["kind"]] += 1
            else:
                a = o["after"]
                con.execute("UPDATE chain_offer SET participating=?, channel=?, gates=?, tags=?, updated_at=? WHERE offer_id=?",
                            (a["participating"], a["channel"], a["gates"], a["tags"], store.now_iso(), oid))
                co.log_change(con, oid, o["brand_key"], "update",
                              {k: o["before"][k] for k in ("participating", "channel", "gates", "tags")},
                              {k: a[k] for k in ("participating", "channel", "gates", "tags")}, SOURCE,
                              {"why": "; ".join(f"{c['kind']}: {c['why']}" for c in o["changes"])},
                              f"{SOURCE}: " + ", ".join(c["kind"] for c in o["changes"]) + " (rule: only narrows)",
                              "auto_applied", "rules")
                for c in o["changes"]:
                    done["change:" + c["kind"]] += 1
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "offer_id": oid, "before": before,
                                "after": _state(con, oid), "plan": o}, default=str) + "\n")
            done["rows"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` still as --apply left it (fields and hold); a row changed since is left alone and
    counted. Commits."""
    from . import chain_offers as co, holds, store
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") != "apply":
            continue
        oid, a, b = e["offer_id"], e["after"], e["before"]
        now = _state(con, oid)
        if e["plan"].get("hold") and now is not None and now["hold"] == a["hold"]:
            # (review of #149) a hold does not rest on the row's fields: it is undone while its mark is the one written
            holds.drop(con, HOLD_PREFIX, oid)
            co.log_change(con, oid, e["plan"]["brand_key"], "update", {"by": SOURCE}, {"undone": True},
                          f"{SOURCE} --undo", None, f"undo of {SOURCE} {str(e.get('at', ''))[:19]}", "auto_applied", "rules")
            done["undone"] += 1
            continue
        if now != a:
            done["changed_since"] += 1
            continue
        con.execute("UPDATE chain_offer SET participating=?, channel=?, gates=?, tags=? WHERE offer_id=?",
                    (b["participating"], b["channel"], b["gates"], b["tags"], oid))
        holds.drop(con, HOLD_PREFIX, oid)
        co.log_change(con, oid, e["plan"]["brand_key"], "update", {"by": SOURCE}, {"undone": True}, f"{SOURCE} --undo",
                      None, f"undo of {SOURCE} {str(e.get('at', ''))[:19]}", "auto_applied", "rules")
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("chain-repair", help="(2026-12-06, atlas/chain_repair.py, atlas/chain_fixes.py) store-only: "
                                            "chain offers' participating / dine-in / with-purchase terms, breakfast "
                                            "meal period and app / online channel repaired from stored text; "
                                            "duplicates, one-restaurant pages, city-list regions and rows that are "
                                            "not deals held; dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--kind", action="append", choices=KINDS, help="only these rules (repeatable; default all)")
    x.add_argument("--all-servable", action="store_true",
                   help="also offers chain_offers.served leaves out today (in disagreement with `deals`)")
    x.add_argument("--pages", action="append", default=None,
                   help="also read page texts saved in this sqlite file (table page(url, text, at)); repeatable")
    x.add_argument("--report", default=None, help="write every planned change to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    from . import chain_fixes
    kinds = tuple(a.kind or (((CHANGE_KINDS + HOLD_KINDS) if terms_on() else HOLD_KINDS) +
                             (FIX_KINDS if chain_fixes.on() else ())))
    if set(kinds) & set(CHANGE_KINDS) and not terms_on():
        print(json.dumps({"error": "the change rules (vary, dine_in, purchase) need ATLAS_CHAIN_TERMS=1"}))
        return 2
    if set(kinds) & set(FIX_KINDS) and not chain_fixes.on():
        print(json.dumps({"error": "the rules meal_period, channel and not_deal are off with ATLAS_CHAIN_FIXES=0"}))
        return 2
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"chain-repair-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "kinds": list(kinds)}
    if mode == "dry-run":
        p = plan(con, kinds=kinds, served_only=not a.all_servable, pages=a.pages)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res["counts"] = p["counts"]
        res["rows"] = [{"offer_id": o["offer_id"], "chain": o["brand_key"], "title": o["title"][:70],
                        **({"hold": o["hold"]} if o.get("hold") else
                           {"changes": [{"kind": c["kind"], "why": c["why"][:140]} for c in o["changes"]]})}
                       for o in p["rows"]]
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                p = plan(con, kinds=kinds, served_only=not a.all_servable, pages=a.pages)    # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
