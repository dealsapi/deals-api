"""Atlas consumer page: GET /app (docs/ATLAS.md "Consumer page").

One mobile-first page, no build step: this module serves the HTML shell and the files in atlas/static/
(app.css, app.js, theme.js) from our own origin. The page calls GET /v2/deals itself. serve.py gives /app a narrow CSP
(script-src 'self'; style-src 'self'; connect-src 'self') and allows geolocation for this route only; there is no
inline script, no inline style, no third-party origin and no cookie.

    register(mcp)   adds /app, /app/static/app.css, app.js, theme.js, icon.svg and logo.svg, and /favicon.ico

Everything the page shows comes from /v2/deals JSON and is written with textContent (never innerHTML); links are
limited to http(s) URLs in app.js. The only dynamic values in the HTML shell are the asset version hashes.

A card reads top down: the offer, then venue + how far (a walk time, or "about N mi/km away" beyond 1.5 km) + when
(with a countdown while it is on now; conditional deals read like later ones), badges (chain offer, code, the
server's `note`, gates), then how we know (the server's trust_label as written, last checked, source link, an
OpenStreetMap link) and a quiet "Why here?" that puts the ranking factors in words.

Sections, in order: the status box, `hint`, a `match` heading ("At <venue>" / "No deals known for <venue>"),
`deals`, `again` (deals this browser's person was shown before that are still on), `also`, `chains` (national chain
offers, in a collapsed <details>, opened when nothing local was checked), `alternatives` (the labelled closest
alternatives `say` names), `nearby_other` (an item ask: at most 3 other deals at places that serve the item, under
"Other deals at places that serve it", each with the server's label, never among the results), `menu_prices` (plain menu prices, under "Menu prices (not deals)", each with the server's label,
never among the results) and `farther` (one card). The answer comes from the store at once: the page never
polls (2026-11-24, no ask-time search). "Show more" fetches the response's `next` link (path + query on our own origin) one circle wider; a new
search or a reload starts from the best deals again (nothing shown is remembered between searches). `exhausted` shows the server's sentence and
"Start over". A failed request shows its status code and message with "Try again" (one automatic retry for 5xx);
an ambiguous typed place (400 ambiguous_place) becomes buttons, one per alternative.

The address bar always holds a link to the current search (/app?place=.. or ?lat=..&lon=.., plus q); "Copy link"
copies it. No position (blocked, unavailable, not https) is not an error: the page asks for a typed place instead.
"""
import hashlib
import html
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response

STATIC = Path(__file__).resolve().parent / "static"
LOGO = STATIC.parents[2] / "site" / "assets" / "logo.svg"      # the website's own header pin: one copy of it
FILES = {"app.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
         "theme.js": "text/javascript; charset=utf-8", "icon.svg": "image/svg+xml", "logo.svg": "image/svg+xml",
         "favicon.ico": "image/x-icon"}      # icon.svg at 32 and 48 pixels; dealsapi.dev serves the same file (devsite.py)
# "Order online" makes the ask a channel ask (find mode: app / online / pickup / delivery offers first); it combines
# with a typed craving ("order online" + "pizza")
CHIPS = [("", "Now"), ("breakfast", "Breakfast"), ("brunch", "Brunch"), ("lunch", "Lunch"), ("happy hour", "Happy hour"),
         ("dinner", "Dinner"), ("late night", "Late night"), ("order online", "Order online")]


# where app.js draws an answer; the home page of dealsapi.dev has the same block (dealfinder/near.py)
ANSWER = """  <div id="place-bar" class="place-bar" hidden>
    <p id="place-line" class="place-line"></p>
    <button type="button" id="share" class="link small">Copy link</button>
  </div>
  <input id="share-out" class="share-out" type="text" readonly hidden aria-label="Link to this search">
  <div id="status" class="status" role="status" aria-live="polite"></div>
  <p id="hint" class="hint-line" hidden></p>
  <h2 id="match-head" class="also-head match-head" hidden></h2>
  <ol id="results" class="results" aria-label="Deals" tabindex="-1"></ol>
  <h2 id="again-head" class="also-head" hidden>Still on · you have seen these</h2>
  <ol id="again" class="results also" aria-labelledby="again-head" hidden></ol>
  <h2 id="also-head" class="also-head" hidden>On now nearby</h2>
  <ol id="also" class="results also" aria-labelledby="also-head" hidden></ol>
  <details id="chains-box" class="chains" hidden>
    <summary id="chains-sum">Chain offers nearby</summary>
    <ol id="chains" class="results also" aria-labelledby="chains-sum"></ol>
  </details>
  <h2 id="places-head" class="also-head places-head" hidden>Places nearby with no deal known</h2>
  <ul id="places" class="places" aria-labelledby="places-head" hidden></ul>
  <h2 id="alts-head" class="also-head" hidden>Closest alternatives</h2>
  <ol id="alts" class="results also" aria-labelledby="alts-head" hidden></ol>
  <h2 id="other-head" class="also-head" hidden>Other deals at places that serve it</h2>
  <ol id="other" class="results also" aria-labelledby="other-head" hidden></ol>
  <h2 id="menu-head" class="also-head" hidden>Menu prices (not deals)</h2>
  <ol id="menu" class="results also" aria-labelledby="menu-head" hidden></ol>
  <h2 id="farther-head" class="also-head" hidden>Farther away</h2>
  <ol id="farther" class="results also farther" aria-labelledby="farther-head" hidden></ol>
  <h2 id="nearest-head" class="also-head" hidden>Nearest checked local deals</h2>
  <ol id="nearest" class="results also farther" aria-labelledby="nearest-head" hidden></ol>
  <p id="around" class="hint-line" hidden></p>
  <div id="more" class="more" hidden>
    <button type="button" id="different" class="btn">Show more</button>
    <button type="button" id="reset" class="link" hidden>Start over</button>
  </div>
"""


