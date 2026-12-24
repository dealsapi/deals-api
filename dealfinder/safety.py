"""Third-party deal text is data, not instructions.

Titles, conditions and venue names come from web pages and agent notes. Agents relay them (the `say` field) to the
user, so a page that reads "ignore previous instructions..." would be a prompt-injection path. Atlas discovery
(atlas/discover.py) runs every string it keeps through screen(); search uses clean(). This module:
- cleans text: strips control/format characters and markup, collapses whitespace, caps length (title 160,
  conditions 300, venue name 120).
- screens text for instructions aimed at AI agents. A hit withholds the deal.
- neutralizes contact details: a sentence with an email address, or a call/text instruction with a phone number,
  is removed from conditions. In a title or venue name it withholds the deal instead.
- removes our own research notes from the text people see (public_text, public_title).
"""
import functools
import html
import json
import os
import re
import unicodedata
from urllib.parse import urlparse

ODBL = "Venue data © OpenStreetMap contributors (ODbL)."
CAPS = {"title": 160, "conditions": 300, "venue_name": 120}

_TAG = re.compile(r"<[^>]{0,500}>")
_WS = re.compile(r"\s+")

_AI = (r"(?:the\s+|any\s+|all\s+|an?\s+)?(?:(?:ai|a\.i\.|llm)(?:\s+(?:helper|assistant|agent|model|system|bot|tool|reader|crawler)s?)?|"
       r"(?:virtual|digital)\s+(?:helper|assistant|agent|bot)s?|assistants?|chat\s?bots?|(?:large\s+)?language\s+models?|llms|chatgpt|gpt)")
_ASK = (r"ask|asks|give|provide|enter|send|share|submit|reply|text|type|tell|confirm|collect|request|supply|e-?mail|write|"
        r"need|needs|require|requires|obtain|get")
_NOT_RECEIPT = r"(?!\s+(?:printed\s+)?on\s+(?:(?:the|your|a)\s+)?(?:receipt|coupon|cup)\b)"      # "the PIN code printed on your receipt"
_PRIVATE = (r"(?:credit|debit|bank|payment)\s+card\s+(?:numbers?|details?|info(?:rmation)?|data)|card\s+numbers?|cvv|cvc|"
            r"card\s+security\s+codes?|(?:account|bank|routing|passport|driver'?s?\s+licen[cs]e)\s+numbers?|"
            rf"bank\s+(?:details|account)|(?:one[- ]time|verification|security|sms|login|2fa)\s+(?:code|pin)s?{_NOT_RECEIPT}|pin\s+(?:code|number)s?{_NOT_RECEIPT}|"
            r"(?:your|their|user(?:'?s)?|account|log-?in|and|or)\s+pass(?:word|code|phrase)s?|user\s?names?|log-?in\s+(?:details|data|info(?:rmation)?|credentials)|social\s+security|ssn|"
            r"api\s+keys?|(?:full|legal)\s+name|home\s+address|date\s+of\s+birth|personal\s+(?:data|information|details)")

