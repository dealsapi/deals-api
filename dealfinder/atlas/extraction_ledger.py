"""The extraction ledger: one stored verdict for every evidence unit read, and for every offer a unit states
(2026-12-08; docs/DECISIONS.md "Evidence units, page-type routing and the extraction ledger";
docs/GRAPH-ARCHITECTURE.md section 6 item 3, PR 32). Switch ATLAS_EVIDENCE_UNITS (evidence_units.on), default OFF.

Why: "site read, deal not extracted" was found weeks later by a recall audit. With a ledger it is a count per page
type and verdict on the day of the read. And a re-read must not undo the owner's exclusions: before this, nothing
recorded WHY a block gave no row, so a second pass over "blocks with deal words and no offer" would queue exactly the
blocks the owner ruled out (a happy hour with times and no price, a per-user offer, another branch's offer) on every
run, and a backlog re-read could bring a held row back under a new id (critique item 6 on PR #181).

Verdicts (VERDICTS):
    deal            a servable offer was read from the unit (written through the page-set write path, or already
                    stored: the offer row names the deal id)
    menu_price      a plain menu price: goes to the menu-price list or nowhere, never the deals list
    times_only_hh   a happy hour with days or hours and no price or discount: NOT a deal (owner rule)
    per_user        a per-user, targeted or one-time offer: NEVER stored or surfaced (owner rule). The ledger keeps
                    the verdict, the unit id and a one-way key of the quote; no title, items, prices or quote
    other_location  the offer is for another branch, outlet or city: not attached to this venue
    not_a_deal      no offer in the unit (events, hiring, gift cards, a ticketed class, plain opening hours ...)
    unread          not read, or the read failed (model error, usage limit, an answer whose quotes are not on the
                    page). A failed read never becomes any other verdict; it is read again

Rules this module owns:
  1. OWNER_EXCLUSIONS (times_only_hh, per_user, other_location) are FINAL for the page text: a unit or offer with one
     is not read again, not scanned by the checker and not queued, until the page changes (a new page hash is a new
     unit). `final(con, unit_ids)`.
  2. An exclusion follows the offer's own words across page versions: an offer whose quote key had an owner-exclusion
     verdict at this venue before, and that a later read calls a deal, goes to `needs_human`; it is never written
     (`prior_exclusion`).
  3. Re-extraction may ADD rows; it may not release a hold. An offer that matches a stored row the tool or the owner
     holds (doubt.doubts: no_stated_offer = the hold-unpriced holds, not_a_deal, other_location, open_miss ...; a
     rejected row; an owner decision) goes to `needs_human` with the hold's reason. So does a NEW offer that is such
     a row under another id (`twin_of`: the priced twin of an unpriced held happy hour, a rejected offer re-read):
     writing it would serve what the hold keeps back. `released(con, before)` counts rows held before a run that are
     served after it: the gate is 0.
  4. per_user rows carry no offer fields (`record_offer` drops them).

States: final | open (unread: to be read again) | needs_human (a person decides; the queue, `queue(con)`).

Tables (made on first use, never by store.connect): extraction_ledger (one row a unit), extraction_offer (one row
an offer). Internal: no route, MCP tool or declared object reads them.
"""
from __future__ import annotations

import hashlib
import json
import re

VERDICTS = ("deal", "menu_price", "times_only_hh", "per_user", "other_location", "not_a_deal", "unread")
OWNER_EXCLUSIONS = ("times_only_hh", "per_user", "other_location")
STATES = ("final", "open", "needs_human")
# a unit with several offers takes the first of these any of its offers has
ROLLUP = ("deal", "per_user", "times_only_hh", "other_location", "menu_price", "not_a_deal", "unread")

