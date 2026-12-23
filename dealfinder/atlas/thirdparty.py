"""One path for direct third-party API and data calls (docs/DECISIONS.md 2026-11-27 "One path for third-party API
calls" and "Review of #80"). Pages a stored row or registry entry cites go through the page fetcher (watch.fetch ->
verify._get -> livefetch); everything else this code asks of a public service goes through request() here: Nominatim
(venues._nominatim: typed places only, never a ZIP), the Overpass mirrors (venues._overpass_request), the Census place
file (onboard.census_file) and ZCTA gazetteer (zcta.zcta_file, a one-time seed download), the NYC / NY Socrata APIs (layers._get_json), and the Overture CLI run by `uvx` (layers, run()).

Every call:
- refuses at once inside a store-only job (netguard.active(): NetworkForbidden, before any bookkeeping is written);
- (review of #80) is refused when the host's usage policy does not allow its purpose (POLICY: Nominatim is asked only
  for a place a person typed in an ask, "geocode-typed"; its policy forbids systematic queries "including reverse
  queries in a grid" and periodic bulk use, so no area label, street address or batch job asks it). (2026-11-27)
  The owner set Nominatim to "api-client" in ROBOTS, so typed places are now asked (see the table's comment);
- is skipped when its host refused us earlier in this run (_STOPPED) or is resting on the refusal ladder shared with
  the page fetcher (livefetch.resting: 72 h, then 30 days, then do not ask, in every process of ours);
- is skipped once this run has sent RUN_CAP lookups to a capped host (Nominatim: 50, ATLAS_NOMINATIM_RUN_CAP; 0 in a
  replay: ATLAS_REPLAY=1, or by default a process on a DB copy, see run_cap), so the caller uses its offline
  fallback; a "run" is one process (a morning job, a CLI job), and a long-lived server starts a new count every
  RUN_WINDOW_S;
- (review of #82) is skipped, the same way, past a host's ceilings across every process and restart (CEILING:
  Nominatim at most 10 lookups in any 60 s and 50 in any 24 h, counted from the request log, ATLAS_NOMINATIM_PER_MIN /
  _PER_DAY), so a loop of asks against the live server (an agent replaying a panel over HTTP) cannot burst through;
- consults the host's robots.txt as the owner's table ROBOTS says (default "honour": read once a day per host per
  process through this same path and obeyed; a 4xx other than a refusal allows, as RFC 9309 says; a 401/403/429/451
  is a refusal; a 5xx or no answer stops the host for STOP_RETRY_S);
- waits for its host's turn under a rate limit shared by every process of ours on this machine (the `pace` table of
  the small SQLite file beside the shared rest file; GAP_S per host; Nominatim never under 1 s), never longer than the
  caller's max_wait_s (ask-time callers pass one: Busy, nothing sent); a locked or missing file costs at most a few
  short SQLite timeouts, then this process paces alone;
- on 401/403/451, or a 429 / an error answer carrying Retry-After from a host not in SLOW_DOWN_429, stops that host
  and records a rest on the refusal ladder (livefetch.rest), never retried or worked around;
- (review of #80) on a 429, or an error answer carrying Retry-After, from a host in SLOW_DOWN_429 (the Overpass
  mirrors, whose docs name 429 as the "your slots are busy" answer): pauses that host for max(Retry-After,
  SLOW_PAUSE_S) across our processes and raises SlowDown (not retried in that request); the SLOW_MAX_PER_RUN-th such
  answer in one run is a refusal (stop + ladder rest);
- writes one row to the request log (`request_log`: time, run, host, purpose, status; never a URL, query, coordinate
  or answer), so a morning's counts per host can be reported (`python -m dealfinder.atlas.thirdparty --since <ISO>`).

User-Agent: the app identifier, plus the contact in the optional environment variable ATLAS_CONTACT when the owner
sets it (never committed, never defaulted). Callers degrade on Unavailable (an OSError): the offline label, no
geocode, the cached file. Tests replace TRANSPORT; nothing here fetches in a test.
"""
from __future__ import annotations

import email.utils
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from .. import livefetch as lf
from .. import webbotauth
from . import netguard

APP_UA = webbotauth.user_agent("dealfinder-atlas/0.1 (Deals API; looks up public map and place data)")
ROBOTS_TOKEN = "dealfinder-atlas"             # the product token robots.txt groups are matched on

