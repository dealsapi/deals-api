"""Offline tests for the headless render of thin pages (dealfinder/atlas/render.py). No browser: a fake Renderer.

    .venv/bin/python tests/atlas/test_render.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import sys
import time

import test_refresh as T          # throwaway store, fake site, helpers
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
