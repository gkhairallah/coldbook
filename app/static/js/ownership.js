/* Ownership: businesses (one owner % each), per-account "Mine" settings, and the All / Mine view.
   Merged into the dash component. The view is remembered on this Mac (localStorage "view"). */
window.OwnershipMixin = function () {
  const saved = ["mine", "entity"].includes(localStorage.getItem("view")) ? localStorage.getItem("view") : "all";
  let ents = [];
  try { ents = JSON.parse(localStorage.getItem("viewEntities") || "[]"); } catch (_) {}
  return {
    view: saved, entSel: Array.isArray(ents) ? ents : [], entMenu: false,
    own: { businesses: [], accounts: [] }, ownLoaded: false,
    bizForm: null, bizErr: "", bizBusy: false, bizConfirm: null,

    // Portfolio and net worth requests carry the view; everything else is always the full picture.
    viewUrl(url) {
      if (url !== "/api/portfolio" && url !== "/api/networth") return url;
      if (this.view === "mine") return url + "?view=mine";
      if (this.view === "entity" && this.entSel.length) return url + "?view=ent:" + this.entSel.map(encodeURIComponent).join(",");
      return url;
    },
    setView(v) {
      if (v === "entity") {
        if (!this.entSel.length) {
          const b = this.entList()[1];
          this.entSel = [b ? b.id : "me"];
          localStorage.setItem("viewEntities", JSON.stringify(this.entSel));
        }
        this.entMenu = this.view === "entity" ? !this.entMenu : true;
      } else this.entMenu = false;
      if (v === this.view) return;
      this.view = v;
      localStorage.setItem("view", v);
      this.refreshPortfolio();
    },
    // Entities you can filter on: you, plus each business from Settings → Ownership.
    entList() {
      const biz = this.p?.ownership?.businesses || this.own.businesses || [];
      return [{ id: "me", name: "Personal" }].concat(biz.map((b) => ({ id: b.id, name: b.name })));
    },
    entOn(id) { return this.entSel.includes(id); },
    toggleEnt(id) {
      const next = this.entOn(id) ? this.entSel.filter((x) => x !== id) : this.entSel.concat(id);
      if (!next.length) return; // keep at least one entity selected
      this.entSel = next;
      localStorage.setItem("viewEntities", JSON.stringify(next));
      this.refreshPortfolio();
    },
    entLabel() {
      const names = this.entList().filter((e) => this.entOn(e.id)).map((e) => e.name);
      if (!names.length) return "Entity";
      return names.length > 2 ? names.length + " entities" : names.join(" + ");
    },
    heroLabel(what) {
      const cur = document.documentElement.dataset.cur; // say which dollars, unless they're US dollars
      return this.heroName(what) + (cur && cur !== "USD" ? " · " + cur : "");
    },
    heroName(what) {
      if (this.view === "mine") return what === "nw" ? "Your net worth" : "Your share";
      if (this.view === "entity") return this.entLabel() + (what === "nw" ? " · net worth" : " · total");
      return what === "nw" ? "Net worth" : "Total value";
    },
    ownNote() {
      const o = this.nw?.ownership || this.p?.ownership;
      if (this.view === "entity") return `Showing ${this.entLabel()} in full, 100% of each account. For your personal share, use Mine.`;
      if (!o || this.view !== "mine") return "";
      if (!o.active) return "Your view: every account counts in full. Set business shares in Settings.";
      const parts = [];
      const biz = (o.businesses || []).filter((b) => b.accounts);
      biz.forEach((b) => parts.push(`${b.name} at ${this.pctTxt(b.pct)}`));
      if (!biz.length && o.partial) parts.push(`${o.partial} ${o.partial === 1 ? "account" : "accounts"} at your share`);
      if (o.hidden) parts.push(`${o.hidden} ${o.hidden === 1 ? "account" : "accounts"} not yours`);
      return "Your share: " + parts.join(" · ");
    },
    pctTxt(p) { return (Math.round(p * 100) / 100).toString() + "%"; },
    // Owner label shown on every account row, in every view: "Personal", "Acme LLC 50%" or "Not mine".
    ownerTag(x) {
      if (!x || x.share_pct === undefined) return "Personal";
      if (!x.include) return "Not mine";
      return x.business_name ? `${x.business_name} ${this.pctTxt(x.share_pct)}` : "Personal";
    },
    ownerClass(x) { return !x || x.include !== false ? (x && x.business_name ? "is-biz" : "is-me") : "is-off"; },
    acctUsd(amount, a) { return a.price_usd != null ? this.usd(amount * a.price_usd) : ""; },
    // All rows of a coin card (Ledger accounts, then Coinbase portfolios), in your saved order (Edit on the card).
    acctRows(a) {
      const rows = [];
      for (const x of a.accounts || []) {
        if (!(this.view === "all" || x.shown)) continue;
        if (this.hideZero && !(Number(x.full_amount ?? x.amount) > 0)) continue;  // Settings → Hide empty accounts
        rows.push({ rk: x.key || ("acct:" + (x.label || "")), name: x.label || (a.name + " account"), amount: x.amount, full: x.full_amount,
          chip: x.account_type && x.account_type !== "Address" ? x.account_type : "", own: x,
          title: (x.account_type === "Address" ? "Address: " : "First receive address: ") + (x.first_address || "") });
      }
      for (const pf of this.cbCoinRows(a)) {
        rows.push({ rk: "cb:" + pf.id, name: pf.label, amount: pf.amount, full: pf.full, chip: "Exchange", own: pf, title: "" });
      }
      const order = (this.p?.acct_order || {})[a.code] || [];
      const pos = (r) => { const i = order.indexOf(r.rk); return i < 0 ? 1000 : i; };
      return rows.map((r, i) => [r, i]).sort((x, y) => pos(x[0]) - pos(y[0]) || x[1] - y[1]).map((x) => x[0]);
    },
    async saveAcctOrder(code, keys) {
      this.p.acct_order = { ...(this.p.acct_order || {}), [code]: keys };
      if (!keys.length) delete this.p.acct_order[code];
      try { await this.send("PUT", "/api/ui/account-order", { asset: code, keys }); }
      catch (e) { this.notify?.(e.message || "Couldn't save the order"); }
    },
    moveAcct(a, k, dir) {
      const keys = this.acctRows(a).map((r) => r.rk);
      const j = k + dir;
      if (j < 0 || j >= keys.length) return;
      [keys[k], keys[j]] = [keys[j], keys[k]];
      // keep accounts that are hidden in this view where they were
      const saved = ((this.p?.acct_order || {})[a.code] || []).filter((x) => !keys.includes(x));
      this.saveAcctOrder(a.code, [...keys, ...saved]);
    },
    resetAcctOrder(a) { this.saveAcctOrder(a.code, []); },
    // Coinbase rows on a coin card: one per portfolio that holds the coin (amounts follow the view).
    cbCoinRows(a) {
      const ports = this.p?.coinbase?.portfolios || [];
      if (!ports.length) {
        return a.coinbase_amount ? [{ id: "cb", label: "Coinbase", amount: a.coinbase_amount, full: a.coinbase_amount,
          ...(this.p?.coinbase?.ownership || {}) }] : [];
      }
      const out = [];
      for (const pf of ports) {
        const c = (pf.coins || []).find((x) => x.code === a.code);
        if (!c || !(this.view === "all" || pf.shown)) continue;
        if (this.hideZero && !(Number(c.amount) > 0)) continue;
        const f = pf.full_total_usd ? pf.total_usd / pf.full_total_usd : 1;
        out.push({ ...pf, label: ports.length > 1 ? `Coinbase · ${pf.name}` : "Coinbase", amount: c.amount * f, full: c.amount });
      }
      return out;
    },
    shareTag(x) {
      // Small label next to an account: "Acme LLC 50%" / "Not mine"; nothing when it is fully yours.
      if (!x || x.share_pct === undefined || x.share_pct === 100) return "";
      if (!x.include) return "Not mine";
      return (x.business_name ? x.business_name + " " : "") + this.pctTxt(x.share_pct);
    },

    async loadOwnership() {
      try { this.own = await this.getJSON("/api/ownership"); this.ownLoaded = true; } catch (e) { console.error(e); }
    },
    ownGroups() {
      const g = [];
      for (const a of this.own.accounts) {
        let grp = g.find((x) => x.name === a.group);
        if (!grp) g.push((grp = { name: a.group, items: [] }));
        grp.items.push(a);
      }
      return g;
    },
    ownTotals() {
      let all = 0, mine = 0;
      for (const a of this.own.accounts) {
        if (a.usd == null) continue;
        all += a.usd; mine += a.usd * a.share_pct / 100;
      }
      return { all, mine };
    },
    ownChoice(a) { return !a.include ? "none" : a.business || "me"; },
    async assignAccount(a, choice) {
      const body = choice === "none" ? { include: false, business: null }
        : choice === "me" ? { include: true, business: null } : { include: true, business: choice };
      try {
        await this.send("PUT", "/api/ownership/accounts/" + encodeURIComponent(a.key).replace(/%3A/g, ":"), body);
        await this.loadOwnership();
        this.refreshPortfolio();
      } catch (e) { this.notify(e.message); }
    },
    newBusiness() { this.bizErr = ""; this.bizForm = { id: null, name: "", pct: "50" }; },
    editBusiness(b) { this.bizErr = ""; this.bizConfirm = null; this.bizForm = { id: b.id, name: b.name, pct: String(b.pct) }; },
    async saveBusiness() {
      const f = this.bizForm;
      const pct = parseFloat(String(f.pct).replace(/[%\s]/g, ""));
      if (!f.name.trim()) { this.bizErr = "Give the business a name"; return; }
      if (!Number.isFinite(pct) || pct < 0 || pct > 100) { this.bizErr = "Enter your ownership between 0 and 100"; return; }
      this.bizBusy = true; this.bizErr = "";
      try {
        await this.send(f.id ? "PUT" : "POST", "/api/ownership/businesses" + (f.id ? "/" + f.id : ""), { name: f.name.trim(), pct });
        this.bizForm = null;
        await this.loadOwnership();
        this.refreshPortfolio();
      } catch (e) { this.bizErr = e.message; } finally { this.bizBusy = false; }
    },
    async deleteBusiness(b) {
      try {
        await this.send("DELETE", "/api/ownership/businesses/" + b.id);
        this.bizConfirm = null;
        await this.loadOwnership();
        this.refreshPortfolio();
        this.notify(`${b.name} removed. Its accounts count as fully yours.`);
      } catch (e) { this.notify(e.message); }
    },
    bizCount(b) { return this.own.accounts.filter((a) => a.business === b.id && a.include).length; },
  };
};
