"""Category and tag looks: emoji and color checks (app/services/looks.py), and the pill colors the pages work out
from one color (app/static/js/pills.js, run under Node when it is installed)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services import looks

ROOT = Path(__file__).resolve().parent.parent
PILLS = ROOT / "app" / "static" / "js" / "pills.js"


def test_colors_are_hex_only():
    assert looks.clean_color("#3B82F6") == "#3b82f6"
    assert looks.clean_color("3b82f6") == "#3b82f6"
    assert looks.clean_color("#abc") == "#aabbcc"
    assert looks.clean_color("") is None and looks.clean_color(None) is None
    for bad in ("red", "#12345", "#1234567", "rgb(1,2,3)", "#ggg000", "<b>", "#fff;x"):
        with pytest.raises(ValueError):
            looks.clean_color(bad)
    assert looks.color_or_none("blue") is None and looks.color_or_none("#FF0000") == "#ff0000"


def test_emoji_is_one_short_emoji_never_text_or_markup():
    for ok in ("🛒", "🍽️", "👨‍👩‍👧", "🇺🇸", "1️⃣", "✈️"):
        assert looks.clean_emoji(ok) == ok
    assert looks.clean_emoji("  🛒 ") == "🛒" and looks.clean_emoji("") is None and looks.clean_emoji(None) is None
    for bad in ("a", "Food", "🛒 food", "<img src=x>", "🛒<", "&amp;", "🛒" * 17, "\u202e🛒", "x🛒", "🛒\x00"):
        with pytest.raises(ValueError):
            looks.clean_emoji(bad)
    assert looks.emoji_or_none("<b>") is None


def test_name_color_is_stable_and_from_the_palette():
    assert looks.name_color("Vacation") == looks.name_color(" vacation ") in looks.PALETTE
    assert len({looks.name_color(n) for n in ("Vacation", "Household", "Reimbursable", "Tax deductible", "Work")}) > 1


def _node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    code = f"require({json.dumps(str(PILLS))});const P=globalThis.ColdbookPills;{script}"
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30, check=False)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_pill_text_is_readable_on_both_themes():
    """Every palette color, and the awkward ones (white, black, yellow, navy, gray), give text with at least 4.5:1
    contrast against the pill's tint over each surface it can sit on, in the dark and the light theme."""
    colors = list(looks.PALETTE) + ["#ffffff", "#000000", "#ffff00", "#000080", "#808080", "#00ff00", "#f0e68c"]
    res = _node(f"""
      const out = [];
      for (const c of {json.dumps(colors)}) for (const th of ["dark", "light"]) {{
        const t = P.THEMES[th], fg = P.rgb(P.textFor(c, th));
        const worst = Math.min(...t.surfaces.map((s) => P.contrast(fg, P.over(P.rgb(c), t.alpha, P.rgb(s)))));
        out.push([c, th, worst]);
      }}
      console.log(JSON.stringify(out));""")
    assert len(res) == 2 * len(colors)
    low = [(c, th, round(w, 2)) for c, th, w in res if w < 4.5]
    assert not low, low


def test_pill_keeps_a_readable_color_as_it_is_and_style_has_both_themes():
    res = _node("""
      const s = P.style("#3B82F6");
      console.log(JSON.stringify({ light: P.textFor("#1e3a8a", "light"), dark: P.textFor("#fde68a", "dark"), s,
                                   bad: P.look("not a color").color }));""")
    assert res["light"] == "#1e3a8a" and res["dark"] == "#fde68a"  # already readable: unchanged
    assert all(k in res["s"] for k in ("--pc:#3b82f6", "--pc-fg:", "--pc-bg:", "--pc-fg-l:", "--pc-bg-l:"))
    assert res["bad"] == "#94a3b8"


def test_js_name_color_matches_the_server():
    names = ["Vacation", "Household", "tax deductible", "Café", "Work trip", ""]
    res = _node(f"console.log(JSON.stringify({json.dumps(names)}.map(P.nameColor)))")
    assert res == [looks.name_color(n) for n in names]
