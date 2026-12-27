"""Held rows adjudicated by machine readers, no human step (2026-12-11; docs/DECISIONS.md "Held rows adjudicated by
machine readers"). `jobs adjudicate`; the morning job runs it after the row check.

Why: several holds waited for a person who will not come (owner, 2026-12-11: no manual work, no human gateway; serve
the best answer the machines can measure). 2,538 servable rows sat in `still_on_page` (absent from two page-set reads
while their own quote is still on the page: "judged again on the page's next page-set read", which for most never
came: held since 11-28), and the row check's fails, the re-read's plain-price guard and the carried re-check's marks
were "kept until a human reads the row" (not_deal.JOB_BYS). The `rewrite_unlocated` and `verdict_unapplied` doubts
were listed "to read by hand" in refresh-status. Owner CONTENT rules (per-user, ticketed, holiday menus, plain menu
prices from the rules, other-location pages, unpriced happy hours, row terms) are not waits: they stay as they are.

What it holds as eligible (ELIGIBLE): a servable active venue row (tiers would serve it with the hold off) whose doubt
reason (doubt.doubts) is still_on_page, rewrite_unlocated or verdict_unapplied, or not_a_deal held ONLY by a job's own
mark (not_deal.JOB_BYS, and the not-deal rules do not class the row as it is now).

The verdict, per row, over the page text as stored now (page_store; no fetch):
  code      the row's own evidence quote must stand in the stored page text (row_check.unit_for); a row whose stated
            end date is past is dropped (`dates over`) with no model call.
  reader A  the independent checker (unit_check via row_check.check_row: the block around the quotes, the LISTING,
            strict yes / no questions, the owner's rules, sonnet; its code facts first: every price, day word and hour
            of the row in the block).
  reader B  a different framing and model (PROMPT_B, ATLAS_ADJ_MODEL_B default sonnet since 2026-12-21, opus before): a guide editor deciding
            whether to print the offer TODAY, shown the page around the quote (up to PAGE_CHARS) and today's date;
            one of show | wrong_terms | not_offered | not_current | not_a_deal | other_location | unclear, with the
            page words it relies on. A `show` whose words are not on the page (folded) counts as unclear.
            Not asked when A failed the row (ATLAS_ADJ_SKIP_B, 2026-12-21): the verdict is then split.
  decide    A pass and B show (words on the page) -> serve; A fail and B one of the rejections -> drop; anything
            else (they disagree, or one is unclear) -> split, which stays held: the stricter answer. No verdict from
            either (usage limit, no stored text) -> none, read again on the next run.
  apply     the verdict is written to table `adjudication` (one row per deal). serve: doubt.doubts lifts an eligible
            hold that began at or before the verdict (`lifts`); a newer doubt (a new miss, a newer mark) holds again
            and the row is read again. drop: stays held with its reason; a drop or split on which either reader says
            the terms are wrong asks the next refresh for one re-read of the page (refresh.request_reread), so the
            extractor can write the offer right. drop / split / none are read again after RECHECK_D days, or as soon
            as the page's stored text changes (page_hash).

Nothing is deleted; a hold this module does not name is never touched; an owner decision on file wins (doubt.doubts
applies owner restores and tiers.load applies rejections as before). ATLAS_ADJUDICATE=0: no lift at read time and
the job does nothing.

    targets(con, ...) -> [{deal_id, reason, began}]      eligible rows that need a verdict (reads only)
    adjudicate_row(con, did, reason) -> dict             one row's verdict (reads; model calls)
    decide(code, a, b) -> (verdict, why)                 pure
    run(con, ..., apply) -> dict                         read and (apply) write verdicts; commits
    lifts(con, began) -> set                             ids whose eligible hold a serve verdict lifts (doubt.doubts)
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
from datetime import datetime, timedelta, timezone

from ..switches import switch as _switch

SOURCE = "adjudicate"
DERIVED = ("still_on_page", "rewrite_unlocated", "verdict_unapplied")
# (2026-12-14, serving review follow-up) two serving-tier gates whose blind reads were about half right (34 of 67 on the
# 12-06 read of sibling_site_terms): instead of a rule, the two readers decide. A row is eligible when its stored tier
# is unserved for one of these and nothing else unserves it (the schedule reasons sibling_site_terms carries are the
# readers' to check). A serve verdict made on the row's current page read serves it as `stated` (tiers.load)
TIER_GATES = ("sibling_site_terms", "other_branch_page")
TIER_REASONS = tuple(f"tier:{g}" for g in TIER_GATES)
ELIGIBLE = DERIVED + ("not_a_deal", "pageset_absent") + TIER_REASONS   # not_a_deal: only a job's own mark; pageset_absent below
VERDICTS = ("serve", "drop", "split", "none")
RECHECK_D = 14                                # a drop / split / none is read again after this many days
PAGE_CHARS = 16_000
MODEL_B = os.environ.get("ATLAS_ADJ_MODEL_B") or "sonnet"   # 2026-12-21 the owner: Sonnet, was opus (usage)
B_REJECT = ("wrong_terms", "not_offered", "not_current", "not_a_deal", "other_location")
B_VERDICTS = ("show",) + B_REJECT + ("unclear",)


def on() -> bool:
    return (os.environ.get("ATLAS_ADJUDICATE") or "1").strip().lower() not in ("0", "off", "false", "no")


# (2026-12-22) the owner's rule on a limit the row leaves out. Reader A only reports one: row_check._groups adds a group to the row
LEFT_OUT = """A limit left out is wrong only when it would stop a customer who goes there from getting the deal: it is kept to a \
group (teachers, military, students, seniors, members, hotel guests, ticket holders, new customers, a first order). Dine-in only, \
bar only, no holidays, a limit per person or "in the app" left out is not wrong."""

PROMPT_B = """You edit a guide to restaurant and bar deals. Today is {today}. Decide whether the guide may print the \
offer below for this venue today. Its readers are ordinary walk-in customers who will act on every word.

