"""Fill a happy hour's prices from its own page before holding it as unpriced (2026-12-07, unpriced-fix;
docs/DECISIONS.md "Read a happy hour's prices off its page before an unpriced hold (unpriced-fix)").

Why: `jobs hold-unpriced` (and the write point's row rule, still_on_page.row_refusal / write_refusal) hold a row with
no price, discount or freebie in its quotes or items (doubt reason no_stated_offer). On 2026-12-07 it held 920 rows;
recall3 (docs/RECALL-2026-12-07.md, board #406/#407) found 176 of them cite a page that prints a price within 300
characters after "happy hour", and one real truth loss: Fonda (Park Slope)'s three happy-hour rows were stored with
`items=[]` although its /menus/ page prints the happy hour's menu ("botanas all botanas 12 ... drinks beer · 7 wine ·
8 ..."). The owner's rule: a times-only happy hour is not a deal; a priced one is. A row whose extraction dropped the
prices the page states should get them back, not be held.

What this module does (pure helpers first; the job writes):
  candidates   the row's pages worth reading (stage 1, no model): its cited pages, the pages of its decisions and up
               to SITE_PAGES pages of its site whose URL names the happy hour, where a price or discount stands
               within NEAR_AFTER characters after "happy hour" (recall3's probe) or the happy-hour block (block_of)
               prints a priced entry (entries_of)
  read_page    the page-set reader (page_set.read: the prompt, schema and word-for-word quote check of the page-set
               re-extraction, one `claude -p` call per part, never the metered API) over a candidate page's STORED
               text (no fetch)
  offer_fill   the fill from the reader's offers: the happy-hour offers for this venue with a stated price or
               discount whose window starts (and, both stated, ends) when the row's does and covers its days (a
               happy hour split into drinks and food is merged back); every item price printed on the page; the
               row's days and hours stated in the offer's quotes or its own (still_on_page.terms_consistent)
  plan / apply / undo   `jobs unpriced-fill` (dry run by default; --apply --log F [--plan REPORT]; --undo --log F):
               every row now under the hold (hold hold_unpriced:<id> (holds.py), still stating no offer) whose page's reader
               states its priced happy hour gets its items and price and the mark is lifted; the rest stay held. A
               page the reader gives no answer for decides nothing; a usage-limit answer stops the job with nothing
               applied. --apply keeps each answer (meta READ_KEY, with the text's hash) so a page is read once per
               text. The morning sequence runs it after hold-unpriced (UNPRICED_FILL=0 skips it)
  the write point (still_on_page.row_refusal / write_refusal) and `jobs hold-unpriced` fill from a kept answer for
               the page's same text before refusing or holding (store-only; ATLAS_UNPRICED_FILL, default on)
  block_of / entries_of   the deterministic reading of a happy-hour block ("$5 drafts", "beer · 7", "all botanas 12",
               "half off apps", "$4-$8"): stage 1's test only. (A fill from it, ATLAS_UNPRICED_FILL_DET, was removed
               on 2026-12-08, tag parked/unpriced-fill-det: on the 2026-12-07 holds the reader accepted 22 of the 71
               rows it would fill.)"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re

SOURCE = "unpriced-fill"
STATUS = "repaired"
NEAR_BEFORE = 200     # a happy-hour heading this close before the quote opens the row's block
BLOCK_MAX = 1800      # a block runs at most this far (Fonda's happy-hour menu: ~1,500 characters with descriptions)
FIRST_NEAR = 700      # the first priced entry stands at most this far after the anchor's end
MAX_PRICE = 30.0      # a happy-hour price above this is a regular menu's (or a bottle's) price
MAX_ITEMS = 16
CAND_HEADS = 8        # candidates: the first this many happy-hour headings of a page are looked under too
SITE_PAGES = 4        # sibling pages of the venue's site whose URL names the happy hour, read at most


def on() -> bool:
    """ATLAS_UNPRICED_FILL (default on): the write point and `jobs hold-unpriced` fill from the reader's kept answers."""
    return _switch("ATLAS_UNPRICED_FILL")


def _fold(s: str | None) -> str:
    from . import verify
    return re.sub(r"\s+", " ", verify._fold(s or "")).strip()


def page_text(text: str | None) -> str:
    """A stored page as one folded string with " | " between its blocks (still_on_page.blocks_of: the reader's
    blocks, HTML or plain text), so an item's name never runs on into the next line. Pure."""
    from . import still_on_page as sop
    try:
        b = sop.blocks_of(text)
    except Exception:  # noqa: BLE001 - a page the block reader cannot cut: its text as one line
        b = [text or ""]
    return _fold(" | ".join(b))


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


# ------------------------------------------------------------------------------------------------ the block
HH_RX = re.compile(r"\bhappy[- ]?hours?\b|\bsocial hour\b|\bhappy hr\b")
_WD = r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
STOP_RX = re.compile(
    r"\b(?:brunch|lunch|dinner|desserts?|kids|children'?s|vegetarian|vegan|gluten[- ]free|entr[eé]es|catering|"
    r"private (?:events?|dining|parties|party)|gift cards?|reservations?|book (?:a|your) table|upcoming events|"
    r"weekly events|events calendar|trivia|live music|karaoke|bingo|tickets?|copyright|privacy policy|"
    r"follow us|subscribe|newsletter|sign up|join our (?:mailing|email)|contact us|careers|order online|"
    r"wine list|bottle list|by the bottle|all you can eat|bottomless|prix fixe|"
    rf"(?:taco|wine|whiskey|whisky|margarita|burger|wing|pizza|ladies|industry|steak|oyster|crab|lobster|pasta|"
    rf"sushi|tequila|martini|mimosa|beer|date|family|prime rib|fish|chicken|rib|trivia|tap|tiki|tuesday|bourbon)"
    rf"(?: \w+)? {_WD}\b|{_WD} (?:special|deal|night|feature)s?\b|"
    r"(?:mon|tue|wed|thu|fri|sat|sun)\w* \d{1,2}(?:st|nd|rd|th)?\b(?! ?(?:am|pm|:|-|–))|"
    r"(?:january|february|march|april|june|july|august|september|october|november|december) \d{1,2}\b)"
    r"|©")


