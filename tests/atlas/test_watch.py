"""Offline unit tests for change detection (dealfinder/atlas/watch.py, `jobs watch`).

No network: the fetch goes through verify._get on an httpx MockTransport (robots.txt answered by the fake site), so
the conditional headers, the 304 path, refusals and rest periods are exercised on the production fetch function.
Each test runs on its own temporary atlas DB; data/atlas.db is never touched.

    .venv/bin/python tests/atlas/test_watch.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_watch_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import store, watch  # noqa: E402

_n = [0]

PAGE = """<html><head><title>Bar</title><script>var t = Date.now();</script></head><body>
<header><nav><a href="/">Home</a><a href="/menu">Menu</a></nav></header>
<main><h1>Happy Hour</h1><p>Mon-Fri 4-7pm: $5 drafts, $7 margaritas</p>
<div data-cfg='{"a": "x>y"}'>Half-price oysters Tuesday 5-6pm</div>
<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list of
natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>
<p>Rendered at 12:01:33 · 3 minutes ago</p></main>
<footer>© 2026 Bar LLC. All rights reserved.</footer></body></html>"""


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    return store.connect()


# ------------------------------------------------------------------------------------------------- normaliser
def test_normalise_keeps_offer_text_drops_chrome_and_junk():
    b = watch.normalise(PAGE)
    assert "mon-fri 4-7pm: $5 drafts, $7 margaritas" in b, b
    assert "half-price oysters tuesday 5-6pm" in b, b
    joined = " ".join(b)
    for junk in ("home", "date.now", "12:01:33", "minutes ago", "all rights reserved", "x>y"):
        assert junk not in joined, (junk, b)


def test_hash_is_stable_against_rotating_junk():
    a = PAGE
    b = PAGE.replace("12:01:33", "18:44:09").replace("3 minutes", "9 minutes").replace("© 2026", "© 2025-2027")
    b = b.replace("var t = Date.now();", "var t = 1795115517; var nonce='a8F3kQ9zLm2Xp7Rt5Vw1Yb4Nc6Hd0Jg';")
    assert watch.page_hash(watch.normalise(a)) == watch.page_hash(watch.normalise(b))


def test_hash_changes_when_a_price_changes():
    b = PAGE.replace("$5 drafts", "$6 drafts")
    assert watch.page_hash(watch.normalise(PAGE)) != watch.page_hash(watch.normalise(b))


def test_duplicate_blocks_kept_once_in_order():
    raw = "<p>Taco Tuesday $2 tacos 5-9pm</p><p>About us</p><p>Taco Tuesday $2 tacos 5-9pm</p>"
    assert watch.normalise(raw) == ["taco tuesday $2 tacos 5-9pm", "about us"]


def test_script_leaking_through_a_broken_tag_is_dropped():
    raw = '<p>self.__next_f.push([1,"1:\\"$sreact.fragment\\"\\n2:i[363575"])</p><p>$4 wings Thursday 4-8pm</p>'
    assert watch.normalise(raw) == ["$4 wings thursday 4-8pm"]


def test_changed_blocks_and_relevance():
    old = watch.normalise(PAGE)
    new_raw = PAGE.replace("Half-price oysters Tuesday 5-6pm", "Half-price oysters Wednesday 5-6pm").replace(
        "<p>Rendered", "<p>Meet our new chef Ana, joining from Lisbon</p><p>Rendered")
    blocks = watch.normalise(new_raw)
    new, gone = watch.changed_blocks([watch.block_hash(x) for x in old], blocks)
    assert "half-price oysters wednesday 5-6pm" in new and gone == 1, (new, gone)
    rel = watch.relevant_text(new, blocks, [])
    assert rel and "wednesday" in rel
    # a change that states no offer sends nothing to the model
    only_chef = [x for x in new if "chef" in x]
    assert watch.relevant_text(only_chef, blocks, []) is None


def test_relevant_text_includes_a_block_holding_a_stored_quote():
    blocks = ["welcome", "our famous burger night is back every monday", "contact"]
    assert watch.relevant_text([blocks[1]], blocks, ["Our famous burger night is back"]) is not None


# ------------------------------------------------------------------------------------------------- watch state
def test_judge_outcomes():
    got = {"status": 200, "text": PAGE, "etag": '"v1"', "last_modified": None, "bytes": len(PAGE)}
    o, st = watch.judge(None, got)
    assert o == "new" and st["etag"] == '"v1"' and st["page_hash"]
    prev = {**st}
    assert watch.judge(prev, got)[0] == "unchanged_hash"
    assert watch.judge(prev, {**got, "text": PAGE.replace("$7", "$8")})[0] == "changed"
    assert watch.judge(prev, {"status": 304, "text": ""})[0] == "unchanged_304"
    assert watch.judge(prev, {"status": 403, "refused": True})[0] == "refused"
    assert watch.judge(prev, {"status": 0, "error": "timeout"})[0] == "failed"
    assert watch.judge(None, {"status": 200, "text": "<div id=root></div>"})[0] == "thin"
    assert watch.judge(prev, {"status": 0, "skipped": True, "error": "resting"})[0] == "skipped"


def test_cadence_halves_on_change_and_grows_when_quiet():
    assert watch.next_interval_h({"interval_h": 24}, "changed") == 12
    assert watch.next_interval_h({"interval_h": 24}, "unchanged_hash") == 36
    assert watch.next_interval_h({"interval_h": 160}, "unchanged_304") == watch.MAX_INTERVAL_H
    assert watch.next_interval_h({"interval_h": 12}, "changed") == watch.MIN_INTERVAL_H
    assert watch.next_interval_h(None, "new") == 24


def test_save_keeps_last_good_state_on_304_and_failure():
    con = fresh_db()
    got = {"status": 200, "text": PAGE, "etag": '"v1"', "last_modified": "Wed, 18 Nov 2026 10:00:00 GMT"}
    o, st = watch.judge(None, got)
    watch.save(con, "https://bar.test/hh", "venue", "node/1", o, st, None)
    prev = watch._row(con, "https://bar.test/hh")
    for outcome, g in (("unchanged_304", {"status": 304}), ("failed", {"status": 0, "error": "timeout"})):
        o2, st2 = watch.judge(prev, g)
        assert o2 == outcome
        watch.save(con, "https://bar.test/hh", "venue", "node/1", o2, st2, prev)
        row = watch._row(con, "https://bar.test/hh")
        assert row["page_hash"] == prev["page_hash"] and row["etag"] == '"v1"' and row["outcome"] == outcome, row
        prev = row
    assert row["checks"] == 3 and row["changes"] == 0
    o3, st3 = watch.judge(prev, {**got, "text": PAGE.replace("$5", "$4")})
    watch.save(con, "https://bar.test/hh", "venue", "node/1", o3, st3, prev, 1, 1, True)
    row = watch._row(con, "https://bar.test/hh")
    assert row["changes"] == 1 and row["needs_extract"] == 1 and row["changed_at"]
    watch.mark_extracted(con, "https://bar.test/hh")
    row = watch._row(con, "https://bar.test/hh")
    assert row["needs_extract"] == 0 and row["extracted_hash"] == row["page_hash"]


# ------------------------------------------------------------------------------------------- fetch (fake site)
def _fake_client(handler, seen):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(handler), **kw)
    return real, client


def _run_fetch(handler, items, **kw):
    seen = []
    real, fake = _fake_client(handler, seen)
    lf.client = fake
    try:
        return watch.fetch(items, gap_s=0.01, **kw)
    finally:
        lf.client = real


def test_fetch_sends_validators_and_reads_304():
    fresh_db()
    log = []

    def handler(req):
        log.append((req.url.path, req.headers.get("if-none-match"), req.headers.get("if-modified-since"),
                    req.headers.get("user-agent")))
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        if req.headers.get("if-none-match") == '"v1"':
            return lf.httpx.Response(304, headers={"etag": '"v1"'})
        return lf.httpx.Response(200, html=PAGE, headers={"etag": '"v1"', "last-modified": "Wed, 18 Nov 2026 10:00:00 GMT"})

    r1 = _run_fetch(handler, [{"url": "https://bar.test/hh"}])["https://bar.test/hh"]
    assert r1["status"] == 200 and r1["etag"] == '"v1"' and r1["last_modified"], r1
    r2 = _run_fetch(handler, [{"url": "https://bar.test/hh", "etag": '"v1"', "last_modified": r1["last_modified"]}])
    assert r2["https://bar.test/hh"]["status"] == 304, r2
    page_reqs = [x for x in log if x[0] == "/hh"]
    assert page_reqs[0][1] is None and page_reqs[1][1] == '"v1"' and page_reqs[1][2], page_reqs
    assert all(x[3] == lf.UA for x in log), log           # the honest User-Agent on every request


def test_fetch_stops_a_host_after_a_refusal_and_honours_robots_and_rests():
    fresh_db()
    hits = []

    def handler(req):
        hits.append(str(req.url))
        if req.url.path == "/robots.txt":
            body = "User-agent: *\nDisallow: /private\n" if req.url.host == "b.test" else ""
            return lf.httpx.Response(200 if body else 404, text=body)
        if req.url.host == "a.test":
            return lf.httpx.Response(403)
        return lf.httpx.Response(200, html=PAGE)

    out = _run_fetch(handler, [{"url": "https://a.test/1"}, {"url": "https://a.test/2"}, {"url": "https://b.test/private"},
                               {"url": "https://b.test/ok"}, {"url": "https://c.test/x"}],
                     skip=lambda u: "resting until 2026-12-01" if "c.test" in u else None)
    # the two a.test pages are fetched in parallel, so either can be asked (and refused) first: exactly one is
    # asked and refused, the other is answered from the host's rest without a request (review of PR #38: this
    # asserted a.test/1 first and failed about 1 run in 3)
    a = ["https://a.test/1", "https://a.test/2"]
    asked = [u for u in a if u in hits]
    assert len(asked) == 1, (hits, out)
    other = next(u for u in a if u not in asked)
    assert out[asked[0]]["refused"] and out[other].get("skipped") and not out[other].get("refused"), out
    assert out["https://b.test/private"]["status"] == 0 and "robots" in (out["https://b.test/private"]["error"] or "")
    assert "https://b.test/private" not in hits
    assert out["https://b.test/ok"]["status"] == 200
    assert not any("c.test" in h for h in hits) and out["https://c.test/x"]["skipped"]


def test_rests_are_shared_by_every_process_on_the_machine():
    """(2026-11-20, live) Peet's refused a rehearsal copy (429) at 04:01 and the live server fetched it again at 04:29:
    rests lived in one process (and brand-page rests in one DB). Now every refusal is written to one small shared file
    (livefetch.REST_FILE) that every verify._get reads: another process, and this one after forgetting, sends nothing."""
    import subprocess
    from types import SimpleNamespace
    from dealfinder.atlas import discover
    con = fresh_db()
    path = os.environ["ATLAS_REST_FILE"]
    hits = []

    def handler(req):
        hits.append(str(req.url))
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        return lf.httpx.Response(429 if req.url.host == "www.peets.test" else 200, html=PAGE)

    try:
        out = _run_fetch(handler, [{"url": "https://www.peets.test/deals"}])
        # (2026-12-06, "A throttle is not a refusal") a 429 is a throttle: not refused, but the host rests, shared
        assert out["https://www.peets.test/deals"]["throttled"] and not out["https://www.peets.test/deals"]["refused"], out
        assert json.load(open(path))["peets.test"][1] == 429
        lf._REST.clear()                      # this process forgets; the file remembers
        code = ("import json; from dealfinder import livefetch as lf; "
                "print(json.dumps([lf.resting('https://peets.test/menu'), lf.resting('https://www.other.test/')]))")
        r = subprocess.run([sys.executable, "-c", code], env=dict(os.environ), capture_output=True, text=True, cwd=str(ROOT))
        there, other = json.loads(r.stdout.strip().splitlines()[-1])
        assert there[0] == 429 and "shared" in there[1] and other is None, r.stdout + r.stderr
        n = len(hits)
        out = _run_fetch(handler, [{"url": "https://www.peets.test/menu"}, {"url": "https://www.other.test/x"}])
        assert hits[n:] == ["https://www.other.test/robots.txt", "https://www.other.test/x"], hits[n:]
        assert out["https://www.peets.test/menu"].get("skipped") or out["https://www.peets.test/menu"].get("refused"), out
        # an expired rest is no rest; a brand page's multi-day rest is shared for that page only
        lf.share_rest("old.test", time.time() - 5, 429, "x")
        assert lf.resting("https://old.test/") is None
        discover._note_brand_page(con, "https://www.chain.test/deals", SimpleNamespace(status=403, error="HTTP 403"))
        lf._REST.clear()
        assert lf.resting("https://chain.test/deals")[0] == 403 and lf.resting("https://www.chain.test/menu") is None
        until = json.load(open(path))["chain.test/deals"][0]
        assert until - time.time() > discover.BRAND_BLOCKED_DAYS * 86400 - 60, "the page rests as long as its brandblock"
        # several processes writing at once lose nothing (an exclusive lock, an atomic replace)
        w = ("import sys, time; from dealfinder import livefetch as lf\n"
             "for i in range(40): lf.share_rest(f'{sys.argv[1]}{i}.test', time.time() + 600, 429, 'x')")
        ps = [subprocess.Popen([sys.executable, "-c", w, tag], env=dict(os.environ), cwd=str(ROOT)) for tag in ("p", "q")]
        assert all(p.wait(60) == 0 for p in ps)
        keys = set(json.load(open(path)))
        assert all(f"{t}{i}.test" in keys for t in "pq" for i in range(40)), len(keys)
        # off: no file is read or written
        os.environ["ATLAS_REST_FILE"] = "off"
        lf.share_rest("nowhere.test", time.time() + 600, 429, "x")
        assert lf.shared_rests() == {} and "nowhere.test" not in json.load(open(path))
    finally:
        os.environ["ATLAS_REST_FILE"] = path
        lf._REST.clear()
        os.remove(path)


def test_run_end_to_end_two_passes_no_llm():
    con = fresh_db()
    state = {"v": 1}

    def handler(req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = PAGE if state["v"] == 1 else PAGE.replace("$7 margaritas", "$6 margaritas")
        return lf.httpx.Response(200, html=body)

    real, fake = _fake_client(handler, [])
    lf.client = fake
    try:
        t = [{"url": "https://bar.test/hh", "scope": "venue", "owner": "node/1"},
             {"url": "https://bar.test/menu", "scope": "venue", "owner": "node/1"}]
        r1 = watch.run(t)
        assert r1["outcomes"] == {"new": 2}, r1
        r2 = watch.run(t)
        assert r2["outcomes"] == {"unchanged_hash": 2} and r2["to_extract"] == 0, r2
        state["v"] = 2
        r3 = watch.run(t)
        assert r3["outcomes"] == {"changed": 2} and r3["to_extract"] == 2 and r3["calls"] == 0, r3
        row = watch._row(con, "https://bar.test/hh")
        assert row["needs_extract"] == 1 and row["changes"] == 1 and row["checks"] == 3
    finally:
        lf.client = real


def test_a_chain_page_is_hashed_with_its_flight_data_so_its_offer_changes_are_seen():
    """(2026-12-10, chain audit) A chain's script-rendered deals page (Sonic, BWW, Dunkin) is hashed as the brand job
    reads it, its own embedded data included (verify.with_embedded): it is no longer "thin" on every pass, and a
    price change in its flight data marks it for extraction. A venue page is hashed as served."""
    import json as _json
    con = fresh_db()
    state = {"price": "$1.99"}

    def page():
        line = f"Happy hour daily 2-4pm: half-price slushes and the Jr Bacon Cheeseburger for {state['price']}."
        more = ["Tax not included. Add-ons extra. Menu items include crispy tender wraps and small floats.",
                "Prices and participation may vary by location; offer available for a limited time only."]
        payload = "".join(f'{i + 26:x}:["$","p",null,{{"children":{_json.dumps(x)}}}]\n'
                          for i, x in enumerate([line] + more))
        return ("<html><body><nav>Menu Rewards</nav>"
                f"<script>self.__next_f.push([1,{_json.dumps(payload)}])</script></body></html>")

    def handler(req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        return lf.httpx.Response(200, html=page())

    real, fake = _fake_client(handler, [])
    lf.client = fake
    try:
        t = [{"url": "https://www.drivein.test/deals", "scope": "brand", "owner": "drivein"},
             {"url": "https://www.drivein.test/menu", "scope": "venue", "owner": "node/1"}]
        r1 = watch.run(t)
        assert watch._row(con, t[0]["url"])["outcome"] == "new", r1
        assert watch._row(con, t[1]["url"])["outcome"] == "thin", r1
        assert watch.run(t)["by_scope"]["brand"] == {"unchanged_hash": 1}
        state["price"] = "$2.49"
        r3 = watch.run(t, extract=False)
        assert r3["by_scope"]["brand"] == {"changed": 1} and r3["to_extract"] == 1, r3
        assert watch._row(con, t[0]["url"])["needs_extract"] == 1
    finally:
        lf.client = real
    # a chain page gets the brand job's longer request cap (olivegarden.com answers after ~9 s); a venue page the
    # live-ask cap
    from dealfinder.atlas import discover, verify
    it = watch.brand_item("https://www.slow.test/specials", etag="e")
    assert it["etag"] == "e" and it["req_timeout_s"] == discover.BRAND_REQ_TIMEOUT_S > verify.REQ_TIMEOUT_S
    assert it["budget_s"] >= discover.BRAND_REQ_TIMEOUT_S + 9


def test_chains_unread_for_a_week_are_due_a_brand_job():
    """(2026-12-10, chain audit) A page whose hash never changes was never extracted again, so an offer one extraction
    dropped stayed dropped (TGI Fridays' 50-cent wings), and an archive-only chain (McDonald's) was never re-read: a
    chain whose last brand job is older than REREAD_DAYS is due one, longest unread first, capped per pass."""
    con = fresh_db()
    now = datetime.now(timezone.utc)
    for bk, days in (("fresh", 1), ("week", 8), ("month", 30)):
        con.execute("INSERT INTO meta VALUES (?,?)", (f"brandpages:{bk}",
                    json.dumps({"at": (now - timedelta(days=days)).isoformat()})))
    con.commit()
    assert watch.reread_due(con, ["fresh", "week", "month", "never"], now) == ["never", "month", "week"]
    real = watch.REREAD_PER_PASS
    watch.REREAD_PER_PASS = 1
    try:
        assert watch.reread_due(con, ["fresh", "week", "month"], now) == ["month"]
        # (2026-12-22) more chains than that many a day can reach in the period: the pass takes its share of them
        many = [f"never{i}" for i in range(70)]
        assert len(watch.reread_due(con, many, now)) == 10, "70 chains in 7 days"
    finally:
        watch.REREAD_PER_PASS = real


# --------------------------------------------------------------------------- review of PR #37: adversarial cases
def test_hash_stable_against_reordered_cards_stamps_and_wrapping_form():
    cards = ["<div>$5 drafts Mon-Fri 4-7pm</div>", "<div>Half-price wings Tuesday 5-9pm</div>",
             "<div>Trivia night Wednesday 8pm, free entry</div>"]
    filler = "<p>" + "Our kitchen serves seasonal plates from local farms with a raw bar and wood-fired bread. " * 3 + "</p>"
    a = f"<html><body><form id=aspnetForm><input name=__VIEWSTATE value='dDwtMTA4MzE0MjEzOTs7Pg=='>" \
        f"{''.join(cards)}{filler}<p>Last updated Nov 19, 2026 at 3:04 pm</p></form></body></html>"
    b = f"<html><body><form id=aspnetForm><input name=__VIEWSTATE value='zZ9qLmQ2Xk8RtYw3Vb7Nc1Hd'>" \
        f"{''.join(reversed(cards))}{filler}<p>Last updated Nov 20, 2026 at 9:41 am</p></form></body></html>"
    na, nb = watch.normalise(a), watch.normalise(b)
    assert any("$5 drafts" in x for x in na), na          # a body wrapped in one <form> (ASP.NET) is still read
    assert sum(len(x) for x in na) >= watch.MIN_CHARS
    assert watch.page_hash(na) == watch.page_hash(nb), (na, nb)   # carousel order, view state and stamps: no change


def test_hash_sensitive_to_price_day_and_hour_changes():
    base = "<p>Happy hour Mon-Fri 4-7pm: $5 drafts</p>" + "<p>" + "Seasonal plates, local farms, raw bar. " * 8 + "</p>"
    h = watch.page_hash(watch.normalise(base))
    for new in (base.replace("$5", "$6"), base.replace("Mon-Fri", "Mon-Thu"), base.replace("4-7pm", "4-6pm"),
                base.replace("$5 drafts", "$5 drafts (members only)")):
        nb = watch.normalise(new)
        assert watch.page_hash(nb) != h, new
        changed, _ = watch.changed_blocks([watch.block_hash(x) for x in watch.normalise(base)], nb)
        assert watch.relevant_text(changed, nb, []) is not None, (new, changed)   # each one reaches extraction


def test_cookie_banner_and_csrf_meta_do_not_change_the_hash():
    body = "<p>Taco Tuesday: $2 tacos all day</p><p>" + "Family recipes since 1987, house salsas. " * 6 + "</p>"
    a = f"<html><head><meta name=csrf-token content=abc123></head><body>{body}</body></html>"
    b = f"<html><head><meta name=csrf-token content=zz9988></head><body><div>We use cookies to improve your " \
        f"experience.</div><div>Accept all cookies</div>{body}</body></html>"
    assert watch.page_hash(watch.normalise(a)) == watch.page_hash(watch.normalise(b)), watch.normalise(b)


def test_lying_server_gets_an_unconditional_check_every_full_every():
    con = fresh_db()
    state = {"v": 1, "log": []}

    def handler(req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        state["log"].append(req.headers.get("if-none-match"))
        if req.headers.get("if-none-match") == '"same"':
            return lf.httpx.Response(304, headers={"etag": '"same"'})     # lies: the page changed, the ETag did not
        body = PAGE if state["v"] == 1 else PAGE.replace("$5 drafts", "$3 drafts")
        return lf.httpx.Response(200, html=body, headers={"etag": '"same"'})

    real, fake = _fake_client(handler, [])
    lf.client = fake
    try:
        t = [{"url": "https://liar.test/hh", "scope": "venue", "owner": "node/9"}]
        watch.run(t)
        state["v"] = 2
        outs = [watch.run(t)["outcomes"] for _ in range(watch.FULL_EVERY)]
        assert outs[0] == {"unchanged_304": 1}, outs
        assert {"changed": 1} in outs, (outs, state["log"])           # caught by the periodic unconditional GET
        assert None in state["log"][1:], state["log"]
    finally:
        lf.client = real


def test_refusal_rests_the_host_across_passes_and_records_brand_rests():
    con = fresh_db()
    hits = []

    def handler(req):
        hits.append(str(req.url))
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        return lf.httpx.Response(403)

    real, fake = _fake_client(handler, [])
    lf.client = fake
    try:
        t = [{"url": "https://www.refuser.test/deals", "scope": "brand", "owner": "refuser"},
             {"url": "https://www.refuser.test/menu", "scope": "brand", "owner": "refuser"}]
        r1 = watch.run(t)
        assert r1["outcomes"].get("refused") == 1 and r1["outcomes"].get("skipped") == 1, r1
        assert con.execute("SELECT 1 FROM meta WHERE k LIKE 'brandblock:https://www.refuser.test/%'").fetchone()
        lf._REST.clear()                       # a new process: only the stored rest remains
        n = len(hits)
        r2 = watch.run(t)
        assert len(hits) == n and r2["outcomes"] == {"skipped": 2}, (r2, hits[n:])
        assert max(watch._row(con, x["url"])["interval_h"] for x in t) >= watch.REFUSED_REST_H
    finally:
        lf.client = real
        lf._REST.clear()


def test_overlapping_pass_returns_at_once_and_budget_leaves_pages_due():
    con = fresh_db()
    con.execute("INSERT OR REPLACE INTO meta VALUES ('watch:lock', ?)", (json.dumps({"at": store.now_iso(), "pid": 1}),))
    con.commit()
    r = watch.run([{"url": "https://bar.test/hh", "scope": "venue", "owner": "node/1"}])
    assert r["pages"] == 0 and "running" in r["error"], r
    con.execute("DELETE FROM meta WHERE k='watch:lock'")
    con.commit()
    r = watch.run([{"url": "https://bar.test/hh", "scope": "venue", "owner": "node/1"}], max_run_s=-1)
    assert r["pages"] == 0 and r["left_due"] == 1, r
    assert not con.execute("SELECT 1 FROM meta WHERE k='watch:lock'").fetchone()


def test_normaliser_version_change_rebaselines_without_extraction():
    got = {"status": 200, "text": PAGE, "etag": None, "last_modified": None}
    o, st = watch.judge(None, got)
    old = {**st, "norm_v": 1, "page_hash": "different"}
    assert watch.judge(old, got)[0] == "rebaselined"


def test_upkeep_has_its_own_daily_guard():
    """(review of #42) Upkeep has its own runaway guard per UTC day: spend (its '@upkeep' ledger rows) and runs
    started. A cron firing in a loop stops; other spend in the ledger never stops upkeep."""
    from dealfinder.atlas import discover, jobs
    con = fresh_db()
    day = jobs._now().date().isoformat()
    usd, starts = jobs.UPKEEP_DAILY_USD, jobs.UPKEEP_DAILY_STARTS
    saved = discover.read_brand
    calls = []
    discover.read_brand = lambda *a, **k: calls.append(a) or {
        "n_found": 0, "n_stored": 0, "deal_ids": [], "dropped": {}, "cost_usd": 0.01, "pages": [], "readable": True,
        "by_trust": {}, "skipped": None}
    try:
        jobs.UPKEEP_DAILY_USD, jobs.UPKEEP_DAILY_STARTS = 1.0, 3
        con.execute("INSERT INTO meta VALUES (?, '50')", (f"spend:{day}:r1:cell:x",))       # a live ask's spend
        con.commit()
        assert jobs.upkeep_room(con) is None
        r = [discover.run_brand(f"b{i}", agent=False, upkeep=True) for i in range(5)]
        assert [x["status"] for x in r].count("skipped") == 2 and len(calls) == 3, r
        assert "run limit" in r[-1]["error"]
        assert round(jobs.spend_by_day(con, upkeep=True)[day], 2) == 0.03          # recorded, as upkeep's
        assert round(jobs.spend_by_day(con, upkeep=False)[day], 2) == 50.0, "other spend is not upkeep's"
        jobs.UPKEEP_DAILY_STARTS = 1000
        jobs.record_upkeep_spend(con, "screen:x", 1.0)
        assert "ceiling" in jobs.upkeep_room(con)
        assert discover.run_brand("b9", agent=False, upkeep=True)["status"] == "skipped" and len(calls) == 3
        assert discover.brands_refresh(["b1", "b2"], usd=0.0)["results"]["b1"]["status"] == "skipped"
    finally:
        discover.read_brand = saved
        jobs.UPKEEP_DAILY_USD, jobs.UPKEEP_DAILY_STARTS = usd, starts


def test_a_damaged_rest_file_never_breaks_a_fetch_and_heals():
    """(review of #42) The shared rest file is replaced atomically, so only outside damage corrupts it. A file that
    is not JSON reads as no shared rests (each process keeps its own) and the next write moves it aside and starts a
    clean one; a malformed entry is dropped, never compared on the fetch path."""
    path = os.environ["ATLAS_REST_FILE"]
    try:
        Path(path).write_text('{"a.test": [1')
        assert lf.resting("https://a.test/") is None
        lf.share_rest("b.test", time.time() + 600, 429, "x")
        assert os.path.exists(path + ".corrupt") and set(json.loads(Path(path).read_text())) == {"b.test"}
        Path(path).write_text(json.dumps({"c.test": ["soon", 403, "x"], "d.test": [time.time() + 600, "403", "y"]}))
        assert lf.resting("https://c.test/") is None and lf.resting("https://d.test/")[0] == 403
    finally:
        Path(path).unlink(missing_ok=True)
        Path(path + ".corrupt").unlink(missing_ok=True)


def test_robots_spaced_like_pages_while_fetching():
    """(2026-12-11, docs/DECISIONS.md "robots.txt spaced like pages") watch.fetch runs with livefetch.NET_PACE_S at
    least NET_GAP_S, so every request start to a /24, robots.txt included, is spaced; a slower pace already set (the
    rescreen's 1 s) is kept; the old value comes back after; SPACE_ROBOTS = False leaves it alone."""
    seen = []
    real_run, real_pace = lf.run, lf.NET_PACE_S

    def fake_run(coro):
        seen.append(lf.NET_PACE_S)
        coro.close()
    lf.run = fake_run
    try:
        lf.NET_PACE_S = 0.0
        watch.fetch([{"url": "https://a.test/"}])
        lf.NET_PACE_S = 1.0
        watch.fetch([{"url": "https://a.test/"}])
        assert lf.NET_PACE_S == 1.0
        watch.SPACE_ROBOTS = False
        lf.NET_PACE_S = 0.0
        watch.fetch([{"url": "https://a.test/"}])
    finally:
        watch.SPACE_ROBOTS = True
        lf.run, lf.NET_PACE_S = real_run, real_pace
    assert seen == [watch.NET_GAP_S, 1.0, 0.0], seen
    assert watch.SPACE_ROBOTS is True and watch.NET_GAP_S == 0.5


def test_run_threads_reread_into_the_pass():
    """(2026-12-11) jobs watch --chains passes reread=True; watch.run must hand it to _run (the 12-11 morning run
    crashed with NameError: name 'reread' is not defined in the chains step)."""
    import inspect
    assert "reread" in inspect.signature(watch._run).parameters
    src = inspect.getsource(watch.run)
    assert "max_run_s, reread)" in src, src


def test_fold_ascii_path_equals_the_full_one():
    """(2026-12-21) verify._fold takes ASCII text the short way: the same answer as the full folding, for every ASCII
    character (the separators \\x1c-\\x1f count as spaces in both) and beside a character that is not ASCII."""
    import re
    import unicodedata
    from dealfinder.atlas import verify
    every = "".join(map(chr, range(128)))
    for s in ("", "  Happy\tHour \n $5 ", every, every + " a" + every, "Caf\u00e9 \u00bd OFF\u00a0 now", "\x1c a\x1fb\x85"):
        want = unicodedata.normalize("NFKC", s).lower().translate({0xe9: "\u00e9", 0x2044: "/"})
        assert verify._fold(s) == re.sub(r"\s+", " ", want).strip(), repr(s)


if __name__ == "__main__":
    tests =[(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
