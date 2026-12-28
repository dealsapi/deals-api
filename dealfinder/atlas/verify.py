"""Atlas page confirmation and trust (docs/ATLAS.md "Trust").

confirm(deal, evidence)   fetch each evidence URL ourselves and check the deal's key facts are on the page.
trust_of(deal, ev, venue) 'confirmed' | 'corroborated' | 'reported' | None (None = do not store).
recheck(deal_id)          re-confirm a stored deal from its evidence URLs; no LLM.
classify(url, venue, brand_key) evidence kind by host. The agent's own label is never trusted.

Sources and ToS. The fetch here is ours, not the agent's: honest User-Agent (livefetch.UA), robots.txt honoured per
host, GET only, no cookies, no logins, never a delivery platform (livefetch.blocked), social hosts are not fetched at
all (their terms forbid automated access). Page text is held in memory for the check and dropped; only the URL
and the agent's quote (<= 160 chars) are stored. A deal is stored only when one page WE fetched carries its facts:
a social post, an image or PDF menu we cannot read, or an agent's word alone supports nothing.
"""
from __future__ import annotations

import contextlib
import functools
import html as _html
import json
import os
from ..switches import switch as _switch
import re
import time
import unicodedata
import zlib
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import store
from .pdf_sandbox import pdf_text, pdf_tool

BUDGET_S = 8.0   # per deal, URLs in parallel
REQ_TIMEOUT_S = 6.0
MAX_URLS = 4
MAX_AGE_DAYS = 365          # a third-party report older than this is not stored
RECHECK_GRACE_DAYS = 14     # a deal kept only by an unreachable page's earlier confirmation expires after this long

SOCIAL_HOSTS = ("instagram.com", "facebook.com", "fb.com", "fb.me", "x.com", "twitter.com", "tiktok.com",
                "threads.net", "threads.com", "reddit.com", "youtube.com", "youtu.be", "linkedin.com",
                "nextdoor.com", "pinterest.com")
DIRECTORY_HOSTS = ("yelp.com", "tripadvisor.com", "opentable.com", "foursquare.com", "google.com", "zomato.com",
                   "menupix.com", "allmenus.com", "restaurantji.com", "zmenu.com", "sirved.com", "mapquest.com",
                   "resy.com", "untappd.com", "singleplatform.com", "restaurantguru.com", "wanderlog.com",
                   "groupon.com", "5pm.nyc", "happy-hour.nyc", "drinkersedition.com", "thehappyhourfinder.com",
                   "ultimatehappyhours.com", "gotime.com", "hhrevolution.com", "happyhourcity.com", "menuwithprice.com",
                   "menupages.com", "yellowpages.com", "local.yahoo.com", "roadtrippers.com", "tock.com", "exploretock.com",
                   "toasttab.com", "seated.com", "postcard.inc", "beermenus.com", "sandiegohappyhours.com",
                   "happyhours.com", "restaurant.com", "retailmenot.com", "coupons.com", "slickdeals.net",
                   "knoji.com", "dealspotr.com", "offers.com", "couponfollow.com", "wethrift.com", "simplycodes.com",
                   # deal / happy-hour listing sites and auto-generated place lists the guide search returned
                   # (2026-11-09): the same class as the directories above, never fetched by the guide pass
                   "atly.com", "happyhopper.app", "heavenlyhappyhour.com", "frankiapp.com", "whatsvegan.com",
                   "happyhourfinder.com", "gayot.com")
# The October directory scrapes (terms never reviewed): never fetched, never cited, never stored as evidence. An
# agent run still cited happy-hour.nyc for 12 deals in round 3, and our confirmation fetched the page.
EXCLUDED_SOURCES = ("5pm.nyc", "happy-hour.nyc", "drinkersedition.com")
# Deal-listing sites: pages whose content is other businesses' deals, collected (happy-hour finders, chain-deal and
# coupon round-ups, "on the cheap" lists). Round 6: the McDonald's "$4 breakfast meal" that led breakfast answers
# across the US rested on one such page (eatdrinkdeals.com), as did 4 more McDonald's rows and 3 of Pizza Hut's. They
# get the rule the October directories have: never fetched by us, never stored as evidence, never a source a deal
# can rest on (a deal with no other page is not stored; `jobs purge` removes what is). Reasons: their terms were not
# reviewed and re-serving a deal aggregator's listing is the "reselling coupon data" risk CLAUDE.md names; and they
# are a second-hand copy with no date discipline of their own. Criterion for adding a host: its pages list deals of
# many unrelated businesses and it is not the venue, the brand, a press wire or a news / editorial outlet.
DEAL_LISTING_HOSTS = ("eatdrinkdeals.com", "atly.com", "happyhopper.app", "heavenlyhappyhour.com", "frankiapp.com",
                      "happyhourfinder.com", "thehappyhourfinder.com", "ultimatehappyhours.com", "gotime.com",
                      "hhrevolution.com", "happyhourcity.com", "sandiegohappyhours.com", "happyhours.com",
                      "kingofhappyhour.com", "livingonthecheap.com", "milehighonthecheap.com", "thekrazycouponlady.com",
                      "doctorofcredit.com", "groupon.com", "restaurant.com", "retailmenot.com", "coupons.com",
                      "slickdeals.net", "knoji.com", "dealspotr.com", "offers.com", "couponfollow.com", "wethrift.com",
                      "simplycodes.com", "hip2save.com", "dealnews.com",
                      "sandiegoexplorer.com",    # (2026-11-18: neighbourhood happy-hour round-ups)
                      "thedrinknation.com")      # (2026-12-22) city bar directories; the map gave New York's as one bar's website


def deal_listing(url: str | None) -> bool:
    return _in(host_of(url), DEAL_LISTING_HOSTS)


def excluded_source(url: str | None) -> bool:
    """A page we never fetch, never cite and never keep as evidence: the October directory scrapes and every
    deal-listing site (DEAL_LISTING_HOSTS)."""
    h = host_of(url)
    return _in(h, EXCLUDED_SOURCES) or _in(h, DEAL_LISTING_HOSTS)


EDITORIAL_HOSTS = ("eater.com", "timeout.com", "theinfatuation.com", "thrillist.com", "sandiegomagazine.com",
                   "sandiegoreader.com", "sandiegouniontribune.com", "sfgate.com", "nytimes.com", "patch.com",
                   "axios.com", "austinchronicle.com", "culturemap.com", "grubstreet.com", "secretnyc.co",
                   "kpbs.org", "sandiegoville.com", "pacificsandiego.com", "sdnews.com", "timesofsandiego.com",
                   "austin360.com", "statesman.com", "do512.com", "gothamist.com", "nypost.com", "ny.eater.com",
                   "today.com", "usatoday.com", "people.com", "foodandwine.com", "delish.com", "allrecipes.com",
                   "restaurantbusinessonline.com", "nrn.com", "qsrmagazine.com",
                   "fastfoodpost.com", "chewboom.com", "brandeating.com", "thestreet.com", "cnn.com", "cbsnews.com",
                   "nbcnews.com", "foxbusiness.com", "businessinsider.com", "parade.com", "tasteofhome.com",
                   "mashed.com", "thetakeout.com", "eatthis.com", "newsweek.com", "forbes.com", "axios.com",
                   "fabuloushillcrest.com")     # (a business district's calendar the map gave Crest Cafe as its website)
PRESS_HOSTS = ("prnewswire.com", "businesswire.com", "globenewswire.com")
# (2026-12-10, owner direction via the orchestrator: lift rules that cost recall) reputable outlets whose ONE dated
# report of a chain offer counts when the chain's own site shows us none of its offers (refused, script-only):
# restaurant trade press, wires and major national outlets. Food blogs and deal round-ups are not on it.
NEWS_HOSTS = ("nrn.com", "qsrmagazine.com", "restaurantdive.com", "restaurantbusinessonline.com", "fsrmagazine.com",
              "nationsrestaurantnews.com", "foodandwine.com", "today.com", "usatoday.com", "people.com", "cnn.com",
              "cbsnews.com", "nbcnews.com", "abcnews.go.com", "apnews.com", "reuters.com", "foxbusiness.com",
              "businessinsider.com", "cnbc.com", "nytimes.com", "washingtonpost.com", "newsweek.com", "forbes.com",
              "thestreet.com", "axios.com", "fb101.com")
# (a release on a press wire is the chain's own word when the chain issued it: `press`; someone else's release on a
# wire, a delivery app's promo for the chain, is not a news report and does not stand alone)
SINGLE_REPORT_DAYS = 30     # how long one such report supports an offer that states no end date


def news_report(url: str | None) -> bool:
    """A page of a reputable outlet (NEWS_HOSTS): one dated report of a chain offer from it can stand alone."""
    return bool(url) and _in(host_of(url), NEWS_HOSTS)


def single_report_current(e: dict, today, valid_to=None) -> bool:
    """(2026-12-10) A reputable report (news_report) that we read with the offer's facts on it (page_confirmed) and
    that supports the offer today: the offer's stated end is still ahead, else the report is at most
    SINGLE_REPORT_DAYS old."""
    if not (e.get("page_confirmed") and news_report(e.get("url"))):
        return False
    t = today if not isinstance(today, str) else _parse_date(today)
    vt = _parse_date(valid_to) if isinstance(valid_to, str) else valid_to
    if vt and t and vt >= t:
        return True
    sd = _parse_date(e.get("source_date"))
    return bool(sd and t and timedelta(days=-7) <= t - sd <= timedelta(days=SINGLE_REPORT_DAYS))
# hosts where many unrelated businesses live under one registrable domain: only the full host can identify a venue
SHARED_HOSTS = ("square.site", "wixsite.com", "squarespace.com", "weebly.com", "godaddysites.com", "business.site",
                "wordpress.com", "blogspot.com", "linktr.ee", "carrd.co", "webflow.io", "myshopify.com",
                "github.io", "site123.me", "popmenu.com", "bentobox.com", "getbento.com", "orderingapp.com",
                # (2026-12-16, NYC outreach review: Commonwealth's row came from commonwealth-bar.vercel.app, an
                # unofficial redesign its own site never links) free app-hosting platforms: one tenant per subdomain
                "vercel.app", "netlify.app", "pages.dev", "web.app", "firebaseapp.com", "herokuapp.com",
                "onrender.com", "glitch.me", "framer.website", "framer.ai", "replit.app", "lovable.app",
                # (2026-12-22) ordering and page platforms found on the map: 5+ unrelated venues on subdomains, 8 in 10
                # named for their venue, 2 in 10 at most for the domain (docs/DECISIONS.md "Ordering platforms ...")
                "webs.com", "kwickmenu.com", "menufy.com", "toast.site", "dine.online", "food96.com", "wix.com",
                "menu11.com", "restaurants-us.com", "cafe-inspector.com", "heartland.us", "getsauce.com", "canva.site",
                "cafes-city.com", "cloveronline.com", "cafes-usa.com", "restaurant-facilities.com", "goodbistros.com",
                "menu-res.com", "eatbu.com", "24cafes.com", "cafesplanet.com", "yolasite.com", "olo.com",
                "mycloveronline.com", "millionsofcafes.com", "favorite-cafes.com", "s4shops.com", "local-cafes.com",
                "edan.io", "food73.com", "vpweb.com", "food-ts.com", "res-menu.com", "ueniweb.com", "menutoeat.com",
                "ambz.com", "cafes-nearby.com", "cafes-world.com", "food62.com", "bzlnk.com", "top-cafes.com",
                "eatintakeout.net", "smartonlineorder.com", "tumblr.com", "food90.com", "food74.com", "amlnk.com",
                "homestead.com", "tripod.com", "lbu.com", "hungerrush.com", "food93.com", "fronteats.com",
                "t2-food.com", "webnode.com", "attractionsbook.com", "food87.com", "restaurants-info.com",
                "advertory.com", "e-tab.com", "orders.co", "clover.com", "squareup.com", "order.online", "chowbus.com", "chownow.com", "cafes-guide.com", "food83.com", "aiyaorder.us",
                "restaurantwebexpert.com", "food-pi.com", "ewbz.net", "a-zcompanies.com", "menu-world.com",
                "restaurants-world.com", "placestars.com", "weeblyte.com", "smiledining.com", "twupro.com", "hub.biz",
                "ordersnapp.com", "uorder.io", "ebizz.net", "m988.com", "comcastbiz.net", "jeeq.io",
                "orderexperience.net", "chinesemenu.com", "takeout7.com", "shopsettings.com", "restaurantsnapshot.com",
                "res-nest.com", "res-menu.net", "mapforfood.com", "gotoeat.net", "company.site", "jimdo.com",
                "webstarts.com", "as.me", "uk.com", "bite2go.com", "hey-restaurants.com", "blizzfull.com",
                "samsbiz.com", "powersites.net", "negocio.site", "cafestation.space", "simplesite.com", "foodjoyy.com",
                "berlindoener.info", "orengeo.com", "froogleorders.com", "food-24h.com", "mobile-webview2.com",
                "foodtecsolutions.com", "ypguides.net", "site.mobi", "mobilebytes.com", "iposeats.com",
                "goodbistro.space", "catertrax.com", "owst.jp", "bzzp.net", "bzfs.com", "applova.menu", "bobog.com",
                "synthasite.com", "revelup.online", "resos.com", "pizzamico.com", "myrestaurantpage.website",
                "muncho.io", "letseat.at", "jerseyshore.com", "hibustudio.com", "food95.com", "food61.com", "etsy.com",
                "enjoyablecafes.space", "4-food.com", "tripleseat.com", "slue.io", "ecwid.com", "securetree.com",
                "zenfoody.com", "vitrinevirtual.net", "pubconstructor.website", "peblla.com",
                "onataste.fr", "netwaiter.com", "lunchroomusa.xyz", "jimdofree.com", "itemorder.com",
                "hibuwebsites.com", "goto-restaurants.com", "eateryworld.website", "drinkandfood.website",
                "cylex-usa.com", "carry-out.com", "bistrobiz.website", "bestbistrozone.website",
                "bartgrocerybbq.com", "signonsandiego.com", "mobile-webview3.com", "hiraccoon.com", "withbites.com",
                "hipierce.com", "activemenus.com")
_TWO_PART_TLDS = ("co.uk", "com.au", "co.nz", "com.mx", "co.jp", "com.br", "co.za")
_GENERIC = {"the", "a", "an", "and", "of", "bar", "grill", "restaurant", "cafe", "kitchen", "pub", "tavern", "co",
            "company", "inc", "llc", "house", "room", "eatery", "bistro", "lounge", "cantina", "taqueria", "sd", "nyc"}
_WORD_STOP = {"with", "from", "that", "this", "your", "ours", "each", "every", "daily", "select", "special",
              "specials", "deal", "deals", "happy", "hour", "hours", "only", "menu", "price", "prices", "food",
              "drink", "drinks", "item", "items", "free", "half", "night", "nights", "day", "days", "open", "close",
              "until", "during", "available", "offer", "offers", "dine", "order", "plus", "more", "week", "weekly",
              "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "weekday", "weekdays",
              "weekend", "weekends", "all", "and", "the", "for", "off", "any", "get", "one", "two", "per"}


def host_of(url: str | None) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(url or "").hostname or "").lower().rstrip(".").removeprefix("www.")
    except ValueError:
        return ""


def reg_domain(host: str) -> str:
    """Registrable domain, near enough (last two labels; three for the common two-part suffixes)."""
    h = (host or "").lower().removeprefix("www.")
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    return ".".join(parts[-3:]) if ".".join(parts[-2:]) in _TWO_PART_TLDS else ".".join(parts[-2:])


def _in(host: str, table) -> bool:
    return any(host == b or host.endswith("." + b) for b in table)


def _squash(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", (s or "").lower().replace("&", "and"))
                  .encode("ascii", "ignore").decode())


