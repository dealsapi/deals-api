"""HTTP entry point: MCP streamable HTTP at /mcp plus the web routes (web.py) and /app (atlas/webapp.py), wrapped in
a small hardening layer.

  DEALFINDER_PUBLIC=1 PORT=7860 python -m dealfinder.mcp_server --http

Access (private mode, i.e. without DEALFINDER_PUBLIC=1):
- binds 127.0.0.1 by default; main() refuses any other HOST unless ATLAS_TOKEN or DEALFINDER_PUBLIC=1 is set.
- every route answers only to a Host in allowed_hosts() (loopback, PUBLIC_HOSTS, the bound HOST): a DNS-rebinding page
  can't reach it through the owner's browser. No CORS header, so other sites' scripts can't read it either, and a
  browser request another site starts (Sec-Fetch-Site cross-site or same-site) gets a 403, so it cannot make it work.
- ATLAS_TOKEN (any mode), when set, is required on every route: `Authorization: Bearer <token>`, or the HttpOnly,
  SameSite=Strict cookie that a one-time `?token=<token>` link sets (then redirects to the same URL without it), so
  /app works in a browser. Compared in constant time. Authorised requests share one rate-limit bucket, keyed on the
  token, not the IP.

Layer, outermost first:
- client IP: the TCP peer by default (TRUST_PROXY_HOPS=0). With TRUST_PROXY_HOPS=N (set it only after checking what the
  front proxy sends, docs/ATLAS.md "Public mode") the N-th X-Forwarded-For entry from the right, i.e. the address the first proxy
  hop saw. Entries further left are written by the client and are ignored. The IP lives only in memory for rate
  limiting; it is never logged or stored.
- per-IP token bucket (RATE_PER_MIN, default 60 in public mode, none locally since 2026-11-27) across every route: a client starts with 60 requests and gets one
  back every second, so 60 at once pass and a steady one per second passes for ever; the 61st inside a burst is a
  429 JSON with Retry-After. Every response carries X-RateLimit-Limit and X-RateLimit-Remaining, so the limit can
  be seen working (the 429 says which limit was hit: the client's, or its network's, NET_SHARE; round 3: testers pacing at one request a second never met it and took it for missing). The
  key is the client IP, for IPv6 its /64: everything on one machine (127.0.0.1) shares one bucket. Plus a global bucket
  (GLOBAL_RATE_PER_MIN, default 600/min) so one shared key (e.g. TRUST_PROXY_HOPS=0 behind a proxy) or many
  rotating IPs can't take the whole process.
- request limits: body <= 64 KB (MCP_MAX_BODY) and read within BODY_TIMEOUT_S (default 10 s, else 408); URL query
  <= 8 KB; only GET/HEAD on web routes, POST/DELETE on /mcp (GET /mcp is 405: stateless JSON mode has no SSE stream
  to resume), POST on /v2/tools/{name} (one tool call, the same body limit; a GET is a 405 with a working link).
- slow headers: GuardedH11Protocol closes a connection whose request headers aren't complete HEADER_TIMEOUT_S
  (default 10 s) after it opened or after the previous response; uvicorn has no header-read timeout of its own.
- security headers on every response (CSP, no framing by other sites, nosniff, Referrer-Policy);
  script-src 'none' everywhere except /app, which may run same-origin script and ask for the browser's position;
  CORS * only on the read-only GET API (/v2/*, /openapi.json), and only in public mode.
- no discovery worker: /v2/deals answers from the stored graph (2026-11-24, ask-time discovery removed).
- response cap (MAX_RESPONSE_BYTES, default 1 MB) and a catch-all that turns any crash into a generic 500 JSON.
MCP itself: stateless HTTP, JSON responses, DNS-rebinding protection with allowed hosts from PUBLIC_HOSTS.
"""
import asyncio
import contextvars
import hmac
import ipaddress
import json
import os
import sys
import threading
import time
from collections import OrderedDict
from urllib.parse import parse_qsl, urlencode

