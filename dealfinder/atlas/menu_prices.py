"""Plain menu prices get their own list (owner decision 2026-12-07, docs/DECISIONS.md "Owner decisions (the owner)" item 2).

A plain menu price is a price with no stated saving that the page does not advertise as an offer: "$14 burger",
"$32 dry-aged burger", a set lunch or a prix fixe that is simply how the meal is sold. It is not served among
`deals`; the answer lists it apart, under `menu_prices` (labelled "menu price: what it costs, not a deal"). Real
advertised offers stay deals, and so does a truly cheap single item under CHEAP_MAX ("super cheap stuff would work",
docs/PLAN.md). This supersedes the plain-staple hold of #157, which took such rows out of serving altogether.

`kind(d)` reads only the row as the read path holds it (its fields, its `basis` tags, its quote lines): no fetch, no
model, nothing written. First match wins:

  (not a menu price) a stated saving: basis below_regular / percent_off / amount_off / free_with_purchase /
                     signup_reward, a regular price above the price, a stored saving; a chain's offer (scope brand); or a cheap item
                     (cheap(): every stated price under CHEAP_MAX)
  menu_price         ingest's own menu price (rank.menu_price_of: basis `menu_price`, written by the menu reader for
                     an item above its family's value ceiling, or a dish whose only limit is its meal's service hours)
  staple             an always-on single item (rank.everyday_of: no days, hours or end date; basis
                     everyday_value; an everyday combo stays a deal) whose own words pass none of the always-on test of
                     docs/eval/QUESTIONS_v2.md: no saving, none of deal / value / special price / everyday or daily
                     special / bundle, and not several items or a quantity under a "specials" word; or a row of
                     several items, each priced at $5 or more, whose summary itself says it is the everyday price
  (A third kind, set_meal, for set menus at their usual price, was removed on 2026-12-08, tag parked/menu-set-meals:
  blind reads A 13/16 and B 5/11 right; a set menu stays a deal.)

ATLAS_MENU_SPLIT=0 serves every row among `deals` as before (the split is a read-time view: nothing is stored)."""
from __future__ import annotations

from ..switches import switch as _switch
import re

from . import rank as _rank

CHEAP_MAX = 5.0             # (owner, 2026-12-07) a single item under $5 stays a deal: "super cheap stuff would work"
LABELS = {"menu_price": "menu price: what it costs here, not a deal",
          "staple": "menu price: an everyday price, no saving stated (not a deal)",
          "menu_item": "regular menu price, not a deal"}
SAVING_BASIS = {"below_regular", "percent_off", "amount_off", "free_with_purchase", "signup_reward"}
KINDS = ("menu_price", "staple")


def label(kind_: str | None) -> str:
    return LABELS.get(kind_ or "", LABELS["menu_price"])


def on() -> bool:
    return _switch("ATLAS_MENU_SPLIT")


# the always-on test (QUESTIONS_v2 section 1): (a) a saving or a regular price, (b) the page's own deal words
_SAVING_WORDS = re.compile(r"\bsave\b|\bsavings?\b|\breg(?:ular(?:ly)?|\.)\s?(?:price\s?)?[$£€]?\s?\d|\bwas [$£€]|"
                           r"[$£€]\s?\d+(?:\.\d\d)? off\b|\d\s?% off|half[- ]?(?:off|price)|\b(?:2|two) for (?:1|one)\b|"
                           r"\bbogo\b|\bbuy (?:1|one|2|two) get\b|\bdiscount|\b(?:[2-9]|two|three|four|five|six) for [$£€]?\s?\d", re.I)
_DEAL_WORDS = re.compile(r"\bdeals?\b|\bvalue\b|\bspecial price\b|\b(?:everyday|daily|weekday|lunch|dinner|happy)[- ]"
                         r"specials?\b|\bbundles?\b|\bpromo|happy[- ]?hour|\bearly[- ]?bird|\brestaurant week\b", re.I)
_SPECIAL = re.compile(r"\bspecials?\b|\bfeatured? offers?\b", re.I)
_QUANTITY = re.compile(r"\b\d+\s?(?:pc|pcs|pieces?|wings|tacos|slices|dozen)\b|\bdozen\b|\b\d+ (?:[\w-]+ ){0,3}for [$£€]?\d|"
                       r"\bfor (?:two|2|four|4)\b|\+|\band an?\b|\bwith (?:an?|any) (?:drink|soda|beer|side)\b", re.I)
_CONDITION = re.compile(r"\bwith (?:a |an |any |the |your )?(?:[$£€]\s?\d+\+? )?(?:purchase|order)\b|\bpurchase of\b|"
                        r"\bmembers?\b|\bcard ?holders?\b|\bpower card\b|\bstudents?\b|\bseniors?\b|\b6[05]\+|"
                        r"first responders?|\bmilitary\b|\bveterans?\b|\bteachers?\b|\bnurses?\b|\bindustry\b|"
                        r"\bcode\b|\bcoupon\b|\b(?:online|pick[- ]?up|take[- ]?out|to[- ]go|delivery|app)[- ](?:only|orders?|exclusive)\b|"
                        r"\bonly (?:online|for pick[- ]?up|on (?:the|our) app|in (?:the|our) app)\b|\b(?:in|via|on) (?:the|our) app\b|"
                        r"\bat the bar\b|\bbar only\b|\bdine[- ]in only\b", re.I)
