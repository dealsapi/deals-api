"""Rank independent local venues for seeding (read-only over the OSM extract and a DB copy).

Rule (docs/SEEDED-COVERAGE.md "Which local places"):
  pool    = food/drink POIs inside one of the 200 benchmark cities (centre + radius_km from roll/cities.json),
            not a chain (no brand tag / wikidata, not in the chain list's groups), with a website that is not a
            social page
  score   = p(kind) x city weight
            p(kind): share of read local sites holding an own-site offer, measured on our graph (kind_yield.json, from the removed kind_yield.py: git history),
                     best of amenity and cuisines, shrunk toward the overall rate with 30 pseudo-sites
            city weight: (population / venues-in-pool)^0.5, normalised so the median city is 1: a big city gets more
                     places, but not in proportion to its venue count (asks are per person, venues are per block)
  boost   = venues our graph already holds an own-site offer for: p = 0.9 (they are where deals are), reported
            separately because it is partly in-sample for the truth files
Output: ranked JSONL (all candidates) + summary.
"""
import collections, json, math, re, sqlite3, sys
sys.path.insert(0, sys.argv[1])
from dealfinder.atlas import verify as V  # noqa: E402

EXTRACT, DB, CITIES, YIELD, CHAINS, OUT = sys.argv[2:8]
cities = json.load(open(CITIES))["cities"]
ky = json.load(open(YIELD))
base = ky["share"]
K = 30


def shrink(n, h):
    return (h + K * base) / (n + K)


P_AM = {k: shrink(n, h) for k, (n, h, _s) in ky["amenity"].items()}
P_CU = {k: shrink(n, h) for k, (n, h, _s) in ky["cuisine"].items()}
SOCIAL = re.compile(r"facebook|instagram|tiktok|twitter|x\.com|linktr|yelp|tripadvisor|google|doordash|grubhub|ubereats|"
                    r"seamless|postmates", re.I)
chains = json.load(open(CHAINS))
chain_names = set()
for c in chains:
    for n in [c["name"]] + c["aliases"]:
        chain_names.add(re.sub(r"[^a-z0-9]+", " ", n.lower()).strip())

# city lookup grid (0.5 degree buckets)
grid = collections.defaultdict(list)
for c in cities:
    grid[(int(c["lat"] // 0.5), int(c["lon"] // 0.5))].append(c)


def city_of(lat, lon):
    best = None
    gi, gj = int(lat // 0.5), int(lon // 0.5)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for c in grid.get((gi + di, gj + dj), ()):
                dy = (lat - c["lat"]) * 111.0
                dx = (lon - c["lon"]) * 111.0 * math.cos(math.radians(lat))
                d = math.hypot(dx, dy)
                if d <= c["radius_km"] and (best is None or d < best[1]):
                    best = (c, d)
    return best[0] if best else None


db = sqlite3.connect(DB)
deal_v = {r[0] for r in db.execute(
    "SELECT DISTINCT d.venue_id FROM deals d JOIN evidence e USING(deal_id) WHERE d.scope='venue' AND d.status='active'"
    " AND e.kind='venue_site' AND e.page_confirmed=1")}

con = sqlite3.connect(EXTRACT)
FOOD = {"restaurant", "fast_food", "cafe", "bar", "pub", "ice_cream", "biergarten", "nightclub", "food_court"}
pool = []
for typ, oid, lat, lon, tags in con.execute("SELECT type, id, lat, lon, tags FROM el"):
    t = json.loads(tags)
    if t.get("amenity") not in FOOD or not t.get("name"):
        continue
    if t.get("brand") or t.get("brand:wikidata"):
        continue
    if re.sub(r"[^a-z0-9]+", " ", t["name"].lower()).strip() in chain_names:
        continue
    web = t.get("website") or t.get("contact:website")
    if not web or SOCIAL.search(web):
        continue
    c = city_of(lat, lon)
    if not c:
        continue
    vid = f"{typ}/{oid}"
    am = t["amenity"]
    cus = [x.strip() for x in (t.get("cuisine") or "").lower().split(";") if x.strip()]
    p = max([P_AM.get(am, base)] + [P_CU[x] for x in cus if x in P_CU])
    pool.append({"venue_id": vid, "name": t["name"], "lat": round(lat, 5), "lon": round(lon, 5), "amenity": am,
                 "cuisine": cus[:3], "website": web, "city": f"{c['name']}, {c['state']}", "city_rank": c["rank"],
                 "pop": c["population_2024"], "p_kind": round(p, 3), "has_offer": vid in deal_v})
# venues our graph holds with a website the map lacks (Overture's, or found by name lookup), in the same cities
have = {v["venue_id"] for v in pool}
osm_n = len(pool)
for r in db.execute("SELECT venue_id, name, lat, lon, amenity, cuisine, website, brand_key, source FROM venues "
                    "WHERE website IS NOT NULL AND website != '' AND (brand_key IS NULL OR brand_key = '')"):
    vid, name, lat, lon, am, cu, web, _bk, src = r
    if vid in have or SOCIAL.search(web) or re.sub(r"[^a-z0-9]+", " ", name.lower()).strip() in chain_names:
        continue
    c = city_of(lat, lon)
    if not c:
        continue
    cus = [x.strip() for x in (cu or "").lower().replace(",", ";").split(";") if x.strip()]
    p = max([P_AM.get(am or "", base)] + [P_CU[x] for x in cus if x in P_CU])
    pool.append({"venue_id": vid, "name": name, "lat": round(lat, 5), "lon": round(lon, 5), "amenity": am,
                 "cuisine": cus[:3], "website": web, "city": f"{c['name']}, {c['state']}", "city_rank": c["rank"],
                 "pop": c["population_2024"], "p_kind": round(p, 3), "has_offer": vid in deal_v,
                 "website_from": "graph" if src == "osm" else src})
print("pool from OSM websites", osm_n, "+ graph-only websites", len(pool) - osm_n)
per_city = collections.Counter(v["city"] for v in pool)
pop = {v["city"]: v["pop"] for v in pool}
raw_w = {c: math.sqrt(pop[c] / per_city[c]) for c in per_city}
med = sorted(raw_w.values())[len(raw_w) // 2]
for v in pool:
    w = raw_w[v["city"]] / med
    v["city_w"] = round(w, 3)
    v["score_rule"] = round(v["p_kind"] * w, 4)                     # kind + city only (out-of-sample)
    v["score"] = round((0.9 if v["has_offer"] else v["p_kind"]) * w, 4)  # with stored evidence
pool.sort(key=lambda v: -v["score"])
for i, v in enumerate(pool, 1):
    v["rank"] = i
rule_order = sorted(pool, key=lambda v: -v["score_rule"])
for i, v in enumerate(rule_order, 1):
    v["rank_rule"] = i
with open(OUT, "w") as f:
    for v in pool:
        f.write(json.dumps(v) + "\n")
print("pool", len(pool), "cities", len(per_city), "with stored offer", sum(v["has_offer"] for v in pool))
for n in (1000, 3000, 5000, 10000, 20000):
    top = pool[:n]
    print(n, "expected offer sites (rule p):", round(sum(v["p_kind"] for v in top)), "stored-offer venues in top:",
          sum(v["has_offer"] for v in top))