def _anchors(ft: str, quotes: list[str], hh_page: bool) -> list[tuple[int, int]]:
    """(start, end) of each place a block of this row starts on the folded page text: each quote found on it (its
    start moved back to a happy-hour heading at most NEAR_BEFORE before it, or inside it), and on a page whose URL
    names the happy hour its first "happy hour". Pure."""
    from . import price_terms
    out = []
    for q in quotes:
        sp = price_terms._span(ft, q) if q else None
        if not sp:
            continue
        s, e = sp
        heads = [m for m in HH_RX.finditer(ft, max(0, s - NEAR_BEFORE), e)]
        if heads:
            s = min(s, heads[0].start())
        elif not HH_RX.search(_fold(q)):
            continue           # a quote with no happy hour on or just above it is not this module's block
        out.append((s, e))
    if hh_page and not out:
        m = HH_RX.search(ft)
        if m:
            out.append((m.start(), m.end()))
    return list(dict.fromkeys(out))


def block_of(ft: str, anchor: tuple[int, int]) -> str:
    """The happy-hour block from the anchor's start: to the first STOP heading after the anchor's end, or BLOCK_MAX
    characters. Pure."""
    s, e = anchor
    end = min(len(ft), s + BLOCK_MAX)
    m = STOP_RX.search(ft, e, end)
    end = m.start() if m else end
    d = _DAY_CLAUSE.search(ft, e, end)      # "tuesday: $1 off tequila": another day's offer, not this block's
    return ft[s:d.start() if d else end]


# ------------------------------------------------------------------------------------------------ the entries
_N = r"(\d{1,3}(?:\.\d{1,2})?)"
_DELIM = r"[$|•·,;!?()\[\]{}*~<>]|\.(?!\d)|\s[-–—]\s|:\s|\bor\b|\band\b"
_FILLER = re.compile(r"^(?:(?:happy ?hours?|hh|menu|specials?|featuring|features|enjoy|including|includes|with|and|or|"
                     r"our|all day|all night|daily|drinks?|food|bites|eats|the|a|select|cheers|sip on|sip|try|get|"
                     r"for|from|just|only|now|plus|also|are|is|at|on|off|each|all|any)\b[\s:,-]*)+")
_SIZE_AFTER = re.compile(r"^\s?(?:am|pm|a\.m|p\.m|:\d|oz|ounce|ml|l\b|liter|lb|pc|pcs|piece|ct\b|%|th\b|st\b|nd\b|rd\b|"
                         r"inch|in\b|\"|'s|people|guests|minutes|min\b|hours?\b|hrs?\b|years?|seats?|-\s?\d|"
                         r"/\s?(?:hr|hour|person|pp|head)|per (?:hour|person|head|guest)|pp\b|cover|tickets?|admission|"
                         r"entry|pass\b|deposit|minimum|min\b|\+|or more|and up|in (?:rewards|credit|points|bonus)|gift|"
                         r"credit|reward|bonus|value|worth)", re.I)
_TIME_BEFORE = re.compile(r"(?:\d\s?(?:-|–|to)\s?|\b(?:at|until|til|till|from|before|after|by|#|no\.)\s|\d:)$")
_BAD_WORD = re.compile(r"\b(?:pass|ticket|tickets|cover|admission|band|jam|dj|show|concert|entry|pool|darts|billiards|"
                       r"parking|tour|class|lesson|party|parties|event|events|gift|card|cards|membership|member|"
                       r"rental|room|deposit|minimum|tax|tip|gratuity|fee|delivery|catering|reservation|book|"
                       r"regular|reg|value|save|saving|savings|worth)\b")
_BAD_NAME = re.compile(rf"^(?:{_WD}|mon|tue|wed|thu|fri|sat|sun|weekdays?|weekends?|daily|every ?day|every|nightly|"
                       r"pm|am|close|open|noon|midnight|location|address|phone|call|tel|suite|ste|street|st|ave|blvd|"
                       r"min|order|orders|purchase|ages?|over|under|up to|off|each|per person|pp|only|happy|hour|"
                       r"specials?|deals?|drinks?|food|menu|bites|starters|appetizers? menu|small plates menu)$")
_DAY_CLAUSE = re.compile(rf"\b(?:{_WD}|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)\s?[:\-–|]?\s?(?:all (?:day|night)\s?)?"
                         r"(?:[$]\s?\d|\d{1,2}\s?%|half|1/2|bogo|\d[- ]for[- ]|2-4-1)")
_NC = r"[^$|•·,;!?()\[\]{}*~<>\d]"       # a character of an item's name


_PROSE = re.compile(rf"\s(?:our|we|we're|you|your|join|come|served|serving|available|every|daily|nightly|until|till|"
                    rf"til|from|for|during|when|while|is|are|will|plus|also|only|per|this|these|that|includes?|"
                    rf"including|make|book|call|order|reserve|enjoy|happy|hour|hours|all day|all night|weekdays?|"
                    rf"weekends?|{_WD}|am|pm|located|location|open|closed|kitchen|menu|specials?|reservations?)\s")


def _name(raw: str, first: bool) -> str | None:
    """The item's words: for a name before its price (first), the words after the last delimiter; for a name after
    it, the words up to the first. None when they are no item (a weekday, a time, a pass or a cover). Pure."""
    parts = re.split(_DELIM, raw or "")
    n = (parts[-1] if first else parts[0]) if parts else ""
    if not first:       # a name after its price ends where prose starts ("$7 margaritas our kitchen serves ...")
        n = _PROSE.split(" " + n.strip() + " ", 1)[0]
        n = " ".join(n.split()[:5])
    n = _FILLER.sub("", n.strip()).strip(" -–—&+/:'")
    n = re.sub(r"\s+", " ", n)
    if len(n) > 40:
        n = n[-40:].split(" ", 1)[-1] if first else n[:40].rsplit(" ", 1)[0]
    words = re.findall(r"[a-z]{3,}", n)
    if not words or len(n) < 3 or _BAD_NAME.match(n) or _BAD_WORD.search(n) or \
            re.search(rf"\b(?:am|pm)\b|\b{_WD}\b|\b(?:mon|tue|wed|thu|fri|sat|sun)\b", n):
        return None
    return n


