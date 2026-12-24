"""The assistant's tools: read-only, each a thin wrapper on a service function the pages already use.

A tool takes the model's JSON input, reads the database through an existing service (no second copy of any rule),
and returns compact JSON. `run()` passes every result through `privacy.clean` before it can be sent. No tool
writes anything, calls the network or reads the Keychain.

Every tool that deals in money takes a `view`: "all" (full balances), "mine" (each account scaled by your share,
Settings → Ownership) or "ent:<id>,<id>" (whole accounts of those owners). Left out, the view the question was
asked in is used (the header's All / Mine / entity switch).
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta

from sqlmodel import Session

from app.plugins.assistant import privacy

MAX_ROWS = 100
MAX_POINTS = 120


class ToolError(Exception):
    """Told to the model as the tool's result (is_error), so it can correct the call."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _view(inp: dict, ctx: dict) -> str:
    v = (inp.get("view") or ctx.get("view") or "all").strip()
    if v in ("all", "mine") or v.startswith("ent:"):
        return v
    raise ToolError('view is "all", "mine" or "ent:<owner id>,<owner id>"')


def _date(v, name: str) -> date | None:
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise ToolError(f"{name} must be a date like 2026-01-31") from None


def _today() -> date:
    from app.services import history

    return history.today()


def _prices() -> dict:
    from app.api.routes import _prices as p

    return p.current()


def _thin(n: int, limit: int = MAX_POINTS) -> list[int]:
    """Indexes of at most `limit` evenly spaced points, always with the first and the last."""
    if n <= limit:
        return list(range(n))
    step = (n - 1) / (limit - 1)
    return sorted({round(i * step) for i in range(limit)})


def _pick(d: dict, *keys) -> dict:
    return {k: d.get(k) for k in keys if k in d}


def _owner(d: dict) -> str | None:
    if d.get("include") is False:
        return "Not mine"
    return d.get("business_name") or "Personal"


def _owners(s: Session) -> list[dict]:
    from app.services import ownership

    return [{"id": "me", "name": "Personal", "share_pct": 100.0}] + [
        {"id": b["id"], "name": b["name"], "share_pct": b["pct"]} for b in ownership.businesses(s)]


VIEW_PROP = {"type": "string", "description": 'Whose money: "all" (full balances, the default), "mine" (each account '
                                             'scaled by the user\'s ownership share) or "ent:<owner id>[,<owner id>]" '
                                             '(only those owners\' accounts, in full; owner ids are in the system '
                                             'prompt). Leave it out to use the view the user is looking at.'}

# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def get_overview(s: Session, inp: dict, ctx: dict):
    from app.api.networth import networth
    from app.api.routes import failure_alerts, sync_status

    view = _view(inp, ctx)
    nw = networth(s, view)
    st = sync_status(s)
    cp = nw.get("copilot") or {}
    out = {
        "view": view, "as_of": datetime.now().isoformat(timespec="minutes"),
        "net_worth_usd": nw.get("net_worth_usd"), "assets_usd": nw.get("assets_usd"),
        "liabilities_usd": nw.get("liabilities_usd"),
        "by_category": [{"category": b["label"], "usd": b["usd"], "accounts": b.get("accounts"),
                         "liability": b.get("liability")} for b in nw.get("breakdown", [])],
        "metals": {"total_usd": (nw.get("metals") or {}).get("total_usd"),
                   "gain_usd": (nw.get("metals") or {}).get("gain_usd")},
        "prices_complete": nw.get("prices_complete"),
        "freshness": {"crypto_wallets_last_sync": st.get("last_success"), "crypto_sync_status": st.get("status"),
                      "copilot_data_as_of": cp.get("data_as_of") if cp.get("plugin") else None,
                      "accounts_needing_an_update": [a.get("name") for a in nw.get("due_update", [])][:20],
                      "stale_manual_accounts": [a.get("name") for a in nw.get("stale_manual", [])][:20],
                      "sync_problems": [a.get("text") or a.get("message") for a in failure_alerts(s)][:10]},
        "owners": _owners(s),
    }
    return out, f"Net worth overview ({view})"


