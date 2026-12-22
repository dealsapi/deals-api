"""Page-set re-extraction (2026-11-27; docs/DECISIONS.md "Page-set re-extraction"; ATLAS_PAGE_SET, on by default).

Why: four mornings of blind reads showed the row-by-row refresh does not converge. It re-extracted from a snippet of
the changed blocks (3 lines above, 1 below, at most 6,500 characters), so a day heading fell outside it; a verdict
call judged one stored row at a time; three repair passes patched the result and sometimes undid each other; and a
re-read only added or rewrote rows, never removed one the fresh read no longer produced, so wrong duplicates stayed
beside corrected copies (queued re-reads were still wrong in 23 of 28 rows on 2026-11-27).

What it does instead, for a deal page that is not a rolling specials list (atlas/rolling.py keeps those):
  1. read    the WHOLE page (watch.normalise(verdict=True): every price and repeated day block kept) goes to one
             model call (`claude -p`, the refresh's budget counters) that returns the page's offers as one set, each
             with a structured schedule (windows: days + start / end; validity dates for a one-off), its items and
             prices, and the exact page lines it rests on. An offer whose quotes are not found word for word in the
             page text is dropped; so are regular menu prices, bare events and times-only happy hours (no stated
             price or discount). A long page is sent by sections, each with the headings above it (sections()).
  2. title   generated from the structured fields (title_of), so a title cannot disagree with its days and hours.
  3. match   the new set against the page's stored rows, ONE TO ONE per venue record (review of #81; match():
             quote overlap first, then the structured terms; never a row that is a part of a larger offer).
  4. decide  (reconcile(), pure apart from reads)
               matched, same terms      -> confirmed
               matched, other terms     -> the row is rewritten to the new terms (its own id and venue; schedule fixed)
               unmatched exact copy     -> retired as a duplicate of the row that matched the offer
               stored row, no match     -> first PAGE-SET absence: held (doubt.py open_miss, not served); a second
                                           page-set absence (refresh.MISS_GAP_H after the first) retires it, unless
                                           another stored page of the venue's own record read within 7 days carries
                                           its quote word for word (kept and cited there), or states its terms in
                                           other words (held, not retired; review of #81), or (2026-11-29,
                                           atlas/still_on_page.py) one of its stored quote lines is still on this
                                           page or such a page (held as held:still_on_page, not retired)
               new offer, no match      -> a new row (the page owner's, when the owner looks like the page's venue)
             An owner decision (deal_override) always wins: such a row is never rewritten, retired or collapsed, and
             an offer matching a rejected or held row never comes back under a new id.
  5. write   apply(): rows through discover.ingest under key 'pageset:<url>' with the schedule fixed (as the rolling
             parser's rows), then the per-day windows straight into time_window (write_schedule).

Pure helpers first; reads take a connection; apply() and read_page() write (the caller commits)."""
from __future__ import annotations

import hashlib
import json
import os
from ..switches import switch as _switch
import re
from datetime import datetime, timedelta, timezone, date

ON = _switch("ATLAS_PAGE_SET")
MODEL = os.environ.get("ATLAS_MODEL_PAGE_SET") or "sonnet"
CHUNK_CHARS = int(os.environ.get("ATLAS_PAGE_SET_CHUNK") or 24000)   # page text per call (a page up to this: one call)
# (2026-11-27, "Pacing limits removed") was 4 parts a page: a page whose offer sections needed more was never read
# (too_long), a model budget. Now no limit unless ATLAS_PAGE_SET_MAX_PARTS is set by hand; every part is still checked
# quote by quote against the page (clean_set), so a long page is read the same way as a short one.
MAX_CHUNKS: int | None = int(os.environ.get("ATLAS_PAGE_SET_MAX_PARTS") or 0) or None
SOURCE = "pageset"
ABSENT_HOW = "pageset:absent"   # deal_refresh.how of a row the page's set left out (held until the next page-set read)
SCHEDULE_MARK = "page_set"   # time_window.source_text prefix of a schedule written here (windows.write_windows keeps it)
QUOTE_MAX = 160              # evidence.quote
LABEL_MAX = 70
NOT_OFFER_KINDS = ("regular_menu", "event_only", "times_only", "not_an_offer")
KINDS = ("happy_hour", "day_special", "discount", "bogo", "free_item", "bundle", "set_menu", "other_offer") + \
    NOT_OFFER_KINDS
_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def on() -> bool:
    return _switch("ATLAS_PAGE_SET")


# (review of #81) further deal_refresh.how marks of this module, each a hold (doubt.py open_miss: verdict 'absent'):
HELD_SIBLING_HOW = "pageset:held_sibling"   # absent on two page-set reads, but a stored own-record page states its terms
HELD_EMPTY_HOW = "pageset:held_empty"       # the set came back empty while the row's quote is still on the page
# (2026-11-29, atlas/still_on_page.py) absent on two page-set reads while one of its stored quote lines is still on the
# page (or on a stored page of its venue's own record read within 7 days): held, never retired by age alone
STILL_ON_PAGE_HOW = "held:still_on_page"
ABSENT_HOWS = (ABSENT_HOW, HELD_SIBLING_HOW, STILL_ON_PAGE_HOW)  # already absent from one page-set read (clock runs)
HELD_HOWS = ABSENT_HOWS + (HELD_EMPTY_HOW,)    # held by a page-set read: the quote matcher leaves them alone


def max_pages(con=None) -> int | None:
    """Page-set page reads this run may make (None: no cap). A page past it is not read: it keeps needs_extract and
    nothing is held or retired for it (refresh._run, atlas/catchup.py).
    - ATLAS_PAGE_SET_MAX set: that many per run (an operator's hand bound; 0: none, the pause switch).
    - else (2026-11-27, docs/DECISIONS.md "Pacing limits removed") the review of #81's blind-read gate, as a one-time
      trial instead of a per-morning cap: while a trial runs (`jobs page-set-trial --arm`), at most TRIAL_PAGES
      page-set reads IN ALL, over every run and catch-up together, until `--clear` records its blind read; otherwise
      no cap. (review of #84) A store with no trial record is cleared: the 2026-11-27 A/B (TRIAL_EVIDENCE) is the
      blind read the gate asked for."""
    v = os.environ.get("ATLAS_PAGE_SET_MAX", "").strip()
    if v:
        try:
            return max(0, int(v))
        except ValueError:
            return None
    if con is None:
        return None
    t = trial_state(con)
    if t.get("cleared"):
        return None
    return max(0, TRIAL_PAGES - int(t.get("read") or 0))


TRIAL_PAGES = 40
TRIAL_KEY = "page_set:trial"
# (review of #84) The gate this trial stood for was met on 2026-11-27 by a blind A/B of the page-set read against the
# stored rows: 150 pages from a stratified random sample of 9,715 non-parser deal pages, five readers blind to the
# side, plus an independent second read of 60 packets. Served-row precision 58.1% -> 84.9%, offers covered with
# the right terms 53% -> 78%, the two readers agreeing on 97% of rows (summary in the audit folder,
# judging/reextract-ab-2026-11-27/SUMMARY.md; its noted limits: one reader per packet in the main table, readers of
# the extractor's model family, B's absences are first-absence holds). So a store with no trial record starts CLEARED. `jobs page-set-trial --arm --note ...`
# starts a new trial of TRIAL_PAGES reads (a model or prompt change), `--clear --note ...` ends it.
TRIAL_EVIDENCE = ("2026-11-27 blind A/B, 150 pages + 60 second reads: served-row precision 58.1% -> 84.9%, offers "
                  "covered 53% -> 78%, reader agreement 97% (audit folder: judging/reextract-ab-2026-11-27"
                  "/SUMMARY.md)")
TRIAL_DEFAULT = {"read": 0, "cleared": "2026-11-27T00:00:00+00:00", "by": "review of #84", "note": TRIAL_EVIDENCE}


def trial_state(con) -> dict:
    """{read: page-set reads decided so far, cleared: when the trial was lifted (or None while one runs), by, note}.
    No record: TRIAL_DEFAULT (cleared by the 2026-11-27 A/B). Reads."""
    r = con.execute("SELECT v FROM meta WHERE k=?", (TRIAL_KEY,)).fetchone()
    try:
        return json.loads(r[0]) if r else dict(TRIAL_DEFAULT)
    except (TypeError, ValueError):
        return {"read": 0, "cleared": None, "note": "unreadable trial record: treated as a running trial"}


def trial_arm(con, by: str, note: str) -> dict:
    """Start a new one-time trial (a model or prompt change): at most TRIAL_PAGES page-set reads in all until
    trial_clear. Writes and commits."""
    t = {"read": 0, "cleared": None, "armed": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by,
         "note": note}
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (TRIAL_KEY, json.dumps(t)))
    con.commit()
    return t


def trial_count(con) -> None:
    """One decided page-set read toward the trial (until it is cleared). Writes; the caller commits."""
    t = trial_state(con)
    if t.get("cleared"):
        return
    t["read"] = int(t.get("read") or 0) + 1
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (TRIAL_KEY, json.dumps(t)))


def trial_clear(con, by: str, note: str) -> dict:
    """The owner's record that the blind read of the trial's decisions passed (review of #81 step 3): no page-set cap
    from now on. Writes and commits."""
    t = trial_state(con)
    t.update(cleared=datetime.now(timezone.utc).isoformat(timespec="seconds"), by=by, note=note)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (TRIAL_KEY, json.dumps(t)))
    con.commit()
    return t


PROMPT = """Today is {weekday} {today}. Below is the visible text of one page of a restaurant or bar's own website, \
read today (lower-cased, one text block per line).

Venue: {venue} | address: {addr} | page: {url}
{part}
List EVERY offer this page advertises that a customer of this venue can get, as one complete set. An offer states a \
saving or a special price a customer can act on: a happy hour WITH its prices or discount, a day special with its \
price ("taco tuesday $2 tacos"), a percent or amount off, buy-one-get-one, a free item with a purchase, a bundle or \
set menu presented as a special at a stated price, a one-off event deal with its price.
Classify with `kind`, and use these kinds for what is NOT an offer (they are dropped, so do not list them unless \
unsure): regular_menu (the menu's own prices, a dish and its everyday price), event_only (trivia, live music, a \
party with no stated price or discount), times_only (a happy hour or special named with days or hours but no price \
or discount stated anywhere for it), not_an_offer (hiring, gift cards, catering, private events, merchandise).

For each offer give:
- label: what the offer is, with its prices, WITHOUT days, dates or hours (at most 70 characters), e.g. "$5 drafts and \
$7 margaritas", "half-price wings".
- kind, deal_type.
- items: each item with its stated price (null when no price is given) and regular price when stated.
- windows: one entry per distinct schedule. days: the weekdays as numbers Mon=0 .. Sun=6 that the page gives for it \
(read the day heading the offer sits under; "daily" / "every day" = all seven), or null when the page states no days \
for it. start and end: HH:MM 24h, or null when not stated ("open-close", "all day": null and null). An offer that runs \
Mon-Thu 4-6pm and Fri 2-7pm has two windows. Never copy one day's hours to another day.
- valid_from, valid_to: ISO dates for an offer that runs on stated dates only (a one-off: both the same date), else null.
- gates: requirements stated for it, from: {gates}; [] when none.
- conditions: a short note of other stated conditions (dine-in only, bar only, with an entree), or null.
- locations: when the page limits the offer to some locations of a business with several, their names; else [].
- quotes: the exact lines copied from the page text that state this offer: the line(s) with its items and prices and \
the line(s) or heading that give its days and hours. Copy them character for character from the text below; an \
offer whose quotes are not in the text is discarded.
List each offer once, even when the page repeats it. Take everything from today's text only."""

_WIN = {"type": "object", "properties": {
    "days": {"type": ["array", "null"], "items": {"type": "integer"}},
    "start": {"type": ["string", "null"]}, "end": {"type": ["string", "null"]}},
    "required": ["days", "start", "end"]}
_ITEM = {"type": "object", "properties": {"name": {"type": "string"}, "price": {"type": ["number", "null"]},
                                          "regular_price": {"type": ["number", "null"]}},
         "required": ["name", "price"]}


def schema() -> dict:
    from . import discover, store
    return {"type": "object", "properties": {"offers": {"type": "array", "items": {
        "type": "object",
        "properties": {"label": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
                       "deal_type": {"type": "string", "enum": list(store.DEAL_TYPES)},
                       "items": {"type": "array", "items": _ITEM}, "windows": {"type": "array", "items": _WIN},
                       "valid_from": {"type": ["string", "null"]}, "valid_to": {"type": ["string", "null"]},
                       "gates": {"type": "array", "items": {"type": "string", "enum": list(discover.GATE_VOCAB)}},
                       "conditions": {"type": ["string", "null"]},
                       "locations": {"type": "array", "items": {"type": "string"}},
                       "quotes": {"type": "array", "items": {"type": "string"}}},
        "required": ["label", "kind", "deal_type", "items", "windows", "valid_from", "valid_to", "gates",
                     "conditions", "locations", "quotes"]}}},
        "required": ["offers"]}


EXTRACTOR = "pageset:" + hashlib.sha1(PROMPT.encode()).hexdigest()[:8] + ":" + MODEL


# ------------------------------------------------------------------------------------------------ the page's text
def page_blocks(raw: str | None) -> list[str]:
    """The page as the model reads it: watch.normalise with every price and repeated day block kept (the verdict's
    reading, review of #54 / #72), so a day's offer repeated under another day heading is not dropped."""
    from . import watch
    return watch.normalise(raw, verdict=True) if raw else []


def _fold(s: str | None) -> str:
    from . import verify
    return re.sub(r"\s+", " ", verify._fold(s or "")).strip()


def _tight(s: str | None) -> str:
    from . import verify
    return verify._tight(s or "")


def page_index(blocks: list[str]) -> dict:
    """The page's text in the two spellings a quote is looked up in, and (review of #81) each block's folded text with
    the offer headings in force above it (sections()), so an offer's days and hours can be checked against its quotes
    and the headings they sit under (pure)."""
    joined = " ".join(blocks)
    heads = [""] * len(blocks)
    for s in sections(blocks) if blocks else []:
        own = blocks[s["start"]] if _strong_heading(blocks[s["start"]]) else ""
        h = " | ".join(list(s["heads"]) + ([own] if own else []))
        for i in range(s["start"], s["end"]):
            heads[i] = h
    return {"fold": _fold(joined), "tight": _tight(joined), "bfold": [_fold(b) for b in blocks], "heads": heads}


def quote_context(quotes: list[str], idx: dict) -> list[str]:
    """The headings in force above the blocks the quotes are in (page_index), for the field checks. Pure."""
    out = []
    for q in quotes:
        f = _fold(q)
        for i, b in enumerate(idx.get("bfold") or []):
            if f and f in b:
                if idx["heads"][i]:
                    out.append(idx["heads"][i])
                break
    return list(dict.fromkeys(out))


def quote_on(q: str | None, idx: dict) -> bool:
    """The quote is on the page word for word: as written (case and spacing folded), or with only punctuation and
    spacing differing ("4 - 7pm" for "4-7pm"). At least 8 letters or digits. Pure."""
    f = _fold(q)
    t = _tight(q)
    if len(t) < 8:
        return False
    return f in idx["fold"] or t in idx["tight"]


# ---- long pages: by sections, each with the headings above it
_SIG = re.compile(r"[$£€]\s?\d|\d\s?% off|half[- ]?(?:off|price)|\bbogo\b|buy one|2[- ]for[- ]1|two for one|\bfree\b|"
                  r"happy\s*hour|\bspecials?\b|\bdeals?\b|\boff\b|\d+\s?(?:¢|cents?)\b|\$\d", re.I)


def _strong_heading(b: str) -> bool:
    """An offer heading (refresh._heading: a happy hour, a named day special, a weekday line, "daily specials")."""
    from . import refresh
    return len(b) <= 60 and not re.search(r"[$£€]\s?\d|\d\s?%", b) and refresh._heading(b)


def _is_heading(b: str) -> bool:
    """A place to cut a long page: an offer heading, or a short line with no digit (a menu section's name)."""
    return _strong_heading(b) or bool(len(b) <= 40 and re.fullmatch(r"[a-z &'/.,!:-]{3,40}", b))


def sections(blocks: list[str]) -> list[dict]:
    """The page cut at its headings: [{start, end, heads}], heads being the offer headings in force above the
    section's first block (the nearest weekday heading and the nearest other offer heading). Pure."""
    from . import refresh
    out: list[dict] = []
    day = head = None
    start = 0
    cur_heads: list[str] = []
    for i, b in enumerate(blocks):
        if i > start and _is_heading(b):
            out.append({"start": start, "end": i, "heads": cur_heads})
            start = i
        if i == start:
            # the section's own heading supersedes the one of its kind above it
            own_day = _strong_heading(b) and refresh._WEEKDAY.search(b)
            own_head = _strong_heading(b) and not own_day
            cur_heads = [h for h in ((None if own_day else day), (None if own_head else head)) if h]
        if _strong_heading(b):
            if refresh._WEEKDAY.search(b):
                day = b
            else:
                head = b
    if blocks:
        out.append({"start": start, "end": len(blocks), "heads": cur_heads})
    return out


def chunks(blocks: list[str], keep_quotes: list[str] | tuple = (), cap: int | None = None,
           max_chunks: int | None = None) -> dict:
    """The parts of a page sent to the model. A page whose text fits `cap` is one part. A longer page is cut at its
    headings (sections); a section with no offer signal at all (no price, discount, "happy hour", "special(s)",
    "deal(s)") is left out unless a stored row's quote is in it; the rest are packed in order into parts of at most
    `cap` characters, each opened by the headings in force above it. A section longer than `cap` is cut by blocks,
    each piece carrying its headings. More than `max_chunks` parts: {too_long: True} and no parts (the page is not
    read; its rows are left as they are). Returns {parts: [text], chars, sections, dropped, too_long}. Pure."""
    cap = cap or CHUNK_CHARS
    max_chunks = max_chunks or MAX_CHUNKS or float("inf")
    total = sum(len(b) + 1 for b in blocks)
    if total <= cap:
        return {"parts": ["\n".join(blocks)] if blocks else [], "chars": total, "sections": 1, "dropped": 0,
                "sent_chars": total, "too_long": False}
    secs = sections(blocks)
    kq = [_tight(q) for q in keep_quotes if q and len(_tight(q)) >= 8]
    keep, dropped = [], 0
    for s in secs:
        txt = "\n".join(blocks[s["start"]:s["end"]])
        if _SIG.search(txt) or any(q in _tight(txt) for q in kq):
            keep.append(s)
        else:
            dropped += 1
    pieces: list[tuple[list[str], list[str]]] = []      # (heads, lines)
    for s in keep:
        lines = blocks[s["start"]:s["end"]]
        heads = s["heads"]
        if sum(len(x) + 1 for x in lines) <= cap - 400:
            pieces.append((heads, lines))
            continue
        # a section longer than a part: cut by blocks, each later piece opened by the section's own heading too
        own = [lines[0]] if _is_heading(lines[0]) else []
        cur, n = [], 0
        for x in lines:
            if cur and n + len(x) + 1 > cap - 400:
                pieces.append((heads if cur[0] is lines[0] else heads + own, cur))
                cur, n = [], 0
            cur.append(x)
            n += len(x) + 1
        if cur:
            pieces.append((heads if cur[0] is lines[0] else heads + own, cur))
    parts: list[str] = []
    cur_txt, cur_n = [], 0
    for heads, lines in pieces:
        body = ("[headings above this part: " + " > ".join(heads) + "]\n" if heads else "") + "\n".join(lines)
        if cur_txt and cur_n + len(body) + 2 > cap:
            parts.append("\n...\n".join(cur_txt))
            cur_txt, cur_n = [], 0
        cur_txt.append(body)
        cur_n += len(body) + 5
    if cur_txt:
        parts.append("\n...\n".join(cur_txt))
    sent = sum(len(p) for p in parts)
    if len(parts) > max_chunks:
        return {"parts": [], "chars": total, "sections": len(secs), "dropped": dropped, "sent_chars": sent,
                "too_long": True, "would_need": len(parts)}
    return {"parts": parts, "chars": total, "sections": len(secs), "dropped": dropped, "sent_chars": sent,
            "too_long": False}


