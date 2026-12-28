"""(2026-12-22, docs/DECISIONS.md "Only the site's own word is a refusal") `jobs walls`: hosts that wait behind a wall.

An "are you human" page or a firewall's page is nobody telling us to stop, and we never try to get past one. Such a host
waits (its refusal ladder state, livefetch: kind 'wall', no end): no job asks it, until the site or the company that
builds or hosts it says yes. The state holds the wall's kind (livefetch.WALLS) and the builder where known.

  jobs walls                           how many wait, by builder and kind of wall. Store only.
  jobs walls --name-builders [--dns F] read each host's DNS name (F first: {host: [canonical names and addresses]}) and
                                       tell its builder (data/seed/site_builders.json); --apply stores it. No site is asked.
  jobs walls --open --builder B [--wall K] --yes "who said so, when"
                                       after a yes: open FEW of the group's hosts to the normal reading path, GROW times as
                                       many on each later call. Dry run unless --apply. It opens no more while under
                                       READ_SHARE of the opened ones have been read; when over REFUSED_SHARE of those were
                                       refused again it stops, and those not yet read wait again.
                                       `jobs unreached --undo --log F` takes a step back.

A builder's yes covers its wall only: a host with an opt-out, a robots.txt rule, terms, a "stay away" or three counted
refusals is not in the group (fetch_cause.refusals). A wall counts as no refusal; an opened host keeps those counted before."""
from __future__ import annotations

import json
import socket
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import store
from .site_finder import DNS_THREADS

FEW, GROW, READ_SHARE, REFUSED_SHARE = 10, 5, 0.8, 0.1
# walls that are the hosting company's own, whoever built the site
WALL_OWNER = {"sg-captcha": "SiteGround", "vercel challenge": "Vercel"}
SEED = Path(__file__).resolve().parents[2] / "data" / "seed" / "site_builders.json"


def waiting() -> dict[str, dict]:
    from .. import livefetch as lf
    return {k: s for k, s in lf.ladder_all().items() if s.get("kind") == "wall" and float(s.get("until") or 0) >= lf.FOREVER}


def kind_of(s: dict) -> str:
    from .. import livefetch as lf
    return next((w for w in lf.WALLS if w in str(s.get("why") or "")), "unclear")


def dns_of(host: str) -> list[str]:
    """The canonical name and addresses of a host; [] when it has none. Tests replace this."""
    try:
        got = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, flags=socket.AI_CANONNAME)
    except (OSError, UnicodeError):
        return []
    return [x for g in got for x in (g[3], g[4][0]) if x]


def builder_of(records: list[str], builders: dict) -> str | None:
    names = [r.lower().rstrip(".") for r in records]
    for b, sign in builders.items():
        if any(n in sign["addresses"] or any(n == s or n.endswith("." + s) for s in sign["names"]) for n in names):
            return b
    return None


def name_builders(held: dict[str, dict], dns: dict | None = None) -> dict[str, str]:
    """{host: builder} of the waiting hosts whose builder is known and not stored yet."""
    builders = json.loads(SEED.read_text())["builders"]
    dns = dict(dns or {})
    todo = [k for k in held if k.split("/")[0] not in dns and kind_of(held[k]) not in WALL_OWNER]
    with ThreadPoolExecutor(DNS_THREADS) as ex:
        dns.update(zip([k.split("/")[0] for k in todo], ex.map(lambda k: dns_of(k.split("/")[0]), todo)))
    out = {}
    for k, s in held.items():
        b = WALL_OWNER.get(kind_of(s)) or builder_of(dns.get(k.split("/")[0]) or [], builders)
        if b and s.get("builder") != b:
            out[k] = b
    return out


def step(con, group: str, held: dict[str, dict], limit: int = 0) -> dict:
    """What the next call opens of a group: {opened, read, refused, open: [hosts], close: [hosts], say}."""
    from .. import livefetch as lf
    mine = {k: s for k, s in lf.ladder_all().items() if (s.get("opened") or {}).get("group") == group}
    asked: dict[str, bool] = {}               # host -> read since it was opened; only hosts with a row to read
    rows: set[str] = set()
    for url, at, h in con.execute("SELECT url, checked_at, interval_h FROM page_watch WHERE scope='venue' AND "
                                  "outcome IS NOT NULL"):
        kh, path = lf._rest_keys(url)
        k = path or kh
        rows.add(k)
        if k in mine:
            since = datetime.fromtimestamp(mine[k]["opened"]["at"], timezone.utc).isoformat(timespec="seconds")
            asked[k] = asked.get(k, False) or bool(h) and (at or "") > since
    refused = {k for k, s in mine.items() if float(s.get("at") or 0) > s["opened"]["at"]}
    read = refused | {k for k, done in asked.items() if done}
    out = {"opened": len(mine), "read": len(read), "refused": len(refused), "open": [], "close": []}
    if len(refused) > max(1, REFUSED_SHARE * len(read)):
        out["close"] = sorted(set(mine) - read)
        out["say"] = f"stopped: {len(refused)} of {len(read)} read were refused again; no more are opened"
    elif len(read) < READ_SHARE * len(asked):
        out["say"] = f"wait: {len(read)} of {len(asked)} opened have been read"
    else:
        n = len(mine) * GROW or FEW
        fresh = [k for k in held if k not in mine]         # (one refused again after the yes waits; it is not tried twice)
        out["open"] = sorted(fresh, key=lambda k: (k not in rows, k))[:min(n, limit or n)]
        out["say"] = f"opens {len(out['open'])} of {len(fresh)} waiting" if out["open"] else "none of this group waits"
    return out


