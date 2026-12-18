"""Tax-year reports built on the lot engine: Form 8949 rows, income, year-end lots, and the CPA export."""
from __future__ import annotations

import csv
import io
import zipfile
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlmodel import Session, select

from app.models import ManualBasis
import re

from app.services.tax import (BROKERS, OTHER, OUTSIDE, Engine, build_engine, form_box, is_long, load_elections,
                              local_date, one_year_after, owner_names, tz_of, utc)

BOX_TEXT = {
    "C": "Short-term, no Form 1099-B received",
    "F": "Long-term, no Form 1099-B received",
    "G": "Short-term, on Form 1099-DA with basis reported to the IRS",
    "H": "Short-term, on Form 1099-DA without basis reported to the IRS",
    "I": "Short-term, no Form 1099-DA received",
    "J": "Long-term, on Form 1099-DA with basis reported to the IRS",
    "K": "Long-term, on Form 1099-DA without basis reported to the IRS",
    "L": "Long-term, no Form 1099-DA received",
}
FLAG_TEXT = {
    "unknown": "Basis missing",
    "manual": "Basis from your records",
    "via_outside": "Traced through a wallet outside this app",
    "income": "Received as income",
    "migrated": "Token migration (basis carried over)",
    "dust": "Dust (zero basis)",
    "owner_move": "Came from another owner (basis carried over)",
}

METHOD_NOTES = [
    "Cost basis is the USD amount paid, including fees. Proceeds are the USD received, net of fees.",
    "Basis is tracked per wallet: Coinbase, a Coinbase Business account, Coinbase Pro, Ledger, and outside wallets (addresses this app does "
    "not track, assumed to be the taxpayer's own). This follows Rev. Proc. 2024-28 for 2025 onward.",
    "Units are taken first in, first out within each wallet unless a 'highest cost first' standing order was "
    "recorded before the sale (books-and-records identification, Notices 2025-7 and 2026-20). Each sale lists "
    "the method in force.",
    "Moves between the taxpayer's own wallets are not sales. Purchase date and cost carry over. Coins spent on the "
    "network fee are not treated as a sale; their cost is added to the coins that arrived.",
    "Staking, interest and Coinbase rewards are ordinary income at their USD value when received "
    "(Rev. Rul. 2023-14), and that value is their basis.",
    "Long-term means held more than one year. Dates use the taxpayer's local time zone.",
    "Each owner (the individual, or a business) keeps separate books: a sale only uses that owner's own lots. "
    "Coinbase rows take the owner of their Coinbase portfolio, Ledger rows the owner of their Ledger account, and "
    "older history the owner set by the taxpayer's own rules. Coins that moved between owners keep their purchase "
    "date and cost and are listed separately, since that may be a contribution, distribution or loan.",
    "Coins with no traceable purchase are marked 'Basis missing' and never priced by estimate. Where the "
    "taxpayer supplied the original purchase from their own records, the row says 'Basis from your records'. "
    "For those rows the acquisition date shown is the date the coins arrived, so the real holding period may be longer.",
    "Form 8949 boxes: sales before 2025 use C/F (no 1099-B). Coinbase sales from 2025 use H/K (1099-DA, basis "
    "not reported) unless the coins were bought on Coinbase in 2026 or later and never left it (G/J). "
    "Sales outside a broker use I/L.",
]


def _d(x: Decimal | None) -> str:
    if x is None:
        return ""
    s = f"{x:.10f}".rstrip("0").rstrip(".")
    return s or "0"


