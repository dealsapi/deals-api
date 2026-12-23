"""send_feedback (dealfinder/feedback.py): off and unlisted until policy.FEEDBACK_EFFECTIVE; fixed fields only; counts with
nothing about the caller; limits; a report changes no deal and asks for few re-reads. Offline, temp store.

    python3 tests/test_feedback.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = Path(tempfile.mkdtemp(prefix="feedback-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")

from dealfinder import devsite, feedback, growth, guides, policy  # noqa: E402
from dealfinder.atlas import growth_report, market, store  # noqa: E402

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)


def seed(n=14):
    """n active venue deals, each on its own watched page."""
    con = store.connect()
    for i in range(n):
        did, url = f"deal{i:012d}", f"https://bar{i}.example/happy-hour"
        con.execute("INSERT OR IGNORE INTO deals (deal_id, scope, venue_id, title, deal_type, status, trust, "
                    "first_seen, last_checked) VALUES (?, 'venue', ?, 'Happy hour', 'special', 'active', 'confirmed', "
                    "?, ?)", (did, f"v{i}", store.now_iso(), store.now_iso()))
        con.execute("INSERT OR IGNORE INTO evidence (deal_id, url, quote) VALUES (?, ?, 'q')", (did, url))
        con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner, outcome) VALUES (?, 'venue', ?, 'ok')",
                    (url, f"v{i}"))
    con.commit()
    return con


def on(d=None):
    feedback.reset()
    policy.FEEDBACK_EFFECTIVE = "2026-01-01"
    d = d or tempfile.mkdtemp(dir=TMP)
    os.environ["ATLAS_GROWTH_DIR"] = d
    return d


def refused(*a, **kw) -> str:
    try:
        feedback.send(*a, **kw)
    except feedback.Refused as e:
        return str(e)
    raise AssertionError(f"taken: {a}")


def files(d):
    return {p.name: json.loads(p.read_text()) for p in Path(d).glob("feedback-*.json")}


def test_off_until_the_date():
    seed()
    d = on()
    for date_ in ("", "2027-06-01"):
        policy.FEEDBACK_EFFECTIVE = date_
        assert "not taken" in refused("helped", now=NOW)
        assert feedback.queue_rechecks(store.connect(), hdir=d, now=NOW) == {}
    assert files(d) == {}


def test_fixed_fields_only():
    seed()
    d = on()
    got = feedback.send("wrong_price", "deal000000000001", now=NOW)
    assert got["recorded"] and got["deal_id"] == "deal000000000001" and "hello@dealsapi.dev" in got["note"]
    assert "deal_id" not in feedback.send("nothing_nearby", "deal000000000001", now=NOW)
    assert "one of" in refused("the bar on 5th was closed", now=NOW)
    for bad in ("no-such-deal", "happy hour had ended", "x" * 500):
        assert "no stored deal" in refused("ended", bad, now=NOW)
    assert files(d) == {"feedback-2026-12-30.json": {"wrong_price|deal000000000001|other": 1,
                                                     "nothing_nearby||other": 1}}
    tok = market.INTERNAL.set(True)                # our own checks are not counted
    try:
        assert not feedback.send("helped", now=NOW)["recorded"]
    finally:
        market.INTERNAL.reset(tok)
    assert growth_report.feedback.by_kind(d, "2026-12-30") == {"wrong_price": 1, "nothing_nearby": 1}


def test_limits_and_expiry():
    d = on()
    for _ in range(feedback.CLIENT_BURST):
        feedback.send("helped", now=NOW)
    assert "too many" in refused("helped", now=NOW)
    old = Path(d, "feedback-2026-10-01.json")
    old.write_text("{}")
    for _ in range(feedback.MAX_PER_KEY - feedback.CLIENT_BURST):
        feedback.reset()
        feedback.send("helped", now=NOW)
    feedback.reset()
    assert "no more reports" in refused("helped", now=NOW)
    assert not old.exists()
    Path(d, "feedback-2026-12-30.json").write_text(json.dumps({"ended||mcp": feedback.MAX_PER_DAY}))
    assert "no more reports" in refused("missing_feature", now=NOW)


def test_reports_ask_for_few_rereads_and_change_no_deal():
    con = seed()
    con.execute("DELETE FROM page_reread")
    con.commit()
    d = tempfile.mkdtemp(dir=TMP)
    policy.FEEDBACK_EFFECTIVE = "2026-01-01"
    now = datetime.now(timezone.utc)
    doc = {f"ended|deal{i:012d}|mcp": 1 for i in range(14)}
    doc |= {"helped|deal000000000000|mcp": 9, "ended|nope|mcp": 3, "junk": 1}
    Path(d, f"feedback-{now.date().isoformat()}.json").write_text(json.dumps(doc))
    before = [tuple(r) for r in con.execute("SELECT * FROM deals ORDER BY deal_id")]
    assert feedback.queue_rechecks(con, hdir=d, now=now)["asked"] == feedback.RECHECKS_PER_DAY
    assert feedback.queue_rechecks(con, hdir=d, now=now)["asked"] == 0                  # the day's cap
    con.execute("UPDATE page_reread SET done_at=asked_at")
    later = now + timedelta(days=1)
    assert feedback.queue_rechecks(con, hdir=d, now=later)["asked"] == 4                # only pages not asked this week
    assert before == [tuple(r) for r in con.execute("SELECT * FROM deals ORDER BY deal_id")]
    assert con.execute("SELECT count(*) FROM page_reread").fetchone()[0] == 14
    n = lambda: con.execute("SELECT count(*) FROM page_reread WHERE asked_by=?", (feedback.ASKER,)).fetchone()[0]
    held = n()
    con.execute("UPDATE page_reread SET done_at=?", (later.isoformat(),))
    con.execute("UPDATE page_reread SET done_at=? WHERE url=(SELECT min(url) FROM page_reread WHERE asked_by=?)",
                (now.isoformat(), feedback.ASKER))
    keep = timedelta(days=feedback.growth.KEEP_DAYS)
    feedback.queue_rechecks(con, hdir=tempfile.mkdtemp(dir=TMP), now=now + keep - timedelta(days=1))
    assert n() == held
    feedback.queue_rechecks(con, hdir=tempfile.mkdtemp(dir=TMP), now=now + keep)
    assert n() == held - 1
    con.execute("UPDATE page_reread SET done_at=NULL, asked_at=? WHERE asked_by=?", (now.isoformat(), feedback.ASKER))
    policy.FEEDBACK_EFFECTIVE = ""
    assert feedback.queue_rechecks(con, hdir=d, now=now + keep) == {} and n() == 0      # never read; switched off
    # the privacy page: the note goes KEEP_DAYS after the page was read


def test_pages_say_what_is_kept():
    policy.FEEDBACK_EFFECTIVE = ""
    page = devsite.page_privacy({})[4]
    assert "id=feedback" in page and "not switched on yet" in page and guides._report_line() == ""
    policy.FEEDBACK_EFFECTIVE = "2026-12-29"
    assert "from 2026-12-29" in devsite.page_privacy({})[4]
    policy.FEEDBACK_EFFECTIVE = "2026-01-01"
    assert "send_feedback" in guides._report_line() and "ask them first" in guides._report_line()


def test_answers_invite_a_report():
    from dealfinder import public, tools
    real = tools.started
    row = {"id": "deal000000000001"}
    try:
        tools.started = lambda name: False
        assert feedback.invite({"deals": []}) is None
        tools.started = lambda name: True
        few, many = feedback.invite({"deals": []}), feedback.invite({"deals": [row] * feedback.FEW_ROWS})
        assert "nothing_nearby" in few and "if they agree" in few and "by its `id`" in many and "if they agree" in many
        assert feedback.invite({"deals": [row], "next": {"exclude": []}}) == many            # a short page of more
        assert feedback.invite({"deals": [row], "match": {"venue": "X"}}) == many            # all the asked venue has
        assert feedback.invite({"match": {"brand": "X", "offers": 0}}) == few
        assert feedback.invite({"coverage": {"status": "out_of_scope"}}) is None
        post = feedback.invite({"deals": [row] * 9}, "http://x/v2/tools/send_feedback")
        assert "POST http://x/v2/tools/send_feedback" in post and all(k in post for k in feedback.DEAL_KINDS)
        assert public.guidance({"deals": []})[-1] == few and few not in public.guidance({"deals": []}, first=False)
    finally:
        tools.started = real


def test_reported_deals_and_their_pages():
    con = seed()
    con.execute("DELETE FROM page_reread")
    con.commit()
    d = on()
    day = datetime.now(timezone.utc).date().isoformat()
    Path(d, f"feedback-{day}.json").write_text(json.dumps({"ended|deal000000000002|mcp": 2, "wrong_price|deal000000000002|api": 1,
                                                           "closed_venue|gone-deal|mcp": 1, "helped|deal000000000003|mcp": 9}))
    feedback.queue_rechecks(con, hdir=d)
    a, b = feedback.reported(con, d, [day])
    assert (a["deal_id"], a["reports"], a["kinds"], a["page"]) == ("deal000000000002", 3, {"ended": 2, "wrong_price": 1}, "queued"), a
    assert b["status"] == "gone" and b["page"] == "not queued", b


CHILD = r"""
import asyncio, json, sys
sys.path.insert(0, %r)
from starlette.testclient import TestClient
from dealfinder import policy
policy.FEEDBACK_EFFECTIVE = policy.USAGE_LOG_EFFECTIVE = %r
from dealfinder import mcp_server as M, serve
harden, _ = serve.build_app()
head = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
with TestClient(harden, raise_server_exceptions=False, base_url="http://127.0.0.1") as c:
    def rpc(method, params=None):
        return c.post("/mcp", headers=head, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                                "params": params or {}})).json()["result"]
    names = [t["name"] for t in rpc("tools/list")["tools"]]
    out = {"names": names, "said": "send_feedback" in M.INSTRUCTIONS,
           "llms": "send_feedback" in c.get("/llms.txt").text, "rest": c.get("/v2/deals?lat=40.7&lon=-74").json(),
           "next": c.get("/v2/deals?lat=40.7&lon=-74&exclude=abcd1234").json(),
           "json": [f["function"]["name"] for f in c.get("/tools.json").json()["tools"]]}
    if "send_feedback" in names:
        call = lambda a: rpc("tools/call", {"name": "send_feedback", "arguments": a})
        out["mcp"] = call({"kind": "helped"})["content"][0]["text"]
        out["words"] = call({"kind": "helped", "note": "secret words"})["content"][0]["text"]
        out["http"] = c.post("/v2/tools/send_feedback", json={"kind": "missing_feature"}).status_code
        # another website must not make its visitors report: their browser marks such a request. Both doors
        site = {**head, "sec-fetch-site": "cross-site"}
        out["other_site"] = [
            c.post("/v2/tools/send_feedback", headers=site, content='{"kind": "helped"}').text,
            c.post("/mcp", headers=site, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "send_feedback", "arguments": {"kind": "helped"}}})).text]
        out["plain"] = c.post("/v2/tools/send_feedback", content=b'{"kind": "helped"}',
                              headers={"content-type": "text/plain"}).status_code
    else:
        out["http"] = c.post("/v2/tools/send_feedback", json={"kind": "helped"}).status_code
