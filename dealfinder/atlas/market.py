"""The market-data bank: coarse, anonymous demand events from the PUBLIC server, kept apart from the store.

Why (docs/DECISIONS.md "Market-data bank"): the public server answers from a snapshot copy of the store that
ops/atlas-public-snapshot.sh replaces every 2 hours and every morning, so its `requests` and `demand_cell` rows are
thrown away with the copy. The privacy policy (https://dealsapi.dev/privacy) lets us sell aggregated,
de-identified demand statistics made from requests received on or after the policy's effective date. This module banks
one coarse event per public ask so those statistics can be made later; `jobs market-export` makes them, once keep.KEEP
clears them for sale.

What one event holds (nothing else, by construction):
  hour            the UTC hour of the ask, "YYYY-MM-DDTHH:00Z" (never minutes or seconds)
  area            the 0.02-degree grid square, "<i>_<j>" (south-west corner i/50, j/50 degrees; about 2.2 km north-south,
                  the release grid: nothing finer is ever written here)
  lat, lon        that square's south-west corner, two decimals
  kind            one word of venue_state.DEMAND_KINDS (a closed list; never the person's words or an item's name)
  n_deals         how many deals the answer returned
  coverage        the answer's coverage status (a code word the server sets, e.g. partial / fresh / no_venues /
                  out_of_scope; anything else is stored as "other")
  policy_version  the privacy policy the ask was received under
No IP address, client id, user agent, free text, exact position, sub-hour time, request id or any key that ties two
events together.

Where: ATLAS_MARKET_BANK names a folder (the public server's wrapper sets one inside the server's own data folder; the
snapshot job never touches it). One append-only JSON-lines file per UTC month, bank-YYYY-MM.jsonl. The folder and
files are mode 755 / 644 with every ACL entry removed, so only the server's account can write them; the operator can
read them for the export. Unset: nothing is banked.

Gate: nothing is banked until the privacy policy is in effect. The one date is dealfinder/policy.py POLICY_EFFECTIVE,
which the legal pages print too (no second literal, no env override: tests/test_devsite.py checks they agree). Empty
means off, the default. A bare date counts from 00:00 at UTC-12, the last time zone to reach that date, so no ask made
before the date anywhere is banked. Rows carry policy.POLICY_VERSION.

Not banked: our own checks. A request with `X-Dealsapi-Internal: <secret>` whose sha256 matches the digest file
ATLAS_INTERNAL_DIGEST (the wrapper sets "$DATA/internal-check.sha256"; ops/atlas-public-snapshot.sh writes it from the
owner's Keychain item and ops/atlas-public-check.sh sends it) is answered but not banked; so is
`X-Dealsapi-Internal: 1` on a direct loopback request with no forwarding headers (a local probe of the server,
never a tunnel request: cloudflared always adds them). serve.Harden decides and sets INTERNAL for the request.

Not banked: MCP tool calls (2026-12-15, Claude directory "conversation data" attestation). A tool call that arrives
through the MCP server (/mcp) or its HTTP twin (POST /v2/tools/{name}, which runs the same MCP tool) is answered but
never banked, whoever the client is (Claude, ChatGPT, Meta, any agent): mcp_server sets VIA_MCP around every tool run.
Only GET /v2/deals (the REST API, which the search page at /app also calls) and the website's own pages bank. (2026-12-22)
Nor when the user agent or the link used is an AI assistant's (growth.via_assistant; serve.Harden sets the same flag).

Retention (privacy page, "How long"): bank rows are kept for up to 24 months. A month file is deleted once the month
that starts 24 months after it begins, so no row is older than 24 months; the public server does this itself, at
start-up and on its first ask of each UTC day (prune()), because only the account that writes the bank can delete in
its folder (the owner's morning job cannot). Aggregates that pass the minimum count (`jobs market-export`) hold no
single request and may be kept without a time limit.
"""
from __future__ import annotations

import contextlib
import contextvars
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import math
import os
import re
import threading
from datetime import datetime, timedelta, timezone

from .. import nolink
from ..policy import POLICY_EFFECTIVE, POLICY_VERSION  # the one date the legal pages and the data code share

