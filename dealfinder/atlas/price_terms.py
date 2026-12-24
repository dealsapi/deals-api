"""Price terms and meal hours the row's own words (or the page it cites) state, at the write point (2026-12-06,
price-terms; docs/DECISIONS.md "Price ranges, missing prices and meal hours at the write point (price-terms)").

The 12-06 evening gate (strict v2.1 reading, served precision 76.7%) judged 7 served rows (and 8 changed rows)
terms_wrong for a price: a range stored as one flat price ("$10-$12 pizza" stored as $10), a "from $6" price stored as
if it were the price, or no price at all where the row's own quote states one ("... + 2l soda for $29.99"; "$5
bottled beer, $6 draft beer, $9 classic margaritas" with no items stored; "a happy hour beer on us" with no price);
and 6 more for hours a lunch heading or a lunch-hours line on the cited page states but the row does not carry
("lunch menu saturdays & sundays 12pm - 4pm" above "sangria sundays $15"). Each rule here is pure, runs at the write
point (writer.write_local, every venue row but the rolling parser's) and as the store-only job `jobs price-terms`
(dry run by default; --apply --log F; --undo --log F):

  range        an item priced $A that the row's own words give only as a range "$A-$B" ("$10-$12 pizza", "$4-$5
               food specials"; never when the same words also state $A alone): the item keeps price A (the floor,
               so a price filter still finds it) and gets `price_max` B. The first of title, summary, quote lines
               that states a range from $A decides B
  from         an item priced $A that the row's own words state only as a floor ("bites starting at $6", "spirits
               from $6", "$23.10+"): the item gets `price_from` true
  fill_price   a row with no price and no priced item whose own quote and title state the same one amount and no
               other ("pizza, wings & soda deal ... for $29.99"): price A (and the one item's price, when it has one
               item). Never an amount off, a minimum spend or a range
  free         a row with no price and one unpriced item whose title says "free" and whose quote says the item is
               free ("a happy hour beer on us", "complimentary", "free"), with no amount anywhere: price 0, the
               item's price 0 (price 0 is how a free item is stored)
  quote_items  a row with no price and no items whose own quote is a list of "$N thing" / "thing $N off" entries
               and whose title states the same amounts: those items ("all tacos $1 off" -> "all tacos ($1 off)",
               price null); price = the first item's
  item_price   an unpriced item of a row whose other items are priced, when the page the row cites prints that
               item with a price within ITEM_NEAR characters of the row's quote ("... adobada fries $11.99 ...
               michelada $8.5"; "$ 3 off wine by the glass"): price N (or "name ($N off)")
  price_side   (2026-12-16, NYC outreach review: Wonderville's "$6 well drinks $8 frozens" stored as $8 well drinks)
               an item whose stored price is the amount printed just AFTER its name, in a quote that prints its prices
               BEFORE the names ("$6 narragansett + whiskey shot $6 estrella + tequila shot $6 well drinks $8
               frozens"): every priced item of the row is found in the quote with an amount right before its name, at
               least two of them carry exactly that amount, and none but the misread ones carries the amount after.
               The item gets the amount before its name; a "$<old> <name>" in the title or summary is rewritten the
               same way, and the row's headline price when it was that item's
  amount_off   (2026-12-22, "$2 off house margarita" stored as a $2 house margarita) an item priced $A where the row's own words
               give $A only as an amount off, beside that item's name: "name ($A off)", price null
  add_on       (2026-12-23, "$1 lunch combo: any burger or sandwich with a side and fountain drink") the quote gives $A as
               the price of what is added ("order any burger or sandwich and add a side and fountain drink for just
               $1") and the title, summary or item at $A sells both for it: they say "add <that> to <this> for $A"
  meal_hours   a row with no end hour that names one meal period (lunch, brunch) in its own words, or whose cited
               page's URL names one ("/lunch-menu/"): the window the page states for that meal, when every place
               on its pages that ties a clock window to that meal word gives the same one ("lunch menu saturdays &
               sundays 12pm - 4pm" and "sat-sun: lunch 12pm - 4pm"), it is a plausible window for the meal, its
               days (if any) include the row's, and a stored start agrees; or one "available 11 am-3 pm" line just
               after the row's quote on a row that names the meal

The served item carries `price_max` / `price_from` (search._items, the gate packet), so an answer reads "$10-$12"
or "from $6". Nothing here fetches or calls a model; the job reads stored page text only.

ATLAS_PRICE_TERMS (default ON at the write point; `0` turns it off); the job runs only when asked."""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
from datetime import datetime, timezone

SOURCE = "price-terms"
STATUS = "repaired"
KINDS = ("range", "from", "fill_price", "free", "quote_items", "price_side", "amount_off", "add_on", "item_price",
         "meal_hours")
# (read A, judging/price-terms-2026-12-06) item_price wrote a wrong price or item on 3 of 16 rows read and meal_hours
# wrong hours on 1 of 4; both are left out of the default (the job runs them only with --kind) and of the write point
DEFAULT_KINDS = ("range", "from", "fill_price", "free", "quote_items", "price_side", "amount_off", "add_on")
PRICE_KINDS = DEFAULT_KINDS  # what a rolling parser row gets (its schedule is the page's structure), and the write point:
                          # (review) hours added at a re-read are "not stated for this offer" to writer.rewrite_check,
                          # which holds the row; meal_hours is the job's, and keep_hours carries them over a re-read
ITEM_NEAR = 300           # an unpriced item's price is read only this close to the row's quote on its page
MEAL_NEAR = 40            # a meal word and its clock window: one statement, at most this many characters apart
AFTER_QUOTE = 250         # "available 11 am-3 pm" this close after the row's quote
MEAL_SPAN = {"lunch": ((10 * 60, 13 * 60), (13 * 60, 17 * 60)),          # (start range, end range), minutes
             "brunch": ((7 * 60, 12 * 60), (12 * 60, 17 * 60))}


