// The deals map of a city page (/nyc, and the other paths of citypages.MAPS). The page names its data folder in
// data-base; <base>/deals.json is written each morning by dealfinder/geopages.py (map_doc) and holds the city's name,
// time zone, centre and bounds. /nyc also has filters (map_tools); elsewhere the map shows every deal on today.
// Privacy: every filter, distance and sort runs here, in the browser. The visitor's position (from "Use my location"
// or a tap on the map) is kept in this page's memory only: never sent, never stored. The only other host contacted
// is the map tile service (OpenFreeMap). No cookies, no storage, no analytics.
// The home page (data-us instead of data-base) shows the deals counted per city, then what /app's search
// (/assets/near.js, dealfinder/near.py) found: that script asks the API, this one only draws its answer.
let ml;                                          // MapLibre GL JS: loaded in start(), once the page is up and the map is on screen

const T0 = performance.now();
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
const dark = () => document.documentElement.dataset.theme === "dark";      // the page's button (theme.js), not the system
const STYLE_URL = "https://tiles.openfreemap.org/styles/";
function baseStyle() {
  const name = dark() ? "dark" : "positron";
  return fetch(STYLE_URL + name).then((r) => r.json()).then(warm);
}
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const BASE = $("app").dataset.base, TOOLS = !!$("tools"), US = $("app").dataset.us;
const PITCH = 55;
let BEARING = 0, PLACE;                          // from the data's `place`
const perf = (window.__mapPerf = { t0: T0 });

document.documentElement.classList.add("js");
const SHOWN = ["map", "tools", "filters", "count", "list"];         // `hidden` in the page until this script runs
for (const id of SHOWN) if ($(id)) $(id).hidden = false;

const S = { when: TOOLS ? "now" : "today", day: "", price: 0, q: "", you: null, pick: false, threeD: true, sel: null };
let D, V = [], map, popup, hoverPopup, youMarker, tagEl, areasLoaded = false, areas, drawnDark;

// ---- the city's own time (whatever the visitor's own time zone) -------------------------------------------------------
function nyNow() {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: D.tz, weekday: "short",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
    .formatToParts(new Date()).map((x) => [x.type, x.value]));
  const dow = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(p.weekday);
  return { dow, min: (+p.hour % 24) * 60 + +p.minute, date: `${p.year}-${p.month}-${p.day}` };
}
const mins = (t) => (t ? +t.slice(0, 2) * 60 + +t.slice(3, 5) : null);
function clock(t) {
  const m = mins(t); if (m === null) return "";
  if (m === 0 || m === 1440) return "midnight"; if (m === 720) return "noon";
  const h = Math.floor(m / 60) % 24, mm = m % 60;
  return `${h % 12 || 12}${mm ? ":" + String(mm).padStart(2, "0") : ""} ${h < 12 ? "am" : "pm"}`;
}
function shiftDate(iso, n) { const d = new Date(iso + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); }
const runsOn = (x, dow, date) => ((x.d >> dow) & 1) === 1 && !(x.vf && x.vf > date) && !(x.vt && x.vt < date);

// The state of one deal now: 3 on now, 2 later today, 1 on the chosen day / any day, 0 no.
function dealState(x, now) {
  const s = mins(x.s), e = mins(x.e);
  if (S.when === "any") return S.day === "" ? 1 : runsOn(x, +S.day, now.date) || ((x.d >> +S.day) & 1) ? 1 : 0;
  const today = runsOn(x, now.dow, now.date);
  const yday = runsOn(x, (now.dow + 6) % 7, shiftDate(now.date, -1));
  if (s !== null && e !== null && e <= s && yday && now.min < e) return 3;          // last night's late one, still on
  if (!today) return 0;
  if (s === null && e === null) return 3;                                            // all day (opening hours)
  if (s === null) return now.min < e ? 3 : 0;
  const end = e === null ? 1440 : e <= s ? 1440 : e;
  if (now.min >= s && now.min < end) return 3;
  if (now.min < s) return 2;
  return 0;
}
function badge(x, st) {
  if (US) return `<span class=badge>${esc(x.h)}</span>`;
  const left = st === 3 ? minsLeft(x, nyNow()) : null;
  if (left !== null && left <= LAST_CALL) return `<span class="badge last">Last call · ends ${esc(clock(x.e))}</span>`;
  if (st === 3) return x.s || x.e ? `<span class="badge now">On now${x.e ? " · until " + esc(clock(x.e)) : ""}</span>` : `<span class="badge now">All day today</span>`;
  if (st === 2) return `<span class="badge later">Starts ${esc(clock(x.s))}</span>`;
  return `<span class="badge day">${esc(x.h.split(",")[0])}</span>`;
}

// ---- filters --------------------------------------------------------------------------------------------------
function dealMatches(x, now) {
  const st = dealState(x, now);
  if (!st) return 0;
  if (S.when === "now" && st !== 3) return 0;
  if (S.when === "later" && st !== 2) return 0;
  const one = $("fd-f")?.checked ? "food" : $("fd-d")?.checked ? "drink" : "";       // the page's Food and Drinks switches
  if (one && !x.k.includes(one) && x.k.some((k) => k !== "hh")) return 0;
  if (S.price && !(x.p !== null && x.p <= S.price)) return 0;
  return st;
}
function recompute() {
  if (US) return;
  const now = nyNow(), q = S.q.trim().toLowerCase();
  for (const v of V) {
    v.hits = []; v.st = 0;
    if (q && !v.lname.includes(q)) continue;
    for (const x of v.deals) { const st = dealMatches(x, now); if (st) { v.hits.push([x, st]); v.st = Math.max(v.st, st); } }
    for (const h of v.hits) h[2] = rankKey(h[0], h[1], now);
    v.hits.sort((a, b) => cmpKey(a[2], b[2]));
    v.key = v.hits.length ? v.hits[0][2] : null;
  }
  const feats = V.filter((v) => v.st).map((v) => ({ type: "Feature", id: v.i, properties: { i: v.i, st: v.st, n: v.hits.length },
    geometry: { type: "Point", coordinates: [v.lon, v.lat] } }));
  map?.getSource("deals")?.setData({ type: "FeatureCollection", features: feats });
  renderList();
}