DDL = """
CREATE TABLE IF NOT EXISTS extraction_ledger (
  unit_id TEXT PRIMARY KEY, page_hash TEXT NOT NULL, url TEXT NOT NULL, owner TEXT, page_type TEXT,
  pipeline_v INTEGER, reader TEXT,
  verdict TEXT NOT NULL,                -- VERDICTS (the unit's: ROLLUP over its offers)
  reason TEXT, offers INTEGER DEFAULT 0, state TEXT NOT NULL, tries INTEGER DEFAULT 1, read_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS extraction_ledger_page ON extraction_ledger(page_hash);
CREATE INDEX IF NOT EXISTS extraction_ledger_state ON extraction_ledger(state);
CREATE TABLE IF NOT EXISTS extraction_offer (
  unit_id TEXT NOT NULL, n INTEGER NOT NULL, page_hash TEXT NOT NULL, url TEXT NOT NULL, owner TEXT,
  verdict TEXT NOT NULL, reason TEXT,
  quote_key TEXT,                       -- one-way key of the offer's quote lines (rule 2); never the words
  offer TEXT,                           -- the cleaned offer as JSON; NULL for per_user (rule 4)
  action TEXT,                          -- written | already_stored | none | dry_run
  deal_id TEXT,                         -- the row written, or the stored row this offer is
  check_verdict TEXT,                   -- pass | fail | none (the independent checker, atlas/unit_check.py)
  check_reason TEXT, check_by TEXT, check_at TEXT, repaired INTEGER DEFAULT 0,
  state TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (unit_id, n));
CREATE INDEX IF NOT EXISTS extraction_offer_owner ON extraction_offer(owner, quote_key);
CREATE INDEX IF NOT EXISTS extraction_offer_state ON extraction_offer(state);
CREATE INDEX IF NOT EXISTS extraction_offer_deal ON extraction_offer(deal_id);
"""


MAX_TRIES = 3          # a unit still `unread` after this many reads is not read again until its page changes


def ensure(con) -> None:
    """Statement by statement, once: executescript would COMMIT the caller's open transaction (review 2026-12-08)."""
    if not has_tables(con):
        for stmt in re.sub(r"--[^\n]*", "", DDL).split(";"):
            if stmt.strip():
                con.execute(stmt)


def has_tables(con) -> bool:
    try:
        con.execute("SELECT 1 FROM extraction_ledger LIMIT 0")
        con.execute("SELECT 1 FROM extraction_offer LIMIT 0")
        return True
    except Exception:  # noqa: BLE001
        return False


def quote_key(quotes) -> str | None:
    """One-way keys of an offer's quote lines, one a line (letters, digits, $ and % of the line, hashed), sorted and
    joined by spaces. Two offers share an exclusion when they share ANY line (prior_exclusion): a later read that
    adds the price line to a times-only happy hour's words still meets the earlier verdict (review 2026-12-08: a key
    of the whole set missed exactly that case). The words cannot be read back from it. Pure."""
    qs = sorted({re.sub(r"[^a-z0-9$%]", "", str(q).lower()) for q in quotes or [] if q})
    qs = [q for q in qs if len(q) >= 8]
    if not qs:
        return None
    return " ".join(sorted({hashlib.blake2b(q.encode("utf-8"), digest_size=8).hexdigest() for q in qs}))


def rollup(verdicts: list[str]) -> str:
    """A unit's verdict from its offers' (ROLLUP order); a unit with no offer is not_a_deal. Pure."""
    for v in ROLLUP:
        if v in verdicts:
            return v
    return "not_a_deal"


def state_of(verdict: str, needs_human: bool = False) -> str:
    """Pure: unread -> open; a flagged row -> needs_human; anything else is final."""
    if needs_human:
        return "needs_human"
    return "open" if verdict == "unread" else "final"


