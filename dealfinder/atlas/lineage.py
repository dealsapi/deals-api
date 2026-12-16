"""Evidence record v2: where on which page, read when, by which extractor, each served fact of a local deal stands
(docs/ATLAS.md "Lineage: evidence v2"; docs/DECISIONS.md 2026-11-23 "Evidence record v2").

Open formats, adopted rather than invented:
  - a span is a W3C Web Annotation TextQuoteSelector (exact text + a short prefix and suffix,
    https://www.w3.org/TR/annotation-model/#text-quote-selector), with its TextPositionSelector (start, end) as a hint;
  - the page it points into is a content-addressed snapshot (page_snapshot: sha256 of the page's normalised visible
    text, the text zlib-compressed, stored once per hash);
  - a time window's canonical string is OpenStreetMap `opening_hours` syntax ("Mo-Fr 16:00-19:00",
    https://wiki.openstreetmap.org/wiki/Key:opening_hours), read back by the parser serving already uses for OSM
    happy hours (rank._day_spans); deals.days / start_time / end_time and time_window stay as they are and serve;
  - a venue is named by our own venue_id with its OpenStreetMap id and Overture GERS id (venue_facts) as aliases.

One `deal_field` row per (deal, field, ord): field price | item | days | hours | conditions | venue; value (the stored
fact it supports, canonical); the selector; how it was found (quote: inside the cited quote | near: within the
quote's surroundings, as the tier rule reads them | model: an extractor's own per-field quote, verified on the page |
none: not located); agrees (the located text states the stored value); the page (url, snapshot hash, read time) and
the extractor and locator versions. New extractions and the refresh write it (atlas/writer.py); older rows have none
until they are next extracted. Pure functions except put_snapshot / write_fields / fields_for / snapshot_text."""
import hashlib
import json
import re
import zlib

LOCATOR_V = 2                 # bump when locate() changes: the version is stored with every row it wrote
                              # (2: 2026-11-24, op59: a day run the page excludes, "excluding saturday and sunday", is
                              # never the days span)
SNAPSHOT_NORM = "page_text:1"   # the text a snapshot holds: verify.page_text (folded visible text), <= 300k chars
FIELDS = ("price", "item", "days", "hours", "conditions", "venue")
CTX = 32                      # prefix / suffix characters kept with a selector
CHECK_CTX = 8                 # ... of which the refresh check needs one side to match
BEFORE, AFTER = 300, 150      # the quote's surroundings searched (as tiers.features reads "before" / "after")
MAX_ITEMS = 6
OH_DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")

GATE_WORDS = {
    "dine_in": r"\bdine[- ]?in\b|\bin[- ]house only\b",
    "bar_only": r"\bbar only\b|\bat the bar\b|\bin the bar\b|\bbar area\b|\bbar seating\b|\bbar top\b",
    "min_spend": r"\bminimum\b|\bwith (?:the |any )?purchase\b|\bwith (?:any|an|each) (?:entr[eé]e|meal|drink)\b",
    "app": r"\bapp\b", "loyalty": r"\brewards?\b|\bloyalty\b|\bmembers?\b", "code": r"\bcode\b|\bpromo\b",
    "student": r"\bstudents?\b", "senior": r"\bseniors?\b", "military": r"\bmilitary\b|\bveterans?\b",
    "kids": r"\bkids?\b|\bchildren\b|\bchild\b", "new_customer": r"\bfirst (?:order|visit)\b|\bnew (?:customers?|guests?)\b",
    "pickup_only": r"\bpick ?up\b|\btake ?out\b", "delivery_only": r"\bdelivery\b", "membership": r"\bmembership\b",
    "card": r"\bcard\b"}


