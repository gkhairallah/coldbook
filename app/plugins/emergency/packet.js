/* Opens the packet (runs inside the packet file, offline). The mirror image of packet.py. Text is only ever set with
   textContent, so nothing written in the packet can act as a page. */
(() => {
  const D = JSON.parse(document.getElementById("data").textContent);
  const app = document.getElementById("app");
  const ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const enc = new TextEncoder();
  const bytes = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const button = (text, cls, fn) => { const b = el("button", cls, text); b.type = "button"; b.addEventListener("click", fn); return b; };
  const longDate = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-US", { year: "numeric", month: "long", day: "numeric" });

  // ---- the codes
  async function check(label, body) {
    const h = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(`coldbook-code/1|${label}|${body}`)));
    return ALPHABET[h[0] % 32] + ALPHABET[h[1] % 32];
  }
  // {label, body} for a complete code, or {error}. The letter in front may be left out: the last two characters tell.
  async function parse(text) {
    const s = text.toUpperCase().replace(/[^A-Z0-9]/g, "");
    if (!s) return { error: "" };
    for (const raw of s.length === 29 ? [s.slice(1)] : s.length === 28 ? [s] : []) {
      for (const label of "ABC") if ((await check(label, raw.slice(0, 26))) === raw.slice(26)) return { label, body: raw.slice(0, 26) };
      return { error: "Something is typed wrong. Compare it with the paper, one group at a time. Codes never use the digits 0 and 1 or the letters O and I." };
    }
    return { error: s.length < 28 ? `${s.length} characters so far. Type the whole code.` : "That's too long. Type one code in each box." };
  }
  const aad = (what) => enc.encode(`coldbook-packet/1|${D.id}|${D.made}|${D.practice ? 1 : 0}|${what}`);
  async function decrypt(key, box, what) {
    return new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv: bytes(box.n), additionalData: aad(what) }, key, bytes(box.c)));
  }
  async function open(x, y) {
    const [a, b] = x.label < y.label ? [x, y] : [y, x], pair = a.label + b.label;
    const secret = await crypto.subtle.importKey("raw", enc.encode(`${a.body}|${b.body}`), "HKDF", false, ["deriveKey"]);
    const kek = await crypto.subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt: bytes(D.id), info: enc.encode(`coldbook-packet/1|${pair}`) },
      secret, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
    const raw = await decrypt(kek, D.wraps[pair], pair);
    const key = await crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["decrypt"]);
    return JSON.parse(new TextDecoder().decode(await decrypt(key, D, "content")));
  }

  function start(...nodes) {
    app.replaceChildren();
    if (D.practice) app.append(el("div", "practice", "Practice packet. Everything in it is made up."));
    app.append(...nodes);
    window.scrollTo(0, 0);
  }

  function askCodes() {
    const inputs = [0, 1].map((i) => {
      const input = el("input", "code"), hint = el("div", "hint"), label = el("label", "", i ? "Second code" : "First code");
      input.id = "code" + i; label.htmlFor = input.id; input.autocomplete = "off"; input.spellcheck = false;
      input.setAttribute("autocapitalize", "characters"); hint.setAttribute("aria-live", "polite");
      input.addEventListener("input", async () => {
        const typed = input.value, r = await parse(typed);
        if (typed !== input.value) return;
        hint.className = "hint" + (r.label ? " ok" : r.error.startsWith("Something") ? " bad" : "");
        hint.textContent = r.label ? `Code ${r.label} is complete.` : r.error;
      });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
      return { input, hint, label };
    });
    const err = el("p", "err"), btn = button("Open the packet", "main", () => go());
    err.setAttribute("role", "alert");
    async function go() {
      err.textContent = "";
      const [x, y] = await Promise.all(inputs.map((i) => parse(i.input.value)));
      if (!x.label || !y.label) { err.textContent = "Type two complete codes."; return; }
      if (x.label === y.label) { err.textContent = `Both are code ${x.label}. You need two different ones.`; return; }
      btn.disabled = true;
      let doc;
      try { doc = await open(x, y); }
      catch (_) { btn.disabled = false; err.textContent = "These two codes don't open this packet. They may belong to an older or newer one. Look for another copy of the packet, or for the third code."; return; }
      inputs.forEach((i) => (i.input.value = ""));
      askQuestions(doc);
    }
    const nodes = [el("h1", "", "Emergency packet"), el("p", "soft", `Made ${longDate(D.made)}`),
      el("p", "", "This file opens with any two of three codes: code A on a printed card, code B kept in a safe place, and code C, which arrives by email. Take your time. Nothing is lost if you mistype, and you can try as often as you like."),
      el("p", "small soft", "Opening it changes nothing and moves no money. It works without the internet. Never type these codes into a website, and never give them to anyone who calls or writes to you.")];
    inputs.forEach((i) => nodes.push(i.label, i.input, i.hint));
    const row = el("div", "row"); row.append(btn); nodes.push(row, err);
    start(...nodes);
    if (!(window.crypto && crypto.subtle)) { btn.disabled = true; err.textContent = "This browser can't open the packet. Copy the file to a computer and open it in Chrome or Edge."; }
    else inputs[0].input.focus();
  }

  // ---- the personal questions: a check among people, not the lock (the codes are), so they never shut anyone out for good
  function askQuestions(doc) {
    const qs = doc.questions || [], need = Math.min(doc.need || qs.length, qs.length);
    if (!qs.length) return show(doc);
    let rounds = 0;
    const err = el("p", "err"), rows = qs.map((q, i) => {
      const label = el("label", "", q.q), input = el("input"), hint = el("div", "hint");
      input.id = "q" + i; label.htmlFor = input.id; input.autocomplete = "off"; input.spellcheck = false;
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
      return { q, label, input, hint, ok: false };
    });
    err.setAttribute("role", "alert");
    const btns = el("div", "row");
    btns.append(button("Continue", "main", () => go()));
    function go() {
      for (const r of rows) {
        if (r.ok) continue;
        r.ok = EmergencyMatch.any(r.input.value, r.q.answers);
        r.input.disabled = r.ok;
        r.hint.className = "hint" + (r.ok ? " ok" : "");
        r.hint.textContent = r.ok ? "That's it." : r.q.hint && r.input.value.trim() ? "Hint: " + r.q.hint : "";
      }
      const good = rows.filter((r) => r.ok).length;
      if (good >= need) return show(doc);
      if (++rounds === 3) btns.append(button("Open it anyway", "", () => show(doc)));
      err.textContent = `${good} of ${need} so far. Spelling doesn't have to be exact.` + (rounds >= 3 ? " If you can't remember, you can open it anyway." : "");
    }
    const nodes = [el("h1", "", "The codes are right"), el("p", "", need < qs.length ? `Now answer ${need} of these ${qs.length} questions. Spelling doesn't have to be exact.` : "Now a question or two. Spelling doesn't have to be exact.")];
    rows.forEach((r) => nodes.push(r.label, r.input, r.hint));
    start(...nodes, btns, err);
    rows[0].input.focus();
  }

  // ---- the packet itself
  function list(pairs) {
    const dl = el("dl");
    for (const [k, v, secret] of pairs) {
      if (!v) continue;
      const dd = el("dd");
      if (secret) {
        const span = el("span", "secret", "••••••••••"), b = button("Show", "mini", () => {
          const shown = b.textContent === "Hide";
          span.textContent = shown ? "••••••••••" : v; b.textContent = shown ? "Show" : "Hide";
        });
        b.dataset.show = "1";
        dd.append(span, b);
      } else dd.textContent = v;
      dl.append(el("dt", "", k), dd);
    }
    return dl;
  }
  function cards(title, intro, rows, make) {
    if (!rows || !rows.length) return [];
    const out = [el("h2", "", title)];
    if (intro) out.push(el("p", "soft", intro));
    for (const r of rows) {
      const c = el("section", "card"), [name, pairs] = make(r);
      c.append(el("h3", "", name), list(pairs));
      out.push(c);
    }
    return out;
  }
  function show(doc) {
    const nodes = [el("h1", "", doc.owner ? `From ${doc.owner}` : "Emergency packet"), el("p", "soft", `Made ${longDate(D.made)}. Things may have changed since then.`)];
    const tools = el("div", "row noprint");
    tools.append(button("Show all passwords", "", () => app.querySelectorAll("button[data-show]").forEach((b) => b.textContent === "Show" && b.click())),
      button("Print", "", () => window.print()));
    nodes.push(tools);
    for (const [title, key] of [["Read this first", "first"], ["The first week", "week"], ["The first months", "month"], ["Please don't", "avoid"]]) {
      const text = (doc.letter || {})[key];
      if (text) { const c = el("section", "card text", text); nodes.push(el("h2", "", title), c); }
    }
    nodes.push(
      ...cards("People to call", "", doc.people, (p) => [p.name, [["Who", p.role], ["Phone", p.phone], ["Email", p.email], ["Notes", p.notes]]]),
      ...cards("How to get in", "These few open everything else.", doc.keys, (k) => [k.name, [["User name", k.username], ["Password or code", k.secret, true], ["Notes", k.notes]]]),
      ...cards("Hardware wallets, papers and safe places", "Recovery words and passphrases are never written in this file, only where they are. Anyone who asks you for recovery words is trying to steal from you.", doc.places,
        (p) => [p.name, [["Where", p.where], ["Notes", p.notes]]]),
      ...cards("Accounts", "Banks and exchanges have their own process after a death. Ask them, or the lawyer, before signing in as someone else.", doc.accounts,
        (a) => [a.name, [["With", a.institution], ["Type", a.kind], ["Belongs to", a.owner], ["User name", a.username], ["What to do", a.notes]]]));
    start(...nodes);
  }

  askCodes();
})();
