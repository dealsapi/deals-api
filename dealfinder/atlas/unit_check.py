"""The independent checker: re-reads an evidence unit against the row extracted from it; pass or fail
(2026-12-08; docs/DECISIONS.md "Evidence units, page-type routing and the extraction ledger";
docs/GRAPH-ARCHITECTURE.md section 6 item 4, PR 33). `jobs unit-check`; exit code 0 pass / 1 fail / 2 no verdict.

Independent of the reader (atlas/unit_read.py) on purpose: its own code (nothing here imports the reader or the
page-set parser), its own prompt (it is shown the LISTING a customer would see and asked yes / no questions about
the block; it never sees the reader's instructions or its JSON), and its own model (ATLAS_UNIT_CHECK_MODEL, default
`sonnet`; the reader's default is `haiku`). The exit code decides: a failed offer gets ONE repair read by the
reader, is checked again, and then goes to the needs_human queue (unit_read.read_page).

Two parts:
  facts(unit, offer)   code only: every price of the listing is in the unit's own text (block, headings, hours line,
                       fine print); a listing with days has day words there; a listing with hours has those hours
                       there. A miss is a fail with no model call.
  the model's read     is the listing's offer stated in the block (stated); is it a deal under the owner's rules or
                       one of the exclusions (class); are its prices, days and hours right; does fine print change
                       who can get it. pass = stated, class deal, nothing wrong.

scan(con, ...) is the checker's second duty: units the reader gave no offer for although they carry deal words and a
price. It asks only "does this block state an offer?" and queues a yes for a person. Units with an owner-exclusion
verdict (times_only_hh, per_user, other_location) are left out: those verdicts are final for the page text
(extraction_ledger rule 1), so the scan never re-queues what the owner ruled out.

A failed or rate-limited model call is never a verdict: {"verdict": "none"} (nothing is written on it).
"""
from __future__ import annotations

import hashlib
import json
import os
import re

MODEL = os.environ.get("ATLAS_UNIT_CHECK_MODEL") or "sonnet"
OMITS = "leaves out a condition: "        # how a verdict before 2026-12-22 failed a row for a missing limit alone
CLASSES = ("deal", "menu_price", "times_only_hh", "per_user", "other_location", "not_a_deal")
_DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_ABBR = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

