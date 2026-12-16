"""Brand resolution: is a restaurant name one of the chains we track, or a local place?

Used by the Atlas map layer (atlas/venues.py, atlas/layers.py) to give a venue its chain key.

Rules, in order (accents folded first: "Chipotlé" = "Chipotle"):
1. The whole name is a known chain or an alias of one ("McD's", "Chick fil A", "Taco Bell") -> that chain.
2. The name STARTS with a chain name and the rest only describes a store format, a place, or the chain itself
   ("Taco Bell Cantina", "McDonald's Times Square", "Subway 42nd St", "Olive Garden Italian Restaurant",
   "Starbucks Reserve") -> that chain. Co-branded stores ("KFC / Taco Bell") -> every chain named, in order.
   Anything else after the brand ("... Palace", "... Teriyaki") is a different business.
3. The leading words are a misspelling of a whole chain name: edit distance 1 (2 for 10+ letters) for chains of 6+
   letters, same first letter, plural/possessive spellings ("chipolte", "Dominoes", "Popeye's"). Never when the
   extra letters extend the chain's last word into another word ("Taco Bella").
A chain name in the middle of a name ("Roberta's Domino Park") never makes it a chain.
"""
import json
import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from .store import ALIASES, brand_key, canon_brand

KNOWN_CHAINS = Path(__file__).resolve().parent.parent / "data" / "seed" / "known_chains.json"

# words that may follow a chain name without making it another business: store formats and place descriptors
FORMAT_WORDS = {"cantina", "express", "pickup", "pick", "up", "drive", "thru", "through", "in", "to", "go", "store",
                "location", "app", "delivery", "kiosk", "unit", "no", "number", "#", "inside", "airport", "terminal",
                "station", "mall", "plaza", "center", "centre", "square", "sq", "st", "street", "ave", "avenue", "av",
                "blvd", "boulevard", "rd", "road", "dr", "way", "pkwy", "hwy", "highway", "ln", "lane", "pl", "place",
                "at", "on", "of", "near", "by", "the", "north", "south", "east", "west", "n", "s", "e", "w", "ne",
                "nw", "se", "sw", "downtown", "uptown", "midtown", "upper", "lower", "side", "village", "park",
                "heights", "hill", "university", "campus", "/", "-", "|"}
# what a chain sells, often appended to its name ("Domino's Pizza", "Popeyes Chicken", "Five Guys Burgers and Fries")
PRODUCT_WORDS = {"pizza", "pizzas", "pizzeria", "chicken", "fried", "subs", "sub", "sandwich", "sandwiches", "burger",
                 "burgers", "hamburgers", "fries", "coffee", "donut", "donuts", "doughnuts", "taco", "tacos", "bagels",
                 "wings", "bbq", "ice", "cream", "frozen", "custard", "biscuits", "and", "fingers", "tenders", "nuggets",
                 "strips", "shakes", "fish", "seafood", "steaks", "pancakes", "waffles", "smoothies", "roast", "beef",
                 "food", "foods", "brewery", "brewing", "brewhouse", "barbecue", "pit", "bakery", "creamery"}
# words a chain's full name may carry between its own words ("Granite City Food & Brewery" for granite city brewery)
INFIX_WORDS = PRODUCT_WORDS | {"and", "the", "n", "grill", "bar", "restaurant", "eatery", "cafe", "co", "company", "kitchen"}
# generic words a chain's own longer name is made of ("Applebee's Neighborhood Grill & Bar", "Chili's Grill & Bar"):
# after a strong brand lead (see _strong) a tail of only these words is the same chain. "Wendy Kitchen" (a first
# name, not a possessive) and "Whataburger Palace" (an unknown word) stay local.
DESCRIPTOR_WORDS = {"neighborhood", "neighbourhood", "grill", "bar", "kitchen", "eatery", "cafe", "restaurant",
                    "family", "original", "famous", "classic", "express", "and", "the", "house",
                    # a chain's legal or full name ("Wendy's Old Fashioned Hamburgers", "Homestyle Chicken")
                    "old", "fashioned", "homestyle", "style", "authentic"}
