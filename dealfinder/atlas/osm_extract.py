"""Rebuild of the local OSM extract from the OSM planet on AWS Open Data (2026-11-27 monthly from Geofabrik;
2026-12-15 weekly from osm-pds; docs/DECISIONS.md "2026-12-15: Crawl compliance: osm-pds, Nominatim, chain terms"; ops/README.md).

The map's only source is the local extract (venues.EXTRACT, `data/cache/osm_extract.sqlite`): Overpass is off
(docs/DECISIONS.md "Review of #80": overpass-api.de's robots.txt disallows /api/), so a first load AND the 60-day
refresh of a tile read the extract (venues._fetcher, venues.ensure_local). The extract is usable while its OSM data is
under 60 days old (venues._extract_date), so it is rebuilt well before that:

    run      the extract's data is MIN_AGE_DAYS old or older (or --force), and the persisted limits allow an attempt
             (claim_attempt: at most one successful download per MIN_SUCCESS_DAYS, at most one attempt per
             MIN_ATTEMPT_H; --force bypasses neither): pick the newest dated planet on osm-pds (one bucket listing;
             a .part left by an earlier attempt is resumed instead, nothing listed), fetch its .md5 once, download it
             on one connection through atlas/thirdparty.py (robots.txt "honour", pace, refusal ladder, request log;
             a 403 / 429 / refused connection rests the host and stops the run, nothing is retried), check the md5,
             cut the US out with osmium-tool and the US boundary (data/seed/us.poly), delete the planet, then build
             the new extract beside the old one under a dated name (osm_build.py, run with pyosmium's side python),
             validate it (venue counts in every onboarded area's tiles within MAX_DROP_PCT of the current extract, and
             the whole file too), and only then switch the link `data/cache/osm_extract.sqlite` -> the new file (one
             atomic rename). The previous extract is kept for --rollback; older ones and older PBFs are deleted.
    rollback the link back to the previous extract.
    info     one extract file's date, size and counts (no network).
    compare  two extract files, per onboarded area (no network).

Source and terms (read 2026-12-15): https://registry.opendata.aws/osm/ (registry entry osm-pds, "OpenStreetMap on AWS":
the planet as PBF, updated weekly, bucket arn:aws:s3:::osm-pds, us-east-1, "AWS CLI Access (No AWS account required)";
licence ODbL; https://www.openstreetmap.org/copyright: credit "OpenStreetMap contributors"). Files:
`<YYYY>/planet-<YYMMDD>.osm.pbf` with a `.md5` beside it (planet-261207.osm.pbf: 96,336,880,702 bytes). The bucket's
https://osm-pds.s3.amazonaws.com/robots.txt answers 404 (read 2026-12-15): nothing is disallowed. Read anonymously over
plain HTTPS with thirdparty.user_agent(); this code never loads AWS credentials or a profile (the machine's AWS
profiles belong to another business and are never used here).

`--pbf FILE` builds from a file on disk instead (a US file fetched by a person, e.g. from Geofabrik's page, with its
.md5 beside it; or a planet, which is cut first and left in place). No network then.

Standard library only (the build itself runs in the pyosmium side environment: ATLAS_OSM_PYTHON; the cut runs the
osmium-tool binary: ATLAS_OSMIUM, else `osmium` on PATH, `brew install osmium-tool`)."""
from __future__ import annotations

import argparse
import hashlib
import xml.etree.ElementTree as ET
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import thirdparty as _tp, venues as V

