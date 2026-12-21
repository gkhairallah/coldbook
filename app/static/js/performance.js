/* Performance page (Alpine.js): how net worth moved against earlier dates. Talks only to this local server.
   Shares the All / Mine / Entity view, Discreet view and theme with the dashboard through localStorage. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  const usd2 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const usd0 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 0, maximumFractionDigits: 0 });
  const dFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const dShort = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const dMonth = new Intl.DateTimeFormat("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
  const MASK = "•••••";
  const PERIODS = ["1W", "1M", "3M", "YTD", "1Y", "ALL"];
  const ms = (iso) => Date.parse(iso + "T00:00:00Z");
  const cache = new Map();  // "view|period" -> response, so switching back is instant

  async function api(path) {
    const r = await fetch(path, { headers: H });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `Request failed (${r.status})`);
    return body;
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("perf", () => {
      let ents = [];
      try { ents = JSON.parse(localStorage.getItem("viewEntities") || "[]"); } catch (_) {}
      const wanted = (new URLSearchParams(location.search).get("period") || localStorage.getItem("perfPeriod") || "1M").toUpperCase();
      return {
        view: ["mine", "entity"].includes(localStorage.getItem("view")) ? localStorage.getItem("view") : "all",
        entSel: Array.isArray(ents) ? ents : [], entMenu: false, entities: [{ id: "me", name: "Personal" }],
        period: PERIODS.includes(wanted) ? wanted : "1M",
        r: null, loading: true, error: "", seq: 0,
        discreet: localStorage.getItem("discreet") === "1",
        open: {},          // category id -> expanded
        cw: 800, ch: 280, hover: null,
        about: null,
        pinned: localStorage.getItem("coldbook:pf-pin") === "1",
        togglePin() { this.pinned = !this.pinned; localStorage.setItem("coldbook:pf-pin", this.pinned ? "1" : "0"); },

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
        url(period) { return `/api/performance?view=${encodeURIComponent(this.viewQ())}&period=${period}`; },
        async load() {
          const seq = ++this.seq, v = this.viewQ(), key = v + "|" + this.period;
          this.error = ""; this.hover = null;
          if (cache.has(key)) { this.show(cache.get(key)); return; }
          this.loading = true;
          try {
            const r = await api(this.url(this.period));
            cache.set(key, r);
            if (seq !== this.seq) return;  // a newer choice was made meanwhile
            this.show(r);
            this.warm(v);
          } catch (e) { if (seq === this.seq) this.error = e.message; }
          if (seq === this.seq) this.loading = false;
        },
        show(r) {
          this.r = r; this.loading = false;
          if (r.entities) this.entities = r.entities;
          history.replaceState(null, "", `/performance?period=${this.period}`);
          this.$nextTick(() => this.measure());
        },
        // Fetch the other periods quietly, one at a time, so the period switch feels instant.
        async warm(v) {
          for (const p of PERIODS) {
            if (v !== this.viewQ()) return;
            const key = v + "|" + p;
            if (cache.has(key)) continue;
            try { cache.set(key, await api(`/api/performance?view=${encodeURIComponent(v)}&period=${p}`)); } catch (_) { return; }
          }
        },
        setPeriod(p) {
          if (p === this.period) return;
          this.period = p;
          localStorage.setItem("perfPeriod", p);
          this.load();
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
        heroLabel() {
          const home = document.documentElement.dataset.cur || "USD", cur = home !== "USD" ? " · " + home : "";
          if (this.view === "mine") return "Your net worth" + cur;
          if (this.view === "entity") return this.entLabel() + " · net worth" + cur;
          return "Net worth" + cur;
        },

        // ---- formatting --------------------------------------------------------
        toggleDiscreet() {
          this.discreet = !this.discreet;
          document.documentElement.classList.toggle("discreet", this.discreet);
          localStorage.setItem("discreet", this.discreet ? "1" : "0");
        },
        usd(x) { return x == null ? "—" : this.discreet ? (x < 0 ? "−$" : "$") + MASK : usd2.format(x).replace("-", "−"); },
        usd0(x) { return x == null ? "—" : this.discreet ? (x < 0 ? "−$" : "$") + MASK : usd0.format(x).replace("-", "−"); },
        usdMain(x) { return this.discreet ? "$" + MASK : usd2.format(x ?? 0).replace("-", "−").slice(0, -3); },
        usdCents(x) { return this.discreet ? "" : usd2.format(x ?? 0).slice(-3); },
        signed(x, d = 2) {
          if (x == null) return "—";
          const sign = x > 0.004 ? "+" : x < -0.004 ? "−" : "";
          return sign + (this.discreet ? "$" + MASK : (d === 0 ? usd0 : usd2).format(Math.abs(x)));
        },
        short(v) {
          const a = Math.abs(v), s = v < 0 ? "−" : "";
          if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(a >= 1e7 ? 1 : 2) + "M";
          if (a >= 1e4) return s + "$" + Math.round(a / 1e3) + "K";
          if (a >= 1e3) return s + "$" + (a / 1e3).toFixed(1) + "K";
          return s + "$" + Math.round(a);
        },
        pct(x) {
          if (x == null) return "—";
          const a = Math.abs(x), txt = a >= 1000 ? Math.round(a).toLocaleString("en-US") : a >= 100 ? a.toFixed(0) : a.toFixed(a >= 10 ? 1 : 2);
          return (x > 0.004 ? "+" : x < -0.004 ? "−" : "") + txt + "%";
        },
        date(iso) { return iso ? dFmt.format(new Date(ms(iso))) : "—"; },
        dateShort(iso) { return iso ? dShort.format(new Date(ms(iso))) : "—"; },
        cls(x) { return x == null || Math.abs(x) < 0.005 ? "text-fg-3" : x > 0 ? "text-in" : "text-danger"; },
        tone(x) { return x == null || Math.abs(x) < 0.005 ? "flat" : x > 0 ? "up" : "down"; },

        // ---- derived -----------------------------------------------------------
        get d() { return this.r && this.r.enough ? this.r.detail : null; },
        get empty() { return !!this.r && !this.r.enough; },
        tile(id) { return this.r && this.r.enough ? this.r.periods.find((p) => p.id === id) : null; },
        get sinceText() {
          const d = this.d;
          if (!d) return "";
          return (d.id === "ALL" || d.clipped ? "since history starts, " : "since ") + this.date(d.then_day);
        },
        // Plain-language notes on what the comparison covers.
        get notes() {
          const d = this.d, out = [];
          if (!d) return out;
          if (d.clipped && d.id !== "ALL") out.push(`History starts on ${this.date(d.then_day)}, so this period is measured from that day.`);
          if (d.new_count) {
            out.push(`Like for like: the change counts only what has a value on both dates, ${d.coverage_pct}% of what you hold today. `
              + `${d.new_count} ${d.new_count === 1 ? "item" : "items"} first recorded later (${this.usd0(d.new_usd)}) ${d.new_count === 1 ? "is" : "are"} marked New and left out, `
              + `so starting to track something never counts as a gain.`);
          }
          if (this.hasRebuilt) {
            out.push(`Dashed line: days before ${this.date(this.r.first_live_day || this.r.as_of)} were rebuilt from your transactions and saved balances, `
              + `not recorded as they happened. Rebuilt days only hold crypto, manual accounts and dated property values.`);
          }
          return out;
        },
        get hasRebuilt() { return !!this.d && this.d.series.backfilled.some(Boolean); },
        get showLike() { return !!this.d && this.d.new_count > 0; },
        toggle(id) { this.open[id] = !this.open[id]; },
        // Leave an account out of the comparison (net worth still counts it), or put it back.
        async leaveOut(i, out = true) {
          this.error = "";
          try {
            const r = await fetch("/api/performance/left-out", {
              method: "PUT", headers: { ...H, "Content-Type": "application/json" },
              body: JSON.stringify({ ref: i.ref, left_out: out }),
            });
            const body = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(body.detail || `Request failed (${r.status})`);
            cache.clear();
            this.load();
          } catch (e) { this.error = e.message; }
        },
        coinLine(i) {
          const q = Number(i.quantity_then).toLocaleString("en-US", { maximumFractionDigits: i.quantity_then >= 100 ? 2 : 4 });
          return `Price on ${q} ${i.asset} held at the start` + (i.wallets > 1 ? ` · ${i.wallets} wallets` : "");
        },
        fundLine(i) {
          const sh = (q) => Number(q).toLocaleString("en-US", { maximumFractionDigits: q >= 100 ? 2 : 4 });
          const price = (x) => "$" + Number(x).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
          if (i.status === "new") return `${sh(i.quantity_now)} shares at ${price(i.price_now)}`;
          return `${sh(i.quantity_then)} shares at the start · ${price(i.price_then)} → ${price(i.price_now)}`;
        },
        itemTag(i) {
          if (i.status === "new") return "New · first recorded " + this.date(i.first_day);
          if (i.status === "closed") return i.moved ? "Emptied · coins moved or sold" : "Closed";
          if (i.from_zero) return "First coins after " + this.date(this.d?.then_day);
          return "";
        },
        barW(i, list) {
          const top = Math.max(...list.map((x) => Math.abs(x.change_usd)), 0.01);
          return Math.max(3, Math.round((Math.abs(i.change_usd) / top) * 100)) + "%";
        },
        catOf(i) { return (this.d?.categories || []).find((c) => c.id === i.category) || {}; },

        // ---- chart -------------------------------------------------------------
        measure() {
          const el = this.$refs.chart;
          if (el && el.clientWidth) { this.cw = Math.max(240, el.clientWidth); this.ch = el.clientHeight; }
        },
        get scale() {
          const s = this.d?.series;
          if (!s || !s.days.length) return null;
          const vals = s.net_worth.concat(this.showLike ? s.like_for_like : []);
          let lo = Math.min(...vals), hi = Math.max(...vals);
          if (hi - lo < 1) { lo -= Math.max(1, Math.abs(lo) * 0.01); hi += Math.max(1, Math.abs(hi) * 0.01); }
          const raw = (hi - lo) / 5, p10 = Math.pow(10, Math.floor(Math.log10(raw)));
          const step = [1, 2, 2.5, 5, 10].map((m) => m * p10).find((v) => v >= raw);
          lo = Math.floor((lo - (hi - lo) * 0.04) / step) * step;
          hi = Math.ceil((hi + (hi - lo) * 0.04) / step) * step;
          const t0 = ms(s.days[0]), t1 = Math.max(ms(s.days[s.days.length - 1]), t0 + 1);
          const top = 10, bottom = 10;
          return {
            step, lo, hi,
            x: (iso) => ((ms(iso) - t0) / (t1 - t0)) * this.cw,
            y: (v) => this.ch - bottom - ((v - lo) / (hi - lo)) * (this.ch - top - bottom),
          };
        },
        get pts() {
          const sc = this.scale, s = this.d?.series;
          if (!sc) return [];
          return s.days.map((day, i) => ({ i, day, x: sc.x(day), y: sc.y(s.net_worth[i]), v: s.net_worth[i],
            like: s.like_for_like[i], ly: sc.y(s.like_for_like[i]), rebuilt: s.backfilled[i] }));
        },
        // The line in runs: recorded days solid, rebuilt days dashed.
        get runs() {
          const p = this.pts, out = [];
          for (let i = 1; i < p.length; i++) {
            const rebuilt = p[i - 1].rebuilt, last = out[out.length - 1];
            if (last && last.rebuilt === rebuilt) last.d += ` L${p[i].x.toFixed(1)} ${p[i].y.toFixed(1)}`;
            else out.push({ rebuilt, d: `M${p[i - 1].x.toFixed(1)} ${p[i - 1].y.toFixed(1)} L${p[i].x.toFixed(1)} ${p[i].y.toFixed(1)}` });
          }
          return out;
        },
        get runsSvg() {
          return this.runs.map((r) => `<path d="${r.d}" class="pf-line${r.rebuilt ? " is-rebuilt" : ""}"/>`).join("");
        },
        get areaPath() {
          const p = this.pts;
          if (p.length < 2) return "";
          return "M" + p.map((q) => `${q.x.toFixed(1)} ${q.y.toFixed(1)}`).join(" L") + ` L${this.cw} ${this.ch} L0 ${this.ch} Z`;
        },
        get likePath() {
          const p = this.pts;
          if (p.length < 2 || !this.showLike) return "";
          return "M" + p.map((q) => `${q.x.toFixed(1)} ${q.ly.toFixed(1)}`).join(" L");
        },
        get gridSvg() {
          const sc = this.scale;
          if (!sc) return "";
          let out = "";
          for (let v = sc.lo + sc.step; v < sc.hi - sc.step * 0.01; v += sc.step) {
            const y = sc.y(v).toFixed(1);
            out += `<line x1="0" x2="${this.cw}" y1="${y}" y2="${y}" class="pf-gridline"/>`
              + `<text x="2" y="${y - 6}" class="pf-gridtext">${this.short(v)}</text>`;
          }
          return out;
        },
        get xLabels() {
          const s = this.d?.series;
          if (!s || s.days.length < 2) return [];
          const t0 = ms(s.days[0]), t1 = ms(s.days[s.days.length - 1]), long = t1 - t0 > 200 * 864e5;
          return [0, 1 / 3, 2 / 3, 1].map((f, i) => {
            const t = new Date(t0 + (t1 - t0) * f);
            return { key: i, mid: i === 1 || i === 2, text: i === 3 ? "Now · " + dShort.format(t) : (long ? dMonth : dShort).format(t) };
          });
        },
        chartMove(e) {
          const p = this.pts;
          if (!p.length) return;
          const x = e.clientX - this.$refs.chart.getBoundingClientRect().left;
          let best = p[0];
          for (const q of p) if (Math.abs(q.x - x) < Math.abs(best.x - x)) best = q;
          this.hover = best;
        },
        get hoverChange() { return this.hover && this.pts.length ? this.hover.v - this.pts[0].v : null; },
        // Small trend line for a category row.
        spark(cid) {
          const s = this.d?.series, c = s && s.categories.find((x) => x.id === cid);
          if (!c) return "";
          const pts = c.values.map((v, i) => [i, v]).filter((q) => q[1] != null);
          if (pts.length < 2) return "";
          const W = 84, Hh = 24, t0 = ms(s.days[0]), t1 = Math.max(ms(s.days[s.days.length - 1]), t0 + 1);
          const lo = Math.min(...pts.map((q) => q[1])), hi = Math.max(...pts.map((q) => q[1])), span = hi - lo || 1;
          return "M" + pts.map(([i, v]) => `${(((ms(s.days[i]) - t0) / (t1 - t0)) * W).toFixed(1)} ${(Hh - 3 - ((v - lo) / span) * (Hh - 6)).toFixed(1)}`).join(" L");
        },
      };
    });
  });
})();
