"""What a file is called, and where its owner keeps it, as evidence.

The case behind all of this: a passport scan, in the folder kept for exactly such
things, that did not appear in a search for "passport" because the scanned text
says the word once and a visa form says it thirty times.
"""

from __future__ import annotations

import pytest

from muster import priorities
from muster.search import hybrid_search, name_search


def _file(conn, path: str, text: str, *, date: str = "2026-01-01", digest: str | None = None):
    title = path.rsplit("/", 1)[-1]
    doc = conn.execute(
        "INSERT INTO docs (source, source_uid, title, content_hash, doc_date, date_source,"
        " ingested_at, meta_json) VALUES ('file', ?, ?, ?, ?, 'mtime', '2026-01-01', ?)",
        (path, title, digest or path, date, f'{{"path": "{path}"}}'),
    ).lastrowid
    conn.execute(
        "INSERT INTO chunks (doc_id, ord, text, title, text_hash) VALUES (?, 0, ?, ?, ?)",
        (doc, text, title, path),
    )
    conn.commit()
    return doc


@pytest.fixture
def archive(conn, monkeypatch):
    """Words alone: the vector arm needs a model, and has nothing to say here."""
    def no_vectors(*_a, **_k):
        return []

    monkeypatch.setattr("muster.search.vector_search", no_vectors)
    monkeypatch.setattr("muster.search._scaled_keyword_floor", lambda *a, **k: 0.0)
    for i in range(30):
        _file(conn, f"/d/forms/form {i}.pdf", "passport number " * 30)
    return conn


def titles(conn, query, **kw):
    return [h.title for h in hybrid_search(conn, query, **kw)]


def test_a_file_called_what_was_typed_beats_one_that_repeats_it(archive) -> None:
    _file(archive, "/d/kept/Sam Passport.jpeg", "P<GBR 0123 passport " + "lorem ipsum " * 40)
    assert titles(archive, "passport")[0] == "Sam Passport.jpeg"
    assert titles(archive, "my passport")[0] == "Sam Passport.jpeg"


def test_every_word_has_to_be_in_the_name(archive) -> None:
    _file(archive, "/d/kept/Sam Passport.jpeg", "passport")
    assert name_search(archive, "passport renewal") == []


def test_names_closest_to_the_query_come_first(archive) -> None:
    _file(archive, "/d/Notes on how to renew a passport.txt", "passport")
    _file(archive, "/d/Passport.pdf", "passport")
    assert [h.title for h in name_search(archive, "passport")][0] == "Passport.pdf"


def test_a_prioritised_folder_wins_among_equals(archive) -> None:
    _file(archive, "/d/Downloads/Passport.pdf", "passport a", date="2026-06-01")
    _file(archive, "/d/Common/Passport.pdf", "passport b", date="2020-01-01")
    before = hybrid_search(archive, "passport")[0]
    assert before.source_uid == "/d/Downloads/Passport.pdf"

    priorities.add(archive, "/d/Common")
    after = hybrid_search(archive, "passport")[0]
    assert after.source_uid == "/d/Common/Passport.pdf"
    assert "priority" in after.arms


def test_a_prioritised_folder_does_not_add_results(archive) -> None:
    _file(archive, "/d/Common/Lease.pdf", "rent and deposit")
    before = set(titles(archive, "passport", limit=50))
    priorities.add(archive, "/d/Common")
    assert set(titles(archive, "passport", limit=50)) == before


def test_the_copy_in_the_chosen_folder_is_the_one_shown(archive) -> None:
    """Identical files are one result, and it should open the one that is kept."""
    _file(archive, "/d/Downloads/Passport.pdf", "passport", digest="same", date="2026-06-01")
    _file(archive, "/d/Common/Passport scan.pdf", "passport", digest="same")
    priorities.add(archive, "/d/Common")
    assert hybrid_search(archive, "passport")[0].source_uid == "/d/Common/Passport scan.pdf"


def test_a_priority_covers_what_is_beneath_it_and_nothing_beside_it() -> None:
    paths = ["/d/Common", "/d/cv.pdf"]
    assert priorities.covering("/d/Common/a/b.pdf", paths) == "/d/Common"
    assert priorities.covering("/d/cv.pdf", paths) == "/d/cv.pdf"
    assert priorities.covering("/d/Common Files/a.pdf", paths) is None
    assert priorities.covering(None, paths) is None


def test_adding_twice_and_removing(conn) -> None:
    assert priorities.add(conn, "/d/Common/") is True
    assert priorities.add(conn, "/d/Common") is False
    assert priorities.all_paths(conn) == ["/d/Common"]
    assert priorities.remove(conn, "/d/Common") is True
    assert priorities.all_paths(conn) == []
