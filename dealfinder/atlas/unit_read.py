"""Read evidence units: one verdict for every unit, new rows only through the checker and the page-set write path
(2026-12-08; docs/DECISIONS.md "Evidence units, page-type routing and the extraction ledger";
docs/GRAPH-ARCHITECTURE.md section 6, PRs 32-34). Switch ATLAS_EVIDENCE_UNITS, default OFF. `jobs unit-read`.

For a stored page (no fetch: the job runs inside netguard.store_only with model calls allowed):
  1. units    evidence_units.build: the page's offer blocks, each with its headings, hours line and fine print
  2. route    evidence_units.page_type picks the reader's instructions (TYPE_NOTES): a menu page's dish prices are
              menu prices, an events page needs dates, a PDF's columns may be interleaved, an image page cannot be
              read here
  3. read     one model call (`claude -p`, subscription) per few units: every offer a unit states, with its kind,
              schedule, items and the exact words it rests on; and one verdict for every unit that states none
  4. verdict  the model's kind is tightened by code, never loosened (verdict_of): quotes must be on the page word
              for word (page_set.clean_offer); no price or discount -> times_only_hh / not_a_deal; not_deal.classify
              -> per_user (never stored) or not_a_deal; limited to other locations or another location's page ->
              other_location; a quote that had an owner-exclusion verdict before -> needs_human
  5. place    against the venue's stored rows (page_set.reconcile, read only): the offer is a stored row (served ->
              already_stored; held, rejected, expired or under an owner decision -> needs_human, NEVER released or
              revived), or it is new
  6. check    a new offer goes to the independent checker (atlas/unit_check.py: other code, other prompt, other
              model). Fail -> ONE repair read with the checker's objection -> checked again -> else needs_human
  7. write    --apply only: page_set.apply with the single action `new` (ingest, the write point's own rules, the
              serving tier). Nothing here rewrites, retires, revives or releases a stored row
  8. ledger   extraction_ledger: every unit and every offer, with the verdict, the action and the check

A failed model call or a usage limit is never a verdict: the units stay `unread` and the run stops at the first
usage-limit answer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone

from . import evidence_units as E, extraction_ledger as L, page_set as P

MODEL = os.environ.get("ATLAS_UNIT_READ_MODEL") or "haiku"
BATCH_UNITS = 6
BATCH_CHARS = 9000
SOURCE = "unit-read"
EXTRA_KINDS = ("per_user", "other_location")        # besides page_set.KINDS
UNIT_VERDICTS = ("offer", "regular_menu", "times_only", "per_user", "other_location", "event_only", "not_an_offer")

TYPE_NOTES = {
    "happy_hour": "This is a happy-hour page. A happy hour is an offer only with a price or a discount stated for "
                  "it; its days and hours often stand in a heading or an hours line above the price list.",
    "specials": "This is a specials page. Each weekday's special is its own offer with that day; a dated one-off "
                "needs its dates.",
    "menu": "This is a MENU page. A dish with its everyday price is regular_menu, however cheap. Only what the menu "
            "itself sets apart as a special, a happy hour, a combo at a special price or a discount is an offer.",
    "events": "This is an events page. An event with no price or discount for food or drink is event_only; tickets, "
              "cover and classes are not_an_offer. A dated offer needs valid_from and valid_to.",
    "pdf": "This text came out of a PDF: columns may be interleaved, so a price can stand a few words away from its "
           "item. Pair them only when the block makes the pairing clear.",
    "image": "The page shows its offers in a picture; only image names and captions are in the text. List an offer "
             "only when the text itself states its terms.",
    "home": "This is a home page. A banner or a line about a special is an offer only with its terms stated here.",
    "other": "",
}

PROMPT = """Today is {weekday} {today}. Below are numbered BLOCKS cut from one page of a restaurant or bar's own \
website (lower-cased visible text). Each block comes with the HEADINGS above it on the page, the HOURS LINE that \
states its days and hours when that line stands outside the block, and the FINE PRINT found with it.

Venue: {venue} | address: {addr} | page: {url}
{type_note}

For EVERY block, list every offer it states that a customer of THIS venue can get. An offer states a saving or a \
special price a customer can act on: a happy hour WITH its prices or discount, a day special with its price \
("taco tuesday $2 tacos"), a percent or amount off, buy-one-get-one, a free item with a purchase, kids eat free, a \
bundle or set menu presented as a special at a stated price, a student / military / senior discount, a discount on \
online or pickup orders open to anyone ("5% off online orders": an offer with its channel in `conditions`, not \
per_user).

One special is ONE offer, however many items it lists: a happy hour with ten priced drinks, a lunch special \
with eight choices or a "daily specials" block for one day is a single offer whose `items` hold the choices and \
prices. Never list one offer per dish. But a list of separate deals, each its own bundle at its own price ("pizza \
deals: 2 large pizzas & soda $28.10; large pizza, 10 wings & soda $31.20"), is one offer per deal. Two offers are separate only when their days, hours or terms differ \
(Monday's special and Tuesday's special; the food happy hour 3-6 and the late-night one 9-close).

Give each offer a `kind`. These kinds are NOT deals; list them too when the block is about them, so the block is \
accounted for:
- regular_menu: a dish or drink at its everyday menu price.
- times_only: a happy hour or special named with days or hours but with NO price or discount stated for it \
anywhere in the block, its headings or its hours line.
- per_user: an offer for one person or one time only: a reward for signing up, joining a list or a rewards \
programme, downloading an app, a first-order or first-visit discount, a birthday reward, a referral reward, points. \
(An offer every member gets on stated days is NOT per_user: it is an offer with a gate.)
- other_location: the block says the offer is at another branch, outlet or city than this venue's address.
- event_only: an event with no stated price or discount (trivia, live music).
- not_an_offer: hiring, gift cards, catering, private events, tickets, merchandise, opening hours, policies.

For each offer give:
- unit: the number of the block it is in.
- label: what the offer is, with its prices, WITHOUT days, dates or hours (at most 70 characters).
- kind, deal_type.
- items: each item with its stated price (null when no price is given) and its regular price when stated.
- windows: one entry per distinct schedule. days: weekdays as numbers Mon=0 .. Sun=6 as the block, its headings or \
its hours line state them ("daily" / "every day" = all seven), or null when no days are stated. start and end: \
HH:MM 24h, or null when not stated. Never copy one day's hours to another day.
- valid_from, valid_to: ISO dates for an offer on stated dates only, else null.
- gates: requirements stated for it, from: {gates}; [] when none.
- conditions: other stated conditions, from the block or its fine print (dine-in only, bar only, with an entree), \
or null.
- locations: when the block limits the offer to some locations of a business with several, their names; else [].
- quotes: the exact words that state this offer, copied character for character from the BLOCK, a HEADING or the \
HOURS LINE: the words with its items and prices, and the words that give its days and hours. An offer whose quotes \
are not in the text is discarded.

