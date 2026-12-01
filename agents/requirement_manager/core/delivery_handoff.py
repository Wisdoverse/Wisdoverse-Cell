"""Application handoff with local atomic mapping/outbox and no platform writes."""

import hashlib
import json
import re
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from typing import Any, Protocol

from shared.core.identifiers import RequirementId
from shared.core.native_executor import NativeExecutorLedger
from shared.schemas.event import Event, EventMetadata, EventTypes
from shared.schemas.event_payloads import NativeIntakeProvenance, SyncTaskNeedsDecomposePayload
from shared.utils.logger import get_logger

from .domain.delivery_handoff import (
    ConfirmedRequirementSnapshot,
    DeliveryConfirmCommand,
    DeliveryHandoffCommand,
    DeliveryHandoffReceipt,
    DeliveryIntakeScope,
    DeliveryReviewSnapshot,
)
from .domain.lifecycle.requirement_lifecycle import CONFIRMED
from .domain.lifecycle.requirement_states import can_transition
from .requirement_mutation_workflow import (
    RequirementMutationSideEffectPublisher,
    RequirementMutationWorkflow,
)
from .unit_of_work_ports import RequirementUnitOfWork

logger = get_logger("requirement_manager.delivery_handoff")


class DeliveryHandoffTransaction(Protocol):
    @property
    def requirement_uow(self) -> RequirementUnitOfWork: ...

    async def get_requirement(self, requirement_id: str) -> ConfirmedRequirementSnapshot | None: ...
    async def get_receipt(self, requirement_id: str) -> DeliveryHandoffReceipt | None: ...
    async def save(self, receipt: DeliveryHandoffReceipt, event: Event) -> None: ...


class DeliveryHandoffStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[DeliveryHandoffTransaction]: ...


class DeliveryContextVerifier(Protocol):
    async def verify(self, command: DeliveryHandoffCommand | DeliveryIntakeScope) -> None: ...
    async def get_intake_run(self, scope: DeliveryIntakeScope) -> dict[str, Any]: ...


