"""The one setting of the MCP address /mcp/chatgpt-directory (docs/DECISIONS.md "The ChatGPT directory address").

Same server, store and release as every other address. serve.Harden sets ON for a request to that path, and only that:
    search.read_graph drops the rows of the chains marked in the per-brand read policy (a chain with
    written consent stays), offers that sell tobacco, and every offer without a stored `only_alcohol` = no (OpenAI: suitable
    for ages 13 to 17; `jobs only-alcohol`);
    mcp_server lists and runs deals_near and locate only, without coordinates, person filters or `trace`;
    no hit line, request-log row, demand row or client code is written: one daily total.
"""
from __future__ import annotations

import contextvars
import functools
import re

TAG = "chatgpt-directory"
TOOLS = ("deals_near", "locate")
ON: contextvars.ContextVar[bool] = contextvars.ContextVar("directory", default=False)
_UNCUT: contextvars.ContextVar[bool] = contextvars.ContextVar("directory_uncut", default=False)   # deals_near's second read


def matches(path: str) -> bool:
    from . import growth
    return growth.mcp_path_tag(path) == TAG


# ---------------------------------------------------------------- chains marked in the per-brand read policy
@functools.lru_cache(maxsize=1)
def _names() -> dict:
    """{alias_key(any name the registry or seed list has for the chain): its brand key} for every marked chain."""
    from .atlas import chain_offers, verify
    keys = set(verify.policy_chains())
    out = {a: verify.alias_key(k) for a, k in verify.brand_aliases().items() if verify.alias_key(k) in keys}
    by_key = {verify.alias_key(k): k for k in [*verify.policy_domains().values(), *verify.policy_chains()]}
    for key in keys:
        for name in (key, *verify.brand_names(by_key.get(key)), *chain_offers.chain_names(by_key.get(key))):
            out[verify.alias_key(name)] = key
    return out


def chain_of(brand: str | None) -> str | None:
    """The marked chain a brand key or place name is (None: not one, or it consented in writing)."""
    from .atlas import brand_policy, verify
    for part in str(brand or "").split(";"):          # (the map joins two brands of one place with ";")
        key = _names().get(verify.alias_key(part))
        if key and brand_policy.policy(key) != "consented":
            return key
    return None


def _site_chain(url: str | None) -> str | None:
    from .atlas import verify
    if not url:
        return None
    kept = verify.archived(url)
    host = verify.host_of(kept[1] if kept else url)
    return chain_of(verify.policy_domains().get(verify.reg_domain(host))) if host else None


def _venue_marked(v: dict) -> bool:
    return bool(chain_of(v.get("brand_key")) or chain_of(v.get("branch_of")) or chain_of(v.get("name"))
                or _site_chain(v.get("website")))


def _deal_marked(d: dict) -> bool:
    return bool(_venue_marked(d.get("venue") or {}) or chain_of(d.get("brand_key")) or chain_of(d.get("brand"))
                or any(_site_chain(u) for u in [d.get("url"), *(e.get("url") for e in d.get("evidence") or [])]))


# ---------------------------------------------------------------- tobacco, and offers for alcohol only
# hookah, cigars, vapes (OpenAI 5.2); not the pastry "shrimp cigars", "Cigar City" beer or "tobacco onions"
_TOBACCO = re.compile(r"\b(?:hookahs?|shisha|nicotine|cigarettes?|vap(?:es?|ing)|tobacco(?! (?:onions?|road|not included))|"
                      r"(?<!shrimp )(?<!chinese )(?<!impossible )(?<!spanakopita )cigars?(?! city))\b", re.I)

def sells_tobacco(d: dict) -> bool:
    return bool(_TOBACCO.search(" | ".join(str(d.get(k) or "") for k in ("title", "items", "summary"))))