Then, in `units`, give ONE verdict for every block number: "offer" when you listed at least one real offer for it, \
else the kind that best says why it has none. Use only the text below: no outside knowledge, no guessing."""


def reader_id(model: str | None = None) -> str:
    return "unit:" + hashlib.sha1(PROMPT.encode()).hexdigest()[:8] + ":" + (model or MODEL)


def schema() -> dict:
    s = P.schema()
    item = s["properties"]["offers"]["items"]
    item = {**item, "properties": {**item["properties"], "unit": {"type": "integer"},
                                   "kind": {"type": "string", "enum": list(P.KINDS) + list(EXTRA_KINDS)}},
            "required": ["unit"] + list(item["required"])}
    return {"type": "object", "properties": {
        "offers": {"type": "array", "items": item},
        "units": {"type": "array", "items": {"type": "object", "properties": {
            "unit": {"type": "integer"}, "verdict": {"type": "string", "enum": list(UNIT_VERDICTS)}},
            "required": ["unit", "verdict"]}}},
        "required": ["offers", "units"]}


def render(units: list[dict]) -> str:
    """The blocks as the reader sees them, numbered by their place in `units`. Pure."""
    out = []
    for i, u in enumerate(units):
        out.append(f"=== BLOCK {i}\nHEADINGS: {' > '.join(u.get('breadcrumb') or []) or '(none)'}\n"
                   f"HOURS LINE: {u.get('hours') or '(none outside the block)'}\n"
                   f"FINE PRINT: {' | '.join(u.get('footnotes') or []) or '(none)'}\nBLOCK:\n{u.get('body') or ''}" +
                   (f"\nMORE OF THE SAME PAGE (around words cited from outside the block):\n{u['context']}"
                    if u.get("context") else ""))
    return "\n\n".join(out)


def batches(units: list[dict]) -> list[list[dict]]:
    """Units grouped for one call each: at most BATCH_UNITS and about BATCH_CHARS characters. Pure."""
    out, cur, used = [], [], 0
    for u in units:
        n = len(u.get("body") or "")
        if cur and (len(cur) >= BATCH_UNITS or used + n > BATCH_CHARS):
            out.append(cur)
            cur, used = [], 0
        cur.append(u)
        used += n
    if cur:
        out.append(cur)
    return out


def ask(venue: dict, url: str, ptype: str, units: list[dict], today: datetime, hint: str | None = None,
        model: str | None = None) -> tuple[dict | None, dict]:
    """One model call over a few units (llm.extract, `claude -p`, no tools). (None, meta with `error`) on failure;
    meta['usage_limit'] when the subscription's limit answered."""
    from .. import llm
    from . import discover
    prompt = PROMPT.format(weekday=today.strftime("%A"), today=today.strftime("%Y-%m-%d"),
                           venue=venue.get("name") or "?", addr=venue.get("addr") or "unknown", url=url,
                           type_note=TYPE_NOTES.get(ptype) or "", gates=", ".join(discover.GATE_VOCAB))
    if hint:
        prompt += ("\n\nA reviewer read your first answer for this block against the block and objected: "
                   f"{hint}\nRead the block again and answer afresh; keep what the text supports, drop what it "
                   "does not.")
    prompt += "\n\n" + render(units)
    meta: dict = {}
    if llm.backend() != "cli":
        meta["error"] = f"unit reads run on the claude -p subscription path only (DEALFINDER_LLM={llm.backend()})"
        return None, meta
    try:
        got = llm.extract(prompt, schema(), model=model or MODEL, timeout=discover.EXTRACT_TIMEOUT_S, meta=meta,
                          offpath=True)
    except Exception as ex:  # noqa: BLE001 - no answer: nothing is decided on these units
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:200]}"
        if "usage_limit" in str(ex) or llm.usage_limited():
            meta["usage_limit"] = True
        return None, meta
    if not isinstance(got, dict) or not isinstance(got.get("offers"), list):
        meta["error"] = "no offers list"
        return None, meta
    return got, meta


def unit_index(page_text: str, units: list[dict]) -> dict:
    """The index page_set.clean_offer checks an offer against: quotes are looked up in the WHOLE stored page text
    (and in the units' own headings and hours lines); each unit is one block whose `heads` are its breadcrumb, hours
    line and fine print, so an offer's days and hours can rest on the heading its block sits under. Pure."""
    bodies = [P._fold(u.get("body")) for u in units]
    heads = [P._fold(" | ".join(list(u.get("breadcrumb") or []) + [u.get("hours") or ""] +
                                list(u.get("footnotes") or []))) for u in units]
    joined = P._fold(page_text) + " " + " ".join(heads) + " " + " ".join(bodies)
    return {"fold": joined, "tight": P._tight(joined), "bfold": bodies, "heads": heads}


# ------------------------------------------------------------------------------------------------ verdicts (pure)
_HH = re.compile(r"happy\s?hour|social hour|oyster hour|power hour|aperitivo", re.I)
_KIND_VERDICT = {"regular_menu": ("menu_price", "reader: regular menu price"),
                 "event_only": ("not_a_deal", "reader: event with no stated offer"),
                 "not_an_offer": ("not_a_deal", "reader: not an offer"),
                 "per_user": ("per_user", "per_user"),
                 "other_location": ("other_location", "reader: stated for another location")}
_UNIT_VERDICT = {"regular_menu": "menu_price", "times_only": "times_only_hh", "per_user": "per_user",
                 "other_location": "other_location", "event_only": "not_a_deal", "not_an_offer": "not_a_deal"}


def _is_hh(o: dict, unit: dict | None = None) -> bool:
    s = " ".join([str(o.get("label") or ""), str(o.get("deal_type") or ""), str(o.get("kind") or "")] +
                 [str(q) for q in o.get("quotes") or []])
    return bool(_HH.search(s)) or str(o.get("deal_type")) == "happy_hour" or str(o.get("kind")) == "happy_hour"


def verdict_of(raw: dict, idx: dict, venue: dict | None, unit: dict | None = None) -> tuple[str, str | None, dict | None]:
    """One model offer -> (verdict, reason, cleaned offer or None). The model's kind is only ever tightened:
      a non-offer kind                 -> its verdict (times_only: times_only_hh for a happy hour, else not_a_deal)
      quotes not on the page           -> unread (the read failed for this offer; it is read again)
      no price, discount or freebie    -> times_only_hh (a happy hour) / not_a_deal
      not_deal.classify per_user       -> per_user;  any other non-deal class -> not_a_deal:<class>
      limited to other locations       -> other_location
      else                             -> deal (a candidate: placed, checked and written by the caller)
    Pure."""
    if not isinstance(raw, dict):
        return "unread", "shape", None
    kind = str(raw.get("kind") or "")
    if kind in _KIND_VERDICT:
        v, why = _KIND_VERDICT[kind]
        return v, why, None
    if kind == "times_only":
        return ("times_only_hh", "reader: times only", None) if _is_hh(raw, unit) else \
            ("not_a_deal", "reader: named with times, no price or discount", None)
    o, why = P.clean_offer(raw, idx)
    if o is None:
        if why == "quote_not_found":
            return "unread", "quote_not_found", None
        if why == "no_terms":
            return ("times_only_hh", "no price or discount in its own words", None) if _is_hh(raw, unit) else \
                ("not_a_deal", "no price, discount or freebie stated", None)
        if why and why.startswith("not_offer:"):
            k = why.split(":", 1)[1]
            v = _UNIT_VERDICT.get(k, "not_a_deal")
            if k == "times_only" and not _is_hh(raw, unit):
                v = "not_a_deal"
            return v, f"reader: {k}", None
        return "not_a_deal", why or "dropped", None
    from . import not_deal
    row = {"title": o["title"], "summary": o["title"] + (f" ({o['conditions']})" if o.get("conditions") else ""),
           "items": o.get("items") or []}
    c = not_deal.classify(row, {"gate": list(o.get("gates") or [])}, list(o.get("quotes") or []))
    if c:
        if c["class"] == "per_user":
            return "per_user", "per_user", o
        return "not_a_deal", f"not_deal:{c['class']}", o
    if o.get("locations") and not P.applies_to(o, venue):
        return "other_location", "limited to other locations: " + ", ".join(o["locations"])[:80], o
    return "deal", None, o


CONTEXT_REACH = 240        # characters of the page kept on each side of a quote the offer cites outside its unit
CONTEXT_MAX = 1600


def cited_context(page_text: str, unit: dict, offer: dict) -> str | None:
    """(round 2, 2026-12-09) The stretch of the stored page around each quote of the offer that is NOT in the unit's
    own text: a flat unit is a cut of a long block, and the price of "thursday chicken filet sandwich ... 8.50" can
    fall in the next cut (measured: 5 of the old set's class-d offers failed the checker's facts or its repair this
    way). The page's own words, verbatim (folded), at most CONTEXT_MAX characters; None when every quote is in the
    unit. Pure."""
    own = P._fold(" ".join([str(unit.get("body") or "")] + [str(b) for b in unit.get("breadcrumb") or []] +
                           [str(unit.get("hours") or "")] + [str(f) for f in unit.get("footnotes") or []]))
    page = P._fold(page_text)
    spans = []
    for q in (offer or {}).get("quotes") or []:
        f = P._fold(q)
        if not f or f in own:
            continue
        i = page.find(f)
        if i < 0:
            continue
        spans.append([max(0, i - CONTEXT_REACH), min(len(page), i + len(f) + CONTEXT_REACH)])
    if not spans:
        return None
    spans.sort()
    merged = [spans[0]]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return " ... ".join(page[a:b] for a, b in merged)[:CONTEXT_MAX]


