// dealsapi.dev front: http -> https and www -> apex (301), then the static assets (data/bot-site, built by
// `python -m dealfinder.devsite build`). The key directory's media type and signature headers come from the
// built _headers file; they are set here as well in case the assets binding does not apply _headers to a response
// a Worker returns. Security headers are set here on every response (audit 2026-12-15, L2): no page runs script
// except the home page and the city pages with a map, which get their own CSP below.
import DIRECTORY_HEADERS from "../data/bot-site.directory-headers.json";

const APEX = "dealsapi.dev";
const DIRECTORY_PATH = "/.well-known/http-message-signatures-directory";

// Our own pages: one stylesheet and two fonts from this origin, no script at all (JSON-LD blocks are data, not script).
const CSP = "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; " +
  "frame-ancestors 'none'; upgrade-insecure-requests";
// The bot page (/bot) has an inline <style>.
const CSP_BOT = CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'");
// The city pages with a map (dealfinder/citypages.py MAPS) run our own module (/assets/map.js) and the self-hosted MapLibre
// GL JS with its module worker, all from this origin; map style, tiles, sprites and glyphs from OpenFreeMap only.
// No inline script, no eval. The visitor's position stays in the page (geolocation is allowed for these pages only).
const TILES = "https://tiles.openfreemap.org";
const CSP_MAP = "default-src 'none'; script-src 'self'; worker-src 'self'; style-src 'self'; font-src 'self'; " +
  `img-src 'self' data: blob: ${TILES}; connect-src 'self' ${TILES}; base-uri 'none'; form-action 'none'; ` +
  "frame-ancestors 'none'; upgrade-insecure-requests";
// The home page has the map and /app's search (dealfinder/near.py): the map's policy, plus requests and the plain form
// to our own API, nowhere else.
const API = "https://api.dealsapi.dev";
const CSP_HOME = CSP_MAP.replace("connect-src 'self'", `connect-src 'self' ${API}`).replace("form-action 'none'", `form-action ${API}`);
const HOME = new Set(["/", "/index", "/index.html"]);
const MAP_PATHS = new Set(["/nyc", "/ca/san-francisco", "/ca/san-diego", "/ma/boston"].flatMap((p) => [p, p + "/", p + ".html"]));
// A dedicated worker runs under the CSP of its own script's response, not the page's: MapLibre's worker fetches the
// tiles, so its script gets the map's policy too.
const MAP_WORKER = "/assets/maplibre-gl-worker.mjs";
const SECURITY = {
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
  "Cross-Origin-Opener-Policy": "same-origin",
};
// Machine-readable documents any client may fetch from a browser.
const OPEN = new Set(["/openapi.json", "/tools.json", "/llms.txt", "/llms-full.txt", DIRECTORY_PATH]);

// A topic or neighborhood page is built only while it has enough deals. When it is gone, its links lead to the page above
// it (/nyc or the city's page) for now: 302, since the page can come back.
const LOCAL_PAGE = /^(\/nyc|\/[a-z]{2}\/[a-z0-9-]+)\/[a-z0-9-]+\/?$/;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== APEX || url.protocol !== "https:") {
      url.hostname = APEX;
      url.protocol = "https:";
      url.port = "";
      return Response.redirect(url.toString(), 301);
    }
    const res = await env.ASSETS.fetch(request);
    const above = res.status === 404 && LOCAL_PAGE.exec(url.pathname);
    if (above && (await env.ASSETS.fetch(new Request(url.origin + above[1]))).ok) return Response.redirect(url.origin + above[1], 302);
    const out = new Response(res.body, res);
    if (url.pathname === DIRECTORY_PATH && res.ok) {
      for (const [k, v] of Object.entries(DIRECTORY_HEADERS)) out.headers.set(k, v);
    }
    for (const [k, v] of Object.entries(SECURITY)) out.headers.set(k, v);
    const bot = url.pathname === "/bot" || url.pathname === "/bot.html";
    const home = HOME.has(url.pathname), mapped = home || MAP_PATHS.has(url.pathname);
    out.headers.set("Content-Security-Policy", bot ? CSP_BOT : home ? CSP_HOME : mapped || url.pathname === MAP_WORKER ? CSP_MAP : CSP);
    if (mapped) out.headers.set("Permissions-Policy", SECURITY["Permissions-Policy"].replace("geolocation=()", "geolocation=(self)"));
    // the picture in our email signature: its address stays the same, so mail programs may keep it for 30 days
    if (url.pathname === "/assets/logo-email.png" && res.ok) out.headers.set("Cache-Control", "public, max-age=2592000");
    if (OPEN.has(url.pathname)) out.headers.set("Access-Control-Allow-Origin", "*");
    const ct = out.headers.get("Content-Type") || "";
    if (/^text\/(plain|html|css)$|^application\/(json|xml)$/.test(ct)) out.headers.set("Content-Type", ct + "; charset=utf-8");
    return out;
  },
};
