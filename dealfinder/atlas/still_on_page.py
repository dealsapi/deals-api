"""Retire only when the offer's own text is gone; release the real held offers; no row without a stated offer
(2026-11-29; docs/DECISIONS.md "Retire only when the offer's text is gone").

Why: the 2026-11-29 refresh retired 4,933 rows on a second page-set absence. A blind read of 150 of them
(judging/morning-2026-11-29) found 30 of 145 wrong: priced offers still on the page read that day, mostly word for
word, often in happy-hour blocks where the times and the prices sit apart, or with their prices on a sibling page read
within 7 days. The model had left the offer out of the page's set twice; the page had not dropped it. The same read
found the run still creating times-only happy hours, unpriced "specials" and regular menu prices as new or rewritten
rows.

What this module holds (pure helpers first; reads take a connection; the jobs write and commit):
  1. retire only when gone   a row absent from the page's new set is retired on the second absence only when none of
                             its stored quote lines is still on the current page text (folded: case, spacing,
                             unicode) nor on another stored page of the venue's own record read within 7 days. Else
                             it is held as STILL_ON_PAGE (deal_refresh how 'held:still_on_page', verdict 'absent': not
                             served, never retired by age alone; judged again on the page's next page-set read).
                             ATLAS_RETIRE_ONLY_GONE=0: the rule of #81 (retired on the second absence).
                             (2026-11-30) each page is searched as the reader's blocks AND as the full cleaned text
                             the retirement record stores (full_text); times_line_held for a priced row quoted only
                             by its times line.
     unretire_still_on_page  `jobs unretire-still-on-page`: the same rule, after the fact, for rows the page-set
                             second-absence path retired since a given time (store-only, no model, no fetch).
  2. release                 removed 2026-12-08 (ATLAS_RELEASE_HELD and part c, never on; tag parked/release-held):
                             a held row is served again only by a later page-set read that finds it.
  3. offer rule              (offer_stated) the one rule at the write point (discover.ingest, before writer.write_local)
                             for the page-set, rolling-parser, refresh and change-checker keys: an offer whose own quote
                             lines state no price, discount or freebie is not stored and no stored row is rewritten
                             into it. ATLAS_OFFER_RULE=0 turns it off.
                             (2026-12-07, sd-quality) the screen (onboarding) and cell-sweep keys get the row-level
                             test instead (ROW_KEYS_DEFAULT, row_refusal): refused only when neither the quote lines
                             nor the row's structured items state an offer, the same test as part 4. Before, those
                             keys had no offer rule at all: 827 of 22,175 served rows on 2026-12-07 stated no offer,
                             all but 6 written by the screen path.
  4. hold unpriced           (no_stated_offer) a derived hold on a served row with no price, discount or freebie in
                             any of its quote lines or structured items (doubt.py reason 'no_stated_offer'), marked by
                             `jobs hold-unpriced --apply` (hold hold_unpriced:<id> (holds.py)); it clears by itself once the
                             row's quote or items state one. ATLAS_HOLD_UNPRICED=0 turns it off."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

STILL_ON_PAGE = "held:still_on_page"     # deal_refresh.how (verdict 'absent'): absent twice, its quote still on the page
UNPRICED_KEY = "hold_unpriced:"          # hold kind (holds.py; was the meta key prefix): the derived hold no_stated_offer
def _on(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip() != "0"


def retire_rule_on() -> bool:
    return _on("ATLAS_RETIRE_ONLY_GONE")


def offer_rule_on() -> bool:
    return _on("ATLAS_OFFER_RULE")


def hold_unpriced_on() -> bool:
    return _on("ATLAS_HOLD_UNPRICED")


# ------------------------------------------------------------------------------------------------ text helpers
def _fold(s: str | None) -> str:
    from . import verify
    return re.sub(r"\s+", " ", verify._fold(s or "")).strip()


def _tight(s: str | None) -> str:
    from . import verify
    return verify._tight(s or "")


def blocks_of(text: str | None) -> list[str]:
    """A stored page text (visible text, one block per line, or one long line, or HTML) as the page-set reader's
    blocks (page_set.text_to_raw + page_blocks). Pure."""
    from . import page_set
    if not text:
        return []
    return page_set.page_blocks(page_set.text_to_raw(text))


def index_of(text: str | None = None, blocks: list[str] | None = None) -> dict:
    from . import page_set
    return page_set.page_index(blocks if blocks is not None else blocks_of(text))


def quote_on(q: str | None, idx: dict | None) -> bool:
    from . import page_set
    return bool(idx) and bool(q) and page_set.quote_on(q, idx)


# (review of #88) words a page repeats for any offer or none: a quote made only of these (and weekdays, months, clock
# times, numbers) is on half the pages of the store ("happy hour monday - friday 4-7pm") and would keep a row held for
# as long as the venue has a happy hour
_GENERIC_WORDS = set("""
happy hour hours hr hrs special specials deal deals daily nightly every day days night nights week weekly weekday
weekdays weekend weekends all close closing open opening late early from to until til till thru through and or the a an
at for on in of with us join our only bar menu menus pm am noon midnight except excluding holidays holiday available
served serving drink drinks food foods select starts start starting ends is are be will we you your here now today
tonight lunch dinner brunch breakfast kitchen patio dine dining room restaurant location locations hour's specially
priced offer offers featuring features enjoy come get see below above more just also plus by per each p m a.m p.m
""".split())
_MONTH_RX = re.compile(r"^(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                       r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)$")
_WEEKDAY_RX = re.compile(r"^(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday|dy)?s?$|"
                         r"^(?:m|t|w|th|f|sa|su)$")
DISTINCT_MIN = 3        # distinctive words a quote needs (2 when it also states a price, discount or freebie: 1)


def distinctive(q: str | None) -> bool:
    """(review of #88) A quote that can stand for its offer on a page: at least DISTINCT_MIN words of 3+ letters that
    are not generic (_GENERIC_WORDS, weekdays, months; numbers and clock times never count), or at least one such
    word when the quote itself states a price, discount or freebie ("$5 wells", "half-price wings"). A times-only line
    ("happy hour monday - friday 3:00 - 6:00pm", "join us for happy hour") is not. Pure."""
    f = _fold(q)
    words = [w for w in re.findall(r"[a-z][a-z'&]+", f)]
    keep = [w for w in words if len(w.strip("'&")) >= 3 and w.strip("'&") not in _GENERIC_WORDS
            and not _MONTH_RX.match(w) and not _WEEKDAY_RX.match(w)]
    if len(set(keep)) >= DISTINCT_MIN:
        return True
    return bool(keep) and bool(OFFER_RX.search(f))


def full_text(body: str | None) -> str:
    """(2026-11-30, "Retire check reads the stored text") The page's full cleaned text exactly as a decision stores it
    (refresh.keep_pages -> page_snapshot: verify.page_text of the raw body, JSON-LD after LD_MARK left out, at most
    refresh.DECISION_CHARS characters); a saved visible text (a snapshot, a site page) folded the same way. Unlike the
    page-set reader's blocks (watch.normalise) it keeps <nav> / <footer> / <template> text, one- and two-character
    lines (a bare "6" or "55" in its own tag beside the item) and repeated blocks, so a quote taken from this text is
    found in it again. Pure."""
    from . import siblings, verify
    if not body:
        return ""
    return as_stored(verify.page_text(body) if siblings.is_html(body) else verify._fold(body))


def as_stored(page_text: str | None) -> str:
    """A visible text (verify.page_text) cut as refresh.keep_pages stores it: JSON-LD after LD_MARK left out, at most
    refresh.DECISION_CHARS characters. The string a retirement's decision_page snapshot holds. Pure."""
    from . import lineage, refresh
    return lineage.visible(page_text or "")[:refresh.DECISION_CHARS]


def text_index(text: str | None) -> dict | None:
    """A full text (full_text) as an index quote_on reads (folded and tight spellings; no blocks). Pure."""
    from . import page_set
    if not text:
        return None
    return {"fold": page_set._fold(text), "tight": page_set._tight(text), "bfold": [], "heads": []}


def page_forms(url: str | None, blocks: list[str] | None, text: str | None) -> list[tuple[str, dict]]:
    """[(url, index)] of one page in both forms rule 1 searches: the page-set reader's blocks and the full stored text
    (a quote on either counts). Pure."""
    out = []
    if blocks:
        out.append((url, index_of(blocks=blocks)))
    ti = text_index(text)
    if ti:
        out.append((url, ti))
    return out


def still_on(quotes: list[str], pages: list[tuple[str, dict]]) -> dict | None:
    """Rule 1: the first of the row's stored quote lines found on one of `pages` [(url, page_index)], as
    {url, quote}; None when every quote is gone from every page. A quote shorter than 8 letters or digits never
    counts (page_set.quote_on), nor (review of #88) one without distinctive content (distinctive: a times-only line
    is on the page for as long as the venue has a happy hour). Pure."""
    for q in quotes:
        if not distinctive(q):
            continue
        for url, idx in pages:
            if quote_on(q, idx):
                return {"url": url, "quote": q}
    return None


# ------------------------------------------------------------------------------------------------ stated offer
# a stated price, discount or freebie
_FREE_NOT = r"(?<!gluten[- ])(?<!dairy[- ])(?<!sugar[- ])(?<!nut[- ])(?<!fat[- ])(?<!smoke[- ])(?<!toll[- ])" \
            r"(?<!feel )(?<!cage[- ])(?<!hands[- ])(?<!cruelty[- ])(?<!grain[- ])(?<!soy[- ])(?<!egg[- ])"
OFFER_RX = re.compile(
    r"[$£€]\s?\d|\b\d+(?:\.\d\d)?\s?\$|\b\d+(?:\.\d+)?\s?(?:¢|cents?\b)|\b\d{1,2}\s?%\s?(?:off|discount|savings?)\b|"
    r"(?<![\d.:/])\d{1,3}\.\d\d\b(?!\s?(?:am|pm|a\.m|p\.m|%|-|–))|"
    # (review of #88) "offered at 50%," / "50%!": a percentage before punctuation too, not a strength or a blend
    r"\b\d{1,2}\s?%(?!\s?(?:abv|alc|alcohol|cacao|agave|juice|beef|whole|rye|wheat|cotton|natural|organic))"
    r"(?=[\s.,;:!)]|$)|\b\d+\s?(?:dollars?|bucks)\b|"
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty)[- ](?:dollars?|bucks)\b|"
    r"\bhalf[- ]?(?:off|price|priced)\b|\b1/2\s?(?:off|price|priced)\b|\bbogo\b|"
    r"\bbuy (?:one|1|any|two|2|\d|an?)\b.{0,50}?\bget\b|\bbuy[- ](?:one|1)[- ]get[- ](?:one|1)\b|\b(?:2|two)[- ]for[- ](?:1|one|\$?\d+)\b|\b\d\s?for\s?\$?\d|"
    # (review of #88) "2-4-1 rail cocktails", "empanadas 2x1", "kids eat free"
    r"\b2[- ]4[- ]1\b|\b2\s?x\s?1\b|\bkids? eats? free\b|"
    # (2026-11-30, gate read T138) "five (5) domestic bottled beers for the price of 4"
    r"\bfor the price of (?:one|two|three|four|five|1|2|3|4|5)\b|"
    # (review of #88) "free wings", "free wine tasting", "kids eat free with ..." and "... free must purchase" were
    # missed: the exclusions "wi" and "mus" (for wi-fi and music) also caught wings, wine, with and must
    r"\b(?:\d+|one|two) (?:dollars? )?off\b|" + _FREE_NOT + r"\bfree\b(?! ?(?:wi-?fi|wireless|parking|deliver|ship|"
    r"trivia|live|entry|admission|music|museum|karaoke|show|event|to\b|of (?!charge)|style|range|-?flow))|"
    r"\bcomplimentary\b|\b(?:enjoy|get|have|grab)\b.{0,40}?\bon us\b|"
    r"\b(?:beer|drink|shot|round|dessert|appetizer|app|glass)s? (?:is |are )?on us\b|"
    r"\bon the house\b|\bno (?:corkage|charge|cover)\b|\bat cost\b|\bdiscount(?:ed)? (?:price|by)\b", re.I)


