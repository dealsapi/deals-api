"""The pieces of the one page fetcher, atlas/verify.py `_get`, which every Atlas fetch path goes through (the site
sweep, menu and hours reads, site checks, deal confirmation, brand pages):
- public pages only: no cookies kept, no credentials, never a login form; GET only.
- never a delivery platform: BLOCKED_HOSTS is checked on the first URL and on every redirect hop (robots.txt too).
- public addresses only: every connection goes through PublicOnlyBackend (client()), which resolves the host itself,
  refuses loopback, private, link-local, tailnet/CGNAT (100.64/10), multicast and reserved addresses, and connects
  to the address it checked, so DNS rebinding between check and connect can't point it elsewhere.
- robots.txt respected per host (fetched once, cached ROBOTS_TTL_S; a 4xx robots.txt allows, as RFC 9309 says,
  except 429; a 429 / 5xx / timeout disallows for ROBOTS_FAIL_TTL_S). Matching is Robots (RFC 9309, linear time).
- honest User-Agent naming the project on every request (client()); at most MAX_BYTES read per page. With
  ATLAS_WEB_BOT_AUTH=1 every request is also signed (Web Bot Auth, webbotauth.py; off by default).
- paced per host, process-wide (turn()): GAP_S between requests, or robots.txt's Crawl-delay when longer; a refusal
  (401/403/451, a bot wall, a robots.txt rule against a page) rests the host (or the page) on an escalating
  ladder, 72 h, then 30 days, then "do not ask" until a human clears it (rest(), resting(), LADDER_S), in every
  process of ours on this machine (the shared rest file, REST_FILE). A throttle (429, or 503 with Retry-After, on a
  page or robots.txt) is not a refusal: the host rests for the time asked, off the ladder (throttle()).
- in-memory TTL cache (<= 15 min, CACHE_TTL_S) is the only place fetched text lives. Nothing fetched is written to
  disk (the shared rest file holds hosts, times and HTTP statuses only).
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import math
import os
import random
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.robotparser
import zlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import urljoin, urlparse

from dealfinder import crawl_rules, webbotauth

try:  # the mcp SDK ships httpx as `httpx2`; plain httpx works too
    import httpcore  # type: ignore
    import httpx  # type: ignore
except ImportError:  # pragma: no cover - depends on the environment
    import httpcore2 as httpcore  # type: ignore
    import httpx2 as httpx  # type: ignore

# the whole label of every crawler request, signed or not, the bot page's address included (webbotauth.user_agent)
UA = webbotauth.user_agent("dealfinder-live/0.2 (Deals API crawler; reads public restaurant and bar pages; "
                           "respects robots.txt)")
CACHE_TTL_S = 900.0                  # hard cap: 15 minutes
NEG_TTL_S = 120.0      # a failed fetch is not retried for 2 minutes (keeps a dead host from eating every budget)


def _robots_ttl(default: float = 3600.0) -> float:
    """ROBOTS_TTL_S from ATLAS_ROBOTS_TTL_S (seconds; 2026-12-04, docs/DECISIONS.md "Refusal causes recorded"): unset,
    empty, unparsable or not positive keeps the default (1 h); RFC 9309 2.4 caps a cached robots.txt at 24 h, so a
    larger value is cut to 86400. The owner's switch for docs/COVERAGE-AT-SCALE.md's 1 h -> 24 h option."""
    try:
        v = float(os.environ.get("ATLAS_ROBOTS_TTL_S", "").strip() or 0)
    except ValueError:
        return default
    return min(v, 86400.0) if v > 0 and math.isfinite(v) else default


ROBOTS_TTL_S = _robots_ttl()  # robots.txt is policy, not deal text
# (2026-11-18) a robots.txt that does not answer (timeout, refused connection, 5xx) is "do not crawl" and is not asked
# again for this long: the other pages of that host in the same job wait on the same answer instead of each retrying
ROBOTS_FAIL_TTL_S = 900.0
HOST_TIMEOUT_S = 2.2
SITEMAP_BYTES = 16_000_000        # a sitemap is a plain list (Subway's: 10.3 MB, 0.4 MB as sent); asked for by chain_lists only
MAX_BYTES = 1_500_000
MAX_REDIRECTS = 10          # (2026-12-22) redirects followed for a page or robots.txt (was 3: rebrands need 5+)
MAX_CACHE = 2000
# (2026-11-19) requests in flight to one shared network, process-wide, on every fetch path (robots.txt, pages, site
# checks; net_slot). Site builders host thousands of restaurant sites on a few addresses (Squarespace, Wix, Square
# Online, GoDaddy's builder), and the one-request-per-host rule let a sweep (SWEEP_CONCURRENCY sites in flight, up to
# SWEEP_PARALLEL sweeps at once) open dozens of requests to one of them: Squarespace answered 429 to an audit's 24 at
# once, and a 429 on robots.txt refuses that site for ROBOTS_FAIL_TTL_S. Keyed by the first address's /24 (IPv6 /48).
NET_CONCURRENCY = 4
# (2026-12-07, docs/DECISIONS.md "Several areas onboarded at once") request starts to one shared network at least this
# far apart, on every fetch path (net_slot, with one of the NET_CONCURRENCY slots in hand; wait_start for a render).
# (2026-12-22) Every process's default, and shared by all of them (_shared_start): the limit is on all our crawling
# together. A job may set it higher for its run. While it is set, a host's requests (robots.txt too) also start a full
# host gap after its last actual start.
NET_PACE_S = 0.5
# (2026-12-26, docs/DECISIONS.md "The national job beside the morning") requests one shared network (/24) gets in a crawl day
# (from 03:00 local, when the morning job starts), every job and every kind of request together (robots.txt, redirects): the
# 1,500 pages a day the refresh was held to, at 2.24 requests a page (its seven runs of 12-19 to 12-25: 681,047 requests,
# 303,841 pages). (2026-12-31, docs/DECISIONS.md "A host's daily limit grows while it answers cleanly") That is where a network
# starts: it gets NET_DAY_GROW times its best clean day of the last NET_DAY_BACK. A 429, or 5xx and refusals past
# NET_DAY_BAD of its requests, stops it at that best day, for as long as the complaint is in that window.
NET_DAY_CAP = round(1500 * 2.24)
NET_DAY_GROW, NET_DAY_BACK, NET_DAY_BAD = 3, 14, 0.05
NET_DAY_H = 3
# ... and, while it is set, sites of one shared network being read at once (the sweep's site_slot): a site waits for
# its network's room BEFORE its own time budget starts, so the spacing above queues at most this many sites' requests
# and never runs a site's budget out (the rescreen met that at its 0.5 s pace on 2026-12-07: 484 sites deferred
# "shared network busy")
NET_SITE_CONCURRENCY = 2
# (2026-12-23) ... and sites being read or checked at once on all networks together: set only by atlas/room.py while the
# Mac is short of room (None: no number). A site waits for this the same way, before its own time starts
SITES_MAX: int | None = None
NET_KEY_TTL_S = 600.0
NET_BUSY_WHY = "robots.txt not read: its shared host is busy"   # our own queue: never cached against the site

# Delivery platforms and grocery marketplaces: never fetched, never logged into (CLAUDE.md, task hard rules).
# uber.com is blocked with ubereats.com: Uber Eats pages live under both.
BLOCKED_HOSTS = ("doordash.com", "ubereats.com", "uber.com", "grubhub.com", "seamless.com", "postmates.com",
                 "trycaviar.com", "caviar.com", "instacart.com")
LOGIN_PATH = re.compile(r"/(?:log-?in|sign-?in|signin|account|auth|oauth|checkout|cart|my-?account)(?:/|$|\?)", re.I)


def host_of(url: str | None) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def blocked(url: str) -> str | None:
    """Why this URL must not be fetched, or None."""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return "scheme"
    h = (p.hostname or "").lower().rstrip(".")
    if not h:
        return "no host"
    if any(h == b or h.endswith("." + b) for b in BLOCKED_HOSTS):
        return "delivery platform (never fetched)"
    if crawl_rules.meta_host(h):        # (2026-12-11, docs/CRAWL-RULES.md rule 5) every path, every hop
        return crawl_rules.META_WHY
    from .atlas import verify           # (late: verify imports this module)
    if verify.deal_listing(url):        # (2026-12-22) other businesses' deals, collected: also when the map calls it a venue's site
        return "deal-listing site (never fetched)"
    if crawl_rules.opted_out(h):        # (2026-12-11, docs/CRAWL-RULES.md rule 3) permanent, read before every fetch
        return crawl_rules.OPT_OUT_WHY
    if crawl_rules.opt_out_unread():
        return crawl_rules.OPT_OUT_UNREAD_WHY
    try:
        ipaddress.ip_address(h)
        return "IP literal"
    except ValueError:
        pass
    if h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        return "local host"
    if p.username or p.password:
        return "credentials in URL"
    if LOGIN_PATH.search(p.path or ""):
        return "login/account page"
    return None


def _real_ip(ip: str):
    """The address `ip` stands for: the IPv4 one inside a mapped or NAT64 IPv6 address."""
    a = ipaddress.ip_address(ip)
    if a.version == 6 and a.ipv4_mapped:
        return a.ipv4_mapped
    # 64:ff9b::a9fe:a9fe is 169.254.169.254 behind a NAT64 gateway
    return ipaddress.IPv4Address(int(a) & 0xFFFFFFFF) if a.version == 6 and a in NAT64 else a


def public_ip(ip: str) -> bool:
    """A globally routable unicast address (ipaddress' is_global already excludes 100.64.0.0/10)."""
    try:
        a = _real_ip(ip)
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address):
        if a not in GLOBAL_UNICAST6:  # is_global passes ::7f00:1 (IPv4-compatible) and fec0::/10 (site-local)
            return False
    return a.is_global and not a.is_multicast


NAT64, GLOBAL_UNICAST6 = ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("2000::/3")
PORTS = frozenset({80, 443})     # no page in the store is on another (2026-12-23)
OWN_S = 30.0                     # an IPv6 network gives out new addresses: read again after this long
_OWN = {"at": float("-inf"), "nets": ()}
_INET = re.compile(r"\binet6? ([0-9a-fA-F:.]+)(?:%\w+)?(?:/(\d+))?(?: --> \S+)?(?:\s+(?:netmask|prefixlen) (\S+))?")


def own_networks() -> tuple:
    """The networks this machine is on now, its own addresses with them: public addresses too are a home network's
    under IPv6, whose sites get a /56 at most as a rule. A failed read keeps the last answer and is tried again soon; empty
    only when there never was one."""
    if time.monotonic() - _OWN["at"] >= OWN_S:
        nets = []
        for cmd in (["/sbin/ifconfig"], ["ip", "addr"]):         # macOS and BSD; Linux
            try:
                text = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            for ip, slash, mask in _INET.findall(text):
                n = slash or mask
                try:
                    net = ipaddress.ip_network(f"{ip}/{int(n, 16).bit_count() if n.startswith('0x') else n}" if n else ip, strict=False)
                    if net.prefixlen < (8 if net.version == 4 else 16):      # a tunnel that says it is on every network
                        net = ipaddress.ip_network(ip)
                    elif net.version == 6 and net.prefixlen > 56:
                        net = net.supernet(new_prefix=56)
                except ValueError:                       # not an address: another system's way to print them
                    continue
                nets.append(net)
            if nets:
                break
        _OWN.update(at=time.monotonic() - (0 if nets else OWN_S - 2), nets=tuple(nets) or _OWN["nets"])
    return _OWN["nets"]


def reachable_ip(ip: str) -> bool:
    """An address we may connect to: public, and not on a network of this machine's. None is while those are unknown."""
    nets = own_networks()
    return public_ip(ip) and bool(nets) and not any(_real_ip(ip) in n for n in nets)


# (2026-12-22, docs/DECISIONS.md "No answer is not a dead site") "no such name" is believed only while names that always
# exist resolve. macOS gives the same EAI_NONAME when this process has no free file handle or the network is out:
# 12-15/16, about 12,500 hosts that do resolve were written off that way. Everything else a lookup can fail with (our time limit
# in a busy process, EAI_AGAIN, no handle) says nothing about the site at all.
NO_NAME = frozenset(getattr(socket, k) for k in ("EAI_NONAME", "EAI_NODATA") if hasattr(socket, k))
NAME_UNSURE = " (the lookup failed, not the name)"
KNOWN_NAMES = ("www.google.com", "www.apple.com", "www.wikipedia.org", "www.cloudflare.com")
NAMES_CHECK_S = 5.0              # one check of the known names stands for this long
_NAMES = {"at": float("-inf"), "ok": True}      # time.monotonic() of the last check, and what it said


