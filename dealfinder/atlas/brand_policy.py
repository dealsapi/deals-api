"""Per-chain read policy (2026-12-15; docs/CRAWL-RULES.md "Per-chain read policy"): read | stop | consented.

The global switch ATLAS_BRAND_READ_POLICY covers the chains the private read policy marks. This file is the
per-chain override, so a chain that tells us no is stopped the same day with one change:

    python -m dealfinder.atlas.brand_policy set examplechain stop --note "asked us to stop, 2026-12-20"
    python -m dealfinder.atlas.brand_policy set examplechain consented --at 2026-12-20 --proof consents/examplechain-2026-12-20.eml
    python -m dealfinder.atlas.brand_policy set examplechain read           # back to the default
    python -m dealfinder.atlas.brand_policy list

    read       the default: the chain is read as the rules say (a marked chain only while ATLAS_BRAND_READ_POLICY is on)
    stop       no automated read of the chain's own domains (or Wayback captures of them) by any job, whatever
               ATLAS_BRAND_READ_POLICY says: no brand-page job, no re-check fetch, never a source at ingest. Its served
               rows are withdrawn by the next morning refresh (jobs refresh -> discover.withdraw_stopped_brands): brand
               deals expired with reason `brand_policy_stop`, its chain-table offers ended.
    consented  the chain agreed in writing: read even with ATLAS_BRAND_READ_POLICY off. Needs `at` (the date) and `proof`
               (a reference to the stored consent: a file name or message id). The proof itself is kept OUTSIDE the
               repo (beside this file, e.g. deals-api-data/consents/). An entry without both is ignored (reported by
               `list` as invalid) and the chain falls back to its default.

The file is private and never in the repo or the public export: by default
`~/Library/Application Support/deals-api-data/brand_read_policy.json` (ATLAS_BRAND_POLICY_FILE moves it; tests use a
temp file). It is read again whenever it changes (mtime), so a running server picks up a stop without a restart.
Format: {"brands": {"<brand key>": {"policy", "at", "proof", "note", "set_at"}}}; keys are compared squashed
(verify._squash), so "Example Chain", "example chain" and "examplechain" are one chain."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

POLICIES = ("read", "stop", "consented")
_LOCK = threading.Lock()
_CACHE: dict = {"path": None, "mtime": None, "data": {}, "good": False}     # good: `data` came from a file read whole


def path() -> Path:
    p = os.environ.get("ATLAS_BRAND_POLICY_FILE")
    return Path(p) if p else Path.home() / "Library" / "Application Support" / "deals-api-data" / "brand_read_policy.json"


def _squash(s: str) -> str:
    """verify._squash's folding (kept here so this module imports nothing of Atlas)."""
    t = unicodedata.normalize("NFKD", str(s or "").lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", t)


def valid(entry: dict) -> str | None:
    """Why an entry is not usable (None: usable)."""
    if not isinstance(entry, dict) or entry.get("policy") not in POLICIES:
        return f"policy must be one of {POLICIES}"
    if entry["policy"] == "consented":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry.get("at") or "")):
            return "consented needs `at` (YYYY-MM-DD)"
        if not str(entry.get("proof") or "").strip():
            return "consented needs `proof` (a reference to the stored consent)"
    return None


def load() -> dict[str, dict]:
    """{squashed brand key: entry} of the usable entries (no file: none). (2026-12-21) A file that cannot be read never
    clears a stop: the last good entries stand, and with none yet unread() is true and policy() answers `stop`."""
    p = path()
    try:
        mt = p.stat().st_mtime_ns
    except FileNotFoundError:
        with _LOCK:
            _CACHE.update(path=str(p), mtime=None, data={}, good=True)
        return {}
    except OSError:
        mt = -1
    with _LOCK:
        if _CACHE["path"] == str(p) and _CACHE["mtime"] == mt:
            return _CACHE["data"]
    try:
        raw = dict(json.loads(p.read_text()).get("brands") or {})
    except (OSError, ValueError, AttributeError, TypeError):
        with _LOCK:
            if _CACHE["path"] != str(p) or not _CACHE["good"]:
                _CACHE.update(path=str(p), data={}, good=False)
            _CACHE["mtime"] = None          # read again next time
            return _CACHE["data"]
    data = {_squash(k): v for k, v in raw.items() if isinstance(v, dict) and valid(v) is None}
    with _LOCK:
        _CACHE.update(path=str(p), mtime=mt, data=data, good=True)
    return data


def unread() -> bool:
    """The policy file exists but could not be read, and this process has no good copy of it."""
    load()
    return not _CACHE["good"]


def policy(brand_key: str | None) -> str:
    """read | stop | consented for one chain (read when unset; stop while the file is unread())."""
    if not brand_key:
        return "read"
    if unread():
        return "stop"
    return (load().get(_squash(brand_key)) or {}).get("policy") or "read"


def stopped() -> set[str]:
    """Squashed keys of the chains set to stop (known stops only: a damaged file withdraws no chain's deals)."""
    return {k for k, v in load().items() if v.get("policy") == "stop"}


def set_policy(brand_key: str, value: str, at: str | None = None, proof: str | None = None,
               note: str | None = None) -> dict:
    """Write one chain's policy (atomic). `read` removes the entry. Raises ValueError on an invalid entry."""
    p = path()
    try:
        d = json.loads(p.read_text()) if p.exists() else {}
    except ValueError as e:
        raise ValueError(f"{p} is not JSON ({e}); fix it by hand first") from None
    brands = d.setdefault("brands", {})
    for k in [k for k in brands if _squash(k) == _squash(brand_key)]:
        brands.pop(k)
    entry = {"policy": value, "at": at, "proof": proof, "note": note,
             "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    entry = {k: v for k, v in entry.items() if v}
    why = valid(entry)
    if why:
        raise ValueError(why)
    if value != "read":
        brands[brand_key] = entry
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True))
    os.replace(tmp, p)
    return entry


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.brand_policy", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("brand")
    s.add_argument("policy", choices=POLICIES)
    s.add_argument("--at", help="consented: the consent's date (YYYY-MM-DD)")
    s.add_argument("--proof", help="consented: reference to the stored consent (kept outside the repo)")
    s.add_argument("--note")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "set":
        try:
            print(json.dumps({"file": str(path()), a.brand: set_policy(a.brand, a.policy, a.at, a.proof, a.note)}))
        except ValueError as e:
            print(f"not set: {e}", file=sys.stderr)
            return 2
        return 0
    p = path()
    try:
        raw = json.loads(p.read_text()).get("brands") or {}
    except (OSError, ValueError, AttributeError):
        raw = {}
    print(json.dumps({"file": str(p), "brands": {k: {**v, "invalid": valid(v)} if valid(v) else v
                                                  for k, v in raw.items()}}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
