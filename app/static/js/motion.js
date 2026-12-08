/* Motion helpers, no library. Loaded on every page.
   Sliding indicator: every .seg (segmented control) gets one .seg-ind pill that glides to the
   button marked aria-pressed="true". Works with Alpine-rendered buttons because it only watches
   the DOM. A .seg that already has its own .seg-pill (dashboard filters) is left alone.
   prefers-reduced-motion: the pill still moves, but jumps instead of gliding (CSS). */
(() => {
  const ATTR = "data-ind";
  let queued = false;

  function place(seg, instant) {
    if (seg.querySelector(":scope > .seg-pill")) return;
    let ind = seg.querySelector(":scope > .seg-ind");
    if (!ind) {
      ind = document.createElement("span");
      ind.className = "seg-ind";
      ind.setAttribute("aria-hidden", "true");
      seg.prepend(ind);
      seg.setAttribute(ATTR, "");
      instant = true;
    }
    const btn = seg.querySelector(':scope > button[aria-pressed="true"]');
    if (!btn || !btn.offsetWidth) {          // nothing chosen, or the control is hidden right now
      if (ind.style.opacity !== "0") ind.style.opacity = "0";
      ind.dataset.fresh = "1";               // next time it appears, appear in place (no slide from 0)
      return;
    }
    const x = btn.offsetLeft, y = btn.offsetTop, w = btn.offsetWidth, h = btn.offsetHeight;
    const key = `${x},${y},${w},${h}`;
    if (ind.dataset.key === key && ind.style.opacity === "1") return;
    if (instant || ind.dataset.fresh) ind.classList.add("no-anim");
    ind.style.transform = `translate(${x}px, ${y}px)`;
    ind.style.width = `${w}px`;
    ind.style.height = `${h}px`;
    ind.style.opacity = "1";
    ind.dataset.key = key;
    delete ind.dataset.fresh;
    if (ind.classList.contains("no-anim")) {
      ind.getBoundingClientRect();           // commit the jump before re-enabling transitions
      requestAnimationFrame(() => ind.classList.remove("no-anim"));
    }
  }

  const ro = new ResizeObserver((entries) => entries.forEach((e) => place(e.target, true)));
  const seen = new WeakSet();

  function scan() {
    queued = false;
    document.querySelectorAll(".seg").forEach((seg) => {
      if (!seen.has(seg)) { seen.add(seg); ro.observe(seg); }
      place(seg, false);
    });
  }
  function queue() { if (!queued) { queued = true; requestAnimationFrame(scan); } }

  function start() {
    scan();
    new MutationObserver(queue).observe(document.body, {
      subtree: true, childList: true, attributes: true, attributeFilter: ["aria-pressed"],  // x-show toggles reach us via ResizeObserver
    });
    window.addEventListener("resize", queue);
    document.fonts && document.fonts.ready.then(queue);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
