// Login lock on every signed-in page: auto-lock when idle or after the Mac sleeps, Lock now (L),
// and "Confirm it's you" before buys, sends and key changes. Loaded before the other scripts so
// every fetch() goes through it.
(function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const origFetch = window.fetch.bind(window);
  const chan = "BroadcastChannel" in window ? new BroadcastChannel("cd-auth") : null;
  let prefs = { autolock: true, idle_minutes: 15, lock_on_sleep: true };
  let passkeys = 0, macUnlock = false, leaving = false, lastPing = Date.now(), lastInputSeen = Date.now();

  function goLogin() {
    if (leaving) return;
    leaving = true;
    const here = location.pathname + location.search + location.hash;
    location.replace("/login" + (here === "/" ? "" : "?next=" + encodeURIComponent(here)));
  }

  async function lockNow(reason) {
    try { await origFetch("/api/auth/lock", { method: "POST", headers: H }); } catch (_) { /* server down: still leave */ }
    if (chan) chan.postMessage({ type: "locked", reason });
    goLogin();
  }

  // ---- fetch wrapper: locked -> login page; step-up -> confirm, then retry once
  window.fetch = async (input, init) => {
    const r = await origFetch(input, init);
    const a = r.headers.get("X-Auth");
    if (a === "locked") { goLogin(); return new Promise(() => {}); }
    if (r.headers.get("X-Terms") === "required" && !leaving) {  // first-run disclaimer not accepted yet
      leaving = true; location.replace("/welcome"); return new Promise(() => {});
    }
    if (a === "step-up" && !(init && init._cdRetry)) {
      if (await confirmIt()) return window.fetch(input, { ...(init || {}), _cdRetry: true });
    }
    return r;
  };
  document.addEventListener("htmx:responseError", (e) => {
    const x = e.detail && e.detail.xhr;
    if (x && x.getResponseHeader("X-Auth") === "locked") goLogin();
  });

  // ---- idle tracking, shared across tabs through localStorage
  function input() {
    const now = Date.now();
    if (now - lastInputSeen < 2000) return;
    lastInputSeen = now;
    try { localStorage.setItem("cdLastInput", String(now)); } catch (_) { /* private mode */ }
  }
  ["pointerdown", "pointermove", "keydown", "wheel", "touchstart", "scroll"].forEach((ev) =>
    window.addEventListener(ev, input, { passive: true, capture: true }));
  const lastInput = () => Math.max(lastInputSeen, +(localStorage.getItem("cdLastInput") || 0));

  let lastTick = Date.now();
  setInterval(() => {
    const now = Date.now();
    const gap = now - lastTick;
    lastTick = now;
    if (leaving) return;
    if (prefs.lock_on_sleep && gap > 180000) return lockNow("sleep"); // timers stop while the Mac sleeps (background tabs tick about once a minute)
    if (prefs.autolock && now - lastInput() > prefs.idle_minutes * 60000) return lockNow("idle");
    if (lastInput() > lastPing && now - lastPing > 50000) { // tell the server you're still here
      lastPing = now;
      origFetch("/api/auth/ping", { method: "POST", headers: H }).then((r) => { if (r.headers.get("X-Auth") === "locked") goLogin(); }).catch(() => {});
    }
  }, 5000);

  if (chan) chan.onmessage = (e) => { if (e.data && e.data.type === "locked") goLogin(); };
  window.addEventListener("storage", (e) => { if (e.key === "cdPrefs") load(); });

  async function load() {
    try {
      const s = await (await origFetch("/api/auth/status", { headers: H })).json();
      if (!s.signed_in) return goLogin();
      prefs = s.prefs || prefs;
      passkeys = s.passkeys || 0;
      macUnlock = !!s.mac_unlock;
    } catch (_) { /* server restarting; keep defaults */ }
  }
  load();

  // ---- Lock now: header button ([data-lock-now]) and the L key
  document.addEventListener("click", (e) => {
    if (e.target.closest && e.target.closest("[data-lock-now]")) { e.preventDefault(); lockNow("button"); }
  });
  document.addEventListener("keydown", (e) => {
    const t = e.target;
    if (e.key.toLowerCase() !== "l" || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
    if (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) return;
    if (document.querySelector(".lk-overlay")) return;
    lockNow("key");
  });

  // ---- "Confirm it's you" dialog (step-up)
  let pending = null;
  function confirmIt(text) {
    if (pending) return pending;
    pending = new Promise((resolve) => {
      const usePk = passkeys > 0 && window.CDPasskey && window.CDPasskey.supported();
      const ov = document.createElement("div");
      ov.className = "lk-overlay";
      ov.innerHTML = `
        <form class="lk-dialog" role="dialog" aria-modal="true" aria-labelledby="lk-t" autocomplete="off">
          <div class="lk-badge"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10.5" width="15" height="10" rx="2.5"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/></svg></div>
          <div id="lk-t" class="lk-title">Confirm it's you</div>
          <p class="lk-text"></p>
          ${usePk ? `<button type="button" class="btn btn-primary lk-wide" data-pk>
            <svg class="size-[17px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 11c0 3.5-1 6.5-3 9"/><path d="M8.5 7.8A4 4 0 0 1 16 10c0 2-.2 4-.8 6"/><path d="M5.3 9.5A7 7 0 0 1 19 10c0 1.1 0 2.2-.2 3.3"/><path d="M12 11c0 2-.3 4-1 6"/></svg>
            Use passkey</button>` : ""}
          ${macUnlock ? `<button type="button" class="btn ${usePk ? "btn-ghost" : "btn-primary"} lk-wide" data-mac>
            <svg class="size-[17px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="5" width="16" height="11" rx="1.8"/><path d="M2.5 19h19"/></svg>
            <span data-mac-label>Use this Mac</span></button>` : ""}
          ${usePk || macUnlock ? `<div class="lk-or"><span>or</span></div>` : ""}
          <input class="input lk-input" type="password" name="password" placeholder="Password" autocomplete="current-password" aria-label="Password">
          <div class="lk-err" role="alert"></div>
          <div class="lk-actions">
            <button type="button" class="btn btn-ghost" data-cancel>Cancel</button>
            <button type="submit" class="btn ${usePk || macUnlock ? "btn-ghost lk-solid" : "btn-primary"}">Confirm</button>
          </div>
        </form>`;
      ov.querySelector(".lk-text").textContent = text || `For your safety, buys, sends and key changes need your password${macUnlock ? ", passkey or this Mac's approval" : " or passkey"} again after a few minutes.`;
      document.body.appendChild(ov);
      requestAnimationFrame(() => ov.classList.add("lk-in"));
      const form = ov.querySelector("form"), pw = ov.querySelector("input"), err = ov.querySelector(".lk-err");
      const prevFocus = document.activeElement;
      if (!usePk && !macUnlock) setTimeout(() => pw.focus(), 60);
      const done = (ok) => {
        ov.classList.remove("lk-in");
        setTimeout(() => ov.remove(), 220);
        pending = null;
        if (prevFocus && prevFocus.focus) prevFocus.focus();
        resolve(ok);
      };
      const fail = (m) => { err.textContent = m; form.classList.remove("lk-shake"); void form.offsetWidth; form.classList.add("lk-shake"); };
      ov.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); done(false); } }, true);
      ov.addEventListener("mousedown", (e) => { if (e.target === ov) done(false); });
      ov.querySelector("[data-cancel]").onclick = () => done(false);
      form.onsubmit = async (e) => {
        e.preventDefault();
        if (!pw.value) { pw.focus(); return; }
        const r = await origFetch("/api/auth/reauth", { method: "POST", headers: H, body: JSON.stringify({ password: pw.value }) });
        if (r.ok) return done(true);
        pw.value = ""; pw.focus();
        fail((await r.json().catch(() => ({}))).detail || "Wrong password");
      };
      const pk = ov.querySelector("[data-pk]");
      if (pk) pk.onclick = async () => {
        try {
          pk.disabled = true;
          const o = await origFetch("/api/auth/passkey/options", { method: "POST", headers: H, body: JSON.stringify({ purpose: "reauth" }) });
          if (!o.ok) throw new Error((await o.json()).detail);
          const cred = await window.CDPasskey.get(await o.json());
          const r = await origFetch("/api/auth/passkey/verify", { method: "POST", headers: H, body: JSON.stringify({ credential: cred, purpose: "reauth" }) });
          if (r.ok) return done(true);
          fail((await r.json().catch(() => ({}))).detail || "Passkey didn't work");
        } catch (e) { fail(window.CDPasskey.friendly(e)); }
        finally { pk.disabled = false; }
      };
      const mac = ov.querySelector("[data-mac]");
      if (mac) mac.onclick = async () => {
        const label = mac.querySelector("[data-mac-label]");
        try {
          mac.disabled = true; err.textContent = "";
          label.textContent = "Answer the prompt on your Mac…";
          const r = await origFetch("/api/auth/mac", { method: "POST", headers: H, body: JSON.stringify({ purpose: "reauth" }) });
          if (r.ok) return done(true);
          fail((await r.json().catch(() => ({}))).detail || "The Mac didn't approve it");
        } catch (_) { fail("The Mac didn't approve it"); }
        finally { mac.disabled = false; label.textContent = "Use this Mac"; }
      };
    });
    return pending;
  }

  window.CDLock = { lock: lockNow, confirm: confirmIt, reload: load,
    setPrefs(p) { prefs = { ...prefs, ...p }; try { localStorage.setItem("cdPrefs", String(Date.now())); } catch (_) { /* ignore */ } },
    setPasskeys(n) { passkeys = n; }, setMacUnlock(on) { macUnlock = !!on; } };
})();