// ---- ordering: what a person wants at the top of a food-deal list ----------------------------------------------
// tier 0 on now (ending soonest first), 1 later today (earliest first), 2 everything that runs all day / "during opening
// hours" or on another day. Ties: a stated price first, then the lower price, then the name.
// Minutes until a deal that is on now ends (null: no end time).
function minsLeft(x, now) {
  const s = mins(x.s), e = mins(x.e);
  if (e === null) return null;
  const end = s !== null && e <= s && now.min >= s ? e + 1440 : e;               // tonight's late one, past midnight
  return end - now.min;
}
const LAST_CALL = 15;                     // minutes: a deal about to end goes below the others on now, still listed
function rankKey(x, st, now) {
  const s = mins(x.s), e = mins(x.e), allDay = s === null && e === null;
  let tier, last = 0, t = 0;
  if (allDay || st === 1) tier = S.when === "any" ? 0 : 2;
  else if (st === 3) {
    tier = 0;
    const left = minsLeft(x, now);
    t = left ?? 1440;
    last = left !== null && left <= LAST_CALL ? 1 : 0;
  } else { tier = 1; t = (s ?? 0) - now.min; }
  return [tier, last, t, x.p === null ? 1 : 0, x.p ?? 0];
}
function cmpKey(a, b) { for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return a[i] - b[i]; return 0; }
// with a position: distance, with each tier worth a quarter mile, so a deal on now a few blocks further still
// beats an all-day special next door, but not one across town
const TIER_MI = 0.25;

// ---- distance -------------------------------------------------------------------------------------------------
function miles(a, b) {
  const r = Math.PI / 180, dLat = (b[1] - a[1]) * r, dLon = (b[0] - a[0]) * r;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[1] * r) * Math.cos(b[1] * r) * Math.sin(dLon / 2) ** 2;
  return 3958.8 * 2 * Math.asin(Math.sqrt(h));
}
const distText = (v) => (S.you ? (v.dist < 0.1 ? `${Math.max(50, Math.round((v.dist * 5280) / 50) * 50)} ft` : `${v.dist.toFixed(v.dist < 10 ? 1 : 0)} mi`) : "");

// ---- the list beside (or under) the map --------------------------------------------------------------------------
const LIST_MAX = 60;
function renderList() {
  if (!map || !TOOLS) return;
  const b = map.getBounds();
  let vis = V.filter((v) => v.st && b.contains([v.lon, v.lat]));
  if (S.you) {
    for (const v of vis) v.dist = miles(S.you, [v.lon, v.lat]);
    const eff = (v) => v.dist + TIER_MI * (v.key[0] + 0.5 * v.key[1]);       // last call: half a tier down
    vis.sort((a, c) => eff(a) - eff(c) || a.dist - c.dist);
  } else vis.sort((a, c) => cmpKey(a.key, c.key) || a.lname.localeCompare(c.lname));
  const n = vis.reduce((s, v) => s + v.hits.length, 0);
  const what = S.when === "now" ? "on now" : S.when === "later" ? "later today" : S.day ? `on ${DAYS[+S.day]}s` : "any day";
  $("count").innerHTML = vis.length
    ? `<b>${vis.length}</b> place${vis.length === 1 ? "" : "s"}, ${n} deal${n === 1 ? "" : "s"} ${what} in view${S.you ? ", nearest first" : ""}`
    : `Nothing ${what} in this view. Zoom out, or try ${S.when === "now" ? "“Later today”" : "fewer filters"}.`;
  $("list").innerHTML = vis.slice(0, LIST_MAX).map((v) => {
    const [x, st] = v.hits[0];
    return `<li><button type=button class=item data-i="${v.i}"><span class=nm>${esc(v.name)}</span><span class=ds>${esc(distText(v))}</span>
<span class=dt>${badge(x, st)} ${esc(x.t)}${x.pt ? " · " + esc(x.pt) : ""}${v.hits.length > 1 ? ` · +${v.hits.length - 1} more` : ""}</span></button></li>`;
  }).join("") + (vis.length > LIST_MAX ? `<li class=more>And ${vis.length - LIST_MAX} more places: zoom in to see them.</li>` : "");
}

// ---- the deal card ----------------------------------------------------------------------------------------------
function cardHTML(v) {
  if (v.city) return `<h2>${esc(v.name)}</h2><p>${v.n.toLocaleString("en-US")} deal${v.n === 1 ? "" : "s"} on today</p>
<div class=links><a href="#near" data-place="${esc(v.name)}">Search here</a>${v.path ? `<a href="${esc(v.path)}">Today's list</a>` : ""}</div>`;
  const area = D.areas[v.area];
  const rows = v.hits.slice(0, 5).map(([x, st]) => `<li><div>${badge(x, st)}</div><div><span class=t>${esc(x.t)}</span>${x.pt ? `<span class=pr>${esc(x.pt)}</span>` : ""}</div>
${US ? "" : `<div class=h>${esc(x.h)}</div>`}${x.c ? `<div class=c>${esc(x.c)}</div>` : ""}${x.u ? `<div class=links><a href="${esc(x.u)}" target=_blank rel=noopener>${US ? "Where it says so" : "The venue's own page"}</a></div>` : ""}</li>`).join("");
  const more = v.hits.length > 5 ? `<li class=c>And ${v.hits.length - 5} more at this place.</li>` : "";
  const page = area && area[2] ? `<a href="${BASE}/${esc(area[2])}">All deals in ${esc(area[0])}</a>` : "";
  return `<h2>${esc(v.name)}</h2><p class=meta>${esc(v.addr || (area ? area[0] : ""))}${S.you ? " · " + esc(distText(v)) : ""}</p><ul>${rows}${more}</ul>
${US ? "" : `<div class=links>${page}<span class=c>Last checked ${esc(v.hits[0][0].ck)}. The venue's page is the final word.</span></div>`}`;
}
function openCard(v, sticky = true) {
  if (innerWidth < 900) {                           // phones: a sheet over the list
    if (!sticky) return;
    const c = $("mcard");
    c.innerHTML = `<button type=button class=x id=mcardx aria-label="Close">×</button><div class=card>${cardHTML(v)}</div>`;
    c.hidden = false; S.sel = v.i; c.setAttribute("aria-label", v.name);
    $("mcardx").addEventListener("click", closeCard); $("mcardx").focus({ preventScroll: true });
    return;
  }
  const pop = sticky ? popup : hoverPopup;
  (sticky ? hoverPopup : popup).remove();
  pop.setLngLat([v.lon, v.lat]).setHTML(cardHTML(v)).addTo(map);
  if (sticky) { S.sel = v.i; pop.getElement().setAttribute("role", "dialog"); pop.getElement().setAttribute("aria-label", v.name); }
}
function closeCard() { popup.remove(); hoverPopup.remove(); $("mcard").hidden = true; S.sel = null; }
function focusVenue(v) {
  const small = innerWidth < 900;
  map.easeTo({ center: [v.lon, v.lat], zoom: Math.max(map.getZoom(), 15), duration: REDUCED ? 0 : 700,
    offset: small ? [0, -Math.round(innerHeight * 0.25)] : [0, 60] });
  openCard(v, true);
  $("app").scrollIntoView({ block: "nearest" });
}

