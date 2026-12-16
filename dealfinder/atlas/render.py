"""Headless render of script-built deal pages (switch ATLAS_RENDER; docs/DECISIONS.md 2026-12-10 "Render thin pages").

Some venue pages build their text in the browser (Wix / Squarespace app shells, Toast or BentoBox widgets, a React
menu): the plain HTML `watch.fetch` gets is under watch.MIN_CHARS, the refresh calls that read "thin", never a miss,
and the deals on it are never confirmed again (12-10: 391 thin pages carried 620 active deals, 476 unconfirmed 7+
days). Here such a page is rendered once in headless Chromium (Playwright) and the rendered HTML stands in for the
plain body, so the refresh's own matcher and change checker read what a visitor sees.

Only ever:
- after the plain polite GET answered 200 with a thin body (so robots.txt allowed the page, the host is not resting,
  no refusal), for a page that carries a stored deal (the caller decides which);
- with our honest User-Agent (livefetch.UA, the same as every fetch), no cookies kept, a fresh context per page;
  with ATLAS_WEB_BOT_AUTH=1 every request the browser sends is signed like the plain fetch (webbotauth.signer: the
  same key, Signature-Agent and User-Agent with the bot page; off by default, docs/VERIFIED-BOT.md);
- on the host's pace (livefetch.turn, GAP_S or its Crawl-delay) for the page itself, one page at a time;
- every sub-request checked: livefetch.blocked (private hosts, delivery platforms, login paths), a host resting
  from a refusal, and robots.txt for its host (the same robots cache and rules as verify._get); images, media and
  fonts are never requested;
- a bot challenge or a refusal on the render is reported and the plain body kept: no evasion, no retry.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor

from ..switches import switch as _switch

ON = _switch("ATLAS_RENDER")      # default on; without Playwright installed it does nothing (render.error counted)
BUDGET_S = float(os.environ.get("ATLAS_RENDER_BUDGET_S") or 25.0)   # per page: navigation plus settle
SETTLE_S = 2.5               # after load, for late XHR (menus fetched after the first paint)
MAX_PAGES = int(os.environ.get("ATLAS_RENDER_MAX") or 600)          # renders a run at most
SKIP_TYPES = frozenset({"image", "media", "font"})


class Renderer:
    """One headless browser for a batch of renders. Use as a context manager; render(url) -> dict."""

    def __init__(self):
        self._pw = self._browser = None
        self._robots: dict[str, bool] = {}
        self._ex = ThreadPoolExecutor(1)          # async livefetch calls run off Playwright's own loop
        self.stats = {"rendered": 0, "requests": 0, "blocked_robots": 0, "blocked_other": 0, "skipped_type": 0,
                      "refused": 0, "challenge": 0, "errors": 0}

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        return self

    def __exit__(self, *exc):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._ex.shutdown(wait=False)

    def _async(self, coro_fn):
        from .. import livefetch as lf
        return self._ex.submit(lf.run, coro_fn()).result()

    def robots_ok(self, url: str) -> bool:
        """robots.txt for our agent allows this URL (livefetch's checker and cache; a robots.txt we cannot read
        counts as it does for verify._get)."""
        from urllib.parse import urlparse
        from .. import livefetch as lf
        p = urlparse(url)
        key = f"{p.netloc}{p.path}"
        if key in self._robots:
            return self._robots[key]

        async def go():
            async with lf.client() as c:
                return await lf._robots_ok(c, url, time.monotonic() + 15.0, 12.0)
        try:
            ok, _why = self._async(go)
        except Exception:  # noqa: BLE001 - unknown: not allowed
            ok = False
        self._robots[key] = bool(ok)
        return bool(ok)

    def render(self, url: str, budget_s: float = BUDGET_S) -> dict:
        """{html, status, final_url, requests, error, challenge}: html None when nothing usable was rendered."""
        from .. import livefetch as lf
        out = {"html": None, "status": 0, "final_url": url, "requests": 0, "error": None, "challenge": None}
        if lf.blocked(url) or lf.resting(url):
            out["error"] = f"not asked: {lf.blocked(url) or 'host resting'}"
            return out
        if not self.robots_ok(url):
            self.stats["blocked_robots"] += 1
            out["error"] = "robots.txt disallows"
            return out
        deadline = time.monotonic() + budget_s
        if not self._async(lambda: lf.turn(url, deadline)):
            out["error"] = "no pace slot within the budget"
            return out
        from .. import webbotauth
        sign = webbotauth.signer()        # None when off; raises when on but not configured (like livefetch.client)
        ctx = self._browser.new_context(user_agent=webbotauth.user_agent(lf.UA) if sign else lf.UA,
                                        java_script_enabled=True, accept_downloads=False,
                                        service_workers="block", locale="en-US",
                                        extra_http_headers={"Accept-Language": "en-US,en;q=0.8"})
        n = {"req": 0}

        def route(r):
            req = r.request
            if req.resource_type in SKIP_TYPES:
                self.stats["skipped_type"] += 1
                return r.abort()
            u = req.url
            if u.startswith("data:") or u.startswith("blob:"):
                return r.continue_()
            if lf.blocked(u) or lf.resting(u):
                self.stats["blocked_other"] += 1
                return r.abort()
            if not self.robots_ok(u):
                self.stats["blocked_robots"] += 1
                return r.abort()
            n["req"] += 1
            if sign is not None:          # each request signed for its own host (@authority), sub-requests too
                hdrs = {k: v for k, v in req.headers.items()
                        if k.lower() not in ("signature", "signature-input", "signature-agent")}
                return r.continue_(headers={**hdrs, **sign(u, req.method)})
            return r.continue_()

        try:
            ctx.route("**/*", route)
            page = ctx.new_page()
            page.set_default_timeout(max(1000, (deadline - time.monotonic()) * 1000))
            resp = page.goto(url, wait_until="load", timeout=max(1000, (deadline - time.monotonic()) * 1000))
            st = resp.status if resp else 0
            out["status"], out["final_url"] = st, page.url
            try:
                page.wait_for_load_state("networkidle", timeout=max(500, min(SETTLE_S * 1000 * 2,
                                                                               (deadline - time.monotonic()) * 1000)))
            except Exception:  # noqa: BLE001 - a page that keeps polling: read what is there
                pass
            page.wait_for_timeout(min(SETTLE_S * 1000, max(0, (deadline - time.monotonic()) * 1000)))
            html = page.content()
            # a widget in an iframe (SpotHopper specials, a Toast or BentoBox menu): its rendered text joins the page
            # as a plain section (watch.normalise drops <iframe> elements); its host's robots.txt was checked above
            extra = []
            for fr in page.frames[1:]:
                try:
                    fu = fr.url or ""
                    if fu.startswith("http") and not lf.blocked(fu):
                        body = fr.content()
                        if body and len(body) < 3_000_000:
                            extra.append(f'<section data-frame="{fu[:200]}">{body}</section>')
                except Exception:  # noqa: BLE001 - a detached or cross-process frame: skipped
                    continue
            if extra:
                html = html.replace("</body>", "".join(extra) + "</body>") if "</body>" in html else html + "".join(extra)
            ch = lf.challenge_of(st, resp.headers if resp else {}, html)
            if ch or st in (401, 403, 451, 429):
                self.stats["challenge" if ch else "refused"] += 1
                out["challenge"], out["error"] = ch, f"render refused: HTTP {st}{' ' + ch if ch else ''}"
            elif st == 200:
                out["html"] = html
                self.stats["rendered"] += 1
            else:
                out["error"] = f"HTTP {st}"
        except Exception as ex:  # noqa: BLE001 - a render failure keeps the plain body
            self.stats["errors"] += 1
            out["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        finally:
            out["requests"] = n["req"]
            self.stats["requests"] += n["req"]
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        return out


def thin(raw: str | None) -> bool:
    """The plain body is a script shell to the change checker (watch.judge's 'thin')."""
    from . import watch
    return bool(raw) and sum(len(b) for b in watch.normalise(raw)) < watch.MIN_CHARS


def needs(raw: str | None, quotes: list[str]) -> bool:
    """A thin body on which some stored quote of the page is not found as words (the refresh's THIN_MATCH confirms the
    rest from the plain body, so only these pages are worth a render). Pure."""
    from . import verify
    if not thin(raw):
        return False
    tight = verify._tight(verify.page_text(raw))
    return any(q and verify._tight(verify._fold(q))[:80] not in tight for q in quotes) or not quotes


def upgrade(got: dict[str, dict], want: set[str], res: dict | None = None, renderer: Renderer | None = None,
            quotes: dict[str, list[str]] | None = None) -> int:
    """For each url in want whose fetch answered 200 with a thin body: render it and, when the render has more text,
    put the rendered HTML in its place (g['text'], g['rendered'] = True). Returns the number upgraded. res['render']
    counts what happened. Never raises: no browser -> nothing changes."""
    from . import watch
    todo = [u for u in want if (got.get(u) or {}).get("status") == 200 and
            (needs(got[u].get("text"), quotes[u]) if quotes is not None and u in quotes else thin(got[u].get("text")))]
    st = (res if res is not None else {}).setdefault("render", {"tried": 0, "upgraded": 0, "failed": 0, "still_thin": 0, "capped": 0})
    if not todo:
        return 0
    left = MAX_PAGES - st["tried"]
    if left <= 0:
        st["capped"] += len(todo)
        return 0
    st["capped"] += max(0, len(todo) - left)
    todo = todo[:left]
    done = 0
    try:
        own = renderer is None
        r = renderer or Renderer().__enter__()
    except Exception as ex:  # noqa: BLE001 - playwright missing or the browser will not start
        st["error"] = f"{type(ex).__name__}: {str(ex)[:120]}"
        return 0
    try:
        for u in todo:
            st["tried"] += 1
            g = got[u]
            o = r.render(g.get("final_url") or u)
            if not o["html"]:
                st["failed"] += 1
                continue
            if sum(len(b) for b in watch.normalise(o["html"])) < watch.MIN_CHARS:
                st["still_thin"] += 1
                continue
            g["text"], g["rendered"] = o["html"], True
            g["bytes"] = len(o["html"].encode("utf-8", "ignore"))
            g["etag"] = g["last_modified"] = None      # the validators describe the shell, not the rendered page
            done += 1
            st["upgraded"] += 1
    finally:
        if own:
            r.__exit__(None, None, None)
    return done