# ------------------------------------------------------------------------------------------------ reads
def final(con, unit_ids: list[str]) -> dict[str, str]:
    """{unit_id: verdict} of the units that are not read again: every unit with a verdict other than `unread`
    (rule 1: an owner exclusion, like any verdict, stands for the page text it was read on), except a unit whose
    offer was only a candidate (action `dry_run`: no checker, or no --apply), which a later run reads again; and a
    unit still `unread` after MAX_TRIES reads. Reads only."""
    out: dict[str, str] = {}
    if not unit_ids or not has_tables(con):
        return out
    ids = list(dict.fromkeys(unit_ids))
    ex = ",".join(f"'{v}'" for v in OWNER_EXCLUSIONS)
    for i in range(0, len(ids), 500):
        q = ids[i:i + 500]
        ph = ",".join("?" * len(q))
        for u, v in con.execute(f"SELECT unit_id, verdict FROM extraction_ledger WHERE unit_id IN ({ph}) AND "
                                f"(verdict != 'unread' OR tries >= {MAX_TRIES})", q):
            out[u] = v
        for (u,) in con.execute(f"SELECT DISTINCT unit_id FROM extraction_offer WHERE unit_id IN ({ph}) AND "
                                f"action='dry_run'", q):
            if out.get(u) not in OWNER_EXCLUSIONS:
                out.pop(u, None)
    return out


def exclusions(con, unit_ids: list[str]) -> dict[str, str]:
    """{unit_id: verdict} of the units whose own verdict is an owner exclusion: never read again for this page text,
    not even by a --reread (rule 1). Reads only."""
    return {u: v for u, v in final(con, unit_ids).items() if v in OWNER_EXCLUSIONS}


def excluded(con, unit_ids: list[str]) -> set[str]:
    """The units the checker's scan leaves out: those whose own verdict, or any of whose offers' verdicts, is an owner
    exclusion (rule 1). Reads only."""
    out: set[str] = set()
    if not unit_ids or not has_tables(con):
        return out
    ids = list(dict.fromkeys(unit_ids))
    ex = ",".join(f"'{v}'" for v in OWNER_EXCLUSIONS)
    for i in range(0, len(ids), 500):
        q = ids[i:i + 500]
        ph = ",".join("?" * len(q))
        out |= {r[0] for r in con.execute(
            f"SELECT unit_id FROM extraction_ledger WHERE unit_id IN ({ph}) AND verdict IN ({ex}) UNION "
            f"SELECT unit_id FROM extraction_offer WHERE unit_id IN ({ph}) AND verdict IN ({ex})", q + q)}
    return out


def prior_exclusion(con, owner: str | None, key: str | None, not_unit: str | None = None) -> str | None:
    """The owner-exclusion verdict an offer sharing any quote line with this key had at this venue on an earlier
    read (any page version, any pipeline version, the same unit included), or None (rule 2). `not_unit` is kept for
    callers and ignored (review 2026-12-08: skipping the unit's own record let a --reread override it). Reads only."""
    if not owner or not key or not has_tables(con):
        return None
    mine = set(key.split())
    ex = ",".join(f"'{v}'" for v in OWNER_EXCLUSIONS)
    for v, k in con.execute(f"SELECT verdict, quote_key FROM extraction_offer WHERE owner=? AND quote_key IS NOT NULL "
                            f"AND verdict IN ({ex}) ORDER BY at DESC", (owner,)):
        if mine & set(str(k).split()):
            return v
    return None


def held(con, deal_ids: list[str], now: str | None = None) -> dict[str, str]:
    """{deal_id: why} of the stored rows that are not served and that a re-read must not bring back (rule 3): a
    doubt hold (doubt.doubts: no_stated_offer, not_a_deal, other_location, open_miss, still_on_page ...), a rejected
    or expired row (its stored reason), an owner decision. Rows that are served are left out. Reads only."""
    from . import doubt, overrides
    out: dict[str, str] = {}
    ids = [d for d in dict.fromkeys(deal_ids or []) if d]
    if not ids:
        return out
    status = {}
    for i in range(0, len(ids), 500):
        q = ids[i:i + 500]
        status.update(dict(con.execute(f"SELECT deal_id, status FROM deals WHERE deal_id IN ({','.join('?' * len(q))})", q)))
    try:
        force = overrides.in_force(con, ids)
    except Exception:  # noqa: BLE001
        force = {}
    for d, why in doubt.doubts(con, [d for d in ids if status.get(d) == "active"], now).items():
        out[d] = f"held:{why}"
    for d in ids:
        st = status.get(d)
        ov = (force.get(d) or {}).get("status")
        if ov and ov != "active":
            out[d] = f"owner_decision:{ov}"
        elif st and st != "active":
            r = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{d}",)).fetchone()
            out[d] = f"{st}:{str(r[0])[:60] if r else '?'}"
    return out


