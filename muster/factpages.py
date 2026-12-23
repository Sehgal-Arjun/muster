"""The facts as pages to read in Obsidian, or in anything that opens Markdown.

One page per passport, lease or job, and an index. Each has a part Muster writes
and a part it never touches. The database is what is true; a page is a copy of it,
so a value is corrected in Muster and appears here.

A page may be renamed, moved about inside the folder, tagged and written on. It is
found again by the `muster:` line at its top, not by its name.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

from muster.facts import KINDS, Fact, Source, Subject, subjects

INDEX = "Facts"
_BLOCK = re.compile(r"%% muster ([0-9a-f]{8})[^\n]*%%\n(.*?)\n%% end muster %%", re.S)
_IDENTITY = re.compile(r"^muster: *(\S+) *$", re.M)
NOTES = "## My notes"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def _block(body: str) -> str:
    return (
        f"%% muster {_digest(body)} · Muster rewrites this part. Correct it in Muster. %%\n"
        f"{body}\n%% end muster %%"
    )


def _text(value: str) -> str:
    """Words from a document, shown as words: no links, no markup, one line."""
    return re.sub(r"([\\`*_\[\]<>#|%])", r"\\\1", " ".join(value.split()))


def _link(conn: sqlite3.Connection, source: Source) -> str:
    title = _text(source.title or "untitled")
    row = conn.execute(
        "SELECT source, coalesce(json_extract(meta_json, '$.path'), source_uid) AS source_uid"
        " FROM docs WHERE id = ? AND missing_since IS NULL",
        (source.doc_id,),
    ).fetchone()
    if row is None:
        return title
    if row["source"] == "gmail":
        message = quote(row["source_uid"].split("#")[0])
        return f"[{title}](https://mail.google.com/mail/u/0/#all/{message})"
    return f"[{title}](file://{quote(row['source_uid'])})"


def _said_by(conn: sqlite3.Connection, fact: Fact) -> str:
    if not fact.sources:
        return "you told Muster"
    more = len(fact.sources) - 1
    return _link(conn, fact.sources[0]) + (f" and {more} more" if more else "")


def _label(field: str) -> str:
    return field.capitalize()


def _body(conn: sqlite3.Connection, subject: Subject) -> str:
    lines = [
        f"- **{_label(f.field)}:** {_text(f.value)} — {_said_by(conn, f)}"
        for f in subject.facts if f.state == "accepted"
    ] or ["Nothing current."]
    old = [f for f in subject.facts if f.state == "replaced"]
    if old:
        lines += ["", "**Before**", ""] + [
            f"- {_label(f.field)}: {_text(f.value)} — {_said_by(conn, f)}" for f in old
        ]
    return "\n".join(lines)


def _merge(existing: str | None, identity: str, title: str, body: str) -> str:
    block = _block(body)
    if existing is None:
        return f"---\nmuster: {identity}\n---\n# {title}\n\n{block}\n\n{NOTES}\n\n"
    match = _BLOCK.search(existing)
    if match is None:
        # The markers were deleted. What is left is the owner's.
        return existing.rstrip("\n") + f"\n\n{block}\n"
    out = existing[: match.start()] + block + existing[match.end() :]
    if _digest(match[2]) != match[1]:
        # Written on in the wrong place. Moved, not lost.
        kept = "\n".join(line for line in match[2].splitlines() if line.strip())
        out = out.rstrip("\n") + (
            f"\n\n**Edited in the part Muster writes, so not saved as facts:**\n\n{kept}\n"
        )
    return out


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.partial")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def _pages(folder: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in sorted(folder.rglob("*.md")):
        match = _IDENTITY.search(path.read_text(encoding="utf-8", errors="replace")[:2000])
        if match:
            found.setdefault(match[1], path)
    return found


def _filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|#^\[\]]+', " ", name).strip(" .")[:100] or "Untitled"


def write_all(conn: sqlite3.Connection, folder: Path) -> int:
    """Bring every page up to date. Returns how many changed."""
    folder = folder.expanduser()
    existing = _pages(folder) if folder.is_dir() else {}
    changed = 0
    listed: list[tuple[Subject, Path]] = []

    def put(identity: str, path: Path, title: str, body: str) -> Path:
        nonlocal changed
        path = existing.get(identity, path)
        if identity not in existing and path.exists():
            path = path.with_name(f"{path.stem} ({_digest(identity)[:4]}).md")
        before = path.read_text(encoding="utf-8") if path.exists() else None
        after = _merge(before, identity, title, body)
        if after != before:
            _write(path, after)
            changed += 1
        return path

    for subject in subjects(conn):
        identity = f"{subject.kind}/{subject.subject or '-'}"
        if not subject.current and identity not in existing:
            continue        # nothing agreed yet, and so nothing to say
        path = folder / KINDS[subject.kind].group / f"{_filename(subject.name)}.md"
        listed.append((subject, put(identity, path, subject.name, _body(conn, subject))))

    if listed or "index" in existing:
        lines, group = [], None
        for subject, path in listed:
            if KINDS[subject.kind].group != group:
                group = KINDS[subject.kind].group
                lines += [""] * bool(lines) + [f"**{group}**", ""]
            until = f" — until {subject.until}" if subject.until else ""
            target = path.relative_to(folder).with_suffix("").as_posix()
            lines.append(f"- [[{target}|{_filename(subject.name)}]]{until}")
        put("index", folder / f"{INDEX}.md", INDEX, "\n".join(lines) or "Nothing yet.")
    return changed


def has_notes(path: Path) -> bool:
    """Whether the owner has written on a page. Only then is it worth finding."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not _IDENTITY.search(text[:2000]):
        return True         # not one of ours
    rest = _BLOCK.sub("", re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.S))
    rest = re.sub(r"^# .*$", "", rest, count=1, flags=re.M).replace(NOTES, "")
    return bool(rest.strip())