def list_accounts(s: Session, inp: dict, ctx: dict):
    from app.api.networth import networth
    from app.api.routes import portfolio

    view = _view(inp, ctx)
    cat = (inp.get("category") or "").strip().lower() or None
    nw = networth(s, view)
    rows = []
    for a in nw.get("accounts", []):  # Copilot Money
        if a.get("included") and not a.get("linked_property"):
            rows.append({"name": a["name"], "kind": "Copilot account", "institution": a.get("institution"),
                         "category": a.get("category"), "value_usd": a.get("value"),
                         "full_value_usd": a.get("full_value"), "owner": _owner(a), "share_pct": a.get("share_pct"),
                         "as_of": a.get("balance_as_of"), "liability": a.get("liability")})
    for a in nw.get("ledger", []):  # the Accounts page (kept by hand, imported, Plaid, workbook)
        if a.get("in_net_worth"):
            rows.append({"name": a["name"], "kind": "Accounts page (" + (a.get("source_label") or "") + ")",
                         "institution": a.get("institution"), "category": a.get("category"),
                         "value_usd": a.get("value"), "full_value_usd": a.get("full_value"),
                         "currency": a.get("currency"), "owner": _owner(a), "share_pct": a.get("share_pct"),
                         "as_of": a.get("as_of"), "liability": a.get("liability"),
                         "update_due": a.get("update_due") or None})
    for m in nw.get("manual", []):
        if m.get("counted"):
            rows.append({"name": m.get("name"), "kind": "Manual account", "category": m.get("category"),
                         "value_usd": m.get("value"), "full_value_usd": m.get("full_value"), "owner": _owner(m),
                         "share_pct": m.get("share_pct"), "as_of": m.get("as_of")})
    for h in nw.get("properties", []):
        rows.append({"name": h.get("label"), "kind": "Property", "category": "property", "value_usd": h.get("value"),
                     "full_value_usd": h.get("full_value"), "owner": _owner(h), "share_pct": h.get("share_pct"),
                     "valuation": h.get("method")})
    if (nw.get("metals") or {}).get("total_usd"):
        rows.append({"name": "Precious metals", "kind": "Metals inventory", "category": "metals",
                     "value_usd": nw["metals"]["total_usd"], "owner": _owner(nw["metals"].get("ownership") or {})})
    p = portfolio(s, view=view)
    for a in p.get("assets", []):
        for x in a.get("accounts", []):
            rows.append({"name": x.get("label") or f"{a['name']} {x.get('account_type') or 'wallet'}",
                         "kind": "Ledger hardware wallet", "category": "crypto", "asset": a["code"],
                         "quantity": x.get("amount"), "value_usd": round((x.get("amount") or 0) * (a.get("price_usd") or 0), 2),
                         "owner": _owner(x), "share_pct": x.get("share_pct")})
        if a.get("coinbase_amount"):
            rows.append({"name": f"Coinbase {a['code']}", "kind": "Coinbase", "category": "crypto", "asset": a["code"],
                         "quantity": a["coinbase_amount"],
                         "value_usd": round(a["coinbase_amount"] * (a.get("price_usd") or 0), 2)})
    if cat:
        rows = [r for r in rows if (r.get("category") or "").lower() == cat]
    rows.sort(key=lambda r: -abs(r.get("value_usd") or 0))
    return {"view": view, "count": len(rows), "accounts": rows[:MAX_ROWS],
            "note": "Coinbase rows are per coin across its portfolios; their owner shares are already applied."}, \
        f"Accounts ({view}{', ' + cat if cat else ''})"


