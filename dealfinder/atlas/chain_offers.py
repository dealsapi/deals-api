"""Chain offers as a first-class table (docs/SEEDED-COVERAGE.md "C0. The chain offer table"). Prototype.

One row per national chain offer, with a stable identity, joined to branches by brand at ask time. Readers (the
brand page job, press releases, archived copies, a newsletter inbox) never write rows directly: they PROPOSE a dated
change. Deterministic rules check each proposal against the page text it cites. A change the rules settle is applied
at once. One they cannot settle is queued for review: an independent reviewing agent by default, with a short daily
diff the owner can skim or override. Uncertain offers are served labelled and never lead; they are not dropped.

Review of PR #37 (2026-11-19) tightened what the prototype claimed:
- first sight goes through review: a new offer is stored `uncertain` and queued even when its words are on the page
  (Checkers "BOGO available on burgers and sandwiches" is on its page, but only as a sign-up offer); a gate is
  removed only by a reviewer; the daily check never promotes an offer that has a queued change;
- offers the owner does not serve (sign-up, new-customer, paid membership) are `excluded`: kept, never served;
- `offer_kind` is typed: 'lto' when the offer's own words say limited time or it has an end date, 'standing' for a
  value menu. A limited-time meal is a deal, not an everyday combo (McDonald's $4 breakfast meal, live 2026-11-19);
- "chain" means a chain of the seed list or the registry AND a branch whose own name agrees with every distinctive
  word of the chain's name: a bare map brand tag never makes a branch (Ike's tagged Subway, Red Rooster keyed
  'red lobster' by the fuzzy resolver, Breads Bakery tagged with its own brand);
- the join to branches is `rank.attach_brand_deals` (regions, country, team areas), not a second copy of it;
- the daily check skips pages in their rest period, treats a script shell or a page showing none of the chain's
  offers as unread (the PR #34 `page_status` guard), ends an offer past its stated end date, and does not confirm an
  offer whose price sits next to weekdays the offer lacks (Einstein "$9 bagel bucket" vs "$9 Mondays").

Tables (store.SCHEMA): `chain_offer` (the offers) and `chain_offer_change` (every proposal, verdict and reviewer).
Chain table PR (2026-11-19): `is_branch` is the one definition of a chain branch in serving; the brand job proposes
(`from_brand_job`), `propose` / `recheck` are the rules, `review` the agent, `override` the owner, `daily_diff` the
owner's read; `served` / `as_deal` are the read path (always on since 2026-11-23; the ATLAS_CHAIN_TABLE switch is
no longer read) and the `deals` brand rows are not read. `migrate` copies brand rows across (the tests' setup; the
one-off `jobs chain-migrate` command was removed 2026-11-23).
"""
from __future__ import annotations

import json
import os
from ..switches import switch as _switch
import re
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from .once import read_once
from . import plain as _plain
from . import store, verify

CONF_HIGH_DAYS = 3        # own page, confirmed by our fetch within this many days -> high
CONF_MED_DAYS = 14        # own page within 14 days, an archived capture <= 14 days old, or a dated release -> medium
SERVABLE = ("active", "uncertain")
# gates of offers the owner does not serve (2026-11-17 decisions): a reward for joining, a first order, a paid club
EXCLUDED_GATES = {"new_customer", "signup", "membership"}
# not a condition on the person: the chain lets franchisees opt out ("at participating restaurants")
PARTICIPATING_GATES = {"select_locations"}
_LTO = re.compile(r"\blimited[- ]time\b|\bfor a limited time\b|\bwhile supplies last\b|\blto\b|\bfor a short time\b|"
                  r"\bonly through\b|\bavailable (?:now )?through\b|\bends? (?:on )?(?:jan|feb|mar|apr|may|jun|jul|aug|"
                  r"sep|oct|nov|dec)", re.I)
_STANDING = re.compile(r"(?:\b(?:value|dollar|everyday|under)[- ]+|\$\d+(?:\.\d\d)?\s+(?:and up\s+)?)(?:\$\d+\s+)?menu\b|"
                       r"\beveryday value\b|\bstanding\b.{0,30}\bmenu\b", re.I)
_WEEKDAY = re.compile(r"\b(?:every\s+)?(mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?s?\b", re.I)


def _j(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True) if v is not None else None


def _jl(v) -> list:
    if isinstance(v, list):
        return v
    try:
        x = json.loads(v) if v else []
        return x if isinstance(x, list) else []
    except (TypeError, ValueError):
        return []


def _age_days(iso: str | None) -> float:
    if not iso:
        return 9e9
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() / 86400
    except ValueError:
        return 9e9


def confidence_of(sources: list[dict]) -> str:
    """high: an own page our fetch confirmed within CONF_HIGH_DAYS; medium: own page within CONF_MED_DAYS, an archived
    capture or a release dated within that; low: anything else (third-party only, old)."""
    best = "low"
    for s in sources:
        own = s.get("kind") == "brand_site"
        arch = bool(verify.archived(s.get("url")))
        age = _age_days(s.get("checked_at"))
        if own and not arch and s.get("page_confirmed") and age <= CONF_HIGH_DAYS:
            return "high"
        if (own and s.get("page_confirmed") and age <= CONF_MED_DAYS) or \
                (s.get("kind") in ("press", "email") and _age_days(s.get("source_date")) <= CONF_MED_DAYS):
            # (2026-12-15) a chain's own marketing email (atlas/chain_email.py) is dated like a release
            best = "medium"
    return best


_HAPPY = re.compile(r"\bhappy[- ]?hours?\b|\bsocial hour\b", re.I)


def offer_kind_of(o: dict, extra: str = "") -> str | None:
    """'happy_hour' when the reader typed it so (deal_type happy_hour) or its title calls it a happy hour (2026-11-20:
    a recurring window, never a limited-time deal, whatever else its words say); 'lto' when the offer's words (title,
    terms, its quotes, or `extra` page text near it) say limited time, or it has an end date; 'standing' for a value
    menu; None when nothing says (an unknown kind is not a deal claim)."""
    if o.get("deal_type") == "happy_hour" or _HAPPY.search(str(o.get("title") or "")):
        return "happy_hour"
    words = " ".join([str(o.get("title") or ""), str(o.get("terms") or ""), extra,
                      *[str(s.get("quote") or "") for s in _jl(o.get("sources"))]])
    if _LTO.search(words) or o.get("valid_to"):
        return "lto"
    if _STANDING.search(f"{o.get('title') or ''}. {o.get('terms') or ''}") or o.get("deal_type") in ("value_menu",
                                                                                                      "standing_menu"):
        return "standing"
    return None


_NUMW = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10, "twelve": 12, "a dozen": 12, "dozen": 12}
# (review of #45) not the end of a price range or a menu number: "$12-13 burgers", "#4 chicken sandwich"
_N = r"(?<![$£€\d.,/#-])(\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|twelve|a dozen)(?![\d.,/]\d)" \
     r"(?!\s*-?\s*(?:oz|ounces?|lbs?|pounds?|in|inch(?:es)?|\"|%|lit(?:er|re)s?|toppings?|courses?|slices?)\b)"
_PHRASE = r"((?:[\w'’&.-]+\s+){0,3}[\w'’&-]+)"        # up to 4 words; the first dish in them is what is counted
# (the phrase is read ahead, not consumed: "four chili dogs & two chili cheese fries" counts both; review of #40)
# (review of #45) not a choice among a menu's dishes: "one of 6 burgers", "any of 16 pizzas"
_COUNTED = re.compile(rf"(?<!\bone of )(?<!\bany of )(?<!\bchoice of )\b{_N}(?:\s*-?\s*(?:pc|pcs|piece|pieces|ct|count)\b\.?)?\s+(?={_PHRASE})", re.I)
# "order 2 single Shackburgers, get 1 free", "buy one burger get one": the count is both together
_BUY_GET = re.compile(rf"\b(?:buy|order|purchase)\s+(?:any\s+)?{_N}\s+(.{{0,50}}?),?\s+(?:and\s+)?get\s+(\d|one|a|an)\b", re.I)
# a minimum count: "2 or more", "mix & match any 2", "2-item minimum", "pick two"
_MIN_QTY = re.compile(rf"\b{_N}\s+or\s+more\b(?:\s+{_PHRASE})?|\b(?:mix\s*(?:&|and)\s*match|pick|choose|any)\s+(?:any\s+)?"
                      rf"{_N}\s+{_PHRASE}|\b{_N}[- ]items?\s+minimum\b", re.I)
_DOZEN = re.compile(r"(?<!half\s)(?<!half-)(?<!over a )(?<!than a )\b(?:baker'?s\s+)?dozen\b", re.I)
# where the noun phrase a count is of ends (_count_limit)
_HEAD_CUT = re.compile(r"\s+(?:(?:and|with|or|plus|for|in|on|at|from|to)\b|'?n'?(?=\s))|[,;:+&(]", re.I)
_MIXED = re.compile(r"\b(?:items?|things|favorites|eligible)\b", re.I)


def _n(w: str | None) -> int | None:
    if not w:
        return None
    w = w.lower().strip()
    return int(w) if w.isdigit() else _NUMW.get(w)


def _count_limit(phrase: str) -> int | None:
    """The party_size count for the first dish a phrase names (or anything above it in the Dish taxonomy), or None."""
    from . import ontology
    counts = (ontology._DATA.get("party_size") or {}).get("counts") or {}
    # (review of #45) the count is of the noun phrase right after it, up to the first joining word: "2-piece chick'n
    # and fries" counts chick'n, not fries; "6 pieces chicken or tenders" counts chicken
    head = _HEAD_CUT.split(phrase or "", maxsplit=1)[0]
    ds = ontology.dishes_in(head, guard=False)
    if not ds:
        return None
    # names are head-final: the last dish the phrase names is what is counted ("Korean fried chicken wings" is wings,
    # "chicken wontons" dumplings, "chicken sandwiches" sandwiches)
    d = ds[-1][0]
    # a slice is pizza for an ask, but it is counted as slices: two slices are one person's lunch (party_size `slice`)
    if "slice" in counts and d == "pizza" and re.search(r"\bslices?\b", head, re.I):
        return counts["slice"]
    # the dish's own count, else its nearest listed ancestor's (wings are chicken, but 10 wings are one person's); two
    # ancestors as near: the smaller count (a chicken sandwich is a sandwich: 3, not chicken's 6)
    near = sorted((ontology.distance(k, d), counts[k]) for k in ({d} | set(ontology.ancestors(d))) if k in counts
                  and ontology.distance(k, d) is not None)
    return near[0][1] if near else None


def serves_of(o: dict) -> dict:
    """(2026-11-20, blind s8 test: Pizza Hut's two-pizza box, ten chili dogs, 30-piece wings, "order 2 Shackburgers,
    get 1 free" and Domino's "2 or more" medium pizzas led one person's dinner ask.) Who an offer feeds, by rule from
    its own words (title, terms, item names), never a model's reading: {"serves": "group" | "one", "min_qty": int or
    None}. Group: the `family meal` Dish pattern (family feasts, "serves 4", party packs), ontology.json party_size
    `words` (a 2-liter, "for the table"), a stated count of a dish at or above its party_size count (a minimum on one
    dish counts too: "medium specialty pizzas ... 2 or more"), or a priced trio / box / bundle at or above
    `bundle_price` whose contents are unstated. A minimum on mixed items ("two or more eligible items") is min_qty."""
    from . import ontology
    ps = ontology._DATA.get("party_size") or {}
    title, terms = str(o.get("title") or ""), str(o.get("terms") or "")
    group = family_offer(o, kids=False)
    text = f"{title}. {terms}"          # counts: the offer's own sentence (an item list can carry a sibling coupon's)
    for m in _COUNTED.finditer(text):
        n, lim = _n(m.group(1)), _count_limit(m.group(2))
        group = group or bool(n and lim and n >= lim)
    for m in _BUY_GET.finditer(text):
        n, k, lim = _n(m.group(1)), _n(m.group(3)), _count_limit(m.group(2))
        # (review of #40) a dish with no count of its own: four or more of it is a group's ("buy 2 bowls, get 2 free")
        group = group or bool(n and k and (n + k >= lim if lim else n + k >= 4))
    for m in _DOZEN.finditer(text):
        # (review of #40) a dozen (or a baker's dozen) of anything counted at 12 or less, or of no listed dish, is a box
        # to share: Einstein's baker's dozen bagels, Krispy Kreme's "buy any dozen, get a dozen"; a dozen wings is not
        lim = _count_limit(text[m.end():m.end() + 40]) or _count_limit(title)
        group = group or not lim or lim <= 12
    min_qty = None
    for m in _MIN_QTY.finditer(title + ". " + terms):
        n = _n(m.group(1) or m.group(3) or m.group(5))
        what = m.group(2) or m.group(4) or ("items" if m.group(5) else "")
        if not n or n < 2 or not re.search(r"\beach\b", title + " " + terms, re.I):
            continue                    # (one price for "choose 2" is one combo: Corner Bakery's two halves and a side)
        min_qty = max(min_qty or 0, n)
        if not _MIXED.search(what):
            # the minimum is on the dish the title prices ("Medium specialty pizzas $9.99 each ... 2 or more")
            lim = _count_limit(what) or (_count_limit(title) if len({d for d, _ in ontology.dishes_in(title, guard=False)}) == 1
                                         else None)
            group = group or bool(lim and n >= lim)
    # (review of #45) a price per person is one person's order whatever it holds ("$45 per person for bottomless
    # tacos", "£30 pp"); family_offer already reads it so for a priced bundle
    if group and _PER_PERSON.search(f"{title} {terms}") and not family_offer(o, kids=False):
        group = False
    return {"serves": "group" if group else "one", "min_qty": min_qty}


# a price per person, not a purchase limit ("limit 2 per guest")
_PER_PERSON = re.compile(r"[$£€]\s?\d+(?:[.,]\d\d)?\s*(?:per\s+(?:person|guest|head)\b|pp\b|/\s?person\b)", re.I)


def family_offer(o: dict, kids: bool = True) -> bool:
    """An offer MADE for a table (2026-11-20, live: "family dinner deals" led with Shake Shack's buy-2-get-1 code):
    the `family meal` Dish pattern (family feasts, "serves 4", party packs), ontology.json party_size `words` (a
    2-liter, "for the table"), a priced trio / box / bundle at or above `bundle_price` (not priced per person), or
    (kids=True) kids eat free. A count of one dish ("2 pizzas", "buy 2 get 1") feeds several too (serves_of), but is a
    buy-several deal, not a family offer: a group ask puts family offers first. Kids eat free is no party-size offer
    (serves_of passes kids=False: it keeps its own "with kids" label)."""
    from . import ontology
    ps = ontology._DATA.get("party_size") or {}
    items = o.get("items")
    items = json.loads(items) if isinstance(items, str) else (items or [])
    names = " ; ".join(str(i.get("name") or "") for i in items if isinstance(i, dict))
    title, terms = str(o.get("title") or ""), str(o.get("terms") or "")
    text = f"{title}. {terms}. {names}"
    if re.search(ontology.DISH.get("family meal", {}).get("pattern") or r"(?!x)x", text, re.I) or \
            (ps.get("words") and re.search(ps["words"], text, re.I)) or \
            (kids and re.search(r"\bkids? (?:eat|dine|meals?) free\b|\bfree kids?\b", f"{title}. {terms}", re.I)):
        return True
    # (review of #40) items that name a dish do not make a priced bundle one person's: Schlotzsky's $36.99 pizza plus
    # bundle (a pizza 4-pack) was; a per-person price is one person's
    if ps.get("bundle_words") and re.search(ps["bundle_words"], title, re.I) and \
            not re.search(r"\bper\s+(?:person|guest)\b", title + " " + terms, re.I):
        prices = [float(x) for x in re.findall(r"\$\s?(\d+(?:\.\d\d)?)", title)]
        return bool(prices and min(prices) >= float(ps.get("bundle_price") or 1e9))
    return False


def dayparts_of(o: dict) -> list[str] | None:
    """(2026-11-20, live: Ledo's "$12.99 dine-in lunch" and Benihana's "Power lunch" were typed lunch, dinner and late
    night; Wendy's "for breakfast, lunch or dinner" breakfast only.) The meals an offer's own title names, by the one
    rule the ranker cuts an hour-less window with (rank._title_dayparts: "lunch to late night" runs through dinner);
    None when it names none (the reader's dayparts stand)."""
    from . import rank
    return sorted(d for d in rank._title_dayparts(str(o.get("title") or "")) if d != "happy_hour") or None


def regions_of(o: dict) -> str | None:
    """(review of #42) The offer's regions (JSON) without the states its own words name only as boilerplate or as where
    a food comes from (discover.brand_regions: Bruegger's "made-in-Vermont cream cheese" made it a Vermont-only
    offer). A region limit must come from words about where the offer runs."""
    from . import discover
    text = f"{o.get('title') or ''}. {o.get('terms') or ''}"
    r = discover.brand_regions(o.get("regions"), text)
    return _j(r) if r else None


@lru_cache(maxsize=4096)
def _serves_memo(title, terms, items) -> dict:
    return serves_of({"title": title, "terms": terms, "items": items})


def status_for(conf: str, gates, deal_status: str = "active") -> str:
    if deal_status != "active":
        return "ended"
    if EXCLUDED_GATES & set(gates or ()):
        return "excluded"
    return "active" if conf != "low" else "uncertain"


def offer_from_deal(con, d: dict) -> dict:
    """A `deals` brand row (with its evidence, gates, windows and dish links) as a chain_offer row."""
    did = d["deal_id"]
    ev = [dict(e) for e in con.execute("SELECT url, kind, quote, source_date, page_confirmed, checked_at FROM evidence "
                                       "WHERE deal_id=?", (did,))]
    tags: dict = {}
    for dim, val in con.execute(f"SELECT dim, value FROM tags WHERE deal_id=? AND {store.SHOWN_DIMS}", (did,)):
        tags.setdefault(dim, []).append(val)
    from . import windows as _windows
    # (review of PR #38) only windows derived from this version of the row, as search reads them (windows.attach):
    # a stale window (the row retitled since, McDonald's $8 QPC) said "hours unstated" where the row says all day
    sig = _windows.row_sig({**d, "tags": tags})
    wins = [{k: w[k] for k in ("days", "days_basis", "start_time", "end_time", "hours_basis")} for w in con.execute(
        "SELECT days, days_basis, start_time, end_time, hours_basis, sig FROM time_window WHERE deal_id=? ORDER BY ord",
        (did,)) if w["sig"] == sig]
    dishes = sorted({r[0] for r in con.execute("SELECT dish_id FROM deal_dish WHERE deal_id=? AND dish_id IS NOT NULL",
                                               (did,))})
    conf = confidence_of(ev)
    gates = sorted(tags.get("gate", []))
    o = {"offer_id": did, "brand_key": d["brand_key"], "title": d["title"], "terms": d.get("summary"),
         "price": d.get("price"), "items": d.get("items"), "dishes": _j(dishes),
         "windows": _j(wins or [{"days": d.get("days"), "start_time": d.get("start_time"), "end_time": d.get("end_time")}]),
         "dayparts": _j(sorted(tags.get("daypart", []))), "valid_from": d.get("valid_from"), "valid_to": d.get("valid_to"),
         "gates": _j(gates), "audience": _j(sorted(tags.get("audience", []))),
         "channel": d.get("channel"), "participating": int("participating_locations" in tags.get("caveat", []) or
                                                          bool(PARTICIPATING_GATES & set(gates))),
         "regions": d.get("regions"),
         "sources": _j([{k: e.get(k) for k in ("url", "kind", "quote", "source_date", "checked_at", "page_confirmed")}
                        for e in ev]),
         "checked_at": d.get("last_checked"), "confidence": conf, "status": status_for(conf, gates, d["status"]),
         "first_seen": d.get("first_seen"), "updated_at": store.now_iso(), "from_deal": did,
         "deal_type": d.get("deal_type"), "code": d.get("code") or None, "regular_price": d.get("regular_price"),
         "categories": _j(sorted(tags.get("category", []))), "savings_abs": d.get("savings_abs"),
         "savings_pct": d.get("savings_pct"),
         # every other tag the ranker reads (basis, item, cuisine, deal_type, channel, caveat, diet, origin ...)
         "tags": _j({k: sorted(v) for k, v in tags.items() if k not in _TYPED_DIMS})}
    o["offer_kind"] = offer_kind_of({**o, "deal_type": d.get("deal_type")})
    return o


_TYPED_DIMS = {"gate", "daypart", "audience", "category", "country"}     # typed columns of chain_offer
_COLS = ("offer_id", "brand_key", "title", "terms", "price", "items", "dishes", "windows", "dayparts", "offer_kind",
         "deal_type", "code", "regular_price", "categories", "tags", "savings_abs", "savings_pct", "serves", "min_qty",
         "valid_from", "valid_to", "gates", "audience", "channel", "participating", "regions", "sources", "checked_at",
         "confidence", "status", "first_seen", "updated_at", "from_deal")