// ---- the map's look: OpenFreeMap's light or dark style, printed in one ink ------------------------------------------
let INK, PAPER, C;                              // set by warm(), for the theme of the style it prints
function inks() {
  drawnDark = dark();
  INK = drawnDark ? "#ececea" : "#1b1b1d"; PAPER = drawnDark ? "#222326" : "#fdfdfb";
  C = drawnDark
  ? { land: "#17181a", resid: "#1b1c1e", park: "#1e2120", water: "#0a0b0c", bld: "#26272a", minor: "#2b2c30", major: "#3b3c40",
      motor: "#4a4b50", rail: "#2f3034", label: "#b2b3b6", halo: "#0c0d0e", wlabel: "#85868a", bound: "#55565a",
      lo: "#2b2c30", mid: "#37383c", hi: "#4a4b50", lm: "#6c6d70", lmhi: "#b2b3b6" }
  : { land: "#ececea", resid: "#e6e6e4", park: "#dcdfda", water: "#c4c7c9", bld: "#d9dad9", minor: "#fbfbf9", major: "#fdfdfb",
      motor: "#ffffff", rail: "#cfd0d0", label: "#3c3d40", halo: "#f6f6f4", wlabel: "#55565a", bound: "#9b9c9f",
      lo: "#dfe0df", mid: "#d0d1d1", hi: "#b9babb", lm: "#a2a3a6", lmhi: "#55565a" };
}
function warm(style) {
  inks();
  style.layers = style.layers.filter((l) => !/oneway/.test(l.id));
  for (const l of style.layers) {
    const p = (l.paint ||= {}), id = l.id;
    delete p["fill-pattern"];                       // the dark sprite lacks some patterns; flat colour instead
    if (id === "background") p["background-color"] = C.land;
    else if (l.type !== "symbol" && /^water$|^waterway/.test(id)) p[l.type === "line" ? "line-color" : "fill-color"] = C.water;
    else if (l.type === "fill" && /park|wood|glacier|ice/.test(id)) p["fill-color"] = C.park;
    else if (l.type === "fill" && /residential/.test(id)) p["fill-color"] = C.resid;
    else if (l.type === "fill" && id === "building") { p["fill-color"] = C.bld; p["fill-outline-color"] = C.minor; }
    else if (l.type === "line" && /motorway/.test(id)) p["line-color"] = /casing/.test(id) ? C.major : C.motor;
    else if (l.type === "line" && /major/.test(id)) p["line-color"] = /casing/.test(id) ? C.minor : C.major;
    else if (l.type === "line" && /minor|path|pier|aeroway/.test(id)) p["line-color"] = C.minor;
    else if (l.type === "line" && /rail/.test(id)) p["line-color"] = /dash/.test(id) ? C.land : C.rail;
    else if (l.type === "line" && /boundary/.test(id)) p["line-color"] = C.bound;
    else if (l.type === "fill" && /aeroway|pier/.test(id)) p["fill-color"] = C.resid;
    if (l.type === "symbol") { p["text-color"] = /water/.test(id) ? C.wlabel : C.label; p["text-halo-color"] = C.halo; p["text-halo-width"] = 1.4; }
  }
  return style;
}

// ---- landmarks: loose 3D sketches at Wikidata's positions ---------------------------------------------------------
function poly(lon, lat, pts, rot) {             // pts in metres [x east, y north], rotated by rot degrees clockwise
  const r = (rot || 0) * Math.PI / 180, kx = 1 / (111320 * Math.cos(lat * Math.PI / 180)), ky = 1 / 110540;
  const ring = pts.map(([x, y]) => [lon + (x * Math.cos(r) + y * Math.sin(r)) * kx, lat + (-x * Math.sin(r) + y * Math.cos(r)) * ky]);
  ring.push(ring[0]); return ring;
}
const rect = (w, h, cx = 0, cy = 0) => [[cx - w / 2, cy - h / 2], [cx + w / 2, cy - h / 2], [cx + w / 2, cy + h / 2], [cx - w / 2, cy + h / 2]];
const circ = (rad, n = 20) => Array.from({ length: n }, (_, i) => [rad * Math.cos(2 * Math.PI * i / n), rad * Math.sin(2 * Math.PI * i / n)]);
function landmarkShapes(list) {
  const solid = [], flat = [], pts = [];
  const add = (L, ring, base, top, holes) => solid.push({ type: "Feature", properties: { name: L.name, base, top },
    geometry: { type: "Polygon", coordinates: [ring, ...(holes || [])] } });
  for (const L of list) {
    const { lon, lat } = L, s = L.size_m, h = L.height || 0, b = L.bearing || 0;
    pts.push({ type: "Feature", properties: { name: L.name, big: s >= 1000 || h >= 250 ? 1 : 0 }, geometry: { type: "Point", coordinates: [lon, lat] } });
    switch (L.kind) {
      case "tower":
        add(L, poly(lon, lat, rect(s, s), BEARING), 0, h * 0.72);
        add(L, poly(lon, lat, rect(s * 0.7, s * 0.7), BEARING), h * 0.72, h * 0.9);
        add(L, poly(lon, lat, rect(s * 0.42, s * 0.42), BEARING), h * 0.9, h);
        if (L.spire) add(L, poly(lon, lat, rect(5, 5), BEARING), h, h + L.spire);
        break;
      case "wedge": add(L, poly(lon, lat, [[-s / 2, -s / 2], [s / 2, -s / 2], [0, s / 2]], b + 180), 0, h); break;
      case "statue":
        add(L, poly(lon, lat, rect(s * 2.2, s * 2.2), 45), 0, 8);
        add(L, poly(lon, lat, rect(s, s), 0), 8, h * 0.5);
        add(L, poly(lon, lat, circ(s * 0.28, 10), 0), h * 0.5, h - 9);
        add(L, poly(lon, lat, rect(3, 3, s * 0.18, 0), 0), h - 9, h + 4);
        break;
      case "bridge":
        for (const k of [-0.3, 0.3]) add(L, poly(lon, lat, rect(30, 22, 0, k * s), b - 90 + 90), 0, h);
        add(L, poly(lon, lat, rect(26, s), b), 38, 44);
        break;
      case "arena": add(L, poly(lon, lat, circ(s / 2, 28), 0), 0, h, [poly(lon, lat, circ(s * 0.3, 28), 0).reverse()]); break;
      case "sphere":
        for (let i = 0; i < 6; i++) {
          const z0 = (i / 6) * h, z1 = ((i + 1) / 6) * h, mid = (z0 + z1) / 2 - h / 2, rr = Math.sqrt(Math.max(1, (h / 2) ** 2 - mid ** 2)) * (s / h);
          add(L, poly(lon, lat, circ(rr, 16), 0), z0, z1);
        }
        break;
      case "wheel": add(L, poly(lon, lat, rect(4, s), b), 0, h); break;
      case "arch":
        for (const k of [-1, 1]) add(L, poly(lon, lat, rect(6, 6, k * s * 0.35, 0), b), 0, h);
        add(L, poly(lon, lat, rect(s, 6), b), h * 0.7, h);
        break;
      case "hall": add(L, poly(lon, lat, rect(s, s * 0.6), b), 0, h); break;
      default: flat.push({ type: "Feature", properties: { name: L.name }, geometry: { type: "Polygon", coordinates: [poly(lon, lat, rect(L.width_m || s, s), b)] } });
    }
  }
  return { solid: { type: "FeatureCollection", features: solid }, flat: { type: "FeatureCollection", features: flat }, pts: { type: "FeatureCollection", features: pts } };
}