# the page the row was read off presents what it lists as offers: a deals / value / promo page passes the always-on
# test's (b); a specials / happy-hour / events page makes a set meal an offer, and a combo listed there passes (c)
_DEAL_PAGE = re.compile(r"deal|value|promo|offer|coupon|discount|saving", re.I)
_SPECIAL_PAGE = re.compile(r"special|happy|event|happening|weekly|promo|deal|offer|feature", re.I)
# the row's own summary: "on the everyday menu", "a standing lunch-menu price", "its menu price"
_SAYS_EVERYDAY = re.compile(r"\b(?:every ?day|standing|standard)(?: [\w-]+){0,2} (?:menu|prices?)\b|\b(?:its|the) menu price\b", re.I)
_MEAL_WORDS = re.compile(r"\bmeal\b|\bcombo\b|\bplatter\b|\bwith\b[^.;]*(?:\band\b|&)|\+|\b\d+\s?(?:pc|pcs|pieces?)\b", re.I)


def _num(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _prices(d: dict) -> list[float]:
    ps = [p for i in _rank._jlist(d.get("items")) if isinstance(i, dict) for p in [_num(i.get("price"))] if p is not None]
    p = _num(d.get("price"))
    if p is not None:
        ps.append(p)
    return ps


def stated_saving(d: dict) -> bool:
    """A saving the row states: a saving basis, a regular price above the price, or a stored saving. Pure."""
    if _rank._basis(d) & SAVING_BASIS:
        return True
    p, reg = _num(d.get("price")), _num(d.get("regular_price"))
    if p is not None and reg and reg > p:
        return True
    if any(isinstance(i, dict) and _num(i.get("price")) is not None and (_num(i.get("regular_price")) or 0) > _num(i.get("price"))
           for i in _rank._jlist(d.get("items"))):
        return True
    return bool(_num(d.get("savings_abs")) or _num(d.get("savings_pct")))


def cheap(d: dict) -> bool:
    """(owner) A truly cheap item: every price the row states is under CHEAP_MAX (and at least one is stated). Pure."""
    ps = [p for p in _prices(d) if p > 0]
    return bool(ps) and max(ps) < CHEAP_MAX


def _words(d: dict) -> str:
    quotes = " ".join(str(e.get("quote") or "") for e in d.get("evidence") or () if isinstance(e, dict))
    return f"{d.get('title') or ''} . {d.get('summary') or ''} . {quotes}"


def _own(d: dict) -> str:
    return f"{d.get('title') or ''} . {d.get('summary') or ''}"


def _paths(d: dict) -> list[str]:
    return [_rank._url_path(e.get("url")) for e in d.get("evidence") or () if isinstance(e, dict) and e.get("url")]


def _passes_always_on(d: dict) -> bool:
    """The always-on test on the row's own words and pages: (a) a saving, (b) deal words (or a deals / value page),
    (c) several items or a quantity under a "specials" word (or on a specials page); and a condition makes the price
    a limited offer (QUESTIONS_v2 section 1)."""
    w = _words(d)
    if _SAVING_WORDS.search(w) or _DEAL_WORDS.search(w) or _CONDITION.search(_own(d)):
        return True
    paths = _paths(d)
    if any(_DEAL_PAGE.search(p) for p in paths):
        return True
    named = [i for i in _rank._jlist(d.get("items")) if isinstance(i, dict) and i.get("name")]
    several = len(named) >= 2 or "bundle_price" in _rank._basis(d) or bool(_QUANTITY.search(_own(d)))
    return several and (bool(_SPECIAL.search(w)) or any(_SPECIAL_PAGE.search(p) for p in paths))


def _single(d: dict) -> bool:
    """One item at one price: no bundle / combo basis, at most one named item, and no meal or combo wording ("6pc
    wings meal with fries and drink"). (blind read B: a list of separately priced items was a happy-hour list)"""
    if _rank._basis(d) & {"bundle_price", "combo", "standing_value_menu"}:
        return False
    named = [i for i in _rank._jlist(d.get("items")) if isinstance(i, dict) and i.get("name")]
    return len(named) <= 1 and not _MEAL_WORDS.search(str(d.get("title") or ""))


# (2026-12-09, recall-gaps; blind read of #224's re-read rows) a menu line's name merged into another line's row: the
# Dallas BBQ table mat prints "steak & baby back ribs* 25.99 smokehouse special 25.99" (two entrees, one price each);
# the row read "Smokehouse special: steak & baby back ribs for $25.99", a special made of a dish's name. Read from the
# quote: two or more menu lines (a name, then a bare price) at the row's price, the row's items one line's dish and its
# "special" another line's name.
_MENU_LINE = re.compile(r"([a-z][a-z&'.,/ -]{2,60}?)\*?\s+[$]?(\d{1,3}\.\d\d)\b")
_STOP = {"and", "with", "the", "for", "per", "only", "time", "purchase", "of", "a", "an"}


def _toks(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (s or "").lower()) if w not in _STOP}


