"""Typed Pydantic contracts for Jarvis agent orchestration.

Server code constructs `AgentInput` (including owner identity, authorized tools,
and execution budgets). Models only produce bounded structured outputs validated
against these schemas.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


TriggerType = Literal[
    "thread_inspect",
    "draft_generate",
    "intent_chip",
    "chat_qa",
    "bundle_plan",
]

RunStatus = Literal[
    "queued",
    "running",
    "waiting_approval",
    "completed",
    "partial",
    "failed",
    "cancelled",
]

ToolClass = Literal["read_only", "propose_write"]

ToolErrorCode = Literal[
    "AUTH_RECONNECT_REQUIRED",
    "PERMISSION_DENIED",
    "RATE_LIMITED",
    "SOURCE_CHANGED",
    "VALIDATION_FAILED",
    "TIMEOUT",
    "OUTCOME_UNKNOWN",
    "INTERNAL_ERROR",
]


class SourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["gmail_thread", "gmail_message", "drive_file", "calendar_event", "draft_revision"]
    ref_id: str = Field(min_length=1, max_length=256)
    version: str | None = None


class ExecutionBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = Field(default=8, ge=1, le=20)
    max_replans: int = Field(default=2, ge=0, le=5)
    max_tokens: int = Field(default=24_000, ge=1_000, le=200_000)
    timeout_seconds: int = Field(default=45, ge=5, le=300)


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    mailbox: str = Field(min_length=3)
    goal: str = Field(min_length=1, max_length=4_000)
    trigger_type: TriggerType
    authorized_tools: tuple[str, ...] = ()
    source_refs: list[SourceRef] = Field(default_factory=list)
    budget: ExecutionBudget = Field(default_factory=ExecutionBudget)
    context_version: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class EvidenceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_kind: Literal["gmail_message", "drive_file", "calendar_event"] = "gmail_message"
    source_id: str
    quote: str = Field(min_length=1, max_length=500)
    claim: str = Field(min_length=1, max_length=500)
    verified: bool = False


class SafetyWarning(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    severity: Literal["info", "warning", "high"]
    message: str
    blocking: bool = False


class IntentChip(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str = Field(min_length=1, max_length=80)
    instruction: str = Field(min_length=1, max_length=400)


class ExtractedFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    value: str | None = None
    confidence: Literal["high", "medium", "uncertain"] = "medium"
    source_message_id: str | None = None
    evidence_quote: str | None = None


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: Literal["gmail.send_reply", "calendar.create_hold", "drive.attach_file", "reminder.create"]
    summary: str
    payload: dict[str, Any]
    draft_revision_id: str | None = None
    canonical_payload_hash: str | None = None
    requires_approval: bool = True


class UsageMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    model: str | None = None


class AgentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed", "waiting_approval", "needs_input", "partial", "blocked"]
    summary: str
    categories: list[str] = Field(default_factory=list)
    response_needed: Literal["yes", "no", "uncertain"] = "uncertain"
    priority_score: int = Field(default=0, ge=0, le=100)
    priority_reasons: list[str] = Field(default_factory=list)
    extracted_facts: list[ExtractedFact] = Field(default_factory=list)
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    missing_facts: list[str] = Field(default_factory=list)
    proposed_actions: list[ProposedAction] = Field(default_factory=list)
    intent_chips: list[IntentChip] = Field(default_factory=list)
    safety_warnings: list[SafetyWarning] = Field(default_factory=list)
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    cached: bool = False


class ThreadAnalysisLLMOutput(BaseModel):
    """Structured output contract expected from Gemini for thread analysis & drafting."""

    model_config = ConfigDict(extra="forbid")

    summary: str
    categories: list[
        Literal[
            "recruitment",
            "interview",
            "offer",
            "rejection",
            "urgent",
            "personal",
            "newsletter",
            "notification",
            "other",
        ]
    ] = Field(default_factory=lambda: ["other"])
    response_needed: Literal["yes", "no", "uncertain"] = "uncertain"
    extracted_facts: list[ExtractedFact] = Field(default_factory=list)
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    missing_facts: list[str] = Field(default_factory=list)
    draft_subject: str | None = None
    draft_body: str | None = None
    intent_chips: list[IntentChip] = Field(default_factory=list)
    incoming_warnings: list[SafetyWarning] = Field(default_factory=list)


class DraftRevisionLLMOutput(BaseModel):
    """Structured output for one-click intent-chip draft revisions."""

    model_config = ConfigDict(extra="forbid")

    draft_subject: str
    draft_body: str
    missing_facts: list[str] = Field(default_factory=list)
    rationale: str = ""


class QAAnswerLLMOutput(BaseModel):
    """Structured output for on-demand Inbox Q&A."""

    model_config = ConfigDict(extra="forbid")

    answer: str
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    follow_up_suggestions: list[str] = Field(default_factory=list)


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_index: int
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[int] = Field(default_factory=list)
    rationale: str = ""


class PlannerLLMOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[PlanStep] = Field(default_factory=list)
    direct_answer: str | None = None
    needs_replan: bool = False


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_name: str
    status: Literal["ok", "error"]
    data: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[SourceRef] = Field(default_factory=list)
    freshness: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    truncated: bool = False
    offload_ref: str | None = None
    error_code: ToolErrorCode | None = None
    error_message: str | None = None
