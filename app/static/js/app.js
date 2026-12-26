/* Dashboard UI state (Alpine.js). Talks only to this local server; no secrets ever reach here. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  // Discreet view: hide every amount (for showing the app to someone). Shared with the Taxes page.
  const MASK = "•••••";
  if (localStorage.getItem("discreet") === "1") document.documentElement.classList.add("discreet");
  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const usdFmt = (d) => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: d, maximumFractionDigits: d });
  const usd2 = usdFmt(2), usd0 = usdFmt(0);
  const intFmt = new Intl.NumberFormat("en-US");
  const HOME = document.documentElement.dataset.cur || "USD", CA = document.documentElement.dataset.region === "CA";
  const dateFmt = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

  const ICONS = {
    in: '<svg class="size-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14"/><path d="m6 13 6 6 6-6"/></svg>',
    out: '<svg class="size-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5"/><path d="m6 11 6-6 6 6"/></svg>',
    self: '<svg class="size-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 3l4 4-4 4"/><path d="M3 11V9a2 2 0 0 1 2-2h16"/><path d="M7 21l-4-4 4-4"/><path d="M21 13v2a2 2 0 0 1-2 2H3"/></svg>',
    buy: '<svg class="size-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  };
  const KIND = { TRANSFER_IN: "in", BUY: "buy", TRANSFER_OUT: "out", SELL: "out", FEE: "out", SELF_TRANSFER: "self" };
  const DISPLAY = { BTC: 8, LTC: 8, ETH: 6, SOL: 6, XRP: 4, USDC: 2, USDT: 2 }; // decimals shown for each coin
  const SATS = new Set(["BTC", "LTC"]); // fees shown in satoshis/litoshis
  const LABEL = { TRANSFER_IN: "Received", TRANSFER_OUT: "Sent", SELF_TRANSFER: "Self-transfer", BUY: "Bought", SELL: "Sold", FEE: "Fee" };

  function relTime(iso) {
    const s = (new Date(iso) - Date.now()) / 1000;
    const a = Math.abs(s);
    if (a < 45) return "just now";
    if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
    if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
    return rtf.format(Math.round(s / 86400), "day");
  }
  function paintRelTimes() {
    document.querySelectorAll("time[data-rel]").forEach((el) => (el.textContent = relTime(el.dataset.rel)));
  }

  function tween(from, to, ms, onStep) {
    if (reduce || from === to) return onStep(to);
    const t0 = performance.now();
    const ease = (x) => 1 - Math.pow(1 - x, 4);
    const step = (now) => {
      const k = Math.min(1, (now - t0) / ms);
      onStep(from + (to - from) * ease(k));
      if (k < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  function withTransition(update) {
    if (reduce || !document.startViewTransition) return update();
    document.startViewTransition(update);
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("dash", () => ({
      ...(window.TradeMixin ? window.TradeMixin() : {}), // trade.js: buys, recurring buys, transfers
      ...(window.AssetsMixin ? window.AssetsMixin() : {}), // assets.js: manual accounts, precious metals
      ...(window.OwnershipMixin ? window.OwnershipMixin() : {}), // ownership.js: businesses, All / Mine view
      ...(window.HelpMixin ? window.HelpMixin() : {}), // help.js: Help and What's New page
      ...(window.SecurityMixin ? window.SecurityMixin() : {}), // security.js: Settings → Security (login lock)
      ...(window.PhoneMixin ? window.PhoneMixin() : {}), // phone.js: Settings → Plugins → Phone access (Tailscale)
      ...(window.PlaidMixin ? window.PlaidMixin() : {}), // plaid.js: Settings → Plugins → Plaid bank connections
      ...(window.DemoMixin ? window.DemoMixin() : {}), // demo.js: Settings → Demo data (sample data switch)
      loaded: false,
      p: { configured: { ledger: true, crypto: document.documentElement.dataset.crypto === "1" }, assets: [], total_usd: null, prices: {}, prices_complete: true },
      anim: { total: 0, nw: 0 },
      guide: null, guideReady: false,
      nw: null, nwOpen: null, nwDismissed: localStorage.getItem("nwDismissed") === "1",
      cp: { plugin: false, connected: false, accounts: [] }, cpDetails: "", plugins: [], pluginAck: {}, pluginOpen: {}, fold: (() => { try { return JSON.parse(localStorage.getItem("coldbook:fold") || "{}") || {}; } catch (_) { return {}; } })(),
      aiImp: { plugin_on: false, key_saved: false, model: "", default_model: "" }, aiErr: "",
      ask: { key_saved: false, models: {}, model: "", cap_usd: 0, keep_days: 90, phone: false, usage: null, auth: "key", ant_found: false }, askErr: "", askAnt: null, antSetup: null,   // Ask Coldbook plugin settings (never the key)   // the AI import helper plugin (never the key itself)
      discreet: localStorage.getItem("discreet") === "1",
      hideZero: localStorage.getItem("hideZero") === "1",  // Settings → Appearance: hide empty accounts/coins
      propData: { properties: [], rentcast: {}, copilot_candidates: [] }, propOpen: null, propAdding: false,
      propNew: { label: "", address: "" }, propError: "", metros: [], taxNew: { year: String(new Date().getFullYear()), amount: "" }, estNew: { source: CA ? "Appraisal" : "Redfin", value: "" }, rcError: "", bsError: "",
      txs: [],
      hist: {},
      coin: null,        // coin shown in the chart
      coinFilter: "all", // coin filter for the table
      cardEdit: null, // coin code whose card is in reorder mode
      srcFilter: "all",  // ledger / coinbase filter for the table
      cb: { summary: [], items: [] }, cbAct: [], cbTab: "purchases", cbLimit: 25, cbOpen: null,
      filter: "all",
      filters: [
        { id: "all", label: "All" },
        { id: "in", label: "In" },
        { id: "out", label: "Out" },
        { id: "self", label: "Self" },
      ],
      q: "",
      sortKey: "timestamp_utc",
      sortDir: "desc",
      expanded: null,
      limit: 50,
      syncing: false,
      pillStyle: "",
      cw: 800, ch: 220, drawn: false, hover: null,
      // settings
      setTab: "ledger",
      setTabs: [
        { id: "ledger", label: "Ledger", sub: "Hardware wallet accounts", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="7" width="18" height="10" rx="2"/><path d="M15 7v10"/></svg>' },
        { id: "coinbase", label: "Coinbase", sub: "Keys, trading and limits", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M15 9.5a4 4 0 1 0 0 5"/></svg>' },
        { id: "networth", label: "Net worth", sub: "Properties and plugin accounts", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/></svg>' },
        { id: "ownership", label: "Ownership", sub: "Businesses and your share", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 3v9l6.4 6.4"/></svg>' },
        { id: "metals", label: "Precious metals", sub: "Locations, PCGS, prices", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M7.5 10h9l3 8h-15z"/><path d="M9.5 4h5l1.5 6h-8z"/></svg>' },
        { id: "security", label: "Security", sub: "Password, passkeys, auto-lock", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10.5" width="15" height="10" rx="2.5"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/></svg>' },
        { id: "sync", label: "Sync and data", sub: "Refresh and data source", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 4v5h-5"/></svg>' },
        { id: "plugins", label: "Plugins", sub: "Optional extras, off by default", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3v4M15 3v4"/><rect x="6" y="7" width="12" height="7" rx="2"/><path d="M12 14v3a3 3 0 0 1-3 3H8"/></svg>' },
        { id: "appearance", label: "Appearance", sub: "Theme, discreet view, empty accounts", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>' },
        { id: "country", label: "Country", sub: "United States or Canada", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3z"/></svg>' },
        { id: "demo", label: "Demo data", sub: "Sample data for showing the app", icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="17" height="12" rx="2"/><path d="M8 20.5h8M12 16.5v4"/><path d="m10 8.5 4 2-4 2z"/></svg>' },
      ].filter((t) => !(CA && t.id === "coinbase")),
      theme: window.CDTheme ? window.CDTheme.get() : "dark",
      regPick: CA ? "CA" : "US", regBusy: false, regErr: "",
      stopAsk: null, stopBusy: false, stopErr: "", srvLaunchd: false, serverStopped: false,
      resetOpen: false, resetWord: "", resetKeys: false, resetBusy: false, resetErr: "", resetDone: "", backupErr: "", autoBk: null,
      settingsOpen: false, cfg: null, adding: false, newLabel: "", newType: "auto", newAsset: "auto", formError: "", busy: false,
      editing: null, editLabel: "", confirmRemove: null, cbEditing: false, cbError: "",
      syncPrefs: { interval_minutes: 60, indexer: "mempool", indexer_url: "" }, syncError: "", toast: "",

      async init() {
        window.addEventListener("cd-theme", (e) => { this.theme = e.detail; this.$nextTick(() => this.measure && this.measure()); });
        await this.load();
        this.$nextTick(() => this.movePill());
        new ResizeObserver(() => this.measure()).observe(this.$refs.chart);
        window.addEventListener("resize", () => this.movePill());
        document.body.addEventListener("synced", () => this.load());
        // Background syncs (scheduled, or after a buy or a send) refresh an open page within a minute.
        setInterval(async () => {
          if (document.visibilityState !== "visible" || this.serverStopped) return;
          try {
            const p = await this.getJSON("/api/portfolio");
            const was = this.p?.sync?.last_success;
            if (was && p.sync?.last_success && p.sync.last_success !== was) this.load();
            if (this.trOpen) this.loadTrading();
          } catch (_) {}
        }, 60000);
        document.body.addEventListener("htmx:afterSwap", () => this.readSync());
        document.body.addEventListener("htmx:beforeRequest", (e) => {
          if (e.detail.requestConfig?.verb === "post") this.syncing = true;
        });
        this.readSync();
        document.addEventListener("keydown", (e) => {
          const t = e.target;
          if (e.key.toLowerCase() !== "d" || e.metaKey || e.ctrlKey || e.altKey || t.isContentEditable
              || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName)) return;
          this.toggleDiscreet();
        });
        window.addEventListener("storage", (e) => { if (e.key === "discreet") this.setDiscreet(e.newValue === "1", false); });
        window.addEventListener("storage", (e) => { if (e.key === "hideZero") this.hideZero = e.newValue === "1"; });
        setInterval(paintRelTimes, 30000);
        setInterval(() => this.refreshPortfolio(), 60000);
        const cpResult = new URLSearchParams(location.search).get("copilot");
        if (cpResult) {
          history.replaceState(null, "", "/");
          this.notify({ connected: "Copilot connected. Syncing…", cancelled: "Copilot sign-in cancelled",
                        error: "Couldn't connect Copilot. See data/app.log" }[cpResult] || "");
          if (cpResult === "connected") { this.refreshSyncStatus(); this.openSettings("networth"); }
          else if (cpResult === "error") this.openSettings("networth");
        } else if (location.hash.startsWith("#settings")) this.openSettings(location.hash.split("/")[1]);
        else if (location.hash.startsWith("#trade") && !CA) this.openTrade(location.hash.split("/")[1] || "buy");
        else if (location.hash.startsWith("#help")) this.openHelp(location.hash.split("/")[1] || "start");
        // Same-page links (the phone's More sheet sends cd-route; typed or bookmarked hashes fire hashchange)
        const route = (h) => {
          if (h.startsWith("#settings")) this.openSettings(h.split("/")[1]);
          else if (h.startsWith("#trade") && !CA) this.openTrade(h.split("/")[1] || "buy");
          else if (h.startsWith("#help")) this.openHelp(h.split("/")[1] || "start");
        };
        window.addEventListener("cd-route", (e) => route(e.detail || ""));
        window.addEventListener("hashchange", () => route(location.hash));
        this.loadGuide();
        if (this.loadAbout) this.loadAbout();
        if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
      },

      readSync() {
        const el = document.getElementById("sync-status");
        const was = this.syncing;
        this.syncing = el?.dataset.status === "running";
        paintRelTimes();
        // While a sync runs, pull in transactions as they are saved (every 4 s, list only).
        if (this.syncing && !was) this._live = setInterval(() => this.loadTxsLive(), 4000);
        if (!this.syncing && this._live) { clearInterval(this._live); this._live = null; }
      },

      async loadTxsLive() {
        try {
          const [txs, hist] = await Promise.all([this.getJSON("/api/transactions"), this.getJSON("/api/history")]);
          if (txs.length !== this.txs.length) { this.txs = txs; this.hist = hist; this.pickCoin(); this.loadCoinbase(); this.$nextTick(() => this.measure()); }
          this.refreshPortfolio();
        } catch (_) {}
      },

      async getJSON(url) {
        if (this.viewUrl) url = this.viewUrl(url);
        const r = await fetch(url, { headers: H });
        if (!r.ok) throw new Error(url + " " + r.status);
        return r.json();
      },

      async refreshPortfolio() {
        try { this.applyPortfolio(await this.getJSON("/api/portfolio")); } catch (_) {}
        this.loadNetworth();
      },

      async loadNetworth() {
        try {
          const nw = await this.getJSON("/api/networth");
          const from = this.nw ? this.anim.nw : 0;
          this.nw = nw;
          tween(from, nw.net_worth_usd || 0, 1100, (v) => (this.anim.nw = v));
        } catch (_) {}
      },
      // ---- setup guide card (app/api/setup.py)
      async loadGuide() { try { this.guide = await this.getJSON("/api/setup"); } catch (_) {} this.guideReady = true; },
      guideName(p) { return { wallets: "Crypto wallets", coinbase: "Coinbase", accounts: "Bank and investments", home: "Property", metals: "Precious metals", business: "Business share" }[p] || p; },
      async hideGuide() {
        this.guide = null;
        try { await this.send("PUT", "/api/setup", { state: "hidden" }); this.notify("Hidden. It's in Help → Getting started"); } catch (e) { this.notify(e.message); }
      },
      dismissNw() { this.nwDismissed = true; localStorage.setItem("nwDismissed", "1"); },

      applyPortfolio(p) {
        const prev = { ...this.anim };
        this.p = p;
        tween(prev.total, p.total_usd || 0, 1100, (v) => (this.anim.total = v));
        this.pickCoin();
      },
      pickCoin() {
        // Chart shows the selected coin, else the largest holding that has history.
        if (this.coin && this.hist[this.coin]) return;
        const order = (this.p.assets || []).map((a) => a.code).filter((c) => this.hist[c]);
        this.coin = order[0] || Object.keys(this.hist)[0] || null;
      },
      selectCoin(code) {
        if (!this.assetOf(code)) return;
        const same = this.coinFilter === code;
        withTransition(async () => {
          this.coinFilter = same ? "all" : code;
          if (this.hist[code]) { this.coin = code; this.redraw(); }
          this.expanded = null;
          await this.$nextTick();
        });
      },
      setChartCoin(code) {
        if (code === this.coin) return;
        this.coin = code; this.hover = null; this.redraw();
      },
      redraw() {
        this.drawn = false;
        this.$nextTick(() => requestAnimationFrame(() => requestAnimationFrame(() => (this.drawn = true))));
      },

      async load() {
        // Each piece renders as soon as it arrives; nothing waits on the slowest request.
        const done = () => this.$nextTick(() => { this.measure(); this.drawn = false; requestAnimationFrame(() => requestAnimationFrame(() => (this.drawn = true))); });
        const p = this.getJSON("/api/portfolio").then((p) => { this.loaded = true; this.applyPortfolio(p); if (!p.prices_complete) this.retryPrice(); });
        const t = this.getJSON("/api/transactions").then((txs) => { this.txs = txs; this.loaded = true; });
        const h = this.getJSON("/api/history").then((hist) => { this.hist = hist; this.pickCoin(); done(); });
        const c = this.loadCoinbase();
        const n = this.loadNetworth();
        const results = await Promise.allSettled([p, t, h, c, n]);
        results.filter((r) => r.status === "rejected").forEach((r) => console.error(r.reason));
        this.loaded = true;
      },

      async loadCoinbase() {
        if (CA) return; // not in the Canadian version (app/services/region.py)
        try {
          const [cb, act] = await Promise.all([this.getJSON("/api/coinbase/purchases"), this.getJSON("/api/coinbase/activity")]);
          this.cb = cb; this.cbAct = act;
        } catch (_) {}
      },

      retryPrice(n = 0) {
        // The server fetches the spot price in the background; pick it up when it lands.
        if (n > 5) return;
        setTimeout(async () => {
          try {
            const p = await this.getJSON("/api/portfolio");
            this.applyPortfolio(p);
            if (!p.prices_complete) this.retryPrice(n + 1);
          } catch (_) {}
        }, 1500 * (n + 1));
      },

      // ---- stop server (Settings → Sync and data) ----------------------------
      async askStopServer() {
        this.stopErr = "";
        try { const st = await this.getJSON("/api/server"); this.stopAsk = st.warnings || []; this.srvLaunchd = st.launchd; }
        catch (e) { this.stopErr = "Couldn't reach the server."; }
      },
      async stopServer() {
        this.stopBusy = true; this.stopErr = "";
        try {
          await this.send("POST", "/api/server/stop", { force: (this.stopAsk || []).length > 0 });
          this.stopAsk = null; this.settingsOpen = false; this.serverStopped = true;
        } catch (e) { this.stopErr = e.message; }
        this.stopBusy = false;
      },

      // ---- reset database (Settings → Sync and data → Danger zone) ---------
      // A backup holds everything: confirm it's you first (the fetch wrapper asks), then download.
      async downloadBackup() {
        this.backupErr = "";
        try {
          await this.send("POST", "/api/data/backup/confirm", {});
          const a = document.createElement("a");
          a.href = "/api/data/backup"; a.download = "";
          document.body.appendChild(a); a.click(); a.remove();
        } catch (e) { this.backupErr = e.message; }
      },
      async toggleAutoBackup() {
        if (!this.autoBk) return;
        this.backupErr = "";
        try { this.autoBk = await this.send("PUT", "/api/data/auto-backup", { on: !this.autoBk.on }); }
        catch (e) { this.backupErr = e.message; }
      },
      autoBkText() {
        const b = this.autoBk;
        if (!b) return "";
        if (!b.on) return `Off. Turn it on to save a copy to data/backups/ once a week, keeping the last ${b.keep}.`;
        const d = (iso) => new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
        return `Once a week to data/backups/, the last ${b.keep} kept.` + (b.latest ? ` Latest ${d(b.latest)}, next around ${d(b.next)}.` : " The first one is made shortly.");
      },
      openReset() {
        this.resetOpen = true; this.resetWord = ""; this.resetKeys = false; this.resetErr = ""; this.resetDone = "";
      },
      async doReset() {
        if (this.resetWord !== "RESET" || this.resetBusy) return;
        this.resetBusy = true; this.resetErr = "";
        try {
          const r = await this.send("POST", "/api/data/reset", { confirm: this.resetWord, remove_keys: this.resetKeys });
          this.resetOpen = false;
          this.resetDone = `Reset done. Backup saved to ${r.backup}` + (r.keys_removed ? `; ${r.keys_removed} saved key(s) removed.` : ".") + " Reloading…";
          setTimeout(() => location.replace(location.pathname), 1800);
        } catch (e) { this.resetErr = e.message; }
        this.resetBusy = false;
      },

      // ---- settings -------------------------------------------------------
      async send(method, url, body) {
        const r = await fetch(url, { method, headers: { ...H, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || `Request failed (${r.status})`);
        return data;
      },
      notify(msg) {
        this.toast = msg;
        clearTimeout(this._toastT);
        this._toastT = setTimeout(() => (this.toast = ""), 2600);
      },
      async openSettings(section) {
        if (this.helpOpen) this.closeHelp();
        if (section && this.setTabs.some((t) => t.id === section)) this.setTab = section;
        this.settingsOpen = true;
        history.replaceState(null, "", "#settings/" + this.setTab);
        document.documentElement.style.overflow = "hidden";
        await this.loadSettings();
      },
      goSettings(section) {
        this.setTab = section;
        history.replaceState(null, "", "#settings/" + section);
        this.$nextTick(() => document.querySelector(".settings-page")?.scrollTo({ top: 0, behavior: reduce ? "auto" : "smooth" }));
      },
      closeSettings() {
        if (location.hash.startsWith("#settings")) history.replaceState(null, "", location.pathname + location.search);
        this.settingsOpen = false;
        this.cancelAdd();
        this.cbEditing = false; this.editing = null;
        document.documentElement.style.overflow = "";
      },
      async loadSettings() {
        try {
          this.loadCopilot();
          this.loadPlugins();
          this.loadProperties();
          if (this.loadTrading) this.loadTrading();
          if (this.loadAssets) this.loadAssets();
          if (this.loadOwnership) this.loadOwnership();
          if (this.loadSecurity) this.loadSecurity();
          this.getJSON("/api/data/auto-backup").then((b) => (this.autoBk = b)).catch(() => {});
          this.cfg = await this.getJSON("/api/settings");
          this.syncPrefs = { ...this.cfg.sync, indexer_url: this.cfg.sync.indexer_url || "" };
        } catch (e) { this.notify("Couldn't load settings"); }
      },
      cancelAdd() {
        this.adding = false; this.formError = ""; this.newLabel = ""; this.newType = "auto"; this.newAsset = "auto";
        if (this.$refs.newKey) this.$refs.newKey.value = "";
      },
      refreshSyncStatus() {
        if (window.htmx) htmx.ajax("GET", "/ui/sync/status", { target: "#sync-status", swap: "outerHTML" });
      },
      async addAccount() {
        const field = this.$refs.newKey;
        const key = (field.value || "").trim();
        if (!key) { this.formError = "Paste a public key or address first"; return; }
        this.busy = true; this.formError = "";
        try {
          const res = await this.send("POST", "/api/settings/ledger", { key, label: this.newLabel, script_type: this.newType, asset: this.newAsset });
          this.added = res.asset;
          field.value = ""; // don't keep the key around in the page
          this.cancelAdd();
          this.notify(`${this.coinName(this.added)} account added. Syncing…`);
          await this.loadSettings();
          this.refreshSyncStatus();
          this.load();
        } catch (e) { this.formError = e.message; }
        finally { this.busy = false; }
      },
      async renameAccount(a) {
        if (this.editing !== a.id) return;
        const label = this.editLabel.trim();
        this.editing = null;
        if (!label || label === a.label) return;
        try { await this.send("PATCH", `/api/settings/ledger/${a.id}`, { label }); a.label = label; this.notify("Renamed"); }
        catch (e) { this.notify(e.message); }
      },
      async removeAccount(a) {
        this.confirmRemove = null;
        try {
          await this.send("DELETE", `/api/settings/ledger/${a.id}`);
          this.notify("Account removed. Updating…");
          await this.loadSettings();
          this.refreshSyncStatus();
          this.load();
        } catch (e) { this.notify(e.message); }
      },
      async saveCoinbase() {
        const name = this.$refs.cbName.value.trim(), key = this.$refs.cbKey.value.trim();
        if (!name || !key) { this.cbError = "Enter both the key name and the private key"; return; }
        this.busy = true; this.cbError = "";
        try {
          this.cfg.coinbase = await this.send("PUT", "/api/settings/coinbase", { key_name: name, private_key: key });
          this.$refs.cbName.value = ""; this.$refs.cbKey.value = "";
          this.cbEditing = false;
          this.notify("Coinbase key saved");
        } catch (e) { this.cbError = e.message; }
        finally { this.busy = false; }
      },
      async removeCoinbase() {
        this.confirmRemove = null;
        try { this.cfg.coinbase = await this.send("DELETE", "/api/settings/coinbase"); this.notify("Coinbase key removed"); }
        catch (e) { this.notify(e.message); }
      },
      async loadPlugins() {
        try { this.plugins = (await this.getJSON("/api/plugins")).plugins; } catch (_) {}
        try { this.aiImp = await this.getJSON("/api/book/import/ai"); } catch (_) {}
        try { this.ask = await this.getJSON("/api/assistant/status"); } catch (_) {}
        if (this.loadPhone) this.loadPhone();
        if (this.loadPlaid) this.loadPlaid();
      },
      async saveAiKey() {
        const key = (this.$refs.aiKey?.value || "").trim();
        if (!key) { this.aiErr = "Paste your Anthropic API key"; return; }
        this.busy = true; this.aiErr = "";
        try {
          this.aiImp = await this.send("PUT", "/api/settings/ai-import", { api_key: key });
          if (this.$refs.aiKey) this.$refs.aiKey.value = "";
          this.notify("API key saved");
        } catch (e) { this.aiErr = e.message; }
        finally { this.busy = false; }
      },
      async removeAiKey() {
        this.confirmRemove = null;
        try { this.aiImp = await this.send("DELETE", "/api/settings/ai-import"); this.notify("API key removed"); }
        catch (e) { this.notify(e.message); }
      },
      async saveAskKey() {
        const key = (this.$refs.askKey?.value || "").trim();
        if (!key) { this.askErr = "Paste your Anthropic API key"; return; }
        await this.saveAsk({ api_key: key });
        if (!this.askErr && this.$refs.askKey) this.$refs.askKey.value = "";
        this.aiImp.key_saved = this.ask.key_saved;
      },
      async removeAskKey() {
        this.confirmRemove = null;
        try { this.ask = await this.send("DELETE", "/api/settings/assistant/key"); this.aiImp.key_saved = false; this.notify("API key removed"); }
        catch (e) { this.notify(e.message); }
      },
      async checkAnt() {
        this.busy = true; this.askAnt = null;
        try { this.askAnt = await this.send("POST", "/api/assistant/ant-check"); }
        catch (e) { this.askAnt = { ok: false, error: e.message }; }
        finally { this.busy = false; }
      },
      // ---- one-click Anthropic sign-in: install ant, then sign in through the browser (see antsetup.py)
      antBusy() { const a = this.antSetup; return !!a && (a.install.state === "running" || a.login.state === "running"); },
      async loadAntSetup() {
        try { this.antSetup = await this.getJSON("/api/assistant/ant-setup"); } catch (_) { return; }
        this.ask.ant_found = this.antSetup.ant_found; this.ask.apache_ant = this.antSetup.apache_ant;
        if (this.antBusy()) this.pollAnt();
        else if (this.ask.ant_found && !this.askAnt) this.checkAnt();
      },
      async installAnt() {
        this.askErr = "";
        try { this.antSetup = await this.send("POST", "/api/assistant/ant-install"); this.pollAnt(); }
        catch (e) { this.askErr = e.message; }
      },
      async signInAnt() {
        // The tab is opened now, while the click still counts, so the browser doesn't block it; the page goes in
        // once ant has made the sign-in link.
        const w = window.open("", "_blank");
        this.askErr = ""; this.askAnt = null;
        try {
          this.antSetup = await this.send("POST", "/api/assistant/ant-login");
          const url = this.antSetup.login.url;
          if (w && url) { w.opener = null; w.location.href = url; } else if (w) w.close();
          this.pollAnt();
        } catch (e) { if (w) w.close(); this.askErr = e.message; }
      },
      pollAnt() {
        clearTimeout(this._antT);
        const was = this.antSetup ? { i: this.antSetup.install.state, l: this.antSetup.login.state } : {};
        const tick = async () => {
          try { this.antSetup = await this.getJSON("/api/assistant/ant-setup"); } catch (_) { return; }
          const a = this.antSetup;
          this.ask.ant_found = a.ant_found; this.ask.apache_ant = a.apache_ant;
          if (was.i === "running" && a.install.state === "done") { this.notify("ant installed"); try { this.ask = await this.getJSON("/api/assistant/status"); } catch (_) {} }
          if (was.l === "running" && a.login.state === "done") { this.notify("Signed in to Anthropic"); this.checkAnt(); try { this.ask = await this.getJSON("/api/assistant/status"); } catch (_) {} }
          was.i = a.install.state; was.l = a.login.state;
          if (this.antBusy()) this._antT = setTimeout(tick, 1500);
        };
        this._antT = setTimeout(tick, 1500);
      },
      antInstallNote() {
        const a = this.antSetup;
        if (this.ask.ant_found) return "Installed.";
        if (a && a.install.state === "running") return "Installing… this takes about a minute.";
        if (a && a.install.state === "failed") return a.install.error;
        if (this.ask.apache_ant) return "Another program called ant (Apache Ant) is installed. If the install stops, run brew uninstall ant in a terminal, then try again.";
        return "A free tool from Anthropic that keeps your sign-in. One click; takes about a minute.";
      },
      antLoginNote() {
        const a = this.antSetup;
        if (a && a.login.state === "running") return "Approve in the new tab, then come back here.";
        if (a && a.login.state === "failed") return a.login.error;
        if (this.askAnt && this.askAnt.ok) return "Signed in. Ready to ask.";
        if (!this.ask.ant_found) return "After ant is installed.";
        if (this.askAnt && this.askAnt.error && !/couldn't find/.test(this.askAnt.error)) return "Your sign-in has expired. Sign in again.";
        return "Opens Anthropic in a new tab. New to it? Create a free account there and add credits.";
      },
      async saveAsk(fields) {
        this.busy = true; this.askErr = "";
        try { this.ask = await this.send("PUT", "/api/settings/assistant", fields); this.notify(fields.api_key ? "API key saved" : "Saved"); if (fields.auth) this.askAnt = null; }  // the sign-in panel checks itself when it appears (loadAntSetup)
        catch (e) { this.askErr = e.message; try { this.ask = await this.getJSON("/api/assistant/status"); } catch (_) {} }
        finally { this.busy = false; }
      },
      async saveAiModel() {
        this.busy = true; this.aiErr = "";
        try { this.aiImp = await this.send("PUT", "/api/settings/ai-import", { model: this.aiImp.model || "" }); this.notify("Model saved"); }
        catch (e) { this.aiErr = e.message; }
        finally { this.busy = false; }
      },
      toggleFold(k) {
        this.fold = { ...this.fold, [k]: !this.fold[k] };
        try { localStorage.setItem("coldbook:fold", JSON.stringify(this.fold)); } catch (_) {}
      },
      pluginAsk(pl) {
        const want = pl.enabled ? "off" : "on";
        this.pluginOpen = { ...this.pluginOpen, [pl.id]: this.pluginOpen[pl.id] === want ? null : want };
      },
      pluginOffNote(pl) {
        return ({
          ai_import: "Turn off AI import? Your API key stays saved until you remove it.",
          assistant: "Turn off Ask Coldbook? The Ask button goes away. Your API key and past conversations stay until you remove them.",
          plaid: "Turn off Plaid? Syncing stops. Linked banks, their keys and their accounts stay until you remove them.",
          copilot_money: "Turn off Copilot Money? Everything it read is removed from Coldbook. Copilot itself isn't touched.",
          phone_access: "Turn off phone access? Sharing stops and every address except this computer is turned away.",
        })[pl.id] || `Turn off ${pl.name}?`;
      },
      async setPlugin(pl, on) {
        this.pluginOpen = { ...this.pluginOpen, [pl.id]: null };
        this.busy = true;
        try {
          this.plugins = (await this.send("PUT", `/api/plugins/${pl.id}`, { enabled: on, acknowledged: !!this.pluginAck[pl.id] })).plugins;
          this.pluginAck[pl.id] = false;
          this.notify(on ? `${pl.name} plugin is on` : `${pl.name} plugin is off`);
          if (pl.id === "ai_import") this.aiImp = await this.getJSON("/api/book/import/ai");
          else if (pl.id === "assistant") { this.ask = await this.getJSON("/api/assistant/status"); if (on || document.querySelector(".ask-fab")) setTimeout(() => location.reload(), 900); }
          else if (pl.id === "phone_access") await this.loadPhone();
          else if (pl.id === "plaid") await this.loadPlaid();
          else await Promise.all([this.loadCopilot(), this.loadNetworth()]);
        } catch (e) { this.notify(e.message); }
        finally { this.busy = false; }
      },
      async loadCopilot() {
        if (CA) return;
        try { this.cp = await this.getJSON("/api/copilot"); } catch (_) {}
      },
      // ---- Settings → Country ----
      async saveCountry() {
        this.regBusy = true; this.regErr = "";
        try {
          await this.send("PUT", "/api/region", { code: this.regPick });
          location.replace("/"); // every page is drawn for one country, so start again from Home
        } catch (e) { this.regErr = e.message; this.regBusy = false; }
      },
      async setCpAutoOpen(on) {
        this.busy = true;
        try {
          this.cp = await this.send("PUT", "/api/copilot/auto-open", { enabled: on });
          this.notify(on ? "Copilot opens before each sync" : "Copilot is no longer opened for you");
        } catch (e) { this.notify(e.message); }
        finally { this.busy = false; }
      },
      async setCpTransactions(on) {
        this.busy = true;
        try {
          this.cp = await this.send("PUT", "/api/copilot/transactions", { enabled: on });
          this.notify(on ? "Bringing in your Copilot transactions…" : "Copilot transactions removed. Your notes on them are kept.");
          if (on) this.refreshSyncStatus();
        } catch (e) { this.notify(e.message); }
        finally { this.busy = false; }
      },
      get cpTxHeadline() {
        const r = this.cp.tx_report;
        if (!r || r.imported == null) return "";
        const n = r.imported, k = (r.accounts || []).length;
        const span = r.earliest ? `, from ${this.dOnly(r.earliest)} to ${this.dOnly(r.latest)}` : "";
        const kept = r.kept ? ` ${r.kept.toLocaleString()} of them are older than what Copilot keeps on this Mac, and stay here.` : "";
        return `${n.toLocaleString()} transaction${n === 1 ? "" : "s"} in ${k} account${k === 1 ? "" : "s"}${span}.${kept}`;
      },
      // ---- Older history from a Copilot export (app/plugins/copilot_money/history.py) ----
      cph: null,
      async cphPick(ev) {
        const file = ev.target.files && ev.target.files[0];
        ev.target.value = "";
        if (!file) return;
        this.cph = { busy: true, err: "", plan: null, map: {}, done: null };
        try {
          const r = await fetch(`/api/book/copilot-history/inspect?name=${encodeURIComponent(file.name)}`,
            { method: "POST", headers: { ...H, "Content-Type": "application/octet-stream" }, body: file });
          const d = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
          const map = {};
          for (const a of d.accounts) map[a.key] = String(a.target);
          this.cph = { busy: false, err: "", plan: d, map, done: null };
        } catch (e) { this.cph = { busy: false, err: e.message, plan: null, map: {}, done: null }; }
      },
      async cphRecount() {
        const c = this.cph;
        if (!c || !c.plan) return;
        try {
          const d = await this.send("POST", "/api/book/copilot-history/counts", { token: c.plan.token, mapping: c.map });
          const by = Object.fromEntries(d.accounts.map((a) => [a.key, a]));
          for (const a of c.plan.accounts) Object.assign(a, { new: by[a.key].new, already: by[a.key].already });
        } catch (e) { c.err = e.message; }
      },
      get cphNew() {
        const c = this.cph;
        if (!c || !c.plan) return 0;
        return c.plan.accounts.reduce((n, a) => n + (c.map[a.key] === "skip" ? 0 : a.new), 0);
      },
      async cphRun() {
        const c = this.cph;
        if (!c || !c.plan || c.busy) return;
        c.busy = true; c.err = "";
        try {
          const d = await this.send("POST", "/api/book/copilot-history/run", { token: c.plan.token, mapping: c.map });
          this.cph = { busy: false, err: "", plan: null, map: {}, done: d };
          this.notify(`Imported ${d.new.toLocaleString()} older transaction${d.new === 1 ? "" : "s"} from Copilot`);
          await this.loadCopilot();
        } catch (e) { c.err = e.message; c.busy = false; }
      },
      cphCancel() { this.cph = null; },
      get cpTxSkipped() {
        const r = this.cp.tx_report;
        if (!r || !r.skipped) return "";
        const parts = Object.entries(r.skipped).filter(([, n]) => n > 0)
          .map(([k, n]) => `${(r.reasons || {})[k] || k}: ${n.toLocaleString()}`);
        return parts.length ? "Left out. " + parts.join(". ") + "." : "";
      },
      async toggleCopilot(a) {
        const next = !a.included;
        a.included = next; // instant feedback; reverted if the server says no
        try {
          await this.send("PUT", `/api/copilot/accounts/${encodeURIComponent(a.id)}`, { included: next });
          await Promise.all([this.loadCopilot(), this.loadNetworth()]);
        } catch (e) { a.included = !next; this.notify(e.message); }
      },
      // ---- properties ----------------------------------------------------
      async loadProperties() {
        try { this.propData = await this.getJSON("/api/properties"); } catch (_) {}
      },
      parseMoney(v) {
        const n = parseFloat(String(v ?? "").replace(/[$,\s]/g, ""));
        return Number.isFinite(n) && n > 0 ? n : null;
      },
      usdShort(v) { if (this.discreet) return "$" + MASK; return v >= 1e6 ? "$" + (v / 1e6).toFixed(2) + "M" : v >= 1e3 ? "$" + Math.round(v / 1e3) + "K" : usd0.format(v); },
      rcSubjectText(h) {
        const x = h.rentcast_subject || {};
        const parts = [x.beds && `${x.beds} bd`, x.baths && `${x.baths} ba`, x.sqft && `${intFmt.format(x.sqft)} sq ft`].filter(Boolean);
        const comps = x.comps ? ` against ${x.comps} nearby sales` + (x.comp_median_sqft ? ` (typical ${intFmt.format(x.comp_median_sqft)} sq ft)` : "") : "";
        return `RentCast valued it as ${parts.join(" · ") || "unknown size"}${x.used_your_details ? " (your details)" : " (public records)"}${comps}.`;
      },
      rcMismatch(h) {
        const x = h.rentcast_subject;
        return !!(x && h.sqft && x.sqft && !x.used_your_details && x.sqft < h.sqft * 0.85);
      },
      async loadMetros() {
        if (this.metros.length) return;
        try { this.metros = (await this.getJSON("/api/properties/metros")).metros; } catch (_) {}
      },
      async setCounted(h, e) {
        try { await this.send("PUT", `/api/properties/${h.id}/sources/${e.key}`, { counted: !e.counted }); await this.propChanged(); }
        catch (err) { this.notify(err.message); }
      },
      async propChanged() { await this.loadProperties(); this.loadNetworth(); },
      async addProperty() {
        this.propError = "";
        if (!this.propNew.label.trim()) { this.propError = "Give the property a name"; return; }
        this.busy = true;
        try {
          const h = await this.send("POST", "/api/properties", { label: this.propNew.label, address: this.propNew.address || null });
          this.propNew = { label: "", address: "" }; this.propAdding = false; this.propOpen = h.id;
          this.notify("Property added");
          await this.propChanged();
        } catch (e) { this.propError = e.message; }
        finally { this.busy = false; }
      },
      async editProperty(h, patch) {
        try { await this.send("PATCH", `/api/properties/${h.id}`, patch); await this.propChanged(); this.notify("Saved"); }
        catch (e) { this.notify(e.message); await this.loadProperties(); }
      },
      async deleteProperty(h) {
        this.confirmRemove = null;
        try { await this.send("DELETE", `/api/properties/${h.id}`); this.notify("Property removed"); await this.propChanged(); }
        catch (e) { this.notify(e.message); }
      },
      async addEstimate(h) {
        const value = this.parseMoney(this.estNew.value);
        if (!value) { this.notify("Enter the estimate's value"); return; }
        try {
          await this.send("POST", `/api/properties/${h.id}/estimates`, { source: this.estNew.source, value });
          this.estNew.value = ""; this.notify(`${this.estNew.source} estimate added`);
          await this.propChanged();
        } catch (e) { this.notify(e.message); }
      },
      async deleteEstimate(h, e) {
        try { await this.send("DELETE", `/api/properties/${h.id}/estimates/${e.id}`); await this.propChanged(); }
        catch (err) { this.notify(err.message); }
      },
      async addTaxBill(h) {
        const year = parseInt(this.taxNew.year, 10), amount = this.parseMoney(this.taxNew.amount);
        if (!year || !amount) { this.notify("Enter the year and the tax for that year"); return; }
        try {
          await this.send("POST", `/api/properties/${h.id}/taxes`, { year, amount });
          this.taxNew = { year: String(year - 1), amount: "" }; this.notify(`${year} tax bill saved`);
          await this.propChanged();
        } catch (e) { this.notify(e.message); }
      },
      async deleteTaxBill(h, y) {
        try { await this.send("DELETE", `/api/properties/${h.id}/taxes/${y.year}`); await this.propChanged(); }
        catch (e) { this.notify(e.message); }
      },
      async checkTaxRecord(h) {
        try {
          const r = await this.send("POST", `/api/properties/${h.id}/taxes/check`);
          this.notify(r.costs.error || "Tax record checked");
          await this.propChanged();
        } catch (e) { this.notify(e.message); }
      },
      costOrNull(v) {  // 0 is an answer here ("there is none"), empty isn't
        const s = String(v ?? "").replace(/[$,\s]/g, ""), n = parseFloat(s);
        return s && Number.isFinite(n) && n >= 0 ? n : null;
      },
      foundText(p, what) {
        if (!p) return `No ${what} payments found among your transactions.`;
        return `Found ${p.count} ${p.count === 1 ? "payment" : "payments"} to ${p.payees.join(", ")}, the last on ${this.shortDay(p.last.date)}` + (p.year ? `: ${this.usd(p.year, 0)} over a year.` : ". None lately.")
          + (p.match_missed ? " Your words above match no payee, so these come from the usual ones." : "");
      },
      shortDay(iso) { return new Date(iso + "T12:00").toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }); },
      async refreshRentcast(h) {
        try { await this.send("POST", `/api/properties/${h.id}/rentcast`); this.notify("RentCast checked"); await this.propChanged(); }
        catch (e) { this.notify(e.message); }
      },
      async saveRentcast() {
        const key = (this.$refs.rcKey?.value || "").trim();
        if (!key) { this.rcError = "Paste your RentCast API key"; return; }
        this.busy = true; this.rcError = "";
        try {
          this.propData.rentcast = await this.send("PUT", "/api/settings/rentcast", { api_key: key });
          this.$refs.rcKey.value = "";
          this.notify("RentCast key saved. Checking estimates…");
          this.refreshSyncStatus();
        } catch (e) { this.rcError = e.message; }
        finally { this.busy = false; }
      },
      async saveBlockscout() {
        const key = (this.$refs.bsKey?.value || "").trim();
        if (!key) { this.bsError = "Paste your Blockscout API key"; return; }
        this.busy = true; this.bsError = "";
        try {
          this.cfg.blockscout = await this.send("PUT", "/api/settings/blockscout", { key });
          this.$refs.bsKey.value = "";
          this.notify("Blockscout key saved. Syncing Ethereum…");
          this.refreshSyncStatus();
        } catch (e) { this.bsError = e.message; }
        finally { this.busy = false; }
      },
      async removeBlockscout() {
        this.confirmRemove = null;
        try { this.cfg.blockscout = await this.send("DELETE", "/api/settings/blockscout"); this.notify("Blockscout key removed"); }
        catch (e) { this.notify(e.message); }
      },
      async removeRentcast() {
        this.confirmRemove = null;
        try { this.propData.rentcast = await this.send("DELETE", "/api/settings/rentcast"); this.notify("RentCast key removed"); }
        catch (e) { this.notify(e.message); }
      },

      async enableCopilot() {
        this.busy = true;
        try {
          this.cp = await this.send("PUT", "/api/settings/copilot");
          this.notify("Reading your Copilot accounts…");
          this.refreshSyncStatus();
          this.loadNetworth();
        } catch (e) { this.notify(e.message); }
        finally { this.busy = false; }
      },
      async disconnectCopilot() {
        this.confirmRemove = null;
        try {
          this.cp = { ...(await this.send("DELETE", "/api/settings/copilot")), accounts: [] };
          this.cpDetails = "";
          this.notify("Copilot data removed from the dashboard");
          this.loadNetworth();
        } catch (e) { this.notify(e.message); }
      },
      async toggleCpDetails() {
        if (this.cpDetails) { this.cpDetails = ""; return; }
        try {
          const d = await this.getJSON("/api/copilot/details");
          this.cpDetails = Object.keys(d).length ? JSON.stringify(d, null, 2) : "No sync yet";
        } catch (_) { this.cpDetails = "Couldn't load details"; }
      },

      async saveSync() {
        this.syncError = "";
        try {
          await this.send("PUT", "/api/settings/sync", { ...this.syncPrefs, indexer_url: this.syncPrefs.indexer_url || null });
          this.notify("Sync settings saved");
        } catch (e) { this.syncError = e.message; }
      },

      // ---- discreet view ---------------------------------------------------
      setDiscreet(on, save = true) {
        this.discreet = on;
        document.documentElement.classList.toggle("discreet", on);
        if (save) localStorage.setItem("discreet", on ? "1" : "0");
      },
      setTheme(t) {
        this.theme = t;
        if (window.CDTheme) window.CDTheme.set(t);
      },
      toggleDiscreet() {
        this.setDiscreet(!this.discreet);
        this.notify(this.discreet ? "Discreet view on: amounts hidden" : "Discreet view off");
      },

      // ---- formatting -----------------------------------------------------
      relTime(iso) { return iso ? relTime(iso) : ""; },
      usd(v, d = 2) { return v == null ? "—" : this.discreet ? (v < 0 ? "-$" : "$") + MASK : (d === 0 ? usd0 : usd2).format(v); },
      usdMain(v) { if (this.discreet) return "$" + MASK; const s = usd2.format(v ?? 0); return s.slice(0, -3); },
      usdCents(v) { return this.discreet ? "" : usd2.format(v ?? 0).slice(-3); },
      price(v) { return v == null ? "—" : v >= 100 ? usd0.format(v) : v >= 1 ? usd2.format(v) : "$" + v.toPrecision(3); },
      coinAmt(v, code) {
        if (this.discreet) return MASK;
        const d = DISPLAY[code] ?? 8;
        return new Intl.NumberFormat("en-US", { minimumFractionDigits: Math.min(d, 2), maximumFractionDigits: d }).format(v ?? 0);
      },
      coinName(code) { return this.assetOf(code)?.name || (this.cfg?.assets || []).find((a) => a.code === code)?.name || code; },
      // Coin cards actually shown. With "Hide empty accounts" on, a coin whose every account (Ledger and
      // Coinbase) is at 0 drops out, and comes back by itself as soon as any of them holds something.
      isEmptyCoin(a) {
        const held = (a.accounts || []).some((x) => Number(x.full_amount ?? x.amount) > 0)
          || this.cbCoinRows(a).some((r) => Number(r.full ?? r.amount) > 0);
        return !held;
      },
      get cardAssets() {
        const all = this.p.assets || [];
        return this.hideZero ? all.filter((a) => !this.isEmptyCoin(a) || this.coinFilter === a.code) : all;
      },
      get hiddenEmpty() {
        if (!this.hideZero) return { coins: 0, accounts: 0 };
        let coins = 0, accounts = 0;
        for (const a of this.p.assets || []) {
          if (this.isEmptyCoin(a)) coins++;
          else accounts += (a.accounts || []).filter((x) => (this.view === "all" || x.shown) && !(Number(x.full_amount ?? x.amount) > 0)).length;
        }
        return { coins, accounts };
      },
      setHideZero(on) { this.hideZero = on; localStorage.setItem("hideZero", on ? "1" : "0"); },
      assetOf(code) { return (this.p.assets || []).find((a) => a.code === code); },
      colorOf(code) {
        return this.assetOf(code)?.color || (this.cfg?.assets || []).find((a) => a.code === code)?.color || "#a1a1aa";
      },
      pct(v) { return v == null ? "" : (v * 100 < 1 && v > 0 ? "<1" : Math.round(v * 100)) + "%"; },
      usdSigned(v) { return v == null ? "—" : (v > 0 ? "+" : v < 0 ? "−" : "") + (this.discreet ? "$" + MASK : usd2.format(Math.abs(v))); },
      fmtSats(n) { return this.discreet ? MASK : intFmt.format(n ?? 0); },
      fmtDate(iso) { return iso ? dateFmt.format(new Date(iso)) : ""; },
      signedAmt(t) { const d = t.delta; return (d > 0 ? "+" : d < 0 ? "−" : "") + this.coinAmt(Math.abs(d), t.asset); },
      fee(t) {
        if (!t.fee) return "—";
        if (SATS.has(t.asset)) return this.fmtSats(Math.round(t.fee * 1e8)) + " sat";
        return this.coinAmt(t.fee, t.asset) + " " + t.asset;
      },
      label(t) { return LABEL[t.tx_type] || t.tx_type; },
      sourceLabel(s) { return s === "ledger" ? "Ledger" : s === "coinbase" ? "Coinbase" : s; },
      icon(t) { return ICONS[KIND[t.tx_type] || "out"]; },
      badgeClass(t) { return "badge-" + (KIND[t.tx_type] || "out"); },
      get accountCount() { return (this.p.assets || []).reduce((n, a) => n + a.accounts.filter((x) => this.view === "all" || x.shown).length, 0); },
      get summary() {
        const n = (this.p.assets || []).length, a = this.accountCount, t = this.txs.length;
        if (!n) return "";
        return [`${n} ${n === 1 ? "coin" : "coins"}`, `${a} ${a === 1 ? "account" : "accounts"}`, `${intFmt.format(t)} ${t === 1 ? "transaction" : "transactions"}`].join(" · ");
      },
      get hasCrypto() { return !!this.p.configured.crypto; },
      // Nothing to show at all. The setup guide's card covers it until that is hidden.
      get homeEmpty() {
        return this.loaded && this.guideReady && !(this.guide && this.guide.show) && !this.hasCrypto && !!this.nw && !this.nw.copilot.connected
          && !(this.nw.manual || []).length && !(this.nw.ledger || []).length && !((this.nw.metals || {}).by_metal || []).length;
      },
      get allocation() { return this.p.allocation || []; },
      get nwAssets() {
        const parts = (this.nw?.breakdown || []).filter((b) => !b.liability && b.usd > 0);
        const sum = parts.reduce((t, b) => t + b.usd, 0);
        return sum ? parts.map((b) => ({ ...b, share: b.usd / sum })) : [];
      },
      nwAccounts(cat) {
        const rows = this.nwAccountsAll(cat);
        // Mine view: accounts that aren't yours drop out; shared ones carry a small "Acme LLC 50%" tag.
        return this.view === "all" ? rows : rows.filter((r) => r.own?.shown !== false);
      },
      nwAccountsAll(cat) {
        if (cat === "crypto") {
          const rows = (this.p.assets || []).filter((a) => a.usd).map((a) => ({ id: a.code, name: a.name, institution: "", value: a.usd, included: true }));
          const cb = this.p.coinbase;
          if (cb && cb.cash_usd + cb.other_usd > 0) rows.push({ id: "CASH", name: "Coinbase cash & other", institution: "", value: cb.cash_usd + cb.other_usd, included: true });
          return rows;
        }
        const manual = (this.nw?.manual || []).filter((m) => m.category === cat)
          .map((m) => ({ id: "m" + m.id, name: m.name, institution: m.stale ? "Needs updating · " + this.manAge(m) : this.manAge(m), value: m.value, included: m.counted, stale: m.stale, own: m.key ? m : null }));
        // Accounts kept on the Accounts page: shown like manual accounts; ones left out of the total are dimmed.
        const kept = (this.nw?.ledger || []).filter((a) => a.category === cat)
          .map((a) => ({ id: "l" + a.id, name: a.name, institution: a.in_net_worth ? (a.institution || "") : a.currency !== HOME ? a.currency + ", not in the total" : "Not counted",
                         value: a.currency === HOME ? a.value : null, included: a.in_net_worth, own: a.key ? a : null }));
        if (cat === "metals") return (this.nw?.metals?.by_metal || []).map((b) => ({ id: "x" + b.metal, name: b.label, institution: this.oz(b.fine_oz) + " pure", value: b.value_usd, included: true, own: this.nw.metals.ownership || null }));
        const accts = (this.nw?.accounts || []).filter((a) => a.category === cat).map((a) => ({ ...a, own: a.key ? a : null })).concat(manual, kept);
        if (cat !== "property") return accts;
        const homes = (this.nw?.properties || []).map((h) => ({ id: "p" + h.id, name: h.label, institution: h.method, value: h.value, included: true, own: h.key ? h : null }));
        return homes.concat(accts);
      },
      get excludedNote() {
        const ex = this.nw?.copilot.excluded || [];
        if (!ex.length) return "";
        // Accounts you switched off are named in full (a debt left out can hide a big number); duplicates are summarized.
        const off = ex.filter((a) => !a.auto_excluded);
        const auto = ex.length - off.length;
        const parts = [];
        if (off.length) parts.push("Not counted: " + off.map((a) => a.liability ? `${a.name} (${this.usd(a.value)})` : a.name).join(", ") + ".");
        if (auto) parts.push(`${auto} Coinbase or crypto wallet account${auto > 1 ? "s" : ""} in Copilot ${auto > 1 ? "are" : "is"} left out because this app syncs ${auto > 1 ? "them" : "it"} directly, so nothing is counted twice.`);
        return parts.join(" ");
      },
      get cpSummary() {
        const n = this.cp.accounts.length, on = this.cp.accounts.filter((a) => a.included).length;
        if (!n) return this.cp.error ? "Last read failed" : "Accounts appear after the next sync";
        const at = this.cp.refreshed_at;
        const asOf = at ? ` · refreshed ${relTime(at)}` : this.cp.data_as_of ? ` · balances ${relTime(this.cp.data_as_of)}` : "";
        return `${on} of ${n} accounts counted${asOf}`;
      },
      get hasSources() { return this.txs.some((t) => t.source === "coinbase") && this.txs.some((t) => t.source === "ledger"); },
      get cbItems() { return (this.cbTab === "purchases" ? this.cb.items : this.cbAct).slice(0, this.cbLimit); },
      get cbCount() { return (this.cbTab === "purchases" ? this.cb.items : this.cbAct).length; },
      cbAmt(r) {
        const d = DISPLAY[r.currency] ?? (r.currency === "USD" ? 2 : 6);
        const v = Math.abs(r.amount);
        return (r.amount > 0 ? "+" : r.amount < 0 ? "−" : "") + new Intl.NumberFormat("en-US", { minimumFractionDigits: Math.min(d, 2), maximumFractionDigits: d }).format(v);
      },
      cbLabel(r) {
        if (r.side) return r.type === "trade" ? (r.side === "BUY" ? "Converted to" : "Converted from") : r.side === "BUY" ? "Bought" : "Sold";
        return { send: r.amount < 0 ? "Sent" : "Received", receive: "Received", fiat_deposit: "Deposited", fiat_withdrawal: "Withdrew",
                 staking_transfer: "Staked", unstaking_transfer: "Unstaked", earn_payout: "Rewards", incentives_rewards_payout: "Rewards",
                 interest: "Interest", subscription: "Subscription" }[r.type] || r.title || r.type;
      },
      cbIcon(r) { return ICONS[r.side === "BUY" ? "buy" : r.amount > 0 ? "in" : "out"]; },
      cbBadge(r) { return "badge-" + (r.side === "BUY" ? "buy" : r.amount > 0 ? "in" : "out"); },
      gain(c) { return c.avg_buy_usd && c.price_usd ? (c.price_usd - c.avg_buy_usd) / c.avg_buy_usd : null; },
      setSrc(f) {
        if (f === this.srcFilter) return;
        withTransition(async () => { this.srcFilter = f; this.expanded = null; await this.$nextTick(); });
      },
      setCbTab(t) {
        if (t === this.cbTab) return;
        withTransition(async () => { this.cbTab = t; this.cbLimit = 25; await this.$nextTick(); });
      },
      accountLine(a) {
        if (a.coinbase_amount) {
          const parts = [];
          if (a.accounts.length) parts.push("Ledger " + this.coinAmt(a.ledger_amount, a.code));
          parts.push("Coinbase " + this.coinAmt(a.coinbase_amount, a.code));
          return parts.join(" · ");
        }
        if (!a.accounts.length) return "Not synced yet";
        const types = [...new Set(a.accounts.map((x) => x.account_type).filter(Boolean))];
        if (a.accounts.length === 1) return types[0] === "Address" ? a.accounts[0].first_address : (types[0] || "") + " account";
        return `${a.accounts.length} accounts` + (types.length && types[0] !== "Address" ? " · " + types.join(", ") : "");
      },
      get newCoin() { return (this.cfg?.assets || []).find((c) => c.code === this.newAsset); },
      get newKind() { return this.newCoin?.kind || "auto"; },
      get newScriptChoices() {
        return this.newCoin?.script_choices || (this.cfg?.assets || []).find((c) => c.code === "BTC")?.script_choices || [];
      },
      get newPlaceholder() {
        return { BTC: "xpub6…  or  js:2:bitcoin:xpub6…:native_segwit", LTC: "Ltub…/xpub6…  or  js:2:litecoin:…", ETH: "0x…", SOL: "e.g. 7Np41oeYqPef…", XRP: "r…" }[this.newAsset]
          || "xpub6…, 0x…, r…, a Solana address, or js:2:bitcoin:…";
      },
      get newHint() {
        if (this.newCoin) return this.newCoin.hint + (this.newKind === "xpub" ? ". Public keys only; private keys are refused." : ". Addresses are public; no key needed.");
        return "Pick a coin, or paste and we'll tell from its shape. Private keys are always refused.";
      },
      get txCoins() { return (this.p.assets || []).map((a) => a.code).filter((c) => this.txs.some((t) => t.asset === c)); },
      get chartCoins() { return (this.p.assets || []).map((a) => a.code).filter((c) => this.hist[c]); },
      get series() { return (this.coin && this.hist[this.coin]) || []; },
      get chartColor() { return this.colorOf(this.coin); },

      // ---- table ----------------------------------------------------------
      get rows() {
        const q = this.q.trim().toLowerCase();
        let r = this.txs.filter((t) => (this.coinFilter === "all" || t.asset === this.coinFilter)
          && (this.srcFilter === "all" || t.source === this.srcFilter));
        r = r.filter((t) => this.filter === "all" || KIND[t.tx_type] === this.filter || (this.filter === "in" && t.tx_type === "BUY"));
        if (q) r = r.filter((t) => [t.tx_hash, t.notes, this.label(t), t.asset, this.coinName(t.asset), String(t.amount), this.fmtDate(t.timestamp_utc)].join(" ").toLowerCase().includes(q));
        const k = this.sortKey, dir = this.sortDir === "asc" ? 1 : -1;
        return [...r].sort((a, b) => {
          const va = a[k] ?? -Infinity, vb = b[k] ?? -Infinity;
          return (va > vb ? 1 : va < vb ? -1 : 0) * dir;
        });
      },
      get visible() { return this.rows.slice(0, this.limit); },
      setFilter(f) {
        if (f === this.filter) return;
        withTransition(async () => { this.filter = f; this.expanded = null; await this.$nextTick(); });
        this.$nextTick(() => this.movePill());
      },
      sortBy(k) {
        withTransition(async () => {
          if (this.sortKey === k) this.sortDir = this.sortDir === "asc" ? "desc" : "asc";
          else { this.sortKey = k; this.sortDir = "desc"; }
          await this.$nextTick();
        });
      },
      arrow(k) { return this.sortKey === k ? (this.sortDir === "asc" ? "↑" : "↓") : ""; },
      movePill() {
        const seg = this.$refs.seg;
        const btn = seg?.querySelector(`[data-f="${this.filter}"]`);
        if (!btn) return;
        this.pillStyle = `left:${btn.offsetLeft}px;width:${btn.offsetWidth}px`;
      },

      // ---- chart ----------------------------------------------------------
      measure() {
        const el = this.$refs.chart;
        if (el) { this.cw = Math.max(200, el.clientWidth); this.ch = el.clientHeight; }
      },
      get pts() {
        if (!this.series.length) return [];
        const t0 = new Date(this.series[0].t).getTime();
        const t1 = Math.max(Date.now(), t0 + 1);
        const max = this.yMax;
        const pad = 8;
        const x = (t) => ((new Date(t).getTime() - t0) / (t1 - t0)) * this.cw;
        const y = (v) => this.ch - pad - (v / max) * (this.ch - pad * 2);
        return this.series.map((h) => ({ x: x(h.t), y: y(h.v), v: h.v, t: h.t })).concat([
          { x: this.cw, y: y(this.series[this.series.length - 1].v), v: this.series[this.series.length - 1].v, t: new Date().toISOString(), now: true },
        ]);
      },
      get linePath() {
        // Balance changes in steps, so draw a step-after line.
        const p = this.pts;
        if (!p.length) return "";
        let d = `M0 ${this.ch - 8} L${p[0].x} ${this.ch - 8} L${p[0].x} ${p[0].y}`;
        for (let i = 1; i < p.length; i++) d += ` L${p[i].x} ${p[i - 1].y} L${p[i].x} ${p[i].y}`;
        return d;
      },
      get areaPath() {
        const d = this.linePath;
        return d ? `${d} L${this.cw} ${this.ch} L0 ${this.ch} Z` : "";
      },
      get lineLen() {
        const p = this.pts;
        let len = 0;
        for (let i = 1; i < p.length; i++) len += Math.abs(p[i].x - p[i - 1].x) + Math.abs(p[i].y - p[i - 1].y);
        return Math.ceil(len + this.ch * 2 + 10);
      },
      get gridSvg() {
        return this.grid.map((g) =>
          `<line x1="0" x2="${this.cw}" y1="${g.y}" y2="${g.y}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="2 4"/>` +
          `<text x="2" y="${g.y - 6}" text-anchor="start" fill="#71717a" font-size="11" style="font-variant-numeric:tabular-nums">${g.label}</text>`
        ).join("");
      },
      get yStep() {
        // "Nice" tick step (1, 2, 2.5, 5 × 10^n) giving about 4 gridlines.
        const peak = Math.max(...this.series.map((h) => h.v), 1e-8);
        const raw = peak / 4, p10 = Math.pow(10, Math.floor(Math.log10(raw)));
        return [1, 2, 2.5, 5, 10].map((m) => m * p10).find((v) => v >= raw);
      },
      get yMax() {
        const peak = Math.max(...this.series.map((h) => h.v), 1e-8);
        return Math.ceil((peak * 1.08) / this.yStep) * this.yStep;
      },
      get grid() {
        if (!this.series.length) return [];
        const out = [], step = this.yStep, max = this.yMax;
        const dec = Math.max(0, -Math.floor(Math.log10(step)) + (step % (Math.pow(10, Math.floor(Math.log10(step)))) ? 1 : 0));
        for (let v = step; v < max + 1e-12; v += step) {
          out.push({ y: this.ch - 8 - (v / max) * (this.ch - 16), label: v.toFixed(Math.min(dec, 8)) + " " + this.coin });
        }
        return out;
      },
      chartMove(e) {
        const p = this.pts.filter((q) => !q.now);
        if (!p.length) return;
        const x = e.clientX - this.$refs.chart.getBoundingClientRect().left;
        let best = p[0];
        for (const q of p) if (q.x <= x) best = q;
        this.hover = best;
      },
    }));
  });
})();
