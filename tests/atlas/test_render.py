"""Offline tests for the headless render of thin pages (dealfinder/atlas/render.py). No browser: a fake Renderer.

    .venv/bin/python tests/atlas/test_render.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import json
import os
import sys
import time
import types

import test_refresh as T          # throwaway store, fake site, helpers
from dealfinder import livefetch
from dealfinder.atlas import refresh, render

SHELL = "<html><body><div id='root'></div><script>app()</script></body></html>"


class FakeRenderer:
    def __init__(self, html):
        self.html, self.asked = html, []

    def render(self, url, budget_s=0):
        self.asked.append(url)
        return {"html": self.html, "status": 200 if self.html else 0, "error": None if self.html else "x"}


def test_render_is_off_in_tests_and_renders_only_where_a_quote_is_missing():
    assert render.ON is False                                 # tests/_nomodel: no browser in tests
    assert render.needs(SHELL, ["happy hour 4-7pm"]) and render.needs(SHELL, [])
    foot = SHELL.replace("</body>", "<footer>happy hour 4-7pm</footer></body>")
    assert not render.needs(foot, ["Happy Hour 4-7pm"]) and not render.needs(T.page(), ["x"])


def test_thin_is_the_change_checkers_thin():
    assert render.thin(SHELL) and not render.thin(T.page()) and not render.thin(None)


def test_upgrade_replaces_only_thin_200_pages_it_was_asked_for():
    got = {"a": {"status": 200, "text": SHELL, "etag": "e"}, "b": {"status": 200, "text": T.page()},
           "c": {"status": 404, "text": ""}, "d": {"status": 200, "text": SHELL}}
    res = {}
    r = FakeRenderer(T.page())
    n = render.upgrade(got, {"a", "b", "c"}, res, renderer=r)
    assert n == 1 and r.asked == ["a"] and got["a"]["rendered"] and got["a"]["etag"] is None, (got, r.asked)
    assert got["d"]["text"] == SHELL and res["render"]["upgraded"] == 1, res
    # a render that is still a shell, or failed, keeps the plain body
    got = {"a": {"status": 200, "text": SHELL}}
    assert render.upgrade(got, {"a"}, res, renderer=FakeRenderer(SHELL)) == 0 and got["a"]["text"] == SHELL
    assert render.upgrade(got, {"a"}, res, renderer=FakeRenderer(None)) == 0
    assert res["render"]["still_thin"] == 1 and res["render"]["failed"] == 1, res


def test_refresh_confirms_a_deal_on_a_rendered_shell_when_on():
    con = T.fresh_db()
    T.add_deal(con)
    site = T.Site({"/hh": SHELL})
    out = T.run(site, extract=False)
    assert out["deals"]["unread"] == 1, out["deals"]          # off: a shell is never read
    real_on, real_up = render.ON, render.upgrade
    render.ON = True
    render.upgrade = lambda got, want, res=None, renderer=None, quotes=None: real_up(
        got, want, res, renderer=FakeRenderer(T.page()), quotes=quotes)
    try:
        out = T.run(site, extract=False)
    finally:
        render.ON, render.upgrade = real_on, real_up
    assert out["deals"]["confirmed"] == {"quote": 1} and out["render"]["upgraded"] == 1, (out["deals"], out.get("render"))


def test_a_thin_page_confirms_the_deals_its_text_still_carries_and_never_misses_the_rest():
    con = T.fresh_db()
    T.add_deal(con, "d1")
    T.add_deal(con, "d2", quote="taco tuesday $2 tacos all day", title="Taco Tuesday $2 tacos")
    shell = ("<html><body><div id='root'></div><footer><p>Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas</p>"
             "</footer></body></html>")
    out = T.run(T.Site({"/hh": shell}), extract=False)
    assert out["deals"]["confirmed"] == {"thin": 1} and out["deals"]["unread"] == 1, out["deals"]
    assert out["deals"]["absent_first"] == 0
    real = refresh.THIN_MATCH
    refresh.THIN_MATCH = False
    try:
        out = T.run(T.Site({"/hh": shell}), extract=False)
    finally:
        refresh.THIN_MATCH = real
    assert out["deals"]["unread"] == 2 and not out["deals"]["confirmed"], out["deals"]


def test_a_thin_or_rendered_confirmation_is_carried_only_on_a_full_match():
    # (#237 CARRY_MATCH) 'thin' is the matcher's own confirmation: on an unchanged page it needs the full match again,
    # never the hash-only carried:verdict
    assert refresh.matcher_how("thin") and refresh.matcher_how("quote") and not refresh.matcher_how("llm_verdict")


class Net:
    """A fake Chromium: like the real one, it follows a server's redirect by itself after continue_(), without asking
    the route again. `sent` is what went out; answers maps a URL to the address it redirects to."""

    def __init__(self, answers, sub, rtype, times):
        self.answers, self.sub, self.rtype, self.times, self.sent, self.seen = answers, sub, rtype, times, [], {}

    def new_context(self, **kw):
        return self

    new_page = new_context

    def route(self, _pat, fn):
        self.fn = fn

    def route_web_socket(self, _pat, fn):
        self.ws = fn

    def goto(self, url, **kw):
        self.url = url
        for u, rtype in ((url, "document"), *[(self.sub, self.rtype)] * self.times):
            self.ask(u, rtype)
        return Answer(200, {})

    def ask(self, u, rtype):
        r = Route(self, u, rtype)
        self.fn(r)
        self.seen[u] = r
        if rtype == "document" and isinstance(r.did, dict) and self.times == 1:     # the frame goes to its new address
            self.ask(json.loads(r.did["body"].split("replace(")[1].split(")</script>")[0]), rtype)

    def send(self, u, headers):
        self.sent.append((u, headers))
        return Answer(302, {"location": self.answers[u]}) if u in self.answers else Answer(200, {})

    def content(self):
        return T.page()

    frames = ()
    set_default_timeout = wait_for_load_state = wait_for_timeout = close = lambda self, *a, **kw: None


class Answer:
    def __init__(self, status, headers):
        self.status, self.headers = status, headers


class Route:
    def __init__(self, net, url, rtype):
        self.net, self.request, self.did = net, self, None
        self.url, self.resource_type, self.method = url, rtype, "GET"
        self.headers = {"accept": "*/*", "authorization": "secret"}
        self.frame = types.SimpleNamespace(parent_frame=None if url == net.url else net)

    def is_navigation_request(self):
        return self.resource_type == "document"

    def continue_(self, headers=None):
        a, u = self.net.send(self.url, headers or self.headers), self.url
        while a.status == 302 and len(self.net.sent) < 20:      # (Chromium stops at 20)
            u = a.headers["location"]
            a = self.net.send(u, headers or self.headers)
        self.did = "continue"

    def fetch(self, url=None, headers=None, max_redirects=None, timeout=None, max_retries=None):
        assert max_redirects == 0
        return self.net.send(url or self.url, headers or self.headers)

    def fulfill(self, response=None, **kw):
        self.did = response or kw

    def abort(self):
        self.did = "abort"


PAGE, SUB = "https://venue.example/hh", "https://venue.example/w"


def _render(answers, rtype="script", times=1, budget_s=25.0):
    from dealfinder import crawl_rules, livefetch as lf
    crawl_rules.record_opt_out("optedout.example", "email")
    robots = lf.Robots()
    robots.parse(["User-agent: *", "Disallow: /private"])
    for h in ("venue.example", "cdn.example"):
        lf.CACHE.robots[h] = (time.time(), robots)
    net, r = Net(answers, SUB, rtype, times), render.Renderer()
    r._browser = net
    out = r.render(PAGE, budget_s)
    r._ex.shutdown(wait=False)
    return net, out, r.stats


def test_a_redirected_sub_request_is_checked_on_every_hop():
    """(2026-12-22) Chromium follows a redirect without asking the route again: the next hop went out unchecked."""
    for bad in ("https://www.facebook.com/plugins/page.php", "https://www.doordash.com/store/x",   # never fetched
                "https://cdn.example/private/menu.js",                                             # robots.txt
                "https://optedout.example/menu.js", "http://127.0.0.1/x"):
        for answers in ({SUB: bad}, {SUB: "https://cdn.example/a", "https://cdn.example/a": bad}):
            for rtype in ("script", "document"):
                net, out, stats = _render(answers, rtype)
                assert bad not in [u for u, _ in net.sent], (bad, rtype, net.sent)
                assert out["html"] and stats["blocked_other"] + stats["blocked_robots"] >= 1, (bad, out, stats)


def test_an_allowed_redirect_is_followed_and_signed_for_its_own_host():
    from dealfinder import webbotauth
    real = webbotauth.signer
    os.environ["ATLAS_WEB_BOT_AUTH"] = "1"
    webbotauth.signer = lambda: lambda u, method="GET", host=None: {"Signature": u.split("/")[2]}
    try:
        net, out, _ = _render({SUB: "//cdn.example/a", "https://cdn.example/a": "/b"})
    finally:
        webbotauth.signer = real
        del os.environ["ATLAS_WEB_BOT_AUTH"]
    assert [u for u, _ in net.sent] == [PAGE, SUB, "https://cdn.example/a", "https://cdn.example/b"], net.sent
    assert all(h["Signature"] == u.split("/")[2] for u, h in net.sent), net.sent
    assert ["authorization" in h for _, h in net.sent] == [True, True, False, False]
    assert net.seen[SUB].did.status == 200 and out["html"] and out["requests"] == 4


def test_each_request_of_a_render_waits_its_turn_on_the_network():
    """(2026-12-22) A render's requests are crawling too: one start per NET_PACE_S on a /24."""
    at, send = [], Net.send
    Net.send = lambda self, u, h: (at.append(time.time()), send(self, u, h))[1]
    try:
        _render({})
    finally:
        Net.send = send
    assert len(at) == 2 and at[1] - at[0] >= livefetch.NET_PACE_S - 0.05 > 0, at


