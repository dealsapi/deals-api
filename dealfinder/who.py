"""Who an ask is for: `group`, `group_size` and `family`, sent as fields or said in words (docs/DECISIONS.md "Group and family").
Pure rules over a row's own title and summary: no store, no network."""
from __future__ import annotations

import re

KEYS = ("group", "group_size", "family")
SAY = {"group": "offers made for several adults first",
       "group_size": "removes offers whose terms exclude that many; 3+ means group",
       "family": "kids' offers first, then family meals and bundles"}

_WORDS = {w: i for i, w in enumerate("two three four five six seven eight nine ten eleven twelve".split(), 2)}
_N = rf"(\d{{1,2}}|{'|'.join(_WORDS)})"
_GROUP = r"\b(?:part(?:y|ies)|groups?|tables?)(?: of)?"
_UP_TO = re.compile(rf"{_GROUP} (?:up to|over|(?:more|larger) than) {_N}\b|{_GROUP} {_N} (?:or (?:less|fewer)\b|only\b)", re.I)
_OR_MORE = re.compile(rf"{_GROUP} {_N}(?:\s?\+| or more\b)|\bminimum {_N} (?:people|guests)\b", re.I)
SIZE_MAX = 999


def _num(m) -> int:
    s = next(g for g in m.groups() if g).lower()
    return _WORDS.get(s) or int(s)


def party_range(deal: dict) -> tuple[int, int | None]:
    """(fewest, most) people the offer says it is for; (1, None) when it does not. "N or more" is a minimum in the title only: in the
    summary it is often another price of the same offer."""
    lo, hi = 1, None
    for k in ("title", "summary"):
        for clause in re.split(r"[;()]|\.\s", str(deal.get(k) or "")):
            if re.search(r"gratuity|\bfees?\b|charge|reserv", clause, re.I):
                continue                         # a term for a large party, not who may have the offer
            if m := _UP_TO.search(clause):
                hi = _num(m)
            elif m := _OR_MORE.search(clause):
                if re.search(r"\bnot\b|unavailable", clause, re.I):
                    hi = _num(m) - 1
                elif k == "title":
                    lo = _num(m)
    return lo, hi


def counted(intent: dict) -> list[str]:
    """The daily totals' keys for who an ask is for (growth.note_words): a size is a band, never the number."""
    n = intent.get("group_size")
    band = n and ("1" if n == 1 else "2" if n == 2 else "3-4" if n < 5 else "5+")
    return [k for ok, k in ((intent.get("several"), "group"), (intent.get("family"), "family"), (band, f"size|{band}")) if ok]


def seats(deal: dict, n: int) -> bool:
    lo, hi = party_range(deal)
    return lo <= n and (hi is None or n <= hi)


def read(group=None, group_size=None, family=None) -> dict:
    """What a caller sent: only the keys that say something. False is the same as not sent. A group_size that is no whole number from 1 to
    SIZE_MAX is left out, never an error; ValueError for a flag that is not true or false."""
    out: dict = {}
    for k, v in (("group", group), ("family", family)):
        v = str(v).strip().lower() if v is not None else ""
        if v in ("true", "1", "yes"):
            out[k] = True
        elif v not in ("false", "0", "no", ""):
            raise ValueError(f"{k} is true or false")
    try:
        n = 0 if isinstance(group_size, bool) else float(group_size or 0)
    except (TypeError, ValueError, OverflowError):
        n = 0
    if 1 <= n <= SIZE_MAX and n == int(n):
        out["group_size"] = int(n)
        if n > 2:
            out["group"] = True
    return out


_NO_KIDS = re.compile(r"\b(?:no|without|sour patch) (?:(?:the|my|our|any) )?(?:kids|children)\b", re.I)
_FAMILY_WORDS = re.compile(r"\bfamil(?:y|ies)\b(?![- ](?:owned|run|style))|\b(?:kids|kiddos|grandkids|children|toddlers?)\b|"
                           r"\b(?:my|our) (?:kid|child)\b", re.I)
_NOT_ADULTS = re.compile(r"\b(?:for |with |feed(?:ing)? )?(?:(?:the|my|our|a) )?(?:whole )?(?:famil(?:y|ies)|kid(?:s|dos)?|children)\b", re.I)


def read_words(low: str, group_rx, count_rx, couple: bool) -> dict:
    """{group, group_size, family} the words of an ask say. group_rx / count_rx: intent.py's words for a group ("party",
    "office lunch") and for a head count ("8 of us", "party of 6"), the family words taken out of the first."""
    out: dict = {}
    low = _NO_KIDS.sub(" ", low)
    if _FAMILY_WORDS.search(low):
        out["family"] = True
    sizes = [(_num(m), c[0]) for c in count_rx.finditer(low) if (m := re.search(rf"\b{_N}\b", c[0], re.I))]
    whole = [n for n, said in sizes if not re.search(r"\bkids\b", said)]     # "2 adults and 3 kids": 3 is not everyone
    if whole:
        out["group_size"] = max(whole)
    rest = _NOT_ADULTS.sub(" ", low)
    if not couple and (any(n > 2 for n, _ in sizes) or count_rx.search(rest) or group_rx.search(rest)):
        out["group"] = True
    return out