def _put(con, o: dict) -> None:
    """Write one offer; `serves` / `min_qty` (serves_of) and the meals its title names (dayparts_of) are set here by
    rule from its own words on every write."""
    o = {**o, **serves_of(o)}
    if hh_days_unstated(o):
        # (review of PR #52) a happy hour whose page names no day is not "every day"
        o["windows"] = _j([{**w, "days_basis": "unstated"} for w in _jl(o.get("windows")) if isinstance(w, dict)])
    dp = dayparts_of(o)
    if dp:
        o["dayparts"] = _j(dp)
    from . import chain_repair
    if o.get("regions"):
        ex = chain_repair.excluded_regions(_jl(o.get("regions")), f"{o.get('title') or ''}. {o.get('terms') or ''}") \
            if chain_repair.terms_on() else []
        o["regions"] = regions_of(o)
        if ex:
            # (2026-12-06, chain precision) a state the offer's own words name only to exclude it is not where it
            # runs (85°C's "participating locations (not Illinois)" stored regions ["IL"]): out of regions, into
            # not_region in the same step, so the offer never widens to every state (review of #149: done here, not
            # in regions_of, because revalidate calls regions_of before _put)
            left = [x for x in (_jl(o.get("regions")) or []) if x not in ex]
            o["regions"] = _j(left) if left else None
            tags = o.get("tags")
            tags = (json.loads(tags) if isinstance(tags, str) else dict(tags or {})) or {}
            tags["not_region"] = sorted(set(tags.get("not_region") or []) | set(ex))
            o["tags"] = _j(tags)
    if chain_repair.terms_on():
        # (2026-12-06, chain precision) the limits the offer's own words state are stored terms: participation
        # varies, dine-in only, with a purchase (the blind read: Domino's "participation may vary" served without it).
        # (review of #149) never a limit a reviewer lifted; a change to the stored row is logged
        o2, kinds = chain_repair.narrow(o, skip=chain_repair.reviewer_lifted(con, o.get("offer_id")))
        if kinds:
            # (review) logged: what the RULES changed (the row as given -> as narrowed), and only when the stored row
            # does not already carry it (no log on every write of an offer narrowed before)
            def f(r):
                g = r.get("gates")
                g = _jl(g) if isinstance(g, str) else (g or [])
                return {"participating": int(bool(r.get("participating"))), "channel": r.get("channel"), "gates": sorted(g)}
            cur = con.execute("SELECT participating, channel, gates FROM chain_offer WHERE offer_id=?",
                              (o.get("offer_id"),)).fetchone()
            old, new = f(o), f(o2)
            stored = f({"participating": cur[0], "channel": cur[1], "gates": cur[2]}) if cur else None
            if stored is not None and old != new and stored != new:
                log_change(con, o.get("offer_id"), o.get("brand_key"), "update", old, new, "rules", None,
                           "chain terms from the offer's own words (" + ", ".join(kinds) + "; rule: only narrows)",
                           "auto_applied", "rules")
        o = o2
    # (2026-12-21, atlas/chain_regions.py) where it runs and where its price is higher, from its own words (only narrows;
    # the limits that module stored on the row before are kept)
    from . import chain_regions
    o = chain_regions.at_write(con, o)
    if o.get("status") in SERVABLE and unsafe_text(o):
        o = {**o, "status": "excluded"}
    con.execute(f"INSERT OR REPLACE INTO chain_offer ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                [o.get(c) for c in _COLS])
    brand_row(con, o.get("brand_key"))


def brand_row(con, brand_key: str | None, dry_run: bool = False) -> dict | None:
    """(2026-12-06) Every chain an offer is stored under is a Brand: the `brands` row for this chain key when there
    is none, or None when there is one (an existing row is never changed). The seed list's key for a chain is not
    always the map's ('the habit burger grill' / 'habit burger grill', 'peets coffee' / 'peet coffee'): serving
    bridges the two (is_branch), but `brands` rows are made from the map's keys, so 93 offers of 36 chains reached no
    Brand object (docs/ONTOLOGY.md). name / domains from the registry or the seed; n_venues counts the venues under
    the map's keys for the chain's names. `deals_url` stays NULL (review of #141): verify.brand_info puts a row's
    deals_url first in `urls`, and read_brand reads a seed chain's probed pages (seed_pages) only when `urls` is
    empty, so a row carrying one cut the brand job to that single page for 32 of the 36 chains (Peet's: its offers
    page alone, no home and no rewards page)."""
    from .. import store as _keys
    if not brand_key or con.execute("SELECT 1 FROM brands WHERE brand_key=?", (brand_key,)).fetchone():
        return None
    info = verify.brand_info(brand_key)
    s = seed_chains().get(verify.alias_key(brand_key)) or {}
    mapkeys = sorted({k for k in (_keys.brand_key(n) for n in chain_names(brand_key)) if k})
    n = con.execute(f"SELECT COUNT(*) FROM venues WHERE brand_key IN ({','.join('?' * len(mapkeys))})",
                    mapkeys).fetchone()[0] if mapkeys else 0
    name = s.get("name") or (info.get("name") if info.get("known") else None) or str(brand_key).title()
    row = {"brand_key": brand_key, "name": name, "domains": _j(info.get("domains") or []) if info.get("domains") else None,
           "deals_url": None, "n_venues": n}
    if not dry_run:
        con.execute("INSERT OR IGNORE INTO brands (brand_key, name, domains, deals_url, n_venues) VALUES (?,?,?,?,?)",
                    tuple(row.values()))
    return row


def brand_rows(con, dry_run: bool = True) -> dict:
    """`jobs chain-brands`: brand_row for every key of chain_offer that has no `brands` row. Caller commits."""
    keys = [r[0] for r in con.execute("SELECT DISTINCT brand_key FROM chain_offer WHERE brand_key NOT IN "
                                      "(SELECT brand_key FROM brands) ORDER BY 1").fetchall()]
    rows = [r for r in (brand_row(con, k, dry_run) for k in keys) if r]
    offers = con.execute(f"SELECT COUNT(*) FROM chain_offer WHERE brand_key IN ({','.join('?' * len(keys))})",
                         keys).fetchone()[0] if keys else 0
    return {"mode": "dry-run" if dry_run else "apply", "brands": len(rows), "offers": offers, "rows": rows}


def log_change(con, offer_id, brand_key, kind, before, after, proposed_by, evidence, rule, verdict, reviewer=None,
               note=None) -> int:
    cur = con.execute(
        "INSERT INTO chain_offer_change (day, at, offer_id, brand_key, kind, before, after, proposed_by, evidence, rule,"
        " verdict, reviewer, note, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (store.now_iso()[:10], store.now_iso(), offer_id, brand_key, kind, _j(before), _j(after), proposed_by,
         _j(evidence), rule, verdict, reviewer, note, store.now_iso() if verdict != "queued" else None))
    return cur.lastrowid