NOMINATIM_HOST = "nominatim.openstreetmap.org"
# (2026-12-15) the AWS Open Data copy of the OSM planet (registry entry osm-pds,
# https://registry.opendata.aws/osm/): a public bucket, read anonymously over HTTPS, never with AWS credentials
OSM_PDS_HOST = "osm-pds.s3.amazonaws.com"
OVERPASS_HOSTS = ("overpass-api.de", "overpass.private.coffee", "maps.mail.ru")
# seconds between two requests to a host, across every process of ours on this machine. Nominatim's policy: an
# absolute maximum of 1 request a second (1.1 s leaves a margin; NOMINATIM_MIN_GAP_S is the floor no edit goes under).
# The others publish no per-second figure we rely on: one at a time with a pause, and the Overpass mirrors also keep
# their own per-process slot limits (venues.MAX_PER_MIRROR).
GAP_S = {NOMINATIM_HOST: 1.1,
         "overpass-api.de": 2.0, "overpass.private.coffee": 2.0, "maps.mail.ru": 2.0,
         "www2.census.gov": 5.0, "data.cityofnewyork.us": 1.0, "data.ny.gov": 1.0, "overture": 5.0,
         "download.geofabrik.de": 5.0,     # (2026-12-15) "honour": robots.txt disallows the PBFs, so nothing is sent
         OSM_PDS_HOST: 2.0}               # (2026-12-15) the weekly OSM planet (atlas/osm_extract.py): a few a week
DEFAULT_GAP_S = 2.0
NOMINATIM_MIN_GAP_S = 1.0
# (review of #80) interactive use only: 50 typed-place searches per run (a process; a server: per 24 h) is far above
# one person's asks and far below anything systematic
RUN_CAP_DEFAULT = {NOMINATIM_HOST: 50}
RUN_WINDOW_S = 86400.0
# (review of #82) the burst guard: (per 60 s, per 24 h) lookups sent to the host by every process of ours together,
# counted from the request log (plus this process's own count when the log is off), so a restart or a second process
# does not reset it. The run cap above alone let a server answer 50 typed places in under a minute and 50 more after
# a restart. 10 a minute is more than a person types; beyond it the ask uses the offline gazetteer.
CEILING = {NOMINATIM_HOST: (10, 50)}
LOG_KEEP_DAYS = 90
ROBOTS_TTL_S = 86400.0
ROBOTS_TIMEOUT_S = 15.0
STOP_RETRY_S = 600.0              # a robots.txt that answered 5xx or not at all: the host is asked again after this
MAX_BODY = 50_000_000
DB_TIMEOUT_S = 2.0                # SQLite busy timeout on the shared file (pace); never the 30 s a stall would cost
LOG_DB_TIMEOUT_S = 0.5            # ... for one request-log row (a lost row is better than a stalled caller)

# ---- (review of #80) robots.txt per host: THE OWNER'S DECISION, one entry per host; nothing in the code flips it ----
# "honour"     robots.txt is read (through this path, once a day per process) and obeyed for our token; a disallowed
#              path is never asked (request log: not-sent:robots) and the caller falls back.
# "api-client" robots.txt is not consulted for this host. Only the owner sets it, after deciding that this program
#              calling the host's documented API endpoint, under that host's usage policy, is not the crawling a
#              robots.txt addresses. POLICY, the pace, the cap, the refusal ladder and the log still apply.
# Facts read 2026-11-27 (primary pages, recorded with URLs in docs/DECISIONS.md "Review of #80"):
#   https://nominatim.openstreetmap.org/robots.txt: `User-agent: *` disallows /search /search.php /reverse
#     /reverse.php /lookup /details /status (only ia_archiver is allowed). With "honour", Nominatim is never asked and
#     a typed place is found in the offline gazetteer only.
#   https://overpass-api.de/robots.txt disallows /api/ (the query endpoint) for all agents. With "honour", the main
#     instance is never asked. overpass.private.coffee and maps.mail.ru: their robots.txt is read at run time (not
#     read in the review: no network there); where they disallow too, map tiles come from the local OSM extract only.
#   www2.census.gov/robots.txt (read 2026-11-20): nothing disallowed under /geo/ for generic agents.
# (2026-11-27) Nominatim is "api-client": this program asking Nominatim's documented /search endpoint for a place a
#   person typed in an ask, under the usage policy, is interactive API use and not the crawling its robots.txt
#   addresses. Only that purpose is sent (POLICY, unchanged); at most 1 request a second across our processes; every
#   answer cached (venues meta geo3:); at most 50 a run (RUN_CAP_DEFAULT) and none from a replay or a DB copy
#   (run_cap); never from a scheduled, looped or batch job (POLICY refuses every other purpose; the scheduled scripts
#   also export ATLAS_NOMINATIM_RUN_CAP=0); the app's own User-Agent; a 403 / 429 rests the host on the refusal
#   ladder (never retried). docs/DECISIONS.md "Nominatim for typed places (owner's decision)". The Overpass entries
#   stay "honour" (the owner chose a monthly rebuild of the local extract instead).
# (2026-12-15) download.geofabrik.de is "honour" again (it was "api-client" for the US PBF and its .md5 from 2026-11-27).
#   https://download.geofabrik.de/robots.txt (read 2026-12-15) says `User-agent: *` / `Disallow: *.osm.pbf` /
#   `Disallow: *.md5` (also *.osm.bz2, *.osc.gz, *.shp.zip, state.txt, *updates*). We now obey it: the weekly extract
#   reads the OSM planet from osm-pds (OSM_PDS_HOST, "honour": its robots.txt answers 404, so nothing is disallowed)
#   and cuts the US out locally. A Geofabrik file fetched by a person can still be built with `--pbf FILE`.
#   docs/DECISIONS.md "2026-12-15: Crawl compliance: osm-pds, Nominatim, chain terms".
ROBOTS = {NOMINATIM_HOST: "api-client",
          "overpass-api.de": "honour", "overpass.private.coffee": "honour", "maps.mail.ru": "honour",
          "www2.census.gov": "honour", "data.cityofnewyork.us": "honour", "data.ny.gov": "honour",
          "download.geofabrik.de": "honour", OSM_PDS_HOST: "honour"}
