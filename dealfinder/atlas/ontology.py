"""The ask ontology (atlas/ontology.json: facets with their synonyms, rewrites, negators, moments, calendar) and the
few generic operations on it. No I/O after the first load. intent.py reads every facet from here.

    facet(name) -> [(id, regex)]  a facet's readings in order ("item", "cuisine", "daypart", "category", "deal_type",
                                  "channel", "style"); `words` lists become regexes, `pattern` is used as written
    entry(facet, id)              the entry's data (attributes: cuisine, venue, family, broader, restricted ...)
    fold(s)                       accents off Latin letters ("mañana" -> "manana"); other scripts kept
    rewrite(s) -> (s, [(from, to)])   Spanish / slang / shorthand phrases -> the canonical words the parser reads
    NEGATOR                       regex of the words that turn what follows into an exclusion
    correct(word, vocab)          the vocabulary word a misspelling is one edit from (two for long words), or None
    moments()                     [(regex, (h, m))], first match wins
    holiday_on(day)               the holiday (or holiday eve) a date is, or None
    named_day(text, today)        (date, name) of a holiday named in the words, the next one on/after today
    tag(text, summary, ...)       the one tagger: a deal's words -> {item, cuisine, diet, deal_type, audience, channel:
                                  [ids]}; ingest stores it (discover.onto_tags), serving matches asks on it (rank.facets)
    valid(facet, ids)             the ontology ids among ids (other stored spellings mapped: 'wings' -> 'wing')
    DISH, parents, ancestors, descendants, distance, path, closure_up
                                  the Dish taxonomy (the item facet plus `branded`): is-a links, traversal
    dishes_in(text, brand, skip)  the one rule matcher: a piece of a deal's words -> [(dish id, words)]
"""
import hashlib
import json
import re
import unicodedata
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

_RAW = (Path(__file__).with_name("ontology.json")).read_text()
_DATA = json.loads(_RAW)
# branded items are Dish nodes like any other, with their brand (docs/DECISIONS.md "Dish links"): merged into the
# item facet after the generic dishes; a needs_brand item is never an ask word (it is read only with its brand)
for _bk, _es in _DATA.get("branded", {}).items():
    if _bk.startswith("_"):
        continue
    for _e in _es:
        _DATA["facets"]["item"].append({**_e, "brand": _bk, "brands": [_bk, *_e.get("also", [])],
                                        **({"ask": False} if _e.get("needs_brand") else {})})


def fold(s: str) -> str:
    """Combining accents removed ("café" -> "cafe", "mañana" -> "manana"); CJK and other scripts untouched."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(s or "")) if not unicodedata.combining(c))


def _phrase_rx(p: str) -> str:
    """A vocabulary phrase as a regex: a space also matches a hyphen or nothing, an apostrophe is optional."""
    out = []
    for w in fold(p).lower().split():
        out.append(re.escape(w).replace("'", "'?"))
    return r"[\s-]?".join(out)


def _alt(phrases) -> str:
    return "|".join(_phrase_rx(p) for p in sorted(phrases, key=len, reverse=True))


_REWRITE = {fold(k).lower(): v for k, v in _DATA["rewrite"].items()}
_REWRITE_RX = re.compile(rf"(?<![\w'])(?:{_alt(_REWRITE)})(?![\w'])", re.I)


def rewrite(text: str) -> tuple[str, list[tuple[str, str]]]:
    """`text` (accents folded) with every rewrite phrase replaced; the replacements made, in order."""
    done: list[tuple[str, str]] = []
    s = fold(text)

    def sub(m):
        key = re.sub(r"[\s-]+", " ", m.group(0).lower())
        to = _REWRITE.get(key) or next((v for k, v in _REWRITE.items() if re.fullmatch(_phrase_rx(k), m.group(0), re.I)), m.group(0))
        done.append((m.group(0), to))
        return to

    return _REWRITE_RX.sub(sub, s), done


def _pattern(e: dict, dishes: bool = False) -> str:
    """An entry's regex; `words` become an alternation (plus its `dishes` for the tagger)."""
    if "pattern" in e:
        p = e["pattern"].replace("{beer_brands}", "|".join(_DATA["beer_brands"]))
        return p + ("|" + _alt(e["dishes"]) if dishes and e.get("dishes") else "")
    return _alt(e["words"] + (e.get("dishes", []) if dishes else []))


def facet(name: str) -> list[tuple[str, str]]:
    """A facet's readings for an ask (entries with "ask": false are kinds only the tagger writes)."""
    return [(e["id"], _pattern(e)) for e in _DATA["facets"][name] if e.get("ask", True)]


def entry(name: str, value: str) -> dict:
    return next((e for e in _DATA["facets"][name] if e["id"] == value), {})