def _num_alts(p: float) -> str:
    n = f"{float(p):.2f}"
    whole, cents = n[:-3], n[-2:]
    if cents == "00":
        return rf"{whole}(?:\.00?)?"
    return rf"{whole}\s?\.\s?{cents}" + (rf"|{whole}\s?\.\s?{cents[0]}" if cents[1] == "0" else "")


def bare_price_in(text: str, prices) -> bool:
    """One of `prices` (an item's stated price, > 0) stands in the text as a bare number ("margaritas 8", "wells
    6.50"), not as a clock time ("4-7", "7pm", "7:00"), a size ("16 oz") or part of a longer number. Pure."""
    t = (text or "").lower()
    for p in prices or ():
        if not isinstance(p, (int, float)) or p <= 0:
            continue
        rx = re.compile(r"(?<![\d.,:/$])(?:" + _num_alts(p) + r")(?![\d]|\s?(?:am|pm|a\.m|p\.m|:\d|oz|ounce|in\b|inch|"
                        r"\"|-?pc|piece|pcs|ct\b|lb|%|th\b|st\b|nd\b|rd\b|'s|s\b)|\s?(?:-|–|to|til|till|until)\s?\d)")
        for m in rx.finditer(t):
            before = t[max(0, m.start() - 6):m.start()]
            if re.search(r"(?:\d\s?(?:-|–|to)\s?|\bat\s|\buntil\s|\btil\s|\btill\s|\bfrom\s|#|no\.\s?)$", before):
                continue
            return True
    return False


def offer_stated(text: str | None, prices=()) -> bool:
    """A price, discount or freebie is stated in the text: OFFER_RX, or one of the offer's own item prices as a bare
    number (bare_price_in). Pure."""
    t = _fold(text)
    return bool(OFFER_RX.search(t)) or bare_price_in(t, prices)


# a day, time or condition the offer is tied to
_WDN = r"(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?\.?"
COND_RX = re.compile(
    r"\b" + _WDN + r"(?![a-z])|\bweek(?:day|end|night)s?\b|"
    r"(?<!fresh )(?<!made )(?<!baked )(?<!prepared )(?<!changes )(?<!change )(?<!rotating )(?<!brewed )"
    r"\b(?:daily|nightly|every ?day|7 days|seven days|all week)\b|"
    r"\b\d{1,2}(?::\d\d)?\s?(?:am|pm|a\.m\.?|p\.m\.?)(?![a-z])|\b(?:noon|midnight)\b|"
    r"\b\d{1,2}(?::\d\d)?\s?(?:-|–|to)\s?\d{1,2}(?::\d\d)?(?!\d)|\b(?:until|till|til|before|after|from)\s+\d{1,2}\b|"
    r"\b(?:til|till|until|to) close\b|\bhappy[- ]?hours?\b|\bsocial hour\b|\bpower hour\b|\blate[- ]night\b|"
    r"\baperitivo\b|\ball day\b|\ball night\b|\blunch (?:special|combo|deal)s?\b|"
    r"\bspecial of the day\b|\bwith (?:the )?(?:purchase|any|every|each)\b|\bwhen you (?:buy|order|purchase|spend)\b|"
    r"\bpurchase of\b|\bpromo|\bcode\b|\bcoupon\b|\bmembers?\b|\bstudents?\b|\bindustry\b|\bmilitary\b|\bveterans?\b|"
    r"\bseniors?\b|\bkids? eat\b|\bbirthday\b|\blimited time\b|\btoday only\b|\bthrough\b|\bthru\b|\bdine[- ]in only\b|"
    r"\bbar only\b|\bat the bar\b|\bfirst \d+\b|\bper (?:person|couple)\b.{0,20}\b(?:menu|course)\b|"
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}\b|\b(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])\b", re.I)