STREET_WORDS = {"st", "street", "ave", "avenue", "av", "blvd", "boulevard", "rd", "road", "dr", "drive", "way", "pkwy",
                "parkway", "hwy", "highway", "ln", "lane", "pl", "place", "sq", "square", "plaza", "mall", "center",
                "centre", "station", "airport", "terminal"}
# words that may follow a brand inside a loyalty/program token ("chipotle_rewards", "mymcdonalds_rewards")
PROGRAM_WORDS = {"rewards", "reward", "perks", "club", "members", "member", "loyalty", "program", "account", "app",
                 "one", "mvp", "plus", "insider", "fan", "fans"}


@lru_cache(maxsize=1)
def known_brands() -> tuple:
    """Chain keys we track (store.ALIASES and data/seed/known_chains.json), longest first."""
    ks = set(ALIASES.values())
    try:
        ks |= {canon_brand(k) for k in json.loads(KNOWN_CHAINS.read_text())["brand_keys"] if k}
    except Exception:
        pass
    return tuple(sorted((k for k in ks if len(k) >= 2), key=lambda k: (-len(k), k)))  # same order every run


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s or "")


@lru_cache(maxsize=1)
def _squashed() -> dict:
    """squashed spelling -> brand key, for 'Mc Donalds' / 'chickfila' style inputs."""
    out = {}
    for a, b in ALIASES.items():
        out.setdefault(_squash(a), b)
    for b in known_brands():
        if len(_squash(b)) >= 4:
            out.setdefault(_squash(b), b)
    return out


def _exact(k: str) -> str | None:
    kb = set(known_brands())
    if k in kb:
        return k
    if ALIASES.get(k):
        return ALIASES[k]
    sq = _squash(k)
    return _squashed().get(sq) if len(sq) >= 4 else None


@lru_cache(maxsize=65536)
def norm_name(name: str | None) -> str:
    """Venue-name normal form for matching: lower case, '&' / '+' -> 'and', punctuation and possessives dropped."""
    s = (name or "").lower().replace("’", "'").replace("&", " and ").replace("+", " and ")
    s = re.sub(r"'s\b", "", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return " ".join(s.split())


# trailing generic words that don't distinguish a venue ("Sound + Fury Brewery & Kitchen" ~ "Sound and Fury")
GENERIC_TAIL = {"brewery", "brewing", "co", "company", "kitchen", "and", "bar", "grill", "pub", "tavern", "taproom",
                "restaurant", "eatery", "cafe", "lounge", "cantina", "bistro", "pizzeria", "tap", "room", "house",
                "the", "nyc", "sf", "la", "chicago"}


@lru_cache(maxsize=65536)
def core_name(name: str | None) -> str:
    """norm_name without a parenthesised label ("Jane Doe Lounge (12 W 44th St)"), a leading 'the' or generic tails."""
    toks = norm_name(re.sub(r"\s*\([^)]*\)", " ", name or "")).split()
    if toks and toks[0] == "the":
        toks = toks[1:]
    while len(toks) > 1 and toks[-1] in GENERIC_TAIL:
        toks.pop()
    return " ".join(toks)


def _ratio(a: str, b: str) -> float:
    """SequenceMatcher ratio, short-circuited by its cheap upper bounds (venue scans compare against hundreds of names;
    callers only act on scores >= 0.8)."""
    la, lb = len(a), len(b)
    if not la or not lb or 2 * min(la, lb) / (la + lb) < 0.75:  # length bound, before building the matcher
        return 0.0
    sm = SequenceMatcher(None, a, b)
    ub = sm.real_quick_ratio()
    if ub < 0.75:
        return ub
    ub = sm.quick_ratio()
    return ub if ub < 0.75 else sm.ratio()


def name_match(a: str | None, b: str | None, strict: bool = False) -> float:
    """0..1 similarity of two venue names after normalisation ('&'/'+'/'and', punctuation, generic tails such as
    'Brewery & Kitchen' or 'Bar & Grill' ignored)."""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if strict:  # brand decisions: "Popeyes Bistro" is not the "Popeyes" next door
        return _ratio(na, nb)
    ca, cb = core_name(a), core_name(b)
    if ca and ca == cb:
        return 1.0
    return max(_ratio(na, nb), _ratio(ca, cb))


def fold(s: str | None) -> str:
    """Accents folded ('Chipotlé' -> 'Chipotle', 'Café' -> 'Cafe') and curly apostrophes made straight."""
    s = unicodedata.normalize("NFKD", (s or "").replace("’", "'").replace("‘", "'"))
    return "".join(c for c in s if not unicodedata.combining(c))


def _osa(a: str, b: str, cap: int = 3) -> int:
    """Optimal-string-alignment edit distance (insert, delete, substitute, swap two neighbours), capped at `cap`."""
    if abs(len(a) - len(b)) >= cap:
        return cap
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) >= cap:
            return cap
        prev2, prev = prev, cur
    return min(prev[-1], cap)