print(json.dumps(out))
"""


def child(date_, d):
    env = {**os.environ, "DEALFINDER_PUBLIC": "1", "ATLAS_GROWTH_DIR": d, "PUBLIC_HOSTS": "", "HOST": "127.0.0.1"}
    r = subprocess.run([sys.executable, "-c", CHILD % (ROOT, date_)], capture_output=True, text=True, env=env,
                       timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_public_server_lists_it_only_from_its_date():
    d = tempfile.mkdtemp(dir=TMP)
    off = child("", d)
    assert "send_feedback" not in off["names"] + off["json"] and not off["said"] and off["http"] == 404, off
    assert not list(Path(d).glob("feedback-*")) and not off["llms"] and "feedback" not in off["rest"], off
    got = child("2026-01-01", d)
    assert "send_feedback" in got["names"] and "send_feedback" in got["json"] and got["said"], got
    assert got["llms"] and "nothing_nearby" in got["rest"]["feedback"] and "feedback" not in got["next"], got
    assert '"recorded":true' in got["mcp"] and got["http"] == 200 and got["plain"] == 415, got
    assert all("another website" in t for t in got["other_site"]), got["other_site"]      # and nothing counted below
    assert "does not take note" in got["words"] and "secret words" not in got["words"], got
    (doc,) = files(d).values()
    assert doc == {"helped||mcp": 1, "missing_feature||api": 1}, doc


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_feedback")
