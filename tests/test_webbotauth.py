"""Web Bot Auth signing (dealfinder/webbotauth.py). Plain asserts, no network.

Ed25519 signatures are deterministic, so signing the published test vectors' inputs with the published test key must
reproduce their signatures byte for byte:
- RFC 9421 Appendix B.2.6 (the test key of B.1.4), https://www.rfc-editor.org/rfc/rfc9421
- draft-ietf-webbotauth-httpsig-protocol-01 (2026-10-29) Appendix E.2.1 (dictionary Signature-Agent), E.2.2 (sf-string
  Signature-Agent, the form Cloudflare verifies) and E.2.3 (signed directory response),
  https://datatracker.ietf.org/doc/html/draft-ietf-webbotauth-httpsig-protocol-01
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import asyncio
import base64
import json
import os
import stat
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cryptography.hazmat.primitives import serialization  # noqa: E402

from dealfinder import webbotauth as w  # noqa: E402

TEST_KEY_PEM = b"""-----BEGIN PRIVATE KEY-----
MC4CAQAwBQYDK2VwBCIEIJ+DYvh6SEqVTm50DFtMDoQikTmiCqirVv9mWG9qfSnF
-----END PRIVATE KEY-----
"""
TEST_PUB_PEM = b"""-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAJrQLj5P/89iXES9+vFgrIy29clF9CC/oPPsw3c5D0bs=
-----END PUBLIC KEY-----
"""
KEY = serialization.load_pem_private_key(TEST_KEY_PEM, password=None)
PUB = w.load_public_pem(TEST_PUB_PEM)
KEYID = "poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"
AGENT = "https://signature-agent.test"


def test_rfc9421_b26():
    base = w.signature_base([
        ('"date"', "Tue, 20 Apr 2021 02:07:55 GMT"),
        ('"@method"', "POST"),
        ('"@path"', "/foo"),
        ('"@authority"', "example.com"),
        ('"content-type"', "application/json"),
        ('"content-length"', "18"),
    ], '("date" "@method" "@path" "@authority" "content-type" "content-length");created=1618884473'
       ';keyid="test-key-ed25519"')
    sig = base64.b64encode(KEY.sign(base)).decode()
    assert sig == ("wqcAqbmYJ2ji2glfAMaRy4gruYYnx2nEFN2HN6jrnDnQCK1u02Gb04v9EDgwUPiu4A0w6vuQv5lIp5WPpBKRCw=="), sig


def test_keyid_is_rfc8037_thumbprint():
    assert w.thumbprint(KEY) == KEYID
    assert w.thumbprint(PUB) == KEYID
    assert w.public_jwk(KEY) == {"kty": "OKP", "crv": "Ed25519", "x": "JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs"}


def test_draft_e22_string_form_cloudflare():
    h = w.sign_request("https://example.com/", KEY, AGENT, created=1735689600, expires=1735693200, label="sig2",
                       form_="string",
                       nonce="e8N7S2MFd/qrd6T2R3tdfAuuANngKI7LFtKYI/vowzk4lAZYadIX6wW25MwG7DCT9RUKAJ0qVkU0mEeLElW1qg==")
    assert h["Signature-Agent"] == '"https://signature-agent.test"'
    assert h["Signature-Input"] == (
        'sig2=("@authority" "signature-agent");created=1735689600;keyid="poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"'
        ';alg="ed25519";expires=1735693200;nonce="e8N7S2MFd/qrd6T2R3tdfAuuANngKI7LFtKYI/vowzk4lAZYadIX6wW25MwG7DCT9RUKA'
        'J0qVkU0mEeLElW1qg==";tag="web-bot-auth"'), h["Signature-Input"]
    assert h["Signature"] == ("sig2=:jdq0SqOwHdyHr9+r5jw3iYZH6aNGKijYp/EstF4RQTQdi5N5YYKrD+mCT1HA1nZDsi6nJKuHxUi/5Syp3"
                              "rLWBA==:"), h["Signature"]
    assert w.verify_request("https://example.com/", h, PUB, label="sig2", check_time=False)


def test_draft_e21_dictionary_form():
    h = w.sign_request("https://example.com/", KEY, AGENT, created=1735689600, expires=4889289600, label="sig2",
                       form_="dictionary",
                       nonce="n9p433xm+NJ3ph3upfBIGmsuwHw387YV7Q/F+6BSpGCVjYCqQw6rznNA8PVVLySrAWsv0hQtFioQb6E1YsauiA==")
    assert h["Signature-Agent"] == 'sig2="https://signature-agent.test"'
    assert h["Signature-Input"].startswith('sig2=("@authority" "signature-agent";key="sig2");created=1735689600')
    assert h["Signature"] == ("sig2=:CGokAoY/FrPpyuzTe1Fb2kLTAH9Idw6qSFd1+D77r1firsMRCxeuLu5e6O+ek3zQgDMAzjiXtLVfqE00x"
                              "nABCQ==:"), h["Signature"]
    assert w.verify_request("https://example.com/", h, PUB, label="sig2", check_time=False)


def test_draft_e23_signed_directory():
    body = w.directory_body([KEY])
    assert body == (b'{"keys":[{"kty":"OKP","crv":"Ed25519","kid":"poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U",'
                    b'"x":"JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs","use":"sig"}]}'), body
    assert b'"d"' not in body
    h = w.sign_directory(body, "signature-agent.test", KEY, 1735689600, 4889289600)
    assert h["Content-Type"] == "application/http-message-signatures-directory+json"
    assert h["Content-Digest"] == "sha-256=:CADMT2aBdV/rqQr/NIru64ERQkCobVvllA4V0fLFDu0=:"
    assert h["Signature-Input"] == ('binding=("@authority";req "content-digest");created=1735689600;expires=4889289600'
                                    ';keyid="poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"'
                                    ';tag="http-message-signatures-directory"')
    assert h["Signature"] == ("binding=:l6P8R67tm3kujAxbHWio7ll01qrEZ0dKD/WWlGhNYEmTnFZM8Wt0VQ9zqGfvo7T/UMkBxsigzChM1G"
                              "pz7gOVBg==:"), h["Signature"]
    nd = w.sign_directory(body, "signature-agent.test", KEY, 1735689600, 4889289600, digest=False)
    assert "Content-Digest" not in nd and nd["Signature-Input"].startswith('binding=("@authority";req);')


def test_verify_rejects_tampering_and_expiry():
    h = w.sign_request("https://www.example.org/menu", KEY, AGENT, now=1_800_000_000)
    assert w.verify_request("https://www.example.org/menu", h, PUB, now=1_800_000_030)
    assert w.verify_request("https://www.example.org/other", h, PUB, now=1_800_000_030)   # path not covered
    assert not w.verify_request("https://evil.example.org/menu", h, PUB, now=1_800_000_030)  # another authority
    assert not w.verify_request("https://www.example.org/menu", h, PUB, now=1_800_000_061)  # expired after 60 s
    bad = dict(h, **{"Signature-Agent": '"https://someone-else.test"'})
    assert not w.verify_request("https://www.example.org/menu", bad, PUB, now=1_800_000_030)
    other = w._crypto()[1].Ed25519PrivateKey.generate()
    assert not w.verify_request("https://www.example.org/menu", h, other.public_key(), now=1_800_000_030)
    n1 = w.sign_request("https://a.test/", KEY, AGENT)["Signature-Input"]
    n2 = w.sign_request("https://a.test/", KEY, AGENT)["Signature-Input"]
    assert n1 != n2   # a fresh nonce each time


def test_authority():
    assert w.authority("https://WWW.Example.COM/path?q=1") == "www.example.com"
    assert w.authority("https://example.com:443/") == "example.com"
    assert w.authority("http://example.com:80/") == "example.com"
    assert w.authority("https://example.com:8443/") == "example.com:8443"
    assert w.authority("https://bücher.example/") == "xn--bcher-kva.example"


def test_authority_matches_host_header():
    from dealfinder.livefetch import httpx
    c = httpx.Client()
    for u, want in (("https://[::1]:8443/x", "[::1]:8443"), ("https://[2001:db8::1]/", "[2001:db8::1]"),
                    ("https://example.com./", "example.com."), ("https://faß.de/", "xn--fa-hia.de"),
                    ("https://EXAMPLE.com:443/", "example.com"), ("http://Example.com:80/", "example.com"),
                    ("https://bücher.example:8443/", "xn--bcher-kva.example:8443")):
        req = c.build_request("GET", u)
        assert w.authority(u) == want, (u, w.authority(u))
        assert w.authority(req.url) == want
        assert w.authority_of_host_header(req.headers["Host"], req.url.scheme) == want, (u, req.headers["Host"])
    c.close()


def test_sf_string_escaping():
    assert w.sf_string('a"b\\c') == '"a\\"b\\\\c"'
    assert w.sf_string("plain") == '"plain"'
    for bad in ("tab\there", "é", "line\n"):
        try:
            w.sf_string(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert w._parse_sf_string(w.sf_string('x"y\\z'), 0)[0] == 'x"y\\z'


def test_agent_is_an_origin():
    assert w.directory_url("https://bot.example.com/") == \
        "https://bot.example.com/.well-known/http-message-signatures-directory"
    for bad in ("https://bot.example.com/path", "https://bot.example.com/?q=1", "https://u@bot.example.com"):
        try:
            w.check_agent(bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_agent_must_be_https_ascii():
    for bad in ("http://bot.example.com", "bot.example.com", "https://bøt.example.com"):
        try:
            w.sign_request("https://a.test/", KEY, bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_keygen_outside_repo_only():
    with tempfile.TemporaryDirectory() as d:
        p = w.generate_key(os.path.join(d, "k", "ed25519.pem"))
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        k = w.load_key(p)
        assert w.verify_request("https://a.test/", w.sign_request("https://a.test/", k, AGENT), k.public_key())
        try:
            w.generate_key(p)
            raise AssertionError("overwrote")
        except FileExistsError:
            pass
    def refused(p):
        try:
            w.generate_key(p)
        except (ValueError, FileExistsError):
            return not os.path.lexists(p) or os.path.islink(p)
        if os.path.lexists(p):
            os.unlink(p)
        return False
    assert refused(os.path.join(w.REPO, "data", "oops.pem"))
    assert refused(os.path.join(w.REPO.upper(), "data", "oops.pem")) or w.REPO.upper() == w.REPO  # case-folded path
    with tempfile.TemporaryDirectory() as d:
        link = os.path.join(d, "linkdir")
        os.symlink(os.path.join(w.REPO, "data"), link)
        assert refused(os.path.join(link, "oops.pem"))                       # a symlinked folder into the repo
        dangling = os.path.join(d, "dangling.pem")
        target = os.path.join(w.REPO, "data", "oops-dangling.pem")
        os.symlink(target, dangling)
        assert refused(dangling) and not os.path.exists(target)              # a link at the target is never followed
        other = os.path.join(d, "clone")
        os.makedirs(os.path.join(other, ".git"))
        assert refused(os.path.join(other, "sub", "k.pem"))                  # any other checkout
        p = w.generate_key(os.path.join(d, "ok.pem"))
        old = open(p, "rb").read()
        w.generate_key(p, overwrite=True)
        assert open(p, "rb").read() != old and stat.S_IMODE(os.stat(p).st_mode) == 0o600
        assert [f for f in os.listdir(d) if f.endswith(".tmp")] == []
    assert not os.path.commonpath([os.path.abspath(w.KEY_PATH), w.REPO]) == w.REPO


def test_site_build():
    with tempfile.TemporaryDirectory() as d:
        r = w.build_site(d, "https://bot.example.com", KEY, contact="ops@example.com", now=1_800_000_000,
                         base_ua="dealfinder-live/0.2 (+x)")
        body = open(os.path.join(d, ".well-known", "http-message-signatures-directory"), "rb").read()
        assert json.loads(body)["keys"][0]["kid"] == KEYID
        hdr = open(os.path.join(d, "_headers")).read()
        assert hdr.startswith("/.well-known/http-message-signatures-directory\n")
        assert "  Content-Type: application/http-message-signatures-directory+json\n" in hdr
        assert 'tag="http-message-signatures-directory"' in hdr and "Content-Digest: sha-256=:" in hdr
        page = open(os.path.join(d, "bot.html")).read()          # served at /bot (BOT_PAGE_PATH)
        assert "{{" not in page and "ops@example.com" in page and KEYID in page
        assert "dealfinder-live/0.2 (+x; +https://bot.example.com/bot)" in page
        assert "User-agent: dealfinder-live\nDisallow: /" in page
        assert "https://bot.example.com/.well-known/http-message-signatures-directory" in page
        home = open(os.path.join(d, "index.html")).read()
        assert "{{" not in home and 'href="/bot"' in home and "Deals API" in home
        assert json.load(open(d.rstrip("/") + ".directory-headers.json"))["Content-Type"] == w.DIRECTORY_TYPE
        assert not r["contact_missing"]
        env = os.environ.pop("ATLAS_CONTACT", None)
        try:   # no contact given: the role address on our domain, never a placeholder
            r = w.build_site(d, "https://bot.example.com", KEY, contact=None, now=1_800_000_000, base_ua="ua/1 (+x)")
            assert not r["contact_missing"] and w.DEFAULT_CONTACT in open(os.path.join(d, "bot.html")).read()
        finally:
            if env is not None:
                os.environ["ATLAS_CONTACT"] = env
    # the template in git carries placeholders, never a real address
    tpl = open(w.PAGE_TEMPLATE).read()
    assert "{{CONTACT}}" in tpl and "@" not in tpl


def test_switch_off_by_default_and_hook():
    from dealfinder import livefetch as lf
    env = {k: os.environ.pop(k) for k in ("ATLAS_WEB_BOT_AUTH", "ATLAS_WBA_AGENT", "ATLAS_WBA_KEY") if k in os.environ}
    try:
        assert not w.enabled() and w.request_hook() is None
        assert w.agent_url() == w.DEFAULT_AGENT == "https://dealsapi.dev"     # (2026-12-14) the live origin
        assert w.user_agent(lf.UA) == lf.UA[:-1] + "; +https://dealsapi.dev/bot)"
        c = lf.client()
        assert not c.event_hooks["request"] and c.headers["User-Agent"] == lf.UA
        os.environ["ATLAS_WEB_BOT_AUTH"] = "1"
        os.environ["ATLAS_WBA_AGENT"] = "off"
        try:
            lf.client()
            raise AssertionError("on without an agent")
        except RuntimeError:
            pass
        os.environ["ATLAS_WBA_AGENT"] = "https://bot.example.com"
        with tempfile.TemporaryDirectory() as d:
            os.environ["ATLAS_WBA_KEY"] = os.path.join(d, "missing.pem")
            try:
                lf.client()
                raise AssertionError("on without a key")
            except RuntimeError:
                pass
            p = os.path.join(d, "k.pem")
            open(p, "wb").write(TEST_KEY_PEM)
            os.environ["ATLAS_WBA_KEY"] = p
            os.environ["ATLAS_WBA_KEY"] = "~/" + os.path.relpath(p, os.path.expanduser("~"))   # a ~ path works
            c = lf.client()
            assert c.headers["User-Agent"] == lf.UA[:-1] + "; +https://bot.example.com/bot)"
            assert len(c.event_hooks["request"]) == 1
            req = c.build_request("GET", "https://Venue.Example:443/specials")
            asyncio.run(c.event_hooks["request"][-1](req))
            assert req.headers["Signature-Agent"] == \
                '"https://bot.example.com/.well-known/http-message-signatures-directory"'
            assert w.verify_request(str(req.url), dict(req.headers), PUB)
            assert 'tag="web-bot-auth"' in req.headers["Signature-Input"]
            asyncio.run(c.aclose())

            # through httpx's real send loop: every redirect hop and robots.txt get their own fresh signature
            seen = []

            def handler(request):
                seen.append(request)
                if request.url.path == "/start":
                    return lf.httpx.Response(302, headers={"Location": "https://Other.Example./menu"})
                return lf.httpx.Response(200, text="ok")
            c = lf.client(follow_redirects=True)
            c._transport = lf.httpx.MockTransport(handler)

            async def run():
                await c.get("https://venue.example:8443/robots.txt")
                await c.get("https://venue.example/start")
                await c.aclose()
            asyncio.run(run())
            assert [str(r.url) for r in seen] == ["https://venue.example:8443/robots.txt", "https://venue.example/start",
                                                  "https://other.example./menu"]
            for r in seen:
                assert w.authority_of_host_header(r.headers["Host"]) in r.url.host + (f":{r.url.port}" if r.url.port else "")
                assert w.verify_request(str(r.url), dict(r.headers), PUB), str(r.url)
            hosts = [r.headers["Host"] for r in seen]
            assert hosts == ["venue.example:8443", "venue.example", "other.example."], hosts
    finally:
        for k in ("ATLAS_WEB_BOT_AUTH", "ATLAS_WBA_AGENT", "ATLAS_WBA_KEY"):
            os.environ.pop(k, None)
        os.environ.update(env)
        w._SIGNER.clear()


def _signing_env(d):
    p = os.path.join(d, "k.pem")
    open(p, "wb").write(TEST_KEY_PEM)
    os.environ.update({"ATLAS_WEB_BOT_AUTH": "1", "ATLAS_WBA_AGENT": "https://bot.example.com", "ATLAS_WBA_KEY": p})


def _clear_env(env):
    for k in ("ATLAS_WEB_BOT_AUTH", "ATLAS_WBA_AGENT", "ATLAS_WBA_KEY"):
        os.environ.pop(k, None)
    os.environ.update(env)
    w._SIGNER.clear()


def test_signer_matches_the_hook():
    """(2026-12-11) signer(): the sync form the headless render uses; off -> None, on -> headers our verifier accepts."""
    env = {k: os.environ.pop(k) for k in ("ATLAS_WEB_BOT_AUTH", "ATLAS_WBA_AGENT", "ATLAS_WBA_KEY") if k in os.environ}
    try:
        assert w.signer() is None
        with tempfile.TemporaryDirectory() as d:
            _signing_env(d)
            sign = w.signer()
            h = sign("https://Venue.Example/specials")
            assert w.verify_request("https://venue.example/specials", h, PUB)
            assert not w.verify_request("https://other.example/specials", h, PUB)   # @authority is the host asked
            assert f'keyid="{KEYID}"' in h["Signature-Input"]
    finally:
        _clear_env(env)


def test_render_signs_every_browser_request_when_on():
    """(2026-12-11) atlas/render.py: with the switch on the browser context carries the bot-page User-Agent and every
    request the route lets through (the page and its sub-requests, each for its own host) is signed; off: unchanged."""
    from dealfinder import livefetch as lf
    from dealfinder.atlas import render

    class Req:
        def __init__(self, url, rtype="document"):
            self.url, self.resource_type, self.method, self.headers = url, rtype, "GET", {"accept": "*/*"}

    class Route:
        def __init__(self, url, rtype="document"):
            self.request, self.sent = Req(url, rtype), None

        def continue_(self, headers=None):
            self.sent = ("continue", headers)

        def abort(self):
            self.sent = ("abort", None)

    class Resp:
        status, headers = 200, {}

    class Page:
        def __init__(self, ctx):
            self.ctx, self.url, self.frames = ctx, "", []

        def set_default_timeout(self, ms):
            pass

        def goto(self, url, **kw):
            self.url = url
            for u, t in ((url, "document"), ("https://cdn.widget.example/menu.js", "script"),
                         ("https://venue.example/logo.png", "image")):
                r = Route(u, t)
                self.ctx.fn(r)
                self.ctx.routes.append(r)
            return Resp()

        def wait_for_load_state(self, *a, **kw):
            pass

        def wait_for_timeout(self, ms):
            pass

        def content(self):
            return "<html><body>" + "happy hour 4-6pm " * 50 + "</body></html>"

    class Ctx:
        def __init__(self, ua):
            self.ua, self.routes, self.fn = ua, [], None

        def route(self, pat, fn):
            self.fn = fn

        def new_page(self):
            return Page(self)

        def close(self):
            pass

    class Browser:
        def __init__(self):
            self.ctxs = []

        def new_context(self, user_agent=None, **kw):
            self.ctxs.append(Ctx(user_agent))
            return self.ctxs[-1]

    def one():
        r = render.Renderer()
        r._browser = Browser()
        r.robots_ok = lambda u: True
        r._async = lambda fn: True
        out = r.render("https://venue.example/specials")
        r._ex.shutdown(wait=False)
        return out, r._browser.ctxs[0]

    env = {k: os.environ.pop(k) for k in ("ATLAS_WEB_BOT_AUTH", "ATLAS_WBA_AGENT", "ATLAS_WBA_KEY") if k in os.environ}
    try:
        out, ctx = one()
        assert out["html"] and ctx.ua == lf.UA
        assert [x.sent for x in ctx.routes] == [("continue", None), ("continue", None), ("abort", None)]
        with tempfile.TemporaryDirectory() as d:
            _signing_env(d)
            out, ctx = one()
            assert out["html"] and ctx.ua == lf.UA[:-1] + "; +https://bot.example.com/bot)"
            page, script, image = ctx.routes
            assert image.sent == ("abort", None)
            for r in (page, script):
                kind, hdrs = r.sent
                assert kind == "continue" and hdrs["accept"] == "*/*"
                assert w.verify_request(r.request.url, hdrs, PUB), r.request.url
            assert not w.verify_request(page.request.url, script.sent[1], PUB)   # each signed for its own host
    finally:
        _clear_env(env)


def test_published_directory_is_public_only():
    """docs/bot/http-message-signatures-directory.json, when present: a JWKS of Ed25519 public keys only (never `d`)."""
    p = os.path.join(w.REPO, "docs", "bot", "http-message-signatures-directory.json")
    if not os.path.exists(p):
        return
    jwks = json.load(open(p))
    assert jwks["keys"] and all(set(k) <= {"kty", "crv", "x", "kid", "alg", "use", "nbf", "exp"} for k in jwks["keys"])
    for k in jwks["keys"]:
        assert k["kty"] == "OKP" and k["crv"] == "Ed25519" and "d" not in k
        assert len(base64.urlsafe_b64decode(k["x"] + "==")) == 32


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_webbotauth")