def _m(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


def year_bounds(year: int, tz) -> tuple[datetime, datetime]:
    start = datetime.combine(date(year, 1, 1), time.min, tz).astimezone(timezone.utc)
    end = datetime.combine(date(year, 12, 31), time.max, tz).astimezone(timezone.utc)
    return start, end


def _disposal_rows(eng: Engine, year: int, tz) -> list[dict]:
    rows = []
    for d in eng.disposals:
        sold = local_date(d["sold"], tz)
        if sold.year != year:
            continue
        if d["qty"] < Decimal("0.000001") and abs(d["proceeds"]) < 0.01 and not d["cost"]:
            continue  # rounding dust left over from transfers: nothing to report
        acq = local_date(d["acquired"], tz)
        long = is_long(acq, sold)
        unknown = d["cost"] is None
        rows.append({
            "asset": d["asset"], "qty": d["qty"], "description": f"{_d(d['qty'])} {d['asset']}",
            "acquired": acq.isoformat(), "acquired_note": "arrived" if ({"unknown", "manual"} & set(d["flags"])) and unknown else "",
            "sold": sold.isoformat(), "proceeds": _m(d["proceeds"]), "cost": _m(d["cost"]),
            "gain": None if unknown else _m(d["proceeds"] - d["cost"]),
            "term": "Long" if long else "Short", "box": form_box(d["wallet"], year, long, d["covered"], eng.brokers),
            "wallet": d["wallet"], "method": d["method"], "ref": d["key"], "origin": d["origin"],
            "flags": [FLAG_TEXT[f] for f in d["flags"] if f in FLAG_TEXT], "missing_basis": unknown,
            "entity": d.get("entity"),
        })
    rows.sort(key=lambda r: (r["sold"], r["asset"], r["acquired"]))
    return rows


def _summary(rows: list[dict], income: list[dict]) -> dict:
    out = {}
    for term in ("Short", "Long"):
        rs = [r for r in rows if r["term"] == term]
        known = [r for r in rs if not r["missing_basis"]]
        out[term.lower()] = {
            "proceeds": round(sum(r["proceeds"] for r in rs), 2),
            "cost": round(sum(r["cost"] for r in known), 2),
            "gain": round(sum(r["gain"] for r in known), 2),
            "rows": len(rs),
            "missing_rows": len(rs) - len(known),
            "missing_proceeds": round(sum(r["proceeds"] for r in rs if r["missing_basis"]), 2),
        }
    boxes = defaultdict(lambda: {"proceeds": 0.0, "cost": 0.0, "gain": 0.0, "rows": 0, "missing_rows": 0})
    for r in rows:
        b = boxes[r["box"]]
        b["proceeds"] += r["proceeds"]
        b["rows"] += 1
        if r["missing_basis"]:
            b["missing_rows"] += 1
        else:
            b["cost"] += r["cost"]
            b["gain"] += r["gain"]
    out["boxes"] = [{"box": k, "text": BOX_TEXT[k], **{kk: round(v, 2) if isinstance(v, float) else v for kk, v in b.items()}}
                    for k, b in sorted(boxes.items())]
    out["income"] = round(sum(i["usd"] or 0 for i in income), 2)
    out["complete"] = not any(r["missing_basis"] for r in rows)
    return out


def _income_rows(eng: Engine, year: int, tz) -> list[dict]:
    rows = []
    for i in eng.income:
        d = local_date(i["ts"], tz)
        if d.year == year:
            rows.append({"date": d.isoformat(), "asset": i["asset"], "qty": i["qty"], "qty_text": _d(i["qty"]),
                         "usd": _m(i["usd"]), "type": i["type"], "wallet": i["wallet"], "ref": i["key"],
                         "review": i["review"], "entity": i.get("entity")})
    rows.sort(key=lambda r: r["date"])
    return rows


def _income_summary(rows: list[dict]) -> list[dict]:
    g = defaultdict(lambda: {"count": 0, "qty": Decimal(0), "usd": 0.0})
    for r in rows:
        k = (r["asset"], r["type"])
        g[k]["count"] += 1
        g[k]["qty"] += r["qty"]
        g[k]["usd"] += r["usd"] or 0
    return [{"asset": a, "type": t, "count": v["count"], "qty": _d(v["qty"]), "usd": round(v["usd"], 2)}
            for (a, t), v in sorted(g.items())]


def _lot_rows(lots, tz, prices: dict[str, float] | None = None, today: date | None = None) -> list[dict]:
    out = []
    for l in sorted(lots, key=lambda l: (l.asset, l.wallet, l.acquired)):
        if l.qty < Decimal("0.00000001"):
            continue
        acq = local_date(l.acquired, tz)
        row = {"asset": l.asset, "wallet": l.wallet, "acquired": acq.isoformat(), "qty": _d(l.qty), "qty_num": float(l.qty),
               "cost": _m(l.cost), "unit_cost": _m(l.unit()), "origin": l.origin,
               "flags": [FLAG_TEXT[f] for f in sorted(l.flags) if f in FLAG_TEXT], "missing_basis": l.cost is None,
               "long_term_from": (one_year_after(acq) + (date.resolution)).isoformat(), "entity": l.entity}
        if prices is not None:
            px = prices.get(l.asset)
            value = float(l.qty) * px if px else None
            row["price"] = px
            row["value"] = _m(value)
            row["unrealized"] = None if value is None or l.cost is None else _m(value - l.cost)
            if today:
                lt_on = one_year_after(acq) + date.resolution
                row["is_long"] = today >= lt_on
                row["days_to_long"] = max(0, (lt_on - today).days)
        out.append(row)
    return out


def years_available(eng: Engine, tz) -> list[int]:
    ys = {local_date(d["sold"], tz).year for d in eng.disposals} | {local_date(i["ts"], tz).year for i in eng.income}
    ys.add(datetime.now(tz).year)
    return sorted(ys, reverse=True)


def needs_input(s: Session, eng: Engine, tz, entity: str | None = None) -> list[dict]:
    """Coins with no traceable purchase: what you can fill in from your own records. Grouped by the
    transfer (or sale) they belong to, with the entries you already made."""
    manual = defaultdict(list)
    for m in s.exec(select(ManualBasis).order_by(ManualBasis.id)).all():
        manual[m.event_key].append({"id": m.id, "qty": m.qty, "acquired_on": local_date(m.acquired_on, tz).isoformat(),
                                    "cost_usd": m.cost_usd, "note": m.note})
    affects = defaultdict(set)
    for d in eng.disposals:
        if d["cost"] is None:
            affects[d["origin_key"]].add(local_date(d["sold"], tz).year)
    def card(key, kind, ev_info, i=None):
        src = ev_info or i
        q = ev_info["needed"] if ev_info else i["qty"]
        row = {"key": key, "kind": kind, "date": local_date(src["ts"], tz).isoformat(), "asset": src["asset"],
               "wallet": src["wallet"], "qty": _d(q), "label": src["label"], "detail": (i or {}).get("detail", ""),
               "value_then": _m(src["value_then"]), "hash": src.get("hash"), "entries": manual.get(key, []),
               "years": sorted(affects.get(key, set())), "received": "", "carried": "", "carried_from": []}
        if ev_info and ev_info.get("received") is not None and ev_info["carried"] > 0:
            row["received"], row["carried"] = _d(ev_info["received"]), _d(ev_info["carried"])
            row["carried_from"] = [{"date": local_date(c["ts"], tz).isoformat(), "wallet": c["wallet"], "qty": _d(c["qty"])}
                                   for c in ev_info["carried_from"]]
        return row

    out, seen = [], set()
    for i in eng.issues:
        if i["kind"] not in ("basis_needed", "sold_untracked") or i["key"] in seen:
            continue
        if entity and i.get("entity") != entity:
            continue
        seen.add(i["key"])
        # qty is everything this event needed a basis for, before your entries, so "left to fill" counts each once
        out.append(card(i["key"], i["kind"], eng.basis_events.get(i["key"]), i))
    # Events your entries fully cover no longer raise an issue; still list them, with their details, so they can be edited.
    for key, info in eng.basis_events.items():
        if key in seen or not info["yours"] or info["open"] > 0 or (entity and info.get("entity") != entity):
            continue
        seen.add(key)
        out.append(card(key, "resolved", info))
    # Entries for an event that no longer exists (e.g. a transaction that went away after a re-sync)
    for key, entries in manual.items():
        if key not in seen and not entity:
            out.append({"key": key, "kind": "resolved", "date": entries[0]["acquired_on"], "asset": "", "wallet": "",
                        "qty": "", "label": "", "detail": "", "value_then": None, "hash": None,
                        "entries": entries, "years": [], "received": "", "carried": "", "carried_from": []})
    out.sort(key=lambda r: (r["kind"] == "resolved", r["date"]))
    return out


def owners_info(s: Session, eng: Engine | None = None, entity: str | None = None) -> dict:
    """The owners a report can be filtered by, and the one picked (None = everyone)."""
    names = owner_names(s)
    used = set()
    if eng is not None:
        used = {d.get("entity") for d in eng.disposals} | {i.get("entity") for i in eng.income} | \
               {l.entity for l in eng.holdings()}
    opts = [{"id": k, "name": v} for k, v in names.items() if k != OTHER or OTHER in used]
    ent = entity if entity in names else None
    return {"entity": ent, "entity_name": names.get(ent) if ent else "All owners", "owners": opts, "names": names}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "owner"


def report(s: Session, year: int, prices: dict[str, float] | None = None, entity: str | None = None) -> dict:
    tz = tz_of(s)
    eng = build_engine(s, prices).run()
    _, end = year_bounds(year, tz)
    eoy = build_engine(s, prices).run(until=end)
    oi = owners_info(s, eng, entity)
    ent, names = oi["entity"], oi["names"]

    def keep(e) -> bool:
        return ent is None or e == ent

    def named(r: dict) -> dict:
        r["owner"] = names.get(r.get("entity"), "Personal")
        return r

    rows = [named(r) for r in _disposal_rows(eng, year, tz) if keep(r["entity"])]
    inc = [named(r) for r in _income_rows(eng, year, tz) if keep(r["entity"])]
    transfers = [{**t, "date": local_date(t["ts"], tz).isoformat(), "qty": _d(t["qty"]), "fee": _d(t["fee"]),
                  "from_owner": names.get(t["from_entity"], ""), "to_owner": names.get(t["to_entity"], "")}
                 for t in eng.transfers if local_date(t["ts"], tz).year == year
                 and (keep(t["from_entity"]) or keep(t["to_entity"]))]
    for t in transfers:
        t.pop("ts", None)
    reviews = [{"date": local_date(i["ts"], tz).isoformat(), "asset": i["asset"], "qty": _d(i["qty"]), "label": i["label"],
                "detail": i["detail"], "usd": _m(i["value_then"]), "owner": names.get(i.get("entity"), "")}
               for i in eng.issues if i["kind"] == "review" and local_date(i["ts"], tz).year == year
               and keep(i.get("entity"))]
    moves = [{"date": local_date(m["ts"], tz).isoformat(), "asset": m["asset"], "qty": _d(m["qty"]),
              "from_owner": names.get(m["from_entity"], ""), "to_owner": names.get(m["to_entity"], ""),
              "from": m["from"], "to": m["to"], "cost": m["cost"], "missing_basis": m["missing_basis"],
              "usd": _m(m["value_then"]), "hash": m["hash"], "ref": m["key"], "label": m.get("label", "")}
             for m in eng.owner_moves if local_date(m["ts"], tz).year == year
             and (keep(m["from_entity"]) or keep(m["to_entity"]))]
    return {
        "entity": ent, "entity_name": oi["entity_name"], "owners": oi["owners"], "owner_moves": moves,
        "year": year, "tz": str(tz), "years": years_available(eng, tz),
        "summary": _summary(rows, inc), "disposals": rows,
        "income": inc, "income_summary": _income_summary(inc),
        "holdings": [named(r) for r in _lot_rows(eoy.holdings(), tz) if keep(r["entity"])],
        "transfers": transfers, "reviews": reviews,
        "elections": [{"method": e.method, "effective": e.effective.isoformat(), "recorded": e.recorded.isoformat()}
                      for e in load_elections(s)],
        "method_notes": METHOD_NOTES, "generated": datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z"),
    }


def current_lots(s: Session, prices: dict[str, float], entity: str | None = None) -> dict:
    tz = tz_of(s)
    eng = build_engine(s, prices).run()
    today = datetime.now(tz).date()
    oi = owners_info(s, eng, entity)
    rows = [r for r in _lot_rows(eng.holdings(), tz, prices, today) if oi["entity"] is None or r["entity"] == oi["entity"]]
    for r in rows:
        r["owner"] = oi["names"].get(r["entity"], "Personal")
    by = defaultdict(lambda: {"qty": 0.0, "cost": 0.0, "value": 0.0, "missing": 0, "lots": 0, "st_gain": 0.0,
                              "lt_gain": 0.0, "loss_lots": 0})
    for r in rows:
        b = by[r["asset"]]
        b["qty"] += r["qty_num"]
        b["lots"] += 1
        b["value"] += r.get("value") or 0
        if r["missing_basis"]:
            b["missing"] += 1
        else:
            b["cost"] += r["cost"]
            if r.get("unrealized") is not None:
                b["lt_gain" if r.get("is_long") else "st_gain"] += r["unrealized"]
                if r["unrealized"] < 0:
                    b["loss_lots"] += 1
    soon = [r for r in rows if not r.get("is_long") and r.get("days_to_long") is not None and r["days_to_long"] <= 90
            and (r.get("unrealized") or 0) > 0]
    return {"lots": rows, "by_asset": [{"asset": a, **{k: round(v, 2) if isinstance(v, float) else v for k, v in b.items()}}
                                       for a, b in sorted(by.items())],
            "turning_long_soon": soon, "losses": [r for r in rows if (r.get("unrealized") or 0) < 0],
            "entity": oi["entity"], "entity_name": oi["entity_name"], "owners": oi["owners"]}


# ---------------------------------------------------------------------------
# CPA export
# ---------------------------------------------------------------------------


def _csv(header: list[str], rows: list[list]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    return buf.getvalue()


def export_name(rep: dict) -> str:
    y = rep["year"]
    return f"crypto-tax-{y}-{slug(rep['entity_name'])}" if rep.get("entity") else f"crypto-tax-{y}"


def export_zip(rep: dict, html: str) -> bytes:
    y = rep["year"]
    files = {}
    files[f"form8949_{y}.csv"] = _csv(
        ["Box", "(a) Description", "(b) Date acquired", "(c) Date sold", "(d) Proceeds", "(e) Cost basis",
         "(f) Code", "(g) Adjustment", "(h) Gain or loss", "Term", "Wallet", "Lot method", "Basis status", "Sale reference",
         "Owner"],
        [[r["box"], r["description"], r["acquired"] if not r["missing_basis"] else f"{r['acquired']} (arrived; purchase date unknown)",
          r["sold"], f"{r['proceeds']:.2f}", "" if r["missing_basis"] else f"{r['cost']:.2f}", "", "",
          "" if r["gain"] is None else f"{r['gain']:.2f}", r["term"], r["wallet"], r["method"],
          "; ".join(r["flags"]) or "Purchase on file", r["ref"], r.get("owner", "")] for r in rep["disposals"]])
    s = rep["summary"]
    files[f"schedule_d_summary_{y}.csv"] = _csv(
        ["Box", "Meaning", "Rows", "Proceeds", "Cost basis (known)", "Gain or loss (known)", "Rows missing basis"],
        [[b["box"], b["text"], b["rows"], f"{b['proceeds']:.2f}", f"{b['cost']:.2f}", f"{b['gain']:.2f}", b["missing_rows"]]
         for b in s["boxes"]])
    files[f"income_{y}.csv"] = _csv(
        ["Date received", "Asset", "Quantity", "USD value when received", "Type", "Wallet", "Needs review", "Reference",
         "Owner"],
        [[r["date"], r["asset"], r["qty_text"], "" if r["usd"] is None else f"{r['usd']:.2f}", r["type"], r["wallet"],
          "yes" if r["review"] else "", r["ref"], r.get("owner", "")] for r in rep["income"]])
    files[f"holdings_{y}-12-31.csv"] = _csv(
        ["Asset", "Wallet", "Date acquired", "Quantity", "Cost basis", "Cost per coin", "Long-term from", "Basis status", "Origin",
         "Owner"],
        [[r["asset"], r["wallet"], r["acquired"], r["qty"], "" if r["cost"] is None else f"{r['cost']:.2f}",
          "" if r["unit_cost"] is None else f"{r['unit_cost']:.2f}", r["long_term_from"], "; ".join(r["flags"]) or "Purchase on file",
          r["origin"], r.get("owner", "")] for r in rep["holdings"]])
    files[f"transfers_{y}.csv"] = _csv(
        ["Date", "Asset", "Quantity arrived", "From", "To", "Network fee (coins)", "Matched both sides", "Transaction hash",
         "From owner", "To owner"],
        [[t["date"], t["asset"], t["qty"], t["from"], t["to"], t["fee"], "yes" if t["matched"] else "no", t["hash"] or "",
          t.get("from_owner", ""), t.get("to_owner", "")] for t in rep["transfers"]])
    files[f"owner_moves_{y}.csv"] = _csv(
        ["Date", "Asset", "Quantity", "From owner", "To owner", "From wallet", "To wallet", "Cost basis carried",
         "USD value then", "Transaction hash", "Description"],
        [[m["date"], m["asset"], m["qty"], m["from_owner"], m["to_owner"], m["from"], m["to"],
          "basis missing" if m["missing_basis"] else f"{m['cost']:.2f}", "" if m["usd"] is None else f"{m['usd']:.2f}",
          m["hash"] or "", m.get("label", "")] for m in rep.get("owner_moves", [])])
    files[f"report_{y}.html"] = html
    files["README.txt"] = (
        f"Crypto tax records for {y} ({rep.get('entity_name') or 'All owners'}), generated {rep['generated']} "
        "by a local portfolio tool.\n\n"
        "NOT TAX ADVICE. US federal rules only. These figures come from software provided as is, without warranty,\n"
        "and may be incomplete or wrong. A CPA or tax professional should review them before anything is filed.\n\n"
        "Files:\n"
        f"  report_{y}.html            Summary and all details. Open in a browser; print to PDF if needed.\n"
        f"  form8949_{y}.csv           One row per lot sold, with the Form 8949 box.\n"
        f"  schedule_d_summary_{y}.csv Totals per Form 8949 box.\n"
        f"  income_{y}.csv             Staking, interest and rewards received (ordinary income).\n"
        f"  holdings_{y}-12-31.csv     Lots still held at year end, with cost basis.\n"
        f"  transfers_{y}.csv          Moves between the taxpayer's own wallets (not sales).\n"
        f"  owner_moves_{y}.csv        Coins that went from one owner to another (basis carried over; ask how to book them).\n\n"
        "Method:\n" + "\n".join(f"  - {n}" for n in METHOD_NOTES) + "\n\n"
        "Rows marked 'Basis missing' have no traceable purchase in the records and need the taxpayer's input.\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(f"{export_name(rep)}/{name}", body)
    return buf.getvalue()
