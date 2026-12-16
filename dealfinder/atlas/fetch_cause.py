"""Why a site or page could not be read: the cause recorded beside each refused / failed fetch verdict (schema 20,
table fetch_cause; docs/DECISIONS.md "Refusal causes recorded"; docs/COVERAGE-AT-SCALE.md experiment 4).

Before 2026-12-04 a verdict kept only its label: page_watch screened_none 'refused' with status 0, a site check
'fail:blocked' with '0 <url>'. About 2,250 refusals could not be told apart (a Cloudflare challenge, a 403, a robots.txt
rule, a host already resting, a dead DNS name, a timeout, a script-only page). Now the one fetch path (verify._get)
notes, in memory, what each fetch already had in hand (livefetch.note_cause: the stage it stopped at, HTTP status,
`server` header, CDN / firewall, challenge signature, robots.txt outcome, the network error's kind, content type,
empty body or script shell), and every verdict writer stores that note here:

  * the site check (layers.check_sites): every 'fail:*' verdict, source 'site_check';
  * page_watch (watch.save): outcome 'refused' / 'failed' (the refresh), and 'screened_none' whose reason is a fetch
    failure (FETCH_REASONS: the screen and the rescreen), source 'refresh' / 'screen';
  * the refresh's direct 'refused' updates (refresh-reeval --fetch, the sibling and catch-up reads).

Record only. Nothing here is read by any fetch or verdict, nothing is fetched to fill a row (no retry with another
agent, no out-of-turn request), and a failure to record is swallowed: the run goes exactly as before. The rows fill as
the next due reads happen. `jobs refusal-causes` prints the breakdown by cause and onboarded area (store-only).
"""
from __future__ import annotations

import json
import time

from . import store

# screened_none reasons that are a fetch failure (screen.py module doc); the others (no_offers, parked, closed,
# not_own_site, unreadable deal pages) are a page that was read
FETCH_REASONS = ("refused", "failed", "robots", "dead", "script_only")
CAUSE_MAX_AGE_S = 6 * 3600.0       # a note older than this is not this verdict's fetch
HOST_MAX_AGE_S = 3600.0            # (the last note on the host: only when recent)
# (review of #106) stages that speak for the whole host: only these may stand in for an address this process did not
# fetch itself (a 200 read of another page of the host is no cause; on a shared platform host never)
HOST_STAGES = ("resting", "robots", "blocked_host", "no_slot", "exception")
# verdicts whose cause may be a readable 200 answer (a script shell or a blank page)
READ_VERDICTS = ("script_only", "fail:empty")
COLS = ("stage", "status", "server", "edge", "challenge", "robots", "net_error", "content_type", "body", "error")


def _lf():
    from .. import livefetch
    return livefetch


def record(con, url: str, source: str, verdict: str, owner: str | None = None, cause: dict | None = None,
           at: str | None = None) -> str | None:
    """Store the cause of `verdict` on `url` (one row per url and source, the latest wins). `cause`: the fetch's
    note; default livefetch.cause_of(url) (the exact address, else the host's last recent note), else the row another
    source stored for the same address (basis 'reused:<source>': a verdict reused without a fetch), else basis 'none'.
    Returns the basis, or None when nothing could be written. Never raises."""
    try:
        basis = "fetch"
        if cause is None:
            c = _usable(_lf(), url, verdict)
            if c is not None:
                cause, basis = c, ("host" if c.get("by_host") else "fetch")
        if cause is None:
            row = con.execute(f"SELECT source, {', '.join(COLS)} FROM fetch_cause WHERE url=? AND source!=? "
                              "ORDER BY at DESC LIMIT 1", (url, source)).fetchone()
            if row is not None:
                cause, basis = dict(zip(COLS, tuple(row)[1:])), f"reused:{row[0]}"
            else:
                cause, basis = {}, "none"
        vals = []
        for k in COLS:
            v = cause.get(k)
            vals.append(int(v or 0) if k == "status" else (str(v)[:200] if v not in (None, "") else None))
        con.execute(f"INSERT OR REPLACE INTO fetch_cause (url, source, owner, verdict, at, basis, {', '.join(COLS)}) "
                    f"VALUES (?,?,?,?,?,?{',?' * len(COLS)})",
                    (url, source, owner, verdict, at or store.now_iso(), basis, *vals))
        return basis
    except Exception:  # noqa: BLE001 - recording must never change a run
        return None


def _ok_read(c: dict) -> bool:
    """A note of a readable answer: a 200 page with no challenge and no empty / script-shell body."""
    return c.get("stage") in ("http", "pdf") and int(c.get("status") or 0) == 200 and not c.get("challenge") \
        and not c.get("body") and not c.get("net_error")


