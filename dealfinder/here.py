"""The `here` handle (docs/GRAPH-ARCHITECTURE.md sections 4 and 5; plan PR 17): a signed, stateless stand-in for a
place the caller has already resolved, so an agent can say "near here" in later calls without resending
coordinates or place text.

    issue(lat, lon, label)  -> "h1.<payload>.<sig>"   valid HERE_TTL_S (30 minutes, owner decision item 13 default)
    read(handle)            -> {"lat", "lon", "label"}; ValueError in words when forged, malformed or expired

Nothing is kept on the server: the handle carries its own point (base64url JSON, signed with HMAC-SHA256), so there
is no table of handles to leak. The key is ATLAS_HERE_SECRET when set (several processes behind one name), else a
random key made when the process starts (a restart voids every handle; the caller calls locate again). A handle is
never written to a log: the request log keeps only its coarse cell (search._log), never the handle or its text.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

HERE_TTL_S = int(os.environ.get("ATLAS_HERE_TTL_S") or 1800)
_KEY = (os.environ.get("ATLAS_HERE_SECRET") or "").encode() or secrets.token_bytes(32)
PREFIX = "h1"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sig(payload: str) -> str:
    return _b64(hmac.new(_KEY, f"{PREFIX}.{payload}".encode(), hashlib.sha256).digest()[:18])


def issue(lat: float, lon: float, label: str | None = None, now: float | None = None) -> str:
    body = {"la": round(float(lat), 5), "lo": round(float(lon), 5), "x": int((now or time.time()) + HERE_TTL_S)}
    if label:
        body["l"] = str(label)[:80]
    payload = _b64(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())
    return f"{PREFIX}.{payload}.{_sig(payload)}"


def read(handle, now: float | None = None) -> dict:
    if not isinstance(handle, str) or len(handle) > 400 or handle.count(".") != 2:
        raise ValueError("near.here is not a handle from locate; call locate again, or send near.lat/near.lon or near.place")
    pre, payload, sig = handle.split(".")
    if pre != PREFIX or not hmac.compare_digest(sig, _sig(payload)):
        raise ValueError("near.here is not a handle this server issued (or the server restarted); call locate again, "
                         "or send near.lat/near.lon or near.place")
    try:
        body = json.loads(_unb64(payload))
        lat, lon, exp = float(body["la"]), float(body["lo"]), int(body["x"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("near.here is malformed; call locate again") from None
    if (now or time.time()) > exp:
        raise ValueError(f"near.here has expired (handles last {HERE_TTL_S // 60} minutes); call locate again, or send "
                         "near.lat/near.lon or near.place")
    return {"lat": lat, "lon": lon, "label": body.get("l")}