VENUE: {venue} ({addr})
PAGE: {url}

THE OFFER AS THE GUIDE WOULD PRINT IT (days or hours "not listed" are left out, not wrong; no dates = an ongoing offer):
  {listing}

Use only the venue's page text below. Answer with one verdict:
- show: the page offers this now, at this venue, to any customer, and every printed term (items, prices or discount, \
days, hours, dates, channel, conditions) agrees with what the page says for this offer. Printing fewer days or items \
than the page gives is fine; printing more is not. """ + LEFT_OUT + """
- wrong_terms: the page has this offer, but a printed term disagrees with it or is wider than it (other prices, more \
days or hours), or it leaves out a limit that is wrong to leave out.
- not_offered: the page does not state this offer.
- not_current: the page dates it as over, past or only upcoming, or it is for one dated event or one holiday only.
- not_a_deal: under the guide's rules this is not a deal: an everyday menu item, combo, platter, set menu or drinks \
list at its normal price with no saving, special price or deal wording (plain prices under $5 are kept as deals), a \
dish of the day with no weekday or date, a happy hour that gives only its times, a cash discount, a one-person reward \
(sign-up, birthday, app download, first order, points), tickets, classes, events, catering, party packages, gift cards.
- other_location: the page is for another branch, outlet or city, not this venue.
- unclear: the text cannot settle it.
A deal is a price, discount or freebie tied to a time or a condition anyone can meet (a priced happy hour, "taco \
tuesday $2 tacos", "half off wine wednesdays", "kids eat free sundays"), or an always-on offer that states a saving or \
calls itself a deal, special price, value or bundle.
Copy, word for word, the page words that state the offer (empty unless show or wrong_terms), and say in one line why.

PAGE TEXT:
{text}
"""

SCHEMA_B = {"type": "object",
            "properties": {"verdict": {"type": "string", "enum": list(B_VERDICTS)},
                           "words": {"type": "string"}, "why": {"type": "string"}},
            "required": ["verdict", "words", "why"]}


def reader_b_id(model: str | None = None) -> str:
    return "adjB:" + hashlib.sha1(PROMPT_B.encode()).hexdigest()[:8] + ":" + (model or MODEL_B)


# ------------------------------------------------------------------------------------------------ pure helpers
def _fold(s: str | None) -> str:
    from . import page_set as P
    return P._fold(s or "")


def words_on_page(words: str | None, folded_page: str) -> bool:
    """The reader's quoted words stand in the page (folded: case, spacing, unicode): the whole quote, or its first 60
    / 30 characters, or any one of its lines / sentences of 20+ characters. Pure."""
    f = _fold(words)
    if len(f) < 8:
        return False
    if f in folded_page:
        return True
    for probe in (f[:60], f[:30]):
        if len(probe) >= 12 and probe in folded_page:
            return True
    for part in re.split(r"\s*(?:\.\.\.|…|\||;|\. |\n)\s*", f):
        if len(part) >= 20 and part in folded_page:
            return True
    return False


def past_dated(valid_to: str | None, today: str) -> bool:
    v = str(valid_to or "")[:10]
    return bool(re.fullmatch(r"\d{4}-\d\d-\d\d", v)) and v < today


_AMOUNT = re.compile(r"[$£€]\s?\d+(?:\.\d\d)?\s*off\b|\b\d+(?:\.\d+)?\s?%|\bhalf[- ]?(?:off|price|priced)\b|"
                     r"\b(?:2|two)[- ]?for[- ]?(?:1|one)\b|\bbogo\b|\bbuy (?:one|1)\b|\bfree\b|"
                     r"\b\d+(?:\.\d\d)?\s?(?:¢|cents?)\b", re.I)


def stated_amount(row: dict) -> bool:
    """The stored row carries the amount that makes the offer: an item price, the row's price or saving fields, or a
    saving in its title / summary ("$2 off", "25%", "half price", "2-for-1", "free ..."). A price range over unnamed
    items ("bites and drinks from $3-$10") or "discounted" with no amount is not one (QUESTIONS_v2 cases 2, 13, 14:
    the blind reads call such rows terms_wrong). Pure."""
    try:
        items = json.loads(row.get("items") or "[]")
    except (TypeError, ValueError):
        items = []
    if any(isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] > 0 for i in items or []):
        return True
    if any(row.get(k) not in (None, "", 0) for k in ("price", "savings_abs", "savings_pct")):
        return True
    return bool(_AMOUNT.search(" ".join(str(row.get(k) or "") for k in ("title", "summary"))))


def decide(code: dict, a: dict, b: dict) -> tuple[str, str]:
    """(serve | drop | split | none, why) from the code facts, reader A ({verdict: pass|fail|none, reason}) and reader
    B ({verdict, words_located}). Pure."""
    if code.get("past"):
        return "drop", "dates over: the row's end date is past"
    if code.get("no_amount"):
        return "drop", "the stored row carries no price, discount or freebie amount (a re-read is asked)"
    av = a.get("verdict") or "none"
    bv = b.get("verdict") or "none"
    if av == "none" or bv == "none":
        return "none", f"no verdict (A {av}: {str(a.get('reason') or '')[:80]}; B {bv})"
    b_show = bv == "show" and bool(b.get("words_located"))
    if av == "pass" and b_show:
        return "serve", "both readers: a current deal at this venue with these terms, its words on the page"
    if av == "fail" and bv in B_REJECT:
        return "drop", f"both readers reject: A {str(a.get('reason') or '')[:140]}; B {bv}: {str(b.get('why') or '')[:140]}"
    if bv == "show" and not b.get("words_located"):
        bv = "show (words not on the page)"
    return "split", f"readers disagree (stricter kept: held): A {av} {str(a.get('reason') or '')[:120]}; B {bv}"


def skip_b_on() -> bool:
    """ATLAS_ADJ_SKIP_B (default on): reader B is not asked about a row reader A failed. 0: both always read."""
    return _switch("ATLAS_ADJ_SKIP_B")


def wants_reread(a: dict, b: dict) -> bool:
    """Either reader says the offer is on the page with other terms: one re-read can write it right. Pure."""
    if b.get("verdict") == "wrong_terms":
        return True
    r = str(a.get("reason") or "")
    return a.get("verdict") == "fail" and bool(re.search(r"do not match the text|leaves out a condition|not in the "
                                                         r"unit's text", r))


# ------------------------------------------------------------------------------------------------ reads
# (2026-12-15, docs/DECISIONS.md "Refresh false retirements and holds") a row the page-set reader left out ONCE (deal_refresh
# how pageset:absent, doubt open_miss) was held until the page's next page-set read, which may be weeks away (182 rows
# of 11-28 still waited on 12-15). A blind read of 12 such rows found 7 right today and 3 of them not served by any other
# row. They are now the readers' to decide too (reason "pageset_absent"): a serve verdict made after the absence lifts
# the hold, as for still_on_page; a second page-set absence still goes the #88 way (held, retired only when gone).
# ATLAS_ADJ_PAGESET_ABSENT=0: not eligible (held until the next page-set read, as before)
PAGESET_ABSENT = "pageset_absent"


def pageset_absent_on() -> bool:
    return _switch("ATLAS_ADJ_PAGESET_ABSENT")


def run_limit() -> int:
    """ATLAS_ADJ_RUN_LIMIT (default 1500; 0: none): rows read per scheduled run, never-read rows first (2026-12-21:
    the 12-20 and 12-21 runs read 6,215 and 5,236 rows, the week's largest model cost). The rest stay held and wait."""
    try:
        return max(0, int(os.environ.get("ATLAS_ADJ_RUN_LIMIT") or 1500))
    except ValueError:
        return 1500


def new_limit() -> int:
    """ATLAS_ADJUDICATE_NEW_LIMIT (default 200): pageset_absent rows read per `jobs adjudicate` run."""
    try:
        return max(0, int(os.environ.get("ATLAS_ADJUDICATE_NEW_LIMIT") or 200))
    except ValueError:
        return 200


def _page_hash(text: str | None) -> str | None:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16] if text else None


