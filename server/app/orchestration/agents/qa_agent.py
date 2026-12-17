"""Default read/propose email tools and On-Demand Inbox Q&A synthesis."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import SourceRef, ToolResult
from ..mime_cleaner import clean_gmail_message
from ..policy import PolicyEngine
from ..registry import RegisteredTool, ToolExecutionContext, ToolRegistry
from ..store import OrchestrationStore


class ReadThreadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(min_length=1, max_length=256)
    limit: int = Field(default=15, ge=1, le=30)


class SearchLocalMailArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(default="", max_length=200)
    sender: str | None = Field(default=None, max_length=200)
    days_back: int = Field(default=14, ge=1, le=90)
    limit: int = Field(default=15, ge=1, le=30)


class GetVoiceSamplesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient_email: str = Field(min_length=3, max_length=256)
    limit: int = Field(default=5, ge=1, le=10)


def register_default_email_tools(
    registry: ToolRegistry,
    *,
    store: OrchestrationStore,
    policy: PolicyEngine,
) -> None:
    """Register strictly read-only email tools in the orchestration registry."""

    def read_thread_handler(args: BaseModel, ctx: ToolExecutionContext) -> ToolResult:
        assert isinstance(args, ReadThreadArgs)
        rows = store.get_thread_messages(ctx.mailbox, args.thread_id, limit=args.limit)
        cleaned = [clean_gmail_message(row["message"]) for row in rows]
        privacy = policy.evaluate_privacy_vault(cleaned)
        if not privacy.allowed_for_llm:
            return ToolResult(
                tool_name="email.read_thread",
                status="error",
                error_code="PERMISSION_DENIED",
                error_message=privacy.reason or "Blocked by Privacy Vault.",
            )
        items = [
            {
                "message_id": msg.message_id,
                "sender": msg.sender,
                "date": msg.date_header,
                "subject": msg.subject,
                "is_sent": msg.is_sent,
                "text": policy.scrub_pii(msg.cleaned_text)[:1500],
            }
            for msg in cleaned
        ]
        return ToolResult(
            tool_name="email.read_thread",
            status="ok",
            data={"thread_id": args.thread_id, "messages": items},
            evidence_refs=[SourceRef(kind="gmail_message", ref_id=m.message_id) for m in cleaned],
        )

    def search_local_handler(args: BaseModel, ctx: ToolExecutionContext) -> ToolResult:
        assert isinstance(args, SearchLocalMailArgs)
        since = datetime.now(timezone.utc) - timedelta(days=args.days_back)
        rows = store.search_local_messages(
            ctx.mailbox,
            query=args.query,
            sender=args.sender,
            since=since,
            limit=args.limit,
        )
        matches: list[dict[str, Any]] = []
        refs: list[SourceRef] = []
        skipped_private = 0
        for row in rows:
            cleaned = clean_gmail_message(row["message"])
            if not policy.evaluate_privacy_vault([cleaned]).allowed_for_llm:
                skipped_private += 1
                continue
            matches.append(
                {
                    "message_id": cleaned.message_id,
                    "thread_id": cleaned.thread_id,
                    "sender": cleaned.sender,
                    "subject": cleaned.subject,
                    "date": cleaned.date_header,
                    "is_sent": cleaned.is_sent,
                    "excerpt": policy.scrub_pii(cleaned.cleaned_text)[:400],
                }
            )
            refs.append(SourceRef(kind="gmail_message", ref_id=cleaned.message_id))
        return ToolResult(
            tool_name="email.search_local",
            status="ok",
            data={"matches": matches, "count": len(matches), "skipped_private": skipped_private},
            evidence_refs=refs,
        )

    def voice_samples_handler(args: BaseModel, ctx: ToolExecutionContext) -> ToolResult:
        assert isinstance(args, GetVoiceSamplesArgs)
        rows = store.get_sent_voice_samples(ctx.mailbox, args.recipient_email, limit=args.limit)
        samples = []
        for row in rows:
            cleaned = clean_gmail_message(row["message"])
            samples.append(
                {
                    "message_id": cleaned.message_id,
                    "subject": cleaned.subject,
                    "excerpt": policy.scrub_pii(cleaned.cleaned_text)[:600],
                }
            )
        return ToolResult(
            tool_name="email.get_voice_samples",
            status="ok",
            data={"recipient": args.recipient_email, "samples": samples},
        )

    registry.register(
        RegisteredTool(
            name="email.read_thread",
            version="1.0",
            description="Read cleaned messages from a local synced Gmail thread.",
            tool_class="read_only",
            input_schema=ReadThreadArgs,
            handler=read_thread_handler,
            timeout_seconds=5.0,
        )
    )
    registry.register(
        RegisteredTool(
            name="email.search_local",
            version="1.0",
            description="Search synced local Gmail messages by keyword, sender, and time window.",
            tool_class="read_only",
            input_schema=SearchLocalMailArgs,
            handler=search_local_handler,
            timeout_seconds=5.0,
        )
    )
    registry.register(
        RegisteredTool(
            name="email.get_voice_samples",
            version="1.0",
            description="Retrieve recent SENT emails to a recipient/domain to match the user's writing voice.",
            tool_class="read_only",
            input_schema=GetVoiceSamplesArgs,
            handler=voice_samples_handler,
            timeout_seconds=3.0,
        )
    )
