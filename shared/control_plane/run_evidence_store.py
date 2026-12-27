"""SQLAlchemy adapter for control-plane run evidence."""

from sqlalchemy import JSON, ColumnElement, String, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from shared.core.identifiers import CompanyId

from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .artifact_store import SqlAlchemyControlPlaneArtifactStore
from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .budget_store import SqlAlchemyControlPlaneBudgetStore
from .models import Artifact, AuditEvent
from .run_evidence_ports import ControlPlaneRunEvidenceStore, RunEvidenceIds
from .tables import ApprovalRequestTable, AuditEventTable, BudgetUsageTable


class SqlAlchemyControlPlaneRunEvidenceStore(ControlPlaneRunEvidenceStore):
    """Read and write evidence in the caller's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._artifacts = SqlAlchemyControlPlaneArtifactStore(session)
        self._audits = SqlAlchemyControlPlaneAuditEventStore(session)
        self.list_approvals = SqlAlchemyControlPlaneApprovalStore(session).list_approvals
        self.list_budget_usage = SqlAlchemyControlPlaneBudgetStore(session).list_budget_usage
        self.list_audit_events = self._audits.list_audit_events

    async def list_run_evidence_ids(
        self, *, company_id: CompanyId, run_id: str
    ) -> RunEvidenceIds:
        postgres = self._session.get_bind().dialect.name == "postgresql"

        def ordered_ids(
            table: type[ApprovalRequestTable | BudgetUsageTable | AuditEventTable],
            id_column: InstrumentedAttribute[str],
        ) -> ColumnElement[list[str]]:
            ids = (
                select(id_column)
                .where(table.company_id == company_id, table.run_id == run_id)
                .order_by(table.created_at.desc(), id_column.desc())
                .limit(100)
            )
            if postgres:
                return func.array(ids.scalar_subquery(), type_=ARRAY(String))
            page = ids.subquery()
            return select(func.json_group_array(page.c[id_column.key], type_=JSON)).scalar_subquery()

        result = await self._session.execute(
            select(
                ordered_ids(ApprovalRequestTable, ApprovalRequestTable.approval_id),
                ordered_ids(BudgetUsageTable, BudgetUsageTable.usage_id),
                ordered_ids(AuditEventTable, AuditEventTable.audit_event_id),
            )
        )
        approvals, budget_usage, audit_events = result.one()
        return RunEvidenceIds(approvals=approvals, budget_usage=budget_usage, audit_events=audit_events)

    async def create_artifact(self, artifact: Artifact) -> Artifact:
        return await self._artifacts.create_artifact(artifact)

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._audits.append_audit_event(event)
