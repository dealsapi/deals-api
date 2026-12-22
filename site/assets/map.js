// dealsapi.dev/nyc: the NYC deals map. Built by dealfinder/geopages.py with /nyc/deals.json (each morning).
// Privacy: every filter, distance and sort runs here, in the browser. The visitor's position (from "Use my location"
// or a tap on the map) is kept in this page's memory only: never sent, never stored. The only other host contacted
// is the map tile service (OpenFreeMap). No cookies, no storage, no analytics.
import * as ml from "./maplibre-gl-6.20.0.mjs";

const T0 = performance.now();
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
const STYLE_URL = "https://tiles.openfreemap.org/styles/dark";
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const NYC = { center: [-73.982, 40.733], zoom: 12.2, bounds: [[-74.42, 40.42], [-73.55, 41.02]] };
const PITCH = 55, BEARING = 29;                    // 29 degrees: Manhattan's avenues run up the screen
const perf = (window.__mapPerf = { t0: T0 });

document.documentElement.classList.add("js");
for (const id of ["map", "filters", "grab", "count", "list"]) $(id).hidden = false;

const S = { when: "now", kinds: new Set(), day: "", price: 0, q: "", you: null, pick: false, threeD: true, sel: null };
let D, V = [], map, popup, hoverPopup, youMarker, tagEl, areasLoaded = false;

// ---- New York time (whatever the visitor's own time zone) -------------------------------------------------------
function nyNow() {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short",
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
  if (S.kinds.size && !x.k.some((k) => S.kinds.has(k))) return 0;
  if (S.price && !(x.p !== null && x.p <= S.price)) return 0;
  return st;
}
function recompute() {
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

// ---- ordering: what a person wants at the top of a happy-hour list ----------------------------------------------
// tier 0 happy hours on now (ending soonest first), 1 happy hours later today (earliest first), 2 other specials on
// now (ending soonest), 3 other specials later today, 4 everything that runs all day / "during opening hours" or on
// another day. Ties: a stated price first, then the lower price, then the name.
// Minutes until a deal that is on now ends (null: no end time).
function minsLeft(x, now) {
  const s = mins(x.s), e = mins(x.e);
  if (e === null) return null;
  const end = s !== null && e <= s && now.min >= s ? e + 1440 : e;               // tonight's late one, past midnight
  return end - now.min;
}
const LAST_CALL = 15;                     // minutes: a deal about to end goes below the others on now, still listed
function rankKey(x, st, now) {
  const s = mins(x.s), e = mins(x.e), allDay = s === null && e === null, hh = x.k.includes("hh");
  let tier, last = 0, t = 0;
  if (allDay || st === 1) tier = 4;
  else if (st === 3) {
    tier = hh ? 0 : 2;
    const left = minsLeft(x, now);
    t = left ?? 1440;
    last = left !== null && left <= LAST_CALL ? 1 : 0;
  } else { tier = hh ? 1 : 3; t = (s ?? 0) - now.min; }
  if (tier === 4 && S.when === "any") tier = hh ? 0 : 2;                         // any day: happy hours still lead
  return [tier, last, t, x.p === null ? 1 : 0, x.p ?? 0];
}
function cmpKey(a, b) { for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return a[i] - b[i]; return 0; }
// with a position: distance, with each tier worth a quarter mile, so a happy hour on now a few blocks further still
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
  if (!map) return;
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
  $("grabtext").textContent = $("panel").classList.contains("open") ? "Show map" : `Show list (${vis.length})`;
  $("list").innerHTML = vis.slice(0, LIST_MAX).map((v) => {
    const [x, st] = v.hits[0];
    return `<li><button type=button class=item data-i="${v.i}"><span class=nm>${esc(v.name)}</span><span class=ds>${esc(distText(v))}</span>
<span class=dt>${badge(x, st)} ${esc(x.t)}${x.pt && x.pt !== "See deal" ? " · " + esc(x.pt) : ""}${v.hits.length > 1 ? ` · +${v.hits.length - 1} more` : ""}</span></button></li>`;
  }).join("") + (vis.length > LIST_MAX ? `<li class=more>And ${vis.length - LIST_MAX} more places: zoom in to see them.</li>` : "");
}

