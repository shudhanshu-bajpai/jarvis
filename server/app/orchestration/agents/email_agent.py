"""Reactive Email Agent: thread analysis, grounded reply drafting, and intent-chip revisions.

Zero background LLM tokens: runs only on demand and caches analysis in
`thread_analysis_cache` keyed by `(owner_id, mailbox, thread_id, latest_message_id, prompt_version)`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..context_builder import ContextBuilder
from ..contracts import (
    AgentInput,
    AgentOutput,
    DraftRevisionLLMOutput,
    IntentChip,
    ProposedAction,
    SafetyWarning,
    ThreadAnalysisLLMOutput,
)
from ..hashing import build_reply_payload, compute_canonical_payload_hash
from ..llm_gateway import LLMGateway
from ..mime_cleaner import CleanedMessage, clean_gmail_message
from ..policy import PolicyEngine, extract_email_address
from ..store import OrchestrationStore


EMAIL_PROMPT_VERSION = "email_v1"

DEFAULT_INTENT_CHIPS: tuple[IntentChip, ...] = (
    IntentChip(id="shorter", label="Shorter & more casual", instruction="Make the reply shorter and more casual."),
    IntentChip(id="clarify", label="Ask clarifying questions", instruction="Ask for missing details before committing."),
    IntentChip(id="decline", label="Politely decline", instruction="Politely decline while keeping the relationship warm."),
)


def compute_priority(
    *,
    categories: list[str],
    response_needed: str,
    extracted_facts: list[Any],
    latest_sender: str,
    policy: PolicyEngine,
) -> tuple[int, list[str]]:
    """Deterministic priority score capped at 100 with explainable reasons."""
    score = 0
    reasons: list[str] = []
    if any(fact.key.lower() in {"deadline", "interview_date", "due_date"} and fact.value for fact in extracted_facts):
        score += 40
        reasons.append("Verified deadline or schedule date detected (+40)")
    if response_needed == "yes":
        score += 25
        reasons.append("Direct response needed (+25)")
    if any(cat in {"recruitment", "interview", "offer", "urgent"} for cat in categories):
        score += 20
        reasons.append("High-value category (recruitment/interview/offer/urgent) (+20)")
    if any(vip.lower() in latest_sender.lower() for vip in policy.vip_senders):
        score += 15
        reasons.append("Owner-defined VIP sender (+15)")
    return min(100, score), reasons


class EmailAgent:
    """Single-domain email intelligence & grounded drafting agent."""

    def __init__(
        self,
        *,
        store: OrchestrationStore,
        policy: PolicyEngine,
        context_builder: ContextBuilder,
        llm: LLMGateway,
        prompt_version: str = EMAIL_PROMPT_VERSION,
    ) -> None:
        self.store = store
        self.policy = policy
        self.context_builder = context_builder
        self.llm = llm
        self.prompt_version = prompt_version

    def analyze_and_draft(self, agent_input: AgentInput, *, include_draft: bool = True) -> AgentOutput:
        thread_ref = next((ref for ref in agent_input.source_refs if ref.kind == "gmail_thread"), None)
        if thread_ref is None:
            return AgentOutput(
                status="needs_input",
                summary="No gmail_thread reference was provided.",
                missing_facts=["thread_id"],
            )

        raw_rows = self.store.get_thread_messages(agent_input.mailbox, thread_ref.ref_id)
        if not raw_rows:
            return AgentOutput(
                status="needs_input",
                summary=f"Thread {thread_ref.ref_id} was not found in local synced mail.",
                missing_facts=["synced_thread_messages"],
            )

        cleaned_messages = [clean_gmail_message(row["message"]) for row in raw_rows]
        latest_msg = cleaned_messages[-1]

        # 1. Privacy Vault short-circuit (0 LLM tokens).
        privacy = self.policy.evaluate_privacy_vault(cleaned_messages)
        if not privacy.allowed_for_llm:
            warning = SafetyWarning(
                code="PRIVACY_VAULT_BLOCKED",
                severity="high",
                message=privacy.reason or "Blocked by Privacy Vault.",
                blocking=True,
            )
            self.store.append_run_event(
                run_id=agent_input.run_id,
                owner_id=agent_input.owner_id,
                event_type="privacy_blocked",
                payload={"rule": privacy.matched_rule, "reason": privacy.reason},
            )
            return AgentOutput(
                status="blocked",
                summary=(
                    f"Handled locally without cloud LLM ({privacy.matched_rule}): "
                    f"subject '{latest_msg.subject}' from {latest_msg.sender}."
                ),
                categories=["notification"],
                response_needed="no",
                safety_warnings=[warning],
            )

        # 2. Cache hit check by latest_message_id (0 LLM tokens on re-open).
        if not agent_input.metadata.get("bypass_cache"):
            cached = self.store.get_cached_thread_analysis(
                agent_input.owner_id,
                agent_input.mailbox,
                thread_ref.ref_id,
                latest_msg.message_id,
                self.prompt_version,
            )
            if cached is not None:
                self.store.append_run_event(
                    run_id=agent_input.run_id,
                    owner_id=agent_input.owner_id,
                    event_type="cache_hit",
                    payload={"thread_id": thread_ref.ref_id, "latest_message_id": latest_msg.message_id},
                )
                cached_output = AgentOutput.model_validate(cached)
                return cached_output.model_copy(update={"cached": True})

        # 3. Deterministic incoming security check + per-relationship SENT voice lookup.
        incoming_warnings = self.policy.detect_incoming_threats(cleaned_messages)
        primary_counterparty = self._find_counterparty_email(cleaned_messages, agent_input.mailbox)
        voice_rows = (
            self.store.get_sent_voice_samples(agent_input.mailbox, primary_counterparty, limit=5)
            if primary_counterparty
            else []
        )
        voice_samples = [clean_gmail_message(row["message"]) for row in voice_rows]

        packet = self.context_builder.build_thread_context(
            owner_mailbox=agent_input.mailbox,
            thread_id=thread_ref.ref_id,
            messages=cleaned_messages,
            voice_samples=voice_samples,
            goal=agent_input.goal,
            max_context_tokens=min(12_000, agent_input.budget.max_tokens // 2),
            user_profile_facts=agent_input.metadata.get("user_profile_facts"),
        )

        # Checkpoint step 0: context & LLM call.
        self.store.record_step_started(
            run_id=agent_input.run_id,
            step_index=0,
            step_type="llm",
            name="email.analyze_and_draft",
            input_payload={
                "thread_id": thread_ref.ref_id,
                "latest_message_id": latest_msg.message_id,
                "voice_samples": len(voice_samples),
                "context_fingerprint": packet.context_fingerprint,
            },
        )
        self.store.append_run_event(
            run_id=agent_input.run_id,
            owner_id=agent_input.owner_id,
            event_type="step_started",
            payload={"step": "email.analyze_and_draft", "voice_samples": len(voice_samples)},
        )

        # Tiering: strong model when generating a final reply draft, fast model for inspection only.
        tier = "strong" if include_draft else "fast"
        llm_result = self.llm.generate_structured(
            tier=tier,
            system_prompt=packet.system_prefix,
            user_prompt=packet.dynamic_prompt,
            response_model=ThreadAnalysisLLMOutput,
        )
        parsed = llm_result.parsed
        assert isinstance(parsed, ThreadAnalysisLLMOutput)

        # Programmatically verify every cited evidence span against cleaned thread text.
        verified_evidence = self.policy.verify_evidence_spans(parsed.evidence, cleaned_messages)
        priority_score, priority_reasons = compute_priority(
            categories=list(parsed.categories),
            response_needed=parsed.response_needed,
            extracted_facts=parsed.extracted_facts,
            latest_sender=latest_msg.sender,
            policy=self.policy,
        )

        all_warnings = [*incoming_warnings, *parsed.incoming_warnings]
        proposed_actions: list[ProposedAction] = []
        status: str = "completed"

        # 4. If a draft reply was produced, persist an immutable draft_revision + pending approval.
        if include_draft and parsed.draft_body:
            to_addrs = [primary_counterparty] if primary_counterparty else []
            reply_subject = parsed.draft_subject or self._reply_subject(latest_msg.subject)
            pre_send_warnings = self.policy.run_pre_send_guard(
                to_addrs=to_addrs,
                cc_addrs=[],
                bcc_addrs=[],
                body=parsed.draft_body,
                attachment_refs=[],
                source_latest_message_id=latest_msg.message_id,
                current_latest_message_id=self.store.get_latest_thread_message_id(
                    agent_input.mailbox, thread_ref.ref_id
                ),
                owner_mailbox=agent_input.mailbox,
            )
            all_warnings.extend(pre_send_warnings)

            reply_payload = build_reply_payload(
                mailbox=agent_input.mailbox,
                thread_id=thread_ref.ref_id,
                to_addrs=to_addrs,
                cc_addrs=[],
                bcc_addrs=[],
                subject=reply_subject,
                body=parsed.draft_body,
                in_reply_to=latest_msg.rfc_message_id or None,
                references_header=latest_msg.rfc_message_id or None,
                attachment_refs=[],
                source_latest_message_id=latest_msg.message_id,
            )
            payload_hash = compute_canonical_payload_hash(reply_payload)
            revision = self.store.create_draft_revision(
                owner_id=agent_input.owner_id,
                mailbox=agent_input.mailbox,
                thread_id=thread_ref.ref_id,
                to_addrs=to_addrs,
                cc_addrs=[],
                bcc_addrs=[],
                subject=reply_subject,
                body=parsed.draft_body,
                in_reply_to=latest_msg.rfc_message_id or None,
                references_header=latest_msg.rfc_message_id or None,
                attachment_refs=[],
                source_latest_message_id=latest_msg.message_id,
                canonical_payload_hash=payload_hash,
                missing_facts=parsed.missing_facts,
                safety_warnings=[w.model_dump() for w in pre_send_warnings],
                created_by="agent",
            )
            approval = self.store.create_approval(
                owner_id=agent_input.owner_id,
                mailbox=agent_input.mailbox,
                draft_revision_id=revision["id"],
                action_type="gmail.send_reply",
                bundle={"steps": [reply_payload]},
                canonical_payload_hash=payload_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
            )
            proposed_actions.append(
                ProposedAction(
                    action_type="gmail.send_reply",
                    summary=f"Reply to {', '.join(to_addrs) or 'sender'} ({reply_subject})",
                    payload={**reply_payload, "approval_id": approval["id"], "draft_id": revision["draft_id"]},
                    draft_revision_id=revision["id"],
                    canonical_payload_hash=payload_hash,
                    requires_approval=True,
                )
            )
            status = "waiting_approval"

        chips = parsed.intent_chips or list(DEFAULT_INTENT_CHIPS)
        output = AgentOutput(
            status=status,  # type: ignore[arg-type]
            summary=parsed.summary,
            categories=list(parsed.categories),
            response_needed=parsed.response_needed,
            priority_score=priority_score,
            priority_reasons=priority_reasons,
            extracted_facts=parsed.extracted_facts,
            evidence=verified_evidence,
            missing_facts=parsed.missing_facts,
            proposed_actions=proposed_actions,
            intent_chips=chips,
            safety_warnings=all_warnings,
            usage=llm_result.usage,
            cached=False,
        )

        self.store.record_step_completed(
            run_id=agent_input.run_id,
            step_index=0,
            status="completed",
            output_payload=output.model_dump(mode="json"),
            model=llm_result.usage.model,
            prompt_version=self.prompt_version,
            input_tokens=llm_result.usage.input_tokens,
            cached_tokens=llm_result.usage.cached_tokens,
            output_tokens=llm_result.usage.output_tokens,
            latency_ms=llm_result.usage.latency_ms,
            cost_usd=llm_result.usage.cost_usd,
        )
        self.store.save_cached_thread_analysis(
            agent_input.owner_id,
            agent_input.mailbox,
            thread_ref.ref_id,
            latest_msg.message_id,
            self.prompt_version,
            output.model_dump(mode="json"),
        )
        self.store.append_run_event(
            run_id=agent_input.run_id,
            owner_id=agent_input.owner_id,
            event_type="draft_ready" if proposed_actions else "analysis_ready",
            payload=output.model_dump(mode="json"),
        )
        return output

    def refine_draft_with_chip(self, agent_input: AgentInput) -> AgentOutput:
        """One-click intent-chip regeneration: fast model, new immutable revision, revokes old approvals."""
        rev_ref = next((ref for ref in agent_input.source_refs if ref.kind == "draft_revision"), None)
        if rev_ref is None:
            return AgentOutput(
                status="needs_input",
                summary="No draft_revision reference provided for intent-chip refinement.",
                missing_facts=["draft_revision_id"],
            )

        previous = self.store.get_draft_revision(agent_input.owner_id, rev_ref.ref_id)
        if previous is None:
            return AgentOutput(status="needs_input", summary="Draft revision not found.")

        raw_rows = self.store.get_thread_messages(agent_input.mailbox, previous["thread_id"])
        cleaned_messages = [clean_gmail_message(row["message"]) for row in raw_rows]
        privacy = self.policy.evaluate_privacy_vault(cleaned_messages)
        if not privacy.allowed_for_llm:
            return AgentOutput(
                status="blocked",
                summary="Thread is blocked by Privacy Vault.",
                safety_warnings=[
                    SafetyWarning(
                        code="PRIVACY_VAULT_BLOCKED",
                        severity="high",
                        message=privacy.reason or "Blocked by Privacy Vault.",
                        blocking=True,
                    )
                ],
            )

        latest_msg_id = cleaned_messages[-1].message_id if cleaned_messages else previous["source_latest_message_id"]
        packet = self.context_builder.build_thread_context(
            owner_mailbox=agent_input.mailbox,
            thread_id=previous["thread_id"],
            messages=cleaned_messages,
            voice_samples=[],
            goal=f"Revise the existing draft according to user instruction.\nExisting draft:\n{previous['body']}",
            extra_instructions=agent_input.goal,
            max_context_tokens=8_000,
        )

        self.store.record_step_started(
            run_id=agent_input.run_id,
            step_index=0,
            step_type="llm",
            name="email.refine_draft",
            input_payload={"previous_revision_id": previous["id"], "instruction": agent_input.goal},
        )
        llm_result = self.llm.generate_structured(
            tier="fast",
            system_prompt=packet.system_prefix,
            user_prompt=packet.dynamic_prompt,
            response_model=DraftRevisionLLMOutput,
        )
        parsed = llm_result.parsed
        assert isinstance(parsed, DraftRevisionLLMOutput)

        # Invalidate any prior pending approval for this draft before creating the new revision.
        self.store.revoke_pending_approvals_for_draft(
            agent_input.owner_id, previous["draft_id"], reason="superseded_by_new_revision"
        )

        warnings = self.policy.run_pre_send_guard(
            to_addrs=list(previous["to_addrs"]),
            cc_addrs=list(previous["cc_addrs"]),
            bcc_addrs=list(previous["bcc_addrs"]),
            body=parsed.draft_body,
            attachment_refs=list(previous["attachment_refs"]),
            source_latest_message_id=latest_msg_id,
            current_latest_message_id=self.store.get_latest_thread_message_id(
                agent_input.mailbox, previous["thread_id"]
            ),
            owner_mailbox=agent_input.mailbox,
        )
        reply_payload = build_reply_payload(
            mailbox=agent_input.mailbox,
            thread_id=previous["thread_id"],
            to_addrs=list(previous["to_addrs"]),
            cc_addrs=list(previous["cc_addrs"]),
            bcc_addrs=list(previous["bcc_addrs"]),
            subject=parsed.draft_subject,
            body=parsed.draft_body,
            in_reply_to=previous.get("in_reply_to"),
            references_header=previous.get("references_header"),
            attachment_refs=list(previous["attachment_refs"]),
            source_latest_message_id=latest_msg_id,
        )
        payload_hash = compute_canonical_payload_hash(reply_payload)
        new_rev = self.store.create_draft_revision(
            owner_id=agent_input.owner_id,
            mailbox=agent_input.mailbox,
            thread_id=previous["thread_id"],
            to_addrs=list(previous["to_addrs"]),
            cc_addrs=list(previous["cc_addrs"]),
            bcc_addrs=list(previous["bcc_addrs"]),
            subject=parsed.draft_subject,
            body=parsed.draft_body,
            in_reply_to=previous.get("in_reply_to"),
            references_header=previous.get("references_header"),
            attachment_refs=list(previous["attachment_refs"]),
            source_latest_message_id=latest_msg_id,
            canonical_payload_hash=payload_hash,
            missing_facts=parsed.missing_facts,
            safety_warnings=[w.model_dump() for w in warnings],
            draft_id=previous["draft_id"],
            created_by="agent",
        )
        approval = self.store.create_approval(
            owner_id=agent_input.owner_id,
            mailbox=agent_input.mailbox,
            draft_revision_id=new_rev["id"],
            action_type="gmail.send_reply",
            bundle={"steps": [reply_payload]},
            canonical_payload_hash=payload_hash,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )

        output = AgentOutput(
            status="waiting_approval",
            summary=parsed.rationale or f"Created draft revision #{new_rev['revision_no']}.",
            missing_facts=parsed.missing_facts,
            proposed_actions=[
                ProposedAction(
                    action_type="gmail.send_reply",
                    summary=f"Revised reply (rev #{new_rev['revision_no']})",
                    payload={**reply_payload, "approval_id": approval["id"], "draft_id": new_rev["draft_id"]},
                    draft_revision_id=new_rev["id"],
                    canonical_payload_hash=payload_hash,
                    requires_approval=True,
                )
            ],
            intent_chips=list(DEFAULT_INTENT_CHIPS),
            safety_warnings=warnings,
            usage=llm_result.usage,
        )
        self.store.record_step_completed(
            run_id=agent_input.run_id,
            step_index=0,
            status="completed",
            output_payload=output.model_dump(mode="json"),
            model=llm_result.usage.model,
            prompt_version=self.prompt_version,
            input_tokens=llm_result.usage.input_tokens,
            cached_tokens=llm_result.usage.cached_tokens,
            output_tokens=llm_result.usage.output_tokens,
            latency_ms=llm_result.usage.latency_ms,
            cost_usd=llm_result.usage.cost_usd,
        )
        return output

    @staticmethod
    def _find_counterparty_email(messages: list[CleanedMessage], owner_mailbox: str) -> str:
        owner = owner_mailbox.lower()
        for msg in reversed(messages):
            sender_addr = extract_email_address(msg.sender)
            if not msg.is_sent and sender_addr and sender_addr != owner:
                return sender_addr
        for msg in reversed(messages):
            for rec in msg.recipients:
                rec_addr = extract_email_address(rec)
                if rec_addr and rec_addr != owner:
                    return rec_addr
        return ""

    @staticmethod
    def _reply_subject(subject: str) -> str:
        cleaned = (subject or "").strip()
        if not cleaned:
            return "Re:"
        return cleaned if cleaned.lower().startswith("re:") else f"Re: {cleaned}"
