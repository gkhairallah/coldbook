"""Source documents for metals invoices (PDF or photo), stored inside the database.

They live in the `metaldoc` table, so a backup or a copy of `crypto.db` carries them. A document belongs to an
invoice (the items' `ref_invoice`), so every piece on that invoice shares it. Only a few safe file types are
accepted, checked by their first bytes, not by the name or the type the browser claims.
"""
from __future__ import annotations

import hashlib
import re

from sqlmodel import Session, select

from app.models import MetalDoc, MetalItem

MAX_BYTES = 20 * 1024 * 1024
MAX_PER_INVOICE = 20
INVOICE_MAX = 80
NAME_MAX = 120

# (mime, extension, test on the first bytes)
TYPES = (
    ("application/pdf", "pdf", lambda b: b.startswith(b"%PDF-")),
    ("image/jpeg", "jpg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ("image/png", "png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ("image/webp", "webp", lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP"),
    ("image/heic", "heic", lambda b: b[4:8] == b"ftyp" and b[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc")),
)


def sniff(data: bytes) -> tuple[str, str] | None:
    for mime, ext, test in TYPES:
        if test(data):
            return mime, ext
    return None


def _clean_name(name: str | None, ext: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\\"]+", " ", name or "").strip()[:NAME_MAX].strip()
    if not name:
        name = "document"
    if not name.lower().endswith("." + ext) and not (ext == "jpg" and name.lower().endswith(".jpeg")):
        name = f"{name}.{ext}"
    return name


def _public(d: MetalDoc) -> dict:
    return {"id": d.id, "invoice": d.invoice, "filename": d.filename, "mime": d.mime, "size": d.size,
            "note": d.note, "added_at": d.added_at.isoformat() if d.added_at else None}


def listing(s: Session, invoice: str | None = None) -> list[dict]:
    """Documents without their contents."""
    cols = (MetalDoc.id, MetalDoc.invoice, MetalDoc.filename, MetalDoc.mime, MetalDoc.size, MetalDoc.note,
            MetalDoc.added_at)
    q = select(*cols).order_by(MetalDoc.invoice, MetalDoc.added_at, MetalDoc.id)
    if invoice is not None:
        q = q.where(MetalDoc.invoice == invoice)
    out = []
    for r in s.exec(q).all():
        out.append({"id": r[0], "invoice": r[1], "filename": r[2], "mime": r[3], "size": r[4], "note": r[5],
                    "added_at": r[6].isoformat() if r[6] else None})
    return out


def by_invoice(s: Session) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for d in listing(s):
        out.setdefault(d["invoice"], []).append(d)
    return out


def add(s: Session, invoice: str, filename: str | None, data: bytes, note: str | None = None) -> dict:
    invoice = (invoice or "").strip()
    if not invoice or len(invoice) > INVOICE_MAX:
        raise ValueError("Pick the invoice this document belongs to")
    if not s.exec(select(MetalItem.id).where(MetalItem.ref_invoice == invoice)).first():
        raise ValueError("No item points to that invoice. Set it under an item's Invoice section first.")
    if not data:
        raise ValueError("The file is empty")
    if len(data) > MAX_BYTES:
        raise ValueError(f"Files up to {MAX_BYTES // (1024 * 1024)} MB")
    kind = sniff(data)
    if not kind:
        raise ValueError("Attach a PDF or a photo (JPEG, PNG, WebP or HEIC)")
    digest = hashlib.sha256(data).hexdigest()
    same = s.exec(select(MetalDoc.id).where(MetalDoc.invoice == invoice, MetalDoc.sha256 == digest)).first()
    if same:
        raise ValueError("This file is already attached to that invoice")
    if len(listing(s, invoice)) >= MAX_PER_INVOICE:
        raise ValueError(f"Up to {MAX_PER_INVOICE} documents per invoice")
    d = MetalDoc(invoice=invoice, filename=_clean_name(filename, kind[1]), mime=kind[0], size=len(data),
                 sha256=digest, data=data, note=((note or "").strip()[:200] or None))
    s.add(d)
    s.commit()
    s.refresh(d)
    return _public(d)


def get(s: Session, doc_id: int) -> MetalDoc:
    d = s.get(MetalDoc, doc_id)
    if not d:
        raise LookupError("No such document")
    return d


def delete(s: Session, doc_id: int) -> None:
    d = get(s, doc_id)
    s.delete(d)
    s.commit()


def rename_invoice(s: Session, old: str | None, new: str | None) -> None:
    """Documents follow an invoice name changed on every item that pointed to it."""
    if not old or not new or old == new:
        return
    if s.exec(select(MetalItem.id).where(MetalItem.ref_invoice == old)).first():
        return  # some items still use the old name: leave the documents there
    for d in s.exec(select(MetalDoc).where(MetalDoc.invoice == old)).all():
        d.invoice = new
        s.add(d)
