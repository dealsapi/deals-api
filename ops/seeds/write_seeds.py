"""Write the seed files: data/seed/chain_seed.json (top 1,000 chains, probe verdicts for the top 300) and the local
seed (full ranked pool, outside the repo). (2026-12-08: the small summary once written to data/seed/ is gone; nothing
read it.)"""
import collections, json, os, sys
SC, REPO, DATA = sys.argv[1], sys.argv[2], sys.argv[3]
chains = json.load(open(f"{SC}/chains_all.json"))[:1000]
probe, cls, wb = {}, {}, {}
for f in ("probe300.json", "probe700.json"):
    if os.path.exists(f"{SC}/{f}"):
        probe.update({r["rank"]: r for r in json.load(open(f"{SC}/{f}"))})
for f in ("probe_pass1.json", "probe_pass700.json"):
    if os.path.exists(f"{SC}/{f}"):
        cls.update({c["rank"]: c for c in json.load(open(f"{SC}/{f}")).get("classify", {}).get("chains", [])})
for f in ("wayback.json", "wayback_retry.json"):
    if os.path.exists(f"{SC}/{f}"):
        wb.update({w["rank"]: w for w in json.load(open(f"{SC}/{f}")) if w.get("status") == 200})
out, quotes = [], {}
for c in chains:
    r = {k: c[k] for k in ("rank", "name", "aliases", "venues", "domain", "kind", "cuisine", "wikidata",
                           "brand_key", "in_registry")}
    r["aliases"] = r["aliases"][:4]
    p = probe.get(c["rank"])
    if p:
        v = p["verdict"]
        pages = p["pages"]
        best = lambda cat: next((u for u, x in pages.items() if x["cat"] == cat and x["status"] == 200 and x["chars"] >= 150), None)  # noqa: E731
        k = cls.get(c["rank"], {})
        r["probe"] = {
            "at": "2026-11-19", "home": (p.get("home") or {}).get("url"), "home_status": (p.get("home") or {}).get("status"),
            "robots": p.get("robots"), "refused": v["refused"], "robots_blocked": v["robots_blocked"],
            "resting": v["resting"], "js_shell": v["js_shell"],
            "deals_url": best("deals"), "rewards_url": best("rewards"), "fundraiser_url": best("fundraiser"),
            "sitemap_lastmod": v["sitemap_lastmod"], "feed": v["feed"], "schema_offer_or_event": v["schema_offer_or_event"],
            "requests": p["requests"],
        }
        if k:
            r["promo"] = {x: k.get(x) for x in ("standing_deal", "birthday", "fundraiser", "promo_code", "kids_eat_free",
                                                "group_discount", "seasonal_lto", "national_day", "app_only_offers")}
            quotes[c["rank"]] = {"name": c["name"], **{x: (k.get(x + "_quote") or "")[:160] for x in
                                 ("standing_deal", "birthday", "fundraiser", "promo_code", "kids", "group", "lto", "national_day")
                                 if k.get(x + "_quote")}}
            r["promo"] = {x: v for x, v in r["promo"].items() if v not in (None, False, [], "none")}
        r["probe"] = {x: v for x, v in r["probe"].items() if v not in (None, False, [], {})}
        w = wb.get(c["rank"])
        if w:
            r["wayback"] = {k2: w.get(k2) for k2 in ("url", "captures", "distinct", "newest_age_d")}
    out.append(r)
doc = {"doc": "Top US food/drink chains by mapped venue count (OSM extract 2026-11-17, Geofabrik us-261117, ODbL; "
               "grouped by brand:wikidata, brand, same name, same own domain; docs/SEEDED-COVERAGE.md). CONFIG, NOT DEALS. "
               "`probe` (all 1,000; top 300 also classified): what our own fetch (honest UA, robots.txt, 1 s per host) found on the chain's site on "
               "2026-11-19; `promo`: one haiku read of keyword windows of those pages (page text not kept). A probe URL is a "
               "candidate for the brand registry (data/seed/brand_pages.json), not a registry entry.",
       "as_of": "2026-11-19", "chains": out}
with open(f"{REPO}/data/seed/chain_seed.json", "w") as fh:   # one chain per line: readable diffs
    head = {k: v for k, v in doc.items() if k != "chains"}
    fh.write(json.dumps(head, ensure_ascii=False)[:-1] + ', "chains": [\n')
    fh.write(",\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in out))
    fh.write("\n]}\n")
json.load(open(f"{REPO}/data/seed/chain_seed.json"))
os.makedirs(f"{DATA}/seeds", exist_ok=True)
json.dump(quotes, open(f"{DATA}/seeds/chain_promo_quotes_2026-11-19.json", "w"), indent=0, ensure_ascii=False)
print("chain_seed bytes", os.path.getsize(f"{REPO}/data/seed/chain_seed.json"))

os.makedirs(f"{DATA}/seeds", exist_ok=True)
pool = [json.loads(l) for l in open(f"{SC}/local_ranked.jsonl")]
dst = f"{DATA}/seeds/local_pool_2026-11-19.jsonl"
with open(dst, "w") as f:
    for v in pool:
        f.write(json.dumps(v, ensure_ascii=False) + "\n")
print("local pool", len(pool), "->", dst)
