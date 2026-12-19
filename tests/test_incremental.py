"""Incremental sync.

The expensive thing is listing a mailbox. These tests are mostly about proving
that the cheap path stays cheap, and that the fallback fires when — and only
when — the provider says the cursor is too old.
"""

from __future__ import annotations

import sqlite3

import pytest

from muster import incremental, syncstate
from muster.connectors import RawMessage
from muster.connectors.gmail import HistoryTooOld

FIXTURE = __import__("pathlib").Path(__file__).parent / "fixtures" / "sample.mbox"


def _messages(limit: int = 2) -> list[RawMessage]:
    from muster.connectors.mbox import MboxConnector

    out = []
    for message in MboxConnector(FIXTURE).fetch():
        out.append(message)
        if len(out) >= limit:
            break
    return out


class FakeGmail:
    """Records every call, so a test can assert what a sync actually cost."""

    source = "gmail"

    def __init__(self, *, added=None, removed=None, history_id="9000", expired=False, listing=None):
        self._added = added or []
        self._removed = removed or []
        self._history_id = history_id
        self._expired = expired
        self._listing = listing or []
        self.calls: list[str] = []
        self.dropped: list[tuple[str, str]] = []
        self.fetched: list[str] = []

    def current_history_id(self):
        self.calls.append("getProfile")
        return self._history_id

    def changes_since(self, cursor):
        self.calls.append(f"history.list({cursor})")
        if self._expired:
            raise HistoryTooOld("expired")
        return list(self._added), list(self._removed), self._history_id

    def fetch_ids(self, ids, *, skip=None):
        ids = list(ids)
        self.fetched.extend(ids)
        self.calls.append(f"messages.get x{len(ids)}")
        by_id = {m.source_uid: m for m in self._listing}
        for message_id in ids:
            if message_id in by_id:
                yield by_id[message_id]

    def fetch(self, query=None, **kwargs):
        self.calls.append("messages.list")
        self.query = query
        skip = kwargs.get("skip")
        for message in self._listing:
            if skip and skip(message.source_uid):
                continue
            yield message


def test_first_run_without_a_cursor_bootstraps_and_fetches_nothing(conn, cfg) -> None:
    """Nothing is known, so the honest move is to mark the point and stop."""
    connector = FakeGmail(history_id="500")
    outcome = incremental.sync(conn, cfg, connector)

    assert outcome.mode == "bootstrap"
    assert connector.fetched == []
    assert syncstate.get(conn, "gmail").cursor == "500"


def test_nothing_new_costs_one_request(conn, cfg) -> None:
    """The whole point: a routine sync is one call, not a mailbox listing."""
    syncstate.set_cursor(conn, "gmail", "100")
    connector = FakeGmail(added=[], history_id="101")

    outcome = incremental.sync(conn, cfg, connector)

    assert connector.calls == ["history.list(100)"]
    assert outcome.summary() == "incremental: nothing new"
    assert syncstate.get(conn, "gmail").cursor == "101"


def test_new_messages_are_fetched_by_id_without_listing(conn, cfg) -> None:
    messages = _messages(2)
    syncstate.set_cursor(conn, "gmail", "100")
    connector = FakeGmail(
        added=[m.source_uid for m in messages], history_id="120", listing=messages
    )

    outcome = incremental.sync(conn, cfg, connector)

    assert "messages.list" not in connector.calls, "listing is what this avoids"
    assert outcome.counts.created == len(messages)
    assert syncstate.get(conn, "gmail").cursor == "120"


def test_ids_already_held_are_not_refetched(conn, cfg) -> None:
    """Gmail reports a message as added on label changes too."""
    messages = _messages(2)
    syncstate.set_cursor(conn, "gmail", "100")
    incremental.sync(
        conn, cfg,
        FakeGmail(added=[m.source_uid for m in messages], history_id="120", listing=messages),
    )

    syncstate.set_cursor(conn, "gmail", "120")
    again = FakeGmail(
        added=[m.source_uid for m in messages], history_id="130", listing=messages
    )
    incremental.sync(conn, cfg, again)

    assert again.fetched == [], "already indexed; fetching them costs a request each"


def test_expired_cursor_falls_back_to_a_listing(conn, cfg) -> None:
    messages = _messages(2)
    syncstate.set_cursor(conn, "gmail", "1")
    connector = FakeGmail(expired=True, history_id="900", listing=messages)

    outcome = incremental.sync(conn, cfg, connector)

    assert outcome.mode == "fallback"
    assert "messages.list" in connector.calls
    assert outcome.counts.created == len(messages)
    # Read before the listing: anything arriving during it belongs to the next run.
    assert connector.calls.index("getProfile") < connector.calls.index("messages.list")
    assert syncstate.get(conn, "gmail").cursor == "900"
    assert "history expired" in outcome.summary()


