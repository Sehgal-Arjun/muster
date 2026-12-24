"""Facts: found, checked, agreed and written out."""

from __future__ import annotations

import json
import sqlite3

import pytest

from muster import factpages, factread, facts
from muster.connectors.files import FileConnector
from muster.extraction import ModelUnavailable

OWNER = ["Sam Rivera"]
PASSPORT = "PASSPORT Canada\nName: RIVERA, SAM\nDate of issue 12 APR / AVR 23\nDate of expiry 12 APR / AVR 2033"


@pytest.fixture
def add(conn):
    def _add(title, text, *, source="file", category=None, sent=False):
        n = conn.execute("SELECT count(*) + 1 FROM docs").fetchone()[0]
        conn.execute(
            "INSERT INTO docs (id, source, source_uid, origin, content_hash, title, doc_date,"
            " date_source, ingested_at, category, sender_name, meta_json)"
            " VALUES (?, ?, ?, 'captured', ?, ?, '2026-05-01T00:00:00+00:00', 'mtime', 'x', ?, ?, ?)",
            (n, source, f"/docs/{title}" if source == "file" else f"m{n}", f"h{n}", title,
             category, "Sam Rivera" if sent else None,
             json.dumps({"labels": ["SENT"]} if sent else {})),
        )
        conn.execute(
            "INSERT INTO chunks (doc_id, ord, text, text_hash, title) VALUES (?, 0, ?, ?, ?)",
            (n, text, f"t{n}", title),
        )
        return n
    return _add


def record(*items, kind="passport", holder="RIVERA, SAM", status="actual") -> str:
    return json.dumps({"records": [{
        "kind": kind, "holder": holder, "status": status,
        "facts": [dict(zip(("field", "value", "quote"), i, strict=True)) for i in items],
    }]})


GOOD = record(("country", "Canada", "PASSPORT Canada"),
              ("issued", "2023-04-12", "Date of issue 12 APR / AVR 23"),
              ("expires", "2033-04-12", "Date of expiry 12 APR / AVR 2033"))


def put(conn, value, *, field="expires", kind="passport", subject="canada", sure=True, h="h1"):
    return facts.record(conn, (kind, subject, field), value, doc_id=None, content_hash=h,
                        title="p.pdf", quote="q", sure=sure)


def states(conn) -> dict[str, str]:
    return {f.value: f.state for f in facts.all_facts(conn)}


# --- the store -------------------------------------------------------------


def test_a_second_value_is_a_question_and_the_first_stays_until_it_is_answered(conn) -> None:
    put(conn, "2025-01-01")
    new = put(conn, "2035-01-01", h="h2")
    assert states(conn) == {"2025-01-01": "accepted", "2035-01-01": "waiting"}
    facts.decide(conn, [new], "accepted", by="owner")
    assert states(conn) == {"2025-01-01": "replaced", "2035-01-01": "accepted"}


def test_an_old_document_does_not_bring_back_what_was_replaced(conn) -> None:
    put(conn, "2025-01-01")
    facts.decide(conn, [put(conn, "2035-01-01", h="h2")], "accepted", by="owner")
    put(conn, "2025-01-01", h="h3")
    assert states(conn) == {"2025-01-01": "replaced", "2035-01-01": "accepted"}


def test_another_spelling_is_not_another_value(conn) -> None:
    put(conn, "Acme, Inc.", field="sponsor", kind="programme", subject="acme")
    put(conn, "ACME INC", field="sponsor", kind="programme", subject="acme", h="h2")
    (fact,) = facts.all_facts(conn)
    assert (fact.value, fact.state, len(fact.sources)) == ("Acme, Inc.", "accepted", 2)


def test_what_was_rejected_is_not_asked_again(conn) -> None:
    fact = put(conn, "2025-01-01", sure=False)
    facts.decide(conn, [fact], "rejected", by="owner")
    put(conn, "2025-01-01", h="h2")
    assert states(conn) == {"2025-01-01": "rejected"}
    assert facts.subjects(conn) == []


def test_a_correction_is_the_owners_and_keeps_what_was_read(conn) -> None:
    fact = put(conn, "2025-01-01")
    with pytest.raises(ValueError):
        facts.correct(conn, fact, "next spring")
    facts.correct(conn, fact, "2026-01-01")
    assert states(conn) == {"2025-01-01": "rejected", "2026-01-01": "accepted"}


@pytest.mark.parametrize("sql", [
    "DELETE FROM facts", "UPDATE facts SET value = 'x'",
    "DELETE FROM fact_decisions", "UPDATE fact_decisions SET verdict = 'rejected'",
])
def test_nothing_can_be_erased(conn, sql) -> None:
    put(conn, "2025-01-01")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql)