PROMPT = """You are checking one listing of a restaurant deals guide against the text it was taken from. Be strict: \
the guide must not print anything the text does not say. Today is {today}.
Wrong is: another restaurant's or branch's deal, a deal that is over, no deal at all (a regular menu price, not food or \
drink), or a stated fact the text contradicts. A limit left out is not wrong: report it in 6.

VENUE: {venue} ({addr})
PAGE: {url}

TEXT (lower-cased, cut from the venue's own web page):
  headings above the block: {crumb}
  hours line above the block: {hours}
  fine print: {foot}
  block:
{body}
{context}
LISTING as a customer would see it:
  {listing}

Answer these about the LISTING, using only the TEXT. The listing shows only what the guide stores: days or hours "not listed" are left out, not wrong (report them in 6), no dates means a standing offer; its name does not add a term it leaves out.
1. stated: does the text state this offer (the same thing on offer)? true / false.
2. class: what the text's offer is under these rules (the first that fits decides):
   - not_a_deal: a cash discount or card surcharge; an event with no price or discount, tickets, catering or party \
packages, gift cards, hiring, a closure; food or drink priced only for the people at a ticketed or booked class, \
workshop, tasting or session (a paint-and-sip class's wine, a cooking class's drinks); a promotion tied to a game's \
or an event's outcome (a price per touchdown); a dish of the day ("today's special", "soup of the day", "pizza of the \
month", "chef's feature") with no weekday or date stated and no saving; a holiday or seasonal set menu at a plain \
price; a set or prix-fixe menu at its normal price every service.
   - per_user: for one person or one time: a sign-up, app-download, first-order, birthday, referral or points reward.
   - times_only_hh: a happy hour with days or hours but no price or discount in the text.
   - other_location: the text says the offer is at, or valid only at, a different branch, outlet or city than the venue above.
   - deal: a price, discount or freebie tied to a time or a condition any customer can meet (a happy hour WITH a \
price or discount, an item named for a weekday such as "taco tuesday $2 tacos", stated days or hours, dates, "with \
any entree", "for students / military / seniors", "at the bar", online or pickup orders open to anyone); or an always-on offer that states a saving or a \
regular price ("2 for 1", "half off", "$5 off", "reg. $18"), or calls itself a deal, value, special price, everyday \
special or bundle, or is a price for several items under a "specials" heading.
   - menu_price: anything else with a price: an item, combo, platter or family meal at its everyday price, a single \
dish under a "specials" or "features" heading, a drinks list, a kids' menu dish at its menu price, dishes a menu \
serves only on some days or hours at their menu prices (a taco menu "available wed - fri").
3. prices_right: are all prices and discounts in the listing the ones the text gives for these items? true / false \
/ null when the listing has none.
4. days_right: are the days the listing names (null when not listed) days the text gives for THIS offer (its own \
line, or the heading or hours line it sits under)? false only when the listing names a day the text does not \
give this offer. Fewer of the text's days than it states is fine. On \
an events page or calendar, an event's date is not a weekly day: a listing that makes one dated event a weekly or \
daily offer has wrong days (a food or drink price on a calendar may repeat weekly: null). A brunch, lunch or happy-hour offer whose heading or section names its days keeps them.
5. hours_right: the same for the hours the listing names ("all day" is one; null when not listed): false only when it names an hour the text \
does not give this offer; a start or an end left out is not wrong. \
A meal named without clock hours ("lunch special") is kept when the listing names it. Judge the "when" line, not the \
headline schedule.
6. missing_condition: a limit the text puts on THIS offer (its own line, or a line over the whole list it is in) that the \
listing does not state (bar only, dine-in only, with an entree, members, students, a code, a minimum, online / app / \
pickup only, one per table, holidays excluded; the days or hours the text keeps it to when the listing has them "not \
listed", copied with "only" after them), in the text's own words, a few words each, ";" between; else null.
7. foreign_condition: words of the listing's condition that the text puts on another offer, menu, section or day and not \
on this one, copied from the listing; else null.
8. current: is the offer on in this season, by the dates, posting dates and closed periods in the text? true when the \
text has none; false when it is over or off now; null when you cannot tell.
9. real: is it a deal on food or drink: a stated saving, a freebie, a happy hour, a price kept for certain days or hours, or \
a combo or special the restaurant itself offers as a deal? false for plain menu prices (dishes on a menu or board; \
anything, combos too, priced only "from" or "starting at" an amount with no saving; drinks to take home at their price; \
whatever the heading) and for an activity; null when you cannot tell.
10. note: one short sentence saying what is wrong, or "ok"."""

SCAN_PROMPT = """Below is a block of text cut from a restaurant's own web page (lower-cased), with the headings \
above it. A first reader found NO deal in it. Check that.

A deal is a saving or special price any walk-in customer can get: a happy hour WITH a price or discount, a priced \
day special, a percent or amount off, buy-one-get-one, kids eat free, a free item with a purchase, a special-priced \
combo. NOT deals: everyday menu prices, a happy hour with only its times, sign-up / app / birthday / first-order \
rewards, events and tickets, catering, gift cards, another location's offers.

VENUE: {venue} ({addr})
headings: {crumb}
hours line: {hours}
block:
{body}

Does the block state at least one deal? If yes, copy the exact words that state it."""


def checker_id(model: str | None = None) -> str:
    return "check:" + hashlib.sha1(PROMPT.encode()).hexdigest()[:8] + ":" + (model or MODEL)


def _schema() -> dict:
    tf = {"type": ["boolean", "null"]}
    return {"type": "object", "properties": {
        "stated": {"type": "boolean"}, "class": {"type": "string", "enum": list(CLASSES)},
        "prices_right": tf, "days_right": tf, "hours_right": tf,
        "missing_condition": {"type": ["string", "null"]}, "foreign_condition": {"type": ["string", "null"]},
        "current": tf, "real": tf, "note": {"type": "string"}},
        "required": ["stated", "class", "prices_right", "days_right", "hours_right", "missing_condition",
                     "foreign_condition", "current", "real", "note"]}


def _scan_schema() -> dict:
    return {"type": "object", "properties": {"states_deal": {"type": "boolean"},
                                             "words": {"type": ["string", "null"]}},
            "required": ["states_deal", "words"]}


