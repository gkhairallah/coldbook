document.documentElement.classList.add("js");

// Light/Dark switch for the dashboard screenshot.
document.querySelectorAll("[data-theme-plate]").forEach((plate) => {
  const img = plate.querySelector("img");
  const buttons = plate.querySelectorAll("[data-shot]");
  new Image().src = img.dataset.dark; // warm it so the swap is instant
  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.getAttribute("aria-pressed") === "true") return;
      buttons.forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      img.classList.add("swap");
      setTimeout(() => {
        img.src = img.dataset[btn.dataset.shot];
        img.classList.remove("swap");
      }, 160);
    });
  });
});

// Feature lines: the plate beside them follows the line you're reading.
const viewer = document.querySelector(".viewer");
const entries = [...document.querySelectorAll(".entry[data-shot]")];
if (viewer && entries.length && matchMedia("(min-width: 961px)").matches) {
  const img = viewer.querySelector("img");
  const cap = viewer.querySelector("figcaption");
  let current = null;
  let timer = 0;

  const show = (entry) => {
    if (entry === current) return;
    current = entry;
    entries.forEach((e) => e.classList.toggle("on", e === entry));
    clearTimeout(timer);
    img.classList.add("swap");
    timer = setTimeout(() => {
      img.src = entry.dataset.shot;
      img.alt = entry.dataset.alt;
      cap.textContent = entry.dataset.cap;
      const done = () => img.classList.remove("swap");
      if (img.complete) requestAnimationFrame(done);
      else img.addEventListener("load", done, { once: true });
    }, 180);
  };

  entries.forEach((e) => {
    new Image().src = e.dataset.shot;
    e.addEventListener("click", () => show(e));
    e.addEventListener("mouseenter", () => show(e));
  });

  const io = new IntersectionObserver(
    (items) => items.forEach((it) => it.isIntersecting && show(it.target)),
    { rootMargin: "-40% 0px -55% 0px" }
  );
  entries.forEach((e) => io.observe(e));
  entries[0].classList.add("on");
  current = entries[0];
}

// Click any screenshot to see it full size.
const dlg = document.querySelector(".zoom-dlg");
if (dlg && dlg.showModal) {
  const big = dlg.querySelector("img");
  const bigCap = dlg.querySelector("figcaption");
  const open = (img) => {
    big.src = img.currentSrc || img.src;
    big.alt = img.alt;
    const cap = img.closest("figure")?.querySelector("figcaption, .plate-title");
    bigCap.textContent = cap ? cap.textContent : "";
    dlg.showModal();
  };
  document.querySelectorAll(".plate img").forEach((img) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "zoom";
    btn.setAttribute("aria-label", "Enlarge screenshot");
    img.replaceWith(btn);
    btn.appendChild(img);
    btn.addEventListener("click", (e) => { e.stopPropagation(); open(img); });
  });
  dlg.addEventListener("click", () => dlg.close());
  dlg.addEventListener("close", () => { big.src = ""; });
}