def condition_stated(text: str | None) -> bool:
    return bool(COND_RX.search(_fold(text)))


# ------------------------------------------------------------------------------------------------ rows
def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def items_of(row: dict) -> list[dict]:
    it = _jl(row.get("items"))
    return [i for i in it if isinstance(i, dict)] if isinstance(it, list) else []


def item_prices(row: dict) -> list[float]:
    return [float(i["price"]) for i in items_of(row) if isinstance(i.get("price"), (int, float)) and i["price"] > 0]


_HH_WORDS = re.compile(r"\bhappy[\s-]?h(?:ou)?rs?\b|\bhh\b|\bsocial hour\b|\bpower hour\b|\broyale hour\b", re.I)
_DISCOUNT_WORDS = re.compile(r"\b(?:off|half|free|bogo|complimentary|discount(?:ed)?|reduced|deals?|specials?)\b|\d\s?%|"
                             r"\b(?:2|two)[- ]for\b|\bbuy (?:one|1)\b", re.I)
_PRICE_NUM = re.compile(r"[$£€]\s?(\d+(?:\.\d\d)?)|\b(\d+(?:\.\d\d)?)\s?\$")
HH_PRICE_CEILING = 15.0   # a happy-hour price above this on a line that names no happy hour, discount or time is a menu price


def quote_speaks_for(row: dict, q: str) -> bool:
    """(2026-12-09, review of phase 1: Cinque Terre) Whether a priced quote can state the offer of this row. A
    happy-hour row with no structured items is a deal only by its happy-hour prices. A second quote that names no
    happy hour, no discount and no day or time, and whose every price is above HH_PRICE_CEILING ("Taittinger by the
    bottle at $72 | by the glass at $18"), is a menu line: it does not make the row priced. Lower prices on such a line
    still count ("$5 draft beers, house wines, well drinks" under a happy-hour heading), so a priced happy hour whose
    quotes were cut from its list is not held. Every other row: any quote speaks for it. Pure."""
    hh_row = (row.get("deal_type") == "happy_hour" or bool(_HH_WORDS.search(str(row.get("title") or ""))))
    if not hh_row or items_of(row):
        return True
    f = _fold(q)
    if _HH_WORDS.search(f) or _DISCOUNT_WORDS.search(f) or COND_RX.search(f):
        return True
    prices = [float(a or b) for a, b in _PRICE_NUM.findall(f)]
    return not prices or min(prices) <= HH_PRICE_CEILING


def row_offer_stated(row: dict, quotes: list[str]) -> bool:
    """Item 5's test: a price, discount or freebie in any of the row's quote lines (offer_stated, its item prices as
    bare numbers) that can speak for the row (quote_speaks_for: a happy-hour row's menu-price line does not), or in
    its structured items (a stated item price, a free item, a regular price above the price). Pure."""
    if any(offer_stated(q, item_prices(row)) and quote_speaks_for(row, q) for q in quotes if q):
        return True
    if OFFER_RX.search(_fold(row.get("title"))):
        return True         # its title's discount ("Party Hour 4-5pm: 50% off food and drinks") is a structured term too
    for i in items_of(row):
        p, rp = i.get("price"), i.get("regular_price")
        if isinstance(p, (int, float)) and (p > 0 or (p == 0 and re.search(r"\bfree\b|complimentary",
                                                                          str(i.get("name") or ""), re.I))):
            return True
        if isinstance(rp, (int, float)) and isinstance(p, (int, float)) and rp > p:
            return True
        if OFFER_RX.search(_fold(i.get("name"))):
            return True
    return False


def hh_row(row: dict) -> bool:
    return row.get("deal_type") == "happy_hour" or bool(_HH_WORDS.search(str(row.get("title") or "")))


def served_offer_stated(row: dict) -> bool:
    """(2026-12-15, the unpriced gap) The row's OWN served words (title, summary, structured items) state a price,
    discount or freebie: what a person sees. Pure."""
    if row_offer_stated(row, []):
        return True
    return bool(OFFER_RX.search(_fold(row.get("summary"))))


def unpriced(row: dict, quotes: list[str]) -> bool:
    """The hold's test (doubt reason no_stated_offer). A happy hour is unpriced when its own served words state no price,
    discount or freebie, whatever its quotes print (2026-12-15: Leku Ona's "Happy hour 4-6pm Tue-Fri, drinks" was served
    without the "$2 off draft beer" its quote prints, because a priced quote counted as priced; the owner's rule is about
    what the person is shown). Any other row keeps the old test: no offer in its quotes or its structured items. A held
    happy hour gets its prices back from its page through `jobs unpriced-fill` (the reader, quotes checked word for
    word), which lifts the hold. Pure."""
    if hh_row(row):
        return not served_offer_stated(row)
    return not row_offer_stated(row, quotes)


# ------------------------------------------------------------------------------------------------ release check
LINE_MAX = 240          # a block longer than this is one of a page kept as one long line: only the quote's
REACH = 90              # ... surroundings (this many characters each side) count as its line
HEAD_UP = 10            # (b) blocks above the quote searched for its block's heading
ITEMS_DOWN = 60         # (b) blocks below a heading searched for the row's item lines
HEAD_MAX = 200          # (b) a heading is a block at most this long


_CUT_RX = re.compile(r"(?<=[.!?|•·])\s+|\s+(?=[$£€]\s?\d)|\s+(?=\|)")


def _pieces(b: str, cap: int = LINE_MAX) -> list[str]:
    """A long block (a page kept as one line) cut at its sentence ends, bars and before prices into pieces of at most
    about `cap` characters, cut only at spaces, so the joined text is unchanged. Pure."""
    if len(b) <= 2 * cap:
        return [b]
    out, cur = [], ""
    for s in _CUT_RX.split(b):
        if not s:
            continue
        while len(s) > cap:
            k = s.rfind(" ", 0, cap)
            k = k if k > 0 else cap
            if cur:
                out.append(cur)
                cur = ""
            out.append(s[:k])
            s = s[k:].lstrip()
        if cur and len(cur) + 1 + len(s) > cap:
            out.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}" if cur else s
    if cur:
        out.append(cur)
    return out


def page_of(url: str | None, text: str | None = None, blocks: list[str] | None = None) -> dict:
    """{url, blocks, idx, bf, offs, tjoin, toffs}: a page as the release check reads it, a long block cut into pieces
    (_pieces); offs / toffs: each block's offset in the folded / tight joined text. Pure."""
    from . import page_set
    b = blocks if blocks is not None else blocks_of(text)
    b = [p for x in b for p in _pieces(x)]
    idx = page_set.page_index(b)
    offs, n = [], 0
    for x in idx["bfold"]:
        offs.append(n)
        n += len(x) + 1
    tf = [_tight(x) for x in b]
    toffs, n = [], 0
    for x in tf:
        toffs.append(n)
        n += len(x)
    return {"url": url, "blocks": b, "idx": idx, "bf": idx["bfold"], "offs": offs, "tjoin": "".join(tf),
            "toffs": toffs}


