"""Unified Tool interface and registry for Wisdoverse Cell.

All external capabilities (Feishu API, OP API, LLM, Git, etc.) implement
the Tool interface. ToolRegistry provides global capability discovery.
Coordinator uses it to assign tools per agent per task.

Design principle: fail-closed defaults via build_tool().
"""
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

from shared.config import settings
from shared.control_plane.context import get_current_run_context
from shared.schemas.coordinator import DispatchPermissions
from shared.utils.logger import get_logger

from .budget_events import publish_budget_usage_recorded

logger = get_logger("infra.tool_registry")


class ToolMeta(BaseModel):
    """Tool metadata with fail-closed defaults."""

    name: str
    description: str
    is_read_only: bool = False
    is_concurrency_safe: bool = False
    is_destructive: bool = False
    should_defer: bool = False
    requires_approval: bool = False
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    budget_scope: str | None = None


class ToolContext(BaseModel):
    """Execution context passed to tools."""

    agent_id: str
    approval_id: str | None = None
    task_id: str | None = None
    workflow_id: str | None = None
    trace_id: str | None = None
    company_id: str | None = None
    run_id: str | None = None
    goal_id: str | None = None
    work_item_id: str | None = None
    budget_scope: str | None = None
    budget_scope_id: str | None = None
    budget_period: str | None = None
    control_plane_session_provider: Any = None


class ToolResult(BaseModel):
    """Standard tool execution result."""

    success: bool
    data: dict[str, Any] = {}
    error: str | None = None


class Tool(ABC):
    """Base class for all tools."""

    meta: ToolMeta

    @abstractmethod
    async def execute(self, input: dict, context: ToolContext) -> ToolResult:
        ...


class _FunctionalTool(Tool):
    """Tool backed by an async handler function (created by build_tool)."""

    def __init__(self, meta: ToolMeta, handler: Callable[[dict, ToolContext], Awaitable[ToolResult]]):
        self.meta = meta
        self._handler = handler

    async def execute(self, input: dict, context: ToolContext) -> ToolResult:
        cost_usd = self.meta.estimated_cost_usd
        owner = None
        if cost_usd != 0:
            from shared.control_plane.paid_attempt import PaidAttempt

            enforced = _tool_budget_enforced()
            if enforced:
                context = context.model_copy()
            model = f"tool:{self.meta.name}"
            scope = context.budget_scope
            if scope is None:
                scope = self.meta.budget_scope
            owner = PaidAttempt(
                company_id=context.company_id,
                source_agent_id=context.agent_id,
                run_id=context.run_id,
                trace_id=context.trace_id,
                scope=scope if scope is not None else settings.control_plane_tool_budget_scope,
                scope_id=context.budget_scope_id,
                period=(
                    context.budget_period
                    if context.budget_period is not None
                    else settings.control_plane_tool_budget_period
                ),
                goal_id=context.goal_id,
                work_item_id=context.work_item_id,
                enforced=enforced,
                session_provider=context.control_plane_session_provider,
            )

        await _ensure_tool_approval(self.meta, context)
        hold = await owner.reserve(model=model, estimated_cost_usd=cost_usd) if owner else None
        result = await self._handler(input, context)
        if result.success and owner is not None:
            await owner.record(hold=hold, cost_usd=cost_usd, publish=publish_budget_usage_recorded)
        return result


def build_tool(
    name: str,
    description: str,
    handler: Callable[[dict, ToolContext], Awaitable[ToolResult]],
    *,
    is_read_only: bool = False,
    is_concurrency_safe: bool = False,
    is_destructive: bool = False,
    should_defer: bool = False,
    requires_approval: bool = False,
    estimated_cost_usd: float = 0.0,
    budget_scope: str | None = None,
) -> Tool:
    """Factory: create a Tool with fail-closed defaults."""
    meta = ToolMeta(
        name=name,
        description=description,
        is_read_only=is_read_only,
        is_concurrency_safe=is_concurrency_safe,
        is_destructive=is_destructive,
        should_defer=should_defer,
        requires_approval=requires_approval,
        estimated_cost_usd=estimated_cost_usd,
        budget_scope=budget_scope,
    )
    return _FunctionalTool(meta=meta, handler=handler)


def _tool_budget_enforced() -> bool:
    return getattr(settings, "control_plane_tool_budget_enforced", False) is True