def _name_core(name: str | None) -> str:
    words = [w for w in re.split(r"[^a-z0-9]+", unicodedata.normalize("NFKD", (name or "").lower().replace("'", "")
             .replace("’", "").replace("&", " and ")).encode("ascii", "ignore").decode()) if w]
    core = "".join(w for w in words if w not in _GENERIC)
    return core or "".join(words)


def _name_in_host(name: str | None, host: str) -> bool:
    """'City Tacos' owns citytacossd.com; 'Encontro North Park' owns encontronorthpark.com."""
    core = _name_core(name)
    if not host or (len(core) < 5 and len(_squash(name)) < 6) or _in(host, SOCIAL_HOSTS) or _in(host, DIRECTORY_HOSTS) or \
            _in(host, EDITORIAL_HOSTS) or _in(host, PRESS_HOSTS):
        return False
    labels = host.split(".")
    stem = _squash("".join(labels[:-1]) if not _in(host, SHARED_HOSTS) else labels[0])
    if len(core) >= 5 and core in stem:
        return True
    full = _squash(name)
    if len(full.removeprefix("the")) >= 7 and full.removeprefix("the") in stem:   # 'Bar Ella' owns barellapb.com (its core, "ella", is too short alone)
        return True
    return len(stem) >= 6 and full.startswith(stem.removeprefix("the")) and len(stem) >= 0.6 * len(full)


def name_host_owned(venue: dict | None, host: str) -> bool:
    """(2026-12-16) A host named for the business counts as the venue's own site (_name_in_host), except a tenant of a
    shared platform (SHARED_HOSTS: a free *.vercel.app, *.wixsite.com, ... subdomain) while the venue's website on file
    is another, non-shared site: anyone can put a venue's name on a free subdomain (commonwealth-bar.vercel.app, an
    unofficial redesign with other terms, while commonwealthbar.com is the bar's own). Pure."""
    v = venue or {}
    if not _name_in_host(v.get("name"), host):
        return False
    if not _in(host, SHARED_HOSTS):
        return True
    wh = host_of(v.get("website"))
    if not wh or _in(wh, SOCIAL_HOSTS) or _in(wh, DIRECTORY_HOSTS) or _in(wh, EDITORIAL_HOSTS) or _in(wh, SHARED_HOSTS):
        return True
    return reg_domain(wh) == reg_domain(host)


def claimed_site_ok(name: str | None, site: str | None) -> str | None:
    """The host of a website an agent says is the venue's own, if that is believable: not a social, directory,
    editorial, press or shared-platform host, and the host carries a distinctive word of the venue's name ('The
    Harp' -> theharpoceanbeach.com, 'Dunedin New Zealand Eats' -> dunedinsd.com) or its initials. The claim alone
    is never enough, and a believable claim still only yields 'confirmed' once we read the deal on that page."""
    h = host_of(site if re.match(r"^https?://", site or "") else f"https://{site}" if site else "")
    if not h or "." not in h or _in(h, SOCIAL_HOSTS) or _in(h, DIRECTORY_HOSTS) or _in(h, EDITORIAL_HOSTS) or \
            _in(h, PRESS_HOSTS) or h in SHARED_HOSTS:
        return None
    labels = h.split(".")
    stem = _squash("".join(labels[:-1]) if not _in(h, SHARED_HOSTS) else labels[0])
    words = [w for w in re.split(r"[^a-z0-9]+", unicodedata.normalize("NFKD", (name or "").lower().replace("'", "")
             .replace("\u2019", "")).encode("ascii", "ignore").decode()) if w]
    strong = [w for w in words if w not in _GENERIC and len(w) >= 4]
    if any(w in stem for w in strong):
        return h
    initials = "".join(w[0] for w in words)
    return h if len(initials) >= 3 and initials in stem else None


_BRAND_SRC: dict | None = None


def _brand_sources() -> dict:
    """Both brand registries: data/seed/brand_sources.json (the legacy live lookup's: domains, deal pages) and
    data/seed/brand_pages.json (Atlas brand jobs: the brand's own pages by kind, cuisines). A brand in either is a
    known chain."""
    global _BRAND_SRC
    if _BRAND_SRC is None:
        # built whole, then published: a brand job thread that read the half-built dict (no "pages" yet) saw a chain
        # with no pages and skipped it (round 8: IHOP 'no_pages' in a parallel brands-refresh)
        seed = Path(__file__).resolve().parent.parent.parent / "data" / "seed"
        try:
            raw = json.loads((seed / "brand_sources.json").read_text())
            src = {"press": tuple(raw.get("press_wires") or ()),
                   "brands": {_squash(k): v for k, v in (raw.get("brands") or {}).items()}}
        except Exception:  # noqa: BLE001 - the registry is optional
            src = {"press": (), "brands": {}}
        try:
            pages = json.loads((seed / "brand_pages.json").read_text()).get("brands") or {}
        except Exception:  # noqa: BLE001
            pages = {}
        src["pages"] = {_squash(k): v for k, v in pages.items()}
        src["keys"] = {_squash(k): k for k in pages}          # the registry's own spelling (= the deals' brand_key)
        _BRAND_SRC = src
    return _BRAND_SRC


# Per-brand read policy (configured privately: data/seed/brand_pages.json and data/seed/chain_seed.json flags, the
# per-chain file of atlas/brand_policy.py). ATLAS_BRAND_READ_POLICY is its global switch; =0 stops every automated
# read of the marked chains' domains and of Wayback captures of them (no brand-page job, no re-check fetch, never a
# source at ingest), except a feed the chain granted us (`feeds`, granted_feed).
READ_POLICY = _switch("ATLAS_BRAND_READ_POLICY")


@functools.lru_cache(maxsize=1)
def _seed_policy() -> tuple:
    try:
        p = Path(__file__).resolve().parent.parent.parent / "data" / "seed" / "chain_seed.json"
        return tuple(c for c in json.loads(p.read_text()).get("chains") or [] if c.get("read_policy") and c.get("brand_key"))
    except Exception:  # noqa: BLE001 - the seed list is optional
        return ()


def _policy_domains() -> tuple:
    out: dict[str, str] = {}
    for k, v in (_brand_sources().get("pages") or {}).items():
        if isinstance(v, dict) and v.get("read_policy"):
            for d in v.get("domains") or []:
                if d:
                    out[reg_domain(str(d).lower())] = k
    for c in _seed_policy():          # (2026-12-15) the seed chains' own `read_policy` flags count too
        d = str(c.get("domain") or "").lower().strip()
        if d:
            out.setdefault(reg_domain(d), _squash(c["brand_key"]))
    return tuple(out.items())


def policy_domains() -> dict[str, str]:
    """{registered domain: brand_key} for every chain marked `read_policy` in the brand-pages registry or the seed list."""
    return dict(_policy_domains())


def granted_feed(url: str | None, brand_key: str | None = None) -> bool:
    """(2026-12-15) The URL is a feed a chain granted us in writing (brand_pages.json `feeds`: [{url, kind
    opt_in|licensed, grant, granted_at}], `grant` naming the written permission or licence). A granted feed is read
    whatever ATLAS_BRAND_READ_POLICY says. A feed without a `grant` counts for nothing."""
    if not url:
        return False
    pages = _brand_sources().get("pages") or {}
    entries = [pages.get(_squash(brand_key))] if brand_key else list(pages.values())
    for v in entries:
        for f in (v or {}).get("feeds") or [] if isinstance(v, dict) else []:
            if isinstance(f, dict) and f.get("grant") and f.get("url") and url.startswith(str(f["url"])):
                return True
    return False


def brand_domains() -> dict[str, str]:
    """{registered domain: squashed brand key} of every chain's own domains (brand-pages registry and seed list)."""
    out: dict[str, str] = {}
    for k, v in (_brand_sources().get("pages") or {}).items():
        for d in (v.get("domains") or []) if isinstance(v, dict) else []:
            if d:
                out.setdefault(reg_domain(str(d).lower()), k)
    for c in _seed_all():
        d = str(c.get("domain") or "").lower().strip()
        if d and c.get("brand_key"):
            out.setdefault(reg_domain(d), _squash(c["brand_key"]))
    return out


@functools.lru_cache(maxsize=1)
def _seed_all() -> tuple:
    try:
        p = Path(__file__).resolve().parent.parent.parent / "data" / "seed" / "chain_seed.json"
        return tuple(json.loads(p.read_text()).get("chains") or [])
    except Exception:  # noqa: BLE001
        return ()


def policy_chains() -> dict[str, str]:
    """{alias_key(brand_key): its note} for every chain marked `read_policy` in the brand-pages registry or the seed list."""
    out = {alias_key(c["brand_key"]): str(c.get("read_policy")) for c in _seed_policy()}
    return out | {alias_key(k): str(v.get("read_policy")) for k, v in (_brand_sources().get("pages") or {}).items()
                  if isinstance(v, dict) and v.get("read_policy")}


def brand_read_policy(url: str | None, read_policy: bool | None = None) -> str | None:
    """The brand_key whose read policy forbids an automated read of this URL now, else None (free to fetch). The URL
    is the chain's if its host (or the page a Wayback capture holds) is one of the chain's own domains or a
    subdomain (newsroom.example.com). Forbidden when:
    - the chain's per-chain policy is `stop` (atlas/brand_policy.py), whatever ATLAS_BRAND_READ_POLICY says; or
    - the chain is marked `read_policy`, READ_POLICY is off, its policy is not `consented`, and the URL is not a feed the chain
      granted (granted_feed)."""
    if not url:
        return None
    from . import brand_policy
    on = READ_POLICY if read_policy is None else read_policy
    if on and not brand_policy.stopped() and not brand_policy.unread():
        return None                      # the common case: nothing to look up
    a = archived(url)
    h = host_of(a[1] if a else url)
    if not h:
        return None
    rd = reg_domain(h)
    owner = brand_domains().get(rd)
    if owner and brand_policy.policy(owner) == "stop":
        return owner
    if on:
        return None
    k = policy_domains().get(rd)
    if not k or granted_feed(url, k) or brand_policy.policy(k) == "consented":
        return None
    return k


def brand_read_block(brand_key: str, flag: str | None, read_policy: bool | None = None) -> str | None:
    """Why a brand job must not read this chain at all now (None: it may): `brand_policy_stop`, or
    `read_policy_hold` (a `read_policy` chain with READ_POLICY off and no consent; a chain with a granted feed is
    read through the feed only, see discover.read_brand)."""
    from . import brand_policy
    pol = brand_policy.policy(brand_key)
    if pol == "stop":
        return "brand_policy_stop"
    if flag and not (READ_POLICY if read_policy is None else read_policy) and pol != "consented":
        return "read_policy_hold"
    return None


def alias_key(s: str | None) -> str:
    """A name or map brand key folded for alias lookup: possessives dropped, then squashed ("Blimpie America's Sub
    Shop" and the map key "blimpie america sub shop" both give "blimpieamericasubshop")."""
    return _squash(re.sub(r"['’]s\b", "", str(s or "")))


def brand_aliases() -> dict[str, str]:
    """{alias_key(alias): registry brand_key} from the `aliases` of data/seed/brand_pages.json: the map's other names
    and keys for one chain ("Blimpie America's Sub Shop", "DQ Grill & Chill"). Serving reads a branch under an
    alias key as the chain's (rank.attach_brand_deals); the registry gap report counts it as registered."""
    out: dict[str, str] = {}
    reg = _brand_sources()
    for k, v in (reg.get("pages") or {}).items():
        for a in (v.get("aliases") or []) if isinstance(v, dict) else ():
            out[alias_key(a)] = (reg.get("keys") or {}).get(k, k)
    return out


def listed_chain(brand_key: str | None) -> bool:
    """A chain of the registry under any of its map names (brand_aliases: "DQ Grill & Chill"), or one that asked us to stop."""
    from . import brand_policy
    return bool(brand_key) and (brand_info(brand_key)["known"] or alias_key(brand_key) in brand_aliases() or
                                _squash(brand_key) in brand_policy.stopped())


def own_domain(website: str | None) -> str | None:
    """The registered domain of a place's own website; None for a platform's, a directory's or none."""
    h = host_of(website) if website else ""
    return reg_domain(h) if h and not _in(h, SHARED_HOSTS) and classify(website) == "other" else None


@functools.lru_cache(maxsize=4096)
def chain_domains(brand_key: str) -> frozenset:
    """The chain's own domains: the registry's, and the one most of its mapped branches (three at least) give. A smaller
    share is a franchise owner's, a mall's, a co-branded store's (tacobell.com on 24 KFCs) or another owner's of a common name."""
    doms = Counter(d for r in store.connect().execute("SELECT website FROM venues WHERE brand_key=? AND website != ''", (brand_key,))
                   if (d := own_domain(r[0])))
    mine = {d for d, n in doms.items() if n >= 3 and n * 2 > doms.total()}
    return frozenset(mine.union(map(reg_domain, brand_info(brand_key)["domains"])))


def is_chains(venue: dict, keys: list[str]) -> bool:
    """THE test of what a place is: the chain's, by its key or by its own website. Never by the words of its name."""
    return venue.get("brand_key") in keys or any(own_domain(venue.get("website")) in chain_domains(k) for k in keys)


def brand_names(brand_key: str | None) -> list[str]:
    """Every name the registry knows a chain by: its name and aliases (for rank.brand_name_agrees)."""
    pg = (_brand_sources().get("pages") or {}).get(_squash(brand_key)) or {}
    src = (_brand_sources().get("brands") or {}).get(_squash(brand_key)) or {}
    return [str(x) for x in [pg.get("brand"), src.get("brand"), *(pg.get("aliases") or [])] if x]


def brand_kind(brand_key: str | None) -> str | None:
    """The registry's `kind` for a chain ("breakfast" for Denny's, IHOP, Waffle House), or None."""
    pg = (_brand_sources().get("pages") or {}).get(_squash(brand_key)) or {}
    return pg.get("kind") or None


@functools.lru_cache(maxsize=1)
def _seed_domain_map() -> dict[str, list[str]]:
    """{alias_key(seed key or name): [domain]} from data/seed/chain_seed.json (servable entries)."""
    p = Path(__file__).resolve().parents[2] / "data" / "seed" / "chain_seed.json"
    out: dict[str, list[str]] = {}
    try:
        chains = json.loads(p.read_text()).get("chains") or []
    except (OSError, ValueError):
        return out
    for c in chains:
        if c.get("domain") and c.get("servable", True):
            for k in (c.get("brand_key"), c.get("name")):
                if k:
                    out.setdefault(alias_key(k), [str(c["domain"]).lower()])
    return out


def _seed_domains(brand_key: str | None) -> list[str]:
    return list(_seed_domain_map().get(alias_key(brand_key), []))