UNREACHED_RETRY_D = 3            # days the website check's own 'unreached' stands (atlas/layers.py)


def no_such_name(e: BaseException) -> bool:
    return isinstance(e, socket.gaierror) and e.errno in NO_NAME


async def names_answer() -> bool:
    """Do lookups work here at all? True when any of KNOWN_NAMES resolves (nothing is sent to them); asked at most
    every NAMES_CHECK_S. A change is printed: while it is False no site is judged (screen.run stops)."""
    if time.monotonic() - _NAMES["at"] >= NAMES_CHECK_S:
        async def one(h: str) -> bool:
            try:
                return bool(await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                    h, 443, type=socket.SOCK_STREAM), NAMES_CHECK_S))
            except (OSError, asyncio.TimeoutError):
                return False
        ok = any(await asyncio.gather(*(one(h) for h in KNOWN_NAMES)))
        if ok != _NAMES["ok"]:
            print("  !! NAME LOOKUPS " + ("WORK AGAIN" if ok else "ARE FAILING HERE: " + ", ".join(KNOWN_NAMES) +
                  " do not resolve either. No site is judged until they do"), file=sys.stderr, flush=True)
        _NAMES.update(at=time.monotonic(), ok=ok)
    return _NAMES["ok"]


def names_down() -> bool:
    """The last lookup failure found the known names failing too, and they still do."""
    return not _NAMES["ok"] and not run(names_answer())


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Connects only to public addresses off our own network, on PORTS: resolves the host, refuses it if ANY answer is
    not one (reachable_ip), and connects to the checked IP literal. TLS still verifies the URL's host name (httpcore passes it to start_tls separately)."""

    def __init__(self):
        self.inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if port not in PORTS:
            raise httpcore.ConnectError(f"port {port} is never fetched")
        if not own_networks():                           # our fault, so no site is judged by it
            raise httpcore.ConnectError("this machine's own networks cannot be read" + NAME_UNSURE)
        try:
            infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
                                           timeout)
        except (OSError, asyncio.TimeoutError) as e:
            gone = await names_answer() and no_such_name(e)
            raise httpcore.ConnectError(f"cannot resolve {host}" + ("" if gone else NAME_UNSURE)) from e
        ips = list(dict.fromkeys(i[4][0] for i in infos))
        if not ips or not all(reachable_ip(ip) for ip in ips):
            raise httpcore.ConnectError(f"{host} resolves to a non-public address, or one of our own network")
        err = None
        firsts = [ip for i, ip in enumerate(ips) if all((":" in ip) != (":" in o) for o in ips[:i])]  # 1 per family
        for ip in firsts:  # anyio no longer tries every address for us: e.g. IPv4 after a dead IPv6 route
            try:
                return await self.inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                                    socket_options=socket_options)
            except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                err = e
        raise err

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("unix sockets are never fetched")

    async def sleep(self, seconds):
        await self.inner.sleep(seconds)


def client(limits=None, **kw):
    """The AsyncClient every page and robots.txt fetch uses: no proxy from the environment, PublicOnlyBackend, no
    cookies kept, the honest User-Agent whatever headers the caller passes. With ATLAS_WEB_BOT_AUTH=1 every request it
    sends (each redirect hop, robots.txt too) is signed with Web Bot Auth (webbotauth.py); off by default."""
    sign = webbotauth.request_hook()   # None when off; raises when on but not configured
    t = httpx.AsyncHTTPTransport(limits=limits or httpx.Limits(max_connections=100, max_keepalive_connections=20),
                                 trust_env=False)
    t._pool._network_backend = PublicOnlyBackend()  # httpx has no public knob for this; test_core_fixes pins it
    kw["headers"] = {"Accept": "text/html,*/*;q=0.5", "Accept-Language": "en-US,en;q=0.8", **(kw.get("headers") or {}),
                     "User-Agent": UA}
    kw.setdefault("cookies", None)
    if sign:
        hooks = dict(kw.get("event_hooks") or {})
        hooks["request"] = [*hooks.get("request", []), sign]   # last, so nothing changes a header after signing
        hooks["response"] = [*hooks.get("response", []), webbotauth.count_answer]
        kw["event_hooks"] = hooks
    return httpx.AsyncClient(transport=t, trust_env=False, **kw)


# Politeness per host, process-wide, on every fetch path (verify._get; code audit 2026-11-19: only the site sweep
# paused, only it stopped on a 403, and its Crawl-delay lookup missed every www. host). Requests to one host (www. or
# not) start at least GAP_S apart, or robots.txt's Crawl-delay for that host when longer: never sooner than the site
# asks; a request whose turn would come after its own deadline is not sent (the deadline is the only bound on the
# wait). A refusal (HTTP 401 / 403 / 451 or a bot wall; a 429 is a throttle since 2026-12-06: throttle() below)
# rests the host for its ladder step (LADDER_S below; it
# was REST_S, 1 h, until 2026-11-23): every later request to it from this process is answered with that refusal and
# never sent (the brand-page and site-check rests apply on top of it),
# for longer when a Retry-After asks it. (review of #35) On a host many tenants share by path (an S3 or Google Drive
# file, a Squarespace / Wix / Shopify / GoDaddy / BentoBox file CDN, a Toast or Linktree page) a 401 / 403 / 451 is one
# tenant's private or missing file: it rests that path, and the whole host once SHARED_REST_N of its paths refused us;
# a bot wall there is about us and rests the host (a 429 rests the host too, as a throttle).
# REFUSED keeps 429 for atlas/thirdparty.py's API hosts (their own policy); verify._get handles 429 as a throttle first.
GAP_S = 0.3
REST_S = 3600.0
REFUSED = (401, 403, 406, 429, 451)
BOT_WALL = re.compile(r"just a moment|attention required|captcha|access denied|are you a robot|verify you are human|"
                      r"request is being verified|before we continue", re.I)   # (the last: HUMAN / PerimeterX, Jimmy John's)
SHARED_HOSTS = re.compile(r"s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com|storage\.googleapis\.com|(?:docs|drive|sites)\.google\.com|"
                          r"static1\.squarespace\.com|images\.squarespace-cdn\.com|static\.wixstatic\.com|cdn\.shopify\.com|"
                          r"img1\.wsimg\.com|media-cdn\.getbento\.com|(?:order\.)?toasttab\.com|clover\.com|linktr\.ee|"
                          r"(?:dl\.)?dropbox(?:usercontent)?\.com|res\.cloudinary\.com")
SHARED_REST_N = 3
_PACE_LOCK = threading.Lock()
_NEXT: dict = {}           # host -> time.monotonic() the next request to it may start
_REST: dict = {}           # host, or shared host + path -> (time.time() the rest ends, HTTP status, why)


def site_of(url: str | None) -> str:
    """The host a pace or a rest is kept for: www.x.com and x.com are one, an IDN in either spelling one."""
    h = host_of(url).removeprefix("www.")
    try:
        return h.encode("idna").decode("ascii") if not h.isascii() else h
    except UnicodeError:
        return h


def retry_after(v: str | None) -> float:
    """How long to rest after a refusal: REST_S, or the response's Retry-After (seconds or an HTTP date) when longer."""
    import email.utils
    try:
        s = float(v or 0)
    except ValueError:
        try:
            s = email.utils.parsedate_to_datetime(v).timestamp() - time.time()
        except (TypeError, ValueError):
            s = 0.0
    return max(REST_S, s)


def crawl_delay(url: str) -> float:
    """robots.txt's Crawl-delay for our agent on the url's own host (the robots cache is keyed by the full host)."""
    rp = (CACHE.robots.get(host_of(url)) or (0, None))[1]
    try:
        return float((rp.crawl_delay(UA) if hasattr(rp, "crawl_delay") else None) or 0)
    except (TypeError, ValueError):
        return 0.0


async def turn(url: str, deadline: float) -> bool:
    """Wait for the url's host's next request slot (GAP_S or its Crawl-delay after the last one); False, without
    taking the slot, when it would come after the deadline."""
    k = site_of(url)
    with _PACE_LOCK:
        now = time.monotonic()
        at = max(now, _NEXT.get(k, 0.0))
        if at > deadline - 0.1:
            return False
        if len(_NEXT) > 20_000:
            for h in [h for h, t in _NEXT.items() if t < now]:
                _NEXT.pop(h, None)
        _NEXT[k] = at + max(GAP_S, crawl_delay(url))
    if at > now:
        await asyncio.sleep(at - now)
    return True


def _rest_keys(url: str) -> tuple[str, str | None]:
    h = site_of(url)
    return h, (h + (urlparse(url).path or "/") if SHARED_HOSTS.fullmatch(h) else None)


def page_key(url: str) -> str:
    """One page's rest / ladder key: site + path (a robots.txt rule refuses pages, not always the host)."""
    return site_of(url) + (urlparse(url).path or "/")


# ---- (2026-11-23, op55) refusals escalate. The hand refresh of 2026-11-23 asked 30 hosts again once their 72 h rest
# ran out; every one had refused on 2026-11-20 and every one refused again. A refusal is the site saying no: each
# key (a host, a shared platform's path, or a page a robots.txt rule refuses) climbs LADDER_S, one step per refusal
# that comes AFTER the previous rest ended (several requests in flight when the first refusal lands are one refusal):
#   1st refusal: 72 h;  2nd: 30 days;  3rd: do not ask, until a human clears it (`jobs hosts --clear <host>`).
# (docs/bot/index.html promises this.) (2026-12-22, owner decisions) Two answers hold from the first: kind 'never' (a 451,
# a refusal whose words tell bots or us to stay away), and kind 'wall' (wall_kind: an "are you human" page or a firewall's
# page), "waiting: wall". Nobody told us to stop there, so it is no "do not ask", but no job asks until the site or the
# company behind it says yes (`jobs walls --open`, atlas/walls.py). A wall counts as no refusal; those counted before it stay.
# A Retry-After longer than the step is honoured. The ladder lives in the shared rest file beside the rests (keys
# "ladder:<key>"), so every process and every fetch path (verify._get) climbs the same one; the DB keeps a copy
# (atlas/watch.py ladder_sync) so a lost or quarantined file does not forget a do-not-ask host. A step is never
# forgotten (2026-12-22; it was, 90 days after its rest: a third refusal could then start again at 72 h).
# On a shared platform (SHARED_HOSTS) a tenant's 401 / 403 / 451 climbs only that path's ladder; SHARED_REST_N such
# paths within REST_S rest the whole host for REST_S without climbing its ladder (three missing S3 files are not the
# platform refusing us); a bot wall there is about us and climbs the host's (a 429 is a throttle: throttle()).
LADDER_S = (72 * 3600.0, 30 * 86400.0, None)
LADDER_MEMORY_S = 3650 * 86400.0       # how long the file keeps a step whose rest is over
FOREVER = 4102444800.0             # 2100-01-01: the end of a do-not-ask rest (old readers of the file honour it too)
LADDER_PREFIX = "ladder:"
_LADDER: dict = {}                 # key -> ladder state (this process's view; the file is the shared one)


def _ladder_state(v) -> dict | None:
    try:
        s = __import__("json").loads(v[2]) if isinstance(v, (list, tuple)) else v
        return s if isinstance(s, dict) and "level" in s else None
    except (TypeError, ValueError):
        return None


def _stamp(s: dict | None) -> float:
    return max(float((s or {}).get("at") or 0), float((s or {}).get("cleared") or 0))


def _holds(s: dict) -> bool:
    """Whether this state's `until` keeps us away: a counted refusal, or a wall."""
    return bool(int(s.get("level") or 0)) or s.get("kind") == "wall"


def ladder_get(key: str) -> dict | None:
    """The key's ladder state, the newer of this process's and the shared file's: {level, at (last counted refusal),
    until (its rest's end; FOREVER: do not ask), status, why, n (refusals counted), first, kind, cleared, by}."""
    mine = _LADDER.get(key)
    theirs = _ladder_state((shared_rests() or {}).get(LADDER_PREFIX + key))
    return dict(theirs) if _stamp(theirs) > _stamp(mine) else (dict(mine) if mine else None)


def ladder_all() -> dict[str, dict]:
    """Every ladder state known here: {key: state}."""
    out = {}
    for k, v in (shared_rests() or {}).items():
        s = _ladder_state(v) if k.startswith(LADDER_PREFIX) else None
        if s:
            out[k[len(LADDER_PREFIX):]] = s
    for k, s in _LADDER.items():
        if _stamp(s) > _stamp(out.get(k)):
            out[k] = s
    return out