# ------------------------------------------------------------------------------------------------ opening_hours
def oh_days(days) -> str:
    """OSM weekday selector for a list of weekdays (Mon=0); None / all seven -> 'Mo-Su'."""
    ds = sorted({int(d) for d in days}) if days else list(range(7))
    if len(ds) == 7:
        return "Mo-Su"
    runs, out = [], []
    for d in ds:
        if runs and d == runs[-1][1] + 1:
            runs[-1][1] = d
        else:
            runs.append([d, d])
    for a, b in runs:
        out.append(f"{OH_DAYS[a]}-{OH_DAYS[b]}" if b - a >= 2 else
                   ",".join(OH_DAYS[x] for x in range(a, b + 1)))
    return ",".join(out)


def _oh_time(hm: str | None, end: bool = False) -> str | None:
    if not hm or not re.fullmatch(r"\d{1,2}:\d{2}", str(hm)):
        return None
    h, m = (int(x) for x in str(hm).split(":"))
    if end and h == 0 and m == 0:
        h = 24                   # midnight as a close is 24:00 in OSM
    return f"{h:02d}:{m:02d}"


def opening_hours(days, start: str | None, end: str | None) -> str:
    """The canonical OSM opening_hours string of one deal window: 'Mo-Fr 16:00-19:00', 'Fr,Sa 21:00-02:00' (an end at
    or before the start runs past midnight, as OSM reads it), 'Th 21:00+' (no stated end), 'Mo-Su' (all day), and
    'Mo-Fr "until 19:00"' (an end with no start: OSM has no syntax for it, so a comment carries it)."""
    d = oh_days(days)
    a, b = _oh_time(start), _oh_time(end, end=True)
    if a and b:
        return f"{d} {a}-{b}"
    if a:
        return f"{d} {a}+"
    if b:
        return f'{d} "until {b}"'
    return d


def _one_window(spec: str) -> tuple[list[int] | None, str | None, str | None]:
    """(days, start, end) when an OSM opening_hours spec states one window for every day it names, read by the parser
    serving uses for OSM opening hours (rank._day_spans); (None, None, None) otherwise."""
    from . import rank
    spans = {}
    for wd in range(7):
        try:
            sp = rank._day_spans(spec, wd)
        except Exception:  # noqa: BLE001
            return None, None, None
        if sp:
            spans[wd] = tuple(sp)
    if not spans or len(set(spans.values())) != 1 or len(next(iter(spans.values()))) != 1:
        return None, None, None
    a, b = next(iter(spans.values()))[0]
    days = sorted(spans)
    return (days if len(days) < 7 else None), rank._hhmm(a % 1440), rank._hhmm(b % 1440)


def parse_opening_hours(spec: str) -> tuple[list[int] | None, str | None, str | None]:
    """(days, start, end) of a string opening_hours() wrote, read back by the parser serving uses for OSM
    (rank._day_spans); the comment and open-end forms by hand. days None = every day."""
    m = re.fullmatch(r'(\S+) "until (\d\d:\d\d)"', spec.strip())
    if m:
        days, _a, _b = _one_window(f"{m.group(1)} 00:00-{m.group(2)}")
        return days, None, ("00:00" if m.group(2) == "24:00" else m.group(2))
    m = re.fullmatch(r"(\S+) (\d\d:\d\d)\+", spec.strip())
    if m:
        days, a, _b = _one_window(spec)
        return days, a, None
    if re.fullmatch(r"[A-Za-z,-]+", spec.strip()):
        days, _a, _b = _one_window(f"{spec.strip()} 00:00-24:00")
        return days, None, None
    return _one_window(spec)


# ------------------------------------------------------------------------------------------------ snapshots
def snapshot_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:32]


def put_snapshot(con, text: str, url: str | None = None, at: str | None = None) -> str:
    """Store a page's normalised text once per content hash; returns the hash. Caller commits."""
    h = snapshot_hash(text)
    con.execute("INSERT OR IGNORE INTO page_snapshot (hash, text, chars, norm, url, at) VALUES (?,?,?,?,?,?)",
                (h, zlib.compress(text.encode("utf-8"), 9), len(text), SNAPSHOT_NORM, url, at))
    if url:
        # (2026-12-07, page store) a text first stored by an audit store (chain_page, page_read: no url) and now kept
        # by a venue writer (an evidence span, a decision) takes that writer's url and time, so the venue readers
        # find it by page_snapshot.url as they would have without the audit store
        con.execute("UPDATE page_snapshot SET url=?, at=? WHERE hash=? AND url IS NULL", (url, at, h))
    return h


