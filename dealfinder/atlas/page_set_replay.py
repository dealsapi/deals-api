"""`jobs page-set-replay` (2026-11-29; docs/DECISIONS.md "Recovering held and refused page-set offers").

Re-runs the page-set reconcile from SAVED model answers under today's rules, for pages a page-set read decided
before: no fetch, no model call (store-only), idempotent (a replay of a replay changes nothing). And, with
--second-look, one model call per page that still has page-set-held rows (the "second look" below; model, no fetch).

Saved answers: a directory of JSON files, one per page, as the whole-store re-read of 2026-11-27 wrote them
({url, text_hash, owner, today, status, parts: [{part_hash, answer}], skip_ids}). A page is replayed only when its
newest stored text (page_set.stored_text) hashes to the answer's text_hash and every part's hash matches: the answer
is about exactly that text. Anything else is skipped and reported (text_changed / part_mismatch).

Replay (page_set.read_page(replay=True)): the same answer decided again is not a second page-set read, so a row it
held stays held with its clock unchanged (never retired here); a row the old rules held and today's leave alone is
released; a rewrite or new offer ingest refused before goes through today's admission rule (page_set.admit_of /
rewrite_rule); offers the cleaner merged or dropped by mistake come back.

Second look (for rows still held after the replay: verdict 'absent' under a page-set hold, active, this page's own
rows, no owner decision): one call with the page text and the held rows' titles and quotes, asking, for each, whether
the page CURRENTLY states that offer and, if so, its exact lines and structured terms (page_set's offer shape). A row
is released only when the answer's quotes are on the page word for word (page_set.clean_offer), it states a price, a
discount or a freebie in those lines, and it is the same offer as the row (not page_set.swapped / _unrelated):
    same terms as the row        -> confirmed (deal_refresh 'present', how pageset:second_look)
    other terms                  -> rewritten to the confirmed terms (ingest, as a checked page-set rewrite;
                                    page_set.rewrite_rule's refusals hold it)
    the terms of a served row    -> collapsed into that row (expired as its duplicate), never served twice
Everything else stays held. Answers are saved (--second-look-answers DIR) so a later run, or --apply after a dry
run, reuses them instead of asking again."""
from __future__ import annotations

import concurrent.futures as cf
import glob
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import page_set as P


def second_look_on() -> bool:
    """(B-prime, 2026-11-29) The second look is off by default: in the blind A/B 45 of the 71 rows it released were
    right (confirmed 18 of 33, rewritten 27 of 38), under the 88% bar. ATLAS_PAGE_SET_SECOND_LOOK=1 runs it."""
    return os.environ.get("ATLAS_PAGE_SET_SECOND_LOOK", "0").strip() == "1"


def _th(s: str | None) -> str:
    return hashlib.sha256((s or "").encode()).hexdigest()


def load_answer(path: str) -> dict | None:
    try:
        a = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(a, dict) or not a.get("url"):
        return None
    if isinstance(a.get("parts"), str):          # an older writer kept parts as a repr: not replayable
        return None
    return a


def answers_in(d: str) -> dict[str, str]:
    """{url: path} of the answer files in a directory (the newest file wins for a url)."""
    out: dict[str, tuple[float, str]] = {}
    for f in glob.glob(os.path.join(d, "*.json")):
        try:
            a = json.loads(Path(f).read_text())
            u = a.get("url")
        except (OSError, ValueError):
            continue
        if u:
            m = os.path.getmtime(f)
            if u not in out or m > out[u][0]:
                out[u] = (m, f)
    return {u: f for u, (m, f) in out.items()}


def _new_res() -> dict:
    return {"deals": {"confirmed": {}, "absent_first": 0, "absent_again": 0, "expired": 0, "unread": 0,
                      "pages_with_deals": 0}, "rereads": {"done": 0, "not_done": 0}, "calls": 0, "cost_usd": 0.0}


def writer_now() -> str:
    from . import writer
    return writer.now_us()


def _today_of(con, owner: str | None) -> datetime:
    from . import discover
    v = con.execute("SELECT lat, lon FROM venues WHERE venue_id=?", (owner,)).fetchone() if owner else None
    if v and v[0] is not None:
        try:
            return discover._local_today(v[0], v[1])
        except Exception:  # noqa: BLE001
            pass
    return datetime.now(timezone.utc)


ANSWER_GRACE_H = 3.0     # (review of #87) the read that saved an answer applied it within this long of its "at"


def _iso_plus(at: str, hours: float) -> str | None:
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    from datetime import timedelta
    return (t + timedelta(hours=hours)).astimezone(timezone.utc).isoformat(timespec="seconds")


def replay_runs(con) -> list[list]:
    """[[start, end], ...]: the times this job's --apply runs wrote (meta 'psreplay_runs'; end is the last page's
    commit). Reads only."""
    try:
        r = con.execute("SELECT v FROM meta WHERE k='psreplay_runs'").fetchone()
        v = json.loads(r[0]) if r and r[0] else []
    except (ValueError, Exception):  # noqa: BLE001
        return []
    return [x for x in v if isinstance(x, list) and len(x) == 2 and x[0]]


def _run_mark(con, start: str, end: str | None) -> None:
    """Record (or extend) this run's [start, end] in meta 'psreplay_runs'. Writes; the caller commits."""
    runs = [x for x in replay_runs(con) if x[0] != start]
    runs.append([start, end])
    con.execute("INSERT OR REPLACE INTO meta VALUES ('psreplay_runs', ?)", (json.dumps(runs[-200:]),))


