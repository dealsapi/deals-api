"""Row check: every NEW row a site read writes is checked as stored before it serves (2026-12-09; docs/DECISIONS.md
"Row check for new rows"). Switch ATLAS_ROW_CHECK, default ON since 2026-12-10 (=0 turns it off; DECISIONS "Row check
on by default"). `jobs row-check`.

Why: rows from newly read pages were 50-60% right when read blind (board #615 / #621: `jobs rescreen --reread` about
18 of 30, ATLAS_SOLO_BRANCH 11 of 20), and the wrong ones were scope and term errors on correctly chosen pages: drinks
priced for a paint-and-sip class's ticket holders, an events page read as a happy hour, days the text does not give,
plain or kids' menu prices, another branch's page. #211's independent checker (atlas/unit_check.py: its own prompt,
its own model) judges exactly those questions; this module puts it in front of serving for the paths that read new
pages, without the rest of the unit pipeline.

How:
  stage    (switch on) every row the write point CREATES, on any path (the screen, the rescreen and `jobs rescreen
           --reread` inside `staged()`, which settles them when the read is done; the morning's refresh, page-set
           reader, rolling reader, watch and catch-up outside it, settled by the morning's `row-check` step) (writer.write_local status `created`) gets a pending mark: hold not_deal (holds.py; was meta hold_not_deal:<id>) with class
           `row_check_pending`, by `row-check` (doubt.py `not_a_deal`: stored, never served). A rewrite of an existing
           row is not staged: only new rows are new risk. A crash leaves the row held.
  unit     the row's own evidence quotes located in the stored text of the page it cites (page_store), the block
           around them with the page's title, the hours line above the block and its fine print: the TEXT the
           checker reads. No fetch.
  check    unit_check.check on the row AS STORED (unit_check.stored_listing: days or hours it lacks are "not listed"),
           code facts first (every price, day word and hour in the text), then one `claude -p` call on the
           subscription. pass = stated, a deal under the owner's rules, prices / days / hours right, no condition left
           out.
  settle   pass: the pending mark this module wrote is removed (the row serves on the write point's other rules);
           fail: the mark becomes class `row_check` with the checker's reason, held until the adjudicator (atlas/adjudicate.py,
           2026-12-11: no human step) serves or drops it with a second, independent reader (or an
           owner restore lifts it: doubt._restored_after); no verdict (a failed call, a usage limit, no stored page
           text): the row stays pending, and a later `jobs row-check --pending` settles it.
  unplaced (2026-12-22) a pending row whose quote is in no stored text of its page can never be judged. The full job asks
           the next refresh to read that page again, REREADS times at most; a row still unplaced after that, or whose
           page refuses us, is retired unjudged (logged in deal_change; the pending mark stays, so it is held if a
           later read stores it again).

Owner rules kept: a hold this module did not write is never touched (only `row_check_pending` marks by `row-check`
are lifted, and only on a pass); a failed row is released only by the adjudicator's two readers agreeing; nothing
is deleted.

    unit_for(con, did) -> dict | None            the TEXT around the row's quotes (reads only)
    check_row(con, did, asker=None) -> dict      {verdict: pass|fail|none, reason, class, ...} (reads; model call)
    staged() context manager / stage(con, did)   the pending mark (writer.write_local calls stage)
    settle(con, ids, asker=None) -> dict         check and settle staged rows (writes meta; commits)
    settle_unplaced(con) -> dict                 re-read or retire the rows no check can judge (no fetch; commits)
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from ..switches import switch as _switch

SOURCE = "row-check"
PENDING = "row_check_pending"
FAILED = "row_check"
BESIDE = "re-check: its page may be another place's"
MOVED = "its terms changed: held until its check passes"
CLASSES = (PENDING, FAILED)
BEFORE = 3000          # characters of the page kept above a row's first quote
AFTER = 6000           # ... and below its last (an item list runs on below the quote)
BLOCK_MAX = 12000      # (2026-12-22, was 700 / 1400 / 4000) the heading or hours of a held good row often stood outside the block
CITED_BEFORE, CITED_AFTER, CITED_MAX = 1000, 3000, 2     # the same for each other page the row cites, and how many
BATCH = 50             # rows a paid re-check settles before it commits
SUMMARY_MAX = 300      # what an answer shows of a summary (search.shape)
PLAIN_MAX = 5.0       # owner rule: a plain menu price under $5 stays a deal

_lock = threading.Lock()
_STAGE = {"depth": 0, "ids": []}


def on() -> bool:
    """New rows are staged and checked (default on since 2026-12-10: ATLAS_ROW_CHECK=0 turns it off)."""
    return _switch("ATLAS_ROW_CHECK", default=True)


# ------------------------------------------------------------------------------------------------ staging
@contextlib.contextmanager
def staged():
    """Inside: every row the write point creates is staged (held pending its check). Yields the list the staged ids
    are collected in. Nests; a no-op list when the switch is off."""
    if not on():
        yield []
        return
    with _lock:
        _STAGE["depth"] += 1
        if _STAGE["depth"] == 1:
            _STAGE["ids"] = []
        ids = _STAGE["ids"]
    try:
        yield ids
    finally:
        with _lock:
            _STAGE["depth"] -= 1


def take(con, ids: list[str]) -> list[str]:
    """The staged ids this read settles, removed from the shared list, so overlapping reads check each row once
    (2026-12-21: 9,547 checks for 4,840 rows). A row another read has not committed yet is left for that read."""
    with _lock:
        seen = list(dict.fromkeys(ids))
    ready = {d for d in seen if (_mark_of(con, d) or {}).get("class") == PENDING}
    with _lock:
        mine = [d for d in dict.fromkeys(ids) if d in ready]
        ids[:] = [d for d in ids if d not in ready]
    return mine


def staging() -> bool:
    return _STAGE["depth"] > 0


def stage(con, did: str, why: str = "new row: held until its check passes") -> bool:
    """writer.write_local's rules, with the switch on (or inside `staged()`): the pending mark
    (unless the write point's own rules already hold it as a non-deal, or an owner decision is on file). Inside
    `staged()` the id is also collected for that run's settle; outside, it waits for `jobs row-check` (the morning's
    step). Caller commits. Returns whether marked."""
    from . import not_deal
    if not did or not (staging() or on()):
        return False
    m = _mark_of(con, did)
    if m is not None and not (why == MOVED and _cleared(con, did, m)):
        return False                     # the write point classed it: held already, nothing to check
    if not_deal._owner_decided(con, [did]):
        return False
    not_deal._mark(con, did, {"class": PENDING, "why": why}, SOURCE)
    if staging():
        with _lock:
            _STAGE["ids"].append(did)
    return True


def _mark_of(con, did: str) -> dict | None:
    from . import not_deal
    from . import holds
    v = holds.get(con, not_deal.HOLD_KEY, did)          # (plan PR 21) the typed hold table
    if v is None:
        return None
    try:
        return json.loads(v) or {}
    except (TypeError, ValueError):
        return {}


def pending(con) -> list[str]:
    """Rows still staged (pending mark by row-check), active. Reads only."""
    from . import not_deal
    from . import holds
    out = []
    for did, v in sorted(holds.every(con, not_deal.HOLD_KEY).items()):
        try:
            m = json.loads(v) or {}
        except (TypeError, ValueError):
            continue
        if m.get("by") == SOURCE and m.get("class") == PENDING:
            if con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone():
                out.append(did)
    return out


# ------------------------------------------------------------------------------------------------ the unit
def _find(page: str, q: str) -> tuple[int, int]:
    """Where a stored quote (folded) stands in the folded page: (start, end) or (-1, -1). Tries the whole quote,
    then its first 60 / 30 characters, then its last 40."""
    from . import page_set as P
    f = P._fold(q)
    if not f:
        return -1, -1
    for probe in (f, f[:60], f[:30]):
        i = page.find(probe) if len(probe) >= 12 else -1
        if i >= 0:
            return i, i + len(f) if probe == f else i + len(probe)
    tail = f[-40:]
    i = page.find(tail) if len(tail) >= 12 else -1
    return (i, i + len(tail)) if i >= 0 else _find_loose(page, f)


def _find_loose(page: str, f: str) -> tuple[int, int]:
    """(2026-12-22) The quotes the plain search above cannot place although the page holds them (198 of the 344 rows no
    check could judge): under 12 characters ("$5 burgers"; it must stand on the page once, or its place is a guess),
    punctuated or spaced otherwise than the page's text, or a heading joined to a line further down ("saturday $7
    pretzels and beer cheese!": its longest ending of whole words, at least half of it). Only the place is loose: the
    checker still reads the page there and judges every price, day and hour."""
    from . import verify
    if len(f) < 12:
        hits = [m.span() for m in re.finditer(rf"(?<![\w$.]){re.escape(f)}(?!\w|\.\d)", page)]
        return hits[0] if len(hits) == 1 and re.search(r"[a-z]{3}", f) else (-1, -1)
    at = [i for i, c in enumerate(page) if verify._tight(c)]     # the tight page's characters, by place in the page
    tight = "".join(page[i] for i in at)

    def place(q: str) -> tuple[int, int]:
        t = verify._tight(q)
        i = tight.find(t) if len(t) >= 10 else -1
        while i >= 0:
            a, b = at[i], at[i + len(t) - 1] + 1
            if not (t[-1].isdigit() and re.match(r"[.,]?\d", page[b:b + 2]) or t[0].isdigit() and page[a - 1:a].isdigit()):
                return a, b                      # "$5" is not the "$5" of "$50" or "$5.50"
            i = tight.find(t, i + 1)
        return -1, -1
    words = f.split(" ")
    for n in range(len(words)):
        rest = " ".join(words[n:])
        if len(rest) < 12 or 2 * len(rest) < len(f):
            break
        got = place(rest)
        if got[0] >= 0:
            return got
    return -1, -1


def unit_for(con, did: str) -> dict | None:
    """The TEXT the checker reads for a stored row: the stored page text of the url its evidence cites, cut around
    every quote found there ({body, breadcrumb, hours, footnotes, url}; cited: [(url, text)] of its other pages). None when no evidence quote stands in a
    stored page text. Reads only."""
    from . import evidence_units as E, page_set as P, page_store
    ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=? ORDER BY page_confirmed DESC", (did,)).fetchall()
    first: dict | None = None
    for url in dict.fromkeys(u for u, _q in ev):
        text = None
        try:
            text, _h = page_store.stored_text(con, url)
        except Exception:  # noqa: BLE001 - no page store: try the page-set reader
            text = None
        if not text:
            try:
                text, _h = P.stored_text(con, url)
            except Exception:  # noqa: BLE001
                text = None
        if not text:
            continue
        page = P._fold(text)
        spans = [s for s in (_find(page, q) for u, q in ev if u == url and q) if s[0] >= 0]
        if not spans:
            continue
        a = min(s[0] for s in spans)
        b = max(s[1] for s in spans)
        if first:            # (2026-12-22) the home page gives the times, the menu page the prices: 10 of 17 good rows held
            cut = page[E._word_left(page, max(0, a - CITED_BEFORE)):E._word_right(page, min(len(page), b + CITED_AFTER))]
            if len(first["cited"]) < CITED_MAX and cut not in first["page"] and cut not in [t for _u, t in first["cited"]]:
                first["cited"].append((url, cut[:CITED_BEFORE + CITED_AFTER]))
            continue
        lo = E._word_left(page, max(0, a - BEFORE))
        hi = E._word_right(page, min(len(page), b + AFTER))
        if hi - lo > BLOCK_MAX:          # quotes far apart: the first quote's block and the last one's
            hi1 = E._word_right(page, min(len(page), a + BLOCK_MAX // 2))
            lo2 = E._word_left(page, max(hi1, b - BLOCK_MAX // 2))
            body = page[lo:hi1] + " ... " + page[lo2:hi]
        else:
            body = page[lo:hi]
        # (2026-12-21) a row stored for the dates its page lists it under: the entries of its later dates, which a
        # week's list prints far below the first (3 of 28 such rows failed for a date outside the block)
        from . import one_day
        for s, e in one_day.entries(con, did, [q for u, q in ev if u == url], page)[:7]:
            if e > hi or s < lo:
                body += " ... " + page[s:min(e, s + 900)]
        # (2026-12-22: 160, not 70: "larosa's pleasant ridge-highland ave is now open at ..." cut short read as that branch's page)
        crumb = [x for x in (E.title_of(page, 160), E.path_words(url)) if x]
        first = {"url": url, "body": body, "breadcrumb": crumb, "hours": E.hours_near(page, lo, hi), "cited": [],
                 "footnotes": E.footnotes_of(page, lo, hi), "page_type": E.page_type(url, text), "page": page}
    return first


# ------------------------------------------------------------------------------------------------ the check
def _words(s: str) -> list[str]:
    ws = [w for w in re.findall(r"[a-z]+|\d+", s.lower()) if (len(w) > 2 or w.isdigit()) and w != "only"]
    return [w[:3] if re.fullmatch(r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:days?)?", w) else w for w in ws]


def _page(url: str | None) -> str:
    return re.sub(r"^https?://(www\.)?", "", (url or "").lower()).split("#")[0].rstrip("/")


def _elsewhere(con, did: str, url: str | None) -> str | None:
    """(2026-12-22) Why another row of this venue on the same page failed as another place's. Each row was judged alone:
    203 served rows stood on a page whose other rows had been refused as another branch's. Reads only."""
    for u, v in con.execute(
            "SELECT e.url, m.v FROM deals d JOIN evidence e USING(deal_id) JOIN meta m ON m.k='row_check:'||d.deal_id "
            "WHERE d.venue_id=(SELECT venue_id FROM deals WHERE deal_id=?1) AND d.deal_id<>?1 AND d.status='active' AND "
            "json_valid(m.v) AND json_extract(m.v,'$.verdict')='fail' AND json_extract(m.v,'$.class')='other_location'",
            (did,)):
        if _page(u) == _page(url):
            return str(json.loads(v).get("reason") or "").split(" (", 1)[-1].rstrip(")")[:250]
    return None