def with_context(page_text: str, unit: dict, offer: dict) -> dict:
    """The unit as the checker and the repair read see it: with `context` (cited_context) when the offer cites words
    outside it. Pure."""
    c = cited_context(page_text, unit, offer)
    return dict(unit, context=c) if c else unit


_DISC = re.compile(r"%|off$|^free$|^bogo$")


def wrong_pair(o: dict, row: dict) -> str | None:
    """(round 2, 2026-12-09) page_set.reconcile pairs an offer with a stored row for a page-set read of the WHOLE
    page; the unit reader gives it only the page's deal candidates, and an offer can be placed on a row of the venue
    that is another offer. Measured on the old class-d pages: "buy 2 pizzas, get the 3rd free" folded into "buy one
    pizza, get a second 50% off" (same things, no prices, so the same terms). A pair is wrong when the two name no
    thing in common (page_set.things_apart), or both state a discount and the discounts differ (free vs 50%, 20% vs
    $2 off). A changed price is NOT a wrong pair (the stored row is this offer, stale: the page-set refresh rewrites
    it). The reason, or None. Pure."""
    if P.things_apart(o, row):
        return "names other things"
    so = {t for t in P.signature(o) if _DISC.search(t)}
    sr = {t for t in P.signature({"items": P._items(row), "title": row.get("title")}) if _DISC.search(t)}
    if so and sr and not (so & sr):
        return f"another discount ({', '.join(sorted(so))} vs {', '.join(sorted(sr))})"
    return None


_BUNDLE_NAME = re.compile(r"&|\+|,|\bwith\b|\band\b|\bpcs?\b|\bpieces?\b|\d+\s?(?:oz|liter|ltr|\"|'')", re.I)


def split_deals(o: dict | None) -> list[dict]:
    """(round 2, orchestrator 2026-12-09) A cleaned offer that is really a LIST of separate deals, each its own bundle at
    its own price, is one offer per deal. Measured on the fresh set: the reader lumped Jersey Pizza's seven "pizza
    deals" combos ($10.40 ... $40.55) into one offer, reconcile placed it on the stored $10.40 row, and the other six
    were recorded as already stored. Split only an always-on offer (no days, hours or dates) with 3+ items whose names
    are each several things ("2 large 2-topping pizzas & 2 liter soda") at distinct prices; a happy hour or a lunch
    special's choices (with days or hours) stay one offer. Each part keeps the quote lines that state its price (all
    quotes when none does: the write point's own price check then decides). Pure."""
    if not o:
        return [o]
    items = [i for i in o.get("items") or [] if isinstance(i, dict)]
    priced = [i for i in items if isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    timed = any(w.get("days") or w.get("start") or w.get("end") for w in o.get("windows") or []) or \
        o.get("valid_from") or o.get("valid_to") or _HH.search(str(o.get("label") or ""))
    if timed or len(priced) < 3 or len(priced) != len(items) or len({i["price"] for i in priced}) < len(priced) or \
            not all(_BUNDLE_NAME.search(str(i.get("name") or "")) for i in priced):
        return [o]
    out = []
    for i in priced:
        ps = f"{float(i['price']):.2f}"
        alts = {ps, ps.rstrip("0").rstrip(".")}
        qs = [q for q in o.get("quotes") or [] if any(a in str(q) for a in alts)]
        name = str(i.get("name") or "").strip()
        out.append(dict(o, items=[dict(i)], quotes=qs or list(o.get("quotes") or []),
                        label=f"{name} ${float(i['price']):g}"[:70], title=f"{name[:90]}: ${float(i['price']):g}"))
    return out


def _same_offer(a: dict, b: dict) -> bool:
    """Two candidates of one page are one offer: the same non-empty price set, a weekday in common, and a content
    word in common (page_set.things_apart false). Pure."""
    pa, pb = P.prices_of(a), P.prices_of(b)
    return bool(pa) and pa == pb and P._days_meet(a.get("windows") or [], b.get("windows") or []) and \
        not P.things_apart(a, {"title": b.get("label") or b.get("title"), "items": b.get("items") or []})


def _detail(o: dict) -> int:
    """How much of its schedule and terms an offer states (hours, days, conditions). Pure."""
    ws = o.get("windows") or []
    return 2 * sum(1 for w in ws if w.get("start") or w.get("end")) + sum(1 for w in ws if w.get("days")) + \
        (1 if o.get("conditions") else 0)


# ------------------------------------------------------------------------------------------------ placing (reads)
def venue_rows(con, owner: str, url: str) -> list[dict]:
    """page_set.page_rows(url) plus the owner venue's rows that cite other pages (any status), in the same shape:
    an offer already stored from another page of the venue, or held there, is matched too. Reads only."""
    rows = P.page_rows(con, url)
    have = {r["deal_id"] for r in rows}
    from . import overrides
    extra = [dict(r) for r in con.execute(
        "SELECT d.*, e.url AS r_url, e.quote AS r_quote, r.verdict AS r_verdict, r.how AS r_how, r.misses AS r_misses, "
        "r.first_miss_at AS r_first_miss, r.last_miss_at AS r_last_miss, r.url AS link_url FROM deals d "
        "LEFT JOIN evidence e ON e.deal_id=d.deal_id LEFT JOIN deal_refresh r ON r.deal_id=d.deal_id "
        "WHERE d.venue_id=? AND d.scope='venue' ORDER BY d.deal_id, e.page_confirmed DESC", (owner,))]
    seen = set()
    extra = [r for r in extra if r["deal_id"] not in have and not (r["deal_id"] in seen or seen.add(r["deal_id"]))]
    force = overrides.in_force(con, [r["deal_id"] for r in extra]) if extra else {}
    for r in extra:
        r["_override"] = (force.get(r["deal_id"]) or {}).get("status")
        x = con.execute("SELECT v FROM meta WHERE k=?", (f"rej:{r['deal_id']}",)).fetchone() \
            if r.get("status") != "active" else None
        r["_rej"] = x[0] if x else None
    return rows + extra


def place(con, url: str, owner: str, offers: list[dict], idx: dict, now: str) -> tuple[list[dict], list[dict]]:
    """Where each deal candidate stands against the store: ([{offer: i, where, deal_id?, why}], the venue's rows
    read), where is
      new             no stored row of this offer: may be written
      stored          a stored row is this offer (deal_id)
      other_location  the page's owner record does not look like the page's venue, or the offer is limited to
                      other locations
      unplaced        nothing could be decided (no owner record)
    Decided by page_set.reconcile (read only; none of its decisions on stored rows is carried out). Reads only."""
    rows = venue_rows(con, owner, url)
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (owner,)).fetchone()
    venues = {owner: dict(v) if v else None}
    for vid in {r.get("venue_id") for r in rows} - {owner, None}:
        x = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
        venues[vid] = dict(x) if x else None
    decs = P.reconcile(con, url, owner, offers, rows, now, venues, page_idx=idx)
    by_id = {r["deal_id"]: r for r in rows}
    out: list[dict] = []
    for i in range(len(offers)):
        mine = [d for d in decs if d.get("offer") == i]
        new = next((d for d in mine if d["action"] == "new"), None)
        if new is not None:
            # (round 2) reconcile matches one to one for a whole page; the unit reader's candidates are a part of it,
            # so an offer the page states per day ("tuesday tater-time dirtburger $6") is left over when its row
            # ("$6 dirtburger, Monday to Wednesday") was paired with the Monday offer. An active row of the venue
            # that already carries this offer (page_set.dup_of: the same things, its prices a part of the row's, a
            # day in common) is this offer's row: no second row
            twin = next((r for r in rows if (r.get("venue_id") or "") == owner and r.get("status") == "active"
                         and not wrong_pair(offers[i], r) and P.dup_of(offers[i], r, P.row_windows(con, r))), None)
            if twin is not None:
                out.append({"offer": i, "where": "stored", "deal_id": twin["deal_id"],
                            "why": f"carried by stored row {twin['deal_id']} (page_set.dup_of)"})
                continue
            out.append({"offer": i, "where": "new", "deal_id": new["deal_id"], "why": new["why"], "_dec": new})
            continue
        row = next((d for d in mine if d.get("deal_id") and not d.get("swapped")), None)
        left = next((d for d in mine if d["action"] == "left"), None)
        on = row["deal_id"] if row is not None else (left or {}).get("folded_into")
        r = by_id.get(on) if on else None
        bad = wrong_pair(offers[i], r) if r is not None and (r.get("venue_id") or "") == owner else None
        if bad:
            # (round 2) the row it was placed on is another offer of the venue: this one is new, unless another
            # active row of the venue already carries it (the same twin check as reconcile's `new`; review of #211)
            twin = next((x for x in rows if (x.get("venue_id") or "") == owner and x.get("status") == "active"
                         and x.get("deal_id") != on and not wrong_pair(offers[i], x)
                         and P.dup_of(offers[i], x, P.row_windows(con, x))), None)
            if twin is not None:
                out.append({"offer": i, "where": "stored", "deal_id": twin["deal_id"],
                            "why": f"carried by stored row {twin['deal_id']} (page_set.dup_of; {on} {bad})"})
                continue
            out.append({"offer": i, "where": "new", "deal_id": P.new_id(owner, url, offers[i]),
                        "why": f"placed on {on}, which {bad}: a new offer",
                        "_dec": {"action": "new", "offer": i, "venue_id": owner,
                                 "deal_id": P.new_id(owner, url, offers[i]),
                                 "why": f"no stored row of this offer (reconcile's pair with {on}: {bad})"}})
            continue
        if row is not None:
            out.append({"offer": i, "where": "stored", "deal_id": row["deal_id"],
                        "why": f"{row['action']}: {str(row.get('why') or '')[:120]}", "diff": row.get("diff") or []})
            continue
        if left is not None and left.get("folded_into"):
            out.append({"offer": i, "where": "stored", "deal_id": left["folded_into"], "why": left["why"][:160]})
        elif left is not None and "no owner" not in left["why"]:
            out.append({"offer": i, "where": "other_location", "why": left["why"][:160]})
        else:
            out.append({"offer": i, "where": "unplaced", "why": (left or {}).get("why") or "no decision"})
    return out, rows