def get_crypto_holdings(s: Session, inp: dict, ctx: dict):
    from app.api.routes import portfolio
    from app.services import region, tax_report

    view = _view(inp, ctx)
    only = (inp.get("asset") or "").strip().upper() or None
    p = portfolio(s, view=view)
    prices = _prices()
    lots = tax_report.current_lots(s, prices) if region.has("tax") else {}
    basis = {b["asset"]: b for b in lots.get("by_asset", [])}
    assets = []
    for a in p.get("assets", []):
        if only and a["code"] != only:
            continue
        b = basis.get(a["code"]) or {}
        assets.append({
            "asset": a["code"], "name": a["name"], "quantity": a.get("amount"), "price_usd": a.get("price_usd"),
            "value_usd": a.get("usd"), "share_of_crypto": a.get("share"),
            "on_ledger_wallets": a.get("ledger_amount"), "on_coinbase": a.get("coinbase_amount"),
            "wallets": [{"wallet": x.get("label") or x.get("account_type"), "quantity": x.get("amount"),
                         "owner": _owner(x), "share_pct": x.get("share_pct")} for x in a.get("accounts", [])],
            "sync_error": a.get("error"),
            "cost_basis_all_owners": {"quantity_in_lots": b.get("qty"), "cost_usd": b.get("cost"),
                                      "value_usd": b.get("value"), "unrealized_short_term_usd": b.get("st_gain"),
                                      "unrealized_long_term_usd": b.get("lt_gain"),
                                      "lots_missing_basis": b.get("missing"), "lots": b.get("lots")} if b else None,
        })
    return {"view": view, "total_usd": p.get("total_usd"), "prices_complete": p.get("prices_complete"),
            "assets": assets,
            "note": "Cost basis isn't tracked in the Canadian version." if region.is_ca() else
                    "cost_basis_all_owners comes from the tax lots of every owner (the Taxes page), not scaled by "
                    "the view. Lots missing basis are left out of cost and gains, never guessed."}, \
        f"Crypto holdings ({view}{', ' + only if only else ''})"


def get_history(s: Session, inp: dict, ctx: dict):
    from app.services import history

    view = _view(inp, ctx)
    end = _date(inp.get("end"), "end") or _today()
    start = _date(inp.get("start"), "start") or end - timedelta(days=90)
    if start > end:
        raise ToolError("start is after end")
    group = inp.get("group") or "total"
    if group == "total":
        r = history.totals(s, view, start, end)
        days = r.get("days", [])
        vals = (r.get("series") or [{}])[0].get("values", []) if r.get("series") else r.get("values", [])
        idx = _thin(len(days))
        out = {"days": [days[i] for i in idx], "net_worth_usd": [vals[i] if i < len(vals) else None for i in idx]}
    elif group == "category":
        r = history.by_category(s, view, start, end)
        days = r.get("days", [])
        idx = _thin(len(days), 60)
        out = {"days": [days[i] for i in idx],
               "categories": [{"category": x.get("label"), "liability": x.get("liability"),
                               "values_usd": [x["values"][i] if i < len(x["values"]) else None for i in idx]}
                              for x in r.get("series", [])]}
    elif group == "items":
        r = history.by_item(s, view, start, end)
        items = []
        for x in r.get("series", []):
            vals = [v for v in x.get("values", []) if v is not None]
            if not vals:
                continue
            first, last = vals[0], vals[-1]
            items.append({"item": x.get("label"), "category": x.get("category"), "asset": x.get("asset"),
                          "first_day_in_range": max(x.get("first_day") or "", start.isoformat()),
                          "start_usd": first, "end_usd": last, "change_usd": round(last - first, 2),
                          "low_usd": min(vals), "high_usd": max(vals)})
        items.sort(key=lambda i: -abs(i["change_usd"]))
        out = {"items": items[:MAX_ROWS]}
    else:
        raise ToolError('group is "total", "category" or "items"')
    out.update({"view": view, "start": start.isoformat(), "end": end.isoformat(), "first_day_recorded": r.get("first_day"),
                "note": "Daily values recorded by Coldbook (older days rebuilt from history). Values thinned to "
                        "evenly spaced days when the range is long."})
    return out, f"History {start.isoformat()} to {end.isoformat()} ({group}, {view})"