def beside_elsewhere(con, new: bool = False) -> list[str]:
    """The rows no hold keeps back that stand on a page another row of their venue was refused on as another place's, and
    whose own check was not told so: each is read once more with that finding. new: only where the refusal is from the
    current check (it says `told`); the older ones are `--recheck-elsewhere`'s. Reads only."""
    from . import not_deal
    got = {r[0] for r in con.execute(
        "SELECT DISTINCT o.deal_id FROM meta m JOIN deals d ON d.deal_id=substr(m.k, 11) JOIN deals o ON "
        "o.venue_id=d.venue_id AND o.deal_id<>d.deal_id AND o.status='active' LEFT JOIN meta p ON "
        "p.k='row_check:'||o.deal_id AND json_valid(p.v) WHERE m.k LIKE 'row_check:%' AND d.status='active' AND "
        "json_valid(m.v) AND json_extract(m.v,'$.verdict')='fail' AND json_extract(m.v,'$.class')='other_location' AND "
        "(?=0 OR json_type(m.v,'$.told') IS NOT NULL) AND COALESCE(json_extract(p.v,'$.told'),0)=0", (int(new),))}
    got -= not_deal._owner_decided(con, sorted(got))
    out = []
    for did in sorted(got):
        if _mark_of(con, did) is None and _elsewhere(con, did, (unit_for(con, did) or {}).get("url")):
            out.append(did)              # (on the page its own check reads)
    return out


