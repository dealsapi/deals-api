"""Site finder (docs/ATLAS.md "Site finder"; docs/DECISIONS.md 2026-12-04 "Site finder: Overture re-match + domain
guess"): a current own website for the independent venues of an onboarded area that have none on file, or whose
website on file is dead, parked or another business's (venue_state 'no_website_on_file', or 'unreadable' for dead /
parked / not_own_site). No LLM, no search API, no account.

Three free candidate sources, the first and last measured on 300 seeded venues (150 no website, 100 dead, 50 wrong site) on 2026-12-04:
  * overture  every Overture place in the cached food file of the venue's block (layers.CACHE, the same files the
              venue layer reads) within OVERTURE_R_M whose name resembles the venue's (layers._resembles), its own
              websites (layers._own_site). The layer itself lends a website only to its one confident match within
              80 m whose host carries the name (layers.apply_overture), so most of these were never tried.
  * fsq       (2026-12-25) the website of the Foursquare record of the venue's name within layers.OVERTURE_M (the extract the
              venue layer reads, atlas/fsq.py). The layer never replaces a website that failed its check. Kept only
              with the street or phone on the site, as a guess is.
  * guess     up to MAX_GUESSES domains from the name ("casayari.com", "lacaletany.com", "eatasiabuffet.com"), only
              those whose name resolves in DNS are fetched.
A one-search-per-venue web search found 4% (directories crowd the results) and the search APIs' terms forbid storing
what they return; Common Crawl's URL index can only confirm a domain already guessed. Both were left out.

Every candidate is fetched once by our own fetcher (layers._factory: verify._get, honest User-Agent, robots.txt, the
refusal ladder) and accepted only when ALL of these hold:
  1. layers.page_verdict says 'ok' (live, not parked / spam / closed / a bot wall, names the venue, not elsewhere);
  2. the venue's core name (brands.core_name, 4+ letters) is in the site's host or its <title> / og:site_name: a
     page_verdict pass on one distinctive word let "Sullivan's Castle Island" stand for Sullivan's Tap;
  3. the site says where the venue is: its street or phone (EVIDENCE 'street'), else its city, neighbourhood, an area
     ZIP or area code (layers.placed: 'placed'), on the home page or up to two contact / locations pages; (2026-12-07)
     a GUESSED domain only with its street or phone (guess_ok: 'placed' guesses were the venue's own in about 4 of
     10 judged); `jobs sitefinder-recheck` re-judges the 'placed' guesses written before;
  4. no other domain passes at the same strength (else 'ambiguous': nothing is written).
On the sample it found 19% / 11% / 18% of the three groups; 46 of the 48 sites it accepted were right (hand-checked).

--apply (under the morning lock) writes venues.website, fact website / layer 'sitefinder' (release: the method,
ref: the evidence), fact website_prev / 'sitefinder' (the address it replaced, '' for none) and fact site_check 'ok' /
'sitecheck' for the new address, so the next screen or refresh reads it like any checked site. --undo puts back every
address the finder wrote that the venue still holds. The dry run (default) fetches and reports, and writes nothing.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import html as _html
import json
import os
import re
import socket
import time
import unicodedata

from . import layers, steady, store, venues as V
from .verify import host_of

LAYER = "sitefinder"
OVERTURE_R_M = 150               # Overture and the map can place one business ~100 m apart (corner lots, malls)
SHORT_GUESS = 8                  # a guessed domain label shorter than this needs the venue's street or phone on it
MAX_GUESSES = 8                  # domains guessed per venue (the sample's hits came from the first five)
DNS_THREADS = 16
CONCURRENCY = 4                  # sites in flight
PAGE_TIMEOUT_S = 12.0
UNREADABLE_TARGETS = ("dead", "parked", "not_own_site")     # venue_state 'unreadable' reasons a new address can fix
# the city's own short forms in venues' domains ("lacaletany.com", "clarkwoodhtx.com"); any other city: its squashed
# name ("tucson")
CITY_SUFFIX = {"new york": ("nyc", "ny"), "los angeles": ("la",), "san diego": ("sd", "sandiego"),
               "houston": ("houston", "htx"), "chicago": ("chicago", "chi"), "washington": ("dc",),
               "boston": ("boston",), "philadelphia": ("philly",), "atlanta": ("atl", "atlanta"),
               "miami": ("miami",), "dallas": ("dallas",), "phoenix": ("phx", "phoenix"),
               "las vegas": ("lv", "vegas"), "paradise": ("lv", "vegas"), "san francisco": ("sf",)}


def _sq(x: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _html.unescape(x or "").lower())


def _ascii(name: str) -> str:
    return unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()


def _base_name(name: str) -> str:
    """The name without a branch label after a dash ("Slowpokes - Memorial")."""
    return re.sub(r"\s+[-–|]\s+.*$", "", _ascii(name))


def core(name: str) -> str:
    from .. import brands as B
    return _sq(B.core_name(_base_name(name)))


def guesses(name: str, city: str | None = None) -> list[str]:
    """Up to MAX_GUESSES domains a venue of this name in this city might use, likeliest first: the whole name, its
    core (no 'the', no trailing 'bar' / 'grill' / 'kitchen'), then core + the city's short form, 'eat' + core, core +
    'restaurant', the .net and a 'the' form. Pure."""
    from .. import brands as B
    n = _base_name(name)
    full = _sq(re.sub(r"^the\s+", "", B.norm_name(n)))     # the word only: "Theory Bar" is theorybar.com
    c = core(name)
    bases = [b for b in dict.fromkeys((full, c)) if len(b) >= 4]
    if not bases:
        return []
    out = [f"{b}.com" for b in bases]
    b = c if len(c) >= 4 else bases[0]
    key = (city or "").split(",")[0].strip().lower()
    suffixes = CITY_SUFFIX.get(key) or ((_sq(key),) if key else ())
    out += [f"{b}{s}.com" for s in suffixes[:2] if s]
    out += [f"eat{b}.com", f"{b}restaurant.com", f"{b}.net", f"the{b}.com"]
    return [d for d in dict.fromkeys(out) if len(d.split(".")[0]) <= 63][:MAX_GUESSES]


# (2026-12-10, docs/DECISIONS.md "Site finder: wider guesses") more spellings a venue's own domain takes, tried after
# guesses(): core + its kind ("rosiesbar.com", "lunatacos.com"), core + the full city name or state, a hyphenated
# name, .co / .us / .net forms. Each still needs the venue's name and its street or phone on the site (guess_ok), so a
# wider net costs DNS lookups and GETs, not precision. ATLAS_SITEFINDER_WIDE=0 turns it off
from ..switches import switch as _switch
WIDE = _switch("ATLAS_SITEFINDER_WIDE")
# (2026-12-14) the rebrand guesses (rebrand_names); ATLAS_SITEFINDER_REBRAND=0 turns them off
REBRAND = _switch("ATLAS_SITEFINDER_REBRAND")
MAX_WIDE = 14
_KIND_WORDS = {"bar": ("bar", "pub", "lounge"), "pub": ("pub", "bar", "tavern"), "restaurant": ("restaurant", "kitchen", "grill"),
               "cafe": ("cafe", "coffee"), "fast_food": ("grill", "kitchen"), "biergarten": ("beergarden", "biergarten"),
               "nightclub": ("club", "lounge")}
_CUISINE_WORDS = {"mexican": ("tacos", "cantina", "mexican"), "pizza": ("pizza", "pizzeria"), "sushi": ("sushi",),
                  "japanese": ("sushi", "ramen"), "italian": ("italian", "trattoria"), "thai": ("thai",),
                  "chinese": ("chinese",), "indian": ("indian",), "burger": ("burgers",), "barbecue": ("bbq",),
                  "korean": ("korean", "bbq"), "vietnamese": ("pho",), "seafood": ("seafood", "oysterbar"),
                  "american": ("grill", "tavern"), "mediterranean": ("grill",), "greek": ("greek",)}


_GENERIC = frozenset("bar pub grill restaurant kitchen cafe tavern lounge pizzeria pizza sushi taqueria cantina "
                     "bistro eatery diner tacos and".split())


def wide_guesses(v: dict, city: str | None = None) -> list[str]:
    """Up to MAX_WIDE more domains for venue row v (name, amenity, cuisine), none of guesses()'s. Pure."""
    from .. import brands as B
    n = _base_name(v.get("name") or "")
    c = core(v.get("name") or "")
    full = _sq(re.sub(r"^the\s+", "", B.norm_name(n)))
    if len(c) < 4 and len(full) < 4:
        return []
    b = c if len(c) >= 4 else full
    have = set(guesses(v.get("name") or "", city))
    kinds = list(_KIND_WORDS.get((v.get("amenity") or "").lower(), ()))
    for cu in re.split(r"[;,]", (v.get("cuisine") or "").lower()):
        kinds += list(_CUISINE_WORDS.get(cu.strip(), ()))
    # the name without its kind words and apostrophes ("Rosie's Taqueria" -> "rosies"), the stem a kind word joins
    words = [w for w in re.split(r"[^a-z0-9]+", _ascii(re.sub(r"['’]", "", re.sub(r"^the\s+", "", n, flags=re.I))).lower()) if w]
    stem = "".join(w for w in words if w not in _GENERIC) or b
    out = []
    if len(stem) >= 4:
        out += [f"{stem}{k}.com" for k in dict.fromkeys(kinds) if not stem.endswith(k)][:5]
        if stem != b:
            out.append(f"{stem}.com")
    key = (city or "").split(",")[0].strip().lower()
    st = ((city or "").split(",")[1].strip().lower() if "," in (city or "") else "")
    if key:
        out.append(f"{b}{_sq(key)}.com")
    if st and len(st) == 2:
        out.append(f"{b}{st}.com")
    if len(words) > 1:
        out.append("-".join(words) + ".com")
    out += [f"{full}.net" if full != b else None, f"{b}.co", f"{b}.us", f"{b}bar.com", f"{b}kitchen.com",
            f"{b}grill.com", f"the{full}.com" if full != b else None]
    return [d for d in dict.fromkeys(x for x in out if x) if d not in have and len(d.split(".")[0]) <= 63][:MAX_WIDE]


