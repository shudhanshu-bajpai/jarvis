import asyncio
import base64
import os
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Type
from unittest.mock import patch

from fastapi import FastAPI, Request
from pydantic import BaseModel
from requests import Timeout

from server.app.api.v1.orchestration import (
    ApprovalConfirmRequest,
    InboxQARequest,
    ThreadAnalyzeRequest,
    analyze_thread,
    approve_action,
    ask_inbox_qa,
    stream_run_events,
)
from server.app.execution.action_executor import PrivilegedActionExecutor
from server.app.execution.approval_service import ApprovalError, ApprovalService
from server.app.gmail_sync import store_message
from server.app.orchestration.contracts import (
    AgentInput,
    DraftRevisionLLMOutput,
    EvidenceSpan,
    ExecutionBudget,
    ExtractedFact,
    PlannerLLMOutput,
    PlanStep,
    QAAnswerLLMOutput,
    SourceRef,
    ThreadAnalysisLLMOutput,
    UsageMetrics,
)
from server.app.orchestration.llm_gateway import LLMCallResult
from server.app.orchestration.mime_cleaner import clean_gmail_message
from server.app.orchestration.policy import PolicyEngine
from server.app.orchestration.registry import RegisteredTool, ToolExecutionContext, ToolRegistry
from server.app.orchestration.router import JarvisOrchestrator
from server.app.orchestration.store import InMemoryOrchestrationStore
from server.app.workers.queue import InMemoryTaskQueue


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _make_gmail_message(
    *,
    msg_id: str,
    thread_id: str,
    sender: str,
    to: str,
    subject: str,
    body_text: str,
    labels: list[str],
    rfc_message_id: str = "<orig-1@example.com>",
    is_html: bool = False,
) -> dict[str, Any]:
    mime_type = "text/html" if is_html else "text/plain"
    return {
        "id": msg_id,
        "threadId": thread_id,
        "labelIds": labels,
        "internalDate": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
        "snippet": body_text[:100],
        "payload": {
            "mimeType": mime_type,
            "headers": [
                {"name": "From", "value": sender},
                {"name": "To", "value": to},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": "Tue, 15 Dec 2026 10:00:00 +0530"},
                {"name": "Message-ID", "value": rfc_message_id},
            ],
            "body": {"data": _b64url(body_text)},
        },
    }