def _in_runs(t: str, runs: list[list]) -> bool:
    return any(t >= s and (e is None or t <= e) for s, e in runs)


def newer_decision(con, a: dict, grace_h: float | None = None, now: str | None = None) -> str | None:
    """(review of #87) Why the page was decided AFTER this answer, or None. A saved answer is replayed only on a page
    nothing has decided since the read that saved it: the morning refresh's second page-set reads (and catch-up,
    rolling, discovery) decide pages again on the SAME text, and replaying the older answer over them would hold the
    rows they added and rewrite back the rows they rewrote. Newer = after the answer's "at" plus ANSWER_GRACE_H (the
    saving read's own apply), and not written by this job (its --apply runs, start to last commit: meta
    'psreplay_runs', the current run's start recorded before its first page):
      a row of the page linked then (deal_refresh.linked_at), a page-set verdict on a row checked then, or a change
      recorded on a row then (deal_change, any source).
    An answer with no "at" cannot be placed in time: treated as newer (skipped). A refresh or catch-up running at the
    same time as an --apply run would be taken for the replay: never run them together. Reads only."""
    at = a.get("at")
    if not at:
        return "no_answer_time"
    cut = _iso_plus(at, ANSWER_GRACE_H if grace_h is None else grace_h)
    if cut is None:
        return "no_answer_time"
    runs = replay_runs(con)
    ids = [x["deal_id"] for x in P.page_rows(con, a["url"])]
    for i in range(0, len(ids), 400):
        q = ids[i:i + 400]
        qm = ",".join("?" * len(q))
        for lk, how, ck, va in con.execute(f"SELECT linked_at, how, checked_at, verdict_at FROM deal_refresh WHERE "
                                           f"deal_id IN ({qm})", q):
            ts = [lk] + ([ck, va] if str(how or "").startswith("pageset") else [])
            if any(t and str(t) > cut and not _in_runs(str(t), runs) for t in ts):
                return "row_decided_since"
        for (t,) in con.execute(f"SELECT at FROM deal_change WHERE (old_deal_id IN ({qm}) OR new_deal_id IN ({qm})) "
                                f"AND at > ?", q + q + [cut]):
            if not _in_runs(str(t), runs):
                return "row_changed_since"
    return None


def check_answer(con, a: dict, now: str | None = None) -> tuple[str | None, str | None, list]:
    """(text, why not, saved parts): the page's stored text when the answer is about exactly it and nothing decided
    the page since (newer_decision), else why not."""
    if a.get("status") != "ok":
        return None, f"not_decided:{a.get('status')}", []
    parts = a.get("parts")
    if not isinstance(parts, list) or not parts:
        return None, "not_decided:no_parts", []
    text, _where = P.stored_text(con, a["url"])
    if not text or _th(text) != a.get("text_hash"):
        return None, "skipped:text_changed", []
    newer = newer_decision(con, a, now=now)
    if newer:
        return None, f"skipped:newer_decision:{newer}", []
    return text, None, parts


# ---- (2026-11-30, docs/DECISIONS.md "A replayable page-set log") `--log`: a morning's page-set log as the answers
# The morning refresh logs, for every page-set read since 2026-12-01, each part's hash and the model's answer as given,
# the page body's sha256, the venue-local date and the skipped ids (page_set.read_page). An entry with them is the same
# answer `--answers` replays, except that its parts were cut from the body the refresh fetched, not from the stored
# visible text: the body is taken from page_raw (the copy's own, or a read-only --raw-db such as a post-refresh copy)
# when its sha256 matches; no body, no replay. (review of #95) page_raw alone almost never has it: the refresh's
# prune_raw drops the body of every page it decided at the end of the run. So the body kept beside the log
# (page_set.log_body: <log folder>/page-set-bodies/<sha256>.html.gz, 7 days) is the usual source.
LOG_KEYS = ("parts", "raw_sha256", "today")


