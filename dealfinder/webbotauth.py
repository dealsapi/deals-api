"""Web Bot Auth: signing our fetcher's requests so Cloudflare (and AWS WAF, Akamai, Vercel) can verify who we are.

Off by default in code; the scheduled jobs turn it on, with a guard that can stop it (ATLAS_WBA_GUARD,
below). `ATLAS_WEB_BOT_AUTH=1` turns it on for every request made through livefetch.client() (page reads and robots.txt alike); it then uses ATLAS_WBA_AGENT
(the https origin hosting our key directory and bot page; default DEFAULT_AGENT, https://dealsapi.dev, live since
2026-12-14) and a key at ATLAS_WBA_KEY (default KEY_PATH, outside the repo). With the switch on and the key missing,
client() raises: an owner who turned signing on wants to know it is not happening.

What a signed request carries (HTTP Message Signatures, RFC 9421; the profile is draft-ietf-webbotauth-httpsig-protocol
-01, 2026-10-29, as Cloudflare implements it, https://developers.cloudflare.com/bots/reference/bot-verification/web-bot-auth/
read 2026-12-04):

    Signature-Agent: "https://bot.example.com/.well-known/http-message-signatures-directory"
    Signature-Input: sig1=("@authority" "signature-agent");created=..;keyid="<JWK thumbprint>";alg="ed25519";
                     expires=<created + 60>;nonce="<64 random bytes>";tag="web-bot-auth"
    Signature: sig1=:<Ed25519 signature over the signature base>:

Signature-Agent form: Cloudflare's docs say it fails the dictionary form (`sig1="https://..."` with
`"signature-agent";key="sig1"`), which draft -01 says signers MUST send (its test endpoint answered both as well-formed
in one manual run on 2026-12-04, not logged). FORM picks: "string" (default, the form Cloudflare documents) or
"dictionary" (the draft). Both are checked against the draft's test vectors in tests/test_webbotauth.py.

Signature-Agent value: the key directory's full URL (draft -01 5.5: the verifier fetches that URL as the JWK Set;
Cloudflare: the header "points to your key directory"), not the bare origin, which serves the HTML bot page.

Components: @authority and signature-agent only, Cloudflare's documented example. A signature over @authority alone can
be replayed against that host until it expires (60 s); for public GETs that is harmless.

The key directory (`/.well-known/http-message-signatures-directory`, JWKS, media type
application/http-message-signatures-directory+json, response signed with each key, tag
http-message-signatures-directory) is built by `python -m dealfinder.webbotauth site`, together with the bot
information page (docs/bot/index.html), into a folder for static hosting: see docs/VERIFIED-BOT.md.

The private key never enters a git checkout: keygen resolves symlinks, refuses any folder inside a checkout, never
follows a link at the target, and writes the file 0600.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import secrets
import sys
import threading
import time
from urllib.parse import urlsplit

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_PATH = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "deals-api-data", "web-bot-auth",
                        "ed25519.pem")
SITE_DIR = os.path.join(REPO, "data", "bot-site")      # gitignored: it may hold the owner's contact address
PAGE_TEMPLATE = os.path.join(REPO, "docs", "bot", "index.html")
HOME_TEMPLATE = os.path.join(REPO, "docs", "bot", "home.html")
DEFAULT_AGENT = "https://dealsapi.dev"   # our public origin (Cloudflare, Workers static assets; site/ deploys it)
BOT_PAGE_PATH = "/bot"                   # the bot information page under the agent origin; the User-Agent links here
DEFAULT_CONTACT = "support@dealsapi.dev"  # a role address on our domain (forwarded), never a person's
DIRECTORY_PATH = "/.well-known/http-message-signatures-directory"
DIRECTORY_TYPE = "application/http-message-signatures-directory+json"
TAG = "web-bot-auth"
DIRECTORY_TAG = "http-message-signatures-directory"
LABEL = "sig1"
TTL_S = 60                    # Cloudflare: "A minute is often sufficient"; the draft: no more than 24 h
DIRECTORY_TTL_S = 365 * 86400  # the static directory signature; rebuild the site yearly and on every key change
COMPONENTS = ("@authority", "signature-agent")
CHECK_URL = "https://crawltest.com/cdn-cgi/web-bot-auth"   # Cloudflare's test endpoint (Web Bot Auth reference)


def enabled() -> bool:
    return os.environ.get("ATLAS_WEB_BOT_AUTH", "").strip().lower() in ("1", "on", "true", "yes")


def key_path() -> str:
    return os.path.expanduser(os.environ.get("ATLAS_WBA_KEY") or KEY_PATH)


def agent_url() -> str:
    """ATLAS_WBA_AGENT, or DEFAULT_AGENT when unset (`off` gives None: no agent, so signing on raises)."""
    a = (os.environ.get("ATLAS_WBA_AGENT") or DEFAULT_AGENT).strip().rstrip("/")
    return None if a.lower() == "off" else a


def form() -> str:
    f = (os.environ.get("ATLAS_WBA_FORM") or "string").strip().lower()
    if f not in ("string", "dictionary"):
        raise ValueError(f"ATLAS_WBA_FORM must be string or dictionary, not {f!r}")
    return f


# ---- encoding helpers ---------------------------------------------------------------------------------------------

def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def sf_string(s: str) -> str:
    """An RFC 8941 sf-string: printable ASCII only, with \\ and " escaped."""
    if any(not (0x20 <= ord(c) <= 0x7E) for c in s):
        raise ValueError(f"not printable ASCII: {s!r}")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def check_agent(agent: str) -> str:
    """ATLAS_WBA_AGENT is an origin (`https://bot.example.com`): the bot page is its root, the key directory at
    DIRECTORY_PATH under it."""
    p = urlsplit(agent)
    if p.scheme != "https" or not p.hostname or p.path not in ("", "/") or p.query or p.fragment or p.username:
        raise ValueError(f"the agent must be a bare https:// origin such as https://bot.example.com, not {agent!r}")
    sf_string(agent)
    return agent.rstrip("/")