# ------------------------------------------------------------------------------------------------ the listing (pure)
def _clock(hm: str | None) -> str | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hm or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), m.group(2)
    return f"{(h % 12) or 12}{':' + mi if mi != '00' else ''}{'am' if h < 12 else 'pm'}"


def _days(days) -> str:
    ds = sorted({int(d) for d in days or [] if isinstance(d, int) and 0 <= d <= 6})
    if not ds:
        return ""
    if len(ds) == 7:
        return "every day"
    return ", ".join(_DAY_NAMES[d].capitalize() for d in ds)


def listing(offer: dict) -> str:
    """The row as a customer would read it: what, for how much, when, with what condition. Pure."""
    parts = [str(offer.get("label") or offer.get("title") or "").strip()]
    items = [f"{i.get('name')} ${i['price']:g}" if isinstance(i.get("price"), (int, float)) else str(i.get("name"))
             for i in offer.get("items") or [] if isinstance(i, dict) and i.get("name")]
    if items:
        parts.append("items: " + "; ".join(items[:14]))
    whens = []
    stored = bool(offer.get("stored"))
    for w in offer.get("windows") or []:
        d, s, e = _days(w.get("days")), _clock(w.get("start")), _clock(w.get("end"))
        t = f"{s} to {e}" if s and e else (f"from {s}" if s else (f"until {e}" if e else "all day" if w.get("all_day") else ""))
        if stored:      # (2026-12-22) what the row leaves out is shown as left out, as an answer shows it: not "every day"
            whens.append(f"{d or 'days not listed,'} {t or 'hours not listed'}")
        else:
            whens.append(" ".join(x for x in (d, t) if x) or "no days or hours given")
    none_said = "days not listed, hours not listed" if stored else "no days or hours given"
    parts.append("when: " + (" | ".join(whens) if whens else none_said))
    h = offer.get("headline")
    if h and not offer.get("headline_unsaid"):
        hd, hs, he = _days(h.get("days")), _clock(h.get("start")), _clock(h.get("end"))
        ht = " ".join(x for x in (hd, f"{hs} to {he}" if hs and he else (f"from {hs}" if hs else
                                                                          (f"until {he}" if he else ""))) if x)
        if ht and not any(w.startswith(ht) for w in whens):
            parts.append("headline schedule: " + ht)
    if offer.get("valid_from") or offer.get("valid_to"):
        parts.append(f"dates: {offer.get('valid_from') or '?'} to {offer.get('valid_to') or '?'}")
    if offer.get("gates") and not stored:
        parts.append("for: " + ", ".join(str(g) for g in offer["gates"]))
    if offer.get("conditions"):
        parts.append("condition: " + str(offer["conditions"]))
    if offer.get("channel") and offer["channel"] not in ("in_store",):
        parts.append("channel: " + str(offer["channel"]))
    if offer.get("code"):
        parts.append("code: " + str(offer["code"]))
    return "\n  ".join(p for p in parts if p)