ROBOTS_DEFAULT = "honour"
# (2026-11-27) An "api-client" entry may be scoped: it then covers only these purposes AND these paths; any other call
# to the host is "honour" (robots.txt read and obeyed). (2026-12-15) No entry is scoped now: Geofabrik's was removed
# with its exemption.
ROBOTS_SCOPE: dict[str, tuple] = {}
# (2026-11-27) Hosts where a refused connection (ECONNREFUSED: the server or its firewall turning us away) is a
# refusal like a 403: the host stops for the run and rests on the ladder, nothing retries. Elsewhere it stays a plain
# network error.
REST_ON_CONNECTION_REFUSED = {"download.geofabrik.de", OSM_PDS_HOST}

# ---- (review of #80) what a host may be asked for at all, whatever ROBOTS says. Nominatim's usage policy
# (https://operations.osmfoundation.org/policies/nominatim/, read 2026-11-27): an absolute maximum of 1 request a
# second, an identifying User-Agent, results cached; "systematic queries" are unacceptable, which "includes reverse
# queries in a grid"; periodic requests from apps count as bulk geocoding and are strongly discouraged. So the only
# purpose sent is a place a person typed in an ask; an area label, a venue's street address, anything a batch job
# wants, is refused here (NotAllowed, request log not-sent:policy).
POLICY = {NOMINATIM_HOST: {"geocode-typed"},
          "download.geofabrik.de": {"osm-extract"},   # (2026-11-27) the extract job only; robots.txt now decides
          OSM_PDS_HOST: {"osm-extract"}}              # (2026-12-15) the weekly planet download only
# Hosts whose own docs name 429 as their rate-limit answer ("your per-IP slots are busy"), so a 429 is a slow-down,
# not a refusal: https://dev.overpass-api.de/overpass-doc/en/preface/commons.html (read 2026-11-27): "Requests that
# are denied due to the rate limit are answered with the HTTP status code 429". The OSM wiki's instance table asks
# for a 30 s pause after a 429 (venues.py module doc).
SLOW_DOWN_429 = set(OVERPASS_HOSTS)
SLOW_PAUSE_S = 30.0
SLOW_MAX_PER_RUN = 2              # the second slow-down answer from one host in one run is a refusal


class Unavailable(OSError):
    """The call was not made, or did not succeed: the caller uses its offline fallback."""


class Busy(Unavailable):
    """The host's next turn is later than the caller is willing to wait (nothing was sent)."""


class Refused(Unavailable):
    """The host refused us (now, earlier in this run, or within its ladder rest)."""


class Capped(Unavailable):
    """This run has sent its cap of lookups to the host."""


class RobotsDisallow(Unavailable):
    """The host's robots.txt disallows this path for our agent."""


class NotAllowed(Unavailable):
    """The host's usage policy does not allow this purpose (POLICY): nothing was sent."""


class SlowDown(Unavailable):
    """The host asked us to slow down (SLOW_DOWN_429): it is paused for a while; this request is not retried."""


class HTTPStatus(Unavailable):
    def __init__(self, status: int, msg: str = ""):
        super().__init__(msg or f"HTTP {status}")
        self.status = status


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""


def user_agent() -> str:
    """The app identifier; with ATLAS_CONTACT set, the contact appended (control characters and brackets removed)."""
    c = re.sub(r"[\x00-\x1f\x7f()]+", " ", os.environ.get("ATLAS_CONTACT") or "").strip()[:120]
    return f"{APP_UA[:-1]}; contact: {c})" if c else APP_UA


def replay() -> bool:
    """(2026-11-27, owner's decision on Nominatim) This process replays or evaluates asks, not a person typing them:
    ATLAS_REPLAY=1, or its store is a copy (DEALFINDER_ATLAS_DB set to a file other than the repo's data/atlas.db;
    every panel, eval and A/B runner works on a copy, the live server and the CLI on the default). A replay must not
    loop typed places through Nominatim (its policy: no systematic or bulk queries)."""
    if (os.environ.get("ATLAS_REPLAY") or "").strip().lower() in ("1", "true", "yes"):
        return True
    # (review of #82) the store this process actually uses (store.DB: a runner or test may set it in code, not only
    # through the variable), else the variable; a copy is any file other than the repo's data/atlas.db (symlinks
    # resolved: the repo may be reached through another path too)
    p = (os.environ.get("DEALFINDER_ATLAS_DB") or "").strip()
    try:
        import sys as _sys
        st = _sys.modules.get(__package__ + ".store")
        if st is not None and getattr(st, "DB", None):
            p = str(st.DB)
    except Exception:  # noqa: BLE001
        pass
    if not p:
        return False
    live = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "atlas.db")
    try:
        return os.path.realpath(p) != os.path.realpath(live)
    except (OSError, ValueError):
        return True