def brand_info(brand_key: str | None) -> dict:
    """{'key', 'name', 'domains': [...], 'urls': [...], 'pages': [{url, kind, probe}], 'cuisines': [...], 'known'}
    from the brands table, data/seed/brand_sources.json and data/seed/brand_pages.json."""
    out = {"key": brand_key, "name": brand_key or "", "domains": [], "urls": [], "pages": [], "cuisines": [],
           "known": False, "issuers": []}
    if not brand_key:
        return out
    reg = _brand_sources()
    pg = reg.get("pages", {}).get(_squash(brand_key))
    if pg:
        out.update(name=pg.get("brand") or brand_key, known=True)
        out["domains"] += [d.lower() for d in pg.get("domains") or []]
        # a page probed as robots-disallowed is never read (2026-11-19: joejuice / papamurphys were held in the seed)
        out["pages"] = [dict(p) for p in pg.get("pages") or [] if p.get("url") and p.get("probe") != "robots_disallow"]
        out["urls"] += [p["url"] for p in out["pages"]]
        out["cuisines"] = [c for c in pg.get("cuisines") or [] if c]
        out["issuers"] = [str(x) for x in pg.get("issuers") or [] if x]
    src = reg["brands"].get(_squash(brand_key))
    if src:
        if not pg:
            out["name"] = src.get("brand") or brand_key
        out["known"] = True
        out["domains"] += [d.lower() for d in src.get("domains") or []]
        out["urls"] += [s["url"] for s in src.get("sources") or [] if s.get("url")]
    try:
        r = store.connect().execute("SELECT name, domains, deals_url FROM brands WHERE brand_key=?",
                                    (brand_key,)).fetchone()
    except Exception:  # noqa: BLE001
        r = None
    if r:
        if r["name"] and not src and not pg:
            out["name"] = r["name"]
        try:
            out["domains"] += [d.lower() for d in json.loads(r["domains"] or "[]")]
        except ValueError:
            pass
        if r["deals_url"]:
            out["urls"].insert(0, r["deals_url"])
    if not out["known"]:
        # (review of PR #38) a seed-list chain the registry lacks: the seed's domain is its own site. Without it
        # outback.com was not Outback Steakhouse's page (its name is not in the host), and all 7 offers read there
        # (the $15.99 three-course meal, the four weekday deals) were dropped as 'untrusted'
        out["domains"] += _seed_domains(brand_key)
    out["domains"] = list(dict.fromkeys(reg_domain(d) for d in out["domains"] if d))
    out["urls"] = list(dict.fromkeys(out["urls"]))
    return out


# (2026-11-18, review of PR #25) A press-wire page is the chain's own publication only when the chain (or its parent)
# issued it: PR Newswire names the issuer in <meta name="author"> and under "News provided by"; GlobeNewswire and
# Business Wire answer 403 to our fetcher (2026-11-18), their markup is matched loosely. A wire release another company
# issued (a delivery app, a franchisee group, a sponsor) is a third-party report of the chain's offer, not the chain's.
_ISSUER_RX = (re.compile(r'<meta\s+name=["\']author["\']\s+content=["\']([^"\']{2,120})["\']', re.I),
              re.compile(r'News provided by\s*</[^>]+>\s*(?:<[^>]+>\s*)*([^<]{2,120})<', re.I),
              re.compile(r'<meta\s+name=["\']DC\.Publisher["\']\s+content=["\']([^"\']{2,120})["\']', re.I),
              re.compile(r'\bSource:\s*(?:<[^>]+>\s*)*([^<\n]{2,120})<', re.I))


def is_wire(url: str | None) -> bool:
    return bool(url) and _in(host_of(url), PRESS_HOSTS)


def wire_issuer(raw: str | None) -> str | None:
    """The issuing company of a press-wire release page, as the wire states it, or None."""
    import html as _h
    for rx in _ISSUER_RX:
        m = rx.search((raw or "")[:600_000])
        if m:
            name = re.sub(r"\s+", " ", _h.unescape(m.group(1))).strip(" -|")
            if name and not re.match(r"(?i)pr newswire|cision|business wire|globenewswire", name):
                return name
    return None


def _issuer_words(s: str) -> str:
    s = _fold(s).replace("'", "").replace("\u2019", "")
    s = re.sub(r"\b(?:the|inc|llc|corp|corporation|co|company|international|restaurants?|brands?|usa|us|america|"
               r"holdings?|group|ltd|plc|sa)\b", " ", re.sub(r"[^a-z0-9 ]", " ", s))
    return " ".join(s.split())


def issuer_is_brand(brand_key: str | None, issuer: str | None) -> bool:
    """True when a wire release's issuer is the chain itself or a parent the registry lists (`issuers`): "Domino's
    Pizza" for Domino's, "Kentucky Fried Chicken" or "Yum! Brands" for KFC; "DoorDash" for McDonald's is not."""
    if not brand_key or not issuer:
        return False
    b = brand_info(brand_key)
    got = _issuer_words(issuer)
    if not got:
        return False
    for cand in [b.get("name") or brand_key, brand_key] + list(b.get("issuers") or []):
        w = _issuer_words(cand)
        if w and (f" {w} " in f" {got} " or f" {got} " in f" {w} " or w.replace(" ", "") == got.replace(" ", "")):
            return True
    return False


_ARCHIVED = re.compile(r"^https?://web\.archive\.org/web/(\d{4})(\d\d)(\d\d)\d{0,8}(?:id_)?/(https?://.+)$")


def archived(url: str | None) -> tuple[str, str] | None:
    """(capture date ISO, original URL) of a Wayback Machine capture URL, else None (2026-11-19: a chain's own deals
    page read from its archived copy when the chain's site refuses our fetcher; discover.archive_copy)."""
    m = _ARCHIVED.match(url or "")
    return (f"{m.group(1)}-{m.group(2)}-{m.group(3)}", m.group(4)) if m else None


# (2026-12-15, docs/CRAWL-RULES.md rule 2 "No access controls defeated") Reading a Wayback capture BECAUSE the site
# refused us (401 / 403 / 451, a challenge, a robots.txt rule) is circumvention: never. A capture may be read only when
# the site or page is gone: the name does not resolve, the connection is refused, or a page that used to exist answers
# 404 / 410 (page_dead); the row then cites the capture and is served as "archived copy of <date>; not checked live".
ARCHIVE_DEAD_NET = ("dns", "connect_refused")
ARCHIVE_DEAD_STATUS = (404, 410)


def page_dead(page) -> str | None:
    """Why a fetched page counts as gone (an archive copy may stand in for it), else None: 'http_404' / 'http_410',
    or the network failure 'dns' / 'connect_refused'. A refusal, challenge, robots.txt rule, timeout or 5xx is never
    gone."""
    if page is None:
        return None
    st = int(getattr(page, "status", 0) or 0)
    if st in ARCHIVE_DEAD_STATUS:
        return f"http_{st}"
    net = getattr(page, "net", None)
    return net if net in ARCHIVE_DEAD_NET else None


def _registry_refused_hosts() -> set[str]:
    """Registered domains with a registry page marked `archive` (brand_pages.json: the site refused our fetcher)."""
    out = set()
    for v in (_brand_sources().get("pages") or {}).values():
        for p in (v.get("pages") or []) if isinstance(v, dict) else []:
            if isinstance(p, dict) and p.get("archive") and p.get("url"):
                out.add(reg_domain(host_of(p["url"]) or ""))
    return out


def archive_refused(url: str | None, con=None) -> str | None:
    """Why the page behind a Wayback capture (or an original URL) may NOT be read from an archive, else None: its site
    refused us. That is a registry `archive` mark on the site (every one records a refusal: 403 to every request, a
    bot wall), or the refusal ladder holding the original's site or page (a 401 / 403 / 451, a challenge or a
    robots.txt rule; a ladder step a person cleared does not count)."""
    if not url:
        return None
    a = archived(url)
    orig = a[1] if a else url
    h = host_of(orig)
    if not h:
        return None
    if reg_domain(h) in _registry_refused_hosts():
        return "the site refused our fetcher (registry `archive` mark)"
    if con is not None:                  # a brand page's own refusal record (discover._note_brand_page)
        try:
            if con.execute("SELECT 1 FROM meta WHERE k=?", (f"brandblock:{orig}",)).fetchone():
                return "the site refused us (brand page refusal record)"
        except Exception:  # noqa: BLE001
            pass
    from .. import livefetch as lf
    r = lf.resting(orig)
    if r:
        return f"the site refused us ({r[0]}: {r[1]})"[:160]
    for key in {lf.site_of(orig), lf.page_key(orig)}:
        st = lf.ladder_get(key) if key else None
        if st and int(st.get("n") or st.get("level") or 0) >= 1 and \
                float(st.get("cleared") or 0) < float(st.get("at") or 0):
            return f"the site refused us before ({st.get('status')}: {st.get('why')})"[:160]
    return None


def classify(url: str, venue: dict | None = None, brand_key: str | None = None) -> str:
    """Evidence kind (store.EVIDENCE_KINDS) decided from the host. An archived copy of a chain's own page is the
    chain's page (brand_site: its own words, of the capture date); any other archived page is 'other'."""
    a = archived(url)
    if a:
        return "brand_site" if brand_key and classify(a[1], None, brand_key) == "brand_site" else "other"
    h = host_of(url)
    if not h:
        return "other"
    if _in(h, SOCIAL_HOSTS):
        return "social"
    if _in(h, PRESS_HOSTS) or _in(h, _brand_sources()["press"]):
        return "press"
    if brand_key:
        b = brand_info(brand_key)
        if reg_domain(h) in b["domains"] or _name_in_host(b["name"], h):
            return "brand_site"
    if venue:
        if h in (venue.get("_owned_hosts") or ()):
            return "venue_site"
        wh = host_of(venue.get("website"))
        if wh and not _in(wh, SOCIAL_HOSTS) and not _in(wh, DIRECTORY_HOSTS) and not _in(wh, EDITORIAL_HOSTS):
            if h == wh or (not _in(wh, SHARED_HOSTS) and reg_domain(h) == reg_domain(wh)):
                return "venue_site"
        if name_host_owned(venue, h):
            return "venue_site"
    if _in(h, DIRECTORY_HOSTS) or _in(h, DEAL_LISTING_HOSTS):
        return "directory"
    if _in(h, EDITORIAL_HOSTS):
        return "editorial"
    return "other"


# ---------------- fetching ----------------
PDF_MAX_BYTES = 10_000_000  # a menu PDF larger than this is not read (was 4 MB: Dallas BBQ's 4.6 MB table menu)
# (2026-12-15, review of #268) a PDF a filled row is checked against (`jobs menu-pdf-fill`: its prices come from it) is
# read up to MENU_PDF_MAX_BYTES (Linda's Tavern's menu is 11.3 MB); every other PDF keeps PDF_MAX_BYTES. The refresh
# fills MENU_PDF_URLS at the start of a run (menu_pdf.menu_pdf_urls)
MENU_PDF_MAX_BYTES = 25_000_000
MENU_PDF_URLS: set = set()


def pdf_cap(*urls: str | None) -> int:
    """The byte cap for a PDF read at any of these URLs (the one asked, the hop): MENU_PDF_MAX_BYTES for a registered
    menu PDF, else PDF_MAX_BYTES."""
    if MENU_PDF_URLS and any(u and (u in MENU_PDF_URLS or u.split("#")[0] in MENU_PDF_URLS) for u in urls):
        return max(PDF_MAX_BYTES, MENU_PDF_MAX_BYTES)
    return PDF_MAX_BYTES
PDF_WAITS = "PDF not read: our own reader did not run"
PDF_MIN_CHARS = 200         # less text than this: an image-only scan


# (local precision, 2026-11-20) a page over the byte cap is mostly inline style and script before its words: Yuca Bar's
# Wix home page is 1.56 MB and was cut inside a <style> block at 1.5 MB, so its happy hour, after it, was never read.
# Past the cap, the complete inline <style> / <script> (not JSON-LD) / <svg> blocks and comments read so far are dropped
# and the read goes on, up to PAGE_READ_FACTOR times the cap on the wire; a page of real text is cut as before.
PAGE_READ_FACTOR = 4
# (review of #41) a linear scan, not a regex: the lazy-match regex this replaced re-scanned to the end of the buffer
# from every unclosed "<style" / "<!--", so a 1.5 MB page of them took minutes per chunk, inside the event loop
_CODE_CLOSE = {b"<style": b"</style", b"<script": b"</script", b"<svg": b"</svg", b"<!--": b"-->"}


def _drop_inline_code(buf: bytearray) -> bytearray:
    """The buffer without its complete inline <style> / <script> (JSON-LD kept) / <svg> blocks and comments; an
    unclosed block and everything after it are kept as they are. One pass, each opener searched forward once."""
    b = bytes(buf)
    low = b.lower()
    n, i, out = len(b), 0, bytearray()
    nxt = {o: low.find(o) for o in _CODE_CLOSE}
    while True:
        at = [(p, o) for o, p in nxt.items() if p >= i]
        if not at:
            break
        j, o = min(at)
        k = j + len(o)
        if o != b"<!--" and k < n and low[k:k + 1] not in b" \t\r\n\f>/":
            nxt[o] = low.find(o, k)                          # "<scripts", "<svgicon": not the tag
            continue
        c = low.find(_CODE_CLOSE[o], k)
        end = (c + 3 if o == b"<!--" else low.find(b">", c) + 1) if c >= 0 else 0
        if c < 0 or end <= 0:
            break                                            # unclosed: kept, and the read goes on (_in_open_code)
        if o == b"<script" and b"ld+json" in low[j:low.find(b">", j)]:
            out += b[i:end]                                  # JSON-LD carries the venue's hours and offers
        else:
            out += b[i:j] + b" "
        i = end
        for o2, p in nxt.items():
            if 0 <= p < i:
                nxt[o2] = low.find(o2, i)
    out += b[i:]
    return out


def _in_open_code(buf: bytearray) -> bool:
    """The read so far ends inside an inline <style> / <script> / <svg> block (complete ones were dropped)."""
    last = lambda tags: max(buf.rfind(t) for x in tags for t in (x, x.upper()))  # noqa: E731
    return last((b"<style", b"<script", b"<svg")) > last((b"</style", b"</script", b"</svg"))


# (2026-12-04, atlas/fetch_cause.py) a 200 page shorter than this is looked at for a challenge or a script shell when
# its cause is noted (a failed response always is); longer pages are not scanned (a short page costs a few ms more)
CAUSE_LOOK_CHARS = 64_000


def _robots_kind(why: str, busy_why: str | None = None) -> str:
    """The robots.txt outcome of a fetch stopped at robots.txt (verify._get's why), for its recorded cause."""
    w = why or ""
    if w.startswith("robots override"):      # (2026-12-11) our once-a-day rule for an overridden page
        return "override_spent"
    if w.startswith("disallowed by robots.txt"):
        return "disallowed_cap" if "cap" in w else "disallowed"
    if busy_why and w == busy_why:
        return "busy"
    m = re.match(r"robots\.txt HTTP (\d+)", w)
    if m:
        return f"http_{m.group(1)}"
    if "unreachable" in w:
        return "unreachable"
    if "redirect" in w:
        return "redirect_refused"
    return "other"


class _P:  # the little a check needs from a fetched page
    def __init__(self, url, status=0, text="", ctype="", error=None):
        self.url, self.status, self.text, self.content_type, self.error = url, status, text, ctype, error
        self.final_url = url
        self.cut = False        # the body was cut off by the caller's deadline (not the byte cap)
        # (2026-12-06, docs/DECISIONS.md "Rescreen outage guard per network") no request went out: our own queue for
        # the page's shared network (net_slot) or its pace turn came after the deadline. Not the site's answer
        # (2026-12-23) or it is a PDF and our reader did not run (PDF_WAITS)
        self.own_wait = False
        # (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") the answer was a throttle (429, or 503 with
        # Retry-After), or a rest one set: "not now", never the site refusing us. Callers retry the site later
        self.throttled = False
        # (2026-12-15) the network failure behind an error (livefetch.net_error_kind: 'dns', 'connect_refused', ...)
        self.net = None
        # (2026-12-22, docs/DECISIONS.md "No answer is not a dead site") the same for the page or its robots.txt: no
        # HTTP answer came, and why. 'dns_unsure': the lookup failed on our side, so nothing is known about the site
        self.unreached = None


def _cap(lf, url: str, asked: int | None) -> int:
    """Bytes read of one answer: MAX_BYTES or less; only a sitemap may be asked for up to SITEMAP_BYTES."""
    return min(asked or lf.MAX_BYTES, lf.SITEMAP_BYTES if re.search(r"\.xml(\.\d+)?$", url) else lf.MAX_BYTES)