def ladder_step(key: str, status: int, why: str, retry_s: float = 0.0, kind: str = "refusal",
                now: float | None = None) -> dict:
    """Count one refusal for `key` and return its new state (the rest it starts: state['until']). A refusal while
    the key is still resting (an in-flight request's answer) is not a new step: the state is returned unchanged."""
    now = time.time() if now is None else now
    s = ladder_get(key) or {}
    lvl, running = int(s.get("level") or 0), float(s.get("until") or 0) > now
    same, n = running and _holds(s), int(s.get("n") or 0)
    if same and (kind not in ("never", "wall") or float(s["until"]) >= FOREVER):
        return s
    if kind == "wall":                                   # no refusal: the step this answer took at its header is taken back
        if same and status in REFUSED:
            lvl, n = max(0, lvl - 1), max(0, n - 1)
    else:                                                # (same: this answer's words, read now: no new step)
        lvl, n = len(LADDER_S) if kind == "never" else min(lvl + (not same), len(LADDER_S)), n + 1
    step = None if kind == "wall" else LADDER_S[lvl - 1]
    until = FOREVER if step is None else now + max(step, float(retry_s or 0))
    s = {"level": lvl, "at": round(now, 1), "until": round(until, 1), "status": int(status or 0), "why": str(why)[:80],
         "n": n, "first": s.get("first") or round(now, 1), "kind": kind,
         "cleared": s.get("cleared"), "by": None, **{k: s[k] for k in ("builder", "opened") if s.get(k)}}   # (review of throttle-fix) a new step is nobody's clearing
    _LADDER[key] = s
    _ladder_share(key, s)
    return s


def ladder_put(states: dict[str, dict]) -> None:
    """Write ladder states as they are ({key: state}: the DB copy restoring the file, a backfill), in this process
    and in the file (one write), with the rests they imply."""
    now = time.time()
    for key, s in states.items():
        _LADDER[key] = dict(s)
        if _holds(s) and float(s.get("until") or 0) > now:
            with _PACE_LOCK:
                _REST[key] = (float(s["until"]), int(s.get("status") or 0), str(s.get("why") or ""), _stamp(s))
    if states:
        _file_edit(lambda d: [_ladder_entry(d, k, s) for k, s in states.items()])


def _ladder_entry(d: dict, key: str, s: dict) -> None:
    import json
    until = float(s.get("until") or 0)
    keep = FOREVER if until >= FOREVER else max(until, _stamp(s)) + LADDER_MEMORY_S
    lvl = int(s.get("level") or 0)
    d[LADDER_PREFIX + key] = [round(keep, 1), lvl, json.dumps(s, separators=(",", ":"))]
    if _holds(s) and until > time.time() and float((d.get(key) or [0])[0]) < until:
        d[key] = [round(until, 1), int(s.get("status") or 0), f"{s.get('why') or ''} (refusal {lvl})"[:80]]


def _ladder_share(key: str, s: dict) -> None:
    _file_edit(lambda d: _ladder_entry(d, key, s))


def do_not_ask(url: str) -> dict | None:
    """The ladder state when the url's host (or its shared-platform path, or the page itself) is marked do not ask."""
    h, path = _rest_keys(url)
    for k in (h, path, page_key(url)):
        s = ladder_get(k) if k else None
        if s and int(s.get("level") or 0) >= len(LADDER_S) and s.get("kind") != "wall":
            if s.get("kind") == "robots" and robots_rest_lifted(url, "robots.txt disallows"):
                continue    # (2026-12-11) robots.txt decides again for a page the exception may cover
            return {**s, "key": k}
    return None


# (2026-12-22, owner decision) a refusal's own words that tell bots, or us, to stay away
_BOT = rf"(?:{re.escape(UA.split('/')[0])}|bots?|robots?|crawlers?|crawling|spiders?|scrapers?|scraping|automated (?:access|requests?|traffic|tools?|quer(?:y|ies)|systems?))"
_NOT_WELCOME = r"(?:not (?:allowed|permitted|welcome)|prohibited|forbidden|block(?:ed|s)?|denied|banned|disallowed|den(?:y|ies)|prohibits?|forbids?)"
_STAY_AWAY = re.compile(rf"\b{_BOT}\b[^.<>]{{0,80}}\b{_NOT_WELCOME}\b|\b(?:no|{_NOT_WELCOME})\b[^.<>]{{0,40}}\b{_BOT}\b|"
                        r"\bstay away\b|\bdo not (?:come back|return|crawl|scrape)\b|\bstop (?:crawling|scraping)\b", re.I)
STAY_AWAY_WHY = "asks bots to stay away"


WALL_WHY = "waiting: wall"
WALLS = ("cloudflare challenge", "vercel challenge", "sg-captcha", "firewall page", "unclear")
# (2026-12-27) Vercel's "are you human" page: HTTP 429 with `x-vercel-mitigated: challenge`, robots.txt included
VERCEL_WHY = f"{WALL_WHY} (vercel challenge)"


def vercel_challenge(headers) -> bool:
    return any(k.lower() == "x-vercel-mitigated" and "challenge" in str(v).lower() for k, v in (headers or {}).items())


def answered(status: int, headers) -> int:
    """The status a response is acted on: Vercel's challenge is a wall, not the throttle its 429 says, so it is read as
    the 403 a Cloudflare challenge is."""
    return 403 if vercel_challenge(headers) else status


def wall_kind(status: int, challenge, edge, body) -> str | None:
    """Which of WALLS a refused read met, from what a fetch notes (challenge_of, edge_of, body_kind), or None: no wall. A
    page built by script alone is a challenge; one with words is the firewall saying it blocked us. None too for the CDN's
    own error page (a 404, 409 or 5xx but 503: the site is down or gone), and for a plain refusal of the site's own
    server that only looks like a wall (its title says "access denied", or it carries a CDN's widget without the CDN)."""
    if not challenge or status in (404, 409, 410) or status >= 500 and status != 503:
        return None
    if challenge == "siteground":
        return "sg-captcha"
    if status in (401, 403, 406) and body != "js_shell" and (challenge == "other" or challenge == "cloudflare" != edge):
        return None
    if challenge == "cloudflare" and (body == "js_shell" or status in (200, 503)):
        return "cloudflare challenge"
    return "firewall page" if status in (401, 403, 405, 406) and body != "js_shell" else "unclear"


_SCRIPT_TAG = re.compile(r"<script\b[^>]*>", re.I)
_PAGE_PARTS = re.compile(r"<(?:img|a|link|frame|iframe)\b|http-equiv\s*=\s*[\"']?refresh", re.I)


def imperva_block(text: str | None) -> bool:
    """(2026-12-22) Imperva's block page, which answers 200: almost no words, and the page is its incident frame or
    nothing but its own script. A page with words, or an app's shell with its own scripts beside it, only loads it."""
    head = (text or "")[:BODY_LOOK_CHARS]
    low = head.lower()
    if "_incapsula_resource" not in low and "incapsula incident" not in low:
        return False
    # a picture, link, frame or refresh besides the incident's own frame: a front page of the site's, not a block
    if _PAGE_PARTS.search(re.sub(r"<iframe\b[^>]*_incapsula_resource[^>]*>", "", low)):
        return False
    if "incapsula incident" in low or re.search(r"<iframe\b[^>]*_incapsula_resource", low):
        return _visible_len(head) < 400
    scripts = _SCRIPT_TAG.findall(head)
    return _visible_len(head) < 120 and all("_incapsula_resource" in t.lower() for t in scripts) and \
        not _JS_SHELL.search(head)


def hold_of(status: int, headers, text: str | None, ctype: str = "") -> tuple[str, str] | None:
    """(ladder kind, why) of a refusal that holds from the first, or None (it is counted, LADDER_S). A no is a no, on a
    wall's page too."""
    if status == 451:
        return "never", "HTTP 451"
    if status == 200 and imperva_block(text):
        return "wall", f"{WALL_WHY} (imperva)"
    title = re.search(r"<title[^>]*>([^<]{0,300})</title>", (text or "")[:50_000], re.I) if status in (200, 503) else None
    titled = bool(title and BOT_WALL.search(title.group(1)))
    if status not in (202, 401, 403, 405, 406, 503) and not titled:
        return None
    wall = wall_kind(status, challenge_of(status, headers, text), edge_of(headers), body_kind(text, ctype)) or titled and "unclear"
    if vercel_challenge(headers):
        wall = "vercel challenge"
    if (wall or status in (401, 403, 406)) and _STAY_AWAY.search(_visible(text or "")):
        return "never", f"{'bot wall, ' if wall else ''}HTTP {status}, {STAY_AWAY_WHY}"
    return ("wall", f"{WALL_WHY} ({wall})") if wall else None


def robots_rest_lifted(url: str, why) -> bool:
    """(2026-12-11, docs/CRAWL-RULES.md rule 4) A rest or do-not-ask mark set by a robots.txt rule (livefetch.rest kind
    robots, why "robots.txt disallows ...") does not hold for a page the robots.txt exception may cover (a venue's own
    home / menu / specials / events page, the crawl log on): its robots.txt is read again and decides
    (robots_override). A rest from a refusal (401 / 403 / 451, a challenge) or a throttle always holds."""
    if not str(why or "").startswith("robots.txt disallows"):
        return False
    try:
        return (crawl_rules.override_on() and bool(crawl_rules.log_path()) and crawl_rules.override_page(url)
                and not crawl_rules.third_party(url))
    except Exception:  # noqa: BLE001 - unsure: the rest holds
        return False


def ladder_clear(key: str, by: str = "jobs hosts --clear") -> dict | None:
    """A human's clearing of a key: its ladder starts again at 0 and its rest ends now (here, in the file, and, by the
    cleared stamp, in every other process: resting() ignores a rest of theirs set before it). Returns the old state."""
    import json
    old = ladder_get(key)
    now = time.time()
    s = {**(old or {}), "level": 0, "until": 0, "cleared": round(now, 3), "by": by}
    _LADDER[key] = s
    with _PACE_LOCK:
        _REST.pop(key, None)

    def edit(d):
        d.pop(key, None)
        d[LADDER_PREFIX + key] = [round(now + LADDER_MEMORY_S, 1), 0, json.dumps(s, separators=(",", ":"))]
    _file_edit(edit)
    return old


def ladder_open(states: dict[str, dict]) -> None:
    """Put these states and end their hosts' rests now, here, in the file and (their cleared stamp) in every process."""
    with _PACE_LOCK:
        for k, s in states.items():
            _LADDER[k] = dict(s)
            _REST.pop(k, None)
    _file_edit(lambda d: [(d.pop(k, None), _ladder_entry(d, k, s)) for k, s in states.items()])


def waiting(url: str) -> dict | None:
    """The ladder state when the url's host waits behind a wall (kind 'wall'; atlas/walls.py)."""
    return next((s for k in _rest_keys(url) if k and (s := ladder_get(k)) and s.get("kind") == "wall" and
                 float(s.get("until") or 0) >= FOREVER), None)


def ladder_forgive(key: str, by: str) -> tuple[dict | None, list | None]:
    """(2026-12-06, "A throttle is not a refusal") Take back the last ladder step of `key`, counted from a throttle
    (a 429) before 429 stopped being a refusal: its level drops by one, its rest ends now (here, in the file and, by the
    cleared stamp, in every other process), its history (n, first) is kept. Returns (old state, old file rest entry)
    for an undo (ladder_restore). Nothing is done for a key not on the ladder."""
    import json
    old = ladder_get(key)
    if not old or int(old.get("level") or 0) < 1:
        return old, None
    now = time.time()
    # (review) until = just now, not 0: ladder_step forgets a level whose rest ended LADDER_MEMORY_S ago, so 0 would drop
    # the earlier (real) steps too
    s = {**old, "level": int(old["level"]) - 1, "until": round(now - 1, 1), "cleared": round(now, 3), "by": by}
    _LADDER[key] = s
    with _PACE_LOCK:
        hit = _REST.get(key)
        if hit and not (str(hit[2]).startswith(THROTTLE_WHY) and hit[0] > now):
            _REST.pop(key, None)            # (review) a live throttle rest of the host stays: it is not the ladder's
        elif hit:
            _REST[key] = (hit[0], hit[1], hit[2], now + 0.001)     # (re-stamped after the cleared stamp)
    prev: list = [None]

    def edit(d):
        v = d.get(key)
        if isinstance(v, list) and len(v) > 2 and str(v[2]).startswith(THROTTLE_WHY) and float(v[0]) > now:
            prev[0] = None                  # (review) a live throttle rest: kept, other processes fall back to it
        else:
            prev[0] = d.pop(key, None)
        d[LADDER_PREFIX + key] = [round(now + LADDER_MEMORY_S, 1), s["level"], json.dumps(s, separators=(",", ":"))]
    _file_edit(edit)
    return old, prev[0]


