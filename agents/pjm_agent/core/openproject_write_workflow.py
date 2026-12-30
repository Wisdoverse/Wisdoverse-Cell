"""Write a reviewed OpenProject plan and release its verified tasks."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import uuid4

from shared.core.identifiers import OpenProjectProjectId, WorkPackageId, is_valid_work_package_id
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import PMTasksReadyForDevPayload
from shared.utils.logger import get_logger

from .decomposition_ports import PJMDecompositionRecord, PJMDecompositionStore
from .domain.decomposition_proposal import legacy_delivery_trace
from .domain.lifecycle.decomposition_lifecycle import (
    APPROVED,
    WRITE_FAILED,
    WRITING,
    DecompositionStatus,
)
from .domain.openproject_write import (
    OpenProjectWritePlan,
    OpenProjectWriteProgress,
    OpenProjectWriteTarget,
)

logger = get_logger("pjm_agent.openproject_write_workflow")
_JOURNAL = "openproject_write"
_WRITABLE = (WRITING, WRITE_FAILED)


class PJMOpenProjectWritePort(Protocol):
    async def verify_parent(
        self, wp_id: WorkPackageId, project_id: OpenProjectProjectId, *, needs_story: bool = True
    ) -> None: ...

    async def verify_receipt(
        self, target: OpenProjectWriteTarget, wp_id: WorkPackageId
    ) -> None: ...

    async def create_once(self, target: OpenProjectWriteTarget) -> WorkPackageId: ...

    async def reconcile(self, target: OpenProjectWriteTarget) -> WorkPackageId: ...


@dataclass(frozen=True)
class _AuthorizedWrite:
    wp_id: WorkPackageId
    project_id: OpenProjectProjectId
    assignee_id: int | None
    record_id: int
    approved_by: str
    result: dict

    @property
    def delivery_context(self) -> object:
        return self.result.get("delivery_context", {})

    @property
    def trace_id(self) -> str | None:
        return legacy_delivery_trace(self.result)

    def snapshot_matches(self, row: PJMDecompositionRecord | None) -> bool:
        return (
            row is not None
            and row.id == self.record_id
            and row.wp_id == self.wp_id
            and row.project_id == self.project_id
            and row.assignee_id == self.assignee_id
            and row.approved_by == self.approved_by
            and _proposal_snapshot(row.decompose_result or {}) == _proposal_snapshot(self.result)
        )

    def target(
        self,
        plan: OpenProjectWritePlan,
        progress: OpenProjectWriteProgress,
        position: int,
        marker: str,
    ) -> OpenProjectWriteTarget:
        operation = plan.operations[position]
        parent = (
            self.wp_id
            if operation.parent_position is None
            else WorkPackageId(progress.confirmed_ids[operation.parent_position])
        )
        return OpenProjectWriteTarget(
            project_id=self.project_id,
            parent_wp_id=parent,
            operation=operation,
            marker=marker,
            assignee_id=self.assignee_id if operation.parent_position is None else None,
        )


@dataclass(frozen=True)
class _WriteState:
    status: DecompositionStatus
    progress: OpenProjectWriteProgress


class OpenProjectWriteWorkflow:
    """Commit a reservation before every one-shot provider write."""

    def __init__(
        self,
        *,
        decomposition_store: PJMDecompositionStore,
        op_writer: PJMOpenProjectWritePort,
        create_event_fn: Callable[..., Event],
    ) -> None:
        self._store = decomposition_store
        self._op = op_writer
        self._create_event = create_event_fn

    async def run(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        assignee_id: int | None,
        record_id: int,
        approved_by: str,
        wbs_result: dict,
    ) -> tuple[dict, tuple[Event, ...]]:
        request = _AuthorizedWrite(
            wp_id, project_id, assignee_id, record_id, approved_by, deepcopy(wbs_result)
        )
        proposal_id = request.result.get("proposal_id")
        if (
            not isinstance(proposal_id, str)
            or not proposal_id.strip()
            or not isinstance(approved_by, str)
            or not approved_by.strip()
            or not isinstance(request.delivery_context, dict)
            or request.delivery_context.get("native_intake")
            or {"native_delivery_claim", "native_delivery_release", "native_write"}
            & request.result.keys()
            or not isinstance(request.result.get(_JOURNAL), dict)
        ):
            return self._response(request, None, None), ()

        try:
            plan = OpenProjectWritePlan.from_result(request.result)
        except ValueError:
            plan = None

        try:
            state = await self._read(request)
            if state is None or state.status == APPROVED:
                return self._response(request, plan, state), ()
            if plan is None:
                return await self._failed(request, plan, state, "invalid_plan")
            if not self._fits_plan(state.progress, plan):
                return self._response(request, plan, state), ()
            return await self._write(request, plan, state)
        except Exception as exc:
            logger.warning("openproject_journal_uncertain", error_type=type(exc).__name__)
            return await self._read_response(request, plan)

    async def _write(
        self, request: _AuthorizedWrite, plan: OpenProjectWritePlan, state: _WriteState
    ) -> tuple[dict, tuple[Event, ...]]:
        progress = state.progress
        try:
            await self._op.verify_parent(
                request.wp_id,
                request.project_id,
                needs_story=request.result.get("type") != "task_refinement",
            )
            for position, (wp_id, confirmed_marker) in enumerate(
                zip(progress.confirmed_ids, progress.confirmed_markers, strict=True)
            ):
                target = request.target(plan, progress, position, confirmed_marker)
                await self._op.verify_receipt(target, WorkPackageId(wp_id))
        except Exception:
            return await self._failed(request, plan, state, "provider_ancestry_unverified")

        while len(progress.confirmed_ids) < len(plan.operations):
            recover = progress.pending_marker is not None
            if not recover:
                reserved = replace(progress, pending_marker=uuid4().hex, reconciliation_reason=None)
                if not await self._save(request, state, _WriteState(WRITING, reserved)):
                    return await self._read_response(request, plan)
                progress = reserved
                state = _WriteState(WRITING, reserved)
                if await self._read(request) != state:
                    return await self._read_response(request, plan)

            marker = progress.pending_marker
            assert marker is not None
            target = request.target(plan, progress, len(progress.confirmed_ids), marker)
            try:
                wp_id = (
                    await self._op.reconcile(target)
                    if recover
                    else await self._op.create_once(target)
                )
                if (
                    not is_valid_work_package_id(wp_id)
                    or wp_id in (request.wp_id, *progress.confirmed_ids)
                ):
                    raise ValueError("openproject_work_package_id_invalid")
            except Exception:
                return await self._failed(
                    request, plan, state, "provider_receipt_unverified", owns_reservation=not recover
                )

            progress = OpenProjectWriteProgress(
                confirmed_ids=(*progress.confirmed_ids, wp_id),
                confirmed_markers=(*progress.confirmed_markers, marker),
            )
            confirmed = _WriteState(WRITING, progress)
            if not await self._save(request, state, confirmed, confirms_marker=True):
                return await self._read_response(request, plan)
            state = confirmed

        return await self._finish(request, plan, state)

    async def _finish(
        self, request: _AuthorizedWrite, plan: OpenProjectWritePlan, state: _WriteState
    ) -> tuple[dict, tuple[Event, ...]]:
        payload = PMTasksReadyForDevPayload.model_validate(
            {
                "wp_id": request.wp_id,
                "tasks": plan.dev_tasks(state.progress.confirmed_ids),
                "delivery_context": request.delivery_context,
            }
        )
        dev_event = self._create_event(
            EventTypes.PM_TASKS_READY_FOR_DEV,
            payload.model_dump(mode="json"),
            trace_id=request.trace_id,
        )
        released = _WriteState(
            APPROVED,
            replace(state.progress, dev_event_id=dev_event.event_id, reconciliation_reason=None),
        )
        events = (self._completion_event(request, plan, released), dev_event)
        if await self._save(request, state, released, events):
            return self._response(request, plan, released), events
        return await self._read_response(request, plan)

    async def _failed(
        self,
        request: _AuthorizedWrite,
        plan: OpenProjectWritePlan | None,
        state: _WriteState,
        reason: str,
        *,
        owns_reservation: bool = False,
    ) -> tuple[dict, tuple[Event, ...]]:
        # A retry cannot fail another sender's outstanding create.
        if state.status == WRITING and (state.progress.pending_marker is None or owns_reservation):
            failed = _WriteState(
                WRITE_FAILED, replace(state.progress, reconciliation_reason=reason)
            )
            events = (self._completion_event(request, plan, failed),)
            if await self._save(request, state, failed, events):
                return self._response(request, plan, failed), events
        return await self._read_response(request, plan)

    async def _save(
        self,
        request: _AuthorizedWrite,
        expected: _WriteState,
        target: _WriteState,
        events: tuple[Event, ...] = (),
        *,
        confirms_marker: bool = False,
    ) -> bool:
        async with self._store.transaction() as transaction:
            row = await transaction.get_by_wp_id(request.wp_id, for_update=True)
            current = self._state(request, row)
            if current is None or current.status not in _WRITABLE:
                return False
            if confirms_marker:
                # The sender can fail while recovery verifies the same receipt.
                if (
                    replace(
                        current.progress,
                        reconciliation_reason=expected.progress.reconciliation_reason,
                    )
                    != expected.progress
                ):
                    return False
            elif current != expected:
                return False
            if current.status == WRITE_FAILED and target.status == APPROVED:
                if not await transaction.update_status(request.wp_id, WRITING):
                    return False
            if not await transaction.update_status(
                request.wp_id,
                target.status,
                decompose_result={**request.result, _JOURNAL: target.progress.as_dict()},
            ):
                return False
            for event in events:
                await transaction.stage_event(event)
            await transaction.commit()
        return True

    async def _read(self, request: _AuthorizedWrite) -> _WriteState | None:
        async with self._store.transaction() as transaction:
            return self._state(request, await transaction.get_by_wp_id(request.wp_id))

    @staticmethod
    def _state(request: _AuthorizedWrite, row: PJMDecompositionRecord | None) -> _WriteState | None:
        if row is None or row.status not in (*_WRITABLE, APPROVED):
            return None
        try:
            if not row.decompose_result or not request.snapshot_matches(row):
                return None
            progress = OpenProjectWriteProgress.from_dict(
                row.decompose_result.get(_JOURNAL), request.wp_id
            )
        except (ValueError, TypeError):
            return None
        if (row.status == APPROVED) != bool(progress.dev_event_id):
            return None
        # Approved journals remain readable, including IDs released before this limit.
        if row.status != APPROVED and not all(
            is_valid_work_package_id(wp_id) for wp_id in (request.wp_id, *progress.confirmed_ids)
        ):
            return None
        return _WriteState(row.status, progress)

    async def _read_response(
        self, request: _AuthorizedWrite, plan: OpenProjectWritePlan | None
    ) -> tuple[dict, tuple[Event, ...]]:
        try:
            state = await self._read(request)
        except Exception as exc:
            logger.warning("openproject_journal_read_unavailable", error_type=type(exc).__name__)
            return {**self._response(request, plan, None), "status": WRITING}, ()
        return self._response(request, plan, state), ()

    def _completion_event(
        self, request: _AuthorizedWrite, plan: OpenProjectWritePlan | None, state: _WriteState
    ) -> Event:
        response = self._response(request, plan, state)
        return self._create_event(
            EventTypes.PM_DECOMPOSE_COMPLETED,
            {
                "wp_id": request.wp_id,
                "status": state.status,
                "user_story_count": response["story_count"],
                "task_count": response["task_count"],
            },
            trace_id=request.trace_id,
        )

    @staticmethod
    def _fits_plan(progress: OpenProjectWriteProgress, plan: OpenProjectWritePlan) -> bool:
        slots, confirmed = len(plan.operations), len(progress.confirmed_ids)
        return confirmed < slots if progress.pending_marker else confirmed <= slots

    @staticmethod
    def _response(
        request: _AuthorizedWrite, plan: OpenProjectWritePlan | None, state: _WriteState | None
    ) -> dict:
        status = state.status if state else WRITE_FAILED
        confirmed = len(state.progress.confirmed_ids) if state else 0
        counts = plan.counts(confirmed) if plan and confirmed <= len(plan.operations) else (0, 0)
        if status == APPROVED and (plan is None or confirmed != len(plan.operations)):
            status = WRITE_FAILED
        return {
            "status": status,
            "wp_id": request.wp_id,
            "subject": request.result.get("summary", ""),
            "story_count": counts[0],
            "task_count": counts[1],
            "success": status == APPROVED,
        }


def _proposal_snapshot(result: dict) -> str:
    immutable = {key: value for key, value in result.items() if key != _JOURNAL}
    return json.dumps(immutable, sort_keys=True, separators=(",", ":"), allow_nan=False)
