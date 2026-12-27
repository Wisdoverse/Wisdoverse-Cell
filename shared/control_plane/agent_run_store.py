"""SQLAlchemy adapter for control-plane agent run persistence."""
from __future__ import annotations

from datetime import UTC
from enum import Enum
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import AgentRunId, CompanyId

from .agent_run_ports import ControlPlaneAgentRunStore
from .domain.agent_run import TERMINAL_STATUSES as AGENT_RUN_TERMINAL_STATUSES
from .domain_records import agent_run_record
from .models import AgentRun, AgentRunStatus
from .store_utils import model_values, now_utc
from .tables import AgentRunTable


class SqlAlchemyControlPlaneAgentRunStore(ControlPlaneAgentRunStore):
    """Session-scoped control-plane agent run store."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def create_agent_run(self, run: AgentRun) -> AgentRun:
        row = AgentRunTable(**model_values(run))
        self._session.add(row)
        await self._session.flush()
        return agent_run_record(row)

    async def get_agent_run(self, run_id: AgentRunId) -> AgentRun | None:
        row = await self._get_agent_run_row(run_id)
        return agent_run_record(row) if row is not None else None

    async def get_agent_run_for_update(self, run_id: AgentRunId) -> AgentRun | None:
        # FOR NO KEY UPDATE allows foreign-key checks during finalization.
        row = await self._session.get(
            AgentRunTable, run_id, with_for_update={"key_share": True}, populate_existing=True
        )
        return agent_run_record(row) if row is not None else None

    async def _get_agent_run_row(self, run_id: AgentRunId) -> AgentRunTable | None:
        result = await self._session.execute(
            select(AgentRunTable).where(AgentRunTable.run_id == run_id)
        )
        return result.scalar_one_or_none()

    async def list_agent_runs(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        agent_id: str | None = None,
        trace_id: str | None = None,
        goal_id: str | None = None,
        work_item_id: str | None = None,
        limit: int = 50,
    ) -> list[AgentRun]:
        query = select(AgentRunTable).where(AgentRunTable.company_id == company_id)
        if status:
            query = query.where(AgentRunTable.status == status)
        if agent_id:
            query = query.where(AgentRunTable.agent_id == agent_id)
        if trace_id:
            query = query.where(AgentRunTable.trace_id == trace_id)
        if goal_id:
            query = query.where(AgentRunTable.goal_id == goal_id)
        if work_item_id:
            query = query.where(AgentRunTable.work_item_id == work_item_id)
        result = await self._session.execute(
            query.order_by(AgentRunTable.started_at.desc(), AgentRunTable.run_id.desc()).limit(limit)
        )
        return [agent_run_record(row) for row in result.scalars().all()]

    async def update_agent_run_status(
        self,
        run_id: AgentRunId,
        status: AgentRunStatus | str,
        *,
        error_category: str | None = None,
        error_message: str | None = None,
        last_successful_step: str | None = None,
        output_events: list[dict[str, Any]] | None = None,
        cost_usd: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> AgentRun | None:
        status_value = status.value if isinstance(status, Enum) else status
        optional_values: dict[str, Any] = {
            "error_category": error_category,
            "error_message": error_message,
            "last_successful_step": last_successful_step,
            "output_events": output_events,
            "cost_usd": cost_usd,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        values = {name: value for name, value in optional_values.items() if value is not None}
        if status_value in {s.value for s in AGENT_RUN_TERMINAL_STATUSES}:
            values["completed_at"] = now_utc()

        # Preserve pending edits before RETURNING refreshes the identity map.
        await self._session.flush()
        row = await self._session.scalar(
            update(AgentRunTable)
            .where(AgentRunTable.run_id == run_id)
            .values(status=status_value, **values)
            .returning(AgentRunTable)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        run = agent_run_record(row)
        # SQLite returns the new UTC completion timestamp without timezone information.
        completed_at = run.completed_at
        if "completed_at" in values and completed_at is not None:
            run.completed_at = (
                completed_at.replace(tzinfo=UTC) if completed_at.tzinfo is None else completed_at.astimezone(UTC)
            )
        return run

    async def add_agent_run_usage(
        self,
        run_id: AgentRunId,
        *,
        cost_usd: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> AgentRun | None:
        row = await self._session.scalar(
            update(AgentRunTable)
            .where(AgentRunTable.run_id == run_id)
            .values(
                cost_usd=AgentRunTable.cost_usd + cost_usd,
                input_tokens=AgentRunTable.input_tokens + input_tokens,
                output_tokens=AgentRunTable.output_tokens + output_tokens,
            )
            .returning(AgentRunTable)
            .execution_options(populate_existing=True)
        )
        return agent_run_record(row) if row is not None else None
