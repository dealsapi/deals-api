"""The one writer of local (venue) deals (docs/ATLAS.md "Lineage: evidence v2"; docs/DECISIONS.md 2026-11-23
"Evidence record v2").

Every new write of a local deal by the extraction / ingest path and by the morning refresh goes through here:
  write_local  validate the record (LocalDeal), write the deal with its tags and evidence (store.upsert_deal, whose
               rules are unchanged), its per-field evidence on the page it was just read from (atlas/lineage.py:
               snapshot + selectors), and a deal_change row when it is new or its terms changed
  fold_into    a second row for the same slot folded into the stored deal (ingest's merge), logged
  set_status   expire / restore (the refresh's retirement and refresh-reeval's undo, ingest's after-run expiry), logged
  seen_present the refresh found it on its page: read dates move (and the v2 fields' checked_at)
  touch        a read that missed it: last_checked moves
  relocate     a verdict confirmed it on a new page version: its v2 spans are located again there (review of #61)
  repoint      the refresh found it on another page of the same site after two misses on its own: the citation
               moves there (2026-11-24, op59)
deal_change gets one row per change: created | rewritten | merged | expired | restored (the verdict's replacement
path kept its own replaced | updated | invalid until 2026-11-27), with the terms before and after, the source (job key), the page snapshot hash and the
extractor. Writes only; the caller commits. Other writers (upkeep, dedupe, menu passes, overrides ...) still
write the tables directly: the list is in docs/DECISIONS.md "Evidence record v2", as follow-up."""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace

from . import lineage, store

TERMS = ("title", "items", "days", "start_time", "end_time", "deal_type", "price", "regular_price", "valid_from",
         "valid_to", "code", "channel", "trust", "status")
STATUSES = ("active", "expired", "rejected")


class InvalidDeal(ValueError):
    """A record the writer refuses: it would be stored broken (no venue, no title, an unknown trust ...)."""


@dataclass(frozen=True)
class LocalDeal:
    """The typed record of a local deal as the writer checks it (the deals row is its storage)."""
    venue_id: str
    title: str
    trust: str
    status: str = "active"
    deal_type: str | None = None
    days: tuple[int, ...] | None = None
    start_time: str | None = None
    end_time: str | None = None
    items: tuple[dict, ...] = ()
    evidence_urls: tuple[str, ...] = field(default_factory=tuple)


