"""Evidence units: a stored page cut into offer blocks, each with the context an offer needs to be read right
(2026-12-08; docs/DECISIONS.md "Evidence units, page-type routing and the extraction ledger"; docs/GRAPH-ARCHITECTURE.md
section 6, PRs 31-32). Switch ATLAS_EVIDENCE_UNITS, default OFF.

Why: the 12-07 recall audit classed 25 of 81 misses as "site read, deal not extracted" (class d). The readers see a
page as one flat stream (verify.page_text) or as an excerpt around offer words, so a price loses the "mon-fri 4-6"
line above it and a footnote ("dine in only") is cut off. A unit keeps them together:

    breadcrumb   the page's title, its path words and the offer heading in force above the block
    hours        the line that states days and hours for the block, when it stands outside it
    text         the offer block itself (a weekly specials run or a table is kept whole)
    footnotes    fine print in or right after the block ("*dine in only", "not valid on holidays")

Two cutters, one unit shape:
    cut_html(raw)   LAYOUT units, from the raw page while a reader has it in memory (page_store.keep): real heading
                    paths (h1-h6), a table kept whole with its caption, list items as lines, nav / header / footer left
                    out. Only the units' visible text is stored; the raw HTML is never kept (owner decision 11 open).
    cut_flat(text)  FLAT units, for the backlog: stored copies are flat, lower-cased visible text with every tag
                    stripped (verify.page_text), so there are no headings, lines or tables to read. What can be
                    rebuilt: offer blocks by clustering offer words, weekdays, prices and clock times; the hours line
                    by pattern; footnotes by pattern; the title from the first words. Marked layout='flat'. What raw
                    HTML would add is listed in docs/DECISIONS.md and is an owner decision; nothing here stores it.

page_type(url, text) routes a page before it is read: happy_hour | specials | menu | events | pdf | image | home |
other. The type picks the reader's instructions (unit_read.TYPE_NOTES) and is stored on every unit.

Storage (table evidence_unit, made on first use, never by store.connect): a flat unit stores offsets into its page's
stored text (page_snapshot) and no second copy of it; a layout unit stores its own text, zlib, at most
page_store.chars_cap() characters a page. Units go when their page text goes (prune; page_store.prune calls it).
Internal, for re-extraction and audit only: no route, MCP tool or declared object reads this table (the owner's rule
"page copies never served"; tests/atlas/test_evidence_units.py checks it).

    page_type(url, text) -> str                              pure
    cut_flat(text, url) / cut_html(raw, url) -> [unit]       pure
    build(con, url, text, owner, raw=None) -> [unit ids]     writes (caller commits); idempotent per page text
    units_of(con, page_hash) / text_of(con, unit)            reads
    add_parser / cli                                         `jobs evidence-units` (build | report), store-only
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zlib
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

PIPELINE_V = 2                 # (2: a percent off is an offer word, 2026-12-09) bump when a cutter or page_type changes what it returns (a config change is a
#                                breaking change: units and ledger rows of another version are never mixed)
UNIT_MAX = 2400                # characters of one unit's block
UNITS_PER_PAGE = 40
GAP = 180                      # anchors closer than this belong to one block
TAIL = 600                     # a block runs at most this far past its last offer word or weekday (a menu's prices)
PAD_L, PAD_R = 120, 160        # context kept before the first and after the last anchor
HEAD_REACH = 400               # a price run this close below an offer word is a block under that heading
PAGE_TYPES = ("happy_hour", "specials", "menu", "events", "pdf", "image", "home", "other")

DDL = """
CREATE TABLE IF NOT EXISTS evidence_unit (
  unit_id TEXT PRIMARY KEY, page_hash TEXT NOT NULL, url TEXT NOT NULL, owner TEXT, n INTEGER NOT NULL,
  layout TEXT NOT NULL,                 -- 'flat' (from stored visible text) | 'html' (cut from the raw page in memory)
  page_type TEXT NOT NULL, breadcrumb TEXT, hours TEXT, footnotes TEXT, signals TEXT,
  start INTEGER, end INTEGER,           -- flat: character offsets into the page's stored text; html: line numbers
  text BLOB,                            -- html units only (zlib); a flat unit is read through its offsets
  chars INTEGER, pipeline_v INTEGER NOT NULL, built_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS evidence_unit_page ON evidence_unit(page_hash);
CREATE INDEX IF NOT EXISTS evidence_unit_url ON evidence_unit(url);
"""


def on() -> bool:
    """ATLAS_EVIDENCE_UNITS=1 turns the unit pipeline on (units at read time, the unit jobs). Default OFF."""
    return os.environ.get("ATLAS_EVIDENCE_UNITS", "0").strip() == "1"


def _ddl(con, ddl: str) -> None:
    """Statement by statement: executescript would COMMIT the caller's open transaction (page_store.keep runs inside
    the refresh's) (review 2026-12-08)."""
    for stmt in re.sub(r"--[^\n]*", "", ddl).split(";"):
        if stmt.strip():
            con.execute(stmt)


def ensure(con) -> None:
    if not has_table(con):
        _ddl(con, DDL)


def has_table(con) -> bool:
    try:
        con.execute("SELECT 1 FROM evidence_unit LIMIT 0")
        return True
    except Exception:  # noqa: BLE001
        return False


def _fold(s: str | None) -> str:
    from . import verify
    return verify._fold(s or "")


# ------------------------------------------------------------------------------------------------ signals (pure)
_WD = r"(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?"
_H = re.compile(
    r"happy\s?hours?|social hour|oyster hour|power hour|golden hour|aperitivo hour|reverse happy|"
    r"taco tuesdays?|wing (?:night|wednesday|day)s?|wine wednesdays?|burger (?:night|monday|day)s?|steak night|"
    r"pizza night|pasta night|date night|industry night|ladies'? night|kids?'? (?:eat|night)\w*|"
    r"(?:daily|weekly|nightly|weekday|drink|food|lunch|dinner|brunch|bar|late night|game ?day) (?:specials?|deals?)|"
    r"early bird|late night|\bspecials?\b|\bdeals?\b|\bpromos?\b|\bpromotions?\b|bottomless|\bbogo\b|buy one|"
    r"2[- ]for[- ]1|two[- ]for[- ]one|half[- ]?(?:off|price(?:d)?)|1/2 (?:off|price)|all you can eat|prix[- ]fixe|"
    r"\bdiscount(?:s|ed)?\b|\bcomplimentary\b|\bmilitary\b|\bseniors?\b|\bstudents?\b|"
    # (round 2, 2026-12-09) "5% off online only": a percent off states an offer by itself; with no other offer word
    # or weekday near it the banner was never cut into a unit (4 of the fresh class-d set)
    r"\b\d{1,2}\s?%\s?off\b", re.I)
_D = re.compile(rf"\b{_WD}\b|\b(?:daily|every ?day|weekdays?|weekends?|nightly|all week|7 days)\b", re.I)
_P = re.compile(r"[$£€]\s?\d+(?:[.,]\d\d)?|\b\d{1,2}\s?%\s?(?:off|discount)|\b\d{1,2}(?:\.\d\d)?\s?(?:¢|cents?\b)|\bfree\b|"
                r"\b\$?\d{1,2} off\b|\bfor \$?\d{1,2}\b", re.I)
_C = re.compile(r"\b\d{1,2}(?::\d\d)?\s?(?:a\.?m\.?|p\.?m\.?)(?![a-z])|\b\d{1,2}\s?(?:-|–|to|til|till|until)\s?\d{1,2}\b(?!\s?%)|"
                r"\bnoon\b|\bmidnight\b|\b(?:to|til|till|until) close\b|\ball day\b|\ball night\b|\bopen to close\b", re.I)
_OFFER_HEAD = re.compile(r"happy\s?hours?|social hour|oyster hour|reverse happy|taco tuesdays?|wing (?:night|wednesday)s?|"
                         r"industry night|ladies'? night|kids?'? eat\w*|(?:daily|weekly|nightly|drink|food|lunch|dinner|"
                         r"brunch|late night) specials?|early bird|\bspecials\b|bottomless", re.I)
_HOURS = re.compile(
    rf"(?:\b(?:{_WD}|daily|every ?day|weekdays?|weekends?|nightly)\b[\s,&/+.-]*(?:(?:-|–|to|thru|through|and|&|/|,)\s*"
    rf"\b(?:{_WD}|daily)\b[\s,&/+.-]*){{0,6}}(?:from\s+|:\s*|\|\s*|@\s*)?)?"
    r"\b\d{1,2}(?::\d\d)?\s?(?:a\.?m\.?|p\.?m\.?)?\s?(?:-|–|to|til|till|until)\s?(?:\d{1,2}(?::\d\d)?\s?(?:a\.?m\.?|p\.?m\.?)|close|"
    r"midnight|noon)"
    rf"(?:\s*(?:,|\||on|every)?\s*\b(?:{_WD}|daily|every ?day|weekdays?|weekends?|nightly)\b(?:\s*(?:-|–|to|thru|through|&|and)\s*"
    rf"\b{_WD}\b)?)?", re.I)
_FOOT = re.compile(
    r"\*+\s?[^*$|]{8,160}|"
    r"[^.|!*]{0,60}\b(?:dine[- ]?in only|bar (?:area |seating |top )?only|in the bar\b|at the bar only|not valid|"
    r"exclud(?:es|ed|ing)|while supplies last|cannot be combined|can't be combined|with (?:the |any )?purchase of|"
    r"limit (?:one|1|two|2) per|must be (?:21|18)|valid (?:student |military )?id|no substitutions|"
    r"not available (?:on|for|during)|subject to change|restrictions apply|per person|per guest|"
    r"minimum (?:purchase|order|spend))\b[^.|!*]{0,80}", re.I)
_NOT_FOOT = re.compile(r"undercooked|foodborne|allerg|gratuity|service charge|gluten|consuming raw", re.I)
_BOILER = re.compile(r"skip to (?:main )?content|toggle navigation|opens in a new (?:tab|window)|powered by|"
                     r"all rights reserved|privacy policy|terms (?:of use|& conditions)|cookie", re.I)
_IMG = re.compile(r"[\w%-]*(?:happy[-_ ]?hour|specials?|deals?|flyer|promo|menu)[\w%-]*\.(?:png|jpe?g|webp|gif)\b", re.I)
_DATED = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.? \d{1,2}(?:st|nd|rd|th)?\b|"
                    r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", re.I)


def anchors(text: str) -> list[tuple[int, int, str]]:
    """[(start, end, kind)] of every offer word (H), weekday or daily word (D), price or discount (P) and clock time
    (C) in a folded text, in order. Pure."""
    out = []
    for kind, rx in (("H", _H), ("D", _D), ("P", _P), ("C", _C)):
        out += [(m.start(), m.end(), kind) for m in rx.finditer(text)]
    out.sort()
    return out


def signals(text: str) -> dict:
    """{H, D, P, C}: how many of each anchor a text has. Pure."""
    s = {"H": 0, "D": 0, "P": 0, "C": 0}
    for _a, _b, k in anchors(text):
        s[k] += 1
    return s


def offer_signal(sig: dict, crumb_offer: bool = False) -> bool:
    """A block that may state an offer: an offer word with a price, discount or clock time (a times-only happy hour
    is a unit too: it gets its own verdict), or a weekday with a price. `crumb_offer`: the heading above it is an
    offer heading ("happy hour" over a list of priced drinks). Pure."""
    h = sig["H"] > 0 or crumb_offer
    return (h and (sig["P"] > 0 or sig["C"] > 0)) or (sig["D"] > 0 and sig["P"] > 0)


# ------------------------------------------------------------------------------------------------ page type (pure)
_PATH_TYPES = (("happy_hour", re.compile(r"happy[-_ ]?hours?|\bhh\b|social[-_ ]hour|aperitivo")),
               ("specials", re.compile(r"specials?|deals?|promos?|promotions?|offers?|weekly|daily|coupons?")),
               ("events", re.compile(r"events?|calendar|happenings?|whats[-_ ]?on|live[-_ ]music|entertainment")),
               ("menu", re.compile(r"menus?|food|drinks?|dinner|lunch|brunch|breakfast|cocktails?|beers?|wines?|eat")))


def path_words(url: str | None) -> str:
    """The words of a URL's path and file name ('/happy-hour/' -> 'happy hour'). Pure."""
    try:
        p = unquote(urlsplit(url or "").path or "")
    except ValueError:
        p = ""
    p = re.sub(r"\.(?:html?|php|aspx?|pdf)$", "", p.lower())
    return re.sub(r"[^a-z0-9]+", " ", p).strip()


def page_type(url: str | None, text: str | None) -> str:
    """Route a page before it is read (first match wins):
      pdf         the URL is a PDF file (its text came through pdftotext: columns may be interleaved)
      image       the page names a specials / happy-hour / menu image and states no priced offer block in text (the
                  offer is in a picture: not readable here; the ledger records `unread: image_only`)
      happy_hour  the path or the title names a happy hour
      specials    the path or the title names specials, deals, promotions or offers
      events      the path or the title names events or a calendar
      menu        the path or the title names a menu, or the text is a price list (many prices, few offer words)
      home        the site's root page
      other       anything else
    Pure."""
    t = _fold(text)[:60000]
    try:
        path = (urlsplit(url or "").path or "").lower()
    except ValueError:
        path = ""
    if path.endswith(".pdf"):
        return "pdf"
    sig = signals(t)
    if _IMG.search(t) and not any(offer_signal(signals(t[a:b])) and _P.search(t[a:b]) for a, b in _spans(t)[:UNITS_PER_PAGE]):
        return "image"
    pw = path_words(url)
    title = t[:90].split(" | ")[0]
    for where in (pw, title):
        for name, rx in _PATH_TYPES:
            if where and rx.search(where):
                return name
    if sig["P"] >= 15 and sig["H"] * 8 < sig["P"]:
        return "menu"
    if path.strip("/") == "":
        return "home"
    return "other"


# ------------------------------------------------------------------------------------------------ flat cutter (pure)
def _spans(t: str) -> list[tuple[int, int]]:
    """The offer blocks of a folded flat text as (start, end) character spans, before padding and splitting: anchors
    closer than GAP chained into one cluster, a cluster ended TAIL characters past its last offer word or weekday (so
    a happy hour above a long menu does not swallow the menu), kept when it has an offer signal. Pure."""
    out: list[tuple[int, int]] = []
    cur: list[tuple[int, int, str]] = []
    last_hd = None
    last_h = None                          # end of the newest offer word anywhere above (a heading the block sits under)
    under = [False]

    def close():
        if cur:
            seg = t[cur[0][0]:cur[-1][1]]
            if offer_signal(signals(seg), under[0]):
                out.append((cur[0][0], cur[-1][1]))

    for a in anchors(t):
        if cur and (a[0] - cur[-1][1] > GAP or (a[2] in "PC" and last_hd is not None and a[0] - last_hd > TAIL)):
            close()
            cur, last_hd, under[0] = [], None, False
        if not cur and a[2] in "PC":
            if a[2] == "P" and last_h is not None and a[0] - last_h <= HEAD_REACH:
                # a price list under an offer heading a little way above it ("happy hour | mon-fri 3-6 ... about us
                # ... $5 sliders $6 fries"): a block of its own, bounded by TAIL from that heading
                under[0], last_hd = True, last_h
            else:
                continue                   # a block starts at an offer word or a weekday, not at a bare price
                #                            (the padding brings back a price that stands just before it)
        cur.append(a)
        if a[2] in "HD":
            last_hd = a[1]
        if a[2] == "H":
            last_h = a[1]
    close()
    return out


def _word_left(t: str, pos: int) -> int:
    while pos > 0 and not t[pos - 1].isspace():
        pos -= 1
    return pos


def _word_right(t: str, pos: int) -> int:
    n = len(t)
    while pos < n and not t[pos].isspace():
        pos += 1
    return pos


def title_of(t: str) -> str:
    """The page's title words: a flat text starts with its <title> ("happy hour | crisp heights - italian
    restaurant skip to main content ..."). Cut at the first boilerplate words, at most 90 characters. Pure."""
    head = t[:160]
    m = _BOILER.search(head)
    if m:
        head = head[:m.start()]
    return head[:70].strip(" |-")


def hours_near(t: str, start: int, end: int, before: int = 260) -> str | None:
    """The line that states the block's days and hours: the first days-and-clock pattern inside it, else the last one
    in the `before` characters above it (the heading the block lost). At most 120 characters. Pure."""
    def best(seg: str, last: bool):
        ms = [m for m in _HOURS.finditer(seg) if _C.search(m.group(0))]
        with_day = [m for m in ms if _D.search(m.group(0))]
        ms = with_day or ms
        return (ms[-1] if last else ms[0]) if ms else None
    m = best(t[start:end], False)
    if m and _D.search(m.group(0)):
        return None                                         # stated inside the block with its days: nothing lost
    lo = max(0, start - before)
    b = best(t[lo:start], True)
    if b:
        return b.group(0).strip()[:120]
    return None


def footnotes_of(t: str, start: int, end: int, after: int = 300) -> list[str]:
    """Fine print in the block and in the `after` characters below it: asterisk notes and condition words ("dine in
    only", "not valid ...", "excludes ..."). At most 3, each at most 160 characters. Pure."""
    out: list[str] = []
    for m in _FOOT.finditer(t[start:min(len(t), end + after)]):
        s = re.sub(r"\s+", " ", m.group(0)).strip(" *|.-")
        if _NOT_FOOT.search(s):
            continue                       # food-safety and service-charge boilerplate is not a condition
        if len(s) >= 8 and s not in out:
            out.append(s[:160])
        if len(out) >= 3:
            break
    return out


def _split(t: str, a: int, b: int) -> list[tuple[int, int]]:
    """A block longer than UNIT_MAX cut at offer words and weekdays (never inside a word), in order. Pure."""
    if b - a <= UNIT_MAX:
        return [(a, b)]
    cuts = [x[0] for x in anchors(t[a:b]) if x[2] in "HD"]
    out, s = [], 0
    for c in cuts:
        if c - s >= UNIT_MAX * 0.6:
            out.append((a + s, a + c))
            s = c
    out.append((a + s, b))
    final = []
    for x, y in out:                       # a piece still too long (no offer word to cut at): cut at spaces
        while y - x > UNIT_MAX:
            z = _word_left(t, x + UNIT_MAX)
            z = z if z > x else x + UNIT_MAX
            final.append((x, z))
            x = z
        final.append((x, y))
    return final


def cut_flat(text: str | None, url: str | None = None) -> list[dict]:
    """Units of a stored flat text (see the module doc): [{n, layout: 'flat', breadcrumb, hours, text, footnotes,
    signals, start, end}], in page order, at most UNITS_PER_PAGE; a block repeated on the page (desktop and mobile
    copies) is kept once. `start` / `end` are offsets into the folded text, which is the stored text itself. Pure."""
    t = _fold(text)
    if not t:
        return []
    title = title_of(t)
    pw = path_words(url)
    units, seen = [], set()
    cores: set[str] = set()
    for a, b in _spans(t):
        core = re.sub(r"[^a-z0-9$%]", "", t[a:b])
        if core in cores:
            continue                                        # the same offer block again (desktop and mobile copies)
        cores.add(core)
        a2 = _word_left(t, max(0, a - PAD_L))
        b2 = _word_right(t, min(len(t), b + PAD_R))
        head = None
        for m in _OFFER_HEAD.finditer(t[max(0, a2 - 400):a2]):
            head = m.group(0)                               # the nearest offer heading above the block
        for x, y in _split(t, a2, b2):
            body = t[x:y].strip()
            key = re.sub(r"[^a-z0-9$%]", "", body)
            if len(body) < 24 or key in seen:
                continue
            seen.add(key)
            own_head = _OFFER_HEAD.search(body[:PAD_L + 60])
            crumb = [c for c in (title, pw, None if own_head else head) if c]
            units.append({"n": len(units), "layout": "flat", "breadcrumb": list(dict.fromkeys(crumb)),
                          "hours": hours_near(t, x, y), "text": body, "footnotes": footnotes_of(t, x, y),
                          "signals": signals(body), "start": x, "end": y})
            if len(units) >= UNITS_PER_PAGE:
                return units
    return units


# ------------------------------------------------------------------------------------------------ html cutter (pure)
_SKIP = {"script", "style", "noscript", "svg", "template", "head", "iframe", "select", "option"}
_CHROME = {"nav", "footer", "header", "aside", "form"}
_BLOCK = {"p", "div", "li", "ul", "ol", "tr", "table", "section", "article", "br", "dt", "dd", "blockquote", "figure",
          "figcaption", "caption", "main", "hr", "pre", "tbody", "thead", "address"}
_HEADS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_VOID = {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base", "col", "embed", "track"}


class _Cut(HTMLParser):
    """Lines of visible text with the heading path in force: [(level or 0, text, path, in_table)]."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines: list[tuple[int, str, tuple, int]] = []
        self.buf: list[str] = []
        self.stack: list[tuple[int, str]] = []
        self.skip = 0
        self.chrome = 0
        self.head = 0
        self.table = 0
        self.table_id = 0
        self.cell = False
        self.title = ""
        self.in_title = False

    def _flush(self, level: int = 0):
        s = _fold(" ".join(self.buf))
        self.buf = []
        if not s:
            return
        if level:
            while self.stack and self.stack[-1][0] >= level:
                self.stack.pop()
            self.stack.append((level, s[:80]))
            self.lines.append((level, s, tuple(h for _l, h in self.stack[:-1]), 0))
        else:
            self.lines.append((0, s, tuple(h for _l, h in self.stack), self.table_id if self.table else 0))

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
            return
        if tag in _SKIP:
            if tag not in _VOID:
                self.skip += 1
            return
        if self.skip:
            return
        if tag in _CHROME:
            self._flush()
            self.chrome += 1
            return
        if tag == "img":
            alt = dict(attrs).get("alt")
            if alt and not self.chrome:
                self.buf.append(alt)
            return
        if tag in _HEADS:
            self._flush()
            self.head = _HEADS[tag]
        elif tag == "table":
            self._flush()
            self.table += 1
            self.table_id += 1
        elif tag in ("td", "th"):
            if self.buf:
                self.buf.append("|")
        elif tag in _BLOCK and not self.head:
            self._flush()

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
            return
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in _CHROME:
            self.buf = []
            self.chrome = max(0, self.chrome - 1)
            return
        if tag in _HEADS:
            self._flush(self.head)
            self.head = 0
        elif tag == "table":
            self._flush()
            self.table = max(0, self.table - 1)
        elif tag in _BLOCK and not self.head:
            self._flush()

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip or self.chrome:
            return
        if data.strip():
            self.buf.append(data)


def html_lines(raw: str | None) -> tuple[str, list[tuple[int, str, tuple, int]]]:
    """(title, lines) of a raw HTML page: each line is (heading level or 0, folded text, the heading path above it,
    table number or 0). nav / header / footer / aside / form text is left out. Never raises. Pure."""
    p = _Cut()
    try:
        p.feed(raw or "")
        p.close()
        p._flush()
    except Exception:  # noqa: BLE001 - a broken page: what was read so far
        pass
    return _fold(p.title)[:90], p.lines


def cut_html(raw: str | None, url: str | None = None) -> list[dict]:
    """LAYOUT units of a raw HTML page: one per heading section that states an offer (its own lines, or priced lines
    under an offer heading), with the heading path as breadcrumb, a table kept whole (never split from its caption
    or its rows), the hours line and footnotes as lines. A section longer than UNIT_MAX is cut between lines, never
    inside a table. [{n, layout: 'html', breadcrumb, hours, text, footnotes, signals, start, end}]; start / end are
    line numbers. Pure; the raw HTML is not kept by anything here."""
    title, lines = html_lines(raw)
    pw = path_words(url)
    secs: list[dict] = []
    cur = None
    for i, (lvl, s, path, tab) in enumerate(lines):
        if lvl or cur is None:
            cur = {"path": list(path) + ([s[:80]] if lvl else []), "lines": [], "start": i, "tabs": []}
            secs.append(cur)
            if lvl:
                continue
        cur["lines"].append(s)
        cur["tabs"].append(tab)
    units: list[dict] = []
    seen: set[str] = set()
    for sec in secs:
        if not sec["lines"]:
            continue
        crumb_offer = any(_OFFER_HEAD.search(h) for h in sec["path"])
        crumb_text = " ".join(sec["path"])
        body_all = "\n".join(sec["lines"])
        if not offer_signal(signals(body_all + " " + (crumb_text if crumb_offer else "")), crumb_offer):
            continue
        parts: list[list[str]] = [[]]
        size = 0
        for j, s in enumerate(sec["lines"]):
            same_table = j > 0 and sec["tabs"][j] and sec["tabs"][j] == sec["tabs"][j - 1]
            if size + len(s) > UNIT_MAX and parts[-1] and not same_table:
                parts.append([])
                size = 0
            parts[-1].append(s)
            size += len(s) + 1
        line_no = sec["start"]
        for part in parts:
            body = "\n".join(part).strip()[:UNIT_MAX * 3]      # a table larger than a unit stays whole (bounded)
            key = re.sub(r"[^a-z0-9$%]", "", body)
            n_lines = len(part)
            if len(body) >= 12 and key not in seen and offer_signal(signals(body), crumb_offer):
                seen.add(key)
                hours = next((s for s in sec["path"][::-1] if _C.search(s)), None)
                if hours is None and not (_C.search(body) and _D.search(body)):
                    hours = next((s for s in sec["lines"] if _C.search(s) and _D.search(s) and s not in part), None)
                foot = [s.strip(" *")[:160] for s in sec["lines"] if _FOOT.fullmatch(s) or s.startswith("*")][:3]
                crumb = [c for c in [title, pw] + sec["path"] if c]
                units.append({"n": len(units), "layout": "html", "breadcrumb": list(dict.fromkeys(crumb)),
                              "hours": hours[:120] if hours else None, "text": body,
                              "footnotes": [f for f in foot if f and f not in body] or
                              [f for f in footnotes_of(body, 0, len(body), 0)],
                              "signals": signals(body), "start": line_no, "end": line_no + n_lines})
                if len(units) >= UNITS_PER_PAGE:
                    return units
            line_no += n_lines
    return units


def is_html(body: str | None) -> bool:
    return bool(body) and bool(re.search(r"<(?:html|body|div|p|h[1-6]|table|li)\b", str(body)[:20000], re.I))


# ------------------------------------------------------------------------------------------------ storage
def page_hash_of(text: str) -> str:
    """The page_snapshot hash of a stored text (lineage.put_snapshot's key). Pure."""
    from . import lineage
    return lineage.snapshot_hash(text)


def unit_id(page_hash: str, u: dict, url: str = "") -> str:
    """Stable for the same url, page text, pipeline version, layout and block. The url is part of it: two urls with
    the same text (www and bare, chain pages) are two venues' pages, each with its own units and verdicts. Pure."""
    k = json.dumps([url, page_hash, PIPELINE_V, u["layout"], u.get("start"), u.get("end"),
                    hashlib.sha1(u["text"].encode("utf-8")).hexdigest()[:12]])
    return hashlib.blake2b(k.encode(), digest_size=8).hexdigest()


def build(con, url: str, text: str, owner: str | None, raw: str | None = None, page_hash: str | None = None,
          at: str | None = None) -> list[str]:
    """Cut one page and store its units. `text` is the page's stored visible text (what page_snapshot holds);
    `raw`, when a reader has the page's HTML in memory, gives layout units instead of flat ones (the HTML is not
    stored). Idempotent: a page text already cut at this pipeline version and layout is left as it is. A stored flat
    cut is replaced by a layout cut of the same text, never the reverse. Returns the page's unit ids. Caller commits."""
    from . import store
    ensure(con)
    h = page_hash or page_hash_of(text)
    have = [(r[0], r[1]) for r in con.execute(
        "SELECT unit_id, layout FROM evidence_unit WHERE page_hash=? AND url=? AND pipeline_v=? ORDER BY n",
        (h, url, PIPELINE_V))]
    want_html = bool(raw) and is_html(raw)
    if have and (not want_html or all(l == "html" for _u, l in have)):
        return [u for u, _l in have]
    if have and _read(con, h, url):
        # (2026-12-08, review) units the extraction ledger already has verdicts for are kept: a layout re-cut of the
        # same text would give new ids and drop their verdicts, owner exclusions included (final for the page text)
        return [u for u, _l in have]
    units = cut_html(raw, url) if want_html else []
    if not units:
        units = cut_flat(text, url)
    if have:
        con.execute("DELETE FROM evidence_unit WHERE page_hash=? AND url=? AND pipeline_v=?", (h, url, PIPELINE_V))
    ptype = page_type(url, text)
    at = at or store.now_iso()
    ids = []
    budget = _chars_cap()
    for u in units:
        uid = unit_id(h, u, url)
        blob = None
        if u["layout"] == "html":
            if budget <= 0:
                break
            body = u["text"][:budget]
            budget -= len(body)
            blob = zlib.compress(body.encode("utf-8"), 9)
        con.execute(
            "INSERT OR REPLACE INTO evidence_unit (unit_id, page_hash, url, owner, n, layout, page_type, breadcrumb, "
            "hours, footnotes, signals, start, end, text, chars, pipeline_v, built_at) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, h, url, owner, u["n"], u["layout"], ptype, json.dumps(u["breadcrumb"]), u.get("hours"),
             json.dumps(u.get("footnotes") or []), json.dumps(u["signals"]), u.get("start"), u.get("end"), blob,
             len(u["text"]), PIPELINE_V, at))
        ids.append(uid)
    return ids


def _read(con, page_hash: str, url: str) -> bool:
    """Has the extraction ledger (atlas/extraction_ledger.py) a verdict for a unit of this page text? Reads only."""
    try:
        return con.execute("SELECT 1 FROM extraction_ledger WHERE page_hash=? AND url=? LIMIT 1",
                           (page_hash, url)).fetchone() is not None
    except Exception:  # noqa: BLE001 - no ledger table yet
        return False


def _chars_cap() -> int:
    try:
        from . import page_store
        return page_store.chars_cap()
    except Exception:  # noqa: BLE001
        return 60000


def at_read(con, url: str, body: str | None, text: str, owner: str | None, at: str | None = None) -> int:
    """page_store.keep's hook: units of a page just read, layout units when `body` is the raw HTML. Off unless the
    switch is on; never raises (a record, never a condition of the job that read the page). Returns units stored."""
    if not on() or not url or not text:
        return 0
    try:
        return len(build(con, url, text, owner, raw=body if is_html(body) else None, at=at))
    except Exception:  # noqa: BLE001
        return 0


def _row(r) -> dict:
    d = dict(r)
    for k in ("breadcrumb", "footnotes", "signals"):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else ([] if k != "signals" else {})
        except ValueError:
            d[k] = [] if k != "signals" else {}
    return d


def text_of(con, u: dict, page_text: str | None = None) -> str | None:
    """A unit's block: its own stored text (layout units), else the span of its page's stored text. None when the
    page text is gone (pruned). Reads only."""
    if u.get("text"):
        t = u["text"]
        if isinstance(t, (bytes, bytearray)):
            try:
                return zlib.decompress(t).decode("utf-8", "ignore")
            except zlib.error:
                return None
        return str(t)
    if page_text is None:
        from . import lineage
        page_text = lineage.snapshot_text(con, u["page_hash"])
    if not page_text:
        return None
    t = _fold(page_text)
    return t[int(u.get("start") or 0):int(u.get("end") or 0)].strip() or None


def units_of(con, page_hash: str, url: str | None = None) -> list[dict]:
    """A page text's units at this pipeline version, in order, each with `body` (its block). Reads only."""
    if not has_table(con):
        return []
    q, args = "SELECT * FROM evidence_unit WHERE page_hash=? AND pipeline_v=?", [page_hash, PIPELINE_V]
    if url:
        q, args = q + " AND url=?", args + [url]
    rows = [_row(r) for r in con.execute(q + " ORDER BY url, n", args)]
    from . import lineage
    page_text = lineage.snapshot_text(con, page_hash) if any(not r.get("text") for r in rows) else None
    for r in rows:
        r["body"] = text_of(con, r, page_text)
        r.pop("text", None)
    return rows


def prune(con) -> int:
    """Drop units whose page text is no longer stored (the page store's bounds are the units' bounds). Returns units
    dropped. Caller commits."""
    if not has_table(con):
        return 0
    cur = con.execute("DELETE FROM evidence_unit WHERE page_hash NOT IN (SELECT hash FROM page_snapshot)")
    return cur.rowcount or 0


def report(con) -> dict:
    """Counts: units, pages, by layout, by page type, characters; {} without the table."""
    if not has_table(con):
        return {"table": False, "on": on(), "pipeline_v": PIPELINE_V}
    r = con.execute("SELECT COUNT(*), COUNT(DISTINCT page_hash || url), COALESCE(SUM(chars), 0), "
                    "COALESCE(SUM(LENGTH(text)), 0) FROM evidence_unit WHERE pipeline_v=?", (PIPELINE_V,)).fetchone()
    out = {"table": True, "on": on(), "pipeline_v": PIPELINE_V, "units": r[0], "pages": r[1], "chars": r[2],
           "stored_bytes": r[3]}
    out["by_layout"] = dict(con.execute("SELECT layout, COUNT(*) FROM evidence_unit WHERE pipeline_v=? GROUP BY 1",
                                        (PIPELINE_V,)).fetchall())
    out["by_page_type"] = dict(con.execute("SELECT page_type, COUNT(*) FROM evidence_unit WHERE pipeline_v=? GROUP BY 1",
                                           (PIPELINE_V,)).fetchall())
    out["pages_by_type"] = dict(con.execute(
        "SELECT page_type, COUNT(DISTINCT page_hash || url) FROM evidence_unit WHERE pipeline_v=? GROUP BY 1",
        (PIPELINE_V,)).fetchall())
    return out


# ------------------------------------------------------------------------------------------------ pages to cut (reads)
def stored_pages(con, urls: list[str] | None = None, area: str | None = None, limit: int | None = None) -> list[dict]:
    """The newest stored visible text of each venue page: [{url, owner, hash, text, src, at}], from the page store
    (page_read), the decision / evidence snapshots (page_snapshot with a url) and the saved site pages (site_page).
    `urls`: only these. `area`: only pages whose owner venue is inside this onboarded area's box (its name, e.g.
    'Boise, ID'). Reads only."""
    from . import lineage
    owner = {r[0]: r[1] for r in con.execute("SELECT url, owner FROM page_watch WHERE scope='venue'")}
    best: dict[str, tuple] = {}

    def put(u, h, at, src, own=None):
        if urls is not None and u not in want:
            return
        if own and not owner.get(u):
            owner[u] = own
        if u not in best or str(at or "") > str(best[u][1] or ""):
            best[u] = (h, at, src)

    want = set(urls or ())
    for u, h, at in con.execute("SELECT url, hash, at FROM page_snapshot WHERE url IS NOT NULL"):
        put(u, h, at, "page_snapshot")
    try:
        for u, h, at, own in con.execute("SELECT url, hash, read_at, owner FROM page_read"):
            put(u, h, at, "page_read", own)
    except Exception:  # noqa: BLE001 - a copy made before the page store
        pass
    box = None
    if area:
        r = con.execute("SELECT bbox FROM onboarded_area WHERE name=? OR area_key=?", (area, area)).fetchone()
        if not r:
            raise ValueError(f"no onboarded area named {area!r}")
        box = json.loads(r[0])
    out = []
    for u in sorted(best):
        h, at, src = best[u]
        own = owner.get(u)
        if box is not None:
            v = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (own,)).fetchone() if own else None
            if not v or not (box[0] <= v[0] <= box[2] and box[1] <= v[1] <= box[3]):
                continue
        t = lineage.snapshot_text(con, h)
        if not t:
            continue
        out.append({"url": u, "owner": own, "hash": h, "text": t, "src": src, "at": at})
        if limit and len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------------------------------------ `jobs evidence-units`
def add_parser(sub) -> None:
    p = sub.add_parser("evidence-units",
                       help="(2026-12-08, atlas/evidence_units.py) cut stored page texts into evidence units (offer "
                            "blocks with their heading, hours line and footnotes) and type each page; store-only "
                            "(no fetch, no model). Dry run unless --apply; needs ATLAS_EVIDENCE_UNITS=1 to write")
    p.add_argument("--apply", action="store_true", help="store the units (default: count only)")
    p.add_argument("--url", action="append", default=None, help="only this page (repeatable)")
    p.add_argument("--urls-file", default=None, help="only the pages listed in this file, one URL a line")
    p.add_argument("--area", default=None, help="only pages of venues inside this onboarded area (e.g. 'Boise, ID')")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--report", action="store_true", help="print the stored units' counts and stop")
    p.add_argument("--show", action="store_true", help="print each page's units (page text: operator's eyes only)")


def cli(a) -> int:
    from . import netguard, store
    con = store.connect()
    if a.report:
        print(json.dumps(report(con), indent=1))
        return 0
    urls = list(a.url or [])
    if a.urls_file:
        urls += [x.strip() for x in open(a.urls_file) if x.strip() and not x.startswith("#")]
    if a.apply and not on():
        print("ATLAS_EVIDENCE_UNITS is off: nothing is written (set ATLAS_EVIDENCE_UNITS=1)")
        return 2
    res = {"pages": 0, "units": 0, "no_units": 0, "by_page_type": {}, "apply": bool(a.apply)}
    with netguard.store_only("evidence-units"):
        for pg in stored_pages(con, urls or None, a.area, a.limit):
            units = cut_flat(pg["text"], pg["url"])
            pt = page_type(pg["url"], pg["text"])
            res["pages"] += 1
            res["units"] += len(units)
            res["no_units"] += 0 if units else 1
            res["by_page_type"][pt] = res["by_page_type"].get(pt, 0) + 1
            if a.show:
                print(f"== {pg['url']}  [{pt}]  {len(units)} unit(s), {len(pg['text'])} chars")
                for u in units:
                    print(f"  #{u['n']} {u['breadcrumb']} hours={u['hours']!r} foot={u['footnotes']} {u['signals']}\n"
                          f"     {u['text'][:300]}")
            if a.apply:
                build(con, pg["url"], pg["text"], pg["owner"], page_hash=pg["hash"])
        if a.apply:
            con.commit()
    print(json.dumps(res, indent=1))
    return 0
