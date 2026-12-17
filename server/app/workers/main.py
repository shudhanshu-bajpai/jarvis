"""Durable worker process entrypoint for Jarvis (`sync`, `agent`, `executor` queues).

Run with:
    python -m app.workers.main --queue agent
    python -m app.workers.main --queue executor
    python -m app.workers.main --queue sync
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import time
from typing import Any

from google.auth.transport.requests import AuthorizedSession

from ..core.config import get_database_url
from ..execution.action_executor import AuthorizedGmailSendTransport, PrivilegedActionExecutor
from ..gmail_integrations.gmail_events import initialize_gmail_event_store
from ..gmail_integrations.pool import open_pool
from ..gmail_sync import initialize_gmail_message_store, load_gmail_credentials, sync_gmail_messages
from ..orchestration.contracts import AgentInput, ExecutionBudget, SourceRef
from ..orchestration.llm_gateway import GeminiLLMGateway
from ..orchestration.policy import PolicyEngine
from ..orchestration.router import JarvisOrchestrator
from ..orchestration.store import PostgresOrchestrationStore, initialize_orchestration_store
from .queue import PostgresTaskQueue, QueueName, WorkerTask


logger = logging.getLogger(__name__)


def process_single_task(
    *,
    task: WorkerTask,
    store: Any,
    orchestrator: JarvisOrchestrator,
    executor: PrivilegedActionExecutor,
    pool: Any = None,
) -> None:
    if task.task_type == "agent.run":
        payload = task.payload
        source_refs = [SourceRef.model_validate(ref) for ref in payload.get("source_refs") or ()]
        agent_input = AgentInput(
            owner_id=task.owner_id,
            run_id=str(payload["run_id"]),
            mailbox=str(payload["mailbox"]),
            goal=str(payload["goal"]),
            trigger_type=payload["trigger_type"],
            source_refs=source_refs,
            budget=ExecutionBudget.model_validate(payload.get("budget") or {}),
            metadata=dict(payload.get("metadata") or {}),
        )
        orchestrator.execute_run(agent_input)
        return

    if task.task_type == "action.execute":
        executor.execute(str(task.payload["execution_id"]))
        return

    if task.task_type == "gmail.sync" and pool is not None:
        credentials = load_gmail_credentials()
        if credentials is None:
            raise RuntimeError("No Gmail credentials available for sync.")
        with AuthorizedSession(credentials, refresh_timeout=15) as session:
            sync_gmail_messages(
                pool,
                session,
                expected_mailbox=task.payload.get("mailbox"),
                wait_for_lock=True,
            )
        return

    raise ValueError(f"Unsupported task_type: {task.task_type}")


def run_worker_loop(queue_name: QueueName, poll_seconds: float = 1.0, lease_seconds: int = 60) -> None:
    worker_id = f"{socket.gethostname()}-{os.getpid()}-{queue_name}"
    pool = open_pool(get_database_url())
    try:
        initialize_gmail_event_store(pool)
        initialize_gmail_message_store(pool)
        initialize_orchestration_store(pool)

        store = PostgresOrchestrationStore(pool)
        queue = PostgresTaskQueue(pool)
        policy = PolicyEngine()
        orchestrator = JarvisOrchestrator(store=store, llm=GeminiLLMGateway(), policy=policy)

        credentials = load_gmail_credentials()
        transport = (
            AuthorizedGmailSendTransport(AuthorizedSession(credentials, refresh_timeout=15))
            if credentials is not None
            else None
        )
        executor = PrivilegedActionExecutor(store=store, policy=policy, gmail_transport=transport)

        last_sweep = 0.0
        logger.info("Jarvis worker %s started on queue=%s", worker_id, queue_name)
        while True:
            now = time.monotonic()
            if now - last_sweep >= 30.0:
                requeued, dlq = queue.sweep_expired_leases()
                if requeued or dlq:
                    logger.warning("Lease sweeper: requeued=%d dead_lettered=%d", requeued, dlq)
                last_sweep = now

            task = queue.claim_next(queue_name=queue_name, worker_id=worker_id, lease_seconds=lease_seconds)
            if task is None:
                time.sleep(poll_seconds)
                continue

            try:
                process_single_task(
                    task=task,
                    store=store,
                    orchestrator=orchestrator,
                    executor=executor,
                    pool=pool,
                )
                queue.complete(task_id=task.id, worker_id=worker_id)
            except Exception as error:
                retryable = task.task_type != "action.execute"
                outcome = queue.fail(
                    task_id=task.id,
                    worker_id=worker_id,
                    error=f"{type(error).__name__}: {error}",
                    retryable=retryable,
                )
                logger.exception("Task %s (%s) failed -> %s", task.id, task.task_type, outcome)
    finally:
        pool.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Run a Jarvis durable queue worker.")
    parser.add_argument("--queue", choices=("sync", "agent", "executor"), default="agent")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()
    run_worker_loop(args.queue, poll_seconds=args.poll_seconds)