def test_a_render_the_pace_cut_short_is_no_page():
    """(review) A page read while its requests still waited their turn was taken as whole: a stored quote in the missing
    part would count as a miss."""
    real_wait, real_later = livefetch.wait_start, Net.wait_for_timeout

    def later(n):                                  # the page asks n more, one while the render waits each time
        left = [n]

        def wait(self, ms):
            time.sleep(0.01)
            if left[0]:
                left[0] -= 1
                self.ask(SUB, "script")
        return wait
    try:
        livefetch.wait_start = lambda u, d: None if u == SUB else 0.0            # turned away: not in time
        net, out, _ = _render({})
        assert out["html"] is None and "page not complete" in out["error"], out
        livefetch.wait_start = lambda u, d: 0.4                                  # sent, after waiting its turn
        Net.wait_for_timeout = later(5)
        net, out, _ = _render({})
        assert out["html"] and len(net.sent) == 7, (out, len(net.sent))          # read only once nothing more came
        Net.wait_for_timeout = later(10_000)                                     # never quiet before the deadline
        net, out, _ = _render({}, budget_s=1.5)
        assert out["html"] is None and "page not complete" in out["error"], out
        livefetch.wait_start = lambda u, d: 0.0                                  # never held back: as before
        Net.wait_for_timeout = later(10_000)
        assert _render({})[1]["html"]
    finally:
        livefetch.wait_start, Net.wait_for_timeout = real_wait, real_later


