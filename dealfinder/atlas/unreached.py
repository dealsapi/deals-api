"""(2026-12-22, docs/DECISIONS.md "No answer is not a dead site", "Only the site's own word is a refusal")
`jobs unreached`: sites that told us nothing or to wait, made due for the normal screen when their time has come.

screen.save_none dates every such site (page_watch screened_none, error in screen.AGAIN) on one schedule,
screen.AGAIN_D. This job takes the due ones (no request is sent to any site: DNS lookups only, site_finder.DNS_THREADS
at a time):

  * the name resolves: due now (interval_h 0). Its failed website check is removed (it would be reused for 7 days), and
    an onboarded area holding REOPEN_MIN or more of them is taken again by `jobs national` in its own order (meta
    reopen:<area>, national.reopened). The sites of an area with fewer are read when the loop next takes it;
  * no such name: counted as one more failure, on the same schedule;
  * the lookup itself failed: nothing is written.

--backlog adds, before their 30 days are over, the sites labelled before the schedule existed (the old fixed clock), and those labelled
'refused' or 'robots' whose stored cause (fetch_cause) is not the site's word (livefetch.said): a robots.txt that gave a
5xx, looped or was over our cap, our own queue, a throttle. Never touched: a page that was read (parked, closed,
not_own_site), and a host that is never asked (fetch_cause.refusals: opt-out, terms, robots.txt, told to stay
away, refused three times) or waits behind a wall (`jobs walls`), whatever its label. A host that blocked us once or twice waits for its 30 days, backlog
or not. One whose refusal has no stored reason is made due once: what it says is stored, counted and decides.
Order: the areas as `jobs national` takes them (its pinned areas, then by population), newest verdict first.
--priority takes only the areas marked `priority` in national's list (national.FIRST, data/seed/national_first.json), in
its order; --area only those named, in the order given. Either reopens an area for a single site. --max-sites cuts it.

  --redirects        only the sites lost to the redirect limit, due or not (once, after it went from 3 to 10).
  (default)          dry run: looks the names up, prints the counts, writes nothing.
  --apply [--log F]  every row is appended to F before it changes, a commit each BATCH. Stopped half way, run it again:
                     what was written is no longer due.
  --undo --log F     puts back each row still as --apply left it.
  --sample N         asks N random labelled sites once and stores how many are readable after all: "falsely marked"
                     (sample below). The morning runs it on Sundays; `jobs coverage` prints it.

Known names (livefetch.KNOWN_NAMES) are asked after each batch that had a failure; when none resolves the job stops and
that batch is not used (exit 3)."""
from __future__ import annotations

import asyncio
import json
import os
import random
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import screen, store
from .site_finder import DNS_THREADS

BATCH = 500
REOPEN_MIN = 5
SAMPLE_KEY = "falsely_marked"         # meta: the last --sample's sentence
_COLS = ("error", "checks", "interval_h", "next_due")


def lookup(host: str) -> str:
    """'yes', 'no' (no such name) or 'unsure'. Tests replace this."""
    from .. import livefetch as lf
    try:
        return "yes" if socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM) else "unsure"
    except OSError as e:
        return "no" if lf.no_such_name(e) else "unsure"
    except UnicodeError:
        return "no"


def answers(host: str) -> bool:
    return lookup(host) == "yes"


def distrust(missed: list[str]) -> str | None:
    """Why this batch's failed lookups cannot be believed, or None. The arguments are those of steady.check_batch
    (PR #367): once it is merged, `steady.check_batch(missed, answers, lf.KNOWN_NAMES)` replaces the test below."""
    from .. import livefetch as lf
    if missed and not any(map(answers, lf.KNOWN_NAMES)):
        return "known names do not resolve"
    return None


def priority_areas(con) -> list[str]:
    """The onboarded areas marked `priority` in national.FIRST, in the file's order."""
    from . import national
    names = dict(con.execute("SELECT area_key, name FROM onboarded_area").fetchall())
    return [names[a["key"]] for a in national.first_areas() if a.get("priority") and a["key"] in names]