def snapshot_text(con, h: str) -> str | None:
    r = con.execute("SELECT text FROM page_snapshot WHERE hash=?", (h,)).fetchone()
    return zlib.decompress(r[0]).decode("utf-8") if r and r[0] else None


def drop_unreferenced(con, hashes) -> int:
    """Delete snapshots no deal_field row points at any more (a re-located row moved to the page's new version)."""
    n = 0
    for h in {x for x in hashes or () if x}:
        # (schema 14) a snapshot a refresh decision rested on (decision_page) is that decision's evidence: kept
        if con.execute("SELECT 1 FROM decision_page WHERE hash=? LIMIT 1", (h,)).fetchone():
            continue
        if con.execute("SELECT 1 FROM deal_field WHERE page_hash=? LIMIT 1", (h,)).fetchone():
            continue
        # (2026-12-06) a chain page's stored text (chain_page) is the chain table's evidence, and (2026-12-07) a venue
        # page's stored text (page_read) the page store's: kept, but no longer as a venue writer's snapshot. (review
        # of #164) Its url goes, as if the audit store had written it: the venue readers then stop taking it as the
        # url's newest text, and when a writer stores the same text again (a page reverted T1 -> T2 -> T1)
        # put_snapshot gives it that writer's url and time instead of leaving the old date behind the newer T2
        if _named_by(con, h, ("SELECT 1 FROM chain_page WHERE hash=?", "SELECT 1 FROM page_read WHERE hash=?")):
            con.execute("UPDATE page_snapshot SET url=NULL WHERE hash=?", (h,))
            continue
        n += con.execute("DELETE FROM page_snapshot WHERE hash=?", (h,)).rowcount
    return n


def _named_by(con, h: str, queries) -> bool:
    for q in queries:
        try:
            if con.execute(q + " LIMIT 1", (h,)).fetchone():
                return True
        except Exception:  # noqa: BLE001  (a table this store does not have)
            continue
    return False


SNAPSHOT_USERS = ("SELECT 1 FROM chain_page WHERE hash=?", "SELECT 1 FROM page_read WHERE hash=?",
                  "SELECT 1 FROM deal_field WHERE page_hash=?", "SELECT 1 FROM decision_page WHERE hash=?",
                  "SELECT 1 FROM deal_change WHERE page_hash=?")


def drop_orphan(con, h: str) -> int:
    """Delete a snapshot an audit store made (no url: chain_page, page_read) that nothing names any more: no
    chain_page, page_read, deal_field, decision_page or deal_change row. A snapshot with a url (a venue writer's) is
    never deleted here. Returns rows deleted. Caller commits."""
    if not h or _named_by(con, h, SNAPSHOT_USERS):
        return 0
    return con.execute("DELETE FROM page_snapshot WHERE hash=? AND url IS NULL", (h,)).rowcount or 0


# ------------------------------------------------------------------------------------------------ locating spans
def visible(text: str | None) -> str:
    """The visible part of a tier text (verify.page_text, perhaps with JSON-LD contact after tiers.LD_MARK)."""
    from . import tiers
    return (text or "").split(tiers.LD_MARK)[0]


def _sel(t: str, s: int, e: int) -> dict:
    return {"exact": t[s:e], "prefix": t[max(0, s - CTX):s], "suffix": t[e:e + CTX], "start": s, "end": e}


def _near(cands: list[tuple[int, int]], qs: int | None, qe: int | None):
    """The candidate span closest to the quote (0 inside it), first on the page when there is no quote."""
    if not cands:
        return None
    if qs is None:
        return cands[0]
    return min(cands, key=lambda c: (0 if c[0] >= qs and c[1] <= qe else min(abs(c[0] - qe), abs(qs - c[1])) + 1, c[0]))


def _how(span, qs, qe) -> str:
    return "quote" if qs is not None and span[0] >= qs and span[1] <= qe else "near"