def get_performance(s: Session, inp: dict, ctx: dict):
    from app.services import performance as perf

    view = _view(inp, ctx)
    period = inp.get("period") or "1M"
    if period not in perf.PERIODS:
        raise ToolError("period is one of " + ", ".join(perf.PERIODS))
    r = perf.performance(s, view, period)
    d = r.get("detail") or {}
    keep = ("label", "start", "then_day", "now_usd", "then_usd", "change_usd", "change_pct", "coverage_pct",
            "new_usd", "new_count", "closed_count", "partial")

    def item(x):
        return {k: x.get(k) for k in ("label", "category", "asset", "status", "now_usd", "then_usd", "change_usd",
                                      "change_pct", "price_effect_usd", "quantity_effect_usd", "moved") if k in x}

    out = {
        "view": view, "as_of": r.get("as_of"), "net_worth_usd": r.get("net_worth_usd"), "enough_history": r.get("enough"),
        "all_periods": [_pick(p, "id", *keep) for p in r.get("periods", [])],
        "selected": {**_pick(d, "id", *keep),
                     "by_category": [{**_pick(c, "label", "now_usd", "then_usd", "change_usd", "change_pct",
                                              "price_effect_usd", "quantity_effect_usd", "new_usd"),
                                      "items": [item(i) for i in c.get("items", [])][:15]}
                                     for c in d.get("categories", [])],
                     "gainers": [item(x) for x in d.get("gainers", [])],
                     "losers": [item(x) for x in d.get("losers", [])],
                     "funds_and_stocks": [_pick(f, "symbol", "name", "account", "now_usd", "then_usd", "change_usd",
                                                "change_pct", "quantity_now", "quantity_then") for f in d.get("funds", [])][:30],
                     "new_items": [item(x) for x in d.get("new", [])], "closed_items": [item(x) for x in d.get("closed", [])]},
        "left_out": r.get("left_out"),
        "note": "Changes compare like for like: items that are new or closed in the period are listed separately, "
                "and moves between the user's own wallets are netted out (moved=true items). price_effect and "
                "quantity_effect split a crypto change into price moves and coins added or removed.",
    }
    return out, f"Performance, {perf.PERIODS[period].lower()} ({view})"


def _resolve_categories(s: Session, names) -> list[int] | None:
    from app.services import ledger

    if not names:
        return None
    flat = []
    for c in ledger.categories(s):
        flat.append(c)
        flat.extend(c.get("children", []))
    ids = []
    for n in names if isinstance(names, list) else [names]:
        n = str(n).strip().lower()
        if n in ("none", "uncategorized", "no category"):
            ids.append(0)
            continue
        hit = [c["id"] for c in flat if c["name"].lower() == n] or [c["id"] for c in flat if n in c["name"].lower()]
        if not hit:
            raise ToolError(f'No category called "{n}". Categories: ' + ", ".join(sorted({c["name"] for c in flat})))
        ids.extend(hit)
    return ids


def _resolve_accounts(s: Session, names) -> list[int] | None:
    from app.services import ledger

    if not names:
        return None
    accts = ledger.accounts(s)
    ids = []
    for n in names if isinstance(names, list) else [names]:
        n = str(n).strip().lower()
        hit = [a["id"] for a in accts if a["name"].lower() == n] or [a["id"] for a in accts if n in a["name"].lower()]
        if not hit:
            raise ToolError(f'No account called "{n}". Accounts: ' + ", ".join(a["name"] for a in accts))
        ids.extend(hit)
    return ids


def get_spending(s: Session, inp: dict, ctx: dict):
    from app.services import spending as sp

    view = _view(inp, ctx)
    period = inp.get("period") or "this_month"
    if period not in sp.PERIODS:
        raise ToolError("period is one of " + ", ".join(sp.PERIODS))
    compare = inp.get("compare") or "previous"
    if compare not in sp.COMPARE:
        raise ToolError("compare is one of " + ", ".join(sp.COMPARE))
    try:
        r = sp.report(s, view=view, period=period, compare=compare, start=_date(inp.get("start"), "start"),
                      end=_date(inp.get("end"), "end"), category=_resolve_categories(s, inp.get("categories")),
                      account=_resolve_accounts(s, inp.get("accounts")), tag=inp.get("tags") or None)
    except ValueError as e:
        raise ToolError(str(e)) from None

    def cats(side):
        return [{**_pick(c, "name", "amount", "share_pct", "count", "compare", "change", "change_pct"),
                 "subcategories": [_pick(x, "name", "amount", "count", "compare", "change") for x in c.get("children", [])]}
                for c in (side or {}).get("categories", [])]

    m = r.get("monthly") or {}
    out = {
        "view": view, "period": r.get("period"), "compared_with": r.get("compare"),
        "transactions_counted": r.get("count"), "headline": r.get("headline"), "pending": r.get("pending_usd"),
        "spending_by_category": cats(r.get("spending")), "income_by_category": cats(r.get("income")),
        "uncategorized": r.get("uncategorized"),
        "by_tag": [_pick(t, "name", "count", "spending", "income", "compare", "change") for t in r.get("tags", [])],
        "top_payees": [_pick(p, "payee", "count", "total", "compare", "change") for p in r.get("payees", [])],
        "largest": [_pick(x, "date", "payee", "amount", "category", "account") for x in r.get("largest", [])],
        "by_account": [_pick(a, "name", "in", "out", "transfers_in", "transfers_out", "net", "count", "share_pct")
                       for a in r.get("accounts", [])],
        "last_13_months": {"months": m.get("months"), "income": m.get("income"), "spending": m.get("spending"),
                           "net": m.get("net")},
        "note": "Spending and income leave out transfers between the user's accounts and investment trades. "
                "Amounts are scaled by the view.",
    }
    return out, f"Spending, {r['period']['label'].lower()} ({view})"