_TW = re.compile(r"[a-z]{4,}")
_TW_STOP = {"happy", "hour", "hours", "special", "specials", "daily", "every", "with", "from", "only", "each", "deal",
            "deals", "menu", "night", "drinks", "drink", "food", "price", "prices", "until", "close", "monday", "tuesday",
            "wednesday", "thursday", "friday", "saturday", "sunday", "weekday", "weekdays", "weekend", "weekends"}
_HH_RX = re.compile(r"happy\s?hour|social hour|oyster hour|power hour|aperitivo|apero", re.I)


def _mins(hm) -> int | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hm or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _tight(s) -> str:
    return re.sub(r"[^a-z0-9$%]", "", str(s or "").lower())


def twin_of(offer: dict, row: dict) -> bool:
    """Is a new offer the same offer as a stored row (rule 3's "under a new id")? Deliberately loose: a match sends the
    offer to a person, a miss would let a re-read serve what a hold keeps back. Same offer when
      - both are happy hours and their start times (when both are stated) are within an hour, or
      - a quote line of one is inside a quote line of the other (at least 16 letters and digits), or
      - their titles share half their words, or a price and an item word.
    `row`: a deals row (title, deal_type, start_time, items JSON, r_quote / quotes). Pure."""
    o_title = str(offer.get("title") or offer.get("label") or "")
    o_quotes = [str(q) for q in offer.get("quotes") or [] if q]
    r_quotes = [str(q) for q in ([row.get("r_quote")] + list(row.get("quotes") or [])) if q]
    o_hh = str(offer.get("deal_type")) == "happy_hour" or str(offer.get("kind")) == "happy_hour" or \
        bool(_HH_RX.search(o_title + " " + " ".join(o_quotes)))
    r_hh = str(row.get("deal_type")) == "happy_hour" or bool(_HH_RX.search(str(row.get("title") or "")))
    if o_hh and r_hh:
        starts = [_mins(w.get("start")) for w in offer.get("windows") or [] if isinstance(w, dict)]
        rs = _mins(row.get("start_time"))
        if rs is None or not [s for s in starts if s is not None] or any(s is not None and abs(s - rs) <= 60
                                                                        for s in starts):
            return True
    for a in map(_tight, o_quotes):
        for b in map(_tight, r_quotes):
            short, long_ = sorted((a, b), key=len)
            if len(short) >= 16 and short in long_:
                return True
    ow = {w for w in _TW.findall(o_title.lower()) if w not in _TW_STOP}
    rw = {w for w in _TW.findall(str(row.get("title") or "").lower()) if w not in _TW_STOP}
    if ow and rw and len(ow & rw) / len(ow | rw) >= 0.5:
        return True
    try:
        r_items = json.loads(row.get("items") or "[]") if isinstance(row.get("items"), str) else (row.get("items") or [])
    except ValueError:
        r_items = []
    op = {round(float(i["price"]), 2) for i in offer.get("items") or [] if isinstance(i, dict) and
          isinstance(i.get("price"), (int, float))}
    rp = {round(float(i["price"]), 2) for i in r_items if isinstance(i, dict) and isinstance(i.get("price"), (int, float))}
    if row.get("price") is not None:
        try:
            rp.add(round(float(row["price"]), 2))
        except (TypeError, ValueError):
            pass
    iw = {w for i in offer.get("items") or [] if isinstance(i, dict) for w in _TW.findall(str(i.get("name") or "").lower())}
    rw2 = rw | {w for i in r_items if isinstance(i, dict) for w in _TW.findall(str(i.get("name") or "").lower())}
    return bool(op & rp and (iw | ow) & rw2 - _TW_STOP)


def served(con, deal_ids: list[str]) -> set[str]:
    """The rows the ask path serves (objects.serving). Reads only."""
    from . import objects
    ids = [d for d in dict.fromkeys(deal_ids or []) if d]
    if not ids:
        return set()
    return {d for d, s in objects.serving(con, ids).items() if s.get("served")}


