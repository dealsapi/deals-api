"""Chain offers: rows that are not deals held, a breakfast meal served only at breakfast, an app / online-only price
on its channel (2026-12-06; docs/DECISIONS.md "Chain offers: not-a-deal holds, breakfast meal period, app / online
channel (chain-fixes2)").

The chain table's full read (judging/chain-precision-2026-12-06/read1 in the audit folder) put the table's served
precision at 44.3%. Beside the participation limits of #149 / #152, its causes by served weight were McDonald's
breakfast meals stored with no hours under a breakfast heading, rows that are not deals (Subway's "meal of the day",
The Human Bean's points redemptions, Taco Bell's $0.00 app reward, McDonald's "under $3" menu with no item price)
and channel terms. Each rule here is pure, reads only stored words (the row's title, terms and quotes; the cited page's
stored text for the meal-period heading) and runs in `jobs chain-repair` beside #149's rules (dry run by default;
--apply --log F; --undo --log F). Nothing is fetched, no model is called.

  not_deal      (HOLD) the row is not a deal by docs/eval/QUESTIONS_v2.md section 1, from its own words:
                - the five classes of atlas/not_deal.py (#147: per_user, private_event, ticketed, holiday_menu,
                  gift_card), with the same rules as for venue rows;
                - per_user, chain form: a points redemption ("$3 off with 300 app beans", "redeem 150 beans");
                - everyday_price: a dish of the day at its price with no weekday, date or saving (case 10). Not a
                  chain's priced meal / combo of the day ("$6.99 Meal of the Day"): a named daily special for a meal
                  is a deal (owner rule, 2026-12-09);
                - no_price: no price, discount or freebie stated anywhere in the row (case 2). A price ceiling
                  over its items ("under $3 menu" with no item priced; case 14) is a deal at the ceiling since
                  2026-12-10 (ceiling_price).
                Read again at serve time (held()): a row reworded so that no class fits is served again.
  meal_period   (CHANGE) a breakfast meal or a row under the page's breakfast heading, stored with no hours, at a
                chain that does not serve breakfast all day (registry kind breakfast / coffee / bakery is left
                alone) -> tags.meal_period = ["breakfast"]. Served as a `day_part` condition ("breakfast hours"),
                the ranker's window is the breakfast daypart and `when` says "breakfast hours". No clock is
                invented: the chain's page states none.
  channel       (CHANGE) channel `app` / `online` / `pickup` when the offer's own words limit it to that channel
                (row_terms.text_channel_code / channel_code, #93; offer_terms.online_of / pickup_of, #143), and
                `in_store` for a channel-`any` row whose own words exclude delivery and name no other channel. Never
                for an offer whose terms the chain's own release states as walk-in (ontology.json
                chain_offer_terms: McDonald's $8 Quarter Pounder meal, "at participating McDonald's restaurants").

All three run in the job only (not at the write path: the #149 review's caution about _put rewriting rows or holding
them without a change record, so a later write would re-hold a row an --undo released), so an offer written after the
job is classed at the job's next run. A not_deal mark is read again at serve time against the row as it is now (a
reworded row is served again) and never holds an owner-decided offer. ATLAS_CHAIN_FIXES=0: the job plans none of
them, held() reads no not_deal mark, as_deal / rank read no stored meal period; a channel the job set stays until
--undo.
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re

KINDS_CHANGE = ("meal_period", "channel")
KINDS_HOLD = ("not_deal",)
CLASSES = ("per_user", "private_event", "ticketed", "holiday_menu", "gift_card", "everyday_price", "no_price")
ALL_DAY_BREAKFAST = {"breakfast", "coffee", "bakery", "cafe", "donut", "bagel"}   # registry kinds: breakfast all day
HEADING_BACK = 160         # the page text this far before the offer's quote is read for its breakfast heading


def on() -> bool:
    """ATLAS_CHAIN_FIXES (default on): `0` = no not_deal hold read, no meal period served, the job plans neither."""
    return _switch("ATLAS_CHAIN_FIXES")


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _fold(s) -> str:
    s = str(s or "").lower().replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip()


def _quotes(row: dict) -> list[str]:
    return [str(s.get("quote") or "") for s in _jl(row.get("sources")) or [] if isinstance(s, dict) and s.get("quote")]


def _tags(row: dict) -> dict:
    t = _jl(row.get("tags")) or {}
    return dict(t) if isinstance(t, dict) else {}


# ---------------------------------------------------------------------------------------------------- not_deal
# a points redemption: "$3 off ... with 300 app beans", "free drink for 450 beans", "redeem 150 points"
_UNIT = r"(?:points?|pts|beans|stars|crowns|coins|tokens|stamps|punches|carrots)"
_REDEEM = re.compile(rf"\b(?:for|with|redeem(?:s|ed|ing)?|using|costs?) (?:just |only )?\d[\d,]* (?:app |reward |rewards |"
                     rf"loyalty |bonus |[a-z']+ )?{_UNIT}\b")
# a dish of the day: "meal of the day", "soup of the day", "today's special", "chef's feature"
_DISH_DAY = re.compile(r"\b(?:meal|dish|soup|sandwich|sub|special|feature|plate|pizza|entr[eé]e|catch|quiche|pie|"
                       r"flavou?r|bowl|wrap|burger|taco|salad|pasta|combo)s? of the day\b|\btoday'?s (?:special|feature)s?\b|"
                       r"\bchef'?s (?:feature|special) of the day\b")
_WEEKDAY = re.compile(r"\b(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:days?)?\b|\bweekdays?\b|\bweekends?\b|"
                      r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.? \d{1,2}\b|\b\d{1,2}/\d{1,2}\b")
# a price ceiling: "under $3", "$5 and under", "less than $4", "$3 or less"
_CEILING = re.compile(r"\b(?:under|below|less than|up to|no more than)\s+\$\s?\d+(?:\.\d\d)?|\$\s?\d+(?:\.\d\d)?\s+(?:and|or)\s+"
                      r"(?:under|less|below)\b")
# QUESTIONS v2 always-on test (b): the row's own words call it a deal
# (2026-12-09, owner rule relayed by the orchestrator, recall-gaps) a chain's NAMED daily special for a meal ("$6.99
# Meal of the Day": a sub, chips and a drink, sold as the chain's daily special at every branch) is an always-on item
# stated as a special: a deal (QUESTIONS_v2's always-on test (c): one price for several items, named a special). A
# single dish of the day ("soup of the day $5", "today's special: lobster roll $28") stays case 10, not a deal.
_NAMED_DAILY_MEAL = re.compile(r"\b(?:meal|combo)s? of the day\b")
_DEAL_WORD = re.compile(r"\bdeals?\b|\bvalue\b|\bspecial price\b|\bbundle\b|\beveryday specials?\b")
_PRICE = re.compile(r"\$\s?\d+(?:\.\d\d)?")
_FOOD_WITH = re.compile(r"\b(?:burgers?|cheeseburgers?|pizzas?|meals?|dinner|entr[eé]es?|beers?|ciders?|wings|tacos?|"
                        r"sandwich(?:es)?|fries)\b[^|]{0,40}(?:&|\+|\band\b|\bwith\b|,)[^|]{0,30}\btickets?\b")


def _row_priced(row: dict) -> bool:
    """A stated price on the row or one of its items (above 0)."""
    try:
        if row.get("price") not in (None, "") and float(row["price"]) > 0:
            return True
    except (TypeError, ValueError):
        pass
    for i in _jl(row.get("items")) or []:
        if isinstance(i, dict):
            try:
                if i.get("price") is not None and float(i["price"]) > 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def not_deal_of(row: dict) -> dict | None:
    """{"class", "why"} when the chain offer is not a deal by its own words (classes above), else None. Pure."""
    from . import not_deal, still_on_page
    tags = _tags(row)
    tags["gate"] = _jl(row.get("gates")) or []
    q = _quotes(row)
    vrow = {"title": row.get("title"), "summary": row.get("terms"), "items": row.get("items")}
    c = not_deal.classify(vrow, tags, q)
    title, terms = _fold(row.get("title")), _fold(row.get("terms"))
    desc = f"{title} | {terms}"
    if c and not (c["class"] == "ticketed" and _WEEKDAY.search(title) and _FOOD_WITH.search(title)):
        return c                           # (a weekly price for food and a ticket together is a weekday bundle)
    m = _REDEEM.search(desc)
    if m:
        return {"class": "per_user", "why": f"points redemption: \"{m.group(0)[:60]}\""}
    m = _DISH_DAY.search(title) or next((_DISH_DAY.search(_fold(i.get("name"))) for i in _jl(row.get("items")) or []
                                         if isinstance(i, dict) and _DISH_DAY.search(_fold(i.get("name")))), None)
    if m and not _WEEKDAY.search(desc) and not not_deal._SAVING.search(desc) and not _DEAL_WORD.search(desc) and \
            not (_NAMED_DAILY_MEAL.search(m.group(0)) and _row_priced(row)):
        return {"class": "everyday_price", "why": f"dish of the day at its price, no weekday, date or saving: \"{m.group(0)}\""}
    if not _row_priced(row):
        if not still_on_page.row_offer_stated({**vrow, "price": row.get("price")}, q) and \
                not not_deal._SAVING.search(desc):
            return {"class": "no_price", "why": "no price, discount or freebie stated in the row"}
        # (2026-12-10, owner direction via the orchestrator: lift rules that cost recall) a price ceiling over a
        # menu ("under $3 menu", "$5 and under") is a deal whose price is the ceiling (ceiling_price; as_deal serves
        # it "under $3"), no longer held as no_price (McDonald's McValue under-$3 menu, case 14)
    return None


def ceiling_price(row: dict) -> float | None:
    """The ceiling of a row that states one over items with no price of their own ("Under $3 menu" -> 3.0), else
    None. Pure."""
    if _row_priced(row):
        return None
    title = _fold(row.get("title"))
    ceil = _CEILING.findall(title)
    if not ceil or len(ceil) < len(_PRICE.findall(title)):
        return None
    try:
        return float(re.search(r"\d+(?:\.\d\d)?", ceil[0]).group(0))
    except (AttributeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------- meal_period
_BFAST_MEAL = re.compile(r"\bbreakfast (?:extra value )?(?:meals?|meal deals?|deals?|combos?|menu|value meals?|bundles?|"
                         r"specials?|platters?|box(?:es)?)\b|\b(?:am|a\.m\.|morning) (?:extra value )?meals?\b|"
                         r"\bmeal deals?\s*:\s*breakfast\b")
# the page's heading just before the offer: "breakfast? make it an extra value meal", "breakfast menu:", "breakfast deals"
_BFAST_HEAD = re.compile(r"\bbreakfast\s*[?:!]|\bbreakfast (?:menu|deals?|meals?|specials?|favorites|favourites|value)\b|"
                         r"\b(?:am|morning) (?:extra value )?meals?\b")
_ALL_DAY = re.compile(r"\ball[- ]day\b|\ball day long\b|\bany ?time\b|\bbreakfast (?:all day|anytime|24/7)\b|\b24/7\b|"
                      r"\bdaily,? all day\b")
_OTHER_MEAL = re.compile(r"\b(?:lunch|dinner|late[- ]night|supper|happy hour|brunch)\b")


def _windows_timed(row: dict) -> bool:
    return any(isinstance(w, dict) and (w.get("start_time") or w.get("end_time")) for w in _jl(row.get("windows")) or [])


def heading_before(page: str | None, quote: str) -> str | None:
    """The breakfast heading the page shows just before the offer's quote (HEADING_BACK characters, no other price,
    no other meal word between them), else None. Pure."""
    if not page or not quote:
        return None
    t, q = _fold(page), _fold(quote)[:60]
    i = t.find(q) if len(q) >= 12 else -1
    if i < 0 and len(q) >= 24:
        i = t.find(q[:24])
    if i < 0:
        return None
    back = t[max(0, i - HEADING_BACK):i]
    hs = list(_BFAST_HEAD.finditer(back))
    if not hs:
        return None
    between = back[hs[-1].end():]
    if _PRICE.search(between) or _OTHER_MEAL.search(between) or _ALL_DAY.search(between):
        return None
    return back[max(0, hs[-1].start() - 20):hs[-1].end() + 40].strip()


def meal_period_of(row: dict, pages: dict[str, str] | None = None) -> dict | None:
    """{"set": {"meal_period": "breakfast"}, "why"} for a breakfast meal stored with no hours, else None. Pure."""
    from . import verify, rank
    if "breakfast" in (_tags(row).get("meal_period") or []):
        return None
    if (verify.brand_kind(row.get("brand_key")) or "") in ALL_DAY_BREAKFAST or _windows_timed(row):
        return None
    title = _fold(row.get("title"))
    own = " | ".join([title, _fold(row.get("terms")), *(_fold(q) for q in _quotes(row))])
    if _ALL_DAY.search(own):
        return None
    if [d for d in rank._title_dayparts(str(row.get("title") or "")) if d not in ("breakfast",)]:
        return None                       # the title names another meal too ("for breakfast, lunch or dinner")
    m = _BFAST_MEAL.search(title) or _BFAST_MEAL.search(_fold(row.get("terms")))
    if m and not _OTHER_MEAL.search(title):
        return {"set": {"meal_period": "breakfast"}, "why": f"a breakfast meal in its own words: \"{m.group(0)}\""}
    if pages:
        for s in _jl(row.get("sources")) or []:
            if isinstance(s, dict) and s.get("url") in pages and s.get("quote"):
                h = heading_before(pages[s["url"]], s["quote"])
                if h:
                    return {"set": {"meal_period": "breakfast"}, "why": f"under the page's breakfast heading: \"{h}\""}
    return None


# ------------------------------------------------------------------------------------------------------ channel
_NO_DELIVERY = re.compile(r"\b(?:excludes?|excluding|not (?:valid|available|good) (?:for|on|with)|not for|no) "
                          r"(?:mc)?delivery\b|\bdelivery (?:orders? )?(?:excluded|not included)\b")
_OTHER_CH = re.compile(r"\bonline\b|\bweb ?site\b|\bapp\b|\bpick[- ]?up\b|\bcarry[- ]?out\b|\btake[- ]?out\b|\bto[- ]go\b|"
                       r"\bdrive[- ]?thru\b|\bdelivery\b")


def channel_of(row: dict, pages: dict[str, str] | None = None) -> dict | None:
    """{"set": {"channel": ...}, "why"} when the offer's own words limit it to one channel its row does not carry,
    else None. Pure."""
    from . import chain_offers as co, offer_terms, row_terms
    ch = str(row.get("channel") or "")
    if ch not in ("", "any", "in_store"):
        return None
    e = co.release_terms(row.get("brand_key"), row.get("title"))
    if e and e.get("walk_in"):
        return None                        # the chain's own release states the terms as walk-in (hand-read)
    title, terms = str(row.get("title") or ""), str(row.get("terms") or "")
    q = _quotes(row)
    vrow = {"title": title, "summary": terms}
    page = " ".join(t for t in (pages or {}).values() if t) or None
    urls = [s.get("url") for s in _jl(row.get("sources")) or [] if isinstance(s, dict) and s.get("url")]
    w = offer_terms.pickup_of(vrow, q, None)
    if w:
        return {"set": {"channel": "pickup"}, "why": w}
    w = offer_terms.online_of(vrow, q, page, urls)
    if w:
        return {"set": {"channel": "online"}, "why": w}
    t = row_terms.text_channel_code(title, terms)
    if t["channel"] in ("app", "online"):
        return {"set": {"channel": t["channel"]}, "why": t["why"]}
    if t["channel"] is None and t.get("why") is None:
        c = row_terms.channel_code(q, None)
        if c["channel"] in ("app", "online") and not row_terms._IN_STORE.search(" ".join(q)) and \
                not row_terms._CH_IN_STORE.search(f"{title} {terms}"):
            return {"set": {"channel": c["channel"]}, "why": f"{c['why']} (its quote)"}
    own = _fold(" | ".join([title, terms, *q]))
    m = _NO_DELIVERY.search(own)
    if ch == "any" and m and not _OTHER_CH.search(_NO_DELIVERY.sub(" ", own)):
        return {"set": {"channel": "in_store"}, "why": f"delivery excluded in its own words: \"{m.group(0)}\", no other "
                                                       f"channel named"}
    return None


# ------------------------------------------------------------------------------------------------------ serving
def meal_period(o: dict) -> str | None:
    """The stored meal period of a chain offer ("breakfast"), or None (switch off, none stored, or hours stored)."""
    if not on():
        return None
    mp = _tags(o).get("meal_period") or []
    return "breakfast" if "breakfast" in mp and not _windows_timed(o) else None


def condition(mp: str) -> dict:
    """The served `day_part` condition of a meal period (atlas/conditions.py's kind)."""
    return {"kind": "day_part", "value": mp, "text": f"{mp} hours", "source": "page"}