def test_a_render_has_time_for_its_own_pace():
    """(2026-12-22) Script shells ask one network for far more than 30 files; at one start per NET_PACE_S a render needs
    room for 150 of them, or our own pace drops pages that were read before."""
    assert render.BUDGET_S >= 150 * livefetch.NET_PACE_S, render.BUDGET_S


def test_the_refresh_report_counts_renders_the_pace_cut():
    class Cut(FakeRenderer):
        def render(self, url, budget_s=0):
            return {"html": None, "status": 200, "error": "our own pace: page not complete"}
    res = {}
    render.upgrade({"a": {"status": 200, "text": SHELL}}, {"a"}, res, renderer=Cut(None))
    assert res["render"]["failed"] == 1 and res["render"]["cut_by_pace"] == 1, res


def test_renders_wait_side_by_side_and_stop_at_the_runs_time_limit():
    """(2026-12-22) Most of a render is waiting on our own pace: several wait at once. Past the run's limit the pages
    left are counted and stay due, never judged on their shell."""
    import threading
    now, peak, lock, closed = [0], [0], threading.Lock(), []

    class Slow(FakeRenderer):
        def __init__(self):
            super().__init__(T.page())

        __enter__ = lambda self: self
        __exit__ = lambda self, *a: closed.append(1)

        def render(self, url, budget_s=0):
            with lock:
                now[0] += 1
                peak[0] = max(peak[0], now[0])
            time.sleep(0.1)
            with lock:
                now[0] -= 1
            return super().render(url)
    real = render.Renderer, render.TOTAL_S
    render.Renderer = Slow
    try:
        got, res = {u: {"status": 200, "text": SHELL} for u in "abcdefg"}, {}
        assert render.upgrade(got, set(got), res) == 7
        assert peak[0] == render.WORKERS > 1 and len(closed) == render.WORKERS, (peak, closed)
        render.TOTAL_S = 0.05                                   # this chunk's first pages use it up
        got = {u: {"status": 200, "text": SHELL} for u in "abcdefg"}
        n = render.upgrade(got, set(got), res := {})
        left = [u for u in got if got[u].get("capped")]
        assert n == render.WORKERS and len(left) == 7 - n == res["render"]["left_for_next"], (n, left, res)
        more = {"z": {"status": 200, "text": SHELL}}            # the same run's next chunk: no time left
        assert render.upgrade(more, {"z"}, res) == 0 and more["z"]["capped"], res
    finally:
        render.Renderer, render.TOTAL_S = real