from . import directory
from . import logsafe

client_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar("client_ip", default=None)
cross_site: contextvars.ContextVar[bool] = contextvars.ContextVar("cross_site", default=False)   # a browser on another website

PUBLIC = os.environ.get("DEALFINDER_PUBLIC") == "1"
# (2026-11-27, docs/DECISIONS.md "Pacing limits removed") the request limits guard a PUBLIC server against abuse; on
# the owner's own machine (local mode, the only mode in use) they only slowed his own agents and panels. Unset: 60 /
# 600 a minute in public mode, none in local mode; a value set (RATE_PER_MIN / GLOBAL_RATE_PER_MIN) applies in both,
# 0 = none.
RATE_PER_MIN = os.environ.get("RATE_PER_MIN")
MAX_BODY = int(os.environ.get("MCP_MAX_BODY") or 64 * 1024)
MAX_QUERY = 8192  # exclude= may carry up to 600 eight-character ids (about 5.4 KB)
MAX_RESPONSE = int(os.environ.get("MAX_RESPONSE_BYTES") or 1024 * 1024)
GLOBAL_RATE_PER_MIN = os.environ.get("GLOBAL_RATE_PER_MIN")
NET_SHARE = 0.5   # of the server-wide limit, for one network of many clients: 300 of 600 a minute, five clients' worth, the rest free for others
# (2026-12-22, docs/DECISIONS.md "Shared addresses get a larger limit") Claude's connector service calls every MCP server
# from these published ranges, shared by all its customers, so one address there is many people (they share ONE bucket:
# separate ones would let two busy addresses there use up the server-wide limit):
# https://platform.claude.com/docs/en/api/ip-addresses (read 2026-12-22). Together they may use NET_SHARE of the server-wide limit.
SHARED_NETS = tuple(ipaddress.ip_network(n) for n in ("160.79.104.0/21", "153.61.208.0/20"))
# browser pages allowed to call /mcp besides our own hosts: Claude's web app (strict Origin checks are a cause of failed
# connections, https://claude.com/docs/connectors/building/testing.md)
CLIENT_ORIGINS = ("https://claude.ai", "https://claude.com")


def _rate(v, public: bool, public_default: int) -> int:
    if v is None or str(v).strip() == "":
        return public_default if public else 0
    try:
        return max(0, int(v))
    except ValueError:
        return public_default if public else 0
BODY_TIMEOUT = float(os.environ.get("BODY_TIMEOUT_S") or 10)
HEADER_TIMEOUT = float(os.environ.get("HEADER_TIMEOUT_S") or 10)
LIMIT_CONCURRENCY = int(os.environ.get("LIMIT_CONCURRENCY") or 256)
TOKEN = os.environ.get("ATLAS_TOKEN") or None
COOKIE = "atlas_token"


def env_hops(env=os.environ) -> int:
    """X-Forwarded-For hops to trust. 0 (the TCP peer) unless TRUST_PROXY_HOPS is set explicitly, in any mode."""
    try:
        return max(0, int(env.get("TRUST_PROXY_HOPS") or 0))
    except ValueError:
        return 0


TRUST_PROXY_HOPS = env_hops()
MAX_SESSIONS = 64
FRAME_ANCESTORS = "'self'"
CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; script-src 'none'; connect-src 'self'; "
       f"base-uri 'none'; form-action 'none'; frame-ancestors {FRAME_ANCESTORS}")
QUICKSTART = "https://dealsapi.dev/quickstart"
SECURITY_HEADERS = [(b"content-security-policy", CSP.encode()), (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                    (b"cross-origin-opener-policy", b"same-origin")]
CORS_PATHS = ("/v2/", "/openapi.json")
# /app (the consumer page, atlas/webapp.py) runs our own script and stylesheet from this origin and asks the browser
# for its position. Nothing else changes: no inline script or style, no third-party origin, same frame rules.
APP_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
           f"base-uri 'none'; form-action 'none'; frame-ancestors {FRAME_ANCESTORS}")