def merged_lines(d: dict) -> bool:
    """The row's offer word "special" comes from another menu line's NAME at the same price, not from its own dish
    (module note above). Pure."""
    title = str(d.get("title") or "").lower()
    if not _SPECIAL.search(title):
        return False
    ps = [p for p in _prices(d) if p > 0]
    if len(set(ps)) != 1:
        return False
    price = f"{ps[0]:.2f}"
    for e in d.get("evidence") or ():
        q = str(e.get("quote") or "").lower() if isinstance(e, dict) else ""
        lines = [(m.group(1).strip(" ,.-/"), m.group(2)) for m in _MENU_LINE.finditer(q)]
        same = [n for n, pr in lines if pr == price]
        if len(same) < 2:
            continue
        named = [i.get("name") for i in _rank._jlist(d.get("items")) if isinstance(i, dict) and i.get("name")]
        own = _toks(" ".join(named))
        dish = [n for n in same if own and _toks(n) and _toks(n) <= own | {"combo"}]
        # the other line is itself a dish NAMED a special ("smokehouse special 25.99"), not a heading over the
        # dishes ("lunch special l-egg plant $13.99": the heading runs into the first dish's name)
        spec = [n for n in same if re.search(r"\bspecials?$", n) and len(_toks(n)) <= 3 and n not in dish]
        if dish and spec:
            return True
    return False


def kind(d: dict) -> str | None:
    """The menu-price kind of a served row (KINDS), or None for a deal. Pure (see the module doc)."""
    if d.get("scope") == "brand" or d.get("chain") or "offer" in d:
        return None
    if stated_saving(d) or cheap(d):
        return None
    if merged_lines(d):
        return "menu_price"
    if _rank.menu_price_of(d):
        return "menu_price"
    if _rank.everyday_of(d, _rank.profile(d)):
        # (blind read A, 2026-12-07) a single item only: 11 of 13 plain single items were menu prices by both readers,
        # an everyday combo 8 of 23 (its page lists it under "deals" / "specials" headings the row's words do not
        # carry), so a combo stays a deal
        # (2026-12-22) ... unless the row itself says it is the everyday price: its items are then menu neighbours
        if not _single(d) and (_rank._basis(d) & {"bundle_price", "combo", "standing_value_menu"}
                               or min([_num(i.get("price")) or 0 for i in _rank._jlist(d.get("items"))
                                       if isinstance(i, dict)] or [0]) < CHEAP_MAX      # (a combo's parts carry no price)
                               or not _SAYS_EVERYDAY.search(str(d.get("summary") or ""))):
            return None
        return None if _passes_always_on(d) else "staple"
    return None


_MEMO: dict = {}
_MEMO_MAX = 200_000


def row_kind(d: dict) -> str | None:
    """kind(d), remembered by the row's profile key (search._read_graph's `_pk`: its id, words, terms and tags), so a
    row read again from the graph cache is classed once. Never mutates the row (the graph cache shares it)."""
    k = d.get("_pk")
    if k is None:
        return kind(d)
    # (review) kind() also reads the regular price and the quotes and urls, which `_pk` leaves out
    k = (k, d.get("regular_price"), tuple((e.get("url"), e.get("quote")) for e in d.get("evidence") or ()
                                          if isinstance(e, dict)))
    try:
        return _MEMO[k]
    except KeyError:
        pass
    except TypeError:                # an unhashable key: class it each time
        return kind(d)
    if len(_MEMO) >= _MEMO_MAX:
        _MEMO.clear()
    got = _MEMO[k] = kind(d)
    return got


def is_menu_price(d: dict) -> bool:
    return on() and row_kind(d) is not None


def kind_of(con, deal_id: str) -> str | None:
    """kind() of a stored venue row, read from the store (its fields, tags and quotes): the ontology's
    `menu_price(deal)` for get_object. None when the split is off or the row is not there. Reads only."""
    if not on():
        return None
    cur = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,))
    r = cur.fetchone()
    if r is None:
        return None
    d = dict(zip([c[0] for c in cur.description], tuple(r)))
    d["tags"] = {}
    for dim, v in con.execute("SELECT dim, value FROM tags WHERE deal_id=?", (deal_id,)):
        d["tags"].setdefault(dim, []).append(v)
    d["evidence"] = [{"url": u, "quote": q} for u, q in con.execute("SELECT url, quote FROM evidence WHERE deal_id=?",
                                                                     (deal_id,))]
    d["days"] = _rank._jlist(d.get("days")) if isinstance(d.get("days"), str) else d.get("days")
    return kind(d)

