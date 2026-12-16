"""Typed dish links: WHAT a deal is for, as links from its items to Dish objects (docs/DECISIONS.md 2026-11-18 "Dish
links", step 2 of the ontology design). The Dish taxonomy is data: ontology.json's item facet (generic dishes with
their is-a parents) plus its `branded` block (chain items, each a Dish with its brand and the generic dish it is) and
`curated_links` (hand-set links by item name). atlas/ontology.py holds the graph (parents, ancestors, descendants,
distance) and the rule matcher (dishes_in). Here every deal gets one or more `deal_dish` rows:

    deal_id, ord      the deal; which of its words: -1 the title, 0.. items[ord], -2 a menu row's family (menu_apply
                      classified the line: its only link), -3 a dish the extraction model gave for the whole deal
                      (tags dim onto_llm, PR #14's retag --llm-usd), kept only where the words name no dish
    name              the words linked (<= 160 chars)
    dish_id           the Dish (an id of ontology.DISH), or NULL: explicitly unlinked (the words name no dish this
                      taxonomy knows; "Happy hour 4-7pm", "20% off your bill")
    via               provenance: 'rule' (ontology.dishes_in) | 'curated' (ontology.json curated_links) | 'model' (the
                      LLM pass: `jobs dishes --llm-usd N`, its verdict per item name in meta `dishllm:<name>`) | 'none'
    words             the words that made the link (rule), the curated key, or the model's note
    sig               row_sig() of the deal fields and the ontology version the rows were derived from: a reader uses
                      the rows only while it matches; any other write path falls back to derive() on the row until the
                      next write_links (ingest, the refresh's writes, `jobs dishes`)

A branded item links to its own Dish node ("Quarter Pounder with Cheese" -> quarter pounder, which is-a burger): the
brand is a property of that node. An item the rules cannot place stays unlinked unless the model pass places it in
the taxonomy; nothing is guessed.

    derive(deal, venue_name, brand, model) -> [row dict]     pure
    write_links(con, deal_id) -> int                          one deal from its stored row (ingest calls it)
    backfill(con) -> {...}                                    every deal; idempotent (python -m dealfinder.atlas.jobs dishes)
    load(con, deal_ids) -> {deal_id: [row]}                   the stored rows
    attach(deals, rows)                                       search: deal["dishes"] on each deal whose rows still match
    llm_place(con, budget_usd) -> {...}                       the model pass for names the rules leave unlinked
"""
from __future__ import annotations

import hashlib
import json
import re

from . import ontology as _onto
from . import store

COLS = ("deal_id", "ord", "name", "dish_id", "via", "words", "sig")
TITLE, FAMILY, MODEL_DEAL = -1, -2, -3
_CURATED = {k: v for k, v in _onto._DATA.get("curated_links", {}).items() if not k.startswith("_")}


def _jl(v) -> list:
    if isinstance(v, list):
        return v
    try:
        x = json.loads(v) if v else []
        return x if isinstance(x, list) else []
    except (TypeError, ValueError):
        return []


def name_key(s) -> str:
    """An item name as a lookup key: accents off, lower case, spaces collapsed, edge punctuation off, <= 160."""
    return re.sub(r"\s+", " ", _onto.fold(str(s or "")).lower()).strip(" .,;:!-*()")[:160]


def _tags(d: dict) -> dict:
    t = d.get("tags") or d.get("_tags")
    return t if isinstance(t, dict) else {}


def _llm_items(d: dict) -> list[str]:
    """Dishes the extraction model gave for the whole deal (dim onto_llm 'item:<id>'), validated."""
    said = [x.split(":", 1)[1] for x in _jl(_tags(d).get("onto_llm")) if isinstance(x, str) and x.startswith("item:")]
    return [i for i in _onto.valid("item", said) if i in _onto.DISH]


def _family(d: dict) -> list[str]:
    return [str(f).lower() for f in _jl(_tags(d).get("family"))]


def row_sig(d: dict) -> str:
    """The deal fields the links are derived from, and the ontology version (an edit to the taxonomy makes every
    stored row stale until the next backfill; readers then derive from the row)."""
    names = [str(i.get("name") or "") for i in _jl(d.get("items")) if isinstance(i, dict)]
    # (review of #24) the venue and brand too: a deal moved to another venue (venues dedupe) reads another name and
    # brand (the name is skipped, needs_brand items need the brand)
    key = json.dumps([d.get("title"), names, sorted(_family(d)), sorted(_llm_items(d)), _onto.ONTO_HASH,
                      d.get("venue_id") or None, d.get("brand_key") or None, d.get("summary") or None])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _names(d: dict) -> list[tuple[int, str]]:
    out = [(TITLE, str(d.get("title") or ""))]
    for k, it in enumerate(_jl(d.get("items"))):
        if isinstance(it, dict) and str(it.get("name") or "").strip():
            out.append((k, str(it["name"])))
    return out