// ---- 3D or 2D ---------------------------------------------------------------------------------------------------
function weakGPU() {
  try {
    const gl = document.createElement("canvas").getContext("webgl2");
    if (!gl || gl.getParameter(gl.MAX_TEXTURE_SIZE) < 8192) return true;
  } catch { return true; }
  if (navigator.connection?.saveData) return true;
  if ((navigator.deviceMemory || 8) < 4 || (navigator.hardwareConcurrency || 8) < 4) return true;
  return new URLSearchParams(location.search).get("view") === "2d";
}
function setThreeD(on, animate = true) {
  S.threeD = on;
  $("dim").setAttribute("aria-pressed", String(on));
  $("dim").textContent = on ? "3D" : "2D";
  $("dim").setAttribute("aria-label", on ? "3D view on. Switch to a flat 2D map" : "Flat 2D map. Switch to 3D view");
  if (!map.getLayer("b3d")) return;
  map.setLayoutProperty("b3d", "visibility", on ? "visible" : "none");
  map.setLayoutProperty("building", "visibility", on ? "none" : "visible");
  on ? (map.dragRotate.enable(), map.touchZoomRotate.enableRotation(), map.touchPitch.enable())
     : (map.dragRotate.disable(), map.touchZoomRotate.disableRotation(), map.touchPitch.disable());
  map.easeTo({ pitch: on ? PITCH : 0, bearing: on ? BEARING : 0, duration: animate && !REDUCED ? 900 : 0 });
}
function watchFrames(ms) {                       // average frames per second while the camera moves
  return new Promise((res) => {
    let n = 0, t0 = performance.now();
    const tick = (t) => { n++; t - t0 < ms ? requestAnimationFrame(tick) : res((n * 1000) / (t - t0)); };
    requestAnimationFrame(tick);
  });
}

// ---- you are here -------------------------------------------------------------------------------------------------
function setYou(lngLat, why) {
  S.you = [lngLat[0], lngLat[1]];
  if (!youMarker) {
    const el = document.createElement("div"); el.className = "you"; el.setAttribute("role", "img"); el.setAttribute("aria-label", "You are here");
    youMarker = new ml.Marker({ element: el }).setLngLat(S.you).addTo(map);
  } else youMarker.setLngLat(S.you);
  map.easeTo({ center: S.you, zoom: Math.max(map.getZoom(), 14.5), duration: REDUCED ? 0 : 900 });
  hint(why === "gps" ? "Here you are. Nearest deals first." : "Spot set. Nearest deals first.", 3200);
  renderList();
}
let hintTimer;
function hint(text, ms) {
  const h = $("maphint"); h.textContent = text; h.hidden = !text;
  clearTimeout(hintTimer); if (ms) hintTimer = setTimeout(() => (h.hidden = true), ms);
}
function setPick(on) {
  if (!TOOLS) return;
  S.pick = on; $("pick").setAttribute("aria-pressed", String(on));
  map.getCanvas().style.cursor = on ? "crosshair" : "";
  hint(on ? "Tap the map where you are" : "", 0);
  if (on) $("app").scrollIntoView({ block: "nearest" });
}

// ---- jumping to a place -----------------------------------------------------------------------------------------
function fitVenues(vs) {
  if (!vs.length) return;
  const b = new ml.LngLatBounds([vs[0].lon, vs[0].lat], [vs[0].lon, vs[0].lat]);
  for (const v of vs) b.extend([v.lon, v.lat]);
  const wide = innerWidth >= 900;
  map.fitBounds(b, { padding: US ? (innerWidth >= 1080 ? { top: $("where").offsetHeight + 40, bottom: 60, left: $("answer").offsetWidth + 40, right: 70 } : 40) : wide ? { top: 60, bottom: 60, left: 60, right: 80 } : { top: 40, bottom: innerHeight * 0.4, left: 30, right: 70 },
    maxZoom: 15.5, duration: REDUCED ? 0 : 1000, pitch: S.threeD ? PITCH : 0, bearing: S.threeD ? BEARING : 0 });
}
function jump(val, write = true) {
  if (!val) return;
  const [kind, key] = val.split(":");
  const vs = kind === "b" ? V.filter((v) => D.boroughs[D.areas[v.area][1]].toLowerCase().replace(/ /g, "-") === key)
    : V.filter((v) => String(v.area) === key || D.areas[v.area][2] === key);
  fitVenues(vs);
  if (write) {
    const a = kind === "b" ? `b=${key}` : D.areas[+key]?.[2] ? `n=${D.areas[+key][2]}` : "";
    history.replaceState(null, "", a ? `${BASE}?${a}` : BASE);
  }
}

