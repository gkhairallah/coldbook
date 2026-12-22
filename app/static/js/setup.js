// The setup guide (/setup, app/templates/setup.html): pick what to track, then one short step for each.
// Saves go to the same routes as Settings and the Accounts page. Keys are sent once and cleared from the page.
(() => {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const ico = (d) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const CHOICES = [
    { id: "wallets", label: "Crypto wallets", title: "Crypto in my own wallets", text: "Ledger or another wallet: Bitcoin, Litecoin, Ethereum, Solana, XRP", icon: ico('<rect x="3" y="7" width="18" height="10" rx="2"/><path d="M15 7v10"/>') },
    { id: "coinbase", label: "Coinbase", title: "A Coinbase account", text: "Balances, purchases and cost basis, read-only", icon: ico('<circle cx="12" cy="12" r="9"/><path d="M15 9.5a4 4 0 1 0 0 5"/>') },
    { id: "accounts", label: "Bank and investments", title: "Bank, cards and investments", text: "Checking, savings, credit cards, loans, brokerage, retirement", icon: ico('<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M3 10h18M7 15h4"/>') },
    { id: "home", label: "Property", title: "A home or other property", text: "With your own estimate of its value", icon: ico('<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-5h4v5"/>') },
    { id: "metals", label: "Precious metals", title: "Gold, silver or other metals", text: "Coins and bars, valued at the current price", icon: ico('<path d="M7.5 10h9l3 8h-15z"/><path d="M9.5 4h5l1.5 4h-8z"/>') },
    { id: "business", label: "Business share", title: "A business I own part of", text: "To see your share apart from the whole", icon: ico('<rect x="3.5" y="8" width="17" height="11" rx="2"/><path d="M9 8V5.5h6V8M3.5 13h17"/>') },
  ];
  const LABEL = { pick: "What to track", safety: "Keep it safe", done: "All set", ...Object.fromEntries(CHOICES.map((c) => [c.id, c.label])) };
  // Twelve or more plain words in a row is a recovery phrase: stop it here, before it leaves the page.
  const looksLikeSeed = (t) => /^\s*(?:\d+[.)]?\s*)?[a-z]+(?:[\s,]+(?:\d+[.)]?\s*)?[a-z]+){11,}\s*$/i.test(t);
  const num = (t) => { const v = Number(String(t).replace(/[$,\s]/g, "")); return String(t).trim() !== "" && Number.isFinite(v) ? v : null; };

  async function send(method, url, body) {
    const r = await fetch(url, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "That didn't work. Try again.");
    return d;
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("setup", () => ({
      ...(window.DemoMixin ? window.DemoMixin() : {}),
      ready: false, busy: false, err: "", step: "pick", picks: [], choices: [], have: {}, empty: true,
      assets: [], wallets: [], backup: null,
      wal: { asset: "BTC", label: "" },
      acct: { name: "", category: "cash", balance: "" },
      home: { label: "", value: "" },
      metal: { metal: "gold", form: "coin", weight: "1", quantity: "1", product: "" },
      biz: { name: "", pct: "" },
      added: { accounts: [], home: [], metals: [], business: [] },  // what was added on this visit, to show in the step

      async init() {
        try {
          const d = await send("GET", "/api/setup");
          this.take(d);
          this.picks = d.state === "done" ? [] : d.picks;  // back again to add one more thing: start with nothing ticked
          this.choices = CHOICES.filter((c) => d.parts.includes(c.id));
          this.step = this.steps().includes(d.step) && d.state === "started" ? d.step : "pick";
        } catch (_) { this.choices = CHOICES.filter((c) => c.id !== "coinbase"); }
        this.ready = true;
        this.loadWallets();
        send("GET", "/api/data/auto-backup").then((b) => (this.backup = b)).catch(() => {});
      },
      take(d) { this.have = d.have; this.empty = d.empty; },
      async loadWallets() {
        try { const c = await send("GET", "/api/settings"); this.assets = c.assets; this.wallets = c.ledger.accounts; } catch (_) {}
      },
      async refresh() { try { this.take(await send("GET", "/api/setup")); } catch (_) {} },

      // ---- steps
      steps() { return ["pick", ...CHOICES.map((c) => c.id).filter((id) => this.picks.includes(id)), "safety", "done"]; },
      at() { return Math.max(0, this.steps().indexOf(this.step)); },
      label(id) { return LABEL[id]; },
      isDone(id) {
        if (id === "pick" || id === "safety") return this.at() > this.steps().indexOf(id);
        return id === "done" ? this.step === "done" : !!this.have[id];
      },
      stepFilled() { return this.step === "pick" ? this.picks.length > 0 : this.step === "safety" || !!this.have[this.step]; },
      // "3 already added" for the parts where typing the same thing again would add it twice.
      already() {
        const n = (this.have[this.step] || 0) - (this.added[this.step] || []).length;
        return this.added[this.step] && n > 0 ? `You already have ${n === 1 ? "one" : n} here. Add only what's new: this guide never changes or removes anything.` : "";
      },
      toggle(id) { this.picks = this.picks.includes(id) ? this.picks.filter((p) => p !== id) : [...this.picks, id]; },
      async go(id) {
        this.err = "";
        this.step = id;
        window.scrollTo({ top: 0 });
        this.$nextTick(() => { const h = [...this.$refs.card.querySelectorAll(".su-h")].find((x) => x.offsetParent); if (h) { h.tabIndex = -1; h.focus({ preventScroll: true }); } });
        try { this.take(await send("PUT", "/api/setup", { state: id === "done" ? "done" : "started", step: id, picks: this.picks })); } catch (_) { /* only the place is lost */ }
      },
      next() { return this.go(this.steps()[this.at() + 1]); },
      back() { return this.go(this.steps()[this.at() - 1]); },

      // ---- saving
      async run(fn) {
        if (this.busy) return;
        this.busy = true; this.err = "";
        try { await fn(); await this.refresh(); } catch (e) { this.err = e.message; }
        this.busy = false;
      },
      coin(code) { return this.assets.find((a) => a.code === code) || { color: "#8b8f98", hint: "" }; },
      isXpub() { return this.coin(this.wal.asset).kind !== "address"; },
      addWallet() {
        const el = this.$refs.key, key = el.value.trim();
        if (looksLikeSeed(key)) { el.value = ""; this.err = "That looks like a recovery phrase, so it was cleared and not sent anywhere. Never type it into any app. Use the account's public key or address."; return; }
        if (!key) { this.err = "Paste a public key or address first."; return; }
        return this.run(async () => {
          await send("POST", "/api/settings/ledger", { key, label: this.wal.label.trim() || null, script_type: "auto", asset: this.wal.asset });
          el.value = ""; this.wal.label = "";
          await this.loadWallets();
        });
      },
      addCoinbase() {
        const n = this.$refs.cbName, k = this.$refs.cbKey;
        if (!n.value.trim() || !k.value.trim()) { this.err = "Paste both the key name and the private key."; return; }
        return this.run(async () => {
          await send("PUT", "/api/settings/coinbase", { key_name: n.value.trim(), private_key: k.value.trim() });
          n.value = k.value = "";
        });
      },
      owed() { return ["credit", "loan"].includes(this.acct.category); },
      money(v) { return new Intl.NumberFormat("en-US", { style: "currency", currency: document.documentElement.dataset.cur, currencyDisplay: "narrowSymbol" }).format(v); },
      addAccount() {
        const name = this.acct.name.trim(), v = num(this.acct.balance);
        if (!name) { this.err = "Give the account a name."; return; }
        if (v == null) { this.err = "Enter the balance as a number, like 1250."; return; }
        return this.run(async () => {
          await send("POST", "/api/book/accounts", { name, category: this.acct.category, balance: v });
          this.added.accounts.push({ name, note: this.owed() ? `You owe ${this.money(Math.abs(v))}` : this.money(v) });
          this.acct = { name: "", category: this.acct.category, balance: "" };
        });
      },
      addHome() {
        const label = this.home.label.trim() || "Home", v = num(this.home.value);
        if (!(v > 0)) { this.err = "Enter what it's worth as a number, like 350000."; return; }
        return this.run(async () => {
          const p = await send("POST", "/api/properties", { label });
          await send("PATCH", `/api/properties/${p.id}`, { override_value: v });
          this.added.home.push({ name: label, note: this.money(v) });
          this.home = { label: "", value: "" };
        });
      },
      addMetal() {
        const m = this.metal, weight = num(m.weight), quantity = num(m.quantity);
        if (!(weight > 0) || !(quantity > 0)) { this.err = "Enter the weight and how many as numbers."; return; }
        return this.run(async () => {
          await send("POST", "/api/metals/items", { metal: m.metal, form: m.form, weight, weight_unit: "ozt", purity: 1, quantity, product: m.product.trim() || null });
          this.added.metals.push({ name: m.product.trim() || `${m.metal[0].toUpperCase()}${m.metal.slice(1)} ${m.form}`, note: `${quantity} × ${weight} oz ${m.metal}` });
          this.metal = { ...m, weight: "1", quantity: "1", product: "" };
        });
      },
      addBusiness() {
        const name = this.biz.name.trim(), pct = num(this.biz.pct);
        if (!name) { this.err = "Give the business a name."; return; }
        if (!(pct > 0 && pct <= 100)) { this.err = "Enter your share as a percentage from 1 to 100."; return; }
        return this.run(async () => {
          await send("POST", "/api/ownership/businesses", { name, pct });
          this.added.business.push({ name, note: `Your share: ${pct}%` });
          this.biz = { name: "", pct: "" };
        });
      },
      toggleBackup() { return this.run(async () => { this.backup = await send("PUT", "/api/data/auto-backup", { on: !this.backup.on }); }); },

      // ---- the end
      summary() {
        const h = this.have, n = (k, one, many) => (h[k] ? [`${h[k]} ${h[k] === 1 ? one : many}`] : []);
        return [...n("wallets", "crypto wallet", "crypto wallets"), ...(h.coinbase ? ["Coinbase"] : []), ...n("accounts", "account", "accounts"),
          ...n("home", "property", "properties"), ...n("metals", "line of precious metals", "lines of precious metals"), ...n("business", "business", "businesses")];
      },
      tour() { window.ColdbookTour.start(); },
      sample() { return window.ColdbookTour.sample(this); },
    }));
  });
})();