def _new_limits(listing: dict, unit: dict, limits: str) -> str:
    """Those of these limits the listing does not show yet and can print: conditions.py reads them as limits, their figures
    and words are the page's own, and an answer has room for them. Pure."""
    from . import conditions, unit_check
    page, shown = (set(_words(t)) for t in (unit_check.unit_words(unit), str(listing.get("conditions") or "")))
    out: list[str] = []
    for c in (x.strip(" .") for x in limits.split(";")):
        ws = _words(c)
        if ws and not shown.issuperset(ws) and conditions.note_of(f"({c})") and sum(w in page for w in ws) >= 0.8 * len(ws) \
                and not any(w.isdigit() and w not in page for w in ws) and \
                len(conditions.with_note(listing, "; ".join([*out, c]))["summary"]) <= SUMMARY_MAX:
            out.append(c)
    return "; ".join(out)


def check_row(con, did: str, asker=None, model: str | None = None) -> dict:
    """The stored row against the TEXT of its page: {verdict: pass | fail | none, reason, class, facts, by}. none: no
    stored page text holds its quotes, or the model gave no answer (usage_limit set on a usage limit). Reads only
    (one model call, unless the code facts already fail). A pass may carry `add`, limits of the page the row leaves out,
    and `remove`, words of its condition that belong to another offer: settle writes both."""
    from . import unit_check, venues
    listing = unit_check.stored_listing(con, did)
    if listing is None:
        return {"verdict": "none", "reason": "no such row", "class": None}
    return {**_check(con, did, listing, asker, model), "sig": _sig(listing)}


def _sig(listing: dict) -> str:
    """The row as a verdict judged it (its fields, not the check's wording of them): another one means the row was
    corrected since. Pure."""
    keys = ("title", "summary", "items", "windows", "headline", "valid_from", "valid_to", "channel", "code")
    return hashlib.sha1(json.dumps([listing.get(k) for k in keys], sort_keys=True, default=str).encode()).hexdigest()[:12]


def _check(con, did: str, listing: dict, asker, model: str | None) -> dict:
    from . import unit_check, venues
    if not priced(listing):
        # QUESTIONS_v2 case 2: a row must carry the price or discount that makes the offer ("burger monday: smash
        # burger special", "happy hour nigiri, Fri and Sat" with no price): no model call
        return {"verdict": "fail", "reason": UNPRICED, "class": None,
                "facts": ["no_price_or_discount"], "by": "row-check:code"}
    unit = unit_for(con, did)
    if unit is None:
        return {"verdict": "none", "reason": "no stored page text holds the row's quotes", "class": None}
    v = con.execute("SELECT v.name, v.addr FROM deals d JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                    (did,)).fetchone()
    venue = {"name": v[0] if v else None, "addr": v[1] if v else None}
    unit["elsewhere"] = _elsewhere(con, did, unit.get("url"))
    if unit["elsewhere"]:                # a page that prints this venue's address too may be every branch's
        num = re.match(r"\s*(\d+)\s", venue["addr"] or "")
        unit["own_address"] = [unit["page"][max(0, m.start() - 120):m.end() + 60] for m in
                               re.finditer(rf"\b{num[1]}\s", unit["page"])
                               if venues.street_on_page(venue["addr"], unit["page"][m.start():m.end() + 60])][:2] if num else []
    out = unit_check.check(venue, unit, listing, model=model, asker=asker)
    out["told"] = bool(unit["elsewhere"])
    out["url"] = unit.get("url")
    ans = out.get("answer")
    if isinstance(ans, dict):
        out["add"] = _new_limits(listing, unit, ans.get("missing_condition") or "")
        out["remove"] = ans.get("foreign_condition")
        out["add"], hidden = _groups(con, did, listing, unit, ans.get("missing_condition"), out["add"], out["remove"])
    if out.get("verdict") == "fail" and isinstance(ans, dict) and ans.get("class") == "menu_price" and \
            cheap(listing):
        # owner rule (2026-12-06): a plain menu price under $5 stays a deal; only the class is lifted, every other
        # objection (prices, days, hours, a condition left out) still fails the row
        v, why = unit_check.judge(dict(ans, **{"class": "deal", "real": True}))
        out.update(verdict=v, reason=why if v == "fail" else "ok (menu price under $5: a deal by the owner's rule)",
                   **{"class": "deal_under_5"})
    if out.get("verdict") == "pass" and isinstance(ans, dict) and _ALL_DAY.search(str(listing.get("title"))) and \
            _CLOCK.search(ans.get("missing_condition") or ""):
        # left-out hours are no error, but this title states "all day" where the text keeps the offer to hours
        out.update(verdict="fail", reason=f"hours do not match the text (all day, but {ans['missing_condition']})")
    if out.get("verdict") == "pass" and isinstance(ans, dict) and hidden:
        out.update(verdict="fail", reason=f"does not say who can get it: {', '.join(hidden)}")
    return out


def _groups(con, did: str, listing: dict, unit: dict, limits: str | None, add: str, remove: str | None) -> tuple[str, list[str]]:
    """(the limits to add, with every group these limits keep the offer to; the groups no answer would show even so).
    Owner's rule, 2026-12-22: a deal the reader cannot get on arrival is wrong unless we say who can."""
    from . import conditions, unit_check
    row = conditions.without_note(listing, remove) if remove else listing
    quotes = conditions._quotes(con, [did]).get(did, [])

    def hidden(note):
        shown = conditions.shown_groups(conditions.with_note(row, note) if note else row, quotes)
        return [a for a in conditions.groups_in(limits) if conditions.AUDIENCE_NAMES[a] not in shown]
    page = conditions.groups_in(unit_check.unit_words(unit), page=True)
    lost = hidden(add)
    if any(a in page for a in lost):         # all of them: an "only" that names some shuts out the others
        known = [a for a in conditions.groups_in(limits) if a in page or a not in lost]
        add = "; ".join(x for x in (conditions.groups_note(known), add) if x)
    return add, [conditions.AUDIENCE_NAMES[a] for a in hidden(add)]


_ALL_DAY = re.compile(r"\ball[- ]day\b", re.I)
_CLOCK = re.compile(r"\d\s*(?:am|pm|a\.m|p\.m)\b", re.I)


_SAVING = re.compile(r"[$£€]\s?\d|\d\s?%|\b\d+(?:\.\d\d)?\s?(?:¢|cents?)\b|\boff\b|\bfree\b|\bhalf\b|\b1/2[- ]price|\bbogo\b|"
                     r"\bbuy[- ](?:one|1|two|2)\b|\b(?:2|two|3|three) for\b|\bcomplimentary\b|\bon the house\b|"
                     r"\bon us\b|\bdiscount|\bfor the price of\b|\b4 for 3\b|"
                     r"\b(?:2|two)(?:[- ]?(?:for|x)[- ]?|-4-)(?:1|one)s?\b", re.I)


def priced(listing: dict) -> bool:
    """The stored row carries a price, a discount or a freebie: an item price, or saving words in its title or
    summary. Pure."""
    if any(isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] >= 0
           for i in listing.get("items") or []):
        return True
    return bool(_SAVING.search(" ".join(str(listing.get(k) or "") for k in ("title", "summary"))))


