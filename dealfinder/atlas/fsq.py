"""Foursquare OS Places as a venue layer (`jobs fsq ...`; docs/DECISIONS.md "2026-12-14: Foursquare OS Places
layer and the national onboarding loop").

Source: the Hugging Face dataset foursquare/fsq-os-places (Apache-2.0; gated: the owner accepted the terms for this
project's account, 2026-12-14). One monthly release (release/dt=YYYY-MM-DD) is 100 parquet files (~11.6 GB for
2026-11-17) and a categories file. Notice: NOTICE (repo root) section 3; the dataset's own NOTICE.txt is kept beside
the download.

Three steps, each resumable:
1. `download(release)`: the release's files into FSQ_DIR/<release> (outside the repo), through thirdparty.request
   (robots.txt of huggingface.co read and obeyed, pace, request log, refusal ladder). The token is read from
   HF_TOKEN or the macOS Keychain (`security find-generic-password -a deals-api -s hf-token -w`); never logged, never
   stored by us.
2. `extract(release)`: DuckDB over the local parquet -> FSQ_DIR/<release>/us_food.sqlite: US places in a Dining and
   Drinking category we serve as their primary category (AMENITY_RULES), date_closed null, no open closure or
   duplicate report (BAD_FLAGS), refreshed within MAX_AGE_D, with the tile
   (venues.TILE_DEG) of each point; a few hundred thousand rows, indexed by tile.
3. `apply_tile(con, tile)` (called by layers.apply_tile after Overture, so Foursquare only fills what OSM and
   Overture left) and `backfill(...)` (every loaded tile, once): for each record of the tile,
   * matched to a venue (same name key within MATCH_M, else exactly one venue of a close name, else one venue of a
     resembling name sharing the record's phone or website host within PHONE_M): a website for a venue that has
     none or only a social / directory page (the website must carry the name, layers._site_fits), and a phone;
   * else a new venue `fsq/<fsq_place_id>`, when it is open, recent, not an organisation or company registration,
     inside the US, inside a loaded OSM tile, and resembles no venue within DUP_M by name, phone or website host;
     added only with an own website that carries its name (2026-12-15: phone-only records are counted, not added).
   Every write is a venue_facts row of layer 'fsq' (release, fsq_place_id). `replace_tile` replaces a tile's previous
   run in one short write transaction (matching done first, read only, against the store as the undo will leave it);
   `undo_all` (`jobs fsq undo`) takes the layer back, recounts brands and clears the removed venues' screening rows.

No model call, no page fetch here: an fsq website is read by the sweep only after layers.check_sites found it live
and the venue's own (UNCHECKED_SQL covers layer 'fsq').
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import layers as L, scope as _scope, store, thirdparty as _tp, venues as V
from .. import brands as _brands

LAYER = "fsq"
FSQ_DIR = Path(os.environ.get("ATLAS_FSQ_DIR") or
               Path.home() / "Library" / "Application Support" / "deals-api-data" / "fsq")
HF_REPO = "foursquare/fsq-os-places"
HF_API = f"https://huggingface.co/api/datasets/{HF_REPO}"
HF_FILE = f"https://huggingface.co/datasets/{HF_REPO}/resolve/main/"
PURPOSE = "fsq-os-places"
LICENSE = "Apache-2.0"
NOTICE_URL = "https://opensource.foursquare.com/places-notice-txt/"
MAX_AGE_D = 730          # date_refreshed within two years of the release (FSQ README's example uses 365; see DECISIONS)
NEW_MAX_AGE_D = 365      # ... and within one year for a record that becomes a venue of its own
MATCH_M = 80             # layers.OVERTURE_M: both datasets place the business itself
PHONE_M = 150            # a resembling name that shares the phone or the website host this close is the same place
DUP_M = L.DUP_M          # a new place this close to a venue of a resembling name, phone or site host is that venue

# FSQ category -> our amenity (osm_build.AMENITIES / CRAFTS), by the category's label path in the release's categories
# file ("Dining and Drinking > Bar > Pub"), most specific rule first. Read from the 2026-11-17 file: 393 categories
# under Dining and Drinking (335 restaurants, 24 bars, 8 dessert shops, 6 cafe / tea ...). Left out, as the OSM map
# leaves them out (osm_build: no shop=bakery): bakeries and pastry shops, food trucks and stands, night markets,
# vineyards, cafeterias (mostly institutional), and the bare root "Dining and Drinking" (no kind given).
DINING_ROOT = "Dining and Drinking"
NIGHT_CLUB = "Arts and Entertainment > Night Club"
AMENITY_RULES = (
    ("Dining and Drinking > Restaurant > Fast Food Restaurant", "fast_food"),
    ("Dining and Drinking > Restaurant", "restaurant"),
    ("Dining and Drinking > Bar > Pub", "pub"),
    ("Dining and Drinking > Bar > Beer Garden", "biergarten"),
    ("Dining and Drinking > Bar", "bar"),
    ("Dining and Drinking > Brewery", "brewery"),
    ("Dining and Drinking > Cidery", "bar"), ("Dining and Drinking > Meadery", "bar"),
    ("Dining and Drinking > Distillery", "bar"), ("Dining and Drinking > Winery", "bar"),
    ("Dining and Drinking > Cafe, Coffee, and Tea House", "cafe"),
    ("Dining and Drinking > Juice Bar", "cafe"), ("Dining and Drinking > Smoothie Shop", "cafe"),
    ("Dining and Drinking > Donut Shop", "cafe"), ("Dining and Drinking > Bagel Shop", "cafe"),
    ("Dining and Drinking > Breakfast Spot", "restaurant"), ("Dining and Drinking > Creperie", "restaurant"),
    ("Dining and Drinking > Snack Place", "fast_food"), ("Dining and Drinking > Food Court", "food_court"),
    ("Dining and Drinking > Dessert Shop > Ice Cream Parlor", "ice_cream"),
    ("Dining and Drinking > Dessert Shop > Gelato Shop", "ice_cream"),
    ("Dining and Drinking > Dessert Shop > Frozen Yogurt Shop", "ice_cream"),
    (NIGHT_CLUB, "nightclub"),
)
# FSQ's unresolved_flags (places-os-data-schema: open reports against the record not yet resolved). A record carrying
# one of these is not a new venue and lends nothing
BAD_FLAGS = ("closed", "delete", "doesnt_exist", "duplicate", "privatevenue", "inappropriate")


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------------------------------------ download
def token() -> str:
    """The Hugging Face read token: HF_TOKEN, else the Keychain item (account deals-api, service hf-token). Never
    printed."""
    t = (os.environ.get("HF_TOKEN") or "").strip()
    if t:
        return t
    try:
        return subprocess.run(["security", "find-generic-password", "-a", "deals-api", "-s", "hf-token", "-w"],
                              capture_output=True, text=True, timeout=20, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("no Hugging Face token (HF_TOKEN or Keychain item deals-api/hf-token)") from None


def _auth() -> dict:
    return {"Authorization": "Bearer " + token()}


def releases() -> list[str]:
    """The dataset's releases, oldest first (dt=YYYY-MM-DD folders)."""
    r = _tp.request(HF_API + "/tree/main/release", PURPOSE, headers=_auth(), timeout=60)
    return sorted(x["path"].split("dt=", 1)[1] for x in json.loads(r.body) if x.get("type") == "directory")


