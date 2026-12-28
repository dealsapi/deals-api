"""Reports from callers: the `send_feedback` tool (2026-12-21, owner: invite people and agents to give feedback;
docs/DECISIONS.md "send_feedback").

A report is a claim by a stranger. It holds fixed fields only (a kind from KINDS, a deal id that exists in the store),
never words, and it changes nothing that is served. At most it puts the deal's page in the refresh's re-read queue
(refresh.request_reread), a few pages a day.

Off, and not listed, until policy.FEEDBACK_EFFECTIVE (read at process start: tools.py). Kept as one count file per UTC
day beside the usage log (growth.growth_dir(), feedback-YYYY-MM-DD.json: {"kind|deal id|surface": n}). Totals, not rows:
there is no order or time to line up with the usage log. growth.prune deletes the files after KEEP_DAYS. No IP, user
agent, position or client id is written; the IP is read from memory for the rate limit only.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import directory
from . import growth, nolink, policy

KINDS = ("helped", "wrong_price", "wrong_hours", "ended", "closed_venue", "nothing_nearby", "missing_feature")
DEAL_KINDS = KINDS[:5]                 # the kinds a deal id goes with; the other two keep none
RECHECK_KINDS = ("wrong_price", "wrong_hours", "ended", "closed_venue")
EMAIL = policy.CONTACT_EMAIL
MAX_PER_DAY = 500                      # reports counted in a day, all callers together
MAX_PER_KEY = 20                       # of one kind about one deal by one surface
CLIENT_PER_MIN, CLIENT_BURST = 0.2, 5  # per caller: 5 at once, then one every 5 minutes (IP, in memory only)
RECHECKS_PER_DAY = 10                  # pages reports can have us read again in a day
PAGE_GAP_DAYS = 7                      # and one page no more often than this
LOOK_BACK_DAYS = 3                     # report files the morning refresh reads
ASKER = "feedback"
FEW_ROWS = 3                           # an answer with fewer rows than this (and no more pages) is thin: invite()
_ID = re.compile(r"[A-Za-z0-9_.:-]{4,64}")
_bucket: list = [None]


class Refused(ValueError):
    """A report not taken, said in words for the caller."""


def on(now: datetime | None = None) -> bool:
    return growth._on(policy.FEEDBACK_EFFECTIVE, now)


def reset() -> None:
    """Forget the rate limit, as a restart does (tests)."""
    _bucket[0] = None


def _deal(deal_id) -> str:
    """The id of a stored deal or chain offer, or Refused: nothing a caller typed is ever kept."""
    from .atlas import store
    s = str(deal_id).strip()
    if _ID.fullmatch(s):
        con = store.connect()
        row = con.execute("SELECT deal_id FROM deals WHERE deal_id=? UNION ALL "
                          "SELECT offer_id FROM chain_offer WHERE offer_id=?", (s, s)).fetchone()
        if row:
            return row[0]
    raise Refused("no stored deal has that deal_id: send the `id` of a row from a deals_near answer, or leave deal_id "
                  "out")


def _limit() -> None:
    from . import serve
    if _bucket[0] is None:
        _bucket[0] = serve.TokenBucket(CLIENT_PER_MIN, burst=CLIENT_BURST)
    ok, _wait = _bucket[0].take(serve.net_key(serve.client_ip.get() or "-"))
    if not ok:
        raise Refused(f"too many reports in a short time; try later, or write to {EMAIL}")


def _count(kind: str, deal_id: str | None, surface: str, now: datetime | None = None) -> bool:
    """Add one to today's counts; False when this server keeps none (no ATLAS_GROWTH_DIR)."""
    d = growth.growth_dir()
    if not d:
        return False
    from .atlas import market
    path = os.path.join(d, f"feedback-{growth._today(now)}.json")
    key = f"{kind}|{deal_id or ''}|{surface}"
    with growth._lock, growth._folder_lock(d):          # two servers write here for a moment during a switch
        market._prepare(d, 0o755)
        try:
            doc = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            doc = {}
        if sum(doc.values()) >= MAX_PER_DAY or doc.get(key, 0) >= MAX_PER_KEY:
            raise Refused(f"no more reports like this are taken today; write to {EMAIL}")
        doc[key] = doc.get(key, 0) + 1
        tmp = path + ".tmp"
        Path(tmp).write_text(json.dumps(doc, sort_keys=True))
        market._strip_acl(tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        growth.prune(d, now)
    return True


def send(kind, deal_id=None, now: datetime | None = None) -> dict:
    """The tool's work. Raises Refused for a caller's mistake or a limit."""
    from . import serve
    from .atlas import market
    if not on(now):
        raise Refused(f"reports are not taken here yet; write to {EMAIL}")
    if serve.cross_site.get():
        raise Refused(f"reports are not taken from another website's page; write to {EMAIL}")
    k = str(kind or "").strip().lower()
    if k not in KINDS:
        raise Refused("kind is one of: " + ", ".join(KINDS))
    did = _deal(deal_id) if k in DEAL_KINDS and deal_id not in (None, "") else None
    _limit()
    if market.INTERNAL.get():                      # our own checks are answered, not counted
        kept = False
    else:
        kept = _count(k, did, growth.SURFACE.get() or ("mcp" if market.VIA_MCP.get() else "other"), now)
    note = "Thanks. " if kept else "This server did not keep the report. "
    if kept and did and k in RECHECK_KINDS:
        note += "The deal is not changed by a report; its page may be read again. "
    note += f"No words are stored: to say more, or to send a link, write to {EMAIL}."
    return {"recorded": kept, "kind": k, **({"deal_id": did} if did else {}), "note": note}


def invite(out: dict, post: str | None = None) -> str | None:
    """(2026-12-22, docs/DECISIONS.md "Answers invite a report") The line of an answer (deals_near, GET /v2/deals) that
    says a report can be made: about its deals when it has any, and about nothing fitting when it is empty or thin. None while
    send_feedback is not offered, or outside the area served. post: the address, for a caller with no tool list."""
    from .tools import started
    if directory.ON.get() or not started("FEEDBACK_EFFECTIVE") or (out.get("coverage") or {}).get("status") == "out_of_scope":
        return None
    n = len(out.get("deals") or []) + len(out.get("chains") or [])
    named = n and out.get("match")                  # the venue or chain asked for, with all it has: not thin
    thin = n < FEW_ROWS and not out.get("next") and not named
    text = "If the user says one of these deals helped or was wrong, send_feedback can report it by its `id`, if they agree." \
        if n else "Nothing fitted."
    if thin:
        text += " If the answer is no use to the user, send_feedback (kind nothing_nearby) can report it, if they agree."
    if post:
        body = " or ".join((['{"kind": "%s", "deal_id": "<id>"}' % "|".join(DEAL_KINDS)] if n else [])
                           + (['{"kind": "nothing_nearby"}'] if thin else []))
        text += f" POST {post} {body}"
    return text


# ------------------------------------------------------------------------------------------------ the morning side
def counts(hdir, day: str) -> dict:
    """One day's file as {(kind, deal_id, surface): n}; anything else in it is ignored."""
    try:
        doc = json.loads(nolink.read(Path(hdir, f"feedback-{day}.json")))
        items = list(doc.items())
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for key, n in items:
        parts = str(key).split("|")
        if len(parts) == 3 and parts[0] in KINDS and isinstance(n, int) and n > 0:
            out[tuple(parts)] = n
    return out


def by_kind(hdir, day: str) -> dict:
    c = Counter()
    for (kind, _deal_id, _surface), n in counts(hdir, day).items():
        c[kind] += n
    return dict(c.most_common())


def reported(con, hdir, days: list[str]) -> list[dict]:
    """The deals reported wrong on these days, most reports first, and what came of it. For the operator's screen only
    (`jobs growth --work`): deal ids leave with the count files (the privacy page), so no caller may write this down."""
    n, kinds = Counter(), {}
    for day in days:
        for (kind, deal_id, _s), k in counts(hdir, day).items():
            if kind in RECHECK_KINDS and deal_id:
                n[deal_id] += k
                kinds.setdefault(deal_id, Counter())[kind] += k
    out = []
    for deal_id, k in n.most_common():
        r = con.execute("SELECT d.title, COALESCE(v.name, d.brand_key), d.status FROM deals d LEFT JOIN venues v ON "
                        "v.venue_id=d.venue_id WHERE d.deal_id=? UNION ALL SELECT title, brand_key, 'chain offer' FROM "
                        "chain_offer WHERE offer_id=?", (deal_id, deal_id)).fetchone()
        q = con.execute("SELECT done_at FROM page_reread WHERE deal_id=? AND asked_by=? ORDER BY asked_at DESC",
                        (deal_id, ASKER)).fetchone()
        out.append({"deal_id": deal_id, "reports": k, "kinds": dict(kinds[deal_id]), "title": r and r[0],
                    "at": r and r[1], "status": r[2] if r else "gone",
                    "page": "not queued" if not q else f"read again {q[0][:10]}" if q[0] else "queued"})
    return out


def queue_rechecks(con, hdir=None, now: datetime | None = None) -> dict:
    """Put the pages of reported deals in the refresh's re-read queue (`jobs refresh` calls this first). Nothing about
    a deal is changed here; the refresh judges the page as it always does. At most RECHECKS_PER_DAY a day, and a page
    asked in the last PAGE_GAP_DAYS (by anyone) is left alone. Writes and commits."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(timezone.utc).date()
    # the privacy page: our note that a page is read again for a report goes KEEP_DAYS after the read (or after the ask, when
    # the page was never read), also once the tool is switched off
    con.execute("DELETE FROM page_reread WHERE asked_by=? AND substr(COALESCE(done_at, asked_at), 1, 10) <= ?",
                (ASKER, (today - timedelta(days=growth.KEEP_DAYS)).isoformat()))
    con.commit()
    if not on(now):
        return {}
    from .atlas import growth_report, refresh
    hdir = hdir or growth_report.hits_dir()
    reported: Counter = Counter()
    for i in range(LOOK_BACK_DAYS):
        for (kind, deal_id, _s), n in counts(hdir, (today - timedelta(days=i)).isoformat()).items():
            if kind in RECHECK_KINDS and deal_id:
                reported[deal_id] += n
    res = {"reported_deals": len(reported), "asked": 0}
    if not reported:
        return res
    done = con.execute("SELECT count(*) FROM page_reread WHERE asked_by=? AND asked_at >= ?",
                       (ASKER, today.isoformat())).fetchone()[0]
    gap = (today - timedelta(days=PAGE_GAP_DAYS)).isoformat()
    recent = {r[0] for r in con.execute("SELECT url FROM page_reread WHERE asked_at >= ? OR done_at IS NULL", (gap,))}
    for deal_id, _n in sorted(reported.items(), key=lambda kv: (-kv[1], kv[0])):
        if done + res["asked"] >= RECHECKS_PER_DAY:
            break
        if not con.execute("SELECT 1 FROM deals WHERE deal_id=? AND status='active'", (deal_id,)).fetchone():
            continue
        urls = [r[0] for r in con.execute("SELECT url FROM deal_refresh WHERE deal_id=? UNION "
                                          "SELECT url FROM evidence WHERE deal_id=?", (deal_id, deal_id))]
        if any(u in recent for u in urls):
            continue
        for url in urls:
            if refresh.request_reread(con, [url], ASKER, "a caller reported this deal", deal_id)["asked"]:
                recent.add(url)
                res["asked"] += 1
                break
    con.commit()
    return res
