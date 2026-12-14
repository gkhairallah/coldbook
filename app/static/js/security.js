// Settings → Security: auto-lock, password, passkeys, recovery code. Merged into the dashboard component.
(function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const call = async (method, url, body) => {
    const r = await fetch(url, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || "Something went wrong");
    return j;
  };
  const ago = (t) => {
    if (!t) return "never";
    const d = new Date(t * 1000);
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: d.getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
  };

  window.SecurityMixin = () => ({
    sec: null, secErr: "", secBusy: false,
    pwOpen: false, pwNew: "", pwConfirm: "", pwErr: "",
    pkName: (window.CDPasskey ? window.CDPasskey.defaultName() : "Passkey"), pkErr: "", pkBusy: false, pkRemove: null,
    recCode: "", recCopied: false, remoteHost: "",

    async loadSecurity() {
      try { this.sec = await call("GET", "/api/auth/settings"); } catch (e) { this.secErr = e.message; }
    },
    passkeyOk() { return !!(window.CDPasskey && window.CDPasskey.supported()); },
    pkWhen: ago,
    async savePrefs(patch) {
      const before = { ...this.sec.prefs };
      this.sec.prefs = { ...this.sec.prefs, ...patch }; // feels instant; rolled back on error
      try {
        this.sec = await call("PUT", "/api/auth/settings", patch);
        if (window.CDLock) window.CDLock.setPrefs(this.sec.prefs);
        this.notify(patch.autolock === false ? "Auto-lock is off" : "Saved");
      } catch (e) { this.sec.prefs = before; this.notify(e.message); }
    },
    async saveRemote(patch) {
      try {
        if (patch.enabled === false && this.sec.here !== "localhost" && !confirm("This device will lose access right away. Turn phone access off?")) return;
        this.sec = await call("PUT", "/api/auth/remote", patch);
        if (patch.add_host) this.remoteHost = "";
        this.notify(patch.enabled === false ? "Phone access is off" : patch.remove_host ? "Address removed" : "Saved");
      } catch (e) { this.notify(e.message); }
    },
    idleLabel(m) { return m === 60 ? "1 hour" : m + " min"; },

    async changePassword() {
      this.pwErr = "";
      if (this.pwNew.length < 12) { this.pwErr = "Use at least 12 characters"; return; }
      if (this.pwNew !== this.pwConfirm) { this.pwErr = "The two passwords don't match"; return; }
      this.secBusy = true;
      try {
        await call("POST", "/api/auth/password", { password: this.pwNew });
        this.pwNew = this.pwConfirm = ""; this.pwOpen = false;
        this.notify("Password changed. Other windows were signed out");
      } catch (e) { this.pwErr = e.message; }
      finally { this.secBusy = false; }
    },

    async addPasskey() {
      this.pkErr = ""; this.pkBusy = true;
      try {
        const opts = await call("POST", "/api/auth/passkey/register/options");
        const cred = await window.CDPasskey.create(opts);
        this.sec = await call("POST", "/api/auth/passkey/register", { credential: cred, name: this.pkName });
        if (window.CDLock) window.CDLock.setPasskeys(this.sec.passkeys.length);
        this.notify("Passkey added");
      } catch (e) { this.pkErr = window.CDPasskey ? window.CDPasskey.friendly(e) : e.message; }
      finally { this.pkBusy = false; }
    },
    async removePasskey(k) {
      try {
        this.sec = await call("DELETE", "/api/auth/passkey/" + encodeURIComponent(k.id));
        if (window.CDLock) window.CDLock.setPasskeys(this.sec.passkeys.length);
        this.pkRemove = null;
        this.notify("Passkey removed from this app. You can also delete it in System Settings → Passwords");
      } catch (e) { this.notify(e.message); }
    },

    async newRecoveryCode() {
      try { this.recCode = (await call("POST", "/api/auth/recovery")).recovery_code; this.recCopied = false; }
      catch (e) { this.notify(e.message); }
    },
    async copyRecovery() {
      try { await navigator.clipboard.writeText(this.recCode); this.recCopied = true; } catch (_) { /* blocked */ }
    },
    downloadRecovery() {
      const txt = `Portfolio app recovery code\n\n${this.recCode}\n\nUse it on the lock screen: Forgot password? → Use your recovery code.\nIt works once. Created ${new Date().toLocaleString()}.\n`;
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([txt], { type: "text/plain" }));
      a.download = "Portfolio recovery code.txt";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    },
    lockNow() { if (window.CDLock) window.CDLock.lock("button"); },
  });
})();
