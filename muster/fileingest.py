"""Indexing a file without copying it.

Every other document in this index owns its bytes: the blob store holds an
immutable original and the row points at it. A file on disk already has one, so
here the row points at the path instead and `blob_path` stays null.

Two consequences follow. The document is only as durable as the file — delete it
and the text remains searchable but the original is gone, which is the honest
trade for not keeping a second copy of everything. And identity has to be
carried by the hash, because a path is not stable: moving a file from Downloads
to Documents changes the only name it has.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from muster.chunking import chunk_text
from muster.connectors.files import FileRecord, content_hash, spotlight
from muster.db import transaction
from muster.ingest import _insert_chunks, _now

log = logging.getLogger(__name__)

SOURCE = "file"


@dataclass
class FileResult:
    doc_id: int | None = None
    created: bool = False
    updated: bool = False
    moved: bool = False
    unchanged: bool = False
    chunks: int = 0
    date_source: str = "mtime"
    empty: bool = False  # nothing extractable; recorded but not indexed


def exif_date(path: Path) -> str | None:
    """DateTimeOriginal, for photographs and scans.

    The only date that says when the thing in the image happened, as opposed to
    when the file holding it was written.
    """
    try:
        if path.suffix.lower() in (".heic", ".heif"):
            from muster.extract import photo_taken

            taken = photo_taken(path.read_bytes())
            if not taken:
                return None
            parsed = datetime.strptime(taken.strip(), "%Y:%m:%d %H:%M:%S")
            return parsed.replace(tzinfo=UTC).isoformat()

        from PIL import Image

        with Image.open(path) as image:
            exif = image.getexif()
            if not exif:
                return None
            # 36867 DateTimeOriginal, 36868 DateTimeDigitized, 306 DateTime.
            for tag in (36867, 36868, 306):
                value = exif.get(tag)
                if not value:
                    # DateTimeOriginal usually lives in the Exif sub-IFD.
                    value = (exif.get_ifd(0x8769) or {}).get(tag)
                if value:
                    parsed = datetime.strptime(str(value).strip(), "%Y:%m:%d %H:%M:%S")
                    return parsed.replace(tzinfo=UTC).isoformat()
    except Exception as exc:  # noqa: BLE001 — a missing or odd tag is not an error
        log.debug("no exif date for %s: %s", path, exc)
    return None


def pdf_date(path: Path) -> str | None:
    """The PDF's own /CreationDate, which survives copying as mtime does not."""
    try:
        import pymupdf

        with pymupdf.open(path) as doc:
            raw = (doc.metadata or {}).get("creationDate") or ""
    except Exception as exc:  # noqa: BLE001
        log.debug("no pdf date for %s: %s", path, exc)
        return None

    # D:YYYYMMDDHHmmSSOHH'mm'
    match = re.match(r"D:(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", raw)
    if not match:
        return None
    year, month, day, hour, minute, second = (
        int(part) if part else 0 for part in match.groups()
    )
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC).isoformat()
    except ValueError:
        return None


def resolve_date(record: FileRecord) -> tuple[str, str]:
    """The best date available, and which kind it is.

    mtime is last because it lies constantly: a backup, a sync client or an
    editor rewrites it for reasons that have nothing to do with when the
    document was written.
    """
    name = record.path.name.lower()
    if name.endswith((".jpg", ".jpeg", ".tiff", ".tif", ".heic", ".heif", ".png")):
        found = exif_date(record.path)
        if found:
            return found, "exif"
    if name.endswith(".pdf"):
        found = pdf_date(record.path)
        if found:
            return found, "pdfmeta"
    if record.birthtime:
        return record.birthtime, "birthtime"
    return record.mtime, "mtime"


def name_text(path: Path) -> str:
    """A filename, rendered so it can be searched.

    Separators become spaces because a tokeniser treats "Sam_Reyes_CV.pdf" as
    one word, and nobody types it that way.
    """
    stem = re.sub(r"[_\-]+", " ", path.stem).strip()
    return f"{stem}{path.suffix}" if stem else path.name


