"""Precious metals inventory to and from CSV.

Export writes every column of every item. Location codes go out as codes; their names never leave the keychain.
Import reads a CSV (Coldbook's own export, or a list with common column names such as `certification_number`,
`gross_g`, `fineness`, `invoice_line`), shows a preview first (new, duplicate, invalid, with the reason for each row)
and only then adds the new rows. Existing items are never changed by an import.

Duplicates are found by certificate (grading service + number), then by your own tag. Rows with neither are new
every time, so several identical uncertified coins stay separate rows.

Weights: one way only, gross weight x purity. A fine weight in the file is only checked against that, never used
instead. A gram weight that is a rounded conversion of a preset's troy-ounce weight (33.436238 g for a $20 Double
Eagle's 1.075 oz) is stored as the exact troy-ounce figure. Invoice prices are kept as evidence and never become
what you paid; a blank cost stays unknown.
"""
from __future__ import annotations

import csv
import io
from datetime import date

from sqlmodel import Session, select

from app.models import MetalItem
from app.services import manual_assets as ma

MAX_ROWS = 2000
MAX_BYTES = 2_000_000
FINE_TOLERANCE_OZ = 0.00001  # per piece

COLUMNS = ["metal", "product", "form", "quantity", "weight", "weight_unit", "purity", "fine_oz", "issue", "grader",
           "grade", "serial", "tag", "purchase_date", "cost_usd", "premium_pct", "market_usd", "market_as_of",
           "market_source", "pcgs_no", "ref_invoice", "ref_line", "ref_label", "ref_price_usd", "ref_match", "location", "notes"]

ALIASES = {
    "description": "description", "qty": "quantity", "unit": "weight_unit", "fineness": "purity",
    "gross_weight": "weight", "fine_gold_ozt": "fine_oz", "fine_ozt": "fine_oz", "fine_oz": "fine_oz",
    "pcgs_number": "pcgs_no", "pcgs": "pcgs_no", "pcgs_coin_number": "pcgs_no", "grading_service": "grader", "certification_number": "serial", "cert": "serial", "cert_number": "serial",
    "certificate": "serial", "photo_id": "tag", "acquisition_date": "purchase_date", "personal_cost_usd": "cost_usd",
    "cost": "cost_usd", "market_value_usd": "market_usd", "reference_order": "ref_invoice", "invoice": "ref_invoice",
    "invoice_line": "ref_line", "invoice_grade": "ref_label", "reference_price_usd": "ref_price_usd",
    "match": "ref_match",
}
EXTRA = {"description", "gross_g", "gross_ozt", "year", "mintmark", "series", "face_usd", "reference_dealer"}
IGNORED_QUIETLY = {"fine_gold_g", "country", "issuer", "mint", "order_date", "id", "value_usd", "melt_usd"}
_INJECTION = ("=", "+", "-", "@", "\t", "\r")


def _key(h: str) -> str:
    k = (h or "").strip().lower().replace(" ", "_").replace("-", "_")
    return ALIASES.get(k, k)


def _cell(v) -> str:
    """Text a spreadsheet won't run as a formula (a leading ' is dropped again on import)."""
    if v is None:
        return ""
    if isinstance(v, float):
        return repr(v) if v != int(v) else str(int(v)) if abs(v) < 1e15 else repr(v)
    t = str(v)
    return "'" + t if t.startswith(_INJECTION) else t


def export_csv(s: Session) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(COLUMNS)
    for m in s.exec(select(MetalItem).order_by(MetalItem.metal, MetalItem.id)).all():
        row = []
        for c in COLUMNS:
            if c == "fine_oz":
                row.append(_cell(round(ma.fine_oz(m), 6)))
                continue
            v = getattr(m, c)
            row.append(v.isoformat() if isinstance(v, date) else _cell(v))
        w.writerow(row)
    return buf.getvalue()


def _text(v: str | None) -> str | None:
    v = (v or "").strip()
    if len(v) > 1 and v[0] == "'" and v[1] in "=+-@\t\r":
        v = v[1:]
    return v or None


def _num(v: str | None, what: str) -> float | None:
    v = _text(v)
    if v is None:
        return None
    try:
        return float(v.replace(",", "").replace("$", ""))
    except ValueError:
        raise ValueError(f"{what} isn't a number: {v}") from None


def _date(v: str | None, what: str) -> date | None:
    v = _text(v)
    if v is None:
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        raise ValueError(f"{what} isn't a date (YYYY-MM-DD): {v}") from None