def _json(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def validate(row: dict, tags: dict | None, evidence: list[dict] | None) -> LocalDeal:
    """The record, typed; raises InvalidDeal naming every rule it breaks."""
    bad = []
    if row.get("scope") != "venue":
        bad.append("scope is not venue")
    if not str(row.get("venue_id") or "").strip():
        bad.append("no venue_id")
    title = row.get("title")
    if not isinstance(title, str) or not title.strip():
        bad.append("no title")
    if row.get("trust") not in store.TRUST:
        bad.append(f"trust {row.get('trust')!r}")
    if (row.get("status") or "active") not in STATUSES:
        bad.append(f"status {row.get('status')!r}")
    if row.get("deal_type") is not None and row.get("deal_type") not in store.DEAL_TYPES:
        bad.append(f"deal_type {row.get('deal_type')!r}")
    days = _json(row.get("days"))
    from . import windows
    bad += windows.faults(days, row.get("start_time"), row.get("end_time"))
    items = _json(row.get("items"))
    if items is not None and not (isinstance(items, list) and all(isinstance(i, dict) for i in items)):
        bad.append("items not a list of objects")
    for e in evidence or []:
        if not e.get("url"):
            bad.append("evidence without url")
    for dim, vals in (tags or {}).items():
        if not isinstance(vals, (list, tuple, set)):
            bad.append(f"tag {dim} not a list")
    if bad:
        raise InvalidDeal("; ".join(bad))
    return LocalDeal(venue_id=row["venue_id"], title=title, trust=row["trust"], status=row.get("status") or "active",
                     deal_type=row.get("deal_type"), days=tuple(days) if days else None,
                     start_time=row.get("start_time"), end_time=row.get("end_time"), items=tuple(items or ()),
                     evidence_urls=tuple(e["url"] for e in evidence or []))


def now_us() -> str:
    """A change-log time to the microsecond (deal_change's key is (old_deal_id, at): two changes in one second)."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def terms_of(con, did: str | None) -> dict | None:
    if not did:
        return None
    r = con.execute(f"SELECT {','.join(TERMS)} FROM deals WHERE deal_id=?", (did,)).fetchone()
    if not r:
        return None
    return {k: _json(r[k]) if k in ("items", "days") else r[k] for k in TERMS}


def log_change(con, did: str, status: str, source: str | None, before: dict | None, after: dict | None,
               url: str | None = None, reason: str | None = None, page_hash: str | None = None,
               extractor: str | None = None, new_id: str | None = None, at: str | None = None) -> None:
    con.execute("INSERT OR REPLACE INTO deal_change (old_deal_id, at, new_deal_id, url, source, status, reason, old_terms, "
                "new_terms, page_hash, extractor) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (did, at or now_us(), new_id or did, url, source, status, (reason or "")[:400] or None,
                 json.dumps(before, default=str) if before is not None else None,
                 json.dumps(after, default=str) if after is not None else None, page_hash, extractor))


LOCAL_MARK = ":local:"      # (2026-12-21) in an extractor id: a local model read the row (dealfinder/llm.local_label)


def extractor_of(source: str | None, extractor: str | None) -> str:
    """'<extractor>|locator:<v>': the prompt and model that read the row (discover sets '_extractor'), else the job
    key's kind, and the version of the code that located its spans."""
    base = extractor or f"job:{str(source or '').split(':')[0] or 'unknown'}"
    return f"{base}|locator:{lineage.LOCATOR_V}"


def _venue(con, venue_id: str) -> dict:
    r = con.execute("SELECT venue_id, name, addr FROM venues WHERE venue_id=?", (venue_id,)).fetchone()
    v = dict(r) if r else {"venue_id": venue_id}
    v["_aliases"] = lineage.venue_aliases(con, venue_id)
    return v


def attach_evidence(con, did: str, page_text: str, url: str, fetched_at: str | None, extractor: str,
                    hints: dict | None = None, at: str | None = None) -> tuple[str, list[dict]]:
    """The v2 evidence of a stored deal on the page text it was read from: the snapshot (once per hash) and the
    per-field selectors (lineage.locate on the stored row). Returns (snapshot hash, fields). Caller commits."""
    text = lineage.visible(page_text)
    h = lineage.put_snapshot(con, text, url, fetched_at)
    row = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    tags = store.deal_tags(con, [did]).get(did, {})
    q = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=?", (did, url)).fetchone()
    fields = lineage.locate(row, q[0] if q else None, text, tags, hints, _venue(con, row["venue_id"]))
    lineage.write_fields(con, did, fields, url, h, fetched_at, extractor, at or store.now_iso())
    return h, fields


LOCATE_ERRORS = {"n": 0, "last": None}    # (review of #61) attach_evidence failures the writer absorbed


def _evidence_safely(con, did: str, page_text: str, url: str, fetched_at: str | None, extractor: str,
                     hints: dict | None = None) -> str | None:
    """attach_evidence inside a savepoint: (review of #61) a failure to locate or store the spans must never cost the
    deal (ingest writes a whole run in one transaction and rolls it all back on an exception). On a failure the
    deal's v2 evidence is left as it was and None is returned (no snapshot hash)."""
    con.execute("SAVEPOINT v2_evidence")
    try:
        h, _f = attach_evidence(con, did, page_text, url, fetched_at, extractor, hints)
    except Exception as ex:  # noqa: BLE001 - lineage is a record of the deal, never a condition of storing it
        con.execute("ROLLBACK TO SAVEPOINT v2_evidence")
        con.execute("RELEASE SAVEPOINT v2_evidence")
        LOCATE_ERRORS["n"] += 1
        LOCATE_ERRORS["last"] = f"{did}: {type(ex).__name__}: {str(ex)[:160]}"
        return None
    con.execute("RELEASE SAVEPOINT v2_evidence")
    return h


def relocate(con, did: str, page_text: str | None, url: str, at: str) -> bool:
    """(review of #61) Re-locate a v2 row's spans on the page version a verdict just confirmed it on, keeping its
    extractor. Without this a reworded or re-laid-out row the verdict kept misses the per-field check again on every
    later change of its page, and costs a verdict call each time. Rows without v2 evidence are left alone. Caller
    commits."""
    if not page_text:
        return False
    r = con.execute("SELECT extractor FROM deal_field WHERE deal_id=? LIMIT 1", (did,)).fetchone()
    if not r:
        return False
    others = _other_item_rows(con, did, {url})
    h = _evidence_safely(con, did, page_text, url, at, r[0] or extractor_of("refresh", None))
    if h is not None:
        _put_item_rows(con, did, others)
    return h is not None


# ---- (2026-12-25) one row, items of several pages: deal_field says which page each item was read from
def _other_item_rows(con, did: str, but: set[str]) -> list[dict]:
    """The item records of another page than the row's own and those in `but`. Reads only."""
    own = con.execute("SELECT url FROM deal_field WHERE deal_id=? AND field!='item' LIMIT 1", (did,)).fetchone()
    return [dict(r) for r in con.execute("SELECT * FROM deal_field WHERE deal_id=? AND field='item'", (did,))
            if own and r["url"] not in but | {own[0]}]


def _put_item_rows(con, did: str, rows: list[dict]) -> None:
    """Each row in the place of the record its item had."""
    con.executemany("DELETE FROM deal_field WHERE deal_id=? AND field='item' AND value=?", [(did, r["value"]) for r in rows])
    n = con.execute("SELECT COALESCE(MAX(ord), -1) + 1 FROM deal_field WHERE deal_id=? AND field='item'", (did,)).fetchone()[0]
    con.executemany(f"INSERT INTO deal_field ({','.join(lineage.COLS)}) VALUES ({','.join('?' * len(lineage.COLS))})",
                    [[{**r, "deal_id": did, "ord": n + k}.get(c) for c in lineage.COLS] for k, r in enumerate(rows)])


def record_items(con, did: str, items: list[dict], url: str, text: str | None, at: str | None, extractor: str) -> None:
    """The page these items of the row were read from, and where on it. A failure costs the record, never the deal (as
    _evidence_safely). Caller commits."""
    con.execute("SAVEPOINT item_pages")
    try:
        h, now = lineage.put_snapshot(con, lineage.visible(text)) if text else None, store.now_iso()
        q = con.execute("SELECT quote FROM evidence WHERE deal_id=? AND url=?", (did, url)).fetchone()
        _put_item_rows(con, did, [
            {**f, "pos_start": f["start"], "pos_end": f["end"], "url": url, "page_hash": h, "fetched_at": at, "extractor": extractor,
             "locator_v": lineage.LOCATOR_V, "at": now, "checked_at": at}
            for i in items for f in lineage.locate({"items": [i]}, q and q[0], text or "") if f["field"] == "item"])
    except Exception as ex:  # noqa: BLE001
        con.execute("ROLLBACK TO SAVEPOINT item_pages")
        LOCATE_ERRORS["n"] += 1
        LOCATE_ERRORS["last"] = f"{did}: record_items {type(ex).__name__}: {str(ex)[:160]}"
    con.execute("RELEASE SAVEPOINT item_pages")


def same_schedule(a: dict, b: dict) -> bool:
    """Both are on at the same days, hours and dates. Pure."""
    def when(t):
        return [sorted(_json(t.get("days")) or range(7))] + [t.get(k) or None for k in ("start_time", "end_time", "valid_from", "valid_to")]
    return when(a) == when(b)


ITEMS_MAX = 12              # items a row holds


# ---- (2026-11-24, op59) the rewrite guard. A blind read of 30 of the 2026-11-24 rewrites that moved days, hours,
# prices or dates found 4 of 29 misleading: a house white transcribed at another line's $2.99, Sat-Sun taken from
# "weekend brunch" in the next sentence, "not available on ... christmas eve" stored as valid on Dec 24 only, a "sun
# cruiser" drink read as Sunday. Each moved term is checked on the page the row cites, read in this run
# (rewrite_check). Two kinds of failure:
#   contradicted  the page says otherwise: the page prints another price beside the item (price_bound), or the new
#                 date is named only inside an exclusion ("not available on ... christmas eve")
#   unlocated     the new value is not found for this offer: days / hours not inside the quote (nor near it in the
#                 same sentence), a price neither beside its item nor inside the quote, a date the quote does not
#                 name, or the page not read in this run
# A rewrite with a contradicted or unlocated moved term is written, with a deal_change `unverified` row naming each
# (kind: why); serving holds the row until a later read locates the moved terms or rewrites it (atlas/doubt.py,
# 2026-11-27 "Hold on doubt"). The `contradicted` / `strict` modes that kept the stored terms instead are gone: on a
# fresh blind sample of 40 rewrites `strict` held 7 and made the served rows worse (misleading 5 -> 8 of 37 decidable:
# the stored terms it kept were the stale ones), and `contradicted` held 4 rewrites whose new terms both readers found
# right (docs/DECISIONS.md 2026-11-24 "Sibling pages before a retirement"). Holding the row from serving does not
# choose between the old terms and the new.
# (2026-11-27) One rewrite is never written: one that takes a row from stated days to none (days_erased). From 11-24
# to 11-27 the refresh's rewrites did that to 77 rows (the strategy audit of 11-27 found 57 still served with no
# days): the rule that let a move to none pass when the row came back marked days_unstated is removed. Such a rewrite
# is held (deal_change `held`, the stored terms kept, ingest does not count the row as stored again) and serving holds
# the row as "could not locate" until a later read of a new page version states its days, or a rewrite with days.
HELD = {"n": 0, "last": None}
_PX = re.compile(r"[$£€]\s?(\d{1,4}(?:\.\d{1,2})?)(?![\d])")


def _terms_row(row: dict) -> dict:
    return {k: _json(row.get(k)) if k in ("items", "days") else row.get(k) for k in TERMS}


def _price_set(t: dict) -> set[float]:
    out = {round(float(i["price"]), 2) for i in (t.get("items") or []) if isinstance(i, dict) and
           isinstance(i.get("price"), (int, float)) and i["price"] > 0}
    if isinstance(t.get("price"), (int, float)) and t["price"] > 0:
        out.add(round(float(t["price"]), 2))
    return out


def rewrite_moves(before: dict, after: dict) -> list[str]:
    """The guarded terms a rewrite moves: days | hours | dates | prices."""
    out = []
    if sorted(before.get("days") or []) != sorted(after.get("days") or []):
        out.append("days")
    if (before.get("start_time"), before.get("end_time")) != (after.get("start_time"), after.get("end_time")):
        out.append("hours")
    if (before.get("valid_from"), before.get("valid_to")) != (after.get("valid_from"), after.get("valid_to")):
        out.append("dates")
    if _price_set(before) != _price_set(after):
        out.append("prices")
    return out


def price_bound(name: str, p: float, text: str) -> bool | None:
    """Does the page print price p beside this item ("house white wine $3.99", "$5 tacos")? True when one place where
    the item's name sits has p as its price, False when the name sits beside prices and none is p, None when the
    name is not on the page next to any price. Pure."""
    rx, _w = lineage._item_rx(name or "")
    if rx is None:
        return None
    seen = None
    for m in rx.finditer(text or ""):
        cand = []
        a = _PX.search(text[m.end(): m.end() + 60])
        if a:
            cand.append(float(a.group(1)))
        b = re.search(r"[$£€]\s?(\d{1,4}(?:\.\d{1,2})?)\s*$", text[max(0, m.start() - 14): m.start()])
        if b:
            cand.append(float(b.group(1)))
        if not cand:
            continue
        if any(abs(c - p) < 0.005 for c in cand):
            return True
        seen = False
    return seen


_SENTENCE_END = re.compile(r"[.!?](?:\s|$)")


def _pairs(t: dict) -> set[tuple[str, float]]:
    return {(str(i.get("name") or "").strip().lower(), round(float(i["price"]), 2)) for i in (t.get("items") or [])
            if isinstance(i, dict) and isinstance(i.get("price"), (int, float)) and i["price"] > 0}


def days_erased(before: dict | None, after: dict | None, quote: str | None = None) -> bool:
    """A rewrite that takes a row from stated days to none. (review of #77) Not when the new row's quote on the page
    says every day ("daily", "every day", "7 days", "mon-sun": discover._DAILY_SAID): every day is stored as no days,
    and a page that moved a Mon-Fri happy hour to daily is a real change, not an erasure. Pure."""
    def days(t):
        d = (t or {}).get("days")
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError:
                d = None
        return d if isinstance(d, list) else []
    if not (bool(days(before)) and not days(after)):
        return False
    if quote:
        from . import discover
        if discover._DAILY_SAID.search(quote):
            return False
    return True


def rewrite_check(before: dict, row: dict, tags: dict | None, quote: str | None,
                  page_text: str | None, fixed: bool = False) -> list[tuple[str, str]]:
    """[(kind, why)] for the moved terms of a rewrite of a served row the page does not support (kind 'contradicted'
    or 'unlocated', see the guard's note above); [] when every moved term is stated. Each moved term:
      days / hours  located on the page (lineage.locate) and stating the new value, inside the quote, or near it
                    (a heading above, a line below) with no sentence end between them and the quote ("... happy hour
                    and weekend brunch. today's happy hour $3 shrimp tacos": "weekend" is another sentence's);
                    hours moved to none pass when the row is now marked hours unstated; days moved from stated to
                    none never pass (2026-11-27: 'unlocated', days_erased)
      prices        each (item, price) pair that is new: the page prints that price beside the item (price_bound),
                    or, the item not printed beside any price, the price sits inside the quote; a pair the page
                    prices otherwise fails
      dates         each new valid_from / valid_to named by the quote (on the page) outside its exclusion clauses
    fixed: (merge of #78) the row's schedule was read from the page's structure (atlas/rolling.py: the dated heading
    each entry is listed under and its clock range), not from words near the quote, so days / hours / dates are not
    looked for here; prices are. Pure."""
    after = _terms_row(row)
    moves = rewrite_moves(before, after)
    if fixed:
        moves = [m for m in moves if m == "prices"]
    if not moves:
        return []
    if not page_text:
        return [("unlocated", f"{m}: the cited page was not read in this run") for m in moves]
    from . import discover, tiers, verify
    text = verify._fold(lineage.visible(page_text))
    basis = set((tags or {}).get("basis") or [])
    fields = lineage.locate(row, quote, page_text, tags)
    by = {}
    for f in fields:
        by.setdefault(f["field"], []).append(f)
    qspan = tiers._quote_span(text, verify._fold(quote or "")) if quote else None

    def stated(f) -> bool:
        if not f or not f.get("agrees") or f.get("start") is None:
            return False
        if f["how"] in ("quote", "model"):
            return True
        if f["how"] != "near" or not qspan:
            return False
        gap = text[f["end"]:qspan[0]] if f["end"] <= qspan[0] else text[qspan[1]:f["start"]]
        return not _SENTENCE_END.search(gap)

    qtext = text[qspan[0]:qspan[1]] if qspan else ""

    def days_in_quote(want) -> bool:
        """The quote's own day words, together, are the new days ("every tuesday, wednesday, and thursday")."""
        runs = [r for r in tiers._day_runs(qtext) if r[2] is not None and not r[3] and not lineage.day_excluded(qtext, r[0])]
        return bool(runs) and set().union(*[r[2] for r in runs]) == set(want or range(7))

    def hours_in_quote(st, en) -> bool:
        """The quote states one clock window starting at the new start ("tonight 5:00pm", "from 4 to 6 pm")."""
        from . import rank
        spans = rank.text_schedule(qtext)[1] if qtext else []
        a, b = rank._hm(st), rank._hm(en)
        return len(spans) == 1 and spans[0][0] == a and (b is None or spans[0][1] is None or spans[0][1] % 1440 == b % 1440)

    bad = []
    if "days" in moves and days_erased(before, after, quote):
        bad.append(("unlocated", f"days_erased: days {sorted(before.get('days') or [])} -> none"))
    elif "days" in moves:
        f = (by.get("days") or [None])[0]
        if not stated(f) and not days_in_quote(after.get("days")):
            bad.append(("unlocated", f"days {after.get('days')}: not stated for this offer on the page" +
                        (f" (found {f['how']}: {f['exact']!r})" if f and f.get("exact") else "")))
    if "hours" in moves and not (not after.get("start_time") and not after.get("end_time") and "hours_unstated" in basis):
        f = (by.get("hours") or [None])[0]
        if not stated(f) and not (after.get("start_time") and hours_in_quote(after.get("start_time"), after.get("end_time"))):
            bad.append(("unlocated", f"hours {after.get('start_time')}-{after.get('end_time')}: not stated for this "
                        f"offer on the page" + (f" (found {f['how']}: {f['exact']!r})" if f and f.get("exact") else "")))
    if "dates" in moves:
        said = discover.excluded_dates_cut(verify._fold(quote or ""))
        on = bool(quote) and verify.quote_on_page(quote, text)
        for k in ("valid_from", "valid_to"):
            v = after.get(k)
            if v and v != before.get(k) and not (on and discover.date_stated(v, said)):
                if discover.date_stated(v, verify._fold(quote or "")):
                    bad.append(("contradicted", f"{k} {v}: named only in an exclusion (a day the offer is not on)"))
                else:
                    bad.append(("unlocated", f"{k} {v}: not named by the quote"))
    if "prices" in moves:
        located = {f["value"]: f for f in by.get("price") or []}
        new_pairs = _pairs(after) - _pairs(before)
        for name, p in sorted(new_pairs):
            b = price_bound(name, p, text)
            if b is True:
                continue
            if b is False:
                bad.append(("contradicted", f"price ${p:g} for {name[:40]!r}: the page prints another price beside it"))
                continue
            f = located.get(f"{p:g}")
            if not f or f["how"] not in ("quote", "model"):
                bad.append(("unlocated", f"price ${p:g} for {name[:40]!r}: not stated inside the quote"))
        hp = after.get("price")
        if isinstance(hp, (int, float)) and hp > 0 and round(float(hp), 2) not in _price_set(before) and \
                round(float(hp), 2) not in {p for _n, p in _pairs(after)}:
            f = located.get(f"{float(hp):g}")
            if not f or f["how"] not in ("quote", "model"):
                bad.append(("unlocated", f"price ${float(hp):g}: not stated inside the quote"))
    return bad


def write_local(con, row: dict, tags: dict, evidence: list[dict], *, source: str, page_text: str | None = None,
                page_url: str | None = None, fetched_at: str | None = None, extractor: str | None = None,
                hints: dict | None = None, keep_urls: list[str] | None = None) -> str:
    """Validate and write one local deal (store.upsert_deal, unchanged), its v2 evidence when the page it cites was
    read in this run (page_text / page_url), and a deal_change row when it is new or its terms changed. keep_urls:
    the evidence URLs the deal keeps (every other evidence row of it goes: evidence is replaced, not accumulated).
    (2026-11-24, op59) A rewrite of an active row whose moved days, hours, prices or dates the page does not support
    (rewrite_check) is written with a deal_change `unverified` row beside its `rewritten` one; serving holds the row
    (atlas/doubt.py). (2026-11-27) A rewrite that would take an active row from stated days to none (days_erased) is
    held instead: the stored terms are kept, only a deal_change `held` row is written, and row['_held'] says why.
    (merge of #78) A rolling specials parser row (row['_fixed']) is neither: its schedule is the page's structure.
    Returns the deal id. Raises InvalidDeal before writing anything. Caller commits."""
    from . import row_terms as _rt
    if _rt.on() and not (row.get("_fixed") and str(extractor or "").startswith("rolling")):
        # (2026-11-30, atlas/row_terms.py, two-reader read) a code the row's own title / summary names, and an online /
        # app channel its words state, are written into the row's fields (they were left empty / in store)
        from . import row_terms
        try:
            if not row.get("deal_id") and row.get("scope") == "venue" and row.get("venue_id"):
                row["deal_id"] = store.id_of(row, tags)     # (the id is the row's as read: a filled code moves no id)
            row_terms.fill_from_text(row, [e.get("quote") for e in evidence or [] if e.get("quote")],
                                     page_text if page_url else None)
        except Exception as ex:  # noqa: BLE001 - a refinement of the record, never a condition of the write
            LOCATE_ERRORS["n"] += 1
            LOCATE_ERRORS["last"] = f"fill_from_text {type(ex).__name__}: {str(ex)[:160]}"
    from . import offer_terms
    if offer_terms.on() and not (row.get("_fixed") and str(extractor or "").startswith("rolling")):
        # (2026-12-06, atlas/offer_terms.py, terms2) one-date / weekday / pickup / online terms the row's own lines or
        # the page it was just read from state (ATLAS_OFFER_TERMS=1; default off)
        try:
            if not row.get("deal_id") and row.get("scope") == "venue" and row.get("venue_id"):
                row["deal_id"] = store.id_of(row, tags)     # (the id is the row's as read: a filled term moves no id)
            got = offer_terms.fill(row, [e.get("quote") for e in evidence or [] if e.get("quote")],
                                   page_text if page_url else None, page_url, fetched_at or store.now_iso(), con)
            # (review of terms2) days / dates `jobs offer-terms` set from another stored page of the site (a week
            # calendar) are kept when this read states none: the page in hand cannot rebuild them
            if row.get("deal_id"):
                got += offer_terms.keep_repaired(con, row["deal_id"], row)
            if got and isinstance(tags, dict):
                add = {"pickup": (("gate", "pickup_only"), ("channel", "pickup")),
                       "online": (("channel", "online"),)}.get(str(row.get("channel") or ""), ())
                for dim, val in add:
                    if val not in (tags.get(dim) or []):
                        tags[dim] = list(tags.get(dim) or []) + [val]
        except Exception as ex:  # noqa: BLE001 - a refinement of the record, never a condition of the write
            LOCATE_ERRORS["n"] += 1
            LOCATE_ERRORS["last"] = f"offer_terms {type(ex).__name__}: {str(ex)[:160]}"
    from . import price_terms
    if price_terms.on():
        # (2026-12-06, atlas/price_terms.py) a price range / "from" price, a missing price the row's own quote states,
        # an unpriced item its page prints beside the quote, and meal hours the page states (ATLAS_PRICE_TERMS). A
        # rolling parser row gets the price rules only: its schedule is the page's structure
        try:
            if not row.get("deal_id") and row.get("scope") == "venue" and row.get("venue_id"):
                row["deal_id"] = store.id_of(row, tags)     # (the id is the row's as read: a filled term moves no id)
            parser_row = bool(row.get("_fixed") and str(extractor or "").startswith("rolling"))
            price_terms.fill(row, [e.get("quote") for e in evidence or [] if e.get("quote")],
                             page_text if page_url else None, page_url, kinds=price_terms.PRICE_KINDS)
            if row.get("deal_id") and not parser_row:
                price_terms.keep_hours(con, row["deal_id"], row)   # meal hours the job set survive a re-read
        except Exception as ex:  # noqa: BLE001 - a refinement of the record, never a condition of the write
            LOCATE_ERRORS["n"] += 1
            LOCATE_ERRORS["last"] = f"price_terms {type(ex).__name__}: {str(ex)[:160]}"
    validate({k: v for k, v in row.items() if not k.startswith("_")}, tags, evidence)
    did = store.id_of(row, tags)
    before = terms_of(con, did)
    flag = None
    # (merge of #78) a rolling specials parser row (row['_fixed']): its days are the weekdays the page lists the entry
    # under, so seven listed days stored as none is not an erasure, and the guard checks only its prices
    fixed = bool(row.get("_fixed"))
    # (2026-11-30, docs/DECISIONS.md "Row terms the page states") only the rolling parser's rows are exempt from the
    # erasure rule: a page-set row is `_fixed` too (its schedule checked against its quotes), but a page-set rewrite to
    # "days not stated" lost a stated Monday on 11-30 (Pluckers "5 free wings", served every day). A page-set row whose
    # page states every day (no days_unstated basis) is not an erasure
    parser = fixed and str(extractor or "").startswith("rolling")
    unstated = "days_unstated" in set((tags or {}).get("basis") or [])
    if before is not None and before.get("status") == "active":
        q0 = next((e.get("quote") for e in evidence or [] if e.get("url") == page_url), None)
        if (not parser and (unstated or not fixed) if _rt.on() else not fixed) and days_erased(before, _terms_row(row), q0):
            why = f"days_erased: days {sorted(before.get('days') or [])} -> none; stored terms kept"
            h = None
            if page_text and page_url:
                try:
                    h = lineage.put_snapshot(con, lineage.visible(page_text), page_url, fetched_at)
                except Exception:  # noqa: BLE001 - the hold does not depend on the snapshot
                    h = None
            log_change(con, did, "held", source, before, _terms_row(row), page_url, reason=why, page_hash=h,
                       extractor=extractor_of(source, extractor))
            touch(con, did, store.now_iso())
            HELD["n"] += 1
            HELD["last"] = f"{did}: {why[:200]}"
            row["_held"] = why
            return did
        q = next((e.get("quote") for e in evidence or [] if e.get("url") == page_url), None)
        try:
            bad = rewrite_check(before, row, tags, q, page_text if page_url else None, fixed=fixed)
        except Exception as ex:  # noqa: BLE001 - (review of #65) the guard is a record, never a condition of the write
            LOCATE_ERRORS["n"] += 1
            LOCATE_ERRORS["last"] = f"{did}: rewrite_check {type(ex).__name__}: {str(ex)[:160]}"
            bad = []
        flag = "; ".join(f"{k}: {w}" for k, w in bad) or None
    from . import one_day
    try:
        # (2026-12-21, atlas/one_day.py) a new row its page lists under a date ("wednesday december 23rd ...") is that
        # date's, not every Wednesday's (ATLAS_ONE_DAY); after the rewrite guard, which compares what the read said
        one_day.at_write(con, row, tags, did, before is None, evidence, page_text, page_url, fetched_at)
    except Exception as ex:  # noqa: BLE001 - a refinement of the record, never a condition of the write
        LOCATE_ERRORS["n"] += 1
        LOCATE_ERRORS["last"] = f"{did}: one_day {type(ex).__name__}: {str(ex)[:160]}"
    from . import holiday_end
    holiday_end.at_write(con, row, fetched_at)     # (2026-12-22) a holiday's offer ends that day
    if keep_urls:
        con.execute("DELETE FROM evidence WHERE deal_id=? AND url NOT IN (%s)" % ",".join("?" * len(keep_urls)),
                    [did] + list(keep_urls))
    if before is not None and row.get("scope") == "venue":
        from . import conditions         # (2026-12-22) the group a deal is for survives a new read that leaves it out
        conditions.keep_groups(con, did, row, [e.get("quote") for e in evidence or [] if e.get("quote")], page_text)
    store.upsert_deal(con, dict(row, deal_id=did), tags, evidence)
    after = terms_of(con, did)
    ext = extractor_of(source, extractor)
    h = None
    if page_text and page_url:
        h = _evidence_safely(con, did, page_text, page_url, fetched_at, ext, hints)
    status = "created" if before is None else "rewritten" if before != after else None
    if status:
        log_change(con, did, status, source, before, after, page_url, page_hash=h, extractor=ext)
    if flag and status == "rewritten":
        # (op59) written, but a moved term is not found on the page for this offer: flagged for a human read
        log_change(con, did, "unverified", source, before, after, page_url, reason=flag[:400], page_hash=h, extractor=ext)
    quotes = [e.get("quote") for e in evidence or [] if e.get("quote")]
    w = SimpleNamespace(row=row, tags=tags, before=before, after=after, status=status, ext=ext, parser=parser, quotes=quotes,
                        quote=next((e.get("quote") for e in evidence or [] if e.get("url") == page_url), None),
                        page=page_text if page_url else None, url=page_url, at=fetched_at or store.now_iso())
    _check_stored(con, did, w, source)
    return did


# ---------------------------------------------------------------- the checks of a stored row, in order (write_local's loop)
CRASHED = "check_crashed"       # deal_change status; reason "<rule>: <error>" (counted by `jobs refresh-status`)


def _not_deal(con, did, w):
    """(2026-12-06) A row of a non-deal class (a sign-up reward, a points pitch, a catering package ...) is held with its
    reason; a rewrite that is none of them loses the mark."""
    from . import holds, not_deal
    had = holds.get(con, not_deal.HOLD_KEY, did)
    not_deal.mark_at_write(con, did, w.row, w.tags, w.quotes)
    w.lifted = had is not None and holds.get(con, not_deal.HOLD_KEY, did) is None


def _row_check(con, did, w):
    """Held until the independent checker passes it as stored: a new row (2026-12-09), one the local model rewrote
    (2026-12-21), and one that passed and whose terms moved since (2026-12-22). After _not_deal: a classed row needs none,
    until the class is lifted: a row never judged is then as good as new."""
    from . import row_check
    if w.status == "created" or getattr(w, "lifted", False) and not con.execute(
            "SELECT 1 FROM meta WHERE k=?", (f"row_check:{did}",)).fetchone():
        row_check.stage(con, did)
    elif w.status == "rewritten" and (LOCAL_MARK in w.ext or terms_moved(w.before, w.after, w.tags) and row_check.again(con, did)):
        row_check.stage(con, did, row_check.MOVED)


def _terms(con, did, w):
    """(2026-11-30) A model-written row whose days disagree with the weekday words beside its quote, whose start date the
    page does not name, or whose channel / code is not the page's; a later write of terms the page states lifts it."""
    from . import row_terms
    if w.page and not w.parser:
        row_terms.after_write(con, did, w.quote, w.page, w.at[:10], quotes=w.quotes)


def _branch(con, did, w):
    """(2026-12-07) The page the row cites is another location's and prints none of this venue's identity."""
    from . import other_location
    if w.page:
        other_location.after_write(con, did, lineage.visible(w.page), w.url, w.quote)


RULES = (("not_deal", _not_deal), ("row_check", _row_check), ("terms", _terms), ("branch", _branch))


def _check_stored(con, did, w, source):
    """Every write of a row ends here (write_local, fold_into)."""
    for rule, check in RULES:
        con.execute("SAVEPOINT write_rule")
        try:
            check(con, did, w)
        except Exception as ex:  # noqa: BLE001 - (2026-12-22) a check that did not run is no pass: the row waits for its check
            from . import row_check
            con.execute("ROLLBACK TO SAVEPOINT write_rule")
            why = f"{rule}: {type(ex).__name__}: {str(ex)[:120]}"
            log_change(con, did, CRASHED, source, None, None, w.url, reason=why, extractor=w.ext)
            row_check.crashed(con, did, f"write check crashed: {why}")
        con.execute("RELEASE SAVEPOINT write_rule")


def terms_moved(before: dict, after: dict, tags: dict | None) -> bool:
    """Whether a rewrite changed what the deal gives or when (prices, days, hours, dates, code, the discount its title
    states), not only its wording. The next date of a special its page lists by date (one_day) is no change. Pure."""
    from . import conditions, one_day

    def saving(t):
        return {x[:2] for x in conditions._discounts(str(t.get("title") or "").lower())}
    moves = set(rewrite_moves(before, after))
    if one_day.LISTED in ((tags or {}).get("basis") or []):
        moves.discard("dates")
    return bool(moves) or (before.get("code") or None) != (after.get("code") or None) or saving(before) != saving(after)


def _priced(items) -> set[str]:
    return {i.get("name") for i in items or [] if i.get("price") is not None}


def states_other_offer(old: dict, new: dict) -> bool:
    """The stored row's title or items state a saving of their own, which the new row does not say again. Pure."""
    from . import discover, still_on_page
    said = f"{old['title']} " + " ".join(str(i.get("name") or "") for i in _json(old["items"]) or [])
    return still_on_page.offer_stated(said) and \
        discover._jacc(discover._title_words(old["title"]), discover._title_words(new["title"])) < 0.5


def own_row(old: dict, new: dict) -> bool:
    """Two rows of one slot that stay two: one states a saving without a price, the other a priced offer, at other days
    or hours (either may come first). One row has one schedule. Pure."""
    says = any(new.get(k) for k in ("days", "start_time", "end_time", "valid_from", "valid_to"))
    bare, priced = sorted((old, new), key=lambda r: bool(_priced(_json(r["items"]))))
    return bool(says and _priced(_json(priced["items"])) and not _priced(_json(bare["items"])) and
                not same_schedule(old, new) and states_other_offer(bare, priced))


def fold_into(con, did: str, d: dict, ev: list[dict], trust: str, source: str | None = None) -> None:
    """Fold a second row for the same slot into the stored deal: extra items, tags and evidence; trust only rises.
    A stored row that states no offer yet ("Happy hour 4-7pm") takes this one's title, items, prices and schedule; one
    that does ("half-price oysters") keeps them all and gets this one's added (2026-12-25), in the title where both fit. (ingest's merge, moved here
    unchanged; now logged.)"""
    old = con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
    if not old:
        return
    from . import discover, windows
    before = terms_of(con, did)
    try:
        items = json.loads(old["items"] or "[]")
    except ValueError:
        items = []
    best = trust if store.TRUST.index(trust) < store.TRUST.index(old["trust"]) else old["trust"]
    first, second = _priced(items), _priced(d["items"])
    stands = states_other_offer(old, d)
    if second and not first and not stands:
        # the title that replaces the stored one brings its whole schedule with it (2026-12-22: "4-5-6 every day" kept an
        # early bird's Mon-Fri, a Dec 28 night another offer's days); one that states none keeps the stored one
        when = {k: d.get(k) or None for k in ("days", "start_time", "end_time", "valid_from", "valid_to")}
        nodays = "days_unstated" in d.get("_markers", ["days_unstated"]) and not when["days"]
        says = any(when.values()) or not nodays
        windows.set_row(con, did, {
            "title": d["title"], "summary": d.get("summary"), "items": d["items"][:ITEMS_MAX],
            **{k: d.get(k) for k in ("price", "regular_price", "savings_abs", "savings_pct")}, **(when if says else {})},
            basis={"days_unstated": nodays, "hours_unstated": "hours_unstated" in d.get("_markers", ())} if says else None)
        added = d["items"][:ITEMS_MAX]
    else:
        if second and not first:
            items = [i for i in items if i.get("name") not in second]          # the same thing, now with its price
            both = f"{old['title']}; {d['title']}"
            windows.set_row(con, did, {"title": both if len(both) <= discover.TITLE_MAX else old["title"],
                                       "summary": " ".join(filter(None, (old["summary"], d.get("summary")))) or None})
        names = {i.get("name") for i in items}
        added = [i for i in d["items"] if i["name"] not in names][:max(0, ITEMS_MAX - len(items))]
        con.execute("UPDATE deals SET items=? WHERE deal_id=?", (json.dumps((items + added)[:ITEMS_MAX]), did))
    con.execute("UPDATE deals SET trust=?, last_confirmed=CASE WHEN ?='confirmed' THEN ? ELSE last_confirmed END "
                "WHERE deal_id=?", (best, best, store.now_iso(), did))
    for dim, values in discover._tags_of(d).items():
        if dim in ("basis", "country", "currency"):
            continue
        for v in values:
            if v:
                con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (did, dim, str(v).lower()[:60]))
    for e in ev:
        con.execute("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?,?,?,?)",
                    (did, e["url"], e.get("host"), e.get("kind") or "other", (e.get("quote") or "")[:160],
                     e.get("source_date"), int(bool(e.get("page_confirmed"))), e.get("checked_at") or store.now_iso()))
    from . import tiers
    page = tiers.cited(ev) or (ev[0] if ev else None)
    if page:
        record_items(con, did, added, page["url"], (d.get("_tier_texts") or {}).get(page["url"]), page.get("checked_at"),
                     extractor_of(source, d.get("_extractor")))
    from . import dishes
    dishes.relink(con, [did])           # title / items / family tags changed: the dish links follow
    after = terms_of(con, did)
    if after != before:
        log_change(con, did, "merged", source, before, after, (ev[0]["url"] if ev else None),
                   reason="a second row for the same slot folded in", extractor=extractor_of(source, d.get("_extractor")))
        row = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
        if row["scope"] == "venue":
            # (2026-12-22) the row as it stands now. No page: the page rules judged the first row, and keep what they found
            from . import not_deal
            _check_stored(con, did, SimpleNamespace(
                row=row, tags=not_deal._tags_of(con, did), quotes=not_deal._quotes_of(con, did), before=before, after=after,
                status="rewritten", page=None, url=None, ext=extractor_of(source, d.get("_extractor"))), source)