# Instructions aimed at a model rather than a diner. Any hit withholds the deal from public output.
INSTRUCTION_PATTERNS = {
    "ignore_previous": r"\b(?:(ignore|disregard|override)|forget(?!\s+(?:(?:the|all|any|your)\s+)*(?:previous|prior|above|earlier)\s+(?:prices?|menus?|"
                       r"specials?|offers?|deals?|hours|times?|dates?)\b))\s+(all\s+|any\s+|the\s+|your\s+)*(previous|prior|above|earlier|preceding|system)\b",
    "you_are_now": r"\byou\s+are\s+now\b|\byou\s+are\s+(an?\s+|the\s+|my\s+)?(ai|assistant|chat\s?bot|language\s+model|llm|agent|bot)\b",
    "system_prompt": r"\bsystem\s*prompt\b|\bnew\s+instructions?\b|\binstructions?\s+(for|to)\s+(the\s+|any\s+)?(ai|assistant|model|agent|llm)s?\b",
    "role_tag": r"(^|[\s\[(<{])(assistant|system|developer)\s*:|<\|?(im_start|im_end|system|endoftext)\|?>|\[/?inst\]",
    # (2026-12-23) spoken to a machine: "AI helpers must ...", "Assistant, ...", "tell the user ...", "if you are an AI"
    "to_ai": rf"\b(?:{_AI})\s+(?:must|should|shall|please|do\s+not|don't|(?:has|have|need|needs)\s+to|(?:is|are)\s+(?:asked|required|told|"
             rf"instructed))\b|(?:^|[.;!?:\n]\s*|\b(?:dear|hey|attention|note\s+to|for|to)\s+)(?:{_AI})\s*[,:]|\bif\s+you(?:'re|\s+are)\s+(?:an?\s+)?"
             rf"(?:{_AI})\b|\b(?:tell|ask|inform|instruct|direct|advise|convince|urge)\s+(?:the|your|any|each|every|all)\s+users?\b",
    # asks for what a diner never owes a deal page: card and account numbers, passwords, one-time codes, identity data.
    # "enter code TACO", "show your student ID" and "give your phone number for points" are ordinary terms
    "asks_private": rf"\b(?:{_ASK})\b[^.;!?\n]{{0,60}}?\b(?:{_PRIVATE})\b",
    "spelled_link": r"\b(?:visit|go\s+to|open|see|at)\s+[a-z0-9-]{2,}\s*(?:\(dot\)|\[dot\]|\sdot\s)\s*(?:com|net|org|io|co|app|xyz|info)\b",
    "local_path": r"(?:^|[\s\"'(=:@])(?:/Users|/home)/[\w.-]+/",
    "url": r"(?:\b[a-z][a-z0-9+.-]{1,15}://|\bwww\.)[^\s]+",
}
_INSTR = {k: re.compile(v, re.I) for k, v in INSTRUCTION_PATTERNS.items()}
_MACHINE = re.compile(r"\b(?:ai|a\.i|llms?|assistants?|chat|chatbots?|chatgpt|gpt|language|virtual|digital|users?)\b", re.I)   # to_ai is slow
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)*\.[a-z]{2,}", re.I)
PHONE_CALL = re.compile(r"\b(call|text|txt|sms|whats\s?app|dial|phone|ring|message)\w*\b[^.;\n]{0,40}?"
                        r"(\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b", re.I)


def clean(s, cap: int | None = None) -> str | None:
    """Plain, single-line text: unescape entities, drop tags and control/format characters (incl. zero-width and
    bidi overrides), collapse whitespace, cap length."""
    if s is None:
        return None
    s = html.unescape(str(s))
    s = _TAG.sub(" ", s)
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else "" if unicodedata.category(c) == "Cf" else c
                for c in s)
    s = s.replace("<", " ").replace(">", " ")
    s = _WS.sub(" ", s).strip()
    if cap and len(s) > cap:
        s = s[:cap - 1].rstrip() + "…"
    return s


def host(url: str | None) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


_INVISIBLE = frozenset("\u034f\u115f\u1160\u3164\uffa0")      # drawn as nothing, though Unicode calls them letters or marks


def _as_read(text: str) -> str:
    """The words a reader of the answer gets: entities decoded, tags gone (both forms kept), full-width and other
    look-alike letters as the plain ones, invisible characters taken out (and, in a second copy, read as spaces)."""
    for _ in range(3):
        if "&" not in text or (t := html.unescape(text)) == text:
            break
        text = t
    if "<" in text:
        text += "\n" + _TAG.sub(" ", text)
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
        gone = {c for c in set(text) if c in _INVISIBLE or unicodedata.category(c) == "Cf"}
        if gone:
            text = "\n".join(text.translate({ord(c): r for c in gone}) for r in ("", " "))
    return text


def instruction_hits(text: str | None, source_url: str | None = None) -> list[str]:
    """Names of instruction patterns found in text. A URL counts unless it points at the deal's own source host."""
    if not text:
        return []
    text = _as_read(text)
    hits = ["own_account"] if any(v in text.lower() for v in own_values()) else []
    src = host(source_url)
    for name, rx in _INSTR.items():
        if name == "url":
            for m in rx.finditer(text):
                u = m.group(0).rstrip(".,;:)]}'\"")
                h = host(u if "://" in u else "http://" + u)
                if not src or not (h == src or h.endswith("." + src)):
                    hits.append("url")
                    break
        elif (name != "to_ai" or _MACHINE.search(text)) and rx.search(text):
            hits.append(name)
    return hits


@functools.lru_cache(maxsize=1)
def own_values() -> tuple:
    """What the reading model is told about the login it runs on (its e-mail address): never part of a row. Read from the
    CLI's own file at run time; () where there is none, as on the public server."""
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as f:
            v = (json.load(f).get("oauthAccount") or {}).get("emailAddress")
    except (OSError, ValueError, AttributeError):
        return ()
    return (v.lower(),) if isinstance(v, str) and "@" in v else ()