def _pending(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT DISTINCT offer_id FROM chain_offer_change WHERE verdict='queued'")}


def migrate(con, dry_run: bool = False) -> dict:
    """Copy today's `deals` brand rows into chain_offer (rejected rows are not offers and stay behind). Idempotent:
    an offer already in the table is left alone. Returns counts by status and confidence."""
    out = {"brand_rows": 0, "migrated": 0, "skipped_rejected": 0, "already": 0, "by_status": {}, "by_confidence": {},
           "by_kind": {}, "chains": set()}
    rows = [dict(r) for r in con.execute("SELECT * FROM deals WHERE scope='brand'")]
    have = {r[0] for r in con.execute("SELECT offer_id FROM chain_offer")}
    for d in rows:
        out["brand_rows"] += 1
        if d["status"] == "rejected":
            out["skipped_rejected"] += 1
            continue
        if d["deal_id"] in have:
            out["already"] += 1
            continue
        o = offer_from_deal(con, d)
        out["migrated"] += 1
        out["chains"].add(o["brand_key"])
        for f, k in (("by_status", "status"), ("by_confidence", "confidence"), ("by_kind", "offer_kind")):
            out[f][o[k]] = out[f].get(o[k], 0) + 1
        if not dry_run:
            _put(con, o)
            log_change(con, o["offer_id"], o["brand_key"], "add", None, {"status": o["status"], "title": o["title"]},
                       "migration", None, "migration", "auto_applied", "rules")
    if not dry_run:
        con.commit()
    out["chains"] = len(out["chains"])
    return out


# ------------------------------------------------------------------------------------------------ proposals + rules
def _win(o: dict) -> dict:
    w = _jl(o.get("windows"))
    return w[0] if w and isinstance(w[0], dict) else {}


def _days(o: dict) -> list:
    d = _win(o).get("days")
    return _jl(d) if isinstance(d, str) else (d or [])


def _as_deal(o: dict) -> dict:
    """The fields verify's page checks read, from a chain_offer row or a proposal."""
    items = o.get("items")
    items = json.loads(items) if isinstance(items, str) else (items or [])
    w = _win(o)
    return {"title": o.get("title") or "", "summary": o.get("terms") or "", "items": items, "price": o.get("price"),
            "start_time": w.get("start_time"), "end_time": w.get("end_time"), "days": w.get("days")}


def embedded_only(o: dict, quote: str | None, raw: str | None) -> bool:
    """(2026-11-23) The offer is found on the page only in the script data verify.with_embedded appended (after
    EMBEDDED_MARK), not in the page's own visible text. A script-rendered page's data can hold cards the page no longer
    shows: Dunkin's deals page kept "$6 meal deal ... for just $6" in its data while the panel's fact sheet read only
    the holiday menu on the page."""
    if not raw or verify.EMBEDDED_MARK not in raw:
        return False
    visible = raw.split(verify.EMBEDDED_MARK)[0]
    return judge_against_page(o, quote, visible) not in verify.STRONG


def judge_against_page(o: dict, quote: str | None, raw: str | None) -> str | None:
    """verify.facts_on_page for an offer: 'price_item' | 'price_time' | 'quote' | 'time' (strong) | 'window' (weak) |
    None (nothing of it on the page)."""
    if not raw:
        return None
    return verify.facts_on_page(_as_deal(o), quote, raw)


def _price_windows(o: dict, raw: str, span: int) -> list[str]:
    if o.get("price") in (None, 0, 0.0):
        return []
    t = verify.page_text(raw)
    return [t[max(0, m.start() - span): m.end() + span] for m in re.finditer(verify._price_pat(float(o["price"])), t)]


def _near_price(o: dict, raw: str, rx) -> bool:
    return any(rx.search(w) for w in _price_windows(o, raw, 200))


def days_beside_price(o: dict, raw: str) -> set[str]:
    """Weekdays the page states within ~100 characters of one of the offer's prices. A row with no days whose price
    sits next to "Mondays" is not confirmed by that page: the row may be the Monday deal read as every day."""
    return {x.group(1)[:3].lower() for w in _price_windows(o, raw, 100) for x in _WEEKDAY.finditer(w)}


def gate_change_settled(gate: str, added: bool, own_words: str) -> bool:
    """A gate change is settled by the offer's OWN quoted words, never by the model's wording. Only ADDING a gate can
    be settled by rule (its words in the quote: "in the app", "rewards members"); removing one always goes to review,
    because a quote that omits the condition (a reader that quoted only the price) is not evidence it is gone."""
    from . import discover
    # a gate with no words to check ('with_purchase', 'conditional' ...) is never settled by rule: gate_stated keeps
    # such gates as they are, which here would let the model's wording add it back each run
    return bool(added and gate in discover._GATE_SAID and discover.gate_stated(gate, own_words or ""))


# (2026-11-20, blind s8 test) words that put an app or free-rewards condition on an offer. Strict, because a gate is
# ADDED by rule only when the offer's own words say them (stated_gates); removing a gate stays a reviewer's call.
# Smashburger's "free regular sized side" sits under "our holiday rewardsfest is here! ... smashrewards members get
# more" and was served with no condition. The app needs app-only words: "online, in-app and in-store" or "kiosk ... or
# via the mobile app" is a list of ways to order, not a condition (Shake Shack, Penn Station, re-validation 2026-11-20)
_GATE_ADD = {
    "loyalty": re.compile(r"\b[\w-]*rewards?\s+members?\b|\bloyalty\s+(?:members?|program)\b|\bmembers?\s+(?:only|exclusive)\b|"
                          r"\brewards?\s*fest\b|\b(?:in|from|with)\s+your\s+[\w-]*\s*rewards?\b|\brewards?[- ](?:only|exclusive)\b|"
                          # (2026-12-11, chain-apply blind check) DQ's $8 Meal Deal fine print: "Must create a DQ
                          # Rewards account to receive deal"; "a rewards account is required"
                          r"\b(?:create|have|need|join|sign\s+up\s+for|log\s+in(?:to)?\s+(?:to\s+)?)\s+(?:a|an|your)\s+"
                          r"(?:[\w'’&-]+\s+){0,2}rewards?\s+account\b|\brewards?\s+account\s+(?:is\s+)?required\b",
                          re.I),
    "app": re.compile(r"\bapp[- ](?:only|exclusive)\b|\bin[- ]app only\b|\bonly\s+(?:in|on|through|via)\s+(?:the|our)\s+"
                      r"(?:[\w'’-]+\s+)?app\b|\bexclusive(?:ly)?\s+(?:in|on|to|for)\s+(?:the\s+)?(?:[\w'’-]+\s+)?app\b|"
                      r"\b(?:redeem|claim|activate|unlock)(?:ed|able)?\s+(?:it\s+|only\s+)?(?:in|on|through|via)\s+(?:the\s+|our\s+)?"
                      r"(?:[\w'’-]+\s+)?app\b|\bin[- ]app\s+(?:promo\s+)?(?:code|offer|reward)s?\b|\bfor\s+app\s+(?:users|orders)\b",
                      re.I)}
_PRICED = re.compile(r"[$£€]\s?\d")


@lru_cache(maxsize=1)
def _hand_read() -> dict:
    from . import ontology
    return {re.sub(r"[^a-z0-9]", "", k): v for k, v in (ontology._DATA.get("chain_offer_terms") or {}).items()
            if not k.startswith("_")}


def release_terms(brand: str | None, title: str | None) -> dict | None:
    """The hand-read terms entry (ontology.json chain_offer_terms) for this chain offer (brand key or name, and its
    title: the entry's pattern and its $ price), else None. Read by the brand job (discover), the table's rules and
    serving (search.area_note)."""
    t = str(title or "")
    for e in _hand_read().get(re.sub(r"[^a-z0-9]", "", str(brand or "").lower()), []):
        if re.search(e["pattern"], t, re.I) and (e.get("price") is None or
                                                 e["price"] in {float(x) for x in re.findall(r"\$\s?(\d+(?:\.\d{1,2})?)", t)}):
            return e
    return None


def offer_block(o: dict, raw: str | None) -> tuple[str, str]:
    """(the offer's own block on its page, its card around it): the block (normalised line) holding its quote (else its
    price beside a title word); the card is the heading block before it and up to two blocks after it, each without
    another price. ('', '') when not found."""
    if not raw:
        return "", ""
    from . import watch
    blocks = watch.normalise(raw)
    quotes = [_norm(s.get("quote")) for s in _jl(o.get("sources")) if isinstance(s, dict) and len(_norm(s.get("quote"))) >= 8]
    words = {w for w in re.findall(r"[a-z]{4,}", _norm(o.get("title"))) if w not in _TITLE_STOP}
    pat = verify._price_pat(float(o["price"])) if o.get("price") not in (None, 0, 0.0) else None
    at = next((i for i, b in enumerate(blocks) if any(q in _norm(b) for q in quotes)), None)
    if at is None and pat:
        at = next((i for i, b in enumerate(blocks) if re.search(pat, b) and words & set(_norm(b).split())), None)
    if at is None:
        return "", ""
    card = [blocks[at - 1]] if at > 0 and not _PRICED.search(blocks[at - 1]) else []
    for b in blocks[at + 1:at + 3]:
        if _PRICED.search(b):
            break
        card.append(b)
    return blocks[at], " | ".join(card)


def stated_gates(o: dict, raw: str | None = None) -> dict[str, str]:
    """{gate: the words that state it} for the app / free-rewards gates an offer lacks and its own words state: its
    quotes or its own block on the page; the card around that block (a heading, the lines under it) counts only when the
    offer's title or terms name the condition too (Smashburger's "holiday rewardsfest offer"; a neighbouring paragraph
    about another promotion is not this offer's condition). Never the app for an offer whose terms the chain's release
    states as walk-in (ontology.json chain_offer_terms: McDonald's $8 Quarter Pounder meal)."""
    e = release_terms(o.get("brand_key"), o.get("title"))
    have = set(_jl(o.get("gates")))
    own, card = offer_block(o, raw)
    said = " | ".join([*(str(s.get("quote") or "") for s in _jl(o.get("sources")) if isinstance(s, dict)), own])
    named = f"{o.get('title') or ''}. {o.get('terms') or ''}"
    out = {}
    for g, rx in _GATE_ADD.items():
        if g in have or (g == "app" and e and e.get("walk_in")):
            continue
        text = said + (" | " + card if card and rx.search(named) else "")
        m = rx.search(text)
        if m:
            out[g] = text[max(0, m.start() - 80): m.end() + 80].strip(" |")
    return out


_JSON_COLS = ("items", "dishes", "windows", "dayparts", "gates", "audience", "sources", "categories")
_DAYN = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def owner_locked(con) -> dict[str, str]:
    """{offer_id: status} the owner set (`jobs chain-override`): no reader, rule or reviewer changes these offers."""
    return {r[0]: json.loads(r[1] or "{}").get("status") for r in con.execute(
        "SELECT offer_id, after FROM chain_offer_change WHERE kind='override' AND reviewer='owner' ORDER BY change_id")}


def page_sha(raw: str | None) -> str | None:
    """The page as `jobs watch` hashes it (normalised main-text blocks): the same page with new junk is the same."""
    from . import watch
    return watch.page_hash(watch.normalise(raw)) if raw else None


def proposal_from_deal(con, d: dict) -> dict:
    """A reader's stored `deals` brand row (ingest's checks already applied) as a proposal in the table's shape."""
    o = offer_from_deal(con, d)
    p = {c: (_jl(o.get(c)) if c in _JSON_COLS else o.get(c)) for c in _COLS}
    srcs = p["sources"]
    p["proposed_by"] = "archive" if any(verify.archived(s.get("url")) for s in srcs) else \
        "press" if any(s.get("kind") == "press" for s in srcs) else "page_reader"
    return p


def _row(p: dict, brand_key: str) -> dict:
    o = {c: p.get(c) for c in _COLS}
    o.update({c: _j(p.get(c) if isinstance(p.get(c), list) else _jl(p.get(c))) for c in _JSON_COLS})
    gates = sorted(_jl(o["gates"]))
    o.update(brand_key=brand_key, gates=_j(gates),
             participating=int(bool(p.get("participating")) or bool(PARTICIPATING_GATES & set(gates))))
    return o


def _when(o: dict) -> tuple:
    w = _win(o)
    return sorted(_days(o)), w.get("start_time"), w.get("end_time")


def _decided_before(con, offer_id: str, kind: str, after, sha: str | None) -> str | None:
    """The verdict already given to this very proposal ('queued' while it waits): the same offer, kind and new values,
    on the same page text. A reader that proposes the same thing every day is not asked about again."""
    for v, ev in con.execute("SELECT verdict, evidence FROM chain_offer_change WHERE offer_id=? AND kind=? AND after=? "
                             "AND reviewer IS NOT 'rules' ORDER BY change_id DESC", (offer_id, kind, _j(after))):
        e = json.loads(ev or "null")
        if v == "queued" or (isinstance(e, dict) and sha and e.get("page_sha") == sha):
            return v
    return None


def _reviewed_values(con, offer_id: str, sha: str | None) -> set[str]:
    """Fields of this offer a reviewer (agent or owner) decided on this same page text. The model's next reading of an
    unchanged page does not overturn them by rule (a gate the reviewer saw removed is not added back, and back)."""
    out: set[str] = set()
    for b, ev in con.execute("SELECT before, evidence FROM chain_offer_change WHERE offer_id=? AND kind='update' AND "
                             "reviewer IN ('agent','owner') AND verdict IN ('approved','rejected')", (offer_id,)):
        e = json.loads(ev or "null")
        if sha and isinstance(e, dict) and e.get("page_sha") == sha:
            out |= set(json.loads(b or "{}"))
    return out


def _source_sha(o: dict, url: str | None) -> str | None:
    """The page sha this offer was last settled on for one of its source pages (kept in its `sources` entry)."""
    return next((s.get("page_sha") for s in _jl(o.get("sources")) if isinstance(s, dict) and s.get("url") == url), None)


def _mark_sha(con, o: dict, url: str | None, sha: str | None):
    """Record on the offer's source entry for `url` the page sha it is being settled on now; returns the new
    `sources` JSON (the caller's row is updated with it, so a later write of that row keeps it)."""
    srcs = [dict(s) for s in _jl(o.get("sources")) if isinstance(s, dict)]
    if not sha or not url or not any(s.get("url") == url for s in srcs):
        return o.get("sources")
    for s in srcs:
        if s.get("url") == url:
            s["page_sha"] = sha
    j = _j(srcs)
    con.execute("UPDATE chain_offer SET sources=? WHERE offer_id=?", (j, o["offer_id"]))
    return j


def _settled_text(o: dict, url: str | None) -> bool:
    """The offer was settled on this very text though no page sha was recorded for it: `url` is one of its sources
    and an archived capture (one capture address is one text, forever). A live page read for the first time since
    is news: it may have changed since the offer was settled."""
    return bool(url and verify.archived(url) and any(isinstance(x, dict) and x.get("url") == url
                                                     for x in _jl(o.get("sources"))))


def _settled_on(con, offer_id: str, sha: str | None) -> bool:
    """(review of PR #38) A reviewer (agent or owner) already decided something about this offer on this very page
    text. A settled question is not asked again until the page text changes: on an unchanged page the model's next
    reading (a gate worded differently, the reverse of a change the reviewer approved) is wording, not news. In the
    PR's fifth cycle 15 of 37 queued items were exactly this."""
    if not sha:
        return False
    for (ev,) in con.execute("SELECT evidence FROM chain_offer_change WHERE offer_id=? AND reviewer IN ('agent','owner') "
                             "AND verdict IN ('approved','rejected','excluded')", (offer_id,)):
        e = json.loads(ev or "null")
        if isinstance(e, dict) and e.get("page_sha") == sha:
            return True
    return False


def propose(con, brand_key: str, proposals: list[dict], page_texts: dict[str, str], proposed_by: str) -> dict:
    """Readers' proposals for one chain -> rule-settled or queued changes in `chain_offer_change`. A reader never
    writes `chain_offer` itself. A proposal is an offer dict in the table's shape (title, terms, price, items, windows,
    gates, participating, valid_from/to, sources=[{url, quote}] ...): from the brand job (proposal_from_deal), a
    release, an archived copy or the newsletter trigger; p["proposed_by"] overrides `proposed_by`. Rules:
      add      first sight always goes to review: stored 'uncertain' (served labelled, never leading) and queued, with
               the page check's verdict for the reviewer; a sign-up, new-customer or paid-membership offer is stored
               'excluded' (never served) by rule. An offer that ended comes back the same way; one the reviewer
               rejected comes back only when its page text changed.
      update   price / dates: strong facts for the NEW terms on the cited page; days and hours: strong facts and every
               new weekday named beside the price or in the quote; an added gate: the offer's own quoted words; added
               "participating locations": the page says so; a removed gate or caveat: always review. Anything
               unsettled is queued and the old values stay.
    The same proposal already queued, or already decided by a reviewer on the same page text, is not logged again.
    Offers the owner decided (`owner_locked`) are left alone. Returns counts and the change ids."""
    from . import discover
    res = {"applied": 0, "queued": 0, "same": 0, "confirmed": 0, "owner_locked": 0, "ids": []}
    rows = [dict(r) for r in con.execute("SELECT * FROM chain_offer WHERE brand_key=?", (brand_key,))]
    locked = owner_locked(con)
    for p in proposals:
        p = {**p, "sources": [{**s, "kind": s.get("kind") or verify.classify(s["url"], None, brand_key)}
                              for s in _jl(p.get("sources")) if s.get("url")]}
        src = next((s for s in p["sources"] if s["url"] in page_texts), (p["sources"] or [{}])[0])
        raw = page_texts.get(src.get("url"))
        # (review of PR #52) where the page says the offer does not run ("not valid in ...", "... instead", "only at
        # locations in ..."), read by rule into its tags; it only ever narrows where the offer is served
        ptext = (verify.page_text(raw) if "<" in raw[:5000] else raw) if raw else None
        p, _ = with_page_limits(p, ptext)
        from . import chain_repair
        p_raw = p
        if chain_repair.terms_on():
            # (2026-12-06, chain precision) the limits the page and the offer's own words state, as stored terms
            # (participation varies, dine-in only, with a purchase): compared with a known offer below like any term
            p, _ = chain_repair.narrow(p, ptext)
        # (2026-11-20) an app / free-rewards condition its own quote or card states is a gate on first sight, whatever
        # the reader wrote; on a known offer it only settles an added gate (removing one stays the reviewer's call)
        said_gates = stated_gates({**p, "brand_key": brand_key}, raw)
        facts = judge_against_page(p, src.get("quote"), raw)
        strong = facts in verify.STRONG
        ev = {"url": src.get("url"), "quote": src.get("quote"), "page_sha": page_sha(raw)}
        by = p.get("proposed_by") or proposed_by
        # the same offer: its id, else a twin (worded again), a served one first, else one that ended or was rejected
        twins = [r for r in rows if discover.brand_twins(_as_deal(r), _as_deal(p))]
        match = next((r for r in rows if r["offer_id"] == p.get("offer_id")), None) or \
            next((r for r in twins if r["status"] in SERVABLE + ("excluded",)), None) or next(iter(twins), None)
        if match is None and chain_repair.terms_on():
            # (2026-12-06, chain precision) the same title once folded is the same offer even when the twin rule
            # misses (RA Sushi's happy hour stored three times by one brand job; Hooters' gameday deal twice)
            nt = chain_repair._norm_title(p.get("title"))
            match = next((r for r in rows if r["status"] in SERVABLE + ("excluded",) and
                          chain_repair._norm_title(r.get("title")) == nt), None)
        if match and match["offer_id"] in locked:
            res["owner_locked"] += 1
            continue
        if match and _release_unnamed(con, match["offer_id"]):          # held as unnamed, and a brand job read it again
            match["checked_at"] = store.now_iso()
            con.execute("UPDATE chain_offer SET checked_at=? WHERE offer_id=?", (match["checked_at"], match["offer_id"]))
        if match and chain_repair.terms_on():
            lifted = chain_repair.reviewer_lifted(con, match["offer_id"])
            if lifted:                   # (review of #149) a limit a reviewer lifted is not put back by the page's words
                p, _ = chain_repair.narrow(p_raw, ptext, skip=lifted)
        if match is not None and ptext:
            m2, added = with_page_limits(match, ptext)
            if added["not_region"] or added["limit_note"]:
                m2 = {**m2, "updated_at": store.now_iso()}
                _put(con, m2)
                rows = [r for r in rows if r["offer_id"] != match["offer_id"]] + [m2]
                res["limits"] = res.get("limits", 0) + 1
                log_change(con, match["offer_id"], brand_key, "update", {"limits": None}, {"limits": added}, by, ev,
                           "the page states where the offer is not valid (rule: only narrows where it is served)",
                           "auto_applied", "rules")
                match = m2
        if match is None or match["status"] in ("ended", "rejected"):
            oid = match["offer_id"] if match else (p.get("offer_id") or store.deal_key(
                "brand", brand_key, p.get("deal_type"), None, None, None, p.get("code"), p.get("title")))
            if said_gates:
                p["gates"] = sorted(set(_jl(p.get("gates"))) | set(said_gates))
            # (2026-11-20) an offer tied to one store or its event (a grand opening, "this location only") is no
            # chain offer: never served at every branch (Ono Hawaiian BBQ's Woodland Hills grand-opening BOGO)
            one = discover.one_location({"title": p.get("title"), "summary": p.get("terms")})
            if not one and chain_repair.terms_on() and ptext and src.get("url"):
                # (2026-12-06, chain precision) a page read in one restaurant's view ("your fleming's: san diego,
                # ca") states that restaurant's offer, not the brand's (Fleming's social hour served in Nashville)
                one = bool(chain_repair.one_view_of({"sources": [src]}, {src["url"]: ptext}))
            excluded = bool(EXCLUDED_GATES & set(_jl(p.get("gates")))) or one
            after = {"status": "excluded" if excluded else "uncertain"}
            if not excluded and _decided_before(con, oid, "add", after, ev["page_sha"]):
                res["same"] += 1
                continue
            o = _row({**p, "offer_id": oid, "sources": [{**s, "page_sha": ev["page_sha"]} if s.get("url") == src.get("url")
                                                        and ev["page_sha"] else s for s in p["sources"]]}, brand_key)
            o.update(checked_at=store.now_iso(), confidence="medium" if strong else "low", status=after["status"],
                     first_seen=(match or {}).get("first_seen") or store.now_iso(), updated_at=store.now_iso())
            o["offer_kind"] = offer_kind_of(o)
            _put(con, o)
            rows = [r for r in rows if r["offer_id"] != oid] + [o]
            res["applied" if excluded else "queued"] += 1
            why = "one store's offer (not served)" if one else "excluded gate (not served)" if excluded else \
                f"{'came back after ' + match['status'] if match else 'first sight'}: review"
            res["ids"].append(log_change(con, oid, brand_key, "add", {"status": match["status"]} if match else None,
                                         after, by, ev, f"facts_on_page={facts}; {why}",
                                         "auto_applied" if excluded else "queued", "rules" if excluded else None))
            continue
        prior = _source_sha(match, src.get("url"))
        if ev["page_sha"] and (prior == ev["page_sha"] or (prior is None and _settled_text(match, src.get("url")))):
            # (review of PR #38) the very page text this offer was last settled on (confirmed, changed, queued or
            # reviewed): a reader's new wording of an unchanged page is not news, for the rules either. In a cycle on
            # the PR's code 7 of 9 served changes were rules following the model on unchanged pages (Taco Bell's
            # "$1.39 to $2.99" menu price flipped twice in one cycle; "Thursdays and Sundays" lost Thursday)
            # (2026-11-20, live) an offer settled before page texts were recorded (migrated rows, 16 of 264 served)
            # had no sha, so the first reading of its unchanged page was news: Casey's SAVE7 lost its with_purchase
            # gate from the same archived copy between two cycles. The same capture is the same text: it is recorded
            # now, and nothing is proposed
            if prior is None:
                match["sources"] = _mark_sha(con, match, src.get("url"), ev["page_sha"])
            res["same"] += 1
            if strong:
                con.execute("UPDATE chain_offer SET checked_at=?, confidence='high' WHERE offer_id=? AND status IN "
                            "('active','uncertain')", (store.now_iso(), match["offer_id"]))
            continue
        match["sources"] = _mark_sha(con, match, src.get("url"), ev["page_sha"])
        changes = {f: (match.get(f), p.get(f)) for f in ("price", "valid_from", "valid_to")
                   if p.get(f) is not None and p.get(f) != match.get(f)}
        old_g, new_g = set(_jl(match.get("gates"))), set(_jl(p.get("gates")))
        if p.get("gates") is not None and old_g != new_g:
            changes["gates"] = (sorted(old_g), sorted(new_g))
        if p.get("windows") and _when(p) != _when(match):
            changes["windows"] = (_jl(match.get("windows")), _jl(p.get("windows")))
        if p.get("participating") is not None and bool(p["participating"]) != bool(match.get("participating")):
            changes["participating"] = (int(bool(match.get("participating"))), int(bool(p["participating"])))
        if not changes:
            if strong:
                res["confirmed"] += 1
                con.execute("UPDATE chain_offer SET checked_at=?, confidence='high' WHERE offer_id=?",
                            (store.now_iso(), match["offer_id"]))
            continue
        before = {k: v[0] for k, v in changes.items()}
        after = {k: v[1] for k, v in changes.items()}
        settled, why = True, [f"facts_on_page={facts}"]
        if {"price", "valid_from", "valid_to"} & set(changes):
            settled = settled and strong
        if "windows" in changes:
            named = (days_beside_price(p, raw) if raw else set()) | \
                {x.group(1)[:3].lower() for x in _WEEKDAY.finditer(src.get("quote") or "")}
            new_days = set(_when(p)[0]) - set(_when(match)[0])
            # (review of PR #38) dropping weekdays from an offer that had them is a reading, not a stated fact: review
            gone = bool(_when(match)[0]) and bool(set(_when(match)[0]) - set(_when(p)[0]))
            ok = strong and not gone and all(_DAYN[d] in named for d in new_days if 0 <= d < 7)
            settled = settled and ok
            why += [] if ok else ["weekdays dropped (review)" if gone else "days or hours not stated beside the offer"]
        if "gates" in changes:
            words = " ".join([*(s.get("quote") or "" for s in p["sources"]), *said_gates.values()])
            ok = all(gate_change_settled(g, True, words) for g in new_g - old_g) and not (old_g - new_g)
            settled = settled and ok
            why += [] if ok else ["gate removed (review)" if old_g - new_g else "gate words not in the quote"]
        if "participating" in changes:
            ok = bool(after["participating"]) and bool(raw) and \
                not (chain_repair.terms_on() and "vary" in chain_repair.reviewer_lifted(con, match["offer_id"])) and \
                (bool(discover._CAVEATS[1][1].search(verify.page_text(raw))) or
                 (chain_repair.terms_on() and bool(chain_repair.vary_of({**match, "participating": 0, "gates": "[]",
                                                                        "tags": "{}"}, verify.page_text(raw)))))
            settled = settled and ok
            why += [] if ok else ["participating-locations caveat removed or not on the page (review)"]
        if not settled and _decided_before(con, match["offer_id"], "update", after, ev["page_sha"]):
            res["same"] += 1
            continue
        if not settled and _settled_on(con, match["offer_id"], ev["page_sha"]):
            res["same"] += 1                # a reviewer decided this offer on this page text: not asked again
            continue
        if match["status"] == "excluded" and EXCLUDED_GATES & new_g and not settled:
            res["same"] += 1                # still a sign-up / first-order / paid offer: never served either way
            continue
        if settled and _reviewed_values(con, match["offer_id"], ev["page_sha"]) & set(changes):
            res["same"] += 1                # a reviewer settled these fields on this very page text: rules keep it
            continue
        if settled:
            applied = {**match, **{k: (_j(v) if isinstance(v, list) else v) for k, v in after.items()},
                       "updated_at": store.now_iso(), "checked_at": store.now_iso()}
            if EXCLUDED_GATES & new_g and applied["status"] in SERVABLE:
                applied["status"] = "excluded"  # (a rule only ever excludes; it never undoes a reviewer's status)
            applied["offer_kind"] = offer_kind_of(applied) or match.get("offer_kind")
            _put(con, applied)
            rows = [r for r in rows if r["offer_id"] != match["offer_id"]] + [applied]
        res["applied" if settled else "queued"] += 1
        res["ids"].append(log_change(con, match["offer_id"], brand_key, "update", before, after, by, ev, "; ".join(why),
                                     "auto_applied" if settled else "queued", "rules" if settled else None))
    con.commit()
    return res


def from_brand_job(con, brand_key: str, deal_ids: list[str], page_texts: dict[str, str]) -> dict | None:
    """Dual-write (phase 1a): what one brand job read (`discover.read_brand`: its own pages, archived copies, press
    releases) becomes proposals to the chain offer table, then the table's page check runs on the pages the job just
    read (no second fetch). The brand job's own `deals` rows are written as before; nothing it does changes a served
    `chain_offer` row except through these rules. A table never migrated (empty) is left alone."""
    store_pages(con, page_texts, brand_key, "brand_job")    # (2026-12-06) every page the job read, before any rule
    if not con.execute("SELECT 1 FROM chain_offer LIMIT 1").fetchone():
        con.commit()
        return None
    qs = ",".join("?" * len(deal_ids))
    rows = [dict(r) for r in con.execute(f"SELECT * FROM deals WHERE deal_id IN ({qs}) AND status='active'",
                                         list(deal_ids))] if deal_ids else []
    out = propose(con, brand_key, [proposal_from_deal(con, d) for d in rows], page_texts, "page_reader")
    out["recheck"] = recheck(con, page_texts, fetch=False, brand_key=brand_key)
    return out


def _fetched(con, urls: list[str]) -> dict[str, str]:
    """{url: page} for the pages that answered 200, read through watch.fetch (verify._get; rest periods skipped),
    a script-rendered page's embedded data read as its text (verify.with_embedded), as the brand job reads it.
    (2026-12-06) Each page's text is stored (store_pages, job 'chain_check')."""
    from . import watch
    urls = [u for u in urls if not str(u).startswith("email:")]   # (2026-12-15) an email source id is never fetched
    got = watch.fetch([watch.brand_item(u) for u in urls], skip=watch.rest_skip(con)) if urls else {}
    out = {u: verify.with_embedded(g["text"]) for u, g in got.items() if g.get("status") == 200 and g.get("text")}
    store_pages(con, out, None, "chain_check")
    return out


# (2026-12-06, chain precision: docs/DECISIONS.md "Chain pages stored") the brand job read chain pages and kept none:
# 69% of served chain offer x branch pairs cited a page no audit, reader or later check could see
CHAIN_PAGE_CHARS = 200_000      # the visible text kept of one page (a longer one is cut at this length)
CHAIN_PAGE_KEEP = 5             # the newest distinct texts kept per url; older ones (and their snapshot) are dropped


def pages_on() -> bool:
    """ATLAS_CHAIN_PAGES (default on): `0` stores no chain page text."""
    return _switch("ATLAS_CHAIN_PAGES")


def store_pages(con, page_texts: dict, brand_key: str | None, job: str) -> int:
    """Store the visible text of each chain page read ({url: raw or text}): a page_snapshot (content-addressed,
    compressed, at most CHAIN_PAGE_CHARS) and a chain_page row naming it, dated now; the CHAIN_PAGE_KEEP newest texts
    of a url are kept. Returns the pages stored. Never raises: a failure to store never stops a brand job. Caller
    commits (the brand job and the chain check commit after their own writes).
    (review) The snapshot is written with NO url: the venue-row readers (page_set.stored_text, still_on_page,
    siblings, tiers, rolling, wrong_site ...) find a page's newest snapshot by page_snapshot.url, and a chain page's
    text must never become a venue page's newest text. Only chain_page names the url; the audits read it there
    (chain_page_text, eval_gate.Store.page_text, chain_repair.stored_page). A text that already has a snapshot
    (a venue page with the very same text) is shared, never relabelled."""
    if not pages_on() or not page_texts:
        return 0
    from . import lineage
    try:
        con.execute("SELECT 1 FROM chain_page LIMIT 0")
    except Exception:  # noqa: BLE001  (a store without the table: nothing is written, no orphan snapshot)
        return 0
    now, n = store.now_iso(), 0
    for url, raw in page_texts.items():
        try:
            if not url or not raw:
                continue
            raw = str(raw)
            text = verify.page_text(raw) if re.search(r"<(?:html|head|body|div|p|span|script)\b", raw[:20000], re.I) else raw
            text = text[:CHAIN_PAGE_CHARS]
            if not text.strip():
                continue
            h = lineage.put_snapshot(con, text, None, now)
            con.execute("INSERT INTO chain_page (url, hash, brand_key, read_at, first_read, job) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(url, hash) DO UPDATE SET read_at=excluded.read_at, job=excluded.job, "
                        "brand_key=COALESCE(excluded.brand_key, chain_page.brand_key)",
                        (url, h, brand_key, now, now, job))
            old = [r[0] for r in con.execute("SELECT hash FROM chain_page WHERE url=? ORDER BY read_at DESC, "
                                              "first_read DESC, rowid DESC LIMIT -1 OFFSET ?", (url, CHAIN_PAGE_KEEP))]
            for oh in old:
                con.execute("DELETE FROM chain_page WHERE url=? AND hash=?", (url, oh))
                _drop_chain_snapshot(con, oh)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def _drop_chain_snapshot(con, h: str) -> None:
    """Delete a snapshot only this store made (no url) that nothing else names: no chain_page row, no deal_field,
    decision_page or deal_change row (review: the lineage prune does not check deal_change); (2026-12-07) nor a
    page_read row (lineage.drop_orphan)."""
    from . import lineage
    lineage.drop_orphan(con, h)


def chain_page_text(con, url: str) -> tuple[str, str] | None:
    """(text, read_at) of the newest stored text of a chain page (chain_page), any spelling of its url; None."""
    from .still_on_page import _alts
    from . import lineage
    us = _alts(url)
    try:
        r = con.execute(f"SELECT hash, read_at FROM chain_page WHERE url IN ({','.join('?' * len(us))}) "
                        f"ORDER BY read_at DESC, rowid DESC LIMIT 1", us).fetchone()
    except Exception:  # noqa: BLE001
        return None
    t = lineage.snapshot_text(con, r[0]) if r else None
    return (t, r[1]) if t else None


def recheck(con, page_texts: dict[str, str] | None = None, fetch: bool = True, today: str | None = None,
            brand_key: str | None = None) -> dict:
    """The daily no-LLM check: each servable offer against the own pages it cites (fetched through watch.fetch,
    skipping pages and hosts in their rest period, or given). Terms on the page -> confirmed now (high). A page that
    loads and no longer states it -> an 'end': applied when every own page it cites loaded, each showed at least one
    other offer of the chain this pass, and none states it; else queued. Unread: pages that fail, rest, refuse, or
    are script shells (too little main text to say anything). An offer past its stated end date ends by rule. An
    offer with a queued change (a first-sight add, a gate removal) is never promoted here: only its check date moves.
    An offer whose price the page puts beside weekdays the offer lacks is 'days_conflict': not confirmed, queued.
    brand_key: that chain's offers only (a brand job's own pages). Offers the owner decided keep their status."""
    from .. import livefetch as lf
    from . import watch
    today = today or store.now_iso()[:10]
    # (2026-11-27, after #78) first, the offers the `deals` table has ended or only third parties state
    agreed = agree_with_deals(con) if brand_key is None else {"ended": 0}
    locked = owner_locked(con)
    offers = [dict(r) for r in con.execute("SELECT * FROM chain_offer WHERE status IN ('active','uncertain') AND "
                                           "(? IS NULL OR brand_key=?)", (brand_key, brand_key))
              if r["offer_id"] not in locked]
    pending = _pending(con)
    res = {"offers": len(offers), "pages": 0, "pages_read": 0, "confirmed": 0, "ended": 0, "past_end": 0,
           "queued_end": 0, "weak": 0, "unread": 0, "no_own_page": 0, "days_conflict": 0, "held_for_review": 0,
           "thin": 0, "disagreed_ended": agreed["ended"]}
    live = []
    for o in offers:
        if o.get("valid_to") and o["valid_to"] < today:
            res["past_end"] += 1
            con.execute("UPDATE chain_offer SET status='ended', updated_at=? WHERE offer_id=?", (store.now_iso(), o["offer_id"]))
            log_change(con, o["offer_id"], o["brand_key"], "end", {"status": o["status"]}, {"status": "ended"},
                       "page_reader", None, f"past its stated end date {o['valid_to']}", "auto_applied", "rules")
        else:
            live.append(o)
    want: dict[str, list] = {}
    for o in live:
        for s in _jl(o["sources"]):
            if s.get("kind") == "brand_site" and not verify.archived(s.get("url")):
                want.setdefault(s["url"], []).append(o["offer_id"])
    res["pages"] = len(want)
    texts = dict(page_texts or {})
    if fetch:
        texts.update(_fetched(con, [u for u in want if u not in texts]))
    for u in list(texts):              # a script shell or a consent wall says nothing about any offer
        if sum(len(b) for b in watch.normalise(texts[u])) < watch.MIN_CHARS:
            texts.pop(u)
            res["thin"] += 1
    res["pages_read"] = sum(1 for u in want if u in texts)
    # (review of PR #52) where each offer's own page says it does not run, read by rule on every check (an offer the
    # brand job did not propose again, Ruby Tuesday's Monday wine under "florida locations ... instead", gets it too)
    for i, o in enumerate(live):
        for s in _jl(o["sources"]):
            raw = texts.get(s.get("url")) if s.get("kind") == "brand_site" else None
            if not raw:
                continue
            o2, added = with_page_limits(o, verify.page_text(raw) if "<" in raw[:5000] else raw)
            if added["not_region"] or added["limit_note"]:
                o2 = {**o2, "updated_at": store.now_iso()}
                _put(con, o2)
                live[i] = o = o2
                res["limits"] = res.get("limits", 0) + 1
                log_change(con, o["offer_id"], o["brand_key"], "update", {"limits": None}, {"limits": added},
                           "page_reader", {"url": s.get("url")},
                           "the page states where the offer is not valid (rule: only narrows where it is served)",
                           "auto_applied", "rules")
    verdicts: dict[str, dict] = {}
    confirmed_on: dict[str, set] = {}
    emb_review: dict[str, list] = {}
    for o in live:
        own = [s for s in _jl(o["sources"]) if s.get("kind") == "brand_site" and not verify.archived(s.get("url"))]
        if not own:
            res["no_own_page"] += 1
            continue
        read = [s for s in own if s["url"] in texts]
        v = {}
        for s in read:
            f = judge_against_page(o, s.get("quote"), texts[s["url"]])
            if f in verify.STRONG and not _days(o) and days_beside_price(o, texts[s["url"]]):
                f = "days_conflict"
            if f in verify.STRONG and embedded_only(o, s.get("quote"), texts[s["url"]]):
                # (review of #56) still confirmed as before, and the reviewer gets the end to decide once per page
                # version; the offer is not held uncertain by rule
                emb_review.setdefault(o["offer_id"], []).append(s["url"])
            v[s["url"]] = f
            if f in verify.STRONG:
                confirmed_on.setdefault(s["url"], set()).add(o["offer_id"])
        verdicts[o["offer_id"]] = {"own": own, "read": read, "v": v}
    shown = set(confirmed_on)
    for o in live:
        x = verdicts.get(o["offer_id"])
        if x is None:
            continue
        own, read, v = x["own"], x["read"], x["v"]
        if any(v.values()):                       # its page says something of it: the count starts again
            con.execute("DELETE FROM chain_offer_change WHERE offer_id=? AND kind='unnamed'", (o["offer_id"],))
            _release_unnamed(con, o["offer_id"])
        elif read and len(read) == len(own) and \
                not any(lf.challenge_of(200, {}, texts[s["url"]]) for s in read):
            _note_unnamed(con, o, [s["url"] for s in read], res)
        if not read:
            res["unread"] += 1
            _do_not_ask_hold(con, o, own, pending, res)
            continue
        vals = list(v.values())
        if any(f in verify.STRONG for f in vals):
            res["confirmed"] += 1
            # the page's own "limited time" beside the offer's price types it (never downgrades a kind)
            kind = o.get("offer_kind") if o.get("offer_kind") in ("lto", "happy_hour") else \
                ("lto" if any(_near_price(o, texts[u], _LTO) for u, f in v.items() if f in verify.STRONG)
                 else o.get("offer_kind"))
            if o["offer_id"] in pending:
                res["held_for_review"] += 1
                con.execute("UPDATE chain_offer SET checked_at=? WHERE offer_id=?", (store.now_iso(), o["offer_id"]))
            else:
                con.execute("UPDATE chain_offer SET checked_at=?, confidence='high', status='active', offer_kind=? "
                            "WHERE offer_id=?", (store.now_iso(), kind, o["offer_id"]))
        elif "days_conflict" in vals:
            res["days_conflict"] += 1
            us = [u for u, f in v.items() if f == "days_conflict"]
            ev = {"url": us[0], "urls": us, "page_sha": page_sha(texts[us[0]])}
            if o["offer_id"] not in pending and not _decided_before(con, o["offer_id"], "update",
                                                                    {"days": "as the page states"}, ev["page_sha"]):
                log_change(con, o["offer_id"], o["brand_key"], "update", {"days": None}, {"days": "as the page states"},
                           "page_reader", ev, "days_conflict: the page puts the price beside weekdays the offer lacks",
                           "queued")
        elif "window" in vals:
            res["weak"] += 1
        elif len(read) == len(own) and all(s["url"] in shown for s in read):
            res["ended"] += 1
            con.execute("UPDATE chain_offer SET status='ended', updated_at=? WHERE offer_id=?", (store.now_iso(), o["offer_id"]))
            log_change(con, o["offer_id"], o["brand_key"], "end", {"status": o["status"]}, {"status": "ended"},
                       "page_reader", [s["url"] for s in read], "not_on_page (all own pages read, each showing other "
                       "offers of the chain)", "auto_applied", "rules")
        elif not all(s["url"] in shown for s in read):
            res["unread"] += 1          # the page loaded but showed none of the chain's offers: proves nothing
        else:
            res["queued_end"] += 1
            ev = {"url": read[0]["url"], "urls": [s["url"] for s in read], "page_sha": page_sha(texts[read[0]["url"]])}
            if o["offer_id"] not in pending and not _decided_before(con, o["offer_id"], "end", {"status": "ended"},
                                                                    ev["page_sha"]):
                log_change(con, o["offer_id"], o["brand_key"], "end", {"status": o["status"]}, {"status": "ended"},
                           "page_reader", ev, "not_on_page on some own pages, others unread", "queued")
    # (review of #56) an offer confirmed only from a page's embedded script data stays as it
    # was, and an end is queued for the reviewer (once per page version), so Dunkin's card gets a decision without
    # every script-rendered chain page (Subway, BJ's, Perkins on the 2026-11-23 copy) being held uncertain by rule
    for oid, us in emb_review.items():
        x = verdicts.get(oid) or {}
        if any(f in verify.STRONG for u, f in (x.get("v") or {}).items() if u not in us):
            continue                                    # another own page shows it in its visible text
        o = next(o for o in live if o["offer_id"] == oid)
        res["embedded_only"] = res.get("embedded_only", 0) + 1
        ev = {"url": us[0], "urls": us, "page_sha": page_sha(texts[us[0]])}
        if oid not in pending and not _decided_before(con, oid, "end", {"status": "ended"}, ev["page_sha"]):
            log_change(con, oid, o["brand_key"], "end", {"status": o["status"]}, {"status": "ended"}, "page_reader", ev,
                       "embedded_only: not in the page's visible text (still served)", "queued")
    con.commit()
    return res


# (2026-12-23) An offer alone on its page was "unread" for ever once the page dropped it. UNNAMED_CHECKS reads over
# UNNAMED_SPAN_D days (every weekday passed once) that name none of it hold it from serving; nothing is ended. A page
# that names it again, or a brand job that reads it again, serves it; chain-override wins.
UNNAMED_CHECKS, UNNAMED_SPAN_D = 3, 7


def _note_unnamed(con, o: dict, urls: list[str], res: dict) -> None:
    from . import chain_repair, holds
    oid, today = o["offer_id"], store.now_iso()[:10]
    if holds.row_key(con, chain_repair.HOLD_PREFIX + oid):
        return
    days = {r[0] for r in con.execute("SELECT day FROM chain_offer_change WHERE offer_id=? AND kind='unnamed' AND at>?",
                                      (oid, str(o.get("checked_at") or "")))}
    if today not in days:
        log_change(con, oid, o["brand_key"], "unnamed", None, {"urls": urls}, "page_reader", None,
                   "its own pages were read and none names it", "noted", "rules")
        days.add(today)
    span = (datetime.fromisoformat(max(days)) - datetime.fromisoformat(min(days))).days
    if len(days) >= UNNAMED_CHECKS and span >= UNNAMED_SPAN_D:
        holds.put(con, chain_repair.HOLD_PREFIX, oid, json.dumps({"kind": "unnamed", "at": store.now_iso()}))
        res["unnamed_held"] = res.get("unnamed_held", 0) + 1


def _release_unnamed(con, offer_id: str) -> bool:
    from . import chain_repair, holds
    r = holds.row_key(con, chain_repair.HOLD_PREFIX + offer_id)
    return bool(r) and json.loads(r[0]).get("kind") == "unnamed" and \
        holds.drop(con, chain_repair.HOLD_PREFIX, offer_id)


def _do_not_ask_hold(con, o: dict, own: list[dict], pending: set, res: dict) -> None:
    """(review of #57) A chain offer whose every own page sits on a host marked "do not ask" (livefetch.do_not_ask:
    refused three times, cleared only by `jobs hosts --clear`) can never be re-read. Once its last confirmation is
    tiers.STALE_DAYS old it is held 'uncertain' (served labelled, never the lead), not left 'active' for ever, and an
    end is queued for the reviewer, once: the chain's answer does not go blank by rule, and it does not go on
    claiming a check nobody can make. Venue deals of such a host stop being served at the same age (tiers.load)."""
    from .. import livefetch as lf
    from .tiers import STALE_DAYS
    if not own or not all(lf.do_not_ask(s["url"]) for s in own):
        return
    try:
        at = datetime.fromisoformat(str(o.get("checked_at") or o.get("first_seen")).replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - (at if at.tzinfo else at.replace(tzinfo=timezone.utc))).total_seconds() / 86400
    except (TypeError, ValueError):
        age = STALE_DAYS + 1                     # never checked: as old as can be
    if age < STALE_DAYS:
        return
    res["do_not_ask_held"] = res.get("do_not_ask_held", 0) + 1
    hosts = sorted({lf.do_not_ask(s["url"])["key"] for s in own})
    ev = {"url": own[0]["url"], "urls": [s["url"] for s in own], "hosts": hosts, "checked_at": o.get("checked_at")}
    if o.get("status") == "active":
        con.execute("UPDATE chain_offer SET status='uncertain', confidence='medium', updated_at=? WHERE offer_id=?",
                    (store.now_iso(), o["offer_id"]))
        log_change(con, o["offer_id"], o["brand_key"], "update", {"status": "active"}, {"status": "uncertain"},
                   "page_reader", ev, f"host_do_not_ask: every own page's host ({', '.join(hosts)}) refused us three "
                   f"times; last confirmed {str(o.get('checked_at') or '?')[:10]}", "auto_applied", "rules")
    if o["offer_id"] not in pending and not _decided_before(con, o["offer_id"], "end", {"status": "ended"}, None):
        log_change(con, o["offer_id"], o["brand_key"], "end", {"status": "uncertain"}, {"status": "ended"},
                   "page_reader", ev, "host_do_not_ask: its own pages can no longer be read; end it, or clear the host "
                   "(jobs hosts --clear)", "queued")


def revalidate(con, page_texts: dict[str, str] | None = None, fetch: bool = True) -> dict:
    """`jobs chain-revalidate` (and the first step of `jobs chain-review`; 2026-11-20): every servable offer through
    the proposal-time rules again, on the own pages it cites (watch.fetch: verify._get, rest periods skipped; archived
    copies are not fetched, their quotes count): who it feeds (serves_of), the chain's hand-read release terms
    (ontology.json chain_offer_terms: title, every source the entry rests on; an app gate on a walk-in offer is queued
    for review, not removed), and the app /
    free-rewards gates its own quote or card states (stated_gates). Rules only add a gate, never remove one. Each change
    is logged (reviewer 'rules', with the words it rests on); owner-decided offers are left alone; a second run changes
    nothing. Returns counts, the changes and the page texts read (recheck reuses them)."""
    from . import discover
    locked = owner_locked(con)
    offers = [dict(r) for r in con.execute("SELECT * FROM chain_offer WHERE status IN ('active','uncertain')")
              if r["offer_id"] not in locked]
    own = lambda o: [s["url"] for s in _jl(o.get("sources")) if isinstance(s, dict) and s.get("url")  # noqa: E731
                     and s.get("kind") == "brand_site" and not verify.archived(s["url"])]
    texts = dict(page_texts or {})
    if fetch:
        texts.update(_fetched(con, sorted({u for o in offers for u in own(o)} - set(texts))))
    res = {"offers": len(offers), "pages_read": sum(1 for u in {u for o in offers for u in own(o)} if u in texts),
           "changed": 0, "queued": 0, "changes": [], "texts": texts}
    for o in offers:
        new, before, after, why, quote = dict(o), {}, {}, [], None
        e = release_terms(o["brand_key"], o["title"])
        if e:
            if e.get("title") and e["title"] != o["title"]:
                new["title"] = e["title"]
            # (2026-11-23 panel baseline) the release's own prices for each option and its terms: McDonald's "meal
            # deals starting at $5" are a $5 McChicken meal and a $6 McDouble meal, not two $5 meals
            if e.get("items"):
                new["items"] = _j(e["items"])
            if e.get("terms"):
                new["terms"] = e["terms"]
            if e.get("gates"):
                new["gates"] = _j(sorted(set(_jl(new.get("gates"))) | set(e["gates"])))
            drop = set(_jl(o.get("gates"))) & {"app", "delivery_only"} if e.get("walk_in") else set()
            if drop:
                # (review of #40) removing a gate stays a reviewer's call (PR #38), even when the hand-read release
                # says walk-in: queued once (never again after any verdict), not applied; a reviewer who approved the
                # app gate is not undone by a rule
                gone = {"gates": sorted(set(_jl(o.get("gates"))) - drop)}
                if not con.execute("SELECT 1 FROM chain_offer_change WHERE offer_id=? AND kind='update' AND "
                                   "proposed_by='rules' AND after=?", (o["offer_id"], _j(gone))).fetchone():
                    log_change(con, o["offer_id"], o["brand_key"], "update", {"gates": sorted(_jl(o.get("gates")))},
                               gone, "rules", {"url": e.get("source"), "quote": None},
                               f"hand-read terms say walk-in ({e.get('source')}): gate removed (review)", "queued")
                    res["queued"] += 1
            srcs = [dict(s) for s in _jl(o.get("sources")) if isinstance(s, dict)]
            for s in e.get("sources") or []:
                if not any(x.get("url") == s["url"] for x in srcs):
                    srcs.append({**s, "page_confirmed": 0, "checked_at": e.get("read")})
            new["sources"] = _j(srcs)
            why.append(f"hand-read terms ({e.get('source')}, read {e.get('read')})")
        said = {}
        for u in own(new) or [None]:
            said.update({g: q for g, q in stated_gates(new, texts.get(u) if u else None).items() if g not in said})
        if said:
            new["gates"] = _j(sorted(set(_jl(new.get("gates"))) | set(said)))
            why.append("gate stated in the offer's own words: " + "; ".join(f"{g}: \"{q[:140]}\"" for g, q in said.items()))
            quote = "; ".join(said.values())[:300]
        # (2026-12-11, chain-apply / chain-legal) the offer's gates against its own words and the chain's own fine
        # print on its page (discover.brand_gate_fixes): an app gate the words name only as one more way to order
        # ("also orderable online or in the app": Little Caesars' walk-in pizza) or the fine print contradicts
        # ("in-store/drive-thru ordering ... orders of $5+": Arby's $1 fries), a 'with a purchase' no word states
        # (TGI Fridays' 50-cent wings), an order minimum the fine print states. Queued once per change for the
        # reviewer (chain-review): removing a gate stays the reviewer's call, and the page text may since have changed
        g_now = _jl(o.get("gates"))
        if o.get("channel") == "app" and "app" not in g_now and con.execute(
                "SELECT 1 FROM chain_offer_change WHERE offer_id=? AND kind='update' AND verdict='approved' AND "
                "before LIKE '%\"app\"%' AND after LIKE '%\"gates\"%' AND after NOT LIKE '%\"app\"%'", (o["offer_id"],)).fetchone():
            # (2026-12-11, chain-legal) a reviewer removed the app gate before decide() moved the channel with it
            con.execute("UPDATE chain_offer SET channel='any', updated_at=? WHERE offer_id=?", (store.now_iso(), o["offer_id"]))
            log_change(con, o["offer_id"], o["brand_key"], "update", {"channel": "app"}, {"channel": "any"}, "rules",
                       {"url": None, "quote": None}, "the reviewer removed the app gate: the app channel goes with it",
                       "auto_applied", "rules")
            res["changed"] += 1
        if o["status"] in SERVABLE:
            srcs = [x for x in _jl(o.get("sources")) if isinstance(x, dict)]
            own_words = " ".join([str(o.get("title") or ""), str(o.get("terms") or "")] +
                                 [str(x.get("quote") or "") for x in srcs])
            fines = []
            for x in srcs:
                raw_x = texts.get(x.get("url")) if x.get("url") in own(o) else None
                if raw_x and x.get("quote"):
                    fines.append(discover.fine_print(x["quote"], verify.page_text(raw_x) if "<" in raw_x[:5000] else raw_x))
            fine = " | ".join(f for f in fines if f) or None
            fixed = discover.brand_gate_fixes(g_now, own_words, fine=fine, app_page=discover.app_offers_page(own(o)))
            if set(fixed) != set(g_now) and not EXCLUDED_GATES & set(fixed):
                to = {"gates": sorted(set(fixed))}
                if not con.execute("SELECT 1 FROM chain_offer_change WHERE offer_id=? AND kind='update' AND "
                                   "proposed_by='rules' AND after=?", (o["offer_id"], _j(to))).fetchone():
                    gone, added = sorted(set(g_now) - set(fixed)), sorted(set(fixed) - set(g_now))
                    src0 = next((x for x in srcs if x.get("url") in own(o)), srcs[0] if srcs else {})
                    log_change(con, o["offer_id"], o["brand_key"], "update", {"gates": sorted(g_now)}, to, "rules",
                               {"url": src0.get("url"), "quote": src0.get("quote")},
                               "gates against the offer's own words and fine print"
                               + (f": removed {', '.join(gone)}" if gone else "") + (f"; added {', '.join(added)}" if added else "")
                               + (f" | fine print: \"{fine[:300]}\"" if fine else "") + " (review)", "queued")
                    res["queued"] += 1
        sv = serves_of(new)
        dp = dayparts_of(new)
        if dp and dp != _jl(o.get("dayparts")):
            new["dayparts"] = _j(dp)
            why.append("meals its title names")
        if discover.one_location({"title": new.get("title"), "summary": new.get("terms")}):
            new["status"] = "excluded"          # (a rule only ever excludes)
            why.append("one store's offer (a grand opening, one named location)")
        if new.get("regions") and sorted(_jl(regions_of(new))) != sorted(_jl(new.get("regions"))):
            new["regions"] = regions_of(new)
            why.append("a state its words name only as boilerplate or a food's origin is no region")
        st = site_region(new)
        if st and not _jl(new.get("regions")):
            new["regions"] = _j([st])
            why.append(f"its only own pages are a regional site ({st}): served only in that state")
        if not e:
            sm = unsmeared_items(new)
            if sm is not None:
                new["items"] = _j(sm)
                why.append("a 'from $X' price is the lowest option's, not every option's")
        for f, val in (("title", lambda x: x.get("title")), ("gates", lambda x: sorted(_jl(x.get("gates")))),
                       ("items", lambda x: _jl(x.get("items"))), ("terms", lambda x: x.get("terms")),
                       ("sources", lambda x: _jl(x.get("sources"))), ("dayparts", lambda x: _jl(x.get("dayparts"))),
                       ("status", lambda x: x.get("status")), ("regions", lambda x: sorted(_jl(x.get("regions"))))):
            if val(new) != val(o):
                before[f], after[f] = val(o), val(new)
        for f in ("serves", "min_qty"):
            # a first fill of "one person, no minimum" is no news; anything else is
            if sv[f] != o.get(f) and not (o.get(f) is None and sv[f] in ("one", None)):
                before[f], after[f] = o.get(f), sv[f]
                why.append(f"{f} from its own words")
        if before or sv["serves"] != o.get("serves") or sv["min_qty"] != o.get("min_qty"):
            _put(con, {**new, "updated_at": store.now_iso() if before else o.get("updated_at")})
        if not before:
            continue
        res["changed"] += 1
        ev = {"url": next(iter(own(new)), None) or next((s.get("url") for s in _jl(new.get("sources"))
                                                          if isinstance(s, dict)), None), "quote": quote}
        log_change(con, o["offer_id"], o["brand_key"], "update", before, after, "rules", ev, "; ".join(why),
                   "auto_applied", "rules")
        res["changes"].append({"offer_id": o["offer_id"], "brand": o["brand_key"], "title": o["title"],
                               "before": before, "after": after, "why": "; ".join(why), "url": ev["url"]})
    con.commit()
    return res


_FROM_PRICE = re.compile(r"\b(?:from|starting at|starts at|as low as)\s+\$\s?(\d+(?:\.\d\d)?)", re.I)


def unsmeared_items(o: dict) -> list[dict] | None:
    """(2026-11-23 panel baseline: McDonald's "From $5: McDouble or McChicken meal", the McDouble meal is $6) An offer
    the chain prices "from $X" whose item list gives every option that same $X: the reader copied the lowest price onto
    each option, which the page does not state. The items without those prices (the offer's own `price` stays the
    "from" price, as the page says it); None when nothing changes."""
    text = f"{o.get('title') or ''}. {o.get('terms') or ''}"
    m = _FROM_PRICE.search(text)
    items = [dict(i) for i in _jl(o.get("items")) if isinstance(i, dict)]
    if not m or len(items) < 2 or len({str(i.get("name") or "").lower() for i in items}) < 2:
        return None
    # only a choice between options ("McDouble or McChicken meal"); a price "each" or a value menu's list prices
    # every item ("Papa Pairings ... from $6.99 each", Checkers' $1.99 value menu), as do lists of one price
    if not re.search(r"\b[\w'-]+ or (?:a |an )?[\w'-]+", str(o.get("title") or ""), re.I) or \
            re.search(r"\beach\b|\bmenu\b|\ball\b", text, re.I):
        return None
    x = float(m.group(1))
    if not all(isinstance(i.get("price"), (int, float)) and abs(float(i["price"]) - x) < 0.005 for i in items):
        return None
    if any(re.search(r"[$£€]\s?\d", str(i.get("name") or "")) for i in items):
        return None
    return [{**i, "price": None} for i in items]


def _forms(name: str) -> set[str]:
    """Compact spellings a chain's domain may use for its name: "americasbestwings", initials "abw", initials and the
    last word "abwings"."""
    w = [x for x in re.findall(r"[a-z0-9]+", verify._fold(name).replace("'", "")) if x not in ("the", "and", "of")]
    if not w:
        return set()
    return {"".join(w), "".join(x[0] for x in w), "".join(x[0] for x in w[:-1]) + w[-1]}


def site_region(o: dict) -> str | None:
    """(2026-11-23 panel baseline: America's Best Wings' Maryland offer served at its DC branch) The state an offer's
    own pages are a regional site of: every own source's host is the chain's name plus a state code or name
    ("abwingsmd.com": America's Best Wings + MD; the site lists only its Maryland stores). None otherwise."""
    from . import discover
    hosts = {urlparse(s.get("url") or "").netloc.lower().removeprefix("www.") for s in _jl(o.get("sources"))
             if isinstance(s, dict) and s.get("kind") == "brand_site" and s.get("url") and not verify.archived(s["url"])}
    if not hosts:
        return None
    forms = set().union(*(_forms(n) for n in chain_names(o.get("brand_key") or "") if n))
    states = {v: k for k, v in discover._US_STATES.items()}      # code -> name
    found = set()
    for h in hosts:
        label = h.split(".")[-2] if h.count(".") >= 1 else h
        label = re.sub(r"[^a-z0-9]", "", label)
        hit = None
        for code, name in states.items():
            for suf in (code.lower(), re.sub(r"[^a-z]", "", name.lower())):
                if label.endswith(suf) and label[:-len(suf)] in forms and len(label) > len(suf):
                    hit = code
        if not hit:
            return None
        found.add(hit)
    return found.pop() if len(found) == 1 else None


def decide(con, change_id: int, verdict: str, reviewer: str, note: str | None = None, days=None) -> bool:
    """A reviewer's decision on a queued change: 'approved' | 'rejected' | 'excluded' (an offer the owner does not
    serve: sign-up, first order, paid membership). An offer the owner decided is changed only by the owner, and an
    agent never overrides the owner's verdict. Approving an 'end' ends the offer; an 'add' makes it active; an
    'update' applies `after` (with `days`, the weekdays the page states, for a days_conflict). Rejecting an 'add'
    rejects the offer (kept as history; it comes back only when its page changes). Returns whether it was applied."""
    c = dict(con.execute("SELECT * FROM chain_offer_change WHERE change_id=?", (change_id,)).fetchone())
    if (c.get("reviewer") == "owner" or c["offer_id"] in owner_locked(con)) and reviewer != "owner":
        return False
    con.execute("UPDATE chain_offer_change SET verdict=?, reviewer=?, note=?, decided_at=? WHERE change_id=?",
                (verdict, reviewer, note, store.now_iso(), change_id))
    now, oid = store.now_iso(), c["offer_id"]
    after = json.loads(c["after"] or "{}")
    if verdict == "excluded":
        con.execute("UPDATE chain_offer SET status='excluded', updated_at=? WHERE offer_id=?", (now, oid))
    elif verdict == "rejected" and c["kind"] == "add":
        con.execute("UPDATE chain_offer SET status='rejected', updated_at=? WHERE offer_id=? AND status='uncertain'",
                    (now, oid))
    elif verdict == "approved" and c["kind"] == "end":
        con.execute("UPDATE chain_offer SET status='ended', updated_at=? WHERE offer_id=?", (now, oid))
    elif verdict == "approved" and c["kind"] == "reconsider":
        if isinstance(after.get("gates"), list) and not EXCLUDED_GATES & set(after["gates"]):
            con.execute("UPDATE chain_offer SET gates=? WHERE offer_id=? AND status='excluded'", (_j(after["gates"]), oid))
        con.execute("UPDATE chain_offer SET status='active', confidence='medium', updated_at=? WHERE offer_id=? "
                    "AND status='excluded'", (now, oid))
    elif verdict == "approved" and c["kind"] == "add":
        con.execute("UPDATE chain_offer SET status='active', confidence='medium', updated_at=? WHERE offer_id=? "
                    "AND status='uncertain'", (now, oid))
    elif verdict == "approved" and c["kind"] == "update":
        sets = {k: (_j(v) if isinstance(v, list) else v) for k, v in after.items()
                if k in ("price", "valid_from", "valid_to", "gates", "windows", "participating")}
        if days is not None:
            o = dict(con.execute("SELECT windows FROM chain_offer WHERE offer_id=?", (oid,)).fetchone() or {})
            w = _jl(o.get("windows")) or [{}]
            sets["windows"] = _j([{**w[0], "days": sorted(set(days))}, *w[1:]])
        if "gates" in sets and "app" not in (after.get("gates") or []):
            # (2026-12-11, chain-legal) the app condition removed: an offer read as app-channel goes with it (the
            # answer said "needs the app" from the channel after the reviewer removed Arby's app gate)
            o = dict(con.execute("SELECT channel FROM chain_offer WHERE offer_id=?", (oid,)).fetchone() or {})
            if o.get("channel") == "app":
                sets["channel"] = "any"
        if sets:
            con.execute(f"UPDATE chain_offer SET {', '.join(k + '=?' for k in sets)}, updated_at=? WHERE offer_id=?",
                        [*sets.values(), now, oid])
            if EXCLUDED_GATES & set(after.get("gates") or []):
                con.execute("UPDATE chain_offer SET status='excluded' WHERE offer_id=?", (oid,))
    con.commit()
    return True


def reconsider_exclusions(con) -> int:
    """(review of PR #38) Queue once, for the reviewer, every offer the AGENT excluded although it carries no
    sign-up / first-order / paid gate: before the prompt fix the reviewer excluded free-rewards-member offers
    (Qdoba's full-moon queso, Schlotzsky's $2 off, TGI Fridays' member chips) that the owner serves labelled. The
    decisions are sticky on the same page text, so without this they would stay excluded. Returns items queued."""
    locked = owner_locked(con)
    asked = {r[0] for r in con.execute("SELECT DISTINCT offer_id FROM chain_offer_change WHERE kind='reconsider'")}
    n = 0
    from . import discover
    for o in [dict(r) for r in con.execute("SELECT * FROM chain_offer WHERE status='excluded'")]:
        if o["offer_id"] in locked or o["offer_id"] in asked:
            continue
        gates = _jl(o.get("gates"))
        if EXCLUDED_GATES & set(gates):
            # (2026-12-11, chain-apply) excluded by rule for a 'signup' gate its own words do not state: an account
            # the offer needs ("Wendy's account registration required", Arby's Loaded Rewards members) is the app /
            # rewards condition, served labelled. The gate fix rides on the reconsider; the reviewer decides.
            said = " ".join([str(o.get("title") or ""), str(o.get("terms") or "")] +
                            [str(x.get("quote") or "") for x in _jl(o.get("sources")) if isinstance(x, dict)])
            fixed = discover.brand_gate_fixes(gates, said)
            if EXCLUDED_GATES & set(fixed) or set(gates) - set(fixed) != {"signup"}:
                continue
            src = next(iter(_jl(o.get("sources"))), {}) or {}
            log_change(con, o["offer_id"], o["brand_key"], "reconsider", {"status": "excluded", "gates": gates},
                       {"status": "active", "gates": fixed}, "rules", {"url": src.get("url"), "quote": src.get("quote")},
                       "excluded for a sign-up gate its words do not state (an account the offer needs is the app / "
                       "rewards condition, served labelled)", "queued")
            n += 1
            continue
        by_agent = con.execute("SELECT 1 FROM chain_offer_change WHERE offer_id=? AND reviewer='agent' AND "
                               "verdict='excluded'", (o["offer_id"],)).fetchone()
        if not by_agent:
            continue
        src = next(iter(_jl(o.get("sources"))), {}) or {}
        log_change(con, o["offer_id"], o["brand_key"], "reconsider", {"status": "excluded"}, {"status": "active"},
                   "rules", {"url": src.get("url"), "quote": src.get("quote")},
                   "excluded by the reviewer with no sign-up, first-order or paid gate: free-rewards and app offers "
                   "are served labelled (owner, 2026-11-17)", "queued")
        n += 1
    con.commit()
    return n


OVERRIDE_STATUS = ("active", "uncertain", "excluded", "ended", "rejected")


def override(con, offer_id: str, status: str, note: str | None = None) -> None:
    """`jobs chain-override <offer_id> <status>`: the owner's decision. Recorded in the change log (reviewer 'owner')
    and never overwritten: readers, rules and the reviewing agent leave the offer alone from then on."""
    if status not in OVERRIDE_STATUS:
        raise ValueError(f"status must be one of {OVERRIDE_STATUS}")
    o = con.execute("SELECT brand_key, status FROM chain_offer WHERE offer_id=?", (offer_id,)).fetchone()
    if o is None:
        raise KeyError(offer_id)
    for (cid,) in con.execute("SELECT change_id FROM chain_offer_change WHERE offer_id=? AND verdict='queued'",
                              (offer_id,)).fetchall():
        con.execute("UPDATE chain_offer_change SET verdict='rejected', reviewer='owner', note=?, decided_at=? WHERE "
                    "change_id=?", ("superseded by the owner's decision", store.now_iso(), cid))
    log_change(con, offer_id, o["brand_key"], "override", {"status": o["status"]}, {"status": status}, "owner", None,
               "owner decision", "approved", "owner", note)
    con.execute("UPDATE chain_offer SET status=?, updated_at=? WHERE offer_id=?", (status, store.now_iso(), offer_id))
    _release_unnamed(con, offer_id)
    con.commit()


def _say(v) -> str:
    """A change's before/after values in words (gates and days as people read them, not JSON)."""
    if not isinstance(v, dict):
        return "-"
    out = []
    for k, x in v.items():
        if k == "gates":
            out.append("gates: " + (", ".join(x) if x else "none"))
        elif k == "windows":
            w = (x or [{}])[0] if isinstance(x, list) and x else {}
            d = w.get("days") if isinstance(w, dict) else None
            d = _jl(d) if isinstance(d, str) else (d or [])
            out.append("days: " + (",".join(_DAYN[i] for i in d if isinstance(i, int) and 0 <= i < 7) or "every day") +
                       (f" {w.get('start_time')}-{w.get('end_time')}" if isinstance(w, dict) and w.get("start_time")
                        else ""))
        elif k == "participating":
            out.append("participating locations" if x else "all locations")
        else:
            out.append(f"{k}: {x}")
    return "; ".join(out) or "-"


def _effect(r: dict) -> str | None:
    """What this change did to what people are served, or None (nothing served changed)."""
    after = json.loads(r["after"] or "{}") or {}
    if r["verdict"] == "excluded":
        return "no longer served (sign-up, first-order, paid or personal offer)"
    if r["verdict"] == "rejected" and r["kind"] == "add":
        return "dropped (not confirmed on the page)"
    if r["kind"] == "add" and r["verdict"] == "queued":
        return 'new: served labelled "not confirmed" until reviewed'
    if r["verdict"] not in ("auto_applied", "approved"):
        return None
    if r["kind"] == "add":
        return "confirmed" if after.get("status") != "excluded" else None
    if r["kind"] == "reconsider":
        return "served again (a free-rewards or app offer, labelled)"
    if r["kind"] == "end":
        return "ended: no longer served"
    if r["kind"] == "update":
        return "changed: " + _say(json.loads(r["before"] or "{}")) + " -> " + _say(after)
    return None


def daily_diff(con, day: str | None = None) -> str:
    """The owner's daily read (Markdown), short enough for two minutes (review of PR #38: the PR's file was 185
    lines of JSON). What changed for people (offers served, dropped or changed, with the reviewer's reason), then
    what needs the owner (items still queued, reviewer verdicts held back), then one line of counts. Each line names
    the offer id for `jobs chain-override`."""
    day = day or store.now_iso()[:10]
    rows = [dict(r) for r in con.execute(
        "SELECT c.*, o.title, o.status AS now_status FROM chain_offer_change c LEFT JOIN chain_offer o USING(offer_id) "
        "WHERE (c.day=? OR substr(c.decided_at, 1, 10)=?) AND c.proposed_by != 'migration' ORDER BY c.brand_key, "
        "c.change_id", (day, day))]
    served = dict(con.execute("SELECT status, COUNT(*) FROM chain_offer GROUP BY status").fetchall())
    head = (f"# Chain offers {day}\n\nServed now: {served.get('active', 0)} active, {served.get('uncertain', 0)} "
            f"uncertain (labelled, never first); {served.get('excluded', 0)} excluded and never served.")
    from . import chain_repair
    live = {r[0] for r in con.execute("SELECT offer_id FROM chain_offer WHERE status IN ('active','uncertain')")}
    gone = sorted(k for k, kind in chain_repair.held(con).items() if kind == "unnamed" and k in live)
    if gone:
        head += f"\n\n{len(gone)} held, their page no longer names them: {', '.join(f'`{k}`' for k in gone)}"
    if not rows:
        return head + "\n\nNo changes."

    def where(r):
        ev = json.loads(r["evidence"] or "null")
        return (ev.get("url") if isinstance(ev, dict) else (ev[0] if ev else "")) or "no page"

    def name(r):
        return f"`{r['offer_id']}` {r['brand_key']}: \"{(r['title'] or '')[:70]}\""

    last: dict = {}                                  # the latest change per offer and kind says what it did today
    for r in rows:
        last[(r["offer_id"], r["kind"])] = r
    eff = [(r, _effect(r)) for r in last.values() if r["reviewer"] != "owner" and not
           (r["kind"] == "update" and r.get("now_status") not in SERVABLE)]   # (a never-served offer's edit is no news)
    eff = [(r, e) for r, e in eff if e]
    # (2026-11-20) the owner is asked only about what can lead an answer: a change to an offer served as confirmed.
    # A new or returning offer waits as 'uncertain' (labelled, never first) and is only counted
    queued = [r for r in last.values() if r["verdict"] == "queued"]
    need = [r for r in queued if r.get("now_status") == "active" and r["kind"] != "add"]
    waiting = len(queued) - len(need)
    own = [r for r in rows if r["reviewer"] == "owner"]
    parts = [head]
    if own:
        parts.append(f"\n## Your decisions ({len(own)})\n" + "\n".join(
            f"- {name(r)} -> {(json.loads(r['after'] or '{}') or {}).get('status')}" +
            (f" ({r['note']})" if r.get("note") else "") for r in own[:20]))
    if eff:
        def why(r):
            if r["reviewer"] == "agent" and r.get("note"):
                return f"\n  - reviewer: {str(r['note'])[:160]}"
            return f" ({str(r['rule'])[:90]}; {where(r)})"
        parts.append(f"\n## What changed for people ({len(eff)})\n" +
                     "\n".join(f"- {name(r)}: {e}{why(r)}" for r, e in eff[:25]) +
                     (f"\n- ... and {len(eff) - 25} more" if len(eff) > 25 else ""))
    if waiting:
        parts.append(f"\n{waiting} other offer{'s wait' if waiting != 1 else ' waits'} for the reviewer: served labelled "
                     "\"not confirmed\", never first (nothing for you to do).")
    if need:
        parts.append(f"\n## Needs you ({len(need)}): changes to offers served as confirmed, still queued\n" +
                     "\n".join(f"- {name(r)}: {r['kind']} -> {_say(json.loads(r['after'] or '{}'))} "
                               f"({str(r.get('note') or r['rule'])[:120]}; {where(r)})" for r in need[:15]) +
                     (f"\n- ... and {len(need) - 15} more" if len(need) > 15 else ""))
    cnt: dict = {}
    for r in rows:
        k = "applied by rule" if r["verdict"] == "auto_applied" else f"reviewer {r['verdict']}" \
            if r["reviewer"] == "agent" else "queued" if r["verdict"] == "queued" else None
        if k:
            cnt[k] = cnt.get(k, 0) + 1
    parts.append("\nAll changes today: " + (", ".join(f"{v} {k}" for k, v in sorted(cnt.items())) or "none") +
                 " (full log: table chain_offer_change).")
    parts.append("\nOverride any line: `python -m dealfinder.atlas.jobs chain-override <offer_id> "
                 "active|uncertain|excluded|ended|rejected` (recorded as your decision; later runs never change it).")
    return "\n".join(parts)


# ------------------------------------------------------------------------------------------------ the reviewer
REVIEW_MODEL = "sonnet"
REVIEW_SCHEMA = {"type": "object", "required": ["verdicts"], "properties": {"verdicts": {"type": "array", "items": {
    "type": "object", "required": ["change_id", "verdict", "reason", "quote"],
    "properties": {"change_id": {"type": "integer"}, "verdict": {"type": "string", "enum": ["accept", "reject", "exclude"]},
                   "reason": {"type": "string"}, "quote": {"type": "string"},
                   "days": {"type": "array", "items": {"type": "integer"}}}}}}}
REVIEW_PROMPT = """You review proposed changes to a table of US restaurant-chain offers. Each item is one proposed change
with the chain's own page text (read by our fetcher; you have no tools). Decide each item from the page text only.

Verdicts:
- accept: the page states this change. For an "add": the offer is on the page as a current offer that any customer can
  get. An offer for app users or for members of a FREE rewards programme is accepted, not excluded, even when the page
  says "rewards members only" or "sign up to claim": anyone can join for free, and the gate (app / loyalty) is kept and
  shown to the person. For an "update": the page states the new values. For an "end": the page lists the chain's
  current offers and this one is not among them. For a "reconsider" (an offer excluded earlier): accept when any
  customer, including a free-rewards or app member, can get it; exclude only for (a)-(d) below.
- exclude: the offer is real but only (a) a reward FOR joining (a sign-up or welcome bonus, "when you join"), (b) for a
  first order or new customers, (c) for a paid membership or subscription (a paid pass or club), or (d) personalised
  or earned (a birthday reward, a reward at N points or every Nth visit, a spend tier, "offers in your account").
  These are never served.
- reject: the page does not state it, it is not a current offer (expired, a menu price, a sweepstakes, a fundraiser
  programme), or it duplicates one of the chain's other offers listed under "other_offers".

"quote" must be copied exactly, word for word, from the item's page text (one sentence or phrase), and be the page's
words for THIS offer: the line that names its item, price or discount, or the condition printed in its own card
(days, hours, who can get it). Never a page heading, a slogan or fine print shared by every offer. An accept or exclude
without such a quote on the page is ignored. For a days_conflict item, accept with "days" (0=Monday .. 6=Sunday) as
the page states them. "reason": at most 20 words. Return one verdict per item.

Items:
{items}"""


def _with_fine_print(c: dict, excerpt: str, text: str) -> str:
    """(2026-12-11, chain-legal) The reviewer's excerpt plus the fine print printed after the offer's quote on the
    same page (discover.fine_print): Arby's legal text ("orders of $5+", "in-store/drive-thru") sat outside the
    excerpt and the reviewer rejected a gate fix as "not on the page"."""
    from . import discover
    qs = [q for q in [_cited_quote(c)] + [str(x.get("quote") or "") for x in _jl(c.get("sources")) if isinstance(x, dict)] if q]
    fp = next((f for f in (discover.fine_print(q, text) for q in qs) if f), "")
    return excerpt if not fp or fp[:200].lower() in excerpt.lower() else f"{excerpt}\n[the offer's block and fine print] {fp}"


def _excerpt(o: dict, text: str, span: int = 700, cap: int = 2400) -> str:
    """The parts of a page near an offer's price or title words (the whole page text when short)."""
    if len(text) <= cap:
        return text
    words = [w for w in re.findall(r"[a-z]{4,}", str(o.get("title") or "").lower())][:6]
    pats = ([verify._price_pat(float(o["price"]))] if o.get("price") not in (None, 0, 0.0) else []) + \
        [re.escape(w) for w in words]
    spans = sorted((max(0, m.start() - span), m.end() + span) for p in pats for m in re.finditer(p, text, re.I))
    merged: list[list[int]] = []
    for a, b in spans:             # (2026-11-20) overlapping spans merge; one was dropped, cutting text mid-sentence
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = []
    for a, b in merged:
        out.append(text[a:b])
        if sum(map(len, out)) > cap:
            break
    return (" ... ".join(out) or text)[:cap]


def _cited_quote(c: dict) -> str | None:
    ev = json.loads(c["evidence"] or "null")
    return ev.get("quote") if isinstance(ev, dict) else None


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", str(s or "").lower()).strip()


def _on_page(quote: str, text: str) -> bool:
    q = _norm(quote or "")
    return len(q) >= 8 and q in _norm(text)


# words that make an offer one the owner does not serve (a reward for joining, a first order, a paid club, earned)
_JOIN_WORDS = re.compile(r"\b(?:sign(?:s|ing)?[- ]?up|join(?:s|ing)?|enrol+(?:ment)?|new (?:members?|customers?|guests?|"
                         r"users?|accounts?)|first (?:order|purchase|visit|app order)|welcome|subscri\w+|paid|pass|"
                         r"birthday|anniversary|points?|flames|stars|every \w+ visit|\d+(?:st|nd|rd|th) visit|tiers?|"
                         r"club|membership|bronze|silver|gold|platinum|fun pass|download(?:s|ing)?|install(?:s|ing)?)\b", re.I)
# (2026-11-20) an offer the reader itself titled as a redemption ("free drink for 450 app beans", "$25 off for 400
# points") is earned (exclude rule d): an exclude needs no join words beside the reviewer's quote then
_EARNED = re.compile(r"\b(?:for|with|redeem(?:ed)?|costs?)\s+\d[\d,]*\s+(?:app\s+|reward\s+|bonus\s+)?"
                     r"(?:points?|pts|beans|stars|crowns|flames|credits|coins|bucks|stamps|punches)\b", re.I)
_TITLE_STOP = {"with", "your", "when", "free", "deal", "deals", "offer", "only", "from", "each", "every", "day", "days",
               "limited", "time", "participating", "locations", "restaurants", "order", "orders", "purchase", "through",
               "rewards", "members", "member", "app", "online", "meal", "meals", "combo"}


def _names_offer(text: str, c: dict) -> bool:
    """`text` names THIS offer: its price or percent, or two of its distinctive title words (plural or not)."""
    if c.get("price") not in (None, 0, 0.0) and re.search(verify._price_pat(float(c["price"])), text or ""):
        return True
    pct = re.findall(r"\b(\d{1,2})\s?%", str(c.get("title") or ""))
    if pct and any(re.search(rf"\b{p}\s?%", text or "") for p in pct):
        return True
    stem = lambda w: w[:-1] if w.endswith("s") and len(w) > 4 else w  # noqa: E731
    words = {stem(w) for w in re.findall(r"[a-z0-9']{4,}", _norm(c.get("title"))) if w not in _TITLE_STOP}
    return bool(words) and len(words & {stem(w) for w in _norm(text).split()}) >= min(2, len(words))


def _about_offer(quote: str, c: dict, page: str = "") -> bool:
    """The reviewer's quote speaks of THIS offer: it names it (_names_offer), or overlaps the reader's own quote, or
    (2026-11-20) it sits in the offer's own card on the page: its block, or a block after the offer's heading with no
    other offer's price between (Ledo's "available mon-fri: 11 am - 3 pm." under "lunch deal - 6 jumbo wings ...
    $11.99"; Dickey's "available on tuesdays only." under its $29 plates). A true sentence about another offer on the
    same page is not evidence for this one."""
    q = _norm(quote)
    if _names_offer(quote, c):
        return True
    cited = _norm(_cited_quote(c) or "")
    if cited and (q in cited or cited in q or len(set(q.split()) & set(cited.split())) >= 5):
        return True
    blocks = [b for b in str(page or "").splitlines() if b.strip()]
    at = next((i for i, b in enumerate(blocks) if q and q in _norm(b)), None)
    if at is None:
        return False
    if _names_offer(blocks[at], c):
        return True
    own = verify._price_pat(float(c["price"])) if c.get("price") not in (None, 0, 0.0) else None
    for b in reversed(blocks[max(0, at - 4):at]):            # back to the card's heading
        if _names_offer(b, c):
            return True
        if _PRICED.search(b) and not (own and re.search(own, b)):
            return False                                     # another offer's price comes first: not this card
    return False


def _beside(quote: str, text: str, span: int = 120) -> str:
    """The page block (line of the normalised main text) the quote sits in, normalised; when the quote spans blocks,
    the text `span` characters each side of it. A neighbouring paragraph about another offer is not context."""
    q = _norm(quote)
    for block in str(text or "").splitlines():
        if q and q in _norm(block):
            return _norm(block)
    t = _norm(text)
    i = t.find(q)
    return t[max(0, i - span): i + len(q) + span] if i >= 0 and q else ""


def check_verdict(verdict: str, quote: str, c: dict, page: str, gates) -> str | None:
    """Why a reviewer's verdict does not stand (the item stays queued), or None. accept / exclude need a quote that is
    on the page AND about this offer; an accept of an offer with no excluded gate whose quote sits beside sign-up,
    first-order or paid-club words is held for the owner (the reviewer may have read past the condition); an exclude
    needs such words in or beside its quote."""
    if verdict not in ("accept", "exclude"):
        return None
    if not _on_page(quote, page):
        return "reviewer quote not on the page"
    earned = verdict == "exclude" and bool(_EARNED.search(f"{c.get('title') or ''} {c.get('terms') or ''}"))
    if c.get("kind") in ("add", "update", "reconsider") and not earned and not _about_offer(quote, c, page):
        return "reviewer quote is about another offer"
    near = _beside(quote, page)
    if verdict == "exclude" and not _JOIN_WORDS.search(near) and not earned:
        return "exclude without sign-up, first-order, paid or earned words beside the quote"
    if verdict == "accept" and c.get("kind") == "add" and not (EXCLUDED_GATES & set(gates or ())) and \
            re.search(r"\b(?:when you (?:join|sign up)|for joining|new (?:members?|customers?)|first (?:order|purchase)|"
                      r"welcome (?:gift|reward|offer|bonus)|sign[- ]?up (?:bonus|reward|offer)|subscription|"
                      r"paid membership)\b", near):
        return "sign-up or first-order words beside the quote: for the owner"
    return None


def review(con, model: str = REVIEW_MODEL, max_items: int | None = None, usd: float | None = None,
           page_texts: dict | None = None,
           fetch: bool = True, llm_call=None, retry_held: bool = False) -> dict:
    """`jobs chain-review`: an independent agent (`claude -p`, no tools, the owner's subscription) settles queued
    changes, one call per chain, at most `max_items` items and `usd` dollars per run. Each verdict (accept / reject /
    exclude, a reason, a quote) must quote the page it was given: an accept or exclude whose quote is not on the page
    leaves the item queued. Pages are each change's cited page and the offer's own pages, read through watch.fetch
    (verify._get; rest periods skipped) unless given. Owner-decided offers are never sent. The quote is checked on the
    whole page text the excerpt came from. A verdict held back earlier is checked again on today's page (no model
    call); retry_held=True sends held items to the reviewer once more."""
    from .. import llm
    from . import watch
    locked = owner_locked(con)
    queue = [dict(r) for r in con.execute(
        "SELECT c.*, o.title, o.terms, o.price, o.gates, o.windows, o.participating, o.valid_to, o.sources, o.status "
        "AS offer_status FROM chain_offer_change c JOIN chain_offer o USING(offer_id) WHERE c.verdict='queued' "
        "ORDER BY c.change_id")]
    # (review of PR #38) an item whose verdict was already held back (quote not on the page or about another offer,
    # an exclude without join words, an accept beside sign-up words) waits for the owner: not re-sent every run
    queue = [c for c in queue if c["offer_id"] not in locked]
    if retry_held:
        queue = [{**c, "note": None} for c in queue]
    held = [c for c in queue if c.get("note")]
    # (2026-11-27, "Pacing limits removed") was 60 items and $1.00 a run: every queued item, unless bounded by hand
    queue = [c for c in queue if not c.get("note")][:max_items]
    usd = float("inf") if usd is None else usd
    res = {"queued": len(queue), "calls": 0, "accept": 0, "reject": 0, "exclude": 0, "unverified": 0, "no_page": 0,
           "undecided": 0, "held_settled": 0, "cost_usd": 0.0, "stopped": None}
    urls = {}
    for c in queue + held:
        ev = json.loads(c["evidence"] or "null")
        cited = [ev.get("url")] if isinstance(ev, dict) else list(ev or [])
        own = [s["url"] for s in _jl(c["sources"]) if s.get("url")]
        urls[c["change_id"]] = [u for u in dict.fromkeys(cited + own) if u][:3]
    texts = dict(page_texts or {})
    for u in {u for us in urls.values() for u in us if str(u).startswith("email:") and u not in texts}:
        t = chain_page_text(con, u)      # (2026-12-15) an email's stored text (atlas/chain_email.py): never fetched
        if t:
            texts[u] = t[0]
    if fetch:
        texts.update(_fetched(con, sorted({u for us in urls.values() for u in us if u not in texts})))
    plain = {u: "\n".join(watch.normalise(t)) for u, t in texts.items()}      # main text, chrome dropped
    whole = lambda c: "\n".join(plain[u] for u in urls[c["change_id"]] if plain.get(u))  # noqa: E731
    # (2026-11-20) a verdict held back by a check that has since been fixed is settled on the page now, without
    # asking the model again (27 items sat "needing the owner", most of them real offers)
    for c in held:
        m = re.match(r"(.*?) \((accept|exclude)\): (.*)$", c.get("note") or "", re.S)
        if not m or "days" in (json.loads(c["after"] or "{}") or {}) or not whole(c) or check_verdict(m.group(2), m.group(3), c, whole(c), _jl(c.get("gates"))):
            continue
        mapped = {"accept": "approved", "exclude": "excluded"}[m.group(2)]
        if decide(con, c["change_id"], mapped, "agent", f"verdict re-checked on the page | quote: \"{m.group(3)[:200]}\""):
            res["held_settled"] += 1
    by_chain: dict[str, list] = {}
    for c in queue:
        by_chain.setdefault(c["brand_key"], []).append(c)
    call = llm_call or (lambda prompt, meta: llm.extract(prompt, REVIEW_SCHEMA, model=model, timeout=240, meta=meta,
                                                         offpath=True))
    for bk, cs in by_chain.items():
        if res["cost_usd"] >= usd:
            res["stopped"] = f"budget ${usd} reached"
            break
        others = [r[0] for r in con.execute("SELECT title FROM chain_offer WHERE brand_key=? AND status IN "
                                            "('active','uncertain')", (bk,))]
        items, page_of = [], {}
        for c in cs:
            pages = [(u, _with_fine_print(c, _excerpt(c, plain[u]), plain[u])) for u in urls[c["change_id"]] if plain.get(u)]
            if not pages:
                res["no_page"] += 1
                continue
            page_of[c["change_id"]] = " ".join(t for _u, t in pages)
            items.append({"change_id": c["change_id"], "chain": bk, "kind": c["kind"], "rule": c["rule"],
                          "before": json.loads(c["before"] or "null"), "after": json.loads(c["after"] or "null"),
                          "offer": {k: c.get(k) for k in ("title", "terms", "price", "valid_to")} |
                          {"gates": _jl(c.get("gates")), "windows": _jl(c.get("windows")),
                           "participating": bool(c.get("participating"))},
                          "cited_quote": _cited_quote(c),
                          "other_offers": [t for t in others if t != c.get("title")][:15],
                          "pages": [{"url": u, "text": t} for u, t in pages]})
        if not items:
            continue
        from . import jobs      # (review of #42) upkeep's own daily ceiling and run count
        if (why_not := jobs.upkeep_room(con, start=True)):
            res["stopped"] = why_not
            break
        con.commit()            # (2026-12-26) never a write lock held across a model call: the national job writes beside this
        meta: dict = {}
        try:
            out = call(REVIEW_PROMPT.format(items=json.dumps(items, ensure_ascii=False, indent=1)), meta)
        except Exception as ex:  # noqa: BLE001 - one chain's failed call leaves its items queued
            out = {"verdicts": []}
            res.setdefault("errors", []).append(f"{bk}: {str(ex)[:120]}")
        res["calls"] += 1
        res["cost_usd"] = round(res["cost_usd"] + float(meta.get("cost_usd") or 0), 4)
        seen = set()
        for v in (out or {}).get("verdicts") or []:
            cid = v.get("change_id")
            if cid not in page_of or cid in seen:
                continue
            seen.add(cid)
            verdict = v.get("verdict")
            c = next(x for x in cs if x["change_id"] == cid)
            why = check_verdict(verdict, v.get("quote") or "", c, whole(c), _jl(c.get("gates")))
            if why:
                res["unverified"] += 1
                con.execute("UPDATE chain_offer_change SET note=? WHERE change_id=?",
                            (f"{why} ({verdict}): {str(v.get('quote'))[:400]}", cid))
                continue
            mapped = {"accept": "approved", "reject": "rejected", "exclude": "excluded"}.get(verdict)
            if mapped and decide(con, cid, mapped, "agent", f"{v.get('reason')} | quote: \"{str(v.get('quote'))[:200]}\"",
                                 days=v.get("days") if verdict == "accept" and v.get("days") else None):
                res[verdict] += 1
        res["undecided"] += len(page_of) - len(seen)
    if res["cost_usd"]:
        run = store.now_iso().replace(":", "")
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"spend:{store.now_iso()[:10]}:{run}:chain-review@upkeep",
                                                                 str(res["cost_usd"])))
    con.commit()
    return res