def short_guess(domain: str, city: str | None = None) -> bool:
    """A guessed domain that is a short word and nothing more (pearl.com, match.com, xochil.com): such a domain is
    usually someone else's, and a city name or area code on its page proves little, so it is kept only when the page
    gives the venue's street or phone. Long names (unclelouieg.com) and names with the city (alibinyc.com) are not
    short. Pure."""
    label = domain.split(".")[0]
    key = (city or "").split(",")[0].strip().lower()
    suffixes = CITY_SUFFIX.get(key) or ((_sq(key),) if key else ())
    return len(label) < SHORT_GUESS and not any(s and label.endswith(s) for s in suffixes)


def resolves(host: str) -> bool:
    """The host has an address in DNS (no request is sent to it). Tests replace this."""
    try:
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        return True
    except (OSError, UnicodeError):
        return False


# names that always resolve: when they do not, the fault is ours. On this Mac a lookup made without a free file handle or
# without a network gives the same error as a name that does not exist, so only a batch can tell (steady.check_batch)
KNOWN_GOOD = ("example.com", "iana.org", "wikipedia.org")


# ---------------------------------------------------------------------------------------------------- Overture
_OVT: dict = {}


def _overture_records(lat: float, lon: float) -> tuple[list[dict], str | None]:
    """Every named record of the cached Overture food file of the block holding (lat, lon), and the release; ([],
    None) when the block has no cached file (nothing is downloaded here: the venue layer fetches blocks)."""
    s, w, n, e = layers.region_of(V.tile_of(lat, lon))
    got = sorted(layers.CACHE.glob(f"overture_food_*_{s}_{w}_{n}_{e}.geojsonseq"))
    if not got:
        return [], None
    path = got[-1]
    if path not in _OVT:
        out = []
        with open(path) as f:
            for line in f:
                try:
                    ft = json.loads(line)
                    p = ft["properties"]
                    x, y = ft["geometry"]["coordinates"][:2]
                except (ValueError, KeyError, TypeError):
                    continue
                name = ((p.get("names") or {}).get("primary") or "").strip()
                if name:
                    out.append({"id": ft.get("id"), "name": name, "lat": y, "lon": x,
                                "status": p.get("operating_status"), "sites": p.get("websites") or [],
                                "phone": next(filter(None, map(layers._phone, p.get("phones") or [])), None)})
        _OVT.clear()                 # one block at a time: venues come sorted by place
        _OVT[path] = (out, path.name.split("_")[2])
    return _OVT[path]


def overture_candidates(v: dict) -> tuple[list[dict], bool]:
    """([{url, method, ref}], closed): own websites of the Overture records near v whose name resembles v's, nearest
    first; closed when the nearest such record says permanently_closed (reported, never acted on here)."""
    recs, release = _overture_records(v["lat"], v["lon"])
    near = sorted(((store.haversine_m(v["lat"], v["lon"], r["lat"], r["lon"]), r) for r in recs
                   if abs(r["lat"] - v["lat"]) < 0.002 and abs(r["lon"] - v["lon"]) < 0.003), key=lambda x: x[0])
    near = [(d, r) for d, r in near if d <= OVERTURE_R_M and layers._resembles(r["name"], v["name"])]
    out, seen = [], set()
    for d, r in near:
        if r["status"] == "permanently_closed":
            continue
        for u in r["sites"]:
            if layers._own_site(u) and host_of(u) not in seen:
                seen.add(host_of(u))
                c = {"url": u, "method": f"overture:{release}", "ref": f"{r['id']} {round(d)}m"}
                if _other_name(r["name"], v["name"]):
                    c["alt_name"] = r["name"]           # judged by the record's name too (a rebrand's new site)
                out.append(c)
    return out, bool(near) and near[0][1]["status"] == "permanently_closed"


def fsq_candidates(v: dict) -> list[dict]:
    """[{url, method, ref, place}] the own websites of the Foursquare records near v under v's name, nearest first.
    place: the record's street and phone, which the site may show where the map gives v none."""
    from . import fsq
    release = fsq.latest_local()
    if not release:
        return []
    d, out = layers.OVERTURE_M / 80_000, []
    tiles = {V.tile_of(v["lat"] + i * d, v["lon"] + j * d) for i in (-1, 1) for j in (-1, 1)}
    for r in (r for t in tiles for r in fsq.places(release, t)):
        m = store.haversine_m(v["lat"], v["lon"], r["lat"], r["lon"])
        url = r["website"] or ""
        url = url if not url or "//" in url else "http://" + url
        if m <= layers.OVERTURE_M and layers._own_site(url) and V.name_score(v["name"], r["name"]) >= V.MATCH_MIN:
            out.append((m, {"url": url, "method": f"fsq:{release}", "ref": f"{r['id']} {round(m)}m",
                            "place": {"addr": r["addr"], "phone": r["phone"]}}))
    return [c for _m, c in sorted(out, key=lambda x: x[0])]


# ---------------------------------------------------------------------------------------------------- rebrands
# (2026-12-14, docs/DECISIONS.md "Stale websites: the site finder follows a rebrand") a venue whose website on file is
# stale often changed its name too: OSM's "Crust Pizzeria" (4653 Carmel Mountain Rd, San Diego) is Overture's
# "Crust & Brew" 7 m away, and its site on file (crustpizzeria.com/carmel-valley) now forwards to the Carlsbad
# Crust Pizzeria. Domains guessed from the venue's map name never reach the new site. Here the Overture record at the
# venue's spot under ANOTHER name (REBRAND_M; resembling the venue's name or carrying the venue's phone) lends its name
# to the guesses (method 'guess:rebrand'), and a site found under that name renames the venue (apply). A record whose
# name is already another venue of ours within NEIGHBOUR_M is a neighbour, not a new name (a food hall's or a mall's
# tenants share one street address), and gives nothing. The site still needs the new name in its host or title and
# the venue's street or phone on it (guess_ok), as every guess does.
REBRAND_M = 60
NEIGHBOUR_M = 120


def _other_name(a: str, b: str) -> bool:
    """Two names that are not one spelling of each other (core names differ). Pure."""
    ca, cb = core(a), core(b)
    return bool(ca) and bool(cb) and ca != cb and V.name_key(a) != V.name_key(b)


def renamed_to(old: str, new: str) -> bool:
    """A new name, not a spelling of the old one: not a close spelling, the one plus its place, nor every word of the
    one whole name inside the other (squashed), or 3/4 of its letters alike. "Crust Pizzeria" -> "Crust & Brew" is a rename; "La Traviata
    Pizzeria" -> "La Traviata Pizza", "Bellucci's Pizzeria" -> "Andrew Bellucci's Pizzeria" and "Raku It's Japanese
    II" -> "Raku It's Japanese ll" keep the map's name (NYC dry run, 2026-12-14). Pure."""
    from difflib import SequenceMatcher
    from .. import brands as B
    a, b = (_sq(re.sub(r"^the\s+", "", B.norm_name(_base_name(x)))) for x in (old, new))
    if not _other_name(old, new) or not a or not b or a in b or b in a:
        return False
    return SequenceMatcher(None, a, b).ratio() < 0.75