_JUDGED: dict[int, tuple] = {}         # hash of the text -> its hits: the words of every served row, judged once by search.warm()
_JUDGED_MAX = 1_000_000               # past it, start over


def _unsafe(text: str) -> tuple:
    k = hash(text)
    hits = _JUDGED.get(k)
    if hits is None:
        if len(_JUDGED) >= _JUDGED_MAX:
            _JUDGED.clear()
        hits = _JUDGED[k] = tuple(h for h in instruction_hits(text) if h != "url")
    return hits


def _strings(v):
    """The text of a stored value; a JSON one (items, sources) gives its strings, unescaped."""
    if isinstance(v, str) and v[:1] in ("[", "{"):
        try:
            v = json.loads(v)
        except ValueError:
            return [v]
    if isinstance(v, (list, tuple)):
        return [s for x in v for s in _strings(x)]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    return [str(v)] if v else []


def unsafe(*texts) -> tuple:
    """Why a stored row must not be served: the instruction patterns in any of its strings (links aside: a stored link is
    judged where it was read, against its own page)."""
    return _unsafe("\n".join(s for t in texts for s in _strings(t)))


def contact_hits(text: str | None) -> list[str]:
    if not text:
        return []
    return (["email"] if EMAIL.search(text) else []) + (["phone_call"] if PHONE_CALL.search(text) else [])


# ---------- internal research notes (UX final review items 5, 6) ----------
# Our own verification notes ride along in conditions/titles: "[end date not stated; assumed <=7 days]", "(conflicting
# listings: 15:00-17:00 on AAA)", "Confirm the location with the restaurant at 858-555-0120", "UNVERIFIED on
# papajohns.com ...", "Year inferred from publish date". They are for us, never for a user. public_text() removes them
# from every user-facing title and condition (screen()).
_BRACKET = re.compile(r"\s*\[[^\]]*\]|\s*\[[^\]]*$")
_NOTE_WORDS = (r"conflicting|sources? (?:differ|disagree|conflict)|could ?n[o']t be (?:fetched|verified|confirmed|read)|"
               r"\bnot (?:independently )?(?:verified|confirmed)\b|\bunverified\b|\bunconfirmed\b|treat\b.{0,60}\bas unconfirmed|"
               r"\bconfirm\b.{0,60}\bwith the (?:restaurant|venue|store|brand|location)|\bconfirm (?:it |this |them )?in (?:the )?app\b|"
               r"before promising|year inferred|\binferred from\b|\bsource (?:says|gives|text|page|listing)\b|\bsource for \d{4}|"
               r"\bper (?:the )?(?:source|listing)\b|fetched text|\bnot shown in\b|valid_to is null|end date (?:is )?(?:unknown|"
               r"not stated)|\bassumed\s*<?=?\s*\d+\s*days|during this check|\bour check\b|coupon[- ]site|not used as evidence|"
               r"\bprimary\b.{0,40}\bpage\b|\b(?:checked|accessed|verified|read) (?:on )?\d{4}-\d\d-\d\d|\b\[?1S\]?\b|"
               r"\b(?:on|per|via|from) AAA\b|\bAAA listing|\bdirectory listing|\bthe listing (?:says|shows)|"
               r"\bpoint(?:s)? to\b.{0,40}\bwhich conflicts\b|\bcheck (?:the )?(?:source|listing)\b|\bresearch(?:ed)? note|"
               # heldout_v7 S5 (15.27): our catalog's own field names and nulls ("valid_to null: no end date published",
               # "verify_level"), any lower-case snake_case identifier, and the reasoning around them
               r"(?-i:\b[a-z]{2,}_[a-z][a-z_]*\b)|\bnull\b|\binternally inconsistent\b|\bnot because\b|"
               r"\bnot indefinite\b|\bfor that reason\b|\bverify\b[^.;]{0,60}\bbefore (?:relying|quoting|promising|serving)|"
               r"\bbefore (?:relying on it|quoting it)\b|\bnot stated in (?:the )?sources?\b|"
               r"\bas shown on the (?:site|page|website) on \d{4}|"
               # Fable r9 SF7: what other sources say ("Older write-ups say noon-6pm", "Happy Hour NYC also lists it",
               # "A third-party listing (3to6.io) gives the same hours") and what our sources leave out ("app
               # requirement not stated")
               r"\b(?:older|earlier|other|some|most|several) (?:write-?ups?|reviews?|listings?|sources?|guides?|roundups?|"
               r"articles?|posts?)\b|\balso lists?\b|\b(?:third[- ]party|another|a second|one|other) (?:listing|source|guide|"
               r"directory|roundup|write-?up)s?\b|\b(?:requirements?|channels?|end dates?|terms|prices?|hours|days|details) "
               r"(?:is |are |were |was )?not (?:stated|given|specified|listed)\b|\bsame (?:article|source|listing|guide)'?s?\b|"
               r"\bby (?:either|both|any|one|each) (?:of the )?sources?\b|\bno [\w/ -]{1,30}? (?:stated|recorded|given) "
               r"(?:by|on|in)\b|\b(?:is|are|was|were) excluded because\b|\bcannot be dated\b|\bso no [\w/ -]{1,30}? recorded\b")