def search_transactions(s: Session, inp: dict, ctx: dict):
    from app.services import ledger

    limit = max(1, min(int(inp.get("limit") or 50), MAX_ROWS))
    typ = inp.get("type")
    if typ and typ not in ("income", "expense", "transfer", "trade"):
        raise ToolError('type is "income", "expense", "transfer" or "trade"')
    lo, hi = inp.get("min_amount"), inp.get("max_amount")
    r = ledger.list_tx(s, account_id=_resolve_accounts(s, inp.get("accounts")), start=_date(inp.get("start"), "start"),
                       end=_date(inp.get("end"), "end"), category_id=_resolve_categories(s, inp.get("categories")),
                       tag=inp.get("tags") or None, type=typ, q=(inp.get("text") or None),
                       limit=500 if (lo is not None or hi is not None) else limit)
    rows = r.get("transactions", [])
    if lo is not None or hi is not None:
        rows = [t for t in rows if (lo is None or abs(t["amount"]) >= float(lo)) and (hi is None or abs(t["amount"]) <= float(hi))]
    out_rows = [{**_pick(t, "date", "amount", "payee", "memo", "category", "account", "currency", "type", "pending",
                         "tags", "note"),
                 **({"split": [_pick(x, "category", "amount") for x in (t.get("split") or {}).get("lines", [])]}
                    if t.get("split") else {})} for t in rows[:limit]]
    if lo is not None or hi is not None:
        totals = {"count": len(rows), "money_in": round(sum(t["amount"] for t in rows if t["amount"] > 0), 2),
                  "money_out": round(sum(t["amount"] for t in rows if t["amount"] < 0), 2),
                  "only_newest_200_matches_checked": bool(r.get("has_more"))}
    else:
        totals = {"count": r.get("count"), **(r.get("totals") or {})}
    return {"matched_totals": totals, "shown": len(out_rows), "transactions": out_rows,
            "note": "Amounts are the account's own: negative is money out. matched_totals cover every match, not "
                    "just those shown; in and out leave transfers and trades out and count USD accounts only."}, \
        "Transactions" + (f' matching "{inp["text"]}"' if inp.get("text") else "")


def get_budgets(s: Session, inp: dict, ctx: dict):
    from app.services import budgets

    view = _view(inp, ctx)
    month = (inp.get("month") or "").strip() or None
    try:
        m = budgets.parse_month(month, _today()) if month else None
    except ValueError as e:
        raise ToolError(str(e)) from None
    r = budgets.month_view(s, m, view=view)

    def b(x):
        return {**_pick(x, "name", "budget", "spent", "left", "used_pct", "pace", "rollover", "carried", "available",
                        "average", "first_budget"),
                "last_months": x.get("history"),
                "subcategories": [b(c) for c in x.get("children", [])]}

    return {"view": view, "month": r.get("month"), "label": r.get("label"), "current_month": r.get("current"),
            "days_left": r.get("days_left"), "share_of_month_gone_pct": r.get("month_share_pct"),
            "has_budgets": r.get("has_budgets"), "totals": r.get("totals"),
            "budgets": [b(x) for x in r.get("budgets", [])],
            "note": "pace: ok, warn or over, judged against how much of the month has gone."}, \
        f"Budgets, {r.get('label')}"


