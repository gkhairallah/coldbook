"""Read Copilot Money accounts from the Copilot Mac app's local data (read-only, no network).

Copilot's official MCP server only lets approved apps sign in, so instead the dashboard reads the
cache the Copilot Mac app keeps on disk. That cache is a Firestore offline database: LevelDB files
whose values are protobuf-encoded Firestore documents. This module has its own small LevelDB,
Snappy and protobuf readers (standard library only) and never writes to Copilot's folder.

    ~/Library/Containers/com.copilot.production/Data/Library/Application Support/firestore/
        __FIRAPP_DEFAULT/<project>/main/*.ldb, *.log

Accounts live at  items/<item id>/accounts/<account id>  (one Plaid "item" per bank login).
This is unofficial: a Copilot app update can change the layout, in which case the sync reports
an error and Settings → Copilot → Details shows what was found (field names only, no values).
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_ROOT = Path.home() / "Library/Containers/com.copilot.production/Data/Library/Application Support/firestore"


class CopilotLocalError(Exception):
    pass


# ---------------------------------------------------------------------------
# Snappy (decompression only)
# ---------------------------------------------------------------------------

try:  # optional C implementation, much faster on a large cache
    import cramjam  # type: ignore

    def snappy_decompress(data: bytes) -> bytes:
        return bytes(cramjam.snappy.decompress_raw(data))
except Exception:  # pragma: no cover - exercised when cramjam isn't installed
    cramjam = None

    def snappy_decompress(data: bytes) -> bytes:
        return _snappy_py(data)


def _uvarint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if b < 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _snappy_py(data: bytes) -> bytes:
    n, pos = _uvarint(data, 0)
    out = bytearray()
    end = len(data)
    while pos < end:
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            ln = tag >> 2
            if ln >= 60:
                nb = ln - 59
                ln = int.from_bytes(data[pos:pos + nb], "little")
                pos += nb
            ln += 1
            out += data[pos:pos + ln]
            pos += ln
            continue
        if kind == 1:
            ln = ((tag >> 2) & 7) + 4
            off = ((tag >> 5) << 8) | data[pos]
            pos += 1
        elif kind == 2:
            ln = (tag >> 2) + 1
            off = data[pos] | (data[pos + 1] << 8)
            pos += 2
        else:
            ln = (tag >> 2) + 1
            off = int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
        if off <= 0 or off > len(out):
            raise ValueError("bad snappy offset")
        start = len(out) - off
        if off >= ln:
            out += out[start:start + ln]
        else:
            for i in range(ln):
                out.append(out[start + i])
    if len(out) != n:
        raise ValueError("snappy length mismatch")
    return bytes(out)


# ---------------------------------------------------------------------------
# LevelDB (tables and the write-ahead log), read-only
# ---------------------------------------------------------------------------

TABLE_MAGIC = 0xDB4775248B80FB57


def _block(f, offset: int, size: int) -> bytes:
    f.seek(offset)
    raw = f.read(size + 5)
    data, ctype = raw[:size], raw[size]
    if ctype == 1:
        return snappy_decompress(data)
    if ctype == 0:
        return data
    raise CopilotLocalError(f"Unsupported LevelDB block compression {ctype}")


def _block_entries(block: bytes) -> Iterator[tuple[bytes, bytes]]:
    num_restarts = struct.unpack_from("<I", block, len(block) - 4)[0]
    limit = len(block) - 4 - 4 * num_restarts
    pos, key = 0, b""
    while pos < limit:
        shared, pos = _uvarint(block, pos)
        non_shared, pos = _uvarint(block, pos)
        vlen, pos = _uvarint(block, pos)
        key = key[:shared] + block[pos:pos + non_shared]
        pos += non_shared
        yield key, block[pos:pos + vlen]
        pos += vlen


def _handle(buf: bytes, pos: int = 0) -> tuple[int, int, int]:
    off, pos = _uvarint(buf, pos)
    size, pos = _uvarint(buf, pos)
    return off, size, pos


def read_table(path: Path, want=None) -> Iterator[tuple[bytes, int, int, bytes]]:
    """Yields (user_key, sequence, type, value). `want(user_key)` filters before values are kept."""
    with open(path, "rb") as f:
        f.seek(-48, os.SEEK_END)
        footer = f.read(48)
        if struct.unpack_from("<Q", footer, 40)[0] != TABLE_MAGIC:
            raise CopilotLocalError(f"{path.name} is not a LevelDB table")
        _, _, p = _handle(footer)
        ioff, isize, _ = _handle(footer, p)
        for _, h in _block_entries(_block(f, ioff, isize)):
            boff, bsize, _ = _handle(h)
            for ikey, value in _block_entries(_block(f, boff, bsize)):
                if len(ikey) < 8:
                    continue
                user = ikey[:-8]
                if want is not None and not want(user):
                    continue
                tag = struct.unpack_from("<Q", ikey, len(ikey) - 8)[0]
                yield user, tag >> 8, tag & 0xFF, value


def read_log(path: Path, want=None) -> Iterator[tuple[bytes, int, int, bytes]]:
    data = path.read_bytes()
    records, pending, pos, BLOCK = [], bytearray(), 0, 32768
    while pos + 7 <= len(data):
        left = BLOCK - (pos % BLOCK)
        if left < 7:
            pos += left
            continue
        length = data[pos + 4] | (data[pos + 5] << 8)
        rtype = data[pos + 6]
        payload = data[pos + 7:pos + 7 + length]
        pos += 7 + length
        if rtype == 0 and length == 0:
            pos += BLOCK - (pos % BLOCK) if pos % BLOCK else 0
            continue
        if rtype == 1:
            records.append(bytes(payload))
        elif rtype == 2:
            pending = bytearray(payload)
        elif rtype == 3:
            pending += payload
        elif rtype == 4:
            pending += payload
            records.append(bytes(pending))
            pending = bytearray()
    for rec in records:  # WriteBatch: seq(8) count(4) then entries
        if len(rec) < 12:
            continue
        seq = struct.unpack_from("<Q", rec, 0)[0]
        p = 12
        try:
            while p < len(rec):
                t = rec[p]
                p += 1
                klen, p = _uvarint(rec, p)
                key = rec[p:p + klen]
                p += klen
                val = b""
                if t == 1:
                    vlen, p = _uvarint(rec, p)
                    val = rec[p:p + vlen]
                    p += vlen
                if want is None or want(key):
                    yield key, seq, t, val
                seq += 1
        except (IndexError, ValueError):
            continue


def read_db(folder: Path, want=None) -> dict[bytes, bytes]:
    """Latest live value for every key (highest sequence wins, deletions removed)."""
    latest: dict[bytes, tuple[int, int, bytes]] = {}
    files = sorted(folder.glob("*.ldb")) + sorted(folder.glob("*.log"))
    for path in files:
        reader = read_table if path.suffix == ".ldb" else read_log
        try:
            for key, seq, typ, value in reader(path, want):
                cur = latest.get(key)
                if cur is None or seq > cur[0]:
                    latest[key] = (seq, typ, value)
        except (OSError, CopilotLocalError, ValueError, IndexError, struct.error):
            continue  # a file being rewritten by the Copilot app right now; the rest still counts
    return {k: v for k, (_, t, v) in latest.items() if t == 1}


# ---------------------------------------------------------------------------
# Protobuf (schema-less) and Firestore documents
# ---------------------------------------------------------------------------


def pb_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    out, pos, n = [], 0, len(buf)
    while pos < n:
        key, pos = _uvarint(buf, pos)
        fno, wt = key >> 3, key & 7
        if wt == 0:
            v, pos = _uvarint(buf, pos)
        elif wt == 1:
            v = buf[pos:pos + 8]
            pos += 8
        elif wt == 2:
            ln, pos = _uvarint(buf, pos)
            v = buf[pos:pos + ln]
            pos += ln
        elif wt == 5:
            v = buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError("unsupported wire type")
        if pos > n:
            raise ValueError("truncated")
        out.append((fno, wt, v))
    return out


def _timestamp(buf: bytes) -> datetime | None:
    secs = nanos = 0
    for f, _, v in pb_fields(buf):
        if f == 1:
            secs = v
        elif f == 2:
            nanos = v
    return datetime.fromtimestamp(secs + nanos / 1e9, tz=timezone.utc) if secs else None


def fs_value(buf: bytes) -> Any:
    """google.firestore.v1.Value -> Python."""
    for f, wt, v in pb_fields(buf):
        if f == 11:
            return None
        if f == 1:
            return bool(v)
        if f == 2:
            return v - (1 << 64) if v >= 1 << 63 else v
        if f == 3:
            return struct.unpack("<d", v)[0]
        if f == 10:
            return _timestamp(v)
        if f in (17, 5):
            return v.decode("utf-8", "replace")
        if f == 18:
            return v
        if f == 6:
            return fs_map(v)
        if f == 9:
            return [fs_value(x) for g, _, x in pb_fields(v) if g == 1]
        if f == 8:
            return None  # geo point, not used
    return None


def fs_map(buf: bytes) -> dict:
    out = {}
    for f, _, entry in pb_fields(buf):
        if f != 1:
            continue
        k, val = None, None
        for g, _, x in pb_fields(entry):
            if g == 1:
                k = x.decode("utf-8", "replace")
            elif g == 2:
                val = fs_value(x)
        if k is not None:
            out[k] = val
    return out


@dataclass
class FsDoc:
    path: str  # e.g. items/<item>/accounts/<id>
    fields: dict
    update_time: datetime | None


def fs_document(buf: bytes) -> FsDoc | None:
    """google.firestore.v1.Document: name=1, fields=2 (map entries), update_time=4."""
    name, fields, updated = None, {}, None
    for f, wt, v in pb_fields(buf):
        if f == 1 and wt == 2:
            name = v.decode("utf-8", "replace")
        elif f == 2 and wt == 2:
            k, val = None, None
            for g, _, x in pb_fields(v):
                if g == 1:
                    k = x.decode("utf-8", "replace")
                elif g == 2:
                    val = fs_value(x)
            if k is not None:
                fields[k] = val
        elif f == 4 and wt == 2:
            updated = _timestamp(v)
    if not name or "/documents/" not in name:
        return None
    return FsDoc(name.split("/documents/", 1)[1], fields, updated)


def maybe_document(buf: bytes) -> FsDoc | None:
    """firestore.client.MaybeDocument (document = field 2), or a bare Document."""
    try:
        for f, wt, v in pb_fields(buf):
            if f == 2 and wt == 2:
                d = fs_document(v)
                if d:
                    return d
        return fs_document(buf)
    except (ValueError, IndexError, struct.error, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _subdirs(path: Path | str) -> list[str]:
    with os.scandir(path) as it:
        return [e.path for e in it if e.is_dir()]


def find_db(root: Path | None = None) -> Path:
    root = Path(root or DEFAULT_ROOT)
    if not root.exists():
        raise CopilotLocalError("The Copilot Money Mac app's data wasn't found. Is Copilot installed and signed in?")
    # os.scandir, not Path.glob: glob hides a "permission denied" and returns nothing, so a macOS privacy
    # block (no Full Disk Access) would look like a missing database. Here it raises PermissionError.
    candidates = [Path(main) for app in _subdirs(root) for project in _subdirs(app)
                  if (main := os.path.join(project, "main")) in _subdirs(project)
                  and any(n.endswith(".ldb") for n in os.listdir(main))]
    if not candidates:
        raise CopilotLocalError("Copilot's local database wasn't found (open the Copilot app once)")
    return max(candidates, key=lambda p: max(f.stat().st_mtime for f in p.glob("*")))


def collection_docs(folder: Path, collection: str) -> list[FsDoc]:
    """Latest version of every document whose path's last collection is `collection`."""
    marker = collection.encode()
    docs: dict[str, FsDoc] = {}
    for value in read_db(folder, want=lambda k: marker in k).values():
        d = maybe_document(value)
        if d is None:
            continue
        parts = d.path.split("/")
        if len(parts) >= 2 and parts[-2] == collection:
            cur = docs.get(d.path)
            if cur is None or (d.update_time or datetime.min.replace(tzinfo=timezone.utc)) >= (
                    cur.update_time or datetime.min.replace(tzinfo=timezone.utc)):
                docs[d.path] = d
    return list(docs.values())


def read_accounts(root: Path | None = None) -> tuple[list[dict], dict]:
    """Account documents as plain dicts (path ids added), plus a value-free description."""
    folder = find_db(root)
    docs = collection_docs(folder, "accounts")
    items = {d.path.split("/")[-1]: d.fields for d in collection_docs(folder, "items")}
    rows = []
    for d in docs:
        parts = d.path.split("/")
        row = dict(d.fields)
        row.setdefault("id", parts[-1])
        row["_item_id"] = parts[-3] if len(parts) >= 4 else None
        item = items.get(row["_item_id"] or "", {})
        for k in ("institution_name", "institutionName", "name"):
            if isinstance(item.get(k), str) and not row.get("institution_name"):
                row["institution_name"] = item[k]
        row["_updated"] = d.update_time.isoformat() if d.update_time else None
        rows.append(row)
    shape = {"source": "Copilot Mac app (local)", "accounts_found": len(rows), "items_found": len(items),
             "keys": sorted({k for r in rows for k in r})[:80],
             "item_keys": sorted({k for f in items.values() for k in f})[:40]}
    return rows, shape
