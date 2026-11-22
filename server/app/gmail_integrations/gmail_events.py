from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def initialize_gmail_event_store(pool: ConnectionPool) -> None:
    with pool.connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS gmail_pubsub_events (
                message_id TEXT PRIMARY KEY,
                subscription TEXT,
                email_address TEXT,
                history_id TEXT,
                published_at TIMESTAMPTZ,
                received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                notification JSONB,
                envelope JSONB NOT NULL
            )
            """
        )


def store_gmail_pubsub_event(
    pool: ConnectionPool,
    *,
    message_id: str,
    subscription: str | None,
    email_address: str | None,
    history_id: str | None,
    published_at: datetime | None,
    notification: dict[str, Any] | None,
    envelope: dict[str, Any],
) -> bool:
    with pool.connection() as connection:
        result = connection.execute(
            """
            INSERT INTO gmail_pubsub_events (
                message_id,
                subscription,
                email_address,
                history_id,
                published_at,
                notification,
                envelope
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (message_id) DO NOTHING
            RETURNING message_id
            """,
            (
                message_id,
                subscription,
                email_address,
                history_id,
                published_at,
                Jsonb(notification) if notification is not None else None,
                Jsonb(envelope),
            ),
        )
        return result.fetchone() is not None