# ---------------------------------------------------------------- the tagger (ingest, backfill, untagged rows)
# One deterministic matcher whose vocabulary is this file: a deal's own words -> {facet: [ids]}. Ingest stores the
# result (dims below plus dim 'onto' = VERSION); serving matches the ask's ids against those dims, and runs the same
# function over a row's words when the row was stored before the tagger (rank.facets).
FACETS = ("item", "cuisine", "diet", "deal_type", "audience", "channel")
VERSION = "1"


def entries(f: str) -> list[dict]:
    """A facet's entries; "diet" is the cuisine entries marked diet (an ask reads both as cuisines)."""
    if f in ("cuisine", "diet"):
        return [e for e in _DATA["facets"]["cuisine"] if bool(e.get("diet")) == (f == "diet")]
    return _DATA["facets"][f]


_RX = {f: [(e, re.compile(rf"\b(?:{_pattern(e, True)})\b", re.I)) for e in entries(f)] for f in FACETS}
_NOT_BEFORE = re.compile(r"[ \t\-‑]+" + _DATA["item_not_before"], re.I)
_CTX = {k: re.compile(v, re.I) for k, v in _DATA["audience_context"].items()}
_CH_NOT = re.compile(_DATA["channel_negated"], re.I)
_ALIAS = {f: {t: e["id"] for e in entries(f) for t in [e["id"], *(e.get("tags") or [])]} for f in FACETS}
_CH_COLUMN = {"app": "online", "online": "online", "delivery": "delivery", "pickup": "pickup"}
_CH_GATES = {"delivery_only": "delivery", "pickup_only": "pickup", "app": "online"}


def rx(name: str, value: str):
    """The compiled pattern of one entry (word-bounded), e.g. rx("deal_type", "bogo")."""
    return next((r for e, r in _RX[name] + (_RX["diet"] if name == "cuisine" else []) if e["id"] == value), None)


def valid(name: str, ids) -> list[str]:
    """The ontology ids among `ids` (another stored spelling -> its id: 'wings' -> 'wing', 'free_item' -> 'free')."""
    return list(dict.fromkeys(_ALIAS[name][str(i).lower()] for i in ids or () if str(i).lower() in _ALIAS[name]))


def venue_cuisines(osm: str | None) -> tuple[list[str], list[str]]:
    """(cuisines, diets) a map cuisine value names ("mexican;tacos", "vegan", "middle_eastern")."""
    vals = {x.strip().lower().replace("_", " ") for x in re.split(r"[;,]", str(osm or "")) if x.strip()}
    out: dict[str, list] = {"cuisine": [], "diet": []}
    for f in out:
        for e, _ in _RX[f]:
            names = {e["id"], *e.get("words", []), *(o.replace("_", " ") for o in e.get("osm", []))}
            if vals & names:
                out[f].append(e["id"])
    return out["cuisine"], out["diet"]


DIETS = {e["id"]: e for e in _DATA["facets"]["cuisine"] if e.get("diet")}
_DIET_RX = {i: (re.compile(rf"\b(?:{e['says']})\b", re.I) if e.get("says") else None,
                re.compile(rf"\b(?:{e['near']})\b", re.I) if e.get("near") else None) for i, e in DIETS.items()}


def diet_says(diet: str, text: str, dishes=()) -> str | None:
    """Do these words (a deal's line for the asked dish, or a venue's name) say the diet? "yes": its own words
    (cuisine entry `says`: "vegan", "plant-based") or one of the `dishes` is of that diet (item attribute `diet`: a
    plant-based burger is vegan); "near": close but not said (entry `near`: a veggie burger for a vegan ask; a dish
    whose `diet` is another of the ask's kind), which answers labelled; None: nothing says so (a McDouble)."""
    says, near = _DIET_RX.get(diet, (None, None))
    low = fold(str(text or "")).lower()
    kinds = {x for d in dishes for x in DISH.get(d, {}).get("diet", ())}
    if diet in kinds or (says is not None and says.search(low)):
        return "yes"
    if (near is not None and near.search(low)) or (kinds and near is not None and any(near.search(k) for k in kinds)):
        return "near"
    return None


_GROUP_GAP = re.compile(r"(?=.*(?:[,/&]|\b(?:and|or)\b))[^.;:|$%\d]{1,40}$", re.S)


