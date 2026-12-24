// The "Dark mode" switch, under "Settings" in the footer, of dealsapi.dev (/assets/theme.js, dealfinder/devsite.py) and /app: the one copy of both.
// Light unless this device chose dark here, whatever the system says. The choice stays in localStorage; nothing is sent.
// Loaded in <head> after the stylesheet, without defer, so the first paint has the right colours. The colours are the
// stylesheet's (:root[data-theme=dark]). No script or no storage: the page is light and there is no switch.
(() => {
  const root = document.documentElement, stored = () => localStorage.getItem("theme") === "dark";
  let dark = false, button;
  const show = (on) => {
    const changed = on !== dark;
    dark = on;
    if (on) root.dataset.theme = "dark"; else delete root.dataset.theme;
    button?.setAttribute("aria-pressed", String(on));
    const bg = getComputedStyle(root).getPropertyValue("--bg").trim();
    for (const meta of document.querySelectorAll('meta[name="theme-color"]')) meta.content = bg;
    if (changed) document.dispatchEvent(new Event("themechange"));                  // the map redraws (map.js)
  };
  try { show(stored()); } catch { return; }
  document.addEventListener("DOMContentLoaded", () => {
    const box = document.createElement("details");                  // closed until asked for
    box.className = "settings";
    box.innerHTML = "<summary>Settings</summary><button type=button><span aria-hidden=true></span>Dark mode</button>";
    button = box.querySelector("button");
    button.setAttribute("aria-pressed", String(dark));
    button.addEventListener("click", () => {
      show(!dark);
      try { localStorage.setItem("theme", dark ? "dark" : "light"); } catch { /* full: not remembered */ }
    });
    document.querySelector("footer")?.append(box);
  });
  addEventListener("pageshow", () => show(stored()));       // Back can restore a page from before the last press
})();
