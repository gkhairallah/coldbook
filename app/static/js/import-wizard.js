/* The import wizard inside the Excel panel of the Accounts page: any spreadsheet, in three steps.
   1 Sheets: what each sheet is. 2 Columns: which column is which, on a preview of the sheet's first rows.
   3 Check: what importing would do, then Import. The file and the mapping go to this local server only
   (/api/book/import/...). The server checks every mapping again; nothing here is trusted by it.
   The optional AI helper (Settings → Plugins) is asked only when its button is pressed.
   Loaded before accounts.js, which mixes these methods into its Alpine component (state lives in `xl.wiz`). */
window.ColdbookImportWizard = (api, H) => {
  const LOW_WORDS = [[0.85, "Looks right"], [0.7, "Probably"], [0, "Not sure"]];
  const copy = (x) => JSON.parse(JSON.stringify(x));
  const letter = (i) => { let s = ""; for (i += 1; i; i = Math.floor((i - 1) / 26)) s = String.fromCharCode(65 + ((i - 1) % 26)) + s; return s; };
  const DEFAULT_OPTS = {
    transactions: { amount_mode: "signed", flip_sign: false, account: null, balance_points: false, date_order: "auto", decimal: "auto", skip_totals: true },
    balances: { account: null, date_order: "auto", decimal: "auto", skip_totals: true },
    balance_grid: { orientation: "accounts_in_rows", guess_types: true, value_columns: null, date_order: "auto", decimal: "auto", skip_totals: true },
    holdings: { account: null, decimal: "auto", skip_totals: true },
    accounts: { balance_as: "point", decimal: "auto", skip_totals: true },
    ignore: {},
  };
  return {
    wzTypes: [["cash", "Cash"], ["investment", "Investment"], ["retirement", "Retirement"], ["credit", "Credit card"], ["loan", "Loan"], ["other", "Other"]],
    wzLetter: letter,

    // ---- opening a file --------------------------------------------------------------
    /* Every dropped file comes here first. One already in the Coldbook layout goes to the plain preview. */
    async xlFile(file) {
      if (!file || this.xl.busy) return;
      this.xl.busy = true; this.xl.err = ""; this.xl.report = null; this.xl.file = file; this.xl.wiz = null;
      try {
        const d = await this.xlSend("/api/book/import/inspect", file);
        if (d.template) this.xl.report = await this.xlSend("/api/book/workbook/preview", file);
        else await this.wzOpen(d);
      } catch (e) { this.xl.err = e.message; this.xl.file = null; }
      if (this.xl) this.xl.busy = false;
    },
    async wzOpen(d) {
      const meta = {};
      d.guess.sheets.forEach((m) => { meta[m.sheet] = m; });
      const wiz = {
        token: d.token, file_name: d.file_name, sheets: d.sheets, fields: d.fields, kinds: d.kinds, low: d.low,
        guess: d.guess.recipe, meta, saved: d.saved, usingSaved: false, recipe: copy(d.guess.recipe),
        step: 1, at: 0, touched: {}, aiChanged: {}, source: "guess",
        ai: { plugin_on: false, key_saved: false, model: "" }, mask: true, sent: null, asking: false,
        report: null, tab: "", saveOn: false, saveName: "", done: null,
      };
      if (d.saved) { wiz.recipe = copy(d.saved.recipe); wiz.usingSaved = true; wiz.source = "saved"; }
      this.xl.wiz = wiz;
      const first = wiz.recipe.sheets.findIndex((m) => m.use);
      wiz.at = first < 0 ? 0 : first;
      api("/api/book/import/ai").then((x) => { if (this.xl && this.xl.wiz && this.xl.wiz.token === d.token) this.xl.wiz.ai = x; }).catch(() => {});
    },
    async wzCancel() {
      const w = this.xl && this.xl.wiz;
      if (!w) return;
      this.xl.wiz = null; this.xl.file = null; this.xl.err = "";
      if (!w.done) fetch(`/api/book/import/${encodeURIComponent(w.token)}`, { method: "DELETE", headers: H }).catch(() => {});
    },
    wzUseSaved(on) {
      const w = this.xl.wiz;
      w.usingSaved = on; w.source = on ? "saved" : "guess";
      w.recipe = copy(on ? w.saved.recipe : w.guess);
      w.touched = {}; w.aiChanged = {}; w.report = null;
    },

    // ---- the mapping -------------------------------------------------------------------
    wzM(i) { const w = this.xl.wiz; return w.recipe.sheets[i == null ? w.at : i]; },
    wzSheet(i) { const w = this.xl.wiz; return w.sheets.find((s) => s.name === this.wzM(i).sheet) || w.sheets[0]; },
    wzUsed() { return this.xl.wiz.recipe.sheets.map((m, i) => ({ m, i })).filter((x) => x.m.use && x.m.kind !== "ignore"); },
    wzKindName(k) { return (this.xl.wiz.kinds.find((x) => x.id === k) || {}).name || k; },
    wzSetKind(i, kind) {
      const w = this.xl.wiz, m = w.recipe.sheets[i], g = w.guess.sheets.find((x) => x.sheet === m.sheet);
      w.touched[m.sheet + ":kind"] = true; w.report = null;
      if (g && g.kind === kind && g.use) { w.recipe.sheets[i] = copy(g); return; }  // back to what Coldbook guessed
      m.kind = kind; m.use = kind !== "ignore"; m.columns = {}; m.options = copy(DEFAULT_OPTS[kind]);
      if (m.use && !m.first_row) m.first_row = (m.header_row || 0) + 1;
      if (m.use && !m.header_row) { m.header_row = 1; m.first_row = 2; }
    },
    wzConf(i) {
      const w = this.xl.wiz, m = w.recipe.sheets[i], meta = w.meta[m.sheet];
      if (!meta || w.touched[m.sheet + ":kind"] || w.source !== "guess") return null;
      return meta;
    },
    wzConfWord(c) { return LOW_WORDS.find((x) => c >= x[0])[1]; },
    wzNotes(i) { const w = this.xl.wiz, meta = w.meta[this.wzM(i).sheet]; return w.source === "guess" && meta && meta.kind === this.wzM(i).kind ? meta.notes : []; },
    /* The fields a column can be, for this sheet's kind and the way its amounts are written. */
    wzFields() {
      const w = this.xl.wiz, m = this.wzM();
      let list = w.fields[m.kind] || [];
      if (m.kind === "transactions") {
        const mode = m.options.amount_mode;
        const drop = mode === "debit_credit" ? ["amount", "direction"] : mode === "direction" ? ["debit", "credit"] : ["debit", "credit", "direction"];
        list = list.filter((f) => !drop.includes(f.id));
      }
      if (m.kind === "balance_grid") {
        const down = m.options.orientation === "dates_in_rows";
        list = [{ id: "label", name: down ? "Dates" : "Account names" }, { id: "_values", name: down ? "An account's balances" : "Balances on that date" }];
      }
      return list;
    },
    wzFieldAt(j) {
      const m = this.wzM(), cols = m.columns;
      const f = Object.keys(cols).find((k) => cols[k] === j) || "";
      // In a grid every other column holds balances unless it was switched off (value_columns: null means all of them).
      if (!f && m.kind === "balance_grid") return !m.options.value_columns || m.options.value_columns.includes(j) ? "_values" : "";
      return f;
    },
    wzSetField(j, field) {
      const w = this.xl.wiz, m = this.wzM();
      if (m.kind === "balance_grid") {
        const all = Array.from({ length: this.wzSheet().cols }, (_, k) => k);
        let on = (m.options.value_columns || all).filter((k) => k !== j && k !== m.columns.label);
        if (field === "label") m.columns.label = j;
        else if (m.columns.label === j) { w.report = null; return; }  // a grid always needs its names or dates column
        if (field === "_values") on = on.concat([j]).sort((a, b) => a - b);
        m.options.value_columns = on.filter((k) => k !== m.columns.label);
        w.touched[m.sheet + ":label"] = true; w.report = null;
        return;
      }
      Object.keys(m.columns).forEach((f) => { if (m.columns[f] === j) delete m.columns[f]; });
      if (field) { m.columns[field] = j; w.touched[m.sheet + ":" + field] = true; }
      if (m.kind === "transactions" && !("balance" in m.columns)) m.options.balance_points = false;
      w.report = null;
    },
    /* low: Coldbook wasn't sure · ai: the AI helper changed it · "": nothing to say. */
    wzMark(field) {
      const w = this.xl.wiz, m = this.wzM();
      if (!field || w.touched[m.sheet + ":" + field]) return "";
      if (w.source === "ai") return (w.aiChanged[m.sheet] || []).some((x) => x === "columns." + field || x === "options." + field.replace("options.", "")) ? "ai" : "";
      if (w.source !== "guess") return "";
      const meta = w.meta[m.sheet], f = meta && meta.kind === m.kind ? meta.fields[field] : null;
      return f && f.confidence < w.low ? "low" : "";
    },
    wzWhy(field) {
      const w = this.xl.wiz, m = this.wzM(), meta = w.meta[m.sheet];
      if (w.source === "ai" && this.wzMark(field) === "ai") return "The AI helper suggested this";
      const f = w.source === "guess" && meta && meta.kind === m.kind ? meta.fields[field] : null;
      return f ? (f.confidence < w.low ? "Coldbook isn't sure: " : "Why: ") + f.reason : "";
    },
    wzSetHeader(n) {
      const w = this.xl.wiz, m = this.wzM();
      m.header_row = n; m.first_row = n + 1;
      if (m.last_row && m.last_row <= n) m.last_row = null;
      w.touched[m.sheet + ":rows"] = true; w.report = null;
    },
    wzRowsChanged() {
      const m = this.wzM(), max = this.wzSheet().rows;
      const int = (v, d) => { const n = parseInt(v, 10); return Number.isFinite(n) ? n : d; };
      m.header_row = Math.min(Math.max(int(m.header_row, 0), 0), max);
      m.first_row = Math.min(Math.max(int(m.first_row, m.header_row + 1), m.header_row + 1), Math.max(max, 1));
      const last = int(m.last_row, null);
      m.last_row = last == null || last < m.first_row ? null : last;
      this.xl.wiz.report = null;
    },
    wzRowClass(n) {
      const m = this.wzM();
      if (n === m.header_row) return "is-head";
      return n < m.first_row || (m.last_row && n > m.last_row) ? "is-out" : "";
    },
    wzAccount() { return this.wzM().options.account || { name: "", type: "cash" }; },
    wzSetAccount(key, value) {
      const m = this.wzM();
      m.options.account = { ...this.wzAccount(), [key]: value };
      this.xl.wiz.touched[m.sheet + ":options.account"] = true; this.xl.wiz.report = null;
    },
    wzNeedsAccount() { const m = this.wzM(); return ["transactions", "balances", "holdings"].includes(m.kind) && !("account" in m.columns); },
    wzTouch() { this.xl.wiz.report = null; },

    // ---- steps ---------------------------------------------------------------------------
    wzGo(step) {
      const w = this.xl.wiz;
      this.xl.err = "";
      if (step >= 2 && !this.wzUsed().length) { this.xl.err = "Every sheet is set to Skip. Pick what at least one sheet holds."; return; }
      if (step === 2 && (!this.wzM().use || this.wzM().kind === "ignore")) w.at = this.wzUsed()[0].i;
      if (step === 3) return this.wzCheck();
      w.step = step;
    },
    async wzCheck() {
      const w = this.xl.wiz;
      if (this.xl.busy) return;
      this.xl.busy = true; this.xl.err = "";
      try {
        w.report = await api("/api/book/import/preview", "POST", { token: w.token, recipe: w.recipe, accounts: w.accounts || null });
        w.tab = (["transactions", "balances", "holdings", "accounts"].find((k) => w.report.samples[k].length)) || "";
        if (!w.saveName) w.saveName = w.saved ? w.saved.name : w.file_name.replace(/\.[a-z]+$/i, "");
        w.step = 3;
      } catch (e) { this.xl.err = e.message; }
      if (this.xl) this.xl.busy = false;
    },
    // Which account an account in the file goes to: "new" or an account id. The counts are worked out again.
    async wzMatch(fa, value) {
      const w = this.xl.wiz;
      w.accounts = { ...(w.accounts || {}), [fa.key]: value === "new" ? "new" : +value };
      await this.wzCheck();
    },
    async wzLoadMatches() {
      try { const d = await api("/api/book/import/account-matches"); if (this.xl) this.xl.matches = d.matches; } catch (_) {}
    },
    async wzForgetMatch(m) {
      try { this.xl.matches = (await api("/api/book/import/account-matches?key=" + encodeURIComponent(m.key), "DELETE")).matches; this.say("The next import asks again"); }
      catch (e) { this.xl.err = e.message; }
    },
    wzSampleCols() {
      const rows = this.xl.wiz.report.samples[this.xl.wiz.tab] || [];
      if (!rows.length) return [];
      return Object.keys(rows[0]).filter((k) => k !== "sheet" && k !== "row" && rows.some((r) => r[k] !== null && r[k] !== ""));
    },
    wzColName(k) { return { opening_balance: "Starting balance", cost_basis: "Cost basis" }[k] || k.charAt(0).toUpperCase() + k.slice(1); },
    wzIsMoney(k) { return ["amount", "balance", "price", "quantity", "cost_basis", "opening_balance"].includes(k); },
    wzCell(k, v) {
      if (v === null || v === undefined || v === "") return "";
      if (typeof v === "number") return k === "quantity" ? String(v) : v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      return String(v);
    },
    async wzImport() {
      const w = this.xl.wiz;
      if (this.xl.busy) return;
      this.xl.busy = true; this.xl.err = "";
      try {
        const body = { token: w.token, recipe: w.recipe, accounts: w.accounts || null };
        if (w.saveOn && w.saveName.trim()) body.save_as = w.saveName.trim();
        else if (w.usingSaved && w.saved) body.recipe_id = w.saved.id;
        const r = await api("/api/book/import/run", "POST", body);
        w.done = r; w.step = 4;
        await this.xlRefresh();
      } catch (e) { this.xl.err = e.message; }
      if (this.xl) this.xl.busy = false;
    },
    async wzUndo() {
      const w = this.xl.wiz;
      if (!w.done || !w.done.batch || this.xl.busy) return;
      if (!this.xlUndoAsk(w.done.batch)) return;
      this.xl.busy = true; this.xl.err = "";
      try {
        const r = await api(`/api/book/imports/${w.done.batch.id}/undo`, "POST");
        this.say(r.message);
        this.xl.wiz = null; this.xl.file = null;
        await this.xlRefresh();
      } catch (e) { this.xl.err = e.message; }
      if (this.xl) this.xl.busy = false;
    },
    wzLeave(tab) { this.closeExcel(); this.showTab(tab); },

    // ---- the optional AI helper -----------------------------------------------------------
    async wzShowSent() {
      const w = this.xl.wiz;
      if (w.sent) { w.sent = null; return; }
      this.xl.err = "";
      try {
        const d = await api("/api/book/import/suggest?dry_run=1", "POST", { token: w.token, mask: w.mask });
        const user = JSON.parse(d.payload.messages[0].content);
        w.sent = { model: d.model, url: d.url, sample: JSON.stringify(user, null, 1), system: d.payload.system, note: d.note };
      } catch (e) { this.xl.err = e.message; }
    },
    async wzAsk() {
      const w = this.xl.wiz;
      if (w.asking) return;
      w.asking = true; this.xl.err = "";
      try {
        const d = await api("/api/book/import/suggest", "POST", { token: w.token, mask: w.mask });
        w.recipe = copy(d.recipe); w.aiChanged = d.changed; w.source = "ai"; w.usingSaved = false; w.touched = {}; w.report = null;
        if (!this.wzM().use) { const u = this.wzUsed()[0]; if (u) w.at = u.i; }
        const n = Object.values(d.changed).reduce((a, b) => a + b.length, 0);
        this.say(n ? `The AI changed ${n} thing${n === 1 ? "" : "s"}. Look for the AI marks, then check.` : "The AI agrees with Coldbook's mapping");
      } catch (e) { this.xl.err = e.message; }
      if (this.xl && this.xl.wiz) this.xl.wiz.asking = false;
    },
    wzAiTouched(i) { const w = this.xl.wiz; return w.source === "ai" && (w.aiChanged[w.recipe.sheets[i].sheet] || []).length > 0; },

    // ---- saved mappings (listed in the import pane) ---------------------------------------
    async wzLoadSaved() {
      try { const d = await api("/api/book/import/recipes"); if (this.xl) this.xl.saved = d.recipes; } catch (_) {}
    },
    async wzRename(r) {
      const name = (r.newName || "").trim();
      if (!name) return;
      try { this.xl.saved = (await api(`/api/book/import/recipes/${r.id}`, "PUT", { name })).recipes; }
      catch (e) { this.xl.err = e.message; }
    },
    async wzForget(r) {
      try { this.xl.saved = (await api(`/api/book/import/recipes/${r.id}`, "DELETE")).recipes; this.say("Mapping removed"); }
      catch (e) { this.xl.err = e.message; }
    },
  };
};
