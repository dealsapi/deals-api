"""The owner's hand corrections of local (venue) deals: `jobs deal-override <deal_id> <status> --reason "..."`, the
local counterpart of `jobs chain-override` (2026-11-23, panel 57).

Why: some faults are one row's. PR #56 added two page-layout rules to `tiers` (days printed after the time, a quote whose
stored hours were a live-music slot's) that its reviewer found fire on exactly the row that prompted each. A rule that
fits one row is a hand correction written as code. This is the place for those: a decision on one deal, with the time
and the reason, that no later run undoes.

Statuses:
- `rejected`: the deal is wrong (not an offer, another place's, ended). Its status is set to 'rejected' and it is never
  served. A row read again from the same page line (the same venue and cited quote) under another id gets the same
  decision when it is stored (`on_upsert`), so a re-extraction cannot silently re-create it.
- `unserved`: kept as stored, never served (its tier is held at 'unserved' whatever `jobs tiers` or the refresh judge).
- `restore`: lifts the decision before it: the deal's status and tier go back to what they were before the first
  decision of the run being lifted.

Where it holds:
- the read path (`tiers.load`, which search uses to drop unserved rows) applies every decision in force, so a writer
  that knows nothing of this table (refresh.py and verify.py re-activate rows they re-confirm) still cannot serve it;
- `store.upsert_deal` keeps a rejected deal rejected and passes a decision to a row from the same page line;
- `tiers.write` holds a decided row at 'unserved'.

Table: store.SCHEMA `deal_override` (one row per decision; the latest row per deal is in force).
"""
from __future__ import annotations

import json
import re

from . import store

STATUSES = ("rejected", "unserved", "restore")
HOLD = ("rejected", "unserved")
REASON = "owner_override"


def _norm_quote(q: str | None) -> str:
    return re.sub(r"[^a-z0-9$%]+", " ", str(q or "").lower()).strip()


def _cited(con, deal_id: str) -> tuple[str | None, str | None]:
    """(url, quote) of the line the deal cites: the page-confirmed evidence first, then any with a quote."""
    rows = con.execute("SELECT url, quote, page_confirmed FROM evidence WHERE deal_id=? ORDER BY page_confirmed DESC, "
                       "length(quote) DESC", (deal_id,)).fetchall()
    for r in rows:
        if r["quote"]:
            return r["url"], r["quote"]
    return (rows[0]["url"], None) if rows else (None, None)


def in_force(con, deal_ids=None) -> dict[str, dict]:
    """{deal_id: {status, reason, at, by, change_id}} for every deal whose latest decision holds it (rejected or
    unserved); deal_ids: only these."""
    if deal_ids is not None:
        ids = list(deal_ids)
        out: dict = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            out.update(_latest(con, f"deal_id IN ({','.join('?' * len(chunk))})", chunk))
        return out
    return _latest(con, "1=1", ())


def _latest(con, where: str, args) -> dict[str, dict]:
    try:
        rows = con.execute(f"SELECT change_id, deal_id, status, reason, at, by FROM deal_override WHERE {where} "
                           f"ORDER BY change_id", list(args)).fetchall()
    except Exception:  # noqa: BLE001 - a copy made before the table (read-only): no decisions
        return {}
    last: dict = {}
    for r in rows:
        last[r["deal_id"]] = dict(r)
    return {k: v for k, v in last.items() if v["status"] in HOLD}


def _state(con, deal_id: str) -> dict:
    d = con.execute("SELECT status FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    t = con.execute("SELECT tier, reasons, src FROM deal_tier WHERE deal_id=?", (deal_id,)).fetchone()
    out = {"status": d["status"] if d else None, "tier": t["tier"] if t else None,
           "reasons": t["reasons"] if t else None, "src": t["src"] if t else None}
    return out


def _hold_tier(con, deal_id: str, url: str | None) -> None:
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (deal_id, "unserved", REASON, "{}", url, None, "owner", None,
                                               store.now_iso()))


