"""`jobs growth`: who uses the public API, and through which channel (2026-12-21; docs/DECISIONS.md "Usage attribution
and the growth report"). Store-only and model-free: it reads files and, when a token allows, Cloudflare's GraphQL
Analytics API.

Inputs (all read-only):
  hits / asks   the public server's attribution files (dealfinder/growth.py), ATLAS_GROWTH_DIR, default
                /opt/dealsapi-public/data/growth
  market bank   the coarse REST demand events (atlas/market.py), ATLAS_MARKET_BANK, default
                /opt/dealsapi-public/data/market: the only history from before attribution existed (GET /v2/deals
                only, our own checks excluded, MCP never banked). Used for a day with no hit file, and marked so
  Cloudflare    per-day pulls of dealsapi.dev + api.dealsapi.dev (one zone): page views by host and path, referrer
                hosts, and requests by user-agent family (crawlers by the user agent they claim; Cloudflare's
                verified-bot field needs Bot Management, which this zone's plan lacks). Token: Keychain account
                deals-api, service cloudflare-analytics-token (Zone > Analytics > Read on dealsapi.dev). Without it
                the report says so and the rest still runs
Outputs (ATLAS_GROWTH_OUT, default ~/Library/Application Support/deals-api-data/growth):
  daily/YYYY-MM-DD.json  one day's aggregate counts (no client hash, no cell finer than a metro / 0.1 degree), kept
                         for good: the raw hit files go after 35 days
  cf/YYYY-MM-DD.json     one day's Cloudflare pull
  today.json             the last report
  weekly-YYYY-Www.md     the ISO week's report, rewritten on each run of that week
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import feedback, growth

CF_API = "https://api.cloudflare.com/client/v4"
CF_ZONE = "dealsapi.dev"
CF_KEYCHAIN = "cloudflare-analytics-token"
CF_PERMISSION = "Zone > Analytics > Read, zone dealsapi.dev"
DEAL_TOOLS = ("deals_near", "deals_near_me", "query_deals")


def hits_dir() -> Path:
    return Path(os.environ.get("ATLAS_GROWTH_DIR") or "/opt/dealsapi-public/data/growth")


def bank_dir() -> Path:
    return Path(os.environ.get("ATLAS_MARKET_BANK") or "/opt/dealsapi-public/data/market")


def out_dir() -> Path:
    p = os.environ.get("ATLAS_GROWTH_OUT")
    return Path(p) if p else Path.home() / "Library" / "Application Support" / "deals-api-data" / "growth"


def _lines(p: Path):
    try:
        with open(p, encoding="utf-8") as fh:
            for raw in fh:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    yield r
    except OSError:
        return


def place_of(cell: str) -> str:
    """A coarse name for a search cell: its metro (dealfinder.geo), else its centre to 0.1 degree."""
    try:
        from . import store
        lat, lon = store.cell_center(cell)
    except Exception:  # noqa: BLE001
        return "unknown"
    try:
        from ..geo import metro_of
        m = metro_of(lat, lon)
    except Exception:  # noqa: BLE001
        m = None
    return m or f"{lat:.1f},{lon:.1f}"


def _bank_place(lat: float, lon: float) -> str:
    try:
        from ..geo import metro_of
        m = metro_of(lat + 0.01, lon + 0.01)
    except Exception:  # noqa: BLE001
        m = None
    return m or f"{lat:.1f},{lon:.1f}"


def is_ask(h: dict) -> bool:
    if int(h.get("st") or 0) >= 400:
        return False
    if h.get("p") == "deals":
        return True
    return h.get("tool") in DEAL_TOOLS and (h.get("p") == "tools" or h.get("m") == "tools/call")


# ------------------------------------------------------------------------------------------------ one day
def day_from_hits(day: str, hdir: Path) -> dict | None:
    hp = hdir / f"hits-{day}.jsonl"
    if not hp.exists():
        return None
    clients, crawler_hits, internal = set(), Counter(), 0
    asks, asks_by_surface, asks_by_ref = 0, Counter(), Counter()
    ref_clients, mcp_clients, ua_clients, surface_clients = defaultdict(set), defaultdict(set), defaultdict(set), \
        defaultdict(set)
    new = ret = 0
    tools, mcp_requests, ref_requests = Counter(), Counter(), Counter()
    for h in _lines(hp):
        if int(h.get("int") or 0):
            internal += 1
            continue
        ua = h.get("ua") or "none"
        if ua in growth.CRAWLERS:
            crawler_hits[ua] += 1
            continue
        ref = h.get("ref") or "direct"
        ref_requests[ref] += 1
        if h.get("p") == "mcp":
            mcp_requests[h.get("mc") or f"ua:{ua}"] += 1
        if h.get("tool"):
            tools[h["tool"]] += 1
        if is_ask(h):
            asks += 1
            asks_by_surface[h.get("s") or "other"] += 1
            asks_by_ref[ref] += 1
        cid = h.get("cid")
        if not cid:                                  # the client code is off (policy.CLIENT_CODE_EFFECTIVE)
            continue
        clients.add(cid)
        ref_clients[ref].add(cid)
        ua_clients[ua].add(cid)
        surface_clients[h.get("s") or "other"].add(cid)
        if h.get("p") == "mcp":
            mcp_clients[h.get("mc") or f"ua:{ua}"].add(cid)
        if h.get("fd"):
            if int(h.get("ret") or 0):
                ret += 1
            else:
                new += 1
    places = Counter()
    try:
        counts = json.loads((hdir / f"asks-{day}.json").read_text())
    except (OSError, ValueError):
        counts = {}
    for key, k in counts.items():
        cell, _, internal_flag = (key.split("|") + ["", ""])[:3]
        if internal_flag == "0":
            places[place_of(cell)] += int(k)
    coded = bool(clients)
    n = lambda d: {k: len(v) for k, v in sorted(d.items(), key=lambda kv: -len(kv[1]))}   # noqa: E731
    return {"day": day, "source": "hits", "clients": len(clients) if coded else None,
            "new_clients": new if coded else None, "returning_clients": ret if coded else None,
            "mcp_requests": dict(mcp_requests.most_common()), "requests_by_ref": dict(ref_requests.most_common()),
            "asks": asks, "asks_by_surface": dict(asks_by_surface.most_common()),
            "asks_by_ref": dict(asks_by_ref.most_common()), "clients_by_ref": n(ref_clients),
            "clients_by_surface": n(surface_clients), "mcp_clients": n(mcp_clients), "clients_by_ua": n(ua_clients),
            "tool_calls": dict(tools.most_common()), "top_places": dict(places.most_common(10)),
            "crawler_hits_api": dict(crawler_hits.most_common()), "internal_hits": internal}


def day_from_bank(day: str, bdir: Path) -> dict | None:
    """REST asks banked that day (GET /v2/deals, external only). No client counts: the bank holds no client key."""
    p = bdir / f"bank-{day[:7]}.jsonl"
    if not p.exists():
        return None
    asks, places = 0, Counter()
    for ev in _lines(p):
        if str(ev.get("hour") or "")[:10] != day:
            continue
        asks += 1
        try:
            places[_bank_place(float(ev["lat"]), float(ev["lon"]))] += 1
        except (KeyError, TypeError, ValueError):
            pass
    if not asks:
        return None
    return {"day": day, "source": "market-bank (REST asks only; no client counts, no MCP)", "clients": None,
            "new_clients": None, "returning_clients": None, "asks": asks, "asks_by_surface": {"api+site-tool": asks},
            "asks_by_ref": {}, "clients_by_ref": {}, "mcp_clients": {}, "top_places": dict(places.most_common(10))}


# ------------------------------------------------------------------------------------------------ Cloudflare
def _keychain(service: str) -> str | None:
    try:
        r = subprocess.run(["security", "find-generic-password", "-a", "deals-api", "-s", service, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    v = r.stdout.strip()
    return v if r.returncode == 0 and v else None


def _cf(token: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(CF_API + path, data=data, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "dealsapi-growth/1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except ValueError:
            return {"errors": [{"message": f"HTTP {e.code}"}]}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"errors": [{"message": type(e).__name__}]}


CF_QUERY = """query($zone: String!, $since: Time!, $until: Time!) { viewer { zones(filter: {zoneTag: $zone}) {
 views: httpRequestsAdaptiveGroups(limit: 2000, filter: {datetime_geq: $since, datetime_lt: $until,
   edgeResponseContentTypeName: "html", edgeResponseStatus: 200}, orderBy: [count_DESC]) {
   count dimensions { clientRequestHttpHost clientRequestPath } }
 refs: httpRequestsAdaptiveGroups(limit: 200, filter: {datetime_geq: $since, datetime_lt: $until,
   edgeResponseContentTypeName: "html"}, orderBy: [count_DESC]) { count dimensions { clientRefererHost } }
 agents: httpRequestsAdaptiveGroups(limit: 2000, filter: {datetime_geq: $since, datetime_lt: $until},
   orderBy: [count_DESC]) { count dimensions { clientRequestHttpHost userAgent } }
} } }"""


CF_QUERY_NO_REFS = re.sub(r" refs: .*?clientRefererHost \} \}\n", "", CF_QUERY, flags=re.S)


def summarize_cf(day: str, zones: list) -> dict:
    """The day's Cloudflare groups reduced to counts by path, referrer host and user-agent family (no raw agents)."""
    z = zones[0] if zones else {}
    views, refs, crawlers, families = Counter(), Counter(), Counter(), Counter()
    for g in z.get("views") or []:
        d = g.get("dimensions") or {}
        views[f"{d.get('clientRequestHttpHost', '')}{d.get('clientRequestPath', '')}"] += int(g.get("count") or 0)
    for g in z.get("refs") or []:
        h = (g.get("dimensions") or {}).get("clientRefererHost") or "(none)"
        if h not in ("dealsapi.dev", "api.dealsapi.dev", "www.dealsapi.dev"):
            refs[h] += int(g.get("count") or 0)
    for g in z.get("agents") or []:
        d = g.get("dimensions") or {}
        fam = growth.ua_family(d.get("userAgent"))
        host = d.get("clientRequestHttpHost") or "?"
        families[fam] += int(g.get("count") or 0)
        if fam in growth.CRAWLERS or fam in growth.AI_CRAWLERS:
            crawlers[f"{fam}@{host}"] += int(g.get("count") or 0)
    pv_site = sum(v for k, v in views.items() if not k.startswith("api."))
    return {"day": day, "page_views_site": pv_site, "page_views_api_host": sum(views.values()) - pv_site,
            "views_by_path": dict(views.most_common(30)), "referrers": dict(refs.most_common(20)),
            "crawler_hits": dict(crawlers.most_common()), "requests_by_ua_family": dict(families.most_common()),
            "note": "page view = HTML answer with status 200; crawler = the user agent it claims (not verified)"}