def _entity(s: Session, owner) -> str | None:
    if not owner or str(owner).lower() in ("all", "everyone"):
        return None
    o = str(owner).strip().lower()
    for x in _owners(s):
        if o in (x["id"].lower(), x["name"].lower()):
            return x["id"]
    raise ToolError("owner is one of: " + ", ".join(f'{x["id"]} ({x["name"]})' for x in _owners(s)))


def get_tax_summary(s: Session, inp: dict, ctx: dict):
    from app.services import tax_report

    year = int(inp.get("year") or _today().year)
    entity = _entity(s, inp.get("owner"))
    r = tax_report.report(s, year, prices=_prices(), entity=entity)
    disp = r.get("disposals", [])
    by_asset: dict[str, dict] = {}
    for d in disp:
        a = by_asset.setdefault(d["asset"], {"asset": d["asset"], "sales": 0, "proceeds": 0.0, "cost": 0.0,
                                              "gain": 0.0, "short_term_gain": 0.0, "long_term_gain": 0.0})
        a["sales"] += 1
        for k in ("proceeds", "cost", "gain"):
            a[k] = round(a[k] + (d.get(k) or 0), 2)
        key = "long_term_gain" if d.get("term") == "Long" else "short_term_gain"
        a[key] = round(a[key] + (d.get("gain") or 0), 2)
    return {"year": year, "owner": r.get("entity_name"), "years_with_data": r.get("years"),
            "owners": r.get("owners"), "summary": r.get("summary"), "by_asset": list(by_asset.values()),
            "sales": [_pick(d, "asset", "qty", "acquired", "sold", "proceeds", "cost", "gain", "term", "box", "wallet",
                            "method", "acquired_note") for d in disp[:60]],
            "sales_listed": min(len(disp), 60), "sales_total": len(disp),
            "needs_input": [_pick(n, "kind", "asset", "date", "qty", "wallet", "text", "message", "detail")
                            for n in r.get("needs_input", [])][:40],
            "owner_moves": r.get("owner_moves", [])[:20],
            "note": "US federal only, per-wallet FIFO lots unless HIFO was chosen. Missing basis is listed under "
                    "needs_input and is never guessed. Not tax advice."}, \
        f"Taxes {year}" + (f" ({r.get('entity_name')})" if entity else "")


def get_lots(s: Session, inp: dict, ctx: dict):
    from app.services import tax_report

    entity = _entity(s, inp.get("owner"))
    asset = (inp.get("asset") or "").strip().upper() or None
    show = inp.get("show") or "summary"
    if show not in ("summary", "all", "turning_long_soon", "losses", "missing_basis"):
        raise ToolError('show is "summary", "all", "turning_long_soon", "losses" or "missing_basis"')
    r = tax_report.current_lots(s, _prices(), entity=entity)
    rows = r.get("lots", [])
    if asset:
        rows = [x for x in rows if x["asset"] == asset]
    if show == "turning_long_soon":
        rows = [x for x in r.get("turning_long_soon", []) if not asset or x["asset"] == asset]
    elif show == "losses":
        rows = [x for x in rows if (x.get("unrealized") or 0) < 0]
    elif show == "missing_basis":
        rows = [x for x in rows if x.get("missing_basis")]
    out = {"owner": r.get("entity_name"), "by_asset": [x for x in r.get("by_asset", []) if not asset or x["asset"] == asset],
           "turning_long_term_within_90_days": len([x for x in r.get("turning_long_soon", []) if not asset or x["asset"] == asset]),
           "lots_at_a_loss": len([x for x in r.get("losses", []) if not asset or x["asset"] == asset])}
    if show != "summary":
        out["lots"] = [_pick(x, "asset", "wallet", "owner", "acquired", "qty", "cost", "unit_cost", "price", "value",
                             "unrealized", "is_long", "long_term_from", "days_to_long", "missing_basis", "origin", "flags")
                       for x in rows[:MAX_ROWS]]
        out["lots_shown"], out["lots_matching"] = min(len(rows), MAX_ROWS), len(rows)
    out["note"] = ("Open tax lots at today's prices. by_asset: qty, cost, value, st_gain / lt_gain (unrealized short "
                   "and long term), missing (lots without basis, left out of cost and gains). Not tax advice.")
    return out, "Tax lots" + (f" ({asset})" if asset else "") + (f", {show.replace('_', ' ')}" if show != "summary" else "")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_PERIODS_PERF = '"1W", "1M", "3M", "YTD", "1Y" or "ALL"'