def decide(con, deal_id: str, status: str, reason: str | None, by: str = "owner", commit: bool = True) -> dict:
    """Record and apply one decision (see the module note). Returns {deal_id, status, before, after}."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    d = con.execute("SELECT deal_id, scope, venue_id, status FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if d is None:
        raise KeyError(deal_id)
    if d["scope"] != "venue":
        raise ValueError(f"{deal_id} is a {d['scope']} deal: chain offers are corrected with `jobs chain-override`")
    if status in HOLD and not (reason or "").strip():
        raise ValueError("a reason is required (--reason)")
    before = _state(con, deal_id)
    url, quote = _cited(con, deal_id)
    held = in_force(con, [deal_id]).get(deal_id)
    if status == "restore":
        if not held:
            raise ValueError(f"{deal_id} has no decision in force to restore")
        prior = _first_of_run(con, deal_id)
        # (review of #58) only what the decision itself changed is put back: the status only if the decision rejected
        # the row and it is still rejected (an unserved row the refresh retired meanwhile stays retired, never
        # re-activated by a restore), the tier only if it is still the owner's hold
        if prior.get("status") and held["status"] == "rejected" and before["status"] == "rejected":
            con.execute("UPDATE deals SET status=? WHERE deal_id=?", (prior["status"], deal_id))
        judged = _judged_under_hold(con, deal_id, held)
        if before.get("src") == "owner" and judged:
            # (review of #71) the row was tiered again while held (a requested re-read stored new terms, a re-tier):
            # that judgement, on the row as it is now, is served, not the tier from before the decision
            con.execute("UPDATE deal_tier SET tier=?, reasons=?, src=?, at=? WHERE deal_id=?",
                        (judged[0], ",".join(judged[1]), judged[2] or "page", store.now_iso(), deal_id))
        elif before.get("src") == "owner" and prior.get("tier"):
            con.execute("UPDATE deal_tier SET tier=?, reasons=?, src=?, features=?, at=? WHERE deal_id=?",
                        (prior["tier"], prior.get("reasons") or "", prior.get("src") or "page", "{}", store.now_iso(),
                         deal_id))
        elif before.get("src") == "owner":
            con.execute("DELETE FROM deal_tier WHERE deal_id=? AND src='owner'", (deal_id,))
    else:
        if status == "rejected":
            con.execute("UPDATE deals SET status='rejected' WHERE deal_id=?", (deal_id,))
        _hold_tier(con, deal_id, url)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, before, url, quote) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (store.now_iso(), deal_id, d["venue_id"], status, (reason or "").strip(),
                                               by, json.dumps(before), url, quote))
    if commit:
        con.commit()
    return {"deal_id": deal_id, "status": status, "before": before, "after": _state(con, deal_id)}


def _judged_under_hold(con, deal_id: str, held: dict) -> tuple | None:
    """(review of #71) [tier, reasons, src] that tiers.write judged for the row after the decision in force (kept in
    deal_tier.features.without_override while the hold stood), else None (never re-tiered since: the prior tier)."""
    r = con.execute("SELECT at, json_extract(features, '$.without_override') FROM deal_tier WHERE deal_id=? AND "
                    "src='owner'", (deal_id,)).fetchone()
    if not r or not r[1] or not r[0] or r[0] < (held.get("at") or ""):
        return None
    try:
        tier, reasons, src = json.loads(r[1])
    except (TypeError, ValueError):
        return None
    return (tier, list(reasons or []), src) if tier else None


def _first_of_run(con, deal_id: str) -> dict:
    """The deal's state before the first decision of the run in force (the decisions since the last restore)."""
    rows = con.execute("SELECT status, before FROM deal_override WHERE deal_id=? ORDER BY change_id",
                       (deal_id,)).fetchall()
    first = None
    for r in rows:
        if r["status"] == "restore":
            first = None
        elif first is None:
            first = r
    try:
        return json.loads(first["before"]) if first else {}
    except (TypeError, ValueError):
        return {}


