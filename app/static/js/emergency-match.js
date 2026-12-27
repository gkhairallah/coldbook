/* Compares a typed answer with the accepted ones, forgiving spelling. Fixed rules, no AI: the same answer always gives
   the same result. Used by the Emergency packet page ("Try an answer") and copied into every packet file.
   Arabic written in Latin letters: 2 3 5 6 7 8 9 are read as the letters they stand for, vowels count for little, and
   doubled letters count once. Arabic script is read too. */
(function (root) {
  const AR = { "ا": "a", "أ": "a", "إ": "i", "آ": "a", "ى": "a", "ة": "a", "ء": "", "ؤ": "u", "ئ": "i", "ب": "b", "ت": "t", "ث": "t", "ج": "j",
    "ح": "h", "خ": "h", "د": "d", "ذ": "d", "ر": "r", "ز": "z", "س": "s", "ش": "$", "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "ع": "", "غ": "g",
    "ف": "f", "ق": "k", "ك": "k", "ل": "l", "م": "m", "ن": "n", "ه": "h", "و": "u", "ي": "i", "پ": "b", "چ": "$", "ڤ": "f", "گ": "g" };
  const DIGIT = { 2: "", 3: "", 5: "h", 6: "t", 7: "h", 8: "g", 9: "s" };

  function parts(text) {
    let s = String(text || "").toLowerCase();
    s = s.replace(/[\u0660-\u0669]/g, (c) => String(c.charCodeAt(0) - 0x660));
    s = s.replace(/[\u064b-\u065f\u0640\u0670]/g, "").replace(/[\u0621-\u06ff]/g, (c) => (c in AR ? AR[c] : ""));
    s = s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/['’`‘]/g, "");
    const words = s.split(/[^a-z0-9$]+/).filter(Boolean), numbers = [];
    let out = "";
    for (const w of words) {
      if (/^\d+$/.test(w)) { numbers.push(String(+w)); continue; }  // a real number, such as a year, has to match
      out += w.replace(/[2356789]/g, (d) => DIGIT[d]).replace(/\d/g, "");
    }
    out = out.replace(/kh/g, "h").replace(/gh/g, "g").replace(/sh|ch/g, "$").replace(/th/g, "t").replace(/dh/g, "d").replace(/ph|v/g, "f")
      .replace(/ou|oo|[ow]/g, "u").replace(/ee|ei|ai|ay|[ey]/g, "i").replace(/[cq]/g, "k").replace(/p/g, "b").replace(/x/g, "ks").replace(/(.)\1+/g, "$1");
    return { loose: out, bones: out.replace(/[aiu]/g, "").replace(/(.)\1+/g, "$1"), numbers: numbers.join(" ") };
  }

  function distance(a, b) {
    let row = Array.from({ length: b.length + 1 }, (_, i) => i);
    for (let i = 1; i <= a.length; i++) {
      const next = [i];
      for (let j = 1; j <= b.length; j++) next[j] = Math.min(next[j - 1] + 1, row[j] + 1, row[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      row = next;
    }
    return row[b.length];
  }

  function same(typed, accepted) {
    const a = parts(typed), b = parts(accepted);
    if (a.numbers !== b.numbers) return false;
    if (!b.loose) return !a.loose && !!b.numbers;
    if (!a.loose) return false;
    if (a.loose === b.loose) return true;
    const longest = Math.max(a.loose.length, b.loose.length);
    if (b.bones.length >= 3 && a.bones === b.bones) return true;
    return longest >= 4 && distance(a.loose, b.loose) <= Math.floor(longest / 4);
  }

  root.EmergencyMatch = { same, any: (typed, list) => (list || []).some((x) => same(typed, x)) };
})(typeof window === "undefined" ? globalThis : window);