def directory_url(agent: str) -> str:
    """The Signature-Agent value: the key directory's full URL. draft-ietf-webbotauth-httpsig-protocol-01 5.5: a
    verifier "fetches that URL directly and interprets the response as a JWK Set"; Cloudflare's docs say the header
    "points to your key directory". The full URL satisfies both readings (the bare origin would serve the HTML page)."""
    return check_agent(agent) + DIRECTORY_PATH


def authority(url) -> str:
    """RFC 9421 2.2.3: the target host as the request's Host header carries it: lower case, the A-label httpx sends
    (the same IDNA as the request itself), a trailing dot kept, IPv6 in brackets, the port only when not the default."""
    from dealfinder.livefetch import httpx
    u = url if isinstance(url, httpx.URL) else httpx.URL(str(url))
    host = u.raw_host.decode("ascii").lower()
    if ":" in host:
        host = f"[{host}]"
    if u.port is not None:          # httpx gives None for the scheme's default port
        host = f"{host}:{u.port}"
    return host


def authority_of_host_header(value: str, scheme: str = "https") -> str:
    """The same value read from a Host header (what the server will see): lower case, the default port dropped."""
    v = value.strip().lower()
    default = {"https": "443", "http": "80"}.get(scheme)
    if default and v.endswith(":" + default) and not v.endswith("]"):
        v = v[: -len(default) - 1]
    return v


# ---- keys ---------------------------------------------------------------------------------------------------------

def _crypto():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as e:  # (cryptography comes into .venv with mcp/anthropic; say so plainly if it ever does not)
        raise RuntimeError("Web Bot Auth needs the 'cryptography' package in this Python") from e
    return serialization, ed25519


def generate_key(path: str | None = None, overwrite: bool = False) -> str:
    """A fresh Ed25519 key as unencrypted PKCS#8 PEM at path (default key_path()), mode 0600, never inside the repo."""
    serialization, ed25519 = _crypto()
    path = os.path.abspath(os.path.expanduser(path or key_path()))
    if os.path.islink(path):
        raise ValueError(f"refusing to write a private key through a symlink ({path})")
    if os.path.lexists(path) and not overwrite:
        raise FileExistsError(f"{path} exists; pass --overwrite to replace it (old signatures stop verifying)")
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    refuse_in_checkout(parent)
    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    tmp = os.path.join(parent, f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        if overwrite:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)       # fails if something appeared at path meanwhile (never follows a link there)
            os.unlink(tmp)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    return path


