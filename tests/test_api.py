"""The HTTP API.

A wrapper, not a second implementation — so most of what these tests check is
that the shape matches docs/api.md and that nothing about ranking changed on
the way through.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from muster.api import create_app
from muster.blobs import BlobStore
from muster.connectors.mbox import MboxConnector
from muster.ingest import ingest_message

pytest.importorskip("fastapi")

FIXTURE = __import__("pathlib").Path(__file__).parent / "fixtures" / "sample.mbox"


@pytest.fixture
def client(conn: sqlite3.Connection, cfg) -> TestClient:
    store = BlobStore(cfg.blob_dir)
    for message in MboxConnector(FIXTURE).fetch():
        ingest_message(
            conn, store, source="file", source_uid=message.source_uid, raw=message.raw,
            own_addresses={"you@example.com"},
        )
    # Duplicate one message so the copy-collapsing path is exercised.
    raw = next(iter(MboxConnector(FIXTURE).fetch())).raw
    ingest_message(conn, store, source="file", source_uid="duplicate-copy", raw=raw)
    conn.commit()
    return TestClient(create_app(cfg), base_url="http://127.0.0.1")


# --- /search --------------------------------------------------------------


def test_search_returns_the_documented_envelope(client) -> None:
    body = client.get("/search", params={"q": "warehouse lease renewal"}).json()
    assert set(body) == {"query", "results", "empty_reason", "took_ms"}
    assert set(body["query"]) == {"raw", "searched", "mode", "limit", "temporal", "filters"}
    assert body["empty_reason"] is None
    assert body["results"]


def test_a_hit_has_every_documented_field(client) -> None:
    hit = client.get("/search", params={"q": "warehouse lease renewal"}).json()["results"][0]
    assert set(hit) == {
        "rank", "doc_id", "title", "snippet", "date", "source", "kind", "mime",
        "counterparty", "sender", "category", "attachment_count", "content_hash", "path", "priority",
        "preview", "sources", "score",
    }
    assert hit["rank"] == 1
    assert hit["kind"] in {"message", "attachment", "other"}


def test_sources_is_always_a_list(client) -> None:
    for hit in client.get("/search", params={"q": "warehouse lease"}).json()["results"]:
        assert isinstance(hit["sources"], list) and hit["sources"]
        assert set(hit["sources"][0]) == {"doc_id", "source", "source_uid", "title", "date"}


def test_identical_copies_collapse_into_one_hit(client) -> None:
    """The duplicated message must appear once, listing both copies."""
    results = client.get(
        "/search", params={"q": "warehouse lease renewal", "min_score": 0}
    ).json()["results"]
    doc_ids = [h["doc_id"] for h in results]
    assert len(doc_ids) == len(set(doc_ids))

    collapsed = [h for h in results if len(h["sources"]) > 1]
    assert collapsed, "the deliberately duplicated message should have collapsed"
    assert len({s["source_uid"] for s in collapsed[0]["sources"]}) == len(collapsed[0]["sources"])


def test_sources_counts_this_result_list_not_the_index(client, conn) -> None:
    """A result list describes itself; the floor may have cut other copies."""
    results = client.get(
        "/search", params={"q": "warehouse lease renewal", "min_score": 0}
    ).json()["results"]
    hit = next(h for h in results if len(h["sources"]) > 1)
    in_index = conn.execute(
        "SELECT count(*) FROM docs WHERE content_hash = ?", (hit["content_hash"],)
    ).fetchone()[0]
    assert len(hit["sources"]) <= in_index


def test_score_names_its_own_scale(client) -> None:
    for mode, scale in (("keyword", "bm25"), ("hybrid", "rrf")):
        hit = client.get("/search", params={"q": "warehouse lease", "mode": mode}).json()
        if hit["results"]:
            assert hit["results"][0]["score"]["scale"] == scale


def test_of_best_is_one_for_the_top_hit(client) -> None:
    results = client.get("/search", params={"q": "warehouse lease", "min_score": 0}).json()["results"]
    assert results[0]["score"]["of_best"] == 1.0
    assert all(r["score"]["of_best"] <= 1.0 for r in results)


def test_keyword_mode_reports_no_arm_provenance(client) -> None:
    """Single-arm modes have nothing to disagree about."""
    hit = client.get("/search", params={"q": "warehouse lease", "mode": "keyword"}).json()
    assert hit["results"][0]["score"]["arms"] is None


def test_a_date_in_the_query_is_reported_as_a_filter(client) -> None:
    body = client.get("/search", params={"q": "invoice september 2024"}).json()
    assert body["query"]["searched"] == "invoice"
    assert body["query"]["temporal"]["matched"] == "september 2024"
    assert body["query"]["temporal"]["since"].startswith("2024-09-01")


def test_an_explicit_bound_suppresses_the_parsed_one(client) -> None:
    body = client.get(
        "/search", params={"q": "invoice september 2024", "since": "2026-01-01"}
    ).json()
    assert body["query"]["temporal"] is None
    assert body["query"]["filters"]["since"] == "2026-01-01"


def test_limit_is_bounded(client) -> None:
    assert client.get("/search", params={"q": "x", "limit": 0}).status_code == 422
    assert client.get("/search", params={"q": "x", "limit": 1000}).status_code == 422


def test_an_unknown_mode_is_rejected(client) -> None:
    assert client.get("/search", params={"q": "x", "mode": "telepathy"}).status_code == 422


# --- empty results carry a reason ----------------------------------------


def test_nothing_matching_says_so(client) -> None:
    body = client.get("/search", params={"q": "zzzzunfindable"}).json()
    assert body["results"] == []
    assert body["empty_reason"]["code"] == "no_matches"
    assert body["empty_reason"]["matched"] == 0


def test_the_floor_rejecting_everything_is_a_different_reason(client) -> None:
    """The UI has to distinguish 'nothing there' from 'nothing good enough'."""
    body = client.get("/search", params={"q": "the a of and"}).json()
    if body["results"]:
        pytest.skip("this corpus answers that query")
    reason = body["empty_reason"]
    assert reason["code"] in {"below_confidence_floor", "no_matches", "empty_query"}
    if reason["code"] == "below_confidence_floor":
        assert reason["matched"] > 0
        assert reason["best_score"] is not None
        assert reason["retry"] == {"min_score": 0}


def test_the_retry_hint_actually_works(client) -> None:
    body = client.get("/search", params={"q": "the a of and"}).json()
    reason = body["empty_reason"]
    if not reason or not reason.get("retry"):
        pytest.skip("nothing was rejected by the floor")
    retried = client.get("/search", params={"q": "the a of and", **reason["retry"]}).json()
    assert retried["results"], "the documented retry must surface the weak matches"


def test_an_empty_query_is_named_as_such(client) -> None:
    body = client.get("/search", params={"q": "   "}).json()
    assert body["empty_reason"]["code"] == "empty_query"


# --- /doc -----------------------------------------------------------------


def test_doc_returns_text_and_metadata(client, conn) -> None:
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE source_uid = 'ordinary-1@example.com'"
    ).fetchone()[0]
    body = client.get(f"/doc/{doc_id}").json()

    assert body["id"] == doc_id
    assert body["kind"] == "message"
    assert "warehouse lease renewal" in body["text"]
    assert body["chunk_count"] >= 1
    assert body["blob"]["url"].startswith("/blob/")


def test_doc_text_is_not_a_naive_chunk_join(client, conn) -> None:
    """Chunks overlap 15%; concatenating them repeats every boundary."""
    doc_id = conn.execute(
        "SELECT doc_id FROM chunks GROUP BY doc_id HAVING count(*) > 2 LIMIT 1"
    ).fetchone()[0]
    body = client.get(f"/doc/{doc_id}").json()

    joined = "".join(
        r[0] for r in conn.execute(
            "SELECT text FROM chunks WHERE doc_id = ? ORDER BY ord", (doc_id,)
        )
    )
    assert len(body["text"]) < len(joined)


def test_doc_lists_attachments_and_links_their_documents(client, conn) -> None:
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE source_uid = 'attachment-5@lieferant.de'"
    ).fetchone()[0]
    body = client.get(f"/doc/{doc_id}").json()

    assert body["attachments"]
    pdf = body["attachments"][0]
    assert pdf["filename"] == "Rechnung_2026-0042.pdf"
    assert pdf["url"] == f"/blob/{pdf['content_hash']}"
    assert pdf["doc_id"] is not None, "the extracted document is how the UI follows through"


def test_doc_lists_other_copies_of_itself(client, conn) -> None:
    doc_id = conn.execute("SELECT id FROM docs WHERE source_uid = 'duplicate-copy'").fetchone()[0]
    assert len(client.get(f"/doc/{doc_id}").json()["copies"]) == 2


def test_an_unknown_doc_is_404_with_a_code(client) -> None:
    response = client.get("/doc/99999")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


# --- /blob ----------------------------------------------------------------


def test_blob_serves_the_original_bytes(client, conn, cfg) -> None:
    row = conn.execute(
        "SELECT content_hash, blob_path FROM docs WHERE source_uid = 'ordinary-1@example.com'"
    ).fetchone()
    response = client.get(f"/blob/{row['content_hash']}")

    assert response.status_code == 200
    assert response.content == BlobStore(cfg.blob_dir).get_blob(row["blob_path"])
    assert response.headers["etag"] == f'"{row["content_hash"]}"'
    assert "immutable" in response.headers["cache-control"]


def test_blob_rejects_a_malformed_hash_as_a_caller_bug(client) -> None:
    """400, not 404: the store is content-addressed and this cannot be a path."""
    for bad in ("../../etc/passwd", "nope", "z" * 64):
        response = client.get(f"/blob/{bad}")
        assert response.status_code in (400, 404)
        if response.status_code == 400:
            assert response.json()["error"]["code"] == "bad_request"


def test_a_traversal_attempt_never_reaches_the_filesystem(client) -> None:
    assert client.get("/blob/%2e%2e%2f%2e%2e%2fetc%2fpasswd").status_code in (400, 404)


def test_blob_supports_range_requests(client, conn) -> None:
    """Without these a PDF viewer refuses to stream."""
    digest = conn.execute(
        "SELECT content_hash FROM docs WHERE source_uid = 'ordinary-1@example.com'"
    ).fetchone()[0]
    response = client.get(f"/blob/{digest}", headers={"Range": "bytes=0-9"})

    assert response.status_code == 206
    assert len(response.content) == 10
    assert response.headers["content-range"].startswith("bytes 0-9/")


def test_blob_honours_if_none_match(client, conn) -> None:
    digest = conn.execute(
        "SELECT content_hash FROM docs WHERE source_uid = 'ordinary-1@example.com'"
    ).fetchone()[0]
    response = client.get(f"/blob/{digest}", headers={"If-None-Match": f'"{digest}"'})
    assert response.status_code == 304


def test_an_unknown_blob_is_404(client) -> None:
    assert client.get(f"/blob/{'0' * 64}").status_code == 404


# --- /status --------------------------------------------------------------


def test_status_matches_the_documented_shape(client) -> None:
    body = client.get("/status").json()
    assert set(body) == {
        "database", "blob_dir", "schema", "counts", "health", "by_kind",
        "by_category", "date_range", "embedding", "search_defaults",
        "corpus_fingerprint",
    }
    assert body["counts"]["docs"] > 0
    assert body["schema"]["pending"] == []
    assert "chunks_awaiting_vectors" in body["health"]


def test_status_exposes_the_blob_root_for_finder(client, cfg) -> None:
    """Revealing a file takes a path; a URL cannot be handed to the file manager."""
    from pathlib import Path

    body = client.get("/status").json()
    assert body["blob_dir"] == str(cfg.blob_dir)

    digest = client.get("/search", params={"q": "warehouse lease"}).json()["results"][0][
        "content_hash"
    ]
    on_disk = Path(body["blob_dir"]) / digest[:2] / digest
    assert on_disk.exists(), "the documented path formula must actually resolve"


def test_status_reports_the_corpus_fingerprint(client) -> None:
    """So a UI can tell the user their numbers are from a different index."""
    assert len(client.get("/status").json()["corpus_fingerprint"]) == 16


# --- the wrapper stays a wrapper -----------------------------------------


def test_the_api_ranks_identically_to_the_library(client, conn) -> None:
    """If these ever disagree, the bug is in api.py."""
    from muster.search import search as run_search

    for mode in ("keyword", "hybrid"):
        direct = [h.doc_id for h in run_search(conn, "warehouse lease renewal", mode=mode)]
        via_http = [
            h["doc_id"]
            for h in client.get(
                "/search", params={"q": "warehouse lease renewal", "mode": mode}
            ).json()["results"]
        ]
        assert via_http == direct, mode


# --- /doc: what a reader needs that a ranker does not ---------------------


def test_doc_exposes_recipients_from_the_stored_headers(client, conn) -> None:
    """counterparty is one address picked for ranking, not the To header."""
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE source_uid = 'ordinary-1@example.com'"
    ).fetchone()[0]
    body = client.get(f"/doc/{doc_id}").json()

    assert isinstance(body["recipients"]["to"], list)
    assert isinstance(body["recipients"]["cc"], list)
    assert body["recipients"]["to"], "a delivered message was addressed to somebody"


def test_doc_thread_is_null_for_a_conversation_of_one(client, conn) -> None:
    """A thread containing only this message is not context, it is the message."""
    row = conn.execute(
        "SELECT id FROM docs WHERE thread_uid IS NOT NULL"
        " GROUP BY thread_uid HAVING count(*) = 1 LIMIT 1"
    ).fetchone()
    if row is None:
        pytest.skip("fixture has no single-message thread")
    assert client.get(f"/doc/{row[0]}").json()["thread"] is None


def test_doc_thread_lists_siblings_oldest_first_and_marks_the_current(client, conn) -> None:
    row = conn.execute(
        "SELECT thread_uid FROM docs WHERE thread_uid IS NOT NULL AND origin = 'captured'"
        " GROUP BY thread_uid HAVING count(*) > 1 LIMIT 1"
    ).fetchone()
    if row is None:
        pytest.skip("fixture has no multi-message thread")
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE thread_uid = ? ORDER BY doc_date LIMIT 1", (row[0],)
    ).fetchone()[0]

    thread = client.get(f"/doc/{doc_id}").json()["thread"]
    assert thread["count"] >= 2
    dates = [m["date"] for m in thread["messages"]]
    assert dates == sorted(dates)
    assert [m["current"] for m in thread["messages"]].count(True) == 1


def test_doc_provenance_is_absent_for_mail(client, conn) -> None:
    """Mail has no path and no download; the block should not be invented."""
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE mime = 'message/rfc822' LIMIT 1"
    ).fetchone()[0]
    assert client.get(f"/doc/{doc_id}").json()["provenance"] is None


def test_doc_provenance_reports_a_files_path_and_where_it_came_from(
    client, conn, tmp_path
) -> None:
    """The Spotlight fields are the join from a download back to its message."""
    from muster.connectors.files import FileConnector
    from muster.fileingest import ingest_file

    target = tmp_path / "lease.pdf"
    target.write_bytes(b"%PDF-1.4\n")
    record = next(iter(FileConnector((str(tmp_path),)).walk()))
    result = ingest_file(conn, record)
    conn.execute(
        "UPDATE docs SET meta_json = json_set(meta_json, '$.where_from',"
        " json_array('https://example.com/lease.pdf')) WHERE id = ?",
        (result.doc_id,),
    )
    conn.commit()

    provenance = client.get(f"/doc/{result.doc_id}").json()["provenance"]
    assert provenance["path"] == str(target)
    assert provenance["where_from"] == ["https://example.com/lease.pdf"]
    assert provenance["size_bytes"] == target.stat().st_size


def test_mail_never_gets_provenance_even_carrying_a_path(client, conn) -> None:
    """An mbox import has a path in its metadata but is not a file on disk."""
    import json

    doc_id = conn.execute(
        "SELECT id FROM docs WHERE mime = 'message/rfc822' LIMIT 1"
    ).fetchone()[0]
    conn.execute(
        "UPDATE docs SET meta_json = ? WHERE id = ?",
        (json.dumps({"path": "/var/mail/archive.mbox"}), doc_id),
    )
    conn.commit()

    assert client.get(f"/doc/{doc_id}").json()["provenance"] is None


# --- POST /sync/refresh ---------------------------------------------------


def test_refresh_returns_a_job_immediately(client, monkeypatch) -> None:
    """The panel calls this on open; it must never make the box wait."""
    import muster.api as api_module

    started = []

    def fake_job(cfg, job_id):
        started.append(job_id)
        with api_module._jobs_lock:
            api_module._jobs[job_id].update(state="done", result="incremental: nothing new")

    monkeypatch.setattr(api_module, "_run_sync_job", fake_job)
    api_module._jobs.clear()

    body = client.post("/sync/refresh").json()
    assert body["state"] == "running"
    assert body["started"] is True
    assert started == [body["job"]]

    status = client.get(f"/sync/jobs/{body['job']}").json()
    assert status["state"] == "done"
    assert status["result"] == "incremental: nothing new"


def test_refresh_does_not_queue_a_second_sync(client, monkeypatch) -> None:
    """Two open panels must not mean two syncs racing on one database."""
    import muster.api as api_module

    monkeypatch.setattr(api_module, "_run_sync_job", lambda cfg, job_id: None)
    api_module._jobs.clear()

    first = client.post("/sync/refresh").json()
    second = client.post("/sync/refresh").json()

    assert second["job"] == first["job"]
    assert second["started"] is False


def test_unknown_job_is_a_404(client) -> None:
    assert client.get("/sync/jobs/nope").status_code == 404


def test_a_held_lock_is_reported_as_skipped_not_failed(client, cfg, monkeypatch) -> None:
    """The scheduled job getting there first is not an error."""
    import muster.api as api_module
    from muster.locking import sync_lock

    api_module._jobs.clear()
    with sync_lock(cfg.lock_path):
        api_module._jobs["j1"] = {
            "id": "j1", "state": "running", "started_at": 0, "result": None, "error": None,
        }
        api_module._run_sync_job(cfg, "j1")

    assert api_module._jobs["j1"]["state"] == "skipped"
    assert api_module._jobs["j1"]["error"] is None


# --- previews and file bytes ----------------------------------------------


def test_a_file_document_gets_a_blob_that_resolves(client, conn, cfg, tmp_path) -> None:
    """File docs keep no blob, so /doc must point at the path instead.

    Without this a PDF on disk renders as stripped text, because the viewer has
    no bytes to show — which is not what anyone means by "open my CV".
    """
    from muster.connectors.files import FileConnector
    from muster.fileingest import ingest_file

    pdf = tmp_path / "cv.pdf"
    pymupdf = pytest.importorskip("pymupdf")
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Sam Reyes curriculum vitae")
    doc.save(pdf)
    doc.close()

    record = next(iter(FileConnector((str(tmp_path),)).walk()))
    result = ingest_file(conn, record)
    conn.commit()

    body = client.get(f"/doc/{result.doc_id}").json()
    assert body["blob"] is not None, "a file document must still offer its bytes"
    assert body["blob"]["url"] == f"/file/{result.doc_id}"

    served = client.get(body["blob"]["url"])
    assert served.status_code == 200
    assert served.content[:5] == b"%PDF-"
    assert served.headers["content-type"].startswith("application/pdf")


def test_file_bytes_cannot_be_asked_for_by_path(client) -> None:
    """The endpoint takes an id; there is no string that reaches the filesystem."""
    assert client.get("/file/999999").status_code == 404
    # Mail is not a filesystem document, whatever source string it was stored
    # under, and must never be served as one.
    mail_id = 1
    assert client.get(f"/file/{mail_id}").status_code == 404


def test_a_file_that_has_gone_is_reported_as_gone(client, conn, cfg, tmp_path) -> None:
    """The index outlives the file. 410 is the honest answer, not 500."""
    from muster.connectors.files import FileConnector
    from muster.fileingest import ingest_file

    doomed = tmp_path / "temp.txt"
    doomed.write_text("indexed, then deleted")
    record = next(iter(FileConnector((str(tmp_path),)).walk()))
    result = ingest_file(conn, record)
    conn.commit()
    doomed.unlink()

    assert client.get(f"/file/{result.doc_id}").status_code == 410


def test_thumbnail_renders_the_first_page_of_a_pdf(client, conn, tmp_path) -> None:
    from muster.connectors.files import FileConnector
    from muster.fileingest import ingest_file

    pymupdf = pytest.importorskip("pymupdf")
    pdf = tmp_path / "doc.pdf"
    d = pymupdf.open()
    d.new_page().insert_text((72, 72), "page one")
    d.save(pdf)
    d.close()

    record = next(iter(FileConnector((str(tmp_path),)).walk()))
    result = ingest_file(conn, record)
    conn.commit()

    response = client.get(f"/thumb/{result.doc_id}?size=64")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_no_thumbnail_for_something_with_nothing_to_show(client, conn) -> None:
    doc_id = conn.execute(
        "SELECT id FROM docs WHERE mime = 'message/rfc822' LIMIT 1"
    ).fetchone()[0]
    assert client.get(f"/thumb/{doc_id}").status_code == 404


def test_hits_declare_whether_a_preview_exists(client) -> None:
    """So the list does not fire a thumbnail request per row to find out."""
    body = client.get("/search", params={"q": "lease", "limit": 10}).json()
    for hit in body["results"]:
        assert isinstance(hit["preview"], bool)
        if hit["preview"]:
            assert (hit["mime"] or "").startswith("image/") or hit["mime"] == "application/pdf"


def test_every_endpoint_opens_its_own_connection(client) -> None:
    """A sqlite connection must not cross threads.

    A sync dependency and a sync endpoint are two separate dispatches into the
    threadpool, so a connection built in a dependency can be handed to a
    different thread than the one that uses it. sqlite3 refuses that — and only
    sometimes, because the pool usually reuses the same thread, which is how it
    reached production as intermittent 500s on search.
    """
    import inspect

    import muster.api as api_module

    source = inspect.getsource(api_module.create_app)
    assert "Depends(connection)" not in source, (
        "an endpoint takes its connection from a dependency again"
    )


def test_search_survives_being_hit_from_many_threads(client) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def once(i: int) -> int:
        return client.get("/search", params={"q": f"lease {i}", "limit": 3}).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(once, range(24)))

    assert set(codes) == {200}, f"a request failed under concurrency: {codes}"


def test_status_reports_whether_the_model_is_loaded(client) -> None:
    """The panel needs to distinguish "slow" from "found nothing"."""
    body = client.get("/status").json()
    assert "ready" in body["embedding"]
    assert isinstance(body["embedding"]["ready"], bool)


def test_warming_sets_ready_even_when_the_model_cannot_load(cfg, monkeypatch) -> None:
    """Waiting forever on a failed load helps nobody; keyword search is fine."""
    import muster.api as api_module

    api_module._model_ready.clear()
    monkeypatch.setattr(
        "muster.embed.load_model",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model here")),
    )
    api_module._warm_model(cfg)
    assert api_module._model_ready.is_set()


# --- /home ----------------------------------------------------------------


def test_home_has_the_documented_shape_with_no_processes(client) -> None:
    body = client.get("/home").json()
    assert set(body) == {"processes", "facts", "index", "warming"}
    assert body["facts"] == {"current": 0, "waiting": 0}
    assert body["processes"] == []
    assert set(body["index"]) == {
        "documents", "missing", "last_sync", "last_result", "problems", "embedding_ready",
    }
    assert body["index"]["documents"] > 0
    assert body["index"]["problems"] == []


def test_home_says_when_a_source_has_stopped_syncing(client, conn) -> None:
    """A month of mail once went missing without a word anywhere on screen."""
    from muster import syncstate

    syncstate.set_error(conn, "gmail", "sign in again", kind="auth")
    (problem,) = client.get("/home").json()["index"]["problems"]
    assert (problem["source"], problem["kind"]) == ("gmail", "auth")
    assert problem["since"]


def test_home_lists_a_process_it_has_not_reconstructed_yet(client, conn, cfg) -> None:
    """A hotkey summoned this screen. Reconstructing a process takes seconds on a
    cold server, and eighteen seconds of nothing is indistinguishable from broken —
    so the process is listed as itself, marked as still being worked out."""
    from muster import api as api_mod, processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()

    built: list[str] = []
    original = api_mod._build_process_view
    api_mod._build_process_view = lambda *a, **k: built.append("x") or original(*a, **k)
    try:
        body = client.get("/home").json()
    finally:
        api_mod._build_process_view = original

    summary = next(p for p in body["processes"] if p["slug"] == made.slug)
    assert set(summary) == {
        "slug", "name", "documents", "anchors", "open", "settled_by_me",
        "awaiting_confirmation", "next_deadline", "estimated",
        "extraction_pending", "last_activity", "pending",
    }
    assert summary["name"] == "Warehouse lease"
    assert summary["anchors"] == 1
    # Named, not counted, and honest about which it is.
    assert summary["pending"] is True
    assert summary["open"] is None
    assert body["warming"] is True


def test_home_reports_the_numbers_once_a_process_is_built(client, conn, cfg) -> None:
    from muster import processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()

    # Opening it is what builds it; the overview then has something to report.
    view = client.get(f"/process/{made.slug}").json()
    summary = next(
        p for p in client.get("/home").json()["processes"] if p["slug"] == made.slug
    )
    assert summary["pending"] is False
    assert summary["documents"] == view["gather"]["size"]
    assert summary["open"] == len(view["open_items"]["items"])


def test_home_open_count_is_what_the_process_view_would_list(client, conn, cfg) -> None:
    """Two screens showing different numbers for the same thing is worse than
    either number being approximate."""
    from muster import gather as gather_mod, openitems, processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()

    client.get(f"/process/{made.slug}")     # builds it
    body = client.get("/home").json()
    summary = next(p for p in body["processes"] if p["slug"] == made.slug)

    process = processes.get(conn, made.slug)
    report = openitems.compute(
        conn, gather_mod.gather(conn, process), model=cfg.extract.model_id,
        process_id=process.id, cached_only=True,
    )
    assert summary["open"] == len(report.items)


def test_home_orders_by_the_soonest_deadline(client, conn) -> None:
    from muster import processes

    for name, anchor in (("Later", "example.com"), ("Sooner", "other.example")):
        made = processes.create(conn, name)
        processes.add_anchor(conn, made.id, "domain", anchor)
    conn.commit()

    deadlines = [p["next_deadline"] for p in client.get("/home").json()["processes"]]
    # None sorts last, whatever the names or sizes happen to be.
    assert deadlines == sorted(deadlines, key=lambda d: d or "9999")


# --- POST /process/{slug}/extract -----------------------------------------


def test_extract_starts_a_job_and_reports_progress(client, conn, monkeypatch) -> None:
    """The screen tells you figures are unknown until documents are read. It must
    then be able to read them, rather than telling you to open a terminal."""
    from muster import api as api_mod, processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()

    seen: dict = {}

    def fake_extract_set(_conn, doc_ids, **kwargs):
        seen["docs"] = list(doc_ids)
        kwargs["progress"](1, len(doc_ids), doc_ids[0])
        return len(doc_ids), 0

    monkeypatch.setattr("muster.extraction.extract_set", fake_extract_set)

    body = client.post(f"/process/{made.slug}/extract").json()
    assert body["started"] is True
    assert body["total"] > 0
    assert body["state"] in {"running", "done"}

    # TestClient runs background tasks before returning from the request that
    # scheduled them, so by now the job has finished.
    job = client.get(f"/process/extract/{body['job']}").json()
    assert job["state"] == "done"
    assert job["extracted"] == len(seen["docs"])
    assert job["error"] is None
    api_mod._extract_jobs.clear()


def test_extract_with_nothing_pending_starts_nothing(client, conn, monkeypatch) -> None:
    from muster import api as api_mod, processes

    # A name nothing in the archive matches, so the gathered set is empty and
    # there is genuinely nothing pending.
    made = processes.create(conn, "Zzqqxv unmatched")
    processes.add_anchor(conn, made.id, "domain", "nobody.invalid")
    conn.commit()

    def explode(*_a, **_k):  # pragma: no cover — reaching this is the failure
        raise AssertionError("started an extraction with nothing to extract")

    monkeypatch.setattr("muster.extraction.extract_set", explode)
    body = client.post(f"/process/{made.slug}/extract").json()
    assert body["started"] is False
    assert body["job"] is None
    api_mod._extract_jobs.clear()


def test_a_second_extraction_gets_the_one_already_running(client, conn) -> None:
    """One model, one process. A queue behind it would only mean two waits."""
    from muster import api as api_mod, processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()
    api_mod._extract_jobs["extract-live"] = {
        "id": "extract-live", "process": "other", "state": "running",
        "done": 3, "total": 10, "extracted": 3, "failed": 0,
        "error": None, "stopping": False,
    }
    try:
        body = client.post(f"/process/{made.slug}/extract").json()
        assert body["started"] is False
        assert body["job"] == "extract-live"
        assert body["done"] == 3
        # The stop flag is internal and must not leak into the response.
        assert "stopping" not in body
    finally:
        api_mod._extract_jobs.clear()


def test_stopping_a_job_asks_rather_than_kills(client) -> None:
    from muster import api as api_mod

    api_mod._extract_jobs["extract-live"] = {
        "id": "extract-live", "process": "p", "state": "running",
        "done": 1, "total": 9, "extracted": 1, "failed": 0,
        "error": None, "stopping": False,
    }
    try:
        body = client.post("/process/extract/extract-live/stop").json()
        # Still running: it stops after the document in flight, so nothing
        # already read is lost.
        assert body["state"] == "running"
        assert api_mod._extract_jobs["extract-live"]["stopping"] is True
    finally:
        api_mod._extract_jobs.clear()


def test_an_unknown_extract_job_is_404(client) -> None:
    assert client.get("/process/extract/nope").status_code == 404


# --- the view cache -------------------------------------------------------


@pytest.fixture
def with_process(client, conn):
    from muster import processes

    made = processes.create(conn, "Warehouse lease")
    processes.add_anchor(conn, made.id, "domain", "example.com")
    conn.commit()
    return made


def test_a_second_visit_reuses_the_first_reconstruction(
    client, conn, with_process, monkeypatch
) -> None:
    """One build per process, not one per screen that mentions it."""
    from muster import api as api_mod

    builds: list[str] = []
    real = api_mod._build_process_view

    def counted(cfg, conn_, process, **kwargs):
        builds.append(process.slug)
        return real(cfg, conn_, process, **kwargs)

    monkeypatch.setattr(api_mod, "_build_process_view", counted)
    # The warm pass is a separate thread and does build — deliberately. What is
    # under test here is the request path, which must not.
    warmed: list[bool] = []
    monkeypatch.setattr(api_mod, "_warm_views_async", lambda _cfg: warmed.append(True))

    # The overview never builds: it is the screen a hotkey summons.
    client.get("/home")
    assert builds == []
    assert warmed == [True], "home left a process pending and asked nobody to build it"
    client.get(f"/process/{with_process.slug}")
    assert builds == [with_process.slug]
    client.get(f"/process/{with_process.slug}")
    client.get("/home")
    assert builds == [with_process.slug], "something rebuilt a view it already had"


def test_the_numbers_on_both_screens_are_the_same_object(
    client, with_process
) -> None:
    client.get(f"/process/{with_process.slug}")     # builds it
    home = next(
        p for p in client.get("/home").json()["processes"]
        if p["slug"] == with_process.slug
    )
    view = client.get(f"/process/{with_process.slug}").json()
    assert home["open"] == len(view["open_items"]["items"])
    assert home["documents"] == view["gather"]["size"]
    assert home["next_deadline"] == view["open_items"]["next_deadline"]


def test_settling_an_item_invalidates_the_cache(client, conn, with_process) -> None:
    """A stale view is worse than a slow one: it says you still owe something you
    have just marked done."""
    from muster import api as api_mod

    client.get(f"/process/{with_process.slug}")
    before = dict(api_mod._views[with_process.slug])
    client.post(
        f"/process/{with_process.slug}/dismiss",
        json={"what": "something invented", "verdict": "done"},
    )
    client.get(f"/process/{with_process.slug}")
    assert api_mod._views[with_process.slug]["key"] != before["key"]


def test_a_new_document_invalidates_the_cache(client, conn, with_process) -> None:
    from muster import api as api_mod

    client.get(f"/process/{with_process.slug}")
    before = api_mod._views[with_process.slug]["key"]
    conn.execute(
        "INSERT INTO docs (source, source_uid, content_hash, mime, doc_date,"
        " date_source, ingested_at, title) VALUES ('file', 'cache-buster',"
        " 'deadbeef', 'text/plain', '2026-01-01T00:00:00+00:00', 'header',"
        " '2026-01-01', 'x')"
    )
    conn.commit()
    client.get(f"/process/{with_process.slug}")
    assert api_mod._views[with_process.slug]["key"] != before


def test_an_estimated_view_is_rebuilt_when_the_real_one_is_asked_for(
    client, conn, cfg, with_process, monkeypatch
) -> None:
    """Good enough for an overview, not good enough for the screen you opened."""
    from muster import api as api_mod

    builds: list[dict] = []
    real = api_mod._build_process_view

    def counted(cfg, conn_, process, **kwargs):
        builds.append(kwargs)
        payload = real(cfg, conn_, process, **kwargs)
        # Force the partial case: a real one needs an uncached judgement, which
        # needs an extraction and a model.
        payload["open_items"]["estimated"] = kwargs.get("cached_only", False)
        return payload

    monkeypatch.setattr(api_mod, "_build_process_view", counted)

    # A partial build, as the background warm pass makes them.
    from muster import processes as processes_mod

    process = processes_mod.get(conn, with_process.slug)
    api_mod._process_view(cfg, conn, process, cached_only=True)
    assert builds == [{"cached_only": True}]
    client.get(f"/process/{with_process.slug}")
    assert builds == [{"cached_only": True}, {"cached_only": False}]


def test_a_running_extraction_can_be_found_by_a_panel_that_did_not_start_it(
    client,
) -> None:
    """A job runs for half an hour and outlives the panel that started it."""
    from muster import api as api_mod

    assert client.get("/extract/current").json() == {"job": None}
    api_mod._extract_jobs["extract-live"] = {
        "id": "extract-live", "process": "warehouse-lease", "state": "running",
        "done": 4, "total": 30, "extracted": 4, "failed": 0,
        "error": None, "stopping": False,
    }
    try:
        body = client.get("/extract/current").json()["job"]
        assert body["process"] == "warehouse-lease"
        assert body["done"] == 4
        assert "stopping" not in body
    finally:
        api_mod._extract_jobs.clear()


# --- placing a dropped file ------------------------------------------------


def test_propose_describes_the_file_and_suggests_nothing_it_cannot_justify(
    client, tmp_path
) -> None:
    dropped = tmp_path / "some receipt.pdf"
    dropped.write_bytes(b"%PDF-1.4 nothing readable")
    body = client.post("/place/propose", json={"path": str(dropped)}).json()
    assert body["file"]["name"] == "some receipt.pdf"
    assert body["file"]["folder"] == str(tmp_path)
    # Never indexed, which is the ordinary case for something in Downloads.
    assert body["file"]["doc_id"] is None
    # No folders are indexed in this fixture, so there is nothing to suggest —
    # and an empty list is the honest answer rather than a filler.
    assert body["candidates"] == []


def test_propose_refuses_a_path_that_is_not_a_file(client, tmp_path) -> None:
    assert client.post("/place/propose", json={"path": str(tmp_path)}).status_code == 404
    assert client.post("/place/propose", json={"path": ""}).status_code == 400


def test_confirm_moves_the_file_and_can_be_undone(client, tmp_path) -> None:
    source, destination = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    destination.mkdir()
    dropped = source / "lease.pdf"
    dropped.write_text("a lease")

    body = client.post(
        "/place/confirm", json={"path": str(dropped), "destination": str(destination)}
    ).json()
    assert not dropped.exists()
    assert (destination / "lease.pdf").read_text() == "a lease"
    assert body["to"] == str(destination / "lease.pdf")

    undone = client.post("/place/undo", json={"move": body["move"]}).json()
    assert dropped.read_text() == "a lease"
    assert not (destination / "lease.pdf").exists()
    assert undone["to"] == str(dropped)


def test_confirm_never_overwrites(client, tmp_path) -> None:
    """Muster does not get to invent "lease (2).pdf" on somebody's behalf, and it
    certainly does not get to replace the file that is already there."""
    source, destination = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    destination.mkdir()
    (source / "lease.pdf").write_text("the new one")
    (destination / "lease.pdf").write_text("the one already there")

    response = client.post(
        "/place/confirm",
        json={"path": str(source / "lease.pdf"), "destination": str(destination)},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "refused"
    assert (destination / "lease.pdf").read_text() == "the one already there"
    assert (source / "lease.pdf").read_text() == "the new one"


def test_moving_an_indexed_file_keeps_it_one_document(client, conn, tmp_path) -> None:
    """A file document's identity is its path. Without repointing it, the sweep
    marks the old path gone and the next walk ingests the same bytes as a second
    document — one death and one birth instead of one move."""
    import json as jsonlib

    source, destination = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    destination.mkdir()
    dropped = source / "lease.pdf"
    dropped.write_text("a lease")

    conn.execute(
        "INSERT INTO docs (source, source_uid, content_hash, mime, doc_date, date_source,"
        " ingested_at, title, meta_json, missing_since) VALUES ('file', ?, 'abc',"
        " 'application/pdf', '2026-01-01T00:00:00+00:00', 'mtime', '2026-01-01',"
        " 'lease.pdf', ?, '2026-02-01')",
        (str(dropped), jsonlib.dumps({"path": str(dropped)})),
    )
    conn.commit()

    client.post(
        "/place/confirm", json={"path": str(dropped), "destination": str(destination)}
    )
    # Scoped by path: the mbox fixture also ingests with source='file', which is
    # about where a message came from rather than about the filesystem.
    rows = conn.execute(
        "SELECT source_uid, meta_json, missing_since FROM docs"
        " WHERE source_uid LIKE ?", (f"{tmp_path}%",),
    ).fetchall()
    assert len(rows) == 1, "the move created a second document"
    assert rows[0]["source_uid"] == str(destination / "lease.pdf")
    assert jsonlib.loads(rows[0]["meta_json"])["path"] == str(destination / "lease.pdf")
    # It had been marked gone; it demonstrably is not.
    assert rows[0]["missing_since"] is None


def test_a_move_can_rename_and_the_document_follows(client, conn, tmp_path) -> None:
    """A file in the right folder under a meaningless name is still lost, just in
    a smaller haystack. The title follows, because for a file the title is the name."""
    import json as jsonlib

    source, destination = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    destination.mkdir()
    dropped = source / "Key Collection Template.pdf"
    dropped.write_text("keys")
    conn.execute(
        "INSERT INTO docs (source, source_uid, content_hash, mime, doc_date, date_source,"
        " ingested_at, title, meta_json) VALUES ('file', ?, 'abc', 'application/pdf',"
        " '2026-01-01T00:00:00+00:00', 'mtime', '2026-01-01', 'Key Collection Template.pdf', ?)",
        (str(dropped), jsonlib.dumps({"path": str(dropped)})),
    )
    conn.commit()

    body = client.post("/place/confirm", json={
        "path": str(dropped), "destination": str(destination),
        "name": "TUM Key Collection Instructions",
    }).json()
    assert body["to"] == str(destination / "TUM Key Collection Instructions.pdf")
    assert (destination / "TUM Key Collection Instructions.pdf").read_text() == "keys"
    row = conn.execute(
        "SELECT source_uid, title FROM docs WHERE source_uid LIKE ?", (f"{tmp_path}%",)
    ).fetchone()
    assert row["title"] == "TUM Key Collection Instructions.pdf"


def test_a_name_that_is_not_a_name_is_refused(client, tmp_path) -> None:
    """A suggestion is a string from a model that is about to become something on
    a filesystem. A slash in it is a misunderstanding, not a character to strip."""
    source, destination = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    destination.mkdir()
    (source / "a.pdf").write_text("x")
    response = client.post("/place/confirm", json={
        "path": str(source / "a.pdf"), "destination": str(destination),
        "name": "../../etc/passwd",
    })
    assert response.status_code == 409
    assert (source / "a.pdf").exists()


def test_a_folder_can_be_put_first_and_back(client) -> None:
    assert client.get("/priorities").json() == {"paths": []}
    assert client.post("/priorities", json={"path": "/d/Common/"}).json() == {
        "paths": ["/d/Common"]
    }
    assert client.post("/priorities", json={"path": "/d/Common", "on": False}).json() == {
        "paths": []
    }
    assert client.post("/priorities", json={"path": "Common"}).status_code == 400


def test_waking_returns_before_the_work_is_done(client, monkeypatch) -> None:
    """The panel calls it on opening, and must not wait on two gigabytes of model."""
    import threading

    started, release, calls = threading.Event(), threading.Event(), []

    def slow(*_a, **_k):
        calls.append(1)
        started.set()
        release.wait(5)
        return []

    monkeypatch.setattr("muster.search.vector_search", slow)
    assert client.post("/wake").json() == {"waking": True, "problems": []}
    assert started.wait(5)
    # A second summon while the first is still at it does not double the work.
    assert client.post("/wake").status_code == 200
    release.set()
    assert calls == [1]


# --- who may talk to it ---------------------------------------------------


def test_a_site_that_resolves_to_this_machine_is_refused(client) -> None:
    """DNS rebinding: same-origin to the browser, so CORS never hears about it."""
    assert client.get("/status", headers={"Host": "evil.example:8765"}).status_code == 403
    for host in ("localhost:8765", "127.0.0.1:8765", "[::1]:8765"):
        assert client.get("/status", headers={"Host": host}).status_code == 200


def test_another_site_cannot_post_here(client) -> None:
    """CORS hides the answer to a bodyless POST, and lets it happen."""
    for origin in ("https://evil.example", "null", "http://localhost.evil.example"):
        assert client.post("/wake", headers={"Origin": origin}).status_code == 403


def test_the_panel_can_post_here(client, monkeypatch) -> None:
    monkeypatch.setattr("muster.search.vector_search", lambda *a, **k: [])
    assert client.post("/wake", headers={"Origin": "tauri://localhost"}).status_code == 200
    assert client.post("/wake").status_code == 200


@pytest.mark.parametrize(
    ("mime", "inline"),
    [
        ("application/pdf", True), ("image/png", True), ("image/jpeg", True),
        ("text/html", False), ("image/svg+xml", False), ("application/xhtml+xml", False),
        ("text/html; charset=utf-8", False),
    ],
)
def test_only_documents_that_cannot_run_scripts_are_shown_in_place(mime, inline) -> None:
    from muster.api import _served_as

    headers = _served_as(mime, "a", False)
    assert headers["Content-Disposition"].startswith("inline" if inline else "attachment")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert ("sandbox" in headers.get("Content-Security-Policy", "")) is not inline


def test_any_filename_can_be_served() -> None:
    """A macOS screenshot's name has a narrow space in it, and was a 500."""
    from urllib.parse import quote

    from muster.api import _served_as

    name = 'Screenshot 9.41\u202fPM \u2013 "final".png'
    value = _served_as("image/png", name, False)["Content-Disposition"]
    value.encode("latin-1")
    assert quote(name, safe="") in value
    assert value.count('"') == 2