def cf_pull(day: str, odir: Path) -> dict:
    """{ok, ...} for one UTC day; caches the summary in cf/<day>.json. A missing scope is reported, not raised."""
    cache = odir / "cf" / f"{day}.json"
    if cache.exists():
        try:
            return {"ok": True, **json.loads(cache.read_text())}
        except ValueError:
            pass
    token = os.environ.get("ATLAS_CF_ANALYTICS_TOKEN") or _keychain(CF_KEYCHAIN)
    if not token:
        return {"ok": False, "stop": True, "why": f"no token: add Keychain item account deals-api, service {CF_KEYCHAIN}, "
                                    f"permission {CF_PERMISSION}"}
    zone = os.environ.get("ATLAS_CF_ZONE_ID")
    if not zone:
        zc = odir / "cf" / "zone.json"
        try:
            zone = json.loads(zc.read_text()).get("id")
        except (OSError, ValueError):
            zone = None
        if not zone:
            for tok in (token, _keychain("cloudflare-site-token")):
                if not tok:
                    continue
                r = _cf(tok, f"/zones?name={CF_ZONE}")
                if r.get("result"):
                    zone = r["result"][0]["id"]
                    zc.parent.mkdir(parents=True, exist_ok=True)
                    zc.write_text(json.dumps({"id": zone, "name": CF_ZONE}))
                    break
    if not zone:
        return {"ok": False, "why": f"zone id of {CF_ZONE} not readable (set ATLAS_CF_ZONE_ID)"}
    since = f"{day}T00:00:00Z"
    until = (date.fromisoformat(day) + timedelta(days=1)).isoformat() + "T00:00:00Z"
    vars_ = {"zone": zone, "since": since, "until": until}
    r = _cf(token, "/graphql", {"query": CF_QUERY, "variables": vars_})
    no_refs = "clientrefererhost" in json.dumps(r.get("errors") or "").lower()
    if no_refs:                          # not on our Cloudflare plan (2026-12-21): the rest of the day is still read
        r = _cf(token, "/graphql", {"query": CF_QUERY_NO_REFS, "variables": vars_})
    if r.get("errors"):
        msg = "; ".join(str(e.get("message"))[:200] for e in r["errors"] if isinstance(e, dict))
        why = f"Cloudflare refused: {msg}"
        if "analytics.read" in msg or "authz" in json.dumps(r["errors"]):
            why += f" (the token needs {CF_PERMISSION})"
        return {"ok": False, "stop": "the token needs" in why, "why": why}
    s = summarize_cf(day, ((r.get("data") or {}).get("viewer") or {}).get("zones") or [])
    if no_refs:
        s["note"] += "; referrers are not on this Cloudflare plan"
    if day < datetime.now(timezone.utc).date().isoformat():          # only a finished day is cached
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(s, indent=1))
    return {"ok": True, **s}


