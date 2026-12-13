/* Accounts page: the searchable category and tag pickers, and the pill helpers (window.ColdbookPickers, spread into
   the page's Alpine component like the import wizard). One popover serves every picker on the page: the category of
   the add / edit form, "Set category" for the selected rows, the category filter, and the tags of the form, of a
   locked row, of the selected rows and of the filter. Keyboard: type to search, Up / Down to move, Enter to pick,
   Esc to close (focus goes back to the field), Tab to leave. On a phone it opens as a sheet from the bottom.
   Colors come from pills.js (one color gives the tint and a readable text shade for both themes). */
(() => {
  const P = () => window.ColdbookPills;
  const norm = (s) => String(s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase().trim();
  const NONE = { id: null, name: "", parent: "", emoji: null, color: "#94a3b8", locked: false, archived: false };

  window.ColdbookPickers = (api) => {
    let trigger = null;  // the field that opened the picker (kept out of Alpine's reactive state: it is a DOM node)
    let catsRef = null, catIdx = {}, tagsRef = null, tagIdx = {};
    let placeTimer = null, wired = false;

    return {
      pk: null,  // the open picker: { type: "cat" | "tag", target, q, active, create, err, busy, up, pos }
      emojiList: (window.ColdbookPills || {}).EMOJI || [],
      palette: (window.ColdbookPills || {}).PALETTE || [],

      // ---- looks -------------------------------------------------------------------------------
      catLook(id) {
        if (this.cats !== catsRef) {
          catsRef = this.cats; catIdx = {};
          for (const c of this.cats || []) {
            catIdx[c.id] = { id: c.id, name: c.name, parent: "", emoji: c.show_emoji, color: c.show_color, kind: c.kind, locked: c.locked, archived: c.archived };
            for (const k of c.children) catIdx[k.id] = { id: k.id, name: k.name, parent: c.name, emoji: k.show_emoji, color: k.show_color, kind: k.kind, locked: k.locked, archived: k.archived };
          }
        }
        return (id != null && catIdx[id]) || NONE;
      },
      catStyle(id) { return P().style(this.catLook(id).color); },
      catTitle(id) { const c = this.catLook(id); return c.parent ? c.parent + " › " + c.name : c.name; },
      tagLook(name) {
        if (this.tags !== tagsRef) {
          tagsRef = this.tags; tagIdx = {};
          for (const t of this.tags || []) tagIdx[t.name.toLowerCase()] = t;
        }
        const t = tagIdx[String(name || "").toLowerCase()];
        return { name, color: t ? t.show_color : P().nameColor(name) };
      },
      tagStyle(name) { return P().style(this.tagLook(name).color); },
      pillStyle(hex) { return P().style(hex); },

      // ---- what each picker reads and writes --------------------------------------------------
      pkConf(pk = this.pk) {
        const t = pk && pk.type + ":" + pk.target;
        const self = this;
        switch (t) {
          case "cat:form": return { create: true, specials: [["", "No category"]], get: () => self.form.category_id,
                                    set: (v) => { self.form.category_id = v; self.suggest = null; } };
          case "cat:bulk": return { create: true, specials: [["none", "No category"]], get: () => self.bulkCat, set: (v) => { self.bulkCat = v; self.bulkMsg = ""; } };
          case "cat:filter": return { all: true, specials: [["", "All categories"], ["none", "No category"]],
                                      get: () => (self.filter.uncategorized ? "none" : self.filter.category_id),
                                      set: (v) => { self.filter.uncategorized = v === "none"; self.filter.category_id = v === "none" ? "" : v; self.applyFilter(); } };
          case "tag:form": return { create: true, multi: true, list: () => self.form.tags };
          case "tag:locked": return { create: true, multi: true, list: () => self.locked.tagList };
          case "tag:bulk": return { create: true, specials: [], get: () => self.bulkTag, set: (v) => { self.bulkTag = v; self.bulkMsg = ""; } };
          case "tag:filter": return { specials: [["", "All tags"]], get: () => self.filter.tag, set: (v) => { self.filter.tag = v; self.applyFilter(); } };
          default: return { specials: [], get: () => "", set: () => {} };
        }
      },
      pkIs(type, target) { return !!this.pk && this.pk.type === type && this.pk.target === target; },
      pkMulti() { return !!this.pk && !!this.pkConf().multi; },
      pkChosen() { const c = this.pk ? this.pkConf() : null; return c && c.multi ? c.list() : []; },
      pkTitle() {
        if (!this.pk) return "";
        return this.pk.type === "cat" ? (this.pk.create ? "New category" : "Choose a category") : this.pkMulti() ? "Tags" : "Choose a tag";
      },
      pkList() {
        const pk = this.pk;
        if (!pk || pk.create) return [];
        const conf = this.pkConf(), q = norm(pk.q), out = [];
        const cur = conf.multi ? null : String(conf.get() == null ? "" : conf.get());
        let exact = false;
        for (const [value, label] of conf.specials || []) {
          if (!q || norm(label).includes(q)) out.push({ key: "s:" + value, kind: "special", value, label, sel: cur === value });
        }
        if (pk.type === "cat") {
          const list = conf.all ? this.cats.map((c) => ({ ...c, usable: true })) : this.pickCats(cur);
          for (const c of list) {
            if (q && norm(c.name) === q) exact = true;
            const hit = !q || norm(c.name).includes(q);
            const kids = c.children.filter((k) => { if (q && norm(k.name) === q) exact = true; return hit || norm(k.name).includes(q); });
            if (!hit && !kids.length) continue;
            out.push({ key: "c:" + c.id, kind: c.usable ? "cat" : "head", value: String(c.id), id: c.id, depth: 0, sel: cur === String(c.id), m: !!q && hit,
                       note: conf.all && c.children.length ? "with its subcategories" : "" });
            for (const k of kids) out.push({ key: "c:" + k.id, kind: "cat", value: String(k.id), id: k.id, depth: 1, sel: cur === String(k.id), m: !!q && norm(k.name).includes(q) });
          }
        } else {
          const chosen = conf.multi ? conf.list().map((n) => n.toLowerCase()) : [];
          for (const t of this.tags) {
            if (q && norm(t.name) === q) exact = true;
            if (q && !norm(t.name).includes(q)) continue;
            out.push({ key: "t:" + t.id, kind: "tag", value: t.name, sel: conf.multi ? chosen.includes(t.name.toLowerCase()) : cur === t.name,
                       count: t.transactions });
          }
          if (conf.multi) {  // tags typed on this transaction that don't exist yet
            for (const n of conf.list()) {
              if (this.tags.some((t) => t.name.toLowerCase() === n.toLowerCase())) continue;
              if (q && norm(n) === q) exact = true;
              if (!q || norm(n).includes(q)) out.push({ key: "n:" + n, kind: "tag", value: n, sel: true, count: 0 });
            }
          }
        }
        const typed = pk.q.trim().replace(/^#/, "");
        if (conf.create && typed && !exact) out.push({ key: "new", kind: "create", label: typed.slice(0, pk.type === "cat" ? 60 : 40) });
        return out;
      },

      // ---- open, place, close ---------------------------------------------------------------------
      pkOpen(type, target, ev, q = "") {
        const el = ev && ev.currentTarget ? ev.currentTarget : null;
        if (this.pk && this.pk.type === type && this.pk.target === target && !q) { this.pkClose(); return; }
        trigger = el;
        this.payeeOpen = false;
        this.pk = { type, target, q, active: 0, create: null, err: "", busy: false, up: false, sheet: false, pos: "" };
        this.pkPlace();
        this.pkActivate(true);
        this.$nextTick(() => {
          const inp = this.$refs.pkq;
          if (inp) { inp.focus({ preventScroll: true }); const n = inp.value.length; inp.setSelectionRange(n, n); }
          this.pkScroll();
        });
        if (!wired) {
          wired = true;
          const again = () => { clearTimeout(placeTimer); placeTimer = setTimeout(() => this.pkPlace(), 16); };
          window.addEventListener("resize", again);
          window.addEventListener("scroll", (e) => { if (!e.target.closest || !e.target.closest(".ac-pk")) again(); }, true);
        }
      },
      // Typing on a closed field opens its picker with that letter; Down / Enter / Space open it too.
      pkKeyOpen(type, target, e) {
        if (e.metaKey || e.ctrlKey || e.altKey) return;
        if (this.pk && this.pkIs(type, target) && e.key.length === 1) {  // typed before the search box took the focus
          e.preventDefault(); this.pk.q += e.key; this.pkTyped();
          this.$nextTick(() => this.$refs.pkq && this.$refs.pkq.focus());
        } else if (e.key.length === 1 && e.key !== " ") { e.preventDefault(); this.pkOpen(type, target, e, e.key); }
        else if (["ArrowDown", "Enter", " "].includes(e.key)) { e.preventDefault(); this.pkOpen(type, target, e); }
      },
      pkPlace() {
        const pk = this.pk;
        if (!pk || !trigger || !document.contains(trigger)) return;
        const r = trigger.getBoundingClientRect(), vw = window.innerWidth, vh = window.innerHeight;
        pk.sheet = vw <= 640;
        const w = Math.min(Math.max(r.width, 320), 440, vw - 16), left = Math.min(Math.max(8, r.left), vw - w - 8);
        const below = vh - r.bottom - 12, above = r.top - 12;
        pk.up = below < (pk.create ? 480 : 300) && above > below;
        const room = Math.max(220, Math.min(pk.create ? 620 : 440, pk.up ? above : below));
        pk.pos = `left:${Math.round(left)}px;width:${Math.round(w)}px;max-height:${Math.round(room)}px;`
          + (pk.up ? `bottom:${Math.round(vh - r.top + 6)}px` : `top:${Math.round(r.bottom + 6)}px`);
      },
      pkClose(refocus = true) {
        const el = trigger;
        this.pk = null; trigger = null;
        if (refocus && el && document.contains(el)) el.focus({ preventScroll: true });
      },

      // ---- moving and picking ---------------------------------------------------------------------
      pkActivate(toChosen = false) {
        const opts = this.pkList();
        let i = toChosen ? opts.findIndex((o) => o.sel && o.kind !== "head") : -1;
        if (i < 0 && this.pk.q.trim()) i = opts.findIndex((o) => o.m && o.kind !== "head");  // the first one whose own name matches
        if (i < 0 && this.pk.q.trim()) i = opts.findIndex((o) => o.kind !== "head" && o.kind !== "special");
        if (i < 0) i = opts.findIndex((o) => o.kind !== "head");
        this.pk.active = Math.max(0, i);
      },
      pkTyped() { this.pk.err = ""; this.pkActivate(); this.$nextTick(() => this.pkScroll()); },
      pkMove(step) {
        const opts = this.pkList();
        if (!opts.length) return;
        let i = this.pk.active;
        for (let n = 0; n < opts.length; n++) {
          i = (i + step + opts.length) % opts.length;
          if (opts[i].kind !== "head") break;
        }
        this.pk.active = i;
        this.$nextTick(() => this.pkScroll());
      },
      pkScroll() {
        const el = document.getElementById("ac-pk-o" + (this.pk ? this.pk.active : -1));
        if (el) el.scrollIntoView({ block: "nearest" });
      },
      pkKey(e) {
        const pk = this.pk;
        if (!pk) return;
        if (e.key === "Escape") {
          e.preventDefault(); e.stopPropagation();
          if (pk.create) { pk.create = null; pk.err = ""; this.$nextTick(() => this.$refs.pkq && this.$refs.pkq.focus()); }
          else this.pkClose();
          return;
        }
        if (e.key === "Tab" && !pk.create) { this.pkClose(false); return; }
        if (pk.create || !e.target.classList.contains("ac-pk-q")) return;
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); this.pkMove(e.key === "ArrowDown" ? 1 : -1); }
        else if (e.key === "Home" || e.key === "End") { /* the cursor in the search box */ }
        else if (e.key === "Enter") {
          e.preventDefault();
          const o = this.pkList()[pk.active];
          if (o && o.kind !== "head") this.pkPick(o);
        } else if (e.key === "," && pk.type === "tag" && this.pkConf().create) {
          e.preventDefault();
          if (pk.q.trim()) this.pkAddTag(pk.q);
        } else if (e.key === "Backspace" && !pk.q && this.pkMulti()) {
          const list = this.pkConf().list();
          if (list.length) list.pop();
        }
      },
      pkPick(o) {
        const conf = this.pkConf();
        if (o.kind === "create") { if (this.pk.type === "cat") this.pkStartCreate(o.label); else this.pkAddTag(o.label); return; }
        if (conf.multi) { this.pkToggleTag(o.value); this.pk.q = ""; this.pkActivate(); this.$nextTick(() => this.$refs.pkq && this.$refs.pkq.focus()); return; }
        conf.set(o.value);
        this.pkClose();
      },
      pkToggleTag(name) {
        const list = this.pkConf().list(), i = list.findIndex((n) => n.toLowerCase() === name.toLowerCase());
        if (i >= 0) list.splice(i, 1); else if (list.length < 20) list.push(name);
      },
      // A tag typed in: spelled like the tag that already exists, if there is one. Tags are made when the
      // transaction is saved, so nothing is sent to the server here.
      pkAddTag(raw) {
        let name = String(raw || "").replace(/,/g, " ").replace(/\s+/g, " ").trim().replace(/^#+/, "").trim().slice(0, 40);
        if (!name) return;
        const have = this.tags.find((t) => t.name.toLowerCase() === name.toLowerCase());
        if (have) name = have.name;
        const conf = this.pkConf();
        if (conf.multi) {
          const list = conf.list();
          if (!list.some((n) => n.toLowerCase() === name.toLowerCase()) && list.length < 20) list.push(name);
          this.pk.q = ""; this.pkActivate();
        } else { conf.set(name); this.pkClose(); }
      },
      // Remove one tag from a tags field without opening its picker.
      dropTag(list, name) { const i = list.indexOf(name); if (i >= 0) list.splice(i, 1); },

      // ---- making a category from the picker ---------------------------------------------------------
      pkStartCreate(name) {
        const inc = this.pk.target === "form" && this.form && this.form.mode === "in";
        this.pk.create = { name, parent_id: "", kind: inc ? "income" : "expense", emoji: "", color: P().nameColor(name), autoColor: true };
        this.pk.err = "";
        this.$nextTick(() => { const el = this.$refs.pkname; if (el) el.focus(); this.pkPlace(); });
      },
      pkParentChanged() {
        const c = this.pk.create;
        if (c.autoColor) c.color = c.parent_id ? "" : P().nameColor(c.name);
      },
      pkCreateColor(hex) { this.pk.create.color = hex; this.pk.create.autoColor = false; },
      pkCreateLook() {
        const c = this.pk.create, parent = c.parent_id ? this.catLook(+c.parent_id) : null;
        return { name: c.name.trim() || "New category", emoji: c.emoji.trim() || (parent ? parent.emoji : null),
                 color: c.color || (parent ? parent.color : P().nameColor(c.name)), parent: parent ? parent.name : "" };
      },
      async pkCreate() {
        const pk = this.pk, c = pk.create;
        if (!c.name.trim()) { pk.err = "Give the category a name."; return; }
        const body = { name: c.name.trim(), parent_id: c.parent_id ? +c.parent_id : null, emoji: c.emoji.trim() || null, color: c.color || null };
        if (!c.parent_id) body.kind = c.kind;
        const conf = this.pkConf();
        pk.busy = true; pk.err = "";
        try {
          const r = await api("/api/book/categories", "POST", body);
          this.cats = r.categories;
          conf.set(String(r.id));
          this.pkClose();
          this.say("Category added");
        } catch (e) { if (this.pk) { this.pk.err = e.message; this.pk.busy = false; } }
      },
    };
  };
})();
