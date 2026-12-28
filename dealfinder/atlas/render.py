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
  same key and Signature-Agent; off by default, docs/VERIFIED-BOT.md);
- on the host's pace (livefetch.turn, GAP_S or its Crawl-delay) for the page itself, one page at a time;
- every sub-request checked, and every redirect hop of it: livefetch.blocked (private hosts, delivery platforms,
  login paths), a host resting from a refusal, and robots.txt for its host (the same robots cache and rules as verify._get); images, media and
  fonts are never requested;
- every connection goes through PublicProxy, which connects to the very address it checked (public only, as every plain
  fetch), and the browser runs in its own sandbox: when that cannot start there is no render, never one without it;
- a bot challenge or a refusal on the render is reported and the plain body kept: no evasion, no retry.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from ..switches import switch as _switch

ON = _switch("ATLAS_RENDER")      # default on; without Playwright installed it does nothing (render.error counted)
BUDGET_S = float(os.environ.get("ATLAS_RENDER_BUDGET_S") or 90.0)   # per page; most of it is our own pace (NET_PACE_S a request)
QUIET_S = 1.5                # longer than one paced start (livefetch.NET_PACE_S) and a handler's answer
SETTLE_S = 2.5               # after load, for late XHR (menus fetched after the first paint)
MAX_PAGES = int(os.environ.get("ATLAS_RENDER_MAX") or 600)          # renders a run at most
MAX_FRAME_HOPS = 20          # redirected frames a page
WORKERS = 3                  # browsers side by side: a render mostly waits on our own pace, other /24s need not
TOTAL_S = 2100.0             # rendering time a run at most; the pages left stay due for the next one
GRACE_S = 2 * BUDGET_S       # past the limit, a browser still busy is hung (page.content() can wait for ever): left
HUNG_REST_S = 7 * 86400      # a page that hung is read as plain text this long, then rendered last
SKIP_TYPES = frozenset({"image", "media", "font"})


