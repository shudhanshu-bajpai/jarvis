"""FastAPI v1 endpoints for Jarvis reactive agent orchestration, approvals, and SSE replay."""

from __future__ import annotations

import json
import os
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ...execution.approval_service import ApprovalError, ApprovalService
from ...orchestration.contracts import AgentInput, ExecutionBudget, SourceRef
from ...orchestration.llm_gateway import GeminiLLMGateway
from ...orchestration.policy import PolicyEngine
from ...orchestration.router import JarvisOrchestrator
from ...orchestration.store import OrchestrationStore, PostgresOrchestrationStore
from ...workers.queue import PostgresTaskQueue


router = APIRouter(prefix="/v1", tags=["orchestration"])


class ThreadAnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mailbox: str = Field(min_length=3)
    goal: str = Field(default="Summarize this thread, extract key facts, and draft a grounded reply.")
    include_draft: bool = True
    bypass_cache: bool = False
    async_mode: bool = False
    user_profile_facts: dict[str, str] = Field(default_factory=dict)


class IntentChipRefineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mailbox: str = Field(min_length=3)
    instruction: str = Field(min_length=1, max_length=500)


class InboxQARequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mailbox: str = Field(min_length=3)
    question: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    async_mode: bool = False


class ApprovalConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_payload_hash: str = Field(min_length=16, max_length=128)


class ApprovalRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="user_rejected", max_length=300)


def _resolve_owner_id(x_jarvis_owner: str | None) -> str:
    # Single-owner fallback until Phase 0.3 session auth lands.
    return (x_jarvis_owner or os.getenv("JARVIS_DEFAULT_OWNER_ID") or "owner-default").strip()


def _get_store(request: Request) -> OrchestrationStore:
    store = getattr(request.app.state, "orchestration_store", None)
    if store is not None:
        return store
    return PostgresOrchestrationStore(request.app.state.db_pool)


def _get_queue(request: Request) -> Any:
    queue = getattr(request.app.state, "task_queue", None)
    if queue is not None:
        return queue
    pool = getattr(request.app.state, "db_pool", None)
    return PostgresTaskQueue(pool) if pool is not None else None


def _get_orchestrator(request: Request) -> JarvisOrchestrator:
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is not None:
        return orch
    store = _get_store(request)
    return JarvisOrchestrator(store=store, llm=GeminiLLMGateway(), policy=PolicyEngine())