BASE = (os.environ.get("ATLAS_OSM_BASE") or f"https://{_tp.OSM_PDS_HOST}").rstrip("/")
REGION = "us"
DATA_DIR = Path(os.environ.get("ATLAS_DATA_DIR") or Path.home() / "Library" / "Application Support" / "deals-api-data")
OSM_DIR = DATA_DIR / "osm"
EXTRACTS = OSM_DIR / "extracts"
OSM_PY = os.environ.get("ATLAS_OSM_PYTHON") or str(DATA_DIR / "tools" / "osmvenv" / "bin" / "python")
LINK = str(V.ROOT / "data" / "cache" / "osm_extract.sqlite")
AREAS_DB = str(V.ROOT / "data" / "atlas.db")
# the planet is dated a Monday and out about three days later; the weekly check rebuilds in the fifth week, and three
# failed weeks still leave time before the 60-day limit (venues.TILE_TTL_S)
MIN_AGE_DAYS = float(os.environ.get("ATLAS_OSM_MIN_AGE_DAYS") or 30)
MAX_DROP_PCT = float(os.environ.get("ATLAS_OSM_MAX_DROP_PCT") or 5.0)
SPARE_BYTES = 3 * 1024 ** 3       # free space kept beyond the download (the extract, its .part, SQLite temp)
MIN_FREE_BYTES = 30 * 1024 ** 3   # a download that leaves less than this stops and deletes its .part: the disk is the server's too
US_SHARE = 0.20                   # the US cut's size as a share of the planet, for the disk check (2026-12-15: 13.7 of 96.3 GB)
OSMIUM = os.environ.get("ATLAS_OSMIUM") or shutil.which("osmium") or "/opt/homebrew/bin/osmium"
POLY = str(V.ROOT / "data" / "seed" / f"{REGION}.poly")   # Geofabrik's us.poly (ODbL), copied 2026-11-18; no fetch
CUT_TIMEOUT_S = 6 * 3600
PURPOSE = "osm-extract"
TIMEOUT_S = 120.0                 # socket timeout per read (not for the whole download)
# politeness, persisted (2026-11-27; 2026-12-15 for the weekly planet)
MIN_SUCCESS_DAYS = 6.0            # at most one successful download in this many days (the planet is weekly)
MIN_ATTEMPT_H = 24.0              # at most one attempt (anything sent to the source) a day, crash or not
PART_MAX_AGE_DAYS = 14            # a .part of a planet dated within this many days is resumed
# (review of #85) The download record lives in the SHARED data folder whatever ATLAS_DATA_DIR says: the one run on
# 2026-11-28 set ATLAS_DATA_DIR to a work folder, so its record went there and the production job could not see it.
# Only the home folder decides the path; no flag or env var moves it (tests assign the module attribute).
SHARED_DATA_DIR = Path.home() / "Library" / "Application Support" / "deals-api-data"
STATE = SHARED_DATA_DIR / "osm" / "download-state.json"
_DATED = re.compile(rf"^{REGION}-(\d{{6}})\.osm\.pbf$")
_PLANET = re.compile(r"^planet-(\d{6})\.osm\.pbf$")
_PLANET_KEY = re.compile(r"^(\d{4})/planet-(\d{6})\.osm\.pbf$")


def _log(msg: str, **kw) -> None:
    print(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "msg": msg, **kw}), flush=True)


# ------------------------------------------------------------------------------------------- reading extracts
def venue_kind(tags: dict) -> bool:
    """A venue element (what venues._row_from_element stores), not a place node."""
    return (tags.get("amenity") in V.AMENITIES or tags.get("craft") in V.CRAFTS) and bool((tags.get("name") or "").strip())


def _ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def info(path: str) -> dict:
    """Date, size and element counts of one extract file (read-only)."""
    real = os.path.realpath(path)
    con = _ro(real)
    try:
        meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        n = con.execute("SELECT COUNT(*) FROM el").fetchone()[0]
        nv = sum(1 for (tg,) in con.execute("SELECT tags FROM el") if venue_kind(json.loads(tg)))
    finally:
        con.close()
    return {"path": path, "file": real, "bytes": os.path.getsize(real), "source": meta.get("source"),
            "osm_date": meta.get("osm_date"), "built_at": meta.get("built_at"), "elements": n, "venues": nv,
            "age_days": age_days(meta)}


