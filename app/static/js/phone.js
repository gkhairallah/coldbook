// Settings → Plugins → Phone access: guided Tailscale steps and QR codes. Merged into the dashboard component.
(function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const call = async (method, url, body) => {
    const r = await fetch(url, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || "Something went wrong");
    return j;
  };

  window.PhoneMixin = () => ({
    phone: null, phBusy: "", phErr: "", phHost: "", phTimer: null,

    async loadPhone() {
      try { this.phone = await call("GET", "/api/phone"); this.phErr = ""; } catch (e) { this.phErr = e.message; }
      this.phPoll();
    },
    // While the card is open and a step is still open, check again every few seconds (installing, signing in).
    phPoll() {
      clearTimeout(this.phTimer);
      const p = this.phone;
      const open = this.settingsOpen && this.setTab === "plugins" && p && p.enabled && !(p.tailscale.running && p.serving);
      if (open) this.phTimer = setTimeout(() => this.loadPhone(), p.pending && p.pending.waiting ? 2500 : 4000);
    },
    phStep(n) {
      const p = this.phone;
      if (!p) return "todo";
      const done = [p.tailscale.installed, p.tailscale.running, p.serving, p.serving][n - 1];
      if (done) return "done";
      const prev = n === 1 || [p.tailscale.installed, p.tailscale.running, p.serving][n - 2];
      return prev ? "now" : "todo";
    },
    async phServe(on) {
      this.phBusy = on ? "Turning on sharing…" : "Stopping sharing…"; this.phErr = "";
      try {
        this.phone = await call("POST", "/api/phone/serve", { on });
        const r = this.phone.result || {};
        if (on && r.ok) this.notify("Sharing is on. Now set up your phone");
        else if (!on) this.notify("Sharing is off");
      } catch (e) { this.phErr = e.message; }
      finally { this.phBusy = ""; this.phPoll(); }
    },
    async phOpenTs() {
      try { await call("POST", "/api/phone/open-tailscale"); this.notify("Opening Tailscale…"); } catch (e) { this.phErr = e.message; }
    },
    async phHosts(patch) {
      try {
        await call("PUT", "/api/auth/remote", patch);
        if (patch.add_host) this.phHost = "";
        await this.loadPhone();
        this.notify(patch.remove_host ? "Address removed" : "Address allowed");
      } catch (e) { this.notify(e.message); }
    },
    qr(text) {
      if (!text || !window.qrcode) return "";
      try { const q = window.qrcode(0, "M"); q.addData(text); q.make(); return q.createSvgTag({ cellSize: 4, margin: 2, scalable: true }); }
      catch (_) { return ""; }
    },
  });
})();
