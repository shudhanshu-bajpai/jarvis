"""Approval Service: cryptographic payload-hash verification and stale-draft protection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..orchestration.hashing import build_reply_payload, compute_canonical_payload_hash
from ..orchestration.policy import PolicyEngine
from ..orchestration.store import OrchestrationStore
from ..workers.queue import InMemoryTaskQueue, PostgresTaskQueue


class ApprovalError(ValueError):
    """Raised when an approval request fails security, freshness, or hash validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ApprovalService:
    """Validates explicit user authorization and queues privileged executions."""

    def __init__(
        self,
        *,
        store: OrchestrationStore,
        policy: PolicyEngine,
        queue: PostgresTaskQueue | InMemoryTaskQueue | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.queue = queue

    def approve_and_enqueue(
        self,
        *,
        owner_id: str,
        approval_id: str,
        expected_payload_hash: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if not self.policy.check_external_writes_enabled():
            raise ApprovalError(
                "EXTERNAL_WRITES_DISABLED",
                "External writes are disabled by the JARVIS_EXTERNAL_WRITES_ENABLED kill switch.",
            )

        approval = self.store.get_approval(owner_id, approval_id)
        if approval is None:
            raise ApprovalError("APPROVAL_NOT_FOUND", "Approval record not found for owner.")
        if approval["status"] != "pending":
            raise ApprovalError(
                "APPROVAL_NOT_PENDING",
                f"Approval is already in state '{approval['status']}' and cannot be approved.",
            )
        expires_at = approval["expires_at"]
        if isinstance(expires_at, datetime) and expires_at < datetime.now(timezone.utc):
            self.store.mark_approval_decided(
                owner_id=owner_id, approval_id=approval_id, status="expired", revoked_reason="expired"
            )
            raise ApprovalError("APPROVAL_EXPIRED", "Approval expired before confirmation. Regenerate the draft.")

        # Verify client-confirmed hash matches stored server hash.
        if approval["canonical_payload_hash"] != expected_payload_hash:
            raise ApprovalError(
                "PAYLOAD_HASH_MISMATCH",
                "Submitted payload hash does not match the reviewed approval payload.",
            )

        # Re-verify against immutable draft revision and check thread staleness.
        draft_revision_id = approval.get("draft_revision_id")
        if draft_revision_id:
            revision = self.store.get_draft_revision(owner_id, draft_revision_id)
            if revision is None:
                raise ApprovalError("REVISION_NOT_FOUND", "Linked immutable draft revision is missing.")
            recomputed = compute_canonical_payload_hash(
                build_reply_payload(
                    mailbox=revision["mailbox"],
                    thread_id=revision["thread_id"],
                    to_addrs=list(revision["to_addrs"]),
                    cc_addrs=list(revision["cc_addrs"]),
                    bcc_addrs=list(revision["bcc_addrs"]),
                    subject=revision["subject"],
                    body=revision["body"],
                    in_reply_to=revision.get("in_reply_to"),
                    references_header=revision.get("references_header"),
                    attachment_refs=list(revision["attachment_refs"]),
                    source_latest_message_id=revision["source_latest_message_id"],
                )
            )
            if recomputed != approval["canonical_payload_hash"]:
                raise ApprovalError(
                    "REVISION_TAMPERED",
                    "Immutable draft revision no longer matches the approved payload hash.",
                )

            current_latest = self.store.get_latest_thread_message_id(revision["mailbox"], revision["thread_id"])
            if current_latest and current_latest != revision["source_latest_message_id"]:
                self.store.mark_approval_decided(
                    owner_id=owner_id,
                    approval_id=approval_id,
                    status="revoked",
                    revoked_reason="stale_thread_new_message",
                )
                raise ApprovalError(
                    "STALE_THREAD",
                    "A new message arrived in this thread after the draft was created. Re-review before sending.",
                )

        decided = self.store.mark_approval_decided(
            owner_id=owner_id, approval_id=approval_id, status="approved"
        )
        if decided is None:
            raise ApprovalError("APPROVAL_RACE", "Approval was already decided by another request.")

        steps = (approval.get("bundle_json") or {}).get("steps") or [{"action_type": approval["action_type"]}]
        executions: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            action_type = str(step.get("action_type") or approval["action_type"])
            exec_key = idempotency_key or f"approval:{approval_id}:step:{idx}"
            execution = self.store.create_action_execution(
                approval_id=approval_id,
                owner_id=owner_id,
                mailbox=approval["mailbox"],
                draft_revision_id=draft_revision_id,
                step_index=idx,
                action_type=action_type,
                idempotency_key=exec_key if idx == 0 else f"{exec_key}:step:{idx}",
            )
            executions.append(execution)
            if self.queue is not None:
                self.queue.enqueue(
                    queue_name="executor",
                    task_type="action.execute",
                    owner_id=owner_id,
                    payload={"execution_id": execution["id"], "approval_id": approval_id},
                    idempotency_key=f"exec-task:{execution['id']}",
                    max_attempts=1,  # Never blind-retry external sends via generic queue retries.
                )

        self.store.write_audit_log(
            owner_id=owner_id,
            event_type="approval.approved",
            entity_type="approval",
            entity_id=approval_id,
            details={
                "canonical_payload_hash": approval["canonical_payload_hash"],
                "draft_revision_id": draft_revision_id,
                "execution_ids": [e["id"] for e in executions],
            },
        )
        return {"approval": decided, "executions": executions}

    def reject_approval(self, *, owner_id: str, approval_id: str, reason: str = "user_rejected") -> dict[str, Any]:
        decided = self.store.mark_approval_decided(
            owner_id=owner_id,
            approval_id=approval_id,
            status="rejected",
            revoked_reason=reason,
        )
        if decided is None:
            raise ApprovalError("APPROVAL_NOT_PENDING", "Approval not found or not pending.")
        self.store.write_audit_log(
            owner_id=owner_id,
            event_type="approval.rejected",
            entity_type="approval",
            entity_id=approval_id,
            details={"reason": reason},
        )
        return decided
