/* Emergency packet page (Alpine.js, app/plugins/emergency). Saves as you type to the encrypted working copy; the
   packet file and the codes come from the server and are only ever downloaded, printed or copied. */
(() => {
  const H = { "X-Requested-With": "coldbook" };
  const DEMO = document.documentElement.dataset.demo === "1";
  async function api(path, method = "GET", body) {
    const init = { method, headers: body === undefined ? H : { ...H, "Content-Type": "application/json" } };
    if (body !== undefined) init.body = JSON.stringify(body);
    const r = await fetch("/api/emergency" + path, init);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`); e.status = r.status; throw e; }
    return d;
  }
  const BLANK = {
    accounts: { ref: "", name: "", institution: "", kind: "", owner: "", username: "", notes: "" },
    keys: { name: "", username: "", secret: "", notes: "" },
    places: { name: "", where: "", notes: "" },
    people: { name: "", role: "", phone: "", email: "", notes: "" },
    questions: { q: "", answers: [""], hint: "" },
  };
  let nextId = 1;
  const withIds = (doc) => { for (const k of Object.keys(BLANK)) for (const r of doc[k]) r._id = nextId++; return doc; };
  const plain = (doc) => { const d = JSON.parse(JSON.stringify(doc)); for (const k of Object.keys(BLANK)) for (const r of d[k]) delete r._id; return d; };
  const dFmt = new Intl.DateTimeFormat("en-US", { year: "numeric", month: "long", day: "numeric", timeZone: "UTC" });

  document.addEventListener("alpine:init", () => {
    Alpine.data("emergency", () => ({
      st: null, doc: null, codes: null, rev: 0, known: [], loading: true, error: "",
      pw: "", pw2: "", busy: false, pwErr: "", saveState: "", saveErr: "", saveTimer: null, saving: null, last: "", refused: [], leave: false, kept: null,
      shown: {}, tries: {}, printing: "", showCodes: false, practice: null, confirm: "", editPw: null, openAcct: null,
      discreet: localStorage.getItem("discreet") === "1", toast: "", toastTimer: null, demo: DEMO,

      async init() {
        document.documentElement.classList.toggle("discreet", this.discreet);
        window.addEventListener("beforeunload", (e) => { if (this.dirty()) { this.flush(); e.preventDefault(); } });
        window.addEventListener("afterprint", () => { this.printing = ""; document.body.classList.remove("em-print"); });
        try { this.st = await api("/status"); if (this.st.open) await this.load(); }
        catch (e) { this.error = e.message; }
        this.loading = false;
        this.$watch("doc", () => this.touch());
      },
      async load() {
        const r = await api("/doc");
        this.doc = withIds(r.doc); this.codes = r.codes; this.rev = r.rev; this.known = r.known;
        this.last = JSON.stringify(plain(this.doc)); this.saveState = "";
      },

      // ---- the emergency password
      async submitPw() {
        this.pwErr = "";
        if (!this.st.exists && this.pw !== this.pw2) { this.pwErr = "The two passwords aren't the same"; return; }
        this.busy = true;
        try {
          this.st = await api(this.st.exists ? "/open" : "/setup", "POST", { password: this.pw });
          await this.load();
          if (this.kept && this.kept.rev === this.rev) this.doc = this.kept.doc;  // typed just before it closed itself
          this.kept = null;
        } catch (e) { this.pwErr = e.message; }
        finally { this.busy = false; this.pw = ""; this.pw2 = ""; }
      },
      async shut() {
        // Never a trap: when saving doesn't work, a second click closes without it.
        if (!(await this.flush()) && this.doc && !this.leave) { this.leave = true; return; }
        await api("/close", "POST").catch(() => {});
        this.forget();
      },
      forget() { this.doc = null; this.refused = []; this.leave = false; this.saveErr = ""; this.codes = null; this.shown = {}; this.tries = {}; this.practice = null; this.showCodes = false; this.saveState = ""; this.last = ""; if (this.st) this.st.open = false; },
      async changePw() {
        this.pwErr = "";
        if (this.editPw.a !== this.editPw.b) { this.pwErr = "The two new passwords aren't the same"; return; }
        this.busy = true;
        try { await this.flush(); await api("/password", "PUT", { current: this.editPw.old, new: this.editPw.a }); this.editPw = null; this.say("Emergency password changed"); }
        catch (e) { this.pwErr = e.message; }
        finally { this.busy = false; }
      },
      async erase() {
        this.busy = true;
        try { this.st = await api("", "DELETE"); this.forget(); this.confirm = ""; this.say("Erased from this computer"); }
        catch (e) { this.say(e.message); }
        finally { this.busy = false; }
      },

      // ---- saving
      dirty() { return !!this.doc && !DEMO && JSON.stringify(plain(this.doc)) !== this.last; },
      touch() {
        if (!this.dirty()) return;
        this.saveState = "Saving…";
        clearTimeout(this.saveTimer);
        this.saveTimer = setTimeout(() => this.flush(), 900);
      },
      // True when everything is saved. One save at a time, so a slow one can't overtake the next.
      async flush() {
        clearTimeout(this.saveTimer);
        if (this.saving) await this.saving;
        if (!this.dirty()) return !this.saveErr;
        const doc = plain(this.doc), text = JSON.stringify(doc), ids = {};
        for (const k of Object.keys(BLANK)) ids[k] = this.doc[k].map((r) => r._id);
        this.saving = api("/doc", "PUT", { doc, rev: this.rev }).then((r) => {
          this.rev = r.rev; this.last = text; this.saveErr = ""; this.leave = false;
          // "places.1.notes" becomes the row's own id, which stays right when rows are added or removed
          this.refused = r.refused.map((p) => { const [list, i, ...f] = p.split("."); return ids[list] ? { list, id: ids[list][i], n: +i + 1, field: f.join(".") } : { list: "", id: 0, n: 0, field: p }; });
          this.saveState = this.refused.length ? "Saved, except what is marked" : "Saved";
          return true;
        }).catch((e) => {
          this.saveErr = e.message; this.saveState = "Not saved";
          if (e.status === 423) { this.kept = { doc: this.doc, rev: this.rev }; this.forget(); this.pwErr = "It closed itself after a while without changes. Enter the emergency password again to save what you just typed."; }
          return false;
        });
        const ok = await this.saving;
        this.saving = null;
        if (ok && this.dirty()) this.touch();
        return ok;
      },

      // ---- boxes with recovery words or a private key: never saved, marked on the page
      bad(id, field) { return this.refused.some((b) => b.id === id && b.field === field); },
      where(b) {
        const part = { accounts: "Accounts", keys: "How to get in", places: "Hardware wallets, papers and safe places", people: "People to call", questions: "Personal questions" }[b.list];
        const box = { "letter.first": "The first day", "letter.week": "The first week", "letter.month": "The first months", "letter.avoid": "Please don't", owner: "Your name", reader: "Who it's for",
          packet_at: "Where the copies will be", name: b.list === "people" || b.list === "accounts" ? "Name" : "What", where: "Where", notes: b.list === "accounts" ? "What to do" : "Notes", secret: "Password or code", username: "User name",
          q: "Question", hint: "Hint", institution: "Institution", kind: "Type", owner_: "Belongs to", role: "Who they are", phone: "Phone", email: "Email" };
        const f = b.list === "accounts" && b.field === "owner" ? "owner_" : b.field;
        return part ? `${part}, number ${b.n}: ${box[f] || "Accepted answers"}` : box[f] || "Read this first";
      },
      showBad(b) {
        if (b.list === "accounts") this.openAcct = b.id;
        this.$nextTick(() => { const el = document.querySelector(`[data-box="${b.id}.${b.field}"]`); if (el) { el.scrollIntoView({ block: "center" }); el.focus({ preventScroll: true }); } });
      },
      clearBad() {
        for (const b of this.refused) {
          let at = b.list ? this.doc[b.list].find((r) => r._id === b.id) : this.doc;
          const path = b.field.split("."), last = path.pop();
          for (const p of path) at = at?.[p];
          if (at) at[last] = "";
        }
      },

      // ---- the lists
      add(list) { const r = { ...JSON.parse(JSON.stringify(BLANK[list])), _id: nextId++ }; this.doc[list].push(r); if (list === "accounts") this.openAcct = r._id; return r; },
      drop(list, r) {
        const at = this.doc[list].indexOf(r);
        this.doc[list].splice(at, 1);
      },
      missing() { const have = new Set(this.doc.accounts.map((a) => a.ref)); return this.known.filter((a) => !have.has(a.ref)); },
      fillIn() { const n = this.missing(); for (const a of n) this.doc.accounts.push({ ...a, _id: nextId++ }); this.say(n.length === 1 ? "1 account added" : `${n.length} accounts added`); },
      unfinished() { return this.doc.accounts.filter((a) => !a.username && !a.notes).length; },
      asked() { return this.doc.questions.filter((q) => q.q.trim() && q.answers.some((a) => a.trim())); },
      tried(q) { const t = (this.tries[q._id] || "").trim(); return t ? (window.EmergencyMatch.any(t, q.answers.filter((a) => a.trim())) ? "yes" : "no") : ""; },

      // ---- the packet, the codes and the cards
      save(file) {
        const url = URL.createObjectURL(new Blob([file.html], { type: "text/html" })), a = document.createElement("a");
        a.href = url; a.download = file.filename; document.body.append(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
      },
      async make() {
        this.busy = true;
        try {
          if (!(await this.flush())) throw new Error(this.saveErr || "Save first");
          if (this.refused.length) throw new Error("Clear the marked boxes first. They aren't in the packet");
          const r = await api("/packet", "POST", {});
          this.st = r.status; this.save(r); this.say("The packet is in your Downloads");
        } catch (e) { this.say(e.message); }
        finally { this.busy = false; }
      },
      async makePractice() {
        this.busy = true;
        try { this.practice = await api("/practice", "POST", {}); this.save(this.practice); }
        catch (e) { this.say(e.message); }
        finally { this.busy = false; }
      },
      async newCodes() {
        this.busy = true;
        try {
          if (!(await this.flush())) throw new Error(this.saveErr || "Save first");
          const r = await api("/codes", "POST", {});
          this.codes = r.codes; this.rev = r.rev; this.st = r.status; this.confirm = ""; this.showCodes = true;
          this.say("New codes are ready. Print both cards, change the email, and make a new packet");
        } catch (e) { this.say(e.message); }
        finally { this.busy = false; }
      },
      print(which) { this.printing = which; document.body.classList.add("em-print"); this.$nextTick(() => setTimeout(() => window.print(), 60)); },
      hers() { return this.doc.reader.trim() || "you"; },
      mail() {
        const who = this.doc.reader.trim(), from = this.doc.owner.trim();
        return `${who ? `Dear ${who},` : "Hello,"}\n\nYou are getting this because I haven't used my Google account for three months. I set this message up in advance.\n\n`
          + `I prepared an emergency packet for you. It is a file that says what to do first, where everything is and who to call. It opens with any two of three codes. This is code C:\n\n${this.codes.C}\n\n`
          + `Code A is on the card I gave you. Code B is in the safe place we talked about. You need only one of them together with this one.\n\n`
          + `The packet is here: ${this.doc.packet_at.trim() || "(write where the copies are)"}\n\n`
          + "Copy the file to a computer, open it, and type the two codes. It works without the internet. This message has no links on purpose: don't type the codes into any website, and don't give them to anyone who calls or writes."
          + (from ? `\n\n${from}` : "");
      },
      async copy(text, what) { try { await navigator.clipboard.writeText(text); this.say(`${what} copied`); } catch (_) { this.say("Copying didn't work. Select the text instead"); } },

      date(iso) { return iso ? dFmt.format(new Date(iso + "T00:00:00Z")) : ""; },
      say(msg) { this.toast = msg; clearTimeout(this.toastTimer); this.toastTimer = setTimeout(() => (this.toast = ""), 4200); },
      toggleDiscreet() {
        this.discreet = !this.discreet;
        document.documentElement.classList.toggle("discreet", this.discreet);
        localStorage.setItem("discreet", this.discreet ? "1" : "0");
      },
    }));
  });
})();
