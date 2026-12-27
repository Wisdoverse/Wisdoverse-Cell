"""Artifact review adapter; review, audit and work-item metadata share one UOW."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .domain.execution_policy import ExecutionDenied
from .domain.outcome_acceptance import validate_outcome
from .domain_records import agent_run_record, artifact_record, work_item_record
from .models import AuditEvent
from .outcome_models import OutcomeAcceptanceTable
from .run_evidence import hash_evidence
from .tables import AgentRunTable, ArtifactTable, CompanyContextTable, WorkItemTable


class SqlAlchemyOutcomeStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _review_evidence(
        self, work: WorkItemTable, artifact_id: str, receipt_id: str | None
    ) -> tuple[ArtifactTable | None, AgentRunTable | None, OutcomeAcceptanceTable | None]:
        # Take a fresh statement snapshot after acquiring the company and work locks.
        latest_run = (
            select(AgentRunTable.run_id)
            .where(
                AgentRunTable.company_id == work.company_id,
                AgentRunTable.work_item_id == work.work_item_id,
            )
            .order_by(AgentRunTable.started_at.desc(), AgentRunTable.run_id.desc())
            .limit(1)
            .correlate(None)
            .scalar_subquery()
        )
        receipt = OutcomeAcceptanceTable
        previous = receipt_id or (
            select(receipt.acceptance_id)
            .where(receipt.company_id == work.company_id, receipt.work_item_id == work.work_item_id)
            .order_by(receipt.created_at.desc(), receipt.acceptance_id.desc())
            .limit(1)
            .correlate(None)
            .scalar_subquery()
        )
        result = await self._session.execute(
            select(ArtifactTable, AgentRunTable, receipt)
            .select_from(ArtifactTable)
            .outerjoin(AgentRunTable, AgentRunTable.run_id == latest_run)
            .outerjoin(receipt, receipt.acceptance_id == previous)
            .where(ArtifactTable.artifact_id == artifact_id)
            .execution_options(populate_existing=True)
        )
        row = result.one_or_none()
        return (None, None, None) if row is None else (row[0], row[1], row[2])

    async def review(
        self,
        *,
        company_id: str,
        work_item_id: str,
        artifact_id: str,
        actor_id: str,
        verdict: str,
        reason: str,
    ) -> dict[str, Any]:
        await self._session.scalar(
            select(CompanyContextTable)
            .where(CompanyContextTable.company_id == company_id)
            .with_for_update(key_share=True)
        )
        work = await self._session.scalar(
            select(WorkItemTable)
            .where(
                WorkItemTable.company_id == company_id, WorkItemTable.work_item_id == work_item_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if work is None:
            raise ExecutionDenied("work_item_not_found", 404)
        metadata = dict(work.metadata_json or {})
        previous_id = metadata.get("last_outcome_review_id") or metadata.get("acceptance_id")
        artifact, run, previous = await self._review_evidence(work, artifact_id, previous_id)
        if artifact is None or not artifact.run_id:
            raise ExecutionDenied("artifact_not_found", 404)
        if run is None:
            raise ExecutionDenied("acceptance_run_required", 400)
        reason = reason.strip()
        replay = (
            previous is not None
            and previous.company_id == company_id
            and previous.work_item_id == work_item_id
            and previous.artifact_id == artifact_id
            and previous.artifact_hash == artifact.content_hash
            and previous.run_id == run.run_id
            and previous.verdict == verdict
            and previous.actor_id == actor_id
            and previous.reason == reason
            and (
                not metadata.get("acceptance_id")
                if verdict == "rejected"
                else metadata.get("acceptance_id") == previous.acceptance_id
                and metadata.get("accepted_artifact_id") == artifact_id
            )
        )
        validate_outcome(
            work_item_record(work),
            agent_run_record(run),
            artifact_record(artifact),
            reason=reason,
            verdict=verdict,
            replay=replay,
        )
        self._validate_evidence(artifact, run)
        if previous is not None and replay:
            return self._response(work, previous)
        acceptance_id = f"acc_{uuid4().hex}"
        acceptance = OutcomeAcceptanceTable(
            acceptance_id=acceptance_id,
            company_id=company_id,
            work_item_id=work_item_id,
            artifact_id=artifact_id,
            run_id=run.run_id,
            artifact_hash=artifact.content_hash,
            verdict=verdict,
            actor_id=actor_id,
            reason=reason,
            created_at=datetime.now(UTC),
        )
        self._session.add(acceptance)
        metadata["last_outcome_review_id"] = acceptance_id
        if verdict == "accepted":
            metadata.update(accepted_artifact_id=artifact_id, acceptance_id=acceptance_id)
        else:
            metadata.pop("accepted_artifact_id", None)
            metadata.pop("acceptance_id", None)
        work.metadata_json = metadata
        await SqlAlchemyControlPlaneAuditEventStore(self._session).append_audit_event(
            AuditEvent(
                company_id=company_id,
                target_type="artifact",
                target_id=artifact_id,
                action=f"outcome.{verdict}",
                actor_type="operator",
                actor_id=actor_id,
                work_item_id=work_item_id,
                run_id=run.run_id,
                detail={
                    "acceptance_id": acceptance_id,
                    "artifact_hash": artifact.content_hash,
                    "reason": reason,
                },
            )
        )
        await self._session.flush()
        return self._response(work, acceptance)

    @staticmethod
    def _response(work: WorkItemTable, review: OutcomeAcceptanceTable) -> dict[str, Any]:
        return {
            "work_item": work_item_record(work).model_dump(mode="json"),
            "acceptance": {
                "acceptance_id": review.acceptance_id,
                "artifact_id": review.artifact_id,
                "artifact_hash": review.artifact_hash,
                "run_id": review.run_id,
                "verdict": review.verdict,
                "actor_id": review.actor_id,
                "reason": review.reason,
            },
        }

    async def require_accepted(self, work: WorkItemTable) -> None:
        metadata = work.metadata_json or {}
        receipt_id = metadata.get("acceptance_id")
        artifact_id = metadata.get("accepted_artifact_id")
        if not isinstance(receipt_id, str) or not receipt_id or not isinstance(artifact_id, str):
            raise ExecutionDenied("accepted_artifact_required", 409)
        artifact, run, acceptance = await self._review_evidence(work, artifact_id, receipt_id)
        if (
            acceptance is None
            or acceptance.verdict != "accepted"
            or artifact is None
            or run is None
            or acceptance.company_id != work.company_id
            or acceptance.work_item_id != work.work_item_id
            or acceptance.artifact_id != artifact.artifact_id
            or acceptance.artifact_hash != artifact.content_hash
            or acceptance.run_id != run.run_id
        ):
            raise ExecutionDenied("accepted_artifact_required", 409)
        validate_outcome(
            work_item_record(work),
            agent_run_record(run),
            artifact_record(artifact),
            reason=acceptance.reason,
            verdict=acceptance.verdict,
            replay=True,
        )
        self._validate_evidence(artifact, run, status_code=409)

    @staticmethod
    def _validate_evidence(
        artifact: ArtifactTable, run: AgentRunTable, status_code: int = 400
    ) -> None:
        evidence = (artifact.metadata_json or {}).get("evidence")
        if evidence is not None and (
            not isinstance(evidence, dict)
            or hash_evidence(evidence) != artifact.content_hash
            or evidence.get("run_id") != run.run_id
            or evidence.get("status") != "succeeded"
        ):
            raise ExecutionDenied("artifact_evidence_integrity_failed", status_code)
        # Historical envelopes lack payload hashes; new run proofs bind the
        # entire stored input/output without duplicating sensitive payloads.
        if evidence is None:
            return
        expected = {
            "input_payload_hash": hash_evidence(run.input_event or {}),
            "output_payload_hash": hash_evidence({"output_events": run.output_events or []}),
        }
        if any(key in evidence and evidence[key] != value for key, value in expected.items()):
            raise ExecutionDenied("artifact_evidence_integrity_failed", 409)