def stored_listing(con, deal_id: str) -> dict | None:
    """(round 2, 2026-12-09) The row AS STORED, in the shape listing() reads: what the write path kept of an offer
    (ingest's title, summary, items, schedule, gates and conditions), not what the reader said. The checker judges
    this, so a term the write path drops (a happy hour's days, "dine-in only", a military gate) fails here. Read from
    the store's own tables (deals, time_window, tags, conditions.of), never from the reader. None when the row is not
    there. Reads only."""
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    try:
        items = json.loads(d.get("items") or "[]")
    except ValueError:
        items = []
    items = [i if isinstance(i, dict) else {"name": str(i), "price": None} for i in items or []]
    wins = []
    from . import rank, windows
    said = rank._ALLDAY_ONLY.search(f"{d.get('title')}. {d.get('summary')}")         # as rank.window_views reads it
    sig = None
    for days, st, en, basis, hours, sig in con.execute("SELECT days, start_time, end_time, days_basis, hours_basis, sig FROM "
                                                       "time_window WHERE deal_id=? ORDER BY ord", (deal_id,)):
        try:
            ds = json.loads(days) if days else None
        except ValueError:
            ds = None
        # a window whose days the page does not state carries none (served as every day, judged as not stated)
        wins.append({"days": None if basis == "unstated" else (list(range(7)) if basis == "daily" or not ds else ds),
                     "start": st, "end": en, **({"all_day": True} if said and hours == "all_day" and ds and ds not in [w["days"] for w in wins] else {})})
    try:
        ds = json.loads(d["days"]) if d.get("days") else None
    except ValueError:
        ds = None
    # the row's own headline schedule (deals.days / start_time / end_time), which an answer says only without windows
    # that match the row (windows.attach): beside them it is shown to nobody, nor here
    head = {"days": ds, "start": d.get("start_time"), "end": d.get("end_time")}
    unsaid = bool(sig) and sig == windows.row_sig(windows._with_tags(con, [dict(d)])[0])
    if not wins and (ds or d.get("start_time") or d.get("end_time")):
        wins = [{"days": ds, "start": d.get("start_time"), "end": d.get("end_time")}]
    gates = [v for (v,) in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='gate' ORDER BY value",
                                       (deal_id,))]
    conds = []
    try:
        from . import conditions as _conditions
        conds = [str(c.get("text") or c.get("kind") or c) if isinstance(c, dict) else str(c)
                 for c in _conditions.of(con, deal_id)]
    except Exception:  # noqa: BLE001 - no stored conditions: the summary still carries the reader's condition
        conds = []
    summary = str(d.get("summary") or "")
    title = str(d.get("title") or "")
    return {"title": title, "label": title, "summary": summary if summary and summary != title else None,
            "items": items, "windows": wins, "valid_from": d.get("valid_from"), "valid_to": d.get("valid_to"),
            "gates": gates, "conditions": "; ".join(conds) or None, "channel": d.get("channel"),
            "code": d.get("code"), "headline": head, "headline_unsaid": unsaid, "stored": True}


def unit_words(unit: dict) -> str:
    """Everything the unit says: block, headings, hours line, fine print, and (round 2) `context`, the page's own
    words around a quote the listing cites from outside the block. Lower-cased, single spaces. Pure."""
    s = " ".join([str(unit.get("body") or "")] + [str(x) for x in unit.get("breadcrumb") or []] +
                 [str(unit.get("hours") or "")] + [str(x) for x in unit.get("footnotes") or []] +
                 [str(unit.get("context") or "")] + [t for _u, t in unit.get("cited") or []])
    return re.sub(r"\s+", " ", s.lower())


def _price_in(p: float, text: str) -> bool:
    whole = float(p) == int(p)
    forms = {f"{p:.2f}", f"{p:g}"} | ({str(int(p))} if whole else set())
    if p < 1:
        forms |= {f"{int(round(p * 100))}¢", f"{int(round(p * 100))} cent", f"{int(round(p * 100))}-cent",
                  f"{int(round(p * 100))}cent", f".{int(round(p * 100)):02d}"}
    for f in forms:
        # not a clock time ("4pm", "4:30", "4 - 7pm") and not part of a longer number
        if re.search(rf"(?<![\d.:]){re.escape(f)}(?![\d]|\s?(?:am|pm|a\.m|p\.m)\b|:\d|\s?(?:-|–|to)\s?\d{{1,2}}(?::\d\d)?\s?(?:am|pm))",
                     text):
            return True
    return False


def _hour_in(hm: str, text: str) -> bool:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hm)
    if not m:
        return True
    h, mi = int(m.group(1)), m.group(2)
    h12 = (h % 12) or 12
    if (h, mi) == (12, "00") and "noon" in text or (h, mi) in ((0, "00"), (24, "00")) and "midnight" in text:
        return True
    # 0? (2026-12-20): a zero-padded clock ("04:00 pm - 09:00 pm", "02:00 am", "09:00") is the same hour; without it
    # the lookbehind saw the pad as part of a longer number and every padded hour of a page failed the row
    pats = [rf"(?<![\d:])0?{h12}:{mi}", rf"(?<![\d:])0?{h}:{mi}",
            rf"(?<![\d:.$])0?{h12}\.{mi}\s?(?:am|pm|a\.m|p\.m)"]       # "2.30pm"
    if mi == "00":
        pats += [rf"(?<![\d:.$])0?{h12}\s?(?:am|pm|a\.m|p\.m|a\b|p\b)", rf"(?<![\d:.$])0?{h12}\s?(?:-|–|to|til|till|until)",
                 rf"(?:-|–|to|til|till|until)\s?{h12}(?![\d:])"]
    return any(re.search(p, text) for p in pats)