# ------------------------------------------------------------------------------------------------ the new set
_TERM = re.compile(r"[$£€]\s?\d|\d\s?%|\bhalf[- ]?(?:off|price)|\b1/2 (?:off|price)|\bbogo\b|\bbuy one\b|"
                   r"\b(?:2|two)[- ]for[- ](?:1|one|\$?\d)|\bfree\b|\b\d+\s?(?:¢|cents?)\b|\boff\b|\bcomplimentary\b|"
                   r"\$\d", re.I)


def _hm(v) -> str | None:
    from . import discover
    try:
        return discover.norm_time(v) if v not in (None, "") else None
    except Exception:  # noqa: BLE001
        return None


def _iso(v) -> str | None:
    s = str(v or "")[:10]
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except ValueError:
        return None


def _num(v) -> float | None:
    try:
        x = float(v)
        return x if x >= 0 else None
    except (TypeError, ValueError):
        return None


def norm_windows(ws) -> list[dict]:
    """[{days: sorted weekday list | None, start, end}] without duplicates; seven days -> all seven. Pure."""
    out, seen = [], set()
    for w in ws if isinstance(ws, list) else []:
        if not isinstance(w, dict):
            continue
        days = w.get("days")
        if isinstance(days, list):
            days = sorted({int(x) for x in days if isinstance(x, (int, float)) and 0 <= int(x) <= 6}) or None
        else:
            days = None
        st, en = _hm(w.get("start")), _hm(w.get("end"))
        k = (tuple(days) if days else None, st, en)
        if k in seen:
            continue
        seen.add(k)
        nw = {"days": days, "start": st, "end": en}
        if w.get("all_day") and days and not st and not en:
            nw["all_day"] = True        # (2026-12-16) check_windows: "all day monday" (the schema's null/null)
        out.append(nw)
    # one window that names some days and another the same hours with none: the named one wins
    if len(out) > 1:
        named = {(w["start"], w["end"]) for w in out if w["days"]}
        out = [w for w in out if w["days"] or (w["start"], w["end"]) not in named]
    return out or [{"days": None, "start": None, "end": None}]


# (review of #81) the structured fields are checked against the offer's own quotes, which are on the page word for word
_DAILY_RX = re.compile(r"\b(?:daily|every\s?day|everyday|nightly|7 days a week|seven days a week|all week|"
                       r"mon(?:day)?\s*(?:-|–|to|through|thru)\s*sun(?:day)?)\b", re.I)
# (2026-11-29) month words are whole month names only: "[a-z]*" after "mar" read "margaritas 8" and "martinis 10" as
# dates, and a weekly happy hour quoting them was dropped as an undated one-off (held-row audit E023, H189)
_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|" \
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE_RX = re.compile(r"\b" + _MONTHS + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?\b|"
                      r"\b(?!(?:1/[234]|2/3|3/4)\b)(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])(?:/\d{2,4})?\b"
                      r"(?!\s?(?:off|price|priced|lb|oz|pound|dozen|rack|order|size|portion))|\b(?:new year'?s eve|christmas eve|thanksgiving|black friday|"
                      r"cinco de mayo|st\.? patrick'?s day|valentine'?s day|super bowl)\b", re.I)
_RECUR_RX = re.compile(r"\bevery\b|\bweekly\b|\bdaily\b|\bnightly\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|"
                       r"\bthrough\b|\buntil\b|\bthru\b|\bstarting\b|\bbeginning\b|\bfrom\s+(?:jan|feb|mar|apr|may|jun|"
                       r"jul|aug|sep|oct|nov|dec)|"
                       # (2026-11-29) a weekday range ("monday-friday", "mon - fri") is a weekly schedule
                       r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?\.?\s*"
                       r"(?:-|–|to|thru|through)\s*(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)", re.I)
# (2026-11-29) a date the quote names as an exception ("happy hour specials are unavailable november 26 and 27") does
# not make the offer a one-off
_EXCEPT_DATE_RX = re.compile(r"\b(?:unavailable|not available|closed|except(?:ing)?|excluding|excludes?|no happy hour|"
                             r"not valid|blackout)\b[^.!?]{0,30}$", re.I)


def _one_off_dates(qtext: str) -> bool:
    """The quotes name a calendar date that is not an exception and no weekly words (pure)."""
    for m in _DATE_RX.finditer(qtext):
        if not _EXCEPT_DATE_RX.search(qtext[max(0, m.start() - 60):m.start()]):
            return not _RECUR_RX.search(qtext)
    return False


def _hour_on(t: str, qtext: str) -> bool:
    """A clock time HH:MM is stated in the quotes: its 12-hour number stands there ("4", "4:30", "16:00", "noon"),
    and a small-hours time (01:00-07:59) has "am" beside it, so "2-6pm" read as 02:00-06:00 is caught. Pure."""
    h, m = int(t[:2]), int(t[3:5])
    h12 = h % 12 or 12
    mm = f":{m:02d}" if m else r"(?::00)?"
    q = qtext.lower()
    if h == 12 and m == 0 and re.search(r"\bnoon\b|\bmidday\b", q):
        return True
    if h == 0 and m == 0 and re.search(r"\bmidnight\b|\bclose\b|\b12\s?a\.?m\b", q):
        return True
    if 1 <= h <= 7:
        return bool(re.search(rf"(?<![\d:])0?{h12}{mm}\s?a\.?m\b", q))
    return bool(re.search(rf"(?<![\d:$.])0?{h12}{mm}(?![\d%])", q) or re.search(rf"(?<![\d:]){h:02d}:{m:02d}\b", q))


def check_windows(wins: list[dict], quotes: list[str], vf: str | None = None,
                  vt: str | None = None) -> tuple[list[dict], list[str]]:
    """(review of #81) The model's windows checked against the offer's own quotes (pure):
      days   only the weekdays the quotes name ("daily" / all seven only when a quote says daily, every day, nightly
             or names all seven); days no quote names -> not stated. A one-off (one date) runs on that date's weekday.
      hours  each time must be stated in the quotes (_hour_on: a small-hours time needs its "am", so a 12-hour slip,
             02:00-06:00 for "2-6pm", is caught); start == end, or end before start unless an evening start runs past
             midnight to at most 05:00 -> no hours.
    A field that fails is set to not stated (never guessed), with a note; the offer itself is kept."""
    from . import discover
    qtext = " ".join(quotes)
    said = discover.days_from_text(qtext)
    daily = bool(_DAILY_RX.search(qtext)) or (said is not None and len(said) == 7)
    hour_text = qtext
    notes, out = [], []
    one_day = None
    if vf and vf == vt:
        one_day = datetime.strptime(vf, "%Y-%m-%d").weekday()
    for w in wins:
        days, st, en = w.get("days"), w.get("start"), w.get("end")
        if one_day is not None:
            if days and days != [one_day]:
                notes.append(f"days {days} -> [{one_day}] (the date's weekday)")
            days = [one_day]
        elif days:
            if len(days) == 7:
                if not daily:
                    notes.append("every day not stated: days not stated")
                    days = None
            elif said is None:
                notes.append(f"days {days} not named in its quotes: not stated")
                days = None
            else:
                keep = sorted(set(days) & set(said))
                if keep != days:
                    notes.append(f"days {days} -> {keep or 'not stated'} (named in its quotes: {said})")
                days = keep or None
        for name, t in (("start", st), ("end", en)):
            if t and not _hour_on(t, hour_text):
                notes.append(f"{name} {t} not stated in its quotes: not stated")
                if name == "start":
                    st = None
                else:
                    en = None
        if st and en and (st == en or (en < st and en != "00:00" and not (st >= "17:00" and en <= "05:00"))):
            notes.append(f"window {st}-{en} is not a window: hours not stated")
            st = en = None
        nw = {"days": days, "start": st, "end": en}
        if days and not st and not en and _all_day_for(days, qtext):
            nw["all_day"] = True
            notes.append(f"days {days} all day (its quotes: all day)")
        out.append(nw)
    _daily_hours(out, qtext, notes)
    return norm_windows(out), notes


# (2026-12-16, NYC outreach review: Crown Alley's "EVERY DAY FROM 4PM - 7PM *(All Day Monday)" was stored as a 4-7pm
# window with no days and a Monday window with no hours, titled "4-7pm, Mon" and served as "Mon 4-7pm") the schema has
# null/null for both "all day" and "not stated", and a model may leave "every day" off the window whose hours it states
_ALL_DAY_W = r"(?:all[- ]day|open (?:to|till|until) close|open-close)"


def _all_day_for(days: list[int], text: str) -> bool:
    """The quotes say the window's days run all day: "all day monday", "mondays all day", "monday: all day". Pure."""
    from . import discover
    j = r"\s*(?:-|–|to|through|thru|&|and|/)\s*"     # (no comma: "all day monday, friday $6 wings" is two clauses)
    for m in re.finditer(rf"{_ALL_DAY_W}\s*(?:on\s+|every\s+)?((?:{_WDN})(?![a-z])(?:{j}(?:{_WDN})(?![a-z]))*)|"
                         rf"((?:{_WDN})(?![a-z])(?:{j}(?:{_WDN})(?![a-z]))*)\s*[:\-–]?\s*{_ALL_DAY_W}", text, re.I):
        named = discover.days_from_text(m.group(1) or m.group(2))
        if named and set(days) <= set(named):
            return True
    return False


_HOURS_W = r"\d{1,2}(?::\d\d)?\s?(?:am|pm)?\s?(?:-|–|to)\s?\d{1,2}(?::\d\d)?\s?(?:am|pm)"


def _daily_hours(out: list[dict], text: str, notes: list[str]) -> None:
    """The one window with hours and no days runs every day when the quotes put "every day" / "daily" right beside
    those hours ("every day from 4pm - 7pm", "4-7pm daily"): days -> all seven. Only when exactly one window has hours
    and no days, and its hours are the ones beside the words. Mutates `out`."""
    cand = [w for w in out if not w["days"] and (w["start"] or w["end"])]
    if len(cand) != 1:
        return
    w = cand[0]
    for m in re.finditer(rf"\b(?:daily|every\s?day|everyday|7 days a week|seven days a week)\s*(?:from\s+|:\s*)?"
                         rf"({_HOURS_W})|({_HOURS_W})\s*(?:,\s*)?(?:daily|every\s?day|everyday|7 days a week)\b",
                         text, re.I):
        span = m.group(1) or m.group(2)
        if (w["start"] and not _hour_on(w["start"], span)) or (w["end"] and not _hour_on(w["end"], span)):
            continue
        w["days"] = list(range(7))
        notes.append("hours beside 'every day': all seven days")
        return


def clean_offer(o: dict, idx: dict) -> tuple[dict | None, str | None]:
    """One model offer -> (normalised offer, None) or (None, why it is dropped). Its quotes are kept only when found
    on the page (quote_on); none found -> dropped. A kind that is not an offer, or no stated term (no price, regular
    price, discount, "free", BOGO in its label, items or quotes) -> dropped. Pure."""
    if not isinstance(o, dict):
        return None, "shape"
    kind = str(o.get("kind") or "")
    if kind in NOT_OFFER_KINDS:
        return None, f"not_offer:{kind}"
    qs = [str(q).strip() for q in o.get("quotes") or [] if isinstance(q, str) and str(q).strip()]
    found = [q for q in qs if quote_on(q, idx)]
    if not found:
        return None, "quote_not_found"
    items = []
    for it in o.get("items") or []:
        if isinstance(it, dict) and str(it.get("name") or "").strip():
            items.append({"name": str(it["name"]).strip()[:60], "price": _num(it.get("price")),
                          "regular_price": _num(it.get("regular_price"))})
    label = re.sub(r"\s+", " ", str(o.get("label") or "")).strip()[:LABEL_MAX + 40]
    said = " ".join([label] + found + [i["name"] for i in items])
    if not (any(i["price"] is not None for i in items) or _TERM.search(said)):
        return None, "no_terms"
    vf, vt = _iso(o.get("valid_from")), _iso(o.get("valid_to"))
    if vf and vt and vt < vf:
        return None, "bad_dates"
    qtext = " ".join(found)
    if not (vf or vt) and _one_off_dates(qtext) and not re.search(r"\bweekly\b|\bevery week\b",
                                                                  " ".join(quote_context(found, idx)), re.I):
        # (review of #81) a one-off: its quotes name a calendar date ("sat nov 29", "12/31") and no weekly words, but
        # the model gave no dates; stored without them it would be served every week. (2026-11-29) A date named as
        # an exception does not count, nor does a weekly heading above the quotes ("weekly specials")
        return None, "undated_one_off"
    wins, notes = check_windows(norm_windows(o.get("windows")), found + quote_context(found, idx), vf, vt)
    out = {"label": label or (items[0]["name"] if items else "Special"), "kind": kind or "other_offer",
           "deal_type": str(o.get("deal_type") or "special"), "items": items, "windows": wins, "window_notes": notes,
           "valid_from": vf, "valid_to": vt,
           "gates": [str(g) for g in o.get("gates") or [] if isinstance(g, str)],
           "conditions": (str(o.get("conditions")).strip()[:200] or None) if o.get("conditions") else None,
           "locations": [str(x).strip() for x in o.get("locations") or [] if isinstance(x, str) and str(x).strip()],
           "quotes": found, "dropped_quotes": len(qs) - len(found)}
    if out["valid_from"] and not out["valid_to"]:
        out["valid_to"] = None
    out["title"] = title_of(out)
    return out, None


def prices_of(o: dict) -> set[float]:
    """The prices an offer (new or stored) states: its items' and its label's / title's. Pure."""
    ps = {round(float(i["price"]), 2) for i in o.get("items") or [] if isinstance(i, dict)
          and isinstance(i.get("price"), (int, float))}
    for s in (o.get("label"), o.get("title")):
        ps |= {round(float(x), 2) for x in re.findall(r"[$£€]\s?(\d+(?:\.\d\d)?)", str(s or ""))}
    return ps


def _key(o: dict) -> tuple:
    return (_fold(o["label"]), tuple(sorted(prices_of(o))),
            tuple((tuple(w["days"] or ()), w["start"], w["end"]) for w in o["windows"]), o.get("valid_from"))


def _same_things(a: dict, b: dict) -> bool:
    """Two offers name the same things: half or more of the smaller side's content words (label and items) shared,
    or either names none. Pure."""
    ca = _content([a.get("label")] + [i.get("name") for i in a.get("items") or []])
    cb = _content([b.get("label")] + [i.get("name") for i in b.get("items") or []])
    if not ca or not cb:
        return True
    return len(ca & cb) / min(len(ca), len(cb)) >= 0.5


def clean_set(got, blocks: list[str]) -> dict:
    """The model's answer(s) -> {offers: [...], dropped: {why: n}}: each offer cleaned (clean_offer), offers listed
    twice (the same label, prices, windows and dates; or a quote of one inside a quote of the other with the same
    prices and windows, as two parts of a long page may both list it) merged. Pure."""
    idx = page_index(blocks)
    offers: list[dict] = []
    dropped: dict[str, int] = {}
    answers = got if isinstance(got, list) else [got]
    for a in answers:
        for o in (a or {}).get("offers") or [] if isinstance(a, dict) else []:
            c, why = clean_offer(o, idx)
            if c is None:
                dropped[why] = dropped.get(why, 0) + 1
                continue
            twin = None
            for x in offers:
                # (review of #81) a listing that states less of the schedule (no days or hours) is a twin too
                # (2026-11-29) ... but only an offer of the same things: two price-less offers under one heading quote
                # ("2-for-1 16oz drinks" and "free nachos with any infinity tower", both quoting "action burger super
                # happy hour! wed-sun 4pm-7pm") or two half-price lines of one weekday ("1/2 off two-handed
                # sandwiches", "1/2 off wine bottles") were merged and the second lost (held-row audit H155, H152)
                if _key(x) == _key(c) or (prices_of(x) == prices_of(c) and _same_things(x, c) and (
                        x["windows"] == c["windows"] or less_specific(x["windows"], c["windows"]) or
                        less_specific(c["windows"], x["windows"])) and any(
                        _fold(a) in _fold(b) or _fold(b) in _fold(a) for a in x["quotes"] for b in c["quotes"])):
                    twin = x
                    break
            if twin is not None:
                if less_specific(twin["windows"], c["windows"]) and twin["windows"] != c["windows"]:
                    twin["windows"], twin["window_notes"] = c["windows"], c.get("window_notes") or []
                    twin["title"] = title_of(twin)
                twin["quotes"] = list(dict.fromkeys(twin["quotes"] + c["quotes"]))
                dropped["listed_twice"] = dropped.get("listed_twice", 0) + 1
                continue
            offers.append(c)
    return {"offers": offers, "dropped": dropped}


# ---- titles from the structured fields
def days_text(days) -> str:
    from . import rolling
    return rolling.days_text(list(days) if days else None)


def window_text(st, en) -> str:
    from . import rolling
    return rolling.window_text(st, en)


def when_text(o: dict) -> str:
    """"Mon-Fri 4-7pm", "Mon-Thu 4-6pm, Fri 2-7pm", "Sat Nov 29 7-10pm", "Fri" (no hours), "" (nothing stated). Pure."""
    ws = o.get("windows") or []
    vf, vt = o.get("valid_from"), o.get("valid_to")
    if vf and vf == vt:
        d = datetime.strptime(vf, "%Y-%m-%d")
        w = ws[0] if ws else {}
        tail = window_text(w.get("start"), w.get("end"))
        return f"{_WD[d.weekday()]} {_MON[d.month - 1]} {d.day}" + (f" {tail}" if tail else "")
    parts = []
    for w in ws:
        dt = days_text(w["days"]) if w.get("days") else ""
        wt = "all day" if w.get("all_day") else window_text(w.get("start"), w.get("end"))
        p = " ".join(x for x in (dt, wt) if x)
        if p:
            parts.append(p)
    out = ", ".join(parts)
    if vt:
        d = datetime.strptime(vt, "%Y-%m-%d")
        out = (out + " " if out else "") + f"through {_MON[d.month - 1]} {d.day}"
    return out


_WDN = r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?\.?"
# a schedule phrase (a range or list of weekdays, "every <weekday>", "daily", "weekdays"): always the fields' to say
_SCHED_RX = re.compile(r"\b(?:from\s+|every\s+|on\s+)?" + _WDN + r"(?:\s*(?:-|–|to|through|thru|&|and|,|/)\s*" + _WDN +
                       r")+|\bevery\s+" + _WDN + r"|\b(?:daily|every\s?day|nightly|weekdays|weekends|weeknights|"
                       r"7 days a week|seven days a week)\b", re.I)
_DAYS_RX = re.compile(r"\b" + _WDN, re.I)    # a bare weekday name: a special's own name when it is the offer's day
_CLOCK_RX = re.compile(r"\b\d{1,2}(?::\d\d)?\s?(?:am|pm)?\s?(?:-|–|to|until|til)\s?\d{1,2}(?::\d\d)?\s?(?:am|pm)\b|"
                       r"\b(?:from|until|til|till|after|before)\s+\d{1,2}(?::\d\d)?\s?(?:am|pm)\b|"
                       r"\b\d{1,2}(?::\d\d)?\s?(?:am|pm)\s?(?:-|–|to)\s?close\b", re.I)