def _price_rx(p: float) -> re.Pattern:
    whole, cents = int(p), round((p - int(p)) * 100)
    num = rf"{whole}(?:\.00?)?" if cents == 0 else rf"{whole}\.{cents:02d}" if cents % 10 else rf"{whole}\.{cents // 10}0?"
    return re.compile(rf"[$£€]\s?{num}(?![\d])")


def _word_rx(w: str) -> str:
    w = w[:-1] if len(w) > 4 and w.endswith("s") else w
    return re.escape(w) + r"(?:e?s)?"


def _item_rx(name: str) -> tuple[re.Pattern | None, bool]:
    """(pattern, whole): the item's whole name, else its content words in order with short gaps."""
    from . import verify
    n = verify._fold(name)
    words = [w for w in re.findall(r"[a-z0-9']+", n) if len(w) >= 3 and w not in verify._WORD_STOP and not w.isdigit()]
    if not words:
        return None, False
    return re.compile(r"(?<![a-z])" + r"[^$.|]{0,25}?".join(_word_rx(w) for w in words) + r"(?![a-z])"), True


def _days_of(row) -> list[int] | None:
    from . import rank
    return sorted(set(rank._days(row))) or None


def _sched_ok(text: str, st: int | None, en: int | None) -> bool:
    """The text states the window (st, en): the rule tiers.features applies to a quote."""
    from . import rank
    _d, spans, allday = rank.text_schedule(text)
    if st is None and en is None:
        return bool(allday) and not spans
    if st is None:
        until = re.compile(r"\b(?:until|till|til)\s?" + rank._TS_T + r"(?![\w%])", re.I)
        ends = [rank._ts_min(*m.groups()) for m in until.finditer(text)]
        return len(ends) == 1 and ends[0] is not None and ends[0] % 1440 == en % 1440 and not spans
    return len(spans) == 1 and spans[0][0] == st and (spans[0][1] is None or en is None or
                                                      spans[0][1] % 1440 == en % 1440)


_EXCL_END = re.compile(r"(?:\bexcept(?:\s+on)?|\bexcluding|\bexcl\.?|\bnot(?:\s+(?:valid|available|offered))?\s+on|"
                       r"\bclosed(?:\s+on)?|\bno\s+\w+\s+on|\bother\s+than)\s*(?:the\s+)?$", re.I)
_DAYLIST_TAIL = re.compile(r"(?:\s*(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?|week(?:end|day|night)s?|holidays?|and|or|&|,|/)\s*)+$",
                           re.I)
_CLOSED_DAY = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s*[-:–—]?\s*$", re.I)


def day_excluded(text: str, start: int) -> bool:
    """(2026-11-24, op59) The day run at `start` is in an exclusion clause ("excluding saturday and sunday", "not
    valid on saturday or sunday", "except weekends"): days the offer is NOT on. Pure."""
    before = text[max(0, start - 60):start]
    before = _DAYLIST_TAIL.sub("", before)
    m = _EXCL_END.search(before)
    # (review of #65) "tuesday closed wednesday ...", "tues - closed mon,wed - fri": the day before "closed" is the
    # closed one (discover.days_from_text reads it so); the run after it is the open days (3 of the 5 rows whose
    # located days moved under locator 2 lost a right span to this)
    if m and m.group(0).strip().lower().startswith("closed") and _CLOSED_DAY.search(before[:m.start()]):
        return False
    return bool(m)


def _days_ok(text: str, want: list[int] | None) -> bool:
    from . import tiers
    runs = [r for r in tiers._day_runs(text) if r[2] is not None and not r[3] and not day_excluded(text, r[0])]
    if not runs:
        return False
    got = set().union(*[r[2] for r in runs])
    return got == set(want or range(7))