def _jv(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def terms_key(d: dict) -> dict:
    """A row's terms as compared for inheritance: its prices (items and title), days, hours and end date. Pure."""
    import re
    items = _jv(d.get("items")) or []
    prices = {round(float(i["price"]), 2) for i in items if isinstance(i, dict) and isinstance(i.get("price"), (int, float))}
    prices |= {round(float(x), 2) for x in re.findall(r"[$£€]\s?(\d+(?:\.\d\d)?)", str(d.get("title") or ""))}
    days = _jv(d.get("days"))
    days = sorted(days) if isinstance(days, list) and days and len(days) < 7 else None
    return {"prices": sorted(prices), "days": days, "start_time": d.get("start_time") or None,
            "end_time": d.get("end_time") or None, "valid_to": (str(d.get("valid_to"))[:10] if d.get("valid_to") else None)}


def terms_differ(old: dict | None, new: dict | None) -> list[str]:
    """(2026-11-29) What differs between a decided row's terms and a row taking its place ([] = the same). Pure."""
    if not old or not new:
        return []
    a, b = terms_key(old), terms_key(new)
    return [k for k in a if a[k] != b[k]]


INHERIT_SAME_TERMS_ONLY = ("unserved",)   # the holds passed on only to a row with the same terms
# (review of #87) ... and only a hold FOR its terms (the owner's reason names wrong terms). A hold for anything else
# (not a deal, members-only, stale, one-off stored as standing, outside the US) is about the offer, whatever terms a
# replacement row reads: it is passed on as before
_TERMS_REASON = re.compile(r"\bterms[_ ]wrong\b|\bwrong (?:price|prices|day|days|hours|time|times|dates?)\b|"
                           r"\bwrong hours/days\b|\b(?:price|prices|day|days|hours|time|times|dates?) wrong\b", re.I)


def terms_hold(src: dict | None) -> bool:
    """The decision holds the row for its terms (a terms_wrong / wrong price, day or hours reason). Pure."""
    return bool(src and _TERMS_REASON.search(str(src.get("reason") or "")))


def _row(con, deal_id: str) -> dict | None:
    r = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    return dict(r) if r else None


def on_upsert(con, deal_id: str, d: dict, evidence: list[dict]) -> str | None:
    """store.upsert_deal's guard: the status a deal being stored must keep. A deal with a decision in force keeps
    'rejected' when rejected. A new id from the same venue and the same cited line as a rejected deal is rejected too,
    and an unserved one's decision is passed on (logged with inherited_from). Returns the status to store, or None
    for no change."""
    held = in_force(con, [deal_id]).get(deal_id)
    if held:
        return "rejected" if held["status"] == "rejected" else None
    vid = d.get("venue_id")
    if d.get("scope") != "venue" or not vid:
        return None
    try:
        rows = con.execute("SELECT deal_id, quote, url FROM deal_override WHERE venue_id=? AND status IN "
                           "('rejected','unserved') AND quote IS NOT NULL", (vid,)).fetchall()
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    mine = {_norm_quote(e.get("quote")) for e in evidence or [] if e.get("quote")}
    mine.discard("")
    if not mine:
        return None
    force = in_force(con, [r["deal_id"] for r in rows])
    for r in rows:
        src = force.get(r["deal_id"])
        if src and _norm_quote(r["quote"]) in mine and r["deal_id"] != deal_id:
            if src["status"] in INHERIT_SAME_TERMS_ONLY and terms_hold(src) and \
                    terms_differ(_row(con, r["deal_id"]), d):
                # (2026-11-29) a hold for wrong terms is not passed to a row of the same line with OTHER terms: the
                # corrected row (override #173: Friki Tiki's new row has the page's current prices) would be held
                # for the old row's mistake. A rejection (not a deal at all) is still passed on
                continue
            con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, before, url, quote, "
                        "inherited_from) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (store.now_iso(), deal_id, vid, src["status"], f"same page line as {r['deal_id']}: "
                         f"{src.get('reason') or ''}"[:400], "rule", json.dumps({"status": None}), r["url"], r["quote"],
                         r["deal_id"]))
            return "rejected" if src["status"] == "rejected" else None
    return None