def age_days(meta: dict, now: float | None = None) -> float | None:
    try:
        d = datetime.fromisoformat(str(meta.get("osm_date") or meta.get("built_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return round(((now or time.time()) - d.timestamp()) / 86400, 2)


def _meta(path: str) -> dict:
    try:
        con = _ro(path)
        try:
            return dict(con.execute("SELECT k, v FROM meta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def areas_from_db(db: str) -> list[tuple[str, list[str]]]:
    """(name, tiles) of every onboarded area in the store (read-only)."""
    con = _ro(db)
    try:
        return [(r[0], json.loads(r[1] or "[]")) for r in
                con.execute("SELECT name, tiles FROM onboarded_area ORDER BY name").fetchall()]
    finally:
        con.close()


def _venues_in(con: sqlite3.Connection, tiles: list[str]) -> dict[str, tuple]:
    out = {}
    for i in range(0, len(tiles), 500):
        chunk = tiles[i:i + 500]
        for ty, eid, la, lo, tg in con.execute(f"SELECT type, id, lat, lon, tags FROM el WHERE tile IN "
                                               f"({','.join('?' * len(chunk))})", chunk):
            t = json.loads(tg)
            if venue_kind(t):
                out[f"{ty}/{eid}"] = ((t.get("name") or "").strip(), la, lo)
    return out


def compare(old: str, new: str, areas: list[tuple[str, list[str]]], max_drop_pct: float = MAX_DROP_PCT) -> dict:
    """Venue counts per area (its tiles) and for the whole file, old vs new extract; ok when no area and not the whole
    file lost more than max_drop_pct of its venues, and the new data is not older."""
    co, cn = _ro(os.path.realpath(old)), _ro(os.path.realpath(new))
    try:
        rows, ok, why = [], True, []
        for name, tiles in areas:
            a, b = _venues_in(co, tiles), _venues_in(cn, tiles)
            drop = round(100.0 * (len(a) - len(b)) / len(a), 2) if a else 0.0
            renamed = sum(1 for k in a.keys() & b.keys() if a[k][0] != b[k][0])
            moved = sum(1 for k in a.keys() & b.keys() if abs(a[k][1] - b[k][1]) + abs(a[k][2] - b[k][2]) > 0.0005)
            rows.append({"area": name, "tiles": len(tiles), "old": len(a), "new": len(b), "added": len(b.keys() - a.keys()),
                         "removed": len(a.keys() - b.keys()), "renamed": renamed, "moved_50m": moved, "drop_pct": drop})
            if drop > max_drop_pct:
                ok = False
                why.append(f"{name}: {len(a)} -> {len(b)} venues ({drop}% down)")
            # (review of #83) the net count hides a swap (venues lost and as many others gained, e.g. a tag scheme
            # change): the venues removed are held to the same bound. A month of real change removed 0.0-0.6% per
            # area on the 2026-11-27 A/B.
            gone_pct = round(100.0 * len(a.keys() - b.keys()) / len(a), 2) if a else 0.0
            rows[-1]["removed_pct"] = gone_pct
            if gone_pct > max_drop_pct:
                ok = False
                why.append(f"{name}: {len(a.keys() - b.keys())} of {len(a)} venues removed ({gone_pct}%)")
        tot = {}
        for k, c in (("old", co), ("new", cn)):
            tot[k] = sum(1 for (tg,) in c.execute("SELECT tags FROM el") if venue_kind(json.loads(tg)))
        drop = round(100.0 * (tot["old"] - tot["new"]) / tot["old"], 2) if tot["old"] else 0.0
        if drop > max_drop_pct or not tot["new"]:
            ok = False
            why.append(f"whole file: {tot['old']} -> {tot['new']} venues ({drop}% down)")
        mo, mn = _meta(os.path.realpath(old)), _meta(os.path.realpath(new))
        if str(mn.get("osm_date") or "") < str(mo.get("osm_date") or ""):
            ok = False
            why.append(f"new data {mn.get('osm_date')} is older than {mo.get('osm_date')}")
        if not json.loads(mn.get("rings") or "[]"):
            ok = False
            why.append("new file has no boundary")
    finally:
        co.close()
        cn.close()
    return {"ok": ok, "why": why, "max_drop_pct": max_drop_pct, "areas": rows,
            "total": {**tot, "drop_pct": drop}, "old_date": mo.get("osm_date"), "new_date": mn.get("osm_date")}


# ------------------------------------------------------------------------------------------------ download
def _get(url: str, **kw) -> _tp.Response:
    return _tp.request(url, PURPOSE, timeout=TIMEOUT_S, **kw)


def planet_key(name: str) -> str:
    """The bucket key of a dated planet file name: planet-261207.osm.pbf -> 2026/planet-261207.osm.pbf."""
    m = _PLANET.match(name)
    if not m:
        raise ValueError(f"not a dated planet file: {name}")
    return f"20{m.group(1)[:2]}/{name}"


def _part_names(osm_dir: Path) -> list[Path]:
    return sorted((f for f in osm_dir.glob("planet-*.osm.pbf.part") if _PLANET.match(f.name[:-5])),
                  key=lambda f: f.name, reverse=True)


def _date_of(name: str) -> datetime:
    return datetime.strptime(_PLANET.match(name).group(1), "%y%m%d").replace(tzinfo=timezone.utc)


def list_planets(now: datetime | None = None) -> list[str]:
    """Dated planet file names on osm-pds that have their .md5 beside them, newest first: one bucket listing
    (ListObjectsV2, anonymous) of this year's `planet-` keys, and of last year's when this year has none yet."""
    now = now or datetime.now(timezone.utc)
    for year in (now.year, now.year - 1):
        r = _get(f"{BASE}/?list-type=2&prefix={year}/planet-")
        try:
            root = ET.fromstring(r.body)
        except ET.ParseError as e:
            raise RuntimeError(f"the bucket listing is not XML: {e}") from None
        keys = {el.text or "" for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "Key"}
        names = sorted((n for k in keys if _PLANET_KEY.match(k) and k + ".md5" in keys and k.startswith(f"{year}/")
                        and _date_of(n := k.split("/", 1)[1]) <= now), reverse=True)
        if names:
            return names
    return []


def choose_dated(now: datetime | None = None, osm_dir: Path = OSM_DIR) -> str:
    """The dated planet this attempt downloads: a .part left by an earlier attempt, dated within PART_MAX_AGE_DAYS
    (resumed, nothing listed), else the newest one the bucket lists (list_planets). RuntimeError when none is listed."""
    now = now or datetime.now(timezone.utc)
    for f in _part_names(osm_dir):
        if now - _date_of(f.name[:-5]) <= timedelta(days=PART_MAX_AGE_DAYS):
            return f.name[:-5]
    names = list_planets(now)
    if not names:
        raise RuntimeError("the bucket lists no dated planet with its .md5")
    return names[0]


def find_dated(now: datetime | None = None, osm_dir: Path = OSM_DIR) -> tuple[str, str]:
    """(file name, md5) of the dated planet this attempt downloads: ONE .md5 request after choose_dated. A 404 ends
    the attempt (a .part of it is deleted too); nothing tries another week in the same attempt. A refusal, robots.txt
    or the network raises as well."""
    name = choose_dated(now, osm_dir)
    try:
        r = _get(f"{BASE}/{planet_key(name)}.md5")
    except _tp.HTTPStatus as e:
        if e.status == 404:
            part = osm_dir / (name + ".part")
            if part.exists():
                part.unlink()
            raise _tp.HTTPStatus(404, f"{name}.md5 answered 404: no download this attempt (next attempt in a day)")
        raise
    m = re.match(r"\s*([0-9a-f]{32})\b", r.body.decode("ascii", "replace"))
    if not m:
        raise RuntimeError(f"{name}.md5 holds no checksum")
    return name, m.group(1)


# ---- (2026-11-27) attempts and downloads, persisted so a crash loop cannot hammer the source -----------------------
def _state(path: Path) -> dict:
    """The download state file ({"attempts": [ISO, ...], "success": ISO, "file": name}); {} when there is none. An
    unreadable file raises: no attempt is made on a state that cannot be read."""
    if not path.exists():
        return {}
    d = json.loads(path.read_text())
    if not isinstance(d, dict):
        raise ValueError(f"{path} is not a JSON object")
    return d


def _write_state(path: Path, d: dict) -> None:
    """Atomic and durable: the record is on disk (file and folder synced) before the caller sends anything, so a
    crash or power loss right after cannot forget the attempt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w") as f:
        f.write(json.dumps(d, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _StateLock:
    """(review of #85) An exclusive lock beside the state file for the read-check-write of claim_attempt, so two
    processes started at once (the shell's own lock is only taken by ops/atlas-osm-extract.sh) cannot both claim."""
    def __init__(self, path: Path):
        self.p = path.with_name(path.name + ".lock")

    def __enter__(self):
        import fcntl
        self.p.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.p, "a")
        fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.f.close()                                  # closing releases the flock
        return False


def _ts(v) -> float:
    try:
        d = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return 0.0
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def claim_attempt(path: Path | None = None, now: float | None = None) -> str | None:
    """Record this attempt BEFORE anything is sent, or say why none may be made now (returned; nothing recorded): a
    successful download in the last MIN_SUCCESS_DAYS, or an attempt in the last MIN_ATTEMPT_H. --force bypasses
    neither. A state file that cannot be read or written blocks the attempt."""
    path = path or STATE
    try:
        with _StateLock(path):
            return _claim(path, now)
    except OSError as e:
        return f"the download state {path} cannot be locked ({e}): no attempt"


def _claim(path: Path, now: float | None) -> str | None:
    now = time.time() if now is None else now
    try:
        d = _state(path)
    except (OSError, ValueError) as e:
        return f"the download state {path} is unreadable ({type(e).__name__}): no attempt until it is fixed"
    last_ok = _ts(d.get("success"))
    if last_ok and now - last_ok < MIN_SUCCESS_DAYS * 86400:
        return f"a download succeeded at {d.get('success')} ({d.get('file')}); at most one per {MIN_SUCCESS_DAYS:g} days"
    tries = [a for a in d.get("attempts") or [] if now - _ts(a) < 30 * 86400]
    last = max((_ts(a) for a in tries), default=0.0)
    if last and now - last < MIN_ATTEMPT_H * 3600:
        at = datetime.fromtimestamp(last, timezone.utc).isoformat(timespec="seconds")
        return f"an attempt was made at {at}; at most one per {MIN_ATTEMPT_H:g} h"
    d["attempts"] = tries + [datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")]
    try:
        _write_state(path, d)
    except OSError as e:
        return f"the download state {path} cannot be written ({e}): no attempt"
    return None


def record_success(name: str, path: Path | None = None, now: float | None = None) -> None:
    path = path or STATE
    now = time.time() if now is None else now
    with _StateLock(path):
        d = _state(path)
        d.update(success=datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"), file=name)
        _write_state(path, d)


def _recorded_pbf() -> Path | None:
    """The PBF of the last recorded successful download when it is still in OSM_DIR with its .md5 and within
    MIN_SUCCESS_DAYS (else None; an unreadable state is claim_attempt's to refuse)."""
    try:
        d = _state(STATE)
    except (OSError, ValueError):
        return None
    f, ok = str(d.get("file") or ""), _ts(d.get("success"))
    if not _DATED.match(f) or not ok or time.time() - ok >= MIN_SUCCESS_DAYS * 86400:
        return None
    p = OSM_DIR / f
    return p if p.exists() and Path(str(p) + ".md5").exists() else None


def md5_of(path: str, chunk: int = 8 << 20) -> str:
    h = hashlib.md5()                                                   # noqa: S324 - the source publishes md5
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def drop_other_planets(keep: str, osm_dir: Path = OSM_DIR) -> list[str]:
    """Delete every planet file (and .part, .md5) in osm_dir other than `keep`: never two planets on disk."""
    gone = []
    for f in osm_dir.glob("planet-*.osm.pbf*"):
        if not f.name.startswith(keep):
            f.unlink()
            gone.append(f.name)
    return gone


class _Sink:
    """The .part being written; `full` once the disk has less than MIN_FREE_BYTES left."""

    def __init__(self, f, folder: Path):
        self.f, self.folder, self.full = f, folder, False

    def write(self, b: bytes) -> int:
        if shutil.disk_usage(self.folder).free < MIN_FREE_BYTES:
            self.full = True
            raise OSError("disk nearly full")
        return self.f.write(b)


def download(name: str, md5: str, dest_dir: Path = OSM_DIR) -> dict:
    """The dated planet into dest_dir, resumable: bytes already in <name>.part are kept and the rest asked for with a
    Range header (one connection, one request). Checked against size and md5; a mismatch deletes the .part. The disk
    check leaves room for the US cut (US_SHARE of the planet) as well."""
    dest = dest_dir / name
    if dest.exists() and md5_of(str(dest)) == md5:
        return {"file": str(dest), "bytes": dest.stat().st_size, "skipped": "already downloaded and verified"}
    url = f"{BASE}/{planet_key(name)}"
    h = _get(url, method="HEAD")
    size = int(_tp._header(h.headers, "content-length") or 0)
    ranges = "bytes" in str(_tp._header(h.headers, "accept-ranges") or "").lower()
    part = dest_dir / (name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if not ranges or (size and have > size):
        have = 0
    need = max(0, size - have) + max(int(size * US_SHARE) + SPARE_BYTES, MIN_FREE_BYTES)
    free = shutil.disk_usage(dest_dir).free
    if free < need:
        raise RuntimeError(f"not enough disk: {free / 1e9:.1f} GB free, {need / 1e9:.1f} GB needed")
    t0 = time.monotonic()
    r = None
    if not (size and have == size):            # a .part already whole (an earlier attempt stopped at the md5): no GET
        with open(part, "ab" if have else "wb") as f:
            sink = _Sink(f, dest_dir)
            try:
                r = _get(url, headers={"Range": f"bytes={have}-"} if have else {}, sink=sink)
            except _tp.Unavailable:
                if not sink.full:
                    raise
        if sink.full:
            part.unlink()
            raise RuntimeError(f"{name}: less than {MIN_FREE_BYTES / 1e9:.0f} GB free: stopped, .part deleted")
    wall = round(time.monotonic() - t0, 1)
    got = part.stat().st_size
    if r is not None and have and r.status != 206:
        part.unlink()
        raise RuntimeError(f"asked to resume at {have} bytes, got HTTP {r.status}: .part deleted, not retried")
    if size and got != size:
        raise RuntimeError(f"{name}: {got} of {size} bytes (kept as .part; the next run resumes)")
    t1 = time.monotonic()
    sum_ = md5_of(str(part))
    if sum_ != md5:
        part.unlink()
        raise RuntimeError(f"{name}: md5 {sum_} != published {md5}: .part deleted")
    os.replace(part, dest)
    return {"file": str(dest), "bytes": got, "resumed_from": have, "download_s": wall,
            "mb_per_s": round((got - have) / 1e6 / wall, 1) if wall else None, "md5": md5,
            "md5_s": round(time.monotonic() - t1, 1)}


def cut(planet: str, poly: str, out: str) -> dict:
    """The US out of the planet with osmium-tool (`osmium extract`, complete_ways: a way crossing the border keeps
    all its nodes; the planet's replication timestamp copied into the header, which osm_build reads as osm_date).
    Written as <out>.part, renamed when whole; a failure deletes the .part. No network."""
    tmp = out + ".part"
    t0 = time.monotonic()
    p = subprocess.run([OSMIUM, "extract", "--polygon", poly, "--strategy", "complete_ways", "--overwrite",
                        "--output-format", "pbf", "--output-header", "osmosis_replication_timestamp!",
                        "--output", tmp, planet], capture_output=True, text=True, check=False, timeout=CUT_TIMEOUT_S)
    if p.returncode != 0 or not os.path.exists(tmp):
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError(f"osmium extract exited {p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    os.replace(tmp, out)
    return {"file": out, "bytes": os.path.getsize(out), "cut_s": round(time.monotonic() - t0, 1)}


def us_name(planet_name: str) -> str:
    """The US cut's file name for a planet: planet-261207.osm.pbf -> us-261207.osm.pbf (the date is the planet's)."""
    return f"{REGION}-{_PLANET.match(planet_name).group(1)}.osm.pbf"


def cut_us(planet: Path, md5: str, poly: str, osm_dir: Path = OSM_DIR, delete_planet: bool = True) -> tuple[str, dict]:
    """Cut the US out of a verified planet into osm_dir, write the cut's own md5 beside it (so a later run can build
    from it with nothing sent), and delete the planet and its .md5 when delete_planet. Without room for the cut it is
    not started, and a downloaded planet is deleted."""
    name = us_name(planet.name)
    out = osm_dir / name
    free, need = shutil.disk_usage(osm_dir).free, int(planet.stat().st_size * US_SHARE) + SPARE_BYTES
    if free < need:
        if delete_planet:
            planet.unlink()
        raise RuntimeError(f"not enough disk for the cut: {free / 1e9:.1f} GB free, {need / 1e9:.1f} GB needed")
    c = cut(str(planet), poly, str(out))
    t1 = time.monotonic()
    sum_ = md5_of(str(out))
    Path(str(out) + ".md5").write_text(f"{sum_}  {name}\n")
    rep = {**c, "md5": sum_, "md5_s": round(time.monotonic() - t1, 1), "planet": planet.name,
           "planet_bytes": planet.stat().st_size, "planet_md5": md5}
    if delete_planet:
        planet.unlink()
        side = Path(str(planet) + ".md5")
        if side.exists():
            side.unlink()
        rep["planet_deleted"] = True
    return name, rep


# ------------------------------------------------------------------------------------------- build, switch
def build(pbf: str, poly: str, out: str) -> dict:
    """osm_build.build_extract in the pyosmium side environment (no network)."""
    p = subprocess.run([OSM_PY, "-m", "dealfinder.atlas.osm_build", "--pbf", pbf, "--poly", poly, "--out", out],
                       cwd=str(V.ROOT), capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"extract-build exited {p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def _dated_name(meta: dict, fallback: str) -> str:
    m = _DATED.match(str(meta.get("source") or ""))
    return f"osm_extract-{m.group(1)}.sqlite" if m else fallback


def switch(link: str, new: str, state_dir: Path = EXTRACTS) -> dict:
    """Point `link` at `new` with one atomic rename. A plain file at `link` (the extract before this job) is first
    copied beside the dated extracts, so it stays the rollback. Records current / previous in state_dir."""
    state_dir.mkdir(parents=True, exist_ok=True)
    prev = None
    if os.path.islink(link):
        prev = os.path.realpath(link)
    elif os.path.exists(link):
        prev = str(state_dir / _dated_name(_meta(link), "osm_extract-previous.sqlite"))
        if os.path.realpath(prev) != os.path.realpath(new) and not os.path.exists(prev):
            shutil.copy2(link, prev + ".part")
            os.replace(prev + ".part", prev)
    tmp = f"{link}.new-{os.getpid()}"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(os.path.abspath(new), tmp)
    os.replace(tmp, link)
    if prev and os.path.realpath(prev) != os.path.realpath(new):
        (state_dir / "previous").write_text(prev + "\n")
    (state_dir / "current").write_text(os.path.abspath(new) + "\n")
    return {"link": link, "now": os.path.realpath(link), "previous": prev}


def rollback(link: str = LINK, state_dir: Path = EXTRACTS) -> dict:
    p = state_dir / "previous"
    prev = p.read_text().strip() if p.exists() else ""
    if not prev or not os.path.exists(prev):
        raise RuntimeError(f"no previous extract recorded in {p}")
    return switch(link, prev, state_dir)


def prune(state_dir: Path = EXTRACTS, osm_dir: Path = OSM_DIR, keep_pbf: bool = True) -> list[str]:
    """After a switch: dated extracts other than current and previous, and PBFs other than the newest (none when
    keep_pbf is False), are deleted. Nothing outside these two folders, and no .part, is touched."""
    keep = {os.path.realpath((state_dir / k).read_text().strip()) for k in ("current", "previous")
            if (state_dir / k).exists()}
    gone = []
    for f in state_dir.glob("osm_extract-*.sqlite"):
        if os.path.realpath(f) not in keep:
            f.unlink()
            gone.append(str(f))
    pbfs = sorted((f for f in osm_dir.glob(f"{REGION}-*.osm.pbf") if _DATED.match(f.name)), key=lambda f: f.name)
    for f in pbfs[:-1] if keep_pbf else pbfs:
        f.unlink()
        gone.append(str(f))
        md5 = Path(str(f) + ".md5")
        if md5.exists():
            md5.unlink()
    return gone


# --------------------------------------------------------------------------------------------------- the run
def _local_pbf(pbf: str, md5: str | None) -> tuple[str, dict]:
    """A PBF fetched by a person (a browser, or curl): checked against the md5 its source publishes beside it (--md5,
    else <file>.md5 next to it). No network."""
    p = Path(pbf)
    if not md5:
        side = Path(str(p) + ".md5")
        if not side.exists():
            raise RuntimeError(f"no checksum: pass --md5 or put the source's {p.name}.md5 beside the file")
        md5 = side.read_text().split()[0]
    t0 = time.monotonic()
    got = md5_of(str(p))
    if got != md5.lower():
        raise RuntimeError(f"{p.name}: md5 {got} != published {md5}")
    return p.name, {"file": str(p), "bytes": p.stat().st_size, "local": True, "md5": got,
                    "md5_s": round(time.monotonic() - t0, 1)}


def run(force: bool = False, do_switch: bool = True, link: str = LINK, areas_db: str = AREAS_DB,
        max_drop_pct: float = MAX_DROP_PCT, out_dir: Path = EXTRACTS, keep_pbf: bool = True,
        pbf: str | None = None, md5: str | None = None, poly: str | None = None) -> int:
    """One rebuild (module doc). pbf: a file already on disk (no download). Exit codes: 0 done or not due,
    1 the new extract failed validation (kept to the side, not switched), 3 the source refused (robots.txt, an HTTP
    refusal) or is unavailable: nothing retried, 4 another failure."""
    t0 = time.monotonic()
    rep: dict = {"link": link, "switch": do_switch}
    cur = info(link) if os.path.exists(link) else None
    rep["current"] = cur
    if cur and not force and (cur["age_days"] or 0) < MIN_AGE_DAYS:
        _log("not due", age_days=cur["age_days"], min_age_days=MIN_AGE_DAYS)
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    OSM_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if pbf:
            name, dl = _local_pbf(pbf, md5)
            if not poly:
                side = Path(pbf).with_name(f"{REGION}.poly")
                poly = str(side) if side.exists() else POLY
            if not os.path.exists(poly):
                raise RuntimeError(f"no boundary file {poly}: pass --poly")
            _log("local file", **dl, poly=poly)
            if _PLANET.match(name):            # a planet on disk: cut the US out, leave the person's file in place
                name, c = cut_us(Path(pbf), dl["md5"], poly, OSM_DIR, delete_planet=False)
                _log("cut", **c)
                dl = {**dl, "cut": c, "file": str(OSM_DIR / name)}
        elif _recorded_pbf():
            # (review of #85) the recorded download is on disk with its .md5 (a build or switch failed after it):
            # build from it, nothing is sent
            name, dl = _local_pbf(str(_recorded_pbf()), None)
            poly = poly or POLY
            _log("recorded download on disk: built from it, nothing sent", **dl)
        else:
            why = claim_attempt()
            if why:
                _log("not attempted (download limits)", why=why, state=str(STATE))
                return 0
            poly = poly or POLY
            if not os.path.exists(poly):
                raise RuntimeError(f"no boundary file {poly}")
            planet, md5 = find_dated(osm_dir=OSM_DIR)
            gone = drop_other_planets(planet, OSM_DIR)
            _log("source", file=f"{BASE}/{planet_key(planet)}", md5=md5, dropped=gone or None)
            dl = download(planet, md5, OSM_DIR)
            _log("downloaded", **dl)
            (OSM_DIR / f"{planet}.md5").write_text(f"{md5}  {planet}\n")
            name, c = cut_us(OSM_DIR / planet, md5, poly, OSM_DIR)
            record_success(name)
            _log("cut", **c)
            dl = {**dl, "cut": c, "file": str(OSM_DIR / name)}
    except (_tp.Unavailable, OSError) as e:
        _log("source refused or unavailable: stopped, not retried", error=f"{type(e).__name__}: {e}"[:300],
             hint="a robots.txt refusal stands (thirdparty.ROBOTS); a PBF fetched by a person can be built with "
                  "--pbf FILE (its .md5 beside it)" if isinstance(e, _tp.RobotsDisallow) else None)
        return 3
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        _log("download, checksum or cut failed", error=str(e)[:300])
        return 4
    rep["download"] = dl
    m = _DATED.match(name)
    tag = m.group(1) if m else datetime.now(timezone.utc).strftime("%y%m%d")
    new = str(out_dir / f"osm_extract-{tag}.sqlite")
    if cur and os.path.realpath(link) == os.path.realpath(new):
        _log("the link already points at this extract", file=new)
        return 0
    try:
        b = build(dl["file"], poly, new)
    except RuntimeError as e:
        _log("build failed", error=str(e)[:600])
        return 4
    rep["build"] = b
    _log("built", file=new, **b)
    areas = areas_from_db(areas_db) if os.path.exists(areas_db) else []
    if cur:
        cmp_ = compare(link, new, areas, max_drop_pct)
        rep["compare"] = cmp_
        for r in cmp_["areas"]:
            _log("area", **r)
        _log("whole file", **cmp_["total"], ok=cmp_["ok"], why=cmp_["why"])
    else:
        cmp_ = {"ok": True}
    rep["new"] = info(new)
    rpt = out_dir / f"report-{tag}.json"
    rc = 0
    if not cmp_["ok"]:
        _log("validation failed: not switched; the new extract stays beside the old one", file=new, why=cmp_["why"])
        rc = 1
    elif do_switch:
        rep["switched"] = switch(link, new, out_dir)
        rep["pruned"] = prune(out_dir, OSM_DIR, keep_pbf)
        _log("switched", **rep["switched"], pruned=rep["pruned"])
    else:
        _log("validated; not switched (--no-switch)", file=new)
    rep["wall_s"] = round(time.monotonic() - t0, 1)
    rpt.write_text(json.dumps(rep, indent=1))
    _log("report", file=str(rpt), wall_s=rep["wall_s"])
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.osm_extract", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="rebuild when due: download, verify, build beside, validate, switch")
    r.add_argument("--force", action="store_true", help="rebuild whatever the current extract's age")
    r.add_argument("--no-switch", action="store_true", help="build and validate only; the link is left as it is")
    r.add_argument("--link", default=LINK)
    r.add_argument("--areas-db", default=AREAS_DB, help="the store whose onboarded_area rows are validated (read-only)")
    r.add_argument("--max-drop-pct", type=float, default=MAX_DROP_PCT)
    r.add_argument("--out-dir", default=str(EXTRACTS))
    r.add_argument("--delete-pbf", action="store_true", help="after a switch, delete the new PBF too")
    r.add_argument("--pbf", help="build from this PBF on disk (a US file, or a planet-YYMMDD.osm.pbf, which is cut "
                                 "first) instead of downloading")
    r.add_argument("--md5", help="the published md5 of --pbf (default: <pbf>.md5 beside it)")
    r.add_argument("--poly", help="the boundary .poly (default: us.poly beside --pbf, else data/seed/us.poly)")
    rb = sub.add_parser("rollback", help="point the link back at the previous extract")
    rb.add_argument("--link", default=LINK)
    i = sub.add_parser("info", help="one extract file's date, size and counts")
    i.add_argument("path", nargs="?", default=LINK)
    c = sub.add_parser("compare", help="venue counts per onboarded area, two extracts")
    c.add_argument("old")
    c.add_argument("new")
    c.add_argument("--areas-db", default=AREAS_DB)
    c.add_argument("--max-drop-pct", type=float, default=MAX_DROP_PCT)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run(a.force, not a.no_switch, a.link, a.areas_db, a.max_drop_pct, Path(a.out_dir), not a.delete_pbf,
                   a.pbf, a.md5, a.poly)
    if a.cmd == "rollback":
        print(json.dumps(rollback(a.link)))
        return 0
    if a.cmd == "info":
        print(json.dumps(info(a.path)))
        return 0
    res = compare(a.old, a.new, areas_from_db(a.areas_db), a.max_drop_pct)
    print(json.dumps(res, indent=1))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