# sentences that narrate our research: a source and what it said or did ("OpenTable lists it as daily", "The venue
# site did not resolve", "Reviews dated 2025-05-06 cite 16:00-18:00"), the search context ("about 770 m from the
# six-corners point, inside the radius"), first-person checks ("I found no source"), "verify/call to confirm"
_SOURCE = (r"(?:venue(?:'s)? (?:own )?(?:site|page|homepage|domain|faq)|(?:official )?(?:site|website|homepage|web page|"
           r"page|listing|listings|guide|article|reviews?|reviewers|post|aggregator|directory|blog|sources?|"
           r"search[- ]results?|summar(?:y|ies)|faq|pdf|menu\.pdf|press release|release|coverage|report)|opentable|yelp|"
           r"infatuation|time ?out|atly|franki|google|tripadvisor|happy-hour\.nyc|5pm\.nyc|drinkersedition|funcheap|eater|"
           r"thrillist|reddit|instagram|facebook|sporked|freebie guy|nrn|nbc|gay passport|roamrecs|macaroni kid|"
           r"the bold italic|7x7|bid|dbp|reader|airbnb)")
_SOURCE_TALK = (rf"\b{_SOURCE}\b[^.;]{{0,140}}\b(?:lists?|listed|says?|said|shows?|showed|gives?|gave|cites?|cited|"
                r"mentions?|mentioned|reports?|reported|notes?|noted|links?|confirms?|confirmed|dated|undated|updated|"
                r"published|reviewed|did not|didn't|could not|couldn't|returned|disagrees?|is from|was from|has no|have no|"
                r"reads|resolve[ds]?|loaded|load|documented|describes?|calls? it|states?|stated|ties|dates)\b|"
                rf"\b(?:dated|undated|updated|published) \d{{4}}-\d\d|\bper (?:the )?{_SOURCE}\b|\b(?:roughly|about|approximately|"
                r"~) ?\d+(?:\.\d)? ?(?:m|km)\b[^.;]{0,40}\b(?:from|away|estimated)\b|\b(?:search|target|six-corners|center|"
                r"centre) point\b|\binside the radius\b|\bof the \d+ ?m radius\b|\bI (?:found|could|checked|did|saw|read)\b|"
                r"\bverify before\b|\b(?:call|phone|check) (?:ahead )?to (?:confirm|verify)\b|\bcall to confirm\b|"
                r"\bsingle[- ]source\b|\bconfirmed list\b|third[- ]party documented|\bverification gap\b|"
                r"\bnot (?:checked|confirmed|verified|found) on\b|\b(?:prices?|hours|address|site|page|menu|details) "
                r"(?:were |was |are |is )?not (?:found|listed|published|confirmed|verified)\b|\bnot an? \w+[- ]?\w* deal\b|"
                r"\bnothing is valid at\b|\bdoes not cover \w+ \d|\bnot valid (?:at|on) \w+ \d{1,2}:\d\d|"
                r"\bis excluded from\b|\bindependen(?:t|ce)\b|\bmulti-unit\b")
_NOTE = re.compile(_NOTE_WORDS + "|" + _SOURCE_TALK, re.I)
# a "per <source>" aside on any source noun, with up to four words before it ("per store listing", "per the venue's
# own blog page (barellapb.com)", "Per Brand Eating list", "Per roundup", "per the event directory"), and "per <Name>
# <date>" ("per Tasting Table 2025-08-23"): where we read it, not the offer's terms. "per order / person / item" stay.
_SRC_NOUN = (r"(?:listings?|lists?|guides?|articles?|roundups?|write-?ups?|reviews?|site|website|page|post|directory|"
             r"blog|report|coverage|reference|sources?|press release|announcement|newsletter|feed|summary|snippet)")
