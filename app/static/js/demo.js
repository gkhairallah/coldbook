// Settings → Demo data: switch between your own data and made-up sample data (app/demo.py, app/api/demo.py).
// Each switch restarts the server on the other database; the page reloads once it's back.
window.DemoMixin = function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  return {
    demo: { active: false, forced: false, exists: false, as_of: null, owner: null },
    demoBusy: "", demoErr: "", demoWarnings: [],
    async loadDemo() {
      try {
        const r = await fetch("/api/demo", { headers: { "X-Requested-With": "coldbook" } });
        if (r.ok) this.demo = await r.json();
      } catch (e) { /* the pane just shows the defaults */ }
    },
    async switchDemo(mode, force = false) {
      this.demoErr = ""; this.demoWarnings = [];
      this.demoBusy = mode === "demo" ? (this.demo.exists ? "Switching to demo data…" : "Making the sample data…") : "Switching to your data…";
      try {
        const r = await fetch("/api/demo/switch", { method: "POST", headers: H, body: JSON.stringify({ mode, force }) });
        const d = await r.json().catch(() => ({}));
        if (r.status === 409 && d.detail && d.detail.warnings) { this.demoWarnings = d.detail.warnings; this.demoBusy = ""; return; }
        if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
        if (d.restarting) await this.waitForMode(mode === "demo");
        else location.reload();
      } catch (e) { this.demoErr = e.message; this.demoBusy = ""; }
    },
    async rebuildDemo() {
      this.demoErr = ""; this.demoBusy = "Making a fresh copy of the sample data…";
      try {
        const r = await fetch("/api/demo/rebuild", { method: "POST", headers: H, body: "{}" });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
        await this.waitForMode(true, true);
      } catch (e) { this.demoErr = e.message; this.demoBusy = ""; }
    },
    async waitForMode(active, restartOnly = false) {
      const t0 = Date.now();
      await new Promise((res) => setTimeout(res, 1200));
      while (Date.now() - t0 < 45000) {
        try {
          const r = await fetch("/api/demo", { headers: { "X-Requested-With": "coldbook" }, cache: "no-store" });
          if (r.status === 401) { location.href = "/login"; return; }
          if (r.ok) {
            const d = await r.json();
            if (d.active === active && (!restartOnly || Date.now() - t0 > 1500)) { location.href = "/"; return; }
          }
        } catch (e) { /* the server is restarting */ }
        await new Promise((res) => setTimeout(res, 700));
      }
      this.demoBusy = "";
      this.demoErr = "The app didn't come back. Open it again from its icon.";
    },
  };
};
