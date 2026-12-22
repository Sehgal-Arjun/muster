"""The only code in Muster that writes to somebody's files."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from muster import placing
from muster.connectors.files import FileConnector
from muster.fileingest import ingest_file
from muster.placing import MoveRefused
from muster.search import search


@pytest.fixture
def places(conn, tmp_path: Path):
    inbox, docs = tmp_path / "inbox", tmp_path / "docs"
    inbox.mkdir()
    docs.mkdir()
    (inbox / "scan.txt").write_text("nothing about what this is")

    def index() -> None:
        for record in FileConnector((str(tmp_path),)).walk():
            ingest_file(conn, record)

    index()
    return inbox / "scan.txt", docs, index


def test_a_renamed_file_is_found_by_its_new_name_and_undone(conn, places) -> None:
    source, docs, _ = places
    placing.move(conn, source, docs, "passport")
    assert [h.title for h in search(conn, "passport", min_score=0)] == ["passport.txt"]

    move_id = conn.execute("SELECT id FROM file_moves").fetchone()[0]
    placing.undo(conn, move_id)
    assert source.exists() and not search(conn, "passport", min_score=0)


def test_a_record_that_cannot_be_written_moves_nothing(conn, places, monkeypatch) -> None:
    source, docs, _ = places

    def fails(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(placing, "_repoint", fails)
    with pytest.raises(sqlite3.OperationalError):
        placing.move(conn, source, docs)
    assert source.exists() and not list(docs.iterdir())


def test_a_remembered_file_at_the_destination_is_not_in_the_way(conn, places) -> None:
    source, docs, index = places
    (docs / "scan.txt").write_text("an older one")
    index()
    (docs / "scan.txt").unlink()
    placing.move(conn, source, docs)
    assert conn.execute("SELECT count(*) FROM docs").fetchone()[0] == 1


@pytest.mark.parametrize("links", [True, False])
def test_a_file_that_arrives_at_the_last_moment_is_not_replaced(
    conn, places, monkeypatch, links
) -> None:
    source, docs, _ = places
    record = placing._repoint

    def arrives(*args):
        (docs / "scan.txt").write_text("somebody else's")
        return record(*args)

    if not links:
        def unsupported(*args, **kwargs):
            raise OSError("no links here")
        monkeypatch.setattr(placing.os, "link", unsupported)
    monkeypatch.setattr(placing, "_repoint", arrives)
    with pytest.raises(MoveRefused):
        placing.move(conn, source, docs)
    assert source.exists()
    assert (docs / "scan.txt").read_text() == "somebody else's"
    assert conn.execute("SELECT count(*) FROM file_moves").fetchone()[0] == 0


def test_a_move_to_a_disk_without_links_still_moves(conn, places, monkeypatch) -> None:
    source, docs, _ = places

    def unsupported(*args, **kwargs):
        raise OSError("no links here")

    monkeypatch.setattr(placing.os, "link", unsupported)
    placing.move(conn, source, docs)
    assert not source.exists()
    assert (docs / "scan.txt").read_text() == "nothing about what this is"


def test_the_folder_a_file_is_in_is_never_suggested(conn, tmp_path, monkeypatch) -> None:
    """The judgement was shown it, could pick it, and it was then offered."""
    from muster import folders, placing

    here, other = tmp_path / "Lease 2026", tmp_path / "Lease 2025"
    for folder in (here, other):
        folder.mkdir()
    (here / "lease.txt").write_text("lease lease lease")
    folders.replace_all(conn, folders.scan((str(tmp_path),), set()))

    def suggest(pick) -> list[str]:
        monkeypatch.setattr(placing, "choose", lambda *a, **k: (str(pick), "because"))
        found = placing.candidates(conn, here / "lease.txt", reason_with="m")
        return [c.folder.path for c in found]

    assert suggest(here) == []
    assert suggest(other) == [str(other)]


def test_a_remembered_name_equal_to_the_current_one_is_no_suggestion(conn, tmp_path) -> None:
    from muster import placing

    def ask(_prompt, _model) -> str:
        return '{"name": "lease"}'

    for _ in range(2):      # asked, then remembered
        assert placing.suggest_name(
            conn, path=tmp_path / "lease.txt", text="a lease", model="m", ask=ask
        ) is None