// ---- hover and tap: pins, landmarks, buildings, neighbourhoods ----------------------------------------------------
let hoverId = null, hoverArea = null, hoverLm = null, raf = 0;
function setHoverPin(id) {
  if (hoverId === id) return;
  if (hoverId !== null) map.setFeatureState({ source: "deals", id: hoverId }, { hover: false });
  hoverId = id;
  if (id !== null) map.setFeatureState({ source: "deals", id }, { hover: true });
  for (const el of document.querySelectorAll(".hi")) el.classList.remove("hi");
  if (id !== null) for (const el of document.querySelectorAll(US ? "#answer .card" : ".item")) {
    if (US ? V[id].ids.includes(el.dataset.id) : el.dataset.i === String(id)) el.classList.add("hi");
  }
}
function showTag(pt, html) {
  if (!html) { tagEl.hidden = true; return; }
  tagEl.innerHTML = html; tagEl.hidden = false;
  tagEl.style.left = `${Math.min(pt.x, map.getCanvas().clientWidth - 200)}px`; tagEl.style.top = `${pt.y}px`;
}
function areaAt(pt) {
  if (!areasLoaded) return null;
  return map.queryRenderedFeatures(pt, { layers: ["nta-hit"] })[0] || null;
}
function highlightArea(f) {
  const g = f ? f.properties.g : "";
  if (g === hoverArea) return;
  hoverArea = g;
  map.setFilter("nta-glow", ["==", ["get", "g"], g]); map.setFilter("nta-line", ["==", ["get", "g"], g]);
}
function highlightLandmark(name) {
  if (name === hoverLm) return;
  hoverLm = name;
  map.setFilter("lm-hi", ["==", ["get", "name"], name || ""]);
}
function buildingAt(pt) {
  if (!S.threeD || map.getZoom() < 14.5) return null;
  return map.queryRenderedFeatures(pt, { layers: ["b3d"] })[0] || null;
}
function hoverBuilding(f) {
  // a rendered feature is not a plain object; the worker takes only plain JSON
  const plain = f && JSON.parse(JSON.stringify({ type: "Feature", properties: f.properties, geometry: f.geometry }));
  map.getSource("bhover").setData(plain || { type: "FeatureCollection", features: [] });
}
function inRing([x, y], ring) {
  let c = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i], [xj, yj] = ring[j];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) c = !c;
  }
  return c;
}
// A building's name, only when an OSM place with a name stands inside its footprint (else just "Building")
function poiName(pt, bld) {
  if (!bld) return "";
  const g = bld.geometry, polys = g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : [];
  const box = [[pt.x - 40, pt.y - 40], [pt.x + 40, pt.y + 40]];
  const f = map.queryRenderedFeatures(box, { layers: ["poi-hit"] })
    .find((x) => x.properties.name && polys.some((p) => inRing(x.geometry.coordinates, p[0])));
  return f ? f.properties.name : "";
}
function onMove(e) {
  if (raf) return;
  raf = requestAnimationFrame(() => {
    raf = 0;
    const pt = e.point, us = usAt(pt);
    if (us) {
      map.getCanvas().style.cursor = "pointer";
      const p = us.properties;
      return showTag(pt, p.cluster ? `${p.point_count} cities, ${p.sum.toLocaleString("en-US")} deals on today<small>Click to zoom in</small>`
        : `${esc(CITIES[p.i][0])}<small>${p.n.toLocaleString("en-US")} deal${p.n === 1 ? "" : "s"} on today</small>`);
    }
    const pin = map.queryRenderedFeatures(pt, { layers: ["pins"] })[0];
    const cl = !pin && map.queryRenderedFeatures(pt, { layers: ["clusters"] })[0];
    setHoverPin(pin ? pin.id : null);
    map.getCanvas().style.cursor = S.pick ? "crosshair" : pin || cl ? "pointer" : "";
    if (pin) {
      const v = V[pin.id];
      if (S.sel !== v.i) openCard(v, false);
      showTag(pt, ""); return;
    }
    hoverPopup.remove();
    const area = areaAt(pt); highlightArea(area);
    const lm = map.queryRenderedFeatures(pt, { layers: ["lm-solid", "lm-flat"] })[0];
    highlightLandmark(lm ? lm.properties.name : "");
    const bld = !lm && buildingAt(pt); hoverBuilding(bld);
    if (cl) showTag(pt, `${cl.properties.point_count} places<small>Click to zoom in</small>`);
    else if (lm) showTag(pt, `${esc(lm.properties.name)}<small>Landmark</small>`);
    else if (bld) {
      const nm = poiName(pt, bld), h = bld.properties.render_height;
      showTag(pt, `${esc(nm || "Building")}${h ? `<small>About ${Math.round(h)} m tall</small>` : ""}`);
    } else if (area) showTag(pt, `${esc(area.properties.n)}<small>${esc(area.properties.b)}</small>`);
    else showTag(pt, "");
  });
}
function onClick(e) {
  const us = usAt(e.point);
  if (us) {
    const at = us.geometry.coordinates;
    if (us.properties.cluster) return zoomInto("us", us);
    const [name, , , n, path] = CITIES[us.properties.i];
    showTag(null, "");
    return openCard({ city: true, name, n, path, lon: at[0], lat: at[1], i: null });
  }
  if (S.pick) { setPick(false); setYou([e.lngLat.lng, e.lngLat.lat], "tap"); return; }
  const pin = map.queryRenderedFeatures(e.point, { layers: ["pins"] })[0];
  if (pin) { const v = V[pin.id]; openCard(v, true); setHoverPin(v.i); if (US) document.querySelector("#answer .hi")?.scrollIntoView({ block: "nearest" }); return; }
  const cl = map.queryRenderedFeatures(e.point, { layers: ["clusters"] })[0];
  if (cl) return zoomInto("deals", cl);
  closeCard();
  // a tap on a touch screen shows what is under the finger: landmark, building or neighbourhood
  const lm = map.queryRenderedFeatures(e.point, { layers: ["lm-solid", "lm-flat"] })[0];
  highlightLandmark(lm ? lm.properties.name : "");
  const area = areaAt(e.point); highlightArea(area);
  const bld = !lm && buildingAt(e.point); hoverBuilding(bld);
  if (lm) showTag(e.point, `${esc(lm.properties.name)}<small>Landmark</small>`);
  else if (bld) showTag(e.point, `${esc(poiName(e.point, bld) || "Building")}${bld.properties.render_height ? `<small>About ${Math.round(bld.properties.render_height)} m tall</small>` : ""}`);
  else if (area) showTag(e.point, `${esc(area.properties.n)}<small>${esc(area.properties.b)} · tap a pin for deals</small>`);
}

function zoomInto(source, cl) {
  map.getSource(source).getClusterExpansionZoom(cl.properties.cluster_id).then((z) =>
    map.easeTo({ center: cl.geometry.coordinates, zoom: Math.min(z + 0.3, 17), duration: REDUCED ? 0 : 600 }));
}