PLURAL_TAILS = ("s", "es")  # "Dominoes" for Domino's, "Popeye" (possessive dropped) for Popeyes, "Wendys"


@lru_cache(maxsize=1)
def _canonical() -> dict:
    """squashed canonical brand key -> brand key, for fuzzy matching (the whole brand phrase, never a part of it)."""
    return {_squash(b): b for b in known_brands() if len(_squash(b)) >= 4}


def _variant(sq: str) -> str | None:
    """Plural / possessive spellings of a brand: 'dominoes' -> dominos, 'popeye' -> popeyes, 'subways' -> subway."""
    sqd = _squashed()
    cands = [sq + "s", sq[:-1] if sq.endswith("s") else None, sq[:-2] + "s" if sq.endswith("es") else None,
             sq[:-2] if sq.endswith("es") else None]
    for c in cands:
        if c and len(c) >= 5 and c in sqd:
            return sqd[c]
    return None


def _fuzzy(phrase: str) -> str | None:
    """A misspelt brand phrase ('chipolte', 'dominoes', "popeye's", 'mcdonals'): edit distance 1 for brands of 6+
    letters (2 for 10+), same first letter, compared on the WHOLE phrase. Never when the difference is extra or
    missing letters at the end of the last word other than a plural 's'/'es' ('Taco Bella' is not 'Taco Bell')."""
    sq = _squash(phrase)
    if len(sq) < 5:
        return None
    b = _variant(sq)
    if b:
        return b
    if len(sq) < 6:
        return None
    best = []
    n_words = len(phrase.split())
    for bs, b in _canonical().items():
        if len(bs) < 6 or bs[0] != sq[0] or abs(len(bs) - len(sq)) > 2 or len(b.split()) != n_words:
            continue  # the whole brand phrase, word for word ("Greenhill" is not "Green Mill")
        # the edit budget counts only the brand's own letters, not what it sells: "Marco's Pizza" gets no typo
        # allowance from "pizza", so "Mario's Pizza" stays local
        core = len("".join(w for w in b.split() if w not in PRODUCT_WORDS and w not in ("and", "the", "of", "n")))
        allowed = 2 if core >= 10 else 1 if core >= 6 else 0
        if not allowed:
            continue
        if len(bs) < 8 and len(sq) != len(bs) and not _dropped_letter(sq, bs):
            continue  # short names: a swapped or wrong letter, or one letter left out inside the name ("Popeys");
            #           never an added letter ("Pantera" is not a typo of Panera)
        d = _osa(sq, bs, allowed + 1)
        if d > allowed:
            continue
        if _different_word(sq, bs):
            continue
        best.append((d, b))
    best.sort()
    if best and (len(best) == 1 or best[0][0] < best[1][0]):  # an ambiguous typo resolves to nothing
        return best[0][1]
    return None


def _dropped_letter(sq: str, bs: str) -> bool:
    """`sq` is `bs` with one inner letter left out ("popeys" for popeyes): same first and last letter, 6+ letters
    left. A missing first or last letter, or a short word, is too likely another word."""
    if len(sq) != len(bs) - 1 or len(sq) < 6 or sq[0] != bs[0] or sq[-1] != bs[-1]:
        return False
    return any(bs[:i] + bs[i + 1:] == sq for i in range(1, len(bs) - 1))