async def _get(client, lf, url: str, deadline: float, max_bytes: int | None = None, req_timeout_s: float | None = None,
               cache: bool = True, robots_timeout_s: float | None = None):
    """One polite GET, the one fetch every Atlas path makes (client: livefetch.client(), honest User-Agent, public
    addresses only). On every hop (the page and up to livefetch.MAX_REDIRECTS redirects, same host or not): livefetch.blocked, a host resting
    from a refusal (answered with that refusal, never sent), robots.txt, the host's pace (livefetch.turn: GAP_S or its
    Crawl-delay), the shared network's slot (net_slot). A 401 / 403 / 451, a bot-wall page or a robots.txt rule
    against the page rests the host (or the page) on the refusal ladder (livefetch.rest: 72 h, 30 days, then do not
    ask until a human clears it; a longer Retry-After is honoured). A 429, or a 503 with Retry-After, is a throttle:
    the host rests for the time asked (livefetch.throttle), off the ladder, and the answer is marked throttled. Nothing is retried: a refused request is answered
    from the rest for every later caller. max_bytes and req_timeout_s tighten the per-page caps (the site sweep reads at most
    SWEEP_PAGE_BYTES of a page); cache=False keeps the page out of the 15-minute in-memory cache."""
    from urllib.parse import urljoin
    max_bytes = _cap(lf, url, max_bytes)
    c = lf.CACHE.get(url)
    if c is not None and (c.ok or c.error):
        return _P(url, c.status, c.text, c.content_type, c.error)
    cur = url
    ov_any = False                      # (2026-12-11) a hop was read under the robots.txt exception
    seen = {"robots": None}             # (the cause's robots outcome once robots.txt allowed a hop)

    def noted(out, stage: str, r=None, robots: str | None = "", text: str | None = None, ctype: str = "",
              exc: BaseException | None = None, **kw):
        # (2026-12-04, atlas/fetch_cause.py) the cause of what this fetch gave, kept in memory for the verdict written
        # from it. Record only: reads what is already in hand (the response's headers, the text already read), never
        # fetches, never raises, returns `out` unchanged. Every derived field is computed inside the try.
        try:
            note = getattr(lf, "note_cause", None)
            if note is None:
                return out
            hdr = getattr(r, "headers", None) if r is not None else None
            st = int(getattr(out, "status", 0) or 0)
            err = str(getattr(out, "error", None) or "")
            cz = {"stage": stage, "status": st, "robots": seen["robots"] if robots == "" else robots,
                  "error": err[:200] or None, "content_type": (getattr(out, "content_type", "") or ctype or None)}
            if hdr is not None:
                cz["server"] = (hdr.get("server") or "")[:80] or None
                cz["edge"] = lf.edge_of(hdr)
            if stage == "robots":
                cz["robots"] = _robots_kind(err, getattr(lf, "NET_BUSY_WHY", None))
                if "sg-captcha" in err:      # SiteGround's wall on robots.txt (livefetch.SG_CHALLENGE_WHY)
                    cz["edge"] = cz["challenge"] = "siteground"
                if lf.VERCEL_WHY in err:
                    cz["edge"] = cz["challenge"] = "vercel"
                if cz["robots"] == "unreachable":
                    cz["net_error"] = getattr(lf, "ROBOTS_NET", {}).get(lf.host_of(cur))
            if exc is not None:
                cz["net_error"] = lf.net_error_kind(exc)
            if text is not None and (stage == "challenge" or st != 200 or len(text) < CAUSE_LOOK_CHARS):
                # (cheap: a failed response or a small page; a long readable page is not scanned)
                cz["challenge"] = lf.challenge_of(st, hdr, text) or ("other" if stage == "challenge" else None)
                cz["body"] = lf.body_kind(text, ctype)
            cz.update(kw)
            note(url, cz, cur if cur != url else None)
        except Exception:  # noqa: BLE001
            pass
        return out
    try:
        asked: set = set()                  # (an address met twice is a loop: no more requests)
        while len(asked) <= lf.MAX_REDIRECTS and cur not in asked:
            asked.add(cur)
            why = lf.blocked(cur)
            if why:
                return noted(_P(url, error=f"blocked: {why}"), "blocked_host")
            pol = brand_read_policy(cur)    # (2026-12-15) a chain set to `stop`, or a `read_policy` chain with the switch off
            if pol:
                return noted(_P(url, error=f"blocked: brand read policy ({pol})"), "blocked_host")
            if archived(cur):            # (2026-12-15) never an archive copy of a page whose site refused us
                why = archive_refused(cur)
                if why:
                    return noted(_P(url, error=f"blocked: archive copy refused ({why})"), "blocked_host")
            rested = lf.resting(cur)     # (2026-12-11: a robots.txt rest of a page the exception may cover is lifted)
            ov_rule = None
            if not rested:
                ok, why = await lf._robots_ok(client, cur, deadline, robots_timeout_s)
                if not ok and (why or "").startswith("disallowed by robots.txt") and "cap" not in why:
                    # (2026-12-11, docs/CRAWL-RULES.md rule 4, owner-approved) a venue's own home / menu / specials /
                    # events page a `*` group refuses, when no group names us: read, once a day per page, logged
                    ov = getattr(lf, "robots_override", None)
                    ov_rule = ov(cur) if ov else None
                    kept = lf.override_kept(cur) if ov_rule else None
                    if kept is not None:      # read under the exception minutes ago in this process: no new request
                        out = _P(url, kept.status, kept.text, kept.content_type, kept.error)
                        out.final_url = kept.final_url or cur
                        return noted(out, "http", robots="override")
                    if ov_rule and not lf.crawl_rules.override_due(cur):
                        out = _P(url, error=f"{lf.crawl_rules.OVERRIDE_PREFIX}: not due, once a day per page ({ov_rule})")
                        out.own_wait = True       # (our own once-a-day rule, not the site's answer)
                        return noted(out, "robots", robots="override_spent")
                    if ov_rule:
                        ok, ov_any = True, True
                if not ok:
                    if (why or "").startswith("disallowed by robots.txt") and "cap" not in why:
                        # (2026-11-23) the site's robots.txt refuses this page: a refusal on the ladder, for the
                        # page (or the host, when its rules refuse the site's root too); a robots.txt that failed
                        # to load (5xx, timeout, over the cap) is not a refusal
                        root = lf.urlparse(cur)._replace(path="/", query="", fragment="").geturl()
                        whole = not (await lf._robots_ok(client, root, deadline, robots_timeout_s))[0]
                        lf.rest(cur, 0,"robots.txt disallows" + (" the site" if whole else " the page"),
                                kind="robots", page=not whole)
                    if lf.SG_CHALLENGE_WHY in (why or ""):        # an "are you human" page in place of robots.txt
                        lf.rest(cur, 0, f"{lf.WALL_WHY} (sg-captcha)", kind="wall")
                    if lf.VERCEL_WHY in (why or ""):
                        lf.rest(cur, 0, lf.VERCEL_WHY, kind="wall")
                    out = _P(url, error=why or "robots")
                    if "unreachable" in (why or ""):
                        out.unreached = getattr(lf, "ROBOTS_NET", {}).get(lf.host_of(cur))
                    out.own_wait = why == getattr(lf, "NET_BUSY_WHY", None)    # (our queue: robots.txt not asked)
                    out.throttled = lf.throttle_error(why)        # (robots.txt answered 429 / 503 Retry-After)
                    return noted(out, "robots")
                seen["robots"] = "override" if ov_rule else "allowed"
                if not await lf.turn(cur, deadline):     # its turn (GAP_S / Crawl-delay) would come after the deadline
                    out = _P(url, error=f"paced: next turn after the deadline (Crawl-delay {lf.crawl_delay(cur):g} s)")
                    out.own_wait = True
                    return noted(out, "paced")
                rested = lf.resting(cur)                 # (refused while this request waited for its turn)
            if rested:
                out = _P(url, rested[0], error=f"{rested[1]} (host resting)")
                out.throttled = lf.throttle_error(out.error)
                return noted(out, "resting", robots=seen["robots"] or "not_checked")
            async with lf.net_slot(client, cur, deadline) as slot, contextlib.AsyncExitStack() as stack:
                left = deadline - time.monotonic()
                if not slot or left <= 0.1:      # (no slot: its shared host's queue, livefetch.NET_CONCURRENCY)
                    out = _P(url, error="timeout")
                    out.own_wait = True
                    return noted(out, "no_slot")
                if ov_rule:     # every robots.txt override is logged as it is sent (host, path, rule, time)
                    lf.crawl_rules.log_override(cur, ov_rule)
                r = await stack.enter_async_context(client.stream(
                    "GET", cur, timeout=lf.httpx.Timeout(min(req_timeout_s or REQ_TIMEOUT_S, left), connect=3.0),
                    follow_redirects=False))
                lf.note_status(cur, r.status_code)
                status = lf.answered(r.status_code, r.headers)
                if status == 429:
                    # (2026-12-06, "A throttle is not a refusal") too many requests: the host rests for its
                    # Retry-After / backoff (livefetch.throttle), never on the refusal ladder; the body is not read
                    lf.throttle(cur, 429, "HTTP 429", lf.retry_after_s(r.headers.get("retry-after")))
                    out = _P(url, 429, error=f"{lf.THROTTLE_WHY}: HTTP 429")
                    out.throttled = True
                    return noted(out, "throttled", r)
                if status in lf.REFUSED:      # (at once: requests in flight must see it; its words are read below)
                    lf.rest(cur, status, f"HTTP {status}", lf.retry_after(r.headers.get("retry-after")))
                if status in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    cur = urljoin(cur, r.headers["location"])
                    continue
                ctype = (r.headers.get("content-type") or "").lower()
                if "pdf" in ctype or "image/" in ctype:
                    cap = pdf_cap(url, cur)
                    big = int(re.sub(r"\D", "", r.headers.get("content-length") or "") or 0) >= cap
                    if "pdf" in ctype and status == 200 and not big:   # (never downloaded)
                        # a text PDF menu: read its text (pdftotext); an image-only scan gives none and stays 'pdf'
                        import asyncio
                        buf, text, cut = bytearray(), None, False
                        if await asyncio.to_thread(pdf_tool):
                            async for chunk in r.aiter_bytes():
                                buf += chunk
                                cut = len(buf) < cap and time.monotonic() > deadline
                                if cut or len(buf) >= cap:
                                    break
                            text = await asyncio.to_thread(pdf_text, bytes(buf)) if len(buf) < cap else ""
                        if text is None:        # (our tool did not run: not the site's answer, asked again later)
                            out = _P(url, error=PDF_WAITS)
                            out.own_wait = True
                            return noted(out, "pdf_tool")
                        if len(re.sub(r"\s+", "", text)) >= PDF_MIN_CHARS:
                            html_ = "<html><body><pre>" + _html.escape(text) + "</pre></body></html>"
                            p = lf.Page(url, 200, cur, html_, time.time(), 0.0, content_type="text/html; from=pdf")
                            if cache:
                                lf.CACHE.put(p)
                            out = _P(url, 200, html_, p.content_type, None)
                            out.final_url, out.cut = cur, cut
                            return noted(out, "pdf", r)
                        if cut:                 # (our own deadline, mid-download: a failed read, not a PDF without text)
                            out = _P(url, error="ReadTimeout (PDF cut off at our deadline)")
                            out.cut = True
                            return noted(out, "pdf_cut")
                    return noted(_P(url, status, "", ctype, error="pdf" if "pdf" in ctype else "image"),
                                 "pdf" if "pdf" in ctype else "image", r)
                buf, got, dropped_at, cut = bytearray(), 0, -max_bytes, False
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    got += len(chunk)
                    over = False
                    # (review of #41) past the cap, code is dropped again only after another eighth of the cap has
                    # arrived: a few passes per page, not one per network chunk
                    if len(buf) >= max_bytes and len(buf) - dropped_at >= max_bytes // 8:
                        buf = _drop_inline_code(buf)
                        dropped_at = len(buf)
                        over = len(buf) >= max_bytes and not _in_open_code(buf)
                    if over or got >= max_bytes * PAGE_READ_FACTOR or time.monotonic() > deadline:
                        cut = not over and got < max_bytes * PAGE_READ_FACTOR   # our own deadline, mid-body
                        break
                if len(buf) >= max_bytes and len(buf) != dropped_at:
                    buf = _drop_inline_code(buf)             # (what arrived since the last pass)
                if buf[:2] == b"\x1f\x8b":       # gzip the headers do not name (or named once, packed twice)
                    with contextlib.suppress(zlib.error):
                        buf = zlib.decompressobj(31).decompress(buf, max_bytes)
                text = buf.decode(r.encoding or "utf-8", "replace")
                hold = lf.hold_of(status, r.headers, text, ctype)
                if hold:
                    lf.rest(cur, status, hold[1], kind=hold[0])
                    if status not in lf.REFUSED:      # (a wall that answers 200, 202, 405 or 503)
                        return noted(_P(url, status, error="blocked: bot wall"), "challenge", r, text=text, ctype=ctype,
                                     **({"error": hold[1]} if hold[0] == "never" else {}))
                if status == 503 and not hold and lf.is_throttle(503, r.headers):
                    # (2026-12-06) a 503 that names when to come back (Retry-After) and is no challenge: a throttle
                    lf.throttle(cur, 503, "HTTP 503 Retry-After", lf.retry_after_s(r.headers.get("retry-after")))
                    out = _P(url, 503, error=f"{lf.THROTTLE_WHY}: HTTP 503")
                    out.throttled = True
                    return noted(out, "throttled", r, text=text, ctype=ctype)
                # (br, sent unasked: control characters; an old charset not named gives odd letters, never these)
                if status == 200 and len(re.findall(r"[\x00-\x08\x0e-\x1f]", text[:2000])) > 0.02 * len(text[:2000]):
                    enc = r.headers.get("content-encoding") or "no encoding named"
                    return noted(_P(url, 200, "", ctype, error=f"unreadable body ({enc})"), "http", r)
                p = lf.Page(url, status, cur, text, time.time(), 0.0, content_type=ctype,
                            error=None if status == 200 else f"HTTP {status}")
                if cache:
                    lf.CACHE.put(p)   # in memory, <= 15 minutes: several deals of one venue share a page
                if ov_any and hasattr(lf, "override_keep"):
                    lf.override_keep((url, cur), p)
                out = _P(url, status, text, ctype, p.error)
                out.final_url = cur
                # (review of PR #46) a body cut off by our own deadline is not the whole page: the morning refresh
                # never counts a deal missing from it as a miss
                out.cut = cut
                return noted(out, "http", r, text=text, ctype=ctype, cut=bool(cut) or None,
                             **({"error": hold[1]} if hold and hold[0] == "never" else {}))
        return noted(_P(url, error="too many redirects"), "redirects")
    except Exception as e:  # noqa: BLE001 - DNS, TLS, timeouts
        out = _P(url, error="timeout" if "imeout" in type(e).__name__ else type(e).__name__)
        try:
            out.net = out.unreached = lf.net_error_kind(e)
        except Exception:  # noqa: BLE001
            pass
        return noted(out, "exception", exc=e)


def _fetch_pages(urls: list[str], budget_s: float = BUDGET_S, robots_timeout_s: float | None = None,
                 req_timeout_s: float | None = None) -> dict:
    """{url: page} for every url, in parallel, inside the budget (pages of one host one GAP_S / Crawl-delay apart:
    _get). robots_timeout_s: how long a robots.txt may take (background jobs; default livefetch.HOST_TIMEOUT_S).
    req_timeout_s: how long one request may take (default REQ_TIMEOUT_S; brand jobs give slow chain sites longer).
    Tests replace this function."""
    import asyncio
    from .. import livefetch as lf

    async def go():
        deadline = time.monotonic() + budget_s
        async with lf.client() as client:
            tasks = {u: asyncio.create_task(_get(client, lf, u, deadline, robots_timeout_s=robots_timeout_s,
                                                 req_timeout_s=req_timeout_s)) for u in urls}
            done, pending = await asyncio.wait(tasks.values(), timeout=budget_s + 0.3)
            for t in pending:
                t.cancel()
            return {u: (t.result() if t in done and not t.cancelled() and t.exception() is None
                        else _P(u, error="timeout")) for u, t in tasks.items()}

    return lf.run(go()) if urls else {}