def _usable(lf, url: str, verdict: str) -> dict | None:
    """The in-memory note that may stand as `verdict`'s cause on `url`, or None (review of #106): the address's own
    note within CAUSE_MAX_AGE_S, unless it shows a readable page (then it is not why this verdict failed, except for
    a script-only / blank verdict); else the host's last note within HOST_MAX_AGE_S, only for a host-wide stage, not
    a readable page, and never on a shared platform host (one tenant's answer is not another's)."""
    now = time.time()
    c = lf.cause_of(url, host=False)
    if c and now - float(c.get("at") or 0) <= CAUSE_MAX_AGE_S and (verdict in READ_VERDICTS or not _ok_read(c)):
        return c
    h = lf.host_of(url)
    if not h or lf.SHARED_HOSTS.search(h):
        return None
    c = lf.cause_of(url, host=True)
    if c and c.get("by_host") and now - float(c.get("at") or 0) <= HOST_MAX_AGE_S and \
            (c.get("stage") in HOST_STAGES or c.get("net_error")) and not _ok_read(c):
        return c
    return None


def on_watch_save(con, url: str, owner: str | None, outcome: str, state: dict) -> None:
    """watch.save's hook: a refused / failed page (the refresh) or a screened_none site whose reason is a fetch
    failure (the screen, the rescreen). Never raises."""
    try:
        if outcome in ("refused", "failed"):
            record(con, url, "refresh", outcome, owner, at=state.get("checked_at"))
        elif outcome == "screened_none" and (state.get("error") or "") in FETCH_REASONS:
            record(con, url, "screen", str(state.get("error")), owner, at=state.get("checked_at"))
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------------------------------- the report
def label(r: dict) -> str:
    """One cause label for a stored row (the report's rows): the most specific fact it holds."""
    stage, st, robots, net = r.get("stage") or "", int(r.get("status") or 0), r.get("robots") or "", r.get("net_error")
    err, edge, ch, body = (r.get("error") or "").lower(), r.get("edge"), r.get("challenge"), r.get("body")
    if (r.get("basis") or "") == "none" and not stage:
        return "unknown (no fetch seen)"
    if net:
        return f"network: {net}" + (" (at robots.txt)" if stage == "robots" else "")
    if ch:
        return f"challenge: {ch}" + (f" (HTTP {st})" if st else "")
    if stage == "robots":
        return {"disallowed": "robots.txt disallows", "disallowed_cap": "robots.txt over the size / rule cap",
                "busy": "our queue for its shared host (robots.txt not asked)",
                "unreachable": "robots.txt unreachable"}.get(robots, f"robots.txt: {robots.replace('_', ' ') or 'other'}")
    if stage == "resting":
        what = "robots.txt rule" if "robots.txt" in err else "bot wall" if "bot wall" in err else \
            f"HTTP {st}" if st else "earlier refusal"
        return f"resting from an earlier {what}"
    if stage == "throttled":         # (2026-12-06) a 429 / 503 with Retry-After: "not now", not a refusal
        return f"throttled (HTTP {st})" + (f" ({edge})" if edge else "")
    if stage in ("http", "challenge") and st in (401, 403, 429, 451, 503):
        return f"HTTP {st}" + (f" ({edge})" if edge else "")
    if body == "js_shell":
        return "script-only page"
    if body == "empty":
        return "empty body" + (f" (HTTP {st})" if st else "")
    if stage == "http" and st and st != 200:
        return f"HTTP {st}" + (f" ({edge})" if edge else "")
    if stage == "exception":
        return f"exception: {err or 'unknown'}"
    if stage:
        return {"paced": "Crawl-delay past the deadline", "no_slot": "our own deadline / queue",
                "blocked_host": "a blocked host (delivery platform)", "redirects": "too many redirects"}.get(stage, stage)
    return "unknown"


def _areas(con) -> list[dict]:
    """Every onboarded area with a box, and its boundary when it can be had offline (2026-12-04, board #103): a
    bundled city's Census outline, an area drawn as a bbox (the box is the area), or a Census place from the cached
    national file (onboard.resolve with fetch=False). Anything else keeps only its box (`area` None)."""
    from . import onboard
    out = []
    try:
        rows = [dict(r) for r in con.execute("SELECT area_key, name, source, geoid, bbox, first_at, last_run_at FROM "
                                             "onboarded_area WHERE bbox IS NOT NULL")]
    except Exception:  # noqa: BLE001 - an older copy without the table: every row 'other'
        return out
    for r in rows:
        try:
            b = [float(x) for x in json.loads(r["bbox"])]
        except (TypeError, ValueError):
            continue
        if len(b) != 4:
            continue
        area = None
        try:
            key = str(r.get("area_key") or "")
            spec = key if key.startswith("bbox:") else (r.get("name") or "")
            a = onboard.resolve(spec, fetch=False) if spec else None
            if a is not None and (key.startswith("bbox:") or not r.get("geoid") or a.geoid == r.get("geoid")):
                area = a
        except Exception:  # noqa: BLE001 - not bundled, file not cached, a boundary file: the box alone
            area = None
        s, w, n, e = b
        out.append({"name": r["name"], "bbox": b, "area": area, "size": (n - s) * (e - w),
                    "at": r.get("first_at") or r.get("last_run_at") or ""})
    return out