def due(con, backlog: bool = False, areas: list[str] | None = None, now: str | None = None,
        refused: list | None = None, only: set[str] | None = None, redirects: bool = False) -> list[dict]:
    """The rows to look up, in order, each with `area` (the first onboarded area holding it) and `areas` (all). A host
    that is never asked, or whose 30 days are not over, is not among them (added to `refused`).
    redirects: the labelled rows whose stored cause is the redirect limit, due or not, and no other.
    only: every labelled row of these hosts instead (`jobs walls --open`)."""
    from .. import livefetch as lf
    from . import fetch_cause, national, onboard, venues, watch
    now = now or store.now_iso()
    again = ",".join(map(repr, screen.AGAIN))
    # interval_h 0: already found and waiting for the screen; watch.SCREENED_NONE_H exactly: the old fixed clock (30 days,
    # then due like any other)
    q = f"(p.error IN ({again}, 'refused') AND p.interval_h > 0 AND p.next_due <= :now)"
    if backlog:
        q += f" OR (p.interval_h = :old AND p.error IN ({again}, 'refused', 'robots'))"
    if redirects:
        q = (f"p.error IN ({again}) AND p.interval_h > 0 AND p.url IN "
             "(SELECT url FROM fetch_cause WHERE stage='redirects')")
    if only is not None:
        q = f"p.error IN ({again}, 'refused', 'robots') AND p.interval_h > 0"
    rows = [dict(r) for r in con.execute(
        "SELECT p.url, p.owner, p.checked_at, p.error, p.checks, p.interval_h, p.next_due, v.website, v.lat, v.lon "
        "FROM page_watch p LEFT JOIN venues v ON v.venue_id=p.owner "
        f"WHERE p.scope='venue' AND p.outcome='screened_none' AND ({q})", {"now": now, "old": watch.SCREENED_NONE_H})]
    said = fetch_cause.refusals(con) if only is None else {}
    kept = []
    for r in rows:
        if only is not None:
            r["group"] = None
            if only & set(lf._rest_keys(r["url"])):
                kept.append(r)
            continue
        got = {said.get(k) for u in (r["url"], r["website"]) if u for k in (*lf._rest_keys(u), lf.page_key(u)) if k} - {None}
        r["group"] = min(got, key=fetch_cause.GROUPS.index) if got else None
        if r["group"] not in fetch_cause.NEVER and not lf.blocked(r["url"]) and \
                not lf.resting(r["url"]) and (r["group"] != "blocked" or r["next_due"] <= now):
            kept.append(r)
        elif refused is not None:
            refused.append(r)
    rows = kept
    try:
        rank = {c["key"]: i for i, c in enumerate(national.load_queue(build=False)["queue"])}
    except (OSError, ValueError, KeyError):
        rank = {}
    names, of_tile = {}, {}
    for key, name, tiles in con.execute("SELECT area_key, name, tiles FROM onboarded_area"):
        names[key] = name
        for t in json.loads(tiles or "[]"):
            of_tile.setdefault(t, []).append(key)
    if areas:
        rank = {k: areas.index(k if k in areas else n) for k, n in names.items() if k in areas or n in areas}
    last = len(rank)
    shapes: dict = {}

    def inside(k: str, r: dict) -> bool:
        if k not in shapes:
            try:
                shapes[k] = onboard.resolve(k if k.startswith(("census:", "bbox:")) else names[k], fetch=False)
            except (ValueError, OSError):
                shapes[k] = None
        return shapes[k] is None or shapes[k].covers(r["lat"], r["lon"])
    out = []
    for r in rows:
        r["areas"] = sorted((k for k in of_tile.get(venues.tile_of(r["lat"], r["lon"]), ()) if inside(k, r))
                            if r["lat"] is not None else (), key=lambda k: rank.get(k, last))
        if areas:
            r["areas"] = [k for k in r["areas"] if k in rank]
            if not r["areas"]:
                continue
        r["area"] = names[r["areas"][0]] if r["areas"] else None
        r["rank"] = rank.get(r["areas"][0], last) if r["areas"] else last + 1
        out.append(r)
    out.sort(key=lambda r: r["checked_at"] or "", reverse=True)
    out.sort(key=lambda r: r["rank"])
    return out