APP_HEADERS = [(b"content-security-policy", APP_CSP.encode()), (b"x-content-type-options", b"nosniff"),
               (b"referrer-policy", b"strict-origin-when-cross-origin"),
               (b"permissions-policy", b"camera=(), microphone=(), geolocation=(self)"),
               (b"cross-origin-opener-policy", b"same-origin")]


def _host_name(h: str) -> str:
    """'Example.com:8791' -> 'example.com', '[::1]:80' -> '::1'."""
    h = h.strip().lower()
    if h.startswith("["):
        return h[1:].split("]", 1)[0]
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def allowed_hosts(env=os.environ) -> set:
    """Host header names a private server answers to: loopback, PUBLIC_HOSTS, and HOST when it names one address."""
    hosts = {"127.0.0.1", "localhost", "::1"}
    hosts |= {_host_name(h) for h in (env.get("PUBLIC_HOSTS") or "").split(",") if h.strip()}
    bind = _host_name(env.get("HOST") or "")
    if bind and bind not in ("0.0.0.0", "::"):
        hosts.add(bind)
    return hosts


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_error(host: str, public: bool = PUBLIC, token: str | None = TOKEN) -> str | None:
    """Why main() must not listen on `host`, or None. Only loopback is open without a token (or public mode)."""
    if _loopback(host) or public or token:
        return None
    return (f"refusing to listen on {host}: this private server spends LLM budget and writes the store. Set "
            "ATLAS_TOKEN (and send it as a Bearer token) or use HOST=127.0.0.1; DEALFINDER_PUBLIC=1 is the read-only mode.")


def _same(a: str | None, b: str) -> bool:
    return a is not None and hmac.compare_digest(a.encode(), b.encode())


def security_headers(path: str) -> list:
    return APP_HEADERS if path == "/app" or path.startswith("/app/") else SECURITY_HEADERS


class TokenBucket:
    """In-process, per-key token bucket. Bounded memory: least-recently-seen keys are evicted past max_keys."""

    def __init__(self, per_min: int, burst: int | None = None, max_keys: int = 20000):
        self.rate = per_min / 60.0
        self.burst = float(burst or per_min)
        self.max_keys = max_keys
        self.keys: "OrderedDict[str, tuple[float, float]]" = OrderedDict()
        self.lock = threading.Lock()

    def take(self, key: str) -> tuple[bool, float]:
        now = time.monotonic()
        with self.lock:
            tokens, last = self.keys.pop(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            ok = tokens >= 1
            if ok:
                tokens -= 1
            self.keys[key] = (tokens, now)
            while len(self.keys) > self.max_keys:
                self.keys.popitem(last=False)
            return ok, 0.0 if ok else (1 - tokens) / self.rate


def _peer_ip(scope, hops: int) -> str:
    peer = (scope.get("client") or ("unknown", 0))[0]
    if hops <= 0:
        return peer
    # every X-Forwarded-For header, in order, is one list (RFC 9110 5.3): the proxy's own entry is at its end
    parts = [p.strip() for k, v in scope.get("headers") or [] if k == b"x-forwarded-for"
             for p in v.decode("latin-1").split(",") if p.strip()]
    return parts[-hops][:64] if len(parts) >= hops else peer


def net_key(ip: str, bits: int = 64) -> str:
    """What a limit counts as one caller: an IPv4 address, or an IPv6 network (one connection gets a /64 or more)."""
    try:
        a = ipaddress.ip_address(ip.partition("%")[0])
    except ValueError:
        return ip
    a = getattr(a, "ipv4_mapped", None) or a
    return str(a) if a.version == 4 else str(ipaddress.ip_network((a, bits), strict=False))


def _shared(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in n for n in SHARED_NETS)


async def _send_json(send, status: int, body: dict, extra: list | None = None):
    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
                            (b"cache-control", b"no-store"), *SECURITY_HEADERS, *(extra or [])]})
    await send({"type": "http.response.body", "body": data})