def log_entries(path: str) -> tuple[list[dict], dict]:
    """(answers, counts): the replayable entries of a page-set log in log order (answer dicts as `--answers` holds,
    plus raw_sha256 / today), and why the others are not ({not_replayable_log: n, error_read: n, ...}). Pure (reads
    the file)."""
    out, why = [], {}
    with open(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                why["unreadable_line"] = why.get("unreadable_line", 0) + 1
                continue
            if not isinstance(e, dict) or not e.get("url"):
                continue
            if any(k not in e for k in LOG_KEYS):
                why["not_replayable_log"] = why.get("not_replayable_log", 0) + 1
                continue
            if e.get("status") != "ok":
                why["error_read"] = why.get("error_read", 0) + 1
                continue
            if e.get("replay"):
                why["was_a_replay"] = why.get("was_a_replay", 0) + 1
                continue
            out.append({"url": e["url"], "owner": e.get("owner"), "at": e.get("at"), "status": "ok",
                        "parts": e["parts"], "raw_sha256": e["raw_sha256"], "today": e["today"],
                        "skip_ids": e.get("skip_ids") or [], "page_hash": e.get("page_hash"), "_from_log": True})
    return out, why


def _asread_key(a: dict) -> str:
    """(review of #95) meta key marking a log entry applied with --as-read on this store."""
    return "psasread:" + _th(json.dumps([a.get("url"), a.get("at"), a.get("raw_sha256"), a.get("page_hash")]))[:24]


def raw_of(cons: list, url: str, sha: str) -> str | None:
    """The page body whose sha256 is `sha`, from page_raw of the first connection that has it. Reads only."""
    import zlib
    for c in cons:
        if c is None:
            continue
        try:
            r = c.execute("SELECT raw FROM page_raw WHERE url=?", (url,)).fetchone()
        except Exception:  # noqa: BLE001 - a store without page_raw
            continue
        if not r or not r[0]:
            continue
        try:
            body = zlib.decompress(r[0]).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            body = r[0].decode("utf-8", "ignore") if isinstance(r[0], bytes) else str(r[0])
        if _th(body) == sha:
            return body
    return None


def check_log_entry(con, a: dict, raw_con=None, now: str | None = None) -> tuple[str | None, str | None, list]:
    """(body, why not, parts) for a log entry: its body by sha256 (raw_of), and nothing decided the page since the
    read that logged it (newer_decision, as for `--answers`)."""
    if not isinstance(a.get("parts"), list) or not a["parts"]:
        return None, "not_decided:no_parts", []
    body = raw_of([con, raw_con], a["url"], a["raw_sha256"])
    if body is None:    # (review of #95) the body kept beside the log (page_set.log_body): the refresh prunes page_raw
        body = P.logged_body(a.get("_bodies"), a["raw_sha256"])
    if body is None:
        return None, "skipped:raw_missing", []
    newer = newer_decision(con, a, now=now)
    if newer:
        return None, f"skipped:newer_decision:{newer}", []
    return body, None, a["parts"]


def replay_one(con, a: dict, *, now: str, apply: bool, rep=None, log=None, raw_con=None, as_read: bool = False) -> dict:
    """One page: its saved answer reconciled again under today's rules. apply=False: the decisions only (nothing
    written). Returns {outcome, counts | decisions}. A log entry (`--log`) brings its own body (by sha256) and date.
    as_read (review of #95, `--log --as-read`): the logged read decided again AS THE READ it was (read_page
    replay=False, dated at the entry's `at`): first absences, empty-set holds and second-absence retirements are made as
    the morning made them, so a copy taken before the morning ends where the morning did (see DECISIONS)."""
    as_read = bool(as_read and a.get("_from_log") and a.get("at"))
    dec_now = a["at"] if as_read else now      # (the guards below still run at the job's own time)
    url = a["url"]
    if a.get("_from_log"):
        raw, why, saved = check_log_entry(con, a, raw_con, now=now)
        if why:
            return {"url": url, "outcome": why}
    else:
        text, why, saved = check_answer(con, a, now=now)
        if why:
            return {"url": url, "outcome": why}
        raw = P.text_to_raw(text)
    k = {"i": 0}

    def asker(venue, u, part, today, note):
        i = k["i"]
        k["i"] += 1
        if i >= len(saved) or saved[i].get("part_hash") != _th(part):
            return None, {"error": "replay: part mismatch"}
        return saved[i].get("answer"), {"cost_usd": 0}
    owner = a.get("owner")
    today_dt = _today_of(con, owner)
    if a.get("_from_log") and a.get("today"):
        try:    # (the venue-local date the logged read was made on)
            today_dt = datetime.fromisoformat(f"{a['today']}T12:00:00+00:00")
        except ValueError:
            pass
    if not apply:
        blocks = P.page_blocks(raw)
        rows = [r for r in P.page_rows(con, url) if r["deal_id"] not in set(a.get("skip_ids") or ())]
        ch = P.chunks(blocks, [r.get("r_quote") for r in rows if r.get("status") == "active"])
        answers = []
        for part in ch["parts"]:
            got, m = asker(None, url, part, today_dt, "")
            if got is None:
                return {"url": url, "outcome": "error:part_mismatch"}
            answers.append(got)
        cs = P.clean_set(answers, blocks)
        venues = {}
        for vid in {r.get("venue_id") for r in rows} | {owner}:
            if vid:
                x = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
                venues[vid] = dict(x) if x else None
        idx = P.page_index(blocks)
        decs = P.reconcile(con, url, owner, cs["offers"], rows, dec_now, venues, page_idx=idx, replay=not as_read,
                           replay_since=a.get("at"),
                           sibling_check=P.sibling_checker(con, url, owner, None, today_dt.date()),
                           sibling_terms=P.sibling_terms_checker(con, url, owner, None))
        today = today_dt.strftime("%Y-%m-%d")
        rows_by = {r["deal_id"]: r for r in rows}
        out = []
        for d in decs:
            d.pop("_dec", None)
            o = cs["offers"][d["offer"]] if d.get("offer") is not None else None
            if o is not None:
                d["offer_title"] = o["title"]
                if d["action"] in ("rewrite", "revive") and d.get("deal_id") in rows_by:
                    r = rows_by[d["deal_id"]]
                    d["rule"] = P.rewrite_rule(o, r, P.row_windows(con, r), idx, today)["action"]
                elif d["action"] == "new":
                    adm = P.admit_of(o, idx, today)
                    d["admit_evidence"] = adm and adm.get("evidence")
            out.append(d)
        return {"url": url, "outcome": "dry_run", "decisions": out,
                "counts": {x: sum(1 for d in out if d["action"] == x) for x in {d["action"] for d in out}}}
    ph = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (url,)).fetchone()
    try:
        r = P.read_page(con, {"url": url, "owner": owner}, raw, today_dt=today_dt, now=dec_now,
                        page_hash=(a.get("page_hash") if a.get("_from_log") else None) or (ph or [None])[0],
                        res=_new_res(), rep=rep, skip_ids=a.get("skip_ids") or (),
                        asker=asker, replay=not as_read, replay_since=a.get("at"))
        _run_mark(con, now, writer_now())   # (review of #87) this run's writes so far (newer_decision)
        con.commit()
    except Exception as ex:  # noqa: BLE001 - one page's failure is reported; the run goes on
        con.rollback()
        return {"url": url, "outcome": "error:exception", "error": f"{type(ex).__name__}: {ex}"[:300]}
    if r.get("error"):
        e = str(r["error"])
        return {"url": url, "outcome": "error:part_mismatch" if e.startswith("replay: part mismatch") else
                f"not_decided:{e.split(':')[0][:40]}", "error": e[:200]}
    return {"url": url, "outcome": "replayed", "counts": r.get("counts") or {}}