def test_expired_cursor_can_be_made_an_error_instead(conn, cfg) -> None:
    """The scheduled job may prefer to fail loudly than to list a mailbox."""
    syncstate.set_cursor(conn, "gmail", "1")
    with pytest.raises(HistoryTooOld):
        incremental.sync(conn, cfg, FakeGmail(expired=True), allow_fallback=False)


def test_cursor_is_recovered_from_documents_synced_before_the_state_table(conn, cfg) -> None:
    """A mailbox indexed by an older build should not need a full listing."""
    import json

    conn.execute(
        "INSERT INTO docs (source, source_uid, content_hash, doc_date, date_source,"
        " ingested_at, meta_json) VALUES ('gmail', 'm1', 'h', '2026-01-01', 'header',"
        " '2026-01-01', ?)",
        (json.dumps({"history_id": "4242"}),),
    )
    conn.commit()

    connector = FakeGmail(added=[], history_id="4300")
    outcome = incremental.sync(conn, cfg, connector)

    assert connector.calls == ["history.list(4242)"]
    assert outcome.mode == "incremental"


def test_unfetchable_messages_are_reported_not_swallowed(conn, cfg) -> None:
    """A message deleted between being announced and fetched must still show up."""
    syncstate.set_cursor(conn, "gmail", "100")
    connector = FakeGmail(added=["gone-1"], history_id="120", listing=[])
    connector.dropped = [("gone-1", "404")]

    outcome = incremental.sync(conn, cfg, connector)

    assert outcome.unfetchable == 1
    assert "gone from the mailbox" in outcome.summary()


def test_a_message_deleted_in_gmail_is_marked_missing(conn, cfg) -> None:
    """Deleting mail should stop it being offered, without erasing the record."""
    messages = _messages(2)
    syncstate.set_cursor(conn, "gmail", "100")
    incremental.sync(
        conn, cfg,
        FakeGmail(added=[m.source_uid for m in messages], history_id="120", listing=messages),
    )

    doomed = messages[0].source_uid
    syncstate.set_cursor(conn, "gmail", "120")
    outcome = incremental.sync(
        conn, cfg, FakeGmail(added=[], removed=[doomed], history_id="130")
    )

    assert outcome.removed == 1
    assert "deleted in Gmail" in outcome.summary()
    row = conn.execute(
        "SELECT missing_since FROM docs WHERE source_uid = ?", (doomed,)
    ).fetchone()
    assert row["missing_since"], "the document was not marked"
    # Still on record: an archive should not lose its copy because a mailbox did.
    assert conn.execute(
        "SELECT count(*) FROM docs WHERE source_uid = ?", (doomed,)
    ).fetchone()[0] == 1


def test_a_message_added_then_deleted_is_not_fetched(conn, cfg) -> None:
    """The deletion is the later fact; fetching it would cost a request for nothing."""
    connector = FakeGmail(added=["m1"], removed=["m1"], history_id="140")
    syncstate.set_cursor(conn, "gmail", "100")
    incremental.sync(conn, cfg, connector)
    assert connector.fetched == []


def test_the_fallback_reaches_back_to_the_last_run_that_worked(conn, cfg) -> None:
    """Seven days is no use when the sync has been broken for a month."""
    syncstate.set_cursor(conn, "gmail", "1")
    conn.execute("UPDATE sync_state SET last_sync = '2026-11-17T02:28:01+00:00'")
    connector = FakeGmail(expired=True)

    incremental.sync(conn, cfg, connector)

    assert connector.query == "after:2026/11/16"


def test_a_query_with_its_own_dates_is_left_alone() -> None:
    when = "2026-11-17T02:28:01+00:00"
    assert incremental.catch_up_query("after:2020/01/01", when) == "after:2020/01/01"
    assert incremental.catch_up_query("newer_than:7d -is:chat", when) == (
        "after:2026/11/16 -is:chat"
    )
    assert incremental.catch_up_query("newer_than:7d", None) == "newer_than:7d"


def test_losing_the_network_mid_run_does_not_move_the_cursor(conn, cfg) -> None:
    """Otherwise the messages not reached are never asked for again."""
    from muster.connectors.gmail import GmailUnavailable

    class Dies(FakeGmail):
        def fetch_ids(self, ids, *, skip=None):
            yield _messages(1)[0]
            raise GmailUnavailable("network down")

    syncstate.set_cursor(conn, "gmail", "100")
    with pytest.raises(GmailUnavailable):
        incremental.sync(conn, cfg, Dies(added=["a", "b"], history_id="200"))
    assert syncstate.get(conn, "gmail").cursor == "100"