def apply_step(con, group: str, held: dict[str, dict], todo: dict, yes: str, log: str) -> dict:
    """Open todo['open'] (their pages made due like `jobs unreached` does) or close todo['close']. Commits."""
    from .. import livefetch as lf
    from . import unreached
    now = time.time()
    if todo["close"]:
        everyone = lf.ladder_all()
        lf.ladder_put({k: {**everyone[k], "kind": "wall", "until": lf.FOREVER, "at": round(now, 1), "opened": None,
                           "why": f"{lf.WALL_WHY} ({kind_of(everyone[k])})", "by": "jobs walls: refusals rose"} for k in todo["close"]})
        return {"waiting_again": len(todo["close"])}
    if not todo["open"]:
        return {}
    new = {k: {**held[k], "kind": "refusal", "until": round(now - 1, 1), "cleared": round(now, 3), "by": f"yes: {yes}"[:120],
               "opened": {"group": group, "at": round(now, 1)}} for k in todo["open"]}
    rows = unreached.due(con, only=set(new))
    for r in rows:
        r["found"] = "yes"
    with open(log, "a") as fh:
        for k, s in new.items():
            fh.write(json.dumps({"kind": "ladder", "key": k, "before": held[k], "after": s}) + "\n")
    lf.ladder_open(new)
    return {"hosts_opened": len(new), **unreached.apply(con, rows, log, reopen_min=1)}


def add_parser(sub) -> None:
    x = sub.add_parser("walls", help="(2026-12-22, atlas/walls.py) hosts waiting behind an \"are you human\" or firewall "
                                     "page, by builder; --open opens a group after its company's yes, a few at first")
    x.add_argument("--name-builders", action="store_true")
    x.add_argument("--dns", metavar="FILE", help="{host: [names and addresses]} already looked up")
    x.add_argument("--open", action="store_true")
    x.add_argument("--builder")
    x.add_argument("--wall", help="only this kind of wall")
    x.add_argument("--yes", metavar="WHO", help="who allowed it, and when (kept with each host)")
    x.add_argument("--max-hosts", type=int, default=0)
    x.add_argument("--apply", action="store_true")
    x.add_argument("--log", default=None)


def cli(a) -> int:
    from .. import livefetch as lf
    from . import fetch_cause, onboard, refresh, watch
    con = store.connect()
    if a.wall and a.wall not in lf.WALLS:
        print(json.dumps({"error": f"--wall is one of {list(lf.WALLS)}"}))
        return 2
    held = waiting()
    if a.name_builders:
        found = name_builders(held, json.loads(open(a.dns).read()) if a.dns else None)
        if a.apply:
            now = round(time.time(), 1)
            lf.ladder_put({k: {**held[k], "builder": b, "at": now} for k, b in found.items()})
            watch.ladder_sync(con)
        print(json.dumps({"mode": "apply" if a.apply else "dry-run", "waiting": len(held), "named": dict(Counter(found.values()))}, indent=1))
        return 0
    if not a.open:
        print(json.dumps({"waiting": len(held), "by_wall": dict(Counter(map(kind_of, held.values())).most_common()),
                          "by_builder": dict(Counter(s.get("builder") or "not known" for s in held.values()).most_common())}, indent=1))
        return 0
    if not a.builder or a.apply and not a.yes:
        print(json.dumps({"error": "--open needs --builder, and --apply needs --yes \"who, when\""}))
        return 2
    group = " / ".join(x for x in (a.builder, a.wall) if x)
    said = fetch_cause.refusals(con)
    held = {k: s for k, s in held.items() if s.get("builder") == a.builder and
            (not a.wall or kind_of(s) == a.wall) and said.get(k, "wall") == "wall"}
    todo = step(con, group, held, a.max_hosts)
    res = {"mode": "apply" if a.apply else "dry-run", "group": group, "waiting": len(held), **todo,
           "open": len(todo["open"]), "close": len(todo["close"]), "first": todo["open"][:10]}
    if a.apply:
        log = a.log or str(store.DB.parent / "logs" / f"walls-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl")
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="walls") as ok:
                if not ok:
                    raise onboard.Busy("a refresh is running (meta refresh:lock)")
                res.update(apply_step(con, group, held, todo, a.yes, log))
            watch.ladder_sync(con)
        except onboard.Busy as ex:
            res["error"] = f"busy: {ex}"
    print(json.dumps(res, indent=1, default=str))
    return 1 if res.get("error") else 3 if todo["say"].startswith("stopped") else 0