def refuse_in_checkout(folder: str) -> None:
    """Raise when folder (symlinks resolved, case-insensitive file systems included) is this repository or inside
    any git checkout (a folder with .git in it, or under one): a private key must never be committable."""
    real = os.path.realpath(folder)
    d = real
    while True:
        if os.path.exists(os.path.join(d, ".git")) or (os.path.exists(REPO) and os.path.samefile(d, REPO)):
            raise ValueError(f"refusing to write a private key inside a git checkout ({real})")
        up = os.path.dirname(d)
        if up == d:
            return
        d = up


def load_key(path: str | None = None):
    serialization, ed25519 = _crypto()
    with open(os.path.expanduser(path or key_path()), "rb") as f:
        k = serialization.load_pem_private_key(f.read(), password=None)
    if not isinstance(k, ed25519.Ed25519PrivateKey):
        raise ValueError("the Web Bot Auth key must be Ed25519")
    return k


def load_public_pem(pem: bytes):
    serialization, _ = _crypto()
    return serialization.load_pem_public_key(pem)


def _raw_public(pub) -> bytes:
    serialization, _ = _crypto()
    if hasattr(pub, "public_key"):
        pub = pub.public_key()
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_jwk(pub) -> dict:
    return {"kty": "OKP", "crv": "Ed25519", "x": b64url(_raw_public(pub))}


def thumbprint(pub) -> str:
    """RFC 7638 / RFC 8037 A.3 JWK SHA-256 thumbprint, base64url: the keyid Cloudflare expects."""
    j = public_jwk(pub)
    canon = json.dumps({"crv": j["crv"], "kty": j["kty"], "x": j["x"]}, separators=(",", ":"), sort_keys=True)
    return b64url(hashlib.sha256(canon.encode("ascii")).digest())


# ---- signature base (RFC 9421 2.5) --------------------------------------------------------------------------------

def _params(created: int, keyid: str, expires: int, nonce: str | None, tag: str, alg: bool = True) -> str:
    out = f";created={created};keyid={sf_string(keyid)}"
    if alg:
        out += ';alg="ed25519"'
    out += f";expires={expires}"
    if nonce is not None:
        out += f";nonce={sf_string(nonce)}"
    return out + f";tag={sf_string(tag)}"


def signature_base(lines: list[tuple[str, str]], sig_params: str) -> bytes:
    """lines: (serialized component identifier, value); sig_params: the Signature-Input member value."""
    out = [f"{ident}: {value}" for ident, value in lines]
    out.append(f'"@signature-params": {sig_params}')
    return "\n".join(out).encode("ascii")  # RFC 9421: a base with non-ASCII cannot be signed


def _component_value(name: str, method: str, url: str, agent_value: str) -> str:
    p = urlsplit(str(url))
    if name == "@authority":
        return authority(url)
    if name == "@method":
        return method.upper()
    if name == "@path":
        return p.path or "/"
    if name == "@target-uri":
        return str(url)
    if name == "signature-agent":
        return agent_value
    raise ValueError(f"component {name!r} is not supported here")


def sign_request(url: str, key, agent: str, method: str = "GET", now: float | None = None, label: str = LABEL,
                 form_: str = "string", nonce: str | None = None, ttl_s: int = TTL_S,
                 components: tuple[str, ...] = COMPONENTS, created: int | None = None,
                 expires: int | None = None, keyid: str | None = None, host: str | None = None) -> dict:
    """The three headers that sign one request: Signature-Agent, Signature-Input, Signature. agent is the exact
    Signature-Agent URL (the hook passes directory_url(origin)); host overrides @authority (the hook passes the Host
    header actually sent)."""
    if urlsplit(agent).scheme != "https":
        raise ValueError(f"Signature-Agent must be an https:// URL, not {agent!r}")
    created = int(now if now is not None else time.time()) if created is None else created
    expires = created + ttl_s if expires is None else expires
    nonce = base64.b64encode(secrets.token_bytes(64)).decode("ascii") if nonce is None else nonce
    keyid = keyid or thumbprint(key)
    agent_value = sf_string(agent)
    if form_ == "dictionary":
        agent_header = f"{label}={agent_value}"
        ident = {"signature-agent": f'"signature-agent";key={sf_string(label)}'}
    elif form_ == "string":
        agent_header = agent_value
        ident = {}
    else:
        raise ValueError(f"form must be string or dictionary, not {form_!r}")
    idents = [ident.get(c, sf_string(c)) for c in components]
    sig_params = "(" + " ".join(idents) + ")" + _params(created, keyid, expires, nonce, TAG)
    base = signature_base([(i, host if (c == "@authority" and host) else _component_value(c, method, url, agent_value))
                           for i, c in zip(idents, components)], sig_params)
    sig = key.sign(base)
    return {"Signature-Agent": agent_header,
            "Signature-Input": f"{label}={sig_params}",
            "Signature": f"{label}=:{base64.b64encode(sig).decode('ascii')}:"}