# ------------------------------------------------------------------------------------------------ one page
def _venue(con, owner: str | None) -> dict | None:
    if not owner:
        return None
    from . import other_location
    try:
        v = other_location.venue_of(con, owner)
    except Exception:  # noqa: BLE001
        r = con.execute("SELECT * FROM venues WHERE venue_id=?", (owner,)).fetchone()
        v = dict(r) if r else None
    return v if v and v.get("name") and v.get("lat") is not None else None


def _page_other_location(con, pg: dict, venue: dict) -> str | None:
    """other_location.judge on the whole page: (cause: why) when the page belongs to another location or outlet."""
    from . import other_location
    try:
        if not other_location.on():
            return None
        j = other_location.judge(pg["text"], pg["url"], venue, dict(other_location._context_memo(con, venue, pg["url"])))
    except Exception:  # noqa: BLE001 - no judgement: the write point judges again
        return None
    return f"{j[0]}: {j[1]}"[:160] if j else None


def read_page(con, pg: dict, *, apply: bool = False, asker=None, checker=None, now: str | None = None,
              today_dt: datetime | None = None, reread: bool = False, log=None, model: str | None = None) -> dict:
    """Steps 1-8 of the module doc for one stored page {url, owner, hash, text}. Returns counts and, per offer, what
    was decided. Writes the units and the ledger always (the caller commits), deals only with apply. asker(venue, url,
    ptype, units, today, hint) and checker(venue, unit, offer) are the model calls (tests pass stubs); checker=None:
    no check, and then NOTHING is written (an unchecked offer is recorded as a candidate)."""
    from . import discover, store
    now = now or store.now_iso()
    asker = asker or (lambda v, u, t, us, d, h=None: ask(v, u, t, us, d, h, model))
    res = {"url": pg["url"], "units": 0, "read": 0, "skipped_final": 0, "calls": 0, "cost_usd": 0.0, "offers": [],
           "verdicts": {}, "written": [], "needs_human": 0, "error": None}
    venue = _venue(con, pg.get("owner"))
    if venue is None:
        res["error"] = "no owner venue"
        return res
    owner = venue["venue_id"]
    today_dt = today_dt or discover._local_today(venue["lat"], venue["lon"])
    today = today_dt.strftime("%Y-%m-%d")
    E.build(con, pg["url"], pg["text"], owner, page_hash=pg["hash"], at=now)
    units = E.units_of(con, pg["hash"], pg["url"])
    res["units"] = len(units)
    ptype = units[0]["page_type"] if units else E.page_type(pg["url"], pg["text"])
    res["page_type"] = ptype
    rid = reader_id(model)
    if not units:
        u0 = {"unit_id": "p:" + hashlib.blake2b(f"{pg['hash']}|{pg['url']}|{E.PIPELINE_V}".encode(),
                                               digest_size=7).hexdigest(),
              "page_hash": pg["hash"], "url": pg["url"], "owner": owner, "page_type": ptype,
              "pipeline_v": E.PIPELINE_V}
        why = "image_only" if ptype == "image" else "no_offer_block"
        L.record_unit(con, u0, "unread" if ptype == "image" else "not_a_deal", why, "cutter:v%d" % E.PIPELINE_V, at=now)
        res["verdicts"]["unread" if ptype == "image" else "not_a_deal"] = 1
        return res
    # --reread reads final units again, never an owner exclusion (rule 1; review 2026-12-08)
    ids = [u["unit_id"] for u in units]
    done = L.exclusions(con, ids) if reread else L.final(con, ids)
    todo = [u for u in units if u["unit_id"] not in done and u.get("body")]
    res["skipped_final"] = len(units) - len(todo)
    idx = unit_index(pg["text"], units)
    other_loc = _page_other_location(con, pg, venue)
    per_unit: dict[str, list[dict]] = {}       # unit_id -> [{raw, verdict, reason, offer}]
    unit_said: dict[str, str] = {}
    failed: dict[str, str] = {}
    for batch in batches(todo):
        got, meta = asker(venue, pg["url"], ptype, batch, today_dt, None)
        res["calls"] += 1
        res["cost_usd"] = round(res["cost_usd"] + float(meta.get("cost_usd") or 0), 6)
        if got is None:
            for u in batch:
                failed[u["unit_id"]] = meta.get("error") or "no answer"
            if meta.get("usage_limit"):
                res["error"] = "usage_limit"
                break
            continue
        said = {int(x["unit"]): str(x.get("verdict")) for x in got.get("units") or []
                if isinstance(x, dict) and isinstance(x.get("unit"), int)}
        for i, u in enumerate(batch):
            mine = [o for o in got.get("offers") or [] if isinstance(o, dict) and o.get("unit") == i]
            if not mine and i not in said:
                failed[u["unit_id"]] = "passed_over"
                continue
            unit_said[u["unit_id"]] = said.get(i) or "offer"
            per_unit[u["unit_id"]] = [dict(zip(("verdict", "reason", "offer"), (v, why, part)), raw=o)
                                      for o in mine for v, why, oo in [verdict_of(o, idx, venue, u)]
                                      for part in (split_deals(oo) if v == "deal" else [oo])]
    # deal candidates of the page, placed together (reconcile matches one to one)
    cands = [(uid, k) for uid, lst in per_unit.items() for k, x in enumerate(lst) if x["verdict"] == "deal"]
    offers = [per_unit[uid][k]["offer"] for uid, k in cands]
    if other_loc:
        for uid, k in cands:
            per_unit[uid][k].update(verdict="other_location", reason=f"page: {other_loc}")
        cands, offers = [], []
    placed, rows = (place(con, pg["url"], owner, offers, idx, now) if offers else ([], []))
    by_unit = {u["unit_id"]: u for u in units}
    to_write: list[tuple[str, int, dict]] = []
    # the venue's rows that are not served (held, rejected, expired, under an owner decision): a NEW offer that is
    # one of them under another id goes to a person too (extraction_ledger rule 3, twin_of)
    unserved = L.held(con, [r["deal_id"] for r in rows], now) if placed else {}
    unserved_rows = [r for r in rows if r["deal_id"] in unserved]
    for (uid, k), pl in zip(cands, placed):
        x = per_unit[uid][k]
        o = x["offer"]
        x["place"] = pl["where"]
        prior = L.prior_exclusion(con, owner, L.quote_key(o.get("quotes")), not_unit=uid)
        if prior:
            x.update(needs_human=True, reason=f"prior_exclusion:{prior}")
            continue
        if pl["where"] == "other_location":
            x.update(verdict="other_location", reason=pl["why"])
        elif pl["where"] == "unplaced":
            x.update(needs_human=True, reason=f"unplaced: {pl['why']}"[:200])
        elif pl["where"] == "stored":
            x["deal_id"] = pl["deal_id"]
            why = L.held(con, [pl["deal_id"]], now).get(pl["deal_id"])
            if why:
                # rule 3: the stored row of this offer is held, rejected, expired or under an owner decision. The
                # re-read does not release, revive or re-add it: a person decides
                x.update(needs_human=True, reason=f"matches_hold:{why}", action="none")
            else:
                x.update(action="already_stored", reason=pl["why"])
        else:
            twin = next((r for r in unserved_rows if L.twin_of(o, r)), None)
            if twin is not None:
                # rule 3 under a new id: the page states an offer the store holds back as another row (an unpriced
                # happy hour, a rejected or expired row ...). Writing it would serve what the hold keeps back
                x.update(needs_human=True, deal_id=twin["deal_id"], action="none",
                         reason=f"twin_of_hold:{twin['deal_id']}:{unserved[twin['deal_id']]}"[:200])
                continue
            x["deal_id"] = pl["deal_id"]
            x["_dec"] = pl["_dec"]
            to_write.append((uid, k, x))
    # (measured 2026-12-08) two units of one page can state the same offer (a menu block and a banner): one row, not
    # two. The later one shares a quote line or the same label with an earlier candidate and is recorded as that row.
    # (round 2) decided before the check, so the second copy costs no check and no staged row
    kept, seen_keys, seen_labels = [], set(), set()
    for uid, k, x in to_write:
        keys = set((L.quote_key((x.get("offer") or {}).get("quotes")) or "").split())
        label = re.sub(r"[^a-z0-9$%]", "", str((x.get("offer") or {}).get("label") or "").lower())
        o = x.get("offer") or {}
        # (round 2, measured on the fresh pages) one offer in two units under other words and other quote lines
        # ("dinner special: chicken pot pie, Sun" and "dinner special sunday: chicken pot pie $37, Sun 5-10pm"): the
        # same prices, a day in common and a thing in common is the same offer; the one stating more of it is kept
        twin = next((j for j, (_u2, _k2, y) in enumerate(kept) if _same_offer(o, y.get("offer") or {})), None)
        # parts of one split list share its quote lines but not their prices: not duplicates of each other
        po = P.prices_of(o)
        shared = any(k2 in keys and not (po and P.prices_of(y.get("offer") or {}) and
                                         not po & P.prices_of(y.get("offer") or {}))
                     for _u2, _k2, y in kept
                     for k2 in set((L.quote_key((y.get("offer") or {}).get("quotes")) or "").split()))
        if shared or (label and label in seen_labels) or twin is not None:
            if twin is not None and _detail(o) > _detail(kept[twin][2].get("offer") or {}):
                kept[twin][2].update(action="none", reason="duplicate of another unit's offer on this page")
                kept[twin] = (uid, k, x)
                continue
            x.update(action="none", reason="duplicate of another unit's offer on this page")
            continue
        seen_keys |= keys
        if label:
            seen_labels.add(label)
        kept.append((uid, k, x))
    to_write = kept
    # (round 2, 2026-12-09) write, then check THE STORED ROW, one repair, then keep or take back. With --apply each
    # offer is written through the write point held (STAGED_HOW: never served), the checker judges the row as the
    # write path stored it (unit_check.stored_listing), and only a pass lifts the hold; a fail or no verdict deletes
    # the staged row with every trace. A dry run stages nothing: there the checker can only judge the reader's offer
    for uid, k, x in to_write:
        u = by_unit[uid]
        if checker is None:
            x.update(action="dry_run", check={"verdict": "none", "reason": "no checker", "by": None})
            continue
        if res["error"] == "usage_limit":               # no model call after a usage limit: the offer stays unread
            x.update(verdict="unread", reason="check: not run (usage limit)", check={"verdict": "none"})
            continue
        u = with_context(pg["text"], u, x["offer"])
        if not apply:
            chk = checker(venue, u, x["offer"])
            if chk.get("usage_limit"):
                res["error"] = "usage_limit"
            x["check"] = dict(chk, on="offer")
            if chk.get("verdict") == "pass":
                x["action"] = "dry_run"
            elif chk.get("verdict") == "none":
                x.update(verdict="unread", reason=f"check: no verdict ({str(chk.get('reason'))[:80]})")
            else:
                x.update(needs_human=True, reason=f"check_failed: {str(chk.get('reason'))[:200]}")
            continue
        st = _stage_check(con, pg, venue, u, x, rows, idx, now, today, rid, checker, res)
        if st == "fail" and not res["error"]:
            chk = x["check"]
            fixed = _repair(con, pg, venue, u, x, chk, asker, checker, idx, ptype, today_dt, owner, now, res)
            if fixed is not None:
                x.update(fixed)
                twin = next((r for r in unserved_rows if L.twin_of(x["offer"] or {}, r)), None) \
                    if x["verdict"] == "deal" and not x.get("needs_human") else None
                if twin is not None:
                    x.update(needs_human=True, deal_id=twin["deal_id"], action="none",
                             reason=f"twin_of_hold:{twin['deal_id']}:{unserved[twin['deal_id']]}"[:200])
                if x["verdict"] == "deal" and not x.get("needs_human") and not res["error"]:
                    st = _stage_check(con, pg, venue, u, x, rows, idx, now, today, rid, checker, res)
                else:
                    st = "settled"                      # the repair settled it (another verdict, or the queue)
        if st == "pass":
            _keep(con, pg, owner, uid, k, x, now, res, log, rid)
            continue
        if st in ("settled", "refused", "excluded"):
            continue
        chk = x.get("check") or {}
        if chk.get("verdict") == "none" or st == "none":
            x.update(verdict="unread", action="none", deal_id=None,
                     reason=f"check: no verdict ({str(chk.get('reason'))[:80]})")
        else:
            x.update(needs_human=True, action="none", deal_id=None,
                     reason=f"check_failed: {str(chk.get('reason'))[:200]}")
    # the ledger
    for u in todo:
        uid = u["unit_id"]
        if uid in failed:
            L.record_unit(con, u, "unread", failed[uid], rid, at=now)
            res["verdicts"]["unread"] = res["verdicts"].get("unread", 0) + 1
            continue
        if uid not in per_unit:
            continue                                    # the run stopped before this unit (usage limit)
        lst = per_unit[uid]
        for k, x in enumerate(lst):
            o = x.get("offer")
            L.record_offer(con, u, k, x["verdict"], x.get("reason"), o,
                           quotes=(o or {}).get("quotes") if o else [q for q in (x["raw"].get("quotes") or [])
                                                                    if isinstance(q, str) and P.quote_on(q, idx)],
                           action=x.get("action") or "none", deal_id=x.get("deal_id") if x["verdict"] in
                           ("deal", "menu_price") else None, needs_human=bool(x.get("needs_human")),
                           check=x.get("check"), repaired=bool(x.get("repaired")), at=now)
            res["offers"].append({"unit": uid, "n": k, "verdict": x["verdict"], "reason": x.get("reason"),
                                  "action": x.get("action") or "none", "deal_id": x.get("deal_id"),
                                  "needs_human": bool(x.get("needs_human")),
                                  "check": (x.get("check") or {}).get("verdict"),
                                  "title": None if x["verdict"] == "per_user" else (o or {}).get("title")})
            res["needs_human"] += 1 if x.get("needs_human") else 0
        vs = [x["verdict"] for x in lst]
        v = L.rollup(vs) if vs else _UNIT_VERDICT.get(unit_said.get(uid) or "", "not_a_deal")
        if not vs and unit_said.get(uid) == "times_only" and not _HH.search(
                " ".join([u.get("body") or ""] + list(u.get("breadcrumb") or []))):
            v = "not_a_deal"
        if not vs and unit_said.get(uid) == "offer":
            v, why = "unread", "said offer, listed none"
        else:
            why = None if vs else f"reader: {unit_said.get(uid)}"
        L.record_unit(con, u, v, why, rid, offers=len(lst), needs_human=any(x.get("needs_human") for x in lst), at=now)
        res["verdicts"][v] = res["verdicts"].get(v, 0) + 1
        res["read"] += 1
    return res