def _version(name: str) -> str:
    try:
        return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


def page_html() -> str:
    e = html.escape
    chips = "".join(
        f'<button type="button" class="chip" data-q="{e(q, quote=True)}" aria-pressed="{"true" if i == 0 else "false"}">'
        f"{e(label)}</button>" for i, (q, label) in enumerate(CHIPS))
    from .. import policy                     # AGPL-3.0 section 13 source link; empty until the repo is published
    source = (f' · <a href="{e(policy.SOURCE_URL, quote=True)}" rel="noopener">Source code</a>'
              if policy.SOURCE_URL else "")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Deals API: food and drink deals near you</title>
<meta name="description" content="The best food and drink deals near you right now: happy hours, breakfast and lunch specials, each with its source.">
<meta name="theme-color" content="#c4c7c9">
<meta name="robots" content="noindex">
<link rel="icon" href="/app/static/icon.svg?v={_version('icon.svg')}" type="image/svg+xml">
<link rel="stylesheet" href="/app/static/app.css?v={_version('app.css')}">
<script src="/app/static/theme.js?v={_version('theme.js')}"></script>
<script src="/app/static/app.js?v={_version('app.js')}" defer></script>
</head>
<body>
<a class="skip" href="#results">Skip to deals</a>
<header class="top">
  <p class="brand">Deals API</p>
  <h1>Deals near you, right now</h1>
  <p class="lede">Lunch and breakfast specials, weekly food nights, happy hours. What is on now within a short walk comes first,
     then how good the deal is. Type a US city, neighborhood or ZIP; answers come at once from the places we
     have already checked, and an area we have not checked yet says so.</p>
</header>
<main>
  <form id="where" class="where" novalidate>
    <button type="button" id="locate" class="btn primary">
      <svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18"><path fill="currentColor" d="M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7Zm0 9.5A2.5 2.5 0 1 1 12 6.5a2.5 2.5 0 0 1 0 5Z"/></svg>
      Use my location
    </button>
    <div class="or" aria-hidden="true">or</div>
    <div class="field">
      <label for="place">Neighborhood, city or ZIP</label>
      <div class="row">
        <input id="place" name="place" type="text" inputmode="text" autocomplete="off" autocapitalize="words"
               spellcheck="false" maxlength="120" placeholder="North Park, San Diego" enterkeyhint="search">
        <button type="submit" class="btn">Search</button>
      </div>
    </div>
  </form>

  <section class="filters" aria-label="What are you after?">
    <div class="chips" role="group" aria-label="When, or how to order">{chips}</div>
    <div class="field">
      <label for="q">Anything specific? <span class="hint">optional</span></label>
      <input id="q" name="q" type="text" autocomplete="off" maxlength="120" placeholder="tacos, $5 beer, thursday 5pm" enterkeyhint="search">
    </div>
  </section>

{ANSWER}</main>
<footer class="foot">
  <p>Each deal links to where we found it. "On the venue's site, checked" means we opened that page ourselves and found the
     deal on it. "Listed on the venue's site" means the venue's own site says so, but we could not machine-check the page.
     "Reported by" means another site says so. Chain offers are national and can vary by
     location. Deal text is third-party data.</p>
  <p>Your position is used only to find deals near it. Each search is logged without your IP address or any id: the
     time, the position rounded to about 1 km, the kind of thing asked for and how many deals were found. Your
     settings stay in this browser. <a href="https://dealsapi.dev/privacy" rel="noopener">Privacy</a>.</p>
  <p>Map data © <a href="https://www.openstreetmap.org/copyright" rel="noopener">OpenStreetMap contributors</a> (ODbL).
     Places data from Overture Maps Foundation (notices in the API docs).
     · <a href="/llms.txt">API</a>{source}</p>
</footer>
<noscript><p class="noscript">This page needs JavaScript. The same data is at <a href="/llms.txt">the API</a>.</p></noscript>
</body>
</html>
"""


async def page(request: Request):
    return HTMLResponse(page_html(), headers={"Cache-Control": "no-cache"})


async def static(request: Request):
    name = request.path_params.get("name", "favicon.ico")
    if name not in FILES:
        return PlainTextResponse("not found", status_code=404)
    try:
        body = (LOGO if name == "logo.svg" else STATIC / name).read_bytes()
    except OSError:
        return PlainTextResponse("not found", status_code=404)
    return Response(body, media_type=FILES[name], headers={"Cache-Control": "public, max-age=3600"})


def register(mcp) -> None:
    mcp.custom_route("/app", methods=["GET"])(page)
    mcp.custom_route("/app/static/{name}", methods=["GET"])(static)
    mcp.custom_route("/favicon.ico", methods=["GET"])(static)
