"""Gmail connector.

Fetches messages with ``format=raw`` so the parser downstream sees exactly the
bytes Gmail stored, not Google's decoded interpretation of them. Nothing here
knows what a MIME part is.

Requires an OAuth client secret ("Desktop app" credentials) at
``~/.muster/credentials.json``. The resulting token is cached at
``~/.muster/gmail_token.json`` and refreshed silently thereafter.
"""

from __future__ import annotations

import base64
import logging
import os
import random
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from muster.connectors import RawMessage

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
DEFAULT_QUERY = "newer_than:7d"
PAGE_SIZE = 500
MAX_ATTEMPTS = 5


class HistoryTooOld(RuntimeError):
    """The stored historyId is older than Gmail is willing to answer for.

    Gmail keeps history for roughly a week. Past that the only honest answer is
    "list the mailbox again", which is what the caller falls back to.
    """


class GmailAuthError(RuntimeError):
    """Google will not accept the stored sign-in. Only the owner can fix it."""


class GmailUnavailable(RuntimeError):
    """Gmail could not be reached. Nothing is wrong that waiting will not fix."""


SIGN_IN_HINT = "Google needs you to sign in again: run `muster sync sign-in`"

# How long an interactive sign-in waits for the browser before giving up. A
# flow nobody finishes must not be a process that never ends.
SIGN_IN_TIMEOUT_SECONDS = 300


def _credentials(credentials_path: Path, token_path: Path, *, interactive: bool = False):
    """A usable credential, or an error that says what kind of problem it is.

    Never opens a browser unless asked to. Every caller but one is a background
    job, and a background job that waits for a person waits forever: one failed
    DNS lookup was read as a dead sign-in, the flow started a local server to
    receive a redirect nobody was going to trigger, and it sat there holding the
    sync lock for thirty-two days.
    """
    from google.auth.exceptions import GoogleAuthError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if token_path.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        except ValueError:
            log.warning("cached token at %s is unreadable", token_path)

    if creds and creds.valid:
        return creds

    if creds and creds.refresh_token:
        try:
            creds.refresh(Request())
        except TransportError as exc:
            # The network, not the sign-in. The token is still good.
            raise GmailUnavailable(f"could not reach Google: {exc}") from exc
        except GoogleAuthError as exc:
            if exc.retryable:
                raise GmailUnavailable(f"Google is not answering: {exc}") from exc
            log.warning("Google refused the stored sign-in: %s", exc)
        else:
            _save_token(creds, token_path)
            return creds

    if not credentials_path.exists():
        raise GmailAuthError(
            f"no OAuth client secret at {credentials_path}.\n"
            "Create a Desktop app OAuth client in Google Cloud Console with the\n"
            "Gmail API enabled, download the JSON, and save it there."
        )
    if not interactive:
        raise GmailAuthError(SIGN_IN_HINT)

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    try:
        creds = flow.run_local_server(port=0, timeout_seconds=SIGN_IN_TIMEOUT_SECONDS)
    except Exception as exc:
        raise GmailAuthError(f"sign-in was not completed: {exc}") from exc
    _save_token(creds, token_path)
    return creds