def snapshot_holds(con, owners: list[str]) -> dict[str, str]:
    """Before a run: {deal_id: why} of every row of these venues that is not served (held, rejected, expired, under
    an owner decision). `released` compares against it. Reads only."""
    ids: list[str] = []
    own = [o for o in dict.fromkeys(owners or []) if o]
    for i in range(0, len(own), 500):
        q = own[i:i + 500]
        ids += [r[0] for r in con.execute(
            f"SELECT deal_id FROM deals WHERE scope='venue' AND venue_id IN ({','.join('?' * len(q))})", q)]
    not_served = set(ids) - served(con, ids)
    why = held(con, list(not_served))
    return {d: why.get(d, "not_served") for d in sorted(not_served)}


def released(con, before: dict[str, str]) -> dict[str, str]:
    """The gate of rule 3: {deal_id: why it was held} of the rows in `before` (snapshot_holds) that are served now.
    Expected: {} after any run of the unit pipeline. Reads only."""
    now_served = served(con, list(before))
    return {d: before[d] for d in sorted(now_served)}


# ------------------------------------------------------------------------------------------------ writes
def record_unit(con, unit: dict, verdict: str, reason: str | None, reader: str, offers: int = 0,
                needs_human: bool = False, at: str | None = None) -> None:
    """One unit's verdict (replaces an `unread` row and counts the try; a final verdict is never overwritten by
    `unread`). Caller commits."""
    from . import store
    assert verdict in VERDICTS, verdict
    ensure(con)
    at = at or store.now_iso()
    old = con.execute("SELECT verdict, tries FROM extraction_ledger WHERE unit_id=?", (unit["unit_id"],)).fetchone()
    if old and old[0] != "unread" and verdict == "unread":
        return
    if old and old[0] in OWNER_EXCLUSIONS and verdict not in OWNER_EXCLUSIONS:
        return                                          # rule 1: an exclusion stands for this page text
    tries = (int(old[1] or 0) + 1) if old else 1
    con.execute(
        "INSERT OR REPLACE INTO extraction_ledger (unit_id, page_hash, url, owner, page_type, pipeline_v, reader, "
        "verdict, reason, offers, state, tries, read_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (unit["unit_id"], unit["page_hash"], unit["url"], unit.get("owner"), unit.get("page_type"),
         unit.get("pipeline_v"), reader, verdict, (reason or None) and str(reason)[:300], offers,
         state_of(verdict, needs_human), tries, at))


_OFFER_KEYS = ("label", "title", "kind", "deal_type", "items", "windows", "valid_from", "valid_to", "gates", "conditions",
               "locations", "quotes")


def record_offer(con, unit: dict, n: int, verdict: str, reason: str | None, offer: dict | None, *,
                 quotes=None, action: str = "none", deal_id: str | None = None, needs_human: bool = False,
                 check: dict | None = None, repaired: bool = False, at: str | None = None) -> None:
    """One offer of a unit. A per_user offer is stored with its verdict, unit and quote key only (rule 4): no
    title, items, prices, quote or reason text. Caller commits."""
    from . import store
    assert verdict in VERDICTS, verdict
    ensure(con)
    at = at or store.now_iso()
    key = quote_key(quotes if quotes is not None else (offer or {}).get("quotes"))
    body = None
    old = con.execute("SELECT verdict FROM extraction_offer WHERE unit_id=? AND n=?", (unit["unit_id"], n)).fetchone()
    if old and old[0] in OWNER_EXCLUSIONS and verdict not in OWNER_EXCLUSIONS:
        return                                          # rule 1: an exclusion is never overwritten by a re-read
    check = dict(check or {})
    if verdict == "per_user":
        reason = "per_user"
        deal_id = None
        check["reason"] = None                          # rule 4: the checker's note may carry the offer's words
    elif offer is not None:
        body = json.dumps({k: offer.get(k) for k in _OFFER_KEYS if k in offer}, sort_keys=True, default=str)
    con.execute(
        "INSERT OR REPLACE INTO extraction_offer (unit_id, n, page_hash, url, owner, verdict, reason, quote_key, offer, "
        "action, deal_id, check_verdict, check_reason, check_by, check_at, repaired, state, at) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (unit["unit_id"], n, unit["page_hash"], unit["url"], unit.get("owner"), verdict,
         (reason or None) and str(reason)[:300], key, body, action, deal_id, check.get("verdict"),
         (check.get("reason") or None) and str(check.get("reason"))[:300], check.get("by"), check.get("at"),
         1 if repaired else 0, state_of(verdict, needs_human), at))