def ceiling(host: str) -> tuple[int, int] | None:
    """(review of #82) (most lookups in any 60 s, most in any 24 h) for host across our processes, None: none."""
    if host not in CEILING:
        return None
    m, d = CEILING[host]

    def env(k: str, dflt: int) -> int:
        try:
            return max(0, int(os.environ.get(k) or dflt))
        except ValueError:
            return dflt
    return env("ATLAS_NOMINATIM_PER_MIN", m), env("ATLAS_NOMINATIM_PER_DAY", d)


def sent_within(host: str, seconds: float) -> int:
    """Lookups sent to host in the last `seconds` by every process of ours (the request log: rows with an HTTP status
    or a network error, robots.txt reads left out), and never fewer than this process's own count. Reads only."""
    now = time.time()
    with _LOCK:
        mine = sum(1 for t in _TIMES.get(host, ()) if now - t < seconds)
    n = 0
    con = _connect(LOG_DB_TIMEOUT_S)
    if con is not None:
        try:
            since = datetime.fromtimestamp(now - seconds, timezone.utc).isoformat(timespec="seconds")
            n = con.execute("SELECT COUNT(*) FROM request_log WHERE host=? AND at>=? AND purpose<>'robots.txt' AND "
                            "status NOT LIKE 'not-sent:%'", (host, since)).fetchone()[0]
        except sqlite3.Error:
            n = 0
        finally:
            con.close()
    return max(mine, int(n or 0))


def run_cap(host: str) -> int | None:
    """The most lookups this run may send to host (None: no cap). Nominatim: RUN_CAP_DEFAULT (50), or
    ATLAS_NOMINATIM_RUN_CAP; 0 under ATLAS_REPLAY=1 whatever that says, and 0 by default in a process on a DB copy
    (replay(): set ATLAS_NOMINATIM_RUN_CAP explicitly to allow a bounded test there)."""
    if host == NOMINATIM_HOST:
        if (os.environ.get("ATLAS_REPLAY") or "").strip().lower() in ("1", "true", "yes"):
            return 0
        v = os.environ.get("ATLAS_NOMINATIM_RUN_CAP")
        if not (v or "").strip():
            return 0 if replay() else RUN_CAP_DEFAULT[host]
        try:
            return max(0, int(v))
        except ValueError:
            return 0 if replay() else RUN_CAP_DEFAULT[host]
    return RUN_CAP_DEFAULT.get(host)


def robots_mode(host: str, url: str | None = None, purpose: str | None = None) -> str:
    """"honour" or "api-client" for the host (ROBOTS, the owner's table); anything unknown reads as "honour". A scoped
    entry (ROBOTS_SCOPE) is "api-client" only for its purposes and paths (url and purpose both given and in scope)."""
    m = ROBOTS.get(host, ROBOTS_DEFAULT)
    m = m if m in ("honour", "api-client") else "honour"
    if m == "api-client" and host in ROBOTS_SCOPE:
        purposes, paths = ROBOTS_SCOPE[host]
        try:
            p = urlparse(url or "")
            extra = p.username or p.password or p.port      # (review of #85) .port raises on a malformed one
        except ValueError:
            return "honour"
        # (review of #85) the raw URL must be the plain file: no query, fragment, params or escapes at all
        if (purpose not in purposes or any(c in (url or "") for c in "?#;%\\") or extra
                or (p.hostname or "").lower() != host or not paths.fullmatch(p.path or "")):
            return "honour"
    return m


def _connection_refused(e: BaseException) -> bool:
    """A refused connection, bare or wrapped by urllib (URLError.reason)."""
    for _ in range(4):
        if isinstance(e, ConnectionRefusedError):
            return True
        nxt = getattr(e, "reason", None)
        e = nxt if isinstance(nxt, BaseException) else (e.__cause__ or e.__context__)
        if e is None:
            return False
    return False


def _gap(host: str) -> float:
    g = GAP_S.get(host, DEFAULT_GAP_S)
    return max(g, NOMINATIM_MIN_GAP_S) if host == NOMINATIM_HOST else g


def _urllib_transport(method: str, url: str, data: bytes | None, headers: dict, timeout: float, sink=None):
    """(status, headers, body) of one request. An HTTP error answer is returned, not raised; a network error raises."""
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if sink is not None:
                shutil.copyfileobj(r, sink)
                return r.status, dict(r.headers.items()), b""
            return r.status, dict(r.headers.items()), r.read(MAX_BODY)
    except urllib.error.HTTPError as e:
        return e.code, dict((e.headers or {}).items()), b""


TRANSPORT = _urllib_transport          # tests replace this; it is the only place a socket is opened

