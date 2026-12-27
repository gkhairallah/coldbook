// The guided tour: a spotlight on one part of the app at a time, across pages, with a short explanation.
//
// Start it with window.ColdbookTour.start([part]) or any button with data-tour-start="" (or ="spending", ...).
// A step points at an element marked data-tour="<at>" in the templates (tests/test_setup.py checks that each one
// exists). When the element isn't there, because nothing is connected yet, the step shows in the middle of the
// screen instead, with `none` as its text if it has one. The place in the tour is kept in sessionStorage, so it
// survives going from page to page and ends with the tab. Nothing is sent anywhere.
(() => {
  const KEY = "cb-tour";
  const CA = document.documentElement.dataset.region === "CA";
  const DEMO = document.documentElement.dataset.demo === "1";
  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;

  const PARTS = [
    { id: "home", label: "Home" }, { id: "accounts", label: "Accounts" }, { id: "estate", label: "Real estate" }, { id: "spending", label: "Spending" },
    { id: "performance", label: "Performance" }, { id: "tax", label: "Taxes", us: true }, { id: "settings", label: "Settings and Help" },
  ];
  const ASK = !!document.querySelector(".ask-fab");
  const ASK_TEXT = "Ask about your own money in plain words: why your net worth changed, what you spent on groceries, how a budget is going. Claude answers from your data, with your own Anthropic account. It can only read, never change or send anything, and each answer shows what was sent.";
  // page: where the step is. open: a Settings section to open first. tab: a tab to switch to first. us: not in Canada.
  const STEPS = [
    { part: "home", page: "/", title: "Welcome to Coldbook", text: "This tour goes through every page in a few minutes. Use Next, or the arrow keys, and stop whenever you like. Nothing you see here changes your data." },
    { part: "home", page: "/", at: "nav", title: "Getting around", text: `Home shows the whole picture. Accounts holds the detail, Real estate follows your homes, Spending and Performance explain it${CA ? "" : ", and Taxes works out your crypto gains"}.` },
    { part: "home", page: "/", at: "total", title: "Your crypto total", text: "What all your coins are worth right now, and how they split between them. Click a coin to focus the page on it.",
      none: `Once you add a wallet${CA ? "" : " or connect Coinbase"}, Home opens with what all your coins are worth and how they split between them.` },
    { part: "home", page: "/", at: "networth", title: "Net worth", text: "Crypto plus everything else: bank accounts, investments, property, metals, minus what you owe. Open a line to see what's in it.",
      none: "Once you add a bank account, a property or metals, a Net worth card on Home adds them to your crypto and takes off what you owe." },
    { part: "home", page: "/", at: "view", title: "All, Mine or one business", text: "All shows every account in full. Mine counts only your share. Entity shows one business by itself. Set who owns what in Settings → Ownership." },
    { part: "home", page: "/", at: "coins", title: "One card per coin", text: `Each card lists every place you hold that coin${CA ? "" : ", in your wallets and on Coinbase"}. Edit on a card changes the order.`,
      none: "Each coin you hold gets its own card here, listing every wallet it's in." },
    { part: "home", page: "/", at: "trade", us: true, title: "Trade", text: "Buy, set up recurring buys, and send from Coinbase to your own hardware wallet. It's off until you turn it on in Settings → Coinbase, and every buy or send asks you to confirm.",
      none: "With Coinbase connected, Trade is on Home (under More on a phone): buys, recurring buys and sends to your own hardware wallet. It stays off until you turn it on." },
    { part: "home", page: "/", at: "activity", title: "Transactions", text: `Every movement in your wallets${CA ? "" : ", and on Coinbase once it's connected"}, newest first. Click a row for the details.`,
      none: "Once you have crypto, every movement in your wallets is listed here, newest first." },
    { part: "home", page: "/", at: "sync", title: "Sync now", text: "Coldbook refreshes by itself while it's running. Press this when you don't want to wait." },

    { part: "accounts", page: "/accounts", at: "accounts", tab: "accounts", title: "Accounts", text: "Bank accounts, cards, loans and investments. Update a balance by hand, or let a file or a plugin bring it in. Click an account for its history." },
    { part: "accounts", page: "/accounts", at: "transactions", tab: "transactions", title: "Transactions", text: "What came in and went out, with categories and tags. Filter the list, change several at once, or split one over several categories.",
      none: "Once you have an account, its transactions are listed here, with categories and tags you can change." },
    { part: "accounts", page: "/accounts", at: "excel", tab: "accounts", title: "Files and Excel", text: "Import a bank download or a spreadsheet you already keep. You can also link an Excel workbook, or export everything to one." },
    { part: "accounts", page: "/accounts", at: "metals", tab: "metals", title: "Metals", text: "Your gold, silver, platinum and palladium, valued at the current price. Record what you paid, where each piece is stored, and print a count sheet." },

    { part: "estate", page: "/real-estate", at: "re-hero", title: "Real estate", text: "What a home is worth against what you owe on it. With more than one property, pick one at the top.",
      none: "Add a home here to see what it's worth, what you still owe, and what it costs you each year." },
    { part: "estate", page: "/real-estate", at: "re-loan", title: "The mortgage", text: "Link the loan to see its payoff date, how each payment splits, and what paying more would save.",
      none: "Link a home's mortgage to see its payoff date, how each payment splits, and what paying more would save." },
    { part: "estate", page: "/real-estate", at: "re-costs", title: "What it costs", text: "Interest, property tax, insurance and dues, by month and by year.",
      none: "Each home also gets its yearly cost: interest, property tax, insurance and dues." },

    { part: "spending", page: "/spending", at: "spending-tiles", tab: "report", title: "Spending", text: "Income, spending and what's left for the period you pick, compared with an earlier one.",
      none: "Once you have transactions, this page shows income, spending and what's left, compared with an earlier period." },
    { part: "spending", page: "/spending", at: "spending-where", tab: "report", title: "Where it went", text: "Spending by category. Open one to see its parts, and click through to the exact transactions behind a number.",
      none: "Spending is broken down by category, down to the exact transactions behind each number." },
    { part: "spending", page: "/spending", at: "budgets", title: "Budgets", text: "Set a monthly amount for a category and watch it fill up. What's left over can roll into the next month." },

    { part: "performance", page: "/performance", at: "perf-hero", title: "Performance", text: "How your net worth moved over a week, a month, a year or all time. Move along the chart to see any day.",
      none: "Coldbook records your net worth every day. After a few days, this page shows how it moved over a week, a month or a year." },
    { part: "performance", page: "/performance", at: "perf-by", title: "What moved it", text: "The change by category and by item, so you can tell a price move from money you added. You can leave an account out of the comparison.",
      none: "It also shows what caused each change, by category and by item." },

    { part: "tax", us: true, page: "/tax", at: "tax-summary", title: "Taxes", text: "Your US crypto gains for the year, short-term and long-term, worked out from your own purchase history. It's a help for your tax preparer, not tax advice." },
    { part: "tax", us: true, page: "/tax", at: "tax-tabs", title: "Behind the numbers", text: "Every sale with the lots it used. Needs your input lists coins with no purchase cost on record. Method & imports takes in history from other exchanges.",
      none: "Every sale is listed with the purchases it used, and anything with no purchase cost on record is pointed out." },
    { part: "tax", us: true, page: "/tax", at: "tax-export", title: "Hand it over", text: "Export the year for your CPA, or open the printable report." },

    { part: "settings", page: "/", at: "set-nav", open: "ledger", title: "Settings", text: `Wallets${CA ? "" : ", Coinbase keys"}, metals storage and your country are all here. Keys are saved in this computer's own key store and never shown again.` },
    { part: "settings", page: "/", at: "set-body", open: "ownership", title: "Ownership", text: "Add a business with your percentage, then say which accounts belong to it, or aren't yours at all. That's what the All, Mine and Entity views use." },
    { part: "settings", page: "/", at: "set-body", open: "plugins", title: "Plugins", text: "Optional extras, all off by default: bank connections through Plaid, help with imports, and using Coldbook from your phone. Each one says what it shares before you turn it on." },
    { part: "settings", page: "/", at: "em-plugin", open: "plugins", title: "Emergency packet", text: "One of the plugins. It prepares an encrypted file for someone you trust, in case you can't act yourself. Any two of three codes open it, in any web browser.",
      none: "One of the plugins prepares an encrypted file for someone you trust, in case you can't act yourself." },
    // On: the Ask button itself. Off (or not shown on this phone): its switch among the plugins.
    ASK ? { part: "settings", page: "/", at: "ask", title: "Ask Coldbook", text: ASK_TEXT }
      : { part: "settings", page: "/", at: "ask-plugin", open: "plugins", title: "Ask Coldbook", text: `${ASK_TEXT} It's off until you turn it on here.` },
    { part: "settings", page: "/", at: "set-body", open: "security", title: "Password and lock", text: "Change your password, add a passkey, and choose how soon Coldbook locks itself. Press L to lock it at any time." },
    { part: "settings", page: "/", at: "set-body", open: "sync", title: "Sync and backups", text: "How often to refresh, weekly backups, and a backup you can download and keep elsewhere. Your data is only on this computer, so keep a copy." },
    { part: "settings", page: "/", at: "discreet", title: "Hide the amounts", text: "One click, or the D key, hides every amount. Handy when someone is looking over your shoulder." },
    { part: "settings", page: "/", at: "help", title: "Help is always here", text: "Every page explains itself in Help, and What's New lists each release. This tour is there too, under Getting started." },
  ].filter((s) => !(CA && s.us));
  const parts = () => PARTS.filter((p) => !(CA && p.us));

  const read = () => { try { return JSON.parse(sessionStorage.getItem(KEY) || "null"); } catch (_) { return null; } };
  const save = (v) => { try { v ? sessionStorage.setItem(KEY, JSON.stringify(v)) : sessionStorage.removeItem(KEY); } catch (_) { /* no storage: this page only */ } };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const app = () => { try { return window.Alpine.$data(document.body); } catch (_) { return null; } };
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));

  let i = -1, run = 0, ui = null, target = null, raf = 0, lastFocus = null, setup = null, done = false;

  const find = (at) => [...document.querySelectorAll(`[data-tour~="${at}"]`)].find((e) => {
    const r = e.getBoundingClientRect();
    return r.width > 4 && r.height > 4 && getComputedStyle(e).visibility !== "hidden";
  }) || null;

  const loading = () => [...document.querySelectorAll(".skeleton")].some((e) => e.offsetParent);

  // ---- the card
  function build() {
    if (ui) return;
    lastFocus = document.activeElement;
    const root = el("div", "tour"), hole = el("div", "tour-hole"), card = el("section", "tour-card");
    hole.setAttribute("aria-hidden", "true");
    card.setAttribute("role", "dialog"); card.setAttribute("aria-modal", "true"); card.setAttribute("aria-labelledby", "tour-t"); card.setAttribute("aria-describedby", "tour-p");
    const top = el("div", "tour-top"), part = el("span", "tour-part"), close = el("button", "tour-x");
    close.type = "button"; close.setAttribute("aria-label", "End the tour"); close.title = "End the tour (Esc)";
    close.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
    close.addEventListener("click", stop);
    top.append(part, close);
    const live = el("div"), title = el("h2", "tour-t"), text = el("p", "tour-p"), extra = el("div", "tour-extra");
    title.id = "tour-t"; text.id = "tour-p"; live.setAttribute("aria-live", "polite"); live.append(title, text);
    const bar = el("div", "tour-bar"), fill = el("i"); bar.append(fill); bar.setAttribute("aria-hidden", "true");
    const foot = el("div", "tour-foot"), skip = el("button", "tour-skip"), back = el("button", "btn btn-ghost", "Back"), next = el("button", "btn btn-primary", "Next");
    [skip, back, next].forEach((b) => (b.type = "button"));
    skip.addEventListener("click", () => skipPart()); back.addEventListener("click", () => go(i - 1)); next.addEventListener("click", forward);
    foot.append(skip, back, next);
    card.append(top, live, extra, bar, foot);
    root.append(hole, card);
    document.body.append(root);
    ui = { root, hole, card, part, title, text, extra, fill, skip, back, next };
    window.addEventListener("keydown", keys, true);
    raf = requestAnimationFrame(follow);
  }
  function destroy() {
    if (!ui) return;
    cancelAnimationFrame(raf);
    window.removeEventListener("keydown", keys, true);
    ui.root.remove();
    ui = target = null;
    if (lastFocus && lastFocus.isConnected) lastFocus.focus({ preventScroll: true });
  }
  function keys(e) {
    if (document.querySelector(".lk-overlay") || e.metaKey || e.ctrlKey || e.altKey) return;
    const act = { Escape: stop, ArrowRight: forward, ArrowLeft: () => i > 0 && !done && go(i - 1) }[e.key];
    if (act) { e.preventDefault(); e.stopImmediatePropagation(); act(); return; }
    if (e.key === "Tab") { // the page behind is covered: keep the focus on the card
      const f = [...ui.card.querySelectorAll("button:not([disabled]), a[href]")].filter((b) => b.offsetParent);
      const n = f.indexOf(document.activeElement);
      e.preventDefault();
      f[(n + (e.shiftKey ? -1 : 1) + f.length) % f.length]?.focus();
    }
  }

  // ---- where things go. Runs every frame while the tour is open, because cards behind it load, grow and scroll.
  let was = "";
  function follow() {
    raf = requestAnimationFrame(follow);
    place();
  }
  function place() {
    const W = innerWidth, V = innerHeight, phone = W < 640, c = ui.card, h = ui.hole;
    const ch = c.offsetHeight, cw = c.offsetWidth, r = target && target.isConnected ? target.getBoundingClientRect() : null;
    let box = null;
    if (r && r.width) {
      const pad = 8, room = V - ch - (phone ? 96 : 60);
      const y1 = Math.max(6, r.top - pad), y2 = Math.min(V - 6, r.bottom + pad, Math.max(y1 + 60, r.height > room ? y1 + room : V));
      const x1 = Math.max(6, r.left - pad), x2 = Math.min(W - 6, r.right + pad);
      if (y2 > y1 && x2 > x1) box = { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
    }
    let x, y;
    if (!box) { x = (W - cw) / 2; y = phone ? V - ch - 86 : (V - ch) / 2; }
    else if (phone) { x = (W - cw) / 2; y = box.y + box.h / 2 > V / 2 ? Math.max(10, Math.min(16, box.y - ch - 12)) : V - ch - 12; }
    else {
      x = Math.min(Math.max(16, box.x + box.w / 2 - cw / 2), W - cw - 16);
      if (box.y + box.h + 14 + ch < V - 8) y = box.y + box.h + 14;
      else if (box.y - 14 - ch > 8) y = box.y - 14 - ch;
      else { // beside it, or over its lower end when it fills the screen
        y = Math.min(Math.max(16, box.y), V - ch - 16);
        if (box.x + box.w + 14 + cw < W - 8) x = box.x + box.w + 14; else if (box.x - 14 - cw > 8) x = box.x - 14 - cw; else y = V - ch - 16;
      }
    }
    const now = JSON.stringify([box, x, y]);
    if (now === was) return;
    was = now;
    c.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
    h.classList.toggle("tour-none", !box);
    if (box) Object.assign(h.style, { left: box.x + "px", top: box.y + "px", width: box.w + "px", height: box.h + "px" });
    else Object.assign(h.style, { left: W / 2 + "px", top: V / 2 + "px", width: "0px", height: "0px" });
  }
  function glide() { // move smoothly to a new step, then follow scrolling without lag
    if (reduce) return;
    ui.root.classList.add("tour-glide");
    clearTimeout(glide.t);
    glide.t = setTimeout(() => ui && ui.root.classList.remove("tour-glide"), 460);
  }
  function reveal(e) {
    const r = e.getBoundingClientRect(), fits = r.height < innerHeight * 0.45;
    e.style.scrollMarginTop = "92px";
    e.scrollIntoView({ block: fits ? "center" : "start", behavior: "instant" });
    e.style.scrollMarginTop = "";
  }

  // ---- getting the page ready for a step
  async function prepare(s, mine) {
    for (let n = 0; n < 60 && !(window.Alpine && app()); n++) await wait(50); // Alpine starts after this file
    if (mine !== run) return null;
    const d = app();
    if (d && location.pathname === "/") {
      if (s.open) { if (!d.settingsOpen || d.setTab !== s.open) await d.openSettings(s.open); }
      else { if (d.settingsOpen) d.closeSettings(); if (d.helpOpen) d.closeHelp(); if (d.trOpen) d.closeTrade(); }
    }
    if (d && s.tab) {
      if (d.showTab && d.tab !== s.tab) d.showTab(s.tab);
      else if (s.page === "/spending" && d.tab !== s.tab) d.setTab(s.tab);
    }
    if (!s.at) return null;
    for (let n = 0; n < 50; n++) { // up to 5 s for the page's data; less once it has settled without the element
      if (mine !== run) return null;
      const e = find(s.at);
      if (e) return e;
      if (n > 12 && !loading() && !(d && d.loading)) return null;
      await wait(100);
    }
    return null;
  }

  async function go(n) {
    n = Math.max(0, n);
    if (n >= STEPS.length) return finish();
    const s = STEPS[n], mine = ++run;
    done = false;
    i = n;
    save({ i });
    if (location.pathname !== s.page) { location.href = s.page; return; }
    const first = !ui;
    build();
    ui.next.disabled = true;
    const e = await prepare(s, mine);
    if (mine !== run || !ui) return;
    if (e) reveal(e);
    if (!first) glide();
    target = e;
    const p = parts().find((x) => x.id === s.part), of = STEPS.filter((x) => x.part === s.part);
    ui.part.textContent = `${p.label} · ${of.indexOf(s) + 1} of ${of.length}`;
    ui.title.textContent = s.title;
    ui.text.textContent = !e && s.at && s.none ? s.none : s.text;
    ui.fill.style.width = `${((n + 1) / STEPS.length) * 100}%`;
    const later = parts()[parts().indexOf(p) + 1];
    ui.skip.hidden = false;
    ui.skip.textContent = later ? `Skip to ${later.label}` : "End the tour";
    ui.back.hidden = n === 0;
    ui.next.textContent = n === STEPS.length - 1 ? "Finish" : n === 0 ? "Start" : "Next";
    ui.next.disabled = false;
    ui.extra.replaceChildren();
    if (n === 0) offerSample(mine);
    ui.root.classList.add("tour-on");
    ui.next.focus({ preventScroll: true });
    if (s.at) settle(s, mine);
  }
  // Charts and lists above the part being shown can load after it and push it off the screen, and on a slow start the
  // part itself can arrive late. Keep it in view for a few seconds, unless the person scrolls.
  async function settle(s, mine) {
    let mineToScroll = true, top = target && target.getBoundingClientRect().top;
    const theirs = () => (mineToScroll = false), on = ["wheel", "touchmove"];
    on.forEach((t) => window.addEventListener(t, theirs, { passive: true }));
    for (let n = 0; n < 30 && mineToScroll; n++) {
      await wait(150);
      if (mine !== run || !ui) break;
      const e = target && target.isConnected ? target : find(s.at);
      if (!e) continue;
      if (e !== target) { target = e; top = null; ui.text.textContent = s.text; glide(); }
      if (top === null || Math.abs(e.getBoundingClientRect().top - top) > 40) { reveal(e); top = e.getBoundingClientRect().top; }
    }
    on.forEach((t) => window.removeEventListener(t, theirs));
  }
  function forward() { if (ui && !ui.next.disabled) done ? stop() : go(i + 1); }
  function skipPart() {
    const p = parts(), at = p.findIndex((x) => x.id === STEPS[i].part);
    if (!p[at + 1]) return stop();
    go(STEPS.findIndex((s) => s.part === p[at + 1].id));
  }

  // With nothing added yet most pages are empty, so the first card offers the made-up sample data.
  async function offerSample(mine) {
    if (DEMO) return;
    try { setup = await (await fetch("/api/setup", { headers: { "X-Requested-With": "coldbook" } })).json(); } catch (_) { return; }
    if (mine !== run || !ui || !setup.empty) return;
    const note = el("p", "tour-note", "You haven't added anything yet, so most pages are empty. The tour is clearer with made-up sample data. Your own data stays separate.");
    const b = el("button", "btn su-more", "Use sample data for the tour"), err = el("p", "tour-err");
    b.type = "button"; err.setAttribute("role", "alert");
    b.addEventListener("click", async () => {
      const mix = window.DemoMixin();
      b.disabled = ui.next.disabled = true; b.textContent = "Getting the sample ready…";
      await sample(mix);
      if (!ui) return;
      b.disabled = ui.next.disabled = false; b.textContent = "Use sample data for the tour";
      err.textContent = mix.demoErr || "";
    });
    ui.extra.replaceChildren(note, b, err);
  }
  // Switch to the sample data (demo.js restarts the server on it and opens Home), and start the tour there.
  async function sample(mix) {
    save({ i: 0 });
    await mix.switchDemo("demo");
    if ((mix.demoWarnings || []).length) mix.demoErr = "A buy, a send or a recurring buy is waiting. Switch to the sample in Settings → Demo data instead.";
    if (mix.demoErr) save(null);
  }

  function finish() {
    run++;
    done = true;
    save(null);
    target = null;
    glide();
    ui.part.textContent = "All done";
    ui.title.textContent = "That's Coldbook";
    ui.fill.style.width = "100%";
    ui.skip.hidden = ui.back.hidden = true;
    ui.next.textContent = "Close";
    ui.next.disabled = false;
    ui.extra.replaceChildren();
    const link = (text, act) => { const b = el("button", "btn su-more", text); b.type = "button"; b.addEventListener("click", act); ui.extra.append(b); };
    if (DEMO) {
      ui.text.textContent = "You've been looking at sample data. When you're ready, switch back to your own and add your accounts.";
      link("Back to my data", () => { stop(); const d = app(); if (d && d.openSettings) d.openSettings("demo"); });
    } else {
      ui.text.textContent = "You can take the tour again any time from Help → Getting started.";
      link("Open the setup guide", () => { stop(); location.href = "/setup"; });
    }
    ui.next.focus({ preventScroll: true });
  }
  function stop() {
    run++;
    save(null);
    done = false;
    const d = app();
    if (d && location.pathname === "/" && d.settingsOpen) d.closeSettings();
    destroy();
  }
  function start(part) {
    const n = part ? STEPS.findIndex((s) => s.part === part) : 0;
    const d = app();
    if (d && d.helpOpen) d.closeHelp();
    go(Math.max(0, n));
  }

  window.ColdbookTour = { start, stop, sample, parts, steps: STEPS };
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-tour-start]");
    if (b) { e.preventDefault(); start(b.dataset.tourStart); }
  });
  document.addEventListener("DOMContentLoaded", () => {
    const st = read();
    if (st && STEPS[st.i] && STEPS[st.i].page === location.pathname) go(st.i);
    else if (st && location.pathname !== "/login") save(null); // you went somewhere else: the tour is over
  });
})();