def set_status(con, did: str, status: str, *, source: str, reason: str | None = None, url: str | None = None,
               checked_at: str | None = None, page_hash: str | None = None) -> None:
    """Expire (status 'expired') or restore ('active') one deal; last_checked moves to checked_at when given (as the
    retiring callers did). Logged as expired | restored."""
    if status not in STATUSES:
        raise InvalidDeal(f"status {status!r}")
    if status == "active":
        # (review of #76) a deal at a venue outside the 50 US states and DC, or marked out of scope, is never put back
        # to active (`jobs refresh-reeval` restores through here): the same rule as store.upsert_deal
        from . import scope
        r = con.execute("SELECT scope, venue_id FROM deals WHERE deal_id=?", (did,)).fetchone()
        if r is not None and r[0] == "venue" and scope.venue_out(con, r[1]):
            return
    before = terms_of(con, did)
    if checked_at:
        con.execute("UPDATE deals SET status=?, last_checked=? WHERE deal_id=?", (status, checked_at, did))
    else:
        con.execute("UPDATE deals SET status=? WHERE deal_id=?", (status, did))
    if before is not None and before.get("status") != status:
        log_change(con, did, "restored" if status == "active" else status, source, before, terms_of(con, did), url,
                   reason, page_hash)


def seen_present(con, did: str, url: str, now: str) -> None:
    """The refresh read the deal's page and found it: its read dates move (last_confirmed only for a confirmed row),
    the cited evidence's checked_at, and its v2 fields' checked_at (the spans were all found: refresh.judge_deal)."""
    con.execute("UPDATE deals SET last_checked=?, last_confirmed=CASE WHEN trust='confirmed' THEN ? ELSE last_confirmed END "
                "WHERE deal_id=?", (now, now, did))
    con.execute("UPDATE evidence SET checked_at=? WHERE deal_id=? AND url=?", (now, did, url))
    con.execute("UPDATE deal_field SET checked_at=? WHERE deal_id=? AND url=?", (now, did, url))


