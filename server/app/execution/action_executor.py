"""Privileged Action Executor (isolated from the LLM orchestration plane).

Security & delivery invariants:
1. Accepts ONLY an `execution_id`—never raw body/recipient payloads from the client or LLM.
2. Independently re-verifies ownership, approval status, canonical payload hash against
   the immutable `draft_revision`, and the `JARVIS_EXTERNAL_WRITES_ENABLED` kill switch.
3. Persists a deterministic RFC `Message-ID` BEFORE calling Gmail's send API.
4. On an ambiguous network timeout/error, marks execution `unknown` (never blind-retries!)
   and supports explicit reconciliation against Gmail `SENT`.
"""

from __future__ import annotations

import base64
from email.message import EmailMessage
from typing import Any, Protocol

from requests import RequestException, Timeout

from ..gmail_sync import GMAIL_API
from ..orchestration.hashing import build_reply_payload, compute_canonical_payload_hash
from ..orchestration.policy import PolicyEngine
from ..orchestration.store import OrchestrationStore


class GmailSendTransport(Protocol):
    """Transport abstraction for Gmail send & reconciliation (injectable for tests)."""

    def send_raw_message(self, *, raw_base64url: str, thread_id: str) -> dict[str, Any]: ...
    def find_sent_by_rfc_message_id(self, rfc_message_id: str) -> str | None: ...


class AuthorizedGmailSendTransport:
    """Live Gmail API transport using a scoped `gmail.send` AuthorizedSession."""

    def __init__(self, session: Any) -> None:
        self.session = session

    def send_raw_message(self, *, raw_base64url: str, thread_id: str) -> dict[str, Any]:
        response = self.session.post(
            f"{GMAIL_API}/messages/send",
            json={"raw": raw_base64url, "threadId": thread_id},
            timeout=15,
        )
        response.raise_for_status()
        return response.json()

    def find_sent_by_rfc_message_id(self, rfc_message_id: str) -> str | None:
        cleaned_id = rfc_message_id.strip().strip("<>")
        response = self.session.get(
            f"{GMAIL_API}/messages",
            params={"q": f"in:sent rfc822msgid:{cleaned_id}", "maxResults": 1},
            timeout=15,
        )
        response.raise_for_status()
        messages = response.json().get("messages") or []
        return str(messages[0]["id"]) if messages else None


def build_threaded_mime_raw(
    *,
    sender_mailbox: str,
    to_addrs: list[str],
    cc_addrs: list[str],
    bcc_addrs: list[str],
    subject: str,
    body: str,
    rfc_message_id: str,
    in_reply_to: str | None = None,
    references_header: str | None = None,
) -> str:
    msg = EmailMessage()
    msg["From"] = sender_mailbox
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    if bcc_addrs:
        msg["Bcc"] = ", ".join(bcc_addrs)
    msg["Subject"] = subject
    msg["Message-ID"] = rfc_message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references_header:
        msg["References"] = references_header
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