def _files(release: str, kind: str) -> list[dict]:
    r = _tp.request(f"{HF_API}/tree/main/release/dt%3D{release}/{kind}/parquet", PURPOSE, headers=_auth(), timeout=60)
    return [x for x in json.loads(r.body) if x.get("type") == "file"]


def download(release: str | None = None, log=_log) -> dict:
    """Every file of the release not already on disk at its listed size. Returns {release, files, fetched, bytes}."""
    release = release or releases()[-1]
    d = FSQ_DIR / release
    d.mkdir(parents=True, exist_ok=True)
    out = {"release": release, "dir": str(d), "files": 0, "fetched": 0, "bytes": 0}
    want = [("NOTICE.txt", None)] + [(x["path"], x.get("size")) for k in ("categories", "places") for x in
                                     _files(release, k)]
    for path, size in want:
        dest = d / ("categories.parquet" if "/categories/" in path else path.rsplit("/", 1)[-1])
        out["files"] += 1
        if dest.exists() and (size is None or dest.stat().st_size == size):
            continue
        part = dest.with_suffix(dest.suffix + ".part")
        with open(part, "wb") as f:
            _tp.request(HF_FILE + path, PURPOSE, headers=_auth(), timeout=900, sink=f)
        if size is not None and part.stat().st_size != size:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"{path}: size {part.stat().st_size if part.exists() else 0} != {size}")
        part.rename(dest)
        out["fetched"] += 1
        out["bytes"] += dest.stat().st_size
        log(f"  fsq: {dest.name} ({dest.stat().st_size / 1e6:.0f} MB)")
    return out


# ------------------------------------------------------------------------------------------------ extract
def amenity_of(labels: list[str]) -> str | None:
    """Our amenity for a place's PRIMARY category label (the first of fsq_category_ids), or None when it is not a
    kind we serve (a hotel with a bar as its second category is a hotel)."""
    lab = next((x for x in labels if x), None)
    if not lab:
        return None
    for prefix, am in AMENITY_RULES:
        if lab == prefix or lab.startswith(prefix + " > "):
            return am
    return None


def extract_path(release: str) -> Path:
    return FSQ_DIR / release / "us_food.sqlite"


def latest_local() -> str | None:
    """The newest release with an extract on disk."""
    got = sorted(p.parent.name for p in FSQ_DIR.glob("*/us_food.sqlite")) if FSQ_DIR.exists() else []
    return got[-1] if got else None


