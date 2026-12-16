"""Clean data/seed/chain_seed.json in place (review of PR #37). Idempotent; no network, no LLM.

    .venv/bin/python ops/seeds/clean_chain_seed.py [data/seed/chain_seed.json]

1. Registry keys. A chain whose name or alias is, exactly (verify.alias_key), a name of a brand-registry chain gets
   that chain's key: the deals' brand_key is the registry's, so a seed key that differs ("dq grill and chill" for
   Dairy Queen, "caseys general store" for Casey's, "in n out" for In-N-Out) would never join to its offers.
2. No fuzzy keys. build_chains.py took brands.resolve(name), which prefix-matches: "Red Rooster" -> red lobster,
   "El Pollo Rico" -> el pollo loco, "Pontillo's Pizzeria" -> portillo. A key is kept only when the chain's own name
   agrees with every distinctive word of the key's names (rank.brand_name_agrees strict); otherwise the key is the
   chain's own folded name and it is not "in the registry".
3. One entry per chain. Entries with the same key and the same folded name (a group split by casing or by a missing
   domain: "FIliberto's" + "Filiberto's", two "Kneaders Bakery & Cafe") merge: venues summed, aliases and the
   probe of the entry that has a domain kept. Ranks are recomputed.
4. Aliases are the chain's other names, not store labels: an alias with ';' (two brands in one tag), or one that
   does not agree with the chain's name (strict), is dropped ("Cafe Buttery (serving Peet's Coffee)",
   "Building 1365 - McDonald's" stay out of the alias list; a store label never makes a venue a branch).
5. Not servable: airline lounges (paid membership or ticket) are marked `servable: false` with the reason; they stay
   in the list so the counts still add up.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dealfinder.atlas import rank as R  # noqa: E402
from dealfinder.atlas import verify as V  # noqa: E402

PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "seed" / "chain_seed.json"
NOT_SERVABLE = {"united club": "airline lounge: ticket or paid membership", "delta sky club": "airline lounge: ticket or paid membership",
                "admirals club": "airline lounge: ticket or paid membership", "centurion lounge": "card-member lounge"}

# (review of PR #38) a chain's other names that share no word with its name: abbreviations and formats the strict
# name rule (rank.brand_name_agrees, chain_offers.is_branch) would otherwise reject on real branches (venues on the
# 2026-11-19 copy: "Nero Express" 12, plus "Kentucky Fried Chicken", "BWW", "Cold Stone" stylings)
KNOWN_ALIASES = {"kfc": ["Kentucky Fried Chicken"], "buffalo wild wings": ["BWW", "B-Dubs"],
                 "cold stone creamery": ["Cold Stone"], "caff nero": ["Nero Express"],
                 "panda express": ["Panda Express México"]}   # (11 San Diego branches carry the Mexican map key)


def fold(s):
    s = (s or "").lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"'s\b", "s", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def registry_index() -> dict[str, str]:
    """alias_key(any registry name or alias) -> registry brand_key."""
    src = V._brand_sources()
    out = {}
    for sq, k in (src.get("keys") or {}).items():
        for n in [k, *V.brand_names(k)]:
            out.setdefault(V.alias_key(n), k)
    out.update({a: k for a, k in V.brand_aliases().items()})
    return out


def clean(data: dict) -> dict:
    chains = data["chains"]
    reg = registry_index()
    reg_keys = set(reg.values())
    log = {"rekeyed_to_registry": [], "fuzzy_key_dropped": [], "merged": [], "aliases_dropped": 0, "not_servable": []}
    for c in chains:
        names = [c["name"], *c.get("aliases", [])]
        hit = next((reg[V.alias_key(n)] for n in names if V.alias_key(n) in reg and
                    R.brand_name_agrees(c["name"], [reg[V.alias_key(n)], *V.brand_names(reg[V.alias_key(n)])])),
                   None)
        if hit:
            if c["brand_key"] != hit:
                log["rekeyed_to_registry"].append([c["rank"], c["name"], c["brand_key"], hit])
            c["brand_key"], c["in_registry"] = hit, True
        else:
            key_names = [c["brand_key"], *V.brand_names(c["brand_key"])]
            sq = lambda s: re.sub(r"[^a-z0-9]", "", s)  # noqa: E731
            own = sq(fold(c["name"]).removeprefix("the ")).startswith(sq(c["brand_key"]).removeprefix("the"))
            if not own and not R.brand_name_agrees(c["name"], key_names):
                log["fuzzy_key_dropped"].append([c["rank"], c["name"], c["brand_key"]])
                c["brand_key"] = fold(c["name"])
            c["in_registry"] = c["brand_key"] in reg_keys
        known = KNOWN_ALIASES.get(c["brand_key"], ())
        keep = [a for a in c.get("aliases", []) if ";" not in a and (R.brand_name_agrees(a, [c["name"]]) or a in known)]
        log["aliases_dropped"] += len(c.get("aliases", [])) - len(keep)
        c["aliases"] = keep + [a for a in known if a not in keep]
        why = NOT_SERVABLE.get(fold(c["name"]))
        if why:
            c["servable"], c["not_servable_why"] = False, why
            log["not_servable"].append(c["name"])
    # 3. merge split groups of one chain
    by: dict = {}
    out = []
    for c in sorted(chains, key=lambda c: c["rank"]):
        k = (c["brand_key"], fold(c["name"]).removeprefix("the "))
        if k in by:
            a = by[k]
            a["venues"] += c["venues"]
            a["aliases"] = list(dict.fromkeys(a["aliases"] + [x for x in c["aliases"] if fold(x) != fold(a["name"])]))[:6]
            if not a.get("domain") and c.get("domain"):
                for f in ("domain", "probe", "promo", "wayback", "wikidata"):
                    if c.get(f) is not None:
                        a[f] = c[f]
            a.setdefault("merged_ranks", []).append(c["rank"])
            log["merged"].append([a["name"], c["rank"]])
            continue
        by[k] = c
        out.append(c)
    out.sort(key=lambda c: (-c["venues"], c["rank"]))
    for i, c in enumerate(out, 1):
        c["rank"] = i
    data["chains"] = out
    data["cleaned"] = ("ops/seeds/clean_chain_seed.py (review of PR #37): registry keys exact, no fuzzy keys, split "
                       "groups merged, store-label aliases dropped, airline lounges not servable")
    return data, log


if __name__ == "__main__":
    data = json.loads(PATH.read_text())
    data, log = clean(data)
    with PATH.open("w") as f:
        f.write(json.dumps({k: v for k, v in data.items() if k != "chains"}, ensure_ascii=False)[:-1] + ', "chains": [\n')
        f.write(",\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in data["chains"]))
        f.write("\n]}\n")
    print(json.dumps({k: (v if isinstance(v, int) else v[:40]) for k, v in log.items()}, ensure_ascii=False, indent=0))
    print("chains:", len(data["chains"]))