# ------------------------------------------------------------------------------------------------ the second look
SECOND_PROMPT = """Today is {weekday} {today}. Below is the visible text of one page of a restaurant or bar's own \
website, read recently (lower-cased, one text block per line), and {n} offer(s) we have on record for this page that \
a first reading of the page did not list.

Venue: {venue} | address: {addr} | page: {url}

For EACH recorded offer, decide whether this page CURRENTLY states that same offer (the same items with the same \
price, discount or freebie; its days and hours may be worded differently on the page).
- stated: true only when the page text below states it now. false when the page does not state it, states it only as \
a regular menu price with no special price, discount or freebie, only as an event or times with no price or discount, \
only for a past date, or only in a customer review.
- why: one short sentence.
- offer: when stated, the offer as the page states it NOW, else null:
  label (what it is, with its prices, without days or hours, at most 70 characters), kind, deal_type, items (each \
item with its stated price, null when none, and regular price when stated), windows (one entry per distinct schedule: \
days as numbers Mon=0 .. Sun=6 from the day heading it sits under, or null when the page states none; start and end \
HH:MM 24h or null; never copy one day's hours to another day), valid_from / valid_to (ISO dates for an offer on \
stated dates only, else null), gates (from: {gates}; [] when none), conditions (or null), locations ([] unless the page \
limits it to some locations), quotes: the exact lines copied character for character from the page text that state \
it (its items and prices, and the line or heading with its days and hours).

RECORDED OFFERS:
{rows}

PAGE TEXT:
{text}"""


def second_schema() -> dict:
    off = P.schema()["properties"]["offers"]["items"]
    return {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"n": {"type": "integer"}, "stated": {"type": "boolean"},
                                         "why": {"type": "string"}, "offer": {"anyOf": [off, {"type": "null"}]}},
        "required": ["n", "stated", "why", "offer"]}}}, "required": ["rows"]}


SECOND_KEY = "pageset-second:" + hashlib.sha1(SECOND_PROMPT.encode()).hexdigest()[:8]


def held_rows(con, url: str) -> list[dict]:
    """The page's rows a page-set read holds (verdict 'absent', a page-set hold), active, linked to this page, no
    owner decision. Reads only."""
    return [r for r in P.page_rows(con, url) if r.get("status") == "active" and P._here(r, url) and
            not r.get("_override") and r.get("r_verdict") == "absent" and r.get("r_how") in P.HELD_HOWS]


def second_text(blocks: list[str], quotes: list[str], cap: int | None = None) -> str:
    """The page text sent: the whole page when it fits `cap`; else the page's sections holding a held row's quote
    (each opened by the headings in force above it), then the other offer sections, up to `cap`. Pure."""
    cap = cap or P.CHUNK_CHARS
    full = "\n".join(blocks)
    if len(full) <= cap:
        return full
    kq = [P._tight(q) for q in quotes if q and len(P._tight(q)) >= 8]
    secs = P.sections(blocks)
    first, rest = [], []
    for s in secs:
        body = "\n".join(blocks[s["start"]:s["end"]])
        txt = ("[headings above: " + " > ".join(s["heads"]) + "]\n" if s["heads"] else "") + body
        if any(q in P._tight(body) for q in kq):
            first.append(txt)
        elif P._SIG.search(body):
            rest.append(txt)
    out, n = [], 0
    for t in first + rest:
        if n + len(t) + 5 > cap:
            if not out:
                out.append(t[:cap])
            break
        out.append(t)
        n += len(t) + 5
    return "\n...\n".join(out)


def second_prompt(venue: dict, url: str, rows: list[dict], text: str, today: datetime) -> str:
    from . import discover
    lines = []
    for n, r in enumerate(rows, 1):
        lines.append(f"{n}. {r.get('title') or '?'} | quote on record: \"{(r.get('r_quote') or '')[:300]}\"")
    return SECOND_PROMPT.format(weekday=today.strftime("%A"), today=today.strftime("%Y-%m-%d"), n=len(rows),
                                venue=venue.get("name") or "?", addr=venue.get("addr") or "unknown", url=url,
                                gates=", ".join(discover.GATE_VOCAB), rows="\n".join(lines), text=text)