def _ok_amount(t: str, s: int, e: int, v: float) -> bool:
    """An amount at t[s:e] is a price: not after "save", "over", "up to" ..., not before a size, "/hour", "cover",
    "+", "in rewards" ... Pure."""
    from . import price_terms
    if v <= 0 or v > 500:
        return False
    if price_terms._PRICE_NOT_BEFORE.search(t[max(0, s - 24):s]):
        return False
    return not _SIZE_AFTER.match(t[e:e + 24])


def _price_first(t: str) -> bool:
    """Does the block print a price before its item ("$5 drafts, $7 wine") rather than after it ("drafts $5 |
    wine $7", "beer · 7")? Votes over its prices: a delimiter just after a price, or a name and a separator just
    before it, votes for after; a delimiter just before a price, or a name and then a delimiter (no price between)
    just after it, votes for before. Pure."""
    pf = nf = 0
    ms = list(re.finditer(r"[$]\s?\d{1,3}(?:\.\d{1,2})?(?!\d)|·\s?\d{1,3}(?:\.\d{1,2})?(?!\d)", t))
    for i, m in enumerate(ms):
        if m.group(0).startswith("·"):
            nf += 1
            continue
        before, after = t[max(0, m.start() - 4):m.start()], t[m.end():m.end() + 60]
        nxt = ms[i + 1].start() - m.end() if i + 1 < len(ms) else 60
        if re.match(r"\s?(?:[|•,;/]|\.(?!\d)|$)", after):
            nf += 1
        elif re.search(r"[a-z)]\s?(?:[:\-–…]|\.{2,})\s?$", before):
            nf += 1
        elif re.search(r"(?:[|•,;(]|\.|^)\s?$", before) or re.match(r"\s?[-–:]\s?[a-z]", after):
            pf += 1
        elif re.match(rf"\s?[a-z]{_NC}{{2,60}}?(?:[|•,;!]|\.(?!\d))", after[:max(0, nxt)] + "|"):
            pf += 1
    return pf > nf


def entries_of(block: str) -> list[dict]:
    """[{name, price, how, at}] for each priced entry in a block, in page order. how: price | range | off | pct |
    half (a discount: price None, the name says it). Pure."""
    t = block
    out: list[dict] = []
    taken: list[tuple[int, int]] = []

    def free(s, e):
        return not any(a < e and s < b for a, b in taken)

    def add(nm, price, how, s, e, disc=None, extra=None):
        if not nm:
            return
        taken.append((s, e))
        x = {"name": nm if disc is None else f"{nm} ({disc})", "price": price, "how": how, "at": s}
        x.update(extra or {})
        out.append(x)

    disc_rx = rf"(?:(half|1/2)[- ]?(?:off|price|priced)|[$]\s?{_N}\s?off|(\d{{1,2}})\s?%\s?off)"
    # discounts: "half off apps", "1/2 price wine", "$2 off tequila", "25% off draft beer"; then "apps half off"
    for m in re.finditer(rf"(?<![a-z0-9]){disc_rx}\s+(?:(?:all|any|select|our|on)\s+)*([a-z]{_NC}{{2,60}})", t):
        if not free(m.start(), m.end()):
            continue
        if m.group(2) and not _ok_amount(t, m.start(), m.start(), float(m.group(2))):
            continue
        disc = "half off" if m.group(1) else (f"${float(m.group(2)):g} off" if m.group(2) else f"{m.group(3)}% off")
        add(_name(m.group(4), first=False), None, "half" if m.group(1) else ("off" if m.group(2) else "pct"),
            m.start(), m.end(), disc)
    for m in re.finditer(rf"([a-z]{_NC}{{2,60}}?)\s?[:\-–]?\s?{disc_rx}", t):
        s0 = m.end(1)
        if not free(s0, m.end()):
            continue
        disc = "half off" if m.group(2) else (f"${float(m.group(3)):g} off" if m.group(3) else f"{m.group(4)}% off")
        add(_name(m.group(1), first=True), None, "half" if m.group(2) else ("off" if m.group(3) else "pct"),
            s0, m.end(), disc)
    # ranges: "drinks and small bites from $4-$8"
    for m in re.finditer(rf"([a-z]{_NC}{{1,60}}?)\s?[$]\s?{_N}\s?(?:-|–|to)\s?[$]?\s?{_N}(?![\d:]|\s?(?:am|pm))", t):
        lo, hi = float(m.group(2)), float(m.group(3))
        if free(m.start(2), m.end()) and lo < hi <= lo * 4 and _ok_amount(t, m.start(2) - 1, m.end(), lo):
            nm = _name(re.sub(r"\s(?:from|for|are|at|starting at)\s*$", "", m.group(1)), first=True)
            add(nm, lo, "range", m.start(2), m.end(), extra={"price_max": hi})
    # the block's style: a price before its item ("$5 drafts $7 wine") or after it ("drafts $5 wine $7", "beer · 7")
    if _price_first(t):
        for m in re.finditer(rf"[$]\s?{_N}(?![\d])\s?[-–:]?\s?([a-z]{_NC}{{1,60}})", t):
            v = float(m.group(1))
            if free(m.start(), m.end(1)) and not re.match(r"\s?(?:off|-\s?[$]?\d|–\s?[$]?\d)", t[m.end(1):m.end(1) + 5]) \
                    and _ok_amount(t, m.start(), m.end(1), v):
                add(_name(m.group(2), first=False), v, "price", m.start(), m.end())
    else:
        for m in re.finditer(rf"([a-z]{_NC}{{1,60}}?)\s?[:\-–·.…]*\s?(?:[$]\s?{_N}|·\s?{_N})(?![\d])", t):
            v = float(m.group(2) or m.group(3))
            s0 = (m.start(2) if m.group(2) else m.start(3)) - 1
            if free(s0, m.end()) and _ok_amount(t, s0, m.end(), v) and \
                    not re.match(r"\s?(?:off|-\s?[$]?\d|–)", t[m.end():m.end() + 5]):
                add(_name(m.group(1), first=True), v, "price", s0, m.end())
    # "all botanas 12" (a bare price after an "all ..." group, as menus without a $ print it)
    for m in re.finditer(rf"\b(?:all|any)\s+([a-z][a-z &'-]{{2,30}}?)\s+{_N}(?![\d.:])", t):
        v = float(m.group(2))
        if free(m.start(), m.end()) and not _SIZE_AFTER.match(t[m.end():]) and \
                not _TIME_BEFORE.search(t[max(0, m.start(2) - 6):m.start(2)]) and 2 <= v <= MAX_PRICE:
            nm = _name(m.group(1), first=False)
            add(f"all {nm}" if nm else None, v, "price", m.start(), m.end())
    out.sort(key=lambda x: x["at"])
    seen, res = set(), []
    for x in out:
        k = (x["name"], x["price"])
        if k not in seen:
            seen.add(k)
            res.append(x)
    return res


