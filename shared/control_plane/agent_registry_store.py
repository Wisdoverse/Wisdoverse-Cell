"""SQLAlchemy adapter for control-plane agent registry persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import AgentRoleId, CompanyId

from .agent_registry_ports import AgentRoleChangedError, ControlPlaneAgentRegistryStore
from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain.agent_role import validate_agent_role_contract_update
from .domain.execution_policy import intent_hash
from .domain_records import agent_role_record
from .models import AgentRole, ApprovalStatus, AuditEvent, CompanyContext
from .store_utils import model_values, now_utc, to_db_value
from .tables import AgentRoleTable


class SqlAlchemyControlPlaneAgentRegistryStore(ControlPlaneAgentRegistryStore):
    """Session-scoped control-plane agent registry store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)
        self._audits = SqlAlchemyControlPlaneAuditEventStore(session)

    async def insert_default_company_if_absent(self, company: CompanyContext) -> None:
        await self._companies.insert_default_company_if_absent(company)

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        return await self._companies.create_company(company)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def create_agent_role(self, role: AgentRole) -> AgentRole:
        row = AgentRoleTable(**model_values(role))
        self._session.add(row)
        await self._session.flush()
        return agent_role_record(row)

    async def get_agent_role(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
    ) -> AgentRole | None:
        row = await self._get_agent_role_row(company_id=company_id, agent_id=agent_id)
        return agent_role_record(row) if row is not None else None

    async def _get_agent_role_row(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
        lock: bool = False,
    ) -> AgentRoleTable | None:
        query = select(AgentRoleTable).where(
            AgentRoleTable.company_id == company_id,
            AgentRoleTable.agent_id == agent_id,
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        result = await self._session.execute(query)
        return result.scalar_one_or_none()

    async def list_agent_roles(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        agent_kind: str | None = None,
        interaction_mode: str | None = None,
        adapter_type: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> list[AgentRole]:
        query = select(AgentRoleTable).where(AgentRoleTable.company_id == company_id)
        if status:
            query = query.where(AgentRoleTable.status == status)
        if agent_kind:
            query = query.where(AgentRoleTable.agent_kind == agent_kind)
        if interaction_mode:
            query = query.where(AgentRoleTable.interaction_mode == interaction_mode)
        if adapter_type:
            query = query.where(AgentRoleTable.adapter_type == adapter_type)
        if search:
            pattern = f"%{search}%"
            query = query.where(
                or_(
                    AgentRoleTable.agent_id.ilike(pattern),
                    AgentRoleTable.display_name.ilike(pattern),
                    AgentRoleTable.role.ilike(pattern),
                    AgentRoleTable.title.ilike(pattern),
                )
            )
        result = await self._session.execute(
            query.order_by(AgentRoleTable.created_at.desc()).limit(limit)
        )
        return [agent_role_record(row) for row in result.scalars().all()]

    async def update_agent_role(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
        values: dict[str, Any],
        expected_updated_at: datetime | None = None,
    ) -> AgentRole | None:
        row = await self._get_agent_role_row(company_id=company_id, agent_id=agent_id, lock=True)
        if row is None:
            return None
        persisted = row.updated_at.replace(tzinfo=row.updated_at.tzinfo or UTC)
        if expected_updated_at is not None:
            expected = expected_updated_at.replace(tzinfo=expected_updated_at.tzinfo or UTC)
            if expected != persisted:
                raise AgentRoleChangedError(agent_id)

        if "agent_kind" in values or "interaction_mode" in values:
            validate_agent_role_contract_update(
                row.agent_id,
                (row.agent_kind, row.interaction_mode),
                (
                    values.get("agent_kind", row.agent_kind),
                    values.get("interaction_mode", row.interaction_mode),
                ),
            )
        before = (
            (row.status, intent_hash(agent_role_record(row), {}, None))
            if row.heartbeat_approval_id
            else None
        )
        for key, value in values.items():
            db_key = "metadata_json" if key == "metadata" else key
            setattr(row, db_key, to_db_value(value))
        if before is not None:
            after = (row.status, intent_hash(agent_role_record(row), {}, None))
            if before != after:
                approvals = SqlAlchemyControlPlaneApprovalStore(self._session)
                review = await approvals.lock_heartbeat_review(row)
                now = now_utc()
                if review is None or not await approvals.heartbeat_review_closed(review[0], now=now):
                    if review is not None:
                        await approvals.close_pending_heartbeat_review(
                            review[0], ApprovalStatus.CANCELLED, now=now
                        )
                    row.heartbeat_approval_id = None
        # Edit preconditions must advance even when the wall clock repeats or goes backwards.
        row.updated_at = max(now_utc(), persisted + timedelta(microseconds=1))
        await self._session.flush()
        return agent_role_record(row)

    async def update_agent_role_status(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
        status: str,
        expected_updated_at: datetime | None = None,
    ) -> AgentRole | None:
        return await self.update_agent_role(
            company_id=company_id,
            agent_id=agent_id,
            values={"status": status},
            expected_updated_at=expected_updated_at,
        )

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._audits.append_audit_event(event)