# ---- a small reference verifier (tests; checking our own output) --------------------------------------------------

def _parse_sf_string(s: str, i: int) -> tuple[str, int]:
    assert s[i] == '"'
    i += 1
    out = []
    while s[i] != '"':
        if s[i] == "\\":
            i += 1
        out.append(s[i])
        i += 1
    return "".join(out), i + 1


def _parse_bare(s: str, i: int, stop: str = ";,() \t") -> tuple[str, int]:
    j = i
    while j < len(s) and s[j] not in stop:
        j += 1
    return s[i:j], j


def _parse_params(s: str, i: int) -> tuple[list[tuple[str, object]], int]:
    params = []
    while i < len(s) and s[i] == ";":
        i += 1
        while s[i] == " ":
            i += 1
        k, i = _parse_bare(s, i, ";,() \t=")
        if i < len(s) and s[i] == "=":
            i += 1
            if s[i] == '"':
                v, i = _parse_sf_string(s, i)
            else:
                raw, i = _parse_bare(s, i)
                v = int(raw) if raw.lstrip("-").isdigit() else raw
        else:
            v = True
        params.append((k, v))
    return params, i


def dict_member(header: str, label: str) -> str | None:
    """The raw value of `label=` in a structured-field Dictionary header (top-level commas only)."""
    depth, quoted, start, parts = 0, False, 0, []
    for j, c in enumerate(header):
        if quoted:
            if c == "\\":
                continue
            if c == '"' and header[j - 1] != "\\":
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(header[start:j])
            start = j + 1
    parts.append(header[start:])
    for p in parts:
        p = p.strip()
        if p.startswith(label + "="):
            return p[len(label) + 1:]
    return None


def parse_signature_input(member: str) -> tuple[list[tuple[str, list]], list[tuple[str, object]]]:
    """`("@authority" "signature-agent";key="sig1");created=..` -> ([(name, item params)], signature params)."""
    assert member[0] == "("
    i, items = 1, []
    while member[i] != ")":
        if member[i] == " ":
            i += 1
            continue
        name, i = _parse_sf_string(member, i)
        p, i = _parse_params(member, i)
        items.append((name, p))
    params, _ = _parse_params(member, i + 1)
    return items, params


def verify_request(url: str, headers: dict, pub, method: str = "GET", label: str = LABEL,
                   now: float | None = None, check_time: bool = True) -> bool:
    """Rebuild the signature base from the request and check the Ed25519 signature (and tag, created, expires)."""
    h = {k.lower(): v for k, v in headers.items()}
    member = dict_member(h["signature-input"], label)
    sig_member = dict_member(h["signature"], label)
    if member is None or sig_member is None:
        return False
    items, params = parse_signature_input(member)
    pd = dict(params)
    if pd.get("tag") != TAG:
        return False
    if check_time:
        t = time.time() if now is None else now
        if int(pd.get("created", 0)) > t + 5 or ("expires" in pd and int(pd["expires"]) < t):
            return False
    lines = []
    for name, ip in items:
        ident = sf_string(name) + "".join(f";{k}" if v is True else f";{k}={sf_string(v) if isinstance(v, str) else v}"
                                         for k, v in ip)
        if name == "signature-agent":
            raw = h.get("signature-agent")
            if raw is None:
                return False
            key = dict(ip).get("key")
            value = dict_member(raw, key) if key else raw.strip()
            if value is None:
                return False
        else:
            value = _component_value(name, method, url, "")
        lines.append((ident, value))
    base = signature_base(lines, member)
    sig = base64.b64decode(sig_member.strip().strip(":"))
    try:
        pub.verify(sig, base)
        return True
    except Exception:
        return False