def locate(row: dict, quote: str | None, text: str, tags: dict | None = None, hints: dict | None = None,
           venue: dict | None = None) -> list[dict]:
    """Per-field spans for one stored row on the page text it was read from (verify.page_text). Each row of the
    result: {field, ord, value, exact, prefix, suffix, start, end, how, agrees}. A field the row has but the page
    does not state near the quote is kept with how 'none' (so "not located" is a fact, not a gap). hints: an
    extractor's own per-field quotes {field: [text, ...]}, accepted only where the page holds them and they state the
    stored value (how 'model'). Pure."""
    from . import rank, tiers, verify
    t = verify._fold(visible(text))
    q = verify._fold(quote or "")
    span = tiers._quote_span(t, q) if t and q else None
    qs, qe = span if span else (None, None)
    lo, hi = (max(0, qs - BEFORE), min(len(t), qe + AFTER)) if span else (0, 0)
    region = t[lo:hi]
    out: list[dict] = []
    hint = {k: [verify._fold(x) for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]
            for k, v in (hints or {}).items()}

    def hinted(field: str, ok) -> tuple[int, int] | None:
        """An extractor's quote for this field: on the page, stating the stored value; nearest the quote."""
        best = None
        for h in hint.get(field) or []:
            if len(h) < 2 or not ok(h):
                continue
            cands = [(m.start(), m.end()) for m in re.finditer(re.escape(h), t)]
            got = _near(cands, qs, qe)
            if got and (best is None or _near([best, got], qs, qe) == got):
                best = got
        return best

    def add(field: str, value, found: tuple[int, int] | None, how: str | None = None, agrees: bool = True,
            ordn: int | None = None):
        rec = {"field": field, "ord": ordn if ordn is not None else sum(1 for r in out if r["field"] == field),
               "value": value if isinstance(value, str) or value is None else json.dumps(value)}
        if found:
            rec.update(_sel(t, *found), how=how or _how(found, qs, qe), agrees=int(bool(agrees)))
        else:
            rec.update(exact=None, prefix=None, suffix=None, start=None, end=None, how="none", agrees=0)
        out.append(rec)

    # ---- price(s): every stated price, and a percent or "half" the title names
    prices = [p for p in verify._prices({"items": row.get("items"), "price": row.get("price"), "title": row.get("title")})]
    for p in prices[:MAX_ITEMS]:
        rx = _price_rx(p)
        cands = [(lo + m.start(), lo + m.end()) for m in rx.finditer(region)]
        h = hinted("price", lambda s, rx=rx: bool(rx.search(s)))
        add("price", f"{p:g}", h or _near(cands, qs, qe), "model" if h else None)
    for m in re.finditer(r"(\d{1,2})\s?% off|\bhalf[- ](?:off|price)", verify._fold(row.get("title") or "")):
        rx = re.compile(rf"\b{m.group(1)}\s?%" if m.group(1) else r"\bhalf[\s-]?(?:off|price)|\b1/2[\s-]?(?:off|price)")
        cands = [(lo + x.start(), lo + x.end()) for x in rx.finditer(region)]
        add("price", f"{m.group(1)}%" if m.group(1) else "50%", _near(cands, qs, qe))
    # ---- item(s): each stored item's name (the title when it lists none)
    items = [str(i.get("name") or "") for i in verify._items(row)][:MAX_ITEMS] or []
    for name in items:
        rx, _whole = _item_rx(name)
        if rx is None:
            continue
        cands = [(lo + m.start(), lo + m.end()) for m in rx.finditer(region)]
        h = hinted("item", lambda s, rx=rx: bool(rx.search(s)))
        add("item", name, h or _near(cands, qs, qe), "model" if h else None)
    # ---- days and hours
    basis = set((tags or {}).get("basis") or [])
    days = _days_of(row)
    if "days_unstated" not in basis or days:
        runs = [r for r in tiers._day_runs(region) if r[2] is not None and not r[3] and not day_excluded(region, r[0])]
        agree = [(lo + r[0], lo + r[1]) for r in runs if r[2] == set(days or range(7))]
        h = hinted("days", lambda s: _days_ok(s, days))
        found = h or _near(agree, qs, qe)
        add("days", oh_days(days), found, "model" if h else None, agrees=bool(found))
    st, en = rank._hm(row.get("start_time")), rank._hm(row.get("end_time"))
    if st is not None or en is not None or "hours_unstated" not in basis:
        cands = []
        if st is not None:
            cands = [(lo + s, lo + e) for s, e, a, b in tiers._spans(region)
                     if a == st and (b is None or en is None or b % 1440 == en % 1440)]
        elif en is not None:
            until = re.compile(r"\b(?:until|till|til)\s?" + rank._TS_T + r"(?![\w%])", re.I)
            cands = [(lo + m.start(), lo + m.end()) for m in until.finditer(region)
                     if rank._ts_min(*m.groups()) is not None and rank._ts_min(*m.groups()) % 1440 == en % 1440]
        else:
            cands = [(lo + m.start(), lo + m.end()) for m in rank._TS_ALLDAY.finditer(region)]
        h = hinted("hours", lambda s: _sched_ok(s, st, en))
        add("hours", opening_hours(days, row.get("start_time"), row.get("end_time")), h or _near(cands, qs, qe),
            "model" if h else None)
    # ---- conditions and audience (the row's gates)
    for g in sorted(set((tags or {}).get("gate") or [])):
        rx = GATE_WORDS.get(g)
        cands = [(lo + m.start(), lo + m.end()) for m in re.finditer(rx, region)] if rx else []
        add("conditions", g, _near(cands, qs, qe))
    # ---- venue: our id with its map aliases; the venue's name where the page prints it
    if venue:
        name = verify._fold(venue.get("name") or "")
        aliases = {k: v for k, v in (venue.get("_aliases") or {}).items() if v}
        m = re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", t) if len(name) >= 3 else None
        add("venue", {"venue_id": venue.get("venue_id"), **aliases}, (m.start(), m.end()) if m else None,
            "page" if m else None)
    return out