def _tidy(s: str) -> str:
    s = re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", s))
    s = re.sub(r"\(\s*[,;:&-]?\s*\)", " ", s)
    return re.sub(r"\s+([,.;:!])", r"\1", re.sub(r"\s+", " ", s)).strip(" ,;:-&|/")


def label_words(label: str, days: list[int] | None = None) -> str:
    """The label without its clock times and schedule phrases ("Mon-Fri", "every Tuesday", "daily"), which the title
    states from the fields; a bare weekday name stays when it is the offer's own day ("Burger Mondays $8" on a Monday
    offer) and goes when it is not ("Taco Tuesday" stored for Wednesday): a title cannot disagree with its days. Pure."""
    from . import discover
    lab = label or ""
    out = _SCHED_RX.sub(" ", _CLOCK_RX.sub(" ", lab))
    said = discover.days_from_text(out)
    want = sorted(days) if days else []
    if said is not None and not (want and set(said) <= set(want)):
        out = _DAYS_RX.sub(" ", out)
    out = _tidy(out)
    return out if len(re.sub(r"[^a-z]", "", out.lower())) >= 4 else _tidy(lab)


def title_of(o: dict) -> str:
    """"<label>, <when>" from the offer's own fields, at most 110 characters; the label's own day words stay only when
    they are the offer's days (label_words). Pure."""
    from . import rolling
    days = sorted({d for w in o.get("windows") or [] for d in (w.get("days") or [])})
    lab = label_words(o.get("label") or "Special", days) or "Special"
    lab = lab[:1].upper() + lab[1:]
    when = when_text(o)
    tail = f", {when}" if when else ""
    return rolling._cut(lab, 110 - len(tail)) + tail


# ------------------------------------------------------------------------------------------------ stored rows
def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def row_windows(con, d: dict) -> list[dict]:
    """A stored row's schedule as windows: its time_window rows while they match the row (windows.row_sig), else its
    packed days and hours. Days None = every day / not stated. Reads only."""
    from . import windows as W
    ws = []
    if con is not None and d.get("deal_id"):
        try:
            rows = W.load(con, [d["deal_id"]]).get(d["deal_id"]) or []
            full = dict(d)
            if rows and rows[0]["sig"] == W.row_sig(_with_basis(con, full)):
                ws = [{"days": (sorted(w["days"]) if w.get("days") and len(w["days"]) < 7 else None),
                       "start": w.get("start_time"), "end": w.get("end_time")} for w in rows]
        except Exception:  # noqa: BLE001 - the packed fields then
            ws = []
    if not ws:
        days = _jl(d.get("days"))
        days = sorted(days) if isinstance(days, list) and days and len(days) < 7 else None
        ws = [{"days": days, "start": d.get("start_time"), "end": d.get("end_time")}]
    return ws


def _with_basis(con, d: dict) -> dict:
    if "tags" not in d:
        tags: dict = {}
        for dim, v in con.execute("SELECT dim, value FROM tags WHERE deal_id=? AND dim='basis'", (d["deal_id"],)):
            tags.setdefault(dim, []).append(v)
        d["tags"] = tags
    return d


def _items(d: dict) -> list[dict]:
    it = _jl(d.get("items"))
    return it if isinstance(it, list) else []


def page_rows(con, url: str) -> list[dict]:
    """Every venue row that cites `url` (active or not: an expired, rejected or held row of one offer is matched too,
    so it never comes back under a new id), with its quote on that page, its refresh state and any owner decision in
    force. Reads only."""
    from . import overrides
    variants = list(dict.fromkeys([url, url.rstrip("/"), url.rstrip("/") + "/"]))
    q = ",".join("?" * len(variants))
    rows = [dict(r) for r in con.execute(
        f"SELECT d.*, e.url AS r_url, e.quote AS r_quote, r.verdict AS r_verdict, r.how AS r_how, r.misses AS r_misses, "
        f"r.first_miss_at AS r_first_miss, r.last_miss_at AS r_last_miss, r.url AS link_url FROM evidence e "
        f"JOIN deals d USING(deal_id) LEFT JOIN deal_refresh r ON r.deal_id=d.deal_id "
        f"WHERE e.url IN ({q}) AND d.scope='venue' ORDER BY d.deal_id, e.url", variants)]
    try:        # (atlas/scope.py) a venue outside the US: its rows are never matched, revived or written
        abroad = {x[0] for x in con.execute("SELECT venue_id FROM venue_out_of_scope")}
    except Exception:  # noqa: BLE001 - a copy made before the table
        abroad = set()
    seen, out = set(), []
    for r in rows:
        if r["deal_id"] in seen or r.get("venue_id") in abroad:
            continue
        seen.add(r["deal_id"])
        out.append(r)
    force = overrides.in_force(con, [r["deal_id"] for r in out]) if out else {}
    for r in out:
        r["_override"] = (force.get(r["deal_id"]) or {}).get("status")
    # (review of #81) why an inactive row was expired (meta 'rej:<id>'), so a deliberate placement or judgement is
    # never undone by a revive (Vin Sur Vingt: the Broadway record's rows expired as `other_location` for the E 51st
    # St page that record owns by mistake)
    ids = [r["deal_id"] for r in out if r.get("status") != "active"]
    rej = {}
    for i in range(0, len(ids), 500):
        q = ids[i:i + 500]
        rej.update({k[4:]: v for k, v in con.execute(
            f"SELECT k, v FROM meta WHERE k IN ({','.join('?' * len(q))})", [f"rej:{x}" for x in q])})
    for r in out:
        r["_rej"] = rej.get(r["deal_id"])
    from . import one_day       # (2026-12-21) a row dated by its page's heading is compared as the weekday offer a reader
    return [one_day.undated(con, r) for r in out]                       # states, or each re-read would call it changed


REVIVE_REJ = ("refresh_absent", "past_valid_to", "past_end")   # expiries a page stating the offer again undoes
PLACEMENT_REJ = ("other_location", "other_branch_url", "no_owner_page", "not_on_owner_page", "site_elsewhere", "moved")


def _rej_kind(r: dict) -> str | None:
    v = str(r.get("_rej") or "")
    return v.split(":", 1)[0] if v else None


# ------------------------------------------------------------------------------------------------ matching
_STOP = {"with", "and", "the", "for", "our", "all", "any", "from", "only", "every", "each", "your", "happy", "hour",
         "hours", "special", "specials", "deal", "deals", "daily", "night", "nights", "until", "close", "menu"}


def words(s: str | None) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]{3,}", _fold(s)):
        w = w[:-1] if w.endswith("s") and len(w) > 3 else w
        if w not in _STOP:
            out.add(w)
    return out