# ---- the key directory --------------------------------------------------------------------------------------------

def directory_body(keys) -> bytes:
    """The JWKS served at DIRECTORY_PATH: public parts only (never `d`), compact, no trailing newline."""
    out = []
    for k in keys:
        j = public_jwk(k)
        out.append({"kty": j["kty"], "crv": j["crv"], "kid": thumbprint(k), "x": j["x"], "use": "sig"})
    return json.dumps({"keys": out}, separators=(",", ":")).encode("ascii")


def content_digest(body: bytes) -> str:
    return "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode("ascii") + ":"


def sign_directory(body: bytes, host: str, key, created: int, expires: int, label: str = "binding",
                   digest: bool = True) -> dict:
    """The response headers that prove we hold the key the directory publishes (draft Appendix B / E.2.3; Cloudflare
    step 2). digest=False gives Cloudflare's documented example shape (@authority;req only)."""
    keyid = thumbprint(key)
    idents = ['"@authority";req'] + (['"content-digest"'] if digest else [])
    sig_params = "(" + " ".join(idents) + ")" + (f";created={created};expires={expires};keyid={sf_string(keyid)}"
                                                 f";tag={sf_string(DIRECTORY_TAG)}")
    lines = [('"@authority";req', host.lower())]
    cd = content_digest(body)
    if digest:
        lines.append(('"content-digest"', cd))
    sig = key.sign(signature_base(lines, sig_params))
    out = {"Content-Type": DIRECTORY_TYPE}
    if digest:
        out["Content-Digest"] = cd
    out["Signature-Input"] = f"{label}={sig_params}"
    out["Signature"] = f"{label}=:{base64.b64encode(sig).decode('ascii')}:"
    out["Cache-Control"] = "max-age=86400"
    return out


def bot_page_url(agent: str | None = None) -> str:
    return check_agent(agent or agent_url() or "") + BOT_PAGE_PATH


def user_agent(words: str) -> str:
    """The label `words` ("name/version (what it is)") with the bot page's address inside its brackets. The one place a
    crawler or data-client User-Agent is built (livefetch.UA, thirdparty.APP_UA). ATLAS_WBA_AGENT=off turns signing
    off, not our identity: the page stays at DEFAULT_AGENT."""
    return f"{words.removesuffix(')')}; +{bot_page_url(agent_url() or DEFAULT_AGENT)})"


def training_words() -> str:
    """What the bot page says about training on page text: the dated note that the page used to promise otherwise, and what
    is true now (policy.TRAINING_TEXT_FROM; empty = we do not train on pages)."""
    from . import policy
    start = policy.TRAINING_TEXT_FROM
    now = (f"From {start} we may train small AI models of our own on copies of pages first read on or after that day." if start else
           "We are not training on your pages now; if that changes, we will say so here first.")
    return f"""<p>{policy.CORRECTION_DATE}: This page used to say that we do not use your pages to train AI models. On 2026-12-21 and 22
we trained a small test model, in two main runs and short trials on our own computer, with text from a set of about 6,500 pages.
We never used it in the service. {now}</p>"""


def refusal_words(ladder=None, short: bool = False) -> str:
    """What the bot page says we do after a refusal, from the ladder the crawler climbs (livefetch.LADDER_S): the page
    cannot promise "for good" once the code asks again."""
    from dealfinder import livefetch
    ladder = livefetch.LADDER_S if ladder is None else ladder
    span = lambda s: f"{s / 3600:g} hours" if s <= 72 * 3600 else f"{s / 86400:g} days"  # noqa: E731
    steps = [span(s) for s in ladder if s is not None]
    if short:
        return ", ".join(steps) + (", then never again" if ladder[-1] is None else ", then once in that time")
    words = "for " + ", then after another refusal for ".join(steps)
    return words + ("; after one more, for good (we do not ask again)" if ladder[-1] is None else
                    f"; after that we ask once every {steps[-1]}")