def _audience_hits(text: str) -> list[str]:
    """The groups an offer's words are for. A word that also means something else (entry `context`: a senior chef)
    counts beside words of eligibility, or in one list with a group that does ("for military, police and nurses")."""
    yes, maybe = [], []
    tier = re.search(r"\badults? ([a-z]+ [a-z]+)", text)         # "adult brunch buffet | senior brunch buffet"
    for e, r in _RX["audience"]:
        for m in r.finditer(text):
            before, after = text[:m.start()], text[m.end():]
            if _CTX["negated"].search(before[-45:]):
                continue                  # "not valid for students", "cannot be combined with military discount"
            if e.get("context") and re.search(r"\badults?\b", text) and (
                    re.search(r"(?:\$\d[\d.]*|\bprices for)\s*$", before) or re.match(r"\s*(?:\(?\d\d\s?\+\)?:?\s*)?\$\d", after)):
                continue                  # "$15.99 adults, $14.99 seniors": a price tier of an offer for everyone
            if e.get("context") and tier and after.lstrip(" 0123456789+").startswith(tier.group(1)):
                continue
            ok = not e.get("context") or _CTX["before"].search(before[-28:]) or _CTX["after"].search(after[:22]) \
                or _CTX["after"].search(m.group(0)) or _CTX["next"].search(after)
            (yes if ok else maybe).append((m.start(), m.end(), e["id"]))
    for _ in range(len(maybe)):
        more = [x for x in maybe if any(_GROUP_GAP.match(text[min(x[1], y[1]):max(x[0], y[0])]) for y in yes)]
        if not more:
            break
        yes, maybe = yes + more, [x for x in maybe if x not in more]
    return [e["id"] for e, _ in _RX["audience"] if any(x[2] == e["id"] for x in yes)]


_PROOF = re.compile(r"\b(?:ids?|i\.d\.|badges?|pass|proof|heroes|residents|employees|workers)\b", re.I)


def names_group(group: str, text: str, proof: bool = True) -> bool:
    """Do the row's words name the group, or ask for proof of anything? A bare gate they do not bear out is the
    reader's slip ("$6 off any large pizza after 9pm", gate student)."""
    rx = next((r for e, r in _RX["audience"] if e["id"] == group), None)          # (no group of ours, "card": kept)
    return rx is None or bool(proof and _PROOF.search(text)) or bool(rx.search(text.lower()))


_DAY = r"(mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:days?)?"
_DAY_BEFORE = re.compile(rf"\b{_DAY}\s*(?:[-:–|(]\s*)?(?:(?:service|is|the)\s+)*$")
_DAY_IN = re.compile(rf"\b{_DAY}\b")


def another_days(group: str, quote: str, days: list[int]) -> bool:
    """Does the page name the group only on a day's own line, and is the row not that day's? "Happy hour 4-6pm daily;
    monday - industry night" says nothing about the happy hour."""
    text, own, on = quote.lower(), set(days) or set(range(7)), set()
    for m in next((r for e, r in _RX["audience"] if e["id"] == group), re.compile(r"(?!)")).finditer(text):
        d = _DAY_IN.search(text[m.start():m.end() + 8]) or _DAY_BEFORE.search(text[max(0, m.start() - 25):m.start()])
        if d:
            on.add(("mon", "tue", "wed", "thu", "fri", "sat", "sun").index(d.group(1)[:3]))
    return bool(on) and all(own != {d} for d in on)


def _hits(f: str, text: str, guard: bool = False) -> list[str]:
    if f == "audience":
        return _audience_hits(text)
    out = []
    for e, r in _RX[f]:
        for m in r.finditer(text):
            if guard and _NOT_BEFORE.match(text, m.end()):
                continue                  # "oyster bar", "coffee liqueur", "beer-battered fish": a description
            if f == "channel" and _CH_NOT.search(text[max(0, m.start() - 40):m.start()]):
                continue                  # "excluded from delivery orders", "prices may be higher on delivery"
            out.append(e["id"])
            break
    return out


# ---------------------------------------------------------------- the Dish taxonomy (object type Dish)
# Every item entry is a Dish node: id, synonyms (pattern), `broader` = its is-a parents (polyhierarchy: a fish taco is
# a taco and a fish dish), branded items with their brand. The roots are food, drinks and dessert. Queries traverse the
# links (atlas/dishes.py stores Offer item -> Dish; rank.dish_fit reads them): an ask for a dish matches an offer linked
# to that dish or to anything narrower. `loose` parents (a burger is loosely a sandwich) are recorded but never
# traversed; `ask_parent` (a cheeseburger ask also takes plain burger offers: cheese is an option) goes up one step
# (parent_reach: the parent itself and its chain items, never its other kinds).
ROOTS = ("food", "drinks", "dessert")
DISH = {e["id"]: e for e in _DATA["facets"]["item"]}
_KIDS: dict[str, list[str]] = {}
for _e in _DATA["facets"]["item"]:
    for _p in _e.get("broader", []):
        _KIDS.setdefault(_p, []).append(_e["id"])