def apply(intent: dict, group: bool = False, group_size: int | None = None, family: bool = False) -> dict:
    """The parsed ask with the three on it, in place: `several` and `family` (what was asked), `group_size`, and `group` / `couple`,
    the older reading both rankers go by (an ask for more than one; for two)."""
    several, family = bool(group or intent.get("several")), bool(family or intent.get("family"))
    intent.update(several=several, family=family, couple=bool(intent.get("couple")) and not several and not family)
    if group_size:
        intent["group_size"] = group_size
    # ("kids eat free" names the deal itself: the ask's kind already picks those rows)
    intent["group"] = several or intent["couple"] or (family and "kids" not in (intent.get("audiences") or ()))
    return intent


_KIDS = re.compile(r"\b(?:kids?['’]?s?|children(?:['’]s)?|child['’]s)\b(?! (?:cup|under 21))[^.;$%]{0,30}(?:\bfree\b|\$\s?\d|\d\s?%|half)|"
                   r"(?:\bfree|\$\s?\d+(?:\.\d\d)?|half[- ](?:price|off)) (?:kids?|child(?:ren)?)\b", re.I)
_MANY = r"(?:[3-9]|[1-4]\d|three|four|five|six|seven|eight|ten|twelve)"
_FOR_MANY = re.compile(rf"\b(?:for|serves|feeds) (?:up to )?{_MANY}(?:\s?(?:-|to|or)\s?\w+)? ?(?:people|guests|persons|adults|friends|\+)|"
                       rf"\b(?:groups?|part(?:y|ies)|tables?) of {_MANY}\b|\blarge (?:part(?:y|ies)|groups?)\b|\bfor (?:the table|groups?)\b|"
                       r"\bgroup (?:deals?|menus?|packages?|specials?|rates?|discounts?|dining)\b|\b(?:sharing|sharer|party) (?:deals?|menus?|platters?|"
                       r"boards?|boxe?s?|packs?|trays?|packages?|size)\b|\bto share\b", re.I)
# what chain_offers.family_offer also takes for a table's and three or more people cannot share: food for two, one big pizza, one person's seafood platter
_TWO = r"\b(?:for|serves|feeds) (?:2|two)\b|\b(?:2|two) (?:entr[eé]es|meals|dinners|plates)\b|\bcouples?\b|\bdate night\b"
_NOT_MANY = re.compile(_TWO + r"|(?<!family )(?<!party )(?<!group )(?<!sharing )\b(?:platters?|trio)\b|\b\d\d\s*-?\s*(?:in\b|inch|[\"”″′']+)", re.I)


def made_for(deal: dict, bundle, several: bool, kids_gate: bool) -> frozenset:
    """Whom the offer's title says it is for: "kids" (they eat free or for less), else "group" (made for several people), "family" (such
    an offer that says family), "enough" (a count that feeds several, `several`: rank's party reading). bundle(title): the ontology's
    family meal, party pack or bundle rule (chain_offers.family_offer). The title only: a summary names the neighbours' offers too."""
    title = str(deal.get("title") or "")
    if kids_gate or _KIDS.search(title):
        return frozenset({"kids"})
    # a list of specials with one line to share is not a group's offer (rank._serves)
    if len(re.findall(r"[$£€]\s?\d", title)) < 3 and (_FOR_MANY.search(title) or party_range(deal)[0] > 2 or bundle(_NOT_MANY.sub(" ", title))):
        return frozenset({"group", "family"} if re.search(r"\bfamil(?:y|ies)\b", title, re.I) else {"group"})
    return frozenset({"enough"} if several and not re.search(_TWO, title, re.I) else ())


def feeds(made: frozenset, intent: dict, drinks: bool = False) -> float:
    """Order of an offer on a group or family ask: under 1 made for the people asked for, 2 a drinks offer on a family's, 1 every other."""
    several, family = intent.get("several"), intent.get("family")
    if family:
        if several and "family" in made:
            return 0
        order = {"kids": 0.1, "family": 0.2, "group": 0.3, "enough": 0.4 if several else 1}
        return min((order[m] for m in made), default=2 if drinks else 1)
    if "group" in made and intent.get("group") and not intent.get("couple"):
        return 0.5 if several and "family" in made else 0
    return 0.7 if several and "enough" in made else 1


def feeds_say(made: frozenset, intent: dict) -> str | None:
    several, family = intent.get("several"), intent.get("family")
    says = [w for ok, w in ((family and "kids" in made, "a kids' offer"),
                            ("family" in made and (family or several), "a family meal"),
                            ("group" in made and "family" not in made and (family or several), "made for several people"),
                            ("enough" in made and several, "enough for several people")) if ok]
    return "; ".join(says) or None