def rebrand_names(con, v: dict) -> list[dict]:
    """[{name, ref}] the Overture names at venue v's spot that are not v's name (module note above), nearest first."""
    recs, release = _overture_records(v["lat"], v["lon"])
    ph = re.sub(r"\D", "", str(v.get("phone") or ""))[-10:]
    near = sorted(((store.haversine_m(v["lat"], v["lon"], r["lat"], r["lon"]), r) for r in recs
                   if abs(r["lat"] - v["lat"]) < 0.001 and abs(r["lon"] - v["lon"]) < 0.0015), key=lambda x: x[0])
    out, seen = [], set()
    for d, r in near:
        if d > REBRAND_M or r["status"] == "permanently_closed" or not _other_name(r["name"], v["name"]):
            continue
        same_phone = bool(ph) and len(ph) == 10 and re.sub(r"\D", "", str(r.get("phone") or ""))[-10:] == ph
        if not (same_phone or layers._resembles(r["name"], v["name"])):
            continue
        if core(r["name"]) in seen or _is_neighbour(con, v, r["name"]):
            continue
        seen.add(core(r["name"]))
        out.append({"name": r["name"], "ref": f"{r['id']} {round(d)}m{' phone' if same_phone else ''} {release}"})
    return out[:2]


def _is_neighbour(con, v: dict, name: str) -> bool:
    """Another venue of ours within NEIGHBOUR_M carries this name: the record is that venue, not v's new name."""
    if con is None:
        return False
    d = NEIGHBOUR_M / 111_000
    for w in con.execute("SELECT venue_id, name, lat, lon FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                         "AND venue_id != ?", (v["lat"] - d, v["lat"] + d, v["lon"] - 2 * d, v["lon"] + 2 * d,
                                               v.get("venue_id") or "")):
        if not _other_name(w[1] or "", name) and store.haversine_m(v["lat"], v["lon"], w[2], w[3]) <= NEIGHBOUR_M:
            return True
    return False


# ---------------------------------------------------------------------------------------------------- targets
def targets(con, area, limit: int = 0) -> list[dict]:
    """The area's independent food and drink venues the finder may help, likeliest deal posters first: venue_state
    'no_website_on_file' (none, or only a social / directory page) or 'unreadable' for UNREADABLE_TARGETS."""
    from . import chain_offers, discover, onboard, venue_state
    ids = [v["venue_id"] for v in onboard.stored_venues(con, area)]
    rows = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        rows += [dict(r) for r in con.execute(
            "SELECT venue_id, name, addr, lat, lon, amenity, cuisine, brand_key, website, (SELECT value FROM venue_facts p "
            "WHERE p.venue_id=venues.venue_id AND p.field='phone' LIMIT 1) AS phone FROM venues WHERE venue_id IN "
            f"({','.join('?' * len(part))})", part)]
    for r in rows:
        r["branch_of"] = chain_offers.is_branch(r)
    st = venue_state.states(rows, [], con)
    out = []
    for r in rows:
        s = st.get(r["venue_id"]) or {}
        if s.get("state") == "no_website_on_file":
            r["why"] = "none" if not (r.get("website") or "").strip() else "social_or_directory"
        elif s.get("state") == "unreadable" and s.get("why") in UNREADABLE_TARGETS:
            r["why"] = s["why"]
        else:
            continue
        out.append(r)
    out.sort(key=lambda r: (-discover.deal_prior(r.get("amenity"), r.get("cuisine")), r["lat"], r["lon"]))
    return out[:limit] if limit else out