def look_up(rows: list[dict]) -> str | None:
    """Set r["found"] on each row; the reason when the known names stopped answering (the batch then stays unset)."""
    from .. import livefetch as lf
    seen: dict[str, str] = {}
    with ThreadPoolExecutor(DNS_THREADS) as ex:
        for i in range(0, len(rows), BATCH):
            part = rows[i:i + BATCH]
            hosts = sorted({lf.host_of(r["url"]) for r in part} - set(seen) - {""})
            got = dict(zip(hosts, ex.map(lookup, hosts)))
            if why := distrust([h for h in hosts if got[h] != "yes"]):
                return why
            seen.update(got)
            for r in part:
                r["found"] = seen.get(lf.host_of(r["url"]), "no")
    return None


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _change(r: dict, now: datetime) -> dict | None:
    """The new values of a looked-up row's _COLS, or None."""
    def at(days):
        return _iso(now + timedelta(days=days))
    from . import watch
    n = 0 if r["interval_h"] == watch.SCREENED_NONE_H else int(r["checks"] or 0)     # (the old clock counted other things)
    if r.get("found") == "yes":
        return {"error": "unreached", "checks": n, "interval_h": 0, "next_due": at(0)}
    if r.get("found") == "no":
        label, h = screen.again("unreached", n + 1)
        return {"error": label, "checks": n + 1, "interval_h": h, "next_due": at(h / 24)}
    return None


def apply(con, rows: list[dict], log: str, now: datetime | None = None, reopen_min: int | None = None) -> dict:
    """Write the looked-up rows (the caller holds the locks). A row changed since it was chosen is left alone."""
    now, reopen_min = now or datetime.now(timezone.utc), reopen_min or REOPEN_MIN
    out = {"made_due": 0, "no_such_name": 0, "changed_meanwhile": 0, "checks_removed": 0, "areas_reopened": 0, "log": log}
    checks: dict[str, list] = {}
    for f in con.execute("SELECT * FROM venue_facts WHERE field='site_check' AND value LIKE 'fail:%'"):
        checks.setdefault(f["release"], []).append(dict(f))
    held: dict[str, int] = {}
    os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
    with open(log, "a") as fh:
        def put(**e):
            fh.write(json.dumps(e, default=str) + "\n")
        for i in range(0, len(rows), BATCH):
            for r in rows[i:i + BATCH]:
                new = _change(r, now)
                if new is None:
                    continue
                old = {k: r[k] for k in _COLS}
                cur = con.execute(f"SELECT checked_at, {', '.join(_COLS)} FROM page_watch WHERE url=?", (r["url"],)).fetchone()
                if cur is None or tuple(cur) != (r["checked_at"], *old.values()):
                    out["changed_meanwhile"] += 1
                    continue
                put(kind="page", url=r["url"], checked_at=r["checked_at"], before=old, after=new)
                con.execute(f"UPDATE page_watch SET {', '.join(k + '=?' for k in _COLS)} WHERE url=?",
                            (*new.values(), r["url"]))
                if r["found"] == "no":
                    out["no_such_name"] += 1
                    continue
                out["made_due"] += 1
                for f in checks.pop(r["website"], ()):
                    put(kind="check", row=f)
                    con.execute("DELETE FROM venue_facts WHERE venue_id=? AND field='site_check' AND layer=? AND release=?",
                                (f["venue_id"], f["layer"], f["release"]))
                    out["checks_removed"] += 1
                for a in r["areas"]:
                    held[a] = held.get(a, 0) + 1
                    if held[a] == reopen_min:
                        put(kind="area", key=f"reopen:{a}", at=_iso(now))
                        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"reopen:{a}", _iso(now)))
                        out["areas_reopened"] += 1
            fh.flush()
            con.commit()
    return out