def eligible_now(con, ids: list[str], now: str | None = None) -> dict[str, tuple[str, str]]:
    """{deal_id: (reason, began)} of these rows whose hold is an eligible one, as doubt.doubts sees them now (a lifted
    row is not held, so it is not here). Reads only."""
    from . import doubt, holds, not_deal
    got = doubt.doubts_since(con, ids, now)
    out = {}
    nd = holds.many(con, not_deal.HOLD_KEY, [d for d, (r, _b) in got.items() if r == "not_a_deal"])
    ps = set()
    if pageset_absent_on():
        om = [d for d, (r, _b) in got.items() if r == "open_miss"]
        for i in range(0, len(om), 500):
            chunk = om[i:i + 500]
            ps |= {r[0] for r in con.execute(f"SELECT deal_id FROM deal_refresh WHERE verdict='absent' AND how=? AND "
                                             f"deal_id IN ({','.join('?' * len(chunk))})", [doubt.PAGESET_ABSENT_HOW] + chunk)}
    for did, (reason, began) in got.items():
        if reason in DERIVED:
            out[did] = (reason, began)
        elif reason == "open_miss" and did in ps:
            out[did] = (PAGESET_ABSENT, began)
        elif reason == "not_a_deal" and _job_mark_only(con, did, nd.get(did)):
            out[did] = (reason, began)
    return out


def tier_gate(reasons: str | None) -> str | None:
    """The tier gate the adjudicator may decide for a row unserved for these reasons (deal_tier.reasons): one of
    TIER_GATES when every other reason is one of the schedule reasons sibling_site_terms carries; else None. Pure."""
    from . import tiers
    rs = {x.strip() for x in str(reasons or "").split(",") if x.strip()}
    gate = next((g for g in TIER_GATES if g in rs), None)
    if gate is None or rs - set(TIER_GATES) - set(tiers.SIBLING_TERMS):
        return None
    return gate


def tier_eligible(con, ids: list[str], now: str | None = None) -> dict[str, tuple[str, str]]:
    """{deal_id: ("tier:<gate>", page_checked)} of these active venue rows whose stored tier is unserved only by a gate
    the readers may decide (tier_gate), and that nothing else keeps out: no doubt hold, no owner decision, not
    third-party only. The page read is when the gate began: a later read re-tiers the row. Reads only."""
    from . import doubt, overrides, own_source
    out: dict = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        try:
            rows = con.execute(f"SELECT t.deal_id, t.reasons, t.page_checked FROM deal_tier t JOIN deals d USING(deal_id) "
                               f"WHERE t.tier='unserved' AND d.status='active' AND d.scope='venue' AND t.deal_id IN "
                               f"({','.join('?' * len(chunk))})", chunk).fetchall()
        except Exception:  # noqa: BLE001 - a store without the table: none
            return {}
        cand = {r[0]: (f"tier:{tier_gate(r[1])}", str(r[2] or "")) for r in rows if tier_gate(r[1])}
        if not cand:
            continue
        keep = set(cand) - set(doubt.doubts(con, list(cand), now)) - set(overrides.in_force(con, list(cand))) \
            - set(own_source.held(con, list(cand)))
        out.update({d: cand[d] for d in keep})
    return out