def ladder_restore(key: str, state: dict, rest_entry: list | None) -> None:
    """Undo of ladder_forgive: the key's ladder state and its file rest entry put back as they were (stamped now, so
    the restored state is the newest everywhere)."""
    import json
    s = {**state, "cleared": round(time.time(), 3)}
    _LADDER[key] = s
    if int(s.get("level") or 0) and float(s.get("until") or 0) > time.time():
        with _PACE_LOCK:
            _REST[key] = (float(s["until"]), int(s.get("status") or 0), str(s.get("why") or ""), time.time())

    def edit(d):
        d[LADDER_PREFIX + key] = [round(max(float(s.get("until") or 0), time.time()) + LADDER_MEMORY_S, 1)
                                  if float(s.get("until") or 0) < FOREVER else FOREVER, int(s.get("level") or 0),
                                  json.dumps(s, separators=(",", ":"))]
        if rest_entry:
            d[key] = list(rest_entry)
    _file_edit(edit)


def rest(url: str, status: int, why: str, seconds: float = 0.0, kind: str = "refusal", page: bool = False) -> dict:
    """A refusal of `url`: rest its key for its ladder step (ladder_step; `seconds`: a Retry-After, honoured when
    longer). page=True keys the page itself (a robots.txt rule). Returns the ladder state."""
    h, path = _rest_keys(url)
    net = (_NET_OF.get(host_of(url)) or (0, None))[1]
    tally("refused", f"{net} {status}")
    tally("refused_host", f"{h} {status}")         # (jobs onboard's report: refusals and 429s by host)
    if status == 429 and net:
        _net_429(net)
    now = time.time()
    with _PACE_LOCK:
        if len(_REST) > 20_000:
            for k in [k for k, v in _REST.items() if v[0] < now]:
                _REST.pop(k, None)
    key, host_too = (page_key(url) if page else h), False
    if kind in ("never", "wall") and path and status not in (401, 403, 406, 451):
        kind = "refusal"                 # (a wall on a shared platform is not every tenant's word: the usual steps)
    if not page and path and status in (401, 403, 406, 451):
        key = path
        with _PACE_LOCK:
            recent = sum(1 for k, v in _REST.items() if k.startswith(h + "/") and k != path and v[0] > now and
                         now - (v[3] if len(v) > 3 else now) < REST_S)
        host_too = recent + 1 >= SHARED_REST_N
    s = ladder_step(key, status, why, seconds, kind, now)
    with _PACE_LOCK:
        _REST[key] = (float(s["until"]), status, why, now)
        if host_too and float((_REST.get(h) or (0,))[0]) < now + REST_S:
            _REST[h] = (now + REST_S, status, why, now)
    if host_too:
        share_rest(h, now + REST_S, status, why)
    return s


# ---- (2026-12-06, docs/DECISIONS.md "A throttle is not a refusal") An HTTP 429 Too Many Requests, or a 503 that
# carries Retry-After, says "not now", not "no": on a shared platform (Squarespace answered 429 to bursts across its
# tenants) it is about our pace, not the venue. It rests the HOST (on a shared platform the whole host: the throttle
# is about us, not one tenant) for the Retry-After it asks, at least THROTTLE_S (REST_S, the floor a 429's
# Retry-After had before), backing off x4 per further throttle of the host within THROTTLE_MAX_S (1 h, 4 h, 16 h,
# then 24 h). It never climbs the refusal ladder (LADDER_S) and
# never marks a site refused: the fetch answers "throttled", every caller retries the site on a later pass. The
# shared /24's rest (_net_429) is unchanged. A longer rest already set (a ladder step) is never shortened.
THROTTLE_S = REST_S
THROTTLE_MAX_S = 86400.0
THROTTLE_WHY = "throttled"
_THROTTLE: dict = {}       # host -> [time.time() of its recent throttles] (this process)


def is_throttle(status: int, headers=None) -> bool:
    """An answer that asks us to slow down: 429, or 503 with a Retry-After header."""
    if status == 429:
        return True
    try:
        return status == 503 and bool(headers is not None and headers.get("retry-after"))
    except AttributeError:
        return False


def throttle_error(err) -> bool:
    """A fetch error (verify._get's _P.error, a watch.fetch error, a screen summary's error) that came from a
    throttle: a 429 on the page or its robots.txt, a rest set by one, or a 503 with Retry-After."""
    e = str(err or "")
    return THROTTLE_WHY in e or bool(re.search(r"\bHTTP 429\b", e))


def said(status: int, err, throttled: bool = False) -> str | None:
    """(2026-12-22, docs/DECISIONS.md "Only the site's own word is a refusal") What a failed read's answer told us: 'stop'
    (a 401 / 403 / 406 / 451, a bot wall, SiteGround's 202, a robots.txt rule, an address we never fetch; also when read
    from a rest one of them set), 'wait' (a throttle), or None: nothing (no connection, TLS, a 404, a 5xx, a robots.txt
    that could not be fetched, a redirect loop, our own limits). The one test behind 'refused' and 'fail:blocked'."""
    e = str(err or "")
    if throttled or throttle_error(e):
        return "wait"
    if status in (401, 403, 406, 451) or e.startswith("blocked") or SG_CHALLENGE_WHY in e or _STOP_WHY.search(e):
        return "stop"
    return None


# (a robots.txt over our size cap is our limit, not a rule we read; a 202 before 12-11 had no name for its wall)
_STOP_WHY = re.compile(r"robots\.txt disallows|disallowed by robots\.txt(?! \(over)|robots\.txt HTTP 202|"
                       r"robots\.txt redirect (?:blocked|to a resting host)|bot wall|waiting: wall|\bHTTP (?:401|403|406|451)\b")


def retry_after_s(v: str | None) -> float:
    """A Retry-After header (seconds or an HTTP date) in seconds from now; 0 when absent or unreadable."""
    import email.utils
    if not v:
        return 0.0
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time())
        except (TypeError, ValueError):
            return 0.0


def throttle(url: str, status: int, why: str, retry_s: float = 0.0, now: float | None = None) -> float:
    """A throttle answer from `url`'s host: rest the host (not its ladder) and count it for the shared network.
    Answers that land while the host already rests from a throttle (requests in flight) are one throttle. Returns the
    time the rest ends."""
    now = time.time() if now is None else now
    h = site_of(url)
    net = (_NET_OF.get(host_of(url)) or (0, None))[1]
    tally("throttled", f"{net} {status}")
    tally("throttled_host", f"{h} {status}")
    if net:
        _net_429(net)
    label = f"{THROTTLE_WHY}: {why}"[:80]
    with _PACE_LOCK:
        cur = _REST.get(h)
        recent = [t for t in _THROTTLE.get(h, []) if now - t < THROTTLE_MAX_S]
        same = bool(cur and cur[0] > now and str(cur[2]).startswith(THROTTLE_WHY) and recent)
        if same and now + float(retry_s or 0) <= cur[0]:
            return float(cur[0])                    # an answer in flight while the host already rests: one throttle
        if not same:
            recent.append(now)
        _THROTTLE[h] = recent[-8:]
        if len(_THROTTLE) > 20_000:
            for k in [k for k, v in _THROTTLE.items() if not v or now - v[-1] > THROTTLE_MAX_S]:
                _THROTTLE.pop(k, None)
        backoff = min(THROTTLE_MAX_S, THROTTLE_S * 4 ** (len(recent) - 1))
        until = now + max(backoff, float(retry_s or 0))
        if cur and cur[0] >= until:
            return float(cur[0])                    # a longer rest (a ladder step, a longer Retry-After) stands
        _REST[h] = (until, int(status or 429), label, now)
    share_rest(h, until, int(status or 429), label)
    return until


def resting(url: str) -> tuple[int, str] | None:
    """(status, why) of the refusal the url's host (or, on a shared host, its path; or the page itself, refused by
    robots.txt) is resting from, or None. Also the rests any other process of ours on this machine recorded
    (shared_rests): the host, or this very page. A rest set before a human cleared its key is over."""
    now = time.time()
    shared = shared_rests()
    h, path = _rest_keys(url)
    pk = page_key(url)
    for k in (h, path, pk):
        hit = _REST.get(k) if k else None
        if hit and now < hit[0]:
            cl = _ladder_state(shared.get(LADDER_PREFIX + k)) if shared else None
            if cl and float(cl.get("cleared") or 0) > (hit[3] if len(hit) > 3 else 0):
                _REST.pop(k, None)
                continue
            if robots_rest_lifted(url, hit[2]):
                continue
            return hit[1], hit[2]
    if shared:
        for k in (h, pk):
            hit = shared.get(k)
            if hit and now < hit[0] and not robots_rest_lifted(url, hit[2]):
                return int(hit[1]), f"{hit[2]} (rest shared by another process)"
            # (2026-12-21) the ladder state holds the same rest: a lost plain entry never means "ask again"
            v = shared.get(LADDER_PREFIX + k) if k else None
            if v and _still_resting(LADDER_PREFIX + k, v, now):
                s = _ladder_state(v)
                if not robots_rest_lifted(url, s.get("why") or ""):
                    return int(s.get("status") or 0), f"{s.get('why') or ''} (rest shared by another process)"
    return None


# (2026-11-20, live) A rest set by one of our processes was unknown to the others: Peet's refused a rehearsal copy
# (429) at 04:01 and the live server fetched it again at 04:29. Refusals any process on this machine observes are
# kept in one small file outside every DB (REST_FILE, overridable with ATLAS_REST_FILE; "off" turns it off), keyed by
# host (or shared host + path, or one page: a brand page's multi-day rest) with when it ends; every verify._get reads it
# (resting) and every refusal writes it (rest, share_rest). Writers take an exclusive flock on a side lock file and
# replace the file atomically; readers re-read it only when it changed (mtime and size). Expired keys are dropped on
# each write; at most REST_FILE_MAX keys are kept (ladder history whose rest is over goes first, never a running rest
# while there is history to drop).
REST_FILE = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "deals-api-data", "rests.json")
REST_FILE_MAX = 200_000    # (2026-12-21) was 20,000: full since about 12-20, and the trim dropped every running rest
_SHARED: dict = {"sig": None, "path": None, "rests": {}}
_SHARED_LOCK = threading.Lock()


def rest_file() -> str | None:
    p = os.environ.get("ATLAS_REST_FILE", REST_FILE)
    return None if p.strip().lower() in ("", "off", "0", "none") else p


def _read_rests(path: str, quarantine: bool = False) -> dict:
    """The file's well-formed rests ({key: [until, status, why]}, numbers as numbers). (review of #42) A malformed
    entry is dropped, never handed to a comparison on the fetch path (a string `until` raised in resting()). A file
    that is not JSON (the writes are atomic, so only outside damage) reads as no shared rests: fail open, since each
    process still keeps its own rests (_REST) and the brand pages their DB rests; quarantine=True (the writer, under
    the lock) moves it aside as <file>.corrupt so the next write starts a clean file instead of failing forever."""
    try:
        with open(path, encoding="utf-8") as f:
            d = __import__("json").load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if quarantine:
            try:
                os.replace(path, path + ".corrupt")
            except OSError:
                pass
        return {}
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else ()):
        try:
            if isinstance(v, list) and len(v) == 3:
                out[str(k)] = [float(v[0]), int(v[1]), str(v[2])]
        except (TypeError, ValueError):
            continue
    return out


def shared_rests() -> dict:
    """{key: [epoch the rest ends, status, why]} from the shared file, re-read only when it changed."""
    path = rest_file()
    if not path:
        return {}
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    with _SHARED_LOCK:
        if _SHARED["sig"] != sig:
            _SHARED.update(sig=sig, rests=_read_rests(path))
        return _SHARED["rests"]


def share_rest(key: str, until: float, status: int, why: str) -> None:
    """Record a rest (key: a host, a shared host + path, or a page as site + path) in the shared file for every
    process; a longer rest already recorded for the key is kept. Never raises: a rest is honoured in this process
    whatever happens to the file."""
    if not key:
        return

    def edit(d):
        if float((d.get(key) or [0])[0]) < until:
            d[key] = [round(until, 1), int(status), str(why)[:80]]
    _file_edit(edit)


