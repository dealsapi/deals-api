"""The crawl rules the fetcher enforces beyond robots.txt matching (docs/CRAWL-RULES.md; owner 2026-12-11,
"Recommended rule set"). Imported by livefetch (blocked(), robots_override()) and thirdparty (_gate); imports nothing
of ours at load time, so livefetch can import it.

1. Meta. No automated fetch of a Meta property, anywhere in the pipeline, without Meta's written permission
   (META_HOSTS; livefetch.blocked() refuses it on the first URL, every redirect hop and robots.txt; thirdparty._gate
   too).
2. Opt-outs, permanent and automatic. A host on the opt-out list is never fetched again, from any path. The list is
   two places read before every fetch: data/seed/opt_out_hosts.txt (committed; one host per line, `#` comments) and
   the `opt_out` table of the crawl log (machine-written: a robots.txt group naming our token that disallows `/`
   records its host there; a mail or form handler would too). No person clears anything: an entry is never removed
   by the code.
3. The robots.txt exception for a venue's own domain. When a page is disallowed by a `User-agent: *` group and no
   group of that robots.txt names our token, the page may still be read if it is on a venue's own domain (not on
   OVERRIDE_DENY: social, review, delivery, reservation, link-in-bio, site-builder tenants, chains, aggregators) and
   it is the site's home page or a menu / specials / happy-hour / events page (OVERRIDE_PATH), at most once a day per
   page (override_due), each read logged (log_override: host, path, rule, time) in the crawl log's
   `robots_override` table. A group naming our token, or a Crawl-delay, is obeyed as before.
   (2026-12-14) OFF by default: ATLAS_ROBOTS_OVERRIDE=1 turns it back on (override_on()). The orchestrator turned it
   off everywhere for the Cloudflare verified-bot application: we obey robots.txt as written, `*` groups included.

The crawl log is a small SQLite file outside every store (ATLAS_CRAWL_LOG; default beside the shared rest file;
"off" turns the log off, and with it every override, since an override that cannot be logged is not made).
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from urllib.parse import urlparse

# ---- 1. Meta ----------------------------------------------------------------------------------------------------
# (memo rule 5) Instagram, Facebook, Threads, Messenger, WhatsApp and their CDNs and short links.
META_HOSTS = ("instagram.com", "cdninstagram.com", "instagr.am", "ig.me", "facebook.com", "facebook.net", "fb.com",
              "fb.me", "fb.watch", "fbcdn.net", "fbsbx.com", "messenger.com", "m.me", "threads.net", "threads.com",
              "whatsapp.com", "whatsapp.net", "wa.me", "meta.com")
META_WHY = "Meta property (never fetched without Meta's written permission)"


def _host(url_or_host: str | None) -> str:
    s = (url_or_host or "").strip()
    if "://" in s:
        try:
            s = urlparse(s).hostname or ""
        except ValueError:
            return ""
    return s.lower().rstrip(".")


def _under(h: str, domains) -> bool:
    return any(h == d or h.endswith("." + d) for d in domains)


def meta_host(url_or_host: str | None) -> bool:
    return _under(_host(url_or_host), META_HOSTS)


# ---- 2. Opt-outs ------------------------------------------------------------------------------------------------
OPT_OUT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "seed",
                            "opt_out_hosts.txt")
OPT_OUT_WHY = "opted out (permanent)"
OPT_OUT_UNREAD_WHY = "opt-out list could not be read (nothing is fetched until it is)"
OPT_RETRY_S = 5.0
# robots.txt product tokens that are ours: a group naming any of them is a group for us (obeyed, never overridden)
OUR_TOKENS = ("dealfinder-live", "dealfinder-atlas", "dealfinder")
_OPT: dict = {"sig": None, "hosts": frozenset(), "good": None, "failed": 0.0}   # good: the (file, db) last read whole
_OPT_LOCK = threading.Lock()


def _opt_file() -> str:
    return os.environ.get("ATLAS_OPT_OUT_FILE") or OPT_OUT_FILE


def _norm_host(h: str) -> str:
    h = _host(h)
    return h[4:] if h.startswith("www.") else h


def opt_out_hosts() -> frozenset:
    """Every opted-out host (file and table), re-read only when either changed. Never raises. (2026-12-21) A failed read
    (a locked or damaged log) is never kept: the last good list stands and the read is tried again OPT_RETRY_S later;
    with no good list yet, opt_out_unread() is true and nothing is fetched."""
    f = _opt_file()
    db = log_path()
    sig = []
    for p in (f, db):
        try:
            st = os.stat(p) if p else None
            sig.append((p, st.st_mtime_ns, st.st_size) if st else None)
        except OSError:
            sig.append(None)
    sig = tuple(sig)
    with _OPT_LOCK:
        if _OPT["sig"] == sig or (_OPT["failed"] and time.monotonic() - _OPT["failed"] < OPT_RETRY_S):
            return _OPT["hosts"]
    hosts: set[str] = set()
    ok = True
    try:
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.split("#", 1)[0].strip()
                if ln:
                    hosts.add(_norm_host(ln))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        ok = False
    if db and os.path.exists(db):
        try:
            with _db() as con:
                hosts.update(_norm_host(r[0]) for r in con.execute("SELECT host FROM opt_out"))
        except (sqlite3.Error, OSError):
            ok = False
    hosts.discard("")
    out = frozenset(hosts)
    with _OPT_LOCK:
        if ok:
            _OPT.update(sig=sig, hosts=out, good=(f, db), failed=0.0)
        else:
            if _OPT["good"] == (f, db):
                out |= _OPT["hosts"]
            else:
                _OPT["good"] = None
            _OPT.update(sig=None, hosts=out, failed=time.monotonic())
    return out


def opt_out_unread() -> bool:
    """The list could not be read and this process has no good copy: no host can be cleared for a fetch."""
    opt_out_hosts()
    return _OPT["good"] is None


def opted_out(url_or_host: str | None) -> bool:
    """The host (or a parent domain of it) is on the opt-out list."""
    h = _norm_host(url_or_host or "")
    if not h:
        return False
    hosts = opt_out_hosts()
    if not hosts:
        return False
    parts = h.split(".")
    return any(".".join(parts[i:]) in hosts for i in range(len(parts) - 1))


def record_opt_out(host: str, source: str, note: str = "") -> bool:
    """Add a host to the permanent opt-out table (idempotent; the first record is kept). False when the log is off."""
    h = _norm_host(host)
    if not h or not log_path():
        return False
    try:
        with _db() as con:
            con.execute("INSERT OR IGNORE INTO opt_out(host, source, note, at) VALUES (?,?,?,?)",
                        (h, source[:80], note[:300], _now()))
        with _OPT_LOCK:
            _OPT.update(sig=None, failed=0.0)
        return True
    except sqlite3.Error:
        return False


# ---- 3. The robots.txt exception ----------------------------------------------------------------------------------
# Third-party platforms: never overridden (memo rule 4). Social, review / directory, delivery, reservation and
# ordering, link-in-bio, site-builder and hosting tenants (a subdomain there is not the venue's own domain), deal
# aggregators and listings, and every chain's own domains (data/seed/brand_pages.json, added at first use).
OVERRIDE_DENY = (
    # social
    "instagram.com", "facebook.com", "fb.com", "threads.net", "threads.com", "tiktok.com", "x.com", "twitter.com",
    "youtube.com", "linkedin.com", "pinterest.com", "reddit.com", "nextdoor.com", "snapchat.com", "tumblr.com",
    # review / directory / maps
    "yelp.com", "tripadvisor.com", "google.com", "goo.gl", "foursquare.com", "zomato.com", "mapquest.com",
    "yellowpages.com", "restaurantguru.com", "restaurantji.com", "allmenus.com", "menupages.com", "menupix.com",
    "sirved.com", "zmenu.com", "singleplatform.com", "untappd.com", "beermenus.com", "wanderlog.com", "gayot.com",
    "theinfatuation.com", "eater.com", "timeout.com", "bbb.org", "apple.com",
    # delivery / ordering
    "doordash.com", "ubereats.com", "uber.com", "grubhub.com", "seamless.com", "postmates.com", "caviar.com",
    "trycaviar.com", "instacart.com", "slicelife.com", "menufy.com", "chownow.com", "toasttab.com", "clover.com",
    "square.site", "squareup.com", "order.online", "beyondmenu.com", "menulog.com", "ezcater.com", "olo.com",
    "popmenu.com", "bentobox.com", "spoton.com", "owner.com", "chinesemenuonline.com", "orderyoyo.com",
    # reservation / tickets
    "opentable.com", "resy.com", "exploretock.com", "tock.com", "sevenrooms.com", "yelpreservations.com",
    "eventbrite.com", "ticketmaster.com", "dice.fm", "seated.com", "tablein.com",
    # link-in-bio
    "linktr.ee", "linktree.com", "beacons.ai", "lnk.bio", "bio.link", "linkin.bio", "carrd.co", "msha.ke",
    "taplink.cc", "campsite.bio", "solo.to", "hoo.be", "komi.io", "allmylinks.com", "direct.me", "many.link",
    "later.com", "linkpop.com", "stan.store", "tap.bio", "flowcode.com",
    # site-builder / hosting tenants (the venue's own *domain* may sit on these platforms; their subdomains do not)
    "wixsite.com", "squarespace.com", "weebly.com", "wordpress.com", "blogspot.com", "godaddysites.com",
    "business.site", "webflow.io", "netlify.app", "vercel.app", "github.io", "sites.google.com", "jimdosite.com",
    "strikingly.com", "mystrikingly.com", "cafestable.xyz", "sodexomyway.com", "restaurantwebx.com",
    "amazonaws.com", "googleapis.com", "cloudfront.net", "wixstatic.com", "squarespace-cdn.com", "shopify.com",
    "myshopify.com", "wsimg.com", "getbento.com", "dropbox.com", "dropboxusercontent.com", "cloudinary.com",
    # deal aggregators / listings / coupons
    "groupon.com", "livingsocial.com", "retailmenot.com", "coupons.com", "slickdeals.net", "offers.com",
    "happyhourfinder.com", "thehappyhourfinder.com", "happyhours.com", "5pm.nyc", "happy-hour.nyc",
    "drinkersedition.com", "sandiegohappyhours.com", "eatdrinkdeals.com", "restaurant.com", "atly.com",
)
# A first label that marks a white-label platform on a brand's domain (Olo's order.<brand>.com, booking subdomains).
PLATFORM_LABELS = frozenset(("order", "orders", "ordering", "onlineorder", "online-order", "online", "shop", "store",
                             "reservations", "reserve", "booking", "book", "tickets", "events-tickets", "gift",
                             "giftcards", "catering", "careers", "jobs", "app", "api", "cdn", "static", "media"))
# The venue's home page and its menu / specials / happy-hour / events pages (path words). Matched on the path.
OVERRIDE_PATH = re.compile(
    r"menu|special|happy|hour|event|calendar|drink|cocktail|wine|beer|food|brunch|lunch|dinner|breakfast|"
    r"deal|promo|offer|weekly|daily|tonight|whats-?on|what-s-on|trivia|music|entertainment|late-?night", re.I)
HOME_PATHS = ("", "/", "/index.html", "/index.htm", "/index.php", "/home", "/home/", "/default.aspx", "/welcome",
              "/main")
OVERRIDE_PREFIX = "robots override"
OVERRIDE_SWITCH = "ATLAS_ROBOTS_OVERRIDE"   # (2026-12-14) default off: robots.txt obeyed as written, `*` groups too


def override_on() -> bool:
    """The robots.txt exception (rule 3) is switched on. Default off since 2026-12-14 (docs/CRAWL-RULES.md rule 4)."""
    v = os.environ.get(OVERRIDE_SWITCH)
    return v is not None and v.strip().lower() not in ("0", "false", "off", "no", "")
OVERRIDE_DAY_S = 86400.0
_CHAINS: dict = {"hosts": None}


def chain_hosts() -> tuple[str, ...]:
    if _CHAINS["hosts"] is None:
        hosts: list[str] = []
        try:
            import json
            p = os.path.join(os.path.dirname(OPT_OUT_FILE), "brand_pages.json")
            with open(p, encoding="utf-8") as f:
                for b in (json.load(f).get("brands") or {}).values():
                    hosts += [_norm_host(d) for d in (b.get("domains") or []) if d]
        except (OSError, ValueError, AttributeError):
            pass
        _CHAINS["hosts"] = tuple(h for h in dict.fromkeys(hosts) if h)
    return _CHAINS["hosts"]


def third_party(url_or_host: str | None) -> bool:
    """A host the robots.txt exception never covers (not a venue's own domain)."""
    h = _norm_host(url_or_host or "")
    if not h:
        return True
    if _under(h, OVERRIDE_DENY) or _under(h, META_HOSTS) or _under(h, chain_hosts()):
        return True
    if h.split(".", 1)[0] in PLATFORM_LABELS and h.count(".") >= 2:
        return True     # order.<brand>.com and kin: a white-label ordering / booking platform, not the venue's site
    try:  # the Atlas source lists (lazy: livefetch must stay importable without the atlas package loaded)
        from dealfinder.atlas import verify
        lists = (verify.SOCIAL_HOSTS, verify.DIRECTORY_HOSTS, verify.EXCLUDED_SOURCES,
                 getattr(verify, "DEAL_LISTING_HOSTS", ()), getattr(verify, "EDITORIAL_HOSTS", ()),
                 getattr(verify, "PRESS_HOSTS", ()), getattr(verify, "NEWS_HOSTS", ()))
        return any(_under(h, x) for x in lists)
    except Exception:  # noqa: BLE001
        return False


def override_page(url: str) -> bool:
    """The page is one the exception may cover: the home page, or a menu / specials / happy-hour / events page."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    path = p.path or "/"
    if path.lower() in HOME_PATHS and not p.query:
        return True
    return bool(OVERRIDE_PATH.search(path))


# ---- the crawl log ------------------------------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS robots_override (
  host TEXT NOT NULL, path TEXT NOT NULL, rule TEXT, url TEXT, status INTEGER, at REAL NOT NULL, at_iso TEXT,
  job TEXT);
CREATE INDEX IF NOT EXISTS robots_override_page ON robots_override(host, path, at);
CREATE TABLE IF NOT EXISTS opt_out (
  host TEXT PRIMARY KEY, source TEXT, note TEXT, at TEXT);
"""


def log_path() -> str | None:
    p = os.environ.get("ATLAS_CRAWL_LOG")
    if p is None and os.environ.get("ATLAS_REST_FILE") is not None:   # beside the shared rest file (tests move both)
        r = os.environ["ATLAS_REST_FILE"]
        p = "off" if r.strip().lower() in ("", "off", "0", "none") else os.path.join(os.path.dirname(r) or ".",
                                                                                      "crawl_rules.db")
    if p is None:
        p = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "deals-api-data",
                         "crawl_rules.db")
    return None if p.strip().lower() in ("", "off", "0", "none") else p


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class _db:
    def __enter__(self):
        p = log_path()
        if not p:
            raise sqlite3.OperationalError("crawl log off")
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        self.con = sqlite3.connect(p, timeout=10)
        self.con.executescript(_SCHEMA)       # (cheap: IF NOT EXISTS; a log file removed under us is made again)
        return self.con

    def __exit__(self, et, ev, tb):
        try:
            if et is None:
                self.con.commit()
        finally:
            self.con.close()
        return False


