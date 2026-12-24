// dealsapi.dev front, for the pages only: www -> apex (301), Markdown on request, and each page's own CSP. Every other file is
// served without this Worker, on www too (wrangler.jsonc run_worker_first), with the headers of the built _headers file, which do
// not reach a response from here. Both take the shared values from headers.json (audit 2026-12-15, L2): pages run only our own
// script files; the home page and the city pages with a map get their own CSP below, and /bot runs none.
import HEADERS from "./headers.json";

const APEX = "dealsapi.dev";

// The base policy: one stylesheet and two fonts from this origin, no script (CSP_PAGE below adds ours for the pages).
const CSP = HEADERS.csp;
// The bot page (/bot) has an inline <style>.
const CSP_BOT = CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'");
// Every other page also runs /assets/theme.js (the dark mode setting), from this origin only.
const CSP_PAGE = CSP.replace("style-src", "script-src 'self'; style-src");
// The city pages with a map (dealfinder/citypages.py MAPS) run our own module (/assets/map.js) and the self-hosted MapLibre
// GL JS with its module worker, all from this origin; map style, tiles, sprites and glyphs from OpenFreeMap only.
// No inline script, no eval. The visitor's position stays in the page (geolocation is allowed for these pages only).
const CSP_MAP = HEADERS.csp_map;
// The home page has the map and /app's search (dealfinder/near.py): the map's policy, plus requests and the plain form
// to our own API, nowhere else.
const API = "https://api.dealsapi.dev";
const CSP_HOME = CSP_MAP.replace("connect-src 'self'", `connect-src 'self' ${API}`).replace("form-action 'none'", `form-action ${API}`);
const HOME = new Set(["/", "/index", "/index.html"]);
const MAP_PATHS = new Set(["/nyc", "/ca/san-francisco", "/ca/san-diego", "/ma/boston"].flatMap((p) => [p, p + "/", p + ".html"]));
const SECURITY = HEADERS.security;

// A topic or neighborhood page is built only while it has enough deals. When it is gone, its links lead to the page above
// it (/nyc or the city's page) for now: 302, since the page can come back.
const LOCAL_PAGE = /^(\/nyc|\/[a-z]{2}\/[a-z0-9-]+)\/[a-z0-9-]+\/?$/;

// `Accept: text/markdown` gets the page's Markdown copy, built from the same page (devsite.page_md). null: no such request, or
// no copy (then the HTML page answers). q=0 means no; a higher q on text/html itself keeps HTML (*/* does not count).
function quality(accept, type) {
  for (const range of accept.toLowerCase().split(",")) {
    const [name, ...params] = range.split(";").map((x) => x.trim());
    if (name !== type) continue;
    const q = params.find((x) => /^q\s*=/.test(x));
    return q ? Number(q.split("=")[1]) || 0 : 1;
  }
  return 0;
}
const pageOf = (path) => path.replace(/(\/index)?\.(html|md)$|\/$/, "");
async function markdown(request, url, env) {
  const accept = request.headers.get("Accept") || "", q = quality(accept, "text/markdown");
  if (!/^(GET|HEAD)$/.test(request.method) || !q || q < quality(accept, "text/html")) return null;
  const res = await env.ASSETS.fetch(new Request(`${url.origin}${pageOf(url.pathname) || "/index"}.md`, request));
  return res.ok || res.status === 304 ? res : null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== APEX || url.protocol !== "https:") {
      url.hostname = APEX;
      url.protocol = "https:";
      url.port = "";
      return Response.redirect(url.toString(), 301);
    }
    const res = (await markdown(request, url, env)) || (await env.ASSETS.fetch(request));
    const above = res.status === 404 && LOCAL_PAGE.exec(url.pathname);
    if (above && (await env.ASSETS.fetch(new Request(url.origin + above[1]))).ok) return Response.redirect(url.origin + above[1], 302);
    const out = new Response(res.body, res);
    for (const [k, v] of Object.entries(SECURITY)) out.headers.set(k, v);
    const bot = url.pathname === "/bot" || url.pathname === "/bot.html";
    const home = HOME.has(url.pathname), mapped = home || MAP_PATHS.has(url.pathname);
    out.headers.set("Content-Security-Policy", bot ? CSP_BOT : home ? CSP_HOME : mapped ? CSP_MAP : CSP_PAGE);
    if (mapped) out.headers.set("Permissions-Policy", SECURITY["Permissions-Policy"].replace("geolocation=()", "geolocation=(self)"));
    const ct = out.headers.get("Content-Type") || "";
    const md = ct.startsWith("text/markdown");
    if (md || ct.startsWith("text/html")) {
      out.headers.set("Vary", "Accept");
      out.headers.set("Link", HEADERS.link);
    }
    if (md) out.headers.append("Link", `<${url.origin}${pageOf(url.pathname) || "/"}>; rel="canonical"`);
    if (/^text\/(html|markdown)$/.test(ct)) out.headers.set("Content-Type", ct + "; charset=utf-8");
    return out;
  },
};