// ---- the home page: the country in counts, then an answer of /app's search -----------------------------------------
const US_ZOOM = 9;                               // closer in than this, the counts give way to the streets
let CITIES = [], answer = null;
const usAt = (pt) => US && map.getLayer("us") && map.queryRenderedFeatures(pt, { layers: ["us"] })[0];
function addCounts() {
  const n = ["coalesce", ["get", "sum"], ["get", "n"]];
  map.addSource("us", { type: "geojson", cluster: true, clusterRadius: 38, clusterMaxZoom: US_ZOOM - 1, clusterProperties: { sum: ["+", ["get", "n"]] },
    data: { type: "FeatureCollection", features: CITIES.map(([, lat, lon, c], i) => ({ type: "Feature", properties: { i, n: c }, geometry: { type: "Point", coordinates: [lon, lat] } })) } });
  map.addLayer({ id: "us", type: "circle", source: "us", maxzoom: US_ZOOM, paint: { "circle-color": INK, "circle-stroke-color": PAPER, "circle-stroke-width": 2,
    "circle-radius": ["step", n, 11, 10, 13, 100, 17, 1000, 22] } });
  map.addLayer({ id: "us-n", type: "symbol", source: "us", maxzoom: US_ZOOM, paint: { "text-color": PAPER },
    layout: { "text-field": ["case", [">=", n, 1000], ["concat", ["to-string", ["/", ["round", ["/", n, 100]], 10]], "k"], ["to-string", n]],
      "text-font": ["Noto Sans Bold"], "text-size": 13, "text-allow-overlap": true } });
}
function fitCountry() {
  const wide = innerWidth >= 1080, top = wide ? $("where").offsetHeight + 24 : 12;
  map.fitBounds(CITIES.view, { padding: { top, bottom: 24, left: 12, right: 12 }, duration: 0 });
}
function drawAnswer() {                          // V in the shape of a city's data, so pins, hover and cards are the same code
  const by = new Map();
  for (const d of [].concat(answer.deals || [], answer.also || [], answer.alternatives || [], answer.chains || [])) {
    const v = d.venue || {}, src = String((d.sources || [])[0] || "");
    if (typeof v.lat !== "number" || typeof v.lon !== "number") continue;
    const key = `${v.name}|${v.lat}|${v.lon}`;
    if (!by.has(key)) by.set(key, { i: by.size, name: v.name || "", lat: v.lat, lon: v.lon, addr: v.addr || "", area: -1, st: 2, hits: [], ids: [] });
    const p = by.get(key), on = (d.when || {}).status === "on_now" && !d.when.holiday;
    if (on) p.st = 3;
    p.ids.push(String(d.id || "").slice(0, 8));
    p.hits.push([{ t: d.title || "", h: [(d.when || {}).text, d.not_said].filter(Boolean).join(" · "), u: /^https?:/.test(src) ? src : "", ck: String(d.last_checked || "").slice(0, 10) }, on ? 3 : 2]);
  }
  V = [...by.values()];
  closeCard(); setHoverPin(null);
  answerPins();
  const at = answer.location || {};
  if (V.length) fitVenues(V); else if (typeof at.lat === "number") map.easeTo({ center: [at.lon, at.lat], zoom: 12, duration: REDUCED ? 0 : 900 });
}
function answerPins() {
  map.getSource("deals").setData({ type: "FeatureCollection", features: V.map((v) => ({ type: "Feature", id: v.i, properties: { i: v.i, st: v.st },
    geometry: { type: "Point", coordinates: [v.lon, v.lat] } })) });
}
function home() {
  document.addEventListener("deals:answer", (e) => {
    answer = e.detail;
    if (map?.getSource("deals")) drawAnswer();
  });
  // with script on, the receipt's link to the search page goes to the search on this one
  document.querySelector(`.paper a[href^="${$("where").action}"]`)?.addEventListener("click", (e) => {
    e.preventDefault(); $("near").scrollIntoView({ block: "start" }); $("place").focus({ preventScroll: true });
  });
  $("where").addEventListener("submit", () => { if (innerWidth < 760) $("near").scrollIntoView({ block: "start" }); });
  // a city's card: "Search here" fills the form in and sends it
  $("app").addEventListener("click", (e) => {
    const a = e.target.closest("[data-place]"); if (!a) return;
    e.preventDefault(); closeCard(); $("place").value = a.dataset.place; $("where").requestSubmit();
  });
  const pinOf = (e) => { const c = e.target.closest(".card[data-id]"); return c ? V.find((v) => v.ids?.includes(c.dataset.id)) : null; };
  $("answer").addEventListener("mouseover", (e) => { const v = pinOf(e); if (v && map?.getSource("deals")) setHoverPin(v.i); });
  $("answer").addEventListener("mouseleave", () => { if (map?.getSource("deals")) setHoverPin(null); });
}
// text first: the library, the tiles and the counts wait for the page to finish and for the map to be on the screen
const seen = () => new Promise((go) => {
  const watch = () => new IntersectionObserver((es, o) => { if (es.some((x) => x.isIntersecting)) { o.disconnect(); go(); } }).observe($("app"));
  document.readyState === "complete" ? watch() : addEventListener("load", watch);
});

