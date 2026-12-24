"""Who uses the site's files for AI agents, per day (2026-12-23; docs/AGENT-PRODUCTS-TEST.md). Model-free.

  .venv/bin/python -m dealfinder.atlas.agent_report [--days 14] [--json]

Two sources side by side, each as a day's totals. They are never matched request by request: /privacy promises that.
  Cloudflare   requests to /.well-known/* and the documents for agents, Markdown answers, site views by kind of visitor.
               Agents by the name they claim; Cloudflare samples, so small numbers are rough. It keeps 31 days: a finished
               day's counts are saved in <growth folder>/agents/
  usage log    asks and MCP requests as `jobs growth` counts them: without crawlers and our own marked checks"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import growth, webbotauth
from . import growth_report as gr

DOCS = ("/llms.txt", "/llms-full.txt", "/openapi.json", "/tools.json")
KINDS = ("assistant", "crawler", "browser", "other")
HOSTS = (gr.CF_ZONE, "api." + gr.CF_ZONE)
ROWS = 10_000          # the most groups one query may return on our plan

DAY_QUERY = """query($zone: String!, $since: Time!, $until: Time!) { viewer { zones(filter: {zoneTag: $zone}) {
 day: httpRequestsAdaptiveGroups(limit: %d, filter: {datetime_geq: $since, datetime_lt: $until}, orderBy: [count_DESC]) {
   count dimensions { clientRequestHttpHost clientRequestPath edgeResponseStatus edgeResponseContentTypeName userAgent } }
} } }""" % ROWS


class Refused(RuntimeError):
    """Cloudflare gave no answer we can use."""


def _groups(since: datetime, until: datetime, odir: Path) -> list[dict]:
    token, zone, refused = gr.cf_access(odir)
    if refused:
        raise Refused(refused["why"])
    r = gr._cf(token, "/graphql", {"query": DAY_QUERY, "variables": {
        "zone": zone, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "until": until.strftime("%Y-%m-%dT%H:%M:%SZ")}})
    zones = ((r.get("data") or {}).get("viewer") or {}).get("zones")
    if r.get("errors") or not zones:
        raise Refused("; ".join(str(e.get("message"))[:200] for e in r.get("errors") or []) or "no such zone")
    return zones[0]["day"]


def kind(family: str) -> str:
    if family in growth.CRAWLERS or family in growth.AI_CRAWLERS:
        return "crawler"
    return "assistant" if family in growth.ASSISTANTS else "browser" if family == "browser" else "other"


def summarize(groups: list[dict]) -> dict:
    """A day's Cloudflare groups as counts; no user agent is kept, only its family."""
    asked, missing, markdown, views = defaultdict(Counter), Counter(), Counter(), Counter()
    for g in groups:
        d, n = g["dimensions"], int(g["count"])
        host, path, status = d["clientRequestHttpHost"], d["clientRequestPath"], int(d["edgeResponseStatus"])
        fam = growth.ua_family(d["userAgent"])
        if host not in HOSTS:                                 # www only sends people on: the same request comes again
            continue
        # our crawler's public key is there too: the sites we read fetch it, not agents looking for us
        if (path.startswith("/.well-known/") and not path.startswith(webbotauth.DIRECTORY_PATH)) or path in DOCS:
            if status in (200, 304):
                asked[host + path][fam] += n
            elif status == 404:
                missing[host + path] += n
        elif host == gr.CF_ZONE and status == 200:
            # a page's address has no dot. One that did not answer with HTML answered with the Markdown copy
            html = d["edgeResponseContentTypeName"] == "html"
            if not html and "." not in path:
                markdown[fam] += n
            if html or "." not in path:
                views[kind(fam)] += n
    return {"asked": {p: dict(c.most_common()) for p, c in sorted(asked.items(), key=lambda x: -x[1].total())},
            "missing": dict(missing.most_common(20)), "markdown": dict(markdown.most_common()),
            "views": {k: views[k] for k in KINDS}, "cut_short": len(groups) >= ROWS}


def cf_day(day: str, odir: Path) -> dict:
    cache = odir / "agents" / f"{day}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    since = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    s = summarize(_groups(since, since + timedelta(days=1), odir))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(s, indent=1))
    return s


def usage_day(day: str, hdir: Path, bdir: Path, odir: Path) -> dict:
    """None: not known. Before the usage log (2026-12-23) only HTTP asks were counted, the search page's among them."""
    row = gr.day_from_hits(day, hdir) or gr._saved(odir, day)
    if row:
        by = row["asks_by_surface"]
        return {"rest_asks": by.get("api", 0), "page_asks": by.get("site-tool", 0), "mcp_asks": by.get("mcp", 0),
                "mcp_requests": sum(row["mcp_requests"].values()), "by_ref": row["requests_by_ref"]}
    row = gr.day_from_bank(day, bdir) or {}
    return {"rest_asks": row.get("asks"), "page_asks": None, "mcp_asks": None, "mcp_requests": None, "by_ref": {}}


def report(days: int) -> list[dict]:
    today = datetime.now(timezone.utc).date()
    hdir, bdir, odir, out = gr.hits_dir(), gr.bank_dir(), gr.out_dir(), []
    for i in range(days, 0, -1):                          # finished UTC days only
        day = (today - timedelta(days=i)).isoformat()
        try:
            cf = cf_day(day, odir)
        except Refused as e:
            cf = {"why": str(e)}
        out.append({"day": day, "cloudflare": cf, "usage": usage_day(day, hdir, bdir, odir)})
    return out


def markdown(rows: list[dict]) -> str:
    out = ["| Day | /.well-known | Documents | Markdown pages | Views: assistants | crawlers | browsers | "
           "other | REST asks | Search page asks | MCP requests | MCP asks |", "|---" * 12 + "|"]
    asked, missing, whys = defaultdict(Counter), Counter(), Counter()
    for r in rows:
        c, u, n = r["cloudflare"], r["usage"], Counter()
        if "why" in c:
            whys[c["why"]] += 1
            cells = [None] * 7
        else:
            for p, by in c["asked"].items():
                asked[p].update(by)
                n["docs" if p.endswith(DOCS) else "known"] += sum(by.values())
            missing.update(c["missing"])
            cells = [n["known"], n["docs"], sum(c["markdown"].values()), *c["views"].values()]
        cells += [u[k] for k in ("rest_asks", "page_asks", "mcp_requests", "mcp_asks")]
        out.append(f"| {r['day']}{' (cut short)' if c.get('cut_short') else ''} | " + " | ".join(map(gr._f, cells)) + " |")
    out += ["", "By claimed agent, all days:"] + [f"- {p}: {gr._kv(dict(by.most_common()))}" for p, by in
                                                  sorted(asked.items(), key=lambda x: -x[1].total())]
    refs = Counter()
    for r in rows:
        refs.update(r["usage"]["by_ref"])
    out += ["", f"API and MCP requests by link tag: {gr._kv(dict(refs.most_common()), 50)}"]
    out += ["", f"Asked for and not there: {gr._kv(dict(missing.most_common()), 12)}"]
    return "\n".join(out + [f"Cloudflare, {n} days: {w}" for w, n in whys.items()])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dealfinder.atlas.agent_report", description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rows = report(max(1, a.days))
    print(json.dumps(rows, indent=1) if a.json else markdown(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