# --------------------------------------------------------------------------------------------- what is a chain
@lru_cache(maxsize=1)
def seed_chains() -> dict[str, dict]:
    """{alias_key(key): seed entry} from data/seed/chain_seed.json (servable entries only), under the seed's own key and
    under the map's key for the chain's name (dealfinder.store.brand_key: the seed's 'peets coffee', 'h agen dazs' and
    'the habit burger grill' are the map's 'peet coffee', 'häagen dazs' and 'habit burger grill')."""
    from .. import store as _keys
    p = Path(__file__).resolve().parents[2] / "data" / "seed" / "chain_seed.json"
    try:
        chains = json.loads(p.read_text()).get("chains") or []
    except (OSError, ValueError):
        chains = []
    out: dict[str, dict] = {}
    for c in chains:
        if c.get("brand_key") and c.get("servable", True):
            # (review of PR #38) and under the map's key for each seed alias: "Fuzzy's Tacos" venues carry the map key
            # 'fuzzy tacos', not the seed's 'fuzzy taco shop', and were not branches of rank-210 Fuzzy's Taco Shop
            for k in (c["brand_key"], _keys.brand_key(c.get("name")),
                      *(_keys.brand_key(a) for a in c.get("aliases") or [])):
                if k:
                    out.setdefault(verify.alias_key(k), c)
    return out