def tier_lifts(con, page_read: dict[str, str]) -> set[str]:
    """tiers.load: of these gate-unserved rows {deal_id: page_checked}, the ids a `serve` verdict made at or after the
    row's current page read serves. {} when off. Reads only."""
    if not on() or not page_read:
        return set()
    got = _verdicts(con, list(page_read))
    return {d for d, v in got.items() if v["verdict"] == "serve" and v["at"] >= str(page_read.get(d) or "")}


def _job_mark_only(con, did: str, v: str | None) -> bool:
    from . import not_deal
    if v is None or not_deal._by(v) not in not_deal.JOB_BYS:
        return False
    try:
        if (json.loads(v) or {}).get("class") == "row_check_pending":
            return False                    # the row check's own in-flight mark: `jobs row-check` settles it
    except (TypeError, ValueError):
        return False
    try:
        return not_deal.classify_stored(con, did) is None
    except Exception:  # noqa: BLE001 - a row that cannot be read is not adjudicated
        return False


def targets(con, now: str | None = None, ids: list[str] | None = None, reasons=None, redo: bool = False,
            servable_only: bool = True) -> list[dict]:
    """Eligible held rows that need a verdict: no verdict yet, or a drop / split / none older than RECHECK_D days or
    made on another page text, or a serve made before the hold began again. Reads only."""
    from . import tiers
    if ids is None:
        ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue'")]
    el = eligible_now(con, ids, now)
    if servable_only and el:
        base = tiers.load(con, list(el), now, hold=False)
        el = {d: v for d, v in el.items() if (base.get(d) or {}).get("tier") not in (None, "unserved")}
    # (2026-12-14) rows a tier gate alone keeps out: unserved by design, so not filtered by servable_only
    if reasons is None or set(reasons) & set(TIER_REASONS):
        el.update({d: v for d, v in tier_eligible(con, ids, now).items() if d not in el})
    if reasons:
        el = {d: v for d, v in el.items() if v[0] in reasons}
    cut = (_utc(now) - timedelta(days=RECHECK_D)).isoformat(timespec="seconds")
    have = _verdicts(con, list(el))
    out = []
    for did, (reason, began) in sorted(el.items()):
        v = have.get(did)
        if v and not redo:
            if v["verdict"] == "serve" and (not began or v["at"] >= began):
                continue                    # lifted already (doubt.doubts) unless a newer doubt began
            if v["verdict"] in ("drop", "split") and v["at"] >= cut and v["at"] >= (began or ""):
                if v.get("page_hash") and v["page_hash"] == _current_hash(con, v.get("url")):
                    continue                # read on this page text within RECHECK_D days
        out.append({"deal_id": did, "reason": reason, "began": began})
    return out


def _current_hash(con, url: str | None) -> str | None:
    from . import page_store
    if not url:
        return None
    try:
        t, _w = page_store.stored_text(con, url)
    except Exception:  # noqa: BLE001
        return None
    return _page_hash(t)


