// Phone navigation (app/templates/_mnav.html): the "More" sheet, and same-page links such as /#settings.
(function () {
  const sheet = () => document.querySelector("[data-m-sheet]");
  const moreBtn = () => document.querySelector("[data-m-more]");

  function open() {
    const s = sheet();
    if (!s) return;
    s.hidden = false;
    requestAnimationFrame(() => s.classList.add("m-open"));
    moreBtn()?.setAttribute("aria-expanded", "true");
    document.documentElement.classList.add("m-noscroll");
  }
  function close() {
    const s = sheet();
    if (!s || s.hidden) return;
    s.classList.remove("m-open");
    moreBtn()?.setAttribute("aria-expanded", "false");
    document.documentElement.classList.remove("m-noscroll");
    setTimeout(() => { if (!s.classList.contains("m-open")) s.hidden = true; }, 260);
  }

  document.addEventListener("click", (e) => {
    const t = e.target.closest ? e.target : null;
    if (!t) return;
    if (t.closest("[data-m-more]")) { e.preventDefault(); sheet()?.hidden ? open() : close(); return; }
    if (t.closest("[data-m-close]")) { close(); return; }
    const row = t.closest(".m-row");
    if (!row) return;
    if (row.matches("[data-theme-toggle]")) return; // theme.js flips it; keep the sheet open
    close();
    // A link to this same page with a hash (/#settings, /#help/...): the dashboard opens it without a reload.
    const href = row.getAttribute("href") || "";
    const i = href.indexOf("#");
    if (i >= 0 && (href.slice(0, i) || "/") === location.pathname) {
      e.preventDefault();
      window.dispatchEvent(new CustomEvent("cd-route", { detail: href.slice(i) }));
    }
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
})();

// Desktop top bar (app/templates/_topnav.html): when everything doesn't fit on one line, drop the tab labels
// (icons keep their tooltips), then the brand name and the Sync label.
(function () {
  function fit() {
    const bar = document.querySelector(".top-bar");
    if (!bar || !bar.offsetWidth) return;
    const over = () => bar.scrollWidth > bar.clientWidth + 1;
    bar.classList.remove("tb-compact", "tb-tight");
    if (over()) bar.classList.add("tb-compact");
    if (over()) bar.classList.add("tb-tight");
  }
  let raf = 0;
  const later = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(fit); };
  document.addEventListener("DOMContentLoaded", fit);
  window.addEventListener("load", fit);
  window.addEventListener("resize", later);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fit);
})();

