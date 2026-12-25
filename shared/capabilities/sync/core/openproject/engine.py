"""OpenProject work-package synchronization boundary."""

import re
from typing import Any, Callable

from shared.core import EventPublisher, OpenProjectWorkPackageCollectionPort
from shared.core.integration_ports import BitableCreateRejected, BitableProjectionPort
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..domain.sync_operation import SyncOperation, SyncOperationStatus, SyncSide
from ..domain.sync_values import (
    SyncMappingDecision,
    SyncMappingRecord,
    SyncProjectionPolicy,
    WorkPackageData,
)
from ..locking import acquire_sync_lock
from ..mapper import data_mapper
from ..sync_ports import OpenProjectSyncStore, SyncLockStore

logger = get_logger("sync_capability.openproject")
MAX_ROW_ERRORS = 10
BITABLE_RECORD_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")


class _ReconciliationRequired(RuntimeError):
    """The projection needs verified remote state before it can continue."""


class OpenProjectSyncEngine:
    """Synchronize OpenProject work packages into downstream projections."""

    def __init__(
        self,
        sync_store: OpenProjectSyncStore,
        lock_store: SyncLockStore,
        op_client: OpenProjectWorkPackageCollectionPort,
        bitable: BitableProjectionPort,
        event_publisher: EventPublisher | None = None,
        decompose_filter: Callable[[int], bool] | None = None,
        member_table_app_token: str | None = None,
        member_table_id: str | None = None,
        projection_policy: SyncProjectionPolicy | None = None,
    ):
        self._sync_store = sync_store
        self._lock_store = lock_store
        self._op = op_client
        self._bitable = bitable
        self._event_publisher = event_publisher
        self._decompose_filter = decompose_filter
        self._member_table_app_token = member_table_app_token
        self._member_table_id = member_table_id
        self._projection_policy = projection_policy or SyncProjectionPolicy()

    async def _load_member_map(self) -> dict[str, str]:
        member_map: dict[str, str] = {}
        if not self._member_table_app_token or not self._member_table_id:
            return member_map
        try:
            member_records = await self._bitable.list_all_records(
                app_token=self._member_table_app_token,
                table_id=self._member_table_id,
            )
            member_map = data_mapper.build_member_map(member_records)
            logger.info("member_map_loaded", count=len(member_map))
        except Exception as exc:
            logger.warning("member_map_load_failed", error_type=type(exc).__name__)
        return member_map

    async def sync_to_bitable(
        self,
        project_id: int | None = None,
        *,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Mirror OpenProject work packages to the Feishu Bitable projection."""
        async with acquire_sync_lock(self._lock_store, "sync_op_to_feishu") as acquired:
            if not acquired:
                return {"status": "skipped", "reason": "lock_held"}
            return await self._do_sync_to_bitable(project_id, trace_id)

    async def _do_sync_to_bitable(
        self,
        project_id: int | None,
        trace_id: str | None,
    ) -> dict[str, Any]:
        async with self._sync_store.transaction() as store:
            log_id = (await store.create_log("op_to_feishu", "started")).id
        op = SyncOperation(operation_id=str(log_id), side=SyncSide.OPENPROJECT)
        op.transition_to(SyncOperationStatus.RUNNING)
        try:
            work_packages = await self._op.get_all_work_packages(project_id=project_id)
        except Exception as exc:
            error = "openproject_read_failed"
            logger.error(error, error_type=type(exc).__name__)
            op.transition_to(SyncOperationStatus.FAILED)
            async with self._sync_store.transaction() as store:
                await store.complete_log(log_id, 0, error, status="failed")
            return {"status": "failed", "processed": 0, "error": error}

        logger.info("sync_wp_found", count=len(work_packages))
        member_map = await self._load_member_map()
        parent_ids: set[int] = set()
        for wp in work_packages:
            try:
                parent_href = wp.get("_links", {}).get("parent", {}).get("href")
                if parent_href:
                    parent_ids.add(int(parent_href.rsplit("/", 1)[-1]))
            except (AttributeError, ValueError):
                pass

        processed = 0
        failed = 0
        errors: list[str] = []
        staged_events: list[Event] = []
        target = self._bitable.projection_target
        for wp in work_packages:
            wp_id = wp.get("id") if isinstance(wp, dict) else None
            projection_written = False
            mapping = None
            try:
                wp_data = data_mapper.op_to_work_package_data(wp)
                wp_id = wp_data.op_id
                fields = data_mapper.work_package_to_feishu_fields(wp_data, member_map)
                decompose_event = self._decompose_event(wp, wp_data, parent_ids, trace_id)
                async with self._sync_store.transaction() as store:
                    mapping = await store.get_mapping_by_op_id(wp_id)
                decision = self._projection_policy.decide_work_package_projection(
                    wp_data=wp_data, mapping=mapping,
                )
                if mapping is not None and mapping.bitable_target not in (None, target):
                    raise _ReconciliationRequired("projection_target_changed")

                completion = None
                if decision.should_update_record:
                    record_id = decision.feishu_record_id
                    if record_id is None or not await self._bitable.update_record(record_id, fields):
                        raise RuntimeError("bitable_update_rejected")
                else:
                    completion = await self._create_or_reconcile(wp_data, decision, mapping, fields, target)
                projection_written = True

                if completion is not None or decompose_event is not None:
                    async with self._sync_store.transaction() as store:
                        if completion is not None:
                            reservation_id, record_id = completion
                            await store.complete_create(reservation_id, record_id, decision.title)
                        if decompose_event is not None:
                            await store.stage_event(decompose_event)
            except Exception as exc:
                failed += 1
                safe_wp_id = wp_id if type(wp_id) is int and 0 < wp_id < 2**63 else None
                reason = (
                    "openproject_projection_reconciliation_required"
                    if projection_written
                    or isinstance(exc, _ReconciliationRequired)
                    or (mapping is not None and mapping.feishu_record_id is None)
                    else "openproject_projection_failed"
                )
                logger.error(reason, wp_id=safe_wp_id, error_type=type(exc.__cause__ or exc).__name__)
                if len(errors) < MAX_ROW_ERRORS:
                    detail = reason if safe_wp_id is None else f"{reason}: wp_id={safe_wp_id}"
                    errors.append(detail)
                continue
            processed += 1
            if decompose_event is not None:
                staged_events.append(decompose_event)

        result = {"status": "success", "processed": processed, "errors": errors}
        status = SyncOperationStatus.SUCCEEDED
        error = None
        if failed:
            status = SyncOperationStatus.PARTIAL_FAILURE if processed else SyncOperationStatus.FAILED
            if failed > len(errors):
                errors.append(f"{failed - len(errors)} additional work packages failed")
            error = f"{failed} work packages failed: " + "; ".join(errors)
            result["status"] = status.value
            if status is SyncOperationStatus.FAILED:
                result["error"] = error
        op.transition_to(status, processed_delta=processed)
        async with self._sync_store.transaction() as store:
            await store.complete_log(
                log_id,
                op.processed_count,
                error,
                status="completed" if status is SyncOperationStatus.SUCCEEDED else status.value,
            )

        for event in staged_events:
            await self._publish_staged_sync_event(event)
        return result

    async def _create_or_reconcile(
        self,
        wp_data: WorkPackageData,
        decision: SyncMappingDecision,
        mapping: SyncMappingRecord | None,
        fields: dict[str, Any],
        target: str,
    ) -> tuple[int, str] | None:
        reservation_id = None
        if mapping is None:
            reservation_id = await self._sync_store.reserve_create(wp_data.op_id, decision.op_project_id, target)

        try:
            if reservation_id is not None:
                record_id = await self._bitable.create_record(fields)
                if not isinstance(record_id, str) or BITABLE_RECORD_ID.fullmatch(record_id) is None:
                    raise RuntimeError("invalid_create_record_id")
                return reservation_id, record_id

            if mapping is None:
                async with self._sync_store.transaction() as store:
                    mapping = await store.get_mapping_by_op_id(wp_data.op_id)
            if mapping is None or mapping.id is None or mapping.bitable_target != target:
                raise RuntimeError("projection_target_unverified")
            decision = self._projection_policy.decide_work_package_projection(wp_data=wp_data, mapping=mapping)
            record_id = decision.feishu_record_id or await self._find_projection_record(wp_data.op_id)
            if not await self._bitable.update_record(record_id, fields):
                raise RuntimeError("bitable_update_rejected")
            if decision.should_create_record:
                return mapping.id, record_id
            return None
        except BitableCreateRejected as rejected:
            if reservation_id is None:
                raise _ReconciliationRequired() from rejected
            try:
                await self._sync_store.release_create(reservation_id)
            except Exception as exc:
                raise _ReconciliationRequired() from exc
            raise
        except Exception as exc:
            raise _ReconciliationRequired() from exc

    async def _find_projection_record(self, wp_id: int) -> str:
        page = await self._bitable.list_records(
            page_size=2, filter_expr=f"CurrentValue.[{data_mapper.FIELD_OP_ID}]={wp_id}",
        )
        items = page["items"]
        if page["has_more"] is not False or page["total"] != 1 or len(items) != 1:
            raise RuntimeError("projection_matches_not_unique")
        record = items[0]
        key = record["fields"][data_mapper.FIELD_OP_ID]
        record_id = record["record_id"]
        key_matches = key == str(wp_id) or (type(key) in (int, float) and key == wp_id)
        if (
            not key_matches
            or not isinstance(record_id, str)
            or BITABLE_RECORD_ID.fullmatch(record_id) is None
        ):
            raise RuntimeError("projection_match_invalid")
        return record_id

    def _decompose_event(
        self,
        wp: dict,
        wp_data: WorkPackageData,
        parent_ids: set[int],
        trace_id: str | None,
    ) -> Event | None:
        """Build a decompose event if a work package needs refinement."""
        if not self._event_publisher or not self._decompose_filter:
            return None

        wp_type = wp.get("_links", {}).get("type", {}).get("title", "")

        needs_decompose = wp_type in ("Feature", "Epic") and not wp_data.parent_id
        needs_refinement = wp_type == "Task" and wp_data.op_id not in parent_ids

        if not (needs_decompose or needs_refinement):
            return None
        if not self._decompose_filter(wp_data.project_id):
            return None

        project_name = wp.get("_links", {}).get("project", {}).get("title", "")
        assignee_href = wp.get("_links", {}).get("assignee", {}).get("href", "")
        assignee_id = int(assignee_href.split("/")[-1]) if assignee_href else None

        return Event.create(
            event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
            source_agent="sync-module",
            payload={
                "wp_id": wp_data.op_id,
                "subject": wp_data.title,
                "description": wp_data.description or "",
                "wp_type": wp_type if needs_decompose else "Task",
                "project_id": wp_data.project_id,
                "project_name": project_name,
                "assignee": wp_data.assignee or "",
                "assignee_id": assignee_id,
            },
            trace_id=trace_id,
        )

    async def _publish_staged_sync_event(self, event: Event) -> None:
        """Publish a Sync event already persisted in the outbox."""
        if self._event_publisher is None:
            return
        try:
            ok = await self._event_publisher.publish(event)
            if not ok:
                raise RuntimeError("sync_event_publish_rejected")
            await self._mark_sync_event_published(event)
        except Exception as exc:
            await self._mark_sync_event_failed(event, exc)
            logger.error(
                "sync_event_publish_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error=str(exc),
            )

    async def _mark_sync_event_published(self, event: Event) -> None:
        """Best-effort mark for a successfully published outbox event."""
        try:
            await self._sync_store.mark_event_published(event.event_id)
        except Exception as exc:
            logger.warning(
                "sync_outbox_mark_published_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error=str(exc),
            )

    async def _mark_sync_event_failed(self, event: Event, error: Exception) -> None:
        """Best-effort failure recording for an outbox event publish attempt."""
        try:
            await self._sync_store.mark_event_failed(event.event_id, str(error))
        except Exception as exc:
            logger.warning(
                "sync_outbox_mark_failed_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                publish_error=str(error),
                error=str(exc),
            )
