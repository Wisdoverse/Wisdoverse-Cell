"""SQLAlchemy adapter for control-plane evolution proposal persistence."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import ApprovalRequestId, CompanyId, EvolutionProposalId

from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain_records import evolution_proposal_record
from .evolution_proposal_ports import ControlPlaneEvolutionProposalStore
from .models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    CompanyContext,
    EvolutionProposal,
)
from .store_utils import model_values, now_utc
from .tables import EvolutionProposalTable


class SqlAlchemyControlPlaneEvolutionProposalStore(ControlPlaneEvolutionProposalStore):
    """Session-scoped evolution proposal store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)
        self._approvals = SqlAlchemyControlPlaneApprovalStore(session)
        self._audits = SqlAlchemyControlPlaneAuditEventStore(session)

    async def insert_default_company_if_absent(self, company: CompanyContext) -> None:
        await self._companies.insert_default_company_if_absent(company)

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        return await self._companies.create_company(company)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def request_approval(self, approval: ApprovalRequest) -> ApprovalRequest:
        return await self._approvals.request_approval(approval)

    async def get_approval(self, approval_id: ApprovalRequestId) -> ApprovalRequest | None:
        return await self._approvals.get_approval(approval_id)

    async def resolve_approval(
        self,
        approval_id: ApprovalRequestId,
        *,
        status: ApprovalStatus | str,
        resolved_by: str,
    ) -> ApprovalRequest | None:
        return await self._approvals.resolve_approval(
            approval_id,
            status=status,
            resolved_by=resolved_by,
        )

    async def create_evolution_proposal(self, proposal: EvolutionProposal) -> EvolutionProposal:
        row = EvolutionProposalTable(**model_values(proposal))
        self._session.add(row)
        await self._session.flush()
        return evolution_proposal_record(row)

    async def get_evolution_proposal(
        self, proposal_id: EvolutionProposalId
    ) -> EvolutionProposal | None:
        row = await self._get_evolution_proposal_row(proposal_id)
        return evolution_proposal_record(row) if row is not None else None

    async def _get_evolution_proposal_row(
        self, proposal_id: EvolutionProposalId
    ) -> EvolutionProposalTable | None:
        result = await self._session.execute(
            select(EvolutionProposalTable).where(EvolutionProposalTable.proposal_id == proposal_id)
        )
        return result.scalar_one_or_none()

    async def list_evolution_proposals(
        self,
        *,
        company_id: CompanyId,
        tier: str | None = None,
        approval_state: str | None = None,
        rollout_state: str | None = None,
        scope: str | None = None,
        limit: int = 100,
    ) -> list[EvolutionProposal]:
        query = select(EvolutionProposalTable).where(
            EvolutionProposalTable.company_id == company_id
        )
        if tier:
            query = query.where(EvolutionProposalTable.tier == tier)
        if approval_state:
            query = query.where(EvolutionProposalTable.approval_state == approval_state)
        if rollout_state:
            query = query.where(EvolutionProposalTable.rollout_state == rollout_state)
        if scope:
            query = query.where(EvolutionProposalTable.scope.ilike(f"%{scope}%"))
        result = await self._session.execute(
            query.order_by(EvolutionProposalTable.created_at.desc()).limit(limit)
        )
        return [evolution_proposal_record(row) for row in result.scalars().all()]

    async def update_evolution_proposal_status(
        self,
        proposal_id: EvolutionProposalId,
        *,
        approval_state: str | None = None,
        rollout_state: str | None = None,
        approval_id: ApprovalRequestId | None = None,
    ) -> EvolutionProposal | None:
        row = await self._get_evolution_proposal_row(proposal_id)
        if row is None:
            return None
        if approval_state is not None:
            row.approval_state = approval_state
        if rollout_state is not None:
            row.rollout_state = rollout_state
        if approval_id is not None:
            row.approval_id = approval_id
        row.updated_at = now_utc()
        await self._session.flush()
        return evolution_proposal_record(row)

    async def update_evolution_proposal_approval_state_by_approval(
        self,
        approval_id: ApprovalRequestId,
        *,
        approval_state: str,
        rollout_state: str | None = None,
    ) -> EvolutionProposal | None:
        result = await self._session.execute(
            select(EvolutionProposalTable).where(EvolutionProposalTable.approval_id == approval_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        row.approval_state = approval_state
        if rollout_state is not None:
            row.rollout_state = rollout_state
        row.updated_at = now_utc()
        await self._session.flush()
        return evolution_proposal_record(row)

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._audits.append_audit_event(event)
