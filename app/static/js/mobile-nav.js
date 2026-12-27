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

// Desktop top bar (app/templates/_topnav.html): when everything doesn't fit on one line, the Sync label goes
// first, then the brand name, and the tab labels only when nothing else helps (icons keep their tooltips).
(function () {
  const STEPS = [[], ["tb-snug"], ["tb-snug", "tb-tight"], ["tb-snug", "tb-compact"], ["tb-snug", "tb-tight", "tb-compact"]];
  // Only the dashboard has the Sync button. The other pages keep its icon-only width free, so that every
  // page makes the same choice and the tabs don't change when you move between them.
  const SYNC_ROOM = 53;
  function fit() {
    const bar = document.querySelector(".top-bar");
    if (!bar || !bar.offsetWidth) return;
    const tabs = bar.querySelector(".tb-tabs"), right = bar.querySelector(".tb-right");
    const room = bar.querySelector(".tb-sync") ? 0 : SYNC_ROOM;
    const fits = () => {
      const cs = getComputedStyle(bar), box = bar.getBoundingClientRect(), r = right.getBoundingClientRect();
      const end = box.right - parseFloat(cs.borderRightWidth) - parseFloat(cs.paddingRight);
      const gap = r.left - tabs.getBoundingClientRect().right - parseFloat(cs.columnGap);
      return end - r.right + gap >= room - 0.5;
    };
    for (const step of STEPS) {
      bar.classList.remove("tb-snug", "tb-tight", "tb-compact");
      bar.classList.add(...step);
      if (fits()) break;
    }
  }
  let raf = 0;
  const later = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(fit); };
  document.addEventListener("DOMContentLoaded", fit);
  window.addEventListener("load", fit);
  window.addEventListener("resize", later);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fit);
})();