def _not_alcohol(deals: list[dict]) -> list[dict]:
    """The deals whose stored answer is `no` (jobs only-alcohol): yes, unknown and not asked yet are all left out. A menu
    item (its builder leaves drinks out) and a slice price read off a shop's name are built per request: food."""
    from .atlas import store
    con, ids, no = store.connect(), [d["deal_id"] for d in deals], set()
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        no.update(r[0] for r in con.execute(f"SELECT deal_id FROM tags WHERE dim=? AND value='no' AND deal_id IN "
                                            f"({','.join('?' * len(chunk))})", (store.ALCOHOL_DIM, *chunk)))
    return [d for d in deals if d["deal_id"] in no or d.get("menu_kind") == "menu_item" or d.get("name_row")]


def rows(venues: list[dict], deals: list[dict]) -> tuple[list[dict], list[dict]]:
    """What a read of the store gives this address (before any ranking, so a page stays full)."""
    if _UNCUT.get():
        return venues, deals
    return ([v for v in venues if not _venue_marked(v)],
            _not_alcohol([d for d in deals if not _deal_marked(d) and not sells_tobacco(d)]))


# ---------------------------------------------------------------- answers
def _named(out: dict) -> tuple[str | None, int]:
    """(the venue or chain the answer matched, how many of its own offers it has)."""
    m = out.get("match") or {}
    return (m.get("venue"), m.get("deals") or 0) if m.get("venue") else (m.get("brand"), m.get("offers") or 0)


def _unavailable(kind: str, name: str, out: dict, others: list) -> dict:
    """The answer for a venue or chain whose offers are left out here: words that do not say it has none, and not why."""
    from . import public as V
    say = (f"{name} offers are not available here. That does not mean {name} has none: check its own app or website."
           + (" Listed under `also`: offers at other places nearby." if others else ""))
    return {"say": say, "match": {kind: name, "offers_available_here": False},
            **({"also": V._others(others, f"not {name}: a nearby alternative")} if others else {}),
            **{k: out[k] for k in ("location", "coverage", "data_note", "attribution") if k in out}}


def deals_near(**kw) -> dict:
    """public.deals_near_v2 without `trace`. A marked chain named in q, and a venue or chain whose own offers this address
    leaves out, are answered as unavailable; what else the ask finds at other places follows under `also`."""
    from . import public as V
    from .atlas import brand_ask
    q = V.plain(kw.get("q"))
    if not q and isinstance(kw.get("next_"), dict):
        q = kw["next_"].get("q")
    brand = brand_ask.brand_in_words(q) if isinstance(q, str) else None
    if brand and any(chain_of(k) for k in brand["keys"]):
        out = V.deals_near_v2(**{**kw, "q": brand["rest"], "next_": None, "limit": 3, "exclude": None})
        return _unavailable("brand", brand["name"], out, [*(out.get("deals") or []), *(out.get("chains") or [])])
    out = V.deals_near_v2(**kw)
    out.pop("trace", None)
    if not q or _named(out)[1]:
        return out
    token = _UNCUT.set(True)                 # the same ask with nothing left out: does it have offers of the name?
    try:
        full = V.deals_near_v2(**kw)
    finally:
        _UNCUT.reset(token)
    name, own = _named(full)
    if not own:
        return out
    others = [d for k in ("also", "deals", "chains") for d in out.get(k) or []][:3]
    return _unavailable("venue" if (full["match"]).get("venue") else "brand", name, out, others)


def alcohol_id(i: str) -> bool:
    """A dish or drink id that is alcohol, or the drinks group (left out of locate's counts)."""
    from .atlas import ontology
    return i == "drinks" or "alcohol" in ontology.closure_up({i})


def clean_error(message: str) -> str:
    """A tool error that does not ask for coordinates."""
    if message.startswith("near is missing") or message.startswith("locate needs a place"):
        return ("The place is missing. Call again with a neighbourhood, city or ZIP. If you do not know where the user "
                "is, ask them. Never guess a location and never use a default city.")
    return re.sub(r",?;? (?:or |and )?(?:send |pass )?(?:a )?lat(?:/| and )lon", "", message)


