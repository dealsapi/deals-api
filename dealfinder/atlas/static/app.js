/* Dealfinder /app: asks GET /v2/deals and draws the answer. No framework, no build step, no third-party code.
   Every string from the server is written with textContent; links are limited to http(s).
   The home page of dealsapi.dev runs this same file (dealfinder/near.py): its form names the API's address in data-api.
   There nothing is asked at load, and nothing is kept: no local storage, no place in the address bar. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var els = {
    where: $("where"), locate: $("locate"), place: $("place"), q: $("q"), status: $("status"), results: $("results"),
    more: $("more"), different: $("different"), reset: $("reset"), placeLine: $("place-line"), placeBar: $("place-bar"),
    share: $("share"), shareOut: $("share-out"), also: $("also"), alsoHead: $("also-head"),
    hint: $("hint"), matchHead: $("match-head"), chainsBox: $("chains-box"), chainsSum: $("chains-sum"), chains: $("chains"),
    fartherHead: $("farther-head"), farther: $("farther"), againHead: $("again-head"), again: $("again"),
    nearestHead: $("nearest-head"), nearest: $("nearest"), around: $("around"),
    placesHead: $("places-head"), places: $("places"), altsHead: $("alts-head"), alts: $("alts"), otherHead: $("other-head"), other: $("other"), menuHead: $("menu-head"), menu: $("menu"),
    chips: Array.prototype.slice.call(document.querySelectorAll(".chip"))
  };
  var GATES = {
    app: "app only", loyalty: "rewards members", code: "needs a code", dine_in: "dine-in", pickup_only: "pickup only",
    delivery_only: "delivery only", min_spend: "minimum spend", new_customer: "new customers", student: "students",
    senior: "seniors", military: "military", kids: "kids", bar_only: "at the bar", membership: "members only",
    card: "card holders"
  };
  var BADGE_GATES = ["app", "loyalty", "code", "min_spend", "new_customer", "membership", "card", "student", "senior",
    "military", "kids", "delivery_only", "pickup_only"];   // dine-in and at-the-bar go in the small print, not a badge
  var HOST = els.where.dataset.api || "";                       // set on the home page only
  var API = "/v2/deals";
  var MAX_SHOWN = 600;          // ids sent as exclude by "Show more" (the most the API keeps)
  // "Show more" looks out to about 2, 3, 5, 10, then 25 miles; past REST_M, the most /v2/deals takes, the tool is asked
  var REST_M = 8000, STEPS_M = [3219, 4828, REST_M, 16093, 40234];
  var SHORT = 10, WIDE_MS = 4000;     // a first page with fewer rows is asked again out to 3 miles, if that comes in this time
  var RETRY_5XX_MS = 3000;
  // cur: the query string of the request on screen (re-run by polls and "Try again"); next: the server's "next page"
  // query; radius: how far the answer on screen looked, in metres; paged: "Show more" was used; pin: a label the user picked for this lat/lon; sig: what the lists show
  var state = { lat: null, lon: null, label: "", pin: "", placeText: "", chip: "", seq: 0, timer: null, started: 0, shown: [],
    tick: null, cur: "", next: "", radius: 0, paged: false, sig: "", imperial: true };

  // ---------- small helpers ----------
  function store(key, value) {
    if (HOST) { return null; }
    try {
      if (value === undefined) { return JSON.parse(localStorage.getItem(key) || "null"); }
      localStorage.setItem(key, JSON.stringify(value));
    } catch (e) { /* private mode or storage full: the page still works */ }
    return null;
  }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }
  function httpUrl(u) {
    try {
      var p = new URL(String(u));
      return (p.protocol === "http:" || p.protocol === "https:") ? p.href : null;
    } catch (e) { return null; }
  }
  function hostOf(u) {
    try { return new URL(u).hostname.replace(/^www\./, ""); } catch (e) { return "source"; }
  }
  function query() {
    return [state.chip, els.q.value.trim()].filter(Boolean).join(" ");
  }
  function far(m) {                                              // 2400 -> "1.5 mi" / "2.4 km"
    return state.imperial ? (m / 1609.34).toFixed(1) + " mi" : (m / 1000).toFixed(1) + " km";
  }
  function step(m) {                                             // the next wider circle; the same one when there is none
    return STEPS_M.filter(function (s) { return s > m * 1.05; })[0] || m;
  }
  function widen(qs, m) {
    var p = new URLSearchParams(qs);
    p.set("radius_m", m);
    return p.toString();
  }
  // the thing asked for, farther away or on another day (the other alternatives are other things)
  function same(res) { return (res.alternatives || []).filter(function (d) { return d.alt === "next_on" || d.alt === "farther"; }); }
  function rows(res) { return (res.deals || []).length + (res.chains || []).length; }
  // the server's own sentences, for a reader in the US: miles, and "center". The API's answer is not touched
  function said(s) {
    if (!state.imperial) { return String(s || ""); }
    return String(s || "").replace(/(\d+(?:\.\d+)?) km\b/g, function (_, n) { return far(n * 1000); }).replace(/\b(its|the) centre\b/g, "$1 center");
  }
  function hasPlace() { return state.lat !== null || !!state.placeText; }
  function money(p, d) {                                         // 9 -> "$9", 10.5 -> "$10.50"; the deal's own currency sign
    var sym = { CAD: "CA$", AUD: "A$", NZD: "NZ$", GBP: "£", EUR: "€", MXN: "MX$" }[d && d.currency] || "$";
    return p === 0 ? "free" : sym + (p % 1 ? p.toFixed(2) : String(p));
  }

  // ---------- status box ----------
  // opts: true (spinner) or {spin, progress: true | {done, total}, actions: [{label, fn}]}
  function setStatus(kind, title, sub, opts) {
    opts = opts === true ? { spin: true } : (opts || {});
    var acts = opts.actions || [];
    var key = title ? JSON.stringify([kind, title, sub || "", !!opts.spin, !!opts.progress]) : "";
    var bar = els.status.querySelector("progress");
    if (key && !acts.length && els.status.dataset.key === key) {  // same message (a poll): only move the bar
      if (bar) { setProgress(bar, opts.progress); }
      return;
    }
    title = said(title); sub = said(sub);
    els.status.textContent = "";
    els.status.dataset.key = acts.length ? "" : key;
    if (!title) { return; }
    var box = el("div", "box" + (kind ? " " + kind : ""));
    if (opts.spin) { box.appendChild(el("span", "spinner")).setAttribute("aria-hidden", "true"); }
    var body = el("div", "body");
    body.appendChild(el("span", "title", title));
    if (sub) { body.appendChild(el("span", "sub", sub)); }
    if (opts.progress) {
      bar = el("progress", "bar");
      bar.setAttribute("aria-label", "Search progress");
      setProgress(bar, opts.progress);
      body.appendChild(bar);
    }
    if (acts.length) {
      var row = el("div", "acts");
      acts.forEach(function (a) {
        var b = el("button", "btn small", a.label);
        b.type = "button";
        b.addEventListener("click", a.fn);
        row.appendChild(b);
      });
      body.appendChild(row);
    }
    box.appendChild(body);
    els.status.appendChild(box);
  }
  function setProgress(bar, p) {                                 // no numbers: an indeterminate bar
    if (p && typeof p.done === "number" && p.total > 0) {
      bar.max = p.total;
      bar.value = Math.max(0, Math.min(p.total, p.done));
    } else { bar.removeAttribute("value"); }
  }

  // ---------- cards ----------
  function whenLine(d, fetchedAt) {
    var w = d.when || {};
    // a hedged status ("Mon, hours not listed") is drawn like the uncertain ones, not like a sure "on now"
    var p = el("p", "when " + (/^[a-z_]+$/.test(w.status || "") ? w.status : "") + (w.hedged ? " hedged" : ""));
    p.appendChild(el("span", "dot")).setAttribute("aria-hidden", "true");
    var t = el("span", "", w.text || "");
    p.appendChild(t);
    if (typeof w.minutes === "number" && (w.status === "on_now" || w.status === "starts_soon")) {
      p.dataset.at = String(fetchedAt + w.minutes * 60000);      // when it ends (on now) or starts (starts soon)
      p.dataset.kind = w.status;
      p.dataset.text = w.text || "";
    }
    return p;
  }
  function tickCountdowns() {
    var now = Date.now();
    Array.prototype.forEach.call(document.querySelectorAll(".when[data-at]"), function (p) {
      var left = Math.round((Number(p.dataset.at) - now) / 60000);
      var span = p.querySelector(".dot").nextSibling;
      if (p.dataset.kind === "on_now") {
        if (left <= 0) { span.textContent = "just ended"; p.className = "when later_today"; p.removeAttribute("data-at"); }
        else if (left <= 45) { span.textContent = "ends in " + left + " min"; p.classList.toggle("ending", left <= 20); }
      } else if (left <= 0) {
        span.textContent = "on now"; p.className = "when on_now"; p.removeAttribute("data-at");
      } else if (left <= 60) {
        span.textContent = "starts in " + left + " min";
      }
    });
  }
  // "2026-11-10T08:30-08:00" -> "tomorrow 8:30am" / "Thu 5pm" (read from the text: the place's wall clock, not this device's)
  function whenAsked(iso, nowIso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(iso)), n = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(nowIso));
    if (!m || !n) { return ""; }
    var day = Date.UTC(+m[1], +m[2] - 1, +m[3]), today = Date.UTC(+n[1], +n[2] - 1, +n[3]);
    var diff = Math.round((day - today) / 86400000);
    var name = diff === 0 ? "today" : diff === 1 ? "tomorrow" : (diff > 1 && diff < 7)
      ? ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][new Date(day).getUTCDay()] : shortDate(iso);
    var h = +m[4], mi = m[5];
    return name + " " + (h % 12 || 12) + (mi === "00" ? "" : ":" + mi) + (h < 12 ? "am" : "pm");
  }
  function shortDate(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
    return m ? ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][Number(m[2]) - 1] + " " + Number(m[3]) : "";
  }
  // how far: a walk time when it is walkable, a distance beyond 1.5 km
  function distanceText(v) {
    if (typeof v.distance_m === "number" && v.distance_m > 1500) { return "about " + far(v.distance_m) + " away"; }
    if (typeof v.walk_min === "number") { return v.walk_min + " min walk"; }
    return "";
  }
  // "why this is ranked here", in words: value first, then whatever pulled the score down
  function whyText(d) {
    var w = d.why || {}, bits = [], st = (d.when || {}).status;
    if (typeof w.value === "number") {
      bits.push(w.value >= 0.8 ? "Great value" : w.value >= 0.6 ? "Good value" : w.value >= 0.35 ? "Fair value" : "A small saving");
    }
    if (d.standing_menu) { bits.push("an everyday menu price, not a limited deal"); }
    var said = String((d.when || {}).text || "");
    if (w.time_fit < 0.9 && (st !== "unconfirmed" || /not listed/.test(said))) {
      bits.push(st === "conditional" ? "only on under a condition"
        : st === "unconfirmed" ? (/days (and hours )?not listed/.test(said) ? "the source does not say which days it runs" : "hours not fully listed")
          : (st === "on_now" || st === "on_then") ? (typeof (d.when || {}).minutes === "number" ? "ending soon" : "hours not fully listed")
            : "not on yet");
    }
    if (typeof w.below === "string") { bits.push("listed after " + w.below); }
    if (w.distance < 0.9) { bits.push(w.distance < 0.6 ? "a long way" : "a bit of a walk"); }
    if (w.trust < 0.9 && d.other_site) { bits.push("reported by another site"); }
    if (w.freshness < 0.9) { bits.push("not checked recently"); }
    if (w.intent_fit < 0.9) { bits.push("not exactly what you asked for"); }
    if (w.novelty < 0.9) { bits.push(d.shown_before ? "you have seen it before" : "you have seen this place before"); }
    if (!bits.length) { return ""; }
    return bits.join(", ") + "." + (typeof d.score === "number" ? " Score " + d.score.toFixed(2) + " of 1." : "");
  }
  // o.live: countdowns run; o.chainBadge: mark chain offers (not inside the chains section, where all of them are)
  function card(d, fetchedAt, o) {
    var v = d.venue || {};
    var w = d.when || {};
    var li = el("li", "card");
    li.dataset.id = String(d.id || "").slice(0, 8);             // remembered as shown, for a reload
    // 1. the offer
    li.appendChild(el("h2", "offer", d.title || ""));
    var mi = d.matched_item;
    if (mi && mi.name) {                                         // what was asked for, when the title is about something else
      li.appendChild(el("p", "summary", "Includes: " + mi.name + (typeof mi.price === "number" ? " (" + money(mi.price, d) + ")" : "")));
    }
    // 2. where, how far, and when
    var where = el("p", "where");
    where.appendChild(el("span", "venue", v.name || ""));
    var dist = distanceText(v);
    if (dist) { where.appendChild(el("span", "walk", dist)); }
    li.appendChild(where);
    var when = whenLine(d, o.live ? fetchedAt : NaN);
    var small = (d.gates || []).filter(function (g) { return g === "dine_in" || g === "bar_only"; }).map(function (g) { return GATES[g]; });
    // the standing schedule, unless the line already says it ("4-7pm, days not listed")
    if (w.schedule && w.status !== "other_day" && w.status !== "unconfirmed" && String(w.text || "").indexOf(w.schedule) < 0 &&
        !(/all day/.test(w.text || "") && /all day$/.test(w.schedule))) {
      small.unshift(w.schedule);
    }
    if (w.status === "conditional" && w.condition && String(w.text || "").indexOf(w.condition) < 0) { small.unshift(w.condition); }
    if (small.length) { when.appendChild(el("span", "sched", small.join(" · "))); }
    li.appendChild(when);
    if (d.summary) { li.appendChild(el("p", "summary", d.summary)); }

    var gates = (d.gates || []).filter(function (g) { return BADGE_GATES.indexOf(g) >= 0 && !(g === "code" && d.code); }).slice(0, 3);
    var chain = d.chain === true && o.chainBadge;
    // find mode: the row's own label when its group is not plainly "the thing you asked for, on now / later"
    var glabel = d.group && ["everyday", "menu_price", "whole_pie", "venue_match", "gated", "walk_in"].indexOf(d.group) >= 0 && d.label && !d.note ? d.label : "";
    if (gates.length || d.code || d.note || chain || d.shown_before || d.other_site || glabel || d.not_said) {
      var ul = el("ul", "badges");
      ul.setAttribute("aria-label", "Conditions");
      if (d.shown_before) { ul.appendChild(el("li", "badge note", "Shown before")); }
      if (d.other_site) { ul.appendChild(el("li", "badge note", "Reported by another site")); }
      if (d.not_said) { ul.appendChild(el("li", "badge note", d.not_said.charAt(0).toUpperCase() + d.not_said.slice(1))); }
      if (chain) { ul.appendChild(el("li", "badge chain", "Chain offer")); }
      if (d.code) { ul.appendChild(el("li", "badge code", "code " + d.code)); }
      if (d.note) { ul.appendChild(el("li", "badge note", d.note === "venue match" ? "Venue match: the deal does not name it" : d.note)); }
      if (glabel) { ul.appendChild(el("li", "badge note", glabel.charAt(0).toUpperCase() + glabel.slice(1))); }
      gates.forEach(function (g) { ul.appendChild(el("li", "badge", GATES[g])); });
      li.appendChild(ul);
    }

    // 3. how we know (the server's words, as they are), where to look, and why it is here
    var meta = el("div", "meta");
    var label = String(d.trust_label || "");
    if (d.not_said) { label = label.replace(/ it(?= \(|$)/, " the deal"); }     // "does not say halal ... mentions it": not the diet
    var checked = shortDate(d.last_checked);
    if (checked && !/(^|[\s,])checked /.test(label)) { label += (label ? " · " : "") + "last checked " + checked; }
    meta.appendChild(el("span", "trust" + (d.trust === "reported" ? " reported" : ""), label));
    var links = el("span", "links");
    var src = httpUrl((d.sources || [])[0]);
    if (src) {
      var a = el("a", "", "Source: " + hostOf(src));
      a.href = src; a.target = "_blank"; a.rel = "noopener noreferrer nofollow";
      links.appendChild(a);
    }
    if (typeof v.lat === "number" && typeof v.lon === "number") {
      var m = el("a", "", "Map");
      m.href = "https://www.openstreetmap.org/?mlat=" + v.lat + "&mlon=" + v.lon + "#map=18/" + v.lat + "/" + v.lon;
      m.target = "_blank"; m.rel = "noopener noreferrer";
      m.setAttribute("aria-label", "Map for " + (v.name || "this venue") + (v.addr ? ", " + v.addr : ""));
      links.appendChild(m);
    }
    meta.appendChild(links);
    var why = whyText(d);
    if (why) {
      var det = el("details", "why");
      det.appendChild(el("summary", "", "Why here?"));
      det.appendChild(el("p", "", why));
      meta.appendChild(det);
    }
    li.appendChild(meta);
    return li;
  }

  // ---------- the link for this search ----------
  function searchParams() {
    var p = new URLSearchParams();
    if (state.placeText) { p.set("place", state.placeText); }
    else if (state.lat !== null) { p.set("lat", state.lat.toFixed(3)); p.set("lon", state.lon.toFixed(3)); }   // about 100 m: a link gets shared
    var q = query();
    if (q) { p.set("q", q); }
    return p;
  }
  function syncUrl() {
    if (HOST) { return; }
    try { history.replaceState(null, "", location.pathname + "?" + searchParams().toString()); } catch (e) { /* file: or sandboxed */ }
  }

  // ---------- drawing an answer ----------
  function clearLists() {
    [els.results, els.also, els.chains, els.farther, els.again, els.alts, els.other, els.menu, els.nearest].forEach(function (n) { n.textContent = ""; });
    els.alsoHead.hidden = els.also.hidden = els.chainsBox.hidden = els.fartherHead.hidden = els.farther.hidden = true;
    els.nearestHead.hidden = els.nearest.hidden = els.around.hidden = true;
    els.altsHead.hidden = els.alts.hidden = true;
    els.otherHead.hidden = els.other.hidden = true;
    els.menuHead.hidden = els.menu.hidden = true;
    els.againHead.hidden = els.again.hidden = true;
    els.matchHead.hidden = els.hint.hidden = true;
    state.sig = "";
  }
  function signature(res) {
    var ids = function (rows) { return (rows || []).map(function (d) { return [d.id, (d.when || {}).text, d.trust_label]; }); };
    return JSON.stringify([ids(res.deals), ids(res.also), ids(res.chains), ids(res.farther ? [res.farther] : []), ids(res.alternatives), ids(res.nearby_other), ids(res.menu_prices), ids(res.nearest_local), res.match || 0,
      ids(res.again), (res.places || []).map(function (p) { return [p.name, p.distance_m, p.open]; })]);
  }
  // the first card still on screen and where it sits, so a refresh can put it back in the same spot
  function anchor() {
    if (!window.scrollY) { return null; }
    var cards = document.querySelectorAll(".card[data-id]");
    for (var i = 0; i < cards.length; i++) {
      var r = cards[i].getBoundingClientRect();
      if (r.bottom > 0) { return { id: cards[i].dataset.id, list: cards[i].parentNode.id, top: r.top, y: window.scrollY }; }
    }
    return { y: window.scrollY };
  }
  function restore(a) {
    if (!a) { return; }
    var same = null;
    if (a.id) {
      Array.prototype.forEach.call($(a.list).children, function (li) { if (!same && li.dataset.id === a.id) { same = li; } });
    }
    if (same) { window.scrollBy(0, same.getBoundingClientRect().top - a.top); }
    else { window.scrollTo(0, a.y); }
  }
  function everyday(d) { return d.group === "everyday" || d.group === "menu_price"; }
  function drawLists(res, fetchedAt, live) {
    var deals = res.deals || [], also = res.also || [], chains = res.chains || [], match = res.match;
    var o = { live: live, chainBadge: true };
    els.results.textContent = "";
    if (res.mode === "find" && !match) {                         // on the page everyday prices come after the deals
      deals = deals.filter(function (d) { return !everyday(d); }).concat(deals.filter(everyday));
    }
    var focusRows = match ? deals.filter(function (d) { return d.rank_tier === 0; }).length : 0;
    // find mode ("pizza", "lunch", "delivery deal"): the rows come in labelled groups; a heading with its count starts each
    var heads = {};
    (res.mode === "find" ? res.groups || [] : []).forEach(function (g) { heads[g.group] = g; });
    var lastGroup = null, like = same(res);
    var elsewhere = el("li", "sep", query().replace(/^./, function (c) { return c.toUpperCase(); }) + ", a bit farther or another day");
    if (res.far && deals.length) { els.results.appendChild(elsewhere); }
    deals.forEach(function (d, i) {
      if (match && i === focusRows && (i > 0 || !match.deals)) {   // the venue's own deals end here
        els.results.appendChild(el("li", "sep", focusRows ? "Other deals nearby" : "Deals nearby"));
      }
      if (res.mode === "find" && d.group && d.group !== lastGroup && heads[d.group]) {
        var g = heads[d.group];
        els.results.appendChild(el("li", "sep", said(g.label) + " (" + (g.total > g.n ? g.n + " of " + g.total : g.n) + ")"));
        lastGroup = d.group;
      }
      els.results.appendChild(card(d, fetchedAt, o));
    });
    if (like.length && !elsewhere.parentNode) { els.results.appendChild(elsewhere); }
    like.forEach(function (d) {
      var c = card(d, fetchedAt, o);
      if (/price/.test(d.label || "")) { c.insertBefore(el("p", "summary", said(d.label)), c.firstChild.nextSibling); }
      els.results.appendChild(c);
    });
    els.matchHead.hidden = !(match && match.venue);
    if (match && match.venue) {
      els.matchHead.textContent = (match.deals ? "At " : "No deals known for ") + match.venue;
    }
    els.also.textContent = "";
    also.forEach(function (d) { els.also.appendChild(card(d, fetchedAt, o)); });
    els.alsoHead.hidden = els.also.hidden = !also.length;
    els.alsoHead.textContent = deals.length ? "Not what you asked for, but on now" : "On now nearby";
    els.chains.textContent = "";
    chains.forEach(function (d) { els.chains.appendChild(card(d, fetchedAt, { live: live, chainBadge: false })); });
    els.chainsBox.hidden = !chains.length;
    els.chainsSum.textContent = "Chain offers nearby (" + chains.length + ")";
    // places of the asked kind with no deal known (find mode, thin answers): NOT deals, one quiet line each
    var places = HOST ? [] : res.places || [];
    els.places.textContent = "";
    places.forEach(function (p) {
      var li = el("li", "place", String(p.name || ""));
      var bits = [typeof p.distance_m === "number" ? far(p.distance_m) : "", p.open === "likely open" ? "likely open" : p.open ? "open" : "",
                  "no deal known"].filter(Boolean);
      li.appendChild(el("span", "place-meta", " · " + bits.join(" · ")));
      els.places.appendChild(li);
    });
    els.placesHead.hidden = els.places.hidden = !places.length;
    // the closest alternatives `say` names when nothing fits exactly (each labelled: next day, farther, a condition)
    var alts = (res.alternatives || []).filter(function (d) { return like.indexOf(d) < 0; });
    els.alts.textContent = "";
    alts.forEach(function (d) {
      var c = card(d, fetchedAt, o);
      if (d.label) { c.insertBefore(el("p", "summary", said(d.label)), c.firstChild.nextSibling); }
      els.alts.appendChild(c);
    });
    els.altsHead.hidden = els.alts.hidden = !alts.length;
    // (2026-12-04) an item ask: other deals at places that serve the item, which do not name it (`nearby_other`,
    // at most 3). Never among the results: under their own heading, each with the server's label first
    var other = Array.isArray(res.nearby_other) ? res.nearby_other : [];
    els.other.textContent = "";
    other.forEach(function (d) {
      var c = card(d, fetchedAt, o);
      if (d.label) { c.insertBefore(el("p", "summary", said(d.label)), c.firstChild.nextSibling); }
      els.other.appendChild(c);
    });
    els.otherHead.hidden = els.other.hidden = !other.length;
    // (2026-12-07, owner decision) plain menu prices: what a thing costs, no saving stated. Never among the results:
    // under their own heading, each with the server's label first
    var menu = Array.isArray(res.menu_prices) ? res.menu_prices : [];
    els.menu.textContent = "";
    menu.forEach(function (d) {
      var c = card(d, fetchedAt, o);
      if (d.label) { c.insertBefore(el("p", "summary", said(d.label)), c.firstChild.nextSibling); }
      els.menu.appendChild(c);
    });
    els.menuHead.hidden = els.menu.hidden = !menu.length;
    els.farther.textContent = "";
    if (res.farther) { els.farther.appendChild(card(res.farther, fetchedAt, o)); }
    els.fartherHead.hidden = els.farther.hidden = !res.farther;
    // (2026-11-30) no local deal is known here: the nearest checked local deals, however far, each labelled with its
    // distance; and what is around, counted by state (coverage.venue_states), never only "not checked"
    var nearest = Array.isArray(res.nearest_local) ? res.nearest_local : [];
    els.nearest.textContent = "";
    nearest.forEach(function (d) {
      var c = card(d, fetchedAt, o);
      if (d.label) { c.insertBefore(el("p", "summary", said(d.label)), c.firstChild.nextSibling); }
      els.nearest.appendChild(c);
    });
    els.nearestHead.hidden = els.nearest.hidden = !nearest.length;
    var aroundText = aroundLine(res);
    els.around.textContent = aroundText;
    els.around.hidden = !aroundText;
    // deals this person was shown before that are still on: apart from the list, which is all new to them
    var again = res.again || [];
    els.again.textContent = "";
    again.forEach(function (d) { els.again.appendChild(card(d, fetchedAt, o)); });
    els.againHead.hidden = els.again.hidden = !again.length;
  }

  // "Around here: 12 places to eat or drink; 5 with websites we have not read, ..." from coverage.venue_states (the
  // circle's venues counted by state), shown when the answer holds no local deal
  var STATE_WORDS = [["not_yet_checked", "with a website we have not read", "with websites we have not read"],
    ["no_website_on_file", "with no website found yet", "with no website found yet"],
    ["chain_branch", "chain branch", "chain branches"],
    ["checked_none", "showed no deals when read", "showed no deals when read"],
    ["offer_wording_unconfirmed", "mentions offers we have not listed", "mention offers we have not listed"],
    ["unreadable", "with a site we could not read", "with sites we could not read"]];
  function aroundLine(res) {
    var vs = (res.coverage || {}).venue_states;
    var local = (res.deals || []).concat(res.also || [], res.alternatives || [], res.farther ? [res.farther] : [])
      .some(function (d) { return d && d.chain !== true; });
    if (HOST || !vs || local || vs.deal_served) { return ""; }
    var total = 0, parts = [];
    Object.keys(vs).forEach(function (k) { total += vs[k] || 0; });
    STATE_WORDS.forEach(function (w) { if (vs[w[0]]) { parts.push(vs[w[0]] + " " + (vs[w[0]] === 1 ? w[1] : w[2])); } });
    if (!total) { return ""; }
    var r = (res.location || {}).radius_m || 0;
    return "Around here: " + total + " place" + (total === 1 ? "" : "s") + " to eat or drink within " + far(r) + "; " +
      parts.join(", ") + ".";
  }

  function render(res, fetchedAt, opts) {
    var deals = res.deals || [], also = res.also || [], chains = res.chains || [];
    var cov = res.coverage || {};
    var loc = res.location || {};
    var moved = loc.moved_from && typeof loc.moved_from.lat === "number";  // the ask named a place: the search went there,
    if (moved) { state.lat = loc.moved_from.lat; state.lon = loc.moved_from.lon; }   // but the page stays where it was
    else if (typeof loc.lat === "number") { state.lat = loc.lat; state.lon = loc.lon; }
    if (loc.label && !moved) { state.label = state.pin || loc.label; }
    if (loc.tz) { state.imperial = /^(America|US)\//.test(loc.tz); }
    var area = (moved ? loc.label : state.label) || "this area";
    state.next = nextQuery(res.next); state.more = !!res.next;

    els.placeBar.hidden = false;
    if (HOST) { document.querySelector(".fd").hidden = false; }
    els.shareOut.hidden = true;
    els.placeLine.textContent = "";
    els.placeLine.appendChild(document.createTextNode("Near "));
    els.placeLine.appendChild(el("strong", "", (moved ? loc.label || loc.place_in_q : state.label) || "your location"));
    if (moved) { els.placeLine.appendChild(document.createTextNode(" · the place in your ask" + (loc.place_in_q ? " (" + loc.place_in_q + ")" : ""))); }
    state.radius = loc.radius_m || +new URLSearchParams(state.cur).get("radius_m") || 0;
    if (state.radius) {
      var out = far(state.radius).replace(".0", "");
      els.placeLine.appendChild(document.createTextNode(" · looking out to " + out.replace(/^1 mi$/, "1 mile").replace(/ mi$/, " miles")));
    }
    if (loc.asked_at && loc.local_time) {                        // the answer is for another time than now: say which
      els.placeLine.appendChild(document.createTextNode(" · for " + whenAsked(loc.local_time, loc.asked_at)));
    }

    var live = !loc.asked_at;                                    // countdowns only when the answer is about now
    var sig = signature(res);
    if (!(opts.poll && sig === state.sig)) {                     // a poll that brought nothing new leaves the lists alone
      var keep = opts.poll ? anchor() : null;
      var openWhy = opts.poll ? Array.prototype.map.call(document.querySelectorAll(".why[open]"), function (n) {
        var c = n.closest(".card"); return c.parentNode.id + "/" + c.dataset.id;
      }) : [];
      if (!opts.poll) { els.chainsBox.open = false; }
      drawLists(res, fetchedAt, live);
      openWhy.forEach(function (k) {
        Array.prototype.forEach.call($(k.split("/")[0]).children, function (li) {
          var w = li.dataset.id === k.split("/")[1] && li.querySelector(".why");
          if (w) { w.open = true; }
        });
      });
      restore(keep);
      state.sig = sig;
    }
    var hint = [res.diet_note, res.hint].filter(Boolean).join(" ");
    els.hint.hidden = !hint;
    els.hint.textContent = said(hint);
    syncUrl();

    var excluded = state.shown.length > 0 || state.paged;
    var any = deals.length || also.length || chains.length;
    var chainRows = chains.length + deals.concat(also).filter(function (d) { return d.chain === true; }).length;
    // (2026-11-24) answers come from the store at once: nothing is searched while the page waits, so no polling
    var askLead = String(res.say || "").replace(res.diet_note || "", "").trim().split(". ")[0];
    els.results.setAttribute("aria-busy", "false");
    if (res.exhausted) {
      setStatus("quiet", res.say || "No more deals nearby; that's everything we have for this area.", "",
        { actions: [{ label: "Start over", fn: startOver }] });
    } else if (res.far || (!deals.length && same(res).length)) {
      setStatus("", "", "");                                     // the heading over the rows says it
    } else if (!deals.length && also.length) {
      setStatus("quiet", /^No /.test(askLead) ? askLead + "." : "Nothing matches that here", "Here is what else is on right now.");
    } else if (deals.length && deals.every(function (d) { return (d.when || {}).status === "other_day"; }) && /^No /.test(askLead)) {
      setStatus("quiet", askLead + ".", "The next time something like it runs:");
    } else if (res.match && res.match.unknown) {
      setStatus("quiet", "We don't know “" + res.match.unknown + "” near here", deals.length ? "Here is what is nearby instead." : "");
    } else if ((deals.length || chains.length) && cov.only_chains && (cov.status === "fresh" || cov.status === "stale")) {
      // every row is a chain's. coverage.no_local says why: "none_known" = no local deal is known here at all;
      // "none_fit" = some are known and none answers this ask at this time. (Checked before the breakfast / late
      // night wording, so a chain-only answer is always explained.)
      var noneKnown = cov.no_local ? cov.no_local === "none_known" : cov.local_deals === 0;
      if (HOST) { setStatus("", "", ""); }                       // the home page says what is there; the rows show it
      else setStatus("quiet", noneKnown ? "No local deals found here yet" : "No local deal fits right now",
        noneKnown ? "Only chain offers are known near " + area + ". Small places often post specials only in-store."
          : cov.local_deals + " local deal" + (cov.local_deals === 1 ? " is" : "s are") + " known near " + area + ", none of them on for this ask; chain offers shown.");
    } else if (deals.length && /^Few (breakfast|late-night) deals near here/.test(askLead)) {
      setStatus("quiet", askLead.replace(/[:;].*$/, ""), "This is all that fits the hour; nothing else was added to fill the list.");
    } else if (deals.length && /^Nothing on /.test(askLead)) {
      setStatus("quiet", askLead.replace(/: .*$/, "") + ".", "Coming up later:");
    } else if (!deals.length) {
      if (cov.status === "out_of_scope") {
        setStatus("quiet", "Outside our area", cov.note || res.say || "");
      } else if (cov.status === "no_venues") {
        setStatus("quiet", "Nothing on the map here", "We found no restaurants, cafes or bars within " + far(loc.radius_m || 0) + " of this spot.");
      } else if (cov.status === "fresh" || cov.status === "stale") {
        setStatus("quiet", excluded ? "That's all of them" : chains.length ? "No local deals found here" : "No deals found here",
          excluded ? "You have seen every deal we know near " + area + "." : chains.length ? "Only chain offers are known near " + area + "."
            : (res.say || "We searched " + area + " and found none."),
          excluded ? { actions: [{ label: "Start over", fn: startOver }] } : null);
      } else {
        // (2026-11-30) an area nobody has checked: the box says so, and the page shows the alternative `say` already
        // names (chain offers here, the closest alternatives, a deal farther away) instead of only the box
        var other = chains.length || (res.alternatives || []).length || res.farther || (res.nearest_local || []).length ||
          (cov.venue_states && Object.keys(cov.venue_states).length);
        if (HOST) { setStatus("quiet", other ? "The closest deals to " + area : "No deals listed near " + area, other ? "" : "Try a nearby city, or pick one on the map."); }
        else setStatus("note", cov.venue_states ? "Local spots here not checked" : "Local spots here not checked yet",
          other ? (res.say || cov.note || "") : (cov.note || res.say || ""));
        if (chains.length) { els.chainsBox.open = true; }
      }
    } else if (!HOST && (cov.status === "partial" || cov.status === "stale")) {
      setStatus(cov.status === "partial" ? "note" : "quiet",
        cov.status === "stale" ? "Refreshing in the background" : cov.only_chains ? "Only chain offers so far" : "Partial results", cov.note || "");
    } else {
      setStatus("", "", "");
    }
    // no `next`: this circle has nothing more, but a wider one may
    var canMore = cov.status !== "out_of_scope" && !!(res.next || step(state.radius) > state.radius);
    els.more.hidden = !!res.exhausted || !(canMore || excluded);
    els.different.hidden = !canMore;
    els.reset.hidden = !excluded;
    if (opts.different && deals.length) { els.results.focus({ preventScroll: true }); }
  }

  // the server's link for the next page: same origin only, so just its query (the ask, what was shown, radius, time)
  function nextQuery(next) {
    if (typeof next !== "string" || !next) { return ""; }
    try {
      var u = new URL(next, HOST || location.origin);
      if (u.pathname !== API) { return ""; }
      u.searchParams.delete("wait");
      u.searchParams.delete("format");
      return u.searchParams.toString();
    } catch (e) { return ""; }
  }

  // ---------- when it does not work ----------
  function fail(title, sub, kind, opts) {
    clearLists();
    els.more.hidden = true;
    els.results.setAttribute("aria-busy", "false");
    setStatus(kind || "error", title, sub, opts);
  }
  // a failed request: say why and offer the same search again. A failed background poll keeps what is on screen.
  function failRetry(title, sub, qs, opts) {
    var again = { actions: [{ label: "Try again", fn: function () { run(qs, { different: opts.different, poll: opts.poll, shout: true }); } }] };
    if (opts.poll && state.sig) { setStatus("error", title, sub, again); }
    else { fail(title, sub, "error", again); }
  }
  // no position (blocked, unavailable, insecure page): not an error, just the other way in
  function askForPlace(title, sub) {
    fail(title, sub, "note");
    els.where.classList.add("ask");
    els.place.focus();
  }
  // a typed place that could be several: let them pick one
  function choosePlace(body) {
    var alts = (Array.isArray(body.alternatives) ? body.alternatives : []).filter(function (a) { return a && a.label; }).slice(0, 6);
    if (!alts.length) { return false; }
    fail("Which one did you mean?", "More than one place has that name.", "note", {
      actions: alts.map(function (a) {
        return { label: String(a.label).slice(0, 80), fn: function () {
          var label = String(a.label).slice(0, 120);
          els.place.value = label;
          state.shown = []; state.paged = false; state.label = label;
          if (typeof a.lat === "number" && typeof a.lon === "number") {
            state.lat = a.lat; state.lon = a.lon; state.placeText = ""; state.pin = label;
          } else { state.lat = null; state.lon = null; state.placeText = label; state.pin = ""; }
          search();
        } };
      })
    });
    els.status.querySelector(".acts").classList.add("choices");
    return true;
  }

  // a typed place nobody knows: say how to type it
  function noPlace(body, msg) {
    var other = /^(zip_|out_of_scope|whole_state)/.test(body.error || "") && msg;
    fail("We couldn't find that place", other ? msg.replace(/[,;]? or (send )?lat and lon/, "") :
      "Add a city, for example “" + (els.place.value.trim().split(",")[0].slice(0, 60) || "West Village") + ", New York”, or type a ZIP code.", "note");
    els.place.select();
  }

  function refused(body) {
    if (body.error === "ambiguous_place" && choosePlace(body)) { return; }
    els.place.focus();
    noPlace(body, typeof body.message === "string" ? body.message : "");
  }

  // ---------- the request ----------
  // qs: the query without `wait`. opts: poll (background refresh), different ("Show more"), retried (one automatic
  // retry used), shout, first ({qs, body}: a short first answer, shown unless this wider ask holds more),
  // far (with first: nothing matched, so the tool is asked, which looks out to 25 miles)
  function run(qs, opts) {
    opts = opts || {};
    clearTimeout(state.timer);
    clearTimeout(state.slow);
    var seq = ++state.seq;
    state.cur = qs;
    if (!opts.poll) { state.started = Date.now(); }
    if (!opts.poll || opts.shout) {
      setStatus("", "Looking near " + (state.label || state.placeText || "you") + "…", "", true);
      els.results.setAttribute("aria-busy", "true");
    }
    function show(body) {
      render(body, Date.now(), opts);
      document.dispatchEvent(new CustomEvent("deals:answer", { detail: body }));   // the home page's map draws it
      store("df.last", { lat: state.lat, lon: state.lon, label: state.label, place: state.placeText, pin: state.pin });
    }
    function showFirst() { state.cur = opts.first.qs; show(opts.first.body); }
    var signal = opts.first && !opts.far && window.AbortSignal && AbortSignal.timeout ? AbortSignal.timeout(WIDE_MS) : undefined;
    // a repeat of the same ask (wider, or the next page) is marked, so the server counts one ask
    var ref = opts.first || opts.different ? "ref=site-more" : els.where.dataset.ref ? "ref=" + els.where.dataset.ref : "", one = HOST ? only() : "";
    var tool = one || opts.far || +new URLSearchParams(qs).get("radius_m") > REST_M;
    (tool ? fetch(HOST + "/v2/tools/deals_near?" + (opts.far ? "alternatives=1&" : "") + ref, { method: "POST", body: JSON.stringify(toolArgs(qs, opts.far ? "" : one)), cache: "no-store", signal: signal })
      : fetch(HOST + API + "?" + qs + "&wait=0" + (ref && "&" + ref), { headers: { accept: "application/json" }, cache: "no-store", signal: signal }))
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          return { ok: r.ok, status: r.status, body: body && typeof body === "object" ? body : {}, retry: r.headers.get("retry-after") };
        });
      })
      .then(function (r) {
        if (seq !== state.seq) { return; }                       // a newer search replaced this one
        clearTimeout(state.slow);
        if (opts.first && !(r.ok && (rows(r.body) > rows(opts.first.body) || (opts.far && same(r.body).length)))) {
          showFirst();
          return opts.far ? null : lookFar(opts.first.qs, opts.first.body);
        }
        if (!r.ok) {
          var msg = typeof r.body.message === "string" ? r.body.message : "";
          if (r.status === 429) {
            state.timer = setTimeout(function () { run(qs, { poll: true, different: opts.different }); }, (Number(r.retry) || 5) * 1000);
            return setStatus("note", "One moment", "Too many requests from this connection; trying again shortly.", true);
          }
          if (r.status === 400) {
            var place = new URLSearchParams(qs).get("place");
            if (place && !/^place_lookup/.test(r.body.error || "")) { state.bad = { place: place, body: r.body }; }
            return refused(r.body);
          }
          if (r.status >= 500 && !opts.retried) {                // one quiet retry before asking the person
            state.timer = setTimeout(function () { run(qs, { poll: opts.poll, different: opts.different, retried: true, shout: opts.shout }); }, RETRY_5XX_MS);
            if (!opts.poll || opts.shout) { setStatus("", "Having trouble (error " + r.status + "); trying again…", "", true); }
            return;
          }
          return failRetry("Something went wrong (error " + r.status + ")", msg || "The search is not available right now.", qs, opts);
        }
        var m = (r.body.location || {}).radius_m || +new URLSearchParams(qs).get("radius_m") || 0;
        if (opts.different && !rows(r.body) && !(r.body.also || []).length && step(m) > m) {   // nothing new in this circle: the next one
          return run(widen(qs, step(m)), { different: true });
        }
        if (opts.different && !rows(r.body) && !(r.body.also || []).length) {   // the last rows stay
          els.different.hidden = true; els.reset.hidden = false;
          els.results.setAttribute("aria-busy", "false");
          return setStatus("quiet", "That's every deal we have within " + far(m).replace(".0 mi", " miles") + ".", "");
        }
        // the first ask is the normal one: with a radius sent the API leaves out its own help for a thin area
        if (!opts.poll && !opts.different && !opts.first && !state.paged && rows(r.body) < SHORT && m < STEPS_M[1] &&
            (r.body.coverage || {}).status !== "out_of_scope") {
          return run(widen(qs, STEPS_M[1]), { first: { qs: qs, body: r.body } });
        }
        if (opts.far) {                                          // what the first answer named stays, below what was found
          var ids = (r.body.deals || []).map(function (d) { return d.id; });
          r.body.far = true;
          r.body.alternatives = (opts.first.body.alternatives || []).concat(r.body.alternatives || []).filter(function (d) {
            return ids.indexOf(d.id) < 0 && ids.push(d.id);
          });
        }
        show(r.body);
        if (!opts.poll && !opts.different && !opts.first && !state.paged) { lookFar(qs, r.body); }
      })
      .catch(function (err) {
        if (seq !== state.seq) { return; }
        clearTimeout(state.slow);
        if (opts.first) { return showFirst(); }
        var why = navigator.onLine === false ? "This device is offline." : "We couldn't reach the server" +
          (err && err.message ? " (" + String(err.message).slice(0, 80) + ")." : ".");
        failRetry("No connection", why + " Check your connection and try again.", qs, opts);
      });
  }

  // words that match nothing here: the first answer stays on screen while the tool looks farther and at other days
  function lookFar(qs, body) {
    if (!new URLSearchParams(qs).get("q") || rows(body) || (body.coverage || {}).status === "out_of_scope") { return; }
    run(qs, { first: { qs: qs, body: body }, far: true });
  }

  // the home page's Food and Drinks switches: with one off, the ask goes to the tool, which takes the API's `filter`
  function only() { return document.getElementById("fd-f").checked ? "food" : document.getElementById("fd-d").checked ? "drinks" : ""; }
  function toolArgs(qs, one) {
    var p = new URLSearchParams(qs), a = { near: p.get("place") ? { place: p.get("place") } : { lat: +p.get("lat"), lon: +p.get("lon") } };
    if (one) { a.filter = {}; a.filter[one] = ["any"]; }
    if (p.get("q")) { a.q = p.get("q"); }
    if (p.get("exclude")) { a.exclude = p.get("exclude").split(","); }
    if (p.get("radius_m")) { a.radius_mi = +(p.get("radius_m") / 1609.344).toFixed(2); }
    return a;
  }

  function search() {
    state.fix = null;
    // a place the server refused is not asked again when the words or a button change
    if (state.placeText && state.bad && state.bad.place === state.placeText) { return refused(state.bad.body); }
    var p = new URLSearchParams();
    if (state.placeText) { p.set("place", state.placeText); }      // a typed place stays a typed place (and keeps its name)
    else if (state.lat !== null) { p.set("lat", state.lat.toFixed(5)); p.set("lon", state.lon.toFixed(5)); }
    else { return; }
    var q = query();
    if (q) { p.set("q", q); }
    if (state.shown.length) { p.set("exclude", state.shown.slice(-MAX_SHOWN).join(",")); }
    run(p.toString(), {});
  }

  // a new search always starts from the best deals: what was shown is set aside only while paging ("Show more")
  function newSearch() {
    state.shown = []; state.paged = false;
    search();
  }
  var startOver = newSearch;

  // ---------- events ----------
  els.locate.addEventListener("click", function () {
    var typed = "Type a neighborhood, address or city in the box above, for example “North Park, San Diego”.";
    if (!("geolocation" in navigator)) {
      return askForPlace("This browser can't share your location", typed);
    }
    if (window.isSecureContext === false) {
      return askForPlace("Location only works on a secure (https) page", typed);
    }
    var fix = state.fix = {};                                    // this press: a later press, search or typed place drops it
    setStatus("", "Finding where you are…", "Your browser may ask for permission.", true);
    navigator.geolocation.getCurrentPosition(function (pos) {
      if (state.fix !== fix) { return; }
      state.lat = pos.coords.latitude; state.lon = pos.coords.longitude; state.label = ""; state.placeText = ""; state.pin = "";
      els.place.value = "";
      els.where.classList.remove("ask");
      newSearch();
    }, function (err) {
      if (state.fix !== fix) { return; }
      state.fix = null;
      askForPlace(err && err.code === 1 ? "Location is turned off for this site" : "We couldn't get your location",
        typed + (err && err.code === 1 ? " To use your location instead, allow it in the browser's site settings and tap the button again." : ""));
    }, { enableHighAccuracy: false, timeout: 12000, maximumAge: 120000 });
  });

  els.where.addEventListener("submit", function (ev) {
    ev.preventDefault();
    state.fix = null;
    clearTimeout(qTimer);                                        // typed and sent at once: one request
    var text = els.place.value.trim();
    if (!text) {
      if (state.lat !== null) { return newSearch(); }
      els.place.focus();
      return setStatus("note", "Where should we look?", "Type a neighborhood, an address or a city, or use your location.");
    }
    if (state.pin && text === state.pin && state.lat !== null) { return newSearch(); }   // the place they already picked
    if (/^((near|around) )?(me|us|here|nearby|my (current )?location|current location)[.!?]*$/i.test(text)) {   // no place to send
      state.lat = state.lon = null; state.placeText = state.pin = "";
      return fail("Where are you?", "Press “Use my location”, or type a city and state or a ZIP code.", "note");
    }
    state.lat = null; state.lon = null; state.label = ""; state.placeText = text; state.pin = "";
    var point = /^(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)$/.exec(text);        // "32.22, -110.97" is the point itself
    if (point) { state.lat = +point[1]; state.lon = +point[2]; state.placeText = ""; state.pin = text; }
    state.shown = []; state.paged = false;
    els.where.classList.remove("ask");
    search();
  });

  // typing a place lets go of the visitor's own position at once: nothing sends it after that (/privacy says so)
  els.place.addEventListener("input", function () {
    if (state.fix) { state.fix = null; setStatus("", "", ""); }  // one still on its way is dropped when it comes
    if (state.lat === null || state.placeText || state.pin || !els.place.value.trim()) { return; }
    state.lat = null; state.lon = null; state.label = ""; state.next = "";
    state.seq++;
    clearTimeout(state.timer); clearTimeout(qTimer);
    els.results.setAttribute("aria-busy", "false");
    els.more.hidden = els.placeBar.hidden = els.shareOut.hidden = true;
    setStatus("", "", "");
  });

  els.share.addEventListener("click", function () {
    var url = (HOST ? HOST + "/app" : location.origin + location.pathname) + "?" + searchParams().toString();
    function shown(msg) {
      els.share.textContent = msg;
      setTimeout(function () { els.share.textContent = "Copy link"; }, 2000);
    }
    function manual() {                                          // no clipboard (http page, old browser): show it to copy
      els.shareOut.hidden = false;
      els.shareOut.value = url;
      els.shareOut.focus();
      els.shareOut.select();
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(url).then(function () { shown("Link copied"); }, manual);
    } else { manual(); }
  });

  els.chips.forEach(function (chip) {
    chip.addEventListener("click", function () {
      els.chips.forEach(function (c) { c.setAttribute("aria-pressed", c === chip ? "true" : "false"); });
      state.chip = chip.dataset.q || "";
      if (hasPlace()) { newSearch(); }
    });
  });

  var qTimer = null;
  els.q.addEventListener("input", function () {
    clearTimeout(qTimer);
    qTimer = setTimeout(function () { if (hasPlace()) { newSearch(); } }, 600);
  });
  els.q.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") { ev.preventDefault(); clearTimeout(qTimer); els.where.requestSubmit(); }
  });

  // "Show more": the next page, one circle wider, without what was shown. The server's `next` link when there is one (it
  // pins the time), else the query on screen.
  els.different.addEventListener("click", function () {
    var ids = Array.prototype.map.call(document.querySelectorAll(".card[data-id]"), function (li) { return li.dataset.id; }).filter(Boolean);
    state.shown = state.shown.concat(ids.filter(function (id) { return state.shown.indexOf(id) < 0; })).slice(-MAX_SHOWN);
    state.paged = true;
    var p = new URLSearchParams(state.next || state.cur);
    if (state.shown.length) { p.set("exclude", state.shown.join(",")); }
    // past 5 miles only when those have nothing more: a dense city stays near, and quick
    run(widen(p, state.more && step(state.radius) > REST_M ? state.radius : step(state.radius)), { different: true });
    window.scrollTo({ top: els.placeBar.offsetTop - 12, behavior: "smooth" });
  });
  els.reset.addEventListener("click", startOver);

  state.tick = setInterval(tickCountdowns, 30000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { tickCountdowns(); } });

  if (HOST) {
    document.getElementsByName("fd").forEach(function (r) { r.addEventListener("change", function () { if (hasPlace()) { newSearch(); } }); });
    return;
  }
  // a link can carry the place and the ask: /app?lat=..&lon=..&q=happy+hour or /app?place=North+Park
  var params = new URLSearchParams(location.search);
  var plat = parseFloat(params.get("lat")), plon = parseFloat(params.get("lon"));
  var pq = (params.get("q") || "").slice(0, 120);
  if (pq) {
    var match = els.chips.filter(function (c) { return c.dataset.q && c.dataset.q === pq.toLowerCase(); })[0];
    if (match) {
      els.chips.forEach(function (c) { c.setAttribute("aria-pressed", c === match ? "true" : "false"); });
      state.chip = match.dataset.q;
    } else { els.q.value = pq; }
  }
  if (isFinite(plat) && isFinite(plon) && Math.abs(plat) <= 90 && Math.abs(plon) <= 180) {
    state.lat = plat; state.lon = plon;
    newSearch();
    return;
  }
  if (params.get("place")) {
    els.place.value = params.get("place").slice(0, 120);
    state.placeText = els.place.value.trim();
    if (state.placeText) { search(); return; }
  }

  // come back to the last place (kept in this browser only)
  var last = store("df.last");
  if (last && typeof last.lat === "number" && typeof last.lon === "number") {
    state.lat = last.lat; state.lon = last.lon; state.label = last.label || "";
    if (last.place) { state.placeText = String(last.place).slice(0, 120); els.place.value = state.placeText; }
    else if (last.pin) { state.pin = String(last.pin).slice(0, 120); els.place.value = state.pin; }
    newSearch();
  }
}());