_PERIODS_SPEND = ('"this_week", "this_month", "this_quarter", "this_year", "last_month", "last_quarter", "last_year", '
                  '"last_30", "last_90", "last_365" (days) or "custom" (with start and end)')

TOOLS: dict[str, dict] = {
    "get_overview": {
        "fn": get_overview,
        "description": "Net worth now: total, assets, liabilities, value by category (crypto, cash, investments, "
                       "retirement, metals, real estate, credit cards, loans), how fresh each source is (last crypto "
                       "sync, Copilot data time, accounts due an update, sync problems) and the owners (Personal and "
                       "businesses with their ownership %). Start here for broad questions.",
        "properties": {"view": VIEW_PROP},
    },
    "list_accounts": {
        "fn": list_accounts,
        "description": "Every account counted in net worth with its current value, owner and share: Copilot Money "
                       "accounts, accounts on the Accounts page, manual accounts, properties, the metals inventory, "
                       "each Ledger hardware wallet account and Coinbase holdings. Optionally only one category.",
        "properties": {"view": VIEW_PROP, "category": {
            "type": "string", "description": "Only this category id: crypto, cash, investment, retirement, metals, "
                                             "property, credit, loan or other."}},
    },
    "get_crypto_holdings": {
        "fn": get_crypto_holdings,
        "description": "Crypto (BTC, ETH, SOL, XRP, LTC, and USDT or USDC on Ledger) per coin: quantity, price, value, how much is on Ledger "
                       "wallets vs Coinbase, per wallet with its owner, plus cost basis and unrealized gains from the "
                       "tax lots.",
        "properties": {"view": VIEW_PROP, "asset": {"type": "string", "description": "Only this coin, e.g. BTC."}},
    },
    "get_history": {
        "fn": get_history,
        "description": "Recorded daily net worth history between two dates: the total, by category, or per item "
                       "(start, end, change, low, high for every account). Use it for 'what was my net worth on', "
                       "trends, and 'which accounts changed most between'.",
        "properties": {"view": VIEW_PROP,
                       "start": {"type": "string", "description": "First day, YYYY-MM-DD (default 90 days before end)."},
                       "end": {"type": "string", "description": "Last day, YYYY-MM-DD (default today)."},
                       "group": {"type": "string", "enum": ["total", "category", "items"],
                                 "description": "total (default), category, or items."}},
    },
    "get_performance": {
        "fn": get_performance,
        "description": "How net worth changed over a standard period and why, like the Performance page: change in "
                       "$ and %, per category with each item, biggest gainers and losers, funds and stocks, new and "
                       "closed items, price vs quantity effect for crypto. Wallet moves are netted out. Also returns "
                       "the headline change for every period at once.",
        "properties": {"view": VIEW_PROP,
                       "period": {"type": "string", "enum": ["1W", "1M", "3M", "YTD", "1Y", "ALL"],
                                  "description": "The period to break down: " + _PERIODS_PERF + " (default 1M)."}},
    },
    "get_spending": {
        "fn": get_spending,
        "description": "Spending and income report like the Spending page, for a period compared with the previous "
                       "period or a year ago: income, spending, net and savings rate, by category with subcategories, "
                       "by tag, top payees, largest transactions, per account, and the last 13 months. Filters by "
                       "category, account or tag names.",
        "properties": {"view": VIEW_PROP,
                       "period": {"type": "string", "description": _PERIODS_SPEND + ". Default this_month."},
                       "start": {"type": "string", "description": "With period custom: first day, YYYY-MM-DD."},
                       "end": {"type": "string", "description": "With period custom: last day, YYYY-MM-DD."},
                       "compare": {"type": "string", "enum": ["previous", "year_ago", "none"]},
                       "categories": {"type": "array", "items": {"type": "string"},
                                      "description": "Only these categories (names; a parent includes its subcategories)."},
                       "accounts": {"type": "array", "items": {"type": "string"}, "description": "Only these accounts (names)."},
                       "tags": {"type": "array", "items": {"type": "string"}, "description": "Only these tags."}},
    },
    "search_transactions": {
        "fn": search_transactions,
        "description": "Find bank, card and other account transactions (the Accounts page) by text in the payee or "
                       "memo, dates, categories, accounts, tags, type or amount, newest first, with totals of "
                       "everything matched. Not for crypto wallet or Coinbase activity.",
        "properties": {"text": {"type": "string", "description": "Words in the payee, memo or note."},
                       "start": {"type": "string"}, "end": {"type": "string"},
                       "categories": {"type": "array", "items": {"type": "string"}},
                       "accounts": {"type": "array", "items": {"type": "string"}},
                       "tags": {"type": "array", "items": {"type": "string"}},
                       "type": {"type": "string", "enum": ["income", "expense", "transfer", "trade"]},
                       "min_amount": {"type": "number", "description": "Smallest absolute amount."},
                       "max_amount": {"type": "number", "description": "Largest absolute amount."},
                       "limit": {"type": "integer", "description": "How many to list, up to 100 (default 50)."}},
    },
    "get_budgets": {
        "fn": get_budgets,
        "description": "Monthly budgets vs actual spending for one month: per category budget, spent, left, % used, "
                       "pace, rollover carried, the average and the previous months.",
        "properties": {"view": VIEW_PROP,
                       "month": {"type": "string", "description": "YYYY-MM (default this month)."}},
    },
    "get_tax_summary": {
        "fn": get_tax_summary,
        "description": "Crypto taxes for one year like the Taxes page: realized gains short and long term, Form 8949 "
                       "boxes, per coin, the sales with their lots, items that need input (missing basis), and owner "
                       "moves. Per owner or for everyone.",
        "properties": {"year": {"type": "integer"},
                       "owner": {"type": "string", "description": "An owner id or name; leave out for all owners."}},
    },
    "get_lots": {
        "fn": get_lots,
        "description": "Open crypto tax lots at today's prices: per coin quantity, cost, value and unrealized short "
                       "and long term gain, and when asked the lots themselves: all, those turning long term within "
                       "90 days, those at a loss, or those missing basis. Use it for 'what would selling X cost in "
                       "tax' (combine with the lot order) and tax-loss questions.",
        "properties": {"asset": {"type": "string"},
                       "owner": {"type": "string", "description": "An owner id or name; leave out for all owners."},
                       "show": {"type": "string", "enum": ["summary", "all", "turning_long_soon", "losses", "missing_basis"]}},
    },
}