ONTO_HASH = hashlib.sha1(json.dumps([_DATA["facets"]["item"], _DATA.get("curated_links", {}),
                                     _DATA["item_not_before"]], sort_keys=True).encode()).hexdigest()[:10]


def parents(d: str) -> list[str]:
    return list(DISH.get(d, {}).get("broader", []))


@lru_cache(maxsize=None)
def ancestors(d: str) -> frozenset:
    """Every dish `d` is (its parents, theirs ...), not `d` itself."""
    out: set = set()
    todo = parents(d)
    while todo:
        p = todo.pop()
        if p not in out and p != d:
            out.add(p)
            todo += parents(p)
    return frozenset(out)


# dishes that say a diet by themselves (a veggie burger, a halal platter): left out of the request log (intent.summary)
DIET_DISHES = frozenset(d for d, e in DISH.items() if any(DISH[a].get("diet") for a in {d, *ancestors(d)} if a in DISH)
                        or any(re.search(rf"\b{re.escape(w)}\b", d) for x in DIETS.values() for w in x.get("words") or ()))


@lru_cache(maxsize=None)
def descendants(d: str) -> frozenset:
    """Every dish narrower than `d` (its children, theirs ...), not `d` itself."""
    out: set = set()
    todo = list(_KIDS.get(d, []))
    while todo:
        c = todo.pop()
        if c not in out and c != d:
            out.add(c)
            todo += _KIDS.get(c, [])
    return frozenset(out)


@lru_cache(maxsize=None)
def depth(d: str) -> int:
    """Steps from `d` up to a root on its longest path (a root is 0)."""
    ps = [p for p in parents(d) if p in DISH]
    return 1 + max(depth(p) for p in ps) if ps else 0


@lru_cache(maxsize=None)
def distance(ask: str, d: str) -> int | None:
    """Steps DOWN from the asked dish to `d` (0: the same dish; 1: a child ...), None when `d` is not `ask` or narrower."""
    if d == ask:
        return 0
    best = None
    for p in parents(d):
        k = distance(ask, p)
        if k is not None and (best is None or k + 1 < best):
            best = k + 1
    return best


def label(d: str) -> str:
    return DISH.get(d, {}).get("label") or d


def path(d: str) -> list[str]:
    """The dish's first is-a chain from its root: ['food', 'burger', 'quarter pounder']."""
    out = [d]
    while parents(out[0]) and len(out) < 12:
        out.insert(0, parents(out[0])[0])
    return out


def closure_up(ids) -> set:
    """The dishes and everything they are (what an offer linked to them answers)."""
    out = set()
    for i in ids or ():
        if i in DISH:
            out.add(i)
            out |= ancestors(i)
    return out


# `contains` links (a bundle -> the dishes it holds: Wendy's Biggie Bag holds a burger or a chicken sandwich, nuggets,
# fries and a drink): a part-of link type beside is-a. An ask for a dish is answered by a bundle that holds it, ranked
# after the dish itself and labelled ("Biggie Bag (includes a burger)", rank.dish_fit); never by closure_up (a Biggie
# Bag is not a burger: its item facet stays what it is).
CONTAINS = {i: list(e.get("contains", [])) for i, e in DISH.items() if e.get("contains")}


@lru_cache(maxsize=None)
def parent_reach(ask: str) -> frozenset:
    """What an ask_parent dish (cheeseburger) takes besides itself: its parent (a plain burger: cheese is an option)
    and the chain items directly under that parent (a Dave's Single, a Whopper: burgers one orders with cheese).
    Never the parent's other kinds (2026-12-04, strict item relevance): a slider, a veggie burger or a patty melt
    is a different dish, and "cheeseburger" was answered with pulled pork sliders inside a happy-hour list."""
    if not DISH.get(ask, {}).get("ask_parent"):
        return frozenset()
    ps = parents(ask)
    # (`as_parent`: a way of making the parent, not another dish: a smash burger is a burger one orders with cheese)
    return frozenset(ps) | frozenset(c for p in ps for c in _KIDS.get(p, [])
                                     if (DISH[c].get("brand") or DISH[c].get("as_parent")) and c != ask)


@lru_cache(maxsize=None)
def reach(ask: str) -> frozenset:
    """The dishes an ask for `ask` is answered by through is-a links: itself and everything narrower; an ask_parent
    dish (cheeseburger) also its parent and the chain items under it (parent_reach)."""
    also = [x for t in DISH.get(ask, {}).get("ask_also", []) for x in (t, *descendants(t))]
    return frozenset((ask, *descendants(ask), *also)) | parent_reach(ask)