EMBEDDED_MARK = "<div data-from='embedded'>"
_DATA_SCRIPT = re.compile(r"<script\b[^>]*\btype=[\"']?application/(?:ld\+)?json[\"']?[^>]*>(.*?)</script\s*>", re.S | re.I)
_PROSE = re.compile(r"[a-zA-Z][a-zA-Z'’]+(?:\s+\S+){2,}")
# (2026-12-10, chain audit) Next.js App Router pages carry their words in React Server Component "flight" chunks,
# `self.__next_f.push([1,"..."])` scripts, not in `__NEXT_DATA__`. Dunkin's deals page moved to it (its $6 meal deal
# is now only there) and Sonic's deals page ($1.99 menu) holds its offers only there. Buffalo Wild Wings' promos page
# shows 219 characters (its $21.99 20-wing bundle among them), so the brand job called it a script shell ('js') and
# never read it; its flight data makes it a readable page.
_FLIGHT = re.compile(r"self\.__next_f\.push\(\[1,\s*(\"(?:[^\"\\]|\\.)*\")\]\)", re.S)
_FLIGHT_STR = re.compile(r'"((?:[^"\\]|\\.){12,600})"')
# a CSS class list ("flex items-center ty-body-1"), not words: at least half its tokens hyphenated or prefixed
_CLASS_TOKEN = re.compile(r"[\w\[\]./%#!&>]*[-:][\w\[\]./%#!&>:-]*")


def _class_list(s: str) -> bool:
    toks = s.split()
    return not re.search(r"[A-Z$.,!?']", s) and sum(bool(_CLASS_TOKEN.fullmatch(t)) for t in toks) * 2 >= len(toks)


def _flight_strings(raw: str) -> list[str]:
    """The string values in a page's Next.js flight chunks (`self.__next_f.push([1, "..."])`), in order."""
    chunks = []
    for m in _FLIGHT.finditer(raw):
        try:
            chunks.append(json.loads(m.group(1)))
        except ValueError:
            continue
    out = []
    for m in _FLIGHT_STR.finditer("".join(chunks)):
        try:
            v = json.loads('"' + m.group(1) + '"')
        except ValueError:
            continue
        if v.startswith("$$"):
            v = v[1:]               # the flight format writes a string that starts with "$" as "$$"
        elif v.startswith("$") and not v[1:2].isdigit():
            continue                # "$L1a", "$undefined": a reference, not words
        out.append(_html.unescape(v) if "&" in v else v)
    return out


def with_embedded(raw: str | None) -> str | None:
    """(2026-11-20, chain coverage) A script-rendered page whose own HTML carries its words as data (Next.js
    `__NEXT_DATA__`, another `application/json` script, JSON-LD): Dunkin's deals page shows 249 visible characters
    and holds "$6 MEAL DEAL ... for just $6" only in `__NEXT_DATA__`. When the visible text is short (< 400
    characters), the data's prose strings (3+ words, no URL or markup) are appended as paragraphs, so every reader of
    the page (the brand job, the table's page check, the reviewer's excerpt, the chain watch) sees the same words.
    (2026-12-10) The prose strings of Next.js App Router flight chunks (`self.__next_f.push`) are read the same way,
    at any visible length (Sonic's deals page shows 468 characters of navigation and holds its $1.99 menu only in
    the flight data), less the lines the page already shows and CSS class lists. Nothing else is fetched; a page
    with no priced prose in its data, or one already read this way, comes back unchanged."""
    if not raw or EMBEDDED_MARK in raw:
        return raw
    flight = "__next_f" in raw
    short = "application/" in raw and len(page_text(raw)) < 400
    if not (flight or short):
        return raw
    visible = page_text(raw) if flight else ""
    seen, lines = set(), []

    def keep(v):
        if isinstance(v, str) and len(v) <= 600 and _PROSE.search(v) and not re.search(r"https?://|[<>{}]|\\u", v):
            s = re.sub(r"\s+", " ", v).strip()
            k = s.lower()
            if k not in seen and not _class_list(s) and not (visible and _fold(s) in visible):
                seen.add(k)
                lines.append(s)

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        else:
            keep(v)
    if short:
        for m in _DATA_SCRIPT.finditer(raw):
            try:
                walk(json.loads(_html.unescape(m.group(1)) if "&quot;" in m.group(1)[:200] else m.group(1)))
            except ValueError:
                continue
    if flight:
        for v in _flight_strings(raw):
            keep(v)
    if not lines or not re.search(r"[$£€]\s?\d", " ".join(lines)):
        return raw
    return raw + "\n" + EMBEDDED_MARK + "".join(f"<p>{_html.escape(s)}</p>" for s in lines[:400]) + "</div>"


# ---------------- matching ----------------
_SCRIPT = re.compile(r"<(script|style|noscript|svg)\b[^>]*>.*?</\1\s*>", re.S | re.I)
_TAG = re.compile(r"<[^>]{0,2000}>")
# a whole tag, quoted attribute values included: site builders put kilobytes of JSON (with '>' in it) into data-
# attributes, which the plain pattern above leaves in the "visible" text (thedecksd.com: 270 KB of it around two
# lines of specials, pushing the heading that names the day out of every excerpt)
# A quoted value may hold '>' but never '<': without that limit one stray apostrophe in a tag or comment made the
# pattern run to the next apostrophe anywhere in the document and swallow the text between (barleymash.com: 125 KB
# of page came out as 503 characters).
_TAG_Q = re.compile(r"<[a-zA-Z/][^<>\"']*(?:(?:\"[^\"<]*\"|'[^'<]*')[^<>\"']*)*>")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
# an image's alt text is the venue's own words for what the picture says (standardhall.com, tgifridays.com and
# messhallharlem.com put the whole special in the alt of a flyer image; 2026-11-17 review of PR #10)
_ALT = re.compile(r"<img\b[^<>]*?\balt=(?:\"([^\"<]*)\"|'([^'<]*)')[^<>]*>", re.I)


def page_text(raw: str) -> str:
    """Visible text (with image alt text), lower-cased, typographic characters folded, single spaces."""
    t = _COMMENT.sub(" ", _SCRIPT.sub(" ", raw or ""))
    t = _ALT.sub(lambda m: f" {m.group(1) or m.group(2) or ''} ", t)
    t = _TAG.sub(" ", _TAG_Q.sub(" ", t))
    # (seed 7) a price whose cents sit in their own tag reads "$14. 95": joined, or no price check can find $14.95
    return re.sub(r"([$£€] ?\d+)\. (\d{2})(?!\d)", r"\1.\2", _fold(_html.unescape(t)))


# (2026-12-22) "mon ~ sat", "11:30am ~ 3pm": a tilde (or swung or wave dash; NFKC folds the full-width one) between two weekdays
# or two clock times is a range, written as the dashes are. Not "~5:30pm" (about) or "monday ~ taco night"
_FOLD_DAY = r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*"
_TILDE = re.compile(rf"(\b{_FOLD_DAY}\.?\s*)[~\u2053\u301c\u223c](?=\s*{_FOLD_DAY}\b)|"
                    r"((?<![$\d.])\d{1,2}(?::\d\d)?\s?(?:[ap]\.?m\b\.?)?\s*)[~\u2053\u301c\u223c]"
                    r"(?=\s*(?:\d{1,2}(?::\d\d)?\s?[ap]\.?m\b|\d{1,2}:\d\d|noon|midnight|clos|late\b))")


def _fold(s: str) -> str:
    s = _fold_chars(s)
    return _TILDE.sub(r"\1\2-", s) if re.search("[~\u2053\u301c\u223c]", s) else s


def _fold_chars(s: str) -> str:
    if s and s.isascii():        # (2026-12-21) nothing below but the case and the spaces changes an ASCII text
        return " ".join(s.lower().split())
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.translate({0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"', 0x2013: "-", 0x2014: "-", 0x2212: "-",
                     0xa0: " ", 0xbd: " 1/2 ", 0x2044: "/"})     # NFKC has already made "½" into "1\u20442"
    return re.sub(r"\s+", " ", s).strip()


def _tight(s: str) -> str:
    return re.sub(r"[^a-z0-9$%]", "", _fold(s))


# (2026-11-19, seed-7 truth) fine print that holds every deal on a chain's page to an account: Dairy Queen's release of
# 2026-10-26 ends "Must create a DQ® Rewards account to receive deal." while the $8 Meal Deal's own lines say nothing,
# so the row was served in six answers as a walk-in deal
_PAGE_ACCOUNT = re.compile(r"\bmust (?:create|have|open|join|download|sign up for|register for|be (?:signed up|enrolled) "
                           r"(?:in|for))\s+(?:an?\s+|the\s+|your\s+)?[\w®™'’&. -]{0,40}?\b(rewards?|loyalty|perks|app)\b"
                           r"[\w®™'’ ]{0,24}?\bto (?:receive|redeem|get|access|use|claim|unlock)\b", re.I)
_ACCOUNT_GATES = {"app", "loyalty", "signup", "new_customer", "membership", "card"}
# a chain's news release (its own newsroom, a wire service): the page kinds whose fine print speaks for all its deals
RELEASE_URL = re.compile(r"://(?:news|newsroom|ir|investors?|stories|media|press)\.|/(?:news|newsroom|press|stories|"
                         r"press-releases?|news-releases?|blog)/|prnewswire|businesswire|globenewswire", re.I)


def page_account_gate(text: str | None) -> str | None:
    """'loyalty' (a rewards account) or 'app' when the page's own words require one for its deals, else None."""
    m = _PAGE_ACCOUNT.search(_fold(text or ""))
    return None if not m else "app" if m.group(1).lower() == "app" else "loyalty"


def gate_from_page(con, deal_id: str, pages: dict) -> str | None:
    """The account gate a chain's RELEASE states in its fine print ({url: visible text}; other pages are skipped) onto a
    row citing it, unless the row already carries an account, sign-up or payment gate. Returns the gate added. The row
    then says it ("needs a rewards account"): an open rewards offer is an answer, labelled (owner, 2026-11-19). Only a
    release: a deals page's fine print belongs to its app offers ("download the app ... to redeem" under McDonald's
    app deals), never to the walk-in meal deals beside them."""
    have = {r[0] for r in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='gate'", (deal_id,))}
    if have & _ACCOUNT_GATES:
        return None
    g = next((x for x in (page_account_gate(t) for u, t in pages.items() if RELEASE_URL.search(u or "")) if x), None)
    if g:
        con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (deal_id, "gate", g))
    return g


def quote_on_page(quote: str | None, text: str, tight: str | None = None) -> bool:
    """Whitespace- and punctuation-insensitive; an elided quote ("a ... b") needs every part; otherwise most of the
    quote's three-word runs must be there."""
    q = _fold(quote or "")
    if len(_tight(q)) < 10:
        return False
    tight = tight if tight is not None else _tight(text)
    parts = [p for p in (_tight(x) for x in re.split(r"\.{3,}|…|\[\.\.\.\]", q)) if len(p) >= 6]
    if parts and sum(len(p) for p in parts) >= 10 and all(p in tight for p in parts):
        return True
    words = re.findall(r"[a-z0-9$%]+", q)
    runs = ["".join(words[i:i + 3]) for i in range(len(words) - 2)]
    if len(runs) < 3:
        return False
    return sum(r in tight for r in runs) / len(runs) >= 0.7


def _words(deal: dict) -> list[str]:
    src = " ".join([deal.get("title") or ""] + [str(i.get("name") or "") for i in _items(deal)])
    out = []
    for w in re.findall(r"[a-z]{4,}", _fold(src)):
        w = w[:-1] if w.endswith("s") and len(w) > 4 else w
        if w not in _WORD_STOP and w + "s" not in _WORD_STOP:
            out.append(w)
    return list(dict.fromkeys(out))


def _items(deal: dict) -> list[dict]:
    it = deal.get("items")
    if isinstance(it, str):
        try:
            it = json.loads(it)
        except ValueError:
            it = []
    return [i for i in (it or []) if isinstance(i, dict)]


def _prices(deal: dict) -> list[float]:
    vals = [i.get("price") for i in _items(deal)] + [deal.get("price")]
    vals += [float(m) for m in re.findall(r"[$£€]\s?(\d+(?:\.\d{1,2})?)", deal.get("title") or "")]
    return list(dict.fromkeys(float(v) for v in vals if isinstance(v, (int, float)) and v > 0))


def _near(text: str, pos: int, words: list[str], span: int = 260) -> bool:
    win = text[max(0, pos - span): pos + span]
    return any(w in win for w in words)


def _bare_price_pat(p: float) -> str:
    """A price as menus write it with no currency sign ("gimlet 12", "white wine 7", "5.50"): the number standing
    alone, not a time, a size, a count of days or part of an address."""
    whole, cents = int(p), round((p - int(p)) * 100)
    num = rf"{whole}" + (rf"\.{cents:02d}" if cents else r"(?:\.00)?")
    return (rf"(?<![\d$£€.:/#-])(?<!\d\s){num}(?![\d.:%/]|\.\d|\s?(?:[ap]\.?m\b|oz\b|pcs?\b|pieces?\b|min|hours?\b|hrs?\b|days?\b|"
            rf"weeks?\b|years?\b|th\b|st\b|nd\b|rd\b|-|–|to\s\d|for\b|people|guests|courses?|ml\b|cl\b|inch|\"|x\b|off\b))")


def bare_prices_near_items(deal: dict, text: str) -> bool:
    """The page (or a verbatim quote) prices the deal's items without a currency sign: every stated price, or two of
    them, stands as a bare number within a few words of one of the deal's item words. Round 4: 157 deals sat at
    'listed, not machine-checked' because "happy hour 4pm-7pm gimlet 12 ..." has no "$"."""
    words = _words(deal)
    prices = [p for p in _prices(deal) if p >= 3 or round(p * 100) % 100]   # (round 8: "slice 1.75" has cents: not a time)
    if not words or not prices:
        return False
    hit = 0
    for p in prices:
        if any(_near(text, m.start(), words, 60) for m in re.finditer(_bare_price_pat(p), text)):
            hit += 1
    return hit >= min(2, len(prices))


def price_item_on_page(deal: dict, text: str) -> bool:
    """One of the deal's prices (or its percent discount) within a few lines of one of its item words."""
    words = _words(deal)
    if not words:
        return False
    for p in _prices(deal):
        for m in re.finditer(_price_pat(p), text):     # (the same token as everywhere: "$7", "7 €", and see cent_alts)
            if _near(text, m.start(), words):
                return True
    title = _fold(deal.get("title") or "")
    for m in re.finditer(r"(\d{1,2})\s?% off|half[- ]?(?:off|price)|\$\s?(\d+) off", title):
        pat = re.escape(m.group(0)).replace(r"\ ", r"\s?").replace("half\\-", "half[- ]?")
        if m.group(1) == "50" or m.group(0).startswith("half"):     # "50% off" and "half off" say the same thing
            pat = r"(?:50\s?% off|half[- ]?(?:off|price)|1/2 (?:off|price))"
        for h in re.finditer(pat, text):
            if _near(text, h.start(), words):
                return True
    return False