def derive(d: dict, venue_name: str | None = None, brand: str | None = None, model: dict | None = None) -> list[dict]:
    """The deal's link rows (without sig). `venue_name`: never read as a dish (rules skip it). `brand`: the deal's or
    its venue's brand_key (branded items that need it). `model`: {name_key: dish id | None} verdicts of the LLM pass.
    A menu row (tags dim family) also links to its family (the class menu_apply gave the line), unless its words name
    a dish the family is not (a breakfast burrito filed under the "breakfast sandwich" price family is no sandwich)."""
    rows: list[dict] = []
    labels: list[tuple] = []                 # items whose words link only to a structural label (below)
    for ord_, name in _names(d):
        k = name_key(name)
        if k in _CURATED:
            cur = _CURATED[k]
            rows.append({"ord": ord_, "name": name[:160], "dish_id": cur if cur in _onto.DISH else None,
                         "via": "curated", "words": k[:80]})
            continue
        hits = _onto.dishes_in(name, brand=brand, skip=venue_name)
        if hits:
            rows += [{"ord": ord_, "name": name[:160], "dish_id": i, "via": "rule", "words": w[:80]} for i, w in hits]
            gen = [i for i, _ in hits if i not in _onto.ROOTS and not _onto.DISH.get(i, {}).get("ask", True)]
            if ord_ >= 0 and gen and all(i in _onto.ROOTS or i in gen for i, _ in hits):
                labels.append((ord_, name, gen))
            continue
        said = (model or {}).get(k, "?")
        if said != "?" and (said is None or said in PLACEABLE):
            rows.append({"ord": ord_, "name": name[:160], "dish_id": said, "via": "model" if said else "none",
                         "words": "model" if said else "model: no dish"})
            continue
        rows.append({"ord": ord_, "name": name[:160], "dish_id": None, "via": "none", "words": None})
    price = _label_price(d, labels[0][0]) if len(labels) == 1 else None
    if price is not None:
        # (2026-11-18, chain precision) the one item named by its menu label ("$4 breakfast meal deal") whose dish the
        # deal's own summary names right after its price ("a $4 Sausage McMuffin or Sausage Biscuit, ..."): those dishes
        # under that label link too (Fort Worth "breakfast sandwiches" missed McDonald's breakfast meal). Only the words
        # after the item's own price, up to the next comma, "and" or price, are read: a summary lists other items too
        ord_, name, gen = labels[0]
        num = f"{price:g}" if price == int(price) else f"{price:.2f}"
        for m in re.finditer(rf"[$£€]\s?{re.escape(num)}(?:\.00)?(?![\d.]\d)((?:(?!\band\b)[^,;$£€]){{0,80}})",
                             str(d.get("summary") or ""), re.I):
            rows += [{"ord": ord_, "name": name[:160], "dish_id": i, "via": "rule", "words": f"summary: {w}"[:80]}
                     for i, w in _onto.dishes_in(m.group(1), brand=brand, skip=venue_name)
                     if any(g in _onto.ancestors(i) for g in gen)]
    said = [r["dish_id"] for r in rows if r["dish_id"] and r["dish_id"] not in _onto.ROOTS]
    names = set(_family(d))
    # the family is a price class: a dish its words name that is only FILED under it (a breakfast burrito priced as a
    # "breakfast sandwich") overrules it; otherwise menu_apply's class of the line stands (a "margherita flatbread"
    # in the pizza family is a pizza price, a "chicken breast sandwich" in the chicken sandwich family is one)
    fam = [f for f in _onto.valid("item", list(names)) if f in _onto.DISH and not any(
        ({f, *names} & {_onto.DISH[w].get("family")}) and f != w and f not in _onto.ancestors(w) for w in said)]
    rows = [{"ord": FAMILY, "name": f, "dish_id": f, "via": "rule", "words": "menu family"} for f in fam] + rows
    if not specific(r["dish_id"] for r in rows):
        rows += [{"ord": MODEL_DEAL, "name": "extraction model", "dish_id": i, "via": "model", "words": "onto_llm"}
                 for i in _llm_items(d)]
    return rows


