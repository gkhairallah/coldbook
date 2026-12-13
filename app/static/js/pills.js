/* Category and tag pills: from one color ("#rrggbb") the soft tint behind a pill and a text shade that stays
   readable, for the dark theme (the default) and the light one. The text is checked against the tint laid over the
   lightest and the darkest surface a pill sits on in each theme (page, card, hover), and is moved toward white (dark
   theme) or black (light theme) until the contrast is at least 4.5:1 on all of them.
   Used by the Accounts and Spending pages; tests/test_pills.py runs it under Node. No DOM, no dependencies. */
(() => {
  const PALETTE = ["#ef4444", "#f97316", "#f59e0b", "#eab308", "#84cc16", "#22c55e", "#14b8a6", "#06b6d4",
                   "#0ea5e9", "#3b82f6", "#6366f1", "#8b5cf6", "#d946ef", "#ec4899", "#f43f5e", "#64748b"];  // = app/services/looks.py
  // Common money emoji for the picker: food, home, getting around, bills, health, shopping, fun, people, money.
  const EMOJI = ["🛒", "🍽️", "🍔", "🍕", "☕", "🍺", "🍷", "🥡", "🏠", "🔑", "🛠️", "🧹", "💡", "🔌", "💧", "🔥",
                 "📱", "🌐", "📺", "🔁", "🚗", "⛽", "🚌", "🚆", "🚕", "🅿️", "✈️", "🏨", "🧳", "🏖️", "🩺", "💊",
                 "🦷", "💪", "💇", "🛍️", "👕", "👟", "🎁", "💝", "🎬", "🎮", "🎵", "📚", "🎓", "👶", "🐾", "🧸",
                 "💼", "💰", "💵", "💳", "🏦", "📈", "💸", "🧾", "🏛️", "🛡️", "🔄", "❤️", "⭐", "🎉", "🌱", "📦"];
  const THEMES = {
    dark: { surfaces: ["#0a0a0c", "#202026"], alpha: 0.16, toward: [255, 255, 255] },
    light: { surfaces: ["#ffffff", "#e4e4e9"], alpha: 0.13, toward: [0, 0, 0] },
  };
  const MIN = 4.6;  // a hair over 4.5:1, so rounding to whole channels never drops below it

  const rgb = (hex) => {
    const m = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(String(hex || "").trim());
    if (!m) return null;
    const h = m[1].length === 3 ? m[1].replace(/./g, (c) => c + c) : m[1];
    return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
  };
  const toHex = (c) => "#" + c.map((v) => Math.round(Math.max(0, Math.min(255, v))).toString(16).padStart(2, "0")).join("");
  const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
  const lum = (c) => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const contrast = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const mix = (a, b, t) => a.map((v, i) => v + (b[i] - v) * t);
  const over = (c, alpha, bg) => c.map((v, i) => v * alpha + bg[i] * (1 - alpha));

  // The text shade for a color in a theme: the color itself when it is readable, else moved toward white or black.
  function textFor(hex, theme) {
    const th = THEMES[theme], base = rgb(hex) || [148, 163, 184];
    const bgs = th.surfaces.map((s) => over(base, th.alpha, rgb(s)));
    for (let t = 0; t <= 1.0001; t += 0.02) {
      const c = mix(base, th.toward, t).map(Math.round);
      if (bgs.every((bg) => contrast(c, bg) >= MIN)) return toHex(c);
    }
    return toHex(th.toward);
  }

  const cache = {};
  function look(hex) {
    const c = rgb(hex) ? toHex(rgb(hex)) : "#94a3b8";
    if (!cache[c]) {
      const [r, g, b] = rgb(c);
      cache[c] = { color: c, fg: textFor(c, "dark"), fgLight: textFor(c, "light"),
                   bg: `rgb(${r} ${g} ${b} / ${THEMES.dark.alpha})`, bgLight: `rgb(${r} ${g} ${b} / ${THEMES.light.alpha})` };
    }
    return cache[c];
  }
  // For :style — the pill classes (.ac-pill, .ac-tag.is-c) read these.
  function style(hex) {
    const l = look(hex);
    return `--pc:${l.color};--pc-fg:${l.fg};--pc-bg:${l.bg};--pc-fg-l:${l.fgLight};--pc-bg-l:${l.bgLight}`;
  }
  // Same answer as app/services/looks.py name_color: FNV-1a of the lower-case name, as UTF-8.
  function nameColor(name) {
    let h = 0x811c9dc5;
    for (const b of new TextEncoder().encode(String(name || "").trim().toLowerCase())) h = Math.imul(h ^ b, 0x01000193) >>> 0;
    return PALETTE[h % PALETTE.length];
  }

  (typeof window !== "undefined" ? window : globalThis).ColdbookPills = { PALETTE, EMOJI, THEMES, rgb, contrast, over, textFor, look, style, nameColor };
})();
