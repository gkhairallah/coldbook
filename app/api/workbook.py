"""The Excel workbook of the Accounts page (/api/book/workbook/..., /api/book/imports): the template, the export,
a one-time import with its undo, and the linked workbook. The rules are in app/services/workbook.py.

A file is uploaded as the raw request body (Content-Type application/octet-stream), its name in the `name` query
parameter: no form parsing, so no extra library. Demo mode allows the two downloads and the preview (which writes
nothing) and blocks the rest, like every other write under /api/book/ (app/demo.py).
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.db import get_session
from app.models import ImportBatch
from app.services import workbook

router = APIRouter(prefix="/api/book")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FILE = Body(b"", media_type="application/octet-stream", description="The .xlsx or .csv file itself")


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except workbook.WorkbookError as e:  # the message is written for the person
        raise HTTPException(400, str(e)) from None


def _download(data: bytes, name: str) -> Response:
    return Response(data, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                     "Cache-Control": "no-store"})


@router.get("/workbook/template")
def template():
    """An empty Coldbook workbook, made on the spot."""
    return _download(workbook.template_bytes(), "Coldbook-template.xlsx")


@router.get("/workbook/export")
def export(s: Session = Depends(get_session)):
    """Everything on the Accounts page as a workbook in the same format."""
    return _download(workbook.export_bytes(s), f"Coldbook-accounts-{datetime.now():%Y-%m-%d}.xlsx")


@router.post("/workbook/preview")
def preview(data: bytes = FILE, name: str = "workbook.xlsx", s: Session = Depends(get_session)):
    """What importing the file would do: counts per sheet and a list of problems. Writes nothing."""
    return _run(workbook.preview, s, data, name)


@router.post("/workbook/import")
def import_once(data: bytes = FILE, name: str = "workbook.xlsx", s: Session = Depends(get_session)):
    return _run(workbook.import_file, s, data, name)


@router.get("/imports")
def list_imports(s: Session = Depends(get_session)):
    return {"imports": workbook.batches(s)}


@router.post("/imports/{bid}/undo")
def undo_import(bid: int, s: Session = Depends(get_session)):
    """Remove what that import added, where it hasn't been changed since."""
    b = s.get(ImportBatch, bid)
    if b is None:
        raise HTTPException(404, "Import not found")
    return _run(workbook.undo, s, b)


class PathIn(BaseModel):
    path: str = Field(max_length=2000)


@router.get("/workbook/link")
def link_status(s: Session = Depends(get_session)):
    return workbook.link_status(s)


@router.post("/workbook/test")
def test_link(body: PathIn, s: Session = Depends(get_session)):
    """Check a path and say what linking that workbook would do. Writes nothing."""
    return _run(workbook.test_path, s, body.path)


@router.put("/workbook/link")
def set_link(body: PathIn, s: Session = Depends(get_session)):
    return _run(workbook.set_link, s, body.path)


@router.post("/workbook/sync")
def sync_now(s: Session = Depends(get_session)):
    """Read the linked workbook again, now."""
    out = workbook.sync_linked(s, force=True)
    if out is None:
        raise HTTPException(400, "No workbook is linked.")
    if not out.get("ok"):
        raise HTTPException(409, out["error"])
    return {"report": out, "status": workbook.link_status(s)}


@router.delete("/workbook/link")
def unlink(rows: str = "keep", s: Session = Depends(get_session)):
    """rows=keep: what came from the workbook stays, and is yours to change. rows=remove: it is taken out."""
    return _run(workbook.unlink, s, rows)