def test_a_fact_outlives_its_document(conn, add) -> None:
    doc = add("p.pdf", PASSPORT)
    facts.record(conn, ("passport", "canada", "expires"), "2033-04-12", doc_id=doc,
                 content_hash="h1", title="p.pdf", quote="q", sure=True)
    conn.execute("DELETE FROM docs WHERE id = ?", (doc,))
    (fact,) = facts.all_facts(conn)
    assert (fact.sources[0].doc_id, fact.sources[0].title) == (None, "p.pdf")


# --- checking what the model said -------------------------------------------


@pytest.mark.parametrize(("text", "sure", "maybe"), [
    ("12 APR / AVR 23", {"2023-04-12"}, set()),
    ("April 30th, 2027", {"2027-04-30"}, set()),
    ("the 1st of May 2026", {"2026-05-01"}, set()),
    ("2027-01-31", {"2027-01-31"}, set()),
    ("03/04/2027", set(), {"2027-03-04", "2027-04-03"}),
    ("25/12/2027", {"2027-12-25"}, set()),
    ("ab 01.10.2026", {"2026-10-01"}, set()),
    ("fall 2023", set(), set()),
])
def test_dates_are_read_without_the_models_help(text, sure, maybe) -> None:
    assert factread.dates_in(text) == (sure, maybe)


def test_what_a_document_says_plainly_is_sure() -> None:
    found = factread.check(GOOD, PASSPORT, ["passport"], OWNER)
    assert {f.field: f.value for f in found} == {
        "country": "Canada", "issued": "2023-04-12", "expires": "2033-04-12"}
    assert all(f.sure and f.subject == "canada" for f in found)


@pytest.mark.parametrize("answer", [
    record(("expires", "2035-04-12", "valid until 12 April 2035")),          # not in it
    record(("expires", "2034-04-12", "Date of expiry 12 APR / AVR 2033")),   # not that date
    record(("country", "Canada", "PASSPORT Canada")),                        # and nothing else
    record(("expires", "2033-04-12", "Date of expiry 12 APR / AVR 2033"), holder="Ana Rivera"),
    record(("expires", "2033-04-12", "Date of expiry 12 APR / AVR 2033"), status="example"),
    record(("expires", "2033-04-12", "Date of expiry 12 APR / AVR 2033"), kind="visa"),
])
def test_what_cannot_be_shown_is_dropped(answer) -> None:
    assert factread.check(answer, PASSPORT, ["passport"], OWNER) == []


@pytest.mark.parametrize("holder", [None, "Sam", "Mr Rivera"])
def test_a_holder_who_may_be_somebody_else_is_a_question(holder) -> None:
    found = factread.check(
        record(("expires", "2033-04-12", "Date of expiry 12 APR / AVR 2033"), holder=holder),
        PASSPORT, ["passport"], OWNER)
    assert [f.sure for f in found] == [False]


def test_a_value_on_the_page_under_a_made_up_quote_is_a_question() -> None:
    """Forms put the label in one column and the date in another."""
    text = "Sam Rivera\nStart   End   Rent\n01.10.2026   31.03.2027   467,70 EUR"
    found = factread.check(
        record(("starts", "2026-10-01", "starts 01.10.2026"), ("ends", "2027-04-30", "End 30.04.2027"),
               ("rent", "467.70 EUR", "Rent: 467.70 EUR"), kind="home", holder="Sam Rivera"),
        text, ["home"], OWNER)
    assert {f.field: f.value for f in found} == {"starts": "2026-10-01", "rent": "467.70 EUR"}
    assert not any(f.sure for f in found)
    found = factread.check(
        record(("expires", "2033-04-12", "valid until 12 April 2033")), PASSPORT, ["passport"], OWNER)
    assert [f.sure for f in found] == [False]


def test_a_document_about_two_things_settles_neither() -> None:
    """The dates on a visa page were read as the passport's as well."""
    both = json.loads(GOOD)
    both["records"].append({**both["records"][0], "kind": "visa"})
    found = factread.check(json.dumps(both), PASSPORT, ["passport", "visa"], OWNER)
    assert {f.kind for f in found if f.field == "expires"} == {"visa"}
    assert {f.kind for f in found if f.field == "country"} >= {"passport"}
    assert not any(f.sure for f in found)


def test_two_offers_that_name_nobody_stay_apart(owned, add) -> None:
    for n, day in enumerate(("4", "5")):
        add(f"offer letter {n}.pdf", f"offer letter for Sam Rivera, starting May {day}, 2026")
    factread.read_pending(owned, ask=lambda prompt, _m: record(
        *(("starts", f"2026-05-0{d}", f"starting May {d}, 2026") for d in "45" if f"May {d}" in prompt),
        kind="job", holder="Sam Rivera"))
    assert {s.name for s in facts.subjects(owned)} == {
        "Job — offer letter 0.pdf", "Job — offer letter 1.pdf"}


