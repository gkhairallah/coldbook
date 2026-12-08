"""Net worth categories shared by every source (crypto, manual accounts, properties, metals, plugins)."""
from __future__ import annotations

CATEGORIES = {  # id -> (label, color, is_liability)
    "crypto": ("Crypto", "#f7931a", False),
    "cash": ("Cash", "#34c27a", False),
    "investment": ("Investments", "#5b7cfa", False),
    "retirement": ("Retirement & pension", "#22c3d6", False),
    "metals": ("Precious metals", "#e8b931", False),
    "property": ("Real estate", "#a78bfa", False),
    "other": ("Other assets", "#94a3b8", False),
    "credit": ("Credit cards", "#f26d6d", True),
    "loan": ("Loans", "#e879b9", True),
}