_LOCK = threading.RLock()
_STOPPED: dict[str, tuple] = {}        # host -> (why it is not asked, until: time.time())
_SENT: dict[str, list] = {}            # host -> [window start, lookups sent] (the per-run cap)
_NEXT: dict[str, float] = {}           # host -> time.time() of its next turn, this process (fallback without the file)
_ROBOTS: dict[str, tuple] = {}         # host -> (time read, Robots parser or None for "no rules")
_SLOW: dict[str, list] = {}            # host -> times of its slow-down answers in this run (SLOW_DOWN_429)
_TIMES: dict[str, list] = {}           # host -> time.time() of each lookup this process sent (CEILING), last 24 h
RUN_ID = f"{os.getpid()}-{int(time.time())}"
_PRUNED = [False]


def new_run() -> None:
    """Forget this process's stops, cap counts, slow-downs and robots.txt (tests; a job that starts a fresh run)."""
    global RUN_ID
    with _LOCK:
        _STOPPED.clear()
        _SENT.clear()
        _NEXT.clear()
        _ROBOTS.clear()
        _SLOW.clear()
        _TIMES.clear()
        _DB_DOWN.update(path=None, until=0.0)
        RUN_ID = f"{os.getpid()}-{int(time.time() * 1000)}"


# ---- the shared file: pace (cross-process rate limit) and request_log -------------------------------------------
def db_path() -> str | None:
    """ATLAS_THIRD_PARTY_DB, else third_party.db beside the shared rest file (by default ~/Library/Application Support/
    deals-api-data/, outside the repo; a test that points ATLAS_REST_FILE at a temporary folder gets its own); None
    ("off", or the rest file off): this process paces and logs alone."""
    p = os.environ.get("ATLAS_THIRD_PARTY_DB")
    if p is not None:
        return None if p.strip().lower() in ("", "off", "0", "none") else p
    rf = lf.rest_file()
    return os.path.join(os.path.dirname(rf) or ".", "third_party.db") if rf else None


_READY: set = set()                    # paths whose schema this process has made sure of
_DB_DOWN = {"path": None, "until": 0.0}   # (review of #80) a file that was locked or unusable: not tried until then
DB_DOWN_S = 60.0


def _db_down(p: str | None = None) -> None:
    _DB_DOWN.update(path=p or db_path(), until=time.time() + DB_DOWN_S)


def _connect(timeout: float = DB_TIMEOUT_S) -> sqlite3.Connection | None:
    """The shared file, or None when it is off or was found locked / unusable in the last DB_DOWN_S (the caller
    then paces and logs alone: one bounded wait per DB_DOWN_S, never one per call)."""
    p = db_path()
    if not p or (_DB_DOWN["path"] == p and time.time() < _DB_DOWN["until"]):
        return None
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        con = sqlite3.connect(p, timeout=max(0.05, timeout), isolation_level=None)
    except (OSError, sqlite3.Error):
        _db_down(p)
        return None
    if p in _READY:
        return con
    try:
        try:
            con.execute("PRAGMA journal_mode=WAL")    # (another process switching it at the same moment: "locked")
        except sqlite3.OperationalError:
            pass
        con.execute("CREATE TABLE IF NOT EXISTS pace (host TEXT PRIMARY KEY, next_at REAL)")
        con.execute("CREATE TABLE IF NOT EXISTS request_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, run TEXT, "
                    "host TEXT, purpose TEXT, status TEXT, ms INTEGER)")
        con.execute("CREATE INDEX IF NOT EXISTS request_log_at ON request_log(at)")
    except Exception:
        con.close()
        _db_down(p)
        return None
    _READY.add(p)
    return con


def _log(host: str, purpose: str, status, ms: int | None = None) -> None:
    """One request_log row. Never raises and never waits more than LOG_DB_TIMEOUT_S on a locked file."""
    try:
        con = _connect(LOG_DB_TIMEOUT_S)
        if con is None:
            return
        try:
            now = datetime.now(timezone.utc)
            con.execute("INSERT INTO request_log (at, run, host, purpose, status, ms) VALUES (?,?,?,?,?,?)",
                        (now.isoformat(timespec="seconds"), RUN_ID, host, str(purpose)[:60], str(status)[:40], ms))
            if not _PRUNED[0]:
                _PRUNED[0] = True
                con.execute("DELETE FROM request_log WHERE at < ?",
                            ((now - timedelta(days=LOG_KEEP_DAYS)).isoformat(timespec="seconds"),))
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass


def _reserve(host: str, max_wait_s: float | None) -> None:
    """Take the host's next turn (its gap after the previous one, across processes) and sleep until it; Busy, without
    taking it, when it is more than max_wait_s away. The shared file gets one try with a short busy timeout
    (DB_TIMEOUT_S, or a third of max_wait_s when smaller: our own transactions on it last milliseconds, so a longer
    lock is something wrong); when it is locked or unusable, this process's own pace, and the file is left alone for
    DB_DOWN_S (_connect). No lock is held while sleeping."""
    gap = _gap(host)
    db_to = DB_TIMEOUT_S if max_wait_s is None else max(0.05, min(DB_TIMEOUT_S, max_wait_s / 3))
    with _LOCK:
        at = None
        now = time.time()
        con = _connect(db_to)
        if con is not None:
            try:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT next_at FROM pace WHERE host=?", (host,)).fetchone()
                at = max(now, float(row[0]) if row else 0.0, _NEXT.get(host, 0.0))
                if max_wait_s is not None and at - now > max_wait_s:
                    con.execute("ROLLBACK")
                    raise Busy(f"{host}: next turn in {at - now:.1f}s")
                con.execute("INSERT OR REPLACE INTO pace (host, next_at) VALUES (?,?)", (host, at + gap))
                con.execute("COMMIT")
            except sqlite3.Error:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                at = None
                _db_down()
            finally:
                con.close()
        now = time.time()
        if at is None:                       # no shared file: this process's own pace
            at = max(now, _NEXT.get(host, 0.0))
            if max_wait_s is not None and at - now > max_wait_s:
                raise Busy(f"{host}: next turn in {at - now:.1f}s")
        _NEXT[host] = at + gap
    if at > now:
        time.sleep(at - now)
    for _ in range(20):
        wait = _start(host, gap, db_to)
        if wait <= 0:
            return
        time.sleep(wait)


def _start(host: str, gap: float, db_to: float) -> float:
    """Just before sending: 0.0 and the start recorded when the host's last request STARTED at least `gap` ago, else
    the seconds still to wait. (2026-12-21) A turn is booked, then slept until; on a busy Mac a late wake put a request
    right before the next booked one (0.15 s apart for a 0.3 s gap)."""
    key = "started " + host
    with _LOCK:
        now, last = time.time(), _NEXT.get(key, 0.0)
        con = _connect(db_to)
        try:
            if con is not None:
                con.execute("BEGIN IMMEDIATE")
                now = time.time()
                row = con.execute("SELECT next_at FROM pace WHERE host=?", (key,)).fetchone()
                last = max(last, float(row[0]) if row else 0.0)
            wait = last + gap - now if last <= now else gap      # (a clock set back never blocks for longer than a gap)
            if wait > 0:
                if con is not None:
                    con.execute("ROLLBACK")
                return wait
            if con is not None:
                con.execute("INSERT OR REPLACE INTO pace (host, next_at) VALUES (?,?)", (key, now))
                con.execute("UPDATE pace SET next_at=MAX(next_at, ?) WHERE host=?", (now + gap, host))
                con.execute("COMMIT")
        except sqlite3.Error:
            _db_down()
        finally:
            if con is not None:
                con.close()
        _NEXT[key] = now
        _NEXT[host] = max(_NEXT.get(host, 0.0), now + gap)
    return 0.0


def _pause(host: str, seconds: float) -> None:
    """Push the host's next turn at least `seconds` from now, here and in the shared file (a slow-down answer)."""
    until = time.time() + seconds
    with _LOCK:
        _NEXT[host] = max(_NEXT.get(host, 0.0), until)
        try:
            con = _connect()
            if con is not None:
                try:
                    con.execute("BEGIN IMMEDIATE")
                    row = con.execute("SELECT next_at FROM pace WHERE host=?", (host,)).fetchone()
                    con.execute("INSERT OR REPLACE INTO pace (host, next_at) VALUES (?,?)",
                                (host, max(until, float(row[0]) if row else 0.0)))
                    con.execute("COMMIT")
                finally:
                    con.close()
        except Exception:  # noqa: BLE001 - this process's pause holds
            pass


def _retry_after_s(v: str | None) -> float:
    """A Retry-After value (seconds or an HTTP date) in seconds; 0 when absent or unreadable."""
    if not v:
        return 0.0
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time())
        except (TypeError, ValueError):
            return 0.0


def _stop(host: str, url: str, status: int, why: str, retry_after: str | None = None) -> None:
    """The host refused us: not asked again in this run (a server: in this RUN_WINDOW_S; the ladder rest is longer),
    and rested on the shared refusal ladder."""
    with _LOCK:
        _STOPPED[host] = (f"{why} ({status})", time.time() + RUN_WINDOW_S)
    try:
        lf.rest(url, status, why, seconds=lf.retry_after(retry_after) if retry_after else 0.0, kind="api")
    except Exception:  # noqa: BLE001 - the in-run stop holds whatever happens to the file
        pass


def _header(headers: dict, name: str) -> str | None:
    for k, v in (headers or {}).items():
        if str(k).lower() == name:
            return v
    return None


def _stopped_why(host: str) -> str | None:
    with _LOCK:
        hit = _STOPPED.get(host)
        if hit and time.time() >= hit[1]:
            _STOPPED.pop(host, None)
            hit = None
    return hit[0] if hit else None