def cheap(listing: dict) -> bool:
    """Every stated price of the row is under PLAIN_MAX (and there is one). Pure."""
    ps = [float(i["price"]) for i in listing.get("items") or []
          if isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    return bool(ps) and max(ps) < PLAIN_MAX


def _terms(con, did: str) -> dict:
    """The row's terms for the change log, with its summary: the only field a limit is written in."""
    from . import writer
    return {**writer.terms_of(con, did), "summary": con.execute("SELECT summary FROM deals WHERE deal_id=?", (did,)).fetchone()[0]}


def _limits(con, did: str, add: str | None, remove: str | None) -> None:
    """Write the limits the check found missing, and take out those of another offer. Caller commits."""
    from . import conditions, windows, writer
    r = dict(con.execute("SELECT title, summary FROM deals WHERE deal_id=?", (did,)).fetchone())
    new = conditions.without_note(r, remove) if remove else r
    new = conditions.with_note(new, add) if add else new
    if new["summary"] != r["summary"]:
        was = _terms(con, did)
        windows.set_row(con, did, {"summary": new["summary"]})
        conditions.write_conditions(con, did)
        writer.log_change(con, did, "repaired", SOURCE, was, _terms(con, did),
                          reason=f"limits of the page: added {str(add or None)[:100]}, removed {str(remove or None)[:100]}")


RETRY_PAUSE_S = 300  # before the one more try after a run of model failures


def settle(con, ids: list[str] | None = None, asker=None, model: str | None = None, workers: int | None = None,
           dry_run: bool = False, shown: dict | None = None) -> dict:
    """Check staged rows (ids, else every pending row) and settle each (module doc). Stops starting new checks at the
    first usage-limit or login error, or after repeated model failures (modelpool.Guard): `stopped` says why, `not_run`
    counts the rows no check was started for, which stay pending as they were. After repeated failures alone it waits
    RETRY_PAUSE_S and tries the rows without an answer once more. A row the store cannot be read for gets no verdict.
    dry_run: check and report, write nothing. shown: the ids are served rows (check_served), {id: its _sig when the batch
    began}: one is held only when it fails, and left as it was when there is no verdict, or it changed or the owner
    decided on it since then. Commits unless dry_run."""
    from . import holds, modelpool, not_deal, store, unit_check
    ids = list(dict.fromkeys(ids if ids is not None else pending(con)))
    res = {"checked": 0, "pass": 0, "fail": 0, "kept": 0, "none": 0, "not_run": 0, "rows": [], "stopped": None}
    todo = []
    for did in ids:
        m = _mark_of(con, did)
        if not dry_run and not shown and not (m and m.get("by") == SOURCE and m.get("class") == PENDING):
            continue                     # not (or no longer) staged by this module: not ours to settle
        todo.append(did)
    def unanswered(c):       # the model was asked and gave no verdict
        return c.get("answer") is None and c.get("verdict") == "none" and bool(c.get("by"))

    def run(dids):
        guard = modelpool.Guard()

        def one(did):
            try:
                got = check_row(store.connect(), did, asker=asker, model=model)   # store.connect: one per thread
            except sqlite3.Error as e:
                return {"verdict": "none", "reason": f"the store could not be read: {e}", "class": None}
            if got.get("answer") is not None:
                guard.ok()
            elif unanswered(got):
                guard.fail("usage_limit" if got.get("usage_limit") else str(got.get("reason")))
            return got

        out = modelpool.map_calls(one, dids, workers or modelpool.WORKERS, guard)
        for c in out:
            if isinstance(c, Exception):
                raise c
        return out, guard

    got, guard = run(todo)
    if guard.passing:
        left = [i for i, c in enumerate(got) if c is None or unanswered(c)]
        if left:
            print(f"row check: {guard.stopped}; {len(left)} rows tried once more in {RETRY_PAUSE_S} s",
                  file=sys.stderr, flush=True)
            time.sleep(RETRY_PAUSE_S)
            again, guard = run([todo[i] for i in left])
            for i, c in zip(left, again):
                got[i] = c if c is not None else got[i]
    res["stopped"] = "usage_limit" if any(c and c.get("usage_limit") for c in got) else guard.stopped
    now = store.now_iso()
    for did, c in zip(todo, got):
        if not dry_run and (c is None or unanswered(c)) and (_mark_of(con, did) or {}).get("why") == MOVED:
            holds.drop(con, not_deal.HOLD_KEY, did)      # it passed before: shown until the model can be asked (moved())
            con.execute("INSERT INTO meta VALUES (?, '{\"moved\": 1}') ON CONFLICT(k) DO UPDATE SET v=json_set(v, '$.moved', 1)",
                        (f"row_check:{did}",))
        if c is None:
            res["not_run"] += 1
            if not dry_run and (_mark_of(con, did) or {}).get("why") == BESIDE:      # shown until asked, and asked next time
                holds.drop(con, not_deal.HOLD_KEY, did)
            continue
        res["checked"] += 1
        v = c.get("verdict") or "none"
        m = _mark_of(con, did)
        # a shown row read again only for its neighbour's sake comes down only as another place's (3 good ones did not)
        if v in ("fail", "none") and m and m.get("why") == BESIDE and c.get("class") != "other_location":
            v = "kept"
        res[v] = res.get(v, 0) + 1
        res["rows"].append({"deal_id": did, "verdict": v, "class": c.get("class"),
                            "reason": str(c.get("reason") or "")[:240]})
        if dry_run:
            continue
        if shown:
            if v == "none" or m is not None or \
                    {c.get("sig"), _sig(unit_check.stored_listing(con, did) or {})} != {shown[did]} or \
                    not_deal._owner_decided(con, [did]):
                continue
        elif not (m and m.get("by") == SOURCE and m.get("class") == PENDING):
            continue                     # changed while checking (an owner decision, a rule): left as it is
        if v == "kept":
            holds.drop(con, not_deal.HOLD_KEY, did)
            if c.get("verdict") == "fail":           # (no answer: asked again)
                was = con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone()
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                            (f"row_check:{did}", json.dumps({**(json.loads(was[0]) if was else {}), "told": True})))
            continue
        if v == "pass":
            _limits(con, did, c.get("add"), c.get("remove"))
            holds.drop(con, not_deal.HOLD_KEY, did)
        elif v == "fail":
            not_deal._mark(con, did, {"class": FAILED, "why": "row check: " + str(c.get("reason") or "")[:180]},
                           SOURCE, at=now)
        was = con.execute("SELECT v FROM meta WHERE k=? AND json_valid(v)", (f"row_check:{did}",)).fetchone()
        paid = (_paid(json.loads(was[0]) or {}) if was else []) + ([now] if c.get("answer") is not None else [])
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    (f"row_check:{did}", json.dumps({"paid": paid[-PAID_MAX:], "verdict": v, "reason": str(c.get("reason") or "")[:300],
                                                     "class": c.get("class"), "by": c.get("by"), "at": now,
                                                     "sig": c.get("sig"), "told": bool(c.get("told"))})))
    if not dry_run:
        con.commit()
    return res