def _utc(now: str | None):
    if now:
        try:
            d = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _verdicts(con, ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        try:
            for r in con.execute(f"SELECT deal_id, verdict, at, url, page_hash FROM adjudication WHERE deal_id IN "
                                 f"({','.join('?' * len(chunk))})", chunk):
                out[r[0]] = {"verdict": r[1], "at": str(r[2] or ""), "url": r[3], "page_hash": r[4]}
        except Exception:  # noqa: BLE001 - a store without the table: no verdicts
            return {}
    return out


def lifts(con, began: dict[str, str]) -> set[str]:
    """doubt.doubts: of these {deal_id: when the hold began} (eligible holds only), the ids a `serve` verdict made at
    or after that time lifts. {} when off. Reads only."""
    if not on() or not began:
        return set()
    got = _verdicts(con, list(began))
    return {d for d, v in got.items() if v["verdict"] == "serve" and v["at"] >= str(began.get(d) or "")}


def lifts_not_deal(con, marks: dict[str, str]) -> set[str]:
    """doubt.doubts: of these not_a_deal holds {deal_id: marked at}, the ones held only by a job's own mark that a
    later `serve` verdict lifts. Reads only."""
    if not on() or not marks:
        return set()
    cand = lifts(con, marks)
    if not cand:
        return set()
    from . import holds, not_deal
    nd = holds.many(con, not_deal.HOLD_KEY, list(cand))
    return {d for d in cand if _job_mark_only(con, d, nd.get(d))}


# ------------------------------------------------------------------------------------------------ the readers
def read_b(venue: dict, url: str, text: str, quote: str | None, listing_text: str, model: str | None = None,
           asker=None, today: str | None = None, cited: str = "") -> dict:
    """Reader B on one row: {verdict, words, why, words_located, by}. cited: the row's other cited pages. A failed call is
    verdict none. Reads only."""
    from . import carried_audit
    excerpt = carried_audit.page_excerpt(text, quote, limit=PAGE_CHARS)
    prompt = PROMPT_B.format(today=today or datetime.now(timezone.utc).strftime("%A %Y-%m-%d"),
                             venue=venue.get("name") or "?", addr=venue.get("addr") or "address unknown",
                             url=url or "?", listing=listing_text, text=excerpt + cited)
    ans, meta = (asker or _ask)(prompt, SCHEMA_B, model or MODEL_B)
    if not isinstance(ans, dict) or ans.get("verdict") not in B_VERDICTS:
        return {"verdict": "none", "why": (meta or {}).get("error") or "no answer",
                "usage_limit": bool((meta or {}).get("usage_limit")), "by": reader_b_id(model)}
    page = _fold(text + cited)
    return {"verdict": ans["verdict"], "words": str(ans.get("words") or "")[:600], "why": str(ans.get("why") or "")[:300],
            "words_located": words_on_page(ans.get("words"), page), "by": reader_b_id(model)}


def _ask(prompt: str, schema: dict, model: str):
    from . import unit_check
    return unit_check._ask(prompt, schema, model)


def adjudicate_row(con, did: str, reason: str | None = None, asker_a=None, asker_b=None, model_b: str | None = None,
                   today: str | None = None) -> dict:
    """One row: {deal_id, reason, verdict, why, url, page_hash, a, b, reread}. Reads only (two model calls at most)."""
    from . import page_store, row_check, unit_check
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = {"deal_id": did, "reason": reason, "verdict": "none", "url": None, "page_hash": None, "a": {}, "b": {},
           "reread": False}
    d = con.execute("SELECT d.valid_to, v.name, v.addr, d.title, d.summary, d.items, d.price, d.savings_abs, "
                    "d.savings_pct FROM deals d LEFT JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                    (did,)).fetchone()
    if d is None:
        return dict(out, why="no such row")
    code = {"past": past_dated(d[0], today),
            "no_amount": not stated_amount(dict(zip(("title", "summary", "items", "price", "savings_abs",
                                                     "savings_pct"), d[3:])))}
    unit = row_check.unit_for(con, did)
    if unit is not None:
        out["url"] = unit.get("url")
        try:
            text, _w = page_store.stored_text(con, unit["url"])
        except Exception:  # noqa: BLE001
            text = None
        out["page_hash"] = _page_hash(text)
    else:
        text = None
    if code["past"] or code["no_amount"]:
        v, why = decide(code, {}, {})
        return dict(out, verdict=v, why=why, reread=bool(code["no_amount"] and out["url"]))
    if unit is None or not text:
        return dict(out, why="no stored page text holds the row's own quote")
    a = row_check.check_row(con, did, asker=asker_a)
    out["a"] = {"verdict": a.get("verdict") or "none", "reason": str(a.get("reason") or "")[:300],
                "class": a.get("class"), "by": a.get("by"), "usage_limit": bool(a.get("usage_limit"))}
    if out["a"]["verdict"] == "fail" and skip_b_on():
        # (2026-12-21) serve needs both readers, so B cannot serve a row A failed; drop and split are held and re-read
        # alike. 3,409 of the 4,956 B calls of the 12-21 morning were such rows.
        return dict(out, verdict="split", why=f"reader A fails it (held; B not asked): {out['a']['reason'][:200]}",
                    reread=wants_reread(out["a"], {}))
    listing = unit_check.stored_listing(con, did)
    q = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=? AND quote IS NOT NULL LIMIT 1",
                    (did, unit["url"])).fetchone()
    b = read_b({"name": d[1], "addr": d[2]}, unit["url"], text, q[0] if q else None,
               unit_check.listing(listing) if listing else "?", model=model_b, asker=asker_b, today=today,
               cited=unit_check.cited_text(unit))
    out["b"] = b
    v, why = decide(code, out["a"], b)
    out.update(verdict=v, why=why, reread=v in ("drop", "split") and wants_reread(out["a"], b))
    return out


# ------------------------------------------------------------------------------------------------ the job
def run(con, ids: list[str] | None = None, limit: int | None = None, sample: int | None = None, seed: int = 1211,
        workers: int | None = None, apply: bool = False, redo: bool = False, reasons=None, asker_a=None,
        asker_b=None, model_b: str | None = None, report: str | None = None, now: str | None = None,
        servable_only: bool = True) -> dict:
    """Adjudicate the eligible rows (targets), or these ids. sample: a seeded random n of them (a measurement). Stops
    starting new rows at the first usage-limit answer. apply: write the verdicts (and the re-read asks); commits."""
    from concurrent.futures import ThreadPoolExecutor
    from . import modelpool, refresh, store
    res = {"targets": 0, "read": 0, "serve": 0, "drop": 0, "split": 0, "none": 0, "reread_asked": 0,
           "stopped": None, "apply": apply, "by_reason": {}, "rows": []}
    if not on():
        res["off"] = "ATLAS_ADJUDICATE=0"
        return res
    now_s = store.now_iso()         # (2026-12-26) a hold another job puts on a row while it is read here is not lifted (lifts)
    tg = targets(con, now, ids=ids, reasons=reasons, redo=redo, servable_only=servable_only)
    if ids is None and not sample:
        # (review of #268) the rows ATLAS_ADJ_PAGESET_ABSENT made eligible (714 on the 12-15 copy) are read at most
        # NEW_LIMIT a run, the ones never read first, so the first mornings do not starve the steps after this one
        cap = new_limit()
        have = _verdicts(con, [t["deal_id"] for t in tg if t["reason"] == PAGESET_ABSENT])
        ps = sorted((t for t in tg if t["reason"] == PAGESET_ABSENT), key=lambda t: (t["deal_id"] in have,
                                                                                      t["deal_id"]))
        res["pageset_absent_deferred"] = max(0, len(ps) - cap)
        tg = [t for t in tg if t["reason"] != PAGESET_ABSENT] + ps[:cap]
        rl = run_limit()
        if rl and not limit and len(tg) > rl:       # never read first, then the oldest verdict: no row starves
            seen = _verdicts(con, [t["deal_id"] for t in tg])
            tg = sorted(tg, key=lambda t: ((seen.get(t["deal_id"]) or {}).get("at") or "", t["deal_id"]))
            res["run_limit_deferred"] = len(tg) - rl
            tg = tg[:rl]
    if sample:
        tg = random.Random(seed).sample(tg, min(sample, len(tg)))
    if limit:
        tg = tg[:limit]
    res["targets"] = len(tg)
    stop = threading.Event()

    def one(t):
        if stop.is_set():
            return t, {"deal_id": t["deal_id"], "reason": t["reason"], "verdict": "none", "why": "not run (usage limit)"}
        try:
            # store.connect() is this worker thread's own connection, reused for its next rows: never closed here
            got = adjudicate_row(store.connect(), t["deal_id"], t["reason"], asker_a=asker_a, asker_b=asker_b,
                                 model_b=model_b)
        except Exception as ex:  # noqa: BLE001 - no verdict
            got = {"deal_id": t["deal_id"], "reason": t["reason"], "verdict": "none",
                   "why": f"{type(ex).__name__}: {str(ex)[:160]}"}
        if (got.get("a") or {}).get("usage_limit") or (got.get("b") or {}).get("usage_limit"):
            stop.set()
        return t, got

    n = max(1, int(workers or modelpool.WORKERS))
    rep = open(report, "a") if report else None
    try:
        with ThreadPoolExecutor(max_workers=n) as ex:
            got = []
            for t, g in ex.map(one, tg):
                got.append((t, g))
                if rep:
                    rep.write(json.dumps(g, default=str) + "\n")
                    rep.flush()
    finally:
        if rep:
            rep.close()
    for t, g in got:
        v = g.get("verdict") or "none"
        res["read"] += 1
        res[v] = res.get(v, 0) + 1
        br = res["by_reason"].setdefault(t["reason"], {k: 0 for k in VERDICTS})
        br[v] = br.get(v, 0) + 1
        if (g.get("a") or {}).get("usage_limit") or (g.get("b") or {}).get("usage_limit"):
            res["stopped"] = "usage_limit"
        res["rows"].append({"deal_id": t["deal_id"], "reason": t["reason"], "verdict": v,
                            "why": str(g.get("why") or "")[:240]})
        if not apply:
            continue
        a, b = g.get("a") or {}, g.get("b") or {}
        if v == "none" and "usage limit" in str(g.get("why") or ""):
            continue                       # not read at all: nothing to record
        con.execute("INSERT OR REPLACE INTO adjudication (deal_id, reason, verdict, why, url, page_hash, a_verdict, "
                    "a_reason, b_verdict, b_reason, b_quote, by, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t["deal_id"], t["reason"], v, str(g.get("why") or "")[:400], g.get("url"), g.get("page_hash"),
                     a.get("verdict"), str(a.get("reason") or "")[:300], b.get("verdict"),
                     str(b.get("why") or "")[:300], str(b.get("words") or "")[:600],
                     f"{SOURCE}:{a.get('by') or '-'}+{b.get('by') or '-'}", now_s))
        if g.get("reread") and g.get("url"):
            q = refresh.request_reread(con, [g["url"]], SOURCE, f"adjudicate {v}: a reader says the terms differ "
                                       f"from the page", deal_id=t["deal_id"])
            res["reread_asked"] += q.get("asked", 0)
    if apply:
        con.commit()
    return res