def _gate(host: str, url: str, purpose: str) -> None:
    """Raise (and log) when a call to host must not be sent now: store-only job, policy, stopped, resting, capped."""
    if netguard.active():
        raise netguard.NetworkForbidden(f"{host} ({purpose}) inside the store-only job `{netguard.active()}`")
    from dealfinder import crawl_rules     # (2026-12-11, docs/CRAWL-RULES.md) Meta and permanent opt-outs: never sent
    if crawl_rules.meta_host(host) or crawl_rules.opted_out(host):
        why = crawl_rules.META_WHY if crawl_rules.meta_host(host) else crawl_rules.OPT_OUT_WHY
        _log(host, purpose, "not-sent:policy")
        raise NotAllowed(f"{host}: {why}")
    allowed = POLICY.get(host)
    if allowed is not None and purpose not in allowed:
        _log(host, purpose, "not-sent:policy")
        raise NotAllowed(f"{host}: its usage policy does not allow `{purpose}` (only {sorted(allowed)})")
    why = _stopped_why(host)
    if why:
        _log(host, purpose, "not-sent:stopped")
        raise Refused(f"{host} is not asked again in this run: {why}")
    rested = lf.resting(url)
    if rested:
        _log(host, purpose, "not-sent:resting")
        raise Refused(f"{host} is resting from a refusal ({rested[0]}: {rested[1]})")
    cap = run_cap(host)
    if cap is not None:
        with _LOCK:
            w = _SENT.get(host)
            if not w or time.time() - w[0] > RUN_WINDOW_S:
                w = _SENT[host] = [time.time(), 0]
            over = w[1] >= cap
        if over:
            _log(host, purpose, "not-sent:cap")
            raise Capped(f"{host}: this run's cap of {cap} lookups is spent")
    lim = ceiling(host)
    if lim is not None:
        for (most, seconds, tag) in ((lim[0], 60.0, "minute"), (lim[1], 86400.0, "day")):
            if sent_within(host, seconds) >= most:
                _log(host, purpose, f"not-sent:{tag}")
                raise Capped(f"{host}: at most {most} lookups a {tag} across our processes; this one is not sent")


def _count(host: str) -> None:
    if run_cap(host) is not None:
        with _LOCK:
            w = _SENT.setdefault(host, [time.time(), 0])
            w[1] += 1
    if host in CEILING:
        now = time.time()
        with _LOCK:
            ts = [t for t in _TIMES.get(host, ()) if now - t < 86400.0]
            ts.append(now)
            _TIMES[host] = ts


def _send(method: str, url: str, host: str, purpose: str, data, headers: dict, timeout: float, sink=None) -> Response:
    t0 = time.monotonic()
    try:
        status, hdrs, body = TRANSPORT(method, url, data, {**(headers or {}), "User-Agent": user_agent()}, timeout, sink)
    except netguard.NetworkForbidden:
        raise
    except Exception as e:  # noqa: BLE001 - a network error: no answer, no rest
        _log(host, purpose, f"error:{type(e).__name__}", int((time.monotonic() - t0) * 1000))
        if host in REST_ON_CONNECTION_REFUSED and _connection_refused(e):
            _stop(host, url, 0, f"{purpose}: connection refused")
            raise Refused(f"{host} refused the connection: not asked again (ladder rest recorded)") from None
        raise Unavailable(f"{host}: {type(e).__name__}: {e}"[:160]) from None
    _log(host, purpose, int(status), int((time.monotonic() - t0) * 1000))
    return Response(int(status), dict(hdrs or {}), body or b"")


def _refusal(r: Response) -> bool:
    return r.status in lf.REFUSED or (r.status >= 400 and bool(_header(r.headers, "retry-after")))


def _answer_refusal(host: str, url: str, r: Response, why: str) -> None:
    """Act on a refusal-class answer (see _refusal) and raise: a slow-down pause, or a stop with a ladder rest."""
    ra = _header(r.headers, "retry-after")
    if host in SLOW_DOWN_429 and r.status not in (401, 403, 451):
        with _LOCK:
            n = len(_SLOW.setdefault(host, [])) + 1
            _SLOW[host].append(time.time())
        if n < SLOW_MAX_PER_RUN:
            pause = max(SLOW_PAUSE_S, _retry_after_s(ra))
            _pause(host, pause)
            raise SlowDown(f"{host} answered {r.status} (slow down): paused {pause:.0f}s, not retried now")
        why = f"{why}: slow-down answer {n} in this run"
    _stop(host, url, r.status, why, ra)
    raise Refused(f"{host} answered {r.status}: not asked again (ladder rest recorded)")


