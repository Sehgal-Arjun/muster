"""Folders and files that matter more than their text can say.

Ten copies of a passport are ten equally good matches for "passport". Which one
is the real one is something only its owner knows, and they have usually already
said so by keeping it in a particular folder. This is where that is written down.

It affects order, never membership: a prioritised file still has to match.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path


def normalise(path: str) -> str:
    """Absolute and without a trailing slash, the way the index stores paths."""
    return os.path.abspath(Path(path).expanduser())


def all_paths(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT path FROM priorities ORDER BY path")]


def add(conn: sqlite3.Connection, path: str) -> bool:
    """Put a path first. True if it was not already."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO priorities (path, added_at) VALUES (?, ?)",
        (normalise(path), datetime.now(UTC).isoformat(timespec="seconds")),
    )
    conn.commit()
    return cursor.rowcount > 0


def remove(conn: sqlite3.Connection, path: str) -> bool:
    cursor = conn.execute("DELETE FROM priorities WHERE path = ?", (normalise(path),))
    conn.commit()
    return cursor.rowcount > 0


def covering(path: str | None, paths: list[str]) -> str | None:
    """The priority that covers ``path``: itself, or a folder above it."""
    if not path:
        return None
    return next((p for p in paths if path == p or path.startswith(p + os.sep)), None)


def file_paths(conn: sqlite3.Connection, doc_ids: list[int]) -> dict[int, str]:
    """Where each of these documents is on disk. Mail is not, so it is absent."""
    if not doc_ids:
        return {}
    marks = ",".join("?" * len(doc_ids))
    return {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT id, coalesce(json_extract(meta_json, '$.path'), source_uid)"
            f" FROM docs WHERE source = 'file' AND id IN ({marks})",
            doc_ids,
        )
    }
