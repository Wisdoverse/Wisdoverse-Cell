"""Shared SQLAlchemy delegates for control-plane run evidence."""

from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import CompanyId

from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .artifact_store import SqlAlchemyControlPlaneArtifactStore
from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .budget_store import SqlAlchemyControlPlaneBudgetStore
from .models import ApprovalRequest, Artifact, AuditEvent, BudgetUsage
from .run_evidence_ports import ControlPlaneRunEvidenceStore


class SqlAlchemyControlPlaneRunEvidenceStore(ControlPlaneRunEvidenceStore):
    """Use the owning stores in the caller's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._approvals = SqlAlchemyControlPlaneApprovalStore(session)
        self._budgets = SqlAlchemyControlPlaneBudgetStore(session)
        self._artifacts = SqlAlchemyControlPlaneArtifactStore(session)
        self._audits = SqlAlchemyControlPlaneAuditEventStore(session)

    async def list_approvals(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[ApprovalRequest]:
        return await self._approvals.list_approvals(
            company_id=company_id,
            run_id=run_id,
            limit=limit,
        )

    async def list_budget_usage(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[BudgetUsage]:
        return await self._budgets.list_budget_usage(
            company_id=company_id,
            run_id=run_id,
            limit=limit,
        )

    async def list_audit_events(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditEvent]:
        return await self._audits.list_audit_events(
            company_id=company_id,
            run_id=run_id,
            limit=limit,
        )

    async def create_artifact(self, artifact: Artifact) -> Artifact:
        return await self._artifacts.create_artifact(artifact)

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._audits.append_audit_event(event)