REREADS = 2             # finished re-reads of its page a row gets before it is retired unjudged
REREAD_KEY = "row_reread:"


def _closed(url: str, outcome: str | None, error: str | None) -> bool:
    """The page is not to be asked for: its last read was refused or barred by robots.txt, the site opted out, or the
    refresh no longer reads it."""
    from .. import crawl_rules
    from . import watch
    st = re.search(r"HTTP (\d+)", error or "")
    return outcome == "refused" or "disallow" in (error or "") or bool(st and int(st[1]) in watch.REFUSED) or \
        (outcome == "screened_none" and error != "no_offer_stored") or crawl_rules.opted_out(url)


def settle_unplaced(con) -> dict:
    """Module doc, `unplaced`. {rows, pages_asked, waiting, retired}. No fetch, no model call. Commits."""
    from . import refresh, store, unit_check, writer
    res = {"rows": 0, "pages_asked": 0, "waiting": 0, "retired": 0}
    for did in pending(con):
        if unit_for(con, did) is not None or not priced(unit_check.stored_listing(con, did) or {}):
            continue                     # the check can judge it: not run yet, or no answer from the model
        res["rows"] += 1
        urls = list(dict.fromkeys(r[0] for r in con.execute(
            "SELECT url FROM evidence WHERE deal_id=? AND url IS NOT NULL ORDER BY page_confirmed DESC", (did,))))
        page = {u: con.execute("SELECT w.outcome, w.error, q.asked_at, q.done_at, q.asked_by FROM page_watch w "
                               "LEFT JOIN page_reread q ON q.url=w.url WHERE w.url=?", (u,)).fetchone() for u in urls}
        got = con.execute("SELECT v FROM meta WHERE k=?", (REREAD_KEY + did,)).fetchone()
        asked = json.loads(got[0]) if got else {"asks": 0, "url": None}
        q = page.get(asked["url"])
        if q and q[2] and not q[3] and not _closed(asked["url"], q[0], q[1]):
            res["waiting"] += 1          # its re-read has not been done yet
            continue
        why, url = f"its quote is on no text of its page after {asked['asks']} re-reads", None
        if asked["asks"] < REREADS:
            why = "its page cannot be read again (refused, or no longer read)"
            for u in urls:
                q = page[u]
                if q is None or _closed(u, q[0], q[1]):
                    continue
                if q[0] == "skipped" or (q[2] and not q[3]):       # resting for now, or asked for already
                    url = u
                elif refresh.request_reread(con, [u], SOURCE, "a held row's quote is in no stored text", did)["asked"]:
                    res["pages_asked"] += 1
                    url = u
                if url:
                    break
        if url:
            if page[url][0] != "skipped":
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                            (REREAD_KEY + did, json.dumps({"asks": asked["asks"] + 1, "url": url, "at": store.now_iso()})))
            res["waiting"] += 1
            continue
        for u in urls:                   # a closed page is not asked for on this row's account any more
            if page[u] and page[u][4] == SOURCE and not page[u][3] and _closed(u, page[u][0], page[u][1]):
                refresh._reread_done(con, u, "not read: the page is closed to us")
        writer.set_status(con, did, "expired", source=SOURCE, reason="never judged: " + why, url=urls[0] if urls else None)
        con.execute("DELETE FROM meta WHERE k=?", (REREAD_KEY + did,))
        res["retired"] += 1
    con.commit()
    return res


FACTS_FAIL = "not in the unit's text"
UNPRICED = "the row states no price, discount or freebie"


def facts_failed(con, since: str | None = None, reason: str = "") -> list[str]:
    """Rows this module failed on its code facts alone (meta row_check verdict fail, reason "not in the unit's text:
    ..." or UNPRICED, or only those whose reason holds the words `reason`), checked at or after `since`, still held by this
    module's failed mark and active, whose facts pass under the current code (unit_check.facts on the row as stored and its unit now: no model call). The rows a fix to the facts
    check would have let reach the model (2026-12-20: zero-padded hours such as "04:00 pm - 09:00 pm" failed every
    row of their page). Reads only."""
    from . import unit_check
    out = []
    for k, v in con.execute("SELECT k, v FROM meta WHERE k LIKE 'row_check:%' ORDER BY k"):
        try:
            d = json.loads(v) or {}
        except (TypeError, ValueError):
            continue
        if d.get("verdict") != "fail" or not str(d.get("reason") or "").startswith((FACTS_FAIL, UNPRICED)):
            continue
        if since and str(d.get("at") or "") < since or reason not in d["reason"]:
            continue
        did = k.split(":", 1)[1]
        m = _mark_of(con, did)
        if not (m and m.get("by") == SOURCE and m.get("class") == FAILED):
            continue                     # released, dropped or held by someone else since: not ours to redo
        if not con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone():
            continue
        listing, unit = unit_check.stored_listing(con, did), unit_for(con, did)
        if listing is None or not priced(listing) or unit is None or unit_check.facts(unit, listing):
            continue                     # still fails the facts (or no text): the verdict stands
        out.append(did)
    return out


def _failed(con):
    """(deal id, its verdict) of the active rows this module failed and still holds: not one the two readers
    (adjudicate) serve since, which is live. Reads only."""
    from . import adjudicate
    got = {}
    for did, v in con.execute("SELECT d.deal_id, m.v FROM meta m JOIN deals d ON d.deal_id=substr(m.k, 11) WHERE "
                              "m.k LIKE 'row_check:%' AND d.status='active' ORDER BY d.deal_id").fetchall():
        try:
            d = json.loads(v) or {}
        except (TypeError, ValueError):
            continue
        m = _mark_of(con, did) if d.get("verdict") == "fail" else None
        if m and m.get("by") == SOURCE and m.get("class") == FAILED:
            got[did] = (d, str(m.get("at") or ""))
    live = adjudicate.lifts_not_deal(con, {did: at for did, (_d, at) in got.items()})
    return [(did, d) for did, (d, _at) in got.items() if did not in live]