# ---------------------------------------------------------------------------------------------------- verify
def _title(raw: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", raw or "", re.I | re.S)
    og = re.findall(r"<meta[^>]+property=[\"']og:(?:site_name|title)[\"'][^>]*content=[\"']([^\"']{0,200})", raw or "",
                    re.I)
    return " ".join([m.group(1) if m else ""] + og)


def _whole(name: str) -> set[str]:
    """The whole name without "the", squashed, as a site may write it: "&" as "and" or dropped ("Sports Bar & Grill")."""
    from .. import brands as B
    n = _base_name(name)
    return {x for x in (_sq(re.sub(r"^the\s+", "", y, flags=re.I)) for y in (B.norm_name(n), n)) if len(x) >= 4}


def name_agrees(v: dict, url: str, final: str, raw: str) -> bool:
    """The venue's core name (4+ letters) is in the site's host (asked or landed on), or in its title / og:site_name
    on a page at most one path segment deep: a guide's venue page (thrillist.com/venue/drink/boston/bar/sullivans-tap,
    an Overture 'website') carries the name in its title too. (2026-12-25) A core that only says what kind of place it
    is ("sushi" of Sushi House) is in any such place's title, China A Go Go's at the same address: the whole name then."""
    from urllib.parse import urlparse
    from .. import brands as B
    names = {c for c in (core(v["name"]),) if len(c) >= 4}
    if all(w in V._DESCRIPTIVE or V._stem(w) in V._DESCRIPTIVE for w in B.core_name(_base_name(v["name"])).split()):
        names = _whole(v["name"])
    if any(c in _sq(host_of(u)) for c in names for u in (final, url)):
        return True
    depth = len([s for s in urlparse(final if re.match(r"^https?://", final or "", re.I) else url).path.split("/") if s])
    return depth <= 1 and any(c in _sq(_title(raw)) for c in names)


def full_name_on(name: str, url: str, final: str, raw: str) -> bool:
    """(2026-12-14) The WHOLE name (not its core: "Crust Pizzeria"'s core "crust" is in crustandbrew.com) in the
    site's host or its title / og:site_name: a site under a new name that still carries the old one is the old
    business's too, so the venue is not renamed. Pure."""
    return any(c in _sq(x) for c in _whole(name) for x in (host_of(final), host_of(url), _title(raw)))


async def _verify_all(cands: list[tuple[dict, dict]], deadline: float) -> dict:
    """{(venue_id, url): {verdict, evidence, final, status}} for each (venue, candidate), one GET each (plus up to two
    place-link GETs when the home page does not say where the venue is)."""
    from . import discover, verify
    sem, locks, out = asyncio.Semaphore(CONCURRENCY), {}, {}
    async with layers._factory() as get:
        async def one(v, c):
            url = c["url"] if re.match(r"^https?://", c["url"], re.I) else "https://" + c["url"]
            dom = verify.reg_domain(host_of(url))
            async with sem:
                async with locks.setdefault(dom, asyncio.Lock()):
                    if deadline - time.monotonic() < 1.0:
                        return
                    p = await get(url, min(deadline, time.monotonic() + PAGE_TIMEOUT_S))
            final = re.sub(r"[?#].*$", "", getattr(p, "final_url", None) or url)   # no tracking parameters stored
            verdict = layers.page_verdict(p, url, v)
            ev, phone_ok = None, False
            if verdict == "ok" and disowned(c, url, final, p.text or ""):
                verdict = "fail:unofficial"
            if verdict in ("ok", "fail:elsewhere"):
                if verdict == "ok" and not name_agrees(v, url, final, p.text or ""):
                    verdict = "fail:name"
                else:
                    pages = [(p.text or "", final)]
                    for u in layers.place_links(p.text or "", final):
                        if deadline - time.monotonic() < 1.0:
                            break
                        low = re.sub(r"\s+", " ", discover._visible(pages[0][0])).lower()[:60_000]
                        if verdict == "ok" and layers._street_or_phone(v, low):
                            break        # the home page gives the street or phone: no more GETs
                        async with sem:
                            async with locks.setdefault(dom, asyncio.Lock()):
                                q = await get(u, min(deadline, time.monotonic() + 8.0))
                        if not q.error and q.text:
                            pages.append((q.text, u))
                    for raw, u in pages:
                        low = re.sub(r"\s+", " ", discover._visible(raw)).lower()[:60_000]
                        ph = re.sub(r"\D", "", str(v.get("phone") or ""))[-10:]
                        if len(ph) == 10 and ph in re.sub(r"\D", "", low):
                            phone_ok = True      # (2026-12-14) the venue's own phone: the renames' stronger check
                        if layers._street_or_phone(v, low):
                            ev = "street"
                            break
                        # (review of #108) a guessed host carries the city we put in it (pearlhouston.com): for
                        # a guess only the page itself may say where the venue is
                        if layers.placed(raw, low, v, "" if c["method"].startswith("guess") else u):
                            ev = ev or "placed"
                    if verdict == "fail:elsewhere" and ev:
                        verdict = "ok" if name_agrees(v, url, final, p.text or "") else "fail:name"
                    if verdict == "ok" and not ev:
                        verdict = "fail:unplaced"
            out[(v["venue_id"], c["url"])] = {"verdict": verdict, "evidence": ev if verdict == "ok" else None,
                                              "final": final, "status": p.status, "phone_ok": phone_ok,
                                              "old_name_ok": bool(v.get("old_name")) and full_name_on(
                                                  v["old_name"], url, final, p.text or "")}
        await asyncio.gather(*(one(v, c) for v, c in cands), return_exceptions=True)
    return out


# (2026-12-10, blind read of 69 finds) the two wrong ones were sites ABOUT the venue, not its own: a fan page on another
# host the guessed domain redirected to (page70.com/Madamesousoucafe/, "unofficial website") and a user-generated
# listing ("this website is user-generated and functions as a source for information, reviews"). Both print the
# venue's street or phone, so the street rule passes them
_DISOWN = re.compile(r"\bunofficial (?:web ?)?(?:site|page)\b|\bthis (?:web ?site|site|page) is (?:user[- ]generated|not "
                     r"(?:the )?official|not affiliated)|\bnot affiliated with (?:this|the) (?:business|restaurant)|"
                     r"\bfunctions as a source for information, reviews", re.I)


def disowned(c: dict, url: str, final: str, raw: str) -> bool:
    """The candidate is a page about the venue, not its own site: it says so (unofficial, user-generated). A guessed
    domain that redirects to a path on another domain is NOT enough: 3 of the 69 judged finds did, 2 the venue's own
    (nomwahnolita.com -> nomwah.com/nolita, a group's site). Pure."""
    return bool(_DISOWN.search(re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", raw or "")))[:200_000]))


def guess_ok(c: dict) -> bool:
    """(2026-12-07, fixes4; docs/DECISIONS.md "Site finder: a guess needs the venue's street or phone") a guessed
    domain counts only with the venue's street or phone on its pages ('street'). A blind two-reader read of 100
    'placed' guesses (a town, neighbourhood, ZIP or area code only) found 23-24 the venue's own site, 35-39 another
    business or town (coyotecafe.com, Santa Fe NM, for Vista's Coyote Cafe on "Santa Fe"), the rest showing no
    location at all; of 40 'street' guesses, every judged one was the venue's own. (2026-12-25) A Foursquare site too."""
    return not str(c.get("method") or "").startswith(("guess", "fsq")) or c.get("evidence") == "street"


def choose(v: dict, checked: list[dict]) -> tuple[dict | None, str]:
    """(the accepted candidate, why): a guess counts only with 'street' (guess_ok; a short guess always needed it);
    'street' beats 'placed'; at the same strength Overture beats a guess only when both name the same registrable
    domain; two different domains at the best strength: (None, 'ambiguous')."""
    from . import verify
    # (2026-12-14) a site judged under another name (a rebrand) needs the venue's street or phone too: a 'placed'
    # one was a neighbour's in 10 of 10 on the San Diego dry run (Bay Park Coffee -> Bay Park Fish Company)
    ok = [c for c in checked if c.get("verdict") == "ok" and not (c.get("short") and c.get("evidence") != "street")
          and guess_ok(c) and not (c.get("alt_name") and c.get("evidence") != "street")]
    if not ok:
        return None, "none_verified"
    best = "street" if any(c["evidence"] == "street" for c in ok) else "placed"
    top = [c for c in ok if c["evidence"] == best]
    if len({verify.reg_domain(host_of(c["final"])) for c in top}) > 1:
        return None, "ambiguous"
    top.sort(key=lambda c: (not c["method"].startswith("overture"), len(c["final"])))
    return top[0], best


# ---------------------------------------------------------------------------------------------------- run
RENAMES = ("off", "phone", "all")


def find(con, rows: list[dict], city: str | None, wall_s: float = 1800.0, use_overture: bool = True,
         use_guess: bool = True, wide: bool | None = None, renames: str = "phone",
         check_until: float | None = None) -> dict:
    """Candidates and verdicts for each target row (network: DNS and one GET per candidate; writes nothing).
    renames (review of #256): 'off' never renames; 'phone' (default) renames only when the new name's site also prints
    the venue's own phone (the street alone let a separate cafe in the same hotel, Felix Roasting at Hotel Hugo, stand
    for Bar Hugo); 'all' on the name and street-or-phone rule alone."""
    t0 = time.monotonic()
    deadline = t0 + wall_s
    per: dict[str, list[dict]] = {}
    closed = set()
    for v in rows:
        v["places"] = layers.place_terms(v["lat"], v["lon"], v.get("addr"))
        cs = []
        if use_overture:
            cs, cl = overture_candidates(v)
            if cl:
                closed.add(v["venue_id"])
            have = {layers.refused_key(c["url"]) for c in cs}
            cs += [c for c in fsq_candidates(v) if layers.refused_key(c["url"]) not in have]
        old = host_of(v.get("website") or "") if (v.get("website") or "").strip() else ""
        cs = [c for c in cs if host_of(c["url"]) != old]
        per[v["venue_id"]] = cs
        v["rebrands"] = rebrand_names(con, v) if use_overture and REBRAND else []
        # an Overture site is judged under the record's other name only when that record passed rebrand_names (at
        # the venue's spot, not a neighbour of ours); else under the venue's own name, as before
        ok_alt = {core(rb["name"]) for rb in v["rebrands"]}
        for c in cs:
            if c.get("alt_name") and core(c["alt_name"]) not in ok_alt:
                c.pop("alt_name")
    dns = 0
    wide = WIDE if wide is None else wide
    if use_guess:
        jobs = [(v, d) for v in rows for d in guesses(v["name"], city)
                if d not in {host_of(c["url"]).removeprefix("www.") for c in per[v["venue_id"]]}
                and d != host_of(v.get("website") or "").removeprefix("www.")]
        # (2026-12-14) the domains of the venue's new name (rebrand_names), after its own name's
        alt: dict = {}
        for v in rows:
            have = {d for w, d in jobs if w is v} | {host_of(c["url"]).removeprefix("www.") for c in per[v["venue_id"]]}
            for rb in v.get("rebrands") or ():
                for d in guesses(rb["name"], city):
                    if d not in have and d != host_of(v.get("website") or "").removeprefix("www."):
                        have.add(d)
                        jobs.append((v, d))
                        alt[(v["venue_id"], d)] = rb
        dns = len(jobs)
        with cf.ThreadPoolExecutor(DNS_THREADS) as ex:
            ok = list(ex.map(lambda j: resolves(j[1]), jobs))
        if wide:
            seen = {(v["venue_id"], d) for v, d in jobs}
            more = [(v, d) for v in rows for d in wide_guesses(v, city) if (v["venue_id"], d) not in seen
                    and d not in {host_of(c["url"]).removeprefix("www.") for c in per[v["venue_id"]]}
                    and d != host_of(v.get("website") or "").removeprefix("www.")]
            jobs += more
            dns = len(jobs)
            wide_set = {(v["venue_id"], d) for v, d in more}
            with cf.ThreadPoolExecutor(DNS_THREADS) as ex:
                ok += list(ex.map(lambda j: resolves(j[1]), more))
        else:
            wide_set = set()
        if not steady.check_batch(sorted({d for (_v, d), good in zip(jobs, ok) if not good}), lambda d: resolves(d),
                                  KNOWN_GOOD, until=deadline if check_until is None else check_until):
            # no time left to tell our fault from the names': no venue is judged, all come up again on the next run
            return {"counts": {"targets": len(rows), "dns_lookups": dns, "found": 0, "incomplete": len(rows),
                               "stopped": "time ran out during the DNS check"}, "found": [], "judged": [], "no_answer": []}
        for (v, d), good in zip(jobs, ok):
            if good:
                rb = alt.get((v["venue_id"], d))
                c = {"url": f"https://{d}", "method": "guess:rebrand" if rb else "guess:wide" if (v["venue_id"], d)
                     in wide_set else "guess", "ref": f"{d} {rb['ref']}" if rb else d, "short": short_guess(d, city)}
                if rb:
                    c["alt_name"] = rb["name"]
                per[v["venue_id"]].append(c)
    by_id = {v["venue_id"]: v for v in rows}
    refused = _refused(con, by_id) if con is not None else set()
    if refused:     # (a find taken back by hand: undo_venue) never proposed again
        per = {vid: [c for c in cs if (vid, layers.refused_key(c["url"])) not in refused] for vid, cs in per.items()}
    # each candidate is judged with its own far_twin: the site is another venue's, far away (layers.far_twin); a
    # candidate under the venue's new name (alt_name) is judged under that name (page_verdict, name_agrees)
    pairs = [({**by_id[vid], **{k: x for k, x in (c.get("place") or {}).items() if x and not by_id[vid].get(k)},
               **({"name": c["alt_name"], "old_name": by_id[vid]["name"]} if c.get("alt_name") else {}),
               "far_twin": layers.far_twin(con, vid, by_id[vid]["lat"], by_id[vid]["lon"], c["url"])}, c)
             for vid, cs in per.items() for c in cs]
    from .. import livefetch as lf
    got = lf.run(_verify_all(pairs, deadline)) if pairs else {}
    judged, no_answer = [], []        # venues looked at to the end; those of them a site gave no answer for
    found, counts = [], {"targets": len(rows), "dns_lookups": dns, "fetched": len(got), "candidates": len(pairs),
                         "found": 0, "street": 0, "placed": 0, "ambiguous": 0, "none_verified": 0, "incomplete": 0,
                         "no_candidate": 0, "overture_closed": len(closed), "by_why": {}, "by_method": {}}
    for vid, cs in per.items():
        v = by_id[vid]
        checked = [{**c, **got[(vid, c["url"])]} for c in cs if (vid, c["url"]) in got]
        if not cs:
            counts["no_candidate"] += 1
            judged.append(vid)
            continue
        if len(checked) < len(cs):
            # (review of #108) the wall ran out before every candidate was fetched: a second passing domain could be
            # among the unfetched, so nothing is chosen (the venue comes up again on the next run)
            counts["incomplete"] += 1
            continue
        pick, why = choose(v, checked)
        judged.append(vid)
        if not pick:
            counts[why] += 1
            # (review of #367) a venue comes back as a whole, so not when any of its sites refused us
            if not any(c["verdict"] == "fail:blocked" for c in checked) and any(
                    c["verdict"] in ("fail:busy", "fail:unreached") for c in checked):
                no_answer.append(vid)
            continue
        counts["found"] += 1
        counts[why] += 1
        counts["by_why"][v["why"]] = counts["by_why"].get(v["why"], 0) + 1
        m = pick["method"] if pick["method"] == "guess:wide" else pick["method"].split(":")[0]
        counts["by_method"][m] = counts["by_method"].get(m, 0) + 1
        found.append({"venue_id": vid, "name": v["name"], "why": v["why"], "old": v.get("website") or "",
                      "url": pick["final"], "asked": pick["url"], "method": pick["method"], "evidence": why,
                      "ref": pick.get("ref"), "status": pick.get("status"),
                      "overture_closed": vid in closed, "addr": v.get("addr"),
                      # a site under the new name that does not also name the venue's map name: the venue is renamed
                      "new_name": pick.get("alt_name") if pick.get("alt_name") and not pick.get("old_name_ok")
                      and renamed_to(v["name"], pick["alt_name"]) and renames != "off" and
                      (renames == "all" or pick.get("phone_ok")) else None,
                      "phone_ok": bool(pick.get("phone_ok"))})
    counts["wall_s"] = round(time.monotonic() - t0, 1)
    return {"counts": counts, "found": found, "judged": judged, "no_answer": no_answer}


def apply(con, found: list[dict]) -> dict:
    """Write each found address (module doc); a venue whose website changed since it was read is left alone.
    Caller holds the morning lock; commits here."""
    now = store.now_iso()
    n = renamed = enrolled = 0
    for f in found:
        cur = con.execute("SELECT website FROM venues WHERE venue_id=?", (f["venue_id"],)).fetchone()
        if cur is None or (cur[0] or "") != (f["old"] or ""):
            continue
        chk = con.execute("SELECT value, release, ref, at FROM venue_facts WHERE venue_id=? AND field='site_check' AND "
                          "layer='sitecheck'", (f["venue_id"],)).fetchone()
        con.execute("UPDATE venues SET website=? WHERE venue_id=?", (f["url"], f["venue_id"]))
        # (review of #108) the address and check from before the finder's FIRST write are kept (OR IGNORE): a second
        # write (the finder's site went dead and was replaced) must not make undo restore the intermediate address
        con.execute("INSERT OR IGNORE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                    (f["venue_id"], "website_prev", f["old"] or "", LAYER, f["method"],
                     json.dumps(list(chk)) if chk else None, now))
        con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)", [
            (f["venue_id"], "website", f["url"], LAYER, f["method"], f"{f['evidence']} {f.get('ref') or ''}"[:120], now),
            (f["venue_id"], "site_check", "ok", "sitecheck", f["url"], f"{f.get('status')} {f['url']}"[:300], now)])
        if f.get("new_name"):
            rename(con, f["venue_id"], f["new_name"], f.get("ref") or "", now)
            renamed += 1
        enrolled += enroll(con, [(f["venue_id"], f["url"])])
        n += 1
    con.commit()
    return {"written": n, "renamed": renamed, "enrolled": enrolled}