def _approval_enforced() -> bool:
    return getattr(settings, "control_plane_approval_enforced", False) is True


def _tool_requires_approval(meta: ToolMeta) -> bool:
    return meta.requires_approval or meta.is_destructive


async def _ensure_tool_approval(meta: ToolMeta, context: ToolContext) -> None:
    if not _tool_requires_approval(meta):
        return
    if not (settings.control_plane_enabled or _approval_enforced()):
        return

    try:
        from shared.control_plane.approval_gate import ApprovalGateService

        current = get_current_run_context()
        service = ApprovalGateService(
            source_agent_id=context.agent_id,
            session_provider=context.control_plane_session_provider,
            default_company_id=(
                context.company_id
                or (current.company_id if current is not None else None)
                or settings.control_plane_company_id
            ),
            enabled=True,
            enforced=_approval_enforced(),
        )
        await service.ensure_approved_for_sensitive_action(context.approval_id)
    except Exception:
        if _approval_enforced():
            raise
        logger.warning(
            "tool_approval_check_failed",
            tool_name=meta.name,
            agent_id=context.agent_id,
            exc_info=True,
        )


class ToolRegistry:
    """Global tool registry. Coordinator queries this to discover capabilities."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._raw_schemas: dict[str, dict] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.meta.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def list_for_agent(
        self,
        agent_id: str,
        permissions: DispatchPermissions | None = None,
    ) -> list[Tool]:
        """Return tools available to an agent, filtered by permissions."""
        tools = list(self._tools.values())
        if permissions:
            if permissions.allowed_tools is not None:
                allowed = set(permissions.allowed_tools)
                tools = [t for t in tools if t.meta.name in allowed]
            denied = set(permissions.denied_tools)
            tools = [t for t in tools if t.meta.name not in denied]
        return tools

    def get_read_only(self) -> list[Tool]:
        return [t for t in self._tools.values() if t.meta.is_read_only]

    def get_deferred(self) -> list[str]:
        return [t.meta.name for t in self._tools.values() if t.meta.should_defer]

    def register_raw_schema(self, name: str, schema: dict) -> None:
        """Store the original Anthropic-format schema dict for a tool."""
        self._raw_schemas[name] = schema

    # -- Deferred tool loading extensions --

    def _tool_to_anthropic_schema(self, tool: Tool) -> dict:
        """Convert a Tool to Anthropic API tool-definition format.

        Returns the raw schema if registered, otherwise a minimal stub.
        """
        if tool.meta.name in self._raw_schemas:
            return self._raw_schemas[tool.meta.name]
        return {
            "name": tool.meta.name,
            "description": tool.meta.description,
            "input_schema": {"type": "object", "properties": {}},
        }

    def to_anthropic_schemas(
        self, active_deferred: set[str] | None = None,
    ) -> list[dict]:
        """Build tool schemas for the Anthropic API.

        - Non-deferred tools: full schema via ``_tool_to_anthropic_schema``.
        - Deferred tools in *active_deferred*: full schema (loaded by search).
        - Other deferred tools: lightweight stub.
        - ``tool_search`` meta-tool is always appended last.
        """
        active = active_deferred or set()
        schemas: list[dict] = []
        for tool in self._tools.values():
            if not tool.meta.should_defer or tool.meta.name in active:
                schemas.append(self._tool_to_anthropic_schema(tool))
            else:
                schemas.append({
                    "name": tool.meta.name,
                    "description": tool.meta.description,
                    "input_schema": {"type": "object", "properties": {}},
                })
        schemas.append(self.tool_search_schema())
        return schemas

    def search_tools(self, query: str) -> list[dict]:
        """Search deferred tools by name or description (case-insensitive substring).

        Returns Anthropic schemas for matches (raw schema if registered).
        """
        q = query.lower()
        results: list[dict] = []
        for tool in self._tools.values():
            if not tool.meta.should_defer:
                continue
            if q in tool.meta.name.lower() or q in tool.meta.description.lower():
                results.append(self._tool_to_anthropic_schema(tool))
        return results

    @staticmethod
    def tool_search_schema() -> dict:
        """Return the ``tool_search`` meta-tool definition."""
        return {
            "name": "tool_search",
            "description": (
                "Search available deferred tools. Provide a keyword and receive "
                "full schemas for matching tools."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search keyword, matched against tool names or descriptions.",
                    },
                },
                "required": ["query"],
            },
        }
