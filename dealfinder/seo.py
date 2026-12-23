"""Search and AI-search plumbing for dealsapi.dev: honest sitemap lastmod, IndexNow, the share image, the 404 page.

  .venv/bin/python -m dealfinder.seo indexnow [--dry-run]   # after a deploy: tell IndexNow engines what changed
  .venv/bin/python -m dealfinder.seo og-image                # re-render site/brand/og.png from og.svg (Chrome)

devsite.write_pages calls `Tracker` while it writes the site:

- **lastmod.** Each page's `<main>` body is hashed with the build's own timestamps taken out (the build time, the
  "as of" `<time>` element, the FAQ's "It was built ..." line). A page whose hash is unchanged keeps the lastmod it
  had; a changed or new page gets the build day. So /terms keeps its date until its text changes, while a "today"
  page (/nyc) changes every day because its content does. Google: lastmod is used "if it's consistently and
  verifiably accurate" (docs/GROWTH-SEO-GEO.md, sources).
- **IndexNow.** URLs whose hash changed (and pages that left the site) are queued in the state file; `indexnow`,
  run by ops/site-deploy.sh after a successful deploy, posts them to the shared endpoint api.indexnow.org, which
  passes them to every participating engine (Bing, Yandex, Seznam, Naver, Yep; Google does not take part). The key
  is generated once and served at /<key>.txt; it is not a secret (anyone can read it there) and needs no account.
- **Article JSON-LD** gets dateModified (the page's lastmod), author, publisher and image.

The state lives beside the output folder (data/bot-site.seo.json, gitignored), like the key directory's headers. Lose
it and the next build dates every page that day and queues every URL once: harmless. No request, demand or usage
data is read; only our own built pages.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

SITE = "https://dealsapi.dev"
HOST = "dealsapi.dev"
ORG = "Creosote LLC"        # devsite.ORG (not imported: devsite imports this module)
BRAND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "site", "brand")
OG_PATH = "/og.png"
OG_W, OG_H = 1200, 630
OG_ALT = "Deals API: restaurant and bar deals near you, food first. Free API and MCP server for AI agents"
INDEXNOW = "https://api.indexnow.org/indexnow"
INDEXNOW_MAX = 10_000             # URLs per request (IndexNow protocol)
UA = "dealsapi-devsite-build/1 (+https://dealsapi.dev/)"
ARTICLE_TYPES = {"Article", "TechArticle", "NewsArticle", "BlogPosting"}

_TIME = re.compile(r"<time\b[^>]*>.*?</time>", re.S)
_BUILT = re.compile(r"It was built [^.]*? New York time")
_KEY = re.compile(r"^[a-zA-Z0-9-]{8,128}$")


def og_meta() -> str:
    """Open Graph image and the large X/Twitter card (X falls back to og:title / og:description / og:image)."""
    return (f'<meta property="og:locale" content="en_US">\n'
            f'<meta property="og:image" content="{SITE}{OG_PATH}">\n'
            f'<meta property="og:image:type" content="image/png">\n'
            f'<meta property="og:image:width" content="{OG_W}">\n'
            f'<meta property="og:image:height" content="{OG_H}">\n'
            f'<meta property="og:image:alt" content="{OG_ALT}">\n'
            f'<meta name="twitter:card" content="summary_large_image">')


def not_found(page: str) -> str:
    """The 404 page: no canonical or og:url (it has no address of its own) and noindex, so a mistyped URL that
    answers with it is never indexed as a page."""
    page = re.sub(r'<link rel="canonical" href="[^"]*">\n?', "", page)
    page = re.sub(r'<meta property="og:url" content="[^"]*">\n?', "", page)
    return page.replace('<meta name="description"', '<meta name="robots" content="noindex">\n<meta name="description"', 1)


def normalise(body: str, volatile: list[str] | tuple = ()) -> str:
    """The page body without what changes on every build even when the content does not."""
    body = _BUILT.sub("", _TIME.sub("", body))
    for v in sorted({v for v in volatile if v}, key=len, reverse=True):
        body = body.replace(v, "")
    return body


def digest(body: str, volatile=()) -> str:
    return hashlib.sha256(normalise(body, volatile).encode()).hexdigest()


def state_path(out_dir: str) -> str:
    return out_dir.rstrip("/") + ".seo.json"


def load_state(out_dir: str) -> dict:
    try:
        with open(state_path(out_dir)) as f:
            st = json.load(f)
    except (FileNotFoundError, ValueError):
        st = {}
    if not _KEY.match(str(st.get("key") or "")):
        st["key"] = secrets.token_hex(16)
    st.setdefault("pages", {})
    st.setdefault("pending", [])
    return st


def save_state(out_dir: str, st: dict) -> None:
    p = state_path(out_dir)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def _file_of(path: str) -> str:
    return "index.html" if path == "/" else path.lstrip("/") + ".html"


def _main_of(page: str) -> str:
    m = re.search(r"<main>\n?(.*)\n?</main>", page, re.S)
    return m.group(1) if m else page


class Tracker:
    """One build's lastmod bookkeeping: `stamp` for the pages devsite renders itself (before layout, so Article
    JSON-LD can carry dateModified); `finish` reads every other written page back, saves the state, writes the
    IndexNow key file and the share image, and returns {path: lastmod} for the sitemap."""

    def __init__(self, out_dir: str, day: str, volatile=()):
        self.out_dir, self.day, self.volatile = out_dir, day, list(volatile)
        self.st = load_state(out_dir)
        self.prev = dict(self.st["pages"])
        self.now: dict = {}

    def day_of(self, path: str, body: str) -> str:
        if path in self.now:
            return self.now[path]["lastmod"]
        h = digest(body, self.volatile)
        old = self.prev.get(path) or {}
        lm = old.get("lastmod") if old.get("hash") == h and old.get("lastmod") else self.day
        self.now[path] = {"hash": h, "lastmod": lm}
        return lm

    def stamp(self, path: str, body: str, ld: list | None) -> list | None:
        lm = self.day_of(path, body)
        if not ld:
            return ld
        out = []
        for x in ld:
            if isinstance(x, dict) and x.get("@type") in ARTICLE_TYPES:
                x = {**x, "dateModified": lm, "image": SITE + OG_PATH,
                     "author": {"@type": "Organization", "name": "Deals API", "url": SITE + "/"},
                     "publisher": {"@type": "Organization", "@id": SITE + "/#org", "name": ORG, "url": SITE + "/",
                                   "logo": SITE + "/icon-512.png"},
                     "mainEntityOfPage": x.get("url")}
                x = {k: v for k, v in x.items() if v is not None}
            out.append(x)
        return out

    def finish(self, paths: list[str], put) -> dict:
        for p in paths:
            if p in self.now:
                continue
            f = os.path.join(self.out_dir, _file_of(p))
            if os.path.exists(f):
                with open(f, encoding="utf-8") as fh:
                    self.day_of(p, _main_of(fh.read()))
            else:                                    # not written by this build (/bot comes from webbotauth)
                old = self.prev.get(p) or {}
                self.now[p] = {"hash": "", "lastmod": old.get("lastmod") if old.get("hash") == "" else self.day}
        changed = [p for p in paths if self.now[p]["hash"] != (self.prev.get(p) or {}).get("hash")]
        gone = [p for p in self.prev if p not in self.now]           # IndexNow also takes removed URLs
        pend = list(dict.fromkeys(self.st["pending"] + [SITE + p for p in changed + gone]))
        self.st.update(pages={p: self.now[p] for p in paths}, pending=pend[-INDEXNOW_MAX:])
        save_state(self.out_dir, self.st)
        put(f"{self.st['key']}.txt", self.st["key"])
        with open(os.path.join(BRAND, "og.png"), "rb") as fh:
            put(OG_PATH.lstrip("/"), fh.read())
        return {p: self.now[p]["lastmod"] for p in paths}


# ---- IndexNow ping (after a deploy) ---------------------------------------------------------------------------------

def _http(url: str, data: bytes | None = None, timeout: float = 20) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"User-Agent": UA, **({"Content-Type": "application/json; charset=utf-8"}
                                                               if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https URLs
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def payload(st: dict) -> dict:
    return {"host": HOST, "key": st["key"], "keyLocation": f"{SITE}/{st['key']}.txt",
            "urlList": [u for u in st["pending"] if u.startswith(SITE + "/")][:INDEXNOW_MAX]}


def indexnow(out_dir: str, dry_run: bool = False, http=_http) -> dict:
    """Post the queued URLs. The key file must answer on the live site first (else the engines answer 403). On 200 or
    202 the queue is cleared; on anything else it is kept for the next deploy."""
    st = load_state(out_dir)
    body = payload(st)
    if not body["urlList"]:
        return {"sent": 0, "status": None, "note": "nothing changed"}
    if dry_run:
        return {"sent": 0, "status": None, "would_send": len(body["urlList"]), "payload": body}
    code, live = http(body["keyLocation"])
    if code != 200 or live.decode(errors="replace").strip() != st["key"]:
        return {"sent": 0, "status": code, "note": "key file not live yet; kept queued"}
    code, resp = http(INDEXNOW, json.dumps(body).encode())
    if code in (200, 202):
        st["pending"] = [u for u in st["pending"] if u not in set(body["urlList"])]
        save_state(out_dir, st)
    return {"sent": len(body["urlList"]) if code in (200, 202) else 0, "status": code,
            "note": resp.decode(errors="replace")[:200]}


# ---- the share image ------------------------------------------------------------------------------------------------

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def render_og(svg: str = os.path.join(BRAND, "og.svg"), png: str = os.path.join(BRAND, "og.png")) -> str:
    """Render og.svg to a 1200x630 PNG with headless Chrome (one-off; the PNG is committed, builds only copy it)."""
    with open(svg) as f:
        doc = f.read()
    fonts = os.path.join(os.path.dirname(BRAND), "assets", "fonts")
    face = "".join(f"@font-face{{font-family:Iosevka;font-weight:{w};src:url('file://{fonts}/{f}')}}"
                   for w, f in ((400, "iosevka-latin.woff2"), (700, "iosevka-latin-700.woff2")))
    with tempfile.TemporaryDirectory() as d:
        page = os.path.join(d, "og.html")
        with open(page, "w") as f:
            f.write(f"<!DOCTYPE html><html><style>{face}</style><body style='margin:0'>{doc}</body></html>")
        subprocess.run([os.environ.get("CHROME", CHROME), "--headless", "--disable-gpu", "--hide-scrollbars",
                        f"--window-size={OG_W},{OG_H}", f"--screenshot={png}", "file://" + page],
                       check=True, capture_output=True, timeout=60)
    return png


def main(argv: list[str] | None = None) -> int:
    import argparse
    from . import webbotauth
    ap = argparse.ArgumentParser(prog="python -m dealfinder.seo", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("indexnow", help="post the URLs changed since the last successful ping to IndexNow")
    i.add_argument("--out", default=webbotauth.SITE_DIR)
    i.add_argument("--dry-run", action="store_true")
    sub.add_parser("og-image", help="re-render site/brand/og.png from og.svg")
    a = ap.parse_args(argv)
    if a.cmd == "og-image":
        print(render_og())
        return 0
    r = indexnow(a.out, a.dry_run)
    r.pop("payload", None)
    print(json.dumps(r))
    return 0 if r.get("status") in (None, 200, 202) else 1


if __name__ == "__main__":
    sys.exit(main())
