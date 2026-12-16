"""Top US food/drink chains by mapped venue count, from the local OSM extract (read-only).

Grouping, strongest evidence first:
  1. brand:wikidata QID (OSM's Name Suggestion Index tags chains with it)
  2. brand=* string (folded) with no QID: joins the QID group of the same folded brand name if one exists
  3. untagged venues whose folded name equals a group's folded brand name or alias (e.g. 106 untagged "Pizza Hut")
  4. untagged venues sharing one registrable website domain at 5+ venues in 3+ map tiles (a chain OSM never tagged),
     platform/builder domains excluded
Output: JSON list sorted by venue count.
"""
import collections, json, re, sqlite3, sys
from urllib.parse import urlparse

sys.path.insert(0, sys.argv[1])          # repo root
from dealfinder import brands as B       # noqa: E402
from dealfinder.atlas import verify as V  # noqa: E402

EXTRACT, OUT = sys.argv[2], sys.argv[3]
FOOD = {"restaurant", "fast_food", "cafe", "bar", "pub", "ice_cream", "biergarten", "nightclub", "food_court"}
PLATFORM = re.compile(r"(facebook|instagram|squarespace|wixsite|wix|godaddysites|toasttab|square\.site|squareup|"
                      r"order\.online|google|yelp|linktr|weebly|wordpress|blogspot|tripadvisor|clover|menufy|"
                      r"chownow|grubhub|doordash|ubereats|slicelife|beyondmenu|menupages|allmenus|business\.site|"
                      r"carrd|bento|popmenu|spoton|olo|tiktok|twitter|x\.com|myshopify|mobi|sites\.google|"
                      r"business\.page|edu|\.gov|\.mil)", re.I)


def fold(s):
    s = (s or "").lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"'s\b", "s", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def dom(url):
    if not url:
        return None
    u = url if "://" in url else "http://" + url
    try:
        h = (urlparse(u).hostname or "").lower()
    except ValueError:
        return None
    return V.reg_domain(h) if h else None


from dealfinder.atlas.venues import _BRAND_GENERIC as GENERIC  # noqa: E402
GENERIC = set(GENERIC) | {"buffet", "hibachi", "sakura", "wasabi", "ichiban", "fuji", "tokyo", "asian", "bistro",
                          "steakhouse", "seafood", "cuisine", "grill", "express", "subs", "donut", "donuts", "coffee", "shop"}
con = sqlite3.connect(EXTRACT)
groups: dict = {}          # gid -> {"brands": Counter, "names": Counter, "n", "tiles": set, "doms": Counter, "amen", "cuis", "qid"}
untagged = []


def g(gid):
    return groups.setdefault(gid, {"brands": collections.Counter(), "names": collections.Counter(), "n": 0,
                                   "tiles": set(), "doms": collections.Counter(), "amen": collections.Counter(),
                                   "cuis": collections.Counter(), "qid": None, "bweb": collections.Counter(),
                                   "via": collections.Counter()})


for tile, tags in con.execute("SELECT tile, tags FROM el"):
    t = json.loads(tags)
    if t.get("amenity") not in FOOD or not t.get("name"):
        continue
    qid = t.get("brand:wikidata")
    br = t.get("brand")
    rec = (tile, t)
    if qid:
        e = g("Q:" + qid.split(";")[0].strip()); e["qid"] = qid.split(";")[0].strip(); via = "wikidata"
    elif br:
        e = g("B:" + fold(br)); via = "brand"
    else:
        untagged.append(rec)
        continue
    e["n"] += 1; e["via"][via] += 1
    e["brands"][br or t["name"]] += 1; e["names"][t["name"]] += 1; e["tiles"].add(tile)
    d = dom(t.get("website") or t.get("contact:website"))
    if d and not PLATFORM.search(d):
        e["doms"][d] += 1
    if t.get("brand:website"):
        e["bweb"][t["brand:website"]] += 1
    e["amen"][t["amenity"]] += 1
    for c in (t.get("cuisine") or "").split(";"):
        if c.strip():
            e["cuis"][c.strip()] += 1

# 2. brand-only groups join a QID group of the same folded brand name
by_fold = {}
for gid, e in groups.items():
    if gid.startswith("Q:"):
        for b, _ in e["brands"].most_common(3):
            by_fold.setdefault(fold(b), gid)
for gid in [k for k in groups if k.startswith("B:")]:
    tgt = by_fold.get(gid[2:])
    if tgt:
        e, t = groups.pop(gid), groups[tgt]
        for f in ("brands", "names", "doms", "amen", "cuis", "bweb", "via"):
            t[f].update(e[f])
        t["n"] += e["n"]; t["tiles"] |= e["tiles"]
    else:
        by_fold.setdefault(gid[2:], gid)

