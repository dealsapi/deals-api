"""Windowless twins: one offer stored twice at a venue, once with its window and once with none (2026-12-07;
docs/DECISIONS.md "Windowless twins").

Why: onboard-ops2's spot check (board #456) found City Silo (Little Rock) serving "Buy one smoothie bowl, get a second
50% off, weekdays 3-5pm" (its offers page) beside "Buy one smoothie bowl, get one 50% off" (its home page teaser, "some
restrictions apply, see offer page"), the second with no days and no hours, so it reads as any time. Neither dedupe
path folded them: ingest's same_slot scores the teaser's seven days against the offer's five (0.71) and its shorter
words below the 0.8 bar, and discover.near_duplicate requires both rows to have a start time or neither.

The rule (pure: twin_score):
  a  is WINDOWLESS: no days, no start, no end, and its source stated no hours (basis `hours_unstated`); a row that
     states all day, or whose own words carry a schedule, is not windowless;
  b  is WINDOWED: days or a start / end time; same venue; same label class (discover.label_class); neither code
     differs nor two different end dates;
  a's days claim fits b: a row whose source named no days (`days_unstated`) fits any days; one that claims every day
     ("daily", no days_unstated marker) fits only a b that also runs every day ("$4 drink specials daily" is not the
     Wednesday "$4 drink specials");
  a states nothing b does not: every $ amount and percent a states (title and items) is one b states; when both have
     item tags they share one;
  a's content words (title words less stop, day, time and offer-boilerplate words: "happy", "hour", "special",
     "off", "half" ...) are at least one, and at least 3 in 4 of them are b's (title, summary and item names); a
     teaser with no amount needs two such words and 4 in 5.
Then b (the windowed copy) is kept and a is folded: status 'rejected', meta 'dup:<a>' = b (the marker every dedupe
path writes and the revival path reads). An owner decision on file (deal_override) leaves the pair alone.

Where it runs:
  write path  discover.ingest (every write path's rows: screen, cell sweep, page set, refresh): a new windowless row
              with a windowed twin among the venue's active rows (stored or this run) is folded into it (its evidence
              added to the twin, trust only rises, no new row); a new windowed row folds the venue's active
              windowless twins (fold_twins).
  store job   `jobs window-twins` (dry run by default; --apply --log F; --undo --log F): the same rule over every
              active venue row. Undo puts a row back to active only while it is still the job's fold.
ATLAS_WINDOW_TWINS=0 turns the write-path rule off (the job still plans).

Not this rule: El Coronado's lunch special stored twice with the same title, Mon-Fri & Sun 11-4 and Sat 9-4 (board
#456). That is ingest's intended one-row-per-window split (atlas/windows.py "sibling rows"): each row is right for
its days, and windows.write_windows reads the pair as one offer's schedule. Counted by the job (`split_siblings`),
not folded.
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
from collections import Counter
from datetime import datetime, timezone

SOURCE = "window-twins"
DUP_KEY = "dup:"
WORDS_SHARE = 0.75          # a's content words that must be b's
WORDS_SHARE_BARE = 0.8      # ... when a states no amount
_NUM = re.compile(r"[$]\s?(\d+(?:\.\d{1,2})?)|(\d+(?:\.\d+)?)\s?%")
_DAYWORDS = {"mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun", "monday", "tuesday", "wednesday",
             "thursday", "friday", "saturday", "sunday", "weekday", "weekend", "weekdays", "weekends", "daily", "day",
             "days", "every", "night", "nightly", "week", "weekly", "pm", "am", "noon", "close", "open", "today",
             "tonight", "evening", "morning", "afternoon", "late", "all", "lunch", "dinner", "brunch", "breakfast"}
# offer boilerplate: words every offer of a venue may share ("half-off happy hour" / "half off all games")
_GENERIC = {"happy", "hour", "hours", "special", "specials", "deal", "deals", "offer", "offers", "off", "half",
            "price", "priced", "prices", "select", "selected", "our", "any", "get", "buy", "one", "two", "first",
            "free", "only", "limited", "time", "store", "in", "dine", "per", "person", "starting", "start", "from",
            "just", "each", "item", "items", "menu", "available", "regular", "discount", "discounted", "save",
            "savings", "plus", "with", "purchase", "order", "orders", "more", "new", "best", "great", "now", "also",
            "during", "at", "on", "for", "and", "the"}
# words that say WHO or WHERE or ON WHAT OCCASION an offer holds: a's must all be in b's title ("Students save $6 on
# any large pizza" is not "Late night: $6 off any large pizza"; "$5 Heinekens during all matches" is not the Thursday
# quizzo's "$5 Heineken")
_QUALIFIERS = {"student", "teacher", "military", "veteran", "senior", "kid", "child", "children", "nurse", "responder",
               "healthcare", "birthday", "member", "reward", "loyalty", "app", "online", "website", "web", "delivery",
               "pickup", "takeout", "catering", "game", "matche", "match", "touchdown", "monthly", "holiday",
               "thanksgiving", "christmas", "drinksgiving", "halloween", "valentine", "anniversary", "trivia", "quizzo",
               "karaoke", "bingo", "industry", "first", "class", "party", "event", "dinner"}
# a component of a bigger stored offer is not folded into it: a states the offer, not one line of it (b may state at
# most this many more amounts than a; "$2 off specialty mocktails" any time is not Mon-Fri 3-6pm's "$8 beers, wells,
# house wine & tapas; $2 off mocktails")
EXTRA_AMOUNTS = 1
# the "lunch"/"brunch" words are kept out of the content words (they are a daypart, the window's business) but a
# twin must not cross dayparts: "Lunch specials $12" never folds into "Brunch $12 mimosas"
_DAYPART = ("breakfast", "brunch", "lunch", "dinner", "late")


def on() -> bool:
    return _switch("ATLAS_WINDOW_TWINS")


def _basis(r: dict) -> set:
    b = r.get("_basis")
    if b is None:
        b = (r.get("_tags") or {}).get("basis") or ()
    return set(b)


def _days(r: dict):
    d = r.get("_days") if r.get("_days") is not None else r.get("days")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            d = None
    return list(d) if d else None


def windowless(r: dict) -> bool:
    """No days, no start, no end, and the source stated no hours."""
    return not _days(r) and not r.get("start_time") and not r.get("end_time") and "hours_unstated" in _basis(r)


def windowed(r: dict) -> bool:
    return bool(_days(r)) or bool(r.get("start_time")) or bool(r.get("end_time"))


def _items(r: dict) -> list[dict]:
    it = r.get("_itemlist")
    if it is None:
        it = r.get("items")
        if isinstance(it, str):
            try:
                it = json.loads(it or "[]")
            except ValueError:
                it = []
    return [i for i in it or [] if isinstance(i, dict)]


def numbers(r: dict) -> set[float]:
    """Every $ amount and percent the row states (title and item prices)."""
    out: set[float] = set()
    for m in _NUM.finditer(r.get("title") or ""):
        out.add(round(float(m.group(1) or m.group(2)), 2))
    for i in _items(r):
        for k in ("price",):
            try:
                if i.get(k) is not None:
                    out.add(round(float(i[k]), 2))
            except (TypeError, ValueError):
                pass
    return out


def _norm_words(text: str) -> set[str]:
    from . import discover
    return {w for w in discover._title_words(text or "") if w not in _DAYWORDS and w not in _GENERIC and
            not re.search(r"\d", w)}


def _raw_words(text: str | None) -> set[str]:
    from . import discover
    return set(discover._title_words(text or "")) | {w.lower() for w in re.findall(r"[A-Za-z]+", text or "")}


def content_words(r: dict) -> set[str]:
    return _norm_words(r.get("title") or "")


def _all_words(r: dict) -> set[str]:
    names = " ".join(str(i.get("name") or "") for i in _items(r))
    return _norm_words(" ".join([r.get("title") or "", r.get("summary") or "", names]))


def names_of(r: dict) -> set[str]:
    """The capitalised words inside a's title (not its first word or one after ':' / ','), as content words: the
    names of teams, brands and dishes that tell two offers apart."""
    t = r.get("title") or ""
    out = set()
    for m in re.finditer(r"(?<![:,.;!?]\s)(?<!^)\b([A-Z][a-z]{2,})\b", t):
        if t[:m.start()].strip() == "":
            continue
        out |= _norm_words(m.group(1))
    return out


def _dayparts(r: dict) -> set[str]:
    t = (r.get("title") or "").lower()
    return {p for p in _DAYPART if re.search(rf"\b{p}\b", t)}


_DAY_RX = re.compile(r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?\b|"
                     r"\bweek(?:day|end|night)s?\b|\bdaily\b|\bevery ?day\b|\bnightly\b|\bseven days\b", re.I)
_TIME_RX = re.compile(r"\b\d{1,2}(?::\d\d)?\s?(?:am|pm|a\.m\.|p\.m\.)|\b\d{1,2}:\d\d\b|\bnoon\b|\bmidnight\b|"
                      r"\bclose\b|\bopen\b|\buntil\b", re.I)


def states_window(b: dict) -> bool:
    """b's own words (title or summary) state its window: a day word when it has days, a time when it has hours.
    (Blind reads of 2026-12-07: "Beer buckets from $20 during games" stored on Mondays and "15% off for students" on
    Fridays, days the page ties to another line, were kept over their correct windowless copies.)"""
    t = " ".join([b.get("title") or "", b.get("summary") or ""])
    if _days(b) and not _DAY_RX.search(t):
        return False
    if (b.get("start_time") or b.get("end_time")) and not _days(b) and not _TIME_RX.search(t) and \
            not _DAY_RX.search(t):
        return False
    return True


def days_unplaced(con, did: str | None) -> bool:
    """The writer's field record says b's days were not found on its page (deal_field days, how 'none')."""
    if con is None or not did:
        return False
    try:
        r = con.execute("SELECT how FROM deal_field WHERE deal_id=? AND field='days' ORDER BY ord LIMIT 1",
                        (did,)).fetchone()
    except Exception:  # noqa: BLE001 - a store without the table
        return False
    return bool(r) and r[0] == "none"


def twin_score(a: dict, b: dict) -> float | None:
    """The share of a's content words that b states when windowless row `a` is the same offer as windowed row `b`
    of the same venue (module doc), else None. Pure."""
    from . import discover
    if a is b or not windowless(a) or not windowed(b) or windowless(b):
        return None
    if a.get("scope", "venue") != "venue" or b.get("scope", "venue") != "venue":
        return None
    if a.get("venue_id") != b.get("venue_id"):
        return None
    if discover.label_class(a) != discover.label_class(b):
        return None
    if a.get("code") and b.get("code") and str(a["code"]).lower() != str(b["code"]).lower():
        return None
    if a.get("valid_to") and b.get("valid_to") and a["valid_to"] != b["valid_to"]:
        return None
    if ";" in (b.get("title") or ""):
        return None         # b states two offers in one row ("lunch special $12.95; 10% off when ordered from web")
    if not states_window(b):
        return None         # b's window is not in its own words (a day the model added): it does not win
    bd = _days(b)
    if "days_unstated" not in _basis(a) and bd and len(set(bd)) < 7:
        return None         # a claims every day; b runs on some days only
    pa, pb = _dayparts(a), _dayparts(b)
    if pa and pb and not pa & pb:
        return None
    na, nb = numbers(a), numbers(b)
    if na and not na <= nb:
        return None
    if len(nb) > len(na) + EXTRA_AMOUNTS:
        return None
    qa = _raw_words(a.get("title")) & _QUALIFIERS
    if qa and not qa <= _raw_words(b.get("title")):
        return None
    ia = set(a.get("_items") or []) - {discover.VALUE_MENU_TAG}
    ib = set(b.get("_items") or []) - {discover.VALUE_MENU_TAG}
    if ia and ib and not ia & ib:
        return None
    wa, wb = content_words(a), _all_words(b)
    if not names_of(a) <= wb:
        return None         # a names something b does not ("... on Liberty home games" / "... on Nets home games")
    if not wa:
        # "$16.95 lunch special, daily" / "$16.95 lunch special with soup, daily 12-4pm": nothing but an amount and a
        # daypart, both b's
        return 1.0 if na and pa and pa <= pb else None
    share = len(wa & wb) / len(wa)
    if na:
        return share if share >= WORDS_SHARE else None
    return share if len(wa) >= 2 and share >= WORDS_SHARE_BARE else None


def _keep_order(b: dict) -> tuple:
    from . import discover
    return discover.keeper_order({**b, "_days": _days(b), "_items": b.get("_items") or []})


def twin_of(a: dict, rows: list[dict], con=None) -> dict | None:
    """The windowed row of `rows` that windowless `a` is a copy of (the best word share, then dedupe's keeper order),
    or None."""
    best = []
    for b in rows:
        if b.get("deal_id") == a.get("deal_id") or (b.get("status") or "active") != "active":
            continue
        s = twin_score(a, b)
        if s is not None and not days_unplaced(con, b.get("deal_id")):
            best.append((-s, _keep_order(b), b))
    if not best:
        return None
    best.sort(key=lambda x: (x[0], x[1]))
    return best[0][2]


def twins_of(b: dict, rows: list[dict], con=None) -> list[dict]:
    """The windowless rows of `rows` that are copies of windowed `b` (each one's best twin being b)."""
    out = []
    for a in rows:
        if a.get("deal_id") == b.get("deal_id") or (a.get("status") or "active") != "active" or not windowless(a):
            continue
        if twin_score(a, b) is None or days_unplaced(con, b.get("deal_id")):
            continue
        t = twin_of(a, [x for x in rows if x is not a] + ([b] if not any(x is b for x in rows) else []), con)
        if t is not None and t.get("deal_id") == b.get("deal_id"):
            out.append(a)
    return out


def owner_decided(con, ids) -> set[str]:
    ids, out = [i for i in ids if i], set()
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        try:
            out |= {r[0] for r in con.execute(f"SELECT DISTINCT deal_id FROM deal_override WHERE deal_id IN "
                                              f"({','.join('?' * len(part))})", part)}
        except Exception:  # noqa: BLE001 - a store without the table: no owner decisions
            return set()
    return out


def fold(con, drop: str, keep: str, *, source: str, reason: str) -> bool:
    """Fold windowless row `drop` into windowed `keep`: status 'rejected' (writer.set_status, logged), meta dup:<drop>
    = keep. Its evidence stays on it (undo needs nothing else). Caller commits. False when drop is not active."""
    from . import writer
    r = con.execute("SELECT status FROM deals WHERE deal_id=?", (drop,)).fetchone()
    if r is None or r[0] != "active":
        return False
    writer.set_status(con, drop, "rejected", source=source, reason=reason)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (DUP_KEY + drop, keep))
    return True


def add_evidence(con, keep: str, ev: list[dict], trust: str | None = None) -> None:
    """A new windowless row's sources onto its windowed twin, as unconfirmed evidence (page_confirmed 0): the twin
    keeps citing the page that states its window (tiers.cited picks the newest CONFIRMED own page; review: a
    confirmed teaser moved the cite to the home page, which states no days). Trust is not touched. Caller commits."""
    for e in ev or []:
        con.execute("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?,?,?,?)",
                    (keep, e.get("url"), e.get("host"), e.get("kind"), (e.get("quote") or "")[:160] or None,
                     e.get("source_date"), 0, e.get("checked_at")))


# ------------------------------------------------------------------------------------------------ the store-only job
def plan(con, venue_ids: list[str] | None = None) -> dict:
    """Every active windowless venue row with an active windowed twin at its venue: {rows: [{deal_id, keep, venue,
    title, keep_title, keep_when, share}], counts}. Reads only."""
    from . import discover
    if venue_ids is None:
        venue_ids = [r[0] for r in con.execute(
            "SELECT venue_id FROM deals WHERE status='active' AND scope='venue' AND venue_id IS NOT NULL "
            "GROUP BY venue_id HAVING COUNT(*) > 1")]
    names = {}
    out, split, skipped = [], 0, Counter()
    for vid in venue_ids:
        rows = [r for r in discover._existing(con, "venue", vid) if r.get("status") == "active"]
        if len(rows) < 2:
            continue
        seen_split = set()
        for i, x in enumerate(rows):
            for y in rows[i + 1:]:
                if (x["title"] or "").strip().lower() == (y["title"] or "").strip().lower() and _days(x) and _days(y) \
                        and not set(_days(x)) & set(_days(y)) and x["deal_id"] not in seen_split:
                    split += 1
                    seen_split.add(x["deal_id"])
        for a in rows:
            if not windowless(a):
                continue
            b = twin_of(a, rows, con)
            if b is None:
                continue
            if vid not in names:
                v = con.execute("SELECT name FROM venues WHERE venue_id=?", (vid,)).fetchone()
                names[vid] = v[0] if v else None
            out.append({"deal_id": a["deal_id"], "keep": b["deal_id"], "venue_id": vid, "venue": names[vid],
                        "title": a["title"], "keep_title": b["title"],
                        "keep_when": [_days(b), b.get("start_time"), b.get("end_time")],
                        "share": round(twin_score(a, b) or 0, 2)})
    owner = owner_decided(con, [o["deal_id"] for o in out] + [o["keep"] for o in out])
    kept = []
    for o in out:
        if o["deal_id"] in owner or o["keep"] in owner:
            skipped["owner_decided"] += 1
            continue
        kept.append(o)
    # a row kept by one fold is never itself folded by another (keepers are windowed, folds windowless: disjoint)
    return {"rows": kept, "rows_planned": len(kept), "venues_read": len(venue_ids), "split_siblings": split,
            "skipped": dict(skipped)}


def apply(con, p: dict, log: str) -> dict:
    """Fold every planned row, one JSON line each to `log` (new file). Caller holds the locks; commits."""
    from . import store
    done = Counter()
    with open(log, "x") as f:
        for o in p["rows"]:
            k = con.execute("SELECT status FROM deals WHERE deal_id=?", (o["keep"],)).fetchone()
            if k is None or k[0] != "active":
                done["keeper_gone"] += 1
                continue
            prev = con.execute("SELECT v FROM meta WHERE k=?", (DUP_KEY + o["deal_id"],)).fetchone()
            if not fold(con, o["deal_id"], o["keep"], source=SOURCE,
                        reason=f"windowless twin of {o['keep']} (the same offer with its window)"):
                done["not_active"] += 1
                continue
            f.write(json.dumps({"kind": "apply", "at": store.now_iso(), "deal_id": o["deal_id"], "keep": o["keep"],
                                "meta_before": prev[0] if prev else None, "title": o["title"],
                                "keep_title": o["keep_title"]}) + "\n")
            done["folded"] += 1
    con.commit()
    return dict(done)


def undo(con, log: str) -> dict:
    """Put back every row of `log` that is still the job's fold (rejected, meta dup naming the same keeper). Commits."""
    from . import store, writer
    done = Counter()
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e.get("kind") != "apply":
            continue
        r = con.execute("SELECT status FROM deals WHERE deal_id=?", (e["deal_id"],)).fetchone()
        m = con.execute("SELECT v FROM meta WHERE k=?", (DUP_KEY + e["deal_id"],)).fetchone()
        if r is None or r[0] != "rejected" or m is None or m[0] != e["keep"]:
            done["changed_since"] += 1
            continue
        writer.set_status(con, e["deal_id"], "active", source=SOURCE, reason="window-twins --undo")
        if con.execute("SELECT status FROM deals WHERE deal_id=?", (e["deal_id"],)).fetchone()[0] != "active":
            done["not_restorable"] += 1     # (review) set_status keeps an out-of-scope venue's row down: marker stays
            continue
        if e.get("meta_before") is None:
            con.execute("DELETE FROM meta WHERE k=?", (DUP_KEY + e["deal_id"],))
        else:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (DUP_KEY + e["deal_id"], e["meta_before"]))
        done["undone"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **done}) + "\n")
    return dict(done)


