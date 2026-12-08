/* Manual accounts (e.g. a pension) and the precious metals inventory. Merged into the dash component. */
window.AssetsMixin = function () {
  const today = () => { const d = new Date(); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
  const num = (v) => { const n = parseFloat(String(v ?? "").replace(/[$,\s]/g, "")); return Number.isFinite(n) ? n : null; };
  const blankManual = () => ({ id: null, name: "", category: "retirement", balance: "", as_of: today(), remind_days: 90, counted: true, notes: "" });
  const blankMetal = () => ({ id: null, preset: "", metal: "gold", form: "coin", product: "", quantity: "1", weight: "1", weight_unit: "ozt",
                              purity: "0.9999", premium_pct: "", purchase_date: "", cost_usd: "", location: "", notes: "" });
  return {
    man: [], manForm: null, manErr: "", manBusy: false,
    met: null, metForm: null, metErr: "", metBusy: false, metPrices: { platinum: "", palladium: "" },
    manCats: [["retirement", "Retirement & pension"], ["investment", "Investments"], ["cash", "Cash"], ["other", "Other asset"], ["loan", "Loan (debt)"]],
    remindOpts: [[0, "Never"], [30, "After a month"], [90, "After 3 months"], [180, "After 6 months"], [365, "After a year"]],

    async loadAssets() {
      try {
        const [m, metals] = await Promise.all([this.getJSON("/api/manual-accounts"), this.getJSON("/api/metals")]);
        this.man = m.accounts; this.applyMetals(metals);
      } catch (e) { console.error(e); }
    },
    applyMetals(v) {
      this.met = v;
      this.metPrices = { platinum: v.manual_prices.platinum ?? "", palladium: v.manual_prices.palladium ?? "" };
    },
    dOnly(iso) { return iso ? new Date(iso + "T12:00:00").toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : ""; },
    manCatLabel(c) { return (this.manCats.find((x) => x[0] === c) || [c, c])[1]; },
    manAge(a) {
      if (!a.as_of) return "No date";
      const d = a.age_days;
      return "As of " + this.dOnly(a.as_of) + (d > 0 ? ` (${d < 60 ? d + " days" : Math.round(d / 30.4) + " months"} ago)` : " (today)");
    },

    // ---- manual accounts ----
    newManual() { this.manErr = ""; this.manForm = blankManual(); },
    editManual(a) { this.manErr = ""; this.manForm = { ...a, balance: String(a.balance), notes: a.notes || "" }; },
    async saveManual() {
      const f = this.manForm, bal = num(f.balance);
      if (!f.name.trim()) return (this.manErr = "Give the account a name");
      if (bal === null) return (this.manErr = "Enter the balance");
      this.manBusy = true; this.manErr = "";
      const body = { name: f.name, category: f.category, balance: bal, as_of: f.as_of || today(), remind_days: +f.remind_days,
                     counted: !!f.counted, notes: f.notes || null };
      try {
        await this.send(f.id ? "PUT" : "POST", f.id ? `/api/manual-accounts/${f.id}` : "/api/manual-accounts", body);
        this.manForm = null; this.notify("Saved");
        await this.loadAssets(); this.loadNetworth();
      } catch (e) { this.manErr = e.message; }
      this.manBusy = false;
    },
    async toggleManualCounted(a) {
      try { await this.send("PUT", `/api/manual-accounts/${a.id}`, { counted: !a.counted }); await this.loadAssets(); this.loadNetworth(); }
      catch (e) { this.notify(e.message); }
    },
    async deleteManual(a) {
      if (!confirm(`Remove "${a.name}" and its balance history?`)) return;
      try { await this.send("DELETE", `/api/manual-accounts/${a.id}`); this.manForm = null; await this.loadAssets(); this.loadNetworth(); }
      catch (e) { this.notify(e.message); }
    },

    // ---- precious metals ----
    newMetal() { this.metErr = ""; this.metForm = blankMetal(); },
    editMetal(i) {
      this.metErr = "";
      this.metForm = { ...i, preset: "", quantity: String(i.quantity), weight: String(i.weight), purity: String(i.purity),
                       premium_pct: i.premium_pct ? String(i.premium_pct) : "", cost_usd: i.cost_usd == null ? "" : String(i.cost_usd),
                       purchase_date: i.purchase_date || "", location: i.location || "", notes: i.notes || "" };
    },
    pickPreset(id) {
      const p = (this.met?.presets || []).find((x) => x.id === id);
      if (!p) return;
      Object.assign(this.metForm, { metal: p.metal, form: p.form, product: p.id.endsWith("x") ? (p.metal === "gold" ? "Gold bar" : "Silver bar") : p.label, weight: String(p.weight), weight_unit: p.weight_unit, purity: String(p.purity) });
    },
    metFineOz() {
      const f = this.metForm; if (!f) return null;
      const per = { ozt: 1, g: 1 / 31.1034768, kg: 1000 / 31.1034768 }[f.weight_unit] || 1;
      const q = num(f.quantity), w = num(f.weight), p = num(f.purity);
      return q && w && p ? q * w * per * p : null;
    },
    async saveMetal() {
      const f = this.metForm;
      const body = { metal: f.metal, form: f.form, product: f.product, quantity: num(f.quantity), weight: num(f.weight),
                     weight_unit: f.weight_unit, purity: num(f.purity), premium_pct: num(f.premium_pct) ?? 0,
                     purchase_date: f.purchase_date || null, cost_usd: num(f.cost_usd), location: f.location || null, notes: f.notes || null };
      if (!body.quantity) return (this.metErr = "Enter how many pieces");
      if (!body.weight) return (this.metErr = "Enter the weight of one piece");
      if (!body.purity || body.purity > 1) return (this.metErr = "Purity is a fraction, e.g. 0.9999");
      this.metBusy = true; this.metErr = "";
      try {
        this.applyMetals(await this.send(f.id ? "PUT" : "POST", f.id ? `/api/metals/items/${f.id}` : "/api/metals/items", body));
        this.metForm = null; this.notify("Saved"); this.loadNetworth();
      } catch (e) { this.metErr = e.message; }
      this.metBusy = false;
    },
    async deleteMetal(i) {
      if (!confirm(`Remove ${i.quantity} × ${i.product} from the inventory?`)) return;
      try { this.applyMetals(await this.send("DELETE", `/api/metals/items/${i.id}`)); this.metForm = null; this.loadNetworth(); }
      catch (e) { this.notify(e.message); }
    },
    async refreshMetals() {
      this.metBusy = true;
      try { this.applyMetals(await this.send("POST", "/api/metals/refresh")); this.loadNetworth(); this.notify("Prices updated"); }
      catch (e) { this.notify(e.message); }
      this.metBusy = false;
    },
    async saveMetalPrices() {
      try {
        this.applyMetals(await this.send("PUT", "/api/metals/settings", { manual_prices: { platinum: num(this.metPrices.platinum), palladium: num(this.metPrices.palladium) } }));
        this.loadNetworth(); this.notify("Saved");
      } catch (e) { this.notify(e.message); }
    },
    async markCounted() {
      try { this.applyMetals(await this.send("PUT", "/api/metals/settings", { counted_today: true })); this.notify("Marked as counted today"); }
      catch (e) { this.notify(e.message); }
    },
    oz(v) { return v == null ? "—" : (this.discreet ? "•••" : (+v).toLocaleString("en-US", { maximumFractionDigits: v < 10 ? 3 : 2 })) + " oz"; },
    heldText(h) {
      if (!h) return "";
      const y = Math.floor(h.days / 365), m = Math.floor((h.days % 365) / 30.4);
      return `Held ${y ? y + "y " : ""}${m}m · ${h.long_term ? "long-term" : "short-term"}`;
    },
  };
};
