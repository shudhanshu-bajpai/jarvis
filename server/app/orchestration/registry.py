"""Typed Capability / Tool Registry for the Jarvis Orchestration Plane.

Security invariant:
- Only `read_only` and `propose_write` tools may be registered here.
- Direct external writes (`gmail.send`, `calendar.write`, `drive.delete`) are
  strictly forbidden from this registry and live exclusively in `execution/action_executor.py`.
- Identity (`owner_id`, `mailbox`) is injected server-side via `ToolExecutionContext`
  and never accepted from model arguments.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Type

from pydantic import BaseModel, ValidationError

from .contracts import SourceRef, ToolClass, ToolResult


FORBIDDEN_DIRECT_WRITE_PREFIXES = (
    "gmail.send",
    "gmail.delete",
    "drive.delete",
    "drive.share",
    "calendar.delete",
    "calendar.invite",
)


@dataclass(frozen=True)
class ToolExecutionContext:
    owner_id: str
    mailbox: str
    run_id: str
    authorized_tools: frozenset[str]


ToolHandler = Callable[[BaseModel, ToolExecutionContext], ToolResult | Awaitable[ToolResult]]


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    version: str
    description: str
    tool_class: ToolClass
    input_schema: Type[BaseModel]
    handler: ToolHandler
    timeout_seconds: float = 10.0
    max_output_chars: int = 8_000


class ToolRegistry:
    """Central capability registry enforcing schema validation, auth, timeouts, and output bounds."""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(self, tool: RegisteredTool) -> None:
        if any(tool.name.startswith(prefix) for prefix in FORBIDDEN_DIRECT_WRITE_PREFIXES):
            raise ValueError(
                f"Tool '{tool.name}' is a privileged external write and cannot be registered in ToolRegistry."
            )
        if tool.tool_class not in ("read_only", "propose_write"):
            raise ValueError(f"Unsupported tool class: {tool.tool_class}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def list_tools(self, authorized: frozenset[str] | None = None) -> list[RegisteredTool]:
        tools = [self._tools[name] for name in sorted(self._tools)]
        if authorized is None:
            return tools
        return [tool for tool in tools if tool.name in authorized]

    def describe_for_prompt(self, authorized: frozenset[str]) -> list[dict[str, Any]]:
        """Return deterministic, cache-stable schema descriptions for authorized tools."""
        return [
            {
                "name": tool.name,
                "version": tool.version,
                "class": tool.tool_class,
                "description": tool.description,
                "parameters": tool.input_schema.model_json_schema(),
            }
            for tool in self.list_tools(authorized)
        ]

    async def invoke(
        self,
        tool_name: str,
        raw_arguments: dict[str, Any],
        ctx: ToolExecutionContext,
    ) -> ToolResult:
        tool = self._tools.get(tool_name)
        if tool is None:
            return ToolResult(
                tool_name=tool_name,
                status="error",
                error_code="PERMISSION_DENIED",
                error_message=f"Tool '{tool_name}' is not registered.",
            )
        if tool_name not in ctx.authorized_tools:
            return ToolResult(
                tool_name=tool_name,
                status="error",
                error_code="PERMISSION_DENIED",
                error_message=f"Tool '{tool_name}' is not authorized for this run.",
            )

        try:
            validated_args = tool.input_schema.model_validate(raw_arguments)
        except ValidationError as error:
            return ToolResult(
                tool_name=tool_name,
                status="error",
                error_code="VALIDATION_FAILED",
                error_message=f"Invalid arguments for {tool_name}: {error.errors()[:3]}",
            )

        try:
            coro_or_result = tool.handler(validated_args, ctx)
            if inspect.isawaitable(coro_or_result):
                result = await asyncio.wait_for(coro_or_result, timeout=tool.timeout_seconds)
            else:
                result = coro_or_result
        except asyncio.TimeoutError:
            return ToolResult(
                tool_name=tool_name,
                status="error",
                error_code="TIMEOUT",
                error_message=f"Tool '{tool_name}' exceeded timeout of {tool.timeout_seconds}s.",
            )
        except Exception as error:  # pragma: no cover - defensive boundary
            return ToolResult(
                tool_name=tool_name,
                status="error",
                error_code="INTERNAL_ERROR",
                error_message=f"{type(error).__name__}: {error}",
            )

        return self._enforce_output_bound(result, tool.max_output_chars)

    @staticmethod
    def _enforce_output_bound(result: ToolResult, max_chars: int) -> ToolResult:
        serialized = str(result.data)
        if len(serialized) <= max_chars:
            return result
        summary_preview = serialized[: max_chars - 200]
        return result.model_copy(
            update={
                "data": {
                    "truncated_preview": summary_preview,
                    "original_length": len(serialized),
                    "note": "Output truncated to protect context budget; request a narrower slice if needed.",
                },
                "truncated": True,
            }
        )


def make_source_ref(kind: str, ref_id: str, version: str | None = None) -> SourceRef:
    return SourceRef(kind=kind, ref_id=ref_id, version=version)  # type: ignore[arg-type]