def static_headers() -> str:
    """The `_headers` rules of the files served without site/worker.js (site/wrangler.jsonc). Shared values: site/headers.json."""
    with open(os.path.join(REPO, "site", "headers.json"), encoding="utf-8") as f:
        h = json.load(f)
    csp = "Content-Security-Policy"
    catalog, ai_catalog = "/.well-known/api-catalog", "/.well-known/ai-catalog.json"
    rules = [("/*", {**h["security"], csp: h["csp"]}),
             ("/*.txt", {"Content-Type": "text/plain; charset=utf-8"}),
             # the discovery files' media types (dealfinder/devsite.py api_catalog, ai_catalog); RFC 9727 asks for the Link
             (catalog, {"Content-Type": 'application/linkset+json; profile="https://www.rfc-editor.org/info/rfc9727"', "Link": h["link"]}),
             (ai_catalog, {"Content-Type": "application/ai-catalog+json", "Link": h["link"]}),
             # a worker runs under the policy of its own script, not the page's: MapLibre's fetches the map tiles
             ("/assets/maplibre-gl-worker.mjs", {"! " + csp: None, csp: h["csp_map"]}),
             # the picture in our email signature: its address stays the same, so mail programs may keep it for 30 days
             ("/assets/logo-email.png", {"Cache-Control": "public, max-age=2592000"}),
             ("/favicon.ico", {"Cache-Control": "public, max-age=3600"}),
             # machine-readable documents any client may fetch from a browser
             *((p, {"Access-Control-Allow-Origin": "*"}) for p in
               ("/openapi.json", "/tools.json", "/llms.txt", "/llms-full.txt", DIRECTORY_PATH, catalog, ai_catalog))]
    return "".join(f"{path}\n" + "".join(f"  {k}\n" if v is None else f"  {k}: {v}\n" for k, v in hs.items()) for path, hs in rules)


def build_site(out_dir: str | None = None, agent: str | None = None, key=None, contact: str | None = None,
               now: float | None = None, digest: bool = True) -> dict:
    """Write the static site hosted at the agent origin (site/ deploys it to Cloudflare): the signed key directory, a
    `_headers` file (Workers static assets syntax) carrying its media type and signature and static_headers(), the bot
    information page at BOT_PAGE_PATH (bot.html: /bot answers 200) and the home page (index.html)."""
    out_dir = out_dir or SITE_DIR
    agent = check_agent(agent or agent_url() or "")
    key = key or load_key()
    host = authority(agent)
    created = int(now if now is not None else time.time())
    body = directory_body([key])
    hdrs = sign_directory(body, host, key, created, created + DIRECTORY_TTL_S, digest=digest)
    d = os.path.join(out_dir, ".well-known")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(out_dir, DIRECTORY_PATH.lstrip("/")), "wb") as f:
        f.write(body)
    with open(os.path.join(out_dir, "_headers"), "w") as f:
        f.write(DIRECTORY_PATH + "\n" + "".join(f"  {k}: {v}\n" for k, v in hdrs.items()) + static_headers())
    with open(out_dir.rstrip("/") + ".directory-headers.txt", "w") as f:   # beside the folder: not deployed
        f.write("".join(f"{k}: {v}\n" for k, v in hdrs.items()))
    from . import legaltext
    from dealfinder.livefetch import UA as ua       # the page shows the label the code sends, never a copy
    contact = contact or os.environ.get("ATLAS_CONTACT") or DEFAULT_CONTACT
    with open(PAGE_TEMPLATE) as f:
        page = f.read()
    page = (page.replace("{{AGENT}}", agent).replace("{{UA}}", ua).replace("{{TOKEN}}", ua.split("/", 1)[0])
            .replace("{{TRAINING}}", training_words()).replace("{{FACTS}}", legaltext.added("bot")).replace("{{REFUSALS}}", refusal_words()).replace("{{REFUSALS_SHORT}}", refusal_words(short=True))
            .replace("{{KEYID}}", thumbprint(key)).replace("{{CONTACT}}", contact)
            .replace("{{DIRECTORY}}", directory_url(agent)))
    with open(os.path.join(out_dir, BOT_PAGE_PATH.strip("/") + ".html"), "w") as f:
        f.write(page)
    with open(HOME_TEMPLATE) as f:
        home = f.read()
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write(home.replace("{{BOT}}", BOT_PAGE_PATH))
    return {"dir": out_dir, "keyid": thumbprint(key), "expires": created + DIRECTORY_TTL_S,
            "contact_missing": "{{CONTACT}}" in page}


# ---- the switch, as livefetch.client() uses it --------------------------------------------------------------------

_SIGNER: dict = {}