def _snap_grams(grams: float) -> tuple[float, str]:
    """A gram weight that is just a rounded conversion of a preset's exact troy-ounce weight -> that weight."""
    oz = grams / ma.G_PER_OZT
    for _pid, _label, _metal, _form, pw, pu, _pp in ma.PRESETS:
        if pu == "ozt" and abs(oz - pw) <= 1e-6:
            return pw, "ozt"
    return grams, "g"


def _row_to_data(raw: dict) -> dict:
    r = {_key(k): v for k, v in raw.items() if k is not None}
    d: dict = {}
    d["metal"] = (_text(r.get("metal")) or "gold").lower()
    d["form"] = (_text(r.get("form")) or "coin").lower()
    if d["form"] not in ("coin", "bar", "round", "other"):
        d["form"] = "other"
    q = _num(r.get("quantity"), "Quantity")
    d["quantity"] = 1.0 if q is None else q
    product = _text(r.get("product"))
    if not product and _text(r.get("series")):
        face = _num(r.get("face_usd"), "Face value")
        product = (f"${face:g} " if face else "") + _text(r.get("series"))
    d["product"] = product or _text(r.get("description")) or ""
    weight, unit = _num(r.get("weight"), "Weight"), (_text(r.get("weight_unit")) or "").lower()
    if weight is None and _num(r.get("gross_g"), "Gross grams") is not None:
        weight, unit = _snap_grams(_num(r.get("gross_g"), "Gross grams"))
    elif weight is None and _num(r.get("gross_ozt"), "Gross ounces") is not None:
        weight, unit = _num(r.get("gross_ozt"), "Gross ounces"), "ozt"
    elif weight is not None and unit == "g":
        weight, unit = _snap_grams(weight)
    if weight is None:
        raise ValueError("Needs the gross weight of one piece (weight, gross_g or gross_ozt)")
    d["weight"], d["weight_unit"] = weight, unit or "ozt"
    purity = _num(r.get("purity"), "Purity")
    if purity is None:
        raise ValueError("Needs the purity (fineness), e.g. 0.900")
    d["purity"] = purity / 1000 if purity > 1 else purity  # 999.9 -> 0.9999
    issue = _text(r.get("issue"))
    if not issue and _text(r.get("year")):
        year = _text(r.get("year"))
        mark = _text(r.get("mintmark"))
        issue = f"{year}-{mark}" if mark else year
    d["issue"] = issue
    invoice = _text(r.get("ref_invoice"))
    dealer = _text(r.get("reference_dealer"))
    if invoice and dealer and dealer.lower() not in invoice.lower():
        invoice = f"{dealer} {invoice}"
    d["ref_invoice"] = invoice or None
    line = _num(r.get("ref_line"), "Invoice line")
    if line is not None and line != int(line):
        raise ValueError(f"Invoice line isn't a whole number: {line:g}")
    d["ref_line"] = int(line) if line is not None else None
    for k in ("grader", "grade", "serial", "tag", "market_source", "ref_label", "location", "notes"):
        d[k] = _text(r.get(k))
    match = _text(r.get("ref_match"))
    d["ref_match"] = match.lower().replace(" ", "_").replace("-", "_") if match else None
    for k, what in (("cost_usd", "Cost"), ("premium_pct", "Premium"), ("market_usd", "Market estimate"),
                    ("ref_price_usd", "Reference price")):
        d[k] = _num(r.get(k), what)
    if d["premium_pct"] is None:
        d["premium_pct"] = 0.0
    d["purchase_date"] = _date(r.get("purchase_date"), "Purchase date")
    d["market_as_of"] = _date(r.get("market_as_of"), "Estimate date")
    fine = _num(r.get("fine_oz"), "Fine ounces")
    if fine is not None:
        per_piece = d["weight"] * ma.OZT_PER.get(d["weight_unit"], 1.0) * d["purity"]
        # The file may give fine metal per piece (most lists) or for the whole row (Coldbook's export).
        if min(abs(fine - per_piece), abs(fine - per_piece * d["quantity"])) > FINE_TOLERANCE_OZ * d["quantity"]:
            raise ValueError(f"Fine weight {fine:g} oz doesn't match gross weight x purity ({per_piece:.6f} oz per "
                             "piece). Check which weight is which.")
    return d


