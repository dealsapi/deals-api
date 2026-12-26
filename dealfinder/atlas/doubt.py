"""Hold on doubt (2026-11-27; docs/DECISIONS.md "Hold on doubt"): a row the tool itself doubts is not served.

A served row must be a real, currently advertised offer with the right days, hours and price. The blind read of the
2026-11-27 morning found the tool serving rows it had itself marked as doubtful: 138 with a first miss still open, 81
`expiring` rows (a verdict of gone / changed / unclear not applied), 48 on cited pages that answer 404, and 5
`field_changed` rows served with terms the verdict had judged wrong. When the tool doubts a row the right behaviour is
to stop serving it, not to keep the old terms or guess new ones.

The hold is a SERVING state derived at read time (tiers.load) from what the refresh already records. It is not an
owner decision: it never touches deal_override, and nothing is written to set or clear it. It clears by itself when
a later read confirms the row (refresh._present / settle / keep_on_sibling reset deal_refresh) or rewrites it (a
newer deal_change). Reasons, first match wins:

  dead_page          the cited page is dead: deal_refresh.how `kept:dead_page`, or the page now answers 404 / 410,
                     has been read refresh.DEAD_READS times or more and the row was not confirmed for refresh.DEAD_H
  verdict_unapplied  a verdict of changed, gone or unclear that was not applied: `kept:unclear`, `kept:changed_invalid`,
                     `kept:changed_dated` (new terms dropped as one dated slot), `kept:changed_split`, and the old
                     `kept:together_hold` rows still in the store
  rewrite_unlocated  the newest guard record of the row is deal_change `unverified` (a rewrite whose moved days /
                     hours / prices / dates the guard could not locate on the page) or `held` (a rewrite the writer
                     refused, e.g. one that would erase stated days), with no later rewrite, re-point, sibling
                     confirmation or `verified` record (refresh._present writes `verified` when a later read of a new
                     page version locates the moved terms)
  open_miss          a miss still open: deal_refresh verdict `absent` (a first miss), `expiring` with no verdict kept
                     yet, or `kept:less_detail` (the page names the offer but states none of its terms)
  notice             (review of #79; checked first) the rolling parser matched the row to a notice entry ("postponed:
                     daily happy hour ..."): deal_refresh how `kept:notice` (rolling.hold_notice); lifted when a later
                     read no longer matches it to a notice (rolling.clear_notice)

  map_gone           (review of #83; checked last) the venue's map reload no longer has it (venue_map_gone why 'gone':
                     deleted, closed, retagged or untagged in OSM). On the 2026-11-27 reload 5 of the 6 such venues
                     with deals were closed or deleted in OSM. Clears when the map has it again (or has the same
                     business under a new id: 'remapped'), or by an owner restore. (review of #85) Not by a read of the
                     venue's own site: a closed place's site often still states its address (Ghost Burger; map_holds)
  map_renamed        (review of #83) the map has the venue's OSM id under another business's name (why 'renamed'; 30
                     of 32 renames on that reload were a different business at the same node). Clears when the old
                     name is back on the map, by an owner restore, or (2026-12-22) while the deal's own page, read
                     since the rename or shortly before it, opens with the new name and still states the deal
                     (renamed_page)
  (not held)         (2026-11-29, Geofabrik A/B) venue_map_gone why 'remapped': the id is gone but the same business is
                     on the map under a new id within venues.REMAP_M (redrawn as its building, or the reverse). (review
                     of #85) Same folded name, same category, no different street address, one candidate, and a new id
                     (or a bare stored duplicate at the same address); the new id's element is written under the old
                     id, so nothing is duplicated. Listed for the owner; its rows keep serving
  still_on_page      (review of #88) deal_refresh how 'held:still_on_page', verdict 'absent': absent from two
                     page-set reads while a distinctive quote line of it is still on the page (atlas/still_on_page.py
                     rule 1); counted apart from open_miss so refresh-status shows it; never served, no age limit
  no_stated_offer    (2026-11-29, atlas/still_on_page.py item 5) marked by `jobs hold-unpriced --apply` (or the write
                     point refusing a reading of a row that states no offer either): no price, discount or freebie in
                     any of the row's quote lines or structured items (a times-only happy hour, "NFL specials").
                     Re-tested at read time: clears by itself once the row states one. ATLAS_HOLD_UNPRICED=0: off
  terms_doubt        (2026-11-30, atlas/row_terms.py) hold terms (holds.py; was meta 'hold_terms:<id>'): a parser row of a today-only block that
                     names no weekday (its days are the mornings read), a model-written row whose days disagree with the
                     weekday words beside its quote, whose start date the page does not name, or whose channel / code
                     is not the page's (set at the write point, or by `jobs hold-row-terms --apply`). Applies while
                     the row keeps the marked terms: a rewrite lifts it (the writer judges the new terms). An owner
                     restore after the mark wins. ATLAS_HOLD_TERMS=0: off

  not_a_deal         (2026-12-06, atlas/not_deal.py) hold not_deal (holds.py; was meta 'hold_not_deal:<id>') = {class, why, at}: a row of a class
                     the owner's rules exclude (docs/PLAN.md: per-user, targeted or one-time offers; and party /
                     catering packages, tickets and classes, plain-price holiday menus, gift cards), marked at the
                     write point or by `jobs not-deals --apply`. Re-tested at read time on the row's words as they
                     are now: a rewrite the rules no longer class lifts it. An owner restore after the mark wins.
                     On by default (2026-12-08); ATLAS_NOT_DEAL=0 turns it off
  other_location     (2026-12-07, atlas/other_location.py) hold branch (holds.py; was meta 'hold_branch:<id>') = {cause, why, url, at}: the row's
                     cited page or PDF names another location or outlet of the site (a sibling's street or phone, a
                     co-located outlet's or sister restaurant's name, another branch's town in its address or
                     heading, another location's address) and prints none of this venue's identity (street, phone,
                     own name). Marked at the write point or by `jobs hold-other-location --apply`; applies while
                     the row still cites the marked page. An owner restore after the mark wins.
                     ATLAS_HOLD_BRANCH=0: off
  closed_day         (2026-12-22) every weekday the row states is one the venue's own site calls closed ("Tuesday:
                     closed"), its hours not in doubt (closed_day_holds). Lifts when the hours or the row's days change,
                     and by an owner restore for good
  hijacked           (2026-12-25) the site's home page, or the page the row cites, is gambling or drug spam now
                     (layers.hijacked, noted as each page is read: site_pages.note_hijack). Lifts when that page reads
                     normally again, and by an owner restore for good

Not held: `kept:rotating` (the upcoming-days widget rule said the absence is not evidence; the rule is gone since
the rolling parser, #78, and old rows so marked are left as they are) and any other `kept:` mark this module does
not name. `kept:past_dated` rows are already unserved (tiers.load). `kept:changed_dated` is no longer written either.

(merge of #78) Rolling specials lists (atlas/rolling.py). A parser read confirms its own rows on every read
(refresh._present, how 'rolling'): that resets deal_refresh (an open miss or a verdict left from a morning the page
did not fit clears) and re-checks a rewrite doubt on prices only, the days and hours being the page's structure
(recheck). The writer never refuses or flags a parser row's schedule (writer.write_local, row['_fixed']), so the
days-erasure and days-unlocated doubts never start on one. A change-checker row the parser keeps while its entry
waits for a model reading keeps its doubts: its terms are the snippet path's, which the parser replaces once the entry
is read (usually the next morning). Lifting its open miss when the parser lists its quote was built and measured on
the pre-#77 copy after the rebuild: it lifted 23 holds and re-served 8 rows, of which 3 to 5 looked wrong by hand (a
"Mon-Fri" title stored Monday only, a "Monday" title stored Mon-Thu, a menu price, weekdays read from one dated slot),
so it was not kept.

(review of #77) rewrite_unlocated holds only an `unverified` rewrite whose new weekdays the guard found nowhere near
the offer ("unlocated: days [..]: not stated for this offer on the page", no "found near"), and every `held` one. On
the 11-27 blind read plus a fresh blind sample of held rows, that kind was wrong 20 times (and mixed 3) against 4
right; the other unverified kinds (prices beside other items, hours or days "found near", dates) were wrong 8 times
against 27 right: holding them took out three right rows per wrong one, and 142 of the 175 sat on pages that had not
changed since (the hold clears only on a new page version), so in practice for good. ATLAS_REFRESH_HOLD=all holds
every unverified rewrite (the PR as built).
(review of #77) An owner `restore` (atlas/overrides.py) made after the doubt began wins over it: the row is served
again until a newer doubt (a new miss, a newer guard record). A `rejected` / `unserved` decision wins as before
(tiers.load applies it after the hold).
ATLAS_REFRESH_HOLD=0 turns the hold off (serving as before). Reads only."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

_MODE = (os.environ.get("ATLAS_REFRESH_HOLD") or "1").strip().lower()
ON = _MODE != "0"
ALL_UNVERIFIED = _MODE == "all"
# the unverified guard records that hold (review of #77): new weekdays found nowhere near the offer, or erased days
DAYS_UNLOCATED = re.compile(r"unlocated: days \[[^\]]*\]: not stated for this offer on the page(?! \(found near)|"
                            r"days_erased")
REASONS = ("dead_page", "verdict_unapplied", "rewrite_unlocated", "open_miss", "notice", "map_gone", "map_renamed",
           "no_stated_offer", "still_on_page", "terms_doubt", "not_a_deal", "other_location", "closed_day",
           "hijacked")
OPENING_CHARS = 100          # (2026-12-22) a page's title and first heading, where a site says whose it is (renamed_page)
STILL_ON_PAGE_HOW = "held:still_on_page"   # (review of #88) page_set.STILL_ON_PAGE_HOW: absent twice, quote still on page
PAGESET_ABSENT_HOW = "pageset:absent"     # page_set.ABSENT_HOW: left out of ONE page-set read, held until the next
NOTICE_HOW = "kept:notice"   # (review of #79) rolling.hold_notice: its page lists it under a notice ("postponed: ...")
UNAPPLIED = ("kept:unclear", "kept:changed_invalid", "kept:changed_dated", "kept:changed_split", "kept:together_hold")
OPEN_KEPT = ("kept:less_detail",)
REWRITE_DOUBT = ("unverified", "held")
# a newer record of these kinds settles a rewrite doubt: the row was rewritten again (and the guard passed, else an
# `unverified` / `held` row follows it), moved to a page that states it, confirmed on another page, verified on a later
# read, updated or restored
REWRITE_CLEAR = ("rewritten", "updated", "repointed", "sibling_confirmed", "verified", "restored")


def _utc(s: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def rewrite_doubt(con, deal_ids: list[str]) -> dict[str, dict]:
    """{deal_id: the open `unverified` / `held` deal_change row (at, status, reason, old_terms, url)} of the rows whose
    newest guard-relevant record is a doubt. Reads only."""
    out: dict[str, dict] = {}
    kinds = REWRITE_DOUBT + REWRITE_CLEAR
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        # newest first; on an equal time a doubt sorts first (it is logged after the rewrite it flags)
        rows = con.execute(
            f"SELECT old_deal_id, at, status, reason, old_terms, url, new_terms FROM deal_change WHERE old_deal_id IN "
            f"({','.join('?' * len(chunk))}) AND status IN ({','.join('?' * len(kinds))}) "
            f"ORDER BY old_deal_id, at DESC, CASE WHEN status IN ('unverified','held') THEN 0 ELSE 1 END",
            (*chunk, *kinds)).fetchall()
        seen: set[str] = set()
        for did, at, status, reason, old, url, new in rows:
            if did in seen:
                continue
            seen.add(did)
            if status in REWRITE_DOUBT and counts_as_doubt(status, reason):
                out[did] = {"at": at, "status": status, "reason": reason, "old_terms": old, "new_terms": new, "url": url}
    return out


def counts_as_doubt(status: str, reason: str | None) -> bool:
    """(review of #77) A `held` rewrite always; an `unverified` one when its new days were found nowhere near the offer
    (DAYS_UNLOCATED), or any under ATLAS_REFRESH_HOLD=all. Pure."""
    return status == "held" or ALL_UNVERIFIED or bool(DAYS_UNLOCATED.search(str(reason or "")))


def _restored_after(con, ids: list[str]) -> dict[str, str]:
    """{deal_id: at} of the deals whose latest owner decision (deal_override) is a `restore`. Reads only."""
    out: dict[str, str] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for did, status, at in con.execute(
                f"SELECT deal_id, status, at FROM deal_override o WHERE deal_id IN ({','.join('?' * len(chunk))}) AND "
                f"change_id=(SELECT MAX(change_id) FROM deal_override o2 WHERE o2.deal_id=o.deal_id)", chunk):
            if status == "restore":
                out[did] = str(at or "")
    return out


def recheck(con, did: str, page_text: str | None, url: str | None, how: str, source: str = "refresh") -> bool:
    """A later read confirmed the row (refresh._present, any match but `carried`: the same page version as the read
    the doubt came from says nothing new). When the row has an open rewrite doubt, the guard's own test is run again
    on this page version: the rewritten terms against the terms before (`unverified`), or the stored terms against
    the rewrite that was refused (`held`). Every moved term located -> deal_change `verified` (the hold clears).
    True when verified. Writes; the caller commits."""
    if not ON or not page_text or how == "carried":
        return False
    rw = rewrite_doubt(con, [did]).get(did)
    if not rw:
        return False
    import json
    from . import writer
    try:
        cur = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        if not cur:
            return False
        cur = dict(cur)
        other = json.loads((rw["old_terms"] if rw["status"] == "unverified" else rw["new_terms"]) or "null")
        if not isinstance(other, dict):
            return False
        if isinstance(other.get("days"), str):
            other["days"] = json.loads(other["days"])
        tags: dict = {}
        for dim, v in con.execute("SELECT dim, value FROM tags WHERE deal_id=?", (did,)):
            tags.setdefault(dim, []).append(v)
        q = None
        for u in {url, (url or "").rstrip("/"), (url or "").rstrip("/") + "/"}:
            r = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=?", (did, u)).fetchone()
            if r and r[0]:
                q = r[0]
                break
        # (a refused rewrite that erased the stored days: the days are a moved term here, so the page must state them)
        # (merge of #78) a read by the rolling specials parser (how 'rolling') states the row's days and hours by the
        # page's own dated headings and clock ranges, not in its quote: only its prices are checked again
        bad = writer.rewrite_check(other, cur, tags, q, page_text, fixed=how == "rolling")
    except Exception:  # noqa: BLE001 - the hold stays; a record, never a condition of the read
        return False
    if bad:
        return False
    t = writer.terms_of(con, did)
    writer.log_change(con, did, "verified", source, t, t, url,
                      reason=f"{rw['status']} of {str(rw['at'])[:19]} located on a later read ({how})")
    return True


def doubts(con, deal_ids: list[str], now: str | None = None) -> dict[str, str]:
    """{deal_id: reason} of the rows held from serving (see the module doc); rows not held are left out. Reads
    only; {} when the hold is off."""
    return {d: r for d, (r, _b) in doubts_since(con, deal_ids, now).items()}


def doubts_since(con, deal_ids: list[str], now: str | None = None) -> dict[str, tuple[str, str]]:
    """{deal_id: (reason, when the doubt began)} of the rows held from serving: doubts() with each hold's start
    (atlas/adjudicate.py reads it). Reads only; {} when the hold is off.
    (2026-12-11, atlas/adjudicate.py) A machine `serve` verdict made at or after an eligible hold began lifts it, as an
    owner restore does: still_on_page, rewrite_unlocated, verdict_unapplied (here, before the row-level holds are
    checked, so a lifted row still meets every content rule below), and a not_a_deal hold that only a job's own mark
    makes (not_deal.JOB_BYS). ATLAS_ADJUDICATE=0: no lift."""
    if not ON or not deal_ids:
        return {}
    from .refresh import DEAD_H, DEAD_READS
    now_dt = _utc(now) or datetime.now(timezone.utc)
    dead_cut = (now_dt - timedelta(hours=DEAD_H)).isoformat(timespec="seconds")
    out: dict[str, str] = {}
    since: dict[str, str] = {}      # when each refresh doubt began (an owner restore after it wins)
    ps_absent: set[str] = set()     # (2026-12-15) open misses that are a FIRST page-set absence (adjudicate.py)
    ids = list(dict.fromkeys(deal_ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for did, verdict, how, conf, pst, pout, pchecks, fmiss, vat in con.execute(
                f"SELECT r.deal_id, r.verdict, r.how, r.confirmed_at, p.status, p.outcome, p.checks, r.first_miss_at, "
                f"r.verdict_at FROM deal_refresh r "
                f"LEFT JOIN page_watch p ON p.url=r.url WHERE r.deal_id IN ({','.join('?' * len(chunk))})", chunk):
            since[did] = max(str(fmiss or ""), str(vat or ""))
            how = str(how or "")
            if how == NOTICE_HOW and verdict == "expiring":
                out[did] = "notice"
            elif how == "kept:dead_page" and verdict == "expiring":
                out[did] = "dead_page"
            elif pout == "failed" and pst in (404, 410) and int(pchecks or 0) >= DEAD_READS and \
                    (not conf or str(conf) < dead_cut) and verdict != "expired":
                out[did] = "dead_page"
            elif verdict == "expiring" and how in UNAPPLIED:
                out[did] = "verdict_unapplied"
            elif verdict == "absent" and how == STILL_ON_PAGE_HOW:
                out[did] = "still_on_page"      # (review of #88) its own count in refresh-status
            elif verdict == "absent" or (verdict == "expiring" and (not how.startswith("kept:") or how in OPEN_KEPT)):
                out[did] = "open_miss"
                if verdict == "absent" and how == PAGESET_ABSENT_HOW:
                    ps_absent.add(did)
    rw = rewrite_doubt(con, ids)
    for did in rw:
        if out.get(did) in (None, "open_miss", "still_on_page"):
            out[did] = "rewrite_unlocated"
    from . import adjudicate
    began = {did: str(rw[did]["at"] or "") if r == "rewrite_unlocated" else since.get(did, "")
             for did, r in out.items() if r in adjudicate.DERIVED or
             (r == "open_miss" and did in ps_absent and adjudicate.pageset_absent_on())}
    for did in adjudicate.lifts(con, began):
        del out[did]                        # (2026-12-11) both machine readers serve it: the wait is over
    for did, r in out.items():
        if r == "rewrite_unlocated":
            since[did] = str(rw[did]["at"] or "")
    for did, at in unpriced_holds(con, [d for d in ids if d not in out]).items():
        out[did] = "no_stated_offer"
        since[did] = at
    from . import row_terms
    for did, (_cause, at) in row_terms.holds(con, [d for d in ids if d not in out], now).items():
        out[did] = "terms_doubt"            # (2026-11-30) days / start date / channel the page does not state
        since[did] = at
    # (2026-12-06, atlas/not_deal.py) a row of a non-deal class (a sign-up or first-order reward, a party package, a
    # ticket, a plain-price holiday menu, a gift card): stored with its reason, not served. ATLAS_NOT_DEAL=1 only
    from . import not_deal
    nd = not_deal.holds(con, [d for d in ids if d not in out])
    nd_lift = adjudicate.lifts_not_deal(con, {d: at for d, (_c, at) in nd.items()})
    for did, (_cls, at) in nd.items():
        if did in nd_lift:
            continue                        # (2026-12-11) a job's own mark, served by both machine readers
        out[did] = not_deal.REASON
        since[did] = at
    # (2026-12-07, atlas/other_location.py) the cited page or PDF is another location's or outlet's and prints none
    # of this venue's identity: held while the row still cites it. ATLAS_HOLD_BRANCH=0: off
    from . import other_location
    for did, (_cause, at) in other_location.holds(con, [d for d in ids if d not in out]).items():
        out[did] = other_location.REASON
        since[did] = at
    out |= dict.fromkeys(closed_day_holds(con, [d for d in ids if d not in out]), "closed_day")   # (no start: a restore stays)
    out |= dict.fromkeys(hijacked_holds(con, [d for d in ids if d not in out]), "hijacked")
    mh = map_holds(con, ids)
    if out:
        # (review of #77) the owner's latest word wins: a restore made after the doubt began lifts the hold
        for did, at in _restored_after(con, list(out)).items():
            began = _utc(rw[did]["at"]) if out[did] == "rewrite_unlocated" else _utc(since.get(did))
            made = _utc(at)
            if made and (began is None or made >= began):
                del out[did]
    if mh:
        # (review of #83) the venue's map hold, unless the row is held already or the owner restored it since
        rest = _restored_after(con, [d for d in mh if d not in out])
        for did, (reason, began) in mh.items():
            if did in out:
                continue
            made, b = _utc(rest.get(did)), _utc(began)
            if made and (b is None or made >= b):
                continue
            out[did] = reason
            since[did] = str(began or "")
    return {did: (r, str(since.get(did) or "")) for did, r in out.items()}


def unpriced_holds(con, deal_ids: list[str]) -> dict[str, str]:
    """(2026-11-29, atlas/still_on_page.py item 5) {deal_id: when marked} of the rows marked for the derived hold
    no_stated_offer (hold unpriced, holds.py, `jobs hold-unpriced --apply` or the write point) that STILL state no
    price, discount or freebie in any quote line or structured item (still_on_page.row_offer_stated): a later read
    that gives the row a priced quote or item lifts it by itself. ATLAS_HOLD_UNPRICED=0: none. Reads only."""
    import json
    from . import holds as _holds, still_on_page as sop, store
    if not sop.hold_unpriced_on() or not deal_ids:
        return {}
    out: dict[str, str] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        try:
            marks = _holds.many(con, sop.UNPRICED_KEY, chunk)        # (plan PR 21) the typed hold table
        except Exception as e:  # noqa: BLE001 - a store without the hold table: no such hold
            if not store.absent(e):
                raise                   # (2026-12-22) unread holds are not "no holds": a held row could be served
            return {}
        for did, v in marks.items():
            r = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
            if r is None:
                continue
            qs = [q for (q,) in con.execute("SELECT quote FROM evidence WHERE deal_id=?", (did,)) if q]
            if not sop.unpriced(dict(r), qs):   # (2026-12-15) a happy hour by its own served words
                continue
            try:
                at = str((json.loads(v) or {}).get("at") or "")
            except (TypeError, ValueError):
                at = ""
            out[did] = at
    return out


def hours_trusted(info: dict) -> bool:
    """Stored hours (meta 'hours:<venue_id>' = `info`) read off the venue's own site, or the map's that its site
    agrees with, and not in doubt. The map's alone often leave a day out (Wynkoop: no Saturday; its site says "open
    daily"), so they never decide a deal's days."""
    src = str(info.get("src") or ("site" if info else "osm"))
    return (src == "site" or (src == "osm" and bool(info.get("agree")))) and not info.get("doubt")


def said_closed(info: dict) -> set[int]:
    """The weekdays the venue's own site calls closed, by stored hours that are trusted. `closed_own` (2026-12-22): the
    list was made without the days its pages also give opening hours for; an older list may be another place's."""
    return set(info.get("closed") or ()) if info.get("closed_own") and hours_trusted(info) else set()


def closed_day_holds(con, deal_ids: list[str]) -> set[str]:
    """(2026-12-22, docs/DECISIONS.md "Deals on a closed day") The rows whose every stated
    weekday is one the venue's own site calls closed (said_closed). Not a dated event, nor a window from after midnight (the evening before). Reads only."""
    import json
    from . import rank
    out: set[str] = set()
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        for did, days, start, detail in con.execute(
                "SELECT d.deal_id, d.days, d.start_time, h.detail FROM deals d JOIN venue_hours h USING (venue_id) WHERE "
                f"d.deal_id IN ({','.join('?' * len(chunk))}) AND d.scope='venue' AND d.days IS NOT NULL AND "
                "NOT (d.valid_to IS NOT NULL AND d.valid_from IS d.valid_to) AND h.detail LIKE '%\"closed\"%'", chunk):
            stated, begins = set(json.loads(days)), rank._hm(start)
            if stated and stated <= said_closed(json.loads(detail)) and \
                    (begins is None or begins >= rank.SMALL_HOURS * 60):
                out.add(did)
    return out


def hijacked_holds(con, deal_ids: list[str]) -> set[str]:
    """(2026-12-25) The rows whose cited page, or whose site's or venue's home page, is spam now. Reads only."""
    from . import site_pages, store, tiers
    bad = {k[len(site_pages.HIJACKED):] for k, _v in store.meta_prefix(con, site_pages.HIJACKED)}
    sites = {tiers.site_key(u) for u in bad if site_pages._role(u) == "home"}
    out: set[str] = set()
    for i in range(0, len(deal_ids) if bad else 0, 500):
        part = deal_ids[i:i + 500]
        out |= {d for d, u, w in con.execute(
            "SELECT d.deal_id, r.url, v.website FROM deals d LEFT JOIN deal_refresh r ON r.deal_id=d.deal_id LEFT JOIN "
            f"venues v ON v.venue_id=d.venue_id WHERE d.deal_id IN ({','.join('?' * len(part))})", part)
            if u in bad or any(x and tiers.site_key(x) in sites for x in (u, w))}
    return out


def _says(page: str, name: str) -> bool:
    return bool(name) and f" {name} " in f" {page} "


def renamed_page(con, did: str, old: str | None, new: str | None, since: str | None) -> str | None:
    """(2026-12-22, docs/DECISIONS.md "A renamed venue") The url of a page that shows the deal is the business's now on
    the map as `new` (a rename, or a new business whose own deal this is), or None. All of:
      - a page of the venue's own site the deal cites, its newest text read after `since` (when we first saw the
        rename) or at most tiers.STALE_DAYS before it, no later check that could not read it, and no word that the
        place closed (layers.CLOSED). The map lags the sites: a page that already gave the new name says as much as
        one read later
      - that text still states the deal (still_on_page.still_on) and carries the new name whole
      - the site calls itself that: the new name is in the opening of the page, or of the site's home page read as
        recently. A name only further down is a tenant, a sister restaurant, a piece of news or an ingredient
      - the new name has a word of its own (other_location.distinctive) and is not made of the names of places around
        it alone (layers.place_words: "Nomad", "Hudson Yards")
      - the old name is ruled out: neither whole on the page, nor one of its own words in either opening or within
        still_on_page.LINE_MAX characters of the deal's quote (further off it may be a dish). An old name with no word
        of its own cannot be ruled out. Two names that share every such word, and it is no place (Castell Rooftop
        Lounge / Castell Terrace), may have the old one whole on the page, only not in an opening or near the quote
      - the site's home page does not say the place closed
    When in doubt the hold stays. Not caught: such a shared word, and "formerly" of the old name further down the page.
    Reads only."""
    from urllib.parse import urljoin
    from . import layers, other_location as ol, page_store, still_on_page as sop, tiers
    from .venues import _fold_name, _stem
    was, name, began = _fold_name(old), _fold_name(new).removeprefix("the "), _utc(since)
    at = con.execute("SELECT v.lat, v.lon FROM deals d JOIN venues v USING (venue_id) WHERE d.deal_id=?", (did,)).fetchone()
    if not began or not at:
        return None
    places = layers._PLACE_GENERIC | layers.place_words(con, (at[0], at[1], at[0], at[1]))
    words = set(name.split())
    if all({w, _stem(w)} & places for w in words) or not ol.distinctive(name, ol.NOT_PLACE):
        return None
    old_own = {w for w in was.split() if ol.distinctive(w, ol.NOT_PLACE | places) and _stem(w) not in places}
    if not old_own:
        return None
    left = old_own - words
    oldest = began - timedelta(days=tiers.STALE_DAYS)

    def read(url: str) -> tuple[str, str] | None:
        got = page_store.newest(con, url)
        if not got or (_utc(got[1]) or oldest) <= oldest or layers.CLOSED.search(got[0]):
            return None
        us = sop._alts(url)
        bad = con.execute(f"SELECT 1 FROM page_watch WHERE url IN ({','.join('?' * len(us))}) AND "
                          "outcome IN ('failed', 'thin', 'refused', 'skipped') AND checked_at > ?", (*us, got[1])).fetchone()
        return None if bad else (got[0], _fold_name(got[0]))

    for url, quote in con.execute("SELECT url, quote FROM evidence WHERE deal_id=? AND kind='venue_site'", (did,)).fetchall():
        page = read(url)
        if not page or not _says(page[1], name) or not sop.still_on([quote], [(url, sop.text_index(page[0]))]):
            continue
        home = read(urljoin(url, "/"))
        openings = [p[1][:OPENING_CHARS] for p in (page, home) if p]
        if not any(_says(o, name) for o in openings):
            continue
        front = page_store.newest(con, urljoin(url, "/"))
        if front and layers.CLOSED.search(front[0]):
            continue
        q = _fold_name(quote)
        near = [page[1][max(0, m.start() - sop.LINE_MAX):m.end() + sop.LINE_MAX]
                for m in re.finditer(re.escape(q), page[1])] or [page[1]]      # (not found as folded: anywhere)
        if any(_says(t, w) for t in openings + near for w in (was, *left)) or (left and _says(page[1], was)):
            continue
        return url
    return None


def map_holds(con, deal_ids: list[str]) -> dict[str, tuple[str, str]]:
    """(review of #83) {deal_id: (reason, since)} of rows whose venue is listed in venue_map_gone (venues._store_tiles):
    `map_renamed` (the map has the venue's OSM id under another business's name) until the old name is back, the owner
    restores the row, or the deal's own page shows it is the renamed business's (renamed_page, run for these rows
    only); `map_gone` (the map data no longer has the venue: deleted, closed, retagged or untagged in OSM; the extract
    cannot tell these apart) until the map has the venue again (or the same business under a new id: 'remapped') or the
    owner restores the row. (2026-11-29) A 'remapped' listing holds nothing.
    (review of #85) A read of the venue's own site no longer clears a `map_gone` hold. It did when the row was confirmed
    since the hold began on a site whose identity `matches`; on the 2026-11-26 data all three held venues that rule
    could have released were closed in OSM (Whisk & Whiskey `disused:amenity`; Ghost Burger `disused:amenity`,
    `end_date=2026-09`, its site saying "visit us at Upside at Moore" yet still listing the old 1250 9th St NW address
    and phone; Naanwise `construction:amenity` under a new name). A small restaurant's site outlives it, so neither "the
    site still matches" nor "the site states the venue's address" (Ghost Burger's does) shows the place is open.
    Reads only."""
    from . import store
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        try:
            rows = con.execute(
                f"SELECT d.deal_id, COALESCE(g.why, 'gone'), g.first_at, g.old_name, g.name FROM deals d "
                f"JOIN venue_map_gone g "
                f"ON g.venue_id=d.venue_id AND COALESCE(g.why, 'gone') <> 'remapped' "
                f"WHERE d.deal_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        except Exception as e:  # noqa: BLE001 - a store without venue_map_gone (or its why column): no map hold
            if not store.absent(e):
                raise                   # (2026-12-22) unread holds are not "no holds": a held row could be served
            return {}
        for did, why, since, old, new in rows:
            if why == "renamed" and renamed_page(con, did, old, new, since):
                continue
            out[did] = ("map_renamed" if why == "renamed" else "map_gone", str(since or ""))
    return out


def _terms_on() -> bool:
    from . import row_terms
    return row_terms.on()


def _hx(prefix: str) -> str:
    from . import holds
    return holds.exists_sql(prefix, "d.deal_id")


def counts(con, now: str | None = None) -> dict:
    """Active venue rows held from serving, by reason (`jobs refresh-status`, `jobs tiers`): {reason: n, total: n,
    served_otherwise: {reason: n, total: n}}. (merge of #78) `total` counts every doubted active row; many of them are
    not served anyway (an owner decision, an unserved tier, an expiring row past its bound), so `served_otherwise`
    counts those tiers.load would serve if the hold were off: the rows the hold actually takes out of answers (the
    live operator found the single total misleading). Reads only."""
    ids = [r[0] for r in con.execute(
        "SELECT d.deal_id FROM deals d WHERE d.status='active' AND d.scope='venue' AND (EXISTS (SELECT 1 FROM "
        "deal_refresh r WHERE r.deal_id=d.deal_id) OR EXISTS (SELECT 1 FROM deal_change c WHERE c.old_deal_id=d.deal_id "
        "AND c.status IN ('unverified','held')) OR EXISTS (SELECT 1 FROM venue_map_gone g WHERE g.venue_id=d.venue_id) "
        "OR " + _hx("hold_unpriced:") + (" OR " + _hx("hold_terms:") if _terms_on() else "") +
        " OR " + _hx("hold_not_deal:") + " OR " + _hx("hold_branch:") +
        " OR EXISTS (SELECT 1 FROM venue_hours h WHERE h.venue_id=d.venue_id AND h.detail LIKE '%\"closed\"%'))")]
    got = doubts(con, ids, now)
    out: dict = {k: 0 for k in REASONS}
    for r in got.values():
        out[r] = out.get(r, 0) + 1
    out["total"] = len(got)
    from . import tiers
    base = tiers.load(con, list(got), now, hold=False) if got else {}
    sv: dict = {k: 0 for k in REASONS}
    for did, r in got.items():
        if (base.get(did) or {}).get("tier") not in (None, "unserved"):
            sv[r] = sv.get(r, 0) + 1
    sv["total"] = sum(sv[k] for k in REASONS)
    out["served_otherwise"] = sv
    return out