def extract(release: str, log=_log) -> dict:
    """The US food and drink places of a downloaded release into extract_path(release) (rebuilt each time)."""
    import duckdb
    d = FSQ_DIR / release
    files = sorted(d.glob("places_*.parquet"))
    if not files or not (d / "categories.parquet").exists():
        raise FileNotFoundError(f"{d}: release not downloaded (jobs fsq download)")
    rel_day = date.fromisoformat(release)
    cutoff = (rel_day - timedelta(days=MAX_AGE_D)).isoformat()
    db = duckdb.connect()
    cats = {r[0]: r[1:] for r in db.execute(
        f"SELECT category_id, category_name, category_label FROM read_parquet('{d / 'categories.parquet'}')").fetchall()}
    served = {k for k, (_, label) in cats.items() if amenity_of([label])}
    t0 = time.monotonic()
    rows = db.execute(f"""
        SELECT fsq_place_id, name, CAST(latitude AS DOUBLE), CAST(longitude AS DOUBLE), address, locality, region, postcode, tel, website,
               facebook_id, instagram, twitter, fsq_category_ids, CAST(date_refreshed AS VARCHAR),
               CAST(date_created AS VARCHAR)
        FROM read_parquet([{", ".join(repr(str(f)) for f in files)}])
        WHERE country = 'US' AND date_closed IS NULL AND CAST(date_refreshed AS VARCHAR) >= '{cutoff}'
          AND latitude IS NOT NULL AND longitude IS NOT NULL
          AND len(fsq_category_ids) > 0 AND fsq_category_ids[1] IN (SELECT unnest(?::VARCHAR[]))
          AND NOT list_has_any(coalesce(unresolved_flags, []::VARCHAR[]), ?::VARCHAR[])
    """, [sorted(served), list(BAD_FLAGS)]).fetchall()
    log(f"  fsq: {len(rows):,} US food and drink records read in {time.monotonic() - t0:.0f} s")
    out_p = extract_path(release)
    tmp = out_p.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute("CREATE TABLE place (id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, tile TEXT, amenity TEXT, "
                "cats TEXT, addr TEXT, phone TEXT, website TEXT, socials TEXT, refreshed TEXT, created TEXT)")
    con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    n, kept = 0, {}
    batch = []
    for (pid, name, lat, lon, addr, loc, reg, pc, tel, web, fb, ig, tw, cids, refreshed, created) in rows:
        names = [cats[c][1] for c in (cids or []) if c in cats]
        am = amenity_of(names[:1])
        if not am or not (name or "").strip():
            continue
        socials = [u for u in ((f"https://www.facebook.com/{fb}" if fb else None),
                               (f"https://www.instagram.com/{ig}" if ig else None),
                               (f"https://twitter.com/{tw}" if tw else None)) if u]
        full_addr = ", ".join(x for x in (addr, loc, " ".join(y for y in (reg, pc) if y)) if x)
        batch.append((pid, name.strip()[:200], lat, lon, V.tile_of(lat, lon), am, json.dumps(names[:3]), full_addr,
                      L._phone(tel), (web or "").strip() or None, json.dumps(socials) if socials else None,
                      (refreshed or "")[:10], (created or "")[:10]))
        kept[am] = kept.get(am, 0) + 1
        n += 1
        if len(batch) >= 50_000:
            con.executemany("INSERT OR REPLACE INTO place VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
            batch.clear()
    con.executemany("INSERT OR REPLACE INTO place VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
    con.execute("CREATE INDEX place_tile ON place(tile)")
    info = {"release": release, "food_records": len(rows), "kept": n, "by_amenity": kept, "cutoff": cutoff,
            "licence": LICENSE, "notice": NOTICE_URL, "built_at": store.now_iso()}
    con.executemany("INSERT INTO meta VALUES (?,?)", [(k, json.dumps(v)) for k, v in info.items()])
    con.commit()
    con.close()
    tmp.replace(out_p)
    return info


# ------------------------------------------------------------------------------------------------ apply
_EXTRACT_CON: dict[str, sqlite3.Connection] = {}


def _extract_con(release: str) -> sqlite3.Connection:
    c = _EXTRACT_CON.get(release)
    if c is None:
        c = sqlite3.connect(f"file:{extract_path(release)}?mode=ro", uri=True, check_same_thread=False)
        c.row_factory = sqlite3.Row
        _EXTRACT_CON[release] = c
    return c


def places(release: str, tile: str) -> list[dict]:
    """The extract's records of one tile."""
    return [dict(r) for r in _extract_con(release).execute("SELECT * FROM place WHERE tile=?", (tile,))]


def _site_host(u: str | None) -> str:
    return L.host_of(u if not u or "//" in u else "http://" + u).removeprefix("www.")


_STREET_DROP = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west", "st", "street", "ave",
                "avenue", "rd", "road", "blvd", "boulevard", "dr", "drive", "ln", "lane", "way", "pl", "place", "ct",
                "court", "pkwy", "parkway", "hwy", "highway", "ter", "terrace", "cir", "circle", "the"}
_UNIT = re.compile(r"\b(?:ste|suite|unit|apt|#|space|spc|bldg)\.?\s*#?\s*([a-z0-9-]+)", re.I)
SAME_ADDR_M = 60         # an existing venue this close with the same street address (and no other unit) is this place


def addr_key(addr: str | None) -> tuple[str, str | None] | None:
    """("1303 fremont", unit or None) from "1303 NE Fremont St, Portland, OR 97212"; None without a house number."""
    first = (addr or "").split(",")[0].lower()
    m = re.match(r"\s*(\d+[a-z]?)\s+(.+)", first)
    if not m:
        return None
    unit = _UNIT.search(m.group(2))
    street = _UNIT.sub(" ", m.group(2))
    words = [w for w in re.findall(r"[a-z0-9]+", street) if w not in _STREET_DROP]
    if not words:
        return None
    return f"{m.group(1)} {' '.join(words[:2])}", (unit.group(1).lower() if unit else None)


def _same_address(a, b) -> bool:
    return bool(a and b and a[0] == b[0] and (a[1] is None or b[1] is None or a[1] == b[1]))


def _host_core(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").rsplit(".", 1)[0])


_INSERT_NEW = V._INSERT.replace("INSERT OR REPLACE", "INSERT OR IGNORE")   # never over a surviving fsq/<id> row


def apply(con, recs: list[dict], release: str, box, loaded: set[str] | None = None, view: dict | None = None,
          upsert_brands: bool = True) -> dict:
    """The layer over the box (see the module doc). Caller commits. `view` (replace_tile): the store as it will be once
    the records' previous run is taken back, so matching never sees this layer's own earlier writes: `gone` venue ids
    (left out), `site_back` {venue_id: website after the undo}, `phone_drop` venue ids whose fsq phone goes.
    upsert_brands=False: the brand keys are returned in out["_brands"] for the caller to recount after its writes."""
    view = view or {}
    gone, site_back, phone_drop = view.get("gone", set()), view.get("site_back", {}), view.get("phone_drop", set())
    pad = DUP_M / 111_000
    near = [v for v in L._venues_in(con, (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad))
            if v["venue_id"] not in gone]
    for v in near:
        if v["venue_id"] in site_back:
            v["website"] = site_back[v["venue_id"]]
    vids = [v["venue_id"] for v in near]
    phone_of: dict[str, str] = {}
    for i in range(0, len(vids), 500):
        part = vids[i:i + 500]
        for vid, ph, layer in con.execute(f"SELECT venue_id, value, layer FROM venue_facts WHERE field='phone' AND "
                                          f"venue_id IN ({','.join('?' * len(part))})", part):
            if not (layer == LAYER and vid in phone_drop):
                phone_of.setdefault(vid, ph)
    addr_of: dict[str, str] = {}
    for i in range(0, len(vids), 500):           # (layers._venues_in reads no address)
        part = vids[i:i + 500]
        addr_of.update(con.execute(f"SELECT venue_id, addr FROM venues WHERE venue_id IN ({','.join('?' * len(part))})",
                                   part).fetchall())
    for v in near:
        v["_phone"] = phone_of.get(v["venue_id"])
        v["addr"] = addr_of.get(v["venue_id"])
    idx = L.Index(near)
    if loaded is None:
        loaded = {r[0] for r in con.execute("SELECT tile FROM venue_tiles WHERE status='ok'")}
    refused = {(r[0], r[1]) for r in con.execute("SELECT venue_id, value FROM venue_facts WHERE field='website_refused'")}
    geo = L.place_words(con, box)
    new_cut = (date.fromisoformat(release) - timedelta(days=NEW_MAX_AGE_D)).isoformat()
    out = {"places": len(recs), "matched": 0, "matched_twin": 0, "matched_phone": 0, "websites": 0,
           "websites_replaced": 0, "phones": 0, "added": 0, "added_with_site": 0, "dup_skipped": 0, "stale": 0,
           "no_contact": 0, "no_site": 0, "same_address": 0, "non_venue": 0, "unloaded_tile": 0, "outside_us": 0, "foreign_refused": 0}
    brands = {}
    for p in recs:                   # (the caller passes the box's records: apply_tile those of its tile)
        site_in = p.get("website")
        sites = [u if "//" in u else "http://" + u for u in [site_in] if u]
        own = [u for u in sites if L._own_site(u)]
        host = _site_host(own[0]) if own else ""
        v = idx.match(p["name"], p["lat"], p["lon"], MATCH_M)
        how = "name"
        if not v:
            twins = [x for _, x in idx.near(p["lat"], p["lon"], L.TWIN_M) if L._twin_name(p["name"], x["name"], geo)]
            if len(twins) == 1:
                v, how = twins[0], "twin"
        if not v and (p.get("phone") or host):
            same = [x for _, x in idx.near(p["lat"], p["lon"], PHONE_M)
                    if ((p.get("phone") and x.get("_phone") == p["phone"]) or (host and _site_host(x.get("website")) ==
                                                                              host))
                    and L._resembles(p["name"], x["name"], geo)]
            if len(same) == 1:
                v, how = same[0], "phone"
        ref = f"{p['id']} fsq:{LICENSE}"
        if v:
            out["matched"] += 1
            out["matched_twin"] += how == "twin"
            out["matched_phone"] += how == "phone"
            fit = [u for u in own if L._site_fits(u, v["name"]) or (how == "name" and L._site_fits(u, p["name"]))]
            here = {"name": v["name"], "lat": p["lat"], "lon": p["lon"]}
            site = next((u for u in fit if not L.foreign_site(u, here)
                         and (v["venue_id"], L.refused_key(u)) not in refused), None)
            old = v.get("website")
            old_own = bool(old) and L._own_site(old if "//" in old else "http://" + old)
            out["foreign_refused"] += bool(fit) and site is None and not old_own
            if site and not old_own:
                if old and L.far_by_pages(con, v, site):
                    site = None
                else:
                    con.execute("UPDATE venues SET website=? WHERE venue_id=? AND (website IS NULL OR website='' OR "
                                "website=?)", (site, v["venue_id"], old or ""))
                    if old:
                        L._fact(con, v["venue_id"], "website_prev", old, LAYER, release, ref)
                        out["websites_replaced"] += 1
                    L._fact(con, v["venue_id"], "website", site, LAYER, release, ref)
                    v["website"] = site
                    out["websites"] += 1
            if p.get("phone") and not v.get("_phone"):
                L._fact(con, v["venue_id"], "phone", p["phone"], LAYER, release, ref)
                v["_phone"] = p["phone"]
                out["phones"] += 1
            continue
        # ---- a place the map lacks
        if (p.get("refreshed") or "") < new_cut:
            out["stale"] += 1
            continue
        if L.non_venue_org(p["name"]) or L._CORPORATE.search(p["name"]):
            out["non_venue"] += 1
            continue
        site = next((u for u in own if L._site_fits(u, p["name"])
                     and not L.foreign_site(u, {"name": p["name"], "lat": p["lat"], "lon": p["lon"]})), None)
        if not site:
            # (2026-12-15, orchestrator after the blind read) a new venue needs its own website: deals come from sites,
            # and the read's doubt was almost all phone-only records at another venue's address. Phone-only places
            # wait for a stricter rule (no_site counts them)
            out["no_site" if p.get("phone") else "no_contact"] += 1
            continue
        if V.tile_of(p["lat"], p["lon"]) not in loaded:
            out["unloaded_tile"] += 1
            continue
        if any(L._resembles(p["name"], x["name"], geo) or (host and _site_host(x.get("website")) == host) or
               (p.get("phone") and x.get("_phone") == p["phone"]) for _, x in idx.near(p["lat"], p["lon"], DUP_M)):
            out["dup_skipped"] += 1
            continue
        # (2026-12-15, second blind read) the doubt left was one shape: a record at the exact street address of a venue
        # under another name (a successor or former tenant, a virtual brand in another's kitchen), or a site whose
        # host contains the venue's ("shinmyungbbq.com" / "ordershinmyungbbq.com"). Both are left to the map's venue;
        # a different unit number at one address (strip malls, food halls) is still a place of its own
        ak = addr_key(p.get("addr"))
        hc = _host_core(_site_host(site))
        near_x = [x for _, x in idx.near(p["lat"], p["lon"], SAME_ADDR_M)]
        if any(_same_address(ak, addr_key(x.get("addr"))) for x in near_x) or \
                (len(hc) >= 6 and any((c := _host_core(_site_host(x.get("website")))) and len(c) >= 6 and (hc in c or c in hc)
                                      for x in near_x)):
            out["same_address"] += 1
            continue
        if not _scope.in_us(p["lat"], p["lon"]):
            out["outside_us"] += 1
            continue
        vid = "fsq/" + p["id"]
        bk = V.brand_key_for(p["name"], None)
        brands[bk] = p["name"]
        row = {"venue_id": vid, "name": p["name"][:200], "norm_name": _brands.norm_name(p["name"]), "brand_key": bk,
               "amenity": p["amenity"], "cuisine": None, "lat": p["lat"], "lon": p["lon"],
               "cell": store.cell_of(p["lat"], p["lon"]), "website": site, "opening_hours": None,
               "addr": p.get("addr") or "", "source": LAYER, "fetched_at": store.now_iso()}
        con.execute(_INSERT_NEW, [row[c] for c in V._COLS])
        con.execute("UPDATE venues SET h3=? WHERE venue_id=? AND source=?", (store.h3_cell(p["lat"], p["lon"]), vid,
                                                                             LAYER))
        L._fact(con, vid, "added", p["id"], LAYER, release, ref)
        if p.get("phone"):
            L._fact(con, vid, "phone", p["phone"], LAYER, release, ref)
        if not site and p.get("socials"):
            L._fact(con, vid, "socials", p["socials"], LAYER, release, ref)
        row["_phone"] = p.get("phone")
        idx.add(row)
        out["added"] += 1
        out["added_with_site"] += bool(site)
    if upsert_brands:
        V._upsert_brands(con, {k: n for k, n in brands.items() if k})
    else:
        out["_brands"] = {k: n for k, n in brands.items() if k}
    return out


class _Staged:
    """Reads go to the store; writes are kept for the swap (replace_tile), so matching holds no write lock."""

    def __init__(self, con):
        self.con, self.ops = con, []

    def execute(self, sql: str, args=()):
        if re.match(r"\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I):
            self.ops.append((sql, args))
            return None
        return self.con.execute(sql, args)


def _pid(ref: str | None) -> str:
    return (ref or "").split(" ", 1)[0]


def _owned_facts(con, pids: set[str], own, release: str) -> list[dict]:
    """The layer's facts a replace of this tile takes back: those of its records (any venue, also one across the
    tile's edge), and those on venues inside the tile whose record is no longer in the release (gone or moved)."""
    s, w, n, e = own
    inside = [r[0] for r in con.execute("SELECT venue_id FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                                        (s, n, w, e))]
    rows = []
    for i in range(0, len(inside), 500):
        part = inside[i:i + 500]
        rows += [dict(r) for r in con.execute(
            "SELECT f.venue_id, f.field, f.value, f.ref, v.lat, v.lon, v.website, v.source, v.brand_key FROM "
            f"venue_facts f JOIN venues v USING(venue_id) WHERE f.layer=? AND f.venue_id IN ({','.join('?' * len(part))})",
            [LAYER] + part)]
    out = [r for r in rows if _pid(r["ref"]) in pids or not _in_release(release, _pid(r["ref"]))]
    if pids:
        seen = {(r["venue_id"], r["field"]) for r in out}
        ids = sorted(pids)
        for i in range(0, len(ids), 400):
            part = ids[i:i + 400]
            for r in con.execute(
                    "SELECT f.venue_id, f.field, f.value, f.ref, v.lat, v.lon, v.website, v.source, v.brand_key FROM "
                    "venue_facts f LEFT JOIN venues v USING(venue_id) WHERE f.layer=? AND substr(f.ref, 1, "
                    f"instr(f.ref || ' ', ' ') - 1) IN ({','.join('?' * len(part))})", [LAYER] + part):
                if (r["venue_id"], r["field"]) not in seen:
                    out.append(dict(r))
    return out


def _in_release(release: str, pid: str) -> bool:
    try:
        return _extract_con(release).execute("SELECT 1 FROM place WHERE id=?", (pid,)).fetchone() is not None
    except sqlite3.Error:
        return True                  # no extract to ask: never take a fact back for that


def _view_of(con, facts: list[dict]) -> dict:
    """What the store looks like once `facts` are taken back (read only)."""
    added = {f["venue_id"] for f in facts if f["field"] == "added" and f["source"] == LAYER}
    hang = set()
    ids = sorted(added)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        hang.update(r[0] for r in con.execute(f"SELECT DISTINCT venue_id FROM deals WHERE venue_id IN "
                                              f"({','.join('?' * len(part))})", part))
    prev = {f["venue_id"]: f["value"] for f in facts if f["field"] == "website_prev"}
    site_back = {f["venue_id"]: prev.get(f["venue_id"]) for f in facts
                 if f["field"] == "website" and f["website"] == f["value"]}
    return {"gone": added - hang, "kept": added & hang, "site_back": site_back,
            "phone_drop": {f["venue_id"] for f in facts if f["field"] == "phone"}}


def _take_back(con, facts: list[dict], view: dict) -> dict:
    """The writes of the undo (caller's transaction): websites restored, added venues without deals deleted, the
    facts deleted (a kept venue keeps its 'added' fact)."""
    n_site = 0
    for vid, back in view["site_back"].items():
        cur = next(f["value"] for f in facts if f["venue_id"] == vid and f["field"] == "website")
        n_site += con.execute("UPDATE venues SET website=? WHERE venue_id=? AND website=?", (back, vid, cur)).rowcount
    gone = sorted(view["gone"])
    for i in range(0, len(gone), 500):
        part = gone[i:i + 500]
        con.execute(f"DELETE FROM venues WHERE venue_id IN ({','.join('?' * len(part))}) AND source=?", part + [LAYER])
    for f in facts:
        if f["field"] == "added" and f["venue_id"] in view["kept"]:
            continue
        con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field=? AND layer=?", (f["venue_id"], f["field"], LAYER))
    return {"websites_removed": n_site, "venues_removed": len(gone)}


def _orphans(con, ids) -> int:
    """Rows of venues the swap removed for good (not added back): their other layers' facts (site checks), their
    screening rows and site identities."""
    ids = sorted(ids)
    left = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        have = {r[0] for r in con.execute(f"SELECT venue_id FROM venues WHERE venue_id IN "
                                          f"({','.join('?' * len(part))})", part)}
        left += [x for x in part if x not in have]
    n = 0
    for i in range(0, len(left), 500):
        part = left[i:i + 500]
        q = ",".join("?" * len(part))
        n += con.execute(f"DELETE FROM venue_facts WHERE venue_id IN ({q})", part).rowcount
        n += con.execute(f"DELETE FROM page_watch WHERE scope='venue' AND owner IN ({q})", part).rowcount
        n += con.execute(f"DELETE FROM venue_site_identity WHERE venue_id IN ({q})", part).rowcount
    return n


def replace_tile(con, tile: str, release: str | None = None, loaded: set[str] | None = None,
                 dry_run: bool = False) -> dict | None:
    """The layer over one loaded tile, replacing its previous run there in ONE short write transaction: the matching
    runs first, read only, against the store as it will be after the undo (`_view_of`); then the undo and the new
    writes are applied together and committed, so the map never shows the tile without its Foursquare venues.
    dry_run: nothing written (works on a read-only connection). None when no extract is on disk."""
    release = release or latest_local()
    if not release:
        return None
    box = V.tile_bounds(tile)
    own = (box[0], box[1], box[2] - 1e-9, box[3] - 1e-9)
    recs = places(release, tile)
    facts = _owned_facts(con, {r["id"] for r in recs}, own, release)
    view = _view_of(con, facts)
    st = _Staged(con)
    r = apply(st, recs, release, box, loaded, view=view, upsert_brands=False)
    brands = r.pop("_brands", {})
    r.update(websites_removed=len(view["site_back"]), venues_removed=len(view["gone"]))
    if dry_run:
        return {**r, "release": release}
    t0 = time.monotonic()
    try:
        und = _take_back(con, facts, view)
        for sql, args in st.ops:
            con.execute(sql, args)
        r["orphan_rows"] = _orphans(con, view["gone"])
        # (2026-12-14, review of #256) the take-back and re-add of the tile's Foursquare venues brings back a stale
        # website / name the site finder replaced: its pins are put back in the same transaction (apply_tile and
        # backfill both come through here)
        from . import site_finder as _sf
        r["pins_kept"] = _sf.reapply_pins(con, own)
        gone_brands = {f["brand_key"] for f in facts if f["field"] == "added" and f["brand_key"]}
        V._upsert_brands(con, {**{k: None for k in gone_brands}, **brands})
        con.commit()
    except BaseException:
        con.rollback()
        raise
    r.update(und)
    r["lock_s"] = round(time.monotonic() - t0, 3)
    return {**r, "release": release}


def apply_tile(con, tile: str, release: str | None = None, loaded: set[str] | None = None) -> dict | None:
    """(kept for callers) replace_tile."""
    return replace_tile(con, tile, release, loaded)


def undo_all(con) -> dict:
    """Every write of the layer taken back (`jobs fsq undo`), one transaction; brand counts and orphans settled."""
    facts = [dict(r) for r in con.execute(
        "SELECT f.venue_id, f.field, f.value, f.ref, v.website, v.source, v.brand_key FROM venue_facts f LEFT JOIN "
        "venues v USING(venue_id) WHERE f.layer=?", (LAYER,))]
    view = _view_of(con, facts)
    try:
        out = _take_back(con, facts, view)
        out["orphan_rows"] = _orphans(con, view["gone"])
        V._upsert_brands(con, {f["brand_key"]: None for f in facts if f["field"] == "added" and f["brand_key"]})
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return out


def backfill(con, tiles: list[str] | None = None, release: str | None = None, dry_run: bool = False,
             log=_log) -> dict:
    """replace_tile over every loaded tile (or `tiles`): one short write transaction per tile, so the server and other
    jobs are never kept waiting, and a re-run replaces tile by tile (the map never loses the layer mid-run).
    dry_run: read only, nothing written (each tile is judged against the store as it is, so counts near tile edges
    can differ slightly from a real run's)."""
    release = release or latest_local()
    if not release:
        raise FileNotFoundError("no Foursquare extract on disk (jobs fsq download, then jobs fsq extract)")
    loaded = {r[0] for r in con.execute("SELECT tile FROM venue_tiles WHERE status='ok'")}
    todo = sorted(loaded if tiles is None else set(tiles) & loaded)
    tot: dict = {"tiles": 0, "release": release, "max_lock_s": 0.0}
    t0 = time.monotonic()
    for i, t in enumerate(todo, 1):
        r = replace_tile(con, t, release, loaded, dry_run=dry_run) or {}
        r.pop("release", None)
        tot["max_lock_s"] = max(tot["max_lock_s"], r.pop("lock_s", 0.0))
        for k, n in r.items():
            if isinstance(n, int):
                tot[k] = tot.get(k, 0) + n
        tot["tiles"] += 1
        if i % 500 == 0:
            log(f"  fsq: {i:,}/{len(todo):,} tiles, +{tot.get('added', 0):,} venues, +{tot.get('websites', 0):,} "
                f"websites ({time.monotonic() - t0:.0f} s)")
    tot["wall_s"] = round(time.monotonic() - t0, 1)
    return tot


def us_counts(release: str | None = None) -> dict:
    """Counts of the extract: records, with a website, with a phone, by amenity."""
    release = release or latest_local()
    c = _extract_con(release)
    n, w, ph = c.execute("SELECT COUNT(*), SUM(website IS NOT NULL), SUM(phone IS NOT NULL) FROM place").fetchone()
    return {"release": release, "places": n, "with_website": w, "with_phone": ph,
            "by_amenity": dict(c.execute("SELECT amenity, COUNT(*) FROM place GROUP BY 1 ORDER BY 2 DESC").fetchall())}


# ------------------------------------------------------------------------------------------------ blind audit
AUDIT_MODEL = "opus"
AUDIT_NEAR_M = 250
_AUDIT_SCHEMA = {"type": "object", "properties": {
    "same_as": {"type": "string", "description": "the number of the listed place that is the same business, 'none', "
                                                  "or 'unclear'"},
    "why": {"type": "string"}}, "required": ["same_as", "why"]}
_MATCH_SCHEMA = {"type": "object", "properties": {
    "same": {"type": "string", "enum": ["yes", "no", "unclear"]}, "why": {"type": "string"}},
    "required": ["same", "why"]}


def _desc(v: dict, phone: str | None) -> str:
    return (f"name: {v['name']}; address: {v.get('addr') or '-'}; website: {v.get('website') or '-'}; "
            f"phone: {phone or '-'}; kind: {v.get('amenity') or '-'}")


def audit_sample(con, n: int = 100, seed: int = 20261214) -> dict:
    """Two blind samples of the layer's decisions on a store, for a reader who is not told them: n venues the layer
    ADDED (with every other venue within AUDIT_NEAR_M, nearest first, at most 8: is the new place one of them?) and
    n venues the layer LENT a website to (the map venue and the Foursquare record: one business?)."""
    import random
    rnd = random.Random(seed)
    phone = {r[0]: r[1] for r in con.execute("SELECT venue_id, value FROM venue_facts WHERE field='phone'")}
    added = [dict(r) for r in con.execute("SELECT * FROM venues WHERE source='fsq'")]
    rnd.shuffle(added)
    items = []
    for v in added[:n]:
        d = AUDIT_NEAR_M / 111_000
        near = [dict(r) for r in con.execute(
            "SELECT * FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND venue_id != ?",
            (v["lat"] - d, v["lat"] + d, v["lon"] - d * 1.3, v["lon"] + d * 1.3, v["venue_id"]))]
        near = sorted(((store.haversine_m(v["lat"], v["lon"], x["lat"], x["lon"]), x) for x in near),
                      key=lambda t: t[0])
        near = [(round(m), x) for m, x in near if m <= AUDIT_NEAR_M][:8]
        items.append({"kind": "added", "venue_id": v["venue_id"], "new": _desc(v, phone.get(v["venue_id"])),
                      "near": [f"{i + 1}. ({m} m away) " + _desc(x, phone.get(x["venue_id"]))
                               for i, (m, x) in enumerate(near)],
                      "near_ids": [x["venue_id"] for _, x in near]})
    lent = [dict(r) for r in con.execute(
        "SELECT v.*, f.ref FROM venue_facts f JOIN venues v USING(venue_id) WHERE f.layer='fsq' AND "
        "f.field='website' AND v.source != 'fsq'")]
    rnd.shuffle(lent)
    rel = latest_local()
    for v in lent[:n]:
        pid = (v.get("ref") or "").split(" ")[0]
        r = _extract_con(rel).execute("SELECT * FROM place WHERE id=?", (pid,)).fetchone() if rel else None
        if not r:
            continue
        r = dict(r)
        items.append({"kind": "lent", "venue_id": v["venue_id"], "map": _desc({**v, "website": None},
                                                                             phone.get(v["venue_id"])),
                      "record": _desc({**r, "amenity": r["amenity"]}, r.get("phone")),
                      "dist_m": round(store.haversine_m(v["lat"], v["lon"], r["lat"], r["lon"]))})
    return {"seed": seed, "items": items}


def audit_read(items: list[dict], model: str = AUDIT_MODEL, workers: int = 6, log=_log) -> list[dict]:
    """The blind reader (`claude -p` on the subscription, no tools): each item judged on its own text only."""
    from concurrent.futures import ThreadPoolExecutor
    from .. import llm

    def one(it):
        if it["kind"] == "added":
            prompt = ("A places database is checked for duplicate entries. Below is a NEW place and the places already "
                      "listed near it. Is the NEW place the same business (the same restaurant, bar or cafe at this "
                      "spot, perhaps under a slightly different name, a former name or a franchise branch name) as "
                      "one of the listed places? Different businesses that share a building, a food hall or a "
                      "street are NOT the same. Answer with the listed number, 'none', or 'unclear' if the text "
                      "cannot tell.\n\nNEW: " + it["new"] + "\n\nLISTED NEARBY:\n" +
                      ("\n".join(it["near"]) or "(nothing within 250 m)"))
            schema = _AUDIT_SCHEMA
        else:
            prompt = ("Two records from different places databases, about " + str(it["dist_m"]) + " m apart. Are they "
                      "the same business (the same restaurant, bar or cafe at this spot)? A different business at the "
                      "same address is 'no'. Answer yes, no or unclear.\n\nA: " + it["map"] + "\nB: " +
                      it["record"])
            schema = _MATCH_SCHEMA
        try:
            return {**it, "verdict": llm.extract(prompt, schema, model=model, timeout=240, offpath=True)}
        except llm.LLMError as ex:
            return {**it, "verdict": None, "error": str(ex)[:200]}

    with ThreadPoolExecutor(max(1, workers)) as ex:
        out = list(ex.map(one, items))
    log(f"  fsq audit: {sum(1 for o in out if o.get('verdict'))}/{len(out)} read")
    return out


def audit_score(read: list[dict]) -> dict:
    """Precision of the layer's two decisions on the read sample, with Wilson 95% intervals."""
    from .eval_stats import wilson
    add = [o for o in read if o["kind"] == "added" and o.get("verdict")]
    distinct = sum(o["verdict"]["same_as"].strip().lower() == "none" for o in add)
    unclear_a = sum(o["verdict"]["same_as"].strip().lower() == "unclear" for o in add)
    judged_a = len(add) - unclear_a
    lent = [o for o in read if o["kind"] == "lent" and o.get("verdict")]
    same = sum(o["verdict"]["same"] == "yes" for o in lent)
    unclear_l = sum(o["verdict"]["same"] == "unclear" for o in lent)
    judged_l = len(lent) - unclear_l

    def ci(k, n):
        w = wilson(k, n) if n else (None, None, None)
        return [round(x * 100, 1) if x is not None else None for x in w]
    return {"added_read": len(add), "added_distinct": distinct, "added_unclear": unclear_a,
            "added_precision_pct": ci(distinct, judged_a),
            "lent_read": len(lent), "lent_same": same, "lent_unclear": unclear_l,
            "lent_precision_pct": ci(same, judged_l)}


# ------------------------------------------------------------------------------------------------ CLI
def add_parser(sub) -> None:
    p = sub.add_parser("fsq", help="Foursquare OS Places venue layer: download, extract, backfill, counts")
    p.add_argument("action", choices=["releases", "download", "extract", "backfill", "counts", "undo", "audit"])
    p.add_argument("--n", type=int, default=100, help="audit: venues per sample (added, lent)")
    p.add_argument("--seed", type=int, default=20261214)
    p.add_argument("--out", default=None, help="audit: JSON file for the items and verdicts")
    p.add_argument("--release", default=None, help="YYYY-MM-DD (default: newest; for backfill the newest extract)")
    p.add_argument("--dry-run", action="store_true", help="backfill: roll back at the end")
    p.add_argument("--no-backup", action="store_true", help="backfill / undo: skip the store backup (a copy)")


def cli(a) -> int:
    if a.action == "releases":
        print(json.dumps(releases()))
        return 0
    if a.action == "download":
        print(json.dumps(download(a.release), indent=1))
        return 0
    if a.action == "extract":
        print(json.dumps(extract(a.release or sorted(p.name for p in FSQ_DIR.iterdir() if p.is_dir())[-1]), indent=1))
        return 0
    if a.action == "counts":
        print(json.dumps(us_counts(a.release), indent=1))
        return 0
    if a.action == "audit":            # read-only on the store; blind reads on the subscription
        smp = audit_sample(store.connect(), a.n, a.seed)
        read = audit_read(smp["items"])
        score = audit_score(read)
        if a.out:
            Path(a.out).write_text(json.dumps({"seed": a.seed, "score": score, "items": read}, indent=1))
        print(json.dumps(score, indent=1))
        return 0
    from . import onboard
    if a.dry_run:
        # read only: a connection that cannot write, no lock, no backup (2026-12-15 review: a dry run on the live store
        # held the write lock for the whole run)
        con = sqlite3.connect(f"file:{store.DB}?mode=ro", uri=True, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            r = backfill(con, release=a.release, dry_run=True) if a.action == "backfill" else {"dry_run": "backfill only"}
        finally:
            con.close()
        print(json.dumps(r, indent=1))
        return 0
    con = store.connect()       # DEALFINDER_ATLAS_DB picks a copy; the live store is written under the morning lock
    try:
        with onboard.morning_lock(con):
            if not a.no_backup:
                _log(f"  fsq: backup {backup_named()}")
            r = undo_all(con) if a.action == "undo" else backfill(con, release=a.release)
    except onboard.Busy as ex:
        print(json.dumps({"stopped": f"busy: {ex}"}))
        return 0
    print(json.dumps(r, indent=1))
    return 0


def backup_named(day: str | None = None) -> str:
    """The store copied to data/backups/atlas-pre-fsq-<day>.db before the layer writes: a name jobs.backup_db's
    rotation never matches, so it is kept until removed by hand. One a day: a later run that day keeps the first."""
    d = store.DB.parent / "backups"
    d.mkdir(exist_ok=True)
    dest = d / f"atlas-pre-fsq-{day or datetime.now(timezone.utc).strftime('%Y-%m-%d')}.db"
    if dest.exists():
        return f"{dest} (kept: today's copy exists)"
    tmp = dest.with_suffix(".db.part")
    tmp.unlink(missing_ok=True)
    try:
        dst = sqlite3.connect(tmp)
        try:
            with dst:
                store.connect().backup(dst)
        finally:
            dst.close()
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return str(dest)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    sys.exit(cli(ap.parse_args(["fsq"] + sys.argv[1:])))