def _label_price(d: dict, ord_: int) -> float | None:
    it = _jl(d.get("items"))[ord_] if 0 <= ord_ < len(_jl(d.get("items"))) else None
    try:
        p = float(it.get("price")) if isinstance(it, dict) and it.get("price") is not None else None
    except (TypeError, ValueError):
        return None
    return p if p and p > 0 else None


def specific(ids) -> bool:
    """Any link below the roots (food / drinks / dessert say only the kind of thing)."""
    return any(i and i not in _onto.ROOTS for i in ids)


def ids(rows) -> list[str]:
    return list(dict.fromkeys(r["dish_id"] for r in rows if r.get("dish_id")))


# ---------------------------------------------------------------- the store

def _context(con, deal_id: str) -> tuple[dict | None, str | None, str | None]:
    d = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
    if not d:
        return None, None, None
    d = dict(d)
    d["tags"] = {}
    for r in con.execute("SELECT dim, value FROM tags WHERE deal_id=? AND dim IN ('family','onto_llm')", (deal_id,)):
        d["tags"].setdefault(r[0], []).append(r[1])
    name, brand = None, d.get("brand_key")
    if d.get("scope") == "venue" and d.get("venue_id"):
        v = con.execute("SELECT name, brand_key FROM venues WHERE venue_id=?", (d["venue_id"],)).fetchone()
        if v:
            name, brand = v[0], v[1] or brand
    elif brand:
        b = con.execute("SELECT name FROM brands WHERE brand_key=?", (brand,)).fetchone()
        name = b[0] if b else None
    return d, name, brand


def _model_verdicts(con, keys) -> dict:
    out = {}
    keys = list(dict.fromkeys(keys))
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        for r in con.execute(f"SELECT k, v FROM meta WHERE k IN ({','.join('?' * len(chunk))})",
                             [f"dishllm:{k}" for k in chunk]):
            try:
                v = json.loads(r[1])
            except (TypeError, ValueError):
                continue
            out[r[0][len("dishllm:"):]] = v.get("dish") if isinstance(v, dict) else None
    return out


def _rows_for(con, d: dict, name, brand) -> list[dict]:
    model = _model_verdicts(con, [name_key(n) for _, n in _names(d)])
    sig = row_sig(d)
    return [{"deal_id": d["deal_id"], **r, "sig": sig} for r in derive(d, name, brand, model)]