@lru_cache(maxsize=None)
def bundles_for(ask: str) -> frozenset:
    """The bundles (and anything narrower) that contain a dish answering `ask` (contains links)."""
    r = reach(ask)
    out = {b for b, cs in CONTAINS.items() if any(c in r for c in cs)}
    return frozenset(x for b in out for x in (b, *descendants(b)))


_DISH_RX = [(e, re.compile(rf"\b(?:{_pattern(e)})\b", re.I)) for e in _DATA["facets"]["item"]]
_WEEKDAY_AFTER = re.compile(r"\s*(?:mon|tues?|wednes|thurs?|fri|satur|sun)(?:day)?s?\b", re.I)
_EVENT = re.compile(r"\b(?:trivia|bingo|karaoke|quiz|comedy|open mic|live music|dj\b|music|game night|drag|"
                    r"poker|pub quiz|movie|dance)\b", re.I)
_TERMS = re.compile(r"\$|\d\s?%|\bspecials?\b|\bdeals?\b|\bhalf\b|\boff\b|\bfree\b|\bbogo\b|\bprices?\b|\bfor \d|\d+ for\b", re.I)
ANY_BRAND = "*"          # dish_spans: needs_brand items are read whatever the brand (a link already placed the deal)


def _spans(low: str, brand: str | None, skip: str | None, guard: bool, no_inner: bool = False) -> list[tuple[int, int, list[str]]]:
    """The rule matcher over folded lower-case words: [(start, end, [dish ids])] in order, non-overlapping. Where
    matches overlap the longest wins, then the narrower node; the ids are the winner first, then any other node
    matching exactly the same words ("double double": In-N-Out's burger and Tim Hortons' coffee)."""
    holes = []
    if skip and len(skip) >= 4:
        holes = [(m.start(), m.end()) for m in re.finditer(re.escape(fold(skip).lower()), low)]
    cands = []
    for e, r in _DISH_RX:
        own = brand is not None and (brand == ANY_BRAND or brand in e.get("brands", ()))
        if no_inner and e.get("inner"):
            continue
        if (e.get("needs_brand") and not own) or (e.get("not_with") and re.search(e["not_with"], low)):
            continue
        for m in r.finditer(low):
            a, b = m.span()
            if a == b or (guard and _NOT_BEFORE.match(low, b)):
                continue
            if holes and not (own and brand != ANY_BRAND) and any(a < y and x < b for x, y in holes):
                continue
            if _WEEKDAY_AFTER.match(low, b) and _EVENT.search(low) and not _TERMS.search(low):
                continue
            # (an inner: "all" node wins the words it shares with a dish inside them: _inner links that one too)
            cands.append((a, b, depth(e["id"]) + (0.5 if own and brand != ANY_BRAND else 0)
                          + (0.25 if e.get("inner") == "all" else 0), e["id"]))
    cands.sort(key=lambda c: (-(c[1] - c[0]), -c[2], c[0]))
    out: list = []
    for a, b, _d, i in cands:
        same = next((o for o in out if o[0] == a and o[1] == b), None)
        if same is not None:
            if i not in same[2]:
                same[2].append(i)
            continue
        if any(a < y and x < b for x, y, _ in out):
            continue
        out.append((a, b, [i]))
    return sorted(out)


def dishes_in(text: str, brand: str | None = None, skip: str | None = None, guard: bool = True) -> list[tuple[str, str]]:
    """The dishes a piece of a deal's words names, as [(dish id, the words)], in order. Rule-based and deterministic:
      - every node's synonyms are matched; where matches overlap the longest wins, then the narrower node ("chicken
        sandwich" is one chicken sandwich, not chicken plus sandwich; "chicken-fried steak" is steak, no chicken);
      - a word that only describes a place or flavour is skipped ("oyster bar", "coffee liqueur": item_not_before);
      - a dish named for a weeknight in an event's name with no terms is no dish ("Taco Tuesday trivia night");
      - needs_brand items only with their brand (`brand`: the deal's or its venue's brand_key);
      - `skip`: the venue's name, never read ("Burger Lounge: $5 drafts"), except a branded item of that brand;
      - guard=False (an ask): a word before "bar" or "shop" still names the dish ("coffee shop near me")."""
    low = fold(text).lower()
    if not low.strip():
        return []
    seen: set = set()
    out = []
    for a, b, ids in _spans(low, brand, skip, guard):
        if ids[0] not in seen:
            seen.add(ids[0])
            out.append((ids[0], low[a:b]))
        for d2, w2 in _inner(low[a:b], ids[0], brand, guard):
            if d2 not in seen:
                seen.add(d2)
                out.append((d2, w2))
    return out


