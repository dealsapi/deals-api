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
  check    unit_check.check on the row AS STORED (unit_check.stored_listing: no days = every day, no hours = all day),
           code facts first (every price, day word and hour in the text), then one `claude -p` call on the
           subscription. pass = stated, a deal under the owner's rules, prices / days / hours right, no condition left
           out.
  settle   pass: the pending mark this module wrote is removed (the row serves on the write point's other rules);
           fail: the mark becomes class `row_check` with the checker's reason, held until the adjudicator (atlas/adjudicate.py,
           2026-12-11: no human step) serves or drops it with a second, independent reader (or an
           owner restore lifts it: doubt._restored_after); no verdict (a failed call, a usage limit, no stored page
           text): the row stays pending, and a later `jobs row-check --pending` settles it.

Owner rules kept: a hold this module did not write is never touched (only `row_check_pending` marks by `row-check`
are lifted, and only on a pass); a failed row is released only by the adjudicator's two readers agreeing; nothing
is deleted.

    unit_for(con, did) -> dict | None            the TEXT around the row's quotes (reads only)
    check_row(con, did, asker=None) -> dict      {verdict: pass|fail|none, reason, class, ...} (reads; model call)
    staged() context manager / stage(con, did)   the pending mark (writer.write_local calls stage)
    settle(con, ids, asker=None) -> dict         check and settle staged rows (writes meta; commits)
