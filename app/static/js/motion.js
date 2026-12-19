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

/* Infinite scroll: x-more="loadMore()" on a sentinel element below a list runs the expression
   when the sentinel comes within ~600px of the viewport, then again after each load while it is
   still that close (a short page fills itself). The expression may return a promise; nothing
   runs twice at once. A hidden sentinel (x-show false, inactive tab) never fires. */
document.addEventListener("alpine:init", () => {
  window.Alpine.directive("more", (el, { expression }, { evaluateLater, cleanup }) => {
    const run = evaluateLater(expression);
    const MARGIN = 600;
    let busy = false, seen = false;
    const near = () => {
      if (!el.offsetParent && getComputedStyle(el).position !== "fixed") return false;  // hidden
      const r = el.getBoundingClientRect();
      return r.top < window.innerHeight + MARGIN && r.bottom > -MARGIN;
    };
    const go = () => {
      if (busy || !seen) return;
      busy = true;
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        // let Alpine render the new rows before measuring again
        requestAnimationFrame(() => requestAnimationFrame(() => { busy = false; if (seen && near()) go(); }));
      };
      setTimeout(finish, 15000);                  // a load that never settles can't stop scrolling for good
      run((res) => { if (res && typeof res.then === "function") res.then(finish, finish); else finish(); });
    };
    const io = new IntersectionObserver((entries) => {
      seen = entries[entries.length - 1].isIntersecting;
      if (seen) go();
    }, { rootMargin: `${MARGIN}px 0px` });
    io.observe(el);
    cleanup(() => io.disconnect());
  });
});