def is_counter(brand_key: str | None) -> bool:
    """A fast-food, cafe or ice cream chain, by the map's `kind` in data/seed/chain_seed.json."""
    return bool(brand_key) and (seed_chains().get(verify.alias_key(brand_key)) or {}).get("kind") in ("fast_food", "cafe", "ice_cream")


def chain_names(brand_key: str) -> list[str]:
    s = seed_chains().get(verify.alias_key(brand_key)) or {}
    return [brand_key, *verify.brand_names(brand_key), *([s["name"]] if s.get("name") else []), *(s.get("aliases") or [])]


def is_branch(venue: dict, aliases: dict | None = None) -> str | None:
    """THE definition of a chain branch (serving, the chain cap and the table join all call this; 2026-11-19): the
    chain key a venue is a branch of, or None. A chain is one of the seed list or the registry; the venue's map
    brand_key names it (registry aliases map the map's other keys to it), AND the venue's own name agrees with every
    distinctive word of one of the chain's names (rank.brand_name_agrees). A bare brand tag never makes a branch: live,
    Breads Bakery and Bagel Pub (their own brand tags, on no chain list) took both chain slots of a Midtown breakfast
    answer, "Red Rooster Bar and Grill" (keyed 'red lobster' by the fuzzy resolver) got Red Lobster's offers and Ike's
    (tagged brand=subway) got Subway's. aliases: {alias_key or map key: registry key}; default the registry's."""
    bk = venue.get("brand_key")
    if bk:
        if aliases is not None:
            bk = aliases.get(verify.alias_key(bk), aliases.get(bk, bk))
        got = _branch(str(venue.get("name") or ""), bk)
        if got:
            return got
    return None