def import_verdicts(con, src: str, apply: bool = False, now: str | None = None, servable_only: bool = True) -> dict:
    """Verdicts read on a store copy (`jobs adjudicate --apply` run against a .backup), carried into this store: only
    for a row that is still an eligible target here, whose cited page's stored text here hashes as the text the
    readers read, and whose hold began no later than the verdict. Everything else is left for a run on this store.
    apply: write (commit); else count only."""
    import sqlite3
    s = sqlite3.connect(f"file:{os.path.realpath(src)}?mode=ro", uri=True)
    rows = s.execute("SELECT deal_id, reason, verdict, why, url, page_hash, a_verdict, a_reason, b_verdict, b_reason, "
                     "b_quote, by, at FROM adjudication").fetchall()
    s.close()
    tg = {t["deal_id"]: t for t in targets(con, now, ids=[r[0] for r in rows], servable_only=servable_only)}
    res = {"in_copy": len(rows), "carried": 0, "not_target": 0, "page_changed": 0, "hold_newer": 0, "apply": apply,
           "by_verdict": {}}
    for r in rows:
        t = tg.get(r[0])
        if t is None:
            res["not_target"] += 1
            continue
        if r[2] != "none" and r[5] != _current_hash(con, r[4]):
            res["page_changed"] += 1
            continue
        if str(t.get("began") or "") > str(r[12] or ""):
            res["hold_newer"] += 1
            continue
        r = list(r)
        if r[2] == "serve":
            # the code facts as they are now (a rule added after the copy's run applies to its verdicts too)
            d = con.execute("SELECT title, summary, items, price, savings_abs, savings_pct, valid_to FROM deals WHERE "
                            "deal_id=?", (r[0],)).fetchone()
            code = {"past": past_dated(d[6], datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                    "no_amount": not stated_amount(dict(zip(("title", "summary", "items", "price", "savings_abs",
                                                             "savings_pct"), d[:6])))}
            if code["past"] or code["no_amount"]:
                r[2], r[3] = decide(code, {}, {})
                res["recoded"] = res.get("recoded", 0) + 1
        res["carried"] += 1
        res["by_verdict"][r[2]] = res["by_verdict"].get(r[2], 0) + 1
        if apply:
            con.execute("INSERT OR REPLACE INTO adjudication (deal_id, reason, verdict, why, url, page_hash, a_verdict, "
                        "a_reason, b_verdict, b_reason, b_quote, by, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
            if r[2] in ("drop", "split") and r[4] and (wants_reread({"verdict": r[6], "reason": r[7]},
                                                                    {"verdict": r[8]}) or "no price" in str(r[3])):
                from . import refresh
                q = refresh.request_reread(con, [r[4]], SOURCE, f"adjudicate {r[2]}: a reader says the terms differ "
                                           f"from the page", deal_id=r[0])
                res["reread_asked"] = res.get("reread_asked", 0) + q.get("asked", 0)
    if apply:
        con.commit()
    return res


def counts(con) -> dict:
    """{verdict: n} of the verdicts on file for rows still active, for refresh-status. Reads only."""
    try:
        return dict(con.execute("SELECT a.verdict, COUNT(*) FROM adjudication a JOIN deals d USING(deal_id) "
                                "WHERE d.status='active' GROUP BY a.verdict").fetchall())
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------------------------------------ `jobs adjudicate`
def add_parser(sub) -> None:
    p = sub.add_parser("adjudicate",
                       help="(2026-12-11, atlas/adjudicate.py) held rows that waited for a human read (still on page, "
                            "unlocated rewrites, unapplied verdicts, job marks) read by two independent machine "
                            "readers on the stored page text: both serve -> served, both reject -> dropped (stays "
                            "held, re-read on a schedule), else held. No fetch; model calls on the subscription. Dry "
                            "run unless --apply")
    p.add_argument("--apply", action="store_true", help="write the verdicts (default: read and print only)")
    p.add_argument("--ids", nargs="*", default=None, help="only these rows (still only when eligible)")
    p.add_argument("--reason", nargs="*", default=None, choices=list(ELIGIBLE), help="only these hold reasons")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--sample", type=int, default=None, help="a seeded random sample of the targets (a measurement)")
    p.add_argument("--seed", type=int, default=1211)
    p.add_argument("--redo", action="store_true", help="read rows again even when a current verdict is on file")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--report", default=None, help="append every row's full verdict (both readers) as JSON lines")
    p.add_argument("--exit-zero", action="store_true", help="exit 0 whatever the verdicts (the morning's step)")
    p.add_argument("--measure", default=None, metavar="REPORT",
                   help="no adjudication: the blind measure of the rows a --report file served (MEASURE_PROMPT; "
                        "fable, a model neither deciding reader uses, and opus), n = --measure-n seeded by --seed; "
                        "writes REPORT.measure.jsonl")
    p.add_argument("--measure-n", type=int, default=120)
    p.add_argument("--questions", default="v3", choices=("v2", "v3"),
                   help="(2026-12-14) the reader questions of --measure: v3 the user's reading (default), v2 stored terms")
    p.add_argument("--from-db", default=None, help="carry verdicts read on this store copy (rows still eligible here, "
                                                   "same page text); with --apply writes them")


def cli(a) -> int:
    from . import store
    con = store.connect()
    if a.from_db:
        print(json.dumps(import_verdicts(con, a.from_db, apply=a.apply), indent=1))
        return 0
    if a.measure:
        rows = [json.loads(x) for x in open(a.measure) if x.strip()]
        served = [r for r in rows if r.get("verdict") == "serve"]
        pick = random.Random(a.seed).sample(served, min(a.measure_n, len(served)))
        m = measure(con, [r["deal_id"] for r in pick], workers=a.workers or 8, report=a.measure + ".measure.jsonl",
                    urls={r["deal_id"]: r.get("url") for r in pick}, questions=a.questions)
        print(json.dumps({k: v for k, v in m.items() if k != "rows"}, indent=1))
        return 0
    res = run(con, ids=a.ids, limit=a.limit, sample=a.sample, seed=a.seed, workers=a.workers, apply=a.apply,
              redo=a.redo, reasons=a.reason, report=a.report)
    print(json.dumps({k: v for k, v in res.items() if k != "rows"}, indent=1))
    if a.exit_zero:
        return 0
    return 2 if res.get("stopped") else 0


# ------------------------------------------------------------------------------------------------ the blind measure
# A separate reader for measuring what the adjudicator releases (never used to decide): the fixed reader questions of
# the daily gate (docs/eval/QUESTIONS_v2.md, `served_row` labels), the row as the gate's packets show it (eval_gate
# Store.terms) and the WHOLE stored page text (head and tail when long), not the block or the window the deciding
# readers saw. Its own prompt and the readers' verdicts are never shown to it. right = correct | everyday_deal.
MEASURE_PROMPT = """You are one blind reader of a restaurant deals tool's output. Below are the fixed reader \
questions (the rules), then one packet: a venue, one row the tool serves (question type served_row) and the text of \
the page the row cites, read on {today}. Label the row by the rules, using only the packet.

=== READER QUESTIONS ===
{questions}
=== OWNER RULES ADDED SINCE (docs/PLAN.md wins over the questions where they differ) ===
- (owner, 2026-12-07, "super cheap stuff would work") a single item whose every stated price is under $5 is a deal even at its everyday menu price: label it `everyday_deal` when its terms are right (it is not `not_a_deal`).
=== PACKET (question type: served_row) ===
Venue: {venue} ({addr})
Row as served (JSON):
{row}

Page {url} (text as stored{cut}):
{text}
=== END ===
Give the served_row label and one sentence that quotes the page in exact words."""
MEASURE_LABELS = ("correct", "everyday_deal", "terms_wrong", "not_a_deal", "wrong_venue", "stale", "unjudgeable")
MEASURE_SCHEMA = {"type": "object", "properties": {"label": {"type": "string", "enum": list(MEASURE_LABELS)},
                                                   "reason": {"type": "string"}}, "required": ["label", "reason"]}
RIGHT = ("correct", "everyday_deal")
# (2026-12-14) the user's reading of a served row (docs/eval/QUESTIONS_v3.md), the precision headline since the eval
# audit (#258); v2 above is the stored-terms reading
V3_LABELS = ("ok", "ok_minor", "wrong_time", "wrong_price", "not_a_deal", "wrong_venue", "ended", "cant_tell")
V3_RIGHT = ("ok", "ok_minor")


def measure_questions(version: str = "v3") -> dict:
    """{text, labels, right, unjudged} of the reader questions `version` (v2: QUESTIONS_v2.md, v3: QUESTIONS_v3.md)."""
    from pathlib import Path
    v3 = version == "v3"
    q = Path(__file__).resolve().parents[2] / "docs" / "eval" / ("QUESTIONS_v3.md" if v3 else "QUESTIONS_v2.md")
    return {"text": q.read_text(), "labels": V3_LABELS if v3 else MEASURE_LABELS, "right": V3_RIGHT if v3 else RIGHT,
            "unjudged": ("cant_tell", "none") if v3 else ("unjudgeable", "none")}


def measure_packet(con, did: str, url: str | None = None, questions: str = "v2") -> dict | None:
    """(venue, addr, row JSON, url, page text) for the blind reader, or None without a stored page text. Reads only."""
    from . import eval_gate, page_store
    from pathlib import Path
    st = eval_gate.Store(con, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    t = st.terms(did)
    if not t:
        return None
    urls = ([url] if url else []) + [u for u in t["cited"] if u != url]
    for u in urls:
        try:
            text, _w = page_store.stored_text(con, u)
        except Exception:  # noqa: BLE001
            text = None
        if not text:
            continue
        cut = ""
        if len(text) > 28_000:
            text, cut = text[:20_000] + "\n[...]\n" + text[-8_000:], "; long: its first 20,000 and last 8,000 characters"
        v = con.execute("SELECT v.name, v.addr FROM deals d JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                        (did,)).fetchone()
        return {"venue": v[0] if v else "?", "addr": v[1] if v else "?", "row": json.dumps(t["terms"], indent=1,
                default=str), "url": u, "text": text, "cut": cut, "questions": measure_questions(questions)["text"]}
    return None


def measure(con, ids: list[str], models=("fable", "opus"), workers: int = 8, asker=None, report: str | None = None,
            urls: dict | None = None, questions: str = "v2") -> dict:
    """Blind labels for these rows by each model in `models` (same questions, separate calls). Returns per-model
    precision and the both-agree figures: {n, per_model: {m: {right, judged}}, both_right, either_wrong, rows}."""
    from concurrent.futures import ThreadPoolExecutor
    from . import store
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    QS = measure_questions(questions)
    schema = {**MEASURE_SCHEMA, "properties": {**MEASURE_SCHEMA["properties"],
                                               "label": {"type": "string", "enum": list(QS["labels"])}}}

    def one(did):
        c = store.connect()
        p = measure_packet(c, did, (urls or {}).get(did), questions)
        if p is None:
            return did, {m: {"label": QS["unjudged"][0], "reason": "no stored page text"} for m in models}
        prompt = MEASURE_PROMPT.format(today=today, **p)
        if questions == "v3":       # (v3 has its own labels and no owner-rules addendum beyond PLAN.md's)
            prompt = prompt.replace("Give the served_row label", "Give the served_row label (one of: "
                                    + ", ".join(QS["labels"]) + ")")
        got = {}
        for m in models:
            ans, meta = (asker or _ask)(prompt, schema, m)
            got[m] = ans if isinstance(ans, dict) and ans.get("label") in QS["labels"] else \
                {"label": "none", "reason": (meta or {}).get("error") or "no answer"}
        return did, got

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        got = list(ex.map(one, ids))
    out = {"n": len(got), "questions": questions, "per_model": {}, "rows": []}
    right, unj = QS["right"], QS["unjudged"]
    for m in models:
        labs = [g[m]["label"] for _d, g in got]
        judged = [x for x in labs if x not in unj]
        out["per_model"][m] = {"right": sum(x in right for x in judged), "judged": len(judged),
                               "labels": {k: labs.count(k) for k in set(labs)}}
    both = [(d, g) for d, g in got if all(g[m]["label"] not in unj for m in models)]
    out["both_judged"] = len(both)
    out["both_right"] = sum(all(g[m]["label"] in right for m in models) for _d, g in both)
    out["any_right"] = sum(any(g[m]["label"] in right for m in models) for _d, g in both)
    for d, g in got:
        out["rows"].append({"deal_id": d, **{m: g[m] for m in models}})
    if report:
        with open(report, "w") as f:
            for r in out["rows"]:
                f.write(json.dumps(r) + "\n")
    return out