class DeliveryHandoffUseCase:
    def __init__(
        self,
        store: DeliveryHandoffStore,
        *,
        company_id: str,
        context_verifier: DeliveryContextVerifier,
        intake_ledger: NativeExecutorLedger | None = None,
    ) -> None:
        self._store = store
        self._company_id = company_id
        self._context_verifier = context_verifier
        self._intake_ledger = intake_ledger

    async def review(
        self, requirement_id: str, scope: DeliveryIntakeScope | None = None
    ) -> DeliveryReviewSnapshot:
        async with self._store.transaction() as tx:
            requirement = await tx.get_requirement(requirement_id)
            receipt = await tx.get_receipt(requirement_id) if scope is not None else None
        if requirement is None:
            raise ValueError("requirement_not_found")
        self._require_intake_scope(requirement, scope is not None)
        intake = None
        if scope is not None:
            await self._context_verifier.verify(scope)
            intake, _ = await self._verify_intake(requirement, scope)
        snapshot = self._review_snapshot(requirement, intake)
        if (
            scope is not None
            and receipt is not None
            and receipt.native_intake == intake
            and receipt.requirement_id == requirement_id
            and receipt.requirement_hash == requirement.content_hash
            and receipt.company_id == scope.company_id
            and receipt.goal_id == scope.goal_id
            and receipt.work_item_id == scope.work_item_id
        ):
            return snapshot.model_copy(update={"handoff_wp_id": receipt.wp_id})
        return snapshot

    async def confirm(
        self,
        requirement_id: str,
        command: DeliveryConfirmCommand,
        *,
        confirmed_by: str,
        side_effects: RequirementMutationSideEffectPublisher,
    ) -> DeliveryReviewSnapshot:
        if command.company_id != self._company_id:
            raise ValueError("handoff_company_mismatch")
        if not confirmed_by or len(confirmed_by) > 64:
            raise ValueError("delivery_confirmation_actor_invalid")
        scope = DeliveryIntakeScope(
            company_id=command.company_id,
            goal_id=command.goal_id,
            work_item_id=command.work_item_id,
            control_plane_run_id=command.native_intake.control_plane_run_id,
        )
        async with self._store.transaction() as tx:
            requirement = await tx.get_requirement(requirement_id)
            if requirement is None:
                raise ValueError("requirement_not_found")
            if requirement.content_hash != command.requirement_hash:
                raise ValueError("requirement_review_snapshot_changed")
            await self._context_verifier.verify(scope)
            intake, _ = await self._verify_intake(requirement, scope)
            if intake != command.native_intake:
                raise ValueError("delivery_intake_hash_mismatch")
            if requirement.status == CONFIRMED and requirement.confirmed_by:
                return self._review_snapshot(requirement, intake)
            if not can_transition(requirement.status, CONFIRMED):
                raise ValueError("requirement_confirmation_state_conflict")
            mutation = await RequirementMutationWorkflow().confirm_requirement(
                requirement_id=RequirementId(requirement_id),
                confirmed_by=confirmed_by,
                uow=tx.requirement_uow,
            )
            if mutation.entity is None:
                raise ValueError("requirement_not_found")
        await side_effects.publish_requirement_mutation_side_effects(mutation)
        return self._review_snapshot(
            replace(requirement, status=CONFIRMED, confirmed_by=confirmed_by), intake
        )

    def _review_snapshot(
        self,
        requirement: ConfirmedRequirementSnapshot,
        intake: NativeIntakeProvenance | None,
    ) -> DeliveryReviewSnapshot:
        return DeliveryReviewSnapshot(
            requirement_id=requirement.requirement_id,
            company_id=self._company_id,
            title=requirement.title,
            description=requirement.description,
            status=requirement.status,
            confirmed_by=requirement.confirmed_by,
            requirement_hash=requirement.content_hash,
            native_intake=intake,
        )

    @staticmethod
    def _require_intake_scope(requirement: ConfirmedRequirementSnapshot, supplied: bool) -> None:
        if requirement.native_meeting_id and not supplied:
            raise ValueError("delivery_intake_scope_required")

    async def execute(
        self,
        requirement_id: str,
        command: DeliveryHandoffCommand,
        *,
        reviewed_by: str,
        idempotency_key: str,
        trace_id: str | None,
    ) -> DeliveryHandoffReceipt:
        if command.company_id != self._company_id:
            raise ValueError("handoff_company_mismatch")
        if not reviewed_by or idempotency_key != f"requirement-delivery:{requirement_id}":
            raise ValueError("handoff_idempotency_or_actor_invalid")
        logger.info(
            "requirement_delivery_review_started",
            agent_id="requirement-manager",
            company_id=command.company_id,
            requirement_id=requirement_id,
            goal_id=command.goal_id,
            work_item_id=command.work_item_id,
            trace_id=trace_id,
        )
        digest = hashlib.sha256(
            json.dumps(
                command.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        async with self._store.transaction() as tx:
            requirement = await tx.get_requirement(requirement_id)
            if requirement is None:
                raise ValueError("requirement_not_found")
            existing = await tx.get_receipt(requirement_id)
            if existing is not None:
                if existing.command_hash != digest or existing.company_id != command.company_id:
                    raise ValueError("handoff_mapping_conflict")
                return existing
            self._require_intake_scope(requirement, command.native_intake is not None)
            requirement.assert_reviewed(command)
            if command.native_intake is not None:
                try:
                    scope = DeliveryIntakeScope(
                        company_id=command.company_id,
                        goal_id=command.goal_id,
                        work_item_id=command.work_item_id,
                        control_plane_run_id=command.native_intake.control_plane_run_id,
                    )
                except ValueError:
                    raise ValueError("delivery_intake_scope_invalid") from None
                await self._context_verifier.verify(scope)
                intake, trace_id = await self._verify_intake(requirement, scope)
                if intake != command.native_intake:
                    raise ValueError("delivery_intake_hash_mismatch")
            else:
                await self._context_verifier.verify(command)
            event_id = "evt_" + hashlib.sha256((requirement_id + digest).encode()).hexdigest()[:26]
            payload = SyncTaskNeedsDecomposePayload(
                wp_id=command.wp_id,
                project_id=command.project_id,
                subject=requirement.title,
                description=requirement.description,
                wp_type="Feature",
                project_name=command.project_name,
                company_id=command.company_id,
                requirement_id=requirement_id,
                requirement_hash=command.requirement_hash,
                goal_id=command.goal_id,
                work_item_id=command.work_item_id,
                native_intake=command.native_intake,
            )
            event = Event(
                event_id=event_id,
                event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
                source_agent="requirement-manager",
                payload=payload.model_dump(
                    mode="json",
                    exclude={"native_intake"} if command.native_intake is None else None,
                ),
                metadata=EventMetadata(trace_id=trace_id, correlation_id=requirement_id),
            )
            receipt = DeliveryHandoffReceipt(
                requirement_id=requirement_id,
                event_id=event_id,
                command_hash=digest,
                reviewed_by=reviewed_by,
                review_reason=command.reason.strip(),
                **command.model_dump(exclude={"schema_version", "reason", "project_name"}),
            )
            await tx.save(receipt, event)
        logger.info(
            "requirement_delivery_queued",
            company_id=command.company_id,
            agent_id="requirement-manager",
            requirement_id=requirement_id,
            work_item_id=command.work_item_id,
            goal_id=command.goal_id,
            trace_id=trace_id,
            event_id=event_id,
        )
        return receipt

    async def _verify_intake(
        self, requirement: ConfirmedRequirementSnapshot, scope: DeliveryIntakeScope
    ) -> tuple[NativeIntakeProvenance, str]:
        if scope.company_id != self._company_id or self._intake_ledger is None:
            raise ValueError("delivery_intake_run_unavailable")
        if requirement.native_run_id != scope.control_plane_run_id:
            raise ValueError("delivery_intake_receipt_mismatch")
        claim = await self._intake_ledger.lookup(scope.company_id, scope.control_plane_run_id)
        digest = claim.request_hash if claim is not None else None
        if (
            claim is None
            or claim.state != "recorded"
            or claim.response is None
            or claim.response.status != "recorded"
            or not digest
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise ValueError("delivery_intake_run_unavailable")
        output = claim.response.output
        receipt = _object(output.get("executor_receipt"))
        result = _object(output.get("native_result"))
        requirement_ids = result.get("requirement_ids")
        identity = {
            "company_id": scope.company_id,
            "goal_id": scope.goal_id,
            "work_item_id": scope.work_item_id,
            "run_id": scope.control_plane_run_id,
            "agent_id": "requirement-manager",
        }
        if (
            not _matches(receipt, identity)
            or receipt.get("runtime_id") != "requirement-manager"
            or receipt.get("request_hash") != digest
            or result.get("status") != "ok"
            or not isinstance(requirement_ids, list)
            or requirement.requirement_id not in requirement_ids
            or result.get("meeting_id") != requirement.native_meeting_id
        ):
            raise ValueError("delivery_intake_receipt_mismatch")

        run = await self._context_verifier.get_intake_run(scope)
        input_event = _object(run.get("input_event"))
        input_payload = _object(input_event.get("payload"))
        events = run.get("output_events")
        trace_id = run.get("trace_id")
        if (
            not _matches(run, identity)
            or run.get("status") != "succeeded"
            or not isinstance(trace_id, str)
            or not trace_id
            or trace_id != receipt.get("trace_id")
            or input_event.get("event_type") != EventTypes.AGENT_WAKEUP_REQUESTED
            or not _matches(input_payload, identity)
            or input_payload.get("trigger") != "work_item_run"
            or _object(input_payload.get("input")).get("action") != "ingest"
            or not isinstance(events, list)
        ):
            raise ValueError("delivery_intake_run_mismatch")
        for raw in events:
            event = _object(raw)
            payload = _object(event.get("payload"))
            execution = _object(payload.get("output"))
            if (
                event.get("event_type") == EventTypes.AGENT_WAKEUP_COMPLETED
                and event.get("source_agent") == "requirement-manager"
                and _matches(payload, identity)
                and payload.get("status") == "succeeded"
                and execution.get("adapter") == "http"
                and execution.get("status") == "recorded"
                and execution.get("native_request_hash") == digest
                and execution.get("response") == output
            ):
                return NativeIntakeProvenance(
                    control_plane_run_id=scope.control_plane_run_id,
                    native_request_hash=digest,
                ), trace_id
        raise ValueError("delivery_intake_run_mismatch")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _matches(value: dict[str, Any], expected: dict[str, str]) -> bool:
    return all(value.get(key) == item for key, item in expected.items())