def _jacc(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def quote_score(new: dict, row: dict) -> float:
    """1.0 when a new quote holds the row's stored quote (or the other way round), else the share of words they have
    in common. Pure."""
    rq = _fold(row.get("r_quote"))
    if not rq:
        return 0.0
    best = 0.0
    rt = _tight(rq)
    for q in new.get("quotes") or []:
        f, t = _fold(q), _tight(q)
        if len(rt) >= 8 and (rt in t or (len(t) >= 12 and t in rt)):
            # (review of #87) the long-block exception of 2026-11-29 (a row's quote inside a block quoted for another
            # offer is not proof, H213) is gone from here: match() already sets aside a quote match between an offer
            # and a row that name nothing in common (_unrelated, which is what H213 was), and in the confirmation A/B
            # the exception held rows whose own offer is quoted as a long block (Santucci's location happy hours, a
            # page the "left" rule no longer recognised; Ramen-san's express lunch, matched by terms and held)
            return 1.0
        best = max(best, _jacc(words(f) | {p for p in re.findall(r"\$\d+(?:\.\d\d)?", f)},
                               words(rq) | {p for p in re.findall(r"\$\d+(?:\.\d\d)?", rq)}))
    return best


def _overlap(a: list[dict], b: list[dict]) -> bool:
    for x in a:
        for y in b:
            dx, dy = set(x.get("days") or range(7)), set(y.get("days") or range(7))
            if dx & dy and (not x.get("start") or not y.get("start") or x["start"] == y["start"]):
                return True
    return False


_DAYWORD = re.compile(r"^(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?$|^(?:daily|"
                      r"weekday|weekend|weeknight|nightly|every|week|seven|available|tonight|today|off|half|price|"
                      r"select|house|free|get|buy|one|two|per|order|plus|cent|cents|start|starting)$")


def _content(text_parts) -> set[str]:
    """The words that say WHAT an offer is (its items and kind), without day, schedule and filler words. Pure."""
    out = set()
    for t in text_parts:
        out |= {w for w in words(t) if not _DAYWORD.match(w) and not re.match(r"^\d", w)}
    return out


_PCT = re.compile(r"(\d{1,2})\s?%\s?off|\bhalf[- ]?(?:off|price)|\b1/2 (?:off|price)|\bbogo\b|buy one,? get one|"
                  r"[$£€]\s?(\d+(?:\.\d\d)?)\s?off\b|\bfree\b", re.I)


def signature(o: dict) -> set:
    """The offer's terms as tokens: its prices, and its discounts ("50%" for half off, "$2 off", "bogo", "free").
    Pure."""
    said = " ".join([str(o.get("label") or ""), str(o.get("title") or "")] +
                    [str(i.get("name") or "") for i in o.get("items") or [] if isinstance(i, dict)])
    sig = {f"${p:g}" for p in prices_of(o)}
    for m in _PCT.finditer(said):
        t = m.group(0).lower()
        if m.group(1):
            sig.add(f"{m.group(1)}%")
        elif "half" in t or "1/2" in t:
            sig.add("50%")
        elif m.group(2):
            sig.add(f"${float(m.group(2)):g} off")
        elif "free" in t:
            sig.add("free")
        else:
            sig.add("bogo")
    # "$2 off" also names the price $2: the price token alone is not a second term
    return {x for x in sig if not (x.startswith("$") and not x.endswith("off") and f"{x} off" in sig)}


def _days_meet(a: list[dict], b: list[dict]) -> bool:
    """Some weekday is in both schedules (a window with no days: every day). Pure."""
    da = set().union(*[set(w.get("days") or range(7)) for w in a]) if a else set(range(7))
    db = set().union(*[set(w.get("days") or range(7)) for w in b]) if b else set(range(7))
    return bool(da & db)


def terms_score(new: dict, row: dict, row_ws: list[dict]) -> float:
    """How alike the structured terms are, for a row whose quote no longer matches (a moved or re-worded offer): the
    share of the smaller side's content words they share (items and kind, no day words), the terms signature (prices
    and discounts) equal or nested, and a small bonus when the schedules overlap (so a Monday row prefers the Monday
    offer of two alike). An offer that moved to another day matches by its items and terms. Pure."""
    rowo = {"items": _items(row), "title": row.get("title")}
    cn = _content([new.get("label")] + [i["name"] for i in new.get("items") or []])
    cr = _content([row.get("title")] + [str(i.get("name") or "") for i in _items(row)])
    share = len(cn & cr) / min(len(cn), len(cr)) if cn and cr else 0.0
    sn, sr = signature(new), signature(rowo)
    sched = _overlap(new.get("windows") or [], row_ws)
    s = 0.0
    if share >= 0.6:
        if sn and sn == sr:
            s = 0.8
        elif sn and sr and (sn <= sr or sr <= sn or sn & sr):
            s = 0.7
        elif not sn and not sr and share >= 0.75 and sched:
            s = 0.7
        elif sn and sr and share >= 0.75 and sched and len(sn) == len(sr):
            # (review of #81) the same items on the same day at another price ("taco tuesday $2.50 tacos" ->
            # "$3 tacos"): the price changed; without this the row was an absence and the offer a new row
            s = 0.7
    elif share >= 0.3 and sched and sn and sr and (sn <= sr or sr <= sn):
        # the same day's offer with its terms nested and some of its items: re-composed ("$2 off nutrl and drafts" ->
        # "$2 off pizzas and cocktails, $1 off drafts, $2 off nutrl"); the schedule bonus below lifts it to the bar
        s = 0.6
    if s and sched:
        s += 0.1
    return round(s, 3)


def _unrelated(o: dict, row: dict) -> bool:
    """An offer and a stored row with no content word in common (both naming some) and no shared term. Pure."""
    cn = _content([o.get("label")] + [i.get("name") for i in o.get("items") or []])
    cr = _content([row.get("title")] + [str(i.get("name") or "") for i in _items(row)])
    if not cn or not cr or cn & cr:
        return False
    return not (signature(o) & signature({"items": _items(row), "title": row.get("title")}))


_GENERIC = {"day", "days", "all", "time", "item", "items", "drink", "drinks", "food", "lunch", "dinner",
            "brunch", "breakfast", "include", "includes", "included", "regular", "new"}


def _things(parts) -> set[str]:
    return {w for w in _content(parts) if w not in _GENERIC}


def dup_of(c: dict, s: dict, sws: list[dict], loose: bool = False) -> bool:
    """The confirmed offer is the offer a served row already carries: the same terms (page_set.same_terms: prices,
    schedule, dates) and the same things (half or more of the smaller side's content words, generic words such as
    "day" aside: "$6 shot of the day" is not "$6 margaritas all day"), or the served row's quote in its lines with the
    same terms signature and the same things. Pure apart from nothing."""
    ct = _things([c.get("label")] + [i.get("name") for i in c.get("items") or []])
    cs = _things([s.get("title")] + [str(i.get("name") or "") for i in _items(s)])
    same_things = bool(ct and cs and len(ct & cs) / min(len(ct), len(cs)) >= 0.5)
    if not same_things:
        return False
    if not same_terms(c, s, sws):
        return True
    pc, ps = prices_of(c), prices_of({"items": _items(s), "title": s.get("title")})
    meet = _days_meet(c.get("windows") or [], sws)
    if pc and pc <= ps and meet:
        return True         # a part of a served row's offer ("$3 beans & rice, Tue" in "$9 tacos and $3 beans & rice")
    if meet and s.get("r_quote") and quote_score(c, s) >= 1.0:
        return True         # the served row's own quote is in its lines (a served row that lost its price to ingest)
    if not loose:
        return False
    sc, ss = signature(c), signature({"items": _items(s), "title": s.get("title")})
    if meet and sc & ss and len(sc & ss) * 2 >= min(len(sc), len(ss)):
        # the same things on a day they share, with half or more of the smaller side's terms in common: the served
        # row is this offer with other details (an extra window, a price more or less); a second served row of it
        # would serve one offer twice with two sets of terms (labelled set: 11 of 71 already-covered rows released)
        return True
    return quote_score(c, s) >= 1.0 and signature(c) == signature({"items": _items(s), "title": s.get("title")}) \
        and _days_meet(c.get("windows") or [], sws)


def things_apart(o: dict, row: dict) -> bool:
    """(B-prime, 2026-11-29) An offer and a stored row naming no thing in common once generic words (day, lunch,
    drink...) are set aside, both naming some: "lunch: 5 piece chicken finger platter $7.99" is not "lunch: small
    plain pizza $7.99", whatever their price and quote overlap. Such a pair is never a match (it made the replay
    unstable: the same answer matched other rows on its second run). Pure."""
    a = _things([o.get("label") or o.get("title")] + [i.get("name") for i in o.get("items") or []])
    b = _things([row.get("title")] + [str(i.get("name") or "") for i in _items(row)])
    return bool(a and b and not a & b)


MATCH_QUOTE = 0.6      # quote_score at or above: the same offer
EMPTY_DOUBT_MIN = 3    # (review of #81) an empty set with this many stored quotes still on the page: held, no clock
MATCH_TERMS = 0.7      # terms_score at or above (with no quote evidence): the same offer


def absorbed(new: dict, row: dict, row_ws: list[dict]) -> bool:
    """(review of #81) The stored offer is one part of a larger new offer on a wider schedule: its terms a strict part
    of the offer's and its stated weekdays a strict part of the offer's (Las Fuentes' "$10 chorizo queso fundido on
    Thursdays" inside the daily 3-5pm happy hour that also lists the queso at $10). Not the same offer: a terms match
    must not rewrite the Thursday special into the happy hour. Pure."""
    sn, sr = signature(new), signature({"items": _items(row), "title": row.get("title")})
    if not sr or not sr < sn:
        return False
    rd = set().union(*[set(w.get("days") or ()) for w in row_ws]) if row_ws else set()
    nws = new.get("windows") or []
    nd = set().union(*[set(w.get("days") or range(7)) for w in nws]) or set(range(7))
    # a row whose days are one of the offer's own windows ("Tue-Fri 3-7pm" of "Mon from 3pm, Tue-Fri 3-7pm") is
    # the same offer under-described, not a part of it
    if any(w.get("days") and set(w["days"]) <= rd for w in nws):
        return False
    return bool(rd) and rd < nd


def match(offers: list[dict], rows: list[dict], row_ws: dict[str, list[dict]],
          prio: dict[str, int] | None = None) -> tuple[dict, dict, dict]:
    """(review of #81: one to one) Each stored row to at most one new offer and each new offer to at most one row:
    active rows before inactive ones, then quote matches before terms matches (never one absorbed into a larger offer,
    absorbed()), then lower `prio` (the caller: active rows linked to this page first), then score; a row takes only
    its own best offer (within 0.05). A row left over is NOT forced onto an offer: it is an absence, unless its best candidate offer
    went to another row and it states the same terms as that offer (an exact copy: returned in `dup`). Returns
    ({deal_id: offer index}, {deal_id: (score, by)}, {deal_id: offer index of the copy}). Pure."""
    prio = prio or {}
    pairs = []
    for i, o in enumerate(offers):
        for r in rows:
            ws = row_ws.get(r["deal_id"]) or []
            qs = quote_score(o, r)
            ts = terms_score(o, r, ws)
            if qs >= MATCH_QUOTE and ADMIT_ON and ts == 0 and _unrelated(o, r):
                # (2026-11-29) the row's quote sits in the offer's lines, but the two name nothing in common and
                # share no term: one line of the page carries two offers ("sunday night halibut fish & chips + kids
                # eat free all night* monday night dad's fried chicken + happy hour all night!"), and the Monday
                # row took the Sunday offer from its own row (held-row audit H213). Not a quote match
                qs = 0.0
            if ADMIT_ON and things_apart(o, r):
                continue
            if qs >= MATCH_QUOTE:
                pairs.append((0, 1.0 + qs + ts / 10, i, r["deal_id"], "quote"))
            elif ts >= MATCH_TERMS:
                pairs.append((1, ts + qs / 100, i, r["deal_id"], "terms"))
            else:
                continue
            if qs < 1.0 and absorbed(o, r, ws):     # (a row whose own quote is inside the offer's lines is it)
                # (review of #81) never a part of a larger offer on a wider schedule, by quote or by terms: the row
                # is an absence (held, then judged), not rewritten into the larger offer (Las Fuentes)
                pairs.pop()
    pairs.sort(key=lambda p: (0 if prio.get(p[3], 0) < 2 else 1, p[0], prio.get(p[3], 0), -p[1], p[2], p[3]))
    got: dict[str, int] = {}
    how: dict[str, tuple] = {}
    taken: set[int] = set()
    cands: dict[str, list[int]] = {}
    best: dict[str, float] = {}
    for kind, sc, i, did, by in pairs:
        best[did] = max(best.get(did, 0.0), sc)
    for kind, sc, i, did, by in pairs:
        cands.setdefault(did, []).append(i)
        if did in got or i in taken:
            continue
        if sc < best[did] - 0.05:
            # a row whose own best offer went to another row is not pushed onto a weaker second choice (a copy of
            # the happy hour rewritten into the page's bucket prices): it is a copy or an absence
            continue
        got[did] = i
        taken.add(i)
        how[did] = (round(sc, 3), by)
    rows_by = {r["deal_id"]: r for r in rows}
    dup: dict[str, int] = {}
    for did, cs in cands.items():
        if did in got:
            continue
        for i in cs:
            if i in taken and not same_terms(offers[i], rows_by[did], row_ws.get(did) or []):
                dup[did] = i
                how[did] = (0.0, "copy")
                break
        else:
            if any(i in taken for i in cs):
                # a candidate offer of this row went to another row and the terms differ: a stale copy of an offer
                # this page holds (the caller never keeps it on a sibling page: the offer is served by that row)
                how[did] = (0.0, "near")
    return got, how, dup


def _ws_key(ws: list[dict]) -> set:
    return {(tuple(w.get("days") or ()), w.get("start"), w.get("end")) for w in ws}


def less_specific(new_ws: list[dict], row_ws: list[dict]) -> bool:
    """(review of #81) The new schedule says less than the stored one and nothing against it: the same number of
    windows, each new window's days and hours either equal to the stored window's or not stated (Perry's page giving
    "Sundays" for a row stored "Sundays from 4pm"). Not a difference: a page that omits the hours does not unsay them,
    and the row is not rewritten to worse terms. Pure."""
    if not new_ws or len(new_ws) != len(row_ws):
        return False
    key = lambda w: (tuple(w.get("days") or ()), w.get("start") or "", w.get("end") or "")  # noqa: E731
    for n, r in zip(sorted(new_ws, key=key), sorted(row_ws, key=key)):
        if n.get("days") and tuple(n["days"]) != tuple(r.get("days") or ()):
            return False
        if n.get("start") and n["start"] != r.get("start"):
            return False
        if n.get("end") and n["end"] != r.get("end"):
            return False
    return True


def same_terms(new: dict, row: dict, row_ws: list[dict]) -> list[str]:
    """What differs between a new offer and the stored row ([] = the same terms): prices, schedule (every window's
    days and hours; stored "every day / not stated" against named days is a difference), dates, and a stored title
    whose own day words disagree with the new days. Pure."""
    from . import discover
    diff = []
    pn, pr = prices_of(new), prices_of({"items": _items(row), "title": row.get("title")})
    if pn != pr:
        diff.append(f"prices {sorted(pr)} -> {sorted(pn)}")
    if _ws_key(new.get("windows") or []) != _ws_key(row_ws) and not less_specific(new.get("windows") or [], row_ws):
        diff.append("schedule " + "; ".join(f"{days_text(w.get('days')) if w.get('days') else 'no days'} "
                                            f"{w.get('start') or '?'}-{w.get('end') or '?'}" for w in row_ws) +
                    " -> " + "; ".join(f"{days_text(w['days']) if w['days'] else 'no days'} "
                                       f"{w['start'] or '?'}-{w['end'] or '?'}" for w in new["windows"]))
    if (new.get("valid_to") or None) != (row.get("valid_to") or None) or \
            (new.get("valid_from") or None) != (row.get("valid_from") or None):
        diff.append(f"dates {row.get('valid_from')}..{row.get('valid_to')} -> {new.get('valid_from')}..{new.get('valid_to')}")
    cn = _content([new.get("label")] + [i["name"] for i in new.get("items") or []])
    ct = _content([row.get("title")])
    if cn and ct and len(cn & ct) / min(len(cn), len(ct)) < 0.4:
        diff.append(f"title names other things: {row.get('title')!r}")
    said = discover.days_from_text(row.get("title") or "")
    nd = sorted({d for w in new.get("windows") or [] for d in (w.get("days") or [])})
    if said is not None and nd and sorted(said) != nd and not (len(nd) == 7 and title_of(new) == row.get("title")):
        # (2026-11-29) a daily offer's own generated title may keep its name's weekday ("Wine Wednesday ..., daily"):
        # not a disagreement when the stored title is exactly the one the offer generates
        diff.append(f"title days {sorted(said)} disagree with {nd}")
    return diff


# ------------------------------------------------------------------------------------------------ deciding
def applies_to(o: dict, venue: dict | None) -> bool:
    """An offer the page limits to some locations applies to a venue whose place words (its branch slug, address,
    area) or name words meet one of them; an offer with no locations applies to every venue citing the page. Pure."""
    if not o.get("locations"):
        return True
    from . import discover
    v = venue or {}
    # (review of #81) a chain's branches share their name words: "Condado Tacos Pittsburgh" met the Columbus record
    # through "condado" / "tacos". The business name's words now count only for a location that is the name alone.
    place = discover.venue_place_words(v)
    name = {w for w in re.findall(r"[a-z]{4,}", _fold(v.get("name")))}
    for loc in o["locations"]:
        lw = set(re.findall(r"[a-z]{4,}", _fold(loc)))
        if lw & place or (lw and lw <= name):
            return True
    return False


def has_terms(r: dict) -> bool:
    """A stored row states a term: a price on an item, or a price / discount / free / BOGO in its title or quote."""
    return any(isinstance(i.get("price"), (int, float)) for i in _items(r) if isinstance(i, dict)) or \
        bool(_TERM.search(" ".join([str(r.get("title") or ""), str(r.get("r_quote") or "")])))


def _here(r: dict, url: str) -> bool:
    """The row's refresh link is this page (or it has none yet): this page's read judges it. Pure."""
    from . import siblings
    return not r.get("link_url") or siblings.canon_url(r["link_url"]) == siblings.canon_url(url)


def _gap_ok(row: dict, now: str, gap_h: float) -> bool:
    last = row.get("r_last_miss") or row.get("r_first_miss")
    if not (row.get("r_misses") or 0) >= 1 or not last:
        return False
    try:
        a = datetime.fromisoformat(now)
        b = datetime.fromisoformat(str(last))
        a = a if a.tzinfo else a.replace(tzinfo=timezone.utc)
        b = b if b.tzinfo else b.replace(tzinfo=timezone.utc)
        return (a - b).total_seconds() >= gap_h * 3600
    except ValueError:
        return False


def _epoch(s) -> float:
    try:
        d = datetime.fromisoformat(str(s))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _still_rule() -> bool:
    from . import still_on_page
    return still_on_page.retire_rule_on()


def offer_hash(o: dict) -> str:
    """A stable hash of an offer's terms and quotes (pure)."""
    k = json.dumps([_fold(o.get("label")), sorted(prices_of(o)), sorted(
        json.dumps([list(w.get("days") or []), w.get("start"), w.get("end")]) for w in o.get("windows") or []),
        o.get("valid_from"), o.get("valid_to"), sorted(_fold(q) for q in o.get("quotes") or [])], default=str)
    return hashlib.sha1(k.encode()).hexdigest()[:16]


def last_rewrite(con, did: str | None) -> str | None:
    """The offer_hash a page-set rewrite last stored on the row (meta 'psrw:<id>'), or None. Reads only."""
    if con is None or not did:
        return None
    try:
        r = con.execute("SELECT v FROM meta WHERE k=?", (f"psrw:{did}",)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    return r[0] if r else None


def new_id(owner: str, url: str, o: dict) -> str:
    """A new offer's id: stable for the same venue, page, label words, prices and schedule. Pure."""
    from . import siblings
    k = json.dumps([owner, siblings.canon_url(url), sorted(words(o["label"])), sorted(prices_of(o)),
                    [[w["days"], w["start"], w["end"]] for w in o["windows"]], o.get("valid_from")])
    return hashlib.sha1(("pageset|" + k).encode()).hexdigest()[:16]


def reconcile(con, url: str, owner: str | None, offers: list[dict], rows: list[dict], now: str,
              venues: dict | None = None, sibling_check=None, gap_h: float | None = None, sibling_terms=None,
              page_idx: dict | None = None, replay: bool = False, replay_since: str | None = None, still_check=None,
              source_check=None) -> list[dict]:
    """The decisions for one page: the new set (`offers`, cleaned) against its stored rows (page_rows). Each decision
    is {action, deal_id?, offer?, why, ...}; actions:
      confirm      a matched row with the same terms (or the page now states less than the row and nothing against it)
      rewrite      a matched row with other terms (diff says which)
      duplicate    an unmatched active row stating exactly the terms of an offer another row of it matched
      new          an offer no stored row matches (the page owner's only)
      absent       a stored active row the set does not hold: held (first page-set absence; the retirement clock starts)
      retire       ... absent again on a page-set read at least gap_h after the first absence: retired
      keep_sibling ... absent again, but a stored page of its own venue read within 7 days has its quote word for word
      hold_sibling ... absent again, but a stored page of its own venue states its price and day terms (other words):
                   held, never retired while that lasts (review of #81)
      relink_source ... absent again, but the row (its stored terms state an offer) cites another watched page of
                   the same site whose text is not in hand or carries its quote (source_check; atlas/source_page.py,
                   2026-12-06): linked there, held, that page asked for a read; never retired from a page that is not
                   its source
      hold_on_page ... absent again, but one of its stored quote lines is still on this page or on a stored page of
                   its venue's own record read within 7 days (still_check; atlas/still_on_page.py rule 1): held as
                   STILL_ON_PAGE_HOW, never retired while the quote stays (ATLAS_RETIRE_ONLY_GONE=0: retired as before)
      held_empty   the set is empty while EMPTY_DOUBT_MIN+ active rows' quotes are still on the page: held, no clock
      owner_kept   a row under an owner decision (never rewritten, retired or collapsed)
      suppressed   a rejected row an offer matches: the offer is not stored again (under its id or a new one)
      revive       an inactive (expired) row an offer matches: back under its own id with the offer's terms
      left         nothing to do: an inactive row nothing matched, a row whose refresh link is another page, a row of
                   another venue record the page's offers say nothing about, a terms-only match on a page several
                   venue records cite (never rewritten: the offer may be another branch's)
    (review of #81) Matching is one to one (match()): a stored row matches at most one offer and an offer at most one
    row of a venue, quote first; a row left over is an absence, never forced onto an offer.
    sibling_check(row) -> dec | None (word for word) and sibling_terms(row) -> {url, why} | None are called for a
    retirement only. replay (2026-11-29, `jobs page-set-replay`): the same saved answer decided again under today's
    rules is not a second page-set read: a row already held stays held (never retired, its clock unchanged), and a row
    held empty is held empty again; (review of #87) it never newly holds a row, nor touches one changed since
    `replay_since` (the answer's time) by another read (_replay_guard). Reads only."""
    from . import refresh
    gap_h = refresh.MISS_GAP_H if gap_h is None else gap_h
    venues = venues or {}
    ws = {r["deal_id"]: row_windows(con, r) for r in rows}
    out: list[dict] = []
    by_venue: dict[str, list[dict]] = {}
    for r in rows:
        by_venue.setdefault(r.get("venue_id") or "", []).append(r)
    multi = len([v for v in by_venue if v]) > 1
    # (review of #81) an empty set from a page that still carries several stored offers word for word is not read as
    # "the page has no offers": those rows are held without starting the retirement clock
    here_active = [r for r in rows if _here(r, url) and r.get("status") == "active" and not r.get("_override")]
    on_page = {r["deal_id"] for r in here_active if page_idx and r.get("r_quote") and quote_on(r["r_quote"], page_idx)
               and has_terms(r)}
    empty_doubt = not offers and len(on_page) >= EMPTY_DOUBT_MIN
    matched_offers: set[int] = set()
    for vid, vrows in sorted(by_venue.items()):
        idx = [i for i, o in enumerate(offers) if applies_to(o, venues.get(vid))]
        excluded = [i for i in range(len(offers)) if i not in idx]
        sub = [offers[i] for i in idx]
        prio = {r["deal_id"]: (0 if _here(r, url) and r.get("status") == "active" else
                               1 if r.get("status") == "active" else 2) for r in vrows}
        got, how, dup = match(sub, vrows, ws, prio)
        keep_of: dict[int, str] = {idx[i]: did for did, i in got.items()}
        for r in vrows:
            did = r["deal_id"]
            m = {"deal_id": did, "venue_id": vid, "title": r.get("title"), "status": r.get("status")}
            if did in got:
                i = idx[got[did]]
                o = offers[i]
                diff = same_terms(o, r, ws[did])
                by = (how.get(did) or (0, ""))[1]
                m.update(offer=i, match=how.get(did), diff=diff)
                if ADMIT_ON and diff and r.get("status") == "active" and _here(r, url) and not r.get("_override") \
                        and swapped(o, r):
                    # (2026-11-29) the offer names other things than the row (labelled rewrites: "Lucky Hour 5-8pm"
                    # matched to "Endless Sunday Brunch $65", "Flo's frittata" to "Flo's salmon"): not a rewrite. The
                    # row is an absence and the offer stays free for a new row (below)
                    out.append(dict(m, action="absent", swapped=True,
                                    why="matched offer names other things (" + "; ".join(diff) + "): a different "
                                        "offer, not a rewrite; held until the next page-set read"))
                    continue
                cross = multi and by == "terms" and any(x.startswith(("schedule", "title days")) for x in diff)
                if (vid == (owner or "") or r.get("status") == "active") and not (cross and vid != (owner or "")):
                    matched_offers.add(i)
                if cross and _here(r, url) and r.get("status") == "active" and not r.get("_override"):
                    # (review of #81, PR #73's case) on a page several venue records cite, a match by terms alone that
                    # moves the row's days may be another branch's offer (Pittsburgh's Wednesday row "replaced" by
                    # Columbus' Monday one): never rewritten; the row is an absence (held, then judged), and the offer
                    # stays free for the branch it belongs to
                    out.append(dict(m, action="absent", why="a page several venue records cite: a terms-only match "
                                                            "that moves its days is not rewritten: " + "; ".join(diff)))
                    continue
                if not _here(r, url):
                    # a row whose refresh link is another page: judged there (its match still means no new row here)
                    out.append(dict(m, action="left", why=f"its refresh link is another page ({r.get('link_url')})"))
                elif r.get("_override"):
                    out.append(dict(m, action="owner_kept", why=f"owner decision {r['_override']}: never rewritten"))
                elif r.get("status") == "rejected":
                    out.append(dict(m, action="suppressed", why="a rejected row: not stored again"))
                elif r.get("status") != "active" and _rej_kind(r) and _rej_kind(r) not in REVIVE_REJ:
                    out.append(dict(m, action="left", why=f"expired deliberately ({_rej_kind(r)}): not revived"))
                elif r.get("status") != "active":
                    if multi and by == "terms" and diff:
                        out.append(dict(m, action="left", why="a page several venue records cite: an inactive row "
                                                              "matched by terms only is not revived"))
                    else:
                        # an expired row of an offer the page states again: back under its own id, with the new terms
                        out.append(dict(m, action="revive", why="; ".join(diff) or "same terms"))
                elif not diff:
                    out.append(dict(m, action="confirm", why="same terms"))
                elif ADMIT_ON and last_rewrite(con, did) == offer_hash(o):
                    # (2026-11-29) the row was already rewritten to exactly this offer; what differs is only what ingest
                    # kept of it (a price the token check dropped, a day list it normalised). Rewriting it again on
                    # every read never converged (a replay of the same answers rewrote 238 of 977 pages' rows again)
                    out.append(dict(m, action="confirm", why="already rewritten to this offer (" + "; ".join(diff) + ")"))
                else:
                    out.append(dict(m, action="rewrite", why="; ".join(diff)))
                continue
            if did in dup:
                i = idx[dup[did]]
                m.update(offer=i, match=how.get(did))
                if r.get("_override"):
                    out.append(dict(m, action="owner_kept", why=f"owner decision {r['_override']}: never collapsed"))
                elif not _here(r, url):
                    out.append(dict(m, action="left", why=f"its refresh link is another page ({r.get('link_url')})"))
                elif r.get("status") == "active" and keep_of.get(i):
                    out.append(dict(m, action="duplicate", keep=keep_of[i],
                                    why=f"states exactly the terms of the offer another stored row ({keep_of[i]}) "
                                        "matched: a copy"))
                else:
                    out.append(dict(m, action="left", why="an inactive copy of a matched offer"))
                continue
            if r.get("_override"):
                out.append(dict(m, action="owner_kept", why=f"owner decision {r['_override']}: never retired"))
                continue
            if not _here(r, url):
                out.append(dict(m, action="left", why=f"its refresh link is another page ({r.get('link_url')})"))
                continue
            if r.get("status") != "active":
                out.append(dict(m, action="left", why="inactive and not in the set"))
                continue
            if any(quote_score(offers[j], r) >= MATCH_QUOTE and not any(
                    applies_to(offers[j], venues.get(v2)) for v2 in by_venue if v2 and v2 != vid) for j in excluded):
                # (review of #81) the page limits the offer holding its quote to locations we cannot place at any
                # venue record citing the page (an alias, a neighbourhood name): not judged here, never held for it
                out.append(dict(m, action="left", why="its quote is in an offer the page limits to locations not "
                                                      "placed at any record citing this page: not judged here"))
                continue
            if vid != (owner or "") and not any(applies_to(o, venues.get(vid)) for o in offers) and offers:
                out.append(dict(m, action="left", why="another venue record; the page's offers are limited to other locations"))
                continue
            if empty_doubt and did in on_page and (r.get("r_how") not in HELD_HOWS or
                                                   (replay and r.get("r_how") == HELD_EMPTY_HOW)):
                # (a second empty answer for a row already held so: an ordinary absence from here, the clock starts)
                out.append(dict(m, action="held_empty", why=f"the set is empty while {len(on_page)} stored offers' "
                                                            "quotes are still on the page: held, no retirement clock"))
                continue
            near = (how.get(did) or (0, ""))[1] == "near"
            if str(r.get("r_how") or "").startswith("sibling") and sibling_check and has_terms(r) and not near:
                # (review of #81) a row kept earlier on a sibling page's quote (not re-pointed there): while that page
                # still carries the quote it stays kept, with no held day in between (it would flap held / kept)
                dec = sibling_check(r)
                if dec:
                    out.append(dict(m, action="keep_sibling", sibling=dec["cand"]["url"], how=dec.get("how"),
                                    why=f"kept earlier on a sibling page; its quote is still on {dec['cand']['url']}",
                                    _dec=dec))
                    continue
            again = str(r.get("r_how") or "") in ABSENT_HOWS and r.get("r_verdict") == "absent"
            if again and replay:
                out.append(dict(m, action="absent", why="replay of the read that held it: still held (no new read)",
                                again=True))
            elif again and _gap_ok(r, now, gap_h):
                # (a row that states no term, a times-only happy hour, is no offer by this module's own rule: a sibling
                # page that repeats its words does not keep it)
                # (review of #81) a stale copy of an offer another row of this page matched is not kept on a sibling
                # page: the offer stays served by that row, and the copy's own terms are the stale ones
                dec = sibling_check(r) if sibling_check and has_terms(r) and not near else None
                # (2026-12-06, atlas/source_page.py) the row's own other cited page of the site, watched, its text not in
                # hand or carrying the row's quote -> linked there, held, that page read (never retired from here)
                src = source_check(r) if source_check is not None and not dec and not near else None
                st = sibling_terms(r) if not dec and not (src and src.get("action") == "relink") and sibling_terms \
                    and has_terms(r) and not near else None
                if src and src.get("action") == "relink":
                    out.append(dict(m, action="relink_source", source=src["url"], ev_url=src.get("ev_url"),
                                    quote=src.get("quote"),
                                    why=f"absent again from {url}, which is not its source: {src['why']}"))
                elif dec:
                    out.append(dict(m, action="keep_sibling", sibling=dec["cand"]["url"], how=dec.get("how"),
                                    why=f"absent again; its quote is on {dec['cand']['url']} ({dec.get('how')})",
                                    _dec=dec))
                elif st:
                    out.append(dict(m, action="hold_sibling", sibling=st["url"],
                                    why=f"absent again; {st['url']} (its own venue's page) states its terms "
                                        f"({st['why']}): held, not retired"))
                elif still_check is not None and _still_rule() and (sp := still_check(r)):
                    # (2026-11-29, atlas/still_on_page.py rule 1) the model left it out twice, but the page did not
                    # drop it: 30 of 145 sampled retirements of 11-29 were priced offers still on the page read
                    out.append(dict(m, action="hold_on_page", sibling=sp["url"],
                                    why=f"absent again, but its quote is still on {sp['url']}: "
                                        f"{str(sp['quote'])[:80]!r}; held, not retired"))
                else:
                    # (2026-11-30) the sibling texts rule 1 searched go with the retirement's record (apply)
                    srch = getattr(still_check, "searched", None) if still_check is not None and _still_rule() else None
                    out.append(dict(m, action="retire", why="not among the page's offers on two page-set reads "
                                                            f"({str(r.get('r_last_miss') or '?')[:16]} and {now[:16]})",
                                    _searched=srch(r) if srch else [],
                                    reread_source=src["url"] if src and src.get("action") == "reread" else None))
            elif again:
                out.append(dict(m, action="absent", why="absent again too soon after the first absence: still held",
                                again=True))
            else:
                out.append(dict(m, action="absent", why="not among the page's offers: held until the next page-set read"))
    # (review of #81) a new row goes to the page owner only when the owner is plausibly the page's venue: no row of the
    # owner on this page was expired for belonging to another location, and when other records hold active rows of the
    # page, the owner holds one too (else the page is another branch's page owned by mistake: no new row at all)
    owner_rows = [r for r in rows if (r.get("venue_id") or "") == (owner or "")]
    placed_elsewhere = any(_rej_kind(r) in PLACEMENT_REJ for r in owner_rows)
    others_active = any(r.get("status") == "active" and (r.get("venue_id") or "") != (owner or "") for r in rows)
    owner_active = any(r.get("status") == "active" for r in owner_rows)
    for i, o in enumerate(offers):
        if i in matched_offers:
            continue
        if not owner:
            out.append({"action": "left", "offer": i, "why": "the page has no owner venue: no new row"})
            continue
        if placed_elsewhere or (others_active and not owner_active):
            out.append({"action": "left", "offer": i, "why": "the page's owner record does not look like the page's "
                                                             "venue (its rows here were placed at another location, or "
                                                             "only other records hold rows here): no new row"})
            continue
        if not applies_to(o, venues.get(owner)):
            out.append({"action": "left", "offer": i, "why": "limited to other locations"})
            continue
        if ADMIT_ON:
            # (B-prime) an active row of the owner on this page already carries this offer (served or held): never a
            # second row. Served or being confirmed -> folded into it; a row this read was about to hold as absent ->
            # it is this offer's row after all (the matcher's one-to-one pass gave it nothing): confirmed or rewritten
            # to it. Held for another reason -> folded too (a later read that frees the row serves it; storing a copy
            # now made the replay add a row on its second run)
            # (review of #87) ... a row that keeps its terms through this read only: a row this read rewrites (or
            # revives) to ANOTHER offer, retires, collapses as a copy or holds on a sibling page no longer carries
            # this one (Hubbard Grille: the $6 drinks folded into the row being rewritten to the $6 appetizers, and
            # the drinks were lost)
            dec_of = {x.get("deal_id"): x for x in out if x.get("deal_id")}

            def keeps(r):
                d = dec_of.get(r["deal_id"]) or {}
                return d.get("action") in ("confirm", "left", "keep_sibling") or (
                    d.get("action") == "absent" and _here(r, url))
            twin = next((r for r in owner_rows if r.get("status") == "active" and not r.get("_override") and
                         keeps(r) and not things_apart(o, r) and dup_of(o, r, ws[r["deal_id"]])), None)
            if twin is not None:
                tdec = next((x for x in out if x.get("deal_id") == twin["deal_id"]), None)
                if tdec is not None and tdec.get("action") == "absent" and _here(twin, url):
                    diff = same_terms(o, twin, ws[twin["deal_id"]])
                    tdec.update(action="rewrite" if diff else "confirm", offer=i, diff=diff, match=(0.0, "fold"),
                                why=("; ".join(diff) if diff else "same terms") + " (the unmatched offer is this row's)")
                    tdec.pop("again", None)
                    continue
                out.append({"action": "left", "offer": i, "folded_into": twin["deal_id"],
                            "why": f"row {twin['deal_id']} carries this offer: folded, no new row"})
                continue
        out.append({"action": "new", "offer": i, "venue_id": owner, "deal_id": new_id(owner, url, o),
                    "why": "no stored row of this offer"})
    if replay:
        _replay_guard(con, url, rows, out, replay_since, offers, ws)
    return out


def _replay_guard(con, url: str, rows: list[dict], out: list[dict], since: str | None, offers: list[dict] | None = None,
                  ws: dict | None = None) -> None:
    """(review of #87) What a replay of an older answer must not do, applied to reconcile's decisions in place:
      - newly hold a row (a first absence, a swapped match, an empty-set hold of a row no page-set read holds): the
        replay recovers offers; a row it would newly hold is served now because a later read (often another URL of
        the same page: izakayanomad.com held a happy hour that www.izakayanomad.com/ rewrote ten minutes later) or
        the original read decided so. Left as it is.
      - touch a row another page's read (or any other writer) changed after the answer was saved (`since`, the
        answer's "at"): its newer decision stands. Left as it is (a confirm would overwrite its windows, a rewrite
        would undo it).
    Writes nothing."""
    by_id = {r["deal_id"]: r for r in rows}
    keys = {f"{SOURCE}:{u[:80]}" for u in (url, url.rstrip("/"), url.rstrip("/") + "/")}
    newer: set[str] = set()
    ids = list(by_id)
    if since and ids:
        for i in range(0, len(ids), 400):
            q = ids[i:i + 400]
            for did, src in con.execute(f"SELECT old_deal_id, source FROM deal_change WHERE old_deal_id IN "
                                        f"({','.join('?' * len(q))}) AND at > ?", q + [since]):
                if src not in keys:
                    newer.add(did)
    for d in out:
        did = d.get("deal_id")
        r = by_id.get(did)
        if r is None or d.get("action") in ("left", "owner_kept", "suppressed"):
            continue
        if did in newer:
            d.update(action="left", replay_kept=True,
                     why="replay: changed since this answer by another read; its newer decision stands")
            d.pop("again", None)
        elif d.get("action") in ("absent", "held_empty") and not d.get("again") and r.get("status") == "active" and \
                not (r.get("r_how") in HELD_HOWS and r.get("r_verdict") == "absent"):
            d.update(action="left", replay_kept=True,
                     why="replay: a row no page-set read holds is never newly held by a replay")
    # ... and a new row is not added beside a row kept so when the new offer is that row's (the strict fold test,
    # dup_of): "happy hour snacks, Mon-Fri 4-6pm" kept, and the same offer stored again under a new id
    kept = [by_id[d["deal_id"]] for d in out if d.get("replay_kept") and by_id.get(d.get("deal_id"), {}).get("status")
            == "active"]
    if kept and offers is not None:
        for d in out:
            if d.get("action") != "new":
                continue
            oi = d["offer"]
            o = offers[oi]
            twin = next((r for r in kept if (r.get("venue_id") or "") == (d.get("venue_id") or "") and
                         not things_apart(o, r) and dup_of(o, r, (ws or {}).get(r["deal_id"]) or [])), None)
            if twin is not None:
                d.clear()
                d.update(action="left", offer=oi, folded_into=twin["deal_id"], replay_kept=True,
                         why=f"replay: row {twin['deal_id']} (kept) carries this offer: folded, no new row")


# ------------------------------------------------------------------------------------------------ admitting
# (2026-11-29, docs/DECISIONS.md "Recovering held and refused page-set offers") ingest's discount-basis rules
# (discover.discount_basis) were written for snippets an agent or a sweep brought back. On the page-set path they
# turned away real offers the whole-page read proposed: a blind read of 80 refused new offers found "menu price"
# refusals real 15 times in 22, and of 60 refused rewrites the proposed terms right 47 times. The rule below admits a
# page-set offer that ingest refused ONLY for want of a discount signal (or because its facts were not found by the
# snippet confirmer) when the offer's OWN quote lines (word for word on the page) carry one of these:
#   dated     a stated end date still ahead (or a one-off on a future date) that its quotes or headings name
#   saving    a stated saving: a regular price above the offer price, "% off", "$N off", "save", half price, BOGO,
#             "for less", or a free / complimentary item tied to a purchase
#   window    named weekdays (not every day) with both a start and an end hour, each checked against its quotes
#   happy_hour  a priced item under a "happy hour" line or heading (a priced happy hour is an offer by definition)
# A "specials" / "deals" heading or a bundle price alone is NOT enough: in the labelled set it marked real offers and
# menu lines about equally ("*deals and specials* haft time 2 lg cheese pies and 2l soda $49.95", "combo specials served
# all day", "special #1 super cheese burger ... $16.75"). The policy exclusions stay exactly as they are (sign-up,
# newsletter, birthday, points, gift cards, catering, parking, delivery, personalised or members-only offers: ingest's
# junk_reason; chain offers: the chain table; expired) and so does "trivial" (a saving under 10%).
ADMIT_REASONS = ("menu_price", "no_discount_signal", "standing_combo", "standing_menu", "untrusted")
ADMIT_ON = _switch("ATLAS_PAGE_SET_ADMIT")     # "0": the rules of #81 (for an A/B)


def _set_env(name: str, default: str) -> set[str]:
    return {x.strip() for x in os.environ.get(name, default).split(",") if x.strip()}


# (2026-11-29, blind A/B of PR #87, docs/DECISIONS.md "B-prime") what the blind read showed works is on by default;
# what lowered served-row accuracy is off, behind these switches (each documented in docs/ATLAS.md):
# - the signals a NEW offer refused for want of a discount signal may be admitted on. Default none (review of #87):
#   "window" (a recurring weekday window with stated hours and no dates) was 3 of 3 correct on the first A/B but 8 of
#   15 on the fresh confirmation (standing brunch / lunch / prix-fixe prices and private-event packages with days and
#   hours: 5 not deals, 2 wrong terms), 11 of 18 together; "dated" (holiday / event prix-fixe menus: 3 of 15),
#   "saving" (3 of 6), "happy_hour" (4 of 10) were off the 88% bar
NEW_SIGNALS = _set_env("ATLAS_PAGE_SET_NEW_SIGNALS", "")
# - the ingest refusals a page-set REWRITE of a stored row may lift. Default "chain" (21 of 21 correct); "basis"
#   (menu price, no discount signal, standing combo...: 10 of 15) and "trust" (snippet confirmer: 6 of 9) are off
REWRITE_LIFT = _set_env("ATLAS_PAGE_SET_REWRITE_LIFT", "chain")
# (a free item tied to a purchase is NOT a saving here: on the design part it marked a stale seasonal post, and a
# freebie with a purchase is already admitted by ingest's own free_with_purchase rule when it is one)
_SAVING_RX = re.compile(r"\d\s?%\s?off\b|\b\d{1,2}\s?% (?:discount|savings?)\b|[$£€]\s?\d+(?:\.\d\d)?\s?off\b|"
                        r"\bsave\b|\bsavings?\b|\bhalf[- ]?(?:off|price|priced)\b|\b1/2 (?:off|price)\b|\bbogo\b|"
                        r"\bbuy (?:one|1|any)\b.{0,40}\bget\b|\b(?:2|two)[- ]for[- ](?:1|one)\b|\bfor less\b|"
                        r"\bwas [$£€]?\s?\d.{0,30}\bnow\b|\breg(?:\.|ularly)? [$£€]?\s?\d", re.I)
_HH_RX = re.compile(r"\bhappy\s?hours?\b", re.I)
_DATE_WORD_RX = re.compile(r"\b" + _MONTHS + r"\.?\b|"
                           r"\b(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])\b|\b(?:new year'?s|christmas|thanksgiving|"
                           r"hanukkah|valentine'?s|easter|halloween|restaurant week)\b", re.I)


def _hh_above(quotes: list[str], idx: dict | None, reach: int = 4) -> bool:
    """A "happy hour" line in the quote's own block or in the few blocks just above it, up to and including the
    nearest heading (a section's name): the heading the offer sits under, not one carried down from an earlier part
    of the page (page_index's headings stay in force until the next offer heading, which a menu may never have).
    Pure."""
    bf = (idx or {}).get("bfold") or []
    for q in quotes:
        f = _fold(q)
        for i, b in enumerate(bf):
            if f and f in b:
                pos = b.find(f)
                if _HH_RX.search(b[max(0, pos - 100):pos + min(len(f), 120)]):
                    return True             # in its own block: just before it or in it (a long block elsewhere: no)
                for j in range(i - 1, max(-1, i - reach - 1), -1):
                    if len(bf[j]) <= 120 and _HH_RX.search(bf[j]):
                        return True         # a short line just above: the heading it sits under
                    if _is_heading(bf[j]) or len(bf[j]) > 400:
                        break
                break
    return False


def offer_evidence(o: dict, idx: dict | None, today: str) -> list[str]:
    """(2026-11-29) The offer's own evidence that it is an offer rather than a menu line: any of 'dated', 'saving',
    'window' (see above). `idx` is the page's page_index (for the headings above the quotes); [] when none. Pure."""
    quotes = list(o.get("quotes") or [])
    qtext = " ".join(quotes)
    heads = " ".join(quote_context(quotes, idx)) if idx else ""
    out = []
    vt, vf = o.get("valid_to"), o.get("valid_from")
    if vt and vt >= today and _DATE_WORD_RX.search(f"{qtext} {heads}"):
        out.append("dated")
    elif vf and vf == vt and vf >= today and _DATE_WORD_RX.search(f"{qtext} {heads}"):
        out.append("dated")
    items = o.get("items") or []
    if any(isinstance(i.get("price"), (int, float)) and isinstance(i.get("regular_price"), (int, float)) and
           i["regular_price"] > i["price"] for i in items) or _SAVING_RX.search(qtext):
        out.append("saving")
    for w in o.get("windows") or []:
        if w.get("days") and len(w["days"]) < 7 and w.get("start") and w.get("end"):
            out.append("window")
            break
    ps = [f"{float(i['price']):g}" for i in items if isinstance(i.get("price"), (int, float)) and i["price"] > 0]
    if ps and (_hh_above(quotes, idx) or any(re.search(r"happy\s?hours?\b.{0,80}?(?<![\d.])(?:" + "|".join(
            re.escape(p) for p in ps) + r")(?![\d]|\s?(?:am|pm)\b)", q, re.I) for q in quotes)):
        # a priced happy hour is an offer by definition (QUESTIONS.md): "happy hour" in a heading above the quotes, or
        # one of the offer's own prices after it in the same quote line (a block that mentions it elsewhere: no)
        out.append("happy_hour")
    return out


def prices_in_quotes(o: dict) -> bool:
    """Every item price of the offer stands in its own quotes as a number (5 for "$5" / "5.00", never inside "25"),
    and a free item says free / complimentary / no charge there. Pure."""
    q = " ".join(o.get("quotes") or []).lower()
    for i in o.get("items") or []:
        p = i.get("price")
        if not isinstance(p, (int, float)):
            continue
        if p == 0:
            if not re.search(r"\bfree\b|\bcomplimentary\b|\bno (?:charge|cost|corkage|fee)\b|\bon (?:us|the house)\b|"
                             r"\bbogo\b|\bget (?:one|1|another|a second)\b", q):
                return False
            continue
        n = f"{p:.2f}"
        whole = n[:-3]
        cents = n[-2:]
        alts = [re.escape(n)] + ([rf"{whole}(?:\.00?)?"] if cents == "00" else
                                 [rf"{whole}\s?\.\s?{cents}"] + ([rf"{whole}\s?\.\s?{cents[0]}"] if cents[1] == "0" else []))
        if not re.search(r"(?<![\d.,])(?:" + "|".join(alts) + r")(?![\d])", q.replace(" . ", ".")):
            from . import verify
            # (2026-12-04, ATLAS_CENT_PRICES) "99 cent wings", "25¢", "$.75", "1$ wings" state the price too
            if not (verify.cent_prices_on() and any(re.search(a, q) for a in verify.cent_alts(float(p)))):
                return False
    return True


def swapped(o: dict, row: dict) -> bool:
    """(2026-11-29) The matched offer names other things than the stored row: no content word in common between the
    offer's label and items and the row's title and items, and neither quote inside the other ("Lucky Hour 5-8pm
    chef-driven bites" matched to "Endless Sunday Brunch $65"; "Flo's frittata on game days" to "Flo's salmon
    $22.99" shares only the name). Such a match is a different offer: the row is an absence and the offer a new
    row, never a rewrite. Pure."""
    rq = _tight(row.get("r_quote"))
    if rq and any(rq in _tight(q) and len(_tight(q)) <= 2 * len(rq) + 40 for q in o.get("quotes") or []):
        return False        # its own quote line holds the row's quote (a long block that holds it too: not this)
    sr = signature({"items": _items(row), "title": row.get("title")})
    if sr and sr == signature(o):
        return False        # the same terms ("half-price appetizers" both): the same offer worded otherwise
    cn = _content([o.get("label")] + [i.get("name") for i in o.get("items") or []])
    cr = _content([row.get("title")] + [str(i.get("name") or "") for i in _items(row)])
    if not cn or not cr:
        return False
    common = cn & cr
    return len(common) / min(len(cn), len(cr)) < 0.34


def loses_terms(o: dict, row: dict, row_ws: list[dict], today: str) -> list[str]:
    """(2026-11-29) What a proposed rewrite would drop that the stored row states and the page does not unsay: named
    weekdays, a start or end hour, or an end date still ahead. In the labelled rewrites these proposals were the
    wrong side (Tuesday's "$4 all beers" proposed with no day; a "chef's special until 11/30" proposed with no end
    date). The row is then not rewritten (it stays held until the next read). Pure."""
    out = []
    rd = {d for w in row_ws for d in (w.get("days") or [])}
    nd_unstated = any(not w.get("days") for w in o.get("windows") or [])
    if rd and len(rd) < 7 and nd_unstated:
        out.append("days")
    if any(w.get("start") for w in row_ws) and not any(w.get("start") for w in o.get("windows") or []):
        out.append("start hour")
    if any(w.get("end") for w in row_ws) and not any(w.get("end") for w in o.get("windows") or []):
        out.append("end hour")
    vt = row.get("valid_to")
    if vt and str(vt)[:10] >= today and not o.get("valid_to"):
        out.append("end date")
    return out


POLICY_REFUSALS = ("not_a_deal", "trivial", "upsell", "included_with_meal", "said_not_a_deal", "other_venue", "other_branch", "no_venue", "unsafe", "spam", "junk",
                   "other_country", "no_evidence", "invalid", "ended_or_uncertain")


def refusal_kind(why: str | None) -> str:
    """The deciding ingest refusal of an outcome string ("no_basis=1,no_basis:menu_price=1" -> "menu_price",
    "chain=1" -> "chain", "not_a_deal=1,not_a_deal:birthday=1" -> "not_a_deal"). Pure."""
    parts = [x.split("=")[0] for x in str(why or "").split(",") if x]
    for x in parts:
        if x.startswith("no_basis:"):
            return x.split(":", 1)[1]
    for x in parts:
        if x.startswith("not_a_deal"):
            return "not_a_deal"
    return parts[0] if parts else ""


_MONTH_NAMES = ("jan(?:uary)?", "feb(?:ruary)?", "mar(?:ch)?", "apr(?:il)?", "may", "june?", "july?", "aug(?:ust)?",
                "sept?(?:ember)?", "oct(?:ober)?", "nov(?:ember)?", "dec(?:ember)?")


def date_quoted(iso: str, texts: list[str]) -> bool:
    """(review of #87) The date `iso` (YYYY-MM-DD) is written in one of `texts`: "nov 28", "november 23-28",
    "28 november", "11/28", "11-28-2026", "2026-11-28". Pure."""
    try:
        y, m, d = (int(x) for x in str(iso)[:10].split("-"))
    except ValueError:
        return False
    mon = _MONTH_NAMES[m - 1] if 1 <= m <= 12 else None
    if mon is None:
        return False
    rxs = [rf"\b{mon}\.?\s*(?:\d{{1,2}}(?:st|nd|rd|th)?\s*(?:-|–|to|through|thru|until)\s*)?0?{d}(?:st|nd|rd|th)?\b",
           rf"\b0?{d}(?:st|nd|rd|th)?\s+(?:of\s+)?{mon}\b",
           rf"(?<![\d/.$])0?{m}\s?[/.-]\s?0?{d}(?![\d])",
           rf"\b{y:04d}-{m:02d}-{d:02d}\b"]
    import calendar
    if d == calendar.monthrange(y, m)[1]:
        rxs.append(rf"\b{mon}\.?,?\s+(?:of\s+)?(?:{y:04d}|'{y % 100:02d})\b")     # "october 2026 lunch specials"
    nov1 = date(y, 11, 1).weekday()
    thanksgiving = (11, 1 + (3 - nov1) % 7 + 21)
    for (hm, hd), rx in (((12, 31), r"new year'?s eve|\bnye\b"), ((1, 1), r"new year'?s day"),
                         ((12, 24), r"christmas eve"), ((12, 25), r"christmas(?! eve)"), ((10, 31), r"halloween"),
                         ((2, 14), r"valentine'?s"), ((3, 17), r"st\.? patrick'?s|saint patrick'?s"),
                         ((5, 5), r"cinco de mayo"), ((2, 22), r"national margarita day"),
                         ((7, 4), r"july 4(?:th)?|fourth of july|independence day"), (thanksgiving, r"thanksgiving")):
        if (m, d) == (hm, hd):
            rxs.append(rx)
    t = " ".join(str(x) for x in texts or [] if x)
    return any(re.search(rx, t, re.I) for rx in rxs)


_PLURAL_DAYS = re.compile(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)days\b|\bevery\b|\bweekly\b|\bnightly\b|\bdaily\b",
                          re.I)
RECENT_INSTANCE_D = 45


def recent_instance(o: dict, row: dict, row_ws: list[dict], today: str) -> bool:
    """(review of #87) The page dates ONE week's showing of an offer the row stores as recurring: a weekly special's
    event listing ("wednesday trivia - $5 select beers ... nov 25 2026", "$6 espresso martini night november 24",
    a "philly happy hour" event page for one week). The row is recurring when it has no end date, no calendar date in
    its title, and weekdays (or "every" / "weekly" / a plural weekday in its title); the offer's dates span at most a
    week, ended less than RECENT_INSTANCE_D days ago. Such a past date says nothing about the next week: no expiry.
    A month or a season ending ("through oct 31", "ends at thanksgiving") and an instance long past (a 2022 event
    listing) still expire. Pure."""
    vf, vt = o.get("valid_from"), o.get("valid_to")
    if not (vf and vt) or row.get("valid_to"):
        return False
    try:
        span = (date.fromisoformat(vt[:10]) - date.fromisoformat(vf[:10])).days
        age = (date.fromisoformat(today[:10]) - date.fromisoformat(vt[:10])).days
    except ValueError:
        return False
    if span > 6 or age > RECENT_INSTANCE_D:
        return False
    title = str(row.get("title") or "")
    if _DATE_RX.search(title):
        return False
    days = {d for w in row_ws or [] for d in (w.get("days") or [])}
    return bool((days and len(days) < 7) or _PLURAL_DAYS.search(title))


def rewrite_rule(o: dict, row: dict, row_ws: list[dict], idx: dict | None, today: str, refused: str | None = None,
                 need_evidence: bool = False) -> dict:
    """(2026-11-29) What to do with a matched row whose new terms ingest's own rules refused (`refused`: the outcome
    string or its kind; None: judged before ingest). Returns {action, why}:
      split    the offer names other things than the row (swapped): the row is an absence, the offer a new row
      expire   the page now dates the offer in the past: the row is expired (past_valid_to; revivable)
      refuse   kept held as before: a policy refusal, terms the proposal would lose (loses_terms), or a price not in
               its own quotes
      rewrite  applied: quotes word for word on the page (clean_offer), fields checked against them (check_windows),
               prices in its quotes; ingest's discount-basis / snippet-trust / chain refusals do not hold it, since
               the row was admitted before and the page now states these terms
    Pure."""
    kind = refusal_kind(refused if "=" in str(refused or "") else f"{refused}=1") if refused else ""
    if swapped(o, row):
        return {"action": "split", "why": "the offer names other things than the row: a new row and an absence"}
    vt = o.get("valid_to")
    if vt and vt < today and date_quoted(vt, list(o.get("quotes") or []) + (quote_context(o.get("quotes") or [], idx)
                                                                            if idx else [])) and \
            not recent_instance(o, row, row_ws, today):
        # (review of #87) only on an end date its own lines (or the headings above them) state, as a date, a month
        # with its year or a holiday's name: a date the model supplied that the page does not state is not a reason to
        # expire a stored row; nor is one past week's showing of a weekly offer (recent_instance). Such a proposal
        # goes to ingest like any other (which refuses it as over), and the row stays as it was
        return {"action": "expire", "why": f"the page dates the offer to {vt}: over"}
    if kind in POLICY_REFUSALS or kind == "expired" and not vt:
        return {"action": "refuse", "why": f"ingest: {kind}"}
    lost = loses_terms(o, row, row_ws, today)
    if lost:
        return {"action": "refuse", "why": "the proposal drops the row's " + ", ".join(lost)}
    if not prices_in_quotes(o):
        return {"action": "refuse", "why": "a price not in its own quotes"}
    if need_evidence and kind in ("menu_price", "no_discount_signal", "standing_combo", "standing_menu") and \
            not offer_evidence(o, idx, today):
        return {"action": "refuse", "why": f"ingest: {kind}, and no evidence in its quotes"}
    return {"action": "rewrite", "why": f"page-set terms checked against the page (ingest: {kind or 'none'})"}


def admit_of(o: dict, idx: dict | None, today: str, *, rewrite: bool = False) -> dict | None:
    """What a page-set row carries to ingest (raw '_ps_admit', honoured only on key 'pageset:'): the offer's evidence
    and whether it is a rewrite of a stored row. None when it has neither evidence nor is a checked rewrite: ingest's
    own rules then decide alone. A rewrite (a stored, already admitted row whose page now states other terms) needs
    no new evidence of being an offer, but its prices must stand in its own quotes (prices_in_quotes). Pure."""
    ev = offer_evidence(o, idx, today)
    ok_prices = prices_in_quotes(o)
    if rewrite and ok_prices:
        return {"rewrite": True, "evidence": ev, "lift": sorted(REWRITE_LIFT)}
    # (B-prime) only the signals NEW_SIGNALS names admit a new offer; "window" counts only for an offer with no dates
    # (a recurring weekday special, not a holiday / event menu on one date)
    use = [e for e in ev if e in NEW_SIGNALS and not (e == "window" and (o.get("valid_from") or o.get("valid_to")))]
    if use and ok_prices:
        return {"rewrite": False, "evidence": use}
    return None


# ------------------------------------------------------------------------------------------------ writing
def fixed_of(o: dict) -> dict:
    """The packed schedule a row of this offer stores (the per-day windows go to time_window): every window's days
    together (None when any window states none, or all seven), the first window's hours, the offer's dates; and
    days_unstated when the page states no days for it. Pure."""
    ws = o["windows"]
    alld = sorted({d for w in ws for d in (w["days"] or [])})
    unstated = any(not w["days"] for w in ws)
    days = None if unstated or len(alld) == 7 else alld
    return {"days": days, "start_time": ws[0]["start"], "end_time": ws[0]["end"], "valid_from": o.get("valid_from"),
            "valid_to": o.get("valid_to"), "days_unstated": unstated}


def evidence_quote(o: dict) -> str:
    """The stored quote: the offer's quote line that states a price or discount (the longest such, cut to 160
    characters, still a run of the page's own words), else its first. Pure."""
    from . import rolling
    qs = sorted(o["quotes"], key=lambda q: (0 if _TERM.search(q) else 1, -len(q)))
    return rolling._cut(qs[0], QUOTE_MAX) if qs else ""


def raw_row(venue: dict, url: str, o: dict, did: str) -> dict:
    """One offer in discover's extraction-row shape, its schedule fixed (ingest keeps these days, hours and dates:
    discover.fixed_of, key 'pageset:') and its id fixed."""
    fixed = fixed_of(o)
    summary = o["title"] + (f" ({o['conditions']})" if o.get("conditions") else "")
    return {"venue_name": venue.get("name"), "address": venue.get("addr") or "", "venue_website": venue.get("website"),
            "named_location": None, "named_venue": None, "title": o["title"], "summary": summary[:240],
            "items": [dict(i) for i in o.get("items") or []], "deal_type": o.get("deal_type") or "special",
            "dayparts": [], "categories": [], "when_quote": None, "gates": list(o.get("gates") or []), "code": None,
            "channel": "in_store", "condition": o.get("conditions"), "ended_or_uncertain": False, "prev_ref": None,
            "evidence": [{"url": url, "kind": "venue_site", "quote": evidence_quote(o), "source_date": None}],
            "_venue_id": venue["venue_id"], "_pin_venue": True, "_from_page": True, "_extractor": EXTRACTOR,
            "_fixed": fixed, "_fixed_id": did, **{k: v for k, v in fixed.items() if k != "days_unstated"}}


def write_schedule(con, did: str, o: dict) -> int:
    """The offer's windows straight into time_window, one row per window (source 'text', source_text
    'page_set: <quote>'), under the stored row's current signature, so search reads them while the row is unchanged
    and windows.write_windows keeps them (a later write of the row by any other path changes its signature and its
    windows are derived again). Returns the number written. Writes; the caller commits."""
    from . import windows as W
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    if r is None:
        return 0
    d = W._with_tags(con, [dict(r)])[0]
    sig = W.row_sig(d)
    unstated = any(not w["days"] for w in o["windows"])
    q = f"{SCHEDULE_MARK}: {evidence_quote(o)}"[:160]
    wins = []
    for n, w in enumerate(o["windows"][:W.MAX_WINDOWS]):
        days = w["days"] if w["days"] and len(w["days"]) < 7 else None
        basis = "stated" if days else ("daily" if w["days"] else "unstated")
        st, en = w["start"], w["end"]
        hb = "stated" if st and en else "start_only" if st else "end_only" if en else \
            "all_day" if w.get("all_day") else "unstated"
        cross = 1 if st and en and en != "00:00" and en < st else 0
        wins.append({"deal_id": did, "ord": n, "days": days, "days_basis": basis, "start_time": st, "end_time": en,
                     "hours_basis": hb, "crosses_midnight": cross, "source": "text", "source_text": q, "sig": sig})
    if unstated and len(wins) == 1 and not wins[0]["start_time"] and not wins[0]["end_time"]:
        wins[0]["hours_basis"] = "unstated"
    W._store(con, did, wins)
    return len(wins)


def apply(con, url: str, owner: str | None, offers: list[dict], decisions: list[dict], *, raw: str | None,
          page_text: str | None, page_hash: str | None, now: str, today: str, res: dict, rep=None, tiers=None,
          rows: list[dict] | None = None, replay: bool = False, extractor: str | None = None) -> dict:
    """Carry out reconcile's decisions. Writes (ingest commits; the caller commits the rest). Returns counts and the
    ids each decision ended on ({counts: {...}, results: [decision + outcome]}). extractor (2026-12-08,
    atlas/unit_read.py): the reader a new row is recorded under instead of EXTRACTOR (the unit reader writes through
    here with `new` decisions only)."""
    import time as _time
    from .. import livefetch as lf
    from . import discover, refresh, writer
    from . import tiers as _tiers
    tiers = tiers or _tiers
    counts: dict[str, int] = {}
    rows_by = {r["deal_id"]: r for r in rows or []}
    venues: dict[str, dict | None] = {}

    def venue(vid):
        if vid not in venues:
            v = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
            venues[vid] = dict(v) if v else None
        return venues[vid]

    def bump(k):
        counts[k] = counts.get(k, 0) + 1

    idx = page_index(page_blocks(raw)) if raw else None
    admitted: dict[str, str] = {}
    lazy_pg: dict = {}
    from . import still_on_page

    def offer_page():
        if "pg" not in lazy_pg:
            from . import still_on_page
            lazy_pg["pg"] = still_on_page.page_of(url, blocks=page_blocks(raw)) if raw else None
        return lazy_pg["pg"]

    def ingest_one(vid: str, o: dict, did: str, admit: dict | None = None) -> tuple[str | None, str]:
        v = venue(vid)
        if not v or v.get("lat") is None:
            return None, "venue record missing"
        if raw:
            lf.CACHE.put(lf.Page(url, 200, url, raw, _time.time(), 0.0, content_type="text/html"))
        con.commit()
        rr = raw_row(v, url, o, did)
        if extractor:
            rr["_extractor"] = extractor
        # (2026-11-30, atlas/row_terms.py) the channel and code the page states for the offer: raw_row writes every row
        # in store with no code, and the 11-30 blind read found an online-order price ("15% off online orders" above a
        # "discounted price is $25.50" menu), an online shop's free gift and a "with code monday25" banner served as
        # in-store offers. A code the page names is kept; a channel only when the page states one
        from . import row_terms
        cc = row_terms.channel_code(list(o.get("quotes") or []), page_text) if row_terms.on() else \
            {"channel": None, "code": None}
        if cc["channel"]:
            rr["channel"] = cc["channel"]
        if cc["code"]:
            rr["code"] = cc["code"]
            if not cc["channel"]:
                rr["channel"] = "any"          # a code with no stated channel: not claimed as a walk-in offer
        # (2026-11-29) the offer's own quote lines and the page lines beside them, for the offer rule at the write point
        # (still_on_page.write_refusal: no price, discount or freebie there -> not stored, not rewritten into)
        from . import still_on_page
        rr["_quotes"] = list(o.get("quotes") or [])
        rr["_near"] = still_on_page.near_lines(rr["_quotes"], offer_page())
        if admit and ADMIT_ON:
            rr["_ps_admit"] = admit
        try:
            ing = discover.ingest(f"{SOURCE}:{url[:80]}", [rr], scope="venue", today=today,
                                  centre=(v["lat"], v["lon"]), expire=False, capture=False)
        except Exception as ex:  # noqa: BLE001 - not stored: the decision is recorded as such
            return None, f"ingest error {type(ex).__name__}: {str(ex)[:120]}"
        ids = [i for i in ing.get("deal_ids") or [] if i]
        why = ",".join(f"{k}={n}" for k, n in sorted((ing.get("dropped") or {}).items())) or "nothing stored"
        if did in ids:
            write_schedule(con, did, o)
            if (ing.get("ps_admitted") or {}).get(did):
                admitted[did] = ing["ps_admitted"][did]
                return did, f"stored (page-set rule: {admitted[did]})"
            return did, "stored"
        return None, why

    results = []
    for dc in decisions:
        a = dc["action"]
        did = dc.get("deal_id")
        r = rows_by.get(did) if did else None
        if a in ("confirm", "rewrite", "revive", "absent", "retire", "hold_sibling", "held_empty", "hold_on_page",
                 "release") and did:
            # a row never linked yet (its first read is this one): linked to this page now
            con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at) VALUES (?,?,?)", (did, url, now))
        out = {k: v for k, v in dc.items() if k != "_searched"}
        out.pop("_dec", None)
        if a == "confirm":
            # (B-prime) a row a page-set read rewrote keeps that mark when the next read confirms it (a replay's second
            # run changed nothing else but this label)
            keep_how = (r or {}).get("r_how") if (r or {}).get("r_verdict") == "present" and str(
                (r or {}).get("r_how") or "").startswith("pageset:") and (r or {}).get("r_how") not in HELD_HOWS else None
            refresh._present(con, {"deal_id": did}, url, keep_how or "pageset", page_hash, now, page_text, res, tiers)
            ow = offers[dc["offer"]]["windows"]
            if r is not None and r.get("status") == "active" and not (
                    ADMIT_ON and _ws_key(ow) != _ws_key(row_windows(con, r)) and less_specific(ow, row_windows(con, r))):
                # (B-prime) an offer that states LESS of the schedule than the row confirms it but does not overwrite
                # its windows (the blind read: a confirm dropped "8 till close" and moved Friday to Tuesday)
                write_schedule(con, did, offers[dc["offer"]])
            bump("confirmed")
        elif a in ("rewrite", "revive"):
            o = offers[dc["offer"]]
            pre = rewrite_rule(o, r, row_windows(con, r), idx, today) if r is not None and ADMIT_ON else \
                {"action": "none"}
            out["rule"] = pre.get("action")
            if a == "rewrite" and pre["action"] == "expire":
                # (2026-11-29) the page now dates this offer to a day that has passed (a one-night event stored
                # as every week): expired as past its date (revivable if the page states it again), not held
                writer.set_status(con, did, "expired", source=SOURCE, reason=f"pageset: {pre['why']}", url=url,
                                  checked_at=now)
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", f"past_valid_to:{pre['why']}"[:300]))
                con.execute("UPDATE deal_refresh SET verdict='expired', checked_at=?, reason=? WHERE deal_id=?",
                            (now, f"pageset: {pre['why']}"[:400], did))
                res.setdefault("deals", {}).setdefault("expired", 0)
                res["deals"]["expired"] += 1
                bump("expired_dated")
                out["outcome"] = "expired: " + pre["why"]
                if rep:
                    rep.write(json.dumps({"page_set": True, "url": url, **{k: v for k, v in out.items()
                                                                          if k != "offer"}, "at": now}, default=str) + "\n")
                results.append(out)
                continue
            admit = {"rewrite": True, "evidence": offer_evidence(o, idx, today), "lift": sorted(REWRITE_LIFT)} \
                if pre["action"] == "rewrite" else None
            got, why = ingest_one(r.get("venue_id") if r else owner, o, did, admit)
            if not got and pre["action"] == "refuse":
                why = f"{why}; page-set rule: {pre['why']}"
            if got:
                con.execute("UPDATE deal_refresh SET verdict='present', how=?, page_hash=?, "
                            "confirmed_at=?, checked_at=?, misses=0, first_miss_at=NULL, last_miss_at=NULL, reason=?, "
                            "verdict_at=? WHERE deal_id=?", (f"pageset:{a}d" if a == "revive" else "pageset:rewritten",
                                                             page_hash, now, now, dc["why"][:400], now, did))
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"psrw:{did}", offer_hash(o)))
                bump("revived" if a == "revive" else "rewritten")
            elif a == "revive":
                bump("revive_not_stored")
            elif replay and r is not None and r.get("r_verdict") == "present":
                # (review of #87) a replay never newly holds a row (_replay_guard): a served row whose replayed rewrite
                # ingest refuses keeps its terms and stays served, as the read that saved the answer left it (three
                # rows on the backup copy, among them "American Especial: 3 tacos for $12")
                bump("rewrite_not_stored_left")
            elif "no_stated_offer" in str(why) and offer_page() is not None and still_on_page.still_on(
                    still_on_page.row_quotes(con, did, (r or {}).get("r_quote")),
                    [(url, offer_page()["idx"])]):
                # (review of #88) left as it was only while the row's own distinctive quote is still on the page as
                # read: else its old terms may be stale, and it is held below as any refused rewrite is
                # (2026-11-29, the offer rule) the new reading states no price, discount or freebie: the row is not
                # rewritten into it and is left as it was (held by the derived hold no_stated_offer when it states
                # no offer either: still_on_page.write_refusal)
                con.execute("UPDATE deal_refresh SET checked_at=? WHERE deal_id=?", (now, did))
                bump("rewrite_no_offer")
            else:
                # the new terms were not stored (ingest refused them, the writer held them): the old terms must not be
                # served, nor the row lost: held (doubt.py verdict_unapplied), the page read again next run
                con.execute("UPDATE deal_refresh SET verdict='expiring', how='kept:changed_invalid', checked_at=?, "
                            "reason=?, verdict_at=? WHERE deal_id=?",
                            (now, f"pageset: new terms not stored ({why}): {dc['why']}"[:400], now, did))
                bump("rewrite_not_stored")
            out["outcome"] = why
        elif a == "new":
            o = offers[dc["offer"]]
            # (2026-12-09, atlas/unit_read.py unit_admit) the unit reader passes its own admission for an offer it
            # writes held and checks as stored ("_admit"); page-set's own decisions never carry the key
            adm = dc["_admit"] if "_admit" in dc else (admit_of(o, idx, today) if ADMIT_ON else None)
            got, why = ingest_one(owner, o, did, adm)
            if got:     # (2026-11-29) a later read of the same offer confirms it (reconcile: last_rewrite)
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"psrw:{did}", offer_hash(o)))
                # (B-prime) linked to this page now, as a confirmed row is (the next read found it unlinked and
                # linked it: a replay's second run was not a no-op)
                con.execute("INSERT OR IGNORE INTO deal_refresh (deal_id, url, linked_at, verdict, how, checked_at, "
                            "confirmed_at, misses) VALUES (?,?,?,?,?,?,?,0)", (did, url, now, "present", "pageset", now,
                                                                              now))
            bump("new_stored" if got else "new_not_stored")
            out["outcome"] = why
        elif a == "duplicate":
            before = writer.terms_of(con, did)
            writer.set_status(con, did, "expired", source=SOURCE, reason=f"pageset duplicate of {dc['keep']}", url=url,
                              checked_at=now)
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", f"pageset_duplicate:{dc['keep']}"))
            con.execute("UPDATE deal_refresh SET verdict='expired', checked_at=?, reason=? WHERE deal_id=?",
                        (now, f"pageset: duplicate of {dc['keep']}", did))
            writer.log_change(con, did, "replaced", SOURCE, before, writer.terms_of(con, dc["keep"]), url,
                              reason=f"pageset: another stored row of the same offer is kept", extractor=EXTRACTOR,
                              new_id=dc["keep"])
            res.setdefault("deals", {}).setdefault("expired", 0)
            res["deals"]["expired"] += 1
            bump("duplicates_retired")
        elif a == "absent" and replay and r is not None and r.get("r_how") in HELD_HOWS and \
                r.get("r_verdict") == "absent":
            bump("held_absent")             # (replay) already held by the read replayed: left exactly as it is
        elif a == "absent" and dc.get("again") and r is not None and r.get("r_how") == STILL_ON_PAGE_HOW:
            # (2026-11-29) held as still on the page, read again too soon: stays so (its clock and mark unchanged)
            con.execute("UPDATE deal_refresh SET checked_at=? WHERE deal_id=?", (now, did))
            bump("held_on_page")
        elif a == "hold_on_page":
            # (2026-11-29, atlas/still_on_page.py rule 1) absent on two page-set reads, its quote still on the page or
            # a stored own-record page read within 7 days: held (doubt.py open_miss: not served), not retired; judged
            # again on the page's next page-set read (retired then only if its quote is gone)
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, page_hash=?, checked_at=?, reason=? "
                        "WHERE deal_id=?", (STILL_ON_PAGE_HOW, page_hash, now, f"pageset: {dc['why']}"[:400], did))
            writer.touch(con, did, now)
            bump("held_on_page")
        elif a == "absent":
            # held (doubt.py open_miss) and judged by the next page-set read. (review of #81) The retirement clock runs
            # from the FIRST page-set absence (last_miss_at = now unless the row is already page-set absent): a
            # deterministic quote miss before it does not count as a page-set read, so two page-set reads, each a whole
            # model reading of the page, must leave the row out before it is retired
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, page_hash=?, checked_at=?, "
                        "misses=CASE WHEN COALESCE(misses,0) >= 1 THEN misses ELSE 1 END, "
                        "first_miss_at=COALESCE(first_miss_at, ?), "
                        "last_miss_at=CASE WHEN verdict='absent' AND how IN (?,?) AND last_miss_at IS NOT NULL "
                        "THEN last_miss_at ELSE ? END, reason=? WHERE deal_id=?",
                        (ABSENT_HOW, page_hash, now, now, ABSENT_HOW, HELD_SIBLING_HOW, now,
                         "pageset: not in the page's set", did))
            writer.touch(con, did, now)
            bump("held_absent")
        elif a == "hold_sibling":
            # (review of #81) absent on two page-set reads, but the venue's own other page states its terms in other
            # words: held (not served), not retired; judged again on the page's next page-set read
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, page_hash=?, checked_at=?, reason=? "
                        "WHERE deal_id=?", (HELD_SIBLING_HOW, page_hash, now, f"pageset: {dc['why']}"[:400], did))
            writer.touch(con, did, now)
            bump("held_sibling_terms")
        elif a == "held_empty":
            # (review of #81) an empty set while the row's quote is still on the page: held, no retirement clock (the
            # miss count and times are left as they are); the page is read again as a set once MISS_GAP_H has passed
            # (verdict_at), and a second empty answer is an ordinary absence
            con.execute("UPDATE deal_refresh SET verdict='absent', how=?, page_hash=?, checked_at=?, verdict_at=?, "
                        "reason=? WHERE deal_id=?", (HELD_EMPTY_HOW, page_hash, now, now, f"pageset: {dc['why']}"[:400],
                                                     did))
            writer.touch(con, did, now)
            bump("held_empty_set")
        elif a == "retire":
            p = {"deal_id": did, "url": url, "reason": "pageset:absent", "page_hash": page_hash, "at": now,
                 "first_miss": (r or {}).get("r_first_miss"), "title": (r or {}).get("title"),
                 "quote": (r or {}).get("r_quote"), "venue_id": (r or {}).get("venue_id"), "row": r or {},
                 "page_text": page_text}
            sib = [x for x in dc.get("_searched") or [] if x and x[0] and x[2]]
            # (2026-11-30) the record names what rule 1 read: the cited page's full text (still_on_page.full_text is
            # the same string keep_pages stores, decision_page role 'cited') and each sibling text it searched (role
            # 'sibling'). decision_page snapshots are never pruned (lineage.drop_unreferenced); `jobs
            # unretire-still-on-page --text-since` audits against them
            v = {"verdict": "gone", "quote": "", "note": "page set: not among the page's offers on two reads; quotes "
                                                         f"checked on the full page text and {len(sib)} sibling "
                                                         "text(s) (decision_page)"}
            # (2026-11-30, the 11-30 gate read) the excerpt is the full text rule 1 read, not the reader's blocks cut at
            # VERDICT_CHARS (9,000): the blind readers judged 18 of today's retirements on a packet that had lost the
            # bare prices or stopped before the offer's section
            from . import still_on_page
            gate = {"text": still_on_page.as_stored(page_text) if page_text else
                    ("\n".join(page_blocks(raw)) if raw else ""), "kind": "page_set", "chars": len(page_text or "")}
            refresh.save_retirement(con, did, p, v, gate, now, MODEL)
            refresh.keep_pages(con, did, now, "retired", [(url, "cited", page_text)] + sib)
            refresh.expire(con, did, url, f"absent on two page-set reads ({p['first_miss'] or '?'} and {now[:16]})",
                           page_hash, now, res)
            bump("retired")
            if dc.get("reread_source"):
                # (2026-12-06, atlas/source_page.py) its own cited source page, watched, unlinked and never read by the
                # model: asked for one read, so that page's own offers are read at least once
                refresh.request_reread(con, [dc["reread_source"]], by="source_page", reason=f"source page of retired {did}")
                bump("source_reread_asked")
        elif a == "relink_source":
            # (2026-12-06, atlas/source_page.py) not retired from a page that is not its source: linked to its own
            # cited, watched page of the site, held there until that page is read (asked for a re-read)
            from . import source_page
            source_page.relink(con, did, url, dc["source"], dc.get("ev_url"), now, dc["why"], quote=dc.get("quote"))
            writer.touch(con, did, now)
            bump("relinked_source")
        elif a == "keep_sibling":
            p = {"deal_id": did, "url": url, "reason": "pageset:absent", "page_hash": page_hash, "at": now,
                 "title": (r or {}).get("title"), "quote": (r or {}).get("r_quote"),
                 "venue_id": (r or {}).get("venue_id"), "row": r or {}, "page_text": page_text}
            refresh.keep_on_sibling(con, p, dc["_dec"], now, res, rep, tiers, source="refresh",
                                    why=f"not in {url}'s page set on two reads; its quote is on {dc['sibling']}")
            bump("kept_on_sibling")
        else:
            bump(a)
        if rep:
            rep.write(json.dumps({"page_set": True, "url": url, **{k: v for k, v in out.items() if k != "offer"},
                                  "offer_title": offers[dc["offer"]]["title"] if dc.get("offer") is not None else None,
                                  "at": now}, default=str) + "\n")
        results.append(out)
    return {"counts": counts, "results": results}