def ask_second(prompt: str) -> tuple[dict | None, dict]:
    """One second-look call (llm.extract, `claude -p` subscription path only)."""
    from .. import llm
    from . import discover
    meta: dict = {}
    if llm.backend() != "cli":
        meta["error"] = f"the second look runs on the claude -p subscription path only (DEALFINDER_LLM={llm.backend()})"
        return None, meta
    try:
        got = llm.extract(prompt, second_schema(), model=P.MODEL, timeout=discover.EXTRACT_TIMEOUT_S, meta=meta,
                          offpath=True)
    except Exception as ex:  # noqa: BLE001
        meta["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return None, meta
    if not isinstance(got, dict) or not isinstance(got.get("rows"), list):
        meta["error"] = "no rows list"
        return None, meta
    return got, meta


def has_stated_term(o: dict) -> bool:
    """The confirmed offer states a price, discount or freebie in its own quote lines. Pure."""
    q = " ".join(o.get("quotes") or [])
    if any(isinstance(i.get("price"), (int, float)) and i["price"] > 0 for i in o.get("items") or []) and \
            P.prices_in_quotes(o):
        return True
    return bool(P._TERM.search(q))


def _served_rows(con, url: str, exclude: set) -> list[dict]:
    """The page's active rows that are served (not held, no expiring verdict), this page's or another's."""
    return [r for r in P.page_rows(con, url) if r.get("status") == "active" and r["deal_id"] not in exclude and
            r.get("r_verdict") not in ("absent", "expiring", "expired") and r.get("_override") not in ("rejected", "held")]


def _dup_of(c, s, sws):
    return P.dup_of(c, s, sws, loose=True)     # (the second look's test; a new offer folds by the strict one)


def second_decide(con, url: str, rows: list[dict], answer: dict, blocks: list[str], today: str,
                  own_blocks: list[str] | None = None, other_pages: dict | None = None) -> list[dict]:
    """The second look's decisions for one page ([{deal_id, action, why, offer?, keep?}]; actions: confirm,
    rewrite, duplicate, held). `blocks`: the page's and its rows' other cited pages' text (quotes are checked against
    all of it); `own_blocks`: the page's own (a rewrite's quotes must be there). Reads only."""
    idx = P.page_index(blocks)
    own_idx = P.page_index(own_blocks) if own_blocks is not None else idx
    by_n = {}
    for x in (answer or {}).get("rows") or []:
        if isinstance(x, dict) and isinstance(x.get("n"), int):
            by_n.setdefault(x["n"], x)
    held_ids = {r["deal_id"] for r in rows}
    served = _served_rows(con, url, held_ids)
    released: list[tuple[dict, dict]] = []       # (row, offer) released on this page so far
    out = []
    for n, r in enumerate(rows, 1):
        did = r["deal_id"]
        x = by_n.get(n)
        base = {"deal_id": did, "title": r.get("title")}
        if not x or not x.get("stated") or not isinstance(x.get("offer"), dict):
            out.append(dict(base, action="held", why="second look: " + str((x or {}).get("why") or "not stated")[:200]))
            continue
        c, why = P.clean_offer(x["offer"], idx)
        if c is None:
            out.append(dict(base, action="held", why=f"second look: the confirmed offer fails the page checks ({why})"))
            continue
        if not has_stated_term(c):
            out.append(dict(base, action="held", why="second look: no price, discount or freebie in its own lines"))
            continue
        if P.swapped(c, r) or P._unrelated(c, r):
            out.append(dict(base, action="held", why="second look: the confirmed offer names other things than the row"))
            continue
        if c.get("valid_to") and c["valid_to"] < today:
            out.append(dict(base, action="held", why=f"second look: dated to {c['valid_to']}: over"))
            continue
        if not P.applies_to(c, _venue(con, r.get("venue_id"))):
            out.append(dict(base, action="held", why="second look: limited to other locations"))
            continue
        dup = None
        for s in served + [rr for rr, _ in released]:
            if (s.get("venue_id") or "") != (r.get("venue_id") or ""):
                continue
            if _dup_of(c, s, P.row_windows(con, s)):
                dup = s
                break
        if dup is not None:
            out.append(dict(base, action="duplicate", keep=dup["deal_id"], offer=c,
                            why=f"second look: the page states it, and served row {dup['deal_id']} already carries it"))
            continue
        diff = P.same_terms(c, r, P.row_windows(con, r))
        cite = None
        if not all(P.quote_on(q, own_idx) for q in c["quotes"]):
            # (2026-11-29) stated on one of the row's OTHER cited pages: a rewrite cites that page (the row already
            # cites it), with that page's text; quotes split over pages are not enough
            cite = next((u for u, ob in (other_pages or {}).items()
                         if all(P.quote_on(q, P.page_index(ob)) for q in c["quotes"])), None)
            if cite is None:
                # its times on the page read and its prices on a cited menu page (labelled H005, H011): the cited
                # page that holds its price line (the stored quote, page_set.evidence_quote) is the one cited
                eq = P.evidence_quote(c)
                own_eq = P.quote_on(eq, own_idx)
                if not own_eq:
                    cite = next((u for u, ob in (other_pages or {}).items() if P.quote_on(eq, P.page_index(ob))), None)
            if cite is None and not (all(P.quote_on(q, own_idx) for q in c["quotes"]) or own_eq):
                out.append(dict(base, action="held", why="second look: its price line is not on a page the row cites"))
                continue
        where = f" on {cite}" if cite else ""
        if not diff:
            out.append(dict(base, action="confirm", offer=c, cite=cite,
                            why=f"second look: stated{where} with the same terms"))
        else:
            out.append(dict(base, action="rewrite", offer=c, diff=diff, cite=cite,
                            why=f"second look: stated{where} with other terms: " + "; ".join(diff)))
        released.append((dict(r, title=c["title"], items=json.dumps(c["items"])), c))
    return out


def _venue(con, vid):
    if not vid:
        return None
    v = con.execute("SELECT * FROM venues WHERE venue_id=?", (vid,)).fetchone()
    return dict(v) if v else None


def second_apply(con, url: str, rows: list[dict], decisions: list[dict], *, raw: str, now: str, today: str,
                 rep=None) -> dict:
    """Carry out second_decide's decisions. Writes (ingest commits; the caller commits the rest)."""
    from . import refresh, tiers, writer
    counts: dict[str, int] = {}
    rows_by = {r["deal_id"]: r for r in rows}
    text = None
    try:
        from . import verify
        text = verify.page_text(raw)[:300_000]
    except Exception:  # noqa: BLE001
        text = None
    for d in decisions:
        did, a = d["deal_id"], d["action"]
        r = rows_by.get(did)
        outcome = None
        if a == "confirm":
            res = _new_res()
            ph = con.execute("SELECT page_hash FROM page_watch WHERE url=?", (url,)).fetchone()
            refresh._present(con, {"deal_id": did}, url, "pageset:second_look", (ph or [None])[0], now, text, res, tiers)
            P.write_schedule(con, did, d["offer"])
            outcome = "released (confirmed)"
        elif a == "rewrite":
            c_url, c_raw, c_text = url, raw, text
            if d.get("cite"):
                t2, _w = P.stored_text(con, d["cite"])
                c_url, c_raw = d["cite"], P.text_to_raw(t2 or "")
                c_text = (t2 or "")[:300_000]
            pre = P.rewrite_rule(d["offer"], r, P.row_windows(con, r), P.page_index(P.page_blocks(c_raw)), today)
            if pre["action"] != "rewrite":
                a, outcome = "held", f"held: {pre['why']}"
            else:
                res = {"deals": {"confirmed": {}, "expired": 0}}
                got = P.apply(con, c_url, r.get("venue_id"), [d["offer"]],
                              [{"action": "rewrite", "deal_id": did, "offer": 0, "why": d["why"][:300]}], raw=c_raw,
                              page_text=c_text, page_hash=None, now=now, today=today, res=res, rows=[r])
                res0 = (got.get("results") or [{}])[0]
                if (got.get("counts") or {}).get("rewritten"):
                    con.execute("UPDATE deal_refresh SET how='pageset:second_look' WHERE deal_id=?", (did,))
                    outcome = "released (rewritten): " + str(res0.get("outcome"))
                else:
                    a, outcome = "held", "held: rewrite not stored: " + str(res0.get("outcome"))
        elif a == "duplicate":
            before = writer.terms_of(con, did)
            writer.set_status(con, did, "expired", source=P.SOURCE, reason=f"pageset second look: duplicate of {d['keep']}",
                              url=url, checked_at=now)
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{did}", f"pageset_duplicate:{d['keep']}"))
            con.execute("UPDATE deal_refresh SET verdict='expired', checked_at=?, reason=? WHERE deal_id=?",
                        (now, f"pageset second look: duplicate of {d['keep']}", did))
            writer.log_change(con, did, "replaced", P.SOURCE, before, writer.terms_of(con, d["keep"]), url,
                              reason="pageset second look: another served row carries the same offer",
                              extractor=SECOND_KEY, new_id=d["keep"])
            outcome = "collapsed"
        counts[a] = counts.get(a, 0) + 1
        d["outcome"] = outcome
        if rep:
            rep.write(json.dumps({"second_look": True, "url": url, **{k: v for k, v in d.items() if k != "offer"},
                                  "offer_title": (d.get("offer") or {}).get("title"), "at": now}, default=str) + "\n")
    return counts


def second_look_page(con, url: str, *, now: str, apply: bool, saved_dir: str | None, asker=None,
                     prepared: dict | None = None, rep=None) -> dict:
    """The second look for one page: its held rows, the answer (saved, or asked), the decisions, and with apply=True
    their effect. prepared: {rows, blocks, raw, prompt, answer?} from prepare_second (the call made in a worker)."""
    pr = prepared or prepare_second(con, url, saved_dir)
    if pr.get("skip"):
        return {"url": url, "outcome": pr["skip"]}
    ans = pr.get("answer")
    meta = {}
    if ans is None:
        ans, meta = (asker or ask_second)(pr["prompt"])
        if ans is None:
            return {"url": url, "outcome": "error:model", "error": meta.get("error")}
        save_second(saved_dir, url, pr, ans, meta)
    today = pr["today"]
    decs = second_decide(con, url, pr["rows"], ans, pr["blocks"], today, own_blocks=pr.get("own_blocks"),
                         other_pages=pr.get("other_pages"))
    out = {"url": url, "outcome": "second_look", "asked": len(pr["rows"]), "cost_usd": meta.get("cost_usd"),
           "decisions": [{k: v for k, v in d.items() if k != "offer"} | {"offer_title": (d.get("offer") or {}).get("title")}
                         for d in decs]}
    if apply:
        out["counts"] = second_apply(con, url, pr["rows"], decs, raw=pr["raw"], now=now, today=today, rep=rep)
        con.commit()
        out["decisions"] = [{k: v for k, v in d.items() if k != "offer"} | {"offer_title": (d.get("offer") or {}).get("title")}
                            for d in decs]
    else:
        out["counts"] = {a: sum(1 for d in decs if d["action"] == a) for a in {d["action"] for d in decs}}
    return out


def _saved_path(saved_dir: str | None, url: str) -> Path | None:
    if not saved_dir:
        return None
    return Path(saved_dir) / (hashlib.md5(url.encode()).hexdigest() + ".json")


def save_second(saved_dir, url, pr, ans, meta) -> None:
    p = _saved_path(saved_dir, url)
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"url": url, "key": SECOND_KEY, "text_hash": pr["text_hash"],
                               "prompt_hash": pr.get("prompt_hash"),
                               "rows": [r["deal_id"] for r in pr["rows"]], "answer": ans,
                               "meta": {k: meta.get(k) for k in ("cost_usd", "model", "duration_ms") if k in meta},
                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, default=str))
    os.replace(tmp, p)