class PrivilegedActionExecutor:
    """Executes approved actions strictly from immutable DB records."""

    def __init__(
        self,
        *,
        store: OrchestrationStore,
        policy: PolicyEngine,
        gmail_transport: GmailSendTransport | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.gmail_transport = gmail_transport

    def execute(self, execution_id: str) -> dict[str, Any]:
        execution = self.store.get_action_execution(execution_id)
        if execution is None:
            raise ValueError(f"Action execution {execution_id} not found.")

        # Idempotent guard: never re-dispatch succeeded or uncertain (`unknown`) sends!
        if execution["status"] in ("succeeded", "unknown"):
            return execution

        owner_id = execution["owner_id"]
        if not self.policy.check_external_writes_enabled():
            updated = self.store.update_action_execution(
                execution_id,
                status="failed",
                last_error="EXTERNAL_WRITES_DISABLED",
            )
            self.store.write_audit_log(
                owner_id=owner_id,
                event_type="execution.blocked_kill_switch",
                entity_type="action_execution",
                entity_id=execution_id,
                details={},
            )
            return updated or execution

        approval = self.store.get_approval(owner_id, execution["approval_id"])
        if approval is None or approval["status"] != "approved":
            updated = self.store.update_action_execution(
                execution_id,
                status="failed",
                last_error="APPROVAL_INVALID_OR_NOT_APPROVED",
            )
            return updated or execution

        if execution["action_type"] == "gmail.send_reply":
            return self._execute_gmail_reply(execution, approval)

        updated = self.store.update_action_execution(
            execution_id,
            status="failed",
            last_error=f"UNSUPPORTED_ACTION_TYPE:{execution['action_type']}",
        )
        return updated or execution

    def _execute_gmail_reply(self, execution: dict[str, Any], approval: dict[str, Any]) -> dict[str, Any]:
        execution_id = execution["id"]
        owner_id = execution["owner_id"]
        revision_id = execution.get("draft_revision_id")
        revision = self.store.get_draft_revision(owner_id, revision_id) if revision_id else None
        if revision is None:
            return self.store.update_action_execution(
                execution_id, status="failed", last_error="DRAFT_REVISION_MISSING"
            ) or execution

        # Independent executor-side hash verification.
        recomputed_hash = compute_canonical_payload_hash(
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
        if recomputed_hash != approval["canonical_payload_hash"]:
            self.store.write_audit_log(
                owner_id=owner_id,
                event_type="execution.hash_mismatch",
                entity_type="action_execution",
                entity_id=execution_id,
                details={"expected": approval["canonical_payload_hash"], "actual": recomputed_hash},
            )
            return self.store.update_action_execution(
                execution_id, status="failed", last_error="PAYLOAD_HASH_MISMATCH"
            ) or execution

        if self.gmail_transport is None:
            return self.store.update_action_execution(
                execution_id, status="failed", last_error="GMAIL_SEND_TRANSPORT_NOT_CONFIGURED"
            ) or execution

        # Persist deterministic RFC Message-ID BEFORE making the external network call.
        rfc_message_id = execution.get("rfc_message_id") or f"<jarvis-{execution_id}@jarvis.local>"
        self.store.update_action_execution(
            execution_id,
            status="executing",
            rfc_message_id=rfc_message_id,
            increment_attempt=True,
        )

        raw = build_threaded_mime_raw(
            sender_mailbox=revision["mailbox"],
            to_addrs=list(revision["to_addrs"]),
            cc_addrs=list(revision["cc_addrs"]),
            bcc_addrs=list(revision["bcc_addrs"]),
            subject=revision["subject"],
            body=revision["body"],
            rfc_message_id=rfc_message_id,
            in_reply_to=revision.get("in_reply_to"),
            references_header=revision.get("references_header"),
        )

        try:
            response = self.gmail_transport.send_raw_message(
                raw_base64url=raw,
                thread_id=revision["thread_id"],
            )
        except (Timeout, ConnectionError, RequestException) as error:
            # Ambiguous outcome: Gmail may have accepted the send before the timeout!
            # NEVER auto-retry; mark `unknown` for reconciliation.
            unknown = self.store.update_action_execution(
                execution_id,
                status="unknown",
                rfc_message_id=rfc_message_id,
                last_error=f"AMBIGUOUS_SEND_ERROR:{type(error).__name__}:{error}",
            )
            self.store.write_audit_log(
                owner_id=owner_id,
                event_type="execution.outcome_unknown",
                entity_type="action_execution",
                entity_id=execution_id,
                details={"rfc_message_id": rfc_message_id, "error": str(error)},
            )
            return unknown or execution

        provider_id = str(response.get("id") or "")
        succeeded = self.store.update_action_execution(
            execution_id,
            status="succeeded",
            rfc_message_id=rfc_message_id,
            provider_message_id=provider_id,
        )
        self.store.write_audit_log(
            owner_id=owner_id,
            event_type="execution.gmail_sent",
            entity_type="action_execution",
            entity_id=execution_id,
            details={
                "approval_id": approval["id"],
                "draft_revision_id": revision_id,
                "rfc_message_id": rfc_message_id,
                "provider_message_id": provider_id,
                "to": list(revision["to_addrs"]),
            },
        )
        return succeeded or execution

    def reconcile_unknown_send(self, execution_id: str) -> dict[str, Any]:
        """Check Gmail SENT for our pre-persisted RFC Message-ID to resolve `unknown` state."""
        execution = self.store.get_action_execution(execution_id)
        if execution is None:
            raise ValueError(f"Action execution {execution_id} not found.")
        if execution["status"] != "unknown":
            return execution
        if not self.gmail_transport or not execution.get("rfc_message_id"):
            return execution

        found_id = self.gmail_transport.find_sent_by_rfc_message_id(execution["rfc_message_id"])
        if found_id:
            resolved = self.store.update_action_execution(
                execution_id,
                status="succeeded",
                provider_message_id=found_id,
                last_error="reconciled_from_gmail_sent",
            )
            self.store.write_audit_log(
                owner_id=execution["owner_id"],
                event_type="execution.reconciled_sent",
                entity_type="action_execution",
                entity_id=execution_id,
                details={"provider_message_id": found_id, "rfc_message_id": execution["rfc_message_id"]},
            )
            return resolved or execution

        # Search delay does not prove non-delivery; keep `unknown` until confirmed or explicitly decided.
        return execution