def facts(unit: dict, offer: dict) -> list[str]:
    """Code-only checks of a listing against its unit: the problems found ([] = none). Pure.
      price_not_in_unit:<p>   a listed price is nowhere in the unit's text
      days_not_in_unit        the listing gives days and the unit has no weekday or daily word at all
      hours_not_in_unit:<hm>  a listed hour is nowhere in the unit's text"""
    t = unit_words(unit)
    out = []
    for i in offer.get("items") or []:
        p = i.get("price") if isinstance(i, dict) else None
        if isinstance(p, (int, float)) and p > 0 and not _price_in(float(p), t):
            out.append(f"price_not_in_unit:{p:g}")
    has_day_word = any(d in t for d in _DAY_ABBR) or bool(
        re.search(r"\bdaily\b|every ?day|\bnightly\b|weekdays?|weekends?|all week|7 days|every night|"
                  r"\bm\s?-\s?(?:f|th|sa|su)\b", t))      # "m-f 5-7 pm"
    for w in offer.get("windows") or []:
        if w.get("days") and not has_day_word:
            out.append("days_not_in_unit")
            break
    for w in offer.get("windows") or []:
        for hm in (w.get("start"), w.get("end")):
            if hm and not _hour_in(str(hm), t):
                out.append(f"hours_not_in_unit:{hm}")
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------------------------------------ the check
def judge(ans: dict) -> tuple[str, str]:
    """(pass | fail, reason) from the model's answers. Pure."""
    wrong = []
    if not ans.get("stated"):
        wrong.append("the text does not state this offer")
    if ans.get("class") != "deal":
        wrong.append(f"the text's offer is {ans.get('class')}, not a deal")
    for k, name in (("prices_right", "prices"), ("days_right", "days"), ("hours_right", "hours")):
        if ans.get(k) is False:
            wrong.append(f"{name} do not match the text")
    for k, why in (("current", "over, or not on in this season"), ("real", "not a deal on food or drink")):
        if ans.get(k) is not True:
            wrong.append(why if ans.get(k) is False else f"cannot tell: {why}")
    if wrong:
        note = str(ans.get("note") or "").strip()
        return "fail", "; ".join(wrong) + (f" ({note[:160]})" if note and note.lower() != "ok" else "")
    return "pass", "ok"


def cited_text(unit: dict) -> str:
    """The row's other cited pages, as both readers see them. Pure."""
    return "".join(f"\nANOTHER PAGE THE LISTING CITES ({u}):\n{t}\n" for u, t in unit.get("cited") or [])


def check(venue: dict, unit: dict, offer: dict, model: str | None = None, asker=None) -> dict:
    """One listing against its unit: {"verdict": pass | fail | none, "reason", "class", "by", "at", "facts"}.
    Code checks first (a miss fails with no model call), then one model call. `none`: no verdict (the call failed or
    a usage limit; `usage_limit` is set then). Never raises."""
    from . import store
    by = checker_id(model)
    out = {"by": by, "at": store.now_iso(), "class": None}
    f = facts(unit, offer)
    out["facts"] = f
    if f:
        return dict(out, verdict="fail", reason="not in the unit's text: " + ", ".join(f))
    context = f"  more of the same page, around the words the listing cites:\n{unit['context']}\n" if unit.get("context") else ""
    context += cited_text(unit)
    if unit.get("elsewhere"):
        context += (f"\nAnother listing from this same page was refused as another place's: {unit['elsewhere']}\nDecide whether "
                    "that holds for the whole page, and so for this offer too, or only for that listing.\n")
        if unit.get("own_address"):
            context += (f"The page prints the checked venue's own address too: {' ... '.join(unit['own_address'])}\nThen a page title "
                        "or web address that names another place is not enough: the text must keep this offer to that place.\n")
    prompt = PROMPT.format(today=out["at"][:10], venue=venue.get("name") or "?", addr=venue.get("addr") or "address unknown",
                           url=unit.get("url") or "?", crumb=" > ".join(unit.get("breadcrumb") or []) or "(none)",
                           hours=unit.get("hours") or "(none)", foot=" | ".join(unit.get("footnotes") or []) or "(none)",
                           body=str(unit.get("body") or ""), listing=listing(offer),
                           context=context)
    ans, meta = (asker or _ask)(prompt, _schema(), model or MODEL)
    out["cost_usd"] = meta.get("cost_usd")
    if ans is None:
        return dict(out, verdict="none", reason=meta.get("error") or "no answer",
                    usage_limit=bool(meta.get("usage_limit")))
    v, why = judge(ans)
    return dict(out, verdict=v, reason=why, answer=ans, **{"class": ans.get("class")})