def _clock_pat(hhmm: str) -> str | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", hhmm or "")
    if not m:
        return None
    h24, mi = int(m.group(1)), int(m.group(2))
    hs = {str(h24), str(h24 % 12 or 12), f"{h24:02d}", f"{h24 % 12 or 12:02d}"}     # "6", "18", and "06" ("06:00 PM")
    mins = rf":{mi:02d}" if mi else r"(?::00)?"
    return rf"(?:{'|'.join(sorted(hs, key=lambda x: (-len(x), x)))}){mins}\s?(?:[ap]\.?m?\.?)?"


def time_on_page(deal: dict, text: str) -> bool:
    """The deal's window written as a range ("4-5", "2:30pm to 5pm", "4:00 PM - 5:00 PM") near a deal word."""
    a, b = _clock_pat(deal.get("start_time")), _clock_pat(deal.get("end_time"))
    if not a or not b:
        return False
    words = _words(deal) + ["happy hour", "special", "oyster hour", "brunch", "lunch", "late night"]
    pat = rf"(?<![\d:$.]){a}\s?(?:-|to|until|till|til|through|thru)\s?{b}(?![\d:])"
    return any(_near(text, m.start(), words, 320) for m in re.finditer(pat, text))


_PRICE_TOKEN = r"(?:[$£€]\s?{whole}{cents}(?![\d.]\d|\d)|(?<![\d.,]){whole}{cents}\s?[€£](?!\d))"
_DAYISH = re.compile(r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?s?\b|"
                     r"\b(?:daily|every ?day|weekdays?|weekends?|nightly)\b|"
                     r"\b\d{1,2}(?::\d{2})?\s?(?:[ap]\.?m\.?)|\b\d{1,2}(?::\d{2})?\s?(?:-|to|til|till|until)\s?\d{1,2}(?::\d{2})?\b")


def cent_prices_on() -> bool:
    """(2026-12-04, docs/DECISIONS.md "Prices written without a dollar sign before them"; on by default since
    2026-12-08, `ATLAS_CENT_PRICES=0` turns it off) a price
    under a dollar written in cents ("99 cent wings", "25¢ wings", "$.75 boneless") and a price with its sign right
    after the number ("1$ wings", "16$") count as that price wherever a deal's prices are looked up on a page or in a
    quote (every caller of _price_pat: ingest's price check, the confirmer, the chain offer table's page checks).
    Off: only "$0.99" does, and such a row lost its price at ingest (and with it the row)."""
    return _switch("ATLAS_CENT_PRICES")


def cent_alts(p: float) -> list[str]:
    """The other ways a page writes price `p` (see cent_prices_on); [] for a price that has none (zero, or under half
    a cent). Each refuses a digit, a point, a comma, a colon or a currency sign right before it: "$1.99" is not 99
    cents, "11$" is not 1$, "2:50 cents" is not 50. The sign-after form needs the sign touching the number and no
    digit after it ("1 $5" and "1$5" are $5; "16$." at a sentence's end is $16). Not told apart from a price, as "$0.50
    off" is not either: "50 cents off", "5 cent deposit" (the row must already claim that price). Pure."""
    whole, cents = int(p), round((p - int(p)) * 100)
    if p <= 0 or not (whole or cents):
        return []
    out = []
    if whole == 0:
        # "99 cent wings", "25¢", "50 cents"; (2026-12-10) "99-cent any size soft drink" (Wendy's, dropped)
        out.append(rf"(?<![\d.,:$£€]){cents}(?:\s|-)?(?:¢|cents?\b)")
        out.append(rf"(?<![\d.,:])[$£€]\s?\.{cents:02d}(?!\d)")         # "$.75"
    num = rf"{whole}" + (rf"\.{cents:02d}" if cents else r"(?:\.00)?")
    out.append(rf"(?<![\d.,:$£€]){num}\$(?!\.?\d)")                    # "1$ wings", "16$ (take out only)", "20$."
    return out


def _price_pat(p: float) -> str:
    whole, cents = int(p), round((p - int(p)) * 100)
    base = _PRICE_TOKEN.format(whole=whole, cents=rf"\.{cents:02d}" if cents else r"(?:\.00)?")
    if not cent_prices_on():
        return base
    return "(?:" + "|".join([base] + cent_alts(p)) + ")"


def price_on_page(deal: dict, text: str) -> bool:
    """One of the deal's price tokens ("$7", "$9.99") is written on the page at all."""
    return any(re.search(_price_pat(p), text) for p in _prices(deal))


def _discount_tokens(deal: dict) -> list[str]:
    title = _fold(deal.get("title") or "")
    return [m.group(0) for m in re.finditer(r"\d{1,2}\s?% off|half[- ]?(?:off|price)|\$\s?\d+ off|\bbogo\b|"
                                            r"buy one,? get one|2[- ]for[- ]1|two[- ]for[- ]one|\bfree\b", title)]


def quote_carries_facts(deal: dict, quote: str | None) -> bool:
    """The quote itself states the deal's distinguishing facts: one of its prices (or its discount words when it has
    no prices) together with a day, a time or an item word. "Happy Hour til 8pm" does not, for a deal with prices."""
    q = _fold(quote or "")
    if not q:
        return False
    prices = _prices(deal)
    if prices:
        if not any(re.search(_price_pat(p), q) for p in prices) and not bare_prices_near_items(deal, q):
            return False
    else:
        disc = _discount_tokens(deal)
        if disc and not any(re.sub(r"\s+", "", d) in re.sub(r"\s+", "", q) for d in disc):
            return False
    return bool(_DAYISH.search(q) or any(w in q for w in _words(deal)))


def facts_on_page(deal: dict, quote: str | None, raw: str) -> str | None:
    """How the page supports the deal, strongest first:
      'price_item'  one of the deal's prices (or its discount) within a few lines of one of its item words
      'price_time'  one of its prices on the page, and its time window near a deal word
      'quote'       the quote is on the page AND the quote itself carries a price (when the deal has prices) plus a
                    day, time or item word
      'time'        the deal has no prices, and its window is on the page near a deal word
      'window'      WEAK: only the window or a price-less quote is on the page while the deal claims prices that are
                    not; the page shows the offer exists, not what it costs (never enough for 'confirmed')
      None          nothing of the deal is on the page."""
    text = page_text(raw)
    quoted = quote_on_page(quote, text)
    if not quoted and len(text) < 400 and raw:  # client-rendered shell: the words may sit in embedded JSON
        whole = _fold(_html.unescape(_TAG.sub(" ", raw)).replace("\\u0026", "&").replace("\\n", " ").replace('\\"', '"'))
        if quote_on_page(quote, whole):
            quoted, text = True, whole
    if price_item_on_page(deal, text):
        return "price_item"
    if quoted and bare_prices_near_items(deal, _fold(quote or "")) and bare_prices_near_items(deal, text):
        return "price_item"              # a menu that writes prices without a sign: the quoted line, read on the page
    timed = time_on_page(deal, text)
    has_prices = bool(_prices(deal))
    if has_prices and timed and (price_on_page(deal, text) or bare_prices_near_items(deal, text)):
        return "price_time"              # (review of PR #10: "happy hour 5-7pm ... negroni 10" has no "$" anywhere)
    if quoted and quote_carries_facts(deal, quote):
        return "quote"
    if not has_prices and timed:
        return "time"
    if not has_prices and quoted and not _discount_tokens(deal):
        return "quote"                   # nothing to over-claim: the deal states no price or discount
    if quoted or timed:
        return "window"
    return None


STRONG = ("price_item", "price_time", "quote", "time")


def confirm(deal: dict, evidence: list[dict]) -> list[dict]:
    """Copies of the evidence rows with page_confirmed (0/1), checked_at, host, and two diagnostics: `fetch`
    ('ok' | 'skipped: ...' | 'pdf' | 'image' | error text) and `match` (how the page supported the deal, see
    facts_on_page). page_confirmed is 1 only when the page carries the deal's distinguishing facts: one of its
    prices (when it has any) together with a time, day or item word. A page that shows only the window of a deal
    whose prices came from elsewhere gets match='window' and page_confirmed=0 (2026-11-09: a quote like "Happy Hour
    til 8pm" used to confirm prices it never showed). Never raises. Budget: BUDGET_S for the deal, URLs in
    parallel, at most MAX_URLS fetched (owned pages first). A third-party or press page's `source_date` is the date
    the page we fetched gives for itself (None when unread or undated), never the one the agent or extractor wrote."""
    from .. import livefetch as lf
    from .discover import release_date
    out = [dict(e) for e in evidence or [] if e.get("url")]
    order = {"venue_site": 0, "brand_site": 0, "press": 1}
    fetchable = []
    for e in out:
        e["host"] = host_of(e["url"])
        e["page_confirmed"], e["match"], e["checked_at"] = 0, None, store.now_iso()
        if e.get("kind") not in ("venue_site", "brand_site"):
            e["source_date"] = None
        if _in(e["host"], SOCIAL_HOSTS):
            e["fetch"] = "skipped: social"
        elif excluded_source(e["url"]):
            e["fetch"] = "skipped: excluded source"
        elif lf.blocked(e["url"]):
            e["fetch"] = "skipped: " + str(lf.blocked(e["url"]))
        elif brand_read_policy(e["url"]):
            e["fetch"] = "skipped: per-brand read policy"
        else:
            fetchable.append(e)
    fetchable.sort(key=lambda e: order.get(e.get("kind"), 2))
    for e in fetchable[MAX_URLS:]:
        e["fetch"] = "skipped: over url cap"
    fetchable = fetchable[:MAX_URLS]
    try:
        pages = _fetch_pages(list(dict.fromkeys(e["url"] for e in fetchable)), BUDGET_S)
    except Exception as ex:  # noqa: BLE001
        pages = {}
        for e in fetchable:
            e["fetch"] = f"error: {type(ex).__name__}"
    for e in fetchable:
        p = pages.get(e["url"])
        if p is None:
            e.setdefault("fetch", "error: no result")
            continue
        if p.error or not p.text:
            e["fetch"] = p.error or "empty"
            continue
        e["fetch"] = "ok"
        try:
            if is_wire(e["url"]):
                e["issuer"] = wire_issuer(p.text) or ""     # trust_of: a wire page counts as the chain's only if it issued it
            if e.get("kind") not in ("venue_site", "brand_site"):
                e["source_date"] = release_date(p.text, deal.get("_today"))
            e["match"] = facts_on_page(deal, e.get("quote"), p.text)
            e["_text"] = page_text(p.text)[:300_000]     # in memory only, for the token check (discover.reconcile)
            if e.get("kind") == "venue_site":
                # (f66) its JSON-LD address / telephone, appended after tiers.LD_MARK for the serving tier, as `jobs
                # tiers` and the refresh save a page they read: ingest judges the same text a re-tier does
                from . import tiers as _tiers
                e["_ld"] = _tiers.ld_contact(p.text)
            if deal.get("scope") == "brand" and e.get("kind") not in ("brand_site", "press"):
                # (in memory) what independent_reports needs: the sites a report links to; and whether the page is
                # the chain's own wire release, reposted (release_repost)
                e["_links"] = {reg_domain(host_of(u)) for u in _HREF.findall(p.text[:600_000])}
                e["_repost"] = release_repost(deal, e["_text"])
            try:                                         # the same page with its block breaks kept (weekday headings)
                from . import venues as _venues
                e["_blocks"] = _venues._hours_text(p.text)[:300_000]
            except Exception:  # noqa: BLE001
                pass
            # the venue's own specials page, read, with nothing of the deal on it beyond the words quoted ("We are
            # updating our specials"): counter-evidence (trust_of)
            if e["match"] in (None, "window") and e.get("kind") == "venue_site" and deal.get("scope") != "brand" and \
                    SPECIALS_URL.search(_url_path(e["url"])) and len(e["_text"]) >= OWNER_PAGE_MIN_CHARS and \
                    facts_on_page(deal, None, p.text) is None:
                e["_owner_lacks"] = True
        except Exception:  # noqa: BLE001 - a hostile page must not break the job
            e["match"] = None
        e["page_confirmed"] = int(e["match"] in STRONG)
    return out


def owned_kinds(deal: dict) -> tuple[str, ...]:
    """Evidence kinds that count as the owner's own page: the venue's site for a venue deal; the brand's site or a
    press-wire release for a brand deal."""
    return ("brand_site", "press") if deal.get("scope") == "brand" else ("venue_site",)


def owner_confirmed(deal: dict, evidence: list[dict]) -> bool:
    """True when one evidence row is the owner's own page AND we read the deal's facts on it ourselves. This, and
    nothing else, is what 'confirmed' means; a third-party page we read can make a deal 'corroborated' at most."""
    kinds = owned_kinds(deal)
    return any(e.get("kind") in kinds and e.get("page_confirmed") for e in evidence or [])


# ---------------- trust ----------------
def _parse_date(s) -> date | None:
    m = re.match(r"^(\d{4})-(\d{2})(?:-(\d{2}))?", str(s or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1))
    except ValueError:
        return None


def unusable_source(e: dict, today: date | None = None) -> str | None:
    """Why an evidence row cannot stand as a source under today's rules, or None: a directory scrape or deal-listing
    site (excluded_source), or a page other than the owner's own site (a press release included; a magazine or
    district site even when the map gives it as the website) dated more than MAX_AGE_DAYS ago: the owner's site is
    evidence while it is live. trust_of already ignores both; recheck and `jobs repair` also drop such rows, and
    expire a deal left with no other source."""
    if excluded_source(e.get("url")):
        return "excluded_source"
    sd = _parse_date(e.get("source_date"))
    if sd and (e.get("kind") not in ("venue_site", "brand_site") or _in(host_of(e.get("url")), EDITORIAL_HOSTS)) and \
            ((today or datetime.now(timezone.utc).date()) - sd).days > MAX_AGE_DAYS:
        return "stale_source"
    return None


def is_vague(deal: dict) -> bool:
    """No price, no discount, no free item and no hours: 'happy hour' and nothing else."""
    if _prices(deal) or deal.get("savings_abs") or deal.get("savings_pct") or deal.get("start_time"):
        return False
    t = _fold(" ".join([deal.get("title") or "", deal.get("summary") or ""]))
    return not re.search(r"\d\s?%|half[- ]?(?:off|price)|\bfree\b|\bbogo\b|2[- ]for[- ]1|two[- ]for[- ]one|\$\s?\d", t)


