/* Manual accounts (e.g. a pension) and the precious metals inventory. Merged into the dash component. */
window.AssetsMixin = function () {
  const today = () => { const d = new Date(); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
  const num = (v) => { const n = parseFloat(String(v ?? "").replace(/[$,\s]/g, "")); return Number.isFinite(n) ? n : null; };
  const blankManual = () => ({ id: null, name: "", category: "retirement", balance: "", as_of: today(), remind_days: 90, counted: true, notes: "" });
  const blankMetal = () => ({ id: null, preset: "", metal: "gold", form: "coin", product: "", quantity: "1", weight: "1", weight_unit: "ozt",
                              purity: "0.9999", premium_pct: "", purchase_date: "", cost_usd: "", location: "", notes: "",
                              issue: "", grader: "", grade: "", serial: "", tag: "", market_usd: "", market_as_of: "", market_source: "",
                              ref_invoice: "", ref_line: "", ref_label: "", ref_price_usd: "", ref_match: "", pcgs_no: "",
                              showCoin: false, showMarket: false, showRef: false });
  const OZT = { ozt: 1, g: 1 / 31.1034768, kg: 1000 / 31.1034768 };
  const str = (v) => (v == null ? "" : String(v));
  return {
    man: [], manForm: null, manErr: "", manBusy: false,
    met: null, metForm: null, metErr: "", metBusy: false, metPrices: { platinum: "", palladium: "" },
    metFilter: { location: "", grader: "" },
    // Location names: page memory only (never localStorage), shown for a few minutes after you confirm it's you.
    docBusy: null, pcgsBusy: false, pcgsToken: "", pcgsResult: "", locNames: null, locHideAt: 0, locForm: null, locErr: "", locEdit: null,
    metImport: null, metImportText: "", metImportBusy: false, metImportErr: "",
    metMatches: [["aligned", "Aligned"], ["probable", "Probable"], ["printed_only", "Printed only"], ["unmatched", "Unmatched"]],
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
    newMetal() { this.metErr = ""; this.metForm = blankMetal(); this.showMetForm(); },
    showMetForm() {  // the form opens at the top of Inventory; bring it into view and put the cursor in it
      this.$nextTick(() => {
        const f = document.getElementById("met-form"); if (!f) return;
        f.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
        const first = f.querySelector("select, input"); if (first) first.focus({ preventScroll: true });
      });
    },
    editMetal(i) {
      this.metErr = "";
      const f = { ...blankMetal() };
      for (const k of Object.keys(f)) if (k in i) f[k] = str(i[k]);
      Object.assign(f, { id: i.id, preset: "", premium_pct: i.premium_pct ? String(i.premium_pct) : "",
                         showCoin: !!(i.grader || i.grade || i.serial || i.issue || i.tag), showMarket: i.market_usd != null,
                         showRef: !!(i.ref_invoice || i.ref_line || i.ref_price_usd != null) });
      this.metForm = f;
      this.showMetForm();
    },
    pickPreset(id) {
      const p = (this.met?.presets || []).find((x) => x.id === id);
      if (!p) return;
      Object.assign(this.metForm, { metal: p.metal, form: p.form, product: p.id.endsWith("x") ? (p.metal === "gold" ? "Gold bar" : "Silver bar") : p.label, weight: String(p.weight), weight_unit: p.weight_unit, purity: String(p.purity) });
    },
    metFineOz() {
      const f = this.metForm; if (!f) return null;
      const q = num(f.quantity), w = num(f.weight), p = num(f.purity);
      return q && w && p ? q * w * (OZT[f.weight_unit] || 1) * p : null;
    },
    // Same check as weight_warning() in app/services/manual_assets.py: a pure weight typed as the gross weight.
    metWeightWarning() {
      const f = this.metForm; if (!f) return "";
      const w = (num(f.weight) || 0) * (OZT[f.weight_unit] || 1), p = num(f.purity);
      if (!(w > 0 && p > 0 && p < 0.999)) return "";
      for (const x of this.met?.presets || []) {
        if (x.metal !== f.metal || x.purity >= 0.999 || Math.abs(x.purity - p) > 0.0005) continue;
        const gross = x.weight * OZT[x.weight_unit], pure = gross * x.purity;
        if (Math.abs(w - pure) <= pure * 0.002 && Math.abs(w - gross) > gross * 0.002)
          return `${x.label} holds ${+pure.toPrecision(5)} oz pure in ${+gross.toPrecision(5)} oz gross. This looks like the pure weight with purity applied again (${+(w * p).toPrecision(5)} oz). Enter the gross weight.`;
      }
      return "";
    },
    metBody() {
      const f = this.metForm, t = (v) => (str(v).trim() || null);
      return { metal: f.metal, form: f.form, product: f.product, quantity: num(f.quantity), weight: num(f.weight),
               weight_unit: f.weight_unit, purity: num(f.purity), premium_pct: num(f.premium_pct) ?? 0,
               purchase_date: f.purchase_date || null, cost_usd: num(f.cost_usd), location: t(f.location), notes: t(f.notes),
               issue: t(f.issue), grader: t(f.grader), grade: t(f.grade), serial: t(f.serial), tag: t(f.tag),
               market_usd: num(f.market_usd), market_as_of: f.market_usd !== "" && f.market_as_of ? f.market_as_of : null, market_source: t(f.market_source),
               ref_invoice: t(f.ref_invoice), ref_line: num(f.ref_line), ref_label: t(f.ref_label), ref_price_usd: num(f.ref_price_usd),
               ref_match: t(f.ref_match), pcgs_no: t(f.pcgs_no) };
    },
    async saveMetal(another = false) {
      const f = this.metForm;
      const body = this.metBody();
      if (!body.quantity) return (this.metErr = "Enter how many pieces");
      if (!body.weight) return (this.metErr = "Enter the weight of one piece");
      if (!body.purity || body.purity > 1) return (this.metErr = "Purity is a fraction, e.g. 0.9999");
      this.metBusy = true; this.metErr = "";
      try {
        this.applyMetals(await this.send(f.id ? "PUT" : "POST", f.id ? `/api/metals/items/${f.id}` : "/api/metals/items", body));
        this.notify("Saved"); this.loadNetworth();
        if (another) {  // the next holder of the same coin: keep what they share, clear what is unique to each
          this.metForm = { ...f, id: null, serial: "", tag: "" };
        } else this.metForm = null;
      } catch (e) { this.metErr = e.message; }
      this.metBusy = false;
    },
    metItems() {
      const f = this.metFilter;
      return (this.met?.items || []).filter((i) => (!f.location || (i.location || "") === f.location) && (!f.grader || (f.grader === "-" ? !i.grader : i.grader === f.grader)));
    },
    metTitle(i) { return (i.issue ? i.issue + " " : "") + i.product; },
    metCoinLine(i) {
      const bits = [];
      if (i.grader || i.grade) bits.push([i.grader, i.grade].filter(Boolean).join(" "));
      if (i.serial) bits.push("#" + i.serial);
      if (i.tag) bits.push(i.tag);
      return bits.join(" · ");
    },
    metPieces(n) { return (+n).toLocaleString() + (+n === 1 ? " piece" : " pieces"); },
    metCoverage() {
      const c = this.met?.cost_coverage; if (!c || !c.pieces) return "";
      if (!c.without_cost) return "What you paid is recorded for every piece.";
      return `No cost recorded for ${this.metPieces(c.without_cost)} of ${(+c.pieces).toLocaleString()} (${this.oz(c.without_cost_oz)}).` +
             (c.with_cost ? " The gain covers only the pieces with a cost." : "");
    },
    locLabel(code) { return code || ""; },  // codes only: names appear in the Locations list alone, after a confirmation
    // ---- location codes ----
    async revealLocations() {
      try {
        const r = await this.send("POST", "/api/metals/locations/reveal");
        this.showLocNames(r.names, r.seconds);
      } catch (e) { this.notify(e.message); }
    },
    showLocNames(names, seconds = 300) {
      this.locNames = names || {};
      this.locHideAt = Date.now() + seconds * 1000;
      clearTimeout(this._locT);
      this._locT = setTimeout(() => this.hideLocations(), seconds * 1000);
      if (!this._locVis) {
        this._locVis = () => { if (document.hidden) this.hideLocations(); };
        document.addEventListener("visibilitychange", this._locVis);
      }
    },
    hideLocations() {
      const was = this.locNames !== null;
      this.locNames = null; this.locForm = null; this.locEdit = null; clearTimeout(this._locT);
      if (was) this.send("POST", "/api/metals/locations/hide").catch(() => {});
    },
    async locSend(method, url, body) {
      this.locErr = "";
      try {
        const r = await this.send(method, url, body);
        this.met.locations = { codes: r.codes, plain_items: r.plain_items };
        if (r.names && this.locNames) this.showLocNames(r.names, Math.max(1, (this.locHideAt - Date.now()) / 1000));
        return r;
      } catch (e) { this.locErr = e.message; return null; }
    },
    async addLocation() {
      const f = this.locForm;
      if (await this.locSend("POST", "/api/metals/locations", { code: f.code, name: f.name })) { this.locForm = null; this.notify("Location added"); }
    },
    startLocEdit(c) { this.locErr = ""; this.locEdit = { code: c.code, new_code: c.code, name: (this.locNames || {})[c.code] || "" }; },
    async saveLocEdit() {
      const f = this.locEdit;
      const r = await this.locSend("PUT", `/api/metals/locations/${encodeURIComponent(f.code)}`, { name: f.name, code: f.new_code !== f.code ? f.new_code : null });
      if (r) { this.locEdit = null; await this.loadAssets(); this.notify("Saved"); }
    },
    async deleteLocation(c) {
      if (!confirm(`Remove location ${c.code}?`)) return;
      if (await this.locSend("DELETE", `/api/metals/locations/${encodeURIComponent(c.code)}`)) { this.locEdit = null; this.notify("Location removed"); }
    },
    async convertLocations() {
      const r = await this.locSend("POST", "/api/metals/locations/convert");
      if (r) { await this.loadAssets(); this.notify(`${Object.keys(r.converted || {}).length} location(s) now use codes`); }
    },
    printWithNames() { window.open("/metals/print?names=1", "_blank", "noopener"); },  // only offered while names are shown
    // ---- CSV import ----
    // ---- PCGS price guide ----
    async savePcgsToken() {
      try { this.met.pcgs = await this.send("PUT", "/api/metals/pcgs/token", { token: this.pcgsToken }); this.pcgsToken = ""; this.notify("PCGS token saved"); }
      catch (e) { this.notify(e.message); }
    },
    async removePcgsToken() {
      if (!confirm("Remove the PCGS token from this computer? Estimates already filled in stay.")) return;
      try { this.met.pcgs = await this.send("DELETE", "/api/metals/pcgs/token"); this.notify("PCGS token removed"); }
      catch (e) { this.notify(e.message); }
    },
    async lookupPcgs() {
      const f = this.metForm; if (!f || !f.id) return;
      this.pcgsBusy = true; this.metErr = "";
      try {
        await this.send("PUT", `/api/metals/items/${f.id}`, this.metBody());  // look up what is on screen
        const r = await this.send("POST", `/api/metals/items/${f.id}/pcgs`);
        this.applyMetals(r); this.loadNetworth();
        const i = (r.items || []).find((x) => x.id === f.id);
        if (i) Object.assign(f, { market_usd: str(i.market_usd), market_as_of: str(i.market_as_of), market_source: str(i.market_source), pcgs_no: str(i.pcgs_no) });
        this.notify(`PCGS price guide: ${this.usd(r.found.value)} each`);
      } catch (e) { this.metErr = e.message; }
      this.pcgsBusy = false;
    },
    async updateAllPcgs() {
      this.pcgsBusy = true; this.pcgsResult = "";
      try {
        const r = await this.send("POST", "/api/metals/pcgs/update");
        this.applyMetals(r); this.loadNetworth();
        const x = r.result;
        const parts = [`${x.updated} updated`];
        if (x.no_price) parts.push(`${x.no_price} without a guide price`);
        if (x.kept_yours) parts.push(`${x.kept_yours} kept your own estimate`);
        if (x.skipped) parts.push(`${x.skipped} left for tomorrow (daily limit)`);
        this.pcgsResult = parts.join(", ") + "." + (x.errors.length ? " " + x.errors.join(" ") : "");
      } catch (e) { this.pcgsResult = e.message; }
      this.pcgsBusy = false;
    },
    // ---- invoice documents (kept inside the database) ----
    async attachDoc(invoice, ev) {
      const file = ev.target.files && ev.target.files[0];
      ev.target.value = "";
      if (!file) return;
      if (file.size > 20 * 1024 * 1024) return this.notify("Files up to 20 MB");
      this.docBusy = invoice;
      try {
        const url = `/api/metals/docs?invoice=${encodeURIComponent(invoice)}&filename=${encodeURIComponent(file.name)}`;
        const r = await fetch(url, { method: "POST", headers: { "X-Requested-With": "coldbook", "Content-Type": "application/octet-stream" }, body: file });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || `Upload failed (${r.status})`);
        this.applyMetals(data); this.notify("Document attached");
      } catch (e) { this.notify(e.message); }
      this.docBusy = null;
    },
    openDoc(d) { window.open(`/api/metals/docs/${d.id}`, "_blank", "noopener"); },
    async removeDoc(d) {
      if (!confirm(`Remove ${d.filename} from Coldbook? This can't be undone, except from a backup.`)) return;
      try { this.applyMetals(await this.send("DELETE", `/api/metals/docs/${d.id}`)); this.notify("Document removed"); }
      catch (e) { this.notify(e.message); }
    },
    docSize(n) { return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; },
    async pickMetImport(ev) {
      const file = ev.target.files && ev.target.files[0];
      ev.target.value = "";
      if (!file) return;
      this.metImportErr = ""; this.metImport = null;
      if (file.size > 2000000) return (this.metImportErr = "The file is too large (over 2 MB)");
      this.metImportText = await file.text();
      this.metImportBusy = true;
      try { this.metImport = { ...(await this.send("POST", "/api/metals/import/preview", { text: this.metImportText })), file: file.name }; }
      catch (e) { this.metImportErr = e.message; }
      this.metImportBusy = false;
    },
    async confirmMetImport() {
      this.metImportBusy = true; this.metImportErr = "";
      try {
        const r = await this.send("POST", "/api/metals/import", { text: this.metImportText });
        this.applyMetals(r.metals); this.loadNetworth();
        this.metImport = null; this.metImportText = "";
        this.notify(`Added ${r.added} item${r.added === 1 ? "" : "s"}`);
      } catch (e) { this.metImportErr = e.message; }
      this.metImportBusy = false;
    },
    cancelMetImport() { this.metImport = null; this.metImportText = ""; this.metImportErr = ""; },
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
      return `Held ${y ? y + "y " : ""}${m}m` + (document.documentElement.dataset.region === "CA" ? "" : h.long_term ? " · long-term" : " · short-term"); // a US tax term
    },
  };
};