def sample(con, n: int, seed: int | None = None) -> str:
    """Ask n random sites of screen.AGAIN once each, by the website check's own reader and limits: the share that is
    readable is "falsely marked". A host with a refusal on record is never asked nor counted. The sentence it returns is
    kept in meta SAMPLE_KEY for `jobs coverage`; no label changes (a readable site comes back on its schedule). Commits."""
    from .. import livefetch as lf
    from . import discover, eval_stats, fetch_cause, layers
    stop = fetch_cause.refusals(con)
    marked = [u for u, in con.execute("SELECT url FROM page_watch WHERE scope='venue' AND outcome='screened_none' AND error "
                                      f"IN ({','.join('?' * len(screen.AGAIN))})", screen.AGAIN)
              if not any(k in stop for k in lf._rest_keys(u))]
    random.Random(seed).shuffle(marked)
    picked = [u for u, _ in zip((u for u in marked if not (lf.blocked(u) or lf.resting(u))), range(n))]
    pages: dict = {}

    async def go():
        sem = asyncio.Semaphore(layers.CHECK_CONCURRENCY)
        async with layers._factory() as get:
            async def one(u):
                async with sem:
                    p = await get(u, time.monotonic() + 30.0)
                if not p.own_wait and p.unreached != "dns_unsure":       # (never sent, by our own queue or lookup)
                    pages[u] = p
            await asyncio.gather(*map(one, picked))
    lf.run(go())
    sites = len({discover._site_key(w) for w, in con.execute("SELECT website FROM venues WHERE COALESCE(website, '')!=''")})
    if not pages:
        r = con.execute("SELECT v FROM meta WHERE k=?", (SAMPLE_KEY,)).fetchone()
        return r[0] if r else "nothing was asked"
    good = sum(layers.unusable(p, u) is None for u, p in pages.items())
    share, lo, hi = eval_stats.wilson(good, len(pages))
    low, high = (round(100 * x * len(marked) / max(sites, 1), 2) for x in (lo, hi))
    line = (f"Falsely marked sites ({store.now_iso()[:10]}): about {round(share * len(marked)):,} of {sites:,} with a website, "
            f"{low} to {high}% (target below 1%); {good} of {len(pages)} asked were readable, of {len(marked):,} marked")
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (SAMPLE_KEY, line))
    con.commit()
    return line


def undo(con, log: str) -> dict:
    """Put back what is still as --apply left it, last change first. Commits."""
    out = {"pages": 0, "checks": 0, "areas": 0, "changed_since": 0}
    same = " AND ".join(f"{k} IS ?" for k in _COLS)
    walls: dict = {}
    for e in reversed([json.loads(x) for x in open(log) if x.strip()]):
        if e["kind"] == "page":
            n = con.execute(f"UPDATE page_watch SET {', '.join(k + '=?' for k in _COLS)} WHERE url=? AND checked_at=? AND {same}",
                            (*e["before"].values(), e["url"], e["checked_at"], *e["after"].values())).rowcount
            out["pages" if n else "changed_since"] += 1
        elif e["kind"] == "check":
            f = e["row"]
            n = con.execute(f"INSERT INTO venue_facts ({','.join(f)}) SELECT {','.join('?' * len(f))} WHERE NOT EXISTS "
                            "(SELECT 1 FROM venue_facts WHERE venue_id=? AND field='site_check')",
                            (*f.values(), f["venue_id"])).rowcount
            out["checks" if n else "changed_since"] += 1
        elif e["kind"] == "ladder":                          # (`jobs walls --open`, watch.ladder_sync's first marks)
            from .. import livefetch as lf
            n = lf.ladder_get(e["key"]) == e["after"]
            if n:
                walls[e["key"]] = {**e["before"], "at": round(time.time(), 1)}
            out["ladder" if n else "changed_since"] = out.get("ladder" if n else "changed_since", 0) + 1
        else:
            n = con.execute("DELETE FROM meta WHERE k=? AND v=?", (e["key"], e["at"])).rowcount
            out["areas" if n else "changed_since"] += 1
    if walls:
        from .. import livefetch as lf
        lf.ladder_open(walls)                                # (ends the rest a mark set; a state that rests sets its own)
    con.commit()
    return out