"""
from __future__ import annotations

import contextlib
import json
import re
import threading

from ..switches import switch as _switch

SOURCE = "row-check"
PENDING = "row_check_pending"
FAILED = "row_check"
CLASSES = (PENDING, FAILED)
BEFORE = 700           # characters of the page kept above a row's first quote
AFTER = 1400           # ... and below its last (an item list runs on below the quote)
BLOCK_MAX = 4000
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


def stage(con, did: str) -> bool:
    """writer.write_local, for a row it just created with the switch on (or inside `staged()`): the pending mark
    (unless the write point's own rules already hold it as a non-deal, or an owner decision is on file). Inside
    `staged()` the id is also collected for that run's settle; outside, it waits for `jobs row-check` (the morning's
    step). Caller commits. Returns whether marked."""
    from . import not_deal
    if not did or not (staging() or on()):
        return False
    from . import holds
    if holds.get(con, not_deal.HOLD_KEY, did) is not None:
        return False                     # the write point classed it: held already, nothing to check
    if not_deal._owner_decided(con, [did]):
        return False
    not_deal._mark(con, did, {"class": PENDING, "why": "new row: held until its check passes"}, SOURCE)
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
    return (i, i + len(tail)) if i >= 0 else (-1, -1)


def unit_for(con, did: str) -> dict | None:
    """The TEXT the checker reads for a stored row: the stored page text of the url its evidence cites, cut around
    every quote found there ({body, breadcrumb, hours, footnotes, url}). None when no evidence quote stands in a
    stored page text. Reads only."""
    from . import evidence_units as E, page_set as P, page_store
    ev = con.execute("SELECT url, quote FROM evidence WHERE deal_id=? ORDER BY page_confirmed DESC", (did,)).fetchall()
    for url, _q in ev:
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
        crumb = [x for x in (E.title_of(page), E.path_words(url)) if x]
        return {"url": url, "body": body, "breadcrumb": crumb, "hours": E.hours_near(page, lo, hi),
                "footnotes": E.footnotes_of(page, lo, hi), "page_type": E.page_type(url, text)}
    return None


# ------------------------------------------------------------------------------------------------ the check
def check_row(con, did: str, asker=None, model: str | None = None) -> dict:
    """The stored row against the TEXT of its page: {verdict: pass | fail | none, reason, class, facts, by}. none: no
    stored page text holds its quotes, or the model gave no answer (usage_limit set on a usage limit). Reads only
    (one model call, unless the code facts already fail)."""
    from . import unit_check
    listing = unit_check.stored_listing(con, did)
    if listing is None:
        return {"verdict": "none", "reason": "no such row", "class": None}
    if not priced(listing):
        # QUESTIONS_v2 case 2: a row must carry the price or discount that makes the offer ("burger monday: smash
        # burger special", "happy hour nigiri, Fri and Sat" with no price): no model call
        return {"verdict": "fail", "reason": "the row states no price, discount or freebie", "class": None,
                "facts": ["no_price_or_discount"], "by": "row-check:code"}
    unit = unit_for(con, did)
    if unit is None:
        return {"verdict": "none", "reason": "no stored page text holds the row's quotes", "class": None}
    v = con.execute("SELECT v.name, v.addr FROM deals d JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                    (did,)).fetchone()
    venue = {"name": v[0] if v else None, "addr": v[1] if v else None}
    out = unit_check.check(venue, unit, listing, model=model, asker=asker)
    out["url"] = unit.get("url")
    ans = out.get("answer")
    if out.get("verdict") == "fail" and isinstance(ans, dict) and ans.get("class") == "menu_price" and \
            cheap(listing):
        # owner rule (2026-12-06): a plain menu price under $5 stays a deal; only the class is lifted, every other
        # objection (prices, days, hours, a condition left out) still fails the row
        v, why = unit_check.judge(dict(ans, **{"class": "deal"}))
        out.update(verdict=v, reason=why if v == "fail" else "ok (menu price under $5: a deal by the owner's rule)",
                   **{"class": "deal_under_5"})
    return out


_SAVING = re.compile(r"[$£€]\s?\d|\d\s?%|\b\d+(?:\.\d\d)?\s?(?:¢|cents?)\b|\boff\b|\bfree\b|\bhalf\b|\bbogo\b|"
                     r"\bbuy (?:one|1|two|2)\b|\b(?:2|two|3|three) for\b|\bcomplimentary\b|\bon the house\b|"
                     r"\bon us\b|\bdiscount", re.I)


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


def settle(con, ids: list[str] | None = None, asker=None, model: str | None = None, workers: int | None = None,
           dry_run: bool = False) -> dict:
    """Check staged rows (ids, else every pending row) and settle each (module doc). Stops starting new checks at the
    first usage-limit answer. dry_run: check and report, write nothing. Commits unless dry_run."""
    from concurrent.futures import ThreadPoolExecutor
    from . import modelpool, not_deal, store
    ids = list(dict.fromkeys(ids if ids is not None else pending(con)))
    res = {"checked": 0, "pass": 0, "fail": 0, "none": 0, "rows": [], "stopped": None}
    todo = []
    for did in ids:
        m = _mark_of(con, did)
        if not dry_run and not (m and m.get("by") == SOURCE and m.get("class") == PENDING):
            continue                     # not (or no longer) staged by this module: not ours to settle
        todo.append(did)
    stop = threading.Event()

    def one(did):
        if stop.is_set():
            return did, {"verdict": "none", "reason": "not run (usage limit)", "class": None}
        got = check_row(store.connect(), did, asker=asker, model=model)   # store.connect: one per thread
        if got.get("usage_limit"):
            stop.set()
        return did, got

    n = max(1, int(workers or modelpool.WORKERS))
    with ThreadPoolExecutor(max_workers=n) as ex:
        got = list(ex.map(one, todo))
    now = store.now_iso()
    for did, c in got:
        res["checked"] += 1
        v = c.get("verdict") or "none"
        res[v] = res.get(v, 0) + 1
        if c.get("usage_limit"):
            res["stopped"] = "usage_limit"
        res["rows"].append({"deal_id": did, "verdict": v, "class": c.get("class"),
                            "reason": str(c.get("reason") or "")[:240]})
        if dry_run:
            continue
        m = _mark_of(con, did)
        if not (m and m.get("by") == SOURCE and m.get("class") == PENDING):
            continue                     # changed while checking (an owner decision, a rule): left as it is
        if v == "pass":
            from . import holds
            holds.drop(con, not_deal.HOLD_KEY, did)
        elif v == "fail":
            not_deal._mark(con, did, {"class": FAILED, "why": "row check: " + str(c.get("reason") or "")[:180]},
                           SOURCE, at=now)
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    (f"row_check:{did}", json.dumps({"verdict": v, "reason": str(c.get("reason") or "")[:300],
                                                     "class": c.get("class"), "by": c.get("by"), "at": now})))
    if not dry_run:
        con.commit()
    return res


FACTS_FAIL = "not in the unit's text"


def facts_failed(con, since: str | None = None) -> list[str]:
    """Rows this module failed on its code facts alone (meta row_check verdict fail, reason "not in the unit's text:
    ..."), checked at or after `since`, still held by this module's failed mark and active, whose facts pass under the
    current code (unit_check.facts on the row as stored and its unit now: no model call). The rows a fix to the facts
    check would have let reach the model (2026-12-20: zero-padded hours such as "04:00 pm - 09:00 pm" failed every
    row of their page). Reads only."""
    from . import unit_check
    out = []
    for k, v in con.execute("SELECT k, v FROM meta WHERE k LIKE 'row_check:%' ORDER BY k"):
        try:
            d = json.loads(v) or {}
        except (TypeError, ValueError):
            continue
        if d.get("verdict") != "fail" or not str(d.get("reason") or "").startswith(FACTS_FAIL):
            continue
        if since and str(d.get("at") or "") < since:
            continue
        did = k.split(":", 1)[1]
        m = _mark_of(con, did)
        if not (m and m.get("by") == SOURCE and m.get("class") == FAILED):
            continue                     # released, dropped or held by someone else since: not ours to redo
        if not con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone():
            continue
        listing, unit = unit_check.stored_listing(con, did), unit_for(con, did)
        if listing is None or unit is None or unit_check.facts(unit, listing):
            continue                     # still fails the facts (or no text): the verdict stands
        out.append(did)
    return out


def requeue(con, ids: list[str], why: str = "re-check: the code facts check that failed it was fixed") -> int:
    """Turn this module's failed mark on these rows back into the pending mark, so settle() checks them again. Only
    marks by row-check of class row_check are touched. Caller commits. Returns how many."""
    from . import not_deal
    n = 0
    for did in ids:
        m = _mark_of(con, did)
        if m and m.get("by") == SOURCE and m.get("class") == FAILED:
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
                        "pass the facts as the code stands now: check them again (with --since: failed at or after it)")
    p.add_argument("--exit-zero", action="store_true",
                   help="exit 0 when rows fail or stay pending (they are held either way): the morning's step, where "
                        "a failed row is the check working, not the job failing")


def cli(a) -> int:
    from . import netguard, store
    con = store.connect()
    ids = a.ids
    if not a.dry_run and not ids:
        # (2026-12-21) rows stored for one date move to the next date their page now lists them under (store only)
        from . import one_day
        print(json.dumps({"one_day": one_day.renew(con)}))
    if getattr(a, "recheck_facts", False):
        ids = facts_failed(con, a.since)
        print(json.dumps({"recheck_facts": len(ids)}))
        if not a.dry_run:
            requeue(con, ids)
            con.commit()
    elif a.since:
        ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE scope='venue' AND status='active' AND "
                                         "first_seen>=? ORDER BY first_seen", (a.since,))]
    with netguard.store_only("row-check", allow_llm=True):
        res = settle(con, ids, dry_run=a.dry_run, workers=a.workers)
    print(json.dumps({k: v for k, v in res.items() if k != "rows"} if a.exit_zero else res, indent=1))
    if a.exit_zero:
        return 0
    return 2 if res["stopped"] or res["none"] else (1 if res["fail"] else 0)