def on() -> bool:
    """ATLAS_PRICE_TERMS: default on; `0` / off / false turns the write point off (the job runs only when asked)."""
    return _switch("ATLAS_PRICE_TERMS")


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _fold(s: str | None) -> str:
    from . import verify
    return verify._fold(s or "")


def _num(v) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < 0.005


# ---------------------------------------------------------------- money in the row's words
_A = r"(\d{1,4}(?:\.\d{1,2})?)(?!\.?\d)"     # (review) "$14.99" is never read as "$14" when a check after it fails
_RANGE = re.compile(rf"[$]\s?{_A}(?:\s?(?:-|–|—|to)\s?[$]\s?|(?:-|–|—)){_A}"
                    rf"(?![\d%]|:\d|\s?(?:am|pm|a\.m|p\.m|%)|\s?(?:-|–)\s?\d)", re.I)
_FROM = re.compile(rf"\b(?:from|starting at|starts at|starting from|as low as)\s+[$]\s?{_A}(?![\d.])|[$]\s?{_A}\+(?![\s$]*\d)",
                   re.I)
_MONEY = re.compile(rf"[$]\s?{_A}(?![\d])")
_OFF_AFTER = re.compile(r"^\s?(?:off|discount)\b", re.I)


def _money(text: str) -> list[tuple[float, str]]:
    """[(amount, how)] for each $ figure: how = range_lo | range_hi | from | off | plain."""
    out: list[tuple[float, str]] = []
    taken: list[tuple[int, int]] = []
    for m in _RANGE.finditer(text):
        lo, hi = float(m.group(1)), float(m.group(2))
        if lo < hi <= lo * 4:
            out += [(lo, "range_lo"), (hi, "range_hi")]
            taken.append((m.start(), m.end()))
    for m in _FROM.finditer(text):
        if not any(a <= m.start() < b for a, b in taken):
            out.append((float(m.group(1) or m.group(2)), "from"))
            taken.append((m.start(), m.end()))
    for m in _MONEY.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        out.append((float(m.group(1)), "off" if _OFF_AFTER.match(text[m.end():m.end() + 12]) else "plain"))
    return out


def _own(row: dict, quotes: list[str]) -> list[tuple[str, str]]:
    return [(k, str(row.get(k) or "")) for k in ("title", "summary") if row.get(k)] + \
        [("quote", str(q)) for q in quotes or [] if q]


def _span(t: str, q: str) -> tuple[int, int] | None:
    """Where the row's quote stands in the folded page text (discover._quote_pos anchors on a part of it: the span
    runs to the quote's full length from its start)."""
    from . import discover
    fq = _fold(q)
    pos = discover._quote_pos(t, fq) if fq else None
    return (pos[0], max(pos[1], pos[0] + len(fq))) if pos else None


def _items(row: dict) -> list[dict]:
    return [dict(i) for i in (_jl(row.get("items")) or []) if isinstance(i, dict)]


# ---------------------------------------------------------------- the rules (pure)
def range_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"items": [...]} with price_max set on every item priced $A that the row's own words give only as a range."""
    items = _items(row)
    if not items:
        return None
    own = _own(row, quotes)
    plain = {round(a, 2) for _s, t in own for a, how in _money(t) if how in ("plain", "from")}
    first: dict[float, tuple[float, str, str]] = {}
    for src, t in own:
        for m in _RANGE.finditer(t):
            lo, hi = float(m.group(1)), float(m.group(2))
            if lo < hi <= lo * 4 and round(lo, 2) not in first:
                first[round(lo, 2)] = (hi, f"{src}: {m.group(0)}", _fold(t[m.end():m.end() + 40]))
    prices = [_num(i.get("price")) for i in items if _num(i.get("price")) is not None]
    changed, why = False, []
    for it in items:
        p = _num(it.get("price"))
        if p is None or it.get("price_max") is not None:
            continue
        k = round(p, 2)
        if k in first and any(p + 0.005 < x <= first[k][0] + 0.005 for x in prices):
            continue                      # "fajitas $19-$28" over items priced 19, 23, 27: the range sums the items up
        # the range is this item's: a word of its name follows the range ("$10-$12 pizza"), or the row prices two or
        # more items at the floor (the extraction copied the floor over the group "$4-$5 bites and hand rolls" names)
        nw = {w for w in re.findall(r"[a-z]{4,}", _fold(it.get("name")))}
        said = set(re.findall(r"[a-z]{4,}", (first.get(k) or (0, "", ""))[2]))
        group = sum(1 for x in prices if _same(x, p)) >= 2
        if k in first and k not in plain and ({w.rstrip("s") for w in nw} & {w.rstrip("s") for w in said} or group):
            it["price_max"] = first[k][0]
            changed = True
            if first[k][1] not in why:
                why.append(first[k][1])
    return ({"items": items}, "; ".join(why)[:200]) if changed else None


def from_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"items": [...]} with price_from on every item priced $A the row's own words state only as a floor."""
    items = _items(row)
    if not items:
        return None
    from . import conditions
    ms = [(a, how) for _s, t in _own(row, quotes) for a, how in _money(t)]
    mins = {round(x, 2) for _s, t in _own(row, quotes) for x, _a, _b in conditions._min_spend(t)}
    floor = {round(a, 2) for a, how in ms if how == "from"} - mins
    plain = {round(a, 2) for a, how in ms if how == "plain"}
    texts = [t for _s, t in _own(row, quotes)]
    n_priced = sum(1 for i in items if _num(i.get("price")) is not None)
    changed = []
    for it in items:
        p = _num(it.get("price"))
        if p is None or it.get("price_from") or it.get("price_max") is not None:
            continue
        if round(p, 2) in floor and round(p, 2) not in plain and (n_priced == 1 or _from_beside(it, p, texts)):
            it["price_from"] = True
            changed.append(f"${p:g}")
    return ({"items": items}, f"stated as a floor: {', '.join(changed)}"[:200]) if changed else None