def _repair(con, pg, venue, u, x, chk, asker, checker, idx, ptype, today_dt, owner, now, res) -> dict | None:
    """The one repair: the reader reads the unit again with the checker's objection; its offer nearest the first
    one is cleaned and classed again. A deal is placed again (it must still be new) and handed back to be staged and
    checked as stored a second time; a non-deal verdict the checker also holds is taken as the verdict. None: the
    repair read failed."""
    got, meta = asker(venue, pg["url"], ptype, [u], today_dt, str(chk.get("reason") or "")[:400])
    res["calls"] += 1
    res["cost_usd"] = round(res["cost_usd"] + float(meta.get("cost_usd") or 0), 6)
    if got is None:
        if meta.get("usage_limit"):
            res["error"] = "usage_limit"
        return None
    mine = [o for o in got.get("offers") or [] if isinstance(o, dict) and o.get("unit") == 0]
    old_q = {P._tight(q) for q in x["offer"].get("quotes") or []}
    best, best_s = None, -1.0
    for o in mine:
        s = len(old_q & {P._tight(q) for q in o.get("quotes") or [] if isinstance(q, str)}) + \
            (0.5 if P._fold(o.get("label")) == P._fold(x["offer"].get("label")) else 0.0)
        if s > best_s:
            best, best_s = o, s
    if best is None:
        said = next((str(s.get("verdict")) for s in got.get("units") or [] if isinstance(s, dict)), "not_an_offer")
        v = _UNIT_VERDICT.get(said, "not_a_deal")
        return {"verdict": v, "reason": f"repair: reader withdrew the offer ({said}); check: "
                                        f"{str(chk.get('reason'))[:120]}", "repaired": True,
                "check": dict(chk, verdict="pass" if chk.get("class") in (v, None) else "fail"),
                "needs_human": chk.get("class") not in (v, None) and v not in L.OWNER_EXCLUSIONS}
    v, why, o = verdict_of(best, idx, venue, u)
    if v != "deal":
        agree = chk.get("class") in (v, None)
        return {"verdict": v, "reason": f"repair: {why}", "offer": o or x["offer"], "repaired": True,
                "check": dict(chk, verdict="pass" if agree else "fail"),
                "needs_human": not agree and v not in L.OWNER_EXCLUSIONS}
    pl, _rows = place(con, pg["url"], owner, [o], idx, now)
    if pl[0]["where"] != "new":
        return {"offer": o, "repaired": True, "needs_human": True, "check": chk,
                "reason": f"repair: the repaired offer is {pl[0]['where']} ({pl[0].get('why')})"[:200]}
    # (round 2) the repaired deal is staged and its stored row checked by the caller
    return {"offer": o, "deal_id": pl[0]["deal_id"], "_dec": pl[0]["_dec"], "repaired": True, "check": None}