def add_parser(sub) -> None:
    x = sub.add_parser("unreached", help="(2026-12-22, atlas/unreached.py) sites that told us nothing: names looked "
                                         "up (DNS only, no page fetched), those that resolve made due for the screen; "
                                         "dry run by default")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    g.add_argument("--sample", type=int, default=0, metavar="N", help="ask N random labelled sites once: how many are "
                                                                      "falsely marked (stored for `jobs coverage`)")
    x.add_argument("--backlog", action="store_true", help="also the sites labelled before the schedule existed")
    x.add_argument("--redirects", action="store_true", help="instead: every site lost to the redirect limit, due or not")
    w = x.add_mutually_exclusive_group()
    w.add_argument("--area", action="append", help="only this onboarded area ('New York, NY', or its key); repeatable, in this order")
    w.add_argument("--priority", action="store_true", help="only the areas marked priority in national_first.json")
    x.add_argument("--max-sites", type=int, default=0)
    x.add_argument("--log", default=None, help="JSON lines, appended (default data/logs/unreached-<UTC time>.jsonl)")
    x.add_argument("--no-backup", action="store_true")


def _tally(rows: list[dict], key) -> dict:
    out: dict = {}
    for r in rows:
        d = out.setdefault(str(key(r)), {})
        d[r.get("found", "not looked up")] = d.get(r.get("found", "not looked up"), 0) + 1
    return out


def cli(a) -> int:
    from .. import livefetch as lf
    from . import onboard, refresh
    con = store.connect()
    if a.sample:
        try:
            with onboard.morning_lock(con):          # (the one fetching job at a time)
                print(sample(con, a.sample))
        except onboard.Busy as ex:
            print(json.dumps({"error": f"busy: {ex}"}))
            return 1
        return 0
    if a.undo and not (a.log and os.path.exists(a.log)):
        print(json.dumps({"error": "--undo needs --log <the file --apply wrote>"}))
        return 2
    log = a.log or str(store.DB.parent / "logs" / f"unreached-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl")
    res: dict = {"mode": "undo" if a.undo else "apply" if a.apply else "dry-run"}
    rows, refused, down = [], [], None
    areas = a.area
    known = {x for r in con.execute("SELECT area_key, name FROM onboarded_area") for x in r}
    if unknown := [x for x in a.area or () if x not in known]:
        print(json.dumps({"error": f"no onboarded area is named {unknown}"}))
        return 2
    if a.priority and not (areas := priority_areas(con)):
        print(json.dumps({"error": "no onboarded area is marked priority in national's list"}))
        return 2
    if not a.undo:
        rows = due(con, a.backlog, areas, refused=refused, redirects=a.redirects)
        rows = rows[:a.max_sites] if a.max_sites else rows
        down = look_up(rows)
        by_area = _tally(rows, lambda r: r["area"])
        res.update(sites=len(rows), left_refused=_tally(refused, lambda r: r["group"]), by_label=_tally(rows, lambda r: r["group"] or r["error"]),
                   areas=len(by_area),
                   first_areas=dict(list(by_area.items())[:None if areas else 15]))
        if down:
            res["stopped"] = down
            print(f"  !! jobs unreached: STOPPED: {down}. Names not looked up stay as they are", flush=True)
    if a.undo or (a.apply and any("found" in r for r in rows)):
        try:
            with onboard.morning_lock(con), refresh.held_lock(con, by="unreached") as ok:
                if not ok:
                    raise onboard.Busy("a refresh is running (meta refresh:lock)")
                if a.apply:
                    from . import watch
                    watch.ladder_sync(con)      # (its marks first: a host that waits or stopped is not made due)
                    rows = [r for r in rows if not (lf.do_not_ask(r["url"]) or lf.waiting(r["url"]))]
                if not a.no_backup:
                    from .jobs import backup_db
                    res["backup"] = backup_db()
                res.update(undo(con, a.log) if a.undo else
                           apply(con, rows, log, reopen_min=1 if areas else None))
        except onboard.Busy as ex:
            res["error"] = f"busy: {ex}"
    print(json.dumps(res, indent=1, default=str))
    return 1 if res.get("error") else 3 if down else 0