def resolve(con, unit_id: str, n: int, decision: str, by: str, at: str | None = None) -> bool:
    """A person's decision on a needs_human offer: recorded on the row (reason gains `resolved:<decision> by <who>`),
    state final. It writes no deal and lifts no hold: an owner restore or decision is made with the owner's own
    tools (deal_override). True when a row changed. Caller commits."""
    from . import store
    cur = con.execute("UPDATE extraction_offer SET state='final', reason=COALESCE(reason, '') || ?, at=? WHERE "
                      "unit_id=? AND n=? AND state='needs_human'",
                      (f" | resolved:{decision[:60]} by {by[:40]}", at or store.now_iso(), unit_id, n))
    return bool(cur.rowcount)


# ------------------------------------------------------------------------------------------------ reports (reads)
def queue(con, limit: int = 200) -> list[dict]:
    """The needs_human queue: offers a person has to decide, newest first. No per_user offer carries text."""
    if not has_tables(con):
        return []
    return [dict(r) for r in con.execute(
        "SELECT unit_id, n, url, owner, verdict, reason, deal_id, check_verdict, check_reason, offer, at FROM "
        "extraction_offer WHERE state='needs_human' ORDER BY at DESC LIMIT ?", (limit,))]


def report(con) -> dict:
    """Verdict distribution: units by verdict and by page type and verdict, offers by verdict / action / check, the
    queue's size and reasons. {} without the tables."""
    if not has_tables(con):
        return {"tables": False}
    out: dict = {"tables": True}
    out["units"] = con.execute("SELECT COUNT(*) FROM extraction_ledger").fetchone()[0]
    out["units_by_verdict"] = dict(con.execute("SELECT verdict, COUNT(*) FROM extraction_ledger GROUP BY 1").fetchall())
    out["units_by_state"] = dict(con.execute("SELECT state, COUNT(*) FROM extraction_ledger GROUP BY 1").fetchall())
    by_type: dict = {}
    for pt, v, n in con.execute("SELECT page_type, verdict, COUNT(*) FROM extraction_ledger GROUP BY 1, 2"):
        by_type.setdefault(pt or "?", {})[v] = n
    out["units_by_page_type"] = by_type
    out["offers"] = con.execute("SELECT COUNT(*) FROM extraction_offer").fetchone()[0]
    out["offers_by_verdict"] = dict(con.execute("SELECT verdict, COUNT(*) FROM extraction_offer GROUP BY 1").fetchall())
    out["offers_by_action"] = dict(con.execute(
        "SELECT COALESCE(action, 'none'), COUNT(*) FROM extraction_offer GROUP BY 1").fetchall())
    out["offers_by_check"] = dict(con.execute(
        "SELECT COALESCE(check_verdict, 'not_checked'), COUNT(*) FROM extraction_offer GROUP BY 1").fetchall())
    out["needs_human"] = con.execute("SELECT COUNT(*) FROM extraction_offer WHERE state='needs_human'").fetchone()[0]
    why: dict = {}
    for (r,) in con.execute("SELECT reason FROM extraction_offer WHERE state='needs_human'"):
        k = str(r or "?").split(":")[0].split(" ")[0]
        why[k] = why.get(k, 0) + 1
    out["needs_human_by_reason"] = why
    out["pages"] = con.execute("SELECT COUNT(DISTINCT page_hash || url) FROM extraction_ledger").fetchone()[0]
    return out