def _from_beside(it: dict, p: float, texts: list[str]) -> bool:
    """Is the floor said of this item ("spirits from $6"), not of a list it is one entry of ("lunch specials from
    $11.99" over items priced 11.99, 14.99, 15.99)? A word of the item's name stands just before the floor."""
    words = {w for w in re.findall(r"[a-z]{4,}", _fold(it.get("name"))) if w not in ("with", "from", "starting", "each")}
    if not words:
        return False
    for t in texts:
        ft = _fold(t)
        for m in _FROM.finditer(ft):
            if not _same(float(m.group(1) or m.group(2)), p):
                continue
            before = ft[max(0, m.start() - 40):m.start()]
            before = re.split(r"[$·•|,;]", before)[-1]
            if any(re.search(rf"\b{re.escape(w)}", before) for w in words):
                return True
    return False


def _unpriced(row: dict) -> bool:
    return _num(row.get("price")) is None and not any(_num(i.get("price")) is not None for i in _items(row))


_PRICE_NOT_BEFORE = re.compile(r"(?:\bsave|\bsaving|\bsavings|\bup to|\bover|\bunder|\babove|\bbelow|\bmore than|\bless than|"
                               r"\bregular(?: price)?|\breg\.?|\bvalue|\bvalued at|\bworth|\bgift|\bcredit|\bbonus|\bearn|"
                               r"\bspend|\bminimum|\bmin\.?|\bextra|\badd|\bplus|\bupgrade|\bdeposit|\btip|\bfee|\bcharge)\W*$",
                               re.I)
_PRICE_NOT_AFTER = re.compile(r"^\s*(?:\+|or more|or less|and up|in (?:rewards|credit|points|bonus|food)|value|worth|off|"
                              r"discount|credit|gift|reward|bonus|minimum|min\b|purchase|spend|order|more|extra|fee|deposit)",
                              re.I)


def fill_price_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"price": A[, "items"]} for a row with no price whose own quote and title state the same one amount only."""
    from . import conditions
    if not _unpriced(row) or row.get("deal_type") in ("percent_off", "amount_off"):
        return None
    title = str(row.get("title") or "")
    if re.search(r"%|\bhalf\b|\b1/2\b|\bfree\b|\boff\b|\bbogo\b|\bbuy\b|\bpass\b|\bper\b|\beach\b", title, re.I):
        return None                                         # "20% off appetizers and $20 hookahs": two offers
    qs = [str(q) for q in quotes or [] if q]
    if not qs:
        return None
    tm = _money(title)
    qm = [x for q in qs for x in _money(q)]
    if not tm or not qm or any(h != "plain" for _a, h in tm + qm):
        return None
    amts = {round(a, 2) for a, _h in tm + qm}
    if len(amts) != 1:
        return None
    a = amts.pop()
    for t in [title] + qs:
        for m in _MONEY.finditer(t):
            if _PRICE_NOT_BEFORE.search(t[max(0, m.start() - 24):m.start()]) or \
                    _PRICE_NOT_AFTER.match(t[m.end():m.end() + 20]):
                return None                                 # "save up to $5", "bottles over $50", "$10 in rewards"
    if any(abs(x - a) < 0.005 for t in [title] + qs for x, _s, _e in conditions._min_spend(t)):
        return None                                         # "on $15+ orders" is a minimum, not the price
    out: dict = {"price": a}
    items = _items(row)
    if len(items) == 1 and _beside(items[0], a, [title] + qs):
        items[0]["price"] = a          # (review) "oysters for $2.25" does not price a "drinks and food specials" item
        out["items"] = items
    return out, f"the quote and title state ${a:g} and no other amount"


_GENERIC = {"happy", "hour", "special", "food", "drink", "deal", "offer", "menu", "item", "daily", "weekly", "night",
            "fall", "spring", "summer", "winter", "week", "with", "and", "lunch", "dinner", "brunch", "combo", "your"}


def _beside(it: dict, a: float, texts: list[str]) -> bool:
    words = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", _fold(it.get("name")))} - _GENERIC
    for t in texts:
        ft = _fold(t)
        for m in _MONEY.finditer(ft):
            if _same(float(m.group(1)), a):
                near = ft[max(0, m.start() - 30):m.end() + 30]
                if words & {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", near)}:
                    return True
    return False


_FREE_T = re.compile(r"\bfree\b|\bcomplimentary\b|\bon us\b|\bon the house\b", re.I)
_FREE_NOT = re.compile(r"\b(?:gluten|dairy|sugar|nut|meat|fat|alcohol|cage|guilt|tax|hassle|stress|worry|smoke|hands)[- ]free\b|"
                       r"\bfree (?:wi-?fi|parking|delivery|shipping|refills? on (?:coffee|soda)|admission|entry|cover)\b|"
                       r"\bfree (?:of|from)\b|\bfeel free\b|\bfree time\b", re.I)


def free_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"price": 0, "items": [...]} for a one-item row whose title says free and whose quote says the item is free."""
    items = _items(row)
    if not _unpriced(row) or len(items) != 1 or row.get("deal_type") in ("percent_off", "amount_off", "bogo"):
        return None
    title = str(row.get("title") or "")
    qs = [str(q) for q in quotes or [] if q]
    if not re.match(r"\s*(?:free|complimentary)\b", title, re.I) or _FREE_NOT.search(title):
        return None
    if any(_money(t) for t in [title] + qs):
        return None
    hit = next((q for q in qs if _FREE_T.search(q) and not _FREE_NOT.search(q)), None)
    if not hit:
        return None
    items[0]["price"] = 0.0
    return {"price": 0.0, "items": items}, f"title says free; quote: {_FREE_T.search(hit).group(0)}"


_LABEL = re.compile(r"^[^$:]{0,40}:\s*")
_SEG_PRICE_FIRST = re.compile(rf"^[$]\s?{_A}\s+(?P<n>[a-z][a-z0-9 &'’/.-]{{1,50}}?)\s*$", re.I)
_SEG_OFF = re.compile(rf"^(?P<n>[a-z][a-z0-9 &'’/.-]{{1,50}}?)\s+[$]\s?{_A}\s+off\s*$|^[$]\s?{_A}\s+off\s+(?P<n2>[a-z][a-z0-9 &'’/.-]{{1,50}}?)\s*$",
                      re.I)