PAID_MAX, PAID_DAYS = 2, 30        # a row whose words keep changing gets at most this many model calls in this many days


def _paid(d: dict) -> list[str]:
    """When a verdict's row was sent to the model last; one of before 2026-12-22 kept only its own time. Pure."""
    return d["paid"] if "paid" in d else [str(d["at"])] if d.get("at") and str(d.get("by") or "").startswith("check:") else []


def _left(d: dict) -> bool:
    """Whether the row may be sent to the model again."""
    since = (datetime.now(timezone.utc) - timedelta(days=PAID_DAYS)).isoformat()
    return sum(at >= since for at in _paid(d)) < PAID_MAX


def _passed(con, did: str) -> dict | None:
    """The row's verdict when it is a pass."""
    r = con.execute("SELECT v FROM meta WHERE k=? AND json_valid(v)", (f"row_check:{did}",)).fetchone()
    d = json.loads(r[0]) if r else {}
    return d if d.get("verdict") == "pass" else None


def _cleared(con, did: str, m: dict | None) -> bool:
    """The two readers serve the row now: with a mark (m), only by a verdict of after it. Reads only."""
    from . import adjudicate
    if m is not None:
        return did in adjudicate.lifts_not_deal(con, {did: str(m.get("at") or "")})
    return (adjudicate._verdicts(con, [did]).get(did) or {}).get("verdict") == "serve"


def again(con, did: str) -> bool:
    """A row that passed, or that the two readers (adjudicate) serve, within PAID_MAX: a write that moves its terms puts it
    back in the check. Reads only."""
    d = _passed(con, did)
    if d is None and _cleared(con, did, _mark_of(con, did)):
        r = con.execute("SELECT v FROM meta WHERE k=? AND json_valid(v)", (f"row_check:{did}",)).fetchone()
        d = json.loads(r[0]) if r else {}
    return d is not None and _left(d)


def crashed(con, did: str, why: str) -> None:
    """A write check crashed on the row: held until its row check. One that passed stays shown once PAID_MAX is used up
    (the crash is logged and counted all the same). The crash replaces this module's own pending reason, so that a
    changed row whose check is stopped is not shown again (settle)."""
    from . import not_deal
    d, m = _passed(con, did), _mark_of(con, did) or {}
    if m.get("by") == SOURCE and m.get("class") == PENDING:
        not_deal._mark(con, did, {"class": PENDING, "why": why}, SOURCE)
    elif d is None or _left(d):
        stage(con, did, why)


def moved(con) -> list[str]:
    """The passed rows whose terms changed and that a stopped check did not reach (settle). Reads only."""
    return [r[0] for r in con.execute("SELECT d.deal_id FROM meta m JOIN deals d ON d.deal_id=substr(m.k, 11) WHERE m.k LIKE "
                                      "'row_check:%' AND d.status='active' AND json_valid(m.v) AND json_extract(m.v, '$.moved')=1 "
                                      "ORDER BY d.deal_id")]


def corrected(con) -> list[str]:
    """The failed rows whose words changed since their verdict (a refresh, a repair): the verdict is on another row, so
    each is checked again (the new verdict carries the new words), within PAID_MAX. Reads only."""
    from . import unit_check
    return [did for did, d in _failed(con) if d.get("sig") and _left(d) and
            d["sig"] != _sig(unit_check.stored_listing(con, did))]


_TERMS_ONLY = re.compile(r"(?:(?:^|; )(?:prices|days|hours) do not match the text)+(?:; leaves out a condition: .*)?", re.S)


def held_by_old_rules(con) -> list[str]:
    """(2026-12-22, one time) The held rows to read once more under the rules of this date: failed on prices, days, hours
    or the code facts and nothing else; changed since their verdict (deal_change); or out of the answers only because
    the brand's site their own location page is on was read as another place's (tiers.own_location). Not one an owner
    decided, nor one the second reader (adjudicate) called over, another place's, no deal or not offered. Reads only."""
    from . import adjudicate, holds, not_deal, tiers
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    rejected = {r[0] for r in con.execute("SELECT deal_id, b_verdict FROM adjudication")
                if r[1] in adjudicate.B_REJECT and r[1] != "wrong_terms"} if "adjudication" in tables else set()
    changed: dict[str, str] = {}
    for a, b, at in con.execute("SELECT old_deal_id, new_deal_id, at FROM deal_change WHERE old_terms IS NOT new_terms AND "
                                "IFNULL(source, '') NOT IN (?,?)", (SOURCE, SOURCE + " --undo")):      # (its own limits are no change)
        for did in {a, b} - {None}:
            changed[did] = max(at, changed.get(did, ""))
    out = []
    for did, d in _failed(con):
        why = str(d.get("reason") or "")
        if why.startswith(FACTS_FAIL) or _TERMS_ONLY.fullmatch(why.split(" (")[0]) or \
                changed.get(did, "") > str(d.get("at") or ""):
            out.append(did)
    own = {}
    for did, site, addr, url, why, read in con.execute(
            "SELECT d.deal_id, v.website, v.addr, t.url, t.reasons, t.page_checked FROM deal_tier t JOIN deals d USING(deal_id) JOIN venues v USING(venue_id) "
            "WHERE t.tier='unserved' AND d.status='active' AND d.scope='venue' AND "
            "t.reasons IN ('site_contradicts','other_branch_page') ORDER BY d.deal_id").fetchall():
        if tiers.own_location(site, url, addr, tiers.location_page(con, site)) and holds.get(con, not_deal.HOLD_KEY, did) is None:
            own[did] = str(read or "") if adjudicate.tier_gate(why) else None
    live = adjudicate.tier_lifts(con, {did: read for did, read in own.items() if read is not None})      # served now
    own = [did for did in own if did not in live]
    skip = not_deal._owner_decided(con, out + own) | rejected | {        # and those a check under the new rules has read (sig)
        r[0] for r in con.execute("SELECT substr(k, 11) FROM meta WHERE k LIKE 'row_check:%' AND "
                                  "json_valid(v) AND json_extract(v, '$.sig') IS NOT NULL")}
    return [did for did in dict.fromkeys(own + sorted(out)) if did not in skip]      # own location pages first