GRID_DEG = 0.02                  # the release grid (privacy policy). Never finer here
_GRID_PER_DEG = 50               # 1 / GRID_DEG, as an integer so the snap has no float drift
KEEP_MONTHS = 24                 # bank rows: up to 24 months (privacy page); aggregates past k: no limit
FIELDS = ("hour", "area", "lat", "lon", "kind", "n_deals", "coverage", "policy_version")
EXPORT = ("area", "lat_sw", "lon_sw", "grid_deg", "hour_of_week_utc", "kind", "asks", "mean_deals", "zero_share")
_COVERAGE_RX = re.compile(r"^[a-z_]{1,24}$")
_FILE_RX = re.compile(r"^bank-(\d{4})-(\d{2})\.jsonl$")
_LOCK = threading.Lock()
_PREPARED: set = set()           # folders / files whose mode and ACL this process has already set
_PRUNED: dict = {"day": None, "dir": None}
# set by serve.Harden for one request: True when it is our own check (see "Not banked" above)
INTERNAL: contextvars.ContextVar[bool] = contextvars.ContextVar("market_internal", default=False)
INTERNAL_HEADER = "x-dealsapi-internal"
# set by mcp_server around every MCP tool run (and so POST /v2/tools/{name}): an MCP call is never banked
VIA_MCP: contextvars.ContextVar[bool] = contextvars.ContextVar("market_via_mcp", default=False)
# set by ask() for one outer call (public.deals_near / deals_near_v2 / query_deals): the searches inside it (radius
# backoff, page fills) leave their event here and ask() banks the last one, so one ask is one event
_SLOT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("market_slot", default=None)


def policy_effective() -> datetime | None:
    """The moment from which asks are banked (UTC), or None when unset or unreadable (then nothing is banked)."""
    raw = str(POLICY_EFFECTIVE or "").strip()
    if not raw:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            d = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
            return d + timedelta(hours=12)              # 00:00 at UTC-12: the date has begun everywhere
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if t.tzinfo is None:
            return None                                 # an ISO time without an offset is ambiguous: off
        return t.astimezone(timezone.utc)
    except ValueError:
        return None


def policy_version() -> str | None:
    if not str(POLICY_EFFECTIVE or "").strip():
        return None
    return str(POLICY_VERSION or "").strip() or str(POLICY_EFFECTIVE)[:10]


# ---------------------------------------------------------------- our own checks

_DIGEST: dict = {"path": None, "mtime": None, "hex": None}


def _digest() -> str | None:
    path = (os.environ.get("ATLAS_INTERNAL_DIGEST") or "").strip()
    if not path:
        return None
    try:
        m = os.stat(path).st_mtime
        if _DIGEST["path"] != path or _DIGEST["mtime"] != m:
            with open(path, encoding="ascii") as fh:
                hx = fh.read().strip().lower()
            _DIGEST.update(path=path, mtime=m, hex=hx if re.fullmatch(r"[0-9a-f]{64}", hx) else None)
        return _DIGEST["hex"]
    except (OSError, ValueError):
        return None


def is_internal(headers: dict, peer: str | None) -> bool:
    """Our own smoke or health check? `headers` lower-case names. True for the secret whose sha256 is in
    ATLAS_INTERNAL_DIGEST (from anywhere: through the tunnel every request comes from loopback), or for the value "1" on
    a direct loopback request that carries no forwarding header. Anything else is an ordinary caller."""
    v = (headers.get(INTERNAL_HEADER) or "").strip()
    if not v:
        return False
    hx = _digest()
    if hx and len(v) >= 16 and hmac.compare_digest(hashlib.sha256(v.encode()).hexdigest(), hx):
        return True
    forwarded = any(h in headers for h in ("x-forwarded-for", "cf-connecting-ip", "cf-ray", "forwarded", "x-real-ip"))
    return v == "1" and not forwarded and peer in ("127.0.0.1", "::1")


def bank_dir() -> str | None:
    d = (os.environ.get("ATLAS_MARKET_BANK") or "").strip()
    return d or None


def snap(lat: float, lon: float) -> tuple[str, float, float]:
    """(area key, south-west corner lat, lon) of the 0.02-degree square holding the point."""
    i = math.floor(round(lat * _GRID_PER_DEG, 6))
    j = math.floor(round(lon * _GRID_PER_DEG, 6))
    return f"{i}_{j}", round(i / _GRID_PER_DEG, 2), round(j / _GRID_PER_DEG, 2)