class ScriptedLLMGateway:
    """Deterministic fake LLM gateway recording calls and tiers."""

    def __init__(self, responses: list[BaseModel]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate_structured(
        self,
        *,
        tier: str,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[BaseModel],
        temperature: float = 0.2,
    ) -> LLMCallResult:
        self.calls.append(
            {
                "tier": tier,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "response_model": response_model.__name__,
            }
        )
        if not self.responses:
            raise AssertionError("ScriptedLLMGateway ran out of responses.")
        parsed = self.responses.pop(0)
        return LLMCallResult(
            parsed=parsed,
            usage=UsageMetrics(
                input_tokens=400,
                cached_tokens=150,
                output_tokens=120,
                cost_usd=0.0005,
                latency_ms=42,
                model=f"fake-{tier}",
            ),
            raw_text=parsed.model_dump_json(),
        )


class FakeGmailSendTransport:
    def __init__(self, *, fail_with_timeout: bool = False, sent_lookup_id: str | None = None) -> None:
        self.fail_with_timeout = fail_with_timeout
        self.sent_lookup_id = sent_lookup_id
        self.sent_calls: list[dict[str, str]] = []

    def send_raw_message(self, *, raw_base64url: str, thread_id: str) -> dict[str, Any]:
        self.sent_calls.append({"raw": raw_base64url, "thread_id": thread_id})
        if self.fail_with_timeout:
            raise Timeout("Simulated Gmail API timeout after dispatch")
        return {"id": "gmail-sent-999", "threadId": thread_id}

    def find_sent_by_rfc_message_id(self, rfc_message_id: str) -> str | None:
        return self.sent_lookup_id


class _FakeSyncCursorResult:
    rowcount = 1


class _FakeSyncConnection:
    def __init__(self) -> None:
        self.executed = 0

    def execute(self, _sql: str, _params: tuple[Any, ...]) -> _FakeSyncCursorResult:
        self.executed += 1
        return _FakeSyncCursorResult()


class JarvisOrchestrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.owner_id = "owner-1"
        self.mailbox = "me@example.com"
        self.store = InMemoryOrchestrationStore()
        self.policy = PolicyEngine(vip_senders=frozenset({"recruiter@acme.com"}))
        self.queue = InMemoryTaskQueue()

    def _seed_recruiter_thread(self) -> None:
        now = datetime.now(timezone.utc)
        # Seed a past SENT message to the same domain for voice cloning.
        sent_msg = _make_gmail_message(
            msg_id="m-sent-1",
            thread_id="t-old",
            sender=self.mailbox,
            to="recruiter@acme.com",
            subject="Re: Intro",
            body_text="Hey Sarah,\n\nSounds good — happy to chat next week!\n\nCheers,\nShudhanshu",
            labels=["SENT"],
        )
        self.store.add_message(
            mailbox=self.mailbox,
            gmail_message_id="m-sent-1",
            thread_id="t-old",
            sender=self.mailbox,
            subject="Re: Intro",
            received_at=now - timedelta(days=5),
            message=sent_msg,
        )
        inbound_msg = _make_gmail_message(
            msg_id="m-1",
            thread_id="t-1",
            sender="Sarah <recruiter@acme.com>",
            to=self.mailbox,
            subject="Senior AI Engineer Interview",
            body_text=(
                "Hi Shudhanshu,\n\nWe would love to schedule your technical interview on Tuesday at 3 PM. "
                "Could you also share your updated resume and salary expectations?\n\n"
                "On Mon, 14 Dec 2026 someone wrote:\n> Old quoted chain that should be stripped.\n"
                "-- \nSarah, Talent Partner"
            ),
            labels=["INBOX", "UNREAD"],
            rfc_message_id="<sarah-1@acme.com>",
        )
        self.store.add_message(
            mailbox=self.mailbox,
            gmail_message_id="m-1",
            thread_id="t-1",
            sender="Sarah <recruiter@acme.com>",
            subject="Senior AI Engineer Interview",
            received_at=now - timedelta(hours=1),
            message=inbound_msg,
        )

    def test_gmail_sync_retains_sent_messages_and_skips_drafts(self) -> None:
        conn = _FakeSyncConnection()
        sent = _make_gmail_message(
            msg_id="m-sent", thread_id="t-1", sender=self.mailbox, to="a@b.com",
            subject="Hi", body_text="Hello", labels=["SENT"],
        )
        draft = _make_gmail_message(
            msg_id="m-draft", thread_id="t-1", sender=self.mailbox, to="a@b.com",
            subject="Hi", body_text="Draft", labels=["DRAFT"],
        )
        self.assertEqual(store_message(conn, self.mailbox, sent, None), 1)
        self.assertEqual(store_message(conn, self.mailbox, draft, None), 0)
        self.assertEqual(conn.executed, 1)

    def test_mime_cleaner_strips_html_quotes_and_signatures(self) -> None:
        html_body = (
            "<html><head><style>body{color:red}</style></head><body>"
            "<p>Can we meet Thursday at 4 PM?</p>"
            "<p>On Mon, Dec 14, 2026 John wrote:</p>"
            "<blockquote>Old message content</blockquote>"
            "</body></html>"
        )
        msg = _make_gmail_message(
            msg_id="m-html", thread_id="t-h", sender="a@b.com", to=self.mailbox,
            subject="Meeting", body_text=html_body, labels=["INBOX"], is_html=True,
        )
        cleaned = clean_gmail_message(msg)
        self.assertIn("Can we meet Thursday at 4 PM?", cleaned.cleaned_text)
        self.assertNotIn("color:red", cleaned.cleaned_text)
        self.assertNotIn("Old message content", cleaned.cleaned_text)

    def test_privacy_vault_blocks_bank_and_otp_with_zero_llm_calls(self) -> None:
        otp_msg = _make_gmail_message(
            msg_id="m-otp", thread_id="t-otp", sender="alerts@hdfcbank.net", to=self.mailbox,
            subject="Your OTP verification code is 492011", body_text="Code: 492011", labels=["INBOX"],
        )
        self.store.add_message(
            mailbox=self.mailbox, gmail_message_id="m-otp", thread_id="t-otp",
            sender="alerts@hdfcbank.net", subject=otp_msg["payload"]["headers"][2]["value"],
            received_at=datetime.now(timezone.utc), message=otp_msg,
        )
        llm = ScriptedLLMGateway([])
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        run = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Draft reply", budget=ExecutionBudget().model_dump(),
            source_refs=[{"kind": "gmail_thread", "ref_id": "t-otp"}],
        )
        output = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run["id"], mailbox=self.mailbox,
                goal="Draft reply", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-otp")],
            )
        )
        self.assertEqual(output.status, "blocked")
        self.assertEqual(len(llm.calls), 0)
        self.assertTrue(any(w.code == "PRIVACY_VAULT_BLOCKED" for w in output.safety_warnings))

    def test_thread_draft_uses_voice_samples_verifies_evidence_and_caches_zero_token_reopen(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Sarah invited you to a technical interview Tuesday at 3 PM.",
                    categories=["recruitment", "interview"],
                    response_needed="yes",
                    extracted_facts=[
                        ExtractedFact(key="interview_date", value="Tuesday at 3 PM", confidence="high"),
                    ],
                    evidence=[
                        EvidenceSpan(
                            source_id="m-1",
                            quote="schedule your technical interview on Tuesday at 3 PM",
                            claim="Interview proposed for Tuesday at 3 PM",
                        ),
                        EvidenceSpan(
                            source_id="m-1",
                            quote="hallucinated quote that is not in email",
                            claim="Fake claim",
                        ),
                    ],
                    missing_facts=["Tuesday 3 PM calendar availability", "salary expectations"],
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hey Sarah,\n\nThanks for reaching out! I've attached my resume and will confirm Tuesday 3 PM shortly.\n\nCheers,\nShudhanshu",
                )
            ]
        )
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        run1 = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Summarize and draft", budget=ExecutionBudget().model_dump(),
            source_refs=[{"kind": "gmail_thread", "ref_id": "t-1"}],
        )
        out1 = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run1["id"], mailbox=self.mailbox,
                goal="Summarize and draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        self.assertEqual(out1.status, "waiting_approval")
        self.assertFalse(out1.cached)
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["tier"], "strong")
        # Voice cloning injected SENT sample into prompt.
        self.assertIn("Sounds good — happy to chat next week!", llm.calls[0]["user_prompt"])
        # Evidence verification separated real quote from hallucinated quote.
        self.assertTrue(out1.evidence[0].verified)
        self.assertFalse(out1.evidence[1].verified)
        # Missing attachment pre-send guard triggered because draft says "attached my resume".
        self.assertTrue(any(w.code == "MISSING_ATTACHMENT" for w in out1.safety_warnings))
        # Deterministic priority: deadline(+40) + response(+25) + recruitment(+20) + VIP(+15) = 100.
        self.assertEqual(out1.priority_score, 100)

        # Re-opening unchanged thread costs 0 LLM tokens.
        run2 = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Summarize and draft", budget=ExecutionBudget().model_dump(),
            source_refs=[{"kind": "gmail_thread", "ref_id": "t-1"}],
        )
        out2 = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run2["id"], mailbox=self.mailbox,
                goal="Summarize and draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        self.assertTrue(out2.cached)
        self.assertEqual(len(llm.calls), 1)

    def test_intent_chip_creates_immutable_revision_and_revokes_previous_approval(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Interview invite.",
                    categories=["interview"],
                    response_needed="yes",
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hi Sarah, thanks for reaching out.",
                ),
                DraftRevisionLLMOutput(
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hey Sarah — happy to chat! Could you share the JD first?",
                    missing_facts=["availability"],
                    rationale="Shortened and asked for JD.",
                ),
            ]
        )
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        r1 = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Draft", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        out1 = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=r1["id"], mailbox=self.mailbox,
                goal="Draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        first_action = out1.proposed_actions[0]
        first_approval_id = first_action.payload["approval_id"]

        r2 = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="intent_chip",
            goal="Shorter & ask for JD", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        out2 = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=r2["id"], mailbox=self.mailbox,
                goal="Shorter & ask for JD", trigger_type="intent_chip",
                source_refs=[SourceRef(kind="draft_revision", ref_id=first_action.draft_revision_id or "")],
            )
        )
        self.assertEqual(llm.calls[1]["tier"], "fast")
        old_approval = self.store.get_approval(self.owner_id, first_approval_id)
        self.assertIsNotNone(old_approval)
        self.assertEqual(old_approval["status"], "revoked")
        new_rev = self.store.get_draft_revision(self.owner_id, out2.proposed_actions[0].draft_revision_id or "")
        self.assertEqual(new_rev["revision_no"], 2)

    def test_registry_blocks_direct_external_write_tools(self) -> None:
        registry = ToolRegistry()

        class DummyArgs(BaseModel):
            x: str

        with self.assertRaises(ValueError):
            registry.register(
                RegisteredTool(
                    name="gmail.send",
                    version="1.0",
                    description="Forbidden direct send",
                    tool_class="propose_write",
                    input_schema=DummyArgs,
                    handler=lambda _a, _c: None,  # type: ignore[arg-type,return-value]
                )
            )

    def test_approval_rejects_hash_tampering_and_stale_threads(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Interview invite.",
                    categories=["interview"],
                    response_needed="yes",
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hi Sarah, happy to discuss!",
                )
            ]
        )
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        run = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Draft", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        out = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run["id"], mailbox=self.mailbox,
                goal="Draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        action = out.proposed_actions[0]
        approval_id = action.payload["approval_id"]
        approval_svc = ApprovalService(store=self.store, policy=self.policy, queue=self.queue)

        # 1. Tampered payload hash must be rejected.
        with self.assertRaises(ApprovalError) as bad_hash:
            approval_svc.approve_and_enqueue(
                owner_id=self.owner_id,
                approval_id=approval_id,
                expected_payload_hash="0" * 64,
            )
        self.assertEqual(bad_hash.exception.code, "PAYLOAD_HASH_MISMATCH")

        # 2. New inbound message arriving on the thread invalidates the pending approval.
        newer_msg = _make_gmail_message(
            msg_id="m-2", thread_id="t-1", sender="recruiter@acme.com", to=self.mailbox,
            subject="Re: Senior AI Engineer Interview", body_text="Actually, let's move to Wednesday!",
            labels=["INBOX"],
        )
        self.store.add_message(
            mailbox=self.mailbox, gmail_message_id="m-2", thread_id="t-1",
            sender="recruiter@acme.com", subject="Re: Senior AI Engineer Interview",
            received_at=datetime.now(timezone.utc) + timedelta(minutes=5), message=newer_msg,
        )
        with self.assertRaises(ApprovalError) as stale:
            approval_svc.approve_and_enqueue(
                owner_id=self.owner_id,
                approval_id=approval_id,
                expected_payload_hash=action.canonical_payload_hash or "",
            )
        self.assertEqual(stale.exception.code, "STALE_THREAD")

    def test_executor_uncertain_send_enters_unknown_never_retries_and_reconciles(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Interview invite.",
                    categories=["interview"],
                    response_needed="yes",
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hi Sarah, Tuesday works!",
                )
            ]
        )
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        run = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Draft", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        out = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run["id"], mailbox=self.mailbox,
                goal="Draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        action = out.proposed_actions[0]
        approval_svc = ApprovalService(store=self.store, policy=self.policy, queue=self.queue)
        approved = approval_svc.approve_and_enqueue(
            owner_id=self.owner_id,
            approval_id=action.payload["approval_id"],
            expected_payload_hash=action.canonical_payload_hash or "",
        )
        exec_id = approved["executions"][0]["id"]

        # Simulate network timeout after Gmail accepted the send.
        transport = FakeGmailSendTransport(fail_with_timeout=True, sent_lookup_id="gmail-reconciled-777")
        executor = PrivilegedActionExecutor(store=self.store, policy=self.policy, gmail_transport=transport)
        res1 = executor.execute(exec_id)
        self.assertEqual(res1["status"], "unknown")
        self.assertIsNotNone(res1["rfc_message_id"])
        self.assertEqual(len(transport.sent_calls), 1)

        # Calling execute() again on an `unknown` send MUST NOT blindly re-send!
        res2 = executor.execute(exec_id)
        self.assertEqual(res2["status"], "unknown")
        self.assertEqual(len(transport.sent_calls), 1)

        # Explicit reconciliation finds the RFC Message-ID in Gmail SENT -> marks succeeded.
        reconciled = executor.reconcile_unknown_send(exec_id)
        self.assertEqual(reconciled["status"], "succeeded")
        self.assertEqual(reconciled["provider_message_id"], "gmail-reconciled-777")

    def test_kill_switch_blocks_approval_and_execution(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Invite", categories=["interview"], response_needed="yes",
                    draft_subject="Re: Interview", draft_body="Hi Sarah!",
                )
            ]
        )
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        run = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="draft_generate",
            goal="Draft", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        out = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run["id"], mailbox=self.mailbox,
                goal="Draft", trigger_type="draft_generate",
                source_refs=[SourceRef(kind="gmail_thread", ref_id="t-1")],
            )
        )
        action = out.proposed_actions[0]
        approval_svc = ApprovalService(store=self.store, policy=self.policy)
        with patch.dict(os.environ, {"JARVIS_EXTERNAL_WRITES_ENABLED": "false"}):
            with self.assertRaises(ApprovalError) as blocked:
                approval_svc.approve_and_enqueue(
                    owner_id=self.owner_id,
                    approval_id=action.payload["approval_id"],
                    expected_payload_hash=action.canonical_payload_hash or "",
                )
            self.assertEqual(blocked.exception.code, "EXTERNAL_WRITES_DISABLED")

    def test_bounded_runner_crash_resume_skips_completed_steps(self) -> None:
        self._seed_recruiter_thread()
        plan = PlannerLLMOutput(
            steps=[
                PlanStep(step_index=1, tool_name="email.search_local", arguments={"query": "interview"}),
                PlanStep(step_index=2, tool_name="email.read_thread", arguments={"thread_id": "t-1"}, depends_on=[1]),
            ]
        )
        synth = QAAnswerLLMOutput(
            answer="Yes, Sarah from Acme emailed about the Senior AI Engineer Interview on Tuesday at 3 PM.",
            evidence=[EvidenceSpan(source_id="m-1", quote="Tuesday at 3 PM", claim="Interview time")],
        )
        run = self.store.create_run(
            owner_id=self.owner_id, mailbox=self.mailbox, trigger_type="chat_qa",
            goal="Did the recruiter reply?", budget=ExecutionBudget().model_dump(), source_refs=[],
        )
        # Pre-seed checkpointed step 0 (plan) and step 1 (search_local) to simulate a mid-run worker crash!
        self.store.record_step_started(run_id=run["id"], step_index=0, step_type="plan", name="orchestrator.plan", input_payload={})
        self.store.record_step_completed(run_id=run["id"], step_index=0, status="completed", output_payload=plan.model_dump(mode="json"))
        self.store.record_step_started(run_id=run["id"], step_index=1, step_type="tool", name="email.search_local", input_payload={})
        self.store.record_step_completed(
            run_id=run["id"], step_index=1, status="completed",
            output_payload={"tool_name": "email.search_local", "status": "ok", "data": {"matches": [{"thread_id": "t-1"}]}},
        )

        # Notice: we only give `synth` (no planner response) — proving step 0 was resumed from checkpoint!
        llm = ScriptedLLMGateway([synth])
        orch = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        out = orch.execute_run(
            AgentInput(
                owner_id=self.owner_id, run_id=run["id"], mailbox=self.mailbox,
                goal="Did the recruiter reply?", trigger_type="chat_qa",
            )
        )
        self.assertEqual(out.status, "completed")
        self.assertIn("Sarah from Acme", out.summary)
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["response_model"], "QAAnswerLLMOutput")
        steps = self.store.list_run_steps(run["id"])
        self.assertEqual([s["step_index"] for s in steps], [0, 1, 2, 3])

    def test_leased_queue_sweeper_requeues_expired_leases_and_dead_letters(self) -> None:
        task = self.queue.enqueue(
            queue_name="agent", task_type="agent.run", owner_id=self.owner_id,
            payload={"run_id": "r-1"}, idempotency_key="idem-1", max_attempts=2,
        )
        # Duplicate idempotency key returns same task without duplicating.
        dup = self.queue.enqueue(
            queue_name="agent", task_type="agent.run", owner_id=self.owner_id,
            payload={"run_id": "r-1"}, idempotency_key="idem-1", max_attempts=2,
        )
        self.assertEqual(task.id, dup.id)

        t0 = datetime.now(timezone.utc)
        claimed1 = self.queue.claim_next(queue_name="agent", worker_id="w-1", lease_seconds=30, now=t0)
        self.assertIsNotNone(claimed1)
        self.assertEqual(claimed1.attempt_count, 1)

        # Worker w-1 crashes without completing; sweeper requeues after lease expires.
        requeued, dlq = self.queue.sweep_expired_leases(now=t0 + timedelta(seconds=45))
        self.assertEqual((requeued, dlq), (1, 0))

        # Worker w-2 claims attempt 2 and also crashes -> sweeper moves to dead_letter.
        claimed2 = self.queue.claim_next(queue_name="agent", worker_id="w-2", lease_seconds=30, now=t0 + timedelta(seconds=46))
        self.assertIsNotNone(claimed2)
        self.assertEqual(claimed2.attempt_count, 2)
        requeued2, dlq2 = self.queue.sweep_expired_leases(now=t0 + timedelta(seconds=90))
        self.assertEqual((requeued2, dlq2), (0, 1))

    def test_fastapi_routes_and_sse_last_event_id_replay(self) -> None:
        self._seed_recruiter_thread()
        llm = ScriptedLLMGateway(
            [
                ThreadAnalysisLLMOutput(
                    summary="Interview Tuesday 3 PM.",
                    categories=["interview"],
                    response_needed="yes",
                    draft_subject="Re: Senior AI Engineer Interview",
                    draft_body="Hi Sarah, sounds great!",
                )
            ]
        )
        app = FastAPI()
        app.state.orchestration_store = self.store
        app.state.task_queue = self.queue
        app.state.orchestrator = JarvisOrchestrator(store=self.store, llm=llm, policy=self.policy)
        req = Request({"type": "http", "method": "POST", "path": "/v1/threads/t-1/analyze", "headers": [], "app": app})

        resp = analyze_thread(
            "t-1",
            ThreadAnalyzeRequest(mailbox=self.mailbox),
            req,
            x_jarvis_owner=self.owner_id,
            idempotency_key="api-idem-1",
        )
        self.assertEqual(resp["output"]["status"], "waiting_approval")
        action = resp["output"]["proposed_actions"][0]

        # Approve via API route.
        approve_resp = approve_action(
            action["payload"]["approval_id"],
            ApprovalConfirmRequest(canonical_payload_hash=action["canonical_payload_hash"]),
            req,
            x_jarvis_owner=self.owner_id,
        )
        self.assertEqual(approve_resp["approval"]["status"], "approved")
        self.assertEqual(len(approve_resp["executions"]), 1)

        # SSE replay with Last-Event-ID=1 returns only events after seq_id 1.
        sse = stream_run_events(req, run_id=resp["run_id"], last_event_id="1", x_jarvis_owner=self.owner_id)

        async def _collect() -> str:
            parts: list[str] = []
            async for chunk in sse.body_iterator:
                parts.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))
            return "".join(parts)

        chunks = asyncio.run(_collect())
        self.assertIn("id: 2", chunks)
        self.assertNotIn("id: 1\n", chunks)


if __name__ == "__main__":
    unittest.main()