// ---- the deal card ----------------------------------------------------------------------------------------------
function cardHTML(v) {
  const area = D.areas[v.area];
  const rows = v.hits.slice(0, 5).map(([x, st]) => `<li><div>${badge(x, st)}</div><div><span class=t>${esc(x.t)}</span>${x.pt && x.pt !== "See deal" ? `<span class=pr>${esc(x.pt)}</span>` : ""}</div>
<div class=h>${esc(x.h)}</div>${x.c ? `<div class=c>${esc(x.c)}</div>` : ""}<div class=links><a href="${esc(x.u)}" target=_blank rel="noopener nofollow">The venue's own page</a></div></li>`).join("");
  const more = v.hits.length > 5 ? `<li class=c>And ${v.hits.length - 5} more at this place.</li>` : "";
  const page = area && area[2] ? `<a href="/nyc/${esc(area[2])}">All deals in ${esc(area[0])}</a>` : "";
  return `<h2>${esc(v.name)}</h2><p class=meta>${esc(v.addr || (area ? area[0] : ""))}${S.you ? " · " + esc(distText(v)) : ""}</p><ul>${rows}${more}</ul>
<div class=links>${page}<span class=c>Last checked ${esc(v.hits[0][0].ck)}. The venue's page is the final word.</span></div>`;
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
  if (small) setSheet(false);
}

// ---- the map's look: OpenFreeMap's dark style, warmed ------------------------------------------------------------
const C = { land: "#1f0c14", resid: "#241019", park: "#27141a", water: "#120c1d", bld: "#2e1520", minor: "#3a1c27",
  major: "#5b2c39", motor: "#7d3a46", rail: "#3a2230", label: "#c7a39f", halo: "#1b0a11", wlabel: "#7c6aa0", bound: "#55303d" };