# ------------------------------------------------------------------------------------------------ the report
def _sum(days: list[dict], k: str) -> int | None:
    vals = [d.get(k) for d in days if isinstance(d.get(k), int)]
    return sum(vals) if vals else None


def _merge(days: list[dict], k: str) -> dict:
    c = Counter()
    for d in days:
        for kk, v in (d.get(k) or {}).items():
            c[kk] += int(v or 0)
    return dict(c.most_common())


def _wow(cur, prev) -> str:
    if cur is None or prev is None:
        return "n/a"
    if prev == 0:
        return "new" if cur else "0"
    return f"{(cur - prev) / prev * 100:+.0f}%"


def _saved(odir: Path, day: str) -> dict | None:
    """A day already aggregated from hits, for days whose raw files have been deleted."""
    try:
        r = json.loads((odir / "daily" / f"{day}.json").read_text())
    except (OSError, ValueError):
        return None
    return r if r.get("source") == "hits" else None


def report(days: int = 7, today: date | None = None, cf: bool = True, hdir: Path | None = None,
           bdir: Path | None = None, odir: Path | None = None) -> dict:
    today = today or datetime.now(timezone.utc).date()
    hdir, bdir, odir = hdir or hits_dir(), bdir or bank_dir(), odir or out_dir()
    span = [(today - timedelta(days=i)).isoformat() for i in range(2 * days, 0, -1)]     # finished UTC days only
    per_day, cf_off = [], None
    for d in span:
        row = day_from_hits(d, hdir) or _saved(odir, d) or day_from_bank(d, bdir) or \
            {"day": d, "source": "none", "asks": None, "clients": None}
        row.pop("cf", None)
        fb = feedback.by_kind(hdir, d)                     # (2026-12-21) send_feedback counts, by kind only
        if not fb:
            try:                                          # the count file is deleted after KEEP_DAYS
                fb = json.loads((odir / "daily" / f"{d}.json").read_text()).get("feedback")
            except (OSError, ValueError, AttributeError):
                fb = None
        if fb:
            row["feedback"] = fb
        if cf:
            c = cf_off or cf_pull(d, odir)
            if c.get("stop"):                                 # no token, or no permission: the same for every day
                cf_off = c
            row["cf"] = {k: v for k, v in c.items() if k != "day"}
        per_day.append(row)
        if row["source"] != "none" or row.get("feedback"):            # kept as aggregates
            p = odir / "daily" / f"{d}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(row, indent=1))
    cur, prev = per_day[days:], per_day[:days]
    cfc = [d["cf"] for d in cur if (d.get("cf") or {}).get("ok")]
    cfp = [d["cf"] for d in prev if (d.get("cf") or {}).get("ok")]
    cf_why = next((d["cf"].get("why") for d in reversed(cur) if d.get("cf") and not d["cf"].get("ok")), None)
    comparable = {d["source"].split(" ")[0] for d in cur} == {d["source"].split(" ")[0] for d in prev} and len(
        {d["source"] for d in cur}) == 1                      # a bank day holds REST asks only: never against a hits day
    summary = {
        "asks_comparable": comparable, "mcp_requests": _merge(cur, "mcp_requests"),
        "requests_by_ref": _merge(cur, "requests_by_ref"), "client_code": any(d.get("clients") is not None for d in cur),
        "asks": _sum(cur, "asks"), "asks_prev": _sum(prev, "asks"),
        "client_days": _sum(cur, "clients"), "client_days_prev": _sum(prev, "clients"),
        "new_clients": _sum(cur, "new_clients"), "returning_clients": _sum(cur, "returning_clients"),
        "mcp_clients": _merge(cur, "mcp_clients"), "clients_by_ref": _merge(cur, "clients_by_ref"),
        "asks_by_ref": _merge(cur, "asks_by_ref"), "asks_by_surface": _merge(cur, "asks_by_surface"),
        "top_places": dict(list(_merge(cur, "top_places").items())[:10]),
        "page_views_site": _sum(cfc, "page_views_site"), "page_views_site_prev": _sum(cfp, "page_views_site"),
        "ai_crawler_hits": _merge(cfc, "crawler_hits"), "referrers": dict(list(_merge(cfc, "referrers").items())[:15]),
        "cloudflare": "ok" if cfc else (cf_why or "not pulled"),
        "sources": dict(Counter(d["source"] for d in cur)), "feedback": _merge(cur, "feedback"),
    }
    doc = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "days": days, "window":
           [cur[0]["day"], cur[-1]["day"]], "summary": summary, "per_day": cur,
           "notes": ["clients = distinct daily client hashes (IP + user agent, salted per day): one person on two "
                     "networks counts twice, two people behind one address and agent count once",
                     "asks = deal searches answered (status < 400), crawlers and requests carrying our internal-check "
                     "secret left out; our own test runs that did not send it still count",
                     "top places count searches: one ask that widens its radius can count more than once",
                     "many people using one assistant can share its servers' address and agent, so they count as one client",
                     "days marked market-bank predate attribution: REST asks only, no client counts, no MCP"]}
    odir.mkdir(parents=True, exist_ok=True)
    tmp = odir / "today.json.tmp"
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, odir / "today.json")
    iso = today.isocalendar()
    md = odir / f"weekly-{iso[0]}-W{iso[1]:02d}.md"
    md.write_text(markdown(doc))
    doc["paths"] = {"today": str(odir / "today.json"), "weekly": str(md)}
    return doc