# ------------------------------------------------------------------------------------------------ one row
def is_hh_row(row: dict, quotes: list[str]) -> bool:
    return row.get("deal_type") == "happy_hour" or bool(HH_RX.search(_fold(row.get("title")))) or \
        any(HH_RX.search(_fold(q)) for q in quotes or [])


def _hh_url(u: str | None) -> bool:
    return bool(re.search(r"happy[-_ ]?hour|happyhour|/hh\b", str(u or ""), re.I))


_NEAR_PRICE = re.compile(r"[$]\s?\d|\b\d{1,2}\s?%\s?off|\bhalf[- ](?:off|price)|\b1/2 (?:off|price)|\b\d+ off\b|\bbogo\b|"
                         r"\b2 for 1\b|·\s?\d")
NEAR_AFTER = 300


def candidates(row: dict, quotes: list[str], pages: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """[(url, text)] of the row's pages worth a reader's look: a price or discount within NEAR_AFTER characters after
    a "happy hour" (recall3's probe), or a happy-hour block (block_of) printing a priced entry (entries_of) within
    FIRST_NEAR of its anchor. No gate on the entries themselves (the reader decides
    which belong to the happy hour). Pure."""
    from . import still_on_page as sop
    if not is_hh_row(row, quotes) or not sop.unpriced(row, quotes):   # (2026-12-15) by its served words
        return []
    out = []
    for url, text in pages:
        if not text:
            continue
        ft = page_text(text)
        if any(_NEAR_PRICE.search(ft, m.end(), m.end() + NEAR_AFTER) for m in HH_RX.finditer(ft)):
            out.append((url, text))     # (recall3's probe, board #407) a price or discount just after "happy hour"
            continue
        ancs = _anchors(ft, quotes, _hh_url(url))
        ancs += [(m.start(), m.end()) for m in list(HH_RX.finditer(ft))[:CAND_HEADS]]   # the page's other happy-hour
        for anc in ancs:                                                                # headings: a menu section
            ents = entries_of(block_of(ft, anc))
            if ents and ents[0]["at"] <= (anc[1] - anc[0]) + FIRST_NEAR:
                out.append((url, text))
                break
    return out


# ------------------------------------------------------------------------------------------------ the reader (model)
def _hm(v) -> int | None:
    from . import rank
    try:
        return rank._hm(v) if v else None
    except Exception:  # noqa: BLE001
        return None


def _days(v) -> set[int]:
    d = _jl(v)
    return set(d) if isinstance(d, list) and d else set(range(7))


_PLACE_WORDS = {"street", "avenue", "road", "boulevard", "drive", "lane", "place", "plaza", "court", "suite", "floor",
                "north", "south", "east", "west", "downtown", "uptown", "midtown", "center", "centre", "location",
                "locations", "only", "restaurant", "kitchen", "tavern", "grill", "cafe", "the"}


def _where_ok(o: dict, venue: dict | None) -> bool:
    """The offer is this venue's: no locations named, or one of them named in the venue's name or address."""
    locs = [_fold(x) for x in o.get("locations") or [] if x]
    if not locs:
        return True
    here = _fold(f"{(venue or {}).get('name') or ''} {(venue or {}).get('addr') or ''}")

    def words(t):
        return set(re.findall(r"[a-z]{4,}|\d+", t)) - _PLACE_WORDS

    return any(w and w in here for w in locs) or any(words(w) & words(here) for w in locs)


_GATES_OK = {"bar_only", "dine_in"}     # (read A) readers took these as the venue's own setting, not a missing term
_COND_STOP = re.compile(r"\bonline\b|\bresidents?\b|\bmembers?\b|\bstudents?\b|\bmilitary\b|\bcode\b|\bphoto id\b|"
                        r"\bcoupon\b|\bapp\b|\bdelivery\b|\bpickup\b|\btake-?out\b|\bparticipating\b|\bwith (?:any|the) purchase\b|"
                        r"\bminimum\b")


def _window_fits(w: dict, st, en, rd: set, row_days) -> bool:
    """An offer window is the row's: the same start, the same end (a row "to close" with no end is not a 4-7pm
    window), and days covering the row's (a window with no days only for a row with none). Pure."""
    we = _hm(w.get("end"))
    if _hm(w.get("start")) != st or (we is None) != (en is None) or (we is not None and we % 1440 != en % 1440):
        return False
    if not w.get("days"):
        return not (_jl(row_days) or [])
    return rd <= set(w["days"])


_PX_AFTER = re.compile(r"^[^$|•·\d]{0,40}?(?:[$]\s?|·\s?)(\d{1,3}(?:\.\d{1,2})?)(?!\d)")
_PX_BEFORE = re.compile(r"[$]\s?(\d{1,3}(?:\.\d{1,2})?)\s?[-–:]?\s?$")


def _beside(name: str, page: str) -> tuple[set, set]:
    """({prices printed just after the item's name}, {prices printed just before it}) over every place its folded name
    (any parenthesis dropped) stands on the page. Pure."""
    n = re.sub(r"\s+", " ", _fold(re.sub(r"\(.*?\)", " ", name or ""))).strip()
    after, before = set(), set()
    if len(n) < 4:
        return after, before
    for m in re.finditer(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", page):
        rest = re.sub(r"^\s*\(.*?\)", "", page[m.end():m.end() + 120])
        x = _PX_AFTER.match(rest)
        if x:
            after.add(round(float(x.group(1)), 2))
        y = _PX_BEFORE.search(page[max(0, m.start() - 14):m.start()])
        if y:
            before.add(round(float(y.group(1)), 2))
    return after, before


def prices_bound(items: list[dict], page: str) -> bool:
    """The page prints the items' prices beside them in ONE reading of its layout: every item whose name stands
    beside a price has its own price just after its name (a menu "pickle back $8 wine $10"), or every one has it
    just before ("$5 drafts $7 wine"). False when neither reading gives every such item its price (the reader
    swapped two prices: read A, Radiator Whiskey). Items whose name is not found beside a price are not counted.
    Pure."""
    rows = [(round(float(i["price"]), 2), _beside(i["name"], page)) for i in items
            if isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    for k in (0, 1):
        det = [(p, sides[k]) for p, sides in rows if sides[k]]
        if all(p in got for p, got in det):
            return True
    return False


def _price_on(p: float, t: str) -> bool:
    from . import still_on_page as sop
    return bool(re.search(r"[$£€]\s?(?:" + sop._num_alts(p) + r")(?!\d)", t)) or sop.bare_price_in(t, [p])


def offer_fill(row: dict, quotes: list[str], offers: list[dict], venue: dict | None, url: str,
               page: str | None = None) -> dict | None:
    """The fill for a held happy-hour row from the reader's offers of its page (page_set.read: quotes checked word
    for word on the page, times-only happy hours and regular menus dropped): the happy-hour offers for this venue
    with a stated price or discount that have a window starting (and, both stated, ending) when the row's does and
    covering the row's days (a happy hour the reader split in two, drinks and food, is merged back). Their items (a
    discount stated only in an offer's label: the label as the item), the first price as the row's. Gates: every
    item price printed on the page (`page`, folded; else the offer's quotes), and the row's days and hours stated in
    the offer's quotes or the row's own (still_on_page.terms_consistent). None when no offer fits. Pure."""
    from . import still_on_page as sop
    st, rd, en = _hm(row.get("start_time")), _days(row.get("days")), _hm(row.get("end_time"))
    items, labels, blocks, seen = [], [], [], set()
    for o in offers or []:
        if o.get("kind") != "happy_hour" and o.get("deal_type") != "happy_hour":
            continue
        if not _where_ok(o, venue):
            continue
        if _COND_STOP.search(_fold(o.get("conditions"))) or set(o.get("gates") or []) - _GATES_OK:
            continue                    # (read A) a condition the row would not carry (online hours, residents)
        ws = o.get("windows") or [{"days": None, "start": None, "end": None}]
        if not any(_window_fits(w, st, en, rd, row.get("days")) for w in ws):
            continue                    # no window of the offer is the row's: same start, same end, its days
        its = [{"name": str(i.get("name") or "").strip()[:80], "price": i.get("price"),
                "regular_price": i.get("regular_price")} for i in o.get("items") or [] if str(i.get("name") or "").strip()]
        priced = [i for i in its if isinstance(i["price"], (int, float)) and i["price"] > 0]
        if not priced and not sop.OFFER_RX.search(_fold(o.get("label"))):
            continue
        if not priced:
            its = [{"name": str(o.get("label"))[:80], "price": None, "regular_price": None}]
        qlines = " | ".join([_fold(q) for q in (o.get("quotes") or []) + list(quotes or []) if q])
        where = page or qlines
        if any(isinstance(i["price"], (int, float)) and i["price"] > 0 and not _price_on(float(i["price"]), where)
               for i in its):
            continue                    # a price the page does not print
        if page and not prices_bound(its, page):
            continue                    # (read A) an item the page prints beside another price (two prices swapped)
        if sop.terms_consistent(dict(row, items=[], price=None), qlines):
            continue                    # the row's own days / hours are not this offer's lines
        for i in its:
            k = (i["name"].lower(), i["price"])
            if k not in seen:
                seen.add(k)
                items.append(i)
        labels.append(str(o.get("label") or "")[:80])
        blocks.append(" | ".join(o.get("quotes") or []))
    items = items[:MAX_ITEMS]
    if not items:
        return None
    first = next((i["price"] for i in items if isinstance(i["price"], (int, float)) and i["price"] > 0), None)
    if not sop.row_offer_stated(dict(row, items=items, price=first), []):
        return None
    return {"items": items, "price": first, "url": url, "label": "; ".join(labels),
            "block": " || ".join(blocks)[:600],
            "why": f"the page's reader states the happy hour's prices ({'; '.join(labels)[:80]})"}


def read_page(venue: dict, url: str, text: str, today=None) -> tuple[list[dict] | None, dict]:
    """The page-set reader (page_set.read, one `claude -p` call per part) over a stored page's text: (offers, meta);
    (None, meta) when it gave no answer (meta['error']; a usage limit there stops the job)."""
    from datetime import datetime, timezone
    from . import page_set, still_on_page as sop
    blocks = sop.blocks_of(text)
    cs, meta = page_set.read(venue or {}, url, blocks, today or datetime.now(timezone.utc))
    return (cs or {}).get("offers") if cs is not None else None, meta


def _usage_limit(meta: dict) -> bool:
    from .. import llm
    e = str((meta or {}).get("error") or "")
    try:
        return bool(llm.USAGE_RX.search(e))
    except Exception:  # noqa: BLE001
        return "limit" in e.lower()


# ------------------------------------------------------------------------------------------------ pages (reads)
def stored_pages(con, did: str, urls: list[str], cache=None) -> list[tuple[str, str]]:
    """[(url, text)] the row's pages, newest stored text each: its cited URLs, then pages of its decisions
    (decision_page), then up to SITE_PAGES pages of the same site whose URL names the happy hour. `cache`: an
    offer_terms._Pages (the job's), else page_store.stored_text per URL (page_set.stored_text, or the page store's
    newer text). Reads only."""
    from . import page_store, verify
    get = (lambda u: cache.get(u)[0]) if cache is not None else (lambda u: page_store.stored_text(con, u)[0])
    seen, out = set(), []

    def take(u):
        if u and u not in seen:
            seen.add(u)
            try:
                t = get(u)
            except Exception:  # noqa: BLE001 - an unreadable page is no page
                t = None
            if t:
                out.append((u, t))

    for u in urls:
        take(u)
    try:
        for (u,) in con.execute("SELECT DISTINCT url FROM decision_page WHERE deal_id=?", (did,)):
            take(u)
    except Exception:  # noqa: BLE001 - a store without decision_page
        pass
    hosts = {verify.host_of(u) for u in urls if u}
    n = 0
    for h in hosts:
        if not h:
            continue
        bare = h[4:] if h.startswith("www.") else h
        try:
            rows = con.execute("SELECT url FROM site_page WHERE site IN (?,?) AND (url LIKE '%happy%' OR url LIKE '%/hh%')",
                               (bare, h)).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
        for (u,) in rows:
            if n >= SITE_PAGES:
                break
            if u not in seen and _hh_url(u):
                take(u)
                n += 1
    return out


READ_KEY = "unpriced_fill:read:"    # meta: the reader's answer for a page's text {sha, at, offers} (written by --apply)


def text_sha(text: str | None) -> str:
    import hashlib
    return hashlib.sha1((text or "").encode("utf-8", "ignore")).hexdigest()[:16]


def cached_offers(con, url: str, text: str | None) -> list[dict] | None:
    """The reader's offers kept for this page (meta READ_KEY) when they were read from this same text; else None.
    Reads only."""
    if con is None or not url or not text:
        return None
    try:
        r = con.execute("SELECT v FROM meta WHERE k=?", (READ_KEY + url,)).fetchone()
        v = json.loads(r[0]) if r else None
    except Exception:  # noqa: BLE001 - no cache: nothing to reuse
        return None
    if not isinstance(v, dict) or v.get("sha") != text_sha(text) or not isinstance(v.get("offers"), list):
        return None
    return v["offers"]


def keep_offers(con, url: str, text: str, offers: list[dict], at: str | None = None) -> None:
    """Keep the reader's answer for this page's text (meta READ_KEY). Writes; the caller commits."""
    from . import store
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (READ_KEY + url, json.dumps(
        {"sha": text_sha(text), "at": at or store.now_iso(), "offers": offers}, default=str)))


def _fill_from(con, row: dict, quotes: list[str], pages: list[tuple[str, str]], venue: dict | None) -> dict | None:
    """The store-only fill: the reader's kept answer for each of the row's pages whose text is unchanged since it was
    read (cached_offers -> offer_fill). Reads only."""
    from . import still_on_page as sop
    if not is_hh_row(row, quotes) or not sop.unpriced(row, quotes):   # (2026-12-15) by its served words
        return None
    for u, t in pages:
        offers = cached_offers(con, u, t)
        if offers:
            g = offer_fill(row, quotes, offers, venue, u, page_text(t))
            if g:
                return g
    return None


def fill_stored(con, did: str, cache=None) -> dict | None:
    """The store-only fill (_fill_from) for one stored row, on its stored pages. Reads only."""
    r = con.execute("SELECT d.*, v.name AS v_name, v.addr AS v_addr FROM deals d LEFT JOIN venues v "
                    "ON v.venue_id=d.venue_id WHERE d.deal_id=?", (did,)).fetchone()
    if r is None:
        return None
    r = dict(r)
    ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=?", (did,)).fetchall()
    qs = [q for _u, q in ev if q]
    urls = list(dict.fromkeys(u for u, _q in ev if u))
    return _fill_from(con, r, qs, stored_pages(con, did, urls, cache), {"name": r.get("v_name"), "addr": r.get("v_addr")})


def fill_new(con, d: dict, ev: list[dict]) -> dict | None:
    """The write point's step: the store-only fill (_fill_from) for a new reading about to be refused as unpriced,
    on the pages this run read (d['_tier_texts']) and the stored text of its cited pages. Mutates d (items, price)
    when filled and returns the fill; else None. Never raises."""
    if not on():
        return None
    try:
        if not is_hh_row(d, [str(e.get("quote")) for e in ev or [] if e.get("quote")] + [str(q) for q in (
                [d.get("_quotes")] if isinstance(d.get("_quotes"), str) else d.get("_quotes") or []) if q]):
            return None
        urls_all = [u for u in list((d.get("_tier_texts") or {})) + [e.get("url") for e in ev or []] if u]
        if con is None or not any(con.execute("SELECT 1 FROM meta WHERE k=?", (READ_KEY + u,)).fetchone()
                                  for u in dict.fromkeys(urls_all)):
            return None             # (review) no kept answer for any of its pages: nothing to fill from, no page loaded
        raw_q = d.get("_quotes") or []
        raw_q = [raw_q] if isinstance(raw_q, str) else raw_q
        quotes = [str(q) for q in raw_q if q] + [str(e.get("quote")) for e in ev or [] if e.get("quote")]
        pages = [(u, t) for u, t in (d.get("_tier_texts") or {}).items() if t]
        have = {u for u, _t in pages}
        urls = [e.get("url") for e in ev or [] if e.get("url") and e.get("url") not in have]
        if con is not None and urls:
            pages += stored_pages(con, "", urls)
        venue = None
        if con is not None and d.get("venue_id"):
            v = con.execute("SELECT name, addr FROM venues WHERE venue_id=?", (d["venue_id"],)).fetchone()
            venue = {"name": v[0], "addr": v[1]} if v else None
        g = _fill_from(con, d, quotes, pages, venue or {"name": d.get("venue_name"), "addr": d.get("address")})
    except Exception:  # noqa: BLE001 - a fill that fails leaves the refusal as it was
        return None
    if not g:
        return None
    d["items"] = g["items"]
    d["price"] = g["price"]
    d["_unpriced_fill"] = g["why"]
    return g


# ------------------------------------------------------------------------------------------------ the store-only job
def current_holds(con) -> list[str]:
    """Rows under the derived hold no_stated_offer now: marked, active, and still stating no offer. Reads only."""
    from . import doubt, still_on_page as sop
    from . import holds
    ids = list(holds.every(con, sop.UNPRICED_KEY))
    act = {d for (d,) in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue'")}
    ids = [d for d in ids if d in act]
    env = os.environ.get("ATLAS_HOLD_UNPRICED")
    os.environ["ATLAS_HOLD_UNPRICED"] = "1"
    try:
        held = doubt.unpriced_holds(con, ids)
    finally:
        if env is None:
            os.environ.pop("ATLAS_HOLD_UNPRICED", None)
        else:
            os.environ["ATLAS_HOLD_UNPRICED"] = env
    return [d for d in ids if d in held]


def plan(con, ids: list[str] | None = None, *, model: bool = True, workers: int = 4, log_reads: str | None = None) -> dict:
    """Every current hold (or `ids`) whose pages state its prices: {rows: [{deal_id, title, before, fill}], kept,
    counts}. Stage 1 (no model): the row's pages whose happy-hour block prints a priced entry (candidates). Stage 2
    (model, `claude -p`, only with model=True): the page-set reader over each candidate page once (page_set.read),
    and offer_fill picks the row's priced happy hour. A page the reader gave no answer for decides nothing (its
    rows stay held); a usage-limit answer stops every read after it (`stopped`); a page whose text the reader read
    before (meta READ_KEY, same text) is not read again. model=False: store-only, the kept answers only
    (_fill_from). Owner-decided rows are skipped. Reads only (and the reader's calls)."""
    from concurrent.futures import ThreadPoolExecutor
    from . import offer_terms, rolling
    ids = current_holds(con) if ids is None else ids
    owner = rolling.overridden(con, list(ids))
    cache = offer_terms._Pages(con)
    rows, kept, skipped = [], [], 0
    cand: dict[str, dict] = {}
    for did in ids:
        if did in owner:
            skipped += 1
            continue
        r = con.execute("SELECT d.*, v.name AS v_name, v.addr AS v_addr FROM deals d LEFT JOIN venues v "
                        "ON v.venue_id=d.venue_id WHERE d.deal_id=?", (did,)).fetchone()
        if r is None:
            continue
        r = dict(r)
        ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=?", (did,)).fetchall()
        qs = [q for _u, q in ev if q]
        pages = stored_pages(con, did, list(dict.fromkeys(u for u, _q in ev if u)), cache)
        before = {"items": r["items"], "price": r["price"]}
        if not model:           # store-only: the reader's kept answers
            g = _fill_from(con, r, qs, pages, {"name": r.get("v_name"), "addr": r.get("v_addr")})
            (rows.append({"deal_id": did, "title": r["title"], "before": before, "fill": g}) if g else kept.append(did))
            continue
        cp = candidates(r, qs, pages)
        if not cp:
            kept.append(did)
            continue
        cand[did] = {"row": r, "quotes": qs, "pages": cp, "before": before,
                     "venue": {"name": r.get("v_name"), "addr": r.get("v_addr")}}
    out = {"holds": len(ids), "owner_decided": skipped, "candidates": len(cand), "reads": 0, "read_failed": 0,
           "stopped": None, "cost_usd": 0.0}
    if model and cand:
        need: dict[str, tuple[dict, str]] = {}
        answers: dict[str, list[dict] | None] = {}
        for c in cand.values():
            for u, t in c["pages"]:
                if u in answers or u in need:
                    continue
                kept_ans = cached_offers(con, u, t)
                if kept_ans is not None:
                    answers[u] = kept_ans       # read before from this same text: not read again
                    out["reused"] = out.get("reused", 0) + 1
                else:
                    need[u] = (c["venue"], t)
        new_answers: dict[str, dict] = {}
        stop = {"why": None}

        def one(u):
            if stop["why"]:
                return u, None, {"error": "stopped"}
            v, t = need[u]
            offers, meta = read_page(v, u, t)
            if offers is None and _usage_limit(meta):
                stop["why"] = meta.get("error")
            return u, offers, meta

        with ThreadPoolExecutor(max(1, workers)) as ex:
            for u, offers, meta in ex.map(one, list(need)):
                answers[u] = offers
                if offers is not None:
                    new_answers[u] = {"sha": text_sha(need[u][1]), "offers": offers}
                out["reads"] += 1
                out["cost_usd"] = round(out["cost_usd"] + float(meta.get("cost_usd") or 0), 4)
                if offers is None:
                    out["read_failed"] += 1
                if log_reads:
                    with open(log_reads, "a") as f:
                        f.write(json.dumps({"url": u, "offers": offers, "meta": meta}, default=str) + "\n")
        try:
            from .. import llm
            stop["why"] = stop["why"] or llm.usage_limited()
        except Exception:  # noqa: BLE001
            pass
        out["stopped"] = stop["why"]
        for did, c in cand.items():
            g = None
            for u, _t in c["pages"]:
                if answers.get(u):
                    g = offer_fill(c["row"], c["quotes"], answers[u], c["venue"], u, page_text(_t))
                    if g:
                        break
            if g:
                rows.append({"deal_id": did, "title": c["row"]["title"], "before": c["before"], "fill": g})
            else:
                kept.append(did)
        out["answers"] = new_answers
    out.update({"fill": len(rows), "keep": len(kept), "rows": rows, "kept": kept})
    return out


def write_fill(con, did: str, g: dict, source: str = SOURCE) -> dict:
    """Write one fill: the row's items and price, its conditions again, a deal_change `repaired` (source), and lift
    its hold mark. Returns the log entry (before / after / the mark) undo_entry takes back. Caller commits."""
    from . import conditions, still_on_page as sop, store, writer
    r = con.execute("SELECT items, price FROM deals WHERE deal_id=?", (did,)).fetchone()
    before = {"items": r["items"], "price": r["price"]}
    t0 = writer.terms_of(con, did)
    con.execute("UPDATE deals SET items=?, price=? WHERE deal_id=?", (json.dumps(g["items"]), g["price"], did))
    conditions.write_conditions(con, did)
    from . import holds
    mk = holds.get(con, sop.UNPRICED_KEY, did)
    mk = (mk,) if mk is not None else None          # (the shape the meta row read had: the log keeps mk[0])
    holds.drop(con, sop.UNPRICED_KEY, did)
    writer.log_change(con, did, STATUS, source, t0, writer.terms_of(con, did), g.get("url"),
                      reason=f"{g['why']}: {g.get('block', '')[:300]}")
    return {"kind": "apply", "at": store.now_iso(), "deal_id": did, "before": before,
            "after": {"items": json.dumps(g["items"]), "price": g["price"]}, "mark": mk[0] if mk else None,
            "url": g.get("url"), "block": str(g.get("block") or "")[:600], "source": source}


def undo_entry(con, e: dict) -> bool:
    """Take back one write_fill entry when the row is still as it left it (items, price): items, price, conditions
    and the hold mark put back. False (nothing done) when the row moved since. Caller commits."""
    from . import conditions, still_on_page as sop, writer
    did = e["deal_id"]
    r = con.execute("SELECT items, price FROM deals WHERE deal_id=?", (did,)).fetchone()
    if r is None or {"items": r["items"], "price": r["price"]} != e["after"]:
        return False
    t0 = writer.terms_of(con, did)
    con.execute("UPDATE deals SET items=?, price=? WHERE deal_id=?", (e["before"]["items"], e["before"]["price"], did))
    conditions.write_conditions(con, did)
    if e.get("mark"):
        from . import holds
        holds.put(con, sop.UNPRICED_KEY, did, e["mark"], ignore=True)
    writer.log_change(con, did, STATUS, f"{e.get('source') or SOURCE} --undo", t0, writer.terms_of(con, did), None,
                      reason=f"undo of {e.get('source') or SOURCE} {str(e.get('at', ''))[:19]}")
    return True


def apply(con, p: dict, log: str) -> dict:
    """Write each planned fill (write_fill), one JSON line per row to `log` (a new file). A row whose items or price
    moved since the plan is left alone. Caller holds the locks; commits."""
    from collections import Counter
    from . import store
    from . import rolling
    done = Counter()
    f = open(log, "x")              # (review) the log first: nothing is written that no log could undo
    owner = rolling.overridden(con, [o["deal_id"] for o in p["rows"]])
    kept_answers = []
    for u, a in (p.get("answers") or {}).items():
        # the reader's answers, so the write point and hold-unpriced reuse them while the page's text stays the same
        if isinstance(a, dict) and isinstance(a.get("offers"), list):
            prev = con.execute("SELECT v FROM meta WHERE k=?", (READ_KEY + u,)).fetchone()
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (READ_KEY + u, json.dumps(
                {"sha": a.get("sha"), "at": store.now_iso(), "offers": a["offers"]}, default=str)))
            kept_answers.append({"url": u, "sha": a.get("sha"), "prev": prev[0] if prev else None})
            done["answers_kept"] += 1
    with f:
        if kept_answers:
            f.write(json.dumps({"kind": "answers", "at": store.now_iso(), "kept": kept_answers}, default=str) + "\n")
        for o in p["rows"]:
            did = o["deal_id"]
            if did in owner:
                done["owner_decided"] += 1      # an owner decision since the plan wins
                continue
            r = con.execute("SELECT items, price FROM deals WHERE deal_id=?", (did,)).fetchone()
            if r is None or {"items": r["items"], "price": r["price"]} != o["before"]:
                done["changed_since"] += 1
                continue
            f.write(json.dumps(write_fill(con, did, o["fill"]), default=str) + "\n")
            done["filled"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` still as --apply left it (undo_entry); a row changed since is left alone and
    counted. Commits."""
    from collections import Counter
    from . import store
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") == "answers":      # the kept reader answers this run wrote: the earlier one (or none) back
            for x in e.get("kept") or []:
                k = READ_KEY + x["url"]
                r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
                try:
                    same = r is not None and (json.loads(r[0]) or {}).get("sha") == x.get("sha")
                except (TypeError, ValueError):
                    same = False
                if same:
                    if x.get("prev"):
                        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, x["prev"]))
                    else:
                        con.execute("DELETE FROM meta WHERE k=?", (k,))
                    done["answers_undone"] += 1
            continue
        if e.get("kind") != "apply":
            continue
        done["undone" if undo_entry(con, e) else "changed_since"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("unpriced-fill", help="(2026-12-07, atlas/unpriced_fill.py) rows under the unpriced hold whose "
                                             "stored pages state the happy hour's prices get them and are released "
                                             "(page-set reader over stored text, no fetch); dry run unless --apply "
                                             "(log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--report", default=None, help="write the plan (every fill, the kept ids) to this JSON file")
    x.add_argument("--plan", default=None, help="--apply: apply this saved --report instead of reading again "
                                                "(each row checked unchanged and still held)")
    x.add_argument("--no-model", action="store_true", help="no reader call: the reader's kept answers only")
    x.add_argument("--workers", type=int, default=3, help="reader calls at a time (default 3)")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from datetime import datetime, timezone
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"unpriced-fill-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode}

    def summary(p):
        return {k: v for k, v in p.items() if k not in ("rows", "kept", "answers")} | {"answers": len(p.get("answers") or {})}

    def report(p):
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))

    if mode == "dry-run":
        p = plan(con, model=not a.no_model, workers=a.workers)
        report(p)
        res.update(summary(p))
        res["sample"] = [{"deal_id": o["deal_id"], "title": (o["title"] or "")[:70],
                          "items": [f"{i['name']} {'' if i['price'] is None else '$%g' % i['price']}".strip()
                                    for i in o["fill"]["items"]][:6]} for o in p["rows"][:15]]
        print(json.dumps(res, indent=1, default=str))
        return 2 if p.get("stopped") else 0
    p = None
    if mode == "apply":
        if a.plan:
            p = json.load(open(a.plan))
        else:
            p = plan(con, model=not a.no_model, workers=a.workers)      # the reader's calls, outside the locks
            report(p)
        if p.get("stopped"):
            print(json.dumps({"error": f"the reader stopped ({p['stopped']}): nothing applied", **summary(p)}, default=str))
            return 1
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                held = set(current_holds(con))          # still held now (a read since may have priced or retired it)
                p = dict(p, rows=[o for o in p["rows"] if o["deal_id"] in held])
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"holds": p.get("holds"), "planned": len(p["rows"]), "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