NEVER_SCREENED = "2000-01-01T00:00:00+00:00"     # an enrolled site's checked_at: due at once, oldest first


def enroll(con, items) -> int:
    """(2026-12-15, docs/DECISIONS.md "Signing off until our bot is verified") A site the finder wrote enters the
    normal pool of the rescreen (atlas/rescreen.py), so it is read without anyone asking: a page_watch row (scope
    venue, screened_none / no_offers, checked_at NEVER_SCREENED: due at once) and a rescreen_site row at the full
    cycle's position (cycles = full_every - 1), so its first rescreen goes through the whole screen whatever its home
    page shows. A host resting on the refusal ladder is skipped until its rest ends (rescreen's rest_skip), then read
    on the schedule; nothing clears a rest. Skipped when the venue already has a page_watch row for that site (the
    screen read it). items: [(venue_id, url)]. Caller commits; returns how many were enrolled."""
    from . import discover, rescreen
    fe = int(rescreen.settings().get("full_every") or 0)
    n = 0
    for vid, url in items:
        if not url:
            continue
        u = url if re.match(r"^https?://", url, re.I) else "https://" + url
        k = discover._site_key(u)
        have = [r[0] for r in con.execute("SELECT url FROM page_watch WHERE scope='venue' AND owner=?", (vid,))]
        if any(discover._site_key(x) == k for x in have):
            continue
        con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome, error, checked_at, checks) VALUES "
                    "(?, 'venue', ?, 'screened_none', 'no_offers', ?, 0)", (u, vid, NEVER_SCREENED))
        con.execute("INSERT OR IGNORE INTO rescreen_site (url, owner, cycles, last_result) VALUES (?, ?, ?, ?)",
                    (u, vid, max(0, fe - 1), "enrolled:sitefinder"))
        n += 1
    return n


def enroll_written(con) -> int:
    """Every site the finder wrote that the venue still holds, enrolled (enroll): the finds applied before enroll
    existed (the 12-15 apply's 199). Commits."""
    rows = con.execute("SELECT f.venue_id, v.website FROM venue_facts f JOIN venues v USING(venue_id) WHERE f.layer=? "
                       "AND f.field='website' AND f.value=v.website", (LAYER,)).fetchall()
    n = enroll(con, [(r[0], r[1]) for r in rows])
    con.commit()
    return n


def rename(con, vid: str, name: str, ref: str, now: str) -> None:
    """The venue takes its new name (a rebrand the finder verified): fact name / 'sitefinder' keeps it (release: the
    map's name it replaced) so a map reload keeps it while the map still gives the old name (pinned), and undo gives
    the old name back. Caller commits."""
    from .. import brands as B
    cur = con.execute("SELECT name FROM venues WHERE venue_id=?", (vid,)).fetchone()
    if cur is None:
        return
    prev = con.execute("SELECT release FROM venue_facts WHERE venue_id=? AND field='name' AND layer=?", (vid, LAYER)).fetchone()
    con.execute("UPDATE venues SET name=?, norm_name=?, brand_key=? WHERE venue_id=?",
                (name[:200], B.norm_name(name), V.brand_key_for(name), vid))
    con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                (vid, "name", name[:200], LAYER, prev[0] if prev else cur[0], str(ref)[:120], now))


def pinned(con, ids=None) -> dict:
    """{venue_id: {"website": (finder's, replaced, written at), "name": (new, map's, written at)}} for the
    venues whose website or name the finder wrote (facts website / website_prev / name, layer 'sitefinder'); only
    `ids` when given."""
    q = "SELECT venue_id, field, value, release, at FROM venue_facts WHERE layer=? AND " \
        "field IN ('website','website_prev','name')"
    rows = []
    if ids is None:
        rows = con.execute(q, (LAYER,)).fetchall()
    else:
        ids = list(ids)
        for i in range(0, len(ids), 500):
            c = ids[i:i + 500]
            rows += con.execute(q + f" AND venue_id IN ({','.join('?' * len(c))})", (LAYER, *c)).fetchall()
    out: dict = {}
    for vid, field, value, release, at in rows:
        out.setdefault(vid, {})[field] = (value, release, at)
    return out