def test_an_error_is_news_once_and_cleared_by_success(conn) -> None:
    syncstate.set_cursor(conn, "gmail", "100", result="ok")
    assert syncstate.set_error(conn, "gmail", "sign in", kind="auth") is True
    assert syncstate.set_error(conn, "gmail", "sign in", kind="auth") is False
    state = syncstate.get(conn, "gmail")
    assert (state.error_kind, state.cursor, state.last_result) == ("auth", "100", "ok")

    syncstate.set_cursor(conn, "gmail", "101")
    assert syncstate.get(conn, "gmail").error is None


def test_a_failure_that_is_not_the_messages_fault_does_not_move_the_cursor(
    conn, cfg, monkeypatch
) -> None:
    """It was stepped over like an unparseable message, and lost for good."""
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("muster.ingest.ingest_message", locked)
    syncstate.set_cursor(conn, "gmail", "100")
    message = _messages(1)[0]
    connector = FakeGmail(added=[message.source_uid], listing=[message], history_id="200")
    with pytest.raises(sqlite3.OperationalError):
        incremental.sync(conn, cfg, connector)
    assert syncstate.get(conn, "gmail").cursor == "100"


def test_a_transaction_survives_somebody_else_writing_first(conn, cfg) -> None:
    """Read, then write, with another connection's commit in between."""
    import threading

    from muster import db

    other = db.connect(cfg.db_path)
    other.execute("BEGIN IMMEDIATE")
    insert = ("INSERT INTO sync_state (source, account, cursor) VALUES (?, '', '1')")
    other.execute(insert, ("theirs",))

    done = []

    def mine() -> None:
        own = db.connect(cfg.db_path)
        with db.transaction(own):
            own.execute("SELECT count(*) FROM sync_state").fetchone()
            own.execute(insert, ("mine",))
        done.append(True)
        own.close()

    thread = threading.Thread(target=mine)
    thread.start()
    thread.join(0.2)
    other.execute("COMMIT")
    other.close()
    thread.join(10)
    assert done == [True]


def _with_attachment(conn, cfg):
    """A message in the index that has a document extracted from an attachment."""
    from muster.connectors.mbox import MboxConnector

    messages = list(MboxConnector(FIXTURE).fetch())
    syncstate.set_cursor(conn, "gmail", "100")
    incremental.sync(conn, cfg, FakeGmail(
        added=[m.source_uid for m in messages], listing=messages, history_id="200"))
    row = conn.execute(
        "SELECT d.source_uid, a.extracted_doc_id FROM attachments a JOIN docs d"
        " ON d.id = a.doc_id WHERE a.extracted_doc_id IS NOT NULL"
    ).fetchone()
    return row[0], row[1]


def test_a_deleted_message_takes_its_attachments_and_brings_them_back(conn, cfg) -> None:
    uid, child = _with_attachment(conn, cfg)

    def hidden() -> bool:
        return bool(conn.execute(
            "SELECT missing_since FROM docs WHERE id = ?", (child,)).fetchone()[0])

    incremental.sync(conn, cfg, FakeGmail(removed=[uid], history_id="300"))
    assert hidden()
    incremental.sync(conn, cfg, FakeGmail(added=[uid], history_id="400"))
    assert not hidden()


def test_purging_a_message_purges_its_attachments(conn, cfg) -> None:
    from muster.purge import purge

    uid, child = _with_attachment(conn, cfg)
    purge(conn, uid_prefix=uid)
    assert not conn.execute("SELECT 1 FROM docs WHERE id = ?", (child,)).fetchone()


@pytest.mark.parametrize("label", ["SPAM", "TRASH", "DRAFT"])
def test_mail_gmail_does_not_show_is_not_indexed(conn, cfg, label) -> None:
    message = _messages(1)[0]
    message.meta["labels"] = [label]
    syncstate.set_cursor(conn, "gmail", "100")
    outcome = incremental.sync(
        conn, cfg, FakeGmail(added=[message.source_uid], listing=[message]))
    assert outcome.counts.created == 0


def test_trash_and_rescue_are_read_from_the_history_feed() -> None:
    from muster.connectors.gmail import GmailConnector

    def change(kind, uid, *labels):
        return {kind: [{"message": {"id": uid}, "labelIds": list(labels)}]}

    class Service:
        def users(self): return self
        def history(self): return self
        def list(self, **kwargs): return self
        def execute(self):
            return {"historyId": "9", "history": [
                change("messagesAdded", "new"),
                change("labelsAdded", "starred", "STARRED"),
                change("labelsAdded", "binned", "TRASH"),
                change("labelsAdded", "rescued", "TRASH"),
                change("labelsRemoved", "rescued", "TRASH"),
            ]}

    added, removed, newest = GmailConnector("c", "t", service=Service()).changes_since("1")
    assert (added, removed, newest) == (["new", "rescued"], ["binned"], "9")