@lru_cache(maxsize=100000)
def _branch(name: str, bk: str) -> str | None:
    """(name, map key) -> the chain's key: the registry's when it knows the chain, else the seed list's (the key its
    offers are stored under), or None."""
    from . import rank
    al = verify.brand_aliases()
    bk = al.get(verify.alias_key(bk), bk)
    if not verify.brand_info(bk).get("known"):
        s = seed_chains().get(verify.alias_key(bk))
        if s is None:
            return None
        bk = s["brand_key"]
    return bk if rank.brand_name_agrees(name, chain_names(bk)) else None


def seed_pages(brand_key: str) -> tuple[str | None, list[dict]]:
    """(name, pages) for a seed chain the registry lacks: the deals, home and rewards pages the probe found
    (data/seed/chain_seed.json), so a brand job can read it. None for a chain that refused the probe or whose
    robots.txt blocked it (never asked again by this route). (2026-11-20) Pages hand-found on the chain's own site
    and recorded in the seed (`pages`: its happy-hour page, read through verify._get on the day in `probe_at`) come
    first."""
    s = seed_chains().get(verify.alias_key(brand_key)) or {}
    pr = s.get("probe") or {}
    if not s or pr.get("refused") or pr.get("robots_blocked"):
        return s.get("name"), []
    out = [{"url": p["url"], "kind": p.get("kind") or "deals", **({"regions": p["regions"]} if p.get("regions") else {})}
           for p in s.get("pages") or []
           if isinstance(p, dict) and p.get("url") and p.get("probe") in (None, "ok")]
    out += [{"url": pr[k], "kind": kind} for k, kind in (("deals_url", "deals"), ("home", "home"),
                                                          ("rewards_url", "rewards")) if pr.get(k)]
    seen: set = set()
    return s.get("name"), [p for p in out if not (p["url"] in seen or seen.add(p["url"]))]


def seed_offer_pages() -> dict[str, list[str]]:
    """(2026-12-22) {chain: its own standing offer pages} for the seed chains the registry lacks: the pages a person
    or a reviewer read (`pages`), and with ATLAS_WATCH_SEED=1 the probe's deals page when its address is one ("/deals",
    "/menu/happy-hour"), not an article, a sitemap or a long title about one offer. The daily chain watch reads them
    (watch.chain_targets). Off by default: rows read from unread seed chains were 17 of 25 right on the 12-06 blind
    read, bar 80% (docs/DECISIONS.md 2026-12-22). None for a chain that refused the probe, whose robots.txt blocked
    it (seed_pages) or that asked us to stop."""
    from . import discover
    probed = _switch("ATLAS_WATCH_SEED", False)
    out: dict[str, list[str]] = {}
    for c in {c["brand_key"]: c for c in seed_chains().values()}.values():
        bk = c["brand_key"]
        if verify.brand_info(bk).get("known") or verify.brand_read_block(bk, c.get("read_policy")):
            continue
        hand = {p.get("url") for p in c.get("pages") or []}
        for p in seed_pages(bk)[1]:
            last = next((x for x in reversed(urlparse(p["url"]).path.split("/")) if x), "")
            if p["url"] in hand or (probed and p["kind"] == "deals" and not verify.RELEASE_URL.search(p["url"]) and
                                    not last.endswith(".xml") and len(re.split(r"[-_]+", last)) <= 3 and
                                    discover.link_tier(last) == 3):
                out.setdefault(bk, []).append(p["url"])
    return out


def unread_seed(con, limit: int | None = None) -> list[dict]:
    """(2026-12-06) Seed-list chains the chain cycle has never read that have a branch in an onboarded area, most
    branches first: [{"brand_key", "name", "rank", "branches", "deals_page", "pages"}]. The 2026-11-19 cycle read the registry and
    the seed's top 300; 373 chains ranked below that had 2,906 branches in onboarded areas on 2026-12-06 and no row
    (Texas de Brazil, rank 376, with a specials page the probe had found). Left out: registry chains (the daily cycle
    reads them), a chain with a `brand:` jobs row (read before), and a chain whose probe was refused, blocked by
    robots.txt or found no page (seed_pages). Chains whose probe found a deals page come first. Read-only."""
    from . import onboard, venues as _venues
    tiles: set = set()
    for (t,) in con.execute("SELECT tiles FROM onboarded_area").fetchall():
        try:
            tiles |= set(json.loads(t or "[]"))
        except ValueError:
            pass
    read = {r[0][6:] for r in con.execute("SELECT key FROM jobs WHERE key LIKE 'brand:%'").fetchall()}
    cand: dict[str, dict] = {}
    for c in seed_chains().values():
        bk = c["brand_key"]
        if bk in cand or bk in read or verify.brand_info(bk).get("known"):
            continue
        pages = seed_pages(bk)[1]
        if pages:
            cand[bk] = {"brand_key": bk, "name": c.get("name"), "rank": c.get("rank"), "branches": 0,
                        "deals_page": any(p["kind"] not in ("home", "rewards") for p in pages),
                        "pages": [p["url"] for p in pages]}
    if not cand or not tiles:
        return []
    for r in con.execute("SELECT name, brand_key, website, amenity, lat, lon FROM venues").fetchall():
        if r["amenity"] not in onboard.FOOD:
            continue
        bk = is_branch(dict(r))
        if bk in cand and _venues.tile_of(r["lat"], r["lon"]) in tiles:
            cand[bk]["branches"] += 1
    # a chain whose probe found a deals page first: a home page alone seldom states an offer
    out = sorted((c for c in cand.values() if c["branches"]),
                 key=lambda c: (not c["deals_page"], -c["branches"], c["rank"] or 9e9))
    return out[:limit] if limit else out


# ------------------------------------------------------------------------------------------- happy hours
# (2026-11-20, chain happy hours; docs/DECISIONS.md) A chain's happy hour is typed offer_kind 'happy_hour'. Its
# window is the one the chain states for every location; a happy hour whose page gives no hours, or says they vary by
# location, is served as a labelled alternative ("times vary by location; check this branch"), never as the answer.
# Its drink prices follow the state's law at the branch (ontology.json drink_discount_law `happy_hour`).
HH_VARY_LABEL = "happy hour; times vary by location" + _plain.pick("", ", check this branch")
HH_UNLISTED_LABEL = "happy hour; times not listed" + _plain.pick("", ", check this branch")
_FOODISH = re.compile(r"\b(?:bites?|apps?|appetizers?|snacks?|shareables?|small plates?|plates?|sliders?|food|eats|"
                      r"wings?|nachos?|fries|tacos?|dips?|sticks|pretzels?|chips|flatbreads?|pizzas?|quesadillas?|"
                      r"sushi|rolls?|dumplings?|egg rolls?|calamari|shrimp|burgers?|tenders?|pickles?)\b", re.I)
_DRINKISH = re.compile(r"\b(?:drinks?|sips?|cocktails?|beers?|drafts?|wines?|margs?|margaritas?|sangrias?|spritz(?:es)?|"
                       r"sake|martinis?|mules?|pints?|bottles?|whiske?y|spirits?|well|seltzers?|bevvies|shots?|"
                       r"domestics?|imports?|crafts?)\b", re.I)


def is_happy_hour(o: dict) -> bool:
    """A chain offer row (chain_offer) or its served deal (as_deal, with `offer`) that is a happy hour. A `deals` brand
    row (the flag-off path) is one only when its own title says so: its deal_type is a looser reading."""
    if not isinstance(o.get("offer"), dict) and "offer_kind" not in o and "offer_id" not in o:
        return bool(_HAPPY.search(str(o.get("title") or "")))
    off = o.get("offer") if isinstance(o.get("offer"), dict) else o
    return (off.get("offer_kind") or offer_kind_of(off)) == "happy_hour"


def _alcohol_item(name: str) -> bool | None:
    """True: a bar drink (any dish under 'alcohol'); False: food or a soft drink; None: the name says neither."""
    from . import ontology
    ds = [d for d, _ in ontology.dishes_in(name or "", guard=False)]
    if ds:
        # ("drinks" at a happy hour are bar drinks; a beer-and-burger combo, "sushi & sip", "bites and sips" are neither)
        alc = [d in ("alcohol", "drinks") or "alcohol" in ontology.ancestors(d) for d in ds]
        return True if all(alc) else None if any(alc) or _DRINKISH.search(name or "") else False
    if _DRINKISH.search(name or ""):
        return True
    return False if _FOODISH.search(name or "") else None


def happy_hour_parts(o: dict) -> dict:
    """{"drinks": [items], "food": [items], "drink_words": bool, "food_words": bool}: a happy hour's items split into
    bar drinks and everything else (ontology Dish taxonomy: under 'alcohol'), and whether its title / terms name drinks
    or food at all (an offer stored with no items: "$5 happy hour on cocktails, beers, wines and bites")."""
    items = o.get("items")
    items = json.loads(items) if isinstance(items, str) else (items or [])
    out = {"drinks": [], "food": [], "unknown": []}
    for i in items:
        if isinstance(i, dict):
            a = _alcohol_item(str(i.get("name") or ""))
            out["drinks" if a else "food" if a is False else "unknown"].append(i)
    words = f"{o.get('title') or ''}. {o.get('terms') or o.get('summary') or ''}"
    out["drink_words"] = bool(_DRINKISH.search(words))
    out["food_words"] = bool(_FOODISH.search(words))
    return out


def drink_day_special(o: dict) -> bool:
    """A chain offer that cuts bar-drink prices on some weekdays only, with no food in it: every priced item is a bar
    drink (or, with no items, its title names drinks and no food), and its days are stated and fewer than seven."""
    days = o.get("days")
    days = _jl(days) if isinstance(days, str) else (days or [])
    if not days:
        off = o.get("offer") if isinstance(o.get("offer"), dict) else o
        days = _days(off) if off.get("windows") else []
    if not days or len(set(days)) >= 7:
        return False
    parts = happy_hour_parts(o)
    if parts["food"] or parts["unknown"]:
        return False
    return bool(parts["drinks"]) or (parts["drink_words"] and not parts["food_words"])


def hours_unstated(o: dict) -> bool:
    """A happy hour whose window gives no hours (the chain states none for every location)."""
    off = o.get("offer") if isinstance(o.get("offer"), dict) else o
    ws = [w for w in _jl(off.get("windows")) if isinstance(w, dict)] or [{}]
    return not any(w.get("start_time") or w.get("end_time") for w in ws + [off, o])


def hh_label(o: dict) -> str | None:
    """The alternative's label for a happy hour served without hours (HH_VARY_LABEL when its words say the times
    vary by location, HH_UNLISTED_LABEL otherwise); None for one with stated hours or not a happy hour."""
    if not is_happy_hour(o) or not hours_unstated(o):
        return None
    from . import discover
    off = o.get("offer") if isinstance(o.get("offer"), dict) else o
    words = " ".join([str(off.get("title") or ""), str(off.get("terms") or ""),
                      *[str(s.get("quote") or "") for s in _jl(off.get("sources")) if isinstance(s, dict)]])
    cav = {str(c) for c in ((o.get("tags") or {}).get("caveat") or [])} if isinstance(o.get("tags"), dict) else set()
    vary = "times_vary" in cav or bool(dict(discover._CAVEATS)["times_vary"].search(words)) or \
        bool(re.search(r"\b(?:hours|offerings?|participation)\b[^.;]{0,40}\bvary\b", words, re.I))
    return HH_VARY_LABEL if vary else HH_UNLISTED_LABEL


# ------------------------------------------------------------------------- where the page says it does not run
# (review of PR #52; blind reading of every chain happy-hour row: 6 of 20 wrong by both readers, 3 of them on where)
# A chain's own page names where its offer is not valid: "not valid in oklahoma, massachusetts, north carolina and
# gwinnett and fulton county, ga" (Bonefish Grill), "florida locations offer $6 tito's martinis on mondays instead"
# (Ruby Tuesday), "$7 lagunitas ... available only at participating locations in apple valley, ... prescott, az"
# (Red Robin). Read by rule from the page text at proposal time, stored in the row's tags (`not_region`: state codes
# never served there, rank.attach_brand_deals; `limit_note`: what cannot be resolved to a state, said in area_note).
# A rule only ever narrows where an offer is served; it never widens it.
_NOT_IN = re.compile(r"\b(?:not (?:valid|available|offered|served|participating)|unavailable|excludes?|excluding|"
                     r"except)\s+(?:at\s+(?:our\s+)?(?:locations|restaurants)\s+)?in\s+([^.;:!?*]{3,200})", re.I)
_INSTEAD = re.compile(r"\b([a-z][a-z ]{2,20}?) (?:locations?|restaurants?) (?:offers?|serves?|features?|has|have|gets?) "
                      r"([^.;]{3,140}?)\binstead\b", re.I)
_ONLY_AT = re.compile(r"\b(?:available |offered |served )?only (?:available |offered )?at (?:participating |select )?"
                      r"(?:locations|restaurants|stores) in ([^.;!?*]{3,700})", re.I)
_PRICED = re.compile(r"([a-z][a-z'&. ]{1,40}?)\s?\$(\d+(?:\.\d\d)?)(?:\s([a-z0-9][a-z0-9'&. ]{1,30}))?", re.I)


def _states_in(clause: str) -> tuple[list[str], list[str]]:
    """(state codes the clause names as whole states, the parts that name a county or city in a state)."""
    from . import discover
    codes, places = [], []
    for part in re.split(r",\s*(?:and\s+)?|\s+and\s+|\s*&\s*", clause.strip().lower()):
        part = part.strip(" .")
        if not part:
            continue
        name = discover._US_STATES.get(part) or discover._US_STATES.get(part.replace(" state", ""))
        if name and not re.search(r"\bcount(?:y|ies)\b", part):
            codes.append(name)
        elif re.fullmatch(r"[a-z]{2}", part) and part.upper() in discover._US_STATES.values():
            places.append(part.upper())           # "fulton county, ga": the state of a county named before it
        else:
            places.append(part)
    return sorted(set(codes)), places


