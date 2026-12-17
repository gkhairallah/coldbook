// Settings → Plugins → Plaid bank connections: keys, Hosted Link (Plaid's own page in a new tab), logins.
(function () {
  const H = { "X-Requested-With": "coldbook", "Content-Type": "application/json" };
  const call = async (method, url, body) => {
    const r = await fetch(url, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || "Something went wrong");
    return j;
  };

  window.PlaidMixin = () => ({
    plaid: null, plBusy: "", plErr: "", plEditKeys: false, plWaiting: false, plTimer: null,
    plConfirm: null, plKeepRows: true,

    plItems() {
      const p = this.plaid;
      return p ? p.items.filter((it) => it.env === p.env) : [];
    },
    async loadPlaid() {
      try {
        this.plaid = await call("GET", "/api/plaid");
        this.plErr = "";
        if (this.plaid.link_waiting && !this.plWaiting) { this.plWaiting = true; this.plPoll(); }
      } catch (e) { this.plErr = e.message; }
    },
    async plEnv(env) {
      if (!this.plaid || this.plaid.env === env) return;
      this.plBusy = "env"; this.plErr = "";
      try { this.plaid = await call("PUT", "/api/settings/plaid", { env }); }
      catch (e) { this.plErr = e.message; }
      finally { this.plBusy = ""; }
    },
    async plSaveKeys() {
      const id = (this.$refs.plId?.value || "").trim(), secret = (this.$refs.plSecret?.value || "").trim();
      if (!id && !secret) { this.plErr = "Paste your client_id and secret"; return; }
      this.plBusy = "keys"; this.plErr = "";
      try {
        const body = { env: this.plaid.env };
        if (id) body.client_id = id;
        if (secret) body.secret = secret;
        this.plaid = await call("PUT", "/api/settings/plaid", body);
        if (this.$refs.plId) this.$refs.plId.value = "";
        if (this.$refs.plSecret) this.$refs.plSecret.value = "";
        this.plEditKeys = false;
        this.notify("Plaid keys saved");
      } catch (e) { this.plErr = e.message; }
      finally { this.plBusy = ""; }
    },
    async plRemoveKeys() {
      this.confirmRemove = null;
      try { this.plaid = await call("DELETE", "/api/settings/plaid"); this.notify("Plaid keys removed"); }
      catch (e) { this.plErr = e.message; }
    },
    // Opens the tab right away (inside the click, so it isn't blocked), then sends it to Plaid's page.
    async plLink(itemId) {
      this.plErr = ""; this.plBusy = "link";
      const tab = window.open("about:blank", "_blank");
      try {
        const r = await call("POST", "/api/plaid/link", itemId ? { item_id: itemId } : {});
        if (tab) { tab.opener = null; tab.location.href = r.url; }
        else window.open(r.url, "_blank", "noopener");
        this.plWaiting = true;
        this.plPoll();
      } catch (e) {
        if (tab) tab.close();
        this.plErr = e.message;
      } finally { this.plBusy = ""; }
    },
    plPoll() {
      clearTimeout(this.plTimer);
      if (!this.plWaiting) return;
      this.plTimer = setTimeout(async () => {
        try {
          const r = await call("POST", "/api/plaid/link/check");
          this.plaid = r.status;
          if (r.state === "waiting") return this.plPoll();
          this.plWaiting = false;
          if (r.state === "done" && r.repair) this.notify("Reconnected");
          else if (r.state === "done") this.notify("Bank linked. Its accounts are on the Accounts page");
          else if (r.state === "expired") this.plErr = "Plaid's page expired before it was finished. Press Link a bank to try again.";
          else if (r.state === "exited") this.notify("Plaid's page was closed before the bank was linked");
        } catch (e) { this.plErr = e.message; this.plWaiting = false; }
      }, 3000);
    },
    async plCancel() {
      this.plWaiting = false; clearTimeout(this.plTimer);
      try { this.plaid = await call("DELETE", "/api/plaid/link"); } catch (_) {}
    },
    async plSync() {
      this.plBusy = "sync"; this.plErr = "";
      try {
        const r = await call("POST", "/api/plaid/sync");
        this.plaid = r.status;
        const x = r.result;
        if (x) {
          const errs = Object.entries(x.errors || {});
          this.notify(`Plaid: ${x.new} new, ${x.changed} updated, ${x.removed} removed`);
          if (errs.length) this.plErr = errs.map(([k, v]) => `${k}: ${v}`).join(" · ");
        }
      } catch (e) { this.plErr = e.message; }
      finally { this.plBusy = ""; }
    },
    async plRefresh(it) {
      this.plBusy = "refresh"; this.plErr = "";
      try { await call("POST", `/api/plaid/items/${encodeURIComponent(it.item_id)}/refresh`); this.notify("Asked the bank for new transactions. Sync again in a few minutes"); }
      catch (e) { this.plErr = e.message; }
      finally { this.plBusy = ""; }
    },
    async plRemove(it) {
      this.plConfirm = null; this.plBusy = "remove"; this.plErr = "";
      try {
        const r = await call("DELETE", `/api/plaid/items/${encodeURIComponent(it.item_id)}?keep=${this.plKeepRows ? "true" : "false"}`);
        this.plaid = r.status;
        this.notify(r.kept ? "Unlinked. Its accounts stay, kept by hand" : "Unlinked and its accounts removed");
      } catch (e) { this.plErr = e.message; }
      finally { this.plBusy = ""; this.plKeepRows = true; }
    },
  });
})();