def _ask(prompt: str, schema: dict, model: str) -> tuple[dict | None, dict]:
    from .. import llm
    meta: dict = {}
    if llm.backend() != "cli":
        return None, {"error": f"the checker runs on the claude -p subscription path only (DEALFINDER_LLM={llm.backend()})"}
    try:
        got = llm.extract(prompt, schema, model=model, timeout=150, meta=meta, offpath=True)
    except Exception as ex:  # noqa: BLE001 - no answer is no verdict
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:200]}"
        if "usage_limit" in str(ex) or llm.usage_limited():
            meta["usage_limit"] = True
        return None, meta
    if not isinstance(got, dict):
        meta["error"] = "no answer"
        return None, meta
    return got, meta


# ------------------------------------------------------------------------------------------------ the scan
def scan_candidates(con, limit: int | None = None) -> list[dict]:
    """Units for the scan: read, verdict not_a_deal or menu_price, an offer word AND a price in the block, not yet
    scanned, and NOT under an owner-exclusion verdict of their own or of any of their offers (extraction_ledger rule
    1). Reads only."""
    from . import evidence_units as E, extraction_ledger as L
    if not L.has_tables(con) or not E.has_table(con):
        return []
    rows = [dict(r) for r in con.execute(
        "SELECT l.unit_id, l.verdict, l.reason, u.page_hash, u.url, u.owner, u.signals FROM extraction_ledger l "
        "JOIN evidence_unit u ON u.unit_id=l.unit_id WHERE l.verdict IN ('not_a_deal', 'menu_price') AND "
        "l.state='final' AND COALESCE(l.reason, '') NOT LIKE '%scan:%' ORDER BY l.read_at")]
    skip = L.excluded(con, [r["unit_id"] for r in rows])
    out = []
    for r in rows:
        try:
            sig = json.loads(r["signals"] or "{}")
        except ValueError:
            sig = {}
        if r["unit_id"] in skip or not (sig.get("H") and sig.get("P")):
            continue
        out.append(r)
        if limit and len(out) >= limit:
            break
    return out


def scan(con, limit: int | None = None, model: str | None = None, asker=None) -> dict:
    """Ask, for each candidate unit, whether it states a deal after all. A yes puts the unit in the needs_human queue
    (state needs_human, reason `scan: checker sees an offer`); a no is recorded (`scan: none`), so a unit is scanned
    once per page text. Stops at a usage limit. Caller commits."""
    from . import evidence_units as E
    res = {"candidates": 0, "asked": 0, "sees_offer": 0, "agrees": 0, "no_verdict": 0}
    cands = scan_candidates(con, limit)
    res["candidates"] = len(cands)
    for c in cands:
        units = {u["unit_id"]: u for u in E.units_of(con, c["page_hash"], c["url"])}
        u = units.get(c["unit_id"])
        if not u or not u.get("body"):
            continue
        v = con.execute("SELECT name, addr FROM venues WHERE venue_id=?", (c["owner"],)).fetchone()
        prompt = SCAN_PROMPT.format(venue=(v[0] if v else "?"), addr=(v[1] if v and v[1] else "address unknown"),
                                    crumb=" > ".join(u.get("breadcrumb") or []) or "(none)",
                                    hours=u.get("hours") or "(none)", body=u["body"])
        ans, meta = (asker or _ask)(prompt, _scan_schema(), model or MODEL)
        if ans is None:
            res["no_verdict"] += 1
            if meta.get("usage_limit"):
                res["stopped"] = "usage_limit"
                break
            continue
        res["asked"] += 1
        words = re.sub(r"\s+", " ", str(ans.get("words") or "").lower()).strip()
        sees = bool(ans.get("states_deal")) and len(words) >= 8 and \
            re.sub(r"[^a-z0-9$%]", "", words[:60]) in re.sub(r"[^a-z0-9$%]", "", unit_words(u))
        if sees:
            res["sees_offer"] += 1
            con.execute("UPDATE extraction_ledger SET state='needs_human', reason=COALESCE(reason, '') || ? WHERE "
                        "unit_id=?", (" | scan: checker sees an offer", c["unit_id"]))
        else:
            res["agrees"] += 1
            con.execute("UPDATE extraction_ledger SET reason=COALESCE(reason, '') || ? WHERE unit_id=?",
                        (" | scan: none", c["unit_id"]))
    return res