def _put(con, deal_id: str, rows: list[dict]) -> None:
    con.execute("DELETE FROM deal_dish WHERE deal_id=?", (deal_id,))
    con.executemany(f"INSERT INTO deal_dish ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                    [tuple(r.get(c) for c in COLS) for r in rows])


def write_links(con, deal_id: str) -> int:
    """(Re)derive one deal's links from its stored row. Caller commits."""
    d, name, brand = _context(con, deal_id)
    if d is None:
        con.execute("DELETE FROM deal_dish WHERE deal_id=?", (deal_id,))
        return 0
    rows = _rows_for(con, d, name, brand)
    _put(con, deal_id, rows)
    return len(rows)


def relink(con, deal_ids) -> int:
    """write_links for each of these deals: the write paths that change a stored deal's title, items or venue outside
    upsert_deal (discover._merge_into, page_repair, venues dedupe). Caller commits.
    Never fails the write path it follows (a store without the table yet: readers derive)."""
    n = 0
    for did in dict.fromkeys(deal_ids or ()):
        try:
            n += write_links(con, did)
        except Exception:  # noqa: BLE001
            pass
    return n


def backfill(con, dry_run: bool = False) -> dict:
    """Every deal's links from its stored row; idempotent (a second run changes nothing). Counts are over active
    deals: linked (a dish below the roots), kind only (food / drinks / dessert), unlinked."""
    venues = {r[0]: (r[1], r[2]) for r in con.execute(
        "SELECT v.venue_id, v.name, v.brand_key FROM venues v WHERE v.venue_id IN (SELECT venue_id FROM deals)")}
    bnames = {r[0]: r[1] for r in con.execute("SELECT brand_key, name FROM brands")}
    tags: dict = {}
    for r in con.execute("SELECT deal_id, dim, value FROM tags WHERE dim IN ('family','onto_llm')"):
        tags.setdefault(r[0], {}).setdefault(r[1], []).append(r[2])
    model = {}
    for r in store.meta_prefix(con, "dishllm:"):
        try:
            v = json.loads(r[1])
            model[r[0][len("dishllm:"):]] = v.get("dish") if isinstance(v, dict) else None
        except (TypeError, ValueError):
            pass
    old: dict = {}
    for r in con.execute(f"SELECT {','.join(COLS)} FROM deal_dish"):
        old.setdefault(r[0], []).append(tuple(r))
    out = {"deals": 0, "rows": 0, "changed": 0, "active": 0, "linked": 0, "kind_only": 0, "unlinked": 0,
           "items": 0, "items_linked": 0, "by_via": {}}
    for d in con.execute("SELECT * FROM deals"):
        d = dict(d)
        d["tags"] = tags.get(d["deal_id"], {})
        name, brand = None, d.get("brand_key")
        if d.get("scope") == "venue":
            name, vb = venues.get(d.get("venue_id"), (None, None))
            brand = vb or brand
        elif brand:
            name = bnames.get(brand)
        sig = row_sig(d)
        rows = [{"deal_id": d["deal_id"], **r, "sig": sig} for r in derive(d, name, brand, model)]
        out["deals"] += 1
        out["rows"] += len(rows)
        new = sorted(tuple(r.get(c) for c in COLS) for r in rows)
        if sorted(old.get(d["deal_id"], [])) != new:
            out["changed"] += 1
            if not dry_run:
                _put(con, d["deal_id"], rows)
        if d.get("status") == "active":
            out["active"] += 1
            got = ids(rows)
            k = "linked" if specific(got) else "kind_only" if got else "unlinked"
            out[k] += 1
            for r in rows:
                out["by_via"][r["via"]] = out["by_via"].get(r["via"], 0) + 1
                if r["ord"] >= 0 or r["ord"] == FAMILY:
                    out["items"] += 1
                    out["items_linked"] += bool(r["dish_id"])
    gone = [r[0] for r in con.execute("SELECT DISTINCT deal_id FROM deal_dish WHERE deal_id NOT IN (SELECT deal_id FROM deals)")]
    if gone and not dry_run:
        con.executemany("DELETE FROM deal_dish WHERE deal_id=?", [(g,) for g in gone])
    out["orphans_removed"] = len(gone)
    if not dry_run:
        con.commit()
    return out


def load(con, deal_ids) -> dict[str, list[dict]]:
    out: dict = {}
    ids_ = list(deal_ids)
    for i in range(0, len(ids_), 500):
        chunk = ids_[i:i + 500]
        try:
            rows = con.execute(f"SELECT {','.join(COLS)} FROM deal_dish WHERE deal_id IN ({','.join('?' * len(chunk))})", chunk)
        except Exception:  # noqa: BLE001  (a store without the table yet: every deal derives)
            return {}
        for r in rows:
            out.setdefault(r[0], []).append(dict(zip(COLS, r)))
    return out


def attach(deals: list[dict], rows: dict) -> None:
    """deal["dishes"] = the linked dish ids, on each deal whose stored rows match its row (sig); a deal without
    matching rows keeps no "dishes" and is derived on read (rank.dish_links). Model links of stale rows are kept for
    the names still there (deal["_dish_model"]), so a stale row does not lose what the model pass placed."""
    for d in deals:
        rs = rows.get(d.get("deal_id"))
        if not rs:
            continue
        sig = row_sig(d)            # once per deal, not per dish row (it was 44% of an uncached graph read)
        if all(r["sig"] == sig for r in rs):
            d["dishes"] = ids(rs)
            d["dish_rows"] = rs
        else:
            d["_dish_model"] = {name_key(r["name"]): r["dish_id"] for r in rs if r["via"] == "model" and r["ord"] >= TITLE}


# ---------------------------------------------------------------- the model pass (items the rules cannot place)

PLACE_PROMPT = """You place restaurant menu item names into a fixed dish taxonomy. For each numbered name, answer the
ONE dish id from the list that the item IS (an is-a link: "Spicy McCrispy" -> chicken sandwich, "pinot grigio" -> wine,
"glazed donut holes" -> donut), or null when the name is not a specific food or drink item (a menu section, a whole
menu, a discount, an event, a membership, a fee) or when no id fits exactly. Never pick a broader id just to say
something: null is better than a wrong dish. Echo the name's first word as "w".

Dish ids: {ids}

Names:
{names}"""
PLACE_BATCH = 60
# what the model may answer: generic dishes below the roots (a branded item is read by its own name, by rule; the
# model never guesses a chain item for a generic line: "choose-two combo" is not Panera's You Pick Two)
PLACEABLE = frozenset(i for i, e in _onto.DISH.items() if i not in _onto.ROOTS and not e.get("brand"))


def llm_place(con, budget_usd: float, dry_run: bool = False, model: str | None = None, workers: int = 0) -> dict:
    """The model pass (jobs dishes --llm-usd N): item names on active deals that the rules leave unlinked and whose
    deal has no specific dish link, deduplicated by name, PLACE_BATCH a call; each verdict (a valid dish id or null)
    is stored in meta `dishllm:<name>` with the model, so a name is sent once and the backfill applies it (via
    'model'). Stops before the next calls could pass `budget_usd`. Then re-derives the links of the deals touched."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone

    from .. import llm
    from .discover import MODEL_EXTRACT
    model = model or MODEL_EXTRACT
    if not workers:                       # (2026-11-27) model calls at once: atlas/modelpool (was 4)
        from . import modelpool
        workers = modelpool.workers()
    rows = con.execute("SELECT dd.deal_id, dd.name FROM deal_dish dd JOIN deals d ON d.deal_id=dd.deal_id "
                       "WHERE d.status='active' AND dd.via='none' AND dd.ord >= -1").fetchall()
    linked = {r[0] for r in con.execute("SELECT DISTINCT deal_id FROM deal_dish WHERE dish_id IS NOT NULL AND "
                                        f"dish_id NOT IN ({','.join('?' * len(_onto.ROOTS))})", _onto.ROOTS)}
    done = {r[0][len("dishllm:"):] for r in store.meta_prefix(con, "dishllm:", "k")}
    todo: dict = {}
    for did, name in rows:
        k = name_key(name)
        if did in linked or k in done or len(k) < 3:
            continue
        todo.setdefault(k, set()).add(did)
    keys = sorted(todo)
    out = {"candidates": len(keys), "calls": 0, "cost_usd": 0.0, "placed": 0, "null": 0, "errors": 0, "misaligned": 0}
    if dry_run or not keys:
        return out
    dish_ids = sorted(PLACEABLE)
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {"type": "object", "properties": {
        "n": {"type": "integer"}, "w": {"type": "string"}, "dish": {"type": ["string", "null"]}},
        "required": ["n", "w", "dish"]}}}, "required": ["rows"]}
    batches = [keys[i:i + PLACE_BATCH] for i in range(0, len(keys), PLACE_BATCH)]

    def call(batch):
        meta: dict = {}
        prompt = PLACE_PROMPT.format(ids=", ".join(dish_ids), names="\n".join(f"{n}. {k}" for n, k in enumerate(batch)))
        try:
            return llm.extract(prompt, schema, model=model, timeout=300, meta=meta, offpath=True), float(meta.get("cost_usd") or 0)
        except llm.LLMError:
            return None, float(meta.get("cost_usd") or 0)

    per_call = 0.02
    touched: set = set()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with ThreadPoolExecutor(max(1, workers)) as ex:
        while batches and out["cost_usd"] + per_call * min(workers, len(batches)) <= budget_usd:
            wave, batches = batches[:workers], batches[workers:]
            for batch, (got, cost) in zip(wave, ex.map(call, wave)):
                out["calls"] += 1
                out["cost_usd"] = round(out["cost_usd"] + cost, 4)
                per_call = max(per_call, cost)
                if got is None:
                    out["errors"] += 1
                    continue
                by_n = {x.get("n"): x for x in got.get("rows") or [] if isinstance(x, dict)}
                for n, k in enumerate(batch):
                    said = by_n.get(n) or {}
                    w = str(said.get("w") or "").strip(" .,:;!-'\"").lower()
                    if not w or w not in k:
                        out["misaligned"] += bool(said)
                        continue                       # no shifted answers: the name is asked again next run
                    dish = said.get("dish")
                    dish = dish if dish in PLACEABLE else None
                    out["placed" if dish else "null"] += 1
                    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)",
                                (f"dishllm:{k}", json.dumps({"dish": dish, "model": model, "at": now})))
                    touched |= todo[k]
            con.commit()
    for did in touched:
        write_links(con, did)
    con.commit()
    out["deals_relinked"] = len(touched)
    return out
