// dealsapi.dev front: http -> https and www -> apex (301), then the static assets (data/bot-site, built by
// `python -m dealfinder.devsite build`). The key directory's media type and signature headers come from the
// built _headers file; they are set here as well in case the assets binding does not apply _headers to a response
// a Worker returns. Security headers are set here on every response (audit 2026-12-15, L2): no page runs script
// except the /nyc map, which gets its own CSP below.
import DIRECTORY_HEADERS from "../data/bot-site.directory-headers.json";

const APEX = "dealsapi.dev";
const DIRECTORY_PATH = "/.well-known/http-message-signatures-directory";

// Our own pages: one stylesheet and two fonts from this origin, no script at all (JSON-LD blocks are data, not script).
const CSP = "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; " +
  "frame-ancestors 'none'; upgrade-insecure-requests";
// The bot page (/bot) is kept byte for byte as published for the verified-bot application; it has an inline <style>.
const CSP_BOT = CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'");
// The NYC map (/nyc) is the one page that runs script: our own module (/assets/map.js) and the self-hosted MapLibre
// GL JS with its module worker, all from this origin; map style, tiles, sprites and glyphs from OpenFreeMap only.
// No inline script, no eval. The visitor's position stays in the page (geolocation is allowed for this page only).
const TILES = "https://tiles.openfreemap.org";
const CSP_MAP = "default-src 'none'; script-src 'self'; worker-src 'self'; style-src 'self'; font-src 'self'; " +
  `img-src 'self' data: blob: ${TILES}; connect-src 'self' ${TILES}; base-uri 'none'; form-action 'none'; ` +
  "frame-ancestors 'none'; upgrade-insecure-requests";
const MAP_PATHS = new Set(["/nyc", "/nyc/", "/nyc.html"]);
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
    const out = new Response(res.body, res);
    if (url.pathname === DIRECTORY_PATH && res.ok) {
      for (const [k, v] of Object.entries(DIRECTORY_HEADERS)) out.headers.set(k, v);
    }
    for (const [k, v] of Object.entries(SECURITY)) out.headers.set(k, v);
    const bot = url.pathname === "/bot" || url.pathname === "/bot.html";
    const mapped = MAP_PATHS.has(url.pathname);
    out.headers.set("Content-Security-Policy", bot ? CSP_BOT : mapped || url.pathname === MAP_WORKER ? CSP_MAP : CSP);
    if (mapped) out.headers.set("Permissions-Policy", SECURITY["Permissions-Policy"].replace("geolocation=()", "geolocation=(self)"));
    if (OPEN.has(url.pathname)) out.headers.set("Access-Control-Allow-Origin", "*");
    const ct = out.headers.get("Content-Type") || "";
    if (/^text\/(plain|html|css)$|^application\/(json|xml)$/.test(ct)) out.headers.set("Content-Type", ct + "; charset=utf-8");
    return out;
  },
};