# (2026-12-22, docs/DECISIONS.md "Signing on, with a stop") A scheduled job names a marker file (ATLAS_WBA_GUARD) and the
# usual share of refusing sites (ATLAS_WBA_USUAL); once the marker exists, every process of the run goes unsigned.
STOP_P = 0.001          # the chance of this many refusals at the usual rate (looked at after every refusal)
STOP_MIN = 5            # ... and never on fewer refusals: two in a row at the start of a run say nothing
_GUARD_LOCK = threading.Lock()
_ASKED: dict = {}       # site -> refused?: its first page answer to a signed request in this process


def signing() -> bool:
    """Is a request sent now signed? The switch is on and this run has not stopped signing."""
    g = os.environ.get("ATLAS_WBA_GUARD")
    return enabled() and not (g and os.path.exists(g))


def worse(asked: int, refused: int, usual: float) -> bool:
    """Is `refused` of `asked` clearly more than the usual share? One-sided binomial test at STOP_P."""
    if refused < STOP_MIN or refused <= asked * usual:
        return False
    lg = math.lgamma
    return sum(math.exp(lg(asked + 1) - lg(i + 1) - lg(asked - i + 1) + i * math.log(usual) +
                        (asked - i) * math.log1p(-usual)) for i in range(refused, asked + 1)) < STOP_P


def note_answer(url: str, refused: bool) -> None:
    """Count a site's first answer to a signed page request; stop signing for the run when too many refuse. Sites
    that refused us before do not count."""
    from . import livefetch as lf
    g, site = os.environ.get("ATLAS_WBA_GUARD"), lf.site_of(url)
    if not g or site in _ASKED or lf.ladder_get(site):
        return
    with _GUARD_LOCK:
        _ASKED[site] = refused
        if not refused or os.path.exists(g):
            return
        n, r, usual = len(_ASKED), sum(_ASKED.values()), float(os.environ.get("ATLAS_WBA_USUAL") or 0.01)
        if worse(n, r, usual):
            why = f"SIGNING OFF for the rest of this run: {r} of {n} sites refused signed requests, usual {usual:.1%}"
            print("  !! " + why, file=sys.stderr, flush=True)
            with open(g, "w", encoding="utf-8") as f:
                f.write(why + "\n")


def signer():
    """None when the switch is off; else a function (url, method="GET", host=None) -> the three signature headers for
    one request, for fetch paths that are not an httpx client (the headless render, atlas/render.py). Raises when on
    but not configured. The key is loaded once per process: after a key rotation, restart."""
    if not enabled():
        return None
    agent = agent_url()
    if not agent:
        raise RuntimeError("ATLAS_WEB_BOT_AUTH is on but ATLAS_WBA_AGENT (the key directory's https origin) is not set")
    sig_agent = directory_url(agent)
    f = form()
    path = key_path()
    if path not in _SIGNER:
        if not os.path.exists(path):
            raise RuntimeError(f"ATLAS_WEB_BOT_AUTH is on but there is no key at {path}: "
                               "run `python -m dealfinder.webbotauth keygen`")
        k = load_key(path)
        _SIGNER[path] = (k, thumbprint(k))
    k, kid = _SIGNER[path]

    def headers_for(url: str, method: str = "GET", host: str | None = None) -> dict:
        return sign_request(str(url), k, sig_agent, method=method, form_=f, keyid=kid, host=host or authority(url))

    return headers_for


def request_hook():
    """None when the switch is off; else an httpx async request hook that signs every request it sees (each redirect
    hop is its own request, so @authority is always the host actually asked, read from the Host header sent). Raises
    when on but not configured. Once the run stopped signing (signing()), requests go out unsigned, with the same
    User-Agent."""
    headers_for = signer()
    if headers_for is None:
        return None

    async def sign(request):
        for name in ("Signature", "Signature-Input", "Signature-Agent"):
            request.headers.pop(name, None)
        if not signing():
            return
        host = authority_of_host_header(request.headers.get("Host") or authority(request.url), request.url.scheme)
        request.headers.update(headers_for(str(request.url), request.method, host))

    return sign