STAGED_HOW = "unit:staged"       # deal_refresh.how of a row written held, waiting for its stored-row check


def write_drift(offer: dict, stored: dict) -> list[str]:
    """(round 2, 2026-12-09) What the write path changed between the checked offer and the row it stored, in the
    terms a customer acts on ([] = nothing): a price the offer states that the row lost or changed, weekdays the offer
    names that the row does not keep (a row served "every day" for a Tuesday special), hours the offer states that the
    row drops or moves. The 12-08 blind read found these terms lost between offer and row (terms_wrong 7 of 24). Pure."""
    out = []
    po = {round(float(i["price"]), 2) for i in offer.get("items") or []
          if isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] > 0}
    ps = {round(float(i["price"]), 2) for i in stored.get("items") or []
          if isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] > 0}
    if po - ps:
        out.append("prices lost: " + ", ".join(f"{p:g}" for p in sorted(po - ps)))
    od = {d for w in offer.get("windows") or [] for d in (w.get("days") or [])}
    oh = {(w.get("start"), w.get("end")) for w in offer.get("windows") or [] if w.get("start") or w.get("end")}
    head = stored.get("headline")
    for name, ws in (("windows", stored.get("windows") or []), ("headline", [head] if head else [])):
        if name == "headline" and not head:
            continue
        sd = {d for w in ws for d in (w.get("days") or [])}
        if od and len(od) < 7 and (not sd or not sd <= od):
            out.append(f"days ({name}): offer {sorted(od)}, row {sorted(sd) if sd else 'none (every day)'}")
        sh = {(w.get("start"), w.get("end")) for w in ws if w.get("start") or w.get("end")}
        if name == "windows" and oh and not oh <= sh:
            out.append(f"hours: offer {sorted(oh, key=str)}, row {sorted(sh, key=str) if sh else 'none'}")
        if name == "headline" and oh and sh and not sh <= oh:
            out.append(f"hours (headline): offer {sorted(oh, key=str)}, row {sorted(sh, key=str)}")
    return out


def unit_admit(o: dict, unit: dict, idx: dict, today: str) -> dict | None:
    """(round 2, 2026-12-09) The write point's admission for a unit-read offer (page_set.apply `_admit`, honoured by
    ingest like a page-set admission: lifts its menu-price / no-discount-signal refusal and the snippet confirmer's
    `untrusted`). Given only when every price stands in the offer's own quotes (page_set.prices_in_quotes) and the
    offer carries a sign of an offer the page states with it:
      weekday   a recurring special on named weekdays (not every day, no dates), a weekday word in its own quotes,
                heading or hours line ("taco tuesday $2 tacos", "thursday wing night 75 cent wings")
      saving    a stated saving: % or $ off, 2-for-1, buy one get one, a regular price above the price
    The write point's other rules still apply (not-a-deal classes, other branch, past dates, the per_user hold), the
    row is written held and served only after the independent checker passes the STORED row. Owner rules kept: a
    happy hour with only its times never gets here (no price); a plain price on every day is not admitted (menu
    prices stay menu prices). Pure."""
    if not P.prices_in_quotes(o):
        return None
    priced = any(isinstance(i, dict) and isinstance(i.get("price"), (int, float)) for i in o.get("items") or [])
    sig = []
    days = sorted({d for w in o.get("windows") or [] for d in (w.get("days") or [])})
    if days and len(days) < 7 and not o.get("valid_from") and not o.get("valid_to"):
        # (review of #211) the weekday must be the offer's: its own quotes, or a heading / hours line only when the
        # heading names an offer ("happy hour mon-fri 3-6"); a page's opening hours ("mon-sat 11am-9pm") above a menu
        # are not a weekday special and admit no menu price
        crumb = " ".join(str(b) for b in unit.get("breadcrumb") or [])
        said = " ".join([str(q) for q in o.get("quotes") or []] +
                        ([crumb, str(unit.get("hours") or "")] if E._OFFER_HEAD.search(crumb) else [])).lower()
        if priced and _WEEKDAY.search(said):
            sig.append("weekday")
    if "saving" in P.offer_evidence(o, idx, today) or _SAVING_X.search(" ".join(str(q) for q in o.get("quotes") or [])):
        sig.append("saving")
    return {"rewrite": False, "evidence": ["unit:" + x for x in sig]} if sig else None