def preview(s: Session, text: str) -> dict:
    """What an import of `text` would do. Writes nothing."""
    from app.services import metal_locations as locs

    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("The file is too large (over 2 MB)")
    if text.startswith("\ufeff"):
        text = text[1:]
    reader = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []
    if not headers:
        raise ValueError("The file is empty")
    keys = {_key(h) for h in headers}
    known = set(COLUMNS) | EXTRA | IGNORED_QUIETLY
    ignored = [h for h in headers if _key(h) not in known]
    certs = {(m.grader, m.serial): m.product for m in s.exec(select(MetalItem)).all() if m.grader and m.serial}
    tags = {m.tag.lower(): m.product for m in s.exec(select(MetalItem)).all() if m.tag}
    location_codes = set(locs.codes(s))
    seen_certs: set = set()
    seen_tags: set = set()
    rows = []
    for n, raw in enumerate(reader, start=2):  # row 1 is the header
        if n - 1 > MAX_ROWS:
            raise ValueError(f"At most {MAX_ROWS} rows at a time")
        if not any((v or "").strip() for v in raw.values() if isinstance(v, str)):
            continue
        out = {"row": n, "status": "new", "reason": None, "data": None, "notes": []}
        try:
            d = _row_to_data(raw)
            m = MetalItem(**{k: v for k, v in d.items()})
            for k, v in ma._clean(d).items():
                setattr(m, k, v)
            if m.market_usd is not None and not m.market_as_of:
                m.market_as_of = ma._today()
            if m.location and m.location not in location_codes:
                raise ValueError(f"Location {m.location} isn't one of your location codes. Add it under Locations "
                                 "first, or leave the column blank.")
            cert = (m.grader, m.serial) if m.grader and m.serial else None
            if cert and cert in certs:
                out.update(status="duplicate", reason=f"{m.grader} {m.serial} is already in the inventory")
            elif cert and cert in seen_certs:
                out.update(status="duplicate", reason=f"{m.grader} {m.serial} appears twice in this file")
            elif not cert and m.tag and m.tag.lower() in tags:
                out.update(status="duplicate", reason=f"Tag {m.tag} is already in the inventory")
            elif not cert and m.tag and m.tag.lower() in seen_tags:
                out.update(status="duplicate", reason=f"Tag {m.tag} appears twice in this file")
            else:
                ma.validate_metal(s, m, old_location=m.location)  # location already checked against the codes
                if not cert and not m.tag:
                    out["notes"].append("No certificate or tag, so a repeat import would add it again")
            w = ma.weight_warning(m.metal, m.weight, m.weight_unit, m.purity)
            if w:
                out["notes"].append(w)
            if cert:
                seen_certs.add(cert)
            if m.tag:
                seen_tags.add(m.tag.lower())
            m.product = (m.product or "").strip() or f"{ma.METALS.get(m.metal, ('Metal',))[0]} {m.form}"
            fine = ma.fine_oz(m)
            out["data"] = {"metal": m.metal, "product": m.product, "form": m.form, "quantity": m.quantity,
                           "weight": m.weight, "weight_unit": m.weight_unit, "purity": m.purity,
                           "fine_oz": round(fine, 6), "issue": m.issue, "grader": m.grader, "grade": m.grade,
                           "serial": m.serial, "tag": m.tag, "cost_usd": m.cost_usd, "ref_invoice": m.ref_invoice,
                           "ref_line": m.ref_line, "ref_label": m.ref_label, "ref_price_usd": m.ref_price_usd,
                           "ref_match": m.ref_match, "market_usd": m.market_usd, "location": m.location}
            out["_item"] = m
        except ValueError as exc:
            out.update(status="invalid", reason=str(exc))
        rows.append(out)
    new = [r for r in rows if r["status"] == "new"]
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("new", "duplicate", "invalid")}
    return {
        "rows": rows,
        "counts": counts,
        "new_pieces": sum(r["data"]["quantity"] for r in new),
        "new_fine_oz": round(sum(r["data"]["fine_oz"] for r in new), 6),
        "without_cost": sum(1 for r in new if r["data"]["cost_usd"] is None),
        "ignored_columns": ignored,
        "columns": sorted(keys),
    }


def public(p: dict) -> dict:
    """The preview without the unsaved model objects."""
    return {**p, "rows": [{k: v for k, v in r.items() if k != "_item"} for r in p["rows"]]}


def commit(s: Session, text: str) -> dict:
    """Add the rows the preview calls new, all together or none."""
    p = preview(s, text)
    added = 0
    for r in p["rows"]:
        if r["status"] == "new":
            s.add(r["_item"])
            added += 1
    s.commit()
    return {"added": added, "counts": p["counts"], "new_fine_oz": p["new_fine_oz"]}