def _market_internal():
    from .atlas import market
    return market.INTERNAL


def _via_assistant(headers: dict, scope: dict):
    """Marks the request as an AI assistant's (growth.via_assistant): answered, never banked. The token to reset, or None."""
    from . import growth
    from .atlas import market
    q = (scope.get("query_string") or b"")[:MAX_QUERY].decode("latin-1")
    return market.VIA_MCP.set(True) if growth.via_assistant(headers, q) or growth.follow_up(scope) else None


def _is_internal_check(headers: dict, peer: str) -> bool:
    if "x-dealsapi-internal" not in headers:
        return False
    try:
        from .atlas import market
        return market.is_internal(headers, peer)
    except Exception:  # noqa: BLE001 - never fails a request
        return False


def _growth_begin(scope, headers: dict, ip: str):
    try:
        from . import growth
        return growth.begin(scope, headers, ip)
    except Exception:  # noqa: BLE001 - attribution never fails a request
        return None


def _growth_finish(hit, status: int, internal: bool) -> None:
    try:
        from . import growth
        growth.finish(hit, status, internal)
    except Exception:  # noqa: BLE001
        pass


def _growth_wrap(hit, status: dict, send, receive):
    """send / receive that note the response status and the first bytes of an MCP request body for the hit."""
    from . import growth

    async def g_send(msg):
        if msg.get("type") == "http.response.start":
            status["st"] = int(msg.get("status") or 0)
        await send(msg)

    async def g_receive():
        msg = await receive()
        if msg.get("type") == "http.request":
            growth.peek(hit, msg.get("body") or b"")
        return msg
    return g_send, g_receive