def _different_word(sq: str, bs: str) -> bool:
    """'tacobella' vs 'tacobell': letters added to (or cut from) the end of the brand's last word make another word
    or a fragment, not a typo. Plural 's'/'es' tails are the only end changes allowed."""
    if sq.startswith(bs):
        extra = sq[len(bs):]
        return extra not in PLURAL_TAILS and extra != bs[-1]  # a doubled last letter ("Pizza Hutt") is a typo
    if bs.startswith(sq):
        return bs[len(sq):] not in PLURAL_TAILS
    return False


# what may follow a brand name as a descriptor of the same chain (whole phrases, matched after brand_key, which drops
# "restaurant"): "Popeye's Louisiana Kitchen", "Olive Garden Italian Restaurant", "Qdoba Mexican Grill",
# "Starbucks Reserve". Single generic words ("kitchen", "cafe", "grill") are NOT here: "Wendy Kitchen" is a person.
DESCRIPTOR_PHRASES = {
    "louisiana kitchen", "louisiana chicken", "italian", "italian kitchen", "italian grill", "mexican grill",
    "mexican kitchen", "mexican eats", "fresh mex", "southwest grill", "reserve", "reserve roastery", "roastery",
    "grill and bar", "bar and grill", "family", "chicken and biscuits", "famous chicken", "hamburgers",
    "coffee and tea", "coffee company", "pizza and wings", "chicken and seafood", "subs and salads", "american grill",
}


SEPARATORS = ("/", "-", "|", "+")  # between co-branded chain names ("KFC / Taco Bell", "Potbelly + Wingstop")


def _tokens(k: str) -> list[str]:
    for sep in ("/", "+", "|"):
        k = k.replace(sep, f" {sep} ")
    return k.split()


def _lead(k: str, fuzzy: bool = False) -> tuple[str | None, list[str], bool]:
    """The chain whose name forms the leading words of `k` (longest match), the words after it, and whether the
    lead was read fuzzily (typo / plural / possessive)."""
    toks = _tokens(k)
    for n in range(len(toks), 0, -1):
        if toks[n - 1] in SEPARATORS:
            continue
        b = _exact(" ".join(toks[:n]))
        if b:
            return b, toks[n:], False
    if fuzzy:
        for n in range(len(toks), 0, -1):
            if toks[n - 1] in SEPARATORS:
                continue
            b = _fuzzy(" ".join(toks[:n]))
            if b:
                return b, toks[n:], True
    return None, toks, False


def _strong(lead_words: str, b: str, raw: str, fuzzy: bool) -> bool:
    """Whether a lead may take a descriptor tail: it is the canonical key or a multi-word alias, a fuzzy read, or a
    single-word alias written as a possessive ("Popeye's", "Domino's") rather than a first name ("Wendy")."""
    if fuzzy or lead_words == b or len(lead_words.split()) > 1:
        return True
    return bool(re.search(rf"\b{re.escape(lead_words.split()[-1])}\s*'\s*s\b", fold(raw).lower()))