// ---- layers -------------------------------------------------------------------------------------------------------
function addLayers(lm) {
  // overlays go above roads and buildings, under the street and place labels (the first symbol layer is the water
  // labels', which sit under everything else)
  const firstLabel = map.getStyle().layers.find((l) => l.type === "symbol" && !/water/.test(l.id))?.id;
  map.addSource("nta", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "nta-hit", type: "fill", source: "nta", paint: { "fill-opacity": 0, "fill-color": "#000" } }, firstLabel);
  map.addLayer({ id: "nta-glow", type: "fill", source: "nta", filter: ["==", ["get", "g"], ""], paint: { "fill-color": INK, "fill-opacity": 0.12 } }, firstLabel);
  map.addLayer({ id: "nta-line", type: "line", source: "nta", filter: ["==", ["get", "g"], ""],
    paint: { "line-color": INK, "line-width": ["interpolate", ["linear"], ["zoom"], 10, 2, 15, 4], "line-blur": 1.5 } }, firstLabel);
  map.addLayer({ id: "b3d", type: "fill-extrusion", source: "openmaptiles", "source-layer": "building", minzoom: 13,
    paint: { "fill-extrusion-color": ["interpolate", ["linear"], ["coalesce", ["get", "render_height"], 10], 0, C.lo, 60, C.mid, 200, C.hi],
      "fill-extrusion-height": ["interpolate", ["linear"], ["zoom"], 13, 0, 14, ["coalesce", ["get", "render_height"], 10]],
      "fill-extrusion-base": ["coalesce", ["get", "render_min_height"], 0], "fill-extrusion-opacity": 0.88 } }, firstLabel);
  map.addSource("bhover", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "bhover", type: "fill-extrusion", source: "bhover",
    paint: { "fill-extrusion-color": C.lmhi, "fill-extrusion-height": ["coalesce", ["get", "render_height"], 10],
      "fill-extrusion-base": ["coalesce", ["get", "render_min_height"], 0], "fill-extrusion-opacity": 0.9 } }, firstLabel);
  map.addLayer({ id: "poi-hit", type: "circle", source: "openmaptiles", "source-layer": "poi", minzoom: 14.5,
    paint: { "circle-radius": 10, "circle-opacity": 0 } });
  const shapes = landmarkShapes(lm);
  map.addSource("lm-solid", { type: "geojson", data: shapes.solid });
  map.addSource("lm-flat", { type: "geojson", data: shapes.flat });
  map.addSource("lm-pts", { type: "geojson", data: shapes.pts });
  map.addLayer({ id: "lm-flat", type: "fill", source: "lm-flat", paint: { "fill-color": INK, "fill-opacity": 0.06, "fill-outline-color": C.lm } }, firstLabel);
  const ext = (id, color, filter) => map.addLayer({ id, type: "fill-extrusion", source: "lm-solid", ...(filter ? { filter } : {}),
    paint: { "fill-extrusion-color": color, "fill-extrusion-height": ["get", "top"], "fill-extrusion-base": ["get", "base"], "fill-extrusion-opacity": 0.95 } });
  ext("lm-solid", C.lm);
  ext("lm-hi", INK, ["==", ["get", "name"], ""]);
  map.addLayer({ id: "lm-label", type: "symbol", source: "lm-pts", minzoom: 11,
    filter: ["any", ["==", ["get", "big"], 1], [">=", ["zoom"], 12.5]],
    layout: { "text-field": ["get", "name"], "text-font": ["Noto Sans Bold"], "text-size": 11.5, "text-offset": [0, 1.1], "text-anchor": "top",
      "text-max-width": 8, "text-optional": true },
    paint: { "text-color": INK, "text-halo-color": C.halo, "text-halo-width": 1.6 } });
  map.addSource("deals", { type: "geojson", data: { type: "FeatureCollection", features: [] }, cluster: true, clusterMaxZoom: 14,
    clusterRadius: 44, clusterProperties: { on: ["+", ["case", ["==", ["get", "st"], 3], 1, 0]] } });
  map.addLayer({ id: "clusters", type: "circle", source: "deals", filter: ["has", "point_count"],
    paint: { "circle-color": ["case", [">", ["get", "on"], 0], INK, PAPER],
      "circle-radius": ["step", ["get", "point_count"], 14, 10, 17, 40, 21, 120, 26],
      "circle-stroke-width": 2, "circle-stroke-color": ["case", [">", ["get", "on"], 0], PAPER, INK] } });
  map.addLayer({ id: "cluster-n", type: "symbol", source: "deals", filter: ["has", "point_count"],
    layout: { "text-field": ["get", "point_count_abbreviated"], "text-font": ["Noto Sans Bold"], "text-size": 13, "text-allow-overlap": true },
    paint: { "text-color": ["case", [">", ["get", "on"], 0], PAPER, INK] } });
  // solid is on now, an outline is not on yet (or another day)
  const hover = (a, b) => ["case", ["boolean", ["feature-state", "hover"], false], a, b];
  map.addLayer({ id: "pins", type: "circle", source: "deals", filter: ["!", ["has", "point_count"]],
    paint: { "circle-color": ["match", ["get", "st"], 3, INK, PAPER], "circle-radius": hover(9, 6), "circle-stroke-width": hover(4, 2),
      "circle-stroke-color": ["match", ["get", "st"], 3, PAPER, INK] } });
}

// The button changed the theme: the other base style, then our layers and data again on top of it. The camera stays.
function retheme(lm) {
  map.on("style.load", () => {
    if (map.getSource("deals")) return;
    const pitch = map.getPitch(), bearing = map.getBearing();
    addLayers(lm);
    if (US) addCounts();
    if (areas) map.getSource("nta").setData(areas);
    hoverId = hoverArea = hoverLm = null;
    setThreeD(S.threeD, false); map.jumpTo({ pitch, bearing });
    if (US && answer) answerPins(); else recompute();
  });
  const swap = async () => {
    if (dark() === drawnDark) return;
    const want = dark(), style = await baseStyle();
    if (want === dark()) map.setStyle(style, { diff: false });                    // else pressed again meanwhile
  };
  document.addEventListener("themechange", () => swap().catch(console.error));
  swap().catch(console.error);                                                    // pressed while the map was loading
}