def _page(url: str) -> tuple[str, str]:
    p = urlparse(url)
    return (p.hostname or "").lower().rstrip("."), (p.path or "/") + ("?" + p.query if p.query else "")


def override_due(url: str, now: float | None = None) -> bool:
    """No override of this page logged in the last day (and the log is writable: no log, no override)."""
    if not log_path():
        return False
    host, path = _page(url)
    now = time.time() if now is None else now
    try:
        with _db() as con:
            r = con.execute("SELECT MAX(at) FROM robots_override WHERE host=? AND path=?", (host, path)).fetchone()
    except sqlite3.Error:
        return False
    return not (r and r[0] and now - float(r[0]) < OVERRIDE_DAY_S)


def log_override(url: str, rule: str, status: int = 0, job: str | None = None) -> bool:
    host, path = _page(url)
    try:
        with _db() as con:
            con.execute("INSERT INTO robots_override(host, path, rule, url, status, at, at_iso, job) "
                        "VALUES (?,?,?,?,?,?,?,?)", (host, path, (rule or "")[:200], url[:500], int(status or 0),
                                                     time.time(), _now(), job or os.environ.get("ATLAS_JOB")))
        return True
    except sqlite3.Error:
        return False


def overrides(since_s: float = 7 * 86400.0) -> list[dict]:
    """The overrides logged in the last `since_s` seconds, newest first (for reports and tests)."""
    if not log_path() or not os.path.exists(log_path()):
        return []
    try:
        with _db() as con:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute("SELECT * FROM robots_override WHERE at >= ? ORDER BY at DESC",
                                                 (time.time() - since_s,))]
    except sqlite3.Error:
        return []


def main(argv=None) -> None:
    """python -m dealfinder.crawl_rules [overrides|opt-outs] : print the log (read-only)."""
    import json
    import sys
    a = (argv if argv is not None else sys.argv[1:]) or ["overrides"]
    if a[0] == "opt-outs":
        for h in sorted(opt_out_hosts()):
            print(h)
    else:
        for r in overrides(float(a[1]) * 86400 if len(a) > 1 else 7 * 86400.0):
            print(json.dumps(r))


if __name__ == "__main__":
    main()
