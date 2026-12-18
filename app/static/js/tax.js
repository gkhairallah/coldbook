/* Taxes page (Alpine.js). Talks only to this local server. */
(() => {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const usd2 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const usd0 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 0, maximumFractionDigits: 0 });
  const dFmt = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const COLORS = { BTC: "#d6801f", ETH: "#8f84ee", SOL: "#22a37b", XRP: "#3a8bd1", LTC: "#d0709c" };

  async function api(path, opts = {}) {
    const r = await fetch(path, { headers: H, ...opts });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `Request failed (${r.status})`);
    return body;
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("tax", () => ({
      year: Number(new URLSearchParams(location.search).get("year")) || new Date().getFullYear() - 1,
      r: null, loading: true, error: "",
      discreet: localStorage.getItem("discreet") === "1",
      tab: "sales", open: null, limit: 60,
      yrMenu: false,
      about: null,  // version + build for the footer (links to Help → What's New)
      now: null, nowLoading: false,
      method: { current: "FIFO", history: [] },
      imports: [], importMsg: "", importErr: "", importing: false,
      forms: {}, saving: null, formErr: {},
      toast: "",
      // Owner filter (Settings → Ownership): "all", "me" or a business id
      entity: new URLSearchParams(location.search).get("entity") || localStorage.getItem("taxEntity") || "all",
      wallets: [], walletEdit: null, walletErr: "", walletBusy: false, newWallet: null, newWalletName: "",
      own: null, ruleForm: { entity: "", asset: "", wallet: "", start: "", end: "", note: "" }, ruleErr: "", ruleBusy: false,
      pbForm: { entity: "", until: "" }, pbErr: "", pbBusy: false,

      async init() {
        document.documentElement.classList.toggle("discreet", this.discreet);
        document.addEventListener("keydown", (e) => {
          const t = e.target;
          if (e.key.toLowerCase() === "d" && !e.metaKey && !e.ctrlKey && !e.altKey && !t.isContentEditable
              && !["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName)) this.toggleDiscreet();
        });
        const t = new URLSearchParams(location.search).get("tab");
        if (t) this.setTab(t);
        await this.load();
        api("/api/tax/method").then((m) => (this.method = m)).catch(() => {});
        this.loadImports();
        this.loadOwners();
        this.loadWallets();
        fetch("/api/about").then((r) => r.json()).then((a) => (this.about = a)).catch(() => {});
      },
      async load() {
        this.loading = true; this.error = "";
        try {
          const r = await api(`/api/tax/report/${this.year}${this.entQ("?")}`);
          if (!r.years.includes(this.year)) r.years = [...r.years, this.year].sort((a, b) => b - a);
          if (this.entity !== "all" && !r.entity) this.entity = "all";  // that owner no longer exists
          this.r = r;
          history.replaceState(null, "", `/tax?year=${this.year}${this.entQ("&")}`);
        } catch (e) { this.error = e.message; }
        this.loading = false;
      },
      // Year control: the newest years stay one click away, the rest sit in an "Earlier" menu,
      // so the header keeps its width however many years of history get imported.
      _yrs() { return this.r ? [...this.r.years].sort((a, b) => b - a) : []; },
      recentYears() { const y = this._yrs(); return y.length <= 4 ? y : y.slice(0, 3); },
      olderYears() { const y = this._yrs(); return y.length <= 4 ? [] : y.slice(3); },
      pickYear(y) { if (y !== this.year) { this.year = y; this.open = null; this.limit = 60; this.load(); } },
      setTab(t) {
        this.tab = t;
        if (t === "now" && !this.now) this.loadNow();
      },
      async loadNow() {
        this.nowLoading = true;
        try { this.now = await api(`/api/tax/holdings${this.entQ("?")}`); } catch (e) { this.flash(e.message); }
        this.nowLoading = false;
      },

      // ---- formatting -------------------------------------------------------
      usd(x) { return x == null ? "—" : this.discreet ? "$•••••" : usd2.format(x); },
      usd0(x) { return x == null ? "—" : this.discreet ? "$•••••" : usd0.format(x); },
      signed(x) { return x == null ? "—" : (x > 0 ? "+" : x < 0 ? "−" : "") + (this.discreet ? "$•••••" : usd2.format(Math.abs(x))); },
      toggleDiscreet() {
        this.discreet = !this.discreet;
        document.documentElement.classList.toggle("discreet", this.discreet);
        localStorage.setItem("discreet", this.discreet ? "1" : "0");
      },
      // Chips use a short label; the full wording is the tooltip.
      flagShort(f) {
        return ({ "Received as income": "Income", "Basis from your records": "Your records", "Basis missing": "No basis",
                  "Traced through a wallet outside this app": "Outside wallet", "Token migration (basis carried over)": "Migrated",
                  "Dust (zero basis)": "Dust" })[f] || f;
      },
      date(iso) { return iso ? dFmt.format(new Date(iso + (iso.length === 10 ? "T00:00:00Z" : ""))) : "—"; },
      color(a) { return COLORS[a] || "#8b8f98"; },
      qty(q) {
        const n = Number(q);
        if (!isFinite(n)) return q;
        const d = n >= 1000 ? 2 : n >= 1 ? 6 : 8;
        return n.toLocaleString("en-US", { maximumFractionDigits: d });
      },
      gainClass(x) { return x == null ? "text-fg-3" : x >= 0 ? "text-in" : "text-danger"; },

      // ---- derived ----------------------------------------------------------
      get s() { return this.r ? this.r.summary : null; },
      get missingRows() { return this.r ? this.r.disposals.filter((d) => d.missing_basis) : []; },
      get missingProceeds() { return this.missingRows.reduce((a, d) => a + d.proceeds, 0); },
      get inputsForYear() { return this.r ? this.r.needs_input.filter((n) => n.years.includes(this.year)) : []; },
      get openInputs() { return this.r ? this.r.needs_input.filter((n) => n.kind !== "resolved") : []; },
      get totalGain() { return this.s ? this.s.short.gain + this.s.long.gain : 0; },
      get sales() { return this.r ? this.r.disposals.slice(0, this.limit) : []; },
      remaining(n) {
        const used = (n.entries || []).reduce((a, e) => a + Number(e.qty), 0);
        return Math.max(0, Number(n.qty || 0) - used);
      },

      // ---- your basis entries -------------------------------------------------
      form(n) {
        if (!this.forms[n.key]) this.forms[n.key] = { qty: String(+this.remaining(n).toFixed(10)), acquired_on: "", cost_usd: "", note: "" };
        return this.forms[n.key];
      },
      async saveBasis(n) {
        const f = this.form(n);
        this.formErr[n.key] = "";
        if (!f.acquired_on || f.cost_usd === "") { this.formErr[n.key] = "Enter the purchase date and what you paid."; return; }
        this.saving = n.key;
        try {
          await api(f.id ? `/api/tax/basis/${f.id}` : "/api/tax/basis", { method: f.id ? "PUT" : "POST", body: JSON.stringify({ event_key: n.key, qty: f.qty, acquired_on: f.acquired_on,
            cost_usd: Number(String(f.cost_usd).replace(/[$,]/g, "")), note: f.note || null }) });
          delete this.forms[n.key];
          await this.load();
          this.flash("Saved. Your report is updated.");
        } catch (e) { this.formErr[n.key] = e.message; }
        this.saving = null;
      },
      editBasis(n, e) {
        this.formErr[n.key] = "";
        this.forms[n.key] = { id: e.id, qty: String(e.qty), acquired_on: e.acquired_on, cost_usd: String(e.cost_usd), note: e.note || "" };
      },
      carriedText(n) {
        const from = (n.carried_from || []).map((c) => `${c.wallet} on ${this.date(c.date)}`);
        const where = [...new Set(from)].join(" and ");
        return `${this.qty(n.received)} ${n.asset} arrived. ${this.qty(n.carried)} ${n.asset} of it is matched to ${n.asset} you sent from ${where || "a tracked wallet"} `
          + "to a wallet outside this app, so it keeps that purchase's basis. Only the rest needs your entry.";
      },
      async removeBasis(id) {
        await api(`/api/tax/basis/${id}`, { method: "DELETE" });
        await this.load();
        this.flash("Entry removed.");
      },

      // ---- method ----------------------------------------------------------------
      async setMethod(m) {
        if (m === this.method.current) return;
        try {
          this.method = await api("/api/tax/method", { method: "POST", body: JSON.stringify({ method: m }) });
          this.flash(m === "HIFO" ? "Standing order recorded: highest-cost coins are sold first from now on." : "Standing order recorded: first in, first out from now on.");
          this.load();
        } catch (e) { this.flash(e.message); }
      },

      // ---- imports ---------------------------------------------------------------
      async loadImports() { try { this.imports = await api("/api/tax/imports"); } catch { this.imports = []; } },
      async importFiles(files) {
        this.importMsg = ""; this.importErr = "";
        if (!files || !files.length) return;
        this.importing = true;
        const msgs = [];
        for (const file of files) {
          try {
            const text = await file.text();
            const res = await api("/api/tax/import", { method: "POST", body: JSON.stringify({ file_name: file.name, text }) });
            if (res.new_wallet) { this.newWallet = res.new_wallet; this.newWalletName = ""; }
            msgs.push(`${file.name}: ${res.format}, ${res.added} new row${res.added === 1 ? "" : "s"}` + (res.skipped ? ` (${res.skipped} already synced from Coinbase)` : ""));
          } catch (e) { this.importErr = `${file.name}: ${e.message}`; }
        }
        this.importMsg = msgs.join(" · ");
        this.importing = false;
        await this.loadImports();
        this.loadWallets(); this.loadOwners();
        await this.load();
      },
      async removeImport(name) {
        await api("/api/tax/imports/remove", { method: "POST", body: JSON.stringify({ file_name: name }) });
        await this.loadImports();
        await this.load();
        this.loadWallets(); this.loadOwners();
        this.flash("Import removed.");
      },

      // ---- wallets ---------------------------------------------------------------
      async loadWallets() { try { this.wallets = await api("/api/tax/wallets"); } catch { this.wallets = []; } },
      mergeTargets(name) { return this.wallets.filter((w) => w.editable && w.name !== name).map((w) => w.name); },
      async renameWallet(old, name, merge = false) {
        this.walletErr = "";
        if (!String(name || "").trim()) { this.walletErr = "Type a name."; return; }
        this.walletBusy = true;
        try {
          const res = await api("/api/tax/wallets/rename", { method: "POST", body: JSON.stringify({ old, new: name, merge }) });
          this.wallets = res.wallets;
          if (this.newWallet === old) this.newWallet = null;
          this.walletEdit = null;
          await Promise.all([this.load(), this.loadImports(), this.loadOwners()]);
          if (this.now) this.loadNow();
          this.flash(merge ? `Merged into ${name}. Reports are updated.` : `Renamed to ${name.trim()}.`);
        } catch (e) { this.walletErr = e.message; }
        this.walletBusy = false;
      },

      // ---- owners (taxes by entity) -------------------------------------------------
      entQ(sep) { return this.entity && this.entity !== "all" ? `${sep}entity=${encodeURIComponent(this.entity)}` : ""; },
      owners() { return (this.r?.owners || []).filter((o) => o.id !== "other"); },
      multiOwner() { return this.owners().length > 1; },
      ownerName(id) { return (this.r?.owners || []).find((o) => o.id === id)?.name || ""; },
      pickEntity(e) {
        if (e === this.entity) return;
        this.entity = e; localStorage.setItem("taxEntity", e);
        this.open = null; this.limit = 60; this.now = null;
        this.load();
        if (this.tab === "now") this.loadNow();
      },
      async loadOwners() { try { this.own = await api("/api/tax/owners"); } catch { this.own = null; } },
      async addRule() {
        const f = this.ruleForm;
        this.ruleErr = "";
        if (!f.entity) { this.ruleErr = "Pick the owner."; return; }
        this.ruleBusy = true;
        try {
          this.own = await api("/api/tax/owners/rules", { method: "POST", body: JSON.stringify({ entity: f.entity, asset: f.asset || null,
            wallet: f.wallet || null, start: f.start || null, end: f.end || null, note: f.note || null }) });
          this.ruleForm = { entity: "", asset: "", wallet: "", start: "", end: "", note: "" };
          await this.load(); if (this.now) this.loadNow();
          this.flash("Rule added. Reports are updated.");
        } catch (e) { this.ruleErr = e.message; }
        this.ruleBusy = false;
      },
      // Coinbase Primary changed hands (e.g. a business got its own Coinbase Business account): up to a day,
      // Primary's history stays with its earlier owner.
      async savePrimaryBefore(clear) {
        const f = this.pbForm;
        this.pbErr = "";
        if (!clear && (!f.entity || !f.until)) { this.pbErr = "Pick the earlier owner and their last day."; return; }
        this.pbBusy = true;
        try {
          this.own = await api("/api/tax/owners/primary-before", { method: "PUT",
            body: JSON.stringify(clear ? { entity: null } : { entity: f.entity, until: f.until }) });
          this.pbForm = { entity: "", until: "" };
          await this.load(); if (this.now) this.loadNow();
          this.flash(clear ? "Earlier owner removed. Reports are updated." : "Saved. Reports are updated.");
        } catch (e) { this.pbErr = e.message; }
        this.pbBusy = false;
      },
      async removeRule(id) {
        try { this.own = await api(`/api/tax/owners/rules/${id}`, { method: "DELETE" }); await this.load(); this.flash("Rule removed."); }
        catch (e) { this.flash(e.message); }
      },
      ruleText(r) {
        const what = (r.asset || "All coins") + (r.wallet ? ` on ${r.wallet}` : "");
        const when = r.start && r.end ? `from ${this.date(r.start)} to ${this.date(r.end)}` : r.start ? `from ${this.date(r.start)}` : r.end ? `up to ${this.date(r.end)}` : "any date";
        return `${what}, ${when}`;
      },
      async setRowOwner(key, entity) {
        try {
          await api("/api/tax/owners/tags", { method: "PUT", body: JSON.stringify({ key, entity: entity || null }) });
          await this.load(); this.loadOwners(); if (this.now) this.loadNow();
          this.flash(entity ? `Moved to ${this.ownerName(entity)}. Reports are updated.` : "Owner change cleared.");
        } catch (e) { this.flash(e.message); }
      },
      tagOf(key) { return (this.own?.tags || []).find((t) => t.key === key)?.entity || ""; },

      flash(msg) { this.toast = msg; clearTimeout(this._t); this._t = setTimeout(() => (this.toast = ""), 3200); },
    }));
  });
})();
