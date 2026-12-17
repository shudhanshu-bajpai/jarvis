"""Bounded, durable multi-step orchestration runner with step-level crash resume.

Enforces blueprint bounds:
- max_steps (default 8)
- max_replans (default 2)
- explicit token budget
- concurrent execution of independent `read_only` tools, sequential `propose_write`
- step-level checkpointing to PostgreSQL so a crashed worker resumes from the
  last committed step without re-executing completed steps.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .context_builder import ContextBuilder
from .contracts import (
    AgentInput,
    AgentOutput,
    PlannerLLMOutput,
    PlanStep,
    QAAnswerLLMOutput,
    ToolResult,
    UsageMetrics,
)
from .llm_gateway import LLMGateway
from .registry import ToolExecutionContext, ToolRegistry
from .store import OrchestrationStore


PLANNER_SYSTEM_PROMPT = """You are Jarvis's bounded task planner.
Given the user's goal and the list of authorized READ-ONLY / PROPOSE-ONLY tools, produce a concise, bounded plan.
Rules:
1. Only use tools from the provided tool catalog.
2. Prefer minimal steps. Independent read calls should have empty `depends_on` so they run concurrently.
3. Never assume write capabilities exist; you can only gather evidence or propose drafts.
4. Return ONLY valid JSON matching the PlannerLLMOutput schema.
"""


class BoundedOrchestrationRunner:
    """Durable step-by-step planner and executor over OrchestrationStore."""

    def __init__(
        self,
        *,
        store: OrchestrationStore,
        registry: ToolRegistry,
        context_builder: ContextBuilder,
        llm: LLMGateway,
    ) -> None:
        self.store = store
        self.registry = registry
        self.context_builder = context_builder
        self.llm = llm

    async def execute(self, agent_input: AgentInput) -> AgentOutput:
        authorized = frozenset(agent_input.authorized_tools)
        tool_ctx = ToolExecutionContext(
            owner_id=agent_input.owner_id,
            mailbox=agent_input.mailbox,
            run_id=agent_input.run_id,
            authorized_tools=authorized,
        )

        # Load any previously committed steps for crash-resume.
        existing_steps = {
            int(step["step_index"]): step
            for step in self.store.list_run_steps(agent_input.run_id)
            if step["status"] == "completed"
        }

        total_usage = UsageMetrics()
        observations: list[dict[str, Any]] = []
        steps_executed = 0
        replans_used = 0

        # Step 0: Plan (or resume cached plan from checkpoint).
        if 0 in existing_steps and existing_steps[0].get("output_json"):
            plan = PlannerLLMOutput.model_validate(existing_steps[0]["output_json"])
        else:
            tool_catalog = self.registry.describe_for_prompt(authorized)
            plan_prompt = json.dumps(
                {
                    "goal": agent_input.goal,
                    "trigger_type": agent_input.trigger_type,
                    "source_refs": [ref.model_dump() for ref in agent_input.source_refs],
                    "authorized_tools": tool_catalog,
                    "max_steps": agent_input.budget.max_steps,
                }
            )
            self.store.record_step_started(
                run_id=agent_input.run_id,
                step_index=0,
                step_type="plan",
                name="orchestrator.plan",
                input_payload={"goal": agent_input.goal, "tool_count": len(tool_catalog)},
            )
            self.store.append_run_event(
                run_id=agent_input.run_id,
                owner_id=agent_input.owner_id,
                event_type="planning",
                payload={"goal": agent_input.goal},
            )
            plan_call = self.llm.generate_structured(
                tier="fast",
                system_prompt=PLANNER_SYSTEM_PROMPT,
                user_prompt=plan_prompt,
                response_model=PlannerLLMOutput,
            )
            plan = plan_call.parsed
            assert isinstance(plan, PlannerLLMOutput)
            self._accumulate_usage(total_usage, plan_call.usage)
            self.store.record_step_completed(
                run_id=agent_input.run_id,
                step_index=0,
                status="completed",
                output_payload=plan.model_dump(mode="json"),
                model=plan_call.usage.model,
                prompt_version="planner_v1",
                input_tokens=plan_call.usage.input_tokens,
                cached_tokens=plan_call.usage.cached_tokens,
                output_tokens=plan_call.usage.output_tokens,
                latency_ms=plan_call.usage.latency_ms,
                cost_usd=plan_call.usage.cost_usd,
            )

        if plan.direct_answer and not plan.steps:
            return AgentOutput(status="completed", summary=plan.direct_answer, usage=total_usage)

        # Execute bounded plan waves (independent read_only steps run concurrently).
        pending_steps: list[PlanStep] = list(plan.steps[: agent_input.budget.max_steps])
        completed_plan_indices: set[int] = set()
        next_checkpoint_idx = 1
        budget_exhausted = False

        while pending_steps:
            if steps_executed >= agent_input.budget.max_steps:
                budget_exhausted = True
                break
            if (total_usage.input_tokens + total_usage.output_tokens) >= agent_input.budget.max_tokens:
                budget_exhausted = True
                break

            ready = [
                step
                for step in pending_steps
                if all(dep in completed_plan_indices for dep in step.depends_on)
            ]
            if not ready:
                if replans_used >= agent_input.budget.max_replans:
                    budget_exhausted = True
                    break
                replans_used += 1
                # Break dependency deadlock cleanly.
                ready = [pending_steps[0]]

            # Separate concurrent read_only wave from sequential propose_write steps.
            read_wave: list[PlanStep] = []
            serial_wave: list[PlanStep] = []
            for step in ready:
                reg = self.registry.get(step.tool_name)
                if reg and reg.tool_class == "read_only":
                    read_wave.append(step)
                else:
                    serial_wave.append(step)

            if read_wave:
                wave_budget = min(len(read_wave), agent_input.budget.max_steps - steps_executed)
                batch = read_wave[:wave_budget]
                results = await asyncio.gather(
                    *(
                        self._run_or_resume_tool_step(
                            run_id=agent_input.run_id,
                            owner_id=agent_input.owner_id,
                            checkpoint_index=next_checkpoint_idx + offset,
                            step=step,
                            existing_steps=existing_steps,
                            tool_ctx=tool_ctx,
                        )
                        for offset, step in enumerate(batch)
                    )
                )
                for step, result in zip(batch, results):
                    observations.append({"step": step.step_index, "tool": step.tool_name, "result": result.model_dump(mode="json")})
                    completed_plan_indices.add(step.step_index)
                    pending_steps.remove(step)
                    steps_executed += 1
                    next_checkpoint_idx += 1

            for step in serial_wave:
                if steps_executed >= agent_input.budget.max_steps:
                    budget_exhausted = True
                    break
                result = await self._run_or_resume_tool_step(
                    run_id=agent_input.run_id,
                    owner_id=agent_input.owner_id,
                    checkpoint_index=next_checkpoint_idx,
                    step=step,
                    existing_steps=existing_steps,
                    tool_ctx=tool_ctx,
                )
                observations.append({"step": step.step_index, "tool": step.tool_name, "result": result.model_dump(mode="json")})
                completed_plan_indices.add(step.step_index)
                pending_steps.remove(step)
                steps_executed += 1
                next_checkpoint_idx += 1

        # Final synthesis step.
        synth_idx = next_checkpoint_idx
        packet = self.context_builder.build_qa_context(
            owner_mailbox=agent_input.mailbox,
            question=agent_input.goal,
            tool_observations=observations,
            max_context_tokens=min(10_000, agent_input.budget.max_tokens // 2),
        )
        self.store.record_step_started(
            run_id=agent_input.run_id,
            step_index=synth_idx,
            step_type="llm",
            name="orchestrator.synthesize",
            input_payload={"observation_count": len(observations)},
        )
        synth_call = self.llm.generate_structured(
            tier="fast",
            system_prompt=packet.system_prefix,
            user_prompt=packet.dynamic_prompt,
            response_model=QAAnswerLLMOutput,
        )
        synth = synth_call.parsed
        assert isinstance(synth, QAAnswerLLMOutput)
        self._accumulate_usage(total_usage, synth_call.usage)

        self.store.record_step_completed(
            run_id=agent_input.run_id,
            step_index=synth_idx,
            status="completed",
            output_payload=synth.model_dump(mode="json"),
            model=synth_call.usage.model,
            prompt_version="qa_synth_v1",
            input_tokens=synth_call.usage.input_tokens,
            cached_tokens=synth_call.usage.cached_tokens,
            output_tokens=synth_call.usage.output_tokens,
            latency_ms=synth_call.usage.latency_ms,
            cost_usd=synth_call.usage.cost_usd,
        )

        final_status = "partial" if budget_exhausted else "completed"
        output = AgentOutput(
            status=final_status,  # type: ignore[arg-type]
            summary=synth.answer,
            evidence=synth.evidence,
            missing_facts=synth.missing_information,
            usage=total_usage,
        )
        self.store.append_run_event(
            run_id=agent_input.run_id,
            owner_id=agent_input.owner_id,
            event_type="run_completed",
            payload=output.model_dump(mode="json"),
        )
        return output

    async def _run_or_resume_tool_step(
        self,
        *,
        run_id: str,
        owner_id: str,
        checkpoint_index: int,
        step: PlanStep,
        existing_steps: dict[int, dict[str, Any]],
        tool_ctx: ToolExecutionContext,
    ) -> ToolResult:
        # Crash-resume: skip tool execution if this step already committed cleanly.
        if checkpoint_index in existing_steps and existing_steps[checkpoint_index].get("output_json"):
            return ToolResult.model_validate(existing_steps[checkpoint_index]["output_json"])

        self.store.record_step_started(
            run_id=run_id,
            step_index=checkpoint_index,
            step_type="tool",
            name=step.tool_name,
            input_payload={"plan_step": step.step_index, "arguments": step.arguments},
        )
        self.store.append_run_event(
            run_id=run_id,
            owner_id=owner_id,
            event_type="tool_started",
            payload={"step_index": checkpoint_index, "tool": step.tool_name},
        )
        started = time.monotonic()
        result = await self.registry.invoke(step.tool_name, step.arguments, tool_ctx)
        latency_ms = int((time.monotonic() - started) * 1000)

        self.store.record_step_completed(
            run_id=run_id,
            step_index=checkpoint_index,
            status="completed" if result.status == "ok" else "failed",
            output_payload=result.model_dump(mode="json"),
            latency_ms=latency_ms,
            error_code=result.error_code,
        )
        self.store.append_run_event(
            run_id=run_id,
            owner_id=owner_id,
            event_type="tool_completed",
            payload={"step_index": checkpoint_index, "tool": step.tool_name, "status": result.status},
        )
        return result

    @staticmethod
    def _accumulate_usage(target: UsageMetrics, delta: UsageMetrics) -> None:
        target.input_tokens += delta.input_tokens
        target.cached_tokens += delta.cached_tokens
        target.output_tokens += delta.output_tokens
        target.cost_usd = round(target.cost_usd + delta.cost_usd, 6)
        target.latency_ms += delta.latency_ms
        if delta.model:
            target.model = delta.model