def area_of(lat: float | None, lon: float | None, areas: list[dict]) -> str:
    """The onboarded area a venue belongs to (board #103: Jersey City's venues sit inside New York's box, and the first
    box that held them won). In order: an area whose boundary contains the point; else one whose boundary is within
    its onboarding edge band (onboard.EDGE_M) of it; else an area known only by its box that holds it. Among several at
    one level, the most specific (smallest box), then the newest onboarded. 'other' when none."""
    if lat is None or lon is None:
        return "other"
    levels: list[list[dict]] = [[], [], []]
    for a in areas:
        s, w, n, e = a["bbox"]
        poly = a.get("area")
        if poly is not None:
            if poly.contains(lat, lon):
                levels[0].append(a)
            elif poly.covers(lat, lon):
                levels[1].append(a)
        elif s <= lat <= n and w <= lon <= e:
            levels[2].append(a)
    for got in levels:
        if got:
            newest_first = sorted(got, key=lambda a: str(a["at"] or ""), reverse=True)
            return min(newest_first, key=lambda a: a["size"])["name"]     # (min keeps the first of equal sizes)
    return "other"


def report(con, source: str | None = None, since: str | None = None, top: int = 25) -> dict:
    """The stored causes, counted by label, by area (area_of: the onboarded area whose boundary holds the owner
    venue, the most specific first; 'other' otherwise) and label, by source and verdict, by basis, and the 403s by edge / server. Read-only."""
    q = "SELECT f.*, v.lat AS lat, v.lon AS lon FROM fetch_cause f LEFT JOIN venues v ON v.venue_id=f.owner WHERE 1=1"
    args: list = []
    if source:
        q += " AND f.source=?"
        args.append(source)
    if since:
        q += " AND f.at >= ?"
        args.append(since)
    areas = _areas(con)
    by_label: dict[str, int] = {}
    by_area: dict[str, dict[str, int]] = {}
    by_src: dict[str, int] = {}
    by_basis: dict[str, int] = {}
    edge403: dict[str, int] = {}
    n = 0
    for row in con.execute(q, args):
        r = dict(row)
        n += 1
        lab = label(r)
        by_label[lab] = by_label.get(lab, 0) + 1
        area = area_of(r.get("lat"), r.get("lon"), areas)
        d = by_area.setdefault(area, {})
        d[lab] = d.get(lab, 0) + 1
        k = f"{r['source']} {r['verdict']}"
        by_src[k] = by_src.get(k, 0) + 1
        b = (r.get("basis") or "none").split(":")[0]
        by_basis[b] = by_basis.get(b, 0) + 1
        if int(r.get("status") or 0) == 403:
            e = r.get("edge") or (f"server={r['server']}" if r.get("server") else "no edge header")
            edge403[e] = edge403.get(e, 0) + 1
    srt = lambda d: dict(sorted(d.items(), key=lambda x: (-x[1], x[0])))  # noqa: E731
    return {"rows": n, "by_cause": dict(list(srt(by_label).items())[:top]),
            "by_area": {a: dict(list(srt(d).items())[:top]) for a, d in sorted(by_area.items(), key=lambda x: -sum(x[1].values()))},
            "by_source_verdict": srt(by_src), "by_basis": srt(by_basis), "http_403_by_edge": srt(edge403)}


def add_parser(sub) -> None:
    x = sub.add_parser("refusal-causes", help="(2026-12-04, atlas/fetch_cause.py) why refused / failed fetch verdicts "
                                              "were refused: counts by cause and onboarded area from table "
                                              "fetch_cause (filled as reads happen); store-only")
    x.add_argument("--source", choices=("site_check", "screen", "refresh"), default=None)
    x.add_argument("--since", default=None, help="ISO time: rows recorded at or after it")
    x.add_argument("--top", type=int, default=25, help="causes listed per table (default 25)")
    x.add_argument("--json", action="store_true")


def cli(a) -> int:
    rep = report(store.connect(), a.source, a.since, a.top)
    if a.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(f"fetch_cause rows: {rep['rows']}  (basis: " +
          ", ".join(f"{k} {v}" for k, v in rep["by_basis"].items()) + ")")
    if not rep["rows"]:
        print("  none yet: rows are written as the site check, the screen and the refresh record refused / failed "
              "verdicts")
        return 0
    print("\nby cause:")
    for k, v in rep["by_cause"].items():
        print(f"  {v:>7}  {k}")
    print("\nby area:")
    for area, d in rep["by_area"].items():
        print(f"  {area} ({sum(d.values())})")
        for k, v in d.items():
            print(f"    {v:>7}  {k}")
    print("\nby source and verdict:")
    for k, v in rep["by_source_verdict"].items():
        print(f"  {v:>7}  {k}")
    if rep["http_403_by_edge"]:
        print("\nHTTP 403 by edge:")
        for k, v in rep["http_403_by_edge"].items():
            print(f"  {v:>7}  {k}")
    return 0