def _save_token(creds, token_path: Path) -> None:
    """Atomically, and never readable by anyone else, not even briefly."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    scratch = token_path.with_name(f"{token_path.name}.{os.getpid()}.tmp")
    handle = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(creds.to_json())
    os.replace(scratch, token_path)


def sign_in(credentials_path: Path, token_path: Path) -> None:
    """Ask the owner to sign in, in their browser. The one interactive path."""
    _credentials(Path(credentials_path), Path(token_path), interactive=True)


def _is_rate_limit(exc) -> bool:
    """A 403 is usually "slow down", and occasionally "you may not"."""
    body = getattr(exc, "content", b"") or b""
    text = (body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)) + str(exc)
    return any(word in text for word in ("rateLimit", "RateLimit", "quota", "Quota"))


def _retrying(call, *, what: str):
    """Gmail rate-limits aggressively; back off rather than losing a run.

    The network gets the same patience, and then a name of its own, so a caller
    can tell "try later" from "this message is broken".
    """
    from google.auth.exceptions import GoogleAuthError, TransportError
    from googleapiclient.errors import HttpError
    from httplib2 import HttpLib2Error

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return call()
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            retryable = status in (429, 500, 502, 503, 504) or (
                status == 403 and _is_rate_limit(exc)
            )
            if not retryable:
                raise
            if attempt == MAX_ATTEMPTS:
                raise GmailUnavailable(f"{what}: HTTP {status}") from exc
            why = f"HTTP {status}"
        except (TransportError, HttpLib2Error, OSError) as exc:
            if attempt == MAX_ATTEMPTS:
                raise GmailUnavailable(f"{what}: {exc}") from exc
            why = type(exc).__name__
        except GoogleAuthError as exc:
            raise GmailAuthError(SIGN_IN_HINT) from exc
        delay = min(2**attempt, 32) + random.random()
        log.warning("%s: %s, retrying in %.1fs", what, why, delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


# Where Gmail puts mail it does not show. Its own listings leave these out.
HIDDEN_LABELS = frozenset({"SPAM", "TRASH"})


class GmailConnector:
    """Implements the ``Connector`` protocol."""

    source = "gmail"

    def __init__(self, credentials_path: Path, token_path: Path, *, service: Any = None):
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self._service = service
        # A message Gmail listed but we could not fetch never reaches the
        # caller, so without these counters it would vanish from the run
        # summary entirely and look like it was never there.
        self.listed = 0
        self.dropped: list[tuple[str, str]] = []
        # Ids the caller already holds. Counted rather than fetched: this is
        # the difference between a re-sync taking minutes and taking hours.
        self.skipped_known = 0

    @property
    def service(self):
        if self._service is None:
            from googleapiclient.discovery import build

            creds = _credentials(self.credentials_path, self.token_path)
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def current_history_id(self) -> str | None:
        """The mailbox's history cursor right now. One request.

        Used to start incremental sync from "everything up to here is already
        indexed" after a full pass, and to bootstrap when nothing is stored.
        """
        profile = _retrying(
            lambda: self.service.users().getProfile(userId="me").execute(),
            what="users.getProfile",
        )
        history_id = profile.get("historyId")
        return str(history_id) if history_id is not None else None

    def changes_since(self, start_history_id: str) -> tuple[list[str], list[str], str | None]:
        """Messages added and removed since ``start_history_id``.

        Removal covers deleting, trashing and marking as spam; coming back out
        of either counts as added. Only the first is a "deletion" to Gmail. The
        others are label changes, and unasked for they left trashed mail in the
        results until Gmail emptied the bin a month later.
        """
        from googleapiclient.errors import HttpError

        added: list[str] = []
        removed: list[str] = []
        seen: set[str] = set()
        page_token = None
        newest = start_history_id

        while True:
            try:
                response = _retrying(
                    lambda: self.service.users()
                    .history()
                    .list(
                        userId="me",
                        startHistoryId=start_history_id,
                        historyTypes=[
                            "messageAdded", "messageDeleted", "labelAdded", "labelRemoved",
                        ],
                        pageToken=page_token,
                    )
                    .execute(),
                    what="users.history.list",
                )
            except HttpError as exc:
                if exc.resp.status == 404:
                    raise HistoryTooOld(
                        f"Gmail has expired history id {start_history_id}"
                    ) from exc
                raise

            newest = str(response.get("historyId", newest))
            for record in response.get("history", []):
                # In the order they happened, so the last word wins: trashed and
                # then rescued is here, rescued and then trashed is not.
                for kind in ("messagesAdded", "labelsRemoved", "labelsAdded", "messagesDeleted"):
                    for item in record.get(kind, []):
                        message_id = item.get("message", {}).get("id")
                        if not message_id:
                            continue
                        if kind.startswith("labels") and not (
                            HIDDEN_LABELS & set(item.get("labelIds", []))
                        ):
                            continue  # read, starred, filed: still here
                        if kind in ("labelsAdded", "messagesDeleted"):
                            if message_id not in removed:
                                removed.append(message_id)
                            continue
                        if message_id in removed:
                            removed.remove(message_id)
                        if message_id not in seen:
                            seen.add(message_id)
                            added.append(message_id)

            page_token = response.get("nextPageToken")
            if not page_token:
                # Reported as the provider reported them. Reconciling an add
                # against a later delete is the sync's job, not the connector's:
                # a connector yields what a source says and nothing more.
                return added, removed, newest

    def fetch_ids(self, message_ids: Iterable[str], *, skip=None) -> Iterator[RawMessage]:
        """Fetch specific messages by id, for the incremental path.

        ``fetch`` discovers ids by listing; here they are already known, so the
        listing — the expensive half — is skipped entirely.
        """
        self.listed = 0
        self.dropped = []
        self.skipped_known = 0
        for message_id in message_ids:
            self.listed += 1
            if skip is not None and skip(message_id):
                self.skipped_known += 1
                continue
            message = self._get_one(message_id)
            if message is not None:
                yield message

    def _get_one(self, message_id: str) -> RawMessage | None:
        messages = self.service.users().messages()
        try:
            payload = _retrying(
                lambda: messages.get(userId="me", id=message_id, format="raw").execute(),
                what=f"messages.get {message_id}",
            )
        except (GmailUnavailable, GmailAuthError):
            # Not this message's fault. Skipping it would lose it: the cursor
            # moves past and nothing ever asks for it again. Ending the run
            # keeps what is already indexed and leaves the rest for the next.
            raise
        except Exception as exc:
            log.error("skipping %s: %s", message_id, exc)
            self.dropped.append((message_id, str(exc)))
            return None

        raw = payload.get("raw")
        if not raw:
            log.error("skipping %s: no raw payload", message_id)
            self.dropped.append((message_id, "no raw payload"))
            return None

        return RawMessage(
            source_uid=message_id,
            raw=base64.urlsafe_b64decode(raw),
            meta={
                "thread_uid": payload.get("threadId"),
                "labels": payload.get("labelIds", []),
                "internal_date": payload.get("internalDate"),
                # Kept per message so an index that predates the stored cursor
                # can resume from the highest one seen, instead of listing.
                "history_id": payload.get("historyId"),
                "size_estimate": payload.get("sizeEstimate"),
            },
        )

    def list_ids(
        self, query: str, limit: int | None = None, on_page=None
    ) -> Iterator[str]:
        """Page through message ids.

        ``on_page`` is called after each page with the running total. Listing a
        large mailbox takes minutes and produces nothing until the first fetch,
        which is indistinguishable from a hang.
        """
        messages = self.service.users().messages()
        page_token = None
        seen = 0
        pages = 0
        while True:
            page_size = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit - seen)
            response = _retrying(
                lambda: messages.list(
                    userId="me", q=query, maxResults=page_size, pageToken=page_token
                ).execute(),
                what="messages.list",
            )
            batch = response.get("messages", [])
            pages += 1
            if on_page:
                on_page(seen + len(batch), pages, bool(response.get("nextPageToken")))
            for item in batch:
                yield item["id"]
                self.listed += 1
                seen += 1
                if limit is not None and seen >= limit:
                    return
            page_token = response.get("nextPageToken")
            if not page_token:
                return

    def fetch(
        self,
        query: str | None = None,
        *,
        limit: int | None = None,
        skip=None,
        on_page=None,
    ) -> Iterator[RawMessage]:
        query = query or DEFAULT_QUERY
        self.listed = 0
        self.dropped = []
        self.skipped_known = 0

        # The limit counts messages actually yielded, not ids listed. Listing
        # is one request per 500 ids; fetching is one per message. Capping the
        # listing would mean `--limit 20` on a known mailbox fetching nothing.
        yielded = 0
        for message_id in self.list_ids(query, None, on_page=on_page):
            if skip is not None and skip(message_id):
                self.skipped_known += 1
                continue
            message = self._get_one(message_id)
            if message is None:
                continue
            yield message
            yielded += 1
            if limit is not None and yielded >= limit:
                return