def _block_at(offs: list[int], pos: int) -> int:
    import bisect
    return max(0, bisect.bisect_right(offs, pos) - 1)


def locate(q: str, pg: dict) -> tuple[int, int, int] | None:
    """(first block, last block, offset in the first block) of the quote on the page, as page_set.quote_on finds it
    (folded; else with only punctuation and spacing differing); a quote spanning lines spans blocks. None when not
    on the page. Pure."""
    f, t = _fold(q), _tight(q)
    if len(t) < 8:
        return None
    pos = pg["idx"]["fold"].find(f)
    if pos >= 0:
        i0 = _block_at(pg["offs"], pos)
        return i0, _block_at(pg["offs"], pos + max(0, len(f) - 1)), pos - pg["offs"][i0]
    pos = pg["tjoin"].find(t)
    if pos < 0:
        return None
    i0 = _block_at(pg["toffs"], pos)
    return i0, _block_at(pg["toffs"], pos + len(t) - 1), 0


def own_lines(q: str, pg: dict) -> tuple[str, tuple[int, int]] | None:
    """The quote's own lines on the page: the blocks it spans (a long block: the quote and REACH characters each side).
    Pure."""
    loc = locate(q, pg)
    if loc is None:
        return None
    i0, i1, off = loc
    parts = []
    for i in range(i0, i1 + 1):
        b = pg["bf"][i]
        if len(b) <= LINE_MAX:
            parts.append(b)
        elif i == i0:
            parts.append(b[max(0, off - REACH):off + len(_fold(q)) + REACH])
        else:
            parts.append(b[:REACH * 2])
    return " | ".join(parts), (i0, i1)


def _days_of(row: dict) -> list[int] | None:
    ws = _jl(row.get("windows")) or []
    ds = {d for w in ws if isinstance(w, dict) for d in (w.get("days") or [])}
    if not ds:
        d = _jl(row.get("days"))
        ds = set(d) if isinstance(d, list) else set()
    return sorted(ds) if ds and len(ds) < 7 else None


def _hours_of(row: dict) -> list[str]:
    ws = _jl(row.get("windows")) or []
    hs = [h for w in ws if isinstance(w, dict) for h in (w.get("start"), w.get("end")) if h]
    if not hs:
        hs = [h for h in (row.get("start_time"), row.get("end_time")) if h]
    return list(dict.fromkeys(hs))


def terms_consistent(row: dict, text: str, today: str | None = None) -> str | None:
    """Why the row's structured terms disagree with the lines stating it, or None when they agree: every item price
    stands in the text; the row's weekdays are named there (or "daily"); when the text names some weekdays the row
    is not stored as every day; each of its hours is stated there (page_set._hour_on); its end date is not past.
    Pure."""
    from . import discover, page_set
    t = _fold(text)
    for p in item_prices(row):
        if not (re.search(r"[$£€]\s?" + _num_alts(p) + r"(?!\d)", t) or bare_price_in(t, [p])):
            return f"price {p:g} not in its lines"
    said = discover.days_from_text(t)
    daily = bool(page_set._DAILY_RX.search(t)) or (said is not None and len(said) == 7)
    rd = _days_of(row)
    if rd and not daily and not (said and set(rd) <= set(said)):
        return f"days {rd} not named in its lines"
    if not rd and said and len(said) < 7 and not daily:
        return f"its lines name days {said}; the row says every day"
    for h in _hours_of(row):
        if not page_set._hour_on(h, t):
            return f"hour {h} not stated in its lines"
    vt = row.get("valid_to")
    if vt and today and str(vt)[:10] < today:
        return f"ended {vt}"
    return None


def _things(text_parts) -> set[str]:
    from . import page_set
    return page_set._things(text_parts)


# words naming a kind of drink or dish that a menu repeats everywhere ("select", "house", "draft"): a menu line sharing
# only these with an item is not that item
_KIND_WORDS = {"select", "house", "draft", "draught", "well", "glass", "bottle", "beer", "wine", "cocktail", "domestic",
               "import", "imported", "premium", "craft", "local", "specialty", "signature", "classic", "pint", "can",
               "shot", "red", "white", "rose", "sparkling", "spirit", "liquor", "appetizer", "app", "plate", "small",
               "large", "side", "fry", "fries", "frie", "regular", "mini", "single", "double", "order", "piece", "each"}


def covered(row: dict, others: list[dict]) -> dict | None:
    """Another served row of the venue that already carries this offer: a price (or discount token) in common and
    half or more of the smaller side's words, or one's quote inside the other's. Pure."""
    from . import page_set
    mine = page_set.signature({"items": items_of(row), "title": row.get("title")})
    mt = _things([row.get("title")] + [str(i.get("name") or "") for i in items_of(row)])
    mq = [_tight(q) for q in row.get("_quotes") or [] if q and len(_tight(q)) >= 12]
    md = _days_of(row)
    for o in others:
        od = _days_of(o)
        if md and od and not set(md) & set(od):
            continue        # other weekdays: another offer ("Margarita Monday $6" is not Sunday's happy hour)
        osig = page_set.signature({"items": items_of(o), "title": o.get("title")})
        ot = _things([o.get("title")] + [str(i.get("name") or "") for i in items_of(o)])
        oq = [_tight(q) for q in o.get("_quotes") or [] if q and len(_tight(q)) >= 12]
        if any(a in b or b in a for a in mq for b in oq) and (not mine or not osig or mine & osig):
            return o
        if mine and osig and mine & osig and mt and ot and len(mt & ot) / min(len(mt), len(ot)) >= 0.5:
            return o
    return None


