"""How categories and tags look on the Accounts and Spending pages: an emoji and a color each.

Colors are stored as "#rrggbb". The pages work out the soft tint behind a pill and a text shade that stays readable
on the dark and the light theme from that one color (app/static/js/pills.js). Something without a color of its own
gets one from PALETTE, picked by its name, so it looks the same on every page and after every restart.
"""
from __future__ import annotations

import re
import unicodedata

# Sixteen swatches: the color picker offers these, and a new tag gets one of them.
PALETTE = ("#ef4444", "#f97316", "#f59e0b", "#eab308", "#84cc16", "#22c55e", "#14b8a6", "#06b6d4",
           "#0ea5e9", "#3b82f6", "#6366f1", "#8b5cf6", "#d946ef", "#ec4899", "#f43f5e", "#64748b")
EMOJI_MAX = 16  # code points: room for a family or a flag (several joined together), not for a sentence

_HEX = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def name_color(name: str) -> str:
    """A palette color picked by the name (FNV-1a of its lower-case letters): the same name, the same color.
    app/static/js/pills.js `nameColor` gives the same answer."""
    h = 0x811C9DC5
    for b in (name or "").strip().lower().encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return PALETTE[h % len(PALETTE)]


def clean_color(value) -> str | None:
    """"#RGB", "#rrggbb" or "rrggbb" -> "#rrggbb"; empty -> None. Anything else is refused (ValueError)."""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    m = _HEX.match(v)
    if not m:
        raise ValueError("Pick a color, or type one as a hex code like #3b82f6")
    h = m.group(1).lower()
    return "#" + (h if len(h) == 6 else "".join(c * 2 for c in h))


def color_or_none(value) -> str | None:
    """clean_color for data read from elsewhere (Copilot): a value that isn't a color is ignored."""
    try:
        return clean_color(value)
    except ValueError:
        return None


def clean_emoji(value) -> str | None:
    """One emoji (it may be several code points joined together); empty -> None. Text, markup and long strings are
    refused (ValueError)."""
    if value is None:
        return None
    v = unicodedata.normalize("NFC", str(value).strip())
    if not v:
        return None
    if len(v) > EMOJI_MAX or any(_bad(c) for c in v):
        raise ValueError("Use one emoji, like 🛒")
    if not any(ord(c) >= 0x2000 for c in v) or any(c.isalpha() and ord(c) < 0x2000 for c in v):
        raise ValueError("Use one emoji, like 🛒")
    return v


def _bad(c: str) -> bool:
    if c in "<>&\"'`\\" or c.isspace():
        return True
    if unicodedata.category(c) in ("Cc", "Cf"):  # control and format characters, except the ones emoji are made of
        return not (c in "\u200d\ufe0e\ufe0f" or 0xE0020 <= ord(c) <= 0xE007F)
    return False


def emoji_or_none(value) -> str | None:
    try:
        return clean_emoji(value)
    except ValueError:
        return None