# 3. untagged names equal to a group's brand name (only names of 2+ words or 6+ letters: "Sonic" yes, "Ono" no)
left = []
for tile, t in untagged:
    f = fold(t["name"])
    gid = by_fold.get(f)
    words = f.split()
    generic = all(w in GENERIC for w in words)
    wd = dom(t.get("website") or t.get("contact:website"))
    gdom = groups[gid]["doms"].most_common(1)[0][0] if gid and groups[gid]["doms"] else None
    if gid and not generic and (wd == gdom or (wd is None and (len(words) >= 2 or groups[gid]["n"] >= 300))):
        e = groups[gid]
        e["n"] += 1; e["via"]["name"] += 1; e["names"][t["name"]] += 1; e["tiles"].add(tile); e["amen"][t["amenity"]] += 1
        d = dom(t.get("website") or t.get("contact:website"))
        if d and not PLATFORM.search(d):
            e["doms"][d] += 1
    else:
        left.append((tile, t))

# 4. website-domain clusters among the rest (a domain shared by many different names is a platform, not a chain)
dc = collections.defaultdict(list)
for tile, t in left:
    d = dom(t.get("website") or t.get("contact:website"))
    if d and not PLATFORM.search(d):
        dc[d].append((tile, t))
group_doms = {}
for gid, e in groups.items():
    if e["doms"]:
        group_doms.setdefault(e["doms"].most_common(1)[0][0], gid)
for d, recs in dc.items():
    tiles = {r[0] for r in recs}
    names = collections.Counter(fold(r[1]["name"]) for r in recs)
    top_share = names.most_common(1)[0][1] / len(recs)
    if d in group_doms:                          # untagged branches of a known chain, matched by its own domain
        e = groups[group_doms[d]]
        key = set(fold(groups[group_doms[d]]["brands"].most_common(1)[0][0] if groups[group_doms[d]]["brands"] else "").split()) - GENERIC
        recs = [r for r in recs if key & set(fold(r[1]["name"]).split())]
    elif len(recs) >= 5 and len(tiles) >= 3 and top_share >= 0.5:
        e = g("D:" + d)
    else:
        continue
    for tile, t in recs:
        e["n"] += 1; e["via"]["domain"] += 1; e["names"][t["name"]] += 1; e["tiles"].add(tile); e["amen"][t["amenity"]] += 1
        e["doms"][d] += 1
        for c in (t.get("cuisine") or "").split(";"):
            if c.strip():
                e["cuis"][c.strip()] += 1

# 5. groups with the same own domain and a shared distinctive name word are one chain (Taco Bell + Taco Bell Cantina)
def topdom(e):
    return e["doms"].most_common(1)[0][0] if e["doms"] else None
def keyw(e):
    return set(fold((e["brands"] or e["names"]).most_common(1)[0][0]).split()) - GENERIC
bydom = {}
for gid in sorted(groups, key=lambda k: -groups[k]["n"]):
    e = groups[gid]; d = topdom(e)
    if not d:
        continue
    if d in bydom and (keyw(groups[bydom[d]]) & keyw(e)):
        t = groups[bydom[d]]
        for f in ("brands", "names", "doms", "amen", "cuis", "bweb", "via"):
            t[f].update(e[f])
        t["n"] += e["n"]; t["tiles"] |= e["tiles"]; del groups[gid]
    else:
        bydom.setdefault(d, gid)

out = []
for gid, e in groups.items():
    if e["n"] < 2:
        continue
    canon = (e["brands"] or e["names"]).most_common(1)[0][0]
    aliases = []
    for nm, _ in (e["brands"] + e["names"]).most_common(12):
        shares = (set(fold(nm).split()) - GENERIC) & (set(fold(canon).split()) - GENERIC)
        if not shares and e["brands"].get(nm, 0) < 2:
            continue
        if nm != canon and fold(nm) not in {fold(a) for a in aliases} and fold(nm) != fold(canon):
            aliases.append(nm)
    site_dom = None
    if e["bweb"]:
        site_dom = dom(e["bweb"].most_common(1)[0][0])
    if not site_dom and e["doms"]:
        top, cnt = e["doms"].most_common(1)[0]
        if cnt >= max(2, 0.2 * sum(e["doms"].values())):
            site_dom = top
    try:
        bk = B.resolve(canon) or None
    except Exception:  # noqa: BLE001
        bk = None
    info = V.brand_info(bk or fold(canon)) if (bk or canon) else {}
    out.append({
        "name": canon, "aliases": aliases[:6], "venues": e["n"], "tiles": len(e["tiles"]),
        "wikidata": e["qid"], "domain": site_dom, "kind": e["amen"].most_common(1)[0][0],
        "cuisine": [c for c, _ in e["cuis"].most_common(3)], "grouped_by": dict(e["via"]),
        "brand_key": bk or fold(canon), "in_registry": bool(info.get("known")),
    })
canon_f = {fold(r["name"]) for r in out}
for r in out:      # a mistagged branch of another chain ("Wendy's" tagged McDonald's) is not an alias
    r["aliases"] = [a for a in r["aliases"] if fold(a) not in canon_f]
out.sort(key=lambda r: (-r["venues"], r["name"]))
for i, r in enumerate(out, 1):
    r["rank"] = i
json.dump(out, open(OUT, "w"), indent=0)
print(len(out), "groups;", sum(1 for r in out if r["venues"] >= 10), ">=10 venues;",
      "rank1000 venues:", out[999]["venues"] if len(out) >= 1000 else None,
      "rank300:", out[299]["venues"], "with domain:", sum(1 for r in out[:1000] if r["domain"]),
      "in registry (top1000):", sum(1 for r in out[:1000] if r["in_registry"]))