def _still_resting(key: str, v, now: float) -> bool:
    """A file entry that keeps us away from a site now: a plain rest, or a ladder state whose rest is running."""
    if not key.startswith(LADDER_PREFIX):
        return True
    s = _ladder_state(v)
    return bool(s and _holds(s) and float(s.get("until") or 0) > now)


def _file_edit(fn) -> None:
    """Apply fn(dict) to the shared file's live entries, under its lock, and replace the file atomically. Never
    raises."""
    path = rest_file()
    if not path:
        return
    try:
        import fcntl
        import json
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                now = time.time()
                d = {k: v for k, v in _read_rests(path, quarantine=True).items() if v[0] > now}
                fn(d)
                if len(d) > REST_FILE_MAX:
                    d = dict(sorted(d.items(), key=lambda kv: (not _still_resting(*kv, now), -float(kv[1][0])))[:REST_FILE_MAX])
                tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, separators=(",", ":"))
                os.replace(tmp, path)
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
    except Exception:  # noqa: BLE001 - bookkeeping for the other processes must never break a fetch
        pass


_DAYS: dict = {"path": None, "con": None}
_DAYS_LOCK = threading.Lock()


def _day_sql(sql: str, *args):
    """One statement on the daily counts of every process (SQLite beside the rest file), its first row. No shared file set
    (off): None."""
    path = rest_file()
    if not path:
        return None
    with _DAYS_LOCK:
        if _DAYS["path"] != path:
            con = sqlite3.connect(path + ".days", timeout=10.0, isolation_level=None, check_same_thread=False)
            # (no WAL: two processes that switch to it at once are told "locked" without the wait of `timeout`)
            con.executescript("PRAGMA synchronous=OFF;"
                              "CREATE TABLE IF NOT EXISTS net_day (day TEXT, net TEXT, requests INT DEFAULT 0, "
                              "e429 INT DEFAULT 0, e5xx INT DEFAULT 0, PRIMARY KEY (day, net)) WITHOUT ROWID;"
                              "CREATE TABLE IF NOT EXISTS net_wait (day TEXT, net TEXT, site TEXT, "
                              "PRIMARY KEY (day, net, site)) WITHOUT ROWID;")
            if "refused" not in [c[1] for c in con.execute("PRAGMA table_info(net_day)")]:
                try:
                    con.execute("ALTER TABLE net_day ADD COLUMN refused INT DEFAULT 0")
                except sqlite3.OperationalError as e:                  # another process added it first
                    if "duplicate column" not in str(e):
                        raise
            _DAYS.update(path=path, con=con)
        return _DAYS["con"].execute(sql, args).fetchone()


def crawl_day() -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - NET_DAY_H * 3600))


def _day_add(net: str, what: str = "requests") -> None:
    _day_sql(f"INSERT INTO net_day (day, net, {what}) VALUES (?,?,1) ON CONFLICT DO UPDATE SET {what}={what}+1",
             crawl_day(), net)


def net_left(net: str | None) -> float:
    """Requests the network still gets this crawl day. A count that cannot be read: 0, and the crawl jobs stop (PACE_LOST)."""
    global PACE_LOST
    if not net or not rest_file():
        return math.inf
    try:
        today = crawl_day()
        days = [str(date.fromisoformat(today) - timedelta(days=n)) for n in range(NET_DAY_BACK + 1)]
        sent, best, bad = _day_sql(
            "SELECT SUM(requests * (day = ?)), MAX(requests * (day < ? AND NOT bad)), MAX(bad) FROM (SELECT day, requests, "
            "e429 > 0 OR e5xx + refused > MAX(30, ? * requests) AS bad FROM net_day "
            f"WHERE net = ? AND day IN ({','.join('?' * len(days))}))", today, today, NET_DAY_BAD, net, *days)
        return max(0, max(NET_DAY_CAP, (best or 0) * (1 if bad else NET_DAY_GROW)) - (sent or 0))
    except Exception:  # noqa: BLE001 - sqlite3.Error, OSError
        PACE_LOST = True
        return 0


def net_waits(url: str, net: str | None = None) -> bool:
    """The url's network has had its requests for this crawl day: nothing more is sent, the site is not judged and is due
    again. Noted for the count of sites that wait, per network and day (table net_wait)."""
    net = net or (_NET_OF.get(host_of(url)) or (0, None))[1]
    if net_left(net) > 0:
        return False
    try:
        _day_sql("INSERT OR IGNORE INTO net_wait VALUES (?,?,?)", crawl_day(), net, site_of(url))
    except Exception:  # noqa: BLE001 - a note only
        pass
    return True


def note_status(url: str, status: int) -> None:
    """A 429, 5xx or refusal, on its network's daily count (what its limit of the day is set by)."""
    net = (_NET_OF.get(host_of(url)) or (0, None))[1]
    if net and (status in (401, 403, 406, 429, 451) or status >= 500):
        try:
            _day_add(net, "e429" if status == 429 else "e5xx" if status >= 500 else "refused")
        except Exception:  # noqa: BLE001 - a note only
            pass


def _shared_start(gaps: dict[str, float], net: str | None = None) -> float:
    """(2026-12-22) The paced jobs' starts, shared by every process of this machine beside the rest file: 0 and `now`
    booked for every key (a /24, a host), or the seconds until all are free. No shared file set (off): 0, this
    process's own pace stands. (2026-12-26) A file that cannot be used: inf, and nothing is sent (PACE_LOST): jobs run
    beside each other, and only the file holds them to one pace. net: the request also counts for this network's
    crawl day; inf when that is used up (NET_DAY_CAP)."""
    global PACE_LOST
    path = rest_file()
    if not path:
        return 0.0
    try:
        import fcntl
        import json
        with open(path + ".pace", "a+") as f:            # (closing it gives the lock back)
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            now = time.time()
            try:          # (review) a time ahead of now (the clock was set back) counts as now: one pace, never an hour
                d = {k: min(float(t), now) for k, t in json.loads(f.read() or "{}").items()}
            except (ValueError, TypeError, AttributeError):                        # not this file's shape: anew
                d = {}
            wait = max(d.get(k, 0.0) + g - now for k, g in gaps.items())
            if wait <= 0:
                if net:
                    if net_left(net) <= 0:
                        return math.inf
                    _day_add(net)
                d = {k: t for k, t in d.items() if now - t < 600.0} | dict.fromkeys(gaps, now)
            f.seek(0)
            f.truncate()
            f.write(json.dumps(d))
            PACE_LOST = False
            return max(wait, 0.0)
    except (OSError, TypeError, AttributeError, sqlite3.Error) as e:
        if not PACE_LOST:
            print(f"  ! pace file {path}.pace unusable ({type(e).__name__}): nothing is sent", file=sys.stderr, flush=True)
        PACE_LOST = True
    return math.inf


PACE_LOST = False        # the shared pace file could not be used at the last start: a crawl job stops (screen, refresh)
_PLACES: dict = {"path": None, "fd": None, "held": set()}      # this process's places in the shared slot file


def _place(key: str) -> int | None:
    """(2026-12-26) One of a /24's NET_CONCURRENCY request places, shared by every process of this machine: a locked byte
    of one file beside the rest file, which the system frees when its process ends, however it ends. None: all are
    taken (or the file cannot be used). -1: no shared file, this process's own count stands. The caller holds _NET_LOCK."""
    path = rest_file()
    if not path:
        return -1
    import fcntl
    try:
        if _PLACES["path"] != path:       # (opened once: closing any handle of the file would free every place)
            _PLACES.update(path=path, fd=os.open(path + ".slots", os.O_RDWR | os.O_CREAT, 0o600), held=set())
        at = zlib.crc32(key.encode()) * NET_CONCURRENCY
        for n in range(at, at + NET_CONCURRENCY):
            if n not in _PLACES["held"]:
                try:
                    fcntl.lockf(_PLACES["fd"], fcntl.LOCK_EX | fcntl.LOCK_NB, 1, n)
                except (BlockingIOError, PermissionError):
                    continue
                _PLACES["held"].add(n)
                return n
    except OSError:
        pass
    return None


def _net_free(key: str, place: int) -> None:
    """Give back a request slot of this process and its shared place."""
    with _NET_LOCK:
        _NET_BUSY[key] = max(0, _NET_BUSY.get(key, 1) - 1)
        if place in _PLACES["held"]:
            import fcntl
            fcntl.lockf(_PLACES["fd"], fcntl.LOCK_UN, 1, place)
            _PLACES["held"].discard(place)