_NEEDS_TAX = {"get_tax_summary", "get_lots"}  # US tax rules: not offered where the Taxes page is off


def _offered(name: str) -> bool:
    from app.services import region

    return name not in _NEEDS_TAX or region.has("tax")


def schemas() -> list[dict]:
    """Tool definitions for Anthropic's Messages API."""
    return [{"name": n, "description": t["description"],
             "input_schema": {"type": "object", "properties": t["properties"], "additionalProperties": False}}
            for n, t in TOOLS.items() if _offered(n)]


def run(s: Session, name: str, inp: dict, ctx: dict) -> dict:
    """Run one tool. Returns {result (cleaned, JSON text), summary, error, ms}. Never raises."""
    t0 = time.perf_counter()
    tool = TOOLS.get(name) if _offered(name) else None
    if tool is None:
        return {"result": json.dumps({"error": f"No tool called {name}"}), "summary": name, "error": True, "ms": 0}
    if not isinstance(inp, dict):
        inp = {}
    try:
        data, summary = tool["fn"](s, inp, ctx)
        err = False
    except ToolError as e:
        data, summary, err = {"error": str(e)}, name, True
    except Exception as e:  # noqa: BLE001  a tool must never take the conversation down
        import logging

        logging.getLogger(__name__).warning("Assistant tool %s failed: %s", name, type(e).__name__)
        data, summary, err = {"error": "This tool failed on this data. Try other inputs or another tool."}, name, True
    text = json.dumps(privacy.clean(data), separators=(",", ":"), ensure_ascii=False, default=str)
    return {"result": text, "summary": summary, "error": err, "ms": int((time.perf_counter() - t0) * 1000)}