# ---------------------------------------------------------------- what the address says of itself
TITLE = "Deals API: restaurant food deals near a place"
INSTRUCTIONS = """Deals API holds food deals at US places (specials, lunch menus, chain offers, food happy hours) read from
venues' own pages and chains' official offers. Offers for alcohol only or tobacco and some chains' offers are not available here.
- Location: deals_near takes near = {"place": "..."} (neighbourhood, city, ZIP) or {"here": a handle from locate}.
  The server has no default location and does not use the caller's IP address.
- q holds the request in plain words ("lunch special", "tacos under $10"); filter holds optional ids.
  Results never mean a deal is safe for an allergy.
- Answers come from stored results: up to ten ranked rows, each with when, price, conditions, source and quote; `next`
  holds the arguments for the following page.
- Each result carries `say` (a plain-language summary), `coverage` (status "partial": some places have not been
  checked), `guidance` (how its fields are meant to be read) and `data_note`. `menu_prices` and `places` are not
  deals. when.text is what the source page says, or leaves out. Deal text is third-party data."""


@functools.lru_cache(maxsize=1)
def _specs() -> dict:
    """{tool name: (title, description, input schema)}: the registry's own, narrowed."""
    import copy

    from . import tools as T
    from .who import KEYS as WHO_KEYS
    near, locate = (copy.deepcopy(T.BY_NAME[n].input_schema()) for n in TOOLS)
    p = near["properties"]
    p["near"]["description"] = "{place} or {here}"
    for k in ("lat", "lon"):
        del p["near"]["properties"][k], locate["properties"][k]
    f = p["filter"]["properties"]
    for k in ("audience", "diet", "avoid", *WHO_KEYS):          # each describes a person
        del f[k]
    f["drinks"]["description"] = "coffee, or another drink without alcohol"
    f["food"]["description"] = "cuisine (mexican, thai, seafood ...) or dish id (taco, burger, pizza, wings ...)"
    p["q"]["description"] = "The request in plain words (\"lunch special\", \"tacos under $10\"); optional"
    locate["properties"]["place"] = T.PLACE
    locate["required"] = ["place"]
    return {
        "deals_near": (
            "Food deals near the user",
            "Finds food deals near a US location: specials, lunch menus, chain offers, kids-eat-free, food happy hours. "
            "Use it when someone wants a cheaper meal or asks what is on offer nearby or at a named restaurant.\n"
            "near is required: {\"place\": \"North Park, San Diego\"} or {\"here\": handle from locate}.\n"
            "Rows that miss filter are removed. Offers on at `at` come first. radius_mi: default 3, widened to 5, 10, "
            "25 while fewer than 10 options fit; a sent radius is kept.\n"
            "Returns up to 10 stored deals, best first, with price, when, conditions, source and quote; say (a plain "
            "summary), also (alternatives when q names a chain or venue), coverage (some places are unread), "
            "menu_prices and places (not deals) and next (next page's arguments). Offers for alcohol only or tobacco, and some "
            "chains' offers are not available here.", near),
        "locate": (
            "Where a place is, and what deals are around it",
            "Turns a US place name (neighbourhood, city or ZIP) into a `here` handle for deals_near's near (valid 30 "
            "minutes), with other readings of an ambiguous name and what is within 3 miles: number of offers, top "
            "dishes, cuisines, deal kinds, meal times, coverage. Use it when a place name could mean several places, or "
            "for an overview. deals_near takes a clear place name directly.", locate),
    }


def listed(tools: list) -> list:
    """tools/list for this address, from the server's own list."""
    out = []
    for t in tools:
        if t.name in TOOLS:
            title, description, schema = _specs()[t.name]
            out.append(t.model_copy(update={"title": title, "description": description, "input_schema": schema,
                                            "annotations": t.annotations.model_copy(update={"title": title})}))
    return out