def trust_of(deal: dict, evidence: list[dict], venue: dict | None) -> str | None:
    """Trust tier per docs/ATLAS.md, or None when the deal must not be stored. Sets `host` and `kind` on each
    evidence row (kind decided here from the host, whatever the agent called it).

    confirmed     an owned page (the venue's site; the brand's site or a press-wire release for a brand deal) that
                  we fetched and found the deal's distinguishing facts on: a price of the deal (when it has prices)
                  AND a time, day or item word (confirm sets page_confirmed only then). An owned page that shows
                  only the window (match 'window') leaves the deal at 'corroborated' when another host's page
                  carries the prices and we read them there, else 'reported'; the prices stay in the title, the label
                  says they are not from the venue's page.
    corroborated  (brand deals only) two or more independent hosts, EACH fetched by us with the deal's facts on it
                  (round 4: a deal was "corroborated" by one guide plus the venue's own page saying "we are updating
                  our specials").
    reported      only a deal the agent doubted that we read on the owner's page (below). A chain promo on ONE
                  third-party page is not stored (2026-11-18); third-party reports of a chain promo count only while
                  dated within BRAND_NEWS_DAYS (a named value menu BRAND_VALUE_DAYS) unless its end is still ahead.
    A VENUE deal is 'confirmed' (its own page) or None (2026-11-18): another host's page is at most a lead.
    None          no page we fetched carries the deal's facts (an owner page we could not read, a page that does
                  not show it, an agent's word alone: H2, 2026-11-17); past valid_to; only stale or undated
                  third-party reports; vague ("happy hour" with no price, discount or hours) without an owned page
                  confirming it; or the owner's own specials page was read just now and shows nothing of the deal
                  (owner_page_lacks).
    A deal the agent flagged ended_or_uncertain is dropped, unless we read the owner's page ourselves and the deal
    is on it: then it is kept as 'reported' (never higher)."""
    today = _parse_date(deal.get("_today")) or datetime.now(timezone.utc).date()
    if deal.get("_ended"):
        return None
    doubted = bool(deal.get("ended_or_uncertain"))
    vt = _parse_date(deal.get("valid_to"))
    if vt and vt < today:
        return None
    brand_key = deal.get("brand_key") if deal.get("scope") == "brand" else None
    owned_kinds = ("brand_site", "press") if brand_key else ("venue_site",)
    report_days = MAX_AGE_DAYS
    if brand_key and not (vt and vt >= today):
        # (2026-11-18, chain precision) a news report of a chain promo is evidence for its own date, like a release:
        # 45 days (a named value menu 120) unless the offer states an end still ahead (McDonald's McValue row rested
        # on an April article in November)
        from .discover import report_days as _report_days
        report_days = _report_days(deal)
    owned_confirmed = owned_seen = any_confirmed = current = False
    hosts = set()
    read_hosts = set()          # hosts whose page we read the deal's facts on (corroboration counts only these)
    reads: list[dict] = []      # ... and those evidence rows (independent_reports)
    owner_lacks = False         # the owner's own specials page was read and the deal is not on it
    # (only a deal that ALSO rests on someone else's page is judged this way)
    outside = any(e.get("url") and classify(e["url"], venue, brand_key) not in owned_kinds for e in evidence or [])
    for e in evidence or []:
        if not e.get("url"):
            continue
        e["host"] = host_of(e["url"])
        e["kind"] = classify(e["url"], venue, brand_key)
        if brand_key and e["kind"] == "press" and "issuer" in e and is_wire(e["url"]) and \
                not issuer_is_brand(brand_key, e.get("issuer")):
            e["kind"] = "other"      # a wire release someone else issued: a third-party report, not the chain's word
        if excluded_source(e["url"]):
            continue                 # a directory scrape or a deal-listing site: never a source
        sd = _parse_date(e.get("source_date"))
        owned = e["kind"] in owned_kinds
        days = MAX_AGE_DAYS if owned else report_days
        fresh = bool(sd and timedelta(days=-7) <= today - sd <= timedelta(days=days))
        stale = bool(sd and today - sd > timedelta(days=days))
        if owned and e["kind"] == "press" and not fresh:
            owned = False            # a press release is evidence for its date, not for today
        if owned and outside and e["kind"] != "press" and e.get("fetch") == "ok" and not e.get("page_confirmed") and \
                e.get("_owner_lacks"):
            owner_lacks = True       # read just now; nothing of the deal on it: counter-evidence, not a source
            continue
        if owned:
            owned_seen = True
            owned_confirmed |= bool(e.get("page_confirmed"))
            current |= bool(e.get("page_confirmed"))   # the owner's page shows it now
        elif stale:
            continue                 # an old third-party page supports nothing
        elif fresh:
            current = True
        any_confirmed |= bool(e.get("page_confirmed"))
        hosts.add(reg_domain(e["host"]))
        if (e.get("page_confirmed") and e.get("fetch", "ok") == "ok") or (e.get("fetch") == "ok" and e.get("match") == "window"):
            read_hosts.add(reg_domain(e["host"]))   # (a page that shows the offer's window but not its prices counts as read)
            reads.append(e)
    if not hosts:
        return None
    if owner_lacks and not owned_confirmed:
        return None                  # the venue's own specials page does not list it: not active (round 4: Jose's)
    if doubted:                      # the agent doubted it; only our own read of the owner's page keeps it, labelled
        return "reported" if owned_confirmed and not is_vague(deal) else None
    if owned_confirmed:
        return "confirmed"
    if deal.get("scope") != "brand":
        return None                  # (2026-11-18) a venue deal is confirmed on the venue's own page or not stored:
        #                              a guide, round-up or directory page is at most a lead (sandiegoexplorer.com's
        #                              happy-hour round-up was the only source of 3 La Jolla rows)
    if not any_confirmed or is_vague(deal):
        return None                  # nothing we fetched ourselves shows it
    if brand_key and not (current and (owned_seen or deal.get("valid_from") or deal.get("valid_to") or
                                       any(_parse_date(e.get("source_date")) for e in evidence or []))):
        return None                  # a brand deal needs a date signal
    if not current:
        return None
    groups = independent_reports(reads) if brand_key and not owned_seen else [{h} for h in read_hosts]
    if len(groups) >= 2:
        return "corroborated"        # two independent pages, both fetched and both showing the deal
    if brand_key and any(e.get("_repost") and e.get("page_confirmed") for e in reads):
        # the chain's own press release, reposted (labelled so: origin release_repost); also when a news report that
        # quotes it was grouped with it (KFC's Go Buckets: finviz's repost and NRN's story are one report, the chain's)
        return "corroborated"
    # (2026-11-18, chain precision; review of PR #25) a chain promo only third parties report needs two independent
    # reports: one blog's word led answers in most US cities (McDonald's $8 Quarter Pounder from Dexerto alone)
    # (2026-12-10, owner direction: lift rules that cost recall) ... unless the chain's own site shows us none of its
    # offers (refused or script-only: Little Caesars, KFC, Popeyes): then ONE dated report from a reputable outlet
    # (NEWS_HOSTS) stands, until the offer's stated end or SINGLE_REPORT_DAYS after the report; served "reported",
    # labelled with the report (chain_offers.as_deal)
    if brand_key and not owned_seen and any(single_report_current(e, today, vt) for e in reads):
        from .discover import brand_site_silent
        if brand_site_silent(brand_key):
            return "reported"
    return None


# ---------------- independent reports (2026-11-18) ----------------
# "Two independent reports" meant two different sites: two reposts of one press release, or one blog copying another,
# counted as two. Now pages that share a verbatim passage, or where one links to the other, are one report; a page that
# carries a press wire's dateline is the chain's own release reposted (first-party origin, labelled so).
_HREF = re.compile(r"""href=["'](https?://[^"'#\s>]+)""", re.I)
_DATELINE = re.compile(r"/\s*pr ?newswire(?:-[\w-]+)?\s*/|\(\s*business ?wire\s*\)|/\s*globe ?newswire\s*/|"
                       r"/\s*accesswire\s*/|\(\s*newsfile corp\.?\s*\)", re.I)
RELEASE_CHARS = 4000       # the release text after its dateline that must state the deal
SHINGLE_WORDS = 8          # a shared passage is counted in runs of this many words ...
SHARED_MIN = 40            # ... and this many shared runs (about 47 words verbatim) make two pages one report
# (review of #29: at 15 runs, ~22 words, two outlets quoting the same spokesperson line or terms were one report)


def release_repost(deal: dict, text: str) -> bool:
    """The page carries the chain's OWN wire release stating the deal: a press wire's dateline whose lede opens with
    the chain (or a parent in the registry's `issuers`: "... /PRNewswire/ -- KFC is bringing ..."), with the deal's
    facts in the RELEASE_CHARS after it. Not enough (review of #29): a dateline anywhere on the page (a sidebar of
    other wire stories, a blog quoting one), or a release another company issued ("-- DoorDash today announced ...
    McDonald's"), or a release that does not state this deal."""
    for m in _DATELINE.finditer((text or "")[:200_000]):
        lede = " ".join(re.sub(r"^[\s\-–—:]+", "", text[m.end():m.end() + 200]).split()[:4])
        if issuer_is_brand(deal.get("brand_key"), lede) and \
                facts_on_page(deal, None, text[m.end():m.end() + RELEASE_CHARS]) in STRONG:
            return True
    return False


def _shingles(text: str) -> set[int]:
    w = re.findall(r"[a-z0-9$%]+", _fold(text or ""))
    return {hash(" ".join(w[i:i + SHINGLE_WORDS])) for i in range(max(0, len(w) - SHINGLE_WORDS + 1))}


def independent_reports(reads: list[dict]) -> list[set[str]]:
    """Third-party pages that report a chain's offer, grouped into independent reports: two pages are one report when
    one links to the other's site or they share a verbatim passage (SHARED_MIN runs of SHINGLE_WORDS words: the same
    wire text, or one copying the other). A page whose text we do not hold (a stored row judged again without
    fetching) is its own report, as before."""
    hosts = list(dict.fromkeys(reg_domain(e.get("host") or host_of(e.get("url"))) for e in reads))
    parent = {h: h for h in hosts}

    def root(h):
        while parent[h] != h:
            h = parent[h]
        return h
    sh = {}
    for e in reads:
        h = reg_domain(e.get("host") or host_of(e.get("url")))
        if e.get("_text"):
            sh.setdefault(h, set()).update(_shingles(e["_text"]))
    for i, a in enumerate(reads):
        for b in reads[i + 1:]:
            ha, hb = (reg_domain(x.get("host") or host_of(x.get("url"))) for x in (a, b))
            if ha == hb:
                continue
            linked = hb in (a.get("_links") or ()) or ha in (b.get("_links") or ())
            if linked or len(sh.get(ha, set()) & sh.get(hb, set())) >= SHARED_MIN:
                parent[root(ha)] = root(hb)
    out: dict[str, set[str]] = {}
    for h in hosts:
        out.setdefault(root(h), set()).add(h)
    return list(out.values())


# ---------------- owner page vs a third-party report ----------------
_PRICE_ANY = r"[$£€]\s?(\d{1,3}(?:\.\d\d)?)"


def owner_price_conflicts(items: list[dict], owner_text: str) -> list[tuple[str, float, list[float]]]:
    """Items of a third-party-reported deal whose price the venue's own page contradicts: the page prices the same
    named thing (its distinctive word, "sapporo") and never at the reported price. [(item name, reported price,
    prices on the owner's page)]. An item the owner's page does not price is not a conflict."""
    out = []
    text = owner_text or ""
    for it in items or []:
        p = it.get("price") if isinstance(it, dict) else None
        if p is None:
            continue
        words = [w for w in re.findall(r"[a-z]{5,}", _fold(str(it.get("name") or ""))) if w not in _WORD_STOP and w not in _GENERIC
                 and w not in ("draft", "drafts", "pints", "beers", "wines", "cocktail", "cocktails", "house", "glass",
                               "bottle", "bottles", "drinks", "select", "domestic", "premium", "appetizers", "tacos")]
        if not words:
            continue
        w = max(words, key=len)
        seen = [float(x) for x in re.findall(rf"{_PRICE_ANY}[^$£€]{{0,30}}\b{re.escape(w)}", text)]
        seen += [float(x) for x in re.findall(rf"\b{re.escape(w)}[^$£€]{{0,30}}?{_PRICE_ANY}", text)]
        if seen and all(abs(x - float(p)) > 0.005 for x in seen):
            out.append((str(it.get("name")), float(p), sorted(set(seen))))
    return out


def _owner_urls(con, deal: dict, venue: dict | None) -> list[str]:
    """Owner pages we have confirmed other deals of this venue on (at most 2)."""
    if not venue or not deal.get("venue_id"):
        return []
    return [r[0] for r in con.execute(
        "SELECT DISTINCT e.url FROM evidence e JOIN deals d ON d.deal_id=e.deal_id WHERE d.venue_id=? AND d.status='active' "
        "AND d.deal_id != ? AND e.kind='venue_site' AND e.page_confirmed=1 LIMIT 2", (deal["venue_id"], deal["deal_id"]))]


def reconcile_with_owner(con, d: dict, venue: dict | None) -> list[str]:
    """For a deal that rests on third-party pages only: drop item prices the venue's own page contradicts (The Bowl:
    a listings page said $2.50 Sapporo pints, the venue's site says $3.50; recheck used to look only at the page the
    deal cites, which still said $2.50). Returns notes; writes the corrected title / items / price."""
    urls = _owner_urls(con, d, venue)
    if not urls:
        return []
    try:
        items = [i for i in json.loads(d.get("items") or "[]") if isinstance(i, dict)]
    except ValueError:
        return []
    pages = _fetch_pages(urls, BUDGET_S)
    text = " ".join(page_text(p.text) for p in pages.values() if p is not None and not p.error and p.text)
    bad = owner_price_conflicts(items, text)
    if not bad:
        return []
    from . import discover
    title, notes = d["title"], []
    for name, p, seen in bad:
        tok = rf"\$\s?{int(p)}" + (rf"\.{round((p - int(p)) * 100):02d}" if p != int(p) else r"(?:\.00)?") + r"(?![\d.]\d|\d)"
        title = discover.clean_title(discover._strip_token(title, tok) or title)
        for it in items:
            if it.get("name") == name:
                it["price"], it["regular_price"] = None, None
        notes.append(f"{name}: ${p:g} reported, the venue's page says {', '.join(f'${x:g}' for x in seen)}")
    price = next((i["price"] for i in items if i.get("price") is not None), None)
    con.execute("UPDATE deals SET title=?, items=?, price=? WHERE deal_id=?", (title, json.dumps(items), price, d["deal_id"]))
    return notes


SPECIALS_URL = re.compile(r"happy|specials?\b|\bdeals?\b|\boffers?\b|promo(?:tion)?s?\b", re.I)   # ("promoters" is not a promo page)


def _url_path(url: str) -> str:
    rest = (url or "").split("//", 1)[-1]
    return rest.split("/", 1)[1] if "/" in rest else ""
OWNER_PAGE_MIN_CHARS = 300       # less visible text than this is a script shell: it proves nothing either way


def owner_page_lacks(con, d: dict, venue: dict | None, checked: list[dict] | None = None) -> str | None:
    """For a venue deal no owner page confirms: the URL of the venue's own readable specials / happy-hour page that
    shows nothing of it, or None (no such page, the page could not be read, or the deal is on it). The venue's
    pages looked at, in order: owner pages among the deal's own evidence (just fetched by confirm); pages we
    confirmed other deals of this venue on; the venue's website and the deal pages it links (discover.deal_links).
    A page counts as a readable specials page when it states a deal in text (discover.deal_signal) or is named for
    one (SPECIALS_URL) and has real text. Honest UA, robots.txt, at most 4 pages."""
    if d.get("scope") != "venue" or not venue:
        return None
    from . import discover
    seen: dict[str, str] = {}
    if (checked or []) and not any(e.get("kind") != "venue_site" for e in checked):
        return None     # the venue's own page is this deal's only source: confirm() and recheck judge it there
    for e in checked or []:
        if e.get("kind") == "venue_site" and e.get("fetch") == "ok" and e.get("_text"):
            seen[e["url"]] = e["_text"]
    lacking = None

    def judge(url: str, text: str, raw: str | None, known: bool) -> bool | None:
        """True: the deal is on this page. False: a readable specials page without it. None: says nothing."""
        if facts_on_page(d, None, raw if raw is not None else text):
            return True
        if len(text) < OWNER_PAGE_MIN_CHARS:
            return None
        if known or discover.deal_signal(text) or SPECIALS_URL.search(_url_path(url)):
            return False
        return None

    for url, text in seen.items():
        got = judge(url, text, None, False)
        if got:
            return None
        if got is False:
            lacking = lacking or url
    if lacking:
        return lacking
    urls = [u for u in _owner_urls(con, d, venue) if u not in seen]
    known = set(urls)
    site = (venue.get("website") or "").strip()
    if not urls and site and re.match(r"^https?://", site) and classify(site) == "other":
        home = _fetch_pages([site], BUDGET_S).get(site)
        if home is not None and not home.error and home.text:
            text = page_text(home.text)
            got = judge(site, text, home.text, False)
            if got:
                return None
            if got is False:
                lacking = site
            links, _ = discover.deal_links(home.text, getattr(home, "final_url", None) or site,
                                           discover._venue_tokens(venue))
            urls = [u for u in links if SPECIALS_URL.search(u)][:3]
    if urls:
        pages = _fetch_pages(urls[:3], BUDGET_S)
        for u in urls[:3]:
            p = pages.get(u)
            if p is None or p.error or not p.text:
                continue
            got = judge(u, page_text(p.text), p.text, u in known)
            if got:
                return None
            if got is False:
                lacking = lacking or u
    return lacking


