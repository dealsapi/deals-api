"""Third-party-only local rows are not served (2026-11-27, owner's decision; docs/DECISIONS.md "Third-party-only rows
are not served anywhere").

PR #79 stopped serving chain offers none of whose sources is the chain's own page or release
(chain_offers.third_party_only / agree_with_deals). The local side did not follow: on the 11-27 copies 10 served venue
rows rested only on pages that are not the venue's own (all ten one food hall's blog post, "best lunch specials", for
its vendors). This module applies the same rule to local rows.

THE RULE (a serving state derived at read time, tiers.load; nothing is written to set or clear it, nothing is
retired). An active venue row is held, reason `third_party_only`, while
  - its trust is not `confirmed` (`reported` or `corroborated`: store.TRUST; verify.trust_of gives `confirmed` only
    when the venue's own page we fetched carries the deal's facts, so a `confirmed` row is never judged here), and
  - it has at least one source, and none of them is OWN: a page the deal's facts were confirmed on
    (page_confirmed = 1) that is the venue's own site (the same site as its website, tiers.site_key; or a host
    named for the business, verify._name_in_host) or the brand's own page / release (kind brand_site / press, as
    for chain offers).
(2026-12-22, docs/DECISIONS.md "Not the venue's own word") And, whatever its trust, while
  - every page its facts were confirmed on is a generated place page (layers.GENERATED_HOSTS: one subdomain per business,
    made by a directory, which the name-in-host test above took for the venue's own) or a deal-listing site's
    (verify.DEAL_LISTING_HOSTS), or
  - the extraction's own summary says the offer is a customer's remark (said_by_customer: "per a customer review quoted
    on the page"), on whatever site: "$1 tacos every Tuesday" was a diner's sentence of unknown date.
It is served again by itself as soon as an own source is added (the refresh confirming it on the venue's page, or
`jobs own-source --apply` below). The owner's word wins: a `rejected` / `unserved` decision as always (tiers.load
applies it after this), and a latest decision of `restore` lifts this hold. ATLAS_THIRD_PARTY_LOCAL=0 turns the rule
off (serving as before).

`jobs own-source [--dry-run | --apply]` (store only: no fetch, no model) looks for each held row's offer in the
pages of the venue's own site we already hold (siblings.held_text: read within FRESH_D days, not older than the
page's last change; the site of its website, and any held site named for the business) and, where the row's own
quote is there word for word (case and spacing aside, at least MIN_QUOTE characters), adds that page as a confirmed
own-site source (evidence, deal_change `own_source`): the row is then served again by the rule above. A row with an
owner decision is never touched."""
from __future__ import annotations

import json
import os
import re
from ..switches import switch as _switch
from datetime import datetime, timezone

ON = _switch("ATLAS_THIRD_PARTY_LOCAL")
REASON = "third_party_only"
OWN_KINDS = ("brand_site", "press")       # chain_offers.OWN_SOURCE_KINDS: the brand's own page or its own release
FRESH_D = 7
MIN_QUOTE = 16


def _site(url: str | None) -> str:
    from . import tiers
    return tiers.site_key(url) if url else ""


def own_site_of(venue: dict | None) -> str:
    """The site of the venue's own website ('' when it has none, or it is a social / directory / editorial page)."""
    from . import verify
    w = (venue or {}).get("website")
    h = verify.host_of(w)
    if not h or verify._in(h, verify.SOCIAL_HOSTS) or verify._in(h, verify.DIRECTORY_HOSTS) or \
            verify._in(h, verify.EDITORIAL_HOSTS):
        return ""
    return _site(w)


def is_own_page(url: str | None, venue: dict | None) -> bool:
    """The page is on the venue's own site: its website's site, or a host named for the business. Pure."""
    from . import verify
    if not url:
        return False
    own = own_site_of(venue)
    if own and _site(url) == own:
        return True
    return verify.name_host_owned(venue, verify.host_of(url))


def own_source(e: dict, venue: dict | None) -> bool:
    """One evidence row is the venue's (or its brand's) own word, read by us with the deal's facts on it. Pure."""
    if not e.get("page_confirmed"):
        return False
    if e.get("kind") in OWN_KINDS:
        return True
    return is_own_page(e.get("url"), venue)


# the summary's own words for where the offer was read; not an offer that asks FOR a review ("leave a Google review")
_REMARK = re.compile(r"\breviews? (?:page|on|quoted|says?|mentions?|describes?)\b|\b(?:customer|guest|diner|yelp|google|"
                     r"tripadvisor|\d{4}) reviews?\b|\breviewers?\b|\bin a review\b|\btestimonial", re.I)
_ASKS_FOR = re.compile(r"\b(?:leav\w+|writ\w+|post\w*|giv\w+|submit\w*|rat\w+|check\w*[- ]in|mention\w*|add\w*|shar\w+)\b"
                       r"[^.]{0,60}\b(?:review|yelp|google|facebook|tripadvisor)|\breview us\b", re.I)