# ------------------------------------------------------------------------------------------------ the call
def ask(venue: dict, url: str, part: str, today: datetime, part_note: str = "") -> tuple[dict | None, dict]:
    """One model call over one part of a page (llm.extract, `claude -p`, no tools). (None, meta) on failure."""
    from .. import llm
    from . import discover
    prompt = PROMPT.format(weekday=today.strftime("%A"), today=today.strftime("%Y-%m-%d"),
                           venue=venue.get("name") or "?", addr=venue.get("addr") or "unknown", url=url,
                           gates=", ".join(discover.GATE_VOCAB), part=part_note) + "\n\nPAGE TEXT:\n" + part
    meta: dict = {}
    if llm.backend() != "cli":
        # (review of #81) the page-set read runs on the `claude -p` subscription path only, never the metered API
        meta["error"] = f"page-set reads run on the claude -p subscription path only (DEALFINDER_LLM={llm.backend()})"
        return None, meta
    try:
        got = llm.extract(prompt, schema(), model=MODEL, timeout=discover.EXTRACT_TIMEOUT_S, meta=meta, offpath=True)
    except Exception as ex:  # noqa: BLE001 - no answer: nothing is decided on this page
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return None, meta
    if not isinstance(got, dict) or not isinstance(got.get("offers"), list):
        meta["error"] = "no offers list"
        return None, meta
    return got, meta