_WEEKDAY = re.compile(r"\b(?:mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)(?:day|nesday|sday|urday|s)?s?\b")
_SAVING_X = re.compile(r"\b(?:2|two) (?:\w+ )?for (?:the price of )?(?:1|one)\b|\bget (?:a |one |1 )?(?:\w+ ){0,2}"
                       r"(?:free|on us|on the house)\b", re.I)


_SOLD_OUT = re.compile(r"out of stock|sold out|no longer available")


def sold_out(page_text: str, o: dict) -> bool:
    """The page marks the offer sold out: "out of stock" / "sold out" in its quotes, or within 40 characters after a
    quote on the page (an online menu prints it beside the item). Pure."""
    page = P._fold(page_text)
    for q in (o or {}).get("quotes") or []:
        f = P._fold(q)
        if _SOLD_OUT.search(f):
            return True
        i = page.find(f) if f else -1
        if i >= 0 and _SOLD_OUT.search(page[i + len(f):i + len(f) + 40]):
            return True
    return False


def _refusal(x: dict, why: str) -> None:
    """The write point did not store the offer: its verdict from the refusal."""
    x.update(action="none", deal_id=None)
    if "menu_price" in why or "no_basis" in why:
        x.update(verdict="menu_price", reason=f"write point: {why}"[:200])
    elif "no price, discount" in why or "no_stated_offer" in why:
        x.update(verdict="times_only_hh" if _is_hh(x["offer"]) else "not_a_deal", reason=f"write point: {why}"[:200])
    elif "other_branch" in why or "other_venue" in why:
        x.update(verdict="other_location", reason=f"write point: {why}"[:200])
    else:
        x.update(verdict="not_a_deal", reason=f"write point: {why}"[:200])


def _stage_check(con, pg: dict, venue: dict, u: dict, x: dict, rows: list[dict], idx: dict, now: str, today: str,
                 rid: str, checker, res: dict) -> str:
    """Step 7 for one offer (round 2): write it through the write point HELD, then check the row as stored.
      excluded  a prior owner exclusion of its words, or its id is a stored row's (never written over): the queue
      refused   the write point stored nothing (its refusal is the verdict)
      pass      the stored row passed: the caller keeps it (_keep lifts the hold)
      fail      the stored row failed (code facts, write drift or the model): the staged row is deleted
      none      no verdict (a failed call or a usage limit): the staged row is deleted
    The staged row carries deal_refresh how=STAGED_HOW (doubt.py: an open miss, never served) from before the
    write point's own commit until _keep, so no reader of the store serves it unchecked; a crash leaves it held.
    Writes and commits."""
    owner = venue["venue_id"]
    o = x["offer"]
    if sold_out(pg["text"], o):
        # (round 2 blind read, 2026-12-09: 3 of 37 new rows were "out of stock" on the page) not written
        x.update(verdict="not_a_deal", action="none", deal_id=None, reason="the page marks it sold out / out of stock")
        return "refused"
    prior = L.prior_exclusion(con, owner, L.quote_key((o or {}).get("quotes")))
    if prior:
        x.update(needs_human=True, action="none", reason=f"prior_exclusion:{prior}")
        return "excluded"
    did = x.get("deal_id")
    if not did or con.execute("SELECT 1 FROM deals WHERE deal_id=?", (did,)).fetchone() or \
            con.execute("SELECT 1 FROM deal_refresh WHERE deal_id=?", (did,)).fetchone():
        x.update(needs_human=True, action="none", reason=f"id_exists:{did}")
        return "excluded"
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, misses) VALUES "
                "(?,?,?,?,?,?,0)", (did, pg["url"], now, "absent", STAGED_HOW, now))
    con.commit()
    dec = dict(x["_dec"], offer=0, _admit=unit_admit(o, u, idx, today))
    try:
        out = P.apply(con, pg["url"], owner, [o], [dec], raw=P.text_to_raw(pg["text"]), page_text=pg["text"],
                      page_hash=None, now=now, today=today, res={}, rows=rows, extractor=rid)
    except Exception as ex:  # noqa: BLE001 - nothing stored: the staged mark goes, the offer is not decided
        _purge(con, did)
        con.commit()
        x.update(check={"verdict": "none", "reason": f"write error {type(ex).__name__}: {str(ex)[:120]}"})
        return "none"
    con.commit()
    why = str((out["results"][0] if out.get("results") else {}).get("outcome") or "")
    stored_ok = why.startswith("stored") and con.execute(
        "SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone() is not None
    if not stored_ok:
        _purge(con, did)
        con.commit()
        _refusal(x, why)
        return "refused"
    x["_write_why"] = why
    from . import unit_check
    try:
        stored = unit_check.stored_listing(con, did) or {}
        drift = write_drift(o, stored)
        if drift:
            chk = {"verdict": "fail", "reason": "the stored row lost the offer's terms: " + "; ".join(drift),
                   "by": "write_drift", "class": None, "facts": drift}
        else:
            chk = checker(venue, u, stored)
            if chk.get("usage_limit"):
                res["error"] = "usage_limit"
    except Exception as ex:  # noqa: BLE001 - (review of #211) the staged row was committed: take it back, undecided
        _purge(con, did)
        con.commit()
        x.update(check={"verdict": "none", "reason": f"check error {type(ex).__name__}: {str(ex)[:120]}"})
        return "none"
    x["check"] = dict(chk, on="stored_row")
    v = chk.get("verdict")
    if v == "pass":
        return "pass"
    _purge(con, did)
    con.commit()
    return "fail" if v == "fail" else "none"


def _keep(con, pg: dict, owner: str, uid: str, k: int, x: dict, now: str, res: dict, log, rid: str) -> None:
    """The stored row passed its check: the staged hold is lifted (linked to the page as a confirmed row, as
    page_set.apply links a new row), and the outcome goes back on the entry: written, served or why not. A row the
    write point's own rules hold stays held; a row its rule calls per_user is deleted (never stored)."""
    from . import menu_prices
    did = x["deal_id"]
    con.execute("UPDATE deal_refresh SET verdict='present', how='pageset', checked_at=?, confirmed_at=?, verdict_at=? "
                "WHERE deal_id=? AND how=?", (now, now, now, did, STAGED_HOW))
    x.update(action="written", reason=x.pop("_write_why", "stored"))
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                (f"unit_row:{did}", json.dumps({"unit": uid, "n": k, "reader": rid, "at": now})))
    con.commit()
    x["served"] = did in L.served(con, [did])
    if not x["served"]:
        hold = L.held(con, [did], now).get(did, "withheld")
        x["reason"] = f"written, not served: {hold}"
        if hold.endswith("not_a_deal"):
            from . import holds as _holds
            c = _holds.row_key(con, f"hold_not_deal:{did}")       # (plan PR 21) the typed hold table
            if c and '"per_user"' in str(c[0]):
                # the write point's rule calls the stored row per-user: never stored. Removed again, with every
                # trace this run wrote (review 2026-12-08: a rejected row would still be stored)
                _purge(con, did)
                con.commit()
                x.update(verdict="per_user", action="none", deal_id=None, reason="per_user")
                return
    try:
        if menu_prices.on() and menu_prices.kind_of(con, did):
            x.update(verdict="menu_price", reason=f"menu-price list: {menu_prices.kind_of(con, did)}")
    except Exception:  # noqa: BLE001 - the list is decided at serving either way
        pass
    res["written"].append({"deal_id": did, "served": x["served"], "verdict": x["verdict"]})
    if log:
        log({"deal_id": did, "url": pg["url"], "owner": owner, "unit": uid, "n": k, "at": now, "served": x["served"]})
    con.commit()