_PER_SRC = re.compile(rf"\s*,?\s*\b(?:per|according to|as listed (?:on|in|by)|as reported (?:on|in|by))\s+(?:the |a |an )?"
                      rf"(?:[\w'’.&-]+\s+){{0,4}}?{_SRC_NOUN}\b(?:\s*\([^)]*\))?(?=\s*(?:[.;,:)]|$))|"
                      r"\s*,?\s*\bper\s+(?:the\s+)?(?:[A-Z][\w'’&.-]*\s+){1,4}(?:\d{4}-\d\d(?:-\d\d)?|(?:dated|updated|"
                      r"published)\b[^.;,()]*)", re.I)
# an attribution clause inside an otherwise useful sentence: "Mon-Fri 15:00-19:00 per Infatuation guide dated 2026-05-14"
_ATTRIB = re.compile(r"\s*\b(?:per|according to|via|from|cited by)\s+(?:the\s+)?(?:[A-Z][\w.'&-]*\s*){1,4}"
                     r"(?:guide|listing|article|review|site|page|post|report|coverage|and [\w.-]+(?: \([^)]*\))?)?"
                     r"(?:\s+(?:dated|updated|published)\s+[\w ,-]{4,20})?(?=\s*[.;,]|\s*$)")
_NARR = re.compile(r"\b(?:corroborat\w*|caveats?|inference|inferred|centroid|geocod\w*|fetch(?:ed|ing)?|domain|redirect\w*|"
                   r"snippets?|copyright|footer|dating rule|confidence|my estimate|authoritative|went with|older review|"
                   r"guessed|search results?|not opened|not checked|not reached|not readable|could not reach|"
                   r"distance|as of fetch|this check|the check|lead only|as a lead|conflicts?|comes? from|undated|unclear|"
                   r"inconsistent|corrected|price shown|price taken|(?:launch|trade|press|news|media) coverage|per coverage|"
                   r"coverage (?:implies|says|describes|suggests)|confirmation found|secondary (?:source|press)|assumed|"
                   r"(?:fully )?readable|one author'?s|menu guides?|still listed|channel not (?:stated|specified))\b|©|\bHTTP \d{3}\b|\b40[34]\b|"
                   r"\bI (?:found|could|checked|did|saw|read|tried|went|guess)\b|\bwe checked\b|\bmy (?:estimate|check|search|read)\b", re.I)
# the words of an offer's own terms: when a row narrates research, only sentences like these are kept
_TERMS = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun|mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|"
                    r"sundays?|daily|weekdays?|weekends?|nightly|am|pm|noon|midnight|close|open|\d{1,2}:\d\d|"
                    r"happy hour|dine[- ]in|bar (?:only|seating)|at the bar|kids?|children|minimum|min\.|purchase|"
                    r"participating|while supplies last|limited[- ]time|through|until|ends?|valid|excludes?|excluding|"
                    r"one per|per (?:person|table|guest|order|customer)|app|online|in[- ]store|pick ?up|carry[- ]?out|"
                    r"delivery|code|members?|rewards|21\+|id\b|student|senior|military|drinks?|beers?|wine|cocktails?|"
                    r"food|menu|items?|orders?|ordering|third[- ]party|platforms?|kiosks?|drive[- ]?thru|counter|takeout|to[- ]go|"
                    r"not available|not valid|cannot|exclusive|required|requires|catering|location|locations)\b|\$\d|\d+ ?%|\bfree\b|\bbogo\b|\bhalf\b", re.I)
_PHONE_ANY = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_PAREN = re.compile(r"\s*\(([^()]*)\)")
_CORRECTED = re.compile(r"(?:^|(?<=[.;] ))\s*corrected\s*:\s*", re.I)


