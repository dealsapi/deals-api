#!/usr/bin/env python3
"""The market-data bank (atlas/market.py) and `jobs market-export`. Offline: temp folders and a temp store, the map
layer stubbed (no network), no model (tests/atlas/_nomodel.py).

  .venv/bin/python tests/atlas/test_market_bank.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import csv
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-market-bank-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_MARKET_BANK", "ATLAS_INTERNAL_DIGEST"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

venues_stub = types.ModuleType("dealfinder.atlas.venues")
venues_stub.tz_of = lambda lat, lon: "America/New_York"
venues_stub.area_label = lambda lat, lon: "Testville, NY"
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: "Testville, NY"
venues_stub.geocode_place = lambda text: None
sys.modules["dealfinder.atlas.venues"] = venues_stub

from dealfinder import policy  # noqa: E402
from dealfinder.atlas import keep as K, market as M, search as S, store  # noqa: E402

SHIPPED = (M.POLICY_EFFECTIVE, M.POLICY_VERSION)

NYC = (40.735913, -73.991127)                     # a precise point: nothing this fine may reach the bank
AFTER = datetime(2026, 12, 20, 18, 47, 31, tzinfo=timezone.utc)
_n = [0]


def bank(effective="2026-12-18", version="2026-12-15", acl_parent=False):
    """A fresh bank folder (optionally inside a folder whose ACL every child inherits, like the server account's data
    folder), and the policy date patched in (the module's copy of dealfinder/policy.py's)."""
    _n[0] += 1
    parent = TMP / f"data{_n[0]}"
    parent.mkdir()
    if acl_parent and sys.platform == "darwin":
        subprocess.run(["chmod", "+a", "everyone allow read,write,append,add_file,delete_child,file_inherit,"
                        "directory_inherit", str(parent)], check=True)
    os.environ["ATLAS_MARKET_BANK"] = str(parent / "market")
    M.POLICY_EFFECTIVE, M.POLICY_VERSION = effective or "", version or ""
    M._PRUNED["day"] = None
    return parent / "market"


def lines(d):
    out = []
    for f in sorted(Path(d).glob("bank-*.jsonl")) if Path(d).exists() else []:
        out += [json.loads(x) for x in f.read_text().splitlines()]
    return out


def test_off_by_default():
    """No effective date (policy.py's default until the pages deploy) or no bank folder: nothing is written. The date
    is policy.py's and no other: an env var cannot open the gate."""
    assert SHIPPED == (policy.POLICY_EFFECTIVE, policy.POLICY_VERSION), "one date for the pages and the bank"
    d = bank(effective=None)
    os.environ["ATLAS_POLICY_EFFECTIVE"] = "2026-01-01"
    try:
        assert M.record(*NYC, {"categories": ["drinks"]}, 3, "partial", now=AFTER) is False
    finally:
        os.environ.pop("ATLAS_POLICY_EFFECTIVE")
    assert not d.exists()
    M.POLICY_EFFECTIVE = "2026-12-18"
    os.environ.pop("ATLAS_MARKET_BANK")
    assert M.record(*NYC, None, 3, "partial", now=AFTER) is False
    for bad in ("soon", "2026-12-18T00:00:00"):    # unreadable, or a time with no offset: off, not guessed
        bank(effective=bad)
        assert M.policy_effective() is None and M.record(*NYC, None, 1, "partial", now=AFTER) is False


def test_nothing_before_the_effective_date():
    d = bank(effective="2026-12-18")
    eff = M.policy_effective()
    assert eff == datetime(2026, 12, 18, 12, tzinfo=timezone.utc), "a bare date starts at 00:00 UTC-12"
    assert not M.record(*NYC, None, 2, "partial", now=datetime(2026, 12, 18, 11, 59, tzinfo=timezone.utc))
    assert not M.record(*NYC, None, 2, "partial", now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert lines(d) == []
    assert M.record(*NYC, None, 2, "partial", now=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    assert len(lines(d)) == 1
    bank(effective="2026-12-18T09:00:00-08:00")
    assert M.policy_effective() == datetime(2026, 12, 18, 17, tzinfo=timezone.utc)


def test_row_holds_only_what_the_policy_allows():
    d = bank(version="v2")
    intent = {"categories": ["drinks"], "items": ["taco"], "text": "tacos for my date with Sam", "client": "abc123",
              "ip": "203.0.113.9"}
    assert M.record(*NYC, intent, 7, "partial", now=AFTER)
    assert M.record(*NYC, {"categories": ["drinks"]}, 0, "<script>", now=AFTER)
    rows = lines(d)
    assert len(rows) == 2
    r = rows[0]
    assert set(r) == set(M.FIELDS), r
    assert r["hour"] == "2026-12-20T18:00Z", "time truncated to the hour"
    assert r["kind"] == "item" and r["n_deals"] == 7 and r["coverage"] == "partial" and r["policy_version"] == "v2"
    assert rows[1]["kind"] == "drinks" and rows[1]["coverage"] == "other", "coverage is a code word or 'other'"
    # the 0.02-degree release grid, never finer
    assert (r["lat"], r["lon"], r["area"]) == (40.72, -74.0, "2036_-3700"), r
    for v in (r["lat"], r["lon"]):
        assert abs(v * 50 - round(v * 50)) < 1e-9, "a grid corner, not a position"
    blob = json.dumps(rows)
    for leak in ("taco", "Sam", "abc123", "203.0.113", "40.73", "-73.99", "18:47", ":31"):
        assert leak not in blob, (leak, blob)
    # an empty version falls back to the effective date
    d2 = bank(effective="2026-12-18", version="")
    assert M.record(*NYC, None, 1, "partial", now=AFTER) and lines(d2)[0]["policy_version"] == "2026-12-18"


def test_grid_snap_edges():
    for (lat, lon), want in (((40.74, -74.0), (40.74, -74.0)), ((40.7599999, -73.98), (40.74, -73.98)),
                             ((0.0, 0.0), (0.0, 0.0)), ((-33.871, 151.209), (-33.88, 151.2)),
                             ((32.7157, -117.1611), (32.7, -117.18))):
        _, la, lo = M.snap(lat, lon)
        assert (la, lo) == want, ((lat, lon), (la, lo), want)
        assert la <= lat + 1e-9 and lo <= lon + 1e-9 and lat - la < 0.02 + 1e-9 and lon - lo < 0.02 + 1e-9


def test_files_are_writable_only_by_the_writer():
    """Folder 755 and files 644 with every inherited ACL entry removed: only the account that writes the bank (the
    server's account in production) can change it; the data folder's inherited ACLs (which give the owner write) are
    stripped."""
    d = bank(acl_parent=True)
    assert M.record(*NYC, None, 1, "partial", now=AFTER)
    f = d / "bank-2026-12.jsonl"
    assert stat.S_IMODE(d.stat().st_mode) == 0o755 and stat.S_IMODE(f.stat().st_mode) == 0o644
    if sys.platform == "darwin":
        for p in (d, f):
            ls = subprocess.run(["ls", "-led", str(p)], capture_output=True, text=True).stdout
            assert len(ls.strip().splitlines()) == 1, f"ACL entries left on {p}:\n{ls}"
        parent_ls = subprocess.run(["ls", "-led", str(d.parent)], capture_output=True, text=True).stdout
        assert "everyone" in parent_ls, "the test's parent folder does carry an inheritable ACL"
    # append-only: a second month is a second file, the first is untouched
    before = f.read_bytes()
    assert M.record(*NYC, None, 1, "partial", now=AFTER + timedelta(days=15))
    assert f.read_bytes() == before and (d / "bank-2027-01.jsonl").exists()


def test_bank_survives_a_snapshot_swap():
    """The bank sits beside the snapshot, not in it: replacing atlas.db (what ops/atlas-public-snapshot.sh does) leaves
    it as it was."""
    d = bank()
    snap = d.parent / "atlas.db"
    snap.write_bytes(b"old snapshot")
    assert M.record(*NYC, None, 4, "partial", now=AFTER)
    (d.parent / "atlas.db.new").write_bytes(b"new snapshot")
    os.replace(d.parent / "atlas.db.new", snap)
    assert len(lines(d)) == 1


def _fill(d, n, lat, lon, kind_intent, hour):
    for i in range(n):
        assert M.record(lat, lon, kind_intent, i % 3, "partial", now=hour)


def test_export_suppresses_small_cells():
    d = bank()
    mon18 = datetime(2026, 12, 21, 18, 5, tzinfo=timezone.utc)         # a Monday
    _fill(d, 12, *NYC, {"categories": ["drinks"]}, mon18)                # 12 asks: published
    _fill(d, 3, *NYC, {"categories": ["food"]}, mon18)                   # 3 asks, same area and hour: suppressed
    _fill(d, 9, 32.7157, -117.1611, None, mon18)                         # 9 asks in San Diego: suppressed at k=10
    _fill(d, 10, 32.7157, -117.1611, None, mon18 + timedelta(days=7))    # next Monday, same hour of week: adds up
    res = M.aggregate(M.read_bank(str(d)), k=10)
    got = {(c["area"], c["hour_of_week_utc"], c["kind"]): c["asks"] for c in res["cells"]}
    assert got == {("2036_-3700", 18, "drinks"): 12, ("1635_-5859", 18, "any"): 19}, got
    assert res["suppressed_cells"] == 1 and res["suppressed_asks"] == 3
    assert all(c["asks"] >= 10 for c in res["cells"])
    small = M.aggregate(M.read_bank(str(d)), k=3)
    assert {c["kind"] for c in small["cells"]} == {"drinks", "food", "any"} and small["suppressed_cells"] == 0
    # since / until bound the period; a policy filter keeps one version's rows
    assert M.aggregate(M.read_bank(str(d)), k=10, until="2026-12-22T00:00Z")["cells"][0]["kind"] == "drinks"
    assert M.aggregate(M.read_bank(str(d), policy="other"), k=1)["cells"] == []
    # a row that carries anything beyond the bank's fields is never read
    with open(d / "bank-2026-12.jsonl", "a") as fh:
        fh.write(json.dumps({**lines(d)[0], "ip": "203.0.113.9"}) + "\n" + '{"torn": \n')
    assert sum(1 for _ in M.read_bank(str(d))) == 12 + 3 + 9 + 10


def test_cli_market_export():
    """No row from before the effective date leaves the bank, whichever policy version is named (/privacy)."""
    cut = M.datetime.fromisoformat(policy.POLICY_EFFECTIVE).replace(tzinfo=timezone.utc)
    before, after = cut - timedelta(days=3), cut + timedelta(days=4)
    d = bank(version="2026-12-15")
    _fill(d, 30, *NYC, {"categories": ["food"]}, before)       # an earlier policy
    M.POLICY_VERSION = policy.POLICY_VERSION
    _fill(d, 20, *NYC, {"categories": ["food"]}, before)       # the version in force, but too early
    _fill(d, 11, *NYC, {"categories": ["drinks"]}, after)
    _fill(d, 4, *NYC, None, after)
    out = TMP / "export.csv"

    cleared = ("import sys; from dealfinder.atlas import jobs, keep as K; "
               "K.KEEP['market-export'] = K.KEEP['market-export']._replace(sale='sell'); sys.exit(jobs.main(sys.argv[1:]))")

    def run(*a):
        p = subprocess.run([sys.executable, "-c", cleared, "market-export", "--bank", str(d), *a], cwd=ROOT,
                           env={**os.environ}, capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr[-2000:]
        return p.stdout
    p = subprocess.run([sys.executable, "-m", "dealfinder.atlas.jobs", "market-export", "--bank", str(d), "--out", str(out)], cwd=ROOT,
                       env={**os.environ}, capture_output=True, text=True, timeout=120)
    assert p.returncode and "not cleared for sale" in p.stderr and not out.exists(), "refused as things stand"
    summary = json.loads(run("--out", str(out)).strip().splitlines()[-1])
    assert summary == {"k": 10, "cells": 1, "suppressed_cells": 1, "suppressed_asks": 4, "refused_before_effective": 20,
                       "out": str(out)}, summary
    assert [(r["kind"], r["asks"]) for r in csv.DictReader(out.open())] == [("drinks", "11")]
    assert len(json.loads(run("--k", "4", "--format", "json"))["cells"]) == 2
    assert json.loads(run("--k", "1", "--format", "json", "--policy-version", "2026-12-15"))["cells"] == []
    M.POLICY_EFFECTIVE, real = "", K.KEEP["market-export"]
    K.KEEP["market-export"] = real._replace(sale="sell")
    try:
        M.export(str(d))
        raise AssertionError("exported with no effective date")
    except ValueError as e:
        assert "effective date" in str(e)
    finally:
        K.KEEP["market-export"] = real


def test_an_ask_is_banked_through_search():
    """The hook in search.search: one ask, one coarse event (and the store's own request log still written)."""
    d = bank(effective="2026-01-01")
    con = store.connect()
    S.search(*NYC, intent="happy hour")
    S.flush_writes()
    rows = lines(d)
    assert len(rows) == 1, rows
    assert rows[0]["area"] == "2036_-3700" and rows[0]["kind"] == "happy_hour", rows
    assert con.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1
    M.POLICY_EFFECTIVE = ""
    S.search(*NYC, intent="happy hour")
    assert len(lines(d)) == 1, "gate closed: the ask is answered and logged, but not banked"


def test_retention_deletes_month_files_at_24_months():
    """Rows kept up to 24 months: bank-2026-12 goes on 2028-12-01 (its newest row then 23 months old, its oldest 24),
    never later; other files are left alone. The server runs it on its first ask of each UTC day."""
    d = bank()
    d.mkdir()
    for name in ("bank-2026-11.jsonl", "bank-2026-12.jsonl", "bank-2027-01.jsonl", "notes.txt", "bank-2026-1.jsonl"):
        (d / name).write_text("")
    assert M.prune(str(d), now=datetime(2028, 11, 30, 23, tzinfo=timezone.utc)) == ["bank-2026-11.jsonl"]
    assert M.prune(str(d), now=datetime(2028, 12, 1, 0, 5, tzinfo=timezone.utc)) == ["bank-2026-12.jsonl"]
    assert sorted(p.name for p in d.iterdir()) == ["bank-2026-1.jsonl", "bank-2027-01.jsonl", "notes.txt"]
    # through record(): the first ask of a day prunes, later asks that day do not look again
    (d / "bank-2026-12.jsonl").write_text("")
    assert M.record(*NYC, None, 1, "partial", now=datetime(2028, 12, 2, 9, tzinfo=timezone.utc))
    assert not (d / "bank-2026-12.jsonl").exists()
    (d / "bank-2026-12.jsonl").write_text("")
    assert M.record(*NYC, None, 1, "partial", now=datetime(2028, 12, 2, 10, tzinfo=timezone.utc))
    assert (d / "bank-2026-12.jsonl").exists(), "once a day"
    assert M.prune(str(TMP / "missing")) == []


def test_internal_checks_are_not_banked():
    """Our smoke and health checks: the secret whose sha256 is in ATLAS_INTERNAL_DIGEST counts from anywhere (through
    the tunnel every request is loopback); "1" only on a direct loopback request with no forwarding header."""
    import hashlib
    secret = "s3cret-check-key-0123456789abcdef"
    dg = TMP / "internal-check.sha256"
    dg.write_text(hashlib.sha256(secret.encode()).hexdigest() + "\n")
    os.environ["ATLAS_INTERNAL_DIGEST"] = str(dg)
    try:
        tunnel = {"x-forwarded-for": "198.51.100.7", "cf-connecting-ip": "198.51.100.7"}
        assert M.is_internal({**tunnel, "x-dealsapi-internal": secret}, "127.0.0.1")
        assert not M.is_internal({**tunnel, "x-dealsapi-internal": "1"}, "127.0.0.1"), "1 through the tunnel"
        assert not M.is_internal({**tunnel, "x-dealsapi-internal": secret[:-1] + "X"}, "127.0.0.1")
        assert not M.is_internal({**tunnel}, "127.0.0.1")
        assert M.is_internal({"x-dealsapi-internal": "1"}, "127.0.0.1"), "a direct local probe"
        assert not M.is_internal({"x-dealsapi-internal": "1"}, "10.0.0.5")
        os.environ["ATLAS_INTERNAL_DIGEST"] = str(TMP / "none.sha256")
        assert not M.is_internal({**tunnel, "x-dealsapi-internal": secret}, "127.0.0.1"), "no digest: no secret"
    finally:
        os.environ.pop("ATLAS_INTERNAL_DIGEST", None)
    d = bank()
    tok = M.INTERNAL.set(True)
    try:
        assert M.record(*NYC, None, 1, "partial", now=AFTER) is False
    finally:
        M.INTERNAL.reset(tok)
    assert M.record(*NYC, None, 1, "partial", now=AFTER) and len(lines(d)) == 1


def test_mcp_calls_are_never_banked():
    """(2026-12-15, Claude directory "conversation data" attestation) a deals_near call through the MCP server, or
    through POST /v2/tools/deals_near (the same MCP tool), is answered but writes nothing to the bank, whoever the
    client is; the REST form of the same ask (public.deals_near, GET /v2/deals) still banks, so the bank was live."""
    import asyncio
    from dealfinder import mcp_server, public
    d = bank(effective="2026-01-01")
    for args in ({"near": {"lat": NYC[0], "lon": NYC[1]}, "q": "happy hour"},
                 {"near": {"lat": NYC[0], "lon": NYC[1]}}):
        res = asyncio.run(mcp_server.mcp.call_tool("deals_near", args))
        content = res.content if hasattr(res, "content") else res
        text = "".join(getattr(c, "text", "") for c in content)
        assert not getattr(res, "is_error", False) and '"say"' in text, text[:300]
        # how to read the answer rides in the result (the tool description only describes): guidance, say first
        assert json.loads(text)["guidance"][0].startswith("`say` is a complete answer"), text[:300]
    S.flush_writes()
    assert lines(d) == [], "an MCP call is never banked"
    assert M.VIA_MCP.get() is False, "the flag does not leak out of the tool call"
    public.deals_near(lat=NYC[0], lon=NYC[1], q="happy hour")
    S.flush_writes()
    assert len(lines(d)) == 1, "the REST path banks (so the MCP result above is not a dead bank)"


def test_check_script_sends_the_header():
    """ops/atlas-public-check.sh: the header reaches the server (here "1" to a loopback URL with no Keychain item)."""
    import http.server
    import threading
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path.split("?")[0], self.headers.get("X-Dealsapi-Internal")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {**os.environ, "ATLAS_CHECK_URL": f"http://127.0.0.1:{srv.server_port}/v2/deals?lat=1&lon=1",
           "ATLAS_INTERNAL_KEYCHAIN_SERVICE": "dealsapi-test-no-such-item"}
    p = subprocess.run(["zsh", str(ROOT / "ops/atlas-public-check.sh")], env=env, capture_output=True, text=True,
                       timeout=30)
    srv.shutdown()
    srv.server_close()
    assert p.returncode == 0 and p.stdout.strip() == "200", (p.returncode, p.stdout, p.stderr)
    assert seen == [("/robots.txt", None), ("/v2/deals", "1")], seen


def test_every_link_for_assistants_is_tagged_and_next_keeps_the_tag():
    """(2026-12-22, /privacy) the API's llms.txt and "For AI assistants" blocks: each search link carries an assistant tag. The
    next page of a tagged ask is tagged too, so it stays out of the bank; without a tag, `next` is as before."""
    import re
    from starlette.testclient import TestClient
    from dealfinder import devsite, growth, web
    from starlette.applications import Starlette
    from starlette.routing import Route
    from dealfinder import serve
    growth.channel_tags()
    link = re.compile(r"https?://[^\s<>\"'`)]+/(?:v2/deals\?|mcp\b)[^\s<>\"'`)]*")

    def tagged(text, least):
        found = [u.replace("&amp;", "&") for u in link.findall(text)]
        assert len(found) >= least, found
        for u in found:
            assert growth.carried_ref(u.partition("?")[2].rstrip(".,;")) in growth._CH["assistants"], u
    app = Starlette(routes=[Route("/llms.txt", web.llms_txt), Route("/", web.page_home), Route("/v2/deals", web.api_v2_deals)])
    c = TestClient(serve.Harden(app, public=True))
    old, web._areas = web._areas, lambda *a: [{"label": "Testville", "n": 3, "lat": 40.7, "lon": -73.9}]
    try:
        tagged(c.get("/llms.txt").text, 3)
        tagged(c.get("/").text.split("<h2>For AI assistants</h2>")[1], 4)
    finally:
        web._areas = old
    tagged(devsite.agent_block("site-city", 40.7, -73.9), 2)
    tagged(devsite.llms_txt("2026-12-22"), 2)
    nxt = {"lat": 40.7, "lon": -73.9, "limit": 10, "exclude": ["a1", "b2"]}
    plain = web._next_url(dict(nxt), q="tacos")
    assert "ref=" not in plain and web._next_url(dict(nxt), q="tacos", ref="llms-txt") == plain + "&ref=llms-txt"
    # end to end: page one and its `next`, tagged and not
    real = web.V.deals_near
    seen = []

    def fake(**kw):
        seen.append(M.VIA_MCP.get())
        return {"say": "x", "deals": [], "next": dict(nxt)}
    web.V.deals_near = fake
    try:
        for ref, marked in (("&ref=llms-txt", True), ("&src=site-city", True), ("", False), ("&ref=reddit", False)):
            seen.clear()
            r = c.get("/v2/deals?lat=40.7&lon=-73.9&q=tacos" + ref).json()
            assert c.get("/v2/deals?" + r["next"].partition("?")[2]).status_code == 200
            assert seen == [marked, marked], (ref, seen, r["next"])
    finally:
        web.V.deals_near = real


def test_an_assistant_on_the_http_api_is_not_banked():
    """(2026-12-22, /privacy) a request whose user agent names an AI assistant is marked by serve.Harden like an MCP
    call; a browser or a script is not, and the mark does not outlive the request."""
    import asyncio
    from dealfinder import growth, serve
    assert growth.ASSISTANTS <= {f for f, _rx in growth._UA_FAMILIES}
    seen = []

    async def app(scope, receive, send):
        seen.append(M.VIA_MCP.get())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def one(ua, query=b""):
        async def send(_msg):
            pass

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        await serve.Harden(app, public=True)({"type": "http", "path": "/v2/deals", "method": "GET", "query_string": query,
                                              "headers": [(b"user-agent", ua)], "client": ("203.0.113.5", 1)}, receive, send)
        return M.VIA_MCP.get()
    for ua, marked in ((b"Claude-User/1.0", True), (b"Mozilla/5.0 (compatible; ChatGPT-User/1.0)", True),
                       (b"Mozilla/5.0 (compatible; MistralAI-User/1.0)", True), (b"DuckAssistBot/1.2", True),
                       (b"meta-externalfetcher/1.1", True), (b"meta-webindexer/1.1", True), (b"codex_cli_rs/0.9", True),
                       (b"Mozilla/5.0 (Macintosh)", False), (b"curl/8.7", False), (b"DuckDuckBot/1.1", False)):
        assert asyncio.run(one(ua)) is False and seen[-1] is marked, ua
    from dealfinder import devsite
    growth.channel_tags()
    assert set(devsite.AGENT_REFS) <= growth._CH["assistants"], "every link in a For AI assistants block is marked"
    people = {"site", "github", "devto", "bluesky", "hn", "reddit", "x", "producthunt", "outreach"}
    assert growth.channel_tags() - growth._CH["assistants"] == people, "a new tag is an assistant's until it is marked for people"
    for q, marked in ((b"ref=llms-txt", True), (b"lat=1&ref=site-city", True), (b"src=GLAMA", True), (b"ref=reddit", False),
                      (b"ref=site", False), (b"q=llms-txt", False),
                      (b"ref=llms-txt&ref=reddit", True), (b"ref=no-such-tag", False)):
        assert asyncio.run(one(b"curl/8.7", q)) is False and seen[-1] is marked, q


if __name__ == "__main__":
    fns = [f for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", f.__name__, repr(e)[:300])
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