def prepare_second(con, url: str, saved_dir: str | None) -> dict:
    """Everything the second look of one page needs from the store (reads only), and a saved answer when one exists
    for the same text and the same held rows."""
    rows = held_rows(con, url)
    if not rows:
        return {"skip": "no_held_rows"}
    text, _where = P.stored_text(con, url)
    if not text:
        return {"skip": "no_text"}
    raw = P.text_to_raw(text)
    blocks = P.page_blocks(raw)
    owner_r = con.execute("SELECT owner FROM page_watch WHERE url=?", (url,)).fetchone()
    owner = owner_r[0] if owner_r and owner_r[0] else rows[0].get("venue_id")
    venue = _venue(con, owner) or {"name": "?"}
    today_dt = _today_of(con, owner)
    body = second_text(blocks, [r.get("r_quote") or "" for r in rows])
    # (2026-11-29) the held rows' OTHER cited pages of the venue's own site: in the labelled held rows 8 of the 38 real
    # offers had their prices on a menu or blog page the row also cites, while the page read gave only the times
    others, other_blocks, other_pages = [], [], {}
    for ou in other_cited(con, url, rows):
        t2, _w = P.stored_text(con, ou)
        if not t2:
            continue
        b2 = P.page_blocks(P.text_to_raw(t2))
        others.append(f"\n\nOTHER PAGE THESE OFFERS ALSO CITE (the venue's own): {ou}\n" +
                      second_text(b2, [r.get("r_quote") or "" for r in rows], cap=OTHER_CAP))
        other_blocks += b2
        other_pages[ou] = b2
    if others:
        body += "".join(others) + "\n\n(An offer stated on one of these other pages of the venue's own site counts as " \
                                  "stated; copy its quotes from there.)"
    prompt = second_prompt(venue, url, rows, body, today_dt)
    pr = {"rows": rows, "blocks": blocks + other_blocks, "own_blocks": blocks, "other_pages": other_pages, "raw": raw,
          "prompt": prompt,
          "text_hash": _th(text),
          "prompt_hash": _th(prompt), "today": today_dt.strftime("%Y-%m-%d"), "others": len(others)}
    p = _saved_path(saved_dir, url)
    if p is not None and p.exists():
        try:
            s = json.loads(p.read_text())
            same_prompt = s.get("prompt_hash") == pr["prompt_hash"] or (not s.get("prompt_hash") and not others)
            if s.get("key") == SECOND_KEY and s.get("text_hash") == pr["text_hash"] and \
                    s.get("rows") == [r["deal_id"] for r in rows] and same_prompt:
                pr["answer"] = s.get("answer")
        except (OSError, ValueError):
            pass
    return pr


