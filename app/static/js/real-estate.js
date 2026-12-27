/* Real estate page (Alpine.js): one property at a time, with its value, loan, equity and costs. Talks only to this local
   server: GET /api/real-estate for the list, /api/properties/... for changes to a home, and loan.js for its loan. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  const MASK = "•••••";
  const HOME = document.documentElement.dataset.cur || "USD";
  const CA = document.documentElement.dataset.region === "CA";
  const LAST = "coldbook:re-home";  // the property shown last
  const dFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const intFmt = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
  const fmts = {};
  const money = (cur, digits) => (fmts[cur + digits] ||= new Intl.NumberFormat(HOME === "CAD" ? "en-CA" : "en-US",
    { style: "currency", currency: cur || HOME, minimumFractionDigits: digits, maximumFractionDigits: digits }));

  async function api(path, method = "GET", body) {
    const init = { method, headers: body === undefined ? H : { ...H, "Content-Type": "application/json" } };
    if (body !== undefined) init.body = JSON.stringify(body);
    const r = await fetch(path, init);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
    return d;
  }
  // 0 is an answer here ("there is none"), empty isn't.
  const amountOrNull = (v) => {
    const s = String(v ?? "").replace(/[$,\s]/g, ""), n = parseFloat(s);
    return s && Number.isFinite(n) && n >= 0 ? n : null;
  };
  const amount = (v) => amountOrNull(v) || null;

  document.addEventListener("alpine:init", () => {
    Alpine.data("estate", () => ({
      ...window.ColdbookLoan(api),
      d: null, hid: null, error: "", loading: true, seq: 0,
      det: { id: null, currency: HOME },  // the loan's account, as loan.js expects it
      adding: null, addErr: "", busy: false, editing: false, confirmDel: false,
      bill: null, est: null, metros: [],
      discreet: localStorage.getItem("discreet") === "1", toast: "", toastTimer: null, about: null,
      today: new Date().toISOString().slice(0, 10),

      async init() {
        document.documentElement.classList.toggle("discreet", this.discreet);
        document.addEventListener("keydown", (e) => {
          const t = e.target;
          if (e.key === "Escape") this.closeEdit();
          else if (e.key.toLowerCase() === "d" && !e.metaKey && !e.ctrlKey && !e.altKey && !t.isContentEditable
                   && !["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName)) this.toggleDiscreet();
        });
        window.addEventListener("storage", (e) => {
          if (e.key === "discreet") { this.discreet = e.newValue === "1"; document.documentElement.classList.toggle("discreet", this.discreet); }
        });
        window.addEventListener("hashchange", () => { const id = +location.hash.slice(1); if (id && id !== this.hid) this.pickHome(id); });
        await this.load();
        const want = +location.hash.slice(1) || +localStorage.getItem(LAST);
        const first = this.homes.find((h) => h.id === want) || this.homes[0];
        if (first) await this.pickHome(first.id);
        this.loading = false;
        fetch("/api/about").then((r) => r.json()).then((a) => (this.about = a)).catch(() => {});
      },

      // ---- the properties and their loans -----------------------------------------
      get homes() { return (this.d && this.d.properties) || []; },
      get home() { return this.homes.find((h) => h.id === this.hid) || null; },
      get rentcast() { return (this.d && this.d.rentcast) || {}; },
      get loans() { return ((this.d && this.d.loans) || []).filter((l) => l.property_id === this.hid).sort((a, b) => b.balance - a.balance); },
      get freeLoans() { return ((this.d && this.d.loans) || []).filter((l) => !l.property_id); },
      async load() {
        try { this.d = await api("/api/real-estate"); this.error = ""; } catch (e) { this.error = e.message; }
      },
      async pickHome(id) {
        if (!this.homes.some((h) => h.id === +id)) return;
        this.closeEdit();
        this.hid = +id; this.bill = null; this.est = null; this.lnErr = "";
        localStorage.setItem(LAST, String(this.hid));
        history.replaceState(null, "", "#" + this.hid);
        await this.openLoan(this.loans[0] && this.loans[0].id);
      },
      async openLoan(id) {
        const seq = ++this.seq;
        if (!id) { this.lnSeq++; this.setLoan(null); this.lnForm = null; this.det = { id: null, currency: HOME }; return; }
        try {
          const det = await api("/api/book/accounts/" + id);
          if (seq !== this.seq) return;
          this.setLoan(null);
          this.det = det;
          await this.loadLoan(det);
        } catch (e) { if (seq === this.seq) this.lnErr = e.message; }
      },
      // A loan that isn't on a home yet: its details, with this home filled in.
      async linkLoan(id) {
        await this.openLoan(id);
        if (!this.ln) return;
        this.editLoan();
        this.lnForm.property_id = String(this.hid);
      },
      // The loan in `det` belongs to this home (not one whose form was opened to link it, then cancelled).
      get linked() { return !!this.ln && this.loans.some((l) => l.id === this.det.id); },
      // loan.js calls this after a loan's details are saved or removed: the loan may now be on another home.
      async loadAccounts() {
        await this.load();
        if (!this.loans.some((l) => l.id === this.det.id)) await this.openLoan(this.loans[0] && this.loans[0].id);
      },
      // A change to the home: the list again, and the loan's analysis, which is worked out against the home.
      async changeHome(rest, method, body, msg) {
        try {
          const r = await api(`/api/properties/${this.hid}${rest}`, method, body);
          await this.refresh();
          if (msg) this.say(msg);
          return r;
        } catch (e) { this.say(e.message); await this.load(); return null; }
      },
      async refresh() {
        await this.load();
        if (this.det.id && this.ln) { try { this.setLoan(await api(this.lnPath())); } catch (e) { this.lnErr = e.message; } }
      },

      // ---- changing a property ------------------------------------------------------
      async addProperty() {
        const label = this.adding.label.trim();
        if (!label) { this.addErr = "Give the property a name."; return; }
        this.busy = true; this.addErr = "";
        try {
          const h = await api("/api/properties", "POST", { label, address: this.adding.address.trim() || null });
          this.adding = null;
          await this.load();
          await this.pickHome(h.id);
          this.say("Property added");
          this.openEdit();
        } catch (e) { this.addErr = e.message; }
        this.busy = false;
      },
      openEdit() { this.editing = true; this.confirmDel = false; document.documentElement.style.overflow = "hidden"; },
      closeEdit() { this.editing = false; document.documentElement.style.overflow = ""; },
      edit(patch) { return this.changeHome("", "PATCH", patch, "Saved"); },
      editAmount(key, v) { return this.edit({ [key]: amount(v) }); },
      editCost(key, v) { return this.edit({ [key]: amountOrNull(v) }); },
      async removeHome() {
        if (!this.confirmDel) { this.confirmDel = true; setTimeout(() => (this.confirmDel = false), 4000); return; }
        try {
          await api("/api/properties/" + this.hid, "DELETE");
          this.closeEdit();
          const next = this.homes.find((h) => h.id !== this.hid);
          if (next) await this.pickHome(next.id);
          else this.hid = null;
          await this.load();
          if (!next) { history.replaceState(null, "", location.pathname); await this.openLoan(null); }
          this.say("Property removed");
        } catch (e) { this.say(e.message); }
      },
      async loadMetros() {
        if (this.metros.length) return;
        try { this.metros = (await api("/api/properties/metros")).metros; } catch (_) { /* the list stays empty */ }
      },

      // ---- estimates ------------------------------------------------------------------
      newEstimate() { this.est = { source: CA ? "Appraisal" : "Redfin", value: "" }; },
      async addEstimate() {
        const value = amount(this.est.value);
        if (!value) { this.say("Enter the estimate's value"); return; }
        if (await this.changeHome("/estimates", "POST", { source: this.est.source, value }, `${this.est.source} estimate added`)) this.est = null;
      },
      removeEstimate(e) { return this.changeHome("/estimates/" + e.id, "DELETE"); },
      setCounted(e) { return this.changeHome("/sources/" + e.key, "PUT", { counted: !e.counted }); },
      checkRentcast() { return this.changeHome("/rentcast", "POST", undefined, "RentCast checked"); },
      rcMismatch() {
        const h = this.home, x = h && h.rentcast_subject;
        return !!(x && h.sqft && x.sqft && !x.used_your_details && x.sqft < h.sqft * 0.85);
      },
      rcText() {
        const x = (this.home && this.home.rentcast_subject) || {};
        const parts = [x.beds && `${x.beds} bd`, x.baths && `${x.baths} ba`, x.sqft && `${intFmt.format(x.sqft)} sq ft`].filter(Boolean);
        const comps = x.comps ? ` against ${x.comps} nearby sales` + (x.comp_median_sqft ? ` (typical ${intFmt.format(x.comp_median_sqft)} sq ft)` : "") : "";
        return `RentCast valued it as ${parts.join(" · ") || "unknown size"}${x.used_your_details ? " (your details)" : " (public records)"}${comps}.`
          + (this.rcMismatch() ? " That's well below the size you entered, which explains a low estimate." : "");
      },
      estNote(e) {
        return [e.via && "via " + e.via, e.note, e.low && e.high && `${this.lnShort(e.low)} to ${this.lnShort(e.high)}`, e.as_of && this.relTime(e.as_of),
          !e.counted && "left out"].filter(Boolean).join(" · ");
      },

      // ---- what the home costs ----------------------------------------------------------
      // The loan's analysis knows the interest and what the payment collects; without a loan the home's own figures do.
      get lxHome() { const x = this.lx && this.lx.home; return x && x.id === this.hid ? x : null; },
      get costs() { return (this.lxHome && this.lxHome.costs) || (this.home && this.home.costs) || { years: [], now: null }; },
      newBill() { this.bill = { year: String(this.costs.this_year), amount: "", assessed: "" }; },
      async saveBill() {
        const b = this.bill, year = parseInt(b.year, 10), tax = amount(b.amount);
        if (!year || !tax) { this.say("Enter the year and the tax for that year"); return; }
        if (await this.changeHome("/taxes", "POST", { year, amount: tax, assessed: amount(b.assessed) }, "Tax bill saved")) this.bill = { year: String(year - 1), amount: "", assessed: "" };
      },
      removeBill(y) { return this.changeHome("/taxes/" + y.year, "DELETE"); },
      async checkRecord() {
        const r = await this.changeHome("/taxes/check", "POST");
        if (r) this.say(r.costs.error || "Tax record checked");
      },
      costRows() {  // in the order of the bar
        const c = this.costs, collected = "the rest of what your loan payment collects";
        if (!c || !c.now) return [];
        const tax = { payments: "from your payments over a year", record: `${c.tax_of} bill, public record`, yours: `${c.tax_of} bill` }[c.tax_from] || "";
        const words = {
          interest: ["Loan interest", "in your next payment"], tax: ["Property tax", c.tax_year ? tax : collected],
          insurance: ["Home insurance", c.insurance_typed != null ? "" : c.insurance_year ? "from your payments over a year" : collected],
          escrow: ["Tax and insurance", "collected with your loan payment"], hoa: ["HOA dues", ""],
        };
        return c.now.parts.map((p) => ({ id: p.id, v: p.amount, label: words[p.id][0], from: words[p.id][1] }));
      },
      taxText() {
        const c = this.costs;
        if (!c) return "";
        if (!c.tax_year) return "No property tax found yet. Add a bill, or open Edit property and enter a word from the payee of your tax payments.";
        const out = [`Property tax is ${this.lnMoney(c.tax_year)} a year` + (c.now && c.now.tax_pct ? `, ${c.now.tax_pct}% of what the home is worth today.` : ".")];
        const v = c.years.find((y) => y.assessed);
        if (v) out.push(`It was assessed at ${this.lnMoney(v.assessed)} for ${v.label}.`);
        return out.join(" ");
      },
      overpaid() {  // more than the bill: usually a second bill the record doesn't list
        const y = this.costs ? this.costs.years.filter((r) => r.bill && r.paid > r.bill * 1.05).map((r) => r.label) : [];
        return y.length ? `You paid more than the bill for ${y.join(", ")}. After a purchase or building work the county often sends a supplemental bill, which the public record may not list.` : "";
      },
      foundText(p, what) {
        if (!p) return `No ${what} payments found among your transactions.`;
        return `Found ${p.count} ${p.count === 1 ? "payment" : "payments"} to ${p.payees.join(", ")}, the last on ${this.date(p.last.date)}` + (p.year ? `: ${this.lnMoney(p.year)} over a year.` : ". None lately.")
          + (p.match_missed ? " Your words above match no payee, so these come from the usual ones." : "");
      },

      // ---- equity -------------------------------------------------------------------------
      equityFrom() {
        const f = this.lxHome && this.lxHome.from;
        return f ? [["Down payment", f.down], ["Paid off the loan", f.paid], [f.market < 0 ? "Fall in the home's value" : "Rise in the home's value", f.market]] : [];
      },
      owned() {
        const o = this.lxHome && this.lxHome.owned;
        return o ? [[o.market < 0 ? "Fall in the home's value" : "Rise in the home's value", o.market], ["Interest, estimated", -o.interest], ["Property tax", -o.tax],
          [o.net < 0 ? "Cost so far" : "Gain so far", o.net, true]] : [];
      },
      ownedText() {
        const o = this.lxHome && this.lxHome.owned;
        return o ? "Insurance, repairs and what you saved in rent aren't counted." + (o.missing.length ? ` No property tax is known for ${o.missing.join(", ")}, so the real tax is higher.` : "") : "";
      },
      // The space between the two lines is the equity, so the loan is drawn only when it is the only one on the home.
      lnHomeLine() {
        const x = this.lxHome;
        return x && !x.other_loans && x.history && x.history.length > 1 ? x.history : (this.home && this.home.history) || [];
      },

      // ---- small helpers, also used by loan.js ---------------------------------------------
      say(msg) { this.toast = msg; clearTimeout(this.toastTimer); this.toastTimer = setTimeout(() => (this.toast = ""), 3200); },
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
        return (x > 0 ? "+" : "") + money(cur, 0).format(x).replace("-", "−");
      },
      date(iso) { return iso ? dFmt.format(new Date(iso.slice(0, 10) + "T00:00:00Z")) : "—"; },
      relTime(iso) {
        if (!iso) return "";
        const s = (new Date(iso) - Date.now()) / 1000, a = Math.abs(s), rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
        if (a < 45) return "just now";
        if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
        if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
        return rtf.format(Math.round(s / 86400), "day");
      },
    }));
  });
})();
