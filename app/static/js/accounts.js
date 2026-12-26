/* Accounts page (Alpine.js): the accounts and transactions you keep yourself, and the Excel panel (template,
   one-time import, linked workbook, export; the import wizard for other layouts is in import-wizard.js). Talks only to this local server (/api/book/...). Shares the All / Mine / Entity view, Discreet view and theme with the dashboard through
   localStorage. Rows that come from somewhere else (a linked workbook, a plugin) are read-only here: the server
   refuses to change them, and the page shows a lock and where they come from. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  const MASK = "•••••";
  const HOME = document.documentElement.dataset.cur || "USD"; // the currency totals add up in
  const dFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const dShort = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const fmts = {};
  const money = (cur, digits = 2) => {
    const k = cur + digits;
    if (!fmts[k]) {
      try { fmts[k] = new Intl.NumberFormat(HOME === "CAD" ? "en-CA" : "en-US", { style: "currency", currency: cur || HOME, minimumFractionDigits: digits, maximumFractionDigits: digits }); }
      catch (_) { fmts[k] = new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits }); }
    }
    return fmts[k];
  };
  const qtyFmt = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 });
  const PERIODS = [["month", "This month"], ["last_month", "Last month"], ["30d", "Last 30 days"], ["90d", "Last 90 days"],
                   ["ytd", "This year"], ["year", "Last 12 months"], ["all", "All time"], ["custom", "Custom dates"]];
  const PAGE = 50;

  async function api(path, method = "GET", body) {
    const init = { method, headers: body === undefined ? H : { ...H, "Content-Type": "application/json" } };
    if (body !== undefined) init.body = JSON.stringify(body);
    const r = await fetch(path, init);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      const e = new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
      e.status = r.status;
      throw e;
    }
    return d;
  }
  const num = (v) => {
    const n = parseFloat(String(v == null ? "" : v).replace(/[,$\s]/g, ""));
    return Number.isFinite(n) ? n : null;
  };
  // accounts / cats / tags are lists of picked values (strings); cats "0" = no category.
  const blankFilter = () => ({ accounts: [], cats: [], tags: [], period: "all", start: "", end: "", q: "" });

  document.addEventListener("alpine:init", () => {
    Alpine.data("book", () => {
      let ents = [];
      try { ents = JSON.parse(localStorage.getItem("viewEntities") || "[]"); } catch (_) {}
      return {
        tab: "accounts",
        view: ["mine", "entity"].includes(localStorage.getItem("view")) ? localStorage.getItem("view") : "all",
        entSel: Array.isArray(ents) ? ents : [], entMenu: false, entities: [{ id: "me", name: "Personal" }],
        discreet: localStorage.getItem("discreet") === "1",
        loading: true, error: "", toast: "", toastTimer: null, about: null, busy: false,
        today: new Date().toISOString().slice(0, 10),

        // accounts
        a: null,              // GET /api/book/accounts
        showClosed: false,
        acctForm: null, acctErr: "", acctMore: false, acctDel: null,
        // "Remind me to update the balance": for accounts nothing updates for you, like a pension.
        remindOpts: [[0, "Never"], [30, "After a month"], [90, "After 3 months"], [180, "After 6 months"], [365, "After a year"]],
        det: null, detErr: "",       // the open account (drawer)
        balForm: null, holdForm: null,

        // transactions
        cats: [], tags: [], split: null,
        showSpare: localStorage.getItem("coldbook:show-spare-cats") === "1",  // see shownCats
        filter: blankFilter(), periods: PERIODS, fMenu: "", fq: "",
        tx: [], txCount: 0, txTotals: null, txMore: false, txLoading: false, txLoaded: false, txSeq: 0,
        sel: [],              // selected transaction ids
        bulkCat: "", bulkTag: "", bulkMsg: "",
        form: null, formErr: "",
        addOpen: false, formOpen: false,   // the form: slid down to add a transaction / a dialog to edit one
        payeeList: [], payeeOpen: false, suggest: null, payeeSeq: 0,
        locked: null, lockedErr: "",   // read-only detail of a locked transaction
        catOpen: false, catForm: null, catErr: "", catDel: null, tagEdit: null,
        cmTab: "cats", cmQ: "",       // the Categories and tags window: which list, and what is typed in its search
        xl: null, xlLinked: false,     // the Excel panel; whether a workbook is linked (the dot on the button)

        async init() {
          document.documentElement.classList.toggle("discreet", this.discreet);
          document.addEventListener("keydown", (e) => {
            const t = e.target;
            const typing = t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName);
            if (e.key === "Escape") this.closeTop();
            else if (e.key.toLowerCase() === "d" && !e.metaKey && !e.ctrlKey && !e.altKey && !typing && !this.pk) this.toggleDiscreet();
          });
          window.addEventListener("storage", (e) => {
            if (e.key === "discreet") { this.discreet = e.newValue === "1"; document.documentElement.classList.toggle("discreet", this.discreet); }
          });
          window.addEventListener("hashchange", () => this.readHash());
          this.form = this.blankTx();
          await Promise.all([this.loadAccounts(), this.loadCats()]);
          this.loading = false;
          this.readHash();
          fetch("/api/about").then((r) => r.json()).then((x) => (this.about = x)).catch(() => {});
          api("/api/book/workbook/link").then((x) => (this.xlLinked = !!x.linked)).catch(() => {});
        },

        // ---- tabs and the address bar -------------------------------------------
        readHash() {
          const raw = location.hash.replace(/^#/, ""), cut = raw.indexOf("?");
          const [name, id] = (cut < 0 ? raw : raw.slice(0, cut)).split("/");
          if (name === "excel") { if (!this.xl) this.openExcel(["template", "import", "link"].includes(id) ? id : ""); return; }
          const tab = ["transactions", "metals"].includes(name) ? name : "accounts";
          if (tab === "transactions" && cut >= 0) { this.filterFromLink(new URLSearchParams(raw.slice(cut + 1))); return; }
          if (tab !== this.tab) this.showTab(tab, false);
          else if (tab === "transactions" && !this.txLoaded) this.loadTx();
          if (tab === "accounts" && id && (!this.det || this.det.id !== +id)) this.openAccount(+id);
        },
        // #transactions?start=2026-11-01&end=2026-11-30&category_id=3 (also account_id, tag, q, uncategorized, period;
        // account_id, category_id and tag may repeat, category_id=0 = no category): how the Spending page opens the
        // list on exactly the rows behind one of its numbers.
        filterFromLink(q) {
          const f = blankFilter(), day = (v) => (/^\d{4}-\d{2}-\d{2}$/.test(v || "") ? v : "");
          const ids = (k) => [...new Set(q.getAll(k).filter((v) => /^\d+$/.test(v)).map((v) => String(+v)))];
          f.accounts = ids("account_id").filter((v) => v !== "0"); f.cats = ids("category_id");
          f.tags = [...new Set(q.getAll("tag").map((v) => v.trim()).filter(Boolean))]; f.q = q.get("q") || "";
          if (["1", "true"].includes(q.get("uncategorized") || "") && !f.cats.includes("0")) f.cats.push("0");
          f.start = day(q.get("start")); f.end = day(q.get("end"));
          if (f.start || f.end) f.period = "custom";
          else if (this.periods.some((p) => p[0] === q.get("period"))) f.period = q.get("period");
          this.filter = f;
          this.tab = "transactions";
          this.entMenu = false;
          history.replaceState(null, "", "#transactions");
          this.loadTx();
        },
        showTab(tab, push = true) {
          this.tab = tab;
          this.entMenu = false;
          if (push) history.replaceState(null, "", "#" + tab);
          if (tab === "transactions" && !this.txLoaded) this.loadTx();
          if (tab === "metals" && !this.met) this.loadMetals();
        },
        async loadMetals() {
          try { this.applyMetals(await api("/api/metals")); } catch (e) { this.say(e.message); }
        },

        closeTop() {
          if (this.pk) this.pkClose();
          else if (this.xl) this.closeExcel();
          else if (this.catDel) this.catDel = null;
          else if (this.catOpen) this.catOpen = false;
          else if (this.locked) this.locked = null;
          else if (this.formOpen || (this.addOpen && this.tab === "transactions")) this.closeForm();
          else if (this.acctDel) this.acctDel = null;
          else if (this.acctForm) this.acctForm = null;
          else if (this.metImport) this.cancelMetImport();
          else if (this.metForm) this.metForm = null;
          else if (this.det) this.closeAccount();
        },
        say(msg) {
          this.toast = msg;
          clearTimeout(this.toastTimer);
          this.toastTimer = setTimeout(() => (this.toast = ""), 3200);
        },

        // ---- All / Mine / Entity (same choice as the dashboard) -------------------
        viewQ() {
          if (this.view === "mine") return "mine";
          if (this.view === "entity" && this.entSel.length) return "ent:" + this.entSel.join(",");
          return "all";
        },
        setView(v) {
          if (v === "entity") {
            if (!this.entSel.length) {
              const b = this.entities[1];
              this.entSel = [b ? b.id : "me"];
              localStorage.setItem("viewEntities", JSON.stringify(this.entSel));
            }
            this.entMenu = this.view === "entity" ? !this.entMenu : true;
          } else this.entMenu = false;
          if (v === this.view) return;
          this.view = v;
          localStorage.setItem("view", v);
          this.loadAccounts();
        },
        entOn(id) { return this.entSel.includes(id); },
        toggleEnt(id) {
          const next = this.entOn(id) ? this.entSel.filter((x) => x !== id) : this.entSel.concat(id);
          if (!next.length) return;
          this.entSel = next;
          localStorage.setItem("viewEntities", JSON.stringify(next));
          this.loadAccounts();
        },
        entLabel() {
          const names = this.entities.filter((e) => this.entOn(e.id)).map((e) => e.name);
          if (!names.length) return "Entity";
          return names.length > 2 ? names.length + " entities" : names.join(" + ");
        },
        heroLabel() {
          const cur = HOME !== "USD" ? " · " + HOME : ""; // say which dollars, unless they're US dollars
          if (this.view === "mine") return "Your share of these accounts" + cur;
          if (this.view === "entity") return this.entLabel() + " · these accounts" + cur;
          return "These accounts, assets minus debts" + cur;
        },

        // ---- formatting -----------------------------------------------------------
        toggleDiscreet() {
          this.discreet = !this.discreet;
          document.documentElement.classList.toggle("discreet", this.discreet);
          localStorage.setItem("discreet", this.discreet ? "1" : "0");
        },
        cash(x, cur = HOME, digits = 2) {
          if (x == null) return "—";
          if (this.discreet) return (x < 0 ? "−" : "") + MASK;
          return money(cur, digits).format(x).replace("-", "−");
        },
        signed(x, cur = HOME) {
          if (x == null) return "—";
          if (this.discreet) return (x < 0 ? "−" : "+") + MASK;
          return (x > 0 ? "+" : "") + money(cur).format(x).replace("-", "−");
        },
        usdMain(x) { const s = this.cash(x); return this.discreet || x == null ? s : s.slice(0, -3); },
        usdCents(x) { return this.discreet || x == null ? "" : this.cash(x).slice(-3); },
        qty(x) { return x == null ? "—" : this.discreet ? MASK : qtyFmt.format(x); },
        date(iso) { return iso ? dFmt.format(new Date(iso + "T00:00:00Z")) : "—"; },
        dateShort(iso) {
          if (!iso) return "—";
          return (iso.slice(0, 4) === this.today.slice(0, 4) ? dShort : dFmt).format(new Date(iso + "T00:00:00Z"));
        },
        tone(x) { return x == null || Math.abs(x) < 0.005 ? "text-fg-3" : x > 0 ? "text-in" : "text-danger"; },
        asOf(acct) {
          if (!acct.as_of) return "No date yet";
          return (acct.has_holdings ? "Prices as of " : "As of ") + this.date(acct.as_of);
        },
        balanceWord(acct) { return acct && acct.liability ? "Amount owed" : acct && acct.has_holdings ? "Cash balance" : "Balance"; },
        shareTag(acct) {
          if (this.view !== "mine" || !acct.in_totals || acct.share_pct == null || acct.share_pct >= 100) return "";
          return (acct.business_name ? acct.business_name + " " : "") + acct.share_pct + "%";
        },

        // ---- accounts ---------------------------------------------------------------
        async loadAccounts() {
          try {
            const r = await api("/api/book/accounts?view=" + encodeURIComponent(this.viewQ()));
            this.a = r;
            this.today = r.today || this.today;
            this.syncFormAccount();
            if (r.entities) this.entities = r.entities;
            this.error = "";
          } catch (e) { this.error = e.message; }
        },
        get noAccounts() { return !!this.a && !this.a.accounts.length; },
        get openAccounts() { return this.a ? this.a.accounts.filter((x) => !x.closed) : []; },
        get writable() { return this.openAccounts.filter((x) => !x.locked); },
        // The add form can be set up before the accounts arrive, or point at an account that is now closed or
        // read-only: the menu then shows an account the form doesn't hold. Keep the two the same.
        syncFormAccount() {
          const f = this.form;
          if (!f) return;
          const ids = this.writable.map((x) => String(x.id));
          if (!ids.includes(String(f.account_id))) {
            if (f.id) return;  // editing: keep the row's own account (the server says if it can't be changed)
            f.account_id = ids.length ? (ids.includes(this.oneAccount) ? this.oneAccount : ids[0]) : "";
          }
          if (f.to_account_id && !ids.includes(String(f.to_account_id))) f.to_account_id = "";
        },
        acctName(id) { const x = this.a && this.a.accounts.find((y) => y.id === +id); return x ? x.name : ""; },
        acctCur(id) { const x = this.a && this.a.accounts.find((y) => y.id === +id); return x ? x.currency : HOME; },
        typeOf(id) { return (this.a ? this.a.types : []).find((t) => t.id === id) || { label: "", liability: false }; },
        totalNotes() {
          const t = this.a ? this.a.totals : null, out = [];
          if (!t) return out;
          if (t.other_currency) out.push(t.other_currency === 1 ? "1 account in another currency is listed below but left out of the dollar totals." : t.other_currency + " accounts in other currencies are listed below but left out of the dollar totals.");
          if (t.not_counted) out.push(t.not_counted === 1 ? "1 account is switched off and not counted." : t.not_counted + " accounts are switched off and not counted.");
          return out;
        },

        newAccount() {
          this.acctErr = ""; this.acctMore = false;
          this.acctForm = { id: null, name: "", category: "cash", balance: "", institution: "", currency: HOME, opening_date: this.today, notes: "", counted: true, remind_days: 0 };
        },
        editAccount(acct) {
          this.acctErr = ""; this.acctMore = true;
          this.acctForm = { id: acct.id, name: acct.name, category: acct.category, balance: String(acct.opening_balance), institution: acct.institution || "",
                            currency: acct.currency, opening_date: acct.opening_date || "", notes: acct.notes || "", counted: acct.counted,
                            remind_days: acct.remind_days || 0 };
        },
        async saveAccount() {
          const f = this.acctForm;
          const bal = num(f.balance);
          if (!f.name.trim()) { this.acctErr = "Give the account a name."; return; }
          if (bal == null && (f.id == null || String(f.balance).trim())) { this.acctErr = "Enter the balance as a number, like 1250.00."; return; }
          const body = { name: f.name, category: f.category, institution: f.institution, currency: f.currency || HOME, notes: f.notes, counted: f.counted,
                         opening_date: f.opening_date || null, remind_days: +f.remind_days || 0 };
          if (bal != null) body.opening_balance = bal;
          this.busy = true; this.acctErr = "";
          try {
            const saved = f.id ? await api("/api/book/accounts/" + f.id, "PUT", body) : await api("/api/book/accounts", "POST", body);
            this.acctForm = null;
            await this.loadAccounts();
            if (this.det && this.det.id === saved.id) { this.det = saved; this.loadLoan(saved); }
            this.say(f.id ? "Account saved" : "Account added");
          } catch (e) { this.acctErr = e.message; }
          this.busy = false;
        },
        async toggleCounted(acct) {
          try {
            await api("/api/book/accounts/" + acct.id, "PUT", { counted: !acct.counted });
            await this.loadAccounts();
            if (this.det && this.det.id === acct.id) this.det = await api("/api/book/accounts/" + acct.id);
          } catch (e) { this.say(e.message); }
        },
        async openAccount(id) {
          this.detErr = ""; this.balForm = null; this.holdForm = null;
          try {
            this.det = await api("/api/book/accounts/" + id);
            this.loadLoan(this.det);
            history.replaceState(null, "", "#accounts/" + id);
            document.documentElement.style.overflow = "hidden";
          } catch (e) { this.say(e.message); }
        },
        closeAccount() {
          this.det = null;
          document.documentElement.style.overflow = "";
          history.replaceState(null, "", "#accounts");
        },
        // After a change in the drawer: show the account as the server now has it, and refresh the list behind it.
        async detSaved(view, msg) {
          this.det = view; this.detErr = ""; this.balForm = null; this.holdForm = null;
          this.loadLoan(view);
          if (msg) this.say(msg);
          await this.loadAccounts();
        },
        startBalance() { this.detErr = ""; this.holdForm = null; this.balForm = { balance: "", date: this.today }; },
        async saveBalance() {
          const bal = num(this.balForm.balance);
          if (bal == null) { this.detErr = "Enter the balance as a number, like 1250.00."; return; }
          this.busy = true;
          try { await this.detSaved(await api(`/api/book/accounts/${this.det.id}/balances`, "POST", { balance: bal, date: this.balForm.date || null }), "Balance updated"); }
          catch (e) { this.detErr = e.message; }
          this.busy = false;
        },
        async removeBalance(p) {
          try { await this.detSaved(await api("/api/book/balances/" + p.id, "DELETE"), "Balance removed"); }
          catch (e) { this.detErr = e.message; }
        },
        startHolding(h) {
          this.detErr = ""; this.balForm = null;
          this.holdForm = h ? { id: h.id, symbol: h.symbol, name: h.name || "", quantity: String(h.quantity), price: h.price == null ? "" : String(h.price),
                                cost_basis: h.cost_basis == null ? "" : String(h.cost_basis) }
                            : { id: null, symbol: "", name: "", quantity: "", price: "", cost_basis: "" };
        },
        async saveHolding() {
          const f = this.holdForm, q = num(f.quantity);
          if (!f.symbol.trim()) { this.detErr = "Enter a symbol, like VTI."; return; }
          if (q == null) { this.detErr = "Enter how many you hold."; return; }
          const body = { symbol: f.symbol, name: f.name, quantity: q, price: num(f.price), cost_basis: num(f.cost_basis) };
          this.busy = true;
          try {
            const view = f.id ? await api("/api/book/holdings/" + f.id, "PUT", body) : await api(`/api/book/accounts/${this.det.id}/holdings`, "POST", body);
            await this.detSaved(view, f.id ? "Holding saved" : "Holding added");
          } catch (e) { this.detErr = e.message; }
          this.busy = false;
        },
        async removeHolding() {
          if (!this.holdForm || !this.holdForm.id) return;
          try { await this.detSaved(await api("/api/book/holdings/" + this.holdForm.id, "DELETE"), "Holding removed"); }
          catch (e) { this.detErr = e.message; }
        },
        async setClosed(closed) {
          try { await this.detSaved(await api("/api/book/accounts/" + this.det.id, "PUT", { closed }), closed ? "Account closed" : "Account reopened"); }
          catch (e) { this.detErr = e.message; }
        },
        deleteAccount() {
          const d = this.det;
          this.acctDel = { id: d.id, name: d.name, transactions: d.transactions || 0, balances: (d.balances || []).length,
                           holdings: (d.holdings || []).length, typed: "", err: "" };
        },
        delParts() {
          const d = this.acctDel;
          if (!d) return "";
          const n = (k, one) => d[k] ? `${d[k]} ${one}${d[k] === 1 ? "" : "s"}` : "";
          const parts = [n("transactions", "transaction"), n("balances", "dated balance"), n("holdings", "holding")].filter(Boolean);
          return parts.length ? `It removes the account with its ${parts.join(", ").replace(/, ([^,]*)$/, " and $1")}.` : "It removes the account.";
        },
        delMatches() {
          const norm = (v) => (v || "").split(/\s+/).filter(Boolean).join(" ").toLowerCase();
          return !!this.acctDel && norm(this.acctDel.typed) === norm(this.acctDel.name);
        },
        async confirmDelete() {
          const d = this.acctDel;
          if (!d || !this.delMatches() || this.busy) return;
          this.busy = true;
          try {
            await api("/api/book/accounts/" + d.id + "?confirm=" + encodeURIComponent(d.typed), "DELETE");
            this.acctDel = null;
            this.closeAccount();
            this.txLoaded = false;
            await this.loadAccounts();
            this.say("Account deleted");
          } catch (e) { d.err = e.message; }
          this.busy = false;
        },
        seeTransactions(acct) {
          this.closeAccount();
          this.filter = { ...blankFilter(), accounts: [String(acct.id)] };
          this.txLoaded = false;
          this.showTab("transactions");
        },

        // ---- categories and tags ----------------------------------------------------
        async loadCats() {
          try {
            const [c, t] = await Promise.all([api("/api/book/categories"), api("/api/book/tags")]);
            this.cats = c.categories; this.tags = t.tags;
          } catch (e) { this.error = e.message; }
        },
        // The categories the page offers. When every account comes from Copilot, Coldbook's unused starter
        // categories (`spare`, set by the server) only double Copilot's, so they're left out unless you ask for them
        // in the Categories window. They come back by themselves once you add an account of your own.
        get spareCount() { let n = 0; for (const c of this.cats) { if (c.spare) n++; for (const k of c.children) if (k.spare) n++; } return n; },
        get shownCats() {
          if (this.showSpare || !this.spareCount) return this.cats;
          return this.cats.filter((c) => !c.spare).map((c) => (c.children.some((k) => k.spare) ? { ...c, children: c.children.filter((k) => !k.spare) } : c));
        },
        toggleSpare() { this.showSpare = !this.showSpare; localStorage.setItem("coldbook:show-spare-cats", this.showSpare ? "1" : "0"); },
        // Categories for a picker: archived ones are left out, except the one already chosen.
        pickCats(keep) {
          const ok = (c) => !c.archived || String(c.id) === String(keep);
          return this.shownCats.filter((c) => ok(c) || c.children.some(ok)).map((c) => ({ ...c, usable: ok(c), children: c.children.filter(ok) }));
        },
        catName(id) {
          for (const c of this.cats) {
            if (c.id === +id) return c.name;
            const k = c.children.find((x) => x.id === +id);
            if (k) return c.name + " › " + k.name;
          }
          return "";
        },
        kindWord(k) { return k === "income" ? "Income" : k === "transfer" ? "Transfers" : "Spending"; },
        openCats(tab = "cats") { this.catOpen = true; this.cmTab = tab; this.cmQ = ""; this.catForm = null; this.catErr = ""; this.catDel = null; this.tagEdit = null; },
        cmSwitch(tab) { this.cmTab = tab; this.catForm = null; this.catDel = null; this.tagEdit = null; this.catErr = ""; },
        // The manager's lists, narrowed by its search: a category shows with its subcategories when its name matches,
        // a subcategory that matches shows under its category.
        get cmCats() {
          const q = this.cmQ.trim().toLowerCase();
          if (!q) return this.shownCats;
          return this.shownCats.map((c) => {
            const hit = c.name.toLowerCase().includes(q);
            const kids = hit ? c.children : c.children.filter((k) => k.name.toLowerCase().includes(q));
            return hit || kids.length ? { ...c, children: kids } : null;
          }).filter(Boolean);
        },
        get cmTags() { const q = this.cmQ.trim().toLowerCase(); return q ? this.tags.filter((t) => t.name.toLowerCase().includes(q)) : this.tags; },
        newCat(parent) {
          this.catErr = ""; this.catDel = null; this.tagEdit = null;
          this.catForm = { id: null, name: "", parent_id: parent ? String(parent.id) : "", kind: parent ? parent.kind : "expense",
                           emoji: "", color: "", hex: "", hasKids: false };
        },
        editCat(c) {
          this.catErr = ""; this.catDel = null; this.tagEdit = null;
          this.catForm = { id: c.id, name: c.name, parent_id: c.parent_id ? String(c.parent_id) : "", kind: c.kind, hasKids: !!(c.children && c.children.length),
                           emoji: c.emoji || "", color: c.color || "", hex: c.color || "" };
        },
        // What the category being edited will look like.
        catFormLook() {
          const f = this.catForm, parent = f.parent_id ? this.catLook(+f.parent_id) : null;
          return { name: f.name.trim() || "New category", parent: parent ? parent.name : "",
                   emoji: f.emoji.trim() || (parent ? parent.emoji : null),
                   color: f.color || (parent ? parent.color : window.ColdbookPills.nameColor(f.name)) };
        },
        setCatColor(hex) { this.catForm.color = hex; this.catForm.hex = hex; },
        setTagColor(hex) { this.tagEdit.color = hex; this.tagEdit.hex = hex; },
        typedHex(obj) {
          const v = obj.hex.trim(), ok = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.test(v);
          if (!v) obj.color = "";
          else if (ok) obj.color = window.ColdbookPills.look(v.startsWith("#") ? v : "#" + v).color;
        },
        async saveCat() {
          const f = this.catForm;
          const body = { name: f.name, parent_id: f.parent_id ? +f.parent_id : null, emoji: f.emoji.trim() || null, color: f.color || null };
          if (!f.parent_id) body.kind = f.kind;
          try {
            const r = f.id ? await api("/api/book/categories/" + f.id, "PUT", body) : await api("/api/book/categories", "POST", body);
            this.cats = r.categories; this.catForm = null; this.catErr = "";
            this.say(f.id ? "Category saved" : "Category added");
            if (f.id && this.tab === "transactions") this.loadTx();
            else if (f.id) this.txLoaded = false;
          } catch (e) { this.catErr = e.message; }
        },
        async archiveCat(c) {
          try { this.cats = (await api("/api/book/categories/" + c.id, "PUT", { archived: !c.archived })).categories; this.catErr = ""; }
          catch (e) { this.catErr = e.message; }
        },
        askDeleteCat(c) { this.catErr = ""; this.catForm = null; this.catDel = { cat: c, to: "" }; },
        async deleteCat() {
          const d = this.catDel;
          try {
            const r = await api(`/api/book/categories/${d.cat.id}` + (d.to ? "?reassign_to=" + d.to : ""), "DELETE");
            this.cats = r.categories; this.catDel = null;
            this.say(r.moved ? `Category deleted, ${r.moved} transaction${r.moved === 1 ? "" : "s"} moved` : "Category deleted");
            const gone = [d.cat.id, ...(d.cat.children || []).map((k) => k.id)].map(String);
            this.filter.cats = this.filter.cats.filter((v) => !gone.includes(v));
            this.txLoaded = false;
            if (this.tab === "transactions") this.loadTx();
          } catch (e) { this.catErr = e.message; }
        },
        editTag(t) { this.catErr = ""; this.tagEdit = { id: t.id, name: t.name, color: t.color || "", hex: t.color || "" }; },
        async saveTag() {
          const t = this.tagEdit;
          try {
            const r = await api("/api/book/tags/" + t.id, "PUT", { name: t.name, color: t.color || null });
            const old = this.tags.find((x) => x.id === t.id);
            this.tags = r.tags; this.tagEdit = null; this.catErr = "";
            if (old) this.filter.tags = this.filter.tags.map((v) => (v === old.name ? r.name : v));
            this.say("Tag saved");
            if (this.tab === "transactions") this.loadTx();
          } catch (e) { this.catErr = e.message; }
        },
        async deleteTag(t) {
          const n = t.transactions;
          if (!confirm(n ? `Remove the tag ${t.name}? It comes off ${n} transaction${n === 1 ? "" : "s"}.` : `Remove the tag ${t.name}?`)) return;
          try {
            this.tags = (await api("/api/book/tags/" + t.id, "DELETE")).tags; this.catErr = ""; this.tagEdit = null;
            this.filter.tags = this.filter.tags.filter((v) => v !== t.name);
            this.say("Tag removed");
            if (this.tab === "transactions") this.loadTx();
          } catch (e) { this.catErr = e.message; }
        },

        // ---- the transactions list ----------------------------------------------------
        query(offset) {
          const f = this.filter, p = new URLSearchParams({ limit: PAGE, offset });
          for (const v of f.accounts) p.append("account_id", v);
          if (f.period === "custom") { if (f.start) p.set("start", f.start); if (f.end) p.set("end", f.end); }
          else if (f.period && f.period !== "all") p.set("period", f.period);
          for (const v of f.cats) p.append("category_id", v);
          for (const v of f.tags) p.append("tag", v);
          if (f.q.trim()) p.set("q", f.q.trim());
          return "/api/book/transactions?" + p;
        },
        async loadTx(more = false) {
          const seq = ++this.txSeq;
          this.txLoading = true;
          try {
            const r = await api(this.query(more ? this.tx.length : 0));
            if (seq !== this.txSeq) return;
            this.tx = more ? this.tx.concat(r.transactions) : r.transactions;
            this.txCount = r.count; this.txTotals = r.totals; this.txMore = r.has_more; this.txLoaded = true;
            if (!more) this.sel = [];
            this.error = "";
          } catch (e) { if (seq === this.txSeq) this.error = e.message; }
          if (seq === this.txSeq) this.txLoading = false;
        },
        applyFilter() { this.loadTx(); },
        get filtered() {
          const f = this.filter;
          return !!(f.accounts.length || f.period !== "all" || f.cats.length || f.tags.length || f.q.trim());
        },
        clearFilter() { this.filter = blankFilter(); this.fMenu = ""; this.loadTx(); },
        filterTag(name) { if (!this.filter.tags.includes(name)) this.filter.tags = [...this.filter.tags, name]; this.loadTx(); },
        // ---- the Accounts / Categories / Tags menus (several of each, as on the Spending page) --------
        get oneAccount() { return this.filter.accounts.length === 1 ? this.filter.accounts[0] : ""; },
        openFilter(which) {
          this.fMenu = this.fMenu === which ? "" : which; this.fq = "";
          // Not on a touch screen: the keyboard would come up over the list.
          if (this.fMenu && !matchMedia("(max-width: 640px), (pointer: coarse)").matches) this.$nextTick(() => document.querySelector(`[data-fq="${which}"]`)?.focus());
        },
        listOf(which) { return which === "acc" ? this.filter.accounts : which === "cat" ? this.filter.cats : this.filter.tags; },
        picked(which, v) { return this.listOf(which).includes(String(v)); },
        togglePick(which, v) {
          v = String(v);
          const key = which === "acc" ? "accounts" : which === "cat" ? "cats" : "tags", list = this.filter[key];
          this.filter[key] = list.includes(v) ? list.filter((x) => x !== v) : [...list, v];
          this.loadTx();
        },
        clearPick(which) { this.filter[which === "acc" ? "accounts" : which === "cat" ? "cats" : "tags"] = []; this.loadTx(); },
        fMatches(name) { const q = this.fq.trim().toLowerCase(); return !q || String(name).toLowerCase().includes(q); },
        get accOptions() {
          return (this.a ? this.a.accounts : []).filter((x) => this.fMatches(x.name));
        },
        get tagOptions() { return this.tags.map((t) => t.name).filter((n) => this.fMatches(n)); },
        get catOptions() {
          const q = this.fq.trim().toLowerCase(), has = (n) => !q || n.toLowerCase().includes(q), out = [];
          for (const c of this.shownCats) {
            const kids = (c.children || []).filter((k) => !k.archived || this.picked("cat", k.id));
            const showTop = (!c.archived || this.picked("cat", c.id)) && (has(c.name) || kids.some((k) => has(k.name)));
            if (showTop) out.push({ id: c.id, sub: false, kids: kids.length > 0 });
            for (const k of kids) if (has(k.name) || has(c.name)) out.push({ id: k.id, sub: true });
          }
          return (this.fMatches("No category") ? [{ id: 0, none: true }] : []).concat(out);
        },
        filterSummary(which) {
          const list = this.listOf(which), n = list.length;
          if (!n) return { acc: "All accounts", cat: "All categories", tag: "All tags" }[which];
          if (n === 1) return this.chipName(which, list[0]);
          return n + { acc: " accounts", cat: " categories", tag: " tags" }[which];
        },
        chipName(which, v) {
          if (which === "acc") return ((this.a ? this.a.accounts : []).find((x) => String(x.id) === String(v)) || {}).name || "Account";
          if (which === "cat") return String(v) === "0" ? "No category" : this.catTitle(+v);
          return "#" + v;
        },
        get chips() {
          const f = this.filter;
          return [...f.accounts.map((v) => ({ which: "acc", v })), ...f.cats.map((v) => ({ which: "cat", v })),
                  ...f.tags.map((v) => ({ which: "tag", v }))];
        },
        txAmountClass(t) { return t.type === "transfer" || t.type === "trade" ? "text-fg-2" : t.amount > 0 ? "text-in" : "text-fg"; },
        txSub(t) {
          const bits = [];
          if (t.pending) bits.push("Pending");
          if (t.type === "trade") bits.push("Trade");
          if (t.memo) bits.push(t.memo);
          if (t.note) bits.push("Your note: " + t.note);
          return bits.join(" · ");
        },
        totalsNote() {
          const t = this.txTotals;
          if (!t) return "";
          const parts = ["Transfers between accounts aren't counted as money in or out: they are added up under Transfers."];
          if (t.other_currency) parts.push(t.other_currency + (t.other_currency === 1 ? " transaction in another currency is" : " transactions in other currencies are") + " left out of these totals.");
          return parts.join(" ");
        },

        // ---- selecting and changing many -------------------------------------------------
        isSel(id) { return this.sel.includes(id); },
        toggleSel(t) {
          if (t.locked) return;
          this.sel = this.isSel(t.id) ? this.sel.filter((x) => x !== t.id) : this.sel.concat(t.id);
          this.bulkMsg = "";
        },
        get selectable() { return this.tx.filter((t) => !t.locked); },
        get allSel() { return this.selectable.length > 0 && this.selectable.every((t) => this.isSel(t.id)); },
        toggleAll() { this.sel = this.allSel ? [] : this.selectable.map((t) => t.id); this.bulkMsg = ""; },
        async bulk(action) {
          const body = { ids: this.sel, action };
          if (action === "categorize") body.category_id = this.bulkCat === "none" ? null : +this.bulkCat;
          if (action === "add_tag" || action === "remove_tag") {
            body.tag = this.bulkTag.trim();
            if (!body.tag) { this.bulkMsg = "Type a tag first."; return; }
          }
          if (action === "categorize" && !this.bulkCat) { this.bulkMsg = "Pick a category first."; return; }
          if (action === "delete" && !confirm(`Delete ${this.sel.length} transaction${this.sel.length === 1 ? "" : "s"}? This can't be undone.`)) return;
          this.busy = true; this.bulkMsg = "";
          try {
            const r = await api("/api/book/transactions/bulk", "POST", body);
            const what = { categorize: "updated", add_tag: "tagged", remove_tag: "untagged", delete: "deleted" }[action];
            this.say(`${r.changed} ${what}` + (r.skipped_locked ? `, ${r.skipped_locked} locked and left as they were` : ""));
            this.bulkTag = "";
            await Promise.all([this.loadTx(), this.loadCats(), action === "delete" ? this.loadAccounts() : null]);
          } catch (e) { this.bulkMsg = e.message; }
          this.busy = false;
        },

        // ---- adding and editing a transaction ------------------------------------------------
        blankTx(keep = null) {  // keep: the form just saved, when adding several in a row (same account and day)
          const first = (this.a ? this.a.accounts : []).find((x) => !x.closed && !x.locked);
          return { id: null, mode: "out", date: keep ? keep.date : this.today, account_id: keep ? keep.account_id : (this.oneAccount || (first ? String(first.id) : "")),
                   to_account_id: "", payee: "", amount: "", to_amount: "", category_id: "", tags: [], memo: "", pending: false, keepType: false, paired: false };
        },
        startAdd() {
          this.form = this.blankTx(); this.formErr = ""; this.suggest = null; this.payeeList = []; this.formOpen = false; this.addOpen = true;
          this.focusPayee();
        },
        focusPayee() { this.$nextTick(() => { const el = this.$refs.payee; if (el && el.offsetParent) el.focus({ preventScroll: true }); }); },
        openRow(t) {
          if (t.locked) { this.lockedErr = ""; this.locked = { ...t, noteText: t.note || "", tagList: (t.own_tags || t.tags).slice() }; return; }
          this.formErr = ""; this.suggest = null; this.payeeList = [];
          const transfer = t.type === "transfer";
          this.form = { id: t.id, mode: transfer ? "transfer" : t.amount > 0 ? "in" : "out", date: t.date,
                        // A transfer is always edited from the account the money left.
                        account_id: String(transfer && t.amount > 0 && t.transfer_account_id ? t.transfer_account_id : t.account_id),
                        to_account_id: transfer && t.transfer_account_id ? String(t.amount > 0 ? t.account_id : t.transfer_account_id) : "",
                        payee: /^Transfer (to|from) /.test(t.payee) && transfer ? "" : t.payee, amount: String(Math.abs(t.amount)), to_amount: "",
                        category_id: t.category_id ? String(t.category_id) : "", tags: t.tags.slice(), memo: t.memo || "", pending: t.pending,
                        keepType: t.type === "trade", paired: !!t.transfer_pair_id, incoming: transfer && t.amount > 0 && !!t.transfer_account_id,
                        single: transfer && !t.transfer_account_id, sign: t.amount > 0 ? 1 : -1 };
          this.addOpen = false; this.formOpen = true;
        },
        closeForm() {
          if (this.addOpen && this.$refs.addTx) this.$refs.addTx.focus({ preventScroll: true });  // not left inside a hidden form
          this.addOpen = false; this.formOpen = false; this.form = this.blankTx(); this.formErr = ""; this.payeeOpen = false;
          this.suggest = null; this.payeeList = [];
        },
        setMode(m) {
          if (this.form.paired && m !== "transfer") { this.formErr = "This is one side of a transfer. Delete it to record something else."; return; }
          this.form.mode = m; this.formErr = "";
        },
        get twoCurrencies() {
          const f = this.form;
          return !!f && f.mode === "transfer" && !!f.to_account_id && this.acctCur(f.account_id) !== this.acctCur(f.to_account_id);
        },
        async payeeTyped() {
          const q = this.form.payee.trim(), seq = ++this.payeeSeq;
          if (!q) { this.payeeList = []; this.suggest = null; this.payeeOpen = false; return; }
          try {
            const r = await api("/api/book/payees?q=" + encodeURIComponent(q));
            if (seq !== this.payeeSeq) return;
            this.payeeList = r.payees.filter((p) => p.payee.toLowerCase() !== q.toLowerCase());
            this.payeeOpen = this.payeeList.length > 0;
            this.suggest = r.suggestion && String(r.suggestion.category_id) !== String(this.form.category_id) ? r.suggestion : null;
          } catch (_) { /* suggestions are a nicety */ }
        },
        pickPayee(p) {
          this.form.payee = p.payee; this.payeeOpen = false; this.payeeList = [];
          if (p.category_id && !this.form.category_id) { this.form.category_id = String(p.category_id); this.suggest = null; }
          else this.payeeTyped();
        },
        useSuggestion() { this.form.category_id = String(this.suggest.category_id); this.suggest = null; },
        async saveTx(another = false) {  // another: keep the add form open for the next one
          const f = this.form, amt = num(f.amount);
          this.syncFormAccount();
          if (!f.account_id) {
            this.formErr = this.writable.length ? "Choose an account."
              : "Add an account of your own first (Accounts tab). Accounts from Copilot or a linked workbook are read-only here.";
            return;
          }
          if (amt == null || amt === 0) { this.formErr = "Enter the amount as a number, like 42.50."; return; }
          const body = { date: f.date || this.today, payee: f.payee, memo: f.memo, category_id: f.category_id ? +f.category_id : null, pending: f.pending,
                         tags: f.tags.slice() };
          if (f.mode === "transfer") {
            body.type = "transfer";
            body.account_id = +f.account_id;
            body.amount = -Math.abs(amt);
            if (f.to_account_id) {
              if (f.to_account_id === f.account_id) { this.formErr = "Pick two different accounts for a transfer."; return; }
              body.transfer_account_id = +f.to_account_id;
              if (this.twoCurrencies && num(f.to_amount) != null) body.to_amount = Math.abs(num(f.to_amount));
            } else if (f.single) body.amount = f.sign * Math.abs(amt);
          } else {
            body.account_id = +f.account_id;
            body.amount = f.mode === "in" ? Math.abs(amt) : -Math.abs(amt);
            if (!f.keepType) body.type = null;  // let the app work it out from the category and the sign
          }
          // An existing transfer is saved through the side the money left, so both sides stay in step.
          let id = f.id;
          if (f.id && f.incoming) { const row = this.tx.find((t) => t.id === f.id); if (row && row.transfer_pair_id) id = row.transfer_pair_id; }
          this.busy = true; this.formErr = "";
          try {
            if (id) await api("/api/book/transactions/" + id, "PUT", body);
            else await api("/api/book/transactions", "POST", body);
            const was = f.id;
            if (was || !another) this.closeForm();
            else { this.form = this.blankTx(f); this.suggest = null; this.payeeList = []; this.payeeOpen = false; }
            this.say(was ? "Transaction saved" : "Transaction added");
            await Promise.all([this.loadTx(), this.loadAccounts(), this.loadCats()]);
            if (!was && another) this.focusPayee();
          } catch (e) { this.formErr = e.message; }
          this.busy = false;
        },
        // ---- splitting a transaction over several categories ----------------------------------
        // The last line is always "the rest": the total minus the other lines, so together they make exactly 100%.
        openSplit(t) {
          if (!t || !t.can_split) return;
          const total = Math.abs(t.amount);
          const lines = t.split && t.split.length
            ? t.split.map((x) => ({ category_id: x.category_id ? String(x.category_id) : "", amount: String(Math.abs(x.amount)), memo: x.memo || "" }))
            : [{ category_id: t.category_id ? String(t.category_id) : "", amount: "", memo: "" }, { category_id: "", amount: "", memo: "" }];
          this.formOpen = false; this.locked = null;
          this.split = { tx: t, total, lines, err: "", had: !!(t.split && t.split.length) };
          this.$nextTick(() => { const el = document.querySelector(".ac-split-amt"); if (el) el.focus(); });
        },
        splitAmt(i) {
          const sp = this.split;
          if (!sp) return 0;
          if (i < sp.lines.length - 1) return num(sp.lines[i].amount) || 0;
          const others = sp.lines.slice(0, -1).reduce((a, l) => a + Math.abs(num(l.amount) || 0), 0);
          return Math.round((sp.total - others) * 100) / 100;
        },
        splitPct(i) {
          const sp = this.split;
          if (!sp || !sp.total) return "";
          const p = (this.splitAmt(i) / sp.total) * 100;
          return (Math.abs(p) >= 10 || p === 0 ? Math.round(p) : p.toFixed(1)) + "%";
        },
        get splitOver() { return !!this.split && this.splitAmt(this.split.lines.length - 1) < 0.005; },
        addSplitLine() {
          const sp = this.split;
          if (!sp || sp.lines.length >= 30) return;
          sp.lines.splice(sp.lines.length - 1, 0, { category_id: "", amount: "", memo: "" });
          this.$nextTick(() => { const els = document.querySelectorAll(".ac-split-amt"); if (els.length) els[sp.lines.length - 2].focus(); });
        },
        removeSplitLine(i) {
          const sp = this.split;
          if (!sp || sp.lines.length <= 2) return;
          sp.lines.splice(i, 1);
        },
        async saveSplit() {
          const sp = this.split;
          if (!sp) return;
          const lines = sp.lines.map((l, i) => ({ category_id: l.category_id ? +l.category_id : null, amount: Math.abs(this.splitAmt(i)), memo: l.memo }));
          if (lines.slice(0, -1).some((l) => !(l.amount > 0))) { sp.err = "Give every line except the last an amount above zero."; return; }
          if (this.splitOver) { sp.err = "The lines already make up the whole amount, so the last line would be empty or below zero. Lower one of them, or remove a line."; return; }
          this.busy = true; sp.err = "";
          try {
            await api("/api/book/transactions/" + sp.tx.id + "/split", "PUT", { lines });
            this.split = null;
            this.say("Split saved");
            await Promise.all([this.loadTx(), this.loadCats()]);
          } catch (e) { sp.err = e.message; }
          this.busy = false;
        },
        async unsplit() {
          const sp = this.split;
          if (!sp) return;
          this.busy = true; sp.err = "";
          try {
            await api("/api/book/transactions/" + sp.tx.id + "/split", "DELETE");
            this.split = null;
            this.say("Split removed: it's one category again");
            await Promise.all([this.loadTx(), this.loadCats()]);
          } catch (e) { sp.err = e.message; }
          this.busy = false;
        },
        txRow(id) { return this.tx.find((t) => t.id === id) || null; },

        async deleteTx() {
          const f = this.form;
          if (!f.id || !confirm(f.paired ? "Delete this transfer? Both sides are removed." : "Delete this transaction?")) return;
          this.busy = true;
          try {
            await api("/api/book/transactions/" + f.id, "DELETE");
            this.closeForm();
            this.say("Transaction deleted");
            await Promise.all([this.loadTx(), this.loadAccounts()]);
          } catch (e) { this.formErr = e.message; }
          this.busy = false;
        },
        // ---- Excel: template, one-time import, linked workbook, export -----------------
        async openExcel(mode = "") {
          this.xl = { mode, busy: false, err: "", drag: false, file: null, report: null, imports: [], link: null, path: "", test: null, unlinking: false,
                      wiz: null, saved: [], matches: [] };   // wiz: the import wizard for a file in another layout (import-wizard.js); saved: saved mappings
          await this.xlLoad();
          if (this.xl && !mode && this.xl.link && this.xl.link.linked) this.xl.mode = "link";
        },
        closeExcel() {
          if (this.xl && this.xl.wiz) this.wzCancel();   // the uploaded file is forgotten
          this.xl = null;
          if (location.hash.startsWith("#excel")) history.replaceState(null, "", "#" + this.tab);
        },
        async xlLoad() {
          try {
            const [imports, link] = await Promise.all([api("/api/book/imports"), api("/api/book/workbook/link")]);
            this.xlLinked = !!link.linked;
            if (this.xl) { this.xl.imports = imports.imports; this.xl.link = link; }
          } catch (e) { if (this.xl) this.xl.err = e.message; }
          this.wzLoadSaved(); this.wzLoadMatches();
        },
        xlPick(mode) { this.xl.mode = this.xl.mode === mode ? "" : mode; this.xl.err = ""; },
        async xlSend(path, file) {
          const r = await fetch(`${path}?name=${encodeURIComponent(file.name)}`, { method: "POST", headers: { ...H, "Content-Type": "application/octet-stream" }, body: file });
          const d = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : r.status === 413 ? "This file is too big to read." : `Request failed (${r.status})`);
          return d;
        },
        async xlImport() {
          if (!this.xl.file || this.xl.busy) return;
          this.xl.busy = true; this.xl.err = "";
          try {
            const r = await this.xlSend("/api/book/workbook/import", this.xl.file);
            this.xl.report = null; this.xl.file = null;
            this.say(r.batch_id ? `Imported: ${this.xlSummary(r)}` : "Nothing new in that file");
            await this.xlRefresh();
          } catch (e) { this.xl.err = e.message; }
          if (this.xl) this.xl.busy = false;
        },
        xlUndoAsk(b) {
          return confirm(`Undo the import of ${b.file_name || "this file"}? This removes the ${this.xlCount(b.new || 0, "row")} it added`
            + `${b.changed ? " and puts back the values it changed" : ""}. Rows you edited since are kept.`);
        },
        async xlUndo(b) {
          if (!this.xlUndoAsk(b)) return;
          this.xl.busy = true; this.xl.err = "";
          try {
            const r = await api(`/api/book/imports/${b.id}/undo`, "POST");
            this.say(r.message);
            await this.xlRefresh();
          } catch (e) { this.xl.err = e.message; }
          if (this.xl) this.xl.busy = false;
        },
        async xlTest() {
          this.xl.busy = true; this.xl.err = ""; this.xl.test = null;
          try { this.xl.test = await api("/api/book/workbook/test", "POST", { path: this.xl.path }); this.xl.path = this.xl.test.path; }
          catch (e) { this.xl.err = e.message; }
          this.xl.busy = false;
        },
        async xlLink() {
          if (!this.xl.path.trim() || this.xl.busy) return;
          this.xl.busy = true; this.xl.err = "";
          try {
            const r = await api("/api/book/workbook/link", "PUT", { path: this.xl.path });
            this.xl.test = null;
            this.say("Workbook linked: " + this.xlSummary(r.report));
            await this.xlRefresh();
          } catch (e) { this.xl.err = e.message; }
          if (this.xl) this.xl.busy = false;
        },
        async xlSync() {
          this.xl.busy = true; this.xl.err = "";
          try {
            const r = await api("/api/book/workbook/sync", "POST");
            this.say(r.report.nothing_to_do ? "The workbook was read: nothing has changed" : "Workbook read: " + this.xlSummary(r.report));
          } catch (e) { this.xl.err = e.message; }
          await this.xlRefresh();
          if (this.xl) this.xl.busy = false;
        },
        async xlUnlink(rows) {
          this.xl.busy = true; this.xl.err = "";
          try {
            await api(`/api/book/workbook/link?rows=${rows}`, "DELETE");
            this.xl.unlinking = false; this.xl.path = "";
            this.say(rows === "keep" ? "Unlinked. The rows are yours to change now." : "Unlinked, and its rows removed");
            await this.xlRefresh();
          } catch (e) { this.xl.err = e.message; }
          if (this.xl) this.xl.busy = false;
        },
        async xlRefresh() {
          this.sel = [];
          await Promise.all([this.xlLoad(), this.loadAccounts(), this.loadCats(), this.txLoaded ? this.loadTx() : null]);
        },
        xlCount(n, one, many) { return `${n} ${n === 1 ? one : many || one + "s"}`; },
        xlSummary(r) {
          const t = r.totals, parts = [];
          if (t.new) parts.push(`${t.new} new`);
          if (t.changed) parts.push(`${t.changed} changed`);
          if (t.removed) parts.push(`${t.removed} removed`);
          if (t.unchanged) parts.push(`${t.unchanged} already here`);
          if (t.skipped) parts.push(`${t.skipped} skipped`);
          return parts.length ? parts.join(" · ") : "No rows found";
        },
        xlProblemsTitle(r) {
          const n = r.problem_count, e = r.errors == null ? null : r.errors;
          if (e == null) return this.xlCount(n, "thing") + " to look at";
          if (e && n - e) return `${this.xlCount(e, "row or cell", "rows or cells")} left out, ${this.xlCount(n - e, "note")}`;
          return e ? `${this.xlCount(e, "row or cell", "rows or cells")} left out` : `${this.xlCount(n, "note")} (everything was read)`;
        },
        xlWhere(p) { return [p.sheet, p.row ? "row " + p.row : "", p.column || ""].filter(Boolean).join(" · "); },
        when(iso) {
          if (!iso) return "";
          const d = new Date(iso);
          return Number.isNaN(d.getTime()) ? "" : d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
        },
        xlBatchLine(b) {
          const n = b.new + b.changed;
          return `${this.when(b.created_at)} · ${this.xlCount(n, "row")} ${b.changed && !b.new ? "changed" : "added"}${b.undone ? " · undone" : ""}`;
        },
        xlLinkLine(l) {
          const parts = [];
          parts.push(l.last_read ? "Last read " + this.when(l.last_read) : "Not read yet");
          parts.push(this.xlCount(l.rows.accounts, "account"), this.xlCount(l.rows.transactions, "transaction"));
          if (l.found && l.modified) parts.push("file saved " + this.when(l.modified));
          return parts.join(" · ");
        },
        async saveNote() {
          const l = this.locked;
          this.busy = true; this.lockedErr = "";
          try {
            await api(`/api/book/transactions/${l.id}/note`, "PUT", { note: l.noteText, tags: l.tagList.slice() });
            this.locked = null;
            this.say("Note saved");
            await Promise.all([this.loadTx(), this.loadCats()]);
          } catch (e) { this.lockedErr = e.message; }
          this.busy = false;
        },
        // The import wizard (any spreadsheet, through a mapping): xlFile and the wz... methods.
        ...window.ColdbookImportWizard(api, H),
        // The category and tag pickers, and the pills (pickers.js, pills.js).
        ...window.ColdbookPickers(api),
        // A loan's details and payoff analysis in its panel (loan.js).
        ...window.ColdbookLoan(api),
        // The Metals tab: the precious metals inventory (assets.js, shared with Settings → Precious metals),
        // with the few helpers it expects from the dashboard.
        ...(window.AssetsMixin ? window.AssetsMixin() : {}),
        getJSON(url) { return api(url); },
        send(method, url, body) { return api(url, method, body === undefined ? undefined : body); },
        notify(msg) { this.say(msg); },
        usd(v, d = 2) { return this.cash(v, HOME, d); },
        usdCents(x) { return this.discreet || x == null ? "" : this.cash(x).slice(-3); },
        loadNetworth() {},  // no net worth card on this page
        loadAssets() { return this.loadMetals(); },  // after a location change: only the metals live here
        relTime(iso) {
          if (!iso) return "";
          const s = (new Date(iso) - Date.now()) / 1000, a = Math.abs(s);
          const rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
          if (a < 45) return "just now";
          if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
          if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
          return rtf.format(Math.round(s / 86400), "day");
        },
        // Print the count sheet with location names: the names are asked for (password or passkey) first.
        async printNamed() {
          if (!this.locNames) await this.revealLocations();
          if (!this.locNames) return;
          if (!window.open("/metals/print?names=1", "_blank", "noopener")) this.say("Your browser blocked the new tab: click Print with location names again");
        },
      };
    });
  });
})();
