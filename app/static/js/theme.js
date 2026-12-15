/* Theme (dark / light / match macOS). Loaded without defer in <head> so the page never flashes the
   wrong colors. Shared by the dashboard and the Taxes page through localStorage "theme". */
(() => {
  const mq = matchMedia("(prefers-color-scheme: light)");
  const get = () => localStorage.getItem("theme") || "dark";
  function apply(t = get()) {
    const light = t === "light" || (t === "system" && mq.matches);
    document.documentElement.classList.toggle("light", light);
    document.documentElement.style.colorScheme = light ? "light" : "dark";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", light ? "#f5f5f7" : "#0a0a0c");
  }
  const isLight = () => document.documentElement.classList.contains("light");
  function set(t) { localStorage.setItem("theme", t); apply(t); window.dispatchEvent(new CustomEvent("cd-theme", { detail: t })); }
  // Header button: flips what you see now (from "Match macOS" too) to the other one.
  // The flip crossfades (View Transitions) where the browser supports it and motion isn't reduced.
  const toggle = () => {
    const next = isLight() ? "dark" : "light";
    const root = document.documentElement;
    if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) return set(next);
    root.classList.add("theme-vt");
    const vt = document.startViewTransition(() => set(next));
    vt.finished.finally(() => root.classList.remove("theme-vt"));
  };
  window.CDTheme = { get, set, toggle, isLight };
  document.addEventListener("click", (e) => { if (e.target.closest && e.target.closest("[data-theme-toggle]")) toggle(); });
  mq.addEventListener("change", () => apply());
  window.addEventListener("storage", (e) => { if (e.key === "theme") apply(); });
  apply();
  document.addEventListener("DOMContentLoaded", () => apply());
  // Coming from another Coldbook page in this tab (the top menu, a reload): skip the slow first-open
  // entrance, so the header shows at once and content fades in quickly in place of its placeholders,
  // instead of looking like a second load. (The server sends no Referer, so the tab remembers it.)
  try {
    const t = +sessionStorage.getItem("cb-left") || 0;
    if (Date.now() - t < 15000) document.documentElement.classList.add("no-enter");
    addEventListener("pagehide", () => sessionStorage.setItem("cb-left", String(Date.now())));
  } catch (e) { /* storage off */ }
})();
