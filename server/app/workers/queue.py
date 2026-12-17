"""PostgreSQL durable leased task queue (FOR UPDATE SKIP LOCKED).

Separates ingestion (`sync`), agent reasoning (`agent`), and privileged writes
(`executor`) into independent queues so slow LLM calls never starve mail sync
or approved sends.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


QueueName = Literal["sync", "agent", "executor"]


@dataclass(frozen=True)
class WorkerTask:
    id: str
    queue_name: str
    task_type: str
    owner_id: str
    payload: dict[str, Any]
    status: str
    attempt_count: int
    max_attempts: int
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    idempotency_key: str | None = None


def compute_backoff_seconds(attempt: int, base_seconds: int = 5, max_seconds: int = 300) -> int:
    return min(max_seconds, base_seconds * (2 ** max(0, attempt - 1)))


class PostgresTaskQueue:
    """Transactional Postgres job queue with leases, heartbeats, and DLQ sweeping."""

    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    def enqueue(
        self,
        *,
        queue_name: QueueName,
        task_type: str,
        owner_id: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        max_attempts: int = 5,
        delay_seconds: int = 0,
    ) -> WorkerTask:
        task_id = str(uuid4())
        available_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if idempotency_key:
                    cur.execute("SELECT * FROM worker_tasks WHERE idempotency_key = %s", (idempotency_key,))
                    existing = cur.fetchone()
                    if existing:
                        return self._to_task(existing)
                cur.execute(
                    """
                    INSERT INTO worker_tasks (
                        id, queue_name, task_type, owner_id, idempotency_key,
                        payload, status, max_attempts, available_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s)
                    RETURNING *
                    """,
                    (
                        task_id,
                        queue_name,
                        task_type,
                        owner_id,
                        idempotency_key,
                        Jsonb(payload),
                        max_attempts,
                        available_at,
                    ),
                )
                return self._to_task(cur.fetchone())

    def claim_next(
        self,
        *,
        queue_name: QueueName,
        worker_id: str,
        lease_seconds: int = 60,
    ) -> WorkerTask | None:
        lease_until = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    WITH next_job AS (
                        SELECT id
                        FROM worker_tasks
                        WHERE queue_name = %s
                          AND status = 'queued'
                          AND available_at <= now()
                        ORDER BY available_at ASC, created_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE worker_tasks AS wt
                    SET status = 'leased',
                        lease_owner = %s,
                        lease_expires_at = %s,
                        attempt_count = wt.attempt_count + 1,
                        updated_at = now()
                    FROM next_job
                    WHERE wt.id = next_job.id
                    RETURNING wt.*
                    """,
                    (queue_name, worker_id, lease_until),
                )
                row = cur.fetchone()
                return self._to_task(row) if row else None

    def heartbeat(self, *, task_id: str, worker_id: str, lease_seconds: int = 60) -> bool:
        lease_until = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        with self.pool.connection() as conn:
            result = conn.execute(
                """
                UPDATE worker_tasks
                SET lease_expires_at = %s, updated_at = now()
                WHERE id = %s AND status = 'leased' AND lease_owner = %s
                """,
                (lease_until, task_id, worker_id),
            )
            return result.rowcount == 1

    def complete(self, *, task_id: str, worker_id: str) -> bool:
        with self.pool.connection() as conn:
            result = conn.execute(
                """
                UPDATE worker_tasks
                SET status = 'completed', lease_owner = NULL, lease_expires_at = NULL, updated_at = now()
                WHERE id = %s AND lease_owner = %s
                """,
                (task_id, worker_id),
            )
            return result.rowcount == 1

    def fail(
        self,
        *,
        task_id: str,
        worker_id: str,
        error: str,
        retryable: bool = True,
    ) -> str:
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT attempt_count, max_attempts FROM worker_tasks WHERE id = %s AND lease_owner = %s",
                    (task_id, worker_id),
                )
                row = cur.fetchone()
                if not row:
                    return "missing"
                attempts = int(row["attempt_count"])
                max_attempts = int(row["max_attempts"])
                if not retryable or attempts >= max_attempts:
                    cur.execute(
                        """
                        UPDATE worker_tasks
                        SET status = 'dead_letter',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            last_error = %s,
                            updated_at = now()
                        WHERE id = %s
                        """,
                        (error[:2000], task_id),
                    )
                    return "dead_letter"
                backoff = compute_backoff_seconds(attempts)
                next_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
                cur.execute(
                    """
                    UPDATE worker_tasks
                    SET status = 'queued',
                        available_at = %s,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        last_error = %s,
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (next_at, error[:2000], task_id),
                )
                return "requeued"

    def sweep_expired_leases(self) -> tuple[int, int]:
        """Requeue expired leases under max_attempts and dead-letter exhausted tasks."""
        with self.pool.connection() as conn:
            requeued = conn.execute(
                """
                UPDATE worker_tasks
                SET status = 'queued',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    available_at = now(),
                    last_error = COALESCE(last_error, 'worker lease expired'),
                    updated_at = now()
                WHERE status = 'leased'
                  AND lease_expires_at < now()
                  AND attempt_count < max_attempts
                """
            ).rowcount
            dead_lettered = conn.execute(
                """
                UPDATE worker_tasks
                SET status = 'dead_letter',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error = COALESCE(last_error, 'worker lease expired after max attempts'),
                    updated_at = now()
                WHERE status = 'leased'
                  AND lease_expires_at < now()
                  AND attempt_count >= max_attempts
                """
            ).rowcount
            return requeued, dead_lettered

    @staticmethod
    def _to_task(row: dict[str, Any]) -> WorkerTask:
        return WorkerTask(
            id=str(row["id"]),
            queue_name=str(row["queue_name"]),
            task_type=str(row["task_type"]),
            owner_id=str(row["owner_id"]),
            payload=dict(row["payload"]),
            status=str(row["status"]),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]),
            lease_owner=row.get("lease_owner"),
            lease_expires_at=row.get("lease_expires_at"),
            idempotency_key=row.get("idempotency_key"),
        )


@dataclass
class InMemoryTaskQueue:
    """In-memory equivalent of PostgresTaskQueue for unit tests and crash-recovery simulations."""

    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    idempotency: dict[str, str] = field(default_factory=dict)

    def enqueue(
        self,
        *,
        queue_name: QueueName,
        task_type: str,
        owner_id: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        max_attempts: int = 5,
        delay_seconds: int = 0,
    ) -> WorkerTask:
        if idempotency_key and idempotency_key in self.idempotency:
            return PostgresTaskQueue._to_task(self.tasks[self.idempotency[idempotency_key]])
        now = datetime.now(timezone.utc)
        task_id = str(uuid4())
        row = {
            "id": task_id,
            "queue_name": queue_name,
            "task_type": task_type,
            "owner_id": owner_id,
            "idempotency_key": idempotency_key,
            "payload": dict(payload),
            "status": "queued",
            "attempt_count": 0,
            "max_attempts": max_attempts,
            "available_at": now + timedelta(seconds=delay_seconds),
            "lease_owner": None,
            "lease_expires_at": None,
            "last_error": None,
            "created_at": now,
        }
        self.tasks[task_id] = row
        if idempotency_key:
            self.idempotency[idempotency_key] = task_id
        return PostgresTaskQueue._to_task(row)

    def claim_next(
        self,
        *,
        queue_name: QueueName,
        worker_id: str,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> WorkerTask | None:
        current = now or datetime.now(timezone.utc)
        candidates = [
            row
            for row in self.tasks.values()
            if row["queue_name"] == queue_name
            and row["status"] == "queued"
            and row["available_at"] <= current
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item["available_at"], item["created_at"]))
        row = candidates[0]
        row["status"] = "leased"
        row["lease_owner"] = worker_id
        row["lease_expires_at"] = current + timedelta(seconds=lease_seconds)
        row["attempt_count"] += 1
        return PostgresTaskQueue._to_task(row)

    def heartbeat(
        self, *, task_id: str, worker_id: str, lease_seconds: int = 60, now: datetime | None = None
    ) -> bool:
        row = self.tasks.get(task_id)
        if not row or row["status"] != "leased" or row["lease_owner"] != worker_id:
            return False
        current = now or datetime.now(timezone.utc)
        row["lease_expires_at"] = current + timedelta(seconds=lease_seconds)
        return True

    def complete(self, *, task_id: str, worker_id: str) -> bool:
        row = self.tasks.get(task_id)
        if not row or row["lease_owner"] != worker_id:
            return False
        row["status"] = "completed"
        row["lease_owner"] = None
        row["lease_expires_at"] = None
        return True

    def fail(
        self, *, task_id: str, worker_id: str, error: str, retryable: bool = True, now: datetime | None = None
    ) -> str:
        row = self.tasks.get(task_id)
        if not row or row["lease_owner"] != worker_id:
            return "missing"
        current = now or datetime.now(timezone.utc)
        row["lease_owner"] = None
        row["lease_expires_at"] = None
        row["last_error"] = error
        if not retryable or row["attempt_count"] >= row["max_attempts"]:
            row["status"] = "dead_letter"
            return "dead_letter"
        row["status"] = "queued"
        row["available_at"] = current + timedelta(seconds=compute_backoff_seconds(row["attempt_count"]))
        return "requeued"

    def sweep_expired_leases(self, now: datetime | None = None) -> tuple[int, int]:
        current = now or datetime.now(timezone.utc)
        requeued = 0
        dead_lettered = 0
        for row in self.tasks.values():
            if row["status"] == "leased" and row["lease_expires_at"] and row["lease_expires_at"] < current:
                row["lease_owner"] = None
                row["lease_expires_at"] = None
                if row["attempt_count"] < row["max_attempts"]:
                    row["status"] = "queued"
                    row["available_at"] = current
                    requeued += 1
                else:
                    row["status"] = "dead_letter"
                    dead_lettered += 1
        return requeued, dead_lettered
