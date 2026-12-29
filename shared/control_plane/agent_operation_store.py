"""SQLAlchemy adapter for control-plane agent execution operations."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, literal, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import AgentRoleId, AgentRunId, CompanyId

from .agent_operation_ports import ControlPlaneAgentOperationStore, HeartbeatCandidate
from .agent_registry_store import SqlAlchemyControlPlaneAgentRegistryStore
from .agent_run_store import SqlAlchemyControlPlaneAgentRunStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain_records import agent_role_record
from .execution_models import ExecutionLeaseTable
from .models import AgentRole, AgentRun, CompanyContext
from .run_evidence_store import SqlAlchemyControlPlaneRunEvidenceStore
from .tables import AgentRoleTable, AgentRunTable


class SqlAlchemyControlPlaneAgentOperationStore(
    SqlAlchemyControlPlaneRunEvidenceStore, ControlPlaneAgentOperationStore
):
    """Session-scoped store for wakeup and heartbeat operations."""

    def __init__(self, session: AsyncSession):
        from .execution_store import SqlAlchemyExecutionGovernanceStore

        super().__init__(session)
        self.execution_governance = SqlAlchemyExecutionGovernanceStore(session)
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)
        self._agents = SqlAlchemyControlPlaneAgentRegistryStore(session)
        self._agent_runs = SqlAlchemyControlPlaneAgentRunStore(session)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def get_agent_role(
        self, *, company_id: CompanyId, agent_id: AgentRoleId
    ) -> AgentRole | None:
        return await self._agents.get_agent_role(
            company_id=company_id,
            agent_id=agent_id,
        )

    async def list_agent_roles(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        limit: int = 100,
    ) -> list[AgentRole]:
        return await self._agents.list_agent_roles(
            company_id=company_id,
            status=status,
            limit=limit,
        )

    async def list_heartbeat_candidates(
        self, *, company_id: CompanyId, cursor: str | None, limit: int
    ) -> list[HeartbeatCandidate]:
        config = AgentRoleTable.adapter_config
        postgresql = self._session.get_bind().dialect.name == "postgresql"
        if postgresql:
            enabled = config["heartbeat_enabled"]
            opted_in = (func.json_typeof(enabled) == "boolean") & (enabled.as_string() == "true")
        else:
            opted_in = func.json_type(config, "$.heartbeat_enabled") == "true"
        roles = select(
            AgentRoleTable.agent_id,
            config["heartbeat_interval_seconds"].label("heartbeat_interval"),
        ).where(
            AgentRoleTable.company_id == company_id,
            AgentRoleTable.status == "active",
            opted_in,
        )
        if cursor is not None:
            roles = roles.where(AgentRoleTable.agent_id > cursor)
        page = roles.order_by(AgentRoleTable.agent_id).limit(limit).subquery()
        latest_run = (
            select(AgentRunTable.run_id)
            .where(AgentRunTable.company_id == company_id, AgentRunTable.agent_id == page.c.agent_id)
            .order_by(AgentRunTable.started_at.desc(), AgentRunTable.run_id.desc())
            .limit(1)
            .correlate(page)
        )
        # A newer work-linked run can hide an abandoned role heartbeat in the run history.
        lease = ExecutionLeaseTable
        recovery_run_id = (
            select(lease.run_id)
            .join(AgentRunTable, AgentRunTable.run_id == lease.run_id)
            .where(
                lease.company_id == company_id,
                lease.resource_id == literal("agent:") + page.c.agent_id,
                or_(
                    lease.state == "recovery_required",
                    and_(lease.state == "running", lease.expires_at <= datetime.now(UTC)),
                ),
                AgentRunTable.company_id == company_id,
                AgentRunTable.agent_id == page.c.agent_id,
                AgentRunTable.status == "running",
                AgentRunTable.work_item_id.is_(None),
                AgentRunTable.goal_id.is_(None),
                AgentRunTable.input_event["payload"]["trigger"].as_string() == "scheduled_heartbeat",
            )
            .order_by(lease.created_at.desc(), lease.execution_id.desc())
            .limit(1)
            .correlate(page)
            .scalar_subquery()
        )
        candidates = select(page.c.agent_id, page.c.heartbeat_interval).select_from(page)
        latest_run_at = func.coalesce(AgentRunTable.completed_at, AgentRunTable.started_at)
        if postgresql:
            run = latest_run.with_only_columns(
                AgentRunTable.status, latest_run_at.label("latest_run_at")
            ).lateral()
            candidates = candidates.add_columns(run.c.status, run.c.latest_run_at).outerjoin(
                run, true()
            )
        else:
            candidates = candidates.add_columns(AgentRunTable.status, latest_run_at).outerjoin(
                AgentRunTable, AgentRunTable.run_id == latest_run.scalar_subquery()
            )
        rows = await self._session.execute(
            candidates.add_columns(recovery_run_id).order_by(page.c.agent_id)
        )
        return [HeartbeatCandidate(*row) for row in rows]

    async def get_heartbeat_roles(
        self, *, company_id: CompanyId, agent_ids: list[str]
    ) -> dict[str, AgentRole]:
        rows = await self._session.scalars(
            select(AgentRoleTable)
            .where(
                AgentRoleTable.company_id == company_id,
                AgentRoleTable.agent_id.in_(agent_ids),
                AgentRoleTable.status == "active",
            )
            .execution_options(populate_existing=True)
        )
        return {row.agent_id: agent_role_record(row) for row in rows}

    async def create_agent_run(self, run: AgentRun) -> AgentRun:
        return await self._agent_runs.create_agent_run(run)

    async def get_agent_run(self, run_id: str) -> AgentRun | None:
        return await self._agent_runs.get_agent_run(AgentRunId(run_id))

    async def list_agent_runs(
        self,
        *,
        company_id: CompanyId,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[AgentRun]:
        return await self._agent_runs.list_agent_runs(
            company_id=company_id,
            agent_id=agent_id,
            limit=limit,
        )

    async def update_agent_run_status(
        self,
        run_id: str,
        status: Any,
        **values: Any,
    ) -> AgentRun | None:
        return await self._agent_runs.update_agent_run_status(
            AgentRunId(run_id),
            status,
            **values,
        )