def wait_start(url: str, deadline: float) -> float | None:
    """net_slot's network pace for a caller outside the event loop (a render's requests): wait for the url's /24 and
    return the seconds waited; None, and nothing is to be sent, when the start would come after the deadline or the
    network is resting. With no shared file this process's own pace (_SENT) still holds."""
    host = host_of(url)
    try:
        ips = [i[4][0] for i in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        ip = next((x for x in ips if ":" not in x), ips[0])
        key = str(ipaddress.ip_network(f"{ip}/{48 if ':' in ip else 24}", strict=False))
    except (OSError, ValueError, IndexError):
        key = UNKNOWN_NET
    waited = 0.0
    while not net_resting(key) and not net_waits(url, key):
        with _PACE_LOCK:
            t = time.monotonic()
            wait = _SENT.get(key, -1e9) + NET_PACE_S - t
            if wait <= 0 and NET_PACE_S > 0:
                wait = _shared_start({key: NET_PACE_S}, key)
            if wait <= 0:
                _SENT[key] = t
                return waited
        if t + wait > deadline:
            break
        time.sleep(wait)
        waited += wait
    return None


_NET_LOCK = threading.Lock()
_NET_BUSY: dict = {}       # network key -> requests in flight (every thread and event loop of this process)
_NET_OF: dict = {}         # host -> (time, network key or None)
_NET_NEXT: dict = {}       # network key -> time.monotonic() its next request may start (NET_PACE_S > 0 only)
_SENT: dict = {}           # network key or host -> time.monotonic() its last request really started (as _NET_NEXT)
_NET_SITES: dict = {}      # network key -> sites being read (site_slot; NET_PACE_S > 0 only)
_HOST_AT: dict = {}        # host -> time.monotonic() its last request started (NET_PACE_S > 0 only; under _PACE_LOCK)
# (2026-11-19, local screen) counts for an operator's report, in memory only: requests sent per shared network and
# per host (net_slot: pages and robots.txt alike) and refusals per network and status (rest). Read and reset by
# atlas/screen.py; nothing here changes what is fetched.
STATS: dict = {"net": {}, "host": {}, "refused": {}, "refused_host": {}}


# (2026-12-04, docs/DECISIONS.md "Refusal causes recorded") why a fetch did not give a page, kept so the verdict
# written from it (atlas/fetch_cause.py: page_watch refused / failed / screened_none, the site check's fail:*) can
# store its cause. Record only: nothing here is read by the fetcher, and nothing is fetched to fill it. In memory,
# the last CAUSE_MAX fetches by URL (and the last per host); the stored row holds no page text.
CAUSE_MAX = 20_000
CAUSES: dict = {}          # url -> cause dict (insertion order = age)
CAUSES_HOST: dict = {}     # host -> the last cause on that host
ROBOTS_NET: dict = {}      # host -> the network error kind of its last robots.txt fetch that raised
_CAUSE_LOCK = threading.Lock()
# challenge and edge signatures (headers first, then the page's own words): recorded, and
# on a refusal acted on in one way only: the site waits (hold_of)
_CHALLENGE_BODY = (
    ("cloudflare", re.compile(r"<title>\s*just a moment|cf-chl-|challenges\.cloudflare\.com|cf_chl_opt|"
                              r"attention required! \| cloudflare|cf-error-details", re.I)),
    ("akamai", re.compile(r"access denied</h1>.{0,600}?reference(?:&#32;|\s)(?:&#35;|#)|errors\.edgesuite\.net|"
                          r"bm-verify", re.I | re.S)),
    ("imperva", re.compile(r"incapsula incident|_incapsula_resource|imperva", re.I)),
    ("sucuri", re.compile(r"sucuri website firewall|sucuri\.net/privacy", re.I)),
    ("datadome", re.compile(r"captcha-delivery\.com|datadome", re.I)),
    ("perimeterx", re.compile(r"px-captcha|perimeterx|human security|_pxappid", re.I)),
    ("aws_waf", re.compile(r"awswaf|aws-waf-token", re.I)),
)
# (2026-12-11, docs/VERIFIED-BOT.md "Measured") SiteGround's anti-bot system answers HTTP 202 with an `sg-captcha:
# challenge` header and a refresh to /.well-known/sgcaptcha/, robots.txt included: recorded as its own wall
SG_CHALLENGE_WHY = "sg-captcha challenge"
_JS_SHELL = re.compile(r"<div[^<>]{0,300}?\bid=[\"'](?:root|app|__next|__nuxt|svelte|main-app)[\"'][^<>]{0,300}>\s*</div>|"
                       r"enable javascript|requires javascript|javascript is (?:required|disabled)|<noscript", re.I)
_CODE_TAG = re.compile(r"<(/?)(script|style|noscript|svg)\b", re.I)
BODY_LOOK_CHARS = 64_000


def _visible(text: str) -> str:
    """The visible text in the first BODY_LOOK_CHARS of a page, script / style / noscript / svg blocks and
    tags removed. Linear: one scan for the code tags, one for the others (no backtracking on an unclosed tag)."""
    t = text[:BODY_LOOK_CHARS]
    keep, pos, skip = [], 0, None
    for m in _CODE_TAG.finditer(t):
        if skip is None and not m.group(1):
            keep.append(t[pos:m.start()])
            skip = m.group(2).lower()
        elif skip is not None and m.group(1) and m.group(2).lower() == skip:
            end = t.find(">", m.end())
            pos, skip = (end + 1 if end >= 0 else len(t)), None
    if skip is None:
        keep.append(t[pos:])
    return re.sub(r"<[^<>]*>", " ", " ".join(keep))


def _visible_len(text: str) -> int:
    return len(re.sub(r"\s+", "", _visible(text)))


def edge_of(headers) -> str | None:
    """The CDN / firewall in front of a response, from its headers alone (None: none known)."""
    h = {k.lower(): str(v).lower() for k, v in (headers or {}).items()}
    srv = h.get("server", "")
    if "cf-ray" in h or "cf-mitigated" in h or srv.startswith("cloudflare"):
        return "cloudflare"
    if "akamai" in srv or "x-akamai-transformed" in h or any(k.startswith("akamai-") for k in h):
        return "akamai"
    if "x-iinfo" in h or "x-cdn" in h and "imperva" in h["x-cdn"] or "incapsula" in h.get("x-cdn", ""):
        return "imperva"
    if "sucuri" in srv or "x-sucuri-id" in h:
        return "sucuri"
    if "x-datadome" in h or "datadome" in srv or "x-dd-b" in h:
        return "datadome"
    if "sg-captcha" in h:           # (2026-12-11) SiteGround's anti-bot system (its HTTP 202 challenge)
        return "siteground"
    if "x-amz-cf-id" in h or "cloudfront" in srv or "cloudfront" in h.get("via", ""):
        return "cloudfront"
    if "x-served-by" in h and "cache-" in h["x-served-by"] or "fastly" in srv or "x-fastly-request-id" in h:
        return "fastly"
    if srv.startswith("vercel") or "x-vercel-id" in h or "x-vercel-mitigated" in h:
        return "vercel"
    return None


def challenge_of(status: int, headers, text: str | None) -> str | None:
    """'<vendor>' when a response is a bot challenge or a firewall block page (cf-mitigated header, Cloudflare's
    "Just a moment...", an Akamai "Access Denied" reference page, Imperva / Sucuri / DataDome / PerimeterX / AWS WAF
    pages), 'other' for a generic CAPTCHA / bot-wall title (BOT_WALL), None when nothing says so."""
    h = {k.lower(): str(v).lower() for k, v in (headers or {}).items()}
    if "challenge" in h.get("cf-mitigated", ""):
        return "cloudflare"
    if vercel_challenge(headers):
        return "vercel"
    if "sg-captcha" in h or (status == 202 and "/.well-known/sgcaptcha" in (text or "")[:4000]):
        return "siteground"
    head = (text or "")[:60_000]
    for vendor, rx in _CHALLENGE_BODY:
        if rx.search(head):
            return vendor
    title = re.search(r"<title[^<>]*>([^<]{0,300})</title>", head, re.I)
    if title and BOT_WALL.search(title.group(1)):
        return edge_of(headers) or "other"
    if status in (401, 403, 429, 503) and "x-datadome" in h:
        return "datadome"
    return None


def body_kind(text: str | None, content_type: str = "") -> str | None:
    """'empty' (no body, or only whitespace), 'js_shell' (an HTML page with almost no visible text and a script, an
    app's mount point or an "enable JavaScript" notice), or None (a page with words, or not HTML). Looks at the first
    BODY_LOOK_CHARS only, in linear time (verify._get runs it on failed responses and small pages)."""
    if not text or not text.strip():
        return "empty"
    ct = (content_type or "").lower()
    if ct and "html" not in ct and "xml" not in ct:
        return None
    head = text[:BODY_LOOK_CHARS]
    if _visible_len(head) < 120 and ("<script" in head.lower() or _JS_SHELL.search(head)):
        return "js_shell"
    return None


def net_error_kind(e: BaseException | None) -> str | None:
    """What a fetch's exception was, from its chain: 'dns' (no such name, while known names resolve), 'dns_unsure' (the
    lookup itself failed: our time limit, no file handle, no working resolver), 'non_public' (resolves to a
    private address: never fetched), 'connect_timeout', 'connect_refused', 'tls', 'read_timeout', 'protocol' (a
    malformed answer, a dropped connection), else 'other:<type>'. None for no exception."""
    if e is None:
        return None
    chain, seen = [], set()
    x = e
    while x is not None and id(x) not in seen and len(chain) < 8:
        seen.add(id(x))
        chain.append(x)
        x = x.__cause__ or x.__context__
    names = " ".join(type(c).__name__ for c in chain)
    msgs = " ".join(str(c) for c in chain).lower()
    if NAME_UNSURE in msgs:
        return "dns_unsure"
    if any(isinstance(c, socket.gaierror) for c in chain) or "cannot resolve" in msgs:
        return "dns"
    if "non-public address" in msgs:
        return "non_public"
    if "ConnectTimeout" in names or ("Connect" in names and "imeout" in names):
        return "connect_timeout"
    if any(isinstance(c, ConnectionRefusedError) for c in chain) or "connection refused" in msgs:
        return "connect_refused"
    if "imeout" in names:                # (before TLS: a handshake that ran out of time names _ssl.c)
        return "read_timeout"
    if "SSL" in names or "ssl" in msgs or "certificate" in msgs or "tls" in msgs:
        return "tls"
    if any(n in names for n in ("RemoteProtocolError", "LocalProtocolError", "ReadError", "WriteError",
                                "ConnectionReset", "IncompleteRead")):
        return "protocol"
    if "ConnectError" in names or isinstance(e, OSError):
        return "connect_error"
    return f"other:{type(e).__name__}"


def note_cause(url: str, cause: dict, final_url: str | None = None) -> None:
    """Keep `cause` as the last word on `url` (and on its final address and host). Never raises."""
    try:
        cause = dict(cause, at=time.time())
        with _CAUSE_LOCK:
            if len(CAUSES) >= CAUSE_MAX:
                for k in list(CAUSES)[: CAUSE_MAX // 4]:
                    CAUSES.pop(k, None)
                if len(CAUSES_HOST) >= CAUSE_MAX:
                    CAUSES_HOST.clear()
            for u in {url, final_url} - {None, ""}:
                CAUSES.pop(u, None)
                CAUSES[u] = cause
            CAUSES_HOST[host_of(url)] = cause
    except Exception:  # noqa: BLE001 - recording must never change a fetch
        pass


def cause_of(url: str, host: bool = True) -> dict | None:
    """The last cause noted for `url` (also with / without its trailing slash, or http/https), else (host=True) the
    last one on its host; None when this process fetched neither."""
    if not url:
        return None
    alts = [url, url.rstrip("/"), url.rstrip("/") + "/"]
    alts += [a.replace("https://", "http://", 1) if a.startswith("https://") else a.replace("http://", "https://", 1)
             for a in list(alts)]
    with _CAUSE_LOCK:
        for a in alts:
            c = CAUSES.get(a)
            if c is not None:
                return dict(c)
        c = CAUSES_HOST.get(host_of(url)) if host else None
        return dict(c, by_host=True) if c is not None else None


def tally(kind: str, key) -> None:
    with _NET_LOCK:
        d = STATS.setdefault(kind, {})
        if len(d) < 50_000 or key in d:
            d[key] = d.get(key, 0) + 1


# (2026-11-19, local screen) a shared network that rate-limits us is a platform saying "slow down", not one site:
# NET_429_N 429s (pages or robots.txt, any of its hosts) within NET_429_WINDOW_S rest the whole network for
# NET_REST_S. Its requests then get no slot (net_slot: our own timeout, never cached against a site), so a sweep or
# the screen goes on with other networks and reads those sites on a later pass.
NET_429_N, NET_429_WINDOW_S, NET_REST_S = 3, 600.0, 900.0
_NET_429: dict = {}        # network key -> [time.time() of recent 429s]
_NET_REST: dict = {}       # network key -> time.time() its rest ends


def _net_429(key: str) -> None:
    now = time.time()
    with _NET_LOCK:
        recent = [t for t in _NET_429.get(key, []) if now - t < NET_429_WINDOW_S] + [now]
        _NET_429[key] = recent[-NET_429_N:]
        if len(recent) >= NET_429_N and _NET_REST.get(key, 0) < now:
            _NET_REST[key] = now + NET_REST_S
            d = STATS.setdefault("net_rest", {})
            d[key] = d.get(key, 0) + 1

    def edit(d):            # (2026-12-26) the same count over every process, and the rest it leads to
        d[f"429:{key}:{now}:{os.getpid()}"] = [now + NET_429_WINDOW_S, 429, ""]
        if sum(k.startswith(f"429:{key}:") for k in d) >= NET_429_N:
            d.setdefault(f"net:{key}", [round(now + NET_REST_S, 1), 429, "three 429s on one network"])
    _file_edit(edit)


def net_resting(key: str | None) -> bool:
    now = time.time()
    return bool(key) and (_NET_REST.get(key, 0) > now or shared_rests().get(f"net:{key}", [0])[0] > now)


UNKNOWN_NET = "unknown"      # the network of every host whose lookup failed on our side: paced and capped as one


async def _net_key(host: str) -> str | None:
    """The shared network a host is served from: its first address's /24 (IPv6 /48); None when there is no such name
    (the request then fails on its own). (2026-12-22) A lookup that failed on our side: the last known network, else
    UNKNOWN_NET, not kept, so the next request looks again; it was None, and those requests had no limit."""
    hit = _NET_OF.get(host)
    if hit and time.time() - hit[0] < NET_KEY_TTL_S:
        return hit[1]
    key = None
    try:
        infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), 3.0)
        ips = [i[4][0] for i in infos]
        ip = next((x for x in ips if ":" not in x), ips[0] if ips else None)
        if ip:
            key = str(ipaddress.ip_network(f"{ip}/{48 if ':' in ip else 24}", strict=False))
    except ValueError:
        key = None
    except (OSError, asyncio.TimeoutError) as e:
        if not (await names_answer() and no_such_name(e)):
            return (hit and hit[1]) or UNKNOWN_NET
    if len(_NET_OF) > 20_000:
        _NET_OF.clear()
    _NET_OF[host] = (time.time(), key)
    return key


