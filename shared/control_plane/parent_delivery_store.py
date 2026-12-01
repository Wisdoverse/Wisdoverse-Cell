"""Persistence for native delivery claims using the existing execution ledger."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .domain.execution_policy import ExecutionDenied, execution_identifier
from .domain.parent_delivery import DELIVERY_AGENT, DELIVERY_TRIGGER
from .domain_records import agent_run_record
from .execution_models import ExecutionLeaseTable, ExecutionReservationTable
from .execution_ports import ExecutionTicket
from .models import AgentRun
from .tables import AgentRunTable, CompanyContextTable, WorkItemTable


@dataclass(frozen=True)
class DeliveryClaim:
    run: AgentRun
    state: str
    release_allowed: bool
    ticket: ExecutionTicket
    roster_hash: str | None


class SqlAlchemyParentDeliveryStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_company(self, company_id: str) -> None:
        # Match the company-first ordering used by execution and work-item writes.
        await self._session.scalar(
            select(CompanyContextTable.company_id)
            .where(CompanyContextTable.company_id == company_id)
            .with_for_update(key_share=True)
        )

    async def require_latest_run(self, company_id: str, work_item_id: str, run_id: str) -> None:
        latest = await self._session.scalar(
            select(AgentRunTable.run_id)
            .where(
                AgentRunTable.company_id == company_id,
                AgentRunTable.work_item_id == work_item_id,
            )
            .order_by(AgentRunTable.started_at.desc(), AgentRunTable.run_id.desc())
            .limit(1)
        )
        if latest != run_id:
            raise ExecutionDenied("delivery_run_superseded")

    async def get_claim(
        self,
        company_id: str,
        work_item_id: str,
        *,
        lock: bool = False,
    ) -> DeliveryClaim | None:
        execution_id = execution_identifier(company_id, work_item_id, namespace=DELIVERY_TRIGGER)
        query = select(ExecutionLeaseTable).where(ExecutionLeaseTable.execution_id == execution_id)
        if lock:
            query = query.with_for_update()
        lease = await self._session.scalar(query.execution_options(populate_existing=True))
        if lease is None:
            return None
        run = await self._session.get(AgentRunTable, lease.run_id, populate_existing=True)
        if (
            lease.company_id != company_id
            or lease.resource_id != f"work:{work_item_id}"
            or run is None
            or run.company_id != company_id
            or run.work_item_id != work_item_id
            or run.agent_id != DELIVERY_AGENT
            or (run.input_event or {}).get("payload", {}).get("trigger") != DELIVERY_TRIGGER
        ):
            raise ExecutionDenied("delivery_claim_conflict")
        reservations = (
            await self._session.scalars(
                select(ExecutionReservationTable)
                .where(ExecutionReservationTable.execution_id == execution_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        ceiling = max((reservation.amount_usd for reservation in reservations), default=Decimal(0))
        expected_reservation_state = (
            "settled" if lease.state in {"succeeded", "failed"} else "reserved"
        )
        if (
            ceiling <= 0
            or any(
                reservation.state != expected_reservation_state or reservation.amount_usd != ceiling
                for reservation in reservations
            )
            or (lease.state == "running" and run.status != "running")
            or (lease.state == "succeeded" and run.status != "succeeded")
        ):
            raise ExecutionDenied("delivery_reservation_invalid")
        expires = lease.expires_at.astimezone(UTC)
        state = lease.state
        if state == "running" and expires <= datetime.now(UTC):
            state = "recovery_required"
        return DeliveryClaim(
            agent_run_record(run),
            state,
            state == "running"
            and lease.control_action == "resume"
            and expires > datetime.now(UTC) + timedelta(seconds=35),
            ExecutionTicket(execution_id, run.run_id, lease.owner_id, ceiling),
            (run.metadata_json or {}).get("native_delivery_roster_hash"),
        )

    async def bind_work_item(
        self,
        company_id: str,
        work_item_id: str,
        binding: dict,
        /,
    ) -> None:
        work = await self._session.scalar(
            select(WorkItemTable)
            .where(
                WorkItemTable.work_item_id == work_item_id, WorkItemTable.company_id == company_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if work is None:
            raise ExecutionDenied("work_item_not_found", 404)
        metadata = work.metadata_json or {}
        if any(key in metadata for key in binding):
            raise ExecutionDenied("delivery_claim_conflict")
        work.metadata_json = {**metadata, **binding}
        await self._session.flush()

    async def record_roster(self, claim: DeliveryClaim, roster_hash: str) -> None:
        if claim.roster_hash and claim.roster_hash != roster_hash:
            raise ExecutionDenied("delivery_roster_changed")
        run = await self._session.get(AgentRunTable, claim.run.run_id)
        run.metadata_json = {
            **(run.metadata_json or {}),
            "native_delivery_roster_hash": roster_hash,
        }

    async def record_evidence(self, claim: DeliveryClaim, artifact_id: str) -> None:
        run = await self._session.get(AgentRunTable, claim.run.run_id)
        run.metadata_json = {
            **(run.metadata_json or {}),
            "native_delivery_evidence_artifact_id": artifact_id,
        }
        await self._session.flush()