async def count_answer(response) -> None:
    """httpx response hook beside request_hook: feeds note_answer. robots.txt, redirects and throttles say nothing."""
    st, h = response.status_code, response.headers
    vercel = "challenge" in h.get("x-vercel-mitigated", "")        # (answered 429, and no rate limit)
    if response.request.url.path == "/robots.txt" or 300 <= st < 400 or st == 429 and not vercel:
        return
    if "Signature" not in response.request.headers:
        return
    refused = st in (401, 403, 451) or "challenge" in h.get("cf-mitigated", "") or "sg-captcha" in h or vercel
    note_answer(str(response.request.url), refused)


# ---- CLI ----------------------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m dealfinder.webbotauth", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("keygen", help="generate the Ed25519 signing key (outside the repo)")
    g.add_argument("--key", default=None)
    g.add_argument("--overwrite", action="store_true")
    s = sub.add_parser("show", help="print the key's thumbprint (keyid) and public JWK")
    s.add_argument("--key", default=None)
    b = sub.add_parser("site", help="build the static key directory + bot page for hosting")
    b.add_argument("--agent", default=None, help="https origin that will host it (default ATLAS_WBA_AGENT)")
    b.add_argument("--out", default=None, help=f"output folder (default {SITE_DIR})")
    b.add_argument("--key", default=None)
    b.add_argument("--no-digest", action="store_true", help="sign the directory over @authority;req only")
    b.add_argument("--created", type=int, default=None,
                   help="the directory signature's created time (unix seconds); pass the live one to rebuild the "
                        "same signature byte for byte (Ed25519 is deterministic), e.g. when only other pages change")
    t = sub.add_parser("sign", help="print the headers a request to URL would carry (no network)")
    t.add_argument("url")
    t.add_argument("--agent", default=None)
    t.add_argument("--key", default=None)
    c = sub.add_parser("check", help="send one signed GET to Cloudflare's test endpoint (401 = well-formed, key "
                                     "not registered; 200 = verified; 400 = malformed)")
    c.add_argument("--agent", default=None)
    c.add_argument("--key", default=None)
    c.add_argument("--url", default=CHECK_URL)
    a = ap.parse_args(argv)
    if a.cmd == "keygen":
        p = generate_key(a.key, overwrite=a.overwrite)
        print(f"wrote {p}\nkeyid {thumbprint(load_key(p))}")
    elif a.cmd == "show":
        k = load_key(a.key)
        print(json.dumps({"keyid": thumbprint(k), "jwk": public_jwk(k)}, indent=2))
    elif a.cmd == "site":
        r = build_site(a.out, a.agent, load_key(a.key), digest=not a.no_digest, now=a.created)
        print(f"wrote {r['dir']} (keyid {r['keyid']}, directory signature expires "
              f"{time.strftime('%Y-%m-%d', time.gmtime(r['expires']))})")
        if r["contact_missing"]:
            print("note: the bot page still says {{CONTACT}}: set ATLAS_CONTACT and rebuild", file=sys.stderr)
    elif a.cmd == "sign":
        agent = a.agent or agent_url()
        if not agent:
            print("pass --agent or set ATLAS_WBA_AGENT", file=sys.stderr)
            return 2
        for k, v in sign_request(a.url, load_key(a.key), directory_url(agent), form_=form()).items():
            print(f"{k}: {v}")
    elif a.cmd == "check":
        import asyncio
        agent = a.agent or agent_url()
        if not agent:
            print("pass --agent or set ATLAS_WBA_AGENT", file=sys.stderr)
            return 2
        os.environ.update(ATLAS_WEB_BOT_AUTH="1", ATLAS_WBA_AGENT=agent)
        if a.key:
            os.environ["ATLAS_WBA_KEY"] = a.key
        from dealfinder import livefetch

        async def go():
            async with livefetch.client(timeout=20) as cl:
                if a.url != CHECK_URL:               # a site: by the one fetch path, with its opt-outs, rests, robots.txt and pace
                    from dealfinder.atlas import verify
                    p = await verify._get(cl, livefetch, a.url, time.monotonic() + 20, cache=False)
                    return p.status, p.error or p.text[:200]
                r = await cl.get(a.url)
                return r.status_code, r.text[:200]
        try:
            st, text = asyncio.run(go())
        except Exception as e:  # a network failure is not a verdict on the signature
            print(f"could not reach {a.url}: {type(e).__name__}: {e}", file=sys.stderr)
            return 3
        print(st, text)
        return 0 if st in (200, 401) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