@router.post("/threads/{thread_id}/analyze")
def analyze_thread(
    thread_id: str,
    body: ThreadAnalyzeRequest,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    trigger_type = "draft_generate" if body.include_draft else "thread_inspect"
    budget = ExecutionBudget()
    source_refs = [SourceRef(kind="gmail_thread", ref_id=thread_id)]

    run = store.create_run(
        owner_id=owner_id,
        mailbox=body.mailbox,
        trigger_type=trigger_type,
        goal=body.goal,
        budget=budget.model_dump(),
        source_refs=[ref.model_dump() for ref in source_refs],
        idempotency_key=idempotency_key,
    )

    if body.async_mode:
        queue = _get_queue(request)
        if queue is None:
            raise HTTPException(status_code=503, detail="Task queue is not configured.")
        queue.enqueue(
            queue_name="agent",
            task_type="agent.run",
            owner_id=owner_id,
            payload={
                "run_id": run["id"],
                "mailbox": body.mailbox,
                "trigger_type": trigger_type,
                "goal": body.goal,
                "source_refs": [ref.model_dump() for ref in source_refs],
                "metadata": {
                    "bypass_cache": body.bypass_cache,
                    "user_profile_facts": body.user_profile_facts,
                },
            },
            idempotency_key=f"agent-run:{run['id']}",
        )
        return {"run_id": run["id"], "status": "queued"}

    orchestrator = _get_orchestrator(request)
    output = orchestrator.execute_run(
        AgentInput(
            owner_id=owner_id,
            run_id=run["id"],
            mailbox=body.mailbox,
            goal=body.goal,
            trigger_type=trigger_type,  # type: ignore[arg-type]
            source_refs=source_refs,
            budget=budget,
            metadata={
                "bypass_cache": body.bypass_cache,
                "user_profile_facts": body.user_profile_facts,
            },
        )
    )
    return {"run_id": run["id"], "output": output.model_dump(mode="json")}


@router.post("/drafts/revisions/{revision_id}/refine")
def refine_draft_revision(
    revision_id: str,
    body: IntentChipRefineRequest,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    budget = ExecutionBudget(max_steps=2, max_replans=0)
    source_refs = [SourceRef(kind="draft_revision", ref_id=revision_id)]
    run = store.create_run(
        owner_id=owner_id,
        mailbox=body.mailbox,
        trigger_type="intent_chip",
        goal=body.instruction,
        budget=budget.model_dump(),
        source_refs=[ref.model_dump() for ref in source_refs],
        idempotency_key=idempotency_key,
    )
    orchestrator = _get_orchestrator(request)
    output = orchestrator.execute_run(
        AgentInput(
            owner_id=owner_id,
            run_id=run["id"],
            mailbox=body.mailbox,
            goal=body.instruction,
            trigger_type="intent_chip",
            source_refs=source_refs,
            budget=budget,
        )
    )
    return {"run_id": run["id"], "output": output.model_dump(mode="json")}


@router.post("/chat/qa")
def ask_inbox_qa(
    body: InboxQARequest,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    budget = ExecutionBudget()
    run = store.create_run(
        owner_id=owner_id,
        mailbox=body.mailbox,
        conversation_id=body.conversation_id,
        trigger_type="chat_qa",
        goal=body.question,
        budget=budget.model_dump(),
        source_refs=[],
        idempotency_key=idempotency_key,
    )
    if body.async_mode:
        queue = _get_queue(request)
        if queue is None:
            raise HTTPException(status_code=503, detail="Task queue is not configured.")
        queue.enqueue(
            queue_name="agent",
            task_type="agent.run",
            owner_id=owner_id,
            payload={
                "run_id": run["id"],
                "mailbox": body.mailbox,
                "trigger_type": "chat_qa",
                "goal": body.question,
                "source_refs": [],
                "metadata": {},
            },
            idempotency_key=f"agent-run:{run['id']}",
        )
        return {"run_id": run["id"], "status": "queued"}

    orchestrator = _get_orchestrator(request)
    output = orchestrator.execute_run(
        AgentInput(
            owner_id=owner_id,
            run_id=run["id"],
            mailbox=body.mailbox,
            goal=body.question,
            trigger_type="chat_qa",
            budget=budget,
        )
    )
    return {"run_id": run["id"], "output": output.model_dump(mode="json")}


@router.get("/runs/{run_id}")
def get_run_timeline(
    run_id: str,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    run = store.get_run(owner_id, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Agent run not found.")
    steps = store.list_run_steps(run_id)
    return {"run": run, "steps": steps}


@router.get("/approvals")
def list_approvals(
    request: Request,
    status: Annotated[str | None, Query()] = None,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    return {"approvals": store.list_approvals(owner_id, status=status)}


@router.post("/approvals/{approval_id}/approve")
def approve_action(
    approval_id: str,
    body: ApprovalConfirmRequest,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    service = ApprovalService(store=_get_store(request), policy=PolicyEngine(), queue=_get_queue(request))
    try:
        return service.approve_and_enqueue(
            owner_id=owner_id,
            approval_id=approval_id,
            expected_payload_hash=body.canonical_payload_hash,
            idempotency_key=idempotency_key,
        )
    except ApprovalError as error:
        status_code = 404 if error.code == "APPROVAL_NOT_FOUND" else 409
        raise HTTPException(status_code=status_code, detail={"code": error.code, "message": error.message}) from error


@router.post("/approvals/{approval_id}/reject")
def reject_action(
    approval_id: str,
    body: ApprovalRejectRequest,
    request: Request,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    owner_id = _resolve_owner_id(x_jarvis_owner)
    service = ApprovalService(store=_get_store(request), policy=PolicyEngine(), queue=_get_queue(request))
    try:
        return {"approval": service.reject_approval(owner_id=owner_id, approval_id=approval_id, reason=body.reason)}
    except ApprovalError as error:
        raise HTTPException(status_code=409, detail={"code": error.code, "message": error.message}) from error


@router.get("/events/stream")
def stream_run_events(
    request: Request,
    run_id: Annotated[str | None, Query()] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    after_seq_id: Annotated[int, Query(ge=0)] = 0,
    x_jarvis_owner: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """Replay monotonic SSE events cleanly across reconnects using Last-Event-ID."""
    owner_id = _resolve_owner_id(x_jarvis_owner)
    store = _get_store(request)
    cursor = after_seq_id
    if last_event_id and last_event_id.isdigit():
        cursor = max(cursor, int(last_event_id))

    events = store.list_run_events(owner_id=owner_id, after_seq_id=cursor, run_id=run_id, limit=200)

    def event_generator():
        for ev in events:
            payload = json.dumps(ev["payload_json"], default=str)
            yield f"id: {ev['seq_id']}\nevent: {ev['event_type']}\ndata: {payload}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")