def hour_of(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00Z")


def event(lat: float, lon: float, intent: dict | None, n_deals: int, coverage: str | None,
          now: datetime | None = None) -> dict | None:
    """The bank row for one ask, or None when the gate is closed (no policy, not yet effective) or the input is bad."""
    eff, ver = policy_effective(), policy_version()
    if eff is None or not ver:
        return None
    now = now or datetime.now(timezone.utc)
    if now < eff:
        return None
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    from .venue_state import demand_kind              # the closed vocabulary the demand log already uses
    area, la, lo = snap(lat, lon)
    cov = str(coverage or "")
    return {"hour": hour_of(now), "area": area, "lat": la, "lon": lo, "kind": demand_kind(intent),
            "n_deals": max(0, min(int(n_deals or 0), 1000)),
            "coverage": cov if _COVERAGE_RX.match(cov) else "other", "policy_version": ver}


_libc = None


def _strip_acl(path: str) -> None:
    """Remove every ACL entry (the data folder's inherited ones give the owner write): only the POSIX mode is left.
    macOS libc acl_set_file with an empty ACL; no subprocess (the server may be confined to running Python only)."""
    global _libc
    try:
        if _libc is None:
            _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            _libc.acl_init.restype = ctypes.c_void_p
            _libc.acl_init.argtypes = [ctypes.c_int]
            _libc.acl_set_file.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
            _libc.acl_free.argtypes = [ctypes.c_void_p]
        acl = _libc.acl_init(0)
        if acl:
            _libc.acl_set_file(os.fsencode(path), 0x100, acl)      # ACL_TYPE_EXTENDED
            _libc.acl_free(acl)
    except Exception:  # noqa: BLE001 - not macOS, or no libc ACLs: the POSIX mode still applies
        pass


def _prepare(path: str, mode: int) -> None:
    if path in _PREPARED:
        return
    os.chmod(path, mode)
    _strip_acl(path)
    _PREPARED.add(path)


def record(lat: float, lon: float, intent: dict | None, n_deals: int, coverage: str | None,
           now: datetime | None = None) -> bool:
    """Append one event to the bank. False (and nothing written) when the bank is off, the gate is closed or the write
    failed; never raises, never slows the answer by more than one small append."""
    d = bank_dir()
    if not d:
        return False
    try:
        maybe_prune(d, now)
        if INTERNAL.get() or VIA_MCP.get():
            return False
        ev = event(lat, lon, intent, n_deals, coverage, now)
        if ev is None:
            return False
        slot = _SLOT.get()
        if slot is not None:
            slot["ev"] = ev                              # banked once, when the outer ask ends
            return True
        return _append(d, ev)
    except Exception:  # noqa: BLE001 - the bank is best-effort: an ask never fails because of it
        return False


@contextlib.contextmanager
def ask():
    """One outer ask: every search inside it may call record(); only the last event is banked, at the end. Nested
    ask() calls join the outer one."""
    if _SLOT.get() is not None:
        yield
        return
    slot: dict = {}
    tok = _SLOT.set(slot)
    try:
        yield
    finally:
        _SLOT.reset(tok)
        d = bank_dir()
        if d and slot.get("ev") is not None and not VIA_MCP.get():
            _append(d, slot["ev"])


def _append(d: str, ev: dict) -> bool:
    try:
        line = (json.dumps(ev, separators=(",", ":"), sort_keys=True) + "\n").encode()
        path = os.path.join(d, f"bank-{ev['hour'][:7]}.jsonl")
        with _LOCK:
            os.makedirs(d, mode=0o755, exist_ok=True)
            _prepare(d, 0o755)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                _prepare(path, 0o644)
                if os.fstat(fd).st_size + len(line) > nolink.MAX_BYTES:
                    return False
                os.write(fd, line)
            finally:
                os.close(fd)
        return True
    except Exception:  # noqa: BLE001 - the bank is best-effort: an ask never fails because of it
        return False


# ---------------------------------------------------------------- retention

def _month_index(y: int, m: int) -> int:
    return y * 12 + (m - 1)


def prune(d: str | None = None, now: datetime | None = None) -> list[str]:
    """Delete month files with KEEP_MONTHS or more months between their month and now's: bank-2026-12.jsonl goes on
    2028-12-01, so no row is ever older than 24 months. Returns the names deleted. Never raises."""
    d = d or bank_dir()
    if not d:
        return []
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cur = _month_index(now.year, now.month)
    gone = []
    try:
        names = os.listdir(d)
    except OSError:
        return []
    for name in names:
        m = _FILE_RX.match(name)
        if m and cur - _month_index(int(m.group(1)), int(m.group(2))) >= KEEP_MONTHS:
            try:
                os.unlink(os.path.join(d, name))
                gone.append(name)
            except OSError:
                pass
    return sorted(gone)


def maybe_prune(d: str, now: datetime | None = None) -> list[str]:
    """prune() once per UTC day per process and folder (the first ask of the day; serve start-up calls prune too)."""
    day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    if _PRUNED["day"] == day and _PRUNED["dir"] == d:
        return []
    _PRUNED.update(day=day, dir=d)
    return prune(d, now)


# ---------------------------------------------------------------- export (jobs market-export)

def read_bank(d: str, policy: str | None = None):
    """Every well-formed event in the bank folder (all months), optionally of one policy_version. A row with any field
    outside FIELDS, or missing one, is skipped: the export never carries more than the bank promises."""
    for name in sorted(os.listdir(d)):
        if not re.fullmatch(r"bank-\d{4}-\d{2}\.jsonl", name):
            continue
        with nolink.opened(os.path.join(d, name)) as fh:
            for raw in fh:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue                                 # a torn last line
                if not isinstance(ev, dict) or set(ev) != set(FIELDS):
                    continue
                if policy and ev.get("policy_version") != policy:
                    continue
                yield ev


def hour_of_week(hour: str) -> int:
    """0..167, Monday 00:00 UTC = 0."""
    t = datetime.strptime(hour, "%Y-%m-%dT%H:00Z")
    return t.weekday() * 24 + t.hour


def aggregate(events, k: int = 10, since: str | None = None, until: str | None = None) -> dict:
    """area x hour-of-week (UTC) x kind: asks, mean deals returned, share of asks with no deal. A cell with fewer than
    k asks is suppressed (left out, not shown as a small number); the totals of what was suppressed are reported only
    as two counts, never per cell."""
    cells: dict = {}
    for ev in events:
        if since and ev["hour"] < since:
            continue
        if until and ev["hour"] >= until:
            continue
        key = (ev["area"], hour_of_week(ev["hour"]), ev["kind"])
        c = cells.setdefault(key, {"lat": ev["lat"], "lon": ev["lon"], "asks": 0, "deals": 0, "zero": 0})
        c["asks"] += 1
        c["deals"] += int(ev["n_deals"])
        c["zero"] += int(ev["n_deals"]) == 0
    rows, sup_cells, sup_asks = [], 0, 0
    for (area, how, kind), c in sorted(cells.items()):
        if c["asks"] < k:
            sup_cells += 1
            sup_asks += c["asks"]
            continue
        rows.append({"area": area, "lat_sw": c["lat"], "lon_sw": c["lon"], "grid_deg": GRID_DEG,
                     "hour_of_week_utc": how, "kind": kind, "asks": c["asks"],
                     "mean_deals": round(c["deals"] / c["asks"], 2), "zero_share": round(c["zero"] / c["asks"], 3)})
    return {"k": k, "grid_deg": GRID_DEG, "cells": rows, "suppressed_cells": sup_cells, "suppressed_asks": sup_asks}


def export(bank: str, out: str | None = None, k: int = 10, policy: str | None = None, since: str | None = None,
           until: str | None = None, fmt: str = "csv") -> dict:
    """Write the aggregate table to `out` (a local file; '-' or None = stdout). Releases nothing anywhere."""
    import csv
    import io
    import sys
    from .keep import check_export
    check_export("market-export", EXPORT, ())
    if k < 1:
        raise ValueError("k must be at least 1")
    # only rows of the policy in force unless one is named; and, whatever is named, no row from before the date from which
    # rows may be used (/privacy "From the effective date only"; dealfinder/policy.py)
    cut = policy_effective()
    if cut is None:
        raise ValueError("no effective date in dealfinder/policy.py: no row may be exported")
    refused = 0

    def usable():
        nonlocal refused
        for ev in read_bank(bank, policy or policy_version()):
            if datetime.strptime(ev["hour"], "%Y-%m-%dT%H:00Z").replace(tzinfo=timezone.utc) < cut:
                refused += 1
            else:
                yield ev
    res = aggregate(usable(), k=k, since=since, until=until)
    if fmt == "json":
        text = json.dumps(res, indent=1)
    else:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=EXPORT)
        w.writeheader()
        w.writerows(res["cells"])
        text = buf.getvalue()
    if out in (None, "-"):
        sys.stdout.write(text)
    else:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    return {"k": k, "cells": len(res["cells"]), "suppressed_cells": res["suppressed_cells"],
            "suppressed_asks": res["suppressed_asks"], "refused_before_effective": refused, "out": out or "-"}