def _robots_ok(url: str, purpose: str, max_wait_s: float | None, timeout: float) -> None:
    """Raise unless the url's host's robots.txt (read once a day per process, through this path) allows it."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    with _LOCK:
        hit = _ROBOTS.get(host)
    if not hit or time.time() - hit[0] > ROBOTS_TTL_S:
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        _reserve(host, max_wait_s)
        try:
            r = _send("GET", robots_url, host, "robots.txt", None, {"Accept": "text/plain"},
                      min(ROBOTS_TIMEOUT_S, timeout))
        except Unavailable:
            with _LOCK:
                _STOPPED[host] = ("robots.txt did not answer", time.time() + STOP_RETRY_S)
            raise
        if _refusal(r):
            _stop(host, robots_url, r.status, "refused robots.txt", _header(r.headers, "retry-after"))
            raise Refused(f"{host} refused robots.txt ({r.status})")
        if r.status >= 500:
            with _LOCK:
                _STOPPED[host] = (f"robots.txt unavailable ({r.status})", time.time() + STOP_RETRY_S)
            raise Unavailable(f"{host}: robots.txt answered {r.status}; not asked for {STOP_RETRY_S:.0f}s")
        rp = None
        if 200 <= r.status < 300:
            rp = lf.Robots()
            rp.parse(r.body.decode("utf-8", "replace").splitlines())
        hit = (time.time(), rp)
        with _LOCK:
            _ROBOTS[host] = hit
    rp = hit[1]
    if rp is not None and not rp.can_fetch(ROBOTS_TOKEN, url):
        _log(host, purpose, "not-sent:robots")
        raise RobotsDisallow(f"{host}/robots.txt disallows {p.path or '/'} for {ROBOTS_TOKEN}")


def request(url: str, purpose: str, *, method: str = "GET", data: bytes | None = None, headers: dict | None = None,
            timeout: float = 30.0, max_wait_s: float | None = None, sink=None) -> Response:
    """One call to a third-party API or data host (see the module doc). Returns the 2xx Response (body empty when
    sink, a binary file, received it). Raises Unavailable (Busy, Refused, SlowDown, Capped, RobotsDisallow,
    NotAllowed, HTTPStatus, or a network error) or netguard.NetworkForbidden; nothing here retries. max_wait_s bounds
    each wait for the host's turn (the robots.txt read and the call itself)."""
    host = lf.host_of(url)
    if not host:
        raise Unavailable(f"no host in {url[:60]}")
    _gate(host, url, purpose)
    try:
        if robots_mode(host, url, purpose) == "honour":
            _robots_ok(url, purpose, max_wait_s, timeout)
        _reserve(host, max_wait_s)
    except Busy:
        _log(host, purpose, "not-sent:busy")
        raise
    _count(host)
    r = _send(method, url, host, purpose, data, headers or {}, timeout, sink)
    if _refusal(r):
        _answer_refusal(host, url, r, f"{purpose} refused")
    if not 200 <= r.status < 300:
        raise HTTPStatus(r.status, f"{host} answered HTTP {r.status}")
    return r


_CLI_REFUSAL = re.compile(r"\b(?:403|429)\b|too many requests|slow ?down|forbidden", re.I)


def run(host: str, purpose: str, rest_url: str, fn):
    """A networked subprocess (the Overture CLI under `uvx`) under the same gate, pace and log: fn() runs it and
    returns subprocess.CompletedProcess or raises subprocess.CalledProcessError. Output naming a refusal (403, 429,
    "SlowDown") stops `host` for this run and rests rest_url on the ladder. No robots.txt: an object store bucket."""
    import subprocess
    _gate(host, rest_url, purpose)
    _reserve(host, None)
    t0 = time.monotonic()
    try:
        out = fn()
    except subprocess.CalledProcessError as e:
        ms = int((time.monotonic() - t0) * 1000)
        if _CLI_REFUSAL.search(str(e.stderr or "")[-2000:]):
            _log(host, purpose, f"refused:exit{e.returncode}", ms)
            _stop(host, rest_url, 429, f"{purpose} refused")
        else:
            _log(host, purpose, f"exit:{e.returncode}", ms)
        raise
    except Exception as e:  # noqa: BLE001
        _log(host, purpose, f"error:{type(e).__name__}", int((time.monotonic() - t0) * 1000))
        raise
    _log(host, purpose, "exit:0", int((time.monotonic() - t0) * 1000))
    return out


def stopped() -> dict[str, str]:
    """{host: why} of the hosts this process does not ask now."""
    with _LOCK:
        hosts = list(_STOPPED)
    return {h: w for h in hosts if (w := _stopped_why(h))}


def report(since: str | None = None) -> dict:
    """Counts from the request log since an ISO time (default: the last 24 hours): {"since", "sent": {host: n},
    "rows": [{host, purpose, status, n}]}. "sent" counts requests that reached the host (an HTTP status or a network
    error), not the ones skipped (not-sent:*)."""
    since = since or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    out = {"since": since, "sent": {}, "rows": []}
    con = _connect()
    if con is None:
        return out
    try:
        for host, purpose, status, n in con.execute(
                "SELECT host, purpose, status, COUNT(*) FROM request_log WHERE at >= ? GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
                (since,)):
            out["rows"].append({"host": host, "purpose": purpose, "status": status, "n": n})
            if not str(status).startswith("not-sent"):
                out["sent"][host] = out["sent"].get(host, 0) + n
    finally:
        con.close()
    return out


def main(argv=None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.thirdparty",
                                 description="Counts of third-party API calls from the request log (no network).")
    ap.add_argument("--since", help="ISO time, e.g. 2026-11-27T00:00:00+00:00 (default: the last 24 hours)")
    a = ap.parse_args(argv)
    print(json.dumps(report(a.since), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