def inherit(con, new_id: str, old_id: str, why: str) -> str | None:
    """(review of #58) A row that takes a decided row's place (the rolling parser's row of the same page entry; until
    2026-11-27 also the refresh's "changed" replacement: new terms, another id, often another quote, so `on_upsert`'s
    same-line match misses it) gets the old row's decision, logged with inherited_from. Returns the status passed on, or None. Writes; no commit."""
    if not new_id or new_id == old_id:
        return None
    src = in_force(con, [old_id]).get(old_id)
    if not src or in_force(con, [new_id]).get(new_id):
        return None
    d = con.execute("SELECT venue_id, status FROM deals WHERE deal_id=?", (new_id,)).fetchone()
    if d is None:
        return None
    if src["status"] in INHERIT_SAME_TERMS_ONLY and terms_hold(src) and \
            terms_differ(_row(con, old_id), _row(con, new_id)):
        return None             # (2026-11-29) a hold is passed on only to a row with the same terms (on_upsert)
    url, quote = _cited(con, new_id)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, before, url, quote, "
                "inherited_from) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (store.now_iso(), new_id, d["venue_id"], src["status"],
                 f"{why} {old_id}: {src.get('reason') or ''}"[:400], "rule", json.dumps(_state(con, new_id)), url,
                 quote, old_id))
    if src["status"] == "rejected":
        con.execute("UPDATE deals SET status='rejected' WHERE deal_id=?", (new_id,))
    _hold_tier(con, new_id, url)
    return src["status"]


def reapply(con, commit: bool = True) -> dict:
    """Put every decision in force back on its deal (status and tier), whatever wrote to them since: refresh.py and
    verify.py re-activate rows they re-confirm. Idempotent. Returns counts."""
    out = {"in_force": 0, "status_fixed": 0, "tier_fixed": 0}
    for did, o in in_force(con).items():
        out["in_force"] += 1
        if o["status"] == "rejected":
            cur = con.execute("UPDATE deals SET status='rejected' WHERE deal_id=? AND status!='rejected'", (did,))
            out["status_fixed"] += cur.rowcount
        t = con.execute("SELECT tier, src FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
        if not t or t["tier"] != "unserved" or t["src"] != "owner":
            url, _q = _cited(con, did)
            _hold_tier(con, did, url)
            out["tier_fixed"] += 1
    if commit:
        con.commit()
    return out


def listing(con, all_rows: bool = False) -> list[dict]:
    """The decisions in force (all_rows: the whole change log), newest first, with the deal's venue and title."""
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT o.*, d.title, d.status AS deal_status, v.name AS venue FROM deal_override o LEFT JOIN deals d "
            "ON d.deal_id=o.deal_id LEFT JOIN venues v ON v.venue_id=o.venue_id ORDER BY o.change_id DESC")]
    except Exception:  # noqa: BLE001
        return []
    if all_rows:
        return rows
    force = in_force(con)
    return [r for r in rows if r["deal_id"] in force and force[r["deal_id"]]["change_id"] == r["change_id"]]


def inherited_review(con) -> list[dict]:
    """(2026-11-29) The inherited decisions in force (by 'rule', inherited_from set), each with the decided row's and
    its own terms, and whether the same-terms rule (INHERIT_SAME_TERMS_ONLY) would not have passed it on
    (would_lift). For the owner to read before any is lifted: nothing here writes, and an owner-authored decision is
    never listed. Reads only."""
    out = []
    for r in listing(con):
        if r.get("by") == "owner" or not r.get("inherited_from"):
            continue
        old, new = _row(con, r["inherited_from"]), _row(con, r["deal_id"])
        diff = terms_differ(old, new)
        src = in_force(con, [r["inherited_from"]]).get(r["inherited_from"]) or {}
        out.append({"change_id": r["change_id"], "deal_id": r["deal_id"], "venue": r.get("venue"),
                    "status": r["status"], "inherited_from": r["inherited_from"],
                    "source_decision": {k: src.get(k) for k in ("change_id", "status", "by", "reason")},
                    "would_lift": bool(diff) and r["status"] in INHERIT_SAME_TERMS_ONLY and terms_hold(src),
                    "differs": diff,
                    "old": {"title": (old or {}).get("title"), **terms_key(old or {})},
                    "new": {"title": (new or {}).get("title"), "deal_status": (new or {}).get("status"),
                            **terms_key(new or {})}})
    return out