def forget_hung():                  # an earlier test's hung pages rest a week in the throwaway rest file
    if os.path.exists(os.environ["ATLAS_REST_FILE"]):
        os.remove(os.environ["ATLAS_REST_FILE"])


def test_a_hung_or_dead_browser_leaves_its_pages_due_and_the_run_ends():
    """(review) A page whose script never returns held the run for ever; dead browsers left pages neither read nor
    counted."""
    import itertools
    import threading
    release, born = threading.Event(), itertools.count()

    class Browser(FakeRenderer):
        how = "hang"

        def __init__(self):
            super().__init__(T.page())
            self.n = next(born)

        def __enter__(self):
            if self.how == "one_fails" and self.n % render.WORKERS == 0:
                raise RuntimeError("no browser")
            return self

        __exit__ = lambda self, *a: None

        def render(self, url, budget_s=0):
            if self.how == "hang":
                release.wait(30)
            raise RuntimeError("browser is gone")
    real = render.Renderer, render.TOTAL_S, render.GRACE_S, threading.excepthook
    render.Renderer, threading.excepthook = Browser, lambda a: None
    try:
        for how, total, grace in (("hang", 0.2, 0.2), ("dead", 9, 9), ("one_fails", 9, 9)):
            Browser.how, render.TOTAL_S, render.GRACE_S = how, total, grace
            forget_hung()
            got, res, t0 = {u: {"status": 200, "text": SHELL} for u in "abcdefg"}, {}, time.time()
            assert render.upgrade(got, set(got), res) == 0 and time.time() - t0 < 5, (how, time.time() - t0)
            assert all(g.get("capped") for g in got.values()) and res["render"]["left_for_next"] == 7, (how, res)
    finally:
        release.set()
        render.Renderer, render.TOTAL_S, render.GRACE_S, threading.excepthook = real


def test_a_later_batch_of_a_run_whose_time_is_spent_leaves_its_pages_due():
    class Slow(FakeRenderer):
        def __init__(self):
            super().__init__(T.page())

        def __enter__(self):
            time.sleep(0.2)
            return self

        __exit__ = lambda self, *a: None
    real = render.Renderer
    render.Renderer = Slow
    forget_hung()
    try:
        got, res = {u: {"status": 200, "text": SHELL} for u in "ab"}, {"render": {"seconds": render.TOTAL_S + 999, "tried": 0, "upgraded": 0, "failed": 0, "still_thin": 0, "capped": 0}}
        render.upgrade(got, set(got), res)
    finally:
        render.Renderer = real
    assert all(g.get("capped") for g in got.values()), (got.keys(), res)