def _inner(words: str, dish: str, brand: str | None, guard: bool) -> list[tuple[str, str]]:
    """The dishes named inside an `inner` dish's words, linked too: "crab cake sliders" is a crab cake offer as well
    (inner: true reads the words before the last one, so the bare "sliders" is not read again as a burger);
    "pitcher of margaritas" is a margarita offer, "domestic pitchers" a beer one (inner: "all" reads all of them)."""
    how = DISH[dish].get("inner")
    if not how:
        return []
    if how != "all":
        words = re.sub(r"\s*\S+$", "", words)
    return [(ids2[0], words[a2:b2]) for a2, b2, ids2 in _spans(words, brand, None, guard, no_inner=True)]


@lru_cache(maxsize=100000)
def dish_spans(text: str, guard: bool = True) -> tuple:
    """Where a text names dishes, by the same rules as dishes_in (any brand, no venue skipped): ((start, end,
    frozenset(dish ids)), ...) in the coordinates of `text` itself. The read path's positional checks (is the asked
    dish the head of the title, which entry's price is for it: rank.head_hit, _price_for_ask) read these through
    intent.pattern_for, so they see exactly what the links saw."""
    text = str(text or "")
    if text.isascii():
        low, idx = text.lower(), None
    else:
        parts, idx = [], []
        for k, c in enumerate(text):
            f = fold(c).lower()
            parts.append(f)
            idx += [k] * len(f)
        low = "".join(parts)
    if not low.strip():
        return ()
    out = []
    for a, b, ids in _spans(low, ANY_BRAND, None, guard):
        # (2026-12-04) an `inner` span names the dishes inside it too, as the links do: the read path finds the
        # margarita in "pitcher of margaritas" where it found none (the pitcher span had taken the words)
        ids = [*ids, *(d for d, _w in _inner(low[a:b], ids[0], ANY_BRAND, guard))]
        if idx is not None:
            a, b = idx[a], idx[b - 1] + 1
        out.append((a, b, frozenset(ids)))
    return tuple(out)


def dish_problems() -> list[str]:
    """The taxonomy's integrity (tests/atlas/test_dishes.py): every parent exists, no cycles, only the roots have no
    parent, every node has a pattern, a branded node has a known brand list, a contains link names a dish, and a
    node's own id reads as itself (or, for an id that is not words, at least as nothing else)."""
    out = []
    for i, e in DISH.items():
        for p in e.get("broader", []) + e.get("loose", []):
            if p not in DISH:
                out.append(f"{i}: unknown parent {p}")
        for c in e.get("contains", []):
            if c not in DISH or c == i or c in ancestors(i):
                out.append(f"{i}: bad contains link {c}")
        if not e.get("broader") and i not in ROOTS:
            out.append(f"{i}: no parent")
        if i in ancestors(i) or i in descendants(i):
            out.append(f"{i}: cycle")
        if not (e.get("pattern") or e.get("words")):
            out.append(f"{i}: no pattern")
        got = [d for d, _ in dishes_in(i, brand=e.get("brand"))]
        if got and got[0] != i and i not in ROOTS and DISH.get(got[0], {}).get("brand") is None:
            out.append(f"{i}: its own name reads as {got[0]}")
    return out


# the taxonomy's structural nodes (food, drinks, dessert, alcohol, breakfast item) are not item tags
_TAG_SKIP = {i for i, e in DISH.items() if i in ROOTS or (e.get("ask") is False and not e.get("brand"))}


def tag(text: str, summary: str = "", *, deal_type: str | None = None, basis=(), channel: str | None = None,
        gates=(), venue_cuisine: str | None = None, food: bool = True, items=None, brand: str | None = None) -> dict[str, list[str]]:
    """Facet ids for one deal. `text` is what the offer is (title and item names, the venue's name taken out first);
    `summary` adds the terms (who, how, which kind of deal). items: item ids known otherwise (a menu line's family).
    Cuisine: the deal's words, the dishes it names (tacos are Mexican), else for food the map's cuisine of the venue;
    diets the same way. Deal type: its words, the deal_type column, ingest's basis. Channel: its words (not in a
    negative clause), the channel column, the gates."""
    low, full = fold(text).lower(), f"{fold(text)} {fold(summary)}".lower()
    it = list(dict.fromkeys([d for d, _ in dishes_in(low, brand=brand)] + valid("item", items)))
    for i in list(it):           # the dishes and what they are (a quarter pounder is a burger), roots left out
        it += [b for b in sorted(ancestors(i)) if b not in it]
    it = [i for i in it if i not in _TAG_SKIP]
    cui = _hits("cuisine", low) + [c for c in (entry("item", i).get("cuisine") for i in it) if c]
    diet = _hits("diet", full)
    vc, vd = venue_cuisines(venue_cuisine)
    if food:
        cui, diet = cui or vc, diet + vd
    kinds = {deal_type or "", *(str(b) for b in basis or ())}
    dts = _hits("deal_type", full) + [e["id"] for e, _ in _RX["deal_type"] if kinds & set(e.get("tags") or ())]
    ch = _hits("channel", full) + [c for c in (_CH_COLUMN.get(str(channel or "")),
                                               *(_CH_GATES.get(str(g)) for g in gates or ())) if c]
    return {"item": it, "cuisine": list(dict.fromkeys(cui))[:4], "diet": list(dict.fromkeys(diet)),
            "deal_type": list(dict.fromkeys(dts)), "audience": _hits("audience", full), "channel": list(dict.fromkeys(ch))}