def _same_site(a: str | None, b: str | None) -> bool:
    k = lambda u: re.sub(r"^https?://(www\.)?", "", (u or "").strip().lower()).rstrip("/")  # noqa: E731
    return k(a) == k(b)


def pinned_name(pin: dict | None, name: str | None) -> str | None:
    """The name stored for a venue the map calls `name`: the finder's while the map still gives the one it replaced."""
    nm = (pin or {}).get("name")
    return nm[0] if nm and nm[0] and (name or "") == (nm[1] or "") else name


def keep_pins(con, rows: list[dict]) -> int:
    """(2026-12-14) Map rows about to be written (an OSM tile reload, venues._store_tiles): where the map still gives
    the website the finder replaced (website_prev) or none, the finder's website stays; where it still gives the name
    the finder's rename replaced, the new name stays. A map that gives a NEW website or name wins (and the pin is
    moot: the map caught up or changed). Rows changed in place; returns how many were kept."""
    from .. import brands as B
    pins = pinned(con, [r["venue_id"] for r in rows])
    n = 0
    for r in rows:
        p = pins.get(r["venue_id"])
        if not p:
            continue
        w, prev = p.get("website", (None, None))[0], p.get("website_prev", (None, None))[0]
        if w and (not (r.get("website") or "").strip() or _same_site(r.get("website"), prev)) and \
                not _same_site(r.get("website"), w):
            r["website"] = w
            n += 1
        nm = pinned_name(p, r.get("name"))
        if nm != r.get("name"):
            r["name"], r["norm_name"], r["brand_key"] = nm, B.norm_name(nm), V.brand_key_for(nm)
            n += 1
    return n


def undo(con) -> dict:
    """Put back the address each venue had before the finder's first write, and that address's website check,
    wherever the venue still holds the finder's address; the finder's facts go either way. Deals already read from a
    finder-written site stay (they cite that site's pages; the refresh retires them if the pages go). Every area at
    once. Caller holds the morning lock; commits here."""
    n = 0
    rows = con.execute("SELECT f.venue_id, f.value, p.value, p.ref FROM venue_facts f LEFT JOIN venue_facts p ON "
                       "p.venue_id=f.venue_id AND p.field='website_prev' AND p.layer=? WHERE f.field='website' AND "
                       "f.layer=?", (LAYER, LAYER)).fetchall()
    for vid, url, prev, chk in rows:
        if not con.execute("UPDATE venues SET website=? WHERE venue_id=? AND website=?", (prev or None, vid, url)).rowcount:
            continue
        n += 1
        con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='site_check' AND layer='sitecheck' AND release=?",
                    (vid, url))
        try:
            old = json.loads(chk) if chk else None
        except ValueError:
            old = None
        if old and len(old) == 4:
            con.execute("INSERT OR IGNORE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                        (vid, "site_check", old[0], "sitecheck", old[1], old[2], old[3]))
    from .. import brands as B
    for vid, new, old in con.execute("SELECT venue_id, value, release FROM venue_facts WHERE layer=? AND field='name'",
                                     (LAYER,)).fetchall():
        if old and con.execute("UPDATE venues SET name=?, norm_name=?, brand_key=? WHERE venue_id=? AND name=?",
                               (old, B.norm_name(old), V.brand_key_for(old), vid, new)).rowcount:
            n += 1
    con.execute("DELETE FROM venue_facts WHERE layer=?", (LAYER,))
    con.commit()
    return {"restored": n, "facts": len(rows)}


def undo_venue(con, vid: str) -> dict:
    """(2026-12-14, review of #256) One venue's find taken back, whatever the method (guess, guess:wide, guess:rebrand,
    overture:*): the address it had before the finder's first write and that address's check, its map name if the
    finder renamed it, the finder's facts (so no pin holds the wrong site). The site is recorded as refused for the
    venue (venue_facts website_refused / layer 'repair', the relay-swaps fact: no layer lends it again, and the finder
    never proposes it again). Commits. {"restored": bool, "renamed_back": bool, "refused": host or None}."""
    from .. import brands as B
    p = pinned(con, [vid]).get(vid) or {}
    out = {"restored": False, "renamed_back": False, "refused": None}
    w, prev = p.get("website", (None, None))[0], p.get("website_prev", (None, None))
    if w:
        if con.execute("UPDATE venues SET website=? WHERE venue_id=? AND website=?", (prev[0] or None, vid, w)).rowcount:
            out["restored"] = True
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='site_check' AND layer='sitecheck' AND "
                        "release=?", (vid, w))
            chk = con.execute("SELECT ref FROM venue_facts WHERE venue_id=? AND field='website_prev' AND layer=?",
                              (vid, LAYER)).fetchone()          # the check the replaced address had
            try:
                old = json.loads(chk[0]) if chk and chk[0] else None
            except ValueError:
                old = None
            if old and len(old) == 4:
                con.execute("INSERT OR IGNORE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                            (vid, "site_check", old[0], "sitecheck", old[1], old[2], old[3]))
        key = layers.refused_key(w)
        con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                    (vid, "website_refused", key, "repair", "sitefinder-undo", w[:300], store.now_iso()))
        out["refused"] = key
    nm = p.get("name")
    if nm and nm[1] and con.execute("UPDATE venues SET name=?, norm_name=?, brand_key=? WHERE venue_id=? AND name=?",
                                    (nm[1], B.norm_name(nm[1]), V.brand_key_for(nm[1]), vid, nm[0])).rowcount:
        out["renamed_back"] = True
    con.execute("DELETE FROM venue_facts WHERE venue_id=? AND layer=?", (vid, LAYER))
    con.commit()
    return out


def _refused(con, ids) -> set:
    """{(venue_id, refused host key)} for these venues (venue_facts website_refused)."""
    ids = list(ids)
    out = set()
    for i in range(0, len(ids), 500):
        c = ids[i:i + 500]
        out |= {(r[0], r[1]) for r in con.execute(
            f"SELECT venue_id, value FROM venue_facts WHERE field='website_refused' AND venue_id IN "
            f"({','.join('?' * len(c))})", c)}
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("find-sites", help="(2026-12-04, atlas/site_finder.py) a current own website for an area's "
                                          "independent venues with none, or a dead / parked / wrong one: Overture "
                                          "records near the venue and domains guessed from its name, each fetched "
                                          "once and kept only with the venue's name and its street, phone or area "
                                          "on the site. Dry run by default (fetches, writes no venue data; holds the "
                                          "morning lock and refresh:lock while it fetches)")
    x.add_argument("--area", help="an onboarded area (as `jobs onboard`: 'New York, NY', a bbox s,w,n,e)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="write venues.website + provenance (morning lock)")
    g.add_argument("--undo", action="store_true", help="put back the address before the finder's: --venue ID, "
                                                     "or --all-areas for every find (morning lock)")
    x.add_argument("--limit", type=int, default=0, help="at most this many target venues (likeliest posters first)")
    x.add_argument("--enroll", action="store_true", help="(2026-12-15) put every site the finder wrote that no screen "
                                                          "has read into the rescreen pool (due at once, full cycle); "
                                                          "no fetch")
    x.add_argument("--venue", default=None, help="(2026-12-14) with --undo: only this venue's find, whatever its "
                                                  "method; its site is refused for it from then on")
    x.add_argument("--all-areas", action="store_true", help="(2026-12-14) every onboarded area in turn, one --wall "
                                                             "for all; venues tried in the last TRY_GAP_D days "
                                                             "are left for later runs (rotation). With --stale the "
                                                             "stale websites, without it the venues with none; with "
                                                             "--area that onboarded area only")
    x.add_argument("--renames", choices=RENAMES, default="phone", help="(2026-12-14) when a site found under a new "
                                                                       "name renames the venue: off, phone (default: "
                                                                       "the site prints the venue's phone), all")
    x.add_argument("--stale", action="store_true", help="(2026-12-14) only venues whose website on file is stale: "
                                                         "dead, parked or not the venue's own (another business, "
                                                         "another branch's page), not those with none")
    x.add_argument("--wall", type=float, default=1800.0, help="seconds of fetching at most")
    x.add_argument("--no-overture", action="store_true")
    x.add_argument("--no-guess", action="store_true")
    x.add_argument("--report", default=None, help="write the full result to this JSON file")
    x.add_argument("--no-backup", action="store_true")


TRY_LAYER = "sitefinder_try"      # fact 'tried' per venue: when the --all-areas rotation last looked for its site
TRY_GAP_D = 30


def _tried_recently(con, ids, days: float = TRY_GAP_D) -> set:
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    ids = list(ids)
    out = set()
    for i in range(0, len(ids), 500):
        c = ids[i:i + 500]
        out |= {r[0] for r in con.execute(f"SELECT venue_id FROM venue_facts WHERE layer=? AND field='tried' AND at>=? "
                                          f"AND venue_id IN ({','.join('?' * len(c))})", (TRY_LAYER, since, *c))}
    return out


def _mark_tried(con, ids) -> None:
    now = store.now_iso()
    con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                    [(i, "tried", now[:10], TRY_LAYER, None, None, now) for i in ids])
    con.commit()


