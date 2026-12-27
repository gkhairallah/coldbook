/* Ask Coldbook: the chat panel (plugin "assistant"). Loaded only while the plugin is on (_assistant.html).
   Plain DOM, no Alpine, so it works the same on every page. Everything the model writes is rendered with
   textContent through a small Markdown subset (headings, bold, italics, code, lists, tables): no HTML, no links,
   no images, so an answer can never load anything or run anything. */
(() => {
  const root = document.getElementById("ask-root");
  if (!root) return;
  const H = { "X-Requested-With": "coldbook" };
  const $ = (sel, el = root) => el.querySelector(sel);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  // What the AI costs is always billed in US dollars, whatever currency the app counts in.
  const usd = (v) => (document.documentElement.dataset.cur === "CAD" ? "US$" : "$") + (v < 0.01 && v > 0 ? v.toFixed(4) : v.toFixed(2));

  const panel = $(".ask-panel"), list = $(".ask-list"), form = $(".ask-form"), input = $(".ask-input"),
    sendBtn = $(".ask-send"), histBox = $(".ask-history"), note = $(".ask-note"), fab = document.querySelector(".ask-fab");
  let st = null, conv = null, runId = null, busy = false, openedOnce = false;

  const SUGGEST = {
    "/": ["Summarize my net worth and what changed this month", "Which accounts grew or shrank most in the last 3 months?", "How much of my net worth is crypto, by coin?"],
    "/accounts": ["What were my 10 largest expenses last month?", "How much did I pay in subscriptions this year?", "Which accounts haven't been updated lately?"],
    "/real-estate": ["How much equity do I have in my home?", "What did I pay in property tax last year?", "How has my home's value moved this year?"],
    "/spending": ["What changed most in my spending vs last month?", "Which budgets went over three months running?", "What's my savings rate this year, month by month?"],
    "/performance": ["Why did my net worth change over the last 3 months?", "Which holdings gained or lost the most this year?", "How much of my crypto change was price vs coins added?"],
    "/tax": ["What are my realized gains this year, short vs long term?", "Which BTC lots turn long term in the next 90 days?", "Do any sales or deposits still need cost basis?"],
  };

  function view() {
    const v = localStorage.getItem("view");
    if (v === "mine") return "mine";
    if (v === "entity") {
      try { const ids = JSON.parse(localStorage.getItem("viewEntities") || "[]"); if (ids.length) return "ent:" + ids.join(","); } catch (_) {}
    }
    return "all";
  }
  const viewLabel = (v) => v === "mine" ? "Mine" : v.startsWith("ent:") ? "Selected owners" : "All";

  // ---- Markdown subset -> DOM -------------------------------------------------
  function inline(parent, text) {
    const re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*|_[^_\s][^_]*_)/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      const t = m[0];
      if (t.startsWith("**")) parent.appendChild(el("strong", null, t.slice(2, -2)));
      else if (t.startsWith("`")) parent.appendChild(el("code", null, t.slice(1, -1)));
      else parent.appendChild(el("em", null, t.slice(1, -1)));
      last = m.index + t.length;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }
  const cells = (line) => line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  function markdown(src) {
    const out = document.createDocumentFragment();
    const lines = src.replace(/\r/g, "").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      if (line.startsWith("```")) {
        const pre = el("pre"), buf = [];
        i++;
        while (i < lines.length && !lines[i].startsWith("```")) buf.push(lines[i++]);
        i++;
        pre.textContent = buf.join("\n");
        out.appendChild(pre);
        continue;
      }
      const h = /^(#{1,4})\s+(.*)$/.exec(line);
      if (h) { const e = el(h[1].length <= 2 ? "h3" : "h4"); inline(e, h[2]); out.appendChild(e); i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        const wrap = el("div", "ask-tbl"), table = el("table"), thead = el("thead"), tr = el("tr");
        const head = cells(line);
        const align = cells(lines[i + 1]).map((c) => c.endsWith(":") ? "right" : "");
        head.forEach((c, k) => { const th = el("th"); inline(th, c); if (align[k]) th.style.textAlign = align[k]; tr.appendChild(th); });
        thead.appendChild(tr); if (head.some((c) => c.trim())) table.appendChild(thead);
        const tb = el("tbody");
        i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          const r = el("tr");
          cells(lines[i]).forEach((c, k) => {
            const td = el("td"); inline(td, c);
            if (align[k] === "right" || /^[-+]?[$€£]?[-+]?[\d,.]+%?[KMB]?$/.test(c)) td.className = "num";
            r.appendChild(td);
          });
          tb.appendChild(r); i++;
        }
        table.appendChild(tb); wrap.appendChild(table); out.appendChild(wrap);
        continue;
      }
      const li = /^\s*([-*•]|\d+[.)])\s+/;
      if (li.test(line)) {
        const ordered = /^\s*\d/.test(line), ul = el(ordered ? "ol" : "ul");
        while (i < lines.length && li.test(lines[i])) {
          const item = el("li"); inline(item, lines[i].replace(li, "")); ul.appendChild(item); i++;
        }
        out.appendChild(ul);
        continue;
      }
      const p = el("p"), buf = [line];
      i++;
      while (i < lines.length && lines[i].trim() && !li.test(lines[i]) && !/^#{1,4}\s/.test(lines[i]) && !/^\s*\|/.test(lines[i]) && !lines[i].startsWith("```")) buf.push(lines[i++]);
      inline(p, buf.join(" "));
      out.appendChild(p);
    }
    return out;
  }

  // ---- messages -----------------------------------------------------------------
  function scrollDown() { list.scrollTop = list.scrollHeight; }
  function userMsg(text) {
    const m = el("div", "ask-msg u"); m.appendChild(el("div", "ask-bubble", text)); list.appendChild(m); scrollDown();
  }
  function botMsg() {
    const m = el("div", "ask-msg a"), steps = el("div", "ask-steps"), md = el("div", "ask-md"), foot = el("div", "ask-foot");
    m.append(steps, md, foot); list.appendChild(m);
    return { m, steps, md, foot, raw: "" };
  }
  function render(b) { b.md.replaceChildren(markdown(b.raw)); }
  function chip(b, label, state) {
    const c = el("span", "ask-chip " + (state || "run"));
    c.appendChild(el("i")); c.appendChild(document.createTextNode(label));
    b.steps.appendChild(c); return c;
  }
  function footer(b, info) {
    b.foot.replaceChildren();
    if (info.status === "stopped") b.foot.appendChild(el("span", "ask-muted", "Stopped"));
    if (info.cost != null && info.cost > 0) b.foot.appendChild(el("span", "ask-muted", usd(info.cost)));
    if (info.messageId && info.hasSent !== false) {
      const w = el("button", "ask-link", "What was sent"); w.type = "button";
      w.addEventListener("click", () => showSent(info.messageId));
      b.foot.appendChild(w);
    }
    if (b.raw.trim()) {
      const c = el("button", "ask-link", "Copy"); c.type = "button";
      c.addEventListener("click", async () => { try { await navigator.clipboard.writeText(b.raw.trim()); c.textContent = "Copied"; setTimeout(() => (c.textContent = "Copy"), 1500); } catch (_) {} });
      b.foot.appendChild(c);
    }
  }
  function errorLine(b, text) { b.md.appendChild(el("p", "ask-err", text)); }

  function empty() {
    list.replaceChildren();
    const box = el("div", "ask-empty");
    box.appendChild(el("div", "ask-empty-h", "Ask about your money"));
    box.appendChild(el("p", "ask-muted", "Answers come from your own Coldbook data, in the " + viewLabel(view()) + " view. Claude only reads: it can't change anything."));
    const sug = el("div", "ask-sug");
    (SUGGEST[location.pathname] || SUGGEST["/"]).forEach((q) => {
      const b = el("button", "ask-sug-b", q); b.type = "button";
      b.addEventListener("click", () => { input.value = q; ask(); });
      sug.appendChild(b);
    });
    box.appendChild(sug);
    list.appendChild(box);
  }

  // ---- asking -------------------------------------------------------------------
  function setBusy(on) {
    busy = on;
    sendBtn.classList.toggle("is-stop", on);
    sendBtn.setAttribute("aria-label", on ? "Stop" : "Ask");
    sendBtn.title = on ? "Stop" : "Ask (Enter)";
    input.disabled = false;
  }
  async function ask() {
    const q = input.value.trim();
    if (!q || busy) return;
    if (st && !st.ready) { setNote(notReady(), true); return; }
    if (list.querySelector(".ask-empty")) list.replaceChildren();
    input.value = ""; grow();
    userMsg(q);
    const b = botMsg();
    const thinking = el("div", "ask-typing"); thinking.append(el("i"), el("i"), el("i")); b.md.appendChild(thinking);
    setBusy(true);
    const chips = {};
    let pending = false, info = { status: "done" };
    const paint = () => { if (pending) return; pending = true; requestAnimationFrame(() => { pending = false; render(b); scrollDown(); }); };
    try {
      const r = await fetch("/api/assistant/chat", { method: "POST", headers: { ...H, "Content-Type": "application/json" },
        body: JSON.stringify({ question: q, conversation_id: conv, view: view(), page: location.pathname }) });
      if (!r.ok || !r.body) {
        const d = await r.json().catch(() => ({}));
        thinking.remove(); errorLine(b, d.detail || "Request failed (" + r.status + ")"); setBusy(false); return;
      }
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let k;
        while ((k = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, k); buf = buf.slice(k + 2);
          const line = chunk.split("\n").find((x) => x.startsWith("data: "));
          if (!line) continue;
          let ev; try { ev = JSON.parse(line.slice(6)); } catch (_) { continue; }
          if (ev.type === "start") { conv = ev.conversation_id; runId = ev.run_id; }
          else if (ev.type === "text") { if (thinking.isConnected) thinking.remove(); b.raw += ev.text; paint(); }
          else if (ev.type === "tool") { chips[ev.name] = chip(b, labelOf(ev.name), "run"); scrollDown(); }
          else if (ev.type === "tool_done") {
            const c = chips[ev.name] || chip(b, ev.summary, "run");
            c.className = "ask-chip " + (ev.error ? "bad" : "ok"); c.lastChild.textContent = ev.summary; delete chips[ev.name];
          }
          else if (ev.type === "error") { thinking.remove(); render(b); errorLine(b, ev.message); if (signInProblem(ev.message)) showAuth(true); }
          else if (ev.type === "done") {
            info = { status: ev.status, cost: ev.cost_usd, messageId: ev.message_id };
            if (st && st.usage) st.usage.cost_usd = ev.month_cost_usd;
          }
        }
      }
    } catch (_) {
      errorLine(b, "The connection to Coldbook was lost. Try again.");
    }
    thinking.remove();
    render(b); footer(b, info); runId = null; setBusy(false); scrollDown();
    updateNote();
    input.focus();
  }
  const LABELS = { get_overview: "Net worth", list_accounts: "Accounts", get_crypto_holdings: "Crypto holdings",
    get_history: "History", get_performance: "Performance", get_spending: "Spending", search_transactions: "Transactions",
    get_budgets: "Budgets", get_tax_summary: "Taxes", get_lots: "Tax lots" };
  const labelOf = (n) => "Looking at " + (LABELS[n] || n).toLowerCase() + "…";

  async function stop() {
    if (!runId) return;
    try { await fetch("/api/assistant/stop/" + runId, { method: "POST", headers: H }); } catch (_) {}
  }

  // ---- What was sent ------------------------------------------------------------
  async function showSent(mid) {
    const dlg = $(".ask-sent"), body = $(".ask-sent-body");
    body.replaceChildren(el("p", "ask-muted", "Loading…"));
    dlg.hidden = false;
    try {
      const r = await fetch("/api/assistant/messages/" + mid + "/sent", { headers: H });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Not found");
      body.replaceChildren();
      body.appendChild(el("p", "ask-muted", "This is exactly what Coldbook sent to Anthropic for this answer (model " + d.model + ")" + (d.earlier_messages ? ", along with the " + d.earlier_messages + " earlier " + (d.earlier_messages === 1 ? "message" : "messages") + " of this conversation." : ".")));
      const sec = (title, text) => { body.appendChild(el("div", "ask-sent-h", title)); body.appendChild(el("pre", null, text)); };
      sec("Instructions (system prompt)", (d.system || []).join("\n\n"));
      sec("Your question", d.question || "");
      (d.tool_results || []).forEach((t, n) => {
        let pretty = t.result;
        try { pretty = JSON.stringify(JSON.parse(t.result), null, 2); } catch (_) {}
        sec(`Lookup ${n + 1}: ${t.tool} ${JSON.stringify(t.input || {})}`, pretty);
      });
      if (!(d.tool_results || []).length) body.appendChild(el("p", "ask-muted", "No lookups were needed."));
    } catch (e) { body.replaceChildren(el("p", "ask-err", e.message)); }
  }

  // ---- history --------------------------------------------------------------------
  async function showHistory(on) {
    histBox.hidden = !on; list.hidden = on; form.hidden = on;
    $(".ask-hist-btn").setAttribute("aria-pressed", on ? "true" : "false");
    if (!on) return;
    histBox.replaceChildren(el("p", "ask-muted", "Loading…"));
    try {
      const r = await fetch("/api/assistant/conversations", { headers: H });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Failed");
      histBox.replaceChildren();
      const keep = d.keep_days ? `Kept for ${d.keep_days} day${d.keep_days === 1 ? "" : "s"} on this computer.` : "Kept on this computer until you delete them.";
      histBox.appendChild(el("p", "ask-muted ask-hist-note", keep));
      if (!d.conversations.length) histBox.appendChild(el("p", "ask-muted", "No conversations yet."));
      d.conversations.forEach((c) => {
        const row = el("div", "ask-hrow");
        const open = el("button", "ask-hopen"); open.type = "button";
        open.appendChild(el("span", "ask-htitle", c.title || "Untitled"));
        open.appendChild(el("span", "ask-muted", new Date(c.updated_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })));
        open.addEventListener("click", () => load(c.id));
        const del = el("button", "ask-hdel"); del.type = "button"; del.setAttribute("aria-label", "Delete conversation"); del.title = "Delete";
        del.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>';
        del.addEventListener("click", async () => {
          if (del.dataset.armed !== "1") { del.dataset.armed = "1"; del.classList.add("is-armed"); setTimeout(() => { del.dataset.armed = ""; del.classList.remove("is-armed"); }, 3000); return; }
          await fetch("/api/assistant/conversations/" + c.id, { method: "DELETE", headers: H });
          if (conv === c.id) { conv = null; empty(); }
          row.remove();
        });
        row.append(open, del);
        histBox.appendChild(row);
      });
    } catch (e) { histBox.replaceChildren(el("p", "ask-err", e.message)); }
  }
  async function load(cid) {
    const r = await fetch("/api/assistant/conversations/" + cid, { headers: H });
    if (!r.ok) return;
    const d = await r.json();
    conv = d.id;
    list.replaceChildren();
    d.messages.forEach((m) => {
      if (m.role === "user") { userMsg(m.text); return; }
      const b = botMsg(); b.raw = m.text; render(b);
      (m.steps || []).forEach((s) => chip(b, s.summary || s.tool, s.error ? "bad" : "ok"));
      footer(b, { status: m.status, cost: m.cost_usd, messageId: m.id, hasSent: m.has_sent });
    });
    showHistory(false);
    scrollDown();
  }
  function newChat() { conv = null; showHistory(false); empty(); input.focus(); }

  // ---- Anthropic sign-in: notice when it has expired and sign in again from here -------------
  const authBar = $(".ask-auth"), authText = $(".ask-auth-text"), authBtn = $(".ask-auth-btn");
  let checkedAt = 0;
  const usesAnt = () => st && st.auth === "ant" && !st.demo && !st.remote && st.ant_found;
  const signInProblem = (msg) => usesAnt() && /sign-in|signed in|ant auth login/i.test(msg || "");
  function showAuth(on, text) {
    authBar.hidden = !on;
    authText.textContent = text || "Your Anthropic sign-in has expired.";
    authBtn.disabled = false; authBtn.textContent = "Sign in again";
  }
  async function checkSignIn() {
    if (!usesAnt() || Date.now() - checkedAt < 240000) return;
    checkedAt = Date.now();
    try {
      const r = await fetch("/api/assistant/ant-check", { method: "POST", headers: H });
      const d = r.ok ? await r.json() : null;
      if (d) showAuth(!d.ok);
    } catch (_) {}
  }
  async function signIn() {
    const w = window.open("", "_blank");  // opened during the click so the browser allows it
    authBtn.disabled = true; authBtn.textContent = "Waiting…";
    authText.textContent = "Approve in the new tab, then come back here.";
    try {
      const r = await fetch("/api/assistant/ant-login", { method: "POST", headers: H });
      const d = await r.json().catch(() => ({}));
      const url = r.ok && d.login && d.login.url;
      if (!url) { if (w) w.close(); showAuth(true, d.detail || (d.login && d.login.error) || "The sign-in didn't start. Try again."); return; }
      if (w) { w.opener = null; w.location.href = url; } else window.open(url, "_blank", "noopener");
      for (let i = 0; i < 240; i++) {
        await new Promise((res) => setTimeout(res, 1500));
        const s = await (await fetch("/api/assistant/ant-setup", { headers: H })).json().catch(() => null);
        if (!s || s.login.state === "running") continue;
        if (s.login.state === "done") { showAuth(false); checkedAt = Date.now(); setNote("Signed in. Ask away."); input.focus(); }
        else showAuth(true, s.login.error || "The sign-in didn't finish. Try again.");
        return;
      }
      showAuth(true);
    } catch (_) { if (w) w.close(); showAuth(true, "The sign-in didn't start. Try again."); }
  }
  authBtn.addEventListener("click", signIn);

  // ---- status and open/close ------------------------------------------------------------
  function setNote(text, warn) { note.textContent = text; note.classList.toggle("is-warn", !!warn); }
  function notReady() {
    return st.auth === "ant"
      ? "Finish the Anthropic sign-in in Settings → Plugins → Ask Coldbook (two clicks)."
      : "Add your Anthropic API key in Settings → Plugins → Ask Coldbook to start.";
  }
  function updateNote() {
    if (!st) return;
    if (!st.ready) return setNote(notReady(), true);
    if (st.over_cap) return setNote(`This month's cap of ${usd(st.cap_usd)} is reached. Change it in Settings → Plugins.`, true);
    const spent = st.usage ? st.usage.cost_usd : 0;
    setNote((st.demo ? "Demo mode: scripted answers from the sample data. " : "Answers can be wrong: check figures that matter on their page. ")
      + (st.demo ? "" : `This month: ${usd(spent)}` + (st.cap_usd ? ` of ${usd(st.cap_usd)}` : "") + "."));
  }
  async function refresh() {
    try { const r = await fetch("/api/assistant/status", { headers: H }); if (r.ok) st = await r.json(); } catch (_) {}
    $(".ask-view").textContent = viewLabel(view());
    updateNote();
    checkSignIn();
  }
  function open() {
    if (!panel.hidden) return;
    panel.hidden = false;
    requestAnimationFrame(() => panel.classList.add("is-open"));
    fab && fab.setAttribute("aria-expanded", "true");
    document.documentElement.classList.add("ask-is-open");
    refresh();
    if (!openedOnce) { openedOnce = true; empty(); }
    setTimeout(() => input.focus(), 60);
  }
  function close() {
    panel.classList.remove("is-open");
    fab && fab.setAttribute("aria-expanded", "false");
    document.documentElement.classList.remove("ask-is-open");
    setTimeout(() => { if (!panel.classList.contains("is-open")) panel.hidden = true; }, 220);
  }
  function grow() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; }

  fab && fab.addEventListener("click", () => (panel.hidden ? open() : close()));
  document.querySelectorAll("[data-ask-open]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); open(); }));
  $(".ask-close").addEventListener("click", close);
  $(".ask-new").addEventListener("click", newChat);
  $(".ask-hist-btn").addEventListener("click", () => showHistory(histBox.hidden));
  $(".ask-sent-close").addEventListener("click", () => ($(".ask-sent").hidden = true));
  $(".ask-sent").addEventListener("click", (e) => { if (e.target.classList.contains("ask-sent")) e.currentTarget.hidden = true; });
  form.addEventListener("submit", (e) => { e.preventDefault(); busy ? stop() : ask(); });
  input.addEventListener("input", grow);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); busy ? null : ask(); }
  });
  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "") || document.activeElement?.isContentEditable;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); panel.hidden ? open() : close(); return; }
    if (e.key === "/" && !typing && panel.hidden) { e.preventDefault(); open(); return; }
    if (e.key === "Escape" && !panel.hidden) {
      if (!$(".ask-sent").hidden) $(".ask-sent").hidden = true; else close();
    }
  });
  window.addEventListener("storage", (e) => { if (e.key === "view" || e.key === "viewEntities") $(".ask-view").textContent = viewLabel(view()); });
})();