def ingest_file(conn, record: FileRecord, *, force: bool = False) -> FileResult:
    """Index one file, or decline to because nothing about it changed."""
    from muster.extract import extract_text

    existing = conn.execute(
        "SELECT id, content_hash, meta_json FROM docs WHERE source = ? AND source_uid = ?",
        (SOURCE, record.source_uid),
    ).fetchone()

    # Indexed, but nothing of it reached the search index. Every "nothing has
    # changed" shortcut below has to be skipped for these, or the document stays
    # broken precisely because it is unchanged.
    needs_repair = bool(existing) and not conn.execute(
        "SELECT EXISTS(SELECT 1 FROM chunks WHERE doc_id = ?)", (existing["id"],)
    ).fetchone()[0]

    if existing and not force and not needs_repair:
        meta = _meta(existing["meta_json"])
        # The cheap check, and the reason a re-walk of Downloads costs seconds:
        # size and mtime together are enough to say nothing happened, without
        # opening the file or hashing a single byte of it.
        if meta.get("size") == record.size and meta.get("mtime") == record.mtime:
            return FileResult(doc_id=existing["id"], unchanged=True)

    digest = content_hash(record.path)

    # A file that moved is the same document under a new name. Recognising that
    # is the whole reason identity is the hash here and not the path.
    if not existing:
        moved = conn.execute(
            "SELECT id, source_uid FROM docs WHERE source = ? AND content_hash = ?",
            (SOURCE, digest),
        ).fetchone()
        if moved and not still_there(Path(moved["source_uid"])):
            with transaction(conn):
                repoint(conn, moved["id"], record.path, _metadata(record, digest))
            return FileResult(doc_id=moved["id"], moved=True)

    if existing and existing["content_hash"] == digest and not needs_repair and not force:
        # Touched but not changed. Record the new mtime so the cheap check above
        # succeeds next time instead of hashing it again on every walk.
        conn.execute(
            "UPDATE docs SET meta_json = ? WHERE id = ?",
            (json.dumps(_metadata(record, digest)), existing["id"]),
        )
        conn.commit()
        return FileResult(doc_id=existing["id"], unchanged=True)

    try:
        data = record.path.read_bytes()
    except OSError as exc:
        log.warning("cannot read %s: %s", record.path, exc)
        return FileResult(empty=True)

    text = extract_text(data, record.mime, record.path.name)
    chunks = chunk_text(text)
    if not chunks:
        # A photograph has no text in it, and that is not a reason to make the
        # file unfindable. Chunks are the only thing that reaches the search
        # index — a document with none has no row in it at all — so the name
        # goes in instead. It is what someone searching for a passport photo
        # actually types.
        chunks = [name_text(record.path)]
    doc_date, date_source = resolve_date(record)
    meta = _metadata(record, digest)

    # All of it or none: a run stopped halfway left the new fingerprint beside
    # half the text, and every later pass saw a file that had not changed.
    with transaction(conn):
        if existing:
            conn.execute(
                "UPDATE docs SET content_hash = ?, mime = ?, title = ?, doc_date = ?,"
                " date_source = ?, meta_json = ?, ingested_at = ? WHERE id = ?",
                (
                    digest, record.mime, record.path.name, doc_date, date_source,
                    json.dumps(meta), _now(), existing["id"],
                ),
            )
            # The triggers keep the FTS index in step with chunks, so replacing them
            # wholesale is enough; touching chunks_fts directly would desynchronise it.
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (existing["id"],))
            doc_id = existing["id"]
            result = FileResult(doc_id=doc_id, updated=True, date_source=date_source)
        else:
            cursor = conn.execute(
                """
                INSERT INTO docs (
                    source, source_uid, origin, content_hash, blob_path, mime, title,
                    doc_date, date_source, counterparty, thread_uid, meta_json,
                    category, sender, sender_name, ingested_at
                ) VALUES (?, ?, 'captured', ?, NULL, ?, ?, ?, ?, NULL, NULL, ?,
                          NULL, NULL, NULL, ?)
                """,
                (
                    SOURCE, record.source_uid, digest, record.mime, record.path.name,
                    doc_date, date_source, json.dumps(meta), _now(),
                ),
            )
            doc_id = int(cursor.lastrowid)
            result = FileResult(doc_id=doc_id, created=True, date_source=date_source)

        result.chunks = _insert_chunks(conn, doc_id, chunks, title=record.path.name)
    result.empty = not text.strip()
    return result


def still_there(path: Path) -> bool:
    """Whether a file exists under exactly this name.

    The disk ignores case and `exists` with it, so renaming lease.txt to
    Lease.txt looked like a second file and left the first in the index.
    """
    try:
        return path.exists() and path.name in os.listdir(path.parent)
    except OSError:
        return path.exists()


def repoint(conn, doc_id: int, path: Path, meta: dict) -> None:
    """Record a file's new path, and its new name everywhere a search looks."""
    before = conn.execute("SELECT title FROM docs WHERE id = ?", (doc_id,)).fetchone()[0]
    conn.execute(
        "UPDATE docs SET source_uid = ?, meta_json = ?, title = ?, missing_since = NULL"
        " WHERE id = ?",
        (str(path), json.dumps(meta), path.name, doc_id),
    )
    conn.execute("UPDATE chunks SET title = ? WHERE doc_id = ?", (path.name, doc_id))
    # A photograph's only text is its name.
    if before:
        conn.execute(
            "UPDATE chunks SET text = ? WHERE doc_id = ? AND text = ?",
            (name_text(path), doc_id, name_text(Path(before))),
        )


def _metadata(record: FileRecord, digest: str) -> dict:
    """What is stored instead of the bytes."""
    meta = {
        "path": record.source_uid,
        "size": record.size,
        "mtime": record.mtime,
        "birthtime": record.birthtime,
        "content_hash": digest,
    }
    meta.update(spotlight(record.path))
    return meta


def _meta(raw: str | None) -> dict:
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