def add_parser(sub) -> None:
    x = sub.add_parser("window-twins", help="(2026-12-07, atlas/window_twins.py) store-only: fold a venue's windowless "
                                            "copy of an offer stored with its window (the windowed row stays); dry "
                                            "run unless --apply (log, undo)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None, help="--apply: the log to write (new file); --undo: the log to read")
    x.add_argument("--report", default=None, help="write every planned pair to this JSON file")
    x.add_argument("--no-backup", action="store_true", help="--apply / --undo on a scratch copy: skip the backup")


def cli(a) -> int:
    from . import onboard, refresh, store
    con = store.connect()
    mode = "apply" if a.apply else "undo" if a.undo else "dry-run"
    if mode == "undo" and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"window-twins-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if mode == "apply" and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": mode, "write_rule_on": on()}
    if mode == "dry-run":
        p = plan(con)
        if a.report:
            open(a.report, "w").write(json.dumps(p, indent=1, default=str))
        res.update({k: v for k, v in p.items() if k != "rows"})
        res["sample"] = [{"fold": o["title"][:70], "into": o["keep_title"][:70], "venue": o["venue"]}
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
                p = plan(con)                                       # chosen again inside the locks
                if a.report:
                    open(a.report, "w").write(json.dumps(p, indent=1, default=str))
                os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                res.update({"planned": p["rows_planned"], "applied": apply(con, p, log), "log": log})
            else:
                res.update(undo(con, a.log))
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