// ---- start --------------------------------------------------------------------------------------------------------
async function start() {
  if (US) home();
  await seen();
  const css = document.createElement("link"); css.rel = "stylesheet"; css.href = "/assets/maplibre-gl-6.20.0.css";
  await new Promise((go) => { css.onload = css.onerror = go; document.head.prepend(css); });        // first, so our rules win
  const [style, data] = await Promise.all([
    baseStyle(),
    fetch(US || BASE + "/deals.json").then((r) => { if (!r.ok) throw new Error("deals " + r.status); return r.json(); }),
    import("./maplibre-gl-6.20.0.mjs").then((m) => { ml = m; }),
  ]);
  D = data;
  if (US) { CITIES = D.cities; CITIES.view = D.view; D = { areas: [], venues: [], place: { center: [-96, 38], zoom: 3, bearing: 0, min: 1.5 } }; }
  PLACE = D.place; BEARING = PLACE.bearing;
  const lm = PLACE.landmarks ? await fetch(BASE + "/landmarks.json").then((r) => r.json()).then((x) => x.landmarks).catch(() => []) : [];
  perf.dataMs = performance.now() - T0;
  V = D.venues.map(([name, lat, lon, addr, area, deals], i) => ({ i, name, lat, lon, addr, area, deals, lname: name.toLowerCase(), hits: [], st: 0 }));
  const areaSel = $("area");
  if (TOOLS) areaSel.innerHTML = '<option value="">All of NYC</option>' + D.boroughs.map((b, bi) => {
    const opts = D.areas.map((a, ai) => [a, ai]).filter(([a]) => a[1] === bi).sort((x, y) => x[0][0].localeCompare(y[0][0]));
    return opts.length ? `<optgroup label="${esc(b)}"><option value="b:${esc(b.toLowerCase().replace(/ /g, "-"))}">All of ${esc(b)}</option>${opts.map(([a, ai]) => `<option value="a:${ai}">${esc(a[0])}</option>`).join("")}</optgroup>` : "";
  }).join("");

  S.threeD = !US && !weakGPU();
  map = new ml.Map({ container: "map", style, center: PLACE.center, zoom: PLACE.zoom, maxBounds: PLACE.bounds, minZoom: PLACE.min ?? 9.5, maxZoom: 18.5,
    pitch: S.threeD && REDUCED ? PITCH : 0, bearing: S.threeD && REDUCED ? BEARING : 0, maxPitch: 70, hash: false,
    // OpenFreeMap, OpenMapTiles and OpenStreetMap credits come from the tiles' own TileJSON; these are the rest
    attributionControl: { compact: true, customAttribution: ["OSM data: ODbL", PLACE.credit].filter(Boolean).join(" · ") },
    cooperativeGestures: true, fadeDuration: REDUCED ? 0 : 200 });
  window.__map = map;                              // for the browser check (tests); holds nothing private
  map.addControl(new ml.NavigationControl({ visualizePitch: true, showCompass: true }), "bottom-right");
  popup = new ml.Popup({ className: "card", closeButton: true, closeOnClick: false, maxWidth: "340px", offset: 14, focusAfterOpen: true });
  hoverPopup = new ml.Popup({ className: "card", closeButton: false, closeOnClick: false, maxWidth: "340px", offset: 14, focusAfterOpen: false });
  popup.on("close", () => { S.sel = null; });

  const btns = document.createElement("div"); btns.className = "mapbtns";
  btns.innerHTML = '<button type=button class=mapbtn id=dim aria-pressed=true>3D</button>';
  $("map").appendChild(btns);
  const mc = document.createElement("div"); mc.className = "mcard"; mc.id = "mcard"; mc.hidden = true; mc.setAttribute("role", "dialog");
  $("app").appendChild(mc);
  tagEl = document.createElement("div"); tagEl.className = "tag"; tagEl.hidden = true; tagEl.setAttribute("aria-hidden", "true");
  $("map").appendChild(tagEl);

  map.on("load", async () => {
    perf.loadMs = performance.now() - T0;
    addLayers(lm);
    setThreeD(S.threeD, false);
    recompute();
    if (US) { addCounts(); fitCountry(); if (answer) drawAnswer(); }
    retheme(lm);
    const qs = new URLSearchParams(location.search);
    const n = qs.get("n"), b = qs.get("b");
    if (US) { /* no areas to open at */ }
    else if (n) { const ai = D.areas.findIndex((a) => a[2] === n); if (ai >= 0) { if (TOOLS) areaSel.value = `a:${ai}`; jump(`a:${n}`, false); } }
    else if (b) { if (TOOLS) areaSel.value = `b:${b}`; jump(`b:${b}`, false); }
    else if (S.threeD && !REDUCED) map.easeTo({ pitch: PITCH, bearing: BEARING, zoom: PLACE.zoom + 0.4, duration: 1600 });
    if (PLACE.outlines) fetch(BASE + "/areas.json").then((r) => r.json()).then((g) => { areas = g; map.getSource("nta")?.setData(g); areasLoaded = true; }).catch(() => {});
    map.once("idle", async () => {
      perf.firstIdleMs = performance.now() - T0;
      if (S.threeD && !REDUCED) {                 // a slow GPU gets the flat map: measure frames during a short glide
        const glide = map.easeTo({ bearing: map.getBearing() + 6, duration: 1400 });
        perf.fps3d = Math.round(await watchFrames(1400));
        if (perf.fps3d < 20) { setThreeD(false); hint("Switched to the flat 2D map to keep things quick.", 4000); }
      }
    });
  });
  map.on("moveend", renderList);
  map.on("mousemove", onMove);
  map.on("mouseout", () => { setHoverPin(null); showTag(null, ""); hoverPopup.remove(); highlightArea(null); hoverBuilding(null); highlightLandmark(""); });
  map.on("click", onClick);
  map.on("dragstart", () => showTag(null, ""));

  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeCard(); if (S.pick) setPick(false); } });
  setInterval(recompute, 60000);                   // "on now" moves with the clock
  $("dim").addEventListener("click", () => setThreeD(!S.threeD));
  if (!US) for (const r of document.getElementsByName("fd")) r.addEventListener("change", recompute);
  if (TOOLS) controls(areaSel);
}

// the filters of /nyc
function controls(areaSel) {
  $("q").addEventListener("input", (e) => { S.q = e.target.value; recompute(); });
  for (const r of document.querySelectorAll("input[name=when]")) r.addEventListener("change", (e) => {
    S.when = e.target.value; $("day").disabled = S.when !== "any"; if (S.when !== "any") { S.day = ""; $("day").value = ""; } recompute();
  });
  $("day").addEventListener("change", (e) => { S.day = e.target.value; recompute(); });
  $("price").addEventListener("change", (e) => { S.price = +e.target.value || 0; recompute(); });
  areaSel.addEventListener("change", (e) => { if (e.target.value) { jump(e.target.value.startsWith("a:") ? e.target.value : e.target.value); } else { map.easeTo({ center: PLACE.center, zoom: PLACE.zoom, duration: REDUCED ? 0 : 900 }); history.replaceState(null, "", BASE); } });
  $("filters").addEventListener("submit", (e) => e.preventDefault());
  $("pick").addEventListener("click", () => setPick(!S.pick));
  $("locate").addEventListener("click", () => {
    if (!navigator.geolocation) { hint("This browser cannot share a location. Tap the map to set your spot instead.", 5000); return setPick(true); }
    hint("Finding you…", 0);
    navigator.geolocation.getCurrentPosition(
      (p) => {
        const ll = [p.coords.longitude, p.coords.latitude];
        if (ll[0] < PLACE.bounds[0][0] || ll[0] > PLACE.bounds[1][0] || ll[1] < PLACE.bounds[0][1] || ll[1] > PLACE.bounds[1][1]) {
          hint(`You look to be outside ${PLACE.name}. Tap the map to set a spot instead.`, 5000); return setPick(true);
        }
        setYou(ll, "gps");
      },
      () => { hint("No location shared. Tap the map where you are instead.", 5000); setPick(true); },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 });
  });
  $("list").addEventListener("click", (e) => { const b = e.target.closest(".item"); if (b) focusVenue(V[+b.dataset.i]); });
  $("list").addEventListener("mouseover", (e) => { const b = e.target.closest(".item"); if (b && map.getSource("deals")) setHoverPin(+b.dataset.i); });
  $("list").addEventListener("mouseleave", () => setHoverPin(null));
}

start().catch((err) => {
  console.error(err);
  document.documentElement.classList.remove("js");  // no map: the page's own lists stand
  for (const id of SHOWN) if ($(id)) $(id).hidden = true;
});
