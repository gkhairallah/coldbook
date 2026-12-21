// Lock screen: unlock (password, passkey or this Mac's own prompt), first-run setup, forgot password, recovery code.
(function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const card = document.querySelector(".login-card");
  const $ = (s, el = document) => el.querySelector(s);
  const params = new URLSearchParams(location.search);
  const nextRaw = params.get("next") || "/";
  const next = /^\/(?!\/)/.test(nextRaw) && !nextRaw.includes("\\") ? nextRaw : "/";
  let status = { setup: false, passkeys: 0, retry_after: 0 };
  let afterCode = "passkey"; // where Continue goes after the recovery code

  const post = async (url, body) => {
    const r = await fetch(url, { method: "POST", headers: H, body: JSON.stringify(body || {}) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(j.detail || "Something went wrong"); e.status = r.status; e.wait = +(r.headers.get("Retry-After") || 0); throw e; }
    return j;
  };

  function show(view) {
    card.dataset.view = view;
    document.querySelectorAll(".login-view").forEach((v) => { v.hidden = v.dataset.for !== view; });
    const v = $(`.login-view[data-for="${view}"]`);
    v.classList.remove("login-in"); void v.offsetWidth; v.classList.add("login-in");
    const f = v.querySelector("input:not([hidden]):not([type=checkbox])");
    if (f && view !== "code") setTimeout(() => f.focus(), 80);
    document.title = { setup: "Create a password", forgot: "Forgot password", code: "Recovery code", passkey: "Add a passkey" }[view] + " · Coldbook";
    if (view === "signin") document.title = "Locked · Coldbook";
  }

  function err(form, msg) {
    const e = form.querySelector(".login-err") || form.parentElement.querySelector(".login-err");
    e.textContent = msg || "";
    if (msg) { card.classList.remove("lk-shake"); void card.offsetWidth; card.classList.add("lk-shake"); }
  }

  function finish() {
    card.classList.add("login-out");
    setTimeout(() => location.replace(next), 260);
  }

  // ---- countdown after too many tries
  let waitT = null;
  function waitFor(s, form) {
    clearInterval(waitT);
    const btns = form.querySelectorAll("button, input");
    const tick = () => {
      if (s <= 0) { clearInterval(waitT); btns.forEach((b) => (b.disabled = false)); err(form, ""); form.querySelector("input[type=password]")?.focus(); return; }
      btns.forEach((b) => (b.disabled = true));
      const m = Math.floor(s / 60), r = s % 60;
      form.querySelector(".login-err").textContent = `Too many tries. Try again in ${m ? m + ":" + String(r).padStart(2, "0") : r + " s"}`;
      s -= 1;
    };
    tick();
    waitT = setInterval(tick, 1000);
  }

  // ---- password strength (length and variety; no rules to game)
  function strength(pw) {
    if (!pw) return 0;
    let kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter((r) => r.test(pw)).length;
    const words = pw.trim().split(/\s+/).length;
    let s = pw.length >= 20 || words >= 4 ? 3 : pw.length >= 16 ? 2 : pw.length >= 12 ? 1 : 0;
    if (s && kinds >= 3) s += 1;
    return Math.min(4, s);
  }
  const meter = $(".pw-meter");
  $('[data-form="setup"] input[name=password]').addEventListener("input", (e) => {
    const s = strength(e.target.value);
    meter.dataset.s = s;
    meter.title = ["Too short", "OK", "Good", "Strong", "Very strong"][s];
  });

  function checkPair(form) {
    const pw = form.password.value, c = form.confirm.value;
    if (pw.length < 12) return "Use at least 12 characters";
    if (pw !== c) return "The two passwords don't match";
    return "";
  }

  // ---- sign in
  $('[data-form="signin"]').addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    if (!f.password.value) return;
    f.classList.add("busy");
    try { await post("/api/auth/login", { password: f.password.value }); finish(); }
    catch (x) {
      f.password.value = "";
      if (x.wait) waitFor(x.wait, f); else err(f, x.message);
      f.password.focus();
    } finally { f.classList.remove("busy"); }
  });

  async function passkeyLogin(btn, form) {
    try {
      btn.disabled = true;
      const opts = await post("/api/auth/passkey/options", { purpose: "login" });
      const cred = await window.CDPasskey.get(opts);
      await post("/api/auth/passkey/verify", { credential: cred, purpose: "login" });
      return true;
    } catch (x) {
      if (x.wait) waitFor(x.wait, form); else err(form, window.CDPasskey.friendly(x));
      return false;
    } finally { btn.disabled = false; }
  }
  $("[data-pk-login]").addEventListener("click", async (e) => { if (await passkeyLogin(e.currentTarget, $('[data-form="signin"]'))) finish(); });
  async function macLogin(btn, form) {
    const label = btn.querySelector("[data-mac-label]"), was = label.textContent;
    try {
      btn.disabled = true; err(form, "");
      label.textContent = "Answer the prompt on your Mac…";
      await post("/api/auth/mac", { purpose: "login" });
      return true;
    } catch (x) {
      if (x.wait) waitFor(x.wait, form); else err(form, x.message);
      return false;
    } finally { btn.disabled = false; label.textContent = was; }
  }
  $("[data-mac-login]")?.addEventListener("click", async (e) => { if (await macLogin(e.currentTarget, $('[data-form="signin"]'))) finish(); });
  $("[data-pk-login-reset]").addEventListener("click", async (e) => {
    if (await passkeyLogin(e.currentTarget, $('[data-form="recover"]'))) {
      card.classList.add("login-out");
      setTimeout(() => location.replace("/#settings/security"), 260);
    }
  });

  // ---- first run
  $('[data-form="setup"]').addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target, m = checkPair(f);
    if (m) return err(f, m);
    try {
      const r = await post("/api/auth/setup", { password: f.password.value });
      f.reset();
      afterCode = window.CDPasskey.supported() ? "passkey" : "done";
      showCode(r.recovery_code);
    } catch (x) { err(f, x.message); }
  });

  // ---- recovery code
  $('[data-form="recover"]').addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target, m = checkPair(f);
    if (m) return err(f, m);
    try {
      const r = await post("/api/auth/recover", { code: f.code.value, password: f.password.value });
      f.reset();
      afterCode = "done";
      showCode(r.recovery_code);
    } catch (x) {
      if (x.wait) waitFor(x.wait, f); else err(f, x.message);
    }
  });

  let code = "";
  function showCode(c) {
    code = c;
    $("[data-code]").textContent = c;
    $("[data-ack]").checked = false;
    $("[data-code-done]").disabled = true;
    show("code");
  }
  $("[data-ack]").addEventListener("change", (e) => { $("[data-code-done]").disabled = !e.target.checked; });
  $("[data-copy]").addEventListener("click", async (e) => {
    try { await navigator.clipboard.writeText(code); e.target.textContent = "Copied"; setTimeout(() => (e.target.textContent = "Copy"), 1600); } catch (_) { /* clipboard blocked */ }
  });
  $("[data-download]").addEventListener("click", () => {
    const txt = `Coldbook recovery code\n\n${code}\n\nUse it on the lock screen: Forgot password? → Use your recovery code.\nIt works once. Created ${new Date().toLocaleString()}.\n`;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([txt], { type: "text/plain" }));
    a.download = "Coldbook recovery code.txt";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });
  $("[data-print]").addEventListener("click", () => window.print());
  $("[data-code-done]").addEventListener("click", () => {
    code = "";
    $("[data-code]").textContent = "";
    if (afterCode === "passkey") show("passkey"); else finish();
  });

  // ---- add a passkey right after setup (already signed in, so no step-up needed yet)
  $("[data-pk-add]").addEventListener("click", async (e) => {
    const b = e.currentTarget, out = $("[data-pk-err]");
    try {
      b.disabled = true; out.textContent = "";
      const opts = await post("/api/auth/passkey/register/options");
      const cred = await window.CDPasskey.create(opts);
      await post("/api/auth/passkey/register", { credential: cred, name: window.CDPasskey.defaultName() });
      b.textContent = "Passkey added";
      setTimeout(finish, 500);
    } catch (x) { out.textContent = window.CDPasskey.friendly(x); b.disabled = false; }
  });
  $("[data-finish]").addEventListener("click", finish);

  document.querySelectorAll("[data-go]").forEach((b) => b.addEventListener("click", () => show(b.dataset.go)));

  // ---- start
  (async () => {
    try { status = await (await fetch("/api/auth/status", { headers: H })).json(); } catch (_) { /* keep defaults */ }
    if (status.signed_in) return location.replace(next);
    const pk = status.passkeys > 0 && window.CDPasskey.supported();
    $("[data-pk-login]").hidden = !pk;
    const macBtn = $("[data-mac-login]"), mac = !!(status.mac_unlock && macBtn);
    if (macBtn) {
      macBtn.hidden = !mac;
      $("[data-mac-fine]").hidden = !mac;
      macBtn.classList.toggle("btn-primary", mac && !pk);
      macBtn.classList.toggle("btn-ghost", pk);
    }
    $("[data-pk-or]").hidden = !(pk || mac);
    $("[data-pk-reset]").hidden = !pk;
    $("[data-n-code]").textContent = pk ? "2" : "1";
    $("[data-n-term]").textContent = pk ? "3" : "2";
    if (!status.setup) return show("setup");
    show("signin");
    if (status.retry_after) waitFor(status.retry_after, $('[data-form="signin"]'));
  })();
})();