def _cli_all_areas(con, a) -> int:
    """(2026-12-14, review of #256) `find-sites --stale --all-areas --apply --wall S`: the morning job's step. Every
    onboarded area in turn under one wall (each area's share of what is left, at least 60 s), stale targets only
    (2026-12-22: without --stale the venues with no website only; --area NAME: that area alone, the whole wall), likeliest deal posters first, venues tried in the last TRY_GAP_D days skipped (a venue whose candidates were all
    fetched counts as tried; one cut by the wall does not; one whose candidate gave no answer is parked and comes back
    within days, steady.park). Writes as --apply does; renames per --renames."""
    with steady.run("find-sites") as run:
        _all_areas(con, a, run)
    return run.code


def _all_areas(con, a, run) -> None:
    import time as _t
    from . import onboard, refresh
    t0 = _t.monotonic()
    out: dict = {"areas": 0, "targets": 0, "found": 0, "written": 0, "renamed": 0, "skipped_recent": 0, "by_area": {}}
    with onboard.morning_lock(con), refresh.held_lock(con, by="find-sites") as ok:
        if not ok:
            raise onboard.Busy("a refresh is running (meta refresh:lock)")
        areas = [dict(r) for r in con.execute("SELECT area_key, name FROM onboarded_area ORDER BY "
                                              "COALESCE(last_run_at, '') DESC") if a.area in (None, r["name"])]
        if not areas:
            raise steady.Ours(f"no onboarded area is named {a.area!r}")
        backed, parked = False, steady.waiting("find-sites")
        for i, ar in enumerate(areas):
            left = a.wall - (_t.monotonic() - t0)
            if left < 60:
                out["stopped"] = "wall"
                break
            try:
                area = onboard.resolve(ar["name"] or ar["area_key"], fetch=False)
            except Exception:  # noqa: BLE001 - an area that no longer resolves offline: next one
                continue
            rows = [r for r in targets(con, area) if (r["why"] in UNREADABLE_TARGETS) == a.stale]
            recent = _tried_recently(con, [r["venue_id"] for r in rows]) | (
                parked & {r["venue_id"] for r in rows})
            out["skipped_recent"] += len(recent)
            rows = [r for r in rows if r["venue_id"] not in recent][:a.limit or None]
            if not rows:
                continue
            res = find(con, rows, area.name, wall_s=max(60.0, left / max(1, len(areas) - i)),
                       renames=getattr(a, "renames", "phone"), check_until=t0 + a.wall)
            c = res["counts"]
            out["areas"] += 1
            out["targets"] += len(rows)
            out["found"] += c["found"]
            out["by_area"][area.name] = {"targets": len(rows), "found": c["found"], "incomplete": c["incomplete"]}
            if a.apply:
                if res["found"] and not backed and not a.no_backup:
                    from .jobs import backup_db
                    out["backup"] = backup_db()
                    backed = True
                if res["found"]:
                    ap = apply(con, res["found"])
                    out["written"] += ap["written"]
                    out["renamed"] += ap["renamed"]
                again = set(res["no_answer"])
                given_up = steady.park("find-sites", again, "no answer from a candidate site")
                settled = [v for v in res["judged"] if v not in again] + given_up
                _mark_tried(con, settled)
                steady.unpark("find-sites", settled)
                run.note(judged=len(settled), parked=len(again) - len(given_up), cut_by_wall=c["incomplete"])
    out["mode"] = "apply" if a.apply else "dry-run"
    out["wall_s"] = round(_t.monotonic() - t0, 1)
    print(json.dumps(out, default=str))


def cli(a) -> int:
    from . import onboard, refresh
    con = store.connect()
    if a.undo:
        if a.area or not (a.venue or a.all_areas):
            print(json.dumps({"error": "--undo takes --venue ID, or --all-areas for every find in every city; not --area"}))
            return 2
        if not a.no_backup:
            from .jobs import backup_db
            print(json.dumps({"backup": backup_db()}))
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="find-sites") as ok:
                if not ok:
                    print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                    return 1
                print(json.dumps(undo_venue(con, a.venue) if getattr(a, "venue", None) else undo(con)))
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        return 0
    if getattr(a, "enroll", False):
        try:
            with onboard.morning_lock(con):
                print(json.dumps({"enrolled": enroll_written(con)}))
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        return 0
    if getattr(a, "all_areas", False):
        return _cli_all_areas(con, a)
    if not a.area:
        print(json.dumps({"error": "--area is required"}))
        return 2
    area = onboard.resolve(a.area, fetch=False)
    # (2026-12-07, board #426, docs/DECISIONS.md "find-sites fetches under the shared lock") the finder fetches venue
    # sites (a dry run too), so it holds the morning lock and refresh:lock for its whole run, fetching and writing, like
    # every other fetching job: before, it fetched with no lock and the morning refresh or an onboarding could fetch
    # the same hosts at the same time (each paces its own requests only)
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by="find-sites") as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            rows = targets(con, area, 0 if getattr(a, "stale", False) else a.limit)
            if getattr(a, "stale", False):
                rows = [r for r in rows if r["why"] in UNREADABLE_TARGETS]
                rows = rows[:a.limit] if a.limit else rows
            res = find(con, rows, area.name, wall_s=a.wall, use_overture=not a.no_overture, use_guess=not a.no_guess,
                       renames=getattr(a, "renames", "phone"))
            res["mode"] = "apply" if a.apply else "dry-run"
            res["area"] = area.name
            if a.apply and res["found"]:
                if not a.no_backup:
                    from .jobs import backup_db
                    res["backup"] = backup_db()      # (an online copy: safe under the lock)
                res["apply"] = apply(con, res["found"])
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    if a.report:
        open(a.report, "w").write(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: v for k, v in res.items() if k != "found"}, indent=1, default=str))
    for f in res["found"][:20]:
        print(f"  {f['why']:<20} {f['name'][:30]:<30} {f['old'][:30]:<30} -> {f['url']} ({f['method']}, {f['evidence']})")
    return 0


# ---------------------------------------------------------------------------------------------------- recheck
# (2026-12-07, fixes4; docs/DECISIONS.md "Site finder: a guess needs the venue's street or phone") the guesses written
# before guess_ok: each 'placed' guess the venue still holds is fetched again (home page and up to two contact /
# locations pages, as find does) and judged by today's rule. Kept: the venue's street or phone on them.
# Reverted: a page that answers and passes neither (the address the venue had before the finder's first write comes
# back, as undo does for one venue), and the venue's active rows that cite the reverted site are expired (through
# the writer, logged). Not judged: no answer, a throttle, a bot wall (left as they are).
RECHECK_SOURCE = "sitefinder-recheck"


def recheck_targets(con, evidence: tuple = ("placed",), limit: int = 0, seed: int | None = None) -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT f.venue_id, f.value AS url, f.ref, f.at, v.name, v.addr, v.lat, v.lon, v.amenity, v.cuisine, "
        "v.brand_key, v.website, (SELECT value FROM venue_facts p WHERE p.venue_id=v.venue_id AND p.field='phone' "
        "LIMIT 1) AS phone FROM venue_facts f JOIN venues v USING(venue_id) WHERE f.layer=? AND f.field='website' AND "
        "f.release='guess' AND v.website=f.value", (LAYER,))]
    rows = [r for r in rows if str(r["ref"] or "").split(" ")[0] in evidence]
    rows.sort(key=lambda r: r["venue_id"])
    if seed is not None:
        import random
        random.Random(seed).shuffle(rows)
    return rows[:limit] if limit else rows