function warm(style) {
  style.layers = style.layers.filter((l) => !/oneway/.test(l.id));
  for (const l of style.layers) {
    const p = (l.paint ||= {}), id = l.id;
    delete p["fill-pattern"];                       // the dark sprite lacks some patterns; flat colour instead
    if (id === "background") p["background-color"] = C.land;
    else if (/^water$|^waterway/.test(id)) p[l.type === "line" ? "line-color" : "fill-color"] = C.water;
    else if (/park|wood|glacier|ice/.test(id)) p["fill-color"] = C.park;
    else if (/residential/.test(id)) p["fill-color"] = C.resid;
    else if (id === "building") { p["fill-color"] = C.bld; p["fill-outline-color"] = C.minor; }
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
  const h = $("hint"); h.textContent = text; h.hidden = !text;
  clearTimeout(hintTimer); if (ms) hintTimer = setTimeout(() => (h.hidden = true), ms);
}
function setPick(on) {
  S.pick = on; $("pick").setAttribute("aria-pressed", String(on));
  map.getCanvas().style.cursor = on ? "crosshair" : "";
  hint(on ? "Tap the map where you are" : "", 0);
  if (on && innerWidth < 900) setSheet(false);
}
function setSheet(open) {
  $("panel").classList.toggle("open", open);
  $("grab").setAttribute("aria-expanded", String(open));
  renderList();
}

// ---- jumping to a place -----------------------------------------------------------------------------------------
function fitVenues(vs) {
  if (!vs.length) return;
  const b = new ml.LngLatBounds([vs[0].lon, vs[0].lat], [vs[0].lon, vs[0].lat]);
  for (const v of vs) b.extend([v.lon, v.lat]);
  const wide = innerWidth >= 900;
  map.fitBounds(b, { padding: wide ? { top: 60, bottom: 60, left: 60, right: 80 } : { top: 40, bottom: innerHeight * 0.4, left: 30, right: 70 },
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
    history.replaceState(null, "", a ? `/nyc?${a}` : "/nyc");
  }
}

// ---- hover and tap: pins, landmarks, buildings, neighbourhoods ----------------------------------------------------
let hoverId = null, hoverArea = null, hoverLm = null, raf = 0;
function setHoverPin(id) {
  if (hoverId === id) return;
  if (hoverId !== null) map.setFeatureState({ source: "deals", id: hoverId }, { hover: false });
  hoverId = id;
  if (id !== null) map.setFeatureState({ source: "deals", id }, { hover: true });
  for (const el of document.querySelectorAll(".item.hi")) el.classList.remove("hi");
  if (id !== null) document.querySelector(`.item[data-i="${id}"]`)?.classList.add("hi");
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
    const pt = e.point;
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
  if (S.pick) { setPick(false); setYou([e.lngLat.lng, e.lngLat.lat], "tap"); return; }
  const pin = map.queryRenderedFeatures(e.point, { layers: ["pins"] })[0];
  if (pin) { const v = V[pin.id]; openCard(v, true); setHoverPin(v.i); if (innerWidth < 900) setSheet(false); return; }
  const cl = map.queryRenderedFeatures(e.point, { layers: ["clusters"] })[0];
  if (cl) {
    map.getSource("deals").getClusterExpansionZoom(cl.properties.cluster_id).then((z) =>
      map.easeTo({ center: cl.geometry.coordinates, zoom: Math.min(z + 0.3, 17), duration: REDUCED ? 0 : 600 }));
    return;
  }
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

// ---- layers -------------------------------------------------------------------------------------------------------
function addLayers(lm) {
  // overlays go above roads and buildings, under the street and place labels (the first symbol layer is the water
  // labels', which sit under everything else)
  const firstLabel = map.getStyle().layers.find((l) => l.type === "symbol" && !/water/.test(l.id))?.id;
  map.addSource("nta", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "nta-hit", type: "fill", source: "nta", paint: { "fill-opacity": 0, "fill-color": "#000" } }, firstLabel);
  map.addLayer({ id: "nta-glow", type: "fill", source: "nta", filter: ["==", ["get", "g"], ""], paint: { "fill-color": "#ff5a4e", "fill-opacity": 0.2 } }, firstLabel);
  map.addLayer({ id: "nta-line", type: "line", source: "nta", filter: ["==", ["get", "g"], ""],
    paint: { "line-color": "#ff8a7e", "line-width": ["interpolate", ["linear"], ["zoom"], 10, 2, 15, 4], "line-blur": 1.5 } }, firstLabel);
  map.addLayer({ id: "b3d", type: "fill-extrusion", source: "openmaptiles", "source-layer": "building", minzoom: 13,
    paint: { "fill-extrusion-color": ["interpolate", ["linear"], ["coalesce", ["get", "render_height"], 10], 0, "#2c1420", 60, "#3b1a28", 200, "#4f2535"],
      "fill-extrusion-height": ["interpolate", ["linear"], ["zoom"], 13, 0, 14, ["coalesce", ["get", "render_height"], 10]],
      "fill-extrusion-base": ["coalesce", ["get", "render_min_height"], 0], "fill-extrusion-opacity": 0.88 } }, firstLabel);
  map.addSource("bhover", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "bhover", type: "fill-extrusion", source: "bhover",
    paint: { "fill-extrusion-color": "#f6b38a", "fill-extrusion-height": ["coalesce", ["get", "render_height"], 10],
      "fill-extrusion-base": ["coalesce", ["get", "render_min_height"], 0], "fill-extrusion-opacity": 0.9 } }, firstLabel);
  map.addLayer({ id: "poi-hit", type: "circle", source: "openmaptiles", "source-layer": "poi", minzoom: 14.5,
    paint: { "circle-radius": 10, "circle-opacity": 0 } });
  const shapes = landmarkShapes(lm);
  map.addSource("lm-solid", { type: "geojson", data: shapes.solid });
  map.addSource("lm-flat", { type: "geojson", data: shapes.flat });
  map.addSource("lm-pts", { type: "geojson", data: shapes.pts });
  map.addLayer({ id: "lm-flat", type: "fill", source: "lm-flat", paint: { "fill-color": "#f6b38a", "fill-opacity": 0.08, "fill-outline-color": "#f6b38a" } }, firstLabel);
  const ext = (id, color, filter) => map.addLayer({ id, type: "fill-extrusion", source: "lm-solid", ...(filter ? { filter } : {}),
    paint: { "fill-extrusion-color": color, "fill-extrusion-height": ["get", "top"], "fill-extrusion-base": ["get", "base"], "fill-extrusion-opacity": 0.95 } });
  ext("lm-solid", ["interpolate", ["linear"], ["get", "top"], 0, "#9b5a52", 120, "#d98a6c", 400, "#f6c39c"]);
  ext("lm-hi", "#ff6a5c", ["==", ["get", "name"], ""]);
  map.addLayer({ id: "lm-label", type: "symbol", source: "lm-pts", minzoom: 11,
    filter: ["any", ["==", ["get", "big"], 1], [">=", ["zoom"], 12.5]],
    layout: { "text-field": ["get", "name"], "text-font": ["Noto Sans Bold"], "text-size": 11.5, "text-offset": [0, 1.1], "text-anchor": "top",
      "text-max-width": 8, "text-optional": true },
    paint: { "text-color": "#f6c7a6", "text-halo-color": "#1b0a11", "text-halo-width": 1.6 } });
  map.addSource("deals", { type: "geojson", data: { type: "FeatureCollection", features: [] }, cluster: true, clusterMaxZoom: 14,
    clusterRadius: 44, clusterProperties: { on: ["+", ["case", ["==", ["get", "st"], 3], 1, 0]] } });
  map.addLayer({ id: "clusters", type: "circle", source: "deals", filter: ["has", "point_count"],
    paint: { "circle-color": ["case", [">", ["get", "on"], 0], "#ff5a4e", "#f6b38a"],
      "circle-radius": ["step", ["get", "point_count"], 15, 10, 19, 40, 24, 120, 30],
      "circle-stroke-width": 5, "circle-stroke-color": ["case", [">", ["get", "on"], 0], "rgba(255,90,78,.28)", "rgba(246,179,138,.28)"] } });
  map.addLayer({ id: "cluster-n", type: "symbol", source: "deals", filter: ["has", "point_count"],
    layout: { "text-field": ["get", "point_count_abbreviated"], "text-font": ["Noto Sans Bold"], "text-size": 13, "text-allow-overlap": true },
    paint: { "text-color": "#2a0e17" } });
  const pinColor = ["match", ["get", "st"], 3, "#ff5a4e", 2, "#f6b38a", "#c98f99"];
  map.addLayer({ id: "pins-glow", type: "circle", source: "deals", filter: ["!", ["has", "point_count"]],
    paint: { "circle-color": pinColor, "circle-blur": 0.9, "circle-opacity": ["case", ["boolean", ["feature-state", "hover"], false], 0.75, 0.3],
      "circle-radius": ["case", ["boolean", ["feature-state", "hover"], false], 26, 13] } });
  map.addLayer({ id: "pins", type: "circle", source: "deals", filter: ["!", ["has", "point_count"]],
    paint: { "circle-color": pinColor, "circle-radius": ["case", ["boolean", ["feature-state", "hover"], false], 10, 7],
      "circle-stroke-width": ["case", ["boolean", ["feature-state", "hover"], false], 3, 2],
      "circle-stroke-color": ["case", ["boolean", ["feature-state", "hover"], false], "#fff6ec", "#1b0a11"] } });
}

// ---- start --------------------------------------------------------------------------------------------------------
async function start() {
  const [style, data, lm] = await Promise.all([
    fetch(STYLE_URL).then((r) => r.json()).then(warm),
    fetch("/nyc/deals.json").then((r) => { if (!r.ok) throw new Error("deals " + r.status); return r.json(); }),
    fetch("/nyc/landmarks.json").then((r) => r.json()).then((x) => x.landmarks).catch(() => []),
  ]);
  perf.dataMs = performance.now() - T0;
  D = data;
  V = D.venues.map(([name, lat, lon, addr, area, deals], i) => ({ i, name, lat, lon, addr, area, deals, lname: name.toLowerCase(), hits: [], st: 0 }));
  const areaSel = $("area");
  areaSel.innerHTML = '<option value="">All of NYC</option>' + D.boroughs.map((b, bi) => {
    const opts = D.areas.map((a, ai) => [a, ai]).filter(([a]) => a[1] === bi).sort((x, y) => x[0][0].localeCompare(y[0][0]));
    return opts.length ? `<optgroup label="${esc(b)}"><option value="b:${esc(b.toLowerCase().replace(/ /g, "-"))}">All of ${esc(b)}</option>${opts.map(([a, ai]) => `<option value="a:${ai}">${esc(a[0])}</option>`).join("")}</optgroup>` : "";
  }).join("");

  S.threeD = !weakGPU();
  map = new ml.Map({ container: "map", style, center: NYC.center, zoom: NYC.zoom, maxBounds: NYC.bounds, minZoom: 9.5, maxZoom: 18.5,
    pitch: S.threeD && REDUCED ? PITCH : 0, bearing: S.threeD && REDUCED ? BEARING : 0, maxPitch: 70, hash: false,
    // OpenFreeMap, OpenMapTiles and OpenStreetMap credits come from the tiles' own TileJSON; these are the rest
    attributionControl: { compact: true, customAttribution: "OSM data: ODbL · Neighbourhoods: NYC Dept. of City Planning · Landmarks: Wikidata (CC0)" },
    cooperativeGestures: false, fadeDuration: REDUCED ? 0 : 200 });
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
    const qs = new URLSearchParams(location.search);
    const n = qs.get("n"), b = qs.get("b");
    if (n) { const ai = D.areas.findIndex((a) => a[2] === n); if (ai >= 0) { areaSel.value = `a:${ai}`; jump(`a:${n}`, false); } }
    else if (b) { areaSel.value = `b:${b}`; jump(`b:${b}`, false); }
    else if (S.threeD && !REDUCED) map.easeTo({ pitch: PITCH, bearing: BEARING, zoom: 12.6, duration: 1600 });
    fetch("/nyc/areas.json").then((r) => r.json()).then((g) => { map.getSource("nta").setData(g); areasLoaded = true; }).catch(() => {});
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

  // controls
  for (const c of document.querySelectorAll(".chips input:checked")) S.kinds.add(c.value);   // "Happy hour" starts on
  $("dim").addEventListener("click", () => setThreeD(!S.threeD));
  $("q").addEventListener("input", (e) => { S.q = e.target.value; recompute(); });
  for (const r of document.querySelectorAll("input[name=when]")) r.addEventListener("change", (e) => {
    S.when = e.target.value; $("day").disabled = S.when !== "any"; if (S.when !== "any") { S.day = ""; $("day").value = ""; } recompute();
  });
  for (const c of document.querySelectorAll(".chips input")) c.addEventListener("change", (e) => {
    e.target.checked ? S.kinds.add(e.target.value) : S.kinds.delete(e.target.value); recompute();
  });
  $("day").addEventListener("change", (e) => { S.day = e.target.value; recompute(); });
  $("price").addEventListener("change", (e) => { S.price = +e.target.value || 0; recompute(); });
  areaSel.addEventListener("change", (e) => { if (e.target.value) { jump(e.target.value.startsWith("a:") ? e.target.value : e.target.value); if (innerWidth < 900) setSheet(false); } else { map.easeTo({ center: NYC.center, zoom: NYC.zoom, duration: REDUCED ? 0 : 900 }); history.replaceState(null, "", "/nyc"); } });
  $("filters").addEventListener("submit", (e) => e.preventDefault());
  $("pick").addEventListener("click", () => setPick(!S.pick));
  $("locate").addEventListener("click", () => {
    if (!navigator.geolocation) { hint("This browser cannot share a location. Tap the map to set your spot instead.", 5000); return setPick(true); }
    hint("Finding you…", 0);
    navigator.geolocation.getCurrentPosition(
      (p) => {
        const ll = [p.coords.longitude, p.coords.latitude];
        if (ll[0] < NYC.bounds[0][0] || ll[0] > NYC.bounds[1][0] || ll[1] < NYC.bounds[0][1] || ll[1] > NYC.bounds[1][1]) {
          hint("You look to be outside New York City. Tap the map to set a spot instead.", 5000); return setPick(true);
        }
        setYou(ll, "gps");
      },
      () => { hint("No location shared. Tap the map where you are instead.", 5000); setPick(true); },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 });
  });
  $("grab").addEventListener("click", () => setSheet(!$("panel").classList.contains("open")));
  // on a phone the closed sheet does not show the panel's foot: open it before going to the section
  document.querySelector('a[href="#for-ai-assistants"]')?.addEventListener("click", (ev) => {
    ev.preventDefault();
    setSheet(true);
    $("for-ai-assistants").scrollIntoView();
  });
  $("list").addEventListener("click", (e) => { const b = e.target.closest(".item"); if (b) focusVenue(V[+b.dataset.i]); });
  $("list").addEventListener("mouseover", (e) => { const b = e.target.closest(".item"); if (b && map.getSource("deals")) setHoverPin(+b.dataset.i); });
  $("list").addEventListener("mouseleave", () => setHoverPin(null));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeCard(); if (S.pick) setPick(false); } });
  setInterval(recompute, 60000);                   // "on now" moves with the clock
}

start().catch((err) => {
  console.error(err);
  document.documentElement.classList.remove("js");  // fall back to the static lists under the heading
  for (const id of ["map", "filters", "grab", "count", "list"]) $(id).hidden = true;
});