def test_an_offer_is_never_taken_as_a_job() -> None:
    text = "Dear Sam Rivera, Northwind offers you a job starting May 4, 2026"
    found = factread.check(
        record(("employer", "Northwind", "Northwind offers you a job"),
               ("starts", "2026-05-04", "starting May 4, 2026"), kind="job", holder="Sam Rivera"),
        text, ["job"], OWNER)
    assert found and not any(f.sure for f in found)


# --- reading ----------------------------------------------------------------


@pytest.fixture
def owned(conn, add):
    for _ in range(3):
        add("Hello", "hello", source="gmail", sent=True)
    return conn


def test_reading_happens_once_and_only_where_it_could_matter(owned, add) -> None:
    add("passport.pdf", PASSPORT)
    add("travel tips.pdf", "Keep your passport safe")                    # nobody, no date
    add("Sale", PASSPORT, source="gmail", category="promotions")
    asked = []

    def ask(prompt, _model):
        asked.append(prompt)
        return GOOD

    assert factread.read_pending(owned, ask=ask) == (1, 3)
    assert factread.read_pending(owned, ask=ask) == (0, 0)
    assert len(asked) == 1
    assert {f.state for f in facts.all_facts(owned)} == {"accepted"}


def test_a_model_that_is_not_running_leaves_the_document_for_later(owned, add) -> None:
    add("passport.pdf", PASSPORT)

    def ask(*_):
        raise ModelUnavailable("off")

    with pytest.raises(ModelUnavailable):
        factread.read_pending(owned, ask=ask)
    assert len(factread.candidates(owned)) == 1


def test_an_unreadable_answer_does_not_end_the_pass(owned, add) -> None:
    add("passport.pdf", PASSPORT)
    assert factread.read_pending(owned, ask=lambda *_: "not json") == (1, 0)
    assert factread.candidates(owned) == []


def test_muster_does_not_read_its_own_pages(owned, add, tmp_path) -> None:
    from pathlib import Path

    add("passport.pdf", PASSPORT)
    assert factread.candidates(owned, exclude=Path("/docs")) == []


# --- pages -------------------------------------------------------------------


def page(folder):
    return next(p for p in folder.rglob("*.md") if p.name != "Facts.md")


def test_pages_are_written_once_agreed_and_only_when_changed(conn, tmp_path) -> None:
    put(conn, "2033-04-12", sure=False)
    assert factpages.write_all(conn, tmp_path / "f") == 0
    facts.decide(conn, [1], "accepted", by="owner")
    assert factpages.write_all(conn, tmp_path / "f") == 2
    assert factpages.write_all(conn, tmp_path / "f") == 0
    assert "**Expires:** 2033-04-12 — p.pdf" in page(tmp_path / "f").read_text()


def test_a_page_keeps_its_notes_its_name_and_its_place(conn, tmp_path) -> None:
    put(conn, "2025-01-01")
    factpages.write_all(conn, tmp_path)
    moved = tmp_path / "Mine" / "travel doc.md"
    moved.parent.mkdir()
    old = page(tmp_path)
    moved.write_text(old.read_text() + "In the blue folder.\n")
    old.unlink()
    facts.decide(conn, [put(conn, "2035-01-01", h="h2")], "accepted", by="owner")
    factpages.write_all(conn, tmp_path)
    text = moved.read_text()
    assert "In the blue folder." in text and "2035-01-01" in text
    assert text.index("**Before**") < text.index("2025-01-01")
    assert not old.exists()
    assert "[[Mine/travel doc|" in (tmp_path / "Facts.md").read_text()


def test_an_edit_in_the_wrong_part_is_moved_and_not_lost(conn, tmp_path) -> None:
    put(conn, "2025-01-01")
    factpages.write_all(conn, tmp_path)
    path = page(tmp_path)
    path.write_text(path.read_text().replace("2025-01-01", "2029-09-09"))
    factpages.write_all(conn, tmp_path)
    block, _, rest = path.read_text().partition("%% end muster %%")
    assert "2025-01-01" in block and "2029-09-09" in rest


def test_a_file_already_there_is_not_written_over(conn, tmp_path) -> None:
    put(conn, "2025-01-01")
    (tmp_path / "Facts.md").write_text("my own page")
    factpages.write_all(conn, tmp_path)
    assert (tmp_path / "Facts.md").read_text() == "my own page"


def test_only_a_page_with_notes_is_searchable(conn, tmp_path) -> None:
    put(conn, "2025-01-01")
    factpages.write_all(conn, tmp_path)
    walk = FileConnector((str(tmp_path),), facts_folder=tmp_path)
    assert list(walk.walk()) == []
    path = page(tmp_path)
    path.write_text(path.read_text() + "In the blue folder.\n")
    assert [r.path for r in walk.walk()] == [path]