class recording_asker:
    """(2026-11-27) An asker that calls ask() and keeps each part's answer, so a page's model calls can be made in a
    worker thread (refresh._prefetch, atlas/catchup.py) and the page written later in order: replay() hands a kept
    answer back once (its cost is recorded then) and asks the model only for a part it does not hold."""

    def __init__(self):
        self.parts: dict[str, tuple] = {}

    def __call__(self, venue, url, part, today, note=""):
        got, m = ask(venue, url, part, today, note)
        self.parts[part] = (got, m)
        return got, m

    def replay(self, venue, url, part, today, note=""):
        if part in self.parts:
            return self.parts.pop(part)
        return ask(venue, url, part, today, note)


def read(venue: dict, url: str, blocks: list[str], today: datetime, keep_quotes=(), room=None, spend=None,
         asker=None) -> tuple[dict | None, dict]:
    """The page's set: one call per part (chunks), each part asked only while room() says there is room. Any part
    unanswered (an error, no room) -> (None, meta): nothing is decided on the page this run. Returns (clean_set,
    meta {calls, cost_usd, parts, chars, too_long, error})."""
    ch = chunks(blocks, keep_quotes)
    meta = {"calls": 0, "cost_usd": 0.0, "parts": len(ch["parts"]), "chars": ch["chars"],
            "sent_chars": ch.get("sent_chars"), "sections": ch["sections"], "dropped_sections": ch["dropped"],
            "too_long": ch["too_long"]}
    if ch["too_long"]:
        meta["error"] = f"too_long: needs {ch.get('would_need')} parts (at most {MAX_CHUNKS}, ATLAS_PAGE_SET_MAX_PARTS)"
        return None, meta
    if not ch["parts"]:
        meta["error"] = "empty page"
        return None, meta
    answers = []
    asker = asker or ask
    for n, part in enumerate(ch["parts"]):
        why = room() if room else None
        if why:
            meta["error"] = f"no room: {why}"
            return None, meta
        note = (f"\n(This page is long: this is part {n + 1} of {len(ch['parts'])}, cut at its headings; the headings "
                f"in force above a part are given in [brackets]. List the offers stated in this part.)\n"
                if len(ch["parts"]) > 1 else "")
        got, m = asker(venue, url, part, today, note)
        meta["calls"] += 1
        c = float(m.get("cost_usd") or 0)
        meta["cost_usd"] = round(meta["cost_usd"] + c, 6)
        for k in ("in_tok", "cache_write_tok", "cache_read_tok", "out_tok"):   # (2026-12-04) tokens per page, logged
            if isinstance(m.get(k), int) and not isinstance(m.get(k), bool):
                meta[k] = meta.get(k, 0) + m[k]
        if m.get("model_ids"):
            meta["model_ids"] = sorted(set(meta.get("model_ids") or []) | set(m["model_ids"]))
        if spend:
            spend(c)
        if got is None:
            meta["error"] = m.get("error") or "no answer"
            return None, meta
        answers.append(got)
    cs = clean_set(answers, blocks)
    meta["offers"] = len(cs["offers"])
    meta["dropped"] = cs["dropped"]
    raw_n = sum(len(a.get("offers") or []) for a in answers if isinstance(a, dict))
    bad = sum(n for k, n in cs["dropped"].items() if k in ("quote_not_found", "shape"))
    if raw_n and not cs["offers"] and bad * 2 > raw_n:
        # (review of #81) an answer whose offers mostly rest on quotes that are not on the page (or are not offers at
        # all in shape) is a malformed answer, not "the page has no offers": nothing is decided on the page
        meta["error"] = f"malformed answer: {bad} of {raw_n} offers' quotes not on the page"
        return None, meta
    return cs, meta