# ------------------------------------------------------------------------------------------------ store reads
def row_quotes(con, did: str, first: str | None = None) -> list[str]:
    """The row's stored quote lines (evidence, every page it cites), `first` (its quote on the page read) first.
    Reads only."""
    qs = [first] if first else []
    qs += [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
    return list(dict.fromkeys(q for q in qs if q))


def sibling_texts(con, venue_id: str | None, url: str, run_pages: dict | None = None) -> list[tuple[str, str]]:
    """[(url, body)] of the venue's own record's other stored pages read within siblings.HELD_FRESH_H (7 days), or
    in this run (refresh.sibling_pages, no request: plan_fetch None; a page read in this run is its raw body, a saved
    one its visible text). Reads only; [] on any failure."""
    from . import refresh, siblings
    out = []
    try:
        for c, src, text in refresh.sibling_pages(con, venue_id, url, run_pages or {}, None, siblings.since_iso()):
            if c.get("rel", "own") != "own" or siblings.canon_url(c["url"]) == siblings.canon_url(url):
                continue
            body = refresh._sib_raw(c, src, text, run_pages or {}, {})
            if body:
                out.append((c["url"], body))
    except Exception:  # noqa: BLE001 - no sibling pages: the page read alone decides
        return out
    return out


def served_others(con, venue_id: str | None, exclude: str) -> list[dict]:
    """The venue's other active rows not held by a refresh doubt (deal_refresh verdict present or none), each with
    '_quotes' and 'windows' (page_set.row_windows). Reads only."""
    from . import page_set
    if not venue_id:
        return []
    out = []
    for d in con.execute("SELECT d.* FROM deals d LEFT JOIN deal_refresh r USING(deal_id) WHERE d.venue_id=? AND "
                         "d.status='active' AND d.scope='venue' AND d.deal_id!=? AND COALESCE(r.verdict, 'present') "
                         "NOT IN ('absent', 'expiring', 'expired')", (venue_id, exclude)):
        d = dict(d)
        d["_quotes"] = row_quotes(con, d["deal_id"])
        d["windows"] = page_set.row_windows(con, d)
        out.append(d)
    return out


ITEM_REACH = 80         # (2026-11-30) an item's word this near its price counts as the item listed at that price


def item_listed(it: dict, text: str) -> bool:
    """(2026-11-30) A priced item of a row is listed at its price in a full text: its price ($N or a bare number, not a
    clock time or size: bare_price_in) with one of the item's own words (page_set._things, menu kind words aside when
    others exist) within ITEM_REACH characters. Pure."""
    p = it.get("price")
    if not isinstance(p, (int, float)) or p <= 0 or not text:
        return False
    w = _things([it.get("name")])
    w = (w - _KIND_WORDS) or w
    if not w:
        return False
    t = _fold(text)
    rx = re.compile(r"(?:[$£€]\s?)?(?<![\d.,:/])" + _num_alts(p) + r"(?![\d])")
    for m in rx.finditer(t):
        win = t[max(0, m.start() - ITEM_REACH):m.end() + ITEM_REACH]
        seg = t[max(0, m.start() - 8):m.end() + 12]
        if not (re.search(r"[$£€]\s?" + _num_alts(p), seg) or bare_price_in(seg, [p])):
            continue
        if w & _things([win]):
            return True
    return False


def times_line_held(row: dict, quotes: list[str], texts: list[tuple[str, str]]) -> dict | None:
    """(2026-11-30, the 11-30 gate read) A priced row whose only quote on the page is its times line ("monday - friday
    3pm - 7pm | 10 pm - close happy hour menu": not distinctive, so still_on skips it) is still on the page when that
    line is on one of `texts` [(url, full text)] AND every priced item of the row is listed at its price (item_listed)
    on that page or another of `texts` (a sibling page read within 7 days or in this run). Then the offer's times and
    prices are both on the venue's pages: held, not retired. A row with no priced item never (holdable). Pure."""
    priced = [i for i in items_of(row) if isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    if not priced:
        return None
    for q in quotes:
        if not q or distinctive(q) or len(_tight(q)) < 8 or not condition_stated(q):
            continue
        for url, text in texts:
            if not quote_on(q, text_index(text)):
                continue
            if all(any(item_listed(it, t2) for _u, t2 in texts) for it in priced):
                return {"url": url, "quote": q, "how": "times line on the page, its items at their prices"}
    return None


def holdable(row: dict, quotes: list[str]) -> bool:
    """(review of #88) Rule 1 holds only a row that states an offer (row_offer_stated: a price, discount or freebie in
    its quotes, title or items). A row stating none was never an offer: no release rule can serve it, the offer rule
    refuses to store it again and the derived hold would hold it, so keeping it held while its text stays on the page
    only grows the store. It retires on the second absence as before #88. On the labelled retirements of 11-29 this
    retires 72 more rows (67 right, and 5 'real' rows stored as times-only happy hours, none servable as stored).
    Pure."""
    return row_offer_stated(row, quotes)


def checkers(con, url: str, owner: str | None, blocks: list[str], run_pages: dict | None = None,
             today: str | None = None, text: str | None = None):
    """still for page_set.reconcile on one page read:
      still(row)   -> {url, quote} | None   rule 1: one of the row's stored quote lines on this page as read now, or on
                                            a stored page of its venue's own record read within 7 days or in this run
    (the release check that came with it, ATLAS_RELEASE_HELD, never on, was removed 2026-12-08: tag
    parked/release-held)
    (2026-11-30) Rule 1 reads each page in both forms (page_forms): the reader's blocks and the full cleaned text the
    decision record stores (`text`, full_text of the raw body; each sibling page's own full_text). On 11-30 the check
    read the blocks only, and 161 rows retired while the quote of at least 6 was in the text stored from that same
    read: watch.normalise had dropped a bare price in its own tag ("krombacher pints | 6", "lobster madness monday |
    55"), a repeated line ("white sauce (garlic lemon butter)") or a whole <nav> / app-offer section.
    still.searched(row) -> [(url, 'sibling', full text)]: the sibling texts rule 1 searched for the row's venue, for
    the retirement's record (refresh.keep_pages). Reads only."""
    here = page_of(url, blocks=blocks)
    here_forms = page_forms(url, None, text) + [(url, here["idx"])]
    sib_cache: dict[str, list[dict]] = {}

    def _sibs(vid):
        k = vid or ""
        if k not in sib_cache:
            out = []
            for u, body in sibling_texts(con, vid or owner, url, run_pages):
                out.append({"url": u, "pg": page_of(u, body), "text": full_text(body)})
            sib_cache[k] = out
        return sib_cache[k]

    def sibs(vid):
        return [s["pg"] for s in _sibs(vid)]

    def still(r: dict):
        qs = row_quotes(con, r["deal_id"], r.get("r_quote"))
        if not holdable(r, qs):
            return None
        got = still_on(qs, here_forms)
        if got:
            return got
        forms = []
        for s in _sibs(r.get("venue_id")):
            forms += [(s["url"], s["pg"]["idx"])] + page_forms(s["url"], None, s["text"])
        got = still_on(qs, forms)
        if got or not text:
            return got
        return times_line_held(r, qs, [(url, text)] + [(s["url"], s["text"]) for s in _sibs(r.get("venue_id"))
                                                         if s["text"]])

    def searched(r: dict) -> list[tuple[str, str, str]]:
        try:
            return [(s["url"], "sibling", s["text"]) for s in _sibs(r.get("venue_id")) if s["text"]]
        except Exception:  # noqa: BLE001 - a record, never a condition
            return []

    still.searched = searched
    return still


# ------------------------------------------------------------------------------------------------ item 4: the offer rule
WRITE_KEYS_DEFAULT = "pageset,rolling,refresh,watch"
# (2026-12-07, sd-quality) the screen (jobs onboard / rescreen) and cell-sweep keys: the row-level test (row_refusal).
# Their model quote is often only the header line ("happy hour 3-6pm") while the prices sit in the items below it, so
# the quote-line test alone would refuse priced rows; the row's own items count here (row_offer_stated).
ROW_KEYS_DEFAULT = "screen,cell"


def rule_keys() -> tuple[str, ...]:
    """The ingest keys (job sources) the offer rule applies to: ATLAS_OFFER_RULE_KEYS, a comma list of prefixes."""
    return tuple(x.strip() for x in os.environ.get("ATLAS_OFFER_RULE_KEYS", WRITE_KEYS_DEFAULT).split(",") if x.strip())


def rule_applies(key: str | None) -> bool:
    return offer_rule_on() and bool(key) and any(str(key) == k or str(key).startswith(k + ":") for k in rule_keys())


def row_rule_keys() -> tuple[str, ...]:
    """The ingest keys the row-level offer rule applies to: ATLAS_OFFER_ROW_KEYS, a comma list of prefixes ("" or
    "0": none)."""
    v = os.environ.get("ATLAS_OFFER_ROW_KEYS", ROW_KEYS_DEFAULT).strip()
    return () if v in ("", "0") else tuple(x.strip() for x in v.split(",") if x.strip())


def row_rule_applies(key: str | None) -> bool:
    """(2026-12-07) The row-level offer rule (row_refusal) applies to this ingest key: ATLAS_OFFER_RULE on, the key one
    of row_rule_keys and not already under the quote-line rule (rule_applies)."""
    if not offer_rule_on() or not key or rule_applies(key):
        return False
    return any(str(key) == k or str(key).startswith(k + ":") for k in row_rule_keys())


def row_refusal(con, d: dict, ev: list[dict], did: str | None) -> str | None:
    """(2026-12-07, sd-quality) The offer rule for the screen and cell keys: why this row is not written, or None.
    Refused only when no price, discount or freebie is stated in its quote lines (raw '_quotes' and its evidence
    quotes), its title or its structured items: row_offer_stated, the test `jobs hold-unpriced` holds a stored row on,
    so the write point and the hold cannot disagree (a times-only happy hour, "taco tuesday tacos & beer specials").
    When refused and the stored row it would rewrite states no offer either, that row is marked for the derived hold
    (mark_unpriced), as write_refusal does. Writes only that mark; the caller commits."""
    raw_q = d.get("_quotes") or []
    raw_q = [raw_q] if isinstance(raw_q, str) else raw_q
    quotes = [str(q) for q in raw_q if q] + [str(e.get("quote")) for e in ev or [] if e.get("quote")]
    if row_offer_stated(d, quotes):
        return None
    from . import unpriced_fill
    if unpriced_fill.fill_new(con, d, ev):
        return None     # (2026-12-07, unpriced-fix) its page's happy-hour block states the prices: filled, not refused
    if did and con is not None:
        try:
            cur = con.execute("SELECT * FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone()
            if cur is not None:
                qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
                if not row_offer_stated(dict(cur), qs):
                    mark_unpriced(con, did, "write point (row rule): neither the stored row nor the new reading "
                                            "states an offer")
        except Exception:  # noqa: BLE001 - a mark, never a condition of the refusal
            pass
    return "no price, discount or freebie in its quote lines, title or items"


def near_lines(quotes: list[str], pg: dict | None) -> list[str]:
    """The page lines beside the quotes: for each quote found on the page (page_of), its own line (a long block: within
    REACH characters) and the line just before and just after it when short. Pure."""
    out: list[str] = []
    if pg is None:
        return out
    for q in quotes:
        loc = locate(q, pg) if q else None
        if loc is None:
            continue
        i0, i1, _ = loc
        for j in (i0 - 1, i1 + 1):
            if 0 <= j < len(pg["bf"]) and len(pg["bf"][j]) <= LINE_MAX:
                out.append(pg["bf"][j])
        ol = own_lines(q, pg)
        if ol:
            out.append(ol[0])
    return list(dict.fromkeys(out))


def quote_lines_offer(quotes: list[str], prices, near: list[str] | tuple = ()) -> bool:
    """Item 4's test for an offer about to be written: its own quote lines state a price, discount or freebie
    (offer_stated, its item prices as bare numbers). The lines beside its quotes (near_lines: a menu printing the
    price on the line below or above the name the quote copied, "1 cheese pizza slice, 3 garlic rolls & fountain
    drink - lunch" / "$11.88") count only for the offer's OWN item prices (a times-only happy hour beside some other
    priced line is still times-only). Pure."""
    if any(offer_stated(q, prices) for q in quotes if q):
        return True
    prices = [p for p in prices or () if isinstance(p, (int, float)) and p > 0]
    if not prices:
        return False
    for p in near or ():
        f = _fold(p)
        if any(re.search(r"[$£€]\s?" + _num_alts(x) + r"(?!\d)", f) for x in prices) or bare_price_in(f, prices):
            return True
    return False


def write_refusal(con, d: dict, ev: list[dict], did: str | None) -> str | None:
    """The offer rule at the write point (discover.ingest, a venue row of a key rule_applies names): why this row is
    not written, or None. Its quote lines are the offer's own (raw '_quotes', the page-set offer's lines) and its
    evidence quotes; the lines beside them (raw '_near', or worked out from the page text read in this run). When the
    row is refused and the stored row it would rewrite states no offer either, that row is put in the derived hold
    (mark_unpriced). Writes only that mark; the caller commits."""
    quotes = [str(q) for q in (d.get("_quotes") or []) if q] + [str(e.get("quote")) for e in ev or [] if e.get("quote")]
    prices = [float(i["price"]) for i in d.get("items") or [] if isinstance(i, dict) and
              isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    near = list(d.get("_near") or [])
    if not near and d.get("_tier_texts"):
        for t in list(d["_tier_texts"].values())[:2]:
            try:
                near += near_lines(quotes, page_of(None, t))
            except Exception:  # noqa: BLE001 - no lines beside: the quotes alone decide
                pass
    if quote_lines_offer(quotes, prices, near):
        return None
    from . import unpriced_fill
    if unpriced_fill.fill_new(con, d, ev):
        return None     # (2026-12-07, unpriced-fix) its page's happy-hour block states the prices: filled, not refused
    if did and con is not None:
        try:
            cur = con.execute("SELECT * FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone()
            if cur is not None:
                qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
                if not row_offer_stated(dict(cur), qs):
                    mark_unpriced(con, did, "write point: neither the stored row nor the new reading states an offer")
        except Exception:  # noqa: BLE001 - a mark, never a condition of the refusal
            pass
    return "no price, discount or freebie in its own quote lines"


def mark_unpriced(con, did: str, why: str, at: str | None = None) -> None:
    """Put a row in the derived hold no_stated_offer (hold hold_unpriced:<id> (holds.py)). Writes; the caller commits.
    (2026-12-07, review of sd-quality) An existing mark keeps its date: a re-mark dated after an owner restore would put
    the hold back over the owner's word (doubt._restored_after)."""
    at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    from . import holds
    holds.put(con, UNPRICED_KEY, did, json.dumps({"at": at, "why": why[:200]}), ignore=True)     # (plan PR 21)


# ------------------------------------------------------------------------------------------------ part c: the model
# ------------------------------------------------------------------------------------------------ the jobs
UNRETIRE_SOURCE = "unretire-still-on-page"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _alts(url: str) -> list[str]:
    """The same page under the other scheme, with / without "www." and the trailing slash (a row citing http:// whose
    page is stored as https://, labelled T037). Pure."""
    m = re.match(r"(https?)://(www\.)?(.*)$", url)
    alts = [url]
    if m:
        for sch in ("https", "http"):
            for w in ("www.", ""):
                alts.append(f"{sch}://{w}{m.group(3)}")
    return list(dict.fromkeys(a2 for a in alts for a2 in (a, a.rstrip("/"), a.rstrip("/") + "/")))


def current_page(con, url: str) -> tuple[list[str], str, str | None]:
    """(blocks, full text, where) of the page as stored now: its current body (page_set.current_raw, the version
    page_watch has), else its newest stored visible text (page_set.stored_text: the snapshot a decision kept, or the
    saved site page). ([], "", None) when nothing is stored. Reads only."""
    from . import page_set
    raw = page_set.current_raw(con, url)
    if raw:
        return page_set.page_blocks(raw), full_text(raw), "page_raw (current version)"
    best = (None, None, "")
    for u in _alts(url):
        text, where = page_set.stored_text(con, u)
        if text and str(where or "").split(" ", 1)[-1] > best[2]:
            best = (text, where, str(where or "").split(" ", 1)[-1])
    return (blocks_of(best[0]), full_text(best[0]), best[1]) if best[0] else ([], "", None)


def current_blocks(con, url: str) -> tuple[list[str], str | None]:
    """current_page without the full text: (blocks, where). Reads only."""
    b, _t, where = current_page(con, url)
    return b, where


def text_read_since(con, url: str, since: str) -> tuple[str, str, str] | None:
    """(2026-11-30) (full text, where, read at) of the newest text of the page READ at or after `since`, or None:
      page_raw        a stored body, read at read_at
      page_snapshot   a stored visible text; read at the newest of its own `at` and every decision_page that rests on
                      it for this URL. A snapshot is content-addressed (stored once, `at` = when first stored), so a
                      page read on 11-30 with the same text as on 11-24 keeps `at` 11-24; the 11-30 decision that
                      rested on it (decision_page.at) is what dates the read
      site_page       a saved identity page, read at read_at
    Reads only."""
    import zlib
    from . import site_pages
    us = _alts(url)
    q = ",".join("?" * len(us))
    best: tuple[str, str, str] | None = None

    def take(body, where, at):
        nonlocal best
        if not body or not at or str(at) < since or (best is not None and str(at) <= best[2]):
            return
        t = full_text(body)
        if t.strip():
            best = (t, where, str(at))
    for u, raw, at in con.execute(f"SELECT url, raw, read_at FROM page_raw WHERE url IN ({q})", us):
        try:
            take(zlib.decompress(raw).decode("utf-8", "ignore") if raw else None, f"page_raw {at}", at)
        except zlib.error:
            continue
    for h, text, at, dat in con.execute(
            f"SELECT s.hash, s.text, s.at, (SELECT MAX(p.at) FROM decision_page p WHERE p.hash=s.hash AND p.url IN ({q})) "
            f"FROM page_snapshot s WHERE s.url IN ({q}) OR s.hash IN (SELECT hash FROM decision_page WHERE url IN ({q}))",
            us + us + us):
        read = max(str(at or ""), str(dat or ""))
        if read < since or (best is not None and read <= best[2]):
            continue
        t = text
        if isinstance(t, (bytes, bytearray)):
            try:
                t = zlib.decompress(t).decode("utf-8", "ignore")
            except zlib.error:
                t = bytes(t).decode("utf-8", "ignore")
        take(t, f"page_snapshot {h[:12]} read {read}", read)
    for text, at in con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({q}) AND read_at >= ?", us + [since]):
        try:
            take(site_pages._unpack(text) if text is not None else None, f"site_page {at}", at)
        except Exception:  # noqa: BLE001 - an unreadable saved page is no text
            continue
    return best


def sibling_texts_since(con, venue_id: str | None, url: str, since: str) -> list[tuple[str, str, str]]:
    """[(url, full text, read at)] of the venue's own record's other pages (siblings.candidates, rel 'own') with a text
    read at or after `since` (text_read_since). Reads only; [] on any failure."""
    from . import siblings
    out = []
    try:
        for c in siblings.candidates(con, venue_id, url):
            if c.get("rel", "own") != "own" or siblings.canon_url(c["url"]) == siblings.canon_url(url):
                continue
            got = text_read_since(con, c["url"], since)
            if got:
                out.append((c["url"], got[0], got[2]))
    except Exception:  # noqa: BLE001 - no sibling pages: the cited page alone decides
        return out
    return out


def unretire(con, since: str, *, apply: bool = False, limit: int | None = None, now: str | None = None,
             report=None, text_since: str | None = None) -> dict:
    """`jobs unretire-still-on-page --since <ISO> [--text-since <ISO>] (--dry-run | --apply)` (store-only: no model,
    no fetch). Rule 1 after the fact: every row the page-set second-absence path retired since `since`
    (refresh_retirement rule 'pageset', reason 'pageset:absent', not restored, the deal still expired) whose stored
    quote lines are on its page as stored now (current_page: blocks and full text) or on a stored page of its venue's
    own record read within 7 days goes from retired to held (deal status active, deal_refresh verdict 'absent', how
    STILL_ON_PAGE: not served, doubt.py open_miss), with a deal_change `restored` record and the retirement marked
    restored. Nothing is served by this job. A row with any owner decision (deal_override) is never touched.
    (2026-11-30) text_since: only texts READ at or after it count (text_read_since: the newest such text of the cited
    page, and of each own-record sibling page), so an old snapshot of a page restructured since never restores a row;
    a row whose cited page has no text read since then is counted `no_fresh_text` and left retired. Each page's text is
    searched in its full form (full_text). Returns counts and the moves. Writes with --apply (commits)."""
    from . import writer
    now = now or _now()
    owner_rows = {r[0] for r in con.execute("SELECT DISTINCT deal_id FROM deal_override")}
    rows = [dict(r) for r in con.execute(
        "SELECT t.deal_id, t.retired_at, t.url, d.venue_id, d.title, d.items, (SELECT v FROM meta WHERE k='rej:' || "
        "t.deal_id) AS rej, (SELECT COUNT(*) FROM deal_change c WHERE c.old_deal_id=t.deal_id AND c.at > t.retired_at AND "
        "c.status != 'expired') AS later FROM refresh_retirement t JOIN deals d "
        "USING(deal_id) WHERE t.rule='pageset' AND t.reason LIKE 'pageset:absent%' AND t.retired_at >= ? AND "
        "t.restored_at IS NULL AND d.status='expired' AND d.scope='venue' ORDER BY t.retired_at, t.deal_id", (since,))]
    seen: set[str] = set()
    out = {"since": since, "text_since": text_since, "candidates": 0, "owner_decision": 0, "moved": 0, "on_cited": 0,
           "on_sibling": 0, "gone": 0, "no_page": 0, "no_fresh_text": 0, "other_reason": 0, "changed_since": 0,
           "no_offer": 0, "apply": apply, "moves": []}
    pages: dict[str, tuple] = {}
    sibs: dict[tuple, list] = {}
    for r in rows:
        did = r["deal_id"]
        if did in seen:
            continue
        seen.add(did)
        out["candidates"] += 1
        if did in owner_rows:
            out["owner_decision"] += 1
            continue
        if r["rej"] is not None and not str(r["rej"]).startswith("refresh_absent:"):
            # (review of #88) its retirement mark is another path's (a duplicate, a past date, a parser rebuild, an
            # out-of-scope venue, a coupon): not this rule's to undo
            out["other_reason"] += 1
            continue
        if r["later"]:
            out["changed_since"] += 1   # (review of #88) something wrote the row after this retirement: left alone
            continue
        url = r["url"]
        if url not in pages:
            if text_since:
                got_t = text_read_since(con, url, text_since)
                pages[url] = (page_forms(url, None, got_t[0]) if got_t else [], got_t[1] if got_t else None,
                              got_t[0] if got_t else "")
            else:
                b, t, where = current_page(con, url)
                pages[url] = (page_forms(url, b, t), where, t)
        forms, where, ctext = pages[url]
        eq = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url IN (?,?,?)",
                         (did, url, url.rstrip("/"), url.rstrip("/") + "/")).fetchone()
        qs = row_quotes(con, did, eq[0] if eq else None)
        if not holdable(r, qs):
            out["no_offer"] += 1        # (review of #88) never an offer: stays retired (holdable)
            continue
        got = still_on(qs, forms) if forms else None
        kind = "on_cited" if got else None
        if not got:
            k = (r["venue_id"], url)
            if k not in sibs:
                if text_since:
                    sibs[k] = [(u, ti, at, t) for u, t, at in sibling_texts_since(con, r["venue_id"], url, text_since)
                               for ti in [text_index(t)] if ti]
                else:
                    sibs[k] = [(u, i, None, ft) for u, t in sibling_texts(con, r["venue_id"], url)
                               for ft in [full_text(t)] for _u, i in page_forms(u, blocks_of(t), ft)]
            got = still_on(qs, [(u, i) for u, i, _at, _t in sibs[k]])
            kind = "on_sibling" if got else None
            if not got:
                # (2026-11-30) a priced row whose times line is on the page and its items at their prices
                texts = ([(url, ctext)] if ctext else []) + list({u: (u, t) for u, _i, _at, t in sibs[k] if t}.values())
                got = times_line_held(r, qs, texts)
                kind = ("on_cited" if got["url"] == url else "on_sibling") if got else None
            if got and got["url"] != url:
                where = next((f"sibling read {at}" if at else "sibling (7 days)") for u, _i, at, _t in sibs[k]
                             if u == got["url"])
        if not got:
            out["gone" if forms else ("no_fresh_text" if text_since else "no_page")] += 1
            continue
        out[kind] += 1
        out["moved"] += 1
        mv = {"deal_id": did, "retired_at": r["retired_at"], "url": url, "title": r["title"], "where": kind,
              "found_on": got["url"], "quote": got["quote"][:160], "text_from": where,
              "how": got.get("how") or "quote on the page"}
        out["moves"].append(mv)
        if report:
            report.write(json.dumps(mv, default=str) + "\n")
        if apply:
            why = f"retired on two page-set absences, but its quote is still on {got['url']}: held, not served"
            writer.set_status(con, did, "active", source=UNRETIRE_SOURCE, reason=why, url=url)
            st = con.execute("SELECT status FROM deals WHERE deal_id=?", (did,)).fetchone()
            if not st or st[0] != "active":
                out["moved"] -= 1
                mv["refused"] = "the writer kept it expired (out of scope)"
                continue
            con.execute("DELETE FROM meta WHERE k=? AND v LIKE 'refresh_absent:%'", (f"rej:{did}",))
            con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, url, now))
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, checked_at=?, misses=MAX(COALESCE(misses,0),1),"
                        " first_miss_at=COALESCE(first_miss_at, ?), reason=? WHERE deal_id=?",
                        ("held:still_on_page", now, now, f"{UNRETIRE_SOURCE}: {why}"[:400], did))
            con.execute("UPDATE refresh_retirement SET restored_at=?, restored_by=? WHERE deal_id=? AND retired_at=?",
                        (now, f"{UNRETIRE_SOURCE}: held:still_on_page ({kind})", did, r["retired_at"]))
        if limit and out["moved"] >= limit:
            break
    if apply:
        con.commit()
    return out


def served_ids(con, ids: list[str], now: str | None = None) -> list[str]:
    """The ids search's read path serves (search._read_graph: no tier yet, or a tier other than unserved and not an
    OSM lead; tiers.load applies the holds and owner decisions). Reads only."""
    from . import tiers
    out = []
    for i in range(0, len(ids), 2000):
        chunk = ids[i:i + 2000]
        t = tiers.load(con, chunk, now)
        out += [d for d in chunk if d not in t or (t[d].get("tier") != "unserved" and t[d].get("src") != "osm")]
    return out


def hold_unpriced(con, *, apply: bool = False, now: str | None = None, sample: int = 40,
                  log: str | None = None) -> dict:
    """`jobs hold-unpriced (--dry-run | --apply)` (store-only): every SERVED venue row (tiers.load: a tier other than
    unserved, owner decisions and holds applied) with no price, discount or freebie in any of its quote lines or
    structured items (row_offer_stated) is marked for the derived hold no_stated_offer (doubt.py): not served from
    then on, until a read gives it a priced quote or item. Returns counts (by deal_type) and a sample. Writes the marks
    with --apply (commits).
    (2026-12-07, sd-quality) Idempotent, so the morning job runs it daily: a row that already carries a mark is never
    marked again (a re-mark would date the hold after an owner restore and undo it; doubt._restored_after); `log`
    (JSONL, one line per mark made) is what `undo_unpriced` takes back."""
    now = now or _now()
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue'")]
    served = served_ids(con, ids, now)
    from . import holds
    marked = set(holds.every(con, UNPRICED_KEY))
    out = {"served": len(served), "held": 0, "held_quote_gap": 0, "already_marked": 0, "filled": 0,
           "filled_quote_gap": 0, "by_type": {}, "sample": [], "apply": apply}
    lines = []
    from . import offer_terms, rolling, unpriced_fill
    pages = offer_terms._Pages(con) if unpriced_fill.on() else None
    owner = rolling.overridden(con, served) if pages is not None else set()   # (review) an owner decision: no fill
    for did in served:
        r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        if r is None:
            continue
        r = dict(r)
        qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
        if not unpriced(r, qs):
            continue
        gap = row_offer_stated(r, qs)   # (2026-12-15) its quote prints a price the row does not show
        if did in marked:
            out["already_marked"] += 1      # served all the same: an owner restore after the mark (it wins)
            continue
        g = unpriced_fill.fill_stored(con, did, pages) if pages is not None and did not in owner else None
        if g:
            # (2026-12-07, unpriced-fix) its stored page's happy-hour block states the prices: filled, not held
            out["filled"] += 1
            out["filled_quote_gap"] += int(gap)
            if len(out["sample"]) < sample:
                out["sample"].append({"deal_id": did, "title": r.get("title"), "filled": [
                    f"{i['name']} {'' if i['price'] is None else '$%g' % i['price']}".strip() for i in g["items"]][:6]})
            if apply:
                lines.append(unpriced_fill.write_fill(con, did, g, source="hold-unpriced:fill"))
            continue
        out["held"] += 1
        out["held_quote_gap"] += int(gap)
        k = r.get("deal_type") or "?"
        out["by_type"][k] = out["by_type"].get(k, 0) + 1
        if len(out["sample"]) < sample:
            out["sample"].append({"deal_id": did, "title": r.get("title"), "quote": (qs[0] if qs else "")[:120]})
        if apply:
            mark_unpriced(con, did, "jobs hold-unpriced: the happy hour shows no price, discount or freebie; its quote "
                          "does (filled from the page by unpriced-fill)" if gap else
                          "jobs hold-unpriced: no price, discount or freebie in its quotes or items", now)
            lines.append({"deal_id": did, "at": now, "found_by": r.get("found_by"), "title": r.get("title")})
    if apply:
        con.commit()
        if log and lines:
            os.makedirs(os.path.dirname(os.path.abspath(log)), exist_ok=True)
            with open(log, "a") as f:
                for x in lines:
                    f.write(json.dumps(x, default=str) + "\n")
        out["log"] = log
    return out


def undo_unpriced(con, log: str) -> dict:
    """(2026-12-07) Take back the marks a `hold-unpriced --apply --log` run made: each logged mark is deleted when it is
    still the one that run wrote (same `at`); a later mark is left. Commits."""
    n = kept = 0
    try:
        with open(log) as f:
            lines = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return {"error": f"no such log: {log}", "undone": 0, "left": 0, "log": log}
    from . import unpriced_fill
    for x in lines:
        if x.get("kind") == "apply":        # (2026-12-07, unpriced-fix) a fill made instead of a hold
            if unpriced_fill.undo_entry(con, x):
                # the hold it was made instead of, so the kept answer does not fill it again the next morning
                mark_unpriced(con, x["deal_id"], "undo of a hold-unpriced fill", x.get("at"))
                n += 1
            else:
                kept += 1
            continue
        from . import holds
        r = holds.get(con, UNPRICED_KEY, x["deal_id"])
        try:
            at = (json.loads(r) or {}).get("at") if r else None
        except (TypeError, ValueError):
            at = None
        if r is not None and at == x.get("at"):
            holds.drop(con, UNPRICED_KEY, x["deal_id"])
            n += 1
        else:
            kept += 1
    con.commit()
    return {"undone": n, "left": kept, "log": log}