def page_limits(o: dict, text: str | None) -> dict:
    """{"not_region": [state codes], "limit_note": [words]} the page's own text puts on this offer (empty lists when
    it says nothing). `text`: the page's visible text (verify.page_text)."""
    t = verify._fold(text or "")
    out = {"not_region": set(), "limit_note": []}
    for m in _NOT_IN.finditer(t):
        codes, places = _states_in(m.group(1))
        if not codes:
            continue                              # "not valid for online ordering", "not available in stores"
        out["not_region"] |= set(codes)
        # a county or city beside the states ("gwinnett and fulton county, ga"): said, never resolved
        rest = [p for p in places if not re.fullmatch(r"[A-Z]{2}", p)]
        if rest:
            st = next((p for p in places if re.fullmatch(r"[A-Z]{2}", p)), "")
            out["limit_note"].append("not valid in " + " and ".join(rest) + (f", {st}" if st else ""))
    days = {_DAYN[int(x)] for x in _days(o) if str(x).lstrip("-").isdigit() and 0 <= int(x) < 7}
    own = f"{o.get('title') or ''} {o.get('terms') or ''}".lower()
    regions = set(_jl(o.get("regions")) or [])
    for m in _INSTEAD.finditer(t):
        codes, _ = _states_in(m.group(1))
        named = {x.group(1)[:3].lower() for x in _WEEKDAY.finditer(m.group(2))}
        words = [w for w in re.findall(r"[a-z']{4,}", m.group(2).lower()) if w not in ("handmade", "offer", "locations")]
        if not codes or regions & set(codes) or any(w in own for w in words):
            continue                              # the offer that runs there instead, or one limited to that state
        if named and days and not (named & days):
            continue                              # "on mondays instead": only the Monday offer gives way
        out["not_region"] |= set(codes)
    for m in _ONLY_AT.finditer(t):
        before = t[max(0, m.start() - 160):m.start()]
        # the item priced just before the clause, not an upgrade's price ("upgrade to 22 oz. for only $2 more")
        item = [x for x in _PRICED.finditer(before)
                if not re.search(r"\b(?:for|only|upgrade|add|more|extra|oz)\.?\s*$", x.group(1).strip(), re.I)]
        codes, places = _states_in(m.group(1))
        sts = sorted(set(codes) | {p for p in places if re.fullmatch(r"[A-Z]{2}", p)})
        what = (item[-1].group(1).strip().split("preview")[-1].strip() + f" ${item[-1].group(2)}") if item else "some items"
        out["limit_note"].append(f"{what} only at listed locations" + (f" ({', '.join(sts)})" if sts else ""))
    # (2026-11-23 panel baseline: Dave & Buster's "$4.99 entree with any Power Card" while its fine print says the
    # Power Card purchase must be $25 or more) a purchase minimum the page's fine print puts on a thing this offer
    # names: said in the row and the sentence ("needs a $25+ Power Card purchase")
    named = {w for w in re.findall(r"[a-z]{4,}", own) if w not in _TITLE_STOP and w not in ("purchase", "order", "with")}
    for thing, amt in ((m.group("thing"), m.group("amt")) for rx in _FINE_MIN for m in rx.finditer(t)):
        thing = re.sub(r"\s+", " ", (thing or "").strip())
        words = [w for w in re.findall(r"[a-z]{4,}", thing) if w not in _TITLE_STOP]
        if not amt or not words or not set(words) & named:
            continue
        note = f"needs a ${float(amt):g}+ {' '.join(thing.split()[-3:])} purchase"
        if not re.search(rf"\${re.escape(amt)}\b|\${float(amt):g}\b", own):
            out["limit_note"].append(note)
            out["min_spend"] = max(out.get("min_spend") or 0.0, float(amt))
    # (2026-12-11, chain-legal) the legal text printed after THIS offer's own words (discover.fine_print / own_legal):
    # Arby's $1 fries "... for in-store/drive-thru ordering & pick-up orders of $5+ ... Not valid for delivery orders"
    from . import discover
    for q in [str(x.get("quote") or "") for x in _jl(o.get("sources")) if isinstance(x, dict)]:
        legal = discover.own_legal(discover.fine_print(q, text))
        if not legal:
            continue
        if re.search(r"\bnot (?:valid|available) (?:for|on|with) delivery\b", legal):
            out["limit_note"].append("not for delivery orders")
        elif re.search(r"\bnot (?:valid|available) (?:through|on|via|for|with) (?:3rd|third)[- ]party delivery\b", legal):
            out["limit_note"].append("not through third-party delivery")
        m = re.search(r"(?:orders?|purchases?|spend)\s+of\s+\$\s?(\d+(?:\.\d\d)?)\s?(?:\+|or more|and up)|"
                      r"\$\s?(\d+(?:\.\d\d)?)\+\s+(?:orders?|purchases?)\b", legal)
        if m:
            amt = float(m.group(1) or m.group(2))
            out["limit_note"].append(f"orders of ${amt:g}+")
            out["min_spend"] = max(out.get("min_spend") or 0.0, amt)
        break
    out["not_region"] = sorted(out["not_region"] - regions)
    out["limit_note"] = list(dict.fromkeys(out["limit_note"]))
    return out


# a purchase minimum in fine print: "power card purchase must be $25 or more", "with a $25+ power card purchase",
# "minimum purchase of $15"; group 1 is the thing bought (it must be something the offer's own words name)
_FINE_MIN = (re.compile(r"\b(?P<thing>(?:[a-z][a-z&']*\s){1,3}?)purchases?\s+(?:must be|of)\s+(?:at least\s+)?"
                        r"\$\s?(?P<amt>\d+(?:\.\d\d)?)", re.I),
             re.compile(r"\bminimum\s+(?P<thing>(?:[a-z]+\s){1,2}?)(?:purchase|spend|order)\s+of\s+\$\s?(?P<amt>\d+(?:\.\d\d)?)", re.I),
             re.compile(r"\bwith\s+(?:a|an|any)\s+\$\s?(?P<amt>\d+(?:\.\d\d)?)\s?\+?\s+(?P<thing>(?:[a-z]+\s){1,3}?)purchase\b", re.I))


def with_page_limits(o: dict, text: str | None) -> tuple[dict, dict]:
    """(the offer with the page's limits added to its tags, the limits newly added); an offer's existing limits are
    kept (a rule never lifts one)."""
    lim = page_limits(o, text)
    tags = o.get("tags")
    tags = (json.loads(tags) if isinstance(tags, str) else dict(tags or {})) or {}
    new = {"not_region": [c for c in lim["not_region"] if c not in (tags.get("not_region") or [])],
           "limit_note": [n for n in lim["limit_note"] if n not in (tags.get("limit_note") or [])]}
    if not (new["not_region"] or new["limit_note"]):
        return o, new
    if lim.get("min_spend") and lim["min_spend"] > max([float(x) for x in tags.get("min_spend") or []] or [0.0]):
        tags["min_spend"] = [lim["min_spend"]]          # (the gate the ranker's friction and the sentence read)
        gates = _jl(o.get("gates"))
        if "min_spend" not in gates:
            o = {**o, "gates": _j(sorted(set(gates) | {"min_spend"}))}
    for k in new:
        if new[k]:
            tags[k] = sorted(set(tags.get(k) or []) | set(new[k])) if k == "not_region" else \
                list(dict.fromkeys((tags.get(k) or []) + new[k]))
    return {**o, "tags": _j(tags) if isinstance(o.get("tags"), str) or o.get("tags") is None else tags}, new


def not_served_in(d: dict, state: str | None) -> bool:
    """A chain offer whose own page says it is not valid in this state (tags `not_region`)."""
    t = d.get("tags") if isinstance(d.get("tags"), dict) else {}
    return bool(state) and str(state).upper() in {str(x).upper() for x in (t.get("not_region") or [])}


# ("in here, every day feels like friday": TGI Fridays' slogan is no schedule; both blind readers of the re-run)
_HH_DAILY = re.compile(r"\bdaily\b|\bevery ?day\b(?!\s+(?:feels|is|like|deserves|should|can)\b)|\b7 days\b|\bseven days\b|"
                       r"\ball week\b|\bmon(?:day)?\s?-\s?sun(?:day)?\b", re.I)


def hh_days_unstated(o: dict) -> bool:
    """A happy hour whose page states no days: its single window says 'daily' only because nothing was stored (the
    blind readers: World of Beer's and Kona Grill's rows claimed every day where their pages name no day)."""
    if not is_happy_hour(o):
        return False
    wins = [w for w in _jl(o.get("windows")) if isinstance(w, dict)]
    if len(wins) != 1 or _jl(wins[0].get("days")) or wins[0].get("days_basis") not in (None, "daily"):
        return False
    words = " ".join([str(o.get("title") or ""), str(o.get("terms") or ""),
                      *[str(s.get("quote") or "") for s in _jl(o.get("sources")) if isinstance(s, dict)]])
    return not _HH_DAILY.search(words)