def restricted(audience: str) -> bool:
    """Is this audience a restriction (students only), not a group anyone may bring along (kids eat free)?"""
    return entry("audience", audience).get("restricted", True)


def page_words() -> dict[str, list[str]]:
    """{"top" | "mid" | "low": [regex]}: the words that make a link on a venue's site worth reading for deals."""
    return {k: v for k, v in _DATA["page_words"].items() if not k.startswith("_")}


@lru_cache(maxsize=None)
def style_rx(name: str):
    return re.compile(rf"\b(?:{dict(facet('style')).get(name, '(?!)')})\b", re.I)


NEGATOR = re.compile(rf"\b(?:{_alt(_DATA['negators'])})\b", re.I)
FUZZY_WORDS = frozenset(w.lower() for w in _DATA["fuzzy_words"])


def _edits(a: str, b: str, cap: int) -> int:
    """Damerau-Levenshtein distance (adjacent swaps count once), stopping early above `cap`."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > cap:
            return cap + 1
        prev2, prev = prev, cur
    return prev[-1]


def correct(word: str, vocab) -> str | None:
    """The vocabulary word `word` is a slip of: same first letter, one edit away (two from 8 letters on), and the
    only such word. Words under 5 letters are never corrected (too many real words are one edit from "taco")."""
    w = word.lower()
    if len(w) < 5 or not w.isalpha() or w in vocab:
        return None
    cap = 2 if len(w) >= 8 else 1
    hits = {v for v in vocab if v[:1] == w[:1] and len(v) >= 4 and _edits(w, v, cap) <= cap}
    hits = {v[:-1] if v.endswith("s") and v[:-1] in hits else v for v in hits}    # "tacso": taco and tacos are one word
    if len(hits) != 1:
        return None
    return next(iter(hits))


def moments() -> list[tuple[re.Pattern, tuple[int, int]]]:
    out = []
    for words, hm in _DATA["moments"]:
        h, m = (int(x) for x in hm.split(":"))
        out.append((re.compile(rf"\b{_phrase_rx(words)}\b", re.I), (h, m)))
    return out


# ---------------------------------------------------------------- calendar

_DOW = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _rule_date(rule: str, year: int, by_name: dict) -> date | None:
    kind, *a = rule.split()
    if kind == "date":
        mo, d = (int(x) for x in a[0].split("-"))
        return date(year, mo, d)
    if kind == "nth":
        mo, dow, n = int(a[0]), _DOW[a[1]], int(a[2])
        if n > 0:
            first = date(year, mo, 1)
            return first + timedelta(days=(dow - first.weekday()) % 7 + 7 * (n - 1))
        nxt = date(year + (mo == 12), mo % 12 + 1, 1)
        last = nxt - timedelta(days=1)
        return last - timedelta(days=(last.weekday() - dow) % 7)
    if kind == "before":
        e = by_name.get(" ".join(a))
        d = _rule_date(e["rule"], year, by_name) if e else None
        return d - timedelta(days=1) if d else None
    return None


@lru_cache(maxsize=16)
def holidays(year: int) -> dict:
    """{date: name} for the year: each holiday on its date and, when `observed`, on its observed weekday."""
    by_name = {e["name"]: e for e in _DATA["calendar"]}
    out: dict = {}
    for e in _DATA["calendar"]:
        d = _rule_date(e["rule"], year, by_name)
        if d is None:
            continue
        out.setdefault(d, e["name"])
        if e.get("observed") and d.weekday() in (5, 6):
            out.setdefault(d + timedelta(days=-1 if d.weekday() == 5 else 1), f"{e['name']} (observed)")
    return out


_QUIET = {e["name"] for e in _DATA["calendar"] if e.get("hedge") is False}


def holiday_on(day: date) -> str | None:
    """The holiday on `day` that venues keep differently (calendar entries without "hedge": false), else None.
    The quiet ones (Veterans Day, Columbus Day ...) are still dates in words (named_day)."""
    n = holidays(day.year).get(day)
    return None if n is None or n.split(" (observed)")[0] in _QUIET else n


def off_topic() -> tuple[re.Pattern, re.Pattern]:
    """(what we hold no deals for, words that say food or drink): ontology.json `off_topic`."""
    d = _DATA["off_topic"]
    return (re.compile(rf"\b(?:{'|'.join(d['subjects'])})\b", re.I), re.compile(rf"\b(?:{d['food']})\b", re.I))


# ---------------------------------------------------------------- drink-discount laws (ontology.json drink_discount_law)
DRINK_LAW = {k: v for k, v in _DATA.get("drink_discount_law", {}).items() if not k.startswith("_")}


@lru_cache(maxsize=1)
def _state_rings() -> dict:
    """{state: [(bbox, ring), ...]}. (Review of #36) each ring keeps its box: a point outside a ring's box is outside
    that ring, so the even-odd count skips it (Alaska's 1:500k outline has hundreds of island rings)."""
    p = Path(__file__).resolve().parents[2] / "data" / "seed" / "state_bounds.json"
    try:
        states = json.loads(p.read_text())["states"]
    except (OSError, ValueError, KeyError):
        return {}
    return {st: [((min(x for x, _ in r), min(y for _, y in r), max(x for x, _ in r), max(y for _, y in r)), r)
                 for r in rings] for st, rings in states.items()}


def _inside(lat: float, lon: float, rings: list) -> bool:
    """Even-odd rule over every ring (outer rings, holes and islands alike); rings are (bbox, ring) pairs."""
    inside = False
    for (x0, y0, x1, y1), ring in rings:
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            continue
        j = len(ring) - 1
        for i in range(len(ring)):
            (xi, yi), (xj, yj) = ring[i], ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
    return inside


def drink_law(lat: float, lon: float, deal_types) -> dict | None:
    """{state, say, source, read} for an ask for a kind of drink deal (2-for-1, half price) that the state's law
    restricts, else None (2026-11-19, seed-7 truth: Anchorage's 2-for-1 asks were empty with no reason given). The
    sentence says what the law restricts, never that no deal exists (review of #36)."""
    want = set(deal_types or ())
    for st, e in DRINK_LAW.items():
        if want & set(e.get("bans") or ()):
            rings = _state_rings().get(st)
            if rings and _inside(lat, lon, rings):
                return {"state": st, "say": e["say"], "source": e.get("source"), "read": e.get("read")}
    return None


@lru_cache(maxsize=20000)
def law_state_at(lat: float, lon: float) -> str | None:
    """The drink_discount_law state a point lies in (only the listed states have outlines), else None."""
    for st, rings in _state_rings().items():
        if st in DRINK_LAW and _inside(lat, lon, rings):
            return st
    return None


def happy_hour_law(state: str | None, kind: str = "happy_hour") -> dict | None:
    """(2026-11-20, chain happy hours) {state, rule: 'banned' | 'caveat', say, source, read} for a chain's drink
    happy-hour prices (kind 'happy_hour') or a drink price cut on some weekdays (kind 'day_specials') at a branch in
    `state` (ontology.json drink_discount_law `happy_hour` / `day_specials`), else None."""
    e = DRINK_LAW.get(str(state or "").upper())
    if not e or e.get(kind) not in ("banned", "caveat", "hours"):
        return None
    # (review of PR #52) 'hours': allowed only inside `hh_hours` [earliest start, latest end] (Ohio: not after 9pm)
    return {"state": str(state).upper(), "rule": e[kind], "kind": kind,
            "say": (e.get("hh_say") if kind == "happy_hour" else e.get("say")) or "",
            "source": e.get("hh_source") or e.get("source"), "read": e.get("read"),
            **({"hours": list(e.get("hh_hours") or [None, None])} if e[kind] == "hours" else {})}


_NAMED = [(re.compile(rf"\b(?:{_alt(e['words'])})\b", re.I), e["name"]) for e in _DATA["calendar"]]
NAMED_DAYS = re.compile(rf"\b(?:{_alt([w for e in _DATA['calendar'] for w in e['words']])})\b", re.I)


def named_day(text: str, today: date) -> tuple[date, str] | None:
    """A holiday named in the words ("christmas eve 7pm", "thanksgiving") -> its next date on or after `today`."""
    low = fold(text).lower()
    hits = [(len(m.group(0)), name) for rx, name in _NAMED for m in [rx.search(low)] if m]
    if not hits:
        return None
    name = max(hits)[1]                  # the longest name said: "new year's eve" is not "new year's"
    for y in (today.year, today.year + 1):
        d = next((d for d, n in holidays(y).items() if n == name), None)
        if d and d >= today:
            return d, name
    return None