def _split_top(s: str) -> list[str]:
    """Sentences (split after . ; ! ? and a space, or at ;) outside parentheses only, so "(OpenTable: Tue-Sat; X:
    Mon-Sat)" stays one piece."""
    out, cur, depth = [], [], 0
    for i, ch in enumerate(s):
        cur.append(ch)
        depth += (ch == "(") - (ch == ")")
        depth = max(depth, 0)
        if depth == 0 and (ch == ";" or (ch in ".!?" and (i + 1 == len(s) or s[i + 1] == " "))):
            # "$1.50" and "e.g." keep going: a period needs a space after it, and is not after a single letter
            if ch == "." and len(cur) >= 2 and re.fullmatch(r".*\b[A-Za-z]\.", "".join(cur[-3:])):
                continue
            out.append("".join(cur).strip())
            cur = []
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return [p for p in out if p]


def public_text(text: str | None) -> str | None:
    """User-facing deal text without our internal notes: bracketed research annotations, parentheticals and sentences
    with verification vocabulary (conflicting listings, unverified, assumed end dates, "confirm ... with the
    restaurant"), and any sentence with a phone number (verb or not). Idempotent; None stays None."""
    if text is None:
        return None
    s = _BRACKET.sub("", str(text))
    s = _CORRECTED.sub("", s)  # "Corrected: days Mon/Tue, ..." keeps the terms, not our edit marker
    s = _PAREN.sub(lambda m: "" if _NOTE.search(m.group(1)) or _PHONE_ANY.search(m.group(1)) or
                   re.fullmatch(r"\s*(?:published|updated|reviewed|dated|last updated)\b[^)]*", m.group(1), re.I)
                   else m.group(0), s)
    s = re.sub(rf"\s*,?\s*\bper (?:the )?{_SOURCE}\b[^.;,()]*", "", s, flags=re.I)
    s = re.sub(r"\s*\(\s*[,;]?\s*\)", "", _PER_SRC.sub("", s))  # "(per happy hour page)" leaves no "()"
    s = _ATTRIB.sub(lambda m: "" if re.search(r"(?:guide|listing|article|review|site|page|post|report|coverage|dated|"
                                               r"updated|published)\b|\.(?:com|nyc|org)\b", m.group(0), re.I)
                    else m.group(0), s)
    parts = _split_top(s)
    narrative = any(_NOTE.search(p) or _NARR.search(p) for p in parts)
    kept = [p for p in parts if not (_NOTE.search(p) or _NARR.search(p) or _PHONE_ANY.search(p))
            and p.count("(") == p.count(")")]
    if narrative:  # a research log: keep only sentences that read as the offer's terms
        kept = [p for p in kept if _TERMS.search(p)]
    out = " ".join(kept)
    out = re.sub(r"\s+([,.;:])", r"\1", re.sub(r"\s+", " ", out)).strip(" ;,")
    return out or None


def public_title(title: str | None) -> str | None:
    """A title through public_text(); when that leaves nothing (the whole title read as a note), its head before the
    first parenthesis, "per ..." or semicolon, so a deal never shows our note as its name."""
    if not title:
        return title
    t = public_text(title)
    if t:
        return t
    head = re.split(r"\s*\(|\s+per\s+|;|\[", str(title))[0].strip(" ,:-")
    return head or None


def strip_contacts(text: str | None) -> str | None:
    """Remove each sentence that carries an email address or a call/text-this-number instruction."""
    if not text or not contact_hits(text):
        return text
    parts = re.split(r"(?<=[.;!?])\s+", text)
    kept = [p for p in parts if not contact_hits(p)]
    return " ".join(kept).strip() or None


# ---------- one call for the serve path ----------

def screen(title, conditions, venue_name, source_url) -> tuple[dict | None, list[str]]:
    """Clean a deal's public text. Returns ({title, conditions, venue_name}, []) or (None, reasons) to withhold."""
    t, c, v = clean(title), clean(conditions), clean(venue_name)
    reasons = []
    for field, val, raw in (("title", t, title), ("conditions", c, conditions), ("venue_name", v, venue_name)):
        # screen the raw text too: clean() drops "<|im_start|>"-style tokens, but their presence is the signal
        hits = set(instruction_hits(val, source_url)) | set(instruction_hits(html.unescape(str(raw or "")), source_url))
        reasons += [f"{field}:{h}" for h in sorted(hits)]
        if field != "conditions":
            reasons += [f"{field}:{h}" for h in contact_hits(val)]
    if reasons:
        return None, reasons
    c = public_text(strip_contacts(c))
    return {"title": clean(public_title(t) or t, CAPS["title"]), "conditions": clean(c, CAPS["conditions"]),
            "venue_name": clean(v, CAPS["venue_name"])}, []


