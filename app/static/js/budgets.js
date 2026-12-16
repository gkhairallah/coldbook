/* Budgets tab of the Spending page (Alpine.js). Adds its state and methods to the page's "spend" component
   (spending.js calls window.ColdbookBudgets), so it shares the All / Mine / Entity view, Discreet view and the
   money formatting. The rules and the math are in app/services/budgets.py. */
(() => {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const dMonth = new Intl.DateTimeFormat("en-US", { month: "long", year: "numeric", timeZone: "UTC" });
  const dMon = new Intl.DateTimeFormat("en-US", { month: "short", timeZone: "UTC" });
  const monthMs = (m) => Date.parse(m + "-01T00:00:00Z");
  const isMonth = (v) => /^\d{4}-\d{2}$/.test(v || "");

  async function call(method, path, body) {
    const r = await fetch(path, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const out = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof out.detail === "string" ? out.detail : `Request failed (${r.status})`);
    return out;
  }

  const mixin = () => ({
    tab: location.hash.startsWith("#budgets") ? "budgets" : "report",
    bMonth: (() => { const m = new URLSearchParams(location.hash.split("?")[1] || "").get("month"); return isMonth(m) ? m : ""; })(),
    b: null, bLoading: false, bError: "", bSeq: 0,
    bOpen: {},       // category id -> subcategories shown
    bForm: null,     // the budget being added or changed
    bBusy: false,

    setTab(t) {
      if (t === this.tab) return;
      this.tab = t;
      this.fMenu = ""; this.perMenu = false; this.expMenu = false;
      this.syncUrl();
      this.load();
    },
    syncUrl() {
      const base = location.pathname + location.search;
      if (this.tab === "budgets") history.replaceState(null, "", base + "#budgets" + (this.bMonth && this.b && !this.b.current ? "?month=" + this.bMonth : ""));
      else history.replaceState(null, "", base);
    },
    async loadBudgets() {
      const seq = ++this.bSeq;
      this.bError = "";
      this.bLoading = true;
      const p = new URLSearchParams({ view: this.viewQ() });
      if (this.bMonth) p.set("month", this.bMonth);
      try {
        const b = await (await fetch("/api/budgets?" + p, { headers: H })).json();
        if (seq !== this.bSeq) return;
        if (b.detail) throw new Error(b.detail);
        this.b = b;
        this.bMonth = b.month;
        if (b.entities) this.entities = b.entities;
        this.syncUrl();
      } catch (e) { if (seq === this.bSeq) this.bError = e.message || String(e); }
      if (seq === this.bSeq) this.bLoading = false;
    },
    stepMonth(n) {
      if (!this.b) return;
      this.bMonth = n === 0 ? "" : n < 0 ? this.b.prev : this.b.next;
      this.loadBudgets();
    },

    // ---- display -----------------------------------------------------------
    monthName(m) { return m ? dMonth.format(new Date(monthMs(m))) : ""; },
    monShort(m) { return m ? dMon.format(new Date(monthMs(m))) : ""; },
    get bt() { return this.b ? this.b.totals : null; },
    get bHead() {
      const b = this.b;
      if (!b) return "";
      if (b.future) return "A month still to come";
      if (!b.current) return "How the month ended";
      return b.days_left === 0 ? "Last day of the month" : `${b.days_left} ${b.days_left === 1 ? "day" : "days"} left in the month`;
    },
    // Width of the spent bar (0-100) and where the pace marker sits, for a row with `available` to spend.
    bBar(r) {
      if (!(r.available > 0)) return r.spent > 0 ? "100%" : "0%";
      return Math.max(0, Math.min(100, (r.spent / r.available) * 100)).toFixed(1) + "%";
    },
    paceAt() { return this.b && this.b.month_share_pct != null ? this.b.month_share_pct + "%" : null; },
    leftText(r) {
      if (r.left < -0.004) return this.usd(-r.left) + " over";
      return this.usd(r.left) + " left";
    },
    paceText(r) {
      if (r.pace === "over") return "Over budget";
      if (r.pace === "ahead") return "Ahead of pace";
      return this.b && this.b.current ? "On track" : "Within budget";
    },
    rowSub(r) {
      const bits = [this.usd(r.spent) + " of " + this.usd(r.available)];
      if (r.rollover && r.rollover_from) bits.push("carried over since " + this.monShort(r.rollover_from) + " " + r.rollover_from.slice(0, 4));
      if (r.carried) bits.push((r.carried > 0 ? "includes " + this.usd(r.carried) + " carried over" : this.usd(-r.carried) + " overspent before"));
      else if (r.from_subcategories) bits.push("from its subcategories");
      return bits.join(" · ");
    },
    histBars(r) {
      const h = r.history || [];
      const top = Math.max(0.01, ...h.map((x) => Math.max(x.spent, x.budget)));
      const w = 84 / Math.max(1, h.length);
      return h.map((x, i) => {
        const hh = x.spent > 0 ? Math.max(1.5, (x.spent / top) * 20) : 1;
        const over = x.budget > 0 && x.spent > x.budget + 0.005;
        const line = x.budget > 0 ? `<rect x="${(i * w + 0.4).toFixed(1)}" y="${(24 - (x.budget / top) * 20 - 0.6).toFixed(1)}" width="${(w - 0.8).toFixed(1)}" height="1.2" class="bd-hline"/>` : "";
        return `<rect x="${(i * w + 1.2).toFixed(1)}" y="${(24 - hh).toFixed(1)}" width="${(w - 2.4).toFixed(1)}" height="${hh.toFixed(1)}" rx="1" class="${over ? "bd-hbar is-over" : "bd-hbar"}"/>` + line;
      }).join("");
    },
    histTitle(r) {
      return (r.history || []).map((x) => `${this.monShort(x.month)}: ${this.usd(x.spent)}${x.budget ? " of " + this.usd(x.budget) : ""}`).join("\n");
    },
    bIsOpen(r) { return !!this.bOpen[r.id]; },
    bToggle(r) { this.bOpen = { ...this.bOpen, [r.id]: !this.bOpen[r.id] }; },
    suggest(avg) { return avg > 0 ? Math.ceil(avg / 10) * 10 : null; },
    bTxUrl(id) {
      const b = this.b;
      if (!b) return "/accounts#transactions";
      const [y, m] = b.month.split("-").map(Number);
      const end = new Date(Date.UTC(y, m, 0)).toISOString().slice(0, 10);
      const p = new URLSearchParams({ start: b.month + "-01", end: end < b.today ? end : b.today });
      if (id === 0) p.set("uncategorized", 1); else p.set("category_id", id);
      return "/accounts#transactions?" + p;
    },

    // ---- Copilot Money: copy its budgets once, as a starting point (plugin on, with its transactions) ----
    bNote: "",
    async copyCopilot() {
      if (this.bBusy) return;
      const again = this.b && this.b.has_budgets;
      if (again && !confirm("Copy Copilot's budgets again? Budgets copied from Copilot before are replaced; budgets you set here yourself stay.")) return;
      this.bBusy = true; this.bNote = ""; this.bError = "";
      try {
        const r = await call("POST", "/api/book/budgets/from-copilot");
        const sk = r.skipped || {};
        const bits = [];
        if (sk.yours) bits.push(`${sk.yours} kept because you set them here`);
        if (sk.no_category) bits.push(`${sk.no_category} for categories Copilot no longer has`);
        if (sk.not_spending) bits.push(`${sk.not_spending} on categories left out of spending`);
        this.bNote = `Copied ${r.copied} ${r.copied === 1 ? "budget" : "budgets"} from Copilot` + (bits.length ? ` (skipped: ${bits.join(", ")})` : "") + ". They're yours to change now.";
        await this.loadBudgets();
      } catch (e) { this.bError = e.message; }
      this.bBusy = false;
    },

    // ---- add / change ----------------------------------------------------------
    catOf(id) { return (this.b ? this.b.categories : []).find((c) => c.id === +id) || null; },
    catLabel(c) {
      if (!c) return "";
      const p = c.parent_id ? this.catOf(c.parent_id) : null;
      return (c.emoji ? c.emoji + " " : "") + (p ? p.name + " › " : "") + c.name;
    },
    openBudget(id) {
      const c = id ? this.catOf(id) : null;
      this.bForm = { id: c ? c.id : "", fixed: !!c, amount: c && c.budget ? String(c.budget) : "",
                     rollover: c ? c.rollover : false, rollover_from: (c && c.rollover_from) || "", had: !!(c && c.budget), err: "" };
      if (c && !c.budget && this.suggest(c.average)) this.bForm.amount = String(this.suggest(c.average));
    },
    pickCat(id) {
      const c = this.catOf(id);
      if (!this.bForm || !c) return;
      this.bForm.id = c.id;
      this.bForm.had = !!c.budget;
      this.bForm.rollover = c.rollover;
      this.bForm.rollover_from = c.rollover_from || "";
      this.bForm.amount = c.budget ? String(c.budget) : (this.suggest(c.average) ? String(this.suggest(c.average)) : "");
    },
    get formCat() { return this.bForm ? this.catOf(this.bForm.id) : null; },
    // Months the carry-over can start from: the category's first budget month up to the month shown.
    get fromMonths() {
      const c = this.formCat, b = this.b;
      if (!b) return [];
      const first = c && c.first_budget && c.first_budget < b.month ? c.first_budget : b.month;
      const out = [{ id: "", label: "Its first budget month" + (c && c.first_budget ? " (" + this.monthName(c.first_budget) + ")" : "") }];
      let [y, m] = first.split("-").map(Number);
      for (let i = 0; i < 120; i++) {
        const id = `${y}-${String(m).padStart(2, "0")}`;
        if (id > b.month) break;
        if (id !== first || !(c && c.first_budget)) out.push({ id, label: this.monthName(id) });
        m += 1; if (m > 12) { m = 1; y += 1; }
      }
      return out;
    },
    async saveBudget(amount) {
      const f = this.bForm;
      if (!f || this.bBusy) return;
      const v = amount != null ? amount : Number(String(f.amount).replace(/[$,\s]/g, ""));
      if (!f.id) { f.err = "Pick a category"; return; }
      if (!Number.isFinite(v) || v < 0) { f.err = "Enter the budget as a number, like 400"; return; }
      this.bBusy = true; f.err = "";
      try {
        await call("PUT", "/api/book/budgets/" + f.id, { amount: v, rollover: !!f.rollover, start: this.b.month,
                                                          rollover_from: f.rollover ? (f.rollover_from || "") : "" });
        this.bForm = null;
        await this.loadBudgets();
      } catch (e) { f.err = e.message; }
      this.bBusy = false;
    },
  });

  // spending.js hands its component here; the getters must stay getters, so copy property descriptors.
  window.ColdbookBudgets = (o) => Object.defineProperties(o, Object.getOwnPropertyDescriptors(mixin()));
})();