def said_by_customer(row: dict) -> bool:
    """The row's own title or summary says a customer's review states the offer. Pure."""
    words = f"{row.get('title') or ''}. {row.get('summary') or ''}"
    return bool(_REMARK.search(words)) and not _ASKS_FOR.search(words)


def generated_only(evidence: list[dict]) -> bool:
    """Every page the deal's facts were confirmed on is a directory's: a generated place page, or a site that lists many
    businesses' deals (verify.DEAL_LISTING_HOSTS). Pure."""
    from . import layers, verify
    hosts = [verify.host_of(e.get("url")) for e in evidence if e.get("page_confirmed")]
    return bool(hosts) and all(verify._in(h, layers.GENERATED_HOSTS + verify.DEAL_LISTING_HOSTS) for h in hosts)


def third_party_only(row: dict, evidence: list[dict], venue: dict | None) -> bool:
    """THE rule for one local row (see the module doc). Pure."""
    if row.get("scope") != "venue":
        return False
    ev = [e for e in evidence or [] if isinstance(e, dict) and e.get("url")]
    if said_by_customer(row) or generated_only(ev):
        return True
    if row.get("trust") == "confirmed":
        return False
    return bool(ev) and not any(own_source(e, venue) for e in ev)


def other_site(d: dict, evidence: list[dict] | None = None) -> bool:
    """(2026-12-21, plain wording) Whether a row may be described as another site's report: judged by where its evidence
    comes from, never by its trust alone (a chain offer read on the chain's own page is `reported` too, when uncertain).
    THE one decision for the words of every surface, served as `other_site`; `third_party`, trust and ranking do not
    read it. A price read off the shop's own name is not a report. Pure."""
    from . import chain_offers
    if d.get("trust") == "confirmed" or d.get("name_row"):
        return False
    o = d.get("offer")
    if isinstance(o, dict) and o.get("sources"):
        return chain_offers.third_party_only(o) or chain_offers.news_source(o) is not None
    ev = [e for e in (d.get("evidence") if evidence is None else evidence) or [] if isinstance(e, dict)]
    own = [e for e in ev if e.get("kind") in chain_offers.OWN_SOURCE_KINDS or is_own_page(e.get("url"), d.get("venue"))]
    # its own page is the source when the deal was found there, or when no other site has it either (a blog that carries
    # the deal, beside an own page read without it, is the source)
    if own and (any(e.get("page_confirmed") for e in own) or not any(e.get("page_confirmed") for e in ev)):
        return False
    return third_party_only(d, ev, d.get("venue")) if d.get("scope") == "venue" else bool(ev)


def held(con, deal_ids: list[str], force: bool = False) -> dict[str, str]:
    """{deal_id: REASON} of the given rows the rule holds (active venue rows only), a latest owner `restore` lifting
    it. {} when the rule is off (force: judged anyway). Reads only."""
    if not (ON or force) or not deal_ids:
        return {}
    from . import doubt, layers, verify
    cand: dict[str, dict] = {}
    # a `confirmed` row is read only when its words or a host it cites could make it one of the two 2026-12-22 cases
    gen = " OR ".join(f"e.url LIKE '%.{h}%' OR e.url LIKE '%//{h}%'" for h in layers.GENERATED_HOSTS + verify.DEAL_LISTING_HOSTS)
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        for r in con.execute(
                f"SELECT d.deal_id, d.scope, d.trust, d.venue_id, v.name, v.website, d.title, d.summary FROM deals d LEFT JOIN venues v "
                f"USING(venue_id) WHERE d.deal_id IN ({','.join('?' * len(chunk))}) AND d.status='active' AND "
                f"d.scope='venue' AND (d.trust<>'confirmed' OR d.summary LIKE '%review%' OR d.title LIKE '%review%' OR "
                f"d.summary LIKE '%testimonial%' OR EXISTS (SELECT 1 FROM evidence e WHERE e.deal_id=d.deal_id AND "
                f"({gen})))", chunk):
            cand[r[0]] = {"row": {"scope": r[1], "trust": r[2], "title": r[6], "summary": r[7]}, "venue": {"venue_id": r[3], "name": r[4], "website": r[5]},
                          "ev": []}
    if not cand:
        return {}
    ids = list(cand)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for did, url, kind, pc in con.execute(
                f"SELECT deal_id, url, kind, page_confirmed FROM evidence WHERE deal_id IN ({','.join('?' * len(chunk))})",
                chunk):
            cand[did]["ev"].append({"url": url, "kind": kind, "page_confirmed": pc})
    out = {did: REASON for did, c in cand.items() if third_party_only(c["row"], c["ev"], c["venue"])}
    for did in doubt._restored_after(con, list(out)):
        out.pop(did, None)
    return out


def affected(con) -> list[str]:
    """Every active venue row the rule holds now (ignores the off switch). Reads only."""
    ids = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE status='active' AND scope='venue' AND "
                                     "trust<>'confirmed'")]
    return sorted(held(con, ids, force=True))


# ---- jobs own-source: the venue's own stored pages, searched for the row's own words --------------------------------
def _fold(s: str | None) -> str:
    from .dead_pages import _fold as f
    return f(s)


