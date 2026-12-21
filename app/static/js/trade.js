/* Trading UI (Phase 3): buys, recurring buys, Coinbase deposit addresses, sends to the Ledger, and
   the Coinbase key / limit settings. Merged into the "dash" Alpine component (see app.js).
   Talks only to this local server; keys are write-only and never come back to the page. */
(() => {
  const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  const STATUS = { working: "Working", filled: "Filled", partial: "Partly filled", cancelled: "Cancelled", failed: "Failed",
                   pending: "Sending", completed: "Sent" };
  const timeFmt = new Intl.DateTimeFormat(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  const ord = (n) => n + (["th", "st", "nd", "rd"][((n % 100) - 20) % 10] || ["th", "st", "nd", "rd"][n % 100] || "th");

  window.TradeMixin = () => ({
    trOpen: false, tr: null, trTab: "buy", trBusy: false, trErr: "", trAck: false,
    buy: { asset: "BTC", funding: "USD", amount: "5", mode: "maker", fallback: "market", portfolio: "primary" }, buyQuote: null, buyLeft: 0,
    dcaAdding: false,
    dcaForm: { asset: "BTC", funding: "USD", portfolio: "primary", amount_usd: "25", frequency: "weekly", weekday: 0, day_of_month: 1, time: "09:00", mode: "maker", fallback: "market" },
    recvAsset: "BTC", recvAddr: null, xferPort: "primary",
    snd: { asset: "BTC", amount: "", account: "", entity: "" }, sndDest: [], sndMovedIn: {}, sndBal: null, sndQuote: null, sndChecked: false,
    sndOwners: null, sndMoved: false, sndFee: null, sndShort: false,
    keyEdit: { trade: false, transfer: false, personal_view: false, personal_trade: false, personal_transfer: false,
               business_view: false, business_trade: false, business_transfer: false },
    keyErr: { trade: "", transfer: "", personal_view: "", personal_trade: "", personal_transfer: "",
              business_view: "", business_trade: "", business_transfer: "" },
    mv: { source: "primary", target: "personal", currency: "USD", amount: "", note: "" }, mvConfirm: false, mvIdem: "",
    limForm: { max_order_usd: 500, max_day_usd: 1000, maker_window_min: 10, max_send_usd: 5000, max_send_day_usd: 10000 }, limLoaded: false, exForm: { cash_usd: "", crypto_usd: "" }, limErr: "",

    // ---- loading ----------------------------------------------------------
    async openTrade(tab) {
      if (document.documentElement.dataset.region === "CA") return; // no Coinbase in the Canadian version
      this.trOpen = true; this.trErr = "";
      if (tab) this.trTab = tab;
      document.documentElement.style.overflow = "hidden";
      await this.loadTrading();
      if (this.trTab === "send") this.loadDest();
      clearInterval(this._trPoll);
      this._trPoll = setInterval(() => {
        if (!this.trOpen) return clearInterval(this._trPoll);
        if ((this.tr?.orders || []).some((o) => o.status === "working") || (this.tr?.sends || []).some((x) => x.status === "pending")) this.loadTrading();
      }, 15000);
    },
    closeTrade() {
      this.trOpen = false; this.buyQuote = null; this.sndQuote = null; this.sndChecked = false; this.recvAddr = null;
      clearInterval(this._trPoll); clearInterval(this._quoteT);
      document.documentElement.style.overflow = "";
    },
    async loadTrading() {
      if (document.documentElement.dataset.region === "CA") return;
      try {
        this.tr = await this.getJSON("/api/trading");
        if (!this.trPorts().some((p) => p.id === this.buy.portfolio)) this.buy.portfolio = this.trPorts()[0]?.id || "primary";
        if (!this.trPorts().some((p) => p.id === this.dcaForm.portfolio)) this.dcaForm.portfolio = this.trPorts()[0]?.id || "primary";
        if (!this.trXferPorts().some((p) => p.id === this.xferPort)) this.xferPort = this.trXferPorts()[0]?.id || "primary";
        if (!this.limLoaded) { this.limForm = { ...this.limForm, ...this.tr.limits, ...this.tr.send_limits }; this.limLoaded = true; }
        this.exForm = { cash_usd: this.tr.exchange_limits.cash_usd || "", crypto_usd: this.tr.exchange_limits.crypto_usd || "" };
      } catch (_) { this.trErr = "Couldn't load trading data"; }
    },
    trKey(role) { return this.tr?.keys?.[role] || {}; },
    trCanTrade() { return this.trPorts().some((p) => p.can_trade); },
    // Coinbase portfolios with a Trade key (Primary = the default portfolio, Personal = your own)
    trPorts() { return (this.tr?.portfolios || []).filter((p) => p.can_trade); },
    trPortName(id) { const p = (this.tr?.portfolios || []).find((x) => x.id === id); return p ? `${p.name} (${p.entity})` : id; },
    trMulti() { return this.trPorts().length > 1; },
    keyTitle(role) {
      return { trade: "Trade key", transfer: "Transfer key", personal_view: "Personal View key", personal_trade: "Personal Trade key",
               personal_transfer: "Personal Transfer key", business_view: "Business View key", business_trade: "Business Trade key",
               business_transfer: "Business Transfer key" }[role];
    },
    keyBlurb(role) {
      return { trade: "Primary portfolio: for buying and recurring buys. View + Trade only.",
               transfer: "Primary portfolio: for deposit addresses and sends to your Ledger. View + Transfer only.",
               personal_view: "Personal portfolio: reads its balances. View only.",
               personal_transfer: "Personal portfolio: moves Personal funds back to Primary. View + Transfer only.",
               personal_trade: "Personal portfolio: buys with Personal's cash only. View + Trade only.",
               business_view: "Business account: reads its balances and history. View only.",
               business_trade: "Business account: buys with the business's cash only. View + Trade only.",
               business_transfer: "Business account: deposit addresses and sends to the business's Ledger. View + Transfer only." }[role];
    },
    trCanTransfer() { return this.trXferPorts().length > 0; },
    // Accounts that can receive and send: each Coinbase login's default portfolio with a Transfer key
    // (Primary, and a separate Coinbase Business account once its keys are saved).
    trXferPorts() { return (this.tr?.portfolios || []).filter((p) => p.default && p.can_transfer); },
    trXferMulti() { return this.trXferPorts().length > 1; },
    pickXfer(id) {
      if (this.xferPort === id) return;
      this.xferPort = id; this.recvAddr = null; this.sndQuote = null; this.snd.entity = "";
      if (this.trTab === "send") this.loadDest();
    },
    trAsset(code) { return [...(this.tr?.assets || []), ...(this.tr?.buy_assets || [])].find((a) => a.code === code) || {}; },
    // What a coin can be paid with (USDC only with US dollars: it's a 1:1 conversion, not an order).
    trFunding(code) { return ((this.tr?.buy_assets || []).find((a) => a.code === code) || {}).funding || ["USD", "USDC"]; },
    pickBuyAsset(code) {
      this.buy.asset = code; this.buyQuote = null;
      if (!this.trFunding(code).includes(this.buy.funding)) this.buy.funding = this.trFunding(code)[0];
    },
    pickDcaAsset(code) {
      this.dcaForm.asset = code;
      if (!this.trFunding(code).includes(this.dcaForm.funding)) this.dcaForm.funding = this.trFunding(code)[0];
    },

    // ---- buy --------------------------------------------------------------
    async previewBuy() {
      this.trErr = ""; this.trBusy = true; this.buyQuote = null;
      try {
        this.buyQuote = await this.send("POST", "/api/trading/preview", { asset: this.buy.asset, funding: this.buy.funding, portfolio: this.buy.portfolio,
          amount_usd: parseFloat(this.buy.amount), mode: this.buy.mode, fallback: this.buy.fallback });
        this.buyLeft = 120;
        clearInterval(this._quoteT);
        this._quoteT = setInterval(() => { if (--this.buyLeft <= 0) { clearInterval(this._quoteT); this.buyQuote = null; } }, 1000);
      } catch (e) { this.trErr = e.message; }
      this.trBusy = false;
    },
    async confirmBuy() {
      if (!this.buyQuote) return;
      this.trErr = ""; this.trBusy = true;
      try {
        const o = await this.send("POST", "/api/trading/confirm", { token: this.buyQuote.token });
        clearInterval(this._quoteT); this.buyQuote = null;
        if (o.status === "failed") this.trErr = o.error || "Coinbase rejected the order";
        else { this.notify(o.mode === "convert" ? (o.status === "filled" ? "Converted to USDC" : "Conversion sent. Follow it under Activity.")
          : o.mode === "maker" ? "Order placed at the bid. Follow it under Activity." : "Order placed"); this.trTab = "activity"; }
        await this.loadTrading();
      } catch (e) { this.trErr = e.message; }
      this.trBusy = false;
    },
    buyCash() {
      const p = (this.tr?.portfolios || []).find((x) => x.id === this.buy.portfolio);
      const c = p ? p.cash : (this.tr?.cash || {});
      return c[this.buy.funding];
    },

    // ---- recurring --------------------------------------------------------
    planText(p) {
      const [h, m] = [p.hour, p.minute];
      const t = new Date(2000, 0, 1, h, m).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const when = { daily: `Every day at ${t}`, weekly: `Every ${DAYS[p.weekday]} at ${t}`,
                     biweekly: `Every other ${DAYS[p.weekday]} at ${t}`, monthly: `On the ${ord(p.day_of_month)} of each month at ${t}` }[p.frequency];
      const where = this.trMulti() ? ` · ${this.trPortName(p.portfolio)}` : "";
      return `${this.usd(p.amount_usd)} of ${p.asset} with ${p.funding}${where} · ${when}`;
    },
    whenText(iso) { return iso ? timeFmt.format(new Date(iso)) : "—"; },
    async addPlan() {
      this.trErr = ""; this.trBusy = true;
      const [hour, minute] = (this.dcaForm.time || "09:00").split(":").map((x) => parseInt(x, 10));
      try {
        await this.send("POST", "/api/dca", { ...this.dcaForm, amount_usd: parseFloat(this.dcaForm.amount_usd), hour, minute,
          weekday: parseInt(this.dcaForm.weekday, 10), day_of_month: parseInt(this.dcaForm.day_of_month, 10) });
        this.dcaAdding = false; this.notify("Recurring buy added");
        await this.loadTrading();
      } catch (e) { this.trErr = e.message; }
      this.trBusy = false;
    },
    async togglePlan(p) {
      try { await this.send("PATCH", `/api/dca/${p.id}`, { paused: !p.paused }); await this.loadTrading(); }
      catch (e) { this.trErr = e.message; }
    },
    async deletePlan(p) {
      try { await this.send("DELETE", `/api/dca/${p.id}`); this.confirmRemove = null; await this.loadTrading(); this.notify("Recurring buy removed"); }
      catch (e) { this.trErr = e.message; }
    },

    // ---- receive ----------------------------------------------------------
    async getReceive() {
      this.trErr = ""; this.trBusy = true; this.recvAddr = null;
      try { this.recvAddr = await this.send("POST", "/api/transfers/receive", { asset: this.recvAsset, portfolio: this.xferPort }); }
      catch (e) { this.trErr = e.message; }
      this.trBusy = false;
    },
    async copyText(t, label) {
      try { await navigator.clipboard.writeText(t); this.notify(`${label || "Copied"}`); } catch (_) { this.notify("Copy failed; select it by hand"); }
    },

    // ---- send -------------------------------------------------------------
    async loadDest() {
      this.sndQuote = null; this.sndChecked = false; this.sndMoved = false;
      try {
        const d = await this.getJSON(`/api/transfers/destinations?asset=${this.snd.asset}&portfolio=${this.xferPort}`);
        this.sndDest = d.destinations; this.sndBal = d.coinbase_balance;
        this.sndFee = d.network_fee != null ? { fee: d.network_fee, usd: d.network_fee_usd, max: d.max_send } : null;
        this.sndOwners = { primary_entity: d.primary_entity, primary_name: d.primary_name, entities: d.entities || [],
                           portfolio_name: d.portfolio_name || "Primary" };
        this.sndMovedIn = d.moved_in || {};
        if (!this.sndOwners.entities.some((e) => e.id === this.snd.entity)) this.snd.entity = d.primary_entity || this.sndOwners.entities[0]?.id || "";
        this.pickSendDest();
      } catch (_) { this.sndDest = []; }
    },
    // Same-owner rule: only the chosen owner's Ledger accounts can be picked (the server enforces it too).
    sndDestOk(d) { return !!d && d.entity != null && d.entity === this.snd.entity; },
    sndMatches() { return this.sndDest.filter((d) => this.sndDestOk(d)); },
    sndOwnerName() { return (this.sndOwners?.entities || []).find((e) => e.id === this.snd.entity)?.name || "these"; },
    sndNeedsMove() { return !!this.sndOwners && this.snd.entity !== this.sndOwners.primary_entity; },
    // This owner's coins already moved into Primary and not sent yet (from the server's move history).
    sndParked() { return (this.sndMovedIn || {})[this.snd.entity]?.amount || 0; },
    sndParkedAt() { return (this.sndMovedIn || {})[this.snd.entity]?.at; },
    sndCovered() {
      const a = parseFloat(this.snd.amount), p = this.sndParked();
      return this.sndNeedsMove() && p > 0 && (!(a > 0) || a <= p + 1e-12);
    },
    // How much still has to move into Primary for the amount typed (all of it when nothing is typed).
    sndShortfall() { const a = parseFloat(this.snd.amount); return a > 0 ? Math.max(0, a - this.sndParked()) : 0; },
    pickSendDest() {
      this.sndQuote = null; this.sndChecked = false; this.sndMoved = false;
      if (!this.sndDestOk(this.sndDest.find((x) => x.account === this.snd.account))) this.snd.account = this.sndMatches()[0]?.account || "";
    },
    // Plain decimal text (no 1e-7 style) for an amount field.
    amtText(x) { return (+x).toFixed(8).replace(/0+$/, "").replace(/\.$/, ""); },
    // "All" leaves room for Coinbase's network fee once the app knows it.
    sndAll() { this.snd.amount = this.amtText(this.sndFee?.max ?? this.sndBal); this.sndQuote = null; this.sndShort = false; },
    async sndUseMax() { this.sndAll(); await this.previewSend(); },
    async previewSend() {
      this.trErr = ""; this.trBusy = true; this.sndQuote = null; this.sndChecked = false; this.sndMoved = false;
      try { this.sndQuote = await this.send("POST", "/api/transfers/preview", { ...this.snd, portfolio: this.xferPort }); }
      catch (e) { this.trErr = e.message; }
      this.trBusy = false;
    },
    async confirmSend() {
      this.trErr = ""; this.trBusy = true;
      try {
        await this.send("POST", "/api/transfers/confirm", { token: this.sndQuote.token, address_checked: this.sndChecked, moved_checked: this.sndMoved });
        this.sndQuote = null; this.sndChecked = false; this.sndMoved = false; this.snd.amount = "";
        this.notify("Send submitted to Coinbase"); this.trTab = "activity"; this.sndShort = false;
        await this.loadTrading();
      } catch (e) {
        this.trErr = e.message;
        if (/enough funds|network fee/i.test(e.message || "")) {  // Coinbase told us the fee: offer the max
          const amt = this.snd.amount; await this.loadDest(); this.snd.amount = amt; this.sndShort = true;
        }
      }
      this.trBusy = false;
    },

    // ---- move between portfolios -------------------------------------------
    // Portfolios a move can go between: those of your own Coinbase login (a Business login is a separate
    // account, so money only reaches it by a send).
    trAllPorts() { return (this.tr?.portfolios || []).filter((p) => (p.login || "main") === "main"); },
    trTabs() {
      const t = [["buy", "Buy"], ["dca", "Recurring"], ["receive", "Receive"], ["send", "Send"]];
      if (this.trAllPorts().length > 1) t.push(["move", "Move"]);
      return [...t, ["activity", "Activity"]];
    },
    mvLabel(id) { const p = this.mvPort(id); return p.entity && p.entity !== p.name ? `${p.name} · ${p.entity}` : (p.name || id); },
    mvPort(id) { return this.trAllPorts().find((p) => p.id === id) || {}; },
    mvBal() { return (this.mvPort(this.mv.source).balances || {})[this.mv.currency] || 0; },
    mvCurrencies() {
      const b = this.mvPort(this.mv.source).balances || {};
      const cs = Object.keys(b).sort((a, c) => (a === "USD" ? -1 : c === "USD" ? 1 : a.localeCompare(c)));
      return cs.length ? cs : ["USD"];
    },
    mvCanMove() { return this.trAllPorts().some((p) => p.can_transfer); },
    mvFlip() {
      [this.mv.source, this.mv.target] = [this.mv.target, this.mv.source];
      if (!this.mvCurrencies().includes(this.mv.currency)) this.mv.currency = this.mvCurrencies()[0];
      this.mvConfirm = false;
    },
    mvReady() { const a = parseFloat(this.mv.amount); return a > 0 && a <= this.mvBal() + 1e-12 && this.mv.note.trim().length >= 3; },
    mvAmountText() { return this.mv.currency === "USD" ? this.usd(parseFloat(this.mv.amount) || 0) : `${this.mv.amount} ${this.mv.currency}`; },
    startMove(source, currency, amount) {
      const other = this.trAllPorts().find((p) => p.id !== source);
      this.mv = { source, target: other?.id || "primary", currency: currency || "USD", amount: amount || "", note: "" };
      this.mvConfirm = false; this.trTab = "move"; this.trErr = "";
    },
    async confirmMove() {
      this.trErr = ""; this.trBusy = true;
      if (!this.mvIdem) this.mvIdem = "mv-" + (crypto.randomUUID ? crypto.randomUUID() : Date.now() + "-" + Math.random());
      try {
        const m = await this.send("POST", "/api/moves", { ...this.mv, amount: String(this.mv.amount), idem: this.mvIdem });
        if (m.status === "unconfirmed") this.notify(m.error);
        else this.notify(`Moved ${m.currency === "USD" ? this.usd(m.amount) : m.amount + " " + m.currency} to ${m.target_name}`);
        this.mv.amount = ""; this.mv.note = ""; this.mvConfirm = false; this.mvIdem = "";
        await this.loadTrading(); this.refreshPortfolio();
      } catch (e) { this.trErr = e.message; this.mvIdem = ""; }
      this.trBusy = false;
    },

    // ---- activity ---------------------------------------------------------
    trFeed() {
      // One list, newest first: before, moves came first, then buys, then sends, so a new buy could sit
      // under older moves.
      const t = this.tr || {}, at = (v) => Date.parse(v) || 0;
      return [...(t.moves || []).map((item) => ({ kind: "m", key: "m" + item.id, item })),
              ...(t.orders || []).map((item) => ({ kind: "o", key: "o" + item.id, item })),
              ...(t.sends || []).map((item) => ({ kind: "s", key: "s" + item.id, item }))]
        .sort((a, b) => at(b.item.created_at) - at(a.item.created_at));
    },
    stText(st) { return STATUS[st] || st; },
    // A send gets a network hash only once Coinbase broadcasts it, which can take from minutes to an hour
    // (Coinbase holds it as "waiting for clearing"). Until then there is nothing to look up on an explorer.
    sendLink(x) {
      let host = "explorer";
      try { host = new URL(x.explorer).host; } catch (e) { /* keep the generic name */ }
      const h = x.network_hash || "";
      return `View on ${host} ↗` + (h ? ` · ${h.slice(0, 8)}…${h.slice(-6)}` : "");
    },
    sendNote(x) {
      if (x.error) return x.error;
      if (x.status === "pending") {
        // Coinbase's API says only "waiting_for_clearing" here, also when the send is held for an identity
        // check it asks for by email or in its app, so after a while point there.
        const mins = (Date.now() - (Date.parse(x.created_at) || Date.now())) / 60000;
        if (mins >= 10) return "Still clearing at Coinbase. If it asked you to verify your identity (by email or in the Coinbase app), the send waits until you do.";
        return "Coinbase is clearing this send. The explorer link appears once it reaches the network.";
      }
      return x.address;
    },
    stClass(st) {
      return { filled: "text-in", completed: "text-in", working: "text-btc", pending: "text-btc", partial: "text-amber-300",
               failed: "text-danger", cancelled: "text-fg-3" }[st] || "text-fg-3";
    },
    orderLine(o) {
      const where = this.trMulti() && o.portfolio ? `${(this.tr.portfolios.find((p) => p.id === o.portfolio) || {}).name || o.portfolio} · ` : "";
      return where + this.orderLine0(o);
    },
    orderLine0(o) {
      if (o.filled_base > 0 && o.mode === "convert") return `${this.coinAmt(o.filled_base, o.asset)} ${o.asset} from US dollars · fee ${this.usd(o.fees)}`;
      if (o.filled_base > 0) return `${this.coinAmt(o.filled_base, o.asset)} ${o.asset} at ${this.usd(o.avg_price)} · fee ${this.usd(o.fees)}`;
      if (o.status === "working" && o.mode === "convert") return "Converting";
      if (o.status === "working" && o.deadline) return o.mode === "maker" ? `Waiting at the bid until ${this.whenText(o.deadline)}` : "Filling";
      return o.error || "";
    },

    // ---- settings: keys, limits, stop switch -------------------------------
    async saveWriteKey(role) {
      const n = document.getElementById("wkName_" + role), k = document.getElementById("wkKey_" + role);
      const key_name = (n?.value || "").trim(), private_key = (k?.value || "").trim();
      if (!key_name || !private_key) { this.keyErr[role] = "Paste both the key name and the private key"; return; }
      this.busy = true; this.keyErr[role] = "";
      try {
        const res = await this.send("PUT", `/api/settings/coinbase-keys/${role}`, { key_name, private_key });
        n.value = ""; k.value = ""; // don't keep the key in the page
        this.keyEdit[role] = false;
        this.notify(`${this.keyTitle(role)} saved (${res.permissions})`);
        await this.loadTrading();
      } catch (e) { this.keyErr[role] = e.message; }
      this.busy = false;
    },
    async removeWriteKey(role) {
      try {
        await this.send("DELETE", `/api/settings/coinbase-keys/${role}`);
        this.confirmRemove = null; this.notify("Key removed");
        await this.loadTrading();
      } catch (e) { this.notify(e.message); }
    },
    async saveLimits() {
      this.limErr = "";
      const f = this.limForm, num = (v) => parseFloat(String(v).replace(/[$,\s]/g, ""));
      try {
        await this.send("PUT", "/api/settings/trading", { max_order_usd: num(f.max_order_usd), max_day_usd: num(f.max_day_usd),
          maker_window_min: parseInt(f.maker_window_min, 10), max_send_usd: num(f.max_send_usd), max_send_day_usd: num(f.max_send_day_usd) });
        this.notify("Limits saved"); await this.loadTrading();
      } catch (e) { this.limErr = e.message; }
    },
    async saveExLimits() {
      const num = (v) => parseFloat(String(v || "0").replace(/[$,\s]/g, "")) || 0;
      try {
        await this.send("PUT", "/api/settings/exchange-limits", { cash_usd: num(this.exForm.cash_usd), crypto_usd: num(this.exForm.crypto_usd) });
        this.notify("Coinbase balance limits saved"); await this.loadTrading(); this.refreshPortfolio();
      } catch (e) { this.notify(e.message); }
    },
    async enableTrading() {
      if (!this.trAck) return;
      this.trBusy = true;
      try {
        await this.send("POST", "/api/trading/enable", { acknowledged: true });
        this.trAck = false; this.notify("Trading and sending are on");
        await this.loadTrading();
      } catch (e) { this.notify(e.message); }
      finally { this.trBusy = false; }
    },
    async disableTrading() {
      try {
        const r = await this.send("POST", "/api/trading/disable");
        this.notify(r.cancelled ? `Turned off. ${r.cancelled} open order(s) cancelled` : "Trading and sending are off");
        await this.loadTrading();
      } catch (e) { this.notify(e.message); }
    },
    async toggleTrading() {
      try {
        if (this.tr.limits.paused) { await this.send("POST", "/api/trading/resume"); this.notify("Trading is on"); }
        else { const r = await this.send("POST", "/api/trading/stop"); this.notify(r.cancelled ? `Stopped. ${r.cancelled} open order(s) cancelled` : "Trading stopped"); }
        await this.loadTrading();
      } catch (e) { this.notify(e.message); }
    },
    exAlertText(a) {
      return a.kind === "cash"
        ? `${this.usd(a.usd)} in cash on Coinbase, over your ${this.usd(a.limit, 0)} limit`
        : `${this.usd(a.usd)} in crypto on Coinbase, over your ${this.usd(a.limit, 0)} limit`;
    },
  });
})();