class Harden:
    """Pure ASGI middleware (no BaseHTTPMiddleware, so MCP streaming keeps working)."""

    def __init__(self, app, rate_per_min: int | None = None, trust_hops: int = TRUST_PROXY_HOPS,
                 global_per_min: int | None = None, body_timeout: float = BODY_TIMEOUT,
                 public: bool = PUBLIC, token: str | None = TOKEN, hosts: set | None = None):
        self.app = app
        self.public, self.token = public, token
        self.hosts = None if public else (hosts or allowed_hosts())
        # (review of #84) the defaults are off only for a private server on loopback; a private server bound to another
        # address (allowed with ATLAS_TOKEN) keeps public mode's 60 / 600 a minute
        guarded = public or not _loopback(os.environ.get("HOST", "127.0.0.1"))
        rate_per_min = _rate(RATE_PER_MIN if rate_per_min is None else rate_per_min, guarded, 60)
        global_per_min = _rate(GLOBAL_RATE_PER_MIN if global_per_min is None else global_per_min, guarded, 600)
        self.bucket = TokenBucket(rate_per_min) if rate_per_min else None
        self.all = TokenBucket(global_per_min, max_keys=1) if global_per_min else None
        # many clients behind one network: a shared address, or (2026-12-23) all the /64s of an IPv6 /48, which may be the phones
        # of a mobile network. Never below the ordinary limit; the server-wide bucket still bounds everybody
        self.shared = TokenBucket(max(rate_per_min, int(global_per_min * NET_SHARE))) if rate_per_min and global_per_min else self.bucket
        self.hops = trust_hops
        self.body_timeout = body_timeout

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            async def stopping():
                msg = await receive()
                if msg["type"] == "lifespan.shutdown":          # the last request is done: write the counts still in memory
                    from . import growth
                    growth.flush_asks()
                return msg
            return await self.app(scope, stopping, send)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope.get("path") or "/", scope.get("method") or "GET"
        ip = _peer_ip(scope, self.hops)
        token = client_ip.set(ip)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers") or []}
        cross_site.set(headers.get("sec-fetch-site") == "cross-site")
        # (2026-12-15, atlas/market.py) our own smoke / health checks are answered but never banked as demand
        internal = _is_internal_check(headers, (scope.get("client") or ("", 0))[0])
        mtok = _market_internal().set(internal)
        # (2026-12-22, /privacy) an assistant that calls the HTTP API instead of /mcp is not banked either
        vtok = _via_assistant(headers, scope)
        # (2026-12-21, dealfinder/growth.py) usage attribution: one hit line per request, written after the answer.
        # /mcp/<tag> is the per-channel MCP URL a listing carries: the same endpoint as /mcp
        # (the directory address writes no hit line: dealfinder/directory.py)
        dtok = directory.ON.set(directory.matches(path))
        hit = None if directory.ON.get() else _growth_begin(scope, headers, ip)
        if path.startswith("/mcp/") and path.rstrip("/") != "/mcp/server-card":   # SEP-2127 keeps that path
            path = "/mcp"
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        status = {"st": 0}
        if hit is not None:
            send, receive = _growth_wrap(hit, status, send, receive)
        authed = self.token is not None and self._authed(headers)
        key = "token" if authed else "shared" if _shared(ip) else net_key(ip)
        try:
            bucket = self.shared if key == "shared" else self.bucket
            ok, wait = bucket.take(key) if bucket else (True, 0.0)
            many = "network (many clients together)"
            who = many if key == "shared" else "client"
            if ok and key.endswith("/64") and self.shared is not self.bucket:
                ok, wait = self.shared.take(net_key(ip, 48))
                if not ok:
                    bucket, key, who = self.shared, net_key(ip, 48), many
            left = int((bucket.keys.get(key) or (0, 0))[0]) if bucket else 0
            rate_headers = [(b"x-ratelimit-limit", str(int(bucket.burst)).encode()),
                            (b"x-ratelimit-remaining", str(max(0, left)).encode())] if bucket else []
            if not ok:
                return await _send_json(send, 429, {
                    "error": "rate_limited", "retry_after_s": int(wait) + 1,
                    "message": f"limit is {int(bucket.burst)} requests per minute per {who} (a burst of "
                               f"{int(bucket.burst)}, refilled one every {60 / max(1.0, bucket.burst):g} s); "
                               f"retry in {int(wait) + 1} s"},
                    [(b"retry-after", str(int(wait) + 1).encode()), *rate_headers])
            ok, wait = self.all.take("*") if self.all else (True, 0.0)
            if not ok:
                return await _send_json(send, 503, {"error": "busy", "message": "server-wide request limit reached; retry "
                                                    "shortly"}, [(b"retry-after", str(int(wait) + 1).encode())])
            if len(scope.get("query_string") or b"") > MAX_QUERY:
                return await _send_json(send, 414, {"error": "query_too_long"})
            if self.hosts is not None and _host_name(headers.get("host", "")) not in self.hosts:
                return await _send_json(send, 421, {"error": "unknown_host"})
            # CSRF: without CORS another site can't READ us, but an <img>/form/fetch(no-cors) GET still makes us work.
            # Browsers mark such requests (Sec-Fetch-Site); same-site covers other localhost ports.
            if not self.public and headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
                return await _send_json(send, 403, {"error": "cross_site_request"})
            if self.token is not None and not authed:
                return await self._login(scope, send, rate_headers)
            is_mcp = path == "/mcp" or path.startswith("/mcp/")
            # /mcp runs stateless with JSON responses: a GET would open an SSE stream with nothing to resume that never
            # closes (Fable r9 must-fix 4: held streams pin uvicorn's concurrency slots), so only POST/DELETE
            # POST /v2/tools/{name}: one tool call with a JSON body (the one registry, dealfinder/tools.py)
            is_call = path.startswith("/v2/tools/")
            # (2026-12-24) a GET on a tool reaches web.api_tool_get, which answers 405 with a link that works
            allowed = ("POST", "DELETE") if is_mcp else ("POST", "GET", "HEAD") if is_call else ("GET", "HEAD")
            if method not in allowed and not (method == "OPTIONS" and self.public and path.startswith(CORS_PATHS)):
                accept = headers.get("accept", "").lower()
                if is_mcp and self.public and method in ("GET", "HEAD") and "text/html" in accept and "text/event-stream" not in accept:
                    # a person's browser (MCP clients ask for text/event-stream): how to connect, not a bare 405
                    return await _send_json(send, 303, {"see": QUICKSTART}, [(b"location", QUICKSTART.encode())])
                return await _send_json(send, 405, {"error": "method_not_allowed"})
            for k, v in scope.get("headers") or []:
                if k == b"content-length":
                    try:
                        n = int(v)
                    except ValueError:
                        return await _send_json(send, 400, {"error": "bad_content_length"})
                    if n > MAX_BODY:
                        return await _send_json(send, 413, {"error": "body_too_large", "max_bytes": MAX_BODY})
            if method == "OPTIONS":  # CORS preflight for the GET API (no credentials, GET only)
                await send({"type": "http.response.start", "status": 204, "headers": [
                    (b"access-control-allow-origin", b"*"),
                    (b"access-control-allow-methods", b"GET"),
                    (b"access-control-allow-headers", b"content-type"),
                    (b"access-control-max-age", b"86400"), *SECURITY_HEADERS]})
                return await send({"type": "http.response.body", "body": b""})
            await self._call(scope, receive, send, path, limit_body=method in ("POST", "DELETE"), extra_headers=rate_headers)
        finally:
            if hit is not None:
                _growth_finish(hit, status["st"], internal)
            client_ip.reset(token)
            directory.ON.reset(dtok)
            _market_internal().reset(mtok)
            if vtok is not None:
                vtok.var.reset(vtok)

    def _authed(self, headers: dict) -> bool:
        auth = headers.get("authorization", "")
        if auth[:7].lower() == "bearer " and _same(auth[7:].strip(), self.token):
            return True
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and _same(v, self.token):
                return True
        return False

    async def _login(self, scope, send, rate_headers):
        """401, unless the query carries the token: then set the cookie and redirect to the URL without it."""
        q = parse_qsl((scope.get("query_string") or b"").decode("latin-1"), keep_blank_values=True)
        if not any(k == "token" and _same(v, self.token) for k, v in q):
            return await _send_json(send, 401, {"error": "unauthorized", "message": "send Authorization: Bearer "
                                                "<ATLAS_TOKEN>, or open /app?token=<ATLAS_TOKEN> once in this browser"},
                                    [(b"www-authenticate", b"Bearer"), *rate_headers])
        rest = urlencode([(k, v) for k, v in q if k != "token"])
        cookie = f"{COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
        if scope.get("scheme") == "https":
            cookie += "; Secure"
        await send({"type": "http.response.start", "status": 303, "headers": [
            (b"location", ("/" + (scope.get("path") or "").lstrip("/") + ("?" + rest if rest else "")).encode()),
            (b"set-cookie", cookie.encode()), (b"cache-control", b"no-store"), (b"content-length", b"0"),
            *SECURITY_HEADERS]})
        await send({"type": "http.response.body", "body": b""})

    async def _call(self, scope, receive, send, path, limit_body=False, extra_headers=()):
        started = dropped = False
        cors = self.public and path.startswith(CORS_PATHS)

        async def abort(status: int, body: dict, extra: list | None = None):
            """Answer for the app (413/408) and drop whatever it sends afterwards. Raising inside the app instead
            would reach Starlette's error middleware first, which answers 500."""
            nonlocal started, dropped
            if not started:
                started = True
                await _send_json(send, status, body, extra)
            dropped = True

        seen, deadline, body_done = 0, None, False

        async def limited():
            """Body <= MAX_BODY bytes, all of it read within body_timeout seconds; else the app sees a disconnect."""
            nonlocal seen, deadline, body_done
            if body_done or dropped:  # after the body, receive() only waits for disconnect: not a body read
                return await receive() if not dropped else {"type": "http.disconnect"}
            loop = asyncio.get_running_loop()
            deadline = deadline or loop.time() + self.body_timeout
            try:
                msg = await asyncio.wait_for(receive(), max(0.0, deadline - loop.time()))
            except asyncio.TimeoutError:
                await abort(408, {"error": "body_timeout", "max_seconds": self.body_timeout}, [(b"connection", b"close")])
                return {"type": "http.disconnect"}
            if msg["type"] == "http.request":
                seen += len(msg.get("body") or b"")
                if seen > MAX_BODY:
                    await abort(413, {"error": "body_too_large", "max_bytes": MAX_BODY}, [(b"connection", b"close")])
                    return {"type": "http.disconnect"}
                body_done = not msg.get("more_body", False)
            return msg

        async def wrapped(msg):
            nonlocal started, dropped
            if dropped:
                return
            if msg["type"] == "http.response.start":
                hdrs = [(k, v) for k, v in msg.get("headers") or []
                        if k.lower() not in (b"access-control-allow-origin", b"server", b"content-security-policy")]
                size = next((int(v) for k, v in hdrs if k.lower() == b"content-length" and v.isdigit()), 0)
                if size > MAX_RESPONSE:
                    started = dropped = True
                    return await _send_json(send, 500, {"error": "response_too_large"})
                hdrs += security_headers(path)
                hdrs += list(extra_headers)
                if cors:
                    hdrs.append((b"access-control-allow-origin", b"*"))
                started = True
                msg = {**msg, "headers": hdrs}
            await send(msg)

        try:
            await self.app(scope, limited if limit_body else receive, wrapped)
        except Exception as e:
            if dropped:
                return  # we already answered (408/413); the app tripping over the disconnect is expected
            print(logsafe.trace(e), file=sys.stderr)  # server log only, no message; the client gets a generic body
            if not started:
                await _send_json(send, 500, {"error": "internal_error"})


