"""Questions answered above the results, and the screen that settles facts."""

from __future__ import annotations

import json
from datetime import date

import pytest

from muster import answers, facts


def put(conn, value, *, field="expires", kind="passport", subject="canada", sure=True):
    return facts.record(conn, (kind, subject, field), value, doc_id=None, content_hash="h1",
                        title="p.pdf", quote="q", sure=sure)


TODAY = date(2026, 6, 1)


@pytest.fixture
def known(conn):
    put(conn, "Canada", field="country")
    put(conn, "2033-04-12")
    put(conn, "United Kingdom", field="country", subject="united-kingdom")
    put(conn, "2028-02-02", subject="united-kingdom")
    for subject, start, end in (("old", "2023-01-01", "2023-04-30"), ("new", "2026-05-01", "2026-08-31")):
        for field, value in (("employer", subject.title()), ("starts", start), ("ends", end)):
            facts.decide(conn, [put(conn, value, field=field, kind="job", subject=subject)],
                         "accepted", by="owner")
    return conn


@pytest.mark.parametrize(("question", "values"), [
    ("when does my passport expire?", ["2033-04-12", "2028-02-02"]),
    ("passport expiry", ["2033-04-12", "2028-02-02"]),
    ("when does my british passport expire", ["2028-02-02"]),
    ("who is my employer", ["New", "Old"]),
    ("when does my job end", ["2026-08-31", "2023-04-30"]),
])
def test_facts_answer(known, question, values) -> None:
    found = answers.from_facts(known, question, today=TODAY)
    assert [line["value"] for line in found["lines"]] == values


@pytest.mark.parametrize("search", ["passport", "work ends", "lease agreement", "when is dinner"])
def test_a_search_is_not_a_question(known, search) -> None:
    assert answers.from_facts(known, search, today=TODAY) is None


def test_what_is_only_waiting_does_not_answer(conn) -> None:
    put(conn, "2033-04-12", sure=False)
    assert answers.from_facts(conn, "when does my passport expire?", today=TODAY) is None


@pytest.mark.parametrize(("said", "ok"), [
    ({"answer": "4200 EUR a month", "excerpt": 1, "quote": "The rent is 4200 EUR a month"}, True),
    ({"answer": "4300 EUR", "excerpt": 1, "quote": "The rent is 4200 EUR a month"}, False),
    ({"answer": "4200 EUR", "excerpt": 1, "quote": "Rent comes to 4200 EUR"}, False),
    ({"answer": "4200 EUR", "excerpt": 9, "quote": "The rent is 4200 EUR a month"}, False),
    ({"answer": None, "excerpt": None, "quote": None}, False),
    ([], False),
])
def test_an_answer_from_a_document_must_be_in_it(conn, monkeypatch, said, ok) -> None:
    from muster import search

    text = "The rent is 4200 EUR a month, due on the first."
    conn.execute(
        "INSERT INTO docs (id, source, source_uid, origin, content_hash, title, doc_date,"
        " date_source, ingested_at) VALUES (1, 'file', '/w.pdf', 'captured', 'h', 'warehouse.pdf',"
        " '2026-05-01T00:00:00+00:00', 'mtime', 'x')")
    conn.execute(
        "INSERT INTO chunks (doc_id, ord, text, text_hash, title)"
        " VALUES (1, 0, ?, 't', 'warehouse.pdf')", (text,))
    monkeypatch.setattr(search, "_floor", lambda _mode: 0.0)
    found = answers.from_documents(conn, "how much is the warehouse rent", mode="keyword",
                                   ask=lambda *_: json.dumps(said))
    assert bool(found) is ok


# --- over the wire --------------------------------------------------------------


def test_deciding_and_asking_over_http(cfg, conn) -> None:
    from fastapi.testclient import TestClient

    from muster.api import create_app

    put(conn, "2033-04-12", sure=False)
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1")
    assert client.get("/facts").json()["waiting"] == 1
    assert client.get("/answer", params={"q": "when does my passport expire?"}).json() == {
        "query": "when does my passport expire?", "answer": None, "ask_documents": True}
    assert client.post("/facts/decide", json={"ids": [True], "verdict": "accepted"}).status_code == 400
    assert client.post("/facts/decide", json={"ids": [99], "verdict": "accepted"}).status_code == 404
    assert client.post("/facts/decide", json={"ids": [1], "verdict": "accepted"}).json()["waiting"] == 0
    line = client.get("/answer", params={"q": "when does my passport expire?"}).json()["answer"]["lines"][0]
    assert line["value"] == "2033-04-12"
    assert client.post("/facts/correct", json={"id": 1, "value": "soon"}).status_code == 400