def _ask_wow(s: dict) -> str:
    return _wow(s["asks"], s["asks_prev"]) if s["asks_comparable"] else "n/a (sources differ)"


def _f(v) -> str:
    return "-" if v is None else str(v)


def _kv(d: dict, n: int = 8) -> str:
    return ", ".join(f"{k} {v}" for k, v in list(d.items())[:n]) or "none"


def markdown(doc: dict) -> str:
    s = doc["summary"]
    out = [f"# Growth report, {doc['window'][0]} to {doc['window'][1]}", "",
           f"Written {doc['at']} by `python -m dealfinder.atlas.jobs growth --days {doc['days']}`.", "",
           "| Metric | Last window | Previous | Change |", "|---|---|---|---|",
           f"| Asks (external) | {_f(s['asks'])} | {_f(s['asks_prev'])} | {_ask_wow(s)} |",
           f"| Client-days (distinct per day, summed) | {_f(s['client_days'])} | {_f(s['client_days_prev'])} | "
           f"{_wow(s['client_days'], s['client_days_prev'])} |",
           f"| Site page views | {_f(s['page_views_site'])} | {_f(s['page_views_site_prev'])} | "
           f"{_wow(s['page_views_site'], s['page_views_site_prev'])} |", "",
           f"- New / returning clients (first hit of the day): {_f(s['new_clients'])} / {_f(s['returning_clients'])}",
           f"- MCP apps, requests: {_kv(s['mcp_requests'])}; client-days: {_kv(s['mcp_clients'])}",
           f"- Channels, requests: {_kv(s['requests_by_ref'])}; asks: {_kv(s['asks_by_ref'])}; "
           f"client-days: {_kv(s['clients_by_ref'])}",
           f"- Asks by surface: {_kv(s['asks_by_surface'])}",
           f"- Top places asked: {_kv(s['top_places'], 10)}",
           f"- AI / search crawler hits (Cloudflare, claimed user agent): {_kv(s['ai_crawler_hits'], 12)}",
           f"- Referrers (empty when the Cloudflare plan lacks the field): {_kv(s['referrers'], 10)}",
           f"- Feedback reports (send_feedback), by kind: {_kv(s.get('feedback') or {})}",
           f"- Cloudflare: {s['cloudflare']}", f"- Day sources: {_kv(s['sources'])}", "",
           "| Day | Source | Clients | New | Returning | Asks | MCP requests | Site views |", "|---|---|---|---|---|---|---|---|"]
    for d in doc["per_day"]:
        cf = d.get("cf") or {}
        out.append(f"| {d['day']} | {d['source'].split(' ')[0]} | {_f(d.get('clients'))} | {_f(d.get('new_clients'))} | "
                   f"{_f(d.get('returning_clients'))} | {_f(d.get('asks'))} | {_kv(d.get('mcp_requests') or {}, 4)} | "
                   f"{cf.get('page_views_site') if cf.get('ok') else '-'} |")
    out += ["", *[f"- {n}" for n in doc["notes"]], ""]
    return "\n".join(out)


def line(doc: dict) -> str:
    s = doc["summary"]
    return (f"growth {doc['window'][0]}..{doc['window'][1]}: asks {_f(s['asks'])} (wow {_ask_wow(s)}), "
            f"client-days {_f(s['client_days'])}, new {_f(s['new_clients'])}, returning {_f(s['returning_clients'])}, "
            f"mcp requests {_kv(s['mcp_requests'], 3)}, site views {_f(s['page_views_site'])}, cloudflare "
            f"{'ok' if s['cloudflare'] == 'ok' else 'off'}")


def add_parser(sub) -> None:
    x = sub.add_parser("growth", help="(2026-12-21, atlas/growth_report.py) external clients, asks, MCP clients, "
                                      "channels, places, site views and crawler hits; writes deals-api-data/growth")
    x.add_argument("--days", type=int, default=7, help="window length; compared with the window before it")
    x.add_argument("--no-cf", action="store_true", help="skip the Cloudflare pull")
    x.add_argument("--json", action="store_true", help="print the whole report as JSON")


def cli(a) -> int:
    doc = report(days=max(1, a.days), cf=not a.no_cf)
    if a.json:
        print(json.dumps(doc, indent=1))
    else:
        print(markdown(doc))
        print(line(doc))
    return 0