def venue_aliases(con, venue_id: str) -> dict:
    """{osm: 'node/123', overture: '<GERS id>'} for a venue: its own id when that is an OSM element, the Overture
    record id venue_facts holds."""
    out = {}
    if re.match(r"^(?:node|way|relation)/\d+$", venue_id or ""):
        out["osm"] = venue_id
    r = con.execute("SELECT ref FROM venue_facts WHERE venue_id=? AND layer='overture' AND ref IS NOT NULL LIMIT 1",
                    (venue_id,)).fetchone()
    if r and r[0]:
        out["overture"] = r[0]
    return out


# ------------------------------------------------------------------------------------------------ storage
COLS = ("deal_id", "field", "ord", "value", "exact", "prefix", "suffix", "pos_start", "pos_end", "how", "agrees", "url",
        "page_hash", "fetched_at", "extractor", "locator_v", "at", "checked_at")


def write_fields(con, did: str, fields: list[dict], url: str, page_hash: str, fetched_at: str | None,
                 extractor: str | None, at: str) -> int:
    """Replace one deal's v2 evidence. Caller commits."""
    old = [r[0] for r in con.execute("SELECT DISTINCT page_hash FROM deal_field WHERE deal_id=?", (did,))]
    con.execute("DELETE FROM deal_field WHERE deal_id=?", (did,))
    con.executemany(f"INSERT INTO deal_field ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                    [(did, f["field"], f["ord"], f.get("value"), f.get("exact"), f.get("prefix"), f.get("suffix"),
                      f.get("start"), f.get("end"), f["how"], int(bool(f.get("agrees"))), url, page_hash, fetched_at,
                      extractor, LOCATOR_V, at, fetched_at) for f in fields])
    drop_unreferenced(con, [h for h in old if h != page_hash])
    return len(fields)