OTHER_CAP = 12000
OTHER_MAX = 3


def other_cited(con, url: str, rows: list[dict]) -> list[str]:
    """The pages other than `url` that the held rows cite (evidence), of the same site, at most OTHER_MAX. Reads."""
    from . import siblings
    here = siblings.canon_url(url)
    host = re.sub(r"^www\.", "", re.sub(r"^https?://", "", url).split("/")[0].lower())
    out = []
    for r in rows:
        for (u,) in con.execute("SELECT url FROM evidence WHERE deal_id=?", (r["deal_id"],)):
            h = re.sub(r"^www\.", "", re.sub(r"^https?://", "", u or "").split("/")[0].lower())
            if u and siblings.canon_url(u) != here and h == host and u not in out:
                out.append(u)
    return out[:OTHER_MAX]


# ------------------------------------------------------------------------------------------------ the job
def run(con, answers_dir: str, *, apply: bool, urls: list[str] | None = None, second_look: bool = False,
        second_dir: str | None = None, workers: int = 4, report: str | None = None, limit: int | None = None,
        progress=None, replay: bool = True, log_file: str | None = None, raw_db: str | None = None,
        as_read: bool = False) -> dict:
    """`jobs page-set-replay`. Returns a summary {pages, outcomes, decisions, second_look}. replay=False
    (`--second-look-only`): no reconcile, only the second look of the pages' held rows. log_file (`--log`): a
    morning's page-set log instead of an answers directory, replayed in log order (a page read twice that morning is
    replayed twice); raw_db: a read-only store whose page_raw holds the bodies (a copy taken after that morning)."""
    from . import store
    log_why: dict = {}
    raw_con = None
    if log_file:
        entries, log_why = log_entries(log_file)
        for e in entries:
            e["_bodies"] = P.bodies_dir(log_file)
        if urls is not None:
            entries = [e for e in entries if e["url"] in set(urls)]
        amap = {}
        todo = list(range(len(entries)))
        missing = []
        if raw_db:
            import sqlite3
            rp = os.path.realpath(raw_db)
            raw_con = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
    else:
        entries = None
        amap = answers_in(answers_dir)
        todo = [u for u in (urls if urls is not None else sorted(amap)) if u in amap]
        missing = [u for u in (urls or []) if u not in amap]
    if limit:
        todo = todo[:limit]
    now = store.now_iso()
    if apply:
        _run_mark(con, now, now)        # (review of #87) this run's start, before its first write (newer_decision)
        con.commit()
    rep = open(report, "a") if report else None
    summ = {"pages": len(todo), "no_answer": len(missing), "outcomes": {}, "decisions": {}, "second_look": {}}
    if log_file:
        summ["log"] = {"file": log_file, "replayable_entries": len(todo), "left_out": log_why}
    per_page = []
    log_env = os.environ.get(P.LOG_ENV)
    if as_read:     # (an as-read decision is not a new morning read: the copy's own page-set log is not written)
        os.environ[P.LOG_ENV] = "0"
    for n, u in enumerate(todo):
        a = entries[u] if entries is not None else load_answer(amap[u])
        if entries is not None:
            u = a["url"]
        if a is None:
            r = {"url": u, "outcome": "skipped:unreadable_answer"}
        elif not replay:
            why = (check_log_entry(con, a, raw_con, now=now) if a.get("_from_log") else check_answer(con, a, now=now))[1]
            r = {"url": u, "outcome": "replayed" if why is None else why}
        elif as_read and apply and con.execute("SELECT 1 FROM meta WHERE k=?", (_asread_key(a),)).fetchone():
            # (review of #95) an as-read decision is a read: made twice it would be a second absence. Once per entry.
            r = {"url": u, "outcome": "skipped:applied_as_read"}
        else:
            r = replay_one(con, a, now=now, apply=apply, rep=rep, raw_con=raw_con, as_read=as_read)
            if as_read and apply and r["outcome"] == "replayed":
                con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (_asread_key(a), now))
                con.commit()
        summ["outcomes"][r["outcome"]] = summ["outcomes"].get(r["outcome"], 0) + 1
        for k2, v in (r.get("counts") or {}).items():
            summ["decisions"][k2] = summ["decisions"].get(k2, 0) + v
        per_page.append(r)
        if progress and n % 50 == 0:
            progress({"replayed": n + 1, "of": len(todo)})
    if as_read:
        if log_env is None:
            os.environ.pop(P.LOG_ENV, None)
        else:
            os.environ[P.LOG_ENV] = log_env
    if second_look:
        pages = [r["url"] for r in per_page if r["outcome"] in ("replayed", "dry_run")]
        preps = {u: prepare_second(con, u, second_dir) for u in pages}
        ask_urls = [u for u, p in preps.items() if not p.get("skip") and p.get("answer") is None]
        stop = {"why": None}

        def call(u):
            if stop["why"]:
                return u, None, {"error": "stopped: " + stop["why"]}
            got, meta = ask_second(preps[u]["prompt"])
            # the subscription's usage limit (llm raises "usage_limit: ..."): stop asking, keep what is saved (rate
            # limits are waited out inside llm)
            if got is None and re.search(r"usage[_ ]limit", str(meta.get("error") or ""), re.I):
                stop["why"] = str(meta.get("error"))[:200]
            if got is not None:
                save_second(second_dir, u, preps[u], got, meta)
            return u, got, meta
        sl = {"pages": 0, "asked_rows": 0, "calls": 0, "cost_usd": 0.0, "errors": 0, "actions": {}}
        if ask_urls:
            with cf.ThreadPoolExecutor(max(1, workers)) as ex:
                for u, got, meta in ex.map(call, ask_urls):
                    sl["calls"] += 1
                    sl["cost_usd"] = round(sl["cost_usd"] + float(meta.get("cost_usd") or 0), 6)
                    if got is not None:
                        preps[u]["answer"] = got
                    else:
                        sl["errors"] += 1
                        preps[u]["error"] = meta.get("error")
                    if progress:
                        progress({"second_look_calls": sl["calls"], "of": len(ask_urls)})
        if stop["why"]:
            sl["stopped"] = stop["why"]
        for u, pr in preps.items():
            if pr.get("skip") or pr.get("answer") is None:
                continue
            r = second_look_page(con, u, now=now, apply=apply, saved_dir=second_dir, prepared=pr, rep=rep)
            sl["pages"] += 1
            sl["asked_rows"] += r.get("asked") or 0
            for k2, v in (r.get("counts") or {}).items():
                sl["actions"][k2] = sl["actions"].get(k2, 0) + v
            per_page.append(dict(r, second=True))
        summ["second_look"] = sl
    if apply and any(r.get("outcome") == "replayed" or r.get("second") for r in per_page):
        _run_mark(con, now, writer_now())       # (review of #87) the run's last write (the second look's too)
        con.commit()
    if rep:
        rep.close()
    summ["per_page"] = per_page
    return summ