def candidate_pages(con, venue: dict) -> list[str]:
    """The pages we hold of the venue's own site(s): its website's site, and any held site named for the business.
    Reads only."""
    from . import dead_pages, verify
    sites: set[str] = set()
    own = own_site_of(venue)
    if own:
        sites.add(own)
    for (site,) in con.execute("SELECT DISTINCT site FROM site_page WHERE status='ok'"):
        if site and "/" not in site and verify.name_host_owned(venue, site):
            sites.add(site)
    out: list[str] = []
    for s in sorted(sites):
        seed = f"https://{s}/"
        for u in [seed] + dead_pages.site_pages_of(con, seed):
            if u not in out and is_own_page(u, venue):
                out.append(u)
    w = venue.get("website")
    if w and is_own_page(w, venue) and w not in out:
        out.insert(0, w)
    return out


def find(con, did: str, now: datetime | None = None) -> dict:
    """{deal_id, title, venue, sources, quote, verdict, url, at, pages}: 'add' (the quote is on an own page, word for
    word), 'not_on_own_pages', 'no_own_pages' (none held, or none fresh), 'no_quote' / 'quote_too_short',
    'owner_decision'. Reads only."""
    from . import dead_pages, siblings
    d = con.execute("SELECT d.deal_id, d.title, d.venue_id, d.trust, v.name, v.website FROM deals d LEFT JOIN venues v "
                    "USING(venue_id) WHERE d.deal_id=?", (did,)).fetchone()
    if not d:
        return {"deal_id": did, "verdict": "no_row"}
    venue = {"venue_id": d[2], "name": d[4], "website": d[5]}
    ev = [dict(zip(("url", "kind", "host", "quote", "page_confirmed"), r)) for r in con.execute(
        "SELECT url, kind, host, quote, page_confirmed FROM evidence WHERE deal_id=?", (did,))]
    out = {"deal_id": did, "title": d[1], "venue": d[4], "website": d[5], "trust": d[3],
           "sources": [{k: e[k] for k in ("url", "kind", "page_confirmed")} for e in ev]}
    if con.execute("SELECT 1 FROM deal_override WHERE deal_id=?", (did,)).fetchone():
        return {**out, "verdict": "owner_decision"}
    quotes = [e["quote"] for e in ev if e.get("quote")]
    if not quotes:
        return {**out, "verdict": "no_quote"}
    quotes = [q for q in quotes if len(_fold(q)) >= MIN_QUOTE]
    if not quotes:
        return {**out, "verdict": "quote_too_short"}
    since = siblings.since_iso(FRESH_D * 24.0, now)
    pages = candidate_pages(con, venue)
    read = 0
    for u in pages:
        w = dead_pages._watch(con, u)
        if w and (w[1] in ("refused", "skipped") or (w[1] == "failed" and (w[2] or 0) in (404, 410))):
            continue
        got = siblings.held_text(con, w[0] if w else u, since)
        if not got:
            continue
        read += 1
        text, src, at = got
        ft = _fold(text)
        for q in quotes:
            if _fold(q) in ft:
                return {**out, "verdict": "add", "url": w[0] if w else u, "quote": q, "src": src, "at": at,
                        "pages": len(pages), "read": read}
    return {**out, "verdict": "not_on_own_pages" if read else "no_own_pages", "quote": quotes[0],
            "pages": len(pages), "read": read}


def run(con, apply: bool = False, report: str | None = None, now: datetime | None = None) -> dict:
    """Every row the rule holds: find() it; with apply, add the own page found as a confirmed own-site source
    (evidence + deal_change `own_source`) and commit. Returns counts and the rows."""
    from . import writer
    ids = affected(con)
    out = {"held": len(ids), "added": 0, "by_verdict": {}, "rows": [], "dry_run": not apply}
    rep = open(report, "a") if report else None
    try:
        for did in ids:
            f = find(con, did, now)
            out["rows"].append(f)
            out["by_verdict"][f["verdict"]] = out["by_verdict"].get(f["verdict"], 0) + 1
            if rep:
                rep.write(json.dumps(f, default=str, ensure_ascii=False) + "\n")
            if f["verdict"] != "add":
                continue
            out["added"] += 1
            if apply:
                from . import verify
                at = str(f.get("at") or (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"))
                con.execute("INSERT OR IGNORE INTO evidence (deal_id, url, host, kind, quote, source_date, page_confirmed, "
                            "checked_at) VALUES (?,?,?,?,?,?,?,?)",
                            (did, f["url"], verify.host_of(f["url"]), "venue_site", f["quote"][:160], None, 1, at))
                con.execute("UPDATE evidence SET page_confirmed=1, kind='venue_site', checked_at=? WHERE deal_id=? AND "
                            "url=?", (at, did, f["url"]))
                writer.log_change(con, did, "own_source", "own-source", None, None, url=f["url"],
                                  reason=f"the row's quote is word for word on the venue's own page {f['url']} "
                                         f"(held text, {f.get('src')}, read {str(f.get('at'))[:10]})")
        if apply:
            con.commit()
    finally:
        if rep:
            rep.close()
    return out
