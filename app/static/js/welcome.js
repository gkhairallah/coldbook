// First-run disclaimer (/welcome): every box must be ticked before "I agree" works.
(function () {
  const form = document.querySelector(".terms-form");
  if (!form) return;
  const boxes = [...form.querySelectorAll('input[type="checkbox"]')];
  const btn = form.querySelector('button[type="submit"]');
  const err = form.querySelector(".login-err");
  const regions = [...form.querySelectorAll('input[name="region"]')]; // US or Canada, asked on a new install only
  const region = () => (regions.find((r) => r.checked) || {}).value;
  const ready = () => boxes.every((b) => b.checked) && (!regions.length || !!region());
  const sync = () => { btn.disabled = !ready(); };
  regions.forEach((r) => r.addEventListener("change", sync));
  boxes.forEach((b) => b.addEventListener("change", sync));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!ready()) return;
    btn.disabled = true; err.textContent = "";
    try {
      const r = await fetch("/api/terms/accept", {
        method: "POST",
        headers: { "X-Requested-With": "coldbook", "Content-Type": "application/json" },
        body: JSON.stringify({ version: form.dataset.version, agree: true, region: region() }),
      });
      if (r.headers.get("X-Auth") === "locked") { location.replace("/login?next=/welcome"); return; }
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "Couldn't save. Try again.");
      location.replace(form.dataset.next || "/");
    } catch (x) { err.textContent = x.message; sync(); }
  });
})();
