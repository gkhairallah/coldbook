// Help and What's New: a full-screen page like Settings (#help/<topic>). Merged into the dashboard component.
(function () {
  const ico = (d) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
  const TABS = [
    { id: "whatsnew", label: "What's New", sub: "Changes in each release", icon: ico('<path d="M12 3l2.2 5.3L20 9l-4.4 3.8L17 18.5 12 15.6 7 18.5l1.4-5.7L4 9l5.8-.7z"/>') },
    { id: "start", label: "Getting started", sub: "First steps and privacy", icon: ico('<circle cx="12" cy="12" r="9"/><path d="M10 8.5l5 3.5-5 3.5z"/>') },
    { id: "dashboard", label: "Dashboard", sub: "Totals, coin cards, views", icon: ico('<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>') },
    { id: "ledger", label: "Ledger accounts", sub: "Adding and checking them", icon: ico('<rect x="3" y="7" width="18" height="10" rx="2"/><path d="M15 7v10"/>') },
    { id: "coinbase", label: "Coinbase", sub: "Keys and portfolios", icon: ico('<circle cx="12" cy="12" r="9"/><path d="M15 9.5a4 4 0 1 0 0 5"/>') },
    { id: "trade", label: "Trade", sub: "Buy, recurring, send, move", icon: ico('<path d="M7 7h11l-3-3"/><path d="M17 17H6l3 3"/>') },
    { id: "ownership", label: "Ownership", sub: "Mine, businesses, Not mine", icon: ico('<circle cx="12" cy="12" r="9"/><path d="M12 3v9l6.4 6.4"/>') },
    { id: "taxes", label: "Taxes", sub: "Cost basis and CPA export", icon: ico('<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5"/><path d="M10 13h6M10 17h4"/>') },
    { id: "networth", label: "Net worth", sub: "Property, metals, plugins", icon: ico('<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/>') },
    { id: "accounts", label: "Accounts & transactions", sub: "Balances, holdings, spending", icon: ico('<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M3 10h18M7 15h4"/>') },
    { id: "spending", label: "Spending", sub: "Income, spending, comparisons", icon: ico('<path d="M5 20V10M12 20V4M19 20v-7"/>') },
    { id: "estate", label: "Real estate", sub: "Value, mortgage, equity and costs", icon: ico('<path d="M4 20.5V4.5h9v16"/><path d="M13 10h7v10.5"/><path d="M2.5 20.5h19"/><path d="M7 8.5h3M7 12.5h3M7 16.5h3M16 14h1M16 17h1"/>') },
    { id: "performance", label: "Performance", sub: "Change over time, like for like", icon: ico('<path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/>') },
    { id: "security", label: "Password and lock", sub: "Unlock, auto-lock, recovery", icon: ico('<rect x="4.5" y="10.5" width="15" height="10" rx="2.5"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/>') },
    { id: "data", label: "Sync and data", sub: "Backups, reset, the server", icon: ico('<path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 4v5h-5"/>') },
    { id: "trouble", label: "Troubleshooting", sub: "Common messages and fixes", icon: ico('<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6v.6"/><path d="M12 17h.01"/>') },
  ];

  // Topics about parts the Canadian version doesn't have.
  const US_ONLY = document.documentElement.dataset.region === "CA" ? ["coinbase", "trade", "taxes"] : [];

  window.HelpMixin = () => ({
    tourParts: window.ColdbookTour ? window.ColdbookTour.parts() : [],  // tour.js: the tour by part
    helpOpen: false, helpTab: "start", helpTabs: TABS.filter((t) => !US_ONLY.includes(t.id)), about: null,
    seenBuild: +(localStorage.getItem("seenBuild") || 0),

    updBusy: false, updErr: "", updHidden: localStorage.getItem("updateHidden") || "",

    async loadAbout() {
      if (this.about) return this.about;
      try { this.about = await (await fetch("/api/about")).json(); } catch (_) { this.about = null; }
      if (!this._aboutAt) document.addEventListener("visibilitychange", () => this.refreshAbout());
      this._aboutAt = Date.now();
      return this.about;
    },
    // The app can stay open for days: look again (at what the server already knows) on coming back to it.
    async refreshAbout() {
      if (document.hidden || Date.now() - this._aboutAt < 6 * 3600e3) return;
      this._aboutAt = Date.now();
      try { const r = await fetch("/api/about"); if (r.ok) this.about = await r.json(); } catch (_) {}
    },

    // ---- a newer version (app/services/updates.py) ----
    updAvailable() { return !!this.about?.update?.available; },
    updBanner() { return this.updAvailable() && this.updHidden !== this.about.update.latest; },
    hideUpdate() {
      this.updHidden = this.about.update.latest;
      localStorage.setItem("updateHidden", this.updHidden);
    },
    updText() {
      const u = this.about?.update;
      if (!u) return "";
      if (u.available) return `Version ${u.latest} is available. You have ${u.current}.`;
      if (!u.checked) return "Not checked yet.";
      const when = new Date(u.checked).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
      return `You have the latest version, ${u.current}. Checked ${when}.`;
    },
    async _updCall(method, url, body) {
      this.updBusy = true; this.updErr = "";
      try { this.about.update = await this.send(method, url, body); }
      catch (e) { this.updErr = e.message; }
      this.updBusy = false;
    },
    // ---- Update now: the server downloads, checks, swaps and restarts; this page follows along ----
    updRun: null, updSeen: localStorage.getItem("updateSeen") || "",
    async installUpdate() {
      if (this.updRun && !this.updRun.error) return;
      try { await this.send("POST", "/api/updates/install"); }
      catch (e) { this.updRun = { step: "", error: e.message }; return; }
      this.updRun = { step: "Downloading", error: null };
      const t0 = Date.now();
      let down = false;
      while (this.updRun && !this.updRun.error) {
        await new Promise((r) => setTimeout(r, 1000));
        let j = null;
        try { const r = await fetch("/api/updates/install", { cache: "no-store" }); if (r.ok) j = await r.json(); else if (r.status === 401) { location.replace("/"); return; } } catch (_) {}  // locked meanwhile: sign in, and Home shows how it went
        if (!j) { down = true; this.updRun.step = "Restarting"; }
        else if (j.state === "failed") this.updRun.error = j.error;
        else if (j.state === "idle") { location.replace("/"); return; }  // a fresh server: the new version, or the old one again
        else this.updRun.step = j.step;
        if (Date.now() - t0 > 30 * 60e3 && !this.updRun.error)
          this.updRun.error = down ? "Coldbook hasn't come back yet. Open it from its icon; details are in data/updates/update.log." : "This is taking too long. Details are in data/app.log.";
      }
    },
    updNote() {
      const u = this.about?.update?.last;
      if (!u || u.at === this.updSeen) return null;
      if (u.state === "ok") {
        if (u.to !== this.about.version) return null;
        return { ok: true, title: `Coldbook is now ${u.to}`,
          text: u.installer ? "One more step: double-click Install Coldbook in the app's folder. This release also updates the app icon or the start at log in." : "Your database was backed up first." };
      }
      if (u.state === "undone") return { title: `The update to ${u.to} didn't work`, text: `${u.message} Coldbook went back to ${u.from}, with your data as it was.` };
      if (u.state === "failed") return { title: `The update to ${u.to} didn't happen`, text: `${u.message} Nothing was changed.` };
      return { title: "The update didn't finish", text: `${u.message} Download the latest version and run Install Coldbook to repair the app. Your database is backed up in data/backups.` };
    },
    closeUpdNote() { this.updSeen = this.about.update.last.at; localStorage.setItem("updateSeen", this.updSeen); },
    checkUpdates() { return this._updCall("POST", "/api/updates/check"); },
    toggleUpdates() { return this._updCall("PUT", "/api/updates", { on: !this.about.update.on }); },
    // A dot on the Help button until you've opened What's New for this build.
    helpUnseen() { return !!this.about && this.about.build > this.seenBuild; },
    markSeen() {
      if (!this.about) return;
      this.seenBuild = this.about.build;
      localStorage.setItem("seenBuild", String(this.about.build));
    },
    async openHelp(tab) {
      await this.loadAbout();
      if (this.settingsOpen) this.closeSettings();
      if (tab && TABS.some((t) => t.id === tab)) this.helpTab = tab;
      else if (!tab) this.helpTab = this.helpUnseen() ? "whatsnew" : "start";
      this.helpOpen = true;
      history.replaceState(null, "", "#help/" + this.helpTab);
      document.documentElement.style.overflow = "hidden";
      if (this.helpTab === "whatsnew") this.markSeen();
    },
    goHelp(tab) {
      this.helpTab = tab;
      history.replaceState(null, "", "#help/" + tab);
      if (tab === "whatsnew") this.markSeen();
      this.$nextTick(() => document.querySelector(".help-page")?.scrollTo({ top: 0, behavior: "smooth" }));
    },
    closeHelp() {
      if (location.hash.startsWith("#help")) history.replaceState(null, "", location.pathname + location.search);
      this.helpOpen = false;
      document.documentElement.style.overflow = "";
    },
    // From a Help topic straight to the matching Settings section or Trade tab.
    helpToSettings(section) { this.closeHelp(); this.openSettings(section); },
    helpToTrade(tab) { this.closeHelp(); this.openTrade(tab); },
    relDate(iso) {
      try { return new Date(iso + "T12:00:00").toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" }); }
      catch (_) { return iso; }
    },
  });
})();
