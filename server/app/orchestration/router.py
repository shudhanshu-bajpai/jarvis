"""Top-level Jarvis Orchestration Router.

Selects the cheapest, safest execution path for every reactive request:
1. Thread inspect / draft -> EmailAgent (cache hit -> Privacy Vault -> single-domain call)
2. Intent chip click      -> EmailAgent.refine_draft_with_chip (fast model, revokes old approvals)
3. Inbox Q&A / multi-step -> BoundedOrchestrationRunner (bounded plan + parallel reads + synthesis)
"""

from __future__ import annotations

import asyncio

from .agents.email_agent import EmailAgent
from .agents.qa_agent import register_default_email_tools
from .context_builder import ContextBuilder
from .contracts import AgentInput, AgentOutput
from .llm_gateway import LLMGateway
from .policy import PolicyEngine
from .registry import ToolRegistry
from .runner import BoundedOrchestrationRunner
from .store import OrchestrationStore


DEFAULT_AUTHORIZED_READ_TOOLS: tuple[str, ...] = (
    "email.read_thread",
    "email.search_local",
    "email.get_voice_samples",
)


class JarvisOrchestrator:
    """Facade coordinating routing, state transitions, and telemetry on agent_runs."""

    def __init__(
        self,
        *,
        store: OrchestrationStore,
        llm: LLMGateway,
        policy: PolicyEngine | None = None,
        registry: ToolRegistry | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or PolicyEngine()
        self.context_builder = ContextBuilder(self.policy)
        self.llm = llm
        self.registry = registry or ToolRegistry()
        if not self.registry.list_tools():
            register_default_email_tools(self.registry, store=self.store, policy=self.policy)
        self.email_agent = EmailAgent(
            store=self.store,
            policy=self.policy,
            context_builder=self.context_builder,
            llm=self.llm,
        )
        self.runner = BoundedOrchestrationRunner(
            store=self.store,
            registry=self.registry,
            context_builder=self.context_builder,
            llm=self.llm,
        )

    def execute_run(self, agent_input: AgentInput) -> AgentOutput:
        """Synchronous entry point suitable for FastAPI workers and CLI/tests."""
        return asyncio.run(self.execute_run_async(agent_input))

    async def execute_run_async(self, agent_input: AgentInput) -> AgentOutput:
        self.store.update_run_status(agent_input.run_id, status="running")
        self.store.append_run_event(
            run_id=agent_input.run_id,
            owner_id=agent_input.owner_id,
            event_type="run_started",
            payload={"trigger_type": agent_input.trigger_type, "goal": agent_input.goal},
        )

        try:
            if agent_input.trigger_type == "thread_inspect":
                output = self.email_agent.analyze_and_draft(agent_input, include_draft=False)
            elif agent_input.trigger_type == "draft_generate":
                output = self.email_agent.analyze_and_draft(agent_input, include_draft=True)
            elif agent_input.trigger_type == "intent_chip":
                output = self.email_agent.refine_draft_with_chip(agent_input)
            else:
                enriched = agent_input
                if not enriched.authorized_tools:
                    enriched = agent_input.model_copy(update={"authorized_tools": DEFAULT_AUTHORIZED_READ_TOOLS})
                output = await self.runner.execute(enriched)

            run_status = "waiting_approval" if output.status == "waiting_approval" else (
                "partial" if output.status == "partial" else (
                    "failed" if output.status == "blocked" else "completed"
                )
            )
            self.store.update_run_status(
                agent_input.run_id,
                status=run_status,
                result=output.model_dump(mode="json"),
                step_count=len(self.store.list_run_steps(agent_input.run_id)),
                input_tokens=output.usage.input_tokens,
                cached_tokens=output.usage.cached_tokens,
                output_tokens=output.usage.output_tokens,
                cost_usd=output.usage.cost_usd,
            )
            return output
        except Exception as error:
            self.store.update_run_status(
                agent_input.run_id,
                status="failed",
                error_code=type(error).__name__,
                error_message=str(error),
            )
            self.store.append_run_event(
                run_id=agent_input.run_id,
                owner_id=agent_input.owner_id,
                event_type="run_failed",
                payload={"error_code": type(error).__name__, "message": str(error)},
            )
            raise