def apply_source_rules(con, d: dict, ev: list[dict], venue: dict | None, today: date) -> tuple[list[dict], str | None]:
    """Today's source rules on one stored deal (no network): evidence rows unusable_source rejects are deleted, and
    the tier is re-decided from what is left as stored (trust_of). Returns (evidence kept, why) where `why` is set
    when the deal was expired: no usable source left (meta 'rej:<deal_id>' = 'excluded_source' / 'stale_source').
    Caller commits."""
    bad = {e["url"]: why for e in ev if (why := unusable_source(e, today))}
    if not bad:
        return ev, None
    for u in bad:
        con.execute("DELETE FROM evidence WHERE deal_id=? AND url=?", (d["deal_id"], u))
    kept = [e for e in ev if e["url"] not in bad]
    if venue is not None and "_owned_hosts" not in venue:     # hosts accepted as the venue's own stay its own
        venue = {**venue, "_owned_hosts": [host_of(e["url"]) for e in ev if e.get("kind") == "venue_site"]}
    trust = trust_of({**d, "_today": today.isoformat()}, [dict(e) for e in kept], venue) if kept else None
    if trust is None:
        why = sorted(set(bad.values()))[0]
        con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id=?", (store.now_iso(), d["deal_id"]))
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{d['deal_id']}", why))
        return kept, why
    if trust != d.get("trust"):
        con.execute("UPDATE deals SET trust=? WHERE deal_id=?", (trust, d["deal_id"]))
        d["trust"] = trust
    return kept, None


# ---------------- recheck ----------------
def recheck(deal_id: str) -> dict:
    """Re-confirm one stored deal from its evidence URLs (no LLM). A page that still shows the deal refreshes
    last_checked / last_confirmed. A page that loads but no longer shows it expires the deal unless another page
    still confirms it (trust_of); a page that cannot be fetched keeps what it showed last, for at most
    RECHECK_GRACE_DAYS when the pages that did load no longer show it. Never raises."""
    out = {"deal_id": deal_id, "confirmed": False, "trust": None, "status": None, "reason": None}
    try:
        con = store.connect()
        r = con.execute("SELECT * FROM deals WHERE deal_id=?", (deal_id,)).fetchone()
        if not r:
            out["reason"] = "no such deal"
            return out
        d = dict(r)
        out.update(trust=d["trust"], status=d["status"])
        ev = store.deal_evidence(con, [deal_id]).get(deal_id, [])
        venue = None
        if d.get("venue_id"):
            v = con.execute("SELECT * FROM venues WHERE venue_id=?", (d["venue_id"],)).fetchone()
            venue = dict(v) if v else None
        if venue is not None:   # hosts accepted as the venue's own when the deal was stored stay its own
            venue["_owned_hosts"] = [host_of(e["url"]) for e in ev if e.get("kind") == "venue_site"]
        today = datetime.now(timezone.utc).date()
        vt = _parse_date(d.get("valid_to"))
        if vt and vt < today:
            con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id=?", (store.now_iso(), deal_id))
            con.commit()
            out.update(status="expired", reason="past valid_to")
            return out
        brand_key = d.get("brand_key") if d["scope"] == "brand" else None
        for e in ev:
            e["kind"] = classify(e["url"], venue, brand_key)
        ev, gone = apply_source_rules(con, d, ev, venue, today)     # today's source rules before anything is fetched
        if gone:
            con.commit()
            out.update(status="expired", reason=f"no usable source left ({gone})")
            return out
        had_owner = owner_confirmed(d, ev)  # as stored, with kinds decided by today's rules
        checked = confirm(d, ev)            # network; no transaction is open
        now = store.now_iso()
        for e in checked:
            if e.get("fetch") == "ok":
                con.execute("UPDATE evidence SET page_confirmed=?, checked_at=?, kind=?, host=?, source_date=? WHERE deal_id=? "
                            "AND url=?", (e["page_confirmed"], now, e["kind"], e["host"], e.get("source_date"), deal_id, e["url"]))
            else:       # not read this time: the kind is still decided by the host, whatever was stored
                con.execute("UPDATE evidence SET kind=?, host=? WHERE deal_id=? AND url=?",
                            (e["kind"], e["host"], deal_id, e["url"]))
        fetched = [e for e in checked if e.get("fetch") == "ok"]
        if d["scope"] == "brand":
            g = gate_from_page(con, deal_id, {e["url"]: e["_text"] for e in fetched
                                              if e.get("kind") in ("brand_site", "press") and e.get("_text")})
            if g:
                out["gate_added"] = g
                con.commit()
        # the owner's page still supports the deal but no longer carries the words we quoted: it has been edited
        # since (Bier Garden: "$10 BG bites" on file, "$12 bg bites" on the page). The caller re-reads the site.
        kinds_ = owned_kinds(d)
        def _moved(e):
            if not quote_on_page(e["quote"], e["_text"]):
                return True
            # one changed price hides inside a mostly matching quote: every price the quote states must still be there
            return any(not re.search(rf"[$£€]\s?{re.escape(x)}(?![\d.]\d|\d)", e["_text"])
                       for x in re.findall(r"[$£€]\s?(\d+(?:\.\d\d)?)", _fold(e["quote"])))
        if any(e.get("kind") in kinds_ and e.get("_text") and e.get("quote") and _moved(e) for e in fetched):
            out["stale_quote"] = True
            out["venue_id"] = d.get("venue_id")
        for e in checked:                   # an unread page keeps what we knew about it
            if e.get("fetch") != "ok":
                old = next((x for x in ev if x["url"] == e["url"]), {})
                e["page_confirmed"], e["source_date"] = int(bool(old.get("page_confirmed"))), old.get("source_date")
        trust = trust_of({**d, "_today": today.isoformat()}, checked, venue)
        if d["trust"] == "confirmed" and trust in ("corroborated", "reported") and not had_owner and \
                not owner_confirmed(d, checked):
            # 'confirmed' with no owner page we read behind it (a re-find replaced the evidence with third-party
            # pages while the tier stayed): the tier must say what the evidence says, fetched or not
            con.execute("UPDATE deals SET trust=?, last_checked=? WHERE deal_id=?", (trust, now, deal_id))
            con.commit()
            out.update(trust=trust, reason="no owner page confirmed: third-party evidence only")
            return out
        if d["scope"] == "venue" and not owner_confirmed(d, checked):
            try:
                fixed = reconcile_with_owner(con, d, venue)
                if fixed:
                    out["owner_conflict"] = fixed
            except Exception:  # noqa: BLE001
                pass
            try:
                lacks = owner_page_lacks(con, d, venue, checked)
            except Exception:  # noqa: BLE001
                lacks = None
            if lacks:
                # the venue has a readable specials page of its own and this deal is not on it: not active
                con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id=?", (now, deal_id))
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{deal_id}", f"not_on_owner_page:{lacks[:200]}"))
                con.commit()
                out.update(status="expired", reason=f"not on the venue's own specials page: {lacks}")
                return out
            if not had_owner:
                # (2026-11-18) another host's page alone: a lead, never a venue deal's source (trust_of), loaded or not
                con.execute("UPDATE deals SET status='expired', last_checked=? WHERE deal_id=?", (now, deal_id))
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"rej:{deal_id}", "no_owner_page"))
                con.commit()
                out.update(status="expired", reason="no owner page: third-party evidence only")
                return out
        if not fetched:
            out["reason"] = "pages not fetchable: " + "; ".join(sorted({str(e.get("fetch")) for e in checked}))[:120]
            con.commit()
            return out
        shown = any(e.get("page_confirmed") for e in fetched)
        partial = any(e.get("match") == "window" for e in fetched)
        if trust and trust != "confirmed" and partial and not shown:
            # the page still shows the offer but not the prices we hold: keep it, at the tier that is true
            con.execute("UPDATE deals SET last_checked=?, trust=?, status='active' WHERE deal_id=?", (now, trust, deal_id))
            out.update(trust=trust, status="active", reason="window on page, prices not: not confirmed")
        elif trust == "confirmed" or (trust and shown):
            con.execute("UPDATE deals SET last_checked=?, last_confirmed=CASE WHEN ?='confirmed' THEN ? ELSE last_confirmed END, "
                        "trust=?, status='active' WHERE deal_id=?", (now, trust, now, trust, deal_id))
            out.update(confirmed=trust == "confirmed", trust=trust, status="active", reason="facts on page")
        else:
            last = _parse_date(d.get("last_confirmed") or d.get("first_seen")) or today
            gone = (today - last).days >= RECHECK_GRACE_DAYS or trust is None
            status = "expired" if gone else "active"
            con.execute("UPDATE deals SET last_checked=?, trust=?, status=? WHERE deal_id=?",
                        (now, trust or "reported", status, deal_id))
            out.update(trust=trust or "reported", status=status, reason="page no longer shows the deal")
            if any(e.get("kind") in kinds_ for e in fetched):
                out["venue_id"] = d.get("venue_id")     # its own page loaded: a re-read stores what it does state
        con.commit()
    except Exception as ex:  # noqa: BLE001
        out["reason"] = f"error: {type(ex).__name__}: {ex}"[:200]
    return out


# ---------------------------------------------------------------- an end date the offer's own words give
# "through Oct 31, 2026", "ends 11/2", "valid until Sept 30", "expired Nov 2", "Oct 1 - Oct 31", "Oct 1-31". Never a
# start ("since Nov 2", "launched July 14", "starting", "from Nov 2", "as of"), an "updated / posted" date, or a
# weekday ("through Sunday": no month, no match). One rule, read at ingest (discover.reconcile) and by the start of
# `jobs refresh` (discover.expire_past_end). Not at serve time: it hid 0 rows there and cost 6-8 ms per dense graph read (PR #19 review).
_END_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?![a-z])\.?"
_NOT_TIME = r"(?!\d|:\d|\s?(?:am|pm|%))"
_END_WORD = (r"\b(?:through|thru|until|till|til|ends?|ended|ending|expires?|expired|expiring|exp\.?|"
             r"last day(?: is| was)?|good through|valid through|runs? through|ran through|available through|"
             r"no longer (?:available )?after)\s*:?\s*(?:on\s+)?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+)?")
_END_MD = re.compile(_END_WORD + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?" + _NOT_TIME + r"(?:,?\s+(20\d\d))?", re.I)
_END_NUM = re.compile(_END_WORD + r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?(?![\d/])", re.I)
_RANGE_MD = re.compile(r"\b" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d\d)?\s?(?:-|–|—|to)\s?(?:" + _MON +
                       r"\s+)?(\d{1,2})(?:st|nd|rd|th)?" + _NOT_TIME + r"(?:,?\s+(20\d\d))?", re.I)
_ANY_DATE = re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?" + _NOT_TIME + r"(?:,?\s+(20\d\d))?|"
                       r"(?<![\d/$.])(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?(?![\d/])", re.I)
_END_SOFT = re.compile(r"\b(?:extended|again|returns?|returning|back|resumes?|next|every year|annual(?:ly)?|each year|"
                       r"yearly|seasonal|permanent(?:ly)?|ongoing|indefinitely|no end date)\b", re.I)
# a branch's weekly special: a lone date beside a weekday or "week" is the page's dated week ("week ending Nov 15:
# $5 burgers Tuesdays"), not the end of the special (issue #4)
_WEEKLY = re.compile(r"\bweek|\bdaily\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b", re.I)


def _end_date(mon: int, day: int, year, ref: date):
    """The date mon/day names. No year: the year that puts it at most ~5 months before `ref` (the day the row was
    first found), so "through Oct 31" read on Nov 10 is the Oct 31 just gone and "through Jan 5" read on Nov 10 is
    the coming one."""
    try:
        if year:
            y = int(year)
            return date(y + 2000 if y < 100 else y, mon, day)
        x = date(ref.year, mon, day)
        return x if (ref - x).days <= 150 else date(ref.year + 1, mon, day)
    except ValueError:
        return None


def past_end_in_text(text: str | None, today: str, found: str | None = None, lone: bool = False) -> str | None:
    """The end date (ISO) the offer's own words state, when it is before `today` and nothing in the words points
    later (no date on or after today, no "extended / returns / every year"). None otherwise: no end stated, only a
    start date, a recurring weekday, an end still to come.
    found: when the words were read (gives the year to a date written without one; default today).
    lone: a venue's row: only a lone stated end counts ("specials end Nov 15"). A range, or an end beside another
    date ("Monday Nov 9 through Friday Nov 13"), is the dated calendar week the page was read in, which venue pages
    print over their standing specials (issue #4, PR #6): it ends nothing."""
    t = (text or "").replace("’", "'").replace(" ", " ")
    if not t or not re.search(r"\d", t):
        return None
    try:
        t0 = date.fromisoformat((today or "")[:10])
    except ValueError:
        return None
    try:
        ref = min(date.fromisoformat((found or "")[:10]), t0)
    except ValueError:
        ref = t0
    mentioned = []
    for m in _ANY_DATE.finditer(t):
        if m.group(1):
            x = _end_date(_END_MONTHS[m.group(1)[:3].lower()], int(m.group(2)), m.group(3), ref)
        elif 1 <= int(m.group(4)) <= 12:
            x = _end_date(int(m.group(4)), int(m.group(5)), m.group(6), ref)
        else:
            x = None
        if x:
            mentioned.append(x)
    if any(x >= t0 for x in mentioned) or _END_SOFT.search(t):
        return None                                     # a date still to come ("ends Oct 31; new menu Dec 1")
    ends = [_end_date(_END_MONTHS[m.group(1)[:3].lower()], int(m.group(2)), m.group(3), ref) for m in _END_MD.finditer(t)]
    ends += [_end_date(int(m.group(1)), int(m.group(2)), m.group(3), ref) for m in _END_NUM.finditer(t)
             if 1 <= int(m.group(1)) <= 12]
    if lone:
        if len(set(mentioned)) != 1 or _WEEKLY.search(t):
            return None
    else:
        for m in _RANGE_MD.finditer(t):
            ends.append(_end_date(_END_MONTHS[(m.group(2) or m.group(1))[:3].lower()], int(m.group(3)), m.group(4), ref))
    ends = [e for e in ends if e]
    if not ends:
        return None
    last = max(ends)
    return last.isoformat() if last < t0 and (t0 - last).days <= 400 else None


def stated_past_end(deal: dict, today: str, chain: bool | None = None) -> str | None:
    """past_end_in_text over the title and summary of a brand's row or a chain branch's row that holds no valid_to of
    its own. Independent venues' rows are left to their own date rules (their pages are where the calendar-week trap
    lives). chain: whether a venue row is a chain's branch (default: its venue's brand_key says; ingest's `_venue`)."""
    if deal.get("valid_to"):
        return None
    brand = deal.get("scope") == "brand"
    if chain is None:
        chain = bool((deal.get("_venue") or {}).get("brand_key"))
    if not (brand or chain):
        return None
    # the year of "through Jan 5" comes from when the words were last read, not first_seen: a re-found deal keeps its
    # deal_id and first_seen while its title is rewritten ("through Jan 5" first seen Dec 2025, re-read Nov 2026)
    read = deal.get("last_confirmed") or deal.get("last_checked") or deal.get("first_seen")
    return past_end_in_text(f"{deal.get('title') or ''}. {deal.get('summary') or ''}", today, read, lone=not brand)