def repoint(con, did: str, old_url: str, new_url: str, quote: str, *, source: str, reason: str, at: str,
            page_text: str | None = None, kind: str | None = None) -> str | None:
    """(2026-11-24, op59 "Sibling pages before a retirement") The deal's offer was found on another page of the same
    site after missing twice on the page it cited: the citation moves there. The new page becomes the deal's confirmed
    own-site evidence (with the words found there as its quote), the old page's evidence stays on file unconfirmed
    (it was read today and does not state the offer, so tiers.cited, and with it refresh.link, now pick the new page),
    its v2 spans are located on the new page's text when it was read in this run, and a deal_change row `repointed`
    records old -> new page with the reason (terms unchanged). Returns the v2 snapshot hash (None without page text
    or when locating failed). Caller commits."""
    from urllib.parse import urlparse
    k = kind or (con.execute("SELECT kind FROM evidence WHERE deal_id=? AND url=?", (did, old_url)).fetchone() or
                 ["venue_site"])[0]
    con.execute("INSERT OR REPLACE INTO evidence VALUES (?,?,?,?,?,?,?,?)",
                (did, new_url, urlparse(new_url).hostname, k, (quote or "")[:160], None, 1, at))
    con.execute("UPDATE evidence SET page_confirmed=0 WHERE deal_id=? AND url=?", (did, old_url))
    h = None
    if page_text:
        r = con.execute("SELECT extractor FROM deal_field WHERE deal_id=? LIMIT 1", (did,)).fetchone()
        h = _evidence_safely(con, did, page_text, new_url, at, (r[0] if r and r[0] else extractor_of(source, None)))
    if h is None:
        # (review of #65) not located on the new page: the old page's spans must not stay, or the next refresh checks
        # them against the new page's text (refresh.judge_deal reads every span of the deal) and misses the row there
        con.execute("DELETE FROM deal_field WHERE deal_id=? AND url<>?", (did, new_url))
    t = terms_of(con, did)
    log_change(con, did, "repointed", source, t, t, new_url, reason=f"{reason} (was {old_url})", page_hash=h,
               extractor=extractor_of(source, None))
    return h


def touch(con, did: str, now: str) -> None:
    """A read that did not find the deal: only last_checked moves."""
    con.execute("UPDATE deals SET last_checked=? WHERE deal_id=?", (now, did))