# ------------------------------------------------------------------------------------------------ one page
def sibling_checker(con, url: str, owner: str | None, run_pages: dict | None, today):
    """refresh.sibling_decide for a row absent twice: the venue's own record's other stored pages read within
    siblings.HELD_FRESH_H (7 days) or this run, no new request, the row's cited quote only (verdict "changed": no
    facts match, no standing statement), and only a quote-level match (word for word: no loose match). Reads only."""
    from . import refresh, siblings

    def check(r: dict):
        try:
            ps = refresh.sibling_pages(con, r.get("venue_id") or owner, url, run_pages or {}, None, siblings.since_iso())
            pages = []
            for c, src, text in ps:
                if c.get("rel", "own") != "own":
                    continue
                body = refresh._sib_raw(c, src, text, run_pages or {}, {})
                if body:
                    pages.append((c, src, siblings.page_of(body)))
            dec = refresh.sibling_decide(con, r, r.get("r_quote"), pages, [], today, verdict="changed")
        except Exception:  # noqa: BLE001 - no keep: the retirement stands on the page's own read
            return None
        if dec and dec.get("how") in siblings.SIBLING_HOW:
            return dec
        return None
    return check


def _term_rx(tok: str) -> re.Pattern | None:
    """A signature token ("$5", "50%", "$2 off", "free", "bogo") as a pattern over folded page text. Pure."""
    m = re.fullmatch(r"\$(\d+(?:\.\d+)?)( off)?", tok)
    if m:
        n = float(m.group(1))
        num = (f"{n:g}" if n != int(n) else f"{int(n)}(?:\\.00)?")
        return re.compile(rf"\$\s?{num}(?![\d])" + (r"\s?off\b" if m.group(2) else ""))
    m = re.fullmatch(r"(\d+)%", tok)
    if m:
        alt = r"|\bhalf[- ]?(?:off|price)\b|\b1/2 (?:off|price)\b" if m.group(1) == "50" else ""
        return re.compile(rf"\b{m.group(1)}\s?%{alt}")
    if tok == "free":
        return re.compile(r"\bfree\b|\bcomplimentary\b")
    if tok == "bogo":
        return re.compile(r"\bbogo\b|\bbuy one,? get one\b|\b(?:2|two)[- ]for[- ](?:1|one)\b")
    return None


def terms_near(blocks: list[str], sig: set, days: list[int] | None, span: int = 3) -> str | None:
    """(review of #81) Where a page states an offer's terms in any words: a run of at most 2*span+1 blocks holding
    every price / discount token of `sig` and, when `days` are given, naming those weekdays (or "daily" / every day).
    Returns the first such run's opening, or None. Pure."""
    from . import discover
    rxs = [_term_rx(t) for t in sorted(sig)]
    if not rxs or any(r is None for r in rxs):
        return None
    # a stored text kept as one long line is cut into pieces of about 300 characters, so "near" stays near
    pieces = []
    for b in blocks:
        if len(b) <= 400:
            pieces.append(b)
            continue
        for x in re.split(r"(?<=[.!?|\u2022])\s+|\s{2,}", b):
            pieces += [x[k:k + 300] for k in range(0, len(x), 300)] if x.strip() else []
    blocks = pieces
    low = [_fold(b) for b in blocks]
    for j, b in enumerate(low):
        if not rxs[0].search(b):
            continue
        win = " ".join(low[max(0, j - span):j + span + 1])
        if not all(r.search(win) for r in rxs):
            continue
        if days:
            said = discover.days_from_text(win)
            if not (_DAILY_RX.search(win) or (said and set(days) <= set(said))):
                continue
        return blocks[j][:80]
    return None


def sibling_terms_checker(con, url: str, owner: str | None, run_pages: dict | None):
    """(review of #81) For a row absent on two page-set reads and kept by no word-for-word sibling: a stored page of
    the venue's own record (or another record of the same place) read within siblings.HELD_FRESH_H (7 days) or this
    run, other than this one, that states the row's price / discount terms and its stated weekdays near each other
    (terms_near) -> {url, why}; the row is then held, not retired (Weather Mark's brunch, Millie's happy hour, Matchbox, El Barrio: restated there in other words).
    A hold costs a stale held row (not served); a wrong retirement loses a right offer. Reads only."""
    from . import refresh, siblings

    def check(r: dict):
        try:
            sig = signature({"items": _items(r), "title": r.get("title")})
            if not sig:
                return None
            ws = row_windows(con, r)
            days = sorted({d for w in ws for d in (w.get("days") or [])}) or None
            ps = refresh.sibling_pages(con, r.get("venue_id") or owner, url, run_pages or {}, None, siblings.since_iso())
            for c, src, text in ps:
                if c.get("rel", "own") not in ("own", "place") or siblings.canon_url(c["url"]) == siblings.canon_url(url):
                    continue
                body = refresh._sib_raw(c, src, text, run_pages or {}, {})
                if not body:
                    continue
                pg = siblings.page_of(body)
                hit = terms_near(pg.get("blocks") or [], sig, days)
                if hit:
                    return {"url": c["url"], "why": f"{', '.join(sorted(sig))}"
                                                   f"{' on ' + days_text(days) if days else ''} near {hit!r}"}
        except Exception:  # noqa: BLE001 - no hold: the retirement stands on the page's own two reads
            return None
        return None
    return check


LOG_ENV = "ATLAS_PAGE_SET_LOG"


def log_path() -> str | None:
    """(review of #81) Every page-set read's decisions go to a JSON-lines file, for a blind read before the page cap
    is lifted: ATLAS_PAGE_SET_LOG (a path; "0" = off), default <the graph's folder>/logs/page-set-<UTC day>.jsonl.
    None when off or when the graph is not a file (tests on /dev/null)."""
    from . import store
    v = os.environ.get(LOG_ENV, "").strip()
    if v == "0":
        return None
    if v:
        return v
    db = str(store.DB)
    if db in ("", "/dev/null", ":memory:"):
        return None
    from pathlib import Path
    return str(Path(db).resolve().parent / "logs" / f"page-set-{datetime.now(timezone.utc).date().isoformat()}.jsonl")