def _prefix_all(k: str, raw: str = "", tail_ok=FORMAT_WORDS, fuzzy: bool = True) -> list[str]:
    """Chains whose names start `k`, if everything after them is a format/place/descriptor word or another chain
    (co-branding: "KFC / Taco Bell" -> both, in name order). [] for a different business."""
    b, rest, fz = _lead(k, fuzzy)
    if not b:
        ib = _interleaved(k)
        return [ib] if ib else []
    if not rest:
        return [b]
    if rest[0] in ("/", "-", "|", "and", "+"):
        other = _prefix_all(" ".join(rest[1:]), raw, tail_ok, fuzzy)
        if other:
            return [b] + [o for o in other if o != b]  # co-branded store ("KFC / Taco Bell")
        if rest[0] in ("/", "|", "+") and len(rest) > 1 and not fz:
            # a chain co-branded with a brand we don't track ("Carl's Jr. / The Green Burrito"): still that chain.
            # Only an explicit co-brand separator; "Wendy and Friends" or "Taco Bell-ish" stay local
            return [b]
    if not fz and (rest[0] in ("on", "at", "near", "in", "by", "inside") or rest[-1] in STREET_WORDS):
        return [b]  # a place after the brand: "Popeyes on Clark St", "Subway at Union Station", "Chipotle Broadway Ave"
    if all(w in tail_ok or w in PRODUCT_WORDS or re.fullmatch(r"#?\d+(st|nd|rd|th)?", w) or w in _place_words() for w in rest):
        return [b]
    lead_words = " ".join(_tokens(k)[:len(_tokens(k)) - len(rest)])
    tail = " ".join(w for w in rest if w not in ("the",))
    descriptive = tail in DESCRIPTOR_PHRASES or all(w in DESCRIPTOR_WORDS or w in PRODUCT_WORDS for w in tail.split())
    if descriptive and _strong(lead_words, b, raw, fz):
        return [b]
    return []


@lru_cache(maxsize=1)
def _by_lead2() -> dict:
    """Multi-word known brands indexed by their first two words, for _interleaved."""
    out: dict = {}
    for b in known_brands():
        w = b.split()
        if len(w) >= 3 or (len(w) == 2 and len(w[0]) >= 4):
            out.setdefault(tuple(w[:2]), []).append(b)
    return out


def _interleaved(k: str) -> str | None:
    """A chain's full name with product / format words between its own words: "Granite City Food & Brewery" ->
    granite city brewery. The first two words must be the brand's, every brand word must appear in order, and every
    extra word must be a product or venue-format word ("Granite City Palace" stays local)."""
    toks = _tokens(k)
    if len(toks) < 3:
        return None
    for b in _by_lead2().get(tuple(toks[:2]), []):
        bw, i, extra_ok = b.split(), 0, True
        for t in toks:
            if i < len(bw) and t == bw[i]:
                i += 1
            elif t not in INFIX_WORDS:
                extra_ok = False
                break
        if extra_ok and i == len(bw):
            return b
    return None


@lru_cache(maxsize=1)
def _place_words() -> frozenset:
    from .geo import LANDMARKS
    return frozenset(w for k in LANDMARKS for w in re.findall(r"[a-z]+", k) if len(w) >= 3)


def _program_key(k: str) -> str:
    toks = k.split()
    while len(toks) > 1 and toks[-1] in PROGRAM_WORDS:
        toks.pop()
    if toks and toks[0].startswith("my") and len(toks[0]) > 4 and _exact(toks[0][2:]):
        toks[0] = toks[0][2:]
    return " ".join(toks)


def resolve_all(name: str | None, program: bool = False) -> list[str]:
    """Every chain a restaurant name refers to, in name order ("KFC / Taco Bell" -> ['kfc', 'taco bell']), or []
    when it is (or may be) a local business. See module docstring. program=True reads loyalty/program tokens
    ("chipotle_rewards", "mymcdonalds_rewards") instead of venue names."""
    if not name:
        return []
    raw = fold(name.replace("_", " "))
    k = brand_key(raw) or ""
    if not k:
        return []
    if program:
        k = _program_key(k)
    b = _exact(k)
    if b:
        return [b]
    # a store label after a separator: "Shake Shack - Grand Central", "Chipotle (Union Sq)", "Subway @ Penn Station"
    head = re.split(r"\s+[-–—|@:]\s+|\s*\(", raw, maxsplit=1)[0].strip()
    if head and head != raw.strip():
        hk = brand_key(head) or ""
        b = _exact(hk)
        if b:
            return [b]
        bs = _prefix_all(hk, head)
        if bs:
            return bs
    return _prefix_all(k, raw)


def resolve(name: str | None, program: bool = False) -> str | None:
    """Chain key for a restaurant name (the first one for a co-branded store), or None when it is (or may be) a
    local business."""
    r = resolve_all(name, program)
    return r[0] if r else None