def _quote_list(q: str) -> list[dict] | None:
    """The items of a quote that is a list of "$N thing" / "thing $N off" entries, else None."""
    body = re.split(r"\.(?!\d)", q, maxsplit=1)[0]
    body = _LABEL.sub("", body.strip())
    segs = [s.strip() for s in re.split(r"[,;•·|]", body) if s.strip()]
    if len(segs) < 2:
        return None
    out = []
    for s in segs:
        m = _SEG_PRICE_FIRST.match(s)
        if m:
            out.append({"name": m.group("n").strip(), "price": float(m.group(1)), "regular_price": None})
            continue
        m = _SEG_OFF.match(s)
        if m:
            n = (m.group("n") or m.group("n2")).strip()
            amt = float(m.group(2) if m.group("n") else m.group(3))
            out.append({"name": f"{n} (${amt:g} off)", "price": None, "regular_price": None, "_amt": amt})
            continue
        return None
    return out


def quote_items_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"items": [...], "price": first price} for a row with no price and no items whose quote lists them."""
    if _items(row) or _num(row.get("price")) is not None:
        return None
    tset = {round(a, 2) for a, _h in _money(str(row.get("title") or ""))}
    for q in quotes or []:
        got = _quote_list(str(q or ""))
        if not got:
            continue
        qset = {round(i["price"] if i["price"] is not None else i["_amt"], 2) for i in got}
        if qset and qset == tset:
            for i in got:
                i.pop("_amt", None)
            first = next((i["price"] for i in got if i["price"] is not None), None)
            return {"items": got, "price": first}, f"the quote lists {len(got)} priced items"
    return None


_P = rf"[$]\s?{_A}"


def _sides(name: str, q: str) -> tuple[float | None, float | None] | None:
    """(amount right before the item's name, amount right after it) in the folded quote, or None when the name is
    not in it, or is in it more than once (which mention is the item's is then unknown)."""
    n = _fold(name)
    if len(n) < 3:
        return None
    hits = [m.start() for m in re.finditer(re.escape(n), q)]
    if len(hits) != 1:
        return None
    a, b = hits[0], hits[0] + len(n)
    if (a and q[a - 1].isalnum()) or (b < len(q) and q[b].isalnum()):
        return None                     # part of a longer word
    before = re.search(rf"{_P}\s*$", q[:a])
    after = re.match(rf"\s*{_P}(?!\s*(?:off|discount)\b)", q[b:])
    return (float(before.group(1)) if before else None, float(after.group(1)) if after else None)


def price_side_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"items": [...], (title / summary / price)} for the items of a price-first list stored with the amount printed
    after their name (the next entry's price). Pure."""
    items = _items(row)
    priced = [i for i in items if _num(i.get("price")) is not None and str(i.get("name") or "").strip()]
    if len(priced) < 3:
        return None
    for q in quotes or []:
        fq = _fold(str(q or ""))
        sides = [_sides(str(i["name"]), fq) for i in priced]
        if any(sd is None or sd[0] is None for sd in sides):
            continue                    # every priced item must stand right after an amount: a price-first list
        good = [i for i, sd in zip(priced, sides) if _same(_num(i["price"]), sd[0])]
        bad = [(i, sd) for i, sd in zip(priced, sides) if not _same(_num(i["price"]), sd[0])]
        if len(good) < 2 or not bad or len(bad) >= len(good) or \
                any(not _same(_num(i["price"]), sd[1]) for i, sd in bad):
            continue                    # a misread must be the amount after the name, and the minority
        fix = {id(i): sd[0] for i, sd in bad}
        new_items = []
        for i in items:
            j = dict(i)
            if id(i) in fix:
                j["price"] = fix[id(i)]
            new_items.append(j)
        out: dict = {"items": new_items}
        for k in ("title", "summary"):
            t = str(row.get(k) or "")
            t2 = t
            for i, sd in bad:
                rx = re.compile(rf"[$]\s?{re.escape(f'{_num(i['price']):g}')}(?:\.00)?(?!\.?\d)(\s+{re.escape(str(i['name']).strip())})",
                                re.I)
                t2 = rx.sub(lambda m, p=sd[0]: f"${p:g}{m.group(1)}", t2, count=1)
            if t2 != t:
                out[k] = t2
        hp = _num(row.get("price"))
        if hp is not None and any(_same(hp, _num(i["price"])) for i, _sd in bad) and \
                not any(_same(hp, _num(i["price"])) for i in good):
            out["price"] = min(sd[0] for _i, sd in bad)
        why = ", ".join(f"{i['name']} ${_num(i['price']):g} -> ${sd[0]:g}" for i, sd in bad)
        return out, f"price-first list, the amount after the name was stored: {why}"
    return None


# The sentence that prices what is added, its base named. Never "start with a bagel and add a coffee, all for only $6"
_FOR = rf",?\s+for\s+(?:(?:just|only)\s+)?(?:[-–]\s?)?[$]\s?{_A}(?!\s?(?:total|off|for both|all in)\b)"
_PART = r"[^$.;:|()!?]"
_BASE, _ADD = rf"(?P<base>(?:any|an?|your)\s{_PART}{{2,60}}?)", rf"(?P<add>(?:(?!\ball\b){_PART}){{3,80}}?)"
_ADD_ON = [re.compile(rx, re.I) for rx in (
    rf"\b(?:order|buy|purchase|get)\s+{_BASE},?\s+(?:and\s+)?add\s+{_ADD}{_FOR}",
    rf"\badd\s+{_ADD}\s+to\s+{_BASE}(?:\s+order)?{_FOR.replace('for', '(?:for|order)', 1)}",
    rf"\bmake\s+{_BASE}\s+a\s+(?:combo|meal),?\s+(?:with|including)\s+{_ADD}{_FOR}")]
_ADDED = re.compile(r"\badd|\bextra\b|\bmore\b|\bupgrade|\bmake\b", re.I)
_LINK = {"any", "and", "with", "plus", "for", "the", "your", "just", "only", "combo", "meal"}


def add_on_of(row: dict, quotes: list[str]) -> tuple[dict, str] | None:
    """{"title" / "summary" / "items"} of a row that sells the whole at the price its quote asks for the added part. Pure."""
    def words(t):
        return [w for w in re.findall(r"[^\W\d_]{3,}|\d+", t.lower()) if w not in _LINK]

    for m in (m for q in quotes for rx in _ADD_ON for m in rx.finditer(q)):
        price, base, add = float(m[3]), m["base"].strip(), m["add"].strip()
        cost = f"{price:.2f}".replace(".00", "")
        amt = rf"[$]\s?(?:{price:.2f}|{re.escape(f'{price:g}')})(?![\d.]*\d)"

        def whole(text: str) -> tuple[int, int] | None:
            """Where `text` names the base and then what is added, with nothing that says it is added."""
            at = [[k for w in words(x) for k in [re.search(rf"\b{w}\w*", text, re.I)] if k] for x in (base, add)]
            if not all(at) or _ADDED.search(text):
                return None
            a, b = min(k.start() for k in at[0]), max(k.end() for k in at[1])
            known = words(f"{base} {add}")
            return (a, b) if a < min(k.start() for k in at[1]) and \
                all(any(w.startswith(x) or x.startswith(w) for x in known) for w in words(text[a:b])) else None

        def reword(text: str) -> str | None:
            """The same text saying what the price buys: the words before the base and after the added part stay."""
            label = text.find(":") + 1
            at = whole(text[label:])
            if not at or not re.search(amt, text) or any(not _same(p, price) for p, _how in _money(text)):
                return None
            a, b = at[0] + label, at[1] + label
            head = re.sub(rf"(?:\bfor\s+)?{amt}\s?", "", text[:a], flags=re.I)
            head = re.sub(r"\s*\b(?:(?:you can\s+)?(?:order|buy|get)\s+|for\s+)?(?:any|an?|your)?\s*$", "", head, flags=re.I).strip(" ,;:")
            tail = re.sub(rf"^\s*(?:for\s+)?(?:(?:just|only)\s+)?{amt}", "", text[b:], flags=re.I)
            caps = {w.lower(): w for w in re.findall(r"(?<=[a-z,&] )[A-Z]\w+", text[a:b])}
            say = re.sub(r"\w+", lambda k: caps.get(k[0], k[0]), f"add {add} to {base} for ${cost}")
            return f"{head[0].upper()}{head[1:]}: {say}{tail}" if head else f"A{say[1:]}{tail}"

        out = {k: t for k in ("title", "summary") for t in [reword(str(row.get(k) or ""))] if t}
        items = _items(row)
        for i in items:
            name = str(i.get("name") or "")
            if _same(_num(i.get("price")), price) and whole(name[name.find(":") + 1:]):
                i["name"] = re.sub(r"^an? ", "", f"{add} added to {base}", flags=re.I)
                out["items"] = items
        if out:
            return out, f"${cost} is the price of what is added: {m[0][:160]}"
    return None


def amount_off_of(row: dict, quotes: list[str], pages: list[str] = ()) -> tuple[dict, str] | None:
    """{"items", "price"}: an amount off stored as an item's price is taken out of it, unless a page prices the item at it."""
    items, texts, changed = _items(row), [_fold(t) for _s, t in _own(row, quotes)], []
    plain = {round(a, 2) for t in texts for a, how in _money(t) if how != "off"}
    for it in items:
        p = _num(it.get("price"))
        words = [w[:-1] if w.endswith("s") else w for w in re.findall(r"[a-z]{4,}", _fold(it.get("name")))]
        if not p or round(p, 2) in plain or not words:
            continue
        name = re.escape(_fold(it.get("name")))
        amt = rf"[$]\s?{re.escape(f'{p:g}')}(?:\.00)?(?![\d.]*\d)"
        said = any(re.search(rf"{amt}\s?off (?:all |any |our |select )?{name}\b", t) for t in texts)
        if not said and any(re.search(rf"\b{name}\W{{1,4}}{amt}(?!\s?off)|{amt}\s{name}\b", _fold(t)) for t in pages or ()):
            continue                           # "$5 off 42oz das boot | pbr das boot 20oz $5"
        off = [m[2] for t in texts for m in re.finditer(rf"[$]\s?{_A}\s?off\b(?! the\b)([^$,;.|]*)", t) if _same(float(m[1]), p)]
        hit = [w for w in words if any(re.search(rf"\b{w}", x) for x in off)]
        if hit and (hit[0] == words[0] or 2 * len(hit) >= len(words)):          # not "$3 off cocktails" for a shrimp cocktail
            it["price"] = None
            if not re.search(r"[$]\s?\d[\d.]* off\b", str(it["name"]), re.I):
                it["name"] = f"{it['name']} (${p:g} off)"
            changed.append(it["name"])
    if not changed:
        return None
    price = next((i["price"] for i in items if _num(i.get("price")) is not None), None)
    return {"items": items, "price": price}, f"an amount off, not a price: {', '.join(changed)}"[:200]


def item_price_of(row: dict, quotes: list[str], pages: list[str]) -> tuple[dict, str] | None:
    """{"items": [...]} pricing an unpriced item that its page prints with a price near the row's quote."""
    items = _items(row)
    if len(items) < 2:
        return None
    # a row with a priced item prices its missing one; a row with none takes only an amount off, and only when its
    # own title states one ("$3 off menu cocktails"): a plain price beside an unpriced row may be the menu's
    priced = any(_num(i.get("price")) is not None for i in items)
    if not priced and not any(h == "off" for _a, h in _money(str(row.get("title") or ""))):
        return None
    changed = []
    for it in items:
        name = str(it.get("name") or "").strip()
        if _num(it.get("price")) is not None or len(name) < 5 or re.search(r"[$\d(]", name):
            continue
        fn = _fold(name)
        own = _fold(f"{row.get('title') or ''} | {row.get('summary') or ''}")
        disc_named = bool(re.search(rf"(?:half|1/2|\d\s?%|[$]\s?\d+(?:\.\d\d)?)[- ]?(?:off|price[d]?)\s+(?:\w+\s+){{0,2}}"
                                    rf"{re.escape(fn.split()[0])}", own))
        got: set = set()
        for p in pages or []:
            t = _fold(p)
            near = []
            for q in quotes or []:
                pos = _span(t, q) if q else None
                if pos:
                    near.append((max(0, pos[0] - ITEM_NEAR), pos[1] + ITEM_NEAR))
            for m in re.finditer(rf"(?<![a-z]){re.escape(fn)}(?![a-z])", t):
                # "$3 off wine by the glass": an amount off is a deal wherever the page prints it; a plain price
                # only beside the row's own quote (elsewhere it is the menu's price)
                a = re.match(rf"\s*(?:ea\.?|each)?\s*[$]\s?{_A}(?![\d])(?!\s?(?:off|-|–))", t[m.end():m.end() + 14])
                b = re.search(rf"[$]\s?{_A}\s+off\s+(?:(?:all|any|select|our)\s+)?$", t[max(0, m.start() - 22):m.start()])
                if b:
                    got.add(("off", float(b.group(1))))
                elif a and priced and not disc_named and any(lo <= m.start() < hi for lo, hi in near):
                    got.add(("price", float(a.group(1))))
        if len(got) == 1:
            how, v = got.pop()
            if how == "price":
                it["price"] = v
                changed.append(f"{name} ${v:g}")
            else:
                it["name"] = f"{name} (${v:g} off)"
                changed.append(f"{name} ${v:g} off")
    return ({"items": items}, f"the page prints {'; '.join(changed)} beside the quote"[:200]) if changed else None


_MEAL_WORD = {"lunch": re.compile(r"\blunch(?:eon)?\b", re.I), "brunch": re.compile(r"\bbrunch\b", re.I)}
_MEAL_URL = re.compile(r"/[^/?#]*\b(lunch|brunch)\b[^/?#]*", re.I)
_DAYS_PHRASE = r"(?:[(]?(?:(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?|weekdays?|weekends?|daily|every ?day)" \
               r"(?:\s*(?:-|–|to|thru|through|&|and|,)\s*(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?)*[)]?\s*[:,]?\s*)?"


def _meal_of(row: dict, urls: list[str]) -> str | None:
    words = " | ".join([str(row.get("title") or ""), str(row.get("summary") or "")] +
                       [str(i.get("name") or "") for i in _items(row)])
    named = {m for m, rx in _MEAL_WORD.items() if rx.search(words)}
    if re.search(r"\bdinner\b|\bbreakfast\b|\ball[- ]day\b|\bhappy ?hour\b", words, re.I):
        return None
    if len(named) == 1:
        return named.pop()
    if named:
        return None
    # the page only (the row's words name no meal): every page it cites is that meal's ("/lunch-menu/"), and its
    # words carry no word of its own schedule ("every Thursday", "daily", "rewards points" are not the menu's hours)
    if not urls or re.search(r"\bevery\b|\bdaily\b|\bnightly\b|\bweekly\b|\brewards?\b|\bpoints?\b|\bmembers?\b|"
                             r"\bstudents?\b|\bseniors?\b|\bmilitary\b|\bkids?\b|\bchildren\b|\bbirthday\b", words, re.I):
        return None
    via = [m.group(1).lower() if m else None for u in urls for m in [_MEAL_URL.search(u or "")]]
    return via[0] if via[0] and all(v == via[0] for v in via) else None


def _windows_for(meal: str, text: str) -> list[tuple[tuple, tuple]]:
    """[(days or None, (start, end))] for every place in `text` that ties one clock window to the meal word."""
    from . import rank
    out = []
    for m in _MEAL_WORD[meal].finditer(text):
        seg = text[m.end():m.end() + MEAL_NEAR + 60]
        mm = re.match(rf"\s*(?:menu|hours|time|served|service|specials?|special hours)?\s*[:\-–]?\s*{_DAYS_PHRASE}", seg, re.I)
        rest = seg[mm.end() if mm else 0:]
        sp = rank._TS_RANGE.match(rest)
        if not sp or (mm and mm.end() > MEAL_NEAR):
            continue
        clause = seg[:(mm.end() if mm else 0) + sp.end()]
        tail = seg[(mm.end() if mm else 0) + sp.end():][:30]
        nxt = text[m.end() + (mm.end() if mm else 0) + sp.end():m.end() + (mm.end() if mm else 0) + sp.end() + 40]
        nxt = re.split(r"\b(?:dinner|breakfast|brunch|lunch|happy ?hour|late night)\b", nxt)[0]
        if rank._TS_RANGE.search(nxt):
            continue                   # (review) "lunch mon-fri 11am-3pm, sat-sun 10am-4pm": two windows, not one
        d, spans, _ad = rank.text_schedule(clause)
        if not spans or len(spans) != 1:
            continue
        if not d:
            d2, _s2, _a2 = rank.text_schedule(re.split(r"[.;|]", tail)[0]) if re.match(r"\s*[(]", tail) else (None, (), False)
            d = d2
        # days written just before the meal word: "sat-sun: lunch 12pm - 4pm"
        if not d:
            pre = text[max(0, m.start() - 24):m.start()]
            pm = re.search(rf"{_DAYS_PHRASE}$", pre, re.I)
            if pm and pm.group(0).strip():
                d = rank.text_schedule(pm.group(0) + " 1pm-2pm")[0]
        out.append((tuple(d) if d else None, tuple(spans[0])))
    return out


def meal_hours_of(row: dict, quotes: list[str], pages: list[str], urls: list[str]) -> tuple[dict, str] | None:
    """{"start_time", "end_time"} the page states for the row's one meal period. See the module doc."""
    if row.get("end_time"):
        return None
    meal = _meal_of(row, urls)
    if not meal:
        return None
    wins = set()
    for p in pages or []:
        wins.update(_windows_for(meal, _fold(p)))
    how = f"the page's {meal} hours"
    if not wins:
        # one "available 11 am-3 pm" just after the row's quote, on a row whose own words name the meal
        words = f"{row.get('title') or ''} {row.get('summary') or ''}"
        if not _MEAL_WORD[meal].search(words):
            return None
        from . import rank
        for p in pages or []:
            t = _fold(p)
            for q in quotes or []:
                pos = _span(t, q) if q else None
                if not pos:
                    continue
                after = t[pos[1]:pos[1] + AFTER_QUOTE]
                ms = list(re.finditer(r"\bavailable (?:from )?", after))
                if len(ms) == 1:
                    sp = rank._TS_RANGE.match(after[ms[0].end():])
                    if sp and len(rank._TS_RANGE.findall(after)) == 1:
                        wins.add((None, tuple(rank.text_schedule(sp.group(0))[1][0])))
        how = "an 'available' line after its quote"
    if len({w[1] for w in wins}) != 1:
        return None
    (s, e) = next(iter(wins))[1]
    (s_lo, s_hi), (e_lo, e_hi) = MEAL_SPAN[meal]
    if not (s_lo <= s <= s_hi and e_lo <= e <= e_hi):
        return None
    days = {d for w in wins if w[0] for d in w[0]}
    rd = _jl(row.get("days")) or []
    if days and not rd:
        return None                    # (review) "lunch mon-fri 11am-3pm" is not every day's window
    if days and rd and not set(rd) <= days:
        return None
    st, en = f"{s // 60:02d}:{s % 60:02d}", f"{e // 60:02d}:{e % 60:02d}"
    if row.get("start_time") and row["start_time"] != st:
        return None
    return {"start_time": st, "end_time": en}, f"{how}: {st}-{en}"


# ---------------------------------------------------------------- one row
def changes_of(row: dict, quotes: list[str], pages: list[str], urls: list[str], kinds: tuple = KINDS) -> list[dict]:
    """Every change the rules make to one row: [{kind, set: {field: new}, why}], each judged on the row as the earlier
    ones left it. Pure."""
    r = dict(row)
    out = []
    qs = [q for q in quotes or [] if q]
    steps = (("quote_items", lambda: quote_items_of(r, qs)), ("fill_price", lambda: fill_price_of(r, qs)),
             ("free", lambda: free_of(r, qs)), ("price_side", lambda: price_side_of(r, qs)),
             ("amount_off", lambda: amount_off_of(r, qs, pages)), ("add_on", lambda: add_on_of(r, qs)),
             ("item_price", lambda: item_price_of(r, qs, pages)),
             ("range", lambda: range_of(r, qs)), ("from", lambda: from_of(r, qs)),
             ("meal_hours", lambda: meal_hours_of(r, qs, pages, urls)))
    for kind, fn in steps:
        if kind not in kinds:
            continue
        try:
            g = fn()
        except Exception:  # noqa: BLE001 - a rule that fails changes nothing
            g = None
        if g:
            out.append({"kind": kind, "set": g[0], "why": g[1]})
            r.update(g[0])
    return out


def fill(row: dict, quotes: list[str], page_text: str | None, page_url: str | None,
         kinds: tuple = DEFAULT_KINDS) -> list[str]:
    """writer.write_local's step: the rules on the row's own words and the page it was just read from. Mutates `row`
    (items stay a list); returns what was set. Off with ATLAS_PRICE_TERMS=0."""
    if not on() or row.get("scope") != "venue":
        return []
    was_str = isinstance(row.get("items"), str)
    got = changes_of(row, quotes, [page_text] if page_text else [], [page_url] if page_url else [], kinds)
    for c in got:
        st = dict(c["set"])
        if "items" in st and was_str:
            st["items"] = json.dumps(st["items"])
        row.update(st)
    return [f"{c['kind']}: {c['why']}" for c in got]


def keep_hours(con, did: str, row: dict) -> list[str]:
    """The write point's step: start / end hours `jobs price-terms` wrote on the stored row (its latest deal_change of
    source SOURCE, still the stored values) are carried onto a new read of the row that states none. Mutates `row`;
    reads only."""
    if row.get("start_time") or row.get("end_time"):
        return []
    r = con.execute("SELECT start_time, end_time FROM deals WHERE deal_id=?", (did,)).fetchone()
    ch = con.execute("SELECT source, new_terms FROM deal_change WHERE old_deal_id=? ORDER BY at DESC LIMIT 1",
                     (did,)).fetchone()
    if not r or not (r[0] or r[1]) or not ch or ch[0] != SOURCE or not ch[1]:
        return []
    try:
        nt = json.loads(ch[1]) or {}
    except ValueError:
        return []
    if nt.get("start_time") == r[0] and nt.get("end_time") == r[1]:
        row["start_time"], row["end_time"] = r[0], r[1]
        return [f"kept hours {r[0]}-{r[1]} ({SOURCE})"]
    return []


# ------------------------------------------------------------------------------------------------ the store-only job
_FIELDS = ("items", "price", "start_time", "end_time", "title", "summary")   # title, summary: price_side (12-16)


def plan(con, served_only: bool = False, kinds: tuple = DEFAULT_KINDS, ids: list[str] | None = None) -> dict:
    """Every active venue row the rules change, judged on its stored words and pages: {rows, counts, ...}. Rolling-
    parser rows get the price rules only; owner-decided rows are skipped. Reads only."""
    from collections import Counter
    from . import doubt, offer_terms, rolling, tiers
    where = "" if not ids else f" AND deal_id IN ({','.join('?' * len(ids))})"
    rows = {r["deal_id"]: dict(r) for r in con.execute(
        f"SELECT * FROM deals WHERE status='active' AND scope='venue'{where}", list(ids or []))}
    base = tiers.load(con, list(rows), hold=False)
    served = {d for d, v in base.items() if (v or {}).get("tier") not in (None, "unserved")}
    served -= set(doubt.doubts(con, list(served)))
    ev: dict[str, list[tuple[str, str]]] = {}
    for did, url, q in con.execute("SELECT deal_id, url, quote FROM evidence WHERE quote IS NOT NULL AND quote<>''"):
        if did in rows:
            ev.setdefault(did, []).append((url, q))
    owner = rolling.overridden(con, list(rows))
    pages = offer_terms._Pages(con)
    skipped = Counter()
    out = []
    for did, r in rows.items():
        if served_only and did not in served:
            continue
        rk = kinds
        if str(r.get("found_by") or "").startswith("rolling:"):
            rk = tuple(k for k in kinds if k in PRICE_KINDS)      # a parser row: the price rules only
            if not rk:
                skipped["parser_row"] += 1
                continue
        if did in owner:
            skipped["owner_decided"] += 1
            continue
        qs = ev.get(did) or []
        if not qs:
            continue
        urls = list(dict.fromkeys(u for u, _q in qs))
        need_pages = bool({"item_price", "meal_hours", "amount_off"} & set(rk))
        texts = [t for t in (pages.get(u)[0] for u in urls) if t] if need_pages else []
        ch = changes_of(r, [q for _u, q in qs], texts, urls, rk)
        if ch:
            out.append({"deal_id": did, "venue_id": r["venue_id"], "title": r["title"], "served": did in served,
                        "found_by": r.get("found_by"), "changes": ch, "before": {k: r.get(k) for k in _FIELDS}})
    cnt, cnt_s = Counter(), Counter()
    for o in out:
        for c in o["changes"]:
            cnt[c["kind"]] += 1
            if o["served"]:
                cnt_s[c["kind"]] += 1
    return {"rows": out, "counts": dict(cnt), "counts_served": dict(cnt_s), "rows_changed": len(out),
            "rows_changed_served": sum(1 for o in out if o["served"]), "skipped": dict(skipped)}


def _state(con, did: str) -> dict:
    r = con.execute(f"SELECT {', '.join(_FIELDS)} FROM deals WHERE deal_id=?", (did,)).fetchone()
    wins = [dict(w) for w in con.execute("SELECT * FROM time_window WHERE deal_id=? ORDER BY ord", (did,))]
    return {k: r[k] for k in _FIELDS} | {"windows": wins}


def _same_state(a: dict, b: dict) -> bool:
    keep = ("days", "days_basis", "start_time", "end_time", "hours_basis")
    ks = [k for k in _FIELDS if k in a and k in b]       # a log from before 12-16 has no title / summary
    return {k: a[k] for k in ks} == {k: b[k] for k in ks} and \
        [{k: w.get(k) for k in keep} for w in a["windows"]] == [{k: w.get(k) for k in keep} for w in b["windows"]]


def apply(con, p: dict, log: str) -> dict:
    """Write every planned change, one JSON line per row (before / after) to `log`, a deal_change `repaired` row each
    (source SOURCE), and the row's conditions again (conditions.write_conditions: they read its items). A row whose
    fields moved since the plan is left alone. Caller holds the locks; commits."""
    from collections import Counter
    from . import conditions, store, windows as W, writer
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            did = o["deal_id"]
            before = _state(con, did)
            if {k: before[k] for k in _FIELDS} != o["before"]:
                done["changed_since"] += 1
                continue
            t0 = writer.terms_of(con, did)
            st: dict = {}
            for c in o["changes"]:
                st.update(c["set"])
            W.set_row(con, did, st)
            conditions.write_conditions(con, did)
            after = _state(con, did)
            writer.log_change(con, did, STATUS, SOURCE, t0, writer.terms_of(con, did), None,
                              reason="; ".join(f"{c['kind']}: {c['why']}" for c in o["changes"])[:400])
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": did, "changes": o["changes"],
                                "before": before, "after": after}, default=str) + "\n")
            for c in o["changes"]:
                done[c["kind"]] += 1
            done["rows"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` whose state is still what --apply left (fields and windows); a row changed since
    by another writer is left alone and counted. Commits."""
    from collections import Counter
    from . import conditions, store, windows as W, writer
    done = Counter()
    entries = [json.loads(x) for x in open(log) if x.strip()]
    for e in reversed(entries):
        if e.get("kind") != "apply":
            continue
        did, a, b = e["deal_id"], e["after"], e["before"]
        now = _state(con, did)
        if not _same_state(now, a):
            done["changed_since"] += 1
            continue
        t0 = writer.terms_of(con, did)
        # (a log from before 12-16 has no title / summary)
        W.set_row(con, did, {k: b.get(k, now.get(k)) for k in _FIELDS}, wins=b["windows"])
        conditions.write_conditions(con, did)
        writer.log_change(con, did, STATUS, f"{SOURCE} --undo", t0, writer.terms_of(con, did), None,
                          reason=f"undo of {SOURCE} {e.get('at', '')[:19]}")
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("price-terms", help="(2026-12-06, atlas/price_terms.py) store-only repair of price ranges, "
                                           "'from' prices, missing prices the row's own quote states and meal hours "
                                           "the stored page states; dry run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--kind", action="append", choices=KINDS,
                   help="only these rules (repeatable; default: DEFAULT_KINDS, without item_price and meal_hours)")
    x.add_argument("--served-only", action="store_true", help="only rows served today")
    x.add_argument("--report", default=None, help="write every planned change to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    kinds = tuple(a.kind or DEFAULT_KINDS)
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"price-terms-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "kinds": list(kinds)}
    if mode == "dry-run":
        p = plan(con, served_only=a.served_only, kinds=kinds)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res.update({k: v for k, v in p.items() if k != "rows"})
        res["sample"] = [{"deal_id": o["deal_id"], "title": o["title"][:80], "changes": o["changes"]}
                         for o in p["rows"][:15]]
        print(json.dumps(res, indent=1, default=str))
        return 0
    if not a.no_backup:
        from .jobs import backup_db
        res["backup"] = backup_db()
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if mode == "apply":
                p = plan(con, served_only=a.served_only, kinds=kinds)       # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["counts"], "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