def guarded_h11(header_timeout: float = HEADER_TIMEOUT):
    """uvicorn's h11 protocol plus a header-read deadline (uvicorn 0.54 only times out idle keep-alive connections).
    The timer runs from connection open, and again from each completed response, until the next request's headers
    are complete; then it is cancelled. Written against uvicorn 0.54: it relies on H11Protocol.cycle changing when a
    new request's headers arrive."""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class GuardedH11Protocol(H11Protocol):
        def connection_made(self, transport):
            super().connection_made(transport)
            self._hdr_timer = None
            self._arm()

        def _arm(self):
            self._disarm()
            self._hdr_cycle = self.cycle
            self._hdr_timer = self.loop.call_later(header_timeout, self._expire)

        def _disarm(self):
            if getattr(self, "_hdr_timer", None) is not None:
                self._hdr_timer.cancel()
            self._hdr_timer = None

        def _expire(self):
            self._hdr_timer = None
            if self.cycle is self._hdr_cycle and not self.transport.is_closing():
                self.transport.close()  # headers never completed: drop the connection

        def handle_events(self):
            super().handle_events()
            if self._hdr_timer is not None and self.cycle is not self._hdr_cycle:
                self._disarm()  # a new request's headers are complete

        def on_response_complete(self):
            super().on_response_complete()
            if not self.transport.is_closing():
                self._arm()

        def connection_lost(self, exc):
            self._disarm()
            super().connection_lost(exc)

    return GuardedH11Protocol