def _purge(con, did: str) -> None:
    """Delete a row THIS run just wrote, with every row naming it (any table with a deal_id / new_deal_id /
    old_deal_id column, and its meta keys): the per_user rule says never stored. Only for a row written moments ago
    by _write; never for a row that existed before the run. Caller commits."""
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        cols = {r[1] for r in con.execute(f'PRAGMA table_info("{t}")')}
        for c in ("deal_id", "new_deal_id", "old_deal_id"):
            if c in cols:
                con.execute(f'DELETE FROM "{t}" WHERE "{c}"=?', (did,))
    con.execute("DELETE FROM meta WHERE k LIKE ?", (f"%:{did}",))
    from . import holds as _holds
    _holds.drop_subject(con, "deal", did)            # (plan PR 21) its holds live in the hold table


def sweep_staged(con) -> list[str]:
    """(review of #211) Rows a crashed or failed run left staged (deal_refresh how=STAGED_HOW, never kept: _keep
    moves a passed row to how='pageset' and writes meta unit_row:<id>): purged with every trace, so no later page-set
    read can confirm an unchecked row. Run at the start of an --apply run (one unit-read run at a time). Commits."""
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deal_refresh WHERE how=?", (STAGED_HOW,))
           if not con.execute("SELECT 1 FROM meta WHERE k=?", (f"unit_row:{r[0]}",)).fetchone()]
    for did in ids:
        _purge(con, did)
    if ids:
        con.commit()
    return ids


def _unwrite(con, did: str, why: str, now: str) -> None:
    """Take back a row this job wrote in this run (and only such a row)."""
    from . import writer
    writer.set_status(con, did, "rejected", source=SOURCE, reason=why, checked_at=now)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", f"unit_read:{why}"[:80]))


def undo(con, log_path: str) -> dict:
    """Take back the rows a logged run wrote (`--undo --log FILE`): each is set rejected (reason `unit-read undo`),
    only while it is still the row this job wrote (meta unit_row:<id>). The ledger keeps its rows, marked `undone`."""
    from . import store
    n = skipped = 0
    now = store.now_iso()
    for line in open(log_path):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        did = e.get("deal_id")
        if not did or not con.execute("SELECT 1 FROM meta WHERE k=?", (f"unit_row:{did}",)).fetchone() or \
                not con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (did,)).fetchone():
            skipped += 1
            continue
        _unwrite(con, did, "undo", now)
        con.execute("UPDATE extraction_offer SET action='undone', state='final' WHERE deal_id=?", (did,))
        n += 1
    con.commit()
    return {"undone": n, "skipped": skipped}


# ------------------------------------------------------------------------------------------------ `jobs unit-read`
def run(con, pages: list[dict], *, apply: bool = False, check: bool = True, reread: bool = False, log_path=None,
        asker=None, checker=None, progress=None, model: str | None = None) -> dict:
    """read_page over pages, stopping at the first usage-limit answer. Counts holds before and after: `released`
    must be empty (extraction_ledger rule 3)."""
    from . import unit_check
    if check and checker is None:
        checker = unit_check.check
    swept = sweep_staged(con) if apply else []
    before = L.snapshot_holds(con, [p.get("owner") for p in pages])
    tot = {"pages": 0, "units": 0, "read": 0, "skipped_final": 0, "calls": 0, "cost_usd": 0.0, "verdicts": {},
           "offer_verdicts": {}, "actions": {}, "checks": {}, "written": 0, "written_served": 0, "needs_human": 0,
           "errors": {}, "apply": apply, "held_before": len(before), "orphans_swept": len(swept)}
    fh = open(log_path, "a") if log_path and apply else None

    def log(e):
        if fh:
            fh.write(json.dumps(e) + "\n")
            fh.flush()
    try:
        for pg in pages:
            r = read_page(con, pg, apply=apply, asker=asker, checker=checker if check else None, reread=reread,
                          log=log, model=model)
            con.commit()
            tot["pages"] += 1
            for k in ("units", "read", "skipped_final", "calls", "needs_human"):
                tot[k] += r[k]
            tot["cost_usd"] = round(tot["cost_usd"] + r["cost_usd"], 6)
            for v, n in r["verdicts"].items():
                tot["verdicts"][v] = tot["verdicts"].get(v, 0) + n
            for o in r["offers"]:
                tot["offer_verdicts"][o["verdict"]] = tot["offer_verdicts"].get(o["verdict"], 0) + 1
                tot["actions"][o["action"]] = tot["actions"].get(o["action"], 0) + 1
                if o.get("check"):
                    tot["checks"][o["check"]] = tot["checks"].get(o["check"], 0) + 1
            tot["written"] += len(r["written"])
            tot["written_served"] += sum(1 for w in r["written"] if w["served"])
            if r["error"]:
                tot["errors"][r["error"]] = tot["errors"].get(r["error"], 0) + 1
            if progress:
                progress(r)
            if r["error"] == "usage_limit":
                tot["stopped"] = "usage_limit"
                break
    finally:
        if fh:
            fh.close()
    rel = L.released(con, before)
    tot["holds_released"] = len(rel)
    tot["released"] = rel
    return tot


def add_parser(sub) -> None:
    p = sub.add_parser("unit-read",
                       help="(2026-12-08, atlas/unit_read.py) read stored pages unit by unit: a verdict for every "
                            "evidence unit in the extraction ledger, new offers checked by the independent checker "
                            "and written only with --apply; never releases a hold. No fetch; model calls on the "
                            "subscription. Needs ATLAS_EVIDENCE_UNITS=1")
    p.add_argument("--apply", action="store_true", help="write checked new offers (default: ledger only, dry run)")
    p.add_argument("--no-check", action="store_true", help="skip the checker (then nothing is written)")
    p.add_argument("--url", action="append", default=None)
    p.add_argument("--urls-file", default=None)
    p.add_argument("--area", default=None, help="only pages of venues inside this onboarded area")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--reread", action="store_true", help="read units again that already have a final verdict")
    p.add_argument("--log", default=None, help="JSON lines of the rows written (for --undo)")
    p.add_argument("--undo", action="store_true", help="take back the rows of --log")
    p.add_argument("--report", action="store_true", help="print the ledger's verdict distribution and stop")
    p.add_argument("--queue", action="store_true", help="print the needs_human queue and stop")
    p.add_argument("--json", default=None, help="write the run's result here")


def cli(a) -> int:
    from .. import llm
    from . import netguard, store
    con = store.connect()
    if a.report:
        print(json.dumps({"units": E.report(con), "ledger": L.report(con)}, indent=1))
        return 0
    if a.queue:
        for q in L.queue(con):
            print(json.dumps(q))
        return 0
    if not E.on():
        print("ATLAS_EVIDENCE_UNITS is off: the unit pipeline does nothing (set ATLAS_EVIDENCE_UNITS=1)")
        return 2
    if a.undo:
        if not a.log:
            print("--undo needs --log FILE")
            return 2
        print(json.dumps(undo(con, a.log)))
        return 0
    if a.apply and not a.log:
        print("--apply needs --log FILE (the undo record)")
        return 2
    from . import unit_check
    if not a.no_check and unit_check.MODEL == MODEL:
        print(f"the checker's model is the reader's ({MODEL}): set ATLAS_UNIT_CHECK_MODEL to another model "
              "(an independent check is not the reader marking its own work)")
        return 2
    urls = list(a.url or [])
    if a.urls_file:
        urls += [x.strip() for x in open(a.urls_file) if x.strip() and not x.startswith("#")]
    with netguard.store_only("unit-read", allow_llm=True):
        pages = [p for p in E.stored_pages(con, urls or None, a.area, a.limit) if p.get("owner")]
        res = run(con, pages, apply=a.apply, check=not a.no_check, reread=a.reread, log_path=a.log,
                  progress=lambda r: print(f"  {r['url'][:70]} [{r.get('page_type')}] units {r['units']} "
                                           f"{r['verdicts']} written {len(r['written'])} "
                                           f"{r['error'] or ''}", flush=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(res, f, indent=1)
    print(json.dumps({k: v for k, v in res.items() if k != "released"}, indent=1))
    if res["holds_released"]:
        print(f"!! {res['holds_released']} held rows are served after this run: {list(res['released'])[:10]}")
        return 1
    if llm.usage_limited():
        return 3
    return 0
