/* Spending page (Alpine.js): where money came from and went, against an earlier period. Talks only to this
   local server. Shares the All / Mine / Entity view, Discreet view and theme with the dashboard through localStorage. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  const usd2 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const usd0 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 0, maximumFractionDigits: 0 });
  const dFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const dShort = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const dMon = new Intl.DateTimeFormat("en-US", { month: "short", timeZone: "UTC" });
  const dMonthYear = new Intl.DateTimeFormat("en-US", { month: "long", year: "numeric", timeZone: "UTC" });
  const MASK = "•••••";
  const QUICK = [
    { id: "this_week", short: "Week", title: "This week, Monday to today" },
    { id: "this_month", short: "Month", title: "This month so far" },
    { id: "this_quarter", short: "Quarter", title: "This quarter so far" },
    { id: "this_year", short: "Year", title: "This year so far" },
  ];
  const MORE = [
    { id: "last_30", label: "Last 30 days" }, { id: "last_90", label: "Last 90 days" }, { id: "last_365", label: "Last 365 days" },
    { id: "last_month", label: "Last month" }, { id: "last_quarter", label: "Last quarter" }, { id: "last_year", label: "Last year" },
  ];
  const PERIODS = QUICK.map((p) => p.id).concat(MORE.map((p) => p.id), "custom");
  const COMPARE = ["previous", "year_ago", "none"];
  const ms = (iso) => Date.parse(iso + "T00:00:00Z");
  const isDay = (v) => /^\d{4}-\d{2}-\d{2}$/.test(v || "");
  const cache = new Map();  // query -> response, so switching back is instant

  async function api(path) {
    const r = await fetch(path, { headers: H });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${r.status})`);
    return body;
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("spend", () => (window.ColdbookBudgets || ((o) => o))(spend()));
  });

  function spend() {
    {
      let ents = [];
      try { ents = JSON.parse(localStorage.getItem("viewEntities") || "[]"); } catch (_) {}
      const q = new URLSearchParams(location.search);
      const pick = (name, store, allowed, fallback) => {
        const v = (q.get(name) || localStorage.getItem(store) || fallback).toLowerCase();
        return allowed.includes(v) ? v : fallback;
      };
      let period = pick("period", "spendPeriod", PERIODS, "this_month");
      const from = isDay(q.get("start")) ? q.get("start") : "", to = isDay(q.get("end")) ? q.get("end") : "";
      if (period === "custom" && !(from && to)) period = "this_month";
      return {
        QUICK, MORE,
        view: ["mine", "entity"].includes(localStorage.getItem("view")) ? localStorage.getItem("view") : "all",
        entSel: Array.isArray(ents) ? ents : [], entMenu: false, entities: [{ id: "me", name: "Personal" }],
        period, compare: pick("compare", "spendCompare", COMPARE, "previous"),
        from, to,
        // Filters: several of each. Category "0" = no category; a top-level category takes in its subcategories.
        accounts: q.getAll("account").filter((v) => /^\d+$/.test(v)),
        cats: q.getAll("category").filter((v) => /^\d+$/.test(v)),
        tags: q.getAll("tag").filter(Boolean),
        opts: { accounts: [], tags: [], categories: [] },
        fMenu: "", fq: "",
        perMenu: false, expMenu: false,
        r: null, loading: true, error: "", seq: 0,
        discreet: localStorage.getItem("discreet") === "1",
        open: {},          // "spending:<category id>" -> expanded
        cw: 800, ch: 240, hover: null,
        about: null,

        async init() {
          document.documentElement.classList.toggle("discreet", this.discreet);
          document.addEventListener("keydown", (e) => {
            const t = e.target;
            if (e.key.toLowerCase() === "d" && !e.metaKey && !e.ctrlKey && !e.altKey && !t.isContentEditable
                && !["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName)) this.toggleDiscreet();
          });
          window.addEventListener("storage", (e) => {
            if (e.key === "discreet") { this.discreet = e.newValue === "1"; document.documentElement.classList.toggle("discreet", this.discreet); }
          });
          this.$nextTick(() => {
            this.measure();
            if (this.$refs.chart) new ResizeObserver(() => this.measure()).observe(this.$refs.chart);
          });
          await this.load();
          fetch("/api/about").then((r) => r.json()).then((a) => (this.about = a)).catch(() => {});
        },

        // ---- data ------------------------------------------------------------
        viewQ() {
          if (this.view === "mine") return "mine";
          if (this.view === "entity" && this.entSel.length) return "ent:" + this.entSel.join(",");
          return "all";
        },
        params(withView = true) {
          const p = new URLSearchParams();
          if (withView) p.set("view", this.viewQ());
          p.set("period", this.period);
          p.set("compare", this.compare);
          if (this.period === "custom") { p.set("start", this.from); p.set("end", this.to); }
          for (const a of this.accounts) p.append("account", a);
          for (const c of this.cats) p.append("category", c);
          for (const t of this.tags) p.append("tag", t);
          return p;
        },
        get key() { return this.params().toString(); },
        async load() {
          if (this.tab === "budgets") return this.loadBudgets();
          const seq = ++this.seq, key = this.key;
          this.error = ""; this.hover = null;
          if (cache.has(key)) { this.show(cache.get(key)); return; }
          this.loading = true;
          try {
            const r = await api("/api/spending?" + key);
            cache.set(key, r);
            if (seq !== this.seq) return;  // a newer choice was made meanwhile
            this.show(r);
          } catch (e) { if (seq === this.seq) this.error = e.message; }
          if (seq === this.seq) this.loading = false;
        },
        show(r) {
          this.r = r; this.loading = false;
          if (r.entities) this.entities = r.entities;
          if (r.options) this.opts = r.options;
          if (!this.from) { this.from = r.period.start; this.to = r.period.end; }
          if (this.tab !== "budgets") history.replaceState(null, "", "/spending?" + this.params(false));
          this.$nextTick(() => this.measure());
        },
        setPeriod(p) {
          if (p === this.period) return;
          this.period = p;
          localStorage.setItem("spendPeriod", p);
          this.load();
        },
        applyCustom() {
          if (!this.from || !this.to) return;
          if (this.from > this.to) [this.from, this.to] = [this.to, this.from];
          this.period = "custom";
          this.perMenu = false;
          this.load();
        },
        setCompare(c) {
          if (c === this.compare) return;
          this.compare = c;
          localStorage.setItem("spendCompare", c);
          this.load();
        },
        get isMore() { return !QUICK.some((p) => p.id === this.period); },
        get periodLabel() {
          if (this.period === "custom") return "Custom range";
          return (MORE.find((p) => p.id === this.period) || {}).label || "More";
        },
        exportUrl(what) { return "/api/spending/export.csv?what=" + what + "&" + this.key; },
        print() { window.print(); },
        // The Transactions tab of the Accounts page, filtered to this period and to what was clicked.
        txUrl(extra) {
          const d = this.d, p = new URLSearchParams();
          if (!d) return "/accounts#transactions";
          p.set("start", d.period.start); p.set("end", d.period.end);
          // The Transactions list takes several of each, like this page (category 0 = no category).
          for (const v of this.accounts) p.append("account_id", v);
          for (const v of this.cats) p.append("category_id", v);
          for (const v of this.tags) p.append("tag", v);
          for (const [k, v] of Object.entries(extra || {})) if (v != null && v !== "") p.set(k, v);
          return "/accounts#transactions?" + p;
        },

        // ---- All / Mine / Entity (same choice as the dashboard) ----------------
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
          this.load();
        },
        entOn(id) { return this.entSel.includes(id); },
        toggleEnt(id) {
          const next = this.entOn(id) ? this.entSel.filter((x) => x !== id) : this.entSel.concat(id);
          if (!next.length) return;  // keep at least one entity selected
          this.entSel = next;
          localStorage.setItem("viewEntities", JSON.stringify(next));
          this.load();
        },
        entLabel() {
          const names = this.entities.filter((e) => this.entOn(e.id)).map((e) => e.name);
          if (!names.length) return "Entity";
          return names.length > 2 ? names.length + " entities" : names.join(" + ");
        },

        // ---- formatting --------------------------------------------------------
        // A category or tag pill in its color (pills.js works out the tint and a readable text for both themes).
        pill(hex) { return window.ColdbookPills ? window.ColdbookPills.style(hex) : ""; },
        toggleDiscreet() {
          this.discreet = !this.discreet;
          document.documentElement.classList.toggle("discreet", this.discreet);
          localStorage.setItem("discreet", this.discreet ? "1" : "0");
        },
        usd(x) { return x == null ? "—" : this.discreet ? (x < 0 ? "−$" : "$") + MASK : usd2.format(x).replace("-", "−"); },
        usd0(x) { return x == null ? "—" : this.discreet ? (x < 0 ? "−$" : "$") + MASK : usd0.format(x).replace("-", "−"); },
        signed(x, d = 2) {
          if (x == null) return "—";
          const sign = x > 0.004 ? "+" : x < -0.004 ? "−" : "";
          return sign + (this.discreet ? "$" + MASK : (d === 0 ? usd0 : usd2).format(Math.abs(x)));
        },
        short(v) {
          const a = Math.abs(v), s = v < 0 ? "−" : "";
          if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(a >= 1e7 ? 1 : 2) + "M";
          if (a >= 1e4) return s + "$" + Math.round(a / 1e3) + "K";
          if (a >= 1e3) return s + "$" + (a / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
          return s + "$" + Math.round(a);
        },
        pct(x) {
          if (x == null) return "";
          const a = Math.abs(x), txt = a >= 1000 ? Math.round(a).toLocaleString("en-US") : a >= 100 ? a.toFixed(0) : a.toFixed(1);
          return (x > 0.04 ? "+" : x < -0.04 ? "−" : "") + txt + "%";
        },
        sharePct(x) { return (x >= 10 ? Math.round(x) : x.toFixed(1)) + "%"; },
        date(iso) { return iso ? dFmt.format(new Date(ms(iso))) : "—"; },
        dateShort(iso) { return iso ? dShort.format(new Date(ms(iso))) : "—"; },
        // "Dec 1 – 7, 2026", "Nov 1 – Dec 7, 2026", "Dec 8, 2025 – Dec 7, 2026"
        range(a, b) {
          if (!a || !b) return "";
          if (a === b) return this.date(a);
          if (a.slice(0, 4) !== b.slice(0, 4)) return this.date(a) + " – " + this.date(b);
          if (a.slice(0, 7) === b.slice(0, 7)) return this.dateShort(a) + " – " + (+b.slice(8)) + ", " + b.slice(0, 4);
          return this.dateShort(a) + " – " + this.date(b);
        },
        times(n) { return n + (n === 1 ? " transaction" : " transactions"); },
        cls(x) { return x == null || Math.abs(x) < 0.005 ? "text-fg-3" : x > 0 ? "text-in" : "text-danger"; },
        // What a change means. More income, more left over: good. Less of either: bad. Spending going up is not
        // "good", so it reads as a caution (amber), and spending going down as good.
        tone(kind, x) {
          if (x == null || Math.abs(x) < 0.005) return "flat";
          if (kind === "spending") return x > 0 ? "warn" : "up";
          return x > 0 ? "up" : "down";
        },

        // ---- derived -----------------------------------------------------------
        get blank() { return !!this.r && !this.r.has_transactions; },
        get d() { return this.r && this.r.has_transactions ? this.r : null; },
        get hasCmp() { return !!this.d && this.d.compare.available; },
        get cmpRange() { const c = this.d && this.d.compare; return c && c.start ? this.range(c.start, c.end) : ""; },
        get cmpLine() {
          const d = this.d;
          if (!d || d.compare.mode === "none") return "";
          if (!d.compare.available) return "Nothing to compare with: no transactions in " + this.cmpRange;
          return "compared with " + this.cmpRange;
        },
        get cmpHead() { return this.d && this.d.compare.mode === "year_ago" ? "A year ago" : "Before"; },
        // ---- filters (several accounts, categories and tags) ------------------
        openFilter(which) {
          this.fMenu = this.fMenu === which ? "" : which; this.fq = "";
          // Not on a touch screen: the keyboard would come up over the list.
          if (this.fMenu && !matchMedia("(max-width: 640px), (pointer: coarse)").matches) this.$nextTick(() => document.querySelector(`[data-fq="${which}"]`)?.focus());
        },
        listOf(which) { return which === "acc" ? this.accounts : which === "cat" ? this.cats : this.tags; },
        picked(which, v) { return this.listOf(which).includes(String(v)); },
        togglePick(which, v) {
          v = String(v);
          const key = which === "acc" ? "accounts" : which === "cat" ? "cats" : "tags";
          this[key] = this[key].includes(v) ? this[key].filter((x) => x !== v) : [...this[key], v];
          this.load();
        },
        clearFilter(which) {
          if (which === "acc" || !which) this.accounts = [];
          if (which === "cat" || !which) this.cats = [];
          if (which === "tag" || !which) this.tags = [];
          this.load();
        },
        get hasFilters() { return !!(this.accounts.length || this.cats.length || this.tags.length); },
        matches(name) { const q = this.fq.trim().toLowerCase(); return !q || String(name).toLowerCase().includes(q); },
        get accOptions() { return this.opts.accounts.filter((a) => this.matches(a.name)); },
        get tagOptions() { return this.opts.tags.filter((t) => this.matches(t)); },
        get catOptions() {
          const all = this.opts.categories || [], q = this.fq.trim().toLowerCase();
          const byId = Object.fromEntries(all.map((c) => [c.id, c]));
          const shown = all.filter((c) => (!c.archived || this.picked("cat", c.id)) && (!q
            || c.name.toLowerCase().includes(q) || (c.parent_id && byId[c.parent_id]?.name.toLowerCase().includes(q))
            || all.some((k) => k.parent_id === c.id && k.name.toLowerCase().includes(q))));
          const none = { id: 0, name: "No category", parent_id: null, none: true };
          return (this.matches(none.name) ? [none] : []).concat(shown);
        },
        catById(id) { return (this.opts.categories || []).find((c) => String(c.id) === String(id)); },
        filterSummary(which) {
          const list = this.listOf(which), n = list.length;
          const all = { acc: "All accounts", cat: "All categories", tag: "All tags" }[which];
          if (!n) return all;
          if (n === 1) return this.chipName(which, list[0]);
          return n + { acc: " accounts", cat: " categories", tag: " tags" }[which];
        },
        chipName(which, v) {
          if (which === "acc") return (this.opts.accounts.find((a) => String(a.id) === String(v)) || {}).name || "Account";
          if (which === "cat") {
            if (String(v) === "0") return "No category";
            const c = this.catById(v), p = c && c.parent_id ? this.catById(c.parent_id) : null;
            return c ? (p ? p.name + " › " : "") + c.name : "Category";
          }
          return v;
        },
        get chips() {
          return [...this.accounts.map((v) => ({ which: "acc", v })), ...this.cats.map((v) => ({ which: "cat", v })),
                  ...this.tags.map((v) => ({ which: "tag", v }))];
        },
        get filterLine() {
          const bits = [];
          if (this.accounts.length) bits.push(this.filterSummary("acc"));
          if (this.cats.length) bits.push(this.filterSummary("cat"));
          if (this.tags.length) bits.push("tagged " + this.tags.join(" or "));
          if (this.view === "mine") bits.push("your share");
          else if (this.view === "entity") bits.push(this.entLabel());
          return bits.length ? "Showing " + bits.join(" · ") : "";
        },
        get tiles() {
          const d = this.d;
          if (!d) return [];
          const h = d.headline, cmp = d.compare, out = [];
          const note = (was) => {
            if (cmp.mode === "none") return "";
            if (!cmp.available) return "No transactions in " + this.cmpRange;
            return was + " in " + this.cmpRange;
          };
          for (const [id, label] of [["income", "Income"], ["spending", "Spending"], ["net", "Net"]]) {
            const m = h[id];
            out.push({ id, label, value: id === "net" ? this.signed(m.value) : this.usd(m.value), tone: this.tone(id, m.change),
              dir: m.change > 0 ? "is-up" : "is-down",
              delta: m.change == null || Math.abs(m.change) < 0.005 ? (m.change == null ? "" : "No change") : this.signed(m.change),
              pct: m.change == null || Math.abs(m.change) < 0.005 ? "" : this.pct(m.change_pct),
              note: note(id === "net" ? this.signed(m.compare) : this.usd(m.compare)) });
          }
          const s = h.savings_rate;
          out.push({ id: "rate", label: "Savings rate", value: s.value == null ? "—" : s.value.toFixed(1) + "%", tone: this.tone("rate", s.change),
            dir: s.change > 0 ? "is-up" : "is-down",
            delta: s.change == null ? "" : Math.abs(s.change) < 0.05 ? "No change" : (s.change > 0 ? "+" : "−") + Math.abs(s.change).toFixed(1) + " points", pct: "",
            note: s.value == null ? "No income in this period" : cmp.mode === "none" ? "Net as a share of income"
              : s.compare == null ? (cmp.available ? "No income in " + this.cmpRange : "No transactions in " + this.cmpRange)
              : s.compare.toFixed(1) + "% in " + this.cmpRange });
          return out;
        },
        get sides() {
          const d = this.d;
          return [
            { id: "spending", title: "Where it went", sub: "Spending by category. Refunds are taken off the category they came back to.",
              totalLabel: "spent", shareLabel: "Share of spending", none: "No spending in this period." },
            { id: "income", title: "Where it came from", sub: "Income by category.",
              totalLabel: "came in", shareLabel: "Share of income", none: "No income in this period." },
          ].filter((s) => s.id === "spending" || (d && d.income.categories.length));
        },
        get nudge() {
          const d = this.d, u = d && d.uncategorized;
          if (!u || u.share_pct <= 10) return null;
          return { href: this.txUrl({ uncategorized: 1 }),
            text: `${this.sharePct(u.share_pct)} of this spending has no category yet (${this.times(u.count)}, ${this.usd(u.amount)}). Give them one to see where it went.` };
        },
        get tagTop() { return Math.max(...(this.d ? this.d.tags : []).map((t) => Math.max(t.spending, t.income)), 0.01); },
        get notes() {
          const d = this.d, out = [];
          if (!d) return out;
          if (d.compare.available && d.compare.partial) out.push(`Your transactions start on ${this.date(d.first_day)}, part-way through the period compared with, so the earlier numbers are lower than they really were.`);
          const p = d.pending_usd;
          if (p.count) out.push(`Includes ${this.times(p.count)} still pending (${[p.spending ? this.usd(p.spending) + " of spending" : "", p.income ? this.usd(p.income) + " of income" : ""].filter(Boolean).join(", ")}); the final amounts can differ.`);
          if (d.excluded.length) out.push("Left out, because amounts are in US dollars only: " + d.excluded.map((a) => `${a.name} (${a.currency}, ${this.times(a.transactions)})`).join(", ") + ".");
          if (this.view === "mine") out.push("Mine: each transaction counts at your share of its account (Settings → Ownership).");
          out.push("Transfers between your own accounts, card payments and investment trades are not income or spending. Closed accounts still count for the time they were in use.");
          return out;
        },
        isOpen(side, c) { return !!this.open[side + ":" + c.id]; },
        toggle(side, c) { this.open[side + ":" + c.id] = !this.open[side + ":" + c.id]; },
        rowClick(side, c, e) {
          if (e.target.closest("a, button")) return;
          if (c.children.length) this.toggle(side, c);
          else location.href = this.txUrl(c.uncategorized ? { uncategorized: 1 } : { category_id: c.id });
        },
        countText(c) { return this.times(c.count) + (c.children && c.children.length ? " · " + c.children.length + (c.children.length === 1 ? " subcategory" : " subcategories") : ""); },
        chgPct(c) {
          if (c.change == null || Math.abs(c.change) < 0.005) return "";
          return c.change_pct == null ? "new" : this.pct(c.change_pct);
        },
        shareW(c, side) {
          const top = Math.max(...this.d[side].categories.map((x) => x.amount), 0.01);
          return c.amount > 0 ? Math.max(2, Math.round((c.amount / top) * 100)) + "%" : "0";
        },
        barW(v, top) { return v > 0 ? Math.max(3, Math.round((v / Math.max(top, 0.01)) * 100)) + "%" : "0"; },
        flowLine(a) {
          const bits = [];
          if (a.in) bits.push("In " + this.usd0(a.in));
          if (a.out) bits.push("Out " + this.usd0(a.out));
          if (a.transfers_in) bits.push("Transfers in " + this.usd0(a.transfers_in));
          if (a.transfers_out) bits.push("Transfers out " + this.usd0(a.transfers_out));
          return bits.join(" · ");
        },

        // ---- chart: income and spending bars per month, net as a line ------------
        measure() {
          const el = this.$refs.chart;
          if (el && el.clientWidth) { this.cw = Math.max(240, el.clientWidth); this.ch = el.clientHeight; }
        },
        get months() {
          const m = this.d && this.d.monthly;
          if (!m) return [];
          return m.months.map((id, i) => {
            const t = new Date(ms(id + "-01")), last = i === m.months.length - 1;
            return { id, i, short: dMon.format(t), year: i === 0 || id.endsWith("-01") ? "’" + id.slice(2, 4) : "",
              title: dMonthYear.format(t) + (last ? ", to " + this.dateShort(m.to_date) : ""),
              income: m.income[i], spending: m.spending[i], net: m.net[i], selected: m.selected[i] };
          });
        },
        get hoverM() { return this.hover == null ? null : this.months[this.hover] || null; },
        get chartSub() {
          const m = this.d && this.d.monthly;
          return m ? "Income and spending each month, with what was left over. " + dMon.format(new Date(ms(m.months[m.months.length - 1] + "-01"))) + " is up to " + this.dateShort(m.to_date) + "." : "";
        },
        get scale() {
          const mo = this.months;
          if (!mo.length) return null;
          let hi = Math.max(...mo.map((m) => Math.max(m.income, m.spending, m.net)), 1);
          let lo = Math.min(...mo.map((m) => Math.min(m.net, m.income, m.spending)), 0);
          const raw = (hi - lo) / 4, p10 = Math.pow(10, Math.floor(Math.log10(raw)));
          const step = [1, 2, 2.5, 5, 10].map((k) => k * p10).find((v) => v >= raw);
          hi = Math.ceil(hi / step) * step;
          lo = Math.floor(lo / step) * step;
          const top = 14, bottom = 6, x0 = 38, gw = (this.cw - x0) / mo.length;  // x0: room for the axis labels
          return { step, lo, hi, gw, x0, y: (v) => this.ch - bottom - ((v - lo) / (hi - lo)) * (this.ch - top - bottom) };
        },
        get gridSvg() {
          const sc = this.scale;
          if (!sc) return "";
          let out = "";
          for (let v = sc.lo; v <= sc.hi + sc.step * 0.01; v += sc.step) {
            const y = sc.y(v).toFixed(1), zero = Math.abs(v) < sc.step * 0.01;
            out += `<line x1="0" x2="${this.cw}" y1="${y}" y2="${y}" class="${zero ? "sp-zero" : "pf-gridline"}"/>`;
            if (!zero && v < sc.hi - sc.step * 0.01) out += `<text x="2" y="${y - 6}" class="pf-gridtext">${this.short(v)}</text>`;
          }
          return out;
        },
        // A soft band behind the months the selected period touches, and behind the month under the pointer.
        get bandSvg() {
          const sc = this.scale;
          if (!sc) return "";
          return this.months.map((m) => {
            const on = m.i === this.hover;
            if (!m.selected && !on) return "";
            return `<rect x="${(sc.x0 + m.i * sc.gw + 2).toFixed(1)}" y="0" width="${(sc.gw - 4).toFixed(1)}" height="${this.ch}" rx="8" class="sp-band${on ? " is-hover" : ""}"/>`;
          }).join("");
        },
        get barsSvg() {
          const sc = this.scale;
          if (!sc) return "";
          const bw = Math.max(4, Math.min(20, sc.gw * 0.3)), gap = Math.max(2, Math.min(4, sc.gw * 0.06)), y0 = sc.y(0);
          const bar = (x, v, cls) => {
            const y = sc.y(Math.max(v, 0)), h = Math.abs(sc.y(v) - y0);
            if (h < 0.5) return "";
            const r = Math.min(3, bw / 2, h);
            return `<path d="M${x.toFixed(1)} ${(y + h).toFixed(1)}v${(-h + r).toFixed(1)}q0 ${-r} ${r} ${-r}h${(bw - 2 * r).toFixed(1)}q${r} 0 ${r} ${r}v${(h - r).toFixed(1)}z" class="${cls}"/>`;
          };
          return this.months.map((m) => {
            const cx = sc.x0 + (m.i + 0.5) * sc.gw;
            return `<g class="sp-month${m.selected ? " is-sel" : ""}">` + bar(cx - gap / 2 - bw, m.income, "sp-bar-inc") + bar(cx + gap / 2, m.spending, "sp-bar-sp") + "</g>";
          }).join("");
        },
        get netSvg() {
          const sc = this.scale;
          if (!sc) return "";
          const pts = this.months.map((m) => [sc.x0 + (m.i + 0.5) * sc.gw, sc.y(m.net)]);
          return `<path d="M${pts.map((p) => p[0].toFixed(1) + " " + p[1].toFixed(1)).join(" L")}" class="sp-net"/>`
            + pts.map((p, i) => `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="${i === this.hover ? 4.5 : 3}" class="sp-net-dot"/>`).join("");
        },
        chartMove(e) {
          const sc = this.scale;
          if (!sc) return;
          const x = e.clientX - this.$refs.chart.getBoundingClientRect().left;
          this.hover = Math.max(0, Math.min(this.months.length - 1, Math.floor((x - sc.x0) / sc.gw)));
        },
        // Thirteen small bars for one category, the selected months in full color.
        spark(cid, color) {
          const m = this.d && this.d.monthly, c = m && m.categories.find((x) => x.id === cid);
          if (!c) return "";
          const top = Math.max(...c.values, 0.01), n = c.values.length, w = 84 / n;
          return c.values.map((v, i) => {
            const h = v > 0 ? Math.max(1.5, (v / top) * 22) : 1;
            return `<rect x="${(i * w + 0.8).toFixed(1)}" y="${(24 - h).toFixed(1)}" width="${(w - 1.6).toFixed(1)}" height="${h.toFixed(1)}" rx="1" fill="${color}" opacity="${m.selected[i] ? 1 : 0.38}"/>`;
          }).join("");
        },
      };
    }
  }
})();