# ------------------------------------------------------------------------------------------------ `jobs unit-check`
def recheck(con, limit: int | None = None, model: str | None = None, asker=None) -> dict:
    """Check ledger offers with verdict `deal` that have no check on file (rows a run wrote with --no-check, or
    before the checker existed), never one in the needs_human queue. Records the check; a fail moves the offer to needs_human (the stored row, if any,
    is NOT touched here: a person decides). Caller commits."""
    from . import evidence_units as E, store
    res = {"checked": 0, "pass": 0, "fail": 0, "none": 0}
    rows = [dict(r) for r in con.execute(
        "SELECT o.unit_id, o.n, o.offer, o.owner, u.page_hash, u.url FROM extraction_offer o JOIN evidence_unit u "
        "ON u.unit_id=o.unit_id WHERE o.verdict='deal' AND o.offer IS NOT NULL AND "
        "COALESCE(o.check_verdict, 'none') = 'none' AND o.state != 'needs_human' AND "
        "COALESCE(o.action, 'none') IN ('dry_run', 'none', 'written') ORDER BY o.at LIMIT ?", (limit or 100000,))]
    for r in rows:
        u = {x["unit_id"]: x for x in E.units_of(con, r["page_hash"], r["url"])}.get(r["unit_id"])
        if not u:
            continue
        v = con.execute("SELECT name, addr FROM venues WHERE venue_id=?", (r["owner"],)).fetchone()
        c = check({"name": v[0] if v else None, "addr": v[1] if v else None}, u, json.loads(r["offer"]), model, asker)
        res["checked"] += 1
        res[c["verdict"]] += 1
        if c.get("usage_limit"):
            res["stopped"] = "usage_limit"
            break
        if c["verdict"] == "none":
            continue
        con.execute("UPDATE extraction_offer SET check_verdict=?, check_reason=?, check_by=?, check_at=?, state=? "
                    "WHERE unit_id=? AND n=?",
                    (c["verdict"], str(c.get("reason"))[:300], c["by"], store.now_iso(),
                     "final" if c["verdict"] == "pass" else "needs_human", r["unit_id"], r["n"]))
        # (review 2026-12-08) never on a needs_human row: the queue (matches_hold, twin_of_hold, prior_exclusion,
        # unplaced ...) is left out by the query above, so a pass here cannot empty it
    return res


def add_parser(sub) -> None:
    p = sub.add_parser("unit-check",
                       help="(2026-12-08, atlas/unit_check.py) the independent checker over the extraction ledger: "
                            "re-check unchecked deal offers, and --scan units with deal words and no offer (owner "
                            "exclusions left out). Exit 0 all pass, 1 a fail or a queued unit, 2 no verdict. No "
                            "fetch; model calls on the subscription. Needs ATLAS_EVIDENCE_UNITS=1")
    p.add_argument("--scan", action="store_true", help="also scan no-offer units that carry deal words and a price")
    p.add_argument("--limit", type=int, default=None)


def cli(a) -> int:
    from . import evidence_units as E, netguard, store
    if not E.on():
        print("ATLAS_EVIDENCE_UNITS is off: the unit pipeline does nothing (set ATLAS_EVIDENCE_UNITS=1)")
        return 2
    con = store.connect()
    with netguard.store_only("unit-check", allow_llm=True):
        res = {"recheck": recheck(con, a.limit)}
        con.commit()
        if a.scan and not res["recheck"].get("stopped"):
            res["scan"] = scan(con, a.limit)
            con.commit()
    print(json.dumps(res, indent=1))
    if res["recheck"].get("stopped") or (res.get("scan") or {}).get("stopped") or res["recheck"]["none"] or \
            (res.get("scan") or {}).get("no_verdict"):
        return 2
    if res["recheck"]["fail"] or (res.get("scan") or {}).get("sees_offer"):
        return 1
    return 0
