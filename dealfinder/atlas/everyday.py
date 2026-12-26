"""Does a word of an ask describe what is wanted ("nice dinner"), or name a place ("deals at Cheers")? One answer for the
three readers of names: a venue's (search.venue_focus), a name we do not know (search.unknown_venue) and a chain's
(brand_ask.brand_in_words). The everyday words are those the sites we read describe food and places with, counted by
ops/everyday_words.py, never typed in."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

_WORDS = Path(__file__).with_name("everyday_words.txt")
_CUE = re.compile(r"\b(?:at|from|does|called|named)\s+(?:the\s+)?$", re.I)
_JOINED = re.compile(r"\s*(?:and|&|n)\s+[A-Z]")
_PLACES = re.compile(r"\s+(?:\w+\s+)?(?:places?|spots?|restaurants?|bars?|pubs?|cafes?|joints?|eater(?:y|ies)|diners?|breweries|farms?)\b", re.I)


@lru_cache(maxsize=1)
def words() -> frozenset:
    return frozenset(_WORDS.read_text().split())


def _bare(s: str) -> str:
    return re.sub(r"['’`]", "", unicodedata.normalize("NFKD", s)).encode("ascii", "ignore").decode().lower()


def articled(q: str | None, word: str) -> bool:
    """The ask says "the <word>", and no kind of place after it: "the palm deals", not "the local bars"."""
    text = _bare(str(q or ""))
    return any(not _PLACES.match(text[m.end():]) for m in re.finditer(rf"\bthe\s+{re.escape(word)}\b", text))


def describes(q: str | None, word: str) -> bool:
    """`word` (as a name token: "cheers", "luckys") is an everyday word and nothing in `q` says it is a name. What says so:
    "at / from / does / called X" (not "at cozy places"), "X's", "Crust and Brew", or a capital inside a sentence. Never a capital on the
    first word, which a phone types by itself, nor in an ask that is all capitals. A big chain's own name is a name."""
    if word not in words():
        return False
    from . import brand_ask
    if brand_ask.big_chain(word):
        return False
    text = str(q or "")
    if re.fullmatch(rf"\W*the\s+{word}\W*", _bare(text)):
        return False                                 # "The Independent"
    said = list(re.finditer(r"[^\W_](?:[\w'’`]*\w)?", text))
    for i, m in enumerate(said):
        if _bare(m[0]) != word:
            continue
        if re.search(r"['’`]s$", m[0], re.I) or _CUE.search(text[:m.start()]) and not _PLACES.match(text[m.end():]):
            return False
        if m[0][0].isupper() and _JOINED.match(text[m.end():]):
            return False
        if i and m[0][0].isupper() and any(x[0].islower() for x in said if x is not m):
            return False
    return True