@contextlib.asynccontextmanager
async def net_slot(client, url: str, deadline: float):
    """`async with net_slot(client, url, deadline) as ok:` one of NET_CONCURRENCY request slots on the url's network,
    waited for until the deadline; ok False: none came free in time (the caller treats it as its own timeout, never
    as the site's answer: nothing is cached against the site). Only for a client() that goes to the network (a test's
    fake client is not gated and resolves nothing)."""
    real = isinstance(getattr(getattr(getattr(client, "_transport", None), "_pool", None), "_network_backend", None),
                      PublicOnlyBackend)
    key = await _net_key(host_of(url)) if real else None
    got = key is None
    if net_resting(key) or key and net_waits(url, key):     # it rate-limited us (its rest), or has had its requests of the day
        yield False
        return
    while not got:
        with _NET_LOCK:
            place = _place(key) if _NET_BUSY.get(key, 0) < NET_CONCURRENCY else None
            if place is not None:
                _NET_BUSY[key] = _NET_BUSY.get(key, 0) + 1
                got = True
                break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
    try:
        pace = NET_PACE_S
        if got and key is not None and pace > 0:
            # (2026-12-07, onboard.run_parallel) with the slot in hand, this request's start: `pace` after the last
            # start on its network and a host gap (GAP_S / Crawl-delay) after the last start on its host, robots.txt
            # included; both tables move together, so neither spacing can be shorter than asked whatever else waits.
            # The host's next turn() counts from this start too. A start that would come after the deadline is not
            # sent and takes no turn (the caller's own timeout, never cached against the site)
            host, hg = site_of(url), max(GAP_S, crawl_delay(url))
            with _PACE_LOCK:
                now = time.monotonic()
                at = max(now, _NET_NEXT.get(key, 0.0), _HOST_AT.get(host, -1e9) + hg)
                if at > deadline - 0.1:
                    got = False
                else:
                    for d in (_NET_NEXT, _HOST_AT, _SENT):
                        if len(d) > 20_000:
                            for k in [k for k, t in d.items() if t < now - 3600.0]:
                                d.pop(k, None)
                    _NET_NEXT[key], _HOST_AT[host] = at + pace, at
                    _NEXT[host] = max(_NEXT.get(host, 0.0), at + hg)
            if not got:                 # (its slot goes back at once)
                _net_free(key, place)
                key = None
            else:
                # (2026-12-22) a start whose event loop was busy comes late: the ones after it wait for it, so the gap
                # is between real starts, never between planned ones
                while True:
                    # (review) its network or host began a rest (a 429, a refusal) while this request waited: not sent.
                    # Asked before the turn is taken, so nothing stands between the turn and the request
                    if net_resting(key) or resting(url):
                        got = False
                        break
                    with _PACE_LOCK:
                        t = time.monotonic()
                        wait = max(at, _SENT.get(key, -1e9) + pace, _SENT.get(host, -1e9) + hg) - t
                        if wait <= 0:
                            wait = _shared_start({key: pace, host: hg}, key)
                        got = t + max(wait, 0.0) <= deadline - 0.1
                        if got and wait <= 0:
                            _SENT[key] = _SENT[host] = t
                    if not got or wait <= 0:
                        break
                    await asyncio.sleep(wait)
                if not got:         # (or its turn moved past the deadline) the caller's next look answers from the rest
                    _net_free(key, place)
                    got, key = False, None
        if got and real:
            tally("net", key)
            tally("host", site_of(url))
        yield got
    finally:
        if got and key is not None:
            _net_free(key, place)


async def site_slot(url: str, deadline: float, room=None) -> str | bool | None:
    """While NET_PACE_S is set (onboard.run_parallel): wait, until the deadline, for one of the NET_SITE_CONCURRENCY
    places for sites of the url's shared network, process-wide; returns the key to give back (site_slot_release);
    None when no place is needed (no spacing set, a host that does not resolve); False when the deadline came first:
    the site was never asked, and the caller must record that as OUR wait (no verdict, no strike), never as the
    site's answer. Keyed by the /24 of the site's listed host (a redirect to another network is not followed here;
    net_slot's spacing is per hop). Asks the name server only (as net_slot does), no request.
    room: a semaphore of the caller's own ceiling, taken together with the network's place, both or neither (so
    neither is held while waiting for the other); unless the answer is False the caller releases it."""
    key = await _net_key(host_of(url)) if NET_PACE_S > 0 else None
    while key is not None or room is not None:
        if key and net_waits(url, key):
            return False
        cap = SITES_MAX                 # read once: room.py may lift it meanwhile
        with _NET_LOCK:
            if (key is None or _NET_SITES.get(key, 0) < NET_SITE_CONCURRENCY and
                    (cap is None or sites_reading() < cap)) and \
                    (room is None or room.acquire(blocking=False)):
                if key is not None:
                    _NET_SITES[key] = _NET_SITES.get(key, 0) + 1
                return key
        if time.monotonic() >= deadline - 1.0:
            return False
        await asyncio.sleep(0.05)
    return None


def site_slot_release(key) -> None:
    if key:
        with _NET_LOCK:
            left = _NET_SITES.pop(key, 1) - 1
            if left > 0:
                _NET_SITES[key] = left


def sites_reading() -> int:
    """Sites being read or checked now, process-wide (those whose host resolves)."""
    return sum(list(_NET_SITES.values()))


@dataclass
class Page:
    url: str
    status: int
    final_url: str
    text: str
    fetched_at: float
    elapsed_s: float
    cached: bool = False
    error: str | None = None
    content_type: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and bool(self.text) and not self.error


_CACHE_LOCK = threading.Lock()


