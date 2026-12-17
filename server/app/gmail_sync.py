import json
import os
from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from requests import HTTPError

from .core.config import PROJECT_ROOT


GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"


def gmail_token_path() -> Path:
    return Path(os.getenv("GMAIL_TOKEN_FILE") or PROJECT_ROOT / "token.json")


def load_gmail_credentials() -> Credentials | None:
    refresh_token = os.getenv("GMAIL_REFRESH_TOKEN")
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    if not refresh_token:
        token_path = gmail_token_path()
        if not token_path.is_file():
            return None
        token = json.loads(token_path.read_text(encoding="utf-8"))
        client_id = token.get("client_id") or client_id
        client_secret = token.get("client_secret") or client_secret
        refresh_token = token.get("refresh_token")
    if not (client_id and client_secret and refresh_token):
        return None
    return Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
    )


def initialize_gmail_message_store(pool: ConnectionPool) -> None:
    with pool.connection() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS gmail_sync_state (
                mailbox TEXT PRIMARY KEY,
                history_id TEXT NOT NULL,
                tracking_started_at TIMESTAMPTZ NOT NULL
            )
            """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS gmail_messages (
                mailbox TEXT NOT NULL,
                gmail_message_id TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                sender TEXT,
                subject TEXT,
                received_at TIMESTAMPTZ NOT NULL,
                message JSONB NOT NULL,
                PRIMARY KEY (mailbox, gmail_message_id)
            )
            """)


def gmail_get(session: AuthorizedSession, endpoint: str, **params):
    response = session.get(f"{GMAIL_API}/{endpoint}", params=params, timeout=15)
    response.raise_for_status()
    return response.json()


def gmail_pages(session: AuthorizedSession, endpoint: str, **params):
    while True:
        page = gmail_get(session, endpoint, **params)
        yield page
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]


def get_added_ids(session: AuthorizedSession, history_id: str) -> tuple[set[str], str]:
    message_ids = set()
    for page in gmail_pages(session, "history", startHistoryId=history_id, historyTypes="messageAdded"):
        for record in page.get("history", []):
            message_ids.update(entry["message"]["id"] for entry in record.get("messagesAdded", []))
        if not page.get("nextPageToken"):
            return message_ids, page["historyId"]
    raise RuntimeError("Gmail history ended without a cursor.")


def store_message(connection, mailbox: str, message: dict, started_at: datetime | None) -> int:
    labels = set(message.get("labelIds", []))
    # Keep both INBOX and SENT messages for full thread reconstruction and voice matching.
    if "DRAFT" in labels:
        return 0
    received_at = datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc)
    if started_at is not None and received_at < started_at:
        return 0
    headers = {
        header["name"].lower(): header["value"]
        for header in message["payload"].get("headers", [])
    }
    return connection.execute(
        """
        INSERT INTO gmail_messages (mailbox, gmail_message_id, thread_id, sender, subject, received_at, message)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (mailbox, gmail_message_id) DO NOTHING
        """,
        (mailbox, message["id"], message["threadId"], headers.get("from"),
         headers.get("subject"), received_at, Jsonb(message)),
    ).rowcount


def sync_gmail_messages(
    pool: ConnectionPool,
    session: AuthorizedSession,
    *,
    expected_mailbox: str | None = None,
    wait_for_lock: bool = False,
) -> tuple[str, int]:
    with pool.connection() as connection:
        if wait_for_lock:
            connection.execute("SET LOCAL lock_timeout = '15s'")
            connection.execute("SELECT pg_advisory_xact_lock(528214017)")
        elif not connection.execute("SELECT pg_try_advisory_xact_lock(528214017)").fetchone()[0]:
            return "busy", 0

        checked_at = datetime.now(timezone.utc)
        profile = gmail_get(session, "profile")
        mailbox = profile["emailAddress"].lower()
        if expected_mailbox is not None and expected_mailbox.lower() != mailbox:
            return "ignored", 0
        state = connection.execute(
            "SELECT history_id, tracking_started_at FROM gmail_sync_state WHERE mailbox = %s",
            (mailbox,),
        ).fetchone()
        if state is None:
            if expected_mailbox is not None:
                return "needs_checkpoint", 0
            connection.execute(
                "INSERT INTO gmail_sync_state (mailbox, history_id, tracking_started_at) VALUES (%s, %s, %s)",
                (mailbox, profile["historyId"], checked_at),
            )
            return "initialized", 0

        history_id, started_at = state
        if history_id == profile["historyId"]:
            return "synced", 0
        recovery_start = None
        try:
            message_ids, next_history_id = get_added_ids(session, history_id)
        except HTTPError as error:
            if error.response.status_code != 404:
                raise
            # Snapshot the cursor before listing so later arrivals can still be replayed.
            next_history_id = profile["historyId"]
            recovery_start = started_at
            message_ids = {
                message["id"]
                for page in gmail_pages(
                    session, "messages", q=f"after:{int(started_at.timestamp()) - 1}", includeSpamTrash="true"
                )
                for message in page.get("messages", [])
            }

        saved = 0
        for message_id in sorted(message_ids):
            try:
                message = gmail_get(session, f"messages/{message_id}", format="full")
            except HTTPError as error:
                if error.response.status_code == 404:
                    continue
                raise
            saved += store_message(connection, mailbox, message, recovery_start)

        connection.execute(
            "UPDATE gmail_sync_state SET history_id = %s WHERE mailbox = %s",
            (next_history_id, mailbox),
        )
        return "synced", saved