def condition_failed(con, since: str | None = None) -> list[str]:
    """The active rows this module holds only for a limit they leave out (no failure since 2026-12-22). Not one the two readers
    (adjudicate) judged since with another outcome: the first passes it as it is, or finds more wrong than a limit; the
    second says it is over, another place's, no deal or not offered. Reads only."""
    from . import adjudicate
    from .unit_check import OMITS
    out, later = [], {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='adjudication'").fetchone():
        later = {r[0]: r[1:] for r in con.execute("SELECT deal_id, a_verdict, a_reason, b_verdict FROM adjudication")}
    for did, d in _failed(con):
        only = str(d.get("reason") or "").startswith(OMITS) and str(d.get("at") or "") >= (since or "")
        a, why, b = later.get(did, (None, None, None))
        if a == "pass" or a == "fail" and not str(why).startswith(OMITS) or b in adjudicate.B_REJECT and b != "wrong_terms":
            continue
        if only:
            out.append(did)
    return out


def _kept(con, did: str) -> dict:
    """What a re-check may change of a row."""
    from . import holds, not_deal
    v = con.execute("SELECT v FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone()
    return {"summary": con.execute("SELECT summary FROM deals WHERE deal_id=?", (did,)).fetchone()[0],
            "hold": holds.get(con, not_deal.HOLD_KEY, did), "verdict": v and v[0]}


def recheck_conditions(con, ids: list[str], log: str, asker=None, workers: int | None = None, pick=None) -> dict:
    """Check these held rows again under the rule in unit_check.PROMPT; log holds them as they were, for undo.
    BATCH rows at a time, each batch under the morning lock, committed and logged: a stop loses at most one, and the
    morning waits for no more than one. pick: the list's own rule, asked again for each batch: a row released, decided
    by an owner or read since the list was made is left alone."""
    from . import national, onboard
    res = {"checked": 0, "pass": 0, "fail": 0, "kept": 0, "none": 0, "not_run": 0, "rows": [], "stopped": None}
    for i in range(0, len(ids), BATCH):
        part = ids[i:i + BATCH]
        try:
            if national.morning_wants():
                raise onboard.Busy("the morning job is waiting for the lock")
            with onboard.morning_lock(con), open(log, "a") as f:
                still = set(pick(con)) if pick else set(part)
                part = [d for d in part if d in still]
                f.writelines(json.dumps({"deal_id": d, "before": _kept(con, d)}) + "\n" for d in part)
                f.flush()
                requeue(con, part, why=BESIDE if pick is beside_elsewhere else MOVED if pick is moved else "re-check under the rules of 2026-12-22")
                con.commit()
                got = settle(con, part, asker=asker, workers=workers)
                f.writelines(json.dumps({"deal_id": d, "after": _kept(con, d)["summary"]}) + "\n" for d in part)
        except onboard.Busy as e:
            return {**res, "not_run": res["not_run"] + len(ids) - i, "stopped": f"busy: {e}"}
        res = {k: got[k] if k == "stopped" else v + got[k] for k, v in res.items()}
        if got["stopped"]:
            res["not_run"] += len(ids[i + BATCH:])
            break
    return res


PAID_BUSY_S = 120       # how long check_served waits for a crawl's write: 50 paid answers hang on it


def never_checked(con, ids: list[str]) -> list[str]:
    """Of these rows, in their order, the served ones without a verdict of this check, a mark or an owner's decision. Reads only."""
    from . import not_deal, still_on_page
    had = {r[0] for r in con.execute("SELECT substr(k, 11) FROM meta WHERE k LIKE 'row_check:%' AND json_valid(v) AND "
                                     "json_extract(v, '$.verdict') IN ('pass', 'fail')")}
    left = [d for d in dict.fromkeys(ids) if d not in had]
    ok = set(still_on_page.served_ids(con, left)) - set(not_deal._owner_decided(con, left))
    return [d for d in left if d in ok and _mark_of(con, d) is None]


def check_served(con, ids: list[str], log: str, asker=None, workers: int | None = None) -> dict:
    """Check these served rows for the first time, BATCH at a time, in the order given; each stays shown until it fails.
    Run again, it goes on where it stopped (never_checked). It stops for the morning job (its quiet hours, or it waits for
    the lock or holds it). log holds each row that got a verdict, before and after, for undo_served."""
    from . import national, store
    res = {"checked": 0, "pass": 0, "fail": 0, "none": 0, "not_run": 0, "rows": [], "stopped": None}
    con.execute(f"PRAGMA busy_timeout={PAID_BUSY_S * 1000}")
    try:
        for i in range(0, len(ids), BATCH):
            if national.morning_wants() or national.morning_runs() or national.in_quiet():
                return {**res, "not_run": res["not_run"] + len(ids) - i, "stopped": "the morning job's hours"}
            before = {d: _state(con, d) for d in never_checked(con, ids[i:i + BATCH])}
            got = settle(con, list(before), asker=asker, workers=workers,
                         shown={d: b["sig"] for d, b in before.items()})
            with open(log, "a") as f:
                f.writelines(json.dumps({"deal_id": d, "before": b, "after": a}) + "\n" for d, b in before.items()
                             for a in [_state(con, d)] if a["verdict"] != b["verdict"]
                             and json.loads(a["verdict"] or "{}").get("verdict") in ("pass", "fail"))
            res = {k: got[k] if k == "stopped" else v + got[k] for k, v in res.items()}
            if got["stopped"]:
                return {**res, "not_run": res["not_run"] + len(ids[i + BATCH:])}
        return res
    finally:
        con.execute(f"PRAGMA busy_timeout={int(store.BUSY_S * 1000)}")


def _state(con, did: str) -> dict:
    """What check_served may change of a row, and the row as a verdict judges it."""
    from . import unit_check
    return {**_kept(con, did), "sig": _sig(unit_check.stored_listing(con, did) or {})}


def undo_served(con, log: str) -> dict:
    """Put the rows of a --served log back; one that is not exactly as that run left it is left alone. Commits."""
    res = {"undone": 0, "changed_since": 0}
    for e in (json.loads(x) for x in open(log) if x.strip()):
        did, r = e["deal_id"], con.execute("SELECT status FROM deals WHERE deal_id=?", (e["deal_id"],)).fetchone()
        same = r and r[0] == "active" and _state(con, did) == e["after"]
        if same:
            _put_back(con, did, e["before"])
        res["undone" if same else "changed_since"] += 1
    con.commit()
    return res


def _put_back(con, did: str, b: dict) -> None:
    """The row's summary, hold and verdict as a re-check found them (_kept). Caller commits."""
    from . import conditions, holds, not_deal, windows, writer
    was = _terms(con, did)
    windows.set_row(con, did, {"summary": b["summary"]})
    conditions.write_conditions(con, did)
    if b["hold"] is None:            # held by its tier alone before the re-check, or served
        holds.drop(con, not_deal.HOLD_KEY, did)
    else:
        holds.put(con, not_deal.HOLD_KEY, did, b["hold"])
    con.execute("DELETE FROM meta WHERE k=?", (f"row_check:{did}",))
    if b["verdict"] is not None:
        con.execute("INSERT INTO meta VALUES (?,?)", (f"row_check:{did}", b["verdict"]))
    writer.log_change(con, did, "repaired", SOURCE + " --undo", was, _terms(con, did), reason="undo: as before the re-check")


def undo_recheck(con, log: str) -> dict:
    """Put the rows of a --recheck-conditions log back, held as they were; one changed since by anything else is left
    alone. Commits."""
    before, after, res = {}, {}, {"undone": 0, "changed_since": 0}
    for e in (json.loads(x) for x in open(log) if x.strip()):
        if "before" in e:
            before.setdefault(e["deal_id"], e["before"])
        else:
            after[e["deal_id"]] = e["after"]
    for did, b in before.items():
        r = con.execute("SELECT summary, status FROM deals WHERE deal_id=?", (did,)).fetchone()
        m = _mark_of(con, did)
        if not r or r[1] != "active" or did in after and r[0] != after[did] or (m and m.get("by") != SOURCE):
            res["changed_since"] += 1
            continue
        _put_back(con, did, b)
        res["undone"] += 1
    con.commit()
    return res


def requeue(con, ids: list[str], why: str = "re-check: the code facts check that failed it was fixed") -> int:
    """Turn this module's failed mark on these rows back into the pending mark, so settle() checks them again; a row
    with no mark (held by its tier) gets one. No other mark is touched. Caller commits. Returns how many."""
    from . import not_deal
    n = 0
    for did in ids:
        m = _mark_of(con, did)
        if m is None or m.get("by") == SOURCE and m.get("class") == FAILED:
            not_deal._mark(con, did, {"class": PENDING, "why": why}, SOURCE)
            n += 1
    return n


# ------------------------------------------------------------------------------------------------ `jobs row-check`
def add_parser(sub) -> None:
    p = sub.add_parser("row-check",
                       help="(2026-12-09, atlas/row_check.py) check new rows as stored against their page text with "
                            "the independent checker; settle staged rows (pass: served, fail: held for `adjudicate`). No "
                            "fetch; model calls on the subscription")
    p.add_argument("--ids", nargs="*", default=None, help="these rows (default: every row still pending)")
    p.add_argument("--since", default=None, help="rows first seen at or after this ISO time (dry run reads only)")
    p.add_argument("--dry-run", action="store_true", help="check and print; write nothing")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--recheck-facts", action="store_true",
                   help="(2026-12-20) rows this check failed on its code facts alone ('not in the unit's text') that "
                        "pass the facts as the code stands now: check them again (with --since: failed at or after it; --reason; "
                        "--max; --dry-run: only count them, no model call)")
    p.add_argument("--served", action="store_true", help="(2026-12-25) check these --ids, served rows never checked, in "
                                                         "their order; each stays shown until it fails (needs --log; --max)")
    p.add_argument("--reason", default="", help="with --recheck-facts: only rows held for a reason with these words "
                                                f"('{UNPRICED}')")
    p.add_argument("--recheck-conditions", action="store_true",
                   help="(2026-12-22) rows held only for a limit of the page they leave out ('dine-in only'), which holds "
                        "no row any more: check them again (with --since: failed at or after it; with --dry-run: only "
                        "count them, no model call). Needs --log")
    p.add_argument("--recheck-held", action="store_true",
                   help="(2026-12-22, one time) read the held rows of held_by_old_rules once more; --log, --dry-run and "
                        "--undo as for --recheck-conditions")
    p.add_argument("--recheck-elsewhere", action="store_true",
                   help="(2026-12-22) rows on a page another row of their venue was refused on as another place's: read "
                        "them once more with that finding; --log, --dry-run and --undo as for --recheck-conditions")
    p.add_argument("--max", type=int, default=None, help="with a re-check: this many rows; the next run takes the rest")
    p.add_argument("--log", default=None, help="with a re-check: JSONL of the rows as they were")
    p.add_argument("--undo", action="store_true", help="put the rows of a re-check's --log back")
    p.add_argument("--exit-zero", action="store_true",
                   help="exit 0 when rows fail or stay pending, but 3 when the check stopped early (they "
                        "are held either way): the morning's step, where a failed row is the check working, not the job failing")


def cli(a) -> int:
    from . import netguard, onboard, store
    if getattr(a, "reason", "") and not getattr(a, "recheck_facts", False):
        raise SystemExit("refused: --reason needs --recheck-facts (without it every pending row would be checked)")
    con = store.connect()
    if getattr(a, "served", False):
        if bool(a.ids) == bool(a.undo) or (a.undo and not a.log):
            raise SystemExit("refused: --served needs --ids, or --undo with --log and no --ids")
        if a.undo:
            with onboard.morning_lock(con):
                print(json.dumps(undo_served(con, a.log)))
            return 0
        ids = never_checked(con, a.ids)[:a.max]
        print(json.dumps({"never_checked": len(ids), "asked_for": len(a.ids)}))
        if a.dry_run:
            return 0
        if not a.log:
            raise SystemExit("refused: --served needs --log (or --dry-run)")
        with netguard.store_only("row-check", allow_llm=True):
            res = check_served(con, ids, a.log, workers=a.workers)
        print(json.dumps({k: v for k, v in res.items() if k != "rows"}))
        return 2 if res["stopped"] else 0
    ids, log = a.ids, None
    if getattr(a, "undo", False):
        if not a.log:
            raise SystemExit("refused: --undo needs --log")
        with onboard.morning_lock(con):
            print(json.dumps(undo_recheck(con, a.log)))
        return 0
    if getattr(a, "recheck_conditions", False) or getattr(a, "recheck_held", False) or \
            getattr(a, "recheck_elsewhere", False):
        pick = held_by_old_rules if a.recheck_held else beside_elsewhere if a.recheck_elsewhere else (lambda c: condition_failed(c, a.since))
        picked = pick(con)
        ids, log = [d for d in picked if not a.ids or d in a.ids][:a.max], a.log
        first = [d for d in ids if a.recheck_held and _mark_of(con, d) is None]
        print(json.dumps({"recheck": len(ids), "of_all": len(picked), "own_location_pages_first": len(first)}))
        if a.dry_run:
            return 0
        if not a.log:
            raise SystemExit("refused: a re-check needs --log (or --dry-run)")
    elif not a.dry_run and not ids:
        # (2026-12-21) rows stored for one date move to the next date their page now lists them under (store only)
        from . import one_day
        print(json.dumps({"one_day": one_day.renew(con)}))
        again = corrected(con)
        print(json.dumps({"corrected": requeue(con, again, why="re-check: the row was corrected since its verdict")}))
        print(json.dumps({"changed_since_their_pass": requeue(con, moved(con), why=MOVED)}))
        beside = beside_elsewhere(con, new=True)
        print(json.dumps({"beside_another_places": requeue(con, beside, why=BESIDE)}))
        con.commit()
    if getattr(a, "recheck_facts", False):
        ids = [d for d in facts_failed(con, a.since, a.reason) if not a.ids or d in a.ids][:a.max]
        print(json.dumps({"recheck_facts": len(ids)}))
        if a.dry_run:
            return 0
        requeue(con, ids)
        con.commit()
    elif a.since and not log:
        ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE scope='venue' AND status='active' AND "
                                         "first_seen>=? ORDER BY first_seen", (a.since,))]
    with netguard.store_only("row-check", allow_llm=True):
        res = settle(con, ids, dry_run=a.dry_run, workers=a.workers) if not log else \
            recheck_conditions(con, ids, log, workers=a.workers, pick=pick)
        if ids is None and not a.dry_run:
            print(json.dumps({"unplaced": settle_unplaced(con)}))
    print(json.dumps({k: v for k, v in res.items() if k != "rows"} if a.exit_zero else res, indent=1))
    if a.exit_zero:
        return 3 if res["stopped"] else 0
    return 2 if res["stopped"] or res["none"] else (1 if res["fail"] else 0)