def test_a_page_that_hangs_rests_a_week_and_holds_up_no_run():
    """(review) Left due, it hung again each morning and the pages behind it were never rendered."""
    import threading
    release, asked = threading.Event(), []

    class Browser(FakeRenderer):
        def __init__(self):
            super().__init__(T.page())

        __enter__ = lambda self: self
        __exit__ = lambda self, *a: None

        def render(self, url, budget_s=0):
            asked.append(url)
            if url.endswith("hang"):
                release.wait(30)
            return FakeRenderer.render(self, url)
    real = render.Renderer, render.GRACE_S, os.environ["ATLAS_REST_FILE"]
    os.environ["ATLAS_REST_FILE"] = str(T.TMP / "hung-rests.json")
    render.Renderer, render.GRACE_S = Browser, 0.3
    try:
        got = {u: {"status": 200, "text": SHELL} for u in ("https://a.test/hang", "https://b.test/ok")}
        t0 = time.time()
        render.upgrade(got, set(got), {})
        assert time.time() - t0 < 5 and got["https://a.test/hang"].get("capped") and got["https://b.test/ok"].get("rendered")
        asked.clear()
        got = {u: {"status": 200, "text": SHELL} for u in ("https://a.test/hang", "https://b.test/ok")}
        res = {}
        render.upgrade(got, set(got), res)
        assert asked == ["https://b.test/ok"] and not got["https://a.test/hang"].get("capped"), (asked, got)   # read plain
        assert res["render"]["resting_hung"] == 1, res
        later = time.time() + render.HUNG_REST_S + 60
        clock, livefetch.time.time = livefetch.time.time, lambda: later
        try:
            livefetch.share_rest("other.test", later + 60, 429, "x")      # a write drops the entries that are over
            asked.clear()
            render.WORKERS, workers = 1, render.WORKERS
            render.upgrade({u: {"status": 200, "text": SHELL} for u in got}, set(got), {})
        finally:
            livefetch.time.time, render.WORKERS = clock, workers
        assert asked == ["https://b.test/ok", "https://a.test/hang"], asked          # back, at the end of the queue
    finally:
        release.set()
        render.Renderer, render.GRACE_S, os.environ["ATLAS_REST_FILE"] = real


def test_a_page_left_for_the_next_run_keeps_no_shell_text():
    from dealfinder.atlas import page_store
    con, seen = T.fresh_db(), []
    real = page_store.keep, page_store.on, page_store._has_table
    page_store.keep = lambda c, u, *a, **kw: (seen.append(u), 1)[1]
    page_store.on = page_store._has_table = lambda *a: True
    try:
        page_store.keep_fetched(con, {"a": {"status": 200, "text": SHELL, "capped": True},
                                      "b": {"status": 200, "text": T.page()}}, "refresh")
    finally:
        page_store.keep, page_store.on, page_store._has_table = real
    assert seen == ["b"], seen


def test_a_redirected_frame_goes_to_its_address_a_redirected_page_stops_and_a_loop_ends():
    net, out, _ = _render({SUB: "https://cdn.example/a?x=1&y=</script>"}, "document")
    assert "https://cdn.example/a" in net.seen[SUB].did["body"] and "y=</script>" not in net.seen[SUB].did["body"]
    assert len(net.sent) == 3 and out["html"]
    net, out, _ = _render({PAGE: "https://cdn.example/a"})
    assert net.seen[PAGE].did == "abort" and "https://cdn.example/a" not in [u for u, _ in net.sent]
    net, out, _ = _render({SUB: SUB})
    assert net.seen[SUB].did == "abort" and len(net.sent) <= livefetch.MAX_REDIRECTS + 4
    net, out, _ = _render({SUB: SUB}, "document", times=30)   # a frame that redirects to itself
    assert net.seen[SUB].did == "abort" and out["html"]


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f) and f.__module__ == __name__]
    failed = 0
    for name, fn in tests:
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