class PublicProxy:
    """The browser's only way out: a CONNECT proxy on loopback that opens each connection with livefetch.PublicOnlyBackend
    (resolve, refuse any answer not public or on our own network, connect to the checked address, ports 80 and 443 only). Playwright sends route.fetch and
    Chromium's own connections through it, plain http too. TLS stays between the browser and the site."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.server = asyncio.run_coroutine_threadsafe(asyncio.start_server(self._serve, "127.0.0.1", 0), self.loop).result()
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def _serve(self, reader, writer):
        from .. import livefetch as lf
        up = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            host, _, port = target.rpartition(":")
            if method != "CONNECT" or lf.blocked(f"https://{target}/"):
                return
            up = await lf.PublicOnlyBackend().connect_tcp(host, int(port), timeout=15)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")

            async def out():
                while data := await reader.read(65536):
                    await up.write(data)

            async def back():
                while data := await up.read(65536):
                    writer.write(data)
                    await writer.drain()
            both = [asyncio.ensure_future(out()), asyncio.ensure_future(back())]
            try:
                await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in both:
                    t.cancel()
                await asyncio.gather(*both, return_exceptions=True)
        except Exception:  # noqa: BLE001 - refused or broken: the connection just closes and the request fails
            pass
        finally:
            writer.close()
            if up:
                with contextlib.suppress(Exception):
                    await up.aclose()

    def close(self):
        async def end():
            self.server.close()
            rest = asyncio.all_tasks() - {asyncio.current_task()}
            for t in rest:
                t.cancel()
            await asyncio.gather(*rest, return_exceptions=True)
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(end(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        if not self.thread.is_alive():
            self.loop.close()


class Renderer:
    """One headless browser for a batch of renders. Use as a context manager; render(url) -> dict."""

    def __init__(self):
        self._pw = self._browser = self._proxy = None
        self._robots: dict[str, bool] = {}
        self._ex = ThreadPoolExecutor(1)          # async livefetch calls run off Playwright's own loop
        self.stats = {"rendered": 0, "requests": 0, "blocked_robots": 0, "blocked_other": 0, "skipped_type": 0,
                      "refused": 0, "challenge": 0, "errors": 0, "cut_by_pace": 0}

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        try:
            self._proxy = PublicProxy()
            self._pw = sync_playwright().start()
            # WebRTC is the one thing that would go round a proxy (UDP): only through it, so not at all
            self._browser = self._pw.chromium.launch(headless=True, chromium_sandbox=True, proxy={"server": self._proxy.url},
                                                     args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
            self._browser.new_page().close()         # a sandbox that cannot start shows only here
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            if self._proxy:
                self._proxy.close()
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
        # None when off (or stopped for this run); raises when on but not configured (like livefetch.client)
        sign = webbotauth.signer() if webbotauth.signing() else None
        ctx = self._browser.new_context(user_agent=lf.UA,
                                        java_script_enabled=True, accept_downloads=False,
                                        service_workers="block", locale="en-US",
                                        extra_http_headers={"Accept-Language": "en-US,en;q=0.8"})
        n = {"req": 0, "frames": 0, "waited": 0.0, "cut": 0}

        def route(r):
            req = r.request
            if req.resource_type in SKIP_TYPES:
                self.stats["skipped_type"] += 1
                return r.abort()
            u = req.url
            if u.startswith("data:") or u.startswith("blob:"):
                return r.continue_()
            hdrs = {k: v for k, v in req.headers.items()
                    if k.lower() not in ("signature", "signature-input", "signature-agent")}
            hopped: set = set()
            while len(hopped) <= lf.MAX_REDIRECTS and u not in hopped:
                hopped.add(u)
                if lf.blocked(u) or lf.resting(u):
                    self.stats["blocked_other"] += 1
                    return r.abort()
                if not self.robots_ok(u):
                    self.stats["blocked_robots"] += 1
                    return r.abort()
                waited = lf.wait_start(u, deadline)
                if waited is None:
                    n["cut"] += 1
                    return r.abort()
                n["waited"] += waited
                n["req"] += 1
                # signed for its own host (@authority). Not continue_(): Chromium follows a redirect without asking us
                a = r.fetch(url=u, headers={**hdrs, **(sign(u, req.method) if sign else {})}, max_redirects=0,
                            timeout=max(1000, (deadline - time.monotonic()) * 1000))
                to = a.headers.get("location")
                if a.status not in (301, 302, 303, 307, 308) or not to:
                    return r.fulfill(response=a)
                nav = req.is_navigation_request()
                if req.method != "GET" or (nav and req.frame.parent_frame is None):
                    break                                 # the page itself: the plain fetch has followed its redirects
                if nav:                                   # a frame: go there as a first request, so its address is right
                    n["frames"] += 1
                    if n["frames"] > MAX_FRAME_HOPS:      # frames that redirect in a circle
                        break
                    js = json.dumps(urljoin(u, to)).replace("<", "\\u003c")
                    return r.fulfill(content_type="text/html", body=f"<script>location.replace({js})</script>")
                u = urljoin(u, to)
                hdrs = {k: v for k, v in hdrs.items() if k.lower() not in ("authorization", "cookie")}
            return r.abort()

        def checked(r):
            try:
                route(r)
            except Exception:  # noqa: BLE001 - a request that failed, or outlived its page: nothing more is sent
                with contextlib.suppress(Exception):
                    r.abort()

        try:
            ctx.route("**/*", checked)
            ctx.route_web_socket("**/*", lambda ws: None)     # route() never sees one: left unconnected, nothing is sent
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
            # (2026-12-22) requests our own pace held back may still be waiting their turn: read only after QUIET_S in
            # which none was asked, else it is not the page (a quote in the missing part would count as gone)
            whole = not n["cut"]
            while whole and n["waited"]:
                asked = n["req"]
                whole = time.monotonic() + QUIET_S < deadline
                if whole:
                    page.wait_for_timeout(QUIET_S * 1000)
                    whole = not n["cut"]
                    if asked == n["req"]:
                        break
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
            st = lf.answered(st, resp.headers if resp else {})
            if ch or st in (401, 403, 451, 429):
                self.stats["challenge" if ch else "refused"] += 1
                out["challenge"], out["error"] = ch, f"render refused: HTTP {st}{' ' + ch if ch else ''}"
            elif st == 200 and not whole:
                self.stats["cut_by_pace"] += 1
                out["error"] = "our own pace: page not complete"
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
    from .. import livefetch as lf
    notes = lf.shared_rests()                    # a hung page's note lives two rests: in the first no browser, then last
    hung = {u for u in todo if "render:" + u in notes}
    resting = {u for u in hung if notes["render:" + u][0] - time.time() > HUNG_REST_S}
    if resting:
        st["resting_hung"] = st.get("resting_hung", 0) + len(resting)
    todo = sorted((u for u in todo if u not in resting), key=lambda u: u in hung)
    queue, out, started, busy = list(todo), [], [], {}
    t0 = time.monotonic()
    end = t0 + TOTAL_S - st.get("seconds", 0.0)

    def work():                                  # one browser to a thread: Playwright's objects stay on theirs
        try:
            r = renderer or Renderer().__enter__()
        except Exception as ex:  # noqa: BLE001 - playwright missing or the browser will not start
            st["error"] = f"{type(ex).__name__}: {str(ex)[:120]}"
            print(f"  !! RENDER: no browser, thin pages are read as they are: {st['error']}", file=sys.stderr, flush=True)
            return
        started.append(1)
        try:
            while queue:
                try:
                    u = queue.pop(0)
                except IndexError:
                    break
                if time.monotonic() < end:
                    busy[threading.current_thread()] = (u, time.monotonic())
                    out.append((u, r.render(got[u].get("final_url") or u)))
        finally:
            if renderer is None:
                r.__exit__(None, None, None)
    threads = [threading.Thread(target=work, daemon=True) for _ in range(1 if renderer else min(WORKERS, len(todo)))]
    for t in threads:
        t.start()
    last = max(end, time.monotonic()) + GRACE_S           # (a spent run's browsers still get to start and close)
    def waiting(t):                              # not one that has been on a page GRACE_S: it is hung
        return t.is_alive() and time.monotonic() - busy.get(t, ("", time.monotonic()))[1] < GRACE_S
    while time.monotonic() < last and any(waiting(t) for t in threads):
        time.sleep(0.05)
    answered = {u for u, _ in list(out)}
    for t, (u, since) in list(busy.items()):
        if u not in answered and t.is_alive() and time.monotonic() - since >= GRACE_S:
            lf.share_rest("render:" + u, time.time() + 2 * HUNG_REST_S, 0, "render hung")
    st["seconds"] = round(st.get("seconds", 0.0) + time.monotonic() - t0, 1)
    out = list(out)                              # (a hung browser may still answer later: not this run's)
    # every page with no render answer is as one the request cap never sent: not judged, due next run. Not when no
    # browser started at all (st["error"]): then the plain bodies are read as they are
    for u in [u for u in todo if started and u not in {u for u, _ in out}]:
        got[u]["capped"] = True
        st["left_for_next"] = st.get("left_for_next", 0) + 1
    done = 0
    for u, o in out:
        st["tried"] += 1
        g = got[u]
        if not o["html"]:
            st["failed"] += 1
            if str(o.get("error") or "").startswith("our own pace"):     # unread, not wrong: seen in the report
                st["cut_by_pace"] = st.get("cut_by_pace", 0) + 1
            continue
        if sum(len(b) for b in watch.normalise(o["html"])) < watch.MIN_CHARS:
            st["still_thin"] += 1
            continue
        g["text"], g["rendered"] = o["html"], True
        g["bytes"] = len(o["html"].encode("utf-8", "ignore"))
        g["etag"] = g["last_modified"] = None    # the validators describe the shell, not the rendered page
        done += 1
        st["upgraded"] += 1
    return done