def log_read(entry: dict) -> None:
    """Append one JSON line. (review of #95) Never raises, whatever the entry holds (a full disk, a value json cannot
    write): the log is a record and must not change or abort a read. The line goes out in one O_APPEND write under an
    flock, so two processes (the refresh and a catch-up) never interleave lines, however long a line is."""
    try:
        p = log_path()
        if not p:
            return
        import fcntl
        from pathlib import Path
        line = (json.dumps(entry, default=str) + "\n").encode("utf-8", "replace")
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(line)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        finally:
            os.close(fd)        # (closing releases the flock)
    except Exception:  # noqa: BLE001 - a logging failure never reaches the read
        pass


# (review of #95) `jobs page-set-replay --log` needs the body each logged read was cut from. page_raw cannot be relied
# on: the refresh's own prune_raw drops the body of every page it decided at the end of the run (ATLAS_PAGE_RAW
# queued or all alike), so a post-refresh copy holds none of them. Each decided read's body is therefore kept beside
# the log, gzip'd and content-addressed (<log folder>/page-set-bodies/<sha256>.html.gz, one file per distinct body),
# and files older than BODY_KEEP_DAYS are pruned. ATLAS_PAGE_SET_LOG_BODIES=0 turns it off. Public pages only.
BODY_ENV = "ATLAS_PAGE_SET_LOG_BODIES"
BODY_KEEP_DAYS = 7
_BODY_PRUNED: set = set()


def bodies_dir(log_file: str | None) -> str | None:
    if not log_file:
        return None
    from pathlib import Path
    return str(Path(log_file).resolve().parent / "page-set-bodies")


def log_body(raw: str | None, sha: str) -> None:
    """Keep `raw` (whose sha256 is `sha`) beside the page-set log. Never raises (as log_read)."""
    try:
        if os.environ.get(BODY_ENV, "1").strip() == "0" or not raw:
            return
        d = bodies_dir(log_path())
        if not d or not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            return
        import gzip
        import time
        from pathlib import Path
        Path(d).mkdir(parents=True, exist_ok=True)
        if d not in _BODY_PRUNED:           # once a process: drop bodies older than BODY_KEEP_DAYS
            _BODY_PRUNED.add(d)
            cut = time.time() - BODY_KEEP_DAYS * 86400
            for f in Path(d).glob("*.html.gz"):
                try:
                    if f.stat().st_mtime < cut:
                        f.unlink()
                except OSError:
                    pass
        dst = Path(d) / f"{sha}.html.gz"
        if dst.exists():
            os.utime(dst, None)             # (still in use: kept another BODY_KEEP_DAYS)
            return
        tmp = Path(d) / f".{sha}.{os.getpid()}.tmp"
        tmp.write_bytes(gzip.compress(raw.encode("utf-8"), 6))
        os.replace(tmp, dst)
    except Exception:  # noqa: BLE001 - a logging failure never reaches the read
        pass


def logged_body(d: str | None, sha: str) -> str | None:
    """The body kept by log_body for `sha` in folder `d`, if its sha256 still matches. Reads only."""
    try:
        if not d or not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            return None
        import gzip
        from pathlib import Path
        f = Path(d) / f"{sha}.html.gz"
        if not f.exists():
            return None
        body = gzip.decompress(f.read_bytes()).decode("utf-8")
        return body if hashlib.sha256(body.encode()).hexdigest() == sha else None
    except Exception:  # noqa: BLE001
        return None


def read_page(con, t: dict, raw: str, *, today_dt: datetime, now: str, page_hash: str | None, res: dict, rep=None,
              tiers=None, room=None, spend=None, run_pages: dict | None = None, skip_ids=(), asker=None,
              replay: bool = False, replay_since: str | None = None) -> dict:
    """One deal page's page-set read in the morning refresh: read, reconcile, apply. Returns {read: meta, counts}
    or {read: meta, error} when nothing was decided (no answer, too long, no room). Writes; the caller commits.
    replay (2026-11-29): the asker hands back a saved answer (`jobs page-set-replay`): decided again under today's
    rules, not counted as a read (reconcile's replay; no trial count)."""
    from . import verify
    url, owner = t["url"], t.get("owner")
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (owner,)).fetchone() if owner else None
    venue = dict(v) if v else {"venue_id": owner, "name": "?"}
    blocks = page_blocks(raw)
    rows = [r for r in page_rows(con, url) if r["deal_id"] not in set(skip_ids)]
    # (2026-11-30, docs/DECISIONS.md "A replayable page-set log") each part's hash and the model's answer as given, so
    # `jobs page-set-replay --log` can decide the page again from exactly this read (a record only: the asker is the
    # same, its answers are passed through unchanged)
    given = []
    ask_fn = asker or ask

    def recorder(venue_, url_, part, today_, note):
        got, m = ask_fn(venue_, url_, part, today_, note)     # (an exception passes through untouched)
        try:    # (review of #95) a copy as returned, taken now (the cleaner downstream must not change the record);
            #       a recording failure never reaches the read
            given.append({"part_hash": hashlib.sha256((part or "").encode()).hexdigest(),
                          "answer": json.loads(json.dumps(got, default=str))})
        except Exception:  # noqa: BLE001
            given.append({"part_hash": None, "answer": None, "unrecorded": True})
        return got, m
    cs, meta = read(venue, url, blocks, today_dt, [r.get("r_quote") for r in rows if r.get("status") == "active"],
                    room=room, spend=spend, asker=recorder)
    try:
        replayable = {"raw_sha256": hashlib.sha256((raw or "").encode()).hexdigest(), "raw_bytes": len(raw or ""),
                      "today": today_dt.strftime("%Y-%m-%d"), "skip_ids": sorted(set(map(str, skip_ids))),
                      "parts": given}
    except Exception:  # noqa: BLE001 - (review of #95) a record only: never fails the read (the entry is then
        replayable = {"parts_unrecorded": True}     # left out of `--log` replays as not replayable)
    if cs is None:
        log_read({"at": now, "url": url, "owner": owner, "page_hash": page_hash, "error": meta.get("error"),
                  "read": meta, "status": "error", **replayable})
        return {"read": meta, "error": meta.get("error")}
    vids = {r.get("venue_id") for r in rows} | {owner}
    venues = {}
    for vid in vids:
        if vid:
            x = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
            venues[vid] = dict(x) if x else None
    from . import source_page, still_on_page
    text = verify.page_text(raw)
    # (2026-11-30) rule 1 also reads the full text the retirement record stores (still_on_page.as_stored: the cited
    # decision_page snapshot), not only the reader's blocks
    still = still_on_page.checkers(con, url, owner, blocks, run_pages, today_dt.strftime("%Y-%m-%d"),
                                   text=still_on_page.as_stored(text[:300_000]))
    decisions = reconcile(con, url, owner, cs["offers"], rows, now, venues,
                          sibling_check=sibling_checker(con, url, owner, run_pages, today_dt.date()),
                          sibling_terms=sibling_terms_checker(con, url, owner, run_pages), page_idx=page_index(blocks),
                          replay=replay, replay_since=replay_since, still_check=still,
                          source_check=(src_check := source_page.checker(con, url, owner, run_pages, today_dt.date())))
    if src_check.errors:        # (review) a failed source check falls back to the old rules: counted, never silent
        res.setdefault("page_set", {})["source_check_errors"] = res.get("page_set", {}).get(
            "source_check_errors", 0) + len(src_check.errors)
    done = apply(con, url, owner, cs["offers"], decisions, raw=raw, page_text=text[:300_000], page_hash=page_hash,
                 now=now, today=today_dt.strftime("%Y-%m-%d"), res=res, rep=rep, tiers=tiers, rows=rows, replay=replay)
    if not replay:
        trial_count(con)
        mark_decided(con, url, page_hash)
    # (review of #81) every decision, with the set it rests on, for the blind read before the page cap is lifted
    if not replay and replayable.get("raw_sha256"):
        log_body(raw, replayable["raw_sha256"])     # (review of #95) the body, for `page-set-replay --log`
    log_read({"at": now, "url": url, "owner": owner, "page_hash": page_hash, "read": meta, "replay": replay,
              "status": "ok", **replayable,
              "offers": [{k: o.get(k) for k in ("title", "kind", "items", "windows", "window_notes", "valid_from",
                                                 "valid_to", "locations", "quotes")} for o in cs["offers"]],
              "dropped": cs["dropped"],
              "decisions": [{k: v for k, v in d.items() if k not in ("_dec",)} for d in done["results"]],
              "rows_before": [{k: r.get(k) for k in ("deal_id", "venue_id", "status", "title", "days", "start_time",
                                                     "end_time", "valid_from", "valid_to", "r_quote", "r_how",
                                                     "_override")} for r in rows]})
    return {"read": meta, "counts": done["counts"]}


# ------------------------------------------------------------------------------------------------ stored page text
RAW_MAX = 1_500_000      # the fetcher's own byte cap (discover.SWEEP_PAGE_BYTES)


def save_raw(con, url: str, owner: str | None, raw: str | None, page_hash: str | None = None,
             at: str | None = None) -> None:
    """(2026-11-27) The page's body as the refresh read it, kept so `jobs catch-up` can make the page's model reading
    later from exactly what the refresh would have used, without asking the site again (table page_raw). page_hash
    defaults to the page's page_watch.page_hash (the read just saved). Writes; the caller commits."""
    import zlib
    if not raw:
        return
    if page_hash is None:
        r = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (url,)).fetchone()
        page_hash = r[0] if r else None
    if not page_hash:
        return
    b = raw[:RAW_MAX].encode("utf-8", "ignore")
    con.execute("INSERT INTO page_raw (url, owner, page_hash, raw, bytes, read_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET owner=excluded.owner, page_hash=excluded.page_hash, "
                "raw=excluded.raw, bytes=excluded.bytes, read_at=excluded.read_at",
                (url, owner, page_hash, zlib.compress(b, 6), len(b), at))


def current_raw(con, url: str) -> str | None:
    """The stored body of the page's CURRENT version (page_raw.page_hash = page_watch.page_hash), or None when
    nothing current is stored. Reads only."""
    import zlib
    r = con.execute("SELECT t.raw FROM page_raw t JOIN page_watch w ON w.url=t.url WHERE t.url=? AND "
                    "t.page_hash IS NOT NULL AND t.page_hash = w.page_hash", (url,)).fetchone()
    if not r or not r[0]:
        return None
    return zlib.decompress(r[0]).decode("utf-8", "ignore")


def mark_decided(con, url: str, page_hash: str | None) -> None:
    if page_hash:
        con.execute("UPDATE page_raw SET ps_hash=? WHERE url=?", (page_hash, url))


RAW_KEEP_H = 72.0        # catchup.MAX_AGE_H: a body whose page was last confirmed longer ago is never read again


def prune_raw(con, keep_h: float = RAW_KEEP_H, now: datetime | None = None) -> int:
    """(review of #84) Drop the stored bodies catch-up can no longer use, so page_raw stays bounded by the pages of the
    last few days (one row per url at most; save_raw replaces): a body of a version the page no longer has (or of a
    page no longer watched), and a body whose page was last confirmed (page_watch.checked_at) more than keep_h ago.
    Returns the rows dropped. Writes; the caller commits."""
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(hours=keep_h)).isoformat(timespec="seconds")
    # ... and a body with nothing left to read: extracted (needs_extract 0), no open re-read, and (with
    # ATLAS_PAGE_RAW=all, kept for `catch-up --all-pages`) already judged by a page-set read at this version. A page
    # whose second page-set read falls due later is read again by that morning's refresh, which stores its body anew.
    keep_unjudged = os.environ.get("ATLAS_PAGE_RAW", "queued").strip() == "all"
    # A rolling list read in the last 36 h is kept for catch-up's rolling step (its entries' model readings).
    done = ("(COALESCE(w.needs_extract, 0) = 0 AND NOT EXISTS (SELECT 1 FROM page_reread q WHERE q.url = t.url AND "
            "q.done_at IS NULL) AND NOT EXISTS (SELECT 1 FROM rolling_page p WHERE p.url = t.url AND p.kind IN "
            "('list', 'today') AND COALESCE(t.read_at, '') >= ?)" +
            (" AND t.ps_hash IS NOT NULL AND t.ps_hash = t.page_hash" if keep_unjudged else "") + ")")
    roll_cut = (now - timedelta(hours=36)).isoformat(timespec="seconds")
    cur = con.execute("DELETE FROM page_raw WHERE url IN (SELECT t.url FROM page_raw t LEFT JOIN page_watch w ON "
                      "w.url = t.url WHERE w.url IS NULL OR COALESCE(w.page_hash, '') != COALESCE(t.page_hash, '') OR "
                      f"COALESCE(w.checked_at, '') < ? OR {done})", (cut, roll_cut))
    return cur.rowcount or 0


# ------------------------------------------------------------------------------------------------ `jobs page-set`
def stored_text(con, url: str) -> tuple[str | None, str | None]:
    """(text, where) of the newest stored text of a page: its page_snapshot (visible text kept with a decision or the
    evidence spans), else its saved identity page. Reads only."""
    import zlib
    variants = list(dict.fromkeys([url, url.rstrip("/"), url.rstrip("/") + "/"]))
    q = ",".join("?" * len(variants))
    r = con.execute(f"SELECT text, at FROM page_snapshot WHERE url IN ({q}) ORDER BY at DESC LIMIT 1", variants).fetchone()
    if r and r[0]:
        t = r[0]
        if isinstance(t, (bytes, bytearray)):
            try:
                t = zlib.decompress(t).decode("utf-8", "ignore")
            except zlib.error:
                t = bytes(t).decode("utf-8", "ignore")
        return t, f"page_snapshot {r[1]}"
    r = con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({q}) ORDER BY read_at DESC LIMIT 1",
                    variants).fetchone()
    if r and r[0]:
        t = r[0]
        if isinstance(t, (bytes, bytearray)):
            try:
                t = zlib.decompress(t).decode("utf-8", "ignore")
            except zlib.error:
                t = bytes(t).decode("utf-8", "ignore")
        return t, f"site_page {r[1]}"
    return None, None


def text_to_raw(text: str) -> str:
    """A stored visible text as a page the readers here take: one block per line (an HTML file passes through)."""
    if re.search(r"<(?:html|body|p|div|br)\b", text[:5000], re.I):
        return text
    import html
    lines = [x for x in re.split(r"\n+", text) if x.strip()]
    if len(lines) <= 3 and len(text) > 2000:       # a single-line visible text: cut at sentence-ish breaks
        lines = [x for x in re.split(r"(?<=[.!?|•])\s+|\s{2,}", text) if x.strip()]
    return "<html><body>" + "".join(f"<p>{html.escape(x)}</p>" for x in lines) + "</body></html>"


def dry_run(con, url: str | None = None, deal: str | None = None, file: str | None = None, answer: str | None = None,
            ask_model: bool = False, now: str | None = None) -> dict:
    """`jobs page-set --dry-run`: for one page, the stored rows, the new set and the reconcile decisions; nothing is
    written. The page text: --file (HTML or a visible text), else the page's newest stored text. The new set: --answer
    (a JSON file in the model's answer shape, {"offers": [...]}, e.g. a hand-written ideal set), else, with --ask, one
    model call per part. Reads only."""
    from pathlib import Path
    from . import discover
    if deal and not url:
        r = con.execute("SELECT url FROM deal_refresh WHERE deal_id=?", (deal,)).fetchone()
        if r is None:
            r = con.execute("SELECT url FROM evidence WHERE deal_id=? ORDER BY page_confirmed DESC LIMIT 1",
                            (deal,)).fetchone()
        if r is None:
            return {"error": f"no page for deal {deal}"}
        url = r[0]
    if not url:
        return {"error": "give --url or --deal"}
    if file:
        text, where = Path(file).read_text(), f"file {file}"
    else:
        text, where = stored_text(con, url)
    if not text:
        return {"error": f"no stored text for {url} (give --file)", "url": url}
    raw = text_to_raw(text)
    blocks = page_blocks(raw)
    owner_r = con.execute("SELECT owner FROM page_watch WHERE url=?", (url,)).fetchone()
    rows = page_rows(con, url)
    owner = owner_r[0] if owner_r and owner_r[0] else (rows[0]["venue_id"] if rows else None)
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (owner,)).fetchone() if owner else None
    venue = dict(v) if v else {"venue_id": owner, "name": "?"}
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    ch = chunks(blocks, [r.get("r_quote") for r in rows if r.get("status") == "active"])
    if answer:
        got = json.loads(Path(answer).read_text())
        cs = clean_set(got if isinstance(got, list) else [got], blocks)
        meta = {"calls": 0, "from": f"answer {answer}"}
    elif ask_model:
        lat, lon = venue.get("lat"), venue.get("lon")
        today = discover._local_today(lat, lon) if lat is not None else datetime.now(timezone.utc)
        cs, meta = read(venue, url, blocks, today, [r.get("r_quote") for r in rows if r.get("status") == "active"])
        if cs is None:
            return {"url": url, "error": meta.get("error"), "read": meta}
    else:
        return {"url": url, "text_from": where, "chars": ch["chars"], "parts": len(ch["parts"]),
                "too_long": ch["too_long"], "old_rows": [_row_view(con, r) for r in rows],
                "note": "no new set: give --answer FILE (or --ask for a model call)"}
    vids = {r.get("venue_id") for r in rows} | {owner}
    venues = {}
    for vid in vids:
        if vid:
            x = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
            venues[vid] = dict(x) if x else None
    try:
        today_d = datetime.fromisoformat(now).date()
    except ValueError:
        today_d = datetime.now(timezone.utc).date()
    from . import source_page, still_on_page
    still = still_on_page.checkers(con, url, owner, blocks, None, today_d.isoformat(),
                                   text=still_on_page.full_text(text))
    decisions = reconcile(con, url, owner, cs["offers"], rows, now, venues,
                          sibling_check=sibling_checker(con, url, owner, None, today_d),
                          sibling_terms=sibling_terms_checker(con, url, owner, None), page_idx=page_index(blocks),
                          still_check=still,
                          source_check=source_page.checker(con, url, owner, None, today_d))
    for d in decisions:
        d.pop("_dec", None)
        if d.get("offer") is not None:
            d["offer_title"] = cs["offers"][d["offer"]]["title"]
    return {"url": url, "owner": owner, "text_from": where, "chars": ch["chars"], "parts": len(ch["parts"]),
            "too_long": ch["too_long"], "read": meta, "old_rows": [_row_view(con, r) for r in rows],
            "new_set": [{"n": i, **{k: o[k] for k in ("title", "kind", "items", "windows", "valid_from", "valid_to",
                                                         "gates", "locations", "quotes")}}
                        for i, o in enumerate(cs["offers"])],
            "dropped": cs["dropped"], "decisions": decisions,
            "summary": {a: sum(1 for d in decisions if d["action"] == a) for a in
                        sorted({d["action"] for d in decisions})}}


def _row_view(con, r: dict) -> dict:
    return {"deal_id": r["deal_id"], "venue_id": r.get("venue_id"), "status": r.get("status"), "title": r.get("title"),
            "days": _jl(r.get("days")), "start_time": r.get("start_time"), "end_time": r.get("end_time"),
            "valid_from": r.get("valid_from"), "valid_to": r.get("valid_to"), "quote": r.get("r_quote"),
            "verdict": r.get("r_verdict"), "how": r.get("r_how"), "misses": r.get("r_misses"),
            "override": r.get("_override"), "windows": row_windows(con, r)}