def _hm(t) -> int | None:
    m = re.match(r"^(\d{1,2}):(\d{2})", str(t or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _fmt_hm(m: int | None) -> str | None:
    return None if m is None else f"{(m // 60) % 24:02d}:{m % 60:02d}"


def clip_to_law_hours(d: dict, hours) -> dict | None:
    """(review of PR #52) A happy hour's windows inside the hours a state allows drink discounts ([earliest, latest],
    "HH:MM" or None): "3pm-close" in Ohio (not after 9pm) is served 3-9pm; a window with no end ("close") ends at the
    latest. None when a stated window lies wholly outside them; the row unchanged when its hours are not stated."""
    lo, hi = _hm((hours or [None, None])[0]), _hm((hours or [None, None])[1])
    wins = [dict(w) for w in (d.get("windows") or [{"days": d.get("days"), "start_time": d.get("start_time"),
                                                    "end_time": d.get("end_time")}]) if isinstance(w, dict)]
    out, changed = [], False
    for w in wins:
        s, e = _hm(w.get("start_time")), _hm(w.get("end_time"))
        if s is None and e is None:
            out.append(w)               # hours not stated (a labelled alternative anyway): the law is said
            continue
        e2 = e if e is not None and (s is None or e > s) else None     # past midnight or "close": no clock end
        ns = max(s, lo) if s is not None and lo is not None else s
        ne = hi if hi is not None and (e2 is None or e2 > hi) else e2
        if ns is not None and ne is not None and ne <= ns:
            return None
        if (ns, ne) != (s, e):
            changed = True
            w = {**w, "start_time": _fmt_hm(ns), "end_time": _fmt_hm(ne),
                 "hours_basis": "stated" if ns is not None and ne is not None else w.get("hours_basis")}
        out.append(w)
    if not changed:
        return d
    res = {**d, "start_time": out[0].get("start_time"), "end_time": out[0].get("end_time"), "law_clipped": True}
    if d.get("windows"):
        res["windows"] = out
        res["_wkey"] = tuple((str(x.get("days")), x.get("start_time"), x.get("end_time")) for x in out)
    return res


def law_at_branch(d: dict, venue: dict, default_state: str | None = None) -> dict | None:
    """A chain happy hour attached to a branch, as the state's law there allows it (ontology.happy_hour_law): None when
    every price it states is a drink price the state bars (Utah, North Carolina, Rhode Island, Massachusetts); its food
    prices only, with the law said (`law_note`), when it has both; with the law said as a caveat where the state's rule
    is unclear to us (Alaska, Vermont, Oklahoma). The branch's state: its address, else its point on the state
    outlines, else the asked point's state. A drink-only price cut on some weekdays ("$5 margaritas on Tuesdays",
    "half-price wine Wednesdays") is dropped where the state bars that too (`day_specials`: Utah, Massachusetts). Any
    other row is returned unchanged."""
    from . import ontology, rank
    st = rank.state_of(venue)
    if not st and venue.get("lat") is not None and venue.get("lon") is not None:
        st = ontology.law_state_at(round(float(venue["lat"]), 4), round(float(venue["lon"]), 4))
    st = st or default_state            # (review of PR #52: never read when the branch had a point)
    if str(st or "").upper() not in ontology.DRINK_LAW:
        return d                         # (most branches: no listed state, nothing to read)
    kind = "happy_hour" if is_happy_hour(d) else "day_specials" if drink_day_special(d) else None
    law = ontology.happy_hour_law(st, kind) if kind else None
    if not law:
        return d
    if kind == "day_specials":
        return None if law["rule"] == "banned" else {**d, "law_note": law["say"], "law": law}
    if law["rule"] == "caveat":
        return {**d, "law_note": law["say"], "law": law}
    if law["rule"] == "hours":
        clipped = clip_to_law_hours(d, law["hours"])
        if clipped is not None:
            return {**clipped, "law_note": law["say"], "law": law}
        # (its window lies wholly outside the hours the law allows: as in a banned state, food prices only)
    parts = happy_hour_parts(d)
    food = parts["food"]
    if not (parts["drinks"] or parts["drink_words"]):
        return d                        # a food-only happy hour ("$7 bang bang shrimp social hour")
    if not food:
        # only drink prices, or food named in its words with no price we could serve alone ("$5 happy hour on
        # cocktails, beers, wines and bites"): not served in this state
        return None
    title = "Happy hour food: " + ", ".join(
        f"{i.get('name')}" + (f" ${float(i['price']):g}" if isinstance(i.get("price"), (int, float)) else "")
        for i in food[:4])
    return {**d, "title": title, "items": json.dumps(food) if isinstance(d.get("items"), str) else food,
            "price": next((i.get("price") for i in food if isinstance(i.get("price"), (int, float))), None),
            "law_note": law["say"], "law": law, "title_raw": d.get("title")}


# ------------------------------------------------------------------------------------------- the ask-time join
UNCERTAIN_LABEL = "Not confirmed on the chain's own page recently; check before you go"     # with ATLAS_PLAIN_WORDING=0 only


def email_source(o: dict) -> dict | None:
    """(2026-12-15, atlas/chain_email.py) The newest marketing-email source of an offer none of whose sources is the
    chain's page or release, else None."""
    src = [s for s in _jl(o.get("sources")) if isinstance(s, dict)]
    if any(s.get("kind") in ("brand_site", "press") for s in src):
        return None
    em = [s for s in src if s.get("kind") == "email"]
    return max(em, key=lambda s: str(s.get("source_date") or "")) if em else None


def _long_date(iso: str | None) -> str | None:
    try:
        x = datetime.strptime(str(iso or "")[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return f"{x.strftime('%b')} {x.day}, {x.year}"


def email_label(o: dict, src: dict) -> str:
    """"From <Chain>'s marketing email of Dec 15, 2026; check the chain's app or site before you go; ends Dec 31,
    2026" (the end only when the email states one)."""
    bk = o.get("brand_key")
    info = verify.brand_info(bk)
    name = (info.get("name") if info.get("known") else None) or \
        (seed_chains().get(verify.alias_key(bk)) or {}).get("name") if bk else None
    name = name or str(bk or "the chain").title()
    when = _long_date(src.get("source_date"))
    out = f"From {name}'s marketing email{' of ' + when if when else ''}; check the chain's app or site before you go"
    end = _long_date(o.get("valid_to"))
    return f"{out}; ends {end}" if end else out


def spend_note(o: dict) -> str | None:
    """(2026-11-23) "needs a $25+ power card purchase": a purchase minimum on a chain offer, from the hand-read terms
    (ontology.json chain_offer_terms `condition`) or the page's fine print (tags limit_note, page_limits); None when
    the title already states the amount."""
    e = release_terms(o.get("brand_key"), o.get("title"))
    tags = o.get("tags")
    tags = (json.loads(tags) if isinstance(tags, str) else tags) or {}
    note = (e or {}).get("condition") or next((str(n) for n in tags.get("limit_note") or [] if str(n).startswith("needs a $")), None)
    if not note:
        return None
    m = re.search(r"\$(\d+(?:\.\d\d)?)", note)
    if m and re.search(rf"\${re.escape(m.group(1))}(?!\d)", str(o.get("title") or "")):
        return None
    return note


def price_at_branch(o: dict, venue: dict | None) -> dict | None:
    """(2026-11-23 panel baseline: Dave & Buster's Times Square entree is $9.99, not the $4.99 its other branches
    charge) the hand-read terms' branch exception that holds at this venue ({"where": regex on the branch's name,
    website and address, "box": [south, west, north, east], "price", "title"}), else None."""
    e = release_terms(o.get("brand_key"), o.get("title"))
    if not e or not venue:
        return None
    text = " ".join(str(venue.get(k) or "") for k in ("name", "website", "addr")).lower()
    lat, lon = venue.get("lat"), venue.get("lon")
    for x in e.get("price_at") or []:
        if x.get("where") and re.search(x["where"], text, re.I):
            return x
        b = x.get("box")
        if b and lat is not None and lon is not None and b[0] <= lat <= b[2] and b[1] <= lon <= b[3]:
            return x
    return None


def as_deal(o: dict) -> dict:
    """A chain_offer row as the brand-deal row the ranker reads (phase 1b), with its own tags, evidence, windows and
    dish links (search reads nothing of the `deals` row of the same id). A limited-time offer carries the
    `time_limited` basis, so a "$4 breakfast meal ... limited time" is a deal, never an "everyday combo"; a standing
    value menu is everyday value. Participating locations is a caveat, not a gate the person must meet. An uncertain
    offer reads as a report (trust 'reported': never a row of `deals`, never the lead) with its own label."""
    w = _win(o)
    if not o.get("offer_kind") and offer_kind_of(o) == "happy_hour":
        o = {**o, "offer_kind": "happy_hour"}      # (a row typed before 'happy_hour' existed)
    if hh_days_unstated(o):
        o = {**o, "windows": _j([{**x, "days_basis": "unstated"} for x in _jl(o.get("windows")) if isinstance(x, dict)])}
    tags ={k: list(v) for k, v in (json.loads(o.get("tags") or "{}") or {}).items()}
    basis = [b for b in tags.get("basis", []) if not (o.get("offer_kind") == "lto" and b in ("standing_value_menu",
                                                                                          "everyday_value"))]
    basis += [b for b in (["time_limited"] if o.get("offer_kind") == "lto" else ["standing_value_menu"]
                          if o.get("offer_kind") == "standing" else []) if b not in basis]
    caveat = [c for c in tags.get("caveat", []) if c != "participating_locations"] + \
        (["participating_locations"] if o.get("participating") else [])
    tags.update(gate=_jl(o.get("gates")), daypart=dayparts_of(o) or _jl(o.get("dayparts")), audience=_jl(o.get("audience")),
                category=_jl(o.get("categories")), country=["us"], basis=basis, caveat=caveat)
    wins = [x for x in _jl(o.get("windows")) if isinstance(x, dict)]
    # (2026-12-06, chain-fixes2) a breakfast meal the job read under its page's breakfast heading (or named one): its
    # window is breakfast (the ranker's daypart), `when` says "breakfast hours", served as a day_part condition
    from . import chain_fixes
    mp = chain_fixes.meal_period(o)
    if not mp:
        tags.pop("meal_period", None)       # (review) ATLAS_CHAIN_FIXES=0: a stored meal period is not read either
    if mp:
        tags["daypart"] = [mp]
        tags["meal_period"] = [mp]
        wins = [{**(wins[0] if wins else {}), "hours_basis": "meal_period"}] + wins[1:]
    uncertain = o.get("status") == "uncertain"
    # (2026-11-23) a purchase minimum the page's fine print states (page_limits) is part of the terms as served
    terms = o.get("terms")
    need = spend_note(o)
    if need and need.lower() not in str(terms or "").lower():
        terms = f"{str(terms).rstrip('. ')}; {need}" if terms else need
    d = {"deal_id": o["offer_id"], "scope": "brand", "brand_key": o["brand_key"], "title": o["title"],
         "summary": terms, "price": o.get("price"), "items": o.get("items"), "valid_from": o.get("valid_from"),
         "valid_to": o.get("valid_to"), "days": _days(o) or None, "start_time": w.get("start_time"),
         "end_time": w.get("end_time"), "regions": o.get("regions"), "channel": o.get("channel"),
         "deal_type": "happy_hour" if o.get("offer_kind") == "happy_hour" else
         o.get("deal_type") or ("value_menu" if o.get("offer_kind") == "standing" else "bundle"),
         "code": o.get("code"), "regular_price": o.get("regular_price"), "savings_abs": o.get("savings_abs"),
         "savings_pct": o.get("savings_pct"), "country": "US",
         # (2026-11-20) who it feeds, typed by rule (serves_of; a row written before the column: read now)
         **({"serves": o.get("serves"), "min_qty": o.get("min_qty")} if o.get("serves") else
            _serves_memo(o.get("title"), o.get("terms"), o.get("items") if isinstance(o.get("items"), str) else _j(o.get("items")))),
         "trust": "confirmed" if not (uncertain or o.get("confidence") == "low") else "corroborated" if len(
             {urlparse(x.get("url") or "").netloc for x in _jl(o.get("sources")) if isinstance(x, dict)}) > 1
             else "reported", "status": "active",
         "last_checked": o.get("checked_at"), "first_seen": o.get("first_seen"),
         "last_confirmed": o.get("checked_at") if o.get("confidence") == "high" else None, "tags": tags,
         "evidence": [{"url": x.get("url"), "host": urlparse(x.get("url") or "").netloc, "kind": x.get("kind"),
                       "quote": x.get("quote"), "source_date": x.get("source_date"),
                       "page_confirmed": x.get("page_confirmed"), "checked_at": x.get("checked_at")}
                      for x in _jl(o.get("sources")) if isinstance(x, dict)],
         "offer": o}
    if d["price"] is None:
        # (2026-12-10) a menu at a price ceiling ("Under $3 menu", items unpriced) is served at its ceiling
        cap = chain_fixes.ceiling_price(o)
        if cap is not None:
            d.update(price=cap, price_basis="ceiling", price_label=f"under ${cap:g}")
    if uncertain and not _plain.on():      # plain: search.trust_label names the source and the day it was checked. `uncertain`
        d["trust_label"] = UNCERTAIN_LABEL  # mostly means our review is pending, not that the page dropped the offer
    news = news_source(o)
    if news:
        # (2026-12-10) an offer known from one reputable report: served as that report says, linked and labelled
        d["trust"] = "reported"
        d["trust_label"] = NEWS_LABEL.format(host=urlparse(news.get("url") or "").netloc.removeprefix("www."),
                                             date=news.get("source_date") or "undated")
        d["source_url"] = news.get("url")
    em = email_source(o)
    if em:
        d["trust_label"] = email_label(o, em)
    lab = hh_label(d)
    if lab:
        d["hh_alt"] = lab                # served among the labelled alternatives, never as the answer (search)
    if len(wins) > 1 or (wins and (wins[0].get("hours_basis") or wins[0].get("days_basis"))):
        # (review of PR #38) one typed window too: its bases ("all day", days stated) are what `when` says; without
        # them flag-on dropped "all day" from 14 of 186 chain rows the flag-off path served with it
        d["windows"] = [{**x, "days": _jl(x.get("days")) if isinstance(x.get("days"), str) else x.get("days")}
                        for x in wins]
        d["_wkey"] = tuple((str(x["days"]), x.get("start_time"), x.get("end_time")) for x in d["windows"])
    if _jl(o.get("dishes")):
        d["dishes"] = _jl(o.get("dishes"))
    if mp:
        d["chain_conditions"] = [chain_fixes.condition(mp)]
    return d


def dead_sources(con, offers: list[dict]) -> set[str]:
    """(2026-12-22) offer_ids whose every own page answers 404 / 410 now (refresh.DEAD_READS reads or more) and which
    nothing has confirmed for refresh.DEAD_H: the rule of venue rows (doubt.doubts `dead_page`). A hold at serving, never
    an end: a page that answers again, or a live page the brand job cites, lifts it."""
    from .refresh import DEAD_H, DEAD_READS
    own = {}
    for o in offers:
        us = [s.get("url") for s in _jl(o.get("sources")) if isinstance(s, dict) and s.get("kind") in OWN_SOURCE_KINDS]
        if us and _age_days(o.get("checked_at")) * 24 >= DEAD_H:
            own[o["offer_id"]] = us
    urls = sorted({u for us in own.values() for u in us if u})
    dead: set = set()
    for i in range(0, len(urls), 400):
        chunk = urls[i:i + 400]
        try:
            dead |= {r[0] for r in con.execute(
                f"SELECT url FROM page_watch WHERE outcome='failed' AND status IN (404, 410) AND checks >= ? AND url IN "
                f"({','.join('?' * len(chunk))})", [DEAD_READS, *chunk])}
        except Exception:  # noqa: BLE001 - a store without the table: nothing is known to be dead
            return set()
    return {oid for oid, us in own.items() if all(u in dead for u in us)}


def unsafe_text(o: dict) -> bool:
    """(2026-12-23) as tiers.unsafe_text, for a chain offer: neither stored as servable nor served."""
    from .. import safety
    return bool(safety.unsafe(o.get("title"), o.get("terms"), o.get("items"), o.get("sources")))


def served(con, brand_keys, with_holds: bool = True) -> list[dict]:
    """The read path for chain offers (always, since 2026-11-23; ATLAS_CHAIN_TABLE is no longer read): every active or uncertain offer of these chains as the
    ranker's brand-deal row (as_deal). Excluded, ended and rejected offers are never served. (2026-11-27, after #78)
    Nor is an offer that disagrees with its brand row (disagrees(): the row expired, or only third parties say so),
    unless the owner decided it (owner_locked): agree_with_deals ends those, this keeps them out meanwhile.
    (2026-12-09, plan PR 22) Reads chain_offer only: the brand row's status and read date are typed columns of the
    offer (brand_row_status / brand_row_checked), kept by triggers on `deals`."""
    keys, out = list(brand_keys), []
    locked = None
    # (2026-12-06, chain_repair) an offer the store-only job holds (a duplicate, one restaurant's page, a city-list
    # region) is not served; ATLAS_CHAIN_HOLDS=0 serves them again
    from . import chain_repair
    hold = chain_repair.held(con) if with_holds else {}
    rows = []
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        # (2026-12-09, graph plan PR 22) the brand-scope rows of `deals` are not read here any more: the chain table
        # is the offer's one record. Its own status already carries what the brand row says (agree_with_deals ends an
        # offer whose brand row expired: the morning prelude, chain-review and expire_brand_stale run it); what is
        # left to judge on the offer itself is a source list with none of the chain's own pages (third_party_only),
        # and the brand row's status and read date, copied onto the offer by triggers (store.BRAND_ROW_TRIGGERS), so
        # an offer whose row expired is kept out until agree_with_deals ends it, exactly as the join did.
        rows += [dict(r) for r in con.execute(
            f"SELECT c.* FROM chain_offer c WHERE c.status IN ('active','uncertain') AND c.brand_key IN "
            f"({','.join('?' * len(chunk))})", chunk)]
    dead = dead_sources(con, rows) if with_holds else set()
    for o in rows:
        if o["offer_id"] in hold or unsafe_text(o):
            continue
        if o["offer_id"] in dead or disagrees(o, o.get("brand_row_status"), o.get("brand_row_checked")):
            locked = owner_locked(con) if locked is None else locked
            if o["offer_id"] not in locked:
                continue
        out.append(as_deal(o))
    return out


# (2026-11-27, after #78) the chain table and the `deals` table must agree. KFC's "Go Buckets from $3.49"
# (e5eea7f8789f2e0d: sources a news release on finviz.com and an nrn.com editorial) was expired in `deals` by
# expire_brand_stale's third_party_rule and still served from chain_offer (status uncertain): that rule never reached
# the chain table, and recheck reads only `brand_site` sources, so nothing ended it.
# (2026-12-15) and the chain's own marketing email to our business inbox (atlas/chain_email.py; kind 'email')
OWN_SOURCE_KINDS = ("brand_site", "press", "email")  # the chain's own page, newsroom release or marketing email


def third_party_only(o: dict, today: str | None = None) -> bool:
    """No source of the offer is the chain's own (a `brand_site` page or a `press` release): news, editorial, deal
    sites, `other`; and (2026-12-10, owner direction) none is a current reputable report (news_source): one dated
    report from a reputable outlet stands for a chain whose site shows us nothing (its brand row was stored only
    so: verify.trust_of), until the offer's stated end or verify.SINGLE_REPORT_DAYS after the report. An offer with
    no sources at all is not judged here. Pure but for the date (today: default the UTC date)."""
    src = [s for s in _jl(o.get("sources")) if isinstance(s, dict)]
    return bool(src) and not any(s.get("kind") in OWN_SOURCE_KINDS for s in src) and not news_source(o, today)


def news_source(o: dict, today: str | None = None) -> dict | None:
    """The offer's current reputable report (verify.single_report_current) when no source is the chain's own, else
    None."""
    src = [s for s in _jl(o.get("sources")) if isinstance(s, dict)]
    if not src or any(s.get("kind") in OWN_SOURCE_KINDS for s in src):
        return None
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return next((s for s in src if verify.single_report_current(s, today, o.get("valid_to"))), None)


NEWS_LABEL = "From a news report ({host}, {date}); the chain's own site does not show its offers to us"


def disagrees(o: dict, deal_status: str | None, deal_checked: str | None = None) -> str | None:
    """Why a servable chain offer must not be served by the `deals` table's word: 'deal_expired' (the brand row it was
    made from is expired: past its end, a stale release, the third-party rule ...) or 'third_party_only'; None when
    they agree. An expired brand row does not count against an offer the chain's own page (or release) confirmed
    after that row was last written (deal_checked: the row's last_checked, which the expiry sets): the chain table's
    newer read wins. A `rejected` brand row is not a reason here (the chain review may have approved the offer on its
    own page since). Pure."""
    if deal_status == "expired":
        own_later = deal_checked and any(
            isinstance(x, dict) and x.get("kind") in OWN_SOURCE_KINDS and x.get("page_confirmed") and
            str(x.get("checked_at") or "") > str(deal_checked) for x in _jl(o.get("sources")))
        if not own_later:
            return "deal_expired"
    if third_party_only(o):
        return "third_party_only"
    return None


def agree_with_deals(con, dry_run: bool = False) -> dict:
    """End every servable chain offer that disagrees() with the `deals` table (never one the owner decided): status
    'ended', logged in chain_offer_change (kind 'end', proposed_by 'rules', the rule and the brand row's reason).
    Store only, idempotent; the caller commits. Returns {checked, ended, by_rule, ids, owner_kept}."""
    locked = owner_locked(con)
    out = {"checked": 0, "ended": 0, "by_rule": {}, "ids": [], "owner_kept": 0}
    for r in con.execute("SELECT c.*, d.status AS _deal_status, d.last_checked AS _deal_checked, (SELECT v FROM meta "
                         "WHERE k='rej:' || c.from_deal) AS _why FROM chain_offer c LEFT JOIN deals d ON d.deal_id=c.from_deal WHERE c.status IN "
                         "('active','uncertain')").fetchall():
        o = dict(r)
        out["checked"] += 1
        why = disagrees(o, o.get("_deal_status"), o.get("_deal_checked"))
        if not why:
            continue
        if o["offer_id"] in locked:
            out["owner_kept"] += 1
            continue
        out["ended"] += 1
        out["by_rule"][why] = out["by_rule"].get(why, 0) + 1
        out["ids"].append(o["offer_id"])
        if dry_run:
            continue
        rule = why + (f": deals row {o['from_deal']} expired ({o['_why']})" if why == "deal_expired" and o.get("_why")
                      else f": deals row {o['from_deal']} expired" if why == "deal_expired"
                      else ": no source is the chain's own page or release")
        con.execute("UPDATE chain_offer SET status='ended', updated_at=? WHERE offer_id=?", (store.now_iso(), o["offer_id"]))
        log_change(con, o["offer_id"], o["brand_key"], "end", {"status": o["status"]}, {"status": "ended"}, "rules",
                   None, rule, "auto_applied", "rules")
    return out


# ---- a branch's venue-level copy of a chain offer (2026-11-23, panel 57) ----
# Near Times Square a venue row read off Dave & Buster's national Thanksgiving page ("$4.99 entrée with a $25+ power
# card purchase", times not confirmed) led the answer, while the chain table's row for the same offer, with its
# branch-specific price ("$9.99 entrée at this branch (Times Square)"), sat at row 4. The chain table is the authority
# for the chain's own pages: its rows carry the hand-read terms, the gates, the regions, the per-branch prices and the
# owner's overrides. A venue row at a branch of that chain whose every cited page is on the chain's own site (not the
# branch's own page) and whose words are the same offer as one of the chain's offers is that offer's copy: it is not
# served, whatever the chain row's status (an ended, excluded or rejected chain offer is not served through its copy
# either). A venue row the chain table has no match for (the table missed it) is served as before, and so is a row the
# branch's own page states with its own price or hours.
_COPY_STOP = {
    "the", "a", "an", "and", "of", "at", "on", "for", "with", "all", "our", "your", "to", "in", "off", "every", "or",
    "plus", "only", "get", "any", "from", "per", "each", "is", "are", "day", "days", "daily", "special", "specials",
    "deal", "deals", "select", "happy", "hour", "hours", "dine", "participating", "location", "locations", "limited",
    "time", "this", "that", "just", "now", "up", "one", "two", "it", "you", "when", "after", "before", "until", "pm",
    "am", "close", "open", "store", "stores", "restaurant", "restaurants", "price", "priced", "starting", "valid",
    "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday", "weekday", "weekdays", "weekend", "weekends", "including", "like",
    "more", "most", "new", "great", "favorite", "favorites", "fan", "choose", "pick", "item", "items"}
_COPY_PRICE = re.compile(r"[$£€]\s?(\d{1,4}(?:[.,]\d\d)?)")
_COPY_WORD = re.compile(r"[a-z][a-z'’]+")
_BRANCH_PATH = re.compile(r"/(?:locations?|stores?|restaurants?|branch(?:es)?|store-locator|find-a-[a-z-]+)/[^/]+",
                          re.I)
_COPY_INDEX: dict = {"key": None, "by_brand": {}}


def _url_key(u: str | None) -> tuple[str, str]:
    """(host, host + path) of a URL, lower case, no www., no trailing slash, no query: how two citations of one page
    are compared."""
    try:
        p = urlparse((u or "").strip().lower())
        h = p.hostname or ""
    except ValueError:
        return "", ""
    h = h[4:] if h.startswith("www.") else h
    return h, h + (p.path or "").rstrip("/")


def _copy_words(s: str | None) -> set[str]:
    out = set()
    for w in _COPY_WORD.findall(str(s or "").lower().replace("’", "'")):
        w = w.strip("'")
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if len(w) >= 3 and w not in _COPY_STOP:
            out.add(w)
    return out


def _copy_prices(s: str | None) -> list[str]:
    return [f"{float(p.replace(',', '.')):g}" for p in _COPY_PRICE.findall(str(s or ""))]


def _copy_days(v) -> set[int] | None:
    d = _jl(v) if isinstance(v, str) else (v or [])
    d = {i for i in d if isinstance(i, int) and 0 <= i < 7}
    return d if d and len(d) < 7 else None


def copy_index(con) -> dict:
    """{brand_key: {"hosts": {host}, "offers": [{offer_id, status, title, urls, prices, words, days}]}} over every
    chain offer (any status), rebuilt when the table changes (its row count or latest update or check)."""
    from . import chain_repair
    # (2026-12-06, review of #149) a held chain offer (chain_repair) is not served, so it never stands in for the
    # branch's own row of the same offer either
    held = chain_repair.held(con)
    key = (str(store.DB),) + tuple(con.execute("SELECT COUNT(*), MAX(updated_at), MAX(checked_at) FROM chain_offer").fetchone()) \
        + (tuple(sorted(held)),)
    def fill():
        _COPY_INDEX.update(key=key, by_brand=_copy_index(con, held))
    read_once(_COPY_INDEX, lambda: _COPY_INDEX["key"] == key, lambda: (_COPY_INDEX["key"] or ("",))[0] == key[0], fill)
    return _COPY_INDEX["by_brand"]


def _copy_index(con, held) -> dict:
    by: dict = {}
    for r in con.execute("SELECT offer_id, brand_key, status, title, terms, items, sources, windows FROM chain_offer"):
        if r["offer_id"] in held:
            continue
        b = by.setdefault(r["brand_key"], {"hosts": set(), "offers": []})
        urls = set()
        for s in _jl(r["sources"]):
            h, k = _url_key(s.get("url") if isinstance(s, dict) else None)
            if h:
                b["hosts"].add(h)
                urls.add(k)
        items = [i for i in _jl(r["items"]) if isinstance(i, dict)]
        w = (_jl(r["windows"]) or [{}])[0]
        b["offers"].append({
            "offer_id": r["offer_id"], "status": r["status"], "title": r["title"], "urls": urls,
            "prices": set(_copy_prices(f"{r['title']} {r['terms'] or ''}")) |
                      {f"{float(i['price']):g}" for i in items if isinstance(i.get("price"), (int, float))},
            "words": _copy_words(r["title"] + " " + " ".join(str(i.get("name") or "") for i in items)),
            "days": _copy_days(w.get("days") if isinstance(w, dict) else None),
            "start": (w.get("start_time") if isinstance(w, dict) else None) or None})
    return by


def _branch_page(url_key: str, venue: dict) -> bool:
    """The branch's own page: the venue's website, or a store-locator path (/locations/<store>, /stores/<store>)."""
    _h, site = _url_key(venue.get("website"))
    if site and url_key == site and "/" in site:
        return True
    return "/" in url_key and bool(_BRANCH_PATH.search(url_key[url_key.find("/"):]))


def chain_copy(d: dict, venue: dict, chain_key: str | None, index: dict) -> dict | None:
    """The chain offer a branch's venue-level row copies, or None (see the note above). `d`: a venue deal with its
    `evidence`; chain_key: the chain the venue is a branch of (is_branch). Pure given the index.
    Same offer: on a page the chain offer cites, a shared price and a shared word, or two shared words; on another
    page of the chain's site, the row's first price among the offer's and two shared words (one when both state the
    same weekdays). A row the branch's own page also states (the venue's website, a /locations/<store> path) is held
    to the second test, and is kept when it gives hours the chain row lacks or the chain row is rejected or ended (a
    branch page can carry the branch's own prices and hours). Stated weekdays that do not overlap are never the same offer."""
    if not chain_key or d.get("scope") != "venue":
        return None
    b = index.get(chain_key)
    ev = [e for e in d.get("evidence") or [] if e.get("url")]
    if not b or not ev:
        return None
    keys = [_url_key(e["url"]) for e in ev]
    if any(h not in b["hosts"] for h, _k in keys):
        return None                                  # a page off the chain's site (the bar's own, a third party)
    srcs = set().union(*(o["urls"] for o in b["offers"]))
    branch = any(_branch_page(k, venue) and k not in srcs for _h, k in keys)
    vp, vw, vd = _copy_prices(d.get("title")), _copy_words(d.get("title")), _copy_days(d.get("days"))
    best, score = None, 0
    for o in b["offers"]:
        if vd and o["days"] and not (vd & o["days"]):
            continue
        if branch and (d.get("start_time") and not o["start"] or o["status"] in ("rejected", "ended")):
            continue                                 # the branch's own page gives hours the chain row lacks, or states
            #                                          an offer the chain table turned down as a national claim
        shared = vw & o["words"]
        same_page = not branch and any(k in o["urls"] for _h, k in keys)
        price = bool(vp) and vp[0] in o["prices"]
        if same_page:
            ok = bool(set(vp) & o["prices"] and shared) or len(shared) >= 2
        else:
            ok = price and (len(shared) >= 2 or bool(shared) and vd == o["days"])
        if not ok:
            continue
        s = len(shared) + 2 * price + 2 * same_page
        if s > score:
            best, score = o, s
    return best


# ---- a chain venue whose store page is another branch's (2026-11-23, panel 57; review of #56 fresh ask r56-002) ----
# A Papa John's pin at "8015 5th Avenue" (Brooklyn) carried the store page .../brooklyn/5804-5th-ave, the page of the
# Papa John's mapped at 5804 5th Avenue, 1.9 km away; the chain's store list has no 8015. Its chain offers led a group
# ask "6 min walk" from a store that is not there. From stored data only: a chain venue whose website is a store page
# whose address (the house number in its last path segment) is another venue of the same chain's address, while its own
# is another number and it lies more than GHOST_M away from that venue, is a ghost of that store (a closed or moved
# store, or a second pin): it is not served as a branch of the chain. Nearer pairs (same block, same mall: Dunkin' and
# its Baskin-Robbins counter) and pages no other venue holds are left alone (the house numbers in those disagree by a
# door or two far more often than not: 528 such venues on the live copy).
GHOST_M = 400
SAME_PLACE_M = 150
_SLUG_NUM = re.compile(r"/(\d+[a-z]?)-[a-z0-9]", re.I)
_ADDR_NUM = re.compile(r"^\s*(\d+[a-z]?)\b", re.I)
_GHOSTS: dict = {"key": None, "ids": {}}


def _unlisted_fsq(con) -> dict[str, dict]:
    """(2026-12-22) The chain venues known only from Foursquare whose website is the chain's general one ("subway.com"):
    of 11 read against the chains' own store lists, 9 had closed. No page names the branch and no other map holds it (a
    venue of the chain from another source within SAME_PLACE_M), so the chain's offers are not served there."""
    out, doms = {}, {}
    rows = con.execute("SELECT venue_id, name, brand_key, website, lat, lon FROM venues WHERE source='fsq' AND brand_key != ''").fetchall()
    shared = Counter((r["brand_key"], _url_key(r["website"])[1]) for r in rows)
    for r in rows:
        bk = is_branch(dict(r))
        if not bk:
            continue
        if bk not in doms:
            doms[bk] = set(verify.brand_info(bk)["domains"])
        host, page = _url_key(r["website"])
        # its home page, or a short address three of its places share ("/en-us"); "/oakland-ca" and "oakland.<chain>"
        # name a branch, as a longer path or a number does
        general = page in doms[bk] or (verify.reg_domain(host) in doms[bk] and page.count("/") <= 1 and
                                       shared[(r["brand_key"], page)] >= 3)
        if page and (not general or re.search(r"\d", r["website"].lower().partition(host)[2])):
            continue
        dlat = SAME_PLACE_M / 111_000
        if any(is_branch(dict(o)) == bk and store.haversine_m(r["lat"], r["lon"], o["lat"], o["lon"]) <= SAME_PLACE_M
               for o in con.execute("SELECT name, brand_key, lat, lon FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                                    "AND source != 'fsq' AND brand_key != ''",
                                    (r["lat"] - dlat, r["lat"] + dlat, r["lon"] - 3 * dlat, r["lon"] + 3 * dlat))):
            continue
        out[r["venue_id"]] = {"page": r["website"], "peer": None, "peer_addr": None, "m": None}
    return out


def ghost_branches(con) -> dict[str, dict]:
    """{venue_id: {"page", "peer", "peer_addr", "m"}} of the chain venues the chain's offers are not served at: ghosts of
    another branch's store page (see the note above), and those of _unlisted_fsq and chain_lists.marks (peer None). Rebuilt when the venues table grows (its largest rowid) or the marks change."""
    key = (str(store.DB), con.execute("SELECT MAX(rowid) FROM venues").fetchone()[0],
           *con.execute("SELECT COUNT(*), MAX(at) FROM venue_facts WHERE field='chain_list'").fetchone())
    def fill():
        _GHOSTS.update(key=key, ids=_ghosts(con))
    read_once(_GHOSTS, lambda: _GHOSTS["key"] == key, lambda: (_GHOSTS["key"] or ("",))[0] == key[0], fill)
    return _GHOSTS["ids"]


def _ghosts(con) -> dict[str, dict]:
    by: dict = {}
    for r in con.execute("SELECT venue_id, brand_key, addr, website, lat, lon FROM venues WHERE brand_key IS NOT NULL "
                         "AND brand_key != '' AND website LIKE '%/%-%'"):
        _h, k = _url_key(r["website"])
        m = _SLUG_NUM.search(k[k.find("/"):]) if "/" in k else None
        if m:
            by.setdefault((r["brand_key"], k), (m.group(1).lower(), []))[1].append(dict(r))
    from . import chain_lists
    out = _unlisted_fsq(con)
    out.update({i: {"page": u, "peer": None, "peer_addr": None, "m": None} for i, u in chain_lists.marks(con).items()})
    for (_bk, k), (want, vs) in by.items():
        if len(vs) < 2:
            continue
        nums = {v["venue_id"]: (_ADDR_NUM.match(v["addr"] or "") or [None, None])[1] for v in vs}
        peers = [v for v in vs if (nums[v["venue_id"]] or "").lower() == want]
        for v in vs:
            n = (nums[v["venue_id"]] or "").lower()
            if not n or n == want or not peers:
                continue
            p = min(peers, key=lambda x: store.haversine_m(v["lat"], v["lon"], x["lat"], x["lon"]))
            m_ = store.haversine_m(v["lat"], v["lon"], p["lat"], p["lon"])
            if m_ > GHOST_M:
                out[v["venue_id"]] = {"page": k, "peer": p["venue_id"], "peer_addr": p["addr"], "m": round(m_)}
    return out


def chain_copies(con, deals: list[dict]) -> dict[str, dict]:
    """{deal_id: chain offer} for the venue rows of `deals` (each with its `venue`, which carries `branch_of`, and its
    `evidence`) that copy an offer of their chain: search drops these from the answer."""
    rows = [d for d in deals if d.get("scope") == "venue" and (d.get("venue") or {}).get("branch_of")]
    if not rows:
        return {}
    index = copy_index(con)
    out = {}
    for d in rows:
        o = chain_copy(d, d["venue"], d["venue"]["branch_of"], index)
        if o is not None:
            out[d["deal_id"]] = o
    return out