def decisions_for(con, deal_ids, limit: int = 6) -> dict[str, list[dict]]:
    """(schema 14, review of #68) the refresh decisions each row rests on and the pages kept with them (decision_page):
    per row, newest first, {at, kind, url, role, page_hash, chars}; the text itself is snapshot_text(page_hash).
    Empty on a store before schema 14. Reads only."""
    out: dict[str, list[dict]] = {}
    ids = list(deal_ids)
    try:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in con.execute(f"SELECT deal_id, at, kind, url, role, hash, chars FROM decision_page WHERE deal_id IN "
                                 f"({','.join('?' * len(chunk))}) ORDER BY deal_id, at DESC", chunk):
                lst = out.setdefault(r[0], [])
                if len(lst) < limit:
                    lst.append({"at": r[1], "kind": r[2], "url": r[3], "role": r[4], "page_hash": r[5], "chars": r[6]})
    except Exception:  # noqa: BLE001 - no decision_page table (schema < 14)
        return {}
    return out


def fields_for(con, deal_ids) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    ids = list(deal_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in con.execute(f"SELECT * FROM deal_field WHERE deal_id IN ({','.join('?' * len(chunk))}) "
                             "ORDER BY deal_id, field, ord", chunk):
            out.setdefault(r["deal_id"], []).append(dict(r))
    return out


# ------------------------------------------------------------------------------------------------ refresh check
def check_fields(fields: list[dict] | None, text: str) -> str | None:
    """The refresh's per-field check (rows with v2 evidence only): None when every located field's own span is still
    on the page as read now (its exact text with its prefix or its suffix, in the page's spelling or in
    refresh.canon's), else '<field>:<exact>' for the first that is not. Fields not located (how 'none') or whose span
    did not state the stored value are not checked. A changed price, item, day or hour is a miss; so is a reworded
    one (a miss only sends the deal to the verdict on its second read, which keeps a reworded offer: measured in
    docs/DECISIONS.md "Evidence record v2"). Pure."""
    from . import refresh, verify
    t = verify._fold(visible(text))
    ct = None
    for f in sorted(fields or [], key=lambda x: FIELDS.index(x["field"]) if x["field"] in FIELDS else 99):
        if f["field"] == "venue" or f.get("how") == "none" or not f.get("agrees") or not f.get("exact"):
            continue
        if _found_at(f, t) is not None:
            continue
        ct = ct if ct is not None else refresh.canon(t)
        cf = dict(f, exact=refresh.canon(f["exact"]), prefix=refresh.canon(f.get("prefix") or ""),
                  suffix=refresh.canon(f.get("suffix") or ""))
        if cf["exact"] and _found_at(cf, ct) is not None:
            continue
        return f"{f['field']}:{(f.get('exact') or '')[:40]}"
    return None


def _found_at(f: dict, t: str) -> int | None:
    ex = f.get("exact") or ""
    pre, suf = (f.get("prefix") or "")[-CHECK_CTX:], (f.get("suffix") or "")[:CHECK_CTX]
    i = t.find(ex)
    while i >= 0:
        if (not pre or t[max(0, i - len(pre)):i] == pre) or (not suf or t[i + len(ex):i + len(ex) + len(suf)] == suf):
            return i
        i = t.find(ex, i + 1)
    return None


def schedule_located(fields: list[dict] | None) -> bool:
    """The row's days and its one window are each stated by a located span that agrees with the stored values (what
    the tier rule's three schedule checks ask of the quote)."""
    got = {f["field"]: f for f in fields or [] if f["field"] in ("days", "hours") and f.get("ord", 0) == 0}
    return all(k in got and got[k].get("agrees") and got[k].get("how") != "none" for k in ("days", "hours"))


def compact(fields: list[dict] | None) -> list[dict]:
    """The lineage a caller sees with fields=full: per located field its value, exact text, page and read time."""
    out = []
    for f in fields or []:
        if f.get("how") == "none":
            out.append({"field": f["field"], "value": f.get("value"), "located": False})
            continue
        out.append({"field": f["field"], "value": f.get("value"), "exact": (f.get("exact") or "")[:120],
                    "prefix": (f.get("prefix") or "")[-CTX:], "suffix": (f.get("suffix") or "")[:CTX],
                    "agrees": bool(f.get("agrees")), "how": f.get("how"), "url": f.get("url"),
                    "page_hash": f.get("page_hash"), "read_at": f.get("fetched_at"), "extractor": f.get("extractor")})
    return out
