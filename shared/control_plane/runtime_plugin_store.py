"""SQLAlchemy adapter for the control-plane runtime plugin."""
from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import AgentRunId, CompanyId

from .agent_run_store import SqlAlchemyControlPlaneAgentRunStore
from .bootstrap import (
    ensure_core_organization_role_agents,
    ensure_core_runtime_agent_roles,
)
from .bootstrap_store import SqlAlchemyControlPlaneRoleBootstrapStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .models import AgentRun, CompanyContext
from .run_evidence_store import SqlAlchemyControlPlaneRunEvidenceStore
from .runtime_plugin_ports import ControlPlaneRuntimePluginStore


class SqlAlchemyControlPlaneRuntimePluginStore(
    SqlAlchemyControlPlaneRunEvidenceStore, ControlPlaneRuntimePluginStore
):
    """Session-scoped runtime plugin store."""

    def __init__(self, session: AsyncSession):
        super().__init__(session)
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)
        self._agent_runs = SqlAlchemyControlPlaneAgentRunStore(session)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        return await self._companies.create_company(company)

    async def create_agent_run(self, run: AgentRun) -> AgentRun:
        return await self._agent_runs.create_agent_run(run)

    async def get_agent_run_for_update(self, run_id: str) -> AgentRun | None:
        return await self._agent_runs.get_agent_run_for_update(AgentRunId(run_id))

    async def update_agent_run_status(
        self,
        run_id: str,
        status: Any,
        **values: Any,
    ) -> AgentRun | None:
        return await self._agent_runs.update_agent_run_status(
            run_id,
            status,
            **values,
        )

    async def ensure_core_organization_role_agents(
        self,
        *,
        company_id: CompanyId,
        company_name: str,
    ) -> list[str]:
        return await ensure_core_organization_role_agents(
            SqlAlchemyControlPlaneRoleBootstrapStore(self._session),
            company_id=company_id,
            company_name=company_name,
        )

    async def ensure_core_runtime_agent_roles(
        self,
        *,
        company_id: CompanyId,
        company_name: str,
    ) -> list[str]:
        return await ensure_core_runtime_agent_roles(
            SqlAlchemyControlPlaneRoleBootstrapStore(self._session),
            company_id=company_id,
            company_name=company_name,
        )