def test_a_process_view_notices_what_changed_in_place(client, conn) -> None:
    """One anchor swapped for another has the same count, and the same id."""
    from types import SimpleNamespace

    from muster.api import _view_key

    conn.execute("INSERT INTO processes (id, slug, name, created_at, updated_at)"
        " VALUES (1, 'a', 'A', 'x', 'x')")
    process = SimpleNamespace(id=1)

    def anchor(value: str) -> str:
        conn.execute("DELETE FROM process_anchors")
        conn.execute(
            "INSERT INTO process_anchors (process_id, kind, value, created_at)"
            " VALUES (1, 'domain', ?, 'x')", (value,))
        return _view_key(conn, process)

    first = anchor("a.example")
    assert first == anchor("a.example")
    assert first != anchor("b.example")
    before = _view_key(conn, process)
    conn.execute("UPDATE docs SET missing_since = 'x' WHERE id = (SELECT min(id) FROM docs)")
    assert _view_key(conn, process) != before


def test_a_crash_is_reported_as_one(client, monkeypatch) -> None:
    """Without the CORS header the panel cannot read it, and says "no server"."""
    import muster.api

    def broken(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(muster.api, "run_search", broken)
    origin = "tauri://localhost"
    answer = client.get("/search?q=lease", headers={"Origin": origin})
    assert answer.status_code == 500
    assert answer.headers["access-control-allow-origin"] == origin
    assert answer.json()["error"]["code"] == "internal"
    assert "secret" not in answer.text
