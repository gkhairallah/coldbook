/* Loan details and the payoff analysis in an account's panel on the Accounts page (templates/_loan.html). The numbers
   come from the server (app/services/loans.py, /api/book/accounts/<id>/loan); this file formats and draws them. */
(() => {
  const DAY = 864e5;
  const ms = (iso) => Date.parse(iso + "T00:00:00Z");
  const mFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "long", timeZone: "UTC" });
  const mShort = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "short", timeZone: "UTC" });
  const num = (v) => {
    const n = parseFloat(String(v == null ? "" : v).replace(/[,$%\s]/g, ""));
    return Number.isFinite(n) ? n : null;
  };
  const str = (v) => (v == null || v === 0 ? "" : String(v));

  window.ColdbookLoan = (api) => ({
    ln: null, lx: null, lnErr: "", lnForm: null, lnOld: null, lnBill: null, lnBusy: false, lnSeq: 0,
    lnW: 0, lnHover: null,                      // {chart, x, rows}: what the pointer is on
    lnTry: { extra: "", once: "", res: null, err: "" },

    async loadLoan(acct) {
      const seq = ++this.lnSeq;
      this.lnErr = ""; this.lnForm = null; this.lnOld = null; this.lnBill = null; this.lnHover = null;
      if (!acct || acct.category !== "loan") { this.setLoan(null); return; }
      try {
        const r = await api(`/api/book/accounts/${acct.id}/loan`);
        if (seq === this.lnSeq) this.setLoan(r);
      } catch (e) { if (seq === this.lnSeq) { this.setLoan(null); this.lnErr = e.message; } }
    },
    setLoan(r) {
      this.lx = r && r.analysis;  // before `ln`, which shows the section
      this.ln = r;
      this.lnTry = { extra: r && r.terms ? str(r.terms.extra) : "", once: "", res: null, err: "" };
    },
    lnPath(rest = "") { return `/api/book/accounts/${this.det.id}/loan${rest}`; },

    // ---- the form -------------------------------------------------------------
    editLoan() {
      const t = this.ln.terms, g = this.ln.suggest || {};
      this.lnErr = "";
      const yrs = t && t.term_months ? t.term_months / 12 : null;
      this.lnForm = t
        ? { rate: String(t.rate_pct), payment: str(t.payment), extra: str(t.extra), escrow: str(t.escrow), original: str(t.original),
            first: t.first_payment || "", years: yrs == null ? "" : String(Math.round(yrs * 100) / 100), property_id: t.property_id ? String(t.property_id) : "",
            compounding: t.compounding, payee: t.payee || "" }
        : { rate: "", payment: "", extra: "", escrow: "", original: "", first: "", years: "", property_id: g.property_id ? String(g.property_id) : "",
            compounding: g.compounding || "monthly", payee: g.payee || "" };
    },
    async saveLoan() {
      const f = this.lnForm, rate = num(f.rate), yrs = num(f.years);
      if (rate == null) { this.lnErr = "Enter the yearly interest rate, like 6.25."; return; }
      const body = { rate_pct: rate, payment: num(f.payment), extra: num(f.extra), escrow: num(f.escrow), original: num(f.original),
                     first_payment: f.first || null, term_months: yrs == null ? null : Math.round(yrs * 12),
                     property_id: f.property_id ? +f.property_id : null, compounding: f.compounding, payee: f.payee.trim() || null };
      this.lnBusy = true; this.lnErr = "";
      try {
        this.setLoan(await api(this.lnPath(), "PUT", body));
        this.lnForm = null;
        this.say("Loan details saved");
        this.loadAccounts();
      } catch (e) { this.lnErr = e.message; }
      this.lnBusy = false;
    },
    async removeLoan() {
      try { this.setLoan(await api(this.lnPath(), "DELETE")); this.lnForm = null; this.say("Loan details removed"); this.loadAccounts(); }
      catch (e) { this.lnErr = e.message; }
    },
    async saveOldBalance() {
      const bal = num(this.lnOld.balance);
      if (bal == null || !this.lnOld.date) { this.lnErr = "Enter the balance and its date."; return; }
      try { const r = await api(this.lnPath("/balances"), "POST", { balance: bal, date: this.lnOld.date }); this.setLoan(r); this.lnErr = ""; this.lnOld = { balance: "", date: "" }; }
      catch (e) { this.lnErr = e.message; }
    },
    async removeOldBalance(b) {
      try { this.setLoan(await api(this.lnPath("/balances/" + b.id), "DELETE")); } catch (e) { this.lnErr = e.message; }
    },
    newBill() { this.lnErr = ""; this.lnBill = { year: String(this.lx.home.costs.this_year), amount: "", assessed: "" }; },
    async saveBill() {
      const b = this.lnBill, year = parseInt(b.year, 10), amount = num(b.amount);
      if (!year || !amount) { this.lnErr = "Enter the year and the tax for that year."; return; }
      if (await this.homeCall("/taxes", "POST", { year, amount, assessed: num(b.assessed) || null })) this.lnBill = { year: String(year - 1), amount: "", assessed: "" };
    },
    removeBill(y) { return this.homeCall("/taxes/" + y.year, "DELETE"); },
    async homeCall(rest, method, body) {  // a change to the home, then the analysis again
      this.lnErr = "";
      try {
        await api(`/api/properties/${this.lx.home.id}${rest}`, method, body);
        this.setLoan(await api(this.lnPath()));
        return true;
      } catch (e) { this.lnErr = e.message; return false; }
    },
    async tryPayment() {
      const w = this.lnTry, extra = num(w.extra) || 0, once = num(w.once) || 0;
      if (extra < 0 || once < 0) { w.err = "Enter amounts above zero."; return; }
      try { const r = await api(this.lnPath(`/what-if?extra=${extra}&once=${once}`)); w.res = r.result; w.err = r.result ? "" : "That doesn't cover the interest."; }
      catch (e) { w.err = e.message; }
    },

    // ---- words ----------------------------------------------------------------
    lnMonth(iso) { return iso ? mFmt.format(new Date(ms(iso))) : "—"; },
    lnSpan(n) {
      const y = Math.floor(n / 12), m = n % 12, out = [];
      if (y) out.push(y + (y === 1 ? " year" : " years"));
      if (m || !y) out.push(m + (m === 1 ? " month" : " months"));
      return out.join(" ");
    },
    lnMoney(x, d = 0) { return this.cash(x, this.det.currency, d); },
    lnPlanText() {
      const p = this.lx.plan;
      if (!p) return "";
      const by = p.ahead_by, near = by == null || Math.abs(by) < 1;
      const bal = near ? "Your balance is right on the original schedule" : `You owe ${this.lnMoney(Math.abs(by))} ${by > 0 ? "less" : "more"} than the original schedule`;
      const m = p.months_early;
      if (m == null) return bal + ".";
      if (!m) return bal + ", and the loan ends on time.";
      return `${bal}, and the loan ends ${this.lnSpan(Math.abs(m))} ${m > 0 ? "earlier" : "later"} than planned.`;
    },
    lnNotes() {
      const x = this.lx, out = [];
      if (!x) return out;
      if (x.stale) out.push(`The balance hasn't changed since ${this.date(x.changed_on)}. ${this.det.locked ? "Update it in " + this.det.source_label : "Update it"} to keep this current.`);
      const p = x.payments;
      if (p && x.month && Math.abs(p.usual - x.month.total) > 1) out.push(`Your usual payment among your transactions is ${this.lnMoney(p.usual, 2)}, but these details add up to ${this.lnMoney(x.month.total, 2)} a month. Check the payment, the extra and the taxes and insurance.`);
      if (x.plan && x.plan.months_early != null && x.plan.months_early < -1) out.push("With this rate and payment the loan outlasts its term. If it was refinanced or changed, enter the loan as it is now.");
      return out;
    },
    lnTryText() {
      const r = this.lnTry.res;
      if (!r) return "";
      const end = r.payoff ? "Paid off in " + this.lnMonth(r.payoff) : "Paid off right away";
      if (r.months_saved == null) return end + ".";
      if (!r.months_saved && Math.abs(r.interest_saved) < 1) return end + ", the same as today.";
      const more = r.interest_saved >= 0;
      return `${end}, ${r.months_saved ? this.lnSpan(Math.abs(r.months_saved)) + (more ? " sooner" : " later") : "about the same month"} than now, with ${this.lnMoney(Math.abs(r.interest_saved))} ${more ? "less" : "more"} in interest.`;
    },
    lnParts() {  // the monthly payment, in the order of the bar
      const m = this.lx && this.lx.month;
      if (!m) return [];
      // A payment smaller than the interest pays no principal at all.
      const pri = Math.max(0, m.principal);
      return [["interest", "Interest", m.interest], ["principal", "Principal", pri], ["extra", "Extra to principal", m.extra], ["escrow", "Taxes and insurance", m.escrow]]
        .filter((p) => p[2] > 0).map(([id, label, v]) => ({ id, label, v }));
    },
    lnFrom() {
      const f = this.lx.home && this.lx.home.from;
      return f ? [["Down payment", f.down], ["Paid off the loan", f.paid], [f.market < 0 ? "Fall in the home's value" : "Rise in the home's value", f.market]] : [];
    },

    lnTaxFrom() {
      const c = this.lx.home.costs;
      return { payments: "from your payments over a year", record: `${c.tax_of} bill, public record`, yours: `${c.tax_of} bill` }[c.tax_from] || "";
    },
    lnCosts() {  // what the home costs a month, in the order of the bar
      const c = this.lx && this.lx.home && this.lx.home.costs, t = this.ln.terms;
      if (!c || !c.now) return [];
      const ins = c.insurance_typed != null ? "" : c.insurance_year ? "from your payments over a year" : "the rest of what your loan payment collects";
      const words = {
        interest: ["Loan interest", "in your next payment"], tax: ["Property tax", c.tax_year ? this.lnTaxFrom() : "the rest of what your loan payment collects"],
        insurance: ["Home insurance", ins], escrow: ["Tax and insurance", "collected with your loan payment"], hoa: ["HOA dues", ""],
      };
      return c.now.parts.map((p) => ({ id: p.id, v: p.amount, label: words[p.id][0], from: words[p.id][1] }));
    },
    lnTaxText() {
      const c = this.lx && this.lx.home && this.lx.home.costs;
      if (!c) return "";
      if (!c.tax_year) return "No property tax found yet. Add a bill, or in Settings enter a word from the payee of your tax payments.";
      const out = [`Property tax is ${this.lnMoney(c.tax_year)} a year` + (c.now && c.now.tax_pct ? `, ${c.now.tax_pct}% of what the home is worth today.` : ".")];
      const v = c.years.find((y) => y.assessed), p = c.tax_payments;
      if (v) out.push(`It was assessed at ${this.lnMoney(v.assessed)} for ${v.label}.`);
      if (p) out.push(`Found ${p.count} ${p.count === 1 ? "payment" : "payments"} to ${p.payees.join(", ")}, the last on ${this.date(p.last.date)}.`);
      return out.join(" ");
    },
    lnOverpaid() {  // more than the bill: usually a second bill the record doesn't list
      const c = this.lx && this.lx.home && this.lx.home.costs, y = c && c.years.filter((r) => r.bill && r.paid > r.bill * 1.05).map((r) => r.label);
      return y && y.length ? `You paid more than the bill for ${y.join(", ")}. After a purchase or building work the county often sends a supplemental bill, which the public record may not list.` : "";
    },
    lnOwned() {
      const o = this.lx.home && this.lx.home.owned;
      return o ? [[o.market < 0 ? "Fall in the home's value" : "Rise in the home's value", o.market], ["Interest, estimated", -o.interest], ["Property tax", -o.tax],
        [o.net < 0 ? "Cost so far" : "Gain so far", o.net, true]] : [];
    },
    lnOwnedText() {
      const o = this.lx.home && this.lx.home.owned;
      if (!o) return "";
      return "Insurance, repairs and what you saved in rent aren't counted." + (o.missing.length ? ` No property tax is known for ${o.missing.join(", ")}, so the real tax is higher.` : "");
    },

    // ---- charts ---------------------------------------------------------------
    // Two charts share this: "pay" (the balance, behind and ahead) and "home" (the home's value against the loan).
    // First series = the one the pointer follows.
    lnSeries(kind) {
      const x = this.lx, pts = (rows, k = "balance") => rows.map((r) => ({ t: ms(r.date), v: r[k] }));
      if (!x) return [];
      if (kind === "home") {
        const h = (x.home && x.home.history) || [];
        return [{ id: "home", label: "Home value", pts: pts(h, "home") }, { id: "loan", label: "Loan", pts: pts(h, "loan") }];
      }
      const out = [], past = pts(x.past || []), last = past[past.length - 1], join = (l) => (last ? [last] : []).concat(pts(l));
      out.push({ id: "past", label: "Owed so far", pts: past });
      if (x.ahead) out.push({ id: "ahead", label: "From here", pts: join(x.ahead.line) });
      if (x.plain) out.push({ id: "plain", label: "Without the extra", pts: join(x.plain.line) });
      if (x.plan) out.push({ id: "plan", label: "Original schedule", pts: [{ t: ms(x.points[0].date), v: x.points[0].balance }].concat(pts(x.plan.line)) });
      return out.filter((s) => s.pts.length);
    },
    lnScale(kind) {
      const all = this.lnSeries(kind).flatMap((s) => s.pts), W = this.lnW, H = kind === "home" ? 170 : 220;
      if (!all.length || !W) return null;
      const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t), t0 + DAY), top = Math.max(...all.map((p) => p.v), 1);
      const raw = top / 4.2, p10 = Math.pow(10, Math.floor(Math.log10(raw)));
      const step = [1, 2, 2.5, 5, 10].map((m) => m * p10).find((v) => v >= raw), hi = Math.max(top * 1.04, step);
      return { W, H, t0, t1, step, hi, x: (t) => ((t - t0) / (t1 - t0)) * W, y: (v) => H - 1 - (v / hi) * (H - 12) };
    },
    lnShort(v) {
      if (this.discreet) return "•••";
      return new Intl.NumberFormat("en-US", { style: "currency", currency: this.det.currency, notation: "compact", maximumFractionDigits: 1 }).format(v);
    },
    lnDraw(kind) {
      const c = this.lnScale(kind);
      if (!c) return "";
      let out = "";
      for (let v = 0; v <= c.hi; v += c.step) {
        const y = c.y(v).toFixed(1);
        out += `<line x1="0" x2="${c.W}" y1="${y}" y2="${y}" class="ln-grid"/>` + (v ? `<text x="2" y="${y - 5}" class="ln-gridtext">${this.lnShort(v)}</text>` : "");
      }
      const line = (pts) => "M" + pts.map((p) => `${c.x(p.t).toFixed(1)} ${c.y(p.v).toFixed(1)}`).join(" L");
      const series = this.lnSeries(kind), loan = kind === "home" ? series.find((s) => s.id === "loan") : null;
      if (loan && loan.pts.length > 1) {  // the space between the two lines is what you own
        const home = series[0].pts;
        out += `<path class="ln-equity" d="${line(home)} L${loan.pts.slice().reverse().map((p) => `${c.x(p.t).toFixed(1)} ${c.y(p.v).toFixed(1)}`).join(" L")} Z"/>`;
      }
      for (const s of series.slice().reverse()) if (s.pts.length > 1) out += `<path d="${line(s.pts)}" class="ln-line is-${s.id}"/>`;
      if (kind === "pay" && this.lx.points.length) {
        const p = this.lx.points[this.lx.points.length - 1];
        out += `<circle cx="${c.x(ms(p.date)).toFixed(1)}" cy="${c.y(p.balance).toFixed(1)}" r="4.5" class="ln-dot"/>`;
      }
      const h = this.lnHover;
      if (h && h.kind === kind) {
        out += `<line x1="${h.x}" x2="${h.x}" y1="0" y2="${c.H}" class="ln-cross"/>`;
        for (const r of h.rows) out += `<circle cx="${h.x}" cy="${c.y(r.v).toFixed(1)}" r="4" class="ln-dot is-${r.id}"/>`;
      }
      return out;
    },
    lnAxis(kind) {
      const c = this.lnScale(kind);
      return c ? [0, 0.5, 1].map((f) => mShort.format(new Date(c.t0 + (c.t1 - c.t0) * f))) : [];
    },
    lnMove(kind, e) {
      const c = this.lnScale(kind);
      if (!c) return;
      const x = Math.min(c.W, Math.max(0, e.clientX - e.currentTarget.getBoundingClientRect().left)), t = c.t0 + (x / c.W) * (c.t1 - c.t0);
      const rows = [];
      for (const s of this.lnSeries(kind)) {
        const p = s.pts, n = p.length;
        if (t < p[0].t || (t > p[n - 1].t && s.id === "past")) continue;
        const k = p.findIndex((q) => q.t >= t);
        let v = 0;  // after its last payment a loan is at zero
        if (k === 0) v = p[0].v;
        else if (k > 0) v = p[k - 1].v + ((p[k].v - p[k - 1].v) * (t - p[k - 1].t)) / (p[k].t - p[k - 1].t || 1);
        else if (kind === "home") v = p[n - 1].v;
        rows.push({ id: s.id, label: s.label, v });
      }
      this.lnHover = { kind, x: +x.toFixed(1), when: kind === "home" ? this.date(new Date(t).toISOString().slice(0, 10)) : mFmt.format(new Date(t)), rows };
    },
    lnTipX() {  // beside the pointer, always inside the chart (232 = .ln-tip's width)
      const h = this.lnHover, w = 232;
      return !h ? 0 : h.x > this.lnW / 2 ? Math.max(0, h.x - w - 10) : Math.max(0, Math.min(h.x + 10, this.lnW - w));
    },
    lnReadout(kind) { return this.lnHover && this.lnHover.kind === kind ? this.lnHover : null; },
  });
})();