def recheck(con, rows: list[dict], wall_s: float = 1800.0) -> dict:
    """Fetch and judge each target (network; writes nothing). {counts, keep, revert, unjudged}."""
    t0 = time.monotonic()
    pairs = []
    for v in rows:
        v["places"] = layers.place_terms(v["lat"], v["lon"], v.get("addr"))
        v["far_twin"] = layers.far_twin(con, v["venue_id"], v["lat"], v["lon"], v["url"])
        pairs.append((v, {"url": v["url"], "method": "guess", "ref": v["ref"]}))
    from .. import livefetch as lf
    got = lf.run(_verify_all(pairs, t0 + wall_s)) if pairs else {}
    out = {"keep": [], "revert": [], "unjudged": []}
    for v in rows:
        g = got.get((v["venue_id"], v["url"]))
        item = {"venue_id": v["venue_id"], "name": v["name"], "addr": v["addr"], "url": v["url"], "ref": v["ref"]}
        if not g:
            out["unjudged"].append({**item, "why": "not fetched (wall)"})
            continue
        item.update(verdict=g["verdict"], evidence=g.get("evidence"), status=g.get("status"))
        if g["verdict"] == "ok" and g.get("evidence") == "street":
            out["keep"].append(item)
        elif g["verdict"] in ("fail:unplaced", "fail:elsewhere", "fail:name", "ok"):
            out["revert"].append(item)
        else:
            out["unjudged"].append({**item, "why": g["verdict"]})
    out["counts"] = {"targets": len(rows), "keep": len(out["keep"]), "revert": len(out["revert"]),
                     "unjudged": len(out["unjudged"]), "wall_s": round(time.monotonic() - t0, 1),
                     "revert_by": dict(__import__("collections").Counter(x["verdict"] for x in out["revert"]))}
    return out


def _site_rows(con, vid: str, url: str) -> list[str]:
    """The venue's active rows citing a page of the site at `url`."""
    from . import verify
    dom = verify.reg_domain(host_of(url))
    return [r[0] for r in con.execute(
        "SELECT DISTINCT d.deal_id FROM deals d JOIN evidence e ON e.deal_id=d.deal_id WHERE d.venue_id=? AND "
        "d.status='active'", (vid,)) if dom and any(
        verify.reg_domain(host_of(u[0])) == dom for u in con.execute("SELECT url FROM evidence WHERE deal_id=?", (r[0],)))]


def recheck_apply(con, revert: list[dict], log: str) -> dict:
    """Revert each venue that still holds the finder's address; its active rows citing that site expired. Every
    change is logged (before / after) to `log` (new file). Caller holds the locks; commits."""
    from . import writer
    n_v = n_d = n_skip = 0
    with open(log, "x") as fh:
        for r in revert:
            vid, url = r["venue_id"], r["url"]
            cur = con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()
            if cur is None or cur[0] != url:
                n_skip += 1
                continue
            facts = [list(x) for x in con.execute("SELECT * FROM venue_facts WHERE venue_id=? AND (layer=? OR "
                                                  "(field='site_check' AND layer='sitecheck'))", (vid, LAYER))]
            prev = con.execute("SELECT value, ref FROM venue_facts WHERE venue_id=? AND field='website_prev' AND "
                               "layer=?", (vid, LAYER)).fetchone()
            con.execute("UPDATE venues SET website=? WHERE venue_id=?", ((prev[0] if prev else "") or None, vid))
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='site_check' AND layer='sitecheck' AND "
                        "release=?", (vid, url))
            try:
                old = json.loads(prev[1]) if prev and prev[1] else None
            except ValueError:
                old = None
            if old and len(old) == 4:
                con.execute("INSERT OR IGNORE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                            (vid, "site_check", old[0], "sitecheck", old[1], old[2], old[3]))
            nm = con.execute("SELECT value, release FROM venue_facts WHERE venue_id=? AND field='name' AND layer=?",
                             (vid, LAYER)).fetchone()
            if nm and nm[1]:                # (a renamed venue gets its map name back with its old address)
                from .. import brands as B
                con.execute("UPDATE venues SET name=?, norm_name=?, brand_key=? WHERE venue_id=? AND name=?",
                            (nm[1], B.norm_name(nm[1]), V.brand_key_for(nm[1]), vid, nm[0]))
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND layer=?", (vid, LAYER))
            fh.write(json.dumps({"kind": "venue", "venue_id": vid, "url": url, "website_after": (prev[0] if prev else "")
                                 or None, "facts_before": facts, "verdict": r.get("verdict"),
                                 "name_before": nm[0] if nm and nm[1] else None,
                                 "name_after": nm[1] if nm and nm[1] else None}) + "\n")
            n_v += 1
            for did in _site_rows(con, vid, url):
                # (review) expired through the writer (deal_change logged), not a tier: the refresh re-tiers every row
                # it reads, and an unserved tier would not have outlived the next morning. No meta rej: reason, so
                # the revival path never brings it back on its own
                writer.set_status(con, did, "expired", source=RECHECK_SOURCE,
                                  reason=f"its site {url} was reverted (a guess with no street or phone of the venue)")
                fh.write(json.dumps({"kind": "deal", "deal_id": did, "before": "active", "after": "expired"}) + "\n")
                n_d += 1
    con.commit()
    return {"venues_reverted": n_v, "rows_expired": n_d, "changed_since": n_skip, "log": log}


def recheck_undo(con, log: str) -> dict:
    """Put back every venue and row of `log` that nothing changed since. Commits."""
    from . import writer
    out = {"venues_restored": 0, "rows_restored": 0, "changed_since": 0}
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e.get("kind") == "deal":
            now = con.execute("SELECT status FROM deals WHERE deal_id=?", (e["deal_id"],)).fetchone()
            if now is None or now[0] != "expired":
                out["changed_since"] += 1
                continue
            writer.set_status(con, e["deal_id"], "active", source=RECHECK_SOURCE, reason="sitefinder-recheck --undo")
            out["rows_restored"] += 1
        elif e.get("kind") == "venue":
            cur = con.execute("SELECT website FROM venues WHERE venue_id=?", (e["venue_id"],)).fetchone()
            if cur is None or (cur[0] or None) != e["website_after"]:
                out["changed_since"] += 1
                continue
            con.execute("UPDATE venues SET website=? WHERE venue_id=?", (e["url"], e["venue_id"]))
            con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='site_check' AND layer='sitecheck'",
                        (e["venue_id"],))
            con.executemany("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                            [tuple(f) for f in e["facts_before"]])
            if e.get("name_before") and e.get("name_after"):     # (review of #256) the finder's rename too
                from .. import brands as B
                con.execute("UPDATE venues SET name=?, norm_name=?, brand_key=? WHERE venue_id=? AND name=?",
                            (e["name_before"], B.norm_name(e["name_before"]), V.brand_key_for(e["name_before"]),
                             e["venue_id"], e["name_after"]))
            out["venues_restored"] += 1
    con.commit()
    with open(log, "a") as f:
        f.write(json.dumps({"kind": "undo", "at": store.now_iso(), **out}) + "\n")
    return out


def add_recheck_parser(sub) -> None:
    x = sub.add_parser("sitefinder-recheck", help="(2026-12-07, atlas/site_finder.py) the site finder's 'placed' "
                                                  "guesses fetched again and judged by today's rule (a guess needs the "
                                                  "venue's street or phone on its pages); dry run by default (fetches, writes nothing); "
                                                  "--apply reverts the failures and expires their rows (log), --undo --log F")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    x.add_argument("--log", default=None)
    x.add_argument("--limit", type=int, default=0)
    x.add_argument("--seed", type=int, default=None, help="a random sample (with --limit) instead of venue order")
    x.add_argument("--wall", type=float, default=1800.0)
    x.add_argument("--report", default=None)
    x.add_argument("--no-backup", action="store_true")


def recheck_cli(a) -> int:
    import os
    from datetime import datetime, timezone
    from . import onboard, refresh
    con = store.connect()
    if a.undo and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"sitefinder-recheck-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.jsonl")
    if a.apply and os.path.exists(log):
        print(json.dumps({"error": f"{log} exists: pass a new --log"}))
        return 2
    res: dict = {"mode": "apply" if a.apply else "undo" if a.undo else "dry-run"}
    try:
        with onboard.morning_lock(con), refresh.held_lock(con, by=RECHECK_SOURCE) as ok:
            if not ok:
                print(json.dumps({"error": "a refresh is running (meta refresh:lock)"}))
                return 1
            if (a.apply or a.undo) and not a.no_backup:
                from .jobs import backup_db
                res["backup"] = backup_db()
            if a.undo:
                res.update(recheck_undo(con, a.log))
            else:
                got = recheck(con, recheck_targets(con, limit=a.limit, seed=a.seed), wall_s=a.wall)
                res["counts"] = got["counts"]
                if a.report:
                    open(a.report, "w").write(json.dumps(got, indent=1, default=str))
                if a.apply:
                    os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
                    res["apply"] = recheck_apply(con, got["revert"], log)
                res["revert_sample"] = [f"{x['name'][:30]} -> {x['url']} ({x['verdict']})" for x in got["revert"][:15]]
    except onboard.Busy as ex:
        print(json.dumps({"error": f"busy: {ex}"}))
        return 1
    print(json.dumps(res, indent=1, default=str))
    return 0