@dataclass
class _Cache:
    pages: dict = field(default_factory=dict)   # url -> Page
    robots: dict = field(default_factory=dict)  # host -> (ts, parser | None, allow_all)

    def get(self, url: str) -> Page | None:
        p = self.pages.get(url)
        if not p:
            return None
        ttl = CACHE_TTL_S if p.ok else NEG_TTL_S
        if time.time() - p.fetched_at > ttl:
            self.pages.pop(url, None)
            return None
        return p

    def put(self, p: Page) -> None:
        # (2026-12-07) one thread at a time: the eviction walks the dict, and slices of several areas put pages from
        # their own threads (a walk beside a put raised "dictionary changed size during iteration")
        with _CACHE_LOCK:
            if len(self.pages) >= MAX_CACHE:
                old = sorted(list(self.pages.items()), key=lambda kv: kv[1].fetched_at)[: MAX_CACHE // 4]
                for k, _ in old:
                    self.pages.pop(k, None)
            self.pages[p.url] = p

    def clear(self) -> None:
        self.pages.clear()


CACHE = _Cache()


def _timeout(t: float):
    return httpx.Timeout(t, connect=min(t, 1.5))


_ROBOT_LOCKS: dict = {}


async def _robots_ok(client, url: str, deadline: float, timeout_s: float | None = None) -> tuple[bool, str | None]:
    """One robots.txt fetch per host at a time: parallel pages on one host wait for the first to read it.
    timeout_s: a longer wait for robots.txt than HOST_TIMEOUT_S (background jobs: a slow robots.txt is read, not
    taken as missing; www.subway.com answers in 8-9 s)."""
    key = (id(asyncio.get_running_loop()), host_of(url))
    if len(_ROBOT_LOCKS) > 512:
        _ROBOT_LOCKS.clear()
    lock = _ROBOT_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        return await _robots_check(client, url, deadline, timeout_s)


def merge_star_groups(lines: list[str]) -> list[str]:
    """RFC 9309 2.2.1: several groups for the same user agent are one group. Python's robotparser keeps only the first
    `User-agent: *` group, so a site that adds a second one (a CDN's "Disallow: /*?s=") would be misread as allowing
    it. Every rule of every group naming `*` is merged into one group, placed first; other groups are kept. Since
    2026-11-19 this only feeds the stdlib parser (site_maps(), crawl_delay()); Robots matches on the raw lines.
    An empty `Disallow:` adds no rule but still ends its group's user-agent list (dropping it merged Yoast's
    `User-agent: *` / `Disallow:` into the next bot's `Disallow: /`); a group with no other rule keeps one `Disallow:`."""
    groups: list[tuple[list[str], list[str]]] = []
    agents: list[str] = []
    rules: list[str] = []
    closed = False  # a rule line (an empty Disallow too) ended this group's user-agent list
    maps: list[str] = []
    for raw in lines:
        k, v = _robots_line(raw)
        if k == "user-agent":
            if closed:
                groups.append((agents, rules))
                agents, rules, closed = [], [], False
            agents.append(v)
        elif k in ("allow", "disallow") and agents:
            closed = True
            if v:  # an empty Disallow allows everything, the default (in the stdlib parser it would shadow later rules)
                rules.append(f"{k.capitalize()}: {v}")
        elif k == "crawl-delay" and v and agents:  # kept for RobotFileParser.crawl_delay() (turn()'s pacing), which
            try:                                   # reads whole seconds only: 0.5 or 1.5 rounds up (review of #35)
                rules.append(f"Crawl-delay: {max(0, math.ceil(float(v)))}")
            except (ValueError, OverflowError):    # garbage, nan, inf: no delay read (GAP_S)
                pass
        elif k == "sitemap" and v:  # outside any group; kept for RobotFileParser.site_maps() (the site sweep reads it)
            maps.append(f"Sitemap: {v}")
    if agents:
        groups.append((agents, rules))
    star = [r for a, rs in groups if "*" in a for r in rs]
    out = ["User-agent: *"] + (star or ["Disallow:"]) + [""] if any("*" in a for a, _ in groups) else []
    for a, rs in groups:
        named = [x for x in a if x != "*"]
        if named:
            out += [f"User-agent: {x}" for x in named] + (rs or ["Disallow:"]) + [""]
    return out + maps


# robots.txt limits (2026-11-19). RFC 9309 2.5 lets a crawler stop parsing after 500 KiB, but a rule past the cut
# could be a Disallow, so a file over MAX_ROBOTS_BYTES refuses every page of the host (review of #32: fail closed; the
# op31 corpus has no real robots.txt that size, only hacked sites serving HTML); the fetch reads at most one byte more.
# A rule longer than MAX_RULE_LEN is no real path: such an Allow is dropped, such a Disallow cut to its prefix (which
# blocks more, never less); a file with more than MAX_RULES rules refuses every page (err toward not fetching).
MAX_ROBOTS_BYTES = 512 * 1024
MAX_RULE_LEN = 2048
MAX_RULES = 10_000
_RULE_KEYS = {"user-agent": "user-agent", "useragent": "user-agent", "user agent": "user-agent", "allow": "allow",
              "disallow": "disallow", "dissallow": "disallow", "dissalow": "disallow", "disalow": "disallow",
              "sitemap": "sitemap", "site-map": "sitemap", "crawl-delay": "crawl-delay"}
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PCT = re.compile(r"%([0-9A-Fa-f]{2})")


def _robots_line(raw: str) -> tuple[str | None, str]:
    """(key, value) of one robots.txt line, comment stripped; key None for anything that is not a known record."""
    ln = raw.split("#", 1)[0].strip().lstrip("﻿")
    if ":" not in ln:
        return None, ""
    k, v = (x.strip() for x in ln.split(":", 1))
    return _RULE_KEYS.get(k.lower()), v


def _pct_canon(s: str) -> str:
    """RFC 3986 normal form: %XX of an unreserved character decoded, any other %XX upper-cased, non-ASCII, spaces and
    controls UTF-8 percent-encoded; reserved characters (/ ? = & :) stay as written."""
    s = _PCT.sub(lambda m: chr(int(m.group(1), 16)) if chr(int(m.group(1), 16)) in _UNRESERVED
                 else "%" + m.group(1).upper(), s)
    return "".join(c if " " < c < "\x7f" else "".join(f"%{b:02X}" for b in c.encode("utf-8", "surrogatepass"))
                   for c in s)


def _pct_decoded(s: str) -> str:
    """Every %XX decoded (an encoded `/`, `:` or non-ASCII byte reads as the character)."""
    from urllib.parse import unquote
    return unquote(s)


def _wild_match(parts: tuple[str, ...], anchored: bool, path: str) -> bool:
    """Does a robots pattern, split at its `*`s, match `path` from its start? Linear in len(path) + len(pattern), no
    backtracking: each literal piece is found left-most after the previous one (exact for patterns whose only
    operator is `*`); with a `$` anchor the last piece must end the path, after the earlier pieces."""
    first, last = parts[0], parts[-1]
    if not path.startswith(first):
        return False
    if len(parts) == 1:
        return not anchored or len(path) == len(first)
    pos = len(first)
    for mid in parts[1:-1]:
        if mid:
            j = path.find(mid, pos)
            if j < 0:
                return False
            pos = j + len(mid)
    if anchored:
        return len(path) - len(last) >= pos and path.endswith(last)
    return not last or path.find(last, pos) >= 0


class Robots(urllib.robotparser.RobotFileParser):
    """RFC 9309 parsing (2.1-2.2.1) and matching (2.2.2-2.2.3) of our own; the stdlib parser is kept only for
    site_maps() and crawl_delay(). Groups: consecutive user-agent lines form one agent list and the first rule line
    after them (an empty Disallow too) ends it; all groups naming our product token are one group, else all `*` groups
    are. `*` matches any run of characters, a trailing `$` anchors the end, the longest matching rule wins and Allow
    wins a tie. No regular expressions at match time: #31's `.*` translation backtracked exponentially on
    `Allow: *******************.js` and pinned a worker (2026-11-19). A URL is allowed only if it is allowed both with
    percent-escapes normalised (RFC 3986) and fully decoded, so neither spelling of a path slips past a rule."""

    def parse(self, lines):
        kept, size = [], 0
        self.entries, self.default_entry, self.sitemaps = [], None, []  # the stdlib parser appends on a re-parse
        self.too_big, self._compiled = False, {}
        self._groups: dict[str, list[tuple[bool, str]]] = {}
        for ln in lines:  # over MAX_ROBOTS_BYTES: refuse the host (see MAX_ROBOTS_BYTES)
            size += len(ln.encode("utf-8", "replace")) + 1
            if size > MAX_ROBOTS_BYTES + 1:  # (+1: the last line may have no newline)
                self.too_big = True
                return
            kept.append(ln)
        super().parse(merge_star_groups(kept))
        agents: list[str] = []
        closed, count = False, 0
        for raw in kept:
            k, v = _robots_line(raw)
            if k == "user-agent":
                if closed:
                    agents, closed = [], False
                m = re.match(r"[A-Za-z_*-]+", v)  # the product token: "Googlebot/2.1 (+http://...)" is "googlebot"
                if m:
                    agents.append(m.group(0).lower())
                    self._groups.setdefault(agents[-1], [])
            elif k in ("allow", "disallow") and agents:
                closed = True
                if not v:
                    continue  # an empty rule matches nothing; it only closed the agent list
                if len(v) > MAX_RULE_LEN:
                    if k == "allow":
                        continue
                    v = v[:MAX_RULE_LEN]
                count += 1
                if count > MAX_RULES:
                    self.too_big, self._groups = True, {}
                    return
                for a in dict.fromkeys(agents):
                    self._groups[a].append((k == "allow", v))

    def _ours(self, useragent: str) -> str | None:
        """The group key naming us: our product token, else another of our tokens (crawl_rules.OUR_TOKENS)."""
        m = re.match(r"[A-Za-z_-]+", useragent or "")
        token = m.group(0).lower() if m else ""
        for t in (token, *(crawl_rules.OUR_TOKENS if token in crawl_rules.OUR_TOKENS else ())):
            if t and t in self._groups:
                return t
        return None

    def _rules(self, useragent: str) -> list[tuple[bool, str]]:
        k = self._ours(useragent)
        return self._groups[k] if k else self._groups.get("*", [])

    def names_us(self, useragent: str) -> bool:
        """(2026-12-11) a group of this file names our token: obeyed as written, never overridden."""
        return bool(getattr(self, "_groups", None)) and self._ours(useragent) is not None

    def disallow_rule(self, useragent: str, url: str) -> str | None:
        """The rule that refuses url for useragent ("Disallow: <pattern>" of the group that applies), or None when
        the url is allowed. For the override log."""
        if getattr(self, "_groups", None) is None or self.too_big:
            return None
        p = urlparse(url)
        raw = (p.path or "/") + (";" + p.params if p.params else "") + ("?" + p.query if p.query else "")
        rules = self._rules(useragent)
        for norm in (_pct_canon, _pct_decoded):
            path = norm(raw)
            if not self._allowed(rules, path, norm):
                best = None
                for allow, pat in rules:
                    q = re.sub(r"\*{2,}", "*", norm(pat))
                    anchored = q.endswith("$")
                    q = q[:-1] if anchored else q
                    n = len(q) + anchored
                    if not allow and (best is None or n > best[0]) and _wild_match(tuple(q.split("*")), anchored, path):
                        best = (n, pat)
                return f"Disallow: {best[1]}" if best else "Disallow"
        return None

    def _allowed(self, rules, path: str, norm) -> bool:
        best = None
        for allow, pat in rules:
            c = self._compiled.get((pat, norm))
            if c is None:
                p = re.sub(r"\*{2,}", "*", norm(pat))  # `**` is `*`; the length that ranks a rule counts one
                anchored = p.endswith("$")
                p = p[:-1] if anchored else p
                c = self._compiled[(pat, norm)] = (tuple(p.split("*")), anchored, len(p) + anchored)
            parts, anchored, n = c
            if (best is None or n > best[0] or (n == best[0] and allow)) and _wild_match(parts, anchored, path):
                best = (n, allow)
        return best is None or best[1]

    def can_fetch(self, useragent, url):
        if getattr(self, "_groups", None) is None:
            return super().can_fetch(useragent, url)
        if self.too_big:
            return False
        p = urlparse(url)
        raw = (p.path or "/") + (";" + p.params if p.params else "") + ("?" + p.query if p.query else "")
        if raw == "/robots.txt":
            return True
        rules = self._rules(useragent)
        return not rules or all(self._allowed(rules, norm(raw), norm) for norm in (_pct_canon, _pct_decoded))


async def _robots_check(client, url: str, deadline: float, timeout_s: float | None = None) -> tuple[bool, str | None]:
    h = host_of(url)
    p = urlparse(url)
    hit = CACHE.robots.get(h)
    if hit and isinstance(hit[1], str) and hit[1].startswith("fail:"):
        if time.time() - hit[0] < ROBOTS_FAIL_TTL_S:
            return False, hit[1][5:]
        hit = None
    if hit and time.time() - hit[0] < ROBOTS_TTL_S:
        rp = hit[1]
    else:
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        rp = None
        try:
            asked: set = set()      # (RFC 9309 2.3.1.2: at least five hops; each checked like a page; a loop ends at once)
            while len(asked) <= MAX_REDIRECTS and robots_url not in asked:
                asked.add(robots_url)
                why = blocked(robots_url)
                if why:
                    return False, f"robots.txt redirect blocked: {why}"
                rested = resting(robots_url)
                if rested and str(rested[1]).startswith("robots.txt disallows"):
                    rested = None   # (2026-12-11) a robots.txt rule's rest is no refusal of robots.txt itself
                if rested:   # (review of #57) a robots.txt redirect to a host resting from a refusal is not sent
                    return False, f"robots.txt redirect to a resting host ({rested[0]})"
                async with net_slot(client, robots_url, deadline) as slot:
                    if not slot:     # our own queue for its shared host, not the site's answer: nothing is cached
                        return False, NET_BUSY_WHY
                    left = max(0.3, deadline - time.monotonic())
                    wait = max(HOST_TIMEOUT_S, timeout_s or 0.0)
                    t = min(wait, left) if timeout_s else min(HOST_TIMEOUT_S, left)
                    async with client.stream("GET", robots_url, follow_redirects=False,
                                             timeout=httpx.Timeout(t, connect=min(t, 3.0)) if timeout_s else _timeout(t)) as r:
                        note_status(robots_url, r.status_code)
                        body, end = bytearray(), time.monotonic() + t
                        if r.status_code == 200:  # at most MAX_ROBOTS_BYTES + 1 read, within the timeout overall
                            async for chunk in r.aiter_bytes():
                                body += chunk
                                if len(body) > MAX_ROBOTS_BYTES:
                                    break
                                if time.monotonic() > end:
                                    raise httpx.ReadTimeout("robots.txt body too slow")
                if r.status_code not in (301, 302, 303, 307, 308) or not r.headers.get("location"):
                    break
                robots_url = urljoin(robots_url, r.headers["location"])
            else:
                why = "robots.txt: too many redirects"
                CACHE.robots[h] = (time.time(), "fail:" + why)
                return False, why
            if vercel_challenge(r.headers):      # (a wall, not a rate limit and not "no file": verify._get rests the host)
                why = f"robots.txt: {VERCEL_WHY}"
                CACHE.robots[h] = (time.time(), "fail:" + why)
                return False, why
            if r.status_code == 200:
                # parsed whatever its content type: an HTML soft-404 holds no records and allows everything, while a
                # real robots.txt mislabelled text/html is still obeyed (2026-11-19: it used to be read as "allow").
                # Over MAX_ROBOTS_BYTES: too_big, every page refused (cached like a parsed file).
                rp = Robots()
                rp.parse(bytes(body).decode("utf-8", "replace").splitlines())
                if rp.names_us(UA) and not rp.too_big and not rp.can_fetch(UA, f"{p.scheme}://{p.netloc}/"):
                    # (2026-12-11, docs/CRAWL-RULES.md "Stop means stop") a group naming us that refuses the site's
                    # root is an opt-out: recorded permanently, whatever the file says later
                    crawl_rules.record_opt_out(h, "robots.txt", f"{robots_url}: a group naming our token refuses /")
            elif 400 <= r.status_code < 500 and r.status_code != 429:
                rp = "allow"  # no robots.txt: everything is allowed (RFC 9309 2.3.1.3)
            else:  # 5xx, and 429 (a rate limit is "not now", not "no file"): do not crawl (RFC 9309 2.3.1.4)
                why = f"robots.txt HTTP {r.status_code}"
                if r.headers.get("sg-captcha"):   # (2026-12-11, record only) SiteGround's anti-bot wall answers 202
                    why += f" ({SG_CHALLENGE_WHY})"
                if is_throttle(r.status_code, r.headers):
                    # (2026-12-06, "A throttle is not a refusal") a rate limit on robots.txt rests the host for its
                    # Retry-After / backoff, never on the refusal ladder (it climbed it from review of #35 to now)
                    why += f" ({THROTTLE_WHY})"
                    throttle(robots_url, r.status_code, why, retry_after_s(r.headers.get("retry-after")))
                CACHE.robots[h] = (time.time(), "fail:" + why)
                return False, why
        except Exception as e:  # noqa: BLE001 - unreachable robots.txt: don't crawl this time
            why = f"robots.txt unreachable ({type(e).__name__})"
            with contextlib.suppress(Exception):     # (record only: atlas/fetch_cause.py)
                if len(ROBOTS_NET) >= CAUSE_MAX:
                    ROBOTS_NET.clear()
                ROBOTS_NET[h] = net_error_kind(e)
            CACHE.robots[h] = (time.time(), "fail:" + why)
            return False, why
        CACHE.robots[h] = (time.time(), rp)
    if rp == "allow":
        return True, None
    ok = rp.can_fetch(UA, url)
    return ok, None if ok else "disallowed by robots.txt" + (" (over the size or rule cap)" if rp.too_big else "")


# (2026-12-11) a page read under the robots.txt exception, kept in memory (<= CACHE_TTL_S, like CACHE) so the other
# callers of this process in the same job (the site check, then the sweep, then the menu read) get it without a
# second request: the exception allows one read a day per page, and every caller passes cache=False
_OVERRIDE_PAGES: dict = {}


def override_keep(urls, page) -> None:
    now = time.time()
    with _CACHE_LOCK:
        if len(_OVERRIDE_PAGES) > 2000:
            for k in [k for k, v in _OVERRIDE_PAGES.items() if now - v.fetched_at > CACHE_TTL_S]:
                _OVERRIDE_PAGES.pop(k, None)
        for u in urls:
            if u:
                _OVERRIDE_PAGES[u] = page


def override_kept(url: str):
    p = _OVERRIDE_PAGES.get(url)
    return p if p is not None and time.time() - p.fetched_at <= CACHE_TTL_S else None


def robots_override(url: str) -> str | None:
    """(2026-12-11, docs/CRAWL-RULES.md rule 4, owner-approved) The robots.txt exception for a venue's own domain:
    the rule refusing `url` ("Disallow: /x") when the exception covers it, else None. Covered only when the host's
    robots.txt was read and parsed (cached by _robots_check; a robots.txt that failed or is over the size or rule cap
    is never overridden), no group in it names our token, the refusing rule is the `*` group's, the host is not a
    third-party platform (crawl_rules.third_party) and the page is the home page or a menu / specials / happy-hour /
    events page (crawl_rules.override_page). The caller enforces once a day per page (crawl_rules.override_due) and
    logs the read (crawl_rules.log_override); Crawl-delay still paces it (turn()). (2026-12-14) Off unless
    ATLAS_ROBOTS_OVERRIDE is on (crawl_rules.override_on): by default robots.txt is obeyed as written."""
    if not crawl_rules.override_on() or not crawl_rules.log_path():
        return None
    hit = CACHE.robots.get(host_of(url))
    rp = hit[1] if hit else None
    if not isinstance(rp, Robots) or rp.too_big or rp.names_us(UA) or not getattr(rp, "_groups", None):
        return None
    if blocked(url) or crawl_rules.third_party(url) or not crawl_rules.override_page(url):
        return None
    return rp.disallow_rule(UA, url)


def run(coro):
    """Run a coroutine from sync code, whether or not this thread already has an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result()