def transport_security():
    from mcp.server.transport_security import TransportSecuritySettings
    hosts = sorted(allowed_hosts() - {"127.0.0.1", "localhost", "::1"})  # PUBLIC_HOSTS and a specific HOST
    local = ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
    allowed = hosts + [h + ":*" for h in hosts if ":" not in h] + local
    origins = [f"https://{h}" for h in hosts] + list(CLIENT_ORIGINS) + ["http://127.0.0.1:*", "http://localhost:*"]
    if PUBLIC and not hosts:
        print("warning: PUBLIC_HOSTS is empty; /mcp only accepts Host: localhost", file=sys.stderr)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed, allowed_origins=origins)


def build_app():
    from .mcp_server import mcp
    from .web import register
    # the consumer page, registered first: /app/static/{name} must match before web.py's /{city}/{hood}/{topic}
    from .atlas.webapp import register as register_app
    register_app(mcp)
    register(mcp)
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, max_request_body_size=MAX_BODY,
                                  max_sessions=MAX_SESSIONS, transport_security=transport_security(),
                                  host=os.environ.get("HOST", "127.0.0.1"))
    return Harden(app), app


def start_atlas() -> None:
    """Set up the serving process: each circle's graph read is kept for a few seconds (half of a request's CPU, and
    what the app's polls, `next` pages and repeated asks would redo). (2026-11-24) No discovery worker is started:
    ask-time discovery was removed (docs/DECISIONS.md "Ask-time discovery removed"), every answer comes from the store.
    (2026-12-14) Read on ask (atlas/ask_read.py) is switched on here: still no answer waits on a fetch."""
    try:
        from .atlas import search
        search.GRAPH_TTL_S = 3.0
        print("atlas: answers come from the stored graph (cities onboarded with `jobs onboard`, refreshed every "
              "morning); no discovery worker", file=sys.stderr)
        from .atlas import ask_read
        if ask_read.serve():
            print("atlas: read on ask is on (ATLAS_ASK_READ): an ask that touches a venue site due a read queues "
                  "it in the background (docs/DECISIONS.md \"Read on ask\")", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - the server still serves
        print(f"atlas: not set up ({type(e).__name__}: {e})", file=sys.stderr)


def main():
    import uvicorn
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    err = bind_error(host)
    if err:
        sys.exit(err)
    wrapped, inner = build_app()
    if PUBLIC:
        logsafe.install()
    try:                    # (review of PR #37) a fresh checkout has no local OSM extract: say so at start
        from .atlas import venues as _v
        why = _v.extract_status()
    except Exception:  # noqa: BLE001
        why = None
    if why and why != "off":
        print(f"atlas: local OSM extract {why}. Unmapped areas answer at once without a map (never waiting on "
              "Overpass); set ATLAS_OSM_EXTRACT or run ops/atlas-osm-extract.sh (ops/README.md).", file=sys.stderr)
    start_atlas()
    try:                    # (perf, 2026-12-09) the first asks after a restart were ~3-6 s: fill the caches first
        from .atlas import search as _search
        _search.start_warm()
    except Exception as e:  # noqa: BLE001
        print(f"atlas: no warm-up ({type(e).__name__}: {e})", file=sys.stderr)
    # limit_concurrency: connections + in-flight tasks before uvicorn answers 503. 256 leaves room for slow clients
    # (each held at most HEADER_TIMEOUT_S / BODY_TIMEOUT_S) while the global bucket bounds the actual work.
    opts = dict(proxy_headers=False, server_header=False, date_header=True, http=guarded_h11(),
                limit_concurrency=LIMIT_CONCURRENCY, timeout_keep_alive=5, h11_max_incomplete_event_size=16 * 1024,
                log_level="warning", lifespan="on")
    from . import handover
    if handover.enabled():  # (2026-12-21) started by ops/public_supervisor.py: it owns the port and says when to accept
        return handover.run(wrapped, opts)
    uvicorn.run(wrapped, host=host, port=port, **opts)
