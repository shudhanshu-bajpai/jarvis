"""PostgreSQL schema and durable repository for Jarvis agent orchestration.

Maintains PostgreSQL as the single source of truth for:
- agent_runs & agent_run_steps (step-level checkpointing and telemetry)
- run_events (monotonic SSE replay log)
- thread_analysis_cache (0-token reopen cache keyed by latest_message_id)
- drafts & draft_revisions (immutable revisions with canonical payload hashes)
- approvals & action_executions (payload-hashed authorization + RFC Message-ID tracking)
- audit_logs (immutable external-action audit trail)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


ORCHESTRATION_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS worker_tasks (
        id TEXT PRIMARY KEY,
        queue_name TEXT NOT NULL,
        task_type TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        idempotency_key TEXT UNIQUE,
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,
        status TEXT NOT NULL DEFAULT 'queued',
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        lease_owner TEXT,
        lease_expires_at TIMESTAMPTZ,
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_worker_tasks_claim
    ON worker_tasks (queue_name, status, available_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        conversation_id TEXT,
        trigger_type TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        idempotency_key TEXT UNIQUE,
        budget_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        source_refs_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        result_json JSONB,
        step_count INTEGER NOT NULL DEFAULT 0,
        replan_count INTEGER NOT NULL DEFAULT 0,
        total_input_tokens INTEGER NOT NULL DEFAULT 0,
        total_cached_tokens INTEGER NOT NULL DEFAULT 0,
        total_output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        error_code TEXT,
        error_message TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_run_steps (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        step_index INTEGER NOT NULL,
        step_type TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL,
        input_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        output_json JSONB,
        model TEXT,
        prompt_version TEXT,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        error_code TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at TIMESTAMPTZ,
        UNIQUE (run_id, step_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_events (
        seq_id BIGSERIAL PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        owner_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_events_owner_seq
    ON run_events (owner_id, seq_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS thread_analysis_cache (
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        latest_message_id TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        analysis_json JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (owner_id, mailbox, thread_id, latest_message_id, prompt_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drafts (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'review_required',
        latest_revision_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS draft_revisions (
        id TEXT PRIMARY KEY,
        draft_id TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        revision_no INTEGER NOT NULL,
        to_addrs JSONB NOT NULL DEFAULT '[]'::jsonb,
        cc_addrs JSONB NOT NULL DEFAULT '[]'::jsonb,
        bcc_addrs JSONB NOT NULL DEFAULT '[]'::jsonb,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        in_reply_to TEXT,
        references_header TEXT,
        attachment_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
        source_latest_message_id TEXT NOT NULL,
        canonical_payload_hash TEXT NOT NULL,
        missing_facts JSONB NOT NULL DEFAULT '[]'::jsonb,
        safety_warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_by TEXT NOT NULL DEFAULT 'agent',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (draft_id, revision_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        draft_revision_id TEXT REFERENCES draft_revisions(id),
        action_type TEXT NOT NULL,
        bundle_json JSONB NOT NULL,
        canonical_payload_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        expires_at TIMESTAMPTZ NOT NULL,
        decided_at TIMESTAMPTZ,
        revoked_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS action_executions (
        id TEXT PRIMARY KEY,
        approval_id TEXT NOT NULL REFERENCES approvals(id),
        owner_id TEXT NOT NULL,
        mailbox TEXT NOT NULL,
        draft_revision_id TEXT REFERENCES draft_revisions(id),
        step_index INTEGER NOT NULL DEFAULT 0,
        action_type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        idempotency_key TEXT NOT NULL UNIQUE,
        rfc_message_id TEXT,
        provider_message_id TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (draft_revision_id, step_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
)


def initialize_orchestration_store(pool: ConnectionPool) -> None:
    """Create all orchestration tables and indexes idempotently."""
    with pool.connection() as connection:
        for statement in ORCHESTRATION_SCHEMA_STATEMENTS:
            connection.execute(statement)


class OrchestrationStore(Protocol):
    """Repository interface shared by Postgres and in-memory test stores."""

    def get_thread_messages(self, mailbox: str, thread_id: str, limit: int = 25) -> list[dict[str, Any]]: ...
    def get_latest_thread_message_id(self, mailbox: str, thread_id: str) -> str | None: ...
    def get_sent_voice_samples(self, mailbox: str, recipient_email: str, limit: int = 5) -> list[dict[str, Any]]: ...
    def search_local_messages(
        self,
        mailbox: str,
        *,
        query: str = "",
        sender: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...
    def get_cached_thread_analysis(
        self, owner_id: str, mailbox: str, thread_id: str, latest_message_id: str, prompt_version: str
    ) -> dict[str, Any] | None: ...
    def save_cached_thread_analysis(
        self,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        latest_message_id: str,
        prompt_version: str,
        analysis: dict[str, Any],
    ) -> None: ...
    def create_run(
        self,
        *,
        owner_id: str,
        mailbox: str,
        trigger_type: str,
        goal: str,
        budget: dict[str, Any],
        source_refs: list[dict[str, Any]],
        conversation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]: ...
    def get_run(self, owner_id: str, run_id: str) -> dict[str, Any] | None: ...
    def update_run_status(
        self,
        run_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        step_count: int | None = None,
        replan_count: int | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None: ...
    def list_run_steps(self, run_id: str) -> list[dict[str, Any]]: ...
    def record_step_started(
        self, *, run_id: str, step_index: int, step_type: str, name: str, input_payload: dict[str, Any]
    ) -> str: ...
    def record_step_completed(
        self,
        *,
        run_id: str,
        step_index: int,
        status: str,
        output_payload: dict[str, Any] | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
    ) -> None: ...
    def append_run_event(
        self, *, run_id: str, owner_id: str, event_type: str, payload: dict[str, Any]
    ) -> int: ...
    def list_run_events(
        self, *, owner_id: str, after_seq_id: int = 0, run_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]: ...
    def create_draft_revision(
        self,
        *,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        in_reply_to: str | None,
        references_header: str | None,
        attachment_refs: list[dict[str, Any]],
        source_latest_message_id: str,
        canonical_payload_hash: str,
        missing_facts: list[str],
        safety_warnings: list[dict[str, Any]],
        draft_id: str | None = None,
        created_by: str = "agent",
    ) -> dict[str, Any]: ...
    def get_draft_revision(self, owner_id: str, revision_id: str) -> dict[str, Any] | None: ...
    def revoke_pending_approvals_for_draft(self, owner_id: str, draft_id: str, reason: str) -> int: ...
    def create_approval(
        self,
        *,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        action_type: str,
        bundle: dict[str, Any],
        canonical_payload_hash: str,
        expires_at: datetime,
    ) -> dict[str, Any]: ...
    def get_approval(self, owner_id: str, approval_id: str) -> dict[str, Any] | None: ...
    def list_approvals(self, owner_id: str, status: str | None = None) -> list[dict[str, Any]]: ...
    def mark_approval_decided(
        self, *, owner_id: str, approval_id: str, status: str, revoked_reason: str | None = None
    ) -> dict[str, Any] | None: ...
    def create_action_execution(
        self,
        *,
        approval_id: str,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        step_index: int,
        action_type: str,
        idempotency_key: str,
    ) -> dict[str, Any]: ...
    def get_action_execution(self, execution_id: str) -> dict[str, Any] | None: ...
    def update_action_execution(
        self,
        execution_id: str,
        *,
        status: str,
        rfc_message_id: str | None = None,
        provider_message_id: str | None = None,
        increment_attempt: bool = False,
        last_error: str | None = None,
    ) -> dict[str, Any] | None: ...
    def write_audit_log(
        self, *, owner_id: str, event_type: str, entity_type: str, entity_id: str, details: dict[str, Any]
    ) -> str: ...


class PostgresOrchestrationStore:
    """PostgreSQL implementation backed by psycopg ConnectionPool."""

    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    def get_thread_messages(self, mailbox: str, thread_id: str, limit: int = 25) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT gmail_message_id, thread_id, sender, subject, received_at, message
                    FROM gmail_messages
                    WHERE mailbox = %s AND thread_id = %s
                    ORDER BY received_at ASC
                    LIMIT %s
                    """,
                    (mailbox.lower(), thread_id, limit),
                )
                return list(cur.fetchall())

    def get_latest_thread_message_id(self, mailbox: str, thread_id: str) -> str | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT gmail_message_id
                FROM gmail_messages
                WHERE mailbox = %s AND thread_id = %s
                ORDER BY received_at DESC
                LIMIT 1
                """,
                (mailbox.lower(), thread_id),
            ).fetchone()
            return str(row[0]) if row else None

    def get_sent_voice_samples(self, mailbox: str, recipient_email: str, limit: int = 5) -> list[dict[str, Any]]:
        target = recipient_email.strip().lower()
        domain = target.split("@", 1)[1] if "@" in target else target
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT gmail_message_id, thread_id, sender, subject, received_at, message
                    FROM gmail_messages
                    WHERE mailbox = %s
                      AND (message->'labelIds') ? 'SENT'
                      AND (
                          lower(coalesce(message::text, '')) LIKE %s
                          OR lower(coalesce(message::text, '')) LIKE %s
                      )
                    ORDER BY received_at DESC
                    LIMIT %s
                    """,
                    (mailbox.lower(), f"%{target}%", f"%@{domain}%", limit),
                )
                return list(cur.fetchall())

    def search_local_messages(
        self,
        mailbox: str,
        *,
        query: str = "",
        sender: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses = ["mailbox = %s"]
        params: list[Any] = [mailbox.lower()]
        if sender:
            clauses.append("lower(coalesce(sender, '')) LIKE %s")
            params.append(f"%{sender.strip().lower()}%")
        if since is not None:
            clauses.append("received_at >= %s")
            params.append(since)
        if query.strip():
            clauses.append(
                "(lower(coalesce(subject, '')) LIKE %s OR lower(coalesce(message->>'snippet', '')) LIKE %s)"
            )
            like = f"%{query.strip().lower()}%"
            params.extend([like, like])
        params.append(limit)
        sql = f"""
            SELECT gmail_message_id, thread_id, sender, subject, received_at, message
            FROM gmail_messages
            WHERE {' AND '.join(clauses)}
            ORDER BY received_at DESC
            LIMIT %s
        """
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())

    def get_cached_thread_analysis(
        self, owner_id: str, mailbox: str, thread_id: str, latest_message_id: str, prompt_version: str
    ) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT analysis_json
                FROM thread_analysis_cache
                WHERE owner_id = %s
                  AND mailbox = %s
                  AND thread_id = %s
                  AND latest_message_id = %s
                  AND prompt_version = %s
                """,
                (owner_id, mailbox.lower(), thread_id, latest_message_id, prompt_version),
            ).fetchone()
            return dict(row[0]) if row else None

    def save_cached_thread_analysis(
        self,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        latest_message_id: str,
        prompt_version: str,
        analysis: dict[str, Any],
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO thread_analysis_cache (
                    owner_id, mailbox, thread_id, latest_message_id, prompt_version, analysis_json
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id, mailbox, thread_id, latest_message_id, prompt_version)
                DO UPDATE SET analysis_json = EXCLUDED.analysis_json, created_at = now()
                """,
                (owner_id, mailbox.lower(), thread_id, latest_message_id, prompt_version, Jsonb(analysis)),
            )

    def create_run(
        self,
        *,
        owner_id: str,
        mailbox: str,
        trigger_type: str,
        goal: str,
        budget: dict[str, Any],
        source_refs: list[dict[str, Any]],
        conversation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        run_id = str(uuid4())
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if idempotency_key:
                    cur.execute("SELECT * FROM agent_runs WHERE idempotency_key = %s", (idempotency_key,))
                    existing = cur.fetchone()
                    if existing:
                        return dict(existing)
                cur.execute(
                    """
                    INSERT INTO agent_runs (
                        id, owner_id, mailbox, conversation_id, trigger_type, goal,
                        status, idempotency_key, budget_json, source_refs_json
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        run_id,
                        owner_id,
                        mailbox.lower(),
                        conversation_id,
                        trigger_type,
                        goal,
                        idempotency_key,
                        Jsonb(budget),
                        Jsonb(source_refs),
                    ),
                )
                return dict(cur.fetchone())

    def get_run(self, owner_id: str, run_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM agent_runs WHERE id = %s AND owner_id = %s",
                    (run_id, owner_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def update_run_status(
        self,
        run_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        step_count: int | None = None,
        replan_count: int | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                UPDATE agent_runs
                SET status = %s,
                    result_json = COALESCE(%s, result_json),
                    step_count = COALESCE(%s, step_count),
                    replan_count = COALESCE(%s, replan_count),
                    total_input_tokens = total_input_tokens + %s,
                    total_cached_tokens = total_cached_tokens + %s,
                    total_output_tokens = total_output_tokens + %s,
                    cost_usd = cost_usd + %s,
                    error_code = COALESCE(%s, error_code),
                    error_message = COALESCE(%s, error_message),
                    updated_at = now()
                WHERE id = %s
                """,
                (
                    status,
                    Jsonb(result) if result is not None else None,
                    step_count,
                    replan_count,
                    input_tokens,
                    cached_tokens,
                    output_tokens,
                    cost_usd,
                    error_code,
                    error_message,
                    run_id,
                ),
            )

    def list_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM agent_run_steps WHERE run_id = %s ORDER BY step_index ASC",
                    (run_id,),
                )
                return list(cur.fetchall())

    def record_step_started(
        self, *, run_id: str, step_index: int, step_type: str, name: str, input_payload: dict[str, Any]
    ) -> str:
        step_id = str(uuid4())
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_run_steps (id, run_id, step_index, step_type, name, status, input_json)
                VALUES (%s, %s, %s, %s, %s, 'running', %s)
                ON CONFLICT (run_id, step_index)
                DO UPDATE SET status = 'running', input_json = EXCLUDED.input_json
                """,
                (step_id, run_id, step_index, step_type, name, Jsonb(input_payload)),
            )
        return step_id

    def record_step_completed(
        self,
        *,
        run_id: str,
        step_index: int,
        status: str,
        output_payload: dict[str, Any] | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                UPDATE agent_run_steps
                SET status = %s,
                    output_json = %s,
                    model = %s,
                    prompt_version = %s,
                    input_tokens = %s,
                    cached_tokens = %s,
                    output_tokens = %s,
                    latency_ms = %s,
                    cost_usd = %s,
                    error_code = %s,
                    completed_at = now()
                WHERE run_id = %s AND step_index = %s
                """,
                (
                    status,
                    Jsonb(output_payload) if output_payload is not None else None,
                    model,
                    prompt_version,
                    input_tokens,
                    cached_tokens,
                    output_tokens,
                    latency_ms,
                    cost_usd,
                    error_code,
                    run_id,
                    step_index,
                ),
            )

    def append_run_event(
        self, *, run_id: str, owner_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO run_events (run_id, owner_id, event_type, payload_json)
                VALUES (%s, %s, %s, %s)
                RETURNING seq_id
                """,
                (run_id, owner_id, event_type, Jsonb(payload)),
            ).fetchone()
            return int(row[0])

    def list_run_events(
        self, *, owner_id: str, after_seq_id: int = 0, run_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if run_id:
                    cur.execute(
                        """
                        SELECT seq_id, run_id, owner_id, event_type, payload_json, created_at
                        FROM run_events
                        WHERE owner_id = %s AND run_id = %s AND seq_id > %s
                        ORDER BY seq_id ASC
                        LIMIT %s
                        """,
                        (owner_id, run_id, after_seq_id, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT seq_id, run_id, owner_id, event_type, payload_json, created_at
                        FROM run_events
                        WHERE owner_id = %s AND seq_id > %s
                        ORDER BY seq_id ASC
                        LIMIT %s
                        """,
                        (owner_id, after_seq_id, limit),
                    )
                return list(cur.fetchall())

    def create_draft_revision(
        self,
        *,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        in_reply_to: str | None,
        references_header: str | None,
        attachment_refs: list[dict[str, Any]],
        source_latest_message_id: str,
        canonical_payload_hash: str,
        missing_facts: list[str],
        safety_warnings: list[dict[str, Any]],
        draft_id: str | None = None,
        created_by: str = "agent",
    ) -> dict[str, Any]:
        revision_id = str(uuid4())
        target_draft_id = draft_id or str(uuid4())
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    INSERT INTO drafts (id, owner_id, mailbox, thread_id, status)
                    VALUES (%s, %s, %s, %s, 'review_required')
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (target_draft_id, owner_id, mailbox.lower(), thread_id),
                )
                cur.execute(
                    "SELECT COALESCE(MAX(revision_no), 0) AS max_rev FROM draft_revisions WHERE draft_id = %s",
                    (target_draft_id,),
                )
                next_rev = int(cur.fetchone()["max_rev"]) + 1
                cur.execute(
                    """
                    INSERT INTO draft_revisions (
                        id, draft_id, owner_id, mailbox, thread_id, revision_no,
                        to_addrs, cc_addrs, bcc_addrs, subject, body,
                        in_reply_to, references_header, attachment_refs,
                        source_latest_message_id, canonical_payload_hash,
                        missing_facts, safety_warnings, created_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        revision_id,
                        target_draft_id,
                        owner_id,
                        mailbox.lower(),
                        thread_id,
                        next_rev,
                        Jsonb(to_addrs),
                        Jsonb(cc_addrs),
                        Jsonb(bcc_addrs),
                        subject,
                        body,
                        in_reply_to,
                        references_header,
                        Jsonb(attachment_refs),
                        source_latest_message_id,
                        canonical_payload_hash,
                        Jsonb(missing_facts),
                        Jsonb(safety_warnings),
                        created_by,
                    ),
                )
                revision = dict(cur.fetchone())
                cur.execute(
                    "UPDATE drafts SET latest_revision_id = %s, updated_at = now() WHERE id = %s",
                    (revision_id, target_draft_id),
                )
                return revision

    def get_draft_revision(self, owner_id: str, revision_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM draft_revisions WHERE id = %s AND owner_id = %s",
                    (revision_id, owner_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def revoke_pending_approvals_for_draft(self, owner_id: str, draft_id: str, reason: str) -> int:
        with self.pool.connection() as conn:
            result = conn.execute(
                """
                UPDATE approvals
                SET status = 'revoked', revoked_reason = %s, decided_at = now()
                WHERE owner_id = %s
                  AND status = 'pending'
                  AND draft_revision_id IN (
                      SELECT id FROM draft_revisions WHERE draft_id = %s AND owner_id = %s
                  )
                """,
                (reason, owner_id, draft_id, owner_id),
            )
            return result.rowcount

    def create_approval(
        self,
        *,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        action_type: str,
        bundle: dict[str, Any],
        canonical_payload_hash: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        approval_id = str(uuid4())
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    INSERT INTO approvals (
                        id, owner_id, mailbox, draft_revision_id, action_type,
                        bundle_json, canonical_payload_hash, status, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)
                    RETURNING *
                    """,
                    (
                        approval_id,
                        owner_id,
                        mailbox.lower(),
                        draft_revision_id,
                        action_type,
                        Jsonb(bundle),
                        canonical_payload_hash,
                        expires_at,
                    ),
                )
                return dict(cur.fetchone())

    def get_approval(self, owner_id: str, approval_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM approvals WHERE id = %s AND owner_id = %s",
                    (approval_id, owner_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def list_approvals(self, owner_id: str, status: str | None = None) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if status:
                    cur.execute(
                        "SELECT * FROM approvals WHERE owner_id = %s AND status = %s ORDER BY created_at DESC",
                        (owner_id, status),
                    )
                else:
                    cur.execute(
                        "SELECT * FROM approvals WHERE owner_id = %s ORDER BY created_at DESC",
                        (owner_id,),
                    )
                return list(cur.fetchall())

    def mark_approval_decided(
        self, *, owner_id: str, approval_id: str, status: str, revoked_reason: str | None = None
    ) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    UPDATE approvals
                    SET status = %s, decided_at = now(), revoked_reason = COALESCE(%s, revoked_reason)
                    WHERE id = %s AND owner_id = %s AND status = 'pending'
                    RETURNING *
                    """,
                    (status, revoked_reason, approval_id, owner_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def create_action_execution(
        self,
        *,
        approval_id: str,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        step_index: int,
        action_type: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        exec_id = str(uuid4())
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM action_executions WHERE idempotency_key = %s", (idempotency_key,))
                existing = cur.fetchone()
                if existing:
                    return dict(existing)
                cur.execute(
                    """
                    INSERT INTO action_executions (
                        id, approval_id, owner_id, mailbox, draft_revision_id,
                        step_index, action_type, status, idempotency_key
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued', %s)
                    RETURNING *
                    """,
                    (
                        exec_id,
                        approval_id,
                        owner_id,
                        mailbox.lower(),
                        draft_revision_id,
                        step_index,
                        action_type,
                        idempotency_key,
                    ),
                )
                return dict(cur.fetchone())

    def get_action_execution(self, execution_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM action_executions WHERE id = %s", (execution_id,))
                row = cur.fetchone()
                return dict(row) if row else None

    def update_action_execution(
        self,
        execution_id: str,
        *,
        status: str,
        rfc_message_id: str | None = None,
        provider_message_id: str | None = None,
        increment_attempt: bool = False,
        last_error: str | None = None,
    ) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    UPDATE action_executions
                    SET status = %s,
                        rfc_message_id = COALESCE(%s, rfc_message_id),
                        provider_message_id = COALESCE(%s, provider_message_id),
                        attempt_count = attempt_count + %s,
                        last_error = COALESCE(%s, last_error),
                        updated_at = now()
                    WHERE id = %s
                    RETURNING *
                    """,
                    (
                        status,
                        rfc_message_id,
                        provider_message_id,
                        1 if increment_attempt else 0,
                        last_error,
                        execution_id,
                    ),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def write_audit_log(
        self, *, owner_id: str, event_type: str, entity_type: str, entity_id: str, details: dict[str, Any]
    ) -> str:
        audit_id = str(uuid4())
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (id, owner_id, event_type, entity_type, entity_id, details_json)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (audit_id, owner_id, event_type, entity_type, entity_id, Jsonb(details)),
            )
        return audit_id


@dataclass
class InMemoryOrchestrationStore:
    """In-memory implementation of OrchestrationStore for deterministic unit tests and offline evals."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    thread_cache: dict[tuple[str, str, str, str, str], dict[str, Any]] = field(default_factory=dict)
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    run_idempotency: dict[str, str] = field(default_factory=dict)
    run_steps: dict[str, dict[int, dict[str, Any]]] = field(default_factory=dict)
    run_events: list[dict[str, Any]] = field(default_factory=list)
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    draft_revisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    action_executions: dict[str, dict[str, Any]] = field(default_factory=dict)
    action_idempotency: dict[str, str] = field(default_factory=dict)
    audit_logs: list[dict[str, Any]] = field(default_factory=list)
    _seq: int = 0

    def add_message(
        self,
        *,
        mailbox: str,
        gmail_message_id: str,
        thread_id: str,
        sender: str,
        subject: str,
        received_at: datetime,
        message: dict[str, Any],
    ) -> None:
        self.messages.append(
            {
                "mailbox": mailbox.lower(),
                "gmail_message_id": gmail_message_id,
                "thread_id": thread_id,
                "sender": sender,
                "subject": subject,
                "received_at": received_at,
                "message": message,
            }
        )

    def get_thread_messages(self, mailbox: str, thread_id: str, limit: int = 25) -> list[dict[str, Any]]:
        rows = [
            m
            for m in self.messages
            if m["mailbox"] == mailbox.lower() and m["thread_id"] == thread_id
        ]
        rows.sort(key=lambda item: item["received_at"])
        return rows[:limit]

    def get_latest_thread_message_id(self, mailbox: str, thread_id: str) -> str | None:
        rows = self.get_thread_messages(mailbox, thread_id, limit=500)
        return str(rows[-1]["gmail_message_id"]) if rows else None

    def get_sent_voice_samples(self, mailbox: str, recipient_email: str, limit: int = 5) -> list[dict[str, Any]]:
        target = recipient_email.strip().lower()
        domain = target.split("@", 1)[1] if "@" in target else target
        matches = []
        for row in self.messages:
            if row["mailbox"] != mailbox.lower():
                continue
            labels = set(row["message"].get("labelIds") or ())
            if "SENT" not in labels:
                continue
            blob = str(row["message"]).lower()
            if target in blob or (domain and f"@{domain}" in blob):
                matches.append(row)
        matches.sort(key=lambda item: item["received_at"], reverse=True)
        return matches[:limit]

    def search_local_messages(
        self,
        mailbox: str,
        *,
        query: str = "",
        sender: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        results = []
        q = query.strip().lower()
        for row in self.messages:
            if row["mailbox"] != mailbox.lower():
                continue
            if sender and sender.strip().lower() not in (row.get("sender") or "").lower():
                continue
            if since is not None and row["received_at"] < since:
                continue
            if q:
                haystack = f"{row.get('subject') or ''} {row['message'].get('snippet') or ''}".lower()
                if q not in haystack:
                    continue
            results.append(row)
        results.sort(key=lambda item: item["received_at"], reverse=True)
        return results[:limit]

    def get_cached_thread_analysis(
        self, owner_id: str, mailbox: str, thread_id: str, latest_message_id: str, prompt_version: str
    ) -> dict[str, Any] | None:
        key = (owner_id, mailbox.lower(), thread_id, latest_message_id, prompt_version)
        val = self.thread_cache.get(key)
        return dict(val) if val is not None else None

    def save_cached_thread_analysis(
        self,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        latest_message_id: str,
        prompt_version: str,
        analysis: dict[str, Any],
    ) -> None:
        key = (owner_id, mailbox.lower(), thread_id, latest_message_id, prompt_version)
        self.thread_cache[key] = dict(analysis)

    def create_run(
        self,
        *,
        owner_id: str,
        mailbox: str,
        trigger_type: str,
        goal: str,
        budget: dict[str, Any],
        source_refs: list[dict[str, Any]],
        conversation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if idempotency_key and idempotency_key in self.run_idempotency:
            return dict(self.runs[self.run_idempotency[idempotency_key]])
        now = datetime.now(timezone.utc)
        run_id = str(uuid4())
        row = {
            "id": run_id,
            "owner_id": owner_id,
            "mailbox": mailbox.lower(),
            "conversation_id": conversation_id,
            "trigger_type": trigger_type,
            "goal": goal,
            "status": "queued",
            "idempotency_key": idempotency_key,
            "budget_json": budget,
            "source_refs_json": source_refs,
            "result_json": None,
            "step_count": 0,
            "replan_count": 0,
            "total_input_tokens": 0,
            "total_cached_tokens": 0,
            "total_output_tokens": 0,
            "cost_usd": 0.0,
            "error_code": None,
            "error_message": None,
            "created_at": now,
            "updated_at": now,
        }
        self.runs[run_id] = row
        if idempotency_key:
            self.run_idempotency[idempotency_key] = run_id
        return dict(row)

    def get_run(self, owner_id: str, run_id: str) -> dict[str, Any] | None:
        row = self.runs.get(run_id)
        if row and row["owner_id"] == owner_id:
            return dict(row)
        return None

    def update_run_status(
        self,
        run_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        step_count: int | None = None,
        replan_count: int | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        row = self.runs[run_id]
        row["status"] = status
        if result is not None:
            row["result_json"] = result
        if step_count is not None:
            row["step_count"] = step_count
        if replan_count is not None:
            row["replan_count"] = replan_count
        row["total_input_tokens"] += input_tokens
        row["total_cached_tokens"] += cached_tokens
        row["total_output_tokens"] += output_tokens
        row["cost_usd"] += cost_usd
        if error_code is not None:
            row["error_code"] = error_code
        if error_message is not None:
            row["error_message"] = error_message
        row["updated_at"] = datetime.now(timezone.utc)

    def list_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        steps = self.run_steps.get(run_id, {})
        return [dict(steps[idx]) for idx in sorted(steps)]

    def record_step_started(
        self, *, run_id: str, step_index: int, step_type: str, name: str, input_payload: dict[str, Any]
    ) -> str:
        step_id = str(uuid4())
        self.run_steps.setdefault(run_id, {})[step_index] = {
            "id": step_id,
            "run_id": run_id,
            "step_index": step_index,
            "step_type": step_type,
            "name": name,
            "status": "running",
            "input_json": input_payload,
            "output_json": None,
            "model": None,
            "prompt_version": None,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 0,
            "cost_usd": 0.0,
            "error_code": None,
            "created_at": datetime.now(timezone.utc),
            "completed_at": None,
        }
        return step_id

    def record_step_completed(
        self,
        *,
        run_id: str,
        step_index: int,
        status: str,
        output_payload: dict[str, Any] | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        cost_usd: float = 0.0,
        error_code: str | None = None,
    ) -> None:
        step = self.run_steps[run_id][step_index]
        step.update(
            {
                "status": status,
                "output_json": output_payload,
                "model": model,
                "prompt_version": prompt_version,
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "output_tokens": output_tokens,
                "latency_ms": latency_ms,
                "cost_usd": cost_usd,
                "error_code": error_code,
                "completed_at": datetime.now(timezone.utc),
            }
        )

    def append_run_event(
        self, *, run_id: str, owner_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        self._seq += 1
        self.run_events.append(
            {
                "seq_id": self._seq,
                "run_id": run_id,
                "owner_id": owner_id,
                "event_type": event_type,
                "payload_json": payload,
                "created_at": datetime.now(timezone.utc),
            }
        )
        return self._seq

    def list_run_events(
        self, *, owner_id: str, after_seq_id: int = 0, run_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        events = [
            dict(ev)
            for ev in self.run_events
            if ev["owner_id"] == owner_id
            and ev["seq_id"] > after_seq_id
            and (run_id is None or ev["run_id"] == run_id)
        ]
        return events[:limit]

    def create_draft_revision(
        self,
        *,
        owner_id: str,
        mailbox: str,
        thread_id: str,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        in_reply_to: str | None,
        references_header: str | None,
        attachment_refs: list[dict[str, Any]],
        source_latest_message_id: str,
        canonical_payload_hash: str,
        missing_facts: list[str],
        safety_warnings: list[dict[str, Any]],
        draft_id: str | None = None,
        created_by: str = "agent",
    ) -> dict[str, Any]:
        target_draft_id = draft_id or str(uuid4())
        now = datetime.now(timezone.utc)
        if target_draft_id not in self.drafts:
            self.drafts[target_draft_id] = {
                "id": target_draft_id,
                "owner_id": owner_id,
                "mailbox": mailbox.lower(),
                "thread_id": thread_id,
                "status": "review_required",
                "latest_revision_id": None,
                "created_at": now,
                "updated_at": now,
            }
        existing_revs = [
            rev["revision_no"] for rev in self.draft_revisions.values() if rev["draft_id"] == target_draft_id
        ]
        revision_id = str(uuid4())
        revision = {
            "id": revision_id,
            "draft_id": target_draft_id,
            "owner_id": owner_id,
            "mailbox": mailbox.lower(),
            "thread_id": thread_id,
            "revision_no": (max(existing_revs) if existing_revs else 0) + 1,
            "to_addrs": list(to_addrs),
            "cc_addrs": list(cc_addrs),
            "bcc_addrs": list(bcc_addrs),
            "subject": subject,
            "body": body,
            "in_reply_to": in_reply_to,
            "references_header": references_header,
            "attachment_refs": list(attachment_refs),
            "source_latest_message_id": source_latest_message_id,
            "canonical_payload_hash": canonical_payload_hash,
            "missing_facts": list(missing_facts),
            "safety_warnings": list(safety_warnings),
            "created_by": created_by,
            "created_at": now,
        }
        self.draft_revisions[revision_id] = revision
        self.drafts[target_draft_id]["latest_revision_id"] = revision_id
        self.drafts[target_draft_id]["updated_at"] = now
        return dict(revision)

    def get_draft_revision(self, owner_id: str, revision_id: str) -> dict[str, Any] | None:
        rev = self.draft_revisions.get(revision_id)
        if rev and rev["owner_id"] == owner_id:
            return dict(rev)
        return None

    def revoke_pending_approvals_for_draft(self, owner_id: str, draft_id: str, reason: str) -> int:
        rev_ids = {
            rev["id"]
            for rev in self.draft_revisions.values()
            if rev["draft_id"] == draft_id and rev["owner_id"] == owner_id
        }
        count = 0
        for approval in self.approvals.values():
            if (
                approval["owner_id"] == owner_id
                and approval["status"] == "pending"
                and approval.get("draft_revision_id") in rev_ids
            ):
                approval["status"] = "revoked"
                approval["revoked_reason"] = reason
                approval["decided_at"] = datetime.now(timezone.utc)
                count += 1
        return count

    def create_approval(
        self,
        *,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        action_type: str,
        bundle: dict[str, Any],
        canonical_payload_hash: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        approval_id = str(uuid4())
        row = {
            "id": approval_id,
            "owner_id": owner_id,
            "mailbox": mailbox.lower(),
            "draft_revision_id": draft_revision_id,
            "action_type": action_type,
            "bundle_json": bundle,
            "canonical_payload_hash": canonical_payload_hash,
            "status": "pending",
            "expires_at": expires_at,
            "decided_at": None,
            "revoked_reason": None,
            "created_at": datetime.now(timezone.utc),
        }
        self.approvals[approval_id] = row
        return dict(row)

    def get_approval(self, owner_id: str, approval_id: str) -> dict[str, Any] | None:
        row = self.approvals.get(approval_id)
        if row and row["owner_id"] == owner_id:
            return dict(row)
        return None

    def list_approvals(self, owner_id: str, status: str | None = None) -> list[dict[str, Any]]:
        rows = [
            dict(row)
            for row in self.approvals.values()
            if row["owner_id"] == owner_id and (status is None or row["status"] == status)
        ]
        rows.sort(key=lambda item: item["created_at"], reverse=True)
        return rows

    def mark_approval_decided(
        self, *, owner_id: str, approval_id: str, status: str, revoked_reason: str | None = None
    ) -> dict[str, Any] | None:
        row = self.approvals.get(approval_id)
        if not row or row["owner_id"] != owner_id or row["status"] != "pending":
            return None
        row["status"] = status
        row["decided_at"] = datetime.now(timezone.utc)
        if revoked_reason is not None:
            row["revoked_reason"] = revoked_reason
        return dict(row)

    def create_action_execution(
        self,
        *,
        approval_id: str,
        owner_id: str,
        mailbox: str,
        draft_revision_id: str | None,
        step_index: int,
        action_type: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if idempotency_key in self.action_idempotency:
            return dict(self.action_executions[self.action_idempotency[idempotency_key]])
        for existing in self.action_executions.values():
            if (
                draft_revision_id is not None
                and existing.get("draft_revision_id") == draft_revision_id
                and existing["step_index"] == step_index
            ):
                return dict(existing)
        exec_id = str(uuid4())
        now = datetime.now(timezone.utc)
        row = {
            "id": exec_id,
            "approval_id": approval_id,
            "owner_id": owner_id,
            "mailbox": mailbox.lower(),
            "draft_revision_id": draft_revision_id,
            "step_index": step_index,
            "action_type": action_type,
            "status": "queued",
            "idempotency_key": idempotency_key,
            "rfc_message_id": None,
            "provider_message_id": None,
            "attempt_count": 0,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
        }
        self.action_executions[exec_id] = row
        self.action_idempotency[idempotency_key] = exec_id
        return dict(row)

    def get_action_execution(self, execution_id: str) -> dict[str, Any] | None:
        row = self.action_executions.get(execution_id)
        return dict(row) if row else None

    def update_action_execution(
        self,
        execution_id: str,
        *,
        status: str,
        rfc_message_id: str | None = None,
        provider_message_id: str | None = None,
        increment_attempt: bool = False,
        last_error: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.action_executions.get(execution_id)
        if not row:
            return None
        row["status"] = status
        if rfc_message_id is not None:
            row["rfc_message_id"] = rfc_message_id
        if provider_message_id is not None:
            row["provider_message_id"] = provider_message_id
        if increment_attempt:
            row["attempt_count"] += 1
        if last_error is not None:
            row["last_error"] = last_error
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    def write_audit_log(
        self, *, owner_id: str, event_type: str, entity_type: str, entity_id: str, details: dict[str, Any]
    ) -> str:
        audit_id = str(uuid4())
        self.audit_logs.append(
            {
                "id": audit_id,
                "owner_id": owner_id,
                "event_type": event_type,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "details_json": details,
                "created_at": datetime.now(timezone.utc),
            }
        )
        return audit_id
